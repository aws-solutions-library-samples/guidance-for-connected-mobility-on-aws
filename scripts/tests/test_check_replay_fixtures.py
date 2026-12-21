"""Tests for scripts/check_replay_fixtures.py (spec T1.4).

Three cases:
  1. checker passes on the committed fixture set.
  2. checker fails when a record in a temp copy has a nested ``lat`` key.
  3. checker fails when a manifest's record_count is off by one.
"""
from __future__ import annotations

import gzip
import json
import sys
import tempfile
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent.parent
_FIXTURE_DIR = (
    _REPO_ROOT / "modules" / "flink" / "src" / "test" / "resources" / "critical-events" / "replay"
)
sys.path.insert(0, str(_REPO_ROOT / "scripts"))
from check_replay_fixtures import check_directory  # noqa: E402


# ---------------------------------------------------------------------------

@pytest.mark.skipif(not _FIXTURE_DIR.exists(), reason="fixture directory not generated yet")
def test_committed_fixtures_pass():
    """The committed fixture set must pass the checker without errors."""
    assert check_directory(_FIXTURE_DIR), "check_directory returned False on committed fixtures"


def _make_temp_fixture(tmp_path: Path, records: list[dict], record_count: int) -> Path:
    """Write a minimal fixture (one profile) to tmp_path and return the directory."""
    profile = "test_profile"
    jsonl_path = tmp_path / f"{profile}.jsonl"
    lines = [json.dumps(r, sort_keys=True) for r in records]
    jsonl_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    manifest = {"profile": profile, "seed": 0, "scenario": "test",
                 "reading_interval_ms": 15000, "record_count": record_count, "compressed": False,
                 "rates": {}}
    (tmp_path / f"{profile}.manifest.json").write_text(
        json.dumps(manifest, indent=2) + "\n", encoding="utf-8"
    )
    return tmp_path


def test_nested_location_key_fails(tmp_path):
    """A record with a nested ``lat`` key must be rejected."""
    good_record = {"vehicleId": "V1", "timestamp": 1000, "speed": 30}
    bad_record = {
        "vehicleId": "V2",
        "timestamp": 2000,
        "speed": 40,
        "tripProgress": {"routeIndex": 1, "lat": 1.23},  # nested lat — forbidden
    }
    records = [good_record, bad_record]
    _make_temp_fixture(tmp_path, records, len(records))
    assert not check_directory(tmp_path), "checker should return False for nested lat"


def test_manifest_count_mismatch_fails(tmp_path):
    """A manifest whose record_count doesn't match the file's line count must be rejected."""
    records = [{"vehicleId": "V1", "timestamp": 1000, "speed": 20}]
    # Write manifest claiming 2 records but file has 1
    _make_temp_fixture(tmp_path, records, len(records) + 1)
    assert not check_directory(tmp_path), "checker should return False for count mismatch"


def test_clean_fixture_passes(tmp_path):
    """A syntactically correct fixture with no location keys passes."""
    records = [
        {"vehicleId": "V1", "timestamp": 1000, "speed": 25,
         "tripProgress": {"routeIndex": 0, "progressPercentage": 0.0}},
        {"vehicleId": "V1", "timestamp": 16000, "speed": 35,
         "tripProgress": {"routeIndex": 1, "progressPercentage": 5.0}},
    ]
    _make_temp_fixture(tmp_path, records, len(records))
    assert check_directory(tmp_path), "checker should return True for clean fixture"


def test_empty_directory_fails(tmp_path):
    """An empty fixture directory (no .jsonl files) must be rejected."""
    # tmp_path is an empty directory — no .jsonl files
    assert not check_directory(tmp_path), "checker should return False for empty directory"


def test_missing_directory_exits_1():
    """main() must exit 1 (not skip) when the fixture directory does not exist."""
    from check_replay_fixtures import main  # noqa: E402
    result = main(["--dir", "/nonexistent/path/ce-replay-fixtures-xyz"])
    assert result == 1, f"expected exit code 1 for missing directory, got {result}"


# ---------------------------------------------------------------------------
# T3.5: new profile/variant presence and per-wheel temperature key checks
# ---------------------------------------------------------------------------

_T35_SCENARIO_BASES = ["tire_fast_leak", "tire_gradual_leak", "engine_overheat", "tire_overheat"]
_T35_VARIANTS = ["fwe", "fwe_no_wt", "mqtt", "mqtt_no_wt"]
_FWE_WHEEL_KEYS = ["tire_temp_fl", "tire_temp_fr", "tire_temp_rl", "tire_temp_rr"]
_MQTT_WHEEL_KEYS = ["tpmsFlTemp", "tpmsFrTemp", "tpmsRlTemp", "tpmsRrTemp"]


def _first_record(profile: str) -> dict:
    """Return the first record from a .jsonl.gz or .jsonl fixture file."""
    import gzip as _gz
    for ext, opener in [(".jsonl.gz", lambda p: _gz.open(p, "rt")),
                        (".jsonl", lambda p: open(p, "rt"))]:
        p = _FIXTURE_DIR / f"{profile}{ext}"
        if p.exists():
            with opener(p) as fh:
                return json.loads(fh.readline())
    raise FileNotFoundError(f"fixture not found: {profile}")


@pytest.mark.skipif(not _FIXTURE_DIR.exists(), reason="fixture directory not generated yet")
@pytest.mark.parametrize("base", _T35_SCENARIO_BASES)
@pytest.mark.parametrize("variant", _T35_VARIANTS)
def test_t35_profile_exists(base, variant):
    """Every T3.5 scenario profile/variant must have a .jsonl.gz and manifest."""
    name = f"{base}_{variant}"
    gz = _FIXTURE_DIR / f"{name}.jsonl.gz"
    manifest = _FIXTURE_DIR / f"{name}.manifest.json"
    assert gz.exists(), f"{gz.name} not found"
    assert manifest.exists(), f"{manifest.name} not found"


@pytest.mark.skipif(not _FIXTURE_DIR.exists(), reason="fixture directory not generated yet")
@pytest.mark.parametrize("base", _T35_SCENARIO_BASES)
def test_t35_without_variants_have_no_per_wheel_temp_keys(base):
    """'_no_wt' variants must carry no per-wheel temperature key on any record."""
    for variant_suffix in ("fwe_no_wt", "mqtt_no_wt"):
        profile = f"{base}_{variant_suffix}"
        import gzip as _gz
        path = _FIXTURE_DIR / f"{profile}.jsonl.gz"
        all_keys: set = set()
        with _gz.open(str(path), "rt") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    all_keys.update(json.loads(line).keys())
        for k in _FWE_WHEEL_KEYS + _MQTT_WHEEL_KEYS:
            assert k not in all_keys, f"{profile}: unexpected wheel-temp key '{k}'"


@pytest.mark.skipif(not _FIXTURE_DIR.exists(), reason="fixture directory not generated yet")
@pytest.mark.parametrize("base", _T35_SCENARIO_BASES)
def test_t35_with_variants_have_all_four_wheel_temp_keys(base):
    """'_fwe' variants have all four FWE wheel keys; '_mqtt' have all four MQTT keys on EVERY record."""
    import gzip as _gz
    for variant, expected_keys in [("fwe", _FWE_WHEEL_KEYS), ("mqtt", _MQTT_WHEEL_KEYS)]:
        profile = f"{base}_{variant}"
        path = _FIXTURE_DIR / f"{profile}.jsonl.gz"
        with _gz.open(str(path), "rt") as fh:
            for lineno, line in enumerate(fh, 1):
                line = line.strip()
                if not line:
                    continue
                rec = json.loads(line)
                for k in expected_keys:
                    assert k in rec, f"{profile} record {lineno}: missing '{k}'"
