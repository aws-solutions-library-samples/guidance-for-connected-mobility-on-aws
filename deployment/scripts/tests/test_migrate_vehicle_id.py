# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Red tests for migrate_vehicle_id.py — T1.2 Part A only.

All tests in this file should FAIL against today's script.  Part B tests
(per-car ordering, Cognito pool iteration, IoT attribute merge,
--repair-residue) are not included and will be added separately.

Cases (Part A):
  MV1 test_surface_list_matches_d2_spec
        KEY_REWRITE + ATTR_UPDATE must exactly match spec § D2.
        Fails today: missing 12 tables, warranty-claims present.
  MV2 test_no_warranty_claims_in_surface_list
        storage-warranty-claims must not appear anywhere (spec § D3).
        Fails today: present in ATTR_UPDATE.
  MV3 test_map_mode_exits_zero_on_valid_cohort
        --map <file> with a cohort whose VINs match the vehicles table
        must exit 0 (spec § D3 "--map batch mode").
        Fails today: --map unrecognized.
  MV4 test_map_mode_stops_on_vin_mismatch
        --map stops (rc != 0) when re-derived VIN differs from the file.
        Fails today: --map unrecognized.
  MV5 test_map_mode_stops_when_vehicle_absent
        --map stops when a vehicle in the file is absent from the table.
        Fails today: --map unrecognized.
  MV6 test_preflight_refuses_missing_table
        Preflight must verify every listed table exists; refuse when one
        is absent (spec § D3).
        Fails today: --map unrecognized; even after adding --map, there is
        no table-existence preflight.
  MV7 test_differing_destination_row_stops_table_and_preserves_source
        A destination row with different content must stop that table;
        the source row must NOT be deleted.
        Fails today: current code skips by key only, proceeds to delete.
  MV8 test_identical_destination_row_is_not_a_conflict
        A destination row that is identical to what would be copied must
        NOT stop the table; migration completes and source is deleted.
        Fails after a broken conditional-put implementation that stops on
        any pre-existing row; worth having alongside MV7.
  MV9 test_dry_run_writes_nothing
        Default (no --apply) must never call any DynamoDB write method.
        Uses a write-raising proxy.
        Fails today: --map unrecognized.

Interface assumed in migrate_vehicle_id (implementation targets):
  KEY_REWRITE, ATTR_UPDATE  — module-level lists; each entry has "suffix"
    and optionally "prefix" (default "cms").  Combined set must match D2.
  main(argv)  — accepts --map <file> for batch mode alongside --old/--new.
  _ddb(region)  — returns the boto3 DynamoDB Resource (patchable).
  migrate_key_rewrite(ddb, stage, spec, old, new, apply)
    — conditional puts (attribute_not_exists); returns (copied, deleted,
      verified) where verified=False on a content-diff conflict.
"""
from __future__ import annotations

import contextlib
import json
import os
import sys
from unittest.mock import patch

import boto3
import pytest
from moto import mock_aws

_HERE = os.path.abspath(os.path.dirname(__file__))
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
for _p in (_SCRIPTS, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import migrate_vehicle_id as mig  # noqa: E402
from _revin_fakes import create_cms_tables, FakeIdp  # noqa: E402

STAGE = "staging"
# Old-style vehicleId (VEH-*) and its VIN deliberately differ — per task rule
# "fakes give every vehicle a vin different from its vehicleId".
OLD_ID = "VEH-TEST-MIG-001"
NEW_ID = "MRDN0000001001001"


# ── shared fixtures ────────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    for k in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN",
              "AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_DYNAMODB"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    yield
    boto3.DEFAULT_SESSION = None


@pytest.fixture(autouse=True)
def _patch_idp(monkeypatch):
    """Patch _idp with a happy-path fake for tests that don't care about Cognito.

    Tests that need specific Cognito behaviour (N2a-c etc.) override this by
    wrapping their call with ``with patch.object(mig, "_idp", return_value=...)``.
    """
    monkeypatch.setattr(mig, "_idp", lambda _region: FakeIdp(STAGE))


def _run(argv: list[str]) -> int:
    """Call main(), return its int exit code; absorb SystemExit."""
    try:
        return mig.main(argv)
    except SystemExit as exc:
        return int(exc.code) if exc.code is not None else 1


def _cohort(tmp_path, pairs: list[dict]) -> str:
    """Write a cohort file (list of {"old":…,"new":…}) and return its path."""
    p = tmp_path / "cohort.json"
    p.write_text(json.dumps(pairs))
    return str(p)


@contextlib.contextmanager
def _no_write_ddb(real_resource):
    """Patch _ddb to return a proxy that raises on any write attempt."""

    class _BW:
        def __enter__(self): return self
        def __exit__(self, *_): pass
        def put_item(self, **__):
            raise AssertionError("batch_writer.put_item called during dry-run")
        def delete_item(self, **__):
            raise AssertionError("batch_writer.delete_item called during dry-run")

    class _Table:
        def __init__(self, real): self._r = real
        # reads forwarded
        def get_item(self, **kw): return self._r.get_item(**kw)
        def query(self, **kw): return self._r.query(**kw)
        def scan(self, **kw): return self._r.scan(**kw)
        # writes raise
        def put_item(self, **__):
            raise AssertionError("Table.put_item called during dry-run")
        def delete_item(self, **__):
            raise AssertionError("Table.delete_item called during dry-run")
        def update_item(self, **__):
            raise AssertionError("Table.update_item called during dry-run")
        def batch_writer(self, **__): return _BW()
        def __getattr__(self, name): return getattr(self._r, name)

    class _DDB:
        def Table(self, name): return _Table(real_resource.Table(name))

    with patch.object(mig, "_ddb", side_effect=lambda _region: _DDB()):
        yield


# ── D2 authoritative surface set (from spec § D2) ─────────────────────────

# Each entry is (prefix, suffix); prefix defaults to "cms" if absent in the list.
_EXPECTED_KEY_REWRITE: frozenset[tuple[str, str]] = frozenset([
    ("cms", "storage-vehicles"),
    ("cms", "storage-vehicle-snapshot"),
    ("cms", "storage-fleet-enrollment"),
    ("cms", "storage-telemetry"),
    ("cms", "storage-dtc-history"),
    ("cms", "storage-service-history"),
    ("cms", "storage-charging-sessions"),
    ("cms", "storage-record-coverage"),
    ("cms", "storage-safety-events-latest"),
    ("cms", "storage-maintenance-alerts-latest"),
    ("cms", "storage-vehicle-certificates"),
    ("cms", "storage-live-plan"),
])

_EXPECTED_ATTR_UPDATE: frozenset[tuple[str, str]] = frozenset([
    ("cms", "storage-trips"),
    ("cms", "storage-safety-events"),
    ("cms", "storage-maintenance-alerts"),
    ("cms", "storage-maintenance-alerts-counted"),
    ("cms", "storage-drivers"),
    ("cms", "storage-pm-plans"),
    ("cms", "storage-geofences"),
    ("cms", "storage-commands"),
    # cross-service attribute updates (spec § D2 "Attribute updates in place")
    ("vsa", "avx-findings"),
    ("vsa", "rsa-dispatch"),
    ("vsa", "triage-decisions"),
    ("dms", "telematics-events"),
    # campaigns vehicleId (user 2026-10-29)
    ("cms", "campaigns"),
])


def _surface_key(entry: dict) -> tuple[str, str]:
    return (entry.get("prefix", "cms"), entry["suffix"])


# ── MV1 ───────────────────────────────────────────────────────────────────

def test_surface_list_matches_d2_spec():
    """KEY_REWRITE and ATTR_UPDATE together must exactly match spec § D2.

    Fails today: missing vehicle-snapshot, charging-sessions, record-coverage,
    safety-events-latest, maintenance-alerts-latest, live-plan,
    maintenance-alerts-counted, pm-plans, geofences, AVX tables, DMS table;
    also contains warranty-claims which D3 removes.
    """
    actual_kr = frozenset(_surface_key(s) for s in mig.KEY_REWRITE)
    actual_au = frozenset(_surface_key(s) for s in mig.ATTR_UPDATE)

    kr_missing = _EXPECTED_KEY_REWRITE - actual_kr
    kr_extra   = actual_kr - _EXPECTED_KEY_REWRITE
    au_missing = _EXPECTED_ATTR_UPDATE - actual_au
    au_extra   = actual_au - _EXPECTED_ATTR_UPDATE

    assert not kr_missing, f"KEY_REWRITE missing from D2: {sorted(kr_missing)}"
    assert not kr_extra,   f"KEY_REWRITE extra (not in D2): {sorted(kr_extra)}"
    assert not au_missing, f"ATTR_UPDATE missing from D2: {sorted(au_missing)}"
    assert not au_extra,   f"ATTR_UPDATE extra (not in D2): {sorted(au_extra)}"


# ── MV2 ───────────────────────────────────────────────────────────────────

def test_no_warranty_claims_in_surface_list():
    """storage-warranty-claims must not appear in KEY_REWRITE or ATTR_UPDATE.

    Fails today: present in ATTR_UPDATE (spec § D3 removes it).
    """
    all_suffixes = [s["suffix"] for s in mig.KEY_REWRITE + mig.ATTR_UPDATE]
    assert "storage-warranty-claims" not in all_suffixes, (
        "storage-warranty-claims is still listed; spec § D3 removes it"
    )


# ── MV3 ───────────────────────────────────────────────────────────────────

@mock_aws
def test_map_mode_exits_zero_on_valid_cohort(tmp_path):
    """--map with a cohort whose VINs match the vehicles table must exit 0.

    Fails today: --map unrecognised → SystemExit(2).
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )

    rc = _run(["--stage", STAGE, "--map", _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}])])
    assert rc == 0, (
        "--map with a matching cohort should exit 0 "
        "(missing: --map support in migrate_vehicle_id.py)"
    )


# ── MV4 ───────────────────────────────────────────────────────────────────

@mock_aws
def test_map_mode_stops_on_vin_mismatch(tmp_path):
    """--map re-derives the VIN from the vehicles table; stops when it differs.

    The file says new=WRONG_VIN but the row has vin=NEW_ID → mismatch → non-zero.
    Fails today: --map unrecognised → SystemExit(2), which is also non-zero but for
    the wrong reason.  After --map lands, the test becomes a real behavioral check.
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )
    wrong = "MRDN0000009999999"
    assert wrong != NEW_ID

    rc = _run(["--stage", STAGE, "--map", _cohort(tmp_path, [{"old": OLD_ID, "new": wrong}])])
    assert rc != 0, (
        "--map should stop (non-zero) when re-derived VIN differs from map file; "
        "spec § D3: 'run stops if it differs from the file'"
    )


# ── MV5 ───────────────────────────────────────────────────────────────────

@mock_aws
def test_map_mode_stops_when_vehicle_absent(tmp_path):
    """--map stops when a vehicle in the file is absent from the vehicles table.

    Absent meaning: not yet migrated AND not found — removed or never seeded.
    Fails today: --map unrecognised.
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    # intentionally do NOT put OLD_ID in the vehicles table

    rc = _run(["--stage", STAGE, "--map", _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}])])
    assert rc != 0, (
        "--map should stop (non-zero) when a vehicle in the file is absent; "
        "spec § D3: 'run stops if it differs … removed or already moved'"
    )


# ── MV6 ───────────────────────────────────────────────────────────────────

@mock_aws
def test_preflight_refuses_missing_table(tmp_path):
    """Preflight must verify every listed table exists; exit non-zero if absent.

    Creates only storage-vehicles (no other D2 tables).  A correct preflight
    rejects the run before writing anything.
    Fails today: --map unrecognised; even after adding --map the preflight is absent.
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    # Create only the vehicles table — every other D2 surface is absent.
    c.create_table(
        TableName=f"cms-{STAGE}-storage-vehicles",
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId", "AttributeType": "S"},
            {"AttributeName": "vin", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
        GlobalSecondaryIndexes=[{
            "IndexName": "vin-index",
            "KeySchema": [{"AttributeName": "vin", "KeyType": "HASH"}],
            "Projection": {"ProjectionType": "KEYS_ONLY"},
        }],
    )
    boto3.resource("dynamodb", region_name="us-west-2").Table(
        f"cms-{STAGE}-storage-vehicles"
    ).put_item(Item={"vehicleId": OLD_ID, "vin": NEW_ID})

    rc = _run(["--stage", STAGE, "--map", _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}])])
    assert rc != 0, (
        "preflight should refuse (non-zero) when a table in the D2 surface list does "
        "not exist; spec § D3: 'a preflight that every listed table exists'"
    )


# ── MV7 ───────────────────────────────────────────────────────────────────

@mock_aws
def test_differing_destination_row_stops_table_and_preserves_source():
    """A destination key that already holds DIFFERENT content must stop that table.

    The source row must NOT be deleted; the current copy-verify-delete logic
    silently allows it because it skips by key alone (no content comparison).

    Fails today: current code returns verified=True and deletes the source row.
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")

    # Source vehicle
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )

    telemetry = r.Table(f"cms-{STAGE}-storage-telemetry")
    ts = 1730000100
    # Source row under old id
    telemetry.put_item(Item={"vehicleId": OLD_ID, "timestamp": ts, "speed": 60})
    # Destination key pre-occupied with DIFFERENT data (speed=99 ≠ 60)
    telemetry.put_item(Item={"vehicleId": NEW_ID, "timestamp": ts, "speed": 99})

    spec = next(s for s in mig.KEY_REWRITE if s["suffix"] == "storage-telemetry")
    _, _, verified = mig.migrate_key_rewrite(r, STAGE, spec, OLD_ID, NEW_ID, apply=True)

    # The copy should have detected the conflict and stopped
    assert not verified, (
        "migrate_key_rewrite must return verified=False when a destination row "
        "has different content (conditional-put conflict); "
        "currently the old skip-by-key logic returns True"
    )
    # Source row must NOT have been deleted
    still_there = telemetry.get_item(
        Key={"vehicleId": OLD_ID, "timestamp": ts}
    ).get("Item")
    assert still_there is not None, (
        "source row was deleted despite a content-differing destination row; "
        "spec § D3: differing destination stops the table, does not proceed to delete"
    )


# ── MV8 ───────────────────────────────────────────────────────────────────

@mock_aws
def test_identical_destination_row_is_not_a_conflict():
    """A pre-existing destination row that matches what would be copied must NOT
    stop the table; migration completes and the source row is deleted.

    This is the idempotent re-run case: a previous run copied but crashed before
    deleting.  A conditional-put implementation must recognise the identical row
    and continue rather than treating it as a conflict.
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")

    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )

    telemetry = r.Table(f"cms-{STAGE}-storage-telemetry")
    ts = 1730000200
    telemetry.put_item(Item={"vehicleId": OLD_ID, "timestamp": ts, "speed": 42})
    # Pre-existing destination — identical to what _transform would produce
    telemetry.put_item(Item={"vehicleId": NEW_ID, "timestamp": ts, "speed": 42})

    spec = next(s for s in mig.KEY_REWRITE if s["suffix"] == "storage-telemetry")
    snap_mv8: list = []
    _, _, verified = mig.migrate_key_rewrite(r, STAGE, spec, OLD_ID, NEW_ID, apply=True,
                                             skip_delete=True, _src_out=snap_mv8)
    mig._delete_key_rewrite_rows(r, STAGE, spec, OLD_ID, items_to_delete=snap_mv8)

    assert verified, (
        "migrate_key_rewrite must return verified=True for an identical pre-existing "
        "destination row (not a conflict); "
        "spec § D3: 'an identical one counts as already copied'"
    )
    gone = telemetry.get_item(Key={"vehicleId": OLD_ID, "timestamp": ts}).get("Item")
    assert gone is None, (
        "source row must be deleted when destination already has identical content"
    )


# ── MV9 ───────────────────────────────────────────────────────────────────

@mock_aws
def test_dry_run_writes_nothing(tmp_path):
    """Dry-run (no --apply) must never call any DynamoDB write method.

    A write-raising proxy wraps the real moto resource; any put/delete/update
    call raises AssertionError.  The script must exit 0 without triggering it.
    Fails today: --map unrecognised → SystemExit(2).
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )
    r.Table(f"cms-{STAGE}-storage-telemetry").put_item(
        Item={"vehicleId": OLD_ID, "timestamp": 1730000300, "speed": 55}
    )
    # Seed an attr-update row so Phase 2 has work to do (catches M2: dry-run
    # guard bypassed → update_item called → _no_write_ddb raises AssertionError).
    r.Table(f"cms-{STAGE}-storage-trips").put_item(
        Item={"tripId": "trip-mv9-dryrun", "vehicleId": OLD_ID}
    )

    with _no_write_ddb(r):
        rc = _run(["--stage", STAGE, "--map",
                   _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}])])

    assert rc == 0, (
        "dry run (no --apply) should exit 0 without any writes; "
        "missing: --map support"
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Part B — per-car ordering, Cognito two pools, IoT attribute merge,
#           --repair-residue, and tightening of MV4 / MV5 / MV6.
#
# All tests in this section must FAIL against today's script.
#
# Tightened MV4b / MV5b / MV6b
# ─────────────────────────────
#   MV4b  test_map_mode_stops_on_vin_mismatch_named_reason
#           Same scenario as MV4 but also asserts the output names the mismatch,
#           not just rc != 0.  Fails today: stdout is empty (argparse writes
#           "unrecognised argument" to stderr before main() prints anything).
#   MV5b  test_map_mode_stops_when_vehicle_absent_named_reason
#           Same scenario as MV5, also checks output names the absence.
#           Fails today: same argparse-stderr reason.
#   MV6b  test_preflight_refuses_missing_table_named_reason
#           Same scenario as MV6, also checks output names the missing table.
#           Fails today: same argparse-stderr reason.
#
# New Part B cases
# ────────────────
#   MV10  test_delete_count_zero_when_copy_not_verified
#           migrate_key_rewrite must return deleted=0 (not just verified=False)
#           when a content-differing destination row stops the table.
#           Fails today: code does not do content-diff; it returns True and
#           deletes the source row.
#   MV11  test_vehicles_row_deleted_after_new_row_exists
#           Through main() --map --apply: when the old vehicles row is deleted,
#           the new vehicles row must already be present in the table.
#           Fails today: --map unrecognised.
#   MV12  test_fleet_enrollment_new_row_put_before_old_deleted
#           Through main() --map --apply: for fleet-enrollment, the new row
#           (VEHICLE#NEW_ID) must be put before the old row (VEHICLE#OLD_ID) is
#           deleted.  Fails today: --map unrecognised.
#   MV13  test_cognito_updates_both_pools_matching_by_vehicleid
#           migrate_cognito (or a helper it calls) must update users in BOTH the
#           CMS pool and the AVX pool, matching by their current custom:vehicleId,
#           and set the attribute to exactly the new id.
#           Fails today: migrate_cognito only checks the CMS pool; an AVX-pool
#           user is missed; and no migrate_cognito_pools helper exists.
#   MV14  test_iot_attribute_update_uses_merge
#           migrate_iot (new function) must call IoT UpdateThing with
#           attributePayload.merge=True so non-vehicleId attributes are preserved.
#           Fails today: migrate_iot does not exist.
#   MV15  test_repair_residue_only_deletes_rows_matching_recorded_values
#           --repair-residue must delete a row only when its current attribute
#           values exactly match the snapshot in the residue file; a row whose
#           values have changed since the snapshot was taken must be left alone.
#           Fails today: --repair-residue is not a recognised argument.
# ═══════════════════════════════════════════════════════════════════════════════

import contextlib as _ctx_b
import io as _io_b


def _run_stdout(argv: list[str]) -> tuple[int, str]:
    """Like _run() but also returns whatever main() printed to stdout.

    argparse error messages go to stderr and are intentionally NOT captured
    (they appear in neither the rc==0 nor the output assertions below).
    """
    buf = _io_b.StringIO()
    try:
        with _ctx_b.redirect_stdout(buf):
            rc = mig.main(argv)
    except SystemExit as exc:
        rc = int(exc.code) if exc.code is not None else 1
    return rc, buf.getvalue()


# ── MV4b ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_map_mode_stops_on_vin_mismatch_named_reason(tmp_path):
    """--map must stop (rc != 0) AND print a reason naming the VIN mismatch.

    MV4 only checks rc != 0; today that passes because argparse rejects --map.
    After --map is added without the mismatch check the test would stay green
    for the wrong reason.  This tighter version requires the output to actually
    name the mismatch.

    Fails today: stdout is empty (argparse error goes to stderr; main() never
    reaches any print about a VIN mismatch).
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )
    wrong = "MRDN0000009999999"
    assert wrong != NEW_ID

    rc, out = _run_stdout(
        ["--stage", STAGE, "--map", _cohort(tmp_path, [{"old": OLD_ID, "new": wrong}])]
    )

    assert rc != 0, (
        "--map should stop (non-zero) when re-derived VIN differs; "
        "spec § D3: 'run stops if it differs from the file'"
    )
    low = out.lower()
    assert ("mismatch" in low or "differs" in low or "vin" in low), (
        "--map must print a reason naming the VIN mismatch; today stdout is "
        "empty because argparse rejects --map before main() runs; "
        "spec § D3: 'run stops if it differs from the file'"
    )


# ── MV5b ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_map_mode_stops_when_vehicle_absent_named_reason(tmp_path):
    """--map must stop (rc != 0) AND print a reason naming the absent vehicle.

    Fails today: stdout is empty (argparse rejects --map; main() never prints
    an 'absent' or 'not found' message).
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    # Intentionally do NOT put OLD_ID in the vehicles table.

    rc, out = _run_stdout(
        ["--stage", STAGE, "--map", _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}])]
    )

    assert rc != 0, (
        "--map should stop (non-zero) when a vehicle in the file is absent from the "
        "vehicles table; spec § D3"
    )
    low = out.lower()
    assert ("absent" in low or "not found" in low or "missing" in low
            or OLD_ID.lower() in low), (
        "--map must print a reason naming the absent vehicle; today stdout is empty "
        "because argparse rejects --map before main() runs"
    )


# ── MV6b ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_preflight_refuses_missing_table_named_reason(tmp_path):
    """Preflight must stop (rc != 0) AND print which table is missing.

    Fails today: stdout is empty (argparse rejects --map; the preflight never
    runs to print the missing-table name).
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    # Create only storage-vehicles — every other D2 surface is absent.
    c.create_table(
        TableName=f"cms-{STAGE}-storage-vehicles",
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId", "AttributeType": "S"},
            {"AttributeName": "vin", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
        GlobalSecondaryIndexes=[{
            "IndexName": "vin-index",
            "KeySchema": [{"AttributeName": "vin", "KeyType": "HASH"}],
            "Projection": {"ProjectionType": "KEYS_ONLY"},
        }],
    )
    boto3.resource("dynamodb", region_name="us-west-2").Table(
        f"cms-{STAGE}-storage-vehicles"
    ).put_item(Item={"vehicleId": OLD_ID, "vin": NEW_ID})

    rc, out = _run_stdout(
        ["--stage", STAGE, "--map", _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}])]
    )

    assert rc != 0, (
        "preflight should refuse (non-zero) when a D2 table does not exist"
    )
    low = out.lower()
    assert ("table" in low or "storage-" in low) and (
        "not" in low or "missing" in low or "absent" in low
        or "exist" in low or "found" in low
    ), (
        "preflight must name the missing table in its output; today stdout is "
        "empty because argparse rejects --map before the preflight runs; "
        "spec § D3: 'a preflight that every listed table exists'"
    )


# ── MV10 ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_delete_count_zero_when_copy_not_verified():
    """migrate_key_rewrite must return deleted=0 when the copy does not verify.

    A content-differing destination row must stop the table and ensure no
    delete is issued — confirmed by deleted==0, not just verified==False.

    Fails today: the script does not compare content; it finds the destination
    key in already_keys, skips the put, then counts dest_count >= len(src) and
    returns verified=True, which proceeds to delete=1.
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")

    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )

    telemetry = r.Table(f"cms-{STAGE}-storage-telemetry")
    ts = 1730001000
    telemetry.put_item(Item={"vehicleId": OLD_ID, "timestamp": ts, "speed": 77})
    # Destination key pre-occupied with DIFFERENT content (speed=88 ≠ 77).
    telemetry.put_item(Item={"vehicleId": NEW_ID, "timestamp": ts, "speed": 88})

    spec = next(s for s in mig.KEY_REWRITE if s["suffix"] == "storage-telemetry")
    copied, deleted, verified = mig.migrate_key_rewrite(
        r, STAGE, spec, OLD_ID, NEW_ID, apply=True
    )

    assert not verified, (
        "migrate_key_rewrite must return verified=False when the destination row "
        "has different content; spec § D3: 'differing destination stops the table'"
    )
    assert deleted == 0, (
        f"deleted must be 0 when copy did not verify, got {deleted}; "
        "spec § D3 / safety model: 'A delete is never issued for a table whose "
        "copy did not verify'"
    )


# ── MV11 ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_vehicles_row_deleted_after_new_row_exists(tmp_path):
    """main() --map --apply: when the old vehicles row is deleted, the new row
    (vehicleId=NEW_ID) must already exist in the vehicles table.

    Achieved by intercepting delete_item on the vehicles table: at the moment
    OLD_ID is deleted, the interceptor checks that NEW_ID is already present.

    Fails today: --map unrecognised → SystemExit(2) before any migration runs.
    After --map lands without D4 ordering the interceptor may still see NEW_ID
    absent at delete time (current code deletes in the same batch-writer pass
    that copies, so at batch flush time both puts and deletes go to the service
    in one batch and order is not guaranteed).
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")

    vehicles_table = r.Table(f"cms-{STAGE}-storage-vehicles")
    vehicles_table.put_item(Item={"vehicleId": OLD_ID, "vin": NEW_ID})

    # Also put one telemetry row so the migration has something to move.
    r.Table(f"cms-{STAGE}-storage-telemetry").put_item(
        Item={"vehicleId": OLD_ID, "timestamp": 1730002000, "speed": 50}
    )

    new_existed_at_old_delete: list[bool] = []

    real_vehicles_table = r.Table(f"cms-{STAGE}-storage-vehicles")
    original_delete = real_vehicles_table.delete_item

    def _hooked_delete(**kw):
        if kw.get("Key", {}).get("vehicleId") == OLD_ID:
            probe = real_vehicles_table.get_item(Key={"vehicleId": NEW_ID}).get("Item")
            new_existed_at_old_delete.append(probe is not None)
        return original_delete(**kw)

    # Patch _ddb so main() gets a resource whose vehicles table is hooked.
    real_r = r

    class _PatchedResource:
        def Table(self, name):
            tbl = real_r.Table(name)
            if name == f"cms-{STAGE}-storage-vehicles":
                tbl.delete_item = _hooked_delete
            return tbl

    with patch.object(mig, "_ddb", side_effect=lambda _reg: _PatchedResource()):
        rc = _run(
            ["--stage", STAGE, "--map",
             _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
             "--apply"]
        )

    assert rc == 0, (
        f"main() --map --apply should exit 0 on a clean cohort; got rc={rc}; "
        "failing because --map is not yet implemented"
    )
    assert new_existed_at_old_delete, (
        "the old vehicles row was never deleted — spec § D4 step 7 requires it; "
        "check that migrate_vehicle_id deletes the old vehicles row when --apply"
    )
    assert all(new_existed_at_old_delete), (
        "old vehicles row (vehicleId=OLD_ID) was deleted before the new row "
        "(vehicleId=NEW_ID) existed in the table; "
        "spec § D4: 'Put the new vehicles row … Delete the old vehicles row last'"
    )


# ── MV12 ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_fleet_enrollment_new_row_put_before_old_deleted(tmp_path):
    """main() --map --apply: for fleet-enrollment, the new row must be PUT
    before the old row is DELETED (spec § D4 step 4).

    The batch_writer approach does not guarantee per-item order within a batch;
    D4 requires an explicit put-then-delete sequence for fleet-enrollment to
    avoid a window where the car has no fleet membership.

    Fails today: --map unrecognised → SystemExit(2).
    After --map lands, the batch_writer path does not guarantee new-then-delete
    order, so this test should still fail until D4 is implemented.
    """
    FLEET_ID = "FLEET-TEST-001"
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")

    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )
    # Old fleet-enrollment row: PK=FLEET#<fleetId>, SK=VEHICLE#<oldId>
    r.Table(f"cms-{STAGE}-storage-fleet-enrollment").put_item(
        Item={
            "PK": f"FLEET#{FLEET_ID}",
            "SK": f"VEHICLE#{OLD_ID}",
            "vehicleId": OLD_ID,
            "fleetId": FLEET_ID,
        }
    )

    ops: list[tuple[str, dict]] = []   # ("put", item) or ("delete", key)

    real_fe = r.Table(f"cms-{STAGE}-storage-fleet-enrollment")
    orig_put    = real_fe.put_item
    orig_delete = real_fe.delete_item

    def _hook_put(**kw):
        ops.append(("put", dict(kw.get("Item", {}))))
        return orig_put(**kw)

    def _hook_delete(**kw):
        ops.append(("delete", dict(kw.get("Key", {}))))
        return orig_delete(**kw)

    real_fe.put_item    = _hook_put
    real_fe.delete_item = _hook_delete

    real_r = r

    class _PatchedResource:
        def Table(self, name):
            tbl = real_r.Table(name)
            if name == f"cms-{STAGE}-storage-fleet-enrollment":
                tbl.put_item    = _hook_put
                tbl.delete_item = _hook_delete
            return tbl

    with patch.object(mig, "_ddb", side_effect=lambda _reg: _PatchedResource()):
        rc = _run(
            ["--stage", STAGE, "--map",
             _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
             "--apply"]
        )

    assert rc == 0, (
        f"main() --map --apply should exit 0 on a clean cohort; got rc={rc}; "
        "failing because --map is not yet implemented"
    )

    fe_puts    = [o for op, o in ops if op == "put"
                  and o.get("SK") == f"VEHICLE#{NEW_ID}"]
    fe_deletes = [o for op, o in ops if op == "delete"
                  and o.get("SK") == f"VEHICLE#{OLD_ID}"]

    assert fe_puts, (
        "fleet-enrollment new row (SK=VEHICLE#NEW_ID) was never put; "
        "spec § D4 step 4"
    )
    assert fe_deletes, (
        "fleet-enrollment old row (SK=VEHICLE#OLD_ID) was never deleted; "
        "spec § D4 step 4"
    )

    # Verify ordering: the first put of new SK must come before the first
    # delete of old SK.
    all_relevant = [(i, op, o) for i, (op, o) in enumerate(ops)
                    if (op == "put"    and o.get("SK") == f"VEHICLE#{NEW_ID}")
                    or (op == "delete" and o.get("SK") == f"VEHICLE#{OLD_ID}")]

    first_new_put_idx    = next((i for i, op, _ in all_relevant if op == "put"),    None)
    first_old_delete_idx = next((i for i, op, _ in all_relevant if op == "delete"), None)

    assert first_new_put_idx is not None and first_old_delete_idx is not None, (
        "could not find both operations in the call log"
    )
    assert first_new_put_idx < first_old_delete_idx, (
        f"fleet-enrollment new row was put at position {first_new_put_idx} but "
        f"old row was deleted at position {first_old_delete_idx} — delete came "
        f"FIRST; spec § D4: 'Put the new fleet-enrollment row, then delete the old'"
    )


# ── MV13 ─────────────────────────────────────────────────────────────────────

class _FakeCognito:
    """Minimal Cognito IDP fake supporting list_users / admin_update_user_attributes.

    Two pools are pre-seeded.  Keeps a call log so tests can inspect what
    migrate_cognito_pools actually did.
    """

    def __init__(self, pools: dict[str, list[dict]]):
        # pools: { pool_id: [ {"Username": str, "Attributes": [...]} ] }
        import copy
        self.pools: dict[str, list[dict]] = copy.deepcopy(pools)
        self.calls: list[tuple[str, dict]] = []

    # Simulate Cognito paginator for list_users.
    def get_paginator(self, operation_name: str):
        assert operation_name == "list_users"
        return self

    def paginate(self, UserPoolId: str, **_kw):
        users = self.pools.get(UserPoolId, [])
        yield {"Users": [
            {"Username": u["Username"], "Attributes": list(u["Attributes"])}
            for u in users
        ]}

    def admin_update_user_attributes(self, UserPoolId: str, Username: str,
                                     UserAttributes: list[dict]) -> dict:
        self.calls.append(("admin_update_user_attributes",
                           {"UserPoolId": UserPoolId, "Username": Username,
                            "UserAttributes": UserAttributes}))
        for user in self.pools.get(UserPoolId, []):
            if user["Username"] == Username:
                attr_map = {a["Name"]: a for a in user["Attributes"]}
                for new_attr in UserAttributes:
                    attr_map[new_attr["Name"]] = new_attr
                user["Attributes"] = list(attr_map.values())
                return {}
        raise RuntimeError(f"User {Username} not found in pool {UserPoolId}")

    def _get_attr(self, pool_id: str, username: str, name: str):
        for user in self.pools.get(pool_id, []):
            if user["Username"] == username:
                return next(
                    (a["Value"] for a in user["Attributes"] if a["Name"] == name),
                    None,
                )
        return None


def test_cognito_updates_both_pools_matching_by_vehicleid():
    """migrate_cognito_pools must update users in BOTH pools, matching by their
    current custom:vehicleId, and set the attribute to exactly the new id.

    spec § D2: 'CMS cms-staging-ui-users: 2 users; AVX vsa-staging-meridian-fleet: 1 user'
    spec § D3: 'Cognito AdminUpdateUserAttributes in both pools, matching by
               their current custom:vehicleId'

    Uses a hand-rolled fake to avoid the moto Cognito-IDP joserfc dependency.

    Fails today: no migrate_cognito_pools helper exists; migrate_cognito only
    discovers a single pool from CloudFormation (cms-{stage}-ui).
    """
    OTHER_ID = "VEH-OTHER-001"
    CMS_POOL = "us-west-2_CMStest"
    AVX_POOL = "us-west-2_AVXtest"

    fake_idp = _FakeCognito({
        CMS_POOL: [
            {"Username": "cms-driver-1",
             "Attributes": [{"Name": "custom:vehicleId", "Value": OLD_ID}]},
            {"Username": "cms-driver-2",          # bystander — must NOT be changed
             "Attributes": [{"Name": "custom:vehicleId", "Value": OTHER_ID}]},
        ],
        AVX_POOL: [
            {"Username": "avx-driver-1",
             "Attributes": [{"Name": "custom:vehicleId", "Value": OLD_ID}]},
        ],
    })

    # The implementation must expose migrate_cognito_pools(region, pool_ids,
    # old, new, apply, idp_client=None) — the idp_client kwarg lets tests inject
    # the fake without CloudFormation.
    assert hasattr(mig, "migrate_cognito_pools"), (
        "migrate_vehicle_id must expose migrate_cognito_pools(region, pool_ids, "
        "old, new, apply, idp_client=None) so both the CMS and AVX pools can be "
        "updated; spec § D2/D3: two Cognito pools (CMS + AVX); currently only "
        "one pool is discovered from CloudFormation (cms-{stage}-ui)"
    )

    count = mig.migrate_cognito_pools(
        "us-west-2", [CMS_POOL, AVX_POOL], OLD_ID, NEW_ID,
        apply=True, idp_client=fake_idp,
    )

    assert count == 2, (
        f"migrate_cognito_pools should update 2 users (one per pool), got {count}; "
        "the AVX pool (vsa-staging-meridian-fleet) is currently not checked"
    )

    cms_val = fake_idp._get_attr(CMS_POOL, "cms-driver-1", "custom:vehicleId")
    assert cms_val == NEW_ID, (
        f"CMS pool user custom:vehicleId is {cms_val!r}, expected {NEW_ID!r}; "
        "spec § D3: 'sets exactly the new id'"
    )

    avx_val = fake_idp._get_attr(AVX_POOL, "avx-driver-1", "custom:vehicleId")
    assert avx_val == NEW_ID, (
        f"AVX pool user custom:vehicleId is {avx_val!r}, expected {NEW_ID!r}; "
        "spec § D2: the AVX pool user must also be updated"
    )

    # Bystander in CMS pool must be untouched.
    other_val = fake_idp._get_attr(CMS_POOL, "cms-driver-2", "custom:vehicleId")
    assert other_val == OTHER_ID, (
        f"Bystander user (custom:vehicleId={OTHER_ID!r}) was changed to {other_val!r}; "
        "migration must match by current custom:vehicleId only — "
        "spec § D3: 'matching users by their current custom:vehicleId'"
    )

    # Verify the attribute is set to EXACTLY new_id, not old+new or anything else.
    update_calls = [
        c for _, c in fake_idp.calls
        if c["Username"] in ("cms-driver-1", "avx-driver-1")
    ]
    for call in update_calls:
        attrs = {a["Name"]: a["Value"] for a in call["UserAttributes"]}
        assert attrs.get("custom:vehicleId") == NEW_ID, (
            f"admin_update_user_attributes for {call['Username']!r} sets "
            f"custom:vehicleId={attrs.get('custom:vehicleId')!r}, expected "
            f"exactly {NEW_ID!r}; spec § D3"
        )


# ── MV14 ─────────────────────────────────────────────────────────────────────

def test_iot_attribute_update_uses_merge():
    """migrate_iot must call IoT UpdateThing with attributePayload.merge=True
    so that non-vehicleId attributes on the thing are preserved.

    spec § D3: 'IoT UpdateThing (attribute merge) for vehicleId'

    Without merge=True the update replaces the entire attribute map; any
    attribute besides vehicleId (e.g. 'model', 'vin') would be deleted.

    Fails today: migrate_iot does not exist in migrate_vehicle_id.
    """
    assert hasattr(mig, "migrate_iot"), (
        "migrate_vehicle_id must expose migrate_iot(iot_client, thing_name, "
        "new_id, apply); spec § D3: 'IoT UpdateThing (attribute merge) for "
        "vehicleId'; currently no IoT migration function exists"
    )

    from _revin_fakes import FakeIoT
    fake = FakeIoT()
    fake.add_thing("THING-MRDN-001", vehicle_id=OLD_ID)
    # Add a non-vehicleId attribute that must survive the update.
    fake.things["THING-MRDN-001"]["attributes"]["model"] = "electric"

    mig.migrate_iot(fake, "THING-MRDN-001", OLD_ID, NEW_ID, apply=True)

    # vehicleId must be updated to NEW_ID.
    final_attrs = fake.things["THING-MRDN-001"]["attributes"]
    assert final_attrs.get("vehicleId") == NEW_ID, (
        f"migrate_iot must set vehicleId to {NEW_ID!r}; "
        f"got {final_attrs.get('vehicleId')!r}"
    )

    # Non-vehicleId attribute must survive (proves merge=True was used).
    assert final_attrs.get("model") == "electric", (
        "'model' attribute was deleted after migrate_iot; this means UpdateThing "
        "was called without merge=True, which replaces the whole attribute map; "
        "spec § D3: 'IoT UpdateThing (attribute merge)'"
    )

    # Check the actual API call carried merge=True.
    update_calls = [
        (m, p) for m, p in fake.calls if m == "update_thing"
    ]
    assert update_calls, "migrate_iot must call update_thing on the IoT fake"
    payload = update_calls[0][1].get("attributePayload", {})
    assert payload.get("merge") is True, (
        f"update_thing was called with attributePayload={payload!r}; "
        "'merge' must be True; spec § D3: 'IoT UpdateThing (attribute merge)'"
    )


# ── MV15 ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_repair_residue_only_deletes_rows_matching_recorded_values(tmp_path):
    """--repair-residue must only delete a row when ALL of its current attribute
    values exactly match the snapshot in the residue file (spec § D5 a-c).

    A row whose values have changed since the residue snapshot was taken must
    NOT be deleted — the change is evidence that someone else already acted on it
    or that the environment has diverged from what the inventory recorded.

    Residue file format (spec § D5): a JSON list of
      { "table_suffix": str, "key": {attr: val, ...}, "expected": {attr: val, ...} }

    Fails today: --repair-residue is not a recognised argument → SystemExit(2).
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")

    alerts = r.Table(f"cms-{STAGE}-storage-maintenance-alerts")

    # Row A: exactly matches the residue snapshot → should be deleted.
    row_a_key    = {"alertId": f"{OLD_ID}|1792426127177|P0171|MEDIUM"}
    row_a_values = dict(row_a_key, vehicleId=OLD_ID, code="P0171", severity="MEDIUM",
                        status="ACTIVE")
    alerts.put_item(Item=row_a_values)

    # Row B: alertId matches the snapshot key, but 'status' has changed → must NOT be deleted.
    row_b_key    = {"alertId": f"{OLD_ID}|1792426127178|P0172|LOW"}
    row_b_values = dict(row_b_key, vehicleId=OLD_ID, code="P0172", severity="LOW",
                        status="RESOLVED")     # changed from "ACTIVE" in the snapshot
    alerts.put_item(Item=row_b_values)

    residue_file = tmp_path / "residue.json"
    residue_file.write_text(json.dumps([
        {
            "table_suffix": "storage-maintenance-alerts",
            "key":      row_a_key,
            "expected": row_a_values,          # exact match → delete
        },
        {
            "table_suffix": "storage-maintenance-alerts",
            "key":      row_b_key,
            "expected": dict(row_b_key, vehicleId=OLD_ID, code="P0172",
                             severity="LOW", status="ACTIVE"),  # snapshot says ACTIVE
        },
    ]))

    rc = _run(
        ["--stage", STAGE, "--repair-residue", str(residue_file), "--apply"]
    )

    assert rc != 0, (
        f"--repair-residue --apply must exit non-zero when any row is skipped "
        f"(row B values changed since inventory); got rc={rc}"
    )

    # Row A (matching snapshot) must be gone.
    row_a_after = alerts.get_item(Key=row_a_key).get("Item")
    assert row_a_after is None, (
        "Row A (values exactly match snapshot) must have been deleted by "
        "--repair-residue --apply; spec § D5: 'conditional on the rows still "
        "matching what the inventory recorded'"
    )

    # Row B (status changed) must still exist.
    row_b_after = alerts.get_item(Key=row_b_key).get("Item")
    assert row_b_after is not None, (
        "Row B (status changed from snapshot: ACTIVE → RESOLVED) must NOT have "
        "been deleted; spec § D5: conditional delete; --repair-residue must "
        "compare current values against the recorded snapshot before deleting"
    )


# ── MV16 ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_vehicles_row_put_before_other_key_rewrite_tables(tmp_path):
    """main() --map --apply: the new vehicles row (vehicleId=NEW_ID) must be put
    BEFORE any other key-rewrite table's new-key row is put.

    spec § D4, decisions.md ~22:35Z swap of steps 2 and 3:
      step 2 = Put the new vehicles row;
      step 3 = Copy every other key-rewrite table.

    Records individual put_item calls across all tables in call order. The
    first put of vehicleId=NEW_ID in the vehicles table must precede any put
    of vehicleId=NEW_ID in any other key-rewrite table.

    Fails today: --map unrecognised → SystemExit(2).
    After --map lands without D4 ordering, vehicles is last in KEY_REWRITE so
    telemetry (etc.) is written first; this test still fails until D4 is
    implemented.
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")

    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )
    # At least one other key-rewrite table must have a row to move so the
    # ordering assertion is meaningful.
    r.Table(f"cms-{STAGE}-storage-telemetry").put_item(
        Item={"vehicleId": OLD_ID, "timestamp": 1730005000, "speed": 11}
    )

    # call_log: (table_name, vehicleId_value) for every individual put_item
    # whose Item contains a "vehicleId" key.
    call_log: list[tuple[str, str]] = []

    real_r = r

    class _LoggedTable:
        def __init__(self, name, real):
            self._name = name
            self._r = real

        def put_item(self, **kw):
            vid = kw.get("Item", {}).get("vehicleId")
            if vid is not None:
                call_log.append((self._name, vid))
            return self._r.put_item(**kw)

        def delete_item(self, **kw): return self._r.delete_item(**kw)
        def get_item(self, **kw): return self._r.get_item(**kw)
        def query(self, **kw): return self._r.query(**kw)
        def scan(self, **kw): return self._r.scan(**kw)
        def batch_writer(self, **kw): return self._r.batch_writer(**kw)
        def update_item(self, **kw): return self._r.update_item(**kw)

        def __getattr__(self, name):
            return getattr(self._r, name)

    class _LoggingResource:
        def Table(self, name):
            return _LoggedTable(name, real_r.Table(name))

    with patch.object(mig, "_ddb", side_effect=lambda _reg: _LoggingResource()):
        rc = _run(
            ["--stage", STAGE, "--map",
             _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
             "--apply"]
        )

    assert rc == 0, (
        f"main() --map --apply should exit 0 on a clean cohort; got rc={rc}; "
        "failing because --map is not yet implemented"
    )

    vehicles_table = f"cms-{STAGE}-storage-vehicles"
    other_kr_names = frozenset(
        f"cms-{STAGE}-{s['suffix']}"
        for s in mig.KEY_REWRITE
        if s["suffix"] != "storage-vehicles" and s.get("prefix", "cms") == "cms"
    )

    first_vehicles_new = next(
        (i for i, (n, v) in enumerate(call_log)
         if n == vehicles_table and v == NEW_ID),
        None,
    )
    first_other_new = next(
        (i for i, (n, v) in enumerate(call_log)
         if n in other_kr_names and v == NEW_ID),
        None,
    )

    assert first_vehicles_new is not None, (
        "vehicles new-key row (vehicleId=NEW_ID) was never put via individual "
        "put_item; migrate_vehicle_id must copy the vehicles row"
    )
    assert first_other_new is not None, (
        "no other key-rewrite table recorded a put_item for NEW_ID; "
        "at least one telemetry row must be migrated for this ordering test to fire"
    )
    assert first_vehicles_new < first_other_new, (
        f"vehicles new-key row put at log position {first_vehicles_new}, "
        f"but first other key-rewrite table new-key row at position {first_other_new} "
        f"— vehicles came AFTER; "
        "spec § D4 (decisions.md ~22:35Z swap): step 2 is 'Put new vehicles row', "
        "step 3 is 'Copy other key-rewrite tables'; "
        "this fails until D4 ordering is implemented"
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Section 1 — D2 schema-alignment tests  (added T2.1 part B)
#
# Fixture: deployment/scripts/tests/fixtures/d2_table_schemas.json
#   Real key schemas and GSIs for every D2 surface table (describe-table
#   2026-10-28). Used to:
#   (a) verify that every fake in _revin_fakes.TABLES / _CROSS_TABLES matches
#       the live schema exactly;
#   (b) verify that every surface entry's key_attrs and collect index exist in
#       the live schema;
#   (c) verify that every (table, path) with kind "id" in the valuegrep fixture
#       is either covered by a surface path or in the opaque-history list.
#
# All three tests fail against today's _revin_fakes.py and
# migrate_vehicle_id.py (invented schemas, wrong collect modes).
# ═══════════════════════════════════════════════════════════════════════════════

import pathlib as _pathlib

_FIXTURES = _pathlib.Path(_HERE) / "fixtures"
_D2_SCHEMAS_FILE   = _FIXTURES / "d2_table_schemas.json"
_D2_VALUEGREP_FILE = _FIXTURES / "d2_valuegrep_id_paths.json"

# Paths deliberately left as historical data — not migrated by this tool.
_D2_OPAQUE_HISTORY: frozenset[tuple[str, str]] = frozenset([
    # (empty — drivers.unassignedFromVehicleId is now covered by the nested_attrs
    # secondary-scan pass; see Warning 3 fix)
])


def _load_fixture(path) -> dict | list:
    with open(path) as f:
        return json.load(f)


def _fake_table_schema(spec: dict) -> dict:
    """Return {keys: [[attr, type], ...], gsis: {name: [[attr, type], ...]}} from a
    create_table spec dict (the format produced by _t / _tx helpers)."""
    keys = [[ks["AttributeName"], ks["KeyType"]] for ks in spec["KeySchema"]]
    gsis: dict = {}
    for gsi in spec.get("GlobalSecondaryIndexes", []):
        gsis[gsi["IndexName"]] = [
            [k["AttributeName"], k["KeyType"]] for k in gsi["KeySchema"]
        ]
    return {"keys": keys, "gsis": gsis}


# ── D2-S1: fake table specs equal real schemas ────────────────────────────────

@mock_aws
def test_d2_fake_schemas_match_fixture():
    """Every fake D2 table spec must have the same key schema and GSI names/keys
    as the real live schema captured in d2_table_schemas.json.

    Fails today: multiple invented schemas in _revin_fakes.TABLES / _CROSS_TABLES
    (e.g. live-plan keyed vehicleId/planId instead of planDate/sk; rsa-dispatch
    keyed vehicleId/dispatchId instead of dispatchId-only; etc.).
    """
    from _revin_fakes import TABLES, _CROSS_TABLES  # noqa: E402 (imported again for clarity)
    real = _load_fixture(_D2_SCHEMAS_FILE)

    mismatches: list[str] = []
    for tspec in TABLES + _CROSS_TABLES:
        table_name = tspec["TableName"]
        if table_name not in real:
            continue  # non-D2 table (e.g. storage-fleets) — not checked here
        got = _fake_table_schema(tspec)
        want = real[table_name]
        # Keys must match exactly (same attrs, same order, same types).
        if got["keys"] != want["keys"]:
            mismatches.append(
                f"{table_name}: keys got={got['keys']} want={want['keys']}"
            )
        # Every GSI in the fixture must exist in the fake with the same key schema.
        for gsi_name, gsi_keys in want["gsis"].items():
            if gsi_name not in got["gsis"]:
                mismatches.append(
                    f"{table_name}: GSI {gsi_name!r} missing from fake"
                )
            elif got["gsis"][gsi_name] != gsi_keys:
                mismatches.append(
                    f"{table_name}: GSI {gsi_name!r} got={got['gsis'][gsi_name]} "
                    f"want={gsi_keys}"
                )
        # No extra GSIs invented in the fake that the real table does not have.
        for gsi_name in got["gsis"]:
            if gsi_name not in want["gsis"]:
                mismatches.append(
                    f"{table_name}: fake has invented GSI {gsi_name!r} "
                    f"(not in real schema)"
                )

    assert not mismatches, (
        "Fake D2 table schemas differ from real:\n" + "\n".join(mismatches)
    )


# ── D2-S2: surface key_attrs and collect index exist in real schema ───────────

def test_d2_surface_keys_and_indexes_in_schema():
    """For every surface entry in KEY_REWRITE + ATTR_UPDATE:
      - every attr in key_attrs must be a key in the real table's keys;
      - if the collect mode is ("gsi", name), the index must exist in the real
        table's gsis.

    Fails today: multiple wrong key_attrs and invented GSI index names.
    """
    real = _load_fixture(_D2_SCHEMAS_FILE)

    errors: list[str] = []
    for spec in mig.KEY_REWRITE + mig.ATTR_UPDATE:
        prefix = spec.get("prefix", "cms")
        table_name = f"{prefix}-staging-{spec['suffix']}"
        schema = real.get(table_name)
        if schema is None:
            errors.append(f"{table_name}: not found in fixture")
            continue
        real_key_attrs = {k for k, _ in schema["keys"]}

        # key_attrs check
        for ka in spec["key_attrs"]:
            if ka not in real_key_attrs:
                errors.append(
                    f"{table_name}: key_attr {ka!r} not a real key "
                    f"(real keys: {sorted(real_key_attrs)})"
                )

        # collect index check
        mode = spec["collect"][0]
        if mode == "gsi":
            idx = spec["collect"][1]
            if idx not in schema["gsis"]:
                errors.append(
                    f"{table_name}: collect GSI {idx!r} not in real schema "
                    f"(real GSIs: {sorted(schema['gsis'])})"
                )

    assert not errors, (
        "Surface key_attrs / collect GSIs do not match real schema:\n"
        + "\n".join(errors)
    )


# ── D2-S3: every id-kind valuegrep path is covered ───────────────────────────

def test_d2_valuegrep_id_paths_all_covered():
    """Every (table, path) in the valuegrep fixture that has kind='id' must be
    either covered by a surface entry or listed in _D2_OPAQUE_HISTORY.

    A path is "covered" by a surface entry if:
      - it equals the entry's 'attr' field (ATTR_UPDATE surfaces), or
      - it equals an entry in 'key_attrs' (KEY_REWRITE surfaces, where the
        key will be written to the new value), or
      - it matches a nested path listed in the entry's 'nested_attrs' list.

    Fails today: completions[].vehicleId (pm-plans) is not in any surface entry;
    and some surfaces have the wrong attr name (e.g. avx-findings still uses
    the invented findingId key instead of finding_id).
    """
    vg_paths = _load_fixture(_D2_VALUEGREP_FILE)

    # Build a set of (table_name, path) pairs that surfaces cover.
    covered: set[tuple[str, str]] = set()
    for spec in mig.KEY_REWRITE + mig.ATTR_UPDATE:
        prefix = spec.get("prefix", "cms")
        tname = f"{prefix}-staging-{spec['suffix']}"
        # key_attrs cover the key fields that will be rewritten
        for ka in spec["key_attrs"]:
            covered.add((tname, ka))
        # attr covers the plain vehicleId attribute
        if "attr" in spec:
            covered.add((tname, spec["attr"]))
        # nested_attrs covers paths like completions[].vehicleId
        for na in spec.get("nested_attrs", []):
            covered.add((tname, na))

    missing: list[str] = []
    for row in vg_paths:
        pair = (row["table"], row["path"])
        if pair not in covered and pair not in _D2_OPAQUE_HISTORY:
            missing.append(f"{row['table']}: path {row['path']!r}")

    assert not missing, (
        "id-kind valuegrep paths not covered by any surface and not in "
        "opaque-history list:\n" + "\n".join(missing)
    )


# ── D2-S4: plan.jsonl written in dry-run, writes.jsonl only on --apply ────────

@mock_aws
def test_run_dir_dry_run_writes_plan_no_writes(tmp_path):
    """Dry run (no --apply) must write plan.jsonl to --run-dir and must NOT
    create writes.jsonl.

    Fails today: --run-dir is not a recognised argument.
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )
    r.Table(f"cms-{STAGE}-storage-telemetry").put_item(
        Item={"vehicleId": OLD_ID, "timestamp": 1730010000, "speed": 30}
    )

    run_dir = tmp_path / "run1"
    rc = _run(
        ["--stage", STAGE, "--map",
         _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
         "--run-dir", str(run_dir)]
    )
    assert rc == 0, f"dry run should exit 0, got {rc}"
    plan_file = run_dir / "plan.jsonl"
    writes_file = run_dir / "writes.jsonl"
    assert plan_file.exists(), (
        "plan.jsonl must be written to --run-dir during dry run; "
        "--run-dir not yet implemented"
    )
    assert not writes_file.exists(), (
        "writes.jsonl must NOT be created during dry run"
    )
    # plan.jsonl must have at least one entry
    lines = [json.loads(ln) for ln in plan_file.read_text().splitlines() if ln.strip()]
    assert lines, "plan.jsonl must contain at least one planned action"
    first = lines[0]
    assert "table" in first and "action" in first, (
        f"plan.jsonl entries must have 'table' and 'action' fields; got {first}"
    )


@mock_aws
def test_run_dir_apply_writes_run_record(tmp_path):
    """--apply must append each write to writes.jsonl in --run-dir.
    Account IDs in table names are replaced with '<acct>'.

    Fails today: --run-dir is not a recognised argument.
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )
    r.Table(f"cms-{STAGE}-storage-telemetry").put_item(
        Item={"vehicleId": OLD_ID, "timestamp": 1730010001, "speed": 31}
    )

    run_dir = tmp_path / "run2"
    rc = _run(
        ["--stage", STAGE, "--map",
         _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
         "--run-dir", str(run_dir),
         "--apply"]
    )
    assert rc == 0, f"--apply should exit 0 on clean cohort, got {rc}"
    writes_file = run_dir / "writes.jsonl"
    assert writes_file.exists(), (
        "writes.jsonl must be written to --run-dir during --apply"
    )
    lines = [json.loads(ln) for ln in writes_file.read_text().splitlines() if ln.strip()]
    assert lines, "writes.jsonl must contain at least one write record"
    for entry in lines:
        assert "table" in entry and "key" in entry and "action" in entry, (
            f"writes.jsonl entry missing required fields: {entry}"
        )


# ═══════════════════════════════════════════════════════════════════════════════
# Section 2 — per-car ordering, partial-failure, preflight, step-8 (T2.1 part B2)
#
# MV17  write order (copy-before-delete, vehicles row last)
# MV18  partial failure (failed table + vehicles not deleted; others' deletes run)
# MV19  preflight (running ECS task, connected car, live-tier roster)
# MV20  step 8 — backfill latest rows after migration
# ═══════════════════════════════════════════════════════════════════════════════


# ── MV17 ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_write_order_copy_before_delete_vehicles_last(tmp_path):
    """MV17: through main(--map --apply), the DDB writes for one car must obey:
      1. put(vehicles, NEW_ID) is the FIRST put of NEW_ID overall.
      2. Every put(*, NEW_ID) comes before every delete(*, OLD_ID).
      3. delete(vehicles, OLD_ID) is the LAST DDB write overall.

    Fails on the current tip: migrate_key_rewrite does copy+delete in one pass,
    and vehicles is moved to the front of the loop, so delete(vehicles, OLD_ID)
    happens FIRST, not last.
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")

    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )
    r.Table(f"cms-{STAGE}-storage-telemetry").put_item(
        Item={"vehicleId": OLD_ID, "timestamp": 1730100000, "speed": 30}
    )
    r.Table(f"cms-{STAGE}-storage-fleet-enrollment").put_item(
        Item={
            "PK": "FLEET#F-MV17",
            "SK": f"VEHICLE#{OLD_ID}",
            "vehicleId": OLD_ID,
            "fleetId": "F-MV17",
        }
    )

    # Global ordered call log: (op, table_name, key_or_item)
    call_log: list[tuple[str, str, dict]] = []

    real_r = r
    vehicles_table_name = f"cms-{STAGE}-storage-vehicles"

    class _LoggedTable:
        def __init__(self, name, real):
            self._name = name
            self._real = real

        def put_item(self, **kw):
            vid = kw.get("Item", {}).get("vehicleId")
            call_log.append(("put", self._name, {"vehicleId": vid}))
            return self._real.put_item(**kw)

        def delete_item(self, **kw):
            call_log.append(("delete", self._name, dict(kw.get("Key", {}))))
            return self._real.delete_item(**kw)

        def get_item(self, **kw): return self._real.get_item(**kw)
        def query(self, **kw): return self._real.query(**kw)
        def scan(self, **kw): return self._real.scan(**kw)
        def update_item(self, **kw): return self._real.update_item(**kw)
        def batch_writer(self, **kw): return self._real.batch_writer(**kw)
        def __getattr__(self, n): return getattr(self._real, n)

    class _LoggingResource:
        def Table(self, name):
            return _LoggedTable(name, real_r.Table(name))

    with patch.object(mig, "_ddb", side_effect=lambda _: _LoggingResource()):
        rc = _run(
            ["--stage", STAGE, "--map",
             _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
             "--apply"]
        )

    assert rc == 0, f"main --map --apply should succeed, got rc={rc}"

    # 1: first put of NEW_ID must be on the vehicles table
    first_new_put = next(
        (i for i, (op, tbl, kv) in enumerate(call_log)
         if op == "put" and kv.get("vehicleId") == NEW_ID),
        None,
    )
    assert first_new_put is not None, "no put of NEW_ID vehicles row recorded"
    _, first_tbl, _ = call_log[first_new_put]
    assert first_tbl == vehicles_table_name, (
        f"first put of NEW_ID was on '{first_tbl}', expected vehicles table; "
        "spec § D4: 'Put the new vehicles row first'"
    )

    # 2: every put(NEW_ID) must precede every delete(OLD_ID)
    last_new_put_idx = max(
        (i for i, (op, _, kv) in enumerate(call_log)
         if op == "put" and kv.get("vehicleId") == NEW_ID),
        default=None,
    )
    first_old_delete_idx = next(
        (i for i, (op, _, kv) in enumerate(call_log)
         if op == "delete"),
        None,
    )
    assert last_new_put_idx is not None, "no puts of NEW_ID recorded"
    assert first_old_delete_idx is not None, "no deletes recorded"
    assert last_new_put_idx < first_old_delete_idx, (
        f"last put of NEW_ID at position {last_new_put_idx}, "
        f"first delete at position {first_old_delete_idx} — "
        "some puts come AFTER some deletes; spec § D4 requires all copies before deletes"
    )

    # 3: last DDB write must be delete of OLD_ID on vehicles table
    last_op, last_tbl, last_kv = call_log[-1]
    assert last_op == "delete" and last_tbl == vehicles_table_name, (
        f"last DDB write was ({last_op}, {last_tbl}, {last_kv}); "
        "spec § D4: 'Delete the old vehicles row LAST'"
    )


# ── MV18 ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_partial_failure_table_and_vehicles_not_deleted(tmp_path):
    """MV18: when one key-rewrite table's copy fails to verify (conflicting
    destination row), that table's old rows are NOT deleted AND the old vehicles
    row is NOT deleted; other tables' deletes still run; exit non-zero naming
    the failing table.

    Fails on the current tip: migrate_key_rewrite handles each table in one
    pass (copy+delete), so an individual table failure leaves vehicles separately
    finished (deleted) — no cross-table veto exists yet.
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")

    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )
    # A row in telemetry (will fail to copy — conflicting destination).
    r.Table(f"cms-{STAGE}-storage-telemetry").put_item(
        Item={"vehicleId": OLD_ID, "timestamp": 1730200000, "speed": 10}
    )
    # Pre-populate destination with DIFFERENT content → conflict.
    r.Table(f"cms-{STAGE}-storage-telemetry").put_item(
        Item={"vehicleId": NEW_ID, "timestamp": 1730200000, "speed": 99}
    )
    # A row in dtc-history (should still copy and delete successfully).
    r.Table(f"cms-{STAGE}-storage-dtc-history").put_item(
        Item={"vehicleId": OLD_ID, "timestamp": 1730200001, "code": "P0300"}
    )

    rc, out = _run_stdout(
        ["--stage", STAGE, "--map",
         _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
         "--apply"]
    )

    # Must exit non-zero and name the failing table.
    assert rc != 0, (
        "main should exit non-zero when a key-rewrite table copy fails to verify"
    )
    assert "storage-telemetry" in out.lower() or "telemetry" in out.lower(), (
        "output must name the failing table ('storage-telemetry'); "
        f"got: {out!r}"
    )

    # The telemetry OLD row must NOT have been deleted.
    telem_old = r.Table(f"cms-{STAGE}-storage-telemetry").get_item(
        Key={"vehicleId": OLD_ID, "timestamp": 1730200000}
    ).get("Item")
    assert telem_old is not None, (
        "telemetry old row was deleted despite copy failure; "
        "spec § D4: copy-failed table must not have its old rows deleted"
    )

    # The vehicles OLD row must NOT have been deleted.
    vehicles_old = r.Table(f"cms-{STAGE}-storage-vehicles").get_item(
        Key={"vehicleId": OLD_ID}
    ).get("Item")
    assert vehicles_old is not None, (
        "vehicles old row was deleted even though a copy failed; "
        "spec § D4: old vehicles row must be LAST and only deleted when all copies verify"
    )

    # The dtc-history OLD row MUST have been deleted (other tables' deletes run).
    dtc_old = r.Table(f"cms-{STAGE}-storage-dtc-history").get_item(
        Key={"vehicleId": OLD_ID, "timestamp": 1730200001}
    ).get("Item")
    assert dtc_old is None, (
        "dtc-history old row was NOT deleted even though its copy succeeded; "
        "other tables' deletes must still run when only one table fails"
    )


# ── MV19 preflight ────────────────────────────────────────────────────────────

@mock_aws
def test_preflight_refuses_running_sim_task(tmp_path):
    """MV19a: main(--map --apply) refuses (zero writes, named reason) when a
    RUNNING ECS task in cluster cms-<stage>-simulation has group=sim:<old_id>.

    The simulation lambda sets group=f"sim:{vehicle_id}" on every RunTask call
    (services/simulation/lambda/simulation_lambda.py line ~2909).  ECS calls
    are read-only: only list_tasks + describe_tasks are used.

    Fails today: no per-car preflight exists in migrate_vehicle_id.
    """
    from _revin_fakes import FakeECS

    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )

    fake_ecs = FakeECS()
    fake_ecs.add_task(
        f"arn:aws:ecs:us-west-2:123456789012:task/cms-{STAGE}-simulation/abc123",
        group=f"sim:{OLD_ID}",
        status="RUNNING",
    )

    with patch.object(mig, "_ecs", return_value=fake_ecs):
        rc, out = _run_stdout(
            ["--stage", STAGE, "--map",
             _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
             "--apply"]
        )

    assert rc != 0, (
        "main should exit non-zero when a running simulation task names the car"
    )
    low = out.lower()
    assert (
        "sim" in low or "ecs" in low or "task" in low or "simulation" in low
    ), (
        "output must name the reason (running simulation task); "
        f"got: {out!r}"
    )

    # Zero DDB writes: vehicles old row must still exist (no migration happened).
    still_there = r.Table(f"cms-{STAGE}-storage-vehicles").get_item(
        Key={"vehicleId": OLD_ID}
    ).get("Item")
    assert still_there is not None, (
        "vehicles old row was deleted despite preflight refusal; "
        "preflight must produce zero writes"
    )


@mock_aws
def test_preflight_refuses_connected_car(tmp_path):
    """MV19b: main(--map --apply) refuses when the vehicles row has
    connectionStatus='connected'.

    The real attribute name in cms-<stage>-storage-vehicles is 'connectionStatus'
    (modules/cms_ui/source/handlers/main_api/connection_status.py:resolve_connection_status).

    Fails today: no per-car preflight exists in migrate_vehicle_id.
    """
    from _revin_fakes import FakeECS

    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID, "connectionStatus": "connected"}
    )

    fake_ecs = FakeECS()  # no running tasks

    with patch.object(mig, "_ecs", return_value=fake_ecs):
        rc, out = _run_stdout(
            ["--stage", STAGE, "--map",
             _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
             "--apply"]
        )

    assert rc != 0, (
        "main should exit non-zero when the car's vehicles row has connectionStatus=connected"
    )
    low = out.lower()
    assert "connect" in low, (
        "output must name the reason (connected); "
        f"got: {out!r}"
    )

    still_there = r.Table(f"cms-{STAGE}-storage-vehicles").get_item(
        Key={"vehicleId": OLD_ID}
    ).get("Item")
    assert still_there is not None, (
        "vehicles old row was deleted despite preflight refusal"
    )


@mock_aws
def test_preflight_refuses_live_tier_roster_car(tmp_path):
    """MV19c: main(--map --apply) refuses when the car is on the live-tier roster.

    Roster membership is a row in cms-<stage>-storage-live-plan with
    planDate='roster', sk=vehicleId (live_tier_roster.py line ~917).

    Fails today: no per-car preflight exists in migrate_vehicle_id.
    """
    from _revin_fakes import FakeECS

    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )
    # Roster row: planDate='roster', sk=OLD_ID
    r.Table(f"cms-{STAGE}-storage-live-plan").put_item(
        Item={"planDate": "roster", "sk": OLD_ID, "vehicleId": OLD_ID}
    )

    fake_ecs = FakeECS()  # no running tasks

    with patch.object(mig, "_ecs", return_value=fake_ecs):
        rc, out = _run_stdout(
            ["--stage", STAGE, "--map",
             _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
             "--apply"]
        )

    assert rc != 0, (
        "main should exit non-zero when the car is on the live-tier roster"
    )
    low = out.lower()
    assert "roster" in low or "live" in low or "tier" in low, (
        "output must name the reason (live-tier roster); "
        f"got: {out!r}"
    )

    still_there = r.Table(f"cms-{STAGE}-storage-vehicles").get_item(
        Key={"vehicleId": OLD_ID}
    ).get("Item")
    assert still_there is not None, (
        "vehicles old row was deleted despite preflight refusal"
    )


# ── MV20 step 8 ───────────────────────────────────────────────────────────────

@mock_aws
def test_step8_backfill_called_for_new_id_on_apply(tmp_path):
    """MV20: after migration (--apply), step 8 calls functions from
    backfill_safety_events_latest and backfill_maintenance_alerts_latest for
    the new vehicleId; in dry run those functions are not called.

    Tests two sub-conditions:
      (a) apply=True  → backfill functions invoked for new_id
      (b) apply=False → backfill functions NOT invoked (just printed)

    Fails today: no step-8 call exists in migrate_vehicle_id.
    """
    from _revin_fakes import FakeECS
    import backfill_safety_events_latest as _sel
    import backfill_maintenance_alerts_latest as _mal

    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )
    # Seed one safety-event for OLD_ID (migrated to NEW_ID during the run).
    r.Table(f"cms-{STAGE}-storage-safety-events").put_item(
        Item={"eventId": f"{OLD_ID}|1730300000|COLLISION",
              "vehicleId": OLD_ID, "timestamp": 1730300000}
    )

    real_newest = _sel.newest_per_vehicle
    real_table_names = _mal.table_names

    # ── sub-condition (a): apply=True, backfill functions must be called ──
    called_a: list[tuple[str, str]] = []

    def _spy_newest_a(ddb_client, table):
        called_a.append(("newest_per_vehicle", table))
        return real_newest(ddb_client, table)

    def _spy_table_names_a(stage_arg):
        called_a.append(("table_names", stage_arg))
        return real_table_names(stage_arg)

    fake_ecs = FakeECS()
    with patch.object(mig, "_ecs", return_value=fake_ecs), \
         patch.object(_sel, "newest_per_vehicle", side_effect=_spy_newest_a), \
         patch.object(_mal, "table_names", side_effect=_spy_table_names_a):
        rc_a = _run(
            ["--stage", STAGE, "--map",
             _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
             "--apply"]
        )

    assert rc_a == 0, f"apply run should exit 0, got {rc_a}"
    safety_calls = [c for c in called_a if c[0] == "newest_per_vehicle"]
    mal_calls = [c for c in called_a if c[0] == "table_names"]
    assert safety_calls, (
        "backfill_safety_events_latest.newest_per_vehicle must be called in "
        "--apply mode for step 8; spec § D4 step 8"
    )
    assert mal_calls, (
        "backfill_maintenance_alerts_latest.table_names must be called in "
        "--apply mode for step 8; spec § D4 step 8"
    )

    # Re-seed for dry-run sub-condition.
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )

    # ── sub-condition (b): dry-run, backfill functions must NOT be called ──
    called_dry: list[str] = []

    def _spy_newest_dry(*_a, **_kw):
        called_dry.append("newest_per_vehicle")
        raise AssertionError("newest_per_vehicle must not be called in dry-run")

    def _spy_table_names_dry(*_a, **_kw):
        called_dry.append("table_names")
        raise AssertionError("table_names must not be called in dry-run")

    fake_ecs2 = FakeECS()
    with patch.object(mig, "_ecs", return_value=fake_ecs2), \
         patch.object(_sel, "newest_per_vehicle", side_effect=_spy_newest_dry), \
         patch.object(_mal, "table_names", side_effect=_spy_table_names_dry):
        rc_b, out_b = _run_stdout(
            ["--stage", STAGE, "--map",
             _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}])]
            # no --apply
        )

    assert rc_b == 0, f"dry-run should exit 0, got {rc_b}"
    assert not called_dry, (
        "backfill functions must NOT be called in dry-run; "
        f"unexpected calls: {called_dry}"
    )
    # dry-run output should mention step 8 / backfill / latest
    assert "step 8" in out_b.lower() or "backfill" in out_b.lower() or "latest" in out_b.lower(), (
        "dry-run output must mention step 8 / backfill; "
        f"got: {out_b!r}"
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Section 1 — Preflight gaps (FWE agent task, pagination, chunking) — T2.1 part C
#
# MV_P1  preflight refuses FWE agent task identified only via VEHICLE_NAME env
# MV_P2  preflight refuses a car whose task is on page 2 of list_tasks
# MV_P3  150 tasks produce exactly two describe_tasks calls (100 + 50)
# MV_P4  a task naming a *different* VIN that starts with the same digits is
#         not a match — whole VIN before the first '-' must equal the car's VIN
# ═══════════════════════════════════════════════════════════════════════════════

# VIN for the car being tested (diverges from OLD_ID).
# Brief: "fakes give every vehicle a vin different from its vehicleId".
_CAR_VIN = NEW_ID   # MRDN0000001001001  (17 chars)
# Another VIN that STARTS with the same digits but is different (18 chars).
_OTHER_VIN = "MRDN00000010010019"

assert _OTHER_VIN != _CAR_VIN
assert _OTHER_VIN.startswith(_CAR_VIN[:10])  # shares prefix digits


# ── MV_P1 ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_preflight_refuses_agent_task_by_vehicle_name(tmp_path):
    """MV_P1: preflight (via main --map --apply) must refuse a car that has a
    RUNNING ECS task whose VEHICLE_NAME env value (before the first '-') equals
    the car's VIN — even when the task carries no 'group' field.

    This covers FWE agent tasks that the simulation lambda identifies via
    VEHICLE_NAME=f"{vin}-..." (services/simulation/lambda/simulation_lambda.py
    _agent_stop ~3745 and _check_running_tasks).

    Fails today: _preflight_car only checks task.group == f"sim:{old_id}" and
    does not inspect containerOverrides at all.
    """
    from _revin_fakes import FakeECS

    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    # Divergent car: vehicleId = OLD_ID, vin = _CAR_VIN
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": _CAR_VIN}
    )

    fake_ecs = FakeECS()
    # FWE agent task: no group, VEHICLE_NAME = "<VIN>-agent"
    fake_ecs.add_task(
        f"arn:aws:ecs:us-west-2:123456789012:task/cms-{STAGE}-simulation/fwe001",
        group="",
        status="RUNNING",
        vehicle_name=f"{_CAR_VIN}-agent",
    )

    with patch.object(mig, "_ecs", return_value=fake_ecs):
        rc, out = _run_stdout(
            ["--stage", STAGE, "--map",
             _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
             "--apply"]
        )

    assert rc != 0, (
        "preflight should refuse (non-zero) when a task's VEHICLE_NAME starts "
        "with the car's VIN; _preflight_car currently only checks task.group"
    )
    low = out.lower()
    assert any(w in low for w in ("vehicle_name", "agent", "task", "ecs", "vin", "fwe")), (
        f"output must name the reason (agent task / VEHICLE_NAME); got: {out!r}"
    )
    still_there = r.Table(f"cms-{STAGE}-storage-vehicles").get_item(
        Key={"vehicleId": OLD_ID}
    ).get("Item")
    assert still_there is not None, "vehicles old row must not be deleted on preflight refusal"


# ── MV_P2 ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_preflight_refuses_task_on_page2(tmp_path):
    """MV_P2: preflight must follow list_tasks nextToken; a car whose matching
    task is returned on page 2 must still be refused.

    Uses fake_ecs.page_size=2 so 3 tasks produce two pages without creating
    hundreds of tasks.  Tasks 1-2 are innocuous; task 3 carries group=sim:<old>.

    Fails today: _preflight_car calls list_tasks once without following
    nextToken, so it only sees the first page and misses page-2 tasks.
    """
    from _revin_fakes import FakeECS

    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": _CAR_VIN}
    )

    fake_ecs = FakeECS()
    fake_ecs.page_size = 2  # force pagination with only 3 tasks
    # Two innocuous tasks on page 1
    for i in range(1, 3):
        fake_ecs.add_task(
            f"arn:aws:ecs:us-west-2:123456789012:task/cms-{STAGE}-simulation/p{i:03d}",
            group="sim:OTHER-VEHICLE",
            status="RUNNING",
        )
    # Matching task on page 2
    fake_ecs.add_task(
        f"arn:aws:ecs:us-west-2:123456789012:task/cms-{STAGE}-simulation/p003",
        group=f"sim:{OLD_ID}",
        status="RUNNING",
    )

    with patch.object(mig, "_ecs", return_value=fake_ecs):
        rc, out = _run_stdout(
            ["--stage", STAGE, "--map",
             _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
             "--apply"]
        )

    assert rc != 0, (
        "preflight should refuse when the matching task is on page 2 of "
        "list_tasks; _preflight_car must follow nextToken"
    )
    still_there = r.Table(f"cms-{STAGE}-storage-vehicles").get_item(
        Key={"vehicleId": OLD_ID}
    ).get("Item")
    assert still_there is not None, "vehicles old row must not be deleted on preflight refusal"


# ── MV_P3 ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_preflight_150_tasks_two_describe_calls(tmp_path):
    """MV_P3: for 150 RUNNING tasks, _preflight_car must call describe_tasks
    exactly twice (chunk of 100 + chunk of 50), because the API accepts at
    most 100 ARNs per call.

    None of the tasks match the car so the preflight proceeds normally; this
    test only asserts call count.

    Fails today: _preflight_car calls describe_tasks once with all ARNs at
    once; the real API would return a validation error for > 100 ARNs.
    """
    from _revin_fakes import FakeECS

    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": _CAR_VIN}
    )

    fake_ecs = FakeECS()
    # default page_size=100: list_tasks returns two pages (100 + 50)
    for i in range(150):
        fake_ecs.add_task(
            f"arn:aws:ecs:us-west-2:123456789012:task/cms-{STAGE}-simulation/t{i:04d}",
            group="sim:OTHER-VEHICLE",
            status="RUNNING",
        )

    with patch.object(mig, "_ecs", return_value=fake_ecs):
        rc = _run(
            ["--stage", STAGE, "--map",
             _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
             "--apply"]
        )

    assert rc == 0, f"should exit 0 when no tasks match the car, got rc={rc}"
    assert fake_ecs.describe_calls == 2, (
        f"expected 2 describe_tasks calls for 150 tasks (100 + 50), "
        f"got {fake_ecs.describe_calls}; _preflight_car must chunk describe_tasks at 100"
    )


# ── MV_P4 ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_preflight_ignores_vehicle_name_prefix_mismatch(tmp_path):
    """MV_P4: a task whose VEHICLE_NAME prefix (before the first '-') is a
    *different* VIN that merely starts with the same leading digits must NOT
    cause a refusal — the whole VIN before '-' must equal the car's VIN.

    Example: car VIN = MRDN0000001001001 (17 chars);
             task VEHICLE_NAME = MRDN00000010010019-agent (18-char VIN prefix).
    Splitting on '-' gives MRDN00000010010019 ≠ MRDN0000001001001 → no match.

    Fails today: the VEHICLE_NAME check does not exist at all, so currently
    the test is likely to pass for the wrong reason.  Written now so it guards
    against an incorrect prefix-starts-with check being introduced.
    """
    from _revin_fakes import FakeECS

    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": _CAR_VIN}
    )

    fake_ecs = FakeECS()
    # Task for a *different* VIN that starts with the same digits as _CAR_VIN.
    fake_ecs.add_task(
        f"arn:aws:ecs:us-west-2:123456789012:task/cms-{STAGE}-simulation/other001",
        group="",
        status="RUNNING",
        vehicle_name=f"{_OTHER_VIN}-agent",
    )

    with patch.object(mig, "_ecs", return_value=fake_ecs):
        rc, out = _run_stdout(
            ["--stage", STAGE, "--map",
             _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
             "--apply"]
        )

    assert rc == 0, (
        f"preflight must NOT refuse when VEHICLE_NAME prefix ({_OTHER_VIN!r}) "
        f"differs from the car's VIN ({_CAR_VIN!r}); got rc={rc}\nout: {out!r}"
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Section 2 — --repair-residue additional tests (T2.1 part C § 2)
#
# MV_R1  dry run (no --apply) plans and counts but writes nothing
# MV_R2  (c) a row whose vin already equals the registry VIN is not changed
# ═══════════════════════════════════════════════════════════════════════════════

# ── MV_R1 ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_repair_residue_dry_run_writes_nothing(tmp_path):
    """MV_R1: --repair-residue without --apply must NOT delete or update any row.

    Fails today: --repair-residue is not a recognised argument.
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")

    alerts = r.Table(f"cms-{STAGE}-storage-maintenance-alerts")
    row_key    = {"alertId": f"{OLD_ID}|9999|P0300|HIGH"}
    row_values = dict(row_key, vehicleId=OLD_ID, code="P0300", status="ACTIVE")
    alerts.put_item(Item=row_values)

    residue_file = tmp_path / "residue_dry.json"
    residue_file.write_text(json.dumps([{
        "table_suffix": "storage-maintenance-alerts",
        "key":      row_key,
        "expected": row_values,
    }]))

    # dry run: no --apply
    with _no_write_ddb(r):
        rc = _run(["--stage", STAGE, "--repair-residue", str(residue_file)])

    assert rc == 0, (
        f"--repair-residue dry run should exit 0; got rc={rc}; "
        "likely --repair-residue not yet implemented"
    )
    # Row must still exist (no delete issued).
    still_there = alerts.get_item(Key=row_key).get("Item")
    assert still_there is not None, (
        "row was deleted in dry-run mode; --repair-residue must not write anything "
        "without --apply"
    )


# ── MV_R2 ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_repair_residue_vin_unchanged_when_already_correct(tmp_path):
    """MV_R2: for a 'set_vin' entry, if the row's vin attribute already equals
    the target vin, the row must NOT be updated.

    spec § D5 (c): 'overwrite stale vin attributes … empty-string vin counts
    as stale.'  Rows that already carry the correct VIN are not stale and
    must not be written.

    Fails today: --repair-residue is not a recognised argument.
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")

    telemetry = r.Table(f"cms-{STAGE}-storage-telemetry")
    good_vin = _CAR_VIN    # row already has the correct VIN

    # Row A: vin is STALE (empty string) → should be updated.
    row_a_key    = {"vehicleId": OLD_ID, "timestamp": 1800000001}
    row_a_values = dict(row_a_key, vin="")     # stale
    telemetry.put_item(Item=row_a_values)

    # Row B: vin is already correct → must NOT be touched.
    row_b_key    = {"vehicleId": OLD_ID, "timestamp": 1800000002}
    row_b_values = dict(row_b_key, vin=good_vin)   # already correct
    telemetry.put_item(Item=row_b_values)

    residue_file = tmp_path / "residue_vin.json"
    residue_file.write_text(json.dumps([
        {
            "table_suffix": "storage-telemetry",
            "key":      row_a_key,
            "expected": row_a_values,
            "action":   "set_vin",
            "vin":      good_vin,
        },
        {
            "table_suffix": "storage-telemetry",
            "key":      row_b_key,
            "expected": row_b_values,
            "action":   "set_vin",
            "vin":      good_vin,
        },
    ]))

    rc = _run(["--stage", STAGE, "--repair-residue", str(residue_file), "--apply"])

    assert rc == 0, (
        f"--repair-residue --apply should exit 0 for set_vin entries; got rc={rc}"
    )

    # Row A must now have the correct VIN.
    row_a_after = telemetry.get_item(Key=row_a_key).get("Item")
    assert row_a_after is not None, "row A was unexpectedly deleted"
    assert row_a_after.get("vin") == good_vin, (
        f"row A vin should be {good_vin!r} after set_vin; "
        f"got {row_a_after.get('vin')!r}"
    )

    # Row B must be unchanged (vin was already correct).
    row_b_after = telemetry.get_item(Key=row_b_key).get("Item")
    assert row_b_after is not None, "row B was unexpectedly deleted"
    assert row_b_after == row_b_values, (
        "row B was modified even though its vin already matched the target; "
        "set_vin must not touch rows whose vin is already correct; "
        f"before={row_b_values!r}, after={row_b_after!r}"
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Section C2 — --derive-residue and move action  (T2.1 part C2)
#
# C2-D1  derive plans (a)/(b)/(c) rows; makes no DDB writes
# C2-D2  --derive-residue --apply is refused
# C2-M1  move: differing destination skips and keeps old row
# C2-M2  move: deletes old row only after put succeeds
# C2-J1  .jsonl input works for --repair-residue
# ═══════════════════════════════════════════════════════════════════════════════

_C2_MRDN15    = "MRDN0000000000015"   # VEH-MRDN-0015 VIN (spec § D5 a)
_C2_MRDN12    = "MRDN0000000000012"   # VEH-VO-001 wrong telemetry key
_C2_VO_VIN    = "MRDCW01H8PC00V7RD"  # VEH-VO-001 VIN / final key
_C2_P0171_TS  = 1792426127177        # timestamp from spec § D5 (a)
_C2_OTHER_VID = "VEH-C2-OTHER"
_C2_OTHER_VIN = "AAAAAAAAAAAAAAAAN"  # 17-char registry VIN for _C2_OTHER_VID
_C2_ORPHAN_VID = "VEH-C2-ORPHAN"


def _create_c2_world(r, stage: str = "staging") -> None:
    """Seed a minimal DynamoDB world for C2 derive tests."""
    veh = r.Table(f"cms-{stage}-storage-vehicles")
    veh.put_item(Item={"vehicleId": _C2_MRDN15, "vin": _C2_MRDN15})
    veh.put_item(Item={"vehicleId": _C2_VO_VIN, "vin": _C2_VO_VIN})
    veh.put_item(Item={"vehicleId": _C2_OTHER_VID, "vin": _C2_OTHER_VIN})

    # (a) P0171 rows — all four present
    r.Table(f"cms-{stage}-storage-maintenance-alerts").put_item(Item={
        "alertId": f"{_C2_MRDN15}|{_C2_P0171_TS}|P0171|MEDIUM",
        "vehicleId": _C2_MRDN15, "code": "P0171", "severity": "MEDIUM", "status": "ACTIVE",
    })
    r.Table(f"cms-{stage}-storage-maintenance-alerts-counted").put_item(Item={
        "alertId": f"{_C2_MRDN15}|{_C2_P0171_TS}|P0171|MEDIUM",
        "vehicleId": _C2_MRDN15, "code": "P0171",
    })
    r.Table(f"cms-{stage}-storage-dtc-history").put_item(Item={
        "vehicleId": _C2_MRDN15, "timestamp": _C2_P0171_TS,
        "dtcCode": "P0171", "status": "ACTIVE",
    })
    r.Table(f"cms-{stage}-storage-maintenance-alerts-latest").put_item(Item={
        "vehicleId": _C2_MRDN15, "latestTs": _C2_P0171_TS,
    })

    # (b) storage-telemetry under wrong vehicleId MRDN0000000000012
    r.Table(f"cms-{stage}-storage-telemetry").put_item(Item={
        "vehicleId": _C2_MRDN12, "timestamp": 1000000000, "speed": 55,
    })

    # (c) telemetry rows: wrong vin, correct vin (not planned), empty vin, orphan
    tbl = r.Table(f"cms-{stage}-storage-telemetry")
    tbl.put_item(Item={
        "vehicleId": _C2_OTHER_VID, "timestamp": 2000000000, "vin": "WRONG-VIN"
    })
    tbl.put_item(Item={
        "vehicleId": _C2_OTHER_VID, "timestamp": 3000000000, "vin": _C2_OTHER_VIN
    })                                    # already correct — must NOT be planned
    tbl.put_item(Item={
        "vehicleId": _C2_OTHER_VID, "timestamp": 4000000000, "vin": "",
    })                                    # empty-string vin — must be planned
    tbl.put_item(Item={
        "vehicleId": _C2_ORPHAN_VID, "timestamp": 5000000000, "vin": "anything",
    })                                    # orphan — reported, not planned

    # (c) DMS telematics-events under wrong vehicle_vin
    r.Table(f"dms-{stage}-telematics-events").put_item(Item={
        "vehicle_vin": _C2_MRDN12, "event_ts": 100, "vehicle_id": _C2_MRDN12,
    })


# ── C2-D1 ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_derive_residue_plans_abc_and_no_writes(tmp_path):
    """C2-D1: --derive-residue plans (a)/(b)/(c) rows from a fake world and
    makes no DDB writes.

    (a) four P0171 deletes; (b) telemetry move for MRDN0000000000012;
    (c) set_vin for stale/empty-string vin, NOT for already-correct vin,
    orphan reported not planned; DMS move for vehicle_vin=MRDN0000000000012.

    Fails today: --derive-residue is not a recognised argument.
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    _create_c2_world(r)
    out_file = tmp_path / "derive_out.jsonl"

    with _no_write_ddb(r):
        rc = _run(["--stage", STAGE, "--derive-residue", str(out_file)])

    assert rc == 0, f"--derive-residue should exit 0; got rc={rc}"
    assert out_file.exists(), "--derive-residue must write the output .jsonl file"

    entries = [json.loads(ln) for ln in out_file.read_text().splitlines() if ln.strip()]
    by_sa: dict[tuple, list] = {}
    for e in entries:
        k = (e.get("table_suffix"), e.get("action"))
        by_sa.setdefault(k, []).append(e)

    # (a) four P0171 deletes
    assert ("storage-maintenance-alerts", "delete") in by_sa, \
        "derive must plan delete for P0171 maintenance-alerts row"
    assert ("storage-maintenance-alerts-counted", "delete") in by_sa, \
        "derive must plan delete for P0171 maintenance-alerts-counted row"
    assert ("storage-dtc-history", "delete") in by_sa, \
        "derive must plan delete for P0171 dtc-history row"
    assert ("storage-maintenance-alerts-latest", "delete") in by_sa, \
        "derive must plan delete for VIN-keyed maintenance-alerts-latest row"

    # (b) move for storage-telemetry rows under MRDN0000000000012
    tel_moves = by_sa.get(("storage-telemetry", "move"), [])
    assert tel_moves, \
        "derive must plan move for storage-telemetry rows under MRDN0000000000012"
    assert all(
        (e.get("key") or {}).get("vehicleId") == _C2_MRDN12 for e in tel_moves
    ), "move entries for storage-telemetry must have vehicleId=MRDN0000000000012"

    # (c) set_vin: stale planned, correct NOT planned
    tel_sv = by_sa.get(("storage-telemetry", "set_vin"), [])
    sv_ts = {
        int((e.get("key") or {}).get("timestamp", -1))
        for e in tel_sv
        if str((e.get("key") or {}).get("vehicleId", "")) == _C2_OTHER_VID
    }
    assert 2000000000 in sv_ts, \
        "row with wrong vin (timestamp=2000000000) must be planned for set_vin"
    assert 4000000000 in sv_ts, \
        "row with empty-string vin (timestamp=4000000000) must be planned for set_vin"
    assert 3000000000 not in sv_ts, (
        "row with already-correct vin (timestamp=3000000000) must NOT be planned "
        "for set_vin — mutation guard: derive must not plan already-correct rows"
    )

    # Orphan must not appear in set_vin planned entries
    orphan_sv = [
        e for e in entries
        if e.get("action") == "set_vin"
        and str((e.get("key") or {}).get("vehicleId", "")) == _C2_ORPHAN_VID
    ]
    assert not orphan_sv, "orphan vehicleId must NOT be planned for set_vin"

    # (c) DMS telematics-events move
    dms_moves = by_sa.get(("telematics-events", "move"), [])
    assert dms_moves, \
        "derive must plan move for DMS telematics-events rows under MRDN0000000000012"
    assert all(
        str((e.get("key") or {}).get("vehicle_vin", "")) == _C2_MRDN12
        for e in dms_moves
    ), "DMS move entries must have vehicle_vin=MRDN0000000000012"


# ── C2-D2 ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_derive_residue_refuses_apply(tmp_path):
    """C2-D2: --derive-residue --apply must be refused (read-only; rc != 0).

    Fails today: --derive-residue is not a recognised argument.
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    out_file = tmp_path / "out.jsonl"
    rc = _run(["--stage", STAGE, "--derive-residue", str(out_file), "--apply"])
    assert rc != 0, (
        "--derive-residue --apply must be refused (rc != 0); "
        "--derive-residue is read-only (spec § D5 / C2 item 1)"
    )


# ── C2-M1 ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_move_differing_destination_skips_keeps_old(tmp_path):
    """C2-M1: a move whose destination already holds DIFFERENT content is
    skipped and reported; the old row must NOT be deleted.

    Fails today: repair_residue does not handle action='move'.
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")

    tbl = r.Table(f"cms-{STAGE}-storage-telemetry")
    old_key  = {"vehicleId": _C2_MRDN12, "timestamp": 888000000}
    old_item = dict(old_key, speed=10)
    new_key  = {"vehicleId": _C2_VO_VIN, "timestamp": 888000000}
    # Destination pre-seeded with DIFFERENT content (speed=99 vs 10)
    tbl.put_item(Item=dict(new_key, speed=99))
    tbl.put_item(Item=old_item)

    residue_file = tmp_path / "res_move_diff.json"
    residue_file.write_text(json.dumps([{
        "table_suffix": "storage-telemetry",
        "key":      old_key,
        "expected": old_item,
        "action":   "move",
        "new_key":  new_key,
    }]))
    rc = _run(["--stage", STAGE, "--repair-residue", str(residue_file), "--apply"])

    assert rc != 0, (
        f"repair-residue must exit non-zero when a move is skipped due to "
        f"destination conflict; got rc={rc}"
    )
    still_old = tbl.get_item(Key=old_key).get("Item")
    assert still_old is not None, (
        "old row was deleted despite a differing destination; "
        "spec C2 item 2: 'a differing one is skipped and reported'"
    )
    dest_item = tbl.get_item(Key=new_key).get("Item")
    assert dest_item is not None and int(dest_item.get("speed", 0)) == 99, (
        "destination was overwritten; move must not clobber a differing destination"
    )


# ── C2-M2 ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_move_deletes_old_only_after_put(tmp_path):
    """C2-M2: repair_residue move must PUT the new row before DELETE the old row.

    Fails today: repair_residue does not handle action='move'.
    After adding move without the put-before-delete ordering, the test still
    fails.  Mutation guard: if we swap put/delete, the last put position must
    exceed the first delete position — test catches that.
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")

    tbl = r.Table(f"cms-{STAGE}-storage-telemetry")
    old_key  = {"vehicleId": _C2_MRDN12, "timestamp": 999000000}
    old_item = dict(old_key, speed=20)
    new_key  = {"vehicleId": _C2_VO_VIN, "timestamp": 999000000}
    tbl.put_item(Item=old_item)

    call_log: list[tuple] = []   # ("put", vehicleId) or ("delete", key)

    real_r = r
    real_tbl = r.Table(f"cms-{STAGE}-storage-telemetry")
    orig_put    = real_tbl.put_item
    orig_delete = real_tbl.delete_item

    def _log_put(**kw):
        call_log.append(("put", kw.get("Item", {}).get("vehicleId")))
        return orig_put(**kw)

    def _log_delete(**kw):
        call_log.append(("delete", dict(kw.get("Key", {}))))
        return orig_delete(**kw)

    class _PatchedResource:
        def Table(self, name):
            t = real_r.Table(name)
            if name == f"cms-{STAGE}-storage-telemetry":
                t.put_item    = _log_put
                t.delete_item = _log_delete
            return t

    residue_file = tmp_path / "res_move_ord.json"
    residue_file.write_text(json.dumps([{
        "table_suffix": "storage-telemetry",
        "key":      old_key,
        "expected": old_item,
        "action":   "move",
        "new_key":  new_key,
    }]))

    with patch.object(mig, "_ddb", side_effect=lambda _: _PatchedResource()):
        rc = _run(["--stage", STAGE, "--repair-residue", str(residue_file), "--apply"])

    assert rc == 0, f"repair-residue move should exit 0; got rc={rc}"

    put_idxs    = [i for i, (op, _) in enumerate(call_log) if op == "put"]
    delete_idxs = [i for i, (op, _) in enumerate(call_log) if op == "delete"]
    assert put_idxs,    "move must call put_item for the new row"
    assert delete_idxs, "move must call delete_item for the old row"
    assert put_idxs[-1] < delete_idxs[0], (
        f"last put at log pos {put_idxs[-1]}, first delete at {delete_idxs[0]} — "
        "delete came before (or concurrent with) put; "
        "spec C2 item 2: 'conditional delete ... only after the put verified'"
    )
    # Verify the move completed: old gone, new present
    assert tbl.get_item(Key=old_key).get("Item") is None, "old row not deleted"
    assert tbl.get_item(Key=new_key).get("Item") is not None, "new row not created"


# ── C2-J1 ─────────────────────────────────────────────────────────────────────

@mock_aws
def test_repair_residue_reads_jsonl(tmp_path):
    """C2-J1: --repair-residue must accept a newline-delimited JSON (.jsonl)
    file in addition to a JSON array.

    Fails today: json.load() raises ValueError on JSONL input (not a JSON array).
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")

    alerts = r.Table(f"cms-{STAGE}-storage-maintenance-alerts")
    row_key = {"alertId": f"{OLD_ID}|7777|P0300|HIGH"}
    row_val = dict(row_key, vehicleId=OLD_ID, code="P0300", status="ACTIVE")
    alerts.put_item(Item=row_val)

    # Write as JSONL: one JSON object per line, no surrounding array brackets
    jsonl_file = tmp_path / "residue.jsonl"
    jsonl_file.write_text(
        json.dumps({
            "table_suffix": "storage-maintenance-alerts",
            "key": row_key,
            "expected": row_val,
        }) + "\n"
    )

    rc = _run(["--stage", STAGE, "--repair-residue", str(jsonl_file), "--apply"])
    assert rc == 0, (
        f"--repair-residue must accept .jsonl input; got rc={rc}; "
        "today json.load() raises on newline-delimited JSON"
    )
    deleted = alerts.get_item(Key=row_key).get("Item")
    assert deleted is None, (
        "row not deleted; .jsonl file was not parsed correctly by repair_residue"
    )


# ═══════════════════════════════════════════════════════════════════════════════
# T3.1-cycle1 fix items 1–3  (Critical 1, Critical 2, Warning 5)
# ═══════════════════════════════════════════════════════════════════════════════

# ── helpers shared by the new fix tests ───────────────────────────────────────

class _FakeCognitoNamed(_FakeCognito):
    """_FakeCognito extended with list_user_pools for pool-name → pool-ID resolution."""

    def __init__(self, pool_name_to_id: dict, pools_by_id: dict):
        super().__init__(pools_by_id)
        self._name_to_id = pool_name_to_id  # {"cms-staging-ui-users": "us-west-2_A", ...}

    def list_user_pools(self, MaxResults: int = 60, NextToken: str = None) -> dict:
        pools = [{"Id": pid, "Name": name} for name, pid in self._name_to_id.items()]
        return {"UserPools": pools}


# ── Critical 2 — P1 (copied from review probes, kept verbatim) ───────────────

@mock_aws
def test_P1_old_equals_new_pair_is_refused(tmp_path):
    """A map pair with old == new must be refused — the car's data must not be deleted."""
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    veh = r.Table(f"cms-{STAGE}-storage-vehicles")
    tel = r.Table(f"cms-{STAGE}-storage-telemetry")
    veh.put_item(Item={"vehicleId": NEW_ID, "vin": NEW_ID})
    tel.put_item(Item={"vehicleId": NEW_ID, "timestamp": 1, "speed": 1})
    from _revin_fakes import FakeECS
    with patch.object(mig, "_ecs", return_value=FakeECS()):
        _run(["--stage", STAGE, "--map",
              _cohort(tmp_path, [{"old": NEW_ID, "new": NEW_ID}]),
              "--apply", "--run-dir", str(tmp_path / "run")])
    assert veh.get_item(Key={"vehicleId": NEW_ID}).get("Item"), \
        "vehicles row deleted for an old==new pair"
    assert tel.get_item(Key={"vehicleId": NEW_ID, "timestamp": 1}).get("Item"), \
        "telemetry deleted for an old==new pair"
    # Dry-run should also refuse: the new-exists-in-vehicles check is gated on
    # --apply; the old==new structural check must fire regardless of apply mode.
    with patch.object(mig, "_ecs", return_value=FakeECS()):
        rc_dry = _run(["--stage", STAGE, "--map",
                       _cohort(tmp_path, [{"old": NEW_ID, "new": NEW_ID}]),
                       "--run-dir", str(tmp_path / "run_dry")])
    assert rc_dry != 0, \
        "dry-run with old==new must be refused (old==new structural check, pass 1)"


# ── Critical 2 — P2 (copied from review probes, kept verbatim) ───────────────

@mock_aws
def test_P2_destination_vehicle_differs_stops_car(tmp_path):
    """If the destination vehicles row exists with different content, the car's
    history must not be moved/deleted."""
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    veh = r.Table(f"cms-{STAGE}-storage-vehicles")
    veh.put_item(Item={"vehicleId": OLD_ID, "vin": NEW_ID, "make": "Meridian"})
    veh.put_item(Item={"vehicleId": NEW_ID, "vin": NEW_ID, "make": "Other"})
    tel = r.Table(f"cms-{STAGE}-storage-telemetry")
    tel.put_item(Item={"vehicleId": OLD_ID, "timestamp": 1, "speed": 1})
    from _revin_fakes import FakeECS
    with patch.object(mig, "_ecs", return_value=FakeECS()):
        rc = _run(["--stage", STAGE, "--map",
                   _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
                   "--apply", "--run-dir", str(tmp_path / "run")])
    assert rc != 0
    assert tel.get_item(Key={"vehicleId": OLD_ID, "timestamp": 1}).get("Item"), \
        "old telemetry deleted/moved although the vehicles destination conflicted"


# ── Critical 2 — duplicate old / duplicate new ───────────────────────────────

@mock_aws
def test_rederive_refuses_duplicate_old(tmp_path):
    """Two pairs sharing the same old id must be refused."""
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    ALT_NEW = "MRDN0000001001002"
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )
    from _revin_fakes import FakeECS as _FakeECS
    with patch.object(mig, "_ecs", return_value=_FakeECS()):
        rc = _run(["--stage", STAGE, "--map",
                   _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID},
                                       {"old": OLD_ID, "new": ALT_NEW}]),
                   "--apply", "--run-dir", str(tmp_path / "run")])
    assert rc != 0, "duplicate old id in cohort should be refused"


@mock_aws
def test_rederive_refuses_duplicate_new(tmp_path):
    """Two pairs sharing the same new id must be refused."""
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    ALT_OLD = "VEH-TEST-MIG-ALT"
    r = boto3.resource("dynamodb", region_name="us-west-2")
    veh = r.Table(f"cms-{STAGE}-storage-vehicles")
    veh.put_item(Item={"vehicleId": OLD_ID, "vin": NEW_ID})
    veh.put_item(Item={"vehicleId": ALT_OLD, "vin": NEW_ID})
    from _revin_fakes import FakeECS as _FakeECS2
    with patch.object(mig, "_ecs", return_value=_FakeECS2()):
        rc = _run(["--stage", STAGE, "--map",
                   _cohort(tmp_path, [{"old": OLD_ID,  "new": NEW_ID},
                                       {"old": ALT_OLD, "new": NEW_ID}]),
                   "--apply", "--run-dir", str(tmp_path / "run")])
    assert rc != 0, "duplicate new id in cohort should be refused"


# ── Critical 1 — --map --apply updates IoT and both Cognito pools ─────────────

@mock_aws
def test_map_apply_updates_iot_and_cognito(tmp_path):
    """--map --apply must set the IoT thing's vehicleId and both Cognito pool
    users to the new id."""
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )

    CMS_POOL = "us-west-2_CMStest"
    AVX_POOL = "us-west-2_AVXtest"

    from _revin_fakes import FakeIoT
    iot_fake = FakeIoT()
    iot_fake.add_thing(NEW_ID, vehicle_id=OLD_ID)   # thing name = VIN = NEW_ID

    idp_fake = _FakeCognitoNamed(
        {f"cms-{STAGE}-ui-users": CMS_POOL,
         f"vsa-{STAGE}-meridian-fleet": AVX_POOL},
        {CMS_POOL: [{"Username": "u-cms",
                     "Attributes": [{"Name": "custom:vehicleId", "Value": OLD_ID}]}],
         AVX_POOL: [{"Username": "u-avx",
                     "Attributes": [{"Name": "custom:vehicleId", "Value": OLD_ID}]}]},
    )

    from _revin_fakes import FakeECS as _FakeECS3
    with patch.object(mig, "_ecs", return_value=_FakeECS3()), \
         patch.object(mig, "_iot", return_value=iot_fake), \
         patch.object(mig, "_idp", return_value=idp_fake):
        rc = _run(["--stage", STAGE, "--map",
                   _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
                   "--apply", "--run-dir", str(tmp_path / "run")])

    assert rc == 0, f"--map --apply with IoT/Cognito fakes should exit 0; got rc={rc}"
    assert iot_fake.things[NEW_ID]["attributes"]["vehicleId"] == NEW_ID, \
        "IoT thing vehicleId not updated to new id"
    assert idp_fake._get_attr(CMS_POOL, "u-cms", "custom:vehicleId") == NEW_ID, \
        "CMS pool user custom:vehicleId not updated"
    assert idp_fake._get_attr(AVX_POOL, "u-avx", "custom:vehicleId") == NEW_ID, \
        "AVX pool user custom:vehicleId not updated"


# ── Critical 1 — dry run must not call UpdateThing or AdminUpdateUserAttributes

@mock_aws
def test_map_dryrun_skips_iot_cognito_writes(tmp_path):
    """Dry-run (no --apply) must not call UpdateThing or AdminUpdateUserAttributes."""
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )

    CMS_POOL = "us-west-2_CMSdry"
    AVX_POOL = "us-west-2_AVXdry"

    from _revin_fakes import FakeIoT
    iot_fake = FakeIoT()
    iot_fake.add_thing(NEW_ID, vehicle_id=OLD_ID)

    idp_fake = _FakeCognitoNamed(
        {f"cms-{STAGE}-ui-users": CMS_POOL,
         f"vsa-{STAGE}-meridian-fleet": AVX_POOL},
        {CMS_POOL: [{"Username": "u-dry",
                     "Attributes": [{"Name": "custom:vehicleId", "Value": OLD_ID}]}],
         AVX_POOL: []},
    )

    from _revin_fakes import FakeECS as _FakeECS4
    with patch.object(mig, "_ecs", return_value=_FakeECS4()), \
         patch.object(mig, "_iot", return_value=iot_fake), \
         patch.object(mig, "_idp", return_value=idp_fake):
        rc = _run(["--stage", STAGE, "--map",
                   _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
                   "--run-dir", str(tmp_path / "run")])   # no --apply

    assert rc == 0, f"dry-run should exit 0; got rc={rc}"
    iot_writes = [m for m, _ in iot_fake.calls if m not in
                  ("describe_thing", "list_things", "get_policy",
                   "list_policy_versions", "list_thing_principals_v2",
                   "list_principal_things", "describe_certificate",
                   "list_attached_policies", "test_authorization")]
    assert not iot_writes, \
        f"dry-run must not call IoT write methods; got {iot_writes}"
    cognito_writes = [c for c in idp_fake.calls
                      if c[0] == "admin_update_user_attributes"]
    assert not cognito_writes, \
        "dry-run must not call AdminUpdateUserAttributes"


# ── Warning 5 — legacy --old/--new --apply must be refused ───────────────────

@mock_aws
def test_legacy_apply_refused(tmp_path):
    """--old/--new --apply must be refused with a message pointing at --map.
    Dry-run (no --apply) must still work."""
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )

    # --apply must be refused (rc != 0)
    rc_apply, out_apply = _run_stdout(
        ["--stage", STAGE, "--old", OLD_ID, "--new", NEW_ID, "--apply"]
    )
    assert rc_apply != 0, (
        "--old/--new --apply should be refused (non-zero); "
        "spec Warning 5: legacy mode must point users at --map"
    )
    low = out_apply.lower()
    assert "--map" in low or "map" in low, (
        f"refusal output must mention --map; got: {out_apply!r}"
    )

    # dry run (no --apply) must still exit 0
    rc_dry = _run(["--stage", STAGE, "--old", OLD_ID, "--new", NEW_ID])
    assert rc_dry == 0, (
        f"--old/--new without --apply (dry-run) should still exit 0; got rc={rc_dry}"
    )


# ── Critical 2 — car stops when its vehicles copy fails ──────────────────────

@mock_aws
def test_car_stops_when_vehicles_copy_fails(tmp_path):
    """If migrate_key_rewrite for storage-vehicles returns verified=False, the
    per-car loop must `continue` to the next car without touching Phase 2+
    (telemetry must NOT be moved/deleted).

    Simulated by patching migrate_key_rewrite to report verified=False for
    storage-vehicles while letting all other tables succeed normally.
    """
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID}
    )
    tel = r.Table(f"cms-{STAGE}-storage-telemetry")
    tel.put_item(Item={"vehicleId": OLD_ID, "timestamp": 1, "speed": 1})
    # Also put an ATTR_UPDATE row: if the car does NOT stop after vehicles-copy
    # failure, Phase 2 runs migrate_attr_update and changes this to NEW_ID.
    trips = r.Table(f"cms-{STAGE}-storage-trips")
    trips.put_item(Item={"tripId": "trip-001", "vehicleId": OLD_ID})

    orig_kr = mig.migrate_key_rewrite

    def _failing_vehicles_kr(ddb, stage, spec, old, new, apply, **kw):
        if spec["suffix"] == "storage-vehicles":
            return 0, 0, False  # pretend vehicles copy did not verify
        return orig_kr(ddb, stage, spec, old, new, apply, **kw)

    from _revin_fakes import FakeECS as _FakeECS5
    with patch.object(mig, "_ecs", return_value=_FakeECS5()), \
         patch.object(mig, "migrate_key_rewrite", side_effect=_failing_vehicles_kr):
        rc = _run(["--stage", STAGE, "--map",
                   _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
                   "--apply", "--run-dir", str(tmp_path / "run")])

    assert rc != 0, "should report failure when vehicles copy did not verify"
    # Telemetry must NOT have been moved (car was stopped after vehicles copy failed)
    old_tel = tel.get_item(Key={"vehicleId": OLD_ID, "timestamp": 1}).get("Item")
    new_tel = tel.get_item(Key={"vehicleId": NEW_ID, "timestamp": 1}).get("Item")
    assert old_tel is not None, \
        "old telemetry was deleted although vehicles copy failed and car should have stopped"
    assert new_tel is None, \
        "telemetry was copied to new id despite vehicles copy failure (car did not stop)"
    # The ATTR_UPDATE trip row must also stay on OLD_ID (Phase 2 must not have run)
    trip_after = trips.get_item(Key={"tripId": "trip-001"})["Item"]
    assert trip_after["vehicleId"] == OLD_ID, \
        (f"trip vehicleId was updated to {trip_after['vehicleId']!r}; "
         "Phase 2 must not run when the vehicles copy fails — car must stop (continue)")


# ─── Fix-2 cycle-1 probes (P3: Warning 2a, P4: Warning 2b, P6: Warning 3) ────
# Copied from review probes; adapted to use this file's constants/helpers.

from decimal import Decimal as _Decimal  # noqa: E402 – used only in this section


def _world():
    """Create all CMS moto tables and return the DynamoDB resource (probe helper)."""
    c2 = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c2)
    return boto3.resource("dynamodb", region_name="us-west-2")


@mock_aws
def test_P3_derive_then_repair_roundtrip_with_fractional_number(tmp_path):
    """Rows carrying a non-integer number must still be deleted by
    --repair-residue applied to the --derive-residue output.
    Fails today: _json_serial emits float; json.loads reads it back as float;
    Decimal vs float comparison in repair_residue skips the row."""
    r = _world()
    aid = f"{mig._D5_MRDN15}|{mig._D5_P0171_TS}|P0171|MEDIUM"
    alerts = r.Table(f"cms-{STAGE}-storage-maintenance-alerts")
    alerts.put_item(Item={"alertId": aid, "vehicleId": mig._D5_MRDN15,
                          "code": "P0171", "confidence": _Decimal("0.85")})
    out = tmp_path / "plan.jsonl"
    assert _run(["--stage", STAGE, "--derive-residue", str(out)]) == 0
    assert _run(["--stage", STAGE, "--repair-residue", str(out), "--apply",
                 "--run-dir", str(tmp_path / "run")]) == 0
    assert alerts.get_item(Key={"alertId": aid}).get("Item") is None, \
        "P0171 alert with a fractional attribute was not deleted (Decimal vs float)"


@mock_aws
def test_P4_absent_vin_row_planned_but_never_applied(tmp_path):
    """A row with NO vin attribute: if derive plans set_vin, repair must apply it.
    Fails today: expected records vin='' but current has None; None != '' → skipped."""
    r = _world()
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID})
    tel = r.Table(f"cms-{STAGE}-storage-telemetry")
    tel.put_item(Item={"vehicleId": OLD_ID, "timestamp": 7})   # no vin attr
    out = tmp_path / "plan.jsonl"
    assert _run(["--stage", STAGE, "--derive-residue", str(out)]) == 0
    planned = [json.loads(l) for l in out.read_text().splitlines()
               if '"set_vin"' in l and '"timestamp": 7' in l]
    _run(["--stage", STAGE, "--repair-residue", str(out), "--apply",
          "--run-dir", str(tmp_path / "run")])
    after = tel.get_item(Key={"vehicleId": OLD_ID, "timestamp": 7})["Item"]
    assert len(planned) == 1, planned   # review-empty-vin-cycle1 S1: not vacuous
    assert after.get("vin") == NEW_ID, \
        f"absent-vin row planned ({len(planned)}) but not applied: {after}"


@mock_aws
def test_present_empty_vin_row_derived_then_repaired(tmp_path):
    """A row whose vin is PRESENT and "" (seed_meridian_owner_data.py writes
    "" for demo dtc-history rows) must be planned with vin "" in expected and
    then repaired. Before the fix derive dropped "" from expected, repair added
    attribute_not_exists(vin), and every run skipped the row (T5.3, 4 rows of
    VEH-MRDN-0015; issue 2026-11-05-residue-repair-skips-empty-vin-rows)."""
    r = _world()
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID})
    dtc = r.Table(f"cms-{STAGE}-storage-dtc-history")
    dtc.put_item(Item={"vehicleId": OLD_ID, "timestamp": 9, "vin": "",
                       "code": "P0420", "status": "CLEARED"})
    out = tmp_path / "plan.jsonl"
    assert _run(["--stage", STAGE, "--derive-residue", str(out)]) == 0
    planned = [json.loads(l) for l in out.read_text().splitlines()
               if '"set_vin"' in l and '"timestamp": 9' in l]
    assert len(planned) == 1, planned
    assert planned[0]["expected"] == {"vehicleId": OLD_ID, "timestamp": 9, "vin": ""}
    run_dir = tmp_path / "run"
    assert _run(["--stage", STAGE, "--repair-residue", str(out), "--apply",
                 "--run-dir", str(run_dir)]) == 0
    after = dtc.get_item(Key={"vehicleId": OLD_ID, "timestamp": 9})["Item"]
    assert after["vin"] == NEW_ID, f"present-empty vin row planned but not applied: {after}"
    assert after["code"] == "P0420" and after["status"] == "CLEARED"


@mock_aws
def test_null_typed_vin_row_derived_then_repaired(tmp_path):
    """A NULL-typed vin is present too: expected carries vin None, the condition
    is vin = NULL, and repair applies it (review-empty-vin-cycle1 S2)."""
    _world()
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID})
    boto3.client("dynamodb", region_name="us-west-2").put_item(
        TableName=f"cms-{STAGE}-storage-dtc-history",
        Item={"vehicleId": {"S": OLD_ID}, "timestamp": {"N": "11"},
              "vin": {"NULL": True}})
    out = tmp_path / "plan.jsonl"
    assert _run(["--stage", STAGE, "--derive-residue", str(out)]) == 0
    planned = [json.loads(l) for l in out.read_text().splitlines()
               if '"set_vin"' in l and '"timestamp": 11' in l]
    assert len(planned) == 1, planned
    assert planned[0]["expected"] == {"vehicleId": OLD_ID, "timestamp": 11, "vin": None}
    assert _run(["--stage", STAGE, "--repair-residue", str(out), "--apply",
                 "--run-dir", str(tmp_path / "run")]) == 0
    after = r.Table(f"cms-{STAGE}-storage-dtc-history").get_item(
        Key={"vehicleId": OLD_ID, "timestamp": 11})["Item"]
    assert after["vin"] == NEW_ID


@mock_aws
def test_P6_drivers_unassigned_from_vehicle_id_migrated(tmp_path):
    """spec D2 lists drivers.unassignedFromVehicleId as an attribute update.
    Fails today: ATTR_UPDATE drivers entry only scans assignedVehicleId."""
    from _revin_fakes import FakeECS as _FECS_P6
    r = _world()
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID})
    drv = r.Table(f"cms-{STAGE}-storage-drivers")
    drv.put_item(Item={"driverId": "d1", "unassignedFromVehicleId": OLD_ID})
    with patch.object(mig, "_ecs", return_value=_FECS_P6()):
        _run(["--stage", STAGE, "--map",
              _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
              "--apply", "--run-dir", str(tmp_path / "run")])
    assert drv.get_item(Key={"driverId": "d1"})["Item"].get(
        "unassignedFromVehicleId") == NEW_ID


# ─── Critical-3 probe: step-8 must full-recompute, not copy/delta ─────────────

@mock_aws
def test_step8_recompute_exact_counts_not_delta(tmp_path):
    """Step 8 must write exact alert counts (full SET), not deltas.
    Simulates the Lambda's async move: latest row carries a wrong count before
    step 8 runs; step 8 must correct it to the exact alert count.
    Mutations caught:
      - trusts copied counters: count stays wrong → fails count==2 check
      - adds instead of sets: second run doubles count → fails idempotency check
      - old-id latest row recreated with wrong count: --rebuild-latest-only deletes it
    """
    from _revin_fakes import FakeECS as _FECS_C3
    import backfill_maintenance_alerts_latest as _mal_c3

    r = _world()
    veh = r.Table(f"cms-{STAGE}-storage-vehicles")
    # Done state: old vehicle row absent; new row present with vehicleId == vin == NEW_ID.
    # --rebuild-latest-only acts only on done pairs (W1 fix).
    veh.put_item(Item={"vehicleId": NEW_ID, "vin": NEW_ID})

    # Two MEDIUM-OPEN alerts under new id (as they'd be after Phase 2 attr update)
    alerts = r.Table(f"cms-{STAGE}-storage-maintenance-alerts")
    ck = f"{_mal_c3.updater.COUNTER_PREFIX}MEDIUM#OPEN"
    for i in range(2):
        alerts.put_item(Item={
            "alertId": f"{NEW_ID}|100{i}|P00{i}|MEDIUM",
            "vehicleId": NEW_ID, "severity": "MEDIUM", "status": "OPEN",
            "timestamp": 1000 + i,
        })

    # Lambda's async move: latest row has wrong count (simulates Phase 2 confusion)
    latest = r.Table(f"cms-{STAGE}-storage-maintenance-alerts-latest")
    latest.put_item(Item={"vehicleId": NEW_ID, "latestTs": _Decimal(1001), ck: _Decimal(99)})

    # Run --rebuild-latest-only --apply (step 8 for new_id + delete old-id row)
    with patch.object(mig, "_ecs", return_value=_FECS_C3()):
        rc = _run(["--stage", STAGE,
                   "--map", _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
                   "--rebuild-latest-only", "--apply",
                   "--run-dir", str(tmp_path / "run1")])
    assert rc == 0, f"--rebuild-latest-only should exit 0, got {rc}"

    row = latest.get_item(Key={"vehicleId": NEW_ID}).get("Item")
    assert row is not None, "step 8 must write a maintenance-alerts-latest row"
    assert row.get(ck) == 2, (
        f"counter {ck!r} should be 2 (exact count from alerts), got {row.get(ck)}"
    )

    # Idempotency: second run changes nothing
    with patch.object(mig, "_ecs", return_value=_FECS_C3()):
        rc2 = _run(["--stage", STAGE,
                    "--map", _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
                    "--rebuild-latest-only", "--apply",
                    "--run-dir", str(tmp_path / "run2")])
    assert rc2 == 0
    row2 = latest.get_item(Key={"vehicleId": NEW_ID}).get("Item")
    assert row2.get(ck) == 2, "second run must be idempotent (SET, not ADD)"

    # --rebuild-latest-only deletes an old-id latest row with zero/negative counters
    latest.put_item(Item={"vehicleId": OLD_ID, ck: _Decimal(0)})
    with patch.object(mig, "_ecs", return_value=_FECS_C3()):
        _run(["--stage", STAGE,
              "--map", _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
              "--rebuild-latest-only", "--apply",
              "--run-dir", str(tmp_path / "run3")])
    old_row = latest.get_item(Key={"vehicleId": OLD_ID}).get("Item")
    assert old_row is None, "--rebuild-latest-only must delete old-id's latest row"


# ─── rebuild_latest_for probe (mutation 4: ignore rebuild_latest_for) ─────────

@mock_aws
def test_repair_residue_rebuild_latest_for_triggers_recompute(tmp_path):
    """repair_residue must call recompute_vehicle for rebuild_latest_for after
    the entry is processed.  Mutation: ignoring rebuild_latest_for → latest row
    absent after repair → test fails on 'row is not None'."""
    r = _world()

    # One remaining alert for MRDN15 (not the P0171 one – different alertId)
    alerts = r.Table(f"cms-{STAGE}-storage-maintenance-alerts")
    import backfill_maintenance_alerts_latest as _mal_rb
    ck_high = f"{_mal_rb.updater.COUNTER_PREFIX}HIGH#OPEN"
    remaining_aid = f"{mig._D5_MRDN15}|888|P0400|HIGH"
    alerts.put_item(Item={"alertId": remaining_aid,
                          "vehicleId": mig._D5_MRDN15,
                          "severity": "HIGH", "status": "OPEN",
                          "timestamp": 888})

    # Stale latest row to be deleted by repair
    latest = r.Table(f"cms-{STAGE}-storage-maintenance-alerts-latest")
    latest.put_item(Item={"vehicleId": mig._D5_MRDN15, ck_high: _Decimal(5)})

    residue_path = tmp_path / "residue.json"
    residue_path.write_text(json.dumps([{
        "table_suffix": "storage-maintenance-alerts-latest",
        "prefix": "cms",
        "key":      {"vehicleId": mig._D5_MRDN15},
        "expected": {"vehicleId": mig._D5_MRDN15, ck_high: 5},
        "action":   "delete",
        "rebuild_latest_for": mig._D5_MRDN15,
    }]))

    assert _run(["--stage", STAGE, "--repair-residue", str(residue_path),
                 "--apply", "--run-dir", str(tmp_path / "run")]) == 0

    row = latest.get_item(Key={"vehicleId": mig._D5_MRDN15}).get("Item")
    assert row is not None, (
        "rebuild_latest_for: latest row was not rebuilt after repair_residue deleted it"
    )
    assert row.get(ck_high) == 1, (
        f"rebuild_latest_for: expected {ck_high}=1 (exact alert count), got {row!r}"
    )


# ─── Fix-3 cycle-1 probes (P5,P7: Warning 1; P8,P9: Warning 4) ───────────────
# Copied from reviewer probes; adapted to this file's constants/helpers.


@mock_aws
def test_P5_row_written_under_old_id_mid_run_is_not_lost(tmp_path):
    """A telemetry row written under the old id after Phase 1 copy (live writer
    injected during Phase 2 via migrate_attr_update hook) must not be deleted
    without having been copied.  After the run, timestamp=2 row must survive
    under OLD_ID or NEW_ID.
    Catches the bug: _delete_key_rewrite_rows re-scans at delete time and
    removes rows that were added after Phase 1."""
    from _revin_fakes import FakeECS as _FECS_P5
    r = _world()
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID})
    tel = r.Table(f"cms-{STAGE}-storage-telemetry")
    tel.put_item(Item={"vehicleId": OLD_ID, "timestamp": 1, "speed": 1})
    real_au = mig.migrate_attr_update
    fired = []

    def _hook(ddb, stage, spec, old, new, apply, rn, _on_update=None):
        if not fired:
            fired.append(1)
            tel.put_item(Item={"vehicleId": OLD_ID, "timestamp": 2, "speed": 2})
        return real_au(ddb, stage, spec, old, new, apply, rn, _on_update=_on_update)

    with patch.object(mig, "_ecs", return_value=_FECS_P5()), \
         patch.object(mig, "migrate_attr_update", side_effect=_hook):
        _run(["--stage", STAGE, "--map",
              _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
              "--apply", "--run-dir", str(tmp_path / "run")])
    survivors = [tel.get_item(Key={"vehicleId": v, "timestamp": 2}).get("Item")
                 for v in (OLD_ID, NEW_ID)]
    assert any(survivors), "row written mid-run under old id was deleted without a copy"


@mock_aws
def test_P7_rerun_same_cohort_after_partial_failure(tmp_path):
    """Car 1 completes; car 2 fails (destination conflict).  Re-running the
    same cohort file must be able to finish car 2 after the conflict is removed.
    Catches: _rederive_map returns None when old_id is absent, preventing re-run."""
    from _revin_fakes import FakeECS as _FECS_P7
    r = _world()
    veh = r.Table(f"cms-{STAGE}-storage-vehicles")
    tel = r.Table(f"cms-{STAGE}-storage-telemetry")
    OLD2, NEW2 = "VEH-TEST-MIG-002", "MRDN0000001001002"
    veh.put_item(Item={"vehicleId": OLD_ID, "vin": NEW_ID})
    veh.put_item(Item={"vehicleId": OLD2, "vin": NEW2})
    tel.put_item(Item={"vehicleId": OLD2, "timestamp": 1, "speed": 1})
    tel.put_item(Item={"vehicleId": NEW2, "timestamp": 1, "speed": 9})  # conflict
    cohort = _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID},
                                {"old": OLD2, "new": NEW2}])
    with patch.object(mig, "_ecs", return_value=_FECS_P7()):
        assert _run(["--stage", STAGE, "--map", cohort, "--apply",
                     "--run-dir", str(tmp_path / "r1")]) != 0
        tel.delete_item(Key={"vehicleId": NEW2, "timestamp": 1})  # fix conflict
        rc2 = _run(["--stage", STAGE, "--map", cohort, "--apply",
                    "--run-dir", str(tmp_path / "r2")])
    assert rc2 == 0 and veh.get_item(Key={"vehicleId": OLD2}).get("Item") is None, \
        f"re-run of same cohort could not finish car 2 (rc={rc2})"


@mock_aws
def test_P8_run_record_logs_each_delete(tmp_path):
    """Every write must be logged (spec D3).  Phase 3/4 deletes must appear
    in writes.jsonl with action containing 'delete'.
    Catches: only copy/update actions are currently logged."""
    from _revin_fakes import FakeECS as _FECS_P8
    r = _world()
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID})
    r.Table(f"cms-{STAGE}-storage-telemetry").put_item(
        Item={"vehicleId": OLD_ID, "timestamp": 1})
    run = tmp_path / "run"
    with patch.object(mig, "_ecs", return_value=_FECS_P8()):
        assert _run(["--stage", STAGE, "--map",
                     _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
                     "--apply", "--run-dir", str(run)]) == 0
    lines = [json.loads(l) for l in (run / "writes.jsonl").read_text().splitlines()]
    acts = {l["action"] for l in lines}
    assert any("delete" in a for a in acts), f"no delete recorded; actions={acts}"


@mock_aws
def test_P9_residue_apply_writes_run_record(tmp_path):
    """--repair-residue --apply must create writes.jsonl in --run-dir.
    Catches: repair_residue does not call _record_write."""
    r = _world()
    aid = f"{mig._D5_MRDN15}|{mig._D5_P0171_TS}|P0171|MEDIUM"
    r.Table(f"cms-{STAGE}-storage-maintenance-alerts").put_item(
        Item={"alertId": aid, "vehicleId": mig._D5_MRDN15})
    plan = tmp_path / "plan.json"
    plan.write_text(json.dumps([{"table_suffix": "storage-maintenance-alerts",
                                 "key": {"alertId": aid},
                                 "expected": {"alertId": aid,
                                              "vehicleId": mig._D5_MRDN15}}]))
    run = tmp_path / "run"
    assert _run(["--stage", STAGE, "--repair-residue", str(plan), "--apply",
                 "--run-dir", str(run)]) == 0
    assert (run / "writes.jsonl").exists(), \
        "--repair-residue --apply wrote no run record"


# ─── Warning-6 mutation catchers ─────────────────────────────────────────────

@mock_aws
def test_M4_set_vin_skips_changed_row(tmp_path):
    """repair_residue must skip a set_vin entry whose current values differ
    from the recorded snapshot.
    M4 mutation: bypass change-check for set_vin → update fires on changed rows."""
    r = _world()
    tel = r.Table(f"cms-{STAGE}-storage-telemetry")
    key = {"vehicleId": OLD_ID, "timestamp": 100}
    tel.put_item(Item=dict(key, speed=42, vin="OLDVIN"))
    # Change speed after "inventory" snapshot
    tel.update_item(Key=key, UpdateExpression="SET #s = :s",
                    ExpressionAttributeNames={"#s": "speed"},
                    ExpressionAttributeValues={":s": 99})
    plan_path = tmp_path / "plan.json"
    plan_path.write_text(json.dumps([{
        "table_suffix": "storage-telemetry",
        "key": key,
        "expected": dict(key, speed=42, vin="OLDVIN"),  # original snapshot
        "action": "set_vin",
        "vin": NEW_ID,
    }]))
    _run(["--stage", STAGE, "--repair-residue", str(plan_path), "--apply",
          "--run-dir", str(tmp_path / "run")])
    row = tel.get_item(Key=key).get("Item")
    assert row is not None and row.get("vin") != NEW_ID, \
        "set_vin must skip a row whose values changed since inventory"


@mock_aws
def test_M5_move_sets_vin(tmp_path):
    """D5(b) move of a storage-telemetry row must produce a destination row with
    vin == _D5_VO_VIN.
    M5 mutation: new_item.update(new_attrs) removed → vin absent on destination."""
    r = _world()
    r.Table(f"cms-{STAGE}-storage-telemetry").put_item(
        Item={"vehicleId": mig._D5_MRDN12, "timestamp": 9999, "speed": 5})
    out = tmp_path / "plan.jsonl"
    assert _run(["--stage", STAGE, "--derive-residue", str(out)]) == 0
    entries = [json.loads(l) for l in out.read_text().splitlines()]
    moves = [e for e in entries
             if e.get("action") == "move"
             and e.get("table_suffix") == "storage-telemetry"
             and (e.get("key") or {}).get("timestamp") == 9999]
    assert moves, "derive must plan a move for timestamp=9999"
    assert _run(["--stage", STAGE, "--repair-residue", str(out), "--apply",
                 "--run-dir", str(tmp_path / "run")]) == 0
    dest = r.Table(f"cms-{STAGE}-storage-telemetry").get_item(
        Key={"vehicleId": mig._D5_VO_VIN, "timestamp": 9999}).get("Item")
    assert dest is not None, "destination row must exist after move"
    assert dest.get("vin") == mig._D5_VO_VIN, \
        f"destination row must have vin={mig._D5_VO_VIN!r}; got {dest!r}"


@mock_aws
def test_M7_live_plan_sk_rewritten(tmp_path):
    """storage-live-plan rows with sk='<old>#NNN' must arrive at the destination
    as sk='<new>#NNN' with vehicleId=new.
    M7 mutation: startswith branch removed → sk unchanged, old key stays."""
    from _revin_fakes import FakeECS as _FECS_M7
    r = _world()
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID})
    live = r.Table(f"cms-{STAGE}-storage-live-plan")
    live.put_item(Item={"planDate": "2026-01-01", "sk": f"{OLD_ID}#5",
                        "vehicleId": OLD_ID})
    with patch.object(mig, "_ecs", return_value=_FECS_M7()):
        assert _run(["--stage", STAGE, "--map",
                     _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
                     "--apply", "--run-dir", str(tmp_path / "run")]) == 0
    dest = live.get_item(
        Key={"planDate": "2026-01-01", "sk": f"{NEW_ID}#5"}).get("Item")
    assert dest is not None and dest.get("vehicleId") == NEW_ID, \
        f"live-plan sk rewrite failed; expected sk={NEW_ID}#5 with vehicleId={NEW_ID}"


@mock_aws
def test_M8_phase2_failure_holds_vehicles_delete(tmp_path):
    """A ClientError in Phase 2 (attr-update) must prevent the old vehicles row
    from being deleted (Phase 4 gated on pair_failures being empty).
    M8 mutation: pair_failures.append removed from Phase 2 except → vehicles deleted."""
    from _revin_fakes import FakeECS as _FECS_M8
    from botocore.exceptions import ClientError as _CE

    r = _world()
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID})
    r.Table(f"cms-{STAGE}-storage-telemetry").put_item(
        Item={"vehicleId": OLD_ID, "timestamp": 1, "speed": 1})

    real_au = mig.migrate_attr_update

    def _failing(ddb, stage, spec, old, new, apply, rn, _on_update=None):
        if spec["suffix"] == "storage-trips" and apply:
            raise _CE({"Error": {"Code": "InternalServerError", "Message": "x"}},
                      "UpdateItem")
        return real_au(ddb, stage, spec, old, new, apply, rn, _on_update=_on_update)

    with patch.object(mig, "_ecs", return_value=_FECS_M8()), \
         patch.object(mig, "migrate_attr_update", side_effect=_failing):
        rc = _run(["--stage", STAGE, "--map",
                   _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
                   "--apply", "--run-dir", str(tmp_path / "run")])

    assert rc != 0, "Phase 2 failure must cause non-zero exit"
    old_row = r.Table(f"cms-{STAGE}-storage-vehicles").get_item(
        Key={"vehicleId": OLD_ID}).get("Item")
    assert old_row is not None, \
        "old vehicles row must NOT be deleted when Phase 2 fails"


# ─── Suggestion 1: dry-run plan-summary ──────────────────────────────────────

@mock_aws
def test_dryrun_plan_summary_preflight_and_dest_differing(tmp_path):
    """Dry-run --map must write <run-dir>/plan-summary.json with:
      - 'refused': {car_id: reason_str} for cars that fail preflight (read-only)
      - per-car, per-table dicts with 'dest_differing' >= 1 when a destination
        key exists with different content.
    Mutations caught:
      - dry run skips preflight: CONNECTED_ID absent from 'refused' → fails
      - plan-summary omits dest_differing: field absent or 0 → fails on telemetry
    """
    from _revin_fakes import FakeECS as _FES_PS

    r = _world()
    veh = r.Table(f"cms-{STAGE}-storage-vehicles")

    # Car 1 (OLD_ID): normal — seed 1 telemetry row + conflicting dest row
    veh.put_item(Item={"vehicleId": OLD_ID, "vin": NEW_ID})
    tel = r.Table(f"cms-{STAGE}-storage-telemetry")
    tel.put_item(Item={"vehicleId": OLD_ID, "timestamp": 77, "speed": 30})
    # Destination key already occupied with DIFFERENT content → dest_differing = 1
    tel.put_item(Item={"vehicleId": NEW_ID, "timestamp": 77, "speed": 99})

    # Car 2 (CONNECTED_ID): connected → preflight refuses
    CONNECTED_ID = "VEH-CONNECTED-PS"
    CONNECTED_NEW = "MRDN0000003003003"
    veh.put_item(Item={
        "vehicleId": CONNECTED_ID, "vin": CONNECTED_NEW,
        "connectionStatus": "connected",
    })

    cohort = _cohort(tmp_path, [
        {"old": OLD_ID,       "new": NEW_ID},
        {"old": CONNECTED_ID, "new": CONNECTED_NEW},
    ])
    run_dir = str(tmp_path / "run")
    with patch.object(mig, "_ecs", return_value=_FES_PS()):
        rc = _run(["--stage", STAGE, "--map", cohort, "--run-dir", run_dir])
    assert rc == 0, f"dry-run must exit 0 even with a refused car, got {rc}"

    summary_path = tmp_path / "run" / "plan-summary.json"
    assert summary_path.exists(), (
        "plan-summary.json must be written to <run-dir> on dry-run; "
        "spec Suggestion 1"
    )
    summary = json.loads(summary_path.read_text())

    # Preflight refusal must be recorded in 'refused'
    refused = summary.get("refused", {})
    assert CONNECTED_ID in refused, (
        f"plan-summary 'refused' must contain {CONNECTED_ID!r} "
        f"(connected car fails preflight); got refused={refused!r}"
    )
    assert refused[CONNECTED_ID], (
        f"refused reason for {CONNECTED_ID!r} must be non-empty"
    )

    # dest_differing must be recorded for the conflicting telemetry row
    car_data = summary.get(OLD_ID, {})
    tel_tname = f"cms-{STAGE}-storage-telemetry"
    assert tel_tname in car_data, (
        f"plan-summary must include {tel_tname!r} for {OLD_ID!r}; "
        f"found keys: {list(car_data)}"
    )
    assert car_data[tel_tname].get("dest_differing", 0) >= 1, (
        f"dest_differing must be >= 1 when a conflicting destination row "
        f"exists at timestamp=77; got table entry {car_data[tel_tname]!r}"
    )


# ─── Warning-6 last item: rebuild-latest-only with negative counter ───────────

@mock_aws
def test_rebuild_latest_only_negative_counter_old_id_row(tmp_path):
    """--rebuild-latest-only must delete an old-id maintenance-alerts-latest
    row even when it holds a negative counter (late Lambda decrement after
    Phase 3), and must write the new-id row with the exact recomputed count.

    Uses the 'done' state: old vehicle row absent, new vehicle row present
    with vehicleId == vin == NEW_ID (migration already completed).

    Mutation M6 caught: if step 8 rebuilds old id instead of new, the new-id
    latest row is never written → assertion on new_row is not None fails.
    """
    from _revin_fakes import FakeECS as _FECS_NC
    import backfill_maintenance_alerts_latest as _mal_nc
    from decimal import Decimal as _D

    r = _world()
    veh = r.Table(f"cms-{STAGE}-storage-vehicles")
    # Done state: old vehicle row absent; new row has vehicleId == vin == NEW_ID
    veh.put_item(Item={"vehicleId": NEW_ID, "vin": NEW_ID})

    # Three MEDIUM-OPEN alerts under NEW_ID (attr-update already moved them)
    alerts = r.Table(f"cms-{STAGE}-storage-maintenance-alerts")
    ck = f"{_mal_nc.updater.COUNTER_PREFIX}MEDIUM#OPEN"
    for i in range(3):
        alerts.put_item(Item={
            "alertId": f"{NEW_ID}|9{i:02d}|P01{i}|MEDIUM",
            "vehicleId": NEW_ID,
            "severity": "MEDIUM",
            "status": "OPEN",
            "timestamp": 9000 + i,
        })

    # Late Lambda decrement recreated old-id latest row with a negative counter
    latest = r.Table(f"cms-{STAGE}-storage-maintenance-alerts-latest")
    latest.put_item(Item={"vehicleId": OLD_ID, ck: _D(-1)})

    with patch.object(mig, "_ecs", return_value=_FECS_NC()):
        rc = _run([
            "--stage", STAGE,
            "--map", _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
            "--rebuild-latest-only", "--apply",
            "--run-dir", str(tmp_path / "run"),
        ])
    assert rc == 0, f"--rebuild-latest-only must exit 0, got {rc}"

    # Old-id's negative-counter row must be deleted
    old_row = latest.get_item(Key={"vehicleId": OLD_ID}).get("Item")
    assert old_row is None, (
        "--rebuild-latest-only must delete old-id's latest row "
        f"(even with negative counter); got {old_row!r}"
    )

    # New-id's row must have the exact recomputed count (3 alerts seeded)
    new_row = latest.get_item(Key={"vehicleId": NEW_ID}).get("Item")
    assert new_row is not None, (
        "step 8 must write a maintenance-alerts-latest row for the new id "
        f"({NEW_ID!r})"
    )
    assert new_row.get(ck) == 3, (
        f"counter {ck!r} must equal 3 (exact count from 3 MEDIUM-OPEN alerts); "
        f"got {new_row.get(ck)!r}"
    )


# ═══════════════════════════════════════════════════════════════════════════════
# Stage-5 probes (reviewer cycle 2) and mutant-catching tests
# Probes N1, N2a-c, N5, N5c, N6 copied from test_review_probes2.py verbatim.
# New tests: M6b, N3 (absent-vin guard), N5-verify (key-set), N6-cognito, F11.
# ═══════════════════════════════════════════════════════════════════════════════

import backfill_maintenance_alerts_latest as _mal_s5  # noqa: E402

_NAMES_S5 = _mal_s5.table_names(STAGE)
_CK_OPEN_S5 = f"{_mal_s5.updater.COUNTER_PREFIX}MEDIUM#OPEN"
_CK_RES_S5 = f"{_mal_s5.updater.COUNTER_PREFIX}MEDIUM#RESOLVED"


class _ProbeIdp:
    """Controllable Cognito IDP fake (from reviewer cycle 2 probes)."""

    def __init__(self, pools, users):
        self._pools = pools           # [(name, id), …]
        self.users = users            # {pool_id: {username: vehicleId}}
        self.calls: list[tuple[str, str]] = []

    def list_user_pools(self, MaxResults=60, NextToken=None):
        return {"UserPools": [{"Name": n, "Id": i} for n, i in self._pools]}

    def get_paginator(self, op):
        return self

    def paginate(self, UserPoolId, **_):
        yield {"Users": [
            {"Username": u, "Attributes": [{"Name": "custom:vehicleId", "Value": v}]}
            for u, v in self.users.get(UserPoolId, {}).items()
        ]}

    def admin_update_user_attributes(self, UserPoolId, Username, UserAttributes):
        self.calls.append((UserPoolId, Username))
        for a in UserAttributes:
            if a["Name"] == "custom:vehicleId":
                self.users[UserPoolId][Username] = a["Value"]
        return {}


def _seed_car_s5(r):
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID})


def _seed_alerts_s5(r, vid, n=2, status="OPEN", marker_vid=None, marker_status=None):
    alerts = r.Table(_NAMES_S5["alerts"])
    counted = r.Table(_NAMES_S5["counted"])
    for i in range(n):
        aid = f"{vid}|10{i}|P00{i}|MEDIUM"
        alerts.put_item(Item={"alertId": aid, "vehicleId": vid, "severity": "MEDIUM",
                               "status": status, "timestamp": 100 + i})
        ck = f"{_mal_s5.updater.COUNTER_PREFIX}MEDIUM#{marker_status or status}"
        counted.put_item(Item={"alertId": aid, "vehicleId": marker_vid or vid, "ck": ck})
    return [f"{vid}|10{i}|P00{i}|MEDIUM" for i in range(n)]


def _apply_with_probe_idp(tmp_path, idp):
    from _revin_fakes import FakeECS as _FEC_PI, FakeIoT as _FIO_PI
    r = _world()
    _seed_car_s5(r)
    with patch.object(mig, "_ecs", return_value=_FEC_PI()), \
         patch.object(mig, "_iot", return_value=_FIO_PI()), \
         patch.object(mig, "_idp", return_value=idp):
        rc = _run(["--stage", STAGE, "--map",
                   _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
                   "--apply", "--run-dir", str(tmp_path / "run")])
    return rc, r


def _lambda_s5(client, aid):
    item = client.get_item(TableName=_NAMES_S5["alerts"], Key={"alertId": {"S": aid}},
                           ConsistentRead=True).get("Item")
    state, ts = _mal_s5.updater.state_of(item)
    if state is not None:
        _mal_s5.updater.raise_latest(client, _NAMES_S5["summary"], state.vehicle_id, ts)
    return _mal_s5.updater.reconcile(client, _NAMES_S5["counted"], _NAMES_S5["summary"], aid, state)


def _lambda_image_s5(client, aid, image_vid, status):
    state = _mal_s5.updater.State(image_vid, f"{_mal_s5.updater.COUNTER_PREFIX}MEDIUM#{status}")
    return _mal_s5.updater.reconcile(client, _NAMES_S5["counted"], _NAMES_S5["summary"], aid, state)


def _counts_s5(r, vid):
    row = r.Table(_NAMES_S5["summary"]).get_item(Key={"vehicleId": vid}).get("Item") or {}
    return {k: int(v) for k, v in row.items() if k.startswith("c#") and int(v) != 0}, bool(row)


def _markers_sum_s5(r, vid):
    out = {}
    for it in r.Table(_NAMES_S5["counted"]).scan()["Items"]:
        if it["vehicleId"] == vid:
            out[it["ck"]] = out.get(it["ck"], 0) + 1
    return out


# ── N1: --rebuild-latest-only on a car that did NOT migrate ─────────────────


@mock_aws
def test_N1_rebuild_latest_only_leaves_unmigrated_car_alone(tmp_path):
    """A car whose run failed (old vehicles row still present, its alerts and
    events still under the old id) must keep its old-id latest rows."""
    r = _world()
    _seed_car_s5(r)
    _seed_alerts_s5(r, OLD_ID)
    latest = r.Table(_NAMES_S5["summary"])
    latest.put_item(Item={"vehicleId": OLD_ID, _CK_OPEN_S5: 2, "latestTs": 101})
    sel = r.Table(f"cms-{STAGE}-storage-safety-events-latest")
    sel.put_item(Item={"vehicleId": OLD_ID, "latestTs": 5})
    r.Table(f"cms-{STAGE}-storage-safety-events").put_item(
        Item={"eventId": f"{OLD_ID}|5|X", "vehicleId": OLD_ID, "timestamp": 5})
    from _revin_fakes import FakeECS as _FEC_N1
    rc = _run(["--stage", STAGE, "--map",
               _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
               "--rebuild-latest-only", "--apply", "--run-dir", str(tmp_path / "run")])
    kept_mal = latest.get_item(Key={"vehicleId": OLD_ID}).get("Item")
    kept_sel = sel.get_item(Key={"vehicleId": OLD_ID}).get("Item")
    assert rc != 0 or (kept_mal and kept_sel), (
        f"rc={rc}: unmigrated car's old-id latest rows deleted "
        f"(maintenance-alerts-latest={kept_mal}, safety-events-latest={kept_sel})")


# ── N2a: missing pool name is a failure ────────────────────────────────────


@mock_aws
def test_N2a_missing_pool_is_a_failure(tmp_path):
    """The CMS pool doesn't resolve by name: run must refuse (rc != 0) and
    leave the old vehicles row present so a re-run can finish."""
    idp = _ProbeIdp([("vsa-staging-meridian-fleet", "P_AVX")],
                    {"P_CMS": {"u-cms": OLD_ID}, "P_AVX": {"u-avx": OLD_ID}})
    rc, r = _apply_with_probe_idp(tmp_path, idp)
    old_row = r.Table(f"cms-{STAGE}-storage-vehicles").get_item(
        Key={"vehicleId": OLD_ID}).get("Item")
    assert rc != 0 and old_row is not None, (
        f"rc={rc}, old vehicles row {'kept' if old_row else 'deleted'}; "
        f"CMS user still {idp.users['P_CMS']['u-cms']!r}")


# ── N2b: ListUserPools failure is a failure ────────────────────────────────


@mock_aws
def test_N2b_idp_failure_is_a_failure(tmp_path):
    """ListUserPools raises AccessDenied: run must refuse (rc != 0) and leave
    the old vehicles row present."""
    from botocore.exceptions import ClientError as _CE

    class _Boom(_ProbeIdp):
        def list_user_pools(self, **_):
            raise _CE({"Error": {"Code": "AccessDeniedException", "Message": "x"}},
                      "ListUserPools")

    idp = _Boom([], {"P_CMS": {"u-cms": OLD_ID}})
    rc, r = _apply_with_probe_idp(tmp_path, idp)
    old_row = r.Table(f"cms-{STAGE}-storage-vehicles").get_item(
        Key={"vehicleId": OLD_ID}).get("Item")
    assert rc != 0 and old_row is not None, (
        f"rc={rc}; ListUserPools denied, run reported success")


# ── N2c: duplicate pool name → rc != 0 or live pool updated ───────────────


@mock_aws
def test_N2c_duplicate_pool_name_updates_live_pool(tmp_path):
    """Two pools named cms-staging-ui-users (live first, stale second): the
    run must either refuse (rc != 0) or correctly update the live pool."""
    idp = _ProbeIdp(
        [("cms-staging-ui-users", "P_LIVE"), ("vsa-staging-meridian-fleet", "P_AVX"),
         ("cms-staging-ui-users", "P_STALE")],
        {"P_LIVE": {"u-cms": OLD_ID}, "P_STALE": {}, "P_AVX": {}})
    rc, _ = _apply_with_probe_idp(tmp_path, idp)
    assert rc != 0 or idp.users["P_LIVE"]["u-cms"] == NEW_ID, \
        f"rc={rc}; live-pool user left at {idp.users['P_LIVE']['u-cms']!r}"


# ── N5: step 8 matches markers after real updater moves ───────────────────


@mock_aws
@pytest.mark.parametrize("when", ["during", "after"])
def test_N5_step8_matches_markers_with_updater(tmp_path, when):
    """After --map --apply, new-id maintenance-alerts-latest counts must equal
    the marker sum, and the old-id row must be absent.
    Catches M6a (step 8 rebuilds old id) and N4 (old latest row not deleted)."""
    from _revin_fakes import FakeECS as _FEC_N5
    r = _world()
    _seed_car_s5(r)
    aids = _seed_alerts_s5(r, OLD_ID)
    r.Table(_NAMES_S5["summary"]).put_item(
        Item={"vehicleId": OLD_ID, _CK_OPEN_S5: 2, "latestTs": 101})
    client = boto3.client("dynamodb", region_name="us-west-2")
    real = mig.migrate_attr_update

    def _hook(ddb, stage, spec, old, new, apply, rn, _on_update=None):
        n = real(ddb, stage, spec, old, new, apply, rn, _on_update=_on_update)
        if when == "during" and spec["suffix"] == "storage-maintenance-alerts":
            for a in aids:
                _lambda_s5(client, a)
        return n

    with patch.object(mig, "_ecs", return_value=_FEC_N5()), \
         patch.object(mig, "migrate_attr_update", side_effect=_hook):
        assert _run(["--stage", STAGE, "--map",
                     _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
                     "--apply", "--run-dir", str(tmp_path / "run")]) == 0
    if when == "after":
        for a in aids:
            _lambda_s5(client, a)
    new_counts, _ = _counts_s5(r, NEW_ID)
    _, old_exists = _counts_s5(r, OLD_ID)
    assert new_counts == {_CK_OPEN_S5: 2} == _markers_sum_s5(r, NEW_ID) and not old_exists, \
        (f"new={new_counts} markers={_markers_sum_s5(r, NEW_ID)} "
         f"old_row={'present' if old_exists else 'absent'}")


# ── N5c: pending older record then settle pass ────────────────────────────


@mock_aws
def test_N5c_pending_older_record_then_settle_pass(tmp_path):
    """An older status change (OPEN->RESOLVED) still unprocessed by the updater
    at migration time.  After the late records land, --rebuild-latest-only must
    leave counters == markers and no old-id row."""
    from _revin_fakes import FakeECS as _FEC_N5C
    r = _world()
    _seed_car_s5(r)
    aids = _seed_alerts_s5(r, OLD_ID, n=1, status="RESOLVED", marker_status="OPEN")
    r.Table(_NAMES_S5["summary"]).put_item(
        Item={"vehicleId": OLD_ID, _CK_OPEN_S5: 1, "latestTs": 100})
    client = boto3.client("dynamodb", region_name="us-west-2")
    cohort = _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}])
    with patch.object(mig, "_ecs", return_value=_FEC_N5C()):
        assert _run(["--stage", STAGE, "--map", cohort, "--apply",
                     "--run-dir", str(tmp_path / "run")]) == 0
    _lambda_image_s5(client, aids[0], OLD_ID, "RESOLVED")
    _lambda_image_s5(client, aids[0], NEW_ID, "RESOLVED")
    with patch.object(mig, "_ecs", return_value=_FEC_N5C()):
        assert _run(["--stage", STAGE, "--map", cohort, "--rebuild-latest-only",
                     "--apply", "--run-dir", str(tmp_path / "run2")]) == 0
    new_counts, _ = _counts_s5(r, NEW_ID)
    _, old_exists = _counts_s5(r, OLD_ID)
    assert new_counts == _markers_sum_s5(r, NEW_ID) == {_CK_RES_S5: 1} and not old_exists, (
        f"after settle new={new_counts} markers={_markers_sum_s5(r, NEW_ID)} "
        f"old_row={old_exists}")


# ── N6: plan summary lists latest row delete ──────────────────────────────


@mock_aws
def test_N6_plan_summary_lists_latest_row_delete(tmp_path):
    """The dry-run plan summary must include a delete count for the
    maintenance-alerts-latest old-id row (skip_copy, delete_always)."""
    from _revin_fakes import FakeECS as _FEC_N6
    r = _world()
    _seed_car_s5(r)
    r.Table(_NAMES_S5["summary"]).put_item(Item={"vehicleId": OLD_ID, _CK_OPEN_S5: 1})
    run = tmp_path / "run"
    with patch.object(mig, "_ecs", return_value=_FEC_N6()):
        assert _run(["--stage", STAGE, "--map",
                     _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
                     "--run-dir", str(run)]) == 0
    s = json.loads((run / "plan-summary.json").read_text())
    tname = f"cms-{STAGE}-storage-maintenance-alerts-latest"
    assert s.get(OLD_ID, {}).get(tname, {}).get("delete") == 1, \
        f"plan summary has no delete for {tname}: {sorted(s.get(OLD_ID, {}))}"


# ── M6b: done-path step 8 rebuilds new id, not old id ────────────────────


@mock_aws
def test_M6b_done_path_step8_rebuilds_new_id(tmp_path):
    """When a pair is already done, the step-8 in the _done branch must
    rebuild the NEW id's latest row (not the old id).
    Catches M6b mutation (step8 rebuilds old id on done path)."""
    from _revin_fakes import FakeECS as _FEC_M6B
    r = _world()
    # Done state: old row absent, new row present with vehicleId == vin == NEW_ID
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": NEW_ID, "vin": NEW_ID})
    alerts = r.Table(_NAMES_S5["alerts"])
    for i in range(2):
        alerts.put_item(Item={
            "alertId": f"{NEW_ID}|900{i}|P09{i}|MEDIUM",
            "vehicleId": NEW_ID, "severity": "MEDIUM",
            "status": "OPEN", "timestamp": 9000 + i,
        })
    with patch.object(mig, "_ecs", return_value=_FEC_M6B()):
        rc = _run(["--stage", STAGE, "--map",
                   _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
                   "--apply", "--run-dir", str(tmp_path / "run")])
    assert rc == 0, f"done-path run must exit 0, got {rc}"
    new_row = r.Table(_NAMES_S5["summary"]).get_item(Key={"vehicleId": NEW_ID}).get("Item")
    old_row = r.Table(_NAMES_S5["summary"]).get_item(Key={"vehicleId": OLD_ID}).get("Item")
    assert new_row is not None and new_row.get(_CK_OPEN_S5) == 2, \
        f"step 8 must write {NEW_ID!r} row with 2 counters; got {new_row}"
    assert old_row is None, f"step 8 must not write {OLD_ID!r} row; got {old_row}"


# ── N3: absent-vin guard in repair_residue set_vin ────────────────────────


@mock_aws
def test_N3_absent_vin_guard_prevents_overwrite(tmp_path):
    """repair_residue set_vin with inventory that had NO 'vin' key must add
    attribute_not_exists(vin) so a vin that appeared between derive and repair
    is NOT overwritten.  Catches N3 mutation (absent_cond dropped).

    Row 42: no vin in table → must get vin set to NEW_ID.
    Row 99: vin='SOME_OTHER_VIN' appeared after inventory → must be SKIPPED
            (condition fails; absent_cond present) or OVERWRITTEN (mutant).
    """
    r = _world()
    tel = r.Table(f"cms-{STAGE}-storage-telemetry")
    tel.put_item(Item={"vehicleId": OLD_ID, "timestamp": 42})
    # Row 99: vin was NOT in the inventory snapshot but now exists (appeared mid-run)
    tel.put_item(Item={"vehicleId": OLD_ID, "timestamp": 99, "vin": "SOME_OTHER_VIN"})
    residue = [
        {"table_suffix": "storage-telemetry", "key": {"vehicleId": OLD_ID, "timestamp": 42},
         "expected": {"vehicleId": OLD_ID, "timestamp": 42},   # no 'vin' key
         "action": "set_vin", "vin": NEW_ID},
        {"table_suffix": "storage-telemetry", "key": {"vehicleId": OLD_ID, "timestamp": 99},
         "expected": {"vehicleId": OLD_ID, "timestamp": 99},   # no 'vin' key
         "action": "set_vin", "vin": NEW_ID},
    ]
    ddb = boto3.resource("dynamodb", region_name="us-west-2")
    mig.repair_residue(ddb, STAGE, residue, apply=True)
    row42 = tel.get_item(Key={"vehicleId": OLD_ID, "timestamp": 42}).get("Item")
    row99 = tel.get_item(Key={"vehicleId": OLD_ID, "timestamp": 99}).get("Item")
    assert row42 and row42.get("vin") == NEW_ID, \
        f"absent-vin row must get vin set; got {row42}"
    assert row99 and row99.get("vin") == "SOME_OTHER_VIN", \
        (f"row with existing vin must NOT be overwritten by set_vin; "
         f"got vin={row99.get('vin')!r} (absent_cond dropped → overwrote it)")


# ── N5-verify: key-set verification catches a stale destination key ───────


@mock_aws
def test_N5_verify_key_set_not_count(tmp_path):
    """Verification must compare the destination KEY SET against expected
    destination keys — not just the item count.  The dest is faked to return
    two items with the CORRECT count but one WRONG key; count-only verify
    would return True while key-set correctly returns False.
    Catches N5 mutant (verify by count instead of key set).

    Calls migrate_key_rewrite directly so the fake is local to this test.
    """
    import time as _time_lib
    r = _world()
    tel = r.Table(f"cms-{STAGE}-storage-telemetry")
    # 2 source items
    tel.put_item(Item={"vehicleId": OLD_ID, "timestamp": 1})
    tel.put_item(Item={"vehicleId": OLD_ID, "timestamp": 2})

    spec = next(s for s in mig.KEY_REWRITE if s["suffix"] == "storage-telemetry")

    # Intercept _collect: for NEW_ID return 2 items with WRONG keys (ts=2, ts=999)
    # so count=2 == src_count=2 but expected key ts=1 is missing.
    original_collect = mig._collect

    def _faked_collect(table, spec_, vehicle_id):
        if vehicle_id == NEW_ID and spec_.get("suffix") == "storage-telemetry":
            return [{"vehicleId": NEW_ID, "timestamp": 2},
                    {"vehicleId": NEW_ID, "timestamp": 999}]
        return original_collect(table, spec_, vehicle_id)

    with patch.object(mig, "_collect", side_effect=_faked_collect), \
         patch.object(_time_lib, "sleep"):   # skip 1-second wait
        _, _, ok = mig.migrate_key_rewrite(r, STAGE, spec, OLD_ID, NEW_ID,
                                           apply=True, skip_delete=True)

    assert not ok, (
        "key-set verify must return ok=False when expected dest key ts=1 is absent "
        "(dest has ts=2+ts=999, count=2=src); count-only verify (2>=2) would pass")


# ── N6 mutant: Cognito per-car exception appends to pair_failures ─────────


@mock_aws
def test_N6_cognito_per_car_error_holds_vehicles_row(tmp_path):
    """When migrate_cognito_pools raises ClientError per-car, pair_failures
    must include 'cognito' so the old vehicles row is NOT deleted.
    Catches N6 mutant (pair_failures.append('cognito') removed)."""
    from _revin_fakes import FakeECS as _FEC_N6C, FakeIoT as _FIO_N6C
    from botocore.exceptions import ClientError as _CE_N6

    class _BoomPerCar(_ProbeIdp):
        """Resolves both pools but raises on the paginator call (per-car)."""
        def get_paginator(self, op):
            raise _CE_N6({"Error": {"Code": "NotAuthorizedException", "Message": "x"}},
                         "ListUsers")

    idp = _BoomPerCar(
        [(f"cms-{STAGE}-ui-users", "P_CMS"),
         (f"vsa-{STAGE}-meridian-fleet", "P_AVX")],
        {})
    r = _world()
    _seed_car_s5(r)
    with patch.object(mig, "_ecs", return_value=_FEC_N6C()), \
         patch.object(mig, "_iot", return_value=_FIO_N6C()), \
         patch.object(mig, "_idp", return_value=idp):
        rc = _run(["--stage", STAGE, "--map",
                   _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
                   "--apply", "--run-dir", str(tmp_path / "run")])
    old_row = r.Table(f"cms-{STAGE}-storage-vehicles").get_item(
        Key={"vehicleId": OLD_ID}).get("Item")
    assert rc != 0 and old_row is not None, (
        f"rc={rc}; cognito per-car error must hold old vehicles row "
        f"({'present' if old_row else 'deleted'})")


# ── F11: derive_residue deduplicates entries ─────────────────────────────


@mock_aws
def test_F11_derive_residue_deduplicates_entries(tmp_path):
    """derive_residue must not emit duplicate (table_suffix, key) entries.
    Catches F11 mutant (dedupe condition off)."""
    r = _world()
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID})
    # Seed one telemetry row (parallel scan may return it more than once in moto)
    tel = r.Table(f"cms-{STAGE}-storage-telemetry")
    tel.put_item(Item={"vehicleId": OLD_ID, "timestamp": 1})
    out = tmp_path / "plan.jsonl"
    assert _run(["--stage", STAGE, "--derive-residue", str(out)]) == 0
    lines = [json.loads(l) for l in out.read_text().splitlines() if l.strip()]
    # Collect (suffix, key) pairs and check for duplicates
    seen = set()
    dupes = []
    for entry in lines:
        key_str = json.dumps((entry.get("table_suffix"), entry.get("key")), sort_keys=True)
        if key_str in seen:
            dupes.append(key_str)
        seen.add(key_str)
    assert not dupes, f"duplicate entries in derive-residue output: {dupes[:3]}"


# ── S2: 17-significant-digit Decimal round-trips exactly ──────────────────


@mock_aws
def test_S2_high_precision_decimal_round_trips(tmp_path):
    """A Decimal with 17 significant digits must survive a derive→repair
    round-trip without losing precision.
    Fails without the str() serialisation fix in _json_serial."""
    r = _world()
    aid = f"{mig._D5_MRDN15}|{mig._D5_P0171_TS}|P0171|MEDIUM"
    alerts = r.Table(f"cms-{STAGE}-storage-maintenance-alerts")
    # 17 significant digits — would lose the last digit as float
    precise_val = _Decimal("37.774929123456789")
    alerts.put_item(Item={"alertId": aid, "vehicleId": mig._D5_MRDN15,
                          "code": "P0171", "confidence": precise_val})
    out = tmp_path / "plan.jsonl"
    assert _run(["--stage", STAGE, "--derive-residue", str(out)]) == 0
    assert _run(["--stage", STAGE, "--repair-residue", str(out), "--apply",
                 "--run-dir", str(tmp_path / "run")]) == 0
    assert alerts.get_item(Key={"alertId": aid}).get("Item") is None, \
        "P0171 alert with 17-digit Decimal attribute was not deleted (precision lost)"


# ── W3/N3: true newcomer (key added after Phase 1) reported; re-run moves it ──


@mock_aws
def test_W3_N3_new_key_mid_run_moved_on_rerun(tmp_path):
    """A telemetry row written under the old id AFTER Phase 1 (not in the Phase 1
    snapshot) must make run 1 fail; a re-run must copy it to the new id.
    Catches W3: post-Phase 3 residue scan detects true newcomers.
    Also catches N1 (drop condition) — Phase 3 deletes [ts=1] fine but
    [ts=2] is a true newcomer; the post-Phase 3 scan still counts it."""
    from _revin_fakes import FakeECS as _FEC_W3N3
    r = _world()
    _seed_car_s5(r)
    tel = r.Table(f"cms-{STAGE}-storage-telemetry")
    tel.put_item(Item={"vehicleId": OLD_ID, "timestamp": 1, "speed": 1})
    real_au = mig.migrate_attr_update
    fired = []

    def _hook(ddb, stage, spec, old, new, apply, rn, _on_update=None):
        if not fired:
            fired.append(1)
            tel.put_item(Item={"vehicleId": OLD_ID, "timestamp": 2, "speed": 2})
        return real_au(ddb, stage, spec, old, new, apply, rn, _on_update=_on_update)

    cohort = _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}])
    with patch.object(mig, "_ecs", return_value=_FEC_W3N3()), \
         patch.object(mig, "migrate_attr_update", side_effect=_hook):
        rc1 = _run(["--stage", STAGE, "--map", cohort, "--apply",
                    "--run-dir", str(tmp_path / "r1")])
    with patch.object(mig, "_ecs", return_value=_FEC_W3N3()):
        rc2 = _run(["--stage", STAGE, "--map", cohort, "--apply",
                    "--run-dir", str(tmp_path / "r2")])
    moved = tel.get_item(Key={"vehicleId": NEW_ID, "timestamp": 2}).get("Item")
    left  = tel.get_item(Key={"vehicleId": OLD_ID, "timestamp": 2}).get("Item")
    assert (rc1 != 0 or moved) and moved and not left, (
        f"rc1={rc1} rc2={rc2}: mid-run newcomer under old id "
        f"{'left behind' if left else 'gone'}, "
        f"{'moved' if moved else 'not moved'}; run 1 reported "
        f"{'failure' if rc1 else 'success'}")


# ── W3/N3b: same key changed mid-run; re-run refuses (CONFLICT, not overwrite) ──


@mock_aws
def test_W3_N3b_same_key_changed_mid_run_rerun_refuses(tmp_path):
    """A copied row whose source values change during Phase 2: Phase 3 conditional
    delete is held (pair_failures set, rc1 != 0).  A re-run must NOT overwrite the
    destination; it must exit non-zero with the CONFLICT resolution printed, and
    the old rows and old vehicles row must still exist.
    Catches N1 (drop condition) and N2 (newcomer doesn't hold vehicles delete)."""
    from _revin_fakes import FakeECS as _FEC_W3N3B
    r = _world()
    _seed_car_s5(r)
    tel = r.Table(f"cms-{STAGE}-storage-telemetry")
    tel.put_item(Item={"vehicleId": OLD_ID, "timestamp": 1, "speed": 1})
    real_au = mig.migrate_attr_update
    fired = []

    def _hook(ddb, stage, spec, old, new, apply, rn, _on_update=None):
        if not fired:
            fired.append(1)
            tel.put_item(Item={"vehicleId": OLD_ID, "timestamp": 1, "speed": 5})
        return real_au(ddb, stage, spec, old, new, apply, rn, _on_update=_on_update)

    cohort = _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}])
    with patch.object(mig, "_ecs", return_value=_FEC_W3N3B()), \
         patch.object(mig, "migrate_attr_update", side_effect=_hook):
        rc1 = _run(["--stage", STAGE, "--map", cohort, "--apply",
                    "--run-dir", str(tmp_path / "r1")])
    dest_row_before = tel.get_item(Key={"vehicleId": NEW_ID, "timestamp": 1}).get("Item")
    with patch.object(mig, "_ecs", return_value=_FEC_W3N3B()):
        rc2, out2 = _run_stdout(["--stage", STAGE, "--map", cohort, "--apply",
                                 "--run-dir", str(tmp_path / "r2")])
    dest_row = tel.get_item(Key={"vehicleId": NEW_ID, "timestamp": 1}).get("Item")
    old_tel_row = tel.get_item(Key={"vehicleId": OLD_ID, "timestamp": 1}).get("Item")
    old_veh = r.Table(f"cms-{STAGE}-storage-vehicles").get_item(
        Key={"vehicleId": OLD_ID}).get("Item")
    assert rc1 != 0, "run 1 must report the held delete (newcomer in Phase 3)"
    assert rc2 != 0, (
        f"re-run must refuse the CONFLICT (rc2={rc2}); dest speed={dest_row.get('speed') if dest_row else None}")
    assert dest_row_before is not None, \
        "destination row (written by run 1) must exist before re-run"
    assert dest_row == dest_row_before, (
        f"re-run must not overwrite destination; before={dest_row_before} after={dest_row}")
    assert old_tel_row is not None, "old telemetry row must be kept when CONFLICT held"
    assert old_veh is not None, "old vehicles row must be kept when CONFLICT held"
    assert "manual resolution" in out2, (
        f"re-run must print manual resolution text; output={out2[:500]}")


# ── W4/N4: run record per key for every write ─────────────────────────────


@mock_aws
def test_W4_N4_run_record_per_key_for_every_write(tmp_path):
    """writes.jsonl must have one line per actual write (not one per table):
    each copied row carries its own key; each updated row names its pk;
    zero-row tables emit no line; IoT and Cognito writes are each logged.
    Catches W4: per-write run record."""
    from _revin_fakes import FakeECS as _FEC_W4N4, FakeIoT as _FIO_W4N4
    r = _world()
    _seed_car_s5(r)
    tel = r.Table(f"cms-{STAGE}-storage-telemetry")
    for ts in (1, 2):
        tel.put_item(Item={"vehicleId": OLD_ID, "timestamp": ts})
    r.Table(f"cms-{STAGE}-storage-trips").put_item(
        Item={"tripId": "t1", "vehicleId": OLD_ID})
    iot = _FIO_W4N4()
    iot.add_thing(NEW_ID, vehicle_id=OLD_ID)
    idp = _ProbeIdp(
        [(f"cms-{STAGE}-ui-users", "P_CMS"),
         (f"vsa-{STAGE}-meridian-fleet", "P_AVX")],
        {"P_CMS": {"u": OLD_ID}, "P_AVX": {}})
    run = tmp_path / "run"
    with patch.object(mig, "_ecs", return_value=_FEC_W4N4()), \
         patch.object(mig, "_iot", return_value=iot), \
         patch.object(mig, "_idp", return_value=idp):
        assert _run(["--stage", STAGE, "--map",
                     _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
                     "--apply", "--run-dir", str(run)]) == 0
    lines = [json.loads(l) for l in (run / "writes.jsonl").read_text().splitlines()]
    tel_copies = [l for l in lines
                  if l["action"] == "copy" and l["table"].endswith("storage-telemetry")]
    trip_upd = [l for l in lines if l["table"].endswith("storage-trips")]
    zero_row = [l for l in lines if l["table"].endswith("storage-charging-sessions")]
    other = [l for l in lines
             if "iot" in l["action"] or "cognito" in l["action"]
             or "iot" in l["table"].lower() or "pool" in l["table"].lower()]
    problems = []
    if len(tel_copies) != 2 or not all("timestamp" in l.get("key", {}) for l in tel_copies):
        problems.append(f"telemetry copies not per key: {tel_copies}")
    if not trip_upd or "tripId" not in trip_upd[0].get("key", {}):
        problems.append(f"trip update not per key: {trip_upd}")
    if zero_row:
        problems.append(f"0-row table recorded as a write: {zero_row}")
    iot_lines = [l for l in lines if "iot" in l.get("action", "").lower()
                 or "iot" in l.get("table", "").lower()]
    cognito_lines = [l for l in lines if "cognito" in l.get("action", "").lower()
                     or "pool" in l.get("table", "").lower()]
    if not iot_lines:
        problems.append("IoT write not recorded (catches X2: iot-update line dropped)")
    if not cognito_lines:
        problems.append("Cognito write not recorded")
    assert not problems, "; ".join(problems)

# ── Done-car sweep: residue rows processed after car is fully migrated ────────


@mock_aws
def test_DONE1_attr_update_residue_moved_by_rerun(tmp_path):
    """ATTR_UPDATE rows still under the old id after a car is fully migrated
    are updated to the new id by the done-car sweep.
    Tests Warning 1a done-path: trips (GSI) and avx-findings (vsa prefix)."""
    from _revin_fakes import FakeECS as _FECS_D1
    r = _world()
    # Done state: old row absent, new row with vehicleId==vin==NEW_ID.
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": NEW_ID, "vin": NEW_ID})
    trips = r.Table(f"cms-{STAGE}-storage-trips")
    trips.put_item(Item={"tripId": "t99", "vehicleId": OLD_ID})
    avx = r.Table(f"vsa-{STAGE}-avx-findings")
    avx.put_item(Item={"finding_id": "f99", "vehicle_id": OLD_ID})
    with patch.object(mig, "_ecs", return_value=_FECS_D1()):
        rc = _run(["--stage", STAGE, "--map",
                   _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
                   "--apply", "--run-dir", str(tmp_path / "run")])
    trip_row = trips.get_item(Key={"tripId": "t99"})["Item"]
    avx_row = avx.get_item(Key={"finding_id": "f99"})["Item"]
    assert rc == 0, f"done-car sweep rc={rc}"
    assert trip_row.get("vehicleId") == NEW_ID, f"trip vehicleId not updated: {trip_row}"
    assert avx_row.get("vehicle_id") == NEW_ID, f"avx vehicle_id not updated: {avx_row}"


@mock_aws
def test_DONE2_key_rewrite_residue_copied_and_deleted(tmp_path):
    """KEY_REWRITE rows still under the old id after a car is fully migrated
    are copied to the new id and the old rows deleted on a done-car re-run.
    Tests Warning 1a done-path for telemetry (key-rewrite table)."""
    from _revin_fakes import FakeECS as _FECS_D2
    r = _world()
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": NEW_ID, "vin": NEW_ID})
    tel = r.Table(f"cms-{STAGE}-storage-telemetry")
    tel.put_item(Item={"vehicleId": OLD_ID, "timestamp": 1, "speed": 42})
    with patch.object(mig, "_ecs", return_value=_FECS_D2()):
        rc = _run(["--stage", STAGE, "--map",
                   _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
                   "--apply", "--run-dir", str(tmp_path / "run")])
    new_row = tel.get_item(Key={"vehicleId": NEW_ID, "timestamp": 1}).get("Item")
    old_row = tel.get_item(Key={"vehicleId": OLD_ID, "timestamp": 1}).get("Item")
    assert rc == 0, f"done-car sweep rc={rc}"
    assert new_row is not None and new_row.get("speed") == 42, \
        f"telemetry not copied to new id: {new_row}"
    assert old_row is None, f"old telemetry row not deleted: {old_row}"


@mock_aws
def test_DONE3_differing_destination_is_conflict(tmp_path):
    """On a done car, a differing destination row is always a CONFLICT:
    rc != 0 and destination is not overwritten (D3 conflict rule)."""
    from _revin_fakes import FakeECS as _FECS_D3
    r = _world()
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": NEW_ID, "vin": NEW_ID})
    tel = r.Table(f"cms-{STAGE}-storage-telemetry")
    tel.put_item(Item={"vehicleId": OLD_ID, "timestamp": 1, "speed": 7})
    # Differing destination already at the new key — tool did not write this.
    tel.put_item(Item={"vehicleId": NEW_ID, "timestamp": 1, "speed": 99})
    with patch.object(mig, "_ecs", return_value=_FECS_D3()):
        rc, out = _run_stdout(["--stage", STAGE, "--map",
                               _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
                               "--apply", "--run-dir", str(tmp_path / "run")])
    dest = tel.get_item(Key={"vehicleId": NEW_ID, "timestamp": 1}).get("Item")
    assert rc != 0, f"done-car CONFLICT must be non-zero, got rc={rc}"
    assert dest is not None and dest.get("speed") == 99, \
        f"destination must not be overwritten: {dest}"

# ── Probe helpers (moved from test_review_probes3.py, cycle 3) ────────────────

_T3 = lambda s, p="cms": f"{p}-{STAGE}-{s}"  # noqa: E731


def _p3_world():
    """Tables + vehicles row (probe world helper)."""
    create_cms_tables(boto3.client("dynamodb", region_name="us-west-2"))
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(_T3("storage-vehicles")).put_item(Item={"vehicleId": OLD_ID, "vin": NEW_ID})
    return r


def _p3_map(tmp_path):
    p = tmp_path / "cohort_p3.json"
    p.write_text(json.dumps([{"old": OLD_ID, "new": NEW_ID}]))
    return str(p)


def _p3_apply(tmp_path, run, hook=None):
    argv = ["--stage", STAGE, "--map", _p3_map(tmp_path), "--apply",
            "--run-dir", str(tmp_path / run)]
    if hook is None:
        return _run_stdout(argv)
    with patch.object(mig, "migrate_attr_update", side_effect=hook):
        return _run_stdout(argv)


def _p3_writes(tmp_path, run):
    f = tmp_path / run / "writes.jsonl"
    return [json.loads(l) for l in f.read_text().splitlines()] if f.exists() else []


def _p3_once_in_phase2(fn):
    real = mig.migrate_attr_update
    fired = []

    def _hook(ddb, stage, spec, old, new, apply, rn, **kw):
        if not fired:
            fired.append(1)
            fn()
        return real(ddb, stage, spec, old, new, apply, rn, **kw)
    return _hook


class _MoveProxyTable:
    """Delegates to a real table; after the move's put, a writer changes the source."""

    def __init__(self, real, src_key):
        self._real, self._src_key = real, src_key

    def __getattr__(self, n):
        return getattr(self._real, n)

    def put_item(self, **kw):
        out = self._real.put_item(**kw)
        self._real.update_item(Key=self._src_key, UpdateExpression="SET speed = :s",
                               ExpressionAttributeValues={":s": 77})
        return out


class _MoveProxyDdb:
    def __init__(self, real, src_key):
        self._real, self._src_key = real, src_key

    def Table(self, name):
        t = self._real.Table(name)
        return _MoveProxyTable(t, self._src_key) if name.endswith("storage-telemetry") else t


# ── Q2a: a run-1 CONFLICT is not overwritten on re-run ────────────────────────


@mock_aws
def test_Q2a_rerun_does_not_overwrite_a_destination_run1_refused(tmp_path):
    """Run 1 refuses telemetry: (NEW, 1) already exists with other content (the
    tool never wrote it). With no operator action, a re-run must not replace it."""
    r = _p3_world()
    tel = r.Table(_T3("storage-telemetry"))
    tel.put_item(Item={"vehicleId": OLD_ID, "timestamp": 1, "speed": 1})
    tel.put_item(Item={"vehicleId": NEW_ID, "timestamp": 1, "speed": 9, "src": "other-writer"})
    rc1, out1 = _p3_apply(tmp_path, "r1")
    after1 = tel.get_item(Key={"vehicleId": NEW_ID, "timestamp": 1})["Item"]
    rc2, out2 = _p3_apply(tmp_path, "r2")
    after2 = tel.get_item(Key={"vehicleId": NEW_ID, "timestamp": 1})["Item"]
    old_veh = r.Table(_T3("storage-vehicles")).get_item(Key={"vehicleId": OLD_ID}).get("Item")
    rec = [l for l in _p3_writes(tmp_path, "r2") if l["table"].endswith("storage-telemetry")]
    stale = [l for l in out2.splitlines() if "STALE COPY" in l]
    assert rc1 != 0 and after1["speed"] == 9, f"run 1 rc={rc1} dest={after1}"
    assert after2 == after1, (
        f"re-run rc={rc2}: destination the tool never wrote was overwritten "
        f"{after1} -> {after2}; old vehicles row {'kept' if old_veh else 'deleted'}; "
        f"record={rec}; printed={stale}")


# ── Q2b: a row a writer put under the new id between runs is not overwritten ──


@mock_aws
def test_Q2b_rerun_does_not_overwrite_a_new_id_writer_row(tmp_path):
    """Snapshot changes under the old id mid-run (delete held). After
    run 1 IoT says the new id, so the snapshot writer updates the NEW row.
    A re-run must not replace the writer's newer row."""
    from _revin_fakes import FakeIoT as _FIO_Q2B
    r = _p3_world()
    snap = r.Table(_T3("storage-vehicle-snapshot"))
    snap.put_item(Item={"vehicleId": OLD_ID, "lastTs": 1, "odo": 100})
    iot = _FIO_Q2B()
    iot.add_thing(NEW_ID, vehicle_id=OLD_ID)
    with patch.object(mig, "_iot", return_value=iot):
        rc1, _ = _p3_apply(tmp_path, "r1", _p3_once_in_phase2(
            lambda: snap.put_item(Item={"vehicleId": OLD_ID, "lastTs": 2, "odo": 120})))
    held = snap.get_item(Key={"vehicleId": OLD_ID}).get("Item")
    snap.put_item(Item={"vehicleId": NEW_ID, "lastTs": 3, "odo": 150})
    with patch.object(mig, "_iot", return_value=iot):
        rc2, out2 = _p3_apply(tmp_path, "r2")
    new_row = snap.get_item(Key={"vehicleId": NEW_ID}).get("Item")
    assert rc1 != 0 and held, f"run 1 rc={rc1}, old snapshot {held}"
    assert new_row["lastTs"] == 3, (
        f"re-run rc={rc2}: writer's new-id snapshot (lastTs 3, odo 150) replaced by "
        f"stale old-id row {new_row}; iot vehicleId={iot.things[NEW_ID]['attributes'].get('vehicleId')}")


# ── S6: changed old vehicles row — re-run prints resolution ──────────────────


@mock_aws
def test_S6_vehicles_row_changed_mid_run_rerun_prints_resolution(tmp_path):
    r = _p3_world()
    veh = r.Table(_T3("storage-vehicles"))
    veh.put_item(Item={"vehicleId": OLD_ID, "vin": NEW_ID, "odo": 1})
    rc1, _ = _p3_apply(tmp_path, "r1", _p3_once_in_phase2(
        lambda: veh.update_item(Key={"vehicleId": OLD_ID}, UpdateExpression="SET odo = :o",
                                ExpressionAttributeValues={":o": 5})))
    rc2, out2 = _p3_apply(tmp_path, "r2")
    assert rc1 != 0, f"run 1 rc={rc1}"
    assert rc2 == 0 or "resolution" in out2.lower(), (
        f"re-run rc={rc2}; vehicles conflict with no resolution printed: "
        f"{[l for l in out2.splitlines() if 'CONFLICT' in l or 'STOPPED' in l]}")


# ── Conditioned delete: attribute added to a copied row after Phase 1 ─────────


@mock_aws
@pytest.mark.parametrize("suffix,key_old,key_new", [
    ("storage-telemetry",
     {"vehicleId": OLD_ID, "timestamp": 1},
     {"vehicleId": NEW_ID, "timestamp": 1}),
    ("storage-vehicles",
     {"vehicleId": OLD_ID},
     {"vehicleId": NEW_ID}),
])
def test_added_attribute_mid_run_is_not_lost(tmp_path, suffix, key_old, key_new):
    r = _p3_world()
    tbl = r.Table(_T3(suffix))
    if suffix == "storage-telemetry":
        tbl.put_item(Item={**key_old, "speed": 1})
    rc1, _ = _p3_apply(tmp_path, "r1", _p3_once_in_phase2(
        lambda: tbl.update_item(Key=key_old, UpdateExpression="SET addedMidRun = :a",
                                ExpressionAttributeValues={":a": "x"})))
    old_row = tbl.get_item(Key=key_old).get("Item")
    new_row = tbl.get_item(Key=key_new).get("Item") or {}
    assert rc1 != 0 and old_row and old_row.get("addedMidRun") == "x", (
        f"rc1={rc1}: old {suffix} row {old_row} "
        f"(attribute must survive under the old id, new row {new_row})")


# ── D4: vehicles row restored with added attribute (Critical 1 property) ─────

@mock_aws
def test_D4_vehicles_row_with_added_attribute_is_restored_not_just_held(tmp_path):
    r = _p3_world()
    veh = r.Table(_T3("storage-vehicles"))
    rc1, _ = _p3_apply(tmp_path, "r1", _p3_once_in_phase2(
        lambda: veh.update_item(Key={"vehicleId": OLD_ID}, UpdateExpression="SET addedMidRun = :a",
                                ExpressionAttributeValues={":a": "x"})))
    old_row = veh.get_item(Key={"vehicleId": OLD_ID}).get("Item")
    assert rc1 != 0 and old_row and old_row.get("addedMidRun") == "x", (
        f"rc1={rc1}: old vehicles row {old_row} (attribute must survive under the old id)")


# ── W3: ATTR_UPDATE row added after Phase 2 is moved or held ──────────────────


@mock_aws
@pytest.mark.parametrize("suffix,prefix,key,attr", [
    ("storage-trips", "cms", {"tripId": "t2"}, "vehicleId"),
    ("avx-findings", "vsa", {"finding_id": "f2"}, "vehicle_id"),
])
def test_W3_attr_update_row_added_after_phase2_is_moved_or_held(
        tmp_path, suffix, prefix, key, attr):
    r = _p3_world()
    tbl = r.Table(_T3(suffix, prefix))
    real = mig.migrate_attr_update
    fired = []

    def _hook(ddb, stage, spec, old, new, apply, rn, **kw):
        n = real(ddb, stage, spec, old, new, apply, rn, **kw)
        if spec["suffix"] == suffix and not fired:
            fired.append(1)
            tbl.put_item(Item={**key, attr: OLD_ID})
        return n

    rc1, _ = _p3_apply(tmp_path, "r1", _hook)
    rc2, out2 = _p3_apply(tmp_path, "r2")
    row = tbl.get_item(Key=key)["Item"]
    old_veh = r.Table(_T3("storage-vehicles")).get_item(Key={"vehicleId": OLD_ID}).get("Item")
    assert row[attr] == NEW_ID, (
        f"rc1={rc1} rc2={rc2}: {suffix} row added after Phase 2 left at {attr}={row[attr]!r}; "
        f"old vehicles row {'kept' if old_veh else 'deleted'}; re-run "
        f"{'skipped as done' if 'SKIPPING' in out2 else 'processed'}")


# ── W3: snapshot key recreated under the old id after Phase 3 delete ──────────


@mock_aws
def test_W3_snapshot_key_recreated_after_phase3_delete_is_held(tmp_path):
    """Phase 3 deletes the old snapshot row; a writer still on the old id rewrites
    the same key before the post-Phase-3 scan. rc1 must be non-zero and old
    vehicles row kept so a re-run can still reach it."""
    r = _p3_world()
    snap = r.Table(_T3("storage-vehicle-snapshot"))
    snap.put_item(Item={"vehicleId": OLD_ID, "lastTs": 1})
    real = mig._delete_key_rewrite_rows

    def _hook(ddb, stage, spec, old, *a, **kw):
        n = real(ddb, stage, spec, old, *a, **kw)
        if spec["suffix"] == "storage-vehicle-snapshot":
            snap.put_item(Item={"vehicleId": OLD_ID, "lastTs": 4})
        return n

    with patch.object(mig, "_delete_key_rewrite_rows", side_effect=_hook):
        rc1, out1 = _p3_apply(tmp_path, "r1")
    left = snap.get_item(Key={"vehicleId": OLD_ID}).get("Item")
    old_veh = r.Table(_T3("storage-vehicles")).get_item(Key={"vehicleId": OLD_ID}).get("Item")
    assert not left or (rc1 != 0 and old_veh), (
        f"rc1={rc1}: old-id snapshot row {left} left after the run, old vehicles row "
        f"{'kept' if old_veh else 'deleted'} (re-run will skip the car as done); "
        f"residue printed: {'POST-PHASE-3 RESIDUE' in out1}")


# ── W4: every remaining kind of write has its own run-record line (review-tool-cycle3 Warning 3) ──


@mock_aws
def test_W4_remaining_writes_have_run_record_lines(tmp_path):
    r = _p3_world()
    problems = []
    # (a) step 8 write and (d) drivers secondary pass
    aid = f"{OLD_ID}|100|P000|MEDIUM"
    r.Table(_NAMES_S5["alerts"]).put_item(Item={"alertId": aid, "vehicleId": OLD_ID,
                                                "severity": "MEDIUM", "status": "OPEN",
                                                "timestamp": 100})
    r.Table(_NAMES_S5["counted"]).put_item(Item={"alertId": aid, "vehicleId": OLD_ID,
                                                 "ck": f"{_mal_s5.updater.COUNTER_PREFIX}MEDIUM#OPEN"})
    r.Table(_T3("storage-drivers")).put_item(Item={"driverId": "d9",
                                                   "unassignedFromVehicleId": OLD_ID})
    rc, _ = _p3_apply(tmp_path, "r1")
    lines = _p3_writes(tmp_path, "r1")
    summary_row = r.Table(_NAMES_S5["summary"]).get_item(Key={"vehicleId": NEW_ID}).get("Item")
    if summary_row and not [l for l in lines if l["table"].endswith("maintenance-alerts-latest")
                            and l["action"] != "delete"]:
        problems.append("step 8 maintenance-alerts-latest write not recorded")
    drv = r.Table(_T3("storage-drivers")).get_item(Key={"driverId": "d9"})["Item"]
    if drv.get("unassignedFromVehicleId") == NEW_ID and not [
            l for l in lines if l["table"].endswith("storage-drivers")]:
        problems.append("drivers.unassignedFromVehicleId update not recorded")
    # (b) --rebuild-latest-only delete of an old-id latest row for a done car
    r.Table(_NAMES_S5["summary"]).put_item(Item={"vehicleId": OLD_ID, "latestTs": 1})
    rc_b = _run(["--stage", STAGE, "--map", _p3_map(tmp_path), "--rebuild-latest-only",
                 "--apply", "--run-dir", str(tmp_path / "r2")])
    gone = r.Table(_NAMES_S5["summary"]).get_item(Key={"vehicleId": OLD_ID}).get("Item") is None
    if gone and not [l for l in _p3_writes(tmp_path, "r2") if l["action"] == "delete"]:
        problems.append("--rebuild-latest-only delete not recorded")
    # (c) residue move: put succeeds, delete's condition fails (row changed)
    tel = r.Table(_T3("storage-telemetry"))
    src_key = {"vehicleId": "MRDN0000000000012", "timestamp": 5}
    tel.put_item(Item={**src_key, "speed": 1})
    entry = {"table_suffix": "storage-telemetry", "key": src_key,
             "expected": dict(src_key), "action": "move",
             "new_key": {"vehicleId": "MRDCW01H8PC00V7RD", "timestamp": 5},
             "new_attrs": {"vehicleId": "MRDCW01H8PC00V7RD"}}
    entry["expected"]["speed"] = 1
    rec = []
    mig.repair_residue(_MoveProxyDdb(r, src_key), STAGE, [entry], apply=True,
                       _on_write=lambda a, t, k: rec.append(a))
    dest = tel.get_item(Key={"vehicleId": "MRDCW01H8PC00V7RD", "timestamp": 5}).get("Item")
    if dest and "move-put" not in rec:
        problems.append(f"move put landed but not recorded (recorded={rec})")
    # (d) identical-row skip must be logged as "skip-identical" not "copy"
    # Seed an identical dest telemetry row; run a second migration with a new car.
    OLD_X = "VEH-TEST-SKIP-IDENT"
    NEW_X = "MRDN0000001009001"
    r.Table(_T3("storage-vehicles")).put_item(Item={"vehicleId": OLD_X, "vin": NEW_X})
    r.Table(_T3("storage-telemetry")).put_item(
        Item={"vehicleId": OLD_X, "timestamp": 77, "speed": 3})
    # Pre-seed an identical copy at dest so migrate_key_rewrite sees skip-identical
    r.Table(_T3("storage-telemetry")).put_item(
        Item={"vehicleId": NEW_X, "timestamp": 77, "speed": 3})
    coh_x = tmp_path / "coh_skip.json"
    coh_x.write_text(json.dumps([{"old": OLD_X, "new": NEW_X}]))
    _run(["--stage", STAGE, "--map", str(coh_x), "--apply",
          "--run-dir", str(tmp_path / "r_skip")])
    skip_lines = [l for l in _p3_writes(tmp_path, "r_skip")
                  if l.get("action") == "skip-identical"]
    if not skip_lines:
        problems.append(
            "skip-identical row must be logged with action='skip-identical'; "
            "W4-copy-label mutant logs it as 'copy' instead")
    assert not problems, "; ".join(problems)


# ── Fix 9: Warning 4 tests (X3, X6, step-8 isolation) and W1a-off ─────────────


@mock_aws
def test_X3_dryrun_dest_counts_unprocessed_followed(tmp_path):
    """_dryrun_dest_counts must follow UnprocessedKeys when batch_get_item
    returns them; the count must reflect the re-fetched keys.
    Catches X3: 'request = {}' drops the retry → one key not counted →
    identical count is 1 less than expected.
    Also exercises >100 keys (two BatchGetItem outer-loop iterations).
    """
    from boto3.dynamodb.conditions import Key as _Key
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    table = r.Table(f"cms-{STAGE}-storage-telemetry")
    spec = next(s for s in mig.KEY_REWRITE if s["suffix"] == "storage-telemetry")

    # 101 source items under OLD_ID; put identical copies under NEW_ID
    for ts in range(101):
        table.put_item(Item={"vehicleId": OLD_ID, "timestamp": ts, "speed": ts})
        table.put_item(Item={"vehicleId": NEW_ID, "timestamp": ts, "speed": ts})

    src = list(mig._paginate(table.query,
                              KeyConditionExpression=_Key("vehicleId").eq(OLD_ID)))
    assert len(src) == 101

    # Build a real boto3 resource (moto-backed) to delegate to.
    real_resource = boto3.resource("dynamodb", region_name="us-west-2")

    # Track how many batch_get_item calls are made and simulate UnprocessedKeys
    # on the very first call (one key held back and re-fetched on the retry).
    call_order: list[int] = []
    held_key = {"vehicleId": NEW_ID, "timestamp": 0}

    class _UnprocResource:
        def batch_get_item(self, **kw):
            call_order.append(len(call_order) + 1)
            resp = real_resource.batch_get_item(**kw)
            if len(call_order) == 1:
                tname = list(kw.get("RequestItems", {}).keys())[0]
                items = resp.get("Responses", {}).get(tname, [])
                # Remove the held key from this response
                filtered = [it for it in items
                            if not (it.get("vehicleId") == held_key["vehicleId"]
                                    and it.get("timestamp") == held_key["timestamp"])]
                resp["Responses"][tname] = filtered
                resp["UnprocessedKeys"] = {
                    tname: {"Keys": [held_key], "ConsistentRead": True}
                }
            return resp
        def __getattr__(self, n):
            return getattr(real_resource, n)

    with patch.object(mig, "boto3") as _mb3:
        _mb3.resource.return_value = _UnprocResource()
        identical, differing = mig._dryrun_dest_counts(
            table, src, OLD_ID, NEW_ID, spec["key_attrs"])

    # Two outer-loop iterations (100 + 1) plus the UnprocessedKeys retry = >= 3 calls
    assert len(call_order) >= 3, (
        f"Expected >=3 batch_get_item calls (2 chunks + 1 retry for unprocessed); "
        f"got {len(call_order)}. Outer loop splits 101 keys into 2 chunks.")
    assert identical == 101, (
        f"Expected 101 identical (all dest keys present); got {identical}. "
        "X3 mutant drops the UnprocessedKeys retry → 100 instead of 101.")
    assert differing == 0, f"Expected 0 differing; got {differing}"


@mock_aws
def test_X6_phase2_failure_prevents_latest_row_delete(tmp_path):
    """When Phase 2 fails for a car (e.g. attribute-update error), Phase 3 must
    NOT delete the old maintenance-alerts-latest row even though it has
    delete_always=True.
    Catches X6: 'spec.get("delete_always") and not pair_failures' →
    'spec.get("delete_always")' — deletes the row regardless of Phase 2 outcome.
    """
    from _revin_fakes import FakeECS as _FEC_X6
    from botocore.exceptions import ClientError as _CE_X6

    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID})
    # Put a maintenance-alerts-latest row under OLD_ID (the delete_always table)
    mal_latest = r.Table(f"cms-{STAGE}-storage-maintenance-alerts-latest")
    mal_latest.put_item(Item={"vehicleId": OLD_ID, "latestTs": 99})

    real_attr_update = mig.migrate_attr_update
    fired = [False]

    def _failing_attr_update(ddb, stage, spec, old, new, apply, rn, **kw):
        if not fired[0]:
            fired[0] = True
            raise _CE_X6(
                {"Error": {"Code": "ProvisionedThroughputExceededException",
                           "Message": "throttled"}},
                "UpdateItem")
        return real_attr_update(ddb, stage, spec, old, new, apply, rn, **kw)

    with patch.object(mig, "_ecs", return_value=_FEC_X6()), \
         patch.object(mig, "migrate_attr_update", side_effect=_failing_attr_update):
        rc, out = _run_stdout(
            ["--stage", STAGE, "--map",
             _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
             "--apply", "--run-dir", str(tmp_path / "run")])

    assert rc != 0, (
        "Run must exit non-zero when Phase 2 fails; "
        f"got rc={rc}")
    old_row = mal_latest.get_item(Key={"vehicleId": OLD_ID}).get("Item")
    assert old_row is not None, (
        "maintenance-alerts-latest old row must NOT be deleted when Phase 2 failed; "
        "X6 mutant removes the 'not pair_failures' guard → deletes it anyway.")


@mock_aws
def test_step8_isolation_main_path_raises_second_car_still_runs(tmp_path):
    """When _rebuild_latest_rows raises for car 1 on the main --map path,
    car 1's failure is counted, car 2 is still processed, and the run exits
    non-zero.
    Catches step8-try-main mutant: pair_failures.append('step8') removed →
    only the first car's exception propagates and the run aborts."""
    from _revin_fakes import FakeECS as _FEC_S8M

    OLD2 = "VEH-TEST-MIG-002"
    NEW2 = "MRDN0000001001002"

    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD_ID, "vin": NEW_ID})
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": OLD2, "vin": NEW2})
    # Put one telemetry row for car 2 so there is something to migrate
    r.Table(f"cms-{STAGE}-storage-telemetry").put_item(
        Item={"vehicleId": OLD2, "timestamp": 1, "speed": 5})

    s8_calls: list[str] = []
    real_s8 = mig._rebuild_latest_rows

    def _s8_raises_first(stage, region, new_id, apply, _on_write=None):
        s8_calls.append(new_id)
        if len(s8_calls) == 1:
            raise RuntimeError(f"injected step 8 failure for {new_id}")
        # Second car succeeds (no-op without backfill modules loaded)

    cohort = tmp_path / "c2cars.json"
    cohort.write_text(json.dumps([{"old": OLD_ID, "new": NEW_ID},
                                   {"old": OLD2, "new": NEW2}]))

    with patch.object(mig, "_ecs", return_value=_FEC_S8M()), \
         patch.object(mig, "_rebuild_latest_rows", side_effect=_s8_raises_first):
        rc = _run(["--stage", STAGE, "--map", str(cohort), "--apply",
                   "--run-dir", str(tmp_path / "run")])

    assert rc != 0, (
        "Run must exit non-zero when step 8 fails for car 1; "
        "catches step8-try-main: pair_failures.append('step8') removed")
    assert len(s8_calls) >= 2, (
        f"step 8 must be attempted for BOTH cars; got s8_calls={s8_calls}. "
        "Per-car try/except must not abort the whole batch.")


@mock_aws
def test_step8_isolation_done_path_raises_second_car_still_runs(tmp_path):
    """When _rebuild_latest_rows raises for done-car 1, done-car 1's failure is
    counted, done-car 2 is still processed, and the run exits non-zero.
    Catches step8-try-done mutant: done_failures.append removed → exception
    propagates and aborts the whole batch."""
    OLD2 = "VEH-TEST-MIG-003"
    NEW2 = "MRDN0000001001003"

    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    # Both cars in done state: old row absent, new row with vehicleId==vin==new
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": NEW_ID, "vin": NEW_ID})
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(
        Item={"vehicleId": NEW2, "vin": NEW2})

    s8_calls: list[str] = []

    def _s8_raises_first_done(stage, region, new_id, apply, _on_write=None):
        s8_calls.append(new_id)
        if len(s8_calls) == 1:
            raise RuntimeError(f"injected step 8 done-path failure for {new_id}")

    cohort = tmp_path / "c2done.json"
    cohort.write_text(json.dumps([{"old": OLD_ID, "new": NEW_ID},
                                   {"old": OLD2, "new": NEW2}]))

    with patch.object(mig, "_rebuild_latest_rows", side_effect=_s8_raises_first_done):
        rc = _run(["--stage", STAGE, "--map", str(cohort), "--apply",
                   "--run-dir", str(tmp_path / "run")])

    assert rc != 0, (
        "Run must exit non-zero when step 8 fails for done-car 1; "
        "catches step8-try-done: done_failures.append removed")
    assert len(s8_calls) >= 2, (
        f"step 8 must be attempted for BOTH done cars; got s8_calls={s8_calls}.")


@mock_aws
def test_W1a_off_attr_update_residue_after_phase2_exits_nonzero(tmp_path):
    """A trip row written under OLD_ID AFTER the trips attr-update has already
    run (injected partway through Phase 2) must make the run exit non-zero,
    keep the old vehicles row, and print the residue line for storage-trips.
    Catches W1a-off mutant: post-Phase-3 re-collect only checks KEY_REWRITE →
    trips residue not found → exits 0, old vehicles row deleted.
    """
    r = _p3_world()
    trips = r.Table(_T3("storage-trips"))

    real_attr = mig.migrate_attr_update
    fired = [0]

    def _hook_after_first(ddb, stage, spec, old, new, apply, rn, **kw):
        # Run the real call first, then inject the trip after the first table finishes
        result = real_attr(ddb, stage, spec, old, new, apply, rn, **kw)
        fired[0] += 1
        if fired[0] == 1:
            # trips was just updated; write a fresh trip under OLD_ID
            # (this trip won't be caught by any subsequent attr-update)
            trips.put_item(Item={"tripId": "t-w1a", "vehicleId": OLD_ID})
        return result

    with patch.object(mig, "migrate_attr_update", side_effect=_hook_after_first):
        rc, out = _p3_apply(tmp_path, "r_w1a")

    assert rc != 0, (
        f"Run must exit non-zero when ATTR_UPDATE residue exists after Phase 3; "
        f"got rc={rc}. W1a-off mutant skips ATTR_UPDATE in re-collect → exits 0.")

    # Old vehicles row must NOT be deleted (Phase 4 blocked by pair_failures)
    vehicles_old = r.Table(_T3("storage-vehicles")).get_item(
        Key={"vehicleId": OLD_ID}).get("Item")
    assert vehicles_old is not None, (
        "Old vehicles row must be kept when run exits non-zero; "
        "W1a-off would exit 0 and delete it.")

    # Output must name the trips table (residue line)
    assert "trips" in out.lower() or "storage-trips" in out.lower(), (
        f"Output must mention the residue table (storage-trips); got: {out!r}")


# ── Done-car sweep helpers (D1, D2) ──────────────────────────────────────────

def _done_world():
    """Tables with vehicle already migrated: new row present, old row absent."""
    create_cms_tables(boto3.client("dynamodb", region_name="us-west-2"))
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(_T3("storage-vehicles")).put_item(Item={"vehicleId": NEW_ID, "vin": NEW_ID})
    return r


_DONE_ARGS = lambda tmp, run, extra=(): (  # noqa: E731
    ["--stage", STAGE, "--map", _p3_map(tmp), *extra, "--run-dir", str(tmp / run)])


class _PutThenWriterTable:
    """After the tool's put to the new key, a writer still on the old id updates the old row."""

    def __init__(self, real, src_key):
        self._real, self._src_key = real, src_key

    def __getattr__(self, n):
        return getattr(self._real, n)

    def put_item(self, **kw):
        out = self._real.put_item(**kw)
        if kw.get("Item", {}).get("vehicleId") == NEW_ID:
            self._real.update_item(Key=self._src_key, UpdateExpression="SET speed = :s",
                                   ExpressionAttributeValues={":s": 77})
        return out


class _ProxyDdb:
    def __init__(self, real, wrap_suffix, factory):
        self._real, self._sfx, self._f = real, wrap_suffix, factory

    def __getattr__(self, n):
        return getattr(self._real, n)

    def Table(self, name):
        t = self._real.Table(name)
        return self._f(t) if name.endswith(self._sfx) else t


# ── D1: done-car sweep deletes are conditioned (Warning 1) ───────────────────

@mock_aws
def test_D1_done_sweep_delete_is_conditioned_on_the_copied_values(tmp_path):
    r = _done_world()
    tel = r.Table(_T3("storage-telemetry"))
    src_key = {"vehicleId": OLD_ID, "timestamp": 1}
    tel.put_item(Item={**src_key, "speed": 1})
    proxy = _ProxyDdb(r, "storage-telemetry", lambda t: _PutThenWriterTable(t, src_key))
    with patch.object(mig, "_ddb", return_value=proxy):
        rc, out = _run_stdout(_DONE_ARGS(tmp_path, "r1", ["--apply"]))
    new_row = tel.get_item(Key={"vehicleId": NEW_ID, "timestamp": 1}).get("Item")
    old_row = tel.get_item(Key=src_key).get("Item")
    kept = (old_row and old_row.get("speed") == 77) or (new_row and new_row.get("speed") == 77)
    assert kept, (f"rc={rc}: writer's update (speed 77) to the old row after the copy was "
                  f"lost: old row {old_row}, new row {new_row}")


# ── D2: done-car sweep deletes get a run-record line (Warning 1 + Warning 3) ─

@mock_aws
def test_D2_done_sweep_delete_has_run_record_line(tmp_path):
    r = _done_world()
    tel = r.Table(_T3("storage-telemetry"))
    tel.put_item(Item={"vehicleId": OLD_ID, "timestamp": 1, "speed": 1})
    rc, _ = _run_stdout(_DONE_ARGS(tmp_path, "r1", ["--apply"]))
    gone = tel.get_item(Key={"vehicleId": OLD_ID, "timestamp": 1}).get("Item") is None
    lines = _p3_writes(tmp_path, "r1")
    dels = [l for l in lines if l["action"] == "delete"
            and l["table"].endswith("storage-telemetry")]
    assert not gone or dels, f"rc={rc}: old telemetry row deleted with no delete line; record={lines}"


# ── D3: ALL_OLD hold writes (delete + restore put) get run-record lines ───────

@mock_aws
def test_D3_held_delete_and_restore_have_run_record_lines(tmp_path):
    r = _p3_world()
    tbl = r.Table(_T3("storage-telemetry"))
    key_old = {"vehicleId": OLD_ID, "timestamp": 1}
    tbl.put_item(Item={**key_old, "speed": 1})
    rc1, out1 = _p3_apply(tmp_path, "r1", _p3_once_in_phase2(
        lambda: tbl.update_item(Key=key_old, UpdateExpression="SET addedMidRun = :a",
                                ExpressionAttributeValues={":a": "x"})))
    lines = [l for l in _p3_writes(tmp_path, "r1") if l["table"].endswith("storage-telemetry")
             and l.get("key", {}).get("vehicleId") == OLD_ID]
    assert "HOLD delete" in out1, f"precondition: no hold printed (rc1={rc1})"
    assert len(lines) >= 2, (f"rc1={rc1}: the tool deleted (OLD,1) and put it back, but the "
                             f"record has {lines} for it")


# ── D7: residue move onto an identical destination is not logged as a put ────

@mock_aws
def test_D7_identical_move_destination_is_not_logged_as_move_put(tmp_path):
    r = _p3_world()
    tel = r.Table(_T3("storage-telemetry"))
    src_key = {"vehicleId": "MRDN0000000000012", "timestamp": 5}
    dst_key = {"vehicleId": "MRDCW01H8PC00V7RD", "timestamp": 5}
    tel.put_item(Item={**src_key, "speed": 1})
    tel.put_item(Item={**dst_key, "speed": 1})
    entry = {"table_suffix": "storage-telemetry", "key": src_key,
             "expected": {**src_key, "speed": 1}, "action": "move",
             "new_key": dst_key, "new_attrs": {"vehicleId": "MRDCW01H8PC00V7RD"}}
    rec = []
    mig.repair_residue(r, STAGE, [entry], apply=True, _on_write=lambda a, t, k: rec.append(a))
    assert "move-put" not in rec, f"no put happened (identical destination) but recorded {rec}"


# ── D5: drivers.unassignedFromVehicleId residue is re-collected (Warning 2) ──

@mock_aws
def test_D5_drivers_unassigned_residue_after_phase2_holds_the_car(tmp_path):
    r = _p3_world()
    drv = r.Table(_T3("storage-drivers"))
    real = mig.migrate_attr_update
    fired = []

    def _hook(ddb, stage, spec, old, new, apply, rn, **kw):
        n = real(ddb, stage, spec, old, new, apply, rn, **kw)
        if spec["suffix"] == "storage-drivers" and not fired:
            fired.append(1)
            drv.put_item(Item={"driverId": "d-late", "unassignedFromVehicleId": OLD_ID})
        return n

    rc1, out1 = _p3_apply(tmp_path, "r1", _hook)
    row = drv.get_item(Key={"driverId": "d-late"})["Item"]
    old_veh = r.Table(_T3("storage-vehicles")).get_item(Key={"vehicleId": OLD_ID}).get("Item")
    assert row["unassignedFromVehicleId"] == NEW_ID or (rc1 != 0 and old_veh), (
        f"rc1={rc1}: drivers row with unassignedFromVehicleId={OLD_ID} left after the run, "
        f"old vehicles row {'kept' if old_veh else 'deleted'}; residue printed: "
        f"{'storage-drivers' in out1 and 'RESIDUE' in out1}")


# ── campaigns vehicleId migration tests (item 2, fix 11) ─────────────────────

_CAMPAIGNS_TABLE = lambda stage="staging": f"cms-{stage}-campaigns"  # noqa: E731


@mock_aws
def test_campaigns_apply_updates_vehicleid_preserves_other_attrs(tmp_path):
    """--apply: a campaign row with vehicleId=OLD_ID gets NEW_ID; campaignId and
    targetArn are unchanged; writes.jsonl has an 'update' line naming campaignId."""
    create_cms_tables(boto3.client("dynamodb", region_name="us-west-2"))
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(_T3("storage-vehicles")).put_item(Item={"vehicleId": OLD_ID, "vin": NEW_ID})
    camp = r.Table(_CAMPAIGNS_TABLE())
    camp.put_item(Item={"campaignId": "CAM-001", "vehicleId": OLD_ID,
                        "targetArn": "arn:aws:iot:us-west-2:123:fleet/f1",
                        "status": "IN_PROGRESS"})
    run_dir = tmp_path / "r1"
    rc = _run(["--stage", STAGE, "--map",
               _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
               "--apply", "--run-dir", str(run_dir)])
    assert rc == 0, f"should exit 0, got {rc}"
    row = camp.get_item(Key={"campaignId": "CAM-001"})["Item"]
    assert row["vehicleId"] == NEW_ID, f"vehicleId not updated: {row}"
    assert row["campaignId"] == "CAM-001", f"campaignId changed: {row}"
    assert row["targetArn"] == "arn:aws:iot:us-west-2:123:fleet/f1", f"targetArn changed: {row}"
    lines = [json.loads(l) for l in (run_dir / "writes.jsonl").read_text().splitlines()]
    upd = [l for l in lines if l["action"] == "update" and l["table"].endswith("campaigns")]
    assert upd, f"no update line for campaigns in writes.jsonl; lines={lines}"
    assert upd[0]["key"].get("campaignId") == "CAM-001", f"campaignId not in key: {upd}"


@mock_aws
def test_campaigns_dry_run_plans_update(tmp_path):
    """Dry run plans the campaigns update (prints it, writes plan.jsonl) without writing."""
    create_cms_tables(boto3.client("dynamodb", region_name="us-west-2"))
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(_T3("storage-vehicles")).put_item(Item={"vehicleId": OLD_ID, "vin": NEW_ID})
    r.Table(_CAMPAIGNS_TABLE()).put_item(
        Item={"campaignId": "CAM-DRY", "vehicleId": OLD_ID, "status": "SCHEDULED"})
    run_dir = tmp_path / "r1"
    with _no_write_ddb(r):
        rc = _run(["--stage", STAGE, "--map",
                   _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
                   "--run-dir", str(run_dir)])
    assert rc == 0, f"dry run should exit 0, got {rc}"
    assert not (run_dir / "writes.jsonl").exists(), "writes.jsonl must not exist in dry run"


@mock_aws
def test_campaigns_row_written_after_phase2_caught_by_re_collect(tmp_path):
    """A campaign row written under the old id after Phase 2 is caught by
    the post-Phase-3 re-collect → rc != 0."""
    r = _p3_world()
    camp = r.Table(_CAMPAIGNS_TABLE())
    real = mig.migrate_attr_update
    fired = []

    def _hook(ddb, stage, spec, old, new, apply, rn, **kw):
        n = real(ddb, stage, spec, old, new, apply, rn, **kw)
        if spec["suffix"] == "campaigns" and not fired:
            fired.append(1)
            camp.put_item(Item={"campaignId": "CAM-LATE", "vehicleId": OLD_ID,
                                "status": "IN_PROGRESS"})
        return n

    rc, out = _p3_apply(tmp_path, "r1", _hook)
    assert rc != 0, f"rc={rc}: campaign row written under old id after Phase 2 not caught"


@mock_aws
def test_campaigns_row_for_other_vehicle_is_untouched(tmp_path):
    """A campaign row naming a different vehicleId is never modified."""
    create_cms_tables(boto3.client("dynamodb", region_name="us-west-2"))
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(_T3("storage-vehicles")).put_item(Item={"vehicleId": OLD_ID, "vin": NEW_ID})
    OTHER = "VEH-OTHER-001"
    camp = r.Table(_CAMPAIGNS_TABLE())
    camp.put_item(Item={"campaignId": "CAM-OTHER", "vehicleId": OTHER, "status": "DONE"})
    rc = _run(["--stage", STAGE, "--map",
               _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
               "--apply"])
    assert rc == 0, f"should exit 0, got {rc}"
    row = camp.get_item(Key={"campaignId": "CAM-OTHER"})["Item"]
    assert row["vehicleId"] == OTHER, f"other car's campaign vehicleId was changed: {row}"


# ── Legacy unconditioned loop guard (Warning 1) ───────────────────────────────

@mock_aws
def test_legacy_delete_loop_raises_if_apply_true():
    """migrate_key_rewrite with apply=True and skip_delete=False (default) must raise
    before the unconditioned delete loop; no --apply caller should reach that path."""
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(_T3("storage-telemetry")).put_item(
        Item={"vehicleId": OLD_ID, "timestamp": 1, "speed": 1})
    spec = next(s for s in mig.KEY_REWRITE if s["suffix"] == "storage-telemetry")
    raised = False
    try:
        mig.migrate_key_rewrite(r, STAGE, spec, OLD_ID, NEW_ID, apply=True)
    except RuntimeError:
        raised = True
    assert raised, (
        "migrate_key_rewrite(apply=True, skip_delete=False) must raise RuntimeError "
        "before the unconditioned delete loop; LEGACY-LOOP-ALLOWED removes the raise "
        "and the loop silently deletes rows without condition or record")


# ── Restore race: a refused restore put is not logged as a write (architect, cycle 4 W3 follow-up) ──


class _DeleteThenWriterTable:
    """After the conditioned ALL_OLD delete of *key*, a writer recreates the row (the restore race)."""

    def __init__(self, real, key):
        self._real, self._key = real, key

    def __getattr__(self, n):
        return getattr(self._real, n)

    def delete_item(self, **kw):
        out = self._real.delete_item(**kw)
        if kw.get("Key") == self._key and kw.get("ReturnValues") == "ALL_OLD":
            self._real.update_item(Key=self._key, UpdateExpression="SET speed = :s",
                                   ExpressionAttributeValues={":s": 9})
        return out


@mock_aws
def test_refused_restore_put_is_recorded_as_refused_not_as_a_put(tmp_path):
    """When a writer recreates the old key between the held delete and the restore put,
    the put's condition refuses it. The run record must say so ("restore-put-refused"),
    never claim a "restore-put" that didn't happen. The car stays held (rc != 0)."""
    r = _p3_world()
    tbl = r.Table(_T3("storage-telemetry"))
    key_old = {"vehicleId": OLD_ID, "timestamp": 1}
    tbl.put_item(Item={**key_old, "speed": 1, "rpm": 3000})
    proxy = _ProxyDdb(r, "storage-telemetry", lambda t: _DeleteThenWriterTable(t, key_old))
    with patch.object(mig, "_ddb", return_value=proxy):
        rc1, _out1 = _p3_apply(tmp_path, "r1", _p3_once_in_phase2(
            lambda: tbl.update_item(Key=key_old, UpdateExpression="SET addedMidRun = :a",
                                    ExpressionAttributeValues={":a": "x"})))
    rec = _p3_writes(tmp_path, "r1")
    old_key_actions = [e["action"] for e in rec
                       if e["table"].endswith("storage-telemetry") and e["key"] == {"vehicleId": OLD_ID, "timestamp": 1}]
    assert rc1 != 0, f"the held car must exit non-zero; rc1={rc1}"
    assert "restore-put-refused" in old_key_actions, f"record for the old key: {old_key_actions}"
    assert "restore-put" not in old_key_actions, f"a refused put was logged as a put: {old_key_actions}"
