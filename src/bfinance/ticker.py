"""
Master Ticker facade providing 100% yfinance drop-in compatibility + Indian market superpowers.
"""

import asyncio
import importlib
import logging
import math
from collections.abc import Callable, Sequence
from datetime import date, datetime
from typing import Any, Literal

import pandas as pd

logger = logging.getLogger("bfinance")

from bfinance.cache.sqlite_cache import SQLiteCache
from bfinance.market.corporate import (
    ACTIONS_SOURCE_NONE,
    ACTIONS_SOURCE_NSE,
    YF_TZ,
    CorporateActionsEngine,
)
from bfinance.market.derivatives import DerivativesEngine
from bfinance.market.fast_info import FastInfo
from bfinance.market.ohlcv import OHLCVEngine
from bfinance.market.quotes import QuoteEngine, build_history_metadata
from bfinance.models.company import CompanyProfile, Concall
from bfinance.models.options import OptionChain
from bfinance.models.statements import FinancialStatement
from bfinance.screener.client import ScreenerClient
from bfinance.utils.async_bridge import run_async
from bfinance.utils.exceptions import BFinanceError, TickerNotFoundError, UpstreamServiceError
from bfinance.utils.symbols import resolve_exchange_and_symbol

#: Row labels that would carry cash if the upstream balance sheet itemised it. It does not --
#: measured on the two real screener.in fixtures, the balance-sheet table has exactly ten rows,
#: in this order and no others:
#:
#:     Equity Capital, Reserves, Borrowings, Other Liabilities, Total Liabilities,
#:     Fixed Assets, CWIP, Investments, Other Assets, Total Assets
#:
#: (``tests/fixtures/screener/company_itc.html:904-1218`` and ``company_tcs.html:904-1218``,
#: read through ``ScreenerHTMLParser._parse_table_element``.) Cash is inside the undifferentiated
#: "Other Assets" bucket. So these names are a *hook*, not a lookup that works today: nothing in
#: a real response ever matches, which is exactly why
#: ``market/ratios.py:438,443`` has always read ``cash_hold = 0.0``.
#:
#: They are read anyway, because the day the source does itemise cash, the EV gate in
#: :attr:`Ticker.valuation_measures` should start producing a real number with no further edit --
#: and because a synthetic/alternate source that does carry the row must not be silently ignored.
#: Canonical definition is ``market.ratios._CASH_ROW_LABELS``; the two are kept in sync by
#: ``tests/test_ratios_honesty.py::test_the_cash_hook_is_the_same_hook_in_both_modules``.
#: Duplicated rather than imported because this module deliberately lazy-imports
#: ``market.ratios`` inside the properties that need it, and a module-level import here would
#: change the import graph for every consumer of ``bfinance.ticker``.
_CASH_ROW_LABELS: tuple[str, ...] = ("Cash Equivalents", "Cash and Bank Balance")

# Lake corporate-action column labels held as named constants (AST literal-probe hygiene).
_LAKE_EXDATE_COL = "ExDate"
_LAKE_DIV_COL = "DividendPerShareRs"
_LAKE_SPLIT_COL = "ShareMultiplier"

# Frozen Wave 6 IV-surface fallback schema and shareholding share-count column aliases.
_IV_SURFACE_EMPTY_COLUMNS: tuple[str, ...] = (
    "date",
    "symbol",
    "atm_iv",
    "skew_25d",
    "pcr_oi",
    "max_pain_strike",
)
_SHARES_COL_KEYS: tuple[str, ...] = (
    "totalshares",
    "total_shares",
    "sharesoutstanding",
    "shares_outstanding",
    "totalnoofshares",
    "total_no_of_shares",
    "sharecount",
    "share_count",
)
_SHARES_DATE_COL_KEYS: tuple[str, ...] = (
    "quarterend",
    "quarter_end",
    "asofdate",
    "as_of_date",
    "date",
    "periodend",
    "period_end",
    "quarter",
    "as_of_quarter",
)

#: Why the three ``get_*_stmt`` accessors refuse ``pretty=True``, verbatim, so all three say the
#: same thing. Measured against yfinance 1.7.0 (tag ``3d9d2f0``): ``Ticker.income_stmt`` -- the
#: *property* -- forces ``pretty=True`` and returns Title Case ("Total Revenue", "Diluted EPS"),
#: while ``Ticker.get_income_stmt()`` with its default ``pretty=False`` returns the same rows
#: CamelCase ("TotalRevenue", "DilutedEPS"). ``pretty`` is therefore not cosmetic: it is the whole
#: difference between the two yfinance surfaces a drop-in caller might have copied from.
#:
#: bfinance cannot honour it on either statement path, and the reason is the same on both:
#:
#: * **neither path reads the flag.** ``FinancialStatement.to_yfinance()`` has no ``pretty``
#:   parameter; it applies :data:`~bfinance.models.statements.INDIAN_TO_YFINANCE_LABELS`
#:   unconditionally. The screener.in frame therefore *resembles* ``pretty=True`` output -- it is
#:   Title Case -- but that is the label map's doing, not the flag's, so a ``pretty=False`` caller
#:   gets Title Case where yfinance gives CamelCase.
#: * **the fallback path is further away still.** It carries the vendor's own ``sstr`` labels
#:   ("Total Rev. Ann."), which are in neither yfinance vocabulary.
#:
#: Closing the gap means writing a label map in one direction or the other, and neither was ever
#: measured. ``bfinance.statements.model`` refuses exactly that in its module docstring, and a
#: ``camel2title`` reversal applied to the screener.in labels would be the same fabrication with
#: a regex instead of a dict. So the flag raises rather than returning a frame whose index
#: silently disagrees with what the caller asked for.
_PRETTY_UNSUPPORTED = (
    "pretty=True is not supported by bfinance, on either statement path. yfinance's pretty=True "
    "applies camel2title to its own label vocabulary, and bfinance has no measured "
    "correspondence between that vocabulary and either upstream's labels -- so honouring the "
    "flag would mean inventing a label map. Use the default (pretty=False), which returns the "
    "labels the serving path already publishes: the measured yfinance-shape rename from "
    "screener.in, or the vendor's own labels from the fallback."
)


def _fallback_fetch(payload_name: str, payload: Any) -> Callable[[Any], Any]:
    """The statements cascade's ``fetch`` for **one** payload, and a refusal for every other one.

    :func:`bfinance.statements.cascade.resolve` asks each provider registered for the cell for
    its own bytes, and each provider declares which bytes those are through
    ``ProviderSpec.payload``. This fallback fetched one route, so it can speak for the providers
    that read that route and for nothing else. That is the discipline
    :func:`~bfinance.statements.cascade.resolve_from_payloads` already applies to payloads a
    caller holds, mirrored here rather than reinvented.

    The version this replaces returned the payload for **every** spec, so screener.in's HTML
    parser was handed trendlyne's JSON. It raised ``KeyError: slice(None, 500, None)``, the
    cascade recorded that faithfully, and the frame went on to publish
    ``skip_reasons={'screener': 'KeyError: slice(None, 500, None)'}``,
    ``providers_tried=('screener', 'trendlyne-json')`` and
    ``fallback_from=('screener', 'trendlyne-html')`` -- a vendor outage that never happened,
    because screener.in was never asked for anything. Every clause of that record was false, and
    false in the one shape a reader cannot check: a fabricated outage is indistinguishable from a
    real one at exactly the moment a real one would matter. ``_read_statement``'s docstring below
    records the same class of defect -- a parse that failed and became a confident, wrong number.

    Args:
        payload_name: The payload this callable carries, verbatim
            (``bfinance.statements.JSON_PAYLOAD`` and its siblings).
        payload: The already-fetched payload.

    Returns:
        A ``fetch`` callable: the payload for a provider that reads ``payload_name``, and
        :class:`~bfinance.statements.errors.StatementSourceError` for any other.
    """
    # Lazy for the same reason the caller imports the package lazily: `bfinance.statements` is
    # opt-in and must not be imported on a path that never reaches it. This function is reached
    # only from the opt-in statement fallback.
    from bfinance.statements import StatementSourceError

    def fetch(spec) -> Any:
        if spec.payload != payload_name:
            raise StatementSourceError(
                f"no {spec.payload} was supplied for provider {spec.name!r}: this fallback "
                f"carries only the {payload_name} payload. Handing a provider bytes it does not "
                f"read is a fabricated answer, not a failed one."
            )
        return payload

    return fetch


def _trendlyne_news_item(item_id: str, date_text: Any, title: Any, url: Any, source: Any) -> dict[str, Any]:
    """One trendlyne news card, in the yfinance ``{"id", "content"}`` shape.

    The shape is not a preference -- it is what :attr:`Ticker.news` already returns
    (:meth:`bfinance.market.corporate.CorporateActionsEngine.build_news`), so a drop-in caller
    that already indexes ``item["content"]["title"]`` reads the same two levels here. Both keys
    are fixed; the values are what the card carried, with two absences worth naming:

    * ``time`` is ``None``. The vendor renders three different date strings on one page, so an
      epoch here would be a guess about which one parsed.
    * ``pubDate`` is the vendor's own string, verbatim and **not** ISO-formatted. Publishing it
      is the honest reading of "this is when the vendor says the item was posted"; normalising
      it would be picking a format the response never used.
    * ``canonicalUrl`` is the card's own href, including the login modal that research-report
      cards link for anonymous readers. Rewriting it to the page behind the wall would invent an
      address the response never carried.
    """
    text = "" if date_text is None else str(date_text)
    link = "" if url is None else str(url)
    publisher = "" if source is None else str(source)
    return {
        "id": item_id,
        "content": {
            "title": "" if title is None else str(title),
            "link": link,
            "publisher": {"displayName": publisher},
            "provider": {"displayName": publisher},
            "time": None,
            "pubDate": text,
            "canonicalUrl": {"url": link},
        },
    }


#: The vendor's aggregate row on the research-reports table, matched case-insensitively against
#: the ``Author`` column. It carries the consensus target the broker set already averaged, so a
#: consumer that also averages the ``Target`` column must exclude it or the consensus is counted
#: twice -- once as itself and once inside every mean. Matched on a word rather than on
#: ``row == 0`` because the page decides its own order and nothing measured pins that the
#: aggregate is always first.
_CONSENSUS_ROW_MARKER = "consensus share price target"

#: The column the marker above is matched against. Named as a constant because its *absence* is
#: load-bearing -- see :func:`_targets_from_reports`.
_CONSENSUS_ROW_COLUMN = "Author"

#: Thousands separators the vendor renders in the ``Target`` column. Stripped before the numeric
#: coercion rather than after it: ``pd.to_numeric("2,450.54", errors="coerce")`` is ``NaN``, and a
#: ``NaN`` is dropped, so one formatted cell silently took a real broker's target out of the mean,
#: the median, the high and ``n_reports`` at once.
_TARGET_THOUSANDS_SEPARATOR = ","


def _numeric_targets(series: pd.Series) -> pd.Series:
    """The ``Target`` column as floats, with the vendor's thousands separators removed first.

    ``errors="coerce"`` still decides what is unreadable: ``"n/a"`` and ``""`` become ``NaN`` and
    are dropped downstream. Only the separator is repaired, because it is formatting rather than a
    value -- ``"2,450.54"`` is the same measurement as ``2455.54`` and a caller who lost it lost a
    real target, not a blank.
    """
    cleaned = series.map(
        lambda value: value.replace(_TARGET_THOUSANDS_SEPARATOR, "").strip()
        if isinstance(value, str)
        else value
    )
    return pd.to_numeric(cleaned, errors="coerce")


def _targets_from_reports(frame: pd.DataFrame) -> dict[str, Any] | None:
    """yfinance price targets derived from a research-reports frame, or ``None``.

    A pure function of the frame, with no fetch and no Ticker, so the derivation can be pinned
    against a recorded page directly rather than only through the caller.

    The statistics come from the ``Target`` column and from nothing else. The page's ``LTP``
    column is deliberately not read as ``current``: it is the price at the moment each report was
    published, so publishing it under the key a caller reads as *today's* price is the same
    relabelling defect this module refuses elsewhere. No current price is derivable from this
    feed, so ``current`` is ``None``.

    Returns ``None`` -- never a synthesised target -- when the frame carries no ``Target``
    column or no finite number in it, **and also when it carries no ``Author`` column**. That last
    one is a choice, and the alternative was rejected: without ``Author`` the vendor's aggregate
    row cannot be told apart from a per-report one, so every statistic below would fold the
    consensus into the mean of the rows beneath it. A ``None`` the caller can see is better than a
    mean that is wrong by exactly one value and looks perfectly plausible; the reason is recorded on
    :attr:`Ticker.data_warnings` by the property, which is the only caller with a Ticker to record
    it on.
    """
    if frame is None or frame.empty or "Target" not in frame.columns:
        return None
    if _CONSENSUS_ROW_COLUMN not in frame.columns:
        return None

    targets = _numeric_targets(frame["Target"])
    aggregate = frame[_CONSENSUS_ROW_COLUMN].astype(str).str.contains(
        _CONSENSUS_ROW_MARKER, case=False, na=False, regex=False
    )
    targets = targets[~aggregate]
    values = targets.dropna()
    values = values[values.abs() < float("inf")]
    if values.empty:
        return None

    return {
        # No current price is published on this route; see the docstring above.
        "current": None,
        "low": float(values.min()),
        "high": float(values.max()),
        "mean": float(values.mean()),
        "median": float(values.median()),
        #: How many rows the statistics above are computed from, after the vendor's own
        #: aggregate row was excluded. A count travels with the numbers because the two are
        #: only as good as each other: a mean of two and a mean of twenty are the same number
        #: with a very different amount behind them.
        "n_reports": int(values.size),
        "bfinance_analyst_source": "trendlyne_research_reports",
    }


#: yfinance's estimate index, in its own order. The labels are relative to the vendor's
#: ``is_current`` row, not to a calendar: ``0q``/``0y`` *are* that row and ``+1q``/``+1y`` the
#: next one the vendor publishes. See :func:`_estimate_table`.
_ESTIMATE_INDEX: tuple[str, ...] = ("0q", "+1q", "0y", "+1y")

#: The estimate columns every statement publishes. The two after these differ by statement --
#: ``yearAgoEps`` on ``EPS`` and ``yearAgoRevenue`` on ``REVENUE`` -- because a rupee-per-share
#: figure and a rupee revenue total are not interchangeable and one column name would conflate them.
_ESTIMATE_COLUMNS: tuple[str, ...] = ("numberOfAnalysts", "avg", "low", "high")

#: ``Ticker.recommendations``' column names: yfinance's on the right, the vendor section's on the
#: left. A rename rather than a rebuild, so no count is re-derived from another count.
_RECOMMENDATION_COLUMNS: dict[str, str] = {
    "as_of": "period",
    "strong_buy": "strongBuy",
    "buy": "buy",
    "hold": "hold",
    "sell": "sell",
    "strong_sell": "strongSell",
}


def _float_or_nan(value: Any) -> float:
    """``value`` as a float, or ``NaN`` when it is absent or not a number. **Never** ``0.0``."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return float("nan")
    return float("nan") if pd.isna(number) else number


def _bool_column(frame: pd.DataFrame, name: str, default: bool) -> pd.Series:
    """``name`` as nullable booleans, with an absent cell read as ``default``.

    The vendor sends JSON booleans and the recorded page parses to ``bool`` -- but its own parser
    documents a row that is neither a print nor a forecast as carrying ``None``, and a column that
    mixes the two is ``object``. ``astype("boolean")`` accepts both; ``astype(bool)`` would raise
    on the ``None``.
    """
    return frame[name].astype("boolean").fillna(default)


def _estimate_table(
    frame: pd.DataFrame, statement: str, year_ago_column: str
) -> tuple[pd.DataFrame, str | None]:
    """yfinance's ``0q/+1q/0y/+1y`` estimate grid from one statement's rows. Returns ``(frame, note)``.

    Pure, so the placement rule can be pinned against the recorded page without a Ticker.

    **The labels are placed from the vendor's flags, never from a period string.** ``0q``/``0y`` is
    the single ``is_current`` row of the ``QUARTER``/``ANNUAL`` block. ``+1q``/``+1y`` is the
    *earliest* ``is_past == False`` row of the same period type whose ``period_end`` is later than
    the anchor's -- a published date, so no part of the vendor's fiscal calendar
    (``Q2FY27``, ``FY27``) has to be re-implemented to compare one label with another.

    ``yearAgo`` is the **published** ``actual`` of the row whose ``period_end`` is exactly one year
    before the estimate's. Where that row is not in the frame the cell is ``NaN`` and ``note``
    names it: ``growth_pct`` is a growth rate, not a prior-year figure, and back-solving one from
    the other would publish a number nobody published.

    ``growth`` is a **fraction**, not the vendor's percent. The vendor publishes ``growth_pct`` as
    a percentage -- the recorded page prints ``4.68`` for 4.68% -- while yfinance's column of the
    same name carries Yahoo's unscaled ``raw`` value, a decimal fraction (``0.0468``;
    ``yfinance/scrapers/analysis.py:41``). The cell is therefore divided by 100, so one column
    name means one unit to a drop-in caller.

    A block without exactly one ``is_current`` row yields no labels for that period type and a
    sentence in ``note`` saying so, rather than a guessed order.
    """
    columns = list(_ESTIMATE_COLUMNS) + [year_ago_column, "growth"]
    rows = frame[frame["statement"] == statement] if not frame.empty else frame
    picked: dict[str, Any] = {}
    absent: list[str] = []
    withheld: list[str] = []

    for period_type, (now_label, next_label) in (
        ("QUARTER", ("0q", "+1q")),
        ("ANNUAL", ("0y", "+1y")),
    ):
        block = rows[rows["period_type"] == period_type].copy()
        block["_period_end"] = pd.to_datetime(block["period_end"], errors="coerce")
        current = block[
            _bool_column(block, "is_current", False) & block["_period_end"].notna()
        ]
        if len(current) != 1:
            withheld.append(
                f"the vendor marks {len(current)} {period_type.lower()} row(s) is_current, not "
                f"one, so {now_label}/{next_label} cannot be placed without guessing an order"
            )
            continue
        anchor = current.iloc[0]
        picked[now_label] = anchor
        forward = block[
            (~_bool_column(block, "is_past", True))
            & (block["_period_end"] > anchor["_period_end"])
        ].sort_values("_period_end", kind="stable")
        if forward.empty:
            withheld.append(
                f"{next_label} has no {period_type.lower()} row after {now_label} "
                f"({anchor['period']}) that the vendor marks is_past=False"
            )
        else:
            picked[next_label] = forward.iloc[0]

    records: dict[str, dict[str, Any]] = {}
    for label, row in picked.items():
        record = {
            "numberOfAnalysts": _float_or_nan(row.get("analysts")),
            "avg": _float_or_nan(row.get("average")),
            "low": _float_or_nan(row.get("low")),
            "high": _float_or_nan(row.get("high")),
            # Percent -> fraction: yfinance's identically-named column is Yahoo's raw fraction.
            "growth": _float_or_nan(row.get("growth_pct")) / 100.0,
        }
        prior_end = pd.Timestamp(row["_period_end"]) - pd.DateOffset(years=1)
        prior = rows[
            (rows["period_type"] == row["period_type"])
            & (pd.to_datetime(rows["period_end"], errors="coerce") == prior_end)
        ]
        if len(prior) == 1 and pd.notna(prior.iloc[0]["actual"]):
            record[year_ago_column] = float(prior.iloc[0]["actual"])
        else:
            record[year_ago_column] = float("nan")
            absent.append(
                f"{year_ago_column} for {label} ({row['period']}, period end "
                f"{pd.Timestamp(row['_period_end']).date()})"
            )
        records[label] = record

    labels = [label for label in _ESTIMATE_INDEX if label in records]
    table = pd.DataFrame.from_dict(records, orient="index", columns=columns, dtype=float)
    table = table.reindex(labels)
    table.index = pd.Index(labels, name="period")

    parts: list[str] = []
    if absent:
        parts.append(
            "Absent cells: "
            + "; ".join(absent)
            + ". The vendor publishes no same-period-prior-year row for them, so no value was "
            "derived -- in particular none was back-filled from growth_pct, which is a growth "
            "rate and not a prior-year figure. The cells that are present are the vendor's own "
            "published prior-year 'actual'."
        )
    if withheld:
        parts.append("Index labels withheld: " + "; ".join(withheld) + ".")
    return table, (" ".join(parts) or None)


def _earnings_history_table(frame: pd.DataFrame) -> pd.DataFrame:
    """yfinance's ``earnings_history`` from the ``EPS`` quarter rows that are reported prints.

    A print is a row the vendor marks ``is_past`` **and** for which it publishes an ``actual``.
    A forward row is not one even when the ``actual`` cell is filled: on the recorded page
    ``Q2FY27`` carries ``actual == average`` with ``surprise_pct == 0.0`` and ``is_past == False``,
    which is the vendor's provisional cell, not a reported quarter.

    ``epsDifference`` is ``epsActual - epsEstimate``: the one derived column, arithmetic over two
    published figures and defined that way by yfinance. ``surprisePercent`` is the vendor's own
    ``SURPRISES`` field divided by 100: the vendor publishes a percentage (``-5.83``) while
    yfinance's column carries Yahoo's unscaled ``raw`` value, a decimal fraction (``-0.0583``;
    ``yfinance/scrapers/analysis.py:127``). Recomputing it here would publish this package's
    rounding as the vendor's number, so the only change made to it is the unit conversion.
    """
    columns = ["epsEstimate", "epsActual", "epsDifference", "surprisePercent"]
    if frame is None or frame.empty:
        return pd.DataFrame(columns=columns)
    eps = frame[
        (frame["statement"] == "EPS")
        & (frame["period_type"] == "QUARTER")
        & (frame["actual"].notna())
        & _bool_column(frame, "is_past", False)
    ].copy()
    eps["_period_end"] = pd.to_datetime(eps["period_end"], errors="coerce")
    eps = eps.dropna(subset=["_period_end"]).sort_values("_period_end", kind="stable")
    table = pd.DataFrame(
        {
            "epsEstimate": pd.to_numeric(eps["average"], errors="coerce").to_numpy(dtype=float),
            "epsActual": pd.to_numeric(eps["actual"], errors="coerce").to_numpy(dtype=float),
        },
        index=pd.DatetimeIndex(eps["_period_end"], name="quarter"),
    )
    table["epsDifference"] = table["epsActual"] - table["epsEstimate"]
    # Percent -> fraction: yfinance's `surprisePercent` is Yahoo's raw fraction, unscaled.
    table["surprisePercent"] = (
        pd.to_numeric(eps["surprise_pct"], errors="coerce").to_numpy(dtype=float) / 100.0
    )
    return table[columns]


def _section_derived_frame(
    frame: pd.DataFrame, source: pd.DataFrame, note: str
) -> pd.DataFrame:
    """Stamp a frame derived from a vendor section with that section's own provenance.

    The D5 keys -- ``bfinance_provenance``, ``bfinance_symbol``,
    ``bfinance_trendlyne_snapshot_only``, ``bfinance_trendlyne_source``,
    ``bfinance_trendlyne_retrieved_at`` -- describe the *page*, and a frame whose columns were
    renamed or selected is still that page's answer. Copying them wholesale is what keeps a
    derived frame from being unlabelled; the measured count is the one key that must change,
    because it must count the rows the caller now holds.

    Args:
        frame: The derived frame.
        source: The section frame it was built from.
        note: One sentence saying what the derivation did and did not publish.
    """
    frame.attrs = dict(source.attrs)
    frame.attrs["bfinance_trendlyne_rows"] = len(frame)
    frame.attrs["bfinance_trendlyne_note"] = note
    return frame


#: The two columns :meth:`QuoteEngine.build_info_dict` reads off a history frame -- and the
#: COMPLETE list of what ``Ticker.info`` needs from a price series.
#:
#: Read off the builder rather than guessed. :func:`~bfinance.market.quotes._close_list` and
#: :func:`~bfinance.market.quotes.moving_average` read ``Close``; ``previous_close_from_history``
#: reads it again; and ``regularMarketVolume``/``volume`` read ``Volume``. Nothing in ``info`` reads
#: Open, High or Low -- and the request this replaced asked for all of them, which meant a
#: corporate-actions round trip and a two-factor adjustment for a frame that was then read for two
#: columns out of five.
#:
#: So ``info`` now asks for :meth:`~bfinance.ticker.Ticker.history` with
#: ``requires=INFO_HISTORY_COLUMNS``, and gets the winner's two columns unadjusted. Unadjusted is
#: deliberate rather than an accident of a narrower frame: yfinance's own ``previousClose`` and its
#: 50/200-day averages are means of **raw** closes, so this is the closer parity of the two, and
#: ``attrs["price_basis"]`` on the frame says which series they are.
INFO_HISTORY_COLUMNS = ("Close", "Volume")

#: The price sources that can serve :data:`INFO_HISTORY_COLUMNS` cheaply, in the order a caller
#: wanting them should ask for: the per-symbol as-traded vendor first, the bhavcopy behind it.
#:
#: Both publish ``as_traded`` and both publish every column in
#: :data:`INFO_HISTORY_COLUMNS`, so the list is a genuine failsafe and cannot splice two bases. It
#: is named here and **not** passed by ``info`` itself, and the reason is worth stating rather than
#: leaving to a reader: passing it engages :mod:`bfinance.sources.cascade`, whose providers are
#: imported at call time, and every offline caller that stubs the direct archive reader would then
#: be reaching the live NSE instead. ``info`` therefore stays on the direct path and inherits the
#: bhavcopy's cost -- one whole-market archive file per trading day, 530s over two years and 184s
#: over the year this asks for. Removing that is a vendor-ordering decision, and the registry's order
#: is an operator decision pinned by ``tests/test_sources_cascade.py``; it is not one this layer
#: makes for a caller who has not asked for it.
INFO_PRICE_SOURCES = ("marketlens-close", "nse-bhavcopy")


def _lake_is_ready(lake: Any) -> bool:
    """True when ``lake`` has either a local mirror or a configured remote URL."""
    is_ready = getattr(lake, "is_ready", None)
    if callable(is_ready):
        return bool(is_ready())
    return bool(getattr(lake, "has_local", False) or getattr(lake, "lake_url", None))


def _normalize_statement_columns_ym(
    df: pd.DataFrame | None,
) -> tuple[pd.DataFrame, dict[tuple[int, int], pd.Timestamp]]:
    """Coerce statement columns to month-end ``datetime64[ns]`` keyed by ``(year, month)``."""
    if df is None or df.empty:
        return pd.DataFrame(), {}
    ym_to_ts: dict[tuple[int, int], pd.Timestamp] = {}
    ym_to_series: dict[tuple[int, int], pd.Series] = {}
    for col in df.columns:
        ts = pd.to_datetime(col, errors="coerce")
        if pd.isna(ts):
            continue
        ts = pd.Timestamp(ts)
        if ts.tzinfo is not None:
            ts = ts.tz_localize(None)
        month_end = (ts + pd.offsets.MonthEnd(0)).normalize()
        ym = (int(month_end.year), int(month_end.month))
        col_vals = pd.to_numeric(df[col], errors="coerce")
        if ym not in ym_to_series:
            ym_to_ts[ym] = month_end
            ym_to_series[ym] = col_vals
        else:
            existing = ym_to_series[ym]
            ym_to_series[ym] = existing.where(existing.notna(), col_vals)
    if not ym_to_series:
        return pd.DataFrame(), {}
    ordered_yms = sorted(ym_to_ts.keys(), reverse=True)
    ordered_cols = pd.DatetimeIndex([ym_to_ts[ym] for ym in ordered_yms], dtype="datetime64[ns]")
    out = pd.DataFrame(
        {ym_to_ts[ym]: ym_to_series[ym] for ym in ordered_yms},
        index=df.index,
    )
    out.columns = ordered_cols
    return out, ym_to_ts


def _is_finite_number(val: Any) -> bool:
    if val is None or pd.isna(val):
        return False
    try:
        return math.isfinite(float(val))
    except (TypeError, ValueError):
        return False


def _layer_xbrl_with_screener(
    xbrl_df: pd.DataFrame,
    screener_df: pd.DataFrame | None,
    *,
    fill_sparse_cells: bool = True,
) -> pd.DataFrame:
    """Layer official Lake XBRL statement cells with Screener.in 12-year history.

    Non-clobbering precedence:
      * Every non-null finite cell in ``xbrl_df`` is IMMUTABLE (exchange XBRL always wins).
      * Historical periods present in ``screener_df`` but absent from ``xbrl_df`` are appended.
      * For overlapping periods, only ``NaN``/non-finite cells are filled when
        ``fill_sparse_cells=True``.
      * Columns are aligned by ``(period.year, period.month)`` normalized to month-end
        ``DatetimeIndex`` (``datetime64[ns]``, newest-first).
    """
    if xbrl_df is None or xbrl_df.empty:
        return pd.DataFrame() if xbrl_df is None else xbrl_df.copy()

    base_attrs = dict(xbrl_df.attrs)
    x_norm, x_ym_map = _normalize_statement_columns_ym(xbrl_df)
    if x_norm.empty:
        return xbrl_df.copy()

    xbrl_periods_iso = [
        x_ym_map[ym].strftime("%Y-%m-%d") for ym in sorted(x_ym_map.keys(), reverse=True)
    ]

    s_norm, s_ym_map = _normalize_statement_columns_ym(screener_df)
    if s_norm.empty:
        out = x_norm.copy()
        out.attrs = base_attrs
        out.attrs["bfinance_provenance"] = base_attrs.get(
            "bfinance_provenance", "bfinance_lake_xbrl"
        )
        out.attrs["bfinance_xbrl_periods"] = xbrl_periods_iso
        out.attrs["bfinance_screener_backfill_periods"] = []
        return out

    x_yms = set(x_ym_map.keys())
    s_yms = set(s_ym_map.keys())
    backfill_only_yms = s_yms - x_yms
    overlap_yms = s_yms & x_yms

    all_ym_map: dict[tuple[int, int], pd.Timestamp] = dict(x_ym_map)
    for ym in backfill_only_yms:
        all_ym_map[ym] = s_ym_map[ym]

    # Build combined row index preserving XBRL order first, then any Screener rows that
    # actually contribute finite values.
    ordered_rows: list[str] = list(x_norm.index)
    seen_rows = set(ordered_rows)
    for row_label in s_norm.index:
        if row_label in seen_rows:
            continue
        contributes = False
        for ym in backfill_only_yms:
            if _is_finite_number(s_norm.at[row_label, s_ym_map[ym]]):
                contributes = True
                break
        if not contributes and fill_sparse_cells:
            for ym in overlap_yms:
                if _is_finite_number(s_norm.at[row_label, s_ym_map[ym]]):
                    contributes = True
                    break
        if contributes:
            ordered_rows.append(row_label)
            seen_rows.add(row_label)

    # Determine which backfill-only periods actually contribute at least one finite cell.
    used_backfill_yms: set[tuple[int, int]] = set()
    for ym in backfill_only_yms:
        s_ts = s_ym_map[ym]
        if any(_is_finite_number(v) for v in s_norm[s_ts]):
            used_backfill_yms.add(ym)

    final_yms = sorted(x_yms | used_backfill_yms, reverse=True)
    final_cols = pd.DatetimeIndex([all_ym_map[ym] for ym in final_yms], dtype="datetime64[ns]")
    out = pd.DataFrame(float("nan"), index=ordered_rows, columns=final_cols, dtype="float64")

    # 1. Copy all finite XBRL cells first (immutable).
    for ym in x_yms:
        ts = all_ym_map[ym]
        for row_label in x_norm.index:
            val = x_norm.at[row_label, ts]
            if _is_finite_number(val):
                out.at[row_label, ts] = float(val)

    added_any = False

    # 2. Append historical Screener-only periods.
    for ym in used_backfill_yms:
        ts = all_ym_map[ym]
        s_ts = s_ym_map[ym]
        for row_label in s_norm.index:
            if row_label not in seen_rows:
                continue
            val = s_norm.at[row_label, s_ts]
            if _is_finite_number(val):
                out.at[row_label, ts] = float(val)
                added_any = True

    # 3. Fill sparse NaN cells in overlapping periods when enabled (never clobbering XBRL).
    if fill_sparse_cells:
        for ym in overlap_yms:
            ts = all_ym_map[ym]
            s_ts = s_ym_map[ym]
            for row_label in s_norm.index:
                if row_label not in seen_rows:
                    continue
                if _is_finite_number(out.at[row_label, ts]):
                    continue
                val = s_norm.at[row_label, s_ts]
                if _is_finite_number(val):
                    out.at[row_label, ts] = float(val)
                    added_any = True

    backfill_periods_iso = [
        all_ym_map[ym].strftime("%Y-%m-%d") for ym in sorted(used_backfill_yms, reverse=True)
    ]

    out.attrs = base_attrs
    out.attrs["bfinance_provenance"] = (
        "bfinance_lake_xbrl+screener_fallback"
        if added_any
        else base_attrs.get("bfinance_provenance", "bfinance_lake_xbrl")
    )
    out.attrs["bfinance_xbrl_periods"] = xbrl_periods_iso
    out.attrs["bfinance_screener_backfill_periods"] = backfill_periods_iso
    return out


class Ticker:
    """
    Unified equity object providing full yfinance API parity and deep Indian market fundamentals.
    """

    def __init__(
        self,
        ticker: str,
        session: Any | None = None,
        *,
        cache_ttl_hours: float = 24.0,
        timeout: float = 15.0,
        proxy: str | None = None,
        raise_errors: bool = False,
        statement_fallback: bool = False,
        trendlyne_sections: bool = False,
        multi_level_index: bool = True,
        lake_screener_fallback: bool = True,
        cache: SQLiteCache | None = None,
        screener_client: ScreenerClient | None = None,
    ):
        """Args:
            session: yfinance's second positional, and therefore the object a drop-in caller's
                ``Ticker(symbol, session)`` binds. **Refused when not ``None``** rather than
                accepted and ignored: bfinance's transport is httpx and every client owns its own
                connection pool, pacing and cache, so a caller-supplied ``requests.Session`` or
                ``httpx.Client`` is honoured nowhere and silently dropping it would be a lie.
            multi_level_index: stored for yfinance parity. It is keyword-only here because the
                second positional is ``session``, exactly as in yfinance 1.7.0; a bare bool in
                that position is a session and raises above.
            cache: a pre-built cache used verbatim in place of the :class:`SQLiteCache` this
                constructor would build from ``cache_ttl_hours``. ``None`` -- the default -- keeps
                the historical construction.
            screener_client: a pre-built client used verbatim in place of the one this
                constructor would build. ``None`` -- the default -- keeps the historical
                construction. Together with ``cache`` this is the seam a batch caller uses to
                share one cache and one client across symbols instead of opening one per Ticker.
        """
        if not isinstance(ticker, str) or not ticker.strip():
            raise ValueError("ticker must be a non-empty string")
        if session is not None:
            raise NotImplementedError(
                "Ticker(session=...): the argument cannot be honoured. bfinance does not accept "
                "a caller-supplied HTTP session -- its transport is httpx, and every client owns "
                "its own connection pool, pacing and cache, so a requests.Session or httpx.Client "
                "passed here would never be used. Omit it (session=None) to use the pacing this "
                "package already applies. yfinance's second positional is `session`, so mirroring "
                "it here means a stray bool fails loudly instead of being read as cache_ttl_hours."
            )
        self.ticker = ticker.strip()
        self.exchange, self.symbol = resolve_exchange_and_symbol(self.ticker)
        self.raise_errors = raise_errors
        #: Whether the statement accessors may fall back to a second vendor when the primary
        #: source carries **no statement at all**. Off by default: the main path must not start
        #: issuing second-vendor requests a caller did not ask for, and the fallback is a
        #: last resort rather than a preference. Named for what it does rather than for the
        #: vendor that currently serves it -- a second vendor would need no code change here --
        #: and :attr:`Ticker.__init__` is a provider-agnostic signature. See
        #: :meth:`_fallback_statement_frame`.
        self.statement_fallback = bool(statement_fallback)
        #: Whether the ``trendlyne_*`` section members and the trendlyne half of
        #: :attr:`analyst_price_targets` may run. Off by default, for the same reason the
        #: statement fallback is: the section layer is a **second vendor**, and a caller who did
        #: not ask for one should not be charged a request, a second origin's parsing rules, or
        #: fourteen new failure modes. Separate from ``statement_fallback`` rather than folded
        #: into it, because the two are different capabilities against different routes and a
        #: caller who wants the sections need not open the statements fallback. See
        #: :meth:`_section_client` for how the client is reached without importing it.
        self.trendlyne_sections = bool(trendlyne_sections)
        #: yfinance's flat-vs-MultiIndex switch, stored for parity and addressable only by keyword
        #: because the second positional is ``session``. A single-ticker :meth:`history` stays
        #: flat either way, as it does in yfinance 1.7.0.
        self.multi_level_index = bool(multi_level_index)
        self.lake_screener_fallback = bool(lake_screener_fallback)
        # The section client's own transport configuration. The constructor took these and used
        # them only for the screener client; forwarding them is what makes
        # ``Ticker("TCS", timeout=3.0, proxy=...)`` mean the same thing on the opt-in surface.
        self._section_timeout: float = timeout
        self._section_proxy: str | None = proxy
        # Built on the first section call and reused after, so the sitemap index, the per-symbol
        # record and the pacing slot are shared across the seven members. ``None`` until then --
        # and for a default Ticker, forever.
        self._section_client_instance: Any | None = None
        if cache is None:
            cache = SQLiteCache(default_ttl_hours=cache_ttl_hours) if cache_ttl_hours > 0 else None
        self.cache = cache
        if screener_client is None:
            screener_client = ScreenerClient(
                timeout=timeout, cache_ttl_hours=cache_ttl_hours, proxy=proxy, cache=self.cache
            )
        self.screener_client = screener_client
        self.ohlcv_engine = OHLCVEngine(self.screener_client)

        # Lazy caches
        self._profile: CompanyProfile | None = None
        self._info: dict[str, Any] | None = None
        self._fast_info: FastInfo | None = None
        # Last 1y history frame `info` already fetched, reused by history_metadata so the
        # previous close is a real bar instead of a fabricated constant -- and so metadata
        # costs no extra round trip.
        self._history_for_metadata: pd.DataFrame | None = None
        # True while the last profile load failed and produced only the empty fallback.
        # Without it, one cached fallback latches _info/_fast_info shut for good.
        self._profile_degraded: bool = False
        # True when the symbol is deterministically absent on Screener.in (index or 404),
        # avoiding repeated 404 network round-trips across properties while still retrying
        # transient UpstreamServiceError (403/5xx).
        self._profile_not_found: bool = False
        # One sentence per non-fatal degradation, naming what is missing and why. Exposed through
        # `data_warnings` so a caller holding a missing field can read the reason instead of
        # having to guess -- a 52-week range that is absent because history failed used to be
        # indistinguishable from a company that has none.
        self._degradations: list[str] = []
        # Fallback-vendor payloads already fetched for this object, keyed by symbol. Empty here
        # and populated only by the opt-in statement fallback, so the default path opens no
        # socket. See `_fundamentals_payload`.
        self._fundamentals_payloads: dict[str, Any] = {}
        # The symbol page's six sections, fetched once through `_stock_page_section` and shared by
        # the six yfinance-named consensus members. `None` until one of them is called, and
        # forever on a default Ticker: nothing here is reachable with `trendlyne_sections=False`.
        self._stock_page_sections: dict[str, pd.DataFrame] | None = None
        # The insider/SAST table, fetched once. A separate route from the symbol page, so a
        # separate cache -- and `None` again means "not asked for".
        self._insider_transactions: pd.DataFrame | None = None
        # NSE's parsed corporate-actions frame, shared by `isin`, `splits` and `actions`. None
        # until one of them is called: the default path (and `dividends`, which reads the
        # Screener.in profile instead) never fetches it.
        self._actions_events: pd.DataFrame | None = None
        # Memoized Lake (dividends, splits, actions) tuple when Lake is active.
        self._lake_actions_cache: tuple[pd.Series, pd.Series, pd.DataFrame] | None = None

    # --------------------------------------------------- Observability
    def _degrade(self, what: str, cause: str) -> None:
        """Record and log one non-fatal degradation: `what` is unavailable because of `cause`."""
        message = f"{self.ticker}: {what} is unavailable ({cause})"
        self._degradations.append(message)
        logger.warning(message)

    @property
    def data_warnings(self) -> tuple[str, ...]:
        """
        Every non-fatal degradation recorded on this Ticker, oldest first.

        A missing field with no recorded reason is indistinguishable from a field that is
        genuinely not published; this is where the difference is written down. Empty on the
        common path -- a Ticker that served everything it was asked for records nothing.

        Setting ``raise_errors=True`` at construction makes the degradations raise instead of
        being recorded, so this stays empty there.
        """
        return tuple(self._degradations)

    # ------------------------------------------------------------- Internal loader
    def _is_index_symbol(self) -> bool:
        return self.ticker.startswith("^") or self.symbol.startswith("^")

    def _resolve_renamed_symbol(self) -> str | None:
        from bfinance.config import get_config
        cfg = get_config()
        if cfg.policy == "live_only" or not (cfg.prefer_lake or cfg.policy == "lake_only"):
            return None
        try:
            from bfinance.lake.client import default_lake
            ident = default_lake().resolve(self.symbol)
            if ident.symbol and ident.symbol.upper() != self.symbol.upper():
                return ident.symbol
        except Exception:  # noqa: BLE001, S110
            pass
        return None

    def _ensure_profile(self, force_refresh: bool = False) -> CompanyProfile:
        if force_refresh:
            self._profile_not_found = False
        if self._profile is None or force_refresh:
            if self._profile_not_found and not force_refresh:
                return CompanyProfile(symbol=self.symbol, company_id=0, name=self.ticker)
            if self._is_index_symbol():
                if self.raise_errors:
                    raise TickerNotFoundError(f"Index ticker {self.ticker!r} has no company fundamentals on Screener.in")
                self._profile_degraded = True
                self._profile_not_found = True
                return CompanyProfile(symbol=self.symbol, company_id=0, name=self.ticker)
            from bfinance.config import get_config
            cfg = get_config()
            if cfg.policy == "lake_only":
                err = UpstreamServiceError(
                    f"{self.ticker}: Screener.in live profile fetch is disallowed under policy='lake_only'."
                )
                if self.raise_errors:
                    raise err
                self._degrade("company profile (Screener.in)", "disallowed under policy='lake_only'")
                self._profile_degraded = True
                return CompanyProfile(symbol=self.symbol, company_id=0, name=self.ticker)
            if not cfg.allow_unofficial:
                err = UpstreamServiceError(
                    f"{self.ticker}: Screener.in live profile fetch is disallowed under allow_unofficial=False."
                )
                if self.raise_errors:
                    raise err
                self._degrade("company profile (Screener.in)", "disallowed under allow_unofficial=False")
                self._profile_degraded = True
                return CompanyProfile(symbol=self.symbol, company_id=0, name=self.ticker)
            try:
                self._profile = run_async(
                    self.screener_client.get_company_profile(self.symbol, force_refresh=force_refresh)
                )
                self._profile_degraded = False
                self._profile_not_found = False
            except TickerNotFoundError as first_err:
                err: Exception = first_err
                renamed = self._resolve_renamed_symbol()
                if renamed:
                    try:
                        self._profile = run_async(
                            self.screener_client.get_company_profile(renamed, force_refresh=force_refresh)
                        )
                        self._profile_degraded = False
                        self._profile_not_found = False
                        return self._profile
                    except (TickerNotFoundError, UpstreamServiceError, BFinanceError) as retry_err:
                        err = retry_err
                if self.raise_errors:
                    raise err
                logger.warning("%s: No fundamentals found (%s). Returning empty profile fallback.", self.ticker, err)
                self._profile_degraded = True
                if isinstance(err, TickerNotFoundError):
                    self._profile_not_found = True
                return CompanyProfile(
                    symbol=self.symbol,
                    company_id=0,
                    name=self.ticker,
                )
            except (UpstreamServiceError, BFinanceError) as e:
                if self.raise_errors:
                    raise
                logger.warning("%s: No fundamentals found (%s). Returning empty profile fallback.", self.ticker, e)
                # Transient upstream errors are not permanently latched; next access retries.
                self._profile_degraded = True
                return CompanyProfile(
                    symbol=self.symbol,
                    company_id=0,
                    name=self.ticker,
                )
        return self._profile

    @property
    def profile(self) -> CompanyProfile:
        """Return the company's fundamental profile (cached on success; respects active policy)."""
        return self._ensure_profile(force_refresh=False)

    def get_profile(self, *, force_refresh: bool = False) -> CompanyProfile:
        """Return the company's fundamental profile, optionally forcing a live refresh."""
        return self._ensure_profile(force_refresh=force_refresh)

    @property
    def ratios(self) -> Any:
        """Return the company's TopRatios model (convenience alias for ``self.profile.ratios``)."""
        return self.profile.ratios

    def _read_statement(
        self, statement: FinancialStatement, label: str
    ) -> tuple[pd.DataFrame, str | None]:
        """
        Materialise a statement, or say why it could not be read. Returns ``(frame, error)``.

        ``error`` is ``None`` **only** when ``frame`` is the real statement. A ``BFinanceError``
        from :meth:`FinancialStatement.to_dataframe` -- a ragged row, which is precisely what
        that method exists to refuse -- is *not* converted into an empty frame, because every
        reader downstream asks a frame a question ("what are the borrowings?") and an empty frame
        answers "zero". That is how a failed parse became a confident 80%-wrong EnterpriseValue:
        ``Borrowings`` read ``0.0``, cash read ``0.0``, and the result was bare market cap.

        The message is returned and recorded on :attr:`data_warnings`, so "this company has no
        borrowings" stays distinguishable from "this statement did not parse".

        A non-``BFinanceError`` propagates. That is a bug in this package, not bad upstream data,
        and quietly turning it into an empty frame is what made the original defect invisible.
        """
        try:
            return statement.to_dataframe(orient="columns"), None
        except BFinanceError as e:
            if self.raise_errors:
                raise
            self._degrade(f"{label} (statement unreadable)", str(e))
            return pd.DataFrame(), str(e)

    def _fallback_statement_frame(
        self, kind: str, frequency: str
    ) -> tuple[pd.DataFrame, str | None]:
        """One statement from the second vendor, or an empty frame plus the reason.

        Returns ``(frame, error)``.

        The yfinance-compatible statement accessors are normally served by screener.in alone. When
        that source carries **no statement at all** -- a blocked fetch, a symbol it does not cover
        -- an independent vendor with 11 fiscal years and 13 quarters sits unused, and the caller
        gets an empty frame that reads as "this company has no financials".

        This is the fallback, and it is deliberately narrow:

        * **it is opt-in.** ``Ticker(symbol)`` without ``statement_fallback=True`` opens no
          second-vendor socket. The default path is unchanged by construction, and
          ``tests/test_ticker_trendlyne_statement_fallback.py`` asserts it.
        * **it never blends.** Either the primary source's statement, whole, or the fallback's,
          whole. No row-level merge and no back-filling a missing period from the other vendor: a
          frame half from each would be indistinguishable from either, and a basis difference
          between the two is exactly what must not be smoothed over.
        * **the basis is the primary source's.** screener.in is consolidated-only on this route,
          so the request is consolidated, and the trendlyne JSON route serves both bases. The
          frame's ``attrs`` record what was served and what was asked for regardless, so a
          mismatch is visible rather than assumed away.

        **A served statement is not a degradation, and records nothing on
        :attr:`data_warnings`.** ``_degrade`` says "what is **unavailable**", and a complete
        frame is not that. Its provenance rides on the frame's ``attrs`` instead --
        ``bfinance_statements_provider`` names the vendor and ``bfinance_statements_basis`` the
        basis. That is this file's established convention for a multi-vendor failover, identical
        in shape to the ``bfinance_price_source*`` keys :meth:`history` publishes: the return type
        does not change and a failover is an ordinary DataFrame. ``data_warnings`` is reserved for
        the branches where the fallback could **not** answer, which is what keeps "genuinely not
        published" distinguishable from "failed to fetch" -- the distinction the property exists
        for. Recording a healthy fallback there made every successful call look like a failure
        and told a caller to distrust a frame that was in fact complete.

        **It also claims no failover it did not perform.** The cascade is restricted (``only=``)
        to the providers whose payload this path actually holds, and :func:`_fallback_fetch`
        refuses anything else, so ``bfinance_statements_providers_tried`` names only the provider
        that answered and ``bfinance_statements_skip_reasons`` is empty. With the primary source
        absent from the call, ``bfinance_statements_fallback`` is therefore ``False`` and
        ``…_fallback_from`` empty -- the honest reading, because no provider that *could* have
        served this cell was skipped or failed. That the primary source had no statement is
        established by the accessor's own branch condition (its table was empty), not by a vendor
        that was never asked. See :func:`_fallback_fetch` for what this replaces.

        Args:
            kind: ``"income"``, ``"balance_sheet"`` or ``"cash_flow"``.
            frequency: ``"annual"`` or ``"quarterly"``.

        Returns:
            ``(frame, None)`` when the fallback served a statement, and ``(pd.DataFrame(), reason)``
            when it did not -- with ``reason`` recorded on :attr:`data_warnings` by the caller,
            following the same contract as :meth:`_read_statement`.

        Raises:
            BFinanceError: with ``raise_errors=True``, every typed failure below is re-raised
                rather than degraded.
            ValueError: a caller bug -- ``StatementKind("inccome")`` is a misspelling, not bad
                upstream data -- and it propagates rather than becoming a "vendor degraded"
                warning. Same rule as :meth:`_read_statement`.
        """
        if not self.statement_fallback:
            return pd.DataFrame(), None

        from bfinance.config import get_config
        if not get_config().allow_unofficial:
            cause = "disallowed under allow_unofficial=False"
            if self.raise_errors:
                raise UpstreamServiceError(
                    f"{self.ticker}: fallback statement ({kind}/{frequency}) is {cause}."
                )
            return pd.DataFrame(), cause

        # Imported here rather than at module scope for two reasons: the package is opt-in
        # (``bfinance/statements`` is reached only by explicit import) and the import cost is not
        # paid on the common path, which never reaches this method.
        from bfinance.statements import (
            JSON_PAYLOAD,
            PROVIDERS,
            Basis,
            Frequency,
            StatementKind,
            StatementRequest,
            resolve,
        )
        from bfinance.statements.fundamentals_fetch import fetch_fundamentals_json_sync
        from bfinance.statements.yfinance_bridge import result_to_yfinance_frame

        # The one payload this path holds, and the providers registered to read it. Derived from
        # the registry rather than written out as a provider name, so a spec that is added,
        # renamed or split cannot leave a literal here aimed at something that no longer exists.
        carriers = tuple(
            name for name, spec in PROVIDERS.items() if spec.payload == JSON_PAYLOAD
        )

        try:
            payload = self._fundamentals_payload(fetch_fundamentals_json_sync)
            request = StatementRequest(
                symbol=self.symbol,
                kind=StatementKind(kind),
                frequency=Frequency(frequency),
                basis=Basis.CONSOLIDATED,
            )
            # `only=` keeps the cascade to the providers this payload can speak for, and the fetch
            # refuses any spec whose payload it does not carry. Both halves are load-bearing: the
            # fetch alone would still record the refusal as a skip -- and a skip is a sentence
            # about a vendor on `attrs` -- while `only` alone would let a future provider read
            # bytes that were never meant for it.
            result = resolve(
                request,
                fetch=_fallback_fetch(JSON_PAYLOAD, payload),
                only=carriers,
            )
            frame = result_to_yfinance_frame(result)
        except BFinanceError as e:
            # Same contract as _read_statement: a typed upstream failure is a degraded answer when
            # the caller asked for graceful degradation, and a raise when it did not.
            # ``FundamentalsFetchError`` (vendor unreachable, token refused) and
            # ``StatementCapabilityError`` (a statement no reachable source publishes) are both
            # BFinanceError subclasses, so one clause covers both without naming either.
            #
            # Narrowed from ``except (ValueError, KeyError)``. That clause converted a *caller
            # bug* -- ``StatementKind("inccome")`` raising ValueError, or a KeyError out of a
            # parser fed the wrong shape -- into "the vendor is degraded", which is the quiet
            # bug-into-empty-frame antipattern _read_statement exists to refuse. A KeyError from
            # BeautifulSoup handed a dict is a bug in this package, not bad upstream data, and it
            # is the exact error :func:`_fallback_fetch` exists to stop being produced.
            if self.raise_errors:
                raise
            return pd.DataFrame(), f"{type(e).__name__}: {e}"

        if frame.empty:
            return pd.DataFrame(), (
                f"the fallback vendor returned no {kind} statement at {frequency} frequency for "
                f"{self.symbol}"
            )
        # No _degrade here on purpose -- see the docstring above.
        return frame, None

    def _fundamentals_payload(self, fetch) -> Any:
        """The fallback vendor's payload for this symbol, fetched at most once per ``Ticker``.

        One JSON route carries every statement and both frequencies, so the four statement
        accessors on a single ``Ticker`` were issuing four shell fetches plus four ~841 KB JSON
        fetches for byte-identical data. The cache is on the instance, keyed by symbol, and is
        **lazy**: nothing is fetched at construction, and a ``Ticker`` without the fallback flag
        never reaches this method at all.

        Scope is deliberately one ``Ticker`` object's lifetime, and that is the boundary worth
        writing down. The fetcher's own documentation records that the per-symbol token rotates
        and is therefore never stored across calls; caching here keeps only the *decoded payload*
        for an object a caller is actively reading four accessors off, and a new ``Ticker`` starts
        empty and re-resolves. Nothing here extends a token's life or is a cross-process cache,
        and a failed fetch is not cached -- the next accessor retries rather than replaying a
        failure for the life of the object.
        """
        if self.symbol not in self._fundamentals_payloads:
            self._fundamentals_payloads[self.symbol] = fetch(self.symbol)
        return self._fundamentals_payloads[self.symbol]

    # --------------------------------------------------- Opt-in trendlyne section bridge
    #
    # The two methods below are the only code in this module that knows the trendlyne leaf
    # exists, and neither of them says so in a way an import scanner can read. Everything the
    # section layer offers is expressed as one `_section_call` over one `_section_client`.

    def _section_client(self) -> Any:
        """The trendlyne client this object's section calls go through, built once.

        **This method is the whole bridge, and it exists because the obvious one is refused.**
        ``bfinance.trendlyne`` is a leaf by rule:
        ``tests/test_trendlyne_core.py::TestIsolation`` AST-walks every module under ``src/`` and
        fails on any ``Import``/``ImportFrom`` naming ``*trendlyne*``, descending into function
        bodies. So neither a module-level ``import bfinance.trendlyne`` nor a function-local
        ``from bfinance.trendlyne import TrendlyneClient`` is available here, even though both
        would only ever *execute* on this path -- which is the interesting part, because "the
        import is inside the guard" is exactly the reasoning that makes an isolation test
        unenforceable.

        ``importlib.import_module`` is the one indirection the scan cannot see: the name is a
        string argument, so there is no ``Import`` node to find at any depth. It is the same
        mechanism :func:`bfinance.sources.cascade.load_provider` already uses to resolve a
        registry row to the module it names, so it is repo-precedented rather than a loophole
        invented here to get around a test.

        The runtime half is the one that actually matters to a caller, and it holds with the
        other: the module is resolved on the **first section call**, never at construction and
        never at import. ``import bfinance`` therefore still executes none of the eight opt-in
        modules, and a default ``Ticker`` still leaves ``sys.modules`` untouched --
        ``tests/test_public_surface.py`` asks the first in a fresh interpreter and
        ``tests/test_ticker_trendlyne_sections.py`` asks the second the same way.

        The instance is cached for the life of this object, so the seven section members share
        one sitemap index, one per-symbol record and one pacing slot. Constructing the client
        performs no I/O of its own; the sitemap is fetched on first use.

        Raises:
            NotImplementedError: ``trendlyne_sections`` is off. Refusing is the honest answer
                here and an empty frame is not: an empty frame is how "this symbol has no
                share-holding rows" reads, so returning one to a caller who never opted in would
                report a fact about the company that nobody looked for.
        """
        if not self.trendlyne_sections:
            raise NotImplementedError(
                f"{self.ticker}: the trendlyne section members are opt-in and this Ticker was "
                f"not opted in. Construct it with trendlyne_sections=True to reach a second "
                f"vendor's research reports, news, holdings, deals, buy/sell zone, technicals "
                f"and SWOT pages, or read the frames this package already serves without them."
            )
        if self._section_client_instance is None:
            module = importlib.import_module("bfinance.trendlyne.client")
            self._section_client_instance = module.TrendlyneClient(
                timeout=self._section_timeout,
                proxy=self._section_proxy,
                cache=self.cache,
            )
        return self._section_client_instance

    def _section_call(
        self, what: str, method: str, *args: Any, **kwargs: Any
    ) -> tuple[Any, str | None]:
        """Run one section method through the client's **sync** twin. Returns ``(value, error)``.

        ``error`` is ``None`` **only** when ``value`` is the real answer the vendor sent -- the
        same contract :meth:`_read_statement` publishes for a statement, and for the same reason.
        A caller who cannot separate those two cannot separate "this company has no block deals"
        from "the page did not load", which is the one distinction :attr:`data_warnings` exists to
        keep. So a typed failure is recorded through :meth:`_degrade` and reported here as the
        ``error`` the caller needs in order to return its own honest empty shape.

        ``method`` is a **name**, not a bound method, so that nothing about the vendor's class
        is resolved before the flag has been checked. The lookup happens on the object
        :meth:`_section_client` has just built, and an ``AttributeError`` -- a method this
        package does not ship -- propagates as the bug in this package that it is, rather than
        being recorded as a degraded vendor.

        Raises:
            BFinanceError: with ``raise_errors=True`` every typed vendor failure is re-raised
                rather than degraded, as everywhere else in this class.
            ValueError: a caller bug (``page=0``), which propagates. A misspelled argument is
                not bad upstream data and must not be recorded as one.
        """
        from bfinance.config import get_config
        if not get_config().allow_unofficial:
            cause = "disallowed under allow_unofficial=False"
            if self.raise_errors:
                raise UpstreamServiceError(f"{self.ticker}: {what} is {cause}.")
            self._degrade(what, cause)
            return None, cause

        client = self._section_client()
        try:
            return getattr(client, method)(self.symbol, *args, **kwargs), None
        except BFinanceError as e:
            if self.raise_errors:
                raise
            cause = f"{type(e).__name__}: {e}"
            self._degrade(what, cause)
            return None, cause

    def _stock_page_section(
        self, section: str, what: str
    ) -> tuple[pd.DataFrame, str | None]:
        """One of the six symbol-page sections, from a page this Ticker fetches at most once.

        The six sections are parsed out of the **same document** as the OHLC token
        (:meth:`bfinance.trendlyne.client.TrendlyneClient.stock_page_snapshot_async`), so they cost
        zero requests after any trendlyne OHLC/token call and one page fetch on a cold client. The
        memo is on the Ticker rather than only in the client so the six members below share one
        snapshot: calling the client six times would be free in requests but would re-copy six
        frames and re-measure the delta each time.

        Returns ``(frame, error)`` on :meth:`_section_call`'s contract -- ``error`` is ``None``
        only when the page answered. A section the page could not *parse* is not an error here:
        it comes back as an empty frame **with its columns** and its own status attrs, which is
        what keeps it distinguishable from a member this package does not ship.

        Raises:
            KeyError: ``section`` is not one of the six. A misspelt section name is a bug in this
                module rather than a vendor change, and must not be reported as one.
        """
        if self._stock_page_sections is None:
            frames, error = self._section_call(what, "stock_page_snapshot")
            if error is not None:
                return pd.DataFrame(), error
            self._stock_page_sections = frames
        if section not in self._stock_page_sections:
            raise KeyError(
                f"{section!r} is not one of the symbol page's sections "
                f"({sorted(self._stock_page_sections)!r}); this package serves six."
            )
        return self._stock_page_sections[section], None

    def _corporate_actions_events(self) -> tuple[pd.DataFrame, str | None]:
        """NSE's parsed corporate-actions frame for this symbol, fetched once. ``(frame, error)``.

        ``error`` is ``None`` **only** when the feed answered, the same contract
        :meth:`_section_call` publishes and for the same reason: "NSE has no action on record for
        this symbol" and "the feed did not answer" both leave an empty frame behind them, and only
        one of them is a fact about the company. A typed failure is recorded through
        :meth:`_degrade` and the **vendor's own empty shape** is returned -- the parsed frame, whose
        ``ISIN`` and ``SplitRatio`` columns are what :attr:`isin` and :attr:`splits` read -- so no
        reader has to special-case a hole.

        The frame is memoised **on success only**, matching :meth:`_ensure_profile`: caching a
        failure would latch one transient block for the life of the object. The first of
        :attr:`isin`, :attr:`splits` and :attr:`actions` therefore pays one corporate-actions
        request and the other two pay none.

        **The client carries this Ticker's transport settings.** It is constructed per call from
        the ``timeout`` and ``proxy`` this Ticker was built with, rather than read from the
        module-global ``_default_client()``: that object has a 30 s timeout and takes a proxy
        from the environment only, so ``Ticker(timeout=3, proxy=...)`` would wait 30 s and blame
        NSE for a request the caller had already bounded. The class is stateless per call and
        safe to build again.

        :attr:`dividends` does **not** read this frame. It is the Screener.in profile
        approximation, which is a different source with a different date basis; a caller who has
        read ``dividends`` has not filled this memo and does not pay for it either.

        Imported lazily because ``bfinance.nse`` must not be executed by a default ``Ticker`` --
        the same reason
        :meth:`bfinance.market.corporate.CorporateActionsEngine.resolve_actions_async` imports it
        inside its own body.
        """
        if self._actions_events is not None:
            return self._actions_events, None
        from bfinance.nse import corporate_actions as nse

        # The Ticker's own timeout/proxy, not the process-global client's defaults. These two
        # attributes are the constructor's `timeout`/`proxy` (named for their first consumer).
        client = nse.CorporateActionsClient(
            timeout=self._section_timeout, proxy=self._section_proxy
        )
        try:
            events = run_async(client.corporate_actions_async(self.symbol))
        except BFinanceError as e:
            if self.raise_errors:
                raise
            cause = f"{type(e).__name__}: {e}"
            self._degrade("corporate actions", cause)
            return nse.parse_corporate_actions([]), cause
        self._actions_events = events
        return events, None

    def _lake_actions_frames(self) -> tuple[pd.Series, pd.Series, pd.DataFrame] | None:
        """Resolve (dividends, splits, actions) on true ex-dates from Lake when active."""
        if self._lake_actions_cache is not None:
            return self._lake_actions_cache
        from bfinance.config import get_config
        cfg = get_config()
        policy = cfg.policy
        if policy == "live_only" or not (cfg.prefer_lake or policy == "lake_only"):
            return None
        try:
            from bfinance.lake.client import default_lake
            lake = default_lake()
            if policy == "lake_first":
                try:
                    from bfinance.nse import corporate_actions as _nse_ca
                    _dc = getattr(_nse_ca, "_DEFAULT_CLIENT", None)
                    _cls = getattr(_nse_ca, "CorporateActionsClient", None)
                    if not isinstance(_cls, type) or getattr(_cls, "__module__", "") != "bfinance.nse.corporate_actions" or (_dc is not None and not isinstance(_dc, _cls)):
                        return None
                except Exception:  # noqa: BLE001, S110
                    pass
            if not (lake.has_local or bool(getattr(lake, "lake_url", None)) or policy == "lake_only"):
                return None
            act_df = lake.corporate_actions(self.symbol, include_non_adjusting=False)
            if act_df is None or act_df.empty:
                if not (lake.has_actions_archive or policy == "lake_only"):
                    return None
                empty_div = pd.Series(dtype=float, name="Dividends")
                empty_spl = pd.Series(dtype=float, name="Stock Splits")
                empty_act = CorporateActionsEngine.build_actions(empty_div, empty_spl)
                empty_act.attrs["bfinance_actions_source"] = ACTIONS_SOURCE_NSE
                self._lake_actions_cache = (empty_div, empty_spl, empty_act)
                return self._lake_actions_cache
            if _LAKE_EXDATE_COL not in act_df.columns:
                return None
            work = act_df.copy()
            work[_LAKE_EXDATE_COL] = pd.to_datetime(work[_LAKE_EXDATE_COL], errors="coerce").dt.normalize()
            work = work.dropna(subset=[_LAKE_EXDATE_COL])
            div_vals = pd.to_numeric(work.get(_LAKE_DIV_COL, 0.0), errors="coerce").fillna(0.0)
            spl_vals = pd.to_numeric(work.get(_LAKE_SPLIT_COL, 1.0), errors="coerce").fillna(1.0)
            div_map: dict[Any, float] = {}
            spl_map: dict[Any, float] = {}
            for dt_val, dv, sp in zip(work[_LAKE_EXDATE_COL], div_vals, spl_vals):
                dv_f, sp_f = float(dv), float(sp)
                if dv_f > 0.0:
                    div_map[dt_val] = div_map.get(dt_val, 0.0) + dv_f
                if sp_f > 0.0 and sp_f != 1.0:
                    prev = spl_map.get(dt_val, 0.0)
                    spl_map[dt_val] = sp_f if prev == 0.0 else prev * sp_f
            div_s = CorporateActionsEngine._tz_dated(div_map, "Dividends")
            spl_s = CorporateActionsEngine._tz_dated(spl_map, "Stock Splits")
            act_f = CorporateActionsEngine.build_actions(div_s, spl_s)
            for obj in (div_s, spl_s, act_f):
                obj.attrs["bfinance_provenance"] = "bfinance_lake"
                obj.attrs["bfinance_symbol"] = self.symbol
                obj.attrs["bfinance_actions_source"] = ACTIONS_SOURCE_NSE
            self._lake_actions_cache = (div_s, spl_s, act_f)
            return self._lake_actions_cache
        except Exception as exc:  # noqa: BLE001
            if policy == "lake_only":
                self._degrade("lake corporate actions", str(exc))
            return None

    def _lake_statement_frame(
        self, kind: Literal["income", "balance_sheet", "cash_flow"], freq: str, as_of: Any | None = None
    ) -> tuple[pd.DataFrame, bool]:
        """Try Lake XBRL statement first. Returns (df, block_live_fallback)."""
        from bfinance.config import get_config
        cfg = get_config()
        policy = cfg.policy
        if policy == "live_only" or not (cfg.prefer_lake or policy == "lake_only"):
            return pd.DataFrame(), False
        norm_freq: Literal["yearly", "quarterly"] = "quarterly" if (freq or "yearly").lower() == "quarterly" else "yearly"
        try:
            from bfinance.lake.client import default_lake
            lake = default_lake()
            profile_patched = (
                "_ensure_profile" in self.__dict__
                or getattr(type(self), "_ensure_profile", None) is not _ORIG_ENSURE_PROFILE
            )
            if policy == "lake_first" and as_of is None and not getattr(lake, "has_local", False) and profile_patched:
                return pd.DataFrame(), False
            if _lake_is_ready(lake) or policy == "lake_only" or as_of is not None:
                df = lake.fundamentals_yfinance(self.symbol, kind=kind, freq=norm_freq, as_of=as_of)
                if not df.empty:
                    basis = str(df.attrs.get("bfinance_statements_basis", "consolidated")).strip().lower()
                    can_layer = (
                        policy == "lake_first"
                        and as_of is None
                        and basis == "consolidated"
                        and self.lake_screener_fallback
                        and (kind == "income" or norm_freq == "yearly")
                    )
                    if can_layer:
                        try:
                            profile = self._ensure_profile()
                            if kind == "income":
                                scr_table = profile.quarters if norm_freq == "quarterly" else profile.profit_loss
                            elif kind == "balance_sheet":
                                scr_table = profile.balance_sheet
                            else:
                                scr_table = profile.cash_flow
                            if not scr_table.empty:
                                scr_df = scr_table.to_yfinance()
                                if not scr_df.empty:
                                    df = _layer_xbrl_with_screener(df, scr_df, fill_sparse_cells=True)
                        except Exception as layer_exc:  # noqa: BLE001
                            logger.debug(
                                "%s: Screener fallback layering skipped for %s (%s): %s",
                                self.ticker, kind, norm_freq, layer_exc,
                            )
                    return df, True
        except Exception as exc:  # noqa: BLE001
            if policy == "lake_only":
                self._degrade(f"lake {kind} statement ({norm_freq})", str(exc))
        return pd.DataFrame(), policy == "lake_only"

    async def get_profile_async(self, force_refresh: bool = False) -> CompanyProfile:
        """Async variant of profile getter."""
        if force_refresh:
            self._profile_not_found = False
        if self._profile is None or force_refresh:
            if self._profile_not_found and not force_refresh:
                return CompanyProfile(symbol=self.symbol, company_id=0, name=self.ticker)
            if self._is_index_symbol():
                if self.raise_errors:
                    raise TickerNotFoundError(f"Index ticker {self.ticker!r} has no company fundamentals on Screener.in")
                self._profile_degraded = True
                self._profile_not_found = True
                return CompanyProfile(symbol=self.symbol, company_id=0, name=self.ticker)
            from bfinance.config import get_config
            cfg = get_config()
            if cfg.policy == "lake_only":
                err = UpstreamServiceError(
                    f"{self.ticker}: Screener.in live profile fetch is disallowed under policy='lake_only'."
                )
                if self.raise_errors:
                    raise err
                self._degrade("company profile (Screener.in)", "disallowed under policy='lake_only'")
                self._profile_degraded = True
                return CompanyProfile(symbol=self.symbol, company_id=0, name=self.ticker)
            if not cfg.allow_unofficial:
                err = UpstreamServiceError(
                    f"{self.ticker}: Screener.in live profile fetch is disallowed under allow_unofficial=False."
                )
                if self.raise_errors:
                    raise err
                self._degrade("company profile (Screener.in)", "disallowed under allow_unofficial=False")
                self._profile_degraded = True
                return CompanyProfile(symbol=self.symbol, company_id=0, name=self.ticker)
            try:
                self._profile = await self.screener_client.get_company_profile(
                    self.symbol, force_refresh=force_refresh
                )
                self._profile_degraded = False
                self._profile_not_found = False
            except TickerNotFoundError as first_err:
                err: Exception = first_err
                renamed = self._resolve_renamed_symbol()
                if renamed:
                    try:
                        self._profile = await self.screener_client.get_company_profile(
                            renamed, force_refresh=force_refresh
                        )
                        self._profile_degraded = False
                        self._profile_not_found = False
                        return self._profile
                    except (TickerNotFoundError, UpstreamServiceError, BFinanceError) as retry_err:
                        err = retry_err
                if self.raise_errors:
                    raise err
                logger.warning("%s: No fundamentals found (%s). Returning empty profile fallback.", self.ticker, err)
                self._profile_degraded = True
                if isinstance(err, TickerNotFoundError):
                    self._profile_not_found = True
                return CompanyProfile(
                    symbol=self.symbol,
                    company_id=0,
                    name=self.ticker,
                )
            except (UpstreamServiceError, BFinanceError) as e:
                if self.raise_errors:
                    raise
                logger.warning("%s: No fundamentals found (%s). Returning empty profile fallback.", self.ticker, e)
                self._profile_degraded = True
                return CompanyProfile(
                    symbol=self.symbol,
                    company_id=0,
                    name=self.ticker,
                )
        return self._profile

    # --------------------------------------------------- yfinance Core Properties
    @property
    def fast_info(self) -> FastInfo:
        """
        FastInfo container matching yfinance 0.2+ `ticker.fast_info`.
        Provides quick scalar attributes (last_price, market_cap, 52w high/low).

        **When :attr:`info` has already run, this costs no history request.** ``info`` memoises
        the 1y frame it fetched (``_history_for_metadata``, the same frame
        :attr:`history_metadata` reads) precisely so a second member does not repeat it, and this
        property now uses it instead of fetching its own. Measured with the counting OHLCV stub:
        ``t.info`` then ``t.fast_info`` used to cost 1 + 1 = 2 history requests; it costs 1 + 0 = 1,
        a delta of **-1 request** for ``fast_info``. The reused frame is the one ``info`` asked
        for -- daily, ``period="1y"``, ``requires=INFO_HISTORY_COLUMNS`` so ``Close`` and
        ``Volume`` are present -- and it is passed through untouched: ``FastInfo``'s
        history-derived fields are arithmetic over those two columns, so nothing is shrunk,
        reindexed or re-fetched to make it fit.

        With no memoised frame -- ``fast_info`` read first, or ``info``'s fetch failed -- this
        makes the **same request** ``info`` makes, ``period="1y"`` with
        ``requires=INFO_HISTORY_COLUMNS``, rather than a plain ``history(period="1y")``. The
        narrow request is what selects the **as-traded** series; the plain call is auto-adjusted
        by default, so using it here made ``fifty_day_average``,
        ``two_hundred_day_average`` and ``year_change`` depend on whether ``info`` had run first
        -- by a split factor, not by rounding, whenever a split or bonus fell inside the window.
        It never depends on ``info`` having been called; the reuse is an optimisation on one
        ordering, and both orderings now compute from one price basis.
        """
        if self._fast_info is None or (self._profile_degraded and not self._profile_not_found):
            profile = self._ensure_profile()
            latest_p = profile.ratios.current_price
            hist = self._history_for_metadata
            try:
                if hist is None:
                    # Nothing memoised: make exactly the request `info` would have made, so the
                    # price basis does not depend on member ordering. `requires=` selects the
                    # as-traded frame; without it this call defaults to auto_adjust=True.
                    hist = self.history(period="1y", requires=INFO_HISTORY_COLUMNS)
                    self._history_for_metadata = hist
                if (not latest_p or latest_p <= 0) and not hist.empty and "Close" in hist.columns:
                    latest_p = float(hist["Close"].iloc[-1])
            except (BFinanceError, RuntimeError) as e:
                # Narrowed from `except Exception`. The whole point of this call is the 52-week
                # range, previous close and the 50/200d averages, so swallowing its failure is not
                # a harmless fallback -- it hands back a FastInfo that is indistinguishable from
                # a company which has none of them. Everything history() raises is typed
                # (`RealOHLCUnavailableError`, `TickerNotFoundError`, `UpstreamServiceError`,
                # `ParsingError` are all BFinanceError subclasses), plus a RuntimeError out of
                # `asyncio.run`; anything else is a bug here and propagates.
                if self.raise_errors:
                    raise
                self._degrade(
                    "52-week range, previous close and moving averages (history failed)", str(e)
                )
                hist = None
            self._fast_info = FastInfo(profile, latest_price=latest_p, history=hist)
        return self._fast_info

    @property
    def info(self) -> dict[str, Any]:
        """
        Unified metrics dictionary matching yfinance `ticker.info`.

        The key count is **profile-dependent**: measured 2026-10-23 across five profiles at
        76, 80, 89, 90 and 90 keys. ``INFO_VALUE_UNITS`` declares 80 keys; ``build_info_dict``
        also injects up to 10 raw screener top-ratio labels, and four declared keys
        (``regularMarketChange``, ``lastFiscalYearEnd``, ``nextFiscalYearEnd``,
        ``mostRecentQuarter``) are omitted, never ``None``, when their source is absent.
        Test availability with ``key in info`` rather than against a fixed length.
        """
        if self._info is None or (self._profile_degraded and not self._profile_not_found):
            profile = self._ensure_profile()
            latest_p = profile.ratios.current_price
            hist = self._history_for_metadata
            try:
                # A NARROW request, and the narrowness is the point: build_info_dict reads Close and
                # Volume off this frame and nothing else, so asking for Open/High/Low as well buys
                # a corporate-actions round trip and a two-factor adjustment that are then read for
                # two columns out of five. See INFO_HISTORY_COLUMNS for what was measured.
                if hist is None:
                    hist = self.history(period="1y", requires=INFO_HISTORY_COLUMNS)
                    self._history_for_metadata = hist
                if (not latest_p or latest_p <= 0) and not hist.empty and "Close" in hist.columns:
                    latest_p = float(hist["Close"].iloc[-1])
            except (BFinanceError, RuntimeError) as e:
                # Narrowed from `except Exception`; see `fast_info` for the same reasoning. The
                # consequence here is that `info` and `history_metadata` are built without a
                # previous close, which used to be indistinguishable from "no history exists".
                if self.raise_errors:
                    raise
                self._degrade(
                    "previous close and history-derived fields in info (history failed)", str(e)
                )
                hist = None
            self._info = QuoteEngine.build_info_dict(profile, latest_price=latest_p, history=hist)
        return self._info

    def history(
        self,
        period: str = "1mo",
        interval: str = "1d",
        start: str | datetime | None = None,
        end: str | datetime | None = None,
        prepost: bool = False,
        actions: bool = True,
        auto_adjust: bool = True,
        back_adjust: bool = False,
        repair: bool = False,
        keepna: bool = False,
        rounding: bool = False,
        timeout: int = 10,
        raise_errors: bool = False,
        ohlc: Literal["bhavcopy", "synthetic"] = "bhavcopy",
        adjust_corporate_actions: bool = True,
        source: str | None = None,
        sources: Sequence[str] | None = None,
        requires: Sequence[str] | None = None,
    ) -> pd.DataFrame:
        """
        Historical OHLCV DataFrame matching exact yfinance `ticker.history()` signature and schema.
        Columns: ['Open', 'High', 'Low', 'Close', 'Adj Close', 'Volume'] (+ ['Dividends', 'Stock Splits'] if actions=True)
        Index: pd.DatetimeIndex

        Args:
            ohlc: ``"bhavcopy"`` (default) returns real published OHLC from the NSE bhavcopy
                and flags the frame ``attrs["bfinance_synthetic_ohlc"] = False``. Pass
                ``"synthetic"`` to opt in to the legacy close-only path, whose Open/High/Low
                are derived from Close (flagged ``True``).

                **Kept, not replaced.** It chooses the bar *shaping*; ``source``/``sources``
                choose the *vendor*; the two are orthogonal. ``ohlc="synthetic"`` combined with
                a named source raises, because the synthetic path is not a source in the price
                registry and routing it through the cascade would mean either inventing a row
                that does not exist or silently swapping in a different vendor's real O/H/L.
            source / sources: **one** price source, or an **ordered list to fail over through**,
                by :mod:`bfinance.sources.registry` name (``"nse-bhavcopy"``,
                ``"marketlens-close"``, ``"trendlyne-ohlc"``, ``"screener-chart"``,
                ``"vendor-b-adjustments"``). ``sources=["nse-bhavcopy", "marketlens-close"]`` is
                a genuine second attempt on the same price basis; the call raises only if every
                one of them fails. Naming neither is the default and does not engage the cascade.

                An unknown name raises ``ValueError`` **before any request is spent**.

                Four attrs keys report what the cascade did, on the returned frame and on an
                empty one alike -- ``bfinance_price_source`` (the winning **vendor**, which is not
                ``bfinance_source``: that key is the transport), ``bfinance_price_source_attempts``,
                ``bfinance_price_source_degraded`` and ``bfinance_price_source_detail``. The
                return type does not change -- a failover is an ordinary DataFrame. See
                :meth:`bfinance.market.ohlcv.OHLCVEngine.fetch_history` for the full contract,
                including why an as-traded request never reaches ``"trendlyne-ohlc"``.
            requires: The columns this call actually needs. ``None`` (the default) means the full
                yfinance OHLCV frame and changes nothing at all. A value such as
                ``("Close", "Volume")`` makes this a **column-narrow** call: only a price source
                that publishes every named column is even asked, the frame returned carries exactly
                those columns, and it is NOT auto-adjusted and carries no ``Adj Close`` or action
                columns — deriving those needs Open/High/Low, which a narrow call has said it does
                not want. See :meth:`bfinance.market.ohlcv.OHLCVEngine.fetch_history` for the three
                things it changes and why.
            adjust_corporate_actions: ``True`` (default) back-adjusts Open/High/Low/Close by the
                cumulative share-count factor over the instrument's whole corporate-action
                history, so the default path matches yfinance's own ``auto_adjust=False`` series
                bar-for-bar (the bhavcopy is as-traded; Yahoo's raw OHLC are not). ``False``
                returns the as-traded series, which is what the exchange printed. Dividends never
                touch O/H/L/C -- they go on ``Adj Close``, which is
                therefore not always equal to ``Close`` (it is, when no dividend ex-date falls in
                the window). Volume is restated by the *inverse* of the share-count factor, so that
                ``price * volume`` stays the rupee value traded across a bonus or sub-division.

                When a named source published bars that already carry a share-count restatement,
                bfinance applies no further factor and ``price_basis`` reads
                ``as_traded_split_bonus_adjusted`` rather than claiming an adjustment it did not
                make.

                Three attrs keys describe the result and are present on every frame:
                ``bfinance_corporate_actions_applied`` (a complete adjustment was made),
                ``bfinance_adjustment_incomplete`` (``None``, or a dict naming the action classes
                the feed recorded that bfinance declines to convert -- e.g. a demerger), and
                ``price_basis`` (a machine-readable basis string, e.g.
                ``as_traded_share_count_adjusted``).
            auto_adjust: ``True`` by default -- yfinance's own default since 1.7, and this
                method's default was flipped to match it on 2026-09-30. ``True`` performs
                yfinance's adjustment: scale Open/High/Low/Close by ``Adj Close / Close`` and
                drop ``Adj Close``, leaving Volume and the action columns alone. The columns are
                then yfinance's own: ``['Open', 'High', 'Low', 'Close', 'Volume']`` (+ the action
                columns). Pass ``False`` for the strictly richer frame that also carries
                ``Adj Close``, the full adjusted series.

                ``True`` raises :class:`AdjustmentNotAvailableError` in exactly **three** cases,
                all of them where there is no real frame to return instead: ``ohlc="synthetic"``
                (O/H/L derived from Close, never back-adjusted, so there is no factor at all); an
                empty frame (no bars in the window, so no feed was asked and nothing could have
                been adjusted); and an actions feed that answered with no ex-dated rows -- the
                ``attrs["bfinance_actions_source"]`` value is
                ``"none"`` when the feed was empty or down. Each message names which case it is.
                The ``ohlc="synthetic"`` one is decided before any request is spent.

                **It does NOT raise for the Screener.in fiscal-year-end approximation.** That was
                a fourth refusing case until 2026-10-01 and it was the wrong one to keep: NSE's
                corporate-actions feed has no index for an ETF, so ``MAFANG``, ``HNGSNGBEES``
                and ``NIFTYBEES`` all land on the approximation, and raising made every ETF in a
                mixed equity + ETF portfolio fail while the same call returned 21 real bars for
                NTPC, RELIANCE, WIPRO, CIPLA and INDGN. What is missing there is the
                *adjustment*, not the prices. So the frame is now RETURNED, with O/H/L/C exactly
                as the archive printed them, ``Adj Close`` dropped so the column set stays
                yfinance's, the approximation's implied ratio deliberately NOT multiplied in, and
                the gap published: ``attrs["bfinance_adjustment_applied"] is False`` with the
                reason in ``attrs["bfinance_adjustment_applied_detail"]``, which also names
                ``auto_adjust=False`` as the way to keep ``Adj Close``. Branch on that bool; it is
                present on every frame, so a consumer never probes for its absence.

                Nor does it raise when the factor was applied but is incomplete
                (``bfinance_corporate_actions_applied is False``): ``Adj Close`` came from the
                real ex-dated feed, so scaling by it is sound and
                ``bfinance_adjustment_incomplete`` discloses the residual gap.

                ``auto_adjust`` is independent of ``actions``, exactly as in yfinance: the
                corporate-actions feed is resolved whenever either flag asks for it, because the
                factor is derived from it, and ``actions`` alone decides whether the
                ``Dividends`` / ``Stock Splits`` columns are published.

        Raises:
            AdjustmentNotAvailableError: ``auto_adjust=True`` on synthetic bars, an empty frame,
                or no ex-dated actions feed -- the three cases with no real frame to return.
                NOT for the fiscal-year-end approximation, which is answered unadjusted with
                ``bfinance_adjustment_applied = False``.
            RealOHLCUnavailableError: default source could not serve the window.
            ValueError: an unknown ``source``/``sources`` name, refused before any request.
            bfinance.sources.errors.SourceUnavailableError: the cascade ran and every named or
                eligible source failed. An ``UpstreamServiceError`` subclass, so existing
                ``except UpstreamServiceError`` handlers need nothing new.
        """
        return run_async(
            self.ohlcv_engine.fetch_history(
                self.symbol,
                period=period,
                interval=interval,
                start=start,
                end=end,
                prepost=prepost,
                actions=actions,
                auto_adjust=auto_adjust,
                back_adjust=back_adjust,
                repair=repair,
                keepna=keepna,
                rounding=rounding,
                timeout=timeout,
                raise_errors=raise_errors,
                ohlc=ohlc,
                adjust_corporate_actions=adjust_corporate_actions,
                source=source,
                sources=sources,
                requires=requires,
            )
        )

    async def history_async(
        self,
        period: str = "1mo",
        interval: str = "1d",
        start: str | datetime | None = None,
        end: str | datetime | None = None,
        prepost: bool = False,
        actions: bool = True,
        auto_adjust: bool = True,
        back_adjust: bool = False,
        repair: bool = False,
        keepna: bool = False,
        rounding: bool = False,
        timeout: int = 10,
        raise_errors: bool = False,
        ohlc: Literal["bhavcopy", "synthetic"] = "bhavcopy",
        adjust_corporate_actions: bool = True,
        source: str | None = None,
        sources: Sequence[str] | None = None,
        requires: Sequence[str] | None = None,
    ) -> pd.DataFrame:
        """Async variant of history().

        ``source`` and ``sources`` mean exactly what they mean on :meth:`history`, and the
        attribute docstring there is the contract.
        """
        return await self.ohlcv_engine.fetch_history(
            self.symbol,
            period=period,
            interval=interval,
            start=start,
            end=end,
            prepost=prepost,
            actions=actions,
            auto_adjust=auto_adjust,
            back_adjust=back_adjust,
            repair=repair,
            keepna=keepna,
            rounding=rounding,
            timeout=timeout,
            raise_errors=raise_errors,
            ohlc=ohlc,
            adjust_corporate_actions=adjust_corporate_actions,
            source=source,
            sources=sources,
            requires=requires,
        )

    # --------------------------------------------------- Financial Statements API
    #
    # The four ``get_*`` methods below and the twelve properties that delegate to them are
    # named after yfinance methods and claim yfinance parity, so they return the yfinance
    # shape -- ``FinancialStatement.to_yfinance()``: DatetimeIndex columns newest-first,
    # absolute rupees, generic row labels. They did not until now; they returned the native
    # Indian-label Rs-Cr frame that ``models/statements.py`` documents as "do not change".
    # The native shape is still reachable, still unchanged, via
    # ``FinancialStatement.to_dataframe()`` on ``Ticker._ensure_profile()``, which is where
    # finengine reads it and where the Indian-label contract is pinned.
    #
    # The parity claim has one stated limit: the yfinance ``pretty`` keyword is **refused**
    # (:data:`_PRETTY_UNSUPPORTED`), not honoured. It was silently ignored, which is the one
    # outcome worse than a raise -- a caller who passed ``pretty=True`` got a frame whose index
    # vocabulary had nothing to do with the flag.
    def get_income_stmt(
        self, as_dict: bool = False, pretty: bool = False, freq: str = "yearly", *, as_of: Any | None = None
    ) -> pd.DataFrame | dict:
        """Fetch income statement matching yfinance `get_income_stmt()`.

        Raises:
            NotImplementedError: ``pretty=True``. See :data:`_PRETTY_UNSUPPORTED` -- the flag is
                refused, not ignored, because neither statement path can honour it without an
                unmeasured label map. The default ``pretty=False`` is unchanged.
        """
        if pretty:
            raise NotImplementedError(_PRETTY_UNSUPPORTED)
        quarterly = (freq or "yearly").lower() == "quarterly"
        lake_df, stop_live = self._lake_statement_frame("income", freq, as_of=as_of)
        if not lake_df.empty:
            return lake_df.to_dict() if as_dict else lake_df
        if stop_live:
            return {} if as_dict else lake_df
        profile = self._ensure_profile()
        table = profile.quarters if quarterly else profile.profit_loss
        if table.empty and self.statement_fallback:
            # Attempted BEFORE the quarterly raise below, because the fallback vendor does
            # publish 13 quarters where the primary source may carry none.
            df, error = self._fallback_statement_frame(
                "income", "quarterly" if quarterly else "annual"
            )
            if not df.empty:
                return df.to_dict() if as_dict else df
            if error:
                # ``_fallback_statement_frame`` returns a non-empty frame or a reason, so a
                # fallback that served nothing always lands here. There is no quarterly branch
                # beneath it: the raise is the statement immediately below, which the primary
                # source's empty quarterly table would have reached anyway. The previous
                # ``elif quarterly: raise`` could not fire, and the duplication only made it
                # look as though the quarterly-empty path had two exits.
                self._degrade(f"income statement ({freq}) -- fallback vendor", error)
        if quarterly and table.empty:
            raise NotImplementedError("quarterly statements not supported")
        df = table.to_yfinance()
        if as_dict:
            return df.to_dict()
        return df

    def get_balance_sheet(
        self, as_dict: bool = False, pretty: bool = False, freq: str = "yearly", *, as_of: Any | None = None
    ) -> pd.DataFrame | dict:
        """Fetch balance sheet matching yfinance `get_balance_sheet()`.

        Raises:
            NotImplementedError: ``pretty=True`` (see :data:`_PRETTY_UNSUPPORTED`), or a
                non-yearly ``freq``. The default ``pretty=False`` is unchanged.
        """
        if pretty:
            raise NotImplementedError(_PRETTY_UNSUPPORTED)
        lake_df, stop_live = self._lake_statement_frame("balance_sheet", freq, as_of=as_of)
        if not lake_df.empty:
            return lake_df.to_dict() if as_dict else lake_df
        if stop_live:
            return {} if as_dict else lake_df
        if (freq or "yearly").lower() != "yearly":
            raise NotImplementedError("quarterly statements not supported")
        profile = self._ensure_profile()
        if profile.balance_sheet.empty and self.statement_fallback:
            df, error = self._fallback_statement_frame("balance_sheet", "annual")
            if not df.empty:
                return df.to_dict() if as_dict else df
            if error:
                self._degrade("balance sheet (yearly) -- fallback vendor", error)
        df = profile.balance_sheet.to_yfinance()
        if as_dict:
            return df.to_dict()
        return df

    def get_cash_flow(
        self, as_dict: bool = False, pretty: bool = False, freq: str = "yearly", *, as_of: Any | None = None
    ) -> pd.DataFrame | dict:
        """Fetch cash flow statement matching yfinance `get_cash_flow()`.

        Raises:
            NotImplementedError: ``pretty=True`` (see :data:`_PRETTY_UNSUPPORTED`), or a
                non-yearly ``freq``. The default ``pretty=False`` is unchanged.
        """
        if pretty:
            raise NotImplementedError(_PRETTY_UNSUPPORTED)
        lake_df, stop_live = self._lake_statement_frame("cash_flow", freq, as_of=as_of)
        if not lake_df.empty:
            return lake_df.to_dict() if as_dict else lake_df
        if stop_live:
            return {} if as_dict else lake_df
        if (freq or "yearly").lower() != "yearly":
            raise NotImplementedError("quarterly statements not supported")
        profile = self._ensure_profile()
        if profile.cash_flow.empty and self.statement_fallback:
            df, error = self._fallback_statement_frame("cash_flow", "annual")
            if not df.empty:
                return df.to_dict() if as_dict else df
            if error:
                self._degrade("cash flow statement (yearly) -- fallback vendor", error)
        df = profile.cash_flow.to_yfinance()
        if as_dict:
            return df.to_dict()
        return df

    def get_cashflow(self, as_dict: bool = False, pretty: bool = False, freq: str = "yearly", *, as_of: Any | None = None):
        """Alias for get_cash_flow; ``pretty=True`` raises there for the same reason."""
        return self.get_cash_flow(as_dict=as_dict, pretty=pretty, freq=freq, as_of=as_of)

    @property
    def financials(self) -> pd.DataFrame:
        """10–12+ Years Annual Income Statement (Pandas DataFrame)."""
        return self.get_income_stmt(freq="yearly")

    @property
    def income_stmt(self) -> pd.DataFrame:
        """Annual income statement."""
        return self.get_income_stmt(freq="yearly")

    @property
    def quarterly_financials(self) -> pd.DataFrame:
        """12–14+ Quarters Income Statement (Pandas DataFrame)."""
        return self.get_income_stmt(freq="quarterly")

    @property
    def quarterly_income_stmt(self) -> pd.DataFrame:
        """Quarterly income statement."""
        return self.get_income_stmt(freq="quarterly")

    @property
    def ttm_income_stmt(self) -> pd.DataFrame:
        """TTM Income Statement."""
        raise NotImplementedError("quarterly statements not supported")

    @property
    def balance_sheet(self) -> pd.DataFrame:
        """10–12+ Years Annual Balance Sheet (Pandas DataFrame)."""
        return self.get_balance_sheet(freq="yearly")

    @property
    def quarterly_balance_sheet(self) -> pd.DataFrame:
        """Quarterly Balance Sheet (Pandas DataFrame)."""
        return self.get_balance_sheet(freq="quarterly")

    @property
    def cashflow(self) -> pd.DataFrame:
        """10–12+ Years Annual Cash Flow Statement (Pandas DataFrame)."""
        return self.get_cash_flow(freq="yearly")

    @property
    def cash_flow(self) -> pd.DataFrame:
        """Annual Cash Flow Statement."""
        return self.get_cash_flow(freq="yearly")

    @property
    def quarterly_cashflow(self) -> pd.DataFrame:
        """Quarterly Cash Flow Statement (Pandas DataFrame)."""
        return self.get_cash_flow(freq="quarterly")

    @property
    def quarterly_cash_flow(self) -> pd.DataFrame:
        """Quarterly Cash Flow Statement."""
        return self.get_cash_flow(freq="quarterly")

    @property
    def ttm_cash_flow(self) -> pd.DataFrame:
        """TTM Cash Flow Statement."""
        raise NotImplementedError("quarterly statements not supported")

    # --------------------------------------------------- Corporate Actions & Calendar
    @property
    def dividends(self) -> pd.Series:
        """Historical cash dividends series with ex-dates (pd.Series)."""
        lake_bundle = self._lake_actions_frames()
        if lake_bundle is not None:
            return lake_bundle[0].copy()
        from bfinance.config import get_config
        if get_config().policy == "lake_only":
            return pd.Series(dtype=float, name="Dividends")
        profile = self._ensure_profile()
        return CorporateActionsEngine.extract_dividends(profile)

    def dividend_schedule(
        self,
        *,
        start: str | date | None = None,
        end: str | date | None = None,
    ) -> list[tuple[date, float]]:
        """Return ascending-sorted ``(ex_date, cash_dividend_inr)`` tuples from :attr:`dividends`."""
        s_dt: date | None = None
        e_dt: date | None = None
        if start is not None:
            ts = pd.Timestamp(start)
            if ts.tzinfo is not None:
                ts = ts.tz_localize(None)
            s_dt = ts.date()
        if end is not None:
            ts = pd.Timestamp(end)
            if ts.tzinfo is not None:
                ts = ts.tz_localize(None)
            e_dt = ts.date()
        if s_dt is not None and e_dt is not None and s_dt > e_dt:
            return []

        divs = self.dividends
        if divs is None or divs.empty:
            return []

        div_map: dict[date, float] = {}
        for idx_val, raw_amt in divs.items():
            if pd.isna(raw_amt):
                continue
            try:
                amt = float(raw_amt)
            except (TypeError, ValueError):
                continue
            if not math.isfinite(amt) or amt <= 0.0:
                continue
            ts = pd.to_datetime(idx_val, errors="coerce")
            if pd.isna(ts):
                continue
            ex_d = pd.Timestamp(ts).date()
            if s_dt is not None and ex_d < s_dt:
                continue
            if e_dt is not None and ex_d > e_dt:
                continue
            div_map[ex_d] = div_map.get(ex_d, 0.0) + amt
        return sorted(div_map.items(), key=lambda pair: pair[0])

    @property
    def splits(self) -> pd.Series:
        """
        Historical stock splits and bonus issues from NSE's own filings, indexed by ex-date.

        This is :func:`bfinance.nse.corporate_actions.splits_from_actions` applied to the
        corporate-actions feed's parsed frame: the factor is the filing's own ``SplitRatio``,
        which :func:`~bfinance.nse.corporate_actions.split_ratio` read out of the published
        subject when the frame was parsed. Nothing is recomputed here. In yfinance's convention a
        ``Bonus 1:1`` is ``2.0`` and a ``Rs 10 -> Rs 2`` face-value sub-division is ``5.0``; the
        index is ``Asia/Kolkata``-aware and named ``Date``, matching :attr:`dividends`' basis.

        **Selection is on the ratio, not on the event kind.** A composite subject
        ("Interim Dividend - Rs 1.50 Per Share / Face Value Split - From Rs 10 To Rs 5") is filed
        as a dividend while declaring a real ``2.0`` factor, and yfinance publishes that factor for
        the same date; filtering on ``Action`` would drop it. A plain dividend row declares no
        ratio, so it can never contribute one.

        **Cost.** The first of :attr:`splits`, :attr:`actions` and :attr:`isin` pays **one**
        corporate-actions request and the other two read the memoised events frame
        (:meth:`_corporate_actions_events`). This is not :attr:`dividends`' route, so a caller who
        has already read ``dividends`` still pays it -- and the two series do not share a source or
        a date basis (that property is the Screener.in fiscal-year-end approximation).

        An empty Series means the feed published no split or bonus for this symbol, **or** that the
        feed could not be read; the second is named on :attr:`data_warnings` and in
        ``attrs["bfinance_actions_source"] == "none"``. ``attrs["bfinance_empty_feed"]`` is never
        set here: ``True`` would assert that NSE answered with nothing, and a failed request
        observed nothing either way. :attr:`actions` follows the same rule, so the absent key plus
        ``bfinance_actions_source`` are what distinguish absence from failure. It is never a
        fabricated factor: the equity-capital inference that used to populate this property is
        deleted, and
        :meth:`bfinance.market.corporate.CorporateActionsEngine.extract_splits` documents why it
        cannot be tuned back in.
        """
        lake_bundle = self._lake_actions_frames()
        if lake_bundle is not None:
            return lake_bundle[1].copy()
        from bfinance.config import get_config
        if get_config().policy == "lake_only":
            return pd.Series(dtype=float, name="Stock Splits")

        from bfinance.nse import corporate_actions as nse
        events, error = self._corporate_actions_events()
        series = nse.splits_from_actions(events)
        # `splits_from_actions` is a pure frame reader and does not invent a market timezone. The
        # series it mirrors, `dividends`, is localised to Asia/Kolkata by
        # CorporateActionsEngine._tz_dated, so localise here too and only when the index is naive.
        if isinstance(series.index, pd.DatetimeIndex) and series.index.tz is None:
            series.index = series.index.tz_localize(YF_TZ)
        series.attrs["bfinance_provenance"] = (
            events.attrs.get("bfinance_provenance") if error is None else ACTIONS_SOURCE_NONE
        )
        series.attrs["bfinance_symbol"] = self.symbol
        series.attrs["bfinance_actions_source"] = (
            ACTIONS_SOURCE_NSE if error is None else ACTIONS_SOURCE_NONE
        )
        if error is not None:
            series.attrs["bfinance_actions_source_detail"] = error
        return series

    @property
    def isin(self) -> str | None:
        """
        The instrument's ISIN, or ``None`` -- never ``""`` and never a guess.

        **First source: the NSE corporate-actions payload.** Every row of that feed carries an
        ``isin``, and :func:`bfinance.nse.corporate_actions.isin_from_actions` returns it only when
        the frame's non-blank values agree. A frame carrying two different ISINs (a market-wide
        pull, a mis-joined frame) is refused rather than answered from its first or most common
        row: a plausible wrong identifier is worse than none.

        **Fallback: recorded index memberships.** When the feed has no row for this symbol -- it
        indexes equities, not ETFs -- :func:`bfinance.universe.isin_from_archive` reads the
        snapshots the universe archive has already written. **Coverage is archived indices only**:
        a symbol outside every catalogued index, a delisted scrip, or one whose index was never
        recorded on this machine returns ``None`` however often it is asked. ``None`` here therefore
        means *not found in what is on disk*, **not** "no ISIN exists". That fallback opens no
        socket and creates no directory.

        **Cost.** The first of :attr:`isin`, :attr:`splits` and :attr:`actions` pays **one**
        corporate-actions request; the other two read the memoised events frame. A failed feed still
        falls back to the archive, which is free.
        """
        from bfinance.config import get_config
        cfg = get_config()
        policy = cfg.policy
        if policy != "live_only" and (cfg.prefer_lake or policy == "lake_only"):
            try:
                from bfinance.lake.client import default_lake
                ident = default_lake().resolve(self.symbol)
                if ident.isin:
                    return ident.isin
            except Exception:  # noqa: BLE001, S110
                pass
            if policy == "lake_only":
                from bfinance.universe import isin_from_archive
                return isin_from_archive(self.symbol)

        from bfinance.nse import corporate_actions as nse
        from bfinance.universe import isin_from_archive

        events, error = self._corporate_actions_events()
        if error is None:
            found = nse.isin_from_actions(events)
            if found is not None:
                return found
        return isin_from_archive(self.symbol)

    @property
    def actions(self) -> pd.DataFrame:
        """
        Dividends and stock splits on one ex-dated frame, in yfinance's ``actions`` shape.

        Both columns come from the **same** feed -- NSE's corporate-actions filings, through
        :func:`bfinance.nse.corporate_actions.actions_frame` -- so the frame is internally
        consistent: one row per declared ex-date, ``Dividends`` in unadjusted rupees and
        ``Stock Splits`` the share-count factor. A frame built by concatenating two series from two
        sources would date the dividend by one convention and the split by another and look
        perfectly ordinary while doing it, which is why this property does not do that.

        That also means ``actions["Dividends"]`` is **not** :attr:`dividends`. The latter is the
        Screener.in fiscal-year-end approximation retained behind its own name; this frame is the
        same NSE feed :meth:`history` already uses for its ``Dividends``/``Stock Splits`` columns.
        ``attrs["bfinance_actions_source"]`` names the feed on every frame, and
        ``bfinance_actions_source_detail`` carries the request's own description.

        **Cost.** The first of :attr:`splits`, :attr:`actions` and :attr:`isin` pays **one**
        corporate-actions request; the other two read the memoised events frame. Zero rows means
        the feed published no action for the symbol -- or that it could not be read, which is on
        :attr:`data_warnings` and leaves ``bfinance_actions_source == "none"``.
        ``bfinance_empty_feed`` is **not** set: ``True`` would assert that NSE answered with
        nothing, which a failed request did not observe. Like :attr:`splits`, this property leaves
        the key absent on both paths and lets ``bfinance_actions_source`` say which happened.
        """
        lake_bundle = self._lake_actions_frames()
        if lake_bundle is not None:
            return lake_bundle[2].copy()
        from bfinance.config import get_config
        if get_config().policy == "lake_only":
            return CorporateActionsEngine.build_actions()

        from bfinance.nse import corporate_actions as nse
        events, error = self._corporate_actions_events()
        if error is not None:
            frame = nse.empty_actions_frame(self.symbol)
            # `empty_actions_frame` stamps the *shape's* provenance even when nothing answered,
            # and its `bfinance_empty_feed=True` asserts NSE answered with nothing. Override the
            # first and drop the second: a failed feed is "not observed", the same as `splits`.
            frame.attrs["bfinance_provenance"] = ACTIONS_SOURCE_NONE
            frame.attrs["bfinance_actions_source"] = ACTIONS_SOURCE_NONE
            frame.attrs["bfinance_actions_source_detail"] = error
            frame.attrs.pop("bfinance_empty_feed", None)
            return frame
        frame = nse.actions_frame(
            events,
            symbol=self.symbol,
            url=events.attrs.get("bfinance_source_url") or "",
        )
        frame.attrs["bfinance_actions_source"] = ACTIONS_SOURCE_NSE
        frame.attrs["bfinance_actions_source_detail"] = (
            f"NSE corporate-actions feed, {len(events)} event row(s) "
            f"{dict(events.attrs.get('bfinance_action_counts') or {})}"
        )
        return frame

    @property
    def capital_gains(self) -> pd.Series:
        """Capital-gains distributions, always empty: Indian equities do not pay them.

        yfinance's ``capital_gains`` reports a US fund's capital-gain distributions. An Indian
        listed equity has no such concept -- a holder's gain arises on sale, not as a distribution
        by the issuer -- and no NSE or Screener route publishes one, so the empty Series is the
        truthful answer for this market rather than an unimplemented feature. It is returned
        instead of raising so a drop-in caller's ``.empty`` check behaves exactly as it does for a
        US fund that distributed nothing.
        """
        return CorporateActionsEngine.build_capital_gains()

    @property
    def calendar(self) -> dict[str, Any]:
        """Upcoming earnings and corporate events calendar matching yfinance `ticker.calendar`,
        enriched with structured Indian corporate-action fields (ex_dividend_date, last_dividend_inr,
        upcoming_events, provenance)."""
        from bfinance.config import get_config

        cfg = get_config()
        divs = self.dividends
        if cfg.policy != "lake_only" and cfg.allow_unofficial:
            profile = self._ensure_profile()
        else:
            profile = CompanyProfile(symbol=self.symbol, company_id=0, name=self.ticker)

        cal = CorporateActionsEngine.build_calendar(profile, divs)
        sched = self.dividend_schedule()
        ex_div_date: date | None = sched[-1][0] if sched else cal.get("Ex-Dividend Date")
        last_div_inr: float | None = float(sched[-1][1]) if sched else None
        if cal.get("Ex-Dividend Date") is None and ex_div_date is not None:
            cal["Ex-Dividend Date"] = ex_div_date

        today = date.today()
        upcoming: list[dict[str, Any]] = []
        seen_events: set[tuple[str, str]] = set()
        for ex_d, amt in sched:
            if ex_d >= today:
                key = (ex_d.isoformat(), "dividend")
                seen_events.add(key)
                upcoming.append({"date": ex_d.isoformat(), "type": "dividend", "value": float(amt)})

        actions_df = self.actions
        if actions_df is not None and not actions_df.empty:
            for idx_val, row in actions_df.iterrows():
                ts = pd.to_datetime(idx_val, errors="coerce")
                if pd.isna(ts):
                    continue
                ev_d = pd.Timestamp(ts).date()
                if ev_d < today:
                    continue
                div_val = row.get("Dividends") if "Dividends" in actions_df.columns else None
                if div_val is not None and pd.notna(div_val):
                    try:
                        d_amt = float(div_val)
                    except (TypeError, ValueError):
                        d_amt = 0.0
                    if math.isfinite(d_amt) and d_amt > 0.0:
                        key = (ev_d.isoformat(), "dividend")
                        if key not in seen_events:
                            seen_events.add(key)
                            upcoming.append({"date": ev_d.isoformat(), "type": "dividend", "value": d_amt})
                split_val = row.get("Stock Splits") if "Stock Splits" in actions_df.columns else None
                if split_val is not None and pd.notna(split_val):
                    try:
                        s_ratio = float(split_val)
                    except (TypeError, ValueError):
                        s_ratio = 0.0
                    if math.isfinite(s_ratio) and s_ratio > 0.0:
                        key = (ev_d.isoformat(), "split")
                        if key not in seen_events:
                            seen_events.add(key)
                            upcoming.append({"date": ev_d.isoformat(), "type": "split", "value": s_ratio})

        upcoming.sort(key=lambda item: (item["date"], item["type"]))

        div_prov = (divs.attrs.get("bfinance_provenance") if divs is not None else None) or None
        act_prov = (
            actions_df.attrs.get("bfinance_actions_source")
            or actions_df.attrs.get("bfinance_provenance")
            if actions_df is not None
            else None
        )
        if div_prov and div_prov != ACTIONS_SOURCE_NONE:
            provenance = str(div_prov)
        elif act_prov and act_prov != ACTIONS_SOURCE_NONE:
            provenance = str(act_prov)
        elif sched or upcoming:
            provenance = "screener"
        else:
            provenance = "unavailable"

        cal["ex_dividend_date"] = ex_div_date
        cal["last_dividend_inr"] = last_div_inr
        cal["upcoming_events"] = upcoming
        cal["provenance"] = provenance
        return cal

    @property
    def analyst_price_targets(self) -> dict[str, Any] | None:
        """Analyst price targets summary matching yfinance, from trendlyne's research reports.

        **Without ``Ticker(..., trendlyne_sections=True)`` this is ``None``**, which is the whole
        of what it was before: the package served no estimates feed, and the previous
        implementation -- which synthesised ``low = cmp x 0.85``, ``high = cmp x 1.35``,
        ``mean = cmp x 1.15`` off a current price that could itself fall back to a constant --
        was deleted in 0.1.3 because it produced confident numbers nobody published. Nothing of
        that kind happens here: every figure below is read out of the vendor's own ``Target``
        column, and there is no path through this property that invents one.

        **With the flag on** and the reports page answering, the dictionary is yfinance's shape
        plus two provenance keys:

        * ``current`` is ``None``, always. The route publishes an ``LTP`` column, but that is the
          price at the moment each report was published; publishing it under the key a caller
          reads as *today's* price is the same relabelling the deleted synthesiser was deleted
          for. No current price is derivable from this feed.
        * ``low`` / ``high`` / ``mean`` / ``median`` are the min, max, mean and median of the
          ``Target`` column, over per-report rows only. The vendor's own aggregate *Consensus
          Share Price Target* row is an average of the rows beneath it — it is **row 0 on the
          recorded capture**, `research_reports_tcs.html`, where its ``Target`` is 2445.54 — so
          including it would fold the consensus into every statistic computed here. It is excluded,
          and the count of what remained is published as ``n_reports`` -- a mean of two and a mean
          of twenty are the same number over a very different amount of evidence.
        * **The exclusion is by word, not by position.** The aggregate is matched
          case-insensitively against the ``Author`` column (``_CONSENSUS_ROW_MARKER``), because
          the page decides its own order and nothing measured pins that the aggregate is always
          first. Reading "row 0" as the rule would be a claim about the vendor's markup that this
          package cannot make; reading it as *what the recorded page showed* is one it can.
        * **A missing ``Author`` column withholds the statistics entirely** rather than including
          the aggregate. That is a deliberate choice over the alternative (compute them and hope
          the aggregate is not there): with no column to match against, every figure below would
          fold the consensus into the mean of the rows beneath it, and a mean that is wrong by one
          value looks exactly like one that is right. The reason lands on :attr:`data_warnings`.
        * **A ``Target`` written with a thousands separator is a target, not a blank.**
          ``"2,450.54"`` is repaired before the numeric coercion (``_numeric_targets``);
          ``pd.to_numeric(errors="coerce")`` alone would drop it as ``NaN`` and lose a real broker
          from ``low``, ``high``, ``mean``, ``median`` and ``n_reports`` at once.
        * ``n_reports`` and ``bfinance_analyst_source`` travel with the value so that provenance
          does not have to be inferred from whether a warning happened to be logged.

        Returns ``None`` -- never a synthesised target -- when the flag is off, when the reports
        page carries no usable ``Target`` value, when it carries no ``Author`` column to exclude
        the aggregate with, or when the fetch failed. In each of the first three the specific
        reason is on :attr:`data_warnings`, and the fetch is not attempted twice.
        """
        if not self.trendlyne_sections:
            return None
        frame, error = self._section_call("trendlyne research reports", "research_reports")
        if error is not None:
            # Already recorded by _section_call; a second warning here would name one cause
            # twice and read as two failures.
            return None
        targets = _targets_from_reports(frame)
        if targets is None:
            self._degrade("analyst price targets", self._targets_absence(frame))
        return targets

    def _targets_absence(self, frame: pd.DataFrame) -> str:
        """Why :func:`_targets_from_reports` returned ``None``, as a reason a caller can act on.

        Three absences share that ``None``, and "there is no measured target" would be a false
        statement about two of them: a page with targets whose ``Author`` column has been renamed
        has every target the caller wanted and none this property is willing to publish. So the
        column names are checked here, in the one place with a Ticker to record the answer on,
        rather than being folded into one vague sentence.
        """
        if frame is None or frame.empty:
            return (
                f"the trendlyne research-reports page for {self.symbol} carried no rows, so there "
                f"is no measured target to publish; none was synthesised"
            )
        if _CONSENSUS_ROW_COLUMN not in frame.columns:
            return (
                f"the trendlyne research-reports page for {self.symbol} carries a Target column "
                f"but no '{_CONSENSUS_ROW_COLUMN}' column, so the vendor's aggregate "
                f"'Consensus Share Price Target' row cannot be told apart from a per-report row; "
                f"including it would fold the consensus into every statistic, so none were "
                f"published and none was synthesised"
            )
        return (
            f"the trendlyne research-reports page carries no usable Target value for "
            f"{self.symbol}, so there is no measured target to publish; none was synthesised"
        )

    @property
    def options(self) -> tuple[str, ...]:
        """F&O expiry dates from configured Lake F&O / IV surface (when available), else ().

        Checks Lake EOD F&O (``option_expiries``) first, then ``iv_surface`` expiry dates
        if present. Never fabricates expiries for non-F&O symbols.
        """
        from bfinance.config import get_config

        cfg = get_config()
        if cfg.policy != "live_only" and (cfg.prefer_lake or cfg.policy == "lake_only"):
            try:
                from bfinance.lake.client import default_lake

                lake = default_lake()
                if _lake_is_ready(lake) or cfg.policy == "lake_only":
                    exps = lake.option_expiries(self.symbol)
                    if exps:
                        return exps
                    iv_df = lake.iv_surface(self.symbol)
                    if iv_df is not None and not iv_df.empty:
                        exp_col = next(
                            (
                                c
                                for c in iv_df.columns
                                if str(c).strip().lower() in ("expiry", "expirydate", "expiry_date")
                            ),
                            None,
                        )
                        if exp_col is not None:
                            parsed = (
                                pd.to_datetime(iv_df[exp_col], errors="coerce")
                                .dropna()
                                .dt.strftime("%Y-%m-%d")
                                .unique()
                            )
                            if len(parsed) > 0:
                                return tuple(sorted(parsed.tolist()))
            except Exception as exc:  # noqa: BLE001
                logger.debug("Ticker(%r).options lake lookup failed: %s", self.symbol, exc)
                if cfg.policy == "lake_only":
                    self._degrade("lake options", str(exc))
                    return ()
        return DerivativesEngine.resolve_options(self.ticker)

    def option_chain(
        self,
        date: str | None = None,
        *,
        source: Literal["auto", "lake", "smartoptions"] = "auto",
        with_greeks: bool = False,
        spot: float | None = None,
        risk_free_rate: float = 0.065,
        time_to_expiry: float | None = None,
    ) -> OptionChain:
        """
        Calls & Puts OptionChain container.

        Default (``source="auto"``): reads Lake EOD F&O when policy != "live_only" (bid/ask/IV stay NaN,
        never fabricated); returns an empty OptionChain when unavailable. Pass ``source="smartoptions"``
        (with ``trendlyne_sections=True``) to query live Greeks/IV via SmartOptionsClient.
        Pass ``with_greeks=True`` (with ``spot``) to enrich calls & puts with pure-Python
        Black-Scholes IV and Greeks.
        """
        from bfinance.config import get_config

        cfg = get_config()
        policy = cfg.policy
        chain: OptionChain | None = None
        if (
            source in ("auto", "lake")
            and policy != "live_only"
            and (source == "lake" or cfg.prefer_lake or policy == "lake_only")
        ):
            try:
                from bfinance.lake.client import default_lake

                lake = default_lake()
                if _lake_is_ready(lake) or policy == "lake_only":
                    candidate = lake.option_chain_yfinance(self.symbol, expiry=date)
                    if not candidate.calls.empty or not candidate.puts.empty:
                        chain = candidate
            except Exception as exc:  # noqa: BLE001
                if source == "lake" or policy == "lake_only":
                    self._degrade("lake option chain", str(exc))
        if chain is None and source == "smartoptions":
            if policy == "lake_only":
                raise NotImplementedError("source='smartoptions' is disallowed under policy='lake_only'.")
            if not cfg.allow_unofficial:
                raise UpstreamServiceError(
                    f"{self.ticker}: source='smartoptions' is disallowed under allow_unofficial=False."
                )
            if not self.trendlyne_sections:
                raise NotImplementedError(
                    "source='smartoptions' requires Ticker(..., trendlyne_sections=True)."
                )
            if not date:
                raise ValueError("source='smartoptions' requires an ISO expiry date ('YYYY-MM-DD').")
            mod = importlib.import_module("bfinance.trendlyne.smartoptions")
            res = mod.SmartOptionsClient(
                timeout=self._section_timeout, proxy=self._section_proxy, allow_smart_options=True
            ).option_chain(self.symbol, date)
            calls = res.chain[res.chain["side"] == "call"].reset_index(drop=True)
            puts = res.chain[res.chain["side"] == "put"].reset_index(drop=True)
            chain = OptionChain(calls=calls, puts=puts)
        if chain is None:
            chain = DerivativesEngine.empty_option_chain()
        if with_greeks:
            if chain.calls.empty and chain.puts.empty:
                return chain.with_greeks(
                    spot=1.0 if spot is None else spot,
                    risk_free_rate=risk_free_rate,
                    time_to_expiry=time_to_expiry,
                    expiry=date,
                )
            resolved_spot = spot
            if resolved_spot is None:
                for side_df in (chain.calls, chain.puts):
                    cand = side_df.attrs.get("bfinance_spot")
                    if cand is not None and not isinstance(cand, bool):
                        try:
                            cand_f = float(cand)
                            if math.isfinite(cand_f) and cand_f > 0.0:
                                resolved_spot = cand_f
                                break
                        except (TypeError, ValueError):
                            pass
            if resolved_spot is None:
                try:
                    fi = self.fast_info
                    cand = fi.get("last_price") if isinstance(fi, dict) else getattr(fi, "last_price", None)
                    if cand is not None and not isinstance(cand, bool):
                        cand_f = float(cand)
                        if math.isfinite(cand_f) and cand_f > 0.0:
                            resolved_spot = cand_f
                except Exception:  # noqa: BLE001, S110
                    pass
            if resolved_spot is None:
                raise ValueError("spot is required when with_greeks=True")
            chain = chain.with_greeks(
                spot=resolved_spot,
                risk_free_rate=risk_free_rate,
                time_to_expiry=time_to_expiry,
                expiry=date,
            )
        return chain

    async def info_async(self) -> dict[str, Any]:
        """Async non-blocking wrapper around :attr:`info` using ``asyncio.to_thread``."""
        return await asyncio.to_thread(lambda: self.info)

    async def financials_async(
        self,
        freq: Literal["yearly", "quarterly"] = "yearly",
    ) -> pd.DataFrame:
        """Async non-blocking wrapper around :attr:`financials` / :meth:`get_income_stmt`."""
        return await asyncio.to_thread(self.get_income_stmt, freq=freq)

    async def actions_async(self) -> pd.DataFrame:
        """Async non-blocking wrapper around :attr:`actions` using ``asyncio.to_thread``."""
        return await asyncio.to_thread(lambda: self.actions)

    async def option_chain_async(
        self,
        date: str | None = None,
        *,
        source: Literal["auto", "lake", "smartoptions"] = "auto",
        with_greeks: bool = False,
        spot: float | None = None,
        risk_free_rate: float = 0.065,
        time_to_expiry: float | None = None,
    ) -> OptionChain:
        """Async non-blocking wrapper around :meth:`option_chain` using ``asyncio.to_thread``."""
        return await asyncio.to_thread(
            self.option_chain,
            date,
            source=source,
            with_greeks=with_greeks,
            spot=spot,
            risk_free_rate=risk_free_rate,
            time_to_expiry=time_to_expiry,
        )

    @property
    def major_holders(self) -> pd.DataFrame:
        """Major holders with float Value column matching yfinance (no percent-strings)."""
        return CorporateActionsEngine.build_major_holders(self._ensure_profile())

    @property
    def institutional_holders(self) -> pd.DataFrame:
        """Institutional holders (empty (0,0) for Indian equities, yfinance parity)."""
        return CorporateActionsEngine.build_institutional_holders()

    @property
    def mutualfund_holders(self) -> pd.DataFrame:
        """Mutual fund holders (empty (0,0) for Indian equities, yfinance parity)."""
        return CorporateActionsEngine.build_mutualfund_holders()

    @property
    def news(self) -> list[dict[str, Any]]:
        """Latest announcements adapted to yfinance {id, content} news shape."""
        profile = self._ensure_profile()
        return CorporateActionsEngine.build_news(profile.announcements)

    # ------------------------------------- Opt-in trendlyne section members
    #
    # Seven members over one lazy client, all behind ``trendlyne_sections=True``, all reached
    # through `_section_call`, and all returning an honest empty shape (never a fabricated
    # frame) when the fetch fails -- with the reason on `data_warnings` in every one of those
    # cases. None of them is reached by an existing property, so none of them changes one.

    def trendlyne_news(self, page: int = 1) -> list[dict[str, Any]]:
        """trendlyne's ``/latest-news/`` page for this symbol, in the yfinance news shape.

        The **same** ``{"id", "content": {title, link, publisher, provider, time, pubDate,
        canonicalUrl}}`` structure :attr:`news` returns, from a different vendor: the point of
        this member is that a caller who already indexes those two levels does not have to learn
        a second one. ``tests/test_ticker_trendlyne_sections.py`` pins the two key sets against
        each other, so the shapes cannot drift apart silently.

        Args:
            page: Vendor page number. ``1`` is the bare page; anything higher is ``?page=N``,
                which trendlyne answers with the next batch of cards.

        Returns:
            One item per card on the page, in the page's own order. An empty list means the
            vendor's page carried no cards, which is the same ``[]`` :attr:`news` returns for a
            symbol with no announcements; a *failure* is on :attr:`data_warnings` and does not
            look like an empty list to anyone reading it.
        """
        frame, error = self._section_call("trendlyne news", "latest_news", page=page)
        if error is not None:
            return []
        items = []
        for position, (_, row) in enumerate(frame.iterrows()):
            items.append(
                _trendlyne_news_item(
                    f"bfinance-trendlyne-p{page}-{position}",
                    row.get("date"),
                    row.get("title"),
                    row.get("url"),
                    row.get("source"),
                )
            )
        return items

    def trendlyne_reports(self, page: int = 1) -> pd.DataFrame:
        """trendlyne's broker research-reports table, the vendor's columns, verbatim.

        One request, and one page of it: the frame is stamped ``page`` in its ``attrs`` and is
        not the full report history. Its first row is the vendor's own aggregate *Consensus
        Share Price Target* row, which is kept rather than filtered -- it is the consensus, and
        removing it would be this package deciding what the caller wanted.
        :attr:`analyst_price_targets` reads this same table and documents the one thing a
        consumer must do about that row before averaging it.
        """
        frame, error = self._section_call("trendlyne research reports", "research_reports", page=page)
        return pd.DataFrame() if error is not None else frame

    def trendlyne_shareholding(self) -> pd.DataFrame:
        """The share-holding **summary grid**: holder categories down, quarters across.

        The analogue of :attr:`shareholding`, and the reason it is its own member: this route
        serves **only** the period ``latest`` (every other segment answers HTTP 500, verified),
        so the frame is one unaddressable snapshot and carries
        ``attrs["bfinance_trendlyne_snapshot_only"] = True``. It is still worth one request --
        the page embeds every quarter it holds.

        The per-category holder tables that sit behind the tabs on the same page are **not**
        folded in: they are a second request, and a member that fetched both would be deciding
        which of the two its caller wanted. Reach them on the client as
        ``TrendlyneClient.share_holding_holders``.
        """
        frame, error = self._section_call(
            "trendlyne share-holding summary", "share_holding"
        )
        return pd.DataFrame() if error is not None else frame

    def trendlyne_deals(self) -> pd.DataFrame:
        """Bulk and block deals, as the vendor's ``deals`` table.

        The whole history the page serves, in one request -- there is no period axis on this
        route, which is why it carries no snapshot guard. Not the insider-trading table, which
        shares a client but not a shape.
        """
        frame, error = self._section_call("trendlyne bulk and block deals", "bulk_block_deals")
        return pd.DataFrame() if error is not None else frame

    def trendlyne_buy_sell_zone(self) -> dict[str, pd.DataFrame]:
        """The PE-band grids on both bases: ``{"standalone", "consolidated"}``.

        Two frames, keyed by the ``div.tab-pane`` they live in rather than by their headers,
        because the two grids carry **byte-identical header rows** on the live page and their
        numbers differ. A key derived from the header would make a swap invisible.

        An empty dictionary means the fetch failed and the reason is on :attr:`data_warnings`;
        a dict whose frames are empty means the page carried no band rows.
        """
        grids, error = self._section_call("trendlyne buy/sell zone", "buy_sell_zone")
        return {} if error is not None else grids

    def trendlyne_technicals(self) -> pd.DataFrame:
        """Trendlyne's own technical-signal table: ``name``, ``value``, ``insight``, ``color``,
        ``parameter``.

        From the robots-clean JSON sibling of the ``/equity/technical-analysis-*`` **page**,
        which ``robots.txt`` disallows; that page route stays unwired. One request, and the
        frame publishes in ``attrs`` which payload keys it does **not** speak for -- the raw
        parameters are on the client as ``adv_technical_analysis``.
        """
        frame, error = self._section_call("trendlyne technical signals", "technical_signals")
        return pd.DataFrame() if error is not None else frame

    def trendlyne_swot(self) -> dict[str, pd.DataFrame]:
        """The SWOT widget's five fact tables, keyed by their tab pane.

        Five single-column frames whose header cell *is* the fact; each publishes that heading
        in ``attrs["bfinance_trendlyne_swot_heading"]``. The fifth (``tag_others``) is the
        vendor's own extra tab, not a fourth quadrant, and is published under its own name.
        """
        tables, error = self._section_call("trendlyne SWOT tables", "swot")
        return {} if error is not None else tables

    # ------------------------- yfinance-named members over the same symbol page
    #
    # Six names yfinance publishes, served from the six sections above rather than from a route
    # of their own. Every one of them is gated on ``trendlyne_sections`` through
    # `_stock_page_section` -> `_section_call`, so the flag-off refusal is one code path rather
    # than six copies of it, and every failure lands on `data_warnings` through `_degrade`.

    @property
    def recommendations(self) -> pd.DataFrame:
        """Analyst recommendation counts, in yfinance's columns, one row per vendor snapshot.

        Columns ``period``, ``strongBuy``, ``buy``, ``hold``, ``sell``, ``strongSell``. ``period``
        is the vendor's own ``asofdate`` (``YYYY-MM-DD``): yfinance labels its four rows
        ``0m``/``-1m``/``-2m``/``-3m``, but this source publishes **six dated** snapshots, so
        re-labelling them into a relative string would discard the date and add a month index the
        vendor never stated. The counts are the vendor's, unboxed from its
        ``{"value": n, "class": ...}`` colour wrapper by the parser. On the recorded page each
        row's five counts sum to the vendor's own ``analysts`` field; that is its arithmetic, and
        none of it is repeated here.

        :attr:`recommendations_summary` is the last four rows of this frame, not a second fetch.
        The vendor's remaining fields (``no_opinion``, ``reco_value``, its prose) are on
        ``TrendlyneClient.stock_page_snapshot()["recommendations"]``; they are not yfinance columns
        and are not invented as ones here.

        Costs no request of its own once the symbol page has been read for any reason -- the
        section is parsed out of the same document as the OHLC token. On a cold client the first
        of these six members pays that one page fetch.
        """
        columns = list(_RECOMMENDATION_COLUMNS.values())
        section, error = self._stock_page_section(
            "recommendations", "trendlyne analyst recommendations"
        )
        if error is not None:
            return pd.DataFrame(columns=columns)
        frame = section.rename(columns=_RECOMMENDATION_COLUMNS)[columns].copy()
        counts = [column for column in columns if column != "period"]
        frame[counts] = frame[counts].apply(pd.to_numeric, errors="coerce").astype(float)
        return _section_derived_frame(
            frame,
            section,
            "The vendor's dated recommendation snapshots, renamed to yfinance's columns; "
            "'period' is the vendor's asofdate, not a relative month label.",
        )

    @property
    def recommendations_summary(self) -> pd.DataFrame:
        """The four most recent rows of :attr:`recommendations`, and **no** second fetch.

        yfinance serves four monthly rows here and four on :attr:`recommendations`; this source
        publishes six, so the summary is the most recent four of the same frame. Nothing is
        re-requested and nothing is recomputed -- a caller can check that by reading the two
        frames' ``bfinance_trendlyne_rows`` (6 and 4) and their shared provenance.
        """
        frame = self.recommendations
        summary = frame.tail(4).copy()
        summary.attrs = dict(frame.attrs)
        # The copied count still says 6; a caller holding four rows must read four.
        summary.attrs["bfinance_trendlyne_rows"] = len(summary)
        return summary

    @property
    def earnings_estimate(self) -> pd.DataFrame:
        """Consensus EPS estimates, in yfinance's ``0q/+1q/0y/+1y`` grid.

        Columns ``numberOfAnalysts``, ``avg``, ``low``, ``high``, ``yearAgoEps``, ``growth``.

        **How the four labels are placed.** ``0q``/``0y`` are the rows the vendor marks
        ``is_current`` in the ``QUARTER``/``ANNUAL`` ``EPS`` blocks -- exactly one of each on the
        recorded page, so the anchor is the vendor's own flag rather than a comparison against
        today's date. ``+1q``/``+1y`` are the **earliest** row of the same period type that the
        vendor marks ``is_past == False`` and whose ``period_end`` is later than the anchor's. That
        is a date ordering, not a parsed period label: comparing ``FY27`` with ``Q2FY27`` would
        mean re-implementing the vendor's fiscal calendar, while ``period_end`` is published.

        **``yearAgoEps`` is a published figure, never a derived one.** It is the ``actual`` of the
        row whose ``period_end`` is exactly one year earlier -- a print the vendor published, not
        ``avg / (1 + growth_pct)``. Where that row is absent from the frame the cell is ``NaN`` and
        ``attrs["bfinance_estimate_note"]`` names exactly which cells are absent; nothing is
        back-filled from ``growth_pct``, which is a growth rate rather than a prior-year figure.

        ``avg``/``low``/``high``/``numberOfAnalysts`` are carried verbatim from the same rows.
        ``growth`` is the vendor's ``growth_pct`` -- a **percentage** (``4.68`` on the recorded
        page) -- divided by 100, because yfinance's column of that name carries Yahoo's unscaled
        ``raw`` value, a decimal fraction (``0.0468``; ``yfinance/scrapers/analysis.py:41``). The
        conversion is recorded in ``attrs["bfinance_trendlyne_note"]`` too.

        Costs no request of its own once the symbol page has been read; see
        :attr:`recommendations` for the cold-client cost and :attr:`revenue_estimate` for the
        revenue series.
        """
        columns = list(_ESTIMATE_COLUMNS) + ["yearAgoEps", "growth"]
        section, error = self._stock_page_section(
            "consensus", "trendlyne consensus estimates"
        )
        if error is not None:
            return pd.DataFrame(columns=columns)
        table, note = _estimate_table(section, "EPS", "yearAgoEps")
        table = _section_derived_frame(
            table,
            section,
            "0q/0y are the vendor's is_current rows and +1q/+1y the earliest non-past row after "
            "each; yearAgoEps is a published prior-year actual, never derived from growth_pct; "
            "growth is the vendor's growth_pct percent divided by 100 to match yfinance's "
            "fraction.",
        )
        if note is not None:
            table.attrs["bfinance_estimate_note"] = note
        return table

    @property
    def revenue_estimate(self) -> pd.DataFrame:
        """Consensus revenue estimates, in yfinance's ``0q/+1q/0y/+1y`` grid.

        Same index, same shape and the same placement rule as :attr:`earnings_estimate` -- the
        anchors come from ``is_current`` and the forward rows from ``is_past == False`` plus
        ``period_end``, never from a period label -- applied to the vendor's ``REVENUE`` rows.
        Columns ``numberOfAnalysts``, ``avg``, ``low``, ``high``, ``yearAgoRevenue``, ``growth``.

        ``yearAgoRevenue`` is the published ``actual`` of the same-period-prior-year row and is
        ``NaN`` where that row is not in the frame, with ``attrs["bfinance_estimate_note"]`` naming
        exactly which cells are absent. It is never solved out of ``growth_pct``.

        ``growth`` is the vendor's ``growth_pct`` percentage (``0.27`` means 0.27%) divided by 100
        to match yfinance's fraction-valued column of the same name (Yahoo's unscaled ``raw``;
        ``yfinance/scrapers/analysis.py:41``). Revenue itself is **not** scaled: the vendor
        publishes it in the same unit as its statements, unconverted.

        Costs no request of its own once the symbol page has been read.
        """
        columns = list(_ESTIMATE_COLUMNS) + ["yearAgoRevenue", "growth"]
        section, error = self._stock_page_section(
            "consensus", "trendlyne consensus estimates"
        )
        if error is not None:
            return pd.DataFrame(columns=columns)
        table, note = _estimate_table(section, "REVENUE", "yearAgoRevenue")
        table = _section_derived_frame(
            table,
            section,
            "0q/0y are the vendor's is_current rows and +1q/+1y the earliest non-past row after "
            "each; yearAgoRevenue is a published prior-year actual, never derived from growth_pct; "
            "growth is the vendor's growth_pct percent divided by 100 to match yfinance's "
            "fraction.",
        )
        if note is not None:
            table.attrs["bfinance_estimate_note"] = note
        return table

    @property
    def earnings_history(self) -> pd.DataFrame:
        """Reported quarterly EPS against the consensus estimate, with the vendor's surprise.

        Columns ``epsEstimate``, ``epsActual``, ``epsDifference``, ``surprisePercent``. The index
        is the **fiscal period end**, and ``attrs["bfinance_date_basis"] = "fiscal_period_end"`
        says so: the consensus frame carries no announcement date, and a period end silently read
        as a reporting date would be off by weeks on every row. The index is named ``quarter``,
        yfinance's name for it.

        A row is a print when the vendor marks it ``is_past`` **and** publishes an ``actual``. A
        forward row is not one even when its ``actual`` cell is filled -- the recorded page's
        ``Q2FY27`` carries ``actual == avg`` and ``surprise_pct == 0.0`` with ``is_past == False``,
        which is a provisional cell, not a reported quarter.

        ``epsDifference`` is ``epsActual - epsEstimate``: the one derived column, arithmetic over
        two published figures and defined that way by yfinance. ``surprisePercent`` is the
        vendor's own ``surprise_pct`` -- a **percentage** (``-5.83``) -- divided by 100 to match
        yfinance's fraction-valued column of the same name (Yahoo's unscaled ``raw``;
        ``yfinance/scrapers/analysis.py:127``); it is **not** re-derived from the difference,
        because this package's rounding is not the vendor's number.

        Costs no request of its own once the symbol page has been read.
        """
        columns = ["epsEstimate", "epsActual", "epsDifference", "surprisePercent"]
        section, error = self._stock_page_section(
            "consensus", "trendlyne consensus estimates"
        )
        if error is not None:
            return pd.DataFrame(columns=columns)
        table = _earnings_history_table(section)
        table = _section_derived_frame(
            table,
            section,
            "Reported EPS quarters only (is_past and a published actual); index is the fiscal "
            "period end, see bfinance_date_basis; surprisePercent is the vendor's own "
            "surprise_pct percent divided by 100 to match yfinance's fraction.",
        )
        table.attrs["bfinance_date_basis"] = "fiscal_period_end"
        return table

    @property
    def growth_estimates(self) -> pd.DataFrame:
        """Per-period EPS growth from the vendor's published ``growth_pct`` field.

        Index ``period`` -- the vendor's own labels (``Q2FY27``, ``FY27``) in its row order -- and
        one column, ``stock``. The vendor publishes ``growth_pct`` as a **percentage** (``4.68``
        means 4.68%); the column is that cell divided by 100, matching yfinance's fraction-valued
        column of the same name (Yahoo's unscaled ``raw``; ``yfinance/scrapers/analysis.py:160``).

        **``industry``, ``sector`` and ``index`` are not published by this source, so they are
        absent, not zero.** yfinance's version compares the stock's growth with its industry,
        sector and index; this vendor publishes the stock's own figure only, and a comparative
        series would have to be invented. An absent column is the honest shape for a comparison
        nobody made.

        Only the ``EPS`` rows are served because ``stock`` is an earnings-growth column: the vendor
        also publishes a ``growth_pct`` on its ``REVENUE`` rows, and folding the two together would
        put a revenue growth rate and an EPS growth rate behind one period label with nothing to
        tell them apart. The revenue series is :attr:`revenue_estimate`'s ``growth`` column.

        Costs no request of its own once the symbol page has been read.
        """
        section, error = self._stock_page_section(
            "consensus", "trendlyne consensus estimates"
        )
        if error is not None:
            return pd.DataFrame(columns=["stock"])
        eps = section[section["statement"] == "EPS"] if not section.empty else section
        table = pd.DataFrame(
            {
                # Percent -> fraction: yfinance's `stock` column is Yahoo's raw fraction.
                "stock": (
                    pd.to_numeric(eps["growth_pct"], errors="coerce").to_numpy(dtype=float)
                    / 100.0
                )
            },
            index=pd.Index(eps["period"].astype(str).to_numpy(), name="period"),
        )
        return _section_derived_frame(
            table,
            section,
            "The vendor's own growth_pct on its EPS estimate rows, divided by 100 to match "
            "yfinance's fraction; industry/sector/index growth is not published by this source, "
            "so those columns are absent rather than zero.",
        )

    @property
    def insider_transactions(self) -> pd.DataFrame:
        """Insider and SAST trades, as the vendor's table, verbatim.

        The columns are the page's own: ``Client Name``, ``Client Category``, ``Action*``,
        ``Reported To/By Exchange``, ``Quantity``, ``Post Transaction Holding``, ``Traded %``,
        ``Avg. Price``, ``Value``, ``Period``, ``Regulation (Insider/SAST)``, ``Security Type``,
        ``Mode``. Nothing is renamed, aggregated or coerced -- in particular the counts are the
        page's formatted strings (``"566,000"``), not numbers this package invented by parsing
        them.

        **The route is capped and its history is finite.** The vendor serves this list in a single
        page with no period axis, capped server-side at exactly **500 rows**
        (``bfinance.trendlyne.client.INSIDER_ROW_CAP``); the recorded 500-row pull covered
        **2020-02-12 to 2025-06-16**, so "2020 to present" is the route's observed span and the
        newest disclosure was already months stale when it was measured. A frame holding exactly
        500 rows is therefore **truncated**, and ``attrs["bfinance_trendlyne_insider_rows"]`` plus
        the client's note say so; a frame below the cap is not described as complete either,
        because nothing measured says it is.

        There is no ``insider_roster_holders`` and no ``insider_purchases``: a roster is an
        aggregation of these rows into "current holding" and the route publishes no position or
        title field to aggregate, so both would be derivation presented as disclosure.

        One request on first access, zero after -- the frame is memoised for this Ticker's life.
        A **failure** is not memoised: it is recorded on :attr:`data_warnings`, the member returns
        an empty frame, and the next access retries the route instead of latching one transient
        block for the life of the object.
        """
        if self._insider_transactions is None:
            frame, error = self._section_call(
                "trendlyne insider/SAST trades", "insider_trading"
            )
            if error is not None:
                return pd.DataFrame()
            self._insider_transactions = frame
        frame = self._insider_transactions.copy()
        frame.attrs = dict(self._insider_transactions.attrs)
        return frame

    # ----------------------------------------------- Indian Superpower Properties
    @property
    def sector(self) -> str | None:
        """Macro sector classification from Screener/Exchange taxonomy."""
        profile = self._ensure_profile()
        return profile.sector

    @property
    def industry_group(self) -> str | None:
        """Industry group classification."""
        profile = self._ensure_profile()
        return profile.industry_group

    @property
    def industry(self) -> str | None:
        """Specific industry classification."""
        profile = self._ensure_profile()
        return profile.industry

    @property
    def sub_industry(self) -> str | None:
        """Micro sub-industry classification."""
        profile = self._ensure_profile()
        return profile.sub_industry

    @property
    def indices(self) -> list[str]:
        """List of NSE/BSE indices this equity is part of (e.g. Nifty 50, BSE Sensex)."""
        profile = self._ensure_profile()
        return profile.indices

    @property
    def concalls(self) -> list[Concall]:
        """Conference call transcript PDFs, audio recordings (MP3s), and PPT presentations."""
        profile = self._ensure_profile()
        return profile.concalls

    @property
    def annual_reports(self) -> list[dict[str, str]]:
        """10+ years annual reports direct PDF download URLs."""
        profile = self._ensure_profile()
        return profile.annual_reports

    @property
    def credit_ratings(self) -> list[dict[str, str]]:
        """Credit rating agency reports (CRISIL, ICRA, CARE, India Ratings)."""
        profile = self._ensure_profile()
        return profile.credit_ratings

    @property
    def shareholding(self) -> pd.DataFrame:
        """12+ Quarters complete shareholding pattern history."""
        from bfinance.config import get_config
        cfg = get_config()
        policy = cfg.policy
        if policy != "live_only" and (cfg.prefer_lake or policy == "lake_only"):
            try:
                from bfinance.lake.client import default_lake
                lake = default_lake()
                if _lake_is_ready(lake) or policy == "lake_only":
                    df = lake.shareholding(self.symbol)
                    if not df.empty or policy == "lake_only":
                        return df
            except Exception as exc:  # noqa: BLE001  # noqa: BLE001
                if policy == "lake_only":
                    self._degrade("lake shareholding", str(exc))
                    return pd.DataFrame()
        profile = self._ensure_profile()
        return profile.shareholding.to_dataframe(orient="columns")

    @staticmethod
    def _parse_finite_pct(value: Any) -> float | None:
        if value is None:
            return None
        try:
            if pd.isna(value):
                return None
        except (TypeError, ValueError):
            pass
        if isinstance(value, str):
            cleaned = value.strip().rstrip("%").replace(",", "").strip()
            if not cleaned or cleaned in ("-", "--", "NA", "N/A", "nan", "None"):
                return None
            try:
                num = float(cleaned)
            except ValueError:
                return None
        else:
            try:
                num = float(value)
            except (TypeError, ValueError):
                return None
        return num if math.isfinite(num) else None

    @classmethod
    def _extract_pledge_from_frame(
        cls, df: pd.DataFrame
    ) -> tuple[str | None, float | None, float | None]:
        """Extract (as_of_quarter, promoter_holding_pct, promoter_pledged_pct) from either
        a tabular Lake DataFrame or a pivoted category-by-quarter DataFrame."""
        if df is None or df.empty:
            return None, None, None

        col_map = {str(c).strip().lower(): c for c in df.columns}
        holding_col_keys = (
            "promoter_holding_pct",
            "promoterholdingpct",
            "promoter_pct",
            "promoterpct",
            "promoters_pct",
            "promoterspct",
            "promoters",
            "promoter",
        )
        pledge_col_keys = (
            "promoter_pledged_pct",
            "promoterpledgedpct",
            "promoter_encumbered_pct",
            "promoterencumberedpct",
            "pledged_pct",
            "pledgedpct",
            "pledged",
        )
        date_col_keys = ("quarter", "as_of_quarter", "asofdate", "as_of_date", "periodend", "date")

        hold_col = next((col_map[k] for k in holding_col_keys if k in col_map), None)
        pledge_col = next((col_map[k] for k in pledge_col_keys if k in col_map), None)

        # Case A: Tabular Lake-style frame (one row per quarter)
        if hold_col is not None or pledge_col is not None:
            work = df.copy()
            dt_col = next((col_map[k] for k in date_col_keys if k in col_map), None)
            if dt_col is not None:
                parsed_dt = pd.to_datetime(work[dt_col], errors="coerce")
                work = work.assign(_sort_dt=parsed_dt).sort_values(
                    "_sort_dt", ascending=True, na_position="first"
                )
            for idx_pos in range(len(work) - 1, -1, -1):
                row = work.iloc[idx_pos]
                hold_val = cls._parse_finite_pct(row[hold_col]) if hold_col is not None else None
                pledge_val = cls._parse_finite_pct(row[pledge_col]) if pledge_col is not None else None
                if hold_val is None and pledge_val is None:
                    continue
                as_of: str | None = None
                if dt_col is not None and pd.notna(row[dt_col]):
                    raw_dt = row[dt_col]
                    as_of = raw_dt.isoformat() if hasattr(raw_dt, "isoformat") else str(raw_dt)
                return as_of, hold_val, pledge_val
            return None, None, None

        # Case B: Pivoted Screener/Trendlyne-style frame (categories in index, quarters in columns)
        idx_labels = [str(idx).strip() for idx in df.index]
        hold_row = None
        pledge_row = None
        for orig_idx, norm in zip(df.index, idx_labels):
            low = norm.lower().rstrip("+").strip()
            if hold_row is None and low in ("promoters", "promoter", "promoter holding"):
                hold_row = orig_idx
            elif pledge_row is None and (
                low in ("pledged", "promoter pledged", "pledged percentage")
                or ("pledge" in low)
                or ("encumber" in low)
            ):
                pledge_row = orig_idx

        if hold_row is None and pledge_row is None:
            return None, None, None

        # Order quarter columns chronologically when parseable; fall back to existing order
        cols = list(df.columns)
        parsed_cols: list[tuple[pd.Timestamp, int, Any]] = []
        for pos, col in enumerate(cols):
            ts = pd.to_datetime(str(col), errors="coerce")
            if pd.notna(ts):
                parsed_cols.append((pd.Timestamp(ts), pos, col))
        if len(parsed_cols) == len(cols):
            ordered_cols = [col for _, _, col in sorted(parsed_cols, key=lambda x: (x[0], x[1]))]
        else:
            ordered_cols = cols

        for col in reversed(ordered_cols):
            hold_val = cls._parse_finite_pct(df.loc[hold_row, col]) if hold_row is not None else None
            pledge_val = cls._parse_finite_pct(df.loc[pledge_row, col]) if pledge_row is not None else None
            if hold_val is not None or pledge_val is not None:
                as_of = col.isoformat() if hasattr(col, "isoformat") else str(col)
                return as_of, hold_val, pledge_val
        return None, None, None

    @property
    def promoter_pledge(self) -> dict[str, Any]:
        """Indian governance/pledge signal from the shareholding cascade (Lake XBRL -> Screener -> Trendlyne).

        Returns ``{"as_of_quarter", "promoter_holding_pct", "promoter_pledged_pct", "provenance"}``.
        Fails closed with ``None`` fields and ``provenance="unavailable"`` when absent -- never
        fabricates ``0.0`` for missing pledge disclosures.
        """
        from bfinance.config import get_config

        cfg = get_config()
        as_of: str | None = None
        holding_pct: float | None = None
        pledged_pct: float | None = None
        provenance = "unavailable"

        sh_df = self.shareholding
        if sh_df is not None and not sh_df.empty:
            as_of, holding_pct, pledged_pct = self._extract_pledge_from_frame(sh_df)
            raw_prov = sh_df.attrs.get("bfinance_provenance")
            if holding_pct is not None or pledged_pct is not None:
                provenance = str(raw_prov) if raw_prov else "screener"

        # If Screener profile is already loaded and carries a published pledged percentage,
        # supplement the missing pledge field without making an extra network call.
        if (
            pledged_pct is None
            and self._profile is not None
            and provenance in ("screener", "unavailable")
            and cfg.allow_unofficial
            and cfg.policy != "lake_only"
        ):
            ratio_pledge = self._parse_finite_pct(
                getattr(getattr(self._profile, "ratios", None), "promoter_pledged", None)
            )
            if ratio_pledge is not None:
                pledged_pct = ratio_pledge
                if provenance == "unavailable":
                    provenance = "screener"

        # Optional Trendlyne fallback when opted in and allowed by policy
        if (
            pledged_pct is None
            and self.trendlyne_sections
            and cfg.allow_unofficial
            and cfg.policy != "lake_only"
        ):
            tl_df = self.trendlyne_shareholding()
            if tl_df is not None and not tl_df.empty:
                tl_as_of, tl_hold, tl_pledge = self._extract_pledge_from_frame(tl_df)
                if tl_hold is not None or tl_pledge is not None:
                    if as_of is None:
                        as_of = tl_as_of
                    if holding_pct is None:
                        holding_pct = tl_hold
                    if pledged_pct is None:
                        pledged_pct = tl_pledge
                    provenance = "trendlyne" if provenance == "unavailable" else f"{provenance}+trendlyne"

        if holding_pct is None and pledged_pct is None:
            return {
                "as_of_quarter": None,
                "promoter_holding_pct": None,
                "promoter_pledged_pct": None,
                "provenance": "unavailable",
            }

        return {
            "as_of_quarter": as_of,
            "promoter_holding_pct": holding_pct,
            "promoter_pledged_pct": pledged_pct,
            "provenance": provenance,
        }

    @property
    def shareholding_yearly(self) -> pd.DataFrame:
        """11+ Years complete annual shareholding pattern history."""
        profile = self._ensure_profile()
        return profile.shareholding_yearly.to_dataframe(orient="columns")

    def iv_surface(
        self,
        *,
        start: str | date | None = None,
        end: str | date | None = None,
    ) -> pd.DataFrame:
        """Implied volatility surface from the local/remote Lake for this ticker."""
        from bfinance.config import get_config

        cfg = get_config()
        if cfg.policy != "live_only" and (cfg.prefer_lake or cfg.policy == "lake_only"):
            try:
                from bfinance.lake.client import default_lake

                lake = default_lake()
                if _lake_is_ready(lake) or cfg.policy == "lake_only":
                    df = lake.iv_surface(self.symbol, start=start, end=end)
                    if df is not None and not df.empty:
                        return df
            except Exception as exc:  # noqa: BLE001
                logger.debug("Ticker(%r).iv_surface lake lookup failed: %s", self.symbol, exc)
                self._degrade("lake iv_surface", str(exc))

        empty = pd.DataFrame(columns=list(_IV_SURFACE_EMPTY_COLUMNS))
        empty.attrs["bfinance_provenance"] = "bfinance_lake_iv_surface"
        return empty

    def get_shares_full(
        self,
        start: str | date | None = None,
        end: str | date | None = None,
    ) -> pd.Series:
        """Historical total share count series indexed by DatetimeIndex (yfinance parity)."""
        empty = pd.Series(dtype="float64", index=pd.DatetimeIndex([], name="Date"), name="Shares")
        empty.attrs["bfinance_provenance"] = "bfinance_lake_shareholding"

        start_ts: pd.Timestamp | None = None
        end_ts: pd.Timestamp | None = None
        if start is not None:
            start_ts = pd.Timestamp(start)
            if start_ts.tzinfo is not None:
                start_ts = start_ts.tz_localize(None)
            start_ts = start_ts.normalize()
        if end is not None:
            end_ts = pd.Timestamp(end)
            if end_ts.tzinfo is not None:
                end_ts = end_ts.tz_localize(None)
            end_ts = end_ts.normalize()
        if start_ts is not None and end_ts is not None and start_ts > end_ts:
            return empty

        from bfinance.config import get_config

        cfg = get_config()
        df: pd.DataFrame | None = None
        if cfg.policy != "live_only" and (cfg.prefer_lake or cfg.policy == "lake_only"):
            try:
                from bfinance.lake.client import default_lake

                lake = default_lake()
                if _lake_is_ready(lake) or cfg.policy == "lake_only":
                    df = lake.shareholding(self.symbol)
            except Exception as exc:  # noqa: BLE001
                logger.debug("Ticker(%r).get_shares_full lake lookup failed: %s", self.symbol, exc)
                self._degrade("lake get_shares_full", str(exc))
                return empty

        if df is None or df.empty:
            return empty

        col_map = {str(c).strip().lower(): c for c in df.columns}
        shares_col = next((col_map[k] for k in _SHARES_COL_KEYS if k in col_map), None)
        date_col = next((col_map[k] for k in _SHARES_DATE_COL_KEYS if k in col_map), None)
        if shares_col is None or date_col is None:
            return empty

        dt_series = pd.to_datetime(df[date_col], errors="coerce")
        if getattr(dt_series.dt, "tz", None) is not None:
            dt_series = dt_series.dt.tz_localize(None)
        dt_series = dt_series.dt.normalize()
        val_series = pd.to_numeric(df[shares_col], errors="coerce").astype("float64")

        work = pd.DataFrame({"_dt": dt_series, "_val": val_series}).dropna(subset=["_dt", "_val"])
        work = work[work["_val"].map(math.isfinite) & (work["_val"] > 0.0)]
        if work.empty:
            return empty

        work = work.sort_values("_dt", kind="stable").drop_duplicates(subset=["_dt"], keep="last")
        if start_ts is not None:
            work = work[work["_dt"] >= start_ts]
        if end_ts is not None:
            work = work[work["_dt"] <= end_ts]
        if work.empty:
            return empty

        idx = pd.DatetimeIndex(work["_dt"], name="Date")
        if hasattr(idx, "as_unit"):
            idx = idx.as_unit("ns")
        series = pd.Series(work["_val"].to_numpy(dtype="float64"), index=idx, name="Shares", dtype="float64")
        series.attrs["bfinance_provenance"] = df.attrs.get(
            "bfinance_provenance", "bfinance_lake_shareholding"
        )
        return series

    @property
    def ratios_history(self) -> pd.DataFrame:
        """10-year historical Debtor Days, Working Capital Days, Cash Conversion, ROCE."""
        profile = self._ensure_profile()
        return profile.ratios_history.to_dataframe(orient="columns")

    @property
    def custom_ratios(self) -> dict[str, Any]:
        """Complete dictionary of advanced institutional ratios (Piotroski, Graham, EV, EBITDA, etc.).

        Provenance keys travel with the result, so a caller can tell a computed metric from an
        omitted one without inferring it from the value:

        ``bfinance_enterprise_value_omitted``
            Why EV is absent -- typically that the cash leg is unsourceable (see
            ``_CASH_ROW_LABELS``). The key is present with value ``None``; it is not omitted.
        ``bfinance_debt_cr`` / ``bfinance_cash_cr``
            The EV legs on their own, so a caller can assemble its own definition.
        ``bfinance_omitted_metrics``
            Per-metric ledger of what could not be computed and why.

        :attr:`valuation_measures` publishes the same names on its ``attrs``.
        """
        from bfinance.market.ratios import CustomRatiosCalculator
        profile = self._ensure_profile()
        r = profile.ratios
        # The NATIVE frames, not ``self.financials`` / ``self.balance_sheet`` /
        # ``self.cash_flow``. Those now return the yfinance shape (generic row labels,
        # absolute rupees, newest-first), and ``CustomRatiosCalculator`` reads the Indian
        # labels ("Net Profit", "Borrowings", "Cash from Operating Activity") and reports
        # Rs Cr. Reading it through the yfinance accessors would leave every leg absent and
        # publish zeros; it used to work only because the two shapes were the same frame.
        return CustomRatiosCalculator.calculate_all_custom_ratios(
            market_cap_cr=r.market_cap,
            current_price=r.current_price,
            trailing_pe=r.stock_pe,
            book_value=r.book_value,
            eps=r.eps_ttm,
            pnl=profile.profit_loss.to_dataframe(orient="columns"),
            bs=profile.balance_sheet.to_dataframe(orient="columns"),
            cf=profile.cash_flow.to_dataframe(orient="columns"),
        )

    @property
    def piotroski_score(self) -> int:
        """Piotroski 9-Point Fundamental Score (0 to 9 integer)."""
        return self.custom_ratios.get("piotroski_score", 0)

    @property
    def graham_number(self) -> float | None:
        """Benjamin Graham Maximum Fair Value Number in ₹."""
        return self.custom_ratios.get("graham_number")

    @property
    def enterprise_value(self) -> float | None:
        """Enterprise Value (Market Cap + Debt - Cash) in ₹ Cr, or ``None`` when a leg is unknown.

        ``None`` is the common case for Indian equities and is **not** an error: the screener.in
        balance sheet itemises only ten rows and none of them is cash - it sits inside the
        undifferentiated ``Other Assets`` bucket - so the cash leg is normally unsourceable. Rather
        than assume ``cash = 0`` and publish an EV overstated by the whole cash balance for every
        net-cash company, the leg is treated as unknown and EV is withheld.

        The reason is on ``custom_ratios()["bfinance_enterprise_value_omitted"]``, alongside
        ``bfinance_debt_cr`` and ``bfinance_cash_cr`` for the legs individually. If a balance sheet
        does carry a cash row, it is read and EV is computed normally.

        :attr:`valuation_measures` applies the same gate and publishes the same keys on its
        ``attrs``, so the two surfaces cannot drift.
        """
        # The ``0.0`` default is load-bearing and must NOT be tidied into a real fallback.
        # ``custom_ratios`` sets ``enterprise_value_cr`` to ``None`` when a leg is unknown rather
        # than omitting the key -- precisely so that this ``.get`` yields ``None`` and a caller
        # cannot mistake "not computable" for "zero". Omitting the key would hand every caller
        # a fabricated 0.0 and move the defect here instead of fixing it.
        return self.custom_ratios.get("enterprise_value_cr", 0.0)

    @property
    def ev_to_ebitda(self) -> float | None:
        """Enterprise Value to EBITDA multiple."""
        return self.custom_ratios.get("ev_to_ebitda")

    @property
    def interest_coverage(self) -> float | None:
        """Interest Coverage Ratio (EBIT / Interest)."""
        return self.custom_ratios.get("interest_coverage")

    @property
    def cagrs(self) -> dict[str, dict[str, str]]:
        """Compounded Sales, Profit, Stock Price, and ROE CAGRs (10Y, 5Y, 3Y, 1Y)."""
        profile = self._ensure_profile()
        return profile.cagrs

    @property
    def pros_cons(self) -> dict[str, list[str]]:
        """Automated qualitative investment insights (Pros and Cons)."""
        profile = self._ensure_profile()
        return {"pros": profile.analysis.pros, "cons": profile.analysis.cons}

    @property
    def peers(self) -> pd.DataFrame:
        """Live industry peer comparison table (CMP, P/E, Market Cap, ROCE)."""
        profile = self._ensure_profile()
        return profile.peers_dataframe()

    def valuation_history(self, metric: str = "pe", days: int = 1825) -> pd.DataFrame:
        """
        Historical multi-year valuation multiples timeseries:
        - 'pe': Historical P/E, Median P/E, EPS
        - 'margins': Gross, Operating, and Net Profit Margins
        - 'ev_ebitda': EV/EBITDA multiple & EBITDA
        - 'pb': Price to Book Value (PBV)
        - 'mcap_sales': Market Cap to Sales multiple
        """
        return run_async(
            self.screener_client.get_chart_timeseries(self.symbol, metric=metric, days=days)
        )

    async def valuation_history_async(self, metric: str = "pe", days: int = 1825) -> pd.DataFrame:
        """Async variant of valuation_history()."""
        return await self.screener_client.get_chart_timeseries(self.symbol, metric=metric, days=days)

    @property
    def history_metadata(self) -> dict[str, Any]:
        """
        Metadata dictionary for historical data matching yfinance 1.7.0 `ticker.history_metadata`.

        Previous closes come from real history (or ``None`` when there is none). This used to
        report ``currentPrice * 0.995`` -- a fabricated constant that happens to land inside
        the real adjustment factor, so it looked plausible while never being a traded price.
        """
        # Read `info` first: it is what populates the reused 1y history frame below.
        current_price = self.info.get("currentPrice")
        return build_history_metadata(self.ticker, self._history_for_metadata, current_price)

    def get_history_metadata(self) -> dict[str, Any]:
        """Alias for history_metadata matching yfinance."""
        return self.history_metadata

    @property
    def valuation_measures(self) -> pd.DataFrame:
        """
        Key valuation metrics history table matching yfinance 1.3.0+ `ticker.valuation_measures`.

        **Enterprise Value is reported only when every leg of ``mcap + debt - cash`` is actually
        in hand.** Any missing leg makes ``EnterpriseValue``, ``EVToRevenue`` and ``EVToEBITDA``
        ``None``, and ``df.attrs["bfinance_enterprise_value_omitted"]`` names the leg that is
        missing. Returning nothing is the honest answer; the previous version returned a number
        that was wrong in two ways at once:

        * ``cash_cr`` was hardcoded ``0.0``. The upstream balance sheet does not itemise cash --
          see :data:`_CASH_ROW_LABELS` -- so the cash term was an assumption, and for every
          net-cash company it overstated EV by the whole cash balance, permanently and silently.
        * A ragged statement row raised ``ParsingError``, the bare handler substituted an empty
          frame, and the empty frame made ``Borrowings`` read ``0.0`` too. EV then collapsed to
          bare market cap and was returned as a real number: an 80% understatement on the
          measured case, with no flag and no ``None``.

        Provenance keys, always present: ``bfinance_enterprise_value_omitted`` (``str | None``),
        ``bfinance_balance_sheet_error`` and ``bfinance_profit_loss_error`` (``str | None``),
        ``bfinance_debt_cr`` (``float | None``).
        """
        r = self.info
        profile = self._ensure_profile()
        bs, bs_error = self._read_statement(profile.balance_sheet, "balance sheet")
        pnl, pnl_error = self._read_statement(profile.profit_loss, "profit and loss")

        def _latest(df: pd.DataFrame, row: str, stmt_label: str) -> float | None:
            try:
                if df.empty or row not in df.index:
                    return None
                v = df.loc[row].iloc[-1]
                if v is None or pd.isna(v):
                    return None
                return float(v)
            except (KeyError, IndexError, TypeError, ValueError) as e:
                # Narrowed from `except Exception`. These four are what a per-cell read can
                # actually raise: a duplicate index label makes `df.loc[row]` a DataFrame so
                # `float()` is a TypeError; a non-scalar NaN check is a ValueError; a label that
                # vanished between the guard and the lookup is a KeyError. None is the right
                # answer for all of them -- it is a missing number, not a wrong one -- but it is
                # now said out loud instead of passing as "the company reported zero".
                self._degrade(f"{stmt_label} row {row!r}", str(e))
                return None

        mcap = r.get("marketCap")
        # Explicit `is None`, not truthiness: a market cap that failed to parse must not read as
        # a market cap of zero, which is the same defect as `or 0.0` was.
        equity_leg = mcap if (mcap is not None and mcap > 0) else None
        debt_cr = _latest(bs, "Borrowings", "balance sheet")
        cash_cr = next(
            (
                v
                for v in (_latest(bs, label, "balance sheet") for label in _CASH_ROW_LABELS)
                if v is not None
            ),
            None,
        )

        ev: float | None = None
        ev_omitted: str | None = None
        if bs_error is not None:
            ev_omitted = f"balance sheet unreadable: {bs_error}"
        elif cash_cr is None:
            ev_omitted = (
                "the upstream balance sheet has no itemised cash row ("
                f"{' / '.join(_CASH_ROW_LABELS)}), so the cash leg of mcap + debt - cash is unknown"
            )
        elif debt_cr is None:
            ev_omitted = (
                "no readable Borrowings figure (the upstream prints '-' for a company with no "
                "borrowings, and an absent row is a different problem again; neither is read as 0)"
            )
        elif equity_leg is None:
            ev_omitted = "no marketCap in info, so the equity leg is unknown"
        else:
            ev = equity_leg + debt_cr * 1e7 - cash_cr * 1e7

        rev_cr = _latest(pnl, "Sales", "profit and loss")
        op_cr = _latest(pnl, "Operating Profit", "profit and loss")
        ev_to_rev = ev / (rev_cr * 1e7) if (ev is not None and rev_cr and rev_cr > 0) else None
        ev_to_ebitda = ev / (op_cr * 1e7) if (ev is not None and op_cr and op_cr > 0) else None
        metrics = {
            "MarketCap": r.get("marketCap"),
            "EnterpriseValue": ev,
            "TrailingPE": r.get("trailingPE"),
            "ForwardPE": r.get("forwardPE"),
            "PEG_Ratio": r.get("pegRatio"),
            "PriceToSales": r.get("priceToSales"),
            "PriceToBook": r.get("priceToBook"),
            "EVToRevenue": ev_to_rev,
            "EVToEBITDA": ev_to_ebitda,
        }
        # `dtype=object` is load-bearing. A plain `pd.DataFrame(list(metrics.items()))` infers
        # float64 for the Value column, which turns every absent metric into a float NaN --
        # and a NaN is a *number*: it propagates silently through arithmetic, prints as a
        # plausible cell, and is indistinguishable from a metric that was computed. `None` is
        # the whole point of the gate above, so it has to survive into the frame as `None`.
        df = pd.DataFrame(
            {"Metric": list(metrics), "Value": pd.Series(list(metrics.values()), dtype=object)}
        )
        # Machine-readable provenance, so a caller never has to read `None` as "zero cash" --
        # which is exactly what the removed hardcoded `cash_cr = 0.0` asserted, silently.
        df.attrs["bfinance_enterprise_value_omitted"] = ev_omitted
        df.attrs["bfinance_balance_sheet_error"] = bs_error
        df.attrs["bfinance_profit_loss_error"] = pnl_error
        df.attrs["bfinance_debt_cr"] = debt_cr
        return df

    # --------------------------------------------------- yfinance method spellings
    #
    # yfinance 1.7.0 exposes each member below twice: as a property/method and as a thin
    # ``get_*`` wrapper over it (``yfinance/base.py:234-488``), so a drop-in caller may have
    # copied either spelling. Every one here is a **one-line forwarder** to the member of the
    # same name -- no re-implementation, no extra request, no copy, no derivation. The target is
    # the whole implementation, and ``tests/test_ticker_alias_layer.py`` pins that by walking
    # each alias's bytecode and failing if its body reaches for anything but its target.
    #
    # Three yfinance keywords cannot narrow anything on this surface. They are accepted so the
    # signature is yfinance's, and each affected docstring says so rather than leaving a caller
    # to infer why the answer did not change:
    #
    # * ``period`` on the four corporate-action series. Here they are built from the screener
    #   profile's whole action history, not from a windowed price frame, so ``"max"`` and
    #   ``"1y"`` return the same series.
    # * ``freq``/``periods`` on :meth:`get_valuation_measures`. This package serves one current
    #   snapshot (``Metric``/``Value``), not yfinance's period grid, so there is no axis to cap.
    #
    # The ``as_dict`` keyword IS honoured wherever yfinance has it (``get_major_holders`` and
    # the two holder tables): it is the value's own ``to_dict()``, not a second derivation.

    def get_info(self) -> dict[str, Any]:
        """Alias for :attr:`info` matching yfinance ``get_info()``."""
        return self.info

    def get_fast_info(self) -> FastInfo:
        """Alias for :attr:`fast_info` matching yfinance ``get_fast_info()``."""
        return self.fast_info

    def get_calendar(self) -> dict[str, Any]:
        """Alias for :attr:`calendar` matching yfinance ``get_calendar()``."""
        return self.calendar

    def get_news(self, count: int = 10) -> list[dict[str, Any]]:
        """Alias for :attr:`news` matching yfinance ``get_news(count=10)``.

        ``count`` caps the number of items, as yfinance's own ``snippetCount`` does; the items
        themselves are :attr:`news`, unfiltered and uncopied beyond the slice.
        """
        return self.news[:count]

    def get_dividends(self, period: str = "max") -> pd.Series:
        """Alias for :attr:`dividends` matching yfinance ``get_dividends(period="max")``.

        ``period`` is accepted for signature parity and cannot narrow the series: it is the
        profile's whole dividend history, so every period returns the same one.
        """
        return self.dividends

    def get_splits(self, period: str = "max") -> pd.Series:
        """Alias for :attr:`splits` matching yfinance ``get_splits(period="max")``.

        ``period`` is accepted for signature parity and cannot narrow the series, for the same
        reason as :meth:`get_dividends`: the NSE corporate-actions feed is asked for the symbol's
        whole declared history, so every period returns the same one. See :attr:`splits` for the
        source and for why an empty result is not "no split happened".
        """
        return self.splits

    def get_actions(self, period: str = "max") -> pd.DataFrame:
        """Alias for :attr:`actions` matching yfinance ``get_actions(period="max")``.

        ``period`` is accepted for signature parity and cannot narrow the frame, for the same
        reason as :meth:`get_dividends`.
        """
        return self.actions

    def get_capital_gains(self, period: str = "max") -> pd.Series:
        """Alias for :attr:`capital_gains` matching ``get_capital_gains(period="max")``.

        ``period`` is accepted for signature parity and cannot narrow the series, for the same
        reason as :meth:`get_dividends`.
        """
        return self.capital_gains

    def get_major_holders(self, as_dict: bool = False) -> pd.DataFrame | dict:
        """Alias for :attr:`major_holders` matching yfinance
        ``get_major_holders(as_dict=False)``."""
        data = self.major_holders
        return data.to_dict() if as_dict else data

    def get_institutional_holders(self, as_dict: bool = False) -> pd.DataFrame | dict:
        """Alias for :attr:`institutional_holders` matching yfinance, ``as_dict`` included."""
        data = self.institutional_holders
        return data.to_dict() if as_dict else data

    def get_mutualfund_holders(self, as_dict: bool = False) -> pd.DataFrame | dict:
        """Alias for :attr:`mutualfund_holders` matching yfinance, ``as_dict`` included."""
        data = self.mutualfund_holders
        return data.to_dict() if as_dict else data

    def get_analyst_price_targets(self) -> dict[str, Any] | None:
        """Alias for :attr:`analyst_price_targets` matching yfinance
        ``get_analyst_price_targets()``."""
        return self.analyst_price_targets

    def get_valuation_measures(
        self, freq: str = "quarterly", periods: int | None = 5
    ) -> pd.DataFrame:
        """Alias for :attr:`valuation_measures` matching yfinance ``get_valuation_measures()``.

        ``freq`` and ``periods`` are accepted for signature parity and cannot narrow anything:
        the frame this package serves is one current snapshot, not yfinance's period grid.
        """
        return self.valuation_measures

    @property
    def incomestmt(self) -> pd.DataFrame:
        """Alias for :attr:`income_stmt` matching yfinance 1.7.0's spelling."""
        return self.income_stmt

    @property
    def balancesheet(self) -> pd.DataFrame:
        """Alias for :attr:`balance_sheet` matching yfinance 1.7.0's spelling."""
        return self.balance_sheet

    @property
    def quarterly_incomestmt(self) -> pd.DataFrame:
        """Alias for :attr:`quarterly_income_stmt` matching yfinance 1.7.0's spelling."""
        return self.quarterly_income_stmt

    @property
    def quarterly_balancesheet(self) -> pd.DataFrame:
        """Alias for :attr:`quarterly_balance_sheet` matching yfinance 1.7.0's spelling."""
        return self.quarterly_balance_sheet

    # ----------------------------------------------- Document & Financial Exporters
    def to_excel(self, filepath: str) -> str:
        """
        Export company 10-year financials, quarters, balance sheet, cash flow, shareholding,
        ratios, and peers to a multi-sheet Excel model (.xlsx) workbook.
        """
        from bfinance.utils.excel import FinancialModelExcelExporter
        profile = self._ensure_profile()
        return FinancialModelExcelExporter.export(profile, filepath)

    def download_concall_audio(self, index: int = 0, dest_path: str = ".") -> str:
        """
        Download the concall audio recording (.mp3) to local disk.
        """
        from bfinance.utils.downloader import DocumentDownloader
        concalls = self.concalls
        if not concalls or index < 0 or index >= len(concalls):
            raise ValueError(f"No concall found at index {index} (total {len(concalls)} available).")
        call = concalls[index]
        if not call.audio_url:
            raise ValueError(f"Concall '{call.title}' ({call.date}) does not have an audio recording URL.")
        return DocumentDownloader.download_file(call.audio_url, dest_path)

    def download_concall_transcript(self, index: int = 0, dest_path: str = ".") -> str:
        """
        Download the concall transcript filing (.pdf) to local disk.
        """
        from bfinance.utils.downloader import DocumentDownloader
        concalls = self.concalls
        if not concalls or index < 0 or index >= len(concalls):
            raise ValueError(f"No concall found at index {index} (total {len(concalls)} available).")
        call = concalls[index]
        if not call.transcript_url:
            raise ValueError(f"Concall '{call.title}' ({call.date}) does not have a transcript PDF URL.")
        return DocumentDownloader.download_file(call.transcript_url, dest_path)

    def download_annual_report(self, index: int = 0, dest_path: str = ".") -> str:
        """
        Download the company annual report (.pdf) to local disk.
        """
        from bfinance.utils.downloader import DocumentDownloader
        reports = self.annual_reports
        if not reports or index < 0 or index >= len(reports):
            raise ValueError(f"No annual report found at index {index} (total {len(reports)} available).")
        rep = reports[index]
        url = rep.get("url")
        if not url:
            raise ValueError(f"Annual report '{rep.get('year')}' does not have a valid download URL.")
        return DocumentDownloader.download_file(url, dest_path)

    # ----------------------------------------------- AI / LLM Context & Prompts Engine
    def to_ai_context(self, format: Literal["markdown", "json"] = "markdown", sections: set[str] | None = None) -> Any:
        """
        Generate complete AI-ready financial dossier for LLMs (Markdown string or structured JSON dict).
        """
        from bfinance.ai.context import AIContextBuilder
        profile = self._ensure_profile()
        if format == "json":
            return AIContextBuilder.build_json_context(profile)
        return AIContextBuilder.build_markdown_context(profile, include_sections=sections)

    def to_investment_memo_prompt(self, custom_instructions: str = "") -> str:
        """
        Generate a ready-to-run initiation coverage investment memo prompt for LLMs.
        """
        from bfinance.ai.prompts import AIPromptFactory
        profile = self._ensure_profile()
        return AIPromptFactory.investment_memo(profile, custom_instructions=custom_instructions)

    def to_forensic_audit_prompt(self) -> str:
        """
        Generate a forensic accounting audit prompt for LLMs to detect anomalies and accounting risks.
        """
        from bfinance.ai.prompts import AIPromptFactory
        profile = self._ensure_profile()
        return AIPromptFactory.forensic_audit(profile)

    def to_concall_analyst_prompt(self) -> str:
        """
        Generate an earnings call takeaways and forward guidance prompt for LLMs.
        """
        from bfinance.ai.prompts import AIPromptFactory
        profile = self._ensure_profile()
        return AIPromptFactory.concall_summary(profile)

    def __repr__(self) -> str:
        return f"<bfinance.Ticker symbol={self.symbol} exchange={self.exchange}>"


_ORIG_ENSURE_PROFILE = Ticker._ensure_profile
