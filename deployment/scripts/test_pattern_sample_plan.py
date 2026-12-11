# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for deployment/scripts/pattern_sample_plan.py (spec 2026-11-10 task 4.2a).

Covers all public functions plus:
  • The 5-VIN rank test-vector pinned in facts.md
  • byte-equality of control_sql to AVX read_control_candidates
  • ECU-table parity with simulation_lambda.py via ast-parse (no import)
  • One test per named mutant (each must turn the test red)

Run:
    cd ~/cms-wt-sovd-reads && .venv/bin/python -m pytest \
        deployment/scripts/test_pattern_sample_plan.py -q
"""
from __future__ import annotations

import ast
import os
import pathlib
import sys
from datetime import datetime, timezone

import pytest

# Put deployment/scripts/ on sys.path so `import pattern_sample_plan` resolves.
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import pattern_sample_plan as psp  # noqa: E402

# Put the project root on sys.path so internal_diagnostic_reads can be imported
# (its fallback `import moves` path needs services/fleet_intelligence/ reachable).
_CMS_ROOT = pathlib.Path(__file__).parents[2]
_FI_DIR = str(_CMS_ROOT / "services" / "fleet_intelligence")
if _FI_DIR not in sys.path:
    sys.path.insert(0, _FI_DIR)

# ---------------------------------------------------------------------------
# Shared test fixtures
# ---------------------------------------------------------------------------

_NOW = datetime(2024, 11, 10, 15, 0, 0, tzinfo=timezone.utc)

# Five VINs from facts.md rank test-vector
_VA1 = "MRDAZ01S0SR033L7G"
_VA2 = "MRDAZ01S1RC018WEX"
_VC1 = "MRDN0000000000015"
_VC2 = "MRDAZ01S0RC0170H0"
_VC3 = "MRDAZ01S1PC00G2BA"

_FACTS_PG = "7490144238f0e429"
_FACTS_VINS = [_VA1, _VA2, _VC1, _VC3, _VC2]  # unranked input from facts.md
_FACTS_RANKED = [_VA1, _VC1, _VC2, _VC3, _VA2]  # ranked output from facts.md

_DEFAULT_RUN_ID = "test-run-abc-001"  # 16 chars, matches ^[a-z0-9-]{8,64}$


def _offline_row(vin: str, fleet: str = "demo-lastmile-delivery", **kwargs) -> dict:
    """Base vehicle row: offline, demo fleet, onboard (vehicle-telemetry), with manifest and location.

    ``modelManifestName`` and ``locationId`` are set to sensible defaults so cars
    pass the no_model_manifest and no_location checks unless overridden explicitly.
    """
    row: dict = {
        "vin": vin,
        "vehicleId": vin,
        "connectionStatus": "disconnected",
        "lastSeenAt": "2024-11-10T14:00:00+00:00",  # 1 hr ago — offline
        "fleetId": fleet,
        "dataSource": "vehicle-telemetry",
        "modelManifestName": "meridian-fwe-v1",
        "locationId": "loc-001",
    }
    row.update(kwargs)
    return row


_BASE_VEHICLES = {
    _VA1: _offline_row(_VA1),
    _VA2: _offline_row(_VA2),
    _VC1: _offline_row(_VC1),
    _VC2: _offline_row(_VC2),
}

_OPEN_CODES_VA1 = {
    _VA1: [{"vin": _VA1, "code": "P0442", "severity_band": "p3"}],
}


def _plan(**overrides):
    kwargs = dict(
        pattern_group_id=_FACTS_PG,
        code_family="P04",
        affected_ranked=[_VA1, _VA2],
        controls_ranked=[_VC1, _VC2],
        want_affected=1,
        want_controls=1,
        vehicles=_BASE_VEHICLES,
        cert_vins=set(),
        open_codes=_OPEN_CODES_VA1,
        polling_campaign_vins=set(),
        running_agents=0,
        now=_NOW,
        run_id=_DEFAULT_RUN_ID,
    )
    kwargs.update(overrides)
    return psp.plan(**kwargs)


# ---------------------------------------------------------------------------
# rank_key / rank
# ---------------------------------------------------------------------------

def test_rank_key_matches_facts_md():
    """Verify key prefixes for each VIN in the facts.md test-vector."""
    prefixes = {
        _VA1: "45876f4d88de",
        _VC1: "c42605af8e7b",
        _VC2: "d257497b6008",
        _VC3: "f589735d8ec5",
        _VA2: "f6d40c2cf199",
    }
    for vin, expected_prefix in prefixes.items():
        key = psp.rank_key(_FACTS_PG, vin)
        assert key.startswith(expected_prefix), (
            f"rank_key({_FACTS_PG!r}, {vin!r}) = {key!r}; "
            f"expected prefix {expected_prefix!r}"
        )


def test_rank_vector_pins_facts_md():
    """Pin the full ranked order from facts.md.

    """
    assert psp.rank(_FACTS_PG, _FACTS_VINS) == _FACTS_RANKED


def test_rank_is_ascending():
    """rank_key sort is ascending (lowest key = rank 1 = index 0).

    """
    ranked = psp.rank(_FACTS_PG, _FACTS_VINS)
    keys = [psp.rank_key(_FACTS_PG, v) for v in ranked]
    assert keys == sorted(keys)


# ---------------------------------------------------------------------------
# newest_rank1_row
# ---------------------------------------------------------------------------

def test_newest_rank1_row_picks_latest():
    rows = [
        {"pattern_id": "a", "candidate_rank": 1, "run_date": "2024-10-01"},
        {"pattern_id": "b", "candidate_rank": 1, "run_date": "2024-11-01"},
        {"pattern_id": "c", "candidate_rank": 2, "run_date": "2024-12-01"},  # rank 2 — excluded
    ]
    result = psp.newest_rank1_row(rows)
    assert result is not None
    assert result["pattern_id"] == "b"


def test_newest_rank1_row_none_on_empty():
    assert psp.newest_rank1_row([]) is None


def test_newest_rank1_row_none_when_no_rank1():
    assert psp.newest_rank1_row([{"candidate_rank": 2, "run_date": "2024-01-01"}]) is None


def test_newest_rank1_row_handles_string_rank():
    rows = [
        {"candidate_rank": "1", "run_date": "2024-11-10"},
        {"candidate_rank": "2", "run_date": "2025-01-01"},
    ]
    result = psp.newest_rank1_row(rows)
    assert result is not None
    assert result["run_date"] == "2024-11-10"


# ---------------------------------------------------------------------------
# affected_candidates
# ---------------------------------------------------------------------------

def test_affected_candidates_sorts_before_slice():
    """sorted() before [:50] must be stable.

    """
    # 51 valid VINs; store them in reverse order in the row.
    base_vins = [f"MRDN{str(i).zfill(13)}" for i in range(51)]
    row = {
        "pattern_group_id": "abc123",
        "affected_vins": base_vins[::-1],  # reverse insertion order
    }
    result = psp.affected_candidates(row)
    # Correct path: sorted alphabetically first → first 50 → ranked.
    expected = psp.rank("abc123", sorted(base_vins[::-1])[:50])
    assert result == expected


def test_affected_candidates_capped_at_50():
    base_vins = [f"MRDN{str(i).zfill(13)}" for i in range(60)]
    row = {"pattern_group_id": "pg1", "affected_vins": base_vins}
    assert len(psp.affected_candidates(row)) == 50


# ---------------------------------------------------------------------------
# identity_sql
# ---------------------------------------------------------------------------

def test_identity_sql_pins_rendering():
    """Pin one rendering of identity_sql (from AVX _AFFECTED_VINS_SQL)."""
    sql = psp.identity_sql("staging", [_VA1, _VA2])
    assert "adp_staging_engineering.vehicle_build_components" in sql
    assert "adp_staging_vehicle_identity.vehicle_identity" in sql
    assert f"'{_VA1}', '{_VA2}'" in sql
    assert "severity_band" not in sql  # identity SQL has no severity_band


def test_identity_sql_bad_stage():
    with pytest.raises(ValueError):
        psp.identity_sql("bad stage!", [_VA1])


def test_identity_sql_bad_vin():
    with pytest.raises(ValueError):
        psp.identity_sql("staging", ["INVALIDVIN"])


def test_identity_sql_empty_vins():
    with pytest.raises(ValueError):
        psp.identity_sql("staging", [])


# ---------------------------------------------------------------------------
# open_codes_sql
# ---------------------------------------------------------------------------

def test_open_codes_sql_pins_rendering():
    sql = psp.open_codes_sql("staging", [_VA1], "P04")
    assert "adp_staging_fleet_health.vehicle_fault_status_daily" in sql
    assert "status = 'open'" in sql
    assert "starts_with(code, 'P04')" in sql
    assert "severity_band" in sql
    assert f"'{_VA1}'" in sql


def test_open_codes_sql_bad_family():
    with pytest.raises(ValueError):
        psp.open_codes_sql("staging", [_VA1], "123")  # no leading letter


def test_open_codes_sql_bad_stage():
    with pytest.raises(ValueError):
        psp.open_codes_sql("bad!", [_VA1], "P04")


# ---------------------------------------------------------------------------
# control_sql — byte-equal to AVX read_control_candidates rendering
# ---------------------------------------------------------------------------

#: Exact SQL produced by running AVX read_control_candidates with the same inputs
#: (stage="staging", model="Meridian", year=2023,
#:  excluded=[_VA1, _VA2], family="P042").
#: Pinned 2026-11-10 by executing agents/fi_quality/readers.py with a stub client.
_CONTROL_SQL_EXPECTED = (
    "SELECT\n"
    "    vi.vin\n"
    "FROM adp_staging_vehicle_identity.vehicle_identity vi\n"
    "WHERE vi.model = 'Meridian'\n"
    "  AND vi.model_year = 2023\n"
    "  AND vi.vin NOT IN ('MRDAZ01S0SR033L7G', 'MRDAZ01S1RC018WEX')\n"
    "  AND vi.vin IN (\n"
    "      SELECT vin\n"
    "      FROM adp_staging_fleet_recall.managed_vehicles\n"
    "      WHERE snapshot_date = (\n"
    "          SELECT MAX(snapshot_date)\n"
    "          FROM adp_staging_fleet_recall.managed_vehicles\n"
    "      )\n"
    "  )\n"
    "  AND vi.vin NOT IN (\n"
    "      SELECT vin\n"
    "      FROM adp_staging_fleet_health.vehicle_fault_status_daily\n"
    "      WHERE snapshot_date = (\n"
    "          SELECT MAX(snapshot_date)\n"
    "          FROM adp_staging_fleet_health.vehicle_fault_status_daily\n"
    "      )\n"
    "        AND status = 'open'\n"
    "        AND vin IS NOT NULL\n"
    "        AND starts_with(code, 'P042')\n"
    "  )"
)


def test_control_sql_byte_equal_avx():
    """control_sql must be byte-equal to AVX read_control_candidates rendering."""
    sql = psp.control_sql("staging", "Meridian", 2023, [_VA1, _VA2], "P042")
    assert sql == _CONTROL_SQL_EXPECTED


def test_control_sql_no_family_no_exclusion():
    """Without family, the open-code exclusion clause is absent."""
    sql = psp.control_sql("staging", "Meridian", 2023, [_VA1], "")
    assert "starts_with" not in sql
    assert "vin IS NOT NULL" not in sql


def test_control_sql_empty_excluded_uses_placeholder():
    sql = psp.control_sql("staging", "Meridian", 2023, [], "P042")
    assert "'__no_exclusion__'" in sql


def test_control_sql_bad_model():
    with pytest.raises(ValueError):
        psp.control_sql("staging", "bad model!!", 2023, [], "P042")


def test_control_sql_bad_year():
    with pytest.raises(ValueError):
        psp.control_sql("staging", "Meridian", "not-an-int", [], "P042")  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# modal_model_year
# ---------------------------------------------------------------------------

def test_modal_model_year_most_common():
    rows = [
        {"model": "Meridian", "model_year": "2023"},
        {"model": "Meridian", "model_year": "2023"},
        {"model": "Navigator", "model_year": "2022"},
    ]
    model, year = psp.modal_model_year(rows)
    assert model == "Meridian"
    assert year == 2023


def test_modal_model_year_tie_prefers_lower_year():
    """On count tie: lower year wins (then alphabetical model)."""
    rows = [
        {"model": "Meridian", "model_year": "2023"},
        {"model": "Navigator", "model_year": "2022"},
    ]
    model, year = psp.modal_model_year(rows)
    assert year == 2022


def test_modal_model_year_tie_prefers_alpha_model():
    """On count+year tie: alphabetically earlier model wins."""
    rows = [
        {"model": "Zephyr",   "model_year": "2022"},
        {"model": "Meridian", "model_year": "2022"},
    ]
    model, year = psp.modal_model_year(rows)
    assert model == "Meridian"


def test_modal_model_year_empty():
    assert psp.modal_model_year([]) == ("", 0)


def test_modal_model_year_skips_incomplete_rows():
    rows = [{"model": "Meridian"}, {"model_year": "2022"}, {}]
    assert psp.modal_model_year(rows) == ("", 0)


def test_modal_model_year_dedupes_by_vin():
    """modal_model_year counts one row per VIN (mirrors AVX job.py:826-839 dedup).

    Two cars of 2022, each carrying 2 component rows (total 4 rows of 2022).
    Three cars of 2023, each carrying 1 component row (total 3 rows of 2023).
    Per-VIN (correct): 2023 wins (3 cars > 2 cars).
    Per-row (mutant "model/year counted per row"): 2022 wins (4 > 3) — that
    mutant fails this test.
    """
    rows: list[dict] = []
    for i in range(2):
        vin = f"MRDN2022{str(i).zfill(9)}"  # 17 chars
        # 2 component rows per 2022 car (simulates 2 component IDs in ADP)
        rows.append({"vin": vin, "model": "Meridian", "model_year": "2022"})
        rows.append({"vin": vin, "model": "Meridian", "model_year": "2022"})
    for i in range(3):
        vin = f"MRDN2023{str(i).zfill(9)}"
        # 1 component row per 2023 car
        rows.append({"vin": vin, "model": "Meridian", "model_year": "2023"})

    model, year = psp.modal_model_year(rows)
    assert year == 2023, (
        "Expected 2023 (3 cars) to beat 2022 (2 cars) with per-VIN dedup; "
        "got year=%s — dedup by VIN is probably missing" % year
    )
    assert model == "Meridian"


# ---------------------------------------------------------------------------
# Online-window constant — pinned against CMS internal_diagnostic_reads
# ---------------------------------------------------------------------------

def test_online_window_seconds_is_600():
    """_ONLINE_WINDOW_SECONDS must be 600 (10 min), not 1200."""
    assert psp._ONLINE_WINDOW_SECONDS == 600


def test_online_window_seconds_matches_cms_import():
    """Pin _ONLINE_WINDOW_SECONDS against CMS internal_diagnostic_reads import.

    Mutant "600s window changed to 1200" fails test_online_window_seconds_is_600.
    This test adds a live import cross-check so the constant can't drift silently.
    """
    from internal_diagnostic_reads import _ONLINE_WINDOW_SECONDS as _cms
    assert psp._ONLINE_WINDOW_SECONDS == _cms


def test_is_online_9min_is_online():
    """A 9-minute-old connected car is online (540 s <= 600 s)."""
    row = {
        "connectionStatus": "connected",
        "lastSeenAt": "2024-11-10T14:51:00+00:00",  # 9 min before _NOW
    }
    assert psp._is_online(row, _NOW)


def test_is_online_11min_is_not_online():
    """An 11-minute-old connected car is not online (660 s > 600 s).

    Mutant "600s window changed to 1200": 660 s <= 1200 s → would return True,
    failing this assertion.
    """
    row = {
        "connectionStatus": "connected",
        "lastSeenAt": "2024-11-10T14:49:00+00:00",  # 11 min before _NOW
    }
    assert not psp._is_online(row, _NOW)


# ---------------------------------------------------------------------------
# build_fault_state
# ---------------------------------------------------------------------------

def test_build_fault_state_basic():
    fs = psp.build_fault_state(
        ["P0420", "C0035"],
        set_at="2024-01-01T00:00:00+00:00",
        request_id="abc12345",
    )
    assert fs["setBy"] == "pattern-sample-online"
    assert fs["eventIds"] == []
    assert fs["setAt"] == "2024-01-01T00:00:00+00:00"
    assert fs["requestId"] == "abc12345"
    # P0420 → ECU_ENGINE (2), C0035 → ECU_BRAKE (1)
    assert "2" in fs["ecus"]
    assert "1" in fs["ecus"]
    assert "P0420" in fs["ecus"]["2"]["dtcs"]
    assert "C0035" in fs["ecus"]["1"]["dtcs"]


def test_build_fault_state_ecu_override():
    """P0A80 → ECU_BATTERY_HV (6) via override table."""
    fs = psp.build_fault_state(["P0A80"], set_at="2024-01-01", request_id="x")
    assert "6" in fs["ecus"]


def test_build_fault_state_non_encodable_raises():
    """Non-encodable code must raise ValueError.

    """
    with pytest.raises(ValueError):
        psp.build_fault_state(["PG001"], set_at="2024-01-01", request_id="x")


def test_build_fault_state_empty_codes():
    fs = psp.build_fault_state([], set_at="2024-01-01", request_id="x")
    assert fs["ecus"] == {}
    assert fs["eventIds"] == []


def test_dtc_encodable_rejects_separator_chars():
    """_is_dtc_encodable must reject codes with '_', '-', spaces in the hex body.

    int(code[1:], 16) silently accepts Python numeric literal separators; the
    per-character regex does not.  Mirrors encode_dtc() character-by-character
    validation in uds_dtc_responder.py.
    """
    assert not psp._is_dtc_encodable("P0_42")   # underscore
    assert not psp._is_dtc_encodable("P0-42")   # hyphen
    assert not psp._is_dtc_encodable("P04 2")   # space
    # Valid codes must still pass
    assert psp._is_dtc_encodable("P0442")
    assert psp._is_dtc_encodable("C0035")
    assert psp._is_dtc_encodable("B1000")
    assert psp._is_dtc_encodable("U0100")


# ---------------------------------------------------------------------------
# plan — run_id
# ---------------------------------------------------------------------------

def test_plan_run_id_in_fault_state_requestid():
    """fault_state.requestId must equal run_id, not a per-vin hash.

    Mutant "requestId not the run_id": would use sha256(vin)[:8] instead,
    failing the equality check here.
    """
    result = _plan(run_id="my-run-id-xyz")
    affected = next(c for c in result["cars"] if c["vin"] == _VA1)
    assert affected["fault_state"] is not None
    assert affected["fault_state"]["requestId"] == "my-run-id-xyz"


def test_plan_run_id_validation_too_short():
    """run_id shorter than 8 chars raises ValueError."""
    with pytest.raises(ValueError):
        _plan(run_id="short")


def test_plan_run_id_validation_uppercase():
    """run_id with uppercase chars raises ValueError."""
    with pytest.raises(ValueError):
        _plan(run_id="HAS-UPPER-CASE")


def test_plan_run_id_validation_too_long():
    """run_id longer than 64 chars raises ValueError."""
    with pytest.raises(ValueError):
        _plan(run_id="a" * 65)


def test_plan_run_id_validation_exactly_8_ok():
    """run_id of exactly 8 chars is accepted."""
    result = _plan(run_id="abcd-001")
    assert not result["refused"]


# ---------------------------------------------------------------------------
# plan — codes deduplication
# ---------------------------------------------------------------------------

def test_plan_codes_deduped_before_fault_state():
    """Duplicate codes in open_codes are deduped (order kept) before build_fault_state.

    Both the fault_codes list and the ECU dtcs lists must reflect the deduped set.
    """
    duped_oc = {
        _VA1: [
            {"vin": _VA1, "code": "P0442", "severity_band": "p3"},
            {"vin": _VA1, "code": "C0035", "severity_band": "p3"},
            {"vin": _VA1, "code": "P0442", "severity_band": "p3"},  # duplicate
        ]
    }
    result = _plan(open_codes=duped_oc)
    affected = next(c for c in result["cars"] if c["vin"] == _VA1)
    assert affected["fault_codes"] == ["P0442", "C0035"]  # deduped, order kept
    # ECU 8 (P0442) and ECU 1 (C0035) must each have exactly one code
    ecus = affected["fault_state"]["ecus"]
    assert ecus["8"]["dtcs"] == ["P0442"]
    assert ecus["1"]["dtcs"] == ["C0035"]


# ---------------------------------------------------------------------------
# plan — role field
# ---------------------------------------------------------------------------

def test_plan_affected_car_has_role_affected():
    """Affected cars carry role='affected'.

    Mutant "role inferred from codes": a car with codes would stay 'affected',
    but a car with no codes would be labelled 'control'. The no-codes test below
    catches that mutant.
    """
    result = _plan()
    affected = next(c for c in result["cars"] if c["vin"] == _VA1)
    assert affected["role"] == "affected"


def test_plan_control_car_has_role_control():
    result = _plan()
    control = next(c for c in result["cars"] if c["vin"] == _VC1)
    assert control["role"] == "control"


def test_plan_affected_no_codes_role_affected_and_empty_list():
    """Affected car with no open codes: role='affected', fault_codes=[], fault_state=None.

    Mutant "role inferred from codes": would label this car 'control' because
    it has no codes, failing the role assertion.
    """
    result = _plan(open_codes={})
    affected = next(c for c in result["cars"] if c["vin"] == _VA1)
    assert affected["role"] == "affected"
    assert affected["fault_codes"] == []     # always a list, not None
    assert affected["fault_state"] is None


def test_plan_skipped_entries_have_role():
    """Every skipped entry carries the role it was being considered for."""
    # Put all vehicles in a non-demo fleet so both affected and control are skipped.
    vehicles = {v: _offline_row(v, fleet="unknown-fleet") for v in [_VA1, _VA2, _VC1, _VC2]}
    result = _plan(vehicles=vehicles)
    for entry in result["skipped"]:
        assert "role" in entry, f"skipped entry {entry!r} missing 'role'"
        assert entry["role"] in ("affected", "control")


# ---------------------------------------------------------------------------
# plan — happy path
# ---------------------------------------------------------------------------

def test_plan_happy_path_two_cars():
    result = _plan()
    assert not result["refused"]
    assert len(result["cars"]) == 2
    assert result["agents_needed"] == 2


def test_plan_affected_car_has_fault_codes():
    result = _plan()
    affected = next(c for c in result["cars"] if c["vin"] == _VA1)
    assert affected["fault_codes"] == ["P0442"]
    assert affected["fault_state"] is not None
    assert affected["fault_state"]["setBy"] == "pattern-sample-online"


def test_plan_affected_no_codes_has_empty_fault_codes():
    """Affected VIN with no open codes gets fault_codes=[], fault_state=None."""
    result = _plan(open_codes={})  # no codes for any VIN
    affected = next(c for c in result["cars"] if c["vin"] == _VA1)
    assert affected["fault_codes"] == []
    assert affected["fault_state"] is None


def test_plan_control_never_gets_codes():
    """Control cars must have fault_codes=None, fault_state=None.

    """
    result = _plan()
    control = next(c for c in result["cars"] if c["vin"] == _VC1)
    assert control["fault_codes"] is None
    assert control["fault_state"] is None


def test_plan_start_agent_always_true():
    result = _plan()
    for car in result["cars"]:
        assert car["start_agent"] is True


def test_plan_mint_certificate_when_not_in_cert_vins():
    result = _plan(cert_vins=set())
    for car in result["cars"]:
        assert car["mint_certificate"] is True


def test_plan_no_mint_certificate_when_already_certified():
    result = _plan(cert_vins={_VA1, _VC1})
    affected = next(c for c in result["cars"] if c["vin"] == _VA1)
    control = next(c for c in result["cars"] if c["vin"] == _VC1)
    assert affected["mint_certificate"] is False
    assert control["mint_certificate"] is False


# ---------------------------------------------------------------------------
# plan — online
# ---------------------------------------------------------------------------

def _online_row(vin: str, **kwargs) -> dict:
    return _offline_row(
        vin,
        connectionStatus="connected",
        lastSeenAt="2024-11-10T14:55:00+00:00",  # 5 min ago — online
        **kwargs,
    )


def test_plan_online_car_counted_not_in_cars():
    """Online car goes to already_online, NOT to cars list.

    """
    vehicles = {**_BASE_VEHICLES, _VA1: _online_row(_VA1)}
    result = _plan(vehicles=vehicles)
    assert result["already_online"] >= 1
    assert not any(c["vin"] == _VA1 for c in result["cars"])


def test_plan_online_does_not_count_toward_want():
    """Online VIN doesn't satisfy want_affected; walking continues."""
    vehicles = {_VA1: _online_row(_VA1), _VA2: _offline_row(_VA2), _VC1: _offline_row(_VC1)}
    result = _plan(
        affected_ranked=[_VA1, _VA2],
        controls_ranked=[_VC1],
        want_affected=1,
        want_controls=0,
        vehicles=vehicles,
    )
    assert result["already_online"] == 1
    assert any(c["vin"] == _VA2 for c in result["cars"])


# ---------------------------------------------------------------------------
# plan — refuse conditions
# ---------------------------------------------------------------------------

def test_plan_refuses_want_affected_over_10():
    """mutant guard: cap_ge — want_affected=11 must refuse."""
    result = _plan(want_affected=11)
    assert result["refused"]


def test_plan_does_not_refuse_at_want_affected_10():
    """want_affected == 10 is exactly at cap — must NOT refuse.

    """
    vins = [f"MRDN{str(i).zfill(13)}" for i in range(10)]
    vehicles = {v: _offline_row(v) for v in vins}
    result = _plan(
        affected_ranked=vins,
        controls_ranked=[],
        want_affected=10,
        want_controls=0,
        vehicles=vehicles,
        open_codes={},
    )
    assert not result["refused"]


def test_plan_refuses_want_controls_over_5():
    result = _plan(want_controls=6)
    assert result["refused"]


def test_plan_refuses_no_affected():
    result = _plan(affected_ranked=[])
    assert result["refused"]


def test_plan_refuses_running_plus_needed_over_10():
    """running_agents + agents_needed > 10 triggers post-refuse."""
    # running=9, want 2 cars → agents_needed=2 → 11 > 10 → refuse
    vins = [f"MRDN{str(i).zfill(13)}" for i in range(2)]
    vehicles = {v: _offline_row(v) for v in vins}
    result = _plan(
        affected_ranked=vins,
        controls_ranked=[],
        want_affected=2,
        want_controls=0,
        vehicles=vehicles,
        open_codes={},
        running_agents=9,
    )
    assert result["refused"]


def test_plan_does_not_refuse_at_total_10():
    """running_agents + agents_needed == 10 must NOT refuse.

    """
    vins = [f"MRDN{str(i).zfill(13)}" for i in range(1)]
    vehicles = {v: _offline_row(v) for v in vins}
    result = _plan(
        affected_ranked=vins,
        controls_ranked=[],
        want_affected=1,
        want_controls=0,
        vehicles=vehicles,
        open_codes={},
        running_agents=9,
    )
    assert not result["refused"]


# ---------------------------------------------------------------------------
# plan — skip reasons
# ---------------------------------------------------------------------------

def test_plan_skip_missing_row():
    result = _plan(vehicles={})
    reasons = {s["reason"] for s in result["skipped"]}
    assert "missing_row" in reasons


# C3: one test per role — a single non-demo car among demo cars.
# Asserting VIN is in skipped[not_demo_fleet] and NOT in cars.

def test_plan_skip_not_demo_fleet_affected_single():
    """C3 affected: one non-demo-fleet affected car among demo cars.

    Mutant "drop affected demo-fleet check": would not skip _VA1, so the
    'not_demo_fleet' assertion below fails; and _VA1 would appear in cars.
    """
    vehicles = {
        _VA1: _offline_row(_VA1, fleet="external-fleet"),  # NOT in demo fleets
        _VA2: _offline_row(_VA2),   # demo — eligible fallback affected
        _VC1: _offline_row(_VC1),   # demo control
    }
    result = _plan(
        affected_ranked=[_VA1, _VA2],
        controls_ranked=[_VC1],
        want_affected=1,
        want_controls=1,
        vehicles=vehicles,
    )
    assert any(s["vin"] == _VA1 and s["reason"] == "not_demo_fleet"
               for s in result["skipped"])
    assert not any(c["vin"] == _VA1 for c in result["cars"])


def test_plan_skip_not_demo_fleet_control_single():
    """C3 control: one non-demo-fleet control car among demo cars.

    Mutant "drop control demo-fleet check": would not skip _VC1, so the
    'not_demo_fleet' assertion below fails; and _VC1 would appear in cars.
    """
    vehicles = {
        _VA1: _offline_row(_VA1),   # demo affected
        _VC1: _offline_row(_VC1, fleet="external-fleet"),  # NOT in demo fleets
        _VC2: _offline_row(_VC2),   # demo — eligible fallback control
    }
    result = _plan(
        affected_ranked=[_VA1],
        controls_ranked=[_VC1, _VC2],
        want_affected=1,
        want_controls=1,
        vehicles=vehicles,
    )
    assert any(s["vin"] == _VC1 and s["reason"] == "not_demo_fleet"
               for s in result["skipped"])
    assert not any(c["vin"] == _VC1 for c in result["cars"])


def test_plan_skip_not_demo_fleet_all_cars():
    """Existing broad test: all cars in unknown fleet → all skipped not_demo_fleet."""
    vehicles = {v: _offline_row(v, fleet="unknown-fleet") for v in [_VA1, _VA2, _VC1, _VC2]}
    result = _plan(vehicles=vehicles)
    assert any(s["reason"] == "not_demo_fleet" for s in result["skipped"])


def test_plan_skip_not_onboard_cloud_telemetry():
    """Car with cloud-telemetry dataSource is not onboard → skipped not_onboard."""
    vehicles = {**_BASE_VEHICLES, _VA1: _offline_row(_VA1, dataSource="cloud-telemetry")}
    result = _plan(vehicles=vehicles)
    assert any(s["vin"] == _VA1 and s["reason"] == "not_onboard"
               for s in result["skipped"])


def test_plan_skip_not_onboard_none_datasource():
    """Car with no dataSource is unclassifiable (None) → skipped not_onboard.

    Mutant "onboard check dropped": would not add this check, so a car with
    no dataSource would pass through and appear in cars.
    """
    base = _offline_row(_VA1)
    base.pop("dataSource", None)  # remove dataSource entirely
    vehicles = {**_BASE_VEHICLES, _VA1: base}
    result = _plan(vehicles=vehicles)
    assert any(s["vin"] == _VA1 and s["reason"] == "not_onboard"
               for s in result["skipped"])


def test_plan_skip_has_fault_state():
    """Car with existing faultState must be skipped.

    """
    existing_fs = {"ecus": {}, "eventIds": [], "setAt": "x", "setBy": "x", "requestId": "x"}
    vehicles = {**_BASE_VEHICLES, _VA1: _offline_row(_VA1, faultState=existing_fs)}
    result = _plan(vehicles=vehicles)
    assert any(s["vin"] == _VA1 and s["reason"] == "has_fault_state"
               for s in result["skipped"])
    assert not any(c["vin"] == _VA1 for c in result["cars"])


def test_plan_skip_in_polling_campaign():
    result = _plan(polling_campaign_vins={_VA1})
    assert any(s["vin"] == _VA1 and s["reason"] == "in_polling_campaign"
               for s in result["skipped"])


def test_plan_skip_no_model_manifest():
    """Affected car with no cert row and no modelManifestName → no_model_manifest.

    Mirrors provision_for_operator(dry_run=True) refusing with 'model_manifest_required'
    when vehicle has no manifest (vehicle_cert_provision.py:176-179).
    """
    base = _offline_row(_VA1)
    base.pop("modelManifestName", None)  # remove manifest name
    vehicles = {**_BASE_VEHICLES, _VA1: base}
    # cert_vins empty → needs to mint cert → needs modelManifestName
    result = _plan(vehicles=vehicles, cert_vins=set())
    assert any(s["vin"] == _VA1 and s["reason"] == "no_model_manifest"
               for s in result["skipped"])


def test_plan_skip_no_model_manifest_control():
    """Control car with no cert row and no modelManifestName → no_model_manifest."""
    base = _offline_row(_VC1)
    base.pop("modelManifestName", None)
    vehicles = {**_BASE_VEHICLES, _VC1: base}
    result = _plan(
        affected_ranked=[_VA1], controls_ranked=[_VC1, _VC2],
        want_affected=1, want_controls=1,
        vehicles=vehicles, cert_vins=set(),
    )
    assert any(s["vin"] == _VC1 and s["reason"] == "no_model_manifest"
               for s in result["skipped"])


def test_plan_no_model_manifest_skipped_when_cert_exists():
    """Car with no modelManifestName but already has cert → NOT no_model_manifest."""
    base = _offline_row(_VA1)
    base.pop("modelManifestName", None)
    vehicles = {**_BASE_VEHICLES, _VA1: base}
    # _VA1 is in cert_vins (already has a cert — doesn't need modelManifestName)
    result = _plan(vehicles=vehicles, cert_vins={_VA1})
    assert not any(s["vin"] == _VA1 and s["reason"] == "no_model_manifest"
                   for s in result["skipped"])


def test_plan_skip_no_location():
    """Affected car with no locationId → no_location.

    Mirrors _vehicle_location_coords (simulation_lambda.py:3658) refusing
    when the vehicle row has no locationId.
    """
    base = _offline_row(_VA1)
    base.pop("locationId", None)
    vehicles = {**_BASE_VEHICLES, _VA1: base}
    result = _plan(vehicles=vehicles)
    assert any(s["vin"] == _VA1 and s["reason"] == "no_location"
               for s in result["skipped"])


def test_plan_skip_no_location_control():
    """Control car with no locationId → no_location."""
    base = _offline_row(_VC1)
    base.pop("locationId", None)
    vehicles = {**_BASE_VEHICLES, _VC1: base}
    result = _plan(
        affected_ranked=[_VA1], controls_ranked=[_VC1, _VC2],
        want_affected=1, want_controls=1,
        vehicles=vehicles,
    )
    assert any(s["vin"] == _VC1 and s["reason"] == "no_location"
               for s in result["skipped"])


def test_plan_skip_p0_code_by_code_set():
    """Code in _P0_CODES causes skip.

    """
    # P0700 is in _P0_CODES
    p0_oc = {_VA1: [{"vin": _VA1, "code": "P0700", "severity_band": "p3"}]}
    result = _plan(open_codes=p0_oc)
    assert any(s["vin"] == _VA1 and s["reason"] == "p0_code" for s in result["skipped"])


def test_plan_skip_p0_code_by_base():
    """Code whose base-before-_ is in _P0_CODES causes skip."""
    # U3000_CRASH: base = U3000 ∈ _P0_CODES
    p0_oc = {_VA1: [{"vin": _VA1, "code": "U3000_CRASH", "severity_band": "p2"}]}
    result = _plan(open_codes=p0_oc)
    assert any(s["vin"] == _VA1 and s["reason"] == "p0_code" for s in result["skipped"])


def test_plan_skip_p0_severity_band():
    """severity_band=='p0' causes skip regardless of code value."""
    p0_oc = {_VA1: [{"vin": _VA1, "code": "P0001", "severity_band": "p0"}]}
    result = _plan(open_codes=p0_oc)
    assert any(s["vin"] == _VA1 and s["reason"] == "p0_code" for s in result["skipped"])


def test_plan_skip_non_encodable_code():
    bad_oc = {_VA1: [{"vin": _VA1, "code": "PG001", "severity_band": "p3"}]}
    result = _plan(open_codes=bad_oc)
    assert any(s["vin"] == _VA1 and s["reason"] == "non_encodable_code"
               for s in result["skipped"])


def test_plan_skip_control_has_open_code():
    """Control car with any open code is skipped (never gets fault injection).

    an open code would be treated as an eligible car.
    """
    control_oc = {_VC1: [{"vin": _VC1, "code": "P0442", "severity_band": "p3"}]}
    result = _plan(open_codes={**_OPEN_CODES_VA1, **control_oc})
    assert any(s["vin"] == _VC1 and s["reason"] == "control_has_open_code"
               for s in result["skipped"])


# ---------------------------------------------------------------------------
# ECU-table parity via ast-parse (no import of simulation_lambda)
# ---------------------------------------------------------------------------

def _extract_dict_from_source(src: str, name: str) -> dict:
    """Extract the value of a module-level `name = {...}` via ast.literal_eval."""
    tree = ast.parse(src)
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id == name:
                    return ast.literal_eval(node.value)
    raise ValueError(f"Could not find assignment for {name!r}")


def test_ecu_tables_match_simulation_lambda():
    """Pin parity of ECU tables with simulation_lambda.py via ast-parse.

    No import of simulation_lambda (would pull in its AWS dependencies).
    """
    sim_path = (
        pathlib.Path(__file__).parents[2]
        / "services/simulation/lambda/simulation_lambda.py"
    )
    src = sim_path.read_text()

    expected_by_number = _extract_dict_from_source(src, "_ECU_BY_NUMBER")
    expected_prefix_default = _extract_dict_from_source(src, "_ECU_PREFIX_DEFAULT")
    expected_code_override = _extract_dict_from_source(src, "_ECU_CODE_OVERRIDE")

    assert psp._ECU_BY_NUMBER == expected_by_number
    assert psp._ECU_PREFIX_DEFAULT == expected_prefix_default
    assert psp._ECU_CODE_OVERRIDE == expected_code_override
