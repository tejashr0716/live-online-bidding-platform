import uuid
from datetime import datetime, timedelta, timezone
import pytest
from httpx import AsyncClient, ASGITransport
from app.main import app


@pytest.fixture
async def async_client():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as ac:
        yield ac


async def _register_user(ac: AsyncClient, role: str, prefix: str, initial_deposit: float = 150000.0):
    suffix = uuid.uuid4().hex[:6]
    username = f"{prefix}_{suffix}"
    res = await ac.post("/api/auth/register", json={
        "username": username,
        "email": f"{username}@example.com",
        "password": "StrongPassword!123",
        "full_name": f"{prefix.title()} User {suffix}",
        "role": role,
        "phone": f"+9198{int(suffix, 16) % 10**8:08d}",
        "address": "100 MG Road",
        "city": "Bengaluru",
        "id_last4": "4821",
        "initial_escrow_deposit": initial_deposit,
    })
    return res


@pytest.mark.asyncio
async def test_role_registration_validation_and_duplicate_guard(async_client):
    # Invalid short password
    bad_pw = await async_client.post("/api/auth/register", json={
        "username": f"bad_{uuid.uuid4().hex[:5]}",
        "email": "bad@example.com",
        "password": "short",
        "full_name": "Bad Pw",
        "role": "BUYER",
        "phone": "+919800000001",
    })
    assert bad_pw.status_code == 422

    # Invalid role
    bad_role = await async_client.post("/api/auth/register", json={
        "username": f"badrole_{uuid.uuid4().hex[:5]}",
        "email": "badrole@example.com",
        "password": "ValidPassword!123",
        "full_name": "Bad Role",
        "role": "HACKER",
        "phone": "+919800000002",
    })
    assert bad_role.status_code == 422

    # Valid registration masks ID
    r1 = await _register_user(async_client, "BUYER", "regchk")
    assert r1.status_code == 201
    data = r1.json()
    assert data["role"] == "BUYER"
    assert data["id_doc_masked"] == "XXXX-XXXX-4821"
    assert data["kyc_status"] == "VERIFIED"

    # Duplicate username -> 409
    dup = await async_client.post("/api/auth/register", json={
        "username": data["username"],
        "email": f"other_{uuid.uuid4().hex[:5]}@example.com",
        "password": "ValidPassword!123",
        "full_name": "Duplicate",
        "role": "BUYER",
        "phone": "+919800000003",
    })
    assert dup.status_code == 409


@pytest.mark.asyncio
async def test_scheduled_phone_auction_anti_shill_and_full_escrow_delivery(async_client):
    seller_res = await _register_user(async_client, "SELLER", "pseller", initial_deposit=0.0)
    both_res = await _register_user(async_client, "BOTH", "pboth", initial_deposit=150000.0)
    buyer1_res = await _register_user(async_client, "BUYER", "pbuyer1", initial_deposit=150000.0)
    buyer2_res = await _register_user(async_client, "BUYER", "pbuyer2", initial_deposit=150000.0)
    assert all(r.status_code == 201 for r in (seller_res, both_res, buyer1_res, buyer2_res))

    seller_h = {"Authorization": f"Bearer {seller_res.json()['access_token']}"}
    both_h = {"Authorization": f"Bearer {both_res.json()['access_token']}"}
    buyer1_h = {"Authorization": f"Bearer {buyer1_res.json()['access_token']}"}
    buyer2_h = {"Authorization": f"Bearer {buyer2_res.json()['access_token']}"}

    # Buyer-only cannot list an auction
    forbidden_list = await async_client.post("/api/auctions", headers=buyer1_h, json={
        "title": "Blocked Listing",
        "category": "Electronics",
        "starting_price": 10000,
    })
    assert forbidden_list.status_code == 403

    # Seller schedules a phone auction for 2 hours from now (e.g., 6:00 PM)
    future_start = (datetime.now(timezone.utc) + timedelta(hours=2)).isoformat()
    create = await async_client.post("/api/auctions", headers=seller_h, json={
        "title": "iPhone 16 Pro 256GB Test Lot",
        "description": "Sealed box retail unit",
        "category": "Electronics",
        "item_condition": "Sealed Box",
        "item_specs": {"brand": "Apple", "storage": "256GB", "imei_last4": "7842"},
        "starting_price": 50000,
        "reserve_price": 52000,
        "min_increment": 1000,
        "min_escrow_required": 5000,
        "start_time": future_start,
        "duration_minutes": 60,
    })
    assert create.status_code == 201
    auc_id = create.json()["id"]
    assert create.json()["status"] == "SCHEDULED"

    # Bidding before scheduled start time -> 409 Conflict
    early_bid = await async_client.post(f"/api/auctions/{auc_id}/bid", headers=buyer1_h, json={
        "auction_id": auc_id, "bid_amount": 51000
    })
    assert early_bid.status_code == 409

    # Seller triggers Go Live Now
    live = await async_client.post(f"/api/auctions/{auc_id}/go-live", headers=seller_h)
    assert live.status_code == 200
    assert live.json()["status"] == "ACTIVE"

    # Seller-only cannot bid -> 403
    seller_bid = await async_client.post(f"/api/auctions/{auc_id}/bid", headers=seller_h, json={
        "auction_id": auc_id, "bid_amount": 51000
    })
    assert seller_bid.status_code == 403

    # Anti-shill: BOTH user lists own item and tries to bid on it -> 403
    own_auc = await async_client.post("/api/auctions", headers=both_h, json={
        "title": "Own Phone Anti-Shill",
        "category": "Electronics",
        "starting_price": 20000,
        "min_increment": 500,
        "min_escrow_required": 2000,
    })
    own_id = own_auc.json()["id"]
    shill_bid = await async_client.post(f"/api/auctions/{own_id}/bid", headers=both_h, json={
        "auction_id": own_id, "bid_amount": 21000
    })
    assert shill_bid.status_code == 403

    # Real competitive bidding between Buyer 1 and Buyer 2
    b1 = await async_client.post(f"/api/auctions/{auc_id}/bid", headers=buyer1_h, json={
        "auction_id": auc_id, "bid_amount": 51000
    })
    assert b1.status_code == 200
    b2 = await async_client.post(f"/api/auctions/{auc_id}/bid", headers=buyer2_h, json={
        "auction_id": auc_id, "bid_amount": 55000
    })
    assert b2.status_code == 200

    # Seller closes auction -> Winner contacted & escrow order created
    closed = await async_client.post(f"/api/auctions/{auc_id}/close", headers=seller_h)
    assert closed.status_code == 200
    order_id = closed.json()["order_id"]
    assert closed.json()["winner_name"] == buyer2_res.json()["username"]
    assert closed.json()["winning_bid"] == 55000.0

    # Verify both Winner and Seller received automatic contact notifications
    w_notifs = (await async_client.get("/api/notifications", headers=buyer2_h)).json()
    s_notifs = (await async_client.get("/api/notifications", headers=seller_h)).json()
    assert any(n["event_type"] == "AUCTION_WON" and n["auction_id"] == auc_id for n in w_notifs)
    assert any(n["event_type"] == "AUCTION_SOLD" and n["auction_id"] == auc_id for n in s_notifs)

    # Non-winner trying to pay escrow -> 403
    wrong_pay = await async_client.post(f"/api/orders/{order_id}/pay", headers=buyer1_h)
    assert wrong_pay.status_code == 403

    # Full 6-step platform-mediated escrow & logistics fulfillment
    buyer2_bal_before = (await async_client.get("/api/escrow/balance", headers=buyer2_h)).json()["total_balance"]
    seller_bal_before = (await async_client.get("/api/escrow/balance", headers=seller_h)).json()["total_balance"]

    o1 = await async_client.post(f"/api/orders/{order_id}/pay", headers=buyer2_h)
    assert o1.status_code == 200
    assert o1.json()["status"] == "ESCROW_PAID_AWAITING_PICKUP"
    total_payable = o1.json()["total_buyer_payable"]
    net_payout = o1.json()["net_seller_payout"]

    o2 = await async_client.post(f"/api/orders/{order_id}/seller-dispatch", headers=seller_h, json={
        "carrier": "Insured Pickup", "note": "Sealed parcel handed over"
    })
    assert o2.status_code == 200 and o2.json()["status"] == "IN_TRANSIT_TO_HUB"

    o3 = await async_client.post(f"/api/orders/{order_id}/hub-receive", headers=seller_h)
    assert o3.status_code == 200 and o3.json()["status"] == "HUB_RECEIVED"

    o4 = await async_client.post(f"/api/orders/{order_id}/hub-inspect", headers=seller_h, json={
        "passed": True, "imei_last4": "7842", "notes": "All checks passed"
    })
    assert o4.status_code == 200 and o4.json()["status"] == "INSPECTED_VERIFIED"

    o5 = await async_client.post(f"/api/orders/{order_id}/hub-dispatch", headers=seller_h)
    assert o5.status_code == 200 and o5.json()["status"] == "DISPATCHED_TO_BUYER"

    o6 = await async_client.post(f"/api/orders/{order_id}/confirm-delivery", headers=buyer2_h)
    assert o6.status_code == 200
    assert o6.json()["status"] == "DELIVERED_COMPLETED"
    assert len(o6.json()["events"]) == 7

    buyer2_bal_after = (await async_client.get("/api/escrow/balance", headers=buyer2_h)).json()["total_balance"]
    seller_bal_after = (await async_client.get("/api/escrow/balance", headers=seller_h)).json()["total_balance"]
    assert round(buyer2_bal_before - buyer2_bal_after, 2) == round(total_payable, 2)
    assert round(seller_bal_after - seller_bal_before, 2) == round(net_payout, 2)


@pytest.mark.asyncio
async def test_failed_hub_inspection_automatically_refunds_buyer_100_percent(async_client):
    seller_res = await _register_user(async_client, "SELLER", "fseller", initial_deposit=0.0)
    buyer_res = await _register_user(async_client, "BUYER", "fbuyer", initial_deposit=100000.0)
    seller_h = {"Authorization": f"Bearer {seller_res.json()['access_token']}"}
    buyer_h = {"Authorization": f"Bearer {buyer_res.json()['access_token']}"}

    create = await async_client.post("/api/auctions", headers=seller_h, json={
        "title": "Fake Check Phone Lot",
        "category": "Electronics",
        "starting_price": 30000,
        "min_increment": 1000,
        "min_escrow_required": 3000,
    })
    auc_id = create.json()["id"]
    await async_client.post(f"/api/auctions/{auc_id}/bid", headers=buyer_h, json={
        "auction_id": auc_id, "bid_amount": 32000
    })
    closed = await async_client.post(f"/api/auctions/{auc_id}/close", headers=seller_h)
    order_id = closed.json()["order_id"]

    bal_start = (await async_client.get("/api/escrow/balance", headers=buyer_h)).json()["total_balance"]
    await async_client.post(f"/api/orders/{order_id}/pay", headers=buyer_h)
    await async_client.post(f"/api/orders/{order_id}/seller-dispatch", headers=seller_h, json={})
    await async_client.post(f"/api/orders/{order_id}/hub-receive", headers=seller_h)
    fail = await async_client.post(f"/api/orders/{order_id}/hub-inspect", headers=seller_h, json={
        "passed": False, "imei_last4": "0000", "notes": "IMEI mismatch — counterfeit suspected"
    })
    assert fail.status_code == 200
    assert fail.json()["status"] == "INSPECTION_FAILED_REFUNDED"
    assert fail.json()["refund_ref"].startswith("RFD-")

    bal_end = (await async_client.get("/api/escrow/balance", headers=buyer_h)).json()["total_balance"]
    assert round(bal_end, 2) == round(bal_start, 2)
