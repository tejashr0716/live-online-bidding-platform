"""
Elasticsearch Search & Bid Telemetry Indexing Service.
Uses AsyncElasticsearch when an Elasticsearch cluster is reachable, with
an in-memory inverted-index fallback for offline tests and local dev.
"""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

try:
    from elasticsearch import AsyncElasticsearch
except ImportError:  # pragma: no cover
    AsyncElasticsearch = None

from app.config import settings

DEFAULT_AUCTION_DOCS: List[Dict[str, Any]] = [
    {
        "auction_id": "auc-rolex-daytona",
        "title": "Vintage Rolex Cosmograph Daytona 1998",
        "category": "Watches",
        "status": "LIVE",
        "current_bid": 18500.0,
        "reserve_price": 15000.0,
        "tags": ["luxury", "chronograph", "authenticated"],
    },
    {
        "auction_id": "auc-gpu-h100-cluster",
        "title": "NVIDIA H100 Tensor Core Compute Node",
        "category": "Enterprise Hardware",
        "status": "LIVE",
        "current_bid": 32400.0,
        "reserve_price": 30000.0,
        "tags": ["ai", "gpu", "datacenter"],
    },
    {
        "auction_id": "auc-leica-m6",
        "title": "Leica M6 Titanium Rangefinder Camera",
        "category": "Cameras",
        "status": "LIVE",
        "current_bid": 4200.0,
        "reserve_price": 3500.0,
        "tags": ["optics", "collectible", "film"],
    },
]


class ElasticsearchService:
    """Full-text auction catalog search and bid anomaly telemetry service."""

    def __init__(self) -> None:
        self._client: Optional[Any] = None
        self._connected: bool = False
        self._memory_auctions: Dict[str, Dict[str, Any]] = {
            doc["auction_id"]: dict(doc) for doc in DEFAULT_AUCTION_DOCS
        }
        self._memory_telemetry: List[Dict[str, Any]] = []

    async def connect(self) -> None:
        if AsyncElasticsearch is None:
            self._connected = False
            return
        try:
            self._client = AsyncElasticsearch(
                hosts=[settings.ELASTICSEARCH_URL],
                request_timeout=1,
            )
            if await self._client.ping():
                self._connected = True
            else:
                await self._client.close()
                self._client = None
                self._connected = False
        except Exception:
            if self._client is not None:
                await self._client.close()
            self._client = None
            self._connected = False

    async def close(self) -> None:
        if self._client is not None:
            await self._client.close()
        self._client = None
        self._connected = False

    async def index_auction(self, auction_doc: Dict[str, Any]) -> Dict[str, Any]:
        doc = {
            **auction_doc,
            "indexed_at": datetime.now(timezone.utc).isoformat(),
        }
        if self._connected and self._client is not None:
            await self._client.index(
                index=settings.ES_AUCTIONS_INDEX,
                id=doc["auction_id"],
                document=doc,
            )
        self._memory_auctions[doc["auction_id"]] = doc
        return doc

    async def index_bid_telemetry(self, telemetry_doc: Dict[str, Any]) -> Dict[str, Any]:
        doc = {
            **telemetry_doc,
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        if self._connected and self._client is not None:
            await self._client.index(index=settings.ES_TELEMETRY_INDEX, document=doc)
        self._memory_telemetry.append(doc)
        return doc

    async def search_auctions(
        self,
        q: Optional[str] = None,
        category: Optional[str] = None,
        status: Optional[str] = None,
        min_price: Optional[float] = None,
        max_price: Optional[float] = None,
    ) -> Dict[str, Any]:
        if self._connected and self._client is not None:
            must: List[Dict[str, Any]] = []
            filters: List[Dict[str, Any]] = []
            if q:
                must.append({"multi_match": {"query": q, "fields": ["title^2", "category", "tags"]}})
            if category:
                filters.append({"term": {"category.keyword": category}})
            if status:
                filters.append({"term": {"status.keyword": status}})
            if min_price is not None or max_price is not None:
                price_range: Dict[str, float] = {}
                if min_price is not None:
                    price_range["gte"] = min_price
                if max_price is not None:
                    price_range["lte"] = max_price
                filters.append({"range": {"current_bid": price_range}})

            resp = await self._client.search(
                index=settings.ES_AUCTIONS_INDEX,
                query={"bool": {"must": must or [{"match_all": {}}], "filter": filters}},
                size=50,
            )
            hits = [hit["_source"] for hit in resp["hits"]["hits"]]
            return {"engine": "elasticsearch", "total": len(hits), "results": hits}

        # Deterministic in-memory fallback search
        query_lower = (q or "").strip().lower()
        results: List[Dict[str, Any]] = []
        for doc in self._memory_auctions.values():
            if category and doc.get("category", "").lower() != category.lower():
                continue
            if status and doc.get("status", "").lower() != status.lower():
                continue
            price = float(doc.get("current_bid", 0.0))
            if min_price is not None and price < min_price:
                continue
            if max_price is not None and price > max_price:
                continue
            if query_lower:
                haystack = " ".join([
                    str(doc.get("title", "")),
                    str(doc.get("category", "")),
                    " ".join(doc.get("tags", [])),
                ]).lower()
                if query_lower not in haystack:
                    continue
            results.append(doc)

        return {"engine": "elasticsearch_memory_fallback", "total": len(results), "results": results}


es_service = ElasticsearchService()
