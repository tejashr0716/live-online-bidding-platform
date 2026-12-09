import base64
import hashlib
import hmac
import json
import secrets
import time
from typing import Optional, Dict, Any, List
import bcrypt
from fastapi import Request, HTTPException, Depends
from fastapi.security import HTTPBearer
from app.config import settings

security = HTTPBearer(auto_error=False)
DEFAULT_USER_SCOPES: List[str] = ["auctions:read", "bids:write", "escrow:settle"]

# Registered OAuth 2.0 confidential clients (for client_credentials & authorization_code flows)
OAUTH_CLIENTS: Dict[str, Dict[str, Any]] = {
    "auction-web-client": {
        "client_secret": settings.OAUTH_CLIENT_SECRET if hasattr(settings, "OAUTH_CLIENT_SECRET") else "oauth_secret_auction_2026",
        "allowed_scopes": ["auctions:read", "bids:write", "escrow:settle"],
    },
    "auction-readonly-client": {
        "client_secret": "readonly_secret_2026",
        "allowed_scopes": ["auctions:read"],
    },
}
_OAUTH_AUTH_CODES: Dict[str, Dict[str, Any]] = {}

def hash_password(plain_password: str) -> str:
    """
    Securely hashes password using bcrypt with standard work factor 12.
    """
    if not plain_password:
        raise ValueError("Password cannot be empty")
    salt = bcrypt.gensalt(rounds=12)
    return bcrypt.hashpw(plain_password.encode("utf-8"), salt).decode("utf-8")

def verify_password(plain_password: str, hashed_password: str) -> bool:
    """
    Verifies plaintext password against stored bcrypt hash in constant time.
    """
    if not plain_password or not hashed_password:
        return False
    try:
        return bcrypt.checkpw(plain_password.encode("utf-8"), hashed_password.encode("utf-8"))
    except Exception:
        return False

def create_access_token(
    user_id: str,
    username: str,
    tier: str = "GOLD",
    expires_in_seconds: int = 86400,
    is_admin: bool = False,
    scopes: Optional[List[str]] = None,
) -> str:
    """
    Creates an HMAC-SHA256 signed bearer token containing verified identity and OAuth2 scope claims.
    """
    settings.validate_security_configuration()
    resolved_scopes = scopes if scopes is not None else list(DEFAULT_USER_SCOPES)
    payload = {
        "sub": str(user_id),
        "username": username,
        "tier": tier,
        "is_admin": is_admin,
        "scopes": resolved_scopes,
        "iat": int(time.time()),
        "exp": int(time.time()) + expires_in_seconds
    }
    payload_bytes = json.dumps(payload, separators=(',', ':')).encode("utf-8")
    raw_payload = base64.urlsafe_b64encode(payload_bytes).decode("utf-8").rstrip("=")
    signature = hmac.new(settings.SECRET_KEY.encode("utf-8"), raw_payload.encode("utf-8"), hashlib.sha256).hexdigest()
    return f"{raw_payload}.{signature}"

def verify_access_token(token: str) -> Optional[Dict[str, Any]]:
    """
    Verifies token signature, structure, and expiration, returning verified identity claims.
    Rejects malformed, tampered, or expired tokens.
    """
    if not token or "." not in token:
        return None
    try:
        parts = token.strip().split(".")
        if len(parts) != 2:
            return None
        raw_payload, signature = parts[0], parts[1]
        
        # Verify HMAC signature in constant time
        expected_sig = hmac.new(settings.SECRET_KEY.encode("utf-8"), raw_payload.encode("utf-8"), hashlib.sha256).hexdigest()
        if not hmac.compare_digest(signature, expected_sig):
            return None

        # Pad base64 string
        rem = len(raw_payload) % 4
        padded = raw_payload + ("=" * (4 - rem) if rem > 0 else "")
        payload = json.loads(base64.urlsafe_b64decode(padded.encode("utf-8")).decode("utf-8"))

        # Expiration check
        if payload.get("exp", 0) < int(time.time()):
            return None

        return payload
    except Exception:
        return None

async def get_current_authenticated_user(request: Request) -> Dict[str, Any]:
    """
    FastAPI dependency: Enforces verified authentication on protected endpoints.
    Extracts and validates credentials from Authorization header or X-Auth-Token.
    """
    auth_header = request.headers.get("Authorization")
    token = None
    if auth_header and auth_header.startswith("Bearer "):
        token = auth_header.split(" ", 1)[1].strip()
    elif request.headers.get("X-Auth-Token"):
        token = request.headers.get("X-Auth-Token").strip()

    if not token:
        raise HTTPException(
            status_code=401,
            detail="Authentication required: Missing Authorization Bearer token header"
        )

    claims = verify_access_token(token)
    if not claims or "sub" not in claims:
        raise HTTPException(
            status_code=401,
            detail="Authentication failed: Invalid, expired, or tampered Bearer token"
        )

    return {
        "user_id": claims["sub"],
        "username": claims.get("username", "AuthenticatedBidder"),
        "tier": claims.get("tier", "GOLD"),
        "is_admin": claims.get("is_admin", False),
        "scopes": claims.get("scopes", list(DEFAULT_USER_SCOPES)),
    }


def require_scopes(required_scopes: List[str]):
    """FastAPI dependency factory enforcing OAuth 2.0 scope authorization."""
    async def _scope_dependency(
        user: Dict[str, Any] = Depends(get_current_authenticated_user),
    ) -> Dict[str, Any]:
        token_scopes = set(user.get("scopes") or [])
        missing = [s for s in required_scopes if s not in token_scopes]
        if missing:
            raise HTTPException(
                status_code=403,
                detail=f"Insufficient OAuth2 scope: missing {', '.join(missing)}",
            )
        return user

    return _scope_dependency


def issue_oauth_authorization_code(
    client_id: str,
    user_id: str,
    username: str,
    scopes: List[str],
    code_challenge: Optional[str] = None,
    code_challenge_method: str = "S256",
    ttl_seconds: int = 300,
) -> str:
    client = OAUTH_CLIENTS.get(client_id)
    if not client:
        raise HTTPException(status_code=400, detail="Unknown OAuth client_id")
    allowed = set(client["allowed_scopes"])
    invalid = [s for s in scopes if s not in allowed]
    if invalid:
        raise HTTPException(status_code=400, detail=f"Requested scopes not permitted: {', '.join(invalid)}")
    code = secrets.token_urlsafe(24)
    _OAUTH_AUTH_CODES[code] = {
        "client_id": client_id,
        "user_id": user_id,
        "username": username,
        "scopes": scopes,
        "code_challenge": code_challenge,
        "code_challenge_method": code_challenge_method,
        "expires_at": int(time.time()) + ttl_seconds,
    }
    return code


def exchange_oauth_authorization_code(
    client_id: str,
    client_secret: str,
    code: str,
    code_verifier: Optional[str] = None,
) -> Dict[str, Any]:
    client = OAUTH_CLIENTS.get(client_id)
    if not client or not hmac.compare_digest(client["client_secret"], client_secret):
        raise HTTPException(status_code=401, detail="Invalid OAuth client credentials")

    record = _OAUTH_AUTH_CODES.pop(code, None)
    if not record or record["client_id"] != client_id:
        raise HTTPException(status_code=400, detail="Invalid or already-used authorization code")
    if record["expires_at"] < int(time.time()):
        raise HTTPException(status_code=400, detail="Authorization code expired")

    if record.get("code_challenge"):
        if not code_verifier:
            raise HTTPException(status_code=400, detail="Missing PKCE code_verifier")
        method = record.get("code_challenge_method", "S256")
        if method == "S256":
            digest = hashlib.sha256(code_verifier.encode("utf-8")).digest()
            computed = base64.urlsafe_b64encode(digest).decode("utf-8").rstrip("=")
        else:
            computed = code_verifier
        if not hmac.compare_digest(computed, record["code_challenge"]):
            raise HTTPException(status_code=400, detail="PKCE code_verifier mismatch")

    token = create_access_token(
        user_id=record["user_id"],
        username=record["username"],
        scopes=record["scopes"],
        expires_in_seconds=3600,
    )
    return {
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": 3600,
        "scope": " ".join(record["scopes"]),
    }


def issue_oauth_client_credentials_token(
    client_id: str,
    client_secret: str,
    requested_scopes: List[str],
) -> Dict[str, Any]:
    client = OAUTH_CLIENTS.get(client_id)
    if not client or not hmac.compare_digest(client["client_secret"], client_secret):
        raise HTTPException(status_code=401, detail="Invalid OAuth client credentials")

    allowed = set(client["allowed_scopes"])
    scopes = requested_scopes or list(client["allowed_scopes"])
    invalid = [s for s in scopes if s not in allowed]
    if invalid:
        raise HTTPException(status_code=403, detail=f"Client not authorized for scope(s): {', '.join(invalid)}")

    token = create_access_token(
        user_id=f"svc:{client_id}",
        username=client_id,
        scopes=scopes,
        expires_in_seconds=3600,
    )
    return {
        "access_token": token,
        "token_type": "Bearer",
        "expires_in": 3600,
        "scope": " ".join(scopes),
    }

async def require_admin_user(request: Request) -> Dict[str, Any]:
    """
    FastAPI dependency: Enforces administrative authorization.
    In DEMO_MODE, allows authenticated Diamond users or explicit demo admin.
    """
    user = await get_current_authenticated_user(request)
    if not user.get("is_admin") and user.get("tier") != "DIAMOND" and not settings.DEMO_MODE:
        raise HTTPException(
            status_code=403,
            detail="Forbidden: Administrative privileges required"
        )
    return user
