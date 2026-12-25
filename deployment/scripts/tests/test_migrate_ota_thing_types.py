# SPDX-License-Identifier: Apache-2.0
"""migrate_ota_thing_types.py (SDV OTA v1a D4, D8): dry run by default, apply writes exactly the plan."""
from __future__ import annotations

import os
import sys
from unittest import mock

import botocore.session
import pytest

sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)), ".."))
import migrate_ota_thing_types as mig  # noqa: E402

_A = "MERIDIAN-AZIMUTH"
_W = "MERIDIAN-WINDROSE"


class FakeIot:
    """Things by VIN -> current type; records every write. Types are tracked for describe."""

    def __init__(self, things: dict, types: dict | None = None):
        real = botocore.session.get_session().create_client("iot", region_name="us-east-1")
        self.exceptions = real.exceptions
        self.things = dict(things)
        self.types = dict(types or {})
        self.writes: list = []

    def describe_thing(self, thingName):
        if thingName not in self.things:
            raise self.exceptions.ResourceNotFoundException(
                {"Error": {"Code": "ResourceNotFoundException", "Message": "x"}}, "DescribeThing")
        t = self.things[thingName]
        return {"thingName": thingName, **({"thingTypeName": t} if t else {})}

    def create_thing_type(self, **kw):
        self.writes.append(("create_thing_type", kw))
        if kw["thingTypeName"] in self.types:
            raise self.exceptions.ResourceAlreadyExistsException(
                {"Error": {"Code": "ResourceAlreadyExistsException", "Message": "x"}}, "CreateThingType")
        self.types[kw["thingTypeName"]] = kw["thingTypeProperties"]["searchableAttributes"]
        return {}

    def describe_thing_type(self, thingTypeName):
        return {"thingTypeName": thingTypeName,
                "thingTypeProperties": {"searchableAttributes": self.types[thingTypeName]},
                "thingTypeMetadata": {"deprecated": False}}

    def update_thing(self, **kw):
        self.writes.append(("update_thing", kw))
        self.things[kw["thingName"]] = kw["thingTypeName"]
        return {}


class FakeTable:
    def __init__(self, rows: list, page: int = 2):
        self.rows = rows
        self.page = page
        self.writes: list = []

    def scan(self, **kw):
        start = kw.get("ExclusiveStartKey", {}).get("i", 0)
        resp = {"Items": self.rows[start:start + self.page]}
        if start + self.page < len(self.rows):
            resp["LastEvaluatedKey"] = {"i": start + self.page}
        return resp

    def update_item(self, **kw):
        self.writes.append(("update_item", kw))
        return {}


def _rows():
    return [
        {"vehicleId": "V1", "vin": "VIN00000000000001", "modelManifestName": _A},
        {"vehicleId": "V2", "vin": "VIN00000000000002", "modelManifestName": _W,
         "timeZone": "Europe/Berlin"},
        {"vehicleId": "V3", "vin": "VIN00000000000003", "modelManifestName": "BAD.MODEL"},
        {"vehicleId": "V4", "vin": "VIN00000000000004", "modelManifestName": _A},  # already typed
        {"vehicleId": "V5", "vin": "VIN00000000000005", "modelManifestName": _A},  # no thing
    ]


def _iot():
    return FakeIot({"VIN00000000000001": None, "VIN00000000000002": None,
                    "VIN00000000000003": None, "VIN00000000000004": _A})


def _run(argv, iot, table, capsys):
    session = mock.MagicMock()
    session.client.return_value = iot
    session.resource.return_value.Table.return_value = table
    with mock.patch("boto3.Session", return_value=session):
        assert mig.main(argv) == 0
    return capsys.readouterr().out


def test_dry_run_is_the_default_writes_nothing_and_prints_every_change(capsys):
    iot, table = _iot(), FakeTable(_rows())
    out = _run(["--stage", "staging", "--default-time-zone", "America/New_York"], iot, table, capsys)
    assert iot.writes == [] and table.writes == []
    assert "[DRY-RUN] ensure thing type MERIDIAN-AZIMUTH" in out
    assert "[DRY-RUN] V1 (...0001): update_thing thingTypeName=MERIDIAN-AZIMUTH" in out
    assert "[DRY-RUN] V2 (...0002): update_thing thingTypeName=MERIDIAN-WINDROSE" in out
    assert "[DRY-RUN] V1: set timeZone=America/New_York" in out
    assert "V2: set timeZone" not in out          # already has one
    assert "V4 (...0004): update_thing" not in out  # already typed
    assert "[SKIP] V3:" in out and "[SKIP] V5: no thing" in out
    assert "VIN00000000000001" not in out


def test_apply_writes_exactly_the_listed_changes(capsys):
    iot, table = _iot(), FakeTable(_rows())
    plan = mig.build_plan(_rows(), _iot(), "America/New_York")
    _run(["--stage", "staging", "--default-time-zone", "America/New_York", "--apply"],
         iot, table, capsys)
    updates = [kw for op, kw in iot.writes if op == "update_thing"]
    assert [(u["thingName"], u["thingTypeName"]) for u in updates] == \
        [(vin, t) for _, vin, t in plan.type_things] == \
        [("VIN00000000000001", _A), ("VIN00000000000002", _W)]
    created = [kw for op, kw in iot.writes if op == "create_thing_type"]
    assert sorted(c["thingTypeName"] for c in created) == [_A, _W]
    assert all(c["thingTypeProperties"]["searchableAttributes"] == ["vehicleId"] for c in created)
    assert [(kw["Key"], kw["ExpressionAttributeValues"]) for _, kw in table.writes] == \
        [(kw2["Key"], kw2["ExpressionAttributeValues"]) for kw2 in
         ({"Key": {"vehicleId": v}, "ExpressionAttributeValues": {":tz": tz}}
          for v, tz in plan.set_time_zone)] == \
        [({"vehicleId": "V1"}, {":tz": "America/New_York"}),
         ({"vehicleId": "V4"}, {":tz": "America/New_York"})]
    assert "attribute_not_exists(#tz)" in table.writes[0][1]["ConditionExpression"]


def test_bad_model_name_is_reported_and_never_typed(capsys):
    iot, table = _iot(), FakeTable(_rows())
    out = _run(["--stage", "staging", "--default-time-zone", "UTC", "--apply"], iot, table, capsys)
    assert "[SKIP] V3:" in out and "BAD.MODEL" in out
    assert not any(kw.get("thingName") == "VIN00000000000003" for _, kw in iot.writes)
    assert not any(kw.get("thingTypeName") == "BAD.MODEL" for _, kw in iot.writes)
    assert not any(kw["Key"] == {"vehicleId": "V3"} for _, kw in table.writes)


def test_without_default_time_zone_rows_lacking_it_are_listed_not_written(capsys):
    iot, table = _iot(), FakeTable(_rows())
    out = _run(["--stage", "staging", "--apply"], iot, table, capsys)
    assert table.writes == []
    assert "[LACKS timeZone] V1" in out
    assert "LACKS timeZone] V2" not in out


def test_invalid_default_time_zone_refused_before_any_write(capsys):
    iot, table = _iot(), FakeTable(_rows())
    with pytest.raises(ValueError):
        _run(["--stage", "staging", "--default-time-zone", "Mars/Olympus", "--apply"],
             iot, table, capsys)
    assert iot.writes == [] and table.writes == []


def test_existing_type_without_vehicle_id_searchable_stops_before_typing_any_thing(capsys):
    iot = _iot()
    iot.types[_A] = ["color"]
    with pytest.raises(RuntimeError):
        _run(["--stage", "staging", "--apply"], iot, FakeTable(_rows()), capsys)
    assert not [w for w in iot.writes if w[0] == "update_thing"]
