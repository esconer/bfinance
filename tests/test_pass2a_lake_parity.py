"""Pass 2A lake parity tests: ISO dates, pre-2007 seeds, macro/FX/FPI, cross-era DuckDB/F&O, XBRL."""

from __future__ import annotations

import json
from pathlib import Path
from unittest.mock import MagicMock

import numpy as np
import pandas as pd
import pytest

import bfinance
import bfinance.lake as lake_pkg
from bfinance.lake.client import (
    _PARTICIPANT_NUMERIC_COLS,
    _VERIFIED_PRE2007_ACTIONS,
    _XBRL_FIELD_MAP,
    LakeClient,
    _merge_missing_splits,
    _parse_mixed_dates,
)


def _write_pq(path: Path, df: pd.DataFrame) -> None:
    pytest.importorskip("pyarrow")
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path, index=False)


# ---------------------------------------------------------------------------
# 1. Pandas 3.x ISO date inversion & TZ-aware bounds
# ---------------------------------------------------------------------------


def test_parse_mixed_dates_preserves_iso_and_parses_indian_formats() -> None:
    raw = pd.Series(
        [
            "2024-03-04",
            "2024-12-01",
            "04-03-2024",
            "01-Dec-2024",
            "2024-05-06T09:15:00Z",
            None,
        ]
    )
    parsed = _parse_mixed_dates(raw)
    assert parsed.iloc[0] == pd.Timestamp("2024-03-04")
    assert parsed.iloc[1] == pd.Timestamp("2024-12-01")
    assert parsed.iloc[2] == pd.Timestamp("2024-03-04")
    assert parsed.iloc[3] == pd.Timestamp("2024-12-01")
    assert parsed.iloc[4] == pd.Timestamp("2024-05-06 09:15:00")
    assert pd.isna(parsed.iloc[5])
    assert getattr(parsed.dt, "tz", None) is None


def test_tz_aware_bounds_and_iso_dates_across_lake_methods(tmp_path: Path) -> None:
    _write_pq(
        tmp_path / "fundamentals" / "xbrl_financials.parquet",
        pd.DataFrame(
            [
                {
                    "Symbol": "INFY",
                    "PeriodType": "Quarterly",
                    "NatureOfReport": "Consolidated",
                    "PeriodEnd": "2024-03-04",
                    "FilingDate": "2024-04-05",
                    "Sales_Cr": 100.0,
                },
                {
                    "Symbol": "INFY",
                    "PeriodType": "Quarterly",
                    "NatureOfReport": "Consolidated",
                    "PeriodEnd": "2024-06-03",
                    "FilingDate": "2024-07-02",
                    "Sales_Cr": 120.0,
                },
            ]
        ),
    )
    _write_pq(
        tmp_path / "deals" / "bulk_block_deals.parquet",
        pd.DataFrame(
            [
                {"Symbol": "INFY", "Date": "2024-03-04", "Exchange": "NSE", "Qty": 1000},
                {"Symbol": "INFY", "Date": "04-03-2024", "Exchange": "BSE", "Qty": 2000},
                {"Symbol": "INFY", "Date": "2024-04-03", "Exchange": "NSE", "Qty": 3000},
            ]
        ),
    )
    _write_pq(
        tmp_path / "deals" / "insider_trading_pit.parquet",
        pd.DataFrame(
            [
                {"Symbol": "INFY", "BroadcastDate": "2024-03-04", "Shares": 500},
                {"Symbol": "INFY", "BroadcastDate": "2024-04-03", "Shares": 600},
            ]
        ),
    )
    _write_pq(
        tmp_path / "deals" / "short_selling.parquet",
        pd.DataFrame(
            [
                {"Symbol": "INFY", "Date": "2024-03-04", "Quantity": 150},
                {"Symbol": "INFY", "Date": "2024-04-03", "Quantity": 250},
            ]
        ),
    )
    _write_pq(
        tmp_path / "indices" / "nifty_30y_ohlc_tri_pe.parquet",
        pd.DataFrame(
            [
                {"Date": "2024-03-01", "IndexName": "NIFTY 500", "Close": 1000.0, "TRI": 1000.0},
                {"Date": "2024-03-04", "IndexName": "NIFTY 500", "Close": 1010.0, "TRI": 1010.0},
                {"Date": "2024-03-05", "IndexName": "NIFTY 500", "Close": 1020.0, "TRI": 1020.0},
            ]
        ),
    )

    lc = LakeClient(lake_dir=tmp_path)
    tz_start = pd.Timestamp("2024-03-01", tz="Asia/Kolkata")
    tz_end = pd.Timestamp("2024-03-10", tz="Asia/Kolkata")
    tz_as_of = pd.Timestamp("2024-05-01", tz="Asia/Kolkata")

    # fundamentals() with tz-aware as_of must keep 2024-03-04 (filed 2024-04-05) and drop 2024-06-03
    fund = lc.fundamentals("INFY", as_of=tz_as_of)
    assert len(fund) == 1
    assert fund.iloc[0]["PeriodEnd"] == "2024-03-04"

    # fundamentals_yfinance() must keep 2024-03-04 (not inverted to 2024-04-03)
    yf_inc = lc.fundamentals_yfinance("INFY", kind="income", freq="quarterly", as_of=tz_as_of)
    assert list(yf_inc.columns) == [pd.Timestamp("2024-03-04")]

    # deals() with tz-aware bounds must NOT pull 2024-04-03
    deals = lc.deals("INFY", start=tz_start, end=tz_end)
    assert len(deals) == 2
    assert set(deals["Date"]) == {pd.Timestamp("2024-03-04")}

    # insider_trades() with tz-aware bounds
    ins = lc.insider_trades("INFY", start=tz_start, end=tz_end)
    assert len(ins) == 1
    assert ins.iloc[0]["Date" if "Date" in ins.columns else "BroadcastDate"] == pd.Timestamp("2024-03-04")

    # short_selling() with tz-aware bounds
    ss = lc.short_selling("INFY", start=tz_start, end=tz_end)
    assert len(ss) == 1
    assert ss.iloc[0]["Date"] == pd.Timestamp("2024-03-04")

    # factor_returns() with tz-aware bounds
    fr = lc.factor_returns(start=tz_start, end=tz_end)
    assert not fr.empty
    assert pd.Timestamp("2024-03-04") in fr.index


# ---------------------------------------------------------------------------
# 2. Pre-2007 Corporate Action Seed & BSE<-NSE Split Merge (Local + Remote)
# ---------------------------------------------------------------------------


def test_merge_missing_splits_tolerance_and_seed_contents() -> None:
    seed_pairs = {(tuple(r["symbols"]), r["bse_code"], r["ExDate"], r["ShareMultiplier"]) for r in _VERIFIED_PRE2007_ACTIONS}
    assert (("INFY", "INFOSYSTCH"), "500209", "2000-01-27", 2.0) in seed_pairs
    assert (("INFY", "INFOSYSTCH"), "500209", "2004-07-01", 4.0) in seed_pairs
    assert (("M&M",), "500520", "2005-09-01", 2.0) in seed_pairs
    assert (("TCS",), "532540", "2006-07-28", 2.0) in seed_pairs

    base = pd.DataFrame(
        [
            {"ExDate": "2004-07-02", "ShareMultiplier": 4.0, "DividendPerShareRs": 0.0},
            {"ExDate": "2006-07-13", "ShareMultiplier": 1.0, "DividendPerShareRs": 5.0},
        ]
    )
    extra = pd.DataFrame(
        [
            {"ExDate": "2004-07-01", "ShareMultiplier": 4.0, "DividendPerShareRs": 0.0},  # within 5d -> skip
            {"ExDate": "2006-07-13", "ShareMultiplier": 2.0, "DividendPerShareRs": 10.0},  # dividend on base does not block split
        ]
    )
    merged = _merge_missing_splits(base, extra, tolerance_days=5)
    splits = merged[merged["ShareMultiplier"] != 1.0]
    assert len(splits) == 2
    # Added split must NOT duplicate dividends
    added_2006 = splits[splits["ExDate"] == pd.Timestamp("2006-07-13")]
    assert len(added_2006) == 1
    assert float(added_2006.iloc[0]["DividendPerShareRs"]) == 0.0


def test_local_pre2007_seed_and_bse_from_nse_split_merge(tmp_path: Path) -> None:
    _write_pq(
        tmp_path / "universe" / "security_master_unified.parquet",
        pd.DataFrame(
            [
                {
                    "symbol": "INFY",
                    "bse_code": "500209",
                    "isin": "INE009A01021",
                    "company_name": "Infosys Limited",
                    "aliases_json": json.dumps(["INFY", "INFOSYSTCH"]),
                    "primary_exchange": "NSE",
                },
                {
                    "symbol": "TCS",
                    "bse_code": "532540",
                    "isin": "INE467B01029",
                    "company_name": "Tata Consultancy Services",
                    "aliases_json": json.dumps(["TCS"]),
                    "primary_exchange": "NSE",
                },
            ]
        ),
    )
    # NSE actions has 2006-07-13 1:1 bonus for INFY, but NOT 2004-07-01 4x
    _write_pq(
        tmp_path / "actions" / "nse_corporate_actions.parquet",
        pd.DataFrame(
            [
                {"symbol": "INFOSYSTCH", "ExDate": "2006-07-13", "ShareMultiplier": 2.0, "DividendPerShareRs": 0.0},
            ]
        ),
    )
    # BSE actions is missing BOTH 2004-07-01 and 2006-07-13
    _write_pq(
        tmp_path / "actions" / "bse_corporate_actions.parquet",
        pd.DataFrame(
            [
                {"scrip_code": "500209", "ExDate": "2007-06-01", "ShareMultiplier": 1.0, "DividendPerShareRs": 6.5},
            ]
        ),
    )
    # Synthetic INFY NSE 2004 prices with 4:1 drop on 2004-07-01
    _write_pq(
        tmp_path / "equities" / "nse_cm_2004.parquet",
        pd.DataFrame(
            [
                {"Date": "2004-06-30", "Symbol": "INFOSYSTCH", "Series": "EQ", "Open": 5600.0, "High": 5640.0, "Low": 5580.0, "Close": 5600.0, "Volume": 100000},
                {"Date": "2004-07-01", "Symbol": "INFOSYSTCH", "Series": "EQ", "Open": 1400.0, "High": 1420.0, "Low": 1390.0, "Close": 1400.0, "Volume": 400000},
            ]
        ),
    )
    # Synthetic BSE 500209 2006 prices with 2:1 drop on 2006-07-13
    _write_pq(
        tmp_path / "equities" / "bse_cm_2006.parquet",
        pd.DataFrame(
            [
                {"Date": "2006-07-12", "InstrumentId": "500209", "Symbol": "INFY", "Open": 3200.0, "High": 3220.0, "Low": 3180.0, "Close": 3200.0, "Volume": 50000},
                {"Date": "2006-07-13", "InstrumentId": "500209", "Symbol": "INFY", "Open": 1600.0, "High": 1610.0, "Low": 1590.0, "Close": 1600.0, "Volume": 100000},
            ]
        ),
    )

    lc = LakeClient(lake_dir=tmp_path)

    # NSE INFY history across 2004-07-01 must have 0% Adj Close jump
    nse_hist = lc.history("INFY", start="2004-06-29", end="2004-07-02")
    assert len(nse_hist) == 2
    assert abs(nse_hist["Adj Close"].pct_change().iloc[-1]) < 0.01

    # BSE 500209 corporate_actions must include merged NSE 2006-07-13 2x AND pre-2007 seeds
    bse_acts = lc.corporate_actions("500209.BO")
    ex_dates = set(bse_acts["ExDate"])
    assert pd.Timestamp("2000-01-27") in ex_dates
    assert pd.Timestamp("2004-07-01") in ex_dates
    assert pd.Timestamp("2006-07-13") in ex_dates

    # BSE 500209 history across 2006-07-13 must have 0% Adj Close jump
    bse_hist = lc.history("500209.BO", start="2006-07-11", end="2006-07-14")
    assert len(bse_hist) == 2
    assert abs(bse_hist["Adj Close"].pct_change().iloc[-1]) < 0.01


def test_remote_pack_history_split_adjusted_carry_and_seed_patch() -> None:
    lc = LakeClient(lake_dir=None, lake_url="https://example.test/lake")
    lc._remote_index["nse"] = {
        "current_year": 2026,
        "aliases": {"INFOSYSTCH": "INFY"},
        "bse_to_symbol": {"500209": "INFY"},
        "isin_to_symbol": {"INE009A01021": "INFY"},
        "tickers": {
            "INFY": {
                "meta": {"symbol": "INFY", "bse_code": "500209", "isin": "INE009A01021"},
                "hist": [0, 100],
                "hist_carry": [0.5, 0.5],  # 2:1 split happened in 2026 curr.pack
            }
        },
    }
    # Remote hist pack missing the 2004-07-01 4x split
    raw_hist = pd.DataFrame(
        [
            {"Date": "2004-06-30", "Open": 5600.0, "High": 5600.0, "Low": 5600.0, "Close": 5600.0, "Adj Close": 5600.0, "Stock Splits": 0.0, "Volume": 1000},
            {"Date": "2004-07-01", "Open": 1400.0, "High": 1400.0, "Low": 1400.0, "Close": 1400.0, "Adj Close": 1400.0, "Stock Splits": 0.0, "Volume": 4000},
        ]
    )
    lc._fetch_pack_parquet = MagicMock(return_value=raw_hist.copy())  # type: ignore[method-assign]

    # end_yr=2004 < cur_yr=2026 -> mode="split_adjusted" MUST apply hist_carry[1]=0.5 AND seed 4x
    df_sa = lc.history("INFY", start="2004-06-30", end="2004-07-01", mode="split_adjusted")
    assert len(df_sa) == 2
    assert df_sa.loc[pd.Timestamp("2004-06-30"), "Close"] == pytest.approx(700.0)
    assert df_sa.loc[pd.Timestamp("2004-07-01"), "Close"] == pytest.approx(700.0)

    # total_return mode must also eliminate the 4x cliff
    df_tr = lc.history("INFY", start="2004-06-30", end="2004-07-01", mode="total_return")
    assert abs(df_tr["Adj Close"].pct_change().iloc[-1]) < 0.01


def test_remote_pack_history_nan_stock_splits_preserves_injected_split() -> None:
    """NaN in remote pack Stock Splits must normalize to 0.0 so injected splits are not dropped."""
    lc = LakeClient(lake_dir=None, lake_url="https://example.test/lake")
    lc._remote_index["nse"] = {
        "current_year": 2026,
        "aliases": {"INFOSYSTCH": "INFY"},
        "bse_to_symbol": {"500209": "INFY"},
        "isin_to_symbol": {"INE009A01021": "INFY"},
        "tickers": {
            "INFY": {
                "meta": {"symbol": "INFY", "bse_code": "500209", "isin": "INE009A01021"},
                "hist": [0, 100],
            }
        },
    }
    raw_hist = pd.DataFrame(
        [
            {"Date": "2004-06-30", "Open": 5600.0, "High": 5600.0, "Low": 5600.0, "Close": 5600.0, "Adj Close": 5600.0, "Stock Splits": np.nan, "Volume": 1000},
            {"Date": "2004-07-01", "Open": 1400.0, "High": 1400.0, "Low": 1400.0, "Close": 1400.0, "Adj Close": 1400.0, "Stock Splits": np.nan, "Volume": 4000},
        ]
    )
    lc._fetch_pack_parquet = MagicMock(return_value=raw_hist.copy())  # type: ignore[method-assign]

    df_sa = lc.history("INFY", start="2004-06-30", end="2004-07-01", mode="split_adjusted")
    assert df_sa.loc[pd.Timestamp("2004-07-01"), "Stock Splits"] == pytest.approx(4.0)
    assert df_sa.loc[pd.Timestamp("2004-06-30"), "Close"] == pytest.approx(1400.0)
    assert df_sa.loc[pd.Timestamp("2004-07-01"), "Close"] == pytest.approx(1400.0)


def test_remote_pack_history_bse_merges_nse_dossier_splits() -> None:
    lc = LakeClient(lake_dir=None, lake_url="https://example.test/lake")
    lc._remote_index["nse"] = {
        "current_year": 2026,
        "aliases": {},
        "bse_to_symbol": {"500209": "INFY"},
        "isin_to_symbol": {},
        "tickers": {
            "INFY": {
                "meta": {"symbol": "INFY", "bse_code": "500209"},
                "dossier": [0, 50],
            }
        },
    }
    lc._remote_index["bse"] = {
        "current_year": 2026,
        "aliases": {},
        "bse_to_symbol": {"500209": "INFY"},
        "isin_to_symbol": {},
        "tickers": {
            "500209": {
                "meta": {"symbol": "INFY", "bse_code": "500209"},
                "hist": [0, 100],
            }
        },
    }
    lc._remote_dossiers["INFY"] = {
        "actions": pd.DataFrame(
            [{"ExDate": "2006-07-13", "ShareMultiplier": 2.0, "DividendPerShareRs": 0.0}]
        )
    }
    bse_raw = pd.DataFrame(
        [
            {"Date": "2006-07-12", "Open": 3200.0, "High": 3200.0, "Low": 3200.0, "Close": 3200.0, "Adj Close": 3200.0, "Stock Splits": 0.0, "Volume": 1000},
            {"Date": "2006-07-13", "Open": 1600.0, "High": 1600.0, "Low": 1600.0, "Close": 1600.0, "Adj Close": 1600.0, "Stock Splits": 0.0, "Volume": 2000},
        ]
    )
    lc._fetch_pack_parquet = MagicMock(return_value=bse_raw.copy())  # type: ignore[method-assign]
    df = lc.history("500209.BO", start="2006-07-12", end="2006-07-13")
    assert len(df) == 2
    assert abs(df["Adj Close"].pct_change().iloc[-1]) < 0.01


# ---------------------------------------------------------------------------
# 3. fx_rates, macro_rates, fpi_monthly_flows, factor_returns RF, deals, fii_dii, delisted, cursor, exports
# ---------------------------------------------------------------------------


def test_fx_macro_fpi_local_and_duckdb_views_and_rf_fallback(tmp_path: Path) -> None:
    _write_pq(
        tmp_path / "macro" / "fx_rates_inr.parquet",
        pd.DataFrame(
            [
                {"Date": "2024-03-04", "USDINR": 82.9, "EURINR": 89.8},
                {"Date": "2024-03-05", "USDINR": 83.0, "EURINR": 90.0},
            ]
        ),
    )
    _write_pq(
        tmp_path / "macro" / "india_macro_rates.parquet",
        pd.DataFrame(
            [
                {"Date": "2008-01-01", "IndiaShortRate_Pct": np.nan, "RBIRepo_Pct": 7.75},
                {"Date": "2008-06-01", "IndiaShortRate_Pct": 8.20, "RBIRepo_Pct": 8.00},
            ]
        ),
    )
    _write_pq(
        tmp_path / "flows" / "fpi_monthly_flows.parquet",
        pd.DataFrame(
            [
                {"Date": "2024-01-31", "EquityNet_Cr": -25000.0, "DebtNet_Cr": 19000.0},
                {"Date": "2024-02-29", "EquityNet_Cr": 1500.0, "DebtNet_Cr": 22000.0},
            ]
        ),
    )
    # Pre-2011 indices with NO NIFTY 1D RATE INDEX -> factor_returns must fall back to macro_rates()
    _write_pq(
        tmp_path / "indices" / "nifty_30y_ohlc_tri_pe.parquet",
        pd.DataFrame(
            [
                {"Date": "2008-06-02", "IndexName": "NIFTY 500", "Close": 1000.0, "TRI": 1000.0},
                {"Date": "2008-06-03", "IndexName": "NIFTY 500", "Close": 1010.0, "TRI": 1010.0},
                {"Date": "2008-06-04", "IndexName": "NIFTY 500", "Close": 1020.0, "TRI": 1020.0},
            ]
        ),
    )

    lc = LakeClient(lake_dir=tmp_path)

    fx = lc.fx_rates(start="2024-03-04", end="2024-03-04")
    assert list(fx.index) == [pd.Timestamp("2024-03-04")]
    assert float(fx.iloc[0]["USDINR"]) == pytest.approx(82.9)

    mac = lc.macro_rates()
    assert len(mac) == 2
    assert float(mac.loc[pd.Timestamp("2008-06-01"), "IndiaShortRate_Pct"]) == pytest.approx(8.20)

    fpi = lc.fpi_monthly_flows(start="2024-02-01")
    assert list(fpi.index) == [pd.Timestamp("2024-02-29")]

    # DuckDB views
    pytest.importorskip("duckdb")
    assert len(lc.sql("SELECT * FROM fx_rates")) == 2
    assert len(lc.sql("SELECT * FROM macro_rates")) == 2
    assert len(lc.sql("SELECT * FROM fpi_monthly_flows")) == 2

    # factor_returns RF fallback to IndiaShortRate_Pct (8.20%)
    fr = lc.factor_returns(start="2008-06-03", end="2008-06-04")
    assert "RF" in fr.columns and "MKT_RF" in fr.columns
    expected_daily_rf = (1.0 + 8.20 / 100.0) ** (1.0 / 252.0) - 1.0
    assert float(fr.loc[pd.Timestamp("2008-06-03"), "RF"]) == pytest.approx(expected_daily_rf, rel=1e-6)
    assert fr.attrs["bfinance_factor_basis"]["RF"] == "macro_rates"


def test_fx_macro_fpi_remote_mode() -> None:
    lc = LakeClient(lake_dir=None, lake_url="https://example.test/lake")
    fx_df = pd.DataFrame([{"Date": "2024-03-04", "USDINR": 83.1}])
    mac_df = pd.DataFrame([{"Date": "2024-03-04", "RBIRepo_Pct": 6.5}])
    fpi_df = pd.DataFrame([{"Date": "2024-03-31", "EquityNet_Cr": 35000.0}])
    table_map = {
        "macro/fx_rates_inr.parquet": fx_df,
        "macro/india_macro_rates.parquet": mac_df,
        "flows/fpi_monthly_flows.parquet": fpi_df,
    }
    lc._read_table = lambda rel, filters=None: table_map[rel].copy()  # type: ignore[method-assign]
    assert float(lc.fx_rates().iloc[0]["USDINR"]) == pytest.approx(83.1)
    assert float(lc.macro_rates().iloc[0]["RBIRepo_Pct"]) == pytest.approx(6.5)
    assert float(lc.fpi_monthly_flows().iloc[0]["EquityNet_Cr"]) == pytest.approx(35000.0)


def test_deals_exchange_filter_fii_dii_sort_inf_delisted_unnamed_and_sql_cursor(tmp_path: Path) -> None:
    _write_pq(
        tmp_path / "deals" / "bulk_block_deals.parquet",
        pd.DataFrame(
            [
                {"Symbol": "INFY", "Date": "2024-03-04", "Exchange": "NSE", "Qty": 100},
                {"Symbol": "INFY", "Date": "2024-03-04", "Exchange": "BSE", "Qty": 200},
            ]
        ),
    )
    _write_pq(
        tmp_path / "flows" / "cash_fii_dii_flows.parquet",
        pd.DataFrame(
            [
                {"Date": "2024-03-04", "category": "FII/FPI", "netValue": np.inf},
                {"Date": "2024-03-04", "category": "DII", "netValue": 500.0},
            ]
        ),
    )
    _write_pq(
        tmp_path / "universe" / "nse_delisted_master.parquet",
        pd.DataFrame([{"Symbol": "OLDCO", "Unnamed: 0": 0, "Unnamed: 5": None}]),
    )

    lc = LakeClient(lake_dir=tmp_path)

    bse_deals = lc.deals("INFY", exchange="BSE")
    assert len(bse_deals) == 1
    assert bse_deals.iloc[0]["Exchange"] == "BSE"

    fii_dii = lc.fii_dii_flows()
    assert list(fii_dii["category"]) == ["DII", "FII/FPI"]
    assert pd.isna(fii_dii.iloc[1]["netValue"])

    delisted = lc.delisted_stocks()
    assert list(delisted.columns) == ["Symbol"]

    # Verify _sql_relation uses duck.cursor()
    mock_duck = MagicMock()
    mock_cursor = MagicMock()
    mock_duck.cursor.return_value = mock_cursor
    lc._duck = mock_duck
    lc._sql_relation("SELECT 1")
    mock_duck.cursor.assert_called_once()
    mock_cursor.sql.assert_called_once()


def test_fx_rates_and_macro_rates_exports() -> None:
    assert "fx_rates" in bfinance.__all__
    assert "macro_rates" in bfinance.__all__
    assert "fx_rates" in lake_pkg.__all__
    assert "macro_rates" in lake_pkg.__all__
    assert callable(bfinance.fx_rates)
    assert callable(bfinance.macro_rates)
    assert callable(lake_pkg.fx_rates)
    assert callable(lake_pkg.macro_rates)


# ---------------------------------------------------------------------------
# 4. Cross-era DuckDB & Pandas harmonization (Participant OI/Vol, F&O, Shareholding)
# ---------------------------------------------------------------------------


def test_participant_oi_vol_numeric_coercion_and_duckdb_try_cast(tmp_path: Path) -> None:
    row_2015 = {"Date": "2015-05-04", "Client Type": "FII", "Unnamed: 15": ""}
    row_2024 = {"Date": "2024-05-04", "Client Type": "FII"}
    for i, col in enumerate(_PARTICIPANT_NUMERIC_COLS):
        row_2015[col] = f"{(i + 1) * 1000:,}"  # comma-formatted string era
        row_2024[col] = float((i + 1) * 2000)  # float era

    _write_pq(tmp_path / "flows" / "fao_participant_oi_2015.parquet", pd.DataFrame([row_2015]))
    _write_pq(tmp_path / "flows" / "fao_participant_oi_2024.parquet", pd.DataFrame([row_2024]))
    _write_pq(tmp_path / "flows" / "fao_participant_vol_2015.parquet", pd.DataFrame([row_2015]))

    lc = LakeClient(lake_dir=tmp_path)

    oi = lc.participant_oi(start="2015-01-01", end="2024-12-31")
    assert len(oi) == 2
    assert "Unnamed: 15" not in oi.columns
    for col in _PARTICIPANT_NUMERIC_COLS:
        assert oi[col].dtype == np.float64
    assert float(oi.iloc[0]["Future Index Long"]) == pytest.approx(1000.0)
    assert float(oi.iloc[1]["Future Index Long"]) == pytest.approx(2000.0)

    # DuckDB view must cast to DOUBLE and support SUM() without type mismatch error
    pytest.importorskip("duckdb")
    sql_res = lc.sql('SELECT SUM("Future Index Long") AS total_long FROM participant_oi')
    assert float(sql_res.iloc[0]["total_long"]) == pytest.approx(3000.0)
    vol_res = lc.sql('SELECT SUM("Total Long Contracts") AS total_vol FROM participant_vol')
    assert float(vol_res.iloc[0]["total_vol"]) > 0.0


def test_fo_xx_ff_and_udiff_instrument_canonicalization(tmp_path: Path) -> None:
    _write_pq(
        tmp_path / "derivatives" / "nse_fo_2024.parquet",
        pd.DataFrame(
            [
                {"Date": "2024-07-05", "Symbol": "NIFTY", "InstrumentType": "FUTIDX", "OptionType": "XX", "ExpiryDate": "2024-07-25", "Close": 24300.0},
                {"Date": "2024-07-08", "Symbol": "NIFTY", "InstrumentType": "IDF", "OptionType": "FF", "ExpiryDate": "2024-07-25", "Close": 24350.0},
                {"Date": "2024-07-08", "Symbol": "NIFTY", "InstrumentType": "IDO", "OptionType": "CE", "ExpiryDate": "2024-07-25", "Close": 120.0},
                {"Date": "2024-07-08", "Symbol": "RELIANCE", "InstrumentType": "STF", "OptionType": "FF", "ExpiryDate": "2024-07-25", "Close": 3100.0},
                {"Date": "2024-07-08", "Symbol": "RELIANCE", "InstrumentType": "STO", "OptionType": "PE", "ExpiryDate": "2024-07-25", "Close": 40.0},
            ]
        ),
    )

    lc = LakeClient(lake_dir=tmp_path)

    # option_chain canonicalizes IDF/IDO/STF/STO
    chain_nifty = lc.option_chain("NIFTY", trade_date="2024-07-08")
    assert set(chain_nifty["InstrumentType"]) == {"FUTIDX", "OPTIDX"}
    chain_rel = lc.option_chain("RELIANCE", trade_date="2024-07-08")
    assert set(chain_rel["InstrumentType"]) == {"FUTSTK", "OPTSTK"}

    # futures() accepts FF as well as XX and canonicalizes InstrumentType
    fut_nifty = lc.futures("NIFTY", trade_date="2024-07-08")
    assert len(fut_nifty) == 1
    assert fut_nifty.iloc[0]["OptionType"] == "FF"
    assert fut_nifty.iloc[0]["InstrumentType"] == "FUTIDX"

    # continuous_futures() stitches both XX (Jul 5) and FF (Jul 8) via DuckDB
    cf_duck = lc.continuous_futures("NIFTY", start="2024-07-01", end="2024-07-10")
    assert len(cf_duck) == 2
    assert set(cf_duck["InstrumentType"]) == {"FUTIDX"}

    # continuous_futures() pandas fallback (when DuckDB fails) also stitches XX + FF
    lc.sql = MagicMock(side_effect=RuntimeError("force pandas fallback"))  # type: ignore[method-assign]
    cf_pd = lc.continuous_futures("NIFTY", start="2024-07-01", end="2024-07-10")
    assert len(cf_pd) == 2
    assert set(cf_pd["InstrumentType"]) == {"FUTIDX"}


def test_shareholding_coalesces_nullable_xbrl_columns_across_nse_and_bse(tmp_path: Path) -> None:
    _write_pq(
        tmp_path / "universe" / "security_master_unified.parquet",
        pd.DataFrame(
            [
                {
                    "symbol": "INFY",
                    "bse_code": "500209",
                    "isin": "INE009A01021",
                    "company_name": "Infosys",
                    "aliases_json": json.dumps(["INFY"]),
                }
            ]
        ),
    )
    _write_pq(
        tmp_path / "shareholding" / "nse_shareholding_summary.parquet",
        pd.DataFrame(
            [
                {
                    "Symbol": "INFY",
                    "QuarterEnd": "2024-03-31",
                    "PromoterPct": 14.71,
                    "MutualFundsPct": 19.2,
                    "PromoterPledgedPct": np.nan,
                    "PromoterPledgedShares": np.nan,
                }
            ]
        ),
    )
    _write_pq(
        tmp_path / "shareholding" / "bse_shareholding_history.parquet",
        pd.DataFrame(
            [
                {
                    "ScripCode": "500209",
                    "QuarterEnd": "31-03-2024",
                    "PromoterPct": 14.70,
                    "MutualFundsPct": np.nan,
                    "PromoterPledgedPct": 2.5,
                    "PromoterPledgedShares": 1250000.0,
                }
            ]
        ),
    )

    lc = LakeClient(lake_dir=tmp_path)
    sh = lc.shareholding("INFY")
    assert len(sh) == 1
    assert float(sh.iloc[0]["PromoterPct"]) == pytest.approx(14.71)  # NSE preferred
    assert float(sh.iloc[0]["MutualFundsPct"]) == pytest.approx(19.2)  # NSE XBRL preserved
    assert float(sh.iloc[0]["PromoterPledgedPct"]) == pytest.approx(2.5)  # coalesced from BSE
    assert float(sh.iloc[0]["PromoterPledgedShares"]) == pytest.approx(1250000.0)


# ---------------------------------------------------------------------------
# 5. Expanded _XBRL_FIELD_MAP & derived Total Debt
# ---------------------------------------------------------------------------


def test_expanded_xbrl_field_map_and_derived_total_debt(tmp_path: Path) -> None:
    expected_new_cols = {
        "MaterialCost_Cr",
        "StockInTradePurchases_Cr",
        "EmployeeCost_Cr",
        "OtherExpenses_Cr",
        "EPS_Rs",
        "InterestEarned_Cr",
        "InterestExpended_Cr",
        "OtherBankingIncome_Cr",
        "ProvisionsAndContingencies_Cr",
        "GrossNPA_Cr",
        "NetNPA_Cr",
        "GrossNPA_Pct",
        "NetNPA_Pct",
        "CapitalAdequacyRatio_Pct",
        "Deposits_Cr",
        "Advances_Cr",
        "EquityAttributableToOwners_Cr",
        "LongTermBorrowings_Cr",
        "ShortTermBorrowings_Cr",
        "LeaseLiabilitiesNonCurrent_Cr",
        "LeaseLiabilitiesCurrent_Cr",
        "Cash_Cr",
        "OtherBankBalances_Cr",
        "Inventories_Cr",
        "TradeReceivables_Cr",
        "TradePayables_Cr",
        "InvestmentProperty_Cr",
        "Goodwill_Cr",
        "IntangibleAssets_Cr",
        "EquityMethodInvestments_Cr",
        "IntangibleCapex_Cr",
        "DividendsPaid_Cr",
        "InterestPaid_Cr",
    }
    assert expected_new_cols.issubset(set(_XBRL_FIELD_MAP.keys()))

    _write_pq(
        tmp_path / "fundamentals" / "xbrl_financials.parquet",
        pd.DataFrame(
            [
                {
                    "Symbol": "TESTCO",
                    "PeriodType": "Annual",
                    "NatureOfReport": "Consolidated",
                    "PeriodEnd": "2024-03-31",
                    "MaterialCost_Cr": 50.0,
                    "EmployeeCost_Cr": 20.0,
                    "LongTermBorrowings_Cr": 300.0,
                    "ShortTermBorrowings_Cr": 100.0,
                    "Inventories_Cr": 40.0,
                    "TradeReceivables_Cr": 25.0,
                    "Goodwill_Cr": 15.0,
                    "GrossNPA_Pct": 1.25,
                    "DividendsPaid_Cr": -12.0,
                    "IntangibleCapex_Cr": -5.0,
                }
            ]
        ),
    )

    lc = LakeClient(lake_dir=tmp_path)
    inc = lc.fundamentals_yfinance("TESTCO", kind="income", freq="yearly")
    assert float(inc.loc["Cost Of Revenue"].iloc[0]) == pytest.approx(50.0 * 1e7)
    assert float(inc.loc["Employee Benefit Expense"].iloc[0]) == pytest.approx(20.0 * 1e7)

    bs = lc.fundamentals_yfinance("TESTCO", kind="balance_sheet", freq="yearly")
    assert float(bs.loc["Long Term Debt"].iloc[0]) == pytest.approx(300.0 * 1e7)
    assert float(bs.loc["Current Debt"].iloc[0]) == pytest.approx(100.0 * 1e7)
    # Derived Total Debt = 300 + 100 = 400 Cr
    assert float(bs.loc["Total Debt"].iloc[0]) == pytest.approx(400.0 * 1e7)
    assert float(bs.loc["Inventory"].iloc[0]) == pytest.approx(40.0 * 1e7)
    assert float(bs.loc["Accounts Receivable"].iloc[0]) == pytest.approx(25.0 * 1e7)
    assert float(bs.loc["Goodwill"].iloc[0]) == pytest.approx(15.0 * 1e7)
    assert float(bs.loc["Gross NPA Pct"].iloc[0]) == pytest.approx(1.25)

    cf = lc.fundamentals_yfinance("TESTCO", kind="cash_flow", freq="yearly")
    assert float(cf.loc["Cash Dividends Paid"].iloc[0]) == pytest.approx(-12.0 * 1e7)
    assert float(cf.loc["Purchase Of Intangibles"].iloc[0]) == pytest.approx(-5.0 * 1e7)
