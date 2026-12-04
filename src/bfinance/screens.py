"""
Quantitative stock screening engine inspired by Screener.in's popular screens and custom query builder.
Supports pre-built institutional strategies: Coffee Can, Magic Formula, Debt-Free Compounders, High Dividend, Undervalued Growth.

Unit contract: the authoritative statement of the unit of every `info` key lives in
`bfinance.market.quotes.INFO_VALUE_UNITS`. Read it there, not here. Summary of the
keys these screens touch:

- ROCE_% is raw percent (e.g. 20.0 means 20%) -- `returnOnCapitalEmployed` is unconverted
  on purpose; the gates below compare it against percent thresholds.
- ROE_%/DivYield_% are percent; info holds decimals (0.15 -> 15.0).
- None stays None; missing thresholds fail (0.0 in filters).
"""

from typing import Any, Callable, Dict, List, Optional
import logging
import pandas as pd

from bfinance.ticker import Ticker
from bfinance.utils.symbols import normalize_symbol


logger = logging.getLogger(__name__)

_SCREEN_OUT_COLS = [
    "Symbol", "Name", "Price", "MarketCap_Cr", "PE",
    "ROCE_%", "ROE_%", "DivYield_%", "BookValue",
]

# Lake market_screener_latest.parquet column aliases (named constants for AST probe hygiene)
_LAKE_COL_CANDIDATES: Dict[str, tuple[str, ...]] = {
    "Symbol": ("Symbol", "symbol"),
    "Name": ("CompanyName", "Name", "company_name"),
    "Price": ("Close", "Price", "CMP", "LastPrice"),
    "MarketCap_Cr": ("MarketCap_Cr", "MarketCapCr", "MarketCap"),
    "PE": ("PE", "TrailingPE", "StockPE"),
    "ROCE_%": ("ROCE_Pct", "ROCE", "ROCE_%"),
    "ROE_%": ("ROE_Pct", "ROE", "ROE_%"),
    "DivYield_%": ("DivYield_Pct", "DivYield", "DividendYield_Pct", "DivYield_%"),
    "BookValue": ("BookValuePerShare", "BookValue", "BVPS"),
    "BookValue_Cr": ("BookValue_Cr", "BookValueCr"),
    "TotalShares": ("TotalShares", "SharesOutstanding"),
    "DE": ("DebtToEquity", "DE", "Debt_Equity"),
    "SalesCAGR10": ("SalesCAGR_10Y", "SalesGrowth_10Y"),
    "ProfitCAGR10": ("ProfitCAGR_10Y", "PATCAGR_10Y"),
    "SalesCAGR5": ("SalesCAGR_5Y", "SalesGrowth_5Y", "SalesCAGR_3Y"),
    "ProfitCAGR5": ("ProfitCAGR_5Y", "PATCAGR_5Y", "ProfitCAGR_3Y"),
}

# Honesty annotations for the Lake screener snapshot (which lacks these columns).
_LAKE_DIVYIELD_OMITTED = "DivYield column absent in Lake screener snapshot"
_LAKE_CAGR_CAVEAT = "10Y CAGR columns absent in Lake screener snapshot; filtered on point-in-time ROCE/ROE/MarketCap only"


def _pick_lake_col(df: pd.DataFrame, key: str) -> Optional[str]:
    lookup = {str(c).lower(): str(c) for c in df.columns}
    for cand in _LAKE_COL_CANDIDATES.get(key, ()):
        hit = lookup.get(cand.lower())
        if hit is not None:
            return hit
    return None


def _security_master_name_map(lake: Optional[Any] = None) -> Dict[str, str]:
    """Symbol -> CompanyName crosswalk from security_master_unified.parquet.

    Lazy and fully guarded: no lake import at module import time, and a missing
    lake/Parquet/column yields an empty map rather than an exception. An empty
    map means the caller leaves Name blank -- it never invents a name.
    """
    try:
        if lake is None:
            from bfinance.lake.client import default_lake
            lake = default_lake()
        reader = getattr(lake, "_read_table", None)
        if reader is None:
            return {}
        master = reader("universe/security_master_unified.parquet")
        if master is None or getattr(master, "empty", True):
            return {}
        sym_col = next(
            (c for c in master.columns if str(c).strip().lower() == "symbol"), None
        )
        name_col = next(
            (c for c in master.columns
             if str(c).strip().lower() in ("company_name", "companyname")), None
        )
        if sym_col is None or name_col is None:
            return {}
        mapping: Dict[str, str] = {}
        for sym, name in zip(master[sym_col], master[name_col]):
            key = normalize_symbol(str(sym)) if sym is not None and pd.notna(sym) else ""
            if key and name is not None and pd.notna(name) and str(name).strip():
                mapping[key] = str(name).strip()
        return mapping
    except Exception as exc:
        logger.debug("Screen: security-master name lookup unavailable (%s)", exc)
        return {}


def _normalize_lake_screener(df: pd.DataFrame, *, lake: Optional[Any] = None) -> pd.DataFrame:
    out = pd.DataFrame(index=df.index)
    for out_col in _SCREEN_OUT_COLS:
        src = _pick_lake_col(df, out_col)
        out[out_col] = df[src] if src is not None else None

    # Producer publishes BookValue_Cr (rupee crore) and TotalShares, not a BVPS
    # column. Derive the per-share book value honestly: 1 Cr = 1e7 rupees and
    # TotalShares is an absolute share count. A non-positive/missing share count
    # stays NaN -- it is never turned into 0.0 or any other fabricated number.
    bv_cr = _pick_lake_col(df, "BookValue_Cr")
    shares = _pick_lake_col(df, "TotalShares")
    if bv_cr is not None and shares is not None:
        bv = pd.to_numeric(df[bv_cr], errors="coerce")
        sh = pd.to_numeric(df[shares], errors="coerce")
        derived = (bv * 1e7) / sh.where(sh > 0)
        out["BookValue"] = out["BookValue"].fillna(derived)

    for num_col in ("Price", "MarketCap_Cr", "PE", "ROCE_%", "ROE_%", "DivYield_%", "BookValue"):
        out[num_col] = pd.to_numeric(out[num_col], errors="coerce")

    # Producer has no CompanyName column. Fill only genuinely blank Name cells
    # from the security master; an existing name is never overwritten.
    if out["Name"].isna().any():
        name_map = _security_master_name_map(lake)
        if name_map:
            keys = out["Symbol"].map(
                lambda s: normalize_symbol(str(s)) if s is not None and pd.notna(s) else ""
            )
            out["Name"] = out["Name"].fillna(keys.map(name_map))
    return out


def _parse_pct(value: Any) -> Optional[float]:
    """Parse '12.5%'/'12.5' to float; None when missing/unparseable."""
    if value is None:
        return None
    try:
        s = str(value).strip().replace("%", "").replace(",", "")
        if s in ("", "-", "NA", "N/A"):
            return None
        return float(s)
    except (ValueError, TypeError):
        return None


def _cagr_value(cagrs: Any, titles: List[str], periods: List[str]) -> Optional[float]:
    """First matching CAGR % from info['cagrs']; None if absent."""
    if not isinstance(cagrs, dict):
        return None
    for title, vals in cagrs.items():
        if not any(k.lower() in str(title).lower() for k in titles):
            continue
        if not isinstance(vals, dict):
            continue
        for per, raw in vals.items():
            if any(p.lower() in str(per).lower() for p in periods):
                v = _parse_pct(raw)
                if v is not None:
                    return v
    return None


# Default universe of top liquid NSE/BSE equities for client-side screening
DEFAULT_UNIVERSE = [
    "RELIANCE", "TCS", "HDFCBANK", "INFY", "ICICIBANK", "HINDUNILVR", "ITC",
    "SBIN", "BHARTIARTL", "BAJFINANCE", "LICI", "LT", "HCLTECH", "KOTAKBANK",
    "SUNPHARMA", "TATAMOTORS", "MARUTI", "AXISBANK", "NTPC", "ONGC",
    "TITAN", "ADANIENT", "BAJAJFINSV", "POWERGRID", "TATASTEEL", "M&M",
    "COALINDIA", "ASIANPAINT", "SIEMENS", "BAJAJ-AUTO", "WIPRO", "NESTLEIND",
    "IOC", "DLF", "HAL", "GRASIM", "JSWSTEEL", "TECHM", "DIVISLAB",
    "ADANIPORTS", "CIPLA", "BRITANNIA", "EICHERMOT", "3MINDIA", "POLYCAB",
    "TRENT", "BEL", "VBL", "PIDILITIND", "CHOLAFIN"
]


class Screen:
    """
    Individual stock screener definition with execution engine and filter predicates.
    """

    def __init__(
        self,
        name: str,
        description: str,
        filter_fn: Callable[[Ticker], bool],
        *,
        lake_filter_fn: Optional[Callable[[pd.DataFrame], pd.Series]] = None,
        lake_required: Optional[tuple[str, str]] = None,
        lake_caveat: Optional[tuple[tuple[str, ...], str]] = None,
    ):
        self.name = name
        self.description = description
        self.filter_fn = filter_fn
        self.lake_filter_fn = lake_filter_fn
        # (column key, omission reason): if the Lake snapshot lacks that column
        # this screen cannot answer honestly from Lake and must fall back.
        self.lake_required = lake_required
        # (column keys, message): if every listed column is absent, the Lake
        # filter silently dropped a gate and the result must carry a caveat.
        self.lake_caveat = lake_caveat

    def __call__(
        self,
        universe: Optional[List[str]] = None,
        max_stocks: Optional[int] = None,
        show_progress: bool = False,
    ) -> pd.DataFrame:
        """Allow calling Screen instance directly: screen(...) as an alias to screen.run(...)."""
        return self.run(universe=universe, max_stocks=max_stocks, show_progress=show_progress)

    def _try_run_lake(
        self, universe: Optional[List[str]], max_stocks: Optional[int]
    ) -> Optional[pd.DataFrame]:
        if self.lake_filter_fn is None:
            return None
        from bfinance.config import get_config
        policy = get_config().policy
        if policy == "live_only":
            return None
        try:
            from bfinance.lake.client import default_lake
            lake = default_lake()
            if not (lake.has_local or bool(getattr(lake, "lake_url", None)) or policy == "lake_only"):
                return None
            raw = lake.screener()
            if raw is None or raw.empty:
                return pd.DataFrame(columns=_SCREEN_OUT_COLS) if policy == "lake_only" else None
            # A screen whose gate needs a column the Lake snapshot does not carry
            # cannot answer honestly from Lake. Under lake_first it must fall back
            # to the live path; under lake_only it must report an explicit omission
            # rather than an empty result that silently claims "0 stocks matched".
            if self.lake_required is not None:
                key, reason = self.lake_required
                if _pick_lake_col(raw, key) is None:
                    if policy == "lake_only":
                        omitted = pd.DataFrame(columns=_SCREEN_OUT_COLS)
                        omitted.attrs["bfinance_screen_omitted_reason"] = reason
                        return omitted
                    return None
            if universe is not None:
                sym_col = _pick_lake_col(raw, "Symbol")
                if sym_col is not None:
                    wanted = {normalize_symbol(s) for s in universe}
                    raw = raw[raw[sym_col].astype(str).str.strip().str.upper().isin(wanted)]
            mask = self.lake_filter_fn(raw)
            filtered = raw.loc[mask.fillna(False)]
            out = _normalize_lake_screener(filtered, lake=lake)
            out = out.sort_values(by="MarketCap_Cr", ascending=False, na_position="last")
            if max_stocks is not None:
                out = out.head(max_stocks)
            out = out.reset_index(drop=True)
            if self.lake_caveat is not None:
                keys, message = self.lake_caveat
                if all(_pick_lake_col(raw, key) is None for key in keys):
                    out.attrs["bfinance_screen_caveat"] = message
            out.attrs["bfinance_screen_source"] = "bfinance_lake_duckdb"
            return out
        except Exception as exc:
            logger.warning("Screen %s: Lake screener failed (%s); falling back.", self.name, exc)
            return pd.DataFrame(columns=_SCREEN_OUT_COLS) if policy == "lake_only" else None

    def run(
        self,
        universe: Optional[List[str]] = None,
        max_stocks: Optional[int] = None,
        show_progress: bool = False,
    ) -> pd.DataFrame:
        """
        Execute screening filter across equity universe.
        Returns sorted DataFrame of matching stocks and key ratios.

        Units: ROCE_% raw-%, ROE_%/DivYield_% percent (decimals x100);
        None stays None. See `bfinance.market.quotes.INFO_VALUE_UNITS` for the
        authoritative per-key unit table -- this is a summary, not the contract.
        """
        lake_res = self._try_run_lake(universe=universe, max_stocks=max_stocks)
        if lake_res is not None:
            return lake_res
        from bfinance.config import get_config
        if get_config().policy == "lake_only":
            logger.warning("Screen %s: custom live filter skipped under policy='lake_only'.", self.name)
            return pd.DataFrame(columns=_SCREEN_OUT_COLS)

        symbols = universe or DEFAULT_UNIVERSE

        import inspect
        from bfinance.cache.sqlite_cache import SQLiteCache
        from bfinance.market.quotes import QuoteEngine
        from bfinance.screener.client import ScreenerClient

        accepts_seam = False
        try:
            inspect.signature(Ticker).bind("", cache=None, screener_client=None)
            accepts_seam = True
        except (TypeError, ValueError):
            accepts_seam = False

        shared_cache = SQLiteCache() if accepts_seam else None
        shared_screener = ScreenerClient(cache=shared_cache) if accepts_seam else None

        matches = []
        for sym in symbols:
            try:
                if accepts_seam:
                    ticker = Ticker(sym, cache=shared_cache, screener_client=shared_screener)
                else:
                    ticker = Ticker(sym)
                if hasattr(ticker, "_ensure_profile") and getattr(ticker, "_info", None) is None:
                    profile = ticker._ensure_profile()
                    if getattr(ticker, "_profile_degraded", False):
                        continue
                    ticker._info = QuoteEngine.build_info_dict(
                        profile,
                        latest_price=profile.ratios.current_price,
                        history=None,
                    )
                if self.filter_fn(ticker):
                    r = ticker.info
                    matches.append({
                        "Symbol": ticker.symbol,
                        "Name": r.get("shortName", ticker.symbol),
                        "Price": r.get("currentPrice"),
                        "MarketCap_Cr": r.get("marketCapInCr"),
                        "PE": r.get("trailingPE"),
                        "ROCE_%": r.get("returnOnCapitalEmployed"),
                        # `is not None`, not truthiness: a genuine ROE of 0.0% is a real
                        # reading and belongs in the table as 0.0, not as a blank. The
                        # truthiness form wrote None for it, which also silently undid the
                        # matching fix in build_info_dict.
                        "ROE_%": (r.get("returnOnEquity") * 100) if r.get("returnOnEquity") is not None else None,
                        # dividendYield is already a PERCENT, matching yfinance (verified live:
                        # RELIANCE.NS 0.49, TCS.NS 3.12, HDFCBANK.NS 1.77). The *100 that used to
                        # be here inflated every yield 100x, so a 0.15% payer reported as 15.00.
                        # Do not "fix" this by dividing - see the note in _UNITS below.
                        "DivYield_%": r.get("dividendYield"),
                        "BookValue": r.get("bookValue"),
                    })
                    if max_stocks is not None and len(matches) >= max_stocks:
                        break
            except Exception as e:
                logger.warning("Screen %s: skipping %s (%s)", self.name, sym, e)
                continue

        if not matches:
            return pd.DataFrame(columns=["Symbol", "Name", "Price", "MarketCap_Cr", "PE", "ROCE_%", "ROE_%", "DivYield_%", "BookValue"])

        df = pd.DataFrame(matches)
        df = df.sort_values(by="MarketCap_Cr", ascending=False)
        if max_stocks is not None:
            df = df.head(max_stocks)
        df = df.reset_index(drop=True)
        return df

    def __repr__(self) -> str:
        return f"<Screen name='{self.name}'>"


class ScreenerRegistry:
    """
    Collection of prebuilt institutional screening models from Screener.in.
    """

    @property
    def coffee_can(self) -> Screen:
        """Coffee Can: point-in-time ROCE>=15%, ROE>=15%, mcap>=5000Cr; 10Y sales/profit CAGR>0 required."""
        def _filter(t: Ticker) -> bool:
            r = t.info
            roce = r.get("returnOnCapitalEmployed") or 0.0
            roe = (r.get("returnOnEquity") or 0.0) * 100
            mcap = r.get("marketCapInCr") or 0.0
            if not (roce >= 15.0 and roe >= 15.0 and mcap >= 5000.0):
                return False
            sales10 = _cagr_value(r.get("cagrs"), ["sales"], ["10"])
            profit10 = _cagr_value(r.get("cagrs"), ["profit"], ["10"])
            if sales10 is None or profit10 is None:
                return False
            if sales10 <= 0 or profit10 <= 0:
                return False
            return True

        def _lake_filter(df: pd.DataFrame) -> pd.Series:
            n = _normalize_lake_screener(df)
            mask = (n["ROCE_%"] >= 15.0) & (n["ROE_%"] >= 15.0) & (n["MarketCap_Cr"] >= 5000.0)
            s10 = _pick_lake_col(df, "SalesCAGR10")
            p10 = _pick_lake_col(df, "ProfitCAGR10")
            if s10 is not None and p10 is not None:
                mask &= (pd.to_numeric(df[s10], errors="coerce") > 0) & (pd.to_numeric(df[p10], errors="coerce") > 0)
            return mask

        return Screen(
            name="Coffee Can Portfolio",
            description="Point-in-time ROCE>=15%, ROE>=15%, mcap>=5000Cr; 10Y sales/profit growth>0 required",
            filter_fn=_filter,
            lake_filter_fn=_lake_filter,
            lake_caveat=(("SalesCAGR10", "ProfitCAGR10"), _LAKE_CAGR_CAVEAT),
        )

    @property
    def debt_free_compounders(self) -> Screen:
        """High ROCE, negligible debt: ROCE>=20%, mcap>=10000Cr, D/E<=0.2 (exclude when missing).

        D/E falls back to statement-computed custom_ratios when info lacks it:
        zero-debt companies (Borrowings==0, e.g. INFY) report no screener
        "Debt to equity" value, and must PASS — not be fail-closed out.
        """
        def _filter(t: Ticker) -> bool:
            r = t.info
            roce = r.get("returnOnCapitalEmployed") or 0.0
            mcap = r.get("marketCapInCr") or 0.0
            if not (roce >= 20.0 and mcap >= 10000.0):
                return False
            de = r.get("debtToEquity")
            if de is None:
                try:
                    de = t.custom_ratios.get("debt_to_equity")
                except Exception:
                    de = None
            if de is None:
                return False
            try:
                return float(de) <= 0.2
            except (ValueError, TypeError):
                return False

        def _lake_filter(df: pd.DataFrame) -> pd.Series:
            n = _normalize_lake_screener(df)
            de_col = _pick_lake_col(df, "DE")
            if de_col is None:
                return pd.Series(False, index=df.index)
            de = pd.to_numeric(df[de_col], errors="coerce")
            return (n["ROCE_%"] >= 20.0) & (n["MarketCap_Cr"] >= 10000.0) & de.notna() & (de <= 0.2)

        return Screen(
            name="Debt Free Compounders",
            description="ROCE>=20%, mcap>=10000Cr with D/E<=0.2 (fail-closed)",
            filter_fn=_filter,
            lake_filter_fn=_lake_filter,
        )

    @property
    def magic_formula(self) -> Screen:
        """Joel Greenblatt Magic Formula: High Earnings Yield + High ROCE."""
        def _filter(t: Ticker) -> bool:
            r = t.info
            pe = r.get("trailingPE") or 999.0
            roce = r.get("returnOnCapitalEmployed") or 0.0
            return 0 < pe <= 25.0 and roce >= 20.0

        def _lake_filter(df: pd.DataFrame) -> pd.Series:
            n = _normalize_lake_screener(df)
            return (n["PE"] > 0) & (n["PE"] <= 25.0) & (n["ROCE_%"] >= 20.0)

        return Screen(
            name="Magic Formula (India)",
            description="High Return on Capital combined with attractive P/E valuation",
            filter_fn=_filter,
            lake_filter_fn=_lake_filter,
        )

    @property
    def high_dividend_yield(self) -> Screen:
        """Dividend champions: Yield > 2.5% and ROCE > 12%."""

        def _filter(t: Ticker) -> bool:
            r = t.info
            # Both of these are PERCENTS, not decimal fractions. The 0.025 threshold that used to
            # be here was a fraction compared against a percent, so it admitted anything yielding
            # above 0.025% -- i.e. every dividend payer at all, and the advertised 2.5% cut was
            # never actually applied. Measured before the fix: the screen returned 34 rows whose
            # lowest "DivYield_%" was 15.00 (Trent, real yield 0.15%).
            dy = r.get("dividendYield") or 0.0
            roce = r.get("returnOnCapitalEmployed") or 0.0
            return dy >= 2.5 and roce >= 12.0

        def _lake_filter(df: pd.DataFrame) -> pd.Series:
            n = _normalize_lake_screener(df)
            return (n["DivYield_%"] >= 2.5) & (n["ROCE_%"] >= 12.0)

        return Screen(
            name="High Dividend Champions",
            description="Stable cash-generative businesses with high dividend payouts",
            filter_fn=_filter,
            lake_filter_fn=_lake_filter,
            lake_required=("DivYield_%", _LAKE_DIVYIELD_OMITTED),
        )

    @property
    def undervalued_growth(self) -> Screen:
        """P/E<=20, ROE>=15% plus growth (sales/profit CAGR>=10% or PEG<=2 when available)."""
        def _filter(t: Ticker) -> bool:
            r = t.info
            pe = r.get("trailingPE") or 999.0
            roe = (r.get("returnOnEquity") or 0.0) * 100
            if not (0 < pe <= 20.0 and roe >= 15.0):
                return False
            sales = _cagr_value(r.get("cagrs"), ["sales"], ["5", "3", "10"])
            profit = _cagr_value(r.get("cagrs"), ["profit"], ["5", "3", "10"])
            if sales is not None or profit is not None:
                return max(sales if sales is not None else -1, profit if profit is not None else -1) >= 10.0
            peg = r.get("pegRatio")
            if peg is not None:
                try:
                    return 0 < float(peg) <= 2.0
                except (ValueError, TypeError):
                    return False
            return True

        def _lake_filter(df: pd.DataFrame) -> pd.Series:
            n = _normalize_lake_screener(df)
            mask = (n["PE"] > 0) & (n["PE"] <= 20.0) & (n["ROE_%"] >= 15.0)
            s5 = _pick_lake_col(df, "SalesCAGR5")
            p5 = _pick_lake_col(df, "ProfitCAGR5")
            if s5 is not None or p5 is not None:
                sv = pd.to_numeric(df[s5], errors="coerce") if s5 is not None else pd.Series(float("nan"), index=df.index)
                pv = pd.to_numeric(df[p5], errors="coerce") if p5 is not None else pd.Series(float("nan"), index=df.index)
                has_g = sv.notna() | pv.notna()
                mask &= (~has_g) | (sv.fillna(-1e9) >= 10.0) | (pv.fillna(-1e9) >= 10.0)
            return mask

        return Screen(
            name="Undervalued Growth",
            description="P/E<=20, ROE>=15% with sales/profit growth>=10% or PEG<=2 when available",
            filter_fn=_filter,
            lake_filter_fn=_lake_filter,
            # The Lake path only has a growth gate when a CAGR column exists. When
            # none of them do, that gate was silently dropped, so mark the result.
            lake_caveat=(
                ("SalesCAGR10", "ProfitCAGR10", "SalesCAGR5", "ProfitCAGR5"),
                _LAKE_CAGR_CAVEAT,
            ),
        )

    def custom(self, name: str, filter_fn: Callable[[Ticker], bool], description: str = "") -> Screen:
        """Create a custom quantitative stock screener."""
        return Screen(name=name, description=description or name, filter_fn=filter_fn)


# Global screens instance
screens = ScreenerRegistry()
