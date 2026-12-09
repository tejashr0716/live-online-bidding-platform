"""
Automated Tests for OAuth 2.0 Token Flows (client_credentials, authorization_code + PKCE)
and Scope-Based Authorization Enforcement.
"""

import base64
import hashlib
import time
import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.services.auth_security import create_access_token, issue_oauth_authorization_code


def _pkce_pair(verifier: str = "pkce_verifier_secret_value_123456"):
    digest = hashlib.sha256(verifier.encode("utf-8")).digest()
    challenge = base64.urlsafe_b64encode(digest).decode("utf-8").rstrip("=")
    return verifier, challenge


@pytest.mark.asyncio
async def test_oauth2_client_credentials_and_scope_enforcement():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Invalid client credentials -> 401
        bad = await client.post(
            "/api/auth/oauth/token",
            data={
                "grant_type": "client_credentials",
                "client_id": "auction-web-client",
                "client_secret": "wrong_secret",
            },
        )
        assert bad.status_code == 401

        # 2. Valid readonly client -> receives auctions:read scope only
        ro = await client.post(
            "/api/auth/oauth/token",
            data={
                "grant_type": "client_credentials",
                "client_id": "auction-readonly-client",
                "client_secret": "readonly_secret_2026",
                "scope": "auctions:read",
            },
        )
        assert ro.status_code == 200
        ro_token = ro.json()["access_token"]
        assert ro.json()["scope"] == "auctions:read"

        # 3. Missing token -> 401
        unauth = await client.get("/api/auth/oauth/userinfo")
        assert unauth.status_code == 401

        # 4. Readonly token passes auctions:read -> 200
        info = await client.get(
            "/api/auth/oauth/userinfo",
            headers={"Authorization": f"Bearer {ro_token}"},
        )
        assert info.status_code == 200
        assert info.json()["scopes"] == ["auctions:read"]

        # 5. Readonly token fails escrow:settle -> 403
        forbidden = await client.post(
            "/api/auth/oauth/escrow-scope-check",
            headers={"Authorization": f"Bearer {ro_token}"},
        )
        assert forbidden.status_code == 403
        assert "escrow:settle" in forbidden.json()["detail"]


@pytest.mark.asyncio
async def test_oauth2_authorization_code_with_pkce_and_expiry():
    verifier, challenge = _pkce_pair()
    user_token = create_access_token("u-100", "alice", scopes=["auctions:read", "bids:write"])

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        # 1. Authorize -> receive code
        auth_resp = await client.post(
            "/api/auth/oauth/authorize",
            json={
                "client_id": "auction-web-client",
                "scope": "auctions:read escrow:settle",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            headers={"Authorization": f"Bearer {user_token}"},
        )
        assert auth_resp.status_code == 200
        code = auth_resp.json()["code"]

        # 2. Wrong PKCE verifier does NOT issue token (and consumes code)
        bad_pkce = await client.post(
            "/api/auth/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": "auction-web-client",
                "client_secret": "oauth_secret_auction_2026",
                "code": code,
                "code_verifier": "wrong_verifier",
            },
        )
        assert bad_pkce.status_code == 400

        # 3. Fresh code with valid PKCE verifier -> 200 + escrow:settle passes 200
        auth_resp2 = await client.post(
            "/api/auth/oauth/authorize",
            json={
                "client_id": "auction-web-client",
                "scope": "auctions:read escrow:settle",
                "code_challenge": challenge,
                "code_challenge_method": "S256",
            },
            headers={"Authorization": f"Bearer {user_token}"},
        )
        code2 = auth_resp2.json()["code"]
        tok = await client.post(
            "/api/auth/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": "auction-web-client",
                "client_secret": "oauth_secret_auction_2026",
                "code": code2,
                "code_verifier": verifier,
            },
        )
        assert tok.status_code == 200
        access_token = tok.json()["access_token"]

        settle_ok = await client.post(
            "/api/auth/oauth/escrow-scope-check",
            headers={"Authorization": f"Bearer {access_token}"},
        )
        assert settle_ok.status_code == 200
        assert settle_ok.json()["authorized"] is True

        # 4. Expired authorization code -> 400
        expired_code = issue_oauth_authorization_code(
            client_id="auction-web-client",
            user_id="u-100",
            username="alice",
            scopes=["auctions:read"],
            ttl_seconds=-10,
        )
        exp_resp = await client.post(
            "/api/auth/oauth/token",
            data={
                "grant_type": "authorization_code",
                "client_id": "auction-web-client",
                "client_secret": "oauth_secret_auction_2026",
                "code": expired_code,
            },
        )
        assert exp_resp.status_code == 400
        assert "expired" in exp_resp.json()["detail"].lower()
