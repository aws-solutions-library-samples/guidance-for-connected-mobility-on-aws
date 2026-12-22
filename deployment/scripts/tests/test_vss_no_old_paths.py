"""No changed old VSS path outside the allowed places (spec 2026-12-07-vss-6-1-signal-alignment D5; Group 3C C1.5).

Scans every git-tracked JSON, DBC, YAML, Python, Java, TypeScript and Swift file with D5's path-boundary matcher
(``_lib.vss_paths``). Allowed places:

- ``.kiro/`` (specs, records) and ``issues/`` (issue records and their one-off scripts);
- ``deployment/config/vss/`` (the renames file and its companions) and byte-equal bundled copies of the renames file
  and of the 3D.4 conversion tables (``conversions-6.1.json``, ``value-maps-6.1.json``), which name each ID's old path;
- the named pre-rename fixtures below: captures of staging and of pre-rename uploads, which must keep old paths, and any
  ``pre-rename/`` directory;
- a line that cites ``vss-6.1.csv`` may name an old path that is a VSS 6.1 name (one a ``UNIT_MISMATCH`` row vacated).

T3.9 merged the retired IDs into their canonicals, so their old paths fail the scan like any other. ``RETIRED_EXEMPT``
is empty since T3.11 (3D.3): retired 65's old path left the scenarios (their metres go to 112's path; the generator's
seconds to 1406, a time-gap CAN signal), so no retired old path is written outside the allowed places. Each allowance
must still be needed: a named fixture without an old path fails the test, so the list can't outlive its reason.
"""
from __future__ import annotations

import csv
import sys
from pathlib import Path

import pytest

_SCRIPTS = Path(__file__).resolve().parents[1]
_REPO = _SCRIPTS.parents[1]
sys.path.insert(0, str(_SCRIPTS))

from _lib import vss_paths  # noqa: E402
from _lib.vss_fetch import vss_csv_path  # noqa: E402

ALLOW_PREFIXES = (".kiro/", "issues/", "deployment/config/vss/")

# Captures that record pre-rename state (D5 "named pre-rename fixture directories"). Tests that compare a writer's
# output with one of these apply the renames file to the capture at test time.
PRE_RENAME_FIXTURES = (
    "modules/fwe-decode/src/test/resources/fwe-uploads/cms-fleet-v3-signal-names.json",
    "deployment/scripts/tests/fixtures/retire_meridian_rows_2026-12-09.json",
    "deployment/scripts/tests/fixtures/decoder_rows_cms_fleet_v3_2026_12_02.json",
    "modules/cms_ui/source/handlers/main_api/tests/live_signals_fwe_MRDAZ01S0RC01ACSX.json",
    "modules/cms_ui/source/handlers/main_api/tests/live_signals_mqtt_MRDAZ01S0RC0170H0.json",
    # A pre-rename decoder-table fixture (the old paths of the retired IDs D10 merges), feeding the merge tests.
    "deployment/scripts/tests/_vss_decoder_merge_data.py",
    # Critical events (merged from main, prompt 185): today's staging catalog rows for the stage-1 inputs, which the
    # seed rows are checked against before the VSS switch converts them (vss_convert_critical_rules.py).
    "modules/flink/src/test/java/com/cms/telemetry/criticalevents/SeedRowsCmsUnitsTest.java",
    "modules/flink/src/test/java/com/cms/telemetry/criticalevents/TestCatalog.java",
)

# Byte-equal copies of the renames file that a unit bundles (D8).
BUNDLED_RENAMES = (
    "modules/flink/src/main/resources/vss/renames-6.1.json",
)

# Byte-equal copies of the 3D.4 conversion tables (D11) that a unit bundles. conversions-6.1.json names each converted
# ID's old_path next to its new_path, so the copies hit the scan as the canonical file does (review g3d4a W5).
_CANON_VSS = "deployment/config/vss/"
BUNDLED_CONVERSIONS = (
    "modules/fwe-decode/src/main/resources/vss/conversions-6.1.json",
    "modules/fwe-decode/src/main/resources/vss/value-maps-6.1.json",
    "services/lks_ingest/vss/conversions-6.1.json",
    "services/lks_ingest/vss/value-maps-6.1.json",
    "services/simulation/scenarios/conversions-6.1.json",
)

# Empty since T3.11 (3D.3), which moved retired 65's old path out of the scenarios.
RETIRED_EXEMPT: frozenset = frozenset()

CSV_CITE = "vss-6.1.csv"


def _vss61_names() -> set[str]:
    with open(vss_csv_path(), newline="", encoding="utf-8") as fh:
        return {row[0] for row in csv.reader(fh) if row and row[0].startswith("Vehicle.")}


def _allowed_path(rel: str) -> bool:
    if rel.startswith(ALLOW_PREFIXES) or rel in BUNDLED_RENAMES or rel in BUNDLED_CONVERSIONS:
        return True
    if "/pre-rename/" in f"/{rel}":
        return True
    return any(rel == f or (f.endswith("/") and rel.startswith(f)) for f in PRE_RENAME_FIXTURES)


@pytest.fixture(scope="module")
def scan():
    renames = vss_paths.load_renames()
    hits = vss_paths.scan_tracked_files(_REPO, list(renames))
    lines: dict[str, list[str]] = {}

    def line(rel: str, n: int) -> str:
        if rel not in lines:
            lines[rel] = (_REPO / rel).read_text(encoding="utf-8").splitlines()
        return lines[rel][n - 1]

    return renames, hits, line


def test_no_old_path_outside_the_allowed_places(scan):
    renames, hits, line = scan
    vss61 = _vss61_names()
    bad = []
    for rel, n, old in hits:
        if _allowed_path(rel) or old in RETIRED_EXEMPT:
            continue
        if old in vss61 and CSV_CITE in line(rel, n):
            continue
        bad.append(f"{rel}:{n}: {old} -> {renames[old]}")
    assert not bad, f"{len(bad)} old path(s); first: " + "; ".join(bad[:8])


def test_each_named_fixture_still_holds_an_old_path(scan):
    _, hits, _ = scan
    files_hit = {rel for rel, _, _ in hits}
    stale = [f for f in PRE_RENAME_FIXTURES
             if not any(r == f or (f.endswith("/") and r.startswith(f)) for r in files_hit)]
    assert not stale, f"named pre-rename fixtures with no old path (drop them from the list): {stale}"


def test_bundled_renames_copies_are_byte_equal():
    canon = (_REPO / "deployment/config/vss/renames-6.1.json").read_bytes()
    assert {p: (_REPO / p).read_bytes() == canon for p in BUNDLED_RENAMES} == {p: True for p in BUNDLED_RENAMES}


def test_bundled_conversion_copies_are_byte_equal():
    """An allowed copy must be the canonical table byte for byte, so the allowance can't cover an edited copy."""
    got = {p: (_REPO / p).read_bytes() == (_REPO / _CANON_VSS / Path(p).name).read_bytes()
           for p in BUNDLED_CONVERSIONS}
    assert got == {p: True for p in BUNDLED_CONVERSIONS}


def test_retired_exemption_is_empty():
    """T3.11 emptied the exemption (mutant: retired 65's old path put back in it → caught)."""
    assert RETIRED_EXEMPT == frozenset()


def test_retired_65_old_path_is_written_nowhere(scan):
    """Retired 65's old path appears in no scanned file outside the allowed places (mutant: a scenario writing it
    again → caught). The path is looked up from the renames file, so this file holds no literal of it."""
    renames, hits, _ = scan
    old_65 = sorted(old for old, sid in vss_paths.retired_old_paths(renames=renames).items() if sid == "65")
    assert len(old_65) == 1
    written = sorted(f"{rel}:{n}" for rel, n, old in hits if old == old_65[0] and not _allowed_path(rel))
    assert written == [], f"{old_65[0]} still written: {written}"
