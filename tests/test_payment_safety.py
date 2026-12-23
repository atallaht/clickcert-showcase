"""Regression coverage for the interrupted Stripe integration takeover."""
from types import SimpleNamespace as NS
import pytest
import stripe_payments as stripe_pay
import db as db_mod
from test_app import _mk_app, _signup, _signup_verified
from test_payments import stripe_env, _event, _session_obj, _post_event


@pytest.mark.parametrize("defect", ["price", "product", "api", "historical"])
def test_fulfillment_verifies_actual_line_items(stripe_env, tmp_path, monkeypatch, defect, caplog):
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="lineitems@example.com")
    with db_mod.connect(str(tmp_path / "app.sqlite3")) as conn:
        pid = db_mod.profile_by_email(conn, "lineitems@example.com")["id"]
        db_mod.create_pending_purchase(conn, pid, "cs_items", stripe_price_id="price_original")
    price = NS(id="price_original", product="prod_test_placeholder", type="one_time",
               currency="usd", livemode=False)
    if defect == "price":
        price.id = "price_unrelated"
    if defect == "product":
        price.product = "prod_unrelated"
    def line_items(session_id, **kwargs):
        assert session_id == "cs_items"
        if defect == "api":
            raise RuntimeError("provider private payload")
        return NS(data=[NS(price=price, quantity=1)], has_more=False)
    monkeypatch.setattr(stripe_pay._client().v1.checkout.sessions.line_items, "list", line_items)
    response = _post_event(client, _event("checkout.session.completed", _session_obj("cs_items", profile_id=pid)))
    assert response.status_code == (500 if defect == "api" else 200)
    assert "provider private payload" not in caplog.text
    with db_mod.connect(str(tmp_path / "app.sqlite3")) as conn:
        row = db_mod.purchase_for_session(conn, "cs_items")
        if defect == "historical":
            assert row["status"] == "paid"
            assert row["stripe_price_id"] == "price_original"
        else:
            assert row["status"] == "pending"
            assert not conn.execute("SELECT subscription_active FROM profiles WHERE id=?", (pid,)).fetchone()[0]

@pytest.mark.parametrize("operation", ["create", "retrieve", "signature"])
def test_sdk_errors_do_not_embed_provider_payload(stripe_env, monkeypatch, operation):
    payload = "private-provider-payload"
    def fail(*args, **kwargs):
        raise RuntimeError(payload)
    api = stripe_pay._client()
    if operation == "create":
        monkeypatch.setattr(stripe_pay, "active_price", lambda: 2950)
        monkeypatch.setattr(api.v1.checkout.sessions, "create", fail)
        call = lambda: stripe_pay.create_checkout_session({"id": 1}, "https://example.com/ok", "https://example.com/cancel")
    elif operation == "retrieve":
        monkeypatch.setattr(api.v1.checkout.sessions, "retrieve", fail)
        call = lambda: stripe_pay.retrieve_session("cs_safe")
    else:
        monkeypatch.setattr(api, "construct_event", fail)
        call = lambda: stripe_pay.construct_event(b"{}", "signature")
    with pytest.raises(stripe_pay.StripeError) as error:
        call()
    assert payload not in str(error.value)



def test_paid_return_reports_current_inactive_subscription(stripe_env, tmp_path, monkeypatch):
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="deactivated@example.com")
    with db_mod.connect(str(tmp_path / "app.sqlite3")) as conn:
        pid = db_mod.profile_by_email(conn, "deactivated@example.com")["id"]
        db_mod.create_pending_purchase(conn, pid, "cs_deactivated")
        db_mod.mark_purchase_paid(conn, "cs_deactivated", amount_cents=2950)
        db_mod.set_subscription_active(conn, pid, False)
    response = client.get("/purchase/complete?session_id=cs_deactivated")
    assert b"Payment confirmed" in response.data
    assert b"Subscription status is Inactive" in response.data
    assert b"your access is active" not in response.data.lower()
    assert b"Subscription status is Active" not in response.data



def test_sequential_checkout_reuses_pending_session(stripe_env, tmp_path, monkeypatch):
    from test_app import _csrf
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup_verified(client, email="retry@example.com")
    api = stripe_pay._client()
    calls = []
    monkeypatch.setattr(stripe_pay, "active_price", lambda: 2950)
    def create(params, options=None):
        calls.append((params, options))
        return NS(id="cs_reused", url="https://checkout.stripe.com/reused")
    monkeypatch.setattr(api.v1.checkout.sessions, "create", create)
    monkeypatch.setattr(api.v1.checkout.sessions, "retrieve", lambda sid: NS(
        id=sid, url="https://checkout.stripe.com/reused", status="open", payment_status="unpaid"))
    token = _csrf(client)
    first = client.post("/checkout", data={"csrf_token": token})
    second = client.post("/checkout", data={"csrf_token": token})
    assert first.status_code == second.status_code == 303
    assert first.location == second.location
    assert len(calls) == 1
    assert calls[0][1]["idempotency_key"]
    assert calls[0][0]["metadata"]["environment"] == "local-qa"


def test_checkout_explicitly_disables_managed_payments(stripe_env, monkeypatch):
    import hashlib
    import json
    calls = []
    monkeypatch.setattr(stripe_pay, "active_price", lambda: 2900)
    def create(params, options=None):
        calls.append((params, options))
        return NS(id="cs_unmanaged", url="https://checkout.stripe.com/test")
    monkeypatch.setattr(stripe_pay._client().v1.checkout.sessions, "create", create)
    success_url = "https://example.com/purchase/complete?session_id={CHECKOUT_SESSION_ID}"
    cancel_url = "https://example.com/app"
    for _ in range(2):
        stripe_pay.create_checkout_session({"id": 99}, success_url, cancel_url)
    assert calls[0][0]["managed_payments"] == {"enabled": False}
    old_identity = [stripe_pay.environment(), "99", stripe_pay.PRODUCT_KEY,
                    None, success_url, cancel_url]
    old_key = "clickcert-checkout-" + hashlib.sha256(
        json.dumps(old_identity, separators=(",", ":")).encode()).hexdigest()
    assert calls[0][1]["idempotency_key"] != old_key
    assert calls[0] == calls[1]


def test_ambiguous_retry_keeps_key_when_price_config_changes(stripe_env, monkeypatch):
    calls = []
    monkeypatch.setattr(stripe_pay, "active_price", lambda: 2950)
    def create(params, options=None):
        calls.append(options["idempotency_key"])
        return NS(id="cs_retry_config", url="https://checkout.stripe.com/retry")
    monkeypatch.setattr(stripe_pay._client().v1.checkout.sessions, "create", create)
    for price in ("price_before", "price_after"):
        monkeypatch.setenv("STRIPE_PRICE_ID", price)
        stripe_pay.create_checkout_session({"id": 99}, "https://example.com/ok", "https://example.com/cancel")
    # A config change must produce an idempotency mismatch, not silently
    # create another charge after a lost response/pending insert failure.
    assert calls[0] == calls[1]


def test_concurrent_checkout_uses_same_stripe_idempotency_key(stripe_env, monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    barrier = threading.Barrier(2)
    calls = []
    monkeypatch.setattr(stripe_pay, "active_price", lambda: 2950)
    def create(params, options=None):
        calls.append((params, options))
        barrier.wait(timeout=5)
        return NS(id="cs_same", url="https://checkout.stripe.com/same")
    monkeypatch.setattr(stripe_pay._client().v1.checkout.sessions, "create", create)
    def checkout(_):
        return stripe_pay.create_checkout_session({"id": 99, "email": "race@example.com"},
            "https://example.com/purchase/complete?session_id={CHECKOUT_SESSION_ID}", "https://example.com/app")
    with ThreadPoolExecutor(max_workers=2) as executor:
        results = list(executor.map(checkout, range(2)))
    assert results[0] == results[1]
    assert calls[0][1] and calls[0][1] == calls[1][1]
    assert calls[0][0] == calls[1][0]



def test_checkout_success_url_is_https_from_lcswwbase_url(stripe_env, tmp_path, monkeypatch):
    """Regression (staging 502, 2026-10-20): the checkout route computed
    success/cancel URLs with url_for(_external=True), which behind the edge
    proxies resolves to plain http://host — Stripe rejects a non-https
    success_url for a real domain and every checkout died with 'We could
    not start checkout'. The URLs are now built from LCSWBASE_URL, the same
    configured origin the mailer uses for reset links."""
    from test_app import _csrf
    price = NS(unit_amount=2950, currency="usd", active=True, type="one_time",
               livemode=False, product="prod_test_placeholder")
    calls = []
    class Sessions:
        def create(self, params, options=None):
            calls.append(params)
            return NS(id="cs_host", url="https://checkout.stripe.com/test")
    monkeypatch.setattr(stripe_pay, "_client", lambda: NS(
        v1=NS(prices=NS(retrieve=lambda _: price),
              checkout=NS(sessions=Sessions()))))
    monkeypatch.setenv("LCSWBASE_URL", "https://stage1.clickcert.org")
    monkeypatch.delenv("LCSW_STAGE", raising=False)
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup_verified(client, email="hosturl@example.com")
    response = client.post("/checkout", data={"csrf_token": _csrf(client)})
    assert response.status_code in (302, 303)
    params = calls[0]
    assert params["success_url"].startswith(
        "https://stage1.clickcert.org/purchase/complete?session_id=")
    assert "{CHECKOUT_SESSION_ID}" in params["success_url"]
    assert params["cancel_url"] == "https://stage1.clickcert.org/app"


def test_staging_checkout_requires_explicit_https_base(stripe_env, tmp_path, monkeypatch):
    """A staging deployment must set LCSWBASE_URL explicitly. An unset or
    non-https base must refuse checkout (503) rather than build a wrong
    success URL or point sandbox sessions at another environment's host."""
    from test_app import _csrf
    calls = []
    def create(params, options=None):
        calls.append(params)
        raise AssertionError("must not be called")
    price_ret = lambda _: NS(unit_amount=2950, currency="usd", active=True,
                             type="one_time", livemode=False,
                             product="prod_test_placeholder")
    monkeypatch.setattr(stripe_pay, "_client", lambda: NS(
        v1=NS(prices=NS(retrieve=price_ret),
              checkout=NS(sessions=NS(create=create)))))
    monkeypatch.setenv("LCSW_STAGE", "stage1")
    monkeypatch.delenv("LCSWBASE_URL", raising=False)
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup_verified(client, email="stagebase@example.com")
    response = client.post("/checkout", data={"csrf_token": _csrf(client)})
    assert response.status_code == 503
    assert not calls
    assert b"Payments are not available right now" in response.data


def test_url_config_change_gets_a_fresh_idempotency_key(stripe_env, monkeypatch):
    """Regression (staging 502 brick, 2026-10-20): the idempotency identity
    excluded the success/cancel URLs, so fixing the http→https URL bug left
    every pre-fix profile colliding with its own recorded key — Stripe
    IdempotencyError ('Keys for idempotent requests can only be used with
    the same parameters...') on EVERY retry for ~24h while the key is
    retained. The URLs are part of the checkout contract params and belong
    in the key identity; the price-config-change pin above is unaffected
    (the URLs do not change with a price change)."""
    calls = []
    monkeypatch.setattr(stripe_pay, "active_price", lambda: 2950)
    def create(params, options=None):
        calls.append(options["idempotency_key"])
        return NS(id=session_url, url="https://checkout.stripe.com/sess")
    session_url = "cs"
    monkeypatch.setattr(stripe_pay._client().v1.checkout.sessions, "create", create)
    profile = {"id": 77, "email": "urlkey@example.com"}
    stripe_pay.create_checkout_session(profile, "http://stage1.clickcert.org/purchase/complete?session_id={CHECKOUT_SESSION_ID}", "http://stage1.clickcert.org/app")
    stripe_pay.create_checkout_session(profile, "https://stage1.clickcert.org/purchase/complete?session_id={CHECKOUT_SESSION_ID}", "https://stage1.clickcert.org/app")
    assert calls[0] != calls[1]
    # same params again -> same key (replay safety unchanged)
    stripe_pay.create_checkout_session(profile, "https://stage1.clickcert.org/purchase/complete?session_id={CHECKOUT_SESSION_ID}", "https://stage1.clickcert.org/app")
    assert calls[1] == calls[2]


@pytest.mark.parametrize("state", ["paid", "manual"])
def test_checkout_refuses_existing_paid_or_active_account(stripe_env, tmp_path, monkeypatch, state):
    from test_app import _csrf
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="existing@example.com")
    with db_mod.connect(str(tmp_path / "app.sqlite3")) as conn:
        pid = db_mod.profile_by_email(conn, "existing@example.com")["id"]
        if state == "paid":
            db_mod.create_pending_purchase(conn, pid, "cs_existing")
            db_mod.mark_purchase_paid(conn, "cs_existing", amount_cents=2900)
            db_mod.set_subscription_active(conn, pid, False)
        else:
            db_mod.set_subscription_active(conn, pid, True)
    calls = []
    monkeypatch.setattr(stripe_pay, "create_checkout_session", lambda *a, **k: calls.append(True) or {"id": "cs_new", "url": "https://checkout.stripe.com/test"})
    response = client.post("/checkout", data={"csrf_token": _csrf(client)})
    assert response.status_code == 409
    assert not calls



@pytest.mark.parametrize("event_type", ["checkout.session.completed", "checkout.session.async_payment_failed"])
@pytest.mark.parametrize("binding", [None, "different-environment"])
@pytest.mark.parametrize("pending", [False, True])
def test_foreign_environment_cannot_fulfill_overlapping_profile(stripe_env, tmp_path, monkeypatch, binding, pending, event_type):
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="overlap@example.com")
    monkeypatch.setenv("STRIPE_ENVIRONMENT", "local-qa")
    with db_mod.connect(str(tmp_path / "app.sqlite3")) as conn:
        pid = db_mod.profile_by_email(conn, "overlap@example.com")["id"]
        if pending:
            db_mod.create_pending_purchase(conn, pid, "cs_foreign")
    meta = {"profile_id": str(pid), "product_key": "lifetime"}
    if binding:
        meta["environment"] = binding
    response = _post_event(client, _event(event_type,
        _session_obj("cs_foreign", profile_id=pid, metadata=meta)))
    assert response.status_code == 200
    with db_mod.connect(str(tmp_path / "app.sqlite3")) as conn:
        row = db_mod.purchase_for_session(conn, "cs_foreign")
        assert (row and row["status"] == "pending") if pending else row is None
        assert not conn.execute("SELECT subscription_active FROM profiles WHERE id=?", (pid,)).fetchone()[0]



@pytest.mark.parametrize("key", ["sk_live_synthetic", "rk_live_synthetic", "unknown_synthetic"])
def test_stage_rejects_unsafe_key_in_config_and_direct_client(monkeypatch, key):
    monkeypatch.setenv("LCSW_STAGE", "stage1")
    monkeypatch.setenv("STRIPE_SECRET_KEY", key)
    monkeypatch.setenv("STRIPE_PRICE_ID", "price_fixture")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_fixture")
    monkeypatch.setenv("STRIPE_ENVIRONMENT", "stage1")
    assert stripe_pay.is_configured() is False
    with pytest.raises(stripe_pay.StripeNotConfigured):
        stripe_pay._client()
    if key.startswith("unknown"):
        with pytest.raises(stripe_pay.StripeNotConfigured):
            stripe_pay.is_test_mode()



def test_refund_cannot_use_foreign_profile_or_session_metadata(stripe_env, tmp_path, monkeypatch):
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="refund-boundary@example.com")
    with db_mod.connect(str(tmp_path / "app.sqlite3")) as conn:
        pid = db_mod.profile_by_email(conn, "refund-boundary@example.com")["id"]
        db_mod.create_pending_purchase(conn, pid, "cs_local")
        db_mod.mark_purchase_paid(conn, "cs_local", amount_cents=2950,
                                  stripe_payment_intent_id="pi_local")
    charge = {"id": "ch_foreign", "object": "charge", "payment_intent": "pi_foreign",
              "refunded": True, "metadata": {"profile_id": str(pid), "session_id": "cs_local",
              "product_key": "lifetime", "environment": "other-environment"}}
    # Unknown PIs are retried (including legitimate out-of-order refunds),
    # never guessed from a numeric owner or attacker-supplied Session metadata.
    assert _post_event(client, _event("charge.refunded", charge)).status_code == 500
    with db_mod.connect(str(tmp_path / "app.sqlite3")) as conn:
        assert db_mod.purchase_for_session(conn, "cs_local")["status"] == "paid"
        assert conn.execute("SELECT subscription_active FROM profiles WHERE id=?", (pid,)).fetchone()[0] == 1


def test_return_page_does_not_disclose_another_accounts_purchase(stripe_env, tmp_path, monkeypatch):
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="viewer@example.com")
    with db_mod.connect(str(tmp_path / "app.sqlite3")) as conn:
        other = db_mod.create_user(conn, "other@example.com", "hash", "Other", "User")
        db_mod.create_pending_purchase(conn, other, "cs_other")
        db_mod.mark_purchase_paid(conn, "cs_other", amount_cents=12345)
    response = client.get("/purchase/complete?session_id=cs_other")
    assert response.status_code == 404
    assert b"123.45" not in response.data


def test_invalid_payment_state_or_identity_cannot_activate(stripe_env, tmp_path, monkeypatch):
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="safe@example.com")
    with db_mod.connect(str(tmp_path / "app.sqlite3")) as conn:
        pid = db_mod.profile_by_email(conn, "safe@example.com")["id"]
        other = db_mod.create_user(conn, "other@example.com", "hash", "O", "U")
        db_mod.create_pending_purchase(conn, pid, "cs_safe")
    for changes in ({"payment_status": None}, {"mode": "subscription"},
                    {"livemode": True}, {"client_reference_id": str(other)}):
        session = _session_obj("cs_safe", profile_id=pid)
        session.update(changes)
        response = _post_event(client, _event("checkout.session.completed", session))
        assert response.status_code == 200
        with db_mod.connect(str(tmp_path / "app.sqlite3")) as conn:
            assert not db_mod.has_paid_access(conn, pid)
            assert not conn.execute("SELECT subscription_active FROM profiles WHERE id=?", (pid,)).fetchone()[0]


def test_checkout_refuses_without_webhook_configuration(stripe_env, tmp_path, monkeypatch):
    from test_app import _csrf
    import stripe_payments
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="checkout@example.com")
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "")
    called = []
    def create(*args, **kwargs):
        called.append(True)
        return {"id": "cs_no_webhook", "url": "https://checkout.stripe.com/test"}
    monkeypatch.setattr(stripe_payments, "create_checkout_session", create)
    response = client.post("/checkout", data={"csrf_token": _csrf(client)})
    assert response.status_code == 503
    assert not called


def test_checkout_checks_price_and_displays_exact_cents(stripe_env, tmp_path, monkeypatch):
    import stripe_payments
    from types import SimpleNamespace
    from test_app import _csrf
    price = SimpleNamespace(unit_amount=2950, currency="usd", active=True,
                            type="one_time", livemode=False, product="prod_test_placeholder")
    calls = []
    class Sessions:
        def create(self, params, options=None):
            calls.append(params)
            return SimpleNamespace(id="cs_price", url="https://checkout.stripe.com/test")
    api = SimpleNamespace(v1=SimpleNamespace(prices=SimpleNamespace(retrieve=lambda _: price),
                                             checkout=SimpleNamespace(sessions=Sessions())))
    monkeypatch.setattr(stripe_payments, "_client", lambda: api)
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup_verified(client, email="price@example.com")
    assert b"$29.50" in client.get("/purchase").data
    for field, value in (("currency", "eur"), ("active", False), ("type", "recurring"), ("livemode", True)):
        original = getattr(price, field)
        setattr(price, field, value)
        response = client.post("/checkout", data={"csrf_token": _csrf(client)})
        assert response.status_code == 502
        assert not calls
        setattr(price, field, original)
    assert client.post("/checkout", data={"csrf_token": _csrf(client)}).status_code == 303
    assert len(calls) == 1


@pytest.mark.parametrize("status,heading", [("failed", b"Payment failed"), ("refunded", b"Payment refunded")])
def test_return_page_distinguishes_terminal_states(stripe_env, tmp_path, monkeypatch, status, heading):
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="status@example.com")
    with db_mod.connect(str(tmp_path / "app.sqlite3")) as conn:
        pid = db_mod.profile_by_email(conn, "status@example.com")["id"]
        db_mod.create_pending_purchase(conn, pid, "cs_status")
        conn.execute("UPDATE purchases SET status=? WHERE stripe_session_id='cs_status'", (status,))
    response = client.get("/purchase/complete?session_id=cs_status")
    assert heading in response.data
    assert b"Confirming your payment" not in response.data


def test_concurrent_pending_creation_is_idempotent(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    import threading
    path = str(tmp_path / "race.sqlite3")
    with db_mod.connect(path) as conn:
        db_mod.init_db(conn)
        pid = db_mod.create_user(conn, "race@example.com", "hash", "R", "U")
    barrier = threading.Barrier(2)

    def create():
        conn = db_mod.connect(path)
        class ConcurrentConnection:
            def execute(self, sql, args=()):
                cursor = conn.execute(sql, args)
                if sql.startswith("SELECT id FROM purchases"):
                    # Both readers see the missing row before either inserts.
                    result = cursor.fetchone()
                    barrier.wait(timeout=5)
                    class Result:
                        def fetchone(self):
                            return result
                    return Result()
                return cursor
            def commit(self):
                conn.commit()
        try:
            return db_mod.create_pending_purchase(ConcurrentConnection(), pid, "cs_race")
        finally:
            conn.close()
    with ThreadPoolExecutor(max_workers=2) as executor:
        first, second = list(executor.map(lambda _: create(), range(2)))
    assert first == second


def test_refund_event_matches_payment_intent_and_survives_redelivery(stripe_env, tmp_path, monkeypatch):
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="refund@example.com")
    with db_mod.connect(str(tmp_path / "app.sqlite3")) as conn:
        pid = db_mod.profile_by_email(conn, "refund@example.com")["id"]
        db_mod.create_pending_purchase(conn, pid, "cs_refund")
        db_mod.mark_purchase_paid(conn, "cs_refund", amount_cents=2900,
                                  stripe_payment_intent_id="pi_refund")
    charge = {"id": "ch_refund", "object": "charge", "payment_intent": "pi_refund",
              "amount": 2900, "amount_refunded": 2900, "refunded": True, "metadata": {}}
    assert _post_event(client, _event("charge.refunded", charge)).status_code == 200
    with db_mod.connect(str(tmp_path / "app.sqlite3")) as conn:
        assert db_mod.purchase_for_session(conn, "cs_refund")["status"] == "refunded"
        assert conn.execute("SELECT subscription_active FROM profiles WHERE id=?", (pid,)).fetchone()[0] == 1
    # An older paid event arriving again cannot undo the refund flag.
    assert _post_event(client, _event("checkout.session.completed",
        _session_obj("cs_refund", profile_id=pid, payment_intent="pi_refund"))).status_code == 200
    with db_mod.connect(str(tmp_path / "app.sqlite3")) as conn:
        assert db_mod.purchase_for_session(conn, "cs_refund")["status"] == "refunded"


def test_confirmed_payment_activates_subscription(stripe_env, tmp_path, monkeypatch):
    client, _ = _mk_app(tmp_path, monkeypatch)
    _signup(client, email="buyer@example.com")
    with db_mod.connect(str(tmp_path / "app.sqlite3")) as conn:
        pid = db_mod.profile_by_email(conn, "buyer@example.com")["id"]
        assert not conn.execute("SELECT subscription_active FROM profiles WHERE id=?", (pid,)).fetchone()[0]
    response = _post_event(client, _event("checkout.session.completed", _session_obj(profile_id=pid)))
    assert response.status_code == 200
    with db_mod.connect(str(tmp_path / "app.sqlite3")) as conn:
        assert conn.execute("SELECT subscription_active FROM profiles WHERE id=?", (pid,)).fetchone()[0] == 1
        row = db_mod.purchase_for_session(conn, "cs_test_123")
        assert row["status"] == "paid" and row["paid_at"] is not None
        # An admin decision after fulfillment must survive event redelivery.
        db_mod.set_subscription_active(conn, pid, False)
    assert _post_event(client, _event("checkout.session.completed", _session_obj(profile_id=pid))).status_code == 200
    with db_mod.connect(str(tmp_path / "app.sqlite3")) as conn:
        assert conn.execute("SELECT subscription_active FROM profiles WHERE id=?", (pid,)).fetchone()[0] == 0
