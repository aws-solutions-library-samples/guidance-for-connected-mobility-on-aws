"""Phase 3 deletes of wide rows (issue 2026-11-06-vin-migration-delete-condition-too-wide).

Cohort 2 stopped on the first telemetry row carrying ~267 attributes: the delete conditioned on every attribute,
and botocore's deepcopy of that condition raised RecursionError (a condition that long would also pass DynamoDB's
4 KB expression limit). The delete now names at most _DELETE_CONDITION_MAX_ATTRS attributes, and the ALL_OLD
comparison that follows covers the rest. These tests pin both halves.
"""
import copy
import os
import sys

import re

import boto3
import pytest
from boto3.dynamodb.conditions import ConditionExpressionBuilder
from botocore.exceptions import ClientError
from moto import mock_aws

_HERE = os.path.abspath(os.path.dirname(__file__))
_SCRIPTS = os.path.abspath(os.path.join(_HERE, ".."))
for _p in (_SCRIPTS, _HERE):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import migrate_vehicle_id as mig  # noqa: E402
from _revin_fakes import create_cms_tables  # noqa: E402

STAGE = "staging"
OLD_ID = "VEH-TEST-WIDE-001"
NEW_ID = "MRDN0000001009001"
WIDTH = 270  # widest live row seen on 11-06 is 269


@pytest.fixture(autouse=True)
def _offline(monkeypatch, tmp_path):
    for k in ("AWS_PROFILE", "AWS_DEFAULT_PROFILE", "AWS_SESSION_TOKEN",
              "AWS_ENDPOINT_URL", "AWS_ENDPOINT_URL_DYNAMODB"):
        monkeypatch.delenv(k, raising=False)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-west-2")
    monkeypatch.setenv("AWS_CONFIG_FILE", str(tmp_path / "none"))
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", str(tmp_path / "none"))
    yield
    boto3.DEFAULT_SESSION = None


def _wide_row(vid, ts, width=WIDTH):
    row = {"vehicleId": vid, "timestamp": ts}
    for i in range(width - 2):
        row[f"sig{i:03d}"] = i
    return row


def _setup(rows):
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(Item={"vehicleId": OLD_ID, "vin": NEW_ID})
    tel = r.Table(f"cms-{STAGE}-storage-telemetry")
    for row in rows:
        tel.put_item(Item=row)
    spec = next(s for s in mig.KEY_REWRITE if s["suffix"] == "storage-telemetry")
    snap: list = []
    _, _, verified = mig.migrate_key_rewrite(r, STAGE, spec, OLD_ID, NEW_ID, apply=True,
                                             skip_delete=True, _src_out=snap)
    assert verified
    return r, tel, spec, snap


def test_bounded_condition_fits_botocore_and_dynamodb_limits():
    item = _wide_row(OLD_ID, 1)
    cond = mig._build_bounded_expected_condition(item, ["vehicleId", "timestamp"])
    copy.deepcopy({"ConditionExpression": cond})  # what botocore does with request params
    expr = ConditionExpressionBuilder().build_expression(cond, is_key_condition=False)
    assert mig._DELETE_CONDITION_MAX_ATTRS <= 150, "N terms make 2N-1 operators; DynamoDB allows 300"
    assert len(expr.attribute_name_placeholders) == min(WIDTH, mig._DELETE_CONDITION_MAX_ATTRS)
    ops = expr.condition_expression.count(" = ") + expr.condition_expression.count(" AND ")
    assert ops <= 300, f"{ops} operators; DynamoDB allows 300 in one expression"
    assert len(expr.condition_expression) < 4096
    # the key attributes are always named, ahead of the rest
    assert {"vehicleId", "timestamp"} <= set(expr.attribute_name_placeholders.values())


def test_narrow_row_condition_names_every_attribute():
    item = _wide_row(OLD_ID, 1, width=40)
    cond = mig._build_bounded_expected_condition(item, ["vehicleId", "timestamp"])
    expr = ConditionExpressionBuilder().build_expression(cond, is_key_condition=False)
    assert set(expr.attribute_name_placeholders.values()) == set(item)


@mock_aws
def test_phase3_deletes_wide_rows():
    rows = [_wide_row(OLD_ID, ts) for ts in (1730000001, 1730000002)]
    r, tel, spec, snap = _setup(rows)
    deleted = mig._delete_key_rewrite_rows(r, STAGE, spec, OLD_ID, items_to_delete=snap)
    assert deleted == 2
    for ts in (1730000001, 1730000002):
        assert tel.get_item(Key={"vehicleId": OLD_ID, "timestamp": ts}).get("Item") is None
        assert len(tel.get_item(Key={"vehicleId": NEW_ID, "timestamp": ts})["Item"]) == WIDTH


@mock_aws
def test_wide_row_changed_outside_the_condition_is_put_back_and_reported():
    ts = 1730000003
    r, tel, spec, snap = _setup([_wide_row(OLD_ID, ts)])
    # A writer changes an attribute that sorts after the first _DELETE_CONDITION_MAX_ATTRS names.
    late = sorted(k for k in snap[0] if k not in ("vehicleId", "timestamp"))[-1]
    assert late not in ("vehicleId", "timestamp")
    tel.update_item(Key={"vehicleId": OLD_ID, "timestamp": ts},
                    UpdateExpression="SET #a = :v", ExpressionAttributeNames={"#a": late},
                    ExpressionAttributeValues={":v": -1})
    newcomers, holds = [], []
    deleted = mig._delete_key_rewrite_rows(r, STAGE, spec, OLD_ID, items_to_delete=snap,
                                           _on_newcomer=newcomers.append,
                                           _on_hold=lambda a, t, k: holds.append(a))
    assert deleted == 0
    back = tel.get_item(Key={"vehicleId": OLD_ID, "timestamp": ts}).get("Item")
    assert back is not None and back[late] == -1, "the changed row must stay under the old id"
    assert newcomers and holds == ["delete", "restore-put"]


@mock_aws
def test_narrow_row_change_is_refused_by_the_condition():
    ts = 1730000004
    r, tel, spec, snap = _setup([_wide_row(OLD_ID, ts, width=40)])
    late = sorted(k for k in snap[0] if k not in ("vehicleId", "timestamp"))[-1]
    tel.update_item(Key={"vehicleId": OLD_ID, "timestamp": ts},
                    UpdateExpression="SET #a = :v", ExpressionAttributeNames={"#a": late},
                    ExpressionAttributeValues={":v": -1})
    newcomers, holds = [], []
    deleted = mig._delete_key_rewrite_rows(r, STAGE, spec, OLD_ID, items_to_delete=snap,
                                           _on_newcomer=newcomers.append,
                                           _on_hold=lambda a, t, k: holds.append(a))
    assert deleted == 0 and newcomers and holds == [], "a narrow row's change must stop the delete itself"
    assert tel.get_item(Key={"vehicleId": OLD_ID, "timestamp": ts})["Item"][late] == -1


class _RestorePutFails:
    """A resource whose tables delete normally but whose put_item raises a non-conditional error."""

    def __init__(self, real):
        self._real = real

    def Table(self, name):  # noqa: N802 - boto3 resource API
        real = self._real.Table(name)

        class _T:
            meta = real.meta

            def delete_item(self, **kw):
                return real.delete_item(**kw)

            def put_item(self, **kw):
                raise ClientError({"Error": {"Code": "ProvisionedThroughputExceededException",
                                             "Message": "injected"}}, "PutItem")

        return _T()


@mock_aws
def test_hold_row_is_saved_before_a_restore_put_that_fails():
    ts = 1730000005
    r, tel, spec, snap = _setup([_wide_row(OLD_ID, ts)])
    late = sorted(k for k in snap[0] if k not in ("vehicleId", "timestamp"))[-1]
    tel.update_item(Key={"vehicleId": OLD_ID, "timestamp": ts},
                    UpdateExpression="SET #a = :v", ExpressionAttributeNames={"#a": late},
                    ExpressionAttributeValues={":v": -1})
    saved = []
    with pytest.raises(ClientError):
        mig._delete_key_rewrite_rows(_RestorePutFails(r), STAGE, spec, OLD_ID, items_to_delete=snap,
                                     _save_row=lambda t, row: saved.append((t, row)))
    assert tel.get_item(Key={"vehicleId": OLD_ID, "timestamp": ts}).get("Item") is None  # deleted, not put back
    assert len(saved) == 1 and saved[0][1][late] == -1 and len(saved[0][1]) == WIDTH, \
        "the full changed row must be on record before the restore-put"


def test_every_conditioned_delete_call_saves_hold_rows():
    src = open(mig.__file__).read()
    calls = re.findall(r"_delete_key_rewrite_rows\((.*?)\n\s*\)", src, flags=re.S)
    conditioned = [c for c in calls if "items_to_delete=" in c]
    assert conditioned and all("_save_row=_record_hold_row" in c for c in conditioned)


def test_hold_line_round_trips_every_dynamodb_type():
    from decimal import Decimal
    from boto3.dynamodb.types import Binary
    row = {"vehicleId": OLD_ID, "timestamp": Decimal(1730000006), "s": "12.5", "n_big": Decimal("1E+30"),
           "n_38": Decimal("12345678901234567890123456789012345678"), "n_frac": Decimal("37.774929123456789"),
           "b": Binary(b"\x00\x01\xff"), "ss": {"a", "b"}, "ns": {Decimal(1), Decimal("2.5")},
           "bs": {Binary(b"\x01"), Binary(b"\x02")}, "m": {"k": [Decimal(1), "x", None, True]}, "l": [],
           "null": None, "t": True, "f": False}
    table, back = mig._hold_line_to_item(mig._hold_line("cms-staging-storage-telemetry", row))
    assert table == "cms-staging-storage-telemetry"
    assert back == row
    assert type(back["s"]) is str and isinstance(back["ss"], set)


@mock_aws
def test_a_failed_save_still_restores_the_row_and_raises():
    ts = 1730000007
    r, tel, spec, snap = _setup([_wide_row(OLD_ID, ts)])
    late = sorted(k for k in snap[0] if k not in ("vehicleId", "timestamp"))[-1]
    tel.update_item(Key={"vehicleId": OLD_ID, "timestamp": ts},
                    UpdateExpression="SET #a = :v", ExpressionAttributeNames={"#a": late},
                    ExpressionAttributeValues={":v": -1})
    holds = []

    def bad_save(_t, _row):
        raise OSError("disk full")  # what the real writer can still hit (review c3 W3)

    with pytest.raises(OSError):
        mig._delete_key_rewrite_rows(r, STAGE, spec, OLD_ID, items_to_delete=snap,
                                     _on_hold=lambda a, t, k: holds.append(a), _save_row=bad_save)
    back = tel.get_item(Key={"vehicleId": OLD_ID, "timestamp": ts}).get("Item")
    assert back is not None and back[late] == -1, "a failed save must not skip the restore-put"
    assert holds == ["delete", "restore-put"], "the delete is on record before the save runs"


def test_record_hold_row_writes_hold_lines():
    src = open(mig.__file__).read()
    body = src[src.index("    def _record_hold_row("):]
    body = body[:body.index("\n    def ", 10) if "\n    def " in body[10:] else body.index("\n\n    #")]
    assert "_hold_line(" in body and "holds.jsonl" in body


@mock_aws
def test_main_writes_every_hold_row_to_holds_jsonl(tmp_path, monkeypatch):
    """main() --apply end to end (review c3 W3, from the reviewer's probe): two wide rows change just before the
    telemetry Phase 3 delete, so each is HOLD-restored; holds.jsonl must hold both full rows, readable back."""
    import json as _json
    from decimal import Decimal
    from boto3.dynamodb.types import Binary
    from _revin_fakes import FakeIdp
    from test_migrate_vehicle_id import _run, _cohort
    monkeypatch.setattr(mig, "_idp", lambda _region: FakeIdp(STAGE))
    c = boto3.client("dynamodb", region_name="us-west-2")
    create_cms_tables(c)
    r = boto3.resource("dynamodb", region_name="us-west-2")
    r.Table(f"cms-{STAGE}-storage-vehicles").put_item(Item={"vehicleId": OLD_ID, "vin": NEW_ID})
    tel = r.Table(f"cms-{STAGE}-storage-telemetry")
    rows = [dict(_wide_row(OLD_ID, 1730000101), zb=Binary(b"\x00\xff"), zn=Decimal("1E+30")),
            dict(_wide_row(OLD_ID, 1730000102), zs={"a", "b"}, zt="12.5")]
    for row in rows:
        tel.put_item(Item=row)
    real = mig._delete_key_rewrite_rows

    def wrapped(ddb, stage, spec, old, items_to_delete=None, **kw):
        if spec["suffix"] == "storage-telemetry" and items_to_delete:
            for it in items_to_delete:
                late = sorted(k for k in it if k not in ("vehicleId", "timestamp"))[-1]
                tel.update_item(Key={"vehicleId": it["vehicleId"], "timestamp": it["timestamp"]},
                                UpdateExpression="SET #a = :v", ExpressionAttributeNames={"#a": late},
                                ExpressionAttributeValues={":v": -7})
        return real(ddb, stage, spec, old, items_to_delete=items_to_delete, **kw)

    monkeypatch.setattr(mig, "_delete_key_rewrite_rows", wrapped)
    run_dir = tmp_path / "run"
    _run(["--stage", STAGE, "--map", _cohort(tmp_path, [{"old": OLD_ID, "new": NEW_ID}]),
          "--apply", "--run-dir", str(run_dir)])
    lines = (run_dir / "holds.jsonl").read_text().splitlines()
    assert len(lines) == 2, lines
    got = {}
    for ln in lines:
        t, row = mig._hold_line_to_item(ln)
        assert t == f"cms-{STAGE}-storage-telemetry"
        got[int(row["timestamp"])] = row
    for orig in rows:
        live = tel.get_item(Key={"vehicleId": OLD_ID, "timestamp": orig["timestamp"]})["Item"]
        assert got[int(orig["timestamp"])] == live, "holds.jsonl row must equal the row put back"
        assert len(live) == len(orig)
    acts = [_json.loads(x)["action"] for x in (run_dir / "writes.jsonl").read_text().splitlines()]
    assert acts.count("restore-put") == 2
