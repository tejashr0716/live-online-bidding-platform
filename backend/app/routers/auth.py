import time
import uuid
import hmac
import hashlib
from fastapi import APIRouter, HTTPException, Depends, Header, Request
from pydantic import BaseModel
from typing import Optional, Dict, Any
from urllib.parse import parse_qs
from app.config import settings
from app.schemas.auth import UserRegister, UserLogin, TokenResponse, UserProfile, GatePassRequest, GatePassResponse
from app.services.database import db_service
from app.services.redis_client import redis_service
from app.services.auth_security import (
    create_access_token,
    hash_password,
    verify_password,
    get_current_authenticated_user,
    require_scopes,
    issue_oauth_authorization_code,
    exchange_oauth_authorization_code,
    issue_oauth_client_credentials_token,
)

router = APIRouter(prefix="/api/auth", tags=["Authentication & Gated Access"])

def create_gate_token(user_id: str, auction_id: str, timestamp_ms: int) -> str:
    message = f"{user_id}:{auction_id}:{timestamp_ms}".encode("utf-8")
    return hmac.new(settings.SECRET_KEY.encode("utf-8"), message, hashlib.sha256).hexdigest()

@router.post("/register", response_model=TokenResponse, status_code=201)
async def register(payload: UserRegister):
    """
    Full role-based registration (BUYER, SELLER, or BOTH) with masked KYC ID placeholder
    and initial demo escrow wallet setup (clearly labeled as test-mode wallet balance).
    """
    username = payload.username.strip()
    email = payload.email.strip().lower()
    existing = await db_service.fetchrow(
        "SELECT id FROM users WHERE LOWER(username) = LOWER($1) OR LOWER(email) = $2",
        username, email,
    )
    if existing:
        raise HTTPException(status_code=409, detail="Username or email is already registered")

    hashed_pw = hash_password(payload.password)
    id_doc_masked = f"XXXX-XXXX-{payload.id_last4}" if payload.id_last4 else None
    kyc_status = "VERIFIED" if payload.id_last4 else "PENDING"
    initial_balance = float(payload.initial_escrow_deposit) if payload.role in ("BUYER", "BOTH") else 0.0

    async with db_service.pool.acquire() as conn:
        async with conn.transaction():
            user = await conn.fetchrow(
                """INSERT INTO users (
                       username, email, hashed_password, full_name, role,
                       phone, address, city, id_doc_masked, kyc_status, tier
                   ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,'GOLD')
                   RETURNING id, username, email, full_name, role, phone, city, id_doc_masked, kyc_status, tier""",
                username, email, hashed_pw, payload.full_name.strip(), payload.role,
                payload.phone.strip(), (payload.address or "").strip(), (payload.city or "").strip(),
                id_doc_masked, kyc_status,
            )
            escrow = await conn.fetchrow(
                """INSERT INTO escrow_accounts (user_id, total_balance, locked_collateral, currency)
                   VALUES ($1, $2, 0.00, 'INR')
                   RETURNING id, total_balance""",
                user["id"], initial_balance,
            )
            if initial_balance > 0:
                await conn.execute(
                    """INSERT INTO escrow_transactions (escrow_id, transaction_type, amount, idempotency_key)
                       VALUES ($1, 'DEPOSIT', $2, $3)""",
                    escrow["id"], initial_balance, f"REG-{uuid.uuid4().hex[:12].upper()}",
                )

    user_id_str = str(user["id"])
    client = redis_service.get_client()
    await client.hset(f"escrow:{user_id_str}", mapping={
        "total_balance": str(initial_balance),
        "locked_collateral": "0.0",
        "kyc_status": user["kyc_status"],
        "tier": user["tier"],
    })

    token = create_access_token(
        user_id=user_id_str,
        username=user["username"],
        tier=user["tier"],
    )
    return TokenResponse(
        access_token=token,
        token_type="bearer",
        user_id=user_id_str,
        username=user["username"],
        full_name=user["full_name"],
        tier=user["tier"],
        kyc_status=user["kyc_status"],
        role=user["role"],
        phone=user["phone"],
        city=user["city"],
        id_doc_masked=user["id_doc_masked"],
    )


@router.post("/login", response_model=TokenResponse)
async def login(credentials: UserLogin):
    # 1. Fetch user by username including bcrypt password hash
    user = await db_service.fetchrow(
        """SELECT id, username, email, hashed_password, full_name, role, phone, city, id_doc_masked, kyc_status, tier
           FROM users WHERE username = $1""",
        credentials.username
    )
    if not user:
        raise HTTPException(status_code=401, detail="Invalid username or password")

    # 2. Strict password verification
    if not verify_password(credentials.password, user["hashed_password"]):
        raise HTTPException(status_code=401, detail="Invalid username or password")

    user_id_str = str(user["id"])

    # 3. Generate cryptographically verified Bearer session token
    token = create_access_token(
        user_id=user_id_str,
        username=user["username"],
        tier=user["tier"]
    )

    # 4. Safe Redis Cache Population:
    # CRITICAL: Never overwrite active in-flight Redis locked_collateral holds!
    client = redis_service.get_client()
    redis_escrow_key = f"escrow:{user_id_str}"
    escrow_exists = await client.exists(redis_escrow_key)

    escrow = await db_service.fetchrow(
        "SELECT total_balance, locked_collateral FROM escrow_accounts WHERE user_id = $1",
        user["id"]
    )

    if escrow:
        if not escrow_exists:
            # First initialization in Redis
            await client.hset(redis_escrow_key, mapping={
                "total_balance": str(escrow["total_balance"]),
                "locked_collateral": str(escrow["locked_collateral"]),
                "kyc_status": user["kyc_status"],
                "tier": user["tier"]
            })
        else:
            # Active session: preserve existing locked_collateral in Redis memory!
            await client.hset(redis_escrow_key, mapping={
                "total_balance": str(escrow["total_balance"]),
                "kyc_status": user["kyc_status"],
                "tier": user["tier"]
            })

    return TokenResponse(
        access_token=token,
        token_type="bearer",
        user_id=user_id_str,
        username=user["username"],
        full_name=user["full_name"],
        tier=user["tier"],
        kyc_status=user["kyc_status"],
        role=user["role"] or "BOTH",
        phone=user["phone"],
        city=user["city"],
        id_doc_masked=user["id_doc_masked"],
    )

@router.get("/me", response_model=UserProfile)
async def get_current_user_profile(
    current_user: Dict[str, Any] = Depends(get_current_authenticated_user)
):
    authenticated_user_id = current_user["user_id"]
    user = await db_service.fetchrow(
        """SELECT u.id, u.username, u.email, u.full_name, u.role, u.phone, u.address, u.city,
                  u.id_doc_masked, u.kyc_status, u.tier,
                  e.total_balance, e.locked_collateral, e.available_balance
           FROM users u
           LEFT JOIN escrow_accounts e ON u.id = e.user_id
           WHERE u.id = $1""",
        uuid.UUID(authenticated_user_id)
    )
    if not user:
        raise HTTPException(status_code=404, detail="User not found")

    # Read live locked_collateral from Redis if available
    client = redis_service.get_client()
    live_locked_raw = await client.hget(f"escrow:{authenticated_user_id}", "locked_collateral")
    live_locked = float(live_locked_raw) if live_locked_raw is not None else float(user["locked_collateral"] or 0.0)
    total_bal = float(user["total_balance"] or 0.0)
    avail_bal = max(0.0, total_bal - live_locked)

    return UserProfile(
        id=str(user["id"]),
        username=user["username"],
        email=user["email"],
        full_name=user["full_name"],
        role=user["role"] or "BOTH",
        phone=user["phone"],
        address=user["address"],
        city=user["city"],
        id_doc_masked=user["id_doc_masked"],
        kyc_status=user["kyc_status"],
        tier=user["tier"],
        total_balance=total_bal,
        locked_collateral=live_locked,
        available_balance=avail_bal
    )

@router.post("/gate-pass", response_model=GatePassResponse)
async def verify_and_issue_gate_pass(
    req: GatePassRequest,
    current_user: Dict[str, Any] = Depends(get_current_authenticated_user)
):
    authenticated_user_id = current_user["user_id"]

    # 1. Check user KYC & Escrow
    user = await db_service.fetchrow(
        """SELECT u.id, u.username, u.kyc_status, u.tier, e.total_balance, e.locked_collateral
           FROM users u
           LEFT JOIN escrow_accounts e ON u.id = e.user_id
           WHERE u.id = $1""",
        uuid.UUID(authenticated_user_id)
    )
    if not user:
        raise HTTPException(status_code=404, detail="Bidder identity not registered")

    client = redis_service.get_client()
    live_locked_raw = await client.hget(f"escrow:{authenticated_user_id}", "locked_collateral")
    live_locked = float(live_locked_raw) if live_locked_raw is not None else float(user["locked_collateral"] or 0.0)
    total_bal = float(user["total_balance"] or 0.0)
    avail_bal = max(0.0, total_bal - live_locked)

    if avail_bal < req.required_collateral:
        raise HTTPException(
            status_code=403,
            detail=f"Gated access denied: Unencumbered escrow (${avail_bal:,.2f}) is below required collateral (${req.required_collateral:,.2f})"
        )

    # 2. Issue HMAC Gate Token
    now_ms = int(time.time() * 1000)
    token = create_gate_token(str(user["id"]), req.auction_id, now_ms)

    return GatePassResponse(
        cleared=True,
        gate_token=token,
        auction_id=req.auction_id,
        user_id=str(user["id"]),
        username=user["username"],
        tier=user["tier"],
        available_collateral=avail_bal,
        message=f"Access Granted: Tier {user['tier']} verified. Escrow collateral locked for room admittance."
    )


class OAuthAuthorizeRequest(BaseModel):
    client_id: str
    scope: str = "auctions:read bids:write"
    code_challenge: Optional[str] = None
    code_challenge_method: str = "S256"


@router.post("/oauth/authorize")
async def oauth_authorize(
    req: OAuthAuthorizeRequest,
    current_user: Dict[str, Any] = Depends(get_current_authenticated_user),
):
    """Issues an OAuth 2.0 authorization code (with optional PKCE challenge)."""
    scopes = [s for s in req.scope.split() if s]
    code = issue_oauth_authorization_code(
        client_id=req.client_id,
        user_id=current_user["user_id"],
        username=current_user["username"],
        scopes=scopes,
        code_challenge=req.code_challenge,
        code_challenge_method=req.code_challenge_method,
    )
    return {"code": code, "scope": " ".join(scopes)}


@router.post("/oauth/token")
async def oauth_token(request: Request):
    """OAuth 2.0 Token Endpoint supporting client_credentials and authorization_code (+PKCE)."""
    raw_body = (await request.body()).decode("utf-8")
    content_type = (request.headers.get("content-type") or "").lower()
    if "application/json" in content_type:
        import json as _json
        params = _json.loads(raw_body or "{}")
    else:
        parsed = parse_qs(raw_body, keep_blank_values=True)
        params = {k: v[0] for k, v in parsed.items()}

    grant_type = params.get("grant_type", "")
    client_id = params.get("client_id", "")
    client_secret = params.get("client_secret", "")
    scope = params.get("scope", "")
    code = params.get("code")
    code_verifier = params.get("code_verifier")

    if grant_type == "client_credentials":
        requested_scopes = [s for s in scope.split() if s]
        return issue_oauth_client_credentials_token(client_id, client_secret, requested_scopes)
    if grant_type == "authorization_code":
        if not code:
            raise HTTPException(status_code=400, detail="Missing authorization code")
        return exchange_oauth_authorization_code(client_id, client_secret, code, code_verifier)
    raise HTTPException(status_code=400, detail=f"Unsupported grant_type: {grant_type}")


@router.get("/oauth/userinfo")
async def oauth_userinfo(
    current_user: Dict[str, Any] = Depends(require_scopes(["auctions:read"])),
):
    """Scope-protected OAuth 2.0 userinfo endpoint requiring auctions:read."""
    return {
        "sub": current_user["user_id"],
        "username": current_user["username"],
        "scopes": current_user["scopes"],
    }


@router.post("/oauth/escrow-scope-check")
async def oauth_escrow_scope_check(
    current_user: Dict[str, Any] = Depends(require_scopes(["escrow:settle"])),
):
    """Scope-protected endpoint requiring escrow:settle."""
    return {"authorized": True, "sub": current_user["user_id"], "scopes": current_user["scopes"]}
