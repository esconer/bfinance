"""
Options chain and derivatives data models matching yfinance.
"""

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
