"""
Auction Clearing & Reserve-Price Optimization Service.
- Linear Programming (scipy.optimize.linprog, method="highs"): Multi-lot bid allocation under bidder budget caps.
- Nonlinear Optimization (scipy.optimize.minimize, method="SLSQP"): Dynamic reserve-price yield maximization.
"""

from typing import Any, Dict, List
import numpy as np
from scipy.optimize import linprog, minimize


def solve_multi_lot_allocation(
    bids: List[List[float]],
    bidder_budgets: List[float],
) -> Dict[str, Any]:
    """
    Solve the multi-lot bid allocation LP using HiGHS:
        max  sum_{i,j} b_{ij} * x_{ij}
        s.t. sum_i x_{ij} <= 1              (each lot allocated at most once)
             sum_j b_{ij} * x_{ij} <= B_i   (bidder i budget cap)
             0 <= x_{ij} <= 1
    """
    bid_matrix = np.asarray(bids, dtype=float)
    budgets = np.asarray(bidder_budgets, dtype=float)

    num_bidders, num_lots = bid_matrix.shape
    num_vars = num_bidders * num_lots

    # linprog minimizes c^T x, so negate bids to maximize total revenue
    c = -bid_matrix.flatten()

    a_ub_rows: List[np.ndarray] = []
    b_ub: List[float] = []

    # 1. Lot supply constraints: sum_i x_{ij} <= 1 for each lot j
    for j in range(num_lots):
        row = np.zeros(num_vars, dtype=float)
        for i in range(num_bidders):
            row[i * num_lots + j] = 1.0
        a_ub_rows.append(row)
        b_ub.append(1.0)

    # 2. Bidder budget constraints: sum_j b_{ij} * x_{ij} <= B_i for each bidder i
    for i in range(num_bidders):
        row = np.zeros(num_vars, dtype=float)
        for j in range(num_lots):
            row[i * num_lots + j] = bid_matrix[i, j]
        a_ub_rows.append(row)
        b_ub.append(float(budgets[i]))

    a_ub = np.vstack(a_ub_rows)
    b_ub_arr = np.asarray(b_ub, dtype=float)
    bounds = [(0.0, 1.0) for _ in range(num_vars)]

    res = linprog(c, A_ub=a_ub, b_ub=b_ub_arr, bounds=bounds, method="highs")

    if not res.success or res.x is None:
        return {
            "success": False,
            "status": int(res.status),
            "message": str(res.message),
            "max_revenue": 0.0,
            "allocations": [[0.0] * num_lots for _ in range(num_bidders)],
            "lot_utilization": [0.0] * num_lots,
            "bidder_spend": [0.0] * num_bidders,
        }

    alloc = np.clip(res.x.reshape((num_bidders, num_lots)), 0.0, 1.0)
    lot_util = alloc.sum(axis=0)
    bidder_spend = (alloc * bid_matrix).sum(axis=1)
    max_revenue = float((alloc * bid_matrix).sum())

    return {
        "success": True,
        "status": int(res.status),
        "message": str(res.message),
        "max_revenue": round(max_revenue, 6),
        "allocations": [[round(float(val), 6) for val in row] for row in alloc],
        "lot_utilization": [round(float(val), 6) for val in lot_util],
        "bidder_spend": [round(float(val), 6) for val in bidder_spend],
    }


def solve_dynamic_reserve_price(
    base_price: float,
    cost: float,
    elasticity: float,
    min_reserve: float,
    max_reserve: float,
) -> Dict[str, Any]:
    """
    Solve the nonlinear reserve-price optimization problem using SLSQP:
        p(r) = exp(-k * (r - r_0))
        max_{r in [r_min, r_max]} (r - c) * p(r)
    """

    def neg_expected_yield(params: np.ndarray) -> float:
        r = float(params[0])
        prob = float(np.exp(-elasticity * (r - base_price)))
        return -((r - cost) * prob)

    x0 = np.array([min(max(base_price, min_reserve), max_reserve)], dtype=float)
    res = minimize(
        neg_expected_yield,
        x0=x0,
        method="SLSQP",
        bounds=[(min_reserve, max_reserve)],
    )

    optimal_r = float(np.clip(res.x[0], min_reserve, max_reserve))
    expected_prob = float(np.exp(-elasticity * (optimal_r - base_price)))
    expected_yield = float((optimal_r - cost) * expected_prob)

    return {
        "success": bool(res.success),
        "message": str(res.message),
        "optimal_reserve": round(optimal_r, 6),
        "expected_conversion_prob": round(expected_prob, 6),
        "expected_yield": round(expected_yield, 6),
    }
