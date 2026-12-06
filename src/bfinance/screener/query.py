"""
Composable ``yfinance``-style :class:`EquityQuery` screener for local DuckDB lake
tables and in-memory DataFrames.

All SQL compilation is strictly parameterized (``?`` placeholders) with identifier
allowlist validation to prevent SQL injection.
"""

from __future__ import annotations

import logging
import math
import numbers
import re
from collections.abc import Collection, Sequence
from typing import Any

import pandas as pd

logger = logging.getLogger(__name__)

_LOGICAL_OPS = frozenset({"and", "or"})
_COMPARISON_OPS: dict[str, str] = {
    "eq": "=",
    "gt": ">",
    "gte": ">=",
    "lt": "<",
    "lte": "<=",
}
_ALL_OPS = _LOGICAL_OPS | frozenset(_COMPARISON_OPS) | frozenset({"btwn", "is-in"})

# Strict column identifier pattern: letters, digits, underscore, and '%' (e.g. ROCE_%, DivYield_%).
# Explicitly rejects spaces, quotes, semicolons, parentheses, dashes, and SQL comment tokens.
_VALID_FIELD_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_%]{0,127}$")

# Friendly table aliases mapped to registered LakeClient DuckDB views.
_ALLOWED_TABLES: dict[str, str] = {
    "screener": "screener",
    "fundamentals": "financials",
    "financials": "financials",
    "prices": "equities_nse",
    "equities_nse": "equities_nse",
    "equities_bse": "equities_bse",
    "universe": "security_master",
    "security_master": "security_master",
    "market_universe": "market_universe",
    "all_indices": "all_indices",
}


def _validate_field(field: Any, *, allowed_fields: Collection[str] | None = None) -> str:
    if not isinstance(field, str) or not _VALID_FIELD_RE.match(field):
        raise ValueError(
            f"Invalid screener field name {field!r}: must match {_VALID_FIELD_RE.pattern!r}."
        )
    if allowed_fields is not None and field not in allowed_fields:
        raise ValueError(f"Field {field!r} is not in allowed fields.")
    return field


def _quote_ident(name: str) -> str:
    # _validate_field already forbids double quotes, but escape defensively anyway.
    return '"' + name.replace('"', '""') + '"'


class EquityQuery:
    """Composable boolean query AST matching ``yfinance.EquityQuery``.

    Supported operators:
        - Logical: ``"and"``, ``"or"`` (operands: list of :class:`EquityQuery`)
        - Comparison: ``"eq"``, ``"gt"``, ``"gte"``, ``"lt"``, ``"lte"`` (operands: ``[field, value]``)
        - Range: ``"btwn"`` (operands: ``[field, low, high]``, inclusive)
        - Membership: ``"is-in"`` (operands: ``[field, v1, v2, ...]`` or ``[field, [v1, v2, ...]]``)
    """

    def __init__(self, operator: str, operands: Sequence[Any]) -> None:
        if not isinstance(operator, str):
            raise TypeError(f"Operator must be a string, got {type(operator).__name__}.")
        op = operator.strip().lower()
        if op not in _ALL_OPS:
            raise ValueError(
                f"Unsupported operator {operator!r}. Supported: {sorted(_ALL_OPS)}."
            )
        if not isinstance(operands, Sequence) or isinstance(operands, (str, bytes)):
            raise TypeError("Operands must be a non-string sequence.")

        ops_list = list(operands)
        if op in _LOGICAL_OPS:
            if not ops_list:
                raise ValueError(f"Logical operator {op!r} requires at least one operand.")
            for child in ops_list:
                if not isinstance(child, EquityQuery):
                    raise TypeError(
                        f"Logical operator {op!r} operands must be EquityQuery instances, "
                        f"got {type(child).__name__}."
                    )
            self.operator = op
            self.operands: list[Any] = ops_list
            return

        if op in _COMPARISON_OPS:
            if len(ops_list) != 2:
                raise ValueError(
                    f"Operator {op!r} requires exactly 2 operands [field, value], got {len(ops_list)}."
                )
            field = _validate_field(ops_list[0])
            self.operator = op
            self.operands = [field, ops_list[1]]
            return

        if op == "btwn":
            if len(ops_list) != 3:
                raise ValueError(
                    f"Operator 'btwn' requires exactly 3 operands [field, low, high], got {len(ops_list)}."
                )
            field = _validate_field(ops_list[0])
            self.operator = op
            self.operands = [field, ops_list[1], ops_list[2]]
            return

        # op == "is-in"
        if len(ops_list) < 2:
            raise ValueError("Operator 'is-in' requires [field, val1, ...] with at least one value.")
        field = _validate_field(ops_list[0])
        if len(ops_list) == 2 and isinstance(ops_list[1], (list, tuple, set, frozenset)):
            values = list(ops_list[1])
        else:
            values = ops_list[1:]
        if not values:
            raise ValueError("Operator 'is-in' requires at least one membership value.")
        self.operator = op
        self.operands = [field, *values]

    def __repr__(self) -> str:
        return f"EquityQuery({self.operator!r}, {self.operands!r})"

    def to_dict(self) -> dict[str, Any]:
        """Serialize query tree to a JSON-compatible dictionary."""
        if self.operator in _LOGICAL_OPS:
            return {
                "operator": self.operator,
                "operands": [child.to_dict() for child in self.operands],
            }
        return {"operator": self.operator, "operands": list(self.operands)}

    def to_sql(
        self,
        *,
        allowed_fields: Collection[str] | None = None,
    ) -> tuple[str, list[Any]]:
        """Compile this query into a parameterized DuckDB SQL ``WHERE`` clause and bind params.

        Returns:
            ``(sql_fragment, params)`` where every literal value is bound via ``?``.
        """
        if self.operator in _LOGICAL_OPS:
            joiner = " AND " if self.operator == "and" else " OR "
            clauses: list[str] = []
            params: list[Any] = []
            for child in self.operands:
                c_sql, c_params = child.to_sql(allowed_fields=allowed_fields)
                clauses.append(c_sql)
                params.extend(c_params)
            return f"({joiner.join(clauses)})", params

        field = _validate_field(self.operands[0], allowed_fields=allowed_fields)
        q_col = _quote_ident(field)

        if self.operator in _COMPARISON_OPS:
            sql_op = _COMPARISON_OPS[self.operator]
            return f"{q_col} {sql_op} ?", [self.operands[1]]

        if self.operator == "btwn":
            return f"{q_col} BETWEEN ? AND ?", [self.operands[1], self.operands[2]]

        # "is-in"
        values = self.operands[1:]
        placeholders = ", ".join(["?"] * len(values))
        return f"{q_col} IN ({placeholders})", list(values)

    def evaluate_df(self, df: pd.DataFrame) -> pd.Series:
        """Evaluate this query against an in-memory DataFrame, returning a boolean mask."""
        if self.operator in _LOGICAL_OPS:
            masks = [child.evaluate_df(df) for child in self.operands]
            acc = masks[0]
            for m in masks[1:]:
                acc = (acc & m) if self.operator == "and" else (acc | m)
            return acc

        field = self.operands[0]
        col_name = _resolve_df_column(df, field)
        series = df[col_name]

        if self.operator == "eq":
            val = self.operands[1]
            if _is_null_operand(val):
                return _false_mask(df)
            norm_s, norm_val = _normalize_for_temporal_match(series, val)
            return (norm_s.notna() & norm_s.eq(norm_val)).fillna(False).astype(bool)
        if self.operator in ("gt", "gte", "lt", "lte"):
            return _compare_series(series, self.operands[1], self.operator)
        if self.operator == "btwn":
            lo, hi = self.operands[1], self.operands[2]
            if _is_null_operand(lo) or _is_null_operand(hi):
                return _false_mask(df)
            return _compare_series(series, lo, "gte") & _compare_series(series, hi, "lte")

        # "is-in" (SQL 3-valued logic: NULL never matches IN (...))
        valid_vals = [v for v in self.operands[1:] if not _is_null_operand(v)]
        if not valid_vals:
            return _false_mask(df)
        norm_s, norm_vals = _normalize_for_temporal_isin(series, valid_vals)
        return (norm_s.notna() & norm_s.isin(norm_vals)).fillna(False).astype(bool)


def _is_null_operand(val: Any) -> bool:
    return val is None or (isinstance(val, float) and math.isnan(val))


def _is_numeric_operand(val: Any) -> bool:
    return not isinstance(val, bool) and isinstance(val, numbers.Real)


def _false_mask(df: pd.DataFrame) -> pd.Series:
    return pd.Series(False, index=df.index, dtype=bool)


def _align_timestamp_tz(ts: pd.Timestamp, target_tz: Any) -> pd.Timestamp:
    if target_tz is not None:
        return ts.tz_localize(target_tz) if ts.tzinfo is None else ts.tz_convert(target_tz)
    return ts.tz_localize(None) if ts.tzinfo is not None else ts


def _has_temporal_objects(series: pd.Series) -> bool:
    return series.dtype == object and series.dropna().map(lambda v: hasattr(v, "isoformat")).any()


def _normalize_for_temporal_match(series: pd.Series, val: Any) -> tuple[pd.Series, Any]:
    if pd.api.types.is_datetime64_any_dtype(series) and isinstance(val, (str, pd.Timestamp)) or (
        pd.api.types.is_datetime64_any_dtype(series) and hasattr(val, "isoformat")
    ):
        ts = pd.to_datetime(val, errors="coerce")
        if pd.isna(ts):
            return series, val
        return series, _align_timestamp_tz(pd.Timestamp(ts), getattr(series.dt, "tz", None))
    if isinstance(val, str) and _has_temporal_objects(series):
        norm = series.map(
            lambda v: v.isoformat()[:10] if hasattr(v, "isoformat") else (None if pd.isna(v) else str(v))
        )
        return norm, val
    return series, val


def _normalize_for_temporal_isin(series: pd.Series, values: list[Any]) -> tuple[pd.Series, list[Any]]:
    if pd.api.types.is_datetime64_any_dtype(series):
        tz = getattr(series.dt, "tz", None)
        out_vals: list[Any] = []
        for v in values:
            if isinstance(v, (str, pd.Timestamp)) or hasattr(v, "isoformat"):
                ts = pd.to_datetime(v, errors="coerce")
                out_vals.append(_align_timestamp_tz(pd.Timestamp(ts), tz) if pd.notna(ts) else v)
            else:
                out_vals.append(v)
        return series, out_vals
    if any(isinstance(v, str) for v in values) and _has_temporal_objects(series):
        norm = series.map(
            lambda v: v.isoformat()[:10] if hasattr(v, "isoformat") else (None if pd.isna(v) else str(v))
        )
        out_vals = [v.isoformat()[:10] if hasattr(v, "isoformat") else v for v in values]
        return norm, out_vals
    return series, values


def _compare_series(series: pd.Series, val: Any, op: str) -> pd.Series:
    if _is_null_operand(val):
        return pd.Series(False, index=series.index, dtype=bool)
    if _is_numeric_operand(val):
        lhs = pd.to_numeric(series, errors="coerce")
        if op == "gt":
            res = lhs > val
        elif op == "gte":
            res = lhs >= val
        elif op == "lt":
            res = lhs < val
        else:
            res = lhs <= val
        return res.fillna(False).astype(bool)

    not_null = series.notna()
    if not not_null.any():
        return pd.Series(False, index=series.index, dtype=bool)
    sub = series.loc[not_null]
    cmp_val = val
    if pd.api.types.is_datetime64_any_dtype(sub) and (isinstance(val, str) or hasattr(val, "isoformat")):
        parsed = pd.Timestamp(val)
        cmp_val = _align_timestamp_tz(parsed, getattr(sub.dt, "tz", None))
    elif isinstance(val, str) and not pd.api.types.is_string_dtype(sub) and sub.dtype == object:
        sub = sub.map(lambda v: v.isoformat()[:10] if hasattr(v, "isoformat") else str(v))
    if op == "gt":
        res = sub > cmp_val
    elif op == "gte":
        res = sub >= cmp_val
    elif op == "lt":
        res = sub < cmp_val
    else:
        res = sub <= cmp_val
    out = pd.Series(False, index=series.index, dtype=bool)
    out.loc[not_null] = res.fillna(False).astype(bool)
    return out


def _resolve_df_column(df: pd.DataFrame, field: str) -> str:
    if field in df.columns:
        return field
    lower_map = {str(c).lower(): str(c) for c in df.columns}
    hit = lower_map.get(field.lower())
    if hit is not None:
        return hit
    raise KeyError(f"Unknown field {field!r}; available columns: {list(df.columns)}")


def _apply_df_postprocess(
    df: pd.DataFrame,
    *,
    sort_by: str | None,
    ascending: bool,
    limit: int | None,
    offset: int,
) -> pd.DataFrame:
    out = df
    if sort_by is not None:
        col = _resolve_df_column(out, sort_by)
        out = out.sort_values(col, ascending=ascending, na_position="last", kind="stable")
    if offset > 0:
        out = out.iloc[offset:]
    if limit is not None:
        out = out.iloc[:limit]
    return out.reset_index(drop=True)


def screen(
    query: EquityQuery,
    *,
    table: str = "screener",
    lake: Any | None = None,
    df: pd.DataFrame | None = None,
    sort_by: str | None = None,
    ascending: bool = False,
    limit: int | None = None,
    offset: int = 0,
) -> pd.DataFrame:
    """Execute a composable :class:`EquityQuery` against the local Lake (DuckDB) or a DataFrame.

    Args:
        query: Composable :class:`EquityQuery` filter tree.
        table: Target Lake table/view alias (``"screener"``, ``"fundamentals"``,
            ``"prices"``, ``"universe"``, ``"financials"``, ``"equities_nse"``,
            ``"equities_bse"``, ``"security_master"``, ``"market_universe"``, ``"all_indices"``).
        lake: Optional :class:`~bfinance.lake.client.LakeClient` instance (defaults to ``default_lake()``).
        df: Optional in-memory DataFrame to filter directly instead of querying DuckDB.
        sort_by: Optional validated column name to sort results by.
        ascending: Sort direction when ``sort_by`` is set (default descending).
        limit: Maximum number of rows to return.
        offset: Number of leading rows to skip.
    """
    if not isinstance(query, EquityQuery):
        raise TypeError(f"query must be an EquityQuery, got {type(query).__name__}.")
    if sort_by is not None:
        _validate_field(sort_by)
    if limit is not None and (not isinstance(limit, int) or isinstance(limit, bool) or limit < 0):
        raise ValueError(f"limit must be a non-negative integer, got {limit!r}.")
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise ValueError(f"offset must be a non-negative integer, got {offset!r}.")

    if df is not None:
        mask = query.evaluate_df(df)
        filtered = df.loc[mask].copy()
        out = _apply_df_postprocess(
            filtered, sort_by=sort_by, ascending=ascending, limit=limit, offset=offset
        )
        out.attrs["bfinance_provenance"] = "bfinance_screener_dataframe"
        return out

    table_key = str(table).strip().lower()
    if table_key not in _ALLOWED_TABLES:
        raise ValueError(
            f"Unsupported table {table!r}. Allowed tables: {sorted(_ALLOWED_TABLES)}."
        )
    resolved_view = _ALLOWED_TABLES[table_key]

    if lake is None:
        from bfinance.lake.client import default_lake

        lake = default_lake()

    where_sql, params = query.to_sql()
    sql_parts = [f'SELECT * FROM "{resolved_view}" WHERE {where_sql}']
    if sort_by is not None:
        direction = "ASC" if ascending else "DESC"
        sql_parts.append(f"ORDER BY {_quote_ident(sort_by)} {direction} NULLS LAST")
    if limit is not None:
        sql_parts.append(f"LIMIT {int(limit)}")
    if offset > 0:
        sql_parts.append(f"OFFSET {int(offset)}")
    full_sql = " ".join(sql_parts)

    if getattr(lake, "has_local", False):
        try:
            res = lake.sql(full_sql, params=params)
            res.attrs["bfinance_provenance"] = "bfinance_lake_equity_query"
            return res
        except Exception as exc:
            if type(exc).__name__ == "BinderException":
                raise
            logger.debug("EquityQuery DuckDB query on %r failed (%s); trying DataFrame fallback", resolved_view, exc)

    # Graceful DataFrame fallback (e.g. remote lake or unregistered view)
    fallback_df: pd.DataFrame | None = None
    if resolved_view == "screener" and hasattr(lake, "screener"):
        try:
            fallback_df = lake.screener()
        except Exception:  # noqa: BLE001
            fallback_df = None
    if fallback_df is None or fallback_df.empty:
        out = pd.DataFrame()
        out.attrs["bfinance_provenance"] = "bfinance_lake_equity_query"
        return out

    mask = query.evaluate_df(fallback_df)
    out = _apply_df_postprocess(
        fallback_df.loc[mask].copy(),
        sort_by=sort_by,
        ascending=ascending,
        limit=limit,
        offset=offset,
    )
    out.attrs["bfinance_provenance"] = "bfinance_lake_equity_query"
    return out


__all__ = ["EquityQuery", "screen"]
