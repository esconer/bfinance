"""Stage 2C regression tests for live source adapters:
- sources/upstox.py, sources/registry.py, sources/bindings.py, sources/cascade.py
- nse/corporate_actions.py, nse/bhavcopy.py, nse/macro.py, nse/marketlens.py
- screener/client.py, screener/parser.py, screener/charts.py
- trendlyne/client.py, trendlyne/tables.py
"""

from __future__ import annotations

import asyncio
import json
import math
import time

import httpx
import numpy as np
import pandas as pd
import pytest

import bfinance.sources.upstox as upstox_mod
from bfinance.nse import bhavcopy as nse_bhav
from bfinance.nse import corporate_actions as nse_ca
from bfinance.nse import macro as nse_macro
from bfinance.nse import marketlens as nse_ml
from bfinance.screener.charts import ScreenerChartEngine
from bfinance.screener.client import ScreenerClient
from bfinance.screener.parser import ScreenerHTMLParser
from bfinance.sources import bindings, cascade, registry
from bfinance.sources.health import HealthLedger
from bfinance.sources.model import FAILED, SERVED, Basis
from bfinance.trendlyne.client import (
    TrendlyneClient,
    parse_ohlc,
    parse_sitemap,
)
from bfinance.trendlyne.errors import (
    TrendlyneAccessDeniedError,
    TrendlyneSchemaError,
    TrendlyneWafChallengeError,
)
from bfinance.utils.exceptions import (
    RateLimitExceededError,
    TickerNotFoundError,
    UpstreamServiceError,
)
from bfinance.utils.http import LoopClientPool


# ===================================================================== Upstox V3


@pytest.fixture
def _no_upstox_pace(monkeypatch):
    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(upstox_mod, "pace_host_async", noop)


def _make_upstox(handler, **kwargs):
    client = upstox_mod.UpstoxClient(min_request_interval_ms=0.0, **kwargs)
    client._pool = LoopClientPool(transport=httpx.MockTransport(handler))
    return client


def test_upstox_udapi100011_maps_to_ticker_not_found(_no_upstox_pace):
    def handler(request):
        return httpx.Response(
            400,
            json={
                "status": "error",
                "errors": [{"errorCode": "UDAPI100011", "message": "Invalid Instrument key"}],
            },
        )

    client = _make_upstox(handler)
    with pytest.raises(TickerNotFoundError, match="UDAPI100011"):
        client.price_history("BAD", start="2024-01-01", end="2024-12-31", isin="INE000000000")


def test_upstox_other_400_maps_to_upstream_error(_no_upstox_pace):
    def handler(request):
        return httpx.Response(
            400,
            json={
                "status": "error",
                "errors": [{"errorCode": "UDAPI100999", "message": "Invalid date range"}],
            },
        )

    client = _make_upstox(handler)
    with pytest.raises(UpstreamServiceError, match="UDAPI100999"):
        client.price_history("TCS", start="2024-01-01", end="2024-12-31", isin="INE467B01029")


def test_upstox_malformed_json_and_non_dict_raise_upstream_error(_no_upstox_pace):
    c_html = _make_upstox(lambda req: httpx.Response(200, text="<html>gateway error</html>"))
    with pytest.raises(UpstreamServiceError, match="malformed JSON"):
        c_html.price_history("TCS", start="2024-01-01", end="2024-01-31", isin="INE467B01029")

    c_list = _make_upstox(lambda req: httpx.Response(200, json=["not", "a", "dict"]))
    with pytest.raises(UpstreamServiceError, match="non-object JSON"):
        c_list.price_history("TCS", start="2024-01-01", end="2024-01-31", isin="INE467B01029")

    c_bad_rows = _make_upstox(
        lambda req: httpx.Response(200, json={"status": "success", "data": {"candles": [["short"]]}})
    )
    with pytest.raises(UpstreamServiceError, match="malformed candle"):
        c_bad_rows.price_history("TCS", start="2024-01-01", end="2024-01-31", isin="INE467B01029")


def test_upstox_inf_nan_nat_guards_and_six_column_candles(_no_upstox_pace):
    candles = [
        # 6-column candle with Inf in High and Inf in Volume
        ["2024-01-02T00:00:00+05:30", 100.0, float("inf"), 95.0, 102.0, float("inf")],
        # Valid 7-column candle
        ["2024-01-03T00:00:00+05:30", 102.0, 108.0, 101.0, 107.0, 5000, 0],
        # Bad date row -> dropped cleanly
        ["not-a-date", 100.0, 105.0, 99.0, 104.0, 1000, 0],
        # Inf Close row -> dropped cleanly
        ["2024-01-04T00:00:00+05:30", 100.0, 105.0, 99.0, float("-inf"), 1000, 0],
    ]
    raw_body = json.dumps({"status": "success", "data": {"candles": candles}}, allow_nan=True)
    client = _make_upstox(
        lambda req: httpx.Response(200, text=raw_body, headers={"Content-Type": "application/json"})
    )
    df = client.price_history("TCS", start="2024-01-01", end="2024-01-10", isin="INE467B01029")
    assert list(df.index) == [pd.Timestamp("2024-01-02"), pd.Timestamp("2024-01-03")]
    assert pd.isna(df.loc[pd.Timestamp("2024-01-02"), "High"])
    assert df.loc[pd.Timestamp("2024-01-02"), "Volume"] == 0
    assert df["Volume"].dtype == np.int64
    assert np.isfinite(df["Close"].to_numpy()).all()


def test_upstox_empty_after_date_filter_raises_ticker_not_found(_no_upstox_pace):
    candles = [["2020-01-02T00:00:00+05:30", 100.0, 105.0, 99.0, 104.0, 1000, 0]]
    client = _make_upstox(
        lambda req: httpx.Response(200, json={"status": "success", "data": {"candles": candles}})
    )
    with pytest.raises(TickerNotFoundError, match="no usable candles"):
        client.price_history("TCS", start="2024-01-01", end="2024-01-10", isin="INE467B01029")


def test_upstox_429_maps_to_rate_limit_and_5xx_retries(_no_upstox_pace):
    c429 = _make_upstox(lambda req: httpx.Response(429, text="slow down"), max_retries=2)
    with pytest.raises(RateLimitExceededError):
        c429.price_history("TCS", start="2024-01-01", end="2024-01-10", isin="INE467B01029")

    calls = {"n": 0}

    def flaky(req):
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, text="unavailable")
        return httpx.Response(
            200,
            json={"status": "success", "data": {"candles": [["2024-01-02", 10, 12, 9, 11, 100, 0]]}},
        )

    c503 = _make_upstox(flaky, max_retries=2)
    df = c503.price_history("TCS", start="2024-01-01", end="2024-01-10", isin="INE467B01029")
    assert calls["n"] == 2 and len(df) == 1


# ===================================================== Registry, Cascade & Bindings


def test_source_cascade_ordering_and_failure_isolation():
    reg = registry.build_default()
    names = reg.names_for("price_history")
    assert names.index("lake-primary") < names.index("upstox-ohlc") < names.index("trendlyne-ohlc")

    called = []

    def fetch(spec, req):
        called.append(spec.name)
        if spec.name == "lake-primary":
            raise UpstreamServiceError("lake offline")
        return pd.DataFrame(
            {"Open": [1.0], "High": [2.0], "Low": [0.5], "Close": [1.5], "Volume": [10]},
            index=pd.DatetimeIndex(["2024-01-02"], name="Date"),
        )

    res = cascade.resolve(
        "price_history",
        basis=Basis.SPLIT_ADJUSTED,
        request={"symbol": "TCS"},
        registry=reg,
        health=HealthLedger(),
        fetch=fetch,
    )
    assert called == ["lake-primary", "upstox-ohlc"]
    assert res.source == "upstox-ohlc"
    assert res.degraded is True
    assert res.attempts[0].outcome == FAILED
    assert res.attempts[1].outcome == SERVED


def test_bindings_call_entry_resolves_coroutines_and_nested_event_loop():
    async def async_with_req(req):
        await asyncio.sleep(0)
        return {"ok": req["x"]}

    async def async_zero_arg():
        await asyncio.sleep(0)
        return {"ok": 99}

    assert bindings.call_entry(async_with_req, {"x": 7}) == {"ok": 7}
    assert bindings.call_entry(async_zero_arg, {"x": 7}) == {"ok": 99}

    # Verify _run_async / call_entry works safely from INSIDE a running event loop!
    async def inside_running_loop():
        return bindings.call_entry(async_with_req, {"x": 123})

    assert asyncio.run(inside_running_loop()) == {"ok": 123}


# ========================================================================= NSE


def test_nse_corporate_actions_url_encodes_ampersand_symbols():
    url = nse_ca.corporate_actions_url("M&M", "2020-01-01", "2026-12-01")
    assert "symbol=M%26M&" in url
    assert "symbol=M&M&" not in url

    url_fin = nse_ca.corporate_actions_url("M&MFIN.NS", "2020-01-01", "2026-12-01")
    assert "symbol=M%26MFIN&" in url_fin


def test_nse_corporate_actions_edge_case_parsers():
    # Zero bonus ratio must return None (not 1.0)
    assert nse_ca.parse_bonus_ratio("Bonus 0:1") is None
    assert nse_ca.parse_bonus_ratio("Bonus 1:0") is None
    assert nse_ca.parse_bonus_ratio("Bonus 1:1") == 2.0
    assert nse_ca.parse_bonus_ratio("Bonus 1:200") is None

    # Composite subject where 'to <number>' precedes the split keyword
    subj = "Allotment to 5 holders / Face Value Split (Sub-Division) - From Rs 10/- Per Share To Rs 2/- Per Share"
    assert nse_ca.parse_subdivision_ratio(subj) == 5.0
    assert nse_ca.parse_subdivision_ratio("Face Value Split From Rs 10 To Rs 10") is None
    assert nse_ca.parse_subdivision_ratio("Face Value Split From Rs 10 To Rs 0") is None

    # Non-finite / non-positive face value on legacy % dividend
    assert nse_ca.parse_dividend_amount("Dividend - 20%", float("nan")) == (None, "")
    assert nse_ca.parse_dividend_amount("Dividend - 20%", float("inf")) == (None, "")
    assert nse_ca.parse_dividend_amount("Dividend - 20%", -10.0) == (None, "")
    assert nse_ca.parse_dividend_amount("Dividend - 20%", 10.0) == (2.0, "pct_of_face_value")

    # Demerger stays OTHER_ACTION with SplitRatio=None
    df = nse_ca.parse_corporate_actions(
        [
            {
                "symbol": "ITC",
                "subject": "Demerger",
                "exDate": "06-Jan-2025",
                "recDate": "06-Jan-2025",
                "faceVal": "1",
                "series": "EQ",
                "comp": "ITC Limited",
                "isin": "INE154A01025",
            },
            {
                "symbol": "BAD",
                "subject": "Dividend - Rs 5 Per Share",
                "exDate": "-",
                "recDate": "-",
                "faceVal": "10",
                "series": "EQ",
                "comp": "Bad Co",
                "isin": "-",
            },
        ],
        symbol="ITC",
    )
    assert df.iloc[0]["Action"] == nse_ca.OTHER_ACTION
    assert pd.isna(df.iloc[0]["SplitRatio"])
    assert df.attrs["bfinance_structural_action_rows"] == 1
    assert df.attrs["bfinance_undated_action_rows"] == 1


def test_nse_bhavcopy_and_macro_404_return_immediately_without_retries():
    bhav_calls = {"n": 0}

    def bhav_handler(request):
        bhav_calls["n"] += 1
        return httpx.Response(404)

    async def run_bhav():
        client = nse_bhav.BhavcopyClient(max_retries=3, min_request_interval_ms=0.0)
        async with httpx.AsyncClient(transport=httpx.MockTransport(bhav_handler)) as http:
            return await client._fetch_archive(http, "https://nsearchives.nseindia.com/fake.zip")

    t0 = time.monotonic()
    assert asyncio.run(run_bhav()) is None
    assert bhav_calls["n"] == 1, "404 must NOT retry"
    assert (time.monotonic() - t0) < 0.5

    macro_calls = {"n": 0}

    class FakeHttpSource(nse_macro.HttpSource):
        async def get(self, url: str):
            macro_calls["n"] += 1
            async with httpx.AsyncClient(
                transport=httpx.MockTransport(lambda req: httpx.Response(404))
            ) as http:
                resp = await http.get(url)
                if resp.status_code == 404:
                    return None
                return resp.content

    mc = nse_macro.MacroClient(source=FakeHttpSource(max_retries=3, min_request_interval_ms=0.0))
    frame = mc.all_indices("2026-10-02")
    assert frame.empty
    assert macro_calls["n"] == 1


def test_nse_marketlens_non_dict_and_inf_guards():
    with pytest.raises(UpstreamServiceError, match="non-object"):
        nse_ml.MarketLensClient._parse(["not-a-dict"], "RELIANCE", "1M")

    payload = {
        "data": [
            {"date": "2024-01-02", "price": 100.0, "volume": float("inf")},
            {"date": "2024-01-03", "price": float("inf"), "volume": 500},
            {"date": "2024-01-04", "price": 105.0, "volume": -10},
        ]
    }
    df = nse_ml.MarketLensClient._parse(payload, "RELIANCE", "1M")
    assert list(df.index) == [pd.Timestamp("2024-01-02"), pd.Timestamp("2024-01-04")]
    assert df.loc[pd.Timestamp("2024-01-02"), "Volume"] == 0
    assert df.loc[pd.Timestamp("2024-01-04"), "Volume"] == 0
    assert df["Volume"].dtype == np.int64


# ===================================================================== Screener


def test_screener_missing_fields_are_none_never_zero():
    html = """
    <html><body>
      <h1>Test Co</h1>
      <ul id="top-ratios">
        <li><span class="name">Market Cap</span><span class="value">₹ 10,000 Cr.</span></li>
        <li><span class="name">Current Price</span><span class="value">₹ 500</span></li>
        <li><span class="name">Stock P/E</span><span class="value"></span></li>
        <li><span class="name">ROE</span><span class="value">-</span></li>
        <li><span class="name">Debt to equity</span><span class="value">0.00</span></li>
      </ul>
    </body></html>
    """
    profile = ScreenerHTMLParser().parse_full_profile("TEST", 1, html)
    assert profile.ratios.market_cap == 10000.0
    assert profile.ratios.current_price == 500.0
    assert profile.ratios.stock_pe is None
    assert profile.ratios.roe is None
    assert profile.ratios.roce is None
    # Genuine 0.00 must survive as 0.0, distinct from None
    assert profile.ratios.debt_to_equity == 0.0


def test_screener_client_max_retries_floor_login_wall_and_bad_chart_json():
    sc = ScreenerClient(max_retries=0, cache=None, min_request_interval_ms=0.0)
    assert sc.max_retries == 1

    # Login-wall redirect (HTTP 302 -> /login/ -> HTTP 200) must raise UpstreamServiceError
    def login_handler(request):
        if "/login" not in str(request.url):
            return httpx.Response(
                302,
                headers={"Location": "https://www.screener.in/login/?next=/company/TCS/"},
            )
        return httpx.Response(200, text="<html><body>Login</body></html>")

    sc._pool = LoopClientPool(transport=httpx.MockTransport(login_handler))
    with pytest.raises(UpstreamServiceError, match="login wall"):
        asyncio.run(sc.get_company_profile("TCS", force_refresh=True))

    # Chart API returning HTML with HTTP 200 must raise UpstreamServiceError (not JSONDecodeError)
    def chart_html_handler(request):
        if "/company/TCS/" in str(request.url):
            return httpx.Response(200, text='<div data-company-id="3365"></div>')
        return httpx.Response(200, text="<html>Rate limited</html>")

    sc2 = ScreenerClient(max_retries=1, cache=None, min_request_interval_ms=0.0)
    sc2._pool = LoopClientPool(transport=httpx.MockTransport(chart_html_handler))
    with pytest.raises(UpstreamServiceError, match="non-JSON"):
        asyncio.run(sc2.get_chart_timeseries("TCS", force_refresh=True))

    # Search returning a dict error instead of a list must return []
    sc3 = ScreenerClient(max_retries=1, cache=None, min_request_interval_ms=0.0)
    sc3._pool = LoopClientPool(
        transport=httpx.MockTransport(lambda req: httpx.Response(200, json={"error": "bad"}))
    )
    assert asyncio.run(sc3.search("TCS")) == []


def test_screener_chart_engine_malformed_and_inf_guards():
    assert ScreenerChartEngine.parse_chart_json_to_dataframe("not-a-dict").empty  # type: ignore[arg-type]
    df = ScreenerChartEngine.parse_chart_json_to_dataframe(
        {
            "datasets": [
                "bad-entry",
                {
                    "metric": "Price",
                    "values": [
                        ["2024-01-02", "100.5"],
                        ["not-a-date", "200.0"],
                        ["2024-01-03", "inf"],
                        ["short"],
                    ],
                },
            ]
        }
    )
    assert list(df.index) == [pd.Timestamp("2024-01-02")]
    assert df.loc[pd.Timestamp("2024-01-02"), "Price"] == 100.5


# ===================================================================== Trendlyne


def test_trendlyne_sitemap_ampersand_and_ohlc_inf_guard():
    xml = """<?xml version="1.0"?>
    <urlset>
      <url><loc>https://trendlyne.com/equity/807/M&amp;M/mahindra-mahindra-ltd/</loc></url>
    </urlset>"""
    idx = parse_sitemap(xml)
    assert "M&M" in idx
    assert idx["M&M"].stock_id == 807

    payload = {
        "head": {"status": "0", "statusDescription": "ok"},
        "body": {
            "eodHeaders": [
                {"unique_name": "date"},
                {"unique_name": "open_price"},
                {"unique_name": "high_price"},
                {"unique_name": "low_price"},
                {"unique_name": "close_price"},
                {"unique_name": "volume"},
            ],
            "eodData": [
                ["2024-01-03", 100.0, float("inf"), 95.0, 102.0, 1000],
                ["2024-01-02", 98.0, 101.0, 97.0, 99.0, 2000],
            ],
        },
    }
    df = parse_ohlc(payload, "M&M")
    assert pd.isna(df.loc[pd.Timestamp("2024-01-03"), "High"])
    assert math.isfinite(df.loc[pd.Timestamp("2024-01-03"), "Close"])


def test_trendlyne_http_error_mapping_444_waf_and_non_json():
    tc_444 = TrendlyneClient(
        max_retries=2,
        min_request_interval_ms=0.0,
        transport=httpx.MockTransport(lambda req: httpx.Response(444)),
    )
    with pytest.raises(TrendlyneAccessDeniedError):
        tc_444.fetch_text("/mapp/v1/stock/web/ohlc/1/tok/")
    assert tc_444.request_count == 1, "444 must be terminal, never retried"

    tc_waf = TrendlyneClient(
        max_retries=2,
        min_request_interval_ms=0.0,
        transport=httpx.MockTransport(
            lambda req: httpx.Response(200, headers={"x-amzn-waf-action": "captcha"}, text="captcha")
        ),
    )
    with pytest.raises(TrendlyneWafChallengeError):
        tc_waf.fetch_text("/equity/1127/RELIANCE/reliance-industries-ltd/")
    assert tc_waf.request_count == 1, "WAF challenge must be terminal, never retried"

    tc_bad_json = TrendlyneClient(
        max_retries=1,
        min_request_interval_ms=0.0,
        transport=httpx.MockTransport(lambda req: httpx.Response(200, text="<html>not json</html>")),
    )
    with pytest.raises(TrendlyneSchemaError, match="non-JSON"):
        tc_bad_json.fetch_json("/equity/overview-second-part/1127/?format=json")


def test_empty_option_chain_is_a_zero_row_frame_not_a_frame_of_zeros():
    """DerivativesEngine.empty_option_chain returns zero-row (0, 13) frames with YF_CHAIN_COLUMNS."""
    from bfinance.market.derivatives import YF_CHAIN_COLUMNS, DerivativesEngine

    chain = DerivativesEngine.empty_option_chain()

    for side, frame in (("calls", chain.calls), ("puts", chain.puts)):
        assert frame.shape == (0, 13), f"{side} is {frame.shape}, expected a zero-row (0, 13) frame"
        assert int(frame.notna().sum().sum()) == 0, f"{side} has non-null cells; it must be empty"
        assert list(frame.columns) == YF_CHAIN_COLUMNS, f"{side} lost its yfinance columns"
    assert len(YF_CHAIN_COLUMNS) == 13, "the (0, 13) shape and the column list disagree"


def test_get_upcoming_expiries_returns_only_future_thursdays():
    """DerivativesEngine.get_upcoming_expiries returns 3 or 4 strictly ascending future Thursdays."""
    from datetime import datetime
    from bfinance.market.derivatives import DerivativesEngine

    expiries = DerivativesEngine.get_upcoming_expiries()
    today = datetime.today().date()
    parsed = [datetime.strptime(e, "%Y-%m-%d") for e in expiries]

    assert expiries, "no expiries returned at all"
    for raw, when in zip(expiries, parsed):
        assert when.strftime("%A") == "Thursday", f"{raw} is a {when.strftime('%A')}"
        assert when.date() >= today, f"{raw} is in the past (today is {today})"
    assert len(set(expiries)) == len(expiries), f"duplicate expiry dates: {expiries}"
    assert parsed == sorted(parsed), f"expiry dates are not ascending: {expiries}"
    assert 3 <= len(expiries) <= 4, f"expected 3 or 4 expiries, got {len(expiries)}: {expiries}"
