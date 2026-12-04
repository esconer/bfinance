"""
Offline verification suite for Pass 2B fixes:
  1. models/statements.py: 1e7 ratio/growth exemptions + banking label mappings.
  2. screener/parser.py & statements/screener_provider.py: nested tooltip stripping.
  3. statements/registry.py: banking P&L / quarterly row_label_signature aliases (HDFCBANK).
  4. ticker.py: optional Screener.in 12-year 3-statement fallback layering + remote lake readiness.
  5. nse/bhavcopy.py: exchange-aware series sentinel default for FO vs CM.
"""

from __future__ import annotations

import inspect
import io
import zipfile

import numpy as np
import pandas as pd
import pytest

import bfinance
from bfinance.models.company import CompanyProfile
from bfinance.models.statements import (
    INDIAN_TO_YFINANCE_LABELS,
    FinancialStatement,
    _rows_to_scale,
)
from bfinance.nse import bhavcopy as bc
from bfinance.screener.parser import ScreenerHTMLParser
from bfinance.statements.model import Basis, Frequency, StatementKind, StatementRequest
from bfinance.statements.registry import TABLES
from bfinance.statements.screener_provider import parse_company_page
from bfinance.ticker import Ticker, _layer_xbrl_with_screener


# ---------------------------------------------------------------------------
# 1. models/statements.py — 1e7 unit exemptions & banking label mapping
# ---------------------------------------------------------------------------


def test_ratio_and_growth_labels_are_never_scaled_by_1e7():
    stmt = FinancialStatement(
        headers=["Mar 2024", "Mar 2025"],
        rows={
            "Sales": [1000.0, 1200.0],
            "Sales growth": [12.5, 20.0],
            "YoY Sales growth": [12.5, 20.0],
            "Revenue growth": [11.0, 18.5],
            "YoY Revenue growth": [11.0, 18.5],
            "CFO/EBITDA": [84.0, 91.5],
            "CFO/EBITDAShare of operating profit converting into cash: 91%": [84.0, 91.5],
            "EPS in Rs": [42.0, 50.0],
        },
    )
    yf = stmt.to_yfinance()

    # Monetary row IS scaled by 1e7
    assert yf.loc["Total Revenue"].iloc[0] == pytest.approx(1200.0 * 1e7)
    assert yf.loc["Total Revenue"].iloc[1] == pytest.approx(1000.0 * 1e7)

    # Non-monetary growth / ratio / per-share rows are NEVER scaled by 1e7
    for label in (
        "Sales growth",
        "YoY Sales growth",
        "Revenue growth",
        "YoY Revenue growth",
        "CFO/EBITDA",
        "CFO/EBITDAShare of operating profit converting into cash: 91%",
        "Diluted EPS",
    ):
        assert label in yf.index
        assert yf.loc[label].max() < 1000.0, f"{label!r} was corrupted by 1e7 scaling"

    from bfinance.models.statements import _NON_MONETARY_PREFIXES
    assert {"sales growth", "yoy sales growth", "revenue growth", "yoy revenue growth", "cfo/ebitda"} <= set(_NON_MONETARY_PREFIXES)
    scalable = _rows_to_scale(stmt.rows.keys())
    assert scalable == {"Total Revenue"}


def test_banking_labels_map_and_scale_correctly():
    assert INDIAN_TO_YFINANCE_LABELS["Revenue"] == "Total Revenue"
    assert INDIAN_TO_YFINANCE_LABELS["Borrowing"] == "Total Debt"
    assert INDIAN_TO_YFINANCE_LABELS["Financing Profit"] == "Operating Income"
    assert "Financing Margin %" in INDIAN_TO_YFINANCE_LABELS

    stmt = FinancialStatement(
        headers=["Mar 2024", "Mar 2025"],
        rows={
            "Revenue": [250000.0, 280000.0],
            "Financing Profit": [60000.0, 70000.0],
            "Financing Margin %": [24.0, 25.0],
            "Borrowing": [150000.0, 160000.0],
            "Net Profit": [55000.0, 62000.0],
        },
    )
    yf = stmt.to_yfinance()
    assert yf.loc["Total Revenue"].iloc[0] == pytest.approx(280000.0 * 1e7)
    assert yf.loc["Operating Income"].iloc[0] == pytest.approx(70000.0 * 1e7)
    assert yf.loc["Total Debt"].iloc[0] == pytest.approx(160000.0 * 1e7)
    assert yf.loc["Financing Margin %"].iloc[0] == pytest.approx(25.0)
    assert yf.loc["Financing Margin %"].iloc[1] == pytest.approx(24.0)


# ---------------------------------------------------------------------------
# 2. Tooltip stripping in screener/parser.py & statements/screener_provider.py
# ---------------------------------------------------------------------------


_CASH_FLOW_TOOLTIP_HTML = """
<html><body>
<section id="cash-flow">
  <table class="data-table">
    <thead>
      <tr><th></th><th>Mar 2024</th><th>Mar 2025</th></tr>
    </thead>
    <tbody>
      <tr>
        <td class="text">
          <button class="button-plain">Cash from Operating Activity&nbsp;<span class="blue-icon">+</span></button>
        </td>
        <td>1,500</td><td>1,800</td>
      </tr>
      <tr>
        <td class="text">Net Cash Flow</td>
        <td>200</td><td>350</td>
      </tr>
      <tr>
        <td class="text">Free Cash Flow</td>
        <td>900</td><td>1,100</td>
      </tr>
      <tr>
        <td class="text">
          CFO/EBITDA
          <span class="ink-600">Share of operating profit converting into cash: 92%</span>
        </td>
        <td>88</td><td>92</td>
      </tr>
      <tr>
        <td class="text">
          <span class="tooltip">
            CFO/OP
            <span class="tooltip-text">Cash flow from operations divided by operating profit</span>
          </span>
        </td>
        <td>90</td><td>95</td>
      </tr>
      <tr>
        <td class="text">
          Sales growth
          <span>Year-on-year percentage change in top-line revenue: trailing period</span>
        </td>
        <td>14%</td><td>18%</td>
      </tr>
      <tr>
        <td class="text ink-600">Raw PDF</td>
        <td></td><td></td>
      </tr>
    </tbody>
  </table>
</section>
</body></html>
"""


def test_screener_parser_strips_nested_tooltips_and_preserves_root_cell_text():
    parser = ScreenerHTMLParser()
    profile = parser.parse_full_profile("RELIANCE", 1, _CASH_FLOW_TOOLTIP_HTML)
    cf = profile.cash_flow

    assert "Cash from Operating Activity" in cf.rows
    assert "CFO/EBITDA" in cf.rows
    assert "CFO/OP" in cf.rows
    assert "Sales growth" in cf.rows
    # Root td.ink-600 ("Raw PDF") must not be wiped out
    assert "Raw PDF" in cf.rows
    # No leaked tooltip prose in any row label
    for label in cf.rows:
        assert "Share of operating profit" not in label
        assert "divided by operating profit" not in label
        assert "percentage change" not in label

    yf = cf.to_yfinance()
    assert yf.loc["CFO/EBITDA"].iloc[0] == pytest.approx(92.0)
    assert yf.loc["CFO/OP"].iloc[0] == pytest.approx(95.0)
    assert yf.loc["Sales growth"].iloc[0] == pytest.approx(18.0)


def test_screener_provider_strips_nested_tooltips():
    req = StatementRequest(
        symbol="RELIANCE",
        kind=StatementKind.CASH_FLOW,
        frequency=Frequency.ANNUAL,
        basis=Basis.CONSOLIDATED,
    )
    res = parse_company_page(_CASH_FLOW_TOOLTIP_HTML, req)
    assert "CFO/EBITDA" in res.rows
    assert "CFO/OP" in res.rows
    assert "Sales growth" in res.rows
    assert "Raw PDF" in res.dropped_rows
    for label in res.rows:
        assert "Share of operating profit" not in label


def test_screener_parser_and_provider_strip_has_tooltip_and_block_tags_identically():
    html = """
    <html><body>
    <section id="cash-flow">
      <table class="data-table">
        <thead>
          <tr><th></th><th>Mar 2024</th><th>Mar 2025</th></tr>
        </thead>
        <tbody>
          <tr>
            <td class="text"><button class="button-plain">Cash from Operating Activity&nbsp;+</button></td>
            <td>1,500</td><td>1,800</td>
          </tr>
          <tr>
            <td class="text">Net Cash Flow</td>
            <td>200</td><td>350</td>
          </tr>
          <tr>
            <td class="text">Free Cash Flow</td>
            <td>900</td><td>1,100</td>
          </tr>
          <tr>
            <td class="text">
              <span class="has-tooltip">CFO/OP<span class="tooltip">Hover explanation</span></span>
            </td>
            <td>88</td><td>94</td>
          </tr>
          <tr>
            <td class="text">
              Working Capital Days
              <div class="sub">Days of operating cycle: calculated from receivables</div>
              <small>footnote</small>
              <p>Hover paragraph explanation longer than twenty chars</p>
            </td>
            <td>12</td><td>10</td>
          </tr>
        </tbody>
      </table>
    </section>
    </body></html>
    """
    profile = ScreenerHTMLParser().parse_full_profile("RELIANCE", 1, html)
    assert "CFO/OP" in profile.cash_flow.rows
    assert "Working Capital Days" in profile.cash_flow.rows
    for label in profile.cash_flow.rows:
        assert "Hover" not in label
        assert "footnote" not in label
        assert "operating cycle" not in label

    req = StatementRequest(
        symbol="RELIANCE",
        kind=StatementKind.CASH_FLOW,
        frequency=Frequency.ANNUAL,
        basis=Basis.CONSOLIDATED,
    )
    res = parse_company_page(html, req)
    assert "CFO/OP" in res.rows
    assert "Working Capital Days" in res.rows
    for label in res.rows:
        assert "Hover" not in label
        assert "footnote" not in label
        assert "operating cycle" not in label


# ---------------------------------------------------------------------------
# 3. Bank P&L & Quarters signature aliases in statements/registry.py (HDFCBANK)
# ---------------------------------------------------------------------------


_BANK_HTML = """
<html><body>
<section id="quarters">
  <table class="data-table">
    <thead>
      <tr><th></th><th>Dec 2024</th><th>Mar 2025</th></tr>
    </thead>
    <tbody>
      <tr><td class="text">Revenue+</td><td>75,000</td><td>80,000</td></tr>
      <tr><td class="text">Interest</td><td>35,000</td><td>37,000</td></tr>
      <tr><td class="text">Expenses+</td><td>18,000</td><td>19,000</td></tr>
      <tr><td class="text">Financing Profit</td><td>22,000</td><td>24,000</td></tr>
      <tr><td class="text">Financing Margin %</td><td>29%</td><td>30%</td></tr>
      <tr><td class="text">Net Profit+</td><td>16,500</td><td>18,000</td></tr>
      <tr><td class="text">EPS in Rs</td><td>21.5</td><td>23.4</td></tr>
    </tbody>
  </table>
</section>
<section id="profit-loss">
  <table class="data-table">
    <thead>
      <tr><th></th><th>Mar 2024</th><th>Mar 2025</th><th>TTM</th></tr>
    </thead>
    <tbody>
      <tr><td class="text">Revenue+</td><td>280,000</td><td>310,000</td><td>310,000</td></tr>
      <tr><td class="text">Interest</td><td>130,000</td><td>142,000</td><td>142,000</td></tr>
      <tr><td class="text">Expenses+</td><td>68,000</td><td>74,000</td><td>74,000</td></tr>
      <tr><td class="text">Financing Profit</td><td>82,000</td><td>94,000</td><td>94,000</td></tr>
      <tr><td class="text">Financing Margin %</td><td>29%</td><td>30%</td><td>30%</td></tr>
      <tr><td class="text">Net Profit+</td><td>60,800</td><td>67,300</td><td>67,300</td></tr>
      <tr><td class="text">EPS in Rs</td><td>80.1</td><td>88.5</td><td>88.5</td></tr>
    </tbody>
  </table>
</section>
</body></html>
"""


def test_registry_banking_signatures_parse_hdfcbank_pnl_and_quarters():
    for spec_name in ("screener_quarters", "screener_profit_loss"):
        sig = TABLES[spec_name].row_label_signature
        assert ("Sales", "Revenue") in sig
        assert ("Operating Profit", "Financing Profit") in sig
        assert ("OPM %", "Financing Margin %") in sig

    annual_req = StatementRequest(
        symbol="HDFCBANK",
        kind=StatementKind.INCOME,
        frequency=Frequency.ANNUAL,
        basis=Basis.CONSOLIDATED,
    )
    annual = parse_company_page(_BANK_HTML, annual_req)
    assert "Revenue" in annual.rows
    assert "Financing Profit" in annual.rows
    assert "Financing Margin %" in annual.rows

    qtr_req = StatementRequest(
        symbol="HDFCBANK",
        kind=StatementKind.INCOME,
        frequency=Frequency.QUARTERLY,
        basis=Basis.CONSOLIDATED,
    )
    qtr = parse_company_page(_BANK_HTML, qtr_req)
    assert "Revenue" in qtr.rows
    assert "Financing Profit" in qtr.rows


# ---------------------------------------------------------------------------
# 4. Screener 12-year 3-statement fallback layering & remote lake readiness
# ---------------------------------------------------------------------------


def _make_xbrl_df(basis: str = "consolidated") -> pd.DataFrame:
    cols = pd.DatetimeIndex(["2025-03-31", "2024-03-31"], dtype="datetime64[ns]")
    df = pd.DataFrame(
        {
            cols[0]: [500.0e7, np.nan, 100.0e7],
            cols[1]: [450.0e7, 80.0e7, 90.0e7],
        },
        index=["Total Revenue", "Operating Income", "Net Income"],
    )
    df.attrs["bfinance_provenance"] = "bfinance_lake_xbrl"
    df.attrs["bfinance_statements_provider"] = "lake-xbrl"
    df.attrs["bfinance_statements_basis"] = basis
    return df


def _make_screener_df() -> pd.DataFrame:
    # Include overlapping periods (with deliberately DIFFERENT numbers to test immutability)
    # plus historical FY2015..FY2023 periods
    cols = pd.DatetimeIndex(
        ["2025-03-31", "2024-03-31", "2023-03-31", "2022-03-31", "2015-03-31"],
        dtype="datetime64[ns]",
    )
    return pd.DataFrame(
        {
            cols[0]: [999.0e7, 115.0e7, 999.0e7, 50.0],
            cols[1]: [888.0e7, 777.0e7, 888.0e7, 45.0],
            cols[2]: [400.0e7, 70.0e7, 80.0e7, 40.0],
            cols[3]: [350.0e7, 60.0e7, 70.0e7, 35.0],
            cols[4]: [120.0e7, 25.0e7, 20.0e7, 10.0],
        },
        index=["Total Revenue", "Operating Income", "Net Income", "Diluted EPS"],
    )


def test_layer_xbrl_with_screener_non_clobbering_and_backfill():
    xbrl = _make_xbrl_df()
    scr = _make_screener_df()

    merged = _layer_xbrl_with_screener(xbrl, scr, fill_sparse_cells=True)

    # Columns normalized to month-end datetime64[ns], newest-first
    assert isinstance(merged.columns, pd.DatetimeIndex)
    assert str(merged.columns.dtype) == "datetime64[ns]"
    assert list(merged.columns) == sorted(list(merged.columns), reverse=True)
    assert len(merged.columns) == 5

    # XBRL non-null finite cells are IMMUTABLE (never clobbered by Screener's 999e7/888e7/777e7)
    assert merged.loc["Total Revenue", pd.Timestamp("2025-03-31")] == pytest.approx(500.0e7)
    assert merged.loc["Total Revenue", pd.Timestamp("2024-03-31")] == pytest.approx(450.0e7)
    assert merged.loc["Operating Income", pd.Timestamp("2024-03-31")] == pytest.approx(80.0e7)
    assert merged.loc["Net Income", pd.Timestamp("2025-03-31")] == pytest.approx(100.0e7)

    # Sparse NaN cell in overlapping period filled when fill_sparse_cells=True
    assert merged.loc["Operating Income", pd.Timestamp("2025-03-31")] == pytest.approx(115.0e7)
    assert merged.loc["Diluted EPS", pd.Timestamp("2025-03-31")] == pytest.approx(50.0)

    # Historical periods appended
    assert merged.loc["Total Revenue", pd.Timestamp("2015-03-31")] == pytest.approx(120.0e7)

    # Provenance attrs
    assert merged.attrs["bfinance_provenance"] == "bfinance_lake_xbrl+screener_fallback"
    assert merged.attrs["bfinance_xbrl_periods"] == ["2025-03-31", "2024-03-31"]
    assert merged.attrs["bfinance_screener_backfill_periods"] == [
        "2023-03-31",
        "2022-03-31",
        "2015-03-31",
    ]


def test_layer_xbrl_with_screener_fill_sparse_false_and_no_additions_keeps_provenance():
    xbrl = _make_xbrl_df()
    # Screener only overlaps existing periods with conflicting values
    overlap_only = _make_screener_df()[[pd.Timestamp("2025-03-31"), pd.Timestamp("2024-03-31")]]
    overlap_only = overlap_only.loc[["Total Revenue", "Operating Income", "Net Income"]]

    merged = _layer_xbrl_with_screener(xbrl, overlap_only, fill_sparse_cells=False)
    assert pd.isna(merged.loc["Operating Income", pd.Timestamp("2025-03-31")])
    assert merged.attrs["bfinance_provenance"] == "bfinance_lake_xbrl"
    assert merged.attrs["bfinance_screener_backfill_periods"] == []


@pytest.mark.lake_policy
def test_ticker_lake_screener_fallback_guardrails_and_remote_lake_readiness(monkeypatch):
    xbrl_cons = _make_xbrl_df(basis="consolidated")
    xbrl_sa = _make_xbrl_df(basis="standalone")
    sh_df = pd.DataFrame({"Promoters": [50.1]}, index=["Mar 2025"])

    class FakeRemoteLake:
        has_local = False
        lake_url = "https://example.invalid/lake"

        def is_ready(self) -> bool:
            return True

        def fundamentals_yfinance(self, symbol, *, kind="income", freq="yearly", as_of=None):
            if symbol == "STANDALONE":
                return xbrl_sa.copy()
            return xbrl_cons.copy()

        def shareholding(self, symbol):
            return sh_df.copy()

    fake_lake = FakeRemoteLake()
    monkeypatch.setattr("bfinance.lake.client.default_lake", lambda: fake_lake)

    scr_calls = []

    class FakeScreenerClient:
        async def get_company_profile(self, symbol, force_refresh=False):
            scr_calls.append(symbol)
            return CompanyProfile(
                symbol=symbol,
                company_id=1,
                name=symbol,
                profit_loss=FinancialStatement(
                    headers=["Mar 2015", "Mar 2024", "Mar 2025"],
                    rows={
                        "Sales": [120.0, 888.0, 999.0],
                        "Operating Profit": [25.0, 777.0, 115.0],
                        "Net Profit": [20.0, 888.0, 999.0],
                    },
                ),
            )

    try:
        bfinance.configure(policy="lake_first", lake_url="https://example.invalid/lake")

        # 1) lake_first + remote lake is_ready() + default lake_screener_fallback=True -> layers!
        t = Ticker("RELIANCE", screener_client=FakeScreenerClient())
        inc = t.get_income_stmt(freq="yearly")
        assert inc.attrs["bfinance_provenance"] == "bfinance_lake_xbrl+screener_fallback"
        assert pd.Timestamp("2015-03-31") in inc.columns
        assert inc.loc["Total Revenue", pd.Timestamp("2025-03-31")] == pytest.approx(500.0e7)
        assert len(scr_calls) == 1

        # Remote lake also serves shareholding under lake_first
        sh = t.shareholding
        assert not sh.empty
        assert sh.loc["Mar 2025", "Promoters"] == pytest.approx(50.1)

        # 2) Opt-out via lake_screener_fallback=False -> never calls Screener
        scr_calls.clear()
        t_no_fb = Ticker("RELIANCE", screener_client=FakeScreenerClient(), lake_screener_fallback=False)
        inc_no_fb = t_no_fb.get_income_stmt(freq="yearly")
        assert inc_no_fb.attrs["bfinance_provenance"] == "bfinance_lake_xbrl"
        assert len(scr_calls) == 0

        # 3) as_of specified -> never layers Screener
        scr_calls.clear()
        t_pit = Ticker("RELIANCE", screener_client=FakeScreenerClient())
        inc_pit = t_pit.get_income_stmt(freq="yearly", as_of="2024-06-01")
        assert inc_pit.attrs["bfinance_provenance"] == "bfinance_lake_xbrl"
        assert len(scr_calls) == 0

        # 4) Standalone basis -> never layers Screener
        scr_calls.clear()
        t_sa = Ticker("STANDALONE", screener_client=FakeScreenerClient())
        inc_sa = t_sa.get_income_stmt(freq="yearly")
        assert inc_sa.attrs["bfinance_provenance"] == "bfinance_lake_xbrl"
        assert len(scr_calls) == 0

        # 5) policy="lake_only" -> never layers Screener
        bfinance.configure(policy="lake_only", lake_url="https://example.invalid/lake")
        scr_calls.clear()
        t_lo = Ticker("RELIANCE", screener_client=FakeScreenerClient())
        inc_lo = t_lo.get_income_stmt(freq="yearly")
        assert inc_lo.attrs["bfinance_provenance"] == "bfinance_lake_xbrl"
        assert len(scr_calls) == 0
    finally:
        bfinance.reset_config()


# ---------------------------------------------------------------------------
# 5. nse/bhavcopy.py — exchange="FO" sentinel default for series
# ---------------------------------------------------------------------------


def _zip_csv(csv_text: str, filename: str = "bhav.csv") -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(filename, csv_text.encode("utf-8"))
    return buf.getvalue()


_FO_UDIFF_CSV = (
    "TradDt,TckrSymb,SctySrs,OpnPric,HghPric,LwPric,ClsPric,TtlTradgVol,TtlTrfVal\n"
    "2025-03-28,NIFTY,,23500.0,23650.0,23400.0,23550.0,12000,28260000000.0\n"
    "2025-03-28,RELIANCE,,1270.0,1290.0,1265.0,1280.0,5000,640000000.0\n"
)

_CM_UDIFF_CSV = (
    "TradDt,TckrSymb,SctySrs,OpnPric,HghPric,LwPric,ClsPric,TtlTradgVol,TtlTrfVal\n"
    "2025-03-28,RELIANCE,EQ,1270.0,1290.0,1265.0,1280.0,1000,1280000.0\n"
    "2025-03-28,SGBJUN28,GB,8000.0,8100.0,7950.0,8050.0,10,80500.0\n"
)


@pytest.mark.asyncio
async def test_bhavcopy_fo_default_series_returns_rows_while_cm_keeps_eq_be():
    # Signature default still compares equal to ("EQ", "BE")
    for fn in (
        bc.BhavcopyClient.bhavcopy_async,
        bc.BhavcopyClient.bhavcopy,
        bc.BhavcopyClient.bhavcopy_range_async,
        bc.BhavcopyClient.bhavcopy_range,
        bc.bhavcopy,
        bc.bhavcopy_range,
    ):
        assert inspect.signature(fn).parameters["series"].default == ("EQ", "BE")

    client = bc.BhavcopyClient(min_request_interval_ms=0.0)
    fo_zip = _zip_csv(_FO_UDIFF_CSV)
    cm_zip = _zip_csv(_CM_UDIFF_CSV)

    async def fake_get_archive(url: str):
        if "/fo/" in url:
            return fo_zip
        return cm_zip

    client._get_archive = fake_get_archive  # type: ignore[method-assign]

    # FO default -> resolves series to None -> returns both F&O rows!
    fo_df = await client.bhavcopy_async("2025-03-28", exchange="FO")
    assert len(fo_df) == 2
    assert fo_df.attrs["bfinance_series"] is None

    # FO range default -> also returns F&O rows!
    fo_range = await client.bhavcopy_range_async("2025-03-28", "2025-03-28", exchange="FO")
    assert len(fo_range) == 2
    assert fo_range.attrs["bfinance_series"] is None

    # CM default -> resolves series to ("EQ", "BE") -> filters out GB!
    cm_df = await client.bhavcopy_async("2025-03-28", exchange="CM")
    assert len(cm_df) == 1
    assert cm_df.index.get_level_values("Symbol").tolist() == ["RELIANCE"]
    assert cm_df.attrs["bfinance_series"] == ("EQ", "BE")

    # Explicit series=("EQ", "BE") on FO is respected (caller asked for it)
    fo_explicit = await client.bhavcopy_async("2025-03-28", exchange="FO", series=("EQ", "BE"))
    assert fo_explicit.empty
    assert fo_explicit.attrs["bfinance_series"] == ("EQ", "BE")
