"""
Upstox Public V3 Historical Candle Client (client-side live source for bfinance).

1 HTTP call (~200ms) for up to 10 years of split-adjusted daily OHLCV keyed by ISIN
(`NSE_EQ|INE...`, `BSE_EQ|...`), covering both Equities and ETFs back to 2000 with zero
Akamai/WAF friction.
Registered under Basis.SPLIT_ADJUSTED (DEMERGER_APPLIED=False) — never silently spliced
onto as-traded bhavcopy bars.
"""

from __future__ import annotations

import asyncio
import logging
import os
from contextlib import asynccontextmanager
from datetime import date, datetime
from typing import Any, AsyncIterator, Union
from urllib.parse import quote

import httpx
import numpy as np
import pandas as pd

from bfinance.utils.async_bridge import run_async
from bfinance.utils.exceptions import (
    RateLimitExceededError,
    TickerNotFoundError,
    UpstreamServiceError,
)
from bfinance.utils.http import HostCircuitBreaker, LoopClientPool, compute_jittered_backoff
from bfinance.utils.pacing import pace_host_async

logger = logging.getLogger("bfinance")

BASE_URL = "https://api.upstox.com"
PROVENANCE = "upstox_v3_historical"
PRICE_BASIS = "split_adjusted"
DEMERGER_APPLIED = False
COLUMNS: tuple[str, ...] = ("Open", "High", "Low", "Close", "Volume")
_MIN_DATE = date(2000, 1, 1)
_MAX_WINDOW_YEARS = 10


def _coerce_date(value: Union[str, date, datetime, pd.Timestamp]) -> date:
    if isinstance(value, pd.Timestamp):
        return value.date()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return pd.Timestamp(value).date()


def _extract_upstox_error(resp: httpx.Response) -> tuple[str | None, str]:
    """Extract (errorCode, message) from an Upstox JSON error payload."""
    try:
        payload = resp.json()
        if isinstance(payload, dict):
            errors = payload.get("errors")
            if isinstance(errors, list) and errors:
                first = errors[0] if isinstance(errors[0], dict) else {}
                code = first.get("errorCode") or first.get("error_code")
                msg = first.get("message") or str(first)
                return (str(code) if code else None, str(msg))
            if payload.get("message"):
                return (None, str(payload["message"]))
    except Exception:
        pass
    return (None, resp.text[:200] if resp.text else f"HTTP {resp.status_code}")


async def _resolve_isin_async(symbol: str, explicit_isin: str | None = None) -> str:
    if explicit_isin and str(explicit_isin).strip().upper().startswith(("INE", "INF")):
        return str(explicit_isin).strip().upper()
    clean = str(symbol).strip().upper()
    if len(clean) == 12 and clean.startswith(("INE", "INF")):
        return clean
    try:
        from bfinance.lake.client import default_lake
        ident = await asyncio.to_thread(default_lake().resolve, clean)
        if ident.isin:
            return ident.isin
    except Exception:
        pass
    try:
        from bfinance.nse import corporate_actions as nse_ca
        events = await nse_ca.corporate_actions_async(clean)
        found = nse_ca.isin_from_actions(events)
        if found:
            return found
    except Exception:
        pass
    raise TickerNotFoundError(
        f"Upstox V3 requires an ISIN for {symbol!r}, and none was supplied or resolved."
    )


def _resolve_isin(symbol: str, explicit_isin: str | None = None) -> str:
    """Sync compatibility shim for legacy callers; the async path uses _resolve_isin_async."""
    return run_async(_resolve_isin_async(symbol, explicit_isin=explicit_isin))


class UpstoxClient:
    """Stateless client for Upstox V3 public daily candles, sharing the host-keyed pacer & pool."""

    def __init__(
        self,
        *,
        timeout: float = 20.0,
        min_request_interval_ms: float = 150.0,
        max_retries: int = 3,
        proxy: str | None = None,
        token: str | None = None,
        transport: httpx.AsyncBaseTransport | None = None,
        circuit_breaker: HostCircuitBreaker | None = None,
    ) -> None:
        self.timeout = timeout
        self.min_request_interval_ms = min_request_interval_ms
        self.max_retries = max(1, int(max_retries))
        self.token = token if token is not None else os.environ.get("UPSTOX_ACCESS_TOKEN")
        self._transport = transport
        self.circuit_breaker = circuit_breaker
        self._pool = LoopClientPool(
            timeout=timeout,
            proxy=proxy,
            transport=transport,
            circuit_breaker=circuit_breaker,
        )

    async def aclose(self) -> None:
        await self._pool.aclose()

    @asynccontextmanager
    async def _session(self) -> AsyncIterator[httpx.AsyncClient]:
        async with self._pool.session() as client:
            yield client

    def _headers(self) -> dict[str, str]:
        headers = {"Accept": "application/json"}
        if self.token:
            headers["Authorization"] = f"Bearer {self.token}"
        return headers

    async def price_history_async(
        self,
        symbol: str,
        *,
        start: Union[str, date, datetime] = "2010-01-01",
        end: Union[str, date, datetime] | None = None,
        exchange: str = "NSE",
        isin: str | None = None,
    ) -> pd.DataFrame:
        resolved_isin = await _resolve_isin_async(symbol, explicit_isin=isin)
        segment = "BSE_EQ" if exchange.strip().upper() == "BSE" else "NSE_EQ"
        instrument_key = quote(f"{segment}|{resolved_isin}", safe="")
        start_dt = max(_coerce_date(start), _MIN_DATE)
        end_dt = _coerce_date(end) if end is not None else date.today()
        if end_dt < start_dt:
            raise ValueError(f"end={end_dt} is before start={start_dt}")

        frames: list[pd.DataFrame] = []
        cur_start = start_dt
        headers = self._headers()
        async with self._session():
            while cur_start <= end_dt:
                win_end = min(end_dt, date(cur_start.year + _MAX_WINDOW_YEARS - 1, 12, 31))
                url = (
                    f"{BASE_URL}/v3/historical-candle/{instrument_key}/days/1/"
                    f"{win_end:%Y-%m-%d}/{cur_start:%Y-%m-%d}"
                )
                resp: httpx.Response | None = None
                last_exc: Exception | None = None
                for attempt in range(self.max_retries):
                    await pace_host_async(BASE_URL, self.min_request_interval_ms)
                    try:
                        resp = await self._pool.get(url, headers=headers)
                    except (httpx.TimeoutException, httpx.TransportError) as exc:
                        last_exc = exc
                        if attempt < self.max_retries - 1:
                            await asyncio.sleep(compute_jittered_backoff(attempt, base=0.5, cap=4.0))
                            continue
                        raise UpstreamServiceError(f"Upstox V3 transport error for {symbol}: {exc}") from exc
                    if 500 <= resp.status_code <= 599 and attempt < self.max_retries - 1:
                        await asyncio.sleep(compute_jittered_backoff(attempt, base=0.5, cap=4.0))
                        continue
                    break
                if resp is None:
                    raise UpstreamServiceError(f"Upstox V3 transport error for {symbol}: {last_exc}")

                if resp.status_code == 429:
                    raise RateLimitExceededError(f"Upstox V3 rate limited (HTTP 429) for {symbol}")
                if resp.status_code == 200:
                    try:
                        payload = resp.json()
                    except ValueError as exc:
                        raise UpstreamServiceError(
                            f"Upstox V3 returned malformed JSON for {symbol}: {resp.text[:160]!r}"
                        ) from exc
                    if not isinstance(payload, dict):
                        raise UpstreamServiceError(
                            f"Upstox V3 returned non-object JSON ({type(payload).__name__}) for {symbol}"
                        )
                    data_obj = payload.get("data")
                    if data_obj is not None and not isinstance(data_obj, dict):
                        raise UpstreamServiceError(
                            f"Upstox V3 returned malformed 'data' ({type(data_obj).__name__}) for {symbol}"
                        )
                    candles = (data_obj or {}).get("candles") or []
                    if not isinstance(candles, list):
                        raise UpstreamServiceError(
                            f"Upstox V3 returned malformed 'candles' ({type(candles).__name__}) for {symbol}"
                        )
                    if candles:
                        valid_rows = [
                            row[:6] for row in candles if isinstance(row, (list, tuple)) and len(row) >= 6
                        ]
                        if not valid_rows:
                            raise UpstreamServiceError(
                                f"Upstox V3 returned {len(candles)} malformed candle row(s) for {symbol}"
                            )
                        cdf = pd.DataFrame(valid_rows, columns=["Date", "Open", "High", "Low", "Close", "Volume"])
                        parsed_dt = pd.to_datetime(cdf["Date"], errors="coerce")
                        if parsed_dt.dt.tz is not None:
                            parsed_dt = parsed_dt.dt.tz_localize(None)
                        idx = parsed_dt.dt.normalize()
                        ohlc_cols: dict[str, np.ndarray] = {}
                        for col in ("Open", "High", "Low", "Close"):
                            arr = pd.to_numeric(cdf[col], errors="coerce").to_numpy(dtype=float)
                            arr = np.where(np.isfinite(arr), arr, np.nan)
                            ohlc_cols[col] = arr
                        vol_arr = pd.to_numeric(cdf["Volume"], errors="coerce").to_numpy(dtype=float)
                        vol_arr = np.where(np.isfinite(vol_arr) & (vol_arr >= 0), vol_arr, 0.0).astype("int64")
                        sub = pd.DataFrame(
                            {**ohlc_cols, "Volume": vol_arr},
                            index=pd.DatetimeIndex(idx, name="Date"),
                        )
                        sub = sub[sub.index.notna()].dropna(subset=["Close"])
                        if not sub.empty:
                            frames.append(sub)
                elif resp.status_code == 400:
                    code, msg = _extract_upstox_error(resp)
                    if code == "UDAPI100011":
                        raise TickerNotFoundError(
                            f"Upstox V3 invalid instrument key ({code}) for {symbol} ({segment}|{resolved_isin}): {msg}"
                        )
                    raise UpstreamServiceError(
                        f"Upstox V3 returned HTTP 400 ({code or 'bad_request'}) for {symbol}: {msg}"
                    )
                elif resp.status_code != 404:
                    code, msg = _extract_upstox_error(resp)
                    raise UpstreamServiceError(
                        f"Upstox V3 returned HTTP {resp.status_code} ({code or 'error'}) for {symbol}: {msg}"
                    )
                cur_start = date(win_end.year + 1, 1, 1)

        if not frames:
            raise TickerNotFoundError(f"Upstox V3 returned no candles for {symbol} ({segment}|{resolved_isin}).")

        out = pd.concat(frames).sort_index()
        out = out[~out.index.duplicated(keep="last")]
        out = out[(out.index >= pd.Timestamp(start_dt)) & (out.index <= pd.Timestamp(end_dt))]
        if out.empty:
            raise TickerNotFoundError(
                f"Upstox V3 returned no usable candles for {symbol} ({segment}|{resolved_isin}) in {start_dt}..{end_dt}."
            )
        out.attrs["bfinance_provenance"] = PROVENANCE
        out.attrs["bfinance_synthetic_ohlc"] = False
        out.attrs["bfinance_symbol"] = symbol.strip().upper()
        out.attrs["bfinance_isin"] = resolved_isin
        out.attrs["price_basis"] = PRICE_BASIS
        out.attrs["demerger_applied"] = DEMERGER_APPLIED
        return out[list(COLUMNS)]

    def price_history(self, symbol: str, **kwargs: Any) -> pd.DataFrame:
        return run_async(self.price_history_async(symbol, **kwargs))


_DEFAULT_CLIENT: UpstoxClient | None = None


def price_history(
    symbol: str,
    *,
    start: Union[str, date, datetime] = "2010-01-01",
    end: Union[str, date, datetime] | None = None,
    exchange: str = "NSE",
    isin: str | None = None,
) -> pd.DataFrame:
    global _DEFAULT_CLIENT
    if _DEFAULT_CLIENT is None:
        _DEFAULT_CLIENT = UpstoxClient()
    return _DEFAULT_CLIENT.price_history(symbol, start=start, end=end, exchange=exchange, isin=isin)
