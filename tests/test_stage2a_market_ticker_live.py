"""
Stage 2A regression and live-data tests for Market, Ticker, Download, Config & Utils.
"""

from __future__ import annotations

import asyncio
from types import SimpleNamespace
from unittest.mock import AsyncMock

import numpy as np
import pandas as pd
import pytest

import bfinance as bf
from bfinance.market.corporate import ACTIONS_SOURCE_NSE, CorporateActionsEngine
from bfinance.market.ohlcv import OHLCVEngine, RealOHLCUnavailableError
from bfinance.market.quotes import QuoteEngine
from bfinance.models.company import CompanyProfile, TopRatios
from bfinance.utils.async_bridge import run_async
from bfinance.utils.exceptions import TickerNotFoundError, UpstreamServiceError


def _assert_ohlcv_integrity(df: pd.DataFrame, label: str = "") -> None:
    assert df is not None and not df.empty, f"{label}: expected non-empty OHLCV frame"
    for col in ("Open", "High", "Low", "Close", "Adj Close"):
        if col not in df.columns:
            continue
        s = pd.to_numeric(df[col], errors="coerce")
        assert not np.isinf(s).any(), f"{label}: {col} contains Inf"
        assert not s.isna().any(), f"{label}: {col} contains NaN"
        assert (s > 0).all(), f"{label}: {col} contains non-positive/0.0 price (min={s.min()})"
    if all(c in df.columns for c in ("Open", "High", "Low", "Close")):
        o, h, l, cl = df["Open"], df["High"], df["Low"], df["Close"]
        assert (h + 1e-6 >= np.maximum(o, cl)).all(), f"{label}: High < max(Open, Close)"
        assert (l - 1e-6 <= np.minimum(o, cl)).all(), f"{label}: Low > min(Open, Close)"


# =============================================================================
# Offline Regression Tests (run in both `pytest -m "not live"` and full runs)
# =============================================================================


class TestStage2AOfflineRegressions:
    def test_start_after_end_raises_value_error_early(self):
        engine = OHLCVEngine(screener_client=SimpleNamespace())
        with pytest.raises(ValueError, match="must be on or before end"):
            asyncio.run(
                engine.fetch_history("RELIANCE", start="2026-11-20", end="2026-11-10", auto_adjust=False)
            )

    def test_post_2024_empty_bhavcopy_error_does_not_claim_archive_floor(self, monkeypatch):
        from bfinance.market import ohlcv as ohlcv_mod

        monkeypatch.setattr(ohlcv_mod, "bhavcopy_range", lambda s, e: pd.DataFrame())
        engine = OHLCVEngine(screener_client=SimpleNamespace())
        with pytest.raises(RealOHLCUnavailableError) as exc_info:
            engine._bhavcopy_network_rows_blocking("RELIANCE", "RELIANCE", "2026-11-28", "2026-11-29")
        msg = str(exc_info.value)
        assert "2024-01-01" not in msg
        assert "weekend" in msg.lower() or "holiday" in msg.lower()

    def test_pre_2024_empty_bhavcopy_error_mentions_archive_floor(self, monkeypatch):
        from bfinance.market import ohlcv as ohlcv_mod

        monkeypatch.setattr(ohlcv_mod, "bhavcopy_range", lambda s, e: pd.DataFrame())
        engine = OHLCVEngine(screener_client=SimpleNamespace())
        with pytest.raises(RealOHLCUnavailableError) as exc_info:
            engine._bhavcopy_network_rows_blocking("RELIANCE", "RELIANCE", "2022-01-01", "2022-01-10")
        assert "2024-01-01" in str(exc_info.value)

    def test_index_ticker_short_circuits_screener_profile_calls(self):
        mock_client = SimpleNamespace(get_company_profile=AsyncMock())
        t = bf.Ticker("^NSEI", screener_client=mock_client, cache_ttl_hours=0)
        p1 = t.profile
        p2 = t.get_profile()
        _ = t.ratios
        assert p1.company_id == 0
        assert p2.company_id == 0
        mock_client.get_company_profile.assert_not_called()

    def test_ticker_not_found_is_negatively_cached_while_transient_error_retries(self):
        calls = []

        async def _always_404(sym, force_refresh=False):
            calls.append(sym)
            raise TickerNotFoundError(f"Ticker {sym!r} not found")

        t_404 = bf.Ticker("NO_SUCH_SYM_XYZ", screener_client=SimpleNamespace(get_company_profile=_always_404), cache_ttl_hours=0)
        with bf.policy("live_only"):
            _ = t_404.profile
            _ = t_404.profile
            _ = t_404.ratios
            assert len(calls) == 1
            # force_refresh clears negative cache
            _ = t_404.get_profile(force_refresh=True)
            assert len(calls) == 2

        transient_calls = []

        async def _flaky_403(sym, force_refresh=False):
            transient_calls.append(sym)
            if len(transient_calls) == 1:
                raise UpstreamServiceError("403 temporary block")
            return CompanyProfile(symbol=sym, company_id=42, name="Recovered Ltd")

        t_flaky = bf.Ticker("FLAKY", screener_client=SimpleNamespace(get_company_profile=_flaky_403), cache_ttl_hours=0)
        with bf.policy("live_only"):
            p1 = t_flaky.profile
            assert p1.company_id == 0
            p2 = t_flaky.profile
            assert p2.company_id == 42
            assert len(transient_calls) == 2

    @pytest.mark.lake_policy
    def test_renamed_symbol_resolves_via_lake_on_screener_404(self, monkeypatch):
        requested = []

        async def _fake_profile(sym, force_refresh=False):
            requested.append(sym)
            if sym == "ZOMATO":
                raise TickerNotFoundError("ZOMATO not found")
            return CompanyProfile(
                symbol="ETERNAL",
                company_id=999,
                name="Eternal Ltd",
                ratios=TopRatios(current_price=375.0, roe=0.94, roce=1.2, stock_pe=700.0),
            )

        fake_lake = SimpleNamespace(
            resolve=lambda s: SimpleNamespace(symbol="ETERNAL") if s.upper() == "ZOMATO" else SimpleNamespace(symbol=s)
        )
        import bfinance.lake.client as lake_client_mod

        monkeypatch.setattr(lake_client_mod, "default_lake", lambda: fake_lake)
        with bf.policy("lake_first"):
            t = bf.Ticker("ZOMATO", screener_client=SimpleNamespace(get_company_profile=_fake_profile), cache_ttl_hours=0)
            prof = t.profile
            assert prof.name == "Eternal Ltd"
            assert requested == ["ZOMATO", "ETERNAL"]

            # Also verify OHLCVEngine._load_profile resolves renamed symbols
            engine = OHLCVEngine(screener_client=SimpleNamespace(get_company_profile=_fake_profile))
            p_ohlcv = asyncio.run(engine._load_profile("ZOMATO"))
            assert p_ohlcv.name == "Eternal Ltd"

    @pytest.mark.lake_policy
    def test_remote_lake_used_under_lake_first_for_corporate_actions_and_screens(self, monkeypatch):
        ca_df = pd.DataFrame(
            {
                "ExDate": ["2024-08-19"],
                "DividendPerShareRs": [10.0],
                "ShareMultiplier": [1.0],
            }
        )
        scr_df = pd.DataFrame(
            {
                "Symbol": ["TCS", "INFY"],
                "CompanyName": ["TCS Ltd", "Infosys Ltd"],
                "Close": [2500.0, 1500.0],
                "MarketCap_Cr": [900000.0, 600000.0],
                "PE": [18.0, 20.0],
                "ROCE_Pct": [60.0, 35.0],
                "ROE_Pct": [50.0, 30.0],
                "DebtToEquity": [0.05, 0.08],
            }
        )
        fake_lake = SimpleNamespace(
            has_local=False,
            lake_url="https://example.invalid/lake",
            has_actions_archive=False,
            corporate_actions=lambda sym, include_non_adjusting=True: ca_df,
            screener=lambda: scr_df,
            _read_table=lambda rel: pd.DataFrame(),
        )
        import bfinance.lake.client as lake_client_mod

        monkeypatch.setattr(lake_client_mod, "default_lake", lambda: fake_lake)

        with bf.policy("lake_first"):
            resolved = asyncio.run(CorporateActionsEngine.resolve_actions_async("M&M"))
            assert resolved.source == ACTIONS_SOURCE_NSE
            assert len(resolved.dividends) == 1
            assert float(resolved.dividends.iloc[0]) == pytest.approx(10.0)

            df_scr = bf.screens.magic_formula.run(max_stocks=5)
            assert df_scr.attrs.get("bfinance_screen_source") == "bfinance_lake_duckdb"
            assert list(df_scr["Symbol"]) == ["TCS", "INFY"]

            t = bf.Ticker("M&M", screener_client=SimpleNamespace(), cache_ttl_hours=0)
            act = t.actions
            assert not act.empty
            assert float(act["Dividends"].iloc[0]) == pytest.approx(10.0)

    @pytest.mark.lake_policy
    def test_policy_contextvar_propagates_inside_active_asyncio_loop(self):
        async def _inner():
            observed = {}
            for mode in ("lake_first", "live_only", "lake_only"):
                with bf.policy(mode):
                    async def _read_cfg():
                        return bf.get_config().policy

                    observed[mode] = run_async(_read_cfg())
            return observed

        res = asyncio.run(_inner())
        assert res == {
            "lake_first": "lake_first",
            "live_only": "live_only",
            "lake_only": "lake_only",
        }

    def test_roe_unit_semantics_decimal_in_info_vs_percent_in_ratios(self):
        profile = CompanyProfile(
            symbol="TCS",
            company_id=1,
            name="Tata Consultancy Services Ltd",
            ratios=TopRatios(current_price=2500.0, roe=51.8, roce=63.0, dividend_yield=2.45),
        )
        info = QuoteEngine.build_info_dict(profile, latest_price=2500.0)
        assert profile.ratios.roe == pytest.approx(51.8)
        assert info["returnOnEquity"] == pytest.approx(0.518)
        assert info["returnOnCapitalEmployed"] == pytest.approx(63.0)
        assert info["dividendYield"] == pytest.approx(2.45)


# =============================================================================
# Live End-to-End Tests (run via `pytest -q tests/test_stage2a_market_ticker_live.py`)
# =============================================================================


@pytest.mark.live
@pytest.mark.lake_policy
class TestStage2ALiveMatrix:
    @pytest.mark.parametrize(
        "symbol",
        [
            "RELIANCE",
            "TCS",
            "HDFCBANK",
            "M&M",
            "ZOMATO",
            "ETERNAL",
            "500325.BO",
            "^NSEI",
            "^NSEBANK",
            "^INDIAVIX",
            "NIFTYBEES",
        ],
    )
    def test_live_history_1mo_all_symbols_and_integrity(self, symbol):
        with bf.policy("lake_first"):
            df = bf.Ticker(symbol).history(period="1mo", auto_adjust=True)
            _assert_ohlcv_integrity(df, symbol)
            assert "Adj Close" not in df.columns

    def test_live_reliance_periods_auto_adjust_and_date_edges(self):
        with bf.policy("lake_first"):
            t = bf.Ticker("RELIANCE")
            for p in ("1d", "5d", "1mo", "1y", "5y"):
                df = t.history(period=p, auto_adjust=True)
                _assert_ohlcv_integrity(df, f"RELIANCE/{p}")

            df_unadj = t.history(period="1y", auto_adjust=False)
            _assert_ohlcv_integrity(df_unadj, "RELIANCE/1y/unadj")
            assert "Adj Close" in df_unadj.columns

            df_range = t.history(start="2026-11-01", end="2026-11-30", auto_adjust=True)
            _assert_ohlcv_integrity(df_range, "RELIANCE/range")

            with pytest.raises(ValueError, match="must be on or before end"):
                t.history(start="2026-11-20", end="2026-11-10")

            df_wknd = t.history(start="2026-11-28", end="2026-11-29", auto_adjust=False)
            assert df_wknd.empty

    def test_live_ticker_properties_and_unit_semantics(self):
        with bf.policy("lake_first"):
            t = bf.Ticker("RELIANCE")
            info = t.info
            fi = t.fast_info
            prof = t.profile
            prof2 = t.get_profile()
            rat = t.ratios
            assert isinstance(info, dict) and info.get("currentPrice", 0) > 0
            assert fi.last_price is not None and fi.last_price > 0
            assert prof.name and prof2.name == prof.name
            assert rat.roe is not None and info["returnOnEquity"] == pytest.approx(rat.roe / 100.0, rel=1e-4)
            assert not t.actions.empty
            assert not t.dividends.empty
            assert not t.splits.empty
            assert not t.income_stmt.empty
            assert not t.balance_sheet.empty
            assert not t.cashflow.empty
            assert not t.shareholding.empty
            assert isinstance(t.custom_ratios, dict) and len(t.custom_ratios) > 0

    def test_live_mm_bse_and_renamed_zomato_eternal(self):
        with bf.policy("lake_first"):
            # M&M and 500325.BO get real corporate actions from Lake
            t_mm = bf.Ticker("M&M")
            assert not t_mm.actions.empty
            assert not t_mm.dividends.empty
            assert not t_mm.splits.empty

            t_bse = bf.Ticker("500325.BO")
            assert not t_bse.actions.empty
            assert not t_bse.dividends.empty
            assert not t_bse.splits.empty

            # ZOMATO resolves seamlessly to ETERNAL
            t_zom = bf.Ticker("ZOMATO")
            t_ete = bf.Ticker("ETERNAL")
            assert t_zom.profile.name == t_ete.profile.name
            assert not t_zom.income_stmt.empty
            h_zom = t_zom.history(period="1mo", auto_adjust=True)
            h_ete = t_ete.history(period="1mo", auto_adjust=True)
            assert float(h_zom["Close"].iloc[-1]) == pytest.approx(float(h_ete["Close"].iloc[-1]))

    def test_live_download_mixed_valid_renamed_invalid(self):
        with bf.policy("lake_first"):
            dl = bf.download(
                ["RELIANCE", "M&M", "ZOMATO", "ETERNAL", "INVALID_TICKER_XYZ999"],
                period="1mo",
                progress=False,
            )
            assert not dl.empty
            close = dl["Close"]
            for ok_sym in ("RELIANCE", "M&M", "ZOMATO", "ETERNAL"):
                assert close[ok_sym].notna().sum() > 0, f"{ok_sym} should have valid prices"
            assert close["INVALID_TICKER_XYZ999"].isna().all()
            assert float(close["ZOMATO"].dropna().iloc[-1]) == pytest.approx(
                float(close["ETERNAL"].dropna().iloc[-1])
            )

    def test_live_policy_modes_and_rupee_parity_sync_and_async(self):
        def _check():
            with bf.policy("lake_first"):
                df_lf = bf.Ticker("RELIANCE").history(period="5d", auto_adjust=False)
            with bf.policy("lake_only"):
                df_lo = bf.Ticker("RELIANCE").history(period="5d", auto_adjust=False)
            with bf.policy("live_only"):
                df_lv = bf.Ticker("RELIANCE").history(period="5d", auto_adjust=False)
            assert not df_lf.empty and not df_lo.empty and not df_lv.empty
            common = df_lf.index.intersection(df_lv.index)
            assert len(common) >= 3
            max_diff = float((df_lf.loc[common, "Close"] - df_lv.loc[common, "Close"]).abs().max())
            assert max_diff == pytest.approx(0.0, abs=1e-6)

        _check()
        asyncio.run(asyncio.to_thread(_check))

        async def _inside_loop():
            _check()

        asyncio.run(_inside_loop())

    def test_live_screens_under_lake_first_and_lake_only(self):
        with bf.policy("lake_first"):
            for sname in ("coffee_can", "debt_free_compounders", "magic_formula", "undervalued_growth"):
                df = getattr(bf.screens, sname).run(max_stocks=5)
                assert not df.empty
                assert df.attrs.get("bfinance_screen_source") == "bfinance_lake_duckdb"

        with bf.policy("lake_only"):
            hd = bf.screens.high_dividend_yield.run(max_stocks=5)
            assert hd.empty
            assert hd.attrs.get("bfinance_screen_omitted_reason")
