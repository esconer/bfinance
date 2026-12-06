"""Regression tests for bfinance v3 release audit fixes (P1-1..P1-7, P2-1..P2-5)."""

from __future__ import annotations

import asyncio
import math
from pathlib import Path
from unittest.mock import patch

import duckdb
import httpx
import numpy as np
import pandas as pd
import pytest

from bfinance import costs
from bfinance.analytics.options import (
    bs_greeks,
    bs_price,
    enrich_option_chain_greeks,
    implied_volatility,
)
from bfinance.cli import _scoped_lake_dir
from bfinance.config import configure, get_config
from bfinance.lake.client import LakeClient
from bfinance.mutual_fund import MutualFund
from bfinance.screener.query import EquityQuery, screen
from bfinance.sources.upstox import UpstoxClient
from bfinance.ticker import Ticker

# ---------------------------------------------------------------------------
# P1-1: UpstoxClient custom transport must not be closed prematurely
# ---------------------------------------------------------------------------


def test_p1_1_upstox_custom_transport_reusable_across_calls() -> None:
    """Custom transport passed to UpstoxClient stays open across multiple calls until aclose()."""

    class _TrackingTransport(httpx.AsyncBaseTransport):
        def __init__(self) -> None:
            self.calls = 0
            self.closed = False

        async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
            assert not self.closed, "Transport was prematurely closed!"
            self.calls += 1
            return httpx.Response(
                200,
                json={
                    "status": "success",
                    "data": {
                        "candles": [
                            ["2025-01-02T00:00:00+05:30", 100.0, 105.0, 99.0, 104.0, 1000, 0]
                        ]
                    },
                },
            )

        async def aclose(self) -> None:
            self.closed = True

    async def _run() -> None:
        transport = _TrackingTransport()
        client = UpstoxClient(
            transport=transport,
            min_request_interval_ms=0.0,
            max_retries=1,
        )
        df1 = await client.price_history_async(
            "RELIANCE", start="2025-01-01", end="2025-01-10", isin="INE002A01018"
        )
        assert not df1.empty
        assert not transport.closed

        df2 = await client.price_history_async(
            "RELIANCE", start="2025-01-01", end="2025-01-10", isin="INE002A01018"
        )
        assert not df2.empty
        assert transport.calls == 2
        assert not transport.closed

        await client.aclose()
        assert transport.closed

    asyncio.run(_run())


# ---------------------------------------------------------------------------
# P1-2: cfg.prefer_lake respected across Lake-first Ticker paths
# ---------------------------------------------------------------------------


def test_p1_2_prefer_lake_false_gates_lake_first_paths(tmp_path: Path) -> None:
    """When prefer_lake=False under policy='lake_first', Lake-first paths skip Lake."""
    prev = get_config()
    lake = LakeClient(lake_dir=tmp_path, lake_url="")
    try:
        configure(policy="lake_first", prefer_lake=False, lake_dir=str(tmp_path), lake_url="")
        t = Ticker("RELIANCE.NS", cache_ttl_hours=0)

        with patch("bfinance.lake.client.default_lake", side_effect=AssertionError("Lake must not be called")):
            assert t._lake_actions_frames() is None
            fin_df, blocked = t._lake_statement_frame("income", "yearly")
            assert fin_df.empty
            assert blocked is False
            assert t._resolve_renamed_symbol() is None
            assert t.options == ()
            chain = t.option_chain("2025-03-27", source="auto")
            assert chain.calls.empty and chain.puts.empty

        # Under policy='lake_only', Lake MUST still be consulted even if prefer_lake=False
        configure(policy="lake_only", prefer_lake=False, lake_dir=str(tmp_path), lake_url="")
        called = False

        def _fake_lake() -> LakeClient:
            nonlocal called
            called = True
            return lake

        with patch("bfinance.lake.client.default_lake", side_effect=_fake_lake):
            t._lake_statement_frame("income", "yearly")
        assert called is True
    finally:
        lake.close()
        configure(
            policy=prev.policy,
            lake_dir=prev.lake_dir,
            lake_url=prev.lake_url,
            token=prev.token,
            max_live_bhavcopy_days=prev.max_live_bhavcopy_days,
            prefer_lake=prev.prefer_lake,
            allow_unofficial=prev.allow_unofficial,
        )


# ---------------------------------------------------------------------------
# P1-3 & P1-4: MutualFund.ter NaT sorting + ISIN fallback via amfi_nav
# ---------------------------------------------------------------------------


def test_p1_3_mutual_fund_ter_nat_does_not_shadow_valid_dates(tmp_path: Path) -> None:
    """NaT as_of_date rows must sort first so valid dated TER rows win."""
    mf_dir = tmp_path / "mutual_funds"
    mf_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "scheme_code": ["119551", "119551", "119551"],
            "as_of_date": ["2025-01-31", "2025-03-31", None],
            "plan_type": ["Direct", "Direct", "Direct"],
            "regular_ter_pct": [1.50, 1.40, 9.99],
            "direct_ter_pct": [0.60, 0.50, 8.88],
        }
    ).to_parquet(mf_dir / "amfi_ter_map.parquet", index=False)

    lake = LakeClient(lake_dir=tmp_path, lake_url="")
    try:
        mf = MutualFund("119551", lake=lake)
        ter = mf.ter
        assert ter["direct_ter_pct"] == pytest.approx(0.50)
        assert ter["regular_ter_pct"] == pytest.approx(1.40)
    finally:
        lake.close()


def test_p1_4_mutual_fund_isin_fallback_via_amfi_nav(tmp_path: Path) -> None:
    """MutualFund('INF...') resolves scheme_code and NAV from amfi_nav when amfi_ter_map is absent."""
    mf_dir = tmp_path / "mutual_funds"
    mf_dir.mkdir(parents=True, exist_ok=True)
    pd.DataFrame(
        {
            "Date": ["2025-01-02", "2025-01-03"],
            "SchemeCode": ["119551", "119551"],
            "SchemeName": ["Test Equity Direct Growth", "Test Equity Direct Growth"],
            "ISIN_Growth": ["INF090I01239", "INF090I01239"],
            "ISIN_Div_Reinvestment": ["INF090I01247", "INF090I01247"],
            "NetAssetValue": [101.25, 102.50],
        }
    ).to_parquet(mf_dir / "amfi_nav_2025.parquet", index=False)

    lake = LakeClient(lake_dir=tmp_path, lake_url="")
    try:
        # Both Growth ISIN and Div Reinvestment ISIN resolve cleanly without amfi_ter_map
        mf_growth = MutualFund("INF090I01239", lake=lake)
        assert mf_growth.scheme_code == "119551"
        nav = mf_growth.nav_history(start="2025-01-01", end="2025-01-31")
        assert len(nav) == 2
        assert float(nav["NetAssetValue"].iloc[-1]) == pytest.approx(102.50)

        mf_idcw = MutualFund("INF090I01247", lake=lake)
        assert mf_idcw.scheme_code == "119551"
        nav2 = lake.mutual_fund("INF090I01247", start="2025-01-01", end="2025-01-31")
        assert len(nav2) == 2
    finally:
        lake.close()


# ---------------------------------------------------------------------------
# P1-5: Options analytics bool rejection, OverflowError, unconverged IV
# ---------------------------------------------------------------------------


def test_p1_5_options_bool_overflow_and_unconverged_iv() -> None:
    """Reject booleans, catch OverflowError cleanly, and reject unconverged IV midpoints."""
    # Bool inputs must yield NaN
    assert math.isnan(bs_price(True, True, True))
    assert math.isnan(bs_price(100.0, 100.0, 0.5, risk_free_rate=False))
    assert math.isnan(bs_price(np.bool_(True), 100.0, 0.5))
    g_bool = bs_greeks(True, 100.0, 0.5)
    assert all(math.isnan(v) for v in g_bool.values())
    assert math.isnan(implied_volatility(True, 100.0, 100.0, 0.5))

    # Extreme rates causing math.exp(-r * t) overflow must return NaN cleanly
    assert math.isnan(bs_price(100.0, 100.0, 1.0, risk_free_rate=-1000.0, volatility=0.2))
    g_ovf = bs_greeks(100.0, 100.0, 1.0, risk_free_rate=-1000.0, volatility=0.2)
    assert all(math.isnan(v) for v in g_ovf.values())
    assert math.isnan(implied_volatility(10.0, 100.0, 100.0, 1.0, risk_free_rate=-1000.0))

    # Unconverged solver after max_iter=1 must return NaN instead of inaccurate midpoint
    true_px = bs_price(2500.0, 2600.0, 0.25, 0.065, 0.35, "call")
    unconverged = implied_volatility(true_px, 2500.0, 2600.0, 0.25, 0.065, "call", max_iter=1)
    assert math.isnan(unconverged)


# ---------------------------------------------------------------------------
# P1-6: Historical option_chain_yfinance trade_date & Ticker.option_chain spot
# ---------------------------------------------------------------------------


def test_p1_6_historical_option_chain_trade_date_and_spot_requirement(tmp_path: Path) -> None:
    """LakeClient.option_chain_yfinance propagates bfinance_trade_date; with_greeks requires/infers spot."""
    deriv_dir = tmp_path / "derivatives"
    deriv_dir.mkdir(parents=True, exist_ok=True)

    # Historical 2024 option chain (expiry well before today)
    trade_dt = "2024-06-01"
    expiry_dt = "2024-06-27"
    t_yr = 26.0 / 365.0
    spot_val = 2500.0
    call_px = bs_price(spot_val, 2500.0, t_yr, 0.065, 0.22, "call")
    put_px = bs_price(spot_val, 2500.0, t_yr, 0.065, 0.22, "put")

    pd.DataFrame(
        {
            "Date": [trade_dt, trade_dt],
            "Symbol": ["RELIANCE", "RELIANCE"],
            "ExpiryDate": [expiry_dt, expiry_dt],
            "OptionType": ["CE", "PE"],
            "StrikePrice": [2500.0, 2500.0],
            "Close": [call_px, put_px],
            "Volume": [1000, 1000],
            "OpenInterest": [5000, 5000],
        }
    ).to_parquet(deriv_dir / "nse_fo_2024.parquet", index=False)

    lake = LakeClient(lake_dir=tmp_path, lake_url="")
    try:
        chain = lake.option_chain_yfinance("RELIANCE", expiry=expiry_dt)
        assert chain.calls.attrs.get("bfinance_trade_date") == trade_dt
        assert chain.puts.attrs.get("bfinance_trade_date") == trade_dt

        # Enrich WITHOUT passing time_to_expiry or as_of — uses bfinance_trade_date!
        enriched = enrich_option_chain_greeks(chain.calls, spot=spot_val, option_type="call")
        assert enriched["impliedVolatility"].iloc[0] == pytest.approx(0.22, abs=1e-4)
        assert 0.45 < enriched["delta"].iloc[0] < 0.60

        # Ticker.option_chain(with_greeks=True) without spot raises ValueError when fast_info unavailable
        with (
            patch("bfinance.lake.client.default_lake", return_value=lake),
            patch.object(Ticker, "fast_info", new_callable=lambda: property(lambda self: {})),
        ):
            t = Ticker("RELIANCE.NS", cache_ttl_hours=0)
            with pytest.raises(ValueError, match="spot is required when with_greeks=True"):
                t.option_chain(expiry_dt, with_greeks=True)

            # When fast_info provides last_price, spot is inferred automatically
            with patch.object(
                Ticker,
                "fast_info",
                new_callable=lambda: property(lambda self: {"last_price": spot_val}),
            ):
                inferred = t.option_chain(expiry_dt, with_greeks=True)
                assert inferred.calls["impliedVolatility"].iloc[0] == pytest.approx(0.22, abs=1e-4)
    finally:
        lake.close()


# ---------------------------------------------------------------------------
# P1-7: EquityQuery date/string parity, is-in NULL handling, BinderException
# ---------------------------------------------------------------------------


def test_p1_7_equity_query_parity_and_binder_exception(tmp_path: Path) -> None:
    """ISO date comparisons and is-in NULL filtering match DuckDB; BinderException is not swallowed."""
    df = pd.DataFrame(
        {
            "Symbol": ["TCS", "INFY", "WIPRO", "HCLTECH"],
            "Date": ["2025-01-15", "2025-02-10", "2025-03-01", None],
            "Sector": ["IT", "IT", None, "Finance"],
            "PE": [28.0, 24.0, 20.0, 15.0],
        }
    )

    # ISO date comparison works in evaluate_df without TypeError
    q_date = EquityQuery("gt", ["Date", "2025-02-01"])
    res_df = screen(q_date, df=df)
    assert list(res_df["Symbol"]) == ["INFY", "WIPRO"]

    q_btwn = EquityQuery("btwn", ["Date", "2025-01-15", "2025-02-15"])
    res_btwn = screen(q_btwn, df=df)
    assert list(res_btwn["Symbol"]) == ["TCS", "INFY"]

    # is-in with None must NOT match None/NaN rows (matches DuckDB SQL 3-valued logic)
    q_in = EquityQuery("is-in", ["Sector", "IT", None])
    res_in = screen(q_in, df=df)
    assert list(res_in["Symbol"]) == ["TCS", "INFY"]

    # Verify exact DuckDB parity + BinderException propagation on existing view
    snap_dir = tmp_path / "snapshots"
    snap_dir.mkdir(parents=True, exist_ok=True)
    df.to_parquet(snap_dir / "market_screener_latest.parquet", index=False)

    lake = LakeClient(lake_dir=tmp_path, lake_url="")
    try:
        duck_date = screen(q_date, table="screener", lake=lake)
        assert list(duck_date["Symbol"]) == list(res_df["Symbol"])

        duck_in = screen(q_in, table="screener", lake=lake)
        assert list(duck_in["Symbol"]) == list(res_in["Symbol"])

        # Invalid column on an existing view must raise DuckDB BinderException
        q_bad = EquityQuery("gt", ["NonExistentColumn", 10])
        with pytest.raises(duckdb.BinderException):
            screen(q_bad, table="screener", lake=lake)
    finally:
        lake.close()


# ---------------------------------------------------------------------------
# P2-1, P2-3, P2-4, P2-5: NumPy scalars in quote_leg, yield curve, views, CLI
# ---------------------------------------------------------------------------


def test_p2_1_quote_leg_accepts_numpy_scalars() -> None:
    """costs.quote_leg accepts np.int64/np.float64 and rejects bool/np.bool_."""
    leg = costs.quote_leg(
        costs.DELIVERY_BUY,
        trade_date="2026-04-01",
        amount=np.int64(100_000),
        brokerage_pct=np.float64(0.0005),
    )
    assert leg.amount == pytest.approx(100_000.0)
    assert leg.total_rupees > 0.0

    opt_leg = costs.quote_leg(
        costs.OPTION_SALE,
        trade_date="2026-04-01",
        amount=np.float64(500_000.0),
        premium=np.float32(25_000.0),
    )
    assert opt_leg.exchange_base == pytest.approx(25_000.0)
    assert opt_leg.total_rupees > 0.0

    with pytest.raises(ValueError):
        costs.quote_leg(costs.DELIVERY_BUY, trade_date="2026-04-01", amount=True)  # type: ignore[arg-type]
    with pytest.raises(ValueError):
        costs.quote_leg(costs.DELIVERY_BUY, trade_date="2026-04-01", amount=np.bool_(True))  # type: ignore[arg-type]


def test_p2_3_and_p2_5_sovereign_yield_curve_as_of_date_and_duckdb_views(tmp_path: Path) -> None:
    """sovereign_yield_curve handles as_of_date; _ensure_duck registers fo_mwpl and rbi_wss_macro."""
    (tmp_path / "macro").mkdir(parents=True, exist_ok=True)
    (tmp_path / "derivatives").mkdir(parents=True, exist_ok=True)

    pd.DataFrame(
        {
            "as_of_date": ["2025-01-15", "2025-02-15"],
            "tenor": ["10Y", "10Y"],
            "yield_pct": [6.75, 6.70],
        }
    ).to_parquet(tmp_path / "macro" / "sovereign_yield_curve.parquet", index=False)

    pd.DataFrame({"Symbol": ["RELIANCE"], "MWPL": [1000000]}).to_parquet(
        tmp_path / "derivatives" / "fo_mwpl.parquet", index=False
    )
    pd.DataFrame({"as_of_date": ["2025-02-14"], "metric": ["FX_RESERVES"], "value": [640.5]}).to_parquet(
        tmp_path / "macro" / "rbi_wss_macro.parquet", index=False
    )

    lake = LakeClient(lake_dir=tmp_path, lake_url="")
    try:
        yc = lake.sovereign_yield_curve(as_of="2025-01-31")
        assert len(yc) == 1
        assert float(yc["yield_pct"].iloc[0]) == pytest.approx(6.75)

        mwpl = lake.sql("SELECT * FROM fo_mwpl")
        assert len(mwpl) == 1
        assert mwpl["Symbol"].iloc[0] == "RELIANCE"

        wss = lake.sql("SELECT * FROM rbi_wss_macro")
        assert len(wss) == 1
        assert wss["metric"].iloc[0] == "FX_RESERVES"
    finally:
        lake.close()


def test_p2_4_cli_scoped_lake_dir_restores_token_and_bhavcopy_days(tmp_path: Path) -> None:
    """_scoped_lake_dir restores token and max_live_bhavcopy_days on exit."""
    prev = get_config()
    try:
        configure(token="secret-tok-123", max_live_bhavcopy_days=42)
        with _scoped_lake_dir(str(tmp_path)):
            assert get_config().lake_dir == tmp_path
        after = get_config()
        assert after.token == "secret-tok-123"
        assert after.max_live_bhavcopy_days == 42
    finally:
        configure(
            policy=prev.policy,
            lake_dir=prev.lake_dir,
            lake_url=prev.lake_url,
            token=prev.token,
            max_live_bhavcopy_days=prev.max_live_bhavcopy_days,
            prefer_lake=prev.prefer_lake,
            allow_unofficial=prev.allow_unofficial,
        )


def test_p3_p1_1_infer_side_from_contract_avoids_ce_symbol_collision() -> None:
    """Contract side inference must not misclassify RELIANCE/CEAT/CESC/FORCEMOT puts as calls."""
    from bfinance.analytics.options import _infer_side_from_contract

    assert _infer_side_from_contract("RELIANCE20260430PE2500") == "put"
    assert _infer_side_from_contract("RELIANCE26APR2500PE") == "put"
    assert _infer_side_from_contract("CEAT26APR2500PE") == "put"
    assert _infer_side_from_contract("CESC26APR1800PE") == "put"
    assert _infer_side_from_contract("FORCEMOT26APR8000PE") == "put"
    assert _infer_side_from_contract("AAPL260430P00150000") == "put"

    assert _infer_side_from_contract("RELIANCE20260430CE2500") == "call"
    assert _infer_side_from_contract("CEAT26APR2500CE") == "call"
    assert _infer_side_from_contract("PETRONET26APR300CE") == "call"
    assert _infer_side_from_contract("AAPL260430C00150000") == "call"
    assert _infer_side_from_contract("RELIANCE") is None
    assert _infer_side_from_contract("CEAT") is None

    spot, strike, t_yr, rate, vol = 2500.0, 2500.0, 30.0 / 365.0, 0.065, 0.25
    df = pd.DataFrame(
        {
            "contractSymbol": ["RELIANCE20260430CE2500", "RELIANCE20260430PE2500"],
            "strike": [strike, strike],
            "lastPrice": [
                bs_price(spot, strike, t_yr, rate, vol, "call"),
                bs_price(spot, strike, t_yr, rate, vol, "put"),
            ],
        }
    )
    enriched = enrich_option_chain_greeks(df, spot=spot, time_to_expiry=t_yr, risk_free_rate=rate)
    assert enriched["impliedVolatility"].iloc[0] == pytest.approx(vol, abs=1e-4)
    assert enriched["impliedVolatility"].iloc[1] == pytest.approx(vol, abs=1e-4)
    assert 0.45 < enriched["delta"].iloc[0] < 0.60
    assert -0.55 < enriched["delta"].iloc[1] < -0.40


def test_p3_p1_2_allow_unofficial_false_blocks_smartoptions_and_ohlcv_unofficial(tmp_path: Path) -> None:
    """allow_unofficial=False blocks SmartOptions and OHLCVEngine unofficial fallbacks."""
    from unittest.mock import AsyncMock, MagicMock

    from bfinance.config import policy
    from bfinance.market.ohlcv import OHLCVEngine, RealOHLCUnavailableError
    from bfinance.utils.exceptions import UpstreamServiceError

    empty_lake = LakeClient(lake_dir=tmp_path / "empty", lake_url="")
    mock_screener = MagicMock()
    mock_screener.get_chart_timeseries = AsyncMock(side_effect=AssertionError("must not call screener"))
    mock_screener.get_company_profile = AsyncMock(side_effect=AssertionError("must not call screener"))

    try:
        with policy("lake_first", allow_unofficial=False), patch("bfinance.lake.client.default_lake", return_value=empty_lake):
            t = Ticker("RELIANCE.NS", cache_ttl_hours=0, trendlyne_sections=True, screener_client=mock_screener)
            with pytest.raises(UpstreamServiceError, match="allow_unofficial=False"):
                t.option_chain("2026-04-30", source="smartoptions")

            eng = OHLCVEngine(mock_screener)
            with pytest.raises(UpstreamServiceError, match="allow_unofficial=False"):
                asyncio.run(
                    eng.fetch_history(
                        "RELIANCE",
                        ohlc="synthetic",
                        auto_adjust=False,
                        actions=False,
                        raise_errors=True,
                    )
                )
            assert asyncio.run(eng._load_profile("RELIANCE")) is None

            with pytest.raises(RealOHLCUnavailableError, match="allow_unofficial=False"):
                asyncio.run(
                    eng._fetch_cascade_bars(
                        "RELIANCE",
                        "RELIANCE",
                        "2026-01-01",
                        "2026-01-10",
                        10,
                        ("trendlyne-ohlc", "marketlens-close"),
                        None,
                    )
                )
        mock_screener.get_chart_timeseries.assert_not_called()
        mock_screener.get_company_profile.assert_not_called()
    finally:
        empty_lake.close()


def test_p3_p1_3_equity_query_temporal_eq_isin_and_tz_aware_parity() -> None:
    """EquityQuery handles ISO date strings in eq/is-in and tz-aware datetime64 columns."""
    from datetime import date as _date

    df_dt = pd.DataFrame(
        {
            "Symbol": ["A", "B", "C"],
            "Date": pd.to_datetime(["2026-03-30", "2026-03-31", "2026-04-01"]),
        }
    )
    assert list(screen(EquityQuery("eq", ["Date", "2026-03-31"]), df=df_dt)["Symbol"]) == ["B"]
    assert list(screen(EquityQuery("is-in", ["Date", ["2026-03-30", "2026-04-01"]]), df=df_dt)["Symbol"]) == ["A", "C"]

    df_obj = pd.DataFrame(
        {
            "Symbol": ["A", "B", "C"],
            "Date": [_date(2026, 3, 30), _date(2026, 3, 31), _date(2026, 4, 1)],
        }
    )
    assert list(screen(EquityQuery("eq", ["Date", "2026-03-31"]), df=df_obj)["Symbol"]) == ["B"]
    assert list(screen(EquityQuery("is-in", ["Date", ["2026-03-30", "2026-04-01"]]), df=df_obj)["Symbol"]) == ["A", "C"]

    df_tz = pd.DataFrame(
        {
            "Symbol": ["A", "B", "C"],
            "Date": pd.DatetimeIndex(["2026-03-30", "2026-03-31", "2026-04-01"], tz="Asia/Kolkata"),
        }
    )
    assert list(screen(EquityQuery("gt", ["Date", "2026-03-30"]), df=df_tz)["Symbol"]) == ["B", "C"]
    assert list(screen(EquityQuery("eq", ["Date", "2026-03-31"]), df=df_tz)["Symbol"]) == ["B"]


def test_p3_p2_empty_option_chain_with_greeks_skips_fast_info(tmp_path: Path) -> None:
    """Empty option_chain(with_greeks=True, spot=None) returns empty chain without hitting fast_info."""
    empty_lake = LakeClient(lake_dir=tmp_path / "empty", lake_url="")
    try:
        with (
            patch("bfinance.lake.client.default_lake", return_value=empty_lake),
            patch.object(
                Ticker,
                "fast_info",
                new_callable=lambda: property(lambda self: (_ for _ in ()).throw(AssertionError("fast_info called!"))),
            ),
        ):
            t = Ticker("SMALLCAP.NS", cache_ttl_hours=0)
            chain = t.option_chain("2026-04-30", with_greeks=True)
            assert chain.calls.empty and chain.puts.empty
            for col in ("impliedVolatility", "delta", "gamma", "vega", "theta", "rho"):
                assert col in chain.calls.columns
                assert col in chain.puts.columns
    finally:
        empty_lake.close()
