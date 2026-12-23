"""Issue #20: reauthentication + verified replacement for email changes.

A session alone can never change login/recovery authority: the change is
reauthenticated with the current password, staged as a PENDING address,
verified by the exact replacement, then — in one atomic completion — the
old address is recorded as history, the new address becomes the login ID
and recovery address, stale password-reset authority dies, and security
notices go to the old address. Duplicate address races fail safe.
"""
import os
import sys

import pytest

WEBAPP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, WEBAPP)

os.environ["LCSW_SECRET_KEY"] = "evv-email-change-test-secret"

from test_app import _csrf, _login, _mk_app, _signup  # noqa: E402
import db as db_mod  # noqa: E402
import mailer as mailer_mod  # noqa: E402
from test_email_verification import capture_sends, verify_token_from  # noqa: E402


def _request_change(c, email, password="Password1", name="Ch", last="Anger"):
    return c.post("/profile", data={
        "csrf_token": _csrf(c), "action": "details",
        "first_name": name, "last_name": last, "phone": "",
        "email": email, "current_password": password})


def test_session_without_password_cannot_change_email(tmp_path, monkeypatch):
    """#20: a copied disposable session alone cannot change recovery
    ownership."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="victim@example.com")
    password_error = "Enter your current password to change your email" \
                     " address."
    r = c.post("/profile", data={"csrf_token": _csrf(c), "action": "details",
                                 "first_name": "V", "last_name": "T",
                                 "phone": "", "email": "attacker@example.com",
                                 "current_password": ""})
    wrong = c.post("/profile", data={"csrf_token": _csrf(c), "action": "details",
                                     "first_name": "V", "last_name": "T",
                                     "phone": "", "email": "attacker@example.com",
                                     "current_password": "WrongPass1"})
    # Review: the old assert matched the word "incorrect" from sidenav copy
    # (the feedback modal) and proved nothing; pin the exact reauthentication
    # error for the missing-password and wrong-password cases.
    assert password_error in r.data.decode()
    assert password_error in wrong.data.decode()
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    row = db_mod.profile_by_email(conn, "victim@example.com")
    conn.close()
    assert row["email"] == "victim@example.com"  # recovery authority intact
    assert row["pending_email"] is None
    assert row["email_verified_at"] is None


def test_change_stages_pending_and_emails_both_addresses(
        tmp_path, monkeypatch):
    """#20: the current address keeps the login ID and gets a security
    notice; the replacement gets the verification link."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="old-addr@example.com")
    before = len(sent)
    resp = _request_change(c, "new-addr@example.com")
    assert b"Profile updated." in resp.data
    verify_msgs = [s for s in sent[before:]
                   if s["subject"] == "Verify your ClickCert email address"]
    notices = [s for s in sent[before:]
               if s["subject"] == "Your ClickCert email change"]
    assert len(verify_msgs) == 1
    assert verify_msgs[0]["recipient"] == "new-addr@example.com"
    assert len(notices) == 1
    assert notices[0]["recipient"] == "old-addr@example.com"
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    row = db_mod.profile_by_email(conn, "old-addr@example.com")
    conn.close()
    assert row is not None  # old address IS STILL the stored login identity
    assert row["pending_email"] == "new-addr@example.com"
    assert row["email_verified_at"] is None


def test_full_verified_change_moves_login_recovery_and_history(
        tmp_path, monkeypatch):
    """#20/#54: the verified completion atomically moves identity, stamps
    verification, records history and kills stale reset authority."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="move@example.com", password="OldPass11")
    _request_change(c, "new-owner@example.com", password="OldPass11")
    token = verify_token_from(sent, -2)  # last verify payload = the change
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = db_mod.profile_by_email(conn, "move@example.com")["id"]
    # A reset link emailed to the OLD address is stale authority: the
    # verified completion must kill it.
    db_mod.create_password_reset(conn, pid)
    stale_reset = conn.execute(
        "SELECT token_hash FROM password_resets WHERE used_at IS NULL"
        ).fetchone()
    conn.close()

    page = c.get(f"/verify-email/{token}")
    assert page.status_code == 200
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    dead = conn.execute(
        "SELECT COUNT(*) FROM password_resets WHERE used_at IS NULL AND"
        " profile_id=?", (pid,)).fetchone()[0]
    hist = db_mod.email_history_for(conn, pid)
    row = conn.execute("SELECT email, pending_email, email_verified_at"
                       " FROM profiles WHERE id=?", (pid,)).fetchone()
    conn.close()
    assert dead == 0          # stale reset authority invalidated
    assert stale_reset is not None and hist == ["move@example.com"]
    assert row["email"] == "new-owner@example.com"
    assert row["pending_email"] is None
    assert row["email_verified_at"] is not None

    # The changed notice went to the old address.
    completed = [s for s in sent[-3:]
                 if s["subject"] == "Your ClickCert email change"]
    assert completed and completed[-1]["recipient"] == "move@example.com"


def test_completed_change_really_moves_login_id(tmp_path, monkeypatch):
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="before@example.com", password="OldPass11")
    _request_change(c, "after@example.com", password="OldPass11")
    token = verify_token_from(sent, -2)
    c.get(f"/verify-email/{token}")
    page = c.get("/app")
    assert page.status_code == 200  # session survives (same authenticated user)
    fresh = c.get("/profile").data.decode()
    assert "after@example.com" in fresh
    # login with the OLD address now fails; the NEW one works
    c3 = c  # same client; log out first
    c3.post("/logout", data={"csrf_token": _csrf(c3)})
    assert c3.post("/login", data={"csrf_token": _csrf(c3),
                                   "email": "before@example.com",
                                   "password": "OldPass11"}).status_code == 401
    assert c3.post("/login", data={"csrf_token": _csrf(c3),
                                   "email": "after@example.com",
                                   "password": "OldPass11"}).status_code == 302


def test_duplicate_race_is_safe(tmp_path, monkeypatch):
    """#20: A stages a replacement the moment B registers that address; A's
    link cannot take it over and nothing is falsely verified."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="racer-a@example.com")
    _request_change(c, "contested@example.com")
    token = verify_token_from(sent, -2)
    # B registers the contested address while it is pending for A
    other = _mk_app(tmp_path, monkeypatch)[0]
    with other.session_transaction():
        pass  # same app/DB; signup rebinds this client's identity
    assert other.post("/register", data={
        "csrf_token": _csrf(other), "first_name": "B", "last_name": "Y",
        "email": "contested@example.com", "password": "BBBBpass1",
        "password2": "BBBBpass1", "how_heard": ""}).status_code == 302
    page = c.get(f"/verify-email/{token}")
    assert page.status_code == 404  # neutral invalid outcome
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    a = db_mod.profile_by_email(conn, "racer-a@example.com")
    b = db_mod.profile_by_email(conn, "contested@example.com")
    conn.close()
    assert a["pending_email"] is None      # staged change abandoned safely
    assert a["email_verified_at"] is None  # nothing falsely verified
    assert b["email_verified_at"] is None  # B is untouched


def test_pending_supersede_and_case_noop(tmp_path, monkeypatch):
    """Re-staging a different pending replaces it (old link dies); a
    case-normalized/no-op submission is NOT a change and never records
    history (issues #51/#54)."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="stage@example.com")
    _request_change(c, "one@example.com")
    one_token = verify_token_from(sent, -2)
    c.post("/profile", data={"csrf_token": _csrf(c), "action": "details",
                             "first_name": "S", "last_name": "T", "phone": "",
                             "email": "two@example.com",
                             "current_password": "Password1"})
    # one@ link is superseded
    assert c.get(f"/verify-email/{one_token}").status_code == 404
    # re-stage the same pending address — this is a resend-by-form: allowed,
    # same target reissued
    resp = c.post("/profile", data={"csrf_token": _csrf(c), "action": "details",
                                    "first_name": "S", "last_name": "T",
                                    "phone": "", "email": "two@example.com",
                                    "current_password": "Password1"})
    assert resp.status_code == 200
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = db_mod.profile_by_email(conn, "stage@example.com")["id"]
    hist = db_mod.email_history_for(conn, pid)
    pending = conn.execute("SELECT pending_email FROM profiles WHERE id=?",
                           (pid,)).fetchone()[0]
    conn.close()
    assert pending == "two@example.com"
    assert hist == []  # a pending submission is never a completed transition


def test_case_only_change_is_a_noop(tmp_path, monkeypatch):
    """Case normalization means a case-only edit cannot stage pending or
    record a 'transition' (issues #51/#54)."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="Case@Example.com")  # stored normalized lowercase
    marks = len(sent)
    resp = c.post("/profile", data={
        "csrf_token": _csrf(c), "action": "details", "first_name": "C",
        "last_name": "Z", "phone": "", "email": "CASE@example.com",
        "current_password": "Password1"})
    assert b"Profile updated." in resp.data
    # no verification email was aimed at anything: same normalized address
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    row = db_mod.profile_by_email(conn, "case@example.com")
    conn.close()
    assert row["pending_email"] is None
    assert len(sent) == marks


def _stage_newer_pending(db_path, pid, newer_email):
    """Stage a newer pending replacement (+ its live token) from a SECOND
    connection — the other gunicorn worker's view of the same DB."""
    cb = db_mod.connect(db_path)
    db_mod.set_pending_email(cb, pid, newer_email)
    tok, _exp = db_mod.create_email_verification(cb, pid, newer_email)
    cb.close()
    return tok


def test_stale_completion_cannot_discard_a_newer_pending_staging(
        tmp_path, monkeypatch):
    r"""db-level two-connection interleave (review B1): complete_email_change
    read the pending binding BEFORE its write lock and updated WHERE id=?
    only, so a newer staging landing between the read and BEGIN IMMEDIATE
    was silently discarded along with the user's newest live link."""
    import threading
    path = str(tmp_path / "app.sqlite3")
    seed = db_mod.connect(path)
    db_mod.init_db(seed)
    db_mod.add_identity_columns(seed)
    pid = db_mod.create_user(seed, "holder@example.com", "H", "U",
                             "Password1")
    seed.commit()
    seed.close()
    cx = db_mod.connect(path)
    db_mod.set_pending_email(cx, pid, "x@example.com")
    tok_x, _ = db_mod.create_email_verification(cx, pid, "x@example.com")
    cx.close()
    # connection A consumed the X link moments ago (token burn committed);
    # thread A opens its OWN connection for the completion, exactly like a
    # separate request worker would.
    cA = db_mod.connect(path)
    got, target = db_mod.consume_email_verification(cA, tok_x)
    assert (got, target) == (pid, "x@example.com")
    cA.close()

    stage_done = threading.Event()
    in_flight = threading.Event()
    orig_begin_write = db_mod._begin_write

    def hooked_begin_write(conn_arg, attempts=5):
        in_flight.set()
        if not stage_done.wait(timeout=15):
            raise RuntimeError("staging thread never completed")
        return orig_begin_write(conn_arg, attempts)

    monkeypatch.setattr(db_mod, "_begin_write", hooked_begin_write)
    outcome_box = {}

    def thread_a():
        connA = db_mod.connect(path)
        try:
            outcome_box["outcome"] = db_mod.complete_email_change(
                connA, pid, "x@example.com")
        finally:
            connA.close()
    t = threading.Thread(target=thread_a)
    t.start()
    assert in_flight.wait(timeout=15), "A never reached its write tx"

    # while A holds neither the lock nor fresh binding data, the account's
    # NEWER intent lands: pending becomes Y with its own live token
    tok_y = _stage_newer_pending(path, pid, "y@example.com")
    stage_done.set()
    t.join(timeout=30)

    conn = db_mod.connect(path)
    row = conn.execute(
        "SELECT email, pending_email, email_verified_at FROM profiles"
        " WHERE id=?", (pid,)).fetchone()
    ty = conn.execute(
        "SELECT used_at FROM email_verifications WHERE token_hash=?",
        (db_mod.email_verification_hash(tok_y),)).fetchone()
    tx = conn.execute(
        "SELECT used_at FROM email_verifications WHERE token_hash=?",
        (db_mod.email_verification_hash(tok_x),)).fetchone()
    conn.close()
    # A's stale completion is REFUSED: the binding it held came from before
    # the newer staging, so it may never apply X over Y.
    assert outcome_box["outcome"] == "unknown"
    assert row["email"] == "holder@example.com"
    assert row["pending_email"] == "y@example.com"
    assert row["email_verified_at"] is None
    assert ty["used_at"] is None  # the newest link is untouched
    assert tx["used_at"] is not None  # A's click was consumed
    # and the surviving Y link still completes its (owner-restaged) change
    conn = db_mod.connect(path)
    got_y = db_mod.consume_email_verification(conn, tok_y)
    assert got_y == (pid, "y@example.com")
    out_y = db_mod.complete_email_change(conn, pid, "y@example.com")
    assert out_y == "ok"
    row = conn.execute(
        "SELECT email, pending_email FROM profiles WHERE id=?",
        (pid,)).fetchone()
    conn.close()
    assert row["email"] == "y@example.com"
    assert row["pending_email"] is None


def test_verify_route_atomic_rollup_rollbacks_the_token_on_failure(
        tmp_path, monkeypatch):
    r"""Review B1, end-to-end: token consumption and the bound state
    transition must be ONE transaction. Here the transition itself fails
    mid-flight; the route must leave the token UNBURNED (the same link
    still completes once the transient failure clears) instead of the old
    two-commit shape that died permanently between the two transactions."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="atomic@example.com")
    resp = _request_change(c, "new-owner@example.com")
    assert b"Profile updated." in resp.data
    token = verify_token_from(sent, -2)

    real_hash = db_mod.email_hash
    state = {"broken": True}

    def exploding_hash(email):
        if state["broken"] and email == "new-owner@example.com":
            raise RuntimeError("simulated mid-transaction failure")
        return real_hash(email)
    monkeypatch.setattr(db_mod, "email_hash", exploding_hash)

    with pytest.raises(RuntimeError):
        c.get(f"/verify-email/{token}")

    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    row = conn.execute(
        "SELECT email, pending_email, email_verified_at FROM profiles"
        " WHERE email='atomic@example.com'").fetchone()
    tok = conn.execute(
        "SELECT used_at FROM email_verifications WHERE token_hash=?",
        (db_mod.email_verification_hash(token),)).fetchone()
    conn.close()
    assert row["email"] == "atomic@example.com"
    assert row["pending_email"] == "new-owner@example.com"
    assert row["email_verified_at"] is None
    assert tok["used_at"] is None  # NOT burned by the failed click

    # the failure clears -> the SAME link completes the whole change
    state["broken"] = False
    page = c.get(f"/verify-email/{token}")
    assert page.status_code == 200
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    row = conn.execute(
        "SELECT id, email, pending_email, email_verified_at FROM profiles"
        " WHERE email='new-owner@example.com'").fetchone()
    hist = db_mod.email_history_for(conn, row["id"])
    conn.close()
    assert row is not None
    assert row["email"] == "new-owner@example.com"
    assert row["email_verified_at"] is not None
    assert hist == ["atomic@example.com"]


def test_verify_route_interleave_keeps_newer_staging_and_live_token(
        tmp_path, monkeypatch):
    """Two real connections through the verify ROUTE (review B1): a stale
    link clicked while a newer replacement is being staged must land 404
    with the newer staging and its live token preserved end-to-end."""
    import threading
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="holder@example.com")
    resp = _stage_and_return(c, "x@example.com")
    assert b"Profile updated." in resp.data
    tok_x = verify_token_from(sent, -2)
    db_path = str(tmp_path / "app.sqlite3")
    pid = _pid(tmp_path, "holder@example.com")

    stage_done = threading.Event()
    in_flight = threading.Event()
    orig_begin_write = db_mod._begin_write

    def hooked_begin_write(conn_arg, attempts=5):
        in_flight.set()
        if not stage_done.wait(timeout=15):
            raise RuntimeError("staging thread never completed")
        return orig_begin_write(conn_arg, attempts)

    monkeypatch.setattr(db_mod, "_begin_write", hooked_begin_write)
    box = {}

    def thread_a():
        other = c.application.test_client()
        box["status"] = other.get(f"/verify-email/{tok_x}").status_code
    t = threading.Thread(target=thread_a)
    t.start()
    assert in_flight.wait(timeout=15), "route click never reached its tx"

    tok_y = _stage_newer_pending(db_path, pid, "y@example.com")
    stage_done.set()
    t.join(timeout=30)

    conn = db_mod.connect(db_path)
    row = conn.execute(
        "SELECT email, pending_email FROM profiles WHERE id=?",
        (pid,)).fetchone()
    ty = conn.execute(
        "SELECT used_at FROM email_verifications WHERE token_hash=?",
        (db_mod.email_verification_hash(tok_y),)).fetchone()
    conn.close()
    assert box["status"] == 404
    assert row["email"] == "holder@example.com"
    assert row["pending_email"] == "y@example.com"
    assert ty["used_at"] is None
    # the surviving newest link still completes through the route
    page = c.get(f"/verify-email/{tok_y}")
    assert page.status_code == 200
    conn = db_mod.connect(db_path)
    row = conn.execute(
        "SELECT email, pending_email FROM profiles WHERE id=?",
        (pid,)).fetchone()
    conn.close()
    assert row["email"] == "y@example.com"
    assert row["pending_email"] is None


def _pid(tmp_path, email):
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = db_mod.profile_by_email(conn, email)["id"]
    conn.close()
    return pid


def _stage_and_return(c, email):
    return c.post("/profile", data={
        "csrf_token": _csrf(c), "action": "details",
        "first_name": "H", "last_name": "L", "phone": "",
        "email": email, "current_password": "Password1"})