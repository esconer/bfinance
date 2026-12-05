"""Per-event-loop keep-alive httpx client pool, circuit breaker, and HTTP payload helpers."""

from __future__ import annotations

import asyncio
import logging
import random
import re
import threading
import time
import weakref
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

import httpx

from .exceptions import UpstreamServiceError

logger = logging.getLogger("bfinance")

__all__ = [
    "CircuitBreakerOpenError",
    "HostCircuitBreaker",
    "LoopClientPool",
    "compute_jittered_backoff",
    "get_default_circuit_breaker",
    "is_html_holiday_payload",
    "is_html_payload",
]

_ZIP_MAGICS = (b"PK\x03\x04", b"PK\x05\x06")
_HTML_CONTENT_TYPES = frozenset({"text/html", "application/xhtml+xml"})
_HTML_HEAD_PREFIXES = (
    b"<!doctype html",
    b"<html",
    b"<head",
    b"<body",
    b"<title",
    b"<!--",
)
_ERROR_OR_WAF_HTML_MARKERS = (
    "gateway timeout",
    "bad gateway",
    "service unavailable",
    "internal server error",
    "cloudflare",
    "cf-ray",
    "akamai",
    "access denied",
    "request blocked",
    "captcha",
    "challenge",
    "just a moment",
    "attention required",
    "403 forbidden",
    "500 internal",
    "502 bad gateway",
    "503 service",
    "504 gateway",
    "error 500",
    "error 502",
    "error 503",
    "error 504",
    "too many requests",
    "rate limit",
)
_HOLIDAY_HTML_MARKERS = (
    "resource not found",
    "file or directory not found",
    "file not found",
    "page not found",
    "not found",
    "does not exist",
    "no data available",
    "no record found",
    "market holiday",
    "exchange holiday",
)
_HOLIDAY_404_RE = re.compile(
    r"(?:<title[^>]*>\s*404\b|<h[1-3][^>]*>\s*404\b|\b404\s*[-:]\s*(?:not found|file|page|resource)|\bhttp\s+404\b)"
)

# Registry of open pooled clients per event loop so loop teardown closes warm clients
# cleanly on the owning loop even if the pool object went out of scope first.
_LOOP_CLIENTS_LOCK = threading.Lock()
_LOOP_CLIENTS: Any = weakref.WeakKeyDictionary()


class CircuitBreakerOpenError(UpstreamServiceError):
    """Raised when a host's circuit breaker is open and fast-failing requests."""

    def __init__(
        self,
        host: str,
        retry_after: float | None = None,
        message: str | None = None,
    ) -> None:
        self.host = host
        self.retry_after = retry_after
        if message is None:
            if retry_after is not None:
                message = (
                    f"Circuit breaker is open for host '{host}' "
                    f"(retry after {retry_after:.1f}s)."
                )
            else:
                message = f"Circuit breaker is open for host '{host}'."
        super().__init__(message)


def compute_jittered_backoff(attempt: int, base: float = 0.5, cap: float = 15.0) -> float:
    """Return full-jitter exponential backoff delay in seconds.

    Bounds the delay strictly to ``[0.0, min(cap, base * 2**max(0, attempt))]``.
    """
    if base <= 0.0 or cap <= 0.0:
        return 0.0
    exp_attempt = max(0, int(attempt))
    ceiling = min(float(cap), float(base) * (2**exp_attempt))
    return random.uniform(0.0, ceiling)


def _normalize_host(host: str) -> str:
    raw = (host or "").strip()
    if "://" in raw:
        parsed = urlparse(raw)
        if parsed.hostname:
            return parsed.hostname.lower()
    return raw.lower()


@dataclass
class _HostState:
    state: str = "closed"
    failures: int = 0
    opened_at: float | None = None
    half_open_in_flight: bool = False


class HostCircuitBreaker:
    """Thread-safe per-host circuit breaker (``closed`` / ``open`` / ``half_open``).

    Tracks consecutive failures independently per host. Once a host reaches
    ``failure_threshold`` failures, it transitions to ``open`` for
    ``recovery_timeout`` seconds. After the recovery window elapses, a single
    probe request is allowed in ``half_open`` state; a success closes the
    circuit, while a failure immediately re-opens it.
    """

    def __init__(
        self,
        failure_threshold: int = 5,
        recovery_timeout: float = 30.0,
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        if failure_threshold < 1:
            raise ValueError("failure_threshold must be >= 1")
        if recovery_timeout < 0.0:
            raise ValueError("recovery_timeout must be >= 0.0")
        self.failure_threshold = int(failure_threshold)
        self.recovery_timeout = float(recovery_timeout)
        self._clock = clock
        self._lock = threading.Lock()
        self._hosts: dict[str, _HostState] = {}

    def allow_request(self, host: str) -> bool:
        """Return True if a request to ``host`` is permitted under current circuit state."""
        key = _normalize_host(host)
        now = self._clock()
        with self._lock:
            entry = self._hosts.get(key)
            if entry is None or entry.state == "closed":
                return True
            if entry.state == "open":
                opened_at = entry.opened_at if entry.opened_at is not None else now
                if now - opened_at >= self.recovery_timeout:
                    entry.state = "half_open"
                    entry.half_open_in_flight = True
                    return True
                return False
            # half_open: allow a single probe at a time to prevent thundering herds
            if not entry.half_open_in_flight:
                entry.half_open_in_flight = True
                return True
            return False

    def record_success(self, host: str) -> None:
        """Record a successful response for ``host`` and close its circuit."""
        key = _normalize_host(host)
        with self._lock:
            entry = self._hosts.get(key)
            if entry is None:
                entry = _HostState()
                self._hosts[key] = entry
            entry.state = "closed"
            entry.failures = 0
            entry.opened_at = None
            entry.half_open_in_flight = False

    def record_failure(self, host: str) -> None:
        """Record a failure for ``host``, opening the circuit once threshold is met."""
        key = _normalize_host(host)
        now = self._clock()
        with self._lock:
            entry = self._hosts.get(key)
            if entry is None:
                entry = _HostState()
                self._hosts[key] = entry
            entry.failures += 1
            if entry.state == "half_open" or entry.failures >= self.failure_threshold:
                entry.state = "open"
                entry.opened_at = now
                entry.half_open_in_flight = False

    def reset(self, host: str | None = None) -> None:
        """Reset circuit state for ``host``, or all hosts when ``host`` is None."""
        with self._lock:
            if host is None:
                self._hosts.clear()
            else:
                self._hosts.pop(_normalize_host(host), None)

    def snapshot(self) -> dict[str, dict[str, Any]]:
        """Return a thread-safe snapshot of all tracked host circuit states."""
        now = self._clock()
        with self._lock:
            result: dict[str, dict[str, Any]] = {}
            for key, entry in self._hosts.items():
                retry_after = 0.0
                if entry.state == "open" and entry.opened_at is not None:
                    retry_after = max(0.0, self.recovery_timeout - (now - entry.opened_at))
                result[key] = {
                    "state": entry.state,
                    "failures": entry.failures,
                    "opened_at": entry.opened_at,
                    "retry_after": retry_after,
                }
            return result


_DEFAULT_BREAKER_LOCK = threading.Lock()
_DEFAULT_BREAKER: HostCircuitBreaker | None = None


def get_default_circuit_breaker() -> HostCircuitBreaker:
    """Return the process-wide default :class:`HostCircuitBreaker` singleton."""
    global _DEFAULT_BREAKER
    if _DEFAULT_BREAKER is None:
        with _DEFAULT_BREAKER_LOCK:
            if _DEFAULT_BREAKER is None:
                _DEFAULT_BREAKER = HostCircuitBreaker()
    return _DEFAULT_BREAKER


def is_html_payload(payload: bytes, content_type: str = "") -> bool:
    """Return True when an HTTP response body/content-type looks like HTML markup."""
    if not payload:
        return False
    if payload.startswith(_ZIP_MAGICS):
        return False
    ct = (content_type or "").split(";", 1)[0].strip().lower()
    if ct in _HTML_CONTENT_TYPES:
        return True
    head = payload.lstrip()[:512].lower()
    return head.startswith(_HTML_HEAD_PREFIXES)


def is_html_holiday_payload(payload: bytes, content_type: str = "") -> bool:
    """Return True when an HTTP-200 payload is an explicit NSE holiday/not-found HTML page.

    Requires HTML markup with an explicit not-found/holiday marker and rejects WAF, CDN,
    and server error pages (Cloudflare, Akamai, Access Denied, captcha/challenge, 5xx) so
    genuine upstream failures still surface as :class:`ParsingError`.
    """
    if not is_html_payload(payload, content_type):
        return False
    sample = payload[:4096].decode("utf-8", errors="ignore").lower()
    if any(marker in sample for marker in _ERROR_OR_WAF_HTML_MARKERS):
        return False
    return any(marker in sample for marker in _HOLIDAY_HTML_MARKERS) or bool(
        _HOLIDAY_404_RE.search(sample)
    )


def _register_loop_client(loop: asyncio.AbstractEventLoop, client: httpx.AsyncClient) -> None:
    """Register ``client`` so ``loop`` closes it cleanly during ``shutdown_asyncgens``."""
    with _LOOP_CLIENTS_LOCK:
        clients = _LOOP_CLIENTS.get(loop)
        if clients is None:
            clients = set()
            _LOOP_CLIENTS[loop] = clients
            orig_shutdown = getattr(loop, "shutdown_asyncgens", None)
            if callable(orig_shutdown):

                async def _shutdown_and_close_clients() -> None:
                    try:
                        await orig_shutdown()
                    finally:
                        with _LOOP_CLIENTS_LOCK:
                            pending = list(_LOOP_CLIENTS.pop(loop, ()))
                        for pending_client in pending:
                            if not pending_client.is_closed:
                                try:
                                    await pending_client.aclose()
                                except Exception as exc:
                                    logger.debug("http pool loop-teardown close failed (%s)", exc)

                try:
                    setattr(loop, "shutdown_asyncgens", _shutdown_and_close_clients)
                except (AttributeError, TypeError):
                    pass
        clients.add(client)


def _unregister_loop_client(loop: asyncio.AbstractEventLoop, client: httpx.AsyncClient) -> None:
    with _LOOP_CLIENTS_LOCK:
        clients = _LOOP_CLIENTS.get(loop)
        if clients is not None:
            clients.discard(client)


class _LoopSession:
    __slots__ = ("client", "users")

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.users = 0


class LoopClientPool:
    """Warm per-event-loop ``httpx.AsyncClient`` pool with teardown cleanup.

    Clients stay warm across sequential ``async with pool.session()`` calls on the same
    active event loop (reusing TCP+TLS keep-alive sockets) and are closed cleanly on loop
    teardown (``shutdown_asyncgens``) or explicit :meth:`aclose`.
    """

    def __init__(
        self,
        *,
        timeout: float = 20.0,
        proxy: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        follow_redirects: bool = True,
        client_factory: Callable[..., httpx.AsyncClient] | None = None,
        circuit_breaker: HostCircuitBreaker | None = None,
    ) -> None:
        self.timeout = timeout
        self.proxy = proxy
        self.transport = transport
        self.follow_redirects = follow_redirects
        self._client_factory = client_factory
        self.circuit_breaker = circuit_breaker
        self._sessions: Any = weakref.WeakKeyDictionary()
        self._lock = threading.Lock()

    def _build_client(self) -> httpx.AsyncClient:
        kwargs: dict[str, Any] = {
            "timeout": self.timeout,
            "follow_redirects": self.follow_redirects,
        }
        if self.proxy:
            kwargs["proxy"] = self.proxy
        if self.transport is not None:
            kwargs["transport"] = self.transport
        factory = self._client_factory if self._client_factory is not None else httpx.AsyncClient
        return factory(**kwargs)

    def _acquire(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        created_client: httpx.AsyncClient | None = None
        with self._lock:
            session = self._sessions.get(loop)
            if session is None or session.client.is_closed:
                created_client = self._build_client()
                session = _LoopSession(created_client)
                self._sessions[loop] = session
            session.users += 1
            client = session.client
        if created_client is not None:
            _register_loop_client(loop, created_client)
        return client

    async def _release(self, client: httpx.AsyncClient) -> None:
        loop = asyncio.get_running_loop()
        stale: httpx.AsyncClient | None = None
        with self._lock:
            session = self._sessions.get(loop)
            if session is not None and session.client is client:
                session.users = max(0, session.users - 1)
                if session.users == 0 and loop.is_closed():
                    del self._sessions[loop]
                    stale = session.client
        if stale is not None:
            _unregister_loop_client(loop, stale)
            if not stale.is_closed:
                try:
                    await stale.aclose()
                except Exception as exc:
                    logger.debug("http pool close failed (%s); discarded", exc)

    async def _close_for_loop(self, loop: asyncio.AbstractEventLoop) -> None:
        stale: httpx.AsyncClient | None = None
        with self._lock:
            session = self._sessions.pop(loop, None)
            if session is not None:
                stale = session.client
        if stale is not None:
            _unregister_loop_client(loop, stale)
            if not stale.is_closed:
                try:
                    await stale.aclose()
                except Exception as exc:
                    logger.debug("http pool close failed (%s); discarded", exc)

    async def aclose(self) -> None:
        """Close and discard the warm client bound to the current running event loop."""
        loop = asyncio.get_running_loop()
        await self._close_for_loop(loop)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[httpx.AsyncClient]:
        client = self._acquire()
        try:
            yield client
        finally:
            await self._release(client)

    async def get(self, url: str, **kwargs: Any) -> httpx.Response:
        """Perform GET via a pooled client, enforcing ``circuit_breaker`` when configured."""
        breaker = self.circuit_breaker
        if breaker is not None and not breaker.allow_request(url):
            host = _normalize_host(url)
            retry_after = breaker.snapshot().get(host, {}).get("retry_after")
            raise CircuitBreakerOpenError(host, retry_after=retry_after)
        try:
            async with self.session() as client:
                resp = await client.get(url, **kwargs)
        except (httpx.TimeoutException, httpx.TransportError):
            if breaker is not None:
                breaker.record_failure(url)
            raise
        if breaker is not None:
            if resp.status_code == 429 or resp.status_code >= 500:
                breaker.record_failure(url)
            else:
                breaker.record_success(url)
        return resp
