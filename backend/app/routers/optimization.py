"""
Auction Clearing & Reserve-Price Optimization Router.
- POST /api/v1/auctions/optimize-allocation: LP multi-lot bid allocation (HiGHS)
- POST /api/v1/auctions/optimize-reserve:    NLP dynamic reserve-price optimizer (SLSQP)
"""

from typing import List
from fastapi import APIRouter
from pydantic import BaseModel, Field, model_validator

from app.services.optimization import (
    solve_dynamic_reserve_price,
    solve_multi_lot_allocation,
)

router = APIRouter(prefix="/api/v1/auctions", tags=["Optimization"])


class AllocationOptimizationRequest(BaseModel):
    bids: List[List[float]] = Field(..., min_length=1)
    bidder_budgets: List[float] = Field(..., min_length=1)

    @model_validator(mode="after")
    def validate_matrix_and_budgets(self) -> "AllocationOptimizationRequest":
        if len(self.bids) != len(self.bidder_budgets):
            raise ValueError("bidder_budgets length must match number of rows in bids")
        num_lots = len(self.bids[0])
        if num_lots == 0:
            raise ValueError("bids matrix must have at least one lot column")
        for row in self.bids:
            if len(row) != num_lots:
                raise ValueError("all rows in bids matrix must have the same length")
            if any(val < 0 for val in row):
                raise ValueError("bid values must be non-negative")
        if any(b < 0 for b in self.bidder_budgets):
            raise ValueError("bidder_budgets must be non-negative")
        return self


class ReserveOptimizationRequest(BaseModel):
    base_price: float = Field(..., ge=0)
    cost: float = Field(default=0.0, ge=0)
    elasticity: float = Field(..., gt=0)
    min_reserve: float = Field(..., ge=0)
    max_reserve: float = Field(..., gt=0)

    @model_validator(mode="after")
    def validate_bounds(self) -> "ReserveOptimizationRequest":
        if self.min_reserve >= self.max_reserve:
            raise ValueError("min_reserve must be strictly less than max_reserve")
        return self


@router.post("/optimize-allocation")
async def optimize_allocation(payload: AllocationOptimizationRequest):
    return solve_multi_lot_allocation(
        bids=payload.bids,
        bidder_budgets=payload.bidder_budgets,
    )


@router.post("/optimize-reserve")
async def optimize_reserve(payload: ReserveOptimizationRequest):
    return solve_dynamic_reserve_price(
        base_price=payload.base_price,
        cost=payload.cost,
        elasticity=payload.elasticity,
        min_reserve=payload.min_reserve,
        max_reserve=payload.max_reserve,
    )
