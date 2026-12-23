#!/usr/bin/env python3
"""Stripe integration for ClickCert: hosted Checkout + webhook fulfillment.

Scope (see docs/contracts/payments.md):
- ONE-TIME purchase of a digital product. No subscriptions, no recurring
  billing, no Stripe Tax, no Connect, no Managed Payments.
- Stripe-HOSTED Checkout Sessions. The learner is redirected to Stripe's
  page; we never build a card form and never load Stripe.js.
- Fulfillment is WEBHOOK-DRIVEN. A customer can pay and close the browser
  before the return page loads, so access is granted by the webhook
  handler, never by the success page.

Secrets are read from the environment at call time and are never logged,
rendered or returned to a caller. No key, webhook secret, full card
number, or complete Checkout Session URL may appear in a log, a page or
an error message.
"""
import os
from typing import TYPE_CHECKING
from urllib.parse import urlparse

if TYPE_CHECKING:  # pragma: no cover - import for type checkers only
    from stripe.params.checkout._session_create_params import (
        SessionCreateParams,
    )

# Product keys. `lifetime` is the only tier that exists today; the $79
# multi-exam tier is a later addition (see the payments contract's open
# owner decisions).
PRODUCT_KEY = "lifetime"

# Webhook event types that can change a purchase's state.
FULFILL_EVENTS = (
    "checkout.session.completed",
    "checkout.session.async_payment_succeeded",
)
FAILURE_EVENTS = (
    "checkout.session.async_payment_failed",
)
REFUND_EVENTS = (
    "charge.refunded",
)


class StripeNotConfigured(RuntimeError):
    """Stripe is not configured in this environment (no key/price set).

    Raised instead of a crash so the app can show the buyer a plain
    "payments are not available" message rather than a 500.
    """


class StripeError(RuntimeError):
    """A Stripe API call failed. Messages omit provider exception payloads."""


def _env(name):
    value = os.environ.get(name, "")
    return value.strip() if value else ""


def is_configured():
    """True when this environment can take a payment.

    Requires the secret key AND the active price. A missing price means
    there is nothing to sell, so the checkout button must not be shown.
    """
    try:
        test_mode = is_test_mode()
    except StripeNotConfigured:
        return False
    return bool((not _env("LCSW_STAGE") or test_mode)
                and _env("STRIPE_PRICE_ID") and product_id()
                and environment() and webhook_secret())


def is_test_mode():
    """True when the configured key is a test key.

    Test mode and live mode must never be mixed. A live key in a test
    environment (or the reverse) is a stop condition, not something to
    paper over.
    """
    key = _env("STRIPE_SECRET_KEY")
    if key.startswith("sk_test_") or key.startswith("rk_test_"):
        return True
    if key.startswith("sk_live_") or key.startswith("rk_live_"):
        return False
    raise StripeNotConfigured("Stripe key mode is not recognized.")


def _client():
    """Build a Stripe client from the environment.

    The key is read at call time (never cached at import) so a key
    rotation takes effect on the next request without a redeploy.
    """
    key = _env("STRIPE_SECRET_KEY")
    if not key:
        raise StripeNotConfigured(
            "Stripe is not configured (STRIPE_SECRET_KEY is missing).")
    test_mode = is_test_mode()
    if _env("LCSW_STAGE") and not test_mode:
        raise StripeNotConfigured("Staging requires a Stripe test key.")
    try:
        import stripe
    except ImportError as exc:  # pragma: no cover - dependency is declared
        raise StripeNotConfigured(
            "The Stripe SDK is not installed in this environment.") from exc
    return stripe.StripeClient(key)


def webhook_secret():
    """The endpoint signing secret, or '' when webhooks are not set up."""
    return _env("STRIPE_WEBHOOK_SECRET")


def environment():
    """Explicit endpoint binding; distinct for each DB sharing an account."""
    return _env("STRIPE_ENVIRONMENT")


def product_id():
    return _env("STRIPE_PRODUCT_ID")


def price_id():
    return _env("STRIPE_PRICE_ID")


def public_base_url():
    """HTTPS origin used for Checkout success/cancel URLs.

    Built from LCSWBASE_URL — the same configured origin the mailer uses
    for reset links. It cannot be computed from the incoming request
    here: behind the edge proxies url_for(_external=True) resolves a
    plain-http URL, and Stripe rejects a non-https success_url for a real
    domain (staging 502, 2026-10-20). A staging deployment must set it
    explicitly; its default matches the mailer's shipped default.

    Raises StripeNotConfigured when staging has no valid https base —
    checkout must then refuse, not guess.
    """
    url = _env("LCSWBASE_URL").rstrip("/")
    if _env("LCSW_STAGE"):
        parsed = urlparse(url)
        if parsed.scheme != "https" or not parsed.netloc:
            raise StripeNotConfigured(
                "Staging requires LCSWBASE_URL as an https URL.")
        return url
    return url or "https://clickcert.atallah.link"


def publishable_key():
    """Safe to expose. Not needed with hosted Checkout — kept for the
    future, and for the admin surface's reference to the account."""
    return _env("STRIPE_PUBLISHABLE_KEY")


# --- checkout ----------------------------------------------------------------


def active_price():
    """Return a validated USD one-time price, never a guessed amount."""
    try:
        price = _client().v1.prices.retrieve(price_id())
    except Exception as exc:
        raise StripeError("Could not read the checkout price.") from exc
    if (not price.active or price.type != "one_time" or
            price.currency != "usd" or
            price.livemode is not (not is_test_mode()) or
            not isinstance(price.unit_amount, int) or price.unit_amount < 0 or
            (product_id() and _id_of(price.product) != product_id())):
        raise StripeError("The checkout price is unavailable.")
    return price.unit_amount


def create_checkout_session(profile, success_url, cancel_url,
                            product_key=PRODUCT_KEY, previous_session_id=None):
    """Create a hosted Checkout Session for a signed-in account.

    `profile` is the row dict for the signed-in learner. Returns a dict
    with `id` and `url`.

    - `client_reference_id` carries our profile id: the documented way to
      attach your own identifier to a Checkout Session, visible in the
      Dashboard, and it survives the redirect.
    - `metadata` carries the same id plus the product key as a backup
      read path, and it survives to the webhook event.
    - `customer_email` means the buyer does not retype their address and
      the receipt is addressed correctly.
    - `customer_creation='always'` gives every purchase a Stripe
      Customer, which the receipt and the admin surface need. There is no
      recurring billing, so the Customer exists for receipts and support.
    - `payment_method_types` is deliberately NOT set: dynamic payment
      methods let Stripe choose the best methods per customer and
      maximise conversion. Passing an allowlist is a documented trap.
    - `automatic_tax` is deliberately NOT enabled: this is a
      one-time digital purchase at a stated price, and Stripe Tax needs
      an active registration.

    The caller is responsible for the CSRF check and for the auth
    (login_required) on the route that calls this.
    """
    if not is_configured():
        raise StripeNotConfigured("Payments are not available.")
    active_price()
    pid = str(profile["id"])
    # `customer_email` is only sent when we actually have one; a legacy
    # passwordless profile may not have an address, and sending None
    # would make Stripe ask for it on the hosted page.
    email = (profile.get("email") or "").strip()
    params: "SessionCreateParams" = {
        "mode": "payment",
        # Account defaults must not opt this integration into Managed Payments.
        "managed_payments": {"enabled": False},
        "line_items": [{
            "price": price_id(),
            "quantity": 1,
        }],
        "success_url": success_url,
        "cancel_url": cancel_url,
        "client_reference_id": pid,
        "customer_creation": "always",
        "metadata": {
            "profile_id": pid,
            "product_key": product_key,
            "environment": environment(),
        },
    }
    if email:
        params["customer_email"] = email
    client = _client()
    import hashlib
    import json
    # Stable across simultaneous workers and ambiguous transport retries. Only a
    # known terminal previous Session advances the attempt; no time bucket race.
    # The success/cancel URLs are part of the request the key covers: they used
    # to be excluded, so the http->https URL fix left every pre-fix profile
    # colliding with its own retained key (Stripe IdempotencyError on every
    # retry for the ~24h retention). Including them keeps identical params on
    # the same key (double-charge protection) and issues a fresh key when the
    # checkout contract itself changes. A Stripe price/config change does NOT
    # change the key (the ambiguous-retry pin is protected); the URLs sit in
    # the identity, not the price.
    # The explicit opt-out changes the request contract, so do not reuse keys
    # retained for requests that inherited the account's Managed Payments default.
    identity = [environment(), pid, product_key, previous_session_id,
                success_url, cancel_url, params["managed_payments"]]
    key = "clickcert-checkout-" + hashlib.sha256(
        json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
    try:
        session = client.v1.checkout.sessions.create(
            params=params, options={"idempotency_key": key})
    except Exception as exc:
        raise StripeError("Could not start checkout.") from exc
    return {"id": session.id, "url": session.url}


def retrieve_session(session_id):
    """Fetch a Checkout Session. Returns a dict or None.

    Used by the success page to DISPLAY state. It never grants access —
    the webhook does that.
    """
    if not session_id:
        return None
    client = _client()
    try:
        session = client.v1.checkout.sessions.retrieve(session_id)
    except Exception as exc:
        raise StripeError("Could not read the checkout session.") from exc
    return {
        "url": getattr(session, "url", None),
        "id": session.id,
        "payment_status": session.payment_status,
        "status": session.status,
        "customer": getattr(session, "customer", None),
        "amount_total": getattr(session, "amount_total", None),
        "currency": getattr(session, "currency", None),
    }


# --- webhook -----------------------------------------------------------------


def construct_event(payload, signature_header):
    """Verify a webhook's signature and return the Event.

    Raises StripeError when the signature does not verify or the
    endpoint secret is not configured. The payload MUST be the raw
    request body: Stripe signs the exact bytes, so any re-serialization
    of the body breaks verification.

    A missing or unconfigured webhook secret is an error, never a
    pass-through — an unverified event is not evidence of a payment.
    """
    secret = webhook_secret()
    if not secret:
        raise StripeError(
            "Stripe webhook secret is not configured; refusing to process "
            "an unverified event.")
    if not signature_header:
        raise StripeError("Missing Stripe-Signature header.")
    client = _client()
    try:
        # construct_event lives on the client itself (it is not part of
        # the versioned v1 resource services). It verifies the signature
        # over the exact raw bytes and raises on any mismatch.
        return client.construct_event(payload, signature_header, secret)
    except Exception as exc:
        raise StripeError("Webhook signature verification failed.") from exc


def _metadata(obj):
    """Read a Stripe object's metadata as a plain dict.

    Stripe returns metadata as a StripeObject, which is NOT a dict: it
    has no .get(), .items() or .keys(). The only portable way to read it
    is .to_dict(). A plain dict is accepted too, because that is what a
    locally built test event carries.
    """
    meta = getattr(obj, "metadata", None)
    if not meta:
        return {}
    if isinstance(meta, dict):
        return meta
    to_dict = getattr(meta, "to_dict", None)
    if callable(to_dict):
        try:
            converted = to_dict()
            return converted if isinstance(converted, dict) else {}
        except Exception:
            return {}
    return {}


def _profile_id_from_session(session):
    """Find our profile id on a Checkout Session.

    `client_reference_id` is primary; `metadata.profile_id` is the
    backup. Returns None when neither is usable, which is a stop
    condition rather than something to guess.
    """
    ref = getattr(session, "client_reference_id", None)
    if ref and str(ref).isdigit():
        return int(ref)
    value = _metadata(session).get("profile_id")
    if value and str(value).isdigit():
        return int(value)
    return None


def _amount_from_session(session):
    """What was actually charged, in cents, and the currency.

    Read from the session rather than from our config, so a price change
    or a discount is recorded truthfully.
    """
    total = getattr(session, "amount_total", None)
    currency = getattr(session, "currency", None) or "usd"
    return (int(total) if total is not None else 0, str(currency))


def fulfill_event(event, conn):
    """Apply a verified Stripe event to the local purchase records.

    Returns a short status string for logging: 'paid', 'failed',
    'refunded', 'ignored' or 'unmapped'.

    The handler is idempotent: the UNIQUE constraint on
    `stripe_session_id` and the guarded UPDATEs mean a redelivered
    event changes nothing the second time.
    """
    import db as db_mod

    etype = getattr(event, "type", "")
    data = getattr(event, "data", None)
    obj = getattr(data, "object", None) if data is not None else None
    if obj is None:
        return "ignored"

    if etype in FULFILL_EVENTS + FAILURE_EVENTS:
        # Endpoint secrets authenticate Stripe, not this app environment. One
        # Stripe account can deliver the same event to several endpoints/DBs.
        if not environment() or _metadata(obj).get("environment") != environment():
            return "unmapped"

    if etype in FULFILL_EVENTS:
        session = obj
        session_id = getattr(session, "id", None)
        if not session_id:
            return "ignored"
        # A completed session can still be UNPAID when the payment method
        # settles late (delayed-notification methods). Fulfilling on it
        # alone grants access for payments that later fail, and never
        # fulfills the ones that succeed. Only a settled payment grants
        # access here; `async_payment_succeeded` handles the late case.
        if (getattr(session, "payment_status", None) not in
                ("paid", "no_payment_required") or
                getattr(session, "mode", None) != "payment" or
                getattr(session, "livemode", None) is not (not is_test_mode())):
            return "ignored"
        pid = _profile_id_from_session(session)
        if pid is None:
            return "unmapped"
        # The profile must actually exist. A Checkout Session can outlive
        # the account it was created for (an account deleted before the
        # payment settled), and a foreign-key failure there must not
        # become a 500 that stops Stripe retrying every other event.
        if not conn.execute("SELECT 1 FROM profiles WHERE id=?",
                            (pid,)).fetchone():
            return "unmapped"
        amount, currency = _amount_from_session(session)
        # The row normally exists already (created as 'pending' when the
        # Checkout Session was made). If it does not — for example the
        # purchase was created by another path, or the pending insert
        # failed — create it now so the paid order is still recorded.
        purchase = db_mod.purchase_for_session(conn, session_id)
        if purchase and purchase["profile_id"] != pid:
            return "unmapped"
        expected_price = (purchase or {}).get("stripe_price_id") or price_id()
        actual_price = _verified_session_price(session_id, expected_price)
        if actual_price is None:
            return "unmapped"
        if purchase is None:
            meta = _metadata(session)
            if meta.get("product_key") != PRODUCT_KEY:
                return "unmapped"
            db_mod.create_pending_purchase(
                conn, pid, session_id,
                product_key=meta.get("product_key") or PRODUCT_KEY,
                amount_cents=amount, currency=currency,
                stripe_price_id=actual_price)
        db_mod.mark_purchase_paid(
            conn, session_id,
            amount_cents=amount,
            currency=currency,
            stripe_customer_id=_id_of(getattr(session, "customer", None)),
            stripe_payment_intent_id=_id_of(
                getattr(session, "payment_intent", None)),
            stripe_price_id=actual_price)
        return "paid"

    if etype in FAILURE_EVENTS:
        session = obj
        session_id = getattr(session, "id", None)
        if not session_id:
            return "ignored"
        db_mod.mark_purchase_failed(conn, session_id)
        return "failed"

    if etype in REFUND_EVENTS:
        # Checkout does not copy Session metadata onto the Charge. Match
        # the PaymentIntent recorded during fulfillment, not a Session id.
        intent_id = _id_of(getattr(obj, "payment_intent", None))
        if not intent_id:
            return "ignored"
        rows = conn.execute(
            "SELECT stripe_session_id FROM purchases"
            " WHERE stripe_payment_intent_id=?", (intent_id,)).fetchall()
        if not rows:
            # Events can arrive out of order; retry after fulfillment has
            # stored the PaymentIntent rather than dropping a real refund.
            raise StripeError("Refund purchase is not available yet.")
        for row in rows:
            db_mod.mark_purchase_refunded(conn, row["stripe_session_id"])
        return "refunded"

    return "ignored"


def _id_of(value):
    """A Stripe object may be a full object or a bare id string."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    return getattr(value, "id", None)


def _verified_session_price(session_id, expected_price):
    """Verify purchased items via SDK 16's official Session line-items service.

    Pending attempts pin their original Price; config changes must not reject
    those purchases. Metadata is never evidence of what was actually bought.
    """
    try:
        items = _client().v1.checkout.sessions.line_items.list(
            session_id, params={"limit": 2})
    except Exception as exc:
        raise StripeError("Could not verify checkout items.") from exc
    data = getattr(items, "data", None) or []
    if getattr(items, "has_more", True) or len(data) != 1:
        return None
    item = data[0]
    price = getattr(item, "price", None)
    if (not expected_price or _id_of(price) != expected_price or
            not product_id() or _id_of(getattr(price, "product", None)) != product_id() or
            getattr(item, "quantity", None) != 1 or
            getattr(price, "type", None) != "one_time" or
            getattr(price, "currency", None) != "usd" or
            getattr(price, "livemode", None) is not (not is_test_mode())):
        return None
    return _id_of(price)

