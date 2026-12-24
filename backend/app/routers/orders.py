import uuid
from typing import Dict, Any, List, Optional
from pydantic import BaseModel, Field
from fastapi import APIRouter, HTTPException, Depends
from app.config import settings
from app.services.database import db_service
from app.services.redis_client import redis_service
from app.services.auth_security import get_current_authenticated_user
from app.services.settlement_service import _insert_notification, release_auction_hold_in_redis

router = APIRouter(prefix="/api", tags=["Platform Escrow Orders & Notifications"])


class InspectionRequest(BaseModel):
    passed: bool
    imei_last4: Optional[str] = Field(default=None, max_length=8)
    notes: str = Field(default="Device verified against listing specs and IMEI.")


class SellerDispatchRequest(BaseModel):
    carrier: str = Field(default="Platform Insured Express Pickup")
    note: str = Field(default="Device sealed in tamper-evident pouch and handed to pickup agent.")


def _serialize_order(row: dict, events: List[dict], auction_title: str = "") -> Dict[str, Any]:
    return {
        "id": str(row["id"]),
        "auction_id": row["auction_id"],
        "auction_title": auction_title or row.get("auction_title") or row["auction_id"],
        "seller_id": str(row["seller_id"]) if row.get("seller_id") else None,
        "seller_name": row.get("seller_name"),
        "winner_id": str(row["winner_id"]),
        "winner_name": row["winner_name"],
        "winning_bid": float(row["winning_bid"]),
        "platform_fee": float(row["platform_fee"]),
        "shipping_fee": float(row["shipping_fee"]),
        "total_buyer_payable": float(row["total_buyer_payable"]),
        "net_seller_payout": float(row["net_seller_payout"]),
        "status": row["status"],
        "pickup_tracking_ref": row.get("pickup_tracking_ref"),
        "outbound_tracking_ref": row.get("outbound_tracking_ref"),
        "imei_verified_last4": row.get("imei_verified_last4"),
        "inspection_notes": row.get("inspection_notes"),
        "payment_ref": row.get("payment_ref"),
        "payout_ref": row.get("payout_ref"),
        "refund_ref": row.get("refund_ref"),
        "created_at": row["created_at"].isoformat() if row.get("created_at") else None,
        "updated_at": row["updated_at"].isoformat() if row.get("updated_at") else None,
        "events": [
            {
                "id": e["id"],
                "actor_role": e["actor_role"],
                "actor_name": e["actor_name"],
                "from_status": e["from_status"],
                "to_status": e["to_status"],
                "note": e["note"],
                "created_at": e["created_at"].isoformat() if e.get("created_at") else None,
            }
            for e in events
        ],
    }


def _parse_order_uuid(order_id: str) -> uuid.UUID:
    try:
        return uuid.UUID(order_id)
    except (ValueError, TypeError):
        raise HTTPException(status_code=400, detail="Invalid order ID format")


def _can_act_as_hub(user: Dict[str, Any]) -> bool:
    return bool(settings.DEMO_MODE or user.get("is_admin") or user.get("tier") == "DIAMOND")


async def _load_order_with_events(order_id: str) -> Dict[str, Any]:
    try:
        oid = uuid.UUID(order_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid order ID format")
    row = await db_service.fetchrow(
        """SELECT o.*, a.title AS auction_title
           FROM settlement_orders o
           JOIN auctions a ON a.id = o.auction_id
           WHERE o.id = $1""",
        oid,
    )
    if not row:
        raise HTTPException(status_code=404, detail="Settlement order not found")
    events = await db_service.fetch(
        "SELECT * FROM order_events WHERE order_id = $1 ORDER BY created_at ASC, id ASC",
        oid,
    )
    return _serialize_order(dict(row), [dict(e) for e in events])


@router.get("/notifications")
async def list_notifications(current_user: Dict[str, Any] = Depends(get_current_authenticated_user)):
    uid = uuid.UUID(current_user["user_id"])
    rows = await db_service.fetch(
        """SELECT id, auction_id, order_id, event_type, title, body, is_read, created_at
           FROM notifications
           WHERE user_id = $1
           ORDER BY created_at DESC
           LIMIT 50""",
        uid,
    )
    return [
        {
            "id": str(r["id"]),
            "auction_id": r["auction_id"],
            "order_id": str(r["order_id"]) if r["order_id"] else None,
            "event_type": r["event_type"],
            "title": r["title"],
            "body": r["body"],
            "is_read": bool(r["is_read"]),
            "created_at": r["created_at"].isoformat() if r["created_at"] else None,
        }
        for r in rows
    ]


@router.post("/notifications/{notification_id}/read")
async def mark_notification_read(
    notification_id: str,
    current_user: Dict[str, Any] = Depends(get_current_authenticated_user),
):
    uid = uuid.UUID(current_user["user_id"])
    try:
        nid = uuid.UUID(notification_id)
    except ValueError:
        raise HTTPException(status_code=400, detail="Invalid notification ID")
    res = await db_service.execute(
        "UPDATE notifications SET is_read = TRUE WHERE id = $1 AND user_id = $2",
        nid, uid,
    )
    return {"ok": True, "updated": res}


@router.get("/orders/my-orders")
async def list_my_orders(current_user: Dict[str, Any] = Depends(get_current_authenticated_user)):
    uid = uuid.UUID(current_user["user_id"])
    rows = await db_service.fetch(
        """SELECT o.*, a.title AS auction_title
           FROM settlement_orders o
           JOIN auctions a ON a.id = o.auction_id
           WHERE o.winner_id = $1 OR o.seller_id = $1
           ORDER BY o.updated_at DESC""",
        uid,
    )
    out = []
    for r in rows:
        events = await db_service.fetch(
            "SELECT * FROM order_events WHERE order_id = $1 ORDER BY created_at ASC, id ASC",
            r["id"],
        )
        out.append(_serialize_order(dict(r), [dict(e) for e in events]))
    return out


@router.get("/orders/{order_id}")
async def get_order_detail(
    order_id: str,
    current_user: Dict[str, Any] = Depends(get_current_authenticated_user),
):
    order = await _load_order_with_events(order_id)
    uid = current_user["user_id"]
    if uid not in (order["winner_id"], order["seller_id"]) and not _can_act_as_hub(current_user):
        raise HTTPException(status_code=403, detail="Not authorized to view this settlement order")
    return order


@router.post("/orders/{order_id}/pay")
async def pay_platform_escrow(
    order_id: str,
    current_user: Dict[str, Any] = Depends(get_current_authenticated_user),
):
    """Step 1: Winning buyer pays the platform escrow vault (never pays seller directly)."""
    uid = uuid.UUID(current_user["user_id"])
    oid = _parse_order_uuid(order_id)
    payment_ref = f"ESC-{uuid.uuid4().hex[:10].upper()}"

    async with db_service.pool.acquire() as conn:
        async with conn.transaction():
            order = await conn.fetchrow("SELECT * FROM settlement_orders WHERE id = $1 FOR UPDATE", oid)
            if not order:
                raise HTTPException(status_code=404, detail="Order not found")
            if str(order["winner_id"]) != str(uid):
                raise HTTPException(status_code=403, detail="Only the winning buyer can pay escrow for this order")
            if order["status"] != "AWAITING_BUYER_PAYMENT":
                raise HTTPException(status_code=409, detail=f"Cannot pay escrow when order is {order['status']}")

            payable = float(order["total_buyer_payable"])
            escrow = await conn.fetchrow("SELECT * FROM escrow_accounts WHERE user_id = $1 FOR UPDATE", uid)
            if not escrow:
                raise HTTPException(status_code=404, detail="Buyer escrow wallet not found")
            if float(escrow["total_balance"]) < payable:
                raise HTTPException(
                    status_code=402,
                    detail=f"Insufficient escrow wallet balance (₹{float(escrow['total_balance']):,.2f} < ₹{payable:,.2f}). Top up escrow wallet first.",
                )

            new_bal = await conn.fetchval(
                """UPDATE escrow_accounts
                   SET total_balance = total_balance - $1,
                       locked_collateral = GREATEST(0, locked_collateral - COALESCE(
                           (SELECT min_escrow_required FROM auctions WHERE id = $3), 0
                       )),
                       updated_at = NOW()
                   WHERE user_id = $2
                   RETURNING total_balance""",
                payable, uid, order["auction_id"],
            )
            await conn.execute(
                """INSERT INTO escrow_transactions (escrow_id, auction_id, transaction_type, amount, idempotency_key)
                   VALUES ($1, $2, 'WIN_SETTLEMENT', $3, $4)""",
                escrow["id"], order["auction_id"], payable, f"PAY-{oid}",
            )
            await conn.execute(
                """UPDATE settlement_orders
                   SET status = 'ESCROW_PAID_AWAITING_PICKUP', payment_ref = $1, updated_at = NOW()
                   WHERE id = $2""",
                payment_ref, oid,
            )
            await conn.execute(
                """INSERT INTO order_events (order_id, actor_role, actor_name, from_status, to_status, note)
                   VALUES ($1, 'BUYER', $2, 'AWAITING_BUYER_PAYMENT', 'ESCROW_PAID_AWAITING_PICKUP', $3)""",
                oid, current_user["username"],
                f"Buyer paid ₹{payable:,.2f} into Platform Escrow (Ref: {payment_ref}, demo test ledger). Funds held safely until hub inspection & delivery.",
            )
            if order.get("seller_id"):
                await _insert_notification(
                    conn, order["seller_id"], order["auction_id"], oid,
                    "ESCROW_RECEIVED",
                    "Escrow payment secured — ready for pickup",
                    f"Platform holds ₹{payable:,.2f} in escrow (Ref: {payment_ref}). Please hand the item to our insured pickup courier.",
                )

    await release_auction_hold_in_redis(str(uid), order["auction_id"])
    client = redis_service.get_client()
    await client.hset(f"escrow:{str(uid)}", mapping={"total_balance": str(float(new_bal))})
    return await _load_order_with_events(order_id)


@router.post("/orders/{order_id}/seller-dispatch")
async def seller_dispatch_to_hub(
    order_id: str,
    req: SellerDispatchRequest,
    current_user: Dict[str, Any] = Depends(get_current_authenticated_user),
):
    """Step 2: Seller hands the item to the platform's insured pickup courier."""
    uid = uuid.UUID(current_user["user_id"])
    oid = _parse_order_uuid(order_id)
    pickup_ref = f"PKP-{uuid.uuid4().hex[:8].upper()}"

    async with db_service.pool.acquire() as conn:
        async with conn.transaction():
            order = await conn.fetchrow("SELECT * FROM settlement_orders WHERE id = $1 FOR UPDATE", oid)
            if not order:
                raise HTTPException(status_code=404, detail="Order not found")
            if order.get("seller_id") and str(order["seller_id"]) != str(uid) and not _can_act_as_hub(current_user):
                raise HTTPException(status_code=403, detail="Only the seller can confirm pickup handover")
            if order["status"] != "ESCROW_PAID_AWAITING_PICKUP":
                raise HTTPException(status_code=409, detail=f"Cannot dispatch when order is {order['status']}")

            await conn.execute(
                """UPDATE settlement_orders
                   SET status = 'IN_TRANSIT_TO_HUB', pickup_tracking_ref = $1, updated_at = NOW()
                   WHERE id = $2""",
                pickup_ref, oid,
            )
            await conn.execute(
                """INSERT INTO order_events (order_id, actor_role, actor_name, from_status, to_status, note)
                   VALUES ($1, 'SELLER', $2, 'ESCROW_PAID_AWAITING_PICKUP', 'IN_TRANSIT_TO_HUB', $3)""",
                oid, current_user["username"],
                f"Collected by {req.carrier} (Pickup Ref: {pickup_ref}). {req.note}",
            )
            await _insert_notification(
                conn, order["winner_id"], order["auction_id"], oid,
                "PICKUP_SCHEDULED",
                "Seller handed over item to platform courier",
                f"Tracking {pickup_ref}. Heading to our Inspection Hub for authenticity & IMEI verification.",
            )

    return await _load_order_with_events(order_id)


@router.post("/orders/{order_id}/hub-receive")
async def hub_receive_item(
    order_id: str,
    current_user: Dict[str, Any] = Depends(get_current_authenticated_user),
):
    """Step 3: Platform Inspection Hub receives the package."""
    if not _can_act_as_hub(current_user):
        raise HTTPException(status_code=403, detail="Platform hub operator privileges required")
    oid = _parse_order_uuid(order_id)

    async with db_service.pool.acquire() as conn:
        async with conn.transaction():
            order = await conn.fetchrow("SELECT * FROM settlement_orders WHERE id = $1 FOR UPDATE", oid)
            if not order:
                raise HTTPException(status_code=404, detail="Order not found")
            if order["status"] != "IN_TRANSIT_TO_HUB":
                raise HTTPException(status_code=409, detail=f"Cannot receive at hub when order is {order['status']}")

            await conn.execute(
                "UPDATE settlement_orders SET status = 'HUB_RECEIVED', updated_at = NOW() WHERE id = $1", oid
            )
            await conn.execute(
                """INSERT INTO order_events (order_id, actor_role, actor_name, from_status, to_status, note)
                   VALUES ($1, 'PLATFORM_HUB', $2, 'IN_TRANSIT_TO_HUB', 'HUB_RECEIVED', $3)""",
                oid, current_user["username"],
                f"Package {order['pickup_tracking_ref']} scanned in at Platform Inspection Hub.",
            )

    return await _load_order_with_events(order_id)


@router.post("/orders/{order_id}/hub-inspect")
async def hub_inspect_item(
    order_id: str,
    req: InspectionRequest,
    current_user: Dict[str, Any] = Depends(get_current_authenticated_user),
):
    """Step 4: Platform hub inspects device. If failed, automatically refunds 100% of buyer escrow."""
    if not _can_act_as_hub(current_user):
        raise HTTPException(status_code=403, detail="Platform hub operator privileges required")
    oid = _parse_order_uuid(order_id)

    async with db_service.pool.acquire() as conn:
        async with conn.transaction():
            order = await conn.fetchrow("SELECT * FROM settlement_orders WHERE id = $1 FOR UPDATE", oid)
            if not order:
                raise HTTPException(status_code=404, detail="Order not found")
            if order["status"] != "HUB_RECEIVED":
                raise HTTPException(status_code=409, detail=f"Cannot inspect when order is {order['status']}")

            if req.passed:
                await conn.execute(
                    """UPDATE settlement_orders
                       SET status = 'INSPECTED_VERIFIED', imei_verified_last4 = $1,
                           inspection_notes = $2, updated_at = NOW()
                       WHERE id = $3""",
                    req.imei_last4, req.notes, oid,
                )
                await conn.execute(
                    """INSERT INTO order_events (order_id, actor_role, actor_name, from_status, to_status, note)
                       VALUES ($1, 'PLATFORM_HUB', $2, 'HUB_RECEIVED', 'INSPECTED_VERIFIED', $3)""",
                    oid, current_user["username"],
                    f"Inspection PASSED (IMEI ****{req.imei_last4 or 'XXXX'}). {req.notes}",
                )
                await _insert_notification(
                    conn, order["winner_id"], order["auction_id"], oid,
                    "INSPECTION_PASSED",
                    "Item passed Platform Inspection!",
                    f"Verified genuine (IMEI ****{req.imei_last4 or 'XXXX'}). Preparing insured dispatch to your address.",
                )
            else:
                refund_ref = f"RFD-{uuid.uuid4().hex[:10].upper()}"
                refund_amt = float(order["total_buyer_payable"])
                buyer_escrow = await conn.fetchrow(
                    "SELECT id, total_balance FROM escrow_accounts WHERE user_id = $1 FOR UPDATE",
                    order["winner_id"],
                )
                new_bal = await conn.fetchval(
                    """UPDATE escrow_accounts
                       SET total_balance = total_balance + $1, updated_at = NOW()
                       WHERE user_id = $2
                       RETURNING total_balance""",
                    refund_amt, order["winner_id"],
                )
                await conn.execute(
                    """INSERT INTO escrow_transactions (escrow_id, auction_id, transaction_type, amount, idempotency_key)
                       VALUES ($1, $2, 'REFUND', $3, $4)""",
                    buyer_escrow["id"], order["auction_id"], refund_amt, f"RFD-{oid}",
                )
                await conn.execute(
                    """UPDATE settlement_orders
                       SET status = 'INSPECTION_FAILED_REFUNDED', imei_verified_last4 = $1,
                           inspection_notes = $2, refund_ref = $3, updated_at = NOW()
                       WHERE id = $4""",
                    req.imei_last4, req.notes, refund_ref, oid,
                )
                await conn.execute(
                    """INSERT INTO order_events (order_id, actor_role, actor_name, from_status, to_status, note)
                       VALUES ($1, 'PLATFORM_HUB', $2, 'HUB_RECEIVED', 'INSPECTION_FAILED_REFUNDED', $3)""",
                    oid, current_user["username"],
                    f"Inspection FAILED — {req.notes}. Automatically refunded ₹{refund_amt:,.2f} to buyer (Ref: {refund_ref}). Zero scam loss!",
                )
                await _insert_notification(
                    conn, order["winner_id"], order["auction_id"], oid,
                    "REFUND_ISSUED",
                    "Buyer Protection: 100% Escrow Refunded",
                    f"Item failed inspection ({req.notes}). ₹{refund_amt:,.2f} refunded to your escrow wallet (Ref: {refund_ref}).",
                )
                if order.get("seller_id"):
                    await _insert_notification(
                        conn, order["seller_id"], order["auction_id"], oid,
                        "INSPECTION_FAILED",
                        "Inspection failed — item returning to seller",
                        f"Reason: {req.notes}. Escrow refunded to buyer.",
                    )
                client = redis_service.get_client()
                await client.hset(f"escrow:{str(order['winner_id'])}", mapping={"total_balance": str(float(new_bal))})

    return await _load_order_with_events(order_id)


@router.post("/orders/{order_id}/hub-dispatch")
async def hub_dispatch_to_buyer(
    order_id: str,
    current_user: Dict[str, Any] = Depends(get_current_authenticated_user),
):
    """Step 5: Platform ships the verified item to the winning buyer."""
    if not _can_act_as_hub(current_user):
        raise HTTPException(status_code=403, detail="Platform hub operator privileges required")
    oid = _parse_order_uuid(order_id)
    outbound_ref = f"SHP-{uuid.uuid4().hex[:8].upper()}"

    async with db_service.pool.acquire() as conn:
        async with conn.transaction():
            order = await conn.fetchrow("SELECT * FROM settlement_orders WHERE id = $1 FOR UPDATE", oid)
            if not order:
                raise HTTPException(status_code=404, detail="Order not found")
            if order["status"] != "INSPECTED_VERIFIED":
                raise HTTPException(status_code=409, detail=f"Cannot dispatch to buyer when order is {order['status']}")

            await conn.execute(
                """UPDATE settlement_orders
                   SET status = 'DISPATCHED_TO_BUYER', outbound_tracking_ref = $1, updated_at = NOW()
                   WHERE id = $2""",
                outbound_ref, oid,
            )
            await conn.execute(
                """INSERT INTO order_events (order_id, actor_role, actor_name, from_status, to_status, note)
                   VALUES ($1, 'PLATFORM_HUB', $2, 'INSPECTED_VERIFIED', 'DISPATCHED_TO_BUYER', $3)""",
                oid, current_user["username"],
                f"Tamper-sealed verified device shipped to buyer (Tracking: {outbound_ref}).",
            )
            await _insert_notification(
                conn, order["winner_id"], order["auction_id"], oid,
                "ITEM_DISPATCHED",
                "Verified item shipped to you!",
                f"Outbound insured tracking: {outbound_ref}. Confirm delivery once received to release payout to seller.",
            )

    return await _load_order_with_events(order_id)


@router.post("/orders/{order_id}/confirm-delivery")
async def confirm_delivery_and_release_payout(
    order_id: str,
    current_user: Dict[str, Any] = Depends(get_current_authenticated_user),
):
    """Step 6: Winning buyer confirms delivery -> platform releases net payout to seller."""
    uid = uuid.UUID(current_user["user_id"])
    oid = _parse_order_uuid(order_id)
    payout_ref = f"PAY-{uuid.uuid4().hex[:10].upper()}"

    async with db_service.pool.acquire() as conn:
        async with conn.transaction():
            order = await conn.fetchrow("SELECT * FROM settlement_orders WHERE id = $1 FOR UPDATE", oid)
            if not order:
                raise HTTPException(status_code=404, detail="Order not found")
            if str(order["winner_id"]) != str(uid):
                raise HTTPException(status_code=403, detail="Only the winning buyer can confirm delivery")
            if order["status"] != "DISPATCHED_TO_BUYER":
                raise HTTPException(status_code=409, detail=f"Cannot confirm delivery when order is {order['status']}")

            payout = float(order["net_seller_payout"])
            seller_new_bal = None
            if order.get("seller_id"):
                seller_escrow = await conn.fetchrow(
                    "SELECT id FROM escrow_accounts WHERE user_id = $1 FOR UPDATE",
                    order["seller_id"],
                )
                if seller_escrow:
                    seller_new_bal = await conn.fetchval(
                        """UPDATE escrow_accounts
                           SET total_balance = total_balance + $1, updated_at = NOW()
                           WHERE user_id = $2
                           RETURNING total_balance""",
                        payout, order["seller_id"],
                    )
                    await conn.execute(
                        """INSERT INTO escrow_transactions (escrow_id, auction_id, transaction_type, amount, idempotency_key)
                           VALUES ($1, $2, 'SELLER_PAYOUT', $3, $4)""",
                        seller_escrow["id"], order["auction_id"], payout, f"PAYOUT-{oid}",
                    )
                await _insert_notification(
                    conn, order["seller_id"], order["auction_id"], oid,
                    "PAYOUT_RELEASED",
                    f"Payout released: ₹{payout:,.2f}",
                    f"Buyer confirmed delivery for {order['auction_id']}. Net payout ₹{payout:,.2f} credited to your escrow balance (Ref: {payout_ref}, demo test ledger).",
                )

            await conn.execute(
                """UPDATE settlement_orders
                   SET status = 'DELIVERED_COMPLETED', payout_ref = $1, updated_at = NOW()
                   WHERE id = $2""",
                payout_ref, oid,
            )
            await conn.execute(
                "UPDATE auctions SET status = 'SETTLED' WHERE id = $1", order["auction_id"]
            )
            await conn.execute(
                """INSERT INTO order_events (order_id, actor_role, actor_name, from_status, to_status, note)
                   VALUES ($1, 'BUYER', $2, 'DISPATCHED_TO_BUYER', 'DELIVERED_COMPLETED', $3)""",
                oid, current_user["username"],
                f"Buyer confirmed safe delivery. Platform released ₹{payout:,.2f} net payout to seller (Ref: {payout_ref}). Transaction complete!",
            )

    if order.get("seller_id") and seller_new_bal is not None:
        client = redis_service.get_client()
        await client.hset(f"escrow:{str(order['seller_id'])}", mapping={"total_balance": str(float(seller_new_bal))})

    return await _load_order_with_events(order_id)
