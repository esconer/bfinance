"""T-03 regression: smallcap250 must be a resolvable, usable universe.

Bug B4 fenced ``ind_niftysmallcap250list.csv`` off on the false reasoning that being exactly
``midsmallcap400 - midcap150`` and a strict subset of Nifty 500 meant "zero actual small caps".
Under SEBI's official classification those are precisely the properties of ranks 251-500 (Small
Cap): Nifty 100 = 1-100, Nifty Midcap 150 = 101-250, Nifty Smallcap 250 = 251-500. These tests
pin the corrected domain truth and the full resolution path, fully offline.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from bfinance import universe as U

FIXTURES = Path(__file__).parent / "fixtures" / "nse" / "universe"
SOURCE = Path(U.__file__)


def _symbol_sets() -> dict[str, set[str]]:
    sets: dict[str, set[str]] = {}
    for line in (FIXTURES / "_symbol_sets.txt").read_text(encoding="utf-8").splitlines():
        if not line.strip() or line.startswith("#"):
            continue
        filename, symbol = line.split("\t")
        sets.setdefault(filename, set()).add(symbol)
    return sets


def test_smallcap250_catalogue_entry_is_clean():
    spec = U.CATALOGUE["smallcap250"]
    assert spec.key == "smallcap250"
    assert spec.filename == "ind_niftysmallcap250list.csv"
    assert spec.label == "Nifty Smallcap 250"
    assert spec.nominal_size == 250
    assert spec.blocked_reason is None
    assert spec.usable is True


@pytest.mark.parametrize(
    "name",
    ["smallcap250", "smallcap250list", "niftysmallcap250list", "small-cap-250", "small_cap_250"],
)
def test_every_name_resolves_including_both_aliases(name: str):
    spec = U.resolve_index(name)
    assert spec is U.CATALOGUE["smallcap250"]
    assert spec.usable is True
    assert U.index_filename(name) == "ind_niftysmallcap250list.csv"
    assert U.index_url(name).endswith("ind_niftysmallcap250list.csv")


def test_filename_lookup_and_blocked_mapping():
    assert U.index_for_filename("ind_niftysmallcap250list.csv").key == "smallcap250"
    assert "smallcap250" not in U.BLOCKED_INDICES
    for alias in ("smallcap250list", "niftysmallcap250list"):
        assert U.resolve_index(alias).key not in U.BLOCKED_INDICES
    listed = U.list_indices().set_index("key")
    assert bool(listed.loc["smallcap250", "usable"]) is True
    assert listed.loc["smallcap250", "blocked_reason"] is None


def test_smallcap250_can_be_recorded_and_read_back(tmp_path: Path):
    text = (FIXTURES / "ind_niftysmallcap250list.csv").read_text(encoding="utf-8")
    frame = U.parse_constituents(text, index="smallcap250", url="fixture://smallcap250")
    assert len(frame) == 12
    archive = U.UniverseArchive(tmp_path / "universe")
    result = archive.record("smallcap250", frame, recorded_on="2026-09-28")
    assert result.index_key == "smallcap250"
    assert result.rows == 12
    assert archive.coverage("smallcap250").snapshot_count == 1
    as_of = archive.membership_asof("smallcap250", "2026-09-28")
    assert set(as_of["symbol"]) == set(frame["symbol"])


def test_sebi_rank_band_identity_from_recorded_sets():
    sets = _symbol_sets()
    proof = json.loads((FIXTURES / "_partition_proof.json").read_text(encoding="utf-8"))
    small = sets["ind_niftysmallcap250list.csv"]
    mid400 = sets["ind_niftymidsmallcap400list.csv"]
    mid150 = sets["ind_niftymidcap150list.csv"]
    nifty500 = sets["ind_nifty500list.csv"]

    assert len(small) == 251
    assert len(nifty500) == 501
    assert small == mid400 - mid150          # ranks 251-500, both directions empty
    assert small - (mid400 - mid150) == set()
    assert (mid400 - mid150) - small == set()
    assert small < nifty500                   # strict subset of ranks 1-500
    assert small & nifty500 == small
    assert proof["findings"]["niftysmallcap250_subset_of_nifty500"] is True
    assert proof["findings"]["niftysmallcap250_equals_midsmallcap400_minus_midcap150"] is True


def test_source_no_longer_claims_a_mislabel():
    text = SOURCE.read_text(encoding="utf-8")
    assert "MISLABELLED" not in text
    assert "mislabelled" not in text
    assert "zero actual small caps" not in text
    assert "Nifty Smallcap 250" in text
