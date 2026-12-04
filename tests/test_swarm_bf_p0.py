"""Regression tests for swarm task BF-P0."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any
from unittest.mock import MagicMock, patch

import httpx
import pandas as pd
import pytest

import bfinance as bf
from bfinance.lake.client import LakeClient
from bfinance.market.fast_info import FastInfo
from bfinance.models.company import CompanyProfile, TopRatios
from bfinance.screens import Screen

TESTS_DIR = Path(__file__).resolve().parent


def _load_test_module(filename: str) -> ModuleType:
    path = TESTS_DIR / filename
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_p0_1_impossible_branches_zero_offenders() -> None:
    """P0-1: lake/client.py uses _first_col so test_impossible_branches reports 0 offenders."""
    mod = _load_test_module("test_impossible_branches.py")
    offenders, seen = mod.dead_guards_in_tree()
    assert seen > 0
    assert offenders == [], f"Unexpected impossible-branch offenders: {offenders}"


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


def test_p0_2_live_datalake_test_has_live_marker_and_handles_http_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-2: test_live_datalake_latest_core_parity is marked live and skips cleanly on httpx.HTTPError."""
    mod = _load_test_module("test_stage2b_lake_client_live.py")
    fn = mod.test_live_datalake_latest_core_parity

    marks = [m.name for m in getattr(fn, "pytestmark", [])]
    assert "live" in marks

    def _boom(self: LakeClient, exchange: str = "nse") -> Any:
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(LakeClient, "_load_remote_index", _boom)
    with pytest.raises(pytest.skip.Exception):
        fn()


def test_p1_1_fast_info_index_quote_type_and_year_extrema() -> None:
    """P1-1: FastInfo returns INDEX for ^-prefixed symbols and derives year_high/year_low from history."""
    idx_profile = CompanyProfile(
        company_id="0",
        symbol="^NSEI",
        name="NIFTY 50 Index",
        ratios=TopRatios(current_price=24500.0, high_52w=None, low_52w=None),
    )
    hist_ohlc = pd.DataFrame(
        {
            "High": [24800.0, 25123.5, 24900.0],
            "Low": [23900.0, 23456.25, 24100.0],
            "Close": [24200.0, 24700.0, 24500.0],
        }
    )
    fi_idx = FastInfo(idx_profile, history=hist_ohlc)
    assert fi_idx.quote_type == "INDEX"
    assert fi_idx.year_high == 25123.5
    assert fi_idx.year_low == 23456.25

    # Close-only fallback when High/Low columns are absent
    hist_close_only = pd.DataFrame({"Close": [21000.0, 25500.0, 23000.0]})
    fi_close = FastInfo(idx_profile, history=hist_close_only)
    assert fi_close.year_high == 25500.0
    assert fi_close.year_low == 21000.0

    # Explicit Screener 52w ratios take precedence over history
    eq_profile = CompanyProfile(
        company_id="1",
        symbol="RELIANCE",
        name="Reliance Industries Ltd",
        ratios=TopRatios(current_price=1300.0, high_52w=1608.0, low_52w=1114.0),
    )
    fi_eq = FastInfo(eq_profile, history=hist_ohlc)
    assert fi_eq.quote_type == "EQUITY"
    assert fi_eq.year_high == 1608.0
    assert fi_eq.year_low == 1114.0

    # Empty/None history yields None when ratios are missing
    assert FastInfo(idx_profile, history=None).year_high is None
    assert FastInfo(idx_profile, history=pd.DataFrame()).year_low is None


def test_p1_2_screen_live_path_sorts_all_matches_before_max_stocks(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1-2: Live Screen.run evaluates all matches and sorts by MarketCap_Cr desc before head(max_stocks)."""
    caps = {
        "SMALL1": 100.0,
        "SMALL2": 200.0,
        "MEGA1": 50000.0,
        "MEGA2": 30000.0,
    }

    class _FakeTicker:
        def __init__(self, symbol: str) -> None:
            self.symbol = symbol
            self.info = {
                "shortName": symbol,
                "currentPrice": 100.0,
                "marketCapInCr": caps[symbol],
                "trailingPE": 15.0,
                "returnOnCapitalEmployed": 20.0,
                "returnOnEquity": 0.20,
                "dividendYield": 1.0,
                "bookValue": 50.0,
            }

    import sys

    monkeypatch.setattr(sys.modules["bfinance.screens"], "Ticker", _FakeTicker)

    screen = Screen(name="AllMatch", description="Matches all synthetic stocks", filter_fn=lambda t: True)
    df = screen.run(universe=["SMALL1", "SMALL2", "MEGA1", "MEGA2"], max_stocks=2)

    assert list(df["Symbol"]) == ["MEGA1", "MEGA2"]
    assert list(df["MarketCap_Cr"]) == [50000.0, 30000.0]


def test_p2_readme_includes_amfi_monthly_aum() -> None:
    """P2: README v3 snippet documents bf.amfi_monthly_aum() and it is exported."""
    readme = Path(__file__).resolve().parents[1] / "README.md"
    assert "bf.amfi_monthly_aum(" in readme.read_text(encoding="utf-8")
    assert callable(getattr(bf, "amfi_monthly_aum", None))
