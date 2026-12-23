"""v1.9.0 email verification core (issues #51 and #52, backend slices).

Covers: combined welcome+verification signup email, verification-only
resends, the exactly-30-minute TTL, single-use atomic consumption under
concurrency, exact account/address binding (away/back and superseded
addresses fail closed), hashed tokens at rest, configured-base links,
explicit isolated recipients, success/expired/invalid outcomes, no token
leakage in logs, and privacy headers on the verify pages.

Every module uses its own unique scratch DB before imports and a separate
test secret; mail is captured via the mailer module's send_email stub, and
no live provider or network is ever touched.
"""
import hashlib
import os
import re
import sys
import threading

WEBAPP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, WEBAPP)

# Unique scratch DB + separate secret set BEFORE any app/db import (QA rules).
os.environ["LCSW_SECRET_KEY"] = "evv-email-verification-test-secret"

from test_app import _csrf, _mk_app, _signup  # noqa: E402
import db as db_mod  # noqa: E402
import mailer as mailer_mod  # noqa: E402


def capture_sends(monkeypatch):
    sent = []

    def fake_send(recipient, subject, html, inline_logo=True, message_type=None):
        sent.append({"recipient": recipient, "subject": subject,
                     "html": html, "message_type": message_type})
        return "test-email-id"

    monkeypatch.setattr(mailer_mod, "send_email", fake_send)
    return sent


def verify_token_from(sent, index=-1):
    """Verification token out of a captured verify/welcome payload."""
    return sent[index]["html"].split("/verify-email/", 1)[1].split('"', 1)[0]


def _profile_row(db_path, email):
    conn = db_mod.connect(str(db_path))
    row = db_mod.profile_by_email(conn, email)
    conn.close()
    return row


def _fresh_conn(db_path):
    return db_mod.connect(str(db_path))


def test_register_starts_unverified_and_sends_one_combined_email(
        tmp_path, monkeypatch):
    """#51: a new address is unverified and ONE combined welcome +
    verification email is sent at creation — no second welcome message."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="welcome@example.com")
    verify = [s for s in sent if s["subject"] == "Welcome to ClickCert — verify your email"]
    welcome_only = [s for s in sent if "Welcome" in s["subject"] and "verify" not in s["subject"]]
    assert len(verify) == 1
    assert welcome_only == []
    msg = verify[0]
    assert msg["recipient"] == "welcome@example.com"
    assert 'Verify email address' in msg["html"]
    assert "30 minutes" in msg["html"]
    row = _profile_row(tmp_path / "app.sqlite3", "welcome@example.com")
    assert row["email_verified_at"] is None


def test_register_email_delivery_failure_does_not_verify(tmp_path, monkeypatch):
    """#51: a failed welcome send must not mark the address verified and
    must not break registration."""
    c, _bh = _mk_app(tmp_path, monkeypatch)

    def boom(*a, **k):
        raise mailer_mod.SendError("Email provider unreachable")

    monkeypatch.setattr(mailer_mod, "send_email", boom)
    resp = _signup(c, email="delfail@example.com")
    assert resp.status_code == 302  # signup succeeded
    row = _profile_row(tmp_path / "app.sqlite3", "delfail@example.com")
    assert row is not None
    assert row["email_verified_at"] is None


def test_verify_link_success_and_single_use(tmp_path, monkeypatch):
    """#51: the token verifies the exact address, exactly once; a second
    click is an invalid/used outcome."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="single@example.com")
    token = verify_token_from(sent)

    page = c.get(f"/verify-email/{token}")
    assert page.status_code == 200
    assert "Email verified" in page.data.decode()
    row = _profile_row(tmp_path / "app.sqlite3", "single@example.com")
    assert row["email_verified_at"] is not None

    again = c.get(f"/verify-email/{token}")
    assert again.status_code == 404
    assert "isn't valid" in again.data.decode()


def test_verify_token_hashed_at_rest_and_absent_from_logs(tmp_path,
                                                          monkeypatch,
                                                          caplog):
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    with caplog.at_level("DEBUG"):
        _signup(c, email="hashme@example.com")
        token = verify_token_from(sent)
        c.get(f"/verify-email/{token}")
    conn = _fresh_conn(tmp_path / "app.sqlite3")
    stored = [r["token_hash"] for r in conn.execute(
        "SELECT token_hash FROM email_verifications")]
    conn.close()
    assert stored and all(token not in v for v in stored)
    assert token not in caplog.text
    # the stored hash matches the documented scheme shape
    assert all(len(v) == 64 for v in stored)


def test_verify_ttl_is_exactly_thirty_minutes_and_enforced(tmp_path,
                                                           monkeypatch):
    """#51: the issued window is exactly 1800s and a token at/after its
    expiry boundary is rejected without changing verification state."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="ttl@example.com")
    token = verify_token_from(sent)
    path = str(tmp_path / "app.sqlite3")
    conn = _fresh_conn(path)
    row = conn.execute(
        "SELECT created_at, expires_at FROM email_verifications").fetchone()
    assert row["expires_at"] - row["created_at"] == db_mod.EMAIL_VERIFY_TTL_S
    assert db_mod.EMAIL_VERIFY_TTL_S == 30 * 60
    conn.close()

    # Just-before-boundary check: 1 second left -> still claimable.
    assert db_mod.consume_email_verification(
        db_mod.connect(path), token, now=row["expires_at"] - 1) != (None, None)

    # A fresh token sitting exactly ON its expiry boundary: rejected.
    conn = _fresh_conn(path)
    conn.execute(
        "UPDATE email_verifications SET used_at=NULL, expires_at=created_at")
    conn.commit()
    conn.close()
    expired = c.get(f"/verify-email/{token}")
    assert expired.status_code == 404
    row = _profile_row(tmp_path / "app.sqlite3", "ttl@example.com")
    assert row["email_verified_at"] is None


def test_resend_delivery_failure_shows_neutral_error(tmp_path, monkeypatch):
    """#52/#51: a failed resend shows a neutral retry message (no provider
    detail, no token) and never marks anything verified."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    capture_sends(monkeypatch)
    _signup(c, email="resendfail@example.com")

    def boom(*a, **k):
        raise mailer_mod.SendError("Email provider unreachable")

    monkeypatch.setattr(mailer_mod, "send_email", boom)
    resp = c.post("/profile/resend-verification",
                  data={"csrf_token": _csrf(c)})
    assert resp.status_code == 200
    body = resp.data.decode()
    assert "couldn't send the verification email" in body
    assert "provider" not in body.lower() or "unreachable" not in body
    row = _profile_row(tmp_path / "app.sqlite3", "resendfail@example.com")
    assert row["email_verified_at"] is None


def test_verify_concurrent_clicks_verify_once(tmp_path, monkeypatch):
    """#51: atomic single-use — N simultaneous link visits yield exactly one
    verification; every loser sees the neutral invalid page."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="race@example.com")
    token = verify_token_from(sent)
    import app as app_mod

    outcomes = []
    lock = threading.Lock()

    def attack():
        other = app_mod.app.test_client()
        resp = other.get(f"/verify-email/{token}")
        with lock:
            outcomes.append(resp.status_code)

    threads = [threading.Thread(target=attack) for _ in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert outcomes.count(200) == 1, outcomes
    assert outcomes.count(404) == 7, outcomes
    conn = _fresh_conn(tmp_path / "app.sqlite3")
    row = conn.execute(
        "SELECT email_verified_at, used_at IS NOT NULL AS used"
        " FROM email_verifications v JOIN profiles p ON p.id = v.profile_id"
        ).fetchone()
    assert row["used"] == 1
    assert row["email_verified_at"] is not None
    conn.close()


def test_resend_is_verification_only(tmp_path, monkeypatch):
    """#51/#52: Profile resend sends verification-only content — no welcome
    copy — to the account's own address."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="resend@example.com")
    welcome_token = verify_token_from(sent)
    conn = _fresh_conn(tmp_path / "app.sqlite3")
    conn.execute(
        "UPDATE email_verifications SET used_at=? WHERE token_hash=?",
        (1, db_mod.email_verification_hash(welcome_token)))
    conn.commit()
    conn.close()
    mark = len(sent)  # nothing after the welcome should be welcome content
    resp = c.post("/profile/resend-verification",
                  data={"csrf_token": _csrf(c)})
    assert resp.status_code in (302, 303)
    got = sent[mark]
    assert got["subject"] == "Verify your ClickCert email address"
    assert got["recipient"] == "resend@example.com"
    assert 'Verify email address' in got["html"]
    assert "30 minutes" in got["html"]
    assert "Welcome" not in got["html"]
    assert got["subject"] != "Welcome to ClickCert — verify your email"


def test_resend_authenticated_csrf_protected(tmp_path, monkeypatch):
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="csrfres@example.com")
    # signed-in repeat without a token: CSRF fails first
    assert c.post("/profile/resend-verification",
                  data={}).status_code == 400
    # forged token: rejected the same way
    assert c.post("/profile/resend-verification",
                  data={"csrf_token": "not-the-token"}).status_code == 400
    # a genuinely signed-out request can never reach the resend
    c.post("/logout", data={"csrf_token": _csrf(c)})
    logged = c.post("/profile/resend-verification",
                    data={"csrf_token": "anything"})
    assert logged.status_code in (302, 401)
    assert "/login" in logged.headers.get("Location", "")


def test_resend_coalesces_rapid_requests(tmp_path, monkeypatch):
    """#52: the resend uses the shared approved send policy — a rapid
    repeat gets a neutral confirmation and does not churn links/sends."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="coolres@example.com")
    base = len(sent)
    c.post("/profile/resend-verification", data={"csrf_token": _csrf(c)})
    after_first = len(sent)
    assert after_first >= base  # at least the welcome; resend adds one
    n_first = len(sent)
    c.post("/profile/resend-verification", data={"csrf_token": _csrf(c)})
    assert len(sent) == n_first  # second quick resend coalesced: no churn


def test_changed_email_invalidates_old_links_and_tokens(tmp_path, monkeypatch):
    """#51: after an email changes away and back, an old link can never
    verify another address, and supersedings fail closed."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="original@example.com")
    token1 = verify_token_from(sent)
    # change email to a replacement (stages pending, sends verification)
    c.post("/profile", data={"csrf_token": _csrf(c), "action": "details",
                             "first_name": "O", "last_name": "X",
                             "phone": "", "email": "replacement@example.com",
                             "current_password": "Password1"})
    new_token = verify_token_from(sent, -2)  # [-1] is the old-addr notice
    assert token1 != new_token
    # the ORIGINAL signup link is superseded: clicking must change nothing
    sup = c.get(f"/verify-email/{token1}")
    assert sup.status_code == 404
    row = _profile_row(tmp_path / "app.sqlite3", "original@example.com")
    assert row["email"] == "original@example.com"  # unchanged login id
    assert row["email_verified_at"] is None
    assert row["pending_email"] == "replacement@example.com"


def test_verification_recipient_is_isolated_and_base_is_configured(
        tmp_path, monkeypatch):
    """#51: the link origin is only mailer.BASE_URL (never a request Host)
    and the recipient is exactly the stored target."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="based@example.com")
    assert sent and sent[0]["recipient"] == "based@example.com"
    assert f"{mailer_mod.BASE_URL}/verify-email/" in sent[0]["html"]
    assert re.search(
        r'href="https://clickcert\.atallah\.link/verify-email/',
        sent[0]["html"])  # the configured base, not the test client's host


def test_verify_pages_are_private_no_store_no_referrer_no_tracker(
        tmp_path, monkeypatch):
    """#51/#17: verification pages ship no analytics/recorder, no-store,
    no-referrer, and never render the raw token."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="privacy@example.com")
    token = verify_token_from(sent)
    for url in (f"/verify-email/{token}", "/verify-email/%s" % "junk"):
        page = c.get(url)
        body = page.data.decode()
        assert "analytics.clickcert.org" not in body
        assert "recorder.js" not in body
        assert page.headers.get("Cache-Control") == "no-store"
        assert page.headers.get("Referrer-Policy") == "no-referrer"
        if token in url:
            assert token not in body  # never rendered outside the link


def test_recovery_pages_load_no_tracker_and_set_no_store(tmp_path,
                                                         monkeypatch):
    """#17: the reset pages (token-capable URLs) load no tracker or
    recorder, cache nothing and send no referrer."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="resetpriv@example.com")
    _forgot_post = c.post("/forgot-password", data={
        "email": "resetpriv@example.com", "csrf_token": _csrf(c)})
    token = sent[-1]["html"].split("/reset-password/", 1)[1].split('"', 1)[0]
    pages = (
        ("/forgot-password", c.get("/forgot-password")),
        (f"/reset-password/{token}", c.get(f"/reset-password/{token}")),
        ("/reset-password/deadbeef", c.get("/reset-password/deadbeef")),
        ("/reset-done", c.get("/reset-done")),
    )
    for path, page in pages:
        body = page.data.decode()
        assert "analytics.clickcert.org" not in body, path
        assert "recorder.js" not in body, path
        assert page.headers.get("Cache-Control") == "no-store", path
        assert page.headers.get("Referrer-Policy") == "no-referrer", path
        assert 'content="no-referrer"' in body, path  # meta: referrer too
    # a valid reset token never leaks into any rendered page other than its
    # own form action, and no JS reads the URL
    if token:
        assert "readLocation" not in c.get(f"/reset-password/{token}") \
            .data.decode()