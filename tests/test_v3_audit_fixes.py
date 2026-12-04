"""Targeted offline unit tests for bfinance v3 audit fixes and optimizations."""

from __future__ import annotations

import asyncio
import io
from unittest.mock import MagicMock

import httpx
import pandas as pd
import pytest

import bfinance as bf
from bfinance.config import get_config, policy
from bfinance.lake.client import LakeClient
from bfinance.market.fast_info import FastInfo
from bfinance.market.ohlcv import OHLCVEngine, _split_adjustment_factor
from bfinance.market.quotes import QuoteEngine, build_history_metadata
from bfinance.models.company import CompanyProfile, TopRatios
from bfinance.sources.upstox import UpstoxClient
from bfinance.ticker import Ticker
from bfinance.utils.async_bridge import run_async


def test_split_adjustment_factor_normalizes_ms_and_ns_datetime_units():
    """Regression: Parquet datetime64[ms] bars must not be divided by past datetime64[ns] splits."""
    bar_idx = pd.DatetimeIndex(
        ["2024-10-25", "2024-10-28", "2026-12-03"], tz="Asia/Kolkata"
    ).as_unit("ms")
    splits = pd.Series(
        [2.0, 2.0, 2.0],
        index=pd.DatetimeIndex(["2009-11-26", "2017-09-07", "2024-10-28"]).as_unit("ns"),
    )

    factors = _split_adjustment_factor(bar_idx, splits)

    # 2024-10-25 is strictly before the 2024-10-28 1:1 bonus -> 0.5x
    assert factors.iloc[0] == pytest.approx(0.5)
    # 2024-10-28 (ex-date) and 2026-12-03 (post-split) -> 1.0x (NOT 0.125x!)
    assert factors.iloc[1] == pytest.approx(1.0)
    assert factors.iloc[2] == pytest.approx(1.0)


@pytest.mark.asyncio
async def test_run_async_preserves_policy_contextvar_inside_running_loop():
    """Regression: run_async inside a running event loop must propagate bf.policy() ContextVar."""

    async def _read_policy() -> str:
        return get_config().policy

    with policy("live_only"):
        assert run_async(_read_policy()) == "live_only"
    with policy("lake_first"):
        assert run_async(_read_policy()) == "lake_first"


def test_quotes_and_fast_info_never_fabricate_zero_price_when_missing():
    """Missing price must yield None, never a fabricated 0.0."""
    empty_profile = CompanyProfile(symbol="NO_PRICE", company_id=0, name="NO_PRICE", ratios=TopRatios())

    info = QuoteEngine.build_info_dict(empty_profile, latest_price=None, history=None)
    assert info["currentPrice"] is None
    assert info["regularMarketPrice"] is None
    assert "regularMarketChange" not in info
    assert info["priceToBook"] is None

    meta = build_history_metadata("NO_PRICE", history=None, current_price=None)
    assert meta["regularMarketPrice"] is None

    fi = FastInfo(empty_profile, latest_price=None, history=None)
    assert fi.last_price is None
    assert fi.regular_market_price is None
    assert fi.shares is None


def test_ticker_ratios_property_returns_profile_ratios():
    """Ticker.ratios exposes profile.ratios directly."""
    t = Ticker("RELIANCE")
    expected = TopRatios(current_price=1333.0, stock_pe=21.9, roe=8.91, roce=10.3)
    t._profile = CompanyProfile(symbol="RELIANCE", company_id=1, name="Reliance", ratios=expected)
    assert t.ratios is expected
    assert t.ratios.roe == pytest.approx(8.91)


def test_lake_client_index_aliases_and_ns_index_normalization(monkeypatch):
    """LakeClient resolves Yahoo index aliases (^NSEI -> NIFTY 50) and normalizes index to ns."""
    assert LakeClient.resolve_index_alias("^NSEI") == "NIFTY 50"
    assert LakeClient.resolve_index_alias("^NSEBANK") == "NIFTY BANK"
    assert LakeClient.resolve_index_alias("^INDIAVIX") == "INDIA VIX"
    assert LakeClient.resolve_index_alias("RELIANCE") is None

    client = LakeClient(lake_dir=None, lake_url="https://example.invalid/lake")
    raw_idx = pd.DataFrame(
        {
            "IndexName": ["NIFTY 50", "NIFTY 50"],
            "Date": pd.to_datetime(["2026-12-02", "2026-12-03"]).as_unit("ms"),
            "Open": [25500.0, 25600.0],
            "High": [25700.0, 25750.0],
            "Low": [25400.0, 25550.0],
            "Close": [25600.0, 25648.5],
        }
    )
    monkeypatch.setattr(client, "_index_levels_frame", lambda: raw_idx)

    out = client.index_history("^NSEI", start="2026-12-01", end="2026-12-04")
    assert len(out) == 2
    assert out["Close"].iloc[-1] == pytest.approx(25648.5)
    assert out.index.dtype == "datetime64[ns]"
    client.close()


def test_ohlcv_routes_yahoo_index_through_lake_without_auto_adjust_refusal(monkeypatch):
    """Ticker('^NSEI').history(auto_adjust=True) uses Lake index_history cleanly."""
    idx_df = pd.DataFrame(
        {
            "Open": [25500.0, 25600.0],
            "High": [25700.0, 25750.0],
            "Low": [25400.0, 25550.0],
            "Close": [25600.0, 25648.5],
        },
        index=pd.DatetimeIndex(["2026-12-02", "2026-12-03"], name="Date"),
    )
    fake_lake = MagicMock()
    fake_lake.has_local = False
    fake_lake.resolve_index_alias.side_effect = LakeClient.resolve_index_alias
    fake_lake.index_history.return_value = idx_df

    monkeypatch.setattr("bfinance.lake.client.default_lake", lambda: fake_lake)
    with policy("lake_first"):
        engine = OHLCVEngine(MagicMock())
        hist = run_async(engine.fetch_history("^NSEI", period="1mo", auto_adjust=True))

    assert len(hist) == 2
    assert hist["Close"].iloc[-1] == pytest.approx(25648.5)
    assert hist.attrs.get("bfinance_is_index") is True


def test_lake_client_remote_health_and_context_manager():
    """Remote health() exposes MarketDataGateway keys; context manager closes HTTP client."""
    with LakeClient(lake_dir=None, lake_url="https://example.invalid/lake") as client:
        h = client.health()
        assert h == {"mode": "remote", "lake_url": "https://example.invalid/lake", "ready": True}
        _ = client._http
        assert client._http_client is not None and not client._http_client.is_closed
    assert client._http_client is None


def test_lake_client_mf_nav_alias_dispatches(monkeypatch):
    """LakeClient.mf_nav() dispatches to mutual_funds() or mutual_fund()."""
    client = LakeClient(lake_dir=None, lake_url="https://example.invalid/lake")
    calls = []
    monkeypatch.setattr(client, "mutual_funds", lambda **kw: (calls.append(("list", kw)) or pd.DataFrame({"SchemeCode": ["100"]})))
    monkeypatch.setattr(client, "mutual_fund", lambda code, **kw: (calls.append(("one", code, kw)) or pd.DataFrame({"NAV": [50.0]})))

    df_list = client.mf_nav(search="Nifty", limit=5)
    df_one = client.mf_nav("100", start="2026-01-01")
    assert len(df_list) == 1
    assert len(df_one) == 1
    assert calls[0][0] == "list" and calls[0][1]["search"] == "Nifty"
    assert calls[1][0] == "one" and calls[1][1] == "100"
    client.close()


def test_lake_client_bounded_caches_and_no_permanent_negative_index_cache(monkeypatch, tmp_path):
    """Remote index failures are not permanently cached; _remote_tables evicts past 32 entries."""
    client = LakeClient(lake_dir=None, lake_url="https://example.invalid/lake")
    attempts = {"n": 0}

    def _fake_get(url, **kwargs):
        attempts["n"] += 1
        if attempts["n"] == 1:
            raise httpx.ConnectError("transient failure")
        return httpx.Response(200, json={"tickers": {"RELIANCE": {}}, "current_year": 2026})

    monkeypatch.setattr(client, "_resolve_cdn_url", lambda name: f"https://cdn.invalid/{name}")
    monkeypatch.setattr(client, "_http_get_with_retry", _fake_get)
    monkeypatch.setattr("tempfile.gettempdir", lambda: str(tmp_path))

    # First call fails transiently -> returns None, NOT cached
    assert client._load_remote_index("nse") is None
    assert "nse" not in client._remote_index
    # Second call recovers!
    data = client._load_remote_index("nse")
    assert data is not None and "RELIANCE" in data["tickers"]

    # Bounded _remote_tables LRU cap (32)
    pytest.importorskip("pyarrow")
    buf = io.BytesIO()
    pd.DataFrame({"a": [1]}).to_parquet(buf)
    pq_bytes = buf.getvalue()
    monkeypatch.setattr(client, "_http_get_with_retry", lambda url, **kw: httpx.Response(200, content=pq_bytes))
    for i in range(40):
        client._read_table(f"tbl/t_{i}.parquet")
    assert len(client._remote_tables) == 32
    assert "tbl/t_0.parquet" not in client._remote_tables
    assert "tbl/t_39.parquet" in client._remote_tables
    client.close()


@pytest.mark.asyncio
async def test_upstox_client_retries_transient_503(monkeypatch):
    """UpstoxClient retries transient HTTP 503 and succeeds on subsequent attempt."""
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, json={"message": "temporary outage"})
        return httpx.Response(
            200,
            json={
                "status": "success",
                "data": {
                    "candles": [
                        ["2026-12-03T00:00:00+05:30", 1358.1, 1360.4, 1330.5, 1335.7, 25838580, 0]
                    ]
                },
            },
        )

    client = UpstoxClient(
        min_request_interval_ms=0.0,
        max_retries=3,
        transport=httpx.MockTransport(handler),
    )
    df = await client.price_history_async(
        "RELIANCE", start="2026-12-01", end="2026-12-04", isin="INE002A01018"
    )
    assert calls["n"] == 2
    assert len(df) == 1
    assert df["Close"].iloc[-1] == pytest.approx(1335.7)
