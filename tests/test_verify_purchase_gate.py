"""Issue #53: verified-email gate on the one-time subscription purchase."""
import os
import sys
from types import SimpleNamespace as NS

WEBAPP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, WEBAPP)

os.environ["LCSW_SECRET_KEY"] = "evv-purchase-gate-test-secret"

import db as db_mod  # noqa: E402
import stripe_payments as stripe_pay  # noqa: E402
from test_app import _csrf, _mk_app, _signup  # noqa: E402
from test_payments import stripe_env  # noqa: E402,F401
from test_email_verification import capture_sends, verify_token_from  # noqa: E402


def _checkout(c):
    return c.post("/checkout", data={"csrf_token": _csrf(c)})


def _stub_checkout_calls(monkeypatch):
    """Record every provider/local purchase touchpoint so a denial can be
    proven empty-handed."""
    calls = {"session": 0, "retrieve": 0}

    def fake_create(profile, success_url, cancel_url,
                    previous_session_id=None):
        calls["session"] += 1
        return {"id": "cs_local_stub", "url": "https://stripe.test/checkout"}

    def fake_retrieve(session_id):
        calls["retrieve"] += 1
        return {"url": "https://stripe.test/checkout", "id": session_id,
                "status": "open", "payment_status": "unpaid"}

    monkeypatch.setattr(stripe_pay, "create_checkout_session", fake_create)
    monkeypatch.setattr(stripe_pay, "retrieve_session", fake_retrieve)
    return calls


def test_unverified_payment_button_disabled_with_prominent_note(
        stripe_env, tmp_path, monkeypatch):
    """#53: the Settings Subscription panel shows the owner's exact note,
    a disabled payment control and a working Go to Profile link."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="gateui@example.com")
    html = c.get("/options").data.decode()
    assert "Verify your email address before purchasing a subscription." in html
    assert 'id="checkout-btn"' in html and "disabled" in html
    assert 'id="goto-profile-btn"' in html
    assert 'href="/profile"' in html


def test_unverified_checkout_post_cannot_bypass_the_gate(
        stripe_env, tmp_path, monkeypatch):
    """#53: a crafted/direct POST is refused with no Checkout session, no
    provider call and no local purchase attempt."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    calls = _stub_checkout_calls(monkeypatch)
    _signup(c, email="gategate@example.com")
    resp = _checkout(c)
    assert resp.status_code == 403
    body = resp.data.decode()
    assert "Verify your email address before purchasing a subscription." in body
    assert calls["session"] == 0 and calls["retrieve"] == 0
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    assert conn.execute("SELECT COUNT(*) FROM purchases").fetchone()[0] == 0
    conn.close()


def test_change_between_render_and_action_is_rechecked(stripe_env, tmp_path,
                                                       monkeypatch):
    """#53: the decision reads current-address state per request, so a page
    rendered before a change cannot authorize a checkout after it."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    calls = _stub_checkout_calls(monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="freshness@example.com")
    assert c.get("/options").data.decode().count("Verify your email address") == 1
    # verify through the real link flow, mid-session
    token = verify_token_from(sent)
    assert c.get(f"/verify-email/{token}").status_code == 200
    resp = _checkout(c)
    assert resp.status_code == 303
    assert calls["session"] == 1  # the verified path reaches Checkout
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    row = conn.execute("SELECT stripe_session_id FROM purchases").fetchone()
    conn.close()
    assert row["stripe_session_id"] == "cs_local_stub"


def test_promo_redemption_stays_open_for_unverified_accounts(
        stripe_env, tmp_path, monkeypatch):
    """#53: the gate covers monetary checkout only — in-house promo-code
    redemption keeps its existing behavior for unverified accounts."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    calls = _stub_checkout_calls(monkeypatch)
    _signup(c, email="ungated@example.com")
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    db_mod.create_promo_code(conn, "UNGATED-1", "owner@fixture")
    conn.close()
    resp = c.post("/options", data={"csrf_token": _csrf(c),
                                    "action": "promo_redeem",
                                    "promo_code": "ungated-1"})
    assert resp.status_code == 200
    assert b"redeemed" in resp.data
    # and redemption never touched checkout/provider paths
    assert calls["session"] == 0 and calls["retrieve"] == 0


def test_existing_paid_entitlements_survive_unverified_state(
        stripe_env, tmp_path, monkeypatch):
    """Existing paid access is neither revoke nor re-gated by verification."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    _signup(c, email="paid-unverified@example.com")
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    db_mod.set_subscription_active(conn, 1, True)
    conn.close()
    html = c.get("/options").data.decode()
    assert "No additional purchase is needed" in html
    assert "Verify your email address" not in html
    calls = _stub_checkout_calls(monkeypatch)
    resp = _checkout(c)
    assert resp.status_code == 409  # already-entitled refusal came first
    assert calls["session"] == 0


def test_price_check_failure_still_never_creates_a_session(
        stripe_env, tmp_path, monkeypatch):
    """After verification, an upstream failure still refuses safely (no
    session, no pending row) — the verification gate does not bypass the
    existing price/configuration checks."""
    c, _bh = _mk_app(tmp_path, monkeypatch)
    sent = capture_sends(monkeypatch)
    _signup(c, email="verified-fail@example.com")
    token = verify_token_from(sent)
    c.get(f"/verify-email/{token}")

    def boom(*a, **k):
        raise stripe_pay.StripeError("Could not start checkout.")

    monkeypatch.setattr(stripe_pay, "create_checkout_session", boom)
    resp = _checkout(c)
    assert resp.status_code == 502
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    assert conn.execute("SELECT COUNT(*) FROM purchases").fetchone()[0] == 0
    conn.close()