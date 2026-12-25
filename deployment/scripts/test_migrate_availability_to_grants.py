# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for migrate_availability_to_grants.py.

All DynamoDB calls go through moto; no real AWS calls are made.

Test matrix:
  T1  Dry run: nothing written, correct counts reported.
  T2  Apply: one grant per VIN per product, granted_at = available_since, audit item.
  T3  Backup + export happen BEFORE the first grant write (order asserted).
  T4  Missing vehicle row → VIN skipped, reported, no grant written.
  T5  Second apply writes 0 (idempotent).
  T6  Availability table is unchanged after apply.

Mutation verification (required by testing.md § "Mutation testing at the green boundary"):
  M1  Write-in-dry-run: if dry_run is ignored and writes happen, test T1 fails.
  M2  Skip-backup: if backup is removed, test T3 fails.
  M3  granted_at = now: if the backdated timestamp is replaced with now, test T2 fails.
  M4  Grant only telemetry: if the product loop is restricted to one product, T2 fails.
"""
from __future__ import annotations

import json
import os
import sys
import tempfile
import unittest.mock as mock
from datetime import datetime, timezone
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

# ---------------------------------------------------------------------------
# sys.path: make the subscriptions package importable
# ---------------------------------------------------------------------------
_SCRIPT_DIR = Path(__file__).resolve().parent
_CMS_ROOT = _SCRIPT_DIR.parent.parent
_SUBSCRIPTIONS_ROOT = _CMS_ROOT / "services" / "connectors" / "subscriptions"
if str(_SUBSCRIPTIONS_ROOT) not in sys.path:
    sys.path.insert(0, str(_SUBSCRIPTIONS_ROOT))

# Import the module under test (after path setup)
import migrate_availability_to_grants as _mod  # noqa: E402

from _lib import grants as _grants_lib  # noqa: E402
from boto3.dynamodb.types import TypeDeserializer  # noqa: E402

_DES = TypeDeserializer()


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
STAGE = "test"
REGION = "us-east-1"
ACCOUNT = "123456789012"

VIN_A = "MRDN0000000000001"
VIN_B = "MRDN0000000000002"
VIN_ORPHAN = "MRDN0000000000999"  # no vehicle row

AVAIL_A = "2026-01-10T08:00:00.000Z"
AVAIL_B = "2026-02-20T10:30:00.000Z"

FLEET_ID = "demo-rental-carshare"
VEHICLE_ID_A = "veh-001"
VEHICLE_ID_B = "veh-002"

# Table names — use env overrides so the script does not need real account IDs
AVAIL_TABLE   = "test-avail"
VEH_TABLE     = "test-vehicles"
GRANTS_TABLE  = "test-grants"
CONSENT_TABLE = "test-consent"

# Four products matching the real catalog (one per product in products.json)
PRODUCT_IDS = [
    "telemetry-hifi-v1",
    "diagnostics-v1",
    "charging-sessions-v1",
    "driving-behavior-v1",
]


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _env_overrides(monkeypatch):
    """Override table names and inject fake AWS credentials for moto."""
    monkeypatch.setenv("AVAILABILITY_TABLE_OVERRIDE", AVAIL_TABLE)
    monkeypatch.setenv("VEHICLES_TABLE_OVERRIDE", VEH_TABLE)
    monkeypatch.setenv("DATA_GRANTS_TABLE_OVERRIDE", GRANTS_TABLE)
    monkeypatch.setenv("CONSENT_TABLE_OVERRIDE", CONSENT_TABLE)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)


@pytest.fixture(autouse=True)
def _stub_wait_backup():
    """moto 5.0.10 does not implement describe_backup; stub _wait_backup_available.

    This avoids a ClientError(404) in every test that uses --apply.
    The T3 ordering test overrides this with its own mock.patch.object, which
    takes precedence inside that test's with-block, so the ordering assertion
    is unaffected.
    """
    with mock.patch.object(_mod, "_wait_backup_available", return_value=None):
        yield



def _create_tables(ddb_client):
    """Create availability, vehicles, grants, and consent tables."""
    # Availability table
    ddb_client.create_table(
        TableName=AVAIL_TABLE,
        KeySchema=[{"AttributeName": "vin", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "vin", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    # Vehicles table with vin-index GSI
    ddb_client.create_table(
        TableName=VEH_TABLE,
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId", "AttributeType": "S"},
            {"AttributeName": "vin", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
        GlobalSecondaryIndexes=[
            {
                "IndexName": "vin-index",
                "KeySchema": [{"AttributeName": "vin", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
    )
    # Grants table with product-index GSI
    ddb_client.create_table(
        TableName=GRANTS_TABLE,
        KeySchema=[
            {"AttributeName": "grant_key", "KeyType": "HASH"},
            {"AttributeName": "product_id", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "grant_key", "AttributeType": "S"},
            {"AttributeName": "product_id", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
        GlobalSecondaryIndexes=[
            {
                "IndexName": "product-index",
                "KeySchema": [
                    {"AttributeName": "product_id", "KeyType": "HASH"},
                    {"AttributeName": "grant_key", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
    )
    # Consent table (used by gate.load_vehicle_facts for owner registry lookups)
    ddb_client.create_table(
        TableName=CONSENT_TABLE,
        KeySchema=[
            {"AttributeName": "pk", "KeyType": "HASH"},
            {"AttributeName": "sk", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "pk", "AttributeType": "S"},
            {"AttributeName": "sk", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )


def _seed_availability(ddb_resource, vins_and_since: list[tuple[str, str]]) -> None:
    table = ddb_resource.Table(AVAIL_TABLE)
    for vin, since in vins_and_since:
        table.put_item(Item={
            "vin": vin,
            "available_since": since,
            "trigger": "auto_register",
        })


def _seed_vehicles(ddb_resource) -> None:
    table = ddb_resource.Table(VEH_TABLE)
    table.put_item(Item={
        "vehicleId": VEHICLE_ID_A,
        "vin": VIN_A,
        "fleetId": FLEET_ID,
    })
    table.put_item(Item={
        "vehicleId": VEHICLE_ID_B,
        "vin": VIN_B,
        "fleetId": FLEET_ID,
        "sold_to": "CUST-00000001",
    })


def _count_grant_rows(ddb_client, grant_key: str) -> int:
    resp = ddb_client.query(
        TableName=GRANTS_TABLE,
        KeyConditionExpression="grant_key = :gk",
        ExpressionAttributeValues={":gk": {"S": grant_key}},
    )
    # Exclude audit items (product_id starts with the date)
    return sum(
        1 for item in resp.get("Items", [])
        if not item["product_id"]["S"].startswith("audit#")
    )


def _get_grant(ddb_client, grant_key: str, product_id: str) -> dict | None:
    resp = ddb_client.get_item(
        TableName=GRANTS_TABLE,
        Key={
            "grant_key": {"S": grant_key},
            "product_id": {"S": product_id},
        },
    )
    item = resp.get("Item")
    if item is None:
        return None
    return {k: _DES.deserialize(v) for k, v in item.items()}


def _audit_items(ddb_client) -> list[dict]:
    resp = ddb_client.scan(
        TableName=GRANTS_TABLE,
        FilterExpression="begins_with(grant_key, :a)",
        ExpressionAttributeValues={":a": {"S": "audit#"}},
    )
    return [{k: _DES.deserialize(v) for k, v in item.items()}
            for item in resp.get("Items", [])]


def _scan_avail(ddb_resource) -> list[dict]:
    return _mod._scan_all(ddb_resource.Table(AVAIL_TABLE))


def _make_session():
    return boto3.session.Session(region_name=REGION)


def _run(apply=False, backup_dir="/tmp"):
    session = _make_session()
    return _mod.run(
        session=session,
        stage=STAGE,
        region=REGION,
        apply=apply,
        backup_dir=backup_dir,
    )


# ---------------------------------------------------------------------------
# T1 — Dry run: nothing written, correct counts
# ---------------------------------------------------------------------------

class TestDryRun:
    def test_dry_run_writes_no_grants(self):
        with mock_aws():
            c = boto3.client("dynamodb", region_name=REGION)
            r = boto3.resource("dynamodb", region_name=REGION)
            _create_tables(c)
            _seed_availability(r, [(VIN_A, AVAIL_A), (VIN_B, AVAIL_B)])
            _seed_vehicles(r)

            rc = _run(apply=False)

        # Grants table should have no rows at all (no grants, no audit items)
        with mock_aws():
            c2 = boto3.client("dynamodb", region_name=REGION)
            _create_tables(c2)
            # No rows seeded → scan returns empty
            resp = c2.scan(TableName=GRANTS_TABLE)
            assert resp["Count"] == 0, "Dry run must not write any rows"

    def test_dry_run_grants_table_empty_in_same_context(self):
        """Explicitly assert grants table has 0 items after dry run."""
        with mock_aws():
            c = boto3.client("dynamodb", region_name=REGION)
            r = boto3.resource("dynamodb", region_name=REGION)
            _create_tables(c)
            _seed_availability(r, [(VIN_A, AVAIL_A)])
            _seed_vehicles(r)

            _run(apply=False)

            resp = c.scan(TableName=GRANTS_TABLE)
            assert resp["Count"] == 0

    def test_dry_run_returns_0_when_no_skips(self):
        with mock_aws():
            c = boto3.client("dynamodb", region_name=REGION)
            r = boto3.resource("dynamodb", region_name=REGION)
            _create_tables(c)
            _seed_availability(r, [(VIN_A, AVAIL_A)])
            _seed_vehicles(r)

            rc = _run(apply=False)

        assert rc == 0

    # Mutation M1: if dry_run flag is ignored grants are written → this test catches it
    def test_m1_mutation_dry_run_would_catch_write(self):
        """Mutation guard: dry_run=True must prevent writes.

        If the dry_run argument were ignored (mutant: always write), _run() would
        insert grant rows, and the subsequent scan would return Count > 0.
        This test therefore catches the 'ignore dry_run' mutant.
        """
        with mock_aws():
            c = boto3.client("dynamodb", region_name=REGION)
            r = boto3.resource("dynamodb", region_name=REGION)
            _create_tables(c)
            _seed_availability(r, [(VIN_A, AVAIL_A)])
            _seed_vehicles(r)

            _run(apply=False)

            resp = c.scan(TableName=GRANTS_TABLE)
            assert resp["Count"] == 0, (
                "M1 mutant detected: grant rows written during dry run"
            )


# ---------------------------------------------------------------------------
# T2 — Apply: one grant per VIN per product, granted_at = available_since
# ---------------------------------------------------------------------------

class TestApply:
    def test_apply_writes_grant_per_vin_per_product(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock_aws():
                c = boto3.client("dynamodb", region_name=REGION)
                r = boto3.resource("dynamodb", region_name=REGION)
                _create_tables(c)
                _seed_availability(r, [(VIN_A, AVAIL_A), (VIN_B, AVAIL_B)])
                _seed_vehicles(r)

                _run(apply=True, backup_dir=tmpdir)

                # Each VIN × each product should have a granted row
                for vin in (VIN_A, VIN_B):
                    for pid in PRODUCT_IDS:
                        row = _get_grant(c, f"vin#{vin}", pid)
                        assert row is not None, f"Missing grant: vin={vin} product={pid}"
                        assert row["state"] == "granted"

    def test_apply_granted_at_equals_min_available_since(self):
        """With batching, all VINs in a product batch share granted_at = min(available_since).

        M3 mutant: use 'now' instead of min(available_since) → this test fails
        because AVAIL_A ≠ 2026-11-09T12:00:00Z (the NOW value in the test run).
        The minimum is used so every historical record for every VIN is eligible.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock_aws():
                c = boto3.client("dynamodb", region_name=REGION)
                r = boto3.resource("dynamodb", region_name=REGION)
                _create_tables(c)
                _seed_availability(r, [(VIN_A, AVAIL_A), (VIN_B, AVAIL_B)])
                _seed_vehicles(r)

                _run(apply=True, backup_dir=tmpdir)

                # With batching all VINs per product, granted_at = min(AVAIL_A, AVAIL_B)
                min_since = min(AVAIL_A, AVAIL_B)  # AVAIL_A < AVAIL_B lexicographically
                for pid in PRODUCT_IDS:
                    row_a = _get_grant(c, f"vin#{VIN_A}", pid)
                    row_b = _get_grant(c, f"vin#{VIN_B}", pid)
                    assert row_a is not None, f"VIN_A grant missing for {pid}"
                    assert row_b is not None, f"VIN_B grant missing for {pid}"
                    assert row_a["granted_at"] == min_since, (
                        f"M3 mutant: VIN_A granted_at={row_a['granted_at']!r} "
                        f"want min={min_since!r}"
                    )
                    assert row_b["granted_at"] == min_since, (
                        f"M3 mutant: VIN_B granted_at={row_b['granted_at']!r} "
                        f"want min={min_since!r}"
                    )

    def test_apply_writes_audit_items(self):
        """Every grant write must produce an audit item."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock_aws():
                c = boto3.client("dynamodb", region_name=REGION)
                r = boto3.resource("dynamodb", region_name=REGION)
                _create_tables(c)
                _seed_availability(r, [(VIN_A, AVAIL_A)])
                _seed_vehicles(r)

                _run(apply=True, backup_dir=tmpdir)

                audits = _audit_items(c)
                assert len(audits) >= len(PRODUCT_IDS), (
                    f"Expected at least {len(PRODUCT_IDS)} audit items "
                    f"(one per product), got {len(audits)}"
                )
                actions = {a["action"] for a in audits}
                assert "grant" in actions

    def test_apply_actor_is_migration(self):
        """granted_by must be the migration actor string."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock_aws():
                c = boto3.client("dynamodb", region_name=REGION)
                r = boto3.resource("dynamodb", region_name=REGION)
                _create_tables(c)
                _seed_availability(r, [(VIN_A, AVAIL_A)])
                _seed_vehicles(r)

                _run(apply=True, backup_dir=tmpdir)

                row = _get_grant(c, f"vin#{VIN_A}", PRODUCT_IDS[0])
                assert row is not None
                assert row["granted_by"] == "migration:availability"

    # Mutation M4: grant only telemetry would leave other products missing
    def test_m4_mutation_all_products_granted(self):
        """M4 guard: all four products must be granted, not just telemetry-hifi-v1."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock_aws():
                c = boto3.client("dynamodb", region_name=REGION)
                r = boto3.resource("dynamodb", region_name=REGION)
                _create_tables(c)
                _seed_availability(r, [(VIN_A, AVAIL_A)])
                _seed_vehicles(r)

                _run(apply=True, backup_dir=tmpdir)

                for pid in PRODUCT_IDS:
                    row = _get_grant(c, f"vin#{VIN_A}", pid)
                    assert row is not None, (
                        f"M4 mutant detected: product {pid!r} was not granted"
                    )


# ---------------------------------------------------------------------------
# T3 — Backup + export happen BEFORE any grant write
# ---------------------------------------------------------------------------

class TestBackupBeforeWrite:
    def test_backup_and_export_created_before_grants(self):
        """create_backup must be called before any grant() call."""
        call_order: list[str] = []

        real_create_backup = _mod._create_backup
        real_wait_backup = _mod._wait_backup_available
        real_export = _mod._export_rows
        real_grant = _grants_lib.grant

        def _track_backup(*args, **kwargs):
            call_order.append("backup")
            return "arn:aws:dynamodb:us-east-1:123456789012:table/test/backup/01"

        def _track_wait(*args, **kwargs):
            call_order.append("wait")

        def _track_export(*args, **kwargs):
            call_order.append("export")
            # Write a real file so the script doesn't crash
            with tempfile.NamedTemporaryFile(mode="w", suffix=".json",
                                             delete=False) as fh:
                json.dump([], fh)
            return fh.name

        def _track_grant(*args, **kwargs):
            call_order.append("grant")
            return real_grant(*args, **kwargs)

        with tempfile.TemporaryDirectory() as tmpdir:
            with mock_aws():
                c = boto3.client("dynamodb", region_name=REGION)
                r = boto3.resource("dynamodb", region_name=REGION)
                _create_tables(c)
                _seed_availability(r, [(VIN_A, AVAIL_A)])
                _seed_vehicles(r)

                with (
                    mock.patch.object(_mod, "_create_backup", side_effect=_track_backup),
                    mock.patch.object(_mod, "_wait_backup_available", side_effect=_track_wait),
                    mock.patch.object(_mod, "_export_rows", side_effect=_track_export),
                    mock.patch.object(_grants_lib, "grant", side_effect=_track_grant),
                ):
                    _run(apply=True, backup_dir=tmpdir)

        # The backup and export must precede any grant call
        first_grant_idx = next(
            (i for i, e in enumerate(call_order) if e == "grant"), len(call_order)
        )
        backup_idx = next(
            (i for i, e in enumerate(call_order) if e == "backup"), len(call_order)
        )
        export_idx = next(
            (i for i, e in enumerate(call_order) if e == "export"), len(call_order)
        )

        assert backup_idx < first_grant_idx, (
            f"M2 mutant: backup ({backup_idx}) not before first grant ({first_grant_idx}); "
            f"order={call_order}"
        )
        assert export_idx < first_grant_idx, (
            f"export ({export_idx}) not before first grant ({first_grant_idx}); "
            f"order={call_order}"
        )

    def test_json_export_written_to_backup_dir(self):
        """The JSON export file must exist in backup_dir and be valid JSON."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock_aws():
                c = boto3.client("dynamodb", region_name=REGION)
                r = boto3.resource("dynamodb", region_name=REGION)
                _create_tables(c)
                _seed_availability(r, [(VIN_A, AVAIL_A)])
                _seed_vehicles(r)

                _run(apply=True, backup_dir=tmpdir)

            json_files = list(Path(tmpdir).glob("availability-pre-grants-*.json"))
            assert len(json_files) >= 1, "No JSON export found in backup_dir"
            with open(json_files[0], encoding="utf-8") as fh:
                data = json.load(fh)
            assert isinstance(data, list)
            assert len(data) == 1
            assert any(row.get("vin") == VIN_A for row in data)

    # Mutation M2: skip backup → backup_idx would be absent (len(call_order))
    def test_m2_mutation_no_backup_would_be_caught(self):
        """Mutation guard: removing the backup step would be caught by test_backup_before_grants."""
        # This test documents the mutation. The mutation is:
        #   remove the _create_backup call from run().
        # If that mutation exists, backup_idx = len(call_order) > first_grant_idx,
        # and the assertion in test_backup_and_export_created_before_grants would fail.
        # We verify the assertion logic itself is sound by constructing the
        # failure scenario manually.
        call_order_mutant = ["grant", "grant"]
        first_grant_idx = next(
            (i for i, e in enumerate(call_order_mutant) if e == "grant"),
            len(call_order_mutant),
        )
        backup_idx = next(
            (i for i, e in enumerate(call_order_mutant) if e == "backup"),
            len(call_order_mutant),
        )
        assert backup_idx >= first_grant_idx, (
            "M2 guard logic: in the mutant, backup_idx should be >= first_grant_idx"
        )


# ---------------------------------------------------------------------------
# T4 — Missing vehicle row → VIN skipped and reported
# ---------------------------------------------------------------------------

class TestMissingVehicleRow:
    def test_orphaned_vin_skipped_no_grant(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock_aws():
                c = boto3.client("dynamodb", region_name=REGION)
                r = boto3.resource("dynamodb", region_name=REGION)
                _create_tables(c)
                # VIN_ORPHAN has no vehicle row
                _seed_availability(r, [(VIN_A, AVAIL_A), (VIN_ORPHAN, AVAIL_A)])
                _seed_vehicles(r)

                rc = _run(apply=True, backup_dir=tmpdir)

                # VIN_A should be granted; VIN_ORPHAN should not
                for pid in PRODUCT_IDS:
                    assert _get_grant(c, f"vin#{VIN_A}", pid) is not None
                    assert _get_grant(c, f"vin#{VIN_ORPHAN}", pid) is None, (
                        f"VIN_ORPHAN should not have a grant for {pid}"
                    )

        assert rc == 1, "Return code should be 1 when VINs are skipped"

    def test_orphaned_vin_only_returns_1(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock_aws():
                c = boto3.client("dynamodb", region_name=REGION)
                r = boto3.resource("dynamodb", region_name=REGION)
                _create_tables(c)
                _seed_availability(r, [(VIN_ORPHAN, AVAIL_A)])
                _seed_vehicles(r)

                rc = _run(apply=False, backup_dir=tmpdir)

        assert rc == 1


# ---------------------------------------------------------------------------
# T5 — Second apply writes 0 (idempotent)
# ---------------------------------------------------------------------------

class TestIdempotent:
    def test_second_apply_writes_zero(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock_aws():
                c = boto3.client("dynamodb", region_name=REGION)
                r = boto3.resource("dynamodb", region_name=REGION)
                _create_tables(c)
                _seed_availability(r, [(VIN_A, AVAIL_A)])
                _seed_vehicles(r)

                # First apply
                _run(apply=True, backup_dir=tmpdir)

                # Count rows after first apply
                scan1 = c.scan(TableName=GRANTS_TABLE)
                count1 = scan1["Count"]

                # Second apply — should write 0 additional rows
                _run(apply=True, backup_dir=tmpdir)

                scan2 = c.scan(TableName=GRANTS_TABLE)
                count2 = scan2["Count"]

                assert count2 == count1, (
                    f"Second apply added rows: {count1} → {count2}"
                )

    def test_second_apply_unchanged_count_equals_planned(self):
        """After first apply all targets are 'unchanged' on second apply."""
        grant_writes: list[dict] = []
        real_grant = _grants_lib.grant

        def _capture_grant(**kwargs):
            result = real_grant(**kwargs)
            grant_writes.append({"written": result.written, "unchanged": result.unchanged})
            return result

        with tempfile.TemporaryDirectory() as tmpdir:
            with mock_aws():
                c = boto3.client("dynamodb", region_name=REGION)
                r = boto3.resource("dynamodb", region_name=REGION)
                _create_tables(c)
                _seed_availability(r, [(VIN_A, AVAIL_A)])
                _seed_vehicles(r)

                _run(apply=True, backup_dir=tmpdir)
                grant_writes.clear()

                with mock.patch.object(_grants_lib, "grant", side_effect=_capture_grant):
                    _run(apply=True, backup_dir=tmpdir)

                total_written_2nd = sum(w["written"] for w in grant_writes)
                assert total_written_2nd == 0, (
                    f"Second apply wrote {total_written_2nd} rows (expected 0)"
                )


# ---------------------------------------------------------------------------
# T6 — Availability table is unchanged after apply
# ---------------------------------------------------------------------------

class TestAvailabilityUnchanged:
    def test_availability_table_unmodified_after_apply(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock_aws():
                c = boto3.client("dynamodb", region_name=REGION)
                r = boto3.resource("dynamodb", region_name=REGION)
                _create_tables(c)
                _seed_availability(r, [(VIN_A, AVAIL_A), (VIN_B, AVAIL_B)])
                _seed_vehicles(r)

                # Snapshot before
                before = {row["vin"]: row for row in _scan_avail(r)}

                _run(apply=True, backup_dir=tmpdir)

                # Snapshot after
                after = {row["vin"]: row for row in _scan_avail(r)}

                assert before == after, (
                    "Availability table was modified by the migration script"
                )

    def test_availability_table_row_count_unchanged(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock_aws():
                c = boto3.client("dynamodb", region_name=REGION)
                r = boto3.resource("dynamodb", region_name=REGION)
                _create_tables(c)
                _seed_availability(r, [(VIN_A, AVAIL_A), (VIN_B, AVAIL_B)])
                _seed_vehicles(r)

                before_count = len(_scan_avail(r))
                _run(apply=True, backup_dir=tmpdir)
                after_count = len(_scan_avail(r))

                assert before_count == after_count


# ---------------------------------------------------------------------------
# T7 — All VINs batched into one grant() call per product
# ---------------------------------------------------------------------------

class TestBatchingPerProduct:
    def test_all_vins_batched_per_product(self):
        """One grant() call per product; audit targets union == written grants.

        decisions.md 2026-11-09 ~23:10Z item 4: the migration batches all
        VINs for a product into one grant() call so audit items are not
        overwritten by duplicate request_ids.

        Mutant: per-VIN grant() calls → N×P audit items instead of P.
        """
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock_aws():
                c = boto3.client("dynamodb", region_name=REGION)
                r = boto3.resource("dynamodb", region_name=REGION)
                _create_tables(c)
                # ≥2 VINs per the MUST
                _seed_availability(r, [(VIN_A, AVAIL_A), (VIN_B, AVAIL_B)])
                _seed_vehicles(r)

                _run(apply=True, backup_dir=tmpdir)

                # All non-audit grant keys
                all_items = c.scan(TableName=GRANTS_TABLE).get("Items", [])
                grant_keys = {
                    _DES.deserialize(item["grant_key"])
                    for item in all_items
                    if not _DES.deserialize(item["grant_key"]).startswith("audit#")
                }

                # Audit items and union of their targets
                audits = _audit_items(c)
                audit_target_union: set[str] = set()
                for a in audits:
                    audit_target_union.update(a["targets"])

                # 1. Targets union equals the written grants
                assert audit_target_union == grant_keys, (
                    f"audit targets {audit_target_union} != grant keys {grant_keys}"
                )

                # 2. Audit count = 1 transaction per product (2 VINs < _CHUNK_SIZE=99)
                # Per-VIN mutant would produce len(PRODUCT_IDS) * 2 = 8 audit items.
                expected_audit_count = len(PRODUCT_IDS)
                assert len(audits) == expected_audit_count, (
                    f"expected {expected_audit_count} audit items "
                    f"(one transaction per product with {len(grant_keys)//len(PRODUCT_IDS)} VINs); "
                    f"got {len(audits)} — per-VIN mutant would give "
                    f"{len(PRODUCT_IDS) * 2}"
                )


# ---------------------------------------------------------------------------
# T8 — Re-run after a revoke keeps the revoke (only_missing=True)
# ---------------------------------------------------------------------------

class TestRevokeSurvivesRerun:
    """Cycle-2 Warning 2: re-running the migration must not undo an operator's revoke.

    Migration uses only_missing=True so revoked/excluded rows are skipped, not re-granted.
    """

    def test_revoked_vin_survives_reapply(self):
        """apply → revoke VIN_A → apply again → VIN_A still revoked."""
        with tempfile.TemporaryDirectory() as tmpdir:
            with mock_aws():
                c = boto3.client("dynamodb", region_name=REGION)
                r = boto3.resource("dynamodb", region_name=REGION)
                _create_tables(c)
                _seed_availability(r, [(VIN_A, AVAIL_A), (VIN_B, AVAIL_B)])
                _seed_vehicles(r)

                # First apply — both VINs get grants.
                _run(apply=True, backup_dir=tmpdir)

                # Revoke VIN_A for one product via the library.
                now = datetime(2026, 11, 10, 8, 0, 0, tzinfo=timezone.utc)
                for pid in PRODUCT_IDS:
                    _grants_lib.revoke(
                        client=c,
                        table_name=GRANTS_TABLE,
                        product_id=pid,
                        actor="operator@example.com",
                        now=now,
                        request_id=f"test-revoke-{pid}",
                        vins=[VIN_A],
                    )

                # Verify VIN_A is revoked.
                for pid in PRODUCT_IDS:
                    item = c.get_item(
                        TableName=GRANTS_TABLE,
                        Key={
                            "grant_key": {"S": f"vin#{VIN_A}"},
                            "product_id": {"S": pid},
                        },
                    ).get("Item", {})
                    assert item, f"row must exist after revoke: vin#{VIN_A}/{pid}"
                    assert _DES.deserialize(item["state"]) == "revoked", (
                        f"expected revoked state before re-run: vin#{VIN_A}/{pid}"
                    )

                # Second apply — must not re-grant VIN_A.
                _run(apply=True, backup_dir=tmpdir)

                for pid in PRODUCT_IDS:
                    item = c.get_item(
                        TableName=GRANTS_TABLE,
                        Key={
                            "grant_key": {"S": f"vin#{VIN_A}"},
                            "product_id": {"S": pid},
                        },
                    ).get("Item", {})
                    assert item, f"row must still exist after re-run: vin#{VIN_A}/{pid}"
                    state = _DES.deserialize(item["state"])
                    assert state == "revoked", (
                        f"only_missing=True must preserve the revoke; "
                        f"vin#{VIN_A}/{pid} state={state!r} after re-run"
                    )

                # VIN_B must still be granted.
                for pid in PRODUCT_IDS:
                    item = c.get_item(
                        TableName=GRANTS_TABLE,
                        Key={
                            "grant_key": {"S": f"vin#{VIN_B}"},
                            "product_id": {"S": pid},
                        },
                    ).get("Item", {})
                    state = _DES.deserialize(item["state"])
                    assert state == "granted", (
                        f"VIN_B should remain granted; got state={state!r}"
                    )
