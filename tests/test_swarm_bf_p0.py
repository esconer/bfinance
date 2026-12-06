"""Regression tests for swarm task BF-P0."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from types import ModuleType
from typing import Any

import httpx
import pytest

import bfinance as bf
from bfinance.lake.client import LakeClient

TESTS_DIR = Path(__file__).resolve().parent


def _load_test_module(filename: str) -> ModuleType:
    path = TESTS_DIR / filename
    spec = importlib.util.spec_from_file_location(path.stem, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_p0_2_live_datalake_test_has_live_marker_and_handles_http_error(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P0-2: test_live_datalake_latest_core_parity is marked live and skips cleanly on httpx.HTTPError."""
    mod = _load_test_module("test_stage2b_lake_client_live.py")
    fn = mod.test_live_datalake_latest_core_parity

    marks = [m.name for m in getattr(fn, "pytestmark", [])]
    assert "live" in marks

    def _boom(self: LakeClient, exchange: str = "nse") -> Any:
        raise httpx.ConnectError("offline")

    monkeypatch.setattr(LakeClient, "_load_remote_index", _boom)
    with pytest.raises(pytest.skip.Exception):
        fn()


def test_p2_readme_includes_amfi_monthly_aum() -> None:
    """P2: README v3 snippet documents bf.amfi_monthly_aum() and it is exported."""
    readme = Path(__file__).resolve().parents[1] / "README.md"
    assert "bf.amfi_monthly_aum(" in readme.read_text(encoding="utf-8")
    assert callable(getattr(bf, "amfi_monthly_aum", None))
