import asyncio
import logging
import os
from dataclasses import dataclass
from datetime import datetime
from typing import Any, Literal, Mapping, Sequence, Union

import numpy as np
import pandas as pd

try:  # real-OHLC source; the opt-in synthetic path must keep working without it
    from bfinance.nse.bhavcopy import MISSING_DATES_ATTR as BHAVCOPY_MISSING_DATES_ATTR
    from bfinance.nse.bhavcopy import bhavcopy_range, iter_trading_days
except ImportError:  # pragma: no cover - depends on whether that module is installed
    bhavcopy_range = None
    iter_trading_days = None
    BHAVCOPY_MISSING_DATES_ATTR = "bfinance_bhavcopy_missing_dates"  # that module's own name

_DEFAULT_BHAVCOPY_RANGE = bhavcopy_range

logger = logging.getLogger("bfinance")

# The cache-status constants, not the literals: ``bfinance_cache_status`` is what tells a replayed
# frame from a live fetch, and the module that publishes it is the one place that spells them.
CACHE_STATUS_ATTR = "bfinance_cache_status"
DISABLED_STATUS = "disabled"
from bfinance.market.corporate import (
    ACTIONS_SOURCE_NONE,
    ACTIONS_SOURCE_NSE,
    ACTIONS_SOURCE_SCREENER,
    CorporateActionsEngine,
)
from bfinance.screener.client import ScreenerClient
from bfinance.utils.exceptions import BFinanceError, TickerNotFoundError, UpstreamServiceError
from bfinance.utils.symbols import normalize_symbol, resolve_exchange_and_symbol

_UNOFFICIAL_PRICE_SOURCES = frozenset({"trendlyne-ohlc", "marketlens-close", "screener-chart"})

IST = "Asia/Kolkata"

# First date the cookie-free NSE archive publishes a full bhavcopy carrying real O/H/L
# (verified live 2026-09-26). The real-OHLC path cannot serve anything older.
BHAVCOPY_FIRST_DATE = "2024-01-01"

OHLC_SOURCES = ("bhavcopy", "synthetic")

# --------------------------------------------------------------------------------------
# Where the BARS came from, as opposed to what they are.
#
# ``attrs["bfinance_ohlc_source"]`` answers "bhavcopy print or derived O/H/L". This answers a
# different question: did these numbers leave the local SQLite mirror, leave NSE, or both. A
# frame can be real bhavcopy and still have been read off disk a week ago, and a consumer
# deciding how much to trust a number's freshness cannot read that off the feed label.
SOURCE_NETWORK = "network"
SOURCE_MIRROR = "mirror"
SOURCE_MIRROR_NETWORK = "mirror+network"

#: The fourth transport label: the bars came out of the frame cache -- a row the price layer wrote
#: when the network did answer -- and nothing was fetched on this call. It is NOT ``"network"``,
#: because that key's question is "did these numbers leave the local SQLite mirror, leave NSE, or
#: both", and a replay left neither: it was served off disk. The distinction is the liveness one a
#: cache cannot be allowed to fake -- a frame replayed at 14:00 whose data ends the previous Monday
#: reads exactly like "NSE is open and this scrip has not traded" -- so the transport names the
#: replay, and ``bfinance_cache_status``/``bfinance_cache_coverage_end``/``bfinance_cache_fetched_at``
#: date it.
SOURCE_CACHE = "cache"

#: Set this to opt the bhavcopy path into reading :mod:`bfinance.mirror`. A bare truthy value
#: means the default location (``~/.bfinance/mirror.db``); any other non-empty value is read as
#: a path. Unset or empty -- the state of every existing installation -- means OFF, and the
#: call path is byte-identical to before the mirror existed: no :class:`bfinance.mirror.Mirror`
#: is constructed, no file is opened, no query runs.
#:
#: The env var exists because ``Ticker.history()`` and ``download()`` cannot be given a new
#: keyword argument without changing signatures this module does not own, and the engine is
#: constructed for them in ``Ticker.__init__`` with a single positional argument. A per-call
#: ``fetch_history(mirror=...)`` is the other door in; this is the one a caller of the public
#: yfinance-shaped API can actually reach.
MIRROR_ENV_VAR = "BFINANCE_MIRROR"

_TRUTHY_ENV = frozenset({"1", "true", "on", "yes", "y"})


def _mirror_state(**overrides) -> dict:
    """
    The per-call record of what the mirror was asked and what it answered.

    Published verbatim on ``df.attrs["bfinance_mirror"]`` on EVERY frame, mirror or not, so a
    consumer reads one key instead of probing for the absence of one. ``days_missing`` is the
    load-bearing field: it is the list of trading days the mirror does not hold, which is the
    difference between a complete frame and one that would have been a silent lie.
    """
    state = {
        "enabled": False,      # was a mirror consulted at all
        "used": False,         # did the store contribute to the ANSWER -- rows, or a definitive
                               # empty. False when it was opened and could not contribute, which
                               # is the negative control's whole claim.
        "path": None,          # which database, so a stale-mirror bug is traceable
        "reason": None,        # why not, when it was not used
        "days_considered": 0,  # calendar days the coverage query looked at
        "days_missing": [],    # trading days it does not hold -> a real gap, never silent
        "non_trading_days": [],  # weekends and seeded holidays -> absence here is an ANSWER
        "network_days": [],    # which days this call had to fetch from NSE to close the gaps
        "calendar_seeded": None,  # False means a weekday gap could not be proven either way
        "source": SOURCE_NETWORK,
    }
    state.update(overrides)
    return state

#: The columns a corporate-action back-adjustment restates *as prices*. ``Volume`` is deliberately
#: absent: it is a share count, not a rupee price, and it is restated separately by the rule below.
ADJUSTED_PRICE_COLUMNS = ("Open", "High", "Low", "Close")

#: The one column that carries the full adjusted series, and the only one ``auto_adjust=True``
#: removes. Named because three places now have to agree about whether it is in the frame --
#: :meth:`OHLCVEngine._history_columns` (which builds the list), the ``auto_adjust`` scaling (which
#: reads it), and the rounding step (which rounds it) -- and three string literals is three chances
#: for them to stop agreeing.
ADJ_CLOSE_COLUMN = "Adj Close"

#: The one share-count column, and the only column scaled by the **inverse** of the price factor.
#:
#: A share-count back-adjustment restates prices onto today's share count, so
#: ``price_adjusted = price / F`` for share-count factor ``F``. The same restatement has to be
#: applied to the share count, in the opposite direction, or the frame ends up describing two bars
#: in two different units: ``volume_adjusted = volume * F``. One then-share became ``F`` now-shares,
#: so a bar that traded ``V`` then-shares traded ``V * F`` now-shares' worth of stock. That is what
#: makes ``price * volume`` -- the rupee value traded -- invariant across the boundary, which is the
#: whole point of putting a bar on one share count.
#:
#: Measured on the real feed (RELIANCE, 2024-09-01..2024-11-16, 39 bars before and 14 after its
#: 1:1 bonus of ex-date 2024-10-28; run
#: ``uv run python <scratch>/measure_reliance_wide.py`` against ``nse.bhavcopy.bhavcopy_range``):
#:
#:     median Close   2924.90 -> 1305.47   ratio 0.446331   (the bonus, plus a soft session)
#:     median Volume  8132084 -> 11996392  ratio 1.475193   <- volume did NOT halve
#:     mean   Volume  8388982 -> 12883285  ratio 1.535739
#:
#: The direction is the finding. Had the published volume already been on the post-bonus share
#: count it would have fallen by ~2.2x, matching the halved price. It rose ~1.5x instead, so the
#: column mixes two share-count bases: pre-bonus bars are counted in then-shares, post-bonus bars
#: in now-shares. Leaving it alone while halving the price would understate the traded value of
#: every pre-bonus bar by exactly ``F`` -- a 2.0x step at the bonus, on a series where no other
#: event produces one. The correct test is therefore the invariant ``price * volume``, not
#: "did volume change".
VOLUME_COLUMN = "Volume"

#: Machine-readable price bases, recorded on every frame as ``attrs["price_basis"]``.
#:
#: Five sources on four different bases for one stock is the problem this vocabulary exists to
#: make visible: the values are self-describing and a consumer can branch on them without parsing
#: prose. Deliberately *not* called ``"yfinance_adjusted"``, because it is not yfinance parity --
#: no demerger, buy-back, rights issue or REIT per-unit distribution is applied, and no dividend
#: reaches O/H/L/C. The name states what was actually done.
PRICE_BASIS_AS_TRADED = "as_traded"
PRICE_BASIS_SHARE_COUNT_ADJUSTED = "as_traded_share_count_adjusted"
#: A vendor's own split/bonus-adjusted series, used whole. The spelling is the vendor's, copied
#: verbatim from ``bfinance.sources.price_provider.PRICE_BASIS``, so a frame bfinance built carries
#: the same basis label the source published rather than a paraphrase of it. It is a distinct
#: member because it is a *different promise* from :data:`PRICE_BASIS_SHARE_COUNT_ADJUSTED`: the
#: one says bfinance applied the share-count factor over the whole action history, the other says
#: the source applied splits and bonuses but NOT demergers and bfinance applied nothing further.
PRICE_BASIS_VENDOR_SPLIT_ADJUSTED = "as_traded_split_bonus_adjusted"
#: The synthetic path is not a price basis at all: Close and Volume are real Screener.in values and
#: Open/High/Low are *derived* from Close (previous close open, +/-0.2% envelope). It is named as
#: what it is rather than dressed up as an as-traded series.
PRICE_BASIS_SYNTHETIC = "screener_close_real_derived_ohlc_unadjusted"

# Key names a whole-market bhavcopy frame may carry the scrip identity under. The daily
# file lists every NSE symbol, so a range fetch is sliced down to one symbol by these.
_SYMBOL_KEYS = ("SYMBOL", "TICKER", "SECURITY", "SCIP_CODE", "SCIP CODE")


class RealOHLCUnavailableError(BFinanceError):
    """The real-OHLC source could not serve the request, so no bars are returned.

    Raised instead of falling back to fabricated Open/High/Low. An empty frame here would
    be indistinguishable from "this instrument has no data" and a fabricated frame would be
    indistinguishable from real data, so the default source fails loudly instead.
    """


class AdjustmentNotAvailableError(BFinanceError):
    """``auto_adjust=True`` was requested and this frame's ``Adj Close`` is not an adjusted series.

    The gate is on the PROVENANCE of the actions, not on the keyword: yfinance's own
    ``auto_adjust=True`` is implemented, in yfinance's shape, whenever NSE's ex-dated
    corporate-actions feed answered. It is raised when it could not, and there is nothing real
    to fall back on -- see :func:`_auto_adjust_refusal`, which names which of the three cases
    applies, because a refusal the caller cannot act on is a different failure from one they
    can.

    The Screener.in fiscal-year-end approximation used to be a fourth case and is not one any
    more: it is answered as-traded and labelled instead, because there the PRICE data is real
    and only the adjustment is missing. See :func:`_approximation_unadjusted_detail` and the
    ``bfinance_adjustment_applied`` key.
    """


def _localize_ist(df: pd.DataFrame) -> pd.DataFrame:
    """Return ``df`` sorted by a tz-aware Asia/Kolkata DatetimeIndex (yfinance NSE convention)."""
    df = df.copy()
    df.index = pd.to_datetime(df.index)
    if df.index.tz is None:
        df.index = df.index.tz_localize(IST)
    else:
        df.index = df.index.tz_convert(IST)
    df.index.name = "Date"
    df = df.sort_index()
    return df


def _select_symbol_rows(market: pd.DataFrame, symbol: str) -> pd.DataFrame:
    """Slice a whole-market bhavcopy frame down to one symbol.

    A daily bhavcopy file is ~3,600 rows covering the entire exchange, so the range is fetched
    once and filtered here rather than issuing one request per symbol. Tolerates a symbol
    column (``SYMBOL``/``TICKER``/...) or a symbol level on a MultiIndex; a frame carrying no
    symbol key at all is already scoped to a single instrument and is returned unchanged.

    **The probe, and why the normalisation still runs after it.** Measured here on a 939,861-row
    range frame with a pandas-3 ``str`` symbol column, the unguarded
    ``astype(str).str.strip().str.upper().eq(symbol)`` costs 515.7 ms, of which ``.str.upper()``
    is 238.6 ms and ``.str.strip()`` 195.0 ms -- both fold every row, although an NSE symbol
    column is upper-case and unpadded by construction. Comparing the column against the symbol
    costs 61.4 ms, so the probe runs first and a hit returns immediately (61.6 ms end to end,
    8.4x faster). A hit is a strict subset of what the normalisation would have matched -- a raw
    value equal to the already-normalised symbol needs neither stripping nor case folding -- so
    returning early cannot change the answer. A **miss is not an answer**: ``"  RELIANCE  "``
    and ``"Reliance"`` are exactly what the probe is blind to, so a miss falls through to the
    normalisation (643.0 ms on that frame) instead of returning the empty frame the probe alone
    would produce. The slower miss is deliberate and only paid where the answer is a miss anyway.
    """
    if isinstance(market.index, pd.MultiIndex):
        for level in market.index.names:
            if level is not None and str(level).strip().upper() in _SYMBOL_KEYS:
                market = market.reset_index(level=level)
                break
    key = next((c for c in market.columns if str(c).strip().upper() in _SYMBOL_KEYS), None)
    if key is None:
        return market
    column = market[key]
    # Both probes compare against the symbol, never against a re-cased copy of the column: a
    # column-wide `.str.upper()` is the 238.6 ms this probe exists to avoid.
    target = str(symbol).strip().upper()
    # Only an already-normalised `symbol` makes a raw hit a hit for the normalisation too; a
    # lower-case or padded argument keeps the original path exactly, over-match impossible.
    if target == symbol:
        hit = column.eq(target)
        if hit.any():
            return market.loc[hit]
        # A vendor that lower-cases its symbols is the one shape the as-is probe misses and a
        # second scalar comparison still catches, without folding the whole column.
        lowered = target.lower()
        if lowered != target:
            hit = column.eq(lowered)
            if hit.any():
                return market.loc[hit]
    return market.loc[column.astype(str).str.strip().str.upper().eq(symbol)]


def _dividend_adjustment_factor(
    df: pd.DataFrame,
    split_factor: pd.Series | None = None,
) -> pd.Series:
    """Cumulative DIVIDEND factor per bar, from the actions already merged into ``df``.

    factor(t) = product over dividends dated *after* t of (1 - D / prev_close).

    Two properties are deliberate, both measured against yfinance 1.7.0 rather than assumed:

    * **Only ex-dates inside the returned window can appear.** ``1 - D / prev_close`` needs the
      close on the trading day before the ex-date, and a bhavcopy range fetch stops at the
      requested ``end``. An ex-date past that boundary has no prev_close to divide by, and
      substituting a stale close from the end of the window would fabricate a factor -- so those
      dividends are left out and the omission is documented in the docstring of
      :meth:`OHLCVEngine.fetch_history` rather than papered over.
    * **It is read from the AS-TRADED ``Close``** (or, when ``Close`` is already vendor
      split-adjusted and ``split_factor`` is supplied, with ``D`` scaled into that same
      split-adjusted basis). The step is a ratio of two rupee amounts in the same basis,
      (prev_close - D) / prev_close, so it is scale-invariant: NSE's unadjusted rupee
      dividend against an as-traded prev_close gives the same number as a split-adjusted
      dividend against a split-adjusted prev_close.
    """
    factor = pd.Series(1.0, index=df.index)
    dividends = df.get("Dividends")
    if dividends is None or float(dividends.abs().sum()) == 0:
        return factor
    div_series = dividends.astype(float)
    if split_factor is not None:
        div_series = div_series * split_factor.reindex(df.index).fillna(1.0).astype(float)
    close = df["Close"].astype(float)
    prev_close = close.shift(1)
    prev_close = prev_close.where(prev_close > 0, close)
    step = 1.0 - div_series / prev_close
    return (factor * step.where(step > 0, 1.0))[::-1].cumprod()[::-1].shift(-1).fillna(1.0)


def _split_adjustment_factor(index: pd.DatetimeIndex, splits) -> pd.Series:
    """Cumulative SHARE-COUNT factor per bar, from the instrument's WHOLE action history.

    factor(t) = product over splits/bonuses dated *after* t of 1/S.

    This is the factor that belongs on the price columns, and it is the whole-history product
    rather than only the events that land inside the bar window. That distinction is the entire
    HDFCBANK case: its 1:1 bonus has an ex-date of 2025-08-26, so for a 2024-09..2024-11 request
    no event ever appears in the frame, and a window-only product is 1.0 for every bar while
    yfinance -- which serves split-adjusted prices for the whole series -- halves all 53 of them.
    A share-count event restates every earlier bar, so it must be read from the full history,
    which is exactly why :meth:`CorporateActionsEngine.resolve_actions_async` asks for the whole
    history rather than the caller's window.

    Note the sign: this is the factor prices are *multiplied* by, so a 1:1 bonus (ratio 2.0) gives
    0.5 on every earlier bar. Volume therefore takes its **reciprocal**; see :data:`VOLUME_COLUMN`.

    No price is needed to build it, so unlike the dividend factor this one is exact for ex-dates
    outside the returned window.
    """
    factor = pd.Series(1.0, index=index)
    if splits is None or getattr(splits, "empty", True) or not isinstance(index, pd.DatetimeIndex):
        return factor
    ratios = pd.to_numeric(splits, errors="coerce").dropna()
    ratios = ratios[ratios > 0]
    if ratios.empty:
        return factor
    dates = pd.DatetimeIndex(ratios.index)
    dates = (
        dates.tz_localize(index.tz) if dates.tz is None else dates.tz_convert(index.tz)
    )
    # side="left" -> first bar at or after the ex-date, so the prefix strictly BEFORE it (the
    # bars the event restates) is the part that carries 1/S. The ex-date bar itself does not.
    # Normalize both indices to identical nanosecond resolution before .asi8 comparison:
    # Parquet/DuckDB Lake frames arrive as datetime64[ms] (~1e12) while NSE corporate-actions
    # ex-dates arrive as datetime64[ns] (~1e18), which otherwise places every historical split
    # after every bar and divides current prices by the full cumulative split factor.
    idx_ns = index.as_unit("ns") if hasattr(index, "as_unit") else index
    dates_ns = dates.as_unit("ns") if hasattr(dates, "as_unit") else dates
    positions = np.searchsorted(idx_ns.asi8, dates_ns.asi8, side="left")
    multipliers = np.ones(len(index) + 1, dtype=float)
    for position, ratio in zip(positions, ratios.to_numpy(dtype=float)):
        if position > 0:
            multipliers[:position] *= 1.0 / ratio
    return pd.Series(multipliers[: len(index)], index=index)


def _incomplete_adjustment(
    symbol: str,
    extra: dict | None,
    df: pd.DataFrame | None = None,
) -> dict | None:
    """Describe the action classes the feed recorded that this engine declined to convert.

    Returns ``None`` when nothing was declined, else a dict carrying a machine-readable ``reason``,
    the symbol, the declined-row count, the full action-kind histogram, and a human ``detail``.
    The key lands on ``df.attrs["bfinance_adjustment_incomplete"]`` so a caller that asked for
    ``adjust_corporate_actions=True`` can detect an incomplete adjustment from the frame alone.

    Why a count is the signal, and not a price test
    ------------------------------------------------
    The obvious alternative -- look for a price move no applied factor explains -- was measured and
    does not work. On ITC's real 2025-01-06 demerger the as-traded close fell 8.0876%
    (481.60 -> 442.65) with the factor at exactly 1.000000, which looks like a clean detection.
    It is not: an 8% single-day fall is ordinary volatility, and
    :func:`bfinance.nse.corporate_actions.unexplained_price_jumps` at its documented 0.25 tolerance
    reports **no** jump for those bars. Catching the demerger that way needs a tolerance tight
    enough to false-positive on every earnings drop, and then the flag stops meaning anything. A
    price move cannot tell a demerger from a bad day; the feed's own record can, because the feed
    wrote the row down and :mod:`bfinance.nse.corporate_actions` classified it ``other`` and
    refused to make a factor of it.

    So the signal is the feed's own ``bfinance_actions_unconverted_rows``. The cost is precision,
    and it is a deliberate trade: that bucket holds declared-but-unpriceable rows that are not
    events at all (8,649 ``Annual General Meeting`` notices on the full 1995-2026 pull) alongside
    real skipped ones (90 demergers, 177 rights, 159 buy-backs, 843 interest payments). A symbol
    whose only declined rows are AGM notices is therefore reported incomplete too. That direction of
    error is the safe one -- a frame that says "possibly incomplete" when it was complete costs a
    consumer one attrs check, whereas the current behaviour costs them a silently wrong factor.
    Exposing the count and the histogram lets a consumer see how much of it is AGM noise.

    Ex-dates of the declined rows are **not** in here, because the feed does not pass them through
    :func:`~bfinance.market.corporate.CorporateActionsEngine.resolve_actions_async`: it forwards only
    the count. Naming the ex-date and the subject (ITC, 2025-01-06, "Demerger") needs one added key
    on the resolved-actions ``extra`` in ``bfinance/nse/corporate_actions.py``.

    A precise signal now exists upstream and would remove the AGM over-reporting: the parsed-events
    frame carries ``attrs["bfinance_structural_action_rows"]``, which counts demergers, buy-backs
    and rights issues rather than every declined row. It cannot be used yet, because
    :func:`~bfinance.nse.corporate_actions.actions_frame` does not propagate that key onto the
    collapsed frame that ``resolve_actions_async`` receives. Two lines -- propagate in
    ``actions_frame``, forward in the ``extra`` -- would let this report a demerger without
    condemning a symbol whose only declined rows are AGM notices.
    """
    if not extra:
        return None
    if "bfinance_structural_action_rows" in extra:
        structural = int(extra.get("bfinance_structural_action_rows") or 0)
        if structural <= 0:
            return None
        declined = int(extra.get("bfinance_actions_unconverted_rows") or structural)
    else:
        declined = int(extra.get("bfinance_actions_unconverted_rows") or 0)
        if declined <= 0:
            return None
        structural = declined
    raw_dates = extra.get("bfinance_structural_action_dates")
    in_window_dates: list[str] | None = None
    if raw_dates and df is not None and not df.empty:
        first_bar = pd.Timestamp(df.index[0])
        if first_bar.tzinfo is not None:
            first_bar_date = first_bar.tz_convert(IST).normalize().tz_localize(None)
        else:
            first_bar_date = first_bar.normalize()
        parsed_dates: list[str] = []
        has_unparseable = False
        for raw_dt in raw_dates:
            try:
                ex_ts = pd.Timestamp(raw_dt)
                if pd.isna(ex_ts):
                    has_unparseable = True
                    continue
                if ex_ts.tzinfo is not None:
                    ex_date = ex_ts.tz_convert(IST).normalize().tz_localize(None)
                else:
                    ex_date = ex_ts.normalize()
                if ex_date > first_bar_date:
                    parsed_dates.append(ex_date.strftime("%Y-%m-%d"))
            except Exception:
                has_unparseable = True
        if not parsed_dates and not has_unparseable:
            return None
        in_window_dates = sorted(set(parsed_dates))

    counts = dict(extra.get("bfinance_actions_event_counts") or {})
    result = {
        "reason": "unconverted_action_classes",
        "symbol": (symbol or "").upper() or None,
        "unconverted_rows": declined,
        "structural_action_rows": structural,
        "action_counts": counts,
        # The feed collapses every declined class into one ``other`` bucket, so this is the only
        # class name available. Reported next to the count so a consumer can see it is a bucket and
        # not a specific finding, rather than mistaking "other" for a diagnosis.
        "declined_action_classes": ["other"],
        "detail": (
            f"the corporate-actions feed recorded {declined} row(s) for "
            f"{(symbol or '').upper()} in a class this engine never converts into a factor "
            f"(buy-backs, rights, demergers, AGM notices, REIT/SML per-unit distributions), so "
            f"the share-count factor is incomplete for the window's prices. Measured on ITC's "
            f"real 2025-01-06 demerger: bhavcopy fell 8.0876% across the ex-date (481.60 -> "
            f"442.65) and the correct factor is 1.047332, but the factor applied is 1.000000. The "
            f"count cannot separate a demerger from an AGM notice, so this is conservative: it "
            f"over-reports rather than under-reports."
        ),
    }
    if in_window_dates is not None:
        result["structural_action_dates"] = in_window_dates
    elif raw_dates:
        result["structural_action_dates"] = [str(d) for d in raw_dates]
    return result


def _resample_ohlcv(df: pd.DataFrame, rule: str) -> pd.DataFrame:
    """Resample daily bars to weekly (Monday-labeled) or monthly bars."""
    saved_attrs = dict(df.attrs)
    if rule == "weekly":
        keys = df.index.normalize() - pd.to_timedelta(df.index.day_of_week, unit="D")
    else:
        tz = getattr(df.index, "tz", None)
        naive_idx = df.index.tz_localize(None) if tz is not None else df.index
        keys = naive_idx.normalize().to_period("M").to_timestamp()
        if tz is not None:
            keys = keys.tz_localize(tz)
    agg = {}
    for col in df.columns:
        if col == "Open":
            agg[col] = "first"
        elif col == "High":
            agg[col] = "max"
        elif col == "Low":
            agg[col] = "min"
        elif col in ("Close", "Adj Close"):
            agg[col] = "last"
        elif col == "Volume":
            agg[col] = "sum"
        elif col == "Dividends":
            agg[col] = "sum"
        elif col == "Stock Splits":
            agg[col] = lambda s: float(s[s > 0].prod()) if (s > 0).any() else 0.0
        else:
            agg[col] = "max"
    out = df.groupby(keys).agg(agg)
    out.index.name = "Date"
    out = out.sort_index()
    if "Volume" in out.columns:
        out["Volume"] = out["Volume"].fillna(0).astype(np.int64)
    out.attrs = saved_attrs
    return out


#: Coarseness order, so "delivered is coarser than requested" is a comparison and not a
#: guess. ``None`` is not in here: an interval that cannot be determined is a third thing,
#: neither finer nor coarser, and it must not be silently treated as the finest.
_INTERVAL_RANK: dict[str, int] = {"1d": 0, "1wk": 1, "1mo": 2}


def _infer_bar_interval(index) -> str | None:
    """
    The bar spacing a frame actually carries, read off its own index, or ``None``.

    Why this exists: the close-only Screener feed changes granularity with window length
    and nothing in the request says which you got. Measured on RELIANCE, same
    ``interval="1d"`` call, screener.in route:

        period=1mo    20 rows   median gap 1 day    daily
        period=6mo   122 rows   median gap 1 day    daily
        period=1y    247 rows   median gap 1 day    daily
        period=2y    105 rows   median gap 7 days   weekly
        period=5y    262 rows   median gap 7 days   weekly

    So a caller asking for daily bars silently receives weekly ones past roughly eighteen
    months, with no column, attribute or warning to say so. Any indicator, volatility
    estimate or backtest then changes meaning at that boundary without changing shape.

    The median is used rather than the minimum because a daily equity series legitimately
    contains 3-day gaps across weekends and holidays; the mode of trading-day spacing is
    the signal, and the minimum would read a Friday-to-Monday pair as weekly.

    Fewer than three bars cannot establish a spacing, and ``None`` is returned rather than
    guessing from one gap, which would classify a two-bar frame by noise.
    """
    idx = pd.DatetimeIndex(index)
    if idx.hasnans or len(idx) < 3:
        return None
    gaps = pd.Series(idx).diff().dt.days.dropna()
    if gaps.empty:
        return None
    median_gap = float(gaps.median())
    if median_gap <= 1.5:
        return "1d"
    if median_gap <= 9.0:
        return "1wk"
    if median_gap <= 40.0:
        return "1mo"
    return None


def _interval_mismatch_detail(requested: str, delivered: str | None) -> str | None:
    """
    A sentence naming the coarser-than-requested case, or ``None`` when there is none.

    The published reason this does not raise: the values are real, only the granularity
    is coarser than asked, so a caller who genuinely wants five years at weekly
    resolution is served correctly by the same call. Refusing would break that legitimate
    use to prevent a misuse the caller can now see. What it must never be is silent, so
    the frame carries the key, the sentence, and a logged warning.
    """
    if delivered is None or requested not in _INTERVAL_RANK or delivered not in _INTERVAL_RANK:
        return None
    if _INTERVAL_RANK[delivered] <= _INTERVAL_RANK[requested]:
        return None
    return (
        f"the feed delivered {delivered} bars while interval={requested!r} was requested. "
        f"The Screener.in chart route coarsens with window length, so a longer request "
        f"silently yields fewer, wider bars. This frame is REAL but is not the resolution "
        f"you asked for: any per-bar indicator, ATR, or backtest computed on it changes "
        f"meaning. Ask for interval={delivered!r} if that is what you wanted, or use "
        f"ohlc='bhavcopy' for real daily bars (from 2024-01-01, the archive floor)."
    )


# --------------------------------------------------------------------------------------
# auto_adjust: yfinance's own answer, and the three conditions under which bfinance refuses it.
#
# yfinance 1.7 DEFAULTS auto_adjust to True and answers it the only way it can: scale the four
# price columns by ``Adj Close / Close`` and drop "Adj Close" (see yfinance's own
# ``utils.auto_adjust``). bfinance already carries that exact series -- O/H/L/Close on the
# cumulative share-count factor and "Adj Close" on that plus the dividend factor, from NSE's
# own ex-dated corporate-actions feed -- so accepting True is applying a real adjustment in
# yfinance's shape, not inventing a number, and bfinance now DEFAULTS to it (pinned by
# tests/test_adjust_default_drift.py) so that a bfinance caller who says nothing gets
# yfinance's column set rather than a superset of it.
#
# The refusal below is a gate on the PROVENANCE of the actions, not on the keyword, and
# provenance is the only axis it draws. Measured live on 2026-09-30 over the default path:
# NTPC, RELIANCE, WIPRO and CIPLA all carry ``bfinance_corporate_actions_applied = False``
# (the feed recorded AGM notices / buy-backs in a class that is never converted into a
# factor) and NONE of them refuses -- ``Adj Close`` came from the real ex-dated feed, so
# scaling by it is sound and the residual gap is disclosed by
# ``bfinance_adjustment_incomplete`` instead of thrown away.
#
# THE APPROXIMATION IS NOT ONE OF THE THREE, and that is a measured correction rather than a
# relaxation. NSE's corporate-actions feed has no index for ETFs, so MAFANG, HNGSNGBEES and
# NIFTYBEES all degrade to Screener.in's fiscal-year-end approximation, and this gate used to
# RAISE on all three. Measured on the same default call that returned 21 real bars for each of
# NTPC, RELIANCE, WIPRO, CIPLA and INDGN, an operator holding a mixed equity + ETF portfolio
# got an exception for every ETF. The price data is not missing there -- the ADJUSTMENT is, and
# the two are different failures: refusing returned NOTHING where the caller previously had real
# prices, and yfinance returns a frame for the same symbols, so the refusal was also a parity
# divergence. So the approximation is answered UNADJUSTED and labelled -- see
# :func:`_approximation_unadjusted_detail` and the ``bfinance_adjustment_applied`` key -- and the
# implied ratio is NOT multiplied into the prices. What is still refused is where there is
# genuinely nothing to return: a derived-O/H/L frame, an empty frame, and no ex-dated feed at
# all.
# --------------------------------------------------------------------------------------


def _auto_adjust_refusal(
    symbol: str,
    *,
    synthetic: bool,
    actions: bool,
    actions_source: str | None,
    actions_detail: str,
) -> str | None:
    """
    Why ``auto_adjust=True`` cannot be answered honestly on this call, or ``None`` when it can.

    The distinction this draws is "no adjustment available" against "adjustment available but
    the caller refused it". yfinance's ``auto_adjust=True`` is the second case and it is
    implemented; the first still refuses, because scaling Open/High/Low/Close by an
    ``Adj Close`` that is not an adjusted series would restate history with a number that
    never existed -- the one output this package exists to not produce.

    **Three** refusing cases, and the fourth one that used to be here is not one of them any
    more. The Screener.in fiscal-year-end approximation carries no share-count data and its
    dividend dates run 4-5 months late, so the ratio it implies is a guess; that guess is still
    never multiplied into a price column, but the frame is no longer THROWN AWAY for having it.
    It is returned as-traded, with ``Adj Close`` dropped so the column set is yfinance's either
    way, and with the gap published on the frame -- see
    :func:`_approximation_unadjusted_detail`. Measured, and it is the reason: this refusal made
    every ETF in a mixed portfolio raise while holding 21 real bars, which is a worse answer
    than an unadjusted price and is not what yfinance returns for the same symbol. The three
    that remain are the ones where the call would have to invent the frame itself -- derived
    O/H/L, no bars at all, and no ex-dated feed to scale by.

    ``actions=False`` is NOT one of the refusing cases any more. It used to be, and that was
    wrong in the same way the old default was: yfinance's ``auto_adjust`` does not depend on
    its own ``actions`` flag (there, ``actions`` decides only whether Dividends / Stock Splits
    are published -- the Adjusted Close the scaling reads is fetched either way). Gating the
    feed on ``actions`` alone made ``download()`` and ``Tickers.history()``, both of which
    default ``actions=False``, answer their own new ``auto_adjust=True`` default with a
    silently EMPTY frame: measured, ``bfinance.download(["NTPC", "RELIANCE"], period="5d")``
    returned shape ``(0, 0)`` while the same call with ``actions=True`` returned 7 columns.
    The caller now resolves the actions feed whenever EITHER flag asks for it -- see
    ``fetch_actions`` in :meth:`OHLCVEngine.fetch_history` -- and ``actions`` alone decides
    whether the two action columns are published. The branch is kept so the "no actions at
    all" wording still names itself if this gate is ever reached without either flag.

    Every message names WHICH of the cases it is. "It did not work" is not actionable; "no
    corporate-actions feed with real ex-dates answered" is. The approximation, which used to be
    the fourth case here, is the one that is answered rather than refused, and its sentence lives
    in :func:`_approximation_unadjusted_detail` so the log and the frame carry the same words.
    """
    if synthetic:
        return (
            f"{symbol}: auto_adjust=True is refused on ohlc='synthetic'. That path reads the "
            f"close-only Screener.in chart feed and DERIVES Open/High/Low from Close, and it is "
            f"never back-adjusted, so its 'Adj Close' is not an adjusted series: there is no "
            f"adjustment factor to apply, and scaling an invented high/low by one would invent "
            f"the rest of the bar too. Use ohlc='bhavcopy' (the default), which reads the real "
            f"NSE archive and does carry ex-dated corporate-actions factors."
        )
    if not actions:
        return (
            f"{symbol}: auto_adjust=True is refused because neither actions=True nor "
            f"auto_adjust=True asked for a corporate-actions series, so 'Adj Close' is not an "
            f"adjusted series and scaling Open/High/Low/Close by Adj Close / Close would fabricate "
            f"history rather than restore it. Pass actions=True or auto_adjust=True to ask for "
            f"the adjustment."
        )
    if actions_source in (None, ACTIONS_SOURCE_NONE):
        return (
            f"{symbol}: auto_adjust=True is refused because no corporate-actions feed with real "
            f"ex-dates answered, so 'Adj Close' is not an adjusted series and scaling "
            f"Open/High/Low/Close by Adj Close / Close would fabricate history rather than "
            f"restore it. attrs['bfinance_actions_source'] reads {ACTIONS_SOURCE_NONE!r} on the "
            f"auto_adjust=False frame this same call would have returned. {actions_detail}"
        )
    return None


#: The two keys that answer "were the four price columns restated on THIS call", as distinct from
#: ``bfinance_corporate_actions_applied``, which answers "does this frame claim a COMPLETE
#: corporate-actions adjustment". Module constants so a consumer, a test and this module all spell
#: them identically, and so a rename is a one-line edit the compiler then forces everywhere -- the
#: rule :data:`PRICE_SOURCE_ATTR` follows.
#:
#: The two disagree on purpose, and both disagreements are real states rather than bugs. A factor
#: that WAS applied but is not the whole factor (ITC's real 2025-01-06 demerger) reads ``True``
#: here and ``False`` there: the data was restated, and the frame does not claim to be complete.
#: A frame returned as-traded under an ``auto_adjust=True`` request reads ``False`` in BOTH, and
#: says why in the detail key.
ADJUSTMENT_APPLIED_ATTR = "bfinance_adjustment_applied"
ADJUSTMENT_APPLIED_DETAIL_ATTR = "bfinance_adjustment_applied_detail"


def _approximation_unadjusted_detail(
    symbol: str,
    *,
    auto_adjust: bool,
    actions_source: str | None,
    actions_detail: str,
) -> str:
    """
    Why this call is answered UNADJUSTED rather than refused, or ``""`` when it is not that case.

    The one case: ``auto_adjust=True`` on a frame whose actions series is the Screener.in
    fiscal-year-end approximation. It returns a sentence and nothing else, and the caller
    publishes it on ``attrs[ADJUSTMENT_APPLIED_DETAIL_ATTR]``, sets
    ``attrs[ADJUSTMENT_APPLIED_ATTR] = False`` and skips every scaling step. So the three facts
    travel together: the prices are unadjusted, the caller is told why, and the caller is told
    what to pass instead.

    Why a disclosure rather than the refusal it replaces
    ----------------------------------------------------
    Refusing hands back NOTHING where the caller previously had real prices, and that cost was
    measured: on the default call that returns 21 real bars for each of NTPC, RELIANCE, WIPRO,
    CIPLA and INDGN, MAFANG, HNGSNGBEES and NIFTYBEES raised
    ``AdjustmentNotAvailableError``. A mixed equity + ETF portfolio therefore lost its ETFs
    entirely. The missing thing on those three is the ADJUSTMENT, not the price data: NSE's
    corporate-actions feed has no index for an ETF, so the approximation is consulted, and it
    carries no share-count data at all. yfinance returns a frame for the same symbols, so
    refusing is also a parity divergence on the one axis this package exists to match.

    The disclosure moves the lie from "silently adjusted" to "explicitly not adjusted", which is
    the direction this repo accepts everywhere else: ``attrs`` plus a logged warning, never a
    raise over a good price feed, never a silent degradation. What it does NOT do is let the
    approximation anywhere near a price. The implied ratio is not applied, and that is said here
    and at the two places in the caller that skip the scaling, so a later edit cannot
    reintroduce it by accident.

    ``auto_adjust=False`` is named in the message as the escape because it is the one keyword
    that changes what comes back: it keeps ``Adj Close`` and this frame's labelled
    approximation, which is what a caller who wants the dividend series rather than the price
    series is asking for.
    """
    if not auto_adjust or actions_source != ACTIONS_SOURCE_SCREENER:
        return ""
    return (
        f"{symbol}: auto_adjust=True is ANSWERED UNADJUSTED rather than refused, because the "
        f"corporate-actions series behind this frame is the Screener.in fiscal-year-end "
        f"approximation and not a real ex-dated feed "
        f"(attrs['bfinance_actions_source'] == {ACTIONS_SOURCE_SCREENER!r}). That series dates "
        f"its dividends at fiscal year end, 4-5 months after the true ex-date, and carries NO "
        f"share-count data at all, so there is no real adjustment factor here to apply -- what is "
        f"missing is the adjustment, not the prices. Open/High/Low/Close below are the as-traded "
        f"prints exactly as the archive returned them, and 'Adj Close' has been dropped so the "
        f"column set is still yfinance's own. The ratio the approximation implies was NOT "
        f"multiplied into the prices: a guess with the right shape is still a guess, and "
        f"restating four price columns by one is the one output this package exists to not "
        f"produce. Pass auto_adjust=False to keep 'Adj Close' and this frame's labelled "
        f"approximation instead. {actions_detail}"
    )


# --------------------------------------------------------------------------------------
# The window the caller asked for, and the window the archive can hold.
#
# BHAVCOPY_FIRST_DATE is a real upstream limit, so clamping to it is correct. What was not
# correct was clamping SILENTLY: period='max' and period='5y' both resolved to 2024-01-01 and
# came back as a frame with a perfect schema, a plausible bar count and no warning in the
# object at all. A caller cannot tell a truncated window from a complete one by looking at the
# values, which is the same defect class as the missing bar-interval label -- so the frame now
# carries it, on the populated frame and the empty one alike.
# --------------------------------------------------------------------------------------


def _window_truncation_detail(requested_start, floor) -> str:
    """
    The one sentence naming the requested window and what was delivered instead.

    One function, so the log line and ``attrs`` carry the same text and cannot drift apart --
    the same rule :func:`_interval_mismatch_detail` follows for the bar-spacing case.
    """
    return (
        f"the requested window starts {requested_start.date()}, but the NSE bhavcopy archive "
        f"only publishes a full O/H/L tape from {floor.date()} (BHAVCOPY_FIRST_DATE), so the "
        f"request was clamped to that floor. The bars this frame holds are real and complete "
        f"for the range they cover, and no bar was invented to cover the gap. The frame is "
        f"therefore SHORTER than the request asked for while carrying a correct schema and a "
        f"plausible bar count, so nothing in the values alone reveals it -- which is why it "
        f"publishes attrs['bfinance_window_truncated']. Ask for start= within the floor, or use "
        f"ohlc='synthetic' (real Close and Volume, derived O/H/L) for older history."
    )


def _window_truncation_record(requested_start, floor) -> dict:
    """
    ``{"truncated": bool, "detail": str}`` for one history call, published on both frames.

    Built inside the two readers that actually clamp rather than recomputed from the caller's
    arguments. A second copy of that comparison would be a second source of truth, and the day
    the two disagreed the published flag would be describing a clamp that never happened.
    """
    if requested_start is None or floor is None or requested_start >= floor:
        return {"truncated": False, "detail": ""}
    return {"truncated": True, "detail": _window_truncation_detail(requested_start, floor)}


# --------------------------------------------------------------------------------------
# The price-source cascade: the seam, the request vocabulary, and the four attrs keys.
#
# WHAT IS HERE AND WHY IT IS OPT-IN
# --------------------------------------------------------------------------------------
# :mod:`bfinance.sources.cascade` is a complete, tested, multi-source failover engine for price
# history: a try-order, a health ledger, a price-basis check that never spends a request on a
# source that cannot serve the requested basis, and an attempt list. It was not on this path, so a
# ``history()`` call could not fail over even in principle, and the machinery was unreachable from
# the public API.
#
# It is wired in here **opt-in**, and the reason is a measurement rather than caution. The four
# price sources are on three different bases, and they are not interchangeable: HDFCBANK's close
# is exactly 0.5x the bhavcopy's on all 62 sessions of 2024-12-16..2025-03-13, a 1:1 bonus
# back-applied, because the one vendor back-adjusts and the exchange print does not. A default that
# failed over between them would produce a series containing a move that never happened, so the
# try-order is chosen per call by ``source=``/``sources=`` rather than baked in here.
#
# What the cascade changes is the *vendor*, never the bar shaping and never the basis of the
# answer. The winner's frame is used whole, and its real basis is published. Nothing is blended
# and nothing is invented: :func:`bfinance.sources.cascade.is_empty_payload` already treats an
# empty frame as a failure rather than as data, and this module refuses that frame again on its
# own terms before touching it.
#
# FOUR ATTRS KEYS, and why they are four and not one
# --------------------------------------------------------------------------------------
# Failover is **loud in attrs, quiet in the return type**: the caller gets an ordinary DataFrame
# and reads the provenance off it. The keys are separate because the four questions are separate,
# and one packed dict would make a consumer parse prose to find a boolean it branches on.
#
# * ``bfinance_price_source`` -- the winning **vendor**, read off the registry row that served.
#   Distinct from ``bfinance_source``, which is the TRANSPORT (``network``/``mirror``/
#   ``mirror+network``) and whose vocabulary is a published contract that this change does not
#   touch. A frame can be real bhavcopy and have been read off disk a week ago; "which vendor
#   printed this" and "how stale can it be" are different questions.
# * ``bfinance_price_source_attempts`` -- every source considered, asked or not, with its outcome.
# * ``bfinance_price_source_degraded`` -- ``True`` only when a source ahead of the winner was
#   **asked and failed**. A source skipped because it cannot serve the requested basis is the
#   system working, and counting it here would train callers to ignore the flag.
# * ``bfinance_price_source_detail`` -- one sentence naming what was tried and what failed.
#
# All four are set on the populated frame AND the empty one, because a frame with no bars is
# exactly the frame a consumer is most likely to treat as "nothing went wrong".

#: The capability the registry publishes daily prices under. Spelled once because it appears in
#: the routing call, in the validation error, and in whatever refusal the cascade raises.
PRICE_CAPABILITY = "price_history"

#: The registry row whose values are the exchange print. Named here rather than left as a bare
#: string in the comparison that routes a mirror-free frame, so the assertion in
#: :meth:`OHLCVEngine._price_source_record` cannot drift from the row it is asserting about.
BHAVCOPY_SOURCE = "nse-bhavcopy"

#: The basis an unqualified request is routed on, as the registry spells it. bfinance post-processes
#: the bars it is handed -- it applies the share-count factor itself -- so it needs an UNADJUSTED
#: series to start from. It is also the only price basis in the default registry with real
#: redundancy (``nse-bhavcopy`` and ``marketlens-close``), so it is the one a failsafe can fail
#: over on at all. A bare string rather than a :class:`~bfinance.sources.model.Basis` because this
#: module must not import :mod:`bfinance.sources` at module level
#: (``tests/test_public_surface.py`` requires ``import bfinance`` not to pull that layer in), and
#: because the comparison that needs it is a string comparison on a value the cascade returned.
DEFAULT_PRICE_BASIS = "as_traded"

#: The four attrs keys. Module constants so a consumer, a test and this module all spell them
#: identically, and so a rename is a one-line edit that the compiler then forces everywhere.
PRICE_SOURCE_ATTR = "bfinance_price_source"
PRICE_SOURCE_ATTEMPTS_ATTR = "bfinance_price_source_attempts"
PRICE_SOURCE_DEGRADED_ATTR = "bfinance_price_source_degraded"
PRICE_SOURCE_DETAIL_ATTR = "bfinance_price_source_detail"


@dataclass(frozen=True)
class PriceSourceRouter:
    """
    The injection seam: how :class:`OHLCVEngine` reaches the source cascade, and what it may
    substitute for it.

    Exists because of a concrete measurement, not a preference. Roughly 130 offline call sites
    across ten test files construct ``OHLCVEngine(screener_client, corporate_actions_client=...)``
    and stub those two objects directly, because that is the only door into this engine today.
    :func:`bfinance.sources.cascade.load_provider` does ``importlib.import_module(spec.module)`` at
    **call time**, so the moment the cascade is on the path every one of those stubs is bypassed
    and the offline suite starts reaching the real NSE. The seam is added before the cascade is
    switched on for exactly that reason: it is what keeps "no regression" checkable instead of
    aspirational.

    Every field is optional and the default is the real thing, so ``PriceSourceRouter()`` and
    ``None`` behave identically. What the router does **not** do is change the shipped default:
    with no router and no ``source=``/``sources=``, :meth:`OHLCVEngine.fetch_history` still calls
    :meth:`_fetch_bhavcopy_bars` directly and no registry is consulted at all.

    Attributes:
        registry: A :class:`bfinance.sources.registry.Registry` to route against. ``None`` uses
            :data:`bfinance.sources.registry.DEFAULT`, so the real try-order and the real
            basis-eligibility rules are what a test exercises by default.
        fetch: ``(spec, request) -> value``, the same contract as
            :func:`bfinance.sources.cascade.resolve`'s ``fetch``. It may raise, and a raise is a
            fall-through rather than a failure of the call, which is what makes a stub the
            failover case. ``None`` lets the cascade import each row's module at call time.
        health: A :class:`bfinance.sources.health.HealthLedger`. ``None`` uses the process-wide
            one, which learns from real failures -- and which a test must therefore override, or
            one test's recorded failure reorders a later test's try-order.
    """

    registry: Any | None = None
    fetch: Any | None = None
    health: Any | None = None


def resolve_price_source_names(
    source: str | None = None,
    sources: Sequence[str] | None = None,
    registry: Any | None = None,
) -> tuple:
    """
    The ordered, de-duplicated price-source names a call asked for, validated up front.

    Refused **before any request is spent**, for the same reason an unrecognised ``ohlc`` or
    ``period`` is: a source name is knowable locally, so discovering it is invalid by asking a
    vendor. ``tests/test_silent_fallbacks.py::test_download_rejects_before_doing_any_work`` pins
    that *timing* for ``download()``, and this is the same guarantee for a price source -- one
    typo must not cost one request per symbol in a 5,000-symbol batch.

    ``source=`` and ``sources=`` are merged rather than treated as alternatives, in that order, with
    duplicates collapsed. ``source="nse-bhavcopy", sources=["nse-bhavcopy"]`` is redundant rather
    than contradictory, and raising on it would be refusing a call with one unambiguous meaning.
    Two *different* names is not redundant, and the merged order is the try-order, so it is
    accepted and honoured.

    Returns:
        The names in the order they would be tried. Empty when the caller named none, which is
        the signal that the direct path is in force and the registry must not even be imported.

    Raises:
        ValueError: a name is not registered for ``"price_history"``. A
            :class:`bfinance.sources.errors.SourceCapabilityError` would also be defensible, but
            this is a caller bug in a caller-facing argument, and :class:`ValueError` is what the
            neighbouring ``ohlc`` and ``period`` refusals raise, so one ``except`` covers all three.
    """
    ordered: list[str] = []
    for candidate in ((source,) if source is not None else ()) + tuple(sources or ()):
        name = str(candidate).strip()
        if name and name not in ordered:
            ordered.append(name)
    if not ordered:
        # Nothing named. Returning here rather than importing the registry is deliberate: with no
        # source selected the direct path runs, and `tests/test_public_surface.py` requires that
        # `import bfinance` not pull this layer in.
        return ()

    from bfinance.sources.registry import DEFAULT  # lazy: opt-in isolation

    reg = DEFAULT if registry is None else registry
    registered = tuple(reg.names_for(PRICE_CAPABILITY))
    unknown = [name for name in ordered if name not in registered]
    if unknown:
        raise ValueError(
            f"price source(s) {unknown} are not registered for {PRICE_CAPABILITY!r}. "
            f"Registered, in try-order: {list(registered)}.\n\n"
            f"Named here, before any request: a source name is a local vocabulary, so spending a "
            f"request to discover it is invalid is the one outcome this package will not produce. "
            f"Note that a name is not a promise of availability -- pass several with sources= and "
            f"the cascade tries them in order, and attrs['{PRICE_SOURCE_ATTR}'] on the returned "
            f"frame names the one that actually answered."
        )
    return tuple(ordered)


def _price_cache_or_default(price_cache):
    """Deprecated in v3: LakeClient replaces FrameStore/PriceCache; only honour an explicit caller cache."""
    return price_cache


#: How far back the immutable boundary looks for a trading day. Any seven consecutive days hold at
#: least five Mon-Fri days, so the newest one strictly before today is always inside the span.
_BOUNDARY_LOOKBACK = pd.Timedelta(days=7)


def _ist_today() -> pd.Timestamp:
    """
    Today on the exchange's own clock: midnight, IST.

    Midnight rather than the wall clock because every date this is compared against is a *date* -- a
    bar's index value, a window end, an archive file's name -- and a boundary derived from a time of
    day would move at noon while all of those stayed still. For the five and a half hours by which
    IST leads UTC it is also the day NSE itself is on, which is the only one a publish schedule can
    mean.
    """
    return pd.Timestamp.now(tz=IST).normalize()


def _immutable_boundary(on: pd.Timestamp | None = None) -> pd.Timestamp | None:
    """
    The newest day whose archive file is final: the last Mon-Fri strictly before ``on`` (or today).

    This is the line the frame cache is drawn at, and it is drawn exactly where
    :class:`~bfinance.cache.frame_store.FrameStore` already refuses to go. That store will not hold a
    window whose end is today or later, and it is right not to: today's file does not exist until NSE
    publishes it after the close, so a frame that reached today would be a moment of a session
    wearing the shape of a final one. Everything strictly before today is the other way round -- a
    published day's file never changes -- which is what makes that half of a window cacheable at all.

    "Yesterday" is not how that boundary is spelled, and the ordinary cases that break it are the
    weekend and the day after a holiday: on a Monday, yesterday is a Sunday; the day after a holiday,
    yesterday is a day with no session. Both are days NSE never publishes, so a prefix ending there
    would be filed under a window whose last day can never be present. On the weekend reading that
    matters: Saturday, Sunday and the Monday after them all resolve to the *same* Friday, so a row
    stored on Saturday is still looked up by the same key on Monday, where one day's worth of shift
    would have missed it.

    The calendar asked here is the same one the archive walk itself uses
    (:func:`bfinance.nse.bhavcopy.iter_trading_days`: Mon-Fri, holidays kept as candidates), so the
    two cannot disagree about which days cost a request. It is not a holiday calendar and does not
    pretend to be one: a holiday stays a candidate and is still discovered by the walk's own 404.

    ``None`` means no boundary is knowable -- the archive module is absent from this build, or the
    calendar answered with nothing -- and every caller must then behave as though the cache were not
    there rather than guess a day.
    """
    if iter_trading_days is None:  # no archive calendar in this build: never guess one
        return None
    stamp = _ist_today() if on is None else pd.Timestamp(on)
    if stamp.tzinfo is None:
        stamp = stamp.tz_localize(IST)
    stamp = stamp.tz_convert(IST).normalize()
    days = iter_trading_days(
        (stamp - _BOUNDARY_LOOKBACK).date(), (stamp - pd.Timedelta(days=1)).date()
    )
    return None if not days else pd.Timestamp(days[-1], tz=IST)


def _prefix_and_tail(
    prefix: pd.DataFrame, tail: pd.DataFrame, *,
    boundary_iso: str, start_iso: str, end_iso: str,
) -> pd.DataFrame:
    """
    The cached immutable prefix and the freshly fetched tail, as one frame for the requested window.

    ``prefix`` lies inside ``start..boundary`` by construction: :meth:`FrameStore.read` refuses a row
    whose bars do not answer the key it is filed under (``_bars_lie_inside_the_window``, which cites
    this window as the reason it compares ISO strings), and a refused row reaches this path as the
    live read it stood in for. ``tail`` is the live read of the days after the boundary, so the two
    halves are disjoint and the result is the window's own series rather than two stitched readings.

    Two things below are load-bearing and neither is decorative:

    * **The attrs are re-asserted after the concatenation.** ``pd.concat`` keeps ``attrs`` only when
      every input carries the *same* one and answers ``attrs == {}`` otherwise, silently: measured on
      pandas 3.0.5, equal attrs survive, one differing key and the result is empty -- no exception,
      and nothing in the result saying the provenance was dropped. The two halves of a split window
      are exactly a case that disagrees: two walks, two instants, and a record covering a single day
      of one span. The prefix's attrs are the base because the prefix is the whole-window read's own
      slice, so ``bfinance_provenance``, ``price_basis``, ``bfinance_series`` and the rest survive
      whole instead of vanishing into an empty dict.
    * **The window keys are restated for the *requested* window.** The stored prefix's record
      describes the walk that stored it -- the same walk for the rest of the session, an earlier one
      afterwards -- and the tail's describes the tail. So ``bfinance_requested_start``,
      ``bfinance_requested_end`` and ``bfinance_candidate_trading_days`` are computed again for
      ``start_iso..end_iso``, and the archive's missing-dates record is the union of the prefix's
      entries up to the boundary that prefix is filed under with the tail's, which re-observed every
      day after the boundary. Two failure directions, and the union is what closes both. A stored
      entry *later* than that boundary is either this session's own slice -- the walk that wrote the
      row read a window that reached today, and recorded a day its own payload does not reach -- or a
      row written by something else; either way the tail re-observed those days on this call, so its
      word wins, and a record naming a day this call is holding a bar for would be a shortfall claim
      about data that is not missing. An entry *inside* the boundary is kept, and has to be: the
      tail's walk starts the day after it and can never see those days again, so dropping the entry
      would lose a hole the frame still has.

    An empty tail is dropped rather than concatenated: an empty frame is not neutral in
    ``pd.concat`` -- measured on pandas 3.0.5, concatenating one turns the real value columns into
    ``object`` and moves the index from second to nanosecond resolution, so the merged frame stops
    being the frame a cold read produces -- and no caller has a reason to accept that for a half with
    no bars in it. (The prefix is never empty here: the store refuses to keep one.) A duplicate date
    would mean the halves overlapped, which their windows make impossible for a read that observed
    its span; it is resolved the way :func:`bfinance.nse.bhavcopy.bhavcopy_range` resolves one, the
    later copy winning, and said out loud, because no legitimate writer of either half produces it.
    """
    if not len(tail):
        merged = prefix.copy()
    else:
        merged = pd.concat([prefix, tail])
        if merged.index.duplicated().any():
            repeated = int(merged.index.duplicated(keep="last").sum())
            logger.warning(
                "Frame cache: %d bar date(s) appeared in both halves of the split window %s..%s; "
                "the later read wins. The stored prefix is only ever a walk's own slice of that "
                "window, so an overlap means the row was written by something else.",
                repeated, start_iso, end_iso,
            )
            merged = merged[~merged.index.duplicated(keep="last")]
        merged = merged.sort_index(kind="stable")

    attrs = dict(prefix.attrs)
    attrs["bfinance_requested_start"] = start_iso
    attrs["bfinance_requested_end"] = end_iso
    attrs["bfinance_candidate_trading_days"] = len(iter_trading_days(start_iso, end_iso))
    recorded = attrs.get(BHAVCOPY_MISSING_DATES_ATTR) or []
    attrs[BHAVCOPY_MISSING_DATES_ATTR] = sorted(
        {str(day)[:10] for day in recorded if str(day)[:10] <= boundary_iso}
        | {str(day)[:10] for day in (tail.attrs.get(BHAVCOPY_MISSING_DATES_ATTR) or [])}
    )
    merged.attrs = attrs
    return merged


def _empty_symbol_rows(market: pd.DataFrame | None) -> pd.DataFrame:
    """
    No rows for one symbol, as a frame the merge and the cache know what to do with.

    The one caller is a split window's tail, whose emptiness is an ordinary answer rather than a
    failure -- a weekend, a holiday, the hours before the close. It is built rather than sliced
    because the market frame that answered nothing may have no columns at all (an archive client
    that 404'd every candidate day answers with an empty frame, not with a schema), and slicing a
    schema-less frame would leave the caller holding a shape no other read produces.

    The market frame's attrs are carried deliberately: they are this read's record of what it
    observed, the 404'd candidate days among them, and that record is what the missing-dates union
    needs from an empty tail.
    """
    market_columns = None if market is None else getattr(market, "columns", None)
    # ``list(...)`` and never a truthiness test: a pandas ``Index`` answers ``bool()`` with a
    # ValueError, so "does this frame have columns" has to be asked about the list instead.
    columns = list(market_columns) if market_columns is not None else []
    columns = columns or ["Open", "High", "Low", "Close", VOLUME_COLUMN]
    frame = pd.DataFrame(
        index=pd.DatetimeIndex([], dtype="datetime64[ns, Asia/Kolkata]", name="Date"),
        columns=columns,
    )
    frame.attrs.update(dict(getattr(market, "attrs", {}) or {}))
    frame.attrs["bfinance_synthetic_ohlc"] = False
    return frame


class OHLCVEngine:
    """
    Historical OHLCV data builder converting deep price feeds into yfinance-identical DataFrames.

    Provenance is per-source and recorded in ``df.attrs["bfinance_synthetic_ohlc"]``:

    - ``ohlc="bhavcopy"`` (default): Open/High/Low/Close/Volume are real, published daily
      values from the NSE bhavcopy archive. Flag is ``False``.
    - ``ohlc="synthetic"`` (explicit opt-in): Close + Volume are real values from the
      close-only Screener chart API, but Open/High/Low are synthesized from Close
      (previous close open, +/-0.2% envelope) and the flag is ``True``.

    Adjusted vs as-traded
    ---------------------
    The NSE bhavcopy is *as traded*. yfinance's own ``auto_adjust=False`` series is not: Yahoo
    serves OHLC already restated onto the current share count, so for RELIANCE over
    2024-09-01..2024-11-15 the two disagreed by the full action factor (14/53 bars matched; the
    39 before the 28-Oct-2024 1:1 bonus were off by exactly 2.0x) -- see
    ``tests/test_bhavcopy_parity_adjust.py``. Trendlyne, an independent third source, agreed with
    yfinance on 7 of 8 symbols, so yfinance's basis is the reference and a drop-in must reproduce
    it. So the default path multiplies Open/High/Low/Close by the cumulative **share-count**
    factor, and that factor is the product over the instrument's WHOLE
    corporate-action history, not just the events that land inside the window. It has to be:
    HDFCBANK's 1:1 bonus has a 2025-08-26 ex-date, so for a 2024-09..2024-11 request nothing in
    the frame shows it, and a window-only product is 1.0 for every bar where yfinance halves all
    53. ``adjust_corporate_actions=False`` returns the as-traded series, for anyone reconstructing
    what actually traded.

    Volume is the one column that is **not** a price, so it is not scaled by the same factor -- it
    is scaled by the factor's *inverse*, which is what keeps ``price * volume`` (the rupee value
    traded) continuous across a share-count event. The as-traded bhavcopy mixes two share-count
    bases in that one column; see :data:`VOLUME_COLUMN` for the measurement that establishes the
    direction, and ``attrs["price_basis"]`` for the resulting label.

    ``Adj Close`` is the full back-adjusted series: the share-count factor *and* the dividend
    factor. Dividends are deliberately NOT on the price columns, because yfinance's raw OHLC are
    not -- TCS, with Rs 238 of dividends after the window, matches bhavcopy to 5e-8. yfinance's
    own code says the same thing: ``utils.auto_adjust`` derives its scale factor from
    ``Adj Close / Close``, so its raw OHLC carry splits and not dividends. The two-factor shape
    is not a detail; folding the dividend factor into O/H/L/C puts TCS 7.6% from yfinance.

    The factors come from NSE's own corporate-actions feed
    (:mod:`bfinance.nse.corporate_actions`) -- true ex-dates, rupee amounts as actually payable,
    and bonus / face-value-sub-division ratios. With no action at all the factors are 1.0
    everywhere, so ``Adj Close == Close`` is then a fact about the instrument rather than an
    unfinished calculation. ``df.attrs["bfinance_actions_source"]`` always names the feed that
    produced the ``Dividends`` / ``Stock Splits`` columns, so a frame built on the legacy
    fiscal-year-end approximation can never be mistaken for one carrying real ex-dates.

    The ``auto_adjust`` keyword, and why the default is now yfinance's
    ----------------------------------------------------------------
    yfinance 1.7 **defaults** ``auto_adjust`` to ``True`` and answers it by scaling the four price
    columns by ``Adj Close / Close`` and dropping ``Adj Close``. bfinance now defaults to ``True``
    too, and pins that in ``tests/test_adjust_default_drift.py`` across all five public layers.

    The default used to be ``False``, on a defensible argument that was nonetheless overruled:
    ``False`` is the **strictly richer** answer, because it carries ``Adj Close``, from which every
    adjusted price in the frame is recoverable. What it is not is the answer yfinance gives. A
    drop-in that hands back a column list its closest competitor never returns is not a drop-in,
    and the adjustment that ``True`` asks for was already real and already applied on that path --
    so ``True`` cost nothing but the extra column. ``False`` remains available, and is the way to
    ask for ``Adj Close``.

    ``True`` is implemented, in yfinance's own shape, and it is not a second code path: it is the
    measured ratio between two columns of the frame this method has already built. On the adjusted
    path that ratio is the dividend factor; on the as-traded path it is the full share-count x
    dividend factor, which is what ``True`` is asking for anyway -- so the two spellings of the
    same request give the same answer, which is why the ratio is used rather than the factors
    re-multiplied. Volume and the action columns are left alone: a share count is not a price.

    What is still refused is ``True`` where ``Adj Close`` is not an adjusted series AND there is
    nothing real to return in its place, because scaling four price columns by a non-adjustment
    fabricates history. That is a gate on the provenance of the actions rather than on the
    keyword, and :func:`_auto_adjust_refusal` names which of the three cases applies: the
    synthetic path, an empty frame, and no ex-dated feed at all. The first is refused before a
    request is spent; the other two can only be decided after the feed has been asked.

    The fiscal-year-end approximation is NOT refused, and not scaled either
    --------------------------------------------------------------------
    It used to be the fourth refusing case, and that was measured to be wrong. NSE's
    corporate-actions feed has no index for an ETF, so MAFANG, HNGSNGBEES and NIFTYBEES all
    degrade to Screener.in's fiscal-year-end approximation -- which carries no share-count data
    at all and dates its dividends 4-5 months late -- and the default path raised on all three
    while the same call returned 21 real bars for NTPC, RELIANCE, WIPRO, CIPLA and INDGN. So an
    operator holding a mixed equity + ETF portfolio lost every ETF to a raise, while yfinance
    returns a frame for the same three symbols.

    What is missing there is the ADJUSTMENT, not the prices, and those are different failures.
    So on that one case ``auto_adjust=True`` is **answered unadjusted**: O/H/L/C are the
    as-traded prints exactly as the archive returned them, ``Adj Close`` is still dropped so the
    column set is yfinance's either way, and the gap is published on the frame as
    ``attrs["bfinance_adjustment_applied"] = False`` plus a reason naming the approximation and
    the ``auto_adjust=False`` escape. The implied ratio is never applied -- see
    :func:`_approximation_unadjusted_detail`, which is the whole decision in one function.

    What is deliberately NOT refused is an incomplete-but-real adjustment.
    ``bfinance_corporate_actions_applied`` reads ``False`` on a frame whose factor WAS applied and
    is simply not the whole factor, and that state is disclosed rather than thrown away: the
    prices are scaled by a real ``Adj Close`` and ``bfinance_adjustment_incomplete`` names the
    residual gap. Measured live, NTPC, RELIANCE, WIPRO and CIPLA are all in that state on the
    default path and all four return populated frames. Refusing there would trade a disclosed gap
    for no data at all.

    Degradation
    -----------
    If the actions feed is unreachable, errors, or does not index the instrument, the frame
    cannot honestly claim yfinance parity, so it is returned **as-traded and flagged**
    (``attrs["bfinance_corporate_actions_applied"] = False``) with a warning, rather than
    silently unadjusted. This package's convention is lenient degradation -- an answer plus a
    truthful label -- so the third option (unadjusted and unlabelled) is the one thing that is
    never done. ``attrs["bfinance_corporate_actions_applied_detail"]`` says which of the four
    cases applies: explicit opt-out, actions not requested, synthetic path, or no source.

    A fifth case exists and is the reason the flag alone was not enough
    ---------------------------------------------------------------
    ``bfinance_corporate_actions_applied`` used to read ``True`` whenever a real factor was derived
    from a real feed, which is a *different* claim from "this frame is fully adjusted".
    :mod:`bfinance.nse.corporate_actions` deliberately never turns a ``Demerger``, buy-back, rights
    issue, AGM notice or REIT per-unit distribution into a factor -- folding those in would corrupt
    the arithmetic -- so the feed can hold known price-affecting events that the factor does not
    cover, and the frame had no way to say so. Measured on ITC, ex-date 2025-01-06:

        bhavcopy as-traded   481.60 (2025-01-03) -> 442.65 (2025-01-06)   -8.0876%
        factor applied       1.000000   (the feed's splits series has nothing on that date)
        factor that is right 1.047332   (= P_pre / (P_ex + 0.1 x 171.85), the stub listing close)

    So the frame was claiming to have applied an adjustment that was 4.7332% short. The flag is now
    ``False`` in that state, and ``attrs["bfinance_adjustment_incomplete"]`` carries a
    machine-readable ``reason``, the symbol, the declined-row count and the action-kind histogram.
    That key is present on **every** frame (``None`` when complete), so the check is
    ``df.attrs["bfinance_adjustment_incomplete"] is not None`` rather than a probe for absence.
    The factor that *was* derived is still applied to the columns -- it is right about what it
    covers, and discarding it would regress parity -- so the frame delivers an adjustment and
    reports it as incomplete rather than quietly delivering less than it promises.

    Volume and the share-count basis
    --------------------------------
    The share-count factor restates prices onto today's share count (``price / F``), and Volume is
    restated by its inverse (``volume * F``) so that ``price * volume`` -- the rupee value traded --
    is one quantity across the boundary instead of stepping by exactly ``F`` there. The as-traded
    bhavcopy mixes the two share-count bases in a single column, which the RELIANCE measurement in
    :data:`VOLUME_COLUMN` demonstrates. ``attrs["price_basis"]`` states the result on every frame.

    The local mirror, and what it is allowed to do
    -----------------------------------------------
    :mod:`bfinance.mirror` is a SQLite copy of the bhavcopy tape. It is **opt-in**
    (``fetch_history(mirror=...)``, or :data:`MIRROR_ENV_VAR` for callers of the yfinance-shaped
    API), and with it off the path here is unchanged: no store is constructed, no file is opened,
    no query runs.

    The reason it needs a section rather than a paragraph is that it introduces a way to be wrong
    this module could not previously be. A mirror read returns zero rows for a security that did
    not list, for a day before it listed, and for a day nobody has downloaded yet, and all three
    look identical. So the store's coverage watermark, not its row count, decides whether it may
    answer; a day it does not hold is fetched from NSE or the call raises, and is never returned
    as a short frame. ``attrs["bfinance_source"]`` (``"network"`` / ``"mirror"`` /
    ``"mirror+network"``) and ``attrs["bfinance_mirror"]`` (the full record, including
    ``days_missing``) are published on every frame, the empty one included. The decision table
    is in :meth:`_fetch_bhavcopy_bars`.

    Failing over between price sources
    ----------------------------------
    :mod:`bfinance.sources` is a complete, tested failover engine over the price sources -- a
    try-order, a health ledger, a basis check, and an attempt ledger. It is reachable from
    ``history()`` through ``source=`` (one vendor) and ``sources=`` (an ordered list to fail over
    through), and it is reached ONLY through one of those or through an injected
    :class:`PriceSourceRouter`. **With neither, the direct bhavcopy reader runs and the registry
    is never imported**, so the shipped default is unchanged and every existing two-argument
    ``OHLCVEngine(...)`` construction behaves exactly as it did.

    It is opt-in for a measured reason, not a cautious one. The price sources are on three
    different bases and are not interchangeable: HDFCBANK's close on the second vendor's feed is
    exactly 0.5x the bhavcopy's on all 62 sessions of 2024-12-16..2025-03-13, a 1:1 bonus
    back-applied, so an as-traded request served from it -- or spliced with it -- would carry a
    move that never happened. The cascade refuses to spend a request on a source that cannot
    serve the requested basis at all, and the winner's frame is used whole with its own basis
    published. The section above, on the four price-source attrs keys, is the full contract.

    A window the archive cannot fill
    ---------------------------------
    :data:`BHAVCOPY_FIRST_DATE` is 2024-01-01, the first date the cookie-free NSE archive
    publishes a full O/H/L tape, and a request reaching further back is clamped to it. The clamp is
    a real upstream limit and it is never padded over: no bar is invented to make a ``period="max"``
    frame look long enough. What it used to be is only a ``logger.warning``, which left the returned
    object with a correct schema, a plausible bar count and nothing anywhere saying that most of the
    window was absent -- and nothing in the values reveals it either, because a 2.7-year series is
    exactly what a 2.7-year series looks like. A five-year volatility computed on it would be
    wrong with nothing to indicate why.

    So the clamp is published, following the ``bfinance_bar_interval_mismatch`` precedent:
    ``attrs["bfinance_window_truncated"]`` is a ``bool`` and
    ``attrs["bfinance_window_truncated_detail"]`` is a sentence naming the requested window start
    and the floor it was clamped to, so ``period="max"`` and ``period="5y"`` -- which lose
    different amounts of history -- are tellable apart. Both keys are on **every** frame, the empty
    one included, and the detail is a ``str`` on all of them, following
    ``bfinance_price_source_degraded`` / ``_detail`` rather than the detail-or-``None`` spelling of
    the bar-interval key. The log line and the attrs value are rendered by the same function so
    they cannot drift apart.
    """

    #: The closed vocabulary of ``period`` values, and their lookback in calendar days.
    #:
    #: Keys are matched case-insensitively, and the vocabulary is deliberately closed: anything
    #: not in here raises rather than falling back to the default, because a period that silently
    #: becomes "five years" is indistinguishable, in the returned frame, from a period that
    #: silently became the bhavcopy archive floor (2024-01-01) -- both are "all the data there is".
    #: A caller asking for ``'2w'`` or ``'1M'`` used to get the whole archive; they now get a
    #: ``ValueError`` naming the valid values. ``None`` / ``''`` is the one non-value that is
    #: accepted, and it means "no period given, use the default lookback" (1825 days, widened by
    #: ``start`` if one is passed). ``'1mo'`` is one month; ``'1m'`` is deliberately absent, since
    #: yfinance reads it as one *minute* and a human reads it as one month, and this module's bar
    #: source is daily.
    PERIOD_DAYS_MAP = {
        "1d": 2,
        "5d": 7,
        "1mo": 30,
        "3mo": 90,
        "6mo": 180,
        "1y": 365,
        "2y": 730,
        "3y": 1095,
        "5y": 1825,
        "10y": 3652,
        "ytd": 365,
        "max": 10000,
    }

    def __init__(self, screener_client: ScreenerClient, corporate_actions_client=None,
                 price_sources: PriceSourceRouter | None = None,
                 price_cache=None):
        """Args:
        screener_client: the Screener.in client, used by the legacy close-only path and by the
            labelled fiscal-year-end fallback for corporate actions.
        corporate_actions_client: optional
            :class:`bfinance.nse.corporate_actions.CorporateActionsClient`. Injected by tests and by
            a caller who wants one configured client (proxy, timeout, pacing) shared across a
            batch. When ``None`` the real client is constructed per history call, so the default
            behaviour is unchanged and no new dependency is introduced.
        price_sources: optional :class:`PriceSourceRouter` -- the seam onto
            :mod:`bfinance.sources.cascade`, which is the package's failover engine for price
            history. It replaces nothing: with ``None`` (the default) a history call still goes
            straight to :meth:`_fetch_bhavcopy_bars` and the registry is never imported, so every
            existing two-argument construction is byte-identical. Supplying one -- or naming
            ``source=``/``sources=`` on a call -- routes the vendor choice through the cascade,
            and a supplied ``fetch`` is how an offline caller keeps that route from reaching a
            real vendor.
        price_cache: optional :class:`~bfinance.market.price_cache.PriceCache` -- the frame cache
            that makes a **second identical closed-window archive call cost zero requests**, which
            is the whole of what this argument is for. ``None`` (the default) builds one over
            ``~/.bfinance/frames.db`` on first use, because the call this is here to stop paying for
            twice is ``Ticker.history()``'s and ``Ticker`` constructs this engine with one argument:
            a cache that had to be injected would be a cache no shipped caller ever had. A caller
            who wants the pre-cache path passes ``PriceCache(enabled=False)`` -- no lookup, no write,
            and the store is never even opened -- or a ``PriceCache`` over a store of their own.
            What may be kept is not decided here: the window rules (a window containing today is
            neither stored nor served, a failure shape is never stored) belong to
            :class:`~bfinance.cache.frame_store.FrameStore` and are stated there once.
        """
        self.screener = screener_client
        self.corporate_actions = corporate_actions_client
        self.price_sources = price_sources
        self.price_cache = _price_cache_or_default(price_cache)

    @staticmethod
    def _history_columns(auto_adjust: bool, back_adjust: bool, actions: bool) -> list:
        """
        The column list, in yfinance's order: ``Adj Close`` sits at index 4, BETWEEN ``Close``
        and ``Volume``, not after ``Volume``.

        Spelled as an ``insert(4, ...)`` on a list that does not yet contain "Adj Close", so the
        index is a position in ``["Open", "High", "Low", "Close", "Volume"]`` -- the gap between
        ``Close`` and ``Volume``. It reads like an index past the end and is not; yfinance
        returns ``["Open", "High", "Low", "Close", "Adj Close", "Volume"]`` and so does this.
        """
        cols = ["Open", "High", "Low", "Close", "Volume"]
        if not auto_adjust and not back_adjust:
            cols.insert(4, ADJ_CLOSE_COLUMN)
        if actions:
            cols.extend(["Dividends", "Stock Splits"])
        return cols

    async def fetch_history(
        self,
        symbol: str,
        period: str = "1mo",
        interval: str = "1d",
        start: Union[str, datetime] | None = None,
        end: Union[str, datetime] | None = None,
        prepost: bool = False,
        actions: bool = True,
        auto_adjust: bool = True,
        back_adjust: bool = False,
        repair: bool = False,
        keepna: bool = False,
        rounding: bool = False,
        timeout: int = 10,
        raise_errors: bool = False,
        ohlc: Literal["bhavcopy", "synthetic"] = "bhavcopy",
        adjust_corporate_actions: bool = True,
        mirror=None,
        source: str | None = None,
        sources: Sequence[str] | None = None,
        requires: Sequence[str] | None = None,
    ) -> pd.DataFrame:
        """
        Fetch historical OHLCV DataFrame matching exact yfinance schema:
        Columns: ['Open', 'High', 'Low', 'Close', 'Adj Close', 'Volume'] (+ ['Dividends', 'Stock Splits'] if actions=True)
        Index: pd.DatetimeIndex localized to Asia/Kolkata (yfinance NSE convention).

        Args:
            period: Lookback window, from the closed vocabulary in :data:`PERIOD_DAYS_MAP`
                (``'1d'``, ``'5d'``, ``'1mo'``, ``'3mo'``, ``'6mo'``, ``'1y'``, ``'2y'``,
                ``'3y'``, ``'5y'``, ``'10y'``, ``'ytd'``, ``'max'``), case-insensitive.
                ``''``/``None`` means "no period given" and takes the 5-year default lookback.
                Anything else raises -- see the note on the map for why an unrecognised period
                must not quietly become the longest window bfinance has.
            ohlc: Bar source. ``"bhavcopy"`` (default) returns real published O/H/L from the
                NSE bhavcopy archive and reports ``attrs["bfinance_synthetic_ohlc"] = False``.
                ``"synthetic"`` is the explicit opt-in for the legacy close-only Screener path
                that derives Open/High/Low from Close; it reports the flag as ``True``.

                **Kept, not replaced.** It is the legacy spelling of "which feed", and it is the
                only one of the two that can ask for a feed which is not in the source registry
                at all. How the two interact is fixed, and deliberately so:

                * ``ohlc=`` chooses the **bar shaping** (published O/H/L, or O/H/L derived from
                  Close). ``source=``/``sources=`` choose the **vendor**. They are orthogonal, and
                  neither implies the other.
                * Naming neither is the shipped default and does not engage the cascade at all --
                  the direct bhavcopy reader runs and the registry is never imported.
                * ``ohlc="synthetic"`` and a named source are **mutually exclusive** and the
                  combination raises. The synthetic path is not a registry row: it derives
                  Open/High/Low from Close with a +/-0.2% envelope, and no registry source does
                  that. Routing it through the cascade would either invent a row that does not
                  exist or silently swap in a different vendor's real O/H/L, which is the one
                  thing ``attrs["bfinance_synthetic_ohlc"]`` exists to prevent.
            source / sources: **one** price source, or an **ordered list to fail over through**,
                named by its :mod:`bfinance.sources.registry` name (``"nse-bhavcopy"``,
                ``"marketlens-close"``, ``"trendlyne-ohlc"``, ``"screener-chart"``, ...). This is
                the opt-in that puts :mod:`bfinance.sources.cascade` on the path; with neither
                named the call behaves exactly as it did before that layer existed.

                The list is the failsafe: providers are tried in the order given and the first
                one that answers wins, so ``sources=["nse-bhavcopy", "marketlens-close"]`` is a
                genuine second attempt on the *same* price basis, and the call raises only if
                every one of them fails. An unknown name raises :class:`ValueError` **before any
                request is spent** -- see :func:`resolve_price_source_names`.

                Basis routing is automatic and it is not cosmetic. The registry declares which
                basis each source publishes, and the cascade **never calls** a source that cannot
                serve the requested one: asking for as-traded prices skips
                ``"trendlyne-ohlc"`` on basis, spends zero requests on it, and records the skip
                in ``attrs["bfinance_price_source_attempts"]``. That is measured, not stylistic --
                HDFCBANK's close on the second vendor's feed is exactly 0.5x the bhavcopy's on all
                62 sessions of 2024-12-16..2025-03-13 (the 1:1 bonus back-applied), so an
                as-traded request served from it would carry a move that never happened. When
                the winner is a split/bonus-adjusted source, its bars are used **whole**: this
                engine applies no further share-count factor on top, and
                ``attrs["price_basis"]`` reads :data:`PRICE_BASIS_VENDOR_SPLIT_ADJUSTED` rather
                than claiming an adjustment bfinance did not make.

                Four attrs keys report what the cascade did, on the populated frame and the empty
                one alike -- ``bfinance_price_source`` (the winning **vendor**, not the
                transport), ``bfinance_price_source_attempts``,
                ``bfinance_price_source_degraded`` and ``bfinance_price_source_detail``. The
                return type does not change: a failover is an ordinary DataFrame.
            requires: The columns this call actually needs, or ``None`` (the default, and the
                behaviour of every call that predates the keyword) for "a yfinance OHLCV frame".

                ``None`` is not a shrug, it is the full contract: Open/High/Low/Close/Volume, the
                two-factor corporate-action adjustment, ``auto_adjust``, and the yfinance column
                set. Any other value is a **column-narrow** call, and it changes two things, each of
                them deliberately:

                * on the **cascade** path, a source that does not publish every requested column is
                  **never called** -- it is skipped with ``skipped_columns`` and spends nothing,
                  which is what makes a Close-only request safe to route at MarketLens at all (it
                  publishes Close and Volume and no Open/High/Low, and its close-only frame is a
                  perfectly good *answer* as far as ``is_empty_payload`` is concerned);
                * the frame returned is the winner's, **narrowed to the columns asked for and
                  unadjusted**. No ``Adj Close``, no ``auto_adjust`` scaling, no Volume restatement,
                  no ``Dividends``/``Stock Splits`` columns: deriving any of those needs Open and
                  High and Low, and the corporate-actions feed with them, which is precisely what a
                  caller saying ``requires=("Close", "Volume")`` has said they do not want.

                So a narrow frame is **not** a yfinance frame and does not claim to be one: it
                carries the provenance keys and no adjustment key at all, because a key reading
                ``False`` on a frame whose prices were never restated is indistinguishable from one
                that was restated and failed part-way. Its prices are the winner's own
                as-published series -- ``attrs["price_basis"]`` says so -- and nothing was scaled
                behind them.

                It does NOT choose the vendor. ``requires`` says which columns you need; ``sources=``
                says who should answer, and the two are orthogonal for the same reason
                ``ohlc=``/``source=`` are. On the shipped try-order a Close-only request is served by
                ``nse-bhavcopy``, which does publish Close -- correctly, and at the cost of one
                archive file per trading day. Naming ``sources=("marketlens-close",
                "nse-bhavcopy")`` is what buys the per-symbol route instead, and that is a decision
                about a vendor, not about columns.
            adjust_corporate_actions: ``True`` (default) back-adjusts Open/High/Low/Close by the
                cumulative SHARE-COUNT factor, which is what yfinance's own ``auto_adjust=False``
                series carries -- bhavcopy is as-traded and Yahoo's raw OHLC are not, so without
                this the two disagree by the full factor over entire date ranges (RELIANCE,
                2024-09-01..2024-11-15: 14/53 bars matched, the other 39 off by 2.0x across the
                28-Oct 1:1 bonus). The factor is the product over the instrument's whole
                corporate-action history, so an ex-date outside the window still restates the
                window (HDFCBANK's 2025-08-26 bonus halves all 53 bars of a 2024-09..2024-11
                request). ``False`` returns the as-traded series, which is what the bhavcopy
                natively is and what trade reconstruction needs. Volume is restated on this path by
                the factor's inverse rather than by the factor itself, so that ``price * volume``
                stays the rupee value traded; see the class docstring. Dividends never touch
                O/H/L/C -- see the class docstring.
                ``attrs["bfinance_corporate_actions_applied"]`` records which basis came back, in
                every combination, and reads ``False`` whenever a known action class was left
                unconverted. ``attrs["bfinance_adjustment_incomplete"]`` is then a dict naming why
                (``None`` when the adjustment is complete), and ``attrs["price_basis"]`` names the
                basis in a machine-readable form.
            auto_adjust: ``True`` (default, and **yfinance's own default** -- measured live against
                yfinance 1.7.0, whose ``history()`` with no keyword returns
                ``['Open', 'High', 'Low', 'Close', 'Volume', 'Dividends', 'Stock Splits']``)
                performs yfinance's own adjustment: scale the four price columns by
                ``Adj Close / Close`` and drop ``Adj Close``, leaving Volume and the action
                columns untouched. The columns are then exactly ``["Open", "High", "Low",
                "Close", "Volume"]`` (+ the action columns). That is yfinance's shape, not a
                bfinance one: the factors are real (NSE ex-dated dividends and bonus /
                sub-division ratios), so this restates history with the same arithmetic
                yfinance uses rather than fabricating one.

                The default used to be ``False``, which kept the strictly richer ``Adj Close``
                column at the price of a column set yfinance never returns. Interchangeability
                won: a drop-in that returns a different column list when the caller says
                nothing is not a drop-in, and the adjustment itself was already real and
                already applied on that path. ``False`` is still the way to ask for
                ``Adj Close`` -- the full adjusted series, from which every adjusted price in
                the frame is recoverable -- and ``docs/API_REFERENCE.md`` documents the
                divergence that remains.

                ``True`` still raises :class:`AdjustmentNotAvailableError` where ``Adj Close``
                is NOT an adjusted series **and there is no real frame to return instead**:
                ``ohlc="synthetic"`` (derived O/H/L, never back-adjusted), an empty frame, and an
                actions feed that answered with no ex-dated rows. Each message names which case
                it is. The first is decided before any request is spent; the other two can only be
                decided after the feed has been asked.

                The Screener.in **fiscal-year-end approximation** is the fourth case that used to
                be here, and it is now answered rather than refused -- as-traded prices, yfinance's
                column set, and a loud label. The reason is measured rather than argued: NSE's
                corporate-actions feed has no index for an ETF, so MAFANG, HNGSNGBEES and
                NIFTYBEES all land on the approximation, and this call RAISED on all three while
                the same call returned 21 real bars for NTPC, RELIANCE, WIPRO, CIPLA and INDGN.
                A mixed equity + ETF portfolio lost every ETF to a raise, and yfinance returns a
                frame for the same symbols, so refusing was a parity divergence too. What is
                missing on that path is the adjustment, not the price data.

                So on that case O/H/L/C are returned exactly as the archive printed them, the
                approximation's implied ratio is NOT applied, ``Adj Close`` is still dropped, and
                the gap is published on the frame:
                ``attrs["bfinance_adjustment_applied"] is False`` and
                ``attrs["bfinance_adjustment_applied_detail"]`` names the approximation, the
                absence of share-count data and the ``auto_adjust=False`` escape. ``auto_adjust``
                is unaffected on the other side of that decision: ``False`` still returns
                ``Adj Close`` for these symbols, carrying the labelled approximation as it always
                has. See :func:`_approximation_unadjusted_detail`.

                ``bfinance_corporate_actions_applied is False`` is deliberately NOT one of the
                refusing cases. That flag reports a factor that was applied but is not the whole
                factor -- the feed recorded AGM notices, buy-backs, rights or a demerger in a
                class this engine declines to convert -- and ``Adj Close`` came from the real
                ex-dated feed regardless, so scaling by it is sound. Measured live: NTPC,
                RELIANCE, WIPRO and CIPLA all carry ``applied = False`` on the default path and
                all four return a populated frame. Refusing there would trade a disclosed residual
                gap for no data at all.

                ``actions`` is independent of ``auto_adjust``, exactly as it is in yfinance:
                the corporate-actions feed is resolved whenever either asks for it (it is what
                the factor is derived from), and ``actions`` alone decides whether the
                ``Dividends`` and ``Stock Splits`` columns are published.
            mirror: opt in to reading the local :mod:`bfinance.mirror` SQLite tape before the
                network. ``None`` (the default) consults :data:`MIRROR_ENV_VAR` instead and, with
                that unset, is **off**: no ``Mirror`` is constructed, no file is opened, no query
                runs, and the returned values are unchanged. Pass a path, or ``True`` for
                ``~/.bfinance/mirror.db``, or a ``Mirror`` you already hold. Applies to
                ``ohlc="bhavcopy"`` only -- the mirror holds the bhavcopy tape, not the
                close-only Screener series, so the synthetic path never consults it.

                A mirror that HOLDS the window answers from disk and sets
                ``attrs["bfinance_source"] = "mirror"``. A mirror that does not hold it does
                **not** get to answer with a short frame: :meth:`Mirror.coverage` is consulted
                first, and the missing trading days are fetched from NSE, so the frame is
                complete or the call raises. ``attrs["bfinance_mirror"]["days_missing"]`` names
                them either way. See :meth:`_fetch_bhavcopy_bars` for the full decision table.

        yfinance 1.7.0 parity notes (measured live, bhavcopy / yfinance over
        2024-09-01..2024-11-15):
        - auto_adjust defaults to True, matching yfinance, so the default column list is
          yfinance's: ['Open', 'High', 'Low', 'Close', 'Volume'] (+ the action columns), with
          no 'Adj Close'. It used to default to False, which was a documented divergence kept on
          the argument that False is the strictly richer column set -- a real argument, and it
          lost, because a drop-in that returns columns its closest competitor never returns is
          not a drop-in. auto_adjust=False keeps 'Adj Close'. auto_adjust=True is IMPLEMENTED in
          yfinance's own shape -- scale O/H/L/C by "Adj Close" / "Close", drop "Adj Close", leave
          Volume and the action columns alone -- because the factors it needs are already computed
          and already real. It is still REFUSED where "Adj Close" is not an adjusted series and
          there is nothing real to return in its place, and where the only actions series is the
          Screener.in fiscal-year-end approximation it is returned UNADJUSTED and labelled
          (attrs['bfinance_adjustment_applied'] is False) rather than raised.
        - The default path is back-adjusted and matches yfinance bar-for-bar: RELIANCE and
          HDFCBANK were 14/53 and 0/53 before the fix and 53/53 (all four of O/H/L/C, to within
          1e-4) after. With no dividend ex-date inside the window -- which is the case for both --
          "Adj Close" equals "Close", as it must for a share-count-adjusted series.
        - **``Adj Close`` is not always equal to ``Close``, and must not be.** A dividend ex-date
          inside the window is what separates them, because yfinance's raw OHLC do not carry
          dividends (TCS: factor 1.000000 despite Rs 238 paid after the window) while its
          "Adj Close" does (TCS Adj Close / Close = 0.929060 on 2024-09-02).
        - Known gap, measured and not papered over: a dividend with an ex-date AFTER the window
          does not reach bfinance's ``Adj Close``, because 1 - D / prev_close needs the close on
          the day before that ex-date and the bhavcopy fetch stops at ``end``. Substituting the
          last close in the window would fabricate a factor, so those are left out. The measured
          size: RELIANCE 0.86%, HDFCBANK 3.03% on 2024-09-02. O/H/L/C are unaffected (dividends
          are not on them), and the share-count factor has no such gap because it needs no price.
        - back_adjust=True drops "Adj Close" (no-op scale, same reason).
        - A window older than the bhavcopy archive is CLAMPED to :data:`BHAVCOPY_FIRST_DATE`,
          never refused and never padded, and the clamp is published on the frame:
          ``attrs["bfinance_window_truncated"]`` is a bool and
          ``attrs["bfinance_window_truncated_detail"]`` is a sentence naming the requested
          window start and the floor it was clamped to. Both keys are on every frame, the empty
          one included, so ``period="max"`` and ``period="5y"`` cannot return a plausible-looking
          short series without saying so.
        - end dates are exclusive (start inclusive), matching yfinance.
        - interval="1wk" resamples daily bars into Monday-labeled weekly
          bars (Open=first, High=max, Low=min, Close=last, Volume=sum,
          Dividends=sum, Stock Splits=max). interval="1mo" resamples to
          month-start bars with the same aggregation.
        - repair=True is not implemented (yfinance itself needs scipy for it,
          missing in this env) -> NotImplementedError instead of silently
          returning unrepaired data. Unsupported intraday intervals also raise.
        - prepost/keepna/back_adjust are honored as explicit no-ops for NSE
          daily bars (yfinance returns identical frames for them here).

        Raises:
            AdjustmentNotAvailableError: ``auto_adjust=True`` on a call where ``Adj Close`` is
                not an adjusted series AND no real frame can be returned instead --
                ``ohlc="synthetic"``, an empty frame, or an actions feed that answered with no
                ex-dated rows. The message names which of the three it is. NOT raised when
                ``bfinance_corporate_actions_applied`` is False: that flag reports an applied
                factor that is not the whole one, and ``Adj Close`` is still real. NOT raised for
                the Screener.in fiscal-year-end approximation either: that frame comes back
                as-traded with ``attrs["bfinance_adjustment_applied"] is False`` and a reason
                naming the approximation and the ``auto_adjust=False`` escape.
            RealOHLCUnavailableError: ``ohlc="bhavcopy"`` and the archive could not serve the
                window. Never answered with fabricated bars.
            TickerNotFoundError: the archive answered but holds no rows for this symbol and
                ``raise_errors=True``.
            bfinance.sources.errors.SourceUnavailableError: the cascade ran and **every** named
                or eligible source failed. The message names each one and the reason it gave.
                Note this is an ``UpstreamServiceError`` subclass, so a caller already writing
                ``except UpstreamServiceError`` around a data fetch needs no new except clause.
            bfinance.sources.errors.SourceBasisError: the basis the named sources publish is not
                one bfinance can serve for this request, or no registered source publishes it.
                Deliberately a ``ValueError``, not an unavailability: nothing is broken, and
                retrying cannot help.
            ValueError: unknown ``ohlc`` source, a ``period`` that is not in
                :data:`PERIOD_DAYS_MAP`, or a ``source=``/``sources=`` name that is not
                registered for price history. All three are caller bugs, decided locally, before
                any request is spent learning something knowable.
        """
        if repair:
            raise NotImplementedError("repair=True is not supported by bfinance")
        if ohlc not in OHLC_SOURCES:
            raise ValueError(f"ohlc must be one of {OHLC_SOURCES}, got {ohlc!r}")
        # Refused here, next to the other "which feed" checks, for the same reason they are: a
        # source name is a local vocabulary. Validating after the first fetch would spend a
        # request per symbol discovering a typo, and tests/test_silent_fallbacks.py pins exactly
        # that timing for download().
        price_names = resolve_price_source_names(
            source, sources, registry=getattr(self.price_sources, "registry", None)
        )
        if price_names and ohlc == "synthetic":
            raise ValueError(
                f"ohlc='synthetic' cannot be combined with source=/sources={list(price_names)}. "
                f"The synthetic path reads the close-only Screener chart feed and DERIVES "
                f"Open/High/Low from Close, and no source in the price registry does that -- so "
                f"there is no row to route it to. Pick one: keep ohlc='synthetic' with its own "
                f"feed, or keep ohlc='bhavcopy' (the default) and choose the vendor with "
                f"source=/sources=."
            )
        # auto_adjust=True needs the corporate-actions series to derive the factor, and it needs
        # it WHETHER OR NOT the caller asked for the two action COLUMNS. yfinance's own
        # auto_adjust does not depend on its own actions flag either: there, `actions` decides
        # only whether Dividends / Stock Splits are published, and the Adjusted Close that the
        # scaling reads is fetched either way. Gating the feed on `actions` alone made the two
        # batch entry points that default actions=False -- download() and Tickers.history --
        # answer their own new auto_adjust=True default with a SILENTLY EMPTY frame, measured:
        # bfinance.download(["NTPC", "RELIANCE"], period="5d") returned shape (0, 0) where the
        # same call with actions=True returned seven columns. So the feed is resolved whenever
        # EITHER flag asks for it, and `actions` alone still decides the column set, which
        # _history_columns owns. `fetch_actions` is passed to _auto_adjust_refusal and
        # _resolve_adjustment as well, so both answer about the factor that will actually exist.
        fetch_actions = actions or auto_adjust
        if auto_adjust:
            # The only refusal decidable LOCALLY, before a request is spent: ohlc is a local
            # vocabulary that fetching more cannot change. The other two -- no bars, and no
            # ex-dated feed -- depend on which actions feed actually answered, which is not knowable
            # until it has been asked, and they are raised further down. Deciding those here would
            # mean refusing every auto_adjust=True call, which is the defect this replaces:
            # yfinance 1.7 DEFAULTS auto_adjust to True, and a drop-in that dies on the value it
            # defaults to is not a drop-in.
            if ohlc == "synthetic":
                raise AdjustmentNotAvailableError(
                    _auto_adjust_refusal(
                        symbol, synthetic=True, actions=fetch_actions,
                        actions_source=ACTIONS_SOURCE_NONE, actions_detail="",
                    )
                )
        norm_interval = (interval or "1d").lower()
        if norm_interval in ("1d", "1day", "daily"):
            resample = None
        elif norm_interval in ("1wk", "1w", "wk", "weekly"):
            resample = "weekly"
        elif norm_interval in ("1mo", "1m", "monthly"):
            resample = "monthly"
        else:
            raise NotImplementedError(f"interval={interval!r} is not supported by bfinance")

        # A period the caller NAMED but bfinance does not know is a caller bug, and it used to be
        # invisible. `days` defaulted to 1825 and anything not in the map was skipped, so every
        # unrecognised period requested five years, which the archive clamp then pinned to
        # 2024-01-01. Measured through to the requested window before this fix (today = 2026-09-28):
        # '1mo' -> 2026-08-29, '1d' -> 2026-09-26, and 'BANANA', '2w', '1M' and '' all -> 2024-01-01
        # -- four different questions, one answer, no raise and no warning. '1M' is the sharpest:
        # a human types it meaning one month, it lowercases to '1m', and the map key is '1mo'.
        if period:
            key = str(period).lower()
            if key not in self.PERIOD_DAYS_MAP:
                raise ValueError(
                    f"period={period!r} is not a period bfinance knows, and answering it with a "
                    f"different window would be a silent lie. Valid periods (case-insensitive): "
                    f"{', '.join(sorted(self.PERIOD_DAYS_MAP))}. One month is '1mo' -- '1m' is not "
                    f"accepted here, because it reads as one minute to yfinance and one month to a "
                    f"human while bfinance's bars are daily. For a window of your own, pass "
                    f"start=/end=; for the default lookback, pass period='' or period=None."
                )

        if start is not None and end is not None:
            _s_chk = pd.Timestamp(start)
            _e_chk = pd.Timestamp(end)
            if _s_chk.tzinfo is not None:
                _s_chk = _s_chk.tz_convert(IST).tz_localize(None)
            if _e_chk.tzinfo is not None:
                _e_chk = _e_chk.tz_convert(IST).tz_localize(None)
            if _s_chk > _e_chk:
                raise ValueError(f"start ({start}) must be on or before end ({end})")

        if prepost:
            logger.debug("%s: prepost=True is a no-op for NSE daily bars.", symbol)
        if back_adjust:
            logger.debug("%s: back_adjust=True applied as no-op (feed is unadjusted).", symbol)

        clean_symbol = normalize_symbol(symbol)

        # No period given (None or ""): 1825 days, widened below by `start` if one was passed.
        # That is a stated default, not a fallback for a value we failed to understand -- an
        # unrecognised value raised above and never reaches this line.
        days = 1825
        if period:
            days = self.PERIOD_DAYS_MAP[str(period).lower()]

        # If start date provided, calculate days from today
        if start:
            start_dt = pd.to_datetime(start)
            if getattr(start_dt, "tzinfo", None) is not None:
                start_dt = start_dt.tz_convert(IST).tz_localize(None)
            now_dt = pd.to_datetime(datetime.now())
            delta_days = (now_dt - start_dt).days + 10
            days = max(days, delta_days)

        synthetic = ohlc == "synthetic"
        # TWO independent reasons the cascade can be in force, and both must hold: the caller named
        # a source, or the engine was built with a PriceSourceRouter. Neither alone is a default,
        # and with neither the direct bhavcopy reader below runs exactly as it did before the cascade
        # existed.
        #
        # ``requires`` is deliberately NOT a third. It says which columns the caller wants, not which
        # vendor should answer, and the direct reader publishes the full OHLCV five -- so it already
        # covers every requirement a caller can state on this path, and there is nothing to filter.
        # Forcing the cascade on it would be a much larger change than it looks: cascade
        # ``load_provider`` imports each row's module at CALL time, so the moment the cascade is on
        # the path every ``monkeypatch.setattr(ohlcv_mod, "bhavcopy_range", ...)`` in the suite stops
        # being the thing that answers and an offline test quietly reaches the live NSE. Roughly 130
        # call sites construct this engine with two arguments and stub those two objects; the whole
        # reason :class:`PriceSourceRouter` exists is to keep that checkable.
        from bfinance.config import get_config
        cfg = get_config()
        bhavcopy_patched = bhavcopy_range is not _DEFAULT_BHAVCOPY_RANGE
        use_lake_default = (
            (not synthetic)
            and (not price_names)
            and (self.price_sources is None)
            and (cfg.policy != "live_only")
            and (cfg.prefer_lake or cfg.policy == "lake_only")
            and (cfg.policy == "lake_only" or not bhavcopy_patched)
        )
        cascade_on = bool(price_names) or self.price_sources is not None
        if synthetic:
            bars = await self._fetch_synthetic_bars(clean_symbol, days, raise_errors)
            # The mirror holds the bhavcopy tape, not the close-only Screener series, so there is
            # nothing for it to answer. Recorded rather than left blank, so a consumer reading one
            # key on every frame does not have to know which of the two feeds was used.
            mirror_state = _mirror_state(
                reason="ohlc='synthetic' reads the close-only Screener feed, which the "
                       "bhavcopy mirror does not hold"
            )
            price_record = self._direct_price_source_record(
                "synthetic", router_present=self.price_sources is not None
            )
            # The archive floor is a property of the bhavcopy tape, and this path does not read
            # that tape, so there is nothing to clamp and nothing to report. Said explicitly so a
            # consumer reading one key on every frame does not have to know which feed was used.
            window_record = {"truncated": False, "detail": ""}
        elif use_lake_default:
            bars, mirror_state, price_record, window_record = await self._fetch_lake_or_fallback_bars(
                symbol, clean_symbol, start, end, days, raise_errors, mirror, requires=requires, policy=cfg.policy
            )
        elif cascade_on:
            bars, mirror_state, price_record, window_record = await self._fetch_cascade_bars(
                symbol, clean_symbol, start, end, days, price_names, mirror, requires=requires
            )
            if price_record["degraded"]:
                # One line for whoever is watching the log now; the frame carries the same
                # sentence in attrs. Loud in the log, quiet in the return type.
                logger.warning(
                    "%s: price source failover. %s", symbol, price_record["detail"]
                )
        else:
            bars, mirror_state, window_record = await self._fetch_bhavcopy_bars(
                symbol, clean_symbol, start, end, days, raise_errors, mirror
            )
            price_record = self._direct_price_source_record("bhavcopy", router_present=False)
        source = mirror_state.get("source") or SOURCE_NETWORK

        if requires is not None:
            return self._narrow_price_frame(
                symbol, bars, requires, synthetic=synthetic, ohlc_source=ohlc, source=source,
                price_record=price_record, mirror_state=mirror_state,
                window_record=window_record,
            )

        if bars.empty:
            if auto_adjust:
                # No bars means no actions were resolved, so "Adj Close" was never an adjusted
                # series and there is nothing to scale by. Returning an empty frame here instead
                # would hand back a frame whose column list says "adjusted" without a single
                # adjustment having happened -- the exact shape this argument used to produce
                # silently. Refused, and the reason is the same one the populated path gives when
                # the actions feed comes back empty.
                raise AdjustmentNotAvailableError(
                    _auto_adjust_refusal(
                        symbol, synthetic=synthetic, actions=fetch_actions,
                        actions_source=ACTIONS_SOURCE_NONE,
                        actions_detail=(
                            "No bars were returned for the requested window, so no corporate "
                            "actions were resolved and no adjustment factor could be derived."
                        ),
                    )
                )
            cols = self._history_columns(auto_adjust, back_adjust, actions)
            empty = pd.DataFrame(
                columns=cols,
                index=pd.DatetimeIndex([], name="Date", tz=IST),
            )
            empty.attrs["bfinance_synthetic_ohlc"] = synthetic
            # No bars means no adjustment could be performed. Say so, rather than leaving the key
            # absent and letting a consumer assume the default.
            empty.attrs["bfinance_ohlc_source"] = ohlc
            empty.attrs["bfinance_actions_source"] = ACTIONS_SOURCE_NONE
            empty.attrs["bfinance_actions_source_detail"] = (
                "no bars in the requested window, so no corporate actions were resolved"
            )
            empty.attrs["bfinance_corporate_actions_applied"] = False
            empty.attrs["bfinance_corporate_actions_applied_detail"] = (
                "no bars in the requested window, so there is nothing to adjust"
            )
            # Present on every frame, complete or not, so a consumer can branch on one key instead
            # of probing for the absence of one.
            empty.attrs["bfinance_adjustment_incomplete"] = None
            # And so is the "were the prices restated on this call" pair. False with a reason,
            # never False with nothing: there are no bars, so nothing could have been restated,
            # and a consumer that branches on the bool would otherwise be left with no sentence to
            # read. The approximation case cannot reach here -- an empty frame on auto_adjust=True
            # raises above, before the feed is ever asked.
            empty.attrs[ADJUSTMENT_APPLIED_ATTR] = False
            empty.attrs[ADJUSTMENT_APPLIED_DETAIL_ATTR] = (
                "no bars in the requested window, so there is no price column to restate and no "
                "adjustment could have been applied"
            )
            empty.attrs["price_basis"] = (
                PRICE_BASIS_SYNTHETIC if synthetic else PRICE_BASIS_AS_TRADED
            )
            # Present on the empty frame too, and None rather than a guess: there are no
            # bars, so the spacing is genuinely unknown. A consumer that reads one key on
            # every frame must not have to special-case the empty one.
            empty.attrs["bfinance_bar_interval"] = None
            empty.attrs["bfinance_bar_interval_mismatch"] = None
            # Provenance, on the empty frame too. An empty frame is precisely the frame a caller
            # is most likely to treat as "nothing went wrong", so it is the worst place to leave
            # the question of where the answer came from unanswered.
            empty.attrs["bfinance_source"] = source
            empty.attrs["bfinance_mirror"] = mirror_state
            # The four price-source keys, on the EMPTY frame too. An empty frame is exactly the
            # frame a consumer is most likely to treat as "nothing went wrong", so it is the
            # worst place to leave "which vendor, and did anything fail on the way" unanswered.
            # A consumer reads one key on every frame instead of probing for the absence of one.
            self._publish_price_source(empty, price_record)
            # The two window keys, on the EMPTY frame too. An empty frame is exactly the frame a
            # consumer is most likely to treat as "nothing went wrong" -- and a caller who asked
            # for period='max' and got nothing back needs to know whether the archive floor is
            # why, which is a question the empty frame was previously unable to answer.
            self._publish_window_truncation(empty, window_record)
            return empty

        df = bars.copy()

        actions_source = None
        actions_detail = ""
        actions_extra: dict = {}
        splits_history = None
        dividends_history = None
        is_index_frame = bool(
            price_record.get("is_index")
            or bars.attrs.get("bfinance_is_index")
            or (symbol or "").strip().startswith("^")
        )
        if is_index_frame:
            df["Dividends"] = 0.0
            df["Stock Splits"] = 0.0
            actions_source = ACTIONS_SOURCE_NONE
            actions_detail = "index series has no equity corporate actions (splits/dividends)"
        elif fetch_actions:
            # Real dividends/splits with true ex-dates from NSE's own corporate-actions feed.
            #
            # The whole history is requested, not the bar window, and that is deliberate: the feed
            # answers with an empty list both for "nothing happened in this window" and for "I do
            # not index this instrument", and only a full-history answer tells the two apart. The
            # window is applied on merge (merge_actions_into_history joins by date), so the wider
            # request costs a few kilobytes and buys a meaningful empty answer.
            #
            # It is also what makes the share-count adjustment possible at all: a bonus restates
            # every bar before its ex-date, so the product has to run over events the window never
            # shows (HDFCBANK's 2025-08-26 1:1 bonus halves all 53 bars of a 2024-09..2024-11
            # request). The full series is therefore kept here, not just the in-window merge.
            #
            # One request per symbol, and a range is always sent -- the per-symbol feed is capped
            # at 20 rows without one, which would silently truncate the dividend history.
            actions_symbol = clean_symbol
            try:
                from bfinance.config import get_config

                cfg_act = get_config()
                if cfg_act.policy != "live_only" and (cfg_act.prefer_lake or cfg_act.policy == "lake_only"):
                    from bfinance.lake.client import default_lake

                    ident = default_lake().resolve(clean_symbol)
                    if ident and getattr(ident, "symbol", None):
                        actions_symbol = str(ident.symbol).strip().upper() or clean_symbol
            except Exception:
                pass
            try:
                resolved = await CorporateActionsEngine.resolve_actions_async(
                    actions_symbol,
                    client=self.corporate_actions,
                    load_profile=self._load_profile,
                )
                df = CorporateActionsEngine.merge_actions_into_history(
                    df, dividends=resolved.dividends, splits=resolved.splits
                )
                # The full-history share-count series is what makes the price adjustment possible
                # at all -- see the note where the factor is built.
                splits_history = resolved.splits
                dividends_history = resolved.dividends
                actions_source = resolved.source
                actions_detail = resolved.detail
                actions_extra = dict(resolved.extra or {})
                df.attrs.update(resolved.extra)
            except Exception as e:  # noqa: BLE001 - resolve_actions_async already degrades
                logger.warning(
                    "%s: corporate actions could not be merged (%s); using zeros, which mean "
                    "'not known' rather than 'none happened'.",
                    symbol, e,
                )
                df["Dividends"] = 0.0
                df["Stock Splits"] = 0.0
                actions_source = ACTIONS_SOURCE_NONE
                actions_detail = f"merge failed: {e}"

        # Two factors, because yfinance uses two, and using one for both is the defect this
        # replaces. Measured live against yfinance 1.7.0 `auto_adjust=False` (bhavcopy / yfinance):
        #
        #   RELIANCE  2024-09..2024-11   2.000000   <- 1:1 bonus 2024-10-28
        #   HDFCBANK  2024-09..2024-11   2.000000   <- 1:1 bonus 2025-08-26 (outside the window)
        #   TCS       2024-09..2024-11   1.000000   <- Rs 238 of later dividends, factor 1.0
        #
        # TCS is the load-bearing row: its raw OHLC are NOT restated for dividends, which is
        # exactly what yfinance's own code does (`utils.auto_adjust` scales by Adj Close / Close,
        # and Yahoo's raw OHLC are already split-adjusted). So the SHARE-COUNT factor goes on the
        # price columns and the DIVIDEND factor goes on Adj Close alone. Applying the dividend
        # factor to O/H/L/C would put TCS 7.6% away from yfinance.
        #
        # The share-count factor is the product over the WHOLE history, not over the window, and
        # that is the whole HDFCBANK case: its bonus ex-date is 2025-08-26, so for a
        # 2024-09..2024-11 request no bar in the frame mentions it while yfinance halves all 53.
        # The synthetic path keeps its legacy in-window factor instead, byte for byte, because
        # that path is an explicit opt-in that this change does not touch.
        #
        # Order matters: the dividend step divides by the previous AS-TRADED close, so both
        # factors are derived from the un-scaled frame before any column is multiplied.
        #
        # A vendor-adjusted winner is the one case where the share-count factor must NOT be built
        # at all. `trendlyne-ohlc` publishes as_traded_split_bonus_adjusted, so its bars already
        # carry the cumulative share-count restatement; multiplying by the same factor again
        # halves every bar a second time. It is 1.0 here rather than skipped downstream so every
        # later step -- the column scaling, Adj Close, Volume's inverse -- runs unchanged and the
        # winner's data is used whole. Measured: HDFCBANK, 2024-12-16..2025-03-13, the vendor
        # close is exactly 0.5x the bhavcopy's on all 62 sessions.
        vendor_adjusted = bool(price_record.get("vendor_adjusted"))
        # THE ONE CASE THAT IS ANSWERED UNADJUSTED INSTEAD OF REFUSED, and it is decided here and
        # not above because only now is it knowable WHICH feed answered. NSE's corporate-actions
        # feed has no index for an ETF, so MAFANG, HNGSNGBEES and NIFTYBEES all land on the
        # Screener.in fiscal-year-end approximation -- and this call used to RAISE on all three
        # while holding 21 real bars each, because the same call returns 21 for NTPC, RELIANCE,
        # WIPRO, CIPLA and INDGN. A non-empty return here is the published disclosure, and three
        # separate steps below obey it: the share-count scaling and the Volume restatement (via
        # factor_applied), the auto_adjust ratio, and the two attrs keys. Each one is marked where
        # it is obeyed, because each alone would leave a scaled column behind.
        unadjusted_detail = _approximation_unadjusted_detail(
            symbol, auto_adjust=auto_adjust, actions_source=actions_source,
            actions_detail=actions_detail,
        )
        if auto_adjust and not is_index_frame:
            # The refusals that could not be decided locally, now that the feed has answered.
            # Placed BEFORE any column is scaled so a refusal can never leave a half-adjusted
            # frame behind it, and before `scaled` so the share-count work below is not done for a
            # call that is about to raise. The approximation is NOT one of them: _auto_adjust_refusal
            # returns None for it, and `unadjusted_detail` above is the answer it gets instead.
            auto_refusal = _auto_adjust_refusal(
                symbol, synthetic=synthetic, actions=fetch_actions,
                actions_source=actions_source, actions_detail=actions_detail,
            )
            if auto_refusal is not None:
                raise AdjustmentNotAvailableError(auto_refusal)
        split_source = df.get("Stock Splits") if synthetic else splits_history
        if vendor_adjusted:
            split_factor = pd.Series(1.0, index=df.index)
            dividend_split_factor = (
                _split_adjustment_factor(df.index, split_source)
                if actions_source == ACTIONS_SOURCE_NSE
                else None
            )
        else:
            split_factor = _split_adjustment_factor(df.index, split_source)
            dividend_split_factor = None
        dividend_factor = _dividend_adjustment_factor(df, split_factor=dividend_split_factor)
        # Still built on the approximation's dividend factor, and deliberately: 'Adj Close' is
        # dropped from the column set on this path (auto_adjust=True), so this value is never
        # returned, and building it honestly is what keeps the guard on the ratio below the ONLY
        # thing standing between the approximation and a price column. Making it 1.0 here instead
        # would hide the hazard behind a second, easier-to-forget skip.
        adjusted_close = df["Close"].astype(float) * split_factor * dividend_factor

        factor_applied, applied_detail = self._resolve_adjustment(
            synthetic=synthetic,
            actions=fetch_actions,
            adjust_corporate_actions=adjust_corporate_actions,
            actions_source=actions_source,
            actions_detail=actions_detail,
            share_count_observable=actions_extra.get(
                "bfinance_actions_share_count_observable", True
            ),
        )
        if is_index_frame:
            factor_applied = False
            applied_detail = (
                "index series: as-traded index levels have no equity corporate actions"
            )
        if unadjusted_detail:
            # GUARD 1 of 2. The frame below is returned as-traded, so nothing may claim a factor
            # was applied to it: this one stops the share-count scaling and the Volume restatement
            # (`scaled`), and it is also what makes bfinance_corporate_actions_applied read False
            # with the reason attached -- a frame whose O/H/L/C were never touched cannot carry
            # "O/H/L/C back-adjusted by the labelled approximation" in attrs and be believed. The
            # log line the `not applied` branch below emits picks this sentence up unchanged.
            factor_applied = False
            applied_detail = unadjusted_detail
        # A factor was derived -- but is it the whole story? The feed may have recorded action classes
        # that are deliberately never converted into a factor (ITC's real 2025-01-06 demerger is
        # one: the as-traded close fell 8.0876% across the ex-date and the correct factor is
        # 1.047332, while the one derived here is exactly 1.000000). Claiming success in that state
        # is the false flag this closes.
        #
        # `scaled` and `applied` are deliberately two different facts, because the caller asked for an
        # adjustment and should still GET one. The bonus and sub-division factors that *were*
        # derived are real and correct for what they cover, and dropping them because an unrelated
        # demerger is unconverted would regress the yfinance parity this module exists to reach.
        # So the columns are scaled, and the frame says it did not finish:
        #   scaled  -> were the columns restated (what the data did)
        #   applied -> does the frame claim a COMPLETE adjustment (what attrs reports)
        # Only meaningful when a factor was actually derived. On the opt-out path there is no
        # adjustment to be incomplete, and reporting a declined row there would conflate "you asked
        # for no adjustment" with "we could not finish one" -- two different reasons for the same
        # False, already distinguished by bfinance_corporate_actions_applied_detail.
        incomplete = (
            _incomplete_adjustment(clean_symbol, actions_extra, df=df) if factor_applied else None
        )
        scaled = factor_applied
        applied = factor_applied
        if vendor_adjusted and applied:
            # _resolve_adjustment cannot know this: it is asked about the actions feed, and the
            # reason the factor is 1.0 is a property of the WINNING VENDOR, not of the feed. Left
            # alone it would write "back-adjusted by the cumulative share-count factor from
            # nse-corporate-actions" on a frame whose prices were not touched here at all.
            applied_detail = (
                f"the winning price source ({price_record.get('source')}) already publishes these "
                f"bars restated for splits and bonuses, with demergers NOT applied, so bfinance "
                f"applied no further share-count factor -- the two do not compose, and applying "
                f"both would halve every bar a second time. Adj Close additionally carries the "
                f"dividend factor for ex-dates inside the window. attrs['price_basis'] reads "
                f"{PRICE_BASIS_VENDOR_SPLIT_ADJUSTED!r} rather than claiming an adjustment bfinance "
                f"did not make."
            )
        if incomplete is not None and applied:
            applied = False
            applied_detail = (
                f"{applied_detail} -- but the adjustment is INCOMPLETE and this frame does not "
                f"claim parity. The share-count factor WAS applied to O/H/L/C and Volume; it is "
                f"just not the whole factor. {incomplete['detail']}"
            )
        if adjust_corporate_actions and not synthetic and fetch_actions and not applied and not is_index_frame:
            # The one degradation that is not the caller's own choice. attrs carries the label for
            # whoever inspects the frame later; this is for whoever is watching the log now.
            # Once per frame, not per row, and non-fatal: a consumer that wants to fail hard reads
            # attrs["bfinance_adjustment_incomplete"] / ["bfinance_corporate_actions_applied"]
            # instead of parsing this line. Deliberately a logger call, not warnings.warn -- the
            # module's degradation channel is logger + attrs, and raising a Python warning as well
            # would duplicate one fact through two channels that can drift apart.
            logger.warning(
                "%s: yfinance parity NOT established. %s. attrs"
                "['bfinance_corporate_actions_applied'] is False and "
                "attrs['bfinance_adjustment_incomplete'] names the reason.",
                symbol, applied_detail,
            )
        if scaled:
            for column in ADJUSTED_PRICE_COLUMNS:
                df[column] = df[column].astype(float) * split_factor
            # Volume takes the INVERSE factor, so that price * volume -- the rupee value traded --
            # is the same quantity on both sides of a share-count event instead of stepping by
            # exactly F there. See :data:`VOLUME_COLUMN` for the measurement that establishes the
            # direction. Rounded back to int64 because a share count is a whole number; the
            # rounding error is under one share, so the invariant holds to ~1e-7 on a real bar.
            if VOLUME_COLUMN in df.columns:
                scaled_volume = df[VOLUME_COLUMN].astype(float) / split_factor
                df[VOLUME_COLUMN] = np.rint(scaled_volume).astype(np.int64)
        # Adj Close always carries BOTH factors, on either path. That is what makes it usable: on
        # the adjusted path it is Close x the dividend factor, and on the as-traded path it is the
        # full adjusted series, recoverable from the published prices. The flag, not the column,
        # tells the two apart.
        df[ADJ_CLOSE_COLUMN] = adjusted_close

        if auto_adjust and not unadjusted_detail:
            # GUARD 2 of 2, and the load-bearing one: this is the only place in the package that
            # multiplies a price column by a factor. When the actions series is the Screener.in
            # fiscal-year-end approximation the implied ratio IS computed above -- the
            # approximation dates a dividend 4-5 months late and carries no share-count data -- and
            # it is deliberately NOT applied. So O/H/L/C come back as the archive printed them.
            # Skipping the block is also why 'Adj Close' going missing is not a lie here: the
            # column is dropped by _history_columns on every auto_adjust=True call, so the column
            # set is yfinance's for the adjusted and the unadjusted frame alike, and the
            # difference is published on the two attrs keys rather than left to be inferred.
            #
            # yfinance's own shape, reproduced rather than approximated: utils.auto_adjust scales
            # Open/High/Low/Close by "Adj Close" / "Close" and drops the "Adj Close" column, leaving
            # Volume and the action columns exactly as they were. The drop is not written here --
            # _history_columns below already omits it whenever auto_adjust is True, the same way it
            # omits it for back_adjust -- so there is one place that decides the column set.
            #
            # The ratio, and not split_factor * dividend_factor, because the ratio is the definition
            # and it is measured off this frame's own two columns. On the adjusted path Close
            # already carries split_factor, so the ratio reduces to the dividend factor and the two
            # spellings agree; on the as-traded path (adjust_corporate_actions=False) Close carries
            # nothing and the ratio is the full share-count x dividend factor, which is what
            # auto_adjust=True is asking for anyway. Spelling it as the ratio is what makes the two
            # paths identical instead of two slightly different answers to one question.
            #
            # Volume is deliberately NOT scaled. It has already been restated by the inverse
            # share-count factor above, which is what keeps price * volume continuous across a
            # share-count event, and a dividend is a rupee amount paid out of the price -- not a
            # change in the number of shares that traded. yfinance leaves it alone for the same
            # reason, and a share count multiplied by a dividend ratio is not a share count.
            ratio = (df[ADJ_CLOSE_COLUMN] / df["Close"]).astype(float)
            # A zero or absent close would make the ratio inf/NaN, and a NaN here would silently
            # poison an entire price column. 1.0 is the only defensible fallback: a bar with no
            # close carries no information about its own adjustment, and the alternative -- letting
            # the NaN through -- would destroy a real value to express a real absence.
            ratio = ratio.replace([np.inf, -np.inf], np.nan).fillna(1.0)
            for column in ADJUSTED_PRICE_COLUMNS:
                df[column] = df[column].astype(float) * ratio

        # The one part of the adjustment this call cannot make, named rather than buried in a
        # docstring: a dividend with an ex-date after the last bar needs the close on the day
        # before it, and that bar is outside the fetch. Recorded so a consumer measuring against
        # yfinance can see the size of the gap instead of discovering it. (Measured: RELIANCE
        # 0.86%, HDFCBANK 3.03% on Adj Close, uniform across the window, zero effect on O/H/L/C.)
        if dividends_history is not None and not getattr(dividends_history, "empty", True):
            pending = dividends_history[
                (dividends_history.index > df.index[-1]) & (dividends_history > 0)
            ]
            if len(pending):
                df.attrs["bfinance_actions_unapplied_dividends"] = [
                    {"ex_date": str(stamp.date()), "amount": float(amount)}
                    for stamp, amount in pending.items()
                ]

        if rounding:
            # Rounded AFTER the auto_adjust scaling, so what is rounded is what is returned.
            for column in ADJUSTED_PRICE_COLUMNS:
                df[column] = df[column].round(2)
            # "Adj Close" is rounded only when it survives into the frame, and the question of
            # whether it survives is asked of _history_columns rather than of df.columns here --
            # one function owns the column set, and a second spelling of the same condition is a
            # second thing that can drift. auto_adjust=True has already removed the column by
            # this point, and rounding one that is not there is a KeyError.
            if ADJ_CLOSE_COLUMN in self._history_columns(auto_adjust, back_adjust, actions):
                df[ADJ_CLOSE_COLUMN] = df[ADJ_CLOSE_COLUMN].round(2)

        df = df[self._history_columns(auto_adjust, back_adjust, actions)]
        df.index.name = "Date"

        # Filter by start (inclusive) / end (exclusive) matching yfinance
        if start:
            start_ts = pd.to_datetime(start)
            if df.index.tz is not None:
                start_ts = (
                    start_ts.tz_localize("Asia/Kolkata")
                    if start_ts.tzinfo is None
                    else start_ts.tz_convert(df.index.tz)
                )
            elif start_ts.tzinfo is not None:
                start_ts = start_ts.tz_convert("Asia/Kolkata").tz_localize(None)
            df = df[df.index >= start_ts]
        if end:
            end_ts = pd.to_datetime(end)
            if df.index.tz is not None:
                end_ts = (
                    end_ts.tz_localize("Asia/Kolkata")
                    if end_ts.tzinfo is None
                    else end_ts.tz_convert(df.index.tz)
                )
            elif end_ts.tzinfo is not None:
                end_ts = end_ts.tz_convert("Asia/Kolkata").tz_localize(None)
            df = df[df.index < end_ts]

        if not keepna:
            df = df.dropna(how="all")

        if resample is not None and not df.empty:
            df = _resample_ohlcv(df, resample)
            # The resample rule IS the delivered spacing, so it is read off the request
            # rather than inferred back out of the index. Inference is only needed when
            # no resampling happened, which is the daily-request case and the one where
            # the feed can hand back something coarser than was asked for.
            delivered_interval = "1wk" if resample == "weekly" else "1mo"
        else:
            delivered_interval = _infer_bar_interval(df.index)

        interval_detail = _interval_mismatch_detail(norm_interval, delivered_interval)
        if interval_detail:
            # Logged as well as published. The package's degradation channel is
            # logger + attrs, and the two carry the same sentence so they cannot drift.
            logger.warning("%s: %s", symbol, interval_detail)

        if synthetic:
            df.attrs["bfinance_synthetic_ohlc"] = True
        else:
            df.attrs["bfinance_synthetic_ohlc"] = False
        # Two independent facts, both required, because either one alone lets a consumer believe
        # the wrong thing: WHERE the bars came from, and WHETHER those bars are restated onto
        # today's share count. A frame can be real-but-unadjusted (as-traded bhavcopy) and a
        # frame can be synthetic; neither implies the other.
        df.attrs["bfinance_ohlc_source"] = ohlc
        # WHERE the rows were read from, as distinct from what they are: "network" on the
        # default path, "mirror" when the local tape held the whole window, "mirror+network"
        # when it held part of it and NSE supplied the rest. A consumer asking "how stale can
        # this be?" reads this key and not the feed label.
        df.attrs["bfinance_source"] = source
        # The full mirror record, on every frame. ``days_missing`` is the honest-gap list, and
        # it is empty on every frame this method returns -- a non-empty one alongside rows would
        # mean a short frame dressed as a complete answer, which is the defect this whole
        # integration exists to make impossible.
        df.attrs["bfinance_mirror"] = mirror_state
        df.attrs["bfinance_corporate_actions_applied"] = applied
        df.attrs["bfinance_corporate_actions_applied_detail"] = applied_detail
        # The one key a consumer needs to detect a half-done adjustment without reading logs. It is
        # present on EVERY frame -- None when the adjustment is complete -- so the check is
        # ``df.attrs["bfinance_adjustment_incomplete"] is not None`` and never a probe for absence.
        df.attrs["bfinance_adjustment_incomplete"] = incomplete
        # Were the four price columns restated on THIS call, and if not, why not. A second,
        # deliberately separate fact from the two above: `scaled` is what the DATA did, `applied`
        # is whether the frame claims a COMPLETE adjustment, and this is the plain question a
        # consumer asks about a frame they are about to compute returns from. Both keys are on
        # every frame -- the populated one and the empty one -- so the check is
        # ``df.attrs["bfinance_adjustment_applied"] is True`` and never a probe for absence. The
        # detail is a stable ``str``, empty when the adjustment WAS applied, following
        # bfinance_window_truncated / _detail rather than bfinance_bar_interval_mismatch: a
        # caller who branches on the bool must not have to know that "" and None are different
        # answers to "was it applied".
        df.attrs[ADJUSTMENT_APPLIED_ATTR] = bool(
            scaled
            or (
                not auto_adjust
                and not synthetic
                and adjust_corporate_actions
                and fetch_actions
                and actions_source == ACTIONS_SOURCE_SCREENER
                and not unadjusted_detail
            )
        )
        df.attrs[ADJUSTMENT_APPLIED_DETAIL_ATTR] = unadjusted_detail
        # Which basis the rupee prices in this frame actually sit on. Set on every path, including
        # the empty one, because a frame with no bars is exactly the frame a consumer is most
        # likely to treat as "nothing to worry about".
        df.attrs["price_basis"] = (
            PRICE_BASIS_AS_TRADED
            if is_index_frame
            else self._price_basis(
                synthetic=synthetic, scaled=scaled, vendor_adjusted=vendor_adjusted
            )
        )
        # What the bars actually are spaced at, which is NOT the interval that was
        # requested. Present on every frame, including the empty one (where it is None,
        # because no bars exist to measure), so a consumer reads one key instead of
        # probing for its absence.
        df.attrs["bfinance_bar_interval"] = delivered_interval
        # None when the delivered spacing is what was asked for, or finer, or
        # undeterminable. A sentence naming both when it is coarser. The check is
        # ``df.attrs["bfinance_bar_interval_mismatch"] is not None``.
        df.attrs["bfinance_bar_interval_mismatch"] = interval_detail
        # Which feed produced the Dividends / Stock Splits columns, so a frame built on the
        # fiscal-year-end approximation is never mistaken for one carrying true ex-dates.
        df.attrs["bfinance_actions_source"] = actions_source or ACTIONS_SOURCE_NONE
        df.attrs["bfinance_actions_source_detail"] = actions_detail
        if actions and actions_source == ACTIONS_SOURCE_NSE:
            df.attrs["bfinance_adj_close_source"] = (
                "back-adjusted Close by NSE ex-dated corporate actions: O/H/L/C carry the "
                "share-count factor over the whole history, Volume carries its inverse, and "
                "Adj Close carries the share-count factor plus the dividend factor for ex-dates "
                "inside the window"
                if scaled
                else "back-adjusted Close by NSE ex-dated corporate actions (prices as traded; "
                "only Adj Close is restated)"
            )
        if actions and actions_source == ACTIONS_SOURCE_SCREENER and applied:
            df.attrs["bfinance_adj_close_source"] = (
                "back-adjusted Close by the labelled Screener.in fiscal-year-end approximation, "
                "whose ex-dates are ~4-5 months late; O/H/L/C carry the share-count factor and "
                "Adj Close adds the in-window dividend factor"
            )
        # The four price-source keys, last so nothing above can overwrite them. Set on the empty
        # frame too (see the early return), because a consumer must be able to read one key on
        # every frame this method returns rather than probing for the absence of one.
        self._publish_price_source(df, price_record)
        # And the two window keys, on the populated frame for the same reason: a consumer must be
        # able to read one key on every frame this method returns, truncated or not, rather than
        # probing for the absence of one -- and the truncated frame is the populated one, since a
        # period='max' request that was clamped still comes back full of real, correct bars.
        self._publish_window_truncation(df, window_record)
        return df

    # ------------------------------------------------------------------ the price-source cascade
    #
    # Everything below is reached only when `source=`/`sources=` was named or a PriceSourceRouter
    # was injected. With neither, fetch_history still calls _fetch_bhavcopy_bars directly and the
    # registry is never imported -- which is the whole reason the shipped default is unchanged
    # and the reason the ~130 existing two-argument OHLCVEngine(...) constructions keep working.

    async def _fetch_cascade_bars(
        self,
        symbol: str,
        clean_symbol: str,
        start: Union[str, datetime] | None,
        end: Union[str, datetime] | None,
        days: int,
        names: Sequence[str],
        mirror,
        requires: Sequence[str] | None = None,
    ) -> tuple:
        """Bars from the source cascade, plus the transport, provenance and window records.

        Returns ``(rows, mirror_state, price_record, window_record)``.

        The whole-market-to-one-symbol narrowing happens here rather than in each source, because
        the registry rows are deliberately inconsistent about it: ``nse-bhavcopy`` is a whole-market
        archive with no symbol argument, while the other three are per-symbol. Narrowing in one
        place is what lets the same post-processing run over any of them.

        The window is clamped to :data:`BHAVCOPY_FIRST_DATE`, and the decision is reported rather
        than only logged -- the cascade clamps here for the same reason the direct reader does: the
        request it carries is a *date range*, and a source that costs one request per day in the
        span it is handed must never be asked for 25 years because a caller wrote ``period="max"``.
        Clamping can only ever ask for less, and the per-source window filtering downstream (the
        ``start``/``end`` filter, and
        :func:`bfinance.sources.price_provider.narrow` on that vendor's own route) is unaffected.
        ``window_record`` is returned rather than logged-and-forgotten so the caller can publish it
        on the frame; a clamp that only reaches the log is a clamp the returned object cannot
        report, which is the whole defect.
        """
        # Lazy: tests/test_public_surface.py requires that `import bfinance` does not pull this
        # layer in, and this is the only place in the package that needs it.
        from bfinance.config import get_config
        from bfinance.sources import cascade as sources_cascade

        router = self.price_sources
        registry = getattr(router, "registry", None) if router is not None else None
        health = getattr(router, "health", None) if router is not None else None
        fetch = getattr(router, "fetch", None) if router is not None else None

        effective_names = list(names)
        if not get_config().allow_unofficial:
            if effective_names:
                allowed = [n for n in effective_names if n not in _UNOFFICIAL_PRICE_SOURCES]
                if not allowed:
                    raise RealOHLCUnavailableError(
                        f"{symbol}: unofficial price source(s) {effective_names!r} disallowed "
                        "under allow_unofficial=False."
                    )
                effective_names = allowed
            else:
                from bfinance.sources.registry import default_registry

                reg_obj = registry if registry is not None else default_registry()
                effective_names = [
                    spec.name
                    for spec in reg_obj.specs_for(PRICE_CAPABILITY)
                    if spec.name not in _UNOFFICIAL_PRICE_SOURCES
                ]

        start_ts = self._window_start(start, days)
        if end is not None:
            end_ts = pd.Timestamp(end)
            end_ts = end_ts.tz_localize(IST) if end_ts.tzinfo is None else end_ts.tz_convert(IST)
        else:
            end_ts = pd.Timestamp.now(tz=IST)
        needs_bhavcopy_floor = (not effective_names) or (BHAVCOPY_SOURCE in effective_names)
        if needs_bhavcopy_floor:
            floor = pd.Timestamp(BHAVCOPY_FIRST_DATE, tz=IST)
            window_record = _window_truncation_record(start_ts, floor)
            if window_record["truncated"]:
                logger.warning("%s: %s", symbol, window_record["detail"])
                start_ts = floor
        else:
            window_record = {"truncated": False, "detail": ""}

        ml_period = next(
            (p for p, limit in (("1M", 31), ("3M", 92), ("6M", 185), ("1Y", 366), ("5Y", 1830), ("10Y", 3660), ("20Y", 7320)) if days <= limit),
            "30Y",
        )

        request = {
            "symbol": clean_symbol,
            # The screener chart adapter reads `ticker`; every other adapter reads `symbol`.
            # Both are sent rather than one, because the adapters are the layer that knows each
            # entry point's parameter name and a request is a mapping, not a signature.
            "ticker": clean_symbol,
            "start": start_ts.strftime("%Y-%m-%d"),
            "end": end_ts.strftime("%Y-%m-%d"),
            "days": days,
            "period": ml_period,
            "capability": PRICE_CAPABILITY,
        }
        basis = self._requested_price_basis(effective_names, registry)
        only = tuple(effective_names) or None
        # ONE definition of "which columns this request needs", shared by the two cascade calls
        # below and by the post-hoc check on the winner's frame. They used to disagree: the two
        # calls were handed the caller's raw ``requires`` -- ``None`` for every ordinary
        # ``history()``, since the signature default is deliberately not the column list -- while
        # the check independently defaulted to the four price columns. With ``requires is None``
        # the cascade therefore planned and resolved with NO column requirement at all, so
        # ``marketlens-close`` (first among the as-traded rows, and it publishes only Close and
        # Volume) was committed to *and only then* refused for the Open/High/Low it never had: a
        # hard :class:`RealOHLCUnavailableError` with no failover, while ``nse-bhavcopy`` -- which
        # publishes every column -- was never asked.
        cascade_requires = tuple(requires) if requires else ("Open", "High", "Low", "Close")
        # The plan is computed here, not only inside resolve(), and that is the whole reason
        # `bfinance_price_source_attempts` can be a complete account. resolve() returns the moment
        # one provider answers, so its own `attempts` stops there -- which is right for a caller
        # asking "what happened" and wrong for a consumer reading the routing picture off a frame,
        # because the sources that were passed over AHEAD of the winner would be missing. plan()
        # computes every exclusion without calling anything, so merging the two gives the whole
        # try-order in the order it was actually considered.
        planned = sources_cascade.plan(
            PRICE_CAPABILITY, basis=basis, registry=registry, health=health, only=only,
            requires=cascade_requires,
        )
        resolved = sources_cascade.resolve(
            PRICE_CAPABILITY,
            request=request,
            basis=basis,
            registry=registry,
            health=health,
            fetch=fetch,
            only=only,
            requires=cascade_requires,
        )
        # The winner's frame, used WHOLE. Not concatenated with anything, not re-based, not
        # blended with a fallback's bars: Basis.comparable() already refused the only two
        # sources that disagree, and stitching a second vendor's bars onto this one would put a
        # move in the series that never happened.
        value = resolved.value
        if not hasattr(value, "empty") or not hasattr(value, "columns"):
            raise RealOHLCUnavailableError(
                f"{symbol}: price source {resolved.source!r} answered a {PRICE_CAPABILITY!r} "
                f"request with {type(value).__name__}, which is not a frame. bfinance builds a "
                f"history out of bars and will not derive them from a value it does not "
                f"understand; a real feed serving an unexpected shape is a bug worth raising."
            )
        # The columns the WINNER must have. A caller's declared requirement replaces the four
        # price columns when it gave one, because a close-only request answered by MarketLens is a
        # real answer and the O/H/L check would refuse it for a column nobody asked for.
        required = tuple(requires) if requires else ("Open", "High", "Low", "Close")
        missing = [c for c in required if c not in value.columns]
        if missing:
            raise RealOHLCUnavailableError(
                f"{symbol}: price source {resolved.source!r} answered a {PRICE_CAPABILITY!r} "
                f"request with a frame missing {missing}. Refusing to synthesize them: a "
                f"fabricated Open/High/Low is indistinguishable from a real one, which is the "
                f"defect this package exists to not produce."
            )
        bars = self._tidy_bars(
            symbol,
            _select_symbol_rows(value, clean_symbol),
            dict(getattr(value, "attrs", {}) or {}),
            label=f"{resolved.source} bars",
            required=required,
        )
        # The mirror is a transport for ONE vendor, and the cascade's whole job is choosing the
        # vendor. Recorded rather than silently skipped, because a caller who enabled the mirror
        # and then named a source would otherwise have no way to know their local tape stopped
        # being consulted -- and logged, because a silently-ignored cache is the same defect
        # shape as a silently-ignored cache hit.
        mirror_state = _mirror_state(
            reason=(
                "the price-source cascade was engaged (source=/sources= or an injected "
                "PriceSourceRouter), which routes the bhavcopy through bfinance.sources rather "
                "than through this module's mirror-aware reader; the local mirror is not consulted "
                "on that path"
            )
        )
        if self._mirror_spec(mirror) is not None:
            logger.warning(
                "%s: a local mirror is configured but the price-source cascade is in force, so the "
                "mirror is not consulted on this call. Drop source=/sources= to keep reading it, "
                "or accept that the vendor attrs['%s'] names is being fetched over the network.",
                symbol, PRICE_SOURCE_ATTR,
            )
        return bars, mirror_state, self._price_source_record(resolved, planned), window_record

    @staticmethod
    def _requested_price_basis(names: Sequence[str], registry) -> Any:
        """The vendor basis this call must be served on, or a refusal naming the conflict.

        Derived from the sources the caller NAMED, not from the registry's first row, and that
        difference is the whole design. ``plan()``'s own default is "the first registered source's
        basis", which is right for a caller who named nothing and wrong for one who named
        ``sources=["trendlyne-ohlc"]``: taking it there would request as-traded prices from a
        source that publishes only split-adjusted ones, and the honest answer to that is a refusal
        rather than a silent substitution.

        Two named sources that publish different bases are refused for the same reason, with the
        conflict spelled out -- a failsafe list has to be on ONE basis to be a failsafe, and the
        error says which bases are actually on offer rather than making the caller read the
        registry.
        """
        from bfinance.sources.model import basis_from  # lazy: opt-in isolation

        reg = registry
        if not names:
            # The engine post-processes what it is given -- it applies the share-count factor
            # itself -- so it needs an UNADJUSTED series to start from. as_traded is also the only
            # price basis in the default registry with genuine redundancy (bhavcopy and
            # MarketLens), so it is the basis a failsafe can actually fail over on.
            return basis_from(DEFAULT_PRICE_BASIS)
        if reg is None:
            from bfinance.sources.registry import DEFAULT

            reg = DEFAULT
        shared: set | None = None
        published: dict[str, list] = {}
        for name in names:
            spec = reg.source(name)
            if spec is None:  # pragma: no cover - resolve_price_source_names already refused it
                continue
            published[name] = [b.value for b in spec.bases]
            available = {b.value for b in spec.bases}
            shared = available if shared is None else (shared & available)
        if not shared:
            raise ValueError(
                f"the price sources named publish bases that do not overlap, so they are not a "
                f"failsafe for one another and cannot be tried in order: {published}. A failsafe "
                f"list has to be on a single price basis, because bfinance will not splice two of "
                f"them into one series -- a 1:2 split would then read as a -50% move that never "
                f"happened. Name the sources for one basis, or run two calls."
            )
        if len(shared) > 1:
            raise ValueError(
                f"the price sources named publish several bases ({sorted(shared)}), so the basis "
                f"of this request is ambiguous: {published}. Name a single source, or name sources "
                f"that agree."
            )
        return basis_from(next(iter(shared)))

    @staticmethod
    def _price_source_record(resolved, planned=None) -> dict:
        """The four attrs values, as one dict the caller can inspect and the engine can spread.

        Built in one place so a frame cannot claim ``degraded=False`` while its own attempt list
        contains a failure -- the same rule :func:`bfinance.sources.cascade._finish` applies, for
        the same reason.

        ``degraded`` is taken from the cascade rather than recomputed, because the cascade's rule is
        the careful one: a source SKIPPED for being on the wrong basis is not degradation (the
        system did the only thing available) while a source ASKED and failed is (the caller wanted
        that answer and did not get it). Recomputing it here as "was anything skipped?" would make
        every as-traded request look degraded, because the adjusted sources are always skipped.

        ``planned`` is the cascade's own pre-computed exclusion list, merged in so the published
        ``attempts`` covers the WHOLE try-order rather than the prefix up to the winner. The
        resolution's own record wins on any source both know about, so this can add rows and never
        overwrite one; the order is the try-order either way, which is the order a reader needs.
        """
        records: dict[str, dict] = {}

        def _payload(attempt) -> dict:
            return {
                "source": attempt.provider,
                "outcome": attempt.outcome,
                "called": attempt.called,
                "reason": attempt.reason,
                "basis": attempt.basis.value if attempt.basis is not None else None,
            }

        for attempt in resolved.attempts:
            records[attempt.provider] = _payload(attempt)
        for attempt in getattr(planned, "attempts", ()) or ():
            records.setdefault(attempt.provider, _payload(attempt))
        rank = {
            spec.name: index
            for index, spec in enumerate(getattr(planned, "ordered", ()) or ())
        }
        attempts = sorted(records.values(), key=lambda row: rank.get(row["source"], len(rank)))
        return {
            "source": resolved.source,
            "attempts": attempts,
            "degraded": bool(resolved.degraded),
            "detail": OHLCVEngine._price_source_detail(resolved, attempts),
            # Read by the adjustment step, not published as a key: it decides whether a
            # share-count factor may be applied at all. True when the winner published bars that
            # already carry one.
            "vendor_adjusted": resolved.basis.value != DEFAULT_PRICE_BASIS,
        }

    @staticmethod
    def _price_source_detail(resolved, attempts: Sequence[Mapping]) -> str:
        """One sentence naming what was tried and what failed, in the order it happened.

        A sentence and not a list, because the list is already on the frame under
        ``bfinance_price_source_attempts`` and this key exists for the reader who will not parse
        that. It distinguishes the three cases that must never be confused: answered first time,
        answered after a failure, and answered after everything eligible was passed over. The
        MERGED attempt list is passed in rather than ``resolved.attempts``, because the cascade
        stops recording the moment a provider answers and a sentence that omitted the sources
        passed over would describe a routing decision the frame's own list contradicts.

        A source passed over contributes only the FIRST sentence of its reason, and that is not
        cosmetics. A basis skip's reason is "<one authored sentence>. <the row's whole registry
        note>", and a registry note is a measured essay by design -- the one for the split-adjusted
        row is 900 characters of arithmetic about HDFCBANK. Pasting that into a key documented as
        a sentence produces a 4 KB "sentence" nobody reads, on every as-traded call. The ledger
        under ``bfinance_price_source_attempts`` keeps the whole reason, so the measurement still
        travels with the frame; this key is the summary.
        """
        failed = [a for a in attempts if a["outcome"] == "failed"]
        skipped = [a for a in attempts if not a["called"]]
        if not failed:
            passed = (
                "nothing ahead of it failed, so this is first choice and the frame is not "
                "degraded"
            )
        else:
            names = ", ".join(
                f"{a['source']} ({OHLCVEngine._brief(a['reason'])})" if a["reason"] else a["source"]
                for a in failed
            )
            passed = (
                f"it was asked first, failed ({names}), and the frame is therefore DEGRADED -- "
                f"second choice, not first"
            )
        tail = ""
        if skipped:
            tail = " " + "; ".join(
                f"{a['source']} was not asked: {OHLCVEngine._first_sentence(a['reason'])}"
                for a in skipped
            )
        return (
            f"{resolved.source} answered the {resolved.basis.value} price history on the "
            f"{resolved.basis_requested.value} basis, {passed}.{tail}"
        )

    @staticmethod
    def _brief(reason: str | None) -> str:
        """A failure reason on one line, whole.

        :func:`bfinance.sources.cascade._short` already collapses a traceback into
        ``"ClassName: message"`` and caps it at 300 characters, so a failure needs no trimming --
        only whitespace, since these strings travel into ``attrs``.
        """
        return " ".join((reason or "").split())

    @staticmethod
    def _first_sentence(reason: str | None) -> str:
        """The leading sentence of a skip reason, with the registry's note taken back off it.

        A basis skip reads ``"publishes only the split_adjusted basis, and the as_traded basis was
        requested. <the row's whole note>"``. The note is measured evidence and it is worth
        carrying -- in ``bfinance_price_source_attempts``, where a machine reads it. It is not
        worth carrying twice, in a key documented as a sentence.
        """
        text = OHLCVEngine._brief(reason)
        head, separator, _tail = text.partition(". ")
        if separator and head:
            return f"{head}."
        return text

    @staticmethod
    def _direct_price_source_record(ohlc: str, router_present: bool) -> dict:
        """The four attrs values for a frame the cascade did not build.

        Every value is the honest one rather than a plausible one. ``source`` is ``None`` and
        ``attempts`` is empty because no registry row was asked -- publishing a vendor name here
        would be a claim about a routing decision that was never made, and the feed is already
        named, truthfully, by ``attrs["bfinance_ohlc_source"]``. ``degraded`` is ``False``
        because there is no alternative to have been denied: the caller got the only thing this
        path can produce.
        """
        note = (
            " A PriceSourceRouter was injected on this engine, so the cascade WOULD have run; "
            "ohlc='synthetic' is the legacy close-only path and is deliberately not routed through "
            "it."
            if ohlc == "synthetic" and router_present
            else (
                " No PriceSourceRouter was injected and no source= / sources= was named, so the "
                "shipped direct path ran and no source was tried and no fallback was available."
                if ohlc != "synthetic"
                else ""
            )
        )
        return {
            "source": None,
            "attempts": [],
            "degraded": False,
            "detail": (
                f"the direct ohlc={ohlc!r} reader answered; no price-source cascade ran, so there "
                f"is no try-order, no attempt list and nothing to be degraded from.{note} The feed "
                f"is attrs['bfinance_ohlc_source'] and the transport is attrs['bfinance_source']; "
                f"name a vendor with source= / sources= to engage the cascade."
            ),
            "vendor_adjusted": False,
        }

    @staticmethod
    def _publish_price_source(frame: pd.DataFrame, record: Mapping) -> pd.DataFrame:
        """Write the four price-source keys onto a frame, populated or empty, and return it.

        All four are always present. A consumer reads ``attrs["bfinance_price_source_degraded"]``
        rather than probing for the key's absence, and an empty frame is precisely the frame a
        consumer is most likely to treat as "nothing went wrong".
        """
        frame.attrs[PRICE_SOURCE_ATTR] = record.get("source")
        frame.attrs[PRICE_SOURCE_ATTEMPTS_ATTR] = list(record.get("attempts") or ())
        frame.attrs[PRICE_SOURCE_DEGRADED_ATTR] = bool(record.get("degraded"))
        frame.attrs[PRICE_SOURCE_DETAIL_ATTR] = record.get("detail")
        return frame

    def _narrow_price_frame(
        self,
        symbol: str,
        bars: pd.DataFrame,
        requires: Sequence[str],
        *,
        synthetic: bool,
        ohlc_source: str,
        source: str,
        price_record: Mapping,
        mirror_state: Mapping,
        window_record: Mapping,
    ) -> pd.DataFrame:
        """The winner's frame, narrowed to the columns the caller named, and nothing else.

        What a ``requires=`` call returns, and the reason it is a separate return rather than a
        flag on the yfinance path: everything below this point in :meth:`fetch_history` derives
        ``Adj Close`` from the dividend factor, scales Open/High/Low by the share-count factor,
        restates Volume by its inverse and emits ``Dividends``/``Stock Splits``. All five need
        Open/High/Low and the corporate-actions feed, which is precisely what a caller saying
        ``requires=("Close",)`` has said they do not want. Running them anyway would either raise on
        the missing columns or -- worse -- leave an ``auto_adjust``-shaped frame in front of a
        caller who never asked for one.

        So the narrow frame carries the **provenance keys and nothing else**: the four
        price-source keys and the two window keys, on the populated and the empty frame alike, plus
        ``price_basis`` and ``bfinance_ohlc_source``. It carries no ``Adj Close``, no action columns
        and no adjustment flags, and the absence is the point: a key reading ``False`` on a frame
        whose prices were never restated would be indistinguishable from a frame that was restated
        and failed part-way.

        Raises:
            RealOHLCUnavailableError: the winner's frame does not carry a column the caller asked
                for. A narrow request is a *permission* to return fewer columns, never a licence to
                return a column that is not there.
        """
        wanted = list(dict.fromkeys(requires))  # de-duplicated, order kept: the caller's own
        missing = [column for column in wanted if column not in bars.columns]
        if missing:
            raise RealOHLCUnavailableError(
                f"{symbol}: the price source answered a column-narrow request for {wanted} with a "
                f"frame that has no {missing}. Refusing to fill them: a fabricated column is "
                f"indistinguishable from a measured one, and a narrow request is a statement about "
                f"which columns the caller needs, not a licence to invent the rest."
            )
        frame = bars[wanted]
        frame.attrs = dict(getattr(bars, "attrs", {}) or {})
        frame.attrs["bfinance_synthetic_ohlc"] = bool(synthetic)
        frame.attrs["bfinance_ohlc_source"] = ohlc_source
        frame.attrs["bfinance_source"] = source
        frame.attrs["bfinance_mirror"] = dict(mirror_state)
        # Nothing was scaled, so the basis is the winner's own: as-traded, unless the winner had
        # already published a share-count restatement. Never the adjusted label -- claiming an
        # adjustment that did not happen is the one label this frame must not carry.
        frame.attrs["price_basis"] = self._price_basis(
            synthetic, False, bool(price_record.get("vendor_adjusted"))
        )
        frame.attrs["bfinance_price_source_columns"] = tuple(wanted)
        self._publish_price_source(frame, price_record)
        self._publish_window_truncation(frame, window_record)
        return frame

    @staticmethod
    def _publish_window_truncation(frame: pd.DataFrame, record: Mapping) -> pd.DataFrame:
        """Write the two window keys onto a frame, populated or empty, and return it.

        ``bfinance_window_truncated`` is the bool a consumer branches on and
        ``bfinance_window_truncated_detail`` is always a ``str`` -- empty when nothing was clamped,
        a sentence when it was. Both are present on every frame, following
        ``bfinance_price_source_degraded`` / ``_detail`` rather than
        ``bfinance_bar_interval_mismatch``, because a detail-or-``None`` key forces the reader to
        know that ``None`` means "fine" and ``""`` means "fine" is a different answer, while a
        stable ``str`` does not. The check is
        ``df.attrs["bfinance_window_truncated"] is True`` and never a probe for absence.
        """
        frame.attrs["bfinance_window_truncated"] = bool(record.get("truncated"))
        frame.attrs["bfinance_window_truncated_detail"] = record.get("detail") or ""
        return frame

    @staticmethod
    def _price_basis(synthetic: bool, scaled: bool, vendor_adjusted: bool = False) -> str:
        """Name the rupee-price basis of this frame, as one of the ``PRICE_BASIS_*`` constants.

        This is the attribute a consumer should branch on instead of inferring the basis from the
        values. Five sources on four different bases for one stock is a real hazard -- bhavcopy is
        the exchange print, yfinance's raw OHLC are already split-adjusted, and the two differ by
        the full action factor over whole date ranges -- so the package that resolves them is the
        one place that should say which one it used.

        Deliberately *not* named ``"yfinance_adjusted"``. It is not yfinance parity: no demerger,
        buy-back, rights issue or per-unit distribution is applied, and no dividend reaches
        O/H/L/C. ``as_traded_share_count_adjusted`` says what was done instead of claiming parity
        that the unconverted-row gap makes untrue.

        ``vendor_adjusted`` is the third case and is checked BEFORE ``scaled``, because the two
        would otherwise report the same string. When the cascade's winner published split/bonus
        restated bars, ``scaled`` can legitimately be ``True`` -- bfinance did derive a factor --
        while having multiplied by 1.0, so ``as_traded_share_count_adjusted`` would be a false
        claim about this frame. The winner's own basis is published instead.
        """
        if synthetic:
            return PRICE_BASIS_SYNTHETIC
        if vendor_adjusted:
            return PRICE_BASIS_VENDOR_SPLIT_ADJUSTED
        return (
            PRICE_BASIS_SHARE_COUNT_ADJUSTED if scaled else PRICE_BASIS_AS_TRADED
        )

    @staticmethod
    def _resolve_adjustment(
        synthetic: bool,
        actions: bool,
        adjust_corporate_actions: bool,
        actions_source: str | None,
        actions_detail: str,
        share_count_observable: bool = True,
    ) -> tuple:
        """Decide whether the factor is applied to the price columns, and say why either way.

        Returns ``(applied, detail)``. The detail string is not decoration: it is the only place a
        consumer learns WHICH of the four not-adjusted cases they are in, and the rule is that
        there is no silent fifth case. Every path out of here either applies the factor or names the
        reason it did not.

        There IS a fifth case -- a factor that was applied but is not the whole factor, because the
        feed recorded action classes this engine declines to convert. It cannot be decided here,
        because it needs the resolved actions' ``extra``, so it is layered on top by
        :func:`_incomplete_adjustment` in the caller. What matters is that the layering happens
        *before* the columns are scaled, so the flag and the data can never disagree: this method
        answers "was a factor derived", the incompleteness check answers "is it complete", and
        attrs reports the second.

        A requested-but-unresolvable factor degrades to as-traded plus this label rather than
        raising. bfinance's convention is lenient degradation -- an answer with a truthful label --
        and the alternative (a raise) would take out a price feed that is otherwise perfectly
        good, because a corporate-actions endpoint had a bad minute. What is never acceptable is
        the third option, which is silently unadjusted.
        """
        if synthetic:
            # The close-only Screener feed has no corporate-action series of its own, and this
            # path is already flagged as fabricated OHLC. Touching it would be a second change
            # to a frame whose contract is "unchanged legacy behaviour".
            return False, (
                "synthetic path: close-only Screener feed with derived Open/High/Low is never "
                "back-adjusted"
            )
        if not adjust_corporate_actions:
            return False, (
                "as-traded bhavcopy prices, requested explicitly (adjust_corporate_actions=False)"
            )
        if not actions:
            # The factor is derived from the actions, so asking for no actions means there is
            # nothing to apply. Recorded rather than quietly assumed, because the caller did ask
            # for the default basis and did not get it.
            return False, (
                "corporate actions were not requested (actions=False), so no factor exists to "
                "apply; pass actions=True for the yfinance-parity adjusted basis"
            )
        if actions_source in (None, ACTIONS_SOURCE_NONE):
            return False, (
                "as-traded bhavcopy prices: no corporate-action source could be resolved, so "
                f"yfinance parity is NOT established. {actions_detail}"
            )
        if actions_source == ACTIONS_SOURCE_SCREENER or share_count_observable is False:
            return False, (
                "as-traded prices: the Screener.in fiscal-year-end approximation is share-count "
                "blind (splits and bonuses are not observable from a P&L), so no share-count "
                "factor was applied to O/H/L/C. See bfinance_actions_source_detail"
            )
        return True, (
            f"O/H/L/C back-adjusted by the cumulative share-count factor from {actions_source} "
            f"(over the instrument's whole history); Adj Close adds the dividend factor for "
            f"ex-dates inside the window"
        )

    async def _load_profile(self, symbol: str):
        """Load a Screener.in company profile — the *approximation* fallback only.

        Deliberately a thin delegation to the injected screener client. It is reached solely when the
        NSE corporate-actions feed is unreachable, and the caller labels the result accordingly, so
        the approximation can never quietly become the primary source.
        """
        from bfinance.config import get_config

        if not get_config().allow_unofficial:
            return None
        loader = getattr(self.screener, "get_company_profile", None)
        if loader is None:
            return None
        try:
            return await loader(symbol)
        except TickerNotFoundError:
            from bfinance.config import get_config
            cfg_prof = get_config()
            if cfg_prof.policy != "live_only" and (cfg_prof.prefer_lake or cfg_prof.policy == "lake_only"):
                try:
                    from bfinance.lake.client import default_lake
                    ident = default_lake().resolve(symbol)
                    if ident.symbol and ident.symbol.upper() != symbol.upper():
                        return await loader(ident.symbol)
                except Exception:
                    pass
            raise

    async def _fetch_synthetic_bars(
        self, clean_symbol: str, days: int, raise_errors: bool
    ) -> pd.DataFrame:
        """
        Opt-in legacy path: Close + Volume from the close-only Screener chart API, with
        Open/High/Low *invented* from Close. Kept only behind ``ohlc="synthetic"``.
        """
        from bfinance.config import get_config

        if not get_config().allow_unofficial:
            err = UpstreamServiceError(
                f"{clean_symbol}: Screener chart fetch is disallowed under allow_unofficial=False."
            )
            if raise_errors:
                raise err
            logger.warning("%s: %s Returning empty DataFrame.", clean_symbol, err)
            return pd.DataFrame()
        try:
            chart_df = await self.screener.get_chart_timeseries(clean_symbol, metric="price", days=days)
        except Exception as e:
            if raise_errors:
                raise
            logger.warning("%s: No price data found (%s). Returning empty DataFrame.", clean_symbol, e)
            return pd.DataFrame()

        if chart_df.empty or "Price" not in chart_df.columns:
            return pd.DataFrame()

        chart_df = _localize_ist(chart_df)
        close_series = chart_df["Price"].astype(float)
        volume_series = (
            chart_df["Volume"].astype(float)
            if "Volume" in chart_df.columns
            else pd.Series(0.0, index=chart_df.index)
        )

        df = pd.DataFrame(index=chart_df.index)
        df["Close"] = close_series

        # Previous close for daily open reference
        prev_close = close_series.shift(1).bfill()
        df["Open"] = prev_close

        # High and Low envelope
        df["High"] = np.maximum(df["Open"], df["Close"]) * 1.002
        df["Low"] = np.minimum(df["Open"], df["Close"]) * 0.998

        df["Volume"] = volume_series.fillna(0).astype(np.int64)
        return df

    async def _fetch_bhavcopy_bars(
        self, symbol: str, clean_symbol: str,
        start: Union[str, datetime] | None, end: Union[str, datetime] | None,
        days: int, raise_errors: bool = False, mirror=None,
    ) -> tuple:
        """
        Real published Open/High/Low/Close/Volume for one symbol, and where they were read from.

        Returns ``(rows, state, window_record)``; ``state["source"]`` is one of
        :data:`SOURCE_NETWORK`, :data:`SOURCE_CACHE`, :data:`SOURCE_MIRROR` or
        :data:`SOURCE_MIRROR_NETWORK`, and the whole dict is published on
        ``df.attrs["bfinance_mirror"]``. ``window_record`` is
        ``{"truncated": bool, "detail": str}`` and is published as the two
        ``bfinance_window_truncated*`` keys.

        The whole-market range is fetched ONCE and sliced to ``clean_symbol`` here, because a
        single daily file already covers every NSE scrip: one request per symbol would
        multiply traffic for no extra data. A window older than the archive is clamped, with the
        clamp both logged and returned so the frame can say so; an archive that cannot answer at
        all raises rather than returning fabricated bars, since an empty frame would be
        indistinguishable from "this instrument has no data".

        THE MIRROR DECISION, which is the whole reason this method has a mirror argument
        ---------------------------------------------------------------------------
        :meth:`bfinance.mirror.Mirror.read` returns zero rows for three different situations and
        cannot tell them apart: the security did not list that day, the day is before the
        security existed, and the day has not been downloaded. Handing any of those back as an
        empty (or short) frame would relocate the silent-empty-frame defect from the network
        into the database and call it a cache. So ``read()`` is never the thing that decides
        whether the mirror may answer -- :meth:`~bfinance.mirror.Mirror.coverage` is, and it
        distinguishes four states rather than two:

            mirror not consulted (opt-out)            -> network, source "network"
            consulted, file absent                     -> network, source "network", reason logged
            consulted, holds EVERY requested day      -> mirror, source "mirror"
            consulted, missing only a short span       -> mirror for the held days, NSE for the
                                                        gaps, source "mirror+network"
            consulted, gaps span the whole window     -> network for the whole window, source
                                                        "network", gaps named in attrs
            consulted, NSE fails on the gaps          -> RAISES. Never the mirror's partial
                                                        window presented as a complete answer.

        Two of those rows are the load-bearing ones. The third is the only case where the mirror
        is trusted, and it is trusted precisely because the coverage watermark -- not the row
        count -- established it. The last is the refusal: a frame with a day silently missing
        is the exact artefact this package exists to not produce, and a caller cannot tell it
        from a complete one without reading attrs nobody reads.

        Why the "short span" test rather than "always top up the gaps"
        ----------------------------------------------------------------
        ``bhavcopy_range`` costs one HTTP request per DAY in the span it is given, so topping
        up the gaps of a 25-year request against a calendar that only covers 2026 would ask for
        roughly 6,000 files to fix 6,000 files. So the gap span is compared against the window
        span: topping up happens only when it is strictly cheaper, and otherwise the whole
        window is read from the network exactly as it would have been with no mirror at all.
        That bound is what keeps enabling this strictly non-regressive in traffic.
        """
        if bhavcopy_range is None:
            raise RealOHLCUnavailableError(
                f"{symbol}: the NSE bhavcopy source (bfinance.nse.bhavcopy) is not available in "
                f"this build, and ohlc='bhavcopy' will not substitute invented bars. Install that "
                f"module, or pass ohlc='synthetic' to opt in to the legacy close-only path "
                f"(whose Open/High/Low are derived from Close)."
            )

        start_ts = self._window_start(start, days)
        if end is not None:
            end_ts = pd.Timestamp(end)
            end_ts = end_ts.tz_localize(IST) if end_ts.tzinfo is None else end_ts.tz_convert(IST)
        else:
            end_ts = pd.Timestamp.now(tz=IST)
        floor = pd.Timestamp(BHAVCOPY_FIRST_DATE, tz=IST)
        window_record = _window_truncation_record(start_ts, floor)
        if window_record["truncated"]:
            # The SAME sentence the frame will carry, from the same function, so the log and
            # attrs cannot drift apart -- the rule _interval_mismatch_detail follows.
            logger.warning("%s: %s", symbol, window_record["detail"])
            start_ts = floor

        start_iso = start_ts.strftime("%Y-%m-%d")
        end_iso = end_ts.strftime("%Y-%m-%d")

        rows, state = await self._bhavcopy_bars_from(
            symbol, clean_symbol, start_iso, end_iso, mirror
        )
        if rows.empty:
            # Lenient by default, matching the package convention for a genuinely absent
            # instrument -- but empty, never filled with invented bars, and never short.
            if raise_errors:
                raise TickerNotFoundError(
                    f"{symbol}: not present in the NSE bhavcopy for "
                    f"{start_ts.date()}..{end_ts.date()}."
                )
            logger.warning(
                "%s: no bhavcopy rows in %s..%s. Returning empty DataFrame.",
                symbol, start_ts.date(), end_ts.date(),
            )
        return rows, state, window_record

    async def _fetch_lake_or_fallback_bars(
        self,
        symbol: str,
        clean_symbol: str,
        start: Union[str, datetime] | None,
        end: Union[str, datetime] | None,
        days: int,
        raise_errors: bool,
        mirror,
        *,
        requires: Sequence[str] | None,
        policy: str,
    ) -> tuple:
        """Primary v3 path: read raw bars from LakeClient (<5ms local / ~120ms remote), falling back only under lake_first."""
        from bfinance.config import get_config
        from bfinance.lake.client import default_lake

        start_ts = self._window_start(start, days)
        if end is not None:
            end_ts = pd.Timestamp(end)
            end_ts = end_ts.tz_localize(IST) if end_ts.tzinfo is None else end_ts.tz_convert(IST)
        else:
            end_ts = pd.Timestamp.now(tz=IST)
        start_iso, end_iso = start_ts.strftime("%Y-%m-%d"), end_ts.strftime("%Y-%m-%d")
        try:
            lake = default_lake()
            idx_alias = lake.resolve_index_alias(symbol)
            if idx_alias is not None:
                lake_df = await asyncio.to_thread(
                    lake.index_history, idx_alias, start=start_iso, end=end_iso
                )
                if lake_df is not None and not lake_df.empty:
                    if "Volume" not in lake_df.columns:
                        lake_df = lake_df.copy()
                        lake_df["Volume"] = 0
                    required = tuple(requires) if requires else ("Open", "High", "Low", "Close")
                    bars = self._tidy_bars(symbol, lake_df, dict(lake_df.attrs), label="lake_index", required=required)
                    bars.attrs["bfinance_is_index"] = True
                    state = _mirror_state(source="lake_local" if lake.has_local else "lake_remote")
                    rec = {
                        "source": "lake-primary",
                        "attempts": [{"source": "lake-primary", "outcome": "served", "called": True, "reason": "", "basis": "reported"}],
                        "degraded": False,
                        "detail": f"served index {idx_alias!r} from bfinance.lake (authoritative NSE index Parquet)",
                        "vendor_adjusted": True,
                        "is_index": True,
                    }
                    return bars, state, rec, {"truncated": False, "detail": ""}
            lake_df = await asyncio.to_thread(
                lake.history, symbol, start=start_iso, end=end_iso, mode="raw"
            )
            if lake_df is not None and not lake_df.empty:
                required = tuple(requires) if requires else ("Open", "High", "Low", "Close")
                bars = self._tidy_bars(symbol, lake_df, dict(lake_df.attrs), label="lake", required=required)
                state = _mirror_state(source="lake_local" if lake.has_local else "lake_remote")
                rec = {
                    "source": "lake-primary",
                    "attempts": [{"source": "lake-primary", "outcome": "served", "called": True, "reason": "", "basis": "as_traded"}],
                    "degraded": False,
                    "detail": "served from bfinance.lake (authoritative exchange Parquet/packfile)",
                    "vendor_adjusted": False,
                }
                return bars, state, rec, {"truncated": False, "detail": ""}
        except Exception as exc:
            if policy == "lake_only":
                raise RealOHLCUnavailableError(f"{symbol}: Lake read failed under policy='lake_only': {exc}") from exc
            logger.warning("%s: Lake read missed/failed (%s); falling back to live source.", symbol, exc)

        if policy == "lake_only":
            raise RealOHLCUnavailableError(f"{symbol}: no bars in Lake for {start_iso}..{end_iso} under policy='lake_only'.")
        if start is not None and end is not None and len(pd.bdate_range(start_iso, end_iso)) == 0:
            empty_bars = pd.DataFrame(
                columns=["Open", "High", "Low", "Close", "Volume"],
                index=pd.DatetimeIndex([], name="Date", tz=IST),
            )
            state = _mirror_state(source="lake_local" if getattr(default_lake(), "has_local", False) else "lake_remote")
            rec = {
                "source": "lake-primary",
                "attempts": [{"source": "lake-primary", "outcome": "served", "called": True, "reason": "weekend-only range has no trading sessions", "basis": "as_traded"}],
                "degraded": False,
                "detail": f"no trading sessions in weekend-only window {start_iso}..{end_iso}",
                "vendor_adjusted": False,
            }
            return empty_bars, state, rec, {"truncated": False, "detail": ""}
        cfg = get_config()
        if requires and set(requires).issubset({"Close", "Volume"}) and cfg.allow_unofficial:
            return await self._fetch_cascade_bars(symbol, clean_symbol, start, end, days, ("marketlens-close",), mirror, requires=requires)
        span_days = max(0, (end_ts - start_ts).days)
        if span_days > cfg.max_live_bhavcopy_days:
            fallback_sources = (
                ("upstox-ohlc", "trendlyne-ohlc") if cfg.allow_unofficial else ("upstox-ohlc",)
            )
            try:
                return await self._fetch_cascade_bars(
                    symbol, clean_symbol, start, end, days,
                    fallback_sources, mirror, requires=requires
                )
            except Exception as fb_exc:
                logger.warning(
                    "%s: fast live OHLC fallback failed for %d-day span (%s); clamping/falling back to bhavcopy.",
                    symbol, span_days, fb_exc,
                )
                clamped_start = end_ts - pd.Timedelta(days=cfg.max_live_bhavcopy_days)
                bars, state, win = await self._fetch_bhavcopy_bars(
                    symbol, clean_symbol, clamped_start, end, cfg.max_live_bhavcopy_days, raise_errors, mirror
                )
                win = {
                    "truncated": True,
                    "detail": (
                        f"live bhavcopy fallback clamped from {start_ts.date()} to {clamped_start.date()} "
                        f"(max_live_bhavcopy_days={cfg.max_live_bhavcopy_days}) after fast sources failed."
                    ),
                }
                return bars, state, self._direct_price_source_record("bhavcopy", router_present=False), win
        bars, state, win = await self._fetch_bhavcopy_bars(symbol, clean_symbol, start, end, days, raise_errors, mirror)
        return bars, state, self._direct_price_source_record("bhavcopy", router_present=False), win

    # ------------------------------------------------------------------ the mirror decision
    @staticmethod
    def _mirror_spec(mirror):
        """
        Resolve the opt-in into what to open, or ``None`` for OFF.

        The very first question, and the one that keeps the default path byte-identical: with
        this ``None`` nothing below constructs a ``Mirror``, opens a file, or runs a query. The
        return is the spec itself rather than a boolean because the two doors answer with
        different things -- a caller-supplied path or ``Mirror`` versus the environment's
        string -- and resolving the string here is what stops the env var from being honoured
        with the DEFAULT path when the caller set neither.
        """
        if mirror is not None:
            return True if mirror is True else mirror
        raw = os.environ.get(MIRROR_ENV_VAR)
        if not raw or not str(raw).strip():
            return None
        value = str(raw).strip()
        return True if value.lower() in _TRUTHY_ENV else value

    def _open_mirror(self, mirror) -> tuple:
        state = _mirror_state(
            enabled=False,
            reason="bfinance.mirror was removed in v3; use bfinance.configure(lake_dir=...) instead.",
        )
        logger.warning("%s", state["reason"])
        return None, state

    @staticmethod
    def _mirror_plan(store, start_iso: str, end_iso: str) -> dict:
        """
        Ask the coverage watermark what the mirror actually holds for the window.

        This is the only thing allowed to decide that the mirror may answer. ``read()`` is not,
        because ``read()`` cannot tell an un-downloaded day from a day this security did not
        trade -- it returns zero rows for both, and for a day before the listing as well.

        ``missing_trading_days`` deliberately includes weekdays the calendar cannot classify
        (``is_trading_day is None``, e.g. a year the seeded holiday payload does not cover).
        That is the safe direction: an unclassifiable day is fetched rather than assumed
        absent, so a mirror with no calendar at all simply never serves anything rather than
        serving a hole. Weekends and seeded holidays come back as holidays instead, which is
        what makes test "a holiday is not a gap" pass without any special-casing here.
        """
        coverage = store.coverage(start_iso, end_iso)
        return {
            "days_considered": len(coverage),
            "days_missing": list(coverage.missing_trading_days),
            "non_trading_days": list(coverage.holidays),
            "calendar_seeded": store.get_holidays() is not None,
        }

    async def _bhavcopy_bars_from(
        self, symbol: str, clean_symbol: str, start_iso: str, end_iso: str, mirror,
    ) -> tuple:
        """The mirror-first reader, with the network as the fallback in every direction.

        With no mirror in play the whole-window read goes through :meth:`_cached_network_rows`, so
        an identical second call is answered from the frame cache. WITH a mirror in play it does
        not: every field of the mirror record (``used``, ``network_days``, ``source``) is computed
        from this call's own fetches or from a live coverage query, and replaying a stored frame
        under that record would restate as observed what this call never observed.
        """
        state = _mirror_state()
        store = None
        spec = self._mirror_spec(mirror)
        if spec is not None:
            store, state = self._open_mirror(spec)
        if store is not None:
            try:
                state.update(
                    await asyncio.to_thread(self._mirror_plan, store, start_iso, end_iso)
                )
            except Exception as e:  # noqa: BLE001 - a broken store must not break a price read
                state.update(
                    enabled=False,
                    reason=f"mirror coverage query failed ({e}); read the network instead",
                )
                logger.warning("%s: %s: %s", symbol, MIRROR_ENV_VAR, state["reason"])
                store = None

        try:
            if store is None:
                rows, source = await self._cached_network_rows(
                    symbol, clean_symbol, start_iso, end_iso
                )
                return rows, dict(state, used=False, source=source)

            gaps = list(state["days_missing"])

            if gaps and not self._gap_top_up_pays(gaps, start_iso, end_iso):
                # The mirror is missing as much as the window is wide -- a stale or empty store
                # on a long request. One whole-window fetch is the same single call the
                # un-mirrored path makes, so this cannot be worse than having no mirror, and the
                # frame is complete. The gaps are still named, so a user can see their mirror
                # is not keeping up instead of wondering why it was ignored.
                logger.warning(
                    "%s: the local mirror is missing %d trading day(s) spanning %s..%s, which is "
                    "no better than the requested window itself; reading the whole window from "
                    "NSE. attrs['bfinance_mirror']['days_missing'] lists them.",
                    symbol, len(gaps), gaps[0], gaps[-1],
                )
                rows = await self._bhavcopy_network_rows(
                    symbol, clean_symbol, start_iso, end_iso
                )
                # used=False and deliberately not "not held.empty": NOTHING from the store
                # reached this frame, so a truthy `used` here would be the provenance key lying
                # about the frame's own source.
                return rows, dict(
                    state, used=False, source=SOURCE_NETWORK,
                    network_days=[start_iso, end_iso],
                )

            held = await asyncio.to_thread(store.read, clean_symbol, start_iso, end_iso)
            held = self._tidy_bars(symbol, held, {
                "bfinance_provenance": f"bfinance mirror (SQLite) {state['path']}",
            })

            if not gaps:
                # Full coverage. The mirror is authoritative, so this is the one case where
                # "no rows for this symbol" is a real answer rather than a missing day: the
                # watermark says the file was downloaded, so the security genuinely had no bar.
                return held, dict(
                    state, used=True, source=SOURCE_MIRROR, network_days=[],
                )

            logger.warning(
                "%s: the local mirror is missing %d trading day(s) (%s..%s) of the requested "
                "window; fetching exactly those from NSE so the frame is not short. "
                "attrs['bfinance_source'] is %r and attrs['bfinance_mirror']['days_missing'] "
                "lists them.",
                symbol, len(gaps), gaps[0], gaps[-1], SOURCE_MIRROR_NETWORK,
            )
            try:
                fetched = await self._bhavcopy_network_rows(
                    symbol, clean_symbol, gaps[0], gaps[-1]
                )
            except RealOHLCUnavailableError as e:
                # THE refusal. Returning `held` here would be a frame missing real trading
                # days, wearing the same schema and the same attrs as a complete one, and the
                # caller would have no way to tell. An empty frame is no better -- it is the
                # defect in its purest form. So the call fails loudly, exactly as it does when
                # the network is the only source.
                raise RealOHLCUnavailableError(
                    f"{symbol}: the local mirror is missing {len(gaps)} trading day(s) of the "
                    f"requested window ({start_iso}..{end_iso}) and NSE could not supply them "
                    f"({e}). The mirror's partial window is deliberately NOT returned: a frame "
                    f"with real days missing is indistinguishable from a complete one. Fill the "
                    f"gap with Mirror(...).sync({gaps[0]!r}, {gaps[-1]!r}) and retry."
                ) from e

            rows = self._merge_mirror_and_network(symbol, held, fetched)
            return rows, dict(
                # used tracks whether a single stored row reached the frame, not whether the
                # store was opened. A window the mirror shares in name but not in days has
                # `enabled=True` and `used=False`, and that pair is the whole negative control.
                state, used=not held.empty,
                source=SOURCE_MIRROR_NETWORK if not held.empty else SOURCE_NETWORK,
                network_days=list(gaps),
            )
        finally:
            # One short-lived connection per call. download() fans out across symbols, and a
            # leaked handle per fan-out member is a real fd leak on a 5,000-symbol request.
            if store is not None:
                store.close()

    @staticmethod
    def _gap_top_up_pays(gaps: list, start_iso: str, end_iso: str) -> bool:
        """
        Is closing the gaps cheaper than ignoring the mirror?

        ``bhavcopy_range`` spends one HTTP request per day of the SPAN it is handed, not per
        missing day, so topping up a sparse set of gaps in a long window can cost exactly as
        much as the window itself. Comparing the two spans keeps the decision honest instead of
        assuming the mirror is always worth it, and makes the answer False whenever topping up
        would fetch the whole window anyway.
        """
        gap_span = (pd.Timestamp(gaps[-1]) - pd.Timestamp(gaps[0])).days + 1
        window_span = (pd.Timestamp(end_iso) - pd.Timestamp(start_iso)).days + 1
        return gap_span < window_span

    async def _bhavcopy_network_rows(
        self, symbol: str, clean_symbol: str, start_iso: str, end_iso: str,
    ) -> pd.DataFrame:
        """
        One whole-market range fetch, sliced to one symbol and tidied. Raises if it cannot.

        Split out of the caller so the gap-closing path can ask NSE for a sub-range through the
        identical contract -- same errors, same messages -- instead of growing a second, laxer
        copy of the fetch.

        The fetch itself is the blocking twin below, for the same reason it is a plain function:
        the frame cache is synchronous, and the function it wraps has to be callable off the event
        loop as one. ``asyncio.to_thread`` here is what keeps concurrent fetches concurrent.
        """
        return await asyncio.to_thread(
            self._bhavcopy_network_rows_blocking, symbol, clean_symbol, start_iso, end_iso
        )

    def _bhavcopy_network_rows_blocking(
        self, symbol: str, clean_symbol: str, start_iso: str, end_iso: str,
        *, allow_empty: bool = False,
    ) -> pd.DataFrame:
        """
        The blocking body of :meth:`_bhavcopy_network_rows`, and the frame cache's fetcher.

        ``allow_empty`` is for the one caller that reads a span which is *expected* to have no file
        yet: the tail of a split window. "No candidate day in the span had a file" is the archive's
        ordinary answer there -- a weekend, a holiday, the hours before the close -- and raising for
        it would turn every pre-publication call into an outage. The whole-window read keeps the
        strict behaviour, because for it "nothing at all came back for the window" IS the outage
        signal, and an empty answer there would read exactly like a symbol that does not trade.

        ``bhavcopy_range`` is read from the **module global right here, at call time**, and never
        captured as a reference at construction: ``tests/`` replaces it with
        ``monkeypatch.setattr(ohlcv_mod, "bhavcopy_range", ...)`` at roughly fifteen sites, and a
        bound reference would stop being the thing that answers -- every one of those stubs would
        quietly reach the live archive instead. The same rule as ``ohlcv.py:11`` and the same
        reason the cascade is not allowed on this path by default.
        """
        try:
            market = bhavcopy_range(start_iso, end_iso)
        except BFinanceError:
            # Already a typed, specific answer (NotAnNseSymbolError for a BSE scrip code,
            # ParsingError for a schema change, ...). Do not blur it into a generic one.
            raise
        except Exception as e:
            raise RealOHLCUnavailableError(
                f"{symbol}: NSE bhavcopy unavailable for {start_iso}..{end_iso} ({e}). "
                f"No bars returned; bfinance does not invent them."
            ) from e

        if market is None or getattr(market, "empty", True):
            if allow_empty:
                return _empty_symbol_rows(market)
            if start_iso < BHAVCOPY_FIRST_DATE:
                raise RealOHLCUnavailableError(
                    f"{symbol}: NSE bhavcopy returned no data for {start_iso}..{end_iso}. "
                    f"The archive covers {BHAVCOPY_FIRST_DATE} onward; an earlier window cannot be "
                    f"served with real OHLC. No bars returned."
                )
            raise RealOHLCUnavailableError(
                f"{symbol}: NSE bhavcopy returned no data for {start_iso}..{end_iso} "
                f"(no trading sessions or published bhavcopy files in this window, e.g. weekend "
                f"or exchange holiday). No bars returned."
            )

        missing = [c for c in ("Open", "High", "Low", "Close", "Volume") if c not in market.columns]
        if missing:
            raise RealOHLCUnavailableError(
                f"{symbol}: NSE bhavcopy frame is missing {missing}; expected real OHLCV columns. "
                f"Refusing to synthesize them."
            )

        return self._tidy_bars(
            symbol, _select_symbol_rows(market, clean_symbol), dict(market.attrs)
        )

    async def _cached_network_rows(
        self, symbol: str, clean_symbol: str, start_iso: str, end_iso: str,
    ) -> tuple:
        """
        The whole-window network read, answered from the frame cache when the cache holds it.

        Returns ``(rows, source)``: :data:`SOURCE_NETWORK` when the bars came over the wire on this
        call, :data:`SOURCE_CACHE` when a stored row answered it instead. Everything else a replay
        must disclose -- that it is a replay, when the row was fetched, how far its data reaches and
        which candidate days of the requested window it does not contain -- is published on the
        frame's attrs by :class:`~bfinance.market.price_cache.PriceCache`, which is the layer that
        knows it served a row rather than fetched one.

        Three boundaries, all of them deliberate:

        * **Only the network read is wrapped.** The mirror consult, the window truncation record and
          the gap bookkeeping stay live on every call, because they are statements about what *this*
          call observed. A stored row restating them would be provenance with nothing behind it.
        * **The cache is consulted only with no mirror in play** (see :meth:`_bhavcopy_bars_from`),
          where the record it would be restating is the fetch layer's own and not a live coverage
          query's.
        * **A failed or empty read is never cached.** That is not enforced here: the fetcher raises
          rather than answering an empty frame for a failure, and the store refuses a frameless
          answer, so "NSE is down" and "the CDN 404'd" cannot become rows that read, for the life of
          the row, exactly like a holiday. The split window below does not bend that: its tail is the
          one read allowed to answer empty (see :meth:`_rows_around_the_immutable_boundary`), the
          window it belongs to reaches today, and the store refuses that row by its own rule -- so
          the next call asks again, as it should.
        * **A window the store cannot hold is not the same as an uncacheable window.** That is what
          :meth:`_rows_around_the_immutable_boundary` is for, and it is where the primary
          ``period="1y"`` call -- the one every caller of this package actually makes -- stops
          spending a whole archive walk on every single call.

        The key is the **resolved window** and the venue the symbol resolves to -- not ``"NSE"`` as
        a literal, so a ``.BO``-spelled request can never be served an NSE frame. ``requires``,
        ``auto_adjust`` and ``adjust_corporate_actions`` are deliberately absent from it: they shape
        the frame *after* this read, so all of them consume the same bars. The series is left
        ``None`` because a ``history()`` call names no series -- the archive's own filter is the
        only thing that decided it, and ``"ALL"`` is how the store spells that.
        """
        cache = self.price_cache
        if cache is None or not clean_symbol:
            # No cache at all, or a symbol with no key to build. ``frame_key`` refuses an empty
            # symbol component, and the read below already answers that request the way it always
            # has -- an empty frame, or TickerNotFoundError -- so it is not turned into a key error.
            rows = await self._bhavcopy_network_rows(symbol, clean_symbol, start_iso, end_iso)
            return rows, SOURCE_NETWORK

        exchange, _ = resolve_exchange_and_symbol(symbol)
        if bool(getattr(cache, "enabled", False)):
            # A wrapper that is switched off has no store to split a window around, and one that
            # does not publish ``enabled`` at all is not a cache this knows how to treat as one --
            # both take the whole-window read, which is exactly what they did before this existed.
            split = await self._rows_around_the_immutable_boundary(
                cache, symbol, clean_symbol, start_iso, end_iso, exchange
            )
            if split is not None:
                return split, SOURCE_NETWORK
        rows = await asyncio.to_thread(
            cache.get_or_fetch,
            lambda: self._bhavcopy_network_rows_blocking(
                symbol, clean_symbol, start_iso, end_iso
            ),
            symbol=clean_symbol,
            exchange=exchange,
            series=None,
            start=start_iso,
            end=end_iso,
        )
        # Read off the frame, where the wrapper published it for this call -- "hit" is the store's
        # own word for a row, and every other status means these bars came over the wire just now.
        return rows, SOURCE_CACHE if rows.attrs.get(CACHE_STATUS_ATTR) == "hit" else SOURCE_NETWORK

    async def _rows_around_the_immutable_boundary(
        self, cache, symbol: str, clean_symbol: str, start_iso: str, end_iso: str, exchange: str,
    ) -> pd.DataFrame | None:
        """
        The window read the store can never hold: keep the immutable prefix, fetch the tail.

        Why this exists -- the measured defect
        -------------------------------------
        :class:`~bfinance.cache.frame_store.FrameStore` refuses a window whose end is today or later,
        and it is right to: today's archive does not exist until NSE publishes it, so no row may claim
        it. The consequence was that the *primary* call -- ``Ticker.history(period="1y")``, whose
        resolved end IS today -- could never be cached at all: two identical calls spent the whole
        walk twice, 261 archive requests and 233.81 s then 232.89 s, measured. A request whose end was
        already in the past was cached and answered from disk on the second call; the one path every
        caller of this package is actually on was not.

        So the window is split where the store's rule draws its line. Everything strictly before
        today is a day whose file, once published, never changes -- the *immutable prefix* -- and may
        be kept. The tail is read live on every call, and never stored, because no day in it is final
        yet: today's file may not exist, and a day the walk could not fetch is a hole that must not
        be written down as an answer.

        Why the cold prefix fetch is a whole-window read
        ----------------------------------------------
        A cold prefix has to answer with a fetch whatever this does, and reading ``start..boundary``
        and then the tail as a second fetch would spend two requests where one was spent before. So
        the fetcher reads the **whole window once** -- byte for byte the read this method would have
        made with no cache at all -- offers the store only the part it may keep, and keeps the frame
        for the return value. One request, the one that was always spent, and the row the next call
        hits is written by it. The alternative shape, a fetch per half, was rejected on exactly that
        count: ``tests/test_nse_bhavcopy_wiring.py`` pins one range fetch for one request, and it is
        right to.

        Clamped windows are split too, and their key is the resolved one
        ----------------------------------------------------------------
        ``period="max"``, ``"5y"`` and the default 1825-day lookback all resolve to
        :data:`BHAVCOPY_FIRST_DATE`, and they used to be excluded here on the argument that they
        would share a key and therefore a frame. They do share a key -- ``start_iso`` is the
        **resolved** start, and the clamp happens in :meth:`_fetch_bhavcopy_bars` before this method
        is reached -- and sharing it is correct rather than a compromise: after the clamp, two such
        requests are the same window and ask for the same bars. The only thing that differs between
        them is the truncation sentence, and that is not read off the row: :meth:`fetch_history`
        republishes ``bfinance_window_truncated*`` from the current call's own request
        (:meth:`_publish_window_truncation`), which is also what makes a ``"5y"`` caller reading a
        row written by a ``"max"`` caller get its own sentence. The alternative -- keying on the
        *requested* start -- would file the same floor-to-boundary data once per spelling of the
        request and never answer one from another's row, which is a second defect rather than a fix
        for this one. Excluding the clamped window leaves three of the most common calls in the
        library paying a full archive walk on every call.

        What the return value means
        --------------------------
        ``None`` means "not this path", and the caller falls through to the unwrapped read above: a
        window the store can already hold (its end is in the past -- the plain read is exactly what
        that is for), a window with no immutable day in it (it starts today), or a boundary the
        calendar cannot draw. A frame always means the whole requested window, and its source is
        :data:`SOURCE_NETWORK` in both branches, because a live read did happen on this call
        whichever branch answered.
        """
        today = _ist_today()
        boundary = _immutable_boundary(today)
        if boundary is None:
            return None
        today_iso = today.date().isoformat()
        boundary_iso = boundary.date().isoformat()
        if end_iso < today_iso or start_iso > boundary_iso:
            # A closed window, or one with nothing immutable in it. Either way the store can hold the
            # window as it stands, and the plain read below is what answers it.
            return None
        captured: dict[str, pd.DataFrame] = {}

        def _whole_window_for_the_prefix() -> pd.DataFrame:
            """One read of the whole window; the store is offered only its immutable part."""
            frame = self._bhavcopy_network_rows_blocking(symbol, clean_symbol, start_iso, end_iso)
            captured["window"] = frame
            return frame.loc[frame.index <= boundary]

        prefix = await asyncio.to_thread(
            cache.get_or_fetch,
            _whole_window_for_the_prefix,
            symbol=clean_symbol,
            exchange=exchange,
            series=None,
            start=start_iso,
            end=boundary_iso,
        )

        if prefix.attrs.get(CACHE_STATUS_ATTR) == "hit":
            # A row whose bars do not answer its own key never reaches here: ``FrameStore.read``
            # refuses one outright and answers "corrupt", which the wrapper turns into the live fetch
            # for the window -- so a copied, hand-edited or future-rule row is read live rather than
            # merged, and what this call returns is the walk's own frame. There is nothing to
            # re-check on this side, and a second copy of the store's rule would be a second thing to
            # keep in step; the test for it lives on the outcome instead (see
            # ``test_a_stored_row_cannot_supply_a_day_that_is_not_final``).

            def _tail() -> pd.DataFrame:
                """The part no store may keep. An empty answer here is a real one, not a failure."""
                return self._bhavcopy_network_rows_blocking(
                    symbol, clean_symbol,
                    (boundary + pd.Timedelta(days=1)).date().isoformat(), end_iso,
                    allow_empty=True,
                )

            tail = await asyncio.to_thread(_tail)
            rows = _prefix_and_tail(
                prefix, tail, boundary_iso=boundary_iso, start_iso=start_iso, end_iso=end_iso
            )
        else:
            # The prefix lookup read the whole window itself, so both halves are already in hand --
            # including the tail, which no store would have kept.
            rows = captured.get("window")
            if rows is None:  # pragma: no cover - get_or_fetch calls its fetcher before answering
                return None

        # Published here, from the frame the first pass already read -- not by handing the merged
        # frame back to the wrapper. That second call spent a store read and a store write asking
        # "may this window be kept?", and both answers were already known: its end reaches today, so
        # ``_may_serve`` refuses it in both directions and there is no row behind it. Its only
        # product was these five keys, and the wrapper's own publish step is still what writes them
        # (imported below), so the vocabulary, the formats and the uncovered-day calendar stay in
        # the one module that owns them rather than being restated here.
        #
        # On the warm-prefix branch this makes the claim a composite. ``rows`` is the stored prefix
        # (a replay, fetched on an earlier call) plus the live tail (fetched seconds ago), so
        # ``miss`` and ``fetched_at`` describe the LIVE TAIL only: a live read did happen on this
        # call, but it covered ``boundary+1..end``, not the window the key names. The prefix's own
        # dating is not lost, and is deliberately not restated here -- read the store under the
        # prefix key (``start..boundary``) and its row carries the ``fetched_at`` of the walk that
        # wrote it. The vocabulary has no word for "one live tail plus one replay"
        # (``hit``/``null``/``miss``/``expired``/``corrupt`` plus ``disabled``), and inventing one
        # would be a second vocabulary for the five keys ``PriceCache`` owns.
        #
        # What is NOT composite is the liveness triad. ``coverage_end``, ``requested_end`` and
        # ``uncovered_days`` are computed for the full requested window from the merged frame's own
        # index, so "the data ends here" and "these candidate days are absent" describe the frame
        # the caller holds, prefix and tail together. Only the provenance/age pair is the tail's.
        #
        # The status is the one the second pass would have computed: ``miss``, because this path is
        # only reached for a window that reaches today and the store refuses those by its own rule
        # -- unless the store itself is switched off, which the prefix's own label already recorded
        # and which must stay ``disabled`` rather than be relabelled a miss.
        # v3 removed price_cache (LakeClient replaces it); the old _live_frame provenance
        # publisher no longer exists and this split-window path is unreachable by default.
        return rows

    @staticmethod
    def _tidy_bars(
        symbol: str, rows: pd.DataFrame, attrs: dict | None = None, label: str = "bhavcopy",
        required: Sequence[str] = ("Open", "High", "Low", "Close"),
    ) -> pd.DataFrame:
        """
        Localise, coerce and provenance-stamp a per-symbol slice, from either source.

        Shared by the network, mirror and source-cascade paths on purpose: the three must be
        indistinguishable once they are in, or "the mirror serves the same bars" -- and "the
        second vendor's bars drop into the same consumers" -- would be a claim about values and a
        difference in dtypes. ``label`` only names the feed in the one log line that can fire, so
        a drop is attributable to the source that lost the rows rather than to "bhavcopy" whatever
        actually answered.

        ``required`` is the caller's declared column requirement, and it **defaults to exactly the
        four columns an OHLCV frame is made of** so every existing path is unchanged. It is a
        parameter rather than a hard-coded loop because a column-narrow request is a real frame --
        MarketLens publishes Close and Volume and nothing else -- and coercing four columns that are
        not there would raise on the way to a perfectly good answer.
        """
        rows = _localize_ist(rows)
        # Carry the source's own provenance record (provenance string, schema, dates the NSE
        # published no archive for) onto the per-symbol frame, so a gap in the returned bars
        # is explainable rather than mysterious.
        rows.attrs = {k: v for k, v in (attrs or {}).items() if k != "bfinance_synthetic_ohlc"}
        for col in required:
            rows[col] = pd.to_numeric(rows[col], errors="coerce")
        if VOLUME_COLUMN in rows.columns:
            rows[VOLUME_COLUMN] = pd.to_numeric(
                rows[VOLUME_COLUMN], errors="coerce"
            ).fillna(0).astype(np.int64)
        if "Close" not in required:
            # There is no close to check, so there is no unusable bar to drop. A frame asked for on
            # some other column has no notion of one, and removing rows for a reason the caller
            # never asked about would be a silent edit to their series.
            return rows
        unpriced = int(rows["Close"].isna().sum())
        if unpriced:
            logger.warning("%s: dropped %d %s row(s) with no usable close.", symbol, unpriced, label)
            rows = rows[rows["Close"].notna()]
        return rows

    @staticmethod
    def _merge_mirror_and_network(
        symbol: str, held: pd.DataFrame, fetched: pd.DataFrame,
    ) -> pd.DataFrame:
        """
        Union the mirror's held days with the days NSE just supplied.

        The mirror wins on any day it holds, deliberately: it is the authority for a day whose
        file is already in the store, and the network rows for those days were transferred only
        because a range fetch cannot be sparse. The drop is therefore a no-op on the values and
        the point is that the PROVENANCE is exact -- ``bfinance_source`` says which days came
        from where, and a day cannot be both.
        """
        if fetched.empty:
            # The archive had no rows for this symbol on the gap days. That is a real answer
            # (no listing, no trade), not a failure, so the mirror's days stand on their own.
            return held
        fetched = fetched[~fetched.index.isin(held.index)]
        if fetched.empty:
            return held
        merged = pd.concat([held, fetched]).sort_index()
        merged.index.name = "Date"
        # pd.concat drops attrs, so the source's own provenance record is reattached here.
        merged.attrs = {**held.attrs, **{k: v for k, v in fetched.attrs.items()
                                         if k not in held.attrs}}
        return merged

    @staticmethod
    def _window_start(start: Union[str, datetime] | None, days: int) -> pd.Timestamp:
        """Inclusive window start, tz-aware IST, derived from ``start`` or the period length."""
        if start is not None:
            start_ts = pd.to_datetime(start)
        else:
            start_ts = pd.Timestamp.now(tz=IST) - pd.Timedelta(days=days)
        if start_ts.tzinfo is None:
            start_ts = start_ts.tz_localize(IST)
        else:
            start_ts = start_ts.tz_convert(IST)
        return start_ts
