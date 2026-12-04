"""Stage 2B regression & live-data tests for bfinance.lake.LakeClient."""

from __future__ import annotations

import json
from pathlib import Path

import httpx
import numpy as np
import pandas as pd
import pytest

pl = pytest.importorskip("polars")
pa = pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")

from bfinance.lake.client import LakeClient, _apply_adjustments, _first_col


def _write_pq(path: Path, df: pd.DataFrame) -> None:
    pytest.importorskip("pyarrow")
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path, index=False)


def _build_local_lake(root: Path) -> Path:
    """Create a minimal multi-table local Parquet lake covering Stage 2B edge cases."""
    # Security master + transitive rename chain (ZOMATO -> ETERNAL, M&M, RELIANCE + 6 BSE stocks)
    _write_pq(
        root / "universe" / "security_master_unified.parquet",
        pd.DataFrame(
            [
                {
                    "symbol": "RELIANCE",
                    "bse_code": "500325",
                    "isin": "INE002A01018",
                    "company_name": "Reliance Industries Ltd",
                    "aliases_json": json.dumps(["RELIANCE"]),
                    "primary_exchange": "NSE",
                },
                {
                    "symbol": "ETERNAL",
                    "bse_code": "543320",
                    "isin": "INE758T01015",
                    "company_name": "Eternal Ltd",
                    "aliases_json": json.dumps(["ETERNAL"]),
                    "primary_exchange": "NSE",
                },
                {
                    "symbol": "M&M",
                    "bse_code": "500520",
                    "isin": "INE101A01026",
                    "company_name": "Mahindra & Mahindra Ltd",
                    "aliases_json": json.dumps(["M&M"]),
                    "primary_exchange": "NSE",
                },
            ]
            + [
                {
                    "symbol": f"STK{i}",
                    "bse_code": f"50000{i}",
                    "isin": f"INE000A0100{i}",
                    "company_name": f"Stock {i}",
                    "aliases_json": json.dumps([f"STK{i}"]),
                    "primary_exchange": "NSE",
                }
                for i in range(1, 7)
            ]
        ),
    )
    _write_pq(
        root / "universe" / "nse_symbol_changes.parquet",
        pd.DataFrame(
            [
                {"CompanyName": "Eternal Ltd", "OldSymbol": "ZOMATO", "NewSymbol": "ETERNAL", "ChangeDate": "2025-04-09"},
            ]
        ),
    )

    # Equities NSE 2024 (ZOMATO) & 2025 (ETERNAL, RELIANCE, M&M)
    _write_pq(
        root / "equities" / "nse_cm_2024.parquet",
        pd.DataFrame(
            [
                {"Date": pd.Timestamp("2024-12-30"), "Symbol": "ZOMATO", "Series": "EQ", "Open": 270.0, "High": 275.0, "Low": 268.0, "Close": 272.0, "Volume": 1000},
                {"Date": pd.Timestamp("2024-12-31"), "Symbol": "ZOMATO", "Series": "EQ", "Open": 272.0, "High": 278.0, "Low": 270.0, "Close": 276.0, "Volume": 1200},
            ]
        ),
    )
    _write_pq(
        root / "equities" / "nse_cm_2025.parquet",
        pd.DataFrame(
            [
                {"Date": pd.Timestamp("2025-01-02"), "Symbol": "ETERNAL", "Series": "EQ", "Open": 277.0, "High": 282.0, "Low": 275.0, "Close": 280.0, "Volume": 1500},
                {"Date": pd.Timestamp("2025-01-02"), "Symbol": "RELIANCE", "Series": "EQ", "Open": 1200.0, "High": 1220.0, "Low": 1195.0, "Close": 1215.0, "Volume": 5000},
                {"Date": pd.Timestamp("2025-01-02"), "Symbol": "M&M", "Series": "EQ", "Open": 3000.0, "High": 3050.0, "Low": 2990.0, "Close": 3040.0, "Volume": 2000},
            ]
        ),
    )

    # Equities BSE 2025 keyed by InstrumentId (for panel > 5 BSE batch test)
    _write_pq(
        root / "equities" / "bse_cm_2025.parquet",
        pd.DataFrame(
            [
                {
                    "Date": pd.Timestamp("2025-01-02"),
                    "InstrumentId": f"50000{i}",
                    "Symbol": f"BSENAME{i}",
                    "Open": 100.0 + i,
                    "High": 105.0 + i,
                    "Low": 99.0 + i,
                    "Close": 102.0 + i,
                    "Volume": 100 * i,
                }
                for i in range(1, 7)
            ]
        ),
    )

    # FII/DII with both lowercase 'date' and canonical 'Date' (triggers DuckDB Date_1 collision)
    _write_pq(
        root / "flows" / "cash_fii_dii_flows.parquet",
        pd.DataFrame(
            [
                {"buyValue": 16000.0, "category": "DII", "date": "02-Jan-2025", "netValue": 500.0, "sellValue": 15500.0, "Date": pd.Timestamp("2025-01-02")},
                {"buyValue": 14000.0, "category": "FII/FPI", "date": "02-Jan-2025", "netValue": -300.0, "sellValue": 14300.0, "Date": pd.Timestamp("2025-01-02")},
            ]
        ),
    )

    # BSE corporate actions with both 'exdate' and 'ExDate' (triggers DuckDB ExDate_1 collision)
    _write_pq(
        root / "actions" / "bse_corporate_actions.parquet",
        pd.DataFrame(
            [
                {"scrip_code": "500325", "exdate": "14 Aug 2025", "ExDate": pd.Timestamp("2025-08-14"), "ActionType": "DIVIDEND", "DividendPerShareRs": 5.5, "ShareMultiplier": 1.0},
                {"scrip_code": "500325", "exdate": "01 Sep 2025", "ExDate": pd.Timestamp("2025-09-01"), "ActionType": "OTHER", "DividendPerShareRs": 0.0, "ShareMultiplier": 1.0},
                {"scrip_code": "500325", "exdate": "02 Sep 2025", "ExDate": pd.Timestamp("2025-09-02"), "ActionType": "SKIP_NON_EQUITY", "DividendPerShareRs": 10.0, "ShareMultiplier": 1.0},
            ]
        ),
    )

    # NSE corporate actions
    _write_pq(
        root / "actions" / "nse_corporate_actions.parquet",
        pd.DataFrame(
            [
                {"symbol": "RELIANCE", "ExDate": pd.Timestamp("2025-08-14"), "ActionType": "DIVIDEND", "DividendPerShareRs": 5.5, "ShareMultiplier": 1.0},
            ]
        ),
    )

    # F&O 2025 with both CE/PE options and XX futures (date32 Date column to test filter fallback)
    _write_pq(
        root / "derivatives" / "nse_fo_2025.parquet",
        pd.DataFrame(
            [
                {"Date": pd.Timestamp("2025-01-02").date(), "Symbol": "NIFTY", "OptionType": "XX", "ExpiryDate": pd.Timestamp("2025-01-30"), "StrikePrice": 0.0, "Close": 24100.0},
                {"Date": pd.Timestamp("2025-01-02").date(), "Symbol": "NIFTY", "OptionType": "XX", "ExpiryDate": pd.Timestamp("2025-02-27"), "StrikePrice": 0.0, "Close": 24250.0},
                {"Date": pd.Timestamp("2025-01-02").date(), "Symbol": "NIFTY", "OptionType": "CE", "ExpiryDate": pd.Timestamp("2025-01-30"), "StrikePrice": 24000.0, "Close": 250.0},
                {"Date": pd.Timestamp("2025-01-02").date(), "Symbol": "RELIANCE", "OptionType": "XX", "ExpiryDate": pd.Timestamp("2025-01-30"), "StrikePrice": 0.0, "Close": 1220.0},
            ]
        ),
    )

    # AMFI mutual funds with int64 SchemeCode (tests _read_parquet_safe str vs int filter fallback)
    _write_pq(
        root / "mutual_funds" / "amfi_nav_2025.parquet",
        pd.DataFrame(
            [
                {"Date": pd.Timestamp("2025-01-02"), "SchemeCode": 122639, "SchemeName": "Parag Parikh Flexi Cap", "AMC": "PPFAS", "Category": "Equity", "NAV": 80.5},
                {"Date": pd.Timestamp("2025-01-03"), "SchemeCode": 122639, "SchemeName": "Parag Parikh Flexi Cap", "AMC": "PPFAS", "Category": "Equity", "NAV": 81.2},
                {"Date": pd.Timestamp("2025-01-02"), "SchemeCode": 999999, "SchemeName": "Other Fund", "AMC": "Other", "Category": "Debt", "NAV": 10.0},
            ]
        ),
    )

    # Indices with a zero Close to verify factor_returns zero-Inf guard
    _write_pq(
        root / "indices" / "nifty_30y_ohlc_tri_pe.parquet",
        pd.DataFrame(
            [
                {"Date": pd.Timestamp("2025-01-01"), "IndexName": "NIFTY 500", "Close": 0.0, "TRI": 0.0},
                {"Date": pd.Timestamp("2025-01-02"), "IndexName": "NIFTY 500", "Close": 22000.0, "TRI": 30000.0},
                {"Date": pd.Timestamp("2025-01-03"), "IndexName": "NIFTY 500", "Close": 22220.0, "TRI": 30300.0},
                {"Date": pd.Timestamp("2025-01-02"), "IndexName": "NIFTY 50", "Close": 24000.0, "TRI": 35000.0},
                {"Date": pd.Timestamp("2025-01-03"), "IndexName": "NIFTY 50", "Close": 24120.0, "TRI": 35175.0},
            ]
        ),
    )

    # Fundamentals (XBRL)
    _write_pq(
        root / "fundamentals" / "xbrl_financials.parquet",
        pd.DataFrame(
            [
                {"Symbol": "RELIANCE", "PeriodType": "Annual", "PeriodEnd": "2025-03-31", "Revenue_Cr": 900000.0, "PAT_Cr": 70000.0},
            ]
        ),
    )

    # Screener snapshot
    _write_pq(
        root / "snapshots" / "market_screener_latest.parquet",
        pd.DataFrame(
            [
                {"Symbol": "RELIANCE", "Date": pd.Timestamp("2025-01-02"), "Close": 1215.0, "Volume": 5000},
                {"Symbol": "M&M", "Date": pd.Timestamp("2025-01-02"), "Close": 3040.0, "Volume": 2000},
            ]
        ),
    )
    return root


# ------------------------------------------------------------------ Offline / Local Parquet Regression Tests


def test_sql_arrow_and_sql_polars_duckdb2_compatibility(tmp_path: Path) -> None:
    lake = _build_local_lake(tmp_path / "lake")
    with LakeClient(lake_dir=lake, lake_url=None) as client:
        tbl = client.sql_arrow("SELECT Symbol, Close FROM screener WHERE Close > ? ORDER BY Symbol", [1000.0])
        assert isinstance(tbl, pa.Table)
        assert tbl.num_rows == 2
        assert tbl.column("Symbol").to_pylist() == ["M&M", "RELIANCE"]

        pldf = client.sql_polars("SELECT Symbol, Close FROM screener WHERE Close > ? ORDER BY Symbol", [2000.0])
        assert isinstance(pldf, pl.DataFrame)
        assert pldf.shape == (1, 2)
        assert pldf["Symbol"].to_list() == ["M&M"]


def test_duckdb_date1_and_exdate1_view_and_method_deduplication(tmp_path: Path) -> None:
    lake = _build_local_lake(tmp_path / "lake")
    with LakeClient(lake_dir=lake, lake_url=None) as client:
        # DuckDB views must expose Date / ExDate, never Date_1 / ExDate_1
        fii_sql = client.sql("SELECT * FROM fii_dii")
        assert "Date" in fii_sql.columns
        assert "Date_1" not in fii_sql.columns
        assert "date" not in fii_sql.columns

        bse_sql = client.sql("SELECT * FROM actions_bse")
        assert "ExDate" in bse_sql.columns
        assert "ExDate_1" not in bse_sql.columns
        assert "exdate" not in bse_sql.columns

        # Python methods also deduplicate & preserve datetime64[ns]
        fii = client.fii_dii_flows()
        assert len(fii) == 2
        assert str(fii.index.dtype) == "datetime64[ns]"
        assert "date" not in fii.columns and "Date_1" not in fii.columns

        # .BO tag routes corporate_actions to BSE and filters non-adjusting + SKIP_NON_EQUITY
        ca_bse = client.corporate_actions("500325.BO")
        assert len(ca_bse) == 1
        assert ca_bse.iloc[0]["ActionType"] == "DIVIDEND"
        assert "ExDate_1" not in ca_bse.columns and "exdate" not in ca_bse.columns

        ca_bse_all = client.corporate_actions("500325.BO", include_non_adjusting=True)
        assert len(ca_bse_all) == 2  # DIVIDEND + OTHER; SKIP_NON_EQUITY excluded


def test_first_col_prefers_exact_case_over_lowercase_collision() -> None:
    df = pd.DataFrame({"Date": [1], "date": ["bad"]})
    assert _first_col(df, ("Date", "TradeDate")) == "Date"


def test_read_parquet_safe_filter_fallback_never_returns_unfiltered_rows(tmp_path: Path) -> None:
    lake = _build_local_lake(tmp_path / "lake")
    with LakeClient(lake_dir=lake, lake_url=None) as client:
        # int64 SchemeCode queried with str "122639" must NOT leak SchemeCode 999999
        mf = client.mutual_fund("122639", start="2025-01-01", end="2025-01-31")
        assert len(mf) == 2
        assert set(mf["SchemeCode"].unique()) == {122639}
        assert str(mf.index.dtype) == "datetime64[ns]"

        # date32 Date column in nse_fo_2025 queried with trade_date must filter strictly
        oc = client.option_chain("NIFTY", trade_date="2025-01-02")
        assert len(oc) == 3
        assert set(oc["Symbol"].unique()) == {"NIFTY"}


def test_futures_and_financials_methods_local(tmp_path: Path) -> None:
    lake = _build_local_lake(tmp_path / "lake")
    with LakeClient(lake_dir=lake, lake_url=None) as client:
        fut = client.futures("NIFTY", trade_date="2025-01-02")
        assert len(fut) == 2
        assert set(fut["OptionType"].unique()) == {"XX"}
        assert fut.attrs["bfinance_provenance"] == "bfinance_lake_futures"

        fin = client.financials("RELIANCE")
        assert len(fin) == 1
        assert float(fin.iloc[0]["Revenue_Cr"]) == 900000.0


def test_transitive_rename_stitching_and_special_symbols_local(tmp_path: Path) -> None:
    lake = _build_local_lake(tmp_path / "lake")
    with LakeClient(lake_dir=lake, lake_url=None) as client:
        h_z = client.history("ZOMATO", start="2024-01-01", end="2025-12-31")
        h_e = client.history("ETERNAL", start="2024-01-01", end="2025-12-31")
        assert len(h_z) == 3
        assert h_z.equals(h_e)
        assert str(h_z.index.dtype) == "datetime64[ns]"

        h_mm = client.history("M&M.NS", start="2025-01-01", end="2025-12-31")
        assert len(h_mm) == 1
        assert float(h_mm.iloc[0]["Close"]) == 3040.0


def test_start_gt_end_and_future_years_return_empty_cleanly(tmp_path: Path) -> None:
    lake = _build_local_lake(tmp_path / "lake")
    with LakeClient(lake_dir=lake, lake_url=None) as client:
        # start > end across date-ranged methods
        assert client.history("RELIANCE", start="2025-06-01", end="2025-01-01").empty
        assert client.index_history("NIFTY 50", start="2025-06-01", end="2025-01-01").empty
        assert client.factor_returns(start="2025-06-01", end="2025-01-01").empty
        assert client.mutual_fund("122639", start="2025-06-01", end="2025-01-01").empty
        assert client.fii_dii_flows(start="2025-06-01", end="2025-01-01").empty
        assert client.participant_oi(start="2025-06-01", end="2025-01-01").empty
        assert client.participant_vol(start="2025-06-01", end="2025-01-01").empty
        assert client.continuous_futures("NIFTY", start="2025-06-01", end="2025-01-01").empty
        td_inv = client.trading_days(start="2025-06-01", end="2025-01-01")
        assert len(td_inv) == 0 and str(td_inv.dtype) == "datetime64[ns]"

        # panel start > end across all return types
        assert client.panel(["RELIANCE"], start="2025-06-01", end="2025-01-01", return_type="pandas").empty
        assert len(client.panel(["RELIANCE"], start="2025-06-01", end="2025-01-01", return_type="polars")) == 0
        assert client.panel(["RELIANCE"], start="2025-06-01", end="2025-01-01", return_type="arrow").num_rows == 0

        # Nonexistent future years 2099-2100 return empty cleanly (no DuckDB IOException)
        assert client.history("RELIANCE", start="2099-01-01", end="2100-12-31").empty
        assert client.continuous_futures("NIFTY", start="2099-01-01", end="2100-12-31").empty
        assert client.mutual_fund("122639", start="2099-01-01", end="2100-12-31").empty
        assert client.option_chain("NIFTY", trade_date="2099-01-15").empty
        assert client.futures("NIFTY", trade_date="2099-01-15").empty


def test_zero_inf_leaks_in_adjuster_and_factor_returns(tmp_path: Path) -> None:
    # Corrupted split/dividend inputs (0, -2, inf) must never leak Inf
    ohlcv = pd.DataFrame(
        [
            {"Date": pd.Timestamp("2025-01-01", tz="UTC"), "Open": 100.0, "High": 105.0, "Low": 98.0, "Close": 102.0, "Volume": 1000.0},
            {"Date": pd.Timestamp("2025-01-02", tz="UTC"), "Open": 102.0, "High": 108.0, "Low": 101.0, "Close": 106.0, "Volume": 1500.0},
        ]
    )
    bad_actions = pd.DataFrame(
        [
            {"ExDate_1": pd.Timestamp("2025-01-02"), "DividendPerShareRs": float("inf"), "ShareMultiplier": 0.0},
            {"ExDate_1": pd.Timestamp("2025-01-02"), "DividendPerShareRs": -5.0, "ShareMultiplier": float("-inf")},
        ]
    )
    adj = _apply_adjustments(ohlcv, bad_actions, mode="total_return")
    for col in adj.select_dtypes(include=[np.number]).columns:
        assert not np.isinf(adj[col].to_numpy(dtype=float, na_value=np.nan)).any()

    # factor_returns with zero index level must never produce Inf
    lake = _build_local_lake(tmp_path / "lake")
    with LakeClient(lake_dir=lake, lake_url=None) as client:
        fr = client.factor_returns(start="2025-01-01", end="2025-01-05")
        assert str(fr.index.dtype) == "datetime64[ns]"
        for col in fr.select_dtypes(include=[np.number]).columns:
            assert not np.isinf(fr[col].to_numpy(dtype=float, na_value=np.nan)).any()


def test_panel_bse_batch_and_return_types(tmp_path: Path) -> None:
    lake = _build_local_lake(tmp_path / "lake")
    bse_tickers = [f"50000{i}.BO" for i in range(1, 7)]  # len == 6 triggers local batch path
    with LakeClient(lake_dir=lake, lake_url=None) as client:
        p_pd = client.panel(bse_tickers, start="2025-01-01", end="2025-01-10", return_type="pandas")
        assert p_pd.shape == (1, 6)
        assert str(p_pd.index.dtype) == "datetime64[ns]"

        p_pl = client.panel(bse_tickers, start="2025-01-01", end="2025-01-10", return_type="polars")
        assert isinstance(p_pl, pl.DataFrame)
        assert p_pl.shape == (1, 7)  # Date + 6 symbols

        p_ar = client.panel(bse_tickers, start="2025-01-01", end="2025-01-10", return_type="arrow")
        assert isinstance(p_ar, pa.Table)
        assert p_ar.num_rows == 1 and p_ar.num_columns == 7


# ------------------------------------------------------------------ Live Smoke Test Against datalake-latest


@pytest.mark.live
def test_live_datalake_latest_core_parity() -> None:
    """Live smoke check against GitHub Releases datalake-latest (skips if network unavailable)."""
    with LakeClient(lake_dir=None) as client:
        try:
            idx = client._load_remote_index("nse")
        except httpx.HTTPError:
            idx = {}
        if not idx:
            pytest.skip("Remote datalake-latest unreachable in this environment")

        # Transitive rename stitching + reverse aliases
        ident_et = client.resolve("ETERNAL")
        assert "ZOMATO" in ident_et.aliases
        h_z = client.history("ZOMATO", start="2024-06-01", end="2025-06-30")
        h_e = client.history("ETERNAL", start="2024-06-01", end="2025-06-30")
        assert not h_z.empty and h_z.equals(h_e)
        assert str(h_z.index.dtype) == "datetime64[ns]"

        # Suffix & ampersand handling
        assert not client.history("RELIANCE.NS", start="2025-01-01", end="2025-01-31").empty
        assert not client.history("500325.BO", start="2025-01-01", end="2025-01-31").empty
        assert not client.history("M&M", start="2025-01-01", end="2025-01-31").empty

        # Future years & start > end
        assert client.history("RELIANCE", start="2099-01-01", end="2100-12-31").empty
        assert client.history("RELIANCE", start="2025-06-01", end="2025-01-01").empty

        # New/fixed methods: futures, financials, fii_dii_flows, corporate_actions
        fut = client.futures("NIFTY")
        assert not fut.empty and set(fut["OptionType"].unique()) == {"XX"}
        fin = client.financials("RELIANCE")
        assert not fin.empty
        fii = client.fii_dii_flows()
        assert not fii.empty and str(fii.index.dtype) == "datetime64[ns]"
        assert "Date_1" not in fii.columns and "date" not in fii.columns
        ca_bse = client.corporate_actions("500325.BO")
        assert not ca_bse.empty and "ExDate_1" not in ca_bse.columns and "exdate" not in ca_bse.columns

        # panel return types
        p_pl = client.panel(["RELIANCE", "TCS"], start="2025-01-01", end="2025-01-15", return_type="polars")
        p_ar = client.panel(["RELIANCE", "TCS"], start="2025-01-01", end="2025-01-15", return_type="arrow")
        assert isinstance(p_pl, pl.DataFrame) and len(p_pl) > 0
        assert isinstance(p_ar, pa.Table) and p_ar.num_rows > 0
