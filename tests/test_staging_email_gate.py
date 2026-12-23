"""Staging welcome/verification-only email opt-in (owner request, v1.9.0).

Staging (LCSW_STAGE set) must send ONLY the two welcome/verification
messages (classified by the explicit `message_type` argument, never by
subject text) and only when the owner opts in with
LCSW_STAGING_VERIFICATION_EMAILS=1. Every other message type — password
resets, password-changed notes, email-change old-address notices, generic
sends — must fail BEFORE any network call. Production routing is
unchanged and ignores the staging opt-in variable entirely.

All transport is captured by intercepting mailer's urllib call only (no
live provider, no keys); each module run uses its own unique scratch DB
set BEFORE any app/db import and a separate test secret, with the app
dotenv/provider/bank auto-imports inert (no .env in the worktree; the
fixture bank is isolated in the shared _mk_app fixture).
"""
import io
import json
import os
import sys

import pytest

WEBAPP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, WEBAPP)

# Unique scratch DB + separate secret set BEFORE any app/db import (QA).
os.environ["LCSW_SECRET_KEY"] = "evv-staging-email-gate-test-secret"

from test_app import _csrf, _login, _mk_app, _signup  # noqa: E402
from test_password_reset import _forgot_post  # noqa: E402
import db as db_mod  # noqa: E402
import mailer as mailer_mod  # noqa: E402

STAGE_BASE = "https://stage1.clickcert.org"
TWO_ACCOUNTS = ("stg-alpha@example.com", "stg-beta@example.com")


def capture_transport(monkeypatch):
    """Record every HTTP payload the renderer would actually POST. urllib
    is mocked for real sends only; the gate must refuse before this point."""
    payloads = []

    def capture_http(req, timeout):
        assert req.full_url == "https://api.resend.com/emails"
        assert req.method == "POST"
        assert req.get_header("User-agent")
        payloads.append(json.loads(req.data))
        return io.BytesIO(b'{"id":"captured-staging-email"}')

    monkeypatch.setattr(mailer_mod.urllib.request, "urlopen", capture_http)
    return payloads


def _mail_env_on(monkeypatch):
    """Provider config present so a SendError can only come from the gate."""
    monkeypatch.setenv("RESEND_API_KEY", "stg-key-never-sent")
    monkeypatch.setenv("MAIL_FROM", "ClickCert <sender@example.com>")


def _clear_session(client):
    with client.session_transaction() as session:
        session.clear()


def _age_throttle(db_path, seconds=3600):
    """Past the 60s (source, target) cooldown so a resend issues a real send
    instead of the allowed-repeat coalesced redirect."""
    conn = db_mod.connect(str(db_path))
    conn.execute("UPDATE recovery_requests SET created_at=created_at-?",
                 (seconds,))
    conn.commit()
    conn.close()


def test_stage_without_optin_blocks_all_sends_before_network(
        tmp_path, monkeypatch):
    """Staging with a BLANK opt-in: signup still succeeds, but the welcome
    send, a forgot-password request and the authenticated+CSRF resend all
    reach zero network."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    payloads = capture_transport(monkeypatch)
    monkeypatch.setenv("LCSW_STAGE", "stage1")
    monkeypatch.setenv("LCSW_STAGING_VERIFICATION_EMAILS", "")
    _mail_env_on(monkeypatch)

    assert _signup(c, email="stg-blank@example.com").status_code == 302
    assert payloads == []                      # welcome blocked before network

    _clear_session(c)
    forgot = _forgot_post(c, "stg-blank@example.com")
    assert forgot.status_code == 200
    # Jinja escapes the apostrophe in the rendered error; match without it.
    assert b"send the email right now" in forgot.data
    assert payloads == []                      # reset blocked before network

    # Authenticated + CSRF resend control must also refuse before network.
    assert _login(c, "stg-blank@example.com").status_code == 302
    resp = c.post("/profile/resend-verification", data={"csrf_token": _csrf(c)})
    assert resp.status_code == 200
    assert "couldn't send the verification email" in resp.data.decode()
    assert payloads == []


def test_stage_invalid_optin_values_still_block_sends(tmp_path, monkeypatch):
    """Only the explicit `1` enables staging sends; other values fail closed."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    payloads = capture_transport(monkeypatch)
    monkeypatch.setenv("LCSW_STAGE", "stage1")
    _mail_env_on(monkeypatch)
    for value in ("0", "yes", "true", "enabled", " 1 "):
        monkeypatch.setenv("LCSW_STAGING_VERIFICATION_EMAILS", value)
        with pytest.raises(mailer_mod.SendError):
            mailer_mod.welcome_verification_email(
                "stg-val@example.com", f"{STAGE_BASE}/verify-email/t")
    assert payloads == []


def test_stage_optin_sends_verification_to_each_distinct_inbox(
        tmp_path, monkeypatch):
    """Opted-in staging welcomes each new account at its OWN stored inbox
    (no catch-all/override), links point at the staging public base, and a
    signed-in client's resend button posts CSRF-only data to the stored
    account's address."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    payloads = capture_transport(monkeypatch)
    monkeypatch.setenv("LCSW_STAGE", "stage1")
    monkeypatch.setenv("LCSW_STAGING_VERIFICATION_EMAILS", "1")
    _mail_env_on(monkeypatch)
    monkeypatch.setattr(mailer_mod, "BASE_URL", STAGE_BASE)

    for email in TWO_ACCOUNTS:
        assert _signup(c, email=email).status_code == 302
        _clear_session(c)
    assert [p["to"] for p in payloads] == [[email] for email in TWO_ACCOUNTS]
    for payload, email in zip(payloads, TWO_ACCOUNTS):
        assert f"{STAGE_BASE}/verify-email/" in payload["html"]
        assert "https://clickcert.atallah.link" not in payload["html"]

    # Resend through the real authenticated endpoint, throttled apart.
    assert _login(c, TWO_ACCOUNTS[1]).status_code == 302
    before = len(payloads)
    _age_throttle(tmp_path / "app.sqlite3")
    resent = c.post("/profile/resend-verification",
                    data={"csrf_token": _csrf(c)})
    assert resent.status_code == 302
    assert len(payloads) == before + 1
    assert payloads[-1]["to"] == [TWO_ACCOUNTS[1]]    # stored account ONLY
    assert f"{STAGE_BASE}/verify-email/" in payloads[-1]["html"]

    # POSTs without CSRF never send anything under the opt-in.
    before = len(payloads)
    _age_throttle(tmp_path / "app.sqlite3")
    no_csrf = c.post("/profile/resend-verification", data={})
    assert no_csrf.status_code == 400
    assert len(payloads) == before


def test_stage_request_uses_stored_pending_target_not_posted_fields(
        tmp_path, monkeypatch):
    """The resend recipient is the stored pending/current address even when
    the posted form pretends otherwise; no details are saved from that POST."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    payloads = capture_transport(monkeypatch)
    monkeypatch.setenv("LCSW_STAGE", "stage1")
    monkeypatch.setenv("LCSW_STAGING_VERIFICATION_EMAILS", "1")
    _mail_env_on(monkeypatch)
    monkeypatch.setattr(mailer_mod, "BASE_URL", STAGE_BASE)

    assert _signup(c, email="stg-stored@example.com").status_code == 302
    from test_email_change import _request_change
    resp = _request_change(c, "stg-pending@example.com")
    assert resp.status_code == 200
    assert b'data-testid="email-verify-sent"' in resp.data
    assert b"couldn't send the verification email" not in resp.data
    stage_payloads = [p for p in payloads
                      if p["subject"] == "Verify your ClickCert email address"]
    assert len(stage_payloads) == 1 and all(
        p["to"] == ["stg-pending@example.com"] for p in stage_payloads)

    _age_throttle(tmp_path / "app.sqlite3")
    forged = c.post("/profile/resend-verification", data={
        "csrf_token": _csrf(c),
        # attacker-style extra fields: must not stage or alter anything
        "email": "forged@example.com", "first_name": "Forged",
        "last_name": "Fields", "current_password": "Password1",
        "action": "details"})
    assert forged.status_code in (200, 302)
    assert payloads[-1]["to"] == ["stg-pending@example.com"]
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    row = db_mod.profile_by_email(conn, "stg-stored@example.com")
    conn.close()
    assert row["pending_email"] == "stg-pending@example.com"
    assert row["email"] == "stg-stored@example.com"
    assert row["first_name"] == "A"           # from the fixture signup


def test_stage_optin_blocks_disabled_types_before_network(
        tmp_path, monkeypatch):
    """Under the opt-in, password/reset/changed/change-notice messages and
    unclassified generic sends raise SendError before any network call —
    including a verify-sounding SUBJECT, which is never how the gate
    classifies (only the explicit message_type argument counts)."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    payloads = capture_transport(monkeypatch)
    monkeypatch.setenv("LCSW_STAGE", "stage1")
    monkeypatch.setenv("LCSW_STAGING_VERIFICATION_EMAILS", "1")
    _mail_env_on(monkeypatch)

    with pytest.raises(mailer_mod.SendError) as err:
        mailer_mod.password_reset_email(
            "stg-blk@example.com", f"{STAGE_BASE}/reset-password/t")
    assert "stg-key" not in str(err.value) and "re_" not in str(err.value)
    for call in (
        lambda: mailer_mod.password_changed_email("stg-blk@example.com"),
        lambda: mailer_mod.email_change_requested_email("stg-blk@example.com"),
        lambda: mailer_mod.email_changed_notice_email(
            "stg-blk@example.com", "stg-new@example.com"),
        # generic send, verify-sounding subject, no explicit classification
        lambda: mailer_mod.send_email(
            "stg-blk@example.com", "Verify your ClickCert email address",
            "<p>looks verify</p>"),
        # generic send with no subject hint at all
        lambda: mailer_mod.send_email(
            "stg-blk@example.com", "Hello", "<p>x</p>"),
    ):
        with pytest.raises(mailer_mod.SendError):
            call()
    assert payloads == []                     # every refusal stayed off network

    # The one allowed classification goes through even with an inert subject.
    mailer_mod.send_email(
        "stg-ok@example.com", "Hello again",
        "<p>unclassified-looking body</p>", message_type="verification")
    assert [p["to"] for p in payloads] == [["stg-ok@example.com"]]


def test_only_welcome_and_verification_classify_as_verification(
        monkeypatch):
    """The wiring: exactly the two sanctioned senders stamp themselves as
    `verification`; every other message stays unclassified (None)."""
    captured = []

    def spy(recipient, subject, html, inline_logo=True, message_type=None):
        captured.append((subject, message_type))
        return "spy-email-id"

    monkeypatch.setattr(mailer_mod, "send_email", spy)
    mailer_mod.welcome_verification_email(
        "w@example.com", f"{STAGE_BASE}/verify-email/t")
    mailer_mod.verification_email(
        "v@example.com", f"{STAGE_BASE}/verify-email/t")
    mailer_mod.password_reset_email("r@example.com", f"{STAGE_BASE}/reset-password/t")
    mailer_mod.password_changed_email("pc@example.com")
    mailer_mod.email_change_requested_email("cr@example.com")
    mailer_mod.email_changed_notice_email("cn@example.com", "cn2@example.com")
    assert captured == [
        ("Welcome to ClickCert — verify your email", "verification"),
        ("Verify your ClickCert email address", "verification"),
        ("Reset your ClickCert password", None),
        ("Your ClickCert password was changed", None),
        ("Your ClickCert email change", None),
        ("Your ClickCert email change", None),
    ]


def test_production_routing_unchanged_and_ignores_staging_optin(
        tmp_path, monkeypatch):
    """No LCSW_STAGE means production: every message type keeps its routing
    and the staging opt-in variable is inert, whatever its value."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    payloads = capture_transport(monkeypatch)
    monkeypatch.delenv("LCSW_STAGE", raising=False)
    monkeypatch.setenv("LCSW_STAGING_VERIFICATION_EMAILS", "1")  # must be inert
    _mail_env_on(monkeypatch)
    monkeypatch.setattr(mailer_mod, "BASE_URL", "https://clickcert.atallah.link")

    assert _signup(c, email="prod-alpha@example.com").status_code == 302
    _clear_session(c)
    assert "Welcome" in payloads[-1]["subject"]
    assert payloads[-1]["to"] == ["prod-alpha@example.com"]

    # Full reset + changed-notice flow still routes in production.
    assert "Email sent" in _forgot_post(c, "prod-alpha@example.com").data.decode()
    reset_payload = payloads[-1]
    assert reset_payload["subject"] == "Reset your ClickCert password"
    token = reset_payload["html"].split("/reset-password/", 1)[1].split('"', 1)[0]
    assert "https://clickcert.atallah.link/reset-password/" in reset_payload["html"]
    assert _login(c, "prod-alpha@example.com").status_code == 302
    done = c.post(f"/reset-password/{token}", data={
        "password": "Replacement11", "password2": "Replacement11",
        "csrf_token": _csrf(c)})
    assert done.status_code == 302
    assert payloads[-1]["subject"] == "Your ClickCert password was changed"
    assert payloads[-1]["to"] == ["prod-alpha@example.com"]

    # And the verification-only classification never blocks production users.
    mailer_mod.verification_email(
        "prod-ok@example.com", "https://clickcert.atallah.link/verify-email/t")
    assert payloads[-1]["to"] == ["prod-ok@example.com"]