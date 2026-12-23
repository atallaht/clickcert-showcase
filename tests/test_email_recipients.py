"""Exercise real email rendering and routing, capturing only HTTP transport."""
import io
import json

import pytest

from test_password_reset import _forgot_post, _token_from
from test_app import _csrf, _mk_app, _signup
import db as db_mod
import mailer as mailer_mod


@pytest.fixture
def account_mail(tmp_path, monkeypatch):
    client, _ = _mk_app(tmp_path, monkeypatch)
    accounts = ("reset-alpha@example.com", "reset-beta@example.com")
    for email in accounts:
        assert _signup(client, email=email).status_code == 302
        with client.session_transaction() as session:
            session.clear()
    monkeypatch.setenv("RESEND_API_KEY", "test-key-never-sent")
    monkeypatch.setenv("MAIL_FROM", "ClickCert <sender@example.com>")
    monkeypatch.setenv("MAIL_TO_OVERRIDE", "legacy-owner@example.com")
    payloads = []

    def capture_http(req, timeout):
        assert req.full_url == "https://api.resend.com/emails"
        assert req.method == "POST"
        assert req.get_header("User-agent")
        payloads.append(json.loads(req.data))
        return io.BytesIO(b'{"id":"captured-test-email"}')

    monkeypatch.setattr(mailer_mod.urllib.request, "urlopen", capture_http)
    return client, accounts, payloads, tmp_path / "app.sqlite3"


def test_reset_http_payload_targets_each_account_despite_legacy_override(account_mail):
    client, accounts, payloads, db_path = account_mail
    for email in accounts:
        assert b"Email sent" in _forgot_post(client, email.upper() + " ").data
    # Check both captured payloads together to expose catch-all routing.
    assert [p["to"] for p in payloads] == [[email] for email in accounts]
    with db_mod.connect(str(db_path)) as conn:
        for email, payload in zip(accounts, payloads):
            token = _token_from([payload])
            profile = db_mod.profile_by_email(conn, email)
            assert profile is not None
            assert db_mod.valid_password_reset(conn, token) == profile["id"]
    assert len({_token_from([p]) for p in payloads}) == 2


def test_changed_http_payload_targets_token_account_not_logged_in_account(account_mail):
    client, accounts, payloads, db_path = account_mail
    for email in accounts:
        _forgot_post(client, email)
    reset_payloads = list(payloads)
    # The client is signed in as beta while resetting alpha (and vice versa).
    from test_app import _login
    for email, reset_payload in zip(accounts, reset_payloads):
        other = next(account for account in accounts if account != email)
        password = "Replacement11" if other == accounts[0] else "Password1"
        assert _login(client, other, password=password).status_code == 302
        token = _token_from([reset_payload])
        response = client.post(f"/reset-password/{token}", data={
            "password": "Replacement11", "password2": "Replacement11",
            "csrf_token": _csrf(client),
        })
        assert response.status_code == 302
        assert response.headers["Location"].endswith("/reset-done")
        assert payloads[-1]["subject"] == "Your ClickCert password was changed"
        assert payloads[-1]["to"] == [email]
        with db_mod.connect(str(db_path)) as conn:
            assert db_mod.valid_password_reset(conn, token) is None
        with client.session_transaction() as session:
            session.clear()
    assert len(payloads) == 4


def test_unknown_and_disabled_accounts_send_no_http_payload(account_mail):
    client, accounts, payloads, db_path = account_mail
    with db_mod.connect(str(db_path)) as conn:
        conn.execute("UPDATE profiles SET disabled=1 WHERE email=?", (accounts[1],))
        conn.commit()
    unknown = _forgot_post(client, "unknown@example.com")
    disabled = _forgot_post(client, accounts[1])
    assert unknown.status_code == disabled.status_code == 200
    assert b"Email sent" in unknown.data
    assert b"Email sent" in disabled.data
    assert payloads == []
    with db_mod.connect(str(db_path)) as conn:
        assert conn.execute("SELECT count(*) FROM password_resets").fetchone()[0] == 0


def test_explicit_recipient_works_without_legacy_override(account_mail, monkeypatch):
    client, accounts, payloads, _ = account_mail
    monkeypatch.delenv("MAIL_TO_OVERRIDE")
    assert b"Email sent" in _forgot_post(client, accounts[0]).data
    assert payloads[0]["to"] == [accounts[0]]


def test_send_email_requires_explicit_recipient(account_mail):
    _, _, payloads, _ = account_mail
    with pytest.raises(TypeError):
        mailer_mod.send_email(subject="No recipient", html="<p>test</p>")
    assert payloads == []
