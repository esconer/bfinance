"""
Pure-Python Black-Scholes option pricing, Greeks, and implied volatility analytics.

Implemented with Python's standard :mod:`math` library plus NumPy/Pandas — zero Rust,
zero SciPy, and zero fabricated outputs. Invalid, expired, or arbitrage-violating
inputs always return ``math.nan`` rather than raising or fabricating ``0.0``.

Greek units:
    - ``delta``: dPrice / dSpot (dimensionless; call in [0, 1], put in [-1, 0])
    - ``gamma``: d²Price / dSpot² (per unit spot squared)
    - ``vega``: dPrice / dVolatility per 1 percentage-point (0.01) move in IV
    - ``theta``: dPrice / dt per calendar day (annual theta / 365)
    - ``rho``: dPrice / dr per 1 percentage-point (0.01) move in risk-free rate
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime
from typing import Any

import numpy as np
import pandas as pd

_INV_SQRT_2PI = 1.0 / math.sqrt(2.0 * math.pi)
_SQRT_2 = math.sqrt(2.0)

_CALL_ALIASES = frozenset({"call", "c", "ce"})
_PUT_ALIASES = frozenset({"put", "p", "pe"})

_STRIKE_CANDIDATES = ("strike", "StrikePrice", "STRIKE_PR", "StrkPric", "strike_price")
_PRICE_CANDIDATES = ("lastPrice", "Close", "LTP", "ClsPric", "LastPric", "close", "ltp", "price")
_TYPE_CANDIDATES = ("option_type", "OptionType", "OptnTp", "OPTION_TYP", "side", "type")
_EXPIRY_CANDIDATES = ("ExpiryDate", "expiry", "expiry_date", "EXPIRY_DT", "XpryDt")
_DATE_CANDIDATES = ("Date", "date", "TradDt", "TIMESTAMP", "trade_date")

_GREEK_COLS = ("delta", "gamma", "vega", "theta", "rho")


def _norm_pdf(x: float) -> float:
    return _INV_SQRT_2PI * math.exp(-0.5 * x * x)


def _norm_cdf(x: float) -> float:
    return 0.5 * (1.0 + math.erf(x / _SQRT_2))


def _normalize_option_type(option_type: Any) -> str | None:
    if option_type is None:
        return None
    val = str(option_type).strip().lower()
    if val in _CALL_ALIASES:
        return "call"
    if val in _PUT_ALIASES:
        return "put"
    return None


def _is_valid_positive(x: float) -> bool:
    return (
        not isinstance(x, (bool, np.bool_))
        and isinstance(x, (int, float, np.number))
        and math.isfinite(float(x))
        and float(x) > 0.0
    )


def _is_valid_finite(x: float) -> bool:
    return (
        not isinstance(x, (bool, np.bool_))
        and isinstance(x, (int, float, np.number))
        and math.isfinite(float(x))
    )


def bs_price(
    spot: float,
    strike: float,
    time_to_expiry: float,
    risk_free_rate: float = 0.065,
    volatility: float = 0.20,
    option_type: str = "call",
    dividend_yield: float = 0.0,
) -> float:
    """Black-Scholes-Merton European option price (pure Python).

    Returns ``math.nan`` for degenerate or invalid inputs (non-positive spot, strike,
    time to expiry, volatility, non-finite values, or unrecognized option type).
    """
    side = _normalize_option_type(option_type)
    if (
        side is None
        or not _is_valid_positive(spot)
        or not _is_valid_positive(strike)
        or not _is_valid_positive(time_to_expiry)
        or not _is_valid_positive(volatility)
        or not _is_valid_finite(risk_free_rate)
        or not _is_valid_finite(dividend_yield)
    ):
        return math.nan

    s = float(spot)
    k = float(strike)
    t = float(time_to_expiry)
    r = float(risk_free_rate)
    q = float(dividend_yield)
    sigma = float(volatility)

    try:
        sqrt_t = math.sqrt(t)
        vol_sqrt_t = sigma * sqrt_t
        d1 = (math.log(s / k) + (r - q + 0.5 * sigma * sigma) * t) / vol_sqrt_t
        d2 = d1 - vol_sqrt_t

        disc_q = math.exp(-q * t)
        disc_r = math.exp(-r * t)
        if side == "call":
            val = s * disc_q * _norm_cdf(d1) - k * disc_r * _norm_cdf(d2)
        else:
            val = k * disc_r * _norm_cdf(-d2) - s * disc_q * _norm_cdf(-d1)
    except OverflowError:
        return math.nan
    return val if math.isfinite(val) else math.nan


def bs_greeks(
    spot: float,
    strike: float,
    time_to_expiry: float,
    risk_free_rate: float = 0.065,
    volatility: float = 0.20,
    option_type: str = "call",
    dividend_yield: float = 0.0,
) -> dict[str, float]:
    """Compute Black-Scholes price and Greeks (delta, gamma, vega, theta, rho).

    Returns a dict of ``math.nan`` values for any invalid/expired/degenerate input.
    """
    nan_result = {
        "price": math.nan,
        "delta": math.nan,
        "gamma": math.nan,
        "vega": math.nan,
        "theta": math.nan,
        "rho": math.nan,
    }
    side = _normalize_option_type(option_type)
    if (
        side is None
        or not _is_valid_positive(spot)
        or not _is_valid_positive(strike)
        or not _is_valid_positive(time_to_expiry)
        or not _is_valid_positive(volatility)
        or not _is_valid_finite(risk_free_rate)
        or not _is_valid_finite(dividend_yield)
    ):
        return nan_result

    s = float(spot)
    k = float(strike)
    t = float(time_to_expiry)
    r = float(risk_free_rate)
    q = float(dividend_yield)
    sigma = float(volatility)

    try:
        sqrt_t = math.sqrt(t)
        vol_sqrt_t = sigma * sqrt_t
        d1 = (math.log(s / k) + (r - q + 0.5 * sigma * sigma) * t) / vol_sqrt_t
        d2 = d1 - vol_sqrt_t

        disc_q = math.exp(-q * t)
        disc_r = math.exp(-r * t)
        pdf_d1 = _norm_pdf(d1)
        cdf_d1 = _norm_cdf(d1)
        cdf_d2 = _norm_cdf(d2)

        gamma = (disc_q * pdf_d1) / (s * vol_sqrt_t)
        vega_raw = s * disc_q * pdf_d1 * sqrt_t
        vega = vega_raw / 100.0

        if side == "call":
            price = s * disc_q * cdf_d1 - k * disc_r * cdf_d2
            delta = disc_q * cdf_d1
            theta_annual = (
                -(s * disc_q * pdf_d1 * sigma) / (2.0 * sqrt_t)
                - r * k * disc_r * cdf_d2
                + q * s * disc_q * cdf_d1
            )
            rho = (k * t * disc_r * cdf_d2) / 100.0
        else:
            cdf_neg_d1 = _norm_cdf(-d1)
            cdf_neg_d2 = _norm_cdf(-d2)
            price = k * disc_r * cdf_neg_d2 - s * disc_q * cdf_neg_d1
            delta = disc_q * (cdf_d1 - 1.0)
            theta_annual = (
                -(s * disc_q * pdf_d1 * sigma) / (2.0 * sqrt_t)
                + r * k * disc_r * cdf_neg_d2
                - q * s * disc_q * cdf_neg_d1
            )
            rho = (-k * t * disc_r * cdf_neg_d2) / 100.0
    except OverflowError:
        return nan_result

    result = {
        "price": price,
        "delta": delta,
        "gamma": gamma,
        "vega": vega,
        "theta": theta_annual / 365.0,
        "rho": rho,
    }
    if any(not math.isfinite(v) for v in result.values()):
        return nan_result
    return result


def implied_volatility(
    market_price: float,
    spot: float,
    strike: float,
    time_to_expiry: float,
    risk_free_rate: float = 0.065,
    option_type: str = "call",
    dividend_yield: float = 0.0,
    *,
    tol: float = 1e-7,
    max_iter: int = 100,
    vol_low: float = 1e-6,
    vol_high: float = 5.0,
) -> float:
    """Safeguarded Newton-Raphson + bisection Black-Scholes implied volatility solver.

    Returns ``math.nan`` when inputs are invalid, expired, or violate no-arbitrage bounds.
    """
    side = _normalize_option_type(option_type)
    if (
        side is None
        or not _is_valid_positive(market_price)
        or not _is_valid_positive(spot)
        or not _is_valid_positive(strike)
        or not _is_valid_positive(time_to_expiry)
        or not _is_valid_finite(risk_free_rate)
        or not _is_valid_finite(dividend_yield)
    ):
        return math.nan

    px = float(market_price)
    s = float(spot)
    k = float(strike)
    t = float(time_to_expiry)
    r = float(risk_free_rate)
    q = float(dividend_yield)

    try:
        disc_q = math.exp(-q * t)
        disc_r = math.exp(-r * t)
    except OverflowError:
        return math.nan
    if not (math.isfinite(disc_q) and math.isfinite(disc_r)):
        return math.nan
    if side == "call":
        intrinsic = max(0.0, s * disc_q - k * disc_r)
        upper_bound = s * disc_q
    else:
        intrinsic = max(0.0, k * disc_r - s * disc_q)
        upper_bound = k * disc_r

    if px <= intrinsic + 1e-12 or px >= upper_bound - 1e-12:
        return math.nan

    lo = float(vol_low)
    hi = float(vol_high)
    p_lo = bs_price(s, k, t, r, lo, side, q)
    if not math.isfinite(p_lo) or px < p_lo:
        return math.nan

    p_hi = bs_price(s, k, t, r, hi, side, q)
    while math.isfinite(p_hi) and p_hi < px and hi < 20.0:
        lo = hi
        hi = min(hi * 2.0, 20.0)
        p_hi = bs_price(s, k, t, r, hi, side, q)
    if not math.isfinite(p_hi) or p_hi < px:
        return math.nan

    sqrt_t = math.sqrt(t)
    # Brenner-Subrahmanyam style starting point clamped inside (lo, hi)
    sigma = min(max(math.sqrt(2.0 * math.pi / t) * (px / s), lo + 1e-4), hi - 1e-4)

    try:
        for _ in range(max_iter):
            vol_sqrt_t = sigma * sqrt_t
            d1 = (math.log(s / k) + (r - q + 0.5 * sigma * sigma) * t) / vol_sqrt_t
            d2 = d1 - vol_sqrt_t
            if side == "call":
                price = s * disc_q * _norm_cdf(d1) - k * disc_r * _norm_cdf(d2)
            else:
                price = k * disc_r * _norm_cdf(-d2) - s * disc_q * _norm_cdf(-d1)

            diff = price - px
            if abs(diff) < tol:
                return sigma

            if diff > 0.0:
                hi = sigma
            else:
                lo = sigma

            if (hi - lo) < tol:
                return 0.5 * (lo + hi)

            vega_raw = s * disc_q * _norm_pdf(d1) * sqrt_t
            if vega_raw > 1e-12:
                candidate = sigma - diff / vega_raw
                if lo < candidate < hi:
                    sigma = candidate
                    continue
            sigma = 0.5 * (lo + hi)
    except OverflowError:
        return math.nan

    mid = 0.5 * (lo + hi)
    final_price = bs_price(s, k, t, r, mid, side, q)
    if not math.isfinite(final_price) or abs(final_price - px) > max(tol * 100.0, 1e-4):
        return math.nan
    return mid


def _find_col(df: pd.DataFrame, candidates: tuple[str, ...]) -> str | None:
    lower_map = {str(c).lower(): str(c) for c in df.columns}
    for cand in candidates:
        hit = lower_map.get(cand.lower())
        if hit is not None:
            return hit
    return None


_CONTRACT_SIDE_RE = re.compile(r"(?:^|[^A-Z])(CE|PE|CALL|PUT)(?=$|[^A-Z])")
_CONTRACT_OCC_SIDE_RE = re.compile(r"^[A-Z0-9._-]+\d{6}([CP])\d{8}$")


def _infer_side_from_contract(symbol: Any) -> str | None:
    if symbol is None or (isinstance(symbol, float) and math.isnan(symbol)):
        return None
    text = str(symbol).strip().upper()
    if not text:
        return None
    matches = _CONTRACT_SIDE_RE.findall(text)
    if matches:
        token = matches[-1]
        return "call" if token in ("CE", "CALL") else "put"
    occ = _CONTRACT_OCC_SIDE_RE.match(text)
    if occ:
        return "call" if occ.group(1) == "C" else "put"
    return None


def _to_date(val: str | date | datetime | pd.Timestamp | None) -> pd.Timestamp | None:
    if val is None:
        return None
    ts = pd.to_datetime(val, errors="coerce")
    if pd.isna(ts):
        return None
    if getattr(ts, "tzinfo", None) is not None:
        ts = ts.tz_localize(None)
    return ts.normalize()


def enrich_option_chain_greeks(
    df: pd.DataFrame,
    spot: float,
    *,
    risk_free_rate: float = 0.065,
    time_to_expiry: float | None = None,
    option_type: str | None = None,
    expiry: str | date | datetime | None = None,
    as_of: str | date | datetime | None = None,
    dividend_yield: float = 0.0,
    price_col: str | None = None,
    strike_col: str | None = None,
    iv_col: str = "impliedVolatility",
    recompute_iv: bool = False,
) -> pd.DataFrame:
    """Enrich an option chain DataFrame with pure-Python Black-Scholes IV and Greeks.

    Adds/updates ``impliedVolatility`` (or ``iv_col``), ``delta``, ``gamma``, ``vega``,
    ``theta``, and ``rho``. Unsolvable, expired, or invalid rows receive ``NaN`` — never
    fabricated zeros or unhandled exceptions.
    """
    out = df.copy()
    out.attrs = dict(df.attrs)
    out.attrs["bfinance_greeks_model"] = "black_scholes_pure_python"

    if out.empty:
        if iv_col not in out.columns:
            out[iv_col] = pd.Series(dtype="float64")
        for g_col in _GREEK_COLS:
            out[g_col] = pd.Series(dtype="float64")
        return out

    n = len(out)
    iv_arr = np.full(n, np.nan, dtype="float64")
    delta_arr = np.full(n, np.nan, dtype="float64")
    gamma_arr = np.full(n, np.nan, dtype="float64")
    vega_arr = np.full(n, np.nan, dtype="float64")
    theta_arr = np.full(n, np.nan, dtype="float64")
    rho_arr = np.full(n, np.nan, dtype="float64")

    if not _is_valid_positive(spot) or not _is_valid_finite(risk_free_rate) or not _is_valid_finite(dividend_yield):
        out[iv_col] = iv_arr
        out["delta"] = delta_arr
        out["gamma"] = gamma_arr
        out["vega"] = vega_arr
        out["theta"] = theta_arr
        out["rho"] = rho_arr
        return out

    s_col = strike_col or _find_col(out, _STRIKE_CANDIDATES)
    p_col = price_col or _find_col(out, _PRICE_CANDIDATES)
    t_col = _find_col(out, _TYPE_CANDIDATES)
    exp_col = _find_col(out, _EXPIRY_CANDIDATES)
    dt_col = _find_col(out, _DATE_CANDIDATES)
    contract_col = _find_col(out, ("contractSymbol", "FinInstrmNm", "contract"))

    strikes = pd.to_numeric(out[s_col], errors="coerce").to_numpy(dtype="float64") if s_col else np.full(n, np.nan)
    prices = pd.to_numeric(out[p_col], errors="coerce").to_numpy(dtype="float64") if p_col else np.full(n, np.nan)
    existing_iv = (
        pd.to_numeric(out[iv_col], errors="coerce").to_numpy(dtype="float64")
        if iv_col in out.columns
        else np.full(n, np.nan)
    )

    fixed_side = _normalize_option_type(option_type)
    raw_types = out[t_col].tolist() if t_col else [None] * n
    raw_contracts = out[contract_col].tolist() if contract_col else [None] * n

    # Determine per-row time to expiry (in years)
    if time_to_expiry is not None:
        t_years = np.full(n, float(time_to_expiry) if _is_valid_finite(time_to_expiry) else np.nan, dtype="float64")
    else:
        default_exp = _to_date(expiry or out.attrs.get("bfinance_expiry"))
        default_as_of = (
            _to_date(as_of)
            or _to_date(out.attrs.get("bfinance_trade_date"))
            or pd.Timestamp(date.today()).normalize()
        )
        exp_series = pd.to_datetime(out[exp_col], errors="coerce") if exp_col else None
        dt_series = pd.to_datetime(out[dt_col], errors="coerce") if dt_col else None
        t_years = np.full(n, np.nan, dtype="float64")
        for i in range(n):
            row_exp = _to_date(exp_series.iloc[i]) if exp_series is not None else default_exp
            row_dt = _to_date(dt_series.iloc[i]) if dt_series is not None else default_as_of
            if row_exp is not None and row_dt is not None:
                days = (row_exp - row_dt).days
                if days > 0:
                    t_years[i] = days / 365.0

    for i in range(n):
        side = fixed_side or _normalize_option_type(raw_types[i]) or _infer_side_from_contract(raw_contracts[i])
        k = float(strikes[i])
        t_yr = float(t_years[i])
        if side is None or not _is_valid_positive(k) or not _is_valid_positive(t_yr):
            continue

        iv_val = float(existing_iv[i])
        if recompute_iv or not _is_valid_positive(iv_val):
            px = float(prices[i])
            iv_val = implied_volatility(
                market_price=px,
                spot=spot,
                strike=k,
                time_to_expiry=t_yr,
                risk_free_rate=risk_free_rate,
                option_type=side,
                dividend_yield=dividend_yield,
            )

        if not _is_valid_positive(iv_val):
            continue

        iv_arr[i] = iv_val
        greeks = bs_greeks(
            spot=spot,
            strike=k,
            time_to_expiry=t_yr,
            risk_free_rate=risk_free_rate,
            volatility=iv_val,
            option_type=side,
            dividend_yield=dividend_yield,
        )
        delta_arr[i] = greeks["delta"]
        gamma_arr[i] = greeks["gamma"]
        vega_arr[i] = greeks["vega"]
        theta_arr[i] = greeks["theta"]
        rho_arr[i] = greeks["rho"]

    out[iv_col] = iv_arr
    out["delta"] = delta_arr
    out["gamma"] = gamma_arr
    out["vega"] = vega_arr
    out["theta"] = theta_arr
    out["rho"] = rho_arr
    return out


__all__ = [
    "bs_greeks",
    "bs_price",
    "enrich_option_chain_greeks",
    "implied_volatility",
]
