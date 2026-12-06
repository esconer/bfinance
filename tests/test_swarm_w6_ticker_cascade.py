"""Offline tests for Wave 6 Ticker Cascade (W6-BF-TICKER-CASCADE)."""

from __future__ import annotations

import asyncio
from datetime import date, timedelta
from unittest.mock import AsyncMock, MagicMock, patch

import numpy as np
import pandas as pd
import pytest

from bfinance.config import (
    BFinanceConfig,
    RuntimeConfig,
    configure,
    get_config,
    policy,
    reset_config,
)
from bfinance.exceptions import UpstreamServiceError
from bfinance.models.company import CompanyProfile, TopRatios
from bfinance.models.statements import FinancialStatement
from bfinance.ticker import Ticker
from bfinance.tickers import Tickers


@pytest.fixture(autouse=True)
def _clean_config():
    reset_config()
    yield
    reset_config()


# ---------------------------------------------------------------------------
# 1. Source-Tier Policy Flags (src/bfinance/config.py)
# ---------------------------------------------------------------------------


def test_config_defaults_and_alias() -> None:
    cfg = get_config()
    assert isinstance(cfg, RuntimeConfig)
    assert BFinanceConfig is RuntimeConfig
    assert cfg.prefer_lake is True
    assert cfg.allow_unofficial is True


def test_configure_and_reset_config_source_tier_flags() -> None:
    cfg = configure(prefer_lake=False, allow_unofficial=False)
    assert cfg.prefer_lake is False
    assert cfg.allow_unofficial is False
    assert get_config().prefer_lake is False
    assert get_config().allow_unofficial is False

    reset = reset_config()
    assert reset.prefer_lake is True
    assert reset.allow_unofficial is True


def test_policy_context_manager_overrides_and_restores_flags() -> None:
    assert get_config().policy == "lake_first"
    assert get_config().prefer_lake is True
    assert get_config().allow_unofficial is True

    # Flag-only override without changing mode
    with policy(prefer_lake=False, allow_unofficial=False) as cfg:
        assert cfg.policy == "lake_first"
        assert cfg.prefer_lake is False
        assert cfg.allow_unofficial is False
        # Nested mode + flag override
        with policy("live_only", allow_unofficial=True) as inner:
            assert inner.policy == "live_only"
            assert inner.prefer_lake is False
            assert inner.allow_unofficial is True
        # Outer restored
        assert get_config().policy == "lake_first"
        assert get_config().prefer_lake is False
        assert get_config().allow_unofficial is False

    # Base restored
    assert get_config().policy == "lake_first"
    assert get_config().prefer_lake is True
    assert get_config().allow_unofficial is True


def test_policy_rejects_invalid_mode() -> None:
    with (
        pytest.raises(ValueError, match="policy must be one of"),
        policy("invalid_mode"),  # type: ignore[arg-type]
    ):
        pass


# ---------------------------------------------------------------------------
# 2. Ticker.promoter_pledge (present, partial, absent/fail-closed)
# ---------------------------------------------------------------------------


def test_promoter_pledge_from_lake_tabular_shareholding() -> None:
    t = Ticker("RELIANCE.NS", cache_ttl_hours=0)
    lake_df = pd.DataFrame(
        {
            "Quarter": [date(2025, 9, 30), date(2025, 12, 31)],
            "PromoterPct": [50.30, 50.11],
            "PromoterPledgedPct": [1.25, 0.75],
        }
    )
    lake_df.attrs["bfinance_provenance"] = "bfinance_lake_shareholding"

    with patch.object(Ticker, "shareholding", new_callable=lambda: property(lambda self: lake_df)):
        res = t.promoter_pledge

    assert res == {
        "as_of_quarter": "2025-12-31",
        "promoter_holding_pct": 50.11,
        "promoter_pledged_pct": 0.75,
        "provenance": "bfinance_lake_shareholding",
    }


def test_promoter_pledge_never_fabricates_zero_when_pledge_column_absent() -> None:
    t = Ticker("INFY.NS", cache_ttl_hours=0)
    # Pivoted Screener-style shareholding without any pledge row
    screener_df = pd.DataFrame(
        {"Sep 2025": [14.61, 33.2], "Dec 2025": [14.70, 34.1]},
        index=["Promoters", "FIIs"],
    )

    with patch.object(Ticker, "shareholding", new_callable=lambda: property(lambda self: screener_df)):
        res = t.promoter_pledge

    assert res["as_of_quarter"] == "Dec 2025"
    assert res["promoter_holding_pct"] == pytest.approx(14.70)
    assert res["promoter_pledged_pct"] is None
    assert res["provenance"] == "screener"


def test_promoter_pledge_reads_screener_profile_ratio_when_loaded() -> None:
    t = Ticker("TCS.NS", cache_ttl_hours=0)
    screener_df = pd.DataFrame(
        {"Dec 2025": [71.77, 12.5]},
        index=["Promoters", "FIIs"],
    )
    t._profile = CompanyProfile(
        symbol="TCS",
        company_id=1,
        name="TCS",
        ratios=TopRatios(promoter_pledged=2.4),
    )

    with patch.object(Ticker, "shareholding", new_callable=lambda: property(lambda self: screener_df)):
        res = t.promoter_pledge

    assert res["as_of_quarter"] == "Dec 2025"
    assert res["promoter_holding_pct"] == pytest.approx(71.77)
    assert res["promoter_pledged_pct"] == pytest.approx(2.4)
    assert res["provenance"] == "screener"


def test_promoter_pledge_falls_back_to_trendlyne_when_opted_in() -> None:
    t = Ticker("ADANIENT.NS", cache_ttl_hours=0, trendlyne_sections=True)
    empty_df = pd.DataFrame()
    tl_df = pd.DataFrame(
        {"Dec 2025": [74.89, 3.15], "Sep 2025": [74.72, 3.50]},
        index=["Promoter", "Pledged"],
    )

    with (
        patch.object(Ticker, "shareholding", new_callable=lambda: property(lambda self: empty_df)),
        patch.object(Ticker, "trendlyne_shareholding", return_value=tl_df),
    ):
        res = t.promoter_pledge

    assert res["as_of_quarter"] == "Dec 2025"
    assert res["promoter_holding_pct"] == pytest.approx(74.89)
    assert res["promoter_pledged_pct"] == pytest.approx(3.15)
    assert res["provenance"] == "trendlyne"


def test_promoter_pledge_fails_closed_when_unavailable() -> None:
    t = Ticker("UNKNOWN.NS", cache_ttl_hours=0)
    empty_df = pd.DataFrame()

    with patch.object(Ticker, "shareholding", new_callable=lambda: property(lambda self: empty_df)):
        res = t.promoter_pledge

    assert res == {
        "as_of_quarter": None,
        "promoter_holding_pct": None,
        "promoter_pledged_pct": None,
        "provenance": "unavailable",
    }


# ---------------------------------------------------------------------------
# 3. Enriched Ticker.calendar
# ---------------------------------------------------------------------------


def test_calendar_enriches_indian_corporate_actions_and_preserves_yf_keys() -> None:
    t = Ticker("INFY.NS", cache_ttl_hours=0)
    future_div_date = date.today() + timedelta(days=15)
    future_split_date = date.today() + timedelta(days=30)

    idx = pd.DatetimeIndex(
        [pd.Timestamp("2025-10-29"), pd.Timestamp(future_div_date)],
        tz="Asia/Kolkata",
        name="Date",
    )
    fake_divs = pd.Series([21.0, 25.0], index=idx, name="Dividends")
    fake_divs.attrs["bfinance_provenance"] = "bfinance_lake_actions"

    actions_idx = pd.DatetimeIndex(
        [pd.Timestamp(future_div_date), pd.Timestamp(future_split_date)],
        tz="Asia/Kolkata",
        name="Date",
    )
    fake_actions = pd.DataFrame(
        {"Dividends": [25.0, 0.0], "Stock Splits": [0.0, 2.0]},
        index=actions_idx,
    )
    fake_actions.attrs["bfinance_actions_source"] = "bfinance_lake_actions"

    with (
        policy(allow_unofficial=False),
        patch.object(Ticker, "dividends", new_callable=lambda: property(lambda self: fake_divs)),
        patch.object(Ticker, "actions", new_callable=lambda: property(lambda self: fake_actions)),
    ):
        cal = t.calendar

    # Backward-compatible yfinance keys
    assert cal["Ex-Dividend Date"] == future_div_date
    assert cal["Earnings Date"] == []
    assert cal["Earnings High"] is None
    assert cal["Revenue Average"] is None

    # Enriched Indian corporate-action fields
    assert cal["ex_dividend_date"] == future_div_date
    assert cal["last_dividend_inr"] == pytest.approx(25.0)
    assert cal["provenance"] == "bfinance_lake_actions"
    assert len(cal["upcoming_events"]) == 2
    assert cal["upcoming_events"][0] == {
        "date": future_div_date.isoformat(),
        "type": "dividend",
        "value": 25.0,
    }
    assert cal["upcoming_events"][1] == {
        "date": future_split_date.isoformat(),
        "type": "split",
        "value": 2.0,
    }


def test_calendar_empty_data_returns_unavailable_provenance() -> None:
    t = Ticker("NODIV.NS", cache_ttl_hours=0)
    empty_divs = pd.Series(dtype=float, name="Dividends")
    empty_actions = pd.DataFrame(columns=["Dividends", "Stock Splits"])

    with (
        policy(allow_unofficial=False),
        patch.object(Ticker, "dividends", new_callable=lambda: property(lambda self: empty_divs)),
        patch.object(Ticker, "actions", new_callable=lambda: property(lambda self: empty_actions)),
    ):
        cal = t.calendar

    assert cal["Ex-Dividend Date"] is None
    assert cal["ex_dividend_date"] is None
    assert cal["last_dividend_inr"] is None
    assert cal["upcoming_events"] == []
    assert cal["provenance"] == "unavailable"


# ---------------------------------------------------------------------------
# 4. allow_unofficial=False Gating (Screener + Trendlyne)
# ---------------------------------------------------------------------------


def test_allow_unofficial_false_blocks_screener_and_records_degradation() -> None:
    mock_screener = MagicMock()
    mock_screener.get_company_profile = AsyncMock(
        side_effect=AssertionError("Screener network call should never execute!")
    )
    t = Ticker("TCS.NS", cache_ttl_hours=0, screener_client=mock_screener)

    with policy(allow_unofficial=False):
        profile = t.profile

    assert profile.company_id == 0
    mock_screener.get_company_profile.assert_not_called()
    assert any("allow_unofficial=False" in w for w in t.data_warnings)


def test_allow_unofficial_false_raises_when_raise_errors_true() -> None:
    mock_screener = MagicMock()
    mock_screener.get_company_profile = AsyncMock()
    t = Ticker("TCS.NS", cache_ttl_hours=0, screener_client=mock_screener, raise_errors=True)

    with (
        policy(allow_unofficial=False),
        pytest.raises(UpstreamServiceError, match="allow_unofficial=False"),
    ):
        _ = t.profile

    mock_screener.get_company_profile.assert_not_called()


def test_allow_unofficial_false_blocks_trendlyne_methods_and_records_degradation() -> None:
    t = Ticker("TCS.NS", cache_ttl_hours=0, trendlyne_sections=True)

    with (
        policy(allow_unofficial=False),
        patch.object(
            Ticker,
            "_section_client",
            side_effect=AssertionError("Trendlyne client should never be instantiated!"),
        ),
    ):
        news = t.trendlyne_news()
        reports = t.trendlyne_reports()
        sh = t.trendlyne_shareholding()
        deals = t.trendlyne_deals()
        zone = t.trendlyne_buy_sell_zone()
        tech = t.trendlyne_technicals()
        swot = t.trendlyne_swot()

    assert news == []
    assert isinstance(reports, pd.DataFrame) and reports.empty
    assert isinstance(sh, pd.DataFrame) and sh.empty
    assert isinstance(deals, pd.DataFrame) and deals.empty
    assert zone == {}
    assert isinstance(tech, pd.DataFrame) and tech.empty
    assert swot == {}
    assert len(t.data_warnings) >= 7
    assert all("allow_unofficial=False" in w for w in t.data_warnings)


def test_allow_unofficial_false_blocks_statement_fallback() -> None:
    t = Ticker("TCS.NS", cache_ttl_hours=0, statement_fallback=True)
    with policy(allow_unofficial=False):
        df, err = t._fallback_statement_frame("income", "annual")
    assert df.empty
    assert err is not None and "allow_unofficial=False" in err


def test_shareholding_respects_prefer_lake_false() -> None:
    t = Ticker("TCS.NS", cache_ttl_hours=0)
    t._profile = CompanyProfile(
        symbol="TCS",
        company_id=1,
        name="TCS",
        shareholding=FinancialStatement(
            headers=["Dec 2025"],
            rows={"Promoters": [71.77]},
        ),
    )

    with (
        policy("lake_first", prefer_lake=False),
        patch("bfinance.lake.client.default_lake", side_effect=AssertionError("Lake should be skipped")),
    ):
        df = t.shareholding

    assert not df.empty
    assert float(df.loc["Promoters", "Dec 2025"]) == pytest.approx(71.77)


# ---------------------------------------------------------------------------
# 5. Tickers.history_async() Concurrency & Error Isolation
# ---------------------------------------------------------------------------


def _sample_ohlcv(base: float) -> pd.DataFrame:
    idx = pd.DatetimeIndex(["2025-01-01", "2025-01-02"], tz="Asia/Kolkata", name="Date")
    return pd.DataFrame(
        {
            "Open": [base, base + 1.0],
            "High": [base + 2.0, base + 3.0],
            "Low": [base - 1.0, base],
            "Close": [base + 0.5, base + 1.5],
            "Volume": [1000, 2000],
            "Dividends": [0.0, 0.0],
            "Stock Splits": [0.0, 0.0],
        },
        index=idx,
    )


def test_tickers_history_async_bounded_concurrency_and_error_isolation() -> None:
    batch = Tickers(["INFY.NS", "TCS.NS", "BAD.NS", "RELIANCE.NS"], cache_ttl_hours=0)

    active = 0
    peak_active = 0

    async def _fake_history_async(self: Ticker, **kwargs) -> pd.DataFrame:
        nonlocal active, peak_active
        active += 1
        peak_active = max(peak_active, active)
        try:
            await asyncio.sleep(0.02)
            if self.symbol == "BAD":
                raise RuntimeError("simulated upstream failure")
            prices = {"INFY": 1500.0, "TCS": 4000.0, "RELIANCE": 2500.0}
            return _sample_ohlcv(prices[self.symbol])
        finally:
            active -= 1

    with patch.object(Ticker, "history_async", new=_fake_history_async):
        df = asyncio.run(batch.history_async(period="5d", interval="1d", max_concurrency=2))

    assert peak_active <= 2
    assert peak_active >= 2
    assert isinstance(df, pd.DataFrame)
    assert isinstance(df.columns, pd.MultiIndex)
    assert df.columns.names == ["Price", "Ticker"]
    assert df.index.tz is None
    assert float(df[("Close", "INFY.NS")].iloc[0]) == pytest.approx(1500.5)
    assert float(df[("Close", "TCS.NS")].iloc[0]) == pytest.approx(4000.5)
    assert float(df[("Close", "RELIANCE.NS")].iloc[0]) == pytest.approx(2500.5)
    # Failed ticker is isolated as all-NaN columns
    assert ("Close", "BAD.NS") in df.columns
    assert df[("Close", "BAD.NS")].isna().all()


def test_tickers_history_async_group_by_ticker_and_raise_errors() -> None:
    batch = Tickers(["INFY.NS", "BAD.NS"], cache_ttl_hours=0)

    async def _fake_history_async(self: Ticker, **kwargs) -> pd.DataFrame:
        if self.symbol == "BAD":
            raise RuntimeError("boom")
        return _sample_ohlcv(1500.0)

    with patch.object(Ticker, "history_async", new=_fake_history_async):
        df = asyncio.run(batch.history_async(group_by="ticker"))
        assert df.columns.names == ["Ticker", "Price"]
        assert float(df[("INFY.NS", "Close")].iloc[0]) == pytest.approx(1500.5)
        assert np.isnan(df[("BAD.NS", "Close")].iloc[0])

        with pytest.raises(RuntimeError, match="boom"):
            asyncio.run(batch.history_async(raise_errors=True))
