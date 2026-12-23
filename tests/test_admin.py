"""Admin roles & account management: new sign-ups are 'standard', the owner
email is always admin, the Admin page lists users with created/last
accessed/status/role, admins can set role and disable (with session
termination + landing modal), and non-admins get 404s. Fixture bank only."""
import json
import os
import re
import sys
import time

import pytest

WEBAPP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, WEBAPP)

os.environ.setdefault("LCSW_DB_PATH", os.path.join(WEBAPP, "data", "test.sqlite3"))
os.environ.setdefault("LCSW_SECRET_KEY", "test-secret")

import db as db_mod  # noqa: E402
from test_app import _mk_app, _signup, _login, _csrf  # noqa: E402


OWNER = "owner@example.invalid"


@pytest.fixture(autouse=True)
def configure_fixture_owner(monkeypatch):
    monkeypatch.setenv("LCSW_ADMIN_BOOTSTRAP_EMAIL", OWNER)


def test_owner_bootstrap_requires_local_configuration(monkeypatch):
    candidate = 'bootstrap@example.invalid'
    monkeypatch.delenv('LCSW_ADMIN_BOOTSTRAP_EMAIL', raising=False)
    assert not db_mod.is_owner_email(candidate)
    assert not db_mod.is_owner_email('')
    monkeypatch.setenv('LCSW_ADMIN_BOOTSTRAP_EMAIL', f' {candidate.upper()} ')
    assert db_mod.is_owner_email(candidate)


def _admin_app(tmp_path, monkeypatch):
    """App + a cookie-jar where the OWNER (bootstrap admin) is signed in."""
    c, bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email=OWNER, password="OwnerPass1",
            first="Fixture", last="Owner")
    return c, bh


class _IsolatedClient:
    """A second test client over the SAME app/db: lets a test hold admin and
    standard sessions side by side (a login on one does not disturb the other)."""

    def __init__(self, app):
        self.client = app.test_client()
        self.client.application = app

    def __getattr__(self, name):
        return getattr(self.client, name)


def _extra_signup(c_admin, c_new, email):
    """Register a second user from its own client (c_new), not the admin's."""
    return _signup(c_new, email=email)


def _csrf_of(c):
    """CSRF token from a fresh GET of a page carrying the form pattern."""
    for path in ("/register", "/login"):
        page = c.get(path)
        m = re.search(r'name="csrf_token" value="([^"]+)"', page.data.decode())
        if m:
            return m.group(1)
    raise AssertionError("no CSRF token found")


def _row(conn, email):
    return conn.execute("SELECT * FROM profiles WHERE email=?",
                        (email,)).fetchone()


# ------------------------------------------------- default roles

def test_new_signup_is_standard(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="a@example.com")
    conn = db_mod.connect()
    assert _row(conn, "a@example.com")["role"] == "standard"
    conn.close()


def test_owner_signup_is_automatically_admin(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c, email=OWNER)
    conn = db_mod.connect()
    assert _row(conn, OWNER)["role"] == "admin"
    conn.close()


def test_owner_promoted_at_boot_even_if_demoted_in_db(tmp_path, monkeypatch):
    """The bootstrap email can never be de-proved: an admin promoting someone
    else can't lock the owner out of admin features."""
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c, email=OWNER)
    conn = db_mod.connect()
    conn.execute("UPDATE profiles SET role='standard' WHERE email=?",
                 (OWNER,))
    conn.commit()
    # simulate the next process boot: ensure_ready's once-flag resets
    app_mod = __import__("app")
    app_mod._ready["done"] = False
    with app_mod.app.test_request_context():
        app_mod.ensure_ready(db_mod.connect())
    assert _row(conn, OWNER)["role"] == "admin"
    conn.close()


# ------------------------------------------------- menu + gate

@pytest.mark.parametrize("full_access", [False, True], ids=["free", "paid"])
def test_profiles_report_denies_standard_accounts(tmp_path, monkeypatch, full_access):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="report-subject@example.com")
    learner = _IsolatedClient(c.application)
    _signup(learner, email="report-learner@example.com")
    with db_mod.connect() as conn:
        row = _row(conn, "report-learner@example.com")
        assert row["role"] == "standard"
        db_mod.set_subscription_active(conn, row["id"], full_access)
    response = learner.get("/profiles-report")
    assert response.status_code == 404
    assert not response.is_json
    assert b"report-subject@example.com" not in response.data


def test_profiles_report_signed_out_redirects_to_login(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    response = c.get("/profiles-report")
    assert response.status_code == 302
    assert response.headers["Location"] == "/login?next=/profiles-report"


def test_profiles_report_admin_retains_account_activity_json(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="report-admin@example.com")
    subject = _IsolatedClient(c.application)
    _signup(subject, email="report-subject@example.com")
    with db_mod.connect() as conn:
        admin_id = _row(conn, "report-admin@example.com")["id"]
        db_mod.set_user_role(conn, admin_id, "admin")
        db_mod.set_subscription_active(conn, admin_id, False)
        rows = conn.execute("SELECT email, MAX(s.created_at) AS last_login "
                            "FROM profiles p LEFT JOIN sessions s ON s.profile_id=p.id "
                            "GROUP BY p.id ORDER BY p.id").fetchall()
        expected = {"profiles": [{"email": row["email"],
                                  "last_login": row["last_login"],
                                  "last_activity": row["last_login"],
                                  "last_activity_desc": "Signed in"} for row in rows]}
    response = c.get("/profiles-report")
    assert response.status_code == 200
    assert response.is_json
    assert response.get_json() == expected


def test_admin_menu_entry_visible_only_to_admin(tmp_path, monkeypatch):
    c, _ = _admin_app(tmp_path, monkeypatch)
    html = c.get("/app").data.decode()
    assert ">Admin<" in html
    assert "/admin" in html


def test_admin_page_gated_non_admin_gets_404(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="std@example.com")
    assert c.get("/admin").status_code == 404
    html = c.get("/app").data.decode()
    assert ">Admin<" not in html


def test_admin_page_lists_users_with_timestamps_and_status(tmp_path, monkeypatch):
    c, _ = _admin_app(tmp_path, monkeypatch)
    # a second (standard) user so both role pills render
    c2 = _mk_app(tmp_path, monkeypatch)[0]
    _signup(c2, email="second@example.com")
    page = c.get("/admin")
    assert page.status_code == 200
    html = page.data.decode()
    assert "Users" in html
    assert OWNER in html
    assert "second@example.com" in html
    assert 'role-pill role-admin' in html and 'role-pill role-standard' in html
    assert 'status-pill status-active' in html
    # created timestamp renders in the app's datetime format
    assert re.search(r"\d{4}-\d{2}-\d{2} \d{2}:\d{2}", html)


def test_admin_page_shows_last_accessed(tmp_path, monkeypatch):
    c, _ = _admin_app(tmp_path, monkeypatch)
    c.get("/app")  # stamps last_seen
    conn = db_mod.connect()
    seen = _row(conn, OWNER)["last_seen"]
    conn.close()
    assert seen is not None and abs(seen - time.time()) < 60


# ------------------------------------------------- role management

def test_admin_can_promote_and_demote(tmp_path, monkeypatch):
    c, _ = _admin_app(tmp_path, monkeypatch)
    c2 = _mk_app(tmp_path, monkeypatch)[0]  # separate client for the target
    _signup(c2, email="target@example.com")
    conn = db_mod.connect()
    tid = _row(conn, "target@example.com")["id"]
    conn.close()
    r = c.post("/admin/action", data={
        "csrf_token": _csrf(c), "action": "make_admin", "user_id": str(tid)})
    assert r.status_code == 302
    conn = db_mod.connect()
    assert _row(conn, "target@example.com")["role"] == "admin"
    conn.close()
    r = c.post("/admin/action", data={
        "csrf_token": _csrf(c), "action": "make_standard", "user_id": str(tid)})
    assert r.status_code == 302
    conn = db_mod.connect()
    assert _row(conn, "target@example.com")["role"] == "standard"
    conn.close()


def test_admin_cannot_change_own_account(tmp_path, monkeypatch):
    c, _ = _admin_app(tmp_path, monkeypatch)
    conn = db_mod.connect()
    oid = _row(conn, OWNER)["id"]
    conn.close()
    r = c.post("/admin/action", data={
        "csrf_token": _csrf(c), "action": "make_standard", "user_id": str(oid)})
    assert r.status_code == 400
    conn = db_mod.connect()
    assert _row(conn, OWNER)["role"] == "admin"
    conn.close()


def test_owner_account_cannot_be_demoted_or_disabled_by_another_admin(
        tmp_path, monkeypatch):
    c, _ = _admin_app(tmp_path, monkeypatch)
    # second admin
    _signup(c, email="admin2@example.com")
    conn = db_mod.connect()
    db_mod.set_user_role(conn, _row(conn, "admin2@example.com")["id"], "admin")
    oid = _row(conn, OWNER)["id"]
    conn.close()
    # sign in as admin2 (same client, new session — login rotates it)
    _login(c, "admin2@example.com")
    for action in ("make_standard", "disable"):
        r = c.post("/admin/action", data={
            "csrf_token": _csrf(c), "action": action, "user_id": str(oid)})
        assert r.status_code == 400
    conn = db_mod.connect()
    row = _row(conn, OWNER)
    conn.close()
    assert row["role"] == "admin" and not row["disabled"]


# ------------------------------------------------- disable / enable

def test_disable_blocks_login_with_support_message(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="victim@example.com")
    conn = db_mod.connect()
    db_mod.set_user_disabled(conn, _row(conn, "victim@example.com")["id"], True)
    conn.close()
    # the disabled user (with correct credentials) logs in from a fresh
    # client on the same app/DB — no session was issued, so this is safe.
    c2 = _mk_app(tmp_path, monkeypatch)[0]
    r = _login(c2, "victim@example.com")
    assert r.status_code == 302
    assert r.headers["Location"].endswith("/")
    page = c2.get("/").data.decode()
    assert "Cannot log in because your account is disabled" in page
    assert "support@clickcert.org" in page


def test_disable_terminates_live_session(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="live@example.com")
    assert c.get("/app").status_code == 200  # signed in
    conn = db_mod.connect()
    uid = _row(conn, "live@example.com")["id"]
    assert conn.execute("SELECT COUNT(*) c FROM sessions WHERE profile_id=?",
                        (uid,)).fetchone()["c"] >= 1
    db_mod.set_user_disabled(conn, uid, True)
    conn.close()
    # the previously-valid session is now refused -> bounced to landing modal
    r = c.get("/app", follow_redirects=False)
    assert r.status_code == 302  # login_required bounces: session destroyed
    conn = db_mod.connect()
    assert conn.execute("SELECT COUNT(*) c FROM sessions WHERE profile_id=?",
                        (uid,)).fetchone()["c"] == 0
    conn.close()


def test_enable_restores_login(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="back@example.com")
    conn = db_mod.connect()
    uid = _row(conn, "back@example.com")["id"]
    db_mod.set_user_disabled(conn, uid, True)
    db_mod.set_user_disabled(conn, uid, False)
    conn.close()
    c2 = _mk_app(tmp_path, monkeypatch)[0]
    r = _login(c2, "back@example.com")
    assert r.status_code == 302
    assert not r.headers["Location"].endswith("/login")
    assert c2.get("/app").status_code == 200


# ------------------------------------------------- safety rails

def test_admin_actions_require_csrf(tmp_path, monkeypatch):
    c, _ = _admin_app(tmp_path, monkeypatch)
    c2 = _mk_app(tmp_path, monkeypatch)[0]
    _signup(c2, email="x@example.com")
    conn = db_mod.connect()
    tid = _row(conn, "x@example.com")["id"]
    conn.close()
    r = c.post("/admin/action", data={"action": "disable", "user_id": str(tid)})
    assert r.status_code == 400  # CSRF check fires before any change
    conn = db_mod.connect()
    assert not _row(conn, "x@example.com")["disabled"]
    conn.close()


def test_users_table_is_never_reachable_logged_out(tmp_path, monkeypatch):
    c, _ = _mk_app(tmp_path, monkeypatch)
    assert c.get("/admin").status_code == 302  # -> login


# ------------------------------------------------- subscription tracking

def _sub_state(conn, email):
    return conn.execute(
        "SELECT subscription_active FROM profiles WHERE email=?",
        (email,)).fetchone()["subscription_active"]


def _sub_id(conn, email):
    return _row(conn, email)["id"]


def test_users_table_shows_subscription_column_between_status_and_actions(
        tmp_path, monkeypatch):
    c, _ = _admin_app(tmp_path, monkeypatch)
    html = c.get("/admin").data.decode()
    # scope to the users table: the page also carries the promo-code table
    # (separate Code/Created/Status columns) below it
    users_table = re.search(
        r'<table class="stats admin-users">.*?</table>', html, re.S).group(0)
    heads = re.findall(r'<th scope="col">([^<]+)</th>', users_table)
    assert heads == ["User", "Created", "Last accessed", "Role", "Status",
                     "Subscription", "Actions"]


def test_account_status_column_reads_enabled_and_disabled(tmp_path, monkeypatch):
    """Owner wording: the account status values are Enabled / Disabled.
    The CSS class name is unchanged (internal), only the label changed."""
    c, _ = _admin_app(tmp_path, monkeypatch)
    c2 = _mk_app(tmp_path, monkeypatch)[0]
    _signup(c2, email="off@example.com")
    conn = db_mod.connect()
    db_mod.set_user_disabled(conn, _sub_id(conn, "off@example.com"), True)
    conn.close()
    html = c.get("/admin").data.decode()
    assert 'status-pill status-active">Enabled<' in html
    assert 'status-pill status-disabled">Disabled<' in html


def test_users_table_renders_the_subscription_pill_per_state(
        tmp_path, monkeypatch):
    c, _ = _admin_app(tmp_path, monkeypatch)
    c2 = _mk_app(tmp_path, monkeypatch)[0]
    _signup(c2, email="sub@example.com")
    conn = db_mod.connect()
    tid = _sub_id(conn, "sub@example.com")
    db_mod.set_subscription_active(conn, tid, True)
    conn.close()
    html = c.get("/admin").data.decode()
    assert 'status-pill sub-pill-active">Active<' in html
    assert 'status-pill sub-pill-inactive">Inactive<' in html
    # the state is per row, not global
    assert html.count("sub-pill-active") == 1
    assert html.count("sub-pill-inactive") == 1


def test_row_menu_offers_the_matching_subscription_toggle(
        tmp_path, monkeypatch):
    """Active rows offer Deactivate, Inactive rows offer Activate."""
    c, _ = _admin_app(tmp_path, monkeypatch)
    c2 = _mk_app(tmp_path, monkeypatch)[0]
    _signup(c2, email="sub@example.com")
    conn = db_mod.connect()
    tid = _sub_id(conn, "sub@example.com")
    db_mod.set_subscription_active(conn, tid, True)
    conn.close()
    html = c.get("/admin").data.decode()
    assert ">Deactivate Subscription<" in html
    assert ">Activate Subscription<" not in html
    db_mod.set_subscription_active(db_mod.connect(), tid, False)
    html = c.get("/admin").data.decode()
    assert ">Activate Subscription<" in html
    assert ">Deactivate Subscription<" not in html


def test_admin_can_activate_and_deactivate_a_subscription(tmp_path, monkeypatch):
    """The POST flips the stored state and the state is persisted."""
    c, _ = _admin_app(tmp_path, monkeypatch)
    c2 = _mk_app(tmp_path, monkeypatch)[0]
    _signup(c2, email="sub@example.com")
    conn = db_mod.connect()
    tid = _sub_id(conn, "sub@example.com")
    assert _sub_state(conn, "sub@example.com") == 0
    conn.close()
    r = c.post("/admin/action", data={
        "csrf_token": _csrf(c), "action": "activate_subscription",
        "user_id": str(tid)})
    assert r.status_code == 302
    conn = db_mod.connect()
    assert _sub_state(conn, "sub@example.com") == 1
    conn.close()
    r = c.post("/admin/action", data={
        "csrf_token": _csrf(c), "action": "deactivate_subscription",
        "user_id": str(tid)})
    assert r.status_code == 302
    conn = db_mod.connect()
    assert _sub_state(conn, "sub@example.com") == 0
    conn.close()


def test_subscription_toggle_leaves_role_status_and_sessions_alone(
        tmp_path, monkeypatch):
    """A subscription change is bookkeeping only: it must not change the
    account's role, its enabled/disabled state, or kill its sessions."""
    c, _ = _admin_app(tmp_path, monkeypatch)
    c2 = _mk_app(tmp_path, monkeypatch)[0]
    _signup(c2, email="sub@example.com")
    conn = db_mod.connect()
    tid = _sub_id(conn, "sub@example.com")
    conn.close()
    assert c2.get("/app").status_code == 200  # target is signed in
    conn = db_mod.connect()
    sessions_before = conn.execute(
        "SELECT COUNT(*) c FROM sessions WHERE profile_id=?",
        (tid,)).fetchone()["c"]
    conn.close()
    c.post("/admin/action", data={
        "csrf_token": _csrf(c), "action": "activate_subscription",
        "user_id": str(tid)})
    conn = db_mod.connect()
    row = _row(conn, "sub@example.com")
    assert row["role"] == "standard" and row["disabled"] == 0
    assert conn.execute("SELECT COUNT(*) c FROM sessions WHERE profile_id=?",
                        (tid,)).fetchone()["c"] == sessions_before
    conn.close()


def test_subscription_actions_require_csrf(tmp_path, monkeypatch):
    c, _ = _admin_app(tmp_path, monkeypatch)
    c2 = _mk_app(tmp_path, monkeypatch)[0]
    _signup(c2, email="sub@example.com")
    conn = db_mod.connect()
    tid = _sub_id(conn, "sub@example.com")
    conn.close()
    r = c.post("/admin/action", data={
        "action": "activate_subscription", "user_id": str(tid)})
    assert r.status_code == 400
    conn = db_mod.connect()
    assert _sub_state(conn, "sub@example.com") == 0
    conn.close()


def test_admin_cannot_change_own_subscription(tmp_path, monkeypatch):
    """Self-row protection: the signed-in admin cannot flip their own
    subscription, exactly like the other self-row actions."""
    c, _ = _admin_app(tmp_path, monkeypatch)
    conn = db_mod.connect()
    oid = _sub_id(conn, OWNER)
    conn.close()
    r = c.post("/admin/action", data={
        "csrf_token": _csrf(c), "action": "activate_subscription",
        "user_id": str(oid)})
    assert r.status_code == 400
    conn = db_mod.connect()
    assert _sub_state(conn, OWNER) == 0
    conn.close()


def test_owner_account_subscription_is_protected_from_another_admin(
        tmp_path, monkeypatch):
    c, _ = _admin_app(tmp_path, monkeypatch)
    _signup(c, email="admin2@example.com")
    conn = db_mod.connect()
    db_mod.set_user_role(conn, _sub_id(conn, "admin2@example.com"), "admin")
    oid = _sub_id(conn, OWNER)
    conn.close()
    _login(c, "admin2@example.com")
    r = c.post("/admin/action", data={
        "csrf_token": _csrf(c), "action": "activate_subscription",
        "user_id": str(oid)})
    assert r.status_code == 400
    conn = db_mod.connect()
    assert _sub_state(conn, OWNER) == 0
    conn.close()


def test_subscription_toggle_is_not_blocked_by_the_last_admin_rule(
        tmp_path, monkeypatch):
    """The last-admin rule protects role changes; a subscription toggle must
    not inherit it (its error text would be wrong). The guard is exercised
    directly, because in a live app the signed-in admin is itself an admin
    and the rule can never bind on a foreign account.

    The owner profile is removed from this throwaway DB so the target really
    is the last admin; the rule must then fire for the role action and stay
    silent for the subscription action.
    """
    import app as app_mod
    from flask import g
    c, _ = _admin_app(tmp_path, monkeypatch)
    c2 = _mk_app(tmp_path, monkeypatch)[0]
    _signup(c2, email="only-admin@example.com")
    conn = db_mod.connect()
    db_mod.set_user_role(conn, _sub_id(conn, "only-admin@example.com"), "admin")
    tid = _sub_id(conn, "only-admin@example.com")
    # drop the owner so exactly one admin remains in this scratch DB
    conn.execute("DELETE FROM sessions WHERE profile_id=?",
                 (_sub_id(conn, OWNER),))
    conn.execute("DELETE FROM prefs WHERE profile_id=?",
                 (_sub_id(conn, OWNER),))
    # v1.9.0 additive children (verification/history/throttle) reference the
    # profile; the throwaway-DB teardown removes them before the profile
    conn.execute("DELETE FROM email_verifications WHERE profile_id=?",
                 (_sub_id(conn, OWNER),))
    conn.execute("DELETE FROM email_history WHERE profile_id=?",
                 (_sub_id(conn, OWNER),))
    conn.execute("DELETE FROM recovery_requests WHERE 1=1")
    conn.execute("DELETE FROM profiles WHERE email=?",
                 (OWNER,))
    conn.commit()
    with app_mod.app.test_request_context(
            method="POST", data={"user_id": str(tid)}):
        g.profile = {"email": "signed-in-admin@example.com"}
        err, pid = app_mod._admin_action_guard(
            conn, action="activate_subscription")
        assert err is None and pid == tid
        err, _ = app_mod._admin_action_guard(
            conn, action="make_standard")
        assert err is not None  # the role rule still applies
    conn.close()


def test_disabled_account_still_shows_a_pill_and_keeps_the_toggle(
        tmp_path, monkeypatch):
    """A disabled account is still listed with its subscription state and
    still offers the toggle, mirroring how the role item already works."""
    c, _ = _admin_app(tmp_path, monkeypatch)
    c2 = _mk_app(tmp_path, monkeypatch)[0]
    _signup(c2, email="sub@example.com")
    conn = db_mod.connect()
    tid = _sub_id(conn, "sub@example.com")
    db_mod.set_user_disabled(conn, tid, True)
    conn.close()
    html = c.get("/admin").data.decode()
    assert 'status-pill sub-pill-inactive">Inactive<' in html
    assert ">Activate Subscription<" in html
    # and the toggle still works on a disabled account
    r = c.post("/admin/action", data={
        "csrf_token": _csrf(c), "action": "activate_subscription",
        "user_id": str(tid)})
    assert r.status_code == 302
    conn = db_mod.connect()
    assert _sub_state(conn, "sub@example.com") == 1
    conn.close()


def test_empty_users_table_spans_the_subscription_column(tmp_path, monkeypatch):
    """The no-results row must span all seven columns. The same <td> serves
    both empty states (no accounts at all / no search match), so the
    search variant is used here: deleting the signed-in admin's own row
    would destroy the session that renders the page."""
    c, _ = _admin_app(tmp_path, monkeypatch)
    html = c.get("/admin?search=nobody-matches-this").data.decode()
    assert 'colspan="7"' in html
    assert "No accounts match" in html


def test_action_error_re_renders_the_users_page_with_the_new_column(
        tmp_path, monkeypatch):
    """The 400 error path re-renders the same page: the error banner, the
    search value, the Subscription column and its pills must all survive."""
    c, _ = _admin_app(tmp_path, monkeypatch)
    c2 = _mk_app(tmp_path, monkeypatch)[0]
    _signup(c2, email="sub@example.com")
    conn = db_mod.connect()
    tid = _sub_id(conn, "sub@example.com")
    conn.close()
    r = c.post("/admin/action?search=sub@example.com", data={
        "csrf_token": _csrf(c), "action": "no_such_action",
        "user_id": str(tid)})
    assert r.status_code == 400
    html = r.data.decode()
    assert 'class="notice warn"' in html
    assert 'value="sub@example.com"' in html
    assert '<th scope="col">Subscription</th>' in html
    assert "sub-pill-inactive" in html
    assert 'status-active">Enabled<' in html
    # the old label is gone everywhere in this page
    assert 'status-active">Active<' not in html