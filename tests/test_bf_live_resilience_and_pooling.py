"""Regression tests for BF-LIVE-OPT: NSE holiday HTML-200 resilience, SQLiteCache pooling,
and LoopClientPool / TrendlyneClient / Macro HttpSource keep-alive reuse.
"""

from __future__ import annotations

import asyncio
import io
import sqlite3
import zipfile
from pathlib import Path

import httpx
import pytest

from bfinance.cache import sqlite_cache as cache_mod
from bfinance.cache.sqlite_cache import SQLiteCache
from bfinance.nse import bhavcopy as bc
from bfinance.nse import macro
from bfinance.trendlyne.client import TrendlyneClient
from bfinance.utils.exceptions import ParsingError, TickerNotFoundError
from bfinance.utils.http import (
    CircuitBreakerOpenError,
    HostCircuitBreaker,
    LoopClientPool,
    is_html_holiday_payload,
    is_html_payload,
)

BHAVCOPY_FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "bhavcopy"
MACRO_FIXTURES = Path(__file__).resolve().parents[1] / "tests" / "fixtures" / "nse" / "macro"

HOLIDAY_HTML_NSE = (
    "<!DOCTYPE html>\n"
    "<html lang=\"en\">\n"
    "<head><title>Resource not found - NSE India</title></head>\n"
    "<body><h1>404 - File or directory not found.</h1>"
    "<p>The resource you are looking for might have been removed, had its name changed, "
    "or is temporarily unavailable, please retry later, a, b, c, d.</p></body>\n"
    "</html>\n"
)


def _sample_bhavcopy_zip(date_str: str = "2025-12-24") -> bytes:
    raw_zip = (BHAVCOPY_FIXTURES / "udiff_cm_20260925_full.csv.zip").read_bytes()
    with zipfile.ZipFile(io.BytesIO(raw_zip)) as zf:
        csv_name = zf.namelist()[0]
        csv_text = zf.read(csv_name).decode("utf-8-sig")
    csv_text = csv_text.replace("2026-09-25", date_str)
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zf:
        zf.writestr(csv_name, csv_text.encode("utf-8"))
    return buf.getvalue()


def _sample_macro_csv(date_dd_mm_yyyy: str = "24-12-2025") -> bytes:
    csv_text = (MACRO_FIXTURES / "ind_close_all_25092026.csv").read_text(encoding="utf-8")
    csv_text = csv_text.replace("25-09-2026", date_dd_mm_yyyy)
    return csv_text.encode("utf-8")


# ---------------------------------------------------------------- HTML holiday helper


def test_html_holiday_payload_detection():
    assert is_html_payload(HOLIDAY_HTML_NSE.encode("utf-8")) is True
    assert is_html_holiday_payload(HOLIDAY_HTML_NSE.encode("utf-8"), "text/html; charset=utf-8") is True
    assert is_html_holiday_payload(HOLIDAY_HTML_NSE.encode("utf-8"), "text/plain") is True
    # Explicit gateway timeout stays False so single-day calls still raise ParsingError.
    assert is_html_holiday_payload(b"<html>gateway timeout</html>", "text/plain") is False
    # Valid ZIP magic is never HTML.
    assert is_html_payload(b"PK\x03\x04dummy", "text/html") is False
    assert is_html_holiday_payload(b"PK\x03\x04dummy", "text/html") is False


# ---------------------------------------------------------------- Bhavcopy holiday HTML-200


@pytest.mark.asyncio
async def test_bhavcopy_range_treats_holiday_html_200_as_missing_day(monkeypatch):
    valid_zip = _sample_bhavcopy_zip("2025-12-24")

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "20251224" in url:
            return httpx.Response(200, content=valid_zip, headers={"content-type": "application/zip"})
        if "20251225" in url:
            return httpx.Response(
                200,
                content=HOLIDAY_HTML_NSE.encode("utf-8"),
                headers={"content-type": "text/html; charset=utf-8"},
            )
        return httpx.Response(404, text="not found")

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real_async_client(transport=httpx.MockTransport(handler), timeout=5.0),
    )

    client = bc.BhavcopyClient(min_request_interval_ms=0.0)
    frame = await client.bhavcopy_range_async("2025-12-24", "2025-12-25")

    assert not frame.empty
    assert "2025-12-25" in frame.attrs[bc.MISSING_DATES_ATTR]
    assert "2025-12-24" not in frame.attrs[bc.MISSING_DATES_ATTR]


@pytest.mark.asyncio
async def test_bhavcopy_single_day_holiday_html_200_respects_raise_errors(monkeypatch):
    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            content=HOLIDAY_HTML_NSE.encode("utf-8"),
            headers={"content-type": "text/html"},
        )

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real_async_client(transport=httpx.MockTransport(handler), timeout=5.0),
    )

    client = bc.BhavcopyClient(min_request_interval_ms=0.0)
    empty = await client.bhavcopy_async("2025-12-25")
    assert empty.empty
    assert empty.attrs[bc.MISSING_DATES_ATTR] == ["2025-12-25"]

    with pytest.raises(TickerNotFoundError):
        await client.bhavcopy_async("2025-12-25", raise_errors=True)


# ---------------------------------------------------------------- Macro holiday HTML-200 + pooling


def test_parse_index_close_csv_converts_pandas_parser_error_to_parsing_error():
    malformed_html = "<html>\n<head><title>a,b</title></head>\n<body>1,2,3,4,5,6,7</body>\n</html>"
    with pytest.raises(ParsingError):
        macro.parse_index_close_csv(malformed_html, url="https://example.com/ind.csv")


@pytest.mark.asyncio
async def test_macro_index_range_treats_holiday_html_200_as_missing_and_reuses_client(monkeypatch):
    valid_csv = _sample_macro_csv("24-12-2025")
    built_clients: list[httpx.AsyncClient] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if "24122025" in url:
            return httpx.Response(200, content=valid_csv, headers={"content-type": "text/csv"})
        if "25122025" in url:
            return httpx.Response(
                200,
                content=HOLIDAY_HTML_NSE.encode("utf-8"),
                headers={"content-type": "text/html; charset=utf-8"},
            )
        return httpx.Response(404, text="not found")

    real_async_client = httpx.AsyncClient

    class _FakeHttpx:
        Response = httpx.Response
        TimeoutException = httpx.TimeoutException
        TransportError = httpx.TransportError

        @staticmethod
        def AsyncClient(**kw):
            c = real_async_client(transport=httpx.MockTransport(handler), timeout=5.0)
            built_clients.append(c)
            return c

    monkeypatch.setattr(macro, "httpx", _FakeHttpx)

    client = macro.MacroClient(min_request_interval_ms=0.0)
    frame = await client.index_range_async("Nifty 50", "2025-12-24", "2025-12-26")

    assert len(frame) == 1
    assert "2025-12-25" in frame.attrs[macro.MISSING_DATES_ATTR]
    assert "2025-12-26" in frame.attrs[macro.MISSING_DATES_ATTR]
    # Keep-alive reuse: 3 weekday requests -> 1 httpx.AsyncClient!
    assert len(built_clients) == 1
    await client.source.aclose()


# ---------------------------------------------------------------- SQLiteCache pooling & :memory:


def test_sqlite_cache_memory_isolation_and_operations():
    with SQLiteCache(":memory:", default_ttl_hours=1.0) as c1, SQLiteCache(":memory:", default_ttl_hours=1.0) as c2:
        c1.set("k", {"v": 1})
        assert c1.get("k") == {"v": 1}
        assert c1.get_result("k").status == "hit"
        assert c2.get("k") is None
        c1.set("expired", "x", ttl_hours=-1.0)
        assert c1.purge_expired() == 1
        c1.clear()
        assert c1.get("k") is None


def test_sqlite_cache_reuses_persistent_connection_and_closes_cleanly(tmp_path, monkeypatch):
    connect_calls = 0
    real_connect = sqlite3.connect

    def counting_connect(path, *args, **kwargs):
        nonlocal connect_calls
        connect_calls += 1
        return real_connect(path, *args, **kwargs)

    monkeypatch.setattr(cache_mod.sqlite3, "connect", counting_connect)

    db_file = str(tmp_path / "reuse.db")
    cache = SQLiteCache(db_file, default_ttl_hours=1.0)
    try:
        for i in range(50):
            cache.set(f"k_{i}", {"i": i})
            assert cache.get(f"k_{i}") == {"i": i}
        assert connect_calls == 1, f"expected 1 persistent connection, opened {connect_calls}"
    finally:
        cache.close()

    # Closing released the connection; a subsequent op re-opens cleanly.
    assert cache.get("k_0") == {"i": 0}
    assert connect_calls == 2
    cache.close()


# ---------------------------------------------------------------- LoopClientPool & TrendlyneClient


def test_loop_client_pool_reuses_across_20_sequential_calls_and_closes_on_teardown():
    seen_clients: list[httpx.AsyncClient] = []

    async def run() -> None:
        pool = LoopClientPool(
            transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok"))
        )
        for _ in range(20):
            async with pool.session() as client:
                seen_clients.append(client)
                resp = await client.get("https://example.com/ping")
                assert resp.status_code == 200

    asyncio.run(run())

    assert len(seen_clients) == 20
    assert len({id(c) for c in seen_clients}) == 1, "all 20 sequential calls must reuse 1 client"
    assert seen_clients[0].is_closed is True, "loop teardown must close the warm client"


@pytest.mark.asyncio
async def test_loop_client_pool_explicit_aclose():
    pool = LoopClientPool(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok"))
    )
    async with pool.session() as c1:
        await c1.get("https://example.com/1")
    assert not c1.is_closed
    await pool.aclose()
    assert c1.is_closed
    async with pool.session() as c2:
        assert c2 is not c1
    await pool.aclose()


@pytest.mark.asyncio
async def test_trendlyne_client_send_reuses_pooled_client_and_respects_transport_swap(monkeypatch):
    built: list[httpx.AsyncClient] = []
    real_async_client = httpx.AsyncClient

    class _CountingClient(real_async_client):
        def __init__(self, **kw):
            super().__init__(**kw)
            built.append(self)

    monkeypatch.setattr(httpx, "AsyncClient", _CountingClient)

    t1 = httpx.MockTransport(lambda req: httpx.Response(200, text="ok1"))
    client = TrendlyneClient(min_request_interval_ms=0.0, transport=t1)
    for _ in range(5):
        resp = await client._send("/test/1")
        assert resp.text == "ok1"
    assert len(built) == 1, f"expected 1 pooled client for 5 sequential calls, built {len(built)}"

    # Swapping transport rebuilds the pool seamlessly.
    client.transport = httpx.MockTransport(lambda req: httpx.Response(200, text="ok2"))
    resp2 = await client._send("/test/2")
    assert resp2.text == "ok2"
    assert len(built) == 2
    await client.aclose()


# ---------------------------------------------------------------- Cycle 2 adversarial regressions


@pytest.mark.parametrize(
    ("body", "content_type"),
    [
        (b"<!DOCTYPE html><html><title>Just a moment...</title><body>Cloudflare cf-ray</body></html>", "text/html"),
        (b"<html><head><title>Access Denied</title></head><body>Akamai Reference #18</body></html>", "text/html"),
        (b"<!DOCTYPE html><html><body><h1>500 Internal Server Error</h1></body></html>", "text/html"),
        (b"<html><body>502 Bad Gateway</body></html>", "text/html"),
        (b"<html><body>503 Service Unavailable</body></html>", "text/html"),
        (b"<!DOCTYPE html><html><body>Please complete the captcha challenge</body></html>", "text/html"),
        (b"<!DOCTYPE html><html><body>Welcome to NSE India</body></html>", "text/html"),
    ],
)
def test_html_holiday_payload_rejects_waf_cdn_and_5xx_html(body: bytes, content_type: str):
    assert is_html_holiday_payload(body, content_type) is False


@pytest.mark.asyncio
async def test_bhavcopy_range_does_not_swallow_cloudflare_or_502_html_200(monkeypatch):
    valid_zip = _sample_bhavcopy_zip("2025-12-24")
    cf_html = b"<!DOCTYPE html><html><title>Just a moment...</title><body>Cloudflare challenge</body></html>"

    def handler(request: httpx.Request) -> httpx.Response:
        if "20251224" in str(request.url):
            return httpx.Response(200, content=valid_zip, headers={"content-type": "application/zip"})
        return httpx.Response(200, content=cf_html, headers={"content-type": "text/html"})

    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kw: real_async_client(transport=httpx.MockTransport(handler), timeout=5.0),
    )

    client = bc.BhavcopyClient(min_request_interval_ms=0.0)
    with pytest.raises(ParsingError):
        await client.bhavcopy_range_async("2025-12-24", "2025-12-25")


@pytest.mark.asyncio
async def test_macro_range_does_not_swallow_502_or_cloudflare_html_200(monkeypatch):
    valid_csv = _sample_macro_csv("24-12-2025")
    err_html = b"<!DOCTYPE html><html><head><title>502 Bad Gateway</title></head><body>a,b,c,d</body></html>"

    def handler(request: httpx.Request) -> httpx.Response:
        if "24122025" in str(request.url):
            return httpx.Response(200, content=valid_csv, headers={"content-type": "text/csv"})
        return httpx.Response(200, content=err_html, headers={"content-type": "text/html"})

    real_async_client = httpx.AsyncClient

    class _FakeHttpx:
        Response = httpx.Response
        TimeoutException = httpx.TimeoutException
        TransportError = httpx.TransportError

        @staticmethod
        def AsyncClient(**kw):
            return real_async_client(transport=httpx.MockTransport(handler), timeout=5.0)

    monkeypatch.setattr(macro, "httpx", _FakeHttpx)

    client = macro.MacroClient(min_request_interval_ms=0.0)
    with pytest.raises(ParsingError):
        await client.index_range_async("Nifty 50", "2025-12-24", "2025-12-25")
    await client.source.aclose()


def test_sqlite_cache_close_closes_worker_thread_connections_without_leak(tmp_path):
    import threading

    db_file = str(tmp_path / "mt_close.db")
    cache = SQLiteCache(db_file, default_ttl_hours=1.0)
    errors: list[Exception] = []

    def worker(idx: int) -> None:
        try:
            cache.set(f"worker_{idx}", {"idx": idx})
            assert cache.get(f"worker_{idx}") == {"idx": idx}
        except Exception as exc:
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(4)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert not errors

    opened_conns = list(cache._conns)
    assert len(opened_conns) >= 5  # main thread + 4 workers

    cache.close()

    # Every connection (including all 4 worker-thread connections) must be closed.
    for conn in opened_conns:
        with pytest.raises(sqlite3.ProgrammingError):
            conn.execute("SELECT 1")


def test_sqlite_cache_memory_reopen_after_close_recreates_schema():
    cache = SQLiteCache(":memory:", default_ttl_hours=1.0)
    cache.set("k1", {"v": 1})
    assert cache.get("k1") == {"v": 1}
    cache.close()

    # Reusing the same instance after close() must recreate the schema cleanly.
    cache.set("k2", {"v": 2})
    assert cache.get("k2") == {"v": 2}
    assert cache.get("k1") is None
    cache.close()


def test_html_holiday_payload_ignores_non_error_404_substrings_and_catches_404_titles():
    assert is_html_holiday_payload(
        b"<html><body style='color:#404040'><div id='404'>unexpected markup</div></body></html>",
        "text/html",
    ) is False
    assert is_html_holiday_payload(
        b"<!DOCTYPE html><html><head><title>404</title></head><body>missing</body></html>",
        "text/html",
    ) is True
    assert is_html_holiday_payload(
        b"<!DOCTYPE html><html><body><h1>404 - Page unavailable</h1></body></html>",
        "text/html",
    ) is True


@pytest.mark.asyncio
async def test_loop_client_pool_and_clients_enforce_opt_in_circuit_breaker():
    clock = [1000.0]
    breaker = HostCircuitBreaker(failure_threshold=2, recovery_timeout=10.0, clock=lambda: clock[0])
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] <= 2:
            return httpx.Response(503, text="unavailable")
        return httpx.Response(200, text="ok")

    pool = LoopClientPool(
        transport=httpx.MockTransport(handler),
        circuit_breaker=breaker,
    )
    try:
        r1 = await pool.get("https://api.example.test/a")
        r2 = await pool.get("https://api.example.test/b")
        assert r1.status_code == 503 and r2.status_code == 503

        with pytest.raises(CircuitBreakerOpenError):
            await pool.get("https://api.example.test/c")
        assert calls["n"] == 2

        clock[0] += 11.0
        r3 = await pool.get("https://api.example.test/d")
        assert r3.status_code == 200
        assert calls["n"] == 3
        assert breaker.snapshot()["api.example.test"]["state"] == "closed"
    finally:
        await pool.aclose()


@pytest.mark.asyncio
async def test_macro_http_source_and_trendlyne_use_circuit_breaker():
    breaker = HostCircuitBreaker(failure_threshold=1, recovery_timeout=60.0)
    src = macro.HttpSource(
        max_retries=1,
        min_request_interval_ms=0.0,
        circuit_breaker=breaker,
    )
    src._pool = LoopClientPool(
        transport=httpx.MockTransport(lambda req: httpx.Response(503, text="err")),
        circuit_breaker=breaker,
    )
    with pytest.raises(Exception):
        await src.get("https://archives.nseindia.com/content/indices/ind_close_all_01012026.csv")
    with pytest.raises(CircuitBreakerOpenError):
        await src.get("https://archives.nseindia.com/content/indices/ind_close_all_02012026.csv")
    await src.aclose()

    tl_breaker = HostCircuitBreaker(failure_threshold=1, recovery_timeout=60.0)
    tl = TrendlyneClient(
        max_retries=1,
        min_request_interval_ms=0.0,
        transport=httpx.MockTransport(lambda req: httpx.Response(503, text="err")),
        circuit_breaker=tl_breaker,
    )
    with pytest.raises(Exception):
        await tl._send("/equity/sitemap.xml")
    with pytest.raises(CircuitBreakerOpenError):
        await tl._send("/equity/sitemap.xml")
    await tl.aclose()


@pytest.mark.asyncio
async def test_trendlyne_rebuilds_pool_when_circuit_breaker_reassigned():
    b1 = HostCircuitBreaker(failure_threshold=2, recovery_timeout=60.0)
    b2 = HostCircuitBreaker(failure_threshold=1, recovery_timeout=60.0)
    tl = TrendlyneClient(
        max_retries=1,
        min_request_interval_ms=0.0,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text="ok")),
        circuit_breaker=b1,
    )
    pool1 = tl._get_pool()
    assert pool1.circuit_breaker is b1
    tl.circuit_breaker = b2
    pool2 = tl._get_pool()
    assert pool2 is not pool1
    assert pool2.circuit_breaker is b2
    await tl.aclose()


@pytest.mark.asyncio
async def test_upstox_client_enforces_opt_in_circuit_breaker():
    from bfinance.sources.upstox import UpstoxClient

    breaker = HostCircuitBreaker(failure_threshold=1, recovery_timeout=60.0)
    up = UpstoxClient(
        max_retries=1,
        min_request_interval_ms=0.0,
        transport=httpx.MockTransport(lambda req: httpx.Response(503, text="down")),
        circuit_breaker=breaker,
    )
    try:
        with pytest.raises(Exception):
            await up.price_history_async("RELIANCE", start="2025-01-01", end="2025-01-05", isin="INE002A01018")
        with pytest.raises(CircuitBreakerOpenError):
            await up.price_history_async("RELIANCE", start="2025-01-01", end="2025-01-05", isin="INE002A01018")
    finally:
        await up.aclose()
