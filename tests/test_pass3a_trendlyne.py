"""Offline unit tests for Pass 3A Trendlyne live endpoint repairs.

Covers:
1. SWOT parser handling empty ``<tbody></tbody>`` category tables (e.g. RELIANCE ``tag_threats``).
2. SmartOptions ``expiry_dates`` / ``default_expiry`` and ``option_chain(..., expiry=None)`` auto-resolution.
3. OHLC fallback to ``/equity/getStockEoD/{stock_id}/`` (close-only, O/H/L/V truthfully NaN) in both
   :class:`TrendlyneClient` and :class:`TrendlynePriceProvider`.
4. Fundamentals JSON transport sending ``Accept: application/json...`` + ``X-Requested-With: XMLHttpRequest``
   so Django REST Framework returns JSON rather than its ~1.95 MB HTML browsable API.
"""

from __future__ import annotations

import json

import httpx
import pandas as pd
import pytest

from bfinance.sources import price_provider as pp
from bfinance.statements import fundamentals_fetch as ff
from bfinance.trendlyne import client as tl
from bfinance.trendlyne import errors as tle
from bfinance.trendlyne import smartoptions as tso
from bfinance.utils.exceptions import UpstreamServiceError

# ---------------------------------------------------------------------------
# 1. SWOT empty category table (e.g. RELIANCE tag_threats)
# ---------------------------------------------------------------------------

SWOT_HTML_WITH_EMPTY_THREATS = """
<html><body>
<div class="tab-content">
  <div class="tab-pane" id="tag_strengths">
    <table class="table tl-dataTable m0">
      <thead><tr><th>Company with Zero Promoter Pledge</th></tr></thead>
      <tbody>
        <tr><td>Growth in Net Profit with increasing Profit Margin</td></tr>
        <tr><td>Strong Annual EPS Growth</td></tr>
      </tbody>
    </table>
  </div>
  <div class="tab-pane" id="tag_weakness">
    <table class="table tl-dataTable m0">
      <thead><tr><th>Declining Net Cash Flow</th></tr></thead>
      <tbody>
        <tr><td>Low Piotroski Score</td></tr>
      </tbody>
    </table>
  </div>
  <div class="tab-pane" id="tag_opportunity">
    <table class="table tl-dataTable m0">
      <thead><tr><th>Brokers upgraded recommendation</th></tr></thead>
      <tbody>
        <tr><td>RSI indicating price strength</td></tr>
      </tbody>
    </table>
  </div>
  <div class="tab-pane" id="tag_threats">
    <table class="table tl-dataTable m0">
      <tbody>
      </tbody>
    </table>
  </div>
  <div class="tab-pane" id="tag_others">
    <table class="table tl-dataTable m0">
      <thead><tr><th>Stocks with high market cap</th></tr></thead>
      <tbody>
        <tr><td>Nifty 50 constituent</td></tr>
      </tbody>
    </table>
  </div>
</div>
</body></html>
"""


class TestSwotEmptyCategoryTable:
    def test_empty_threats_table_returns_zero_row_frame(self):
        tables = tl.parse_swot_tables(
            SWOT_HTML_WITH_EMPTY_THREATS,
            symbol="RELIANCE",
            source_url="https://trendlyne.com/equity/swot-analysis/1127/RELIANCE/reliance-industries-ltd/",
        )
        assert list(tables.keys()) == [
            "tag_strengths",
            "tag_weakness",
            "tag_opportunity",
            "tag_threats",
            "tag_others",
        ]
        assert len(tables["tag_strengths"]) == 2
        assert len(tables["tag_weakness"]) == 1
        assert len(tables["tag_opportunity"]) == 1
        assert len(tables["tag_others"]) == 1

        threats = tables["tag_threats"]
        assert isinstance(threats, pd.DataFrame)
        assert threats.empty
        assert threats.attrs["bfinance_provenance"] == "trendlyne"
        assert threats.attrs["bfinance_trendlyne_table"] == "tag_threats"
        assert threats.attrs["bfinance_trendlyne_table_index"] == 3
        assert threats.attrs["bfinance_trendlyne_swot_heading"] == ""
        assert "0 fact row(s)" in threats.attrs["bfinance_trendlyne_note"]


# ---------------------------------------------------------------------------
# 2. SmartOptions expiry_dates / default_expiry / auto-resolved option_chain
# ---------------------------------------------------------------------------

EXPIRY_PAYLOAD = {
    "head": {"status": "0", "statusDescription": "success", "responseCode": None},
    "body": {
        "expiryDates": [
            "2026-12-08",
            "2026-12-15",
            "2026-12-22",
            "2026-12-29",
            "2027-01-25",
        ],
        "default_expiry_date": "2026-12-29",
        "exchange": "NSE",
    },
}

MINIMAL_CHAIN_PAYLOAD = {
    "head": {"status": "0", "statusDescription": "success", "responseCode": None},
    "body": {
        "tableHeaders": [
            {"unique_name": "strike_price"},
            {"unique_name": "current_price_call"},
            {"unique_name": "current_price_put"},
            {"unique_name": "delta_calc_call"},
            {"unique_name": "delta_calc_put"},
            {"unique_name": "gamma_calc_call"},
            {"unique_name": "gamma_calc_put"},
            {"unique_name": "vega_calc_call"},
            {"unique_name": "vega_calc_put"},
        ],
        "tableData": [
            [25700.0, 210.5, 195.0, 0.52, -0.48, 0.001, 0.001, 12.4, 12.3],
            [25750.0, 180.0, 215.0, 0.48, -0.52, 0.001, 0.001, 12.1, 12.2],
        ],
        "maxPain": 25750.0,
        "atTheMoney": 25700.0,
        "MWPL": None,
        "expiryLevelPCRValues": {"pcr_oi": 0.91, "pcr_volume": 1.05},
        "stockLevelData": {"currentPrice": 25710.0, "PCR_metrcs": {"total_OI": 100000}},
        "contractLastUpdated": "04 Dec,2026  04:00 PM (IST)",
    },
}


class TestSmartOptionsExpiryResolution:
    def test_parse_expiry_dates_extracts_list_and_default(self):
        parsed = tso.parse_expiry_dates(EXPIRY_PAYLOAD)
        assert parsed["expiry_dates"] == [
            "2026-12-08",
            "2026-12-15",
            "2026-12-22",
            "2026-12-29",
            "2027-01-25",
        ]
        assert parsed["default_expiry_date"] == "2026-12-29"
        assert parsed["exchange"] == "NSE"

    def test_parse_expiry_dates_falls_back_to_first_when_default_missing(self):
        payload = {
            "head": {"status": "0", "statusDescription": "success"},
            "body": {"expiryDates": ["2026-12-08", "2026-12-15"]},
        }
        parsed = tso.parse_expiry_dates(payload)
        assert parsed["default_expiry_date"] == "2026-12-08"

    def test_parse_expiry_dates_rejects_empty_list(self):
        payload = {"head": {"status": "0"}, "body": {"expiryDates": []}}
        with pytest.raises(tle.TrendlyneSchemaError):
            tso.parse_expiry_dates(payload)

    def test_expiry_dates_and_default_expiry_respect_opt_in_gate(self):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            calls.append(str(request.url))
            return httpx.Response(200, json=EXPIRY_PAYLOAD)

        client = tso.SmartOptionsClient(
            transport=httpx.MockTransport(handler),
            min_request_interval_ms=0.0,
            allow_smart_options=False,
        )
        with pytest.raises(tle.TrendlyneSmartOptionsError):
            client.expiry_dates("NIFTY")
        with pytest.raises(tle.TrendlyneSmartOptionsError):
            client.default_expiry("NIFTY")
        assert calls == []

    def test_option_chain_resolves_default_expiry_when_omitted(self):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            calls.append(url)
            if tso.EXPIRY_DATES_PATH in url:
                return httpx.Response(200, json=EXPIRY_PAYLOAD)
            if tso.OPTION_CHAIN_PATH in url:
                return httpx.Response(200, json=MINIMAL_CHAIN_PAYLOAD)
            return httpx.Response(404)

        client = tso.SmartOptionsClient(
            transport=httpx.MockTransport(handler),
            min_request_interval_ms=0.0,
            allow_smart_options=True,
        )
        result = client.option_chain("NIFTY")
        assert result.expiry == "2026-12-29"
        assert len(result.chain) == 4
        assert result.summary["maxPain"] == 25750.0
        assert any("get-expiry-dates" in u and "mtype=options" in u for u in calls)
        assert any("expDate=2026-12-29" in u for u in calls)


# ---------------------------------------------------------------------------
# 3. OHLC fallback to /equity/getStockEoD/{stock_id}/ (close-only, never fabricated)
# ---------------------------------------------------------------------------

SITEMAP_RELIANCE = (
    '<?xml version="1.0" encoding="UTF-8"?>'
    "<urlset>"
    "<url><loc>https://trendlyne.com/equity/1127/RELIANCE/reliance-industries-ltd/</loc></url>"
    "</urlset>"
)

NEXTJS_EQUITY_HTML = (
    '<html><body><script id="__NEXT_DATA__" type="application/json">'
    '{"props":{"pageProps":{"variant":"equity"}}}</script></body></html>'
)

GET_STOCK_EOD_PAYLOAD = {
    "ID": "INE002A01018",
    "code": "RELIANCE",
    "error": "",
    "dates": [
        "2026-12-04T10:01:00+00:00",
        "2026-12-03T10:01:00+00:00",
        "2026-12-02T10:01:00+00:00",
    ],
    "values": [1341.6, 1335.7, 1329.0],
}


class TestOhlcGetStockEoDFallback:
    def test_client_parse_eod_close_never_fabricates_ohlv(self):
        frame = tl.parse_eod_close(
            GET_STOCK_EOD_PAYLOAD,
            "RELIANCE",
            source_url="https://trendlyne.com/equity/getStockEoD/1127/",
            stock_id=1127,
        )
        assert list(frame.columns) == ["Open", "High", "Low", "Close", "Volume"]
        assert list(frame.index.strftime("%Y-%m-%d")) == [
            "2026-12-02",
            "2026-12-03",
            "2026-12-04",
        ]
        assert list(frame["Close"]) == [1329.0, 1335.7, 1341.6]
        for col in ("Open", "High", "Low", "Volume"):
            assert frame[col].isna().all(), f"{col} must stay NaN on close-only EOD"
        assert frame.attrs["bfinance_synthetic_ohlc"] is False
        assert frame.attrs["bfinance_trendlyne_close_only"] is True
        assert frame.attrs["bfinance_trendlyne_ohlc_fallback"] == "getStockEoD"

    def test_trendlyne_client_ohlc_falls_back_to_get_stock_eod(self):
        calls = []

        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            calls.append(url)
            if "equity-sitemap" in url:
                return httpx.Response(200, text=SITEMAP_RELIANCE)
            if "/equity/1127/RELIANCE/" in url:
                return httpx.Response(200, text=NEXTJS_EQUITY_HTML)
            if "/equity/getStockEoD/1127/" in url:
                return httpx.Response(200, json=GET_STOCK_EOD_PAYLOAD)
            return httpx.Response(404)

        client = tl.TrendlyneClient(
            transport=httpx.MockTransport(handler),
            min_request_interval_ms=0.0,
        )
        frame = client.ohlc("RELIANCE")
        assert len(frame) == 3
        assert float(frame["Close"].iloc[-1]) == 1341.6
        assert frame["Open"].isna().all()
        assert frame.attrs["bfinance_trendlyne_close_only"] is True
        assert any("/equity/getStockEoD/1127/" in u for u in calls)

    def test_trendlyne_client_ohlc_reraises_token_error_when_fallback_fails(self):
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "equity-sitemap" in url:
                return httpx.Response(200, text=SITEMAP_RELIANCE)
            if "/equity/1127/RELIANCE/" in url:
                return httpx.Response(200, text=NEXTJS_EQUITY_HTML)
            return httpx.Response(404)

        client = tl.TrendlyneClient(
            transport=httpx.MockTransport(handler),
            min_request_interval_ms=0.0,
        )
        with pytest.raises(tle.TrendlyneTokenError):
            client.ohlc("RELIANCE")

    def test_price_provider_falls_back_to_get_stock_eod_and_narrows(self):
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "equity-sitemap" in url:
                return httpx.Response(200, text=SITEMAP_RELIANCE)
            if "/equity/1127/RELIANCE/" in url:
                return httpx.Response(200, text=NEXTJS_EQUITY_HTML)
            if "/equity/getStockEoD/1127/" in url:
                return httpx.Response(200, json=GET_STOCK_EOD_PAYLOAD)
            return httpx.Response(404)

        provider = pp.PriceProvider(
            transport=httpx.MockTransport(handler),
            min_request_interval_ms=0.0,
        )
        frame = provider.price_history("RELIANCE", start="2026-12-03", end="2026-12-04")
        assert len(frame) == 2
        assert list(frame["Close"]) == [1335.7, 1341.6]
        assert frame["Open"].isna().all()
        assert frame.attrs["bfinance_synthetic_ohlc"] is False
        assert frame.attrs["bfinance_sources_close_only"] is True

    def test_price_provider_reraises_token_error_when_fallback_fails(self):
        def handler(request: httpx.Request) -> httpx.Response:
            url = str(request.url)
            if "equity-sitemap" in url:
                return httpx.Response(200, text=SITEMAP_RELIANCE)
            if "/equity/1127/RELIANCE/" in url:
                return httpx.Response(200, text=NEXTJS_EQUITY_HTML)
            return httpx.Response(404)

        provider = pp.PriceProvider(
            transport=httpx.MockTransport(handler),
            min_request_interval_ms=0.0,
        )
        with pytest.raises(UpstreamServiceError, match="no OHLC token"):
            provider.price_history("RELIANCE")


# ---------------------------------------------------------------------------
# 4. Fundamentals JSON XHR + Accept: application/json header negotiation
# ---------------------------------------------------------------------------


class TestFundamentalsJsonHeaders:
    @pytest.mark.asyncio
    async def test_json_route_sends_xhr_and_json_accept_headers(self):
        recorded_headers = []

        class RecordingClient:
            async def get(self, url, headers=None, timeout=None):
                recorded_headers.append((url, dict(headers or {})))
                if "balance-sheet" in url:
                    return httpx.Response(
                        200,
                        text=(
                            '<main id="fundamental_tables" data-tablesurl='
                            '"https://trendlyne.com/fundamentals/get-fundamental_results-v2/1127/TOK==/">'
                            "</main>"
                        ),
                    )
                if "get-fundamental_results-v2" in url:
                    # Simulate DRF content negotiation: return HTML unless Accept prefers JSON
                    # and X-Requested-With is XMLHttpRequest.
                    accept = (headers or {}).get("Accept", "")
                    xhr = (headers or {}).get("X-Requested-With", "")
                    if "application/json" not in accept or xhr != "XMLHttpRequest":
                        return httpx.Response(
                            200,
                            text="<!DOCTYPE html><html><title>Django REST framework</title></html>",
                            headers={"content-type": "text/html; charset=utf-8"},
                        )
                    return httpx.Response(
                        200,
                        text=json.dumps({"head": {"status": "0"}, "body": {"quarterlyOrder": ["Sep 2026"]}}),
                        headers={"content-type": "application/json"},
                    )
                return httpx.Response(404)

        index = {
            "RELIANCE": ff.FundamentalsPage(
                symbol="RELIANCE", stock_id=1127, slug="reliance-industries-ltd"
            )
        }
        payload = await ff.fetch_fundamentals_json(
            "RELIANCE",
            client=RecordingClient(),
            index=index,
            min_request_interval_ms=0.0,
        )
        assert payload["head"]["status"] == "0"
        assert payload["body"]["quarterlyOrder"] == ["Sep 2026"]

        shell_hdrs = next(h for u, h in recorded_headers if "balance-sheet" in u)
        json_hdrs = next(h for u, h in recorded_headers if "get-fundamental_results-v2" in u)
        assert "X-Requested-With" not in shell_hdrs
        assert json_hdrs["X-Requested-With"] == "XMLHttpRequest"
        assert json_hdrs["Accept"].startswith("application/json")
        assert json_hdrs["Referer"].endswith("/fundamentals/financials/1127/RELIANCE/reliance-industries-ltd/")
