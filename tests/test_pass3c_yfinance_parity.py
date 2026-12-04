"""Offline unit tests for Pass 3B-1 yfinance drop-in parity fixes."""

from __future__ import annotations

import logging
import types
import warnings

import pandas as pd
import pytest

from bfinance.market.corporate import (
    ACTIONS_SOURCE_NONE,
    ACTIONS_SOURCE_NSE,
    ACTIONS_SOURCE_SCREENER,
    CorporateActionsEngine,
)
from bfinance.market.ohlcv import (
    OHLCVEngine,
    PRICE_BASIS_AS_TRADED,
    _incomplete_adjustment,
    _resample_ohlcv,
)
from bfinance.market.quotes import INFO_VALUE_UNITS, QuoteEngine, build_history_metadata
from bfinance.models.company import CompanyProfile, TopRatios
from bfinance.models.statements import FinancialStatement
from bfinance.nse import corporate_actions as nse_ca
from bfinance.screener.parser import ScreenerHTMLParser


def _daily_bars(dates, closes, *, is_index: bool = False) -> pd.DataFrame:
    idx = pd.DatetimeIndex(pd.to_datetime(dates), name="Date", tz="Asia/Kolkata")
    df = pd.DataFrame(
        {
            "Open": [float(c) for c in closes],
            "High": [float(c) * 1.01 for c in closes],
            "Low": [float(c) * 0.99 for c in closes],
            "Close": [float(c) for c in closes],
            "Volume": [0 if is_index else 100_000 for _ in closes],
        },
        index=idx,
    )
    if is_index:
        df.attrs["bfinance_is_index"] = True
    return df


class _StubScreener:
    def __init__(self, profile: CompanyProfile | None = None):
        self._profile = profile

    async def get_company_profile(self, symbol: str):
        return self._profile


class _StubActionsClient:
    def __init__(self, payload_by_symbol: dict[str, list[dict]]):
        self.payload_by_symbol = payload_by_symbol
        self.requested_symbols: list[str] = []

    async def actions_async(self, symbol: str, start=None, end=None):
        sym = symbol.upper()
        self.requested_symbols.append(sym)
        rows = self.payload_by_symbol.get(sym, [])
        events = nse_ca.parse_corporate_actions(rows, symbol=sym, url="fixture://nse")
        return nse_ca.actions_frame(events, symbol=sym, url="fixture://nse")


# ------------------------------------------------------------------ 1. Share-count blindness


def test_resolve_adjustment_refuses_share_count_blind_sources():
    applied, detail = OHLCVEngine._resolve_adjustment(
        synthetic=False,
        actions=True,
        adjust_corporate_actions=True,
        actions_source=ACTIONS_SOURCE_SCREENER,
        actions_detail="screener fallback",
        share_count_observable=False,
    )
    assert applied is False
    assert "share-count" in detail.lower()

    applied2, detail2 = OHLCVEngine._resolve_adjustment(
        synthetic=False,
        actions=True,
        adjust_corporate_actions=True,
        actions_source=ACTIONS_SOURCE_NSE,
        actions_detail="custom blind source",
        share_count_observable=False,
    )
    assert applied2 is False
    assert "share-count" in detail2.lower()


# ------------------------------------------------------------------ 2. Renamed symbol (ZOMATO -> ETERNAL)


async def test_renamed_symbol_resolves_canonical_for_corporate_actions(monkeypatch):
    bars = _daily_bars(["2025-04-01", "2025-04-02", "2025-04-03"], [200.0, 205.0, 210.0])

    async def _fake_fetch_lake(self, *args, **kwargs):
        return (
            bars,
            {"source": "lake_local", "days_missing": []},
            {"source": "lake_local", "attempts": [], "vendor_adjusted": False, "is_index": False},
            {"truncated": False, "detail": ""},
        )

    monkeypatch.setattr(OHLCVEngine, "_fetch_lake_or_fallback_bars", _fake_fetch_lake)

    fake_lake = types.SimpleNamespace(
        resolve=lambda sym: types.SimpleNamespace(
            symbol="ETERNAL" if sym.upper() == "ZOMATO" else sym.upper()
        )
    )
    monkeypatch.setattr("bfinance.lake.client.default_lake", lambda: fake_lake)

    actions_client = _StubActionsClient(
        {
            "ETERNAL": [
                {
                    "symbol": "ETERNAL",
                    "series": "EQ",
                    "exDate": "02-Apr-2025",
                    "recDate": "02-Apr-2025",
                    "subject": "Interim Dividend - Rs 1 Per Share",
                    "faceVal": "1",
                    "comp": "Eternal Limited",
                    "isin": "INE758T01015",
                }
            ]
        }
    )
    engine = OHLCVEngine(_StubScreener(), corporate_actions_client=actions_client)
    df = await engine.fetch_history(
        symbol="ZOMATO", start="2025-04-01", end="2025-04-05", auto_adjust=False
    )

    assert actions_client.requested_symbols == ["ETERNAL"]
    assert df.attrs["bfinance_actions_source"] == ACTIONS_SOURCE_NSE
    assert df.attrs["bfinance_corporate_actions_applied"] is True
    assert float(df["Dividends"].sum()) == pytest.approx(1.0)


# ------------------------------------------------------------------ 3. ^NSEI index handling


def test_index_symbol_not_suffixed_and_52w_derived_from_history():
    profile = CompanyProfile(symbol="^NSEI", company_id=0, name="^NSEI", ratios=TopRatios())
    hist = _daily_bars(
        ["2025-01-01", "2025-01-02", "2025-01-03"],
        [23000.0, 24500.0, 24000.0],
        is_index=True,
    )
    info = QuoteEngine.build_info_dict(profile, latest_price=24000.0, history=hist)

    assert info["symbol"] == "^NSEI"
    assert info["quoteType"] == "INDEX"
    assert info["fiftyTwoWeekHigh"] == pytest.approx(24500.0 * 1.01)
    assert info["fiftyTwoWeekLow"] == pytest.approx(23000.0 * 0.99)

    meta = build_history_metadata("^NSEI", history=hist, current_price=24000.0)
    assert meta["symbol"] == "^NSEI"


async def test_index_history_sets_as_traded_and_suppresses_parity_warning(monkeypatch, caplog):
    bars = _daily_bars(
        ["2025-04-01", "2025-04-02", "2025-04-03"],
        [23200.0, 23300.0, 23400.0],
        is_index=True,
    )

    async def _fake_fetch_lake(self, *args, **kwargs):
        return (
            bars,
            {"source": "lake_local", "days_missing": []},
            {"source": "lake_local", "attempts": [], "vendor_adjusted": True, "is_index": True},
            {"truncated": False, "detail": ""},
        )

    monkeypatch.setattr(OHLCVEngine, "_fetch_lake_or_fallback_bars", _fake_fetch_lake)

    engine = OHLCVEngine(_StubScreener(), corporate_actions_client=_StubActionsClient({}))
    with caplog.at_level(logging.WARNING, logger="bfinance"):
        df = await engine.fetch_history(
            symbol="^NSEI", start="2025-04-01", end="2025-04-05", auto_adjust=True
        )

    assert df.attrs["price_basis"] == PRICE_BASIS_AS_TRADED
    assert df.attrs["bfinance_actions_source"] == ACTIONS_SOURCE_NONE
    parity_warnings = [r for r in caplog.records if "yfinance parity NOT established" in r.getMessage()]
    assert parity_warnings == []


# ------------------------------------------------------------------ 4. AGM-only notices vs structural events


async def test_agm_only_unconverted_rows_do_not_trigger_incomplete_warning(monkeypatch, caplog):
    bars = _daily_bars(["2025-06-02", "2025-06-03", "2025-06-04"], [4000.0, 4020.0, 4050.0])

    async def _fake_fetch_lake(self, *args, **kwargs):
        return (
            bars,
            {"source": "lake_local", "days_missing": []},
            {"source": "lake_local", "attempts": [], "vendor_adjusted": False, "is_index": False},
            {"truncated": False, "detail": ""},
        )

    monkeypatch.setattr(OHLCVEngine, "_fetch_lake_or_fallback_bars", _fake_fetch_lake)

    agm_payload = [
        {
            "symbol": "TCS",
            "series": "EQ",
            "exDate": "03-Jun-2025",
            "recDate": "03-Jun-2025",
            "subject": "Final Dividend - Rs 30 Per Share",
            "faceVal": "1",
            "comp": "Tata Consultancy Services Limited",
            "isin": "INE467B01029",
        },
        {
            "symbol": "TCS",
            "series": "EQ",
            "exDate": "10-Jun-2025",
            "recDate": "-",
            "subject": "Annual General Meeting",
            "faceVal": "1",
            "comp": "Tata Consultancy Services Limited",
            "isin": "INE467B01029",
        },
    ]
    engine = OHLCVEngine(_StubScreener(), corporate_actions_client=_StubActionsClient({"TCS": agm_payload}))
    with caplog.at_level(logging.WARNING, logger="bfinance"):
        df = await engine.fetch_history(
            symbol="TCS", start="2025-06-01", end="2025-06-06", auto_adjust=False
        )

    assert df.attrs["bfinance_structural_action_rows"] == 0
    assert df.attrs["bfinance_actions_unconverted_rows"] == 1
    assert df.attrs["bfinance_adjustment_incomplete"] is None
    assert df.attrs["bfinance_corporate_actions_applied"] is True
    parity_warnings = [r for r in caplog.records if "yfinance parity NOT established" in r.getMessage()]
    assert parity_warnings == []


def test_incomplete_adjustment_still_flags_structural_rows():
    extra_agm = {
        "bfinance_actions_unconverted_rows": 5,
        "bfinance_structural_action_rows": 0,
        "bfinance_actions_event_counts": {"dividend": 10, "other": 5},
    }
    assert _incomplete_adjustment("TCS", extra_agm) is None

    extra_demerger = {
        "bfinance_actions_unconverted_rows": 2,
        "bfinance_structural_action_rows": 1,
        "bfinance_actions_event_counts": {"dividend": 10, "other": 2},
    }
    inc = _incomplete_adjustment("ITC", extra_demerger)
    assert inc is not None
    assert inc["reason"] == "unconverted_action_classes"
    assert inc["structural_action_rows"] == 1
    assert inc["unconverted_rows"] == 2


# ------------------------------------------------------------------ 5. 1mo resampling UserWarning


def test_monthly_resampling_emits_zero_user_warnings():
    df = _daily_bars(
        ["2025-01-02", "2025-01-15", "2025-02-03", "2025-02-20"],
        [100.0, 110.0, 120.0, 130.0],
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        monthly = _resample_ohlcv(df, "monthly")

    user_warnings = [w for w in caught if issubclass(w.category, UserWarning)]
    assert user_warnings == [], f"Unexpected UserWarnings: {[str(w.message) for w in user_warnings]}"
    assert len(monthly) == 2
    assert str(monthly.index.tz) == "Asia/Kolkata"
    assert monthly["Close"].tolist() == [110.0, 130.0]


# ------------------------------------------------------------------ 6. Ticker.calendar Earnings Date


def test_calendar_returns_empty_list_for_unknown_earnings_date():
    profile = CompanyProfile(symbol="RELIANCE", company_id=1, name="Reliance Industries")
    cal = CorporateActionsEngine.build_calendar(profile)
    assert cal["Earnings Date"] == []
    assert "N/A" not in cal["Earnings Date"]


# ------------------------------------------------------------------ 7. totalRevenue and ebitda in Ticker.info


def test_info_populates_total_revenue_and_ebitda_in_inr_rupees():
    pnl = FinancialStatement(
        headers=["Mar 2024", "Mar 2025", "TTM"],
        rows={
            "Sales": [900_000.0, 960_000.0, 980_000.0],
            "Operating Profit": [160_000.0, 175_000.0, 180_000.0],
            "Net Profit": [70_000.0, 75_000.0, 78_000.0],
        },
    )
    profile = CompanyProfile(
        symbol="RELIANCE",
        company_id=1,
        name="Reliance Industries Ltd",
        ratios=TopRatios(current_price=1400.0, market_cap=1_900_000.0),
        profit_loss=pnl,
    )
    info = QuoteEngine.build_info_dict(profile)
    assert INFO_VALUE_UNITS["totalRevenue"] == "inr"
    assert INFO_VALUE_UNITS["ebitda"] == "inr"
    assert info["totalRevenue"] == pytest.approx(980_000.0 * 1e7)
    assert info["ebitda"] == pytest.approx(180_000.0 * 1e7)
    assert info["marketCap"] == pytest.approx(1_900_000.0 * 1e7)

    # Empty P&L yields None (never fabricated)
    empty_info = QuoteEngine.build_info_dict(
        CompanyProfile(symbol="EMPTY", company_id=0, name="Empty Ltd")
    )
    assert empty_info["totalRevenue"] is None
    assert empty_info["ebitda"] is None


# ------------------------------------------------------------------ 8. Cash Flow tooltip stripping


def test_cashflow_cfo_ebitda_tooltip_stripped_across_dom_variants():
    html = """
    <html><body>
      <section id="cash-flow">
        <table class="data-table">
          <thead><tr><th></th><th>Mar 2024</th><th>Mar 2025</th></tr></thead>
          <tbody>
            <tr>
              <td class="text">
                <span class="has-tooltip">
                  CFO/EBITDA
                  <span class="tooltip">Share of operating profit converting into cash: 91%</span>
                </span>
              </td>
              <td>88%</td><td>91%</td>
            </tr>
            <tr>
              <td class="text">
                Cash from Operating Activity +
                <div class="sub">Net cash generated from core business operations</div>
              </td>
              <td>150,000</td><td>165,000</td>
            </tr>
            <tr>
              <td class="text">
                Free Cash Flow
                <small>Operating cash flow minus capital expenditure</small>
              </td>
              <td>40,000</td><td>52,000</td>
            </tr>
          </tbody>
        </table>
      </section>
    </body></html>
    """
    parser = ScreenerHTMLParser()
    profile = parser.parse_full_profile("RELIANCE", 1, html)
    cf = profile.cash_flow

    assert list(cf.rows.keys()) == ["CFO/EBITDA", "Cash from Operating Activity", "Free Cash Flow"]
    for label in cf.rows:
        assert "Share of operating profit" not in label
        assert "Net cash generated" not in label
        assert "Operating cash flow minus" not in label
