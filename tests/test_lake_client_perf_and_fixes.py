"""Regression and parity tests for LakeClient bug fixes and pure-Python optimizations."""

from __future__ import annotations

import json
import warnings
from pathlib import Path
from unittest.mock import patch

import httpx
import numpy as np
import pandas as pd
import pytest

from bfinance.lake.client import LakeClient, _apply_adjustments, _parse_mixed_dates
from bfinance.utils.http import CircuitBreakerOpenError, HostCircuitBreaker


def _write_pq(path: Path, df: pd.DataFrame) -> None:
    pytest.importorskip("pyarrow")
    path.parent.mkdir(parents=True, exist_ok=True)
    df.to_parquet(path, index=False)


def test_parse_mixed_dates_mixed_tz_no_warning_and_naive_ns() -> None:
    raw = pd.Series(
        [
            "2024-03-04",
            "2024-05-06T09:15:00Z",
            "2024-05-06T14:45:00+05:30",
            "04-03-2024",
            "01-Dec-2024",
            None,
        ]
    )
    with warnings.catch_warnings(record=True) as caught:
        warnings.simplefilter("always")
        parsed = _parse_mixed_dates(raw)

    future_warnings = [w for w in caught if issubclass(w.category, FutureWarning)]
    assert not future_warnings
    assert parsed.dtype == np.dtype("datetime64[ns]")
    assert parsed.iloc[0] == pd.Timestamp("2024-03-04")
    assert parsed.iloc[1] == pd.Timestamp("2024-05-06 09:15:00")
    assert parsed.iloc[2] == pd.Timestamp("2024-05-06 09:15:00")
    assert parsed.iloc[3] == pd.Timestamp("2024-03-04")
    assert parsed.iloc[4] == pd.Timestamp("2024-12-01")
    assert pd.isna(parsed.iloc[5])
    assert getattr(parsed.dt, "tz", None) is None


def test_apply_adjustments_vectorized_same_day_collapse_and_future_splits() -> None:
    # Friday 2024-01-05, Monday 2024-01-08, Tuesday 2024-01-09
    ohlc = pd.DataFrame(
        [
            {"Date": "2024-01-05", "Open": 200.0, "High": 204.0, "Low": 198.0, "Close": 200.0, "PrevClose": 200.0, "TurnoverValue": 1e6, "Volume": 1000.0},
            {"Date": "2024-01-08", "Open": 50.0, "High": 52.0, "Low": 49.0, "Close": 50.0, "PrevClose": 50.0, "TurnoverValue": 1e6, "Volume": 4000.0},
            {"Date": "2024-01-09", "Open": 48.0, "High": 49.0, "Low": 47.0, "Close": 48.0, "PrevClose": 50.0, "TurnoverValue": 1e6, "Volume": 4000.0},
        ]
    )
    # Saturday + Sunday actions both map via searchsorted(side='left') to Monday 2024-01-08
    # Plus a post-window 2:1 split on 2024-06-01
    actions = pd.DataFrame(
        [
            {"ExDate": "2024-01-06", "DividendPerShareRs": 2.0, "ShareMultiplier": 2.0},
            {"ExDate": "2024-01-07", "DividendPerShareRs": 3.0, "ShareMultiplier": 2.0},
            {"ExDate": "2024-01-09", "DividendPerShareRs": 0.0, "ShareMultiplier": 2.0},
            {"ExDate": "2024-01-09", "DividendPerShareRs": 0.0, "ShareMultiplier": 0.5},  # cancels to 1.0
            {"ExDate": "2024-06-01", "DividendPerShareRs": 0.0, "ShareMultiplier": 2.0},  # future split
        ]
    )

    raw = _apply_adjustments(ohlc, actions, mode="raw")
    # Monday accumulates 2.0 + 3.0 = 5.0 dividend and 2.0 * 2.0 = 4.0 split
    assert raw.loc[1, "Dividends"] == pytest.approx(5.0)
    assert raw.loc[1, "Stock Splits"] == pytest.approx(4.0)
    # Canceling splits on Tuesday remain 0.0
    assert raw.loc[2, "Stock Splits"] == pytest.approx(0.0)

    sa = _apply_adjustments(ohlc, actions, mode="split_adjusted")
    # Post-window 2:1 halves all rows; Monday 4:1 divides Friday by 4 as well => Friday factor = 1/8 = 0.125
    assert sa.loc[0, "Close"] == pytest.approx(200.0 / 8.0)
    assert sa.loc[1, "Close"] == pytest.approx(50.0 / 2.0)
    assert sa.loc[2, "Close"] == pytest.approx(48.0 / 2.0)
    assert sa.loc[0, "Volume"] == pytest.approx(8000.0)

    tr = _apply_adjustments(ohlc, actions, mode="total_return")
    # Dividend on Monday = 5.0 vs Friday raw close 200.0 => div_step = 1 - 5/200 = 0.975
    assert tr.loc[0, "Close"] == pytest.approx(round(200.0 * 0.125 * 0.975, 4))
    assert tr.loc[1, "Close"] == pytest.approx(25.0)


def test_corporate_actions_indexed_lookup_and_reload_invalidation(tmp_path: Path) -> None:
    _write_pq(
        tmp_path / "universe" / "security_master_unified.parquet",
        pd.DataFrame(
            [
                {
                    "symbol": "ACME",
                    "bse_code": "500999",
                    "isin": "INE999A01011",
                    "company_name": "Acme Corp",
                    "aliases_json": json.dumps(["ACME", "ACMEOLD"]),
                    "primary_exchange": "NSE",
                }
            ]
        ),
    )
    _write_pq(
        tmp_path / "actions" / "nse_corporate_actions.parquet",
        pd.DataFrame(
            [
                {"symbol": " acme ", "ExDate": "2023-06-15", "ActionType": "DIVIDEND", "ShareMultiplier": 1.0, "DividendPerShareRs": 10.0},
                {"symbol": "ACMEOLD", "ExDate": "2021-04-10", "ActionType": "SPLIT", "ShareMultiplier": 2.0, "DividendPerShareRs": 0.0},
                {"symbol": "OTHER", "ExDate": "2023-06-15", "ActionType": "DIVIDEND", "ShareMultiplier": 1.0, "DividendPerShareRs": 99.0},
            ]
        ),
    )
    _write_pq(
        tmp_path / "actions" / "bse_corporate_actions.parquet",
        pd.DataFrame(
            [
                {"scrip_code": "500999.0", "ExDate": "2023-06-15", "ActionType": "DIVIDEND", "ShareMultiplier": 1.0, "DividendPerShareRs": 10.0},
            ]
        ),
    )

    lc = LakeClient(lake_dir=tmp_path)
    nse_ca = lc.corporate_actions("ACME", exchange="NSE")
    assert len(nse_ca) == 2
    assert list(nse_ca["ExDate"]) == [pd.Timestamp("2021-04-10"), pd.Timestamp("2023-06-15")]

    bse_ca = lc.corporate_actions("500999.BO", exchange="BSE")
    # BSE gets its dividend plus NSE's missing 2021 split merged in
    assert len(bse_ca) == 2
    assert set(bse_ca["ExDate"]) == {pd.Timestamp("2021-04-10"), pd.Timestamp("2023-06-15")}

    # Update parquet on disk and reload -> index must refresh
    _write_pq(
        tmp_path / "actions" / "nse_corporate_actions.parquet",
        pd.DataFrame(
            [
                {"symbol": "ACME", "ExDate": "2024-07-01", "ActionType": "DIVIDEND", "ShareMultiplier": 1.0, "DividendPerShareRs": 15.0},
            ]
        ),
    )
    lc.reload()
    refreshed = lc.corporate_actions("ACME", exchange="NSE")
    assert len(refreshed) == 1
    assert refreshed.iloc[0]["DividendPerShareRs"] == pytest.approx(15.0)


def test_has_local_cache_and_history_bounded_year_glob(tmp_path: Path) -> None:
    _write_pq(
        tmp_path / "universe" / "security_master_unified.parquet",
        pd.DataFrame(
            [
                {
                    "symbol": "TESTX",
                    "bse_code": "500111",
                    "isin": "INE111A01011",
                    "company_name": "Test X",
                    "aliases_json": json.dumps(["TESTX"]),
                    "primary_exchange": "NSE",
                }
            ]
        ),
    )
    _write_pq(
        tmp_path / "actions" / "nse_corporate_actions.parquet",
        pd.DataFrame(
            [
                {"symbol": "TESTX", "ExDate": "2020-07-01", "ActionType": "SPLIT", "ShareMultiplier": 2.0, "DividendPerShareRs": 0.0},
            ]
        ),
    )
    _write_pq(
        tmp_path / "equities" / "nse_cm_2018.parquet",
        pd.DataFrame(
            [
                {"Date": "2018-06-01", "Symbol": "TESTX", "Series": "EQ", "Open": 200.0, "High": 205.0, "Low": 195.0, "Close": 200.0, "Volume": 1000.0},
            ]
        ),
    )
    _write_pq(
        tmp_path / "equities" / "nse_cm_2022.parquet",
        pd.DataFrame(
            [
                {"Date": "2022-06-01", "Symbol": "TESTX", "Series": "EQ", "Open": 100.0, "High": 105.0, "Low": 95.0, "Close": 100.0, "Volume": 2000.0},
            ]
        ),
    )

    lc = LakeClient(lake_dir=tmp_path)
    assert lc.has_local is True
    # Subsequent has_local checks must use cache without invoking rglob
    with patch.object(Path, "rglob", side_effect=AssertionError("rglob should not be called when cached")):
        assert lc.has_local is True

    # history() with explicit end="2018-12-31" must NOT read 2022 parquet, yet still apply 2020 split
    read_paths: list[str] = []
    orig_read = lc._read_parquet_safe

    def _spy_read(path: Path, filters=None) -> pd.DataFrame:
        read_paths.append(path.name)
        return orig_read(path, filters=filters)

    with patch.object(lc, "_read_parquet_safe", side_effect=_spy_read):
        hist = lc.history("TESTX", start="2018-01-01", end="2018-12-31", mode="split_adjusted")

    assert "nse_cm_2018.parquet" in read_paths
    assert "nse_cm_2022.parquet" not in read_paths
    assert len(hist) == 1
    assert hist.iloc[0]["Close"] == pytest.approx(100.0)


def test_parse_frankfurter_fx_multiple_dates_independent_rates() -> None:
    payload = {
        "rates": {
            "2024-03-01": {"INR": 90.0, "USD": 1.1, "GBP": 0.85, "JPY": 160.0},
            "2024-03-04": {"INR": 92.0, "USD": 1.0, "GBP": 0.90, "JPY": 164.0},
        }
    }
    df = LakeClient._parse_frankfurter_fx(payload)
    assert len(df) == 2
    row0 = df[df["Date"] == "2024-03-01"].iloc[0]
    row1 = df[df["Date"] == "2024-03-04"].iloc[0]
    assert row0["USDINR"] == pytest.approx(90.0 / 1.1)
    assert row1["USDINR"] == pytest.approx(92.0 / 1.0)
    assert row0["GBPINR"] == pytest.approx(90.0 / 0.85)
    assert row1["GBPINR"] == pytest.approx(92.0 / 0.90)


def test_parse_mixed_dates_preserves_uniform_ist_midnight_calendar_day() -> None:
    raw = pd.Series(
        [
            "2024-03-04T00:00:00+05:30",
            "2024-12-01T00:00:00+05:30",
        ]
    )
    parsed = _parse_mixed_dates(raw)
    assert parsed.dtype == np.dtype("datetime64[ns]")
    assert getattr(parsed.dt, "tz", None) is None
    assert parsed.iloc[0] == pd.Timestamp("2024-03-04 00:00:00")
    assert parsed.iloc[1] == pd.Timestamp("2024-12-01 00:00:00")


def test_history_and_panel_total_return_preserve_post_end_dividends(tmp_path: Path) -> None:
    syms = [f"DIV{i}" for i in range(6)]
    _write_pq(
        tmp_path / "universe" / "security_master_unified.parquet",
        pd.DataFrame(
            [
                {
                    "symbol": s,
                    "bse_code": f"50020{i}",
                    "isin": f"INE20{i}A01011",
                    "company_name": f"Div Co {i}",
                    "aliases_json": json.dumps([s]),
                    "primary_exchange": "NSE",
                }
                for i, s in enumerate(syms)
            ]
        ),
    )
    # Post-end dividend of Rs 25 on 2020-06-02 when prev close (2020-06-01) is Rs 100 => 0.75 factor
    _write_pq(
        tmp_path / "actions" / "nse_corporate_actions.parquet",
        pd.DataFrame(
            [
                {
                    "symbol": s,
                    "ExDate": "2020-06-02",
                    "ActionType": "DIVIDEND",
                    "ShareMultiplier": 1.0,
                    "DividendPerShareRs": 25.0,
                }
                for s in syms
            ]
        ),
    )
    _write_pq(
        tmp_path / "equities" / "nse_cm_2018.parquet",
        pd.DataFrame(
            [
                {
                    "Date": "2018-06-01",
                    "Symbol": s,
                    "Series": "EQ",
                    "Open": 100.0,
                    "High": 102.0,
                    "Low": 98.0,
                    "Close": 100.0,
                    "PrevClose": 100.0,
                    "TurnoverValue": 1e6,
                    "Volume": 1000.0,
                }
                for s in syms
            ]
        ),
    )
    _write_pq(
        tmp_path / "equities" / "nse_cm_2020.parquet",
        pd.DataFrame(
            [
                row
                for s in syms
                for row in (
                    {
                        "Date": "2020-06-01",
                        "Symbol": s,
                        "Series": "EQ",
                        "Open": 100.0,
                        "High": 100.0,
                        "Low": 100.0,
                        "Close": 100.0,
                        "PrevClose": 100.0,
                        "TurnoverValue": 1e6,
                        "Volume": 1000.0,
                    },
                    {
                        "Date": "2020-06-02",
                        "Symbol": s,
                        "Series": "EQ",
                        "Open": 75.0,
                        "High": 75.0,
                        "Low": 75.0,
                        "Close": 75.0,
                        "PrevClose": 75.0,
                        "TurnoverValue": 1e6,
                        "Volume": 1000.0,
                    },
                )
            ]
        ),
    )

    lc = LakeClient(lake_dir=tmp_path)
    # total_return must read post-end 2020 parquet so 2018-06-01 reflects the 25% dividend step -> 75.0
    tr = lc.history("DIV0", start="2018-01-01", end="2018-12-31", mode="total_return")
    assert len(tr) == 1
    assert tr.iloc[0]["Close"] == pytest.approx(75.0)
    assert tr.iloc[0]["Adj Close"] == pytest.approx(75.0)

    # panel() (>5 symbols) in total_return must match history() -> 75.0
    pnl = lc.panel(syms, start="2018-01-01", end="2018-12-31", mode="total_return")
    assert pnl.loc[pd.Timestamp("2018-06-01"), "DIV0"] == pytest.approx(75.0)

    # raw & split_adjusted must still bound year-glob to 2018 (skipping 2020)
    read_paths: list[str] = []
    orig_read = lc._read_parquet_safe

    def _spy_read(path: Path, filters=None) -> pd.DataFrame:
        read_paths.append(path.name)
        return orig_read(path, filters=filters)

    lc.reload()
    with patch.object(lc, "_read_parquet_safe", side_effect=_spy_read):
        sa = lc.history("DIV0", start="2018-01-01", end="2018-12-31", mode="split_adjusted")
    assert "nse_cm_2018.parquet" in read_paths
    assert "nse_cm_2020.parquet" not in read_paths
    assert sa.iloc[0]["Close"] == pytest.approx(100.0)


def test_has_local_negative_result_not_stuck_when_parquet_appears_later(tmp_path: Path) -> None:
    empty_dir = tmp_path / "delayed_lake"
    empty_dir.mkdir()
    lc = LakeClient(lake_dir=empty_dir, lake_url="")
    assert lc.has_local is False

    # Adding parquet later must be detected without requiring reload()
    _write_pq(empty_dir / "equities" / "nse_cm_2025.parquet", pd.DataFrame([{"Date": "2025-01-02"}]))
    assert lc.has_local is True

    # Once True, cached without repeating rglob()
    with patch.object(Path, "rglob", side_effect=AssertionError("rglob should not be called when cached True")):
        assert lc.has_local is True


def test_lake_client_http_get_uses_circuit_breaker_and_jittered_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    breaker = HostCircuitBreaker(failure_threshold=2, recovery_timeout=30.0)
    sleeps: list[float] = []
    monkeypatch.setattr("bfinance.lake.client.time.sleep", lambda s: sleeps.append(s))
    monkeypatch.setattr("bfinance.lake.client.compute_jittered_backoff", lambda attempt, base=0.4, cap=2.5: 0.01 * (attempt + 1))

    lc = LakeClient(lake_dir=None, lake_url="https://example.invalid/lake", circuit_breaker=breaker)
    try:
        with patch.object(lc._http, "get", side_effect=[httpx.Response(503), httpx.Response(503)]):
            with pytest.raises(CircuitBreakerOpenError):
                lc._http_get_with_retry("https://cdn.invalid/pack.parquet", max_retries=3)
        assert sleeps == [0.01, 0.02]
        assert breaker.snapshot()["cdn.invalid"]["state"] == "open"
    finally:
        lc.close()
