"""
Auction Clearing & Dynamic Reserve-Price Optimization Service.
Uses SciPy HiGHS Linear Programming for multi-lot bid allocation
and SLSQP Nonlinear Optimization for elasticity-based reserve pricing.
"""

import math
from typing import Any, Dict, List, Optional
import numpy as np
from scipy.optimize import linprog, minimize


def optimize_multi_lot_allocation(
    bids_matrix: List[List[float]],
    bidder_budgets: List[float],
    bidder_names: Optional[List[str]] = None,
    lot_names: Optional[List[str]] = None,
) -> Dict[str, Any]:
    """
    Solves the multi-lot auction clearing Linear Program:
        max  sum_{i,j} b_{ij} * x_{ij}
        s.t. sum_i x_{ij} <= 1          (lot supply constraint)
             sum_j b_{ij} * x_{ij} <= B_i  (bidder budget cap)
             0 <= x_{ij} <= 1
    """
    bids = np.asarray(bids_matrix, dtype=float)
    budgets = np.asarray(bidder_budgets, dtype=float)
    n_bidders, n_lots = bids.shape
    n_vars = n_bidders * n_lots

    # Objective: minimize -sum(b_ij * x_ij)
    c = -bids.ravel()

    A_ub = []
    b_ub = []

    # Lot supply constraints: for each lot j, sum_i x_{i,j} <= 1
    for j in range(n_lots):
        row = np.zeros(n_vars, dtype=float)
        for i in range(n_bidders):
            row[i * n_lots + j] = 1.0
        A_ub.append(row)
        b_ub.append(1.0)

    # Bidder budget constraints: for each bidder i, sum_j b_{i,j} * x_{i,j} <= B_i
    for i in range(n_bidders):
        row = np.zeros(n_vars, dtype=float)
        for j in range(n_lots):
            row[i * n_lots + j] = bids[i, j]
        A_ub.append(row)
        b_ub.append(budgets[i])

    bounds = [(0.0, 1.0)] * n_vars
    res = linprog(
        c=c,
        A_ub=np.asarray(A_ub, dtype=float),
        b_ub=np.asarray(b_ub, dtype=float),
        bounds=bounds,
        method="highs",
    )

    if not res.success:
        raise ValueError(f"LP solver failed to converge: {res.message}")

    x = res.x.reshape((n_bidders, n_lots))
    allocations: List[Dict[str, Any]] = []
    for i in range(n_bidders):
        b_name = bidder_names[i] if bidder_names and i < len(bidder_names) else f"bidder_{i + 1}"
        for j in range(n_lots):
            fraction = round(float(x[i, j]), 6)
            if fraction > 1e-6:
                l_name = lot_names[j] if lot_names and j < len(lot_names) else f"lot_{j + 1}"
                allocations.append({
                    "bidder": b_name,
                    "lot": l_name,
                    "allocation_fraction": fraction,
                    "bid_amount": float(bids[i, j]),
                    "allocated_revenue": round(float(bids[i, j] * x[i, j]), 4),
                })

    bidder_spend = [
        round(float(np.sum(bids[i, :] * x[i, :])), 4) for i in range(n_bidders)
    ]

    return {
        "solver": "scipy.optimize.linprog (HiGHS)",
        "success": bool(res.success),
        "total_revenue": round(float(-res.fun), 4),
        "allocations": allocations,
        "bidder_spend": bidder_spend,
    }


def optimize_reserve_price(
    base_price: float,
    cost_basis: float,
    elasticity_k: float,
    min_reserve: float,
    max_reserve: float,
) -> Dict[str, Any]:
    """
    Solves the nonlinear expected-revenue maximization problem using SLSQP:
        max_{r}  (r - cost_basis) * exp(-k * max(0, r - base_price))
        s.t.     min_reserve <= r <= max_reserve
    """
    def conversion_prob(r: float) -> float:
        delta = r - base_price
        return 1.0 if delta <= 0.0 else math.exp(-elasticity_k * delta)

    def neg_expected_revenue(params: np.ndarray) -> float:
        r = float(params[0])
        return -((r - cost_basis) * conversion_prob(r))

    x0 = np.array([min(max(base_price, min_reserve), max_reserve)], dtype=float)
    res = minimize(
        neg_expected_revenue,
        x0=x0,
        method="SLSQP",
        bounds=[(min_reserve, max_reserve)],
    )

    if not res.success:
        raise ValueError(f"NLP solver failed to converge: {res.message}")

    opt_r = round(float(res.x[0]), 4)
    prob = round(conversion_prob(opt_r), 6)
    expected_rev = round(float(-res.fun), 4)

    return {
        "solver": "scipy.optimize.minimize (SLSQP)",
        "success": bool(res.success),
        "optimal_reserve_price": opt_r,
        "conversion_probability": prob,
        "expected_clearing_revenue": expected_rev,
    }
