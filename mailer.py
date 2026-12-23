"""Outbound email via the Resend HTTP API (no SMTP, no new dependencies).

Configuration (environment, see .env — never commit real values):
  RESEND_API_KEY   secret key from resend.com/api-keys (starts re_)
  MAIL_FROM        the verified sender configured for your Resend account

Recipients are required explicit arguments, supplied from stored accounts.

LCSWBASE_URL prefixes every link; the logo is an inline attachment.
Send failures never leak the API key into logs.

Staging safety (owner request): when LCSW_STAGE is set, sends are refused
before any network call unless LCSW_STAGING_VERIFICATION_EMAILS=1 is set,
and even then only the welcome/verification message types may leave.
Production leaves LCSW_STAGE unset and routes every message as before.
"""
import base64
import json
import os
import urllib.error
import urllib.request

_RESEND_ENDPOINT = "https://api.resend.com/emails"
_TIMEOUT_S = 10

# Staging message types: when LCSW_STAGE is set, ONLY these message_type
# values may leave the box, and only after an explicit owner opt-in. The
# gate classifies by this argument, never by subject text.
_STAGING_MESSAGE_TYPE = "verification"

# Matches the app's auth.css tokens (ink, accent, paper) so email and
# pages read as the same product.
BASE_URL = os.environ.get(
    "LCSWBASE_URL", "https://clickcert.atallah.link").rstrip("/")
_BRAND = {
    "ink": "#191b23",        # --ink
    "muted": "#454854",      # --ink-2
    "accent": "#4f46e5",     # --accent
    "accent_dark": "#3f3ac4",
    "soft": "#eceafd",       # --accent-soft
    "paper": "#fbfbf9",      # --paper
    "border": "#e5e7eb",
}


def _logo_html():
    """The inline ClickCert lockup (rendered from logo-mark.svg)."""
    return ('<img src="cid:email-logo" width="132" height="30" '
            'alt="ClickCert" style="display:block;border:none">')


class SendError(Exception):
    """Email could not be dispatched (config missing, API error, etc.)."""


def _config():
    api_key = os.environ.get("RESEND_API_KEY", "").strip()
    if not api_key:
        raise SendError(
            "Email is not configured (RESEND_API_KEY missing). "
            "Set it in the app's .env and restart")
    from_addr = os.environ.get("MAIL_FROM", "").strip()
    if not from_addr:
        raise SendError("Email is not configured (MAIL_FROM missing)")
    return api_key, from_addr


def _staging_gate(message_type):
    """Staging safety gate: runs BEFORE config checks and any network call.

    - Production (LCSW_STAGE unset/blank — the deployment default): always
      allowed; LCSW_STAGING_VERIFICATION_EMAILS is inert there, whatever
      its value.
    - Staging: messages may leave only for an explicit owner opt-in AND
      only when classified as the welcome/verification types. Everything
      else (resets, changed-password notes, email-change old-address
      notices, unclassified generic sends) raises SendError locally, so
      copied accounts cannot receive unrelated staging message types.
      The opt-in value is matched exactly; nothing else enables sends.
    """
    if not os.environ.get("LCSW_STAGE", "").strip():
        return  # production: routing unchanged, opt-in variable ignored
    if os.environ.get("LCSW_STAGING_VERIFICATION_EMAILS", "") != "1":
        raise SendError(
            "Staging email sending is disabled. To send welcome/verification "
            "messages to staging test-inbox accounts, set "
            "LCSW_STAGING_VERIFICATION_EMAILS=1 in the staging environment "
            "and restart")
    if message_type != _STAGING_MESSAGE_TYPE:
        raise SendError(
            "Staging sends are limited to the welcome/verification email "
            "types; this message type is not allowed from staging and was "
            "not sent")


def _logo_attachment():
    """The brand lockup as an inline (cid) attachment — renders in Gmail,
    needs no remote hosting, and never leaks the recipient's IP to a host."""
    path = os.path.join(os.path.dirname(__file__), "static", "email-logo.png")
    try:
        with open(path, "rb") as fh:
            content = base64.b64encode(fh.read()).decode("ascii")
    except OSError:
        return None
    return {"content": content, "filename": "email-logo.png",
            "content_id": "email-logo"}


def send_email(recipient, subject, html, inline_logo=True, *,
               message_type=None):
    """Send one HTML email through Resend. Raises SendError on failure.

    The caller supplies the account's recipient explicitly.

    `message_type` is the safety classification of the message, never
    derived from its subject: the welcome/verification senders pass
    "verification"; everything else stays None. On staging (LCSW_STAGE
    set) senders are gated by _staging_gate, which refuses every
    message_type other than "verification" — and refuses even that unless
    LCSW_STAGING_VERIFICATION_EMAILS=1 — BEFORE any network call. In
    production the variable is inert and routing is unchanged.
    """
    _staging_gate(message_type)
    api_key, from_addr = _config()
    email = {
        "from": from_addr,
        "to": [recipient],
        "subject": subject,
        "html": html,
    }
    if inline_logo:
        att = _logo_attachment()
        if att:
            email["attachments"] = [att]
    payload = json.dumps(email).encode("utf-8")
    req = urllib.request.Request(
        _RESEND_ENDPOINT, data=payload, method="POST",
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            # Resend's API sits behind Cloudflare; requests without a
            # User-Agent get blocked with error 1010 before reaching Resend.
            "User-Agent": "ClickCert/1.0 (+https://clickcert.atallah.link)",
        })
    try:
        with urllib.request.urlopen(req, timeout=_TIMEOUT_S) as resp:
            body = json.loads(resp.read().decode("utf-8") or "{}")
    except urllib.error.HTTPError as exc:
        # Read the API error detail but never echo the key back.
        detail = ""
        try:
            detail = exc.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise SendError(
            f"Email provider rejected the send (HTTP {exc.code})") from exc
    except (urllib.error.URLError, OSError, ValueError) as exc:
        raise SendError("Email provider unreachable") from exc
    return body.get("id") or ""


# --- password reset email -----------------------------------------------------

def _wrap(content_html, note=None):
    """Minimal, table-free HTML email shell in ClickCert colors."""
    note_html = ""
    if note:
        note_html = (
            f'<p style="margin:18px 0 0;color:{_BRAND["muted"]};'
            f'font-size:13px;line-height:1.5">{note}</p>'
        )
    return f"""<!DOCTYPE html>
<html lang="en">
<head><meta charset="utf-8"></head>
<body style="margin:0;padding:24px 12px;background:{_BRAND['paper']};
  font-family:Arial,Helvetica,sans-serif;color:{_BRAND['ink']};
  font-size:15px;line-height:1.55">
  <div style="max-width:520px;margin:0 auto;background:#ffffff;
    border:1px solid {_BRAND['border']};border-radius:14px;overflow:hidden">
    <div style="padding:22px 28px 6px">{_logo_html()}&nbsp;</div>
    <div style="padding:12px 28px 30px">
      {content_html}
      {note_html}
    </div>
  </div>
  <div style="max-width:520px;margin:14px auto 0;color:{_BRAND['muted']};
    font-size:12px;text-align:center">
    Study aid for the California LCSW Law &amp; Ethics exam.
  </div>
</body>
</html>"""


def _button(url, label):
    return f"""<table role="presentation" cellpadding="0" cellspacing="0"
      style="margin:24px 0 8px"><tr><td bgcolor="{_BRAND['accent']}"
      style="border-radius:999px">
      <a href="{url}" style="display:inline-block;padding:12px 30px;
        background:{_BRAND['accent']};color:#ffffff;text-decoration:none;
        font-weight:600;font-size:15px;border-radius:999px">{label}</a>
      </td></tr></table>"""


def password_reset_email(recipient, reset_url):
    """Password reset email with a real single-use link (expires in 1h)."""
    content = f"""
      <h1 style="margin:10px 0 4px;font-family:Georgia,'Times New Roman',serif;
        font-size:28px;line-height:1.2">Password reset</h1>
      <p style="margin:8px 0">We received a request to reset the password for
        your ClickCert account.</p>
      <p style="margin:8px 0">Click the button below to choose a new one.
        The link works once and expires in one hour.</p>
      {_button(reset_url, "Reset your password")}
      <p style="margin:18px 0 0">
        <a href="{reset_url}" style="color:{_BRAND['accent_dark']};
          word-break:break-all">{reset_url}</a></p>
      <p style="margin:14px 0 0;color:{_BRAND['muted']}">
        If you didn't request this, you can safely ignore this email —
        your password is unchanged.</p>"""
    return send_email(recipient, "Reset your ClickCert password", _wrap(content))


def password_changed_email(recipient):
    """Confirmation sent to the account email after a successful reset."""
    sign_in = f"{BASE_URL}/login"
    content = f"""
      <h1 style="margin:10px 0 4px;font-family:Georgia,'Times New Roman',serif;
        font-size:28px;line-height:1.2">Password changed</h1>
      <p style="margin:8px 0">The password for your ClickCert account was just
        reset successfully.</p>
      <p style="margin:8px 0">If this was you, you're all set —
        <a href="{sign_in}" style="color:{_BRAND['accent_dark']}">sign in</a>
        with your new password.</p>
      <p style="margin:14px 0 0;color:{_BRAND['muted']}">
        If you didn't make this change, contact
        <a href="mailto:support@clickcert.org"
           style="color:{_BRAND['accent_dark']}">support@clickcert.org</a>
        right away.</p>"""
    return send_email(recipient, "Your ClickCert password was changed", _wrap(content))


# --- email verification (v1.9.0) -------------------------------------------------
#
# Two related messages share one shell and one clearly labeled button:
#  - welcome_verification_email: the single combined welcome + verification
#    message sent at account creation (no separate welcome email).
#  - verification_email: verification-only content, sent from the Profile
#    resend control — never welcome copy.
# Both carry the same 30-minute expiry warning; the link is prefixed only
# with the configured LCSWBASE_URL (never a request Host) and is sent only
# to the token's intended stored target address, passed explicitly.

_VERIFY_EXPIRY_NOTE = (
    "This link works once and expires 30 minutes after it was sent. If it "
    "expires, you can request a new one from your ClickCert Profile page.")


def _verify_content(heading, intro, verify_url):
    return f"""
      <h1 style="margin:10px 0 4px;font-family:Georgia,'Times New Roman',serif;
        font-size:28px;line-height:1.2">{heading}</h1>
      {intro}
      {_button(verify_url, "Verify email address")}
      <p style="margin:14px 0 0">{_VERIFY_EXPIRY_NOTE}</p>"""


def verification_email(recipient, verify_url):
    """Verification-only email (Profile resend): no welcome content."""
    intro = ("""
      <p style="margin:8px 0">Please confirm this email address for your
        ClickCert account.</p>""")
    return send_email(recipient, "Verify your ClickCert email address",
                      _wrap(_verify_content(
                          "Verify your email",
                          intro, verify_url)),
                      message_type="verification")


def welcome_verification_email(recipient, verify_url):
    """Combined welcome + verification email sent once at account creation."""
    intro = ("""
      <p style="margin:8px 0">Welcome to ClickCert — the focused study aid for
        the California LCSW Law &amp; Ethics exam.</p>
      <p style="margin:8px 0">One last step: confirm this email address so
        your account is fully set up.</p>""")
    return send_email(recipient, "Welcome to ClickCert — verify your email",
                      _wrap(_verify_content("Verify your email", intro,
                                            verify_url)),
                      message_type="verification")


def _changed_notice(recipient, action_html):
    content = f"""
      <h1 style="margin:10px 0 4px;font-family:Georgia,'Times New Roman',serif;
        font-size:28px;line-height:1.2">Email change notice</h1>
      <p style="margin:8px 0">A change to your ClickCert account's email
        address was {action_html}</p>
      <p style="margin:14px 0 0;color:{_BRAND['muted']}">
        If you didn't make this change, contact
        <a href="mailto:support@clickcert.org"
           style="color:{_BRAND['accent_dark']}">support@clickcert.org</a>
        right away.</p>"""
    return send_email(recipient, "Your ClickCert email change", _wrap(content))


def email_change_requested_email(recipient):
    """Heads-up sent to the CURRENT address when a replacement is requested.
    Until the replacement is verified, it stays the sign-in ID and receives
    password recovery."""
    _changed_notice(recipient, "requested and is awaiting verification. Your "
                    "sign-in email stays this address for now, and your "
                    "password recovery continues to work here.")


def email_changed_notice_email(recipient, new_email):
    """Confirmed-change notice sent to the OLD address after the replacement
    has been verified — recovery authority has moved to the new address."""
    _changed_notice(recipient, (
        f"completed. Sign-in and password recovery for this account now use"
        f" <strong>{new_email}</strong>. Links sent to this address, such as"
        f" password resets sent before the change, no longer work."))
