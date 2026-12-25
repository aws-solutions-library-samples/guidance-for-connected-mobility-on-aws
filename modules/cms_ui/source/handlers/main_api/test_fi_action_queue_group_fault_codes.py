"""Red tests for fleet-health grouping on live-shaped items.

Spec: .kiro/specs/2026-11-02-fi-group-fault-codes/spec.md
Issue: issues/2026-11-02-fi-fleet-health-groups-merge-faults/report.md
Prompt: ~/.kiro/portfolio/briefings/2026-11-02-prompts.md § 203

Rule being pinned: a fleet-health group's key uses the sorted deduped list of
fault codes derived from parameters:
  * ground_vehicle → parameters.fault_codes (list of DTC strings)
  * book_fleet_service → parameters.needs[*].need_id "fault:<code>" (the line carries only
    need_id, labor_op, description, pay_type; corrected 2026-11-07, issue
    2026-11-07-fi-booking-groups-mix-severities)
  * legacy compat → parameters.fault_code / faultCode (singular)

All items are built in the LIVE shape (never `parameters.fault_code` singular);
the legacy chain exists only for pre-fix test fixtures elsewhere in the suite.

Run from modules/cms_ui/source/handlers/main_api/::

    nice -n 19 python3 -m pytest test_fi_action_queue_group_fault_codes.py -q -p no:cacheprovider
"""
from __future__ import annotations

import os
import sys
import unittest
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_fi_action_queue import (  # noqa: E402
    OPERATOR_A, finding, tables,
)
from test_fi_action_queue_page import get_page  # noqa: E402


# ── Live-shape fixtures (fault_codes list / needs list of dicts) ────────────

def _fh_ground_live(fid, fleet, fault_codes, dealer_id=None, vin=None, **over):
    """Pending ground_vehicle finding in the LIVE AVX shape.

    parameters: {"fault_codes": [...], "vehicle_vin": vin}  (no fault_code singular)
    """
    params = {"fault_codes": list(fault_codes), "vehicle_vin": vin or f"VIN-{fid}"}
    if dealer_id is not None:
        params["dealer_id"] = dealer_id
    rec = {
        "action_kind": "ground_vehicle",
        "target_system": "cms",
        "parameters": params,
        "estimated_value_usd": Decimal("0"),
    }
    return finding(
        fid,
        fleet,
        computed_at="2026-11-02T06:00:00Z",
        finding_kind="fleet.health.grounding",
        agent_id="agent-fi-fleet-health",
        recommended_action=rec,
        **over,
    )


def _fh_book_live(fid, fleet, needs, dealer_id, urgency="urgent", vin=None, **over):
    """Pending book_fleet_service finding in the LIVE AVX shape.

    parameters: {"dealer_id": ..., "urgency": ..., "vehicle_vin": vin, "needs": [...]}
    Each need is a dict: {"need_id": "fault:<code>"|"pm:<task>"|"a2:<kind>", "labor_op",
    "description", "pay_type"} (AVX loop.py `need_lines`, one line per source need).
    """
    params = {
        "dealer_id": dealer_id,
        "urgency": urgency,
        "vehicle_vin": vin or f"VIN-{fid}",
        "needs": list(needs),
    }
    rec = {
        "action_kind": "book_fleet_service",
        "target_system": "dms",
        "parameters": params,
        "estimated_value_usd": Decimal("0"),
    }
    return finding(
        fid,
        fleet,
        computed_at="2026-11-02T06:00:00Z",
        finding_kind="fleet.health.service",
        agent_id="agent-fi-fleet-health",
        recommended_action=rec,
        **over,
    )


def _fault_need(code):
    """A fault line of `parameters.needs` as AVX writes it (`agents/fi_fleet_health/loop.py`,
    `need_lines`): the code is only in `need_id`. Corrected 2026-11-07: this fixture used to carry
    `kind`/`code` (AVX's internal need and `health.need` evidence shape), which no booking
    action has, so the 2026-11-02 rule passed here and keyed every live booking on no codes
    (issue 2026-11-07-fi-booking-groups-mix-severities)."""
    return {"need_id": f"fault:{code}", "labor_op": "LAB-HVILK-01", "description": code,
            "pay_type": "customer_pay"}


def _pm_need(task_code):
    return {"need_id": f"pm:{task_code}", "labor_op": "LAB-SUS-03", "description": task_code,
            "pay_type": "customer_pay"}


# ── Tests ────────────────────────────────────────────────────────────────────


class TestGroupFaultCodesLiveShape(unittest.TestCase):
    """Fleet-health groups must key on the fault codes the item names (live shape)."""

    # 1. ground_vehicle live shape (fault_codes list) splits groups by fault
    def test_ground_vehicle_live_shape_splits_by_fault_codes(self):
        """Two groundings with fault_codes=['P0A0D'] and two with ['P0AA6'], same
        fleet and (empty) location, make TWO fleet_health groups, not one."""
        rows = [
            _fh_ground_live("G-A0D-1", "FLEET-A", ["P0A0D"]),
            _fh_ground_live("G-A0D-2", "FLEET-A", ["P0A0D"]),
            _fh_ground_live("G-AA6-1", "FLEET-A", ["P0AA6"]),
            _fh_ground_live("G-AA6-2", "FLEET-A", ["P0AA6"]),
        ]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        fh = [g for g in (body.get("groups") or []) if g.get("groupType") == "fleet_health"]
        self.assertEqual(
            len(fh), 2,
            "live-shape groundings with distinct fault_codes must form separate groups "
            "(got %d; keys=%r)" % (len(fh), [g.get("key") for g in fh]),
        )
        by_codes = {tuple(g.get("faultCodes") or []): set(g["memberIds"]) for g in fh}
        self.assertEqual(
            by_codes.get(("P0A0D",)), {"G-A0D-1", "G-A0D-2"},
            "P0A0D group must contain exactly its P0A0D members; got %r" % (by_codes,),
        )
        self.assertEqual(
            by_codes.get(("P0AA6",)), {"G-AA6-1", "G-AA6-2"},
            "P0AA6 group must contain exactly its P0AA6 members; got %r" % (by_codes,),
        )

    # 2. book_fleet_service live shape splits by fault code in needs
    def test_book_fleet_service_live_shape_splits_by_fault_code_in_needs(self):
        """Two bookings whose fault need is P0A0D and two whose fault need is P0AA6,
        same dealer, make TWO groups keyed by the fault code."""
        rows = [
            _fh_book_live("B-A0D-1", "FLEET-A", [_fault_need("P0A0D")], "dealer-portland"),
            _fh_book_live("B-A0D-2", "FLEET-A", [_fault_need("P0A0D")], "dealer-portland"),
            _fh_book_live("B-AA6-1", "FLEET-A", [_fault_need("P0AA6")], "dealer-portland"),
            _fh_book_live("B-AA6-2", "FLEET-A", [_fault_need("P0AA6")], "dealer-portland"),
        ]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        fh = [g for g in (body.get("groups") or []) if g.get("groupType") == "fleet_health"]
        self.assertEqual(
            len(fh), 2,
            "live-shape bookings with distinct fault-need codes must form separate "
            "groups (got %d; keys=%r)" % (len(fh), [g.get("key") for g in fh]),
        )
        by_codes = {tuple(g.get("faultCodes") or []): set(g["memberIds"]) for g in fh}
        self.assertEqual(by_codes.get(("P0A0D",)), {"B-A0D-1", "B-A0D-2"})
        self.assertEqual(by_codes.get(("P0AA6",)), {"B-AA6-1", "B-AA6-2"})

    # 3. multi-fault-need bookings group by sorted tuple
    def test_book_fleet_service_multi_fault_needs_group_by_sorted_tuple(self):
        """A booking with [P0AA6, P0A0D] fault needs groups with another whose fault
        needs are [P0A0D, P0AA6] (same key: 'P0A0D|P0AA6'), and does NOT group with a
        booking whose only fault need is P0A0D."""
        rows = [
            _fh_book_live("B-TWO-1", "FLEET-A",
                          [_fault_need("P0AA6"), _fault_need("P0A0D")], "dealer-portland"),
            _fh_book_live("B-TWO-2", "FLEET-A",
                          [_fault_need("P0A0D"), _fault_need("P0AA6")], "dealer-portland"),
            _fh_book_live("B-ONE-1", "FLEET-A",
                          [_fault_need("P0A0D")], "dealer-portland"),
            _fh_book_live("B-ONE-2", "FLEET-A",
                          [_fault_need("P0A0D")], "dealer-portland"),
        ]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        fh = [g for g in (body.get("groups") or []) if g.get("groupType") == "fleet_health"]
        self.assertEqual(
            len(fh), 2,
            "multi-fault booking must share a group only with items naming the exact "
            "same fault-code set (got %d; keys=%r)"
            % (len(fh), [g.get("key") for g in fh]),
        )
        by_codes = {tuple(g.get("faultCodes") or []): set(g["memberIds"]) for g in fh}
        self.assertEqual(
            by_codes.get(("P0A0D", "P0AA6")), {"B-TWO-1", "B-TWO-2"},
            "two multi-fault bookings must group under sorted-tuple key; got %r" % (by_codes,),
        )
        self.assertEqual(
            by_codes.get(("P0A0D",)), {"B-ONE-1", "B-ONE-2"},
            "single-fault bookings must stay in their own single-code group; got %r"
            % (by_codes,),
        )

    # 4. booking with fault + pm needs still groups by fault codes only
    def test_booking_mixes_fault_and_pm_needs_keyed_only_by_fault_codes(self):
        """Two bookings with the same fault need (P0A0D) but different pm needs still
        group together; the group's faultCodes is ['P0A0D']."""
        rows = [
            _fh_book_live(
                "B-MIX-1", "FLEET-A",
                [_fault_need("P0A0D"), _pm_need("PM-OIL-01")], "dealer-portland",
            ),
            _fh_book_live(
                "B-MIX-2", "FLEET-A",
                [_fault_need("P0A0D"), _pm_need("PM-TIRE-02")], "dealer-portland",
            ),
        ]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        fh = [g for g in (body.get("groups") or []) if g.get("groupType") == "fleet_health"]
        self.assertEqual(
            len(fh), 1,
            "bookings sharing fault codes but differing in non-fault needs must share "
            "a group (got %d)" % len(fh),
        )
        self.assertEqual(fh[0].get("faultCodes"), ["P0A0D"],
                         "faultCodes must list only the fault-kind need codes; got %r"
                         % (fh[0].get("faultCodes"),))
        self.assertEqual(set(fh[0]["memberIds"]), {"B-MIX-1", "B-MIX-2"})

    # 5. live-shape equivalent of the existing singular-fault_code test
    def test_fleet_health_groups_differ_only_by_fault_codes_live_shape(self):
        """Live-shape mirror of test_fleet_health_groups_differ_only_by_fault_code
        (which exercises the legacy singular parameters.fault_code). After the fix,
        the live shape must split into separate groups too."""
        rows = [
            _fh_ground_live("G-P0128-A", "FLEET-A", ["P0128"]),
            _fh_ground_live("G-P0128-B", "FLEET-A", ["P0128"]),
            _fh_ground_live("G-P0456-A", "FLEET-A", ["P0456"]),
            _fh_ground_live("G-P0456-B", "FLEET-A", ["P0456"]),
        ]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        fh = [g for g in (body.get("groups") or []) if g.get("groupType") == "fleet_health"]
        self.assertEqual(len(fh), 2,
                         "live-shape groups differing only by fault_codes must be "
                         "separate")

    # 6. no derivable fault code → single bucket per (location, action_kind)
    def test_fleet_health_no_fault_code_derivable_single_bucket(self):
        """Bookings whose only needs are agent2_finding/pm_task (no fault-kind need)
        still group by (location, action_kind) with faultCodes=[]."""
        a2 = {"need_id": "a2:health.battery", "labor_op": "LAB-ELE-07", "description": "battery",
              "pay_type": "customer_pay"}
        rows = [
            _fh_book_live("B-A2-1", "FLEET-A", [a2], "dealer-portland"),
            _fh_book_live("B-A2-2", "FLEET-A", [a2], "dealer-portland"),
        ]
        body = get_page(OPERATOR_A, tables(rows), limit=100)
        fh = [g for g in (body.get("groups") or []) if g.get("groupType") == "fleet_health"]
        self.assertEqual(len(fh), 1,
                         "no-fault bookings sharing (dealer, action_kind) must still "
                         "group together (got %d)" % len(fh))
        self.assertEqual(fh[0].get("faultCodes"), [],
                         "no-derivable-fault-codes group must emit faultCodes=[]; got %r"
                         % (fh[0].get("faultCodes"),))
        self.assertEqual(set(fh[0]["memberIds"]), {"B-A2-1", "B-A2-2"})


if __name__ == "__main__":
    unittest.main()
