"""Offline unit tests for Wave 5A SDK additions (W5A-BFINANCE-SDK)."""

from __future__ import annotations

import asyncio
import math
import threading
from datetime import date, datetime
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd
import pytest

from bfinance import costs
from bfinance.lake import LakeClient
from bfinance.lake import benchmark_returns as lake_benchmark_returns
from bfinance.ticker import Ticker

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _write_local_lake(tmp_path: Path) -> Path:
    """Create a minimal local Parquet lake with indices, equities, and corporate actions."""
    (tmp_path / "indices").mkdir(parents=True, exist_ok=True)
    (tmp_path / "equities").mkdir(parents=True, exist_ok=True)
    (tmp_path / "actions").mkdir(parents=True, exist_ok=True)
    (tmp_path / "metadata").mkdir(parents=True, exist_ok=True)

    # Indices parquet: NIFTY 50 (with TRI), NO_TRI_IDX (all-NaN TRI)
    idx_df = pd.DataFrame(
        {
            "Date": pd.to_datetime(
                [
                    "2025-01-01",
                    "2025-01-02",
                    "2025-01-03",
                    "2025-01-01",
                    "2025-01-02",
                    "2025-01-03",
                ]
            ),
            "IndexName": [
                "NIFTY 50",
                "NIFTY 50",
                "NIFTY 50",
                "NO TRI INDEX",
                "NO TRI INDEX",
                "NO TRI INDEX",
            ],
            "Close": [100.0, 102.0, 107.1, 200.0, 204.0, 206.04],
            "TRI": [1000.0, 1050.0, 1102.5, np.nan, np.nan, np.nan],
        }
    )
    idx_df.to_parquet(tmp_path / "indices" / "nifty_30y_ohlc_tri_pe.parquet", index=False)

    # Equities parquet: INFY, TCS
    eq_df = pd.DataFrame(
        {
            "Date": pd.to_datetime(
                ["2025-01-01", "2025-01-02", "2025-01-03", "2025-01-01", "2025-01-02"]
            ),
            "Symbol": ["INFY", "INFY", "INFY", "TCS", "TCS"],
            "Series": ["EQ", "EQ", "EQ", "EQ", "EQ"],
            "Open": [1500.0, 1510.0, 1520.0, 4000.0, 4050.0],
            "High": [1520.0, 1530.0, 1540.0, 4060.0, 4100.0],
            "Low": [1490.0, 1500.0, 1510.0, 3980.0, 4020.0],
            "Close": [1500.0, 1500.0, 1530.0, 4000.0, 4080.0],
            "PrevClose": [1490.0, 1500.0, 1500.0, 3990.0, 4000.0],
            "Volume": [100000, 110000, 120000, 50000, 60000],
            "TurnoverValue": [1.5e8, 1.65e8, 1.836e8, 2.0e8, 2.448e8],
        }
    )
    eq_df.to_parquet(tmp_path / "equities" / "nse_cm_2025.parquet", index=False)

    # Corporate actions parquet: includes positive divs, same-day special+interim div, zero, NaN, split
    ca_df = pd.DataFrame(
        {
            "symbol": ["INFY", "INFY", "INFY", "INFY", "INFY", "INFY"],
            "ExDate": [
                "2025-01-02",
                "2024-05-31",
                "2024-05-31",
                "2024-10-29",
                "2024-11-01",
                "2024-12-01",
            ],
            "ActionType": ["DIVIDEND", "DIVIDEND", "DIVIDEND", "DIVIDEND", "SPLIT", "DIVIDEND"],
            "DividendPerShareRs": [15.0, 20.0, 8.0, 21.0, 0.0, np.nan],
            "ShareMultiplier": [1.0, 1.0, 1.0, 1.0, 2.0, 1.0],
            "Purpose": [
                "Interim Dividend",
                "Final Dividend",
                "Special Dividend",
                "Interim Dividend",
                "Split 2:1",
                "Missing Amount",
            ],
        }
    )
    ca_df.to_parquet(tmp_path / "actions" / "nse_corporate_actions.parquet", index=False)

    return tmp_path


# ---------------------------------------------------------------------------
# (a) LakeClient.benchmark_returns & module wrapper
# ---------------------------------------------------------------------------


def test_benchmark_returns_tri_and_price_basis(tmp_path: Path) -> None:
    lake_dir = _write_local_lake(tmp_path)
    client = LakeClient(lake_dir=lake_dir, lake_url="")

    tri_rets = client.benchmark_returns("NIFTY 50", basis="TRI")
    assert isinstance(tri_rets, pd.Series)
    assert isinstance(tri_rets.index, pd.DatetimeIndex)
    assert list(tri_rets.index) == list(pd.to_datetime(["2025-01-02", "2025-01-03"]))
    assert np.allclose(tri_rets.to_numpy(), [0.05, 0.05], atol=1e-12)
    assert tri_rets.attrs["bfinance_provenance"] == "bfinance_lake_indices"
    assert tri_rets.attrs["bfinance_index_name"] == "NIFTY 50"
    assert tri_rets.attrs["bfinance_basis"] == "total_return_index"

    price_rets = client.benchmark_returns("NIFTY 50", basis="price")
    assert np.allclose(price_rets.to_numpy(), [0.02, 0.05], atol=1e-12)
    assert price_rets.attrs["bfinance_provenance"] == "bfinance_lake_indices"
    assert price_rets.attrs["bfinance_index_name"] == "NIFTY 50"
    assert price_rets.attrs["bfinance_basis"] == "price_return_index"
    client.close()


def test_benchmark_returns_refuses_missing_or_all_nan_tri(tmp_path: Path) -> None:
    lake_dir = _write_local_lake(tmp_path)
    client = LakeClient(lake_dir=lake_dir, lake_url="")

    # All-NaN TRI must refuse rather than fall back to Close
    with pytest.raises(ValueError, match="TRI"):
        client.benchmark_returns("NO TRI INDEX", basis="tri")

    # Missing TRI column entirely must also refuse
    no_tri_col_df = pd.DataFrame(
        {"Close": [100.0, 101.0]},
        index=pd.to_datetime(["2025-01-01", "2025-01-02"]),
    )
    no_tri_col_df.attrs["bfinance_index_name"] = "PRICE ONLY"
    with patch.object(client, "index_history", return_value=no_tri_col_df):
        with pytest.raises(ValueError, match="TRI"):
            client.benchmark_returns("PRICE ONLY", basis="tri")
        # Price basis still works on the same frame
        pr = client.benchmark_returns("PRICE ONLY", basis="price")
        assert np.allclose(pr.to_numpy(), [0.01])

    client.close()


def test_benchmark_returns_invalid_basis_and_empty_frame(tmp_path: Path) -> None:
    lake_dir = _write_local_lake(tmp_path)
    client = LakeClient(lake_dir=lake_dir, lake_url="")

    with pytest.raises(ValueError, match="basis"):
        client.benchmark_returns("NIFTY 50", basis="dividend")

    empty = client.benchmark_returns("UNKNOWN INDEX", basis="tri")
    assert isinstance(empty, pd.Series)
    assert empty.empty
    assert empty.dtype == float
    assert empty.attrs["bfinance_provenance"] == "bfinance_lake_indices"
    assert empty.attrs["bfinance_index_name"] == "UNKNOWN INDEX"
    assert empty.attrs["bfinance_basis"] == "total_return_index"
    client.close()


def test_benchmark_returns_module_wrapper(tmp_path: Path) -> None:
    lake_dir = _write_local_lake(tmp_path)
    client = LakeClient(lake_dir=lake_dir, lake_url="")
    with patch("bfinance.lake.client.default_lake", return_value=client):
        ser = lake_benchmark_returns("^NSEI", basis="tri")
        assert len(ser) == 2
        assert ser.attrs["bfinance_index_name"] == "NIFTY 50"
        assert ser.attrs["bfinance_basis"] == "total_return_index"
    client.close()


# ---------------------------------------------------------------------------
# (b) LakeClient.dividend_schedule & Ticker.dividend_schedule
# ---------------------------------------------------------------------------


def test_lake_dividend_schedule_parsing_aggregation_and_filtering(tmp_path: Path) -> None:
    lake_dir = _write_local_lake(tmp_path)
    client = LakeClient(lake_dir=lake_dir, lake_url="")

    full = client.dividend_schedule("INFY", exchange="nse")
    assert full == [
        (date(2024, 5, 31), 28.0),
        (date(2024, 10, 29), 21.0),
        (date(2025, 1, 2), 15.0),
    ]
    assert all(isinstance(d, date) and isinstance(v, float) and math.isfinite(v) and v > 0 for d, v in full)

    windowed = client.dividend_schedule("INFY", start="2024-06-01", end=date(2024, 12, 31))
    assert windowed == [(date(2024, 10, 29), 21.0)]

    assert client.dividend_schedule("TCS") == []
    client.close()


def test_ticker_dividend_schedule_uses_dividends_cascade_and_filters() -> None:
    t = Ticker("INFY.NS", cache_ttl_hours=0)
    idx = pd.DatetimeIndex(
        ["2024-10-29", "2024-05-31", "2025-01-02", "2025-02-01", "2025-03-01", "2025-04-01"],
        tz="Asia/Kolkata",
        name="Date",
    )
    fake_divs = pd.Series([21.0, 28.0, 15.0, 0.0, -5.0, float("nan")], index=idx, name="Dividends")

    with patch.object(Ticker, "dividends", new_callable=lambda: property(lambda self: fake_divs)):
        sched = t.dividend_schedule()
        assert sched == [
            (date(2024, 5, 31), 28.0),
            (date(2024, 10, 29), 21.0),
            (date(2025, 1, 2), 15.0),
        ]
        filtered = t.dividend_schedule(start=date(2024, 10, 1), end="2024-12-31")
        assert filtered == [(date(2024, 10, 29), 21.0)]

    empty_divs = pd.Series(dtype=float, name="Dividends")
    with patch.object(Ticker, "dividends", new_callable=lambda: property(lambda self: empty_divs)):
        assert t.dividend_schedule() == []


# ---------------------------------------------------------------------------
# (c) LakeClient._duck_lock, sql_async, batch_history_async
# ---------------------------------------------------------------------------


def test_lake_sql_async_concurrent_and_duck_lock(tmp_path: Path) -> None:
    lake_dir = _write_local_lake(tmp_path)
    client = LakeClient(lake_dir=lake_dir, lake_url="")

    assert hasattr(client, "_duck_lock")
    assert isinstance(client._duck_lock, type(threading.Lock()))

    async def _run_concurrent() -> list[pd.DataFrame]:
        queries = [
            client.sql_async("SELECT Symbol, COUNT(*) AS n FROM equities_nse WHERE Symbol = ? GROUP BY Symbol", ["INFY"]),
            client.sql_async("SELECT Symbol, COUNT(*) AS n FROM equities_nse WHERE Symbol = ? GROUP BY Symbol", ["TCS"]),
            client.sql_async("SELECT COUNT(*) AS total FROM equities_nse"),
            client.sql_async("SELECT COUNT(*) AS idx_rows FROM indices"),
        ]
        return await asyncio.gather(*queries)

    results = asyncio.run(_run_concurrent())
    assert int(results[0]["n"].iloc[0]) == 3
    assert int(results[1]["n"].iloc[0]) == 2
    assert int(results[2]["total"].iloc[0]) == 5
    assert int(results[3]["idx_rows"].iloc[0]) == 6
    client.close()


def test_lake_batch_history_async_isolates_failures_and_respects_auto_adjust(tmp_path: Path) -> None:
    lake_dir = _write_local_lake(tmp_path)
    client = LakeClient(lake_dir=lake_dir, lake_url="")

    orig_history = client.history

    def _flaky_history(query, **kwargs):
        if str(query) == "BADTICKER":
            raise RuntimeError("simulated bad ticker failure")
        return orig_history(query, **kwargs)

    with patch.object(client, "history", side_effect=_flaky_history):
        adj_batch = asyncio.run(
            client.batch_history_async(
                ["INFY", "BADTICKER", "TCS"],
                start="2025-01-01",
                end="2025-01-03",
                auto_adjust=True,
            )
        )
        raw_batch = asyncio.run(
            client.batch_history_async(
                ["INFY", "TCS"],
                start="2025-01-01",
                end="2025-01-03",
                auto_adjust=False,
            )
        )

    assert list(adj_batch.keys()) == ["INFY", "BADTICKER", "TCS"]
    assert not adj_batch["INFY"].empty
    assert adj_batch["INFY"].attrs["price_basis"] == "total_return"
    assert adj_batch["BADTICKER"].empty
    assert not adj_batch["TCS"].empty

    assert raw_batch["INFY"].attrs["price_basis"] == "as_traded"
    # On 2025-01-01, INFY had a Rs 15 dividend on 2025-01-02 so total_return Close < raw Close
    assert float(adj_batch["INFY"]["Close"].iloc[0]) < float(raw_batch["INFY"]["Close"].iloc[0])
    client.close()


# ---------------------------------------------------------------------------
# (d) bfinance.costs.quote_leg & CostsClient.quote_leg
# ---------------------------------------------------------------------------


def test_costs_quote_leg_matches_round_trip_legs() -> None:
    rt = costs.quote(
        costs.DELIVERY_BUY,
        costs.DELIVERY_SELL,
        trade_date="2026-04-15",
        buy_amount=10_000_000.0,
        sell_amount=10_000_000.0,
        brokerage_pct=0.03,
    )
    buy_leg = costs.quote_leg(
        costs.DELIVERY_BUY,
        trade_date="2026-04-15",
        amount=10_000_000.0,
        brokerage_pct=0.03,
    )
    sell_leg = costs.quote_leg(
        costs.SHAPES[costs.DELIVERY_SELL],
        trade_date=date(2026, 4, 15),
        amount=10_000_000.0,
        brokerage_pct=0.03,
    )
    assert isinstance(buy_leg, costs.Leg)
    assert buy_leg == rt.buy
    assert sell_leg == rt.sell

    # Intraday buy carries 0.003% stamp duty and 0 STT
    intra_buy = costs.quote_leg(
        costs.INTRADAY_BUY,
        trade_date=datetime(2026, 4, 15, 10, 30),
        amount=1_000_000.0,
    )
    assert intra_buy.side == "buy"
    assert intra_buy.stamp_duty_pct == costs.STAMP_DUTY_INTRADAY_PCT
    assert intra_buy.component_rupees(costs.STT) == 0.0

    # Options require explicit positive finite premium
    opt_leg = costs.quote_leg(
        costs.OPTION_SALE,
        trade_date="2026-04-15",
        amount=1_000_000.0,
        premium=50_000.0,
    )
    assert opt_leg.exchange_base == 50_000.0
    assert opt_leg.exchange_base_kind == costs.BASE_PREMIUM

    # CostsClient.quote_leg matches module-level quote_leg offline
    client_leg = costs.CostsClient().quote_leg(
        costs.DELIVERY_BUY,
        trade_date="2026-04-15",
        amount=10_000_000.0,
        brokerage_pct=0.03,
    )
    assert client_leg == buy_leg


def test_costs_quote_leg_validation_and_coverage_errors() -> None:
    with pytest.raises(ValueError, match="shape"):
        costs.quote_leg("not_a_shape", trade_date="2026-04-15", amount=100_000.0)

    for bad_amount in (0.0, -100.0, float("nan"), float("inf")):
        with pytest.raises(ValueError, match="amount"):
            costs.quote_leg(costs.DELIVERY_BUY, trade_date="2026-04-15", amount=bad_amount)

    with pytest.raises(ValueError, match="premium"):
        costs.quote_leg(costs.OPTION_SALE, trade_date="2026-04-15", amount=100_000.0)

    with pytest.raises(ValueError, match="premium"):
        costs.quote_leg(costs.OPTION_EXERCISED, trade_date="2026-04-15", amount=100_000.0, premium=0.0)

    with pytest.raises(costs.CostScheduleCoverageError):
        costs.quote_leg(costs.DELIVERY_BUY, trade_date="2019-06-01", amount=100_000.0)
