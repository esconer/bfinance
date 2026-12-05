"""
Company profile, fundamental ratios, qualitative insights, and concall data models.
"""


import pandas as pd
from pydantic import BaseModel, Field

from .statements import FinancialStatement


class TopRatios(BaseModel):
    """Snapshot of primary fundamental valuation & quality ratios."""
    market_cap: float | None = Field(None, description="Market Capitalization in ₹ Cr")
    current_price: float | None = Field(None, description="Current Market Price (CMP) in ₹")
    high_52w: float | None = Field(None, description="52-Week High in ₹")
    low_52w: float | None = Field(None, description="52-Week Low in ₹")
    stock_pe: float | None = Field(None, description="Price to Earnings (TTM P/E)")
    book_value: float | None = Field(None, description="Book Value per Share in ₹")
    dividend_yield: float | None = Field(None, description="Dividend Yield %")
    roce: float | None = Field(None, description="Return on Capital Employed (ROCE %)")
    roe: float | None = Field(None, description="Return on Equity (ROE %)")
    face_value: float | None = Field(None, description="Face Value in ₹")
    debt_to_equity: float | None = Field(None, description="Debt to Equity Ratio")
    peg_ratio: float | None = Field(None, description="PEG Ratio")
    price_to_book: float | None = Field(None, description="Price to Book (P/B)")
    eps_ttm: float | None = Field(None, description="Trailing EPS in ₹")
    promoter_holding: float | None = Field(None, description="Promoter Holding %")
    promoter_pledged: float | None = Field(None, description="Promoter Pledged %")
    free_cash_flow_3y: float | None = Field(None, description="3-Year Free Cash Flow in ₹ Cr")
    custom_ratios: dict[str, float | None] = Field(default_factory=dict)


class AnalysisInsights(BaseModel):
    """Automated qualitative insights (Pros and Cons)."""
    pros: list[str] = Field(default_factory=list)
    cons: list[str] = Field(default_factory=list)


class Concall(BaseModel):
    """Conference call transcript, audio recording, and investor presentation."""
    date: str
    quarter: str | None = None
    title: str
    transcript_url: str | None = None
    audio_url: str | None = None
    presentation_url: str | None = None


class PeerStock(BaseModel):
    """Industry peer comparison item."""
    rank: int
    name: str
    symbol: str | None = None
    cmp: float | None = None
    pe: float | None = None
    market_cap_cr: float | None = None
    dividend_yield: float | None = None
    net_profit_qtr: float | None = None
    qtr_profit_var: float | None = None
    sales_qtr: float | None = None
    qtr_sales_var: float | None = None
    roce: float | None = None


class CompanyProfile(BaseModel):
    """Complete company profile encapsulating all fundamental, qualitative, and sector data."""
    symbol: str
    company_id: int
    name: str
    about: str = ""
    website: str | None = None
    bse_code: str | None = None
    nse_symbol: str | None = None
    is_consolidated: bool = True
    url: str = ""
    sector: str | None = None
    industry_group: str | None = None
    industry: str | None = None
    sub_industry: str | None = None
    indices: list[str] = Field(default_factory=list)
    ratios: TopRatios = Field(default_factory=TopRatios)
    analysis: AnalysisInsights = Field(default_factory=AnalysisInsights)
    cagrs: dict[str, dict[str, str]] = Field(default_factory=dict)
    quarters: FinancialStatement = Field(default_factory=FinancialStatement)
    profit_loss: FinancialStatement = Field(default_factory=FinancialStatement)
    balance_sheet: FinancialStatement = Field(default_factory=FinancialStatement)
    cash_flow: FinancialStatement = Field(default_factory=FinancialStatement)
    ratios_history: FinancialStatement = Field(default_factory=FinancialStatement)
    shareholding: FinancialStatement = Field(default_factory=FinancialStatement)
    shareholding_yearly: FinancialStatement = Field(default_factory=FinancialStatement)
    peers: list[PeerStock] = Field(default_factory=list)
    concalls: list[Concall] = Field(default_factory=list)
    annual_reports: list[dict[str, str]] = Field(default_factory=list)
    credit_ratings: list[dict[str, str]] = Field(default_factory=list)
    announcements: list[dict[str, str]] = Field(default_factory=list)
    # Provenance of this payload, in the same vocabulary every screener frame publishes under
    # ``attrs["bfinance_cache_status"]``: "hit" when ``get_company_profile`` served this object
    # from the cache, "miss" when the call that produced it fetched the page. None means nobody
    # measured -- a parser, a stub, a hand-built profile.
    #
    # ``exclude=True`` is load-bearing, not cosmetic. ``get_company_profile`` caches
    # ``profile.model_dump()`` and ``SQLiteCache.set`` stores ``json.dumps`` of exactly that dict,
    # so a field that appeared in the dump would silently change the shape of every profile row
    # written from now on -- a cache-format change smuggled in beside a status field, and one
    # that would leave this status sitting inside the payload it describes. Excluded, the value
    # travels with the object and not with its serialised form: a stored row still validates
    # (the field defaults to None) and the client stamps the real lookup result over it.
    cache_status: str | None = Field(
        None, exclude=True, description="'hit' when served from cache, 'miss' when fetched"
    )

    def peers_dataframe(self) -> pd.DataFrame:
        """Return peers table as a pandas DataFrame."""
        if not self.peers:
            return pd.DataFrame()
        return pd.DataFrame([
            p.model_dump() if hasattr(p, "model_dump") else dict(p)
            for p in self.peers
        ])

    def concalls_dataframe(self) -> pd.DataFrame:
        """Return concall records as a pandas DataFrame."""
        if not self.concalls:
            return pd.DataFrame()
        return pd.DataFrame([
            c.model_dump() if hasattr(c, "model_dump") else dict(c)
            for c in self.concalls
        ])
