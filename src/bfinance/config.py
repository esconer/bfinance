"""Global runtime configuration for bfinance v3 (lake path/URL and routing policy)."""

from __future__ import annotations

import contextvars
import os
import threading
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterator, Literal, Optional, Union

Policy = Literal["lake_first", "lake_only", "live_only"]
VALID_POLICIES = ("lake_first", "lake_only", "live_only")

DEFAULT_LAKE_URL = (
    "https://github.com/esconer/bfinance-datalake/releases/download/datalake-latest"
)


@dataclass(frozen=True)
class RuntimeConfig:
    lake_dir: Optional[Path] = None
    lake_url: Optional[str] = DEFAULT_LAKE_URL
    policy: Policy = "lake_first"
    token: Optional[str] = None
    max_live_bhavcopy_days: int = 10


_LOCK = threading.Lock()
_CONFIG: Optional[RuntimeConfig] = None
_POLICY_OVERRIDE: contextvars.ContextVar[Optional[Policy]] = contextvars.ContextVar(
    "bfinance_policy_override", default=None
)


def _default_from_env() -> RuntimeConfig:
    env_dir = os.environ.get("BFINANCE_LAKE_DIR")
    env_url = os.environ.get("BFINANCE_LAKE_URL")
    env_policy = os.environ.get("BFINANCE_POLICY", "lake_first").strip().lower()
    if env_policy not in VALID_POLICIES:
        env_policy = "lake_first"
    token = os.environ.get("BFINANCE_LAKE_TOKEN") or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    lake_dir = Path(env_dir).expanduser().resolve() if env_dir else None
    if env_url == "":
        lake_url = None
    elif env_url is not None:
        lake_url = env_url.rstrip("/") or None
    else:
        lake_url = DEFAULT_LAKE_URL
    return RuntimeConfig(
        lake_dir=lake_dir,
        lake_url=lake_url,
        policy=env_policy,  # type: ignore[arg-type]
        token=token,
    )


def get_config() -> RuntimeConfig:
    global _CONFIG
    with _LOCK:
        if _CONFIG is None:
            _CONFIG = _default_from_env()
        cfg = _CONFIG
    override = _POLICY_OVERRIDE.get()
    if override is not None and override != cfg.policy:
        return replace(cfg, policy=override)
    return cfg


@contextmanager
def policy(mode: Policy) -> Iterator[RuntimeConfig]:
    """Task- and thread-safe context manager to override routing policy for a single scope.

    Example::

        with bf.policy("lake_first"):
            profile = bf.Ticker("TCS.NS").profile
    """
    if mode not in VALID_POLICIES:
        raise ValueError(f"policy must be one of {VALID_POLICIES}, got {mode!r}")
    base = get_config()
    if mode == "lake_only" and base.lake_dir is None and not base.lake_url:
        raise ValueError("policy='lake_only' requires either lake_dir or lake_url.")
    tok = _POLICY_OVERRIDE.set(mode)
    try:
        yield get_config()
    finally:
        _POLICY_OVERRIDE.reset(tok)


def configure(
    *,
    lake_dir: Optional[Union[str, Path]] = None,
    lake_url: Optional[str] = DEFAULT_LAKE_URL,
    policy: Policy = "lake_first",
    token: Optional[str] = None,
    max_live_bhavcopy_days: int = 10,
) -> RuntimeConfig:
    """Configure bfinance's data-lake location and source-routing policy."""
    if policy not in VALID_POLICIES:
        raise ValueError(f"policy must be one of {VALID_POLICIES}, got {policy!r}")
    resolved_dir = Path(lake_dir).expanduser().resolve() if lake_dir is not None else None
    if policy == "lake_only" and resolved_dir is None and not lake_url:
        raise ValueError("policy='lake_only' requires either lake_dir or lake_url.")
    cfg = RuntimeConfig(
        lake_dir=resolved_dir,
        lake_url=lake_url.rstrip("/") if lake_url else None,
        policy=policy,
        token=(
            token
            or os.environ.get("BFINANCE_LAKE_TOKEN")
            or os.environ.get("GITHUB_TOKEN")
            or os.environ.get("GH_TOKEN")
        ),
        max_live_bhavcopy_days=max(1, int(max_live_bhavcopy_days)),
    )
    with _LOCK:
        global _CONFIG
        _CONFIG = cfg
    # Reset cached default lake client so the new configuration takes effect immediately.
    try:
        from bfinance.lake.client import reset_default_lake
        reset_default_lake()
    except Exception:
        pass
    return cfg


def reset_config() -> RuntimeConfig:
    """Reset runtime configuration back to environment defaults."""
    with _LOCK:
        global _CONFIG
        _CONFIG = _default_from_env()
    try:
        from bfinance.lake.client import reset_default_lake
        reset_default_lake()
    except Exception:
        pass
    return get_config()
