from pydantic import BaseModel, Field
from typing import Optional, Literal

UserRole = Literal["BUYER", "SELLER", "BOTH"]

class UserRegister(BaseModel):
    username: str = Field(..., min_length=3, max_length=64, pattern=r"^[a-zA-Z0-9_.-]+$")
    email: str = Field(..., min_length=5, max_length=255, pattern=r"^[^@\s]+@[^@\s]+\.[^@\s]+$")
    password: str = Field(..., min_length=8, max_length=128)
    full_name: str = Field(..., min_length=2, max_length=128)
    role: UserRole = Field(default="BOTH")
    phone: str = Field(..., min_length=7, max_length=32)
    address: Optional[str] = Field(default="", max_length=255)
    city: Optional[str] = Field(default="", max_length=64)
    id_last4: Optional[str] = Field(default=None, pattern=r"^\d{4}$")
    initial_escrow_deposit: float = Field(default=100000.0, ge=0, le=10000000.0)

class UserLogin(BaseModel):
    username: str = Field(..., json_schema_extra={"example": "apex_collector"})
    password: str = Field(..., json_schema_extra={"example": "password123"})

class TokenResponse(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user_id: str
    username: str
    full_name: str
    tier: str
    kyc_status: str
    role: str = "BOTH"
    phone: Optional[str] = None
    city: Optional[str] = None
    id_doc_masked: Optional[str] = None

class UserProfile(BaseModel):
    id: str
    username: str
    email: str
    full_name: str
    role: str = "BOTH"
    phone: Optional[str] = None
    address: Optional[str] = None
    city: Optional[str] = None
    id_doc_masked: Optional[str] = None
    kyc_status: str
    tier: str
    total_balance: float
    locked_collateral: float
    available_balance: float

class GatePassRequest(BaseModel):
    auction_id: str
    required_collateral: float

class GatePassResponse(BaseModel):
    cleared: bool
    gate_token: str
    auction_id: str
    user_id: str
    username: str
    tier: str
    available_collateral: float
    message: str
