"""Subscription tracking: the admin-only flag on `profiles`.

Scope: a boolean subscription state on the account row, shown on the admin
Users table and toggled from the per-row actions menu. Learner-facing
behavior is unchanged. The schema migration is additive and backfills
existing accounts to Active exactly once; a second boot must not re-run
the backfill.
"""
import os
import re
import sqlite3
import sys

import pytest

WEBAPP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, WEBAPP)

os.environ.setdefault("LCSW_DB_PATH", os.path.join(WEBAPP, "data", "test.sqlite3"))
os.environ.setdefault("LCSW_SECRET_KEY", "test-secret")

import db as db_mod  # noqa: E402


LEGACY_SCHEMA = """
CREATE TABLE profiles (
    id INTEGER PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    email_hash TEXT UNIQUE NOT NULL,
    password_hash TEXT,
    first_name TEXT NOT NULL DEFAULT '',
    last_name TEXT NOT NULL DEFAULT '',
    how_heard TEXT,
    phone TEXT,
    avatar BLOB,
    avatar_mime TEXT,
    role TEXT NOT NULL DEFAULT 'standard' CHECK (role IN ('standard','admin')),
    disabled INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0,1)),
    last_seen REAL,
    created_at REAL NOT NULL
);
"""


def _legacy_db(path, emails):
    """Build a pre-subscription DB the way an old deployment would have."""
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_SCHEMA)
    for i, email in enumerate(emails):
        conn.execute(
            "INSERT INTO profiles (email, email_hash, role, disabled, created_at)"
            " VALUES (?,?,'standard',0,?)",
            (email, db_mod.email_hash(email), 1000.0 + i))
    conn.commit()
    conn.close()


def _cols(path):
    conn = sqlite3.connect(path)
    names = {r[1] for r in conn.execute("PRAGMA table_info(profiles)")}
    conn.close()
    return names


def _values(path):
    conn = sqlite3.connect(path)
    rows = dict(conn.execute(
        "SELECT email, subscription_active FROM profiles").fetchall())
    conn.close()
    return rows


def test_migration_adds_the_column_and_backfills_existing_accounts(tmp_path):
    """A DB created before the feature has no subscription column. After
    ensure_ready the column exists and every pre-existing account is
    Active (the owner decision: all current users become Active)."""
    path = str(tmp_path / "legacy.sqlite3")
    _legacy_db(path, ["old1@example.com", "old2@example.com"])
    assert "subscription_active" not in _cols(path)

    conn = db_mod.connect(path)
    db_mod.add_subscription_column(conn)
    conn.close()

    assert "subscription_active" in _cols(path)
    assert _values(path) == {"old1@example.com": 1, "old2@example.com": 1}


def test_migration_is_idempotent_and_never_re_backfills(tmp_path):
    """Once the column exists, the migration does nothing: an account that
    was explicitly set to Inactive stays Inactive on the next boot."""
    path = str(tmp_path / "legacy.sqlite3")
    _legacy_db(path, ["old1@example.com"])
    conn = db_mod.connect(path)
    db_mod.add_subscription_column(conn)
    conn.execute("UPDATE profiles SET subscription_active=0 WHERE email=?",
                 ("old1@example.com",))
    conn.commit()
    # second run (a fresh process would do exactly this)
    db_mod.add_subscription_column(conn)
    conn.close()
    assert _values(path) == {"old1@example.com": 0}


def test_migration_is_atomic_across_a_crash(tmp_path):
    """A crash between the ALTER and the backfill must not leave a
    half-migrated database. SQLite's ALTER TABLE ... ADD COLUMN is
    transactional, so the migration is one atomic unit: rolled back on
    failure, and the next boot re-runs it and activates every account."""
    path = str(tmp_path / "crash.sqlite3")
    _legacy_db(path, ["old1@example.com", "old2@example.com"])

    # simulate a process death in the middle of the migration: the ALTER
    # and the backfill are rolled back together
    conn = sqlite3.connect(path)
    conn.execute("BEGIN IMMEDIATE")
    conn.execute(
        "ALTER TABLE profiles ADD COLUMN subscription_active INTEGER NOT NULL"
        " DEFAULT 0 CHECK (subscription_active IN (0,1))")
    conn.execute("UPDATE profiles SET subscription_active = 1")
    conn.rollback()
    conn.close()

    # the column is gone again -> the next boot migrates from scratch
    assert "subscription_active" not in _cols(path)
    conn = db_mod.connect(path)
    db_mod.add_subscription_column(conn)
    conn.close()
    assert _values(path) == {"old1@example.com": 1, "old2@example.com": 1}


def test_migration_rolls_back_when_the_backfill_fails(tmp_path):
    """If the backfill cannot run, the ALTER must be rolled back too: a
    column without its backfill would leave every existing account
    Inactive, and the idempotence check would never repair it.

    The backfill is made to fail with a BEFORE UPDATE trigger that raises,
    which is the closest stand-in for a real failure mid-migration."""
    path = str(tmp_path / "rollback.sqlite3")
    _legacy_db(path, ["old1@example.com"])

    conn = sqlite3.connect(path)
    conn.execute(
        "CREATE TRIGGER boom BEFORE UPDATE ON profiles "
        "BEGIN SELECT RAISE(ABORT, 'simulated failure'); END")
    conn.commit()
    conn.close()

    conn = db_mod.connect(path)
    with pytest.raises(sqlite3.IntegrityError):
        db_mod.add_subscription_column(conn)
    conn.close()

    # the column was NOT left behind
    assert "subscription_active" not in _cols(path)
    # and the next boot still migrates and activates the account
    conn = db_mod.connect(path)
    conn.execute("DROP TRIGGER boom")
    conn.commit()
    db_mod.add_subscription_column(conn)
    conn.close()
    assert _values(path) == {"old1@example.com": 1}


def test_concurrent_boots_cannot_both_run_the_alter(tmp_path):
    """Two workers booting the same database at once (the recorded gunicorn
    2x2 topology) must not both run the ALTER: the loser would fail with
    'duplicate column name' and take the request down with it. The write
    lock is taken before the column is re-checked, so the second worker
    sees the migrated schema and does nothing."""
    import threading
    path = str(tmp_path / "concurrent.sqlite3")
    _legacy_db(path, ["old1@example.com", "old2@example.com"])
    # WAL up front: db.connect() sets journal_mode=WAL, and two connections
    # doing that simultaneously hits a pre-existing lock race that is not
    # what this test is about
    c = sqlite3.connect(path)
    c.execute("PRAGMA journal_mode = WAL")
    c.commit()
    c.close()

    barrier = threading.Barrier(2)
    errors = []

    def worker():
        # each thread opens its own connection (sqlite3 connections are
        # bound to the thread that created them)
        conn = db_mod.connect(path)
        try:
            barrier.wait(timeout=10)
            db_mod.add_subscription_column(conn)
        except Exception as exc:  # noqa: BLE001
            errors.append(f"{type(exc).__name__}: {exc}")
        finally:
            conn.close()

    threads = [threading.Thread(target=worker) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=30)

    assert not errors, f"concurrent migration failed: {errors}"
    assert _values(path) == {"old1@example.com": 1, "old2@example.com": 1}


def test_boot_migrates_a_legacy_database_and_activates_every_account(
        tmp_path, monkeypatch):
    """The full boot path (ensure_ready) on a DB created before the feature:
    the column appears and every pre-existing account is Active."""
    import app as app_mod
    path = str(tmp_path / "legacy-boot.sqlite3")
    _legacy_db(path, ["old1@example.com", "old2@example.com"])
    monkeypatch.setenv("LCSW_DB_PATH", path)
    monkeypatch.setattr(db_mod, "DB_PATH", path)
    app_mod._ready["done"] = False
    conn = db_mod.connect(path)
    with app_mod.app.test_request_context():
        app_mod.ensure_ready(conn)
    conn.close()
    assert "subscription_active" in _cols(path)
    assert _values(path) == {"old1@example.com": 1, "old2@example.com": 1}


def test_boot_does_not_re_backfill_an_account_deactivated_after_the_migration(
        tmp_path, monkeypatch):
    """Boot idempotence: after the migration, an account an admin set to
    Inactive must stay Inactive on the next boot (the once-flag reset)."""
    import app as app_mod
    path = str(tmp_path / "legacy-boot2.sqlite3")
    _legacy_db(path, ["old1@example.com"])
    monkeypatch.setenv("LCSW_DB_PATH", path)
    monkeypatch.setattr(db_mod, "DB_PATH", path)

    # first boot: the migration runs and backfills
    app_mod._ready["done"] = False
    conn = db_mod.connect(path)
    with app_mod.app.test_request_context():
        app_mod.ensure_ready(conn)
    assert _values(path) == {"old1@example.com": 1}
    # an admin deactivates the subscription
    conn.execute("UPDATE profiles SET subscription_active=0 WHERE email=?",
                 ("old1@example.com",))
    conn.commit()
    conn.close()

    # second boot (fresh process: the once-flag is reset)
    app_mod._ready["done"] = False
    conn = db_mod.connect(path)
    with app_mod.app.test_request_context():
        app_mod.ensure_ready(conn)
    conn.close()
    assert _values(path) == {"old1@example.com": 0}


def test_fresh_schema_declares_the_column(tmp_path):
    """A newly created DB gets the column from SCHEMA directly, with the
    Inactive default for brand-new accounts."""
    path = str(tmp_path / "fresh.sqlite3")
    conn = db_mod.connect(path)
    db_mod.init_db(conn)
    assert "subscription_active" in {
        r["name"] for r in conn.execute("PRAGMA table_info(profiles)")}
    conn.close()


def test_set_subscription_active_flips_only_that_field(tmp_path):
    """The helper is a plain state write: it must not touch role, disabled
    or sessions."""
    path = str(tmp_path / "fresh.sqlite3")
    conn = db_mod.connect(path)
    db_mod.init_db(conn)
    pid = db_mod.create_user(conn, "toggle@example.com", "hash", "T", "U")
    db_mod.create_session(conn, pid)
    conn.close()

    conn = db_mod.connect(path)
    db_mod.set_subscription_active(conn, pid, True)
    row = conn.execute("SELECT * FROM profiles WHERE id=?", (pid,)).fetchone()
    assert row["subscription_active"] == 1
    assert row["role"] == "standard" and row["disabled"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM sessions WHERE profile_id=?",
                         (pid,)).fetchone()["c"] == 1
    db_mod.set_subscription_active(conn, pid, False)
    row = conn.execute("SELECT subscription_active FROM profiles WHERE id=?",
                       (pid,)).fetchone()
    assert row["subscription_active"] == 0
    conn.close()


def test_all_profiles_exposes_the_subscription_state(tmp_path):
    """The admin users table reads the flag from the profile row."""
    path = str(tmp_path / "fresh.sqlite3")
    conn = db_mod.connect(path)
    db_mod.init_db(conn)
    pid = db_mod.create_user(conn, "listed@example.com", "hash", "L", "U")
    conn.close()

    conn = db_mod.connect(path)
    rows = db_mod.all_profiles(conn)
    row = [r for r in rows if r["email"] == "listed@example.com"][0]
    assert row["subscription_active"] == 0
    conn.close()


def test_subscription_pills_are_styled_and_the_cache_revision_is_current():
    """The new pills must have their own rules, and the style.css cache
    revision must be bumped and consistent everywhere it is referenced."""
    from pathlib import Path
    root = Path(__file__).resolve().parents[1]
    css = (root / "static" / "style.css").read_text()
    assert ".sub-pill-active {" in css
    assert ".sub-pill-inactive {" in css
    # the Active pill reuses the account-status green treatment
    assert (".sub-pill-active { color: var(--ok); background: var(--ok-bg);"
            in css)
    # the Inactive pill is neutral, like the Standard role pill
    assert (".sub-pill-inactive { color: var(--ink-2); background: var(--paper);"
            in css)
    # CSS braces balanced (a scripted edit can silently unbalance them)
    assert css.count("{") == css.count("}")

    base = (root / "templates" / "base.html").read_text()
    assert "style.css') }}?v=30" in base
    # no other template family references a different revision literal
    for tpl in (root / "templates").glob("*.html"):
        text = tpl.read_text()
        for line in text.splitlines():
            if "style.css" in line and "?v=" in line:
                assert "?v=30" in line, f"{tpl.name}: {line.strip()}"


def test_users_table_min_width_keeps_the_date_column_on_one_line():
    """The 7th column must not squeeze the Created date into extra wrapped
    lines: at the old 46rem min-width the date wrapped to three lines in
    Chromium at 320px, so the table's minimum width is 50rem."""
    from pathlib import Path
    css = (Path(__file__).resolve().parents[1] / "static/style.css").read_text()
    m = re.search(r"table\.admin-users \{[^}]*min-width:\s*([\d.]+)rem",
                  css)
    assert m, "users table min-width not found"
    assert float(m.group(1)) >= 50, (
        f"users table min-width is {m.group(1)}rem; the Subscription column "
        f"needs 50rem so the Created date does not wrap to three lines")


