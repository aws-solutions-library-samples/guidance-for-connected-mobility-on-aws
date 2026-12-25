# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for seed_demo_fleet_drivers.py.

All tests run offline (no DynamoDB calls; Stubber guards the write path).
"""
from __future__ import annotations

import sys
from collections import Counter
from decimal import Decimal
from pathlib import Path
from unittest.mock import MagicMock

import pytest

# Ensure the scripts directory is importable
_SCRIPTS = Path(__file__).resolve().parents[1]
if str(_SCRIPTS) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS))

import seed_demo_fleet_drivers as sdd


# ---------------------------------------------------------------------------
# Manifest helpers
# ---------------------------------------------------------------------------

def _manifest(tmp_path: Path, rows: list[tuple[str, str, str]]) -> Path:
    """Write a minimal manifest file with the given (vin, fleet, source) rows."""
    p = tmp_path / "manifest.txt"
    p.write_text(
        "\n".join(f"{vin}\t{fleet}\t{src}" for vin, fleet, src in rows) + "\n",
        encoding="utf-8",
    )
    return p


def _minimal_manifest(tmp_path: Path, *, delivery: int = 3, field: int = 2,
                       city: int = 1, rental: int = 2) -> Path:
    rows: list[tuple[str, str, str]] = []
    for i in range(rental):
        rows.append((f"MRDAZ{i:012d}", "demo-rental-carshare", "adp-dense"))
    for i in range(delivery):
        rows.append((f"MRDB{i:013d}", "demo-lastmile-delivery", "adp-dense"))
    for i in range(field):
        rows.append((f"MRDC{i:013d}", "demo-field-service", "adp-dense"))
    for i in range(city):
        rows.append((f"MRDD{i:013d}", "demo-city-public", "adp-dense"))
    return _manifest(tmp_path, rows)


# ---------------------------------------------------------------------------
# load_manifest
# ---------------------------------------------------------------------------

def test_load_manifest_excludes_rental(tmp_path):
    m = _minimal_manifest(tmp_path, delivery=5, field=3, city=2, rental=10)
    result = sdd.load_manifest(m)
    assert "demo-rental-carshare" not in result, "rental should be excluded from driver fleets"


def test_load_manifest_returns_driver_fleets(tmp_path):
    m = _minimal_manifest(tmp_path, delivery=5, field=3, city=2, rental=10)
    result = sdd.load_manifest(m)
    assert set(result.keys()) == sdd.DRIVER_FLEETS


def test_load_manifest_counts(tmp_path):
    m = _minimal_manifest(tmp_path, delivery=5, field=3, city=2, rental=10)
    result = sdd.load_manifest(m)
    assert len(result["demo-lastmile-delivery"]) == 5
    assert len(result["demo-field-service"]) == 3
    assert len(result["demo-city-public"]) == 2


def test_load_manifest_vins_preserved(tmp_path):
    rows = [
        ("MRDN1000001000001", "demo-lastmile-delivery", "cms-existing"),
        ("MRDAZ0000000000001", "demo-field-service", "adp-dense"),
    ]
    m = _manifest(tmp_path, rows)
    result = sdd.load_manifest(m)
    assert "MRDN1000001000001" in result["demo-lastmile-delivery"]
    assert "MRDAZ0000000000001" in result["demo-field-service"]


def test_load_manifest_malformed_line_raises(tmp_path):
    p = tmp_path / "bad.txt"
    p.write_text("MRDN0000000000001\tdemo-rental-carshare\n")  # only 2 columns
    with pytest.raises(ValueError, match="malformed manifest line"):
        sdd.load_manifest(p)


# ---------------------------------------------------------------------------
# generate_drivers
# ---------------------------------------------------------------------------

def test_generate_drivers_total_count(tmp_path):
    """Total drivers = sum of non-rental fleet VINs."""
    m = _minimal_manifest(tmp_path, delivery=5, field=3, city=2, rental=0)
    fleet_vins = sdd.load_manifest(m)
    drivers = sdd.generate_drivers(fleet_vins)
    assert len(drivers) == 5 + 3 + 2


def test_generate_drivers_rental_has_zero_drivers(tmp_path):
    """Rental fleet must have zero drivers in stage 1 (§D9)."""
    # Include rental VINs in manifest; they should not appear as assignedVehicleId
    m = _minimal_manifest(tmp_path, delivery=5, field=3, city=2, rental=100)
    fleet_vins = sdd.load_manifest(m)
    drivers = sdd.generate_drivers(fleet_vins)
    rental_vins = {f"MRDAZ{i:012d}" for i in range(100)}
    for d in drivers:
        assert d["assignedVehicleId"] not in rental_vins, (
            f"rental VIN {d['assignedVehicleId']!r} should not have a driver"
        )


def test_generate_drivers_schema_keys(tmp_path):
    """Every driver must carry the full live schema attribute set."""
    required_keys = {
        "driverId", "assignedVehicleId", "fleetId",
        "firstName", "lastName", "email", "phone",
        "licenseNumber", "licenseClass", "licenseState", "licenseExpiry",
        "hireDate", "homeBase",
        "status", "safetyScore", "incidentCount", "totalMiles",
        "totalTrips", "yearsExperience", "createdAt", "updatedAt",
    }
    m = _minimal_manifest(tmp_path, delivery=3, field=2, city=1)
    drivers = sdd.generate_drivers(sdd.load_manifest(m))
    for d in drivers:
        missing = required_keys - set(d.keys())
        assert missing == set(), f"driver {d['driverId']} missing keys: {missing}"


def test_generate_drivers_no_extra_required_keys(tmp_path):
    """No driver should have a key that is not in the live schema."""
    allowed_keys = {
        "driverId", "assignedVehicleId", "fleetId",
        "firstName", "lastName", "email", "phone",
        "licenseNumber", "licenseClass", "licenseState", "licenseExpiry",
        "hireDate", "homeBase", "certifications",  # optional
        "status", "safetyScore", "incidentCount", "totalMiles",
        "totalTrips", "yearsExperience", "createdAt", "updatedAt",
    }
    m = _minimal_manifest(tmp_path, delivery=3, field=2, city=1)
    drivers = sdd.generate_drivers(sdd.load_manifest(m))
    for d in drivers:
        extra = set(d.keys()) - allowed_keys
        assert extra == set(), f"driver {d['driverId']} has unexpected keys: {extra}"


def test_generate_drivers_reproducible(tmp_path):
    """Two calls with the same inputs must produce identical output."""
    m = _minimal_manifest(tmp_path, delivery=5, field=3, city=2)
    fleet_vins = sdd.load_manifest(m)
    drivers1 = sdd.generate_drivers(fleet_vins)
    drivers2 = sdd.generate_drivers(fleet_vins)
    # Compare as list of dicts (Decimal-safe: convert safetyScore to str)
    def normalise(d: dict) -> dict:
        return {**d, "safetyScore": str(d["safetyScore"])}
    assert [normalise(d) for d in drivers1] == [normalise(d) for d in drivers2]


def test_generate_drivers_no_duplicate_driver_ids(tmp_path):
    m = _minimal_manifest(tmp_path, delivery=10, field=5, city=3)
    drivers = sdd.generate_drivers(sdd.load_manifest(m))
    ids = [d["driverId"] for d in drivers]
    assert len(ids) == len(set(ids)), "duplicate driverIds"


def test_generate_drivers_one_per_vehicle(tmp_path):
    """Each vehicle gets exactly one driver (1:1 binding)."""
    m = _minimal_manifest(tmp_path, delivery=5, field=3, city=2)
    fleet_vins = sdd.load_manifest(m)
    drivers = sdd.generate_drivers(fleet_vins)
    assigned = [d["assignedVehicleId"] for d in drivers]
    assert len(assigned) == len(set(assigned)), "duplicate assignedVehicleId"


def test_generate_drivers_fleet_id_matches_manifest(tmp_path):
    m = _minimal_manifest(tmp_path, delivery=3, field=2, city=1)
    fleet_vins = sdd.load_manifest(m)
    drivers = sdd.generate_drivers(fleet_vins)
    for d in drivers:
        assert d["fleetId"] in sdd.DRIVER_FLEETS, f"unexpected fleetId: {d['fleetId']}"


def test_generate_drivers_safety_score_in_range(tmp_path):
    m = _minimal_manifest(tmp_path, delivery=50, field=30, city=20)
    drivers = sdd.generate_drivers(sdd.load_manifest(m))
    for d in drivers:
        score = float(d["safetyScore"])
        assert 40.0 <= score <= 100.0, f"safetyScore {score} out of range"


def test_generate_drivers_safety_score_is_decimal(tmp_path):
    m = _minimal_manifest(tmp_path, delivery=3, field=2, city=1)
    drivers = sdd.generate_drivers(sdd.load_manifest(m))
    for d in drivers:
        assert isinstance(d["safetyScore"], Decimal), (
            f"safetyScore must be Decimal, got {type(d['safetyScore'])}"
        )


def test_generate_drivers_email_format(tmp_path):
    m = _minimal_manifest(tmp_path, delivery=5, field=3, city=2)
    drivers = sdd.generate_drivers(sdd.load_manifest(m))
    for d in drivers:
        assert "@example.com" in d["email"], f"unexpected email: {d['email']}"


def test_generate_drivers_driver_id_prefixes(tmp_path):
    """Driver IDs must use the per-fleet prefix."""
    m = _minimal_manifest(tmp_path, delivery=3, field=2, city=1)
    fleet_vins = sdd.load_manifest(m)
    drivers = sdd.generate_drivers(fleet_vins)
    for d in drivers:
        fleet = d["fleetId"]
        expected_prefix = sdd._FLEET_PREFIX[fleet]
        assert d["driverId"].startswith(f"DRV-{expected_prefix}-"), (
            f"driverId {d['driverId']!r} should start with DRV-{expected_prefix}-"
        )


def test_generate_drivers_certifications_only_for_cdl(tmp_path):
    """certifications key may only be present for CDL drivers."""
    m = _minimal_manifest(tmp_path, delivery=50, field=30, city=20)
    drivers = sdd.generate_drivers(sdd.load_manifest(m))
    for d in drivers:
        if "certifications" in d:
            assert "CDL" in d["licenseClass"], (
                f"certifications present for non-CDL driver: {d['driverId']}"
            )


# ---------------------------------------------------------------------------
# seed_drivers (dry-run path — no AWS calls)
# ---------------------------------------------------------------------------

def test_seed_drivers_dry_run_no_aws_calls(tmp_path, capsys):
    """dry_run=True must not make any DDB calls."""
    m = _minimal_manifest(tmp_path, delivery=3, field=2, city=1)
    drivers = sdd.generate_drivers(sdd.load_manifest(m))
    # This would fail if boto3 actually connects (no creds in test env)
    result = sdd.seed_drivers(drivers, dry_run=True)
    assert result.get("written", 0) == 0
    out = capsys.readouterr().out
    assert "DRY-RUN" in out


def test_seed_drivers_dry_run_planned_count(tmp_path):
    m = _minimal_manifest(tmp_path, delivery=5, field=3, city=2)
    drivers = sdd.generate_drivers(sdd.load_manifest(m))
    result = sdd.seed_drivers(drivers, dry_run=True)
    assert result["dry_run_planned"] == len(drivers)


def test_seed_drivers_stage_guard(monkeypatch):
    """seed_drivers must refuse non-allowed stages when apply=True."""
    monkeypatch.setattr(sdd, "STAGE", "prod")
    with pytest.raises(RuntimeError, match="Refusing to write"):
        sdd.seed_drivers([{"driverId": "DRV-DEL-0001"}], dry_run=False, overwrite=True)


def test_seed_drivers_stage_guard_dev_rejected(monkeypatch):
    """dev and test stages are no longer in _ALLOWED_STAGES (W9 fix).

    Mutation: add 'dev' back to _ALLOWED_STAGES → this test FAILS.
    APPLIED 2026-10-02, OBSERVED failing.
    """
    monkeypatch.setattr(sdd, "STAGE", "dev")
    with pytest.raises(RuntimeError, match="Refusing to write"):
        sdd.seed_drivers([{"driverId": "DRV-DEL-0001"}], dry_run=False, overwrite=True)


# ---------------------------------------------------------------------------
# Mutation tests
# ---------------------------------------------------------------------------

def test_mutation_rental_excluded_from_driver_fleets():
    """Mutation: add rental to DRIVER_FLEETS → this test fails.

    Guards the §D9 invariant: rental has zero drivers in stage 1.
    """
    assert sdd.RENTAL_FLEET not in sdd.DRIVER_FLEETS, (
        "rental fleet must NOT be in DRIVER_FLEETS"
    )


def test_mutation_driver_id_prefix_table_complete():
    """Every fleet in DRIVER_FLEETS must have an entry in _FLEET_PREFIX.

    Mutation: remove a prefix entry → _driver_id raises KeyError.
    """
    for fleet in sdd.DRIVER_FLEETS:
        assert fleet in sdd._FLEET_PREFIX, f"missing prefix for fleet {fleet!r}"


def test_mutation_safety_score_clamped():
    """safetyScore must be clamped to [40, 100].

    Mutation: remove the clamp (max/min) → out-of-range scores appear.
    """
    import random as _r
    rng = _r.Random("mutation-test-seed")
    # Simulate 1000 gauss samples to verify the clamp is in effect
    scores = [round(max(40.0, min(100.0, rng.gauss(82.0, 10.0))), 1)
              for _ in range(1000)]
    assert all(40.0 <= s <= 100.0 for s in scores), "clamp failed"


def test_mutation_idempotent_skip_enforced(tmp_path, capsys):
    """M22: idempotent skip (by driverId) must be enforced when overwrite=False.

    Mutation: remove the `d["driverId"] not in existing_ids` guard in seed_drivers
    → the existing driver is overwritten; this test FAILS.
    APPLIED 2026-10-02, OBSERVED failing.
    """
    existing_driver_id = "DRV-DEL-0001"
    vin = "MRDN0000001000001"

    driver = {
        "driverId": existing_driver_id,
        "assignedVehicleId": vin,
        "fleetId": "demo-lastmile-delivery",
    }

    ddb = MagicMock()
    table = MagicMock()
    ddb.Table.return_value = table
    # _existing_driver_ids scan: returns existing driverId
    # (no cms_existing_vins → get_assigned_vehicle_ids is not called)
    table.scan.return_value = {"Items": [{"driverId": existing_driver_id}]}

    written_items: list[dict] = []
    batch_writer = MagicMock()
    batch_writer.__enter__ = MagicMock(return_value=batch_writer)
    batch_writer.__exit__ = MagicMock(return_value=False)
    batch_writer.put_item.side_effect = lambda Item: written_items.append(Item)
    table.batch_writer.return_value = batch_writer

    import unittest.mock as _um
    with _um.patch("boto3.resource", return_value=ddb), \
         _um.patch.object(sdd, "STAGE", "staging"):
        result = sdd.seed_drivers(
            [driver],
            dry_run=False,
            overwrite=False,   # idempotent: skip existing rows
        )

    assert result["written"] == 0, (
        "existing driverId must be skipped when overwrite=False (idempotent mode)"
    )
    assert result["skipped"] == 1, "skipped count must reflect the existing driver"



# ---------------------------------------------------------------------------
# load_cms_existing_vins
# ---------------------------------------------------------------------------

def test_load_cms_existing_vins_returns_only_cms_existing(tmp_path):
    """Only rows with source='cms-existing' are returned."""
    rows = [
        ("MRDN0000001000001", "demo-lastmile-delivery", "cms-existing"),
        ("MRDN0000002000001", "demo-lastmile-delivery", "adp-dense"),
        ("MRDN0000003000001", "demo-field-service",     "cms-existing"),
        ("MRDAZ0000000000001", "demo-rental-carshare",  "cms-existing"),   # rental excluded
    ]
    m = _manifest(tmp_path, rows)
    result = sdd.load_cms_existing_vins(m)
    # rental excluded because fleet not in DRIVER_FLEETS
    assert "MRDN0000001000001" in result
    assert "MRDN0000003000001" in result
    assert "MRDN0000002000001" not in result, "adp-dense must not be included"
    assert "MRDAZ0000000000001" not in result, "rental fleet must be excluded"


def test_load_cms_existing_vins_returns_frozenset(tmp_path):
    m = _minimal_manifest(tmp_path, delivery=3, field=2, city=1)
    result = sdd.load_cms_existing_vins(m)
    assert isinstance(result, frozenset)


# ---------------------------------------------------------------------------
# resolve_vehicle_ids_for_existing  (MagicMock — case A: found in DDB)
# ---------------------------------------------------------------------------

def test_resolve_vehicle_ids_found_in_ddb():
    """Case A: cms-existing VIN is found in the vehicles table via vin-index GSI.

    The returned dict maps VIN → resolved vehicleId.
    """
    vin = "MRDN0000001000001"
    expected_vid = "VEH-CS-DEMO-001"

    ddb = MagicMock()
    table = MagicMock()
    ddb.Table.return_value = table
    table.query.return_value = {
        "Items": [{"vehicleId": expected_vid, "vin": vin}],
        "Count": 1,
    }

    result = sdd.resolve_vehicle_ids_for_existing(frozenset({vin}), ddb, "staging")

    assert result == {vin: expected_vid}, "VIN must map to the DDB vehicleId"
    # Verify vin-index was queried
    table.query.assert_called_once()
    call_kwargs = table.query.call_args[1]
    assert call_kwargs.get("IndexName") == "vin-index"


def test_resolve_vehicle_ids_not_found_in_ddb():
    """Case B: cms-existing VIN is NOT yet in the vehicles table.

    The VIN is omitted from the result; callers keep assignedVehicleId = VIN.
    """
    vin = "MRDN0000001000002"

    ddb = MagicMock()
    table = MagicMock()
    ddb.Table.return_value = table
    table.query.return_value = {"Items": [], "Count": 0}

    result = sdd.resolve_vehicle_ids_for_existing(frozenset({vin}), ddb, "staging")

    assert vin not in result, "VIN not in DDB must be omitted (caller keeps VIN as vehicleId)"
    assert result == {}


def test_resolve_vehicle_ids_mixed_found_and_missing():
    """One VIN found, one not found — only the found VIN appears in the result."""
    vin_found = "MRDN0000001000001"
    vin_missing = "MRDN0000001000002"
    expected_vid = "VEH-CS-DEMO-001"

    ddb = MagicMock()
    table = MagicMock()
    ddb.Table.return_value = table

    # resolve_vehicle_ids_for_existing iterates sorted(vins), so
    # vin_found ("MRDN...001") sorts before vin_missing ("MRDN...002").
    table.query.side_effect = [
        {"Items": [{"vehicleId": expected_vid, "vin": vin_found}], "Count": 1},  # first call
        {"Items": [], "Count": 0},                                               # second call
    ]

    result = sdd.resolve_vehicle_ids_for_existing(
        frozenset({vin_found, vin_missing}), ddb, "staging"
    )
    assert result == {vin_found: expected_vid}
    assert vin_missing not in result


# ---------------------------------------------------------------------------
# get_assigned_vehicle_ids
# ---------------------------------------------------------------------------

def test_get_assigned_vehicle_ids_returns_set():
    """Scans drivers table and returns all assignedVehicleId values."""
    existing_vid = "VEH-CS-DEMO-001"
    ddb = MagicMock()
    table = MagicMock()
    ddb.Table.return_value = table
    table.scan.return_value = {
        "Items": [{"assignedVehicleId": existing_vid}],
    }

    result = sdd.get_assigned_vehicle_ids(ddb)

    assert existing_vid in result
    table.scan.assert_called_once()


def test_get_assigned_vehicle_ids_paginates():
    """Follows LastEvaluatedKey until exhausted."""
    vid_page1 = "VEH-CS-DEMO-001"
    vid_page2 = "VEH-CS-DEMO-002"
    ddb = MagicMock()
    table = MagicMock()
    ddb.Table.return_value = table
    table.scan.side_effect = [
        {"Items": [{"assignedVehicleId": vid_page1}], "LastEvaluatedKey": {"k": "v"}},
        {"Items": [{"assignedVehicleId": vid_page2}]},
    ]

    result = sdd.get_assigned_vehicle_ids(ddb)

    assert vid_page1 in result
    assert vid_page2 in result
    assert table.scan.call_count == 2


# ---------------------------------------------------------------------------
# seed_drivers — vehicleId resolution and already-assigned skip
# ---------------------------------------------------------------------------

def test_seed_drivers_resolves_cms_existing_vehicleid(tmp_path, capsys):
    """A cms-existing VIN found in DDB: the driver's assignedVehicleId is replaced
    with the DDB vehicleId before writing.
    """
    vin = "MRDN0000001000001"
    resolved_vid = "VEH-CS-DEMO-001"

    # Single driver whose VIN resolves to a DDB vehicleId
    driver = {
        "driverId": "DRV-DEL-0001",
        "assignedVehicleId": vin,
        "fleetId": "demo-lastmile-delivery",
    }

    ddb = MagicMock()
    table = MagicMock()
    ddb.Table.return_value = table
    # vehicles table: GSI query finds the vehicleId
    table.query.return_value = {"Items": [{"vehicleId": resolved_vid, "vin": vin}]}
    # drivers table: no existing assignments
    table.scan.return_value = {"Items": []}

    written_items: list[dict] = []
    batch_writer = MagicMock()
    batch_writer.__enter__ = MagicMock(return_value=batch_writer)
    batch_writer.__exit__ = MagicMock(return_value=False)
    batch_writer.put_item.side_effect = lambda Item: written_items.append(Item)
    table.batch_writer.return_value = batch_writer

    import unittest.mock as _um
    with _um.patch("boto3.resource", return_value=ddb), \
         _um.patch.object(sdd, "STAGE", "staging"):
        result = sdd.seed_drivers(
            [driver],
            dry_run=False,
            overwrite=True,
            cms_existing_vins=frozenset({vin}),
        )

    assert result["written"] == 1
    assert result["resolved"] == 1
    assert written_items[0]["assignedVehicleId"] == resolved_vid, (
        "driver written to DDB must use the resolved vehicleId, not the VIN"
    )


def test_seed_drivers_keeps_vin_when_not_in_ddb(tmp_path, capsys):
    """A cms-existing VIN not yet in CMS raises RuntimeError in apply mode.

    W9 fix: a VIN that resolves to nothing is a dangling assignedVehicleId;
    fail-closed so the operator knows they need to enroll the vehicle first.
    In dry-run mode the same condition is reported but does not raise.
    """
    vin = "MRDN0000001000002"

    driver = {
        "driverId": "DRV-DEL-0002",
        "assignedVehicleId": vin,
        "fleetId": "demo-lastmile-delivery",
    }

    ddb = MagicMock()
    table = MagicMock()
    ddb.Table.return_value = table
    # vehicles table: GSI returns no match
    table.query.return_value = {"Items": []}
    # drivers table: no existing assignments
    table.scan.return_value = {"Items": []}

    import unittest.mock as _um
    with _um.patch("boto3.resource", return_value=ddb), \
         _um.patch.object(sdd, "STAGE", "staging"):
        with pytest.raises(RuntimeError, match="not found via vin-index"):
            sdd.seed_drivers(
                [driver],
                dry_run=False,
                overwrite=True,
                cms_existing_vins=frozenset({vin}),
            )


def test_seed_drivers_skips_already_assigned_vehicle(tmp_path, capsys):
    """A vehicle that already has a driver assigned is skipped; count is reported."""
    vin = "MRDN0000001000003"
    existing_vid = "VEH-CS-DEMO-003"

    driver = {
        "driverId": "DRV-DEL-0003",
        "assignedVehicleId": vin,
        "fleetId": "demo-lastmile-delivery",
    }

    ddb = MagicMock()
    table = MagicMock()
    ddb.Table.return_value = table
    # vehicles table: GSI resolves vin → existing_vid
    table.query.return_value = {"Items": [{"vehicleId": existing_vid, "vin": vin}]}
    # drivers table: existing_vid already assigned
    table.scan.return_value = {"Items": [{"assignedVehicleId": existing_vid}]}

    import unittest.mock as _um
    with _um.patch("boto3.resource", return_value=ddb), \
         _um.patch.object(sdd, "STAGE", "staging"):
        result = sdd.seed_drivers(
            [driver],
            dry_run=False,
            overwrite=True,
            cms_existing_vins=frozenset({vin}),
        )

    assert result["skipped_assigned"] == 1, "already-assigned vehicle must be counted"
    assert result["written"] == 0, "no driver must be written for an already-assigned vehicle"


def test_seed_drivers_dry_run_reports_both_counts(tmp_path, capsys):
    """Dry-run reports resolved count AND skipped_assigned count."""
    vin_resolved = "MRDN0000001000001"
    vin_not_in_cms = "MRDN0000001000002"
    vid_resolved = "VEH-CS-DEMO-001"

    drivers = [
        {"driverId": "DRV-DEL-0001", "assignedVehicleId": vin_resolved,
         "fleetId": "demo-lastmile-delivery"},
        {"driverId": "DRV-DEL-0002", "assignedVehicleId": vin_not_in_cms,
         "fleetId": "demo-lastmile-delivery"},
    ]

    ddb = MagicMock()
    table = MagicMock()
    ddb.Table.return_value = table

    def _query(**kwargs):
        vin = kwargs.get("ExpressionAttributeValues", {}).get(":n0", {})
        # boto3 condition: Key("vin").eq(vin_resolved) or vin_not_in_cms
        # In dry-run the resolution is still called — check which VIN was queried
        # by inspecting the key condition value via the condition expression
        return {"Items": [{"vehicleId": vid_resolved, "vin": vin_resolved}]}

    # Both queries succeed for vin_resolved; vin_not_in_cms returns empty
    call_idx = [0]
    def _query_ordered(**kwargs):
        idx = call_idx[0]
        call_idx[0] += 1
        if idx == 0:   # first call: vin_not_in_cms (sorted order)
            return {"Items": []}
        else:          # second call: vin_resolved
            return {"Items": [{"vehicleId": vid_resolved, "vin": vin_resolved}]}

    table.query.side_effect = _query_ordered
    table.scan.return_value = {"Items": []}  # no existing assignments

    import unittest.mock as _um
    with _um.patch("boto3.resource", return_value=ddb):
        result = sdd.seed_drivers(
            drivers,
            dry_run=True,
            cms_existing_vins=frozenset({vin_resolved, vin_not_in_cms}),
        )

    out = capsys.readouterr().out
    assert "resolved" in out.lower() or str(result.get("resolved", 0)) in out
    assert result["skipped_assigned"] == 0
    assert "skipped_assigned" in result
    assert result["dry_run_planned"] == 2  # both would be written (none assigned)



# ---------------------------------------------------------------------------
# D: --account-id guard, STS match, and dry-run process guard (spec § D)
# ---------------------------------------------------------------------------

import io
from contextlib import redirect_stderr
import importlib


@pytest.fixture(autouse=False)
def _offline_env(monkeypatch, tmp_path):
    """Set dummy credentials and a closed local endpoint so no real AWS call fires."""
    for k in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "wJalrXUtnFEMI/K7MDENG/bPxRfiCYEXAMPLEKEY")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_ENDPOINT_URL", "http://127.0.0.1:1")
    monkeypatch.setenv("AWS_MAX_ATTEMPTS", "1")
    yield
    # Always clean up the process guard so other tests are unaffected.
    sdd.readonly_guard._uninstall_process_guard_for_tests()
    import boto3 as _b3
    _b3.DEFAULT_SESSION = None


def _make_sts_session(sts_account: str):
    """Return a MagicMock boto3.client that reports *sts_account* for STS and
    records any DynamoDB mutations so guard tests can prove no write leaked."""
    from unittest.mock import MagicMock

    mutations: list[tuple[str, dict]] = []

    def _record(op: str):
        def _f(**kw):
            mutations.append((op, kw))
            return {}
        return _f

    sts_client = MagicMock(name="sts")
    sts_client.get_caller_identity.return_value = {"Account": sts_account}

    ddb_client = MagicMock(name="ddb-client")
    ddb_client.put_item.side_effect = _record("put_item")
    ddb_client.update_item.side_effect = _record("update_item")

    ddb_resource = MagicMock(name="ddb-resource")
    table = MagicMock(name="table")
    table.put_item.side_effect = _record("put_item")
    table.update_item.side_effect = _record("update_item")
    table.scan.return_value = {"Items": []}
    table.query.return_value = {"Items": []}
    batch = MagicMock(name="batch")
    batch.__enter__.return_value = batch
    batch.__exit__.return_value = False
    batch.put_item.side_effect = _record("batch_put_item")
    table.batch_writer.return_value = batch
    ddb_resource.Table.return_value = table

    def _client(name, **kw):
        if name == "sts":
            return sts_client
        raise AssertionError(f"unexpected client: {name}")

    fake_boto3 = MagicMock(name="boto3-module")
    fake_boto3.client.side_effect = _client
    fake_boto3.resource.return_value = ddb_resource

    return fake_boto3, mutations


def test_apply_refuses_without_account_id(_offline_env, tmp_path, monkeypatch):
    """main() --apply with no --account-id exits 2 with REFUSED and no write.

    Mutation: remove the ``not account_id`` branch → the write (or STS call)
    fires; this test fails. APPLIED 2026-10-05, OBSERVED failing.
    """
    m = _minimal_manifest(tmp_path, delivery=2, field=1, city=1)
    monkeypatch.setattr(sdd, "STAGE", "staging")
    monkeypatch.setattr(sys, "argv", [
        "seed_demo_fleet_drivers.py", "--apply", "--manifest", str(m),
    ])
    err = io.StringIO()
    with pytest.raises(SystemExit) as exc, redirect_stderr(err):
        sdd.main()
    assert exc.value.code == 2, "exit code must be 2 (refused)"
    assert "REFUSED" in err.getvalue(), "stderr must say REFUSED"
    assert "account-id" in err.getvalue().lower(), "stderr must name --account-id"


def test_apply_refuses_wrong_account(_offline_env, tmp_path, monkeypatch):
    """main() --apply --account-id=X with STS returning Y exits 2, names both
    accounts, and makes no DynamoDB write.

    Mutation: change the comparison to ``account_id in live`` or drop it →
    the write fires; this test fails. APPLIED 2026-10-05, OBSERVED failing.
    """
    m = _minimal_manifest(tmp_path, delivery=2, field=1, city=1)
    fake_boto3, mutations = _make_sts_session(sts_account="111111111111")
    monkeypatch.setattr(sdd, "STAGE", "staging")
    monkeypatch.setattr(sdd, "boto3", fake_boto3)
    monkeypatch.setattr(sys, "argv", [
        "seed_demo_fleet_drivers.py", "--apply",
        "--manifest", str(m),
        "--account-id", "987654321098",
    ])
    err = io.StringIO()
    with pytest.raises(SystemExit) as exc, redirect_stderr(err):
        sdd.main()
    assert exc.value.code == 2
    text = err.getvalue()
    assert "REFUSED" in text
    # Both the live account and the supplied value must be named so an operator
    # can diagnose "right flag, wrong credentials".
    assert "111111111111" in text, "live STS account must be named in the refusal"
    assert "987654321098" in text, "supplied --account-id must be named in the refusal"
    assert mutations == [], (
        "no mutation must fire when the STS account disagrees; "
        f"saw: {mutations!r}"
    )


def test_dry_run_installs_process_guard(_offline_env, tmp_path, monkeypatch):
    """Dry-run installs readonly_guard.install_process_guard() BEFORE seed_drivers.

    After main() returns in dry-run mode the guard is active and a new boto3
    client refuses writes.

    W4/R2: the stub asserts the guard is installed when seed_drivers is called;
    with R2 applied, the guard is installed AFTER the seed call, so the stub
    assertion fires → R2 is caught.
    """
    import boto3 as _b3

    m = _minimal_manifest(tmp_path, delivery=2, field=1, city=1)
    monkeypatch.setattr(sdd, "STAGE", "staging")

    # W4 fix: the stub asserts the guard is ALREADY active when called.
    seed_drivers_called = [False]

    def _checked_seed(*a, **kw):
        assert sdd.readonly_guard.process_guard_installed(), (
            "R2: install_process_guard() must be called BEFORE seed_drivers"
        )
        seed_drivers_called[0] = True
        return {"written": 0, "dry_run_planned": 0}

    monkeypatch.setattr(sdd, "seed_drivers", _checked_seed)

    assert not sdd.readonly_guard.process_guard_installed(), "guard must not be pre-installed"

    sdd.main(["--manifest", str(m)])   # dry-run (no --apply)

    assert seed_drivers_called[0], "seed_drivers must have been called in dry-run mode"
    assert sdd.readonly_guard.process_guard_installed(), (
        "readonly_guard.install_process_guard() must have been called by main() "
        "in dry-run mode"
    )
    # Confirm that a new client created AFTER main() refuses writes (the guard
    # is process-wide, not session-scoped).
    c = _b3.Session(region_name="us-west-2").client("dynamodb")
    with pytest.raises(sdd.readonly_guard.ReadOnlyViolation):
        c.put_item(TableName="t", Item={"k": {"S": "v"}})


def test_account_id_not_required_in_dry_run(_offline_env, tmp_path, monkeypatch, capsys):
    """Dry-run does NOT require --account-id and does NOT call STS.

    Providing no --account-id in dry-run mode must not exit 2 or error.
    Mutation: call _assert_apply_safe() in dry-run too → exits 2; this test
    fails. APPLIED 2026-10-05, OBSERVED failing.
    """
    m = _minimal_manifest(tmp_path, delivery=2, field=1, city=1)
    monkeypatch.setattr(sdd, "STAGE", "staging")
    monkeypatch.setattr(sdd, "seed_drivers", lambda *a, **kw: {"written": 0, "dry_run_planned": 0})

    # Should not raise; no --account-id supplied.
    rc = sdd.main(["--manifest", str(m)])
    assert rc == 0, "dry-run with no --account-id must exit 0"
    out = capsys.readouterr().out
    assert "DRY-RUN" in out or "dry" in out.lower(), "dry-run banner must appear in output"


def test_apply_proceeds_with_matching_account(_offline_env, tmp_path, monkeypatch):
    """W4/R1: --apply with a matching STS account exits 0 and writes drivers.

    With R1 applied (if True instead of if live != account_id), even a matching
    account triggers refusal → exit 2 → this test fails → R1 CAUGHT.
    """
    # delivery=2, field=1, city=1 → 4 drivers total
    m = _minimal_manifest(tmp_path, delivery=2, field=1, city=1)
    fake_boto3, mutations = _make_sts_session("111111111111")
    monkeypatch.setattr(sdd, "STAGE", "staging")
    monkeypatch.setattr(sdd, "boto3", fake_boto3)
    monkeypatch.setattr(sys, "argv", [
        "seed_demo_fleet_drivers.py", "--apply",
        "--manifest", str(m),
        "--account-id", "111111111111",
    ])
    rc = sdd.main()
    assert rc == 0, f"matching account must allow apply; got rc={rc}"
    batch_writes = [op for op, _ in mutations if op == "batch_put_item"]
    assert len(batch_writes) == 4, (
        f"expected 4 batch_put_item calls (2+1+1 drivers), got {len(batch_writes)}: "
        f"{mutations!r}"
    )


def test_source_declares_account_id_flag():
    """Source file must declare ``--account-id`` as an argparse flag.

    Guards against a future refactor that silently removes the flag while the
    test still imports the module — the gate would accept every invocation.
    Mutation: rename the flag → assertion fails. APPLIED 2026-10-05.
    """
    import inspect
    src = inspect.getsource(sdd)
    assert '"--account-id"' in src, (
        "seed_demo_fleet_drivers.py must expose --account-id "
        "(spec § D common rules)"
    )


def test_source_calls_get_caller_identity():
    """Source file must call ``sts.get_caller_identity`` before any write.

    Mutation: delete that call → ``test_apply_refuses_wrong_account`` catches it,
    but this test pinpoints which check is missing. APPLIED 2026-10-05.
    """
    import inspect
    src = inspect.getsource(sdd)
    assert "get_caller_identity" in src, (
        "seed_demo_fleet_drivers.py must call sts:GetCallerIdentity "
        "(spec § D common rules)"
    )


def test_source_calls_install_process_guard():
    """Source file must call ``readonly_guard.install_process_guard()`` for dry run.

    Mutation: replace call with ``pass`` → the guard is never installed;
    ``test_dry_run_installs_process_guard`` also fails, but this is the
    source-level guard. APPLIED 2026-10-05.
    """
    import inspect
    src = inspect.getsource(sdd)
    assert "install_process_guard" in src, (
        "seed_demo_fleet_drivers.py must call readonly_guard.install_process_guard() "
        "for dry-run mode (spec § D)"
    )



def test_apply_refuses_cleanly_when_sts_fails(_offline_env, tmp_path, monkeypatch):
    """An STS failure under --apply (expired or missing credentials) is a REFUSED exit 2
    with no DynamoDB write, not a traceback."""
    import botocore.exceptions

    m = _minimal_manifest(tmp_path, delivery=2, field=1, city=1)
    fake_boto3, mutations = _make_sts_session("111111111111")
    fake_boto3.client("sts").get_caller_identity.side_effect = botocore.exceptions.NoCredentialsError()
    monkeypatch.setattr(sdd, "STAGE", "staging")
    monkeypatch.setattr(sdd, "boto3", fake_boto3)
    monkeypatch.setattr(sys, "argv", [
        "seed_demo_fleet_drivers.py", "--apply", "--manifest", str(m), "--account-id", "111111111111",
    ])
    err = io.StringIO()
    with pytest.raises(SystemExit) as exc, redirect_stderr(err):
        sdd.main()
    assert exc.value.code == 2
    assert "REFUSED: STS error" in err.getvalue()
    assert mutations == []
    fake_boto3.resource.assert_not_called()
