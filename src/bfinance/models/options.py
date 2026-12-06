"""
Options chain and derivatives data models matching yfinance.
"""

from __future__ import annotations

from datetime import date, datetime
from typing import NamedTuple

import pandas as pd
from pydantic import BaseModel


class OptionContract(BaseModel):
    """Single call/put option contract record."""

    contractSymbol: str
    strike: float
    lastPrice: float
    bid: float | None = None
    ask: float | None = None
    change: float | None = None
    percentChange: float | None = None
    volume: int | None = None
    openInterest: int | None = None
    impliedVolatility: float | None = None
    inTheMoney: bool | None = None
    contractSize: str = "REGULAR"
    currency: str = "INR"


class OptionChain(NamedTuple):
    """Option chain container matching yfinance OptionChain (calls, puts)."""

    calls: pd.DataFrame
    puts: pd.DataFrame

    def with_greeks(
        self,
        spot: float,
        *,
        risk_free_rate: float = 0.065,
        time_to_expiry: float | None = None,
        expiry: str | date | datetime | None = None,
        as_of: str | date | datetime | None = None,
        dividend_yield: float = 0.0,
        recompute_iv: bool = False,
    ) -> OptionChain:
        """Return a copy of this chain with pure-Python Black-Scholes IV and Greeks."""
        from bfinance.analytics.options import enrich_option_chain_greeks

        calls = enrich_option_chain_greeks(
            self.calls,
            spot=spot,
            risk_free_rate=risk_free_rate,
            time_to_expiry=time_to_expiry,
            option_type="call",
            expiry=expiry,
            as_of=as_of,
            dividend_yield=dividend_yield,
            recompute_iv=recompute_iv,
        )
        puts = enrich_option_chain_greeks(
            self.puts,
            spot=spot,
            risk_free_rate=risk_free_rate,
            time_to_expiry=time_to_expiry,
            option_type="put",
            expiry=expiry,
            as_of=as_of,
            dividend_yield=dividend_yield,
            recompute_iv=recompute_iv,
        )
        return OptionChain(calls=calls, puts=puts)
