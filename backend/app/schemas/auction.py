from pydantic import BaseModel, Field
from typing import Optional, Dict, Any
from datetime import datetime

class AuctionBase(BaseModel):
    title: str = Field(..., min_length=3, max_length=255, json_schema_extra={"example": "iPhone 16 Pro Max 256GB"})
    description: str = Field(default="", json_schema_extra={"example": "Factory sealed, verified IMEI"})
    category: str = Field(..., json_schema_extra={"example": "Electronics"})
    starting_price: float = Field(..., gt=0, json_schema_extra={"example": 85000.0})
    reserve_price: Optional[float] = Field(default=None, gt=0, json_schema_extra={"example": 92000.0})
    min_increment: float = Field(default=1000.0, gt=0, json_schema_extra={"example": 1000.0})
    min_escrow_required: float = Field(default=5000.0, ge=0, json_schema_extra={"example": 5000.0})
    soft_close_window_seconds: int = Field(default=15, ge=5)
    extension_seconds: int = Field(default=30, ge=10)
    image_url: Optional[str] = None
    item_condition: str = Field(default="Like New")
    item_specs: Dict[str, Any] = Field(default_factory=dict)
    platform_fee_pct: float = Field(default=3.0, ge=0, le=25.0)
    shipping_fee: float = Field(default=199.0, ge=0)

class AuctionCreate(AuctionBase):
    id: Optional[str] = None
    duration_minutes: int = Field(default=60, ge=1, le=20160)
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None

class AuctionResponse(AuctionBase):
    id: str
    reserve_price: float
    current_price: float
    highest_bidder_id: Optional[str] = None
    highest_bidder_name: Optional[str] = None
    seller_id: Optional[str] = None
    seller_name: Optional[str] = None
    bid_count: int = 0
    sequence_id: int = 0
    status: str
    start_time: Optional[datetime] = None
    end_time: Optional[datetime] = None
    start_time_ms: Optional[int] = None
    end_time_ms: Optional[int] = None
    starts_in_seconds: Optional[float] = None
    remaining_seconds: Optional[float] = None
    reserve_met: bool = False
    active_room_clients: int = 0
    order_id: Optional[str] = None
    order_status: Optional[str] = None
    created_at: Optional[datetime] = None

class AuctionSyncRequest(BaseModel):
    auction_id: str
