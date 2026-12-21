# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
#
# T3.2 (spec 2026-12-10-one-cloud-connection-per-car, D6): the SOVD response handler
# accepts `encoding: "gzip+base64"` responses from the sidecar and stores them exactly
# as the same logical response sent inline; anything it cannot decode is stored as a
# FAILED response with reason RESPONSE_DECODE_FAILED and no response data.

import base64
import gzip
import importlib
import json
import os
import sys
from datetime import datetime, timezone

import boto3
import pytest
from boto3.dynamodb.conditions import Attr
from moto import mock_aws

_STAGE = "test"
_REGION = "us-west-2"
_COMMANDS_TABLE = f"cms-{_STAGE}-storage-commands"
_DTC_HISTORY_TABLE = f"cms-{_STAGE}-storage-dtc-history"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ["DEPLOYMENT_STAGE"] = _STAGE
os.environ["COMMANDS_TABLE"] = _COMMANDS_TABLE
os.environ["DTC_HISTORY_TABLE"] = _DTC_HISTORY_TABLE

_COMMANDS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_PACKAGE_DIR = os.path.join(_COMMANDS_DIR, "package")
for p in (_PACKAGE_DIR, _COMMANDS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

_VIN = "1FT8W3DT5MEC55401"
_VEHICLE_ID = "VEH-TEST-001"
_TOPIC = f"cms/commands/things/{_VIN}/executions/cmd-enc-1/sovd/response"
_FIXED_NOW = datetime(2026, 12, 11, 12, 0, 0, tzinfo=timezone.utc)
_SEEDED_KEYS = {"commandId", "vehicleId", "vin", "commandType", "status", "timestamp"}
_FAILED_KEYS = _SEEDED_KEYS | {"respondedAt", "updatedAt", "latencyMs", "reason"}


@pytest.fixture
def tables():
    with mock_aws():
        client = boto3.client("dynamodb", region_name=_REGION)
        client.create_table(
            TableName=_COMMANDS_TABLE,
            KeySchema=[{"AttributeName": "commandId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "commandId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )
        client.create_table(
            TableName=_DTC_HISTORY_TABLE,
            KeySchema=[
                {"AttributeName": "vehicleId", "KeyType": "HASH"},
                {"AttributeName": "timestamp", "KeyType": "RANGE"},
            ],
            AttributeDefinitions=[
                {"AttributeName": "vehicleId", "AttributeType": "S"},
                {"AttributeName": "timestamp", "AttributeType": "N"},
                {"AttributeName": "activeCode", "AttributeType": "S"},
            ],
            GlobalSecondaryIndexes=[{
                "IndexName": "active-code-index",
                "KeySchema": [
                    {"AttributeName": "vehicleId", "KeyType": "HASH"},
                    {"AttributeName": "activeCode", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }],
            BillingMode="PAY_PER_REQUEST",
        )
        ddb = boto3.resource("dynamodb", region_name=_REGION)
        yield ddb.Table(_COMMANDS_TABLE), ddb.Table(_DTC_HISTORY_TABLE)


@pytest.fixture
def mod(tables, monkeypatch):
    sys.modules.pop("command_response_handler", None)
    import command_response_handler as m  # noqa: E402
    importlib.reload(m)

    class _FixedDatetime(datetime):
        @classmethod
        def now(cls, tz=None):
            return _FIXED_NOW

    monkeypatch.setattr(m, "datetime", _FixedDatetime)
    yield m


def _seed(commands_table, status="SENT"):
    commands_table.put_item(Item={
        "commandId": "cmd-enc-1",
        "vehicleId": _VEHICLE_ID,
        "vin": _VIN,
        "commandType": "read_dtcs",
        "status": status,
        "timestamp": 1785854347000,
    })


def _logical_body() -> dict:
    """The response the sidecar builds, without the IoT-rule-injected topic."""
    return {
        "correlation_id": "cmd-enc-1",
        "status": "SUCCEEDED",
        "command_type": "sovd_read_dtcs",
        "latency_ms": 1400,
        "storage_uri": None,
        "components": {
            "ECU_ENGINE": {
                "id": "ECU_ENGINE",
                "protocol": "ISO 15765-4",
                "dtcs": [{
                    "code": "P0420",
                    "status": "confirmed",
                    "description": "Catalyst System Efficiency Below Threshold",
                    "occurrence_count": 1,
                    "first_seen_ms": 1735000000000,
                    "last_seen_ms": 1735000000000,
                    "freeze_frame": {
                        "engineRpm": {"value": 2800, "unit": "rpm",
                                      "timestamp": "2026-08-31T00:00:00Z"},
                        # An int: a float here makes the existing dtc-history write fail
                        # (boto3 refuses floats) on both paths, which would hide a row diff.
                        "coolantTemp": {"value": 88, "unit": "degC",
                                        "timestamp": "2026-08-31T00:00:00Z"},
                    },
                }],
            }
        },
    }


def _gzip_b64(raw: bytes) -> str:
    return base64.b64encode(gzip.compress(raw)).decode("ascii")


def _encoded_event(data, encoding="gzip+base64", body=None) -> dict:
    body = body or _logical_body()
    return {
        "topic": _TOPIC,
        "correlation_id": body["correlation_id"],
        "status": body["status"],
        "command_type": body["command_type"],
        "encoding": encoding,
        "data": data,
    }


def _run(mod, tables, event, seed_status="SENT"):
    commands_table, dtc_table = tables
    _seed(commands_table, seed_status)
    mod.handler(event, None)
    item = commands_table.get_item(Key={"commandId": "cmd-enc-1"})["Item"]
    rows = dtc_table.scan(FilterExpression=Attr("vehicleId").eq(_VEHICLE_ID))["Items"]
    return item, rows


def _reset(tables):
    commands_table, dtc_table = tables
    commands_table.delete_item(Key={"commandId": "cmd-enc-1"})
    for row in dtc_table.scan()["Items"]:
        dtc_table.delete_item(Key={"vehicleId": row["vehicleId"], "timestamp": row["timestamp"]})


# --- MUST 1 + 4: encoded and inline store the same item; no encoding = inline path ---

def test_encoded_response_stored_exactly_as_inline(mod, tables):
    inline_event = {"topic": _TOPIC, **_logical_body()}
    assert "encoding" not in inline_event
    inline_item, inline_rows = _run(mod, tables, inline_event)
    assert inline_item["status"] == "SUCCEEDED"
    assert "response" in inline_item, "inline path must store the response map"

    _reset(tables)
    raw = json.dumps(_logical_body(), separators=(",", ":")).encode("utf-8")
    encoded_item, encoded_rows = _run(mod, tables, _encoded_event(_gzip_b64(raw)))

    assert encoded_item == inline_item
    assert encoded_rows == inline_rows
    assert len(encoded_rows) == 1


# --- MUST 2: anything undecodable is stored FAILED, never raised, no data stored ---

_VALID_RAW = json.dumps(_logical_body(), separators=(",", ":")).encode("utf-8")
_VALID_B64 = _gzip_b64(_VALID_RAW)
# 2 MiB of JSON (a string of zeros) gzips to a few KB: a decompression bomb past the decode cap.
_BOMB = json.dumps({**_logical_body(), "pad": "0" * (2 * 1024 * 1024)}).encode("utf-8")

_BAD_CASES = {
    "bad_base64": ("gzip+base64", "!!!not-base64!!!"),
    # Valid base64 with a stray character: a non-strict decoder silently drops it.
    "non_strict_base64": ("gzip+base64", _VALID_B64[:8] + "*" + _VALID_B64[8:]),
    "bad_gzip": ("gzip+base64", base64.b64encode(b"this is not gzip").decode("ascii")),
    "truncated_gzip": ("gzip+base64", base64.b64encode(gzip.compress(_VALID_RAW)[:-12]).decode("ascii")),
    "over_cap": ("gzip+base64", _gzip_b64(_BOMB)),
    "not_json": ("gzip+base64", _gzip_b64(b"\xff\xfe not json")),
    # ~100k levels of nesting: json raises RecursionError, which must map to a decode failure.
    "deep_nesting": ("gzip+base64", _gzip_b64(b"[" * 100_000 + b"]" * 100_000)),
    "json_not_object": ("gzip+base64", _gzip_b64(b'[{"components":{}}]')),
    "unknown_encoding": ("zstd+base64", _VALID_B64),
    "null_encoding": (None, _VALID_B64),
    "data_not_string": ("gzip+base64", 12345),
    "data_missing": ("gzip+base64", None),
    "body_contradicts_envelope": (
        "gzip+base64",
        _gzip_b64(json.dumps({**_logical_body(), "correlation_id": "other-cmd"}).encode("utf-8")),
    ),
}


@pytest.mark.parametrize("case", sorted(_BAD_CASES))
def test_undecodable_response_stored_as_failed(mod, tables, case):
    encoding, data = _BAD_CASES[case]
    event = _encoded_event(data, encoding=encoding)
    if data is None:
        del event["data"]
    item, rows = _run(mod, tables, event)

    assert item["status"] == "FAILED"
    assert item["reason"] == "RESPONSE_DECODE_FAILED"
    assert set(item) == _FAILED_KEYS
    assert rows == []


def test_decode_failure_does_not_overwrite_succeeded(mod, tables):
    item, rows = _run(mod, tables, _encoded_event("!!!"), seed_status="SUCCEEDED")
    assert item["status"] == "SUCCEEDED"
    assert set(item) == _SEEDED_KEYS
    assert rows == []


def test_decode_failure_on_wrong_vin_topic_writes_nothing(mod, tables):
    event = _encoded_event("!!!")
    event["topic"] = "cms/commands/things/WRONGVIN000000000/executions/cmd-enc-1/sovd/response"
    item, rows = _run(mod, tables, event)
    assert item["status"] == "SENT"
    assert set(item) == _SEEDED_KEYS
    assert rows == []


# --- D6: a decoded response over the 80 KB inline limit is still stored (architect, 2026-12-11) ---

def _big_body(target_bytes: int) -> dict:
    body = _logical_body()
    ecu = body["components"]["ECU_ENGINE"]
    dtc = ecu["dtcs"][0]
    ecu["dtcs"] = [dict(dtc, code=f"P{i:04d}") for i in range(4000)]
    while len(json.dumps(body, separators=(",", ":"))) > target_bytes:
        ecu["dtcs"].pop()
    return body


def test_decoded_response_over_80kb_is_stored(mod, tables):
    body = _big_body(95 * 1024)
    raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
    assert 80 * 1024 < len(raw) <= 95 * 1024
    item, _ = _run(mod, tables, _encoded_event(_gzip_b64(raw), body=body))
    assert item["status"] == "SUCCEEDED"
    assert set(item["response"]["components"]["ECU_ENGINE"]["dtcs"][i]["code"]
               for i in range(len(body["components"]["ECU_ENGINE"]["dtcs"]))) == \
        {d["code"] for d in body["components"]["ECU_ENGINE"]["dtcs"]}


def test_decoded_response_over_store_limit_is_not_stored(mod, tables):
    body = _big_body(315 * 1024)  # over the 300 KB store limit, under the 320 KB decode cap
    raw = json.dumps(body, separators=(",", ":")).encode("utf-8")
    assert mod._DECODED_RESPONSE_INLINE_MAX_BYTES < len(raw) <= mod._SOVD_DECODED_MAX_BYTES
    item, _ = _run(mod, tables, _encoded_event(_gzip_b64(raw), body=body))
    assert item["status"] == "SUCCEEDED"
    assert "response" not in item


def test_decompression_is_bounded_per_call(mod, monkeypatch):
    """Security review Group 3, Warning 3: the cap must bound work, not only the result.

    Every decompress call asks for at most one chunk, so a bomb never inflates past
    cap + one chunk in memory. A one-shot decompress (then a size check) fails here.
    """
    import zlib as _zlib
    seen = []
    real = _zlib.decompressobj

    class _Rec:
        def __init__(self, *a, **k):
            self._d = real(*a, **k)

        def decompress(self, data, max_length=0):
            out = self._d.decompress(data, max_length)
            seen.append((max_length, len(out)))
            return out

        def __getattr__(self, name):
            return getattr(self._d, name)

    monkeypatch.setattr(mod.zlib, "decompressobj", _Rec)
    bomb = gzip.compress(b"\0" * (64 * 1024 * 1024))
    with pytest.raises(mod._SovdDecodeError):
        mod._gunzip_capped(bomb, mod._SOVD_DECODED_MAX_BYTES)
    assert seen and all(0 < m <= mod._SOVD_DECODE_CHUNK_BYTES for m, _ in seen)
    assert sum(n for _, n in seen) <= mod._SOVD_DECODED_MAX_BYTES + mod._SOVD_DECODE_CHUNK_BYTES


def test_item_too_large_keeps_terminal_status(mod, tables, monkeypatch):
    """A response map DynamoDB rejects (item over 400 KB) is dropped; the status still commits."""
    from botocore.exceptions import ClientError
    real_update = mod.COMMANDS_TABLE.update_item
    calls = []

    def update(**kw):
        calls.append(kw)
        if "#resp" in kw.get("ExpressionAttributeNames", {}):
            raise ClientError({"Error": {"Code": "ValidationException",
                                         "Message": "Item size has exceeded the maximum allowed size"}},
                              "UpdateItem")
        return real_update(**kw)

    monkeypatch.setattr(mod.COMMANDS_TABLE, "update_item", update)
    raw = json.dumps(_logical_body(), separators=(",", ":")).encode("utf-8")
    item, _ = _run(mod, tables, _encoded_event(_gzip_b64(raw)))
    assert item["status"] == "SUCCEEDED"
    assert "response" not in item
    assert [("#resp" in c.get("ExpressionAttributeNames", {})) for c in calls if c["Key"] == {"commandId": "cmd-enc-1"}][-2:] == [True, False]
