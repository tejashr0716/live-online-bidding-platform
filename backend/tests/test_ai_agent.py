"""
Automated Tests for the Conversational AI Bidding Concierge Agent & RAG Pipeline.
"""

import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.services.ai_bidding_agent import ai_bidding_agent


def test_agent_elicits_missing_budget_then_recommends_watch():
    sid = "test-session-watch"
    ai_bidding_agent._sessions.pop(sid, None)

    # Turn 1: User states requirement without budget -> agent asks for budget
    turn1 = ai_bidding_agent.chat("I am looking for a luxury vintage Rolex watch", session_id=sid)
    assert turn1["needs_input"] == "budget"
    assert "budget" in turn1["reply"].lower()
    assert turn1["recommendations"] == []

    # Turn 2: User supplies budget -> RAG recommends Rolex Daytona + bid amount
    turn2 = ai_bidding_agent.chat("25000", session_id=sid)
    assert turn2["needs_input"] is None
    assert turn2["budget"] == 25000.0
    assert len(turn2["recommendations"]) >= 1
    top = turn2["recommendations"][0]
    assert "Rolex" in top["title"]
    assert top["within_budget"] is True
    assert top["suggested_next_bid"] > top["current_bid"]
    assert top["citation_grounding"].startswith("auction:")


def test_agent_flags_over_budget_lot():
    sid = "test-session-overbudget"
    ai_bidding_agent._sessions.pop(sid, None)

    res = ai_bidding_agent.chat(
        "I need an NVIDIA H100 GPU cluster with budget 1000",
        session_id=sid,
    )
    assert res["needs_input"] is None
    assert res["budget"] == 1000.0
    assert res["recommendations"][0]["within_budget"] is False
    assert "above your 1,000 budget" in res["reply"]


@pytest.mark.asyncio
async def test_ai_agent_chat_http_endpoint():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        health = await client.get("/api/v1/ai/agent/health")
        assert health.status_code == 200
        assert health.json()["status"] == "online"

        resp = await client.post(
            "/api/v1/ai/agent/chat",
            json={
                "message": "Looking for a Leica rangefinder camera, budget 6000",
                "session_id": "http-test-cam",
            },
        )
        assert resp.status_code == 200
        data = resp.json()
        assert data["needs_input"] is None
        assert any("Leica" in rec["title"] for rec in data["recommendations"])
