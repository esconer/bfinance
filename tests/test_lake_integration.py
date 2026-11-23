"""T-13: offline integration coverage for the v3 lake routing stack.

This module pins the five areas the Phase 3 coverage check flagged as dropped:

* ``policy="lake_only"`` configure/reset semantics;
* the default ``policy="lake_first"`` and ``get_config()`` fields;
* :class:`bfinance.lake.client.LakeClient` (provenance/basis attrs, symbol/ISIN/BSE
  resolution, ``health()`` shape, and the MIT/AGPL import separation);
* :class:`bfinance.sources.upstox.UpstoxClient` and the module-level ``price_history``
  with a stubbed httpx transport (split-adjusted basis, ISIN instrument key, typed
  429/empty handling);
* :func:`bfinance.utils.pacing.pace_host_async` / ``pace_host_sync`` with a
  monkeypatched clock and sleep so no wall-clock sleeping or network happens.

Every test is ``not live`` by construction: HTTP is served by ``httpx.MockTransport``,
config and pacing are reset around each test, and no optional ``lake`` extra (pyarrow /
duckdb) or real Parquet file is required.
"""

from __future__ import annotations

import asyncio
import inspect
import re
from pathlib import Path

import httpx
import pandas as pd
import pytest

import bfinance
from bfinance import config as config_mod
from bfinance.lake import LakeClient, LakeIdentity
from bfinance.lake import client as lake_client_mod
from bfinance.sources import upstox
from bfinance.utils import pacing
from bfinance.utils.exceptions import (
    RateLimitExceededError,
    TickerNotFoundError,
    UpstreamServiceError,
)
from bfinance.utils.http import LoopClientPool


@pytest.fixture(autouse=True)
def _isolated_runtime(monkeypatch):
    """Clean lake env, start from defaults, and leave no config or pacing state behind."""
    for key in (
        "BFINANCE_LAKE_DIR",
        "BFINANCE_LAKE_URL",
        "BFINANCE_POLICY",
        "BFINANCE_LAKE_TOKEN",
        "GITHUB_TOKEN",
        "GH_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    bfinance.reset_config()
    pacing.reset_pacing()
    yield
    bfinance.reset_config()
    pacing.reset_pacing()


# ------------------------------------------------------------------ (1) lake_only policy


def test_configure_lake_only_accepts_a_lake_url():
    cfg = bfinance.configure(policy="lake_only", lake_url="https://example.invalid/lake")
    assert cfg.policy == "lake_only"
    assert cfg.lake_url == "https://example.invalid/lake"
    assert bfinance.get_config().policy == "lake_only"


def test_configure_lake_only_accepts_a_lake_dir_without_a_url(tmp_path):
    cfg = bfinance.configure(policy="lake_only", lake_dir=str(tmp_path), lake_url=None)
    assert cfg.policy == "lake_only"
    assert cfg.lake_dir == Path(str(tmp_path)).resolve()
    assert cfg.lake_url is None


def test_configure_lake_only_with_neither_dir_nor_url_raises():
    with pytest.raises(ValueError, match="lake_only"):
        bfinance.configure(policy="lake_only", lake_url=None)


def test_configure_rejects_an_invalid_policy():
    with pytest.raises(ValueError, match="policy"):
        bfinance.configure(policy="lake_maybe")  # type: ignore[arg-type]


# ------------------------------------------------------------------ (2) lake_first policy


def test_default_config_policy_is_lake_first():
    cfg = bfinance.get_config()
    assert cfg.policy == "lake_first"
    assert cfg.lake_dir is None
    assert cfg.lake_url == config_mod.DEFAULT_LAKE_URL
    assert cfg.max_live_bhavcopy_days == 10


def test_configure_lake_first_sets_fields_and_reset_restores_defaults():
    cfg = bfinance.configure(
        policy="lake_first",
        lake_url="https://example.invalid/lake/",
        max_live_bhavcopy_days=7,
    )
    assert cfg.policy == "lake_first"
    assert cfg.lake_dir is None
    # configure() strips trailing slashes from the URL.
    assert cfg.lake_url == "https://example.invalid/lake"
    assert cfg.max_live_bhavcopy_days == 7
    assert bfinance.get_config() is cfg

    bfinance.reset_config()
    restored = bfinance.get_config()
    assert restored.policy == "lake_first"
    assert restored.lake_url == config_mod.DEFAULT_LAKE_URL
    assert restored.max_live_bhavcopy_days == 10


def test_valid_policies_include_lake_first_lake_only_and_live_only():
    assert config_mod.VALID_POLICIES == ("lake_first", "lake_only", "live_only")


# ------------------------------------------------------------------ (3) LakeClient


def _synthetic_history_frame() -> pd.DataFrame:
    return pd.DataFrame(
        {
            "Date": pd.to_datetime(["2024-01-01", "2024-01-02"]),
            "Open": [100.0, 101.0],
            "High": [110.0, 112.0],
            "Low": [90.0, 91.0],
            "Close": [105.0, 106.0],
            "Adj Close": [105.0, 106.0],
            "Volume": [1000, 1200],
        }
    )


def _offline_lake_client(monkeypatch, *, lake_dir=None):
    """A remote-mode LakeClient whose index/pack fetches are fully stubbed."""
    client = LakeClient(lake_dir=lake_dir, lake_url="https://example.invalid/lake")
    # No local parquet and no remote index => resolve() uses its synthetic fallback,
    # so no HTTP call is attempted. history()'s pack read is stubbed with a tiny frame.
    monkeypatch.setattr(client, "_load_remote_index", lambda *a, **k: None)
    monkeypatch.setattr(
        client, "_remote_pack_history", lambda *a, **k: _synthetic_history_frame()
    )
    return client


def test_lake_client_history_sets_provenance_and_basis_attrs(monkeypatch, tmp_path):
    client = _offline_lake_client(monkeypatch, lake_dir=str(tmp_path / "absent"))
    try:
        df = client.history("TCS", start="2024-01-01", end="2024-06-30")
        assert isinstance(df.index, pd.DatetimeIndex)
        assert df.index.name == "Date"
        assert df.attrs["bfinance_provenance"] == "bfinance_lake_remote"
        assert df.attrs["bfinance_synthetic_ohlc"] is False
        assert df.attrs["bfinance_symbol"] == "TCS"
        assert df.attrs["price_basis"] == "total_return"

        assert client.history("TCS", mode="raw").attrs["price_basis"] == "as_traded"
        assert (
            client.history("TCS", mode="split_adjusted").attrs["price_basis"]
            == "as_traded_share_count_adjusted"
        )
    finally:
        client.close()


def test_lake_client_resolve_handles_symbol_isin_and_bse(monkeypatch, tmp_path):
    client = _offline_lake_client(monkeypatch, lake_dir=str(tmp_path / "absent"))
    try:
        sym = client.resolve("TCS")
        assert isinstance(sym, LakeIdentity)
        assert sym.symbol == "TCS"
        assert sym.primary_exchange == "NSE"

        bse = client.resolve("500180")
        assert bse.bse_code == "500180"
        assert bse.primary_exchange == "BSE"

        isin = client.resolve("INE002A01018")
        assert isin.isin == "INE002A01018"
        assert isin.primary_exchange == "NSE"

        tagged = client.resolve("TCS.BO")
        assert tagged.symbol == "TCS"
        assert tagged.primary_exchange == "BSE"

        prefixed = client.resolve("BSE:500180")
        assert prefixed.symbol == "500180"
        assert prefixed.primary_exchange == "BSE"
    finally:
        client.close()


def test_lake_client_health_shape_local_and_remote(tmp_path):
    local = LakeClient(lake_dir=str(tmp_path), lake_url="https://example.invalid/lake")
    try:
        h = local.health()
        assert set(h) >= {
            "mode",
            "lake_dir",
            "lake_url",
            "contract_version",
            "generated_at",
            "parquet_files",
            "size_mb",
            "latest_dates",
            "ready",
        }
        # The temp dir has no Parquet, so it reports the remote watermark shape.
        assert h["mode"] == "remote"
        assert h["parquet_files"] == 0
        assert h["ready"] is False
    finally:
        local.close()

    remote = LakeClient(lake_url="https://example.invalid/lake")
    try:
        assert remote.health() == {
            "mode": "remote",
            "lake_url": "https://example.invalid/lake",
            "ready": True,
        }
    finally:
        remote.close()


def test_mit_lake_client_has_zero_datalake_imports():
    """The MIT reader must not import the AGPL ``bfinance-datalake`` package."""
    import_pattern = re.compile(
        r"^\s*(?:from\s+bfinance_datalake\b|import\s+bfinance_datalake\b)", re.M
    )
    for module in (lake_client_mod, bfinance.lake):
        source = inspect.getsource(module)
        assert import_pattern.search(source) is None, module.__name__


# ------------------------------------------------------------------ (4) UpstoxClient / price_history


def _noop_async(*args, **kwargs):
    async def _noop():
        return None

    return _noop()


def _candles_handler(record=None):
    def handler(request: httpx.Request) -> httpx.Response:
        if record is not None:
            record.append(str(request.url))
        candles = [
            ["2024-01-01", 100, 110, 95, 105, 1000, 0],
            ["2024-01-02", 105, 112, 100, 108, 1200, 0],
        ]
        return httpx.Response(200, json={"status": "success", "data": {"candles": candles}})

    return handler


def _stub_upstox(monkeypatch, handler) -> upstox.UpstoxClient:
    # No pacing sleep and no live socket: LoopClientPool routes every request to MockTransport.
    monkeypatch.setattr(upstox, "pace_host_async", _noop_async)
    client = upstox.UpstoxClient()
    client._pool = LoopClientPool(transport=httpx.MockTransport(handler))
    return client


def test_upstox_price_history_split_adjusted_attrs_and_isin_key(monkeypatch):
    urls: list[str] = []
    client = _stub_upstox(monkeypatch, _candles_handler(urls))

    df = client.price_history(
        "TCS", start="2024-01-01", end="2024-06-30", isin="INE002A01018"
    )
    assert tuple(df.columns) == upstox.COLUMNS
    assert isinstance(df.index, pd.DatetimeIndex)
    assert df.index.name == "Date"
    assert df.attrs["bfinance_provenance"] == upstox.PROVENANCE
    assert df.attrs["bfinance_synthetic_ohlc"] is False
    assert df.attrs["bfinance_symbol"] == "TCS"
    assert df.attrs["bfinance_isin"] == "INE002A01018"
    assert df.attrs["price_basis"] == upstox.PRICE_BASIS == "split_adjusted"

    # The instrument key is the ISIN under the NSE_EQ segment, URL-encoded.
    assert len(urls) == 1
    assert "NSE_EQ" in urls[0]
    assert "INE002A01018" in urls[0]


def test_upstox_price_history_bse_uses_bse_eq_segment(monkeypatch):
    urls: list[str] = []
    client = _stub_upstox(monkeypatch, _candles_handler(urls))
    client.price_history(
        "TCS", start="2024-01-01", end="2024-06-30", exchange="BSE", isin="INE002A01018"
    )
    assert "BSE_EQ" in urls[0]
    assert "NSE_EQ" not in urls[0]


def test_upstox_price_history_raises_typed_rate_limit(monkeypatch):
    client = _stub_upstox(
        monkeypatch, lambda request: httpx.Response(429, json={"status": "error"})
    )
    with pytest.raises(RateLimitExceededError):
        client.price_history("TCS", isin="INE002A01018")


def test_upstox_price_history_raises_typed_not_found_on_empty(monkeypatch):
    client = _stub_upstox(
        monkeypatch,
        lambda request: httpx.Response(200, json={"data": {"candles": []}}),
    )
    with pytest.raises(TickerNotFoundError):
        client.price_history("TCS", isin="INE002A01018")


def test_upstox_price_history_raises_typed_upstream_on_server_error(monkeypatch):
    client = _stub_upstox(
        monkeypatch, lambda request: httpx.Response(503, text="unavailable")
    )
    with pytest.raises(UpstreamServiceError):
        client.price_history("TCS", isin="INE002A01018")


def test_upstox_resolve_isin_from_explicit_or_12char_symbol():
    assert upstox._resolve_isin("TCS", explicit_isin="INE002A01018") == "INE002A01018"
    assert upstox._resolve_isin("ine002a01018") == "INE002A01018"


def test_module_price_history_delegates_to_stubbed_default_client(monkeypatch):
    urls: list[str] = []
    client = _stub_upstox(monkeypatch, _candles_handler(urls))
    monkeypatch.setattr(upstox, "_DEFAULT_CLIENT", client)

    df = upstox.price_history(
        "TCS", start="2024-01-01", end="2024-06-30", isin="INE002A01018"
    )
    assert df.attrs["price_basis"] == "split_adjusted"
    assert df.attrs["bfinance_isin"] == "INE002A01018"
    assert urls and "INE002A01018" in urls[0]


# ------------------------------------------------------------------ (5) pacing


def test_host_key_normalizes_urls_and_bare_hosts():
    assert pacing.host_key("https://api.upstox.com/v2/historical-candle") == "api.upstox.com"
    assert pacing.host_key(" BSE:500 ") == "bse:500"
    assert pacing.host_key("API.UpStocK.com/path") == "api.upstock.com"


def test_pace_host_async_enforces_shared_floor_with_bounded_jitter(monkeypatch):
    clock = {"t": 100.0}
    waits: list[float] = []

    monkeypatch.setattr(pacing.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(pacing.random, "uniform", lambda a, b: (a + b) / 2.0)  # 0.03

    async def fake_sleep(seconds: float) -> None:
        waits.append(seconds)
        clock["t"] += seconds

    monkeypatch.setattr(pacing.asyncio, "sleep", fake_sleep)
    pacing.reset_pacing()

    # First call for this host: no prior reservation => no sleep.
    asyncio.run(pacing.pace_host_async("api.upstox.com", 100.0))
    assert waits == []

    # Advance a hair; the URL form shares the same host-key floor as the bare host.
    clock["t"] = 100.01
    asyncio.run(pacing.pace_host_async("https://api.upstox.com/v2/x", 100.0))
    assert len(waits) == 1
    # Reserved slot was at 100.10; wait = (0.10 - 0.01) + 0.03 jitter = 0.12.
    assert waits[0] == pytest.approx(0.12)
    assert 0.09 <= waits[0] <= 0.14  # jitter stays within [0.01, 0.05] of the floor

    # A different host has its own floor and does not wait here.
    asyncio.run(pacing.pace_host_async("other.example", 100.0))
    assert len(waits) == 1


def test_pace_host_sync_uses_the_same_shared_floor(monkeypatch):
    clock = {"t": 500.0}
    sleeps: list[float] = []
    monkeypatch.setattr(pacing.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(pacing.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(pacing.random, "uniform", lambda a, b: 0.02)
    pacing.reset_pacing()

    pacing.pace_host_sync("a.example", 1000.0)  # reserves at 501.0, no sleep
    clock["t"] = 500.1
    pacing.pace_host_sync("a.example", 1000.0)
    assert sleeps == [pytest.approx(0.92)]  # 0.90 floor + 0.02 jitter


def test_reset_pacing_with_host_clears_only_that_host(monkeypatch):
    clock = {"t": 500.0}
    sleeps: list[float] = []
    monkeypatch.setattr(pacing.time, "monotonic", lambda: clock["t"])
    monkeypatch.setattr(pacing.time, "sleep", lambda seconds: sleeps.append(seconds))
    monkeypatch.setattr(pacing.random, "uniform", lambda a, b: 0.0)
    pacing.reset_pacing()

    pacing.pace_host_sync("a.example", 1000.0)
    pacing.pace_host_sync("b.example", 1000.0)
    clock["t"] = 500.1
    pacing.pace_host_sync("a.example", 1000.0)
    pacing.pace_host_sync("b.example", 1000.0)
    assert len(sleeps) == 2

    sleeps.clear()
    pacing.reset_pacing("a.example")
    clock["t"] = 500.2
    pacing.pace_host_sync("a.example", 1000.0)  # cleared => no wait
    # b's earlier second call pushed its slot to 502.0, so it still enforces a floor.
    pacing.pace_host_sync("b.example", 1000.0)
    assert sleeps == [pytest.approx(1.8)]
