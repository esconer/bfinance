"""Offline unit tests for Pass 3B: Screener.in embedded peers and AMFI monthly discovery."""

from __future__ import annotations

import json
import pytest
import httpx

from bfinance.flows import (
    AMFI_MONTHLY_INDEX_URL,
    HttpResult,
    MutualFundClient,
    parse_amfi_monthly_index,
)
from bfinance.screener.client import (
    ScreenerClient,
    _has_embedded_peers_table,
    extract_company_id,
    extract_warehouse_id,
)
from bfinance.screener.parser import ScreenerHTMLParser
from bfinance.utils.exceptions import ParsingError


# ---------------------------------------------------------------------------
# Screener.in embedded peers fixtures (matching live 2026 DOM shapes)
# ---------------------------------------------------------------------------

_STANDARD_EMBEDDED_PEERS_HTML = """
<html><body>
<div id="company-info" data-company-id="2726" data-warehouse-id="6598251"></div>
<h1>Reliance Industries Ltd</h1>
<ul id="top-ratios">
  <li><span class="name">Market Cap</span><span class="value">₹ 18,16,681 Cr.</span></li>
  <li><span class="name">Current Price</span><span class="value">₹ 1,342</span></li>
</ul>
<section id="peers">
  <div id="peers-table-placeholder">
    <table class="data-table">
      <thead>
        <tr>
          <th class="text">Company</th>
          <th><span class="has-tooltip"><span>Rs.</span><br/><span>CMP</span><span class="tooltip">Current Price</span></span></th>
          <th><span class="has-tooltip"><span>P/E</span><span class="tooltip">Price to Earning</span></span></th>
          <th><span class="has-tooltip"><span>Rs.Cr.</span><br/><span>Mar Cap</span><span class="tooltip">Market Capitalization</span></span></th>
          <th><span class="has-tooltip"><span>Div Yld</span><span class="tooltip">Dividend yield</span></span></th>
          <th><span class="has-tooltip"><span>Rs.Cr.</span><br/><span>NP Qtr</span><span class="tooltip">Net Profit</span></span></th>
          <th><span class="has-tooltip"><span>Qtr Profit Var</span><span class="tooltip">YOY</span></span></th>
          <th><span class="has-tooltip"><span>Rs.Cr.</span><br/><span>Sales Qtr</span><span class="tooltip">Sales</span></span></th>
          <th><span class="has-tooltip"><span>Qtr Sales Var</span><span class="tooltip">YOY</span></span></th>
          <th><span class="has-tooltip"><span>ROCE</span><span class="tooltip">Return on capital employed</span></span></th>
        </tr>
      </thead>
      <tbody>
        <tr data-row-company-id="2726">
          <td class="text">Reliance Industries</td>
          <td>1,342</td><td>22.1</td><td>18,16,681</td><td>0.45%</td><td>29,550</td><td>41%</td><td>3,30,601</td><td>30%</td><td>10%</td>
        </tr>
        <tr data-row-company-id="1448">
          <td class="text"><a href="/company/IOC/consolidated/">I O C L</a></td>
          <td>144</td><td>4.3</td><td>2,03,798</td><td>5.72%</td><td>22,503</td><td>174%</td><td>2,53,967</td><td>42%</td><td>19%</td>
        </tr>
        <tr>
          <td class="text">Median: 6 Co.</td>
          <td>336</td><td>7.9</td><td>1,04,001</td><td>5.28%</td><td>4,244</td><td>107%</td><td>1,41,744</td><td>38%</td><td>20%</td>
        </tr>
      </tbody>
    </table>
  </div>
</section>
</body></html>
"""

_KEY_INSIGHTS_EMBEDDED_PEERS_HTML = """
<html><body>
<div id="company-info" data-company-id="1298" data-warehouse-id="6596237"></div>
<h1>HDFC Bank Ltd</h1>
<ul id="top-ratios">
  <li><span class="name">Market Cap</span><span class="value">₹ 13,31,425 Cr.</span></li>
  <li><span class="name">Current Price</span><span class="value">₹ 862</span></li>
</ul>
<section id="peers">
  <div id="peers-table-placeholder">
    <table class="data-table">
      <thead>
        <tr>
          <th class="text"><div class="wrap-to-column">Private &amp; PSU banks</div></th>
          <th data-column-group="key-insights">GNPA</th>
          <th data-column-group="key-insights">CASA</th>
          <th><span class="has-tooltip"><span>Rs.</span><br/><span>CMP</span><span class="tooltip">Current Price</span></span></th>
          <th><span class="has-tooltip"><span>P/E</span><span class="tooltip">Price to Earning</span></span></th>
          <th><span class="has-tooltip"><span>Rs.Cr.</span><br/><span>Mar Cap</span><span class="tooltip">Market Capitalization</span></span></th>
          <th><span class="has-tooltip"><span>Div Yld</span><span class="tooltip">Dividend yield</span></span></th>
          <th><span class="has-tooltip"><span>Rs.Cr.</span><br/><span>NP Qtr</span><span class="tooltip">Net Profit</span></span></th>
          <th><span class="has-tooltip"><span>Qtr Profit Var</span><span class="tooltip">YOY</span></span></th>
          <th><span class="has-tooltip"><span>Rs.Cr.</span><br/><span>Sales Qtr</span><span class="tooltip">Sales</span></span></th>
          <th><span class="has-tooltip"><span>Qtr Sales Var</span><span class="tooltip">YOY</span></span></th>
          <th><span class="has-tooltip"><span>ROCE</span><span class="tooltip">Return on capital employed</span></span></th>
        </tr>
      </thead>
      <tbody>
        <tr data-row-company-id="1298">
          <td class="text">
            <div>
              HDFC Bank
              <span class="has-tooltip">
                <span class="tooltip">Largest private bank blurb</span>
              </span>
            </div>
          </td>
          <td>1.11% <a href="https://www.bseindia.com/stockinfo/AnnPdfOpen.aspx?Pname=test.pdf">Source</a></td>
          <td>32% <a href="/company/HDFCBANK/consolidated/#source">Source</a></td>
          <td>862</td><td>16.6</td><td>13,31,425</td><td>1.51%</td><td>21,537</td><td>6%</td><td>95,132</td><td>9%</td><td>7%</td>
        </tr>
        <tr data-row-company-id="1384">
          <td class="text">
            <div>
              <a href="/company/ICICIBANK/consolidated/">ICICI Bank</a>
              <span class="has-tooltip">
                <span class="tooltip">Premium margin peer blurb</span>
              </span>
            </div>
          </td>
          <td>1.20%</td>
          <td>36%</td>
          <td>1,663</td><td>20.3</td><td>11,98,570</td><td>0.72%</td><td>17,389</td><td>22%</td><td>55,992</td><td>16%</td><td>7%</td>
        </tr>
        <tr>
          <td class="text">Median: 12 Co. <a data-toggle-all-peers="show" href="#">Show all 12</a></td>
          <td></td><td></td>
          <td>443</td><td>15.8</td><td>1,54,712</td><td>0.53%</td><td>5,713</td><td>31%</td><td>31,770</td><td>13%</td><td>6%</td>
        </tr>
      </tbody>
    </table>
  </div>
</section>
</body></html>
"""


def test_screener_id_and_embedded_peers_helpers():
    assert extract_company_id(_STANDARD_EMBEDDED_PEERS_HTML) == 2726
    assert extract_warehouse_id(_STANDARD_EMBEDDED_PEERS_HTML) == 6598251
    assert _has_embedded_peers_table(_STANDARD_EMBEDDED_PEERS_HTML) is True
    assert _has_embedded_peers_table("<section id='peers'><div id='peers-table-placeholder'></div></section>") is False


def test_screener_parser_extracts_standard_embedded_peers():
    parser = ScreenerHTMLParser()
    profile = parser.parse_full_profile(
        symbol="RELIANCE",
        company_id=2726,
        main_html=_STANDARD_EMBEDDED_PEERS_HTML,
        peers_html=None,
    )
    assert len(profile.peers) == 3
    assert profile.peers[0].name == "Reliance Industries"
    assert profile.peers[0].rank == 1
    assert profile.peers[0].cmp == pytest.approx(1342.0)
    assert profile.peers[0].market_cap_cr == pytest.approx(1816681.0)
    assert profile.peers[0].roce == pytest.approx(10.0)

    assert profile.peers[1].name == "I O C L"
    assert profile.peers[1].symbol == "IOC"
    assert profile.peers[1].pe == pytest.approx(4.3)
    assert profile.peers[2].name == "Median: 6 Co."


def test_screener_parser_extracts_key_insights_embedded_peers_without_tooltip_noise():
    parser = ScreenerHTMLParser()
    profile = parser.parse_full_profile(
        symbol="HDFCBANK",
        company_id=1298,
        main_html=_KEY_INSIGHTS_EMBEDDED_PEERS_HTML,
        peers_html=None,
    )
    assert len(profile.peers) == 3

    # Self row: tooltip text stripped, BSE PDF link in key-insights cell NOT mistaken for symbol
    assert profile.peers[0].name == "HDFC Bank"
    assert profile.peers[0].symbol == "HDFCBANK"
    assert profile.peers[0].cmp == pytest.approx(862.0)
    assert profile.peers[0].pe == pytest.approx(16.6)
    assert profile.peers[0].market_cap_cr == pytest.approx(1331425.0)
    assert profile.peers[0].roce == pytest.approx(7.0)

    # Peer row: clean company name, exact symbol, shifted financial columns aligned
    assert profile.peers[1].name == "ICICI Bank"
    assert profile.peers[1].symbol == "ICICIBANK"
    assert profile.peers[1].cmp == pytest.approx(1663.0)
    assert profile.peers[1].pe == pytest.approx(20.3)
    assert profile.peers[1].roce == pytest.approx(7.0)

    # Median row: "Show all 12" toggle link text stripped
    assert profile.peers[2].name == "Median: 12 Co."
    assert profile.peers[2].cmp == pytest.approx(443.0)


@pytest.mark.asyncio
async def test_screener_client_skips_legacy_peers_endpoint_when_embedded(monkeypatch):
    called_urls = []

    def handler(request: httpx.Request) -> httpx.Response:
        called_urls.append(str(request.url))
        if request.url.path == "/company/HDFCBANK/consolidated/":
            return httpx.Response(200, text=_KEY_INSIGHTS_EMBEDDED_PEERS_HTML)
        return httpx.Response(405, text="")

    transport = httpx.MockTransport(handler)
    real_async_client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda *args, **kwargs: real_async_client(
            transport=transport, timeout=kwargs.get("timeout", 15.0)
        ),
    )

    client = ScreenerClient(cache=None, min_request_interval_ms=0)
    profile = await client.get_company_profile("HDFCBANK")

    assert called_urls == ["https://www.screener.in/company/HDFCBANK/consolidated/"]
    assert len(profile.peers) == 3
    assert profile.peers[1].symbol == "ICICIBANK"


# ---------------------------------------------------------------------------
# AMFI Monthly AUM Discovery tests
# ---------------------------------------------------------------------------

_SAMPLE_MONTHLY_DATA = [
    {
        "Year": "April 2026-March 2027",
        "Pages": [
            {
                "Title": "October 2026",
                "month": "10",
                "year": "2026",
                "pdf_url": "https://portal.amfiindia.com/spages/amoct2026repo.pdf",
                "excel_url": "https://portal.amfiindia.com/spages/amoct2026repo.xls",
                "financial_year": "April 2026-March 2027",
            },
            {
                "Title": "September 2026",
                "month": "09",
                "year": "2026",
                "pdf_url": "https://portal.amfiindia.com/spages/amsep2026repo.pdf",
                "excel_url": "https://portal.amfiindia.com/spages/amsep2026repo.xls",
                "financial_year": "April 2026-March 2027",
            },
        ],
    },
    {
        "Year": "April 2000-March 2001",
        "Pages": [
            {
                "Title": "January 2001",
                "month": "01",
                "year": "2001",
                "pdf_url": "https://portal.amfiindia.com/spages/amjan2001repo.pdf",
                "excel_url": None,
                "financial_year": "April 2000-March 2001",
            }
        ],
    },
]


def _build_amfi_next_html(monthly_data) -> bytes:
    rsc_line = '5:["$","$L17",null,' + json.dumps({"monthlyData": monthly_data}) + "]\n"
    escaped = json.dumps(rsc_line)  # produces quoted JSON string
    html = (
        "<!DOCTYPE html><html><head></head><body>"
        f"<script>self.__next_f.push([1,{escaped}])</script>"
        "</body></html>"
    )
    return html.encode("utf-8")


def _build_amfi_raw_rsc(monthly_data) -> bytes:
    return (
        '1:I[123,[],"Client"]\n'
        '5:["$","$L17",null,' + json.dumps({"monthlyData": monthly_data}) + "]\n"
    ).encode("utf-8")


def test_parse_amfi_monthly_index_from_next_html_and_raw_rsc():
    for payload in (_build_amfi_next_html(_SAMPLE_MONTHLY_DATA), _build_amfi_raw_rsc(_SAMPLE_MONTHLY_DATA)):
        frame = parse_amfi_monthly_index(payload, source_url=AMFI_MONTHLY_INDEX_URL)
        assert len(frame) == 3
        assert int(frame["HasWorkbook"].sum()) == 2
        assert frame.iloc[-1]["Title"] == "October 2026"
        assert frame.iloc[-1]["ExcelUrl"] == "https://portal.amfiindia.com/spages/amoct2026repo.xls"
        assert frame.attrs["bfinance_source_url"] == AMFI_MONTHLY_INDEX_URL


def test_parse_amfi_monthly_index_rejects_html_without_monthly_data():
    with pytest.raises(ParsingError):
        parse_amfi_monthly_index("<html><body>No data here</body></html>", source_url="u")


def test_mutual_fund_client_auto_discovers_live_url_when_omitted():
    seen_urls = []
    html_bytes = _build_amfi_next_html(_SAMPLE_MONTHLY_DATA)

    def stub_transport(url: str) -> HttpResult:
        seen_urls.append(url)
        return HttpResult(url=url, status=200, content=html_bytes, content_type="text/html")

    client = MutualFundClient(transport=stub_transport, cache=None)
    index = client.monthly_index()
    assert seen_urls == [AMFI_MONTHLY_INDEX_URL]
    assert len(index) == 3
    assert index.iloc[-1]["ExcelUrl"] == "https://portal.amfiindia.com/spages/amoct2026repo.xls"

    latest = client.latest_workbook_url()
    assert latest == "https://portal.amfiindia.com/spages/amoct2026repo.xls"


def test_mutual_fund_client_still_honors_explicit_url():
    seen_urls = []
    json_bytes = json.dumps(_SAMPLE_MONTHLY_DATA).encode("utf-8")

    def stub_transport(url: str) -> HttpResult:
        seen_urls.append(url)
        return HttpResult(url=url, status=200, content=json_bytes, content_type="application/json")

    client = MutualFundClient(transport=stub_transport, cache=None)
    index = client.monthly_index(url="https://example.test/custom-amfi.json")
    assert seen_urls == ["https://example.test/custom-amfi.json"]
    assert len(index) == 3
