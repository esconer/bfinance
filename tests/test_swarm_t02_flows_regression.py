"""Focused regressions for T-02 (bugs B3a/B3b/B3c) in :mod:`bfinance.flows`.

Each test pins a before/after behaviour that was reproduced live before the fix:

* a Python ``list`` passed to :func:`parse_amfi_monthly_index` raised ``UnboundLocalError``;
* :meth:`MutualFundClient.monthly_index` with no ``url`` fetched a prose-laden, unroutable URL;
* :func:`_tidy_from_frame` raised ``ValueError`` on a NaN publisher total cell.
"""

from __future__ import annotations

from datetime import date

import pandas as pd
import pytest

from bfinance import flows


def _bucket(month: int, *, excel_url: str | None = "https://example.test/x.xlsx") -> dict:
    return {
        "Year": "2026",
        "Pages": [
            {
                "Title": f"Monthly report {month}/2026",
                "month": month,
                "year": 2026,
                "excel_url": excel_url,
                "pdf_url": "https://example.test/x.pdf",
                "financial_year": "2026-27",
            }
        ],
    }


# ---------------------------------------------------------------- bug B3a: list payload


def test_parse_amfi_monthly_index_accepts_a_list():
    """A documented-supported list payload must parse, not raise UnboundLocalError."""
    payload = [_bucket(8), _bucket(9, excel_url=None)]

    frame = flows.parse_amfi_monthly_index(payload)

    assert len(frame) == 2
    assert list(frame["HasWorkbook"]) == [True, False]
    assert frame.index.name == "Month"
    assert frame.attrs["bfinance_month_count"] == 2
    assert frame.attrs["bfinance_months_with_workbook"] == 1


def test_parse_amfi_monthly_index_list_equivalent_to_json_string():
    """The list path must produce the same frame as the equivalent JSON string path."""
    import json

    buckets = [_bucket(8), _bucket(9, excel_url=None)]
    from_list = flows.parse_amfi_monthly_index(buckets)
    from_str = flows.parse_amfi_monthly_index(json.dumps(buckets))

    pd.testing.assert_frame_equal(from_list, from_str)
    assert from_list.attrs == from_str.attrs


# ---------------------------------------------------------------- bug B3b: default URL


def test_monthly_index_requires_url():
    """No url -> clear ValueError; no transport call is made with a prose URL."""
    calls: list[str] = []

    def transport(url: str) -> flows.HttpResult:
        calls.append(url)
        return flows.HttpResult(url=url, status=200, content=b"[]")

    client = flows.MutualFundClient(transport=transport)

    with pytest.raises(ValueError, match="url is required"):
        client.monthly_index(url="   ")

    assert calls == []
    client.monthly_index()
    assert calls == [flows.AMFI_MONTHLY_INDEX_URL]


def test_monthly_index_uses_supplied_url_verbatim():
    """A supplied url is fetched and recorded as-is, with no rewriting."""
    seen: list[str] = []
    target = "https://example.test/rsc/flight?slug=monthlyData"

    def transport(url: str) -> flows.HttpResult:
        seen.append(url)
        return flows.HttpResult(url=url, status=200, content=b"[]")

    client = flows.MutualFundClient(transport=transport)
    frame = client.monthly_index(url=target)

    assert seen == [target]
    assert frame.attrs["bfinance_source_url"] == target


# ---------------------------------------------------------------- bug B3c: NaN total


def test_tidy_from_frame_skips_nan_total_cell():
    """A NaN in a publisher total cell is skipped, not int()-cast."""
    frame = pd.DataFrame(
        {
            "Client Type": ["Client", "TOTAL"],
            "Future Index Long": ["10", "20"],
            "Total Long Contracts": ["10", float("nan")],
        }
    )

    tidy, measured = flows._tidy_from_frame(
        frame, "Client Type", "oi", date(2026, 9, 25), "https://example.test"
    )

    assert measured["bfinance_market_totals"] == {}
    assert not tidy.empty
    assert list(tidy["Participant"].unique()) == ["Client"]


def test_tidy_from_frame_keeps_other_total_when_one_side_is_nan():
    """Skipping the NaN side must not discard a valid total on the opposite side."""
    frame = pd.DataFrame(
        {
            "Client Type": ["Client", "TOTAL"],
            "Future Index Long": ["10", "20"],
            "Future Index Short": ["5", "8"],
            "Total Long Contracts": ["10", float("nan")],
            "Total Short Contracts": ["5", "8"],
        }
    )

    _tidy, measured = flows._tidy_from_frame(
        frame, "Client Type", "oi", date(2026, 9, 25), "https://example.test"
    )

    assert measured["bfinance_market_totals"] == {"Short": 8}
    assert "Long" not in measured["bfinance_total_reconciliation_residual"]
