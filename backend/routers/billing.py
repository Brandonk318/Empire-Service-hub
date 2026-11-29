"""Billing endpoints (plumbing only — no price is stamped yet).

Routes:
- ``GET  /api/billing/status``   — honest configured / not_configured state.
- ``POST /api/billing/checkout`` — start a Stripe Checkout session for the
  price in ``STRIPE_PRICE_ID``; 503 ``stripe_not_configured`` until the
  owner's key + price are in the environment.
- ``POST /api/billing/webhook``  — Stripe webhook receiver with signature
  verification over the raw body; 503 ``webhook_not_configured`` until
  ``STRIPE_WEBHOOK_SECRET`` is set.

Verified events are recorded once in the ``stripe_events`` collection.
There is deliberately no fulfillment logic yet: no price exists, so no
event can mean "paid" for anything. Handlers get added when the owner
stamps what the hub charges.
"""
import logging
from datetime import datetime, timezone

from fastapi import APIRouter, Depends, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel

import db as db_module
from lib import billing, config

logger = logging.getLogger("service-hub.billing")

router = APIRouter(prefix="/api/billing", tags=["billing"])


class CheckoutIn(BaseModel):
    success_url: str | None = None
    cancel_url: str | None = None
    customer_email: str | None = None
    # Optional caller reference (e.g. a tenant id) echoed back on the
    # session and its webhook events; never used to pick a price.
    client_reference_id: str | None = None


@router.get("/status")
async def status():
    return billing.billing_status()


@router.post("/checkout")
async def checkout(body: CheckoutIn, request: Request):
    if not config.stripe_secret_key():
        return JSONResponse(
            status_code=503,
            content={
                "error": "stripe_not_configured",
                "detail": "STRIPE_SECRET_KEY is not set on the server",
            },
        )
    if not config.stripe_price_id():
        return JSONResponse(
            status_code=503,
            content={
                "error": "stripe_price_not_configured",
                "detail": "STRIPE_PRICE_ID is not set on the server — "
                          "no price has been stamped for the Service Hub yet",
            },
        )
    base = str(request.base_url).rstrip("/")
    try:
        session = await billing.create_checkout_session(
            success_url=body.success_url or f"{base}/console?checkout=success",
            cancel_url=body.cancel_url or f"{base}/console?checkout=cancelled",
            customer_email=body.customer_email,
            client_reference_id=body.client_reference_id,
        )
    except billing.StripeError as exc:
        logger.warning("checkout session creation failed: %s", exc.message)
        return JSONResponse(
            status_code=502,
            content={"error": "stripe_error", "detail": exc.message},
        )
    return session


@router.post("/webhook", include_in_schema=False)
async def webhook(request: Request, database=Depends(db_module.get_db)):
    if not config.stripe_webhook_configured():
        return JSONResponse(
            status_code=503, content={"error": "webhook_not_configured"}
        )
    payload = await request.body()  # raw body — signature covers it verbatim
    if not billing.verify_webhook_signature(
        payload,
        request.headers.get("stripe-signature"),
        config.stripe_webhook_secret(),
    ):
        return JSONResponse(
            status_code=400, content={"error": "invalid_signature"}
        )
    try:
        event = billing.parse_event(payload)
    except ValueError:
        return JSONResponse(status_code=400, content={"error": "invalid_payload"})
    event_id = event.get("id")
    if event_id:
        existing = await database[db_module.STRIPE_EVENTS].find_one({"_id": event_id})
        if existing:
            return {"received": True, "duplicate": True, "type": event.get("type")}
        await database[db_module.STRIPE_EVENTS].insert_one({
            "_id": event_id,
            "type": event.get("type"),
            "received_at": datetime.now(timezone.utc).isoformat(),
        })
    logger.info("stripe webhook received: %s (%s)", event.get("type"), event_id)
    return {"received": True, "type": event.get("type")}
