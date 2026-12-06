"""``bfinance.exceptions``: yfinance exception aliases and stubs."""

from __future__ import annotations

import importlib
import inspect
import subprocess
import sys
import textwrap
from types import ModuleType

import pytest

from bfinance.exceptions import (
    YFDataException,
    YFException,
    YFInvalidPeriodError,
    YFNotImplementedError,
    YFPricesMissingError,
    YFRateLimitError,
    YFTickerMissingError,
    YFTzMissingError,
)
from bfinance.utils.exceptions import (
    BFinanceError,
    RateLimitExceededError,
    TickerNotFoundError,
    UpstreamServiceError,
)

MODULE = "bfinance.exceptions"

ALIASES = (
    ("YFException", BFinanceError),
    ("YFTickerMissingError", TickerNotFoundError),
    ("YFDataException", UpstreamServiceError),
    ("YFRateLimitError", RateLimitExceededError),
)

STUBS = (
    "YFTzMissingError",
    "YFPricesMissingError",
    "YFInvalidPeriodError",
    "YFNotImplementedError",
)

THE_EIGHT = tuple(name for name, _ in ALIASES) + STUBS


def run_probe(program: str) -> str:
    result = subprocess.run(
        [sys.executable, "-c", textwrap.dedent(program)],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, f"stdout={result.stdout}\nstderr={result.stderr}"
    return result.stdout.strip()


class TestTheEightNamesAreRealClasses:
    def test_every_name_in_all_resolves_to_a_class(self) -> None:
        module = importlib.import_module(MODULE)
        resolved = {name: getattr(module, name) for name in THE_EIGHT}
        assert all(inspect.isclass(value) for value in resolved.values())

    def test_every_name_is_catchable_as_bfinance_error(self) -> None:
        module = importlib.import_module(MODULE)
        for name in THE_EIGHT:
            cls = getattr(module, name)
            try:
                raise cls(f"probe: {name}")
            except BFinanceError as caught:
                assert type(caught) is cls

    def test_all_is_exactly_the_eight_names_with_no_duplicates(self) -> None:
        module = importlib.import_module(MODULE)
        assert isinstance(module.__all__, list)
        assert sorted(module.__all__) == sorted(THE_EIGHT)
        assert len(module.__all__) == len(set(module.__all__))
        assert [name for name in module.__all__ if not hasattr(module, name)] == []

    def test_all_binds_no_module_object(self) -> None:
        module = importlib.import_module(MODULE)
        leaked = sorted(
            name for name in module.__all__ if isinstance(getattr(module, name), ModuleType)
        )
        assert leaked == []


class TestTheFourAliasesAreTheClassesBfinanceActuallyRaises:
    @pytest.mark.parametrize("alias_name,target", ALIASES)
    def test_the_alias_is_the_same_object_not_a_subclass(self, alias_name: str, target: type) -> None:
        module = importlib.import_module(MODULE)
        assert getattr(module, alias_name) is target

    @pytest.mark.parametrize("alias_name,target", ALIASES)
    def test_the_alias_keeps_the_defining_module(self, alias_name: str, target: type) -> None:
        module = importlib.import_module(MODULE)
        alias = getattr(module, alias_name)
        assert alias.__module__ == target.__module__ != MODULE

    def test_a_ported_except_clause_catches_a_real_bfinance_raise(self) -> None:
        with pytest.raises(YFRateLimitError):
            raise RateLimitExceededError("HTTP 429 from screener.in")

    def test_an_alias_of_a_subclass_still_sits_under_the_root(self) -> None:
        assert RateLimitExceededError.__bases__ == (UpstreamServiceError,)
        assert issubclass(RateLimitExceededError, BFinanceError)
        assert YFRateLimitError is RateLimitExceededError


class TestTheFourStubsAreDistinctClassesThatFireForNothing:
    @pytest.mark.parametrize("stub_name", STUBS)
    def test_the_stub_is_defined_in_this_module(self, stub_name: str) -> None:
        module = importlib.import_module(MODULE)
        assert getattr(module, stub_name).__module__ == MODULE

    @pytest.mark.parametrize("stub_name", STUBS)
    def test_no_stub_derives_directly_from_exception(self, stub_name: str) -> None:
        module = importlib.import_module(MODULE)
        cls = getattr(module, stub_name)
        assert cls.__bases__ != (Exception,)
        assert issubclass(cls, BFinanceError)

    @pytest.mark.parametrize("stub_name", STUBS)
    def test_the_stub_is_not_the_alias_of_the_same_idea(self, stub_name: str) -> None:
        module = importlib.import_module(MODULE)
        stub = getattr(module, stub_name)
        aliased_objects = {target for _, target in ALIASES}
        assert stub not in aliased_objects

    @pytest.mark.parametrize("stub_name", STUBS)
    def test_the_stub_is_raisable_and_carries_its_message(self, stub_name: str) -> None:
        module = importlib.import_module(MODULE)
        stub = getattr(module, stub_name)
        with pytest.raises(stub, match="no prices"):
            raise stub("no prices")

    def test_the_module_has_no_dunder_getattr_trap(self) -> None:
        module = importlib.import_module(MODULE)
        assert not hasattr(module, "__getattr__")


class TestTheNotImplementedStubKeepsTheRootAndTheBuiltin:
    def test_it_is_under_the_root_and_under_the_builtin(self) -> None:
        assert YFNotImplementedError.__bases__ == (BFinanceError, NotImplementedError)
        assert issubclass(YFNotImplementedError, BFinanceError)
        assert issubclass(YFNotImplementedError, NotImplementedError)
        assert issubclass(YFNotImplementedError, RuntimeError)
        assert issubclass(YFNotImplementedError, YFException)


class TestTheAliasModuleIsNotOnEveryCallersImportPath:
    def test_import_bfinance_does_not_load_it(self) -> None:
        assert (
            run_probe(
                """
                import sys
                import bfinance
                print("bfinance.exceptions" in sys.modules)
                """
            )
            == "False"
        )
