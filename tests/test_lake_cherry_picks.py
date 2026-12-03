"""Offline coverage for cherry-picked LakeClient methods and fixes on bfinance v3.

Follows the hermetic seam convention of ``test_v3_lake_and_upstox.py`` so every unit
test runs on a plain ``dev`` install without requiring ``pyarrow``, plus an optional
real-DuckDB integration check when ``duckdb`` is present.
"""

from __future__ import annotations

from pathlib import Path

import pandas as pd
import pytest

from bfinance.lake import LakeClient
from bfinance.lake import client as lake_mod

pytestmark = pytest.mark.lake_policy


def _make_stub_lake(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tables: dict[str, pd.DataFrame],
) -> LakeClient:
    """Create a local lake_dir with placeholder files and stub _read_parquet_safe."""
    root = tmp_path / "lake"
    for rel in tables:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"stub-parquet")
    client = LakeClient(lake_dir=root)

    def _read(path: Path, filters=None) -> pd.DataFrame:
        rel = Path(path).relative_to(root).as_posix()
        df = tables.get(rel)
        return df.copy() if df is not None else pd.DataFrame()

    monkeypatch.setattr(client, "_read_parquet_safe", _read)
    return client


def test_trading_days_filters_weekends_by_default(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    # 2025-10-17 Fri, 2025-10-18 Sat (Muhurat/DR), 2025-10-19 Sun, 2025-10-20 Mon
    client = _make_stub_lake(
        tmp_path,
        monkeypatch,
        {
            "indices/nifty_30y_ohlc_tri_pe.parquet": pd.DataFrame(
                [
                    {"IndexName": "NIFTY 50", "Date": "2025-10-17", "Close": 25000.0},
                    {"IndexName": "NIFTY 50", "Date": "2025-10-18", "Close": 25050.0},
                    {"IndexName": "NIFTY 50", "Date": "2025-10-19", "Close": 25060.0},
                    {"IndexName": "NIFTY 50", "Date": "2025-10-20", "Close": 25100.0},
                ]
            ),
        },
    )
    try:
        weekday_only = client.trading_days()
        assert list(weekday_only.strftime("%Y-%m-%d")) == ["2025-10-17", "2025-10-20"]

        with_weekends = client.trading_days(include_weekends=True)
        assert list(with_weekends.strftime("%Y-%m-%d")) == [
            "2025-10-17",
            "2025-10-18",
            "2025-10-19",
            "2025-10-20",
        ]
    finally:
        client.close()


def test_symbol_changes_and_transitive_rename_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _make_stub_lake(
        tmp_path,
        monkeypatch,
        {
            "universe/security_master_unified.parquet": pd.DataFrame(
                [
                    {
                        "symbol": "ETERNAL",
                        "aliases_json": '["ETERNAL"]',
                        "bse_code": "543320",
                        "isin": "INE758T01015",
                        "company_name": "Eternal Limited",
                        "industry": "Consumer Services",
                        "face_value": 1.0,
                        "listing_date": "2021-07-23",
                        "primary_exchange": "NSE",
                    }
                ]
            ),
            "universe/nse_symbol_changes.parquet": pd.DataFrame(
                [
                    {"OldSymbol": "ZOMATO_OLD", "NewSymbol": "ZOMATO", "ChangeDate": "2021-07-01"},
                    {"OldSymbol": "ZOMATO", "NewSymbol": "ETERNAL", "ChangeDate": "2025-04-09"},
                ]
            ),
        },
    )
    try:
        changes = client.symbol_changes()
        assert len(changes) == 2
        assert changes.attrs["bfinance_provenance"] == "bfinance_lake_symbol_changes"

        id_old = client.resolve("ZOMATO")
        id_oldest = client.resolve("ZOMATO_OLD")
        id_new = client.resolve("ETERNAL")
        assert id_old.symbol == "ETERNAL"
        assert id_oldest.symbol == "ETERNAL"
        assert id_new.isin == "INE758T01015"
        assert set(id_old.aliases) >= {"ETERNAL", "ZOMATO", "ZOMATO_OLD"}
    finally:
        client.close()


def test_participant_vol_and_client_type_filter(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _make_stub_lake(
        tmp_path,
        monkeypatch,
        {
            "flows/fao_participant_vol_2025.parquet": pd.DataFrame(
                [
                    {"Date": "2025-05-02", "Client Type": "FII", "FutureIndexLong": 12000},
                    {"Date": "2025-05-02", "Client Type": "DII", "FutureIndexLong": 5000},
                    {"Date": "2025-05-05", "Client Type": "FII", "FutureIndexLong": 15000},
                ]
            ),
        },
    )
    try:
        all_vol = client.participant_vol(start="2025-05-01", end="2025-05-10")
        assert len(all_vol) == 3
        assert all_vol.attrs["bfinance_provenance"] == "bfinance_lake_participant_vol"

        fii_only = client.participant_vol(start="2025-05-01", end="2025-05-10", client_type="fii")
        assert len(fii_only) == 2
        assert list(fii_only["FutureIndexLong"]) == [12000, 15000]
    finally:
        client.close()


def test_continuous_futures_pandas_fallback_and_validation(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _make_stub_lake(
        tmp_path,
        monkeypatch,
        {
            "derivatives/nse_fo_2025.parquet": pd.DataFrame(
                [
                    # Expired contract should be excluded
                    {"Date": "2025-05-02", "Symbol": "CNX NIFTY", "OptionType": "XX", "ExpiryDate": "2025-04-24", "Close": 24000.0},
                    # Near month (rank 1)
                    {"Date": "2025-05-02", "Symbol": "CNX NIFTY", "OptionType": "XX", "ExpiryDate": "2025-05-29", "Close": 24500.0},
                    # Next month (rank 2)
                    {"Date": "2025-05-02", "Symbol": "NIFTY", "OptionType": "XX", "ExpiryDate": "2025-06-26", "Close": 24620.0},
                    # Option row must be ignored
                    {"Date": "2025-05-02", "Symbol": "NIFTY", "OptionType": "CE", "ExpiryDate": "2025-05-29", "Close": 250.0},
                    # Next day near & next
                    {"Date": "2025-05-05", "Symbol": "NIFTY", "OptionType": "XX", "ExpiryDate": "2025-05-29", "Close": 24700.0},
                    {"Date": "2025-05-05", "Symbol": "NIFTY", "OptionType": "XX", "ExpiryDate": "2025-06-26", "Close": 24830.0},
                ]
            ),
        },
    )
    monkeypatch.setattr(lake_mod, "_require_duckdb", lambda: (_ for _ in ()).throw(ImportError("no duckdb")))
    try:
        near = client.continuous_futures("NIFTY", contract=1, start="2025-05-01", end="2025-05-10")
        assert list(near["Close"]) == [24500.0, 24700.0]
        assert list(near["Symbol"]) == ["NIFTY", "NIFTY"]
        assert near.attrs["bfinance_provenance"] == "bfinance_lake_continuous_futures"

        nxt = client.continuous_futures("NIFTY", contract=2, start="2025-05-01", end="2025-05-10")
        assert list(nxt["Close"]) == [24620.0, 24830.0]

        with pytest.raises(ValueError, match="contract must be >= 1"):
            client.continuous_futures("NIFTY", contract=0)
        with pytest.raises(ValueError, match="Unsupported exchange"):
            client.continuous_futures("NIFTY", exchange="MCX")
    finally:
        client.close()


def test_continuous_futures_real_duckdb_path(tmp_path: Path) -> None:
    duckdb = pytest.importorskip("duckdb")
    lake = tmp_path / "lake"
    fo_path = lake / "derivatives" / "nse_fo_2025.parquet"
    fo_path.parent.mkdir(parents=True, exist_ok=True)
    with duckdb.connect(":memory:") as con:
        con.execute(
            f"""
            COPY (
                SELECT * FROM (VALUES
                    ('2025-05-02', 'CNX NIFTY', 'XX', '2025-04-24', 24000.0),
                    ('2025-05-02', 'CNX NIFTY', 'XX', '2025-05-29', 24500.0),
                    ('2025-05-02', 'NIFTY',     'XX', '2025-06-26', 24620.0),
                    ('2025-05-02', 'NIFTY',     'CE', '2025-05-29', 250.0),
                    ('2025-05-05', 'NIFTY',     'XX', '2025-05-29', 24700.0),
                    ('2025-05-05', 'NIFTY',     'XX', '2025-06-26', 24830.0)
                ) AS t(Date, Symbol, OptionType, ExpiryDate, Close)
            ) TO '{fo_path.as_posix()}' (FORMAT PARQUET)
            """
        )
    client = LakeClient(lake_dir=lake)
    try:
        near = client.continuous_futures("NIFTY", contract=1, start="2025-05-01", end="2025-05-10")
        assert list(near["Close"]) == [24500.0, 24700.0]
        assert list(near["Symbol"]) == ["NIFTY", "NIFTY"]
        nxt = client.continuous_futures("NIFTY", contract=2, start="2025-05-01", end="2025-05-10")
        assert list(nxt["Close"]) == [24620.0, 24830.0]
    finally:
        client.close()


def test_all_indices_and_index_constituents_live_and_pit_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = _make_stub_lake(
        tmp_path,
        monkeypatch,
        {
            "indices/all_indices_snapshot.parquet": pd.DataFrame(
                [
                    {"Date": "2025-05-01", "IndexName": "NIFTY 50", "LastPrice": 24400.0},
                    {"Date": "2025-05-02", "IndexName": "NIFTY 50", "LastPrice": 24500.0},
                    {"Date": "2025-05-02", "IndexName": "NIFTY BANK", "LastPrice": 54000.0},
                ]
            ),
            "indices/index_constituents_live.parquet": pd.DataFrame(
                [
                    {"Date": "2025-05-02", "IndexName": "NIFTY 50", "Symbol": "RELIANCE", "FFMC": 1000.0},
                    {"Date": "2025-05-02", "IndexName": "NIFTY 50", "Symbol": "HDFCBANK", "FFMC": 3000.0},
                ]
            ),
            "universe/nifty_constituents_pit.parquet": pd.DataFrame(
                [
                    {"SnapshotDate": "2025-03-31", "IndexName": "NIFTY NEXT 50", "Symbol": "HAL"},
                    {"SnapshotDate": "2025-04-30", "IndexName": "NIFTY NEXT 50", "Symbol": "BEL"},
                ]
            ),
        },
    )
    try:
        snap = client.all_indices()
        assert len(snap) == 2
        assert set(snap["IndexName"]) == {"NIFTY 50", "NIFTY BANK"}

        n50 = client.index_constituents("nifty 50")
        assert list(n50["Symbol"]) == ["HDFCBANK", "RELIANCE"]
        assert list(n50["WeightPct"]) == [75.0, 25.0]
        assert n50.attrs["bfinance_provenance"] == "bfinance_lake_index_constituents"

        next50 = client.index_constituents("NIFTY NEXT 50")
        assert list(next50["Symbol"]) == ["BEL"]
        assert next50.attrs["bfinance_provenance"] == "bfinance_lake_index_constituents_pit"
    finally:
        client.close()


def test_fo_ban_short_selling_docs_and_universe_helpers(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    client = _make_stub_lake(
        tmp_path,
        monkeypatch,
        {
            "universe/security_master_unified.parquet": pd.DataFrame(
                [
                    {
                        "symbol": "TCS",
                        "aliases_json": '["TCS"]',
                        "bse_code": "532540",
                        "isin": "INE467B01029",
                        "company_name": "Tata Consultancy Services",
                        "primary_exchange": "NSE",
                    }
                ]
            ),
            "derivatives/fo_ban_list.parquet": pd.DataFrame([{"Date": "2025-05-02", "Symbol": "RBLBANK"}]),
            "deals/short_selling.parquet": pd.DataFrame(
                [
                    {"Date": "2025-05-02", "Symbol": "TCS", "Quantity": 1000},
                    {"Date": "2025-05-02", "Symbol": "INFY", "Quantity": 2000},
                ]
            ),
            "documents/annual_reports.parquet": pd.DataFrame(
                [
                    {"Symbol": "TCS", "ScripCode": "532540", "Year": 2025, "Url": "https://example.com/tcs25.pdf"},
                    {"Symbol": "INFY", "ScripCode": "500209", "Year": 2025, "Url": "https://example.com/infy25.pdf"},
                ]
            ),
            "documents/concalls_and_filings.parquet": pd.DataFrame(
                [
                    {"ScripCode": "532540", "CompanyName": "Tata Consultancy Services", "Title": "Q4 FY25 Transcript"},
                    {"ScripCode": "500209", "CompanyName": "Infosys", "Title": "Q4 FY25 Transcript"},
                ]
            ),
            "universe/nse_etf_master.parquet": pd.DataFrame([{"Symbol": "NIFTYBEES"}]),
            "universe/nse_market_universe.parquet": pd.DataFrame([{"Symbol": "TCS", "High52W": 4500.0}]),
            "universe/nse_sme_master.parquet": pd.DataFrame([{"Symbol": "SMECO"}]),
            "universe/nse_delisted_master.parquet": pd.DataFrame([{"Symbol": "OLDCO"}]),
        },
    )
    try:
        assert list(client.fo_ban_list()["Symbol"]) == ["RBLBANK"]
        assert len(client.short_selling()) == 2
        assert list(client.short_selling("TCS")["Quantity"]) == [1000]
        assert list(client.annual_reports("TCS")["Url"]) == ["https://example.com/tcs25.pdf"]
        assert list(client.concalls("TCS")["Title"]) == ["Q4 FY25 Transcript"]
        assert len(client.concalls()) == 2
        assert list(client.etfs()["Symbol"]) == ["NIFTYBEES"]
        assert list(client.market_universe()["Symbol"]) == ["TCS"]
        assert list(client.sme_stocks()["Symbol"]) == ["SMECO"]
        assert list(client.delisted_stocks()["Symbol"]) == ["OLDCO"]
    finally:
        client.close()
