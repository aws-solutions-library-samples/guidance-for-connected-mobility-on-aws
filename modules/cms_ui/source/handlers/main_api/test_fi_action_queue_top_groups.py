"""FI Action Queue ``view=top``: repeated recommendations grouped as Recommendations groups them.

Spec .kiro/specs/2026-11-02-fi-tile-groups (D1-D3). The overview tile reads ``view=top``; it
must group with the SAME rule ``view=page`` uses (``_compute_page_groups``), one row per group,
before the 25-row cut.

Run from ``modules/cms_ui/source/handlers/main_api/``::

    nice -n 19 python3 -m pytest test_fi_action_queue_top_groups.py -q -p no:cacheprovider
"""
from __future__ import annotations

import os
import sys
import unittest
from decimal import Decimal

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

from test_fi_action_queue import (  # noqa: E402  (stubs set up there)
    ADMIN, OPERATOR_A, finding, tables, get_queue, q,
)
from test_fi_action_queue_page import _fh, _recall  # noqa: E402

DISC_A = "Stop driving now.  Book service before the next trip."
DISC_B = "Grounding takes the vehicle off the road."


def _top(c, ddb, **query):
    status, body = get_queue(c, ddb, view="top", **query)
    assert status == 200, (status, body)
    return body


def _page_groups(c, rows, **query):
    status, body = get_queue(c, tables(rows), view="page", **query)
    assert status == 200, (status, body)
    return body["groups"] or []


def _fhv(fid, fleet, fault, loc, vin, *, severity="p0", computed_at="2026-10-27T06:00:00Z",
         action_kind="book_fleet_service", dealer_id="dealer-portland", disclosure=None,
         value=None):
    over = dict(severity=severity, scope={"fleet_id": fleet, "vin": vin})
    if disclosure is not None:
        over["disclosure_txt"] = disclosure
    row = _fh(fid, fleet, fault, loc, action_kind=action_kind, dealer_id=dealer_id, **over)
    row["computed_at"] = computed_at
    if value is not None:
        row["recommended_action"]["estimated_value_usd"] = Decimal(str(value))
    return row


def _cost(fid, severity, computed_at, fleet="FLEET-A"):
    return finding(fid, fleet, severity=severity, computed_at=computed_at)


def _fault_corpus():
    """30 cars with one critical fault at one dealer, 2 cars with another fault, and 6 cost items."""
    rows = [_fhv(f"FH-P0A0D-{n:02d}", "FLEET-A", "P0A0D", "dealer-portland", f"MRDNP0A0D{n:08d}",
                 computed_at=f"2026-10-27T06:{59 - n:02d}:00Z", disclosure=DISC_A)
            for n in range(30)]
    rows += [_fhv(f"FH-C1234-{n}", "FLEET-A", "C1234", "dealer-portland", f"MRDNC1234{n:08d}",
                  severity="attention", computed_at=f"2026-10-27T05:{50 - n:02d}:00Z")
             for n in range(2)]
    rows += [_cost(f"COST-{n}", "attention", f"2026-10-03T14:{30 - n:02d}:00Z") for n in range(6)]
    return rows


class TestTopGroupsRows(unittest.TestCase):
    """D2: one row per group, in priority order, then the cut."""

    def setUp(self):
        self.body = _top(OPERATOR_A, tables(_fault_corpus()))
        self.items = self.body["items"]

    def test_one_row_for_the_30_car_fault(self):
        p0a0d = [i for i in self.items if i["findingId"].startswith("FH-P0A0D")]
        self.assertEqual(len(p0a0d), 1, [i["findingId"] for i in self.items])
        self.assertEqual(p0a0d[0]["group"]["count"], 30)
        self.assertEqual(p0a0d[0]["group"]["vehicleCount"], 30)

    def test_other_recommendations_now_reach_the_tile(self):
        ids = [i["findingId"] for i in self.items]
        # 1 group row + 1 group row (C1234, 2 cars) + 6 cost rows = 8 rows, all on the tile.
        self.assertEqual(len(ids), 8, ids)
        self.assertEqual(sum(1 for i in ids if i.startswith("COST-")), 6)

    def test_different_faults_at_one_dealer_stay_separate_groups(self):
        groups = [i["group"] for i in self.items if "group" in i]
        self.assertEqual(sorted(g["count"] for g in groups), [2, 30])

    def test_lead_is_first_in_priority_then_newest_order(self):
        lead = next(i for i in self.items if i["findingId"].startswith("FH-P0A0D"))
        self.assertEqual(lead["findingId"], "FH-P0A0D-00")  # newest of the 30
        self.assertEqual(self.items[0]["findingId"], "FH-P0A0D-00")  # critical first

    def test_member_ids_cover_every_member(self):
        lead = next(i for i in self.items if i["findingId"].startswith("FH-P0A0D"))
        self.assertEqual(set(lead["group"]["memberIds"]), {f"FH-P0A0D-{n:02d}" for n in range(30)})

    def test_members_name_each_member_vin(self):
        lead = next(i for i in self.items if i["findingId"].startswith("FH-P0A0D"))
        self.assertEqual({(m["findingId"], m["vin"]) for m in lead["group"]["members"]},
                         {(f"FH-P0A0D-{n:02d}", f"MRDNP0A0D{n:08d}") for n in range(30)})

    def test_single_rows_carry_no_group_key(self):
        for i in self.items:
            if i["findingId"].startswith("COST-"):
                self.assertNotIn("group", i)

    def test_items_total_still_counts_awaiting_items(self):
        self.assertEqual(self.body["itemsTotal"], 38)
        self.assertEqual(self.body["summary"]["awaitingDecision"], 38)

    def test_items_total_counts_superseded_recall_attempts_as_summary_does(self):
        rows = [_recall("R1", "FLEET-A", "MRD-1", "dealer-x", "V1", attempt=1),
                _recall("R1b", "FLEET-A", "MRD-1", "dealer-x", "V1", attempt=2),
                _recall("R2", "FLEET-A", "MRD-1", "dealer-x", "V2")]
        body = _top(OPERATOR_A, tables(rows))
        self.assertEqual(body["summary"]["awaitingDecision"], 3)
        self.assertEqual(body["itemsTotal"], body["summary"]["awaitingDecision"])


class TestTopMovePairs(unittest.TestCase):
    """Review cycle 1 W2: move pairs group as on Rebalancing actions; gap pairs stay off the tile."""

    @staticmethod
    def _move(fid, from_loc, to_loc):
        rec = {"action_kind": "move_vehicles", "target_system": "cms",
               "parameters": {"from_location_id": from_loc, "to_location_id": to_loc,
                              "vehicle_vins": ["VIN001"]},
               "estimated_value_usd": Decimal("25")}
        return finding(fid, "FLEET-A", computed_at="2026-10-27T06:00:00Z",
                       finding_kind="fleet.rebalance.move", agent_id="agent-fi-rebalancing",
                       recommended_action=rec,
                       location={"from_location_id": from_loc, "to_location_id": to_loc})

    @staticmethod
    def _gap(fid, location_id):
        from test_fi_action_queue import DROP
        return finding(fid, "FLEET-A", computed_at="2026-10-27T06:00:00Z",
                       finding_kind="fleet.rebalance.gap", agent_id="agent-fi-rebalancing",
                       location={"location_id": location_id}, recommended_action=DROP)

    def test_move_pair_is_one_row_matching_page_and_gaps_stay_off(self):
        rows = [self._move("MV1", "L1", "L2"), self._move("MV2", "L1", "L2"),
                self._gap("GP1", "L9"), self._gap("GP2", "L9")]
        top = _top(OPERATOR_A, tables(rows))
        page = _page_groups(OPERATOR_A, rows)
        page_moves = {g["key"]: set(g["memberIds"]) for g in page if g["groupType"] == "move_pair"
                      and set(g["memberIds"]) <= {"MV1", "MV2"}}
        self.assertEqual(page_moves, {"L1\0L2": {"MV1", "MV2"}})
        self.assertEqual(len(top["items"]), 1, [i["findingId"] for i in top["items"]])
        g = top["items"][0]["group"]
        self.assertEqual((g["groupType"], g["key"], g["count"], g["vehicleCount"]),
                         ("move_pair", "L1\0L2", 2, None))
        self.assertAlmostEqual(g["estimatedValueUsd"], 50.0)
        # The informational gap pair is a page group but never a tile row.
        self.assertTrue(any(set(pg["memberIds"]) == {"GP1", "GP2"} for pg in page))
        self.assertNotIn("GP1", [m for i in top["items"] for m in i.get("group", {}).get("memberIds", [])])


class TestTopGroupsMatchPage(unittest.TestCase):
    """D1: the same rule as view=page, so the tile's counts match Recommendations."""

    def _assert_parity(self, rows, caller=OPERATOR_A):
        top = _top(caller, tables(rows))
        top_groups = {(i["group"]["groupType"], i["group"]["key"]): set(i["group"]["memberIds"])
                      for i in top["items"] if "group" in i}
        page = _page_groups(caller, rows)
        page_groups = {}
        for g in page:
            key = g.get("key")
            if g["groupType"] == "recall_booking":
                key = f"{g['campaignId']}\0{'' if g['dealerId'] is None else g['dealerId']}"
            page_groups[(g["groupType"], key)] = set(g["memberIds"])
        self.assertEqual(top_groups, page_groups)
        return top

    def test_fleet_health_parity(self):
        self._assert_parity(_fault_corpus())

    def test_parity_with_location_and_kind_variants(self):
        rows = [
            _fhv("A1", "FLEET-A", "P0A0D", "loc-1", "V1"),
            _fhv("A2", "FLEET-A", "P0A0D", "loc-1", "V2"),
            _fhv("B1", "FLEET-A", "P0A0D", "loc-2", "V3"),   # other location: own group
            _fhv("B2", "FLEET-A", "P0A0D", "loc-2", "V4"),
            _fhv("C1", "FLEET-A", "P0A0D", "loc-1", "V5", action_kind="ground_vehicle"),
            _fhv("C2", "FLEET-A", "P0A0D", "loc-1", "V6", action_kind="ground_vehicle"),
            _fhv("D1", "FLEET-A", "P0420", "loc-1", "V7"),   # lone: not a group
        ]
        top = self._assert_parity(rows)
        self.assertEqual(sum(1 for i in top["items"] if "group" in i), 3)
        self.assertIn("D1", [i["findingId"] for i in top["items"] if "group" not in i])

    def test_recall_parity_with_dedup(self):
        rows = [
            _recall("R1", "FLEET-A", "MRD-1", "dealer-x", "V1", attempt=1),
            _recall("R1b", "FLEET-A", "MRD-1", "dealer-x", "V1", attempt=2),  # replaces R1
            _recall("R2", "FLEET-A", "MRD-1", "dealer-x", "V2"),
            _recall("R3", "FLEET-A", "MRD-1", "dealer-y", "V3"),
            _recall("R4", "FLEET-A", "MRD-1", "dealer-y", "V4"),
        ]
        top = self._assert_parity(rows)
        ids = [i["findingId"] for i in top["items"]]
        self.assertNotIn("R1", ids)
        g = next(i["group"] for i in top["items"] if i.get("group", {}).get("key") == "MRD-1\0dealer-x")
        self.assertEqual(g["groupType"], "recall_booking")
        self.assertEqual(g["vehicleCount"], 2)

    def test_parity_across_fleets_for_an_unscoped_caller(self):
        rows = [_fhv("A1", "FLEET-A", "P0A0D", "loc-1", "V1"),
                _fhv("B1", "FLEET-B", "P0A0D", "loc-1", "V2")]
        top = self._assert_parity(rows, caller=ADMIN)
        g = next(i["group"] for i in top["items"] if "group" in i)
        self.assertEqual(g["fleetIds"], ["FLEET-A", "FLEET-B"])


class TestTopGroupFields(unittest.TestCase):
    """D3: the fields the tile needs to show and approve a group."""

    def test_disclosures_are_the_page_groups_texts_verbatim(self):
        rows = [_fhv("A1", "FLEET-A", "P0A0D", "loc-1", "V1", disclosure=DISC_A),
                _fhv("A2", "FLEET-A", "P0A0D", "loc-1", "V2", disclosure=DISC_B),
                _fhv("A3", "FLEET-A", "P0A0D", "loc-1", "V3", disclosure=DISC_A)]
        g = next(i["group"] for i in _top(OPERATOR_A, tables(rows))["items"] if "group" in i)
        self.assertEqual(g["disclosureTxt"], [DISC_A, DISC_B])

    def test_action_kind_and_dealer_ids(self):
        rows = [_fhv("A1", "FLEET-A", "P0A0D", "loc-1", "V1", dealer_id="dealer-portland"),
                _fhv("A2", "FLEET-A", "P0A0D", "loc-1", "V2", dealer_id=None)]
        g = next(i["group"] for i in _top(OPERATOR_A, tables(rows))["items"] if "group" in i)
        self.assertEqual(g["actionKind"], "book_fleet_service")
        self.assertEqual(g["dealerIds"], ["dealer-portland", None])

    def test_estimated_value_is_the_members_sum(self):
        rows = [_fhv("A1", "FLEET-A", "P0A0D", "loc-1", "V1", value="12.5"),
                _fhv("A2", "FLEET-A", "P0A0D", "loc-1", "V2", value="40")]
        g = next(i["group"] for i in _top(OPERATOR_A, tables(rows))["items"] if "group" in i)
        self.assertAlmostEqual(g["estimatedValueUsd"], 52.5)

    def test_group_row_is_otherwise_the_lead_item(self):
        rows = [_fhv("A1", "FLEET-A", "P0A0D", "loc-1", "V1", computed_at="2026-10-27T06:10:00Z"),
                _fhv("A2", "FLEET-A", "P0A0D", "loc-1", "V2", computed_at="2026-10-27T06:20:00Z")]
        row = next(i for i in _top(OPERATOR_A, tables(rows))["items"] if "group" in i)
        self.assertEqual(row["findingId"], "A2")
        self.assertEqual(row["feature"], "fleet-health")
        self.assertEqual(row["recommendedAction"]["actionKind"], "book_fleet_service")


class TestTopCutCountsRows(unittest.TestCase):
    """D2: the 25-row cut counts rows, not members."""

    def test_25_rows_after_grouping(self):
        rows = [_fhv(f"G{n:02d}-{m}", "FLEET-A", f"P{n:04d}", "loc-1", f"V{n:02d}{m}",
                     computed_at=f"2026-10-27T06:{59 - n:02d}:0{m}Z")
                for n in range(30) for m in range(2)]
        items = _top(OPERATOR_A, tables(rows))["items"]
        self.assertEqual(len(items), q.TOP_ITEMS)
        self.assertTrue(all("group" in i and i["group"]["count"] == 2 for i in items))


if __name__ == "__main__":
    unittest.main()
