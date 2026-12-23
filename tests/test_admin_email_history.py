"""Issue #54: admin email-history popover and previous-email search.

History is recorded only by completed verified changes (never by a pending
submission), is admin-visible-only metadata, never a login/recovery/
authority target, and search over it cannot duplicate rows.
"""
import os
import sys

WEBAPP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, WEBAPP)

os.environ["LCSW_SECRET_KEY"] = "evv-admin-history-test-secret"

from test_app import _csrf, _mk_app, _signup  # noqa: E402
import db as db_mod  # noqa: E402
from test_email_verification import capture_sends, verify_token_from  # noqa: E402


def _change_email(c, new_email, password="Password1"):
    return c.post("/profile", data={
        "csrf_token": _csrf(c), "action": "details", "first_name": "H",
        "last_name": "I", "phone": "", "email": new_email,
        "current_password": password})


def _complete(c, sent):
    """Click the most recent verification link among captured messages."""
    for msg in reversed(sent):
        if msg["subject"] == "Verify your ClickCert email address":
            token = msg["html"].split("/verify-email/", 1)[1].split('"', 1)[0]
            return c.get(f"/verify-email/{token}")
    raise AssertionError("no verification payload captured")


def _admin_client(tmp_path, monkeypatch):
    """A disposable admin against the same isolated DB (never the owner)."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="adminfix@example.com")
    import app as app_mod
    with c.session_transaction():
        pass
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    row = db_mod.profile_by_email(conn, "adminfix@example.com")
    db_mod.set_user_role(conn, row["id"], "admin")
    conn.close()
    # admin sees the Users tab
    return c


def test_history_records_completed_changes_only(tmp_path, monkeypatch):
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="first@example.com")
    pid_row = db_mod.profile_by_email(
        db_mod.connect(str(tmp_path / "app.sqlite3")), "first@example.com")
    pid = pid_row["id"]
    # pending submission is NOT history
    _change_email(c, "second@example.com")
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    assert db_mod.email_history_for(conn, pid) == []
    conn.close()
    _complete(c, sent)
    _change_email(c, "third@example.com")
    _complete(c, sent)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    hist = db_mod.email_history_for(conn, pid)
    conn.close()
    assert hist == ["first@example.com", "second@example.com"]


def test_multiple_changes_and_no_op_normalization(tmp_path, monkeypatch):
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="keepme@example.com")
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = db_mod.profile_by_email(conn, "keepme@example.com")["id"]
    conn.close()
    _change_email(c, "a@example.com")
    _complete(c, sent)
    _change_email(c, "b@example.com")
    _complete(c, sent)
    # away and back: the original address is claimable by the same account
    _change_email(c, "keepme@example.com")
    _complete(c, sent)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    hist = db_mod.email_history_for(conn, pid)
    conn.close()
    assert hist == ["keepme@example.com", "a@example.com",
                    "b@example.com"]  # every hop recorded once, ordered


def test_rollback_on_failed_transition_leaves_no_history(tmp_path, monkeypatch):
    """A completion that loses a duplicate race records no history."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="loser@example.com")
    _change_email(c, "contested-hist@example.com")
    other = _mk_app(tmp_path, monkeypatch)[0]
    assert other.post("/register", data={
        "csrf_token": _csrf(other), "first_name": "W", "last_name": "N",
        "email": "contested-hist@example.com", "password": "Winner11",
        "password2": "Winner11", "how_heard": ""}).status_code == 302
    _complete(c, sent)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = db_mod.profile_by_email(conn, "loser@example.com")["id"]
    hist = db_mod.email_history_for(conn, pid)
    conn.close()
    assert hist == []          # failed transition rolled back cleanly


def test_previous_email_search_finds_and_dedupes(tmp_path, monkeypatch):
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="searchme@example.com")
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = db_mod.profile_by_email(conn, "searchme@example.com")["id"]
    conn.close()
    _change_email(c, "renamed@example.com")
    _complete(c, sent)  # history = [searchme@example.com]
    admin = _admin_client(tmp_path, monkeypatch)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    assert db_mod.email_history_for(conn, pid) == ["searchme@example.com"]
    conn.close()
    # search by a PREVIOUS address finds the account
    page = admin.get("/admin?search=searchme").data.decode()
    assert "renamed@example.com" in page
    # the needle also matches the CURRENT email (existing behavior preserved)
    page2 = admin.get("/admin?search=renamed").data.decode()
    assert "renamed@example.com" in page2
    # normalized (case-insensitive) previous-email matching works
    page3 = admin.get("/admin?search=SEARCHME").data.decode()
    assert "renamed@example.com" in page3
    # exactly ONE result row (the EXISTS predicate cannot duplicate rows):
    # each row renders two "Actions for ..." labels (button + dropdown menu)
    assert page2.count('aria-label="Actions for renamed@example.com"') == 2
    assert page3.count('aria-label="Actions for renamed@example.com"') == 2


def test_history_is_admin_only_metadata(tmp_path, monkeypatch):
    """#54: history can never log in, receive recovery, verify, or confer
    authority — and never appears in learner-facing surfaces."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="authority@example.com")
    _change_email(c, "moved@example.com")
    _complete(c, sent)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = db_mod.profile_by_email(
        conn, "moved@example.com")["id"]
    hist = db_mod.email_history_for(conn, pid)
    conn.close()
    assert hist == ["authority@example.com"]
    # old address cannot log in
    assert c.post("/login", data={"csrf_token": _csrf(c),
                                  "email": "authority@example.com",
                                  "password": "Password1"}).status_code == 401
    # old address gets no recovery send (profile lookup empty)
    sent2 = capture_sends(monkeypatch)
    c.post("/logout", data={"csrf_token": _csrf(c)})
    page = c.post("/forgot-password", data={
        "email": "authority@example.com", "csrf_token": _csrf(c)})
    assert b"Email sent" in page.data
    assert sent2 == []  # silent safety: no email, no account at that address


def test_admin_page_escapes_history_entries(tmp_path, monkeypatch):
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="escape@example.com")
    admin = _admin_client(tmp_path, monkeypatch)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = db_mod.profile_by_email(conn, "escape@example.com")["id"]
    conn.execute(
        "INSERT INTO email_history (profile_id, email, email_hash,"
        " changed_at) VALUES (?, 'x<b>alert(1)</b>', 'deadbeef', 1)",
        (pid,))
    conn.commit()
    conn.close()
    page = admin.get("/admin").data.decode()
    assert "&lt;b&gt;alert(1)&lt;/b&gt;" in page   # escaped
    assert "<b>alert" not in page
    assert "email-info-btn" in page and "Previous addresses" in page


def test_history_popover_absent_without_history(tmp_path, monkeypatch):
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="nohist@example.com")
    admin = _admin_client(tmp_path, monkeypatch)
    page = admin.get("/admin").data.decode()
    # the (i) CONTROL MARKUP only when history exists (the JS helper text
    # always mentions the class, so assert on rendered button markup)
    assert 'class="email-info-btn"' not in page
    assert "Previous addresses" not in page
    # current-email search still behaves
    assert "nohist@example.com" in page