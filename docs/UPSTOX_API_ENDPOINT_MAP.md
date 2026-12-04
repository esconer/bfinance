# Upstox API endpoint map — live-verified 2026-11-24

Scope: the two historical-candle endpoints used by `src/bfinance/sources/upstox.py` (V2 and V3), the
full candle/quote surface around them, and the other public data families worth knowing about.
Everything marked **LIVE** was probed from this repo on 2026-11-24 with plain `curl`/`urllib` and no
credentials; everything marked **DOC** comes from the official developer documentation.

Primary sources:
- <https://upstox.com/developer/api-documentation/api-overview>
- <https://upstox.com/developer/api-documentation/llms.txt> (complete endpoint index)
- <https://upstox.com/developer/api-documentation/v3/get-historical-candle-data>
- <https://upstox.com/developer/api-documentation/announcements/deprecation-notice-v2>
- <https://upstox.com/developer/api-documentation/rate-limiting>

---

## 1. The two candle endpoints (the ones in `.scratch/docs` / `upstox.py`)

| | V2 (current `upstox.py`) | V3 (target) |
|---|---|---|
| Path template | `/v2/historical-candle/{key}/{interval}/{to}/{from}` | `/v3/historical-candle/{key}/{unit}/{interval}/{to}/{from}` |
| Concrete daily URL | `.../day/2026-11-24/2026-11-01` | `.../days/1/2026-11-24/2026-11-01` |
| Interval vocabulary | `1minute`, `30minute`, `day`, `week`, `month` | `minutes/{1..300}`, `hours/{1..5}`, `days/1`, `weeks/1`, `months/1` |
| Optional `from_date` | yes | yes |
| Response | `{"status":"success","data":{"candles":[[ts,O,H,L,C,V,OI],...]}}`, newest-first | identical |
| Auth header | not sent | DOC recommends `Authorization: Bearer ...`; **LIVE: ignored** for this endpoint |
| Deprecation | listed as deprecated in the official notice | replacement |

**LIVE**: both returned `HTTP 200`, `status: success`, identical 7-element candle arrays for
`NSE_EQ|INE002A01018`. V2 is *not* actually switched off — migration is safe but not forced.

**LIVE trap**: V2 interprets `day`, `week`, `month`; V3 interprets them as **invalid units**
(`UDAPI1146`). V3 `days/1` on V2 and V2 `day` on V3 both 404/400. The two path grammars are not
interchangeable.

---

## 2. V3 historical candle — measured contract

### Units and intervals

| Unit | Accepted interval (LIVE) | DOC limit | Data floor (DOC) | Window cap (LIVE) |
|---|---|---|---|---|
| `minutes` | 1–300 (probed 1,2,3,5,10,15,16,30,60,120,300; 301 → `UDAPI1147`) | 1…300 | Jan 2022 | ≤15m: ~1 calendar month (32 d OK, 35 d rejected); >15m: 1 quarter |
| `hours` | 1–5 (6,7 → `UDAPI1147`; 24 → `UDAPI1147`) | 1…5 | Jan 2022 | 1 quarter |
| `days` | 1 only | 1 | Jan 2000 | **exactly 10 calendar years** (3653 d OK, 3654 d → `UDAPI1148`) |
| `weeks` | 1 only | 1 | Jan 2000 | full history to date — but `from` must be ≥ `2000-01-01` |
| `months` | 1 only | 1 | Jan 2000 | same as weeks |

- `weeks/1` and `months/1` with `from=2000-01-01` returned the entire history (1404 weekly / 323
  monthly bars) in **one** call — DOC's "no limit" is real, but a pre-2000 `from` yields
  `UDAPI1148` for these units.
- By contrast `days/1` with `from=1995-01-01, to=2005-01-01` is silently clamped to the 2000-01-03
  first bar and returns 200. **The units disagree on how they treat pre-2000 dates.**
- Omitting `from_date` is legal: for `days/1` it implicitly means **`to - 10 years`**
  (`.../days/1/2026-11-24` → 2480 bars from 2016-11-23).
- Future `to_date` is silently capped at the latest available trading day; `to = 2000-01-01`
  returns `status: success` with zero candles.
- `to < from`, malformed dates (`dd-mm-yyyy`, embedded time) → `UDAPI1015`.
- Missing dates / extra path segments → `404 UDAPI100060`.
- `POST` → `400 UDAPI10000`; `Accept` header is optional; raw `|` and `%7C` both work.

### Instrument keys accepted (LIVE)

| Key | Result |
|---|---|
| `NSE_EQ|INE002A01018` (equity) | 200, split/bonus-adjusted OHLCV |
| `NSE_EQ|INF204KB14I2` (ETF) | 200 daily, weekly **and** minute bars |
| `BSE_EQ|INE002A01018` | 200, but **BSE prices** differ from NSE (1352.5 vs 1351.0) |
| `NSE_INDEX|Nifty 50` | 200, `Volume = 0` |
| `NSE_INDEX|India VIX` | 200 |
| `NSE_INDEX|Nifty Bank Index` | `UDAPI100011 Invalid Instrument key` (DOC's example name is wrong) |
| `GLOBAL_INDEX|SGX NIFTY` (GIFT NIFTY) | 200 (the display name `GIFT NIFTY` is *not* the key) |
| `GLOBAL_INDEX|DOW JONES` | `UDAPI100011` — use the exact key from `global.json.gz` |
| `NSE_EQ|INVALID`, empty ISIN, lowercase segment | `UDAPI100011` / `UDAPI1021` |

Global/India-VIX keys come from
<https://assets.upstox.com/market-quote/instruments/exchange/global.json.gz>.

### Error envelope

```json
{"status":"error","errors":[{"errorCode":"UDAPI1148","message":"Invalid date range",
 "propertyPath":null,"invalidValue":null,"error_code":"UDAPI1148",
 "property_path":null,"invalid_value":null}]}
```

Codes observed live: `UDAPI100011` bad instrument, `UDAPI1021` bad key format, `UDAPI1146` invalid
unit, `UDAPI1147` invalid interval, `UDAPI1148` invalid date range, `UDAPI1015` bad/reversed date,
`UDAPI100036` invalid input (non-numeric interval), `UDAPI100060` not found, `UDAPI10000` unsupported
method, `UDAPI100050` invalid token.

### Response parsing

`data` contains only `candles`. Each candle is `[timestamp, O, H, L, C, Volume, OI]` — seven
elements, newest first, `OI = 0` for cash instruments. Daily/weekly/monthly timestamps are
`YYYY-MM-DDT00:00:00+05:30`; minute/hour bars carry a real clock time. The existing
`pd.to_datetime(...).dt.tz_localize(None).dt.normalize()` parsing in `upstox.py` is correct for
daily bars but would collapse intraday bars onto dates if those units were ever exposed.

### Price basis (measured, not assumed)

| Instrument | Boundary | Upstox close | Reference |
|---|---|---|---|
| ITC demerger | 2025-01-03 | **481.60** (raw) | demerger-adjusted ≈ 463.74 |
| HDFCBANK 1:1 bonus | 2025-01-03 | **874.60** (adjusted) | raw ≈ 1749 |

→ Upstox adjusts splits/bonuses but **not** demergers. `Basis.SPLIT_ADJUSTED` remains the correct
label; ITC will show a genuine discontinuity at the 2025-01-06 ex-date.

---

## 3. Intraday endpoints

| Endpoint | LIVE |
|---|---|
| `/v3/historical-candle/intraday/{key}/{unit}/{interval}` | `200`, `candles: []` without a token |
| `/v2/historical-candle/intraday/{key}/1minute` | `200`, `candles: []` without a token |

DOC path examples use `minutes/1`, `minutes/3`, `minutes/5`, `minutes/15`, `minutes/30`,
`hours/1`, `hours/2`, `days/1`. Unlike historical candles, the live intraday response needs a token
to contain data.

---

## 4. Rest of the public endpoint surface (DOC path + LIVE auth status)

| Family | Endpoint | LIVE without token |
|---|---|---|
| OHLC quotes V3 | `GET /v3/market-quote/ohlc?instrument_key=...` | `401 UDAPI100050` |
| LTP quotes V3 | `GET /v3/market-quote/ltp?instrument_key=...` | `401 UDAPI100050` |
| Full quotes V3 | `GET /v3/market-quote/quotes?instrument_key=...` | `401 UDAPI100050` |
| OHLC / LTP / Full quotes V2 | `/v2/market-quote/{ohlc,ltp,quotes}` | `401 UDAPI100050` |
| Market holidays | `GET /v2/market/holidays` | **200** (no auth) |
| Market timings | `GET /v2/market/timings/{date}` | **200** (no auth) |
| Exchange status | `GET /v2/market/status/{exchange}` | `401` |
| Instrument search | `GET /v2/instruments/search?q=...` | `401` |
| Fundamentals | `GET /v2/fundamentals/{isin}/{corporate-actions,key-ratios,company-profile,...}` | `401` |
| News | `GET /v2/news?instrument_key=...` | `401` |
| Option chain / contracts | `GET /v2/option/contract`, `/v2/option/chain` | `401` |
| Expired instruments | `GET /v2/expired-instruments/historical-candle/{key}/{interval}/{to}/{from}` | `401` |
| Market information (FII/DII/OI/PCR/max-pain) | `/v2/...` | `401` |
| Portfolio / user | `GET /v2/user/profile`, holdings, positions | `401` |
| WebSocket feeds | `/v3/get-market-data-feed`, `/v2/get-market-data-feed` | token required |
| Sandbox | `https://sandbox.upstox.com/v2/order/place` | sandbox token |

The historical-candle endpoints are the notable exception: they currently serve data with no
Authorization header at all, even though the official sample request includes one. All other
market-data families above enforce the token.

### Token model (DOC)

- **Analytics Token**: long-lived, **1-year** validity, read-only, no daily OAuth refresh; one per
  account; covers Market Data + Realtime/Streaming, and (from a registered static IP) read-only
  Portfolio and Account & Funds.
- **Standard access token**: regenerated daily via OAuth; required for trading/order APIs.
- Sandbox uses a separate token and supports place/modify/cancel only.

---

## 5. Rate limits & stress behaviour

Official (DOC, per-API per-user):

| Category | /sec | /min | /30 min |
|---|---|---|---|
| Other standard APIs (includes historical candles) | 50 | 500 | 2000 |
| Order placement — regular algo | 10 | 500 | 2000 |
| Order placement — SEBI-registered algo | 50 | 500 | 2000 |
| Payout request/modify/cancel | — | 10 | 300 |
| IPO apply | 1 | 10 | 300 |
| TOTP login | 1 | 10 | 60 |

Measured (LIVE):

- 30 sequential requests with no pacing: all 200, ≈0.24 s/request, no 429.
- 60 simultaneous requests (20 workers): all 200 — but subsequent requests from the same client
  began returning **Cloudflare `403 Error 1010`** until retried with a normal browser-like
  request. Aggressive concurrency is punished at the CDN layer, not with a clean Upstox 429.
- The existing `pace_host_async(..., 150 ms)` pacer in `upstox.py` keeps traffic far below the
  published 50 req/s ceiling; keep it.

---

## 6. Consequences for `src/bfinance/sources/upstox.py`

1. Replace `/v2/.../day/` with `/v3/.../days/1/`.
2. `_MAX_WINDOW_YEARS`: `4 → 10`; existing `date(cur_start.year + N - 1, 12, 31)` chunking stays
   inside the 10-year cap.
3. Floor: `date(2008, 1, 1) → date(2000, 1, 1)`.
4. **Fix the real latent bug**: line ~129 treats any `400` as an empty window, so `UDAPI100011`
   (bad ISIN) and `UDAPI1148` (range >10y) become a misleading `TickerNotFoundError`. Check
   `resp.json().get("status") == "success"` and surface `errors[].message` as
   `UpstreamServiceError`.
5. Token support is optional for this endpoint today; adding `UPSTOX_ACCESS_TOKEN` as a forwarded
   header is harmless and future-proofs a stricter deployment. A `401` should map explicitly to
   `UpstreamServiceError`.
6. `_resolve_isin_async()` already exists and is used by `price_history_async()` — the "blocking
   sync call" bug listed in `.scratch/24-11-26/p3.txt` is already fixed in the current file.
7. Keep `price_basis = SPLIT_ADJUSTED`; do not claim demerger adjustment.

Reproducible probe scripts: `/tmp/opencode/stress_upstox.py`, `deep_upstox.py`, `edge_upstox.py`,
`discover_upstox.py`, `limits_upstox.py`.
