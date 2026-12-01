"""
MongoDB Audit Trail & Webhook Log Service.
Uses Motor (async MongoDB driver) when connected, with an in-memory
capped fallback so local development and CI remain deterministic.
"""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

try:
    from motor.motor_asyncio import AsyncIOMotorClient
except ImportError:  # pragma: no cover
    AsyncIOMotorClient = None

from app.config import settings


class MongoAuditService:
    """Stores unstructured bid audit trails and 3rd-party webhook payloads."""

    def __init__(self) -> None:
        self._client: Optional[Any] = None
        self._db: Optional[Any] = None
        self._connected: bool = False
        self._memory_bid_events: List[Dict[str, Any]] = []
        self._memory_webhook_logs: List[Dict[str, Any]] = []

    async def connect(self) -> None:
        if AsyncIOMotorClient is None:
            self._connected = False
            return
        try:
            self._client = AsyncIOMotorClient(
                settings.MONGODB_URI,
                serverSelectionTimeoutMS=1000,
            )
            await self._client.admin.command("ping")
            self._db = self._client[settings.MONGODB_DB]
            self._connected = True
        except Exception:
            self._client = None
            self._db = None
            self._connected = False

    async def close(self) -> None:
        if self._client is not None:
            self._client.close()
        self._client = None
        self._db = None
        self._connected = False

    async def record_bid_event(self, event: Dict[str, Any]) -> Dict[str, Any]:
        doc = {
            **event,
            "recorded_at": datetime.now(timezone.utc).isoformat(),
            "storage_backend": "mongodb" if self._connected else "memory_fallback",
        }
        if self._connected and self._db is not None:
            await self._db["bid_events"].insert_one(dict(doc))
        else:
            self._memory_bid_events.append(doc)
        return doc

    async def record_webhook_log(self, log_entry: Dict[str, Any]) -> Dict[str, Any]:
        doc = {
            **log_entry,
            "received_at": datetime.now(timezone.utc).isoformat(),
            "storage_backend": "mongodb" if self._connected else "memory_fallback",
        }
        if self._connected and self._db is not None:
            await self._db["webhook_logs"].insert_one(dict(doc))
        else:
            self._memory_webhook_logs.append(doc)
        return doc

    async def get_bid_events(self, auction_id: str, limit: int = 50) -> List[Dict[str, Any]]:
        if self._connected and self._db is not None:
            cursor = (
                self._db["bid_events"]
                .find({"auction_id": auction_id}, {"_id": 0})
                .sort("recorded_at", -1)
                .limit(limit)
            )
            return await cursor.to_list(length=limit)
        matches = [e for e in self._memory_bid_events if e.get("auction_id") == auction_id]
        return list(reversed(matches[-limit:]))

    async def get_webhook_logs(self, limit: int = 50) -> List[Dict[str, Any]]:
        if self._connected and self._db is not None:
            cursor = (
                self._db["webhook_logs"]
                .find({}, {"_id": 0})
                .sort("received_at", -1)
                .limit(limit)
            )
            return await cursor.to_list(length=limit)
        return list(reversed(self._memory_webhook_logs[-limit:]))


mongo_audit_service = MongoAuditService()
