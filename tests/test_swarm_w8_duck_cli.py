"""Offline unit tests for Wave 8 DuckDB views/pushdown, Ticker parity, and CLI."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest
import tomllib

from bfinance.cli import main as cli_main
from bfinance.config import reset_config
from bfinance.lake.client import LakeClient
from bfinance.ticker import Ticker


@pytest.fixture(autouse=True)
def _clean_config():
    reset_config()
    yield
    reset_config()


def _build_wave8_lake(tmp_path: Path) -> Path:
    """Create a full offline Parquet lake with Wave 6, indices, and shareholding tables."""
    for sub in ("macro", "mutual_funds", "reference", "derivatives", "indices", "shareholding"):
        (tmp_path / sub).mkdir(parents=True, exist_ok=True)

    # 1. macro/sovereign_yield_curve.parquet
    pd.DataFrame(
        {
            "date": pd.to_datetime(["2026-03-15", "2026-03-15"]),
            "tenor": ["1Y", "10Y"],
            "tenor_years": [1.0, 10.0],
            "yield_pct": [6.55, 7.01],
            "source": ["FBIL", "FBIL"],
        }
    ).to_parquet(tmp_path / "macro" / "sovereign_yield_curve.parquet", index=False)

    # 2. macro/india_cpi.parquet
    pd.DataFrame(
        {
            "period_month": ["2026-01", "2026-02"],
            "cpi_combined": [196.1, 196.8],
            "yoy_inflation_pct": [4.95, 4.80],
            "provisional": [False, True],
            "source": ["MOSPI", "MOSPI"],
        }
    ).to_parquet(tmp_path / "macro" / "india_cpi.parquet", index=False)

    # 3. mutual_funds/amfi_ter_map.parquet
    pd.DataFrame(
        {
            "as_of_date": ["2026-03-31", "2026-03-31"],
            "scheme_code": ["119550", "119551"],
            "scheme_name": [
                "Axis Bluechip Fund - Regular Plan - Growth",
                "Axis Bluechip Fund - Direct Plan - Growth",
            ],
            "amc": ["Axis Mutual Fund", "Axis Mutual Fund"],
            "plan_type": ["Regular", "Direct"],
            "isin_growth": ["INF846K01DP8", "INF846K01EW2"],
            "regular_ter_pct": [1.58, 1.58],
            "direct_ter_pct": [0.49, 0.49],
            "paired_scheme_code": ["119551", "119550"],
            "ter_spread_pct": [1.09, 1.09],
        }
    ).to_parquet(tmp_path / "mutual_funds" / "amfi_ter_map.parquet", index=False)

    # 4. mutual_funds/scheme_holdings_202603.parquet
    pd.DataFrame(
        {
            "scheme_code": ["119550", "119550"],
            "disclosure_month": ["202603", "202603"],
            "isin": ["INE002A01018", "INE040A01034"],
            "instrument_name": ["Reliance Industries Ltd", "HDFC Bank Ltd"],
            "weight_pct": [9.50, 8.20],
            "market_value_lakhs": [42500.0, 36800.0],
        }
    ).to_parquet(tmp_path / "mutual_funds" / "scheme_holdings_202603.parquet", index=False)

    # 5. reference/sec112a_fmv_2018.parquet
    pd.DataFrame(
        {
            "isin": ["INE002A01018", "INE009A01021"],
            "nse_symbol": ["RELIANCE", "INFY"],
            "bse_code": ["500325", "500209"],
            "fmv_inr": [965.0, 1150.25],
        }
    ).to_parquet(tmp_path / "reference" / "sec112a_fmv_2018.parquet", index=False)

    # 6. derivatives/iv_surface_2026.parquet
    pd.DataFrame(
        {
            "date": pd.to_datetime(["2026-03-27", "2026-03-30", "2026-03-31"]),
            "symbol": ["RELIANCE", "RELIANCE", "NIFTY"],
            "atm_iv": [22.4, 23.1, 13.8],
            "skew_25d": [1.8, 2.1, 2.4],
            "pcr_oi": [0.92, 0.98, 1.12],
            "max_pain_strike": [1400.0, 1420.0, 24500.0],
        }
    ).to_parquet(tmp_path / "derivatives" / "iv_surface_2026.parquet", index=False)

    # 7. indices/nifty_30y_ohlc_tri_pe.parquet + indices/ind_close_all_2026.parquet
    pd.DataFrame(
        {
            "Date": pd.to_datetime(["2026-03-25", "2026-03-26", "2026-03-27", "2026-03-26"]),
            "IndexName": ["NIFTY 50", "NIFTY 50", "NIFTY 50", "NIFTY BANK"],
            "Open": [24100.0, 24200.0, 24300.0, 51000.0],
            "High": [24250.0, 24350.0, 24450.0, 51500.0],
            "Low": [24050.0, 24150.0, 24250.0, 50900.0],
            "Close": [24200.0, 24300.0, 24400.0, 51400.0],
            "TRI": [35100.0, 35250.0, 35400.0, 68000.0],
        }
    ).to_parquet(tmp_path / "indices" / "nifty_30y_ohlc_tri_pe.parquet", index=False)

    pd.DataFrame(
        {
            "Date": pd.to_datetime(["2026-03-27", "2026-03-30", "2026-03-30"]),
            "IndexName": ["NIFTY 50", "NIFTY 50", "NIFTY BANK"],
            "Open": [24305.0, 24410.0, 51450.0],
            "High": [24460.0, 24550.0, 51800.0],
            "Low": [24260.0, 24390.0, 51300.0],
            "Close": [24415.0, 24520.0, 51750.0],
            "TRI": [35420.0, 35570.0, 68450.0],
        }
    ).to_parquet(tmp_path / "indices" / "ind_close_all_2026.parquet", index=False)

    # 8. shareholding/nse_shareholding_summary.parquet
    pd.DataFrame(
        {
            "Symbol": ["RELIANCE", "RELIANCE", "RELIANCE", "TCS"],
            "QuarterEnd": ["2025-06-30", "2025-09-30", "2025-12-31", "2025-12-31"],
            "PromoterPct": [50.30, 50.25, 50.11, 71.77],
            "TotalShares": [6765000000.0, 6766000000.0, 6767000000.0, 3618087518.0],
        }
    ).to_parquet(tmp_path / "shareholding" / "nse_shareholding_summary.parquet", index=False)

    return tmp_path


# ---------------------------------------------------------------------------
# 1. Wave 6 DuckDB Views & _read_parquet_safe(columns=...)
# ---------------------------------------------------------------------------


def test_wave6_duckdb_views_registered_and_queryable(tmp_path: Path) -> None:
    lake = LakeClient(lake_dir=_build_wave8_lake(tmp_path), lake_url="")
    try:
        tables = set(lake.sql("SHOW TABLES").iloc[:, 0].astype(str))
        expected_views = {
            "sovereign_yield_curve",
            "india_cpi",
            "amfi_ter_map",
            "scheme_holdings",
            "sec112a_fmv_2018",
            "iv_surface",
        }
        assert expected_views.issubset(tables)

        assert int(lake.sql("SELECT COUNT(*) AS n FROM sovereign_yield_curve").iloc[0]["n"]) == 2
        assert int(lake.sql("SELECT COUNT(*) AS n FROM india_cpi").iloc[0]["n"]) == 2
        assert int(lake.sql("SELECT COUNT(*) AS n FROM amfi_ter_map").iloc[0]["n"]) == 2
        assert int(lake.sql("SELECT COUNT(*) AS n FROM scheme_holdings").iloc[0]["n"]) == 2
        assert int(lake.sql("SELECT COUNT(*) AS n FROM sec112a_fmv_2018").iloc[0]["n"]) == 2
        assert int(lake.sql("SELECT COUNT(*) AS n FROM iv_surface").iloc[0]["n"]) == 3
    finally:
        lake.close()


def test_read_parquet_safe_column_projection(tmp_path: Path) -> None:
    lake_dir = _build_wave8_lake(tmp_path)
    pq_path = lake_dir / "macro" / "india_cpi.parquet"

    projected = LakeClient._read_parquet_safe(pq_path, columns=["period_month", "yoy_inflation_pct"])
    assert list(projected.columns) == ["period_month", "yoy_inflation_pct"]
    assert len(projected) == 2

    # Fallback path when an unknown column is requested alongside a valid one
    partial = LakeClient._read_parquet_safe(pq_path, columns=["period_month", "nonexistent_col"])
    assert list(partial.columns) == ["period_month"]
    assert len(partial) == 2


# ---------------------------------------------------------------------------
# 2. DuckDB Pushdown Parity vs Pandas Fallback in index_history
# ---------------------------------------------------------------------------


def test_index_history_duckdb_pushdown_matches_pandas_fallback(tmp_path: Path) -> None:
    lake = LakeClient(lake_dir=_build_wave8_lake(tmp_path), lake_url="")
    try:
        # DuckDB pushdown path (default when local + duckdb available)
        duck_df = lake.index_history("^NSEI", start="2026-03-26", end="2026-03-30")
        assert not duck_df.empty
        assert list(duck_df.index) == list(pd.to_datetime(["2026-03-26", "2026-03-27", "2026-03-30"]))
        # Overlapping 2026-03-27 must keep the daily partition row (24415.0)
        assert float(duck_df.loc[pd.Timestamp("2026-03-27"), "Close"]) == pytest.approx(24415.0)
        assert duck_df.attrs["bfinance_provenance"] == "bfinance_lake_indices"
        assert duck_df.attrs["bfinance_index_name"] == "NIFTY 50"

        # Pandas fallback path (simulating DuckDB unavailable)
        with patch.object(lake, "_index_history_duckdb", return_value=None):
            pandas_df = lake.index_history("^NSEI", start="2026-03-26", end="2026-03-30")

        pd.testing.assert_frame_equal(duck_df, pandas_df, check_dtype=True)
        assert duck_df.attrs == pandas_df.attrs

        # Seamless fallback if DuckDB raises ImportError
        with patch.object(lake, "_ensure_duck", side_effect=ImportError("no duckdb")):
            fallback_df = lake.index_history("NIFTY BANK", start="2026-03-25", end="2026-03-31")
        assert len(fallback_df) == 2
        assert fallback_df.attrs["bfinance_index_name"] == "NIFTY BANK"
    finally:
        lake.close()


# ---------------------------------------------------------------------------
# 3. Ticker.iv_surface() & Ticker.get_shares_full()
# ---------------------------------------------------------------------------


def test_ticker_iv_surface_and_get_shares_full_with_lake(tmp_path: Path) -> None:
    lake = LakeClient(lake_dir=_build_wave8_lake(tmp_path), lake_url="")
    try:
        t = Ticker("RELIANCE.NS", cache_ttl_hours=0)
        with patch("bfinance.lake.client.default_lake", return_value=lake):
            iv = t.iv_surface(start="2026-03-28", end="2026-03-31")
            assert len(iv) == 1
            assert float(iv.iloc[0]["atm_iv"]) == pytest.approx(23.1)
            assert iv.attrs["bfinance_provenance"] == "bfinance_lake_iv_surface"

            shares = t.get_shares_full(start="2025-07-01", end="2025-12-31")
            assert isinstance(shares, pd.Series)
            assert isinstance(shares.index, pd.DatetimeIndex)
            assert shares.dtype == np.float64
            assert len(shares) == 2
            assert list(shares.index) == list(pd.to_datetime(["2025-09-30", "2025-12-31"]))
            assert float(shares.iloc[-1]) == pytest.approx(6767000000.0)
            assert shares.attrs["bfinance_provenance"] == "bfinance_lake_shareholding"
    finally:
        lake.close()


def test_ticker_iv_surface_and_get_shares_full_fail_closed_on_empty_lake(tmp_path: Path) -> None:
    empty_lake = LakeClient(lake_dir=tmp_path / "empty_lake", lake_url="")
    try:
        t = Ticker("RELIANCE.NS", cache_ttl_hours=0)
        with patch("bfinance.lake.client.default_lake", return_value=empty_lake):
            iv = t.iv_surface()
            assert isinstance(iv, pd.DataFrame)
            assert iv.empty
            assert "atm_iv" in iv.columns
            assert "symbol" in iv.columns

            shares = t.get_shares_full()
            assert isinstance(shares, pd.Series)
            assert isinstance(shares.index, pd.DatetimeIndex)
            assert shares.empty
            assert shares.dtype == np.float64
    finally:
        empty_lake.close()


# ---------------------------------------------------------------------------
# 4. Standalone Pure-Python CLI
# ---------------------------------------------------------------------------


def test_cli_doctor_and_mf_offline(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    lake_dir = _build_wave8_lake(tmp_path)

    rc = cli_main(["doctor", "--lake-dir", str(lake_dir), "--json"])
    assert rc == 0
    doc_payload = json.loads(capsys.readouterr().out)
    assert doc_payload["mode"] == "local"
    assert doc_payload["ready"] is True
    assert "sovereign_yield_curve" in doc_payload["tables"]
    assert "iv_surface" in doc_payload["tables"]

    rc_mf = cli_main(
        ["mf", "119550", "--ter", "--holdings", "--lake-dir", str(lake_dir), "--json"]
    )
    assert rc_mf == 0
    mf_payload = json.loads(capsys.readouterr().out)
    assert mf_payload["scheme_code"] == "119550"
    assert mf_payload["isin"] == "INF846K01DP8"
    assert mf_payload["ter"]["regular_ter_pct"] == pytest.approx(1.58)
    assert mf_payload["ter"]["direct_ter_pct"] == pytest.approx(0.49)
    assert len(mf_payload["holdings"]) == 2
    assert mf_payload["holdings"][0]["instrument_name"] == "Reliance Industries Ltd"


def test_cli_history_and_quote_with_mocked_ticker(capsys: pytest.CaptureFixture[str]) -> None:
    hist_df = pd.DataFrame(
        {
            "Open": [2400.0, 2410.0],
            "High": [2425.0, 2435.0],
            "Low": [2390.0, 2405.0],
            "Close": [2415.0, 2430.0],
            "Volume": [1000000, 1200000],
        },
        index=pd.DatetimeIndex(["2026-03-27", "2026-03-30"], name="Date"),
    )
    fake_fi = SimpleNamespace(
        last_price=2430.0,
        previous_close=2415.0,
        open=2410.0,
        day_high=2435.0,
        day_low=2405.0,
        year_high=2600.0,
        year_low=2100.0,
        market_cap=16400000000000.0,
        currency="INR",
    )

    with (
        patch.object(Ticker, "history", return_value=hist_df),
        patch.object(Ticker, "fast_info", new_callable=lambda: property(lambda self: fake_fi)),
    ):
        rc_hist = cli_main(
            ["history", "RELIANCE.NS", "--start", "2026-03-27", "--end", "2026-03-30", "--json"]
        )
        assert rc_hist == 0
        rows = json.loads(capsys.readouterr().out)
        assert len(rows) == 2
        assert rows[-1]["Date"] == "2026-03-30"
        assert rows[-1]["Close"] == pytest.approx(2430.0)

        rc_quote = cli_main(["quote", "RELIANCE.NS", "--json"])
        assert rc_quote == 0
        q = json.loads(capsys.readouterr().out)
        assert q["symbol"] == "RELIANCE"
        assert q["last_price"] == pytest.approx(2430.0)
        assert q["previous_close"] == pytest.approx(2415.0)


def test_pyproject_registers_bfinance_script() -> None:
    pyproject_path = Path(__file__).resolve().parents[1] / "pyproject.toml"
    data = tomllib.loads(pyproject_path.read_text(encoding="utf-8"))
    assert data["project"]["scripts"]["bfinance"] == "bfinance.cli:main"
