"""
Automated Tests for SciPy Linear Programming (Multi-Lot Allocation)
and Nonlinear Optimization (Dynamic Reserve-Price) Solvers.
"""

import math
import pytest
from httpx import ASGITransport, AsyncClient

from app.main import app
from app.services.optimization import optimize_multi_lot_allocation, optimize_reserve_price


def test_lp_multi_lot_allocation_enforces_budget_and_supply():
    # 2 bidders, 2 lots
    # Bidder 0 bids [100, 80] with tight budget 110 (cannot win both at full price)
    # Bidder 1 bids [60, 75] with budget 200
    result = optimize_multi_lot_allocation(
        bids_matrix=[[100.0, 80.0], [60.0, 75.0]],
        bidder_budgets=[110.0, 200.0],
        bidder_names=["Alice", "Bob"],
        lot_names=["Rolex", "Leica"],
    )
    assert result["success"] is True
    # Optimal: Alice wins Rolex (100, spend 100 <= 110) + Bob wins Leica (75) + Alice can't fractionally win Leica?
    # Actually Alice can take 10/80 = 0.125 of Leica (10) vs Bob taking 1.0 of Leica (75); wait:
    # Lot supply sums <= 1.0, so giving 100% of Leica to Bob gives 75, whereas giving 12.5% to Alice & 87.5% to Bob gives 10 + 65.625 = 75.625!
    # Regardless, verify exact budget caps and lot supply invariants:
    assert result["bidder_spend"][0] <= 110.0 + 1e-6
    assert result["bidder_spend"][1] <= 200.0 + 1e-6
    assert result["total_revenue"] >= 175.0

    lot_totals = {}
    for alloc in result["allocations"]:
        lot_totals[alloc["lot"]] = lot_totals.get(alloc["lot"], 0.0) + alloc["allocation_fraction"]
    for total in lot_totals.values():
        assert total <= 1.0 + 1e-6


def test_nlp_reserve_price_optimizer_converges_to_optimal_yield():
    # For p(r) = exp(-k*(r - r0)) and r > r0, d/dr[(r - c)*exp(-k*(r - r0))] = 0 => r* = c + 1/k
    # With c=100, k=0.02 => analytical interior optimum r* = 100 + 50 = 150
    result = optimize_reserve_price(
        base_price=120.0,
        cost_basis=100.0,
        elasticity_k=0.02,
        min_reserve=110.0,
        max_reserve=250.0,
    )
    assert result["success"] is True
    assert 110.0 <= result["optimal_reserve_price"] <= 250.0
    assert math.isclose(result["optimal_reserve_price"], 150.0, rel_tol=1e-2)
    assert result["expected_clearing_revenue"] > 0.0


@pytest.mark.asyncio
async def test_optimization_endpoints_and_422_validation():
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://test") as client:
        lp_ok = await client.post(
            "/api/v1/auctions/optimize-allocation",
            json={
                "bids_matrix": [[500.0, 200.0], [300.0, 400.0]],
                "bidder_budgets": [600.0, 500.0],
            },
        )
        assert lp_ok.status_code == 200
        assert lp_ok.json()["total_revenue"] == 900.0

        nlp_ok = await client.post(
            "/api/v1/auctions/optimize-reserve",
            json={
                "base_price": 120.0,
                "cost_basis": 100.0,
                "elasticity_k": 0.02,
                "min_reserve": 110.0,
                "max_reserve": 250.0,
            },
        )
        assert nlp_ok.status_code == 200
        assert nlp_ok.json()["success"] is True

        # Invalid budget length -> 422
        lp_bad = await client.post(
            "/api/v1/auctions/optimize-allocation",
            json={"bids_matrix": [[100.0]], "bidder_budgets": [100.0, 200.0]},
        )
        assert lp_bad.status_code == 422

        # Invalid reserve bounds (min >= max) -> 422
        nlp_bad = await client.post(
            "/api/v1/auctions/optimize-reserve",
            json={
                "base_price": 120.0,
                "cost_basis": 100.0,
                "elasticity_k": 0.02,
                "min_reserve": 300.0,
                "max_reserve": 250.0,
            },
        )
        assert nlp_bad.status_code == 422
