"""Per-event-loop keep-alive httpx client pool so multi-request clients reuse TCP+TLS sessions."""

from __future__ import annotations

import asyncio
import logging
import threading
import weakref
from contextlib import asynccontextmanager
from typing import Any, AsyncIterator, Optional

import httpx

logger = logging.getLogger("bfinance")


class _LoopSession:
    __slots__ = ("client", "users")

    def __init__(self, client: httpx.AsyncClient) -> None:
        self.client = client
        self.users = 0


class LoopClientPool:
    """Reference-counted per-loop httpx.AsyncClient pool (safe across asyncio.to_thread calls)."""

    def __init__(
        self,
        *,
        timeout: float = 20.0,
        proxy: Optional[str] = None,
        transport: Optional[httpx.AsyncBaseTransport] = None,
        follow_redirects: bool = True,
    ) -> None:
        self.timeout = timeout
        self.proxy = proxy
        self.transport = transport
        self.follow_redirects = follow_redirects
        self._sessions: Any = weakref.WeakKeyDictionary()
        self._lock = threading.Lock()

    def _acquire(self) -> httpx.AsyncClient:
        loop = asyncio.get_running_loop()
        with self._lock:
            session = self._sessions.get(loop)
            if session is None:
                kwargs: dict[str, Any] = {
                    "timeout": self.timeout,
                    "follow_redirects": self.follow_redirects,
                }
                if self.proxy:
                    kwargs["proxy"] = self.proxy
                if self.transport is not None:
                    kwargs["transport"] = self.transport
                session = _LoopSession(httpx.AsyncClient(**kwargs))
                self._sessions[loop] = session
            session.users += 1
            return session.client

    async def _release(self, client: httpx.AsyncClient) -> None:
        loop = asyncio.get_running_loop()
        stale: Optional[httpx.AsyncClient] = None
        with self._lock:
            session = self._sessions.get(loop)
            if session is not None and session.client is client:
                session.users -= 1
                if session.users <= 0:
                    del self._sessions[loop]
                    stale = session.client
        if stale is not None and not stale.is_closed:
            try:
                await stale.aclose()
            except Exception as exc:
                logger.debug("http pool close failed (%s); discarded", exc)

    @asynccontextmanager
    async def session(self) -> AsyncIterator[httpx.AsyncClient]:
        client = self._acquire()
        try:
            yield client
        finally:
            await self._release(client)
