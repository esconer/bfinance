"""
Wave 9 offline verification suite for W9-BF-PARITY-CI:
  1. Ticker.options lake-backed F&O / IV surface expiry listing & fail-closed non-F&O handling
  2. Pure-Python Black-Scholes Greeks & IV solver + OptionChain.with_greeks()
  3. Composable yfinance-style EquityQuery screener (DuckDB parameterized SQL + DataFrame fallback)
  4. Async Ticker wrappers (info_async, financials_async, actions_async, option_chain_async)
"""

from __future__ import annotations

import asyncio
import math
from pathlib import Path
from unittest.mock import PropertyMock, patch

import numpy as np
import pandas as pd
import pytest

from bfinance.analytics.options import (
    bs_greeks,
    bs_price,
    enrich_option_chain_greeks,
    implied_volatility,
)
from bfinance.lake.client import LakeClient
from bfinance.models.options import OptionChain
from bfinance.screener import EquityQuery, screen
from bfinance.ticker import Ticker


def _build_w9_lake(root: Path) -> Path:
    """Create a minimal deterministic local Parquet lake for Wave 9 tests."""
    (root / "derivatives").mkdir(parents=True, exist_ok=True)
    (root / "snapshots").mkdir(parents=True, exist_ok=True)
    (root / "fundamentals").mkdir(parents=True, exist_ok=True)
    (root / "equities").mkdir(parents=True, exist_ok=True)
    (root / "universe").mkdir(parents=True, exist_ok=True)

    # 1. F&O EOD contracts for RELIANCE (2 expiries, calls & puts)
    # Use synthetic BS prices for spot=2500, r=0.065, T=30/365, sigma=0.25 so Greeks/IV roundtrip cleanly
    spot = 2500.0
    r = 0.065
    t_yr = 30.0 / 365.0
    sigma = 0.25
    c2400 = bs_price(spot, 2400.0, t_yr, r, sigma, "call")
    c2500 = bs_price(spot, 2500.0, t_yr, r, sigma, "call")
    p2500 = bs_price(spot, 2500.0, t_yr, r, sigma, "put")
    p2600 = bs_price(spot, 2600.0, t_yr, r, sigma, "put")

    pd.DataFrame(
        {
            "Date": pd.to_datetime(["2026-03-31"] * 5),
            "Symbol": ["RELIANCE"] * 5,
            "InstrumentType": ["OPTSTK"] * 5,
            "ExpiryDate": pd.to_datetime(
                ["2026-04-30", "2026-04-30", "2026-04-30", "2026-04-30", "2026-05-28"]
            ),
            "StrikePrice": [2400.0, 2500.0, 2500.0, 2600.0, 2500.0],
            "OptionType": ["CE", "CE", "PE", "PE", "CE"],
            "Close": [c2400, c2500, p2500, p2600, c2500 * 1.3],
            "Volume": [1200, 4500, 3800, 950, 600],
            "OpenInterest": [50000, 120000, 110000, 42000, 15000],
            "UnderlyingPrice": [spot] * 5,
        }
    ).to_parquet(root / "derivatives" / "nse_fo_2026.parquet", index=False)

    # 2. IV surface with expiry column for INFY (present in iv_surface only, not in fo_eod)
    pd.DataFrame(
        {
            "date": pd.to_datetime(["2026-03-31", "2026-03-31"]),
            "symbol": ["INFY", "INFY"],
            "expiry": ["2026-04-30", "2026-05-28"],
            "atm_iv": [21.5, 22.8],
            "skew_25d": [1.9, 2.0],
            "pcr_oi": [0.95, 0.88],
            "max_pain_strike": [1550.0, 1560.0],
        }
    ).to_parquet(root / "derivatives" / "iv_surface_2026.parquet", index=False)

    # 3. Screener snapshot
    pd.DataFrame(
        {
            "Symbol": ["RELIANCE", "TCS", "INFY", "HDFCBANK", "ITC", "MICROCAP"],
            "CompanyName": [
                "Reliance Industries",
                "Tata Consultancy Services",
                "Infosys",
                "HDFC Bank",
                "ITC",
                "Tiny Co",
            ],
            "Sector": ["Energy", "IT", "IT", "Banking", "FMCG", "Industrial"],
            "MarketCap_Cr": [1750000.0, 1400000.0, 650000.0, 1250000.0, 520000.0, 120.0],
            "PE": [24.5, 29.0, 22.0, 18.5, 26.0, 85.0],
            "ROCE_%": [10.2, 62.5, 41.0, 15.8, 36.4, 4.1],
            "ROE_%": [9.5, 51.0, 32.0, 16.5, 28.0, 2.5],
            "Close": [2500.0, 3900.0, 1550.0, 1650.0, 420.0, 18.0],
        }
    ).to_parquet(root / "snapshots" / "market_screener_latest.parquet", index=False)

    # 4. Security master (universe)
    pd.DataFrame(
        {
            "symbol": ["RELIANCE", "TCS", "INFY", "HDFCBANK", "ITC", "MICROCAP"],
            "company_name": [
                "Reliance Industries",
                "Tata Consultancy Services",
                "Infosys",
                "HDFC Bank",
                "ITC",
                "Tiny Co",
            ],
            "series": ["EQ", "EQ", "EQ", "EQ", "EQ", "SM"],
            "isin": [
                "INE002A01018",
                "INE467B01029",
                "INE009A01021",
                "INE040A01034",
                "INE154A01025",
                "INE999Z01019",
            ],
        }
    ).to_parquet(root / "universe" / "security_master_unified.parquet", index=False)

    # 5. Prices (equities_nse)
    pd.DataFrame(
        {
            "Date": pd.to_datetime(["2026-03-31", "2026-03-31", "2026-03-31"]),
            "Symbol": ["RELIANCE", "TCS", "INFY"],
            "Close": [2500.0, 3900.0, 1550.0],
            "Volume": [8500000, 2100000, 5400000],
        }
    ).to_parquet(root / "equities" / "nse_cm_2026.parquet", index=False)

    # 6. Fundamentals (financials)
    pd.DataFrame(
        {
            "Symbol": ["RELIANCE", "TCS", "INFY"],
            "Revenue_Cr": [920000.0, 255000.0, 165000.0],
            "PAT_Cr": [74000.0, 48000.0, 27000.0],
        }
    ).to_parquet(root / "fundamentals" / "xbrl_financials.parquet", index=False)

    return root


# ---------------------------------------------------------------------------
# 1. Ticker.options lake-backed F&O & IV surface + non-F&O fail-closed
# ---------------------------------------------------------------------------


def test_ticker_options_lake_fo_and_iv_surface_and_non_fo_empty(tmp_path: Path) -> None:
    lake = LakeClient(lake_dir=_build_w9_lake(tmp_path), lake_url="")
    try:
        with patch("bfinance.lake.client.default_lake", return_value=lake):
            # F&O symbol present in fo_eod
            rel = Ticker("RELIANCE.NS", cache_ttl_hours=0)
            assert rel.options == ("2026-04-30", "2026-05-28")

            # Symbol present in iv_surface with expiry column
            infy = Ticker("INFY.NS", cache_ttl_hours=0)
            assert infy.options == ("2026-04-30", "2026-05-28")

            # Non-F&O symbol must fail closed to empty tuple (never fabricated)
            non_fo = Ticker("MICROCAP.NS", cache_ttl_hours=0)
            assert non_fo.options == ()
    finally:
        lake.close()


# ---------------------------------------------------------------------------
# 2. Pure-Python Black-Scholes Greeks & IV solver
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("spot", "strike", "t_yr", "rate", "vol", "opt_type", "div_yield"),
    [
        (2500.0, 2500.0, 30 / 365, 0.065, 0.22, "call", 0.0),
        (2500.0, 2500.0, 30 / 365, 0.065, 0.22, "put", 0.0),
        (2500.0, 2300.0, 60 / 365, 0.065, 0.35, "call", 0.01),
        (2500.0, 2700.0, 60 / 365, 0.065, 0.18, "put", 0.01),
        (24000.0, 24500.0, 7 / 365, 0.065, 0.14, "call", 0.0),
        (24000.0, 23500.0, 90 / 365, 0.065, 0.45, "put", 0.015),
    ],
)
def test_bs_iv_roundtrip_accuracy(
    spot: float,
    strike: float,
    t_yr: float,
    rate: float,
    vol: float,
    opt_type: str,
    div_yield: float,
) -> None:
    price = bs_price(spot, strike, t_yr, rate, vol, opt_type, dividend_yield=div_yield)
    assert math.isfinite(price)
    assert price > 0.0

    solved_iv = implied_volatility(
        price, spot, strike, t_yr, rate, opt_type, dividend_yield=div_yield
    )
    assert math.isfinite(solved_iv)
    assert abs(solved_iv - vol) < 1e-4


def test_bs_put_call_parity_and_greeks() -> None:
    s, k, t, r, q, sigma = 2500.0, 2550.0, 45 / 365, 0.065, 0.01, 0.28
    call_g = bs_greeks(s, k, t, r, sigma, "call", dividend_yield=q)
    put_g = bs_greeks(s, k, t, r, sigma, "put", dividend_yield=q)

    # Put-Call Parity: C - P = S*exp(-qT) - K*exp(-rT)
    rhs = s * math.exp(-q * t) - k * math.exp(-r * t)
    assert call_g["price"] - put_g["price"] == pytest.approx(rhs, abs=1e-8)

    # Delta parity: delta_C - delta_P = exp(-qT)
    assert call_g["delta"] - put_g["delta"] == pytest.approx(math.exp(-q * t), abs=1e-8)
    # Gamma and Vega equality
    assert call_g["gamma"] == pytest.approx(put_g["gamma"], abs=1e-10)
    assert call_g["vega"] == pytest.approx(put_g["vega"], abs=1e-10)
    assert 0.0 < call_g["delta"] < 1.0
    assert -1.0 < put_g["delta"] < 0.0
    assert call_g["gamma"] > 0.0
    assert call_g["vega"] > 0.0


def test_bs_degenerate_and_expired_inputs_return_nan() -> None:
    # Expired (T <= 0)
    assert math.isnan(bs_price(2500.0, 2500.0, 0.0, 0.065, 0.2, "call"))
    assert math.isnan(bs_price(2500.0, 2500.0, -0.1, 0.065, 0.2, "put"))
    # Negative / zero spot or strike
    assert math.isnan(bs_price(-100.0, 2500.0, 0.1, 0.065, 0.2, "call"))
    assert math.isnan(bs_price(2500.0, 0.0, 0.1, 0.065, 0.2, "call"))
    # Negative volatility / invalid side
    assert math.isnan(bs_price(2500.0, 2500.0, 0.1, 0.065, -0.2, "call"))
    assert math.isnan(bs_price(2500.0, 2500.0, 0.1, 0.065, 0.2, "straddle"))

    bad_greeks = bs_greeks(-10.0, 2500.0, 0.0, 0.065, 0.2, "call")
    assert all(math.isnan(v) for v in bad_greeks.values())

    # IV guards: expired, negative spot, below intrinsic, above upper bound
    assert math.isnan(implied_volatility(50.0, 2500.0, 2500.0, 0.0, 0.065, "call"))
    assert math.isnan(implied_volatility(50.0, -2500.0, 2500.0, 0.1, 0.065, "call"))
    assert math.isnan(implied_volatility(10.0, 2500.0, 2000.0, 0.1, 0.065, "call"))  # below intrinsic
    assert math.isnan(implied_volatility(3000.0, 2500.0, 2500.0, 0.1, 0.065, "call"))  # above spot


def test_enrich_option_chain_greeks_and_option_chain_helper(tmp_path: Path) -> None:
    lake = LakeClient(lake_dir=_build_w9_lake(tmp_path), lake_url="")
    try:
        with patch("bfinance.lake.client.default_lake", return_value=lake):
            t = Ticker("RELIANCE.NS", cache_ttl_hours=0)
            chain = t.option_chain("2026-04-30")
            assert isinstance(chain, OptionChain)
            assert len(chain.calls) == 2
            assert len(chain.puts) == 2

            enriched = chain.with_greeks(
                spot=2500.0,
                risk_free_rate=0.065,
                time_to_expiry=30.0 / 365.0,
            )
            for col in ("impliedVolatility", "delta", "gamma", "vega", "theta", "rho"):
                assert col in enriched.calls.columns
                assert col in enriched.puts.columns

            assert enriched.calls["impliedVolatility"].iloc[1] == pytest.approx(0.25, abs=1e-4)
            assert enriched.puts["impliedVolatility"].iloc[0] == pytest.approx(0.25, abs=1e-4)
            assert 0.45 < enriched.calls["delta"].iloc[1] < 0.60
            assert -0.55 < enriched.puts["delta"].iloc[0] < -0.40

            # Also verify Ticker.option_chain(..., with_greeks=True, spot=...)
            direct = t.option_chain(
                "2026-04-30",
                with_greeks=True,
                spot=2500.0,
                risk_free_rate=0.065,
                time_to_expiry=30.0 / 365.0,
            )
            assert direct.calls["impliedVolatility"].iloc[0] == pytest.approx(0.25, abs=1e-4)

            # Degenerate negative spot never crashes; yields NaN
            bad = enrich_option_chain_greeks(chain.calls, spot=-100.0, time_to_expiry=0.1, option_type="call")
            assert bad["delta"].isna().all()
            assert bad["impliedVolatility"].isna().all()

            # Empty DataFrame never crashes
            empty_res = enrich_option_chain_greeks(pd.DataFrame(), spot=2500.0, time_to_expiry=0.1)
            assert empty_res.empty
            assert "delta" in empty_res.columns
    finally:
        lake.close()


# ---------------------------------------------------------------------------
# 3. Composable EquityQuery Screener (DuckDB SQL + injection guards + DataFrame)
# ---------------------------------------------------------------------------


def test_equity_query_sql_compilation_and_injection_rejection() -> None:
    q = EquityQuery(
        "and",
        [
            EquityQuery("gt", ["MarketCap_Cr", 500000]),
            EquityQuery("lt", ["PE", 30]),
            EquityQuery(
                "or",
                [
                    EquityQuery("btwn", ["ROCE_%", 30, 70]),
                    EquityQuery("is-in", ["Sector", "Banking", "Energy"]),
                ],
            ),
        ],
    )
    sql, params = q.to_sql()
    assert '"MarketCap_Cr" > ?' in sql
    assert '"PE" < ?' in sql
    assert '"ROCE_%" BETWEEN ? AND ?' in sql
    assert '"Sector" IN (?, ?)' in sql
    assert params == [500000, 30, 30, 70, "Banking", "Energy"]
    assert q.to_dict()["operator"] == "and"

    # SQL injection attempts on field names must be rejected
    for bad_field in (
        "PE; DROP TABLE screener; --",
        "PE OR 1=1",
        'PE" OR "1"="1',
        "123bad",
        "",
        "PE/*comment*/",
    ):
        with pytest.raises(ValueError, match="Invalid screener field name"):
            EquityQuery("gt", [bad_field, 10])

    # Unknown operator rejected
    with pytest.raises(ValueError, match="Unsupported operator"):
        EquityQuery("like", ["Symbol", "%REL%"])

    # Invalid table name rejected
    with pytest.raises(ValueError, match="Unsupported table"):
        screen(EquityQuery("gt", ["PE", 10]), table="screener; DROP TABLE screener")


def test_equity_query_duckdb_lake_and_dataframe_fallback(tmp_path: Path) -> None:
    lake = LakeClient(lake_dir=_build_w9_lake(tmp_path), lake_url="")
    try:
        # DuckDB execution over screener view
        q = EquityQuery(
            "and",
            [
                EquityQuery("gt", ["MarketCap_Cr", 500000]),
                EquityQuery("btwn", ["PE", 15, 29]),
                EquityQuery("is-in", ["Sector", "IT", "Banking", "FMCG"]),
            ],
        )
        res = screen(q, table="screener", lake=lake, sort_by="ROCE_%", ascending=False)
        assert list(res["Symbol"]) == ["TCS", "INFY", "ITC", "HDFCBANK"]
        assert res.attrs["bfinance_provenance"] == "bfinance_lake_equity_query"

        # Pagination (limit + offset)
        paged = screen(q, table="screener", lake=lake, sort_by="ROCE_%", ascending=False, limit=2, offset=1)
        assert list(paged["Symbol"]) == ["INFY", "ITC"]

        # Query against fundamentals & universe & prices views
        fund_res = screen(
            EquityQuery("gte", ["PAT_Cr", 40000]),
            table="fundamentals",
            lake=lake,
            sort_by="PAT_Cr",
        )
        assert list(fund_res["Symbol"]) == ["RELIANCE", "TCS"]

        univ_res = screen(
            EquityQuery("eq", ["series", "SM"]),
            table="universe",
            lake=lake,
        )
        assert list(univ_res["symbol"]) == ["MICROCAP"]

        px_res = screen(
            EquityQuery("gt", ["Volume", 5000000]),
            table="prices",
            lake=lake,
            sort_by="Volume",
        )
        assert list(px_res["Symbol"]) == ["RELIANCE", "INFY"]

        # In-memory DataFrame fallback (exact same query)
        full_df = lake.screener()
        df_res = screen(q, df=full_df, sort_by="ROCE_%", ascending=False)
        assert list(df_res["Symbol"]) == ["TCS", "INFY", "ITC", "HDFCBANK"]
        assert df_res.attrs["bfinance_provenance"] == "bfinance_screener_dataframe"

        # NaN safety in DataFrame fallback
        nan_df = full_df.copy()
        nan_df.loc[0, "PE"] = np.nan
        nan_res = screen(EquityQuery("lt", ["PE", 25]), df=nan_df)
        assert "RELIANCE" not in set(nan_res["Symbol"])
        assert set(nan_res["Symbol"]) == {"INFY", "HDFCBANK"}
    finally:
        lake.close()


# ---------------------------------------------------------------------------
# 4. Async Ticker Methods
# ---------------------------------------------------------------------------


def test_ticker_async_methods(tmp_path: Path) -> None:
    lake = LakeClient(lake_dir=_build_w9_lake(tmp_path), lake_url="")
    try:
        t = Ticker("RELIANCE.NS", cache_ttl_hours=0)
        fake_info = {"symbol": "RELIANCE.NS", "currentPrice": 2500.0}
        fake_fin = pd.DataFrame(
            {"2026-03-31": [920000.0, 74000.0]},
            index=["Total Revenue", "Net Income"],
        )
        fake_actions = pd.DataFrame(
            {"Dividends": [10.0], "Stock Splits": [0.0]},
            index=pd.DatetimeIndex(["2025-08-14"], name="Date"),
        )

        async def _run_all() -> tuple[dict, pd.DataFrame, pd.DataFrame, OptionChain]:
            return await asyncio.gather(
                t.info_async(),
                t.financials_async(),
                t.actions_async(),
                t.option_chain_async(
                    "2026-04-30",
                    with_greeks=True,
                    spot=2500.0,
                    time_to_expiry=30.0 / 365.0,
                ),
            )

        with (
            patch.object(Ticker, "info", new_callable=PropertyMock, return_value=fake_info),
            patch.object(Ticker, "get_income_stmt", return_value=fake_fin),
            patch.object(Ticker, "actions", new_callable=PropertyMock, return_value=fake_actions),
            patch("bfinance.lake.client.default_lake", return_value=lake),
        ):
            info_res, fin_res, act_res, chain_res = asyncio.run(_run_all())

        assert info_res == fake_info
        assert list(fin_res.index) == ["Total Revenue", "Net Income"]
        assert float(act_res["Dividends"].iloc[0]) == pytest.approx(10.0)
        assert isinstance(chain_res, OptionChain)
        assert len(chain_res.calls) == 2
        assert chain_res.calls["impliedVolatility"].iloc[1] == pytest.approx(0.25, abs=1e-4)
    finally:
        lake.close()
