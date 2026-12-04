"""Focused unit tests for Pass 2C SDK hardening fixes."""

from __future__ import annotations

import asyncio
import contextvars
import datetime
import json
import math
import sqlite3
import time
from types import SimpleNamespace

import numpy as np
import pandas as pd
import pytest

from bfinance import config as bf_config
import importlib

bf_download = importlib.import_module("bfinance.download")
from bfinance.ai.context import AIContextBuilder
from bfinance.ai.tools import _sanitize_non_finite
from bfinance.analytics.microstructure import (
    _clean_json,
    build_ai_context_india,
    compute_amihud_illiquidity,
    compute_days_to_liquidate,
    compute_portfolio_liquidity_limits,
)
from bfinance.cache.sqlite_cache import SQLiteCache
from bfinance.market.quotes import _close_list, average_volume
from bfinance.models.company import CompanyProfile, Concall, PeerStock, TopRatios
from bfinance.tickers import Tickers
from bfinance.utils import async_bridge


# ---------------------------------------------------------------------------
# 1. download(): mixed tz concat, None tickers, invalid group_by
# ---------------------------------------------------------------------------


def test_download_mixed_tz_aware_and_naive_concat(monkeypatch):
    idx_aware = pd.date_range("2025-01-01", periods=3, freq="D", tz="Asia/Kolkata")
    idx_naive = pd.date_range("2025-01-01", periods=3, freq="D")

    class FakeTicker:
        def __init__(self, symbol, proxy=None, cache=None, screener_client=None):
            self.symbol = symbol

        async def history_async(self, **kwargs):
            idx = idx_aware if self.symbol.upper() == "RELIANCE" else idx_naive
            return pd.DataFrame(
                {
                    "Open": [100.0, 101.0, 102.0],
                    "High": [105.0, 106.0, 107.0],
                    "Low": [99.0, 100.0, 101.0],
                    "Close": [104.0, 105.0, 106.0],
                    "Volume": [1000, 1100, 1200],
                },
                index=idx,
            )

    monkeypatch.setattr(bf_download, "Ticker", FakeTicker)

    df_col = bf_download.download(["RELIANCE", "TCS"], group_by="column", progress=False)
    assert isinstance(df_col.index, pd.DatetimeIndex)
    assert df_col.index.tz is None
    assert ("Close", "RELIANCE") in df_col.columns
    assert ("Close", "TCS") in df_col.columns
    assert len(df_col) == 3

    df_tkr = bf_download.download(["RELIANCE", "TCS"], group_by="ticker", progress=False)
    assert isinstance(df_tkr.index, pd.DatetimeIndex)
    assert df_tkr.index.tz is None
    assert ("RELIANCE", "Close") in df_tkr.columns
    assert ("TCS", "Close") in df_tkr.columns


def test_download_skips_none_tickers(monkeypatch):
    seen = []

    class FakeTicker:
        def __init__(self, symbol, proxy=None, cache=None, screener_client=None):
            seen.append(symbol)
            self.symbol = symbol

        async def history_async(self, **kwargs):
            idx = pd.date_range("2025-01-01", periods=2, freq="D")
            return pd.DataFrame(
                {"Open": [1.0, 2.0], "High": [1.0, 2.0], "Low": [1.0, 2.0], "Close": [1.0, 2.0], "Volume": [10, 20]},
                index=idx,
            )

    monkeypatch.setattr(bf_download, "Ticker", FakeTicker)

    df = bf_download.download([None, "RELIANCE", "", "  ", None], progress=False)
    assert seen == ["RELIANCE"]
    assert ("Close", "RELIANCE") in df.columns
    assert ("Close", "NONE") not in df.columns


def test_download_invalid_group_by_raises_before_work(monkeypatch):
    constructed = []

    class FailIfConstructed:
        def __init__(self, *args, **kwargs):
            constructed.append(args)
            raise AssertionError("Ticker should not be constructed for invalid group_by")

    monkeypatch.setattr(bf_download, "Ticker", FailIfConstructed)

    with pytest.raises(ValueError, match="group_by"):
        bf_download.download(["RELIANCE"], group_by="invalid")
    assert constructed == []


# ---------------------------------------------------------------------------
# 2. Dict-backed concalls / peers .model_dump() safety
# ---------------------------------------------------------------------------


def test_dict_backed_concalls_and_peers_do_not_crash():
    profile = CompanyProfile.model_construct(
        symbol="RELIANCE",
        company_id=1,
        name="Reliance Industries",
        ratios=TopRatios(),
        concalls=[
            {"date": "Jan 2025", "title": "Q3 FY25 Concall", "transcript_url": "https://example.com/t.pdf"},
            Concall(date="Oct 2024", title="Q2 FY25 Concall"),
        ],
        peers=[
            {"rank": 1, "name": "Reliance", "cmp": 1300.0},
            PeerStock(rank=2, name="ONGC", cmp=250.0),
        ],
    )

    df_peers = profile.peers_dataframe()
    assert len(df_peers) == 2
    assert list(df_peers["name"]) == ["Reliance", "ONGC"]

    df_concalls = profile.concalls_dataframe()
    assert len(df_concalls) == 2
    assert list(df_concalls["date"]) == ["Jan 2025", "Oct 2024"]

    ctx = AIContextBuilder.build_json_context(profile)
    assert len(ctx["concalls"]) == 2
    assert ctx["concalls"][0]["title"] == "Q3 FY25 Concall"
    assert len(ctx["peers"]) == 2
    assert ctx["peers"][0]["name"] == "Reliance"
    json.dumps(ctx, allow_nan=False)


def test_build_ai_context_india_dict_backed_concalls_and_non_timestamp_index(monkeypatch):
    class FakeLake:
        def resolve(self, symbol):
            return SimpleNamespace(
                symbol="RELIANCE",
                bse_code="500325",
                isin="INE002A01018",
                company_name="Reliance Industries",
                industry="Refineries",
                face_value=10.0,
                listing_date=datetime.date(1995, 11, 29),
                primary_exchange="NSE",
            )

        def history(self, symbol, end=None, mode="total_return"):
            # Integer RangeIndex (non-Timestamp index)
            return pd.DataFrame(
                {
                    "Close": [100.0, 102.0, 105.0],
                    "Volume": [1_000_000, 1_100_000, 1_200_000],
                }
            )

        def fundamentals(self, symbol, as_of=None):
            return pd.DataFrame()

        def shareholding(self, symbol):
            return pd.DataFrame()

        def insider_trades(self, symbol, end=None):
            return pd.DataFrame()

        def corporate_actions(self, symbol, include_non_adjusting=True):
            return pd.DataFrame()

    class FakeTicker:
        def __init__(self, symbol):
            self.pros_cons = {"pros": ["Strong balance sheet"], "cons": []}
            self.cagrs = {"Sales": {"5 Years": "12%"}}
            self.concalls = [{"date": "Jan 2025", "title": "Q3 Call"}]
            self.credit_ratings = []

    import bfinance.ticker as ticker_mod

    monkeypatch.setattr(ticker_mod, "Ticker", FakeTicker)
    monkeypatch.setattr(bf_config, "get_config", lambda: bf_config.RuntimeConfig(policy="lake_first"))

    ctx = build_ai_context_india("RELIANCE", lake=FakeLake(), include_live_qualitative=True)
    assert ctx["price_summary"]["as_of_date"] == "2"
    assert ctx["qualitative"]["concalls"] == [{"date": "Jan 2025", "title": "Q3 Call"}]
    assert ctx["identity"]["listing_date"] == "1995-11-29"
    json.dumps(ctx, allow_nan=False)


# ---------------------------------------------------------------------------
# 3. Strict JSON sanitization & non-finite guards
# ---------------------------------------------------------------------------


def test_clean_json_and_tools_sanitize_non_finite():
    payload = {
        "nan": float("nan"),
        "inf": float("inf"),
        "ninf": float("-inf"),
        "nat": pd.NaT,
        "na": pd.NA,
        "ts": pd.Timestamp("2025-03-31 15:30:00"),
        "dt": datetime.datetime(2025, 3, 31, 15, 30, 0),
        "d": datetime.date(2025, 3, 31),
        "np_f": np.float64(12.5),
        "np_nan": np.float64("nan"),
        "np_i": np.int64(42),
        "np_b": np.bool_(True),
    }

    for fn in (_clean_json, _sanitize_non_finite):
        cleaned = fn(payload)
        assert cleaned["nan"] is None
        assert cleaned["inf"] is None
        assert cleaned["ninf"] is None
        assert cleaned["nat"] is None
        assert cleaned["na"] is None
        assert cleaned["ts"] == "2025-03-31"
        assert cleaned["dt"] == "2025-03-31T15:30:00"
        assert cleaned["d"] == "2025-03-31"
        assert cleaned["np_f"] == 12.5 and isinstance(cleaned["np_f"], float)
        assert cleaned["np_nan"] is None
        assert cleaned["np_i"] == 42 and isinstance(cleaned["np_i"], int)
        assert cleaned["np_b"] is True and isinstance(cleaned["np_b"], bool)
        json.dumps(cleaned, allow_nan=False)


def test_build_json_context_sanitizes_non_finite():
    profile = CompanyProfile.model_construct(
        symbol="TEST",
        company_id=1,
        name="Test Co",
        ratios=TopRatios.model_construct(
            current_price=float("nan"),
            market_cap=float("inf"),
            stock_pe=np.float64(25.0),
        ),
        concalls=[{"date": datetime.date(2025, 1, 15), "title": "Call", "extra": pd.NaT}],
        peers=[],
    )
    ctx = AIContextBuilder.build_json_context(profile)
    assert ctx["valuation"]["current_price"] is None
    assert ctx["valuation"]["market_cap_cr"] is None
    assert ctx["valuation"]["pe_ratio"] == 25.0
    assert ctx["concalls"][0]["date"] == "2025-01-15"
    assert ctx["concalls"][0]["extra"] is None
    json.dumps(ctx, allow_nan=False)


def test_microstructure_non_finite_guards_and_unmeasured_keys():
    idx = pd.date_range("2025-01-01", periods=25, freq="D")
    df_good = pd.DataFrame({"Close": [100.0] * 25, "Volume": [100_000] * 25}, index=idx)

    for bad in (float("nan"), float("inf"), float("-inf")):
        with pytest.raises(ValueError):
            compute_days_to_liquidate(bad, df_good)
        with pytest.raises(ValueError):
            compute_days_to_liquidate(100_000.0, df_good, participation_rate=bad)
        with pytest.raises(ValueError):
            compute_portfolio_liquidity_limits({"A": 100.0}, {"A": df_good}, max_days=bad)
        with pytest.raises(ValueError):
            compute_portfolio_liquidity_limits({"A": 100.0}, {"A": df_good}, participation_rate=bad)
        with pytest.raises(ValueError):
            compute_portfolio_liquidity_limits({"A": bad}, {"A": df_good})

    # Unmeasured positions must carry consistent liquidity_tier & excess_inr keys
    df_short = pd.DataFrame({"Close": [100.0] * 2, "Volume": [100_000] * 2}, index=idx[:2])
    report = compute_portfolio_liquidity_limits(
        {"GOOD": 500_000.0, "MISSING": 200_000.0, "SHORT": 100_000.0},
        {"GOOD": df_good, "SHORT": df_short},
    )
    by_sym = {p["symbol"]: p for p in report["positions"]}
    for sym in ("MISSING", "SHORT"):
        assert "liquidity_tier" in by_sym[sym] and by_sym[sym]["liquidity_tier"] is None
        assert "excess_inr" in by_sym[sym] and by_sym[sym]["excess_inr"] is None


def test_compute_amihud_guards_tail_turnover_none():
    # TurnoverValue is present only in an old row outside tail(window+1), and no Volume column
    idx = pd.date_range("2025-01-01", periods=10, freq="D")
    tv = [1e8] + [np.nan] * 9
    df = pd.DataFrame({"Close": np.linspace(100, 110, 10), "TurnoverValue": tv}, index=idx)
    res = compute_amihud_illiquidity(df, window=5, min_obs=2)
    assert res["amihud_per_cr"] is None
    assert res["omitted_reason"] is not None


def test_quotes_close_list_and_average_volume_filter_non_finite():
    df = pd.DataFrame(
        {
            "Close": [100.0, float("nan"), float("inf"), float("-inf"), 105.0],
            "Volume": [1000, float("inf"), float("nan"), 2000, 3000],
        }
    )
    assert _close_list(df) == [100.0, 105.0]
    assert _close_list(df["Close"]) == [100.0, 105.0]
    assert _close_list([10.0, float("inf"), float("-inf"), float("nan"), 20.0]) == [10.0, 20.0]
    assert average_volume(df, 3) == 2000


# ---------------------------------------------------------------------------
# 4. config.py: BFINANCE_LAKE_TOKEN fallback & env_url rstrip
# ---------------------------------------------------------------------------


def test_config_lake_token_fallback_and_env_url_rstrip(monkeypatch):
    monkeypatch.setenv("BFINANCE_LAKE_TOKEN", "tok-from-lake-env")
    monkeypatch.delenv("GITHUB_TOKEN", raising=False)
    monkeypatch.delenv("GH_TOKEN", raising=False)
    monkeypatch.setenv("BFINANCE_LAKE_URL", "https://example.com/lake///")

    try:
        env_cfg = bf_config._default_from_env()
        assert env_cfg.lake_url == "https://example.com/lake"
        assert env_cfg.token == "tok-from-lake-env"

        cfg = bf_config.configure(lake_url="https://example.com/custom/")
        assert cfg.lake_url == "https://example.com/custom"
        assert cfg.token == "tok-from-lake-env"
    finally:
        bf_config.reset_config()


# ---------------------------------------------------------------------------
# 5. Tickers multi-exchange key collision & backward-compatible resolution
# ---------------------------------------------------------------------------


def test_tickers_collision_preserves_exchange_keys_and_single_exchange_compat(monkeypatch):
    class DummyTicker:
        def __init__(self, symbol, **kwargs):
            self.symbol = symbol

    import bfinance.tickers as tickers_mod

    monkeypatch.setattr(tickers_mod, "Ticker", DummyTicker)

    # Multi-exchange collision: preserve RELIANCE.NS and RELIANCE.BO
    multi = Tickers(["RELIANCE.NS", "RELIANCE.BO", "TCS.NS"])
    assert set(multi.tickers.keys()) == {"RELIANCE.NS", "RELIANCE.BO", "TCS"}
    assert multi["RELIANCE.NS"].symbol == "RELIANCE.NS"
    assert multi["RELIANCE.BO"].symbol == "RELIANCE.BO"
    assert multi["reliance.bo"].symbol == "RELIANCE.BO"
    assert multi["TCS"].symbol == "TCS.NS"
    assert multi["TCS.NS"].symbol == "TCS.NS"

    # Single-exchange backward compatibility
    single = Tickers(["RELIANCE.NS"])
    assert list(single.tickers.keys()) == ["RELIANCE"]
    assert single["RELIANCE"].symbol == "RELIANCE.NS"
    assert single["RELIANCE.NS"].symbol == "RELIANCE.NS"


# ---------------------------------------------------------------------------
# 6. SQLiteCache hardening
# ---------------------------------------------------------------------------


def test_sqlite_cache_bfinance_home_and_per_path_locks(monkeypatch, tmp_path):
    custom_home = tmp_path / "bf_home"
    monkeypatch.setenv("BFINANCE_HOME", str(custom_home))

    c1 = SQLiteCache()
    assert c1.db_path == str(custom_home / "cache.db")

    c1_dup = SQLiteCache(db_path=c1.db_path)
    c2 = SQLiteCache(db_path=str(tmp_path / "other.db"))
    assert c1._lock is c1_dup._lock
    assert c1._lock is not c2._lock


def test_sqlite_cache_corrupt_row_deleted_ttl_validation_delete_and_purge(tmp_path):
    db_file = str(tmp_path / "cache.db")
    cache = SQLiteCache(db_path=db_file)

    # Corrupt row is deleted on read
    now = time.time()
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO bfinance_cache (cache_key, category, payload, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
            ("bad_key", "general", "{not-valid-json", now, now + 3600),
        )
        conn.commit()

    first = cache.get_result("bad_key")
    assert first.status == "corrupt"
    second = cache.get_result("bad_key")
    assert second.status == "miss"

    # ttl_hours validation
    for bad_ttl in (0, 0.0, float("nan"), float("inf"), float("-inf"), True, False, "bad"):
        with pytest.raises(ValueError, match="ttl_hours"):
            cache.set("k", {"a": 1}, ttl_hours=bad_ttl)

    # delete()
    cache.set("k_del", {"x": 1}, ttl_hours=1.0)
    assert cache.get("k_del") == {"x": 1}
    assert cache.delete("k_del") is True
    assert cache.delete("k_del") is False
    assert cache.get_result("k_del").status == "miss"

    # purge_expired()
    cache.set("k_live", {"live": True}, ttl_hours=1.0)
    with sqlite3.connect(db_file) as conn:
        conn.execute(
            "INSERT INTO bfinance_cache (cache_key, category, payload, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
            ("k_exp_1", "general", "1", now - 100, now - 10),
        )
        conn.execute(
            "INSERT INTO bfinance_cache (cache_key, category, payload, created_at, expires_at) VALUES (?, ?, ?, ?, ?)",
            ("k_exp_2", "general", "2", now - 100, now - 5),
        )
        conn.commit()

    removed = cache.purge_expired()
    assert removed == 2
    assert cache.get("k_live") == {"live": True}
    assert cache.get_result("k_exp_1").status == "miss"


# ---------------------------------------------------------------------------
# 7. async_bridge bounded executor reuse & contextvar propagation
# ---------------------------------------------------------------------------


def test_async_bridge_reuses_executor_and_preserves_contextvars():
    var: contextvars.ContextVar[str] = contextvars.ContextVar("pass2c_var", default="unset")

    async def read_var():
        await asyncio.sleep(0)
        return var.get()

    async def caller():
        tok = var.set("propagated-value")
        try:
            r1 = async_bridge.run_async(read_var())
            ex1 = async_bridge._EXECUTOR
            r2 = async_bridge.run_async(read_var())
            ex2 = async_bridge._EXECUTOR
            return r1, r2, ex1, ex2
        finally:
            var.reset(tok)

    r1, r2, ex1, ex2 = asyncio.run(caller())
    assert r1 == "propagated-value"
    assert r2 == "propagated-value"
    assert ex1 is not None
    assert ex1 is ex2
    assert ex1._max_workers == async_bridge._MAX_WORKERS
    assert math.isfinite(ex1._max_workers) and ex1._max_workers <= 4
