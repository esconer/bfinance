"""
Pytest test fixtures and configuration for bfinance test suite.
"""

import asyncio
import os
import re
import sqlite3
from functools import cache
from pathlib import Path

import pandas as pd
import pytest

import bfinance
from bfinance.cache.sqlite_cache import SQLiteCache
from bfinance.screener.client import ScreenerClient

#: ``$BFINANCE_HOME`` as the process had it before any fixture could change it. It is what lets the
#: autouse fixture below tell "the runner pointed the home somewhere for the whole session" apart
#: from "a test pointed it somewhere for itself": only the second is a choice to leave alone.
_SHELL_HOME = os.environ.get("BFINANCE_HOME")


@pytest.fixture(autouse=True)
def bfinance_home(tmp_path, monkeypatch):
    """One ``$BFINANCE_HOME`` per test, so nothing one test caches can be served to the next one.

    **The defect this existed for (pre-v3).** ``OHLCVEngine`` used to read through a ``PriceCache``
    by default, whose store was ``$BFINANCE_HOME/frames.db`` -- a *shared* file that building an
    engine did not reset. A frame one test cached was handed to the next test that asked the same
    question, which then measured the earlier test's fixture rather than its own stub. v3 removed
    that default cache along with ``bfinance.cache.frame_store`` and ``bfinance.mirror`` (LakeClient
    replaces them), so this fixture no longer isolates those two artefacts -- they are gone. It is
    kept because the remaining home-resolving artefact still needs per-test isolation.

    The artefact that still resolves through this variable is the universe archive
    (``universe.py:762``). The fixture does **not** isolate ``SQLiteCache``'s default file:
    ``sqlite_cache.py:109-119`` places that at ``~/.bfinance/cache.db`` and does not consult
    ``$BFINANCE_HOME``, so a test that builds a ``ScreenerClient`` with no cache of its own still
    writes to the user's real home. That gap is pre-existing and not this fixture's to close.

    **A test's own choice wins, whichever order the two fixtures run in.** The suite has modules
    and tests that point the home at a directory of their own -- ``test_ticker_isin_and_splits.py``
    and ``test_universe.py`` -- and the stand-down below is what leaves them in charge of what they
    measure: it declines to touch the variable once it is no longer the shell's value, i.e. once
    another fixture has pointed it somewhere; and when this fixture runs first, that other fixture's
    ``monkeypatch.setenv`` overwrites this one anyway.

    The directory is *named* and never created, so "nothing was written" stays assertable: the path
    exists only if the code under test makes it.
    """
    if os.environ.get("BFINANCE_HOME") != _SHELL_HOME:
        return
    monkeypatch.setenv("BFINANCE_HOME", str(tmp_path / "bfinance_home"))


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "lake_policy: this test owns bfinance's routing policy (lake_first / lake_only / "
        "live_only) itself; do not impose the suite-wide live_only default on it.",
    )


# A test module that reads or sets the routing policy -- by calling configure/reset_config,
# reading get_config(), building a LakeClient/default_lake, planning a cascade, or naming the
# lake registry row -- has already opted in to its own policy. Forcing live_only over those
# tests would change what they measure (test_lake_integration.py asserts the lake_first default;
# test_sources_cascade.py and test_ohlcv_price_sources.py assert that lake-primary is first in
# try-order). Opting them out is not a special case per test: it is the general rule that a test
# which names the policy owns the policy. Modules with no such reference are legacy/offline
# tests, which must never fall into DEFAULT_LAKE_URL / GitHub because a monkeypatched engine
# happened to reach the lake path first.
_POLICY_OWNING_SOURCE_RE = re.compile(
    r"\b(?:configure|reset_config|get_config|LakeClient|default_lake|lake_first|lake_only|"
    r"lake_policy|lake-primary|plan|resolve|cascade|BFINANCE_LAKE)\b"
)


@cache
def _module_owns_policy(path: str) -> bool:
    try:
        source = Path(path).read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return False
    return bool(_POLICY_OWNING_SOURCE_RE.search(source))


@pytest.fixture(autouse=True)
def live_only_policy_by_default(request):
    """Pin legacy offline tests to ``policy='live_only'`` so they never reach the lake URL.

    v3 changed the default to ``policy='lake_first'`` with a real ``DEFAULT_LAKE_URL``. A
    monkeypatched ``OHLCVEngine`` path that reaches the lake reader before its stub would
    otherwise make an HTTP request to GitHub Releases on a cold runner. This fixture closes
    that hole for every test that does not own its policy; teardown always calls
    ``reset_config()`` so the next test sees the environment default again.

    Opt-out is deliberate and twofold: an explicit ``@pytest.mark.lake_policy`` marker, or a
    test module whose own source configures/queries the policy (``test_lake_integration.py``
    and the cascade/routing modules). Those tests keep their own policy setup and are left
    completely alone -- this fixture neither sets nor resets config for them.
    """
    module_path = getattr(request.module, "__file__", None)
    if request.node.get_closest_marker("lake_policy") or (
        module_path and _module_owns_policy(str(module_path))
    ):
        yield
        return
    bfinance.configure(policy="live_only")
    try:
        yield
    finally:
        bfinance.reset_config()


# The previous fixture used ``db_path=":memory:"``. That was a no-op: ``_connect()`` opens a NEW
# connection on every call, and every ``:memory:`` connection is a separate throwaway database.
# ``_init_db`` therefore created the table in a database that was immediately discarded, and every
# later ``get``/``set`` hit a schema-less database — every "cache" test was silently exercising the
# UNCACHED path, while emitting "no such table: bfinance_cache" per call.
#
# A real file is used instead. It is slower than an in-memory database but it exercises the actual
# code path, including the WAL and busy_timeout pragmas that are no-ops on ``:memory:``.
#
# ``:memory:`` can be made to work with ``file::memory:?cache=shared`` plus a held-open keeper
# connection, but that still skips the file-backed pragmas, so it would still not test what ships.


@pytest.fixture
def cache_path(tmp_path):
    """Real on-disk SQLite path, unique per test."""
    return str(tmp_path / "bfinance_test_cache.db")


@pytest.fixture
def temp_cache(cache_path):
    """A working SQLiteCache. ``set`` then ``get`` must return the stored value."""
    return SQLiteCache(db_path=cache_path, default_ttl_hours=1.0)


@pytest.fixture
def screener_client(temp_cache):
    """ScreenerClient initialized with a working test cache."""
    return ScreenerClient(timeout=15.0, cache=temp_cache)


@pytest.fixture
def shared_memory_conn(cache_path):
    """A raw connection to the same file, for asserting on cache internals."""
    conn = sqlite3.connect(cache_path, timeout=5.0)
    try:
        yield conn
    finally:
        conn.close()


class StubCorporateActionsClient:
    """Offline stand-in for :class:`bfinance.nse.corporate_actions.CorporateActionsClient`.

    ``OHLCVEngine(screener_client, corporate_actions_client=None)`` documents its second argument
    as "injected by tests", and
    :func:`bfinance.market.corporate.CorporateActionsEngine.resolve_actions_async` calls exactly
    one method on it — ``actions_async(symbol, start=, end=)`` — returning a frame with
    :data:`ACTION_COLUMNS`. When that argument is ``None`` a *real* client is constructed, which is
    how four tests inside the ``-m "not live"`` selection were making live DNS calls to
    ``www.nseindia.com``: a cold ``HOME`` has no ``~/.bfinance`` cache to satisfy them, so the
    request went out. The calls only appear on a fresh machine — which is exactly where CI runs,
    and exactly why a warm local cache hides them.

    Every call is recorded in :attr:`calls` so a test can assert the request was made in-process
    rather than over the network.
    """

    def __init__(self, rows=None):
        self._rows = list(rows or [])
        self.calls = []

    async def actions_async(self, symbol, start=None, end=None, **kwargs):
        from bfinance.nse.corporate_actions import ACTION_COLUMNS

        self.calls.append((symbol, start, end))
        index = pd.DatetimeIndex([], tz="Asia/Kolkata", name="Date")
        return pd.DataFrame(
            {column: pd.Series(dtype="float64") for column in ACTION_COLUMNS}, index=index
        )

    def actions(self, symbol, start=None, end=None, **kwargs):
        return asyncio.run(self.actions_async(symbol, start=start, end=end))


@pytest.fixture
def stub_actions_client():
    """A :class:`StubCorporateActionsClient` that reports no actions. Records every call."""
    return StubCorporateActionsClient()
