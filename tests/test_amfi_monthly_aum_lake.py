"""Offline unit tests for LakeClient.amfi_monthly_aum() parity, DuckDB view, live fallback, and lake_only guard."""

from __future__ import annotations

from pathlib import Path
from unittest.mock import MagicMock, patch

import pandas as pd
import pytest

import bfinance
import bfinance.lake as lake_pkg
from bfinance.lake.client import LakeClient


def _write_pq(path: Path, df: pd.DataFrame) -> None:
    pytest.importorskip("pyarrow")
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path, index=False)


def _sample_amfi_aum_df() -> pd.DataFrame:
    return pd.DataFrame(
        [
            {
                "Date": "2025-07-01",
                "Category": "Large Cap Fund",
                "AUM_Cr": 350000.5,
                "NetFlow_Cr": 2100.25,
                "Folios": 14500000,
            },
            {
                "Date": "2025-07-01",
                "Category": "Liquid Fund",
                "AUM_Cr": 480000.0,
                "NetFlow_Cr": -5200.0,
                "Folios": 1800000,
            },
            {
                "Date": "2025-08-01",
                "Category": "Large Cap Fund",
                "AUM_Cr": 362000.0,
                "NetFlow_Cr": 2850.75,
                "Folios": 14750000,
            },
            {
                "Date": "2025-08-01",
                "Category": "Mid Cap Fund",
                "AUM_Cr": 395000.0,
                "NetFlow_Cr": 3400.0,
                "Folios": 19200000,
            },
            {
                "Date": "2025-09-01",
                "Category": "Small Cap Fund",
                "AUM_Cr": 310000.0,
                "NetFlow_Cr": 4100.0,
                "Folios": 22100000,
            },
        ]
    )


def test_local_parquet_read_date_and_category_filtering(tmp_path: Path) -> None:
    _write_pq(tmp_path / "mutual_funds" / "amfi_monthly_aum.parquet", _sample_amfi_aum_df())
    lc = LakeClient(lake_dir=tmp_path, lake_url="")

    # Full read keeps all categories per month (no date deduplication)
    full = lc.amfi_monthly_aum()
    assert len(full) == 5
    assert full.attrs["bfinance_provenance"] == "bfinance_lake_amfi_monthly_aum"

    # Case-insensitive substring category filter
    cap_only = lc.amfi_monthly_aum(category="large cap")
    assert len(cap_only) == 2
    assert set(cap_only["Category"]) == {"Large Cap Fund"}

    # Date filter with TZ-aware bounds (naive comparison)
    tz_start = pd.Timestamp("2025-08-01", tz="Asia/Kolkata")
    tz_end = pd.Timestamp("2025-08-31", tz="Asia/Kolkata")
    aug = lc.amfi_monthly_aum(start=tz_start, end=tz_end)
    assert len(aug) == 2
    assert set(aug["Category"]) == {"Large Cap Fund", "Mid Cap Fund"}
    assert set(aug["Date"]) == {pd.Timestamp("2025-08-01")}

    # Combined date + category filter
    aug_mid = lc.amfi_monthly_aum(start="2025-08-01", end="2025-08-31", category="mid")
    assert len(aug_mid) == 1
    assert aug_mid.iloc[0]["Category"] == "Mid Cap Fund"
    assert aug_mid.iloc[0]["AUM_Cr"] == pytest.approx(395000.0)

    # Inverted bounds return empty cleanly
    assert lc.amfi_monthly_aum(start="2025-09-01", end="2025-07-01").empty


def test_duckdb_view_amfi_monthly_aum(tmp_path: Path) -> None:
    pytest.importorskip("duckdb")
    _write_pq(tmp_path / "mutual_funds" / "amfi_monthly_aum.parquet", _sample_amfi_aum_df())
    lc = LakeClient(lake_dir=tmp_path, lake_url="")

    res = lc.sql(
        "SELECT Category, SUM(NetFlow_Cr) AS TotalNetFlow "
        "FROM amfi_monthly_aum "
        "WHERE Category = 'Large Cap Fund' "
        "GROUP BY Category"
    )
    assert len(res) == 1
    assert res.iloc[0]["Category"] == "Large Cap Fund"
    assert res.iloc[0]["TotalNetFlow"] == pytest.approx(4951.0)


def test_live_fallback_does_not_return_catalog_index_on_workbook_failure(tmp_path: Path) -> None:
    """When workbook parsing fails, amfi_monthly_aum() returns empty AUM schema instead of catalog idx_df."""
    lc = LakeClient(lake_dir=tmp_path, lake_url="")

    idx_frame = pd.DataFrame(
        {
            "Title": ["July 2026", "August 2026"],
            "FinancialYear": ["2026-27", "2026-27"],
            "HasWorkbook": [True, True],
            "ExcelUrl": [
                "https://portal.amfiindia.com/spages/am202607.xls",
                "https://portal.amfiindia.com/spages/am202608.xls",
            ],
            "PdfUrl": [None, None],
        },
        index=pd.DatetimeIndex(["2026-07-01", "2026-08-01"], name="Month"),
    )

    mock_mf_instance = MagicMock()
    mock_mf_instance.monthly_index.return_value = idx_frame
    mock_mf_instance.latest_workbook_url.return_value = "https://portal.amfiindia.com/spages/am202608.xls"
    mock_mf_instance.monthly_report.side_effect = RuntimeError("BIFF8 .xls unavailable")

    with patch("bfinance.flows.MutualFundClient", return_value=mock_mf_instance) as mf_cls:
        df = lc.amfi_monthly_aum(start="2026-08-01", end="2026-08-31")
        assert df.empty
        assert "Title" not in df.columns
        assert list(df.columns) == ["Date", "Category", "AUM_Cr", "NetFlow_Cr", "Folios"]
        assert lc._live_amfi_aum_cache is None
        assert mf_cls.call_count == 1


def test_live_fallback_workbook_caching_reload_and_ttl_expiry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    lc = LakeClient(lake_dir=tmp_path, lake_url="")

    idx_frame = pd.DataFrame(
        {
            "Title": ["August 2026"],
            "FinancialYear": ["2026-27"],
            "HasWorkbook": [True],
            "ExcelUrl": ["https://portal.amfiindia.com/spages/am202608.json"],
            "PdfUrl": [None],
        },
        index=pd.DatetimeIndex(["2026-08-01"], name="Month"),
    )
    report_frame = pd.DataFrame(
        {
            "Schemes": [32, 41],
            "Folios": [15000000, 1200000],
            "FundsMobilised": [5000.0, 9000.0],
            "RepurchaseRedemption": [3000.0, 8500.0],
            "NetFlow": [2000.0, 500.0],
        },
        index=pd.Index(["Large Cap Fund", "Liquid Fund"], name="Category"),
    )
    report_frame.attrs["bfinance_as_of"] = "2026-08-01"

    mock_mf_instance = MagicMock()
    mock_mf_instance.monthly_index.return_value = idx_frame
    mock_mf_instance.latest_workbook_url.return_value = "https://portal.amfiindia.com/spages/am202608.json"
    mock_mf_instance.monthly_report.return_value = report_frame

    now = [1000.0]
    monkeypatch.setattr("bfinance.lake.client.time.monotonic", lambda: now[0])

    with patch("bfinance.flows.MutualFundClient", return_value=mock_mf_instance) as mf_cls:
        df = lc.amfi_monthly_aum(start="2026-08-01", end="2026-08-31")
        assert len(df) == 2
        assert mf_cls.call_count == 1

        # Second call within TTL hits in-memory cache
        df2 = lc.amfi_monthly_aum(category="liquid")
        assert len(df2) == 1
        assert mf_cls.call_count == 1

        # Expiry past TTL triggers fresh fetch
        now[0] += lc._live_public_cache_ttl + 5.0
        df3 = lc.amfi_monthly_aum(start="2026-08-01")
        assert len(df3) == 2
        assert mf_cls.call_count == 2

        # reload() also clears the in-memory live cache immediately
        lc.reload()
        df4 = lc.amfi_monthly_aum(start="2026-08-01")
        assert len(df4) == 2
        assert mf_cls.call_count == 3


def test_live_fallback_parsed_workbook_and_category_filter(tmp_path: Path) -> None:
    lc = LakeClient(lake_dir=tmp_path, lake_url="")

    idx_frame = pd.DataFrame(
        {
            "Title": ["August 2026"],
            "FinancialYear": ["2026-27"],
            "HasWorkbook": [True],
            "ExcelUrl": ["https://portal.amfiindia.com/spages/am202608.json"],
            "PdfUrl": [None],
        },
        index=pd.DatetimeIndex(["2026-08-01"], name="Month"),
    )
    report_frame = pd.DataFrame(
        {
            "Schemes": [32, 41],
            "Folios": [15000000, 1200000],
            "FundsMobilised": [5000.0, 9000.0],
            "RepurchaseRedemption": [3000.0, 8500.0],
            "NetFlow": [2000.0, 500.0],
        },
        index=pd.Index(["Large Cap Fund", "Liquid Fund"], name="Category"),
    )
    report_frame.attrs["bfinance_as_of"] = "2026-08-01"

    mock_mf_instance = MagicMock()
    mock_mf_instance.monthly_index.return_value = idx_frame
    mock_mf_instance.latest_workbook_url.return_value = "https://portal.amfiindia.com/spages/am202608.json"
    mock_mf_instance.monthly_report.return_value = report_frame

    with patch("bfinance.flows.MutualFundClient", return_value=mock_mf_instance):
        df = lc.amfi_monthly_aum(start="2026-08-01", end="2026-08-31", category="liquid")
        assert len(df) == 1
        assert df.iloc[0]["Category"] == "Liquid Fund"
        assert df.iloc[0]["NetFlow"] == pytest.approx(500.0)
        assert df.iloc[0]["Month"] == pd.Timestamp("2026-08-01")
        assert df.attrs["bfinance_provenance"] == "bfinance_live_amfi_monthly_aum"


def test_live_fallback_returns_empty_cleanly_on_offline_error(tmp_path: Path) -> None:
    lc = LakeClient(lake_dir=tmp_path, lake_url="")
    mock_mf_instance = MagicMock()
    mock_mf_instance.monthly_index.side_effect = OSError("network unreachable")
    mock_mf_instance.latest_workbook_url.side_effect = OSError("network unreachable")

    with patch("bfinance.flows.MutualFundClient", return_value=mock_mf_instance):
        df = lc.amfi_monthly_aum(start="2026-01-01")

    assert df.empty


def test_lake_only_policy_blocks_live_amfi_http(tmp_path: Path) -> None:
    lc = LakeClient(lake_dir=tmp_path, lake_url="")

    with patch("bfinance.flows.MutualFundClient") as mf_cls, patch("bfinance.lake.client.httpx.Client") as http_cls:
        with bfinance.policy("lake_only"):
            df = lc.amfi_monthly_aum(start="2026-01-01", category="equity")

    assert df.empty
    mf_cls.assert_not_called()
    http_cls.assert_not_called()


def test_top_level_and_lake_package_exports(tmp_path: Path) -> None:
    assert "amfi_monthly_aum" in bfinance.__all__
    assert "amfi_monthly_aum" in lake_pkg.__all__
    assert bfinance.amfi_monthly_aum is lake_pkg.amfi_monthly_aum

    _write_pq(tmp_path / "mutual_funds" / "amfi_monthly_aum.parquet", _sample_amfi_aum_df())
    bfinance.reset_config()
    lake_pkg.reset_default_lake()
    try:
        bfinance.configure(lake_dir=str(tmp_path), lake_url="", policy="lake_only")
        df = bfinance.amfi_monthly_aum(category="small cap")
        assert len(df) == 1
        assert df.iloc[0]["Category"] == "Small Cap Fund"
    finally:
        lake_pkg.reset_default_lake()
        bfinance.reset_config()


def test_p0_1_fetch_live_amfi_uses_first_col_safely() -> None:
    """P0-1: _fetch_live_amfi_monthly_aum extracts ExcelUrl via _first_col when present."""
    idx_df = pd.DataFrame(
        [
            {"Month": "2026-01", "HasWorkbook": False, "ExcelUrl": None},
            {"Month": "2026-02", "HasWorkbook": True, "ExcelUrl": "https://example.invalid/aum.xlsx"},
        ]
    )
    parsed_df = pd.DataFrame([{"Month": "2026-02", "Category": "Equity", "AUM_Cr": 12345.0}])

    fake_mf_client = MagicMock()
    fake_mf_client.monthly_index.return_value = idx_df
    fake_mf_client.transport.return_value = MagicMock(ok=True, content=b"fake-xlsx")

    fake_flows = MagicMock()
    fake_flows.MutualFundClient.return_value = fake_mf_client
    fake_flows.parse_amfi_monthly_workbook.return_value = parsed_df

    with LakeClient(lake_dir=None, lake_url=None) as client:
        with patch.dict("sys.modules", {"bfinance.flows": fake_flows}):
            with patch("bfinance.flows", fake_flows, create=True):
                res = client._fetch_live_amfi_monthly_aum()

    assert not res.empty
    assert float(res.iloc[0]["AUM_Cr"]) == 12345.0
    fake_mf_client.transport.assert_called_once_with("https://example.invalid/aum.xlsx")
