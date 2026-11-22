"""Global runtime configuration for bfinance v3 (lake path/URL and routing policy)."""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import Literal, Optional, Union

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


def _default_from_env() -> RuntimeConfig:
    env_dir = os.environ.get("BFINANCE_LAKE_DIR")
    env_url = os.environ.get("BFINANCE_LAKE_URL")
    env_policy = os.environ.get("BFINANCE_POLICY", "lake_first").strip().lower()
    if env_policy not in VALID_POLICIES:
        env_policy = "lake_first"
    token = os.environ.get("BFINANCE_LAKE_TOKEN") or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN")
    lake_dir = Path(env_dir).expanduser().resolve() if env_dir else None
    lake_url = None if env_url == "" else (env_url or DEFAULT_LAKE_URL)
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
        return _CONFIG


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
        token=token or os.environ.get("GITHUB_TOKEN") or os.environ.get("GH_TOKEN"),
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
