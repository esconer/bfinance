"""
Quantitative Indian market microstructure, liquidity risk, and AI context analytics for bfinance.

All analytics obey the strict honesty contract: unmeasured inputs stay ``None`` with explicit
omission reasons rather than defaulting to ``0.0``.
"""

from .microstructure import (
    build_ai_context_india,
    compute_amihud_illiquidity,
    compute_days_to_liquidate,
    compute_delivery_anomalies_from_frames,
    compute_portfolio_liquidity_limits,
)

__all__ = [
    "compute_amihud_illiquidity",
    "compute_days_to_liquidate",
    "compute_delivery_anomalies_from_frames",
    "compute_portfolio_liquidity_limits",
    "build_ai_context_india",
]
