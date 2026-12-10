import pytest
from fastapi.testclient import TestClient

from app.main import app


client = TestClient(app)


def test_optimize_allocation_lp_constraints_and_objective():
    # Bidder 0 bids [100, 50] with budget 100
    # Bidder 1 bids [60, 80] with budget 80
    # Optimal allocation: Bidder 0 -> Lot 0 (100), Bidder 1 -> Lot 1 (80) => total 180
    payload = {
        "bids": [
            [100.0, 50.0],
            [60.0, 80.0],
        ],
        "bidder_budgets": [100.0, 80.0],
    }
    resp = client.post("/api/v1/auctions/optimize-allocation", json=payload)
    assert resp.status_code == 200
    data = resp.json()

    assert data["success"] is True
    assert data["max_revenue"] == pytest.approx(180.0, rel=1e-4)

    # Lot-capacity constraints: sum_i x_{ij} <= 1
    for util in data["lot_utilization"]:
        assert util <= 1.0 + 1e-6

    # Budget-cap enforcement: sum_j b_{ij} x_{ij} <= B_i
    for spend, cap in zip(data["bidder_spend"], payload["bidder_budgets"]):
        assert spend <= cap + 1e-6


def test_optimize_reserve_nlp_convergence_and_bounds():
    # Analytical unconstrained optimum for (r - c) * exp(-k*(r - r0)) is r* = c + 1/k
    # With c=50, k=0.02 => r* = 50 + 50 = 100 (within [60, 150])
    payload = {
        "base_price": 80.0,
        "cost": 50.0,
        "elasticity": 0.02,
        "min_reserve": 60.0,
        "max_reserve": 150.0,
    }
    resp = client.post("/api/v1/auctions/optimize-reserve", json=payload)
    assert resp.status_code == 200
    data = resp.json()

    assert data["success"] is True
    assert payload["min_reserve"] <= data["optimal_reserve"] <= payload["max_reserve"]
    assert data["optimal_reserve"] == pytest.approx(100.0, rel=1e-3)
    assert data["expected_yield"] > 0


def test_optimization_validation_returns_422():
    # Mismatched bidder_budgets length
    bad_lp = {
        "bids": [[100.0, 50.0]],
        "bidder_budgets": [100.0, 200.0],
    }
    assert client.post("/api/v1/auctions/optimize-allocation", json=bad_lp).status_code == 422

    # min_reserve >= max_reserve and negative elasticity
    bad_nlp = {
        "base_price": 80.0,
        "cost": 50.0,
        "elasticity": -0.02,
        "min_reserve": 150.0,
        "max_reserve": 100.0,
    }
    assert client.post("/api/v1/auctions/optimize-reserve", json=bad_nlp).status_code == 422
