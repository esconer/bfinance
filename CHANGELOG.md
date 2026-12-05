# Changelog

All notable changes to `bfinance` are documented in this file.

## [0.3.0] — v3 Hardening & Performance

### Added
- **Per-host HTTP circuit breaker & jittered backoff** (`bfinance.utils.http`): added thread-safe `HostCircuitBreaker` (`closed` / `open` / `half_open` states, per-host isolation, `snapshot()`, `reset()`), `CircuitBreakerOpenError`, `compute_jittered_backoff()`, and `get_default_circuit_breaker()`.
- **PEP 561 typing support**: shipped `src/bfinance/py.typed` marker and modernized package annotations to PEP 585 / PEP 604 (`list[...]`, `dict[...]`, `X | None`).
- **CI wheel & sdist smoke test**: added `build-and-smoke` job to `.github/workflows/ci.yml` to build distributions and verify `import bfinance` and `py.typed` in an isolated environment.
- **Lake & AMFI parity**: added `LakeClient.amfi_monthly_aum()`, DuckDB views, `bf.amfi_monthly_aum()`, FX/macro/pre-2007 corporate actions parity, and 12-year XBRL + Screener statement layering.

### Changed & Optimized
- **Live HTTP resilience & connection pooling**: hardened NSE holiday HTTP-200 HTML detection (distinguishing holiday/404 pages from WAF/CDN/5xx errors), fixed `SQLiteCache` connection pooling, and enabled warm per-event-loop `LoopClientPool` keep-alive reuse with loop-teardown cleanup.
- **LakeClient performance**: fixed mixed-timezone date parsing, vectorized corporate action price adjustments, indexed actions lookups, and bounded history Parquet globbing.
- **Market & SDK hardening**: synchronized tooltip sanitization, scoped structural-action warnings to the requested history window, fixed NaN split truthiness, and improved `AIContextBuilder` handling of dict-backed documents and concalls.
