"""
Auction Clearing & Reserve-Price Optimization Router.
- POST /api/v1/auctions/optimize-allocation: LP multi-lot bid allocation (HiGHS)
- POST /api/v1/auctions/optimize-reserve: NLP dynamic reserve-price optimizer (SLSQP)
"""

from typing import Any, Dict, List, Optional
from fastapi import APIRouter
from pydantic import BaseModel, Field, model_validator

from app.services.optimization import optimize_multi_lot_allocation, optimize_reserve_price

router = APIRouter(prefix="/api/v1/auctions", tags=["Auction Optimization (LP / NLP)"])


class OptimizeAllocationRequest(BaseModel):
    bids_matrix: List[List[float]] = Field(..., min_length=1)
    bidder_budgets: List[float] = Field(..., min_length=1)
    bidder_names: Optional[List[str]] = None
    lot_names: Optional[List[str]] = None

    @model_validator(mode="after")
    def validate_dimensions(self) -> "OptimizeAllocationRequest":
        if len(self.bids_matrix) != len(self.bidder_budgets):
            raise ValueError("bids_matrix row count must match bidder_budgets length")
        n_lots = len(self.bids_matrix[0])
        if n_lots == 0:
            raise ValueError("Each bidder row must contain at least one lot bid")
        for row in self.bids_matrix:
            if len(row) != n_lots:
                raise ValueError("All rows in bids_matrix must have equal length")
            if any(b < 0 for b in row):
                raise ValueError("Bid amounts must be non-negative")
        if any(b < 0 for b in self.bidder_budgets):
            raise ValueError("Bidder budgets must be non-negative")
        return self


class OptimizeReserveRequest(BaseModel):
    base_price: float = Field(..., gt=0)
    cost_basis: float = Field(..., ge=0)
    elasticity_k: float = Field(..., gt=0)
    min_reserve: float = Field(..., gt=0)
    max_reserve: float = Field(..., gt=0)

    @model_validator(mode="after")
    def validate_bounds(self) -> "OptimizeReserveRequest":
        if self.min_reserve >= self.max_reserve:
            raise ValueError("min_reserve must be strictly less than max_reserve")
        if self.cost_basis >= self.max_reserve:
            raise ValueError("cost_basis must be less than max_reserve")
        return self


@router.post("/optimize-allocation")
async def optimize_allocation_endpoint(req: OptimizeAllocationRequest) -> Dict[str, Any]:
    return optimize_multi_lot_allocation(
        bids_matrix=req.bids_matrix,
        bidder_budgets=req.bidder_budgets,
        bidder_names=req.bidder_names,
        lot_names=req.lot_names,
    )


@router.post("/optimize-reserve")
async def optimize_reserve_endpoint(req: OptimizeReserveRequest) -> Dict[str, Any]:
    return optimize_reserve_price(
        base_price=req.base_price,
        cost_basis=req.cost_basis,
        elasticity_k=req.elasticity_k,
        min_reserve=req.min_reserve,
        max_reserve=req.max_reserve,
    )
