"""Issue #24: shared DB-backed recovery throttling — abuse bounded,
legitimate recovery protected, cross-process, enumeration-safe."""
import os
import sys
import time

WEBAPP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, WEBAPP)

os.environ["LCSW_SECRET_KEY"] = "evv-recovery-test-secret"

from test_app import _csrf, _mk_app, _signup  # noqa: E402
import app as app_mod  # noqa: E402
import db as db_mod  # noqa: E402
import mailer as mailer_mod  # noqa: E402
from test_email_verification import capture_sends  # noqa: E402


def _forgot(c, email):
    return c.post("/forgot-password",
                  data={"email": email, "csrf_token": _csrf(c)})


def test_eight_anonymous_requests_send_once_and_keep_the_live_link(
        tmp_path, monkeypatch):
    """The issue's evidence shape: eight rapid anonymous requests for one
    fixture account must not send eight emails nor churn the live link."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="victim@example.com")
    baseline = len(sent)  # the welcome email is not part of this count
    first = _forgot(c, "victim@example.com")
    assert b"Email sent" in first.data
    for _ in range(7):
        again = _forgot(c, "victim@example.com")
        assert again.status_code == 200
        assert b"Email sent" in again.data  # same public confirmation
    assert len(sent) - baseline == 1  # exactly one recovery delivery
    # 8 recorded requests, but throttled to the single send
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    live = conn.execute(
        "SELECT COUNT(*) FROM password_resets WHERE used_at IS NULL"
        ).fetchone()[0]
    conn.close()
    assert live == 1  # the victim's live recovery link was never churned


def _throttle_db(tmp_path):
    """Fresh isolated DB with the full schema, for direct throttle tests."""
    path = str(tmp_path / "app.sqlite3")
    conn = db_mod.connect(path)
    db_mod.init_db(conn)
    conn.close()
    return path


def test_throttle_rows_are_shared_across_worker_connections(
        tmp_path, monkeypatch):
    """The limiter is DB-backed, not in-memory: a separate connection (the
    other gunicorn worker's view) observes the same windows."""
    path = _throttle_db(tmp_path)
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="sharedwin@example.com")
    allowed, _ = db_mod.recovery_send_allowed(
        db_mod.connect(path), "203.0.113.9", "sharedwin@example.com", "reset")
    assert allowed
    # A different connection/worker asking for the same pair is coalesced.
    allowed2, reason = db_mod.recovery_send_allowed(
        db_mod.connect(path), "203.0.113.9", "sharedwin@example.com", "reset")
    assert not allowed2 and reason == "cooldown"
    # A DIFFERENT target from the same source is allowed (per-target keys).
    allowed3, _ = db_mod.recovery_send_allowed(
        db_mod.connect(path), "203.0.113.9", "other@example.com", "reset")
    assert allowed3


def test_target_cooldown_across_all_sources(tmp_path, monkeypatch):
    path = _throttle_db(tmp_path)
    assert db_mod.recovery_send_allowed(
        db_mod.connect(path), "198.51.100.1", "inbox@example.com",
        "reset")[0]
    # a second source asking for the SAME target is coalesced (inbox bound)
    allowed, reason = db_mod.recovery_send_allowed(
        db_mod.connect(path), "198.51.100.2", "inbox@example.com", "reset")
    assert not allowed and reason == "target_cooldown"
    # ...and another source can request after the window clears — simulated
    # by aging the throttle row, exactly like the real passage of time.
    conn = db_mod.connect(path)
    conn.execute("UPDATE recovery_requests SET created_at=created_at-3600")
    conn.commit()
    conn.close()
    assert db_mod.recovery_send_allowed(
        db_mod.connect(path), "198.51.100.3", "inbox@example.com",
        "reset")[0]


def test_source_budget_bounds_multi_target_spam(tmp_path, monkeypatch):
    path = _throttle_db(tmp_path)
    for i in range(db_mod.RECOVERY_SOURCE_MAX_SENDS):
        allowed, _ = db_mod.recovery_send_allowed(
            db_mod.connect(path), "10.9.9.9", f"t{i}@example.com", "reset")
        assert allowed
    allowed, reason = db_mod.recovery_send_allowed(
        db_mod.connect(path), "10.9.9.9", "overflow@example.com", "reset")
    assert not allowed and reason == "source_budget"
    # a different source stays under its own budget
    assert db_mod.recovery_send_allowed(
        db_mod.connect(path), "10.9.9.8", "fine@example.com", "reset")[0]


def test_unknown_and_known_addresses_get_identical_confirmation(
        tmp_path, monkeypatch):
    """Enumeration safety: throttled or not, the page says the same thing
    whether or not the address exists."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="known@example.com")
    known = _forgot(c, "known@example.com")
    unknown = _forgot(c, "never-existed@example.com")
    assert known.status_code == unknown.status_code == 200
    assert b"Email sent" in known.data and b"Email sent" in unknown.data
    known_text = known.data.decode()
    unknown_text = unknown.data.decode()
    assert known_text == unknown_text  # identical confirmation page body


def test_cooldown_does_not_invalidate_the_existing_live_link(
        tmp_path, monkeypatch):
    """A throttled repeat request reuses the same confirmation and leaves
    the previous live token usable (no repeated invalidation denial)."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="keep@example.com")
    _forgot(c, "keep@example.com")
    _forgot(c, "keep@example.com")
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    now = conn.execute(
        "SELECT COUNT(*) c FROM password_resets").fetchone()["c"]
    conn.close()
    assert now == 1  # still the first live token; no churn
    # Review fix: the old tail asserted a dead conditional and GET /login —
    # resolve the REAL original token from the captured reset email instead.
    original_token = _reset_token_from(sent)
    assert c.get(f"/reset-password/{original_token}").status_code == 200
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    original_valid = db_mod.valid_password_reset(conn, original_token)
    conn.close()
    assert original_valid is not None


def test_prune_keeps_throttle_table_bounded(tmp_path, monkeypatch):
    path = _throttle_db(tmp_path)
    conn = db_mod.connect(path)
    db_mod.recovery_send_allowed(conn, "src-a", "p1@example.com", "reset")
    future = time.time() + 10 * 3600
    db_mod.prune_recovery_requests(conn, now=future)
    left = conn.execute("SELECT COUNT(*) FROM recovery_requests").fetchone()[0]
    conn.close()
    assert left == 0


# --- review: legitimate links must survive allowed sends ---------------------

def _reset_token_from(sent, index=-1):
    """The raw reset link token out of a captured reset email."""
    return sent[index]["html"].split("/reset-password/", 1)[1].split('"', 1)[0]


def test_allowed_repeat_send_keeps_the_original_link(tmp_path, monkeypatch):
    """issue #24 destruction path: once the pair-cooldown clears, an
    anonymous repeat is an ALLOWED send — but it must not invalidate the
    user's still-valid original link (the old invalidate-on-issue behavior
    let an attacker churn-link legitimate recovery forever). Both the GET
    form and the state check resolve the REAL original token."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="keep@example.com")
    first = _forgot(c, "keep@example.com")
    assert b"Email sent" in first.data
    original_token = _reset_token_from(sent)
    page = c.get(f"/reset-password/{original_token}")
    assert page.status_code == 200  # the real original form renders

    # time passes: the throttle window clears, the repeat is allowed
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    conn.execute("UPDATE recovery_requests SET created_at=created_at-3600")
    conn.commit()
    pid = conn.execute(
        "SELECT id FROM profiles WHERE email='keep@example.com'"
    ).fetchone()["id"]
    before_mails = len(sent)
    conn.close()
    r2 = _forgot(c, "keep@example.com")
    assert b"Email sent" in r2.data
    assert len(sent) == before_mails + 1  # the repeat actually sent

    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    live = conn.execute(
        "SELECT COUNT(*) c FROM password_resets WHERE profile_id=?"
        " AND used_at IS NULL", (pid,)).fetchone()["c"]
    original_valid = db_mod.valid_password_reset(conn, original_token)
    conn.close()
    assert original_valid == pid        # the ORIGINAL link still resolves
    assert live == 2                    # both links coexist (no churn)
    assert c.get(f"/reset-password/{original_token}").status_code == 200


def test_live_reset_tokens_are_bounded_per_account(tmp_path, monkeypatch):
    """The no-churn issuance stays BOUNDED (review: cap additional live
    tokens): further allowed-looking requests are answerd with the same
    public confirmation, no new mail, and the account keeps at most
    RECOVERY_RESET_MAX_LIVE live links — the original among them."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="bounded@example.com")
    first = _forgot(c, "bounded@example.com")
    assert b"Email sent" in first.data
    original_token = _reset_token_from(sent)
    cap = db_mod.RECOVERY_RESET_MAX_LIVE

    for _ in range(cap - 1):
        # age the throttle rows so each request is a genuinely new,
        # allowed send (the real passage of time)
        conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
        conn.execute("UPDATE recovery_requests SET created_at=created_at-3600")
        conn.commit()
        conn.close()
        r = _forgot(c, "bounded@example.com")
        assert b"Email sent" in r.data
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = conn.execute(
        "SELECT id FROM profiles WHERE email='bounded@example.com'"
    ).fetchone()["id"]
    saturated_len = len(sent)
    conn.execute("UPDATE recovery_requests SET created_at=created_at-3600")
    conn.commit()
    conn.close()

    over = _forgot(c, "bounded@example.com")
    assert b"Email sent" in over.data            # same public confirmation
    assert len(sent) == saturated_len            # NO extra send
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    live = conn.execute(
        "SELECT COUNT(*) c FROM password_resets WHERE profile_id=?"
        " AND used_at IS NULL", (pid,)).fetchone()["c"]
    original_valid = db_mod.valid_password_reset(conn, original_token)
    conn.close()
    assert live == cap                            # bounded live tokens
    assert original_valid is not None             # original link survives


def test_password_reset_completion_invalidates_every_live_link(
        tmp_path, monkeypatch):
    """A COMPLETED password reset kills the changed-password sessions AND
    every other still-live reset link for the account (multiple live
    tokens may exist with the no-churn policy)."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="once@example.com")
    first = _forgot(c, "once@example.com")
    original_token = _reset_token_from(sent)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = conn.execute(
        "SELECT id FROM profiles WHERE email='once@example.com'"
    ).fetchone()["id"]
    conn.execute("UPDATE recovery_requests SET created_at=created_at-3600")
    conn.commit()
    conn.close()
    second = _forgot(c, "once@example.com")
    assert b"Email sent" in second.data
    latest_token = _reset_token_from(sent)
    assert latest_token != original_token
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    both_valid = (
        db_mod.valid_password_reset(conn, original_token) is not None
        and db_mod.valid_password_reset(conn, latest_token) is not None)
    conn.close()
    assert both_valid  # two live links coexist (no-churn issuance)

    done = c.post(f"/reset-password/{latest_token}", data={
        "csrf_token": _csrf(c), "password": "NewPass99",
        "password2": "NewPass99"})
    assert done.status_code == 302
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    original_dead = db_mod.valid_password_reset(conn, original_token)
    sessions = conn.execute(
        "SELECT COUNT(*) c FROM sessions WHERE profile_id=?",
        (pid,)).fetchone()["c"]
    conn.close()
    assert original_dead is None
    assert sessions == 0


def test_unknown_target_requests_go_through_the_same_throttle_path(
        tmp_path, monkeypatch):
    """Enumeration-safety by EQUAL accounting (review): unknown addresses
    run the identical throttle decision path as known ones — the requests
    are recorded, the budget can trip, and the public confirmation is the
    same page either way."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="known-basis@example.com")
    r = _forgot(c, "nobody@example.com")
    assert r.status_code == 200 and b"Email sent" in r.data
    assert len(sent) == 1  # no mail for the unknown target
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    nrows = conn.execute(
        "SELECT COUNT(*) c FROM recovery_requests WHERE target_hash=?",
        (db_mod.email_hash("nobody@example.com"),)).fetchone()["c"]
    conn.close()
    assert nrows == 1  # the unknown request is accounted exactly like a known one
    r2 = _forgot(c, "nobody@example.com")
    assert r2.status_code == 200 and b"Email sent" in r2.data
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    nrows = conn.execute(
        "SELECT COUNT(*) c FROM recovery_requests WHERE target_hash=?",
        (db_mod.email_hash("nobody@example.com"),)).fetchone()["c"]
    conn.close()
    assert nrows == 1  # pair-coalesced on the shared decision path


# --- review: source keying must not trust arbitrary XFF ----------------------

def _recovery_source_via(env=None, peer="203.0.113.6", xff=None):
    """Call app._recovery_source() under a fabricated request context,
    restoring whatever LCSW_TRUSTED_PROXIES was before the call."""
    import app as app_mod
    key = "LCSW_TRUSTED_PROXIES"
    previous = os.environ.pop(key, None)
    try:
        if env and key in env:
            os.environ[key] = env[key]
        headers = {"X-Forwarded-For": xff} if xff else {}
        with app_mod.app.test_request_context(
                "/", environ_base={"REMOTE_ADDR": peer}, headers=headers):
            return app_mod._recovery_source()
    finally:
        if previous is not None:
            os.environ[key] = previous


def test_xff_is_never_trusted_without_configuration():
    """Default (nothing configured): XFF is ignored — the source stays the
    socket peer even when a fake XFF is supplied."""
    assert _recovery_source_via(xff="9.9.9.9, 10.0.0.1") == "203.0.113.6"
    assert _recovery_source_via() == "203.0.113.6"


def test_allowlisted_proxy_promotes_xff_client():
    """Walk trusted hops from the socket peer; never use a forged prefix."""
    result = _recovery_source_via(env={"LCSW_TRUSTED_PROXIES": "203.0.113.0/24"},
                                  xff="9.9.9.9, 10.0.0.1")
    assert result == "10.0.0.1"


def test_append_proxy_ignores_forged_prefixes():
    for forged in ("9.9.9.9", "8.8.8.8"):
        assert _recovery_source_via(
            env={"LCSW_TRUSTED_PROXIES": "203.0.113.0/24"},
            xff=f"{forged}, 198.51.100.8, 203.0.113.7",
        ) == "198.51.100.8"


def test_malformed_forwarded_prefix_falls_back_to_peer():
    assert _recovery_source_via(
        env={"LCSW_TRUSTED_PROXIES": "203.0.113.0/24"},
        xff="bad, 198.51.100.8",
    ) == "203.0.113.6"


def test_proxy_outside_allowlist_cannot_promote_xff():
    """A peer NOT on the allowlist cannot use XFF to change its source."""
    result = _recovery_source_via(env={"LCSW_TRUSTED_PROXIES": "10.10.0.0/16"},
                                  xff="9.9.9.9")
    assert result == "203.0.113.6"


def test_malformed_xff_falls_back_to_peer_behind_allowlisted_proxy():
    """An unparsable forwarded chain is never trusted; keep the peer key."""
    result = _recovery_source_via(env={"LCSW_TRUSTED_PROXIES": "203.0.113.0/24"},
                                  xff="not-an-ip")
    assert result == "203.0.113.6"


def test_invalid_allowlist_entries_are_ignored_with_valid_ones():
    """A broken mixed allowlist warns-and-skips the broken entry; valid
    entries still work (never a crash, never silent full-disabling)."""
    result = _recovery_source_via(
        env={"LCSW_TRUSTED_PROXIES": "bad-entry,203.0.113.0/24"},
        xff="9.9.9.9")
    assert result == "9.9.9.9"


def test_trusted_proxy_clients_get_separate_send_budgets(tmp_path, monkeypatch):
    """End-to-end behind an allow-listed proxy: one forwarded client's cap
    cannot block other clients (recovery stays available behind the proxy
    instead of a sitewide 10/15min cap)."""
    monkeypatch.setenv("LCSW_TRUSTED_PROXIES", "203.0.113.0/24")
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="proxy-cap@example.com")
    token = _csrf(c)
    for i in range(db_mod.RECOVERY_SOURCE_MAX_SENDS):
        c.post("/forgot-password", data={"email": f"p{i}@example.com",
                                         "csrf_token": token},
               headers={"X-Forwarded-For": "55.55.55.55"},
               environ_base={"REMOTE_ADDR": "203.0.113.6"})
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    a_rows = conn.execute(
        "SELECT COUNT(*) c FROM recovery_requests WHERE source_hash=?",
        (db_mod.recovery_source_hash("55.55.55.55"),)).fetchone()["c"]
    conn.close()
    assert a_rows == db_mod.RECOVERY_SOURCE_MAX_SENDS

    # another forwarded client on the same proxy: NOT capped by A's budget
    c.post("/forgot-password", data={"email": "fresh-client@example.com",
                                     "csrf_token": token},
           headers={"X-Forwarded-For": "66.66.66.66"},
           environ_base={"REMOTE_ADDR": "203.0.113.6"})
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    b_rows = conn.execute(
        "SELECT COUNT(*) c FROM recovery_requests WHERE source_hash=?",
        (db_mod.recovery_source_hash("66.66.66.66"),)).fetchone()["c"]
    conn.close()
    assert b_rows == 1  # RED while XFF was ignored: row would never exist


def test_xff_spoofing_cannot_expand_a_clients_budget(tmp_path, monkeypatch):
    """Protective pin (XFF must stay untrusted without the allowlist):
    alternating forged XFF values cannot multiply one peer's budget."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    capture_sends(monkeypatch)
    _signup(c, email="spoof@example.com")
    xffs = ("8.8.4.4", "9.9.9.9", "10.20.30.40", "77.1.2.3")
    token = _csrf(c)
    for i in range(db_mod.RECOVERY_SOURCE_MAX_SENDS):
        c.post("/forgot-password", data={"email": f"v{i}@example.com",
                                         "csrf_token": token},
               headers={"X-Forwarded-For": xffs[i % len(xffs)]})
    c.post("/forgot-password", data={"email": "v-last@example.com",
                                     "csrf_token": token},
           headers={"X-Forwarded-For": "111.1.2.3"})
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    rows = conn.execute("SELECT COUNT(*) c FROM recovery_requests"
                        ).fetchone()["c"]
    conn.close()
    assert rows == db_mod.RECOVERY_SOURCE_MAX_SENDS  # capped, XFF ignored