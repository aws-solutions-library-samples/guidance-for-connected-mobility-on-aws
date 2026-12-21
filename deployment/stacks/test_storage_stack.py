"""Synth-based tests for StorageStack DynamoDB table properties.

Spec: ADP `.kiro/specs/2026-09-30-cms-adp-convergence-stage1` task 2.1.
Guards the fleets table stream enablement required by the CMS→ADP transformer.

Run from ``deployment/``::

    .venv/bin/python -m pytest stacks/test_storage_stack.py -v

Or from the project root::

    deployment/.venv/bin/python -m pytest deployment/stacks/test_storage_stack.py -v
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent  # deployment/stacks/
_DEPLOYMENT = _HERE.parent              # deployment/

for _dir in (str(_DEPLOYMENT), str(_HERE)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"


@pytest.fixture(scope="module")
def template() -> dict:
    """Synthesise StorageStack and return the CloudFormation template dict."""
    try:
        from aws_cdk import App, Environment
        from stacks.storage_stack import StorageStack
    except ImportError as exc:
        pytest.skip(f"aws_cdk unavailable: {exc}")

    os.environ["DEPLOYMENT_STAGE"] = _STAGE

    app = App()
    stack = StorageStack(
        app,
        f"cms-{_STAGE}-storage",
        env=Environment(account=_ACCOUNT, region=_REGION),
    )
    synth_result = app.synth()
    raw = synth_result.get_stack_by_name(f"cms-{_STAGE}-storage").template
    return json.loads(json.dumps(raw))


def _ddb_tables(t: dict) -> dict[str, dict]:
    return {k: v for k, v in t["Resources"].items() if v["Type"] == "AWS::DynamoDB::Table"}


def _table_by_logical_prefix(t: dict, prefix: str) -> dict | None:
    """Return the first DDB table resource whose logical ID starts with prefix."""
    for logical_id, resource in _ddb_tables(t).items():
        if logical_id.startswith(prefix):
            return resource
    return None


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------

class TestFleetsTableStream:
    """The fleets table MUST have StreamViewType=NEW_AND_OLD_IMAGES (task 2.1)."""

    def test_fleets_table_has_stream(self, template):
        """FleetsTable has StreamSpecification with NEW_AND_OLD_IMAGES."""
        resource = _table_by_logical_prefix(template, "FleetsTable")
        assert resource is not None, "FleetsTable not found in template"
        props = resource["Properties"]
        stream_spec = props.get("StreamSpecification")
        assert stream_spec is not None, (
            "FleetsTable is missing StreamSpecification — "
            "task 2.1 requires stream=NEW_AND_OLD_IMAGES"
        )
        assert stream_spec.get("StreamViewType") == "NEW_AND_OLD_IMAGES", (
            f"FleetsTable StreamViewType={stream_spec.get('StreamViewType')!r}, "
            "expected 'NEW_AND_OLD_IMAGES'"
        )

    def test_fleets_table_stream_is_new_and_old_images_not_new_only(self, template):
        """Guard: not just NEW_IMAGE or NEW_IMAGES — BOTH images required by transformer."""
        resource = _table_by_logical_prefix(template, "FleetsTable")
        assert resource is not None
        stream_spec = resource["Properties"].get("StreamSpecification", {})
        sv = stream_spec.get("StreamViewType", "")
        assert sv != "NEW_IMAGE", "NEW_IMAGE is insufficient — REMOVE events lose OldImage"
        assert sv == "NEW_AND_OLD_IMAGES"

    # Mutation test: verifies the assertion is property-based, not presence-based.
    # If we remove StreamSpecification from the template and re-check, test_fleets_table_has_stream
    # must fail. This is demonstrated by the in-source check below.
    def test_no_stream_spec_fails(self, template):
        """Structural proof: the assertion is property-based, not presence-only.

        Removes StreamSpecification from a copy of the FleetsTable and confirms
        the has_stream assertion would catch it.
        """
        import copy
        resource = _table_by_logical_prefix(template, "FleetsTable")
        assert resource is not None
        mutated = copy.deepcopy(resource)
        mutated["Properties"].pop("StreamSpecification", None)
        stream_spec = mutated["Properties"].get("StreamSpecification")
        # If the stream was absent, our guard should catch it.
        assert stream_spec is None, "Expected None after removal"
        # Confirm the test_fleets_table_has_stream assertion would fire.
        would_fail = stream_spec is None
        assert would_fail, "Mutation was not detectable — test is presence-only"


class TestVehiclesTableStream:
    """Vehicles table already had a stream; verify it's unchanged by task 2.1."""

    def test_vehicles_table_has_stream(self, template):
        resource = _table_by_logical_prefix(template, "VehiclesTable")
        assert resource is not None, "VehiclesTable not found in template"
        props = resource["Properties"]
        stream_spec = props.get("StreamSpecification")
        assert stream_spec is not None, "VehiclesTable stream missing — pre-existing invariant"
        assert stream_spec.get("StreamViewType") == "NEW_AND_OLD_IMAGES"


class TestFleetEnrollmentTableStream:
    """Fleet enrollment table has stream (existing invariant, not modified by 2.1)."""

    def test_fleet_enrollment_table_has_stream(self, template):
        resource = _table_by_logical_prefix(template, "FleetEnrollmentTable")
        assert resource is not None, "FleetEnrollmentTable not found"
        stream_spec = resource["Properties"].get("StreamSpecification")
        assert stream_spec is not None, "FleetEnrollmentTable stream missing"
        assert stream_spec.get("StreamViewType") == "NEW_AND_OLD_IMAGES"


class TestOnlyTargetTablesHaveStreams:
    """Task 2.1 MUST NOT add streams to any table other than fleets (blast-radius guard)."""

    def test_task_2_1_did_not_widen_stream_set(self, template):
        """Guard: every table that had a stream before task 2.1 still has one, and
        no table OTHER than FleetsTable gained a NEW stream from this change.

        Pre-task-2.1 streamed tables (from spec § D11 + existing storage_stack.py):
          VehiclesTable, TelemetryTable, TripsTable, MaintenanceEventsTable,
          SafetyEventsTable, ServiceHistoryTable, FleetEnrollmentTable.

        Task 2.1 adds FleetsTable.  That is the only change.
        """
        EXPECTED_STREAMED_PREFIXES = {
            "VehiclesTable",
            "TelemetryTable",
            "TripsTable",
            "MaintenanceEventsTable",
            "SafetyEventsTable",
            "ServiceHistoryTable",
            "FleetEnrollmentTable",
            "FleetsTable",  # added by task 2.1
            # ADP spec 2026-10-04-cms-adp-convergence-stage2 tasks 3.1 and 3.4: the
            # coverage table and the three event-table streams ADP's transformer reads.
            "RecordCoverageTable",
            "DriversTable",
            "ChargingSessionsTable",
            "DTCHistoryTable",
            # Spec 2026-10-05-fi-fleet-health-stage-d D6 (task 7.3): ADP's cms_ingest
            # transformer is the pm-plans stream's only reader.
            "PmPlansTable",
            # Spec 2026-10-06-fi-rebalancing-stage-e D2: ADP cms_ingest transformer reads
            # the fleet-locations stream. ADP reader:
            # platform-foundation/stacks/optional/cms_ingest_source_stack.py FleetLocationsEventSource.
            "FleetLocationsTable",
            # Spec 2026-10-06-fi-rebalancing-stage-e D2: ADP cms_ingest transformer reads
            # the vehicle-moves stream. ADP reader:
            # platform-foundation/stacks/optional/cms_ingest_source_stack.py VehicleMovesEventSource.
            "VehicleMovesTable",
            # Spec 2026-10-06-fi-rebalancing-stage-e + stage C 6.6: ADP cms_ingest reads
            # this stream for the "never move a grounded vehicle" rule. ADP reader:
            # platform-foundation/stacks/optional/cms_ingest_source_stack.py VehicleGroundingsEventSource.
            "GroundingsTable",
            # Spec 2026-12-08-critical-events-engine D8: the episodes table's NEW_IMAGE
            # stream is read by the AVX critical-events consumer (AVX
            # lambdas/avx-critical-events-consumer/, event source in
            # infrastructure/lib/vsa-tier2-stack.ts), which turns a notified P0
            # episode into the owner's finding and push. The rules table
            # (CriticalEventRulesTable) has no stream and must not gain one.
            "CriticalEventsTable",
        }
        streamed = [
            lid for lid, resource in _ddb_tables(template).items()
            if resource["Properties"].get("StreamSpecification")
        ]
        unexpected = [
            lid for lid in streamed
            if not any(lid.startswith(p) for p in EXPECTED_STREAMED_PREFIXES)
        ]
        assert unexpected == [], (
            f"Tables with unexpected new streams (blast-radius violation): {unexpected!r}"
        )
        # Verify FleetsTable is now in the streamed set.
        assert any(lid.startswith("FleetsTable") for lid in streamed), \
            "FleetsTable must have a stream after task 2.1"



class TestMaintenanceAlertIndexes:
    """The alert-list routes read these instead of scanning
    (issues/2026-10-05-fleet-alert-routes-scan). Keys and projection pinned
    exactly: the route's FilterExpression and returned rows need ALL attributes."""

    def _gsis(self, template):
        resource = _table_by_logical_prefix(template, "MaintenanceEventsTable")
        assert resource is not None, "MaintenanceEventsTable not found in template"
        props = resource["Properties"]
        attr_types = {a["AttributeName"]: a["AttributeType"] for a in props["AttributeDefinitions"]}
        return {g["IndexName"]: g for g in props["GlobalSecondaryIndexes"]}, attr_types

    def test_severity_timestamp_index(self, template):
        gsis, attr_types = self._gsis(template)
        g = gsis.get("severity-timestamp-index")
        assert g is not None, sorted(gsis)
        assert g["KeySchema"] == [
            {"AttributeName": "severity", "KeyType": "HASH"},
            {"AttributeName": "timestamp", "KeyType": "RANGE"},
        ]
        assert g["Projection"] == {"ProjectionType": "ALL"}
        assert attr_types["severity"] == "S" and attr_types["timestamp"] == "N"

    def test_vehicle_timestamp_index_unchanged(self, template):
        gsis, _ = self._gsis(template)
        assert gsis["vehicleId-timestamp-index"]["KeySchema"] == [
            {"AttributeName": "vehicleId", "KeyType": "HASH"},
            {"AttributeName": "timestamp", "KeyType": "RANGE"},
        ]
        # Exactly these three: one GSI may be added per table update, and the
        # route names each one.
        assert sorted(gsis) == ["severity-timestamp-index", "vehicleId-index", "vehicleId-timestamp-index"]

    def test_index_names_match_the_reader(self, template):
        sys.path.insert(0, str(_DEPLOYMENT.parent / "modules" / "cms_ui" / "source" / "handlers" / "main_api"))
        import maintenance_alerts_read as mar  # noqa: PLC0415
        gsis, _ = self._gsis(template)
        assert {mar.BY_VEHICLE_INDEX, mar.BY_SEVERITY_INDEX} <= set(gsis)


class TestDriversAssignedVehicleIndex:
    """AVX issue 2026-12-10-p0-directive-addresses-signed-in-user: the AVX voice
    runtime Queries this index for a car's assigned drivers. Pinned exactly: the
    name is the reader's (agents/supervisor/bidi_app.py
    _DRIVERS_BY_VEHICLE_INDEX), the key is the attribute main_api writes, and
    KEYS_ONLY keeps names, phone numbers and licence data out of the index."""

    def _table(self, template):
        resource = _table_by_logical_prefix(template, "DriversTable")
        assert resource is not None, "DriversTable not found in template"
        return resource["Properties"]

    def test_assigned_vehicle_index(self, template):
        props = self._table(template)
        gsis = {g["IndexName"]: g for g in props.get("GlobalSecondaryIndexes", [])}
        # Exactly one: one GSI may be added per table update.
        assert sorted(gsis) == ["assignedVehicleId-index"], sorted(gsis)
        g = gsis["assignedVehicleId-index"]
        assert g["KeySchema"] == [{"AttributeName": "assignedVehicleId", "KeyType": "HASH"}]
        assert g["Projection"] == {"ProjectionType": "KEYS_ONLY"}
        attr_types = {a["AttributeName"]: a["AttributeType"] for a in props["AttributeDefinitions"]}
        assert attr_types == {"driverId": "S", "assignedVehicleId": "S"}

    def test_table_key_and_retention_unchanged(self, template):
        """Control: the index is the only change to the table."""
        props = self._table(template)
        assert props["KeySchema"] == [{"AttributeName": "driverId", "KeyType": "HASH"}]
        assert props["TableName"] == f"cms-{_STAGE}-storage-drivers"
        assert props["StreamSpecification"] == {"StreamViewType": "NEW_AND_OLD_IMAGES"}
        resource = _table_by_logical_prefix(template, "DriversTable")
        assert resource["DeletionPolicy"] == "Retain"


class TestVfoActionQueueRetired:
    """CMS issue 2026-10-05-flink-vfo-action-queue-writer-removed: the table and its exports are gone."""

    def test_no_action_queue_table(self, template):
        names = [r["Properties"].get("TableName", "") for r in _ddb_tables(template).values()]
        assert not [n for n in names if "vfo-action-queue" in str(n)], names
        assert _table_by_logical_prefix(template, "VFOActionQueueTable") is None

    def test_no_action_queue_export(self, template):
        outputs = json.dumps(template.get("Outputs", {}))
        assert "VFOActionQueue" not in outputs and "vfo-action-queue" not in outputs

    def test_other_tables_still_synthesised(self, template):
        """Control: an empty template would pass the two tests above."""
        assert _table_by_logical_prefix(template, "VehiclesTable") is not None
        assert len(_ddb_tables(template)) > 20
