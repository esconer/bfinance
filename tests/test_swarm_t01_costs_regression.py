"""T-01 regressions: date-keyed versions, intraday stamp duty rate, wheel fixtures.

Three defects in :mod:`bfinance.costs` are pinned here so they cannot return:

* a quote recorded the schedule's floor regime in ``schedule_version`` instead of the regime
  in force on its own trade date, so both sides of 2026-04-01 looked identical;
* a non-delivery (intraday) purchase paid the delivery stamp duty rate, 5x too much;
* the bundled circular fixtures were only findable by walking up to the test tree, so an
  installed wheel had no rates and ``quote()`` raised ``CostScheduleParseError``.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from dataclasses import replace
from datetime import date
from pathlib import Path

from bfinance import costs

FIXTURES = (
    Path(costs.__file__).resolve().parent.parent.parent
    / "tests" / "fixtures" / "nse" / "costs"
)
CRORE = costs.CRORE


def _schedule() -> costs.CostSchedule:
    return costs.schedule_from_circulars(
        (FIXTURES / "NSE_FATAX_73524_stt_rates.txt").read_text(encoding="utf-8"),
        (FIXTURES / "NSE_FA_73061_exchange_charges.txt").read_text(encoding="utf-8"),
    )


def _quote(day: str, buy: str = costs.DELIVERY_BUY,
           sell: str = costs.DELIVERY_SELL, **kw) -> costs.CostQuote:
    return costs.quote(
        buy, sell, trade_date=day, buy_amount=CRORE, schedule=_schedule(), **kw
    )


# ------------------------------------------------------------------ (1) version is date-keyed


def test_version_for_exists_and_is_computed_from_the_day():
    sch = _schedule()
    assert hasattr(sch, "version_for")
    assert sch.version_for(date(2023, 4, 1)) == sch.version


def _segments(version: str) -> tuple[str, str]:
    stt = version.split("/stt=", 1)[1].split("/exch=", 1)[0]
    exch = version.split("/exch=", 1)[1]
    return stt, exch


def test_quotes_on_either_side_of_the_stt_boundary_have_different_versions():
    before = _quote("2026-03-31")
    after = _quote("2026-04-01")
    assert before.schedule_version != after.schedule_version
    assert before.schedule_version == _schedule().version_for(date(2026, 3, 31))
    assert after.schedule_version == _schedule().version_for(date(2026, 4, 1))
    b_stt, b_exch = _segments(before.schedule_version)
    a_stt, a_exch = _segments(after.schedule_version)
    assert b_stt != a_stt and b_exch == a_exch
    assert "@2023-04-01" in b_stt and "@2026-04-01" in a_stt


def test_quotes_on_either_side_of_the_exchange_boundary_have_different_versions():
    before = _quote("2026-02-28")
    after = _quote("2026-03-01")
    assert before.schedule_version != after.schedule_version
    b_stt, b_exch = _segments(before.schedule_version)
    a_stt, a_exch = _segments(after.schedule_version)
    assert b_exch != a_exch and b_stt == a_stt
    assert "@2023-04-01" in b_exch and "@2026-03-01" in a_exch


# ------------------------------------------------------------------ (2) intraday stamp duty


def test_intraday_purchase_pays_the_non_delivery_stamp_rate():
    delivery = _quote("2026-05-01")
    intraday = _quote("2026-05-01", costs.INTRADAY_BUY, costs.INTRADAY_SELL)
    assert delivery.buy.component_rupees(costs.STAMP_DUTY) == 1_500.0  # 0.015%
    assert intraday.buy.component_rupees(costs.STAMP_DUTY) == 300.0    # 0.003%
    assert intraday.sell.component_rupees(costs.STAMP_DUTY) == 0.0     # buy side only
    assert costs.STAMP_DUTY_INTRADAY_PCT == 0.003
    assert costs.STAMP_DUTY_PCT == 0.015
    assert costs.STAMP_DUTY_EFFECTIVE_FROM == date(2020, 7, 1)


def test_schedule_stamp_duty_pct_stays_the_overridable_delivery_rate():
    custom = replace(_schedule(), stamp_duty_pct=0.02)
    delivery = costs.quote(
        costs.DELIVERY_BUY, costs.DELIVERY_SELL, trade_date="2026-05-01",
        buy_amount=CRORE, schedule=custom,
    )
    intraday = costs.quote(
        costs.INTRADAY_BUY, costs.INTRADAY_SELL, trade_date="2026-05-01",
        buy_amount=CRORE, schedule=custom,
    )
    assert delivery.buy.component_rupees(costs.STAMP_DUTY) == 2_000.0
    assert intraday.buy.component_rupees(costs.STAMP_DUTY) == 300.0


def test_intraday_stamp_line_item_records_the_statutory_rate():
    intraday = _quote("2026-05-01", costs.INTRADAY_BUY, costs.INTRADAY_SELL)
    item = next(i for i in intraday.buy.items if i.component == costs.STAMP_DUTY)
    assert item.rate == costs.STAMP_DUTY_INTRADAY_PCT
    assert item.fixture_sourced is False
    assert intraday.buy.stamp_duty_pct == costs.STAMP_DUTY_INTRADAY_PCT


# ------------------------------------------------------------------ (3) wheel-safe fixtures


def test_packaged_fixtures_are_identical_to_the_audit_copies():
    packaged = Path(costs.__file__).resolve().parent / "_data" / "costs"
    for name in (
        "NSE_FATAX_73524_stt_rates.txt",
        "NSE_FA_73061_exchange_charges.txt",
    ):
        assert (packaged / name).read_bytes() == (FIXTURES / name).read_bytes()


def test_bundled_schedule_works_from_an_installed_wheel_layout(tmp_path):
    """Copy only ``bfinance`` into a clean dir: no test tree exists to walk up to."""
    pkg_src = Path(costs.__file__).resolve().parent
    wheel_root = tmp_path / "wheel"
    shutil.copytree(pkg_src, wheel_root / "bfinance")
    assert not list(tmp_path.rglob("tests"))

    code = (
        "import bfinance.costs as c; "
        f"assert str(c.__file__).startswith({str(wheel_root)!r}), c.__file__; "
        "s = c.bundled_schedule(refresh=True); "
        "q = c.quote(c.DELIVERY_BUY, c.DELIVERY_SELL, trade_date='2026-05-01', "
        "buy_amount=c.CRORE, schedule=s); "
        "print(q.round_trip_bps)"
    )
    env = dict(os.environ, PYTHONPATH=str(wheel_root))
    completed = subprocess.run(
        [sys.executable, "-c", code],
        cwd=wheel_root, env=env, capture_output=True, text=True,
    )
    assert completed.returncode == 0, completed.stderr
    assert float(completed.stdout.strip()) > 0.0
