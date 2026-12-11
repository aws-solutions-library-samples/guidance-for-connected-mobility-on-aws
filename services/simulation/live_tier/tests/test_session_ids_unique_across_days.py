# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A depot charging session's id is unique across plan dates.

Issue 2026-10-17-live-tier-session-ids-repeat-daily (PO row "Live session ids repeat
daily"). A plan item's ``sk`` (``vehicleId#seq``) repeats every day, and the depot
session id was sha256(vehicleId|sk), so the same vehicle's depot session got the same id
each day. ADP keys a session's cost event on (vin, sessionId) and refuses a month with a
repeat. The id input is now ``planDate#sk``.

The fixture is two real plan items read from staging on 2026-10-17: the same vehicle's
depot session on 2026-10-15 and 2026-10-16, both of which were written with the same id.

Run from services/:  python -m pytest simulation/live_tier/tests/test_session_ids_unique_across_days.py
"""
from __future__ import annotations

import hashlib
import importlib
import json
import os
import sys

import pytest
from boto3.dynamodb.types import TypeDeserializer

_HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.dirname(_HERE))))  # services/

cw = importlib.import_module("simulation.live_tier.charging_session_writer")
planner = importlib.import_module("simulation.live_tier.planner")
plan_store = importlib.import_module("simulation.live_tier.plan_store")

_FIXTURE = os.path.join(_HERE, "fixtures", "depot_items_live_2026-10-15_16.json")


def _live_items(*, as_read_by_boto3: bool = False) -> tuple[list[dict], str]:
    """The fixture's items as the dispatcher sees them (plan_store.from_ddb: int/float),
    or, with as_read_by_boto3, as a plain boto3 resource read returns them (Decimal)."""
    doc = json.load(open(_FIXTURE))
    de = TypeDeserializer()
    items = [{k: de.deserialize(v) for k, v in raw.items()} for raw in doc["items"]]
    if not as_read_by_boto3:
        items = [plan_store.from_ddb(i) for i in items]
    return sorted(items, key=lambda i: i["planDate"]), doc["observed_session_id"]


def _sid(text: str) -> str:
    return "live-" + hashlib.sha256(text.encode()).hexdigest()[:32]


def test_the_fixture_is_the_repeat_the_old_rule_made():
    """Control: under the old rule (vehicleId|sk) both real items give the id staging stored."""
    items, observed = _live_items()
    assert [i["planDate"] for i in items] == ["2026-10-15", "2026-10-16"]
    assert items[0]["sk"] == items[1]["sk"]
    assert {_sid(f"{i['vehicleId']}|{i['sk']}") for i in items} == {observed}


def test_the_same_depot_session_on_two_days_gets_two_ids():
    items, observed = _live_items()
    ids = [cw.session_from_plan_item(i)["sessionId"] for i in items]
    assert len(set(ids)) == 2
    assert observed not in ids


def test_the_id_is_the_hash_of_vehicle_plan_date_and_sk():
    """Pinned exactly: the re-id plan for rows already written computes the same ids."""
    items, _ = _live_items()
    for i in items:
        assert cw.session_from_plan_item(i)["sessionId"] == _sid(
            f"{i['vehicleId']}|{i['planDate']}#{i['sk']}")


def test_the_id_does_not_depend_on_how_the_item_was_read():
    """G6-D8, and the re-id plan: the dispatcher's read (int/float) and a plain boto3 read
    (Decimal) of the same item give the same id, every time."""
    items, _ = _live_items()
    raw, _ = _live_items(as_read_by_boto3=True)
    for a, b in zip(items, raw):
        assert cw.session_from_plan_item(a)["sessionId"] == \
            cw.session_from_plan_item(b)["sessionId"] == \
            cw.session_from_plan_item(dict(a))["sessionId"]


@pytest.mark.parametrize("plan_date", [None, "", "2026-10-1", "20261015", 20261015,
                                       "2026-10-15#x"])
def test_a_depot_item_without_an_iso_plan_date_is_refused(plan_date):
    items, _ = _live_items()
    item = dict(items[0])
    if plan_date is None:
        del item["planDate"]
    else:
        item["planDate"] = plan_date
    with pytest.raises(ValueError, match="planDate"):
        cw.session_from_plan_item(item)


def test_planned_depot_sessions_never_repeat_an_id_over_sixty_days():
    """The real planner's depot items, 5 vehicles x 2 fleets x 60 days: every id is unique."""
    locations = {
        "demo-field-service": {"locationId": "loc-fs", "latitude": 41.85,
                               "longitude": -87.65, "timeZone": "America/Chicago"},
        "demo-lastmile-delivery": {"locationId": "loc-lm", "latitude": 47.61,
                                   "longitude": -122.33, "timeZone": "America/Los_Angeles"},
    }
    import datetime
    start = datetime.date(2026, 10, 1)
    dates = [(start + datetime.timedelta(days=k)).isoformat() for k in range(60)]
    ids, keys = [], []
    for fleet, loc in locations.items():
        for n in range(5):
            vehicle = {"vehicleId": f"VEH-{fleet[5:9]}-{n}", "vin": f"VIN{fleet[5:9]}{n:05d}",
                       "fleetId": fleet, "fuelType": "electric", "batteryCapacityKwh": 75.0}
            for d in dates:
                for item in planner.plan_vehicle_day(vehicle, d, location=loc, is_fwe=False):
                    # A zero-length depot item is refused by build_session (end must
                    # follow start); the dispatcher marks it FAILED. Tracked separately:
                    # issues/2026-10-17-planner-zero-length-depot-session.
                    if item["kind"] == "depot_session" and item["endAt"] > item["startAt"]:
                        keys.append((item["vehicleId"], item["sk"]))
                        ids.append(cw.session_from_plan_item(item)["sessionId"])
    assert len(ids) > 100
    # Not vacuous: the same (vehicle, sk) recurs across days, so the old rule repeats here.
    assert len(set(keys)) < len(keys) / 2
    assert len(ids) == len(set(ids))
