"""Billing plumbing: honest not_configured behavior + webhook verification.

No price is stamped for the hub, so these tests never reach a real Stripe
call: they pin the unconfigured responses, the price-missing response, and
the webhook signature gate (valid / invalid / duplicate) using a local
test secret.
"""
import hashlib
import hmac
import json
import time

import pytest

STRIPE_VARS = ("STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET",
               "STRIPE_PRICE_ID", "STRIPE_CHECKOUT_MODE")


@pytest.fixture(autouse=True)
def _clean_stripe_env(monkeypatch):
    for var in STRIPE_VARS:
        monkeypatch.delenv(var, raising=False)


def _sign(payload: bytes, secret: str, ts: int | None = None) -> str:
    ts = ts or int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + payload,
                   hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


def test_status_reports_not_configured(client):
    resp = client.get("/api/billing/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["configured"] is False
    assert body["status"] == "not_configured"
    assert body["secret_key_configured"] is False
    assert body["webhook_configured"] is False
    assert body["price_configured"] is False
    assert body["price_id"] is None


def test_checkout_without_secret_key_is_honest_503(client):
    resp = client.post("/api/billing/checkout", json={})
    assert resp.status_code == 503
    assert resp.json()["error"] == "stripe_not_configured"


def test_checkout_with_key_but_no_price_is_honest_503(client, monkeypatch):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_dummy")
    resp = client.post("/api/billing/checkout", json={})
    assert resp.status_code == 503
    assert resp.json()["error"] == "stripe_price_not_configured"


def test_webhook_without_secret_is_honest_503(client):
    resp = client.post("/api/billing/webhook", content=b"{}")
    assert resp.status_code == 503
    assert resp.json()["error"] == "webhook_not_configured"


def test_webhook_rejects_bad_signature(client, monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    payload = json.dumps({"id": "evt_1", "type": "checkout.session.completed"}).encode()
    resp = client.post("/api/billing/webhook", content=payload,
                       headers={"stripe-signature": "t=1,v1=deadbeef"})
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_signature"


def test_webhook_accepts_valid_signature_and_dedupes(client, fake_db, monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    payload = json.dumps({"id": "evt_42", "type": "checkout.session.completed"}).encode()
    headers = {"stripe-signature": _sign(payload, "whsec_test")}
    resp = client.post("/api/billing/webhook", content=payload, headers=headers)
    assert resp.status_code == 200
    assert resp.json() == {"received": True, "type": "checkout.session.completed"}
    assert len(fake_db["stripe_events"].docs) == 1
    again = client.post("/api/billing/webhook", content=payload, headers=headers)
    assert again.status_code == 200
    assert again.json()["duplicate"] is True
    assert len(fake_db["stripe_events"].docs) == 1


def test_webhook_rejects_stale_timestamp(client, monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", "whsec_test")
    payload = json.dumps({"id": "evt_old", "type": "ping"}).encode()
    stale = int(time.time()) - 3600
    resp = client.post("/api/billing/webhook", content=payload,
                       headers={"stripe-signature": _sign(payload, "whsec_test", ts=stale)})
    assert resp.status_code == 400
