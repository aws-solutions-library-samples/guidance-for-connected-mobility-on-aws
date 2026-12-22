"""T4.1 — maintenance-alerts route fleet filter: scope check with empty-set mutation.

Spec `.kiro/specs/2026-10-26-fi-screens-fix-batch`, Group 4 T4.1.

The route at GET /api/v1/maintenance-alerts already accepts `fleetId` and scopes
reads to the caller's vehicle set (see TestMaintenanceAlertList in
test_fleet_scope_second_pass.py). This file:

  1. Pins the exact empty-set-allowlist gate: a scoped caller with no vehicles in
     scope MUST receive an empty list and MUST NOT trigger a DynamoDB query. The
     mutation (replacing `vehicle_ids is not None` with `vehicle_ids`) makes
     vehicle_ids=[] falsy → falls through to the severity-index (unscoped) read
     → returns all alerts → the test FAILS.

  2. Pins the UI callsite contract: the ServiceDashboard `fetchAlerts` function
     MUST include `fleetId=<id>` in the maintenance-alerts URL when a fleet is
     selected. This is a source-analysis assertion and FAILS against current HEAD
     because `fetchAlerts` currently calls `/api/v1/maintenance-alerts?limit=500`
     without a fleetId parameter.

RED against current HEAD: test_ui_passes_fleetid_when_fleet_selected FAILS
because the source does not contain a `fleetId` in the maintenance-alerts URL.

After T4.1:
  - ServiceDashboard.fetchAlerts passes fleetId when one is selected.
  - The empty-set mutation test (test_empty_vehicle_ids_returns_nothing) passes
    and catches the mutation.
"""

from __future__ import annotations

import json
import os
import sys
import unittest

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

import test_fleet_scope_second_pass as fs2  # noqa: E402  (stubs boto3, imports index)

import index  # noqa: E402


FLEET_FILTER_PATH = os.path.normpath(os.path.join(
    SCRIPT_DIR,
    "../../frontend/src/components/alerts/maintenance/ServiceDashboard.tsx",
))

MAINT = fs2.MAINT
OPERATOR_A = fs2.OPERATOR_A
NO_FLEETS = fs2.NO_FLEETS
ADMIN = fs2.ADMIN


def _call(claims, qs=None, tables=None):
    tables = tables or fs2._Tables()
    event = {
        "httpMethod": "GET",
        "path": "/api/v1/maintenance-alerts",
        "body": None,
        "requestContext": {"authorizer": {"claims": claims}},
        "queryStringParameters": qs or {},
        "pathParameters": None,
        "headers": {},
    }
    from unittest.mock import patch
    with patch.dict(os.environ, fs2.ENV), \
            patch.object(index, "dynamodb", tables.dynamo()), \
            patch.object(index, "_get_redis", return_value=None):
        resp = index.handler(event, {})
    return resp["statusCode"], json.loads(resp["body"]), tables


class TestMaintenanceAlertsFleetFilterScope(unittest.TestCase):
    """Pins the empty-set-allowlist gate on the maintenance-alerts route.

    Mutation target: in index.py, changing `if vehicle_ids is not None:` to
    `if vehicle_ids:` turns vehicle_ids=[] (falsy) into the unscoped path
    (severity partitions), returning all alerts. This test catches that mutation.
    """

    def test_empty_vehicle_ids_returns_nothing_and_reads_nothing(self):
        """Scoped caller with no fleet memberships → [] vehicle_ids → 0 alerts, 0 reads.

        Empty set is NOT the same as None (unscoped). The gate MUST use
        `is not None`, not a truthy check, so an empty list doesn't fall
        through to the global severity-partition read.

        This is the empty-set-allowlist mutation test. If the gate in index.py
        is changed to `if vehicle_ids:` (truthy), this test FAILS because a
        caller with no vehicles would receive every alert in the table.
        """
        tables = fs2._Tables()
        status, body, t = _call(NO_FLEETS, tables=tables)

        self.assertEqual(status, 200, body)
        self.assertEqual(body["alerts"], [],
                         "Caller with no fleets must receive an empty alert list")
        self.assertEqual(body["total"], 0,
                         "Caller with no fleets must receive total=0")

        # Neither the alert table nor the summary table must be queried.
        t.maint.scan.assert_not_called()
        t.maint.query.assert_not_called()

    def test_scoped_caller_sees_only_their_fleet_alerts(self):
        """A fleet-A caller sees only fleet-A alerts (vehicleId=VEH-A-1), not fleet-B."""
        _, body, _ = _call(OPERATOR_A)
        alert_ids = {a["alertId"] for a in body["alerts"]}
        self.assertIn("M-A", alert_ids)
        self.assertNotIn("M-B", alert_ids,
                         "Caller scoped to FLEET-A must not see FLEET-B alert")
        self.assertNotIn("M-C", alert_ids)

    def test_naming_another_fleet_is_denied(self):
        """A fleet-A caller naming fleet-B is denied before any read."""
        tables = fs2._Tables()
        status, _, t = _call(OPERATOR_A, qs={"fleetId": "FLEET-B"}, tables=tables)
        self.assertEqual(status, 403)
        t.maint.scan.assert_not_called()
        t.maint.query.assert_not_called()

    def test_admin_can_name_any_fleet(self):
        """Admin naming fleet-A sees only fleet-A alerts."""
        _, body, _ = _call(ADMIN, qs={"fleetId": "FLEET-A"})
        alert_ids = {a["alertId"] for a in body["alerts"]}
        self.assertIn("M-A", alert_ids)
        self.assertNotIn("M-B", alert_ids)

    def test_empty_vehicle_ids_mutation_is_caught(self):
        """Documents the mutation that this test catches.

        Mutation: change `if vehicle_ids is not None:` to `if vehicle_ids:`.
        With vehicle_ids=[], `if []:` is False → falls to severity-partition
        (unscoped) read → returns ALL alerts including FLEET-B's.
        This test fails when that mutation is applied.
        """
        # Call as a caller with no fleet memberships.
        _, body, _ = _call(NO_FLEETS)
        # With the mutation applied, body["alerts"] would contain MAINT rows
        # from other fleets (M-B, M-C, M-GHOST, …).
        # Without the mutation, body["alerts"] is [].
        self.assertEqual(
            body["alerts"], [],
            "If this fails, the empty-set mutation has been applied: "
            "vehicle_ids=[] fell through to the unscoped severity-partition read.",
        )


class TestMaintenanceAlertsFleetFilterUICallsite(unittest.TestCase):
    """Pins the ServiceDashboard.fetchAlerts UI callsite contract.

    After T4.1, the fetchAlerts function in ServiceDashboard.tsx MUST pass
    fleetId in the maintenance-alerts URL when a fleet is selected.

    RED against current HEAD: the URL is
      `/api/v1/maintenance-alerts?limit=500`
    without any fleetId parameter.
    """

    def _read_source(self) -> str:
        with open(FLEET_FILTER_PATH, encoding="utf-8") as f:
            return f.read()

    def test_ui_passes_fleetid_when_fleet_selected(self):
        """fetchAlerts URL includes fleetId when a fleet is selected.

        FAILS now: fetchAlerts calls `/api/v1/maintenance-alerts?limit=500`
        without fleetId. After T4.1 the URL contains fleetId.
        """
        source = self._read_source()
        # After T4.1 the maintenance-alerts fetch includes fleetId.
        # We allow any of the common patterns:
        #   `fleetId=${fleetId}`
        #   `fleetId=` + (template literal or concatenation)
        # The pattern must appear adjacent to `/api/v1/maintenance-alerts`.
        has_fleet_id_in_alerts_fetch = (
            "maintenance-alerts" in source and
            (
                "fleetId=${fleetId}" in source or
                "fleetId=`" in source or
                "&fleetId=" in source or
                "fleetId=${encodeURIComponent" in source or
                # Allow any form where fleetId appears as a query param
                "maintenance-alerts?" in source and "fleetId" in source
            )
        )
        # Specifically check that the maintenance-alerts call site references fleetId.
        # We look for the pattern near the fetch call.
        lines = source.split("\n")
        alerts_fetch_lines = [
            l for l in lines
            if "maintenance-alerts" in l and "authFetch" in l
        ]
        has_fleet_in_fetch_line = any(
            "fleetId" in l for l in alerts_fetch_lines
        )
        # Also check for a nearby conditional that appends fleetId
        alerts_region_lines = []
        for i, l in enumerate(lines):
            if "maintenance-alerts" in l and "authFetch" in l:
                # Grab the surrounding ±5 lines
                start = max(0, i - 5)
                end = min(len(lines), i + 5)
                alerts_region_lines.extend(lines[start:end])
        has_fleet_near_fetch = any("fleetId" in l for l in alerts_region_lines)

        self.assertTrue(
            has_fleet_in_fetch_line or has_fleet_near_fetch,
            "Expected fetchAlerts to pass fleetId in the maintenance-alerts URL. "
            f"Fetch lines found: {alerts_fetch_lines!r}",
        )


if __name__ == "__main__":
    unittest.main()
