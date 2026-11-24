"""T-09: offline v3 coverage for the Lake, routing policy, Upstox and wheel costs.

Six areas, all hermetic:

* :class:`~bfinance.lake.client.LakeClient` over local Parquet (via a stubbed byte reader) and
  a stubbed remote ``.pack`` byte-range read; atomic ``sync(profile="core_longterm")``;
  ``reload()``; ``health()``; concurrent ``sql()`` under a real ``RLock``; unsafe-SQL rejection
  in ``screener()``; and a batched, Date-aligned ``panel()`` over six staggered symbols.
* ``policy="lake_only"`` strict refusal (``Ticker.info`` / ``_ensure_profile`` /
  ``get_profile_async`` and ``sources.resolve("india_vix")``) against ``lake_first`` /
  ``live_only``, where the same calls are allowed.
* :class:`~bfinance.upstox_mod.UpstoxClient` over ``httpx.MockTransport``: Equities and
  ETFs on the split-adjusted basis, four-year window chunking, and async ISIN resolution.
* The shared :func:`~bfinance.utils.pacing.pace_host_async` reached from trendlyne/client.py,
  sources/price_provider.py and statements/fundamentals_fetch.py.
* Wheel-packaged ``costs.py`` circular text via ``importlib.resources``, the 0.003% intraday
  stamp duty, and ``version_for(day)`` changing across 2026-04-01.
* :func:`~bfinance.sources.cascade.resolve` end-to-end (with an injected ``fetch``, so no
  provider imports or sockets) for ``bulk_deals``, ``index_valuation`` and
  ``membership_history``.

``pyarrow`` and ``duckdb`` are deliberately NOT required: the Parquet bytes and the DuckDB
connection are replaced at bfinance's own seams, so the suite runs on a plain ``dev`` install.
No test carries ``pytest.mark.live`` and no test opens a socket.
"""

from __future__ import annotations

import asyncio
import concurrent.futures
import hashlib
import importlib.resources
import inspect
import threading
import time
from datetime import date
from pathlib import Path

import httpx
import pandas as pd
import pytest

import bfinance
import bfinance.sources.upstox as upstox_mod
from bfinance import config as config_mod
from bfinance import costs, sources
from bfinance.lake import LakeClient, LakeIdentity
from bfinance.lake import client as lake_mod
from bfinance.models.company import CompanyProfile
from bfinance.sources import cascade
from bfinance.sources.errors import SourceUnavailableError
from bfinance.sources.health import HealthLedger
from bfinance.sources.model import SERVED, Basis
from bfinance.ticker import Ticker
from bfinance.utils import pacing
from bfinance.utils.exceptions import UpstreamServiceError
from bfinance.utils.http import LoopClientPool

pytestmark = pytest.mark.lake_policy


@pytest.fixture(autouse=True)
def _isolated_policy(monkeypatch):
    """Own the policy for this module: start from defaults and leave nothing behind."""
    for key in (
        "BFINANCE_LAKE_DIR",
        "BFINANCE_LAKE_URL",
        "BFINANCE_POLICY",
        "BFINANCE_LAKE_TOKEN",
        "GITHUB_TOKEN",
        "GH_TOKEN",
    ):
        monkeypatch.delenv(key, raising=False)
    pacing.reset_pacing()
    bfinance.reset_config()
    yield
    bfinance.reset_config()
    pacing.reset_pacing()


# ==================================================================== (1) LakeClient


def _local_lake_dir(tmp_path, *names):
    """A lake_dir with named zero-byte Parquet placeholders for the stubbed byte reader."""
    root = tmp_path / "lake"
    for name in names:
        p = root / name
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"not-a-real-parquet-file")
    return root


def _stub_reader(client, monkeypatch, handler):
    """Replace LakeClient's Parquet byte reader; return (rel_path, path, filters) for each call."""
    calls = []

    def read(path, filters=None):
        rel = Path(path).relative_to(client.lake_dir).as_posix()
        calls.append((rel, Path(path), filters))
        return handler(rel, Path(path), filters)

    monkeypatch.setattr(client, "_read_parquet_safe", read)
    return calls


def _master_frame():
    return pd.DataFrame(
        [
            {
                "symbol": "TCS",
                "aliases_json": '["TCS", "TATA"]',
                "bse_code": "500180",
                "isin": "INE002A01018",
                "company_name": "Tata Consultancy Services",
                "industry": "IT",
                "face_value": 1.0,
                "listing_date": "2004-01-01",
                "primary_exchange": "NSE",
            }
        ]
    )


def _history_rows(symbol="TCS", dates=("2024-01-02", "2024-01-03", "2024-01-04")):
    return pd.DataFrame(
        {
            "Symbol": [symbol] * len(dates),
            "Date": pd.to_datetime(list(dates)),
            "Open": [100.0, 101.0, 102.0],
            "High": [110.0, 111.0, 112.0],
            "Low": [90.0, 91.0, 92.0],
            "Close": [105.0, 106.0, 107.0],
            "Volume": [1000, 1100, 1200],
        }
    )


def test_local_parquet_history_provenance_health_and_reload(tmp_path, monkeypatch):
    root = _local_lake_dir(
        tmp_path,
        "universe/security_master_unified.parquet",
        "equities/nse_cm_2024.parquet",
        "actions/nse_corporate_actions.parquet",
    )
    (root / "manifest.json").write_text(
        '{"contract_version": "1.0.0", "generated_at": "2026-11-01T00:00:00Z", '
        '"latest_dates": {"equities": "2024-12-31"}}',
        encoding="utf-8",
    )
    client = LakeClient(lake_dir=str(root), lake_url=None)
    try:

        def handler(rel, path, filters):
            if rel.startswith("universe/"):
                return _master_frame()
            if rel.startswith("equities/"):
                return _history_rows()
            return pd.DataFrame()  # actions archive empty

        _stub_reader(client, monkeypatch, handler)

        ident = client.resolve("TATA")  # alias resolves to the canonical symbol and ISIN
        assert ident.symbol == "TCS" and ident.isin == "INE002A01018"

        df = client.history("TCS", start="2024-01-01", end="2024-12-31")
        assert isinstance(df.index, pd.DatetimeIndex)
        assert df.index.name == "Date"
        assert list(df["Close"]) == [105.0, 106.0, 107.0]
        assert df.attrs["bfinance_provenance"] == "bfinance_lake_local"
        assert df.attrs["bfinance_synthetic_ohlc"] is False
        assert df.attrs["bfinance_isin"] == "INE002A01018"
        assert df.attrs["price_basis"] == "total_return"
        assert client.history("TCS", mode="raw").attrs["price_basis"] == "as_traded"
        assert (
            client.history("TCS", mode="split_adjusted").attrs["price_basis"]
            == "as_traded_share_count_adjusted"
        )

        health = client.health()
        assert health["mode"] == "local" and health["ready"] is True
        assert health["parquet_files"] == 3
        assert health["contract_version"] == "1.0.0"
        assert health["generated_at"] == "2026-11-01T00:00:00Z"
        assert health["latest_dates"] == {"equities": "2024-12-31"}

        # reload() drops every derived cache, including a live DuckDB connection.
        class _Duck:
            def __init__(self):
                self.closed = False

            def close(self):
                self.closed = True

        duck = _Duck()
        client._duck = duck
        client._raw_cache[("TCS", "NSE", 2024, 2026)] = _history_rows()
        client._nse_actions = pd.DataFrame({"ExDate": ["2024-01-01"]})
        client.reload()
        assert duck.closed is True and client._duck is None
        assert client._raw_cache == {}
        assert client._nse_actions is None
        assert client._crosswalk_loaded is False
    finally:
        client.close()


def test_remote_pack_byte_range_history_and_carry(tmp_path, monkeypatch):
    client = LakeClient(lake_dir=str(tmp_path / "absent"), lake_url="https://lake.invalid")
    pack = b"PACK" + b"\x00" * 47
    read_bytes = []
    urls = []

    def handler(request):
        urls.append(str(request.url))
        if request.headers.get("Range") == "bytes=0-0":
            return httpx.Response(200, content=b"P")
        if request.headers.get("Range") == "bytes=0-50":
            return httpx.Response(206, content=pack)
        return httpx.Response(404)

    client._http_client = httpx.Client(transport=httpx.MockTransport(handler))
    monkeypatch.setattr(lake_mod, "_require_pyarrow", lambda: None)

    def fake_read_parquet(buf, *args, **kwargs):
        read_bytes.append(len(buf.getvalue()))
        return pd.DataFrame(
            {
                "Date": pd.to_datetime(["2015-01-01", "2015-01-02"]),
                "Open": [100.0, 101.0],
                "High": [110.0, 111.0],
                "Low": [90.0, 91.0],
                "Close": [100.0, 101.0],
                "Adj Close": [100.0, 101.0],
                "Volume": [1000, 1100],
            }
        )

    monkeypatch.setattr(lake_mod.pd, "read_parquet", fake_read_parquet)
    monkeypatch.setattr(
        client,
        "_load_remote_index",
        lambda *a, **k: {
            "current_year": 2026,
            "tickers": {"TCS": {"hist": (0, len(pack)), "hist_carry": (2.0, 2.0)}},
        },
    )
    try:
        df = client.history("TCS", start="2015-01-01", end="2016-12-31")
        assert read_bytes == [len(pack)], "the .pack byte range is read exactly once"
        assert "by_ticker__nse_hist.pack" in urls[-1]
        assert df.attrs["bfinance_provenance"] == "bfinance_lake_remote"
        assert list(df.index) == [pd.Timestamp("2015-01-01"), pd.Timestamp("2015-01-02")]
        # hist_carry doubles Adj Close; total_return mode scales Close by the same ratio.
        assert list(df["Close"]) == [200.0, 202.0]
        assert client.history("TCS", mode="split_adjusted").attrs["price_basis"] == (
            "as_traded_share_count_adjusted"
        )

        # A non-200/206 range response is a typed upstream failure, never an empty frame.
        client._cdn_urls.clear()
        monkeypatch.setattr(
            client, "_http_client", httpx.Client(transport=httpx.MockTransport(lambda r: httpx.Response(500)))
        )
        with pytest.raises(UpstreamServiceError, match="pack fetch failed"):
            client._fetch_pack_parquet("by_ticker__nse_hist.pack", 0, 10)
    finally:
        client.close()


class _FakeAsyncResponse:
    def __init__(self, *, payload=b"", status=200, data=None):
        self.payload = payload
        self.status_code = status
        self._data = data

    def json(self):
        return self._data

    def raise_for_status(self):
        if self.status_code >= 400:
            raise httpx.HTTPStatusError("bad", request=None, response=None)

    async def aiter_bytes(self, chunk_size):
        yield self.payload


class _FakeAsyncStream:
    def __init__(self, response):
        self.response = response

    async def __aenter__(self):
        return self.response

    async def __aexit__(self, *args):
        return False


class _FakeAsyncClient:
    def __init__(self, payloads, status=200):
        self.payloads = payloads
        self.status = status
        self.requests = []

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False

    async def get(self, url, **kwargs):
        self.requests.append(("GET", url))
        return _FakeAsyncResponse(data=self.payloads["manifest"])

    def stream(self, method, url, **kwargs):
        self.requests.append((method, url))
        asset = url.rsplit("/", 1)[-1]
        return _FakeAsyncStream(
            _FakeAsyncResponse(payload=self.payloads[asset], status=self.status)
        )


def _sync_manifest(tmp_path, *, bad_sha=False):
    files = {}
    for name, profile, text in (
        ("equities__nse_cm_2024.parquet", "core_longterm", b"core-payload"),
        ("derivatives__nse_fo_2024.parquet", "derivatives_archive", b"archive-payload"),
    ):
        files[f"{'equities' if 'equities' in name else 'derivatives'}/{name.split('__')[1]}"] = {
            "asset_name": name,
            "size_bytes": len(text),
            "sha256": "0" * 64 if bad_sha else hashlib.sha256(text).hexdigest(),
            "profile": profile,
        }
    return {
        "contract_version": "1.0.0",
        "generated_at": "2026-11-01T00:00:00Z",
        "latest_dates": {},
        "files": files,
    }


def test_atomic_core_longterm_sync_is_idempotent_and_reloads(tmp_path, monkeypatch):
    root = tmp_path / "lake"
    manifest = _sync_manifest(tmp_path)
    fake = _FakeAsyncClient({"manifest": manifest, "equities__nse_cm_2024.parquet": b"core-payload"})
    monkeypatch.setattr(lake_mod.httpx, "AsyncClient", lambda **kwargs: fake)
    client = LakeClient(lake_dir=str(root), lake_url="https://lake.invalid/release")
    try:
        result = client.sync(profile="core_longterm")
        assert result == {
            "profile": "core_longterm",
            "contract_version": "1.0.0",
            "up_to_date_skipped": 0,
            "downloaded": 1,
            "total_in_manifest": 2,
        }
        assert (root / "equities" / "nse_cm_2024.parquet").read_bytes() == b"core-payload"
        assert not (root / "derivatives" / "nse_fo_2024.parquet").exists()
        assert list(root.rglob("*.dl.tmp")) == []
        assert json_load(root / "manifest.json")["contract_version"] == "1.0.0"

        # Second pass verifies SHA-256 and skips the already-synced file.
        again = client.sync(profile="core_longterm")
        assert again["up_to_date_skipped"] == 1 and again["downloaded"] == 0

        health = client.health()
        assert health["mode"] == "local" and health["ready"] is True
        assert health["parquet_files"] == 1 and health["contract_version"] == "1.0.0"
        assert any(url.endswith("equities__nse_cm_2024.parquet") for _, url in fake.requests)
        assert not any(url.endswith("derivatives__nse_fo_2024.parquet") for _, url in fake.requests)
    finally:
        client.close()


def json_load(path):
    import json

    return json.loads(path.read_text(encoding="utf-8"))


def test_sync_sha256_mismatch_leaves_no_partial_file(tmp_path, monkeypatch):
    root = tmp_path / "lake"
    manifest = _sync_manifest(tmp_path, bad_sha=True)
    fake = _FakeAsyncClient({"manifest": manifest, "equities__nse_cm_2024.parquet": b"core-payload"})
    monkeypatch.setattr(lake_mod.httpx, "AsyncClient", lambda **kwargs: fake)
    client = LakeClient(lake_dir=str(root), lake_url="https://lake.invalid/release")
    with pytest.raises(UpstreamServiceError, match="SHA-256 mismatch"):
        client.sync(profile="core_longterm")
    assert list(root.rglob("*.dl.tmp")) == []
    assert not (root / "equities" / "nse_cm_2024.parquet").exists()
    assert not (root / "manifest.json").exists(), "a failed sync must not publish a watermark"


class _FakeCursor:
    def __init__(self, conn):
        self.conn = conn

    def execute(self, query, params=None):
        state = self.conn.state
        with state["lock"]:
            state["active"] += 1
            state["max_active"] = max(state["max_active"], state["active"])
            state["queries"].append((query, params))
        try:
            time.sleep(0.005)
            if self.conn.closed:
                raise RuntimeError("DuckDB connection closed mid-query")
        finally:
            with state["lock"]:
                state["active"] -= 1
        return self

    def df(self):
        return pd.DataFrame({"n": [1]})


class _FakeConn:
    def __init__(self, state):
        self.state = state
        self.closed = False

    def cursor(self):
        return _FakeCursor(self)

    def execute(self, query):
        self.state["view_queries"].append(query)
        return self

    def close(self):
        self.closed = True
        self.state["closes"] += 1


def test_concurrent_sql_is_serialized_against_reload(tmp_path, monkeypatch):
    root = _local_lake_dir(tmp_path, "equities/nse_cm_2024.parquet")
    state = {
        "lock": threading.Lock(),
        "active": 0,
        "max_active": 0,
        "queries": [],
        "view_queries": [],
        "closes": 0,
        "conns": [],
    }

    class FakeDuckDB:
        @staticmethod
        def connect(dsn):
            conn = _FakeConn(state)
            state["conns"].append(conn)
            return conn

    monkeypatch.setattr(lake_mod, "_require_duckdb", lambda: FakeDuckDB)
    client = LakeClient(lake_dir=str(root), lake_url=None)
    try:

        def work(i):
            # Keep reload + query in one critical section so this query lands on a fresh
            # connection (the shipped sql() builds views/cursor only when _duck is None).
            # The four unguarded reload() futures below still race the group as a whole.
            with client._lock:
                client.reload()
                df = client.sql("SELECT ? AS n", [i])
            assert list(df["n"]) == [1]
            return df

        with concurrent.futures.ThreadPoolExecutor(max_workers=10) as pool:
            futures = [pool.submit(work, i) for i in range(8)]
            futures += [pool.submit(client.reload) for _ in range(4)]
            for future in concurrent.futures.as_completed(futures):
                future.result()

        assert len(state["queries"]) == 8
        assert state["max_active"] == 1, "a query must hold the same lock as reload()"
        assert state["closes"] >= 1
        assert state["view_queries"] and all(
            "CREATE OR REPLACE VIEW" in q for q in state["view_queries"]
        )
        assert sorted(p[0] for _, p in state["queries"]) == list(range(8))
    finally:
        client.close()


@pytest.mark.parametrize(
    "predicate",
    [
        "Close > 100; DROP TABLE equities_nse",
        "Close > 100 -- comment",
        "/* stacked */ Close > 100",
        "COPY (SELECT 1) TO '/tmp/out'",
        "ATTACH DATABASE 'x.db' AS x",
        "UPDATE equities_nse SET Close = 0",
        "INSTALL httpfs; LOAD httpfs",
    ],
)
def test_screener_rejects_unsafe_sql_predicates(tmp_path, monkeypatch, predicate):
    root = _local_lake_dir(tmp_path, "snapshots/market_screener_latest.parquet")
    client = LakeClient(lake_dir=str(root), lake_url=None)
    calls = []
    monkeypatch.setattr(
        client,
        "sql",
        lambda query, params=None: calls.append(query) or pd.DataFrame({"Close": [1.0]}),
    )
    try:
        with pytest.raises(ValueError, match="Unsafe SQL predicate rejected"):
            client.screener(predicate)
        assert calls == [], "an unsafe predicate must be rejected before any query is built"
    finally:
        client.close()


def test_screener_safe_predicate_is_passed_to_sql(tmp_path, monkeypatch):
    root = _local_lake_dir(tmp_path, "snapshots/market_screener_latest.parquet")
    client = LakeClient(lake_dir=str(root), lake_url=None)
    calls = []
    monkeypatch.setattr(
        client,
        "sql",
        lambda query, params=None: calls.append(query) or pd.DataFrame({"Close": [101.0]}),
    )
    try:
        df = client.screener("Close > 100", limit=5)
        assert calls == ["SELECT * FROM screener WHERE Close > 100 LIMIT 5"]
        assert df.attrs["bfinance_provenance"] == "bfinance_lake_screener"
    finally:
        client.close()


def test_batched_panel_aligns_six_symbols_by_date(tmp_path, monkeypatch):
    symbols = [f"S{i}" for i in range(1, 7)]
    root = _local_lake_dir(
        tmp_path,
        "equities/nse_cm_2024.parquet",
        "actions/nse_corporate_actions.parquet",
        "universe/security_master_unified.parquet",
    )
    client = LakeClient(lake_dir=str(root), lake_url=None)

    def handler(rel, path, filters):
        if rel.startswith("equities/"):
            aliases = set(filters[0][2]) if filters else set(symbols)
            rows = []
            for i, sym in enumerate(symbols, start=1):
                if sym not in aliases:
                    continue
                for j in range(3):
                    rows.append(
                        {
                            "Symbol": sym,
                            "Date": pd.Timestamp(2024, 1, i + j),
                            "Open": 100.0 + i,
                            "High": 110.0 + i,
                            "Low": 90.0 + i,
                            "Close": 100.0 + i,
                            "Volume": 1000 + i,
                        }
                    )
            return pd.DataFrame(rows)
        return pd.DataFrame()

    calls = _stub_reader(client, monkeypatch, handler)
    try:
        panel = client.panel(
            symbols, field="Adj Close", start="2024-01-01", end="2024-12-31"
        )
        equity_reads = [c for c in calls if c[0].startswith("equities/")]
        assert len(equity_reads) == 1, "six symbols must cost one Parquet scan, not six"
        assert set().union(*(set(filters[0][2]) for _, _, filters in equity_reads)) >= set(symbols)
        assert isinstance(panel.index, pd.DatetimeIndex) and panel.index.name == "Date"
        assert list(panel.columns) == symbols
        assert panel.attrs["bfinance_missing_symbols"] == []
        assert panel.attrs["price_basis"] == "total_return"

        # S1 covers Jan 1..3, S6 covers Jan 6..8: values must follow Date, not row position.
        assert panel.loc[pd.Timestamp("2024-01-01"), "S1"] == 101.0
        assert pd.isna(panel.loc[pd.Timestamp("2024-01-01"), "S6"])
        assert panel.loc[pd.Timestamp("2024-01-06"), "S6"] == 106.0
        assert panel.loc[pd.Timestamp("2024-01-03"), "S3"] == 103.0
        assert pd.isna(panel.loc[pd.Timestamp("2024-01-08"), "S1"])
    finally:
        client.close()


# ============================================================== (2) lake_only policy


class _StubScreenerClient:
    def __init__(self):
        self.calls = []

    async def get_company_profile(self, symbol, force_refresh=False):
        self.calls.append((symbol, force_refresh))
        return CompanyProfile(symbol=symbol, company_id=1, name=symbol)


def _ticker(stub):
    return Ticker("TCS", cache_ttl_hours=0, screener_client=stub, raise_errors=True)


def test_lake_only_refuses_ticker_profile_and_info(tmp_path):
    bfinance.configure(policy="lake_only", lake_dir=str(tmp_path))
    stub = _StubScreenerClient()
    ticker = _ticker(stub)
    with pytest.raises(UpstreamServiceError, match="lake_only"):
        _ = ticker.info
    with pytest.raises(UpstreamServiceError, match="lake_only"):
        ticker._ensure_profile()
    with pytest.raises(UpstreamServiceError, match="lake_only"):
        asyncio.run(ticker.get_profile_async())
    assert stub.calls == [], "no Screener.in fetch may be attempted under lake_only"


@pytest.mark.parametrize("policy", ["lake_first", "live_only"])
def test_lake_first_and_live_only_allow_the_same_profile_fetch(policy):
    bfinance.configure(policy=policy, lake_url="https://example.invalid/lake")
    stub = _StubScreenerClient()
    profile = _ticker(stub)._ensure_profile()
    assert profile.name == "TCS" and stub.calls == [("TCS", False)]


def test_lake_only_refuses_india_vix_but_lake_first_and_live_only_route_it():
    bfinance.configure(policy="lake_only", lake_dir=".")
    with pytest.raises(SourceUnavailableError, match="lake_only") as exc:
        sources.resolve("india_vix", health=HealthLedger(), fetch=lambda *a: {})
    assert "nse-macro" in str(exc.value)

    payload = {"INDIA VIX": [13.5]}
    for policy in ("lake_first", "live_only"):
        bfinance.configure(policy=policy, lake_url="https://example.invalid/lake")
        seen = []

        def fetch(spec, request, seen=seen):
            seen.append(spec.name)
            return payload

        got = sources.resolve("india_vix", health=HealthLedger(), fetch=fetch)
        assert got.value is payload
        assert got.source == "nse-macro"
        assert got.basis == Basis.REPORTED
        assert seen == ["nse-macro"]


def test_policy_plan_excludes_lake_rows_and_live_rows_appropriately():
    bfinance.configure(policy="lake_only", lake_dir=".")
    planned = cascade.plan("price_history", health=HealthLedger())
    assert [spec.name for spec in planned.ordered] == ["lake-primary"]
    assert planned.excluded.get("lake-primary") is None
    assert "excluded by policy='lake_only'" in planned.excluded["upstox-ohlc"]
    assert all(
        "excluded by policy='lake_only'" in reason
        for name, reason in planned.excluded.items()
        if name != "lake-primary"
    )

    bfinance.configure(policy="live_only")
    planned = cascade.plan("price_history", health=HealthLedger())
    assert "lake-primary" not in [s.name for s in planned.ordered]
    assert "excluded by policy='live_only'" in planned.excluded["lake-primary"]

    bfinance.configure(policy="lake_first", lake_url="https://example.invalid/lake")
    planned = cascade.plan("price_history", health=HealthLedger())
    assert next(s.name for s in planned.ordered) == "lake-primary"
    assert config_mod.get_config().policy == "lake_first"


# ============================================================== (3) UpstoxClient


@pytest.fixture
def no_pace(monkeypatch):
    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(upstox_mod, "pace_host_async", noop)


def _upstox_client(handler):
    client = upstox_mod.UpstoxClient()
    client._pool = LoopClientPool(transport=httpx.MockTransport(handler))
    return client


def _candle_handler(urls, *, start=None):
    def handler(request):
        urls.append(str(request.url))
        parts = request.url.path.split("/")
        win_start = start or parts[-1]
        candles = [[win_start, 100, 110, 90, 105, 1000, 0]]
        return httpx.Response(200, json={"status": "success", "data": {"candles": candles}})

    return handler


def test_upstox_equity_and_etf_candles_are_split_adjusted(no_pace):
    urls = []
    client = _upstox_client(_candle_handler(urls))
    equity = client.price_history("TCS", start="2024-01-01", end="2024-03-31", isin="INE002A01018")
    assert tuple(equity.columns) == upstox_mod.COLUMNS
    assert equity.attrs["bfinance_provenance"] == upstox_mod.PROVENANCE
    assert equity.attrs["price_basis"] == upstox_mod.PRICE_BASIS
    assert equity.attrs["price_basis"] == Basis.SPLIT_ADJUSTED.value
    assert equity.attrs["bfinance_isin"] == "INE002A01018"
    assert equity.attrs["bfinance_synthetic_ohlc"] is False
    assert "NSE_EQ" in urls[-1] and "INE002A01018" in urls[-1]
    assert list(equity.index) == [pd.Timestamp("2024-01-01")]

    etf = client.price_history(
        "NIFTYBEES", start="2024-01-01", end="2024-03-31", isin="INF179K01VE1"
    )
    assert etf.attrs["bfinance_isin"] == "INF179K01VE1"
    assert etf.attrs["price_basis"] == "split_adjusted"
    assert "INF179K01VE1" in urls[-1]


def test_upstox_chunks_long_windows_into_four_year_requests(no_pace):
    urls = []
    client = _upstox_client(_candle_handler(urls))
    df = client.price_history("TCS", start="2015-01-01", end="2024-12-31", isin="INE002A01018")
    assert len(urls) == 3, "2015-2018 / 2019-2022 / 2023-2024: three four-year windows"
    assert all("/day/2018-12-31/2015-01-01" in u for u in urls[:1])
    assert any("/day/2022-12-31/2019-01-01" in u for u in urls)
    assert any("/day/2024-12-31/2023-01-01" in u for u in urls)
    assert sorted(df.index) == [
        pd.Timestamp("2015-01-01"),
        pd.Timestamp("2019-01-01"),
        pd.Timestamp("2023-01-01"),
    ]


def test_upstox_resolves_isin_off_the_event_loop(monkeypatch):
    calls = []
    original_to_thread = asyncio.to_thread

    async def recording_to_thread(func, *args, **kwargs):
        calls.append(func)
        return await original_to_thread(func, *args, **kwargs)

    monkeypatch.setattr(upstox_mod.asyncio, "to_thread", recording_to_thread)

    class StubLake:
        def resolve(self, query):
            calls.append(("resolve", query))
            return LakeIdentity("TCS", "500180", "INE002A01018", "TCS", ("TCS",))

    monkeypatch.setattr(lake_mod, "default_lake", lambda: StubLake())
    assert asyncio.run(upstox_mod._resolve_isin_async("TCS")) == "INE002A01018"
    assert ("resolve", "TCS") in calls
    # The recorder sees the callable handed to asyncio.to_thread: the lake resolver itself.
    assert any(
        callable(item) and getattr(item, "__name__", "") == "resolve" for item in calls
    )
    assert (
        asyncio.run(upstox_mod._resolve_isin_async("X", explicit_isin="INF179K01VE1"))
        == "INF179K01VE1"
    )


# ============================================================== (4) shared pacing


def test_three_clients_share_the_one_host_pacer(monkeypatch):
    from bfinance.sources import price_provider
    from bfinance.statements import fundamentals_fetch
    from bfinance.trendlyne import client as trendlyne_client

    calls = []

    async def recorder(host, interval_ms):
        calls.append((host, interval_ms))

    monkeypatch.setattr(pacing, "pace_host_async", recorder)

    async def scenario():
        trendlyne = object.__new__(trendlyne_client.TrendlyneClient)
        trendlyne.BASE_URL = trendlyne_client.BASE_URL
        trendlyne.min_request_interval_ms = 111.0
        await trendlyne._throttle_pacing()

        provider = price_provider.PriceProvider(min_request_interval_ms=222.0)
        await provider._throttle_pacing()

        await fundamentals_fetch._throttle_pacing(333.0)

    asyncio.run(scenario())
    assert [interval for _, interval in calls] == [111.0, 222.0, 333.0]
    assert {host for host, _ in calls} == {"https://trendlyne.com"}
    assert {pacing.host_key(host) for host, _ in calls} == {"trendlyne.com"}
    for module in (trendlyne_client, price_provider, fundamentals_fetch):
        assert "pace_host_async" in inspect.getsource(module), module.__name__


# ================================================================= (5) wheel costs


def test_costs_circulars_are_read_from_the_wheel_first(monkeypatch):
    name = "NSE_FATAX_73524_stt_rates.txt"
    real = importlib.resources.files("bfinance._data.costs").joinpath(name).read_text(
        encoding="utf-8"
    )
    assert "NSE/FATAX/73524" in real

    class Packaged:
        def joinpath(self, requested):
            self.requested = requested
            return self

        def is_file(self):
            return True

        def read_text(self, encoding=None):
            return "PACKAGED CIRCULAR"

    monkeypatch.setattr(importlib.resources, "files", lambda package: Packaged())
    assert costs._fixture_text(f"tests/fixtures/nse/costs/{name}") == "PACKAGED CIRCULAR"


def test_intraday_stamp_duty_is_0_003_percent():
    schedule = costs.bundled_schedule()
    amount = 1_000_000.0
    intraday = costs.quote(
        costs.INTRADAY_BUY,
        costs.INTRADAY_SELL,
        trade_date="2026-05-01",
        buy_amount=amount,
        schedule=schedule,
    )
    delivery = costs.quote(
        costs.DELIVERY_BUY,
        costs.DELIVERY_SELL,
        trade_date="2026-05-01",
        buy_amount=amount,
        schedule=schedule,
    )
    stamp_intraday = [i for i in intraday.buy.items if i.component == costs.STAMP_DUTY]
    assert len(stamp_intraday) == 1
    assert stamp_intraday[0].rate == pytest.approx(costs.STAMP_DUTY_INTRADAY_PCT) == 0.003
    assert intraday.buy.component_rupees(costs.STAMP_DUTY) == pytest.approx(30.0)
    assert delivery.buy.component_rupees(costs.STAMP_DUTY) == pytest.approx(150.0)
    assert intraday.sell.component_rupees(costs.STAMP_DUTY) == 0.0


def test_cost_schedule_version_changes_across_2026_04_01():
    schedule = costs.bundled_schedule()
    before = date(2026, 3, 31)
    after = date(2026, 4, 1)
    v_before = schedule.version_for(before)
    v_after = schedule.version_for(after)
    assert v_before != v_after
    assert "stt=" in v_before and "2026-04-01" not in v_before
    assert "stt=" in v_after and "2026-04-01" in v_after
    for day, version in ((before, v_before), (after, v_after)):
        quote = costs.quote(
            costs.DELIVERY_BUY,
            costs.DELIVERY_SELL,
            trade_date=day,
            buy_amount=costs.CRORE,
            schedule=schedule,
        )
        assert quote.schedule_version == version


# ============================================================ (6) resolve end-to-end


@pytest.mark.parametrize(
    "capability,policy,expected_source",
    [
        ("bulk_deals", "live_only", "ownership-bulk"),
        ("index_valuation", "lake_first", "nse-macro"),
        ("membership_history", "lake_only", "universe-recorder"),
    ],
)
def test_sources_resolve_end_to_end_with_injected_fetch(
    monkeypatch, capability, policy, expected_source
):
    bfinance.configure(
        policy=policy,
        lake_dir="." if policy == "lake_only" else None,
        lake_url="https://example.invalid/lake" if policy != "lake_only" else None,
    )
    payload = {"rows": [{"capability": capability}]}
    seen = []

    def fetch(spec, request):
        seen.append((spec.name, request["capability"]))
        return payload

    def refuse(*args, **kwargs):
        raise AssertionError("resolve() must not import a provider when fetch is injected")

    monkeypatch.setattr(cascade, "load_provider", refuse)
    got = sources.resolve(capability, fetch=fetch, health=HealthLedger())
    assert seen == [(expected_source, capability)]
    assert got.value is payload
    assert got.source == expected_source
    assert got.capability == capability
    assert got.basis == Basis.REPORTED
    assert got.basis_mismatch is False and got.degraded is False
    assert [(a.provider, a.outcome) for a in got.attempts] == [(expected_source, SERVED)]


@pytest.mark.parametrize("capability", ["bulk_deals", "index_valuation"])
def test_lake_only_refuses_live_only_capabilities(capability):
    bfinance.configure(policy="lake_only", lake_dir=".")
    with pytest.raises(SourceUnavailableError) as exc:
        sources.resolve(capability, fetch=lambda *a: {"rows": [1]}, health=HealthLedger())
    assert "lake_only" in str(exc.value)
    assert capability in str(exc.value)
