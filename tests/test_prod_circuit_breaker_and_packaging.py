"""Tests for HostCircuitBreaker, jittered backoff, PEP 561 packaging, and CI smoke job."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import threading

import pytest

import bfinance
from bfinance.utils.exceptions import BFinanceError, UpstreamServiceError
from bfinance.utils.http import (
    CircuitBreakerOpenError,
    HostCircuitBreaker,
    compute_jittered_backoff,
    get_default_circuit_breaker,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


class _FakeClock:
    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


class TestHostCircuitBreaker:
    def test_closed_open_half_open_closed_lifecycle(self) -> None:
        clock = _FakeClock()
        breaker = HostCircuitBreaker(failure_threshold=3, recovery_timeout=10.0, clock=clock)
        host = "www.nseindia.com"

        # Starts closed and permits requests
        assert breaker.allow_request(host) is True

        # Below threshold stays closed
        breaker.record_failure(host)
        breaker.record_failure(host)
        assert breaker.allow_request(host) is True
        snap = breaker.snapshot()
        assert snap[host]["state"] == "closed"
        assert snap[host]["failures"] == 2

        # Reaching threshold opens circuit
        breaker.record_failure(host)
        assert breaker.allow_request(host) is False
        snap = breaker.snapshot()
        assert snap[host]["state"] == "open"
        assert snap[host]["failures"] == 3
        assert snap[host]["retry_after"] == pytest.approx(10.0)

        # Before recovery_timeout, still open and blocked
        clock.advance(9.5)
        assert breaker.allow_request(host) is False
        assert breaker.snapshot()[host]["retry_after"] == pytest.approx(0.5)

        # After recovery_timeout, transitions to half_open and allows exactly one probe
        clock.advance(0.6)
        assert breaker.allow_request(host) is True
        assert breaker.snapshot()[host]["state"] == "half_open"
        assert breaker.allow_request(host) is False  # second concurrent probe blocked

        # Success in half_open closes circuit and resets failure counter
        breaker.record_success(host)
        snap = breaker.snapshot()
        assert snap[host]["state"] == "closed"
        assert snap[host]["failures"] == 0
        assert snap[host]["opened_at"] is None
        assert breaker.allow_request(host) is True

    def test_half_open_failure_reopens_immediately(self) -> None:
        clock = _FakeClock()
        breaker = HostCircuitBreaker(failure_threshold=2, recovery_timeout=5.0, clock=clock)
        host = "www.screener.in"

        breaker.record_failure(host)
        breaker.record_failure(host)
        assert breaker.allow_request(host) is False

        clock.advance(5.0)
        assert breaker.allow_request(host) is True
        assert breaker.snapshot()[host]["state"] == "half_open"

        # Probe fails -> immediately back to open for a fresh recovery_timeout
        breaker.record_failure(host)
        assert breaker.snapshot()[host]["state"] == "open"
        assert breaker.allow_request(host) is False
        clock.advance(4.9)
        assert breaker.allow_request(host) is False
        clock.advance(0.2)
        assert breaker.allow_request(host) is True

    def test_per_host_isolation_and_url_normalization(self) -> None:
        clock = _FakeClock()
        breaker = HostCircuitBreaker(failure_threshold=2, recovery_timeout=30.0, clock=clock)

        breaker.record_failure("https://API.NSEINDIA.COM/api/quote")
        breaker.record_failure("api.nseindia.com")

        assert breaker.allow_request("api.nseindia.com") is False
        assert breaker.allow_request("https://api.nseindia.com/other") is False
        assert breaker.allow_request("www.screener.in") is True

    def test_reset_single_and_all(self) -> None:
        breaker = HostCircuitBreaker(failure_threshold=1, recovery_timeout=60.0)
        breaker.record_failure("host-a.example")
        breaker.record_failure("host-b.example")
        assert breaker.allow_request("host-a.example") is False
        assert breaker.allow_request("host-b.example") is False

        breaker.reset("host-a.example")
        assert breaker.allow_request("host-a.example") is True
        assert breaker.allow_request("host-b.example") is False

        breaker.reset()
        assert breaker.snapshot() == {}
        assert breaker.allow_request("host-b.example") is True

    def test_invalid_configuration_raises(self) -> None:
        with pytest.raises(ValueError, match="failure_threshold"):
            HostCircuitBreaker(failure_threshold=0)
        with pytest.raises(ValueError, match="recovery_timeout"):
            HostCircuitBreaker(recovery_timeout=-1.0)

    def test_thread_safety_under_concurrent_access(self) -> None:
        clock = _FakeClock()
        breaker = HostCircuitBreaker(failure_threshold=5, recovery_timeout=10.0, clock=clock)
        hosts = [f"host-{i}.example" for i in range(6)]
        barrier = threading.Barrier(12)

        def worker(idx: int) -> None:
            barrier.wait()
            host = hosts[idx % len(hosts)]
            for step in range(40):
                if breaker.allow_request(host):
                    if step % 3 == 0:
                        breaker.record_failure(host)
                    else:
                        breaker.record_success(host)
                else:
                    breaker.snapshot()

        with ThreadPoolExecutor(max_workers=12) as pool:
            futures = [pool.submit(worker, i) for i in range(12)]
            for fut in futures:
                fut.result()

        snap = breaker.snapshot()
        assert set(snap.keys()).issubset(set(hosts))
        for entry in snap.values():
            assert entry["state"] in {"closed", "open", "half_open"}
            assert entry["failures"] >= 0

    def test_default_singleton_and_exception_hierarchy(self) -> None:
        b1 = get_default_circuit_breaker()
        b2 = get_default_circuit_breaker()
        assert isinstance(b1, HostCircuitBreaker)
        assert b1 is b2

        err = CircuitBreakerOpenError("www.nseindia.com", retry_after=12.5)
        assert isinstance(err, UpstreamServiceError)
        assert isinstance(err, BFinanceError)
        assert err.host == "www.nseindia.com"
        assert err.retry_after == 12.5
        assert "www.nseindia.com" in str(err)


class TestJitteredBackoff:
    def test_bounds_across_attempts(self) -> None:
        for attempt in range(-2, 12):
            expected_cap = min(15.0, 0.5 * (2 ** max(0, attempt)))
            for _ in range(25):
                delay = compute_jittered_backoff(attempt, base=0.5, cap=15.0)
                assert 0.0 <= delay <= expected_cap
                assert delay <= 15.0

    def test_non_positive_base_or_cap_returns_zero(self) -> None:
        assert compute_jittered_backoff(3, base=0.0, cap=10.0) == 0.0
        assert compute_jittered_backoff(3, base=-1.0, cap=10.0) == 0.0
        assert compute_jittered_backoff(3, base=0.5, cap=0.0) == 0.0


class TestPackagingAndCI:
    def test_py_typed_marker_present(self) -> None:
        pkg_marker = Path(bfinance.__file__).resolve().parent / "py.typed"
        repo_marker = REPO_ROOT / "src" / "bfinance" / "py.typed"
        assert pkg_marker.is_file()
        assert repo_marker.is_file()

    def test_changelog_exists(self) -> None:
        changelog = REPO_ROOT / "CHANGELOG.md"
        assert changelog.is_file()
        text = changelog.read_text(encoding="utf-8")
        assert "HostCircuitBreaker" in text
        assert "py.typed" in text

    def test_ci_workflow_valid_and_has_build_smoke_job(self) -> None:
        ci_path = REPO_ROOT / ".github" / "workflows" / "ci.yml"
        assert ci_path.is_file()
        raw = ci_path.read_text(encoding="utf-8")

        yaml = pytest.importorskip("yaml")
        parsed = yaml.safe_load(raw)
        assert isinstance(parsed, dict)
        jobs = parsed.get("jobs", {})
        assert "test" in jobs
        assert "build-and-smoke" in jobs

        steps_text = "\n".join(str(step.get("run", "")) for step in jobs["build-and-smoke"]["steps"])
        assert "python -m build" in steps_text
        assert "import" in steps_text and "bfinance" in steps_text
        assert "py.typed" in steps_text
