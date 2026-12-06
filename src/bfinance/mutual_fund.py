"""First-class MutualFund interface backed by bfinance LakeClient (MIT, pure Python)."""

from __future__ import annotations

import logging
import math
import re
from datetime import date
from typing import Any

import pandas as pd

from bfinance.lake.client import LakeClient, _first_col, default_lake

logger = logging.getLogger("bfinance")


def _finite_float_or_none(value: Any) -> float | None:
    if value is None:
        return None
    try:
        v = float(value)
    except (TypeError, ValueError):
        return None
    return v if math.isfinite(v) else None


def _clean_str_or_none(value: Any) -> str | None:
    if value is None or (isinstance(value, float) and not math.isfinite(value)):
        return None
    s = re.sub(r"\.0$", "", str(value).strip())
    if not s or s.lower() in ("nan", "none", "na", "<na>"):
        return None
    return s


class MutualFund:
    """First-class handle for an Indian AMFI mutual fund scheme (by scheme code or ISIN).

    Cascades through the configured :class:`LakeClient` and fails closed with empty
    DataFrames / dicts and zero fabricated values when Lake data is absent.
    """

    def __init__(
        self,
        scheme_code_or_isin: str | int,
        *,
        lake: LakeClient | None = None,
    ) -> None:
        raw = re.sub(r"\.0$", "", str(scheme_code_or_isin).strip())
        if not raw:
            raise ValueError("scheme_code_or_isin must be non-empty")
        self._query: str = raw
        self._lake: LakeClient | None = lake
        self._resolved_scheme_code: str | None = None
        self._resolved_isin: str | None = (
            raw.upper() if len(raw) == 12 and raw.upper().startswith("INF") else None
        )

    @property
    def lake(self) -> LakeClient:
        return self._lake if self._lake is not None else default_lake()

    @property
    def scheme_code(self) -> str:
        """Canonical AMFI numeric scheme code, resolved from ISIN via Lake TER map when needed."""
        if self._resolved_scheme_code is not None:
            return self._resolved_scheme_code
        if self._resolved_isin is not None:
            ter_df = self.lake.mf_ter(self._resolved_isin)
            if not ter_df.empty:
                sc_col = _first_col(ter_df, ("scheme_code", "SchemeCode"))
                if sc_col is not None:
                    resolved = _clean_str_or_none(ter_df.iloc[-1][sc_col])
                    if resolved:
                        self._resolved_scheme_code = resolved
                        return resolved
            nav_df = self.lake.mutual_fund(self._resolved_isin)
            if not nav_df.empty:
                sc_col = _first_col(nav_df, ("SchemeCode", "scheme_code"))
                if sc_col is not None:
                    resolved = _clean_str_or_none(nav_df.iloc[-1][sc_col])
                    if resolved:
                        self._resolved_scheme_code = resolved
                        return resolved
        self._resolved_scheme_code = self._query
        return self._resolved_scheme_code

    @property
    def isin(self) -> str | None:
        """Scheme ISIN if supplied or discoverable from the Lake TER map."""
        if self._resolved_isin is not None:
            return self._resolved_isin
        ter_df = self.lake.mf_ter(self._query)
        if not ter_df.empty:
            isin_col = _first_col(ter_df, ("isin_growth", "isin", "ISIN", "scheme_isin"))
            if isin_col is not None:
                found = _clean_str_or_none(ter_df.iloc[-1][isin_col])
                if found:
                    self._resolved_isin = found.upper()
        return self._resolved_isin

    def nav_history(
        self,
        start: str | date | None = None,
        end: str | date | None = None,
    ) -> pd.DataFrame:
        """Daily AMFI NAV history indexed by Date."""
        df = self.lake.mutual_fund(self.scheme_code, start=start, end=end)
        if df.empty:
            logger.debug("MutualFund(%r): no NAV history found in lake", self._query)
        return df

    @property
    def ter(self) -> dict[str, Any]:
        """Latest Total Expense Ratio (TER) metadata from Lake, or ``{}`` when absent."""
        df = self.lake.mf_ter(self.scheme_code)
        if df.empty and self._query != self.scheme_code:
            df = self.lake.mf_ter(self._query)
        if df.empty:
            logger.debug("MutualFund(%r): no TER metadata found in lake", self._query)
            return {}

        work = df.copy()
        dt_col = _first_col(work, ("as_of_date", "date", "Date", "AsOfDate"))
        if dt_col is not None:
            work["_sort_dt"] = pd.to_datetime(work[dt_col], errors="coerce")
            work = work.sort_values("_sort_dt", kind="stable", na_position="first")
        row = work.iloc[-1]

        sc_col = _first_col(work, ("scheme_code", "SchemeCode"))
        plan_col = _first_col(work, ("plan_type", "PlanType", "plan"))
        reg_col = _first_col(work, ("regular_ter_pct", "regular_ter", "RegularTER"))
        dir_col = _first_col(work, ("direct_ter_pct", "direct_ter", "DirectTER"))
        pair_col = _first_col(work, ("paired_scheme_code", "paired_code", "PairedSchemeCode"))
        spread_col = _first_col(work, ("ter_spread_pct", "ter_spread", "TERSpread"))

        regular_ter = _finite_float_or_none(row[reg_col]) if reg_col is not None else None
        direct_ter = _finite_float_or_none(row[dir_col]) if dir_col is not None else None
        ter_spread = _finite_float_or_none(row[spread_col]) if spread_col is not None else None
        if ter_spread is None and regular_ter is not None and direct_ter is not None:
            ter_spread = round(regular_ter - direct_ter, 6)

        return {
            "scheme_code": (
                _clean_str_or_none(row[sc_col]) if sc_col is not None else self.scheme_code
            ),
            "plan_type": _clean_str_or_none(row[plan_col]) if plan_col is not None else None,
            "regular_ter_pct": regular_ter,
            "direct_ter_pct": direct_ter,
            "paired_scheme_code": (
                _clean_str_or_none(row[pair_col]) if pair_col is not None else None
            ),
            "ter_spread_pct": ter_spread,
            "provenance": df.attrs.get("bfinance_provenance", "bfinance_lake_amfi_ter"),
        }

    @property
    def paired_direct_scheme(self) -> str | None:
        """Paired Direct Plan scheme code when this scheme is a Regular Plan, else ``None``."""
        ter_info = self.ter
        if not ter_info:
            return None
        plan_type = (ter_info.get("plan_type") or "").strip().lower()
        if "direct" in plan_type:
            return None
        return ter_info.get("paired_scheme_code")

    def holdings(self, month: str | None = None) -> pd.DataFrame:
        """Portfolio holdings snapshot for the latest or specified ``YYYYMM`` month."""
        df = self.lake.mf_holdings(self.scheme_code, month=month)
        if df.empty:
            logger.debug("MutualFund(%r): no holdings found in lake (month=%r)", self._query, month)
        return df

    def aum_history(
        self,
        *,
        start: str | date | None = None,
        end: str | date | None = None,
        category: str | None = None,
    ) -> pd.DataFrame:
        """Market-wide AMFI monthly category AUM history from Lake (not scheme-level)."""
        df = self.lake.amfi_monthly_aum(start=start, end=end, category=category)
        if df.empty:
            logger.debug("MutualFund(%r): no AUM history found", self._query)
        return df

    def __repr__(self) -> str:
        return f"MutualFund({self._query!r})"


__all__ = ["MutualFund"]
