"""Offline Phase 1 coverage: Upstox V3, public Ticker.profile, and bf.policy()."""

from __future__ import annotations

import asyncio

import httpx
import pandas as pd
import pytest

import bfinance
import bfinance.sources.upstox as upstox_mod
from bfinance.models.company import CompanyProfile
from bfinance.ticker import Ticker
from bfinance.utils import pacing
from bfinance.utils.exceptions import (
    RateLimitExceededError,
    TickerNotFoundError,
    UpstreamServiceError,
)

pytestmark = pytest.mark.lake_policy


@pytest.fixture(autouse=True)
def _clean_config(monkeypatch):
    for key in (
        "BFINANCE_LAKE_DIR",
        "BFINANCE_LAKE_URL",
        "BFINANCE_POLICY",
        "BFINANCE_LAKE_TOKEN",
        "UPSTOX_ACCESS_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    pacing.reset_pacing()
    bfinance.reset_config()
    yield
    bfinance.reset_config()
    pacing.reset_pacing()


@pytest.fixture
def no_pace(monkeypatch):
    async def _noop(url: str, min_interval_ms: float) -> None:
        return None

    monkeypatch.setattr(upstox_mod, "pace_host_async", _noop)


# ============================================================ (1) bf.policy()


def test_policy_context_manager_restores_on_exit_and_exception(tmp_path):
    bfinance.configure(lake_dir=tmp_path, policy="lake_only")
    assert bfinance.get_config().policy == "lake_only"

    with bfinance.policy("lake_first") as cfg:
        assert cfg.policy == "lake_first"
        assert bfinance.get_config().policy == "lake_first"
        with bfinance.policy("live_only") as inner:
            assert inner.policy == "live_only"
            assert bfinance.get_config().policy == "live_only"
        assert bfinance.get_config().policy == "lake_first"

    assert bfinance.get_config().policy == "lake_only"

    with pytest.raises(RuntimeError, match="boom"):
        with bfinance.policy("live_only"):
            assert bfinance.get_config().policy == "live_only"
            raise RuntimeError("boom")
    assert bfinance.get_config().policy == "lake_only"


def test_policy_context_manager_validation():
    with pytest.raises(ValueError, match="policy must be one of"):
        with bfinance.policy("bogus"):  # type: ignore[arg-type]
            pass

    bfinance.configure(lake_dir=None, lake_url=None, policy="live_only")
    with pytest.raises(ValueError, match="requires either lake_dir or lake_url"):
        with bfinance.policy("lake_only"):
            pass


def test_policy_context_manager_is_isolated_across_concurrent_async_tasks(tmp_path):
    bfinance.configure(lake_dir=tmp_path, policy="lake_only")

    async def _worker(mode: str, delay: float) -> tuple[str, str]:
        with bfinance.policy(mode):  # type: ignore[arg-type]
            before = bfinance.get_config().policy
            await asyncio.sleep(delay)
            after = bfinance.get_config().policy
            return before, after

    async def _run():
        return await asyncio.gather(
            _worker("lake_first", 0.03),
            _worker("live_only", 0.01),
            _worker("lake_only", 0.02),
        )

    results = asyncio.run(_run())
    assert results == [
        ("lake_first", "lake_first"),
        ("live_only", "live_only"),
        ("lake_only", "lake_only"),
    ]
    assert bfinance.get_config().policy == "lake_only"


# ============================================================ (2) Ticker.profile


def test_public_ticker_profile_respects_per_call_policy_override(tmp_path, monkeypatch):
    bfinance.configure(lake_dir=tmp_path, policy="lake_only")
    calls = []

    class StubScreener:
        async def get_company_profile(self, symbol: str, force_refresh: bool = False) -> CompanyProfile:
            calls.append((symbol, force_refresh))
            return CompanyProfile(symbol=symbol, company_id=42, name="Tata Consultancy Services")

    t = Ticker("TCS.NS", raise_errors=True)
    monkeypatch.setattr(t, "screener_client", StubScreener())

    # Under global lake_only, public .profile refuses live Screener HTTP
    with pytest.raises(UpstreamServiceError, match="lake_only"):
        _ = t.profile
    assert calls == []

    # Per-call override allows live Research/Dossier fetch in the same process
    with bfinance.policy("lake_first"):
        prof = t.profile
        assert prof.company_id == 42
        assert prof.name == "Tata Consultancy Services"
        # Cached on subsequent access
        assert t.profile.company_id == 42
        assert calls == [("TCS", False)]

        # Explicit force_refresh=True via get_profile()
        refreshed = t.get_profile(force_refresh=True)
        assert refreshed.company_id == 42
        assert calls == [("TCS", False), ("TCS", True)]

    # Global policy untouched
    assert bfinance.get_config().policy == "lake_only"


# ============================================================ (3) Upstox V3


def test_upstox_v3_url_token_demerger_flag_and_2000_floor(no_pace):
    seen_urls: list[str] = []
    seen_auth: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_urls.append(str(request.url))
        seen_auth.append(request.headers.get("Authorization"))
        win_start = str(request.url).rstrip("/").split("/")[-1]
        return httpx.Response(
            200,
            json={"status": "success", "data": {"candles": [[win_start, 10, 12, 9, 11, 500, 0]]}},
        )

    client = upstox_mod.UpstoxClient(
        token="secret-token",
        transport=httpx.MockTransport(handler),
    )
    df = client.price_history("TCS", start="1995-01-01", end="2005-12-31", isin="INE002A01018")
    assert len(seen_urls) == 1
    assert "/v3/historical-candle/" in seen_urls[0]
    assert "/days/1/2005-12-31/2000-01-01" in seen_urls[0]
    assert seen_auth == ["Bearer secret-token"]
    assert upstox_mod.PROVENANCE == "upstox_v3_historical"
    assert upstox_mod.DEMERGER_APPLIED is False
    assert df.attrs["bfinance_provenance"] == "upstox_v3_historical"
    assert df.attrs["demerger_applied"] is False
    assert list(df.index) == [pd.Timestamp("2000-01-01")]


def test_upstox_v3_strict_error_mapping(no_pace):
    # UDAPI100011 -> TickerNotFoundError immediately (no extra chunk calls)
    calls = 0

    def invalid_key(request: httpx.Request) -> httpx.Response:
        nonlocal calls
        calls += 1
        return httpx.Response(
            400,
            json={
                "status": "error",
                "errors": [{"errorCode": "UDAPI100011", "message": "Invalid Instrument key"}],
            },
        )

    client = upstox_mod.UpstoxClient(transport=httpx.MockTransport(invalid_key))
    with pytest.raises(TickerNotFoundError, match="UDAPI100011"):
        client.price_history("BAD", start="2005-01-01", end="2024-12-31", isin="INE000000000")
    assert calls == 1

    # Other HTTP 400 -> UpstreamServiceError (not silently swallowed)
    def generic_400(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            400,
            json={"status": "error", "errors": [{"errorCode": "UDAPI100999", "message": "Malformed date"}]},
        )

    client_400 = upstox_mod.UpstoxClient(transport=httpx.MockTransport(generic_400))
    with pytest.raises(UpstreamServiceError, match="UDAPI100999"):
        client_400.price_history("TCS", start="2024-01-01", end="2024-03-31", isin="INE002A01018")

    # HTTP 429 -> RateLimitExceededError
    client_429 = upstox_mod.UpstoxClient(
        transport=httpx.MockTransport(lambda req: httpx.Response(429, text="slow down"))
    )
    with pytest.raises(RateLimitExceededError, match="429"):
        client_429.price_history("TCS", start="2024-01-01", end="2024-03-31", isin="INE002A01018")


# ============================================================ (4) Plumbing & Polars/Arrow


def test_bindings_and_trendlyne_use_shared_run_async():
    from bfinance.sources import bindings
    from bfinance.trendlyne import client as tl_client
    from bfinance.utils.async_bridge import run_async

    assert bindings._run_async is run_async
    assert tl_client._run_async is run_async


def test_panel_return_type_validation(tmp_path):
    from bfinance.lake import LakeClient

    client = LakeClient(lake_dir=tmp_path)
    try:
        with pytest.raises(ValueError, match="return_type must be"):
            client.panel(["TCS"], return_type="csv")  # type: ignore[arg-type]
    finally:
        client.close()
