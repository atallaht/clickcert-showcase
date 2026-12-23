#!/usr/bin/env python3
"""LCSW Law & Ethics study app — Flask backend.

Accounts: email + password registration and login (see auth.py). Passwords
are stored only as salted hashes. Login is enumeration-safe (generic
failure message) with per-email lockout on repeated failures. POST forms
on the auth pages require CSRF tokens. Sessions are server-side tokens in
an HttpOnly; SameSite=Lax cookie; set LCSW_COOKIE_SECURE=1 when served
over HTTPS. Email (password reset) goes through the Resend HTTP API via
mailer.py; configuration comes from env / .env (RESEND_API_KEY, MAIL_FROM).
Recipients are the stored account email addresses.
"""
import glob
import ipaddress
import json
import os
import random
import re
import sqlite3
import subprocess
import sys
import time
import datetime
from functools import lru_cache, wraps
from pathlib import Path
sys.path.insert(0, os.path.dirname(__file__))

from flask import (Flask, abort, g, make_response, redirect, render_template,
                   request, session, url_for)

import attempt_lifecycle
import analytics
import auth as auth_mod
import avatar_uploads
import dashboard_metrics as dash_mod
import db as db_mod
import importer as importer_mod
import mailer as mailer_mod
import pools as pools_mod
import question_quality as quality
from itsdangerous import URLSafeSerializer, BadSignature
from db import (active_attempt, connect, create_session, create_user,
                destroy_session, init_db, prune_sessions,
                profile_by_email, profile_for_session)
from templating import register as register_filters

def _load_dotenv(path=None):
    """Load KEY=VALUE pairs from .env (gitignored) without overriding
    vars already set in the environment. Runs at import so any server
    (Werkzeug now, gunicorn later) picks the mail config up."""
    path = path or os.path.join(os.path.dirname(__file__), ".env")
    try:
        with open(path, "r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                key, _, value = line.partition("=")
                key = key.strip()
                if key.startswith("export "):
                    key = key[len("export "):].strip()
                value = value.strip().strip('"').strip("'")
                if key and key not in os.environ:
                    os.environ[key] = value
    except FileNotFoundError:
        pass


if os.environ.get("LCSW_SHOWCASE") != "1":
    _load_dotenv()

app = Flask(__name__)
register_filters(app)
app.secret_key = os.environ.get(
    "LCSW_SECRET_KEY",
    os.urandom(32).hex(),  # fallback: logins do not survive a restart
)


@app.errorhandler(auth_mod.ValidationError)
def _validation_error(exc):
    """Auth validation failures (lockout, bad format) render on the auth
    pages instead of raising a 500."""
    if request.path.startswith("/login"):
        return render_template("login.html", error=str(exc), warning=True), 401
    return render_template("register.html", error=str(exc), values=None), 400


# Flask emits its session cookie after after_request hooks. Configure the
# serializer itself so anonymous CSRF and authenticated cookies share policy.
app.config.update(
    SESSION_COOKIE_SECURE=os.environ.get("LCSW_COOKIE_SECURE") == "1",
    SESSION_COOKIE_HTTPONLY=True,
    SESSION_COOKIE_SAMESITE="Lax",
)


# Recovery and verification pages carry credentials (reset/verify tokens) in
# their URLs: no caching, no referrer out, and never analytics (issue #17).
_PRIVATE_CREDENTIAL_ENDPOINTS = ("checkout", "purchase", "purchase_complete")


@app.after_request
def protect_payment_references(resp):
    if request.endpoint in _PRIVATE_CREDENTIAL_ENDPOINTS:
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
    return resp


_RECOVERY_ENDPOINTS = ("forgot_password", "reset_password", "reset_done",
                       "verify_email")


@app.after_request
def protect_recovery_references(resp):
    """Recovery pages never leak their token-capable URLs (issue #17):
    cache nothing, send no referrer anywhere."""
    if request.endpoint in _RECOVERY_ENDPOINTS:
        resp.headers["Referrer-Policy"] = "no-referrer"
        resp.headers["Cache-Control"] = "no-store"
    return resp


class _ScriptNameMiddleware:
    """Reverse-proxy subpath support: nginx sets X-Script-Name (e.g. /lcsw).
    Applied at the WSGI layer — before routing — so url_for() generates
    correctly prefixed URLs for redirects, links, and static assets."""

    def __init__(self, wsgi_app):
        self.wsgi_app = wsgi_app

    def __call__(self, environ, start_response):
        prefix = environ.get("HTTP_X_SCRIPT_NAME", "")
        if prefix.startswith("/") and prefix != "/":
            environ["SCRIPT_NAME"] = prefix
        return self.wsgi_app(environ, start_response)


app.wsgi_app = _ScriptNameMiddleware(app.wsgi_app)


# ------------------------------------------------- staging environment

# Version shown in the staging banner (updated per release; the banner is
# only ever rendered when LCSW_STAGE=stage1, so production never shows it).
APP_VERSION = "v1.9.1"
# Deployment status lives outside the checkout. Missing/stale/invalid evidence
# never promotes the banner; production does not consult this file.
STAGING_STATUS_PATH = Path(__file__).resolve().parent.parent / "stage-status.json"


@lru_cache(maxsize=1)
def _deployed_sha():
    try:
        return subprocess.check_output(
            ["git", "rev-parse", "HEAD"], cwd=Path(__file__).resolve().parent,
            text=True, stderr=subprocess.DEVNULL, timeout=2,
        ).strip()
    except (OSError, subprocess.SubprocessError):
        return None


def _staging_status():
    """Only display attested status for this exact deployed version and SHA."""
    incomplete = ("incomplete", "Checks incomplete")
    sha = _deployed_sha()
    if not sha or not re.fullmatch(r"[0-9a-f]{40}", sha):
        return incomplete
    try:
        with STAGING_STATUS_PATH.open(encoding="utf-8") as status_file:
            data = json.loads(status_file.read(16385))
    except (OSError, UnicodeError, ValueError):
        return incomplete
    if not isinstance(data, dict) or data.get("sha") != sha or data.get("version") != APP_VERSION:
        return incomplete
    if data.get("state") == "testing":
        return ("testing", "In testing")
    if data.get("state") == "verified":
        evidence = data.get("evidence")
        if not isinstance(evidence, dict):
            return incomplete
        if any(evidence.get(name) != sha for name in
               ("full_suite_sha", "review_sha", "ci_sha", "owner_sha")):
            return incomplete
        if not all(isinstance(evidence.get(name), str) and evidence[name].strip()
                   for name in ("ci_run", "review_reference", "owner_reference")):
            return incomplete
        return ("verified", "Production candidate verified")
    return incomplete


def _staging_snapshot_stamp(stage_id):
    """Snapshot provenance comes only from the resolved UTC filename.

    Database/WAL mtimes reflect learner activity, not the last refresh.
    Display the owner's requested fixed PST (UTC-08), including in summer.
    """
    base = os.environ.get("LCSW_DB_PATH", "")
    if not base or not os.path.isfile(base):
        return None
    resolved = os.path.realpath(base)
    match = re.search(r"-(\d{8})-(\d{6})\.sqlite3$", os.path.basename(resolved))
    if not match:
        return None
    try:
        snapshot = datetime.datetime.strptime(match.group(1) + match.group(2), "%Y%m%d%H%M%S").replace(tzinfo=datetime.timezone.utc)
    except ValueError:
        return None
    pst = datetime.timezone(datetime.timedelta(hours=-8), 'PST')
    return snapshot.astimezone(pst).strftime("%m/%d/%y %H:%M PST")


def is_staging():
    """True only when LCSW_STAGE is explicitly set. Production (the default)
    leaves it unset, so no staging code path can render there."""
    return bool(os.environ.get("LCSW_STAGE", "").strip())


@app.context_processor
def staging_globals():
    # APP_VERSION always reaches templates: the staging banner consumes it on
    # stage1, and the About modal's version line renders from it in
    # production too (modal_version).
    if not is_staging():
        return {"staging": False, "staging_version": None,
                "staging_snapshot": None, "modal_version": APP_VERSION}
    stage_id = os.environ.get("LCSW_STAGE", "").strip()
    status, label = _staging_status()
    return {
        "staging": True,
        "staging_version": APP_VERSION,
        "staging_status": status,
        "staging_status_label": label,
        "staging_snapshot": _staging_snapshot_stamp(stage_id),
        "modal_version": APP_VERSION,
    }


def get_db():
    if "db" not in g:
        g.db = connect()
        ensure_ready(g.db)
    return g.db


_ready = {"done": False}


def ensure_ready(conn):
    """Schema + migration + bank seed, once per process, whatever the
    entrypoint (gunicorn, dev server, tests). Idempotent."""
    if _ready["done"]:
        return
    with _ready["lock_guard"]:
        if _ready["done"]:
            return
        init_db(conn)
        from db import add_identity_columns
        add_identity_columns(conn)
        from db import add_exam_date_column
        add_exam_date_column(conn)
        from db import add_subscription_column
        add_subscription_column(conn)
        from db import add_purchases_table
        add_purchases_table(conn)
        from db import add_promo_codes_table
        add_promo_codes_table(conn)
        from db import add_email_verification_columns
        add_email_verification_columns(conn)
        from db import add_email_verification_tables
        add_email_verification_tables(conn)
        from db import bootstrap_first_admin
        bootstrap_first_admin(conn)  # owner account is always admin
        prune_sessions(conn)
        _auto_import_bank(conn)
        _ready["done"] = True


import threading as _threading
_ready["lock_guard"] = _threading.Lock()


@app.teardown_appcontext
def close_db(exc):
    db = g.pop("db", None)
    if db is not None:
        db.close()


def current_profile():
    """Session → profile, with two side effects:
    - stamps last_seen (throttled to once a minute) so the admin Users
      table shows real "last accessed" times;
    - a disabled account is bounced to the landing page with the disable
      modal (sessions were already deleted when they were disabled, so this
      only guards the race between session check and disable)."""
    prof = profile_for_session(get_db(), session.get("token"),
                               mark_last_seen=True)
    if prof and prof.get("disabled"):
        destroy_session(get_db(), session.get("token"))
        session.clear()
        # Bounce to the landing page with the disabled-account modal.
        raise _DisabledAccount()
    return prof


class _DisabledAccount(Exception):
    """Internal signal: the signed-in account was disabled mid-session.
    Renders the landing page with the account-disabled modal (status 200,
    so the browser shows the page and the message, no scary error)."""


@app.errorhandler(_DisabledAccount)
def _disabled_account_handler(exc):
    """Landing page with the modal; the flag is set directly so the template
    shows the modal on this very response (no second redirect needed)."""
    return make_response(render_template("landing.html",
                                         account_disabled=True), 200)


def _upgrade_return_url():
    """Return only to an unlocked GET page on this origin and app mount.

    Never trust history.back(), next parameters or arbitrary referrer URLs:
    they can leave the site or send the learner around locked-page loops.
    """
    from urllib.parse import urlsplit, unquote
    from werkzeug.exceptions import HTTPException
    fallback = url_for('home')
    try:
        previous = urlsplit(request.referrer or '')
        origin = urlsplit(request.host_url)
        # TLS can terminate before the HTTP upstream. Use the existing trusted
        # public base for that host, never client-supplied forwarded headers.
        public = urlsplit(os.environ.get('LCSWBASE_URL', ''))
        if (public.scheme in {'http', 'https'} and public.netloc == origin.netloc
                and not public.username and not public.password):
            origin = public
        if (previous.scheme, previous.netloc) != (origin.scheme, origin.netloc):
            return fallback
        decoded = unquote(previous.path)
        decoded_query = unquote(previous.query)
        # A backslash anywhere is path confusion on some systems, in the
        # query too; control characters (raw or percent-encoded) are never
        # legitimate return-target syntax.
        if '\\' in decoded + decoded_query or any(ord(c) < 32
                for c in decoded + decoded_query):
            return fallback
        mount = request.script_root
        if mount and not previous.path.startswith(mount + '/'):
            return fallback
        path = previous.path[len(mount):]
        endpoint, _ = app.url_map.bind_to_environ(request.environ).match(path, method='GET')
        if endpoint not in {'home', 'practice_home', 'practice_next', 'options', 'profile'}:
            return fallback
        return previous.path + ('?' + previous.query if previous.query else '')
    except (ValueError, LookupError):
        return fallback
    except HTTPException:
        return fallback


def login_required(f):
    @wraps(f)
    def wrapper(*a, **kw):
        prof = current_profile()
        if not prof:
            return redirect(url_for("login", next=request.path))
        g.profile = prof
        # P0 exam-integrity: grade any attempt whose deadline has passed so a
        # student who loses their browser (sleep/close/tab gone) still gets a
        # graded result from the answers saved server-side. Cheap indexed
        # check on every authenticated request; no background daemon needed.
        paid = _has_paid_access(get_db(), prof['id'])
        locked = {'analytics_page': 'Analytics', 'mock_home': 'Mock exams',
                  'mock_start': 'Mock exams', 'mock_take': 'Mock exams',
                  'mock_view': 'Mock exams', 'mock_flag': 'Mock exams',
                  'mock_answer': 'Mock exams', 'mock_submit': 'Mock exams',
                  'results': 'Exam history', 'history': 'Exam history'}
        if not paid and request.endpoint in locked:
            def preview():
                return render_template('upgrade.html', feature=locked[request.endpoint], return_url=_upgrade_return_url()), (403 if request.method == 'POST' else 200)
            return auth_mod.csrf_required(preview)() if request.method == 'POST' else preview()
        if paid:
            sweep_deadline(get_db(), prof["id"])
        return f(*a, **kw)
    return wrapper


@app.route("/healthz")
def healthz():
    """Lightweight liveness check used by the nginx splash page."""
    return {"status": "ok"}


def current_bank_hash(conn):
    return importer_mod.current_bank(conn)


def bank_ready(conn):
    bh = current_bank_hash(conn)
    if not bh:
        return None, []
    counts = {r["section"]: r["n"] for r in conn.execute(
        "SELECT section, COUNT(*) AS n FROM question_bank WHERE bank_hash = ? "
        "GROUP BY section", (bh,)).fetchall()}
    return bh, counts


def active_bank_question_count(conn):
    """Total items in the active release — the number public copy may claim.

    Owner decision (2026-10-21): the landing shows the actual active bank
    count dynamically (227 or 300), never a pinned number and never an
    audited/verified claim. None when no release is active: the template then
    renders no question count at all instead of inventing a stale one.
    """
    bh = current_bank_hash(conn)
    if not bh:
        return None
    return conn.execute(
        "SELECT COUNT(*) FROM question_bank WHERE bank_hash = ?", (bh,)
    ).fetchone()[0]


def mark_stale_attempt(conn, profile_id):
    """Abandon any in-progress mock. Called on every new page visit (except
    the mock take page itself): a previous unfinished mock can never be
    resumed after leaving the exam. Reloading its own take page retains it.

    CC-006: the abandonment is a transaction-owned guarded lifecycle
    transition, serialized against a concurrent submit/deadline sweep — a
    graded attempt is never re-marked abandoned and the graded attempt's
    flags stay discarded only for in-progress rows."""
    if not _has_paid_access(conn, profile_id):
        return
    attempt_lifecycle.abandon_active_attempts(conn, profile_id)


DEADLINE_GRACE_S = attempt_lifecycle.DEADLINE_GRACE_S  # 30s server grace; owned by the lifecycle service


def grade_attempt(conn, attempt_row):
    """Grade an attempt from its saved attempt_items against its immutable
    snapshot — the same math mock_submit uses. CC-006: completion is a
    transaction-owned guarded transition in the lifecycle service: the
    row's status is re-read under the write lock and the terminal write
    requires still-in_progress, so an already-completed or abandoned
    attempt is never rescored or resurrected (None is answered instead).
    Returns (n_correct, n_answered) when this call completed the attempt."""
    return attempt_lifecycle.complete_attempt(conn, attempt_row)


def sweep_deadline(conn, profile_id):
    """P0 exam integrity: auto-grade this profile's in-progress attempts
    whose deadline (+grace) has passed. The student's answers were saved
    per-click server-side; losing the browser must never lose the exam.

    CC-006: each grade is its own transaction-owned guarded transition, so
    an attempt abandoned or completed by a concurrent worker after the
    candidate read is skipped, never resurrected or rescored."""
    attempt_lifecycle.sweep_expired(conn, profile_id, grace=DEADLINE_GRACE_S)


def fmt_duration(seconds):
    m, s = divmod(int(seconds or 0), 60)
    return f"{m}m {s:02d}s"


@app.context_processor
def template_globals():
    prof = current_profile()
    endpoint_tab = {
        "index": "landing", "landing": "landing",
        "home": "home", "practice_home": "practice", "practice_next": "practice",
        "practice_answer": "practice", "practice_quality_feedback": "practice",
        "mock_home": "mock", "mock_start": "mock", "mock_take": "mock",
        "mock_submit": "mock", "results": "history", "history": "history",
        "profile": "profile",
        "analytics_page": "analytics", "options": "options",
        "admin_settings": "admin",
        "admin_question_feedback": "admin", "admin_question_detail": "admin",
        "admin_feedback_export": "admin", "admin_bank_releases": "admin",
        "admin_promotions": "admin", "admin_promo": "admin",
    }
    display_name = None
    has_avatar = False
    first_name = None
    last_name = None
    if prof:
        fn = (prof.get("first_name") or "").strip()
        ln = (prof.get("last_name") or "").strip()
        display_name = fn or prof["email"]
        first_name = fn or None
        last_name = ln or None
        arow = get_db().execute(
            "SELECT 1 FROM profiles WHERE id=? AND avatar IS NOT NULL",
            (prof["id"],)).fetchone()
        has_avatar = arow is not None
    return {
        "profile_email": prof["email"] if prof else None,
        "display_name": display_name,
        "first_name": first_name,
        "last_name": last_name,
        "profile_has_avatar": has_avatar,
        "profile_full_access": _has_paid_access(get_db(), prof["id"]) if prof else False,
        "is_admin": bool(prof and prof.get("role") == "admin"),
        "csrf_token": auth_mod.csrf_token,
        "fmt_duration": fmt_duration,
        "SECTIONS": analytics.SECTIONS,
        "SECTION_NAMES": analytics.SECTION_NAMES,
        "active_tab": endpoint_tab.get(request.endpoint),
        "page_title": {
            "login": "Sign in", "register": "Create your account",
            "home": "Dashboard",
            "profile": "Profile",
            "practice_home": "Practice", "practice_next": "Practice",
            "practice_answer": "Practice", "practice_quality_feedback": "Practice",
            "mock_home": "Mock Exam", "mock_start": "Mock Exam",
            "mock_take": "Mock Exam", "mock_submit": "Mock Exam",
            "results": "Exam History", "history": "Exam History",
            "analytics_page": "Analytics", "options": "Settings",
            "admin_settings": "Admin",
            "admin_question_feedback": "Admin", "admin_question_detail": "Admin",
            "admin_feedback_export": "Admin", "admin_bank_releases": "Admin",
            "admin_promotions": "Admin", "admin_promo": "Admin",
        }.get(request.endpoint) or "LCSW Study",
    }


# ------------------------------------------------- auth: register / login

def _start_session(resp, conn, profile_id):
    """Rotate the session ID on login (session fixation defense): the Flask
    session dict is cleared (dropping any pre-login CSRF token) and a fresh
    server-side token is issued."""
    session.clear()
    token = create_session(conn, profile_id)
    session["token"] = token
    session["csrf"] = auth_mod.csrf_token()
    session.permanent = True
    return resp


@app.route("/register", methods=["GET", "POST"])
def register():
    if request.method == "POST":
        auth_mod.check_csrf()
        form = request.form
        first = (form.get("first_name") or "").strip()[:100]
        last = (form.get("last_name") or "").strip()[:100]
        how_heard = (form.get("how_heard") or "").strip()[:200] or None
        email = auth_mod.normalize_email(form.get("email"))
        password = form.get("password") or ""
        confirm = form.get("password2") or ""
        errors = []
        if not first:
            errors.append("First name is required.")
        if not last:
            errors.append("Last name is required.")
        try:
            auth_mod.validate_email_format(email)
        except auth_mod.ValidationError as exc:
            errors.append(str(exc))
        rule_err = auth_mod.password_rule_error(password)
        if rule_err:
            errors.append(rule_err)
        if password != confirm:
            errors.append("Passwords do not match.")
        if errors:
            return render_template(
                "register.html", error=" ".join(errors), values={
                    "first_name": first, "last_name": last, "email": email,
                    "how_heard": how_heard or ""}), 400
        conn = get_db()
        if profile_by_email(conn, email):
            return render_template(
                "register.html",
                error="An account with this email already exists. Sign in instead.",
                values={"first_name": first, "last_name": last,
                        "email": email, "how_heard": how_heard or ""}), 400
        # Every new sign-up is a Standard user; if this is the owner's email,
        # the bootstrap below (re-)promotes it to admin before first use.
        pid = create_user(conn, email, auth_mod.hash_password(password),
                          first, last, how_heard)
        db_mod.bootstrap_first_admin(conn)
        resp = make_response(redirect(url_for("home")))
        _start_session(resp, conn, pid)
        # New addresses start unverified (issue #51). ONE combined
        # welcome + verification message goes out to the stored account
        # email — best-effort like the password-changed note: a delivery
        # failure never blocks signup and never marks the address verified;
        # the learner can resend from Profile.
        try:
            token, _exp = db_mod.create_email_verification(conn, pid, email)
            mailer_mod.welcome_verification_email(
                email, f"{mailer_mod.BASE_URL}/verify-email/{token}")
        except mailer_mod.SendError:
            app.logger.warning("welcome verification email failed for signup")
        return resp
    return render_template("register.html", error=None, values=None)


def _trusted_proxy_networks():
    """Parse the owner-configured trusted proxy allowlist
    (LCSW_TRUSTED_PROXIES: comma-separated IPs or CIDRs). Default is
    EMPTY — an unconfigured deployment never trusts client-supplied
    forwarded headers (matches the LCSWBASE_URL-only origin rule).
    Invalid entries are warned about and skipped, never fatal."""
    raw = (os.environ.get("LCSW_TRUSTED_PROXIES") or "").strip()
    networks = []
    for entry in raw.split(","):
        entry = entry.strip()
        if not entry:
            continue
        try:
            networks.append(ipaddress.ip_network(entry, strict=False))
        except ValueError:
            app.logger.warning(
                "LCSW_TRUSTED_PROXIES entry %r is not a valid IP/CIDR;"
                " ignoring it", entry)
    return networks


def _recovery_source():
    """Pseudonymous request-source key for recovery/verification sends.

    request.remote_addr is the SOCKET PEER. Behind the TLS-terminating
    proxy that is the shared proxy address, which would (a) collapse the
    per-source send budget into a sitewide cap and (b) hide individual
    abusers — the exact review finding. X-Forwarded-For is promoted only
    when the DIRECT PEER itself is on the explicit allowlist
    (LCSW_TRUSTED_PROXIES); the chain is walked right-to-left to find
    the first untrusted hop, ignoring attacker-controlled prefixes. A malformed forwarded
    chain, or any peer outside the (default-empty) allowlist, keeps the
    peer key — XFF is never consulted untrusted. The value is only a
    hashed throttle key; it is never logged or claimed to be a reliable
    client identity (only the deployed proxy addresses make it one, and
    that is an owner-deployed configuration, not invented here).
    """
    peer = request.remote_addr or "unknown"
    networks = _trusted_proxy_networks()
    if not networks:
        return peer
    try:
        peer_ip = ipaddress.ip_address(peer)
    except ValueError:
        return peer
    if not any(peer_ip.version == net.version and peer_ip in net
               for net in networks):
        return peer
    raw_forwarded = request.headers.get("X-Forwarded-For")
    if not raw_forwarded:
        return peer
    try:
        forwarded = [ipaddress.ip_address(value.strip())
                     for value in raw_forwarded.split(",")]
    except ValueError:
        return peer  # malformed chain: never trust any part of it
    # Walk backwards from the trusted socket peer. An append-style proxy
    # may retain an attacker-supplied prefix; stop at the first untrusted
    # hop instead of treating that prefix as the requesting client.
    for candidate in reversed(forwarded):
        if not any(candidate.version == net.version and candidate in net
                   for net in networks):
            return str(candidate)
    return str(forwarded[0])


@app.route("/forgot-password", methods=["GET", "POST"])
def forgot_password():
    """Ask for an email and send a real, single-use reset link (1h TTL).

    Enumeration-safe: the page says the same thing whether or not the
    address is registered; the email itself is only sent for known accounts.
    Mail goes to the stored email address of the enabled account.
    """
    error = None
    sent = False
    if request.method == "POST":
        auth_mod.check_csrf()
        email = auth_mod.normalize_email(request.form.get("email"))
        try:
            auth_mod.validate_email_format(email)
        except auth_mod.ValidationError as exc:
            error = str(exc)
        else:
            conn = get_db()
            prof = db_mod.profile_by_email(conn, email)
            # Enumeration-safe EQUAL decision path (review of issue #24):
            # registered or not, every formatted request runs the same
            # shared throttle decision and is accounted the same, and the
            # page says the same thing. Mail goes only to enabled known
            # accounts.
            allowed, _reason = db_mod.recovery_send_allowed(
                conn, _recovery_source(), email, "reset")
            # Shared DB-backed throttle (issue #24): one send per
            # (source, target) per cooldown, one send per target across
            # ALL sources, and a per-source send budget — so repeat
            # anonymous requests cannot flood an inbox or churn-link a
            # victim's live reset link away. A coalesced request reuses
            # the same public confirmation without touching the existing
            # live token ("maintain existing live link where possible").
            send = None
            if allowed and prof and not prof.get("disabled"):
                token = db_mod.create_password_reset(conn, prof["id"])
                if token is not None:
                    send = (prof["email"], token)
            if send is None:
                sent = True  # coalesced / live-link cap / unknown target:
                             # same confirmation, no churn, no send
            else:
                reset_url = f"{mailer_mod.BASE_URL}/reset-password/{send[1]}"
                try:
                    mailer_mod.password_reset_email(send[0], reset_url)
                except mailer_mod.SendError:
                    # Detail stays in the server log; the user gets no
                    # signal about whether the address exists.
                    app.logger.warning(
                        "password reset send failed for %s", email)
                    error = ("We couldn't send the email right now. "
                             "Please try again in a moment.")
                else:
                    sent = True
    return render_template("forgot_password.html", error=error, sent=sent)


@app.route("/reset-password/<token>", methods=["GET", "POST"])
def reset_password(token):
    """Set a new password with a single-use, 1h token from the email."""
    conn = get_db()
    pid = db_mod.valid_password_reset(conn, token)

    if request.method == "POST":
        auth_mod.check_csrf()
        pw1 = request.form.get("password") or ""
        pw2 = request.form.get("password2") or ""
        if not pid:
            # The authoritative claim is checked again under the reset
            # transaction after form validation; stale links fail closed.
            return redirect(url_for("forgot_password"))
        rule = auth_mod.password_rule_error(pw1)
        if rule:
            return render_template("reset_password.html", token=token,
                                   error=rule), 400
        if pw1 != pw2:
            return render_template("reset_password.html", token=token,
                                   error="Passwords do not match."), 400
        final_pid = db_mod.consume_password_reset(
            conn, token, auth_mod.hash_password(pw1))
        if final_pid != pid:
            return redirect(url_for("forgot_password"))
        prof = conn.execute("SELECT email FROM profiles WHERE id=?",
                            (final_pid,)).fetchone()
        try:
            mailer_mod.password_changed_email(prof["email"])
        except mailer_mod.SendError:
            app.logger.warning("password-changed note failed to send")
        return redirect(url_for("reset_done"))
    if not pid:
        return render_template("reset_invalid.html"), 404
    return render_template("reset_password.html", token=token, error=None)


@app.route("/reset-done")
def reset_done():
    """Post-reset landing: the account's sessions were all terminated."""
    return render_template("reset_done.html")


@app.route("/terms")
def terms():
    return render_template("terms.html")


@app.route("/privacy")
def privacy():
    return render_template("privacy.html")


@app.route("/login", methods=["GET", "POST"])
def login():
    if request.method == "POST":
        auth_mod.check_csrf()
        email = auth_mod.normalize_email(request.form.get("email"))
        password = request.form.get("password") or ""
        try:
            auth_mod.validate_email_format(email)
        except auth_mod.ValidationError as exc:
            return render_template("login.html", error=str(exc),
                                   warning=True), 400
        conn = get_db()
        try:
            prof = auth_mod.authenticate(conn, email, password)
        except auth_mod.ValidationError:
            raise  # e.g. lockout — rendered by the app-level handler
        if not prof:
            # One generic message for unknown email, wrong password, or a
            # legacy profile without a password — no account enumeration.
            return render_template(
                "login.html",
                error="Email or password is incorrect.", warning=True), 401
        if prof.get("disabled"):
            # Correct credentials but the account is disabled: send the
            # browser to the landing page with the account-disabled modal
            # (the flag makes landing.html open it; it pops after render).
            # Still no session; wording only appears after a password match.
            session["account_disabled_notice"] = True
            return redirect(url_for("index"))
        resp = make_response(redirect(url_for("home")))
        _start_session(resp, conn, prof["id"])
        return resp
    return render_template("login.html", error=None, warning=True)


@app.route("/logout", methods=["POST"])
@auth_mod.csrf_required
def logout():
    conn = get_db()
    token = session.get("token")
    if token:
        prof = profile_for_session(conn, token)
        if prof:
            # Leaving mid-mock abandons it (never resumable, never scored).
            mark_stale_attempt(conn, prof["id"])
        destroy_session(conn, token)
    session.clear()
    return redirect(url_for("login"))


@app.route("/")
def index():
    """Signed-out visitors get the landing page; signed-in users the app.
    A one-shot 'account disabled' notice (set at login) pops the modal."""
    if current_profile():
        return redirect(url_for("home"))
    disabled_notice = session.pop("account_disabled_notice", None) is True
    from landing_sample import landing_sample
    return render_template("landing.html", account_disabled=disabled_notice,
                           demo=landing_sample(),
                           bank_count=active_bank_question_count(get_db()))


@app.route("/app")
@login_required
def home():
    conn = get_db()
    mark_stale_attempt(conn, g.profile["id"])
    bh, counts = bank_ready(conn)
    # prefs read guard: legacy profiles can predate their prefs row (seen on
    # the demo profile), which would read as NULL exam_date forever. One
    # INSERT OR IGNORE heals the row; commit so it survives the request's
    # connection teardown (which rolls back uncommitted writes).
    conn.execute("INSERT OR IGNORE INTO prefs (profile_id) VALUES (?)",
                 (g.profile["id"],))
    conn.commit()
    prefs = conn.execute("SELECT * FROM prefs WHERE profile_id=?",
                         (g.profile["id"],)).fetchone()
    exam_date = prefs["exam_date"] if prefs else None
    free_sample = None
    if not _has_paid_access(conn, g.profile['id']):
        from free_tier import sample_progress
        free_sample = sample_progress(conn, g.profile['id'], bh)
    dash = (dash_mod.dashboard(conn, g.profile["id"], bh, exam_date=exam_date)
            if bh and free_sample is None else None)
    return render_template("index.html", bank_hash=bh, counts=counts,
                           dash=dash, free_sample=free_sample)


@app.route("/landing")
def landing():
    """Public marketing page; links to register/login."""
    from landing_sample import landing_sample
    return render_template("landing.html", demo=landing_sample(),
                           bank_count=active_bank_question_count(get_db()))


# ------------------------------------------------------------------ practice

def sign_served(bh, qid, pid):
    member = get_db().execute('SELECT revision_id FROM bank_memberships WHERE bank_hash=? AND qid=?', (bh,qid)).fetchone()
    if not member:
        abort(404)
    return URLSafeSerializer(app.secret_key, salt='served-question-v1').dumps(
        dict(bank=bh, qid=qid, revision=member['revision_id'], profile=pid))


def resolve_served():
    try:
        ref = URLSafeSerializer(app.secret_key, salt='served-question-v1').loads(request.form.get('served_ref', ''))
        if ref['profile'] != g.profile['id'] or ref['qid'] != request.form.get('qid'):
            raise ValueError()
        row = get_db().execute('SELECT r.* FROM question_revisions r JOIN bank_memberships m ON m.revision_id=r.id WHERE m.bank_hash=? AND m.qid=? AND r.id=?',
                              (ref['bank'],ref['qid'],ref['revision'])).fetchone()
        if not row:
            raise ValueError()
        q = json.loads(row['snapshot_json'])
        q.update(qid=ref['qid'], bank_hash=ref['bank'], revision_id=ref['revision'])
        if not _has_paid_access(get_db(), g.profile['id']):
            from free_tier import free_qids
            if ref['bank'] != current_bank_hash(get_db()) or ref['qid'] not in free_qids(get_db(), ref['bank']):
                abort(403, description='Upgrade for access to this question. Your history is preserved.')
        return q
    except (BadSignature, ValueError, KeyError, TypeError):
        abort(400, description='Invalid served question. Reload practice.')

def eligible_question(conn, profile_id, bh, filt):
    """Least-recently-practiced question, with random ties; never the previous
    one unless it is the only eligible item. Skips stay in the queue."""
    where = ["bank_hash = ?"]
    params = [bh]
    if filt in ("Law", "Ethics"):
        where.append("domain = ?"); params.append(filt)
    elif filt in analytics.SECTIONS:
        where.append("section = ?"); params.append(filt)
    else:
        filt = "all"
    rows = conn.execute(
        f"SELECT * FROM question_bank WHERE {' AND '.join(where)}", params
    ).fetchall()
    if not _has_paid_access(conn, profile_id):
        from free_tier import free_qids
        allowed = free_qids(conn, bh)
        rows = [r for r in rows if r['qid'] in allowed]
    if not rows:
        return None, filt, 0
    seen = {r["qid"]: r["last"] for r in conn.execute(
        "SELECT qid, MAX(created_at) AS last FROM practice_events "
        "WHERE profile_id = ? GROUP BY qid", (profile_id,)).fetchall()}
    last_shown = request.args.get("last") or request.form.get("last")
    pool = [r for r in rows if r["qid"] != last_shown] or rows
    oldest = min(seen.get(r["qid"], 0) for r in pool)
    candidates = [r for r in pool if seen.get(r["qid"], 0) == oldest]
    return random.choice(candidates), filt, len(rows)


def free_sample_complete(conn, profile_id):
    """Owner-approved v1.7.8 completion cap: true only when every distinct
    free-sample QID has an actual practice answer, counted across banks with
    identical revisions (free_tier.sample_progress). This is NOT an attempt
    quota: skips, repeats and display views never complete the sample, and a
    bank that cannot supply the full sample never completes. Fresh per
    request; full access always bypasses."""
    if _has_paid_access(conn, profile_id):
        return False
    from free_tier import sample_progress
    return sample_progress(conn, profile_id, current_bank_hash(conn))["complete"]


def _completed_free_practice(conn, profile_id, bh, status=200):
    """The capped free-practice response (v1.7.8): the shared completion card
    plus the per-section summary and dashboard link. Serves no question
    content and performs no writes; denied POSTs render it with 403."""
    from free_tier import completed_sample
    return render_template(
        "practice.html", bank_hash=bh, scopes=[],
        free_practice=True, free_complete=completed_sample(conn, profile_id, bh)), status


@app.route("/practice", methods=["GET"])
@login_required
def practice_home():
    conn = get_db()
    mark_stale_attempt(conn, g.profile["id"])
    bh, _ = bank_ready(conn)
    prefs = conn.execute("SELECT * FROM prefs WHERE profile_id = ?",
                         (g.profile["id"],)).fetchone()
    default_filter = prefs["default_filter"] if prefs else "all"
    if not bh:
        return render_template("practice.html", bank_hash=bh,
                               default_filter=default_filter, scopes=[],
                               seen_json="{}", progress_json="{}")
    from free_tier import free_qids
    free = not _has_paid_access(conn, g.profile['id'])
    if free_sample_complete(conn, g.profile['id']):
        return _completed_free_practice(conn, g.profile['id'], bh)
    scopes = pools_mod.pool_meta(conn, bh, g.profile["id"],
                                allowed_qids=free_qids(conn, bh) if free else None)
    seen = {sc["id"]: sc["seen"] for sc in scopes}
    progress = {sc["id"]: sc["progress"] for sc in scopes}
    return render_template(
        "practice.html", bank_hash=bh, default_filter=default_filter,
        scopes=scopes, free_practice=free,
        seen_json=json.dumps(seen), progress_json=json.dumps(progress))


@app.route("/practice/next", methods=["GET"])
@login_required
def practice_next():
    conn = get_db()
    mark_stale_attempt(conn, g.profile["id"])
    bh, _ = bank_ready(conn)
    if not bh:
        abort(404)
    # v1.7.8 completion cap: once the free sample is fully answered, no
    # further free practice initiation — any filter is refused without
    # serving question content.
    if free_sample_complete(conn, g.profile["id"]):
        return _completed_free_practice(conn, g.profile["id"], bh)
    filt = request.args.get("filter", "all")
    q, filt, pool_n = eligible_question(conn, g.profile["id"], bh, filt)
    if q is None:
        return render_template("practice.html", bank_hash=bh, no_questions=True,
                               default_filter=filt)
    q = dict(q)
    q["options"] = json.loads(q["options_json"])
    rid = conn.execute('SELECT revision_id FROM bank_memberships WHERE bank_hash=? AND qid=?', (bh,q['qid'])).fetchone()[0]
    total_answered = conn.execute(
        "SELECT COUNT(*) c FROM practice_events WHERE profile_id=? AND bank_hash=? "
        "AND outcome != 'skipped'", (g.profile["id"], bh)).fetchone()["c"]
    session_answered = conn.execute(
        "SELECT COUNT(*) c FROM practice_events WHERE profile_id=? AND bank_hash=? "
        "AND outcome != 'skipped' AND created_at > ?",
        (g.profile["id"], bh, time.time() - 86400)).fetchone()["c"]
    return render_template("question.html", q=q, filt=filt, pool_n=pool_n,
                           served_ref=sign_served(bh,q['qid'],g.profile['id']),
                           saved=quality.saved_vote(conn,g.profile['id'],rid),
                           total_answered=total_answered,
                           session_answered=session_answered)


@app.route("/practice/view", methods=["POST"])
@login_required
@auth_mod.csrf_required
def practice_view():
    q = resolve_served()
    # v1.7.8 completion cap: display acknowledgement is a practice mutation —
    # stale multi-tab acknowledgements are denied without a write.
    if free_sample_complete(get_db(), g.profile["id"]):
        return _completed_free_practice(get_db(), g.profile["id"],
                                        q['bank_hash'], status=403)
    conn = get_db()
    conn.execute('INSERT OR IGNORE INTO question_views(profile_id,qid) VALUES(?,?)',
                 (g.profile['id'], q['qid']))
    conn.commit()
    return {'status': 'saved'}


@app.route("/practice/answer", methods=["POST"])
@login_required
@auth_mod.csrf_required
def practice_answer():
    conn = get_db()
    row = resolve_served()
    bh = row['bank_hash']
    # v1.7.8 completion cap: no further free answers, graded or stored,
    # once the sample is fully answered (stale multi-tab requests included).
    if free_sample_complete(conn, g.profile["id"]):
        return _completed_free_practice(conn, g.profile["id"], bh, status=403)
    choice = request.form.get("choice", "")
    if choice not in ("A", "B", "C", "D"):
        abort(400)
    correct = choice == row["correct"]
    conn.execute(
        "INSERT INTO practice_events (profile_id, bank_hash, qid, section, domain, "
        "topic, outcome, selected, created_at, revision_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (g.profile["id"], bh, row["qid"], row["section"], row["domain"],
         row["topic"], "correct" if correct else "incorrect", choice, time.time(), row['revision_id']))
    conn.commit()
    if request.form.get('ajax') != '1':
        return practice_result_page(row, choice)
    return render_template("_feedback.html", q=row, selected=choice,
                           correct=correct, collapsed_default=True)


def practice_result_page(q, selected, message='', expand=False):
    conn = get_db()
    _, filt, pool_n = eligible_question(conn, g.profile['id'], q['bank_hash'], request.form.get('filter','all'))
    counts = conn.execute(
        "SELECT COUNT(*) AS total, COALESCE(SUM(created_at > ?),0) AS recent "
        "FROM practice_events WHERE profile_id=? AND bank_hash=? AND outcome!='skipped'",
        (time.time()-86400, g.profile['id'], q['bank_hash'])).fetchone()
    return render_template('question.html', q=q, answered=True, selected=selected,
                           correct=selected == q['correct'], filt=filt,
                           pool_n=pool_n, session_answered=counts['recent'], total_answered=counts['total'],
                           served_ref=request.form['served_ref'],
                           saved=quality.saved_vote(get_db(), g.profile['id'], q['revision_id']),
                           feedback_message=message, expand_feedback=expand)


@app.route('/practice/feedback', methods=['POST'])
@login_required
@auth_mod.csrf_required
def practice_quality_feedback():
    q = resolve_served()
    conn = get_db()
    event = conn.execute("SELECT selected FROM practice_events WHERE profile_id=? AND revision_id=? AND outcome!='skipped' ORDER BY id DESC LIMIT 1", (g.profile['id'],q['revision_id'])).fetchone()
    if not event:
        abort(409, description='Answer this question before rating it.')
    vote = request.form.get('vote')
    if vote == 'open':
        return practice_result_page(q, event['selected'], expand=True)
    if vote == 'remove':
        # An unlike only removes this learner's positive vote on the signed
        # served revision. A stale positive control cannot erase a report.
        with conn:
            conn.execute("DELETE FROM question_feedback WHERE profile_id=? AND revision_id=? AND vote='up'",
                         (g.profile['id'], q['revision_id']))
        saved = quality.saved_vote(conn, g.profile['id'], q['revision_id'])
        if request.form.get('ajax') == '1':
            return dict(status='removed' if not saved['vote'] else 'unchanged', **saved)
        return practice_result_page(q, event['selected'], 'Feedback unchanged.' if saved['vote'] else 'Feedback removed.')
    reason = request.form.get('reason')
    comment = request.form.get('comment','').strip()
    if vote not in ('up','down') or len(comment) > 2000 or (vote == 'down' and (reason not in ('factual','unrelated','confusing') or len(request.form.getlist('reason')) != 1)):
        abort(400, description='Choose one primary reason and at most 2000 comment characters.')
    if vote == 'up':
        reason, comment = None, ''
    import uuid
    now = time.time()
    with conn:
        conn.execute('INSERT INTO question_feedback(id,profile_id,revision_id,vote,reason,comment,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(profile_id,revision_id) DO UPDATE SET vote=excluded.vote,reason=excluded.reason,comment=excluded.comment,updated_at=excluded.updated_at',
                     (uuid.uuid4().hex,g.profile['id'],q['revision_id'],vote,reason,comment,now,now))
    if request.form.get('ajax') == '1':
        return dict(status='saved', **quality.saved_vote(conn,g.profile['id'],q['revision_id']))
    return practice_result_page(q, event['selected'], 'Feedback saved. Thank you.')


@app.route("/practice/skip", methods=["POST"])
@login_required
@auth_mod.csrf_required
def practice_skip():
    conn = get_db()
    row = resolve_served()
    bh = row['bank_hash']
    # v1.7.8 completion cap: skips are not practice either — no write.
    if free_sample_complete(conn, g.profile["id"]):
        return _completed_free_practice(conn, g.profile["id"], bh, status=403)
    conn.execute(
        "INSERT INTO practice_events (profile_id, bank_hash, qid, section, domain, "
        "topic, outcome, selected, created_at, revision_id) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (g.profile["id"], bh, row["qid"], row["section"], row["domain"],
         row["topic"], "skipped", None, time.time(), row['revision_id']))
    conn.commit()
    return redirect(url_for("practice_next", filter=request.form.get("filter", "all")))


# ------------------------------------------------------------------- mock exam

@app.route("/mock")
@login_required
def mock_home():
    conn = get_db()
    mark_stale_attempt(conn, g.profile["id"])
    bh, counts = bank_ready(conn)
    shortfall = analytics.quota_shortfall(counts) if bh else None
    return render_template("mock.html", bank_hash=bh, counts=counts,
                           shortfall=shortfall,
                           quotas=analytics.MOCK_QUOTAS,
                           total=analytics.MOCK_TOTAL,
                           minutes=analytics.MOCK_MINUTES)


@app.route("/mock/start", methods=["POST"])
@login_required
@auth_mod.csrf_required
def mock_start():
    conn = get_db()
    mark_stale_attempt(conn, g.profile["id"])
    bh, counts = bank_ready(conn)
    shortfall = analytics.quota_shortfall(counts) if bh else [("bank", 0, 75)]
    if shortfall:
        return redirect(url_for("mock_home"))
    qids, _ = analytics.select_mock_questions(conn, bh, g.profile["id"])
    snapshot = {"bank_hash": bh, "questions": analytics.snapshot_for(conn, bh, qids)}
    now = time.time()
    cur = conn.execute(
        "INSERT INTO attempts (profile_id, mode, status, started_at, deadline, bank_hash, snapshot_json) "
        "VALUES (?, 'mock', 'in_progress', ?, ?, ?, ?)",
        (g.profile["id"], now, now + analytics.MOCK_MINUTES * 60, bh,
         json.dumps(snapshot)))
    conn.commit()
    attempt_id = cur.lastrowid
    conn.executemany(
        "INSERT INTO attempt_items (attempt_id, qid, position) VALUES (?,?,?)",
        [(attempt_id, qid, i) for i, qid in enumerate(qids)])
    conn.commit()
    return redirect(url_for("mock_take", attempt_id=attempt_id))


@app.route("/mock/<int:attempt_id>")
@login_required
def mock_take(attempt_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM attempts WHERE id=? AND profile_id=?",
                       (attempt_id, g.profile["id"])).fetchone()
    if not row or row["status"] != "in_progress":
        # Abandoned/unknown attempts can never be resumed.
        return redirect(url_for("mock_home"))
    snapshot = json.loads(row["snapshot_json"])
    items = conn.execute(
        "SELECT qid, position, selected FROM attempt_items WHERE attempt_id=? "
        "ORDER BY position", (attempt_id,)).fetchall()
    return render_template("mock_take.html", attempt=row, snapshot=snapshot,
                           items=items,
                           flagged_qids={r["qid"] for r in conn.execute(
                               "SELECT qid FROM attempt_review_flags WHERE attempt_id=?",
                               (attempt_id,))},
                           remaining=max(0, int(row["deadline"] - time.time())))


@app.route("/mock/<int:attempt_id>/view", methods=["POST"])
@login_required
@auth_mod.csrf_required
def mock_view(attempt_id):
    conn = get_db()
    # Serialize against submission/abandonment in the shared lifecycle
    # service: the acknowledgement re-checks owned in_progress and
    # pre-deadline state inside the write lock (CC-006).
    outcome = attempt_lifecycle.record_view(
        conn, attempt_id, g.profile["id"], request.form.get("qid", ""))
    if outcome == "abandoned":
        return {"status": "abandoned"}, 409
    if outcome == "invalid":
        abort(400)
    return {"status": "saved"}


@app.route("/mock/<int:attempt_id>/flag", methods=["POST"])
@login_required
@auth_mod.csrf_required
def mock_flag(attempt_id):
    conn = get_db()
    # Serialized with submission/abandonment through the lifecycle service
    # so a delayed flag POST cannot recreate review state after cleanup
    # (CC-006; the transaction covers the status re-check and the write).
    outcome = attempt_lifecycle.save_flag(
        conn, attempt_id, g.profile["id"], request.form.get("qid", ""),
        request.form.get("flagged"))
    if outcome == "abandoned":
        return {"status": "abandoned"}, 409
    if outcome == "invalid":
        abort(400)
    return {"status": "saved", "flagged": request.form.get("flagged") == "1"}


@app.route("/mock/<int:attempt_id>/answer", methods=["POST"])
@login_required
@auth_mod.csrf_required
def mock_answer(attempt_id):
    conn = get_db()
    # CC-006: the autosave is a transaction-owned guarded write — a delayed
    # save re-checks owned in_progress membership inside the write lock and
    # can never mutate an attempt a concurrent submit/sweep ended. (The
    # deadline is deliberately not enforced here; grace + the request-time
    # sweep keep covering brief network interruptions.)
    outcome = attempt_lifecycle.save_answer(
        conn, attempt_id, g.profile["id"], request.form.get("qid", ""),
        request.form.get("choice", ""))
    if outcome == "abandoned":
        return {"status": "abandoned"}, 409
    if outcome == "invalid":
        abort(400)
    return {"status": "saved"}


@app.route("/mock/<int:attempt_id>/submit", methods=["POST"])
@login_required
@auth_mod.csrf_required
def mock_submit(attempt_id):
    conn = get_db()
    # CC-006: submission is a transaction-owned lifecycle transition. One
    # write lock covers the status re-check, the reconciliation and the
    # grading, so a delayed submit can never resurrect an attempt a
    # concurrent worker abandoned, and grading always sees the reconciled
    # saved state.
    with attempt_lifecycle.write_once(conn):
        row = attempt_lifecycle.owned_in_progress(
            conn, attempt_id, g.profile["id"])
        if row is None:
            # Abandoned/unknown, or a concurrent submit/sweep/abandonment
            # already ended this attempt: nothing reconciled, nothing
            # graded, nothing resurrected.
            return redirect(url_for("history"))
        auto = request.form.get("auto") == "1"
        now = time.time()
        # Server-side deadline enforcement with a 30s network grace window.
        if now > row["deadline"] + 30 and not auto:
            pass  # still accept; scored from saved answers
        # P1 reconciliation: the page re-sends every checked radio with the
        # submit (mock.js doSubmit). Save any that are missing server-side,
        # then verify. If anything the student selected is still unsaved,
        # block submission with an explicit message rather than grade a
        # silently-truncated exam. (Reconciliation stays inside this
        # transaction: the blocked path below returns and write_once keeps
        # exactly what was reconciled.)
        snapshot = json.loads(row["snapshot_json"])
        snap_ids = {q["id"] for q in snapshot["questions"]}
        sent = {}
        qids = request.form.getlist("qid")
        choices = request.form.getlist("choice")
        positions = request.form.getlist("position")
        for i, qid in enumerate(qids):
            if qid in snap_ids and i < len(choices):
                sent[qid] = choices[i]
                pos = int(positions[i]) if i < len(positions) and positions[i].isdigit() else 0
                conn.execute(
                    "INSERT INTO attempt_items (attempt_id, qid, position, selected) "
                    "VALUES (?,?,?,?) ON CONFLICT(attempt_id, qid) DO UPDATE SET "
                    "selected = excluded.selected",
                    (attempt_id, qid, pos, choices[i]))
        saved = {r["qid"]: r["selected"] for r in conn.execute(
            "SELECT qid, selected FROM attempt_items WHERE attempt_id=? AND "
            "selected IS NOT NULL", (attempt_id,)).fetchall()}
        missing = [qid for qid in sent if qid not in saved]
        if not auto and missing:
            placeholders = ",".join("?" * len(missing))
            positions = [r["position"] for r in conn.execute(
                "SELECT position FROM attempt_items WHERE attempt_id=? "
                f"AND qid IN ({placeholders}) ORDER BY position",
                [attempt_id] + missing)]
            app.logger.warning("submit blocked: %d unsaved answers (attempt %s)",
                               len(missing), attempt_id)
            return render_template(
                "mock_submit_blocked.html", attempt=row,
                missing_count=len(missing),
                missing_positions=positions), 409
        n_correct, n_answered = attempt_lifecycle.grade_within_transaction(
            conn, attempt_id)
    return redirect(url_for("results", attempt_id=attempt_id))


# ------------------------------------------------------- results / analytics

@app.route("/results/<int:attempt_id>")
@login_required
def results(attempt_id):
    conn = get_db()
    row = conn.execute("SELECT * FROM attempts WHERE id=? AND profile_id=?",
                       (attempt_id, g.profile["id"])).fetchone()
    if not row or row["status"] != "completed":
        return redirect(url_for("history"))
    snapshot = json.loads(row["snapshot_json"])
    items = conn.execute(
        "SELECT * FROM attempt_items WHERE attempt_id=? ORDER BY position",
        (attempt_id,)).fetchall()
    snap = {q["id"]: q for q in snapshot["questions"]}
    enriched = [dict(it, question=snap.get(it["qid"]))
                for it in items if snap.get(it["qid"])]
    score = analytics.score_attempt(
        {"total": len(items)}, [{"selected": it["selected"],
                                 "correct_flag": it["correct_flag"]}
                                for it in items])
    breakdown = analytics.attempt_breakdown(snapshot, [
        {"qid": it["qid"], "selected": it["selected"],
         "correct_flag": it["correct_flag"]} for it in items])
    topic_stats = {}
    for it in items:
        q = snap.get(it["qid"])
        if not q:
            continue
        st = topic_stats.setdefault(q["topic"], {"attempted": 0, "correct": 0})
        if it["selected"]:
            st["attempted"] += 1
            st["correct"] += 1 if it["correct_flag"] else 0
    suggestions = analytics.study_suggestions(breakdown["by_section"], topic_stats)
    return render_template("results.html", attempt=row, score=score,
                           breakdown=breakdown, suggestions=suggestions,
                           items=enriched, snapshot=snapshot)


@app.route("/analytics")
@login_required
def analytics_page():
    conn = get_db()
    mark_stale_attempt(conn, g.profile["id"])
    bh, _ = bank_ready(conn)
    stats = analytics.stored_practice_breakdown(conn, g.profile['id'], bh or '')
    exam_date = analytics.saved_exam_date(conn, g.profile['id'])
    dash = dash_mod.dashboard(conn, g.profile['id'], bh or '', exam_date=exam_date)
    action = dash['progress']['next_action']
    if action:
        action['href'] = url_for(action['endpoint'], **action['params'])
    detail = None
    if dash['mocks']['latest']:
        inputs = analytics.latest_mock_breakdown(conn, g.profile['id'], dash['mocks']['latest']['id'])
        if inputs:
            detail = dash_mod.analytics_mock_explanation(**inputs)
    view = dash_mod.analytics_practice_evidence(dash, stats)
    mock_metrics = dash_mod.analytics_mock_metrics(dash['mocks'])
    return render_template("analytics.html", stats=stats, dash=dash, view=view,
                           detail=detail, mock_metrics=mock_metrics, bank_hash=bh)


@app.route("/history")
@login_required
def history():
    conn = get_db()
    mark_stale_attempt(conn, g.profile["id"])
    rows = conn.execute(
        "SELECT id, submitted_at, score, answered, duration_s, bank_hash "
        "FROM attempts WHERE profile_id=? AND status='completed' "
        "ORDER BY submitted_at DESC", (g.profile["id"],)).fetchall()
    abandoned = conn.execute(
        "SELECT COUNT(*) c FROM attempts WHERE profile_id=? AND status='abandoned'",
        (g.profile["id"],)).fetchone()["c"]
    return render_template("history.html", attempts=rows, abandoned=abandoned)


# ------------------------------------------------------------------ options

# Promo redemption failure limiter (mirrors auth.py's login limiter): five
# failed attempts within fifteen minutes lock further redemption attempts
# for that profile. In-memory and per-process, like the login limiter; codes
# themselves are never logged.
_PROMO_FAIL_WINDOW_S = 15 * 60
_PROMO_FAIL_LIMIT = 5
_promo_failures = {}


def _promo_record_failure(profile_id, now=None):
    now = now if now is not None else time.time()
    bucket = [t for t in _promo_failures.get(profile_id, [])
              if now - t < _PROMO_FAIL_WINDOW_S]
    bucket.append(now)
    _promo_failures[profile_id] = bucket


def _promo_clear_failures(profile_id):
    _promo_failures.pop(profile_id, None)


def _promo_locked(profile_id, now=None):
    now = now if now is not None else time.time()
    bucket = [t for t in _promo_failures.get(profile_id, [])
              if now - t < _PROMO_FAIL_WINDOW_S]
    return len(bucket) >= _PROMO_FAIL_LIMIT


def _settings_context(conn, **extra):
    """Shared render context for the Settings page.

    `subscription_active` is the account's actual flag (the webhook, the
    admin menu and promo codes all write it) and drives the status band.
    `price_cents` is read from Stripe only when the account still needs a
    payment — an already-Active account never touches the price on a page
    view. `email_verified` is the authoritative current-address verification
    state read fresh here (issues #52/#53); `pending_email` shows a staged
    change. No secrets are read into the template.
    """
    row = conn.execute(
        "SELECT subscription_active, email_verified_at, pending_email"
        " FROM profiles WHERE id=?",
        (g.profile["id"],)).fetchone()
    subscription_active = bool(row and row["subscription_active"])
    email_verified = bool(row and row["email_verified_at"] is not None)
    pending_email = row["pending_email"] if row else None
    has_access = subscription_active or _has_paid_access(conn, g.profile["id"])
    price_cents = _settings_price_cents() if not has_access else None
    ctx = dict(subscription_active=subscription_active,
               has_access=has_access, price_cents=price_cents,
               email_verified=email_verified, pending_email=pending_email)
    ctx.update(extra)
    return ctx


@app.route("/options", methods=["GET", "POST"])
@login_required
def options():
    if request.method == "POST":
        auth_mod.check_csrf()
    conn = get_db()
    prefs = conn.execute("SELECT * FROM prefs WHERE profile_id=?",
                         (g.profile["id"],)).fetchone()
    if request.method == "POST":
        action = request.form.get("action")
        if action == "prefs":
            filt = request.form.get("default_filter", "all")
            if filt not in ("all", "Law", "Ethics") and filt not in analytics.SECTIONS:
                filt = "all"
            collapsed = 1 if request.form.get("rationale_collapsed") else 0
            exam_raw = request.form.get("exam_date", "").strip()
            exam_ts = None
            if exam_raw:
                try:
                    d = datetime.datetime.strptime(exam_raw, "%Y-%m-%d")
                    # store NOON UTC so the calendar date renders identically
                    # in any US timezone (midnight UTC would show the prior
                    # day west of Greenwich)
                    exam_ts = d.replace(hour=12, tzinfo=datetime.UTC).timestamp()
                except ValueError:
                    return render_template(
                        "options.html",
                        **_settings_context(conn, prefs=prefs,
                                            exam_error="Exam date must be a "
                                                       "valid date (YYYY-MM-DD).")), 400
            conn.execute(
                "UPDATE prefs SET default_filter=?, rationale_collapsed=?,"
                " exam_date=? WHERE profile_id=?",
                (filt, collapsed, exam_ts, g.profile["id"]))
            conn.commit()
        elif action == "promo_redeem":
            # Owner decision 2026-10-20: in-house one-time codes; the code
            # flips the account's Subscription flag. No Stripe calls, and
            # the submitted code is never logged (it is a bearer credential).
            # Already-entitled accounts never consume a code: the claim is
            # refused before the atomic UPDATE so the code keeps its value
            # (an admin cannot reclaim a mis-spent one).
            if _settings_context(conn)["has_access"]:
                return render_template(
                    "options.html",
                    **_settings_context(
                        conn, prefs=prefs,
                        promo_error="Your account already has Active "
                                    "Subscription or confirmed purchase "
                                    "status; this code was not used.")), 400
            if _promo_locked(g.profile["id"]):
                return render_template(
                    "options.html",
                    **_settings_context(
                        conn, prefs=prefs,
                        promo_error="Too many failed code attempts. Try "
                                    "again in a few minutes.")), 400
            status, code = db_mod.redeem_promo_code(
                conn, request.form.get("promo_code"), g.profile["id"])
            if status == "ok":
                _promo_clear_failures(g.profile["id"])
                return render_template(
                    "options.html",
                    **_settings_context(conn, prefs=prefs, promo_redeemed=code))
            _promo_record_failure(g.profile["id"])
            if status == "used":
                return render_template(
                    "options.html",
                    **_settings_context(
                        conn, prefs=prefs,
                        promo_error="This code has already been used."
                                    " Each code works once.")), 400
            return render_template(
                "options.html",
                **_settings_context(
                    conn, prefs=prefs,
                    promo_error="That code isn't valid.")), 400
        elif action == "reset_practice":
            if request.form.get("confirm") != "RESET":
                return render_template(
                    "options.html",
                    **_settings_context(conn, prefs=prefs,
                                        reset_error="Type RESET to confirm.")), 400
            bh, _ = bank_ready(conn)
            conn.execute(
                "DELETE FROM practice_events WHERE profile_id=? AND bank_hash=?",
                (g.profile["id"], bh))
            conn.commit()
            return render_template(
                "options.html", **_settings_context(conn, prefs=None,
                                                    reset_done=True))
        elif action == "delete_history":
            if request.form.get("confirm_email", "").strip().lower() != g.profile["email"].lower():
                return render_template(
                    "options.html",
                    **_settings_context(conn, prefs=prefs,
                                        delete_error="Email did not match.")), 400
            conn.execute("DELETE FROM question_views WHERE profile_id=?", (g.profile["id"],))
            conn.execute("DELETE FROM practice_events WHERE profile_id=?", (g.profile["id"],))
            conn.execute(
                "DELETE FROM attempt_items WHERE attempt_id IN "
                "(SELECT id FROM attempts WHERE profile_id=?)", (g.profile["id"],))
            conn.execute("DELETE FROM attempts WHERE profile_id=?", (g.profile["id"],))
            conn.commit()
            return render_template(
                "options.html", **_settings_context(conn, prefs=None,
                                                    delete_done=True))
        # POST fall-through (prefs action): the update above must render
        prefs = conn.execute("SELECT * FROM prefs WHERE profile_id=?",
                             (g.profile["id"],)).fetchone()
    return render_template("options.html", **_settings_context(conn, prefs=prefs))


# ------------------------------------------------------------------ admin

def admin_required(f):
    """Gate for admin-only pages: login required, plus role == 'admin'.
    Non-admins get a plain 404 (the feature doesn't exist for them)."""
    @wraps(f)
    def wrapper(*a, **kw):
        prof = current_profile()
        if not prof:
            return redirect(url_for("login", next=request.path))
        if prof.get("role") != "admin":
            abort(404)
        g.profile = prof
        g.is_admin = True
        return f(*a, **kw)
    return wrapper


@app.route('/admin/question-feedback')
@admin_required
def admin_question_feedback():
    conn = get_db()
    return render_template('question_feedback.html',
                           table=quality.table_page(conn,current_bank_hash(conn),request.args),
                           review_statuses=quality.REVIEW_STATUSES, reasons=quality.REASONS)


@app.route('/admin/banks')
@admin_required
def admin_bank_releases():
    conn = get_db()
    return render_template('admin_banks.html', active=current_bank_hash(conn),
                           banks=conn.execute('SELECT * FROM bank_imports ORDER BY imported_at DESC').fetchall())


@app.route('/admin/question-feedback/<path:qid>')
@admin_required
def admin_question_detail(qid):
    try:
        rid = int(request.args['revision']) if request.args.get('revision') else None
        detail = quality.revision_detail(get_db(),qid,rid,request.args.get('reason'))
        compare_id = int(request.args['compare']) if request.args.get('compare') else None
        comparison = quality.compare_revisions(get_db(),qid,compare_id,detail['selected']['id']) if compare_id else None
    except ValueError:
        abort(400)
    except LookupError:
        abort(404)
    return render_template('question_review.html', qid=qid, detail=detail,
                           comparison=comparison,
                           review_statuses=quality.REVIEW_STATUSES, reasons=quality.REASONS)


@app.route('/admin/question-feedback/<path:qid>/review', methods=['POST'])
@admin_required
@auth_mod.csrf_required
def admin_question_review(qid):
    try:
        rid = int(request.form.get('revision_id',''))
        quality.save_review(get_db(),qid,rid,request.form)
    except ValueError:
        abort(400,description='Choose a valid review status; fields are limited to 10000 characters.')
    except LookupError:
        abort(404)
    return redirect(url_for('admin_question_detail',qid=qid,revision=rid))


@app.route('/admin/question-feedback/<path:qid>/export', methods=['POST'])
@admin_required
@auth_mod.csrf_required
def admin_question_export(qid):
    import feedback_packets
    try:
        rid = int(request.form.get('revision_id',''))
        packet_id = feedback_packets.export_packet(get_db(),qid,rid,request.form.get('expected_fingerprint'),request.form)
    except RuntimeError:
        abort(409,description='Base fingerprint mismatch or archived base not acknowledged. Reload review.')
    except ValueError:
        abort(400,description='Valid status, requested fixes and acceptance criteria are required (10000 characters per field).')
    except LookupError:
        abort(404)
    return redirect(url_for('admin_feedback_export',packet_id=packet_id))


@app.route('/admin/question-feedback/exports/<packet_id>')
@admin_required
def admin_feedback_export(packet_id):
    packet = get_db().execute('SELECT * FROM feedback_exports WHERE id=?',(packet_id,)).fetchone()
    if not packet:
        abort(404)
    return render_template('feedback_export.html',packet=packet)


@app.route('/admin/question-feedback/exports/<packet_id>/download')
@admin_required
def admin_feedback_download(packet_id):
    packet = get_db().execute('SELECT markdown FROM feedback_exports WHERE id=?',(packet_id,)).fetchone()
    if not packet:
        abort(404)
    response = make_response(packet['markdown'])
    response.headers['Content-Type']='text/markdown; charset=utf-8'
    response.headers['Content-Disposition']='attachment; filename="question-review-'+packet_id+'.md"'
    response.headers['Cache-Control']='private, no-store'
    return response


@app.route('/admin/banks/activate', methods=['POST'])
@admin_required
@auth_mod.csrf_required
def admin_bank_activate():
    if request.form.get('confirm') != 'yes':
        abort(400, description='Explicit confirmation required.')
    import question_quality as quality
    try:
        quality.activate(get_db(), request.form.get('bank_hash', ''), request.form.get('expected_active') or None)
    except RuntimeError:
        abort(409, description='Active bank changed. Reload before confirming.')
    except (ValueError, importer_mod.ImportRejected):
        abort(400, description='Only a complete validated PASS bank can be activated.')
    return redirect(url_for('admin_bank_releases'))


@app.route("/admin")
@admin_required
def admin_settings():
    conn = get_db()
    search = request.args.get("search", "").strip()[:200]
    users = db_mod.all_profiles(conn, search=search or None)
    # Issue #54: per-row (i) popover lists completed-change previous
    # addresses. Admin-only surface; learners never receive this data.
    return render_template("admin.html", users=users,
                           search=search,
                           email_history=db_mod.email_history_map(conn),
                           admin_email=g.profile["email"],
                           action_error=None)


# Promotions (owner request 2026-10-20): one-time codes live on their own
# admin tab instead of under Users.
@app.route("/admin/promotions")
@admin_required
def admin_promotions():
    conn = get_db()
    return render_template("admin_promotions.html",
                           admin_email=g.profile["email"],
                           promo_codes=db_mod.all_promo_codes(conn),
                           promo_error=None)


# Actions that change only the admin-visible subscription state. They keep
# the self/owner protection but are NOT subject to the last-admin rule:
# that rule exists for role changes and its wording would be wrong here.
_SUBSCRIPTION_ACTIONS = ("activate_subscription", "deactivate_subscription")


def _admin_action_guard(conn, action=None):
    """Shared guards for admin POSTs (CSRF is checked by the caller).
    Returns (error, profile_id): error is None exactly when the target is a
    valid, self-safe, demotable account.

    `action` is optional. When it is a subscription toggle the last-admin
    rule is skipped (it protects role changes, and its error text would be
    wrong for a subscription). Every other action keeps the previous
    behavior and the previous messages.
    """
    target_id = request.form.get("user_id", "")
    if not target_id.isdigit():
        return "Unknown user.", None
    pid = int(target_id)
    row = conn.execute(
        "SELECT email, role FROM profiles WHERE id=?", (pid,)).fetchone()
    if not row:
        return "Unknown user.", None
    if row["email"] == g.profile["email"] or \
            db_mod.is_owner_email(row["email"]):
        return ("You cannot change the owner account's role or status.", None)
    if action not in _SUBSCRIPTION_ACTIONS and row["role"] == "admin" and \
            conn.execute("SELECT COUNT(*) c FROM profiles WHERE role='admin'"
                         ).fetchone()["c"] <= 1:
        return ("This is the last admin account — promote another admin "
                "first.", None)
    return None, pid


@app.route("/admin/action", methods=["POST"])
@admin_required
@auth_mod.csrf_required
def admin_action():
    conn = get_db()
    action = request.form.get("action")
    err, pid = _admin_action_guard(conn, action=action)
    if err is None:
        if action == "disable":
            db_mod.set_user_disabled(conn, pid, True)
        elif action == "enable":
            db_mod.set_user_disabled(conn, pid, False)
        elif action == "make_admin":
            db_mod.set_user_role(conn, pid, "admin")
        elif action == "make_standard":
            db_mod.set_user_role(conn, pid, "standard")
        elif action == "activate_subscription":
            db_mod.set_subscription_active(conn, pid, True)
        elif action == "deactivate_subscription":
            db_mod.set_subscription_active(conn, pid, False)
        else:
            err = "Unknown action."
    if err:
        users = db_mod.all_profiles(conn, search=request.args.get("search", "").strip()[:200] or None)
        return render_template("admin.html", users=users,
                               search=request.args.get("search", "").strip()[:200],
                               admin_email=g.profile["email"],
                               promo_codes=db_mod.all_promo_codes(conn),
                               action_error=err,
                               promo_error=None), 400
    return redirect(url_for("admin_settings"))

# Promo codes (owner decision 2026-10-20): the owner issues one-time codes
# from this page; a learner redeems them on the Settings Subscription tab.
# Codes change the account's Subscription flag only. Codes are bearer
# credentials for that change and are never written to logs.
@app.route("/admin/promo", methods=["POST"])
@admin_required
@auth_mod.csrf_required
def admin_promo_create():
    conn = get_db()
    status, _code_norm = db_mod.create_promo_code(
        conn, request.form.get("code", ""), g.profile["email"])
    if status == "ok":
        return redirect(url_for("admin_promotions"))
    if status == "duplicate":
        err = "That promo code already exists. Codes must be unique."
    else:
        err = ("Promo code not created: use at most 64 characters with no "
               "spaces.")
    return render_template("admin_promotions.html",
                           admin_email=g.profile["email"],
                           promo_codes=db_mod.all_promo_codes(conn),
                           promo_error=err), 400


MAX_AVATAR_BYTES = avatar_uploads.MAX_AVATAR_BYTES


def _phone_valid(phone):
    """Lenient: 7-15 digits after stripping common separators."""
    if phone is None:
        return True
    digits = re.sub(r"[\s().+-]", "", phone)
    return digits == "" or (digits.isdigit() and 7 <= len(digits) <= 15)


@app.route("/profile", methods=["GET", "POST"])
@login_required
def profile():
    if request.method == "POST":
        # Set before CSRF accesses request.form and parses multipart data.
        # Scoped to Profile: do not constrain webhook or exam payloads.
        request.max_content_length = 3 * 1024 * 1024
        auth_mod.check_csrf()
    conn = get_db()
    prof = conn.execute("SELECT * FROM profiles WHERE id=?",
                        (g.profile["id"],)).fetchone()
    has_avatar = prof["avatar"] is not None
    ctx = {
        "profile_row": prof, "has_avatar": has_avatar,
        "profile_saved": False, "password_saved": False,
        "profile_error": None, "password_error": None,
        "avatar_error": None,
        "email_verified": prof["email_verified_at"] is not None,
        "pending_email": prof["pending_email"],
    }
    if request.method == "POST":
        action = request.form.get("action")
        if action == "details":
            first = (request.form.get("first_name") or "").strip()[:100]
            last = (request.form.get("last_name") or "").strip()[:100]
            phone = (request.form.get("phone") or "").strip()[:32] or None
            email = auth_mod.normalize_email(request.form.get("email"))
            if not first or not last:
                ctx.update(profile_error="First and last name are required.")
            elif not _phone_valid(phone):
                ctx.update(profile_error="Enter a valid phone number.")
            else:
                try:
                    auth_mod.validate_email_format(email)
                except auth_mod.ValidationError as exc:
                    ctx.update(profile_error=str(exc))
                else:
                    _profile_details_save(conn, ctx, first, last, phone,
                                          email)
        elif action == "password":
            cur = request.form.get("current_password") or ""
            new = request.form.get("new_password") or ""
            confirm = request.form.get("new_password2") or ""
            prof_now = conn.execute("SELECT * FROM profiles WHERE id=?",
                                    (g.profile["id"],)).fetchone()
            if not prof_now["password_hash"] or \
                    not auth_mod.verify_password(prof_now["password_hash"], cur):
                ctx.update(password_error="Your current password is incorrect.")
            elif new != confirm:
                ctx.update(password_error="New passwords do not match.")
            else:
                err = auth_mod.password_rule_error(new)
                if err:
                    ctx.update(password_error=err)
                else:
                    token = db_mod.change_password_and_rotate_session(
                        conn, g.profile["id"], prof_now["password_hash"],
                        session.get("token"), auth_mod.hash_password(new))
                    if token is None:
                        ctx.update(password_error=(
                            "Your account changed. Sign in again and retry."))
                    else:
                        session.clear()
                        session["token"] = token
                        session["csrf"] = auth_mod.csrf_token()
                        session.permanent = True
                        ctx.update(password_saved=True)
        elif action == "avatar":
            f = request.files.get("photo")
            if request.form.get("remove") == "1":
                conn.execute("UPDATE profiles SET avatar=NULL, avatar_mime=NULL WHERE id=?",
                             (g.profile["id"],))
                conn.commit()
                return redirect(url_for("profile"))
            if f is None or not f.filename:
                ctx.update(avatar_error="Choose a photo to upload.")
            else:
                blob = f.read(MAX_AVATAR_BYTES + 1)
                if len(blob) > MAX_AVATAR_BYTES:
                    ctx.update(avatar_error="Photo is too large (max 2 MB).")
                else:
                    try:
                        mime = avatar_uploads.validated_mime(blob, f.mimetype)
                    except ValueError:
                        ctx.update(avatar_error=(
                            "Use a valid PNG, JPEG, WebP, or GIF image "
                            "(up to 4096 pixels per side)."))
                    else:
                        conn.execute("UPDATE profiles SET avatar=?, avatar_mime=? WHERE id=?",
                                     (blob, mime, g.profile["id"]))
                        conn.commit()
                        ctx.update(has_avatar=True, profile_row=conn.execute(
                            "SELECT * FROM profiles WHERE id=?",
                            (g.profile["id"],)).fetchone())
    return render_template("profile.html", **ctx)


def _profile_details_save(conn, ctx, first, last, phone, email):
    """Save profile details, treating an email edit as the issue #20 change:
    reauthentication + a verified replacement before recovery moves.

    - No email edit: names/phone save as before; verified/pending untouched
      (a no-op or case-normalized same address is NOT a change — issues
      #51/#54 never stage or record one).
    - Email edit: stores a PENDING replacement and mails its verification
      link. The login ID, recovery address and admin history change only
      when the token is consumed; submitting alone is never a completed
      transition.
    """
    profile = ctx["profile_row"]
    email_changed = email != profile["email"]
    if not email_changed:
        conn.execute(
            "UPDATE profiles SET first_name=?, last_name=?, phone=?"
            " WHERE id=?", (first, last, phone, g.profile["id"]))
        conn.commit()
        ctx.update(profile_saved=True, profile_row=conn.execute(
            "SELECT * FROM profiles WHERE id=?",
            (g.profile["id"],)).fetchone())
        return
    password = request.form.get("current_password") or ""
    if not password or not auth_mod.verify_password(
            profile["password_hash"], password):
        ctx["profile_error"] = (
            "Enter your current password to change your email address.")
        return
    status = db_mod.set_pending_email(conn, g.profile["id"], email)
    if status == "in_use":
        ctx["profile_error"] = "That email address is already in use."
        return
    # issue #24's shared send throttle bounds repeat staging churn; the
    # refusal text is the same for every block reason (no signal leakage).
    allowed, _reason = db_mod.recovery_send_allowed(
        conn, _recovery_source(), email, "verify")
    if not allowed:
        ctx["profile_error"] = (
            "We recently sent you a verification email. Please wait a minute "
            "and check your inbox before requesting another.")
        return
    ctx["profile_saved"] = True
    ctx["profile_row"] = conn.execute(
        "SELECT * FROM profiles WHERE id=?",
        (g.profile["id"],)).fetchone()
    ctx["pending_email"] = ctx["profile_row"]["pending_email"]
    ctx["email_verify_sent"] = True
    token, _exp = db_mod.create_email_verification(
        conn, g.profile["id"], email)
    try:
        mailer_mod.verification_email(
            email, f"{mailer_mod.BASE_URL}/verify-email/{token}")
    except mailer_mod.SendError:
        # Delivery failure does not mark anything verified; the staged
        # change stays and the learner can resend from Profile.
        app.logger.warning("verification email send failed for email change")
        ctx["email_verify_sent"] = False
        ctx["email_verify_failed"] = True
    # The security notice has independent delivery status. On staging it
    # is intentionally blocked; that must not misreport a successful
    # verification send as failed (nor suppress this notice in production).
    try:
        mailer_mod.email_change_requested_email(ctx["profile_row"]["email"])
    except mailer_mod.SendError:
        app.logger.warning("email-change requested notice failed to send")


@app.route("/profile/resend-verification", methods=["POST"])
@login_required
@auth_mod.csrf_required
def profile_resend_verification():
    """Re-request the verification email (issue #52).

    Authenticated + CSRF; always targets the signed-in account's own
    unverified address (pending replacement first, else the current
    address) — a form can never aim it at an arbitrary recipient. Sends
    verification-only content through the same shared throttle as every
    other send.
    """
    conn = get_db()
    row = conn.execute(
        "SELECT email, email_verified_at, pending_email, password_hash"
        " FROM profiles WHERE id=?", (g.profile["id"],)).fetchone()
    target = row["pending_email"] or row["email"]
    already = row["email_verified_at"] is not None and not row["pending_email"]
    if already:
        return redirect(url_for("profile"))
    allowed, _reason = db_mod.recovery_send_allowed(
        conn, _recovery_source(), target, "verify")
    if allowed:
        token, _exp = db_mod.create_email_verification(
            conn, g.profile["id"], target)
        try:
            mailer_mod.verification_email(
                target, f"{mailer_mod.BASE_URL}/verify-email/{token}")
        except mailer_mod.SendError:
            app.logger.warning("verification resend failed")
            # Review fix: the error rerender shows the account's REAL
            # state (verified pill + avatar) instead of hardcoded False.
            fresh = conn.execute(
                "SELECT * FROM profiles WHERE id=?",
                (g.profile["id"],)).fetchone()
            return render_template(
                "profile.html",
                profile_row=fresh,
                has_avatar=fresh["avatar"] is not None,
                profile_saved=False,
                password_saved=False, profile_error=None,
                password_error=None, avatar_error=None,
                email_verified=fresh["email_verified_at"] is not None,
                pending_email=fresh["pending_email"],
                email_verify_failed=True), 200
    # Coalesced repeats get the same neutral confirmation (no provider talk,
    # no token); the live link from the last send still works.
    return redirect(url_for("profile_verify_notice"))


@app.route("/profile/verify-notice")
@login_required
def profile_verify_notice():
    """Plain post-resend status line on Profile — nothing about delivery
    internals or tokens."""
    conn = get_db()
    prof = conn.execute("SELECT * FROM profiles WHERE id=?",
                        (g.profile["id"],)).fetchone()
    return render_template(
        "profile.html", profile_row=prof,
        has_avatar=prof["avatar"] is not None,
        profile_saved=False, password_saved=False,
        profile_error=None, password_error=None, avatar_error=None,
        email_verified=prof["email_verified_at"] is not None,
        pending_email=prof["pending_email"],
        resend_sent=True)


@app.route("/verify-email/<token>")
def verify_email(token):
    """Consume a single-use verification link (issue #51).

    Tokens are bound to one exact account AND one exact normalized target
    address; superseded, tampered, expired and reused links all land on the
    same neutral invalid page and change nothing. Token consumption and the
    bound state transition are ONE transaction end-to-end (review B1: the
    old two-commit shape let a concurrent failure burn the token without
    completing, or complete a binding it had read before the lock): a valid
    completion atomically converts the staged replacement into the login
    address (history records the previous address, stale password-reset
    authority dies) or stamps the current address verified.
    """
    conn = get_db()
    try:
        outcome, target, old_email = \
            db_mod.consume_and_apply_email_verification(conn, token)
    except Exception:
        app.logger.warning("verification link processing failed")
        raise
    if outcome == "changed":
        try:
            mailer_mod.email_changed_notice_email(old_email, target)
        except mailer_mod.SendError:
            app.logger.warning("email-changed notice failed to send")
        return render_template("verify_email_success.html",
                               current_email=target, changed=True)
    if outcome == "verified":
        return render_template("verify_email_success.html",
                               current_email=target, changed=False)
    return render_template("verify_email_invalid.html"), 404


@app.route("/profile/avatar")
@login_required
def profile_avatar():
    conn = get_db()
    row = conn.execute("SELECT avatar, avatar_mime FROM profiles WHERE id=?",
                       (g.profile["id"],)).fetchone()
    if not row or row["avatar"] is None:
        abort(404)
    from flask import send_file
    from io import BytesIO
    response = send_file(BytesIO(row["avatar"]),
                         mimetype=row["avatar_mime"] or "image/png")
    response.headers["X-Content-Type-Options"] = "nosniff"
    response.headers["Cache-Control"] = "private, no-store"
    return response


# ------------------------------------------------------------- source PDFs

SOURCE_PDFS = {
    "bbs-laws-regulations.pdf",
    "nasw-code-of-ethics.pdf",
    "580501-lcsw-exam-outline.pdf",
    "580506-lcsw-sample-questions.pdf",
}
SOURCE_DIR = os.environ.get(
    "LCSW_SOURCES_DIR",
    os.path.abspath(os.path.join(os.path.dirname(__file__), "sources")),
)


@app.route("/sources/<name>")
@login_required
def source_pdf(name):
    """Original bytes for the reader/download; auth and whitelist are shared."""
    if name not in SOURCE_PDFS:
        abort(404)
    path = os.path.join(SOURCE_DIR, name)
    if not os.path.isfile(path):
        abort(404)
    from flask import send_file
    # Fetch/PDF.js can consume an attachment response without navigating. Keep
    # attachment disposition for the no-JS link and the explicit original download.
    response = send_file(path, as_attachment=True, download_name=name,
                         mimetype="application/pdf")
    response.headers["Cache-Control"] = "private, no-store"
    response.headers["X-Content-Type-Options"] = "nosniff"
    return response


@app.route("/profiles-report")
@admin_required
def profiles_report():
    """JSON summary of all profiles for the owner's dashboard button.

    Admin-only: ordinary accounts must never receive other users' activity.
    """
    conn = get_db()
    rows = conn.execute(
        """
        SELECT p.id, p.email,
               (SELECT MAX(created_at) FROM sessions s WHERE s.profile_id = p.id)
                   AS last_login,
               (SELECT MAX(created_at) FROM practice_events e WHERE e.profile_id = p.id)
                   AS last_practice,
               (SELECT MAX(submitted_at) FROM attempts a
                WHERE a.profile_id = p.id AND a.status = 'submitted') AS last_mock_done,
               (SELECT MAX(started_at) FROM attempts a WHERE a.profile_id = p.id)
                   AS last_mock_start,
               (SELECT outcome || ' (' || section || ') ' || qid FROM practice_events e
                WHERE e.profile_id = p.id ORDER BY created_at DESC, id DESC LIMIT 1)
                   AS last_practice_detail
        FROM profiles p ORDER BY p.id
        """
    ).fetchall()

    out = []
    for r in rows:
        events = [
            (r["last_practice"], "Practice answer " + (r["last_practice_detail"] or "")),
            (r["last_mock_done"], "Submitted mock exam"),
            (r["last_mock_start"], "Started mock exam"),
            (r["last_login"], "Signed in"),
        ]
        events = [(t, d) for t, d in events if t is not None]
        if events:
            last_t, last_desc = max(events, key=lambda x: x[0])
        else:
            last_t, last_desc = None, "No activity"
        out.append({
            "email": r["email"],
            "last_login": r["last_login"],
            "last_activity": last_t,
            "last_activity_desc": last_desc,
        })
    return {"profiles": out}


def _auto_import_bank(conn, root=None):
    """Import every bank release under banks/<program>/*.json on first run.

    Existing banks (by hash) are a no-op; only the FIRST import into an empty
    DB bootstraps the active release — and that boot is deliberately the
    canonical original release, never chosen by plain lexicographic filename
    order (banks/lcsw-law-ethics-300/ sorts before banks/lcsw-law-ethics/
    because '-' < '/'), never a newer release, and never a re-point of an
    existing DB. Import does not publish; activation stays an explicit admin
    compare-and-swap on /admin/banks. A rejected bank prints a warning and the
    remaining releases still import so one bad file can not hide the others.
    """
    if root is None and os.environ.get("LCSW_SHOWCASE") == "1":
        return
    candidates = _bank_release_paths(root)
    if not candidates:
        print("no bank files found; skipping auto-import")
        return
    for path in candidates:
        try:
            bh, counts, imported = importer_mod.import_bank(path, conn)
            state = "imported" if imported else "already present"
            print(f"bank {bh} [{state}]: {counts}")
        except importer_mod.ImportRejected as exc:
            print(f"BANK IMPORT REJECTED for {path}:\n{exc}", file=sys.stderr)


CANONICAL_RELEASE_DIR = "lcsw-law-ethics"  # the original 227 release


def _bank_release_paths(root=None):
    """Every release JSON under banks/<program>/, canonical release first.

    The canonical original release must come first because, on an empty DB,
    the first successful import bootstraps the active_bank pointer. Items in
    fixture directories and files named fixture-* are deliberately skipped.
    """
    root = root or os.path.dirname(__file__)

    def order(path):
        program = os.path.basename(os.path.dirname(path))
        fixture = (program in ("fixtures", "fixture")
                   or os.path.basename(path).startswith("fixture"))
        canonical = 0 if program == CANONICAL_RELEASE_DIR else 1
        return (fixture, canonical, path)

    return sorted((path for path in glob.glob(
        os.path.join(root, "banks", "*", "*.json")) if not order(path)[0]),
        key=order)


# ----------------------------------------------------------- stripe payments
#
# One-time purchase of a digital product via Stripe-hosted Checkout.
# See docs/contracts/payments.md for the product rules and the reasoning
# behind each choice. The load-bearing rule: FULFILLMENT IS WEBHOOK-DRIVEN.
# The success page only DISPLAYS state; it never grants access, because a
# customer can pay and close the browser before the return page loads.

import stripe_payments as stripe_pay


@app.route("/checkout", methods=["POST"])
@login_required
@auth_mod.csrf_required
def checkout():
    """Create a Stripe Checkout Session and redirect the learner to it.

    Requires CSRF (it is a POST that starts a purchase) and a signed-in
    account (the purchase is attached to that account).
    """
    if not stripe_pay.is_configured():
        return render_template(
            "purchase.html", error="Payments are not available right now.",
            configured=False, price_cents=None, currency=None,
            has_access=False), 503
    conn = get_db()
    prof = g.profile
    if _has_paid_access(conn, prof["id"]):
        return render_template(
            "purchase.html", error="This account already has a confirmed purchase or an Active Subscription.",
            configured=True, price_cents=None, currency=None,
            has_access=True), 409
    # Authoritative email-verification gate (issue #53): read fresh from the
    # profile row at request time — never browser/session state. Covers every
    # Checkout creation/reuse entry point: a crafted POST, a stale tab or a
    # direct request cannot bypass it, and a denial creates no checkout
    # session below and writes no local purchase row.
    fresh = conn.execute(
        "SELECT email_verified_at FROM profiles WHERE id=?",
        (prof["id"],)).fetchone()
    if not fresh or fresh["email_verified_at"] is None:
        return render_template(
            "options.html",
            **_settings_context(conn, prefs=None,
                                verification_block=True)), 403
    # The success URL carries the Checkout Session id so the return page
    # can show the learner what happened. The session id is not a secret,
    # but the session URL is — the success page never renders the full
    # session URL, only its id. The origin comes from LCSWBASE_URL (the
    # configured https origin), not from a request-derived url_for: with
    # this app behind edge proxies, url_for(_external=True) resolved a
    # plain-http URL that Stripe rejected (staging 502, 2026-10-20).
    try:
        base = stripe_pay.public_base_url()
        success_url = base + "/purchase/complete" + \
            "?session_id={CHECKOUT_SESSION_ID}"
        cancel_url = base + "/app"
        previous = conn.execute(
            "SELECT * FROM purchases WHERE profile_id=? AND product_key=? ORDER BY id DESC LIMIT 1",
            (prof["id"], stripe_pay.PRODUCT_KEY)).fetchone()
        if previous and previous["status"] == "pending":
            existing = stripe_pay.retrieve_session(previous["stripe_session_id"])
            if existing["status"] == "open" and existing["url"]:
                return redirect(existing["url"], code=303)
            if existing["status"] == "complete":
                return redirect(url_for("purchase_complete", session_id=existing["id"]), code=303)
            if existing["status"] != "expired":
                raise stripe_pay.StripeError("Checkout is still being confirmed.")
            db_mod.mark_purchase_failed(conn, previous["stripe_session_id"])
        session = stripe_pay.create_checkout_session(
            prof, success_url, cancel_url,
            previous_session_id=previous["stripe_session_id"] if previous else None)
    except stripe_pay.StripeNotConfigured:
        return render_template(
            "purchase.html", error="Payments are not available right now.",
            configured=False, price_cents=None, currency=None,
            has_access=False), 503
    except stripe_pay.StripeError:
        return render_template(
            "purchase.html",
            error="We could not start checkout. Please try again.",
            configured=True, price_cents=None, currency=None,
            has_access=False), 502
    # Record the ATTEMPT so an abandoned checkout is visible, and so the
    # webhook has a row to flip to 'paid'.
    db_mod.create_pending_purchase(
        conn, prof["id"], session["id"],
        product_key=stripe_pay.PRODUCT_KEY,
        stripe_price_id=stripe_pay.price_id())
    return redirect(session["url"], code=303)


@app.route("/purchase")
@login_required
def purchase():
    """The buy page: what the product costs and what is included."""
    conn = get_db()
    has_access = _has_paid_access(conn, g.profile["id"])
    fresh = conn.execute(
        "SELECT email_verified_at FROM profiles WHERE id=?",
        (g.profile["id"],)).fetchone()
    email_verified = bool(fresh and fresh["email_verified_at"] is not None)
    price_cents = None
    if stripe_pay.is_configured():
        price_cents = _active_price_cents()
    return render_template("purchase.html", error=None,
                           configured=stripe_pay.is_configured(),
                           price_cents=price_cents, currency="usd",
                           has_access=has_access,
                           email_verified=email_verified)


@app.route("/purchase/complete")
@login_required
def purchase_complete():
    """The return page after a successful payment.

    It DISPLAYS the outcome; it does not grant access. Access is granted
    by the webhook handler, which may not have arrived yet when the
    customer gets here — so the page says what is happening and re-checks
    the local purchase record.
    """
    conn = get_db()
    session_id = (request.args.get("session_id") or "").strip()
    purchase_row = None
    if session_id:
        purchase_row = db_mod.purchase_for_session(conn, session_id)
        if purchase_row and purchase_row["profile_id"] != g.profile["id"]:
            abort(404)
    has_access = _has_paid_access(conn, g.profile["id"])
    paid = bool(purchase_row and purchase_row["status"] == "paid")
    return render_template("purchase_complete.html",
                           paid=paid, has_access=has_access,
                           subscription_active=bool(conn.execute(
                               "SELECT subscription_active FROM profiles WHERE id=?",
                               (g.profile["id"],)).fetchone()["subscription_active"]),
                           pending=bool(purchase_row) and purchase_row["status"] == "pending",
                           payment_state=(purchase_row or {}).get("status"),
                           session_id=session_id,
                           amount_cents=(purchase_row or {}).get("amount_cents"),
                           currency=(purchase_row or {}).get("currency") or "usd")


@app.route("/webhooks/stripe", methods=["POST"])
def stripe_webhook():
    """Receive Stripe events and fulfill purchases.

    NOT behind the session login (Stripe has no session) and NOT behind
    CSRF (Stripe does not send our form token). It authenticates by
    VERIFYING THE SIGNATURE over the RAW body, which is the only thing
    that makes an untrusted request safe to act on.

    The raw body must be read before anything parses it. Flask's
    get_data() caches the bytes, and the SDK verifies those exact bytes.
    """
    payload = request.get_data()
    signature = request.headers.get("Stripe-Signature", "")
    try:
        event = stripe_pay.construct_event(payload, signature)
    except stripe_pay.StripeError:
        # A bad or missing signature is a client error, not a server
        # error. Never grant access on an unverified event.
        return {"error": "invalid signature"}, 400
    conn = get_db()
    try:
        result = stripe_pay.fulfill_event(event, conn)
    except Exception:
        # An unexpected failure must not 200 — Stripe would then treat
        # the event as delivered and stop retrying.
        app.logger.error("stripe event %s -> handler failed", getattr(event, "type", "?"))
        return {"error": "handler failed"}, 500
    # The event type and outcome are safe to log. No key, no secret, no
    # card, and no full session URL.
    app.logger.info("stripe event %s -> %s", getattr(event, "type", "?"), result)
    return {"status": "ok", "result": result}, 200


# Settings-page display cache: the price is read from Stripe at most once
# per _PRICE_TTL_S, and a FAILED read is remembered for _PRICE_FAIL_TTL_S,
# so a Stripe outage cannot leave one settings request blocking a worker per
# visitor. Checkout and the purchase page always re-read live (the contract
# forbids a guessed or stale price there); only the Settings display
# readback is cached.
_PRICE_TTL_S = 60
_PRICE_FAIL_TTL_S = 30
_price_cache = {"ok": False, "value": None, "at": 0.0}


def _settings_price_cents():
    """TTL-cached price readback for the Settings page display only."""
    now = time.time()
    fresh = now - _price_cache["at"]
    if fresh < _PRICE_TTL_S and (_price_cache["ok"] or fresh < _PRICE_FAIL_TTL_S):
        return _price_cache["value"] if _price_cache["ok"] else None
    cents = _active_price_cents()
    _price_cache.update({"ok": cents is not None, "value": cents, "at": now})
    return cents


def _active_price_cents():
    """The amount the active Price will charge, in cents.

    Read from Stripe so the page never shows a stale or hardcoded price.
    Returns None when the price cannot be read — the page then shows no
    amount rather than a wrong one.
    """
    try:
        return stripe_pay.active_price()
    except (stripe_pay.StripeError, stripe_pay.StripeNotConfigured):
        return None


def _has_paid_access(conn, profile_id):
    """Fresh full-access and checkout eligibility read; never session-cached.

    Either a paid purchase or a manual Active Subscription prevents another
    checkout. Purchase history does not override current Subscription display.
    """
    if db_mod.has_paid_access(conn, profile_id):
        return True
    row = conn.execute(
        "SELECT subscription_active FROM profiles WHERE id=?",
        (profile_id,)).fetchone()
    return bool(row and row["subscription_active"])


if __name__ == "__main__":
    conn = connect()
    init_db(conn)
    from db import (add_identity_columns, add_subscription_column,
                    add_purchases_table, add_promo_codes_table,
                    add_email_verification_columns,
                    add_email_verification_tables, bootstrap_first_admin)
    add_identity_columns(conn)
    add_subscription_column(conn)
    add_purchases_table(conn)
    add_promo_codes_table(conn)
    add_email_verification_columns(conn)
    add_email_verification_tables(conn)
    bootstrap_first_admin(conn)
    prune_sessions(conn)
    _auto_import_bank(conn)
    conn.close()
    app.run(host="0.0.0.0", port=int(os.environ.get("LCSW_PORT", "8756")),
            debug=False)
