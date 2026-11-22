"""Process-wide, host-keyed request pacing so all clients hitting one host share one floor."""

from __future__ import annotations

import asyncio
import random
import threading
import time
from typing import Dict
from urllib.parse import urlsplit

_LOCK = threading.Lock()
_NEXT_ALLOWED: Dict[str, float] = {}


def host_key(url_or_host: str) -> str:
    """Extract normalized lowercase hostname from a URL or bare host string."""
    raw = (url_or_host or "").strip()
    if "://" in raw:
        return (urlsplit(raw).hostname or raw).lower()
    return raw.split("/")[0].lower()


def _reserve_wait_seconds(host: str, min_interval_ms: float) -> float:
    if min_interval_ms <= 0.0:
        return 0.0
    key = host_key(host)
    interval_sec = min_interval_ms / 1000.0
    jitter = random.uniform(0.01, 0.05)
    with _LOCK:
        now = time.monotonic()
        next_at = _NEXT_ALLOWED.get(key, 0.0)
        if now < next_at:
            wait_sec = (next_at - now) + jitter
            _NEXT_ALLOWED[key] = now + wait_sec + interval_sec
        else:
            wait_sec = 0.0
            _NEXT_ALLOWED[key] = now + interval_sec
    return wait_sec


async def pace_host_async(host: str, min_interval_ms: float) -> None:
    """Async sleep until the shared per-host slot is available."""
    wait_sec = _reserve_wait_seconds(host, min_interval_ms)
    if wait_sec > 0.0:
        await asyncio.sleep(wait_sec)


def pace_host_sync(host: str, min_interval_ms: float) -> None:
    """Blocking sleep until the shared per-host slot is available."""
    wait_sec = _reserve_wait_seconds(host, min_interval_ms)
    if wait_sec > 0.0:
        time.sleep(wait_sec)


def reset_pacing(host: str | None = None) -> None:
    """Reset recorded pacing slots (useful in offline unit tests)."""
    with _LOCK:
        if host is None:
            _NEXT_ALLOWED.clear()
        else:
            _NEXT_ALLOWED.pop(host_key(host), None)
