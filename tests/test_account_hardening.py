"""Security regressions for emitted cookies and account credential changes."""
import os
from pathlib import Path
import subprocess
import sys

import pytest


@pytest.mark.parametrize("secure", ["0", "1"])
def test_actual_anonymous_and_login_cookie_flags(tmp_path, secure):
    # Import in a fresh process: cookie policy is deployment configuration,
    # not a per-request environment toggle or a helper's config override.
    env = os.environ.copy()
    env.update(LCSW_DB_PATH=str(tmp_path / "cookies.sqlite3"),
               LCSW_SECRET_KEY="isolated-cookie-test", LCSW_COOKIE_SECURE=secure,
               RESEND_API_KEY="", LCSW_STAGE="stage1")
    script = '''
from http.cookies import SimpleCookie
import os
import app
import auth
import db
app._auto_import_bank = lambda conn: None
client = app.app.test_client()
response = client.get('/login', base_url='https://localhost')

def check(response):
    cookies = response.headers.getlist('Set-Cookie')
    assert cookies, 'response must actually emit a cookie'
    found = False
    for header in cookies:
        parsed = SimpleCookie()
        parsed.load(header)
        if 'session' in parsed:
            found = True
            c = parsed['session']
            assert bool(c['secure']) == (os.environ['LCSW_COOKIE_SECURE'] == '1'), 'Secure policy'
            assert c['httponly'], 'HttpOnly policy'
            assert c['samesite'] == 'Lax', 'SameSite policy'
            assert header.count('HttpOnly') == 1, 'duplicate HttpOnly'
            assert header.count('SameSite=') == 1, 'duplicate SameSite'
    assert found, 'session cookie missing'

check(response)
with client.session_transaction() as s:
    csrf = s['csrf']
conn = db.connect()
db.create_user(conn, 'qa.cookie@example.com', auth.hash_password('Password1'), 'QA', 'Cookie')
conn.close()
response = client.post('/login', base_url='https://localhost', data={
    'csrf_token': csrf, 'email': 'qa.cookie@example.com', 'password': 'Password1'})
assert response.status_code == 302
check(response)
print('anonymous and authenticated emitted cookie flags passed')
'''
    result = subprocess.run([sys.executable, "-c", script], env=env,
                            cwd=Path(__file__).resolve().parents[1],
                            text=True, capture_output=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_password_change_revokes_authority_and_rotates_retained_session(tmp_path, monkeypatch):
    from test_app import _csrf, _login, _mk_app, _signup
    import app
    import db
    import mailer

    client, _ = _mk_app(tmp_path, monkeypatch)
    monkeypatch.setattr(mailer, "send_email", lambda *a, **k: "captured")
    _signup(client, email="qa.password@example.com")
    other = app.app.test_client()
    assert _login(other, "qa.password@example.com").status_code == 302
    with client.session_transaction() as s:
        old_token, old_csrf = s["token"], s["csrf"]
    conn = db.connect()
    profile = db.profile_by_email(conn, "qa.password@example.com")
    assert profile is not None
    pid = profile["id"]
    reset = db.create_password_reset(conn, pid)
    conn.close()
    response = client.post("/profile", data={
        "csrf_token": _csrf(client), "action": "password",
        "current_password": "Password1", "new_password": "ChangedPass99",
        "new_password2": "ChangedPass99"})
    assert response.status_code == 200 and b"Password updated." in response.data
    with client.session_transaction() as s:
        assert s["token"] != old_token, "retained session must rotate"
        assert s["csrf"] != old_csrf, "retained CSRF must rotate"
    assert client.get("/profile").status_code == 200
    assert other.get("/profile").status_code == 302
    conn = db.connect()
    assert db.profile_for_session(conn, old_token) is None
    assert db.valid_password_reset(conn, reset) is None
    assert conn.execute("SELECT COUNT(*) FROM sessions WHERE profile_id=?", (pid,)).fetchone()[0] == 1
    conn.close()
    stranger = app.app.test_client()
    assert stranger.get(f"/reset-password/{reset}").status_code == 404
    assert _login(stranger, "qa.password@example.com", "Password1").status_code == 401
    assert _login(stranger, "qa.password@example.com", "ChangedPass99").status_code == 302


def test_failed_reset_keeps_token_and_session_usable(tmp_path, monkeypatch):
    """A reset must not commit its claim before the credential update."""
    import sqlite3
    from test_app import _csrf, _mk_app, _signup
    import db
    import mailer

    client, _ = _mk_app(tmp_path, monkeypatch)
    monkeypatch.setattr(mailer, "send_email", lambda *a, **k: "captured")
    _signup(client, email="qa.rollback@example.com")
    conn = db.connect()
    profile = db.profile_by_email(conn, "qa.rollback@example.com")
    assert profile is not None
    token = db.create_password_reset(conn, profile["id"])
    conn.execute("CREATE TRIGGER fail_password BEFORE UPDATE OF password_hash ON profiles"
                 " BEGIN SELECT RAISE(ABORT, 'injected failure'); END")
    conn.commit()
    conn.close()
    with pytest.raises(sqlite3.IntegrityError, match="injected failure"):
        client.post(f"/reset-password/{token}", data={
            "csrf_token": _csrf(client), "password": "ChangedPass99",
            "password2": "ChangedPass99"})
    conn = db.connect()
    assert db.valid_password_reset(conn, token) == profile["id"]
    fresh = db.profile_by_email(conn, "qa.rollback@example.com")
    assert fresh is not None and fresh["password_hash"] == profile["password_hash"]
    conn.close()
    assert client.get("/profile").status_code == 200


@pytest.mark.parametrize("first", ["profile", "reset"])
def test_profile_change_and_reset_serialize_on_two_connections(tmp_path, monkeypatch, first):
    from concurrent.futures import ThreadPoolExecutor
    from threading import Event
    from test_app import _mk_app, _signup
    import auth
    import db
    import mailer

    client, _ = _mk_app(tmp_path, monkeypatch)
    monkeypatch.setattr(mailer, "send_email", lambda *a, **k: "captured")
    _signup(client, email="qa.race@example.com")
    conn = db.connect()
    profile = db.profile_by_email(conn, "qa.race@example.com")
    assert profile is not None
    pid, old_hash = profile["id"], profile["password_hash"]
    with client.session_transaction() as s:
        old_session = s["token"]
    reset = db.create_password_reset(conn, pid)
    hashes = {kind: auth.hash_password(pw) for kind, pw in
              [("profile", "ProfileChanged99"), ("reset", "ResetChanged99")]}
    waiting = Event()

    def apply(connection, kind):
        if kind == "profile":
            return db.change_password_and_rotate_session(
                connection, pid, old_hash, old_session, hashes[kind])
        return db.consume_password_reset(connection, reset, hashes[kind])

    def second_writer():
        other = db.connect()
        other.set_trace_callback(lambda sql: waiting.set()
                                 if sql == "BEGIN IMMEDIATE" else None)
        try:
            return apply(other, "reset" if first == "profile" else "profile")
        finally:
            other.close()

    # Actual SQLite writer contention, not a mocked DB or Python mutex.
    conn.execute("BEGIN IMMEDIATE")
    with ThreadPoolExecutor(max_workers=1) as executor:
        future = executor.submit(second_writer)
        try:
            assert waiting.wait(5), "second writer never attempted its transaction"
            assert not future.done(), "second writer did not wait for the lock"
            assert apply(conn, first) is not None
        finally:
            conn.rollback()
        assert future.result(timeout=10) is None
    final = db.profile_by_email(conn, "qa.race@example.com")
    assert final is not None and final["password_hash"] == hashes[first]
    assert db.profile_for_session(conn, old_session) is None
    assert db.valid_password_reset(conn, reset) is None
    sessions = conn.execute("SELECT COUNT(*) FROM sessions WHERE profile_id=?", (pid,)).fetchone()[0]
    assert sessions == (1 if first == "profile" else 0)
    assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    assert not conn.execute("PRAGMA foreign_key_check").fetchall()
    conn.close()
