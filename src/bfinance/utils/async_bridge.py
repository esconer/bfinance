"""Single event-loop-safe coroutine runner shared across bfinance."""

from __future__ import annotations

import asyncio
import concurrent.futures
import contextvars
from typing import Coroutine, TypeVar

T = TypeVar("T")


def run_async(coro: Coroutine[object, object, T]) -> T:
    """Run an async coroutine synchronously, safe inside Jupyter / FastAPI running loops."""
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop and loop.is_running():
        ctx = contextvars.copy_context()
        with concurrent.futures.ThreadPoolExecutor(max_workers=1) as executor:
            return executor.submit(ctx.run, asyncio.run, coro).result()
    return asyncio.run(coro)
