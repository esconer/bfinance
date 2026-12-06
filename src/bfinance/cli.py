"""Standalone pure-Python CLI for bfinance (MIT, argparse-based)."""

from __future__ import annotations

import argparse
import contextlib
import json
import math
import sys
from collections.abc import Iterator, Sequence
from datetime import date, datetime
from typing import Any

import pandas as pd


def _json_safe(value: Any) -> Any:
    """Convert pandas/numpy/datetime scalars into clean JSON-serializable Python values."""
    if value is None:
        return None
    if isinstance(value, (pd.Timestamp, datetime)):
        return value.strftime("%Y-%m-%d")
    if isinstance(value, date):
        return value.isoformat()
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if hasattr(value, "item") and callable(value.item):
        try:
            scalar = value.item()
            if isinstance(scalar, float) and not math.isfinite(scalar):
                return None
            return scalar
        except (TypeError, ValueError):
            pass
    try:
        if pd.isna(value):
            return None
    except (TypeError, ValueError):
        pass
    return value


def _df_to_records(df: pd.DataFrame) -> list[dict[str, Any]]:
    """Serialize a DataFrame (including non-RangeIndex) to a list of JSON-safe dicts."""
    if df is None or df.empty:
        return []
    frame = df.reset_index() if not isinstance(df.index, pd.RangeIndex) else df.copy()
    records: list[dict[str, Any]] = []
    for row in frame.to_dict(orient="records"):
        records.append({str(k): _json_safe(v) for k, v in row.items()})
    return records


def _format_kv_table(data: dict[str, Any]) -> str:
    """Format a flat key-value mapping as an aligned plain-text table."""
    if not data:
        return "(no data)"
    width = max(len(str(k)) for k in data)
    lines: list[str] = []
    for k, v in data.items():
        disp = "-" if v is None else str(v)
        lines.append(f"{k!s:<{width}}  {disp}")
    return "\n".join(lines)


@contextlib.contextmanager
def _scoped_lake_dir(lake_dir: str | None) -> Iterator[None]:
    """Temporarily point bfinance config at ``lake_dir`` when supplied via CLI flag."""
    if not lake_dir:
        yield
        return
    from bfinance.config import configure, get_config
    from bfinance.lake.client import reset_default_lake

    prev = get_config()
    configure(lake_dir=lake_dir, lake_url="")
    reset_default_lake()
    try:
        yield
    finally:
        configure(
            policy=prev.policy,
            lake_dir=prev.lake_dir,
            lake_url=prev.lake_url,
            token=prev.token,
            max_live_bhavcopy_days=prev.max_live_bhavcopy_days,
            prefer_lake=prev.prefer_lake,
            allow_unofficial=prev.allow_unofficial,
        )
        reset_default_lake()


def _cmd_quote(args: argparse.Namespace) -> int:
    from bfinance.ticker import Ticker

    with _scoped_lake_dir(args.lake_dir):
        ticker = Ticker(args.symbol, cache_ttl_hours=0)
        quote: dict[str, Any] = {
            "symbol": ticker.symbol,
            "ticker": ticker.ticker,
            "exchange": ticker.exchange,
            "last_price": None,
            "previous_close": None,
            "open": None,
            "day_high": None,
            "day_low": None,
            "year_high": None,
            "year_low": None,
            "market_cap": None,
            "currency": "INR",
        }
        try:
            fi = ticker.fast_info
            for field in (
                "last_price",
                "previous_close",
                "open",
                "day_high",
                "day_low",
                "year_high",
                "year_low",
                "market_cap",
                "currency",
            ):
                val = _json_safe(getattr(fi, field, None))
                if val is not None:
                    quote[field] = val
        except Exception as exc:  # noqa: BLE001
            print(f"Warning: fast_info unavailable for {args.symbol}: {exc}", file=sys.stderr)

        if quote["last_price"] is None:
            try:
                hist = ticker.history(period="5d")
                if hist is not None and not hist.empty and "Close" in hist.columns:
                    quote["last_price"] = _json_safe(hist["Close"].iloc[-1])
                    if len(hist) >= 2:
                        quote["previous_close"] = _json_safe(hist["Close"].iloc[-2])
            except Exception as exc:  # noqa: BLE001
                print(f"Warning: history fallback unavailable: {exc}", file=sys.stderr)

    if args.json:
        print(json.dumps(quote, indent=2, default=str))
    else:
        print(_format_kv_table(quote))
    return 0


def _cmd_history(args: argparse.Namespace) -> int:
    from bfinance.ticker import Ticker

    with _scoped_lake_dir(args.lake_dir):
        ticker = Ticker(args.symbol, cache_ttl_hours=0)
        if args.start or args.end:
            df = ticker.history(start=args.start, end=args.end)
        else:
            df = ticker.history(period=args.period or "1mo")

    records = _df_to_records(df)
    if args.json:
        print(json.dumps(records, indent=2, default=str))
        return 0

    if not records:
        print(f"No history data found for {args.symbol}.")
        return 0

    display_df = pd.DataFrame(records)
    print(display_df.to_string(index=False))
    return 0


def _cmd_mf(args: argparse.Namespace) -> int:
    from bfinance.lake.client import LakeClient
    from bfinance.mutual_fund import MutualFund

    owned_lake: LakeClient | None = None
    if args.lake_dir:
        owned_lake = LakeClient(lake_dir=args.lake_dir, lake_url="")

    try:
        mf = MutualFund(args.scheme, lake=owned_lake)
        show_ter = bool(args.ter)
        show_holdings = bool(args.holdings)
        show_default = not show_ter and not show_holdings

        payload: dict[str, Any] = {
            "scheme_code": mf.scheme_code,
            "isin": mf.isin,
        }
        if show_ter or show_default:
            payload["ter"] = mf.ter
        if show_holdings:
            payload["holdings"] = _df_to_records(mf.holdings(month=args.month))
        if show_default:
            nav = mf.nav_history(start=args.start, end=args.end)
            payload["nav_history"] = _df_to_records(nav.tail(10) if not nav.empty else nav)
    finally:
        if owned_lake is not None:
            owned_lake.close()

    if args.json:
        print(json.dumps(payload, indent=2, default=str))
        return 0

    print(_format_kv_table({"scheme_code": payload["scheme_code"], "isin": payload["isin"]}))
    if "ter" in payload:
        print("\nTER:")
        print(_format_kv_table(payload["ter"]))
    if "holdings" in payload:
        print("\nHoldings:")
        if payload["holdings"]:
            print(pd.DataFrame(payload["holdings"]).to_string(index=False))
        else:
            print("(no holdings)")
    if "nav_history" in payload:
        print("\nRecent NAV:")
        if payload["nav_history"]:
            print(pd.DataFrame(payload["nav_history"]).to_string(index=False))
        else:
            print("(no NAV history)")
    return 0


def _cmd_doctor(args: argparse.Namespace) -> int:
    from bfinance.lake.client import LakeClient, default_lake

    owned_lake: LakeClient | None = None
    if args.lake_dir:
        owned_lake = LakeClient(lake_dir=args.lake_dir, lake_url="")
        lake = owned_lake
    else:
        lake = default_lake()

    try:
        health = lake.health()
        tables: list[str] = []
        if lake.has_local:
            try:
                tables_df = lake.sql("SHOW TABLES")
                if not tables_df.empty:
                    tables = sorted(str(x) for x in tables_df.iloc[:, 0].tolist())
            except Exception:  # noqa: BLE001
                tables = []
        payload: dict[str, Any] = {
            **health,
            "tables": tables,
            "table_count": len(tables),
        }
    finally:
        if owned_lake is not None:
            owned_lake.close()

    if args.json:
        print(json.dumps(payload, indent=2, default=str))
        return 0

    summary = {k: v for k, v in payload.items() if k not in ("tables", "latest_dates")}
    print(_format_kv_table(summary))
    if payload["tables"]:
        print("\nRegistered DuckDB views:")
        for tbl in payload["tables"]:
            print(f"  - {tbl}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Construct the top-level bfinance CLI argument parser."""
    parser = argparse.ArgumentParser(
        prog="bfinance",
        description="Pure-Python CLI for Indian equities, mutual funds, and local Parquet Lake.",
    )
    sub = parser.add_subparsers(dest="command", required=True)

    # bfinance quote <SYMBOL>
    p_quote = sub.add_parser("quote", help="Show latest quote / price summary for a symbol.")
    p_quote.add_argument("symbol", help="NSE/BSE symbol (e.g. RELIANCE, TCS.NS, ^NSEI).")
    p_quote.add_argument("--lake-dir", default=None, help="Override local Parquet Lake directory.")
    p_quote.add_argument("--json", action="store_true", help="Output machine-readable JSON.")
    p_quote.set_defaults(func=_cmd_quote)

    # bfinance history <SYMBOL>
    p_hist = sub.add_parser("history", help="Show OHLCV price history for a symbol.")
    p_hist.add_argument("symbol", help="NSE/BSE symbol (e.g. RELIANCE, INFY.NS).")
    p_hist.add_argument("--start", default=None, help="Start date (YYYY-MM-DD).")
    p_hist.add_argument("--end", default=None, help="End date (YYYY-MM-DD).")
    p_hist.add_argument("--period", default=None, help="Relative period (e.g. 5d, 1mo, 1y).")
    p_hist.add_argument("--lake-dir", default=None, help="Override local Parquet Lake directory.")
    p_hist.add_argument("--json", action="store_true", help="Output machine-readable JSON.")
    p_hist.set_defaults(func=_cmd_history)

    # bfinance mf <SCHEME_OR_ISIN>
    p_mf = sub.add_parser("mf", help="Inspect AMFI mutual fund TER, holdings, or NAV history.")
    p_mf.add_argument("scheme", help="AMFI scheme code or ISIN (e.g. 119550 or INF846K01DP8).")
    p_mf.add_argument("--holdings", action="store_true", help="Include portfolio holdings.")
    p_mf.add_argument("--ter", action="store_true", help="Include TER metadata.")
    p_mf.add_argument("--month", default=None, help="Holdings month (YYYYMM or YYYY-MM).")
    p_mf.add_argument("--start", default=None, help="NAV history start date (YYYY-MM-DD).")
    p_mf.add_argument("--end", default=None, help="NAV history end date (YYYY-MM-DD).")
    p_mf.add_argument("--lake-dir", default=None, help="Override local Parquet Lake directory.")
    p_mf.add_argument("--json", action="store_true", help="Output machine-readable JSON.")
    p_mf.set_defaults(func=_cmd_mf)

    # bfinance doctor
    p_doc = sub.add_parser("doctor", help="Inspect LakeClient health and registered DuckDB views.")
    p_doc.add_argument("--lake-dir", default=None, help="Path to local Parquet Lake directory.")
    p_doc.add_argument("--json", action="store_true", help="Output machine-readable JSON.")
    p_doc.set_defaults(func=_cmd_doctor)

    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Entry point for the ``bfinance`` console script."""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        return int(args.func(args))
    except Exception as exc:  # noqa: BLE001
        print(f"Error: {exc}", file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
