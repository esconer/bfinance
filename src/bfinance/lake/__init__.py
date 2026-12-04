"""MIT read-only consumer client for the bfinance-datalake Artifact Contract v1.0."""

from .client import (
    LakeClient,
    amfi_monthly_aum,
    LakeIdentity,
    default_lake,
    factor_returns,
    fx_rates,
    index_history,
    macro_rates,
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
    "fx_rates",
    "macro_rates",
    "mutual_fund",
    "mutual_funds",
    "amfi_monthly_aum",
]
