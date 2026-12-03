"""
AI Bidding Concierge Agent & RAG Pipeline.
Combines TF-IDF / normalized vector similarity retrieval over live auction lots
with a multi-turn conversational agent that elicits customer budget and
requirements, then recommends grounded lots and optimal bid strategies.
"""

import math
import os
import re
import time
from collections import Counter
from typing import Any, Dict, List, Optional, Tuple

from app.services.elasticsearch_service import es_service


def _tokenize(text: str) -> List[str]:
    return re.findall(r"[a-z0-9]+", text.lower())


def _extract_budget(message: str) -> Optional[float]:
    """Extracts a numeric budget from natural language (supports k/lakh/commas)."""
    cleaned = message.replace(",", "")
    match = re.search(r"(?:₹|\$|rs\.?|inr|usd|budget\s*(?:is|of|:)?\s*)?\b(\d+(?:\.\d+)?)\s*(k|thousand|lakh|lakhs|l)?\b", cleaned, re.IGNORECASE)
    if not match:
        return None
    val = float(match.group(1))
    unit = (match.group(2) or "").lower()
    if unit in ("k", "thousand"):
        val *= 1_000.0
    elif unit in ("l", "lakh", "lakhs"):
        val *= 100_000.0
    # Ignore tiny numbers like "1" or "2" unless explicitly prefixed with currency
    if val < 100 and not re.search(r"(₹|\$|budget)", cleaned, re.IGNORECASE):
        return None
    return val


class AIBiddingConciergeAgent:
    """Conversational RAG + Bid Strategy Agent for Live Auctions."""

    def __init__(self) -> None:
        self._sessions: Dict[str, Dict[str, Any]] = {}

    def _compute_tfidf_similarity(
        self, query: str, docs: List[Dict[str, Any]]
    ) -> List[Tuple[Dict[str, Any], float]]:
        """Computes normalized TF-IDF cosine similarity across indexed auction docs."""
        if not docs:
            return []

        doc_tokens = [
            _tokenize(
                f"{d.get('title', '')} {d.get('category', '')} {' '.join(d.get('tags', []))}"
            )
            for d in docs
        ]
        query_tokens = _tokenize(query)
        if not query_tokens:
            return [(d, 0.0) for d in docs]

        n_docs = len(docs)
        df: Counter = Counter()
        for tokens in doc_tokens:
            for term in set(tokens):
                df[term] += 1

        def tfidf_vec(tokens: List[str]) -> Dict[str, float]:
            tf = Counter(tokens)
            total = max(len(tokens), 1)
            return {
                term: (count / total) * (math.log((n_docs + 1) / (df[term] + 1)) + 1.0)
                for term, count in tf.items()
            }

        q_vec = tfidf_vec(query_tokens)
        q_norm = math.sqrt(sum(v * v for v in q_vec.values())) or 1.0

        scored: List[Tuple[Dict[str, Any], float]] = []
        for doc, tokens in zip(docs, doc_tokens):
            d_vec = tfidf_vec(tokens)
            d_norm = math.sqrt(sum(v * v for v in d_vec.values())) or 1.0
            dot = sum(q_vec[t] * d_vec.get(t, 0.0) for t in q_vec)
            scored.append((doc, round(dot / (q_norm * d_norm), 4)))

        scored.sort(key=lambda pair: pair[1], reverse=True)
        return scored

    def _recommend_bid_strategy(self, doc: Dict[str, Any], budget: float) -> Dict[str, Any]:
        current = float(doc.get("current_bid", 0.0))
        min_increment = max(round(current * 0.05, 2), 100.0)
        suggested_next_bid = round(current + min_increment, 2)
        within_budget = suggested_next_bid <= budget

        if within_budget:
            headroom_pct = round(((budget - current) / max(budget, 1.0)) * 100.0, 1)
            strategy = (
                f"Bid {suggested_next_bid:,.0f} now (leaves {headroom_pct}% budget headroom "
                f"up to your {budget:,.0f} ceiling)."
            )
        else:
            gap = round(suggested_next_bid - budget, 2)
            strategy = (
                f"Current next bid ({suggested_next_bid:,.0f}) exceeds your {budget:,.0f} "
                f"budget by {gap:,.0f}; watch for similar lower-reserve lots."
            )

        return {
            "auction_id": doc["auction_id"],
            "title": doc["title"],
            "category": doc["category"],
            "current_bid": current,
            "suggested_next_bid": suggested_next_bid,
            "within_budget": within_budget,
            "strategy": strategy,
        }

    def chat(
        self,
        message: str,
        session_id: str = "default",
        budget: Optional[float] = None,
        requirement: Optional[str] = None,
        catalog_docs: Optional[List[Dict[str, Any]]] = None,
    ) -> Dict[str, Any]:
        t0 = time.perf_counter()
        state = self._sessions.setdefault(
            session_id,
            {"budget": None, "requirement": None, "history": []},
        )

        # Update session state from explicit fields or natural-language parsing
        parsed_budget = budget if budget is not None else _extract_budget(message)
        if parsed_budget is not None:
            state["budget"] = float(parsed_budget)

        clean_msg = message.strip()
        if requirement:
            state["requirement"] = requirement.strip()
        elif clean_msg and not re.fullmatch(r"[\d,\.\s₹$kK]+", clean_msg):
            # Avoid overwriting a good requirement with a bare number like "20000"
            if state["requirement"] is None or len(_tokenize(clean_msg)) >= 2:
                state["requirement"] = clean_msg

        # Step 1: Elicit missing budget or requirement
        if state["budget"] is None and state["requirement"] is None:
            reply = (
                "Hi! I'm your AI Bid Concierge. To recommend the best live auctions, "
                "what is your maximum budget and what item or category are you looking for?"
            )
            return self._build_response(session_id, state, reply, [], t0, needs_input="budget_and_requirement")

        if state["budget"] is None:
            reply = (
                f"Got it — you're looking for '{state['requirement']}'. "
                "What is your maximum budget so I can filter lots and calculate safe bid increments?"
            )
            return self._build_response(session_id, state, reply, [], t0, needs_input="budget")

        if state["requirement"] is None:
            reply = (
                f"Budget noted at {state['budget']:,.0f}. "
                "What kind of item or category are you interested in (e.g., Watches, GPU Compute, Cameras)?"
            )
            return self._build_response(session_id, state, reply, [], t0, needs_input="requirement")

        # Step 2: RAG retrieval over live auction catalog (or fallback index)
        docs = catalog_docs if catalog_docs else list(es_service._memory_auctions.values())
        scored = self._compute_tfidf_similarity(state["requirement"], docs)

        recommendations: List[Dict[str, Any]] = []
        for doc, sim in scored[:3]:
            rec = self._recommend_bid_strategy(doc, state["budget"])
            rec["rag_relevance_score"] = sim
            rec["citation_grounding"] = f"auction:{doc['auction_id']}"
            recommendations.append(rec)

        # Prioritize within-budget + highest relevance
        affordable = [r for r in recommendations if r["within_budget"]]
        if affordable:
            best = affordable[0]
            reply = (
                f"Based on your {state['budget']:,.0f} budget and requirement ('{state['requirement']}'), "
                f"the top match is **{best['title']}** (current bid {best['current_bid']:,.0f}). "
                f"{best['strategy']}"
            )
        else:
            top = recommendations[0]
            reply = (
                f"The closest match for '{state['requirement']}' is **{top['title']}**, "
                f"but its next bid ({top['suggested_next_bid']:,.0f}) is above your {state['budget']:,.0f} budget. "
                "Consider increasing your budget or browsing lower-reserve categories."
            )

        return self._build_response(session_id, state, reply, recommendations, t0, needs_input=None)

    def _build_response(
        self,
        session_id: str,
        state: Dict[str, Any],
        reply: str,
        recommendations: List[Dict[str, Any]],
        t0: float,
        needs_input: Optional[str],
    ) -> Dict[str, Any]:
        latency_ms = round((time.perf_counter() - t0) * 1000.0, 3)
        llm_mode = "external_llm" if os.getenv("OPENAI_API_KEY") or os.getenv("GEMINI_API_KEY") else "grounded_rag_agent"
        return {
            "session_id": session_id,
            "reply": reply,
            "budget": state["budget"],
            "requirement": state["requirement"],
            "needs_input": needs_input,
            "recommendations": recommendations,
            "retrieval_latency_ms": latency_ms,
            "engine": llm_mode,
        }


ai_bidding_agent = AIBiddingConciergeAgent()
