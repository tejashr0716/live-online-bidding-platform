import json
import re
import time
import uuid
from datetime import datetime, timedelta, timezone
from fastapi import APIRouter, HTTPException, Query, Depends
from typing import List, Dict, Any
from app.schemas.auction import AuctionCreate, AuctionResponse
from app.services.database import db_service
from app.services.redis_client import redis_service
from app.services.lua_engine import lua_engine
from app.services.websocket_manager import ws_manager
from app.services.auth_security import get_current_authenticated_user, require_admin_user
from app.services.settlement_service import (
    sync_auction_lifecycle,
    close_and_settle_auction,
    publish_auction_event,
)

router = APIRouter(prefix="/api/auctions", tags=["Auctions"])


def _parse_specs(raw: Any) -> Dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if isinstance(raw, str):
        try:
            parsed = json.loads(raw)
            return parsed if isinstance(parsed, dict) else {}
        except Exception:
            return {}
    return {}


async def _ensure_redis_meta(row: dict) -> None:
    auc_id = row["id"]
    client = redis_service.get_client()
    meta_key = f"auction:{auc_id}:meta"
    now_ms = int(time.time() * 1000)
    if not await client.exists(meta_key):
        end_ms = int(row["end_time"].timestamp() * 1000) if row.get("end_time") else now_ms + 1800000
        start_ms = int(row["start_time"].timestamp() * 1000) if row.get("start_time") else now_ms
        await client.hset(meta_key, mapping={
            "status": row["status"],
            "current_price": str(row["current_price"]),
            "reserve_price": str(row["reserve_price"]),
            "min_increment": str(row["min_increment"]),
            "highest_bidder_id": str(row["highest_bidder_id"]) if row.get("highest_bidder_id") else "",
            "highest_bidder_name": row.get("highest_bidder_name") or "",
            "bid_count": str(row["bid_count"]),
            "sequence_id": str(row["sequence_id"]),
            "start_time_ms": str(start_ms),
            "end_time_ms": str(end_ms),
            "soft_close_window_sec": str(row["soft_close_window_seconds"]),
            "extension_sec": str(row["extension_seconds"]),
        })


async def get_auction_live_overlay(row: dict) -> AuctionResponse:
    row = await sync_auction_lifecycle(dict(row))
    await _ensure_redis_meta(row)

    auction_id = row["id"]
    client = redis_service.get_client()
    meta = await client.hgetall(f"auction:{auction_id}:meta")

    current_price = float(meta.get("current_price", row["current_price"]))
    highest_bidder_id = meta.get("highest_bidder_id") or (str(row["highest_bidder_id"]) if row.get("highest_bidder_id") else None)
    highest_bidder_name = meta.get("highest_bidder_name") or row.get("highest_bidder_name")
    bid_count = int(meta.get("bid_count", row["bid_count"]))
    sequence_id = int(meta.get("sequence_id", row["sequence_id"]))
    status = meta.get("status", row["status"])
    reserve_price = float(row["reserve_price"])

    now_ms = int(time.time() * 1000)
    start_time_ms = int(meta.get("start_time_ms", int(row["start_time"].timestamp() * 1000) if row.get("start_time") else now_ms))
    end_time_ms = int(meta.get("end_time_ms", int(row["end_time"].timestamp() * 1000) if row.get("end_time") else now_ms + 1800000))
    starts_in_seconds = max(0.0, round((start_time_ms - now_ms) / 1000.0, 1))
    remaining_seconds = max(0.0, round((end_time_ms - now_ms) / 1000.0, 1))

    order_row = None
    if status in ("ENDED", "SETTLED"):
        order_row = await db_service.fetchrow(
            "SELECT id, status FROM settlement_orders WHERE auction_id = $1", auction_id
        )

    return AuctionResponse(
        id=row["id"],
        title=row["title"],
        description=row["description"],
        category=row["category"],
        starting_price=float(row["starting_price"]),
        reserve_price=reserve_price,
        current_price=current_price,
        min_increment=float(row["min_increment"]),
        min_escrow_required=float(row["min_escrow_required"]),
        highest_bidder_id=highest_bidder_id,
        highest_bidder_name=highest_bidder_name,
        seller_id=str(row["seller_id"]) if row.get("seller_id") else None,
        seller_name=row.get("seller_name"),
        item_condition=row.get("item_condition") or "Like New",
        item_specs=_parse_specs(row.get("item_specs")),
        platform_fee_pct=float(row.get("platform_fee_pct") or 3.0),
        shipping_fee=float(row.get("shipping_fee") or 199.0),
        bid_count=bid_count,
        sequence_id=sequence_id,
        status=status,
        soft_close_window_seconds=row["soft_close_window_seconds"],
        extension_seconds=row["extension_seconds"],
        image_url=row.get("image_url"),
        start_time=row.get("start_time"),
        end_time=row.get("end_time"),
        start_time_ms=start_time_ms,
        end_time_ms=end_time_ms,
        starts_in_seconds=starts_in_seconds,
        remaining_seconds=remaining_seconds,
        reserve_met=(current_price >= reserve_price),
        active_room_clients=len(ws_manager.active_rooms.get(auction_id, set())),
        order_id=str(order_row["id"]) if order_row else None,
        order_status=order_row["status"] if order_row else None,
        created_at=row.get("created_at"),
    )


@router.get("", response_model=List[AuctionResponse])
async def list_auctions():
    rows = await db_service.fetch("SELECT * FROM auctions ORDER BY created_at DESC")
    results = []
    for row in rows:
        results.append(await get_auction_live_overlay(dict(row)))
    return results


@router.post("", response_model=AuctionResponse, status_code=201)
async def create_auction(
    payload: AuctionCreate,
    current_user: Dict[str, Any] = Depends(get_current_authenticated_user),
):
    uid = uuid.UUID(current_user["user_id"])
    user_row = await db_service.fetchrow("SELECT id, username, role FROM users WHERE id = $1", uid)
    if not user_row:
        raise HTTPException(status_code=404, detail="Authenticated user not found")
    role = user_row["role"] or "BOTH"
    if role == "BUYER":
        raise HTTPException(
            status_code=403,
            detail="Buyer-only accounts cannot list items. Register as a Seller or Both.",
        )

    now_dt = datetime.now(timezone.utc)
    start_dt = payload.start_time
    if start_dt and start_dt.tzinfo is None:
        start_dt = start_dt.replace(tzinfo=timezone.utc)
    if not start_dt or start_dt <= now_dt + timedelta(seconds=5):
        start_dt = now_dt
        initial_status = "ACTIVE"
    else:
        initial_status = "SCHEDULED"

    end_dt = payload.end_time
    if end_dt and end_dt.tzinfo is None:
        end_dt = end_dt.replace(tzinfo=timezone.utc)
    if not end_dt or end_dt <= start_dt:
        end_dt = start_dt + timedelta(minutes=payload.duration_minutes)

    reserve_price = float(payload.reserve_price or payload.starting_price)
    if reserve_price < float(payload.starting_price):
        raise HTTPException(status_code=422, detail="Reserve price must be greater than or equal to starting price")

    if payload.id:
        auc_id = re.sub(r"[^a-zA-Z0-9_-]", "", payload.id)[:64]
    else:
        slug = re.sub(r"[^a-z0-9]+", "_", payload.title.lower()).strip("_")[:28] or "lot"
        auc_id = f"auc_{slug}_{uuid.uuid4().hex[:6]}"

    existing = await db_service.fetchrow("SELECT id FROM auctions WHERE id = $1", auc_id)
    if existing:
        raise HTTPException(status_code=409, detail="Auction ID already exists")

    row = await db_service.fetchrow(
        """INSERT INTO auctions (
               id, title, description, category, starting_price, reserve_price, current_price,
               min_increment, min_escrow_required, seller_id, seller_name, item_condition,
               item_specs, platform_fee_pct, shipping_fee, status, start_time, end_time,
               soft_close_window_seconds, extension_seconds, image_url
           ) VALUES ($1,$2,$3,$4,$5,$6,$5,$7,$8,$9,$10,$11,$12::jsonb,$13,$14,$15,$16,$17,$18,$19,$20)
           RETURNING *""",
        auc_id, payload.title.strip(), payload.description.strip(), payload.category.strip(),
        float(payload.starting_price), reserve_price, float(payload.min_increment),
        float(payload.min_escrow_required), uid, user_row["username"],
        payload.item_condition.strip() or "Like New", json.dumps(payload.item_specs or {}),
        float(payload.platform_fee_pct), float(payload.shipping_fee), initial_status,
        start_dt, end_dt, payload.soft_close_window_seconds, payload.extension_seconds,
        payload.image_url,
    )

    client = redis_service.get_client()
    await client.hset(f"auction:{auc_id}:meta", mapping={
        "status": initial_status,
        "current_price": str(float(payload.starting_price)),
        "reserve_price": str(reserve_price),
        "min_increment": str(float(payload.min_increment)),
        "highest_bidder_id": "",
        "highest_bidder_name": "",
        "bid_count": "0",
        "sequence_id": "0",
        "start_time_ms": str(int(start_dt.timestamp() * 1000)),
        "end_time_ms": str(int(end_dt.timestamp() * 1000)),
        "soft_close_window_sec": str(payload.soft_close_window_seconds),
        "extension_sec": str(payload.extension_seconds),
    })

    return await get_auction_live_overlay(dict(row))


@router.get("/{auction_id}", response_model=AuctionResponse)
async def get_auction(auction_id: str):
    row = await db_service.fetchrow("SELECT * FROM auctions WHERE id = $1", auction_id)
    if not row:
        raise HTTPException(status_code=404, detail="Auction not found")
    return await get_auction_live_overlay(dict(row))


@router.get("/{auction_id}/presence")
async def get_auction_presence(auction_id: str):
    row = await db_service.fetchrow("SELECT * FROM auctions WHERE id = $1", auction_id)
    if not row:
        raise HTTPException(status_code=404, detail="Auction not found")
    overlay = await get_auction_live_overlay(dict(row))
    return {
        "auction_id": auction_id,
        "status": overlay.status,
        "active_room_clients": len(ws_manager.active_rooms.get(auction_id, set())),
        "total_process_ws_clients": ws_manager.total_connections,
        "starts_in_seconds": overlay.starts_in_seconds,
        "remaining_seconds": overlay.remaining_seconds,
    }


@router.post("/{auction_id}/go-live")
async def start_scheduled_auction_now(
    auction_id: str,
    duration_minutes: int = Query(60, ge=1, le=10080),
    current_user: Dict[str, Any] = Depends(get_current_authenticated_user),
):
    row = await db_service.fetchrow("SELECT * FROM auctions WHERE id = $1", auction_id)
    if not row:
        raise HTTPException(status_code=404, detail="Auction not found")
    is_owner = row.get("seller_id") and str(row["seller_id"]) == current_user["user_id"]
    if not (is_owner or current_user.get("is_admin") or current_user.get("tier") == "DIAMOND"):
        raise HTTPException(status_code=403, detail="Only the listing seller or an admin can start this auction")
    if row["status"] not in ("SCHEDULED", "UPCOMING", "PAUSED"):
        raise HTTPException(status_code=409, detail=f"Auction is already {row['status']}")

    now_dt = datetime.now(timezone.utc)
    end_dt = now_dt + timedelta(minutes=duration_minutes)
    updated = await db_service.fetchrow(
        """UPDATE auctions
           SET status = 'ACTIVE', start_time = $1, end_time = $2
           WHERE id = $3 RETURNING *""",
        now_dt, end_dt, auction_id,
    )
    client = redis_service.get_client()
    await _ensure_redis_meta(dict(updated))
    await client.hset(f"auction:{auction_id}:meta", mapping={
        "status": "ACTIVE",
        "start_time_ms": str(int(now_dt.timestamp() * 1000)),
        "end_time_ms": str(int(end_dt.timestamp() * 1000)),
    })
    await publish_auction_event(auction_id, {
        "event": "AUCTION_STARTED",
        "auction_id": auction_id,
        "status": "ACTIVE",
        "end_time_ms": int(end_dt.timestamp() * 1000),
    })
    return await get_auction_live_overlay(dict(updated))


@router.post("/{auction_id}/close")
async def close_auction_endpoint(
    auction_id: str,
    current_user: Dict[str, Any] = Depends(get_current_authenticated_user),
):
    row = await db_service.fetchrow("SELECT * FROM auctions WHERE id = $1", auction_id)
    if not row:
        raise HTTPException(status_code=404, detail="Auction not found")
    is_owner = row.get("seller_id") and str(row["seller_id"]) == current_user["user_id"]
    if not (is_owner or current_user.get("is_admin") or current_user.get("tier") == "DIAMOND"):
        raise HTTPException(status_code=403, detail="Only the listing seller or an admin can close this auction")
    return await close_and_settle_auction(auction_id, force_close=True)


@router.post("/{auction_id}/reset")
async def reset_auction_endpoint(
    auction_id: str,
    admin_user: Dict[str, Any] = Depends(require_admin_user),
):
    row = await db_service.fetchrow("SELECT * FROM auctions WHERE id = $1", auction_id)
    if not row:
        raise HTTPException(status_code=404, detail="Auction not found")

    starting_price = float(row["starting_price"])
    res = await lua_engine.reset_auction(
        auction_id=auction_id,
        starting_price=starting_price,
        reserve_price=float(row["reserve_price"]),
        min_increment=float(row["min_increment"]),
        duration_seconds=1800,
        soft_close_window_sec=row["soft_close_window_seconds"],
        extension_sec=row["extension_seconds"],
    )

    await db_service.execute(
        """UPDATE auctions
           SET current_price = $1, highest_bidder_id = NULL, highest_bidder_name = NULL,
               bid_count = 0, sequence_id = 0, status = 'ACTIVE'
           WHERE id = $2""",
        starting_price, auction_id,
    )
    return res


@router.get("/{auction_id}/history")
async def get_auction_bid_history(auction_id: str, limit: int = Query(50, ge=1, le=200)):
    records = await db_service.fetch(
        """SELECT id, sequence_id, bidder_name, amount, latency_ms, status, created_at
           FROM bids
           WHERE auction_id = $1
           ORDER BY sequence_id DESC
           LIMIT $2""",
        auction_id, limit,
    )
    return [
        {
            "id": str(r["id"]),
            "sequence_id": r["sequence_id"],
            "bidder_name": r["bidder_name"],
            "amount": float(r["amount"]),
            "latency_ms": float(r["latency_ms"]),
            "status": r["status"],
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        }
        for r in records
    ]
