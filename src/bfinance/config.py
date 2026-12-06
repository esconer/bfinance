"""Global runtime configuration for bfinance v3 (lake path/URL and routing policy)."""

from __future__ import annotations

import contextvars
import os
import threading
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Literal

Policy = Literal["lake_first", "lake_only", "live_only"]
VALID_POLICIES = ("lake_first", "lake_only", "live_only")

DEFAULT_LAKE_URL = (
    "https://github.com/esconer/bfinance-datalake/releases/download/datalake-latest"
)


def _parse_env_bool(name: str, default: bool) -> bool:
    raw = os.environ.get(name)
    if raw is None:
        return default
    val = raw.strip().lower()
    if val in ("1", "true", "yes", "on"):
        return True
    if val in ("0", "false", "no", "off"):
        return False
    return default


@dataclass(frozen=True)
class RuntimeConfig:
    lake_dir: Path | None = None
    lake_url: str | None = DEFAULT_LAKE_URL
    policy: Policy = "lake_first"
    token: str | None = None
    max_live_bhavcopy_days: int = 10
    prefer_lake: bool = True
    allow_unofficial: bool = True


BFinanceConfig = RuntimeConfig


_LOCK = threading.Lock()
_CONFIG: RuntimeConfig | None = None
_POLICY_OVERRIDE: contextvars.ContextVar[Policy | None] = contextvars.ContextVar(
    "bfinance_policy_override", default=None
)
_PREFER_LAKE_OVERRIDE: contextvars.ContextVar[bool | None] = contextvars.ContextVar(
    "bfinance_prefer_lake_override", default=None
)
_ALLOW_UNOFFICIAL_OVERRIDE: contextvars.ContextVar[bool | None] = contextvars.ContextVar(
    "bfinance_allow_unofficial_override", default=None
)


def _default_from_env() -> RuntimeConfig:
    env_dir = os.environ.get("BFINANCE_LAKE_DIR")
    env_url = os.environ.get("BFINANCE_LAKE_URL")
    env_policy = os.environ.get("BFINANCE_POLICY", "lake_first").strip().lower()
    if env_policy not in VALID_POLICIES:
        env_policy = "lake_first"
    token = (
        os.environ.get("BFINANCE_LAKE_TOKEN")
        or os.environ.get("GITHUB_TOKEN")
        or os.environ.get("GH_TOKEN")
    )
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
        prefer_lake=_parse_env_bool("BFINANCE_PREFER_LAKE", True),
        allow_unofficial=_parse_env_bool("BFINANCE_ALLOW_UNOFFICIAL", True),
    )


def get_config() -> RuntimeConfig:
    global _CONFIG
    with _LOCK:
        if _CONFIG is None:
            _CONFIG = _default_from_env()
        cfg = _CONFIG
    updates: dict[str, object] = {}
    override_policy = _POLICY_OVERRIDE.get()
    if override_policy is not None and override_policy != cfg.policy:
        updates["policy"] = override_policy
    override_prefer_lake = _PREFER_LAKE_OVERRIDE.get()
    if override_prefer_lake is not None and override_prefer_lake != cfg.prefer_lake:
        updates["prefer_lake"] = override_prefer_lake
    override_allow_unofficial = _ALLOW_UNOFFICIAL_OVERRIDE.get()
    if (
        override_allow_unofficial is not None
        and override_allow_unofficial != cfg.allow_unofficial
    ):
        updates["allow_unofficial"] = override_allow_unofficial
    if updates:
        return replace(cfg, **updates)  # type: ignore[arg-type]
    return cfg


@contextmanager
def policy(
    mode: Policy | None = None,
    *,
    prefer_lake: bool | None = None,
    allow_unofficial: bool | None = None,
) -> Iterator[RuntimeConfig]:
    """Task- and thread-safe context manager to override routing policy for a single scope.

    Example::

        with bf.policy("lake_first"):
            profile = bf.Ticker("TCS.NS").profile

        with bf.policy(prefer_lake=True, allow_unofficial=False):
            pledge = bf.Ticker("TCS.NS").promoter_pledge
    """
    if mode is not None:
        if mode not in VALID_POLICIES:
            raise ValueError(f"policy must be one of {VALID_POLICIES}, got {mode!r}")
        base = get_config()
        if mode == "lake_only" and base.lake_dir is None and not base.lake_url:
            raise ValueError("policy='lake_only' requires either lake_dir or lake_url.")

    tok_policy = _POLICY_OVERRIDE.set(mode) if mode is not None else None
    tok_prefer_lake = (
        _PREFER_LAKE_OVERRIDE.set(bool(prefer_lake)) if prefer_lake is not None else None
    )
    tok_allow_unofficial = (
        _ALLOW_UNOFFICIAL_OVERRIDE.set(bool(allow_unofficial))
        if allow_unofficial is not None
        else None
    )
    try:
        yield get_config()
    finally:
        if tok_allow_unofficial is not None:
            _ALLOW_UNOFFICIAL_OVERRIDE.reset(tok_allow_unofficial)
        if tok_prefer_lake is not None:
            _PREFER_LAKE_OVERRIDE.reset(tok_prefer_lake)
        if tok_policy is not None:
            _POLICY_OVERRIDE.reset(tok_policy)


def configure(
    *,
    lake_dir: str | Path | None = None,
    lake_url: str | None = DEFAULT_LAKE_URL,
    policy: Policy = "lake_first",
    token: str | None = None,
    max_live_bhavcopy_days: int = 10,
    prefer_lake: bool = True,
    allow_unofficial: bool = True,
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
        prefer_lake=bool(prefer_lake),
        allow_unofficial=bool(allow_unofficial),
    )
    with _LOCK:
        global _CONFIG
        _CONFIG = cfg
    # Reset cached default lake client so the new configuration takes effect immediately.
    try:
        from bfinance.lake.client import reset_default_lake

        reset_default_lake()
    except Exception:  # noqa: BLE001, S110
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
    except Exception:  # noqa: BLE001, S110
        pass
    return get_config()
