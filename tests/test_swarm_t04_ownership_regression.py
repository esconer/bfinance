"""T-04 regressions: NONE symbols, module-level async wrappers, and the 403 retry loop."""

import inspect

import httpx
import pandas as pd
import pytest

from bfinance import ownership as own
from bfinance.utils.exceptions import RateLimitExceededError, UpstreamServiceError

API_URL = "https://example.invalid/api/ownership"

# --------------------------------------------------------------------------- Bug 1: "NONE"


def test_shareholding_missing_symbol_is_not_the_literal_string_none():
    frame = own.parse_shareholding([{"date": "30-JUN-2026", "symbol": None, "name": "X"}])
    assert len(frame) == 1
    symbol = frame.iloc[0]["Symbol"]
    assert symbol is None or pd.isna(symbol)
    assert symbol != "NONE"


def test_deals_missing_symbol_is_not_the_literal_string_none():
    payload = {
        "as_on_date": "25-Sep-2026",
        "BULK_DEALS_DATA": [
            {
                "date": "25-Sep-2026",
                "symbol": None,
                "name": "X",
                "qty": "1000",
                "watp": "10",
            }
        ],
        "SHORT_DEALS_DATA": [],
        "BLOCK_DEALS_DATA": [],
    }
    frame = own.parse_deals(payload)
    assert len(frame) == 1
    symbol = frame.iloc[0]["Symbol"]
    assert symbol is None or pd.isna(symbol)
    assert symbol != "NONE"


def test_absent_symbol_sentinels_are_none_and_real_symbols_still_normalised():
    # "-", "" and JSON null are all absent-symbol spellings, not symbols called "-"/""/"NONE".
    for raw in ("-", "", None):
        frame = own.parse_shareholding([{"date": "30-JUN-2026", "symbol": raw, "name": "X"}])
        value = frame.iloc[0]["Symbol"]
        assert value is None or pd.isna(value), raw

    frame = own.parse_shareholding([{"date": "30-JUN-2026", "symbol": " reliance ", "name": "X"}])
    assert frame.iloc[0]["Symbol"] == "RELIANCE"


# --------------------------------------------------------------------------- Bug 2: async typing

ASYNC_WRAPPERS = ("shareholding_patterns_async", "deals_async", "probe_pledge_async")


@pytest.mark.parametrize("name", ASYNC_WRAPPERS)
def test_module_async_wrappers_are_real_coroutine_functions(name):
    assert inspect.iscoroutinefunction(getattr(own, name)) is True


class _MarkerClient:
    """Fake default client whose async methods return a recognisable marker object."""

    def __init__(self, marker):
        self.marker = marker
        self.calls = []

    async def shareholding_patterns_async(self, *args):
        self.calls.append(("shareholding_patterns_async", args))
        return self.marker

    async def deals_async(self, *args):
        self.calls.append(("deals_async", args))
        return self.marker

    async def probe_pledge_async(self, *args):
        self.calls.append(("probe_pledge_async", args))
        return self.marker


@pytest.mark.parametrize("name", ASYNC_WRAPPERS)
async def test_module_async_wrapper_awaits_the_underlying_client(name, monkeypatch):
    marker = {"sentinel": name}
    fake = _MarkerClient(marker)
    monkeypatch.setattr(own, "_default_client", lambda: fake)

    result = await getattr(own, name)()

    assert result is marker, "wrapper must await the client, not hand back a coroutine"
    assert fake.calls[0][0] == name


# --------------------------------------------------------------------------- Bug 3: retry loop


class _Response:
    def __init__(self, status, payload=None):
        self.status_code = status
        self._payload = payload
        self.text = ""
        self.cookies = httpx.Cookies()

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload


class _ScriptedClient:
    """Minimal async transport: API calls follow ``statuses``; the landing page always 200s."""

    def __init__(self, *statuses, payload=None):
        self.statuses = list(statuses)
        self.payload = {"ok": True} if payload is None else payload
        self.api_urls = []
        self.cookies = httpx.Cookies()

    async def get(self, url, **kwargs):
        if url == own.LANDING_URL:
            return _Response(200, {})
        self.api_urls.append(url)
        status = self.statuses[min(len(self.api_urls) - 1, len(self.statuses) - 1)]
        return _Response(status, self.payload)


def _client(max_retries):
    return own.OwnershipClient(cache=None, min_request_interval_ms=0, max_retries=max_retries)


async def test_403_then_200_is_retried_even_with_max_retries_one():
    fake = _ScriptedClient(403, 200)
    result = await _client(1)._get_json(fake, API_URL)
    assert result == {"ok": True}
    assert len(fake.api_urls) == 2, "the cookie-prime retry must actually issue a second GET"


async def test_persistent_403_gets_exactly_one_cookie_retry():
    client = _client(3)
    fake = _ScriptedClient(403)
    with pytest.raises(UpstreamServiceError):
        await client._get_json(fake, API_URL)
    assert len(fake.api_urls) == 2, "403 retry is one-shot regardless of max_retries"


async def test_403_retry_then_5xx_stops_without_a_further_retry():
    client = _client(1)
    fake = _ScriptedClient(403, 500)
    with pytest.raises(UpstreamServiceError):
        await client._get_json(fake, API_URL)
    assert len(fake.api_urls) == 2


async def test_non_403_5xx_does_not_consume_the_extra_slot(monkeypatch):
    async def _noop(_delay):
        return None

    monkeypatch.setattr(own.asyncio, "sleep", _noop)
    client = _client(3)
    fake = _ScriptedClient(500)
    with pytest.raises(UpstreamServiceError):
        await client._get_json(fake, API_URL)
    assert len(fake.api_urls) == 3, "5xx must get max_retries attempts, not max_retries + 1"


async def test_rate_limit_still_raises_the_typed_error_without_an_extra_attempt():
    client = _client(1)
    fake = _ScriptedClient(429)
    with pytest.raises(RateLimitExceededError):
        await client._get_json(fake, API_URL)
    assert len(fake.api_urls) == 1


async def test_transport_error_exhausts_at_the_last_real_attempt_and_is_chained():
    class _TransportClient(_ScriptedClient):
        async def get(self, url, **kwargs):
            if url == own.LANDING_URL:
                return _Response(200, {})
            self.api_urls.append(url)
            raise httpx.ConnectError("boom")

    client = _client(1)
    fake = _TransportClient()
    with pytest.raises(UpstreamServiceError) as caught:
        await client._get_json(fake, API_URL)
    assert len(fake.api_urls) == 1
    assert isinstance(caught.value.__cause__, httpx.ConnectError)
