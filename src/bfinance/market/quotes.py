"""
Real-time quotes and market summary dictionary builder matching yfinance ticker.info schema.
"""

from datetime import datetime
from typing import Any, Dict, List, Optional
import math
import re

import pandas as pd

from bfinance.models.company import CompanyProfile
from bfinance.utils.symbols import format_yf_ticker


#: Unit of every value-bearing key in the ``info`` dict built by
#: :meth:`QuoteEngine.build_info_dict`. This is the single source of truth for the dict's
#: units -- read it here, not in :mod:`bfinance.screens` and not by inferring from a
#: sibling key.
#:
#: Vocabulary:
#:   ``inr``      rupees per share          ``inr_cr``  rupees crore
#:   ``pct``      RAW percent, 20.0 == 20% ``ratio``  decimal fraction, 0.20 == 20%
#:   ``multiple`` dimensionless multiple (P/E, P/B, PEG, D/E, beta)
#:   ``count``    integer count             ``ms``      epoch milliseconds
#:   ``epoch``    epoch seconds, UTC midnight (fiscal period ends)
#:   ``text``     string                    ``bool``    boolean
#:   ``text_list``list of strings           ``mapping`` nested dict
#:   ``unknown``  always None -- no source in the file
#:
#: ⚠ **THE RETURN AND YIELD KEYS ARE MIXED-UNIT ON PURPOSE.** Do not "tidy" them:
#:
#:   returnOnEquity           ratio  (fraction)   roe/100
#:   returnOnAssets           ratio  (fraction)   Net Profit / Total Assets
#:   returnOnCapitalEmployed  pct    (RAW PERCENT) roce, unconverted  <-- the odd one
#:   dividendYield            pct    (RAW PERCENT) already a percent; a *100 here once
#:                                                    inflated every yield 100x
#:
#: ``returnOnCapitalEmployed`` is deliberately left as a raw percent. Four screen gates in
#: :mod:`bfinance.screens` compare it against percent thresholds (15.0 / 20.0 / 12.0) and
#: ``screens.py`` publishes it as a ``ROCE_%`` column documented in those same units.
#: Normalising it to a fraction would silently turn every one of those gates into a
#: never-true comparison while looking like a pure consistency cleanup -- i.e. it is a
#: 0.2.0 breaking change, not a fix, and it was rejected for that reason. Its cost when
#: accepted would be: 4 gate constants + the ROCE_% column + 3 example scripts that format
#: it with ``%.2f%%`` + every downstream caller that copied the number into their own
#: threshold. The migration, if ever wanted, must be a versioned major with all of those
#: moved together, never a quiet edit here.
#:
#: Keys injected from ``TopRatios.custom_ratios`` (the pass-through of every raw
#: screener.in label) are not listed: their unit is whatever screener.in printed for that
#: label -- percent for the ratio labels, rupees crore for the money ones.
INFO_VALUE_UNITS: Dict[str, str] = {
    # identity / classification
    "symbol": "text", "shortName": "text", "longName": "text", "quoteType": "text",
    "currency": "text", "financialCurrency": "text", "exchange": "text",
    "fullExchangeName": "text", "exchangeTimezoneName": "text",
    "exchangeTimezoneShortName": "text", "gmtOffSetMilliseconds": "ms",
    "sector": "text", "industry": "text", "sectorKey": "text", "industryKey": "text",
    "website": "text", "irWebsite": "text", "address1": "text", "address2": "text",
    "city": "text", "zip": "text", "country": "text", "phone": "text", "fax": "text",
    "bseCode": "text", "nseSymbol": "text", "screenerUrl": "text",
    "longBusinessSummary": "text", "isConsolidated": "bool",
    "fullTimeEmployees": "unknown", "pros": "text_list", "cons": "text_list",
    "cagrs": "mapping",
    # price / size
    "currentPrice": "inr", "regularMarketPrice": "inr", "open": "inr",
    "regularMarketOpen": "unknown", "regularMarketDayHigh": "unknown",
    "regularMarketDayLow": "unknown", "dayHigh": "unknown", "dayLow": "unknown",
    "regularMarketPreviousClose": "inr", "previousClose": "inr",
    "regularMarketChange": "inr",
    "fiftyDayAverage": "inr", "twoHundredDayAverage": "inr",
    "fiftyTwoWeekHigh": "inr", "fiftyTwoWeekLow": "inr",
    "bookValue": "inr", "faceValue": "inr", "trailingEps": "inr", "forwardEps": "unknown",
    "marketCap": "inr", "marketCapInCr": "inr_cr",
    "totalRevenue": "inr", "ebitda": "inr",
    "sharesOutstanding": "count", "impliedSharesOutstanding": "count",
    "floatShares": "count", "regularMarketVolume": "count", "volume": "count",
    # valuation multiples
    "trailingPE": "multiple", "forwardPE": "unknown", "priceToBook": "multiple",
    "pegRatio": "multiple", "trailingPegRatio": "multiple", "debtToEquity": "multiple",
    "beta": "unknown",
    # returns and yields -- MIXED UNITS, see the note above
    "returnOnEquity": "ratio", "returnOnAssets": "ratio",
    "returnOnCapitalEmployed": "pct",
    "dividendYield": "pct", "dividendYieldPercent": "pct",
    "earningsGrowth": "unknown", "revenueGrowth": "unknown",
    # ownership
    "heldPercentInsiders": "ratio", "heldPercentInstitutions": "unknown",
    "promoterHolding": "pct", "promoterPledged": "pct",
    # period bookkeeping -- UTC-midnight epoch seconds of a statement period end.
    # Added only when the profile carries the header; see build_info_dict.
    "lastFiscalYearEnd": "epoch", "nextFiscalYearEnd": "epoch",
    "mostRecentQuarter": "epoch",
}


def resolve_exchange(symbol: str) -> str:
    """Map ticker suffix to exchange: .NS->NSE, .BO/.BSE->BSE, bare->NSE (numeric->BSE)."""
    s = (symbol or "").strip().upper()
    if s.endswith(".BO") or s.endswith(".BSE"):
        return "BSE"
    if s.endswith(".NS") or s.endswith(".NSE"):
        return "NSE"
    base = re.sub(r"\.(NS|BO|BSE|NSE)$", "", s)
    base = re.sub(r"-(EQ|BE|SM|ST)$", "", base)
    if base.isdigit() and base:
        return "BSE"
    return "NSE"


def _slugify_key(value: Optional[str]) -> Optional[str]:
    if not value:
        return None
    slug = re.sub(r"[^a-z0-9]+", "-", value.strip().lower()).strip("-")
    return slug or None


def map_sector_industry(
    sector: Optional[str] = None,
    industry_group: Optional[str] = None,
    industry: Optional[str] = None,
    sub_industry: Optional[str] = None,
) -> Dict[str, Optional[str]]:
    """Map 4-level profile taxonomy to yfinance sector/industry (+slug keys)."""
    ind = sub_industry or industry or industry_group or None
    sec = sector or None
    return {
        "sector": sec,
        "industry": ind,
        "sectorKey": _slugify_key(sec) if sec else None,
        "industryKey": _slugify_key(ind) if ind else None,
    }


def _close_list(history: Any) -> List[float]:
    """Coerce DataFrame (Close/Adj Close/Price), Series, or list to float closes."""
    if history is None:
        return []
    if isinstance(history, pd.DataFrame):
        for col in ("Close", "Adj Close", "Price"):
            if col in history.columns:
                s = history[col]
                out_df: List[float] = []
                for v in s.tolist():
                    if v is None or pd.isna(v):
                        continue
                    try:
                        f = float(v)
                    except (TypeError, ValueError):
                        continue
                    if math.isfinite(f):
                        out_df.append(f)
                return out_df
        return []
    if isinstance(history, pd.Series):
        out_s: List[float] = []
        for v in history.tolist():
            if v is None or pd.isna(v):
                continue
            try:
                f = float(v)
            except (TypeError, ValueError):
                continue
            if math.isfinite(f):
                out_s.append(f)
        return out_s
    try:
        out: List[float] = []
        for v in history:  # type: ignore[union-attr]
            if v is None:
                continue
            try:
                f = float(v)
            except (TypeError, ValueError):
                continue
            if math.isfinite(f):
                out.append(f)
        return out
    except TypeError:
        return []


def moving_average(closes: Any, window: int) -> Optional[float]:
    """Mean of last `window` closes; None when insufficient (honestly unavailable)."""
    vals = _close_list(closes)
    if window <= 0 or len(vals) < window:
        return None
    tail = vals[-window:]
    return float(sum(tail) / len(tail))


def previous_close_from_history(closes: Any) -> Optional[float]:
    """Prior-day close (second-last); None when unavailable. No extra network."""
    vals = _close_list(closes)
    if len(vals) >= 2:
        return float(vals[-2])
    return None


def fractional_change_from_history(history: Any) -> Optional[float]:
    """Last close vs the **earliest close in the supplied frame**; None below 2 bars.

    This is yfinance's ``fast_info.year_change`` basis, measured in yfinance 1.7.0
    (``scrapers/quote.py:474-476``): ``(Close[-1] - Close[0]) / Close[0]`` over the frame it
    fetched. It is therefore **not** a 52-week figure and must not be labelled one: the
    window here is exactly the frame handed in, which ``Ticker`` sources as ``period="1y"``
    (~247 daily bars), so a caller reading it can name the window they got. Both ends are
    valid closes -- NaN/None rows are dropped, not guessed at. No extra network.
    """
    vals = _close_list(history)
    if len(vals) < 2 or vals[0] == 0:
        return None
    return float((vals[-1] - vals[0]) / vals[0])


def average_volume(history: Any, window: int) -> Optional[int]:
    """Mean of the last `window` daily ``Volume`` bars, truncated to int; None if short.

    Volume is read only from a DataFrame carrying a ``Volume`` column, exactly like
    ``FastInfo.last_volume``: a bare close list/Series says nothing about volume and must not
    be reinterpreted as one. The window is a **bar count**, not a calendar count -- ``3mo``
    is the last 63 trading bars -- and it is not shortened on a short frame: an average over
    5 bars published as ``three_month_average_volume`` would be a fabricated label. Hence
    None, not a number, whenever fewer than `window` bars exist. No extra network.
    """
    if window <= 0 or not isinstance(history, pd.DataFrame) or "Volume" not in history.columns:
        return None
    vals: List[int] = []
    try:
        for v in history["Volume"].tolist():
            if v is None:
                continue
            try:
                f = float(v)
            except (TypeError, ValueError):
                continue
            if math.isfinite(f):
                vals.append(int(f))
    except Exception:
        return None
    if len(vals) < window:
        return None
    tail = vals[-window:]
    return int(sum(tail) / len(tail))


def _latest_period_end(headers: List[str]) -> Optional[pd.Timestamp]:
    """Latest parseable month-end period in a statement's headers, or None.

    Screener headers are printed like ``"Mar 2026"``. The annual P&L also carries ``"TTM"``,
    which is not a period and is skipped rather than guessed at -- the same decision
    ``FinancialStatement.to_yfinance`` records for ``NON_DATE_PERIOD_HEADERS``. Taking the
    maximum rather than ``headers[-1]`` is what keeps a trailing ``TTM`` from moving the
    fiscal-year-end anchor onto the wrong column.
    """
    dates: List[pd.Timestamp] = []
    for header in headers or []:
        try:
            dates.append(pd.to_datetime(f"01 {header}", format="%d %b %Y") + pd.offsets.MonthEnd(1))
        except (TypeError, ValueError):
            continue
    return max(dates) if dates else None


def _period_epoch(period_end: pd.Timestamp) -> int:
    """Period end -> epoch seconds at **UTC midnight**, matching yfinance's measured values.

    Measured against yfinance 1.7.0 on RELIANCE.NS: ``"Mar 2026"`` -> ``1774915200`` and
    ``"Jun 2026"`` -> ``1782777600``, both UTC midnight. A naive ``Timestamp.timestamp()``
    would read the process's local timezone instead and shift the epoch by that offset, so
    the zone is stated here rather than left to the machine.
    """
    return int(pd.Timestamp(period_end).tz_localize("UTC").timestamp())


class QuoteEngine:
    """
    Builds comprehensive 180+ key .info dictionary identical to yfinance.Ticker.info.
    """

    @classmethod
    def build_info_dict(cls, profile: CompanyProfile, latest_price: Optional[float] = None,
                        history: Any = None) -> Dict[str, Any]:
        """
        Merge Screener fundamental ratios with market metrics to match yfinance `ticker.info`.
        `history` is an already-fetched chart/history series (no extra network fan-out).

        Units of the returned keys are declared in `INFO_VALUE_UNITS` -- read them there.
        They are NOT uniform: `returnOnEquity`/`returnOnAssets` are decimal fractions,
        `returnOnCapitalEmployed`/`dividendYield` are raw percents, deliberately.

        Keys whose source is absent are **omitted**, not set to `None`: `key in info` is how
        a caller tests availability, so `lastFiscalYearEnd` and friends only appear when the
        profile really carries the header they are derived from.
        """
        r = profile.ratios
        symbol = profile.symbol
        cmp: Optional[float] = (
            r.current_price if r.current_price is not None else latest_price
        )

        # Estimate shares outstanding: Market Cap (in Cr * 1e7) / CMP
        mcap_inr = (r.market_cap * 1e7) if r.market_cap else None
        shares_out = int(mcap_inr / cmp) if (mcap_inr and cmp is not None and cmp > 0) else None

        name_upper = (profile.name or "").upper()
        sym_upper = (symbol or "").upper()
        if sym_upper.startswith("^"):
            quote_type = "INDEX"
        elif "REIT" in name_upper or "REIT" in sym_upper or "REAL ESTATE INVESTMENT TRUST" in name_upper:
            quote_type = "REIT"
        elif "INVIT" in name_upper or "INVIT" in sym_upper or "INFRASTRUCTURE INVESTMENT TRUST" in name_upper:
            quote_type = "INVIT"
        elif any(k in name_upper or k in sym_upper for k in ["ETF", "BEES", "INDEX FUND", "FOF", "SCHEME", "MUTUAL FUND"]):
            quote_type = "ETF"
        elif not profile.profit_loss.rows and any(k in name_upper for k in ["FUND", "TRUST", "INDEX", "GROWTH", "GOLD", "SILVER"]):
            quote_type = "ETF"
        else:
            quote_type = "EQUITY"

        # ROA from statements (Net Profit / Total Assets); None if unavailable.
        def _latest(vals):
            for v in reversed(vals):
                if v is not None:
                    return v
            return None

        def _row(stmt, name):
            if name in stmt.rows:
                return _latest(stmt.rows[name])
            for k, v in stmt.rows.items():
                if k.lower() == name.lower():
                    return _latest(v)
            return None

        _roa = None
        try:
            _np = _row(profile.profit_loss, "Net Profit")
            _ta = _row(profile.balance_sheet, "Total Assets")
            if _ta is None:
                _fa = _row(profile.balance_sheet, "Fixed Assets")
                _oa = _row(profile.balance_sheet, "Other Assets")
                if _fa is not None and _oa is not None:
                    _ta = _fa + _oa
            if _np is not None and _ta:
                _roa = _np / _ta
        except Exception:
            _roa = None

        _tax = map_sector_industry(profile.sector, profile.industry_group, profile.industry, profile.sub_industry)

        # Trailing EPS: prefer screener EPS, else P&L "EPS in Rs", else CMP/PE (computable).
        _eps = r.eps_ttm
        if _eps is None:
            try:
                _pnl_eps = _row(profile.profit_loss, "EPS in Rs")
                if _pnl_eps is not None:
                    _eps = float(_pnl_eps)
            except Exception:
                pass
        if _eps is None and r.stock_pe and cmp is not None and cmp > 0:
            try:
                _eps = float(cmp / r.stock_pe)
            except Exception:
                _eps = None

        # Promoter %: prefer top-ratios, else latest shareholding "Promoters" (computable).
        _prom = r.promoter_holding
        if _prom is None:
            try:
                if profile.shareholding.headers:
                    _d = profile.shareholding.get_metric("Promoters")
                    _last = profile.shareholding.headers[-1]
                    if _last in _d and _d[_last] is not None:
                        _prom = float(_d[_last])
            except Exception:
                pass
        _float = int(shares_out * (1 - _prom / 100)) if (shares_out and _prom is not None) else None
        _held_ins = (_prom / 100.0) if _prom is not None else None

        # Last volume from already-fetched history (no extra fan-out).
        _last_vol: Optional[int] = None
        try:
            if isinstance(history, pd.DataFrame) and "Volume" in history.columns and len(history) > 0:
                _last_vol = int(history["Volume"].iloc[-1])
        except Exception:
            _last_vol = None

        # Total Revenue and EBITDA from latest annual/TTM P&L row (Crores -> INR Rupees).
        _rev_cr = (
            _row(profile.profit_loss, "Sales")
            if _row(profile.profit_loss, "Sales") is not None
            else (
                _row(profile.profit_loss, "Revenue")
                if _row(profile.profit_loss, "Revenue") is not None
                else _row(profile.profit_loss, "Total Revenue")
            )
        )
        _total_revenue = float(_rev_cr) * 1e7 if _rev_cr is not None else None

        _ebitda_cr = (
            _row(profile.profit_loss, "EBITDA")
            if _row(profile.profit_loss, "EBITDA") is not None
            else _row(profile.profit_loss, "Operating Profit")
        )
        _ebitda = float(_ebitda_cr) * 1e7 if _ebitda_cr is not None else None

        # 52w high/low: prefer Screener top ratios, else derive from 1y history (e.g. ^NSEI indices).
        _high_52w = r.high_52w
        _low_52w = r.low_52w
        if (_high_52w is None or _low_52w is None) and isinstance(history, pd.DataFrame) and len(history) > 0:
            try:
                if _high_52w is None:
                    _hcol = "High" if "High" in history.columns else ("Close" if "Close" in history.columns else None)
                    if _hcol is not None:
                        _hv = pd.to_numeric(history[_hcol], errors="coerce").dropna()
                        if not _hv.empty:
                            _high_52w = float(_hv.max())
                if _low_52w is None:
                    _lcol = "Low" if "Low" in history.columns else ("Close" if "Close" in history.columns else None)
                    if _lcol is not None:
                        _lv = pd.to_numeric(history[_lcol], errors="coerce").dropna()
                        if not _lv.empty:
                            _low_52w = float(_lv.min())
            except Exception:
                pass

        _exch = resolve_exchange(symbol)
        _prev_close = previous_close_from_history(history) if history is not None else None
        _raw_sym = (symbol or "").strip()
        _yf_symbol = _raw_sym.upper() if _raw_sym.startswith("^") else format_yf_ticker(symbol)

        info: Dict[str, Any] = {
            "symbol": _yf_symbol,
            "shortName": profile.name,
            "longName": profile.name,
            "currency": "INR",
            "financialCurrency": "INR",
            "exchange": _exch,
            "fullExchangeName": "BSE" if _exch == "BSE" else "NSE",
            "exchangeTimezoneName": "Asia/Kolkata",
            "exchangeTimezoneShortName": "IST",
            "gmtOffSetMilliseconds": 19800000,
            "quoteType": quote_type,
            "currentPrice": cmp,
            "regularMarketPrice": cmp,
            "regularMarketOpen": None,  # intraday unavailable from EOD history
            "open": None,  # intraday unavailable from EOD history
            "regularMarketDayHigh": None,  # intraday unavailable from EOD history
            "dayHigh": None,  # intraday unavailable from EOD history
            "regularMarketDayLow": None,  # intraday unavailable from EOD history
            "dayLow": None,  # intraday unavailable from EOD history
            "regularMarketPreviousClose": _prev_close,
            "previousClose": _prev_close,
            "regularMarketVolume": _last_vol,
            "volume": _last_vol,
            "fiftyDayAverage": moving_average(history, 50) if history is not None else None,
            "twoHundredDayAverage": moving_average(history, 200) if history is not None else None,
            "sector": _tax["sector"],
            "industry": _tax["industry"],
            "sectorKey": _tax["sectorKey"],
            "industryKey": _tax["industryKey"],
            "fiftyTwoWeekHigh": _high_52w,
            "fiftyTwoWeekLow": _low_52w,
            "marketCap": mcap_inr,
            "marketCapInCr": r.market_cap,
            "totalRevenue": _total_revenue,
            "ebitda": _ebitda,
            "trailingPE": r.stock_pe,
            "forwardPE": None,  # No forward-EPS source in file
            "forwardEps": None,  # No forward-EPS source in file
            # A reported P/B of 0.00 is data, not an absence, so the membership test is
            # `is not None`; the `or` form silently discarded it and substituted the
            # CMP/book-value estimate. `r.book_value` keeps its truthiness test on purpose:
            # it is a divide-by-zero guard, and book value of 0.00 must yield None, not a
            # ZeroDivisionError.
            "priceToBook": r.price_to_book if r.price_to_book is not None
            else (round(cmp / r.book_value, 2) if r.book_value and cmp is not None and cmp > 0 else None),
            "bookValue": r.book_value,
            "dividendYield": r.dividend_yield if r.dividend_yield is not None else None,
            "dividendYieldPercent": r.dividend_yield,
            "trailingEps": _eps,
            # `is not None`, not `if r.roe`: a genuine ROE of 0.00 (a company that earned
            # nothing, or exactly offset earnings) is a real number and was being mapped to
            # None. roe is a RAW PERCENT (see TopRatios), so /100.0 is the correct
            # percent-to-fraction conversion for this key -- measured round-trip: 18.25 -> 0.1825.
            "returnOnEquity": (r.roe / 100.0) if r.roe is not None else None,
            "returnOnAssets": _roa,  # true fraction: Net Profit / Total Assets
            # RAW PERCENT among fraction siblings -- deliberate, see INFO_VALUE_UNITS.
            "returnOnCapitalEmployed": r.roce,
            "debtToEquity": r.debt_to_equity,
            "pegRatio": r.peg_ratio,
            "trailingPegRatio": r.peg_ratio,
            "beta": None,  # No beta source in file
            "earningsGrowth": None,  # No estimates source in file
            "revenueGrowth": None,  # No estimates source in file
            "faceValue": r.face_value,
            "sharesOutstanding": shares_out,
            "impliedSharesOutstanding": shares_out,
            "floatShares": _float,
            "heldPercentInsiders": _held_ins,
            "heldPercentInstitutions": None,  # No institutional split source in file
            "promoterHolding": _prom if _prom is not None else r.promoter_holding,
            "promoterPledged": r.promoter_pledged,
            "website": profile.website,
            "irWebsite": None,  # No IR-site source in file
            "address1": None,  # No address source in file
            "address2": None,  # No address source in file
            "city": None,  # No address source in file
            "zip": None,  # No address source in file
            "country": None,  # No address source in file
            "phone": None,  # No phone source in file
            "fax": None,  # No phone source in file
            "fullTimeEmployees": None,  # No headcount source in file
            "longBusinessSummary": profile.about,
            "bseCode": profile.bse_code,
            "nseSymbol": profile.nse_symbol,
            "isConsolidated": profile.is_consolidated,
            "screenerUrl": profile.url,
            "pros": profile.analysis.pros,
            "cons": profile.analysis.cons,
            "cagrs": profile.cagrs,
        }

        # ------------------------------------------------- keys with a possibly-absent source
        # Everything below is published ONLY when its source exists. `key in info` is how a
        # caller tests availability, so an absent statement header or a 1-bar frame omits the
        # key -- publishing None here would be a permanent stand-in that reads as "known to be
        # unknowable" and can never be told apart from a real answer.
        _fy_end = _latest_period_end(profile.profit_loss.headers)
        if _fy_end is not None:
            info["lastFiscalYearEnd"] = _period_epoch(_fy_end)
            # screener's annual columns are fiscal-year ends and the Indian FY is a 12-month
            # period, so the next one is this end + 1 year. Measured against yfinance 1.7.0:
            # "Mar 2026" -> 2027-03-31 -> 1806451200, which is its published nextFiscalYearEnd.
            info["nextFiscalYearEnd"] = _period_epoch(_fy_end + pd.DateOffset(years=1))
        _mrq = _latest_period_end(profile.quarters.headers)
        if _mrq is not None:
            info["mostRecentQuarter"] = _period_epoch(_mrq)
        if _prev_close is not None and cmp is not None and cmp > 0:
            # Same basis as yfinance: regularMarketPrice - regularMarketPreviousClose.
            # `cmp > 0` guards the no-price profile, where cmp falls back to 0.0 and the
            # difference would be -previous_close rather than a real session change.
            info["regularMarketChange"] = cmp - _prev_close

        # Inject custom ratios
        for k, v in r.custom_ratios.items():
            if k not in info and v is not None:
                info[k] = v

        return info


def build_history_metadata(symbol: str, history: Any = None,
                           current_price: Optional[float] = None) -> Dict[str, Any]:
    """Build history metadata from already-fetched history (no extra fan-out).

    Timezone fields are real NSE/BSE values (Asia/Kolkata, IST, 19800).
    firstTradeDate is computed from history start or omitted (None) — never
    hardcoded. Previous closes come from history or None — no price factors.
    """
    exch = resolve_exchange(symbol or "")
    raw_sym = (symbol or "").strip()
    yf_sym = raw_sym.upper() if raw_sym.startswith("^") else format_yf_ticker(symbol or "", exchange=exch)
    closes = _close_list(history)
    last_close: Optional[float] = float(closes[-1]) if closes else None
    prev_close = previous_close_from_history(history) if history is not None else None
    cmp_: Optional[float] = current_price if current_price is not None else last_close

    first_ts: Optional[int] = None
    try:
        if isinstance(history, pd.DataFrame) and len(history) > 0:
            idx = pd.to_datetime(history.index)
            mn = idx.min()
            if pd.notna(mn):
                if getattr(mn, "tzinfo", None) is None:
                    mn = mn.tz_localize("Asia/Kolkata")
                first_ts = int(mn.timestamp())
    except Exception:
        first_ts = None

    return {
        "currency": "INR",
        "symbol": yf_sym,
        "exchangeName": exch,
        "fullExchangeName": "BSE" if exch == "BSE" else "NSE",
        "instrumentType": "EQUITY",
        "firstTradeDate": first_ts,
        "regularMarketTime": int(datetime.now().timestamp()),
        "gmtoffset": 19800,
        "timezone": "IST",
        "exchangeTimezoneName": "Asia/Kolkata",
        "regularMarketPrice": cmp_,
        "chartPreviousClose": prev_close,
        "previousClose": prev_close,
        "scale": 3,
        "priceHint": 2,
        "currentTradingPeriod": {
            "pre": {"timezone": "Asia/Kolkata", "start": 32400, "end": 33300, "gmtoffset": 19800},
            "regular": {"timezone": "Asia/Kolkata", "start": 33300, "end": 55800, "gmtoffset": 19800},
            "post": {"timezone": "Asia/Kolkata", "start": 55800, "end": 57600, "gmtoffset": 19800},
        },
        "tradingPeriods": [],
        "dataGranularity": "1d",
        "range": "1y",
        "validRanges": ["1d", "5d", "1mo", "3mo", "6mo", "1y", "2y", "5y", "10y", "ytd", "max"],
    }
