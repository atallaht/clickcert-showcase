"""Canonical ClickCert contact addresses across app templates and mail."""
import mailer


def test_password_changed_message_uses_clickcert_support(monkeypatch):
    captured = []
    def _capture(recipient, subject, html, inline_logo=True, message_type=None):
        captured.append(html)

    monkeypatch.setattr(mailer, 'send_email', _capture)
    mailer.password_changed_email('test@example.com')
    assert 'mailto:support@clickcert.org' in captured[0]
