"""FI queue items name their fleet: `fleetId` — spec 2026-10-30-fi-queue-tile-approve, T1.1.

Spec: .kiro/specs/2026-10-30-fi-queue-tile-approve/spec.md Decision 5, Constraints.

Properties (RED on 21379291a, where items carry no `fleetId`):
  * Every item of view=top, view=full and view=page carries `fleetId` equal to the
    Findings partition (`fleet_id`) it was read from — for an admin on all fleets, where
    no fleet was requested, so the request cannot supply it (mutation B1).
  * The partition, not `scope.fleet_id`: a row whose scope names another fleet, or none,
    still reports its partition.
  * A caller scoped to one fleet sees only that fleet's id; an explicit `fleetId` request
    returns that fleet's id on every item.
  * No other key of an item changes: the key set equals the base set plus `fleetId`.

Run from modules/cms_ui/source/handlers/main_api/::

    python -m pytest test_fi_item_fleet_id.py -q -p no:cacheprovider
"""
from __future__ import annotations

import os
import sys
import unittest
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_fi_action_queue import (  # noqa: E402
    ADMIN, OPERATOR_A, OPERATOR_B, finding, tables, get_queue,
)

# The item keys on 21379291a (queue_item), pinned so an unrelated key change shows here.
BASE_ITEM_KEYS = frozenset({
    "agentId", "agentVersion", "autoApprovable", "computedAt", "confidence", "decision", "detail",
    "disclosureTxt", "errorStatus", "evidence", "evidenceTotal", "expiresAt", "feature", "findingId",
    "findingKind", "headline", "informational", "location", "operatorRequiredReason", "queueStatus",
    "recommendedAction", "severity", "statusReason", "vin",
})

VIEWS = ("top", "full", "page")


def _rows():
    """Two fleets; one row's scope names another fleet, one row's scope names none."""
    return [
        finding("F-A1", "FLEET-A"),
        finding("F-A2", "FLEET-A", scope={"fleet_id": "FLEET-B", "vin": "MRDN0000000000021"}),
        finding("F-B1", "FLEET-B"),
        finding("F-B2", "FLEET-B", scope={"vin": "MRDN0000000000022"},
                recommended_action={"action_kind": "ground_vehicle", "target_system": "cms",
                                    "parameters": {}, "estimated_value_usd": None},
                finding_kind="fleet.health.p0", agent_id="agent-fi-fleet-health",
                computed_at="2026-10-03T14:30:00Z"),
    ]


PARTITION = {"F-A1": "FLEET-A", "F-A2": "FLEET-A", "F-B1": "FLEET-B", "F-B2": "FLEET-B"}


def _items(caller, view, **query):
    status, body = get_queue(caller, tables(findings=_rows()), view=view, **query)
    assert status == 200, (view, status, body)
    return body["items"]


class TestEveryItemNamesItsPartition(unittest.TestCase):
    def test_admin_all_fleets_each_view(self):
        for view in VIEWS:
            with self.subTest(view=view):
                items = _items(ADMIN, view)
                self.assertTrue(items, f"{view}: fixture must yield items")
                got = {i["findingId"]: i.get("fleetId", "<missing>") for i in items}
                want = {fid: PARTITION[fid] for fid in got}
                self.assertEqual(got, want)

    def test_partition_wins_over_scope_fleet(self):
        for view in VIEWS:
            with self.subTest(view=view):
                by_id = {i["findingId"]: i for i in _items(ADMIN, view)}
                self.assertIn("F-A2", by_id, f"{view}: the scope-mismatch row must be listed")
                self.assertEqual(by_id["F-A2"].get("fleetId"), "FLEET-A")


class TestScopedCallers(unittest.TestCase):
    def test_operator_sees_only_own_fleet_id(self):
        for c, fleet in ((OPERATOR_A, "FLEET-A"), (OPERATOR_B, "FLEET-B")):
            for view in VIEWS:
                with self.subTest(fleet=fleet, view=view):
                    items = _items(c, view)
                    self.assertTrue(items)
                    self.assertEqual({i.get("fleetId") for i in items}, {fleet})

    def test_admin_requesting_one_fleet(self):
        for view in VIEWS:
            with self.subTest(view=view):
                items = _items(ADMIN, view, fleetId="FLEET-B")
                self.assertTrue(items)
                self.assertEqual({i.get("fleetId") for i in items}, {"FLEET-B"})


class TestNoOtherKeyChanges(unittest.TestCase):
    def test_item_key_set_is_base_plus_fleet_id(self):
        for view in VIEWS:
            with self.subTest(view=view):
                for item in _items(ADMIN, view):
                    keys = BASE_ITEM_KEYS | {"fleetId"}
                    # Spec 2026-11-02-fi-ground-book-return D2: view=page (Group 2) and view=top
                    # (Group 4) add pairedBooking to pending fleet-health groundings only (pinned
                    # in test_fi_ground_book.py, test_fi_ground_book_top.py).
                    rec = item.get("recommendedAction") or {}
                    if (view in ("page", "top") and item.get("queueStatus") == "pending"
                            and item.get("agentId") == "agent-fi-fleet-health"
                            and rec.get("actionKind") == "ground_vehicle"):
                        keys = keys | {"pairedBooking"}
                    self.assertEqual(frozenset(item), keys, item["findingId"])


if __name__ == "__main__":
    unittest.main()
