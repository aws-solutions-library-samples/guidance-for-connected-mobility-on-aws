# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""No file names the retired default vehicle model outside an allowlist (spec 2026-12-07-retire-cms-fleet-model T12.2).

v0.6.0 retired the default model and its decoder manifests; v0.6.2 removed every other reference (user 2026-12-23:
"no cms vehicle model"). This test fails when a file outside ``ALLOWED`` names one of the retired identifiers, so a new
seed, fixture, comment or doc can't bring the default model back. ``ALLOWED`` lists each file that must still name
it, with the reason; an entry whose file no longer names it fails too, so the list only shrinks.

v0.6.2 also retired the older engineering-fleet model and ECU-config names (user 2026-12-23, p487); they have
their own pattern and allowlist (``ENGINEERING_ALLOWED``) so an old-data entry for one name set can't hide the other.

Scanned: every tracked file plus untracked, not-ignored files (a file not yet ``git add``ed still counts), except
``.kiro/`` and ``issues/`` (spec records and issue history; neither ships, see ``.publish-exclude``).
"""
from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[3]

# Built from parts so this file doesn't name what it guards.
_RETIRED = re.compile(
    "|".join([
        re.escape("CMS-FLEET-" + "MODEL"),
        re.escape("CMS-Fleet-" + "Default"),
        "(?i:cms[-_]" + "fleet[-_]v[0-9])",  # any case: CMS_FLEET_V3, Cms-Fleet-v3
    ]).encode()
)

# The older engineering-fleet model and ECU-config names (and the older mock-only one), any case, joined by "-",
# "_", a space or no separator (ECU-CONFIG-…, ECU_CONFIG_…_PROD).
_SEP = "[-_ ]?"
_ENGINEERING = re.compile(
    ("(?i:" + "be6" + _SEP + "v12" + _SEP + "prod" + "|" + "be07" + _SEP + "v13" + _SEP + "dev"
     + "|" + "am" + _SEP + "100" + _SEP + "v12" + _SEP + "prod" + ")").encode()
)

_SKIP_PREFIXES = (".kiro/", "issues/")

_OLD_DATA = "old uploads/rows named the retired manifest (cms-fleet-v3@…); they must stay readable (retire spec D9)"
_BIN_PARITY = "historical binary parity: the generator must rebuild a v0.5.x deployment's committed binaries (D9)"
_VSS_UPGRADE = "VSS 6.1 upgrade aligner: renames signals in a v0.5.x deployment's retired partitions (old data)"
_RETIRE_TOOL = "the retirement tool and its tests must name what they retire"

ALLOWED: dict[str, str] = {
    "CHANGELOG.md": "release history",
    "docs/upgrading-to-v0.6.0.md": "the upgrade guide tells v0.5.x operators what is retired and how",
    "deployment/scripts/retire_model.py": _RETIRE_TOOL,
    "deployment/scripts/tests/test_retire_model.py": _RETIRE_TOOL,
    "deployment/scripts/tests/test_retire_model_live_guard.py": _RETIRE_TOOL,
    "tests/e2e/test_clean_deploy.py": "S7b: a fresh deploy holds no retired-model record",
    "tests/e2e/test_clean_deploy_retired_records.py": "S7b's unit tests",
    "deployment/scripts/_lib/vss_precondition.py": _VSS_UPGRADE,
    "deployment/scripts/tests/test_vss_precondition.py": _VSS_UPGRADE,
    "deployment/scripts/tests/test_vss_rename_apply.py": _VSS_UPGRADE,
    "deployment/scripts/tests/test_vss_rename_undo.py": _VSS_UPGRADE,
    "deployment/scripts/tests/_vss_decoder_merge_data.py": _VSS_UPGRADE,
    "deployment/scripts/tests/test_vss_no_old_paths.py": _VSS_UPGRADE,
    "deployment/scripts/tests/fixtures/DecoderManifest_v1_d709385d19c5.bin": _BIN_PARITY,
    "deployment/scripts/tests/fixtures/DecoderManifest_v2_2f4af75e458c.bin": _BIN_PARITY,
    "deployment/scripts/tests/test_generate_decoder_manifest_string_ids.py": _BIN_PARITY,
    "deployment/scripts/tests/test_generate_decoder_manifest_versioned.py": _BIN_PARITY,
    "deployment/scripts/tests/test_seed_diag_fault_signals.py": _BIN_PARITY,
    "deployment/scripts/tests/test_seed_fleetwise_rows_converge.py": _BIN_PARITY,
    "modules/flink/src/test/resources/fwe-decode-parity/golden-output.jsonl": _OLD_DATA,
    "modules/flink/src/test/java/com/cms/telemetry/FWTelemetryProcessorParityTest.java": _OLD_DATA,
    "modules/fwe-decode/src/test/resources/fwe-uploads/README.md": _OLD_DATA,
    "modules/fwe-decode/src/test/resources/fwe-uploads/cms-fleet-v3-signal-names.json": _OLD_DATA,
    "modules/fwe-lake-writer/src/test/java/com/cms/fwelakewriter/FweSampleLakeWriterTest.java": _OLD_DATA,
    "modules/fwe-lake-writer/src/test/java/com/cms/fwelakewriter/SampleRowsTest.java": _OLD_DATA,
    "deployment/scripts/tests/test_no_retired_model_names.py": "this guard (its own allowlist paths)",
}

# Files that must still name an engineering name. Empty: nothing on staging carried them when they went (p487).
ENGINEERING_ALLOWED: dict[str, str] = {}


def _files() -> list[str]:
    out = subprocess.run(
        ["git", "-C", str(_REPO), "ls-files", "-z", "--cached", "--others", "--exclude-standard"],
        check=True, capture_output=True,
    ).stdout.decode()
    return sorted({p for p in out.split("\0") if p and not p.startswith(_SKIP_PREFIXES)})


def _names(pattern: re.Pattern[bytes], rel: str) -> bool:
    if pattern.search(rel.encode()):
        return True
    path = _REPO / rel
    if not path.is_file():
        return False  # deleted in the working tree, or a submodule
    return bool(pattern.search(path.read_bytes()))


def _names_retired(rel: str) -> bool:
    return _names(_RETIRED, rel)


@pytest.fixture(scope="module")
def files() -> list[str]:
    listed = _files()
    # A copy without .git, or a git without the tree, would list nothing and pass vacuously.
    assert len(listed) > 1000, f"git ls-files listed only {len(listed)} files; run from a CMS checkout"
    return listed


@pytest.fixture(scope="module")
def hits(files) -> set[str]:
    return {f for f in files if _names_retired(f)}


@pytest.fixture(scope="module")
def engineering_hits(files) -> set[str]:
    return {f for f in files if _names(_ENGINEERING, f)}


def test_no_file_outside_the_allowlist_names_the_retired_model(hits):
    extra = sorted(hits - set(ALLOWED))
    assert not extra, (
        "These files name the retired default model or its manifests. Use a Meridian model "
        "(MERIDIAN-AZIMUTH / meridian-azimuth-v1) or, for a retired/legacy value in a test, RETIRED-MODEL / "
        "retired-base-v1; add a file to ALLOWED only for old-data readability or the upgrade path:\n  "
        + "\n  ".join(extra)
    )


def test_every_allowlisted_file_still_needs_its_entry(hits):
    stale = sorted(set(ALLOWED) - hits)
    assert not stale, "Remove these ALLOWED entries (the files no longer name the retired model):\n  " + "\n  ".join(stale)


def test_no_file_outside_the_allowlist_names_an_engineering_model(engineering_hits):
    extra = sorted(engineering_hits - set(ENGINEERING_ALLOWED))
    assert not extra, (
        "These files name a retired engineering-fleet model or ECU config. Use the Meridian model "
        "(MERIDIAN-WINDROSE / MERIDIAN-TRAILWIND) and its ECU config (ECU-CONFIG-MERIDIAN-WINDROSE / "
        "ECU-CONFIG-MERIDIAN-TRAILWIND):\n  " + "\n  ".join(extra)
    )


def test_every_engineering_allowlist_entry_is_still_needed(engineering_hits):
    stale = sorted(set(ENGINEERING_ALLOWED) - engineering_hits)
    assert not stale, "Remove these ENGINEERING_ALLOWED entries:\n  " + "\n  ".join(stale)


@pytest.mark.parametrize("text", [
    "BE6-" + "V12-PROD", "ECU-CONFIG-BE07-" + "V13-DEV", "ECU_CONFIG_BE6_" + "V12_PROD", "be07-" + "v13-dev",
    "BE6" + "V12PROD", "BE6 " + "V12 PROD", "ECU-CONFIG-AM" + "100-V12-PROD",
])
def test_the_engineering_pattern_matches_every_form(text):
    assert _ENGINEERING.search(text.encode())


def test_the_engineering_pattern_leaves_meridian_names_and_fleet_ids_alone():
    assert not _ENGINEERING.search(
        b"MERIDIAN-WINDROSE ECU-CONFIG-MERIDIAN-TRAILWIND be6-prod-cohort-001 be07-test-fleet-001 AM-" b"100"
    )


def test_an_untracked_file_is_scanned():
    """A new file counts before anyone runs ``git add`` (mutant: ``ls-files --cached`` only)."""
    probe = _REPO / "services" / "p483-guard-probe-untracked.txt"
    probe.write_text("CMS-FLEET-" + "MODEL\n")
    try:
        rel = probe.relative_to(_REPO).as_posix()
        assert rel in _files()
        assert _names_retired(rel)
    finally:
        probe.unlink()


def test_every_entry_has_a_reason():
    assert all(reason.strip() for reason in {**ALLOWED, **ENGINEERING_ALLOWED}.values())
