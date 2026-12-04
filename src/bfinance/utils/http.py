"""Per-event-loop keep-alive httpx client pool and HTTP payload helpers."""

from __future__ import annotations

import asyncio
import logging
import threading
import weakref
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Callable, Optional

import httpx

logger = logging.getLogger("bfinance")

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
    "404",
    "does not exist",
    "no data available",
    "no record found",
    "market holiday",
    "exchange holiday",
)

# Registry of open pooled clients per event loop so loop teardown closes warm clients
# cleanly on the owning loop even if the pool object went out of scope first.
_LOOP_CLIENTS_LOCK = threading.Lock()
_LOOP_CLIENTS: Any = weakref.WeakKeyDictionary()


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
    return any(marker in sample for marker in _HOLIDAY_HTML_MARKERS)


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
        proxy: Optional[str] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        follow_redirects: bool = True,
        client_factory: Optional[Callable[..., httpx.AsyncClient]] = None,
    ) -> None:
        self.timeout = timeout
        self.proxy = proxy
        self.transport = transport
        self.follow_redirects = follow_redirects
        self._client_factory = client_factory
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
        created_client: Optional[httpx.AsyncClient] = None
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
        stale: Optional[httpx.AsyncClient] = None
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
        stale: Optional[httpx.AsyncClient] = None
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
