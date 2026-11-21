"""T-07 / B7b regression: Tickers must forward timeout and proxy to download()."""

import pandas as pd

import bfinance.tickers as tickers_module
from bfinance.tickers import Tickers


def _spy(monkeypatch):
    """Replace bfinance.tickers.download with a capturing stub and return its log."""
    captured = {}

    def fake_download(**kwargs):
        captured.clear()
        captured.update(kwargs)
        return pd.DataFrame()

    monkeypatch.setattr(tickers_module, "download", fake_download)
    return captured


def test_init_stores_timeout_and_proxy():
    t = Tickers("TCS INFY", timeout=3, proxy="http://p")
    assert t._timeout == 3
    assert t._proxy == "http://p"


def test_history_forwards_stored_timeout_and_proxy(monkeypatch):
    captured = _spy(monkeypatch)
    t = Tickers("TCS INFY", timeout=3, proxy="http://p")
    t.history()
    assert captured.get("timeout") == 3
    assert captured.get("proxy") == "http://p"


def test_download_forwards_stored_timeout_and_proxy(monkeypatch):
    captured = _spy(monkeypatch)
    t = Tickers("TCS INFY", timeout=3, proxy="http://p")
    t.download()
    assert captured.get("timeout") == 3
    assert captured.get("proxy") == "http://p"


def test_history_explicit_per_call_values_override_stored_defaults(monkeypatch):
    captured = _spy(monkeypatch)
    t = Tickers("TCS INFY", timeout=3, proxy="http://p")
    t.history(timeout=9, proxy="http://override")
    assert captured.get("timeout") == 9
    assert captured.get("proxy") == "http://override"


def test_download_explicit_per_call_values_override_stored_defaults(monkeypatch):
    captured = _spy(monkeypatch)
    t = Tickers("TCS INFY", timeout=3, proxy="http://p")
    t.download(timeout=9, proxy="http://override")
    assert captured.get("timeout") == 9
    assert captured.get("proxy") == "http://override"


def test_setdefault_is_independent_per_key(monkeypatch):
    captured = _spy(monkeypatch)
    t = Tickers("TCS INFY", timeout=3, proxy="http://p")
    t.download(timeout=9)
    assert captured.get("timeout") == 9
    assert captured.get("proxy") == "http://p"
    t.history(proxy="http://other")
    assert captured.get("timeout") == 3
    assert captured.get("proxy") == "http://other"


def test_stored_timeout_is_coerced_to_int(monkeypatch):
    captured = _spy(monkeypatch)
    t = Tickers("TCS INFY", timeout=3.9, proxy="http://p")
    t.download()
    assert captured.get("timeout") == 3
    assert isinstance(captured.get("timeout"), int)


def test_bool_swap_shim_keeps_forwarding(monkeypatch):
    """The legacy bool cache_ttl_hours shim must not disturb timeout/proxy forwarding."""
    captured = _spy(monkeypatch)
    t = Tickers("TCS", False, timeout=3, proxy="http://p")
    assert t.multi_level_index is False
    t.history()
    assert captured.get("multi_level_index") is False
    assert captured.get("timeout") == 3
    assert captured.get("proxy") == "http://p"
