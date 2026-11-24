"""MIT read-only consumer client for the bfinance-datalake Artifact Contract v1.0."""

from .client import (
    LakeClient,
    LakeIdentity,
    default_lake,
    factor_returns,
    index_history,
    lake_health,
    mutual_fund,
    mutual_funds,
    panel,
    reset_default_lake,
    sync_lake,
)

__all__ = [
    "LakeClient",
    "LakeIdentity",
    "default_lake",
    "reset_default_lake",
    "sync_lake",
    "lake_health",
    "panel",
    "index_history",
    "factor_returns",
    "mutual_fund",
    "mutual_funds",
]
