"""Unit tests for _lib/fleet_membership.py — 6 cases per spec T1.3 Accept."""
import os
from unittest.mock import MagicMock, patch

import pytest

os.environ.setdefault("FLEET_ENROLLMENT_TABLE_NAME", "cms-staging-storage-fleet-enrollment")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")

from _lib.fleet_membership import classify_driver_self, parse_fleet_ids, resolve_vins_to_fleets  # noqa: E402


def _mock_ddb(items_by_vehicle_id: dict) -> MagicMock:
    """Return a DDB mock whose query() returns items based on the :v ExpressionAttributeValue."""
    ddb = MagicMock()

    def _query(**kwargs):
        vehicle_id = kwargs["ExpressionAttributeValues"][":v"]["S"]
        items = items_by_vehicle_id.get(vehicle_id, [])
        return {"Items": items}

    ddb.query.side_effect = _query
    return ddb


# ---------------------------------------------------------------------------
# resolve_vins_to_fleets
#
# Despite the function's name, it resolves `vehicleId`s (the vehicleId-index
# GSI's partition key), NOT VINs — cms-{stage}-storage-fleet-enrollment has no
# `vin` attribute at all. Corrected 2026-09-18 per
# issues/2026-09-18-fleet-membership-resolves-vehicleid-not-vin/.
#
# The three tests below were pre-existing and used VIN-shaped strings
# (`"1FTFW1ET0EKE00001"`) as their fixture values — technically correct
# (the function doesn't care what the string LOOKS like, only that it matches
# the vehicleId-index), but the naming reinforced the wrong mental model this
# whole issue is about. Renamed to `vehicle_id` throughout. A fourth test below
# uses a deliberately non-VIN-shaped vehicleId (`VEH-TEST-0002`, matching the
# real divergent-vehicle naming convention) to make the point explicit rather
# than leave it implicit in a VIN-shaped string that happens to still work.
# ---------------------------------------------------------------------------

def test_resolve_returns_mapping_for_found_vehicle_ids():
    vehicle_id = "1FTFW1ET0EKE00001"
    ddb = _mock_ddb({vehicle_id: [{"fleetId": {"S": "FLEET-A"}, "vehicleId": {"S": vehicle_id}}]})
    result = resolve_vins_to_fleets([vehicle_id], ddb_client=ddb)
    assert result == {vehicle_id: "FLEET-A"}


def test_resolve_returns_mapping_for_a_non_vin_shaped_vehicle_id():
    """The real defect: a vehicleId that does NOT look like a VIN (matching the
    VEH-MRDN-* / VEH-DEMO-PUB-* divergent-vehicle naming convention from
    issues/2026-09-05-vehicleid-diverges-from-vin/) must resolve correctly.
    Before the 2026-09-18 fix, every caller passed the vehicle's VIN here
    instead of its vehicleId, which would never match this row."""
    vehicle_id = "VEH-TEST-0002"  # non-VIN-shaped test-only id; VIN is MRDN0000000000001
    ddb = _mock_ddb({vehicle_id: [{"fleetId": {"S": "FLEET-MERIDIAN"}, "vehicleId": {"S": vehicle_id}}]})
    result = resolve_vins_to_fleets([vehicle_id], ddb_client=ddb)
    assert result == {vehicle_id: "FLEET-MERIDIAN"}
    # The real VIN for this same vehicle must NOT resolve — proves the function
    # is genuinely keyed on vehicleId, not on VIN-shaped-ness or any fallback.
    unresolved = resolve_vins_to_fleets(["MRDN0000000000001"], ddb_client=ddb)
    assert unresolved == {}


def test_resolve_omits_not_found_vehicle_ids():
    vehicle_id = "1FTFW1ET0EKE99999"
    ddb = _mock_ddb({})  # no items for any vehicleId
    result = resolve_vins_to_fleets([vehicle_id], ddb_client=ddb)
    assert result == {}


def test_resolve_100_vehicle_id_batch():
    vehicle_ids = [f"VIN{str(i).zfill(6)}" for i in range(100)]
    items = {v: [{"fleetId": {"S": "FLEET-B"}, "vehicleId": {"S": v}}] for v in vehicle_ids}
    ddb = _mock_ddb(items)
    result = resolve_vins_to_fleets(vehicle_ids, ddb_client=ddb)
    assert len(result) == 100
    assert all(result[v] == "FLEET-B" for v in vehicle_ids)


# ---------------------------------------------------------------------------
# A vehicle enrolled in two fleets (issues/2026-09-22-fleet-resolution-limit-1-
# nondeterministic-for-multi-fleet-vehicles). The GSI does not order items for
# one partition key, so the old `Limit=1` read returned whichever row came
# first and an authz check could pass on one call and 403 on the next. The
# resolver must return the same fleet whatever order and page split the index
# uses: the lowest fleetId.
#
# This mock behaves like DynamoDB: it honours `Limit` and `ExclusiveStartKey`
# and returns `LastEvaluatedKey` while items remain, with a fixed page size.
# ---------------------------------------------------------------------------

def _paging_ddb(items_by_vehicle_id: dict, page_size: int) -> MagicMock:
    ddb = MagicMock()
    total = sum(len(v) for v in items_by_vehicle_id.values())
    cap = total + 2 * max(len(items_by_vehicle_id), 1)
    calls = {"n": 0}

    def _query(**kwargs):
        # A resolver that never advances ExclusiveStartKey fails here instead of hanging.
        calls["n"] += 1
        if calls["n"] > cap:
            raise AssertionError(f"query called more than {cap} times: the read is not advancing")
        vehicle_id = kwargs["ExpressionAttributeValues"][":v"]["S"]
        items = items_by_vehicle_id.get(vehicle_id, [])
        start = kwargs.get("ExclusiveStartKey", {}).get("_offset", 0)
        size = min(page_size, kwargs.get("Limit", page_size))
        page = items[start:start + size]
        resp = {"Items": page}
        if start + size < len(items):
            resp["LastEvaluatedKey"] = {"_offset": start + size}
        return resp

    ddb.query.side_effect = _query
    return ddb


def _rows(vehicle_id, fleets):
    return [{"fleetId": {"S": f}, "vehicleId": {"S": vehicle_id}} for f in fleets]


@pytest.mark.parametrize("order", [["WPR-RENTAL", "ENT-RENTAL"], ["ENT-RENTAL", "WPR-RENTAL"]])
def test_multi_fleet_vehicle_resolves_the_same_fleet_whatever_the_index_order(order):
    ddb = _paging_ddb({"VEH-ENT-001": _rows("VEH-ENT-001", order)}, page_size=10)
    assert resolve_vins_to_fleets(["VEH-ENT-001"], ddb_client=ddb) == {"VEH-ENT-001": "ENT-RENTAL"}


def test_multi_fleet_vehicle_reads_every_page():
    # The lowest fleetId sits on the last page: a resolver that stops after the
    # first page (or reads with Limit=1) returns a different fleet.
    fleets = ["FLEET-C", "FLEET-B", "FLEET-A"]
    ddb = _paging_ddb({"VEH-X": _rows("VEH-X", fleets)}, page_size=1)
    assert resolve_vins_to_fleets(["VEH-X"], ddb_client=ddb) == {"VEH-X": "FLEET-A"}


def test_paging_state_does_not_leak_between_vehicles_in_one_batch():
    # The first vehicle spans pages; the ones after it must start their own read
    # from the beginning, not from the previous vehicle's LastEvaluatedKey.
    ddb = _paging_ddb(
        {
            "VEH-A": _rows("VEH-A", ["FLEET-2", "FLEET-1"]),
            "VEH-B": _rows("VEH-B", ["FLEET-9"]),
            "VEH-C": _rows("VEH-C", ["FLEET-8", "FLEET-7", "FLEET-6"]),
        },
        page_size=1,
    )
    assert resolve_vins_to_fleets(["VEH-A", "VEH-B", "VEH-C"], ddb_client=ddb) == {
        "VEH-A": "FLEET-1",
        "VEH-B": "FLEET-9",
        "VEH-C": "FLEET-6",
    }
    for call in ddb.query.call_args_list:
        assert "Limit" not in call.kwargs or call.kwargs["Limit"] > 1


def test_a_bare_mock_client_ends_the_read_instead_of_looping():
    # A bare MagicMock response: .get(...) is truthy, so the loop must not treat it
    # as a page key. The call cap makes a looping resolver fail instead of hang.
    ddb = MagicMock()
    calls = {"n": 0}

    def _query(**kwargs):
        calls["n"] += 1
        if calls["n"] > 3:
            raise AssertionError("query called more than 3 times for one vehicle: the read is looping")
        return MagicMock()

    ddb.query.side_effect = _query
    assert resolve_vins_to_fleets(["VEH-Z"], ddb_client=ddb) == {}


def test_a_row_without_fleet_id_raises_rather_than_being_skipped():
    # Callers catch the error and deny with a log line; a silent skip would only show as a 403.
    ddb = _paging_ddb({"VEH-Q": [{"vehicleId": {"S": "VEH-Q"}}]}, page_size=10)
    with pytest.raises(KeyError):
        resolve_vins_to_fleets(["VEH-Q"], ddb_client=ddb)


# ---------------------------------------------------------------------------
# parse_fleet_ids
# ---------------------------------------------------------------------------

def test_parse_fleet_ids_populated():
    result = parse_fleet_ids({"custom:fleetIds": "FLEET-A,FLEET-B"})
    assert result == {"FLEET-A", "FLEET-B"}


def test_parse_fleet_ids_empty_string():
    result = parse_fleet_ids({"custom:fleetIds": ""})
    assert result == set()


def test_parse_fleet_ids_missing_claim():
    result = parse_fleet_ids({})
    assert result == set()


# ---------------------------------------------------------------------------
# classify_driver_self
# ---------------------------------------------------------------------------

def test_classify_driver_self_returns_id():
    """A driver-only token with custom:driverId is classified as driver-self and the id is returned."""
    claims = {"custom:driverId": "driver-42", "cognito:groups": ""}
    is_driver, driver_id = classify_driver_self(claims, driver_self_enabled=True)
    assert is_driver is True
    assert driver_id == "driver-42"


def test_classify_driver_self_excludes_operators():
    """A token that holds an operator group is NOT classified as driver-self, even with custom:driverId."""
    for group in ("platform-admin", "fleet-operator"):
        claims = {"custom:driverId": "driver-99", "cognito:groups": group}
        is_driver, driver_id = classify_driver_self(claims, driver_self_enabled=True)
        assert is_driver is False, f"Expected not driver-self for group {group!r}"
        assert driver_id == ""


def test_classify_driver_self_empty_when_disabled():
    """When driver_self_enabled=False the function always returns (False, '')."""
    claims = {"custom:driverId": "driver-7", "cognito:groups": ""}
    is_driver, driver_id = classify_driver_self(claims, driver_self_enabled=False)
    assert is_driver is False
    assert driver_id == ""


def test_classify_driver_self_returns_empty_when_no_driver_id():
    """A token without custom:driverId (e.g. a demo/service account) is not driver-self."""
    claims = {"cognito:groups": ""}
    is_driver, driver_id = classify_driver_self(claims, driver_self_enabled=True)
    assert is_driver is False
    assert driver_id == ""
