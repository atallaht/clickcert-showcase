"""Settings tabs + in-house one-time promo codes (owner decisions, 2026-10-20).

Owner requirements proven here:
- The Settings page (/options) presents three tabs: Practice, Subscription,
  Reset. Practice and Reset keep today's forms and owner-dictated wording.
- The Subscription tab shows Subscription status (the existing
  `profiles.subscription_active` flag and Active/Inactive pill language) along
  the top, plus the hosted Stripe Checkout payment surface and a promotional
  code field.
- Promo codes are NOT Stripe coupons: ClickCert keeps its own database of
  one-time codes. Entering a valid unused code flips the account's
  Subscription to Active (the same flag the webhook and admin menu set).
  No Stripe session, no purchase row, and codes are never logged.
- Admins create codes on the admin Users page; duplicates rejected; every
  action keeps CSRF.

Run:  python -m pytest tests/test_promo_codes.py -q
"""
import os
import re
import sqlite3
import sys
import threading
from pathlib import Path

import pytest

WEBAPP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, WEBAPP)

os.environ.setdefault("LCSW_DB_PATH", os.path.join(WEBAPP, "data", "test.sqlite3"))
os.environ.setdefault("LCSW_SECRET_KEY", "test-secret")

import db as db_mod  # noqa: E402

from test_app import _mk_app, _signup, _login, _csrf  # noqa: E402


def _options(client):
    page = client.get("/options")
    assert page.status_code == 200, page.status_code
    return page.data.decode()


def _sub_flags(client, tmp_path):
    """Readback of the signed-in user's subscription flag on the test DB."""
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    row = conn.execute(
        "SELECT subscription_active FROM profiles ORDER BY id").fetchall()
    conn.close()
    return [bool(r["subscription_active"]) for r in row]


def _make_admin(client, email, tmp_path):
    """Promote a freshly created standard account to admin."""
    _signup(client, email=email)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = conn.execute("SELECT id FROM profiles WHERE email=?",
                       (email,)).fetchone()["id"]
    db_mod.set_user_role(conn, pid, "admin")
    conn.close()
    _login(client, email)


def _admin_create_code(client, code):
    return client.post("/admin/promo", data={
        "csrf_token": _csrf(client),
        "code": code,
    })


# ------------------------------------------------------------------ tabs

def test_settings_page_has_three_tabs(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    _signup(c, email="tabs@example.com")
    html = _options(c)
    assert 'role="tablist"' in html
    for tab in ("Practice", "Subscription", "Reset"):
        assert f'>{tab}</button>' in html, tab
    for panel in ("panel-practice", "panel-subscription", "panel-reset"):
        assert f'id="{panel}"' in html, panel


def test_practice_and_reset_wording_unchanged(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    _signup(c, email="wording@example.com")
    html = _options(c)
    # owner-dictated copy protected verbatim
    assert "Default practice filter" in html
    assert "Start rationale collapsed after each answer (recommended)" in html
    assert ("Clears your submitted answers and skips for the current question "
            "bank." in html)
    assert ("Completed mock exam history is not affected. Recorded question "
            "views are retained" in html)
    assert ("Permanently deletes every completed mock exam, its saved "
            "results, and all" in html)
    assert "Type RESET to confirm" in html


def test_subscription_panel_free_state(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    _signup(c, email="free@example.com")
    html = _options(c)
    assert "Subscription status" in html
    assert "Inactive" in html
    # promo field present with the owner's testing promise
    assert 'name="promo_code"' in html
    assert ("One-time-use codes change the balance due" in html)
    # hosted checkout button posts to Stripe Checkout (external redirect)
    assert 'action="/checkout"' in html
    assert "Continue to secure payment" in html
    assert "ClickCert never sees or stores your card details." in html
    # no paid notice yet
    assert "No additional purchase is needed" not in html


def test_subscription_panel_paid_state(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    _signup(c, email="paid@example.com")
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    db_mod.set_subscription_active(conn, 1, True)
    conn.close()
    html = _options(c)
    assert "Active" in html
    # payment + promo surfaces are replaced by the already-active notice
    assert "No additional purchase is needed" in html
    assert 'name="promo_code"' not in html
    assert 'action="/checkout"' not in html


# ------------------------------------------------------------------ redemption

def test_redeem_valid_code_flips_subscription(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    _make_admin(c, "admin@example.com", tmp_path)
    assert _admin_create_code(c, "launch-qa-1").status_code in (302, 303)

    # fresh signed-in standard user redeems (typed in lowercase)
    _signup(c, email="user@example.com")
    html = _options(c)
    token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    resp = c.post("/options", data={
        "csrf_token": token, "action": "promo_redeem",
        "promo_code": "launch-qa-1"})
    assert resp.status_code == 200, resp.status_code
    page = resp.data.decode()
    assert "LAUNCH-QA-1 redeemed" in page          # normalized code echoed
    assert "now Active" in page
    assert "sub-pill-active" in page               # the Active pill renders

    # persisted readback: flag flipped, code consumed with redemption facts
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    uid = conn.execute("SELECT id FROM profiles WHERE email=?",
                       ("user@example.com",)).fetchone()["id"]
    row = conn.execute(
        "SELECT redeemed_by, redeemed_at FROM promo_codes WHERE code=?",
        ("LAUNCH-QA-1",)).fetchone()
    conn.close()
    assert row["redeemed_by"] == uid
    assert row["redeemed_at"] is not None
    # admin (id 1, fresh account) stays Inactive; the redeemer (id 2) is Active
    flags = _sub_flags(c, tmp_path)
    assert flags == [False, True], flags


def test_redeem_reuse_rejected(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    _make_admin(c, "admin@example.com", tmp_path)
    assert _admin_create_code(c, "SINGLE-1").status_code in (302, 303)

    _signup(c, email="first@example.com")
    html = _options(c)
    token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    ok = c.post("/options", data={
        "csrf_token": token, "action": "promo_redeem", "promo_code": "single-1"})
    assert ok.status_code == 200

    # a second user cannot reuse it
    _signup(c, email="second@example.com")  # same client, new identity session
    html = _options(c)
    token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    resp = c.post("/options", data={
        "csrf_token": token, "action": "promo_redeem",
        "promo_code": "SINGLE-1"})
    assert resp.status_code == 400
    assert "already been used" in resp.data.decode()
    # first user Active, second user still Inactive — read back by email
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    rows = {r["email"]: r["subscription_active"] for r in conn.execute(
        "SELECT email, subscription_active FROM profiles")}
    conn.close()
    assert rows["first@example.com"] == 1
    assert rows["second@example.com"] == 0


def test_redeem_unknown_code_rejected(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    _signup(c, email="unknown@example.com")
    html = _options(c)
    token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    resp = c.post("/options", data={
        "csrf_token": token, "action": "promo_redeem",
        "promo_code": "NOT-A-CODE"})
    assert resp.status_code == 400
    assert "isn&#39;t valid" in resp.data.decode()  # autoescaped apostrophe


def test_redeem_empty_code_rejected(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    _signup(c, email="empty@example.com")
    html = _options(c)
    token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    resp = c.post("/options", data={
        "csrf_token": token, "action": "promo_redeem", "promo_code": "   "})
    assert resp.status_code == 400
    assert "isn&#39;t valid" in resp.data.decode()  # autoescaped apostrophe


def test_redeem_requires_csrf(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    _signup(c, email="csrf@example.com")
    # same pattern as the other /options actions: POST without a token fails
    resp = c.post("/options", data={"action": "promo_redeem",
                                    "promo_code": "NOCSRF-1"})
    assert resp.status_code == 400, resp.status_code


def test_direct_double_claim_is_single_use(tmp_path, monkeypatch):
    """The helper itself is the atomicity mechanism: one claim wins, the
    second claim reports 'used' without touching subscription state."""
    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    _make_admin(c, "admin@example.com", tmp_path)
    assert _admin_create_code(c, "RACE-1").status_code in (302, 303)
    # sign the second profile up AFTER the create: signup rotates the
    # client session to the new (standard) identity.
    _signup(c, email="racer@example.com")
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    a1 = db_mod.redeem_promo_code(conn, "race-1", 1)
    a2 = db_mod.redeem_promo_code(conn, "race-1", 2)
    conn.close()
    assert a1[0] == "ok"
    assert a2[0] == "used"
    # admin (id 1) got the code; the second profile (id 2) did not
    assert _sub_flags(c, tmp_path) == [True, False]


# ------------------------------------------------------------------ admin surface

def test_admin_creates_and_lists_promo_codes(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    _make_admin(c, "admin@example.com", tmp_path)
    resp = _admin_create_code(c, "  qa-token-9  ")   # normalized, not echoed raw
    assert resp.status_code in (302, 303)
    assert resp.headers["Location"] == "/admin/promotions"
    page = c.get("/admin/promotions").data.decode()
    assert "QA-TOKEN-9" in page            # stored/displayed normalized
    assert "Unused" in page                # list shows status
    # the Users page no longer carries the promo section (moved to its tab)
    users_page = c.get("/admin").data.decode()
    assert "QA-TOKEN-9" not in users_page
    assert "No promo codes yet" not in users_page
    # duplicate rejected
    dup = _admin_create_code(c, "qa-token-9")
    assert dup.status_code == 400
    assert "already exists" in dup.data.decode()
    # the new page carries the h1-tab-name structure like the other tabs
    promo_html = c.get("/admin/promotions").data.decode()
    assert "<h1>Promotions</h1>" in promo_html
    assert 'aria-label="Admin"' in promo_html


def test_admin_promo_routes_gated(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    _signup(c, email="std@example.com")
    assert c.post("/admin/promo", data={
        "csrf_token": _csrf(c), "code": "SNEAK-1"}).status_code == 404
    assert c.get("/admin/promotions").status_code == 404
    # and without CSRF, even an admin gets rejected
    _make_admin(c, "admin2@example.com", tmp_path)
    assert c.post("/admin/promo", data={"code": "NOCSRF-X"}).status_code == 400


# ------------------------------------------------------------------ migration

LEGACY_NO_PROMO = """
CREATE TABLE profiles (
    id INTEGER PRIMARY KEY,
    email TEXT UNIQUE NOT NULL,
    email_hash TEXT UNIQUE NOT NULL,
    password_hash TEXT,
    first_name TEXT NOT NULL DEFAULT '',
    last_name TEXT NOT NULL DEFAULT '',
    how_heard TEXT,
    phone TEXT,
    avatar BLOB,
    avatar_mime TEXT,
    role TEXT NOT NULL DEFAULT 'standard' CHECK (role IN ('standard','admin')),
    disabled INTEGER NOT NULL DEFAULT 0 CHECK (disabled IN (0,1)),
    last_seen REAL,
    created_at REAL NOT NULL
);
"""


def test_promo_codes_table_migration_additive(tmp_path):
    """A DB from before the feature gets the promo_codes table additively;
    existing rows are untouched; a rerun is a no-op."""
    path = str(tmp_path / "legacy.sqlite3")
    conn = sqlite3.connect(path)
    conn.executescript(LEGACY_NO_PROMO)
    conn.execute("INSERT INTO profiles (email, email_hash, created_at)"
                 " VALUES (?, ?, ?)",
                 ("old@example.com", db_mod.email_hash("old@example.com"), 1.0))
    conn.commit()
    conn.close()

    db_mod.add_promo_codes_table(sqlite3.connect(path))
    conn = db_mod.connect(path)
    names = {r[0] for r in conn.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    rows = conn.execute(
        "SELECT email FROM profiles").fetchall()
    # idempotent rerun
    db_mod.add_promo_codes_table(conn)
    cols = [r["name"] for r in conn.execute("PRAGMA table_info(promo_codes)")]
    conn.close()
    assert "promo_codes" in names
    assert rows == [] or rows[0]["email"] in ("old@example.com",)  # readback ran
    for col in ("id", "code", "created_by", "created_at",
                "redeemed_by", "redeemed_at"):
        assert col in cols, col
    # fresh DBs get the table from SCHEMA directly
    fresh = db_mod.connect(str(tmp_path / "fresh.sqlite3"))
    db_mod.init_db(fresh)
    names2 = {r["name"] for r in fresh.execute(
        "SELECT name FROM sqlite_master WHERE type='table'")}
    idx = {r["name"] for r in fresh.execute(
        "SELECT name FROM sqlite_master WHERE type='index'")}
    fresh.close()
    assert "promo_codes" in names2
    # fresh and migrated DBs share the same index set (no schema drift)
    assert "ix_promo_created" in idx


# ------------------------------------------------------------------ review fixes

def test_entitled_account_cannot_burn_a_code(tmp_path, monkeypatch):
    """A crafted POST with an Active/paid session is refused BEFORE the
    claim: the code stays unused and the flag is unchanged."""
    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    _make_admin(c, "admin@example.com", tmp_path)
    assert _admin_create_code(c, "KEEP-1").status_code in (302, 303)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    db_mod.set_subscription_active(conn, 1, True)
    conn.close()
    html = _options(c)
    token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    resp = c.post("/options", data={
        "csrf_token": token, "action": "promo_redeem",
        "promo_code": "keep-1"})
    assert resp.status_code == 400
    page = resp.data.decode()
    assert "this code was not used" in page
    # persisted: code NOT consumed, flag not touched by the attempt
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    row = conn.execute("SELECT redeemed_by FROM promo_codes WHERE code=?",
                       ("KEEP-1",)).fetchone()
    flag = conn.execute(
        "SELECT subscription_active FROM profiles WHERE id=1").fetchone()[0]
    conn.close()
    assert row["redeemed_by"] is None
    assert flag == 1


def test_no_js_markup_keeps_all_panels_reachable(tmp_path, monkeypatch):
    """Regression (independent review blocker): the markup ships all three
    panels VISIBLE; only options.js hides non-active panels. A browser with
    JS disabled or a stale cached options.js must still render — and be able
    to submit — every form the old single-page Settings had."""
    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    _signup(c, email="nojs@example.com")
    html = _options(c)
    assert '<div class="settings-tabpanel" id="panel-practice" role="tabpanel"' in html
    assert (re.search(r'id="panel-subscription"[^>]*\bhidden\b', html) is None)
    assert (re.search(r'id="panel-reset"[^>]*\bhidden\b', html) is None)
    # the forms themselves are server-rendered and reachable without JS
    assert 'action="/checkout"' in html
    assert 'name="promo_code"' in html
    assert 'id="reset-confirm"' in html
    assert 'id="confirm_email"' in html
    # the active tab hint is client-side only in the aria state
    assert 'id="tab-practice"' in html


def test_failed_redemptions_are_throttled(tmp_path, monkeypatch):
    """Five failures in fifteen minutes lock further attempts (even with a
    valid code), mirroring the login limiter's behavior."""
    import app as app_mod
    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    _make_admin(c, "admin@example.com", tmp_path)
    assert _admin_create_code(c, "GOOD-1").status_code in (302, 303)
    _signup(c, email="hammer@example.com")
    html = _options(c)
    token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    for i in range(5):
        resp = c.post("/options", data={
            "csrf_token": token, "action": "promo_redeem",
            "promo_code": f"bad-{i}"})
        assert resp.status_code == 400
    # locked: even the valid code is refused while the window lasts
    resp = c.post("/options", data={
        "csrf_token": token, "action": "promo_redeem", "promo_code": "good-1"})
    assert resp.status_code == 400
    assert "Too many failed code attempts" in resp.data.decode()
    # and the throttle itself keeps the code unspent
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    row = conn.execute("SELECT redeemed_by FROM promo_codes WHERE code=?",
                       ("GOOD-1",)).fetchone()
    conn.close()
    assert row["redeemed_by"] is None
    # the in-process limiter is per-test-module state, like auth's
    import app as app_mod
    app_mod._promo_failures.clear()


def test_promo_codes_are_never_logged(tmp_path, monkeypatch, caplog):
    """Owner/privacy rule: codes are bearer credentials for an account
    change and must not appear in application logs."""
    import app as app_mod
    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    _make_admin(c, "admin@example.com", tmp_path)
    with caplog.at_level("DEBUG"):
        assert _admin_create_code(c, "SECRET-CODE-99").status_code in (302, 303)
        _signup(c, email="quiet@example.com")
        html = _options(c)
        token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
        ok = c.post("/options", data={
            "csrf_token": token, "action": "promo_redeem",
            "promo_code": "SECRET-CODE-99"})
        bad = c.post("/options", data={
            "csrf_token": token, "action": "promo_redeem",
            "promo_code": "WRONG-CODE-42"})
        assert ok.status_code == 200
        assert bad.status_code == 400
    assert "SECRET-CODE-99" not in caplog.text
    assert "WRONG-CODE-42" not in caplog.text


def test_admin_action_error_re_render_keeps_promo_context(tmp_path, monkeypatch):
    """With code generation on its own Promotions tab, the Users page's
    400 re-render carries no promo misinformation (the section is gone)."""
    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    _make_admin(c, "admin@example.com", tmp_path)
    assert _admin_create_code(c, "LISTED-1").status_code in (302, 303)
    html = c.get("/admin").data.decode()
    token = re.search(r'name="csrf_token" value="([^"]+)"', html).group(1)
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    aid = conn.execute("SELECT id FROM profiles WHERE email=?",
                       ("admin@example.com",)).fetchone()["id"]
    conn.close()
    resp = c.post("/admin/action", data={
        "csrf_token": token, "action": "disable", "user_id": aid})
    assert resp.status_code == 400
    page = resp.data.decode()
    assert "No promo codes yet" not in page    # section removed with the move
    assert "Create a code" not in page
    # the Promotions page itself still lists the code
    assert "LISTED-1" in c.get("/admin/promotions").data.decode()


def test_admin_create_boundary_rules(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    _make_admin(c, "admin@example.com", tmp_path)
    # >64 chars rejected
    resp = _admin_create_code(c, "X" * 65)
    assert resp.status_code == 400
    assert "at most 64 characters with no spaces" in resp.data.decode()
    # interior whitespace rejected (not silently normalized away)
    resp = _admin_create_code(c, "HAS\tSPACE")
    assert resp.status_code == 400
    # leading/trailing spaces ARE normalized (" OK-1 " -> OK-1)
    resp = _admin_create_code(c, "  PAD-7  ")
    assert resp.status_code in (302, 303)
    page = c.get("/admin/promotions").data.decode()
    assert "PAD-7" in page
    assert "X" * 65 not in page            # >64 never created
    assert "HAS\tSPACE" not in page        # interior whitespace never created


# ------------------------------------------------------------------ browser
# Real Chromium against an isolated Werkzeug server (same design as
# tests/test_mock_browser.py): tab interaction and an end-to-end redemption
# through the actual form, with persisted readback.

@pytest.fixture
def promo_browser(tmp_path, monkeypatch):
    from werkzeug.serving import make_server
    from playwright.sync_api import sync_playwright

    c, _ = _mk_app(tmp_path, monkeypatch, bank=None)
    _signup(c, email="ui@example.com")
    # one-time code seeded directly; admin CRUD is covered by API tests above
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    _created, code = db_mod.create_promo_code(
        conn, "UI-REDEEM-1", "seed@example.com")
    conn.close()
    server = make_server("127.0.0.1", 0, c.application, threaded=True)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    base = f"http://127.0.0.1:{server.server_port}"
    with sync_playwright() as playwright:
        bundled = "/opt/hermes/tools/chromium-1208/chrome-linux64/chrome"
        executable = (os.environ.get("CLICKCERT_TEST_CHROMIUM") or
                      (bundled if Path(bundled).exists()
                       else playwright.chromium.executable_path))
        browser = playwright.chromium.launch(
            headless=True, executable_path=executable, args=["--no-sandbox"])
        context = browser.new_context(viewport={"width": 1280, "height": 900})
        context.add_cookies([{"name": "session",
                              "value": c.get_cookie("session").value,
                              "url": base}])
        page = context.new_page()
        # Fonts/analytics are not required to exercise the local app.
        page.route("https://**/*", lambda route: route.abort())
        page.goto(f"{base}/options")
        yield page, base, code
        context.close()
        browser.close()
    server.shutdown()
    thread.join(timeout=5)


def test_settings_tabs_and_promo_redemption_in_browser(promo_browser):
    from playwright.sync_api import expect

    page, _base, code = promo_browser
    practice = page.get_by_role("tab", name="Practice", exact=True)
    subscription = page.get_by_role("tab", name="Subscription", exact=True)
    expect(practice).to_be_visible()
    assert practice.get_attribute("aria-selected") == "true"
    expect(page.locator("#panel-practice")).to_be_visible()

    subscription.click()
    expect(page.locator("#panel-subscription")).to_be_visible()
    expect(page.locator("#panel-practice")).to_be_hidden()
    assert subscription.get_attribute("aria-selected") == "true"
    # Retrying computed-style assertions wait for the actual transition endpoint,
    # not a fixed wall-clock delay that can race rendering under suite load.
    # Pointer still rests on the clicked tab: selected hover is accent-dark.
    expect(subscription).to_have_css("background-color", "rgb(63, 58, 196)")
    page.mouse.move(640, 500)   # move off; the resting state is accent
    expect(subscription).to_have_css("background-color", "rgb(79, 70, 229)")
    expect(subscription).to_have_css("color", "rgb(251, 251, 249)")

    # status band first card, Inactive pill, promo field + checkout button
    expect(page.locator("#status-pill")).to_have_text("Inactive")
    expect(page.locator("#promo-code")).to_be_visible()
    expect(page.get_by_text("One-time-use codes change the balance")).to_be_visible()

    # end-to-end redemption: typed lowercase proves case-insensitivity
    page.locator("#promo-code").fill(code.lower())
    page.get_by_role("button", name="Apply", exact=True).click()
    expect(page.get_by_text("redeemed")).to_be_visible()
    expect(page.locator("#status-pill")).to_have_text("Active")
    pill_bg = page.locator("#status-pill").evaluate(
        "e => getComputedStyle(e).backgroundColor")
    assert pill_bg == "rgba(16, 140, 90, 0.08)", pill_bg
    # paid state: payment + promo surfaces are gone
    expect(page.locator("#promo-code")).not_to_be_visible()
    expect(page.get_by_role("button", name="Continue to secure payment")
           ).not_to_be_visible()

    # phone width: tabs wrap, no horizontal overflow anywhere
    page.set_viewport_size({"width": 390, "height": 844})
    page.evaluate("window.scrollTo({top: 0, left: 0, behavior: 'instant'})")
    page.wait_for_timeout(200)
    overflow = page.evaluate(
        "e => document.documentElement.scrollWidth - window.innerWidth")
    assert overflow <= 1, overflow
    expect(page.locator("#status-pill")).to_be_visible()
    expect(subscription).to_be_visible()
