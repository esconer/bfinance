"""
Indian equity microstructure, liquidity risk, delivery anomaly detection, and AI context builder.

Designed for local EOD portfolio risk management (finengine) over Lake / OHLCV DataFrames:
- Zero network calls in pure analytics functions.
- Strict honesty contract: missing inputs return None + explicit omission reasons, never 0.0.
"""

from __future__ import annotations

import datetime
import math
from typing import Any, Dict, List, Mapping, Optional, Sequence

import numpy as np
import pandas as pd

_CRORE = 1e7

# Probed OHLCV / Lake column labels kept as named constants (AST literal-probe hygiene).
_COL_CLOSE = ("Close", "Adj Close", "close")
_COL_VOLUME = ("Volume", "volume")
_COL_TURNOVER = ("TurnoverValue", "Turnover", "turnover_value")
_COL_DELIVERY = ("DeliverableQty", "DeliveryQty", "deliverable_qty")
_COL_DELIVERY_PCT = ("DeliveryPct", "Delivery_Pct", "delivery_pct")


def _find_col(df: Any, candidates: Sequence[str]) -> Optional[str]:
    if not isinstance(df, pd.DataFrame) or df.empty:
        return None
    lookup = {str(c).lower(): str(c) for c in df.columns}
    for cand in candidates:
        hit = lookup.get(cand.lower())
        if hit is not None:
            return hit
    return None


def _turnover_inr(df: pd.DataFrame) -> Optional[pd.Series]:
    """Session traded value in INR from TurnoverValue (preferred) or Close * Volume."""
    tv_col = _find_col(df, _COL_TURNOVER)
    if tv_col is not None:
        tv = pd.to_numeric(df[tv_col], errors="coerce")
        if tv.notna().any():
            return tv
    c_col = _find_col(df, _COL_CLOSE)
    v_col = _find_col(df, _COL_VOLUME)
    if c_col is not None and v_col is not None:
        close = pd.to_numeric(df[c_col], errors="coerce")
        vol = pd.to_numeric(df[v_col], errors="coerce")
        return close * vol
    return None


def _clean_json(obj: Any) -> Any:
    """Recursively convert NaN/Inf/NaT/NA/Timestamp/date/numpy scalars to strict JSON-safe Python types."""
    if obj is None or obj is pd.NaT or obj is pd.NA:
        return None
    if isinstance(obj, dict):
        return {str(k): _clean_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_clean_json(v) for v in obj]
    if isinstance(obj, (bool, np.bool_)):
        return bool(obj)
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, (np.floating,)):
        val = float(obj)
        return val if math.isfinite(val) else None
    if isinstance(obj, (np.integer,)):
        return int(obj)
    if isinstance(obj, pd.Timestamp):
        return obj.date().isoformat()
    if isinstance(obj, (datetime.datetime, datetime.date)):
        return obj.isoformat()
    try:
        if pd.isna(obj):
            return None
    except (TypeError, ValueError):
        pass
    return obj


def compute_amihud_illiquidity(
    df: pd.DataFrame,
    *,
    window: int = 60,
    min_obs: int = 20,
) -> Dict[str, Any]:
    """
    Compute Amihud (2002) illiquidity ratio over the trailing ``window`` trading sessions:
        ILLIQ = mean(|r_t| / Turnover_Cr_t)   (units: absolute return per Rs 1 Cr traded)

    Returns ``amihud_per_cr=None`` + ``omitted_reason`` when fewer than ``min_obs`` valid
    positive-turnover sessions exist. Never substitutes 0.0.
    """
    if window < 2 or min_obs < 1:
        raise ValueError("window must be >= 2 and min_obs >= 1")
    result: Dict[str, Any] = {
        "amihud_per_cr": None,
        "amihud_bps_per_cr": None,
        "median_daily_turnover_cr": None,
        "observations": 0,
        "window": window,
        "omitted_reason": None,
    }
    c_col = _find_col(df, _COL_CLOSE)
    if c_col is None:
        result["omitted_reason"] = "missing Close column"
        return result
    tv_inr = _turnover_inr(df)
    if tv_inr is None:
        result["omitted_reason"] = "missing TurnoverValue and Volume columns"
        return result

    tail = df.sort_index().tail(window + 1)
    close = pd.to_numeric(tail[c_col], errors="coerce")
    ret = close.pct_change().abs()
    tail_tv_inr = _turnover_inr(tail)
    if tail_tv_inr is None:
        result["omitted_reason"] = "missing TurnoverValue and Volume columns"
        return result
    tv_cr = tail_tv_inr / _CRORE
    valid = ret.notna() & tv_cr.notna() & (tv_cr > 0.0) & np.isfinite(ret)
    n_valid = int(valid.sum())
    result["observations"] = n_valid
    if n_valid < min_obs:
        result["omitted_reason"] = f"insufficient valid positive-turnover sessions ({n_valid} < {min_obs})"
        return result

    illiq = float((ret[valid] / tv_cr[valid]).mean())
    med_tv = float(tv_cr[valid].median())
    result["amihud_per_cr"] = round(illiq, 8)
    result["amihud_bps_per_cr"] = round(illiq * 10_000.0, 4)
    result["median_daily_turnover_cr"] = round(med_tv, 4)
    return result


def compute_days_to_liquidate(
    position_value_inr: float,
    df: pd.DataFrame,
    *,
    participation_rate: float = 0.10,
    window: int = 20,
    min_obs: Optional[int] = None,
) -> Dict[str, Any]:
    """
    Compute Days-To-Liquidate (DTL) from trailing median daily traded value (ADV):
        DTL = position_value_inr / (ADV_inr * participation_rate)

    Uses median (not mean) ADV so a single block-deal spike never masks structural illiquidity.
    Returns ``days_to_liquidate=None`` when ADV is unmeasured or zero.
    """
    if (
        isinstance(position_value_inr, bool)
        or not math.isfinite(float(position_value_inr))
        or position_value_inr < 0
    ):
        raise ValueError(f"position_value_inr must be finite and non-negative, got {position_value_inr!r}")
    if (
        isinstance(participation_rate, bool)
        or not math.isfinite(float(participation_rate))
        or not (0.0 < participation_rate <= 1.0)
    ):
        raise ValueError(f"participation_rate must be finite and in (0, 1], got {participation_rate!r}")
    if isinstance(window, bool) or window < 1:
        raise ValueError(f"window must be >= 1, got {window!r}")
    req_obs = min_obs if min_obs is not None else min(window, max(5, window // 2))

    out: Dict[str, Any] = {
        "position_value_inr": float(position_value_inr),
        "adv_inr": None,
        "adv_cr": None,
        "participation_rate": float(participation_rate),
        "days_to_liquidate": None,
        "liquidity_tier": None,
        "observations": 0,
        "omitted_reason": None,
    }
    tv_inr = _turnover_inr(df)
    if tv_inr is None:
        out["omitted_reason"] = "missing TurnoverValue and Close/Volume columns"
        return out

    tail_tv = tv_inr.sort_index().tail(window)
    valid = tail_tv.dropna()
    valid = valid[valid > 0.0]
    out["observations"] = int(len(valid))
    if len(valid) < req_obs:
        out["omitted_reason"] = f"insufficient positive-turnover sessions ({len(valid)} < {req_obs})"
        return out

    adv = float(valid.median())
    daily_cap = adv * participation_rate
    dtl = float(position_value_inr / daily_cap) if daily_cap > 0 else None
    out["adv_inr"] = round(adv, 2)
    out["adv_cr"] = round(adv / _CRORE, 4)
    if dtl is not None:
        out["days_to_liquidate"] = round(dtl, 4)
        if dtl <= 1.0:
            out["liquidity_tier"] = "liquid"
        elif dtl <= 5.0:
            out["liquidity_tier"] = "moderate"
        elif dtl <= 15.0:
            out["liquidity_tier"] = "illiquid"
        else:
            out["liquidity_tier"] = "severe"
    return out


def compute_delivery_anomalies_from_frames(
    frames_by_symbol: Mapping[str, pd.DataFrame],
    *,
    window: int = 20,
    z_threshold: float = 2.0,
    min_obs: int = 10,
) -> pd.DataFrame:
    """
    Detect delivery-percentage spikes/drops across a dict of symbol OHLCV+Delivery frames.

    Strictly skips symbols without DeliverableQty/DeliveryPct or with zero variance, recording
    skipped symbols in ``df.attrs['bfinance_skipped_symbols']`` instead of inventing 0% delivery.
    """
    if window < 2:
        raise ValueError("window must be >= 2")

    rows: List[Dict[str, Any]] = []
    skipped: Dict[str, str] = {}
    for sym, frame in frames_by_symbol.items():
        if not isinstance(frame, pd.DataFrame) or frame.empty:
            skipped[sym] = "empty frame"
            continue
        df = frame.sort_index()
        dp_col = _find_col(df, _COL_DELIVERY_PCT)
        if dp_col is not None:
            deliv_pct = pd.to_numeric(df[dp_col], errors="coerce")
        else:
            dq_col = _find_col(df, _COL_DELIVERY)
            v_col = _find_col(df, _COL_VOLUME)
            if dq_col is None or v_col is None:
                skipped[sym] = "missing DeliverableQty/DeliveryPct or Volume"
                continue
            dq = pd.to_numeric(df[dq_col], errors="coerce")
            vol = pd.to_numeric(df[v_col], errors="coerce")
            deliv_pct = (dq / vol.where(vol > 0)) * 100.0

        valid = deliv_pct.dropna()
        valid = valid[(valid >= 0.0) & (valid <= 100.0)]
        if len(valid) < min_obs + 1:
            skipped[sym] = f"insufficient delivery history ({len(valid)} < {min_obs + 1})"
            continue

        latest_date = valid.index[-1]
        latest_pct = float(valid.iloc[-1])
        hist_window = valid.iloc[-(window + 1) : -1]
        mean_pct = float(hist_window.mean())
        std_pct = float(hist_window.std(ddof=1))
        if not math.isfinite(std_pct) or std_pct <= 1e-9:
            skipped[sym] = "zero delivery-pct variance in baseline window"
            continue

        z_score = (latest_pct - mean_pct) / std_pct
        c_col = _find_col(df, _COL_CLOSE)
        ret_1d: Optional[float] = None
        if c_col is not None and len(df) >= 2:
            closes = pd.to_numeric(df[c_col], errors="coerce").dropna()
            if len(closes) >= 2 and closes.iloc[-2] > 0:
                ret_1d = round(float((closes.iloc[-1] / closes.iloc[-2] - 1.0) * 100.0), 4)

        if abs(z_score) >= z_threshold:
            rows.append(
                {
                    "Symbol": str(sym).upper(),
                    "Date": latest_date,
                    "DeliveryPct": round(latest_pct, 2),
                    "BaselineMeanPct": round(mean_pct, 2),
                    "BaselineStdPct": round(std_pct, 2),
                    "ZScore": round(float(z_score), 3),
                    "Direction": "accumulation_spike" if z_score > 0 else "delivery_drop",
                    "Return1D_%": ret_1d,
                }
            )

    cols = [
        "Symbol", "Date", "DeliveryPct", "BaselineMeanPct",
        "BaselineStdPct", "ZScore", "Direction", "Return1D_%",
    ]
    out = pd.DataFrame(rows, columns=cols)
    if not out.empty:
        out = out.assign(_abs_z=out["ZScore"].abs()).sort_values("_abs_z", ascending=False).drop(columns=["_abs_z"]).reset_index(drop=True)
    out.attrs["bfinance_provenance"] = "bfinance_analytics_delivery"
    out.attrs["bfinance_skipped_symbols"] = skipped
    out.attrs["bfinance_z_threshold"] = float(z_threshold)
    out.attrs["bfinance_window"] = int(window)
    return out


def compute_portfolio_liquidity_limits(
    holdings_inr: Mapping[str, float],
    frames_by_symbol: Mapping[str, pd.DataFrame],
    *,
    participation_rate: float = 0.10,
    max_days: float = 5.0,
    window: int = 20,
) -> Dict[str, Any]:
    """
    Portfolio-level liquidity stress & position-sizing limit report.

    Computes per-holding DTL, maximum safe INR position size for ``max_days`` at
    ``participation_rate``, breach flags, and value-weighted portfolio DTL over measured holdings
    only (unmeasured symbols are listed explicitly in ``unmeasured_symbols`` and never assumed liquid).
    """
    if (
        isinstance(max_days, bool)
        or not math.isfinite(float(max_days))
        or max_days <= 0
    ):
        raise ValueError(f"max_days must be finite and positive, got {max_days!r}")
    if (
        isinstance(participation_rate, bool)
        or not math.isfinite(float(participation_rate))
        or not (0.0 < participation_rate <= 1.0)
    ):
        raise ValueError(f"participation_rate must be finite and in (0, 1], got {participation_rate!r}")
    if isinstance(window, bool) or window < 1:
        raise ValueError(f"window must be >= 1, got {window!r}")
    for raw_sym, val in holdings_inr.items():
        if isinstance(val, bool) or not math.isfinite(float(val)):
            raise ValueError(f"holdings_inr[{raw_sym!r}] must be finite, got {val!r}")

    positions: List[Dict[str, Any]] = []
    unmeasured: Dict[str, str] = {}
    total_portfolio_inr = sum(max(0.0, float(v)) for v in holdings_inr.values())
    measured_inr = 0.0
    weighted_dtl_num = 0.0
    liq_1d_inr = 0.0
    liq_5d_inr = 0.0
    liq_10d_inr = 0.0
    breaches: List[str] = []

    for raw_sym, val in holdings_inr.items():
        sym = str(raw_sym).upper()
        pos_val = max(0.0, float(val))
        frame = frames_by_symbol.get(raw_sym)
        if frame is None:
            frame = frames_by_symbol.get(sym)
        if frame is None:
            unmeasured[sym] = "no OHLCV frame supplied"
            positions.append(
                {
                    "symbol": sym,
                    "position_value_inr": pos_val,
                    "adv_cr": None,
                    "days_to_liquidate": None,
                    "liquidity_tier": None,
                    "max_safe_position_inr": None,
                    "excess_inr": None,
                    "breach": None,
                    "omitted_reason": "no OHLCV frame supplied",
                }
            )
            continue

        dtl_res = compute_days_to_liquidate(
            pos_val, frame, participation_rate=participation_rate, window=window
        )
        dtl = dtl_res["days_to_liquidate"]
        adv_inr = dtl_res["adv_inr"]
        if dtl is None or adv_inr is None:
            reason = dtl_res["omitted_reason"] or "ADV unavailable"
            unmeasured[sym] = reason
            positions.append(
                {
                    "symbol": sym,
                    "position_value_inr": pos_val,
                    "adv_cr": None,
                    "days_to_liquidate": None,
                    "liquidity_tier": None,
                    "max_safe_position_inr": None,
                    "excess_inr": None,
                    "breach": None,
                    "omitted_reason": reason,
                }
            )
            continue

        daily_cap = adv_inr * participation_rate
        max_safe = daily_cap * max_days
        is_breach = dtl > max_days
        if is_breach:
            breaches.append(sym)
        measured_inr += pos_val
        weighted_dtl_num += pos_val * dtl
        liq_1d_inr += min(pos_val, daily_cap * 1.0)
        liq_5d_inr += min(pos_val, daily_cap * 5.0)
        liq_10d_inr += min(pos_val, daily_cap * 10.0)
        positions.append(
            {
                "symbol": sym,
                "position_value_inr": round(pos_val, 2),
                "adv_cr": dtl_res["adv_cr"],
                "days_to_liquidate": dtl,
                "liquidity_tier": dtl_res["liquidity_tier"],
                "max_safe_position_inr": round(max_safe, 2),
                "excess_inr": round(max(0.0, pos_val - max_safe), 2),
                "breach": is_breach,
                "omitted_reason": None,
            }
        )

    weighted_dtl = round(weighted_dtl_num / measured_inr, 4) if measured_inr > 0 else None
    denom = measured_inr if measured_inr > 0 else None
    return {
        "total_portfolio_inr": round(total_portfolio_inr, 2),
        "measured_portfolio_inr": round(measured_inr, 2),
        "coverage_pct": round((measured_inr / total_portfolio_inr) * 100.0, 2) if total_portfolio_inr > 0 else None,
        "weighted_days_to_liquidate": weighted_dtl,
        "liquidatable_1d_pct": round((liq_1d_inr / denom) * 100.0, 2) if denom else None,
        "liquidatable_5d_pct": round((liq_5d_inr / denom) * 100.0, 2) if denom else None,
        "liquidatable_10d_pct": round((liq_10d_inr / denom) * 100.0, 2) if denom else None,
        "participation_rate": float(participation_rate),
        "max_days_limit": float(max_days),
        "breach_symbols": breaches,
        "unmeasured_symbols": unmeasured,
        "positions": positions,
    }


def build_ai_context_india(
    symbol: str,
    *,
    lake: Optional[Any] = None,
    position_value_inr: Optional[float] = None,
    as_of: Optional[Any] = None,
    include_live_qualitative: bool = False,
) -> Dict[str, Any]:
    """
    Build a strict-JSON, token-dense Indian equity dossier for AI/LLM agents from Lake data
    (prices, microstructure, Ind-AS XBRL fundamentals, shareholding & pledge, insider PIT,
    corporate actions), with optional lazy Screener qualitative enrichment.
    """
    from bfinance.lake.client import default_lake

    client = lake if lake is not None else default_lake()
    ident = client.resolve(symbol)
    omitted: List[str] = []

    hist = client.history(ident.symbol, end=as_of, mode="total_return")
    price_summary: Dict[str, Any] = {}
    micro: Dict[str, Any] = {}
    if hist is not None and not hist.empty:
        c_col = _find_col(hist, _COL_CLOSE)
        if c_col is not None:
            closes = pd.to_numeric(hist[c_col], errors="coerce").dropna()
            if not closes.empty:
                last_p = float(closes.iloc[-1])
                last_idx = closes.index[-1]
                if last_idx is None or last_idx is pd.NaT:
                    price_summary["as_of_date"] = None
                elif isinstance(last_idx, (pd.Timestamp, datetime.datetime)):
                    price_summary["as_of_date"] = last_idx.date().isoformat()
                elif isinstance(last_idx, datetime.date):
                    price_summary["as_of_date"] = last_idx.isoformat()
                else:
                    price_summary["as_of_date"] = str(last_idx)
                price_summary["last_close"] = round(last_p, 2)
                for label, lookback in (("return_1m_pct", 21), ("return_3m_pct", 63), ("return_1y_pct", 252)):
                    if len(closes) > lookback and closes.iloc[-(lookback + 1)] > 0:
                        price_summary[label] = round(
                            float((last_p / closes.iloc[-(lookback + 1)] - 1.0) * 100.0), 2
                        )
                    else:
                        price_summary[label] = None
                tail_252 = closes.tail(252)
                price_summary["high_52w"] = round(float(tail_252.max()), 2)
                price_summary["low_52w"] = round(float(tail_252.min()), 2)
        micro["amihud"] = compute_amihud_illiquidity(hist)
        if position_value_inr is not None:
            micro["days_to_liquidate"] = compute_days_to_liquidate(position_value_inr, hist)
    else:
        omitted.append("price_history: no bars in Lake")

    fundamentals_rows: List[Dict[str, Any]] = []
    banking_metrics: Dict[str, Any] = {}
    try:
        fdf = client.fundamentals(ident.symbol, as_of=as_of)
        if not fdf.empty:
            fundamentals_rows = fdf.tail(8).to_dict(orient="records")
            from bfinance.market.ratios import CustomRatiosCalculator
            banking_metrics = CustomRatiosCalculator.compute_banking_metrics(fdf)
        else:
            omitted.append("fundamentals: no XBRL rows in Lake")
    except Exception as exc:
        omitted.append(f"fundamentals: {exc}")

    shp_rows: List[Dict[str, Any]] = []
    try:
        sdf = client.shareholding(ident.symbol)
        if not sdf.empty:
            shp_rows = sdf.tail(6).to_dict(orient="records")
        else:
            omitted.append("shareholding: no rows in Lake")
    except Exception as exc:
        omitted.append(f"shareholding: {exc}")

    insider_rows: List[Dict[str, Any]] = []
    try:
        idf = client.insider_trades(ident.symbol, end=as_of)
        if not idf.empty:
            insider_rows = idf.tail(10).to_dict(orient="records")
    except Exception as exc:
        omitted.append(f"insider_trades: {exc}")

    actions_rows: List[Dict[str, Any]] = []
    try:
        adf = client.corporate_actions(ident.symbol, include_non_adjusting=True)
        if not adf.empty:
            actions_rows = adf.tail(10).to_dict(orient="records")
    except Exception as exc:
        omitted.append(f"corporate_actions: {exc}")

    qualitative: Dict[str, Any] = {}
    if include_live_qualitative:
        from bfinance.config import get_config
        if get_config().policy == "lake_only":
            omitted.append("qualitative: skipped under policy='lake_only'")
        else:
            try:
                from bfinance.ticker import Ticker
                t = Ticker(ident.symbol)
                qualitative = {
                    "pros_cons": t.pros_cons,
                    "cagrs": t.cagrs,
                    "concalls": [
                        c.model_dump() if hasattr(c, "model_dump") else dict(c)
                        for c in t.concalls[:5]
                    ],
                    "credit_ratings": t.credit_ratings[:5],
                }
            except Exception as exc:
                omitted.append(f"qualitative: {exc}")

    return _clean_json(
        {
            "provenance": "bfinance_analytics_ai_context_india",
            "identity": {
                "symbol": ident.symbol,
                "bse_code": ident.bse_code,
                "isin": ident.isin,
                "company_name": ident.company_name,
                "industry": ident.industry,
                "face_value": ident.face_value,
                "listing_date": ident.listing_date,
                "primary_exchange": ident.primary_exchange,
            },
            "price_summary": price_summary,
            "microstructure": micro,
            "fundamentals_recent": fundamentals_rows,
            "banking_metrics": banking_metrics,
            "shareholding_recent": shp_rows,
            "insider_trades_recent": insider_rows,
            "corporate_actions_recent": actions_rows,
            "qualitative": qualitative,
            "bfinance_omitted_sections": omitted,
        }
    )
