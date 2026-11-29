"""Tester-added extension proof for billing plumbing (independent of builder tests).

Adds cases the builder's suite did not cover: completely UNSIGNED webhook,
tampered payload, wrong-secret signature, malformed header, empty body,
partial-config status honesty, and that an unconfigured checkout response
carries no fake session id/url. Dummy secrets only; no network, no real keys.
"""
import hashlib
import hmac
import json
import time

import pytest

STRIPE_VARS = ("STRIPE_SECRET_KEY", "STRIPE_WEBHOOK_SECRET",
               "STRIPE_PRICE_ID", "STRIPE_CHECKOUT_MODE")
SECRET = "whsec_tester_dummy_only"


@pytest.fixture(autouse=True)
def _clean_stripe_env(monkeypatch):
    for var in STRIPE_VARS:
        monkeypatch.delenv(var, raising=False)


def _sign(payload: bytes, secret: str, ts: int | None = None) -> str:
    ts = ts or int(time.time())
    sig = hmac.new(secret.encode(), f"{ts}.".encode() + payload,
                   hashlib.sha256).hexdigest()
    return f"t={ts},v1={sig}"


def _payload(event_id="evt_tester_1"):
    return json.dumps({"id": event_id, "type": "checkout.session.completed"}).encode()


# --- (a) not_configured honesty, extended ---------------------------------

def test_status_partial_config_still_not_configured_and_no_invented_price(client, monkeypatch):
    monkeypatch.setenv("STRIPE_SECRET_KEY", "sk_test_dummy_only")
    resp = client.get("/api/billing/status")
    assert resp.status_code == 200
    body = resp.json()
    assert body["configured"] is False
    assert body["status"] == "not_configured"
    assert body["secret_key_configured"] is True
    assert body["price_configured"] is False
    assert body["price_id"] is None  # no price invented to fill the slot


def test_checkout_unconfigured_response_has_no_fake_session(client):
    resp = client.post("/api/billing/checkout", json={})
    assert resp.status_code == 503
    body = resp.json()
    assert body["error"] == "stripe_not_configured"
    assert "url" not in body and "id" not in body  # no faked checkout session


# --- (b) webhook rejection, extended ---------------------------------------

def test_webhook_completely_unsigned_rejected(client, monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", SECRET)
    resp = client.post("/api/billing/webhook", content=_payload())
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_signature"


def test_webhook_tampered_payload_rejected(client, monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", SECRET)
    payload = _payload()
    header = _sign(payload, SECRET)
    tampered = payload.replace(b"evt_tester_1", b"evt_tampered")
    resp = client.post("/api/billing/webhook", content=tampered,
                       headers={"stripe-signature": header})
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_signature"


def test_webhook_wrong_secret_rejected(client, monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", SECRET)
    payload = _payload()
    resp = client.post("/api/billing/webhook", content=payload,
                       headers={"stripe-signature": _sign(payload, "whsec_other_dummy")})
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_signature"


def test_webhook_malformed_header_rejected(client, monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", SECRET)
    resp = client.post("/api/billing/webhook", content=_payload(),
                       headers={"stripe-signature": "not-a-signature"})
    assert resp.status_code == 400
    assert resp.json()["error"] == "invalid_signature"


def test_webhook_empty_body_rejected(client, monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", SECRET)
    resp = client.post("/api/billing/webhook", content=b"",
                       headers={"stripe-signature": _sign(b"x", SECRET)})
    assert resp.status_code == 400


# --- (c) valid signature, independently constructed -------------------------

def test_webhook_valid_signature_accepted_and_recorded_once(client, fake_db, monkeypatch):
    monkeypatch.setenv("STRIPE_WEBHOOK_SECRET", SECRET)
    payload = _payload("evt_tester_valid")
    resp = client.post("/api/billing/webhook", content=payload,
                       headers={"stripe-signature": _sign(payload, SECRET)})
    assert resp.status_code == 200
    assert resp.json() == {"received": True, "type": "checkout.session.completed"}
    assert len(fake_db["stripe_events"].docs) == 1
    assert fake_db["stripe_events"].docs[0]["_id"] == "evt_tester_valid"
