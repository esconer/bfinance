"""
Tickers container for managing groups of tickers matching yfinance.Tickers.
"""

import asyncio
import logging
from collections.abc import Sequence
from datetime import datetime

import pandas as pd

from bfinance.download import _all_nan_frame, download
from bfinance.market.ohlcv import OHLCVEngine
from bfinance.ticker import Ticker
from bfinance.utils.symbols import normalize_symbol

logger = logging.getLogger(__name__)


class Tickers:
    """
    Multi-ticker collection manager matching yfinance 1.7.0 `yf.Tickers`.
    """

    def __init__(
        self,
        tickers: str | list[str],
        cache_ttl_hours: float = 24.0,
        timeout: float = 15.0,
        proxy: str | None = None,
        session: object | None = None,
        multi_level_index: bool = True,
        statement_fallback: bool = False,
        trendlyne_sections: bool = False,
    ):
        """
        Args:
            statement_fallback: forwarded to every :class:`~bfinance.ticker.Ticker` this collection
                builds, with the same meaning there: when set, a statement accessor whose primary
                source carries no statement at all may fall back to a second vendor. Default
                ``False``, so a collection opens no second-vendor socket unless asked. Without it
                ``Tickers([...]).tickers["NTPC"].financials`` could never fall back, which reads
                as a broken flag rather than a collection that cannot set it. Named for what it
                does rather than for the vendor that currently serves it.
            trendlyne_sections: the same forwarding, for the other opt-in: when set, each
                ``Ticker``'s ``trendlyne_*`` section members and the trendlyne half of
                ``analyst_price_targets`` may run. Default ``False`` for the same reason -- a
                collection opens no trendlyne request unless asked -- and separate from
                ``statement_fallback`` rather than folded into it, because they are different
                capabilities against different routes. Without it
                ``Tickers([...]).tickers["TCS"].share_holding`` raises ``NotImplementedError`` on
                every symbol, which reads as a broken member rather than a collection that cannot
                turn it on.
        """
        if isinstance(cache_ttl_hours, bool):
            multi_level_index = cache_ttl_hours
            cache_ttl_hours = 24.0
        self.multi_level_index = multi_level_index
        self._timeout = timeout
        self._proxy = proxy
        if isinstance(tickers, str):
            self.symbols = [t.strip() for t in tickers.replace(",", " ").split() if t.strip()]
        else:
            self.symbols = [str(t).strip() for t in tickers if t is not None and str(t).strip()]

        import inspect

        from bfinance.cache.sqlite_cache import SQLiteCache
        from bfinance.screener.client import ScreenerClient

        accepts_seam = False
        try:
            inspect.signature(Ticker).bind("", cache=None, screener_client=None)
            accepts_seam = True
        except (TypeError, ValueError):
            accepts_seam = False

        shared_cache = (
            SQLiteCache(default_ttl_hours=cache_ttl_hours)
            if (accepts_seam and session is None and cache_ttl_hours > 0)
            else None
        )
        shared_screener = (
            ScreenerClient(
                timeout=timeout,
                cache_ttl_hours=cache_ttl_hours,
                proxy=proxy,
                cache=shared_cache,
            )
            if (accepts_seam and session is None)
            else None
        )

        # Detect normalized-key collisions across distinct exchanges (e.g. RELIANCE.NS & RELIANCE.BO).
        # When multiple distinct symbols share a normalized base symbol, preserve their
        # exchange-qualified upper-case keys; single-exchange symbols keep backward-compatible
        # normalized keys.
        norm_to_raws: dict[str, set[str]] = {}
        for sym in self.symbols:
            norm = normalize_symbol(sym)
            norm_to_raws.setdefault(norm.upper(), set()).add(sym.upper())
        colliding_norms = {k for k, raws in norm_to_raws.items() if len(raws) > 1}

        # Keyword-passed because only ``ticker`` is positional on
        # :class:`~bfinance.ticker.Ticker`: ``session`` is the second positional and every
        # parameter after it is keyword-only.
        self.tickers: dict[str, Ticker] = {}
        for sym in self.symbols:
            norm = normalize_symbol(sym)
            key = sym.upper() if norm.upper() in colliding_norms else norm
            self.tickers[key] = Ticker(
                sym,
                cache_ttl_hours=cache_ttl_hours,
                timeout=timeout,
                proxy=proxy,
                session=session,
                statement_fallback=statement_fallback,
                trendlyne_sections=trendlyne_sections,
                **(
                    {"cache": shared_cache, "screener_client": shared_screener}
                    if accepts_seam and session is None
                    else {}
                ),
            )

    def history(
        self,
        period: str = "1mo",
        interval: str = "1d",
        start: str | datetime | None = None,
        end: str | datetime | None = None,
        actions: bool = True,
        auto_adjust: bool = True,
        group_by: str = "column",
        threads: bool = True,
        source: str | None = None,
        sources: Sequence[str] | None = None,
        **kwargs,
    ) -> pd.DataFrame:
        """
        Download historical OHLCV data for all tickers in the group.

        ``source`` (one price source) and ``sources`` (an ordered list to fail over through) mean
        exactly what they mean on :meth:`bfinance.ticker.Ticker.history` and on
        :func:`bfinance.download`, and are applied to every symbol in the group. Naming neither is
        the default. See :meth:`bfinance.market.ohlcv.OHLCVEngine.fetch_history` for the contract.
        """
        kwargs.setdefault("multi_level_index", self.multi_level_index)
        kwargs.setdefault("timeout", int(self._timeout))
        kwargs.setdefault("proxy", self._proxy)
        return download(
            tickers=self.symbols,
            period=period,
            interval=interval,
            start=start,
            end=end,
            actions=actions,
            auto_adjust=auto_adjust,
            group_by=group_by,
            threads=threads,
            source=source,
            sources=sources,
            **kwargs,
        )

    async def history_async(
        self,
        period: str = "1mo",
        interval: str = "1d",
        start: str | datetime | None = None,
        end: str | datetime | None = None,
        actions: bool = True,
        auto_adjust: bool = True,
        group_by: str = "column",
        max_concurrency: int = 5,
        source: str | None = None,
        sources: Sequence[str] | None = None,
        raise_errors: bool = False,
        **kwargs,
    ) -> pd.DataFrame:
        """
        Concurrently fetch historical OHLCV data for all tickers via ``Ticker.history_async()``.

        Uses ``asyncio.gather`` with bounded concurrency (``asyncio.Semaphore(max_concurrency)``)
        and isolates per-ticker failures into all-NaN columns (matching :meth:`history` /
        :func:`bfinance.download`) unless ``raise_errors=True``.
        """
        if not isinstance(group_by, str) or group_by.lower() not in ("column", "ticker"):
            raise ValueError(f"group_by must be 'column' or 'ticker', got {group_by!r}")

        if not self.symbols:
            return pd.DataFrame()

        multi_level_index = bool(kwargs.pop("multi_level_index", self.multi_level_index))
        back_adjust = bool(kwargs.get("back_adjust", False))
        timeout = int(kwargs.pop("timeout", int(self._timeout)))
        # Remove batch-only kwargs not accepted by Ticker.history_async
        kwargs.pop("threads", None)
        kwargs.pop("proxy", None)
        kwargs.pop("progress", None)

        sem = asyncio.Semaphore(max(1, int(max_concurrency)))

        # Build ordered (raw_symbol, Ticker) pairs matching self.symbols
        pairs: list[tuple[str, Ticker]] = []
        for sym in self.symbols:
            pairs.append((sym, self[sym]))

        async def _fetch_one(sym: str, ticker_obj: Ticker) -> tuple[str, pd.DataFrame]:
            async with sem:
                df = await ticker_obj.history_async(
                    period=period,
                    interval=interval,
                    start=start,
                    end=end,
                    actions=actions,
                    auto_adjust=auto_adjust,
                    timeout=timeout,
                    raise_errors=raise_errors,
                    source=source,
                    sources=sources,
                    **kwargs,
                )
                return sym, df

        results = await asyncio.gather(
            *(_fetch_one(sym, t_obj) for sym, t_obj in pairs),
            return_exceptions=True,
        )

        empty_columns = OHLCVEngine._history_columns(
            auto_adjust=auto_adjust, back_adjust=back_adjust, actions=actions
        )

        def _yf_naive(frame: pd.DataFrame) -> pd.DataFrame:
            if isinstance(frame.index, pd.DatetimeIndex) and frame.index.tz is not None:
                frame = frame.copy()
                frame.index = frame.index.tz_localize(None)
            return frame

        def _empty_dt_frame() -> pd.DataFrame:
            empty = _all_nan_frame(empty_columns)
            empty.index = pd.DatetimeIndex([], name="Date")
            return empty

        data_frames: dict[str, pd.DataFrame] = {}
        first_error: BaseException | None = None
        for (sym, _), res in zip(pairs, results):
            if isinstance(res, (NotImplementedError, ValueError)):
                raise res
            if isinstance(res, BaseException):
                logger.warning(
                    "Tickers.history_async: %s failed: %s: %s",
                    sym,
                    type(res).__name__,
                    res,
                )
                if first_error is None:
                    first_error = res
                data_frames[sym.upper()] = _empty_dt_frame()
                continue
            _, df = res
            if df is None or df.empty:
                data_frames[sym.upper()] = _empty_dt_frame()
            else:
                data_frames[sym.upper()] = _yf_naive(df)

        if first_error is not None and raise_errors:
            raise first_error

        if not data_frames:
            return pd.DataFrame()

        if len(pairs) == 1 and not multi_level_index:
            flat = data_frames[pairs[0][0].upper()].copy()
            flat = flat.reindex(sorted(flat.columns), axis=1)
            return _yf_naive(flat)

        if group_by.lower() == "ticker":
            combined = pd.concat(data_frames, axis=1)
            combined = combined.sort_index(axis=1)
            combined.columns.names = ["Ticker", "Price"]
            return _yf_naive(combined)

        combined = pd.concat(data_frames, axis=1)
        combined.columns = combined.columns.swaplevel(0, 1)
        combined = combined.sort_index(axis=1)
        combined.columns.names = ["Price", "Ticker"]
        return _yf_naive(combined)

    def download(
        self,
        period: str = "1mo",
        interval: str = "1d",
        start: str | datetime | None = None,
        end: str | datetime | None = None,
        actions: bool = True,
        auto_adjust: bool = True,
        group_by: str = "column",
        threads: bool = True,
        source: str | None = None,
        sources: Sequence[str] | None = None,
        **kwargs,
    ) -> pd.DataFrame:
        """
        Download historical OHLCV data for all tickers in the group.

        yfinance 1.7.0 spells the same operation both ``Tickers.history`` and ``Tickers.download``;
        this is the second spelling, forwarding to :func:`bfinance.download` exactly as
        :meth:`history` does -- including ``actions=True``, which is yfinance's default here and
        is the one place this differs from :func:`bfinance.download`'s own ``actions=False``.
        """
        kwargs.setdefault("multi_level_index", self.multi_level_index)
        kwargs.setdefault("timeout", int(self._timeout))
        kwargs.setdefault("proxy", self._proxy)
        return download(
            tickers=self.symbols,
            period=period,
            interval=interval,
            start=start,
            end=end,
            actions=actions,
            auto_adjust=auto_adjust,
            group_by=group_by,
            threads=threads,
            source=source,
            sources=sources,
            **kwargs,
        )

    def news(self) -> dict[str, list[dict[str, str]]]:
        """
        Get latest corporate announcements for all tickers in group.
        """
        return {sym: ticker.news for sym, ticker in self.tickers.items()}

    def __getitem__(self, symbol: str) -> Ticker:
        raw = str(symbol).strip()
        raw_upper = raw.upper()
        if raw in self.tickers:
            return self.tickers[raw]
        if raw_upper in self.tickers:
            return self.tickers[raw_upper]
        for k, v in self.tickers.items():
            if k.upper() == raw_upper:
                return v
        clean = normalize_symbol(raw)
        if clean in self.tickers:
            return self.tickers[clean]
        clean_upper = clean.upper()
        for k, v in self.tickers.items():
            if k.upper() == clean_upper:
                return v
        raise KeyError(f"Ticker '{symbol}' not found in Tickers collection.")

    def __iter__(self):
        return iter(self.tickers.values())

    def __len__(self) -> int:
        return len(self.tickers)

    def __repr__(self) -> str:
        return f"<bfinance.Tickers count={len(self.tickers)} symbols={list(self.tickers.keys())}>"
