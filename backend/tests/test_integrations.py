"""
Integration Tests for 3rd-Party Escrow Webhooks, MongoDB Audit Logs,
Elasticsearch Auction Search, and Auction Analytics.
"""

import hashlib
import hmac
import json
import pytest
from httpx import ASGITransport, AsyncClient

from app.config import settings
from app.main import app
from app.services.elasticsearch_service import es_service
from app.services.mongo_audit import mongo_audit_service


def _sign(body: bytes) -> str:
    digest = hmac.new(settings.WEBHOOK_SECRET.encode("utf-8"), body, hashlib.sha256).hexdigest()
    return f"sha256={digest}"


@pytest.mark.asyncio
async def test_escrow_webhook_hmac_validation_and_idempotency():
    payload = {
        "event_id": "evt_test_001",
        "event_type": "escrow.captured",
        "auction_id": "auc-rolex-daytona",
        "bidder_id": "bidder-101",
        "amount": 19000.0,
        "provider": "razorpay_escrow",
    }
    raw_body = json.dumps(payload).encode("utf-8")

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Invalid signature rejected
        bad = await client.post(
            "/api/v1/webhooks/escrow",
            content=raw_body,
            headers={"X-Webhook-Signature": "sha256=invalid", "Content-Type": "application/json"},
        )
        assert bad.status_code == 401

        # 2. Valid HMAC accepted and logged to MongoDB audit store
        ok = await client.post(
            "/api/v1/webhooks/escrow",
            content=raw_body,
            headers={
                "X-Webhook-Signature": _sign(raw_body),
                "X-Idempotency-Key": "idem-001",
                "Content-Type": "application/json",
            },
        )
        assert ok.status_code == 200
        assert ok.json()["status"] == "accepted"
        assert ok.json()["audit_store"] == "mongodb"

        # 3. Duplicate idempotency key ignored safely
        dup = await client.post(
            "/api/v1/webhooks/escrow",
            content=raw_body,
            headers={
                "X-Webhook-Signature": _sign(raw_body),
                "X-Idempotency-Key": "idem-001",
                "Content-Type": "application/json",
            },
        )
        assert dup.status_code == 200
        assert dup.json()["status"] == "duplicate_ignored"


@pytest.mark.asyncio
async def test_escrow_webhook_rejects_malformed_json_and_unknown_event_type():
    payload_bad_type = {
        "event_id": "evt_bad_type_001",
        "event_type": "settlement.authorized",
        "auction_id": "auc-rolex-daytona",
        "bidder_id": "bidder-101",
        "amount": 5000.0,
    }
    raw_bad_type = json.dumps(payload_bad_type).encode("utf-8")
    raw_broken = b"{invalid-json"

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        r_422 = await client.post(
            "/api/v1/webhooks/escrow",
            content=raw_bad_type,
            headers={"Content-Type": "application/json", "X-Webhook-Signature": _sign(raw_bad_type)},
        )
        assert r_422.status_code == 422

        r_400 = await client.post(
            "/api/v1/webhooks/escrow",
            content=raw_broken,
            headers={"Content-Type": "application/json", "X-Webhook-Signature": _sign(raw_broken)},
        )
        assert r_400.status_code == 400


@pytest.mark.asyncio
async def test_elasticsearch_auction_search_and_filtering():
    await es_service.index_auction({
        "auction_id": "auc-test-gpu",
        "title": "AWS P5 Compute Cluster Allocation",
        "category": "Enterprise Hardware",
        "status": "LIVE",
        "current_bid": 45000.0,
        "tags": ["aws", "gpu"],
    })

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/api/v1/search/auctions", params={"q": "Compute", "min_price": 30000})
        assert resp.status_code == 200
        data = resp.json()
        assert data["total"] >= 1
        titles = [item["title"] for item in data["results"]]
        assert "AWS P5 Compute Cluster Allocation" in titles


@pytest.mark.asyncio
async def test_auction_analytics_aggregation_from_mongo_events():
    await mongo_audit_service.record_bid_event({
        "auction_id": "auc-analytics-1",
        "bidder_id": "b1",
        "amount": 1000.0,
    })
    await mongo_audit_service.record_bid_event({
        "auction_id": "auc-analytics-1",
        "bidder_id": "b2",
        "amount": 1500.0,
    })

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        resp = await client.get("/api/v1/analytics/auctions/auc-analytics-1")
        assert resp.status_code == 200
        stats = resp.json()
        assert stats["total_bid_events"] >= 2
        assert stats["unique_bidders"] == 2
        assert stats["highest_bid"] == 1500.0
        assert stats["price_lift_pct"] == 50.0
