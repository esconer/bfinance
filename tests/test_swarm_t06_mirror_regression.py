"""
T-06 / B7: unseeded-year trading days must not vanish from the resume list.

``Mirror._is_trading_day`` returns three values: False for a known non-trading day
(a weekend or a seeded holiday), True for a known trading day, and None for a
weekday in a year the seeded calendar does not cover. None means "unknown, but
allowed" -- the same convention :attr:`MirrorCoverage.missing_trading_days` already
uses with ``is_trading_day is not False``.

The bug was that ``missing_trading_days_in_range`` used the bare truth value, so
None was treated like False and every prior year was silently skipped. For a
backfill resumed with a one-year calendar that made the whole earlier span look
already complete. These tests pin the polarity and the downstream consequence.
"""
from __future__ import annotations

import datetime as dt

import pandas as pd
import pytest

from bfinance.mirror import Mirror, holidays_from_calendar


def _market_frame(day: str) -> pd.DataFrame:
    """A whole-market frame shaped as bhavcopy_range returns one (one symbol is enough)."""
    index = pd.MultiIndex.from_arrays(
        [pd.DatetimeIndex([day]), pd.Index(["RELIANCE"], dtype=object, name="Symbol")],
        names=["Date", "Symbol"],
    )
    frame = pd.DataFrame([(1.0, 2.0, 0.5, 1.5, 100)],
                         columns=["Open", "High", "Low", "Close", "Volume"], index=index)
    frame["Volume"] = frame["Volume"].astype("int64")
    return frame


@pytest.fixture()
def mirror(tmp_path) -> Mirror:
    m = Mirror(tmp_path / "mirror.db")
    # One holiday is enough to seed a calendar covering ONLY 2026.
    m.seed_calendar({"CM": [{"tradingDate": "26-Jan-2026"}]})
    yield m
    m.close()


def _weekdays(start: str, end: str):
    """Every weekday in the inclusive range (unseeded years have no holiday knowledge)."""
    out = []
    day = dt.date.fromisoformat(start)
    last = dt.date.fromisoformat(end)
    today = dt.date.today().isoformat()
    while day <= last:
        if day.weekday() < 5 and day.isoformat() != today:
            out.append(day.isoformat())
        day += dt.timedelta(days=1)
    return out


class TestUnseededYearResumeList:
    def test_prior_year_weekdays_are_reported_as_unknown_but_allowed(self, mirror):
        """The exact regression: a range before the seeded year used to return []."""
        got = mirror.missing_trading_days_in_range("2024-01-01", "2024-01-07")
        assert got == _weekdays("2024-01-01", "2024-01-07")
        assert got, "a one-year calendar must not make an earlier year look complete"

    def test_unseeded_weekends_are_still_excluded(self, mirror):
        """None is only for weekdays; weekends are knowable as False with no calendar."""
        # 2024-01-06/07 are Sat/Sun; a 2024 week containing them.
        got = mirror.missing_trading_days_in_range("2024-01-01", "2024-01-31")
        assert "2024-01-06" not in got and "2024-01-07" not in got
        assert all(dt.date.fromisoformat(d).weekday() < 5 for d in got)

    def test_held_prior_year_days_are_not_reported(self, mirror):
        """A day already in mirror_days is never re-requested, even when unseeded."""
        mirror.put_day("2024-01-02", _market_frame("2024-01-02"), "legacy", "prior")
        got = mirror.missing_trading_days_in_range("2024-01-01", "2024-01-03")
        assert "2024-01-02" not in got
        assert "2024-01-01" in got and "2024-01-03" in got

    def test_seeded_year_semantics_are_unchanged(self, mirror):
        """True days included, known holiday and weekend excluded, after the fix."""
        got = mirror.missing_trading_days_in_range("2026-01-24", "2026-01-27")
        assert "2026-01-26" not in got, "a seeded holiday is False and stays excluded"
        assert "2026-01-25" not in got, "a Sunday is False and stays excluded"
        assert "2026-01-27" in got, "a seeded-year weekday is True and stays included"

    def test_two_seeded_years_still_report_their_own_holidays(self, tmp_path):
        """A calendar spanning two years keeps per-year False days; the fix only adds None."""
        m = Mirror(tmp_path / "two.db")
        payload = {"CM": [{"tradingDate": "26-Jan-2026"},
                          {"tradingDate": "26-Jan-2024"}]}
        assert holidays_from_calendar(payload["CM"]) == ["2024-01-26", "2026-01-26"]
        m.seed_calendar(payload)
        got = m.missing_trading_days_in_range("2024-01-24", "2024-01-29")
        assert "2024-01-26" not in got, "a seeded holiday in the earlier year is False"
        assert "2024-01-27" not in got and "2024-01-28" not in got  # weekend
        assert "2024-01-29" in got
        m.close()
