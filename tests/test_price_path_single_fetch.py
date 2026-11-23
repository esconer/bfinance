"""
P2 (v3) -- one cold ``Ticker.info`` pays exactly one store read and one store write.

**What changed in v3.** ``bfinance.cache.frame_store``, ``bfinance.market.price_cache`` and
``bfinance.mirror`` were removed; LakeClient replaces them. ``OHLCVEngine`` no longer builds a
default frame cache, but it still honours a cache a caller injects explicitly through
``price_cache=``. That seam is the one this file measures.

**The protective intent that survives.** The old headline test counted the doors of the frame
store on a cold ``Ticker.info`` and required ``(read, write) == (1, 1)``: the second pair, which the
removed re-wrap step added, was pure cost. The same fact is pinned here with a counting cache
stand-in injected through the surviving seam -- one cold info must open its read door once and its
write door once, and the frame it builds must still carry the five observation keys. Dropping the
assertion, or letting a second pass creep back in, turns this test red.

Offline by construction: the archive is a range-aware stub, the corporate-actions client is the
shared stub, and the policy is pinned to ``live_only`` so the v3 lake-first default never reaches
the network.
"""

from __future__ import annotations

from datetime import date
from typing import List, Optional, Tuple

import pandas as pd
import pytest

import bfinance
import bfinance.market.ohlcv as ohlcv_mod
from bfinance.market.ohlcv import OHLCVEngine
from bfinance.nse.bhavcopy import MISSING_DATES_ATTR, iter_trading_days
from bfinance.ticker import Ticker

from conftest import StubCorporateActionsClient

#: The five observation keys the cache layer owns, spelled literally now that its module is gone.
CACHE_STATUS_ATTR = "bfinance_cache_status"
CACHE_FETCHED_ATTR = "bfinance_cache_fetched_at"
CACHE_COVERAGE_END_ATTR = "bfinance_cache_coverage_end"
CACHE_REQUESTED_END_ATTR = "bfinance_cache_requested_end"
CACHE_UNCOVERED_DAYS_ATTR = "bfinance_cache_uncovered_days"
_CACHE_ATTRS = (
    CACHE_STATUS_ATTR,
    CACHE_FETCHED_ATTR,
    CACHE_COVERAGE_END_ATTR,
    CACHE_REQUESTED_END_ATTR,
    CACHE_UNCOVERED_DAYS_ATTR,
)


@pytest.fixture(autouse=True)
def live_only_policy():
    """Keep this legacy live-path test on the bhavcopy path, never the v3 lake default."""
    bfinance.configure(policy="live_only")
    yield
    bfinance.reset_config()


def _today() -> pd.Timestamp:
    return pd.Timestamp.now(tz="Asia/Kolkata").normalize()


class _Archive:
    """Range-aware stand-in for ``bfinance.nse.bhavcopy.bhavcopy_range``."""

    def __init__(self, *, symbol: str = "TCS") -> None:
        self.symbol = symbol
        self.published_through = (_today() - pd.Timedelta(days=1)).date().isoformat()
        self.spans: List[Tuple[str, str]] = []

    def __call__(self, start, end) -> pd.DataFrame:
        start, end = str(start)[:10], str(end)[:10]
        self.spans.append((start, end))
        days = list(iter_trading_days(start, end))
        served = [
            day for day in days
            if day.isoformat() <= self.published_through and day >= date(2024, 1, 1)
        ]
        missing = [day.isoformat() for day in days if day not in served]
        rows, dates, symbols = [], [], []
        for day in served:
            close = 100.0 + (day - date(2024, 1, 1)).days
            rows.append((close - 1.0, close + 2.0, close - 2.0, close, 1000 + day.day))
            dates.append(pd.Timestamp(day))
            symbols.append(self.symbol)
        index = pd.MultiIndex.from_arrays(
            [pd.DatetimeIndex(dates), pd.Index(symbols, dtype=object, name="Symbol")],
            names=["Date", "Symbol"],
        )
        frame = pd.DataFrame(
            rows, columns=["Open", "High", "Low", "Close", "Volume"], index=index
        )
        frame["Volume"] = frame["Volume"].astype("int64")
        frame = frame.sort_index()
        frame.attrs.update(
            {
                "bfinance_provenance": "NSE CM bhavcopy (range-aware test stub)",
                "bfinance_requested_start": start,
                "bfinance_requested_end": end,
                "bfinance_candidate_trading_days": len(days),
                MISSING_DATES_ATTR: missing,
                "bfinance_synthetic_ohlc": False,
            }
        )
        return frame


class _Screener:
    """The bhavcopy path must never fall back to the close-only feed."""

    async def get_chart_timeseries(self, *args, **kwargs):
        raise AssertionError("the bhavcopy path must not reach the Screener chart route")

    async def get_company_profile(self, *args, **kwargs):
        raise AssertionError("the bhavcopy path must not reach the Screener profile route")


class _ProfileUnavailable:
    """A typed profile miss degrades cleanly; the profile route is out of scope here."""

    async def get_company_profile(self, symbol, **kwargs):
        from bfinance.utils.exceptions import TickerNotFoundError

        raise TickerNotFoundError(f"{symbol}: the profile route is out of scope for this file")


class _CountingCache:
    """A caller-injected cache stand-in that counts the two doors and publishes the five keys.

    ``enabled=False`` is deliberate: with the frame store gone, the split-window path that needed
    an enabled store (and its ``price_cache._live_frame`` helper) is gone too. A wrapper that is
    switched off is a pass-through that still goes through ``get_or_fetch`` exactly once, which is
    the shape the old second-pass bug regressed.
    """

    enabled = False

    def __init__(self) -> None:
        self.calls = {"read": 0, "write": 0}

    def get_or_fetch(self, fetch, *, symbol, exchange, series=None, start, end, **kwargs):
        self.calls["read"] += 1
        frame = fetch()
        self.calls["write"] += 1
        coverage_end = str(frame.index.max())[:10] if len(frame) else None
        uncovered = [
            day.isoformat()
            for day in iter_trading_days(
                pd.Timestamp(coverage_end) + pd.Timedelta(days=1) if coverage_end else start,
                end,
            )
            if day.isoformat() > str(coverage_end or "")
        ]
        frame.attrs[CACHE_STATUS_ATTR] = "miss"
        frame.attrs[CACHE_FETCHED_ATTR] = _today().isoformat()
        frame.attrs[CACHE_COVERAGE_END_ATTR] = coverage_end
        frame.attrs[CACHE_REQUESTED_END_ATTR] = str(pd.Timestamp(end).date())
        frame.attrs[CACHE_UNCOVERED_DAYS_ATTR] = uncovered
        return frame


@pytest.fixture
def archive(monkeypatch) -> _Archive:
    stub = _Archive()
    monkeypatch.setattr(ohlcv_mod, "bhavcopy_range", stub)
    monkeypatch.delenv(ohlcv_mod.MIRROR_ENV_VAR, raising=False)
    return stub


@pytest.fixture
def engine() -> OHLCVEngine:
    cache = _CountingCache()
    eng = OHLCVEngine(
        _Screener(),
        corporate_actions_client=StubCorporateActionsClient(),
        price_cache=cache,
    )
    eng._test_cache = cache
    return eng


def test_a_cold_info_pays_one_store_read_and_one_store_write(archive, engine):
    """The headline, unchanged: one cold ``Ticker.info`` pays one read and one write, not two.

    Mutation this is red on: adding a second ``get_or_fetch`` pass over the same window. The read
    and write doors both move to two, which is the cost the v3 removal keeps removed.
    """
    ticker = Ticker("TCS", cache_ttl_hours=0, screener_client=_ProfileUnavailable())
    ticker.ohlcv_engine = engine

    assert ticker.info, "info returned no dictionary"
    assert (engine._test_cache.calls["read"], engine._test_cache.calls["write"]) == (1, 1), (
        "one cold info must open the injected cache's read door once and its write door once; "
        f"measured {engine._test_cache.calls}"
    )

    frame = ticker._history_for_metadata
    assert frame is not None and not frame.empty, "the price frame info was built from is missing"
    for key in _CACHE_ATTRS:
        assert key in frame.attrs, f"the single pass dropped {key} from info's narrowed frame"


def test_the_single_pass_publishes_truthful_cache_attrs(archive, engine):
    """The five keys describe this call's live read, not a stored row or the caller's whole window."""
    ticker = Ticker("TCS", cache_ttl_hours=0, screener_client=_ProfileUnavailable())
    ticker.ohlcv_engine = engine
    ticker.info

    frame = ticker._history_for_metadata
    assert frame.attrs[CACHE_STATUS_ATTR] == "miss", "the bars were fetched live on this call"
    assert frame.attrs[CACHE_FETCHED_ATTR], "the live read must be dated"
    assert frame.attrs[CACHE_COVERAGE_END_ATTR] == str(frame.index.max())[:10]
    assert frame.attrs[CACHE_REQUESTED_END_ATTR] == _today().date().isoformat()
    assert isinstance(frame.attrs[CACHE_UNCOVERED_DAYS_ATTR], list)
