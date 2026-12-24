"""
3rd-Party Integrations, Search & Auction Analytics Router.
- POST /api/v1/webhooks/escrow: HMAC-SHA256 verified escrow settlement webhook
- GET  /api/v1/analytics/auctions/{auction_id}: Auction velocity & bidder analytics
- GET  /api/v1/search/auctions: Elasticsearch-backed catalog search
"""

import hashlib
import hmac
import json
from typing import Any, Dict, Optional, Set
from fastapi import APIRouter, Header, HTTPException, Query, Request
from pydantic import BaseModel, Field, ValidationError

from app.config import settings
from app.services.elasticsearch_service import es_service
from app.services.mongo_audit import mongo_audit_service

router = APIRouter(prefix="/api/v1", tags=["Integrations, Search & Analytics"])

_processed_idempotency_keys: Set[str] = set()


class EscrowWebhookPayload(BaseModel):
    event_id: str = Field(..., min_length=3)
    event_type: str = Field(..., pattern="^(escrow\\.captured|escrow\\.released|escrow\\.refunded)$")
    auction_id: str
    bidder_id: str
    amount: float = Field(..., gt=0)
    provider: str = Field(default="razorpay_escrow")


def verify_hmac_signature(raw_body: bytes, signature_header: Optional[str], secret: str) -> bool:
    if not signature_header:
        return False
    expected = hmac.new(secret.encode("utf-8"), raw_body, hashlib.sha256).hexdigest()
    provided = signature_header.removeprefix("sha256=").strip()
    return hmac.compare_digest(expected, provided)


@router.post("/webhooks/escrow")
async def receive_escrow_webhook(
    request: Request,
    x_webhook_signature: Optional[str] = Header(default=None, alias="X-Webhook-Signature"),
    x_idempotency_key: Optional[str] = Header(default=None, alias="X-Idempotency-Key"),
) -> Dict[str, Any]:
    raw_body = await request.body()
    if not verify_hmac_signature(raw_body, x_webhook_signature, settings.WEBHOOK_SECRET):
        await mongo_audit_service.record_webhook_log({
            "status": "rejected_invalid_signature",
            "idempotency_key": x_idempotency_key,
        })
        raise HTTPException(status_code=401, detail="Invalid HMAC-SHA256 webhook signature")

    try:
        parsed = json.loads(raw_body.decode("utf-8"))
        if not isinstance(parsed, dict):
            raise ValueError("Webhook payload must be a JSON object")
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError) as exc:
        raise HTTPException(status_code=400, detail=f"Invalid webhook JSON payload: {exc}")

    try:
        payload = EscrowWebhookPayload(**parsed)
    except ValidationError as exc:
        raise HTTPException(status_code=422, detail=exc.errors())
    idem_key = x_idempotency_key or payload.event_id
    if idem_key in _processed_idempotency_keys:
        return {
            "status": "duplicate_ignored",
            "idempotency_key": idem_key,
            "event_id": payload.event_id,
        }

    _processed_idempotency_keys.add(idem_key)
    await mongo_audit_service.record_webhook_log({
        "status": "processed",
        "idempotency_key": idem_key,
        "event_id": payload.event_id,
        "event_type": payload.event_type,
        "auction_id": payload.auction_id,
        "bidder_id": payload.bidder_id,
        "amount": payload.amount,
        "provider": payload.provider,
    })

    return {
        "status": "accepted",
        "idempotency_key": idem_key,
        "event_type": payload.event_type,
        "auction_id": payload.auction_id,
        "audit_store": "mongodb",
    }


@router.get("/search/auctions")
async def search_auctions(
    q: Optional[str] = Query(default=None),
    category: Optional[str] = Query(default=None),
    status: Optional[str] = Query(default=None),
    min_price: Optional[float] = Query(default=None, ge=0),
    max_price: Optional[float] = Query(default=None, ge=0),
) -> Dict[str, Any]:
    return await es_service.search_auctions(
        q=q,
        category=category,
        status=status,
        min_price=min_price,
        max_price=max_price,
    )


@router.get("/analytics/auctions/{auction_id}")
async def get_auction_analytics(auction_id: str) -> Dict[str, Any]:
    events = await mongo_audit_service.get_bid_events(auction_id, limit=200)
    unique_bidders = {e.get("bidder_id") for e in events if e.get("bidder_id")}
    amounts = [float(e["amount"]) for e in events if isinstance(e.get("amount"), (int, float))]

    highest_bid = max(amounts) if amounts else 0.0
    opening_bid = min(amounts) if amounts else 0.0
    price_lift_pct = (
        round(((highest_bid - opening_bid) / opening_bid) * 100.0, 2)
        if opening_bid > 0
        else 0.0
    )

    return {
        "auction_id": auction_id,
        "total_bid_events": len(events),
        "unique_bidders": len(unique_bidders),
        "opening_bid": opening_bid,
        "highest_bid": highest_bid,
        "price_lift_pct": price_lift_pct,
        "analytics_source": "mongodb + elasticsearch",
    }
