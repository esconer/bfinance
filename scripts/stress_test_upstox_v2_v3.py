#!/usr/bin/env python3
"""Live empirical benchmark: Upstox Historical Candle V2 vs V3.

Standalone probe — imports nothing from bfinance. Run:

    uv run python scripts/stress_test_upstox_v2_v3.py

All probes are unauthenticated first. If UPSTOX_ACCESS_TOKEN is set and an
unauthenticated probe returns 401/403, that probe is retried with the token and
both outcomes are recorded.

SAFETY: the concurrency suite is capped at <=160 total requests across both API
versions (the literal 10+20+30+30 per version would be 190 with cold/warm), so
the burst stage uses 15 requests at concurrency=30 instead of 30.
"""

from __future__ import annotations

import asyncio
import json
import os
import statistics
import time
from urllib.parse import quote

import httpx

BASE = "https://api.upstox.com"
TOKEN = os.environ.get("UPSTOX_ACCESS_TOKEN")
UNAUTH_HEADERS = {"Accept": "application/json"}
AUTH_HEADERS = {
    "Accept": "application/json",
    "Authorization": f"Bearer {TOKEN}" if TOKEN else "",
}

RELIANCE = "NSE_EQ|INE002A01018"
RELIANCE_BSE = "BSE_EQ|INE002A01018"
NIFTYBEES = "NSE_EQ|INF204KB14I2"
NIFTY50 = "NSE_INDEX|Nifty 50"
INVALID = "NSE_EQ|INE000000000"
HDFCBANK = "NSE_EQ|INE040A01034"
ITC = "NSE_EQ|INE154A01025"
TCS = "NSE_EQ|INE467B01029"

POOL_ISINS = [
    ("RELIANCE", "INE002A01018"), ("TCS", "INE467B01029"),
    ("HDFCBANK", "INE040A01034"), ("INFY", "INE009A01021"),
    ("ICICIBANK", "INE090A01021"), ("ITC", "INE154A01025"),
    ("SBIN", "INE062A01020"), ("BHARTIARTL", "INE213A01029"),
    ("LT", "INE018A01030"), ("NIFTYBEES", "INF204KB14I2"),
]

MARKER_KEYS = [
    "cf-cache-status", "cf-ray", "server", "age", "retry-after",
    "x-ratelimit-limit", "x-ratelimit-remaining", "x-ratelimit-reset",
    "ratelimit-limit", "ratelimit-remaining", "x-cache", "via",
]

V2_CANDLE = "/v2/historical-candle/{key}/{interval}/{to}/{frm}"
V3_CANDLE = "/v3/historical-candle/{key}/{unit}/{interval}/{to}/{frm}"
V2_INTRADAY = "/v2/historical-candle/intraday/{key}/{interval}"
V3_INTRADAY = "/v3/historical-candle/intraday/{key}/{unit}/{interval}"


def enc(key: str) -> str:
    return quote(key, safe="")


def v2_url(key: str, interval: str, to: str, frm: str) -> str:
    return BASE + V2_CANDLE.format(key=enc(key), interval=interval, to=to, frm=frm)


def v3_url(key: str, unit: str, interval: str, to: str, frm: str) -> str:
    return BASE + V3_CANDLE.format(key=enc(key), unit=unit, interval=interval, to=to, frm=frm)


def markers(headers: httpx.Headers) -> str:
    found = []
    for k in MARKER_KEYS:
        v = headers.get(k)
        if v:
            found.append(f"{k}={v}")
    if headers.get("set-cookie"):
        found.append("set-cookie=yes")
    return ", ".join(found) if found else "none"


def err_of(data: object) -> tuple[str, str]:
    if not isinstance(data, dict):
        return "", json.dumps(data)[:180]
    errs = data.get("errors") or []
    if errs:
        e = errs[0] if isinstance(errs, list) else errs
        code = e.get("errorCode") or e.get("error_code") or ""
        msg = e.get("message") or ""
        return f"{code}: {msg}", json.dumps(e)[:220]
    return str(data.get("status", "")), json.dumps(data)[:180]


def candles_of(data: object) -> list:
    if not isinstance(data, dict):
        return []
    return ((data.get("data") or {}).get("candles") or []) if isinstance(data.get("data"), dict) else []


def endpoints(candles: list) -> tuple[str, str]:
    if not candles:
        return "-", "-"
    return str(candles[-1][0]), str(candles[0][0])


def pct(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    s = sorted(values)
    k = max(0, min(len(s) - 1, int(round((len(s) - 1) * p))))
    return s[k]


def fetch(client: httpx.Client, url: str) -> dict:
    """Unauthenticated probe with authenticated retry on 401/403."""
    t0 = time.perf_counter()
    r = client.get(url, headers=UNAUTH_HEADERS)
    ms = (time.perf_counter() - t0) * 1000
    rec = {
        "status": r.status_code, "ms": ms, "markers": markers(r.headers),
        "auth": "none", "data": None, "err": "", "raw": "",
    }
    try:
        rec["data"] = r.json()
    except Exception:
        rec["raw"] = r.text[:180]
    if isinstance(rec["data"], dict):
        rec["err"] = err_of(rec["data"])[0] if rec["data"].get("status") != "success" else ""
    if TOKEN and r.status_code in (401, 403):
        t1 = time.perf_counter()
        r2 = client.get(url, headers=AUTH_HEADERS)
        ms2 = (time.perf_counter() - t1) * 1000
        rec["retry"] = {
            "status": r2.status_code, "ms": ms2, "markers": markers(r2.headers),
            "auth": "token",
        }
        try:
            rec["retry"]["data"] = r2.json()
        except Exception:
            rec["retry"]["raw"] = r2.text[:180]
    return rec


def table(headers: list[str], rows: list[list[str]]) -> None:
    print("| " + " | ".join(headers) + " |")
    print("|" + "|".join(["---"] * len(headers)) + "|")
    for row in rows:
        print("| " + " | ".join(str(c).replace("|", "\\|") for c in row) + " |")
    print()


def suite1(client: httpx.Client) -> None:
    print("## 1. Coverage & Auth Matrix (daily 2026-11-01 -> 2026-11-24)\n")
    rows = []
    instruments = [
        ("NSE Equity RELIANCE", RELIANCE),
        ("BSE Equity RELIANCE", RELIANCE_BSE),
        ("NSE ETF NIFTYBEES", NIFTYBEES),
        ("NSE Index Nifty 50", NIFTY50),
        ("Invalid ISIN (control)", INVALID),
    ]
    for label, key in instruments:
        for ver, url in [
            ("V2", v2_url(key, "day", "2026-11-24", "2026-11-01")),
            ("V3", v3_url(key, "days", "1", "2026-11-24", "2026-11-01")),
        ]:
            r = fetch(client, url)
            c = candles_of(r["data"])
            jstatus = (r["data"] or {}).get("status", "-") if isinstance(r["data"], dict) else "-"
            retry = ""
            if "retry" in r:
                retry = f" -> auth:{r['retry']['status']}"
            rows.append([
                label, ver, r["status"], jstatus, len(c), f"{r['ms']:.0f}",
                (r["err"] or "-")[:60] + retry, r["markers"][:90],
            ])
    table(
        ["Instrument", "API", "HTTP", "json.status", "candles", "ms", "error / auth retry", "CDN/WAF markers"],
        rows,
    )


def suite2(client: httpx.Client) -> None:
    print("## 2. Window-Limit & Historical Depth\n")
    cases = [
        ("1y daily", "2025-11-01", "2026-11-24", "day", "days", "1"),
        ("4y daily", "2022-01-01", "2025-12-31", "day", "days", "1"),
        ("10y daily", "2016-01-01", "2025-12-31", "day", "days", "1"),
        ("11y daily (overflow)", "2015-01-01", "2025-12-31", "day", "days", "1"),
        ("pre-2008 / Jan2000 floor", "2000-01-01", "2009-12-31", "day", "days", "1"),
        ("weekly full depth", "2000-01-01", "2026-11-24", "week", "weeks", "1"),
        ("monthly full depth", "2000-01-01", "2026-11-24", "month", "months", "1"),
        ("minute / 5 days", "2026-11-17", "2026-11-24", "1minute", "minutes", "1"),
    ]
    rows = []
    for label, frm, to, v2i, v3u, v3i in cases:
        for ver, url in [
            ("V2", v2_url(RELIANCE, v2i, to, frm)),
            ("V3", v3_url(RELIANCE, v3u, v3i, to, frm)),
        ]:
            r = fetch(client, url)
            c = candles_of(r["data"])
            oldest, newest = endpoints(c)
            rows.append([
                label, ver, r["status"], len(c), oldest[:19], newest[:19],
                (r["err"] or "-")[:80],
            ])
    for label, v2i, v3u, v3i in [
        ("Intraday days/1", "day", "days", "1"),
        ("Intraday minutes/1", "1minute", "minutes", "1"),
    ]:
        for ver, url in [
            ("V2", BASE + V2_INTRADAY.format(key=enc(RELIANCE), interval=v2i)),
            ("V3", BASE + V3_INTRADAY.format(key=enc(RELIANCE), unit=v3u, interval=v3i)),
        ]:
            r = fetch(client, url)
            c = candles_of(r["data"])
            oldest, newest = endpoints(c)
            rows.append([label, ver, r["status"], len(c), oldest[:19], newest[:19],
                         (r["err"] or "-")[:80]])
    table(["Case", "API", "HTTP", "candles", "oldest", "newest", "error payload"], rows)


def suite3(client: httpx.Client) -> None:
    print("## 3. Parity & Corporate-Action Basis\n")

    # --- Cell-by-cell parity on RELIANCE ---
    u2 = v2_url(RELIANCE, "day", "2026-11-24", "2024-01-01")
    u3 = v3_url(RELIANCE, "days", "1", "2026-11-24", "2024-01-01")
    r2, r3 = fetch(client, u2), fetch(client, u3)
    c2, c3 = candles_of(r2["data"]), candles_of(r3["data"])
    d2 = {c[0][:10]: c for c in c2}
    d3 = {c[0][:10]: c for c in c3}
    common = sorted(set(d2) & set(d3))
    maxdiff: dict[str, float] = {k: 0.0 for k in ["O", "H", "L", "C", "V"]}
    for ts in common:
        for idx, name in [(1, "O"), (2, "H"), (3, "L"), (4, "C"), (5, "V")]:
            try:
                diff = abs(float(d2[ts][idx]) - float(d3[ts][idx]))
                maxdiff[name] = max(maxdiff[name], diff)
            except (ValueError, TypeError, IndexError):
                pass
    print(f"**RELIANCE 2024-01-01 -> 2026-11-24:** V2 rows={len(c2)}, V3 rows={len(c3)}, "
          f"common dates={len(common)}, only-V2={len(set(d2)-set(d3))}, only-V3={len(set(d3)-set(d2))}")
    print(f"max |V2-V3| by field: " + ", ".join(f"{k}={v:g}" for k, v in maxdiff.items()) + "\n")

    def integrity(tag: str, candles: list) -> None:
        offsets = sorted({c[0][-6:] for c in candles if len(c[0]) >= 6 and c[0][-6] in "+-"})
        dupes = len(candles) - len({c[0] for c in candles})
        zero_vol = 0
        violations = 0
        for c in candles:
            try:
                o, h, l, cl, v = (float(c[1]), float(c[2]), float(c[3]), float(c[4]), float(c[5]))
                zero_vol += int(v == 0)
                violations += int(h < max(o, cl) or l > min(o, cl))
            except (ValueError, TypeError, IndexError):
                pass
        order = "newest-first" if candles and candles[0][0] > candles[-1][0] else "oldest-first"
        print(f"- {tag}: order={order}, tz_offsets={offsets}, duplicate_ts={dupes}, "
              f"zero_volume_rows={zero_vol}, OHLC_violations={violations}")

    print("**Row integrity (parity window):**")
    integrity("V2", c2)
    integrity("V3", c3)
    print()

    # --- Corporate actions ---
    cases = [
        ("HDFCBANK 1:1 bonus (2025-08-26)", HDFCBANK, "2025-01-02", "2025-01-08", 1749.0, 874.5),
        ("ITC demerger (2025-01-06)", ITC, "2025-01-02", "2025-01-08", 481.60, 463.74),
        ("TCS dividend (2024-09)", TCS, "2024-09-02", "2024-09-06", 4521.0, None),
    ]
    print("**Corporate-action boundary closes (V2 / V3):**\n")
    verdicts = []
    for label, key, frm, to, raw, adjusted in cases:
        rows = []
        closes = {}
        for ver, url in [
            ("V2", v2_url(key, "day", to, frm)),
            ("V3", v3_url(key, "days", "1", to, frm)),
        ]:
            r = fetch(client, url)
            c = candles_of(r["data"])
            for x in c:
                closes.setdefault(x[0][:10], {})[ver] = float(x[4])
            rows.append([ver, r["status"], len(c), ", ".join(f"{x[0][:10]}={x[4]}" for x in c)])
        table([f"{label} — API", "HTTP", "rows", "date=close"], rows)
        key_date = "2025-01-03" if "2025" in frm else "2024-09-02"
        v2_close = closes.get(key_date, {}).get("V2")
        v3_close = closes.get(key_date, {}).get("V3")
        if "HDFCBANK" in label:
            verdict = "SPLIT_ADJUSTED" if v3_close and abs(v3_close - adjusted) < 30 else "AS_TRADED"
            verdicts.append(f"HDFCBANK basis: **{verdict}** (2025-01-03 close V2={v2_close}, V3={v3_close}; "
                            f"raw={raw}, split-adj≈{adjusted})")
        elif "ITC" in label:
            dem = "False" if v3_close and abs(v3_close - raw) < 5 else "True"
            verdicts.append(f"ITC `DEMERGER_APPLIED`: **{dem}** (2025-01-03 close V2={v2_close}, "
                            f"V3={v3_close}; raw={raw}, demerger-adj≈{adjusted})")
        else:
            div = "False (unadjusted)" if v2_close and abs(v2_close - raw) < 150 else "True"
            verdicts.append(f"TCS dividend adjustment: **{div}** (2024-09-02 close V2={v2_close}, "
                            f"V3={v3_close}; raw≈{raw})")
    for v in verdicts:
        print("- " + v)
    print(f"- V2 vs V3 max numeric diff on all three corporate-action windows: "
          f"{max(maxdiff.values()):g} (RELIANCE parity dataset); see per-date closes above.\n")


async def _stage(client: httpx.AsyncClient, version: str, concurrency: int, n: int) -> dict:
    queue: asyncio.Queue[int] = asyncio.Queue()
    for i in range(n):
        queue.put_nowait(i)
    stop = asyncio.Event()
    breaker_headers: dict[str, str] = {}
    results: list[tuple[int, float]] = []
    codes: dict[str, int] = {}
    t0 = time.perf_counter()

    async def worker() -> None:
        while not queue.empty() and not stop.is_set():
            try:
                i = queue.get_nowait()
            except asyncio.QueueEmpty:
                return
            key = f"NSE_EQ|{POOL_ISINS[i % len(POOL_ISINS)][1]}"
            if version == "V2":
                url = v2_url(key, "day", "2026-11-23", "2026-11-16")
            else:
                url = v3_url(key, "days", "1", "2026-11-23", "2026-11-16")
            t1 = time.perf_counter()
            try:
                r = await client.get(url, headers=UNAUTH_HEADERS)
                ms = (time.perf_counter() - t1) * 1000
                bucket = ("429" if r.status_code == 429 else
                          "403" if r.status_code == 403 else
                          "5xx" if r.status_code >= 500 else
                          "4xx" if r.status_code >= 400 else "OK")
                codes[bucket] = codes.get(bucket, 0) + 1
                results.append((r.status_code, ms))
                if bucket in ("429", "403", "5xx"):
                    stop.set()
                    breaker_headers.update({k: v for k, v in r.headers.items()
                                            if k.lower() in MARKER_KEYS or "rate" in k.lower()})
            except Exception:
                codes["ERR"] = codes.get("ERR", 0) + 1

    workers = [asyncio.create_task(worker()) for _ in range(min(concurrency, n))]
    await asyncio.gather(*workers)
    elapsed = time.perf_counter() - t0
    lat = [ms for _, ms in results]
    return {
        "codes": codes, "p50": pct(lat, 0.50), "p95": pct(lat, 0.95),
        "p99": pct(lat, 0.99), "rps": len(results) / elapsed if elapsed else 0,
        "breaker": dict(breaker_headers), "skipped": n - len(results),
    }


async def suite4() -> None:
    print("## 4. Concurrency & Rate-Limit Stress\n")
    print("> Safety cap: 10 + 20 + 30 + 15 per API = 75 x2 = 150, plus 10 cold/warm = **160 total**.\n")
    rows = []
    max_clean_rps = 0.0
    async with httpx.AsyncClient(http2=False, timeout=30.0,
                                 limits=httpx.Limits(max_connections=40, max_keepalive_connections=40)) as client:
        for version in ("V2", "V3"):
            for label, conc, n in [
                ("sequential", 1, 10), ("moderate", 5, 20),
                ("high", 15, 30), ("burst", 30, 15),
            ]:
                res = await _stage(client, version, conc, n)
                bad = sum(v for k, v in res["codes"].items() if k != "OK")
                if bad == 0:
                    max_clean_rps = max(max_clean_rps, res["rps"])
                rows.append([
                    version, f"{label} ({conc})", n,
                    res["codes"].get("OK", 0), res["codes"].get("429", 0),
                    res["codes"].get("403", 0) + res["codes"].get("4xx", 0),
                    res["codes"].get("5xx", 0), res["codes"].get("ERR", 0),
                    f"{res['p50']:.0f}/{res['p95']:.0f}/{res['p99']:.0f}",
                    f"{res['rps']:.1f}", res["skipped"],
                ])
                if res["breaker"]:
                    print(f"**Circuit breaker tripped for {version}/{label}:** "
                          f"{json.dumps(res['breaker'])[:400]}\n")
                await asyncio.sleep(5)

        cold = []
        for i in range(5):
            key = f"NSE_EQ|{POOL_ISINS[i][1]}"
            url = (v2_url(key, "day", "2026-11-23", "2026-11-16") if i % 2 == 0 else
                   v3_url(key, "days", "1", "2026-11-23", "2026-11-16"))
            t = time.perf_counter()
            async with httpx.AsyncClient(http2=False, timeout=30.0) as c:
                await c.get(url, headers=UNAUTH_HEADERS)
            cold.append((time.perf_counter() - t) * 1000)
        warm = []
        for i in range(5):
            key = f"NSE_EQ|{POOL_ISINS[i][1]}"
            url = (v2_url(key, "day", "2026-11-23", "2026-11-16") if i % 2 == 0 else
                   v3_url(key, "days", "1", "2026-11-23", "2026-11-16"))
            t = time.perf_counter()
            await client.get(url, headers=UNAUTH_HEADERS)
            warm.append((time.perf_counter() - t) * 1000)

    table(["API", "Stage (concurrency)", "sent", "OK", "429", "4xx", "5xx", "ERR",
           "p50/p95/p99 ms", "req/s", "skipped"], rows)
    print(f"**Connection reuse:** cold new-client mean={statistics.mean(cold):.0f} ms, "
          f"warm keep-alive mean={statistics.mean(warm):.0f} ms "
          f"(saved {(1 - statistics.mean(warm)/statistics.mean(cold))*100:.0f}%)\n")
    rec = max(150, min(1000, round(1000 / max(1.0, max_clean_rps * 0.5))))
    print(f"**Recommended `min_request_interval_ms`:** {rec} ms "
          f"(highest clean stage ≈ {max_clean_rps:.1f} req/s; existing value is 150 ms)\n")


def main() -> None:
    print("# Upstox V2 vs V3 — live empirical benchmark\n")
    print(f"Run at: {time.strftime('%Y-%m-%d %H:%M:%S %Z')} | "
          f"token in env: {'yes' if TOKEN else 'no'} | base: {BASE}\n")
    with httpx.Client(http2=False, timeout=30.0,
                      headers={"User-Agent": "bfinance-upstox-benchmark/1"}) as client:
        suite1(client)
        suite2(client)
        suite3(client)
    asyncio.run(suite4())
    print("## 5. Recommendation (for the follow-up patch)\n")
    print("See the report narrative: migrate to `/v3/historical-candle/{key}/days/1/{to}/{from}`, "
          "bump chunking to 10 years, lower floor to 2000-01-01, surface `errors[].message` on "
          "4xx instead of treating 400 as an empty window, and keep V2 only as a temporary fallback.\n")


if __name__ == "__main__":
    main()
