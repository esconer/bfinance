"""Single event-loop-safe coroutine runner shared across bfinance."""

from __future__ import annotations

import asyncio
import atexit
import concurrent.futures
import contextvars
import threading
from typing import Coroutine, Optional, TypeVar

T = TypeVar("T")

_MAX_WORKERS = 4
_EXECUTOR_LOCK = threading.Lock()
_EXECUTOR: Optional[concurrent.futures.ThreadPoolExecutor] = None


def _shutdown_executor() -> None:
    global _EXECUTOR
    with _EXECUTOR_LOCK:
        ex = _EXECUTOR
        _EXECUTOR = None
    if ex is not None:
        ex.shutdown(wait=False, cancel_futures=True)


def _get_executor() -> concurrent.futures.ThreadPoolExecutor:
    global _EXECUTOR
    with _EXECUTOR_LOCK:
        if _EXECUTOR is None:
            _EXECUTOR = concurrent.futures.ThreadPoolExecutor(
                max_workers=_MAX_WORKERS,
                thread_name_prefix="bfinance-async",
            )
        return _EXECUTOR


atexit.register(_shutdown_executor)


def run_async(coro: Coroutine[object, object, T]) -> T:
    """Run an async coroutine synchronously, safe inside Jupyter / FastAPI running loops."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop and loop.is_running():
        ctx = contextvars.copy_context()
        return _get_executor().submit(ctx.run, asyncio.run, coro).result()
    return asyncio.run(coro)
