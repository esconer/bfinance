"""
The error vocabulary: one idea, one name, and no name that says the wrong thing.

Offline and hermetic checks for:
- ``ParticipantFlowsUnavailable`` MRO (date refusal, not ``TickerNotFoundError``) and message
- ``CostScheduleParseError`` vs ``CostScheduleCoverageError`` MRO
- ``__all__`` existence, validity, error coverage, and star-import hygiene
"""

from __future__ import annotations

import datetime as _datetime
import importlib
import re
from types import ModuleType
from typing import Any

import pytest

import bfinance.costs as costs
import bfinance.flows as flows
from bfinance.costs import CostScheduleError, CostScheduleParseError
from bfinance.flows import (
    ParticipantAsOfMismatch,
    ParticipantFlowsError,
    ParticipantFlowsUnavailable,
)
from bfinance.utils.exceptions import (
    BFinanceError,
    ParsingError,
    TickerNotFoundError,
    UpstreamServiceError,
)

LEAKY_MODULES = ("bfinance.universe", "bfinance.ownership", "bfinance.nse.macro")
NEW_YEARS_DAY_2026 = "2026-01-01"
SUNDAY_2026_09_27 = "2026-09-27"


def _unavailable(
    *, reason: str = "no_file", day: str = NEW_YEARS_DAY_2026
) -> ParticipantFlowsUnavailable:
    return ParticipantFlowsUnavailable(
        _datetime.date.fromisoformat(day),
        reason,
        f"https://nsearchives.nseindia.com/x_{day}.csv",
    )


def _catchable_as(error: BaseException, cls: type) -> bool:
    return issubclass(type(error), cls)


class TestParticipantFlowsUnavailableIsTypedAsADateRefusal:
    def test_it_is_catchable_as_the_flows_base_it_defines(self) -> None:
        assert _catchable_as(_unavailable(), ParticipantFlowsError)

    def test_it_is_still_catchable_as_the_package_wide_upstream_base(self) -> None:
        assert _catchable_as(_unavailable(), UpstreamServiceError)

    def test_it_is_no_longer_catchable_as_ticker_not_found(self) -> None:
        assert not _catchable_as(_unavailable(), TickerNotFoundError)

    def test_the_two_refusals_the_module_raises_are_told_apart_by_type(self) -> None:
        missing = _unavailable()
        mismatch = ParticipantAsOfMismatch(
            _datetime.date.fromisoformat(NEW_YEARS_DAY_2026),
            _datetime.date.fromisoformat("2025-12-31"),
            "https://nsearchives.nseindia.com/x.csv",
        )
        assert _catchable_as(missing, ParticipantFlowsError)
        assert _catchable_as(mismatch, ParticipantFlowsError)
        assert type(missing) is not type(mismatch)
        assert not _catchable_as(missing, type(mismatch))
        assert not _catchable_as(mismatch, type(missing))

    def test_the_mro_keeps_the_package_base_first_and_the_mixin_second(self) -> None:
        mro = type(_unavailable()).__mro__
        assert mro.index(ParticipantFlowsError) < mro.index(UpstreamServiceError)
        assert mro.index(UpstreamServiceError) < mro.index(BFinanceError)

    def test_nothing_in_the_module_still_claims_a_ticker_not_found_vocabulary(self) -> None:
        assert not hasattr(flows, "TickerNotFoundError")

    def test_the_name_is_unchanged_so_existing_except_clauses_keep_working(self) -> None:
        assert flows.ParticipantFlowsUnavailable.__name__ == "ParticipantFlowsUnavailable"
        assert "ParticipantFlowsUnavailable" in flows.__all__


class TestTheMessageDistinguishesNotPublishedFromUnreachable:
    REACHED = re.compile(r"reached|no document|returned no", re.IGNORECASE)
    NOT_PUBLISHED = re.compile(r"published no|had nothing|no participant file", re.IGNORECASE)
    NOT_A_TRANSPORT_FAILURE = re.compile(
        r"not a transport failure|NOT a transport", re.IGNORECASE
    )
    TRANSPORT_FAILURE_CLASS = UpstreamServiceError

    def _message(self, **kwargs: Any) -> str:
        return str(_unavailable(**kwargs))

    def test_the_message_states_the_exchange_was_reached_and_had_nothing(self) -> None:
        message = self._message()
        assert self.NOT_PUBLISHED.search(message), message
        assert self.REACHED.search(message), message

    def test_the_message_says_a_transport_failure_is_a_different_error(self) -> None:
        message = self._message()
        assert self.NOT_A_TRANSPORT_FAILURE.search(message), message
        assert self.TRANSPORT_FAILURE_CLASS.__name__ in message, message

    def test_the_message_names_the_trading_day_reasons_explicitly(self) -> None:
        message = self._message().lower()
        for cause in ("weekend", "holiday", "before the archive begins"):
            assert cause in message, f"the refusal no longer names {cause!r}: {message}"

    def test_the_message_carries_the_day_the_reason_and_the_url(self) -> None:
        error = _unavailable(day=SUNDAY_2026_09_27, reason="no_file")
        message = str(error)
        assert SUNDAY_2026_09_27 in message
        assert "no_file" in message
        assert error.url in message
        assert error.day.isoformat() == SUNDAY_2026_09_27
        assert error.reason == "no_file"

    def test_a_weekend_read_is_answered_locally_and_names_the_weekend_reason(self) -> None:
        day = _datetime.date.fromisoformat(SUNDAY_2026_09_27)
        assert flows.is_weekend(day) is True
        assert flows.missing_day_reason(day) == "weekend"
        error = _unavailable(day=SUNDAY_2026_09_27, reason=flows.missing_day_reason(day))
        assert "weekend" in str(error)
        assert self.NOT_PUBLISHED.search(str(error))

    def test_a_weekday_is_not_prejudged_as_a_missing_day(self) -> None:
        day = _datetime.date.fromisoformat(NEW_YEARS_DAY_2026)
        assert flows.missing_day_reason(day) is None
        assert flows.is_weekend(day) is False


class TestCostScheduleParseErrorIsCatchableAsTheSiblingItsDocstringNames:
    def test_it_is_catchable_as_parsing_error(self) -> None:
        assert _catchable_as(CostScheduleParseError("x"), ParsingError)

    def test_it_is_still_catchable_as_the_module_base(self) -> None:
        assert _catchable_as(CostScheduleParseError("x"), CostScheduleError)

    def test_it_is_catchable_as_the_package_root(self) -> None:
        assert _catchable_as(CostScheduleParseError("x"), BFinanceError)

    def test_it_is_not_catchable_as_upstream_service_error(self) -> None:
        assert not _catchable_as(CostScheduleParseError("x"), UpstreamServiceError)

    def test_the_coverage_sibling_is_still_not_a_parse_error(self) -> None:
        coverage = costs.CostScheduleCoverageError("x")
        assert not _catchable_as(coverage, ParsingError)
        assert _catchable_as(coverage, CostScheduleError)
        assert _catchable_as(CostScheduleParseError("x"), ParsingError)

    def test_the_module_base_is_still_itself_a_bfinance_error(self) -> None:
        assert _catchable_as(CostScheduleError("x"), BFinanceError)

    def test_the_mixin_sits_after_the_module_base(self) -> None:
        mro = CostScheduleParseError.__mro__
        assert mro.index(CostScheduleError) < mro.index(ParsingError)
        assert mro.index(ParsingError) < mro.index(BFinanceError)


class TestEachOfTheThreeDeclaresAllAndItExcludesEveryImportedName:
    @pytest.mark.parametrize("module_name", LEAKY_MODULES)
    def test_the_module_now_declares_all(self, module_name: str) -> None:
        module = importlib.import_module(module_name)
        assert hasattr(module, "__all__"), f"{module_name} still declares no __all__"
        assert isinstance(module.__all__, list)
        assert len(module.__all__) > 0

    @pytest.mark.parametrize("module_name", LEAKY_MODULES)
    def test_no_name_in_all_resolves_to_a_module_object(self, module_name: str) -> None:
        module = importlib.import_module(module_name)
        leaked = {
            name: getattr(module, name)
            for name in module.__all__
            if isinstance(getattr(module, name), ModuleType)
        }
        assert leaked == {}, f"{module_name}.__all__ exports module objects: {sorted(leaked)}"

    @pytest.mark.parametrize("module_name", LEAKY_MODULES)
    def test_every_name_in_all_actually_exists(self, module_name: str) -> None:
        module = importlib.import_module(module_name)
        missing = [name for name in module.__all__ if not hasattr(module, name)]
        assert missing == [], f"{module_name}.__all__ names {missing}, which do not exist"

    @pytest.mark.parametrize("module_name", LEAKY_MODULES)
    def test_all_has_no_duplicates(self, module_name: str) -> None:
        module = importlib.import_module(module_name)
        assert len(module.__all__) == len(set(module.__all__)), (
            f"{module_name}.__all__ repeats a name"
        )

    @pytest.mark.parametrize("module_name", LEAKY_MODULES)
    def test_the_errors_a_module_defines_are_in_its_all(self, module_name: str) -> None:
        module = importlib.import_module(module_name)
        for name, value in vars(module).items():
            if (
                isinstance(value, type)
                and issubclass(value, BaseException)
                and value.__module__ == module.__name__
            ):
                assert name in module.__all__, (
                    f"{module_name} defines {name} but does not list it in __all__"
                )

    def test_star_import_into_a_fresh_namespace_binds_no_module(self) -> None:
        namespace: dict[str, Any] = {}
        exec("from bfinance.universe import *", namespace)  # noqa: S102
        exec("from bfinance.ownership import *", namespace)  # noqa: S102
        exec("from bfinance.nse.macro import *", namespace)  # noqa: S102
        bound_modules = {
            name: value
            for name, value in namespace.items()
            if isinstance(value, ModuleType)
        }
        assert bound_modules == {}, f"star import bound modules: {sorted(bound_modules)}"
        assert "pd" not in namespace
        assert "httpx" not in namespace
        assert "json" not in namespace
        assert "OwnershipClient" in namespace
        assert "MacroClient" in namespace
        assert "CATALOGUE" in namespace
