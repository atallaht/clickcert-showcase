"""Profile-page tests: details update, email/dup rules, password change,
avatar upload, auth/CSRF surface. Helpers are imported from test_app."""
import io as _io
import os
import sys

import pytest

WEBAPP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, WEBAPP)
os.environ.setdefault("LCSW_DB_PATH", os.path.join(WEBAPP, "data", "test.sqlite3"))
os.environ.setdefault("LCSW_SECRET_KEY", "test-secret")

from test_app import _csrf, _mk_app, _signup  # noqa: E402
from test_email_verification import (capture_sends,  # noqa: E402
                                     verify_token_from)
import mailer as mailer_mod  # noqa: E402

MAX_AVATAR_TEST_BYTES = 2 * 1024 * 1024


def test_profile_page_and_update_details(tmp_path, monkeypatch):
    """Menu -> Profile: GET renders blank avatar + all five fields; POST
    details updates names/phone. Email changes are issue #20 transitions:
    they need the current password and only stage a pending replacement —
    see tests/test_email_change.py for the full flow."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c)
    r = c.get("/profile")
    html = r.data.decode()
    assert r.status_code == 200
    assert "Signed in as" in html or "sn-user-email" in html
    assert "a@example.com" in html
    assert "avatar-blank" in html                      # generic blank avatar
    for fid in ("first_name", "last_name", "phone", "email"):
        assert f'id="{fid}"' in html
    # Owner removed the beta payment-information card (v1.7.6); keep the
    # removal protected. Other surfaces (About modal, login) keep the
    # support mailto; the profile page no longer carries one.
    assert "Free during beta" not in html
    assert "Payment information" not in html
    assert "Help us shape" not in html and "feedback-link" not in html
    tok = _csrf(c)
    r = c.post("/profile", data={"csrf_token": tok, "action": "details",
                                 "first_name": "Demo", "last_name": "Learner",
                                 "phone": "(916) 555-0134",
                                 "email": "a@example.com"})
    assert b"Profile updated." in r.data
    conn = _mk_app_dbconn()
    row = conn.execute(
        "SELECT * FROM profiles WHERE email='a@example.com'").fetchone()
    conn.close()
    assert row["first_name"] == "Demo" and row["last_name"] == "Learner"
    assert row["phone"] == "(916) 555-0134"


def _mk_app_dbconn():
    import db as db_mod
    return db_mod.connect()


def test_profile_email_dup_rejected(tmp_path, monkeypatch):
    """Case-insensitive duplicate email is refused (same rule as signup);
    an email change now also requires the current password first."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="dup-a@example.com")
    _signup(c, email="dup-other@example.com", first="O", last="U")
    c.post("/logout", data={"csrf_token": _csrf(c)})
    c.post("/login", data={"csrf_token": _csrf(c),
                           "email": "dup-a@example.com", "password": "Password1"})
    tok = _csrf(c)
    r = c.post("/profile", data={"csrf_token": tok, "action": "details",
                                 "first_name": "A", "last_name": "B",
                                 "phone": "", "email": "DUP-OTHER@example.com"})
    # issue #20: no password submitted -> reauthentication error, never a
    # silent ownership change of another account's address
    assert "current password" in r.data.decode().lower()
    r = c.post("/profile", data={"csrf_token": tok, "action": "details",
                                 "first_name": "A", "last_name": "B",
                                 "phone": "", "email": "DUP-OTHER@example.com",
                                 "current_password": "Password1"})
    assert b"already in use" in r.data


def test_profile_password_change_rules(tmp_path, monkeypatch):
    """Current password required; new must meet signup rules; repeat must match."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="pw-a@example.com")
    tok = _csrf(c)
    # wrong current password
    r = c.post("/profile", data={"csrf_token": tok, "action": "password",
                                 "current_password": "WrongPass1",
                                 "new_password": "NewPass99", "new_password2": "NewPass99"})
    assert b"current password is incorrect" in r.data
    # mismatched repeat
    r = c.post("/profile", data={"csrf_token": tok, "action": "password",
                                 "current_password": "Password1",
                                 "new_password": "NewPass99", "new_password2": "NewPass98"})
    assert b"do not match" in r.data
    # weaker than signup rules (single category)
    r = c.post("/profile", data={"csrf_token": tok, "action": "password",
                                 "current_password": "Password1",
                                 "new_password": "aaaaaaaaaaaa", "new_password2": "aaaaaaaaaaaa"})
    assert b"Password must" in r.data
    # good change -> old password no longer logs in, new one does
    r = c.post("/profile", data={"csrf_token": tok, "action": "password",
                                 "current_password": "Password1",
                                 "new_password": "NewPass99", "new_password2": "NewPass99"})
    assert b"Password updated." in r.data
    c.post("/logout", data={"csrf_token": _csrf(c)})
    r = c.post("/login", data={"csrf_token": _csrf(c),
                               "email": "pw-a@example.com", "password": "Password1"})
    assert b"Email or password is incorrect" in r.data
    assert c.post("/login", data={"csrf_token": _csrf(c),
                                  "email": "pw-a@example.com",
                                  "password": "NewPass99"}).status_code == 302


def test_profile_avatar_upload_requires_image(tmp_path, monkeypatch):
    """Avatar upload validates size/type; a valid PNG is stored, served at
    /profile/avatar, and removable."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c)
    tok = _csrf(c)
    # non-image rejected
    r = c.post("/profile", data={"csrf_token": tok, "action": "avatar",
                                 "photo": (_io.BytesIO(b"not an image"), "x.txt", "text/plain")},
                content_type="multipart/form-data")
    assert b"PNG, JPEG, WebP, or GIF" in r.data
    # 1x1 PNG accepted and served back
    # Generate a real decodable PNG; the former literal had an invalid CRC.
    from PIL import Image
    output = _io.BytesIO()
    Image.new("RGB", (1, 1), "blue").save(output, format="PNG")
    png = output.getvalue()
    assert len(png) <= MAX_AVATAR_TEST_BYTES
    r = c.post("/profile", data={"csrf_token": tok, "action": "avatar",
                                 "photo": (_io.BytesIO(png), "me.png", "image/png")},
                content_type="multipart/form-data")
    assert r.status_code == 200
    r = c.get("/profile/avatar")
    assert r.status_code == 200 and r.data[:4] == b"\x89PNG"
    # remove -> back to 404
    r = c.post("/profile", data={"csrf_token": tok, "action": "avatar", "remove": "1"})
    assert c.get("/profile/avatar").status_code == 404


def test_profile_requires_login_and_csrf(tmp_path, monkeypatch):
    """Anonymous -> redirect; POST without token -> 400."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    assert c.get("/profile").status_code == 302
    _signup(c)
    assert c.post("/profile", data={"action": "details",
                                    "first_name": "X"}).status_code == 400


# --- review: Profile resend/state must reflect real account state -------------

def _stage_pending_change(c, email):
    from test_email_change import _request_change
    return _request_change(c, email)


def test_resend_control_offered_for_a_pending_on_verified_account(
        tmp_path, monkeypatch):
    """Review: the current address is Verified but a replacement is staged —
    Profile must STILL offer the resend (the pending address is what is
    unverified) and keep the Verified pill for the current address."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="verif@example.com")
    assert c.get(
        f"/verify-email/{verify_token_from(sent)}").status_code == 200
    resp = _stage_pending_change(c, "pending@example.com")
    assert b"Profile updated." in resp.data
    html = c.get("/profile").data.decode()
    assert 'data-testid="email-verified"' in html      # current state
    assert 'id="resend-verification-btn"' in html      # offered for pending
    assert "pending@example.com" in html               # pending shown
    assert "pending-email-note" in html


def test_resend_failure_rerender_shows_real_state(tmp_path, monkeypatch):
    """Review: the resend failure rerender showed hardcoded verified=False /
    avatar=False; it must render the account's REAL state (verified pill
    for a verified current address, avatar image present) with the
    failure notice."""
    import io as _io
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="realstate@example.com")
    tok = _csrf(c)
    # Generate a real decodable PNG; the former literal had an invalid CRC.
    from PIL import Image
    output = _io.BytesIO()
    Image.new("RGB", (1, 1), "blue").save(output, format="PNG")
    png = output.getvalue()
    c.post("/profile", data={"csrf_token": tok, "action": "avatar",
                             "photo": (_io.BytesIO(png), "me.png", "image/png")},
           content_type="multipart/form-data")
    assert c.get(
        f"/verify-email/{verify_token_from(sent)}").status_code == 200
    _stage_pending_change(c, "moved@example.com")

    def boom(*a, **k):
        raise mailer_mod.SendError("Email provider unreachable")

    monkeypatch.setattr(mailer_mod, "send_email", boom)
    # age the throttle rows so this resend is a genuinely allowed send
    # (past the 60s pair cooldown) rather than a coalesced redirect
    import db as db_mod
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    conn.execute("UPDATE recovery_requests SET created_at=created_at-3600")
    conn.commit()
    conn.close()
    sent_after = len(sent)
    resp = c.post("/profile/resend-verification",
                  data={"csrf_token": _csrf(c)})
    assert resp.status_code == 200
    html = resp.data.decode()
    assert 'data-testid="email-verified"' in html   # real state, not False
    assert 'class="avatar-img"' in html             # real avatar, not False
    assert "couldn\'t send the verification email" in html
    # the resend failed: nothing sent beyond the stage mails
    assert len(sent) == sent_after
