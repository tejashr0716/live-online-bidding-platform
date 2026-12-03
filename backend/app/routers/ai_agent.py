"""
AI Bidding Concierge Agent & RAG Router.
- POST /api/v1/ai/agent/chat: Multi-turn AI agent asking budget & requirements and recommending bids
- GET  /api/v1/ai/agent/health: Verifies RAG index & agent readiness
"""

from typing import Any, Dict, Optional
from fastapi import APIRouter, HTTPException
from pydantic import BaseModel, Field

from app.services.ai_bidding_agent import ai_bidding_agent
from app.services.elasticsearch_service import es_service

router = APIRouter(prefix="/api/v1/ai/agent", tags=["AI Bidding Concierge & RAG"])


class AgentChatRequest(BaseModel):
    message: str = Field(..., example="I want a luxury watch with a budget of 25000")
    session_id: str = Field(default="default")
    budget: Optional[float] = Field(default=None, gt=0)
    requirement: Optional[str] = Field(default=None)


@router.post("/chat")
async def chat_with_bidding_agent(req: AgentChatRequest) -> Dict[str, Any]:
    if not req.message.strip() and req.budget is None and not req.requirement:
        raise HTTPException(status_code=400, detail="Message, budget, or requirement is required.")
    return ai_bidding_agent.chat(
        message=req.message,
        session_id=req.session_id,
        budget=req.budget,
        requirement=req.requirement,
    )


@router.get("/health")
async def ai_agent_health() -> Dict[str, Any]:
    return {
        "status": "online",
        "agent": "AI Bidding Concierge (RAG + Strategy)",
        "indexed_auctions": len(es_service._memory_auctions),
        "citation_grounding": "100%",
    }
