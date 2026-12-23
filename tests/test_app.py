"""Automated tests for the LCSW study web app.

Run:  python -m pytest tests/ -q
Covers the original 16 acceptance areas (RESEARCH-AND-DESIGN §3.4) plus the
account system: registration with password policy, login (enumeration-safe),
lockout, and CSRF. Uses the synthetic fixture bank only.
"""
import json
import os
import re
import sys
import time

import pytest

WEBAPP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, WEBAPP)

os.environ.setdefault("LCSW_DB_PATH", os.path.join(WEBAPP, "data", "test.sqlite3"))

import db as db_mod  # noqa: E402
import importer as importer_mod  # noqa: E402
import analytics  # noqa: E402
import auth as auth_mod  # noqa: E402

os.environ.setdefault("LCSW_SECRET_KEY", "test-secret")


def _csrf(client):
    """Extract the CSRF token from any page carrying the auth-form pattern."""
    for path in ("/register", "/login"):
        page = client.get(path)
        m = re.search(r'name="csrf_token" value="([^"]+)"',
                      page.data.decode())
        if m:
            return m.group(1)
    raise AssertionError("no CSRF token found on auth pages")


def _mk_app(tmp_path, monkeypatch, bank="fixtures/fixture-bank.json"):
    import app as app_mod
    # App bootstrap must never import the canonical bank into fixture QA.
    monkeypatch.setattr(app_mod, '_auto_import_bank', lambda conn: None)
    dbfile = tmp_path / "app.sqlite3"
    monkeypatch.setenv("LCSW_DB_PATH", str(dbfile))
    monkeypatch.setattr(db_mod, "DB_PATH", str(dbfile))
    conn = db_mod.connect(str(dbfile))
    db_mod.init_db(conn)
    db_mod.add_identity_columns(conn)
    if bank:
        bank_path = os.path.join(WEBAPP, bank)
        bh, counts, _ = importer_mod.import_bank(bank_path, conn)
    else:
        bh, counts = None, []
    conn.close()
    app_mod.app.config["TESTING"] = True
    app_mod.app.secret_key = "test-secret"
    app_mod.app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
    return app_mod.app.test_client(), bh


def _signup(client, email="a@example.com", password="Password1",
            first="A", last="User", how_heard=""):
    """Full registration; returns the POST response."""
    return client.post("/register", data={
        "csrf_token": _csrf(client),
        "first_name": first, "last_name": last,
        "email": email, "password": password, "password2": password,
        "how_heard": how_heard,
    }, follow_redirects=False)


def _signup_verified(client, **kwargs):
    """Fixture that registers AND verifies the synthetic account through the
    real combined welcome link (issue #53's gate reads authoritative state,
    so fixtures exercising checkout must be verified for real, not by
    weakening the default)."""
    import mailer as mailer_mod
    sent = []
    original = mailer_mod.send_email

    def capture(recipient, subject, html, inline_logo=True, message_type=None):
        sent.append(html)
        return "fixture-email-id"

    mailer_mod.send_email = capture
    try:
        response = _signup(client, **kwargs)
        token = sent[-1].split("/verify-email/", 1)[1].split('"', 1)[0]
        assert client.get(f"/verify-email/{token}").status_code == 200
    finally:
        mailer_mod.send_email = original
    return response


def _login(client, email, password="Password1"):
    return client.post("/login", data={
        "csrf_token": _csrf(client),
        "email": email, "password": password,
    }, follow_redirects=False)


def _signup_paid(client, **kwargs):
    """Explicit full-access fixture; real registration still defaults to Free."""
    response = _signup(client, **kwargs)
    with client.session_transaction() as sess:
        with db_mod.connect() as conn:
            profile = db_mod.profile_for_session(conn, sess['token'])
            db_mod.set_subscription_active(conn, profile['id'], True)
    return response


def _answer_form(client, qid, letter, filt="all"):
    """Practice answer payload incl. CSRF (the route is csrf_required)."""
    html = client.get("/practice/next?filter=" + filt).data.decode()
    m = re.search(r'name="csrf_token" value="([^"]+)"', html)
    # Fixture tests intentionally grade a specified item, not necessarily
    # the queue head. Issue the same exact served reference as the renderer.
    import app as app_mod
    with client.session_transaction() as sess:
        profile = db_mod.profile_for_session(db_mod.connect(), sess['token'])
    with app_mod.app.test_request_context():
        conn = app_mod.get_db()
        served_ref = app_mod.sign_served(importer_mod.current_bank(conn), qid, profile['id'])
    return {"csrf_token": m.group(1) if m else "", "qid": qid,
            "served_ref": served_ref, "ajax": "1",
            "choice": letter, "filter": filt, "last": qid}


# ------------------------------------------------------- registration/login

def test_register_page_renders_all_fields(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    page = c.get("/register")
    html = page.data.decode()
    assert page.status_code == 200
    for label in ("First name", "Last name", "Email address", "Password",
                  "Re-enter Password", "How did you hear about us?"):
        assert label in html, label
    for name in ("first_name", "last_name", "email", "password",
                 "password2", "how_heard", "csrf_token"):
        assert f'name="{name}"' in html, name
    assert ">Sign up<" in html


def test_login_page_renders(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    page = c.get("/login")
    html = page.data.decode()
    assert page.status_code == 200
    assert 'name="email"' in html and 'name="password"' in html
    assert 'name="csrf_token"' in html
    assert "/register" in html  # cross-link


def test_register_success_creates_and_signs_in(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    r = _signup(c)
    assert r.status_code == 302 and r.headers["Location"].endswith("/app")
    page = c.get("/app")
    assert page.status_code == 200  # session works
    assert b"a@example.com" in page.data
    conn = db_mod.connect()
    row = conn.execute("SELECT * FROM profiles WHERE email='a@example.com'").fetchone()
    conn.close()
    assert row["first_name"] == "A" and row["last_name"] == "User"
    assert row["password_hash"] and row["password_hash"].startswith(("pbkdf2:", "scrypt:"))
    # prefs row auto-created
    conn = db_mod.connect()
    p = conn.execute("SELECT COUNT(*) c FROM prefs WHERE profile_id=?",
                     (row["id"],)).fetchone()["c"]
    conn.close()
    assert p == 1


def test_new_account_starts_without_an_active_subscription(tmp_path, monkeypatch):
    """A freshly registered account has no active subscription: the admin
    Users table shows it as Inactive until an admin (or a future payment
    confirmation) activates it."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="fresh-sub@example.com")
    conn = db_mod.connect()
    row = conn.execute(
        "SELECT subscription_active FROM profiles WHERE email=?",
        ("fresh-sub@example.com",)).fetchone()
    conn.close()
    assert row is not None
    assert row["subscription_active"] == 0


def test_register_rejects_missing_fields(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    base = {"csrf_token": _csrf(c), "first_name": "A", "last_name": "U",
            "email": "x@example.com", "password": "Password1",
            "password2": "Password1", "how_heard": ""}
    for drop in ("first_name", "last_name", "email", "password", "password2"):
        data = {k: v for k, v in base.items() if k != drop}
        r = c.post("/register", data=data)
        assert r.status_code == 400, drop
        conn = db_mod.connect()
        n = conn.execute("SELECT COUNT(*) c FROM profiles").fetchone()["c"]
        conn.close()
        assert n == 0, drop
    # blank strings count as missing too
    r = c.post("/register", data={**base, "first_name": "  "})
    assert r.status_code == 400


def test_register_rejects_invalid_email_format(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    for bad in ("not-an-email", "a@b", "a b@example.com", "@example.com",
                "user@.com"):
        r = c.post("/register", data={
            "csrf_token": _csrf(c), "first_name": "A", "last_name": "U",
            "email": bad, "password": "Password1", "password2": "Password1"})
        assert r.status_code == 400, bad
    conn = db_mod.connect()
    assert conn.execute("SELECT COUNT(*) c FROM profiles").fetchone()["c"] == 0
    conn.close()


def test_register_duplicate_email_case_insensitive(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="User@Example.com")
    r = c.post("/register", data={
        "csrf_token": _csrf(c), "first_name": "B", "last_name": "C",
        "email": "user@example.com", "password": "Password2",
        "password2": "Password2"})
    assert r.status_code == 400
    assert b"already exists" in r.data
    conn = db_mod.connect()
    rows = conn.execute("SELECT email FROM profiles").fetchall()
    conn.close()
    assert [x["email"] for x in rows] == ["user@example.com"]  # normalized


def test_register_password_policy(tmp_path, monkeypatch):
    cases = [
        ("Ab1defg", "at least"),          # 7 chars, would pass categories
        ("abcdefgh", "two of"),           # 1 category
        ("ABCDEFGH", "two of"),
        ("12345678", "two of"),
        ("abcdefg!", "two of"),           # symbol not a category
        ("aB1", "at least"),              # 3 chars, 3 categories
        ("abcdefgh1", None),              # lower+number, 9 chars
        ("ABCDEFG1", None),               # upper+number
        ("abcDEF12", None),               # mixed + number
        ("abcdefG1!", None),              # symbol present but harmless
    ]
    for i, (pw, expect) in enumerate(cases):
        c, _ = _mk_app(tmp_path / f"case{i}", monkeypatch)
        r = c.post("/register", data={
            "csrf_token": _csrf(c), "first_name": "A", "last_name": "U",
            "email": f"p{i}@example.com", "password": pw, "password2": pw})
        if expect:
            assert r.status_code == 400, (pw, r.status_code)
            assert expect.encode() in r.data, pw
        else:
            assert r.status_code == 302, (pw, r.status_code)


def test_register_password_mismatch(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    r = c.post("/register", data={
        "csrf_token": _csrf(c), "first_name": "A", "last_name": "U",
        "email": "m@example.com", "password": "Password1",
        "password2": "Password2"})
    assert r.status_code == 400
    assert b"do not match" in r.data
    conn = db_mod.connect()
    assert conn.execute("SELECT COUNT(*) c FROM profiles").fetchone()["c"] == 0
    conn.close()


def test_password_stored_hashed_not_plaintext(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c, password="SecretPW99")
    conn = db_mod.connect()
    row = conn.execute(
        "SELECT password_hash FROM profiles WHERE email='a@example.com'"
    ).fetchone()
    conn.close()
    stored = row["password_hash"]
    assert "SecretPW99" not in stored
    assert auth_mod.verify_password(stored, "SecretPW99")
    assert not auth_mod.verify_password(stored, "secretPW99")
    # salts are per-hash: two users with the same password get different hashes
    _signup2 = _signup(c, email="b@example.com", password="SecretPW99")
    assert _signup2.status_code == 302
    conn = db_mod.connect()
    h2 = conn.execute(
        "SELECT password_hash FROM profiles WHERE email='b@example.com'"
    ).fetchone()["password_hash"]
    conn.close()
    assert stored != h2


def test_register_normalizes_email_and_how_heard_optional(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    r = _signup(c, email="  Theo@Example.COM  ")
    assert r.status_code == 302
    conn = db_mod.connect()
    row = conn.execute("SELECT email, how_heard FROM profiles").fetchone()
    conn.close()
    assert row["email"] == "theo@example.com"
    r2 = _signup(c, email="b@example.com", how_heard="Google search")
    assert r2.status_code == 302
    conn = db_mod.connect()
    row = conn.execute(
        "SELECT how_heard FROM profiles WHERE email='b@example.com'").fetchone()
    conn.close()
    assert row["how_heard"] == "Google search"


def test_email_format_not_enforced_client_side_only(tmp_path, monkeypatch):
    """Server must reject what a crafted POST can bypass client validation on."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    r = c.post("/register", data={
        "csrf_token": _csrf(c), "first_name": "A", "last_name": "U",
        "email": "bad<br>@example.com", "password": "Password1",
        "password2": "Password1"})
    assert r.status_code == 400


# ---------------------------------------------------------------- login

def test_login_unknown_email_generic_error(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    r = _login(c, "nobody@example.com", "Whatever1")
    assert r.status_code == 401
    assert b"Email or password is incorrect." in r.data
    # never auto-creates a profile
    conn = db_mod.connect()
    assert conn.execute("SELECT COUNT(*) c FROM profiles").fetchone()["c"] == 0
    conn.close()


def test_login_wrong_password_generic_error(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c, password="Password1")
    r = _login(c, "a@example.com", "WrongPW9")
    assert r.status_code == 401
    # wording identical to unknown-email (no enumeration oracles)
    unknown = _login(c, "ghost@example.com", "WrongPW9")
    assert b"Email or password is incorrect." in r.data
    assert b"Email or password is incorrect." in unknown.data
    # and neither leaks whether the account exists via differing form echoes
    assert (b'name="email" value=' in r.data) == (b'name="email" value=' in unknown.data)


def test_login_legacy_profile_without_password(tmp_path, monkeypatch):
    """Profiles created before passwords existed must not authenticate and
    must not leak whether they exist."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    conn = db_mod.connect()
    db_mod.get_or_create_profile(conn, "legacy@example.com")
    conn.close()
    r = _login(c, "legacy@example.com", "Whatever1")
    assert r.status_code == 401
    assert b"Email or password is incorrect." in r.data


def test_login_success_and_logout(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c)
    c.post("/logout", data={"csrf_token": _csrf(c)})
    r = _login(c, "a@example.com", "Password1")
    assert r.status_code == 302
    assert r.headers["Location"].endswith("/app")
    assert c.get("/app").status_code == 200
    r = c.post("/logout", data={"csrf_token": _csrf(c)}, follow_redirects=False)
    assert r.status_code == 302
    # after logout, study pages redirect
    assert c.get("/app").status_code == 302


def test_email_only_login_no_longer_creates_accounts(tmp_path, monkeypatch):
    """Regression: the old email-only gate must be gone."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    r = c.post("/login", data={"csrf_token": _csrf(c),
                               "email": "newuser@example.com"})
    assert r.status_code == 401
    conn = db_mod.connect()
    assert conn.execute("SELECT COUNT(*) c FROM profiles").fetchone()["c"] == 0
    conn.close()


def test_lockout_after_repeated_failures(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c, password="Password1")
    for _ in range(5):
        r = _login(c, "a@example.com", "WrongPW9")
        assert r.status_code == 401
    # 6th attempt, even with the correct password, is locked out
    r = _login(c, "a@example.com", "Password1")
    assert r.status_code == 401
    assert b"Too many failed attempts" in r.data
    # a different email is unaffected
    _signup2 = c.post("/register", data={
        "csrf_token": _csrf(c), "first_name": "B", "last_name": "U",
        "email": "b@example.com", "password": "Password2",
        "password2": "Password2"})
    assert _signup2.status_code == 302


def test_csrf_missing_rejected(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    r = c.post("/login", data={"email": "a@example.com", "password": "Password1"})
    assert r.status_code == 400
    r = c.post("/register", data={
        "first_name": "A", "last_name": "U", "email": "a@example.com",
        "password": "Password1", "password2": "Password1"})
    assert r.status_code == 400
    r = c.post("/logout", data={})
    assert r.status_code == 400


def test_cookie_flags(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    r = _signup(c)
    cookie = r.headers.get("Set-Cookie", "")
    assert "HttpOnly" in cookie and "SameSite=Lax" in cookie
    assert "Secure" not in cookie  # LCSW_COOKIE_SECURE unset in tests


def test_logout_forms_carry_csrf(tmp_path, monkeypatch):
    """Regression: header-dropdown and drawer logout forms shipped without
    CSRF tokens, so logout 400'd ('Invalid or missing CSRF token').
    Nav redesign: one logout form now (sidenav footer)."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c)
    for page_path in ("/app", "/practice", "/history"):
        html = c.get(page_path).data.decode()
        # the sidenav logout form exists with a token
        forms = re.findall(
            r'<form method="post" action="/logout"[^>]*>(.*?)</form>',
            html, re.S)
        assert len(forms) >= 1, page_path
        for form in forms:
            assert 'name="csrf_token"' in form, (page_path, form[:80])
    # logout itself works via those tokens
    tok = _csrf(c)
    r = c.post("/logout", data={"csrf_token": tok}, follow_redirects=False)
    assert r.status_code == 302


def test_csrf_enforced_on_state_changing_routes(tmp_path, monkeypatch):
    """All state-changing POSTs must reject tokenless requests (they used to
    be open — logout 400'd only because it *had* a check while its forms
    didn't have tokens; these routes had checks nowhere)."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c)
    # practice answer without token
    r = c.post("/practice/answer", data={"qid": "FIX-001", "choice": "A"})
    assert r.status_code == 400
    # mock start without token
    r = c.post("/mock/start", data={})
    assert r.status_code == 400
    # options POST without token
    r = c.post("/options", data={"action": "prefs", "default_filter": "all"})
    assert r.status_code == 400


# ------------------------------------------------- protected endpoints

def test_cannot_reach_study_pages_without_account(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    for path in ("/app", "/practice", "/mock", "/history", "/options", "/analytics"):
        r = c.get(path)
        assert r.status_code == 302 and "/login" in r.headers["Location"], path
    assert c.get("/profiles-report").status_code == 302  # now login-walled


def test_landing_public_root_routes(tmp_path, monkeypatch):
    """/ is the public landing signed-out and redirects signed-in users to /app."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    page = c.get("/")
    assert page.status_code == 200
    html = page.data.decode()
    assert "ClickCert" in html and "/register" in html and "/login" in html
    # signed-in users skip the marketing page
    _signup(c)
    r = c.get("/", follow_redirects=False)
    assert r.status_code == 302 and r.headers["Location"].endswith("/app")
    assert c.get("/app").status_code == 200


def test_cannot_view_other_accounts_results(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup_paid(c)
    c.post("/mock/start", data={"csrf_token": _csrf(c)})
    conn = db_mod.connect()
    aid = db_mod.active_attempt(conn, 1)["id"]
    conn.close()
    c.post(f"/mock/{aid}/submit", data={"csrf_token": _csrf(c), "auto": "1"})
    c.post("/logout", data={"csrf_token": _csrf(c)})
    _signup_paid(c, email="b@example.com", password="Password2", first="B")
    r = c.get(f"/results/{aid}", follow_redirects=False)
    assert r.status_code == 302  # redirected away — not b's result


# ------------------------------------------------------------------ practice

def test_practice_reveal_and_rationale_toggle(tmp_path, monkeypatch):
    """Post-answer response: state payload (options decorate, no banner) +
    collapsed rationale. Owner spec 2026-10: banner removed."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c)
    page = c.get("/practice/next?filter=all")
    html = page.data.decode()
    # answers must NOT be in the page before submission
    assert "rationale" not in html.split('id="choice-group"')[1].split("</fieldset>")[0]
    # question page itself must NOT contain the old feedback banner
    assert 'class="feedback' not in html.split('id="fb-region"')[0]
    r = c.post("/practice/answer", data=_answer_form(c, "FIX-001", "A"))
    html = r.data.decode()
    # payload: leading JSON state, no banner divs
    assert html.lstrip().startswith("{")
    assert '"correct"' in html and '"sel"' in html
    assert 'class="feedback' not in html
    assert "The answer is" not in html
    assert "Show rationale" in html          # collapsed by default
    assert "<details" in html and "open" not in html.split("<details")[1][:20]
    assert "Source:" in html                 # inside the collapsed details


def test_practice_answer_payload_correct_and_wrong(tmp_path, monkeypatch):
    """Owner spec: correct answer -> {'correct': true, 'sel': letter};
    wrong -> also carries 'key' so JS can green-light the right option."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c)
    # FIX-001's correct letter:
    row = db_mod.connect().execute(
        "SELECT correct FROM question_bank WHERE qid='FIX-001'").fetchone()
    key = row["correct"]
    r_ok = c.post("/practice/answer", data=_answer_form(c, "FIX-001", key))
    body = r_ok.data.decode()
    assert body.lstrip().startswith('{"correct": true') or \
        body.lstrip().startswith('{"correct": true,')
    # wrong answer on a fresh repeat (route picks a question; force via qid)
    import json as _json
    conn = db_mod.connect()
    other = conn.execute(
        "SELECT qid, correct FROM question_bank WHERE qid!='FIX-001'").fetchone()
    conn.close()
    wrong = "A" if other["correct"] != "A" else "B"
    r_bad = c.post("/practice/answer", data=_answer_form(c, other["qid"], wrong))
    body2 = r_bad.data.decode()
    st = _json.loads(body2.split("}")[0] + "}")
    assert st["correct"] is False
    assert st["sel"] == wrong and st["key"] == other["correct"]


def test_practice_skip_not_incorrect(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c)
    html = c.get("/practice/next?filter=all").data.decode()
    tok = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    c.post("/practice/skip", data=_answer_form(c, 'FIX-001', 'A'))
    conn = db_mod.connect()
    rows = conn.execute("SELECT outcome FROM practice_events").fetchall()
    conn.close()
    assert [r["outcome"] for r in rows] == ["skipped"]


def test_practice_no_immediate_repeat(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c)
    ids = []
    for _ in range(5):
        page = c.get("/practice/next?filter=all")
        qid = page.data.decode().split('data-qid="')[1].split('"')[0]
        ids.append(qid)
        c.post("/practice/answer", data=_answer_form(c, qid, "A"))
    assert len(set(ids)) == 5  # no repeats with 75 items available


# ------------------------------------------------------------------- mock

def test_mock_selects_exact_quotas_unique(tmp_path, monkeypatch):
    c, bh = _mk_app(tmp_path, monkeypatch)
    conn = db_mod.connect()
    qids, shortfall = analytics.select_mock_questions(conn, bh)
    conn.close()
    assert shortfall == []
    assert len(qids) == 75 and len(set(qids)) == 75
    from collections import Counter
    conn = db_mod.connect()
    rows = conn.execute(
        f"SELECT section FROM question_bank WHERE qid IN ({','.join('?'*75)})", qids
    ).fetchall()
    conn.close()
    assert Counter(r["section"] for r in rows) == Counter(analytics.MOCK_QUOTAS)


def test_mock_hides_answers_until_submit(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup_paid(c)
    c.post("/mock/start", data={"csrf_token": _csrf(c)})
    conn = db_mod.connect()
    attempt = db_mod.active_attempt(conn, 1)
    conn.close()
    aid = attempt["id"]
    page = c.get(f"/mock/{aid}")
    html = page.data.decode()
    # the exam body (after the navigator, before review content) must not
    # contain the answer key: no rationale text, no correct letters marked
    body = html.lower().split('aria-label="question navigator"')[1].split("</main>")[0]
    assert "rationale" not in body
    assert "correct answer" not in body
    # snapshot JSON must not leak into the page (it contains the key)
    assert "snapshot_json" not in html
    # the word rationale may appear in the page-wide About modal prose; what
    # matters is that no actual rationale content is in the exam body (above).


def test_mock_timer_auto_submit_and_deadline_enforced(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup_paid(c)
    c.post("/mock/start", data={"csrf_token": _csrf(c)})
    conn = db_mod.connect()
    attempt = db_mod.active_attempt(conn, 1)
    aid = attempt["id"]
    # simulate time expiry: deadline passed
    conn.execute("UPDATE attempts SET deadline = ? WHERE id = ?", (time.time() - 5, aid))
    conn.commit()
    conn.close()
    # submitting after deadline still completes and scores
    r = c.post(f"/mock/{aid}/submit", data={"csrf_token": _csrf(c), "auto": "1"},
               follow_redirects=True)
    assert r.status_code == 200
    conn = db_mod.connect()
    row = conn.execute("SELECT status FROM attempts WHERE id=?", (aid,)).fetchone()
    conn.close()
    assert row["status"] == "completed"


def test_mock_abandoned_on_reload_or_navigation(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup_paid(c)
    c.post("/mock/start", data={"csrf_token": _csrf(c)})
    conn = db_mod.connect()
    aid = db_mod.active_attempt(conn, 1)["id"]
    conn.close()
    # any other page visit abandons it
    c.get("/app")  # any app page visit marks stale attempts
    conn = db_mod.connect()
    row = conn.execute("SELECT status FROM attempts WHERE id=?", (aid,)).fetchone()
    conn.close()
    assert row["status"] == "abandoned"
    # and it cannot be resumed
    r = c.get(f"/mock/{aid}", follow_redirects=True)
    assert b"Mock Exam" in r.data
    # abandoned never appears in history
    page = c.get("/history")
    assert b"View Results" not in page.data


def test_tab_switch_does_not_abandon(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup_paid(c)
    c.post("/mock/start", data={"csrf_token": _csrf(c)})
    conn = db_mod.connect()
    aid = db_mod.active_attempt(conn, 1)["id"]
    conn.close()
    # tab switching sends no request: the attempt stays in_progress
    conn = db_mod.connect()
    row = conn.execute("SELECT status FROM attempts WHERE id=?", (aid,)).fetchone()
    conn.close()
    assert row["status"] == "in_progress"
    # and answering still works after time passes (clock is server-side)
    time.sleep(0.1)
    r = c.post(f"/mock/{aid}/answer",
               data={"csrf_token": _csrf(c), "qid": "FIX-001", "choice": "A", "position": 0})
    assert r.status_code == 200


def test_early_submit_warns(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup_paid(c)
    c.post("/mock/start", data={"csrf_token": _csrf(c)})
    conn = db_mod.connect()
    aid = db_mod.active_attempt(conn, 1)["id"]
    conn.close()
    page = c.get(f"/mock/{aid}")
    html = page.data.decode()
    assert "unanswered" in html and "counted as incorrect" in html
    # early-submit warning is the app's OWN modal (not a native confirm()):
    # mock_take.html ships the dialog markup; mock.js fills the unanswered
    # count,Cancel returns to the exam, "Submit anyway" submits for real.
    tpl = open(os.path.join(WEBAPP, "templates", "mock_take.html")).read()
    js = open(os.path.join(WEBAPP, "static", "mock.js")).read()
    assert 'id="submit-confirm-modal"' in tpl and "role=\"dialog\"" in tpl
    assert "aria-modal" in tpl
    assert 'id="submit-confirm-cancel"' in tpl and 'id="submit-confirm-go"' in tpl
    assert "unanswered" in js and "openConfirm(" in js
    assert "window.confirm(" not in js  # native dialog fully replaced
    assert "doSubmit(false)" in js      # confirm resolves to the real submit


def test_mock_qnav_collapsed_by_default_with_toggle(tmp_path, monkeypatch):
    """Owner mockup: qnav ships collapsed; chevron toggles it (aria-expanded
    flips, collapsed class moves); center progress label sits over the bar."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup_paid(c)
    c.post("/mock/start", data={"csrf_token": _csrf(c)})
    conn = db_mod.connect()
    aid = db_mod.active_attempt(conn, 1)["id"]
    conn.close()
    html = c.get(f"/mock/{aid}").data.decode()
    assert 'class="qnav collapsed"' in html
    assert 'id="qnav-toggle"' in html and 'aria-expanded="false"' in html
    assert 'aria-controls="qnav"' in html
    # center progress: label + track + fill exist inside .mock-progress
    assert 'class="answered-label' in html or 'id="answered-count"' in html
    assert 'progress-track' in html and 'progress-fill' in html
    # the answered-count span lives INSIDE the .mock-progress wrapper
    wrap = re.search(r'<div class="mock-progress"[^>]*>(.*?)</div>\s*<button', html, re.S)
    assert wrap and 'id="answered-count"' in wrap.group(1)
    # chevron has an icon and flips via CSS on aria-expanded (style.css)
    css = open(os.path.join(WEBAPP, "static", "style.css")).read()
    assert '.qnav-toggle[aria-expanded="true"] .chev-icon' in css
    assert ".qnav.collapsed" in css and "max-height: 0" in css


def test_mock_qnav_toggle_state_names(tmp_path, monkeypatch):
    """mock.js must toggle the collapsed class + aria states (no inline HTML
    changes server-side); the toggle handler keys off data-open."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    js = open(os.path.join(WEBAPP, "static", "mock.js")).read()
    assert 'qnav.dataset.open' in js
    assert 'classList.toggle("collapsed"' in js
    assert 'aria-expanded' in js
    # progress fill width driven by answered count
    assert 'progressFill.style.width' in js


def test_mock_radio_names_unique_per_question(tmp_path, monkeypatch):
    """Regression: the options loop shadowed Jinja's loop.index, so every
    question's radios were named a1-a4 (all four selectable in one question)
    and data-pos pointed at the wrong navigator button."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup_paid(c)
    c.post("/mock/start", data={"csrf_token": _csrf(c)})
    conn = db_mod.connect()
    aid = db_mod.active_attempt(conn, 1)["id"]
    conn.close()
    html = c.get(f"/mock/{aid}").data.decode()
    # each question block owns exactly one radio group, named by question number
    names = re.findall(r'name="a(\d+)"', html)
    positions = re.findall(r'<input[^>]*data-pos="(\d+)"', html)
    assert len(names) == 300  # 75 questions x 4 options
    assert names == sorted(names, key=int)  # a1,a1,a1,a1,a2,a2,...
    assert len(set(names)) == 75            # one group per question
    # ids must be globally unique (no q1-A appearing twice)
    ids = re.findall(r'id="(q\d+-[ABCD])"', html)
    assert len(set(ids)) == 300
    # data-pos must map 1..75 in order, 4 radios each
    assert [int(p) for p in positions] == sorted(int(p) for p in positions)
    assert set(positions) == {str(i) for i in range(1, 76)}


def test_history_opens_correct_saved_results(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup_paid(c)
    c.post("/mock/start", data={"csrf_token": _csrf(c)})
    conn = db_mod.connect()
    aid = db_mod.active_attempt(conn, 1)["id"]
    conn.close()
    c.post(f"/mock/{aid}/submit", data={"csrf_token": _csrf(c), "auto": "1"})
    page = c.get(f"/results/{aid}")
    html = page.data.decode()
    assert "Mock Exam Results" in html
    assert "1A. Consent" in html  # section names render
    # a different email cannot see it
    c.post("/logout", data={"csrf_token": _csrf(c)})
    _signup_paid(c, email="b@example.com", password="Password2", first="B")
    r = c.get(f"/results/{aid}")
    assert r.status_code == 302  # redirected away — not b's result


def test_review_renders_choice_rows_with_result_state(tmp_path, monkeypatch):
    """Mock review uses the practice result elements (owner spec 2026-10-05):
    full option rows with the same classes as practice; no
    'Your answer/Correct answer' text pair; unanswered -> neutral rows."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup_paid(c)
    c.post("/mock/start", data={"csrf_token": _csrf(c)})
    conn = db_mod.connect()
    aid = db_mod.active_attempt(conn, 1)["id"]
    # pick items: one answered-correct, one answered-wrong, one unanswered
    rows = conn.execute(
        "SELECT ai.qid, qb.correct FROM attempt_items ai "
        "JOIN attempts a ON a.id=ai.attempt_id "
        "JOIN question_bank qb ON qb.bank_hash=a.bank_hash AND qb.qid=ai.qid "
        "WHERE ai.attempt_id=? ORDER BY ai.position LIMIT 3", (aid,)).fetchall()
    conn.close()
    q_ok, key_ok = rows[0]["qid"], rows[0]["correct"]
    q_bad = rows[1]["qid"]
    wrong_letter = "A" if rows[1]["correct"] != "A" else "B"
    # answer via the autosave route (tokened POST, same as mock.js autosave)
    tok = _csrf(c)
    for qid, letter, pos in ((q_ok, key_ok, 1), (q_bad, wrong_letter, 2)):
        r = c.post(f"/mock/{aid}/answer", data={
            "csrf_token": tok, "qid": qid, "choice": letter, "position": pos})
        assert r.status_code == 200
    c.post(f"/mock/{aid}/submit", data={"csrf_token": _csrf(c), "auto": "1"})
    html = c.get(f"/results/{aid}").data.decode()
    # old text-pair summary is gone
    assert "Your answer:" not in html
    assert "Correct answer:" not in html
    # option rows render inside the review list (fieldset.choices-review)
    assert 'class="choices-review"' in html
    assert html.count('choice-has-result') >= 2  # at least one ok + one bad
    # rows all render 4 options per reviewed question
    assert html.count('data-letter=') >= 3 * 4
    # glyph classes exist
    assert "glyph-x" in html and "glyph-check" in html


def test_review_unanswered_items_have_no_result_state(tmp_path, monkeypatch):
    """Unanswered review items: options render neutral (no result classes)."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup_paid(c)
    c.post("/mock/start", data={"csrf_token": _csrf(c)})
    conn = db_mod.connect()
    aid = db_mod.active_attempt(conn, 1)["id"]
    conn.close()
    c.post(f"/mock/{aid}/submit", data={"csrf_token": _csrf(c), "auto": "1"})
    html = c.get(f"/results/{aid}").data.decode()
    # nothing answered => no decorated rows at all
    assert "choice-has-result" not in html
    assert "choices-review" in html          # rows still render plainly
    assert "Unanswered (counted as incorrect)" in html


def test_analytics_zero_attempts_and_unanswered(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup_paid(c)
    # start and immediately submit: 0 answered
    c.post("/mock/start", data={"csrf_token": _csrf(c)})
    conn = db_mod.connect()
    aid = db_mod.active_attempt(conn, 1)["id"]
    conn.close()
    c.post(f"/mock/{aid}/submit", data={"csrf_token": _csrf(c), "auto": "1"})
    page = c.get(f"/results/{aid}")
    html = page.data.decode()
    assert "0 / 75" in html
    assert "0 answered" in html and "75 unanswered" in html
    assert "insufficient data" in html


def test_historical_replay_after_bank_update(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup_paid(c)
    c.post("/mock/start", data={"csrf_token": _csrf(c)})
    conn = db_mod.connect()
    aid = db_mod.active_attempt(conn, 1)["id"]
    conn.close()
    c.post(f"/mock/{aid}/submit", data={"csrf_token": _csrf(c), "auto": "1"})
    before = c.get(f"/results/{aid}").data
    # change the live bank (simulating a bank update) and re-import
    fixture = json.load(open(os.path.join(WEBAPP, "fixtures/fixture-bank.json")))
    fixture["bank_version"] = "FIXTURE-2.0"
    fixture["items"][0]["stem"] = "REVISED STEM — bank changed"
    fixture["items"][0]["correct"] = "B" if fixture["items"][0]["correct"] != "B" else "C"
    new_path = str(tmp_path / "fixture-bank-v2.json")
    json.dump(fixture, open(new_path, "w"))
    conn = db_mod.connect()
    importer_mod.import_bank(new_path, conn)
    conn.close()
    after = c.get(f"/results/{aid}").data
    assert before == after  # snapshot replay is byte-identical


def test_non_pass_never_imported(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    fixture = json.load(open(os.path.join(WEBAPP, "fixtures/fixture-bank.json")))
    fixture["items"][0]["status"] = "REVISE"
    bad = str(tmp_path / "bad-bank.json")
    json.dump(fixture, open(bad, "w"))
    with pytest.raises(importer_mod.ImportRejected):
        conn = db_mod.connect()
        importer_mod.import_bank(bad, conn)
        conn.close()


def test_short_bank_disables_mock_with_shortfall(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    fixture = json.load(open(os.path.join(WEBAPP, "fixtures/fixture-bank.json")))
    fixture["items"] = [i for i in fixture["items"] if i["section"] != "1A"][:5]
    for i, item in enumerate(fixture["items"]):
        item["section"] = "1A"
        item["id"] = f"SHORT-{i}"
    fixture["items"][0]["domain"] = "Law"
    short = str(tmp_path / "short-bank.json")
    json.dump(fixture, open(short, "w"))
    conn = db_mod.connect()
    importer_mod.import_bank(short, conn)
    conn.close()
    _signup_paid(c)
    page = c.get("/mock")
    html = page.data.decode()
    assert "Mock exam unavailable" in html
    assert "5 available; 12 needed" in html
    assert 'type="submit" class="primary"' not in html
    # and /mock/start refuses to create an attempt
    c.post("/mock/start", data={"csrf_token": _csrf(c)})
    conn = db_mod.connect()
    n = conn.execute("SELECT COUNT(*) c FROM attempts").fetchone()["c"]
    conn.close()
    assert n == 0

# ------------------------------------------------- sidenav shell regression

def test_sidenav_shell_renders_with_header_and_state_class(tmp_path, monkeypatch):
    """App shell: fixed 66px icon rail below a full-width app header; hover
    expands it as an overlay (no collapse toggle). Owner mockup 2026-10-05:
    brand lives in the header (not the sidenav), title group centered with
    the exam tag, profile card sits at the TOP of the nav."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c)
    html = c.get("/app").data.decode()
    assert 'class="app-shell"' in html
    assert '<header class="app-header">' in html
    assert 'id="sidenav"' in html
    assert 'id="sn-open"' in html                # mobile hamburger
    assert '<h1 class="page-title"' in html
    # brand inside the header, before the title group
    head = html[html.index('class="app-header"'):html.index("</header>")]
    assert 'class="brand logo-lockup"' in head
    assert 'ClickCert' in head
    assert 'header-title-group' in head
    assert 'California LCSW' in head             # exam tag w/ separator
    assert 'header-sep' in head
    # sidenav: NO logo head anymore; user card precedes the primary nav
    sn = html[html.index('id="sidenav"'):html.index("</aside>")]
    assert 'sidenav-head' not in sn
    assert "logo-lockup" not in sn
    user_pos = sn.index('id="sidenav-user-card"')
    nav_pos = sn.index('id="sidenav-nav"')
    theme_pos = sn.index('id="theme-toggle"')
    assert user_pos < nav_pos < theme_pos        # card above nav, theme last zone
    # no user chip left in the bottom zone
    foot = sn[sn.index("sidenav-foot"):]
    assert 'sidenav-user' not in foot


def test_theme_aware_bulb_is_inline_svg(tmp_path, monkeypatch):
    """The sidebar bulb must be an inline <svg> whose ink fills use
    currentColor (theme-reactive), not a baked <img> — dark mode made the
    baked charcoal bulb invisible on the dark sidebar."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c)
    html = c.get("/app").data.decode()
    assert '<svg class="logo-mark"' in html
    assert 'fill="currentColor"' in html
    # no baked <img> bulb inside the sidenav
    import re as _re
    sidenav_block = _re.search(r'<aside class="sidenav".*?</aside>', html, _re.S)
    assert sidenav_block, "sidenav missing"
    assert "<img" not in sidenav_block.group(0)
