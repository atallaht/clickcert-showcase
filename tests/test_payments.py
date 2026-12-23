"""Payments: one-time purchase via Stripe-hosted Checkout.

Scope (docs/contracts/payments.md):
- The purchase record is the entitlement. `stripe_session_id` is UNIQUE
  and that constraint is the idempotency mechanism.
- Fulfillment is WEBHOOK-DRIVEN. The success page displays state; it
  never grants access.
- The webhook authenticates by SIGNATURE over the RAW body. An
  unverified event must never grant access.

Nothing here touches the live Stripe API: the SDK client is stubbed and
the webhook events are built locally with a local signing secret.
"""
import json
import os
import sys
import time

import pytest

WEBAPP = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, WEBAPP)

os.environ.setdefault("LCSW_DB_PATH", os.path.join(WEBAPP, "data", "test.sqlite3"))
os.environ.setdefault("LCSW_SECRET_KEY", "test-secret")

import db as db_mod  # noqa: E402
import stripe_payments as stripe_pay  # noqa: E402
from test_app import _mk_app, _signup, _login, _csrf  # noqa: E402


WEBHOOK_SECRET = "whsec_test_local_secret_for_signing"


# --- helpers -----------------------------------------------------------------

def _sign(payload, secret=WEBHOOK_SECRET, timestamp=None):
    """Produce a Stripe-Signature header for a raw body.

    Mirrors Stripe's scheme: t=<unix ts>,v1=<hmac_sha256(t.body)>.
    """
    import hashlib
    import hmac
    ts = timestamp if timestamp is not None else int(time.time())
    signed = b"%d.%s" % (ts, payload)
    sig = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return "t=%d,v1=%s" % (ts, sig)


def _event(event_type, session_obj, event_id="evt_test_1"):
    """Build a Stripe event payload (the JSON body Stripe would send)."""
    return {
        "id": event_id,
        "object": "event",
        "type": event_type,
        "api_version": "2026-09-30.endive",
        "created": int(time.time()),
        "livemode": False,
        "pending_webhooks": 1,
        "request": {"id": None, "idempotency_key": None},
        "data": {"object": session_obj},
    }


def _session_obj(session_id="cs_test_123", payment_status="paid",
                 amount_total=2900, currency="usd", profile_id="7",
                 metadata=None, customer="cus_test_1",
                 payment_intent="pi_test_1"):
    meta = {"profile_id": str(profile_id), "product_key": "lifetime",
            "environment": "local-qa"}
    if metadata is not None:
        meta = metadata
    return {
        "id": session_id,
        "object": "checkout.session",
        "amount_total": amount_total,
        "amount_subtotal": amount_total,
        "currency": currency,
        "customer": customer,
        "payment_intent": payment_intent,
        "payment_status": payment_status,
        "status": "complete",
        "client_reference_id": str(profile_id),
        "metadata": meta,
        "mode": "payment",
        "livemode": False,
    }


def _post_event(client, event, secret=WEBHOOK_SECRET, sign=True,
                headers=None):
    """POST a webhook event to the app, signed with the local secret."""
    payload = json.dumps(event).encode()
    hdrs = {"Content-Type": "application/json"}
    if headers:
        hdrs.update(headers)
    if sign:
        hdrs["Stripe-Signature"] = _sign(payload, secret)
    return client.post("/webhooks/stripe", data=payload, headers=hdrs)


@pytest.fixture
def stripe_env(monkeypatch):
    """A configured-but-local Stripe environment.

    The secret key is a syntactically valid but unusable placeholder:
    no test may reach the real Stripe API.
    """
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_placeholder_not_real")
    monkeypatch.setenv("STRIPE_PUBLISHABLE_KEY", "pk_test_placeholder")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.setenv("STRIPE_PRICE_ID", "price_test_placeholder")
    monkeypatch.setenv("STRIPE_PRODUCT_ID", "prod_test_placeholder")
    monkeypatch.setenv("STRIPE_ENVIRONMENT", "local-qa")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_local_fixture_only")
    monkeypatch.delenv("LCSW_STAGE", raising=False)
    # Signature checks use the real SDK locally, but price lookups must
    # never make network requests in the automated suite.
    client = stripe_pay._client()
    def no_network(*args, **kwargs):
        raise AssertionError("Stripe network calls are forbidden in unit tests.")
    monkeypatch.setattr(client._requestor, "request", no_network)
    def unavailable_price(*args, **kwargs):
        raise stripe_pay.StripeError("Price lookup is stubbed in unit tests.")
    monkeypatch.setattr(client.v1.prices, "retrieve", unavailable_price)
    from types import SimpleNamespace as NS
    monkeypatch.setattr(client.v1.checkout.sessions.line_items, "list",
        lambda *args, **kwargs: NS(data=[NS(quantity=1, price=NS(
            id="price_test_placeholder", product="prod_test_placeholder",
            type="one_time", currency="usd", livemode=False))], has_more=False))
    monkeypatch.setattr(stripe_pay, "_client", lambda: client)
    return monkeypatch


# --- purchases table ---------------------------------------------------------

def test_purchases_table_is_created_and_is_additive(tmp_path):
    """A fresh DB gets the purchases table, and creating it does not
    disturb existing profile rows."""
    path = str(tmp_path / "p.sqlite3")
    conn = db_mod.connect(path)
    db_mod.init_db(conn)
    pid = db_mod.create_user(conn, "keep@example.com", "h", "K", "U")
    db_mod.add_purchases_table(conn)
    cols = {r["name"] for r in conn.execute("PRAGMA table_info(purchases)")}
    assert "stripe_session_id" in cols
    assert "amount_cents" in cols
    assert "status" in cols
    # the pre-existing account is untouched
    row = conn.execute("SELECT email FROM profiles WHERE id=?", (pid,)).fetchone()
    assert row["email"] == "keep@example.com"
    conn.close()


def test_purchase_table_migration_is_idempotent(tmp_path):
    """Running the migration twice does not fail or duplicate anything."""
    path = str(tmp_path / "p.sqlite3")
    conn = db_mod.connect(path)
    db_mod.init_db(conn)
    db_mod.add_purchases_table(conn)
    db_mod.add_purchases_table(conn)
    conn.close()


def test_stripe_session_id_is_unique(tmp_path):
    """The UNIQUE constraint on stripe_session_id is the idempotency
    mechanism — a second row for the same session must be rejected."""
    path = str(tmp_path / "p.sqlite3")
    conn = db_mod.connect(path)
    db_mod.init_db(conn)
    pid = db_mod.create_user(conn, "u@example.com", "h", "U", "U")
    db_mod.create_pending_purchase(conn, pid, "cs_dup")
    import sqlite3
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(
            "INSERT INTO purchases (profile_id, stripe_session_id, product_key,"
            " amount_cents, currency, status, created_at)"
            " VALUES (?,?,'lifetime',0,'usd','pending',?)",
            (pid, "cs_dup", time.time()))
    conn.close()


def test_create_pending_purchase_is_idempotent(tmp_path):
    """Creating the attempt twice returns the same row rather than a
    second one."""
    path = str(tmp_path / "p.sqlite3")
    conn = db_mod.connect(path)
    db_mod.init_db(conn)
    pid = db_mod.create_user(conn, "u@example.com", "h", "U", "U")
    first = db_mod.create_pending_purchase(conn, pid, "cs_one")
    second = db_mod.create_pending_purchase(conn, pid, "cs_one")
    assert first == second
    count = conn.execute("SELECT COUNT(*) c FROM purchases").fetchone()["c"]
    assert count == 1
    conn.close()


def test_mark_purchase_paid_records_the_amount_actually_charged(tmp_path):
    """The stored amount is what was charged, not the list price."""
    path = str(tmp_path / "p.sqlite3")
    conn = db_mod.connect(path)
    db_mod.init_db(conn)
    pid = db_mod.create_user(conn, "u@example.com", "h", "U", "U")
    db_mod.create_pending_purchase(conn, pid, "cs_amt")
    assert db_mod.mark_purchase_paid(conn, "cs_amt", amount_cents=4900,
                                     currency="usd") is True
    row = db_mod.purchase_for_session(conn, "cs_amt")
    assert row["status"] == "paid"
    assert row["amount_cents"] == 4900
    assert row["paid_at"] is not None
    conn.close()


def test_mark_purchase_paid_reports_redelivery_as_not_granted(tmp_path):
    """A second fulfillment of the same session grants nothing new."""
    path = str(tmp_path / "p.sqlite3")
    conn = db_mod.connect(path)
    db_mod.init_db(conn)
    pid = db_mod.create_user(conn, "u@example.com", "h", "U", "U")
    db_mod.create_pending_purchase(conn, pid, "cs_twice")
    assert db_mod.mark_purchase_paid(conn, "cs_twice", amount_cents=2900) is True
    assert db_mod.mark_purchase_paid(conn, "cs_twice", amount_cents=2900) is False
    conn.close()


def test_has_paid_access_is_false_for_a_pending_purchase(tmp_path):
    """A pending attempt is not an entitlement."""
    path = str(tmp_path / "p.sqlite3")
    conn = db_mod.connect(path)
    db_mod.init_db(conn)
    pid = db_mod.create_user(conn, "u@example.com", "h", "U", "U")
    db_mod.create_pending_purchase(conn, pid, "cs_pending")
    assert db_mod.has_paid_access(conn, pid) is False
    db_mod.mark_purchase_paid(conn, "cs_pending", amount_cents=2900)
    assert db_mod.has_paid_access(conn, pid) is True
    conn.close()


def test_refunded_purchase_revokes_access(tmp_path):
    """A refund takes the entitlement away again."""
    path = str(tmp_path / "p.sqlite3")
    conn = db_mod.connect(path)
    db_mod.init_db(conn)
    pid = db_mod.create_user(conn, "u@example.com", "h", "U", "U")
    db_mod.create_pending_purchase(conn, pid, "cs_ref")
    db_mod.mark_purchase_paid(conn, "cs_ref", amount_cents=2900)
    assert db_mod.has_paid_access(conn, pid) is True
    db_mod.mark_purchase_refunded(conn, "cs_ref")
    assert db_mod.has_paid_access(conn, pid) is False
    assert db_mod.purchase_for_session(conn, "cs_ref")["status"] == "refunded"
    conn.close()


# --- webhook: signature verification ----------------------------------------

def test_webhook_rejects_a_request_with_no_signature(stripe_env, tmp_path,
                                                      monkeypatch):
    """No signature -> no access. This is the negative case that makes
    the endpoint safe to expose."""
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="buyer@example.com")
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = db_mod.profile_by_email(conn, "buyer@example.com")["id"]
    db_mod.create_pending_purchase(conn, pid, "cs_unsigned")
    conn.close()

    resp = _post_event(client, _event("checkout.session.completed",
                                       _session_obj("cs_unsigned", profile_id=pid)),
                       sign=False)
    assert resp.status_code == 400

    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    assert db_mod.has_paid_access(conn, pid) is False
    conn.close()


def test_webhook_rejects_a_bad_signature(stripe_env, tmp_path, monkeypatch):
    """A signature made with the wrong secret must not grant access."""
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="buyer@example.com")
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = db_mod.profile_by_email(conn, "buyer@example.com")["id"]
    db_mod.create_pending_purchase(conn, pid, "cs_badsig")
    conn.close()

    resp = _post_event(client, _event("checkout.session.completed",
                                       _session_obj("cs_badsig", profile_id=pid)),
                       secret="whsec_the_wrong_secret")
    assert resp.status_code == 400

    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    assert db_mod.has_paid_access(conn, pid) is False
    conn.close()


def test_webhook_rejects_a_tampered_body(stripe_env, tmp_path, monkeypatch):
    """Changing the body after it was signed invalidates the signature."""
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="buyer@example.com")
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = db_mod.profile_by_email(conn, "buyer@example.com")["id"]
    db_mod.create_pending_purchase(conn, pid, "cs_tampered")
    conn.close()

    event = _event("checkout.session.completed",
                   _session_obj("cs_tampered", profile_id=pid))
    payload = json.dumps(event).encode()
    signature = _sign(payload)
    # tamper: change the amount after signing
    tampered = json.dumps(dict(event, created=1)).encode()
    resp = client.post("/webhooks/stripe", data=tampered,
                        headers={"Content-Type": "application/json",
                                 "Stripe-Signature": signature})
    assert resp.status_code == 400

    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    assert db_mod.has_paid_access(conn, pid) is False
    conn.close()


def test_webhook_refuses_when_no_secret_is_configured(stripe_env, tmp_path,
                                                       monkeypatch):
    """An unconfigured endpoint must refuse, not accept unverified
    events."""
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "")
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="buyer@example.com")
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = db_mod.profile_by_email(conn, "buyer@example.com")["id"]
    db_mod.create_pending_purchase(conn, pid, "cs_nosecret")
    conn.close()

    resp = _post_event(client, _event("checkout.session.completed",
                                       _session_obj("cs_nosecret", profile_id=pid)))
    assert resp.status_code == 400

    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    assert db_mod.has_paid_access(conn, pid) is False
    conn.close()


# --- webhook: fulfillment ----------------------------------------------------

def test_signed_webhook_grants_access(stripe_env, tmp_path, monkeypatch):
    """A correctly signed event grants the entitlement and records the
    amount charged."""
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="buyer@example.com")
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = db_mod.profile_by_email(conn, "buyer@example.com")["id"]
    db_mod.create_pending_purchase(conn, pid, "cs_ok")
    conn.close()

    resp = _post_event(client, _event("checkout.session.completed",
                                       _session_obj("cs_ok", amount_total=2900,
                                                    profile_id=pid)))
    assert resp.status_code == 200

    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    row = db_mod.purchase_for_session(conn, "cs_ok")
    assert row["status"] == "paid"
    assert row["amount_cents"] == 2900
    assert db_mod.has_paid_access(conn, pid) is True
    conn.close()


def test_redelivered_event_grants_access_once(stripe_env, tmp_path,
                                               monkeypatch):
    """Stripe retries webhooks. The same event twice must not double up."""
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="buyer@example.com")
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = db_mod.profile_by_email(conn, "buyer@example.com")["id"]
    db_mod.create_pending_purchase(conn, pid, "cs_retry")
    conn.close()

    event = _event("checkout.session.completed",
                   _session_obj("cs_retry", profile_id=pid))
    assert _post_event(client, event).status_code == 200
    assert _post_event(client, event).status_code == 200
    assert _post_event(client, event).status_code == 200

    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    rows = conn.execute(
        "SELECT COUNT(*) c FROM purchases WHERE stripe_session_id='cs_retry'"
    ).fetchone()["c"]
    assert rows == 1
    assert db_mod.has_paid_access(conn, pid) is True
    conn.close()


def test_unpaid_session_does_not_grant_access(stripe_env, tmp_path,
                                              monkeypatch):
    """A completed session that is still UNPAID (delayed notification
    method) must not grant access."""
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="buyer@example.com")
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = db_mod.profile_by_email(conn, "buyer@example.com")["id"]
    db_mod.create_pending_purchase(conn, pid, "cs_unpaid")
    conn.close()

    resp = _post_event(client, _event("checkout.session.completed",
                                       _session_obj("cs_unpaid",
                                                    payment_status="unpaid",
                                                    profile_id=pid)))
    assert resp.status_code == 200

    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    assert db_mod.has_paid_access(conn, pid) is False
    assert db_mod.purchase_for_session(conn, "cs_unpaid")["status"] == "pending"
    conn.close()


def test_async_payment_succeeded_grants_access(stripe_env, tmp_path,
                                                monkeypatch):
    """The late-clearing event is the one that fulfills a delayed
    payment method."""
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="buyer@example.com")
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = db_mod.profile_by_email(conn, "buyer@example.com")["id"]
    db_mod.create_pending_purchase(conn, pid, "cs_async")
    conn.close()

    # first: completed but unpaid
    _post_event(client, _event("checkout.session.completed",
                                _session_obj("cs_async", payment_status="unpaid",
                                             profile_id=pid)))
    # then: the money actually cleared
    resp = _post_event(client, _event("checkout.session.async_payment_succeeded",
                                       _session_obj("cs_async",
                                                    payment_status="paid",
                                                    profile_id=pid)))
    assert resp.status_code == 200

    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    assert db_mod.has_paid_access(conn, pid) is True
    conn.close()


def test_async_payment_failed_does_not_grant_access(stripe_env, tmp_path,
                                                     monkeypatch):
    """A failed delayed payment leaves the purchase unpaid."""
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="buyer@example.com")
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = db_mod.profile_by_email(conn, "buyer@example.com")["id"]
    db_mod.create_pending_purchase(conn, pid, "cs_failed")
    conn.close()

    resp = _post_event(client, _event("checkout.session.async_payment_failed",
                                       _session_obj("cs_failed",
                                                    profile_id=pid)))
    assert resp.status_code == 200

    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    assert db_mod.has_paid_access(conn, pid) is False
    assert db_mod.purchase_for_session(conn, "cs_failed")["status"] == "failed"
    conn.close()


def test_profile_is_read_from_client_reference_id_when_metadata_is_absent(
        stripe_env, tmp_path, monkeypatch):
    """client_reference_id is the primary path; metadata is the backup."""
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="buyer@example.com")
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = db_mod.profile_by_email(conn, "buyer@example.com")["id"]
    db_mod.create_pending_purchase(conn, pid, "cs_refid")
    conn.close()

    session = _session_obj("cs_refid", profile_id=pid, metadata={"environment": "local-qa"})
    resp = _post_event(client, _event("checkout.session.completed", session))
    assert resp.status_code == 200

    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    assert db_mod.has_paid_access(conn, pid) is True
    conn.close()


def test_metadata_is_read_from_a_real_stripe_object(stripe_env, tmp_path,
                                                    monkeypatch):
    """Stripe returns metadata as a StripeObject, NOT a dict.

    It has no .get(), .items() or .keys() — only .to_dict(). The
    fulfillment path must read a real StripeObject correctly, because
    that is what an actual webhook event carries.

    The object is constructed locally (no API call): the point is the
    TYPE, not the data.
    """
    import stripe

    session = stripe.StripeObject.construct_from({
        "id": "cs_shape_test",
        "object": "checkout.session",
        "payment_status": "paid",
        "amount_total": 2900,
        "currency": "usd",
        "client_reference_id": "42",
        "metadata": {"profile_id": "42", "product_key": "lifetime"},
    }, "sk_test_fixture")
    assert not isinstance(session.metadata, dict), (
        "precondition: Stripe metadata must be a StripeObject for this "
        "test to be meaningful")
    with pytest.raises(AttributeError):
        session.metadata.get("profile_id")  # proves it is not dict-like

    # the helper reads it anyway
    assert stripe_pay._metadata(session) == {"profile_id": "42",
                                             "product_key": "lifetime"}
    assert stripe_pay._profile_id_from_session(session) == 42


def test_metadata_helper_tolerates_plain_dicts_and_junk(stripe_env):
    """The helper must not explode on a plain dict or on an object with
    no usable metadata."""
    assert stripe_pay._metadata(object()) == {}

    class _WithPlainDict:
        metadata = {"a": "b"}

    assert stripe_pay._metadata(_WithPlainDict()) == {"a": "b"}


def test_event_without_any_profile_is_ignored_not_guessed(stripe_env, tmp_path,
                                                           monkeypatch):
    """A session we cannot map to a profile must not be guessed at."""
    client, _ = _mk_app(tmp_path, monkeypatch)
    session = _session_obj("cs_orphan", profile_id="", metadata={})
    session.pop("client_reference_id", None)
    resp = _post_event(client, _event("checkout.session.completed", session))
    assert resp.status_code == 200
    assert resp.get_json()["result"] == "unmapped"


def test_unknown_event_type_is_ignored(stripe_env, tmp_path, monkeypatch):
    """An event we do not handle is ignored, not processed."""
    client, _ = _mk_app(tmp_path, monkeypatch)
    resp = _post_event(client, _event("invoice.created",
                                       _session_obj("cs_other")))
    assert resp.status_code == 200
    assert resp.get_json()["result"] == "ignored"


def test_webhook_needs_no_session_and_no_csrf(stripe_env, tmp_path, monkeypatch):
    """Stripe has no session and does not send our CSRF token, so the
    endpoint must work without either — while still verifying the
    signature."""
    client, _ = _mk_app(tmp_path, monkeypatch)
    # not signed in at all
    resp = _post_event(client, _event("checkout.session.completed",
                                       _session_obj("cs_nosession")))
    assert resp.status_code == 200


# --- checkout route ----------------------------------------------------------

def test_checkout_requires_a_signed_in_account(tmp_path, monkeypatch):
    """The buy button must not work for a signed-out visitor."""
    client, _ = _mk_app(tmp_path, monkeypatch)
    resp = client.post("/checkout", data={"csrf_token": "x"})
    assert resp.status_code in (302, 303, 401)
    assert "/login" in resp.headers.get("Location", "")


def test_checkout_requires_a_valid_csrf_token(stripe_env, tmp_path,
                                               monkeypatch):
    """Starting a purchase is a state-changing POST: CSRF applies."""
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="buyer@example.com")
    resp = client.post("/checkout", data={"csrf_token": "not-the-token"})
    assert resp.status_code == 400


def test_purchase_page_requires_a_signed_in_account(tmp_path, monkeypatch):
    client, _ = _mk_app(tmp_path, monkeypatch)
    resp = client.get("/purchase")
    assert resp.status_code in (302, 303, 401)
    assert "/login" in resp.headers.get("Location", "")


def test_purchase_page_renders_when_not_configured(tmp_path, monkeypatch):
    """Without a Stripe key the page still renders and says so — it does
    not crash."""
    monkeypatch.delenv("STRIPE_SECRET_KEY", raising=False)
    monkeypatch.delenv("STRIPE_PRICE_ID", raising=False)
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="buyer@example.com")
    resp = client.get("/purchase")
    assert resp.status_code == 200
    assert b"not available" in resp.data


def test_success_page_does_not_grant_access_by_itself(stripe_env, tmp_path,
                                                       monkeypatch):
    """The return page DISPLAYS state. Visiting it with a session id must
    not mark the purchase paid — only the webhook can do that."""
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="buyer@example.com")
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = db_mod.profile_by_email(conn, "buyer@example.com")["id"]
    db_mod.create_pending_purchase(conn, pid, "cs_page")
    conn.close()

    resp = client.get("/purchase/complete?session_id=cs_page")
    assert resp.status_code == 200
    assert b"Confirming your payment" in resp.data

    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    assert db_mod.has_paid_access(conn, pid) is False
    conn.close()


def test_success_page_reports_paid_after_the_webhook(stripe_env, tmp_path,
                                                      monkeypatch):
    """After the webhook has run, the same page shows the confirmed
    state."""
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="buyer@example.com")
    conn = db_mod.connect(str(tmp_path / "app.sqlite3"))
    pid = db_mod.profile_by_email(conn, "buyer@example.com")["id"]
    db_mod.create_pending_purchase(conn, pid, "cs_page2")
    conn.close()

    _post_event(client, _event("checkout.session.completed",
                               _session_obj("cs_page2", profile_id=pid)))
    resp = client.get("/purchase/complete?session_id=cs_page2")
    assert resp.status_code == 200
    assert b"payment confirmed" in resp.data.lower()
    assert b"Subscription status is Active" in resp.data


# --- config helpers ----------------------------------------------------------

def test_is_configured_needs_key_price_and_webhook(monkeypatch):
    monkeypatch.setenv("STRIPE_PRODUCT_ID", "prod_fixture")
    monkeypatch.setenv("STRIPE_ENVIRONMENT", "local-qa")
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_x")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", WEBHOOK_SECRET)
    monkeypatch.delenv("STRIPE_PRICE_ID", raising=False)
    assert stripe_pay.is_configured() is False
    monkeypatch.setenv("STRIPE_PRICE_ID", "price_x")
    assert stripe_pay.is_configured() is True
    monkeypatch.delenv("STRIPE_ENVIRONMENT")
    assert stripe_pay.is_configured() is False


def test_test_mode_detection(monkeypatch):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_abc")
    assert stripe_pay.is_test_mode() is True
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_live_abc")
    assert stripe_pay.is_test_mode() is False
    monkeypatch.setenv("STRIPE_SECRET_KEY", "rk_test_abc")
    assert stripe_pay.is_test_mode() is True


def test_config_helpers_never_leak_into_a_rendered_page(stripe_env, tmp_path,
                                                        monkeypatch):
    """The config helpers return values (the app needs them), but no
    secret may reach a rendered page or a log line.

    The invariant that matters is where the values END UP, not that a
    helper can return them.
    """
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_fixture_sentinel")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_supersecret")
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="buyer@example.com")

    for path in ("/purchase", "/app", "/purchase/complete"):
        resp = client.get(path)
        body = resp.data.decode()
        assert "sk_test_fixture_sentinel" not in body
        assert "whsec_supersecret" not in body
        # and no key-like token at all
        assert "sk_test_" not in body
        assert "whsec_" not in body


def test_webhook_response_does_not_echo_the_secret(stripe_env, tmp_path,
                                                    monkeypatch):
    """The webhook's own response body must not carry the secret."""
    client, _ = _mk_app(tmp_path, monkeypatch)
    resp = _post_event(client, _event("checkout.session.completed",
                                       _session_obj("cs_leak")))
    assert b"whsec_" not in resp.data
    assert b"sk_test_" not in resp.data
