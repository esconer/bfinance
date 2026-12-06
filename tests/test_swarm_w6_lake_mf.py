"""Offline unit tests for Wave 6 LakeClient readers and first-class MutualFund class."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from bfinance.lake import (
    LakeClient,
)
from bfinance.lake import (
    cpi_inflation as lake_cpi_inflation,
)
from bfinance.lake import (
    fmv_2018 as lake_fmv_2018,
)
from bfinance.lake import (
    iv_surface as lake_iv_surface,
)
from bfinance.lake import (
    mf_holdings as lake_mf_holdings,
)
from bfinance.lake import (
    mf_ter as lake_mf_ter,
)
from bfinance.lake import (
    sovereign_yield_curve as lake_sovereign_yield_curve,
)
from bfinance.mutual_fund import MutualFund


def _build_wave6_lake(tmp_path: Path) -> Path:
    """Create a complete offline Parquet lake matching the frozen Wave 6 schemas."""
    (tmp_path / "macro").mkdir(parents=True, exist_ok=True)
    (tmp_path / "mutual_funds").mkdir(parents=True, exist_ok=True)
    (tmp_path / "reference").mkdir(parents=True, exist_ok=True)
    (tmp_path / "derivatives").mkdir(parents=True, exist_ok=True)
    (tmp_path / "universe").mkdir(parents=True, exist_ok=True)

    # 1. macro/sovereign_yield_curve.parquet
    yc_df = pd.DataFrame(
        {
            "date": pd.to_datetime(
                [
                    "2026-03-10",
                    "2026-03-10",
                    "2026-03-15",
                    "2026-03-15",
                    "2026-03-15",
                    "2026-03-20",
                    "2026-03-20",
                ]
            ),
            "tenor": ["1Y", "10Y", "1Y", "5Y", "10Y", "1Y", "10Y"],
            "tenor_years": [1.0, 10.0, 1.0, 5.0, 10.0, 1.0, 10.0],
            "yield_pct": [6.50, 6.95, 6.55, 6.78, 7.01, 6.60, 7.05],
            "source": ["FBIL"] * 7,
            "as_of_utc": ["2026-03-20T12:00:00Z"] * 7,
        }
    )
    yc_df.to_parquet(tmp_path / "macro" / "sovereign_yield_curve.parquet", index=False)

    # 2. macro/india_cpi.parquet
    cpi_df = pd.DataFrame(
        {
            "period_month": ["2025-12", "2026-01", "2026-02", "2026-03"],
            "cpi_combined": [195.4, 196.1, 196.8, 197.5],
            "yoy_inflation_pct": [5.22, 4.95, 4.80, 4.65],
            "provisional": [False, False, False, True],
            "source": ["MOSPI"] * 4,
        }
    )
    cpi_df.to_parquet(tmp_path / "macro" / "india_cpi.parquet", index=False)

    # 3. mutual_funds/amfi_ter_map.parquet
    ter_df = pd.DataFrame(
        {
            "scheme_code": ["119550", "119551", "120503"],
            "isin": ["INF846K01DP8", "INF846K01EW2", "INF109K01Z48"],
            "scheme_name": [
                "Axis Bluechip Fund - Regular Plan - Growth",
                "Axis Bluechip Fund - Direct Plan - Growth",
                "ICICI Prudential Bluechip Fund - Direct Plan - Growth",
            ],
            "amc": ["Axis Mutual Fund", "Axis Mutual Fund", "ICICI Prudential Mutual Fund"],
            "plan_type": ["Regular", "Direct", "Direct"],
            "regular_ter_pct": [1.58, 1.58, 1.45],
            "direct_ter_pct": [0.49, 0.49, 0.85],
            "paired_scheme_code": ["119551", "119550", "120502"],
            "ter_spread_pct": [1.09, 1.09, 0.60],
            "as_of_date": ["2026-03-31", "2026-03-31", "2026-03-31"],
        }
    )
    ter_df.to_parquet(tmp_path / "mutual_funds" / "amfi_ter_map.parquet", index=False)

    # 4. mutual_funds/amfi_nav_2026.parquet (for MutualFund.nav_history)
    nav_df = pd.DataFrame(
        {
            "Date": pd.to_datetime(
                ["2026-03-02", "2026-03-03", "2026-03-04", "2026-03-02", "2026-03-03"]
            ),
            "SchemeCode": ["119550", "119550", "119550", "119551", "119551"],
            "SchemeName": [
                "Axis Bluechip Fund - Regular Plan - Growth",
                "Axis Bluechip Fund - Regular Plan - Growth",
                "Axis Bluechip Fund - Regular Plan - Growth",
                "Axis Bluechip Fund - Direct Plan - Growth",
                "Axis Bluechip Fund - Direct Plan - Growth",
            ],
            "AMC": ["Axis Mutual Fund"] * 5,
            "Category": ["Large Cap"] * 5,
            "NAV": [52.10, 52.45, 52.80, 58.20, 58.65],
        }
    )
    nav_df.to_parquet(tmp_path / "mutual_funds" / "amfi_nav_2026.parquet", index=False)

    # 5. mutual_funds/scheme_holdings_202602.parquet & 202603.parquet
    h_feb = pd.DataFrame(
        {
            "scheme_code": ["119550", "119550", "119551"],
            "month": ["202602", "202602", "202602"],
            "isin": ["INE002A01018", "INE009A01021", "INE002A01018"],
            "instrument_name": [
                "Reliance Industries Ltd",
                "Infosys Ltd",
                "Reliance Industries Ltd",
            ],
            "weight_pct": [9.10, 7.40, 9.10],
        }
    )
    h_feb.to_parquet(tmp_path / "mutual_funds" / "scheme_holdings_202602.parquet", index=False)

    h_mar = pd.DataFrame(
        {
            "scheme_code": ["119550", "119550", "119551"],
            "month": ["202603", "202603", "202603"],
            "isin": ["INE002A01018", "INE040A01034", "INE002A01018"],
            "instrument_name": [
                "Reliance Industries Ltd",
                "HDFC Bank Ltd",
                "Reliance Industries Ltd",
            ],
            "weight_pct": [9.50, 8.20, 9.50],
        }
    )
    h_mar.to_parquet(tmp_path / "mutual_funds" / "scheme_holdings_202603.parquet", index=False)

    # 6. mutual_funds/amfi_monthly_aum.parquet (for MutualFund.aum_history)
    aum_df = pd.DataFrame(
        {
            "Date": pd.to_datetime(["2026-02-28", "2026-03-31"]),
            "Category": ["Large Cap", "Large Cap"],
            "AUM_Cr": [350000.0, 362500.0],
            "NetFlow_Cr": [2400.0, 3100.0],
            "Folios": [14000000, 14250000],
        }
    )
    aum_df.to_parquet(tmp_path / "mutual_funds" / "amfi_monthly_aum.parquet", index=False)

    # 7. reference/sec112a_fmv_2018.parquet
    fmv_df = pd.DataFrame(
        {
            "isin": ["INE002A01018", "INE009A01021", "INE999Z01019", "INE888Z01019"],
            "nse_symbol": ["RELIANCE", "INFY", "ZEROFMV", "NANFMV"],
            "bse_code": ["500325", "500209", "599999", "588888"],
            "fmv_inr": [961.10, 1150.25, 0.0, np.nan],
        }
    )
    fmv_df.to_parquet(tmp_path / "reference" / "sec112a_fmv_2018.parquet", index=False)

    # 8. derivatives/iv_surface_2025.parquet & 2026.parquet
    iv_2025 = pd.DataFrame(
        {
            "date": pd.to_datetime(["2025-12-30", "2025-12-31"]),
            "symbol": ["NIFTY", "RELIANCE"],
            "expiry_days": [30, 30],
            "delta": [0.50, 0.50],
            "iv_pct": [13.5, 22.1],
        }
    )
    iv_2025.to_parquet(tmp_path / "derivatives" / "iv_surface_2025.parquet", index=False)

    iv_2026 = pd.DataFrame(
        {
            "date": pd.to_datetime(["2026-01-02", "2026-01-05", "2026-01-02"]),
            "symbol": ["NIFTY", "NIFTY", "RELIANCE"],
            "expiry_days": [30, 30, 30],
            "delta": [0.50, 0.25, 0.50],
            "iv_pct": [14.0, 15.2, 23.0],
        }
    )
    iv_2026.to_parquet(tmp_path / "derivatives" / "iv_surface_2026.parquet", index=False)

    return tmp_path


# ---------------------------------------------------------------------------
# 1. Sovereign Yield Curve
# ---------------------------------------------------------------------------


def test_sovereign_yield_curve_filters_and_provenance(tmp_path: Path) -> None:
    lake = LakeClient(lake_dir=_build_wave6_lake(tmp_path), lake_url="")

    full = lake.sovereign_yield_curve()
    assert len(full) == 7
    assert full.attrs["bfinance_provenance"] == "bfinance_lake_sovereign_yield_curve"

    # Latest date <= 2026-03-18 should select 2026-03-15 only
    snap = lake.sovereign_yield_curve(as_of="2026-03-18")
    assert len(snap) == 3
    assert set(snap["tenor"]) == {"1Y", "5Y", "10Y"}
    assert list(snap["tenor_years"]) == [1.0, 5.0, 10.0]
    assert snap.attrs["bfinance_provenance"] == "bfinance_lake_sovereign_yield_curve"

    # Combined as_of + tenors (case-insensitive)
    sub = lake.sovereign_yield_curve(as_of="2026-03-18", tenors=["1y", "10Y"])
    assert list(sub["tenor"]) == ["1Y", "10Y"]
    assert list(sub["yield_pct"]) == pytest.approx([6.55, 7.01])

    # Before earliest date -> empty
    empty = lake.sovereign_yield_curve(as_of="2020-01-01")
    assert empty.empty

    with patch("bfinance.lake.client.default_lake", return_value=lake):
        w = lake_sovereign_yield_curve(as_of="2026-03-18", tenors=["10Y"])
        assert len(w) == 1
        assert float(w.iloc[0]["yield_pct"]) == pytest.approx(7.01)

    lake.close()


# ---------------------------------------------------------------------------
# 2. CPI Inflation
# ---------------------------------------------------------------------------


def test_cpi_inflation_filters_and_provenance(tmp_path: Path) -> None:
    lake = LakeClient(lake_dir=_build_wave6_lake(tmp_path), lake_url="")

    full = lake.cpi_inflation()
    assert len(full) == 4
    assert full.attrs["bfinance_provenance"] == "bfinance_lake_india_cpi"

    sub = lake.cpi_inflation(start="2026-01", end="2026-02-28")
    assert list(sub["period_month"]) == ["2026-01", "2026-02"]
    assert list(sub["yoy_inflation_pct"]) == pytest.approx([4.95, 4.80])
    assert sub.attrs["bfinance_provenance"] == "bfinance_lake_india_cpi"

    assert lake.cpi_inflation(start="2026-05", end="2026-01").empty

    with patch("bfinance.lake.client.default_lake", return_value=lake):
        w = lake_cpi_inflation(start="2026-03")
        assert len(w) == 1
        assert bool(w.iloc[0]["provisional"]) is True

    lake.close()


# ---------------------------------------------------------------------------
# 3. Mutual Fund TER
# ---------------------------------------------------------------------------


def test_mf_ter_filters_and_provenance(tmp_path: Path) -> None:
    lake = LakeClient(lake_dir=_build_wave6_lake(tmp_path), lake_url="")

    all_ter = lake.mf_ter()
    assert len(all_ter) == 3
    assert all_ter.attrs["bfinance_provenance"] == "bfinance_lake_amfi_ter"

    by_code = lake.mf_ter(119550)
    assert len(by_code) == 1
    assert str(by_code.iloc[0]["scheme_code"]) == "119550"

    by_amc = lake.mf_ter(amc="axis")
    assert len(by_amc) == 2

    direct_axis = lake.mf_ter(amc="AXIS", direct_only=True)
    assert len(direct_axis) == 1
    assert str(direct_axis.iloc[0]["scheme_code"]) == "119551"
    assert direct_axis.attrs["bfinance_provenance"] == "bfinance_lake_amfi_ter"

    with patch("bfinance.lake.client.default_lake", return_value=lake):
        w = lake_mf_ter(direct_only=True)
        assert len(w) == 2

    lake.close()


# ---------------------------------------------------------------------------
# 4. Mutual Fund Holdings
# ---------------------------------------------------------------------------


def test_mf_holdings_latest_and_specific_month(tmp_path: Path) -> None:
    lake = LakeClient(lake_dir=_build_wave6_lake(tmp_path), lake_url="")

    latest = lake.mf_holdings("119550")
    assert len(latest) == 2
    assert set(latest["month"]) == {"202603"}
    assert set(latest["instrument_name"]) == {"Reliance Industries Ltd", "HDFC Bank Ltd"}
    assert latest.attrs["bfinance_provenance"] == "bfinance_lake_mf_holdings"

    feb = lake.mf_holdings("119550", month="2026-02")
    assert len(feb) == 2
    assert set(feb["month"]) == {"202602"}
    assert "Infosys Ltd" in set(feb["instrument_name"])

    assert lake.mf_holdings("119550", month="202501").empty
    assert lake.mf_holdings("999999").empty

    with patch("bfinance.lake.client.default_lake", return_value=lake):
        w = lake_mf_holdings("119551", month="202603")
        assert len(w) == 1

    lake.close()


# ---------------------------------------------------------------------------
# 5. Section 112A FMV 2018
# ---------------------------------------------------------------------------


def test_fmv_2018_resolution_and_never_returns_zero(tmp_path: Path) -> None:
    lake = LakeClient(lake_dir=_build_wave6_lake(tmp_path), lake_url="")

    res = lake.fmv_2018(
        [
            "INE002A01018",
            "infy",
            "RELIANCE.NS",
            500209,
            "MISSING_TICKER",
            "ZEROFMV",
            "NANFMV",
        ]
    )
    assert res == {
        "INE002A01018": pytest.approx(961.10),
        "infy": pytest.approx(1150.25),
        "RELIANCE.NS": pytest.approx(961.10),
        "500209": pytest.approx(1150.25),
    }
    assert "MISSING_TICKER" not in res
    assert "ZEROFMV" not in res
    assert "NANFMV" not in res
    assert all(v > 0.0 for v in res.values())

    assert lake.fmv_2018([]) == {}

    with patch("bfinance.lake.client.default_lake", return_value=lake):
        w = lake_fmv_2018(["INE009A01021"])
        assert w == {"INE009A01021": pytest.approx(1150.25)}

    lake.close()


# ---------------------------------------------------------------------------
# 6. IV Surface
# ---------------------------------------------------------------------------


def test_iv_surface_resolution_and_date_filter(tmp_path: Path) -> None:
    lake = LakeClient(lake_dir=_build_wave6_lake(tmp_path), lake_url="")

    nifty = lake.iv_surface("NIFTY")
    assert len(nifty) == 3
    assert nifty.attrs["bfinance_provenance"] == "bfinance_lake_iv_surface"

    nifty_2026 = lake.iv_surface("NIFTY", start="2026-01-01", end="2026-01-03")
    assert len(nifty_2026) == 1
    assert float(nifty_2026.iloc[0]["iv_pct"]) == pytest.approx(14.0)

    rel = lake.iv_surface("RELIANCE.NS", start="2025-12-31", end="2026-01-02")
    assert len(rel) == 2

    assert lake.iv_surface("NIFTY", start="2026-02-01", end="2026-01-01").empty

    with patch("bfinance.lake.client.default_lake", return_value=lake):
        w = lake_iv_surface("RELIANCE", start="2026-01-01")
        assert len(w) == 1
        assert float(w.iloc[0]["iv_pct"]) == pytest.approx(23.0)

    lake.close()


# ---------------------------------------------------------------------------
# 7. Fail-Closed Missing-File Behavior
# ---------------------------------------------------------------------------


def test_all_six_readers_fail_closed_on_empty_lake(tmp_path: Path) -> None:
    empty_lake = LakeClient(lake_dir=tmp_path / "nonexistent", lake_url="")

    assert empty_lake.sovereign_yield_curve().empty
    assert empty_lake.cpi_inflation().empty
    assert empty_lake.mf_ter().empty
    assert empty_lake.mf_holdings("119550").empty
    assert empty_lake.fmv_2018(["RELIANCE", "INE002A01018"]) == {}
    assert empty_lake.iv_surface("NIFTY").empty

    empty_lake.close()


# ---------------------------------------------------------------------------
# 8. First-Class MutualFund Class
# ---------------------------------------------------------------------------


def test_mutual_fund_class_with_scheme_code_and_isin(tmp_path: Path) -> None:
    lake = LakeClient(lake_dir=_build_wave6_lake(tmp_path), lake_url="")

    # Regular plan by scheme code
    mf_reg = MutualFund("119550", lake=lake)
    nav = mf_reg.nav_history(start="2026-03-02", end="2026-03-03")
    assert len(nav) == 2
    assert isinstance(nav.index, pd.DatetimeIndex)
    assert float(nav.iloc[-1]["NAV"]) == pytest.approx(52.45)

    ter = mf_reg.ter
    assert ter["scheme_code"] == "119550"
    assert ter["plan_type"] == "Regular"
    assert ter["regular_ter_pct"] == pytest.approx(1.58)
    assert ter["direct_ter_pct"] == pytest.approx(0.49)
    assert ter["paired_scheme_code"] == "119551"
    assert ter["ter_spread_pct"] == pytest.approx(1.09)
    assert ter["provenance"] == "bfinance_lake_amfi_ter"
    assert mf_reg.paired_direct_scheme == "119551"

    holdings_latest = mf_reg.holdings()
    assert len(holdings_latest) == 2
    assert set(holdings_latest["month"]) == {"202603"}

    holdings_feb = mf_reg.holdings(month="202602")
    assert set(holdings_feb["month"]) == {"202602"}

    aum = mf_reg.aum_history()
    assert len(aum) == 2
    assert float(aum.iloc[-1]["AUM_Cr"]) == pytest.approx(362500.0)

    # Direct plan by ISIN
    mf_dir = MutualFund("INF846K01EW2", lake=lake)
    assert mf_dir.scheme_code == "119551"
    assert mf_dir.ter["plan_type"] == "Direct"
    assert mf_dir.paired_direct_scheme is None
    assert len(mf_dir.nav_history()) == 2
    assert len(mf_dir.holdings()) == 1

    lake.close()


def test_mutual_fund_class_fail_closed_and_validation(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        MutualFund("   ")

    empty_lake = LakeClient(lake_dir=tmp_path / "empty", lake_url="")
    mf = MutualFund("119550", lake=empty_lake)
    assert mf.nav_history().empty
    assert mf.ter == {}
    assert mf.paired_direct_scheme is None
    assert mf.holdings().empty
    with patch("bfinance.lake.client.get_config") as mock_cfg:
        mock_cfg.return_value.policy = "lake_only"
        assert mf.aum_history().empty

    empty_lake.close()


# ---------------------------------------------------------------------------
# 9. Cross-Repo Frozen Schema Regression (AMFI_TER_MAP_COLS isin_growth, etc.)
# ---------------------------------------------------------------------------


def test_frozen_amfi_ter_map_isin_growth_and_wave6_columns(tmp_path: Path) -> None:
    """Verify exact bfinance-datalake AMFI_TER_MAP_COLS (isin_growth) & Wave 6 schemas."""
    (tmp_path / "mutual_funds").mkdir(parents=True, exist_ok=True)
    (tmp_path / "reference").mkdir(parents=True, exist_ok=True)
    (tmp_path / "derivatives").mkdir(parents=True, exist_ok=True)

    # Exact frozen AMFI_TER_MAP_COLS schema (uses isin_growth, NOT isin)
    ter_df = pd.DataFrame(
        {
            "as_of_date": ["2026-03-31", "2026-03-31"],
            "scheme_code": ["119550", "119551"],
            "scheme_name": [
                "Axis Bluechip Fund - Regular Plan - Growth",
                "Axis Bluechip Fund - Direct Plan - Growth",
            ],
            "amc": ["Axis Mutual Fund", "Axis Mutual Fund"],
            "category": ["Large Cap", "Large Cap"],
            "plan_type": ["Regular", "Direct"],
            "option_type": ["Growth", "Growth"],
            "isin_growth": ["INF846K01DP8", "INF846K01EW2"],
            "regular_ter_pct": [1.58, 1.58],
            "direct_ter_pct": [0.49, 0.49],
            "paired_scheme_code": ["119551", "119550"],
            "ter_spread_pct": [1.09, 1.09],
        }
    )
    ter_df.to_parquet(tmp_path / "mutual_funds" / "amfi_ter_map.parquet", index=False)

    # Exact frozen scheme_holdings columns (disclosure_month, weight_pct, market_value_lakhs)
    holdings_df = pd.DataFrame(
        {
            "scheme_code": ["119550"],
            "disclosure_month": ["202603"],
            "isin": ["INE002A01018"],
            "instrument_name": ["Reliance Industries Ltd"],
            "weight_pct": [9.5],
            "market_value_lakhs": [42500.0],
        }
    )
    holdings_df.to_parquet(
        tmp_path / "mutual_funds" / "scheme_holdings_202603.parquet", index=False
    )

    # Exact frozen sec112a_fmv_2018 columns (fmv_inr, high_price_inr, close_price_inr)
    fmv_df = pd.DataFrame(
        {
            "isin": ["INE002A01018"],
            "nse_symbol": ["RELIANCE"],
            "bse_code": ["500325"],
            "high_price_inr": [965.0],
            "close_price_inr": [961.1],
            "fmv_inr": [965.0],
        }
    )
    fmv_df.to_parquet(tmp_path / "reference" / "sec112a_fmv_2018.parquet", index=False)

    # Exact frozen iv_surface columns (atm_iv, skew_25d, pcr_oi, max_pain_strike)
    iv_df = pd.DataFrame(
        {
            "date": pd.to_datetime(["2026-03-31"]),
            "symbol": ["NIFTY"],
            "atm_iv": [13.8],
            "skew_25d": [2.4],
            "pcr_oi": [1.12],
            "max_pain_strike": [24500.0],
        }
    )
    iv_df.to_parquet(tmp_path / "derivatives" / "iv_surface_2026.parquet", index=False)

    lake = LakeClient(lake_dir=tmp_path, lake_url="")

    # 1. LakeClient.mf_ter(<ISIN>) returns matching row against isin_growth
    ter_by_isin = lake.mf_ter("INF846K01EW2")
    assert len(ter_by_isin) == 1
    assert str(ter_by_isin.iloc[0]["scheme_code"]) == "119551"
    assert str(ter_by_isin.iloc[0]["isin_growth"]) == "INF846K01EW2"

    # Case-insensitive ISIN match
    assert len(lake.mf_ter("inf846k01dp8")) == 1

    # 2. MutualFund(<ISIN>).scheme_code resolves properly
    mf_by_isin = MutualFund("INF846K01DP8", lake=lake)
    assert mf_by_isin.scheme_code == "119550"

    # 3. MutualFund(<ISIN>).ter returns populated TER metrics
    ter_meta = mf_by_isin.ter
    assert ter_meta["scheme_code"] == "119550"
    assert ter_meta["plan_type"] == "Regular"
    assert ter_meta["regular_ter_pct"] == pytest.approx(1.58)
    assert ter_meta["direct_ter_pct"] == pytest.approx(0.49)
    assert ter_meta["paired_scheme_code"] == "119551"
    assert ter_meta["ter_spread_pct"] == pytest.approx(1.09)
    assert ter_meta["provenance"] == "bfinance_lake_amfi_ter"
    assert mf_by_isin.paired_direct_scheme == "119551"

    # 4. MutualFund(<code>).isin returns isin_growth value
    mf_by_code = MutualFund("119551", lake=lake)
    assert mf_by_code.isin == "INF846K01EW2"

    # 5. Holdings, FMV, and IV surface preserve frozen Wave 6 columns
    h = mf_by_isin.holdings()
    assert list(h["disclosure_month"]) == ["202603"]
    assert float(h.iloc[0]["market_value_lakhs"]) == pytest.approx(42500.0)
    assert lake.fmv_2018(["INE002A01018"]) == {"INE002A01018": pytest.approx(965.0)}
    iv = lake.iv_surface("NIFTY")
    assert float(iv.iloc[0]["atm_iv"]) == pytest.approx(13.8)
    assert float(iv.iloc[0]["skew_25d"]) == pytest.approx(2.4)
    assert float(iv.iloc[0]["pcr_oi"]) == pytest.approx(1.12)
    assert float(iv.iloc[0]["max_pain_strike"]) == pytest.approx(24500.0)

    lake.close()
