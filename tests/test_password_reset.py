"""Password reset flow end-to-end: forgot-password sends a real single-use
token link (hour TTL, hashed at rest), /reset-password/<token> sets the new
password via the policy in auth.py, kills live sessions, sends a
confirmation note, and every failure path stays enumeration-safe."""
import os
import sys

WEBAPP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if WEBAPP_DIR not in sys.path:
    sys.path.insert(0, WEBAPP_DIR)

os.environ.setdefault("LCSW_DB_PATH", os.path.join(WEBAPP_DIR, "data", "test.sqlite3"))
os.environ.setdefault("LCSW_SECRET_KEY", "test-secret")
os.environ.pop("RESEND_API_KEY", None)
os.environ.pop("MAIL_FROM", None)
os.environ.pop("MAIL_TO_OVERRIDE", None)

from test_app import _csrf, _login, _mk_app, _signup  # noqa: E402
import db as db_mod  # noqa: E402
import mailer as mailer_mod  # noqa: E402


def _forgot_post(c, email, csrf=None):
    return c.post("/forgot-password", data={"email": email,
                                            "csrf_token": csrf or _csrf(c)})


def _capture_sends(monkeypatch):
    sent = []

    def fake_send(recipient, subject, html, inline_logo=True, message_type=None):
        sent.append({"recipient": recipient, "subject": subject,
                     "html": html, "message_type": message_type})
        return "test-email-id"

    monkeypatch.setattr(mailer_mod, "send_email", fake_send)
    return sent


def _token_from(sent):
    """Token out of the most recent reset email captured."""
    return sent[-1]["html"].split("/reset-password/", 1)[1].split('"', 1)[0]


def test_forgot_password_page_renders(tmp_path, monkeypatch):
    c, _bh = _mk_app(tmp_path, monkeypatch)
    page = c.get("/forgot-password")
    assert page.status_code == 200
    html = page.data.decode()
    assert "Forgot your password?" in html
    assert 'name="csrf_token"' in html
    login_html = c.get("/login").data.decode()
    assert "/forgot-password" in login_html


def test_unknown_address_gets_silent_confirmation(tmp_path, monkeypatch):
    """Unknown addresses see 'Email sent', nothing goes out."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = _capture_sends(monkeypatch)
    page = _forgot_post(c, "nobody-registered@example.com")
    assert "Email sent" in page.data.decode()
    assert sent == []  # enumeration-safe: no send for unknown accounts


def test_known_account_gets_real_token_link(tmp_path, monkeypatch):
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="known@example.com")
    sent = _capture_sends(monkeypatch)
    page = _forgot_post(c, "Known@Example.com ")  # normalization survives
    assert "Email sent" in page.data.decode()
    assert len(sent) == 1
    assert sent[0]["subject"] == "Reset your ClickCert password"
    assert f"{mailer_mod.BASE_URL}/reset-password/" in sent[0]["html"]
    assert "expires in one hour" in sent[0]["html"]


def test_forgot_password_rejects_bad_address(tmp_path, monkeypatch):
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = _capture_sends(monkeypatch)
    page = _forgot_post(c, "not-an-email")
    assert page.status_code == 200
    assert "valid email" in page.data.decode()
    assert sent == []
    page2 = c.post("/forgot-password", data={"email": "x@example.com"})
    assert page2.status_code == 400  # missing CSRF token


def test_forgot_password_send_failure_is_quiet(tmp_path, monkeypatch):
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c)  # known account, so the send path is reached

    def boom(*a, **k):
        raise mailer_mod.SendError("Email provider unreachable")

    monkeypatch.setattr(mailer_mod, "send_email", boom)
    page = _forgot_post(c, "a@example.com")
    assert page.status_code == 200
    html = page.data.decode()
    assert "the email right now" in html
    assert "provider" not in html  # internal detail never leaks


def test_full_reset_flow_changes_password(tmp_path, monkeypatch):
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="resetter@example.com", password="OldPass11")
    sent = _capture_sends(monkeypatch)
    _forgot_post(c, "resetter@example.com")
    token = _token_from(sent)

    # GET renders the form; token still unconsumed
    get = c.get(f"/reset-password/{token}")
    assert get.status_code == 200
    assert "Choose a new password" in get.data.decode()

    # Mismatched pair -> 400, token still alive
    csrf = _csrf(c)
    bad = c.post(f"/reset-password/{token}",
                 data={"password": "NewPass11", "password2": "NewPass22",
                       "csrf_token": csrf})
    assert bad.status_code == 400

    # Weak password -> 400 with the policy message
    weak = c.post(f"/reset-password/{token}",
                  data={"password": "short", "password2": "short",
                        "csrf_token": csrf})
    assert weak.status_code == 400
    assert "at least 8" in weak.data.decode()

    # Real reset
    ok = c.post(f"/reset-password/{token}",
                data={"password": "NewPass11", "password2": "NewPass11",
                      "csrf_token": csrf})
    assert ok.status_code == 302
    assert "/reset-done" in ok.headers["Location"]

    # Confirmation note went out
    assert any("was changed" in s["subject"] for s in sent)

    # Old password now fails, new one works (fresh client, same app/DB)
    import app as app_mod
    c2 = app_mod.app.test_client()
    old = c2.post("/login", data={"email": "resetter@example.com",
                                  "password": "OldPass11",
                                  "csrf_token": _csrf(c2)})
    assert old.status_code == 401
    new = c2.post("/login", data={"email": "resetter@example.com",
                                  "password": "NewPass11",
                                  "csrf_token": _csrf(c2)})
    assert new.status_code == 302


def test_token_is_single_use_and_hashed_at_rest(tmp_path, monkeypatch):
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="once@example.com")
    sent = _capture_sends(monkeypatch)
    _forgot_post(c, "once@example.com")
    token = _token_from(sent)

    # Hashed at rest: raw token never appears in the table
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    rows = [r["token_hash"] for r in conn.execute("SELECT token_hash FROM password_resets")]
    assert rows and token not in rows[0]
    conn.close()

    csrf = _csrf(c)
    first = c.post(f"/reset-password/{token}",
                   data={"password": "NewPass11", "password2": "NewPass11",
                         "csrf_token": csrf})
    assert first.status_code == 302
    # Second attempt with the same token: dead end (404 invalid page)
    second = c.get(f"/reset-password/{token}")
    assert second.status_code == 404
    assert "isn't valid" in second.data.decode()


def test_expired_token_is_invalid(tmp_path, monkeypatch):
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="stale@example.com")
    sent = _capture_sends(monkeypatch)
    _forgot_post(c, "stale@example.com")
    token = _token_from(sent)

    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    conn.execute("UPDATE password_resets SET expires_at=?", (0,))
    conn.commit()
    conn.close()
    page = c.get(f"/reset-password/{token}")
    assert page.status_code == 404


def test_reset_kills_existing_sessions(tmp_path, monkeypatch):
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="session@example.com", password="OldPass11")
    _login(c, "session@example.com", password="OldPass11")
    assert c.get("/app").status_code == 200  # alive

    sent = _capture_sends(monkeypatch)
    _forgot_post(c, "session@example.com")
    token = _token_from(sent)
    csrf = _csrf(c)
    c.post(f"/reset-password/{token}",
           data={"password": "NewPass11", "password2": "NewPass11",
                 "csrf_token": csrf})
    assert c.get("/app").status_code in (302, 401)  # session is gone


def test_new_request_invalidates_old_token(tmp_path, monkeypatch):
    """A genuinely new request (after the issue #24 shared send cooldown has
    cleared, aged via the throttle table) issues an ADDITIONAL token
    WITHOUT invalidating the previous live one (issue #24 review: the old
    supersede-on-send behavior let an anonymous attacker churn-link an
    account's recovery forever). Inside the cooldown a repeat request is
    COALESCED: no new send, and the victim's live link is left working
    instead of being churned.
    """
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="twice@example.com")
    sent = _capture_sends(monkeypatch)
    _forgot_post(c, "twice@example.com")
    tok1 = _token_from(sent)
    # Second identical request inside the cooldown: silent coalescing — the
    # same public confirmation, no second send, live link kept intact.
    _forgot_post(c, "twice@example.com")
    assert c.get(f"/reset-password/{tok1}").status_code == 200
    assert len(sent) == 1

    # Age the throttle row past the cooldown window: a NEW send may happen.
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    conn.execute("UPDATE recovery_requests SET created_at=created_at-3600")
    conn.commit()
    conn.close()
    _forgot_post(c, "twice@example.com")
    tok2 = _token_from(sent)
    assert tok1 != tok2
    # The original token REMAINS valid alongside the new one (no churn);
    # both links resolve their real forms.
    assert c.get(f"/reset-password/{tok1}").status_code == 200
    assert c.get(f"/reset-password/{tok2}").status_code == 200
    # A completed reset is what revokes them (covered by
    # test_password_reset_completion_invalidates_every_live_link in
    # tests/test_recovery_throttle.py).


def test_reset_url_uses_configured_base(tmp_path, monkeypatch):
    c, _bh = _mk_app(tmp_path, monkeypatch)
    assert mailer_mod.BASE_URL == "https://clickcert.atallah.link"