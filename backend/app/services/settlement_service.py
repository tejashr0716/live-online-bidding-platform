import json
import time
import uuid
import logging
from datetime import datetime, timezone
from typing import Optional, Dict, Any
from app.services.database import db_service
from app.services.redis_client import redis_service

logger = logging.getLogger("settlement_service")


def _to_epoch_ms(dt: Optional[datetime], fallback_ms: int) -> int:
    if not dt:
        return fallback_ms
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


async def publish_auction_event(auction_id: str, payload: Dict[str, Any]) -> None:
    try:
        client = redis_service.get_client()
        await client.publish(f"channel:auction:{auction_id}", json.dumps(payload))
    except Exception as exc:
        logger.warning(f"Could not publish WS event for {auction_id}: {exc}")


async def _insert_notification(
    conn,
    user_id: uuid.UUID,
    auction_id: Optional[str],
    order_id: Optional[uuid.UUID],
    event_type: str,
    title: str,
    body: str,
) -> None:
    await conn.execute(
        """INSERT INTO notifications (user_id, auction_id, order_id, event_type, title, body)
           VALUES ($1, $2, $3, $4, $5, $6)""",
        user_id, auction_id, order_id, event_type, title, body,
    )


async def release_auction_hold_in_redis(user_id_str: str, auction_id: str) -> None:
    if not user_id_str:
        return
    try:
        client = redis_service.get_client()
        key = f"escrow:{user_id_str}"
        if not await client.exists(key):
            return
        hold_raw = await client.hget(key, f"locked_for_auc_{auction_id}")
        if hold_raw is None:
            return
        hold = float(hold_raw or 0.0)
        locked = float(await client.hget(key, "locked_collateral") or 0.0)
        new_locked = max(0.0, locked - hold)
        await client.hset(key, "locked_collateral", str(new_locked))
        await client.hdel(key, f"locked_for_auc_{auction_id}")
    except Exception as exc:
        logger.warning(f"Failed releasing Redis hold for {user_id_str}/{auction_id}: {exc}")


async def close_and_settle_auction(auction_id: str, force_close: bool = False) -> Dict[str, Any]:
    """
    Idempotently closes an auction, syncs the authoritative Redis highest bid into PostgreSQL,
    creates the platform-mediated escrow settlement order, and notifies both winner and seller.
    """
    row = await db_service.fetchrow("SELECT * FROM auctions WHERE id = $1", auction_id)
    if not row:
        raise ValueError("Auction not found")

    client = redis_service.get_client()
    meta_key = f"auction:{auction_id}:meta"
    meta = await client.hgetall(meta_key)

    final_price = float(meta.get("current_price") or row["current_price"])
    winner_id_str = (meta.get("highest_bidder_id") or "").strip() or (
        str(row["highest_bidder_id"]) if row.get("highest_bidder_id") else ""
    )
    winner_name = (meta.get("highest_bidder_name") or "").strip() or row.get("highest_bidder_name")
    bid_count = int(meta.get("bid_count") if meta.get("bid_count") is not None else row["bid_count"])
    sequence_id = int(meta.get("sequence_id") if meta.get("sequence_id") is not None else row["sequence_id"])
    now_dt = datetime.now(timezone.utc)

    # Mark ENDED in Redis immediately so no further bids sneak in
    if await client.exists(meta_key):
        await client.hset(meta_key, mapping={
            "status": "ENDED",
            "end_time_ms": str(int(now_dt.timestamp() * 1000)) if force_close else str(meta.get("end_time_ms", int(now_dt.timestamp() * 1000))),
        })

    order_row = None
    async with db_service.pool.acquire() as conn:
        async with conn.transaction():
            cur = await conn.fetchrow("SELECT * FROM auctions WHERE id = $1 FOR UPDATE", auction_id)
            if cur["status"] == "SETTLED":
                existing_order = await conn.fetchrow(
                    "SELECT * FROM settlement_orders WHERE auction_id = $1", auction_id
                )
                return {
                    "auction_id": auction_id,
                    "status": "SETTLED",
                    "winner_id": str(cur["highest_bidder_id"]) if cur["highest_bidder_id"] else None,
                    "winner_name": cur["highest_bidder_name"],
                    "winning_bid": float(cur["current_price"]),
                    "order_id": str(existing_order["id"]) if existing_order else None,
                    "order_status": existing_order["status"] if existing_order else None,
                }

            winner_uuid = None
            if winner_id_str:
                try:
                    winner_uuid = uuid.UUID(winner_id_str)
                except ValueError:
                    winner_uuid = None

            await conn.execute(
                """UPDATE auctions
                   SET status = 'ENDED',
                       current_price = $1,
                       highest_bidder_id = $2,
                       highest_bidder_name = $3,
                       bid_count = $4,
                       sequence_id = $5,
                       end_time = CASE WHEN $6 THEN NOW() ELSE end_time END
                   WHERE id = $7""",
                final_price, winner_uuid, winner_name, bid_count, sequence_id, force_close, auction_id,
            )

            # Create settlement order & notifications idempotently if there is a winner
            if winner_uuid and bid_count > 0:
                order_row = await conn.fetchrow(
                    "SELECT * FROM settlement_orders WHERE auction_id = $1", auction_id
                )
                if not order_row:
                    platform_fee_pct = float(cur.get("platform_fee_pct") or 3.0)
                    shipping_fee = float(cur.get("shipping_fee") or 199.0)
                    platform_fee = round(final_price * (platform_fee_pct / 100.0), 2)
                    total_buyer_payable = round(final_price + platform_fee + shipping_fee, 2)
                    net_seller_payout = round(max(0.0, final_price - platform_fee), 2)

                    order_row = await conn.fetchrow(
                        """INSERT INTO settlement_orders (
                               auction_id, seller_id, seller_name, winner_id, winner_name,
                               winning_bid, platform_fee, shipping_fee, total_buyer_payable,
                               net_seller_payout, status
                           ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,'AWAITING_BUYER_PAYMENT')
                           RETURNING *""",
                        auction_id, cur.get("seller_id"), cur.get("seller_name"),
                        winner_uuid, winner_name or "winner",
                        final_price, platform_fee, shipping_fee,
                        total_buyer_payable, net_seller_payout,
                    )

                    await conn.execute(
                        """INSERT INTO order_events (order_id, actor_role, actor_name, from_status, to_status, note)
                           VALUES ($1, 'SYSTEM', 'AuctionEngine', 'ACTIVE', 'AWAITING_BUYER_PAYMENT', $2)""",
                        order_row["id"],
                        f"Auction closed at ₹{final_price:,.2f}. Winner {winner_name} and seller contacted for platform-mediated escrow settlement.",
                    )

                    await _insert_notification(
                        conn, winner_uuid, auction_id, order_row["id"],
                        "AUCTION_WON",
                        f"You won: {cur['title']}",
                        f"Winning bid ₹{final_price:,.2f}. Total payable to platform escrow: ₹{total_buyer_payable:,.2f} (includes ₹{platform_fee:,.2f} platform fee + ₹{shipping_fee:,.2f} insured hub shipping). Pay only via Platform Escrow — never pay sellers directly.",
                    )
                    if cur.get("seller_id"):
                        await _insert_notification(
                            conn, cur["seller_id"], auction_id, order_row["id"],
                            "AUCTION_SOLD",
                            f"Auction sold: {cur['title']}",
                            f"Winner: {winner_name} at ₹{final_price:,.2f}. Wait for Platform Escrow confirmation before handing the item to our pickup courier. Net payout after inspection & delivery: ₹{net_seller_payout:,.2f}.",
                        )

                    await conn.execute(
                        "UPDATE auctions SET winner_notified_at = NOW() WHERE id = $1", auction_id
                    )

    await publish_auction_event(auction_id, {
        "event": "AUCTION_CLOSED",
        "auction_id": auction_id,
        "status": "ENDED",
        "winner_name": winner_name if bid_count > 0 else None,
        "winning_bid": final_price if bid_count > 0 else None,
        "order_id": str(order_row["id"]) if order_row else None,
    })

    return {
        "auction_id": auction_id,
        "status": "ENDED",
        "winner_id": winner_id_str if bid_count > 0 else None,
        "winner_name": winner_name if bid_count > 0 else None,
        "winning_bid": final_price if bid_count > 0 else None,
        "order_id": str(order_row["id"]) if order_row else None,
        "order_status": order_row["status"] if order_row else None,
    }


async def sync_auction_lifecycle(row: dict) -> dict:
    """
    Auto-activates SCHEDULED/UPCOMING auctions when start_time is reached,
    and auto-closes ACTIVE auctions once end_time passes.
    """
    now_dt = datetime.now(timezone.utc)
    status = row["status"]
    start_time = row.get("start_time")
    end_time = row.get("end_time")

    if start_time and start_time.tzinfo is None:
        start_time = start_time.replace(tzinfo=timezone.utc)
    if end_time and end_time.tzinfo is None:
        end_time = end_time.replace(tzinfo=timezone.utc)

    auction_id = row["id"]
    client = redis_service.get_client()
    meta_key = f"auction:{auction_id}:meta"

    if status in ("SCHEDULED", "UPCOMING") and start_time and now_dt >= start_time:
        if end_time and now_dt >= end_time:
            await close_and_settle_auction(auction_id, force_close=False)
            return dict(await db_service.fetchrow("SELECT * FROM auctions WHERE id = $1", auction_id))
        await db_service.execute("UPDATE auctions SET status = 'ACTIVE' WHERE id = $1", auction_id)
        if await client.exists(meta_key):
            await client.hset(meta_key, "status", "ACTIVE")
        await publish_auction_event(auction_id, {
            "event": "AUCTION_STARTED",
            "auction_id": auction_id,
            "status": "ACTIVE",
        })
        return dict(await db_service.fetchrow("SELECT * FROM auctions WHERE id = $1", auction_id))

    if status == "ACTIVE" and end_time and now_dt >= end_time:
        await close_and_settle_auction(auction_id, force_close=False)
        return dict(await db_service.fetchrow("SELECT * FROM auctions WHERE id = $1", auction_id))

    return dict(row)
