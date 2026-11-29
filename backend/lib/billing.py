"""Stripe billing plumbing for the Service Hub — env-gated, no price in code.

This is plumbing only. The hub has NO stamped price yet, so there is no
product/price creation here and no amount anywhere: the checkout session
references whatever price ID the owner later puts in ``STRIPE_PRICE_ID``.
Until ``STRIPE_SECRET_KEY`` (and a price) are set, every billing surface
answers honestly with a ``not_configured`` response — the same key-gated
convention the rest of the hub (and the Total Home Toolkit's billing)
uses — instead of failing or faking success.

Transport follows the house pattern: plain HTTPS calls to the Stripe API
with the secret key from the environment only (never in code, never sent
to a browser), and webhook signature verification done by hand with
HMAC-SHA256 over the *raw* request body against ``STRIPE_WEBHOOK_SECRET``.
No new dependency: ``httpx`` is already a hub requirement.
"""
import hashlib
import hmac
import json
import logging
import time

import httpx

from lib import config

logger = logging.getLogger("service-hub.billing")

STRIPE_API_BASE = "https://api.stripe.com/v1"
SIGNATURE_TOLERANCE_SECONDS = 300


class StripeError(Exception):
    """Stripe answered with an error; carries Stripe's own message."""

    def __init__(self, message: str, status: int | None = None):
        super().__init__(message)
        self.message = message
        self.status = status


def billing_status() -> dict:
    """Honest snapshot of what is wired: keys/price present or not."""
    return {
        "configured": config.stripe_configured(),
        "status": "configured" if config.stripe_configured() else "not_configured",
        "secret_key_configured": bool(config.stripe_secret_key()),
        "webhook_configured": config.stripe_webhook_configured(),
        "price_configured": bool(config.stripe_price_id()),
        "price_id": config.stripe_price_id(),
        "checkout_mode": config.stripe_checkout_mode(),
    }


async def create_checkout_session(*, success_url: str, cancel_url: str,
                                  customer_email: str | None = None,
                                  client_reference_id: str | None = None) -> dict:
    """Create a Stripe Checkout session for the env-configured price.

    Callers must check :func:`config.stripe_configured` first; this raises
    if called unconfigured rather than guessing a price.
    """
    key = config.stripe_secret_key()
    price_id = config.stripe_price_id()
    if not key or not price_id:
        raise StripeError("Stripe billing is not configured on the server")
    form = {
        "mode": config.stripe_checkout_mode(),
        "line_items[0][price]": price_id,
        "line_items[0][quantity]": "1",
        "success_url": success_url,
        "cancel_url": cancel_url,
    }
    if customer_email:
        form["customer_email"] = customer_email
    if client_reference_id:
        form["client_reference_id"] = client_reference_id
        form["metadata[client_reference_id]"] = client_reference_id
    try:
        async with httpx.AsyncClient(timeout=30.0) as client:
            resp = await client.post(
                f"{STRIPE_API_BASE}/checkout/sessions",
                data=form,
                headers={"Authorization": f"Bearer {key}"},
            )
    except httpx.HTTPError as exc:
        raise StripeError(f"Could not reach Stripe: {exc}") from exc
    try:
        data = resp.json()
    except ValueError:
        data = {}
    if resp.status_code >= 400:
        message = (data.get("error") or {}).get("message") or f"Stripe HTTP {resp.status_code}"
        raise StripeError(message, status=resp.status_code)
    return {"id": data.get("id"), "url": data.get("url")}


def verify_webhook_signature(payload: bytes, sig_header: str | None,
                             secret: str | None,
                             tolerance: int = SIGNATURE_TOLERANCE_SECONDS) -> bool:
    """Verify a Stripe webhook signature over the raw request body.

    Stripe signs ``"<timestamp>.<raw body>"`` with HMAC-SHA256 using the
    webhook secret; the header carries ``t=<ts>,v1=<hex>`` (possibly
    several ``v1=`` values during secret rotation). Rejects missing
    pieces and timestamps outside the tolerance window (replay guard).
    """
    if not secret or not sig_header or not payload:
        return False
    timestamp = None
    signatures = []
    for part in sig_header.split(","):
        if "=" not in part:
            continue
        name, value = part.split("=", 1)
        if name.strip() == "t":
            timestamp = value.strip()
        elif name.strip() == "v1":
            signatures.append(value.strip())
    if not timestamp or not signatures:
        return False
    try:
        ts = int(timestamp)
    except ValueError:
        return False
    if abs(time.time() - ts) > tolerance:
        return False
    signed = f"{timestamp}.".encode() + payload
    expected = hmac.new(secret.encode(), signed, hashlib.sha256).hexdigest()
    return any(hmac.compare_digest(expected, sig) for sig in signatures)


def parse_event(payload: bytes) -> dict:
    """Parse a verified webhook body into an event dict."""
    return json.loads(payload)
