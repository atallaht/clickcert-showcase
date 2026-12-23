#!/usr/bin/env python3
"""Authentication for the study web app: registration, login, sessions.

- Passwords: salted PBKDF2-SHA256 (werkzeug.security), policy: >= 8 chars
  and at least two of three categories {uppercase, lowercase, number}.
- Emails: format-validated, stored stripped + lowercased; duplicate signup
  is rejected case-insensitively (plus a DB unique constraint for races).
- Login is enumeration-safe: one generic message for unknown email, wrong
  password, or a legacy profile without a password.
- Lockout: >= 5 failed logins per email in a 15-minute window blocks
  further attempts until the window clears. In-memory (beta limitation:
  resets on server restart; per-process, so a multi-worker deployment
  needs a shared store — documented in README).
- CSRF: token per session (per-session token is appropriate for a
  same-site study app; rotate on login), hidden input on forms.
"""
import re
import secrets
import time
from functools import wraps

from flask import abort, g, request, session

from werkzeug.security import check_password_hash, generate_password_hash

# --- validation ------------------------------------------------------------

# Pragmatic format check (name@domain.tld); deliberately not RFC-perfect.
# Charset is conservative: letters/digits and ._%+- in the local part —
# HTML5 email inputs use the same practical pattern client-side.
EMAIL_RE = re.compile(r"^[A-Za-z0-9._%+-]+@[A-Za-z0-9-]+(\.[A-Za-z0-9-]+)*\.[A-Za-z]{2,}$")

MIN_PASSWORD_LEN = 8


class ValidationError(Exception):
    """User-facing validation failure; str(exc) is safe to render."""


def normalize_email(raw):
    return (raw or "").strip().lower()


def validate_email_format(email):
    if not EMAIL_RE.match(email):
        raise ValidationError("Enter a valid email address (e.g. name@example.com).")
    if len(email) > 254:
        raise ValidationError("Email address is too long.")
    return email


def password_rule_error(pw):
    """Return a user-facing error string, or None if the password passes.

    Policy: >= 8 chars, and at least two of {uppercase, lowercase, number}.
    Symbols may be present but do not count as a category.
    """
    if not pw or len(pw) < MIN_PASSWORD_LEN:
        return f"Password must be at least {MIN_PASSWORD_LEN} characters long."
    cats = sum([
        any(c.isupper() for c in pw),
        any(c.islower() for c in pw),
        any(c.isdigit() for c in pw),
    ])
    if cats < 2:
        return ("Password must contain at least two of: uppercase letters, "
                "lowercase letters, numbers.")
    return None


def hash_password(pw):
    return generate_password_hash(pw)


def verify_password(stored, pw):
    return bool(stored) and check_password_hash(stored, pw)


# --- CSRF --------------------------------------------------------------------


def csrf_token():
    """Per-session CSRF token; created lazily, survives the session."""
    tok = session.get("csrf")
    if not tok:
        tok = secrets.token_urlsafe(32)
        session["csrf"] = tok
    return tok


def check_csrf():
    sent = request.form.get("csrf_token", "")
    good = session.get("csrf")
    if not good or not sent or not secrets.compare_digest(sent, good):
        abort(400, description="Invalid or missing CSRF token. Go back, reload the form, and try again.")


def csrf_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        check_csrf()
        return f(*a, **kw)
    return wrapper


# --- lockout -------------------------------------------------------------------

FAIL_WINDOW_S = 15 * 60
FAIL_LIMIT = 5
_failures = {}  # email -> [timestamps of recent failures]; beta: in-memory


def record_failure(email, now=None):
    now = now if now is not None else time.time()
    bucket = [t for t in _failures.get(email, []) if now - t < FAIL_WINDOW_S]
    bucket.append(now)
    _failures[email] = bucket


def clear_failures(email):
    _failures.pop(email, None)


def is_locked_out(email, now=None):
    now = now if now is not None else time.time()
    bucket = [t for t in _failures.get(email, []) if now - t < FAIL_WINDOW_S]
    _failures[email] = bucket
    if len(bucket) >= FAIL_LIMIT:
        return True, int(FAIL_WINDOW_S - (now - bucket[0])) // 60 + 1
    return False, 0


def authenticate(conn, email, password):
    """Returns the profile dict on success, else None. Lockout raises
    ValidationError. Failures are counted under the submitted (normalized)
    email so unauthenticated probing of one identity is bounded."""
    from db import profile_by_email
    locked, mins = is_locked_out(email)
    if locked:
        raise ValidationError(
            f"Too many failed attempts. Try again in about {mins} minute"
            f"{'s' if mins != 1 else ''}.")
    prof = profile_by_email(conn, email)
    if prof and verify_password(prof.get("password_hash"), password):
        clear_failures(email)
        return prof
    record_failure(email)
    return None