"""
AI Context Engine: Formats and serializes 100% of bfinance corporate data into
token-optimized, highly structured Markdown, JSON, and text representations for LLMs.
"""

# ``json`` and ``Literal`` were imported here and used by neither this module's markdown
# nor ``build_json_context`` (which returns a dict; the serialisation lives in
# ``bfinance.ai.tools``). Dropped as dead imports -- they were already failing
# ``ruff check --select E9,F`` before this change.
from typing import Any, Dict, List, Optional, Set
import datetime
import math
import numbers
import numpy as np
import pandas as pd

from bfinance.models.company import CompanyProfile

#: Label used for every missing cell. Screener values are deliberately optional
#: (``parse_indian_number`` returns None for junk/blank source text), so "missing"
#: is real information an LLM must be able to tell apart from a number.
MISSING_CELL = "N/A"

#: tabulate's default float format ("g") switches to scientific notation at 1e6, so
#: a value like 1,123,060 Cr reaches the model as "1.12306e+06" — easy to misread by
#: three orders of magnitude in a table headed "in Rs Cr". Columns reaching this
#: magnitude are rendered fixed-point with thousands separators instead.
LARGE_VALUE_FLOOR = 1000

#: Decimals kept for the small values that share a column with a large one (EPS,
#: OPM %, ROCE %). Anything above this only adds ".00" noise to Rs Cr figures.
_MAX_SHARED_DECIMALS = 2


# GFM tables are *leaf* blocks: a renderer only starts one when the table is its own
# block, so a table glued directly onto the "##" heading above it stops being a table.
# python-markdown's ``tables`` extension states the rule outright -- "tables must be
# separated from surrounding text by blank lines" -- and renders the glued form as a
# paragraph of literal pipe characters. So the blank line is a *precondition* of the
# table being a table, not decoration, and it is the one part of this that can be
# guaranteed and tested offline (no Markdown parser needed to assert a blank line).
def _add_table(lines: List[str], table: str) -> None:
    """Append one rendered table as its own block, preceded by a blank line.

    Every table in the dossier must go through here. Appending a table directly to
    ``lines`` is the defect this guards: it leaves no blank line between the table and
    whatever precedes it, and the block is then absorbed instead of parsed.
    """
    lines.append("")
    lines.append(table)


def _display_frame(df: Any) -> pd.DataFrame:
    """Return an object-dtype copy whose missing cells are real ``None``.

    pandas stores a missing statement value as float ``NaN``. tabulate's
    ``missingval`` only substitutes for ``None``: a float ``NaN`` is formatted with
    the column's float format and prints the bare token ``nan`` inside a numeric
    column, where an LLM can read it as a value. Coercing first is what makes the
    ``missingval`` label take effect.
    """
    return df.astype(object).where(pd.notna(df), None)


def _column_floatfmts(df: pd.DataFrame, show_index: bool) -> list[str]:
    """Per-column float formats, positionally aligned with tabulate's columns.

    A list is required (tabulate has one format per column, not per cell). Columns
    with no large value keep tabulate's default "g" so ratios keep their native
    precision; a column that also holds Rs Cr magnitudes is rendered fixed-point.
    The first entry is the row-label column whenever the index is shown.
    """
    fmts = [""] if show_index else []
    for pos in range(df.shape[1]):
        values = [
            float(v)
            for v in df.iloc[:, pos]
            if isinstance(v, numbers.Real) and not isinstance(v, bool) and math.isfinite(float(v))
        ]
        if not any(abs(v) >= LARGE_VALUE_FLOOR for v in values):
            fmts.append("g")
            continue
        decimals = 0 if all(float(v).is_integer() for v in values) else _MAX_SHARED_DECIMALS
        fmts.append(f",.{decimals}f")
    return fmts


def _safe_markdown(df: Any, **kwargs: Any) -> str:
    """Render DataFrame as markdown, falling back to plain text if tabulate is missing."""
    show_index = bool(kwargs.get("index", True))
    try:
        display = _display_frame(df)
        return display.to_markdown(
            missingval=MISSING_CELL,
            floatfmt=_column_floatfmts(display, show_index),
            **kwargs,
        )
    except ImportError:
        try:
            text = _display_frame(df).fillna(MISSING_CELL).to_string(index=show_index)
        except Exception:
            text = str(df)
        return f"```\n{text}\n```"


def _sanitize_json(obj: Any) -> Any:
    """Recursively convert NaN/Inf/NaT/NA/Timestamp/date/numpy scalars to strict JSON-safe types."""
    if obj is None or obj is pd.NaT or obj is pd.NA:
        return None
    if isinstance(obj, dict):
        return {k: _sanitize_json(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple)):
        return [_sanitize_json(v) for v in obj]
    if isinstance(obj, (bool, np.bool_)):
        return bool(obj)
    if isinstance(obj, float):
        return obj if math.isfinite(obj) else None
    if isinstance(obj, np.floating):
        val = float(obj)
        return val if math.isfinite(val) else None
    if isinstance(obj, np.integer):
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


class AIContextBuilder:
    """
    Constructs comprehensive AI-ready context dossiers from CompanyProfile.
    Supports token-efficient Markdown, JSON Schema, and plain dense text.
    """

    @classmethod
    def build_markdown_context(
        cls,
        profile: CompanyProfile,
        include_sections: Optional[Set[str]] = None,
        max_quarters: int = 8,
        max_years: int = 7,
        max_concalls: int = 5,
    ) -> str:
        """
        Generate dense, professional Markdown formatted financial context for LLMs.
        """
        all_sections = {
            "metadata", "valuation", "income_stmt", "quarters",
            "balance_sheet", "cash_flow", "shareholding", "ratios",
            "cagrs", "analysis", "concalls", "peers", "documents"
        }
        if include_sections is not None:
            unknown = set(include_sections) - all_sections
            if unknown:
                raise ValueError(f"Unknown sections {sorted(unknown)}; valid: {sorted(all_sections)}")
        active = include_sections or all_sections

        lines: List[str] = []
        r = profile.ratios

        # 1. Metadata
        if "metadata" in active:
            lines.append(f"# FINANCIAL DOSSIER: {profile.name} (NSE: {profile.nse_symbol or profile.symbol} | BSE: {profile.bse_code or 'N/A'})")
            lines.append(f"**Sector**: {profile.sector or 'N/A'} | **Industry**: {profile.industry or 'N/A'} | **Sub-Industry**: {profile.sub_industry or 'N/A'}")
            if profile.indices:
                lines.append(f"**Index Memberships**: {', '.join(profile.indices[:6])}")
            if profile.about:
                lines.append(f"\n### Business Description\n{profile.about}")

        # 2. Key Valuation & Financial Ratios
        if "valuation" in active:
            lines.append("\n## Current Valuation & Quality Metrics")
            lines.append(f"- **Current Market Price (CMP)**: ₹{r.current_price:,.2f}" if r.current_price is not None else "- **CMP**: N/A")
            lines.append(f"- **Market Capitalization**: ₹{r.market_cap:,.2f} Cr" if r.market_cap is not None else "- **Market Cap**: N/A")
            # A metric the screener did not return is *absent*, not a blank line. These
            # four used to append "" as their else-branch and relied on a blanket
            # blank-stripping filter downstream to erase the hole; the filter is gone
            # (it also erased the blank line every table needs), so they are now guards.
            if r.low_52w is not None and r.high_52w is not None:
                lines.append(f"- **52-Week Range**: ₹{r.low_52w:,.2f} - ₹{r.high_52w:,.2f}")
            pe_bv_parts = []
            if r.stock_pe is not None:
                pe_bv_parts.append(f"**Stock P/E**: {r.stock_pe:.2f}x")
            if r.book_value is not None:
                pe_bv_parts.append(f"**Book Value**: ₹{r.book_value:,.2f}")
            if pe_bv_parts:
                lines.append("- " + " | ".join(pe_bv_parts))
            roce_roe_parts = []
            if r.roce is not None:
                roce_roe_parts.append(f"**ROCE**: {r.roce:.2f}%")
            if r.roe is not None:
                roce_roe_parts.append(f"**ROE**: {r.roe:.2f}%")
            if roce_roe_parts:
                lines.append("- " + " | ".join(roce_roe_parts))
            face_str = f"₹{r.face_value}" if r.face_value is not None else "N/A"
            if r.dividend_yield is not None:
                lines.append(f"- **Dividend Yield**: {r.dividend_yield:.2f}% | **Face Value**: {face_str}")
            if r.debt_to_equity is not None:
                lines.append(f"- **Debt to Equity**: {r.debt_to_equity:.2f}")

        # 3. Annual Income Statement
        if "income_stmt" in active and not profile.profit_loss.empty:
            lines.append(f"\n## Annual Income Statement (Last {max_years} Years in ₹ Cr)")
            df_pnl = profile.profit_loss.to_dataframe(orient="columns")
            if not df_pnl.empty:
                cols = list(df_pnl.columns)[-max_years:]
                _add_table(lines, _safe_markdown(df_pnl[cols]))

        # 4. Quarterly Results
        if "quarters" in active and not profile.quarters.empty:
            lines.append(f"\n## Quarterly Financial Results (Last {max_quarters} Quarters in ₹ Cr)")
            df_q = profile.quarters.to_dataframe(orient="columns")
            if not df_q.empty:
                cols = list(df_q.columns)[-max_quarters:]
                _add_table(lines, _safe_markdown(df_q[cols]))

        # 5. Balance Sheet
        if "balance_sheet" in active and not profile.balance_sheet.empty:
            lines.append(f"\n## Annual Balance Sheet (Last {max_years} Years in ₹ Cr)")
            df_bs = profile.balance_sheet.to_dataframe(orient="columns")
            if not df_bs.empty:
                cols = list(df_bs.columns)[-max_years:]
                _add_table(lines, _safe_markdown(df_bs[cols]))

        # 6. Cash Flow Statement
        if "cash_flow" in active and not profile.cash_flow.empty:
            lines.append(f"\n## Cash Flow Statement (Last {max_years} Years in ₹ Cr)")
            df_cf = profile.cash_flow.to_dataframe(orient="columns")
            if not df_cf.empty:
                cols = list(df_cf.columns)[-max_years:]
                _add_table(lines, _safe_markdown(df_cf[cols]))

        # 7. Shareholding Pattern Trends
        if "shareholding" in active:
            df_sh = profile.shareholding.to_dataframe(orient="columns")
            df_shy = profile.shareholding_yearly.to_dataframe(orient="columns")
            if not df_sh.empty or not df_shy.empty:
                lines.append("\n## Institutional Shareholding Distribution (%)")
                if not df_sh.empty:
                    lines.append("### Quarterly Trend (Recent Quarters)")
                    _add_table(lines, _safe_markdown(df_sh.iloc[:, -6:]))
                if not df_shy.empty:
                    lines.append("\n### 10-Year Annual Trend")
                    _add_table(lines, _safe_markdown(df_shy.iloc[:, -max_years:]))

        # 8. Operating Ratios History
        if "ratios" in active and not profile.ratios_history.empty:
            lines.append("\n## Historical Operating Ratios & Efficiency Metrics")
            df_rh = profile.ratios_history.to_dataframe(orient="columns")
            if not df_rh.empty:
                _add_table(lines, _safe_markdown(df_rh.iloc[:, -max_years:]))

        # 9. Compounded CAGRs
        if "cagrs" in active and profile.cagrs:
            lines.append("\n## Compounded Annual Growth Rates (CAGR %)")
            for k, v in profile.cagrs.items():
                # Screener writes the period label with its own trailing colon
                # ("10 Years:"), so appending the usual ": " separator produced
                # "10 Years:: 15%". Trim the label's colon instead of the separator.
                vals = " | ".join(
                    f"{str(time_k).rstrip(':')}: {val}" for time_k, val in v.items()
                )
                lines.append(f"- **{k}**: {vals}")

        # 10. Qualitative Insights (Pros & Cons)
        if "analysis" in active and (profile.analysis.pros or profile.analysis.cons):
            lines.append("\n## Qualitative Analysis (Pros & Cons)")
            if profile.analysis.pros:
                lines.append("### Key Strengths (Pros)")
                for p in profile.analysis.pros:
                    lines.append(f"- [PRO] {p}")
            if profile.analysis.cons:
                lines.append("### Key Risks & Concerns (Cons)")
                for c in profile.analysis.cons:
                    lines.append(f"- [CON] {c}")

        # 11. Earnings Conference Calls
        if "concalls" in active and profile.concalls:
            lines.append(f"\n## Recent Conference Calls & Transcripts (Latest {max_concalls})")
            def _f(obj: Any, key: str, default: Any = None) -> Any:
                return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)

            for call in profile.concalls[:max_concalls]:
                audio_url = _f(call, "audio_url")
                transcript_url = _f(call, "transcript_url")
                audio_tag = f" | [Audio MP3]({audio_url})" if audio_url else ""
                transcript_tag = f" | [PDF Transcript]({transcript_url})" if transcript_url else ""
                lines.append(f"- **{_f(call, 'date', '')}**: {_f(call, 'title', '')}{transcript_tag}{audio_tag}")

        # 12. Peer Benchmarking
        if "peers" in active and profile.peers:
            lines.append("\n## Industry Peer Comparison Matrix")
            df_peers = profile.peers_dataframe()
            if not df_peers.empty:
                peer_cols = [c for c in ["rank", "name", "cmp", "pe", "market_cap_cr", "roce", "dividend_yield"] if c in df_peers.columns]
                _add_table(lines, _safe_markdown(df_peers[peer_cols].head(8), index=False))

        # 13. Corporate Documents & Filings
        if "documents" in active and (
            profile.annual_reports or profile.credit_ratings or profile.announcements
        ):
            def _doc_f(obj: Any, key: str, default: Any = None) -> Any:
                return obj.get(key, default) if isinstance(obj, dict) else getattr(obj, key, default)

            lines.append("\n## Corporate Filings & Documents")
            if profile.annual_reports:
                lines.append("### Annual Reports")
                for doc in profile.annual_reports[:max_years]:
                    yr_val = _doc_f(doc, "year")
                    yr = f" ({yr_val})" if yr_val else ""
                    lines.append(f"- **{_doc_f(doc, 'title', 'Annual Report')}**{yr}: {_doc_f(doc, 'url', '')}")
            if profile.credit_ratings:
                lines.append("### Credit Ratings")
                for doc in profile.credit_ratings[:5]:
                    dt_val = _doc_f(doc, "date")
                    dt = f" ({dt_val})" if dt_val else ""
                    lines.append(f"- **{_doc_f(doc, 'title', 'Credit Rating')}**{dt}: {_doc_f(doc, 'url', '')}")
            if profile.announcements:
                lines.append("### Recent Corporate Announcements")
                for doc in profile.announcements[:5]:
                    dt_val = _doc_f(doc, "date")
                    dt = f" ({dt_val})" if dt_val else ""
                    lines.append(f"- **{_doc_f(doc, 'title', 'Announcement')}**{dt}: {_doc_f(doc, 'url', '')}")

        # Deliberately NOT filtered. The old line was
        #     "\n".join([line for line in lines if line.strip() != ""])
        # which stripped every blank line, including the one _add_table puts before each
        # table -- so all 7 tables in a full dossier were emitted glued to their own
        # "##" heading. The blank lines that *are* wanted (the ones inside the
        # f"\n## Heading" section strings, and the ones _add_table inserts) are already
        # in `lines` as real entries, so joining unfiltered is correct. Metrics that
        # were missing are simply never appended, so no holes are introduced.
        return "\n".join(lines)

    @classmethod
    def build_json_context(cls, profile: CompanyProfile) -> Dict[str, Any]:
        """
        Generate structured nested JSON dictionary format for tool outputs and function calls.
        """
        r = profile.ratios
        data: Dict[str, Any] = {
            "symbol": profile.symbol,
            "company_name": profile.name,
            "bse_code": profile.bse_code,
            "nse_symbol": profile.nse_symbol,
            "sector": profile.sector,
            "industry": profile.industry,
            "sub_industry": profile.sub_industry,
            "indices": profile.indices,
            "about": profile.about,
            "valuation": {
                "current_price": r.current_price,
                "market_cap_cr": r.market_cap,
                "high_52w": r.high_52w,
                "low_52w": r.low_52w,
                "pe_ratio": r.stock_pe,
                "book_value": r.book_value,
                "dividend_yield_pct": r.dividend_yield,
                "roce_pct": r.roce,
                "roe_pct": r.roe,
                "face_value": r.face_value,
                "debt_to_equity": r.debt_to_equity,
                "peg_ratio": r.peg_ratio,
            },
            "cagrs": profile.cagrs,
            "pros_and_cons": {
                "pros": profile.analysis.pros,
                "cons": profile.analysis.cons,
            },
        }
        # Each statement below ships positional value lists (``rows``) and nothing
        # else: the period of a number, the number of periods, and their order are
        # all unrecoverable, so a consumer cannot tell which year a figure belongs
        # to (the markdown sibling does show column headers).
        #
        # ``<key>_periods`` is purely ADDITIVE: ``annual_pnl`` and friends keep
        # their exact current names and shape (Dict[metric, List[Optional[float]]]),
        # and ``<key>_periods[i]`` is the period of ``<key>[metric][i]``. Nothing is
        # renamed, moved or restructured, so existing consumers keep working.
        for key, statement in (
            ("annual_pnl", profile.profit_loss),
            ("quarterly_pnl", profile.quarters),
            ("balance_sheet", profile.balance_sheet),
            ("cash_flow", profile.cash_flow),
            ("ratios_history", profile.ratios_history),
            ("shareholding_quarterly", profile.shareholding),
            ("shareholding_yearly", profile.shareholding_yearly),
        ):
            data[key] = statement.rows
            data[f"{key}_periods"] = statement.headers
        data["concalls"] = [
            c.model_dump() if hasattr(c, "model_dump") else dict(c)
            for c in profile.concalls[:10]
        ]
        data["peers"] = [
            p.model_dump() if hasattr(p, "model_dump") else dict(p)
            for p in profile.peers[:8]
        ]
        return _sanitize_json(data)
