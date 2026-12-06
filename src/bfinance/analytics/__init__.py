"""
Quantitative Indian market microstructure, liquidity risk, options Greeks/IV, and AI context analytics for bfinance.

All analytics obey the strict honesty contract: unmeasured inputs stay ``None`` or ``NaN``
with explicit omission reasons rather than defaulting to ``0.0``.
"""

from .microstructure import (
    build_ai_context_india,
    compute_amihud_illiquidity,
    compute_days_to_liquidate,
    compute_delivery_anomalies_from_frames,
    compute_portfolio_liquidity_limits,
)
from .options import (
    bs_greeks,
    bs_price,
    enrich_option_chain_greeks,
    implied_volatility,
)

__all__ = [
    "bs_greeks",
    "bs_price",
    "build_ai_context_india",
    "compute_amihud_illiquidity",
    "compute_days_to_liquidate",
    "compute_delivery_anomalies_from_frames",
    "compute_portfolio_liquidity_limits",
    "enrich_option_chain_greeks",
    "implied_volatility",
]
