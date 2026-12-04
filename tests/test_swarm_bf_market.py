"""Regression tests for BF-MKT: P1-3 tooltip sync/sanitization & P1-4 window-scoped structural warnings."""

from __future__ import annotations

import logging

import pandas as pd
import pytest

import bfinance.market.ohlcv as ohlcv_mod
from bfinance.market.corporate import CorporateActionsEngine
from bfinance.market.ohlcv import OHLCVEngine, _incomplete_adjustment
from bfinance.models.statements import FinancialStatement
from bfinance.nse import corporate_actions as ca
from bfinance.screener.parser import ScreenerHTMLParser
from bfinance.statements.model import Basis, Frequency, StatementKind, StatementRequest
from bfinance.statements.screener_provider import parse_company_page


# ------------------------------------------------------------------ P1-3: Tooltip sync & sanitization


_TOOLTIP_CASHFLOW_HTML = """
<html><body>
  <section id="cash-flow">
    <table class="data-table">
      <thead><tr><th></th><th>Mar 2024</th><th>Mar 2025</th></tr></thead>
      <tbody>
        <tr>
          <td class="text">
            Cash from Operating Activity +
            <div class="sub">Net cash generated from core business operations</div>
          </td>
          <td>150,000</td><td>165,000</td>
        </tr>
        <tr>
          <td class="text">
            Cash from Investing Activity +
            <span class="ink-600">Capital expenditure and investments</span>
          </td>
          <td>-80,000</td><td>-90,000</td>
        </tr>
        <tr>
          <td class="text">
            Cash from Financing Activity +
            <p>Debt and equity financing flows</p>
          </td>
          <td>-20,000</td><td>-25,000</td>
        </tr>
        <tr>
          <td class="text">
            Net Cash Flow
            <small>Sum of operating, investing and financing cash flows</small>
          </td>
          <td>50,000</td><td>50,000</td>
        </tr>
        <tr>
          <td class="text">
            Free Cash Flow
            <small>Operating cash flow minus capital expenditure</small>
          </td>
          <td>40,000</td><td>52,000</td>
        </tr>
        <tr>
          <td class="text">
            <span class="has-tooltip">
              CFO/EBITDA
              <span class="tooltip">Share of operating profit converting into cash: 91%</span>
            </span>
          </td>
          <td>88%</td><td>91%</td>
        </tr>
      </tbody>
    </table>
  </section>
</body></html>
"""


def test_screener_provider_strips_tooltips_in_sync_with_parser():
    req = StatementRequest(
        symbol="RELIANCE",
        kind=StatementKind.CASH_FLOW,
        frequency=Frequency.ANNUAL,
        basis=Basis.CONSOLIDATED,
    )
    res = parse_company_page(_TOOLTIP_CASHFLOW_HTML, req)
    provider_labels = list(res.rows.keys())

    parser = ScreenerHTMLParser()
    profile = parser.parse_full_profile("RELIANCE", 1, _TOOLTIP_CASHFLOW_HTML)
    parser_labels = list(profile.cash_flow.rows.keys())

    expected = [
        "Cash from Operating Activity",
        "Cash from Investing Activity",
        "Cash from Financing Activity",
        "Net Cash Flow",
        "Free Cash Flow",
        "CFO/EBITDA",
    ]
    assert provider_labels == expected
    assert parser_labels == expected
    for label in provider_labels:
        assert "Share of operating profit" not in label
        assert "Net cash generated" not in label
        assert "Capital expenditure" not in label
        assert "Debt and equity" not in label
        assert "Sum of operating" not in label


@pytest.mark.parametrize(
    ("polluted", "expected"),
    [
        ("CFO/EBITDA Share of operating profit converting into cash: 91%", "CFO/EBITDA"),
        ("CFO/EBITDAShare of operating profit converting into cash: 91%", "CFO/EBITDA"),
        ("CFO/EBITDA: Share of operating profit converting into cash", "CFO/EBITDA"),
        ("CFO/OP Share of operating profit converting into cash: 93%", "CFO/OP"),
        ("CFO/OPShare of operating profit converting into cash: 93%", "CFO/OP"),
    ],
)
def test_to_yfinance_sanitizes_cached_tooltip_polluted_labels(polluted: str, expected: str):
    stmt = FinancialStatement(
        headers=["Mar 2024", "Mar 2025"],
        rows={
            "Cash from Operating Activity": [15000.0, 16500.0],
            polluted: [88.0, 91.0],
        },
    )
    yf = stmt.to_yfinance()

    assert expected in yf.index
    assert polluted not in yf.index
    assert yf.loc[expected].iloc[0] == pytest.approx(91.0)
    assert yf.loc[expected].iloc[1] == pytest.approx(88.0)
    assert yf.loc["Operating Cash Flow"].iloc[0] == pytest.approx(16500.0 * 1e7)


def test_to_yfinance_coalesces_clean_and_polluted_cached_cfo_ebitda_rows():
    stmt = FinancialStatement(
        headers=["Mar 2024", "Mar 2025"],
        rows={
            "CFO/EBITDA": [None, 91.0],
            "CFO/EBITDA Share of operating profit converting into cash: 91%": [88.0, 91.0],
        },
    )
    yf = stmt.to_yfinance()

    assert list(yf.index) == ["CFO/EBITDA"]
    assert yf.index.is_unique
    assert yf.loc["CFO/EBITDA"].iloc[0] == pytest.approx(91.0)
    assert yf.loc["CFO/EBITDA"].iloc[1] == pytest.approx(88.0)


def test_to_yfinance_preserves_legitimate_non_tooltip_labels():
    stmt = FinancialStatement(
        headers=["Mar 2024", "Mar 2025"],
        rows={
            "Sales": [1000.0, 1200.0],
            "OPM %": [22.0, 24.0],
            "CFO/EBITDA %": [88.0, 91.0],
        },
    )
    yf = stmt.to_yfinance()

    assert "Total Revenue" in yf.index
    assert "OPM %" in yf.index
    assert "CFO/EBITDA %" in yf.index
    assert yf.loc["CFO/EBITDA %"].iloc[0] == pytest.approx(91.0)


# ------------------------------------------------------------------ P1-4: Window-scoped structural warnings


def test_nse_corporate_actions_propagates_structural_action_dates():
    payload = [
        {"symbol": "RELIANCE", "exDate": "20-Jul-2023", "subject": "Demerger", "series": "EQ"},
        {"symbol": "RELIANCE", "exDate": "19-Aug-2024", "subject": "Dividend - Rs 10 Per Share", "series": "EQ"},
        {"symbol": "RELIANCE", "exDate": "28-Oct-2024", "subject": "Bonus 1:1", "series": "EQ"},
    ]
    events = ca.parse_corporate_actions(payload, symbol="RELIANCE")
    assert events.attrs["bfinance_structural_action_rows"] == 1
    assert events.attrs["bfinance_structural_action_dates"] == ["2023-07-20"]

    frame = ca.actions_frame(events, symbol="RELIANCE")
    assert frame.attrs["bfinance_structural_action_rows"] == 1
    assert frame.attrs["bfinance_structural_action_dates"] == ["2023-07-20"]


def test_incomplete_adjustment_scopes_structural_warning_to_price_window():
    extra_reliance = {
        "bfinance_actions_unconverted_rows": 1,
        "bfinance_structural_action_rows": 1,
        "bfinance_structural_action_dates": ["2023-07-20"],
        "bfinance_actions_event_counts": {"other": 1, "dividend": 3},
    }
    recent_df = pd.DataFrame(
        {"Close": [1300.0, 1310.0]},
        index=pd.DatetimeIndex(["2026-11-02", "2026-11-03"], tz="Asia/Kolkata", name="Date"),
    )
    assert _incomplete_adjustment("RELIANCE", extra_reliance, df=recent_df) is None

    # Window starting ON the ex-date itself is already post-demerger (strictly after df.index[0])
    extra_itc = {
        "bfinance_actions_unconverted_rows": 1,
        "bfinance_structural_action_rows": 1,
        "bfinance_structural_action_dates": ["2025-01-06"],
        "bfinance_actions_event_counts": {"other": 1},
    }
    on_exdate_df = pd.DataFrame(
        {"Close": [442.65, 445.00]},
        index=pd.DatetimeIndex(["2025-01-06", "2025-01-07"], tz="Asia/Kolkata", name="Date"),
    )
    assert _incomplete_adjustment("ITC", extra_itc, df=on_exdate_df) is None

    # Window spanning ITC's 2025-01-06 demerger MUST still flag incomplete
    spanning_df = pd.DataFrame(
        {"Close": [480.0, 481.60, 442.65]},
        index=pd.DatetimeIndex(
            ["2025-01-02", "2025-01-03", "2025-01-06"], tz="Asia/Kolkata", name="Date"
        ),
    )
    inc_spanning = _incomplete_adjustment("ITC", extra_itc, df=spanning_df)
    assert inc_spanning is not None
    assert inc_spanning["reason"] == "unconverted_action_classes"
    assert inc_spanning["structural_action_dates"] == ["2025-01-06"]

    # Window ending BEFORE a later demerger MUST also flag incomplete (future demerger restates earlier bars)
    pre_demerger_df = pd.DataFrame(
        {"Close": [470.0, 475.0]},
        index=pd.DatetimeIndex(["2024-11-01", "2024-11-04"], tz="Asia/Kolkata", name="Date"),
    )
    inc_pre = _incomplete_adjustment("ITC", extra_itc, df=pre_demerger_df)
    assert inc_pre is not None
    assert inc_pre["structural_action_dates"] == ["2025-01-06"]

    # Backwards compatibility when df is omitted
    assert _incomplete_adjustment("ITC", extra_itc) is not None


class _StubActionsClient:
    def __init__(self, payload):
        self.payload = payload

    async def actions_async(self, symbol, start=None, end=None, index="equities"):
        events = ca.parse_corporate_actions(self.payload, symbol=symbol, url="fixture")
        return ca.actions_frame(events, symbol=symbol, url="fixture")


class _StubScreener:
    async def get_chart_timeseries(self, ticker, metric="price", days=1825):
        return pd.DataFrame()

    async def get_company_profile(self, ticker, force_refresh=False):
        raise ValueError("unused")


def _make_bhavcopy(symbol: str, rows):
    index = pd.MultiIndex.from_arrays(
        [
            pd.DatetimeIndex([r[0] for r in rows]),
            pd.Index([symbol] * len(rows), dtype=object, name="Symbol"),
        ],
        names=["Date", "Symbol"],
    )
    frame = pd.DataFrame(
        [(r[1], r[2], r[3], r[4], r[5]) for r in rows],
        columns=["Open", "High", "Low", "Close", "Volume"],
        index=index,
    )
    frame["Volume"] = frame["Volume"].astype("int64")
    return frame


@pytest.mark.asyncio
async def test_resolve_actions_async_propagates_structural_action_dates():
    client = _StubActionsClient(
        [
            {"symbol": "ITC", "exDate": "06-Jan-2025", "subject": "Demerger", "series": "EQ"},
            {"symbol": "ITC", "exDate": "12-Feb-2025", "subject": "Dividend - Rs 6.50 Per Share", "series": "EQ"},
        ]
    )
    resolved = await CorporateActionsEngine.resolve_actions_async("ITC", client=client)
    assert resolved.extra["bfinance_structural_action_rows"] == 1
    assert resolved.extra["bfinance_structural_action_dates"] == ["2025-01-06"]


@pytest.mark.asyncio
async def test_ohlcv_recent_window_suppresses_historical_demerger_warning(monkeypatch, caplog):
    recent_bars = _make_bhavcopy(
        "RELIANCE",
        [
            ("2026-11-02", 1300.0, 1320.0, 1295.0, 1310.0, 5_000_000),
            ("2026-11-03", 1310.0, 1330.0, 1305.0, 1325.0, 5_100_000),
        ],
    )
    monkeypatch.setattr(ohlcv_mod, "bhavcopy_range", lambda start, end: recent_bars)

    client = _StubActionsClient(
        [
            {"symbol": "RELIANCE", "exDate": "20-Jul-2023", "subject": "Demerger", "series": "EQ"},
            {"symbol": "RELIANCE", "exDate": "19-Aug-2024", "subject": "Dividend - Rs 10 Per Share", "series": "EQ"},
        ]
    )
    engine = OHLCVEngine(_StubScreener(), corporate_actions_client=client)

    with caplog.at_level(logging.WARNING, logger="bfinance"):
        df = await engine.fetch_history(
            symbol="RELIANCE",
            start="2026-11-01",
            end="2026-11-05",
            ohlc="bhavcopy",
            auto_adjust=False,
        )

    assert df.attrs["bfinance_adjustment_incomplete"] is None
    assert df.attrs["bfinance_corporate_actions_applied"] is True
    assert not any("yfinance parity NOT established" in rec.getMessage() for rec in caplog.records)


@pytest.mark.asyncio
async def test_ohlcv_window_spanning_demerger_still_flags_incomplete(monkeypatch, caplog):
    itc_bars = _make_bhavcopy(
        "ITC",
        [
            ("2025-01-02", 479.0, 483.0, 478.0, 480.0, 1_000_000),
            ("2025-01-03", 480.0, 485.0, 479.0, 481.6, 1_200_000),
            ("2025-01-06", 445.0, 448.0, 440.0, 442.65, 2_500_000),
        ],
    )
    monkeypatch.setattr(ohlcv_mod, "bhavcopy_range", lambda start, end: itc_bars)

    client = _StubActionsClient(
        [
            {"symbol": "ITC", "exDate": "06-Jan-2025", "subject": "Demerger", "series": "EQ"},
        ]
    )
    engine = OHLCVEngine(_StubScreener(), corporate_actions_client=client)

    with caplog.at_level(logging.WARNING, logger="bfinance"):
        df = await engine.fetch_history(
            symbol="ITC",
            start="2025-01-01",
            end="2025-01-10",
            ohlc="bhavcopy",
            auto_adjust=False,
        )

    inc = df.attrs["bfinance_adjustment_incomplete"]
    assert inc is not None
    assert inc["reason"] == "unconverted_action_classes"
    assert inc["structural_action_dates"] == ["2025-01-06"]
    assert df.attrs["bfinance_corporate_actions_applied"] is False
    assert any("yfinance parity NOT established" in rec.getMessage() for rec in caplog.records)
