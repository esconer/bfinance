"""Pass 3D offline tests: fx_rates/macro_rates live fallback, lake_only guard, and pyproject.toml."""

from __future__ import annotations

import tomllib
from pathlib import Path
from unittest.mock import MagicMock, patch

import httpx
import numpy as np
import pandas as pd
import pytest

import bfinance
from bfinance.lake.client import _LIVE_PUBLIC_UA, LakeClient

REPO_ROOT = Path(__file__).resolve().parents[1]


@pytest.fixture(autouse=True)
def _no_host_pacing(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("bfinance.utils.pacing.pace_host_sync", lambda url, interval_ms: None)


def _make_resp(status_code: int = 200, *, json_data=None, text: str = "") -> MagicMock:
    resp = MagicMock()
    resp.status_code = status_code
    resp.text = text
    resp.json.return_value = json_data
    return resp


# ---------------------------------------------------------------------------
# 1. fx_rates live fallback (Frankfurter primary, frankfurter.dev fallback, FRED fallback, cache)
# ---------------------------------------------------------------------------


def test_fx_rates_live_fallback_frankfurter_schema_filter_and_cache(tmp_path: Path) -> None:
    lc = LakeClient(lake_dir=tmp_path, lake_url="")
    payload = {
        "amount": 1.0,
        "base": "EUR",
        "rates": {
            "2026-01-02": {"INR": 90.0, "USD": 1.08, "GBP": 0.85, "JPY": 160.0},
            "2026-01-05": {"INR": 91.0, "USD": 1.05, "GBP": 0.84, "JPY": 162.0},
            "2026-01-06": {"INR": 92.0, "USD": 0.0, "GBP": 0.86, "JPY": 164.0},
        },
    }
    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.__exit__.return_value = False
    mock_client.get.return_value = _make_resp(200, json_data=payload)

    with patch("bfinance.lake.client.httpx.Client", return_value=mock_client) as client_cls:
        df = lc.fx_rates(start="2026-01-02", end="2026-01-06")
        assert list(df.columns) == ["USDINR", "EURINR", "GBPINR", "JPYINR", "Source"]
        assert df.index.name == "Date"
        assert list(df.index) == [
            pd.Timestamp("2026-01-02"),
            pd.Timestamp("2026-01-05"),
            pd.Timestamp("2026-01-06"),
        ]
        assert df.loc[pd.Timestamp("2026-01-02"), "USDINR"] == pytest.approx(90.0 / 1.08)
        assert df.loc[pd.Timestamp("2026-01-02"), "EURINR"] == pytest.approx(90.0)
        assert df.loc[pd.Timestamp("2026-01-02"), "GBPINR"] == pytest.approx(90.0 / 0.85)
        assert df.loc[pd.Timestamp("2026-01-02"), "JPYINR"] == pytest.approx(90.0 / 160.0)
        assert df.loc[pd.Timestamp("2026-01-02"), "Source"] == "Frankfurter/ECB"
        # Division by zero must become NaN, never +/-Inf
        assert pd.isna(df.loc[pd.Timestamp("2026-01-06"), "USDINR"])
        num = df[["USDINR", "EURINR", "GBPINR", "JPYINR"]].to_numpy(dtype=float)
        assert not np.isinf(num).any()

        # Verify standard bfinance User-Agent (never spoofed Google-Agent) and shared _http Timeout
        _, kwargs = client_cls.call_args
        assert kwargs["headers"]["User-Agent"] == _LIVE_PUBLIC_UA
        assert "bfinance/" in kwargs["headers"]["User-Agent"]
        assert "Google-Agent" not in kwargs["headers"]["User-Agent"]
        assert isinstance(kwargs["timeout"], httpx.Timeout)
        assert mock_client.get.call_count == 1

        # Second call within cached range must hit in-memory cache (no new HTTP)
        df2 = lc.fx_rates(start="2026-01-05", end="2026-01-05")
        assert list(df2.index) == [pd.Timestamp("2026-01-05")]
        assert mock_client.get.call_count == 1


def test_fx_rates_live_fallback_frankfurter_dev_and_fred(tmp_path: Path) -> None:
    lc = LakeClient(lake_dir=tmp_path, lake_url="")
    fred_csv = "observation_date,DEXINUS\n2026-01-02,85.40\n2026-01-03,.\n2026-01-05,85.65\n"

    def fake_get(url: str):
        if "frankfurter" in url:
            raise RuntimeError("frankfurter down")
        if "fred.stlouisfed.org" in url and "DEXINUS" in url:
            return _make_resp(200, text=fred_csv)
        return _make_resp(404)

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.__exit__.return_value = False
    mock_client.get.side_effect = fake_get

    with patch("bfinance.lake.client.httpx.Client", return_value=mock_client):
        df = lc.fx_rates(start="2026-01-01", end="2026-01-10")

    assert list(df.columns) == ["USDINR", "EURINR", "GBPINR", "JPYINR", "Source"]
    assert list(df.index) == [pd.Timestamp("2026-01-02"), pd.Timestamp("2026-01-05")]
    assert df.loc[pd.Timestamp("2026-01-02"), "USDINR"] == pytest.approx(85.40)
    assert df.loc[pd.Timestamp("2026-01-02"), "Source"] == "FRED"
    assert pd.isna(df.loc[pd.Timestamp("2026-01-02"), "EURINR"])
    # Both frankfurter.app and frankfurter.dev attempted before FRED
    called_urls = [c.args[0] for c in mock_client.get.call_args_list]
    assert any("api.frankfurter.app" in u for u in called_urls)
    assert any("api.frankfurter.dev/v1/" in u for u in called_urls)
    assert any("DEXINUS" in u for u in called_urls)


# ---------------------------------------------------------------------------
# 2. macro_rates live fallback (FRED 4 series, filtering, caching, offline safety)
# ---------------------------------------------------------------------------


def test_macro_rates_live_fallback_fred_schema_filter_and_cache(tmp_path: Path) -> None:
    lc = LakeClient(lake_dir=tmp_path, lake_url="")
    fred_map = {
        "INDIRLTLT01STM": "observation_date,INDIRLTLT01STM\n2024-01-01,7.18\n2024-02-01,7.08\n",
        "IRSTCI01INM156N": "observation_date,IRSTCI01INM156N\n2024-01-01,6.75\n2024-02-01,6.70\n",
        "INTDSRINM193N": "observation_date,INTDSRINM193N\n2024-01-01,6.50\n2024-02-01,6.50\n",
        "INDCPIALLMINMEI": "observation_date,INDCPIALLMINMEI\n2024-01-01,139.2\n2024-02-01,139.5\n",
    }

    def fake_get(url: str):
        for sid, body in fred_map.items():
            if f"id={sid}" in url:
                return _make_resp(200, text=body)
        return _make_resp(404)

    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.__exit__.return_value = False
    mock_client.get.side_effect = fake_get

    with patch("bfinance.lake.client.httpx.Client", return_value=mock_client):
        df = lc.macro_rates(start="2024-01-01", end="2024-02-28")
        assert list(df.columns) == [
            "India10Y_Pct",
            "IndiaShortRate_Pct",
            "RBIRepo_Pct",
            "IndiaCPI_Index",
            "Source",
        ]
        assert df.index.name == "Date"
        assert list(df.index) == [pd.Timestamp("2024-01-01"), pd.Timestamp("2024-02-01")]
        assert df.loc[pd.Timestamp("2024-01-01"), "India10Y_Pct"] == pytest.approx(7.18)
        assert df.loc[pd.Timestamp("2024-01-01"), "IndiaShortRate_Pct"] == pytest.approx(6.75)
        assert df.loc[pd.Timestamp("2024-01-01"), "RBIRepo_Pct"] == pytest.approx(6.50)
        assert df.loc[pd.Timestamp("2024-01-01"), "IndiaCPI_Index"] == pytest.approx(139.2)
        assert df.loc[pd.Timestamp("2024-01-01"), "Source"] == "FRED"
        num = df[["India10Y_Pct", "IndiaShortRate_Pct", "RBIRepo_Pct", "IndiaCPI_Index"]].to_numpy(dtype=float)
        assert not np.isinf(num).any()
        assert mock_client.get.call_count == 4

        # Repeated call hits in-memory cache with zero new HTTP requests
        df2 = lc.macro_rates(start="2024-02-01")
        assert list(df2.index) == [pd.Timestamp("2024-02-01")]
        assert mock_client.get.call_count == 4


def test_fx_and_macro_live_caches_expire_past_ttl_and_pace_hosts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    lc = LakeClient(lake_dir=tmp_path, lake_url="")
    now = [5000.0]
    paced_urls: list[str] = []

    monkeypatch.setattr("bfinance.lake.client.time.monotonic", lambda: now[0])
    monkeypatch.setattr(
        "bfinance.utils.pacing.pace_host_sync",
        lambda url, interval_ms: paced_urls.append(url),
    )

    fx_payload = {
        "amount": 1.0,
        "base": "EUR",
        "rates": {"2026-01-02": {"INR": 90.0, "USD": 1.08, "GBP": 0.85, "JPY": 160.0}},
    }
    macro_csv = "observation_date,VAL\n2024-01-01,7.0\n"

    def fake_get(url: str):
        if "frankfurter.app" in url:
            return _make_resp(200, json_data=fx_payload)
        if "fred.stlouisfed.org" in url:
            return _make_resp(200, text=macro_csv)
        return _make_resp(404)

    mock_client = MagicMock()
    mock_client.get.side_effect = fake_get

    with patch("bfinance.lake.client.httpx.Client", return_value=mock_client):
        lc.fx_rates(start="2026-01-02")
        lc.macro_rates(start="2024-01-01")
        assert mock_client.get.call_count == 5  # 1 FX + 4 FRED
        assert len(paced_urls) == 5

        # Within TTL -> zero additional HTTP calls
        lc.fx_rates(start="2026-01-02")
        lc.macro_rates(start="2024-01-01")
        assert mock_client.get.call_count == 5

        # Past TTL -> fresh fetch for both FX and macro
        now[0] += lc._live_public_cache_ttl + 10.0
        lc.fx_rates(start="2026-01-02")
        lc.macro_rates(start="2024-01-01")
        assert mock_client.get.call_count == 10
        assert len(paced_urls) == 10


def test_fx_and_macro_rates_return_empty_cleanly_when_offline(tmp_path: Path) -> None:
    lc = LakeClient(lake_dir=tmp_path, lake_url="")
    mock_client = MagicMock()
    mock_client.__enter__.return_value = mock_client
    mock_client.__exit__.return_value = False
    mock_client.get.side_effect = OSError("network unreachable")

    with patch("bfinance.lake.client.httpx.Client", return_value=mock_client):
        fx = lc.fx_rates(start="2026-01-01")
        mac = lc.macro_rates(start="2024-01-01")

    assert fx.empty
    assert mac.empty


# ---------------------------------------------------------------------------
# 3. lake_only policy guard (strictly zero live HTTP fallback)
# ---------------------------------------------------------------------------


def test_lake_only_policy_blocks_live_fx_and_macro_http(tmp_path: Path) -> None:
    lc = LakeClient(lake_dir=tmp_path, lake_url="")
    with patch("bfinance.lake.client.httpx.Client") as client_cls:
        with bfinance.policy("lake_only"):
            fx = lc.fx_rates(start="2026-01-01")
            mac = lc.macro_rates(start="2024-01-01")

    assert fx.empty
    assert mac.empty
    client_cls.assert_not_called()


# ---------------------------------------------------------------------------
# 4. pyproject.toml dependencies & optional extras
# ---------------------------------------------------------------------------


def test_pyproject_dependencies_and_optional_extras() -> None:
    data = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    deps = data["project"]["dependencies"]
    extras = data["project"]["optional-dependencies"]

    assert any(d.startswith("numpy>=") for d in deps), f"numpy missing from core dependencies: {deps}"
    assert any(d.startswith("polars>=") for d in extras["lake"]), f"polars missing from lake extras: {extras['lake']}"
    assert "pdf" in extras, f"pdf extra missing from optional-dependencies: {list(extras)}"
    assert any(d.startswith("pypdf>=") for d in extras["pdf"]), f"pypdf missing from pdf extras: {extras['pdf']}"
