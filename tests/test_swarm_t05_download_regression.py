"""T-05 / B6 -- ``download()`` must not forward both ``source`` and ``sources``.

``download()`` resolves the caller's ``source`` / ``sources`` into one ordered, de-duplicated
tuple (``price_names``) and hands it to ``_download_batch_async()``, which forwards it to every
symbol's ``Ticker.history_async()``. For a *single* resolved name the two arguments are mutually
exclusive by contract: ``history_async(source="marketlens-close", sources=None)``. The defect was
that a single name was sent twice -- ``source="marketlens-close"`` AND
``sources=["marketlens-close"]`` -- because ``sources`` was populated for any non-empty tuple.
One name is one source, not a one-element cascade.

Every assertion here spies on the real keyword arguments ``history_async`` receives, offline:
Ticker, cache and client are stand-ins. The tests fail before the fix and pass after.
"""

import importlib

import pandas as pd
import pytest

# `from bfinance import download` yields the *function*; importlib reaches the module whose
# ``Ticker`` / ``SQLiteCache`` / ``ScreenerClient`` names are the seams under test.
download_mod = importlib.import_module("bfinance.download")
download = download_mod.download

_COLUMNS = ["Open", "High", "Low", "Close", "Volume"]


class _StubTicker:
    """Records the ``source`` / ``sources`` each ``history_async`` call actually received."""

    received: list = []

    def __init__(self, symbol, proxy=None, cache=None, screener_client=None):
        self.symbol = symbol

    async def history_async(self, **kwargs):
        type(self).received.append(
            (self.symbol, kwargs.get("source"), kwargs.get("sources"))
        )
        return pd.DataFrame(
            [[1.0, 1.0, 1.0, 1.0, 10]],
            index=pd.DatetimeIndex(["2024-03-28"], name="Date"),
            columns=list(_COLUMNS),
        )


class _StubCache:
    def __init__(self, *args, **kwargs):
        pass


class _StubClient:
    def __init__(self, *args, **kwargs):
        pass


@pytest.fixture
def spy(monkeypatch):
    _StubTicker.received = []
    monkeypatch.setattr(download_mod, "Ticker", _StubTicker)
    monkeypatch.setattr(download_mod, "SQLiteCache", _StubCache)
    monkeypatch.setattr(download_mod, "ScreenerClient", _StubClient)
    return _StubTicker


def _only_call(spy):
    assert len(spy.received) == 1, spy.received
    return spy.received[0]


def test_single_source_via_source_is_not_also_sent_as_sources(spy):
    """``source="marketlens-close"`` must arrive as source only -- never also as sources."""
    download("TCS", source="marketlens-close", progress=False)

    _, source, sources = _only_call(spy)
    assert source == "marketlens-close"
    assert sources is None, (
        "a single price source must be mutually exclusive: download() forwarded both "
        f"source={source!r} and sources={sources!r} to history_async"
    )


def test_single_source_via_sources_list_is_sent_as_source_only(spy):
    """A one-element ``sources=[...]`` is still one source: source set, sources None."""
    download("TCS", sources=["marketlens-close"], progress=False)

    _, source, sources = _only_call(spy)
    assert source == "marketlens-close"
    assert sources is None


def test_redundant_source_and_sources_dedupe_to_one_source_only(spy):
    """``source`` + an identical one-element ``sources`` collapse to a single resolved name."""
    download(
        "TCS",
        source="marketlens-close",
        sources=["marketlens-close"],
        progress=False,
    )

    _, source, sources = _only_call(spy)
    assert source == "marketlens-close"
    assert sources is None


def test_multiple_sources_are_sent_as_sources_not_source(spy):
    """The multi-name cascade still propagates as ``sources`` with ``source=None``."""
    download(
        "TCS",
        sources=["trendlyne-ohlc", "marketlens-close"],
        progress=False,
    )

    _, source, sources = _only_call(spy)
    assert source is None
    assert sources == ["trendlyne-ohlc", "marketlens-close"]


def test_no_source_named_forwards_neither(spy):
    """With no source named neither argument reaches ``history_async``."""
    download("TCS", progress=False)

    _, source, sources = _only_call(spy)
    assert source is None
    assert sources is None
