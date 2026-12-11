"""Tests for rename_tesla_fleet.py (task 2.15), on moto DynamoDB.

Spec: ADP `.kiro/specs/2026-09-30-cms-adp-convergence-stage1` § D14a + task 2.15.

Synthetic fleet IDs (``FLEET-TEST-OLD`` / ``FLEET-TEST-NEW``) keep the real legacy fleet id
out of this file (public-mirror hygiene). The moto tables carry the live key schemas, so
conditional writes and key shapes are evaluated as DynamoDB would.

Run::

    cd ~/cms-wt-adp-convergence
    ~/connected-mobility-guidance-on-aws/.venv/bin/python -m pytest \\
        deployment/scripts/tests/test_rename_tesla_fleet.py -v
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import boto3
import pytest
from moto import mock_aws

_HERE = Path(__file__).resolve().parent
for _p in (_HERE.parent, _HERE):
    if str(_p) not in sys.path:
        sys.path.insert(0, str(_p))

import readonly_guard  # noqa: E402
import rename_tesla_fleet as rn  # noqa: E402
from _revin_fakes import create_cms_tables  # noqa: E402

OLD_ID = "FLEET-TEST-OLD"
NEW_ID = "FLEET-TEST-NEW"
STAGE = "staging"
FLEETS = f"cms-{STAGE}-storage-fleets"
VEHICLES = f"cms-{STAGE}-storage-vehicles"
ENROLL = f"cms-{STAGE}-storage-fleet-enrollment"
BRAND, MODEL = "Te" + "sla", "Mo" + "del 3"

OLD_ROW = {
    "fleetId": {"S": OLD_ID},
    "fleetName": {"S": f"{BRAND} {MODEL} offboard"},
    "name": {"S": f"{BRAND.lower()} offboard"},
    "status": {"S": "active"},
    "data_source": {"S": "cloud-telemetry"},
    "createdAt": {"S": "2026-09-19T00:00:00+00:00"},
    "size": {"N": "6"},
}


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    for k in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN", "AWS_ENDPOINT_URL",
              "AWS_ENDPOINT_URL_DYNAMODB", "FLEETS_TABLE_NAME", "VEHICLES_TABLE_NAME",
              "ENROLLMENT_TABLE_NAME"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    yield
    readonly_guard._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None


@pytest.fixture
def ddb():
    with mock_aws():
        c = boto3.client("dynamodb", region_name="us-west-2")
        create_cms_tables(c)
        c.put_item(TableName=FLEETS, Item=OLD_ROW)
        for i in (1, 2):
            c.put_item(TableName=VEHICLES, Item={"vehicleId": {"S": f"V{i}"}, "vin": {"S": f"VIN{i}"},
                                                 "fleetId": {"S": OLD_ID}})
            c.put_item(TableName=ENROLL, Item={"PK": {"S": f"FLEET#{OLD_ID}"}, "SK": {"S": f"VEHICLE#V{i}"},
                                               "vehicleId": {"S": f"V{i}"}, "fleetId": {"S": OLD_ID},
                                               "enrolledAt": {"S": "2026-09-19"}})
        yield c


def _snap(c) -> dict:
    return {t: sorted(json.dumps(i, sort_keys=True) for i in c.scan(TableName=t)["Items"])
            for t in (FLEETS, VEHICLES, ENROLL)}


def _rename(c, **kw):
    kw = {"stage": STAGE, "old_fleet_id": OLD_ID, "new_fleet_id": NEW_ID, "apply": True, **kw}
    return rn.rename_fleet(c, **kw)


def _get(c, table, key):
    return c.get_item(TableName=table, Key=key, ConsistentRead=True).get("Item")


def _enrol_key(fleet, vid):
    return {"PK": {"S": f"FLEET#{fleet}"}, "SK": {"S": f"VEHICLE#{vid}"}}


def _point_vehicles_at_new(c):
    for i in (1, 2):
        c.update_item(TableName=VEHICLES, Key={"vehicleId": {"S": f"V{i}"}},
                      UpdateExpression="SET fleetId = :f", ExpressionAttributeValues={":f": {"S": NEW_ID}})


# ── dry run ───────────────────────────────────────────────────────────────

def test_dry_run_writes_nothing_and_describes_every_step(ddb):
    before = _snap(ddb)
    res = _rename(ddb, apply=False)
    assert res["error"] is None and res["applied"] is False
    assert _snap(ddb) == before
    text = "\n".join(res["plan"])
    for step in ("Step (a)", "Step (b)", "Step (b2)", "Step (d)"):
        assert step in text


def test_cli_dry_run_exits_zero_and_writes_nothing(ddb):
    before = _snap(ddb)
    rc = rn.main(["--stage", STAGE, "--old-fleet-id", OLD_ID, "--new-fleet-id", NEW_ID])
    assert rc == 0
    assert readonly_guard.process_guard_installed()
    readonly_guard._uninstall_process_guard_for_tests()
    assert _snap(ddb) == before


def test_cli_apply_needs_the_account_id(ddb):
    """Security S2: --apply without --account-id, or with another account's, writes nothing."""
    before = _snap(ddb)
    base = ["--stage", STAGE, "--apply", "--create-only", "--old-fleet-id", OLD_ID, "--new-fleet-id", NEW_ID]
    assert rn.main(base) == 1
    assert rn.main([*base, "--account-id", "9" * 12]) == 1
    assert _snap(ddb) == before
    assert rn.main([*base, "--account-id", "123456789012"]) == 0   # moto's account
    assert _snap(ddb) != before


def test_cli_apply_needs_a_phase_flag(ddb):
    before = _snap(ddb)
    assert rn.main(["--stage", STAGE, "--apply", "--old-fleet-id", OLD_ID, "--new-fleet-id", NEW_ID]) == 1
    assert rn.main(["--stage", STAGE, "--create-only", "--delete-only"]) == 1
    assert _snap(ddb) == before


def test_old_enrollment_row_changed_after_the_copy_is_not_deleted(ddb):
    class RaceDelete:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def delete_item(self, **kw):
            if kw["TableName"] == ENROLL:
                self._inner.update_item(TableName=ENROLL, Key=kw["Key"], UpdateExpression="SET fleetId = :f",
                                        ExpressionAttributeValues={":f": {"S": "FLEET-SOMEONE-ELSE"}})
            return self._inner.delete_item(**kw)

    with pytest.raises(Exception, match="ConditionalCheckFailed"):
        _rename(RaceDelete(ddb), create_only=True)
    assert _get(ddb, ENROLL, _enrol_key(OLD_ID, "V1"))["fleetId"]["S"] == "FLEET-SOMEONE-ELSE"


# ── create-only ───────────────────────────────────────────────────────────

def test_create_only_creates_branded_free_row_and_moves_enrollment(ddb):
    res = _rename(ddb, create_only=True)
    assert res["error"] is None and res["applied"] is True
    new = _get(ddb, FLEETS, {"fleetId": {"S": NEW_ID}})
    assert new is not None
    assert new["fleetName"]["S"] == "Meridian EV offboard"
    assert new["name"]["S"] == "Meridian EV offboard"
    assert new["size"] == {"N": "6"}, "numbers stay numbers"
    assert not rn._brand_left({k: v["S"] for k, v in new.items() if "S" in v})
    for i in (1, 2):
        moved = _get(ddb, ENROLL, _enrol_key(NEW_ID, f"V{i}"))
        assert moved["fleetId"]["S"] == NEW_ID, "enrollment fleetId follows the PK"
        assert moved["enrolledAt"]["S"] == "2026-09-19"
        assert _get(ddb, ENROLL, _enrol_key(OLD_ID, f"V{i}")) is None
    assert _get(ddb, FLEETS, {"fleetId": {"S": OLD_ID}}) is not None, "old row stays until delete-only"


def test_create_only_rerun_changes_nothing(ddb):
    _rename(ddb, create_only=True)
    before = _snap(ddb)
    res = _rename(ddb, create_only=True)
    assert res["error"] is None
    assert _snap(ddb) == before


def test_resume_after_put_without_delete_finishes_the_move(ddb):
    want = {"PK": {"S": f"FLEET#{NEW_ID}"}, "SK": {"S": "VEHICLE#V1"}, "vehicleId": {"S": "V1"},
            "fleetId": {"S": NEW_ID}, "enrolledAt": {"S": "2026-09-19"}}
    ddb.put_item(TableName=ENROLL, Item=want)  # an earlier run stopped after the put
    assert _rename(ddb, create_only=True)["error"] is None
    assert _get(ddb, ENROLL, _enrol_key(OLD_ID, "V1")) is None
    assert _get(ddb, ENROLL, _enrol_key(NEW_ID, "V1")) == want


def test_existing_new_enrollment_row_that_differs_keeps_the_old_row(ddb):
    ddb.put_item(TableName=ENROLL, Item={"PK": {"S": f"FLEET#{NEW_ID}"}, "SK": {"S": "VEHICLE#V1"},
                                         "vehicleId": {"S": "OTHER"}, "fleetId": {"S": NEW_ID}})
    with pytest.raises(RuntimeError, match="Copy-verify"):
        _rename(ddb, create_only=True)
    assert _get(ddb, ENROLL, _enrol_key(OLD_ID, "V1")) is not None


def test_copy_that_does_not_land_deletes_nothing(ddb, monkeypatch):
    """W9cv: the old enrollment row is deleted only after the new one reads back equal."""
    class NoPut:
        def __init__(self, inner):
            self._inner = inner

        def __getattr__(self, name):
            return getattr(self._inner, name)

        def put_item(self, **kw):
            if kw["TableName"] == ENROLL:
                return {}
            return self._inner.put_item(**kw)

    with pytest.raises(RuntimeError, match="Copy-verify"):
        _rename(NoPut(ddb), create_only=True)
    assert _get(ddb, ENROLL, _enrol_key(OLD_ID, "V1")) is not None
    assert _get(ddb, ENROLL, _enrol_key(OLD_ID, "V2")) is not None


def test_new_fleet_id_collision_is_refused_without_writes(ddb):
    ddb.put_item(TableName=FLEETS, Item={"fleetId": {"S": NEW_ID}, "name": {"S": "Different"}})
    before = _snap(ddb)
    res = _rename(ddb, create_only=True)
    assert res["error"] and "DIFFERENT" in res["error"]
    assert _snap(ddb) == before


def test_brand_text_in_another_attribute_is_refused(ddb):
    ddb.update_item(TableName=FLEETS, Key={"fleetId": {"S": OLD_ID}},
                    UpdateExpression="SET region_note = :n", ExpressionAttributeValues={":n": {"S": f"{BRAND} lot"}})
    before = _snap(ddb)
    res = _rename(ddb, create_only=True)
    assert res["error"] and "brand" in res["error"]
    assert _snap(ddb) == before


# ── delete-only ───────────────────────────────────────────────────────────

def test_delete_only_refused_while_vehicles_point_at_old(ddb):
    _rename(ddb, create_only=True)
    res = _rename(ddb, delete_only=True)
    assert res["error"] and "vehicle row" in res["error"]
    assert _get(ddb, FLEETS, {"fleetId": {"S": OLD_ID}}) is not None


def test_delete_only_refused_while_enrollment_rows_remain(ddb):
    _rename(ddb, create_only=True)
    _point_vehicles_at_new(ddb)
    ddb.put_item(TableName=ENROLL, Item={"PK": {"S": f"FLEET#{OLD_ID}"}, "SK": {"S": "VEHICLE#V9"},
                                         "vehicleId": {"S": "V9"}, "fleetId": {"S": OLD_ID}})
    res = _rename(ddb, delete_only=True)
    assert res["error"] and "enrollment" in res["error"]
    assert _get(ddb, FLEETS, {"fleetId": {"S": OLD_ID}}) is not None


def test_delete_only_refused_when_new_fleet_missing(ddb):
    _point_vehicles_at_new(ddb)
    ddb.delete_item(TableName=ENROLL, Key=_enrol_key(OLD_ID, "V1"))
    ddb.delete_item(TableName=ENROLL, Key=_enrol_key(OLD_ID, "V2"))
    res = _rename(ddb, delete_only=True)
    assert res["error"] and "does not exist" in res["error"]
    assert _get(ddb, FLEETS, {"fleetId": {"S": OLD_ID}}) is not None


def test_delete_only_deletes_the_old_row_when_nothing_points_at_it(ddb):
    _rename(ddb, create_only=True)
    _point_vehicles_at_new(ddb)
    res = _rename(ddb, delete_only=True)
    assert res["error"] is None
    assert _get(ddb, FLEETS, {"fleetId": {"S": OLD_ID}}) is None
    assert _get(ddb, FLEETS, {"fleetId": {"S": NEW_ID}}) is not None
    again = _rename(ddb, delete_only=True)
    assert again["error"] is None and "(e)" in again["skipped"]


# ── pure helpers ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("text,want", [
    (f"{BRAND} {MODEL} offboard vehicles", "Meridian EV offboard vehicles"),
    (f"{BRAND.lower()} fleet", "Meridian EV fleet"),
    (f"6 {MODEL.upper()} vehicles", "6 Meridian EV vehicles"),
    ("Meridian EV offboard (cloud-telemetry)", "Meridian EV offboard (cloud-telemetry)"),
])
def test_brand_rewrite(text, want):
    assert rn._rewrite_brand_strings(text) == want


def test_unwrap_rejects_types_it_cannot_round_trip():
    for v in ({"L": []}, {"M": {}}, {"SS": ["a"]}, {"NS": ["1"]}, {"B": b"x"}):
        with pytest.raises(ValueError):
            rn._unwrap({"a": v})
    for v in ({"x": 1}, [1]):
        with pytest.raises(ValueError):
            rn._wrap({"a": v})


def test_number_round_trip():
    item = {"a": {"N": "6"}, "b": {"N": "1.5"}, "c": {"S": "6"}, "d": {"BOOL": True}, "e": {"NULL": True}}
    assert rn._wrap(rn._unwrap(item)) == item


def test_stage_guard_and_table_overrides(ddb, monkeypatch):
    assert _rename(ddb, stage="prod")["error"]
    monkeypatch.setenv("FLEETS_TABLE_NAME", "cms-prod-storage-fleets")
    with pytest.raises(ValueError):
        _rename(ddb)


def test_allow_stage_flag_is_unrecognised():
    with pytest.raises(SystemExit):
        rn.main(["--stage", "prod", "--allow-stage", "prod"])


def test_no_legacy_fleet_literal_in_this_file():
    forbidden = "FLEET-" + "TESLA" + "-OFFBOARD"
    assert forbidden not in Path(__file__).read_text(encoding="utf-8")
