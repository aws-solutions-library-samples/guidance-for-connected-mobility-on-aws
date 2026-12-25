#!/usr/bin/env python3
"""Vehicle connection status from IoT lifecycle events (spec D7).

Spec: ``.kiro/specs/2026-12-10-one-cloud-connection-per-car/spec.md`` § D7, task T2.3-D
(red tests), implemented by T3.3. Lifecycle event shapes: ``docs/tech.md``
§ "One cloud connection per car" § 8.

Contract pinned here (attribute names are fixed by this file), per spec D7
"Write rule (2026-12-11, Group 2 review cycle 1)":
  the event ``clientId`` is the thing name, which is the VIN, not the ``vehicleId``.
  The row is resolved with a ``vin-index`` query (``vin = clientId``) and updated by
  its own ``vehicleId``. Zero rows or more than one row: no write. No row keyed by
  the VIN is ever created. On the resolved row:
    * ``connectionStatus``   ``connected`` | ``disconnected``
    * ``lastSeenAt``         ISO-8601, the event instant
    * ``connectionSource``   ``iot-lifecycle``
    * ``lifecycleEventMs``   event ``timestamp`` (int epoch ms)
    * ``lifecycleSessionId`` event ``sessionIdentifier``
  An event applies only when its timestamp is strictly newer than the stored
  ``lifecycleEventMs`` (an equal timestamp is dropped). A ``disconnected`` also needs
  the stored ``lifecycleSessionId`` to be absent or equal to the event's session. A
  ``disconnected`` with ``disconnectReason = DUPLICATE_CLIENTID`` is ignored for the
  vehicles row, in either SQS delivery order.

Events go through ``lambda_handler`` with an SQS-shaped batch, the way the deployed
Lambda receives them. Tables are moto-backed with the deployed key schemas
(``iot_stack.py`` for the IoT tables, ``storage_stack.py`` ``VehiclesTable`` PK
``vehicleId`` with the KEYS_ONLY ``vin-index`` GSI on ``vin``). The fixture is copied from ``test_lifecycle_handler.py`` on purpose.

Run from the worktree root::

    python -m pytest modules/cms_ui/source/handlers/iot_lifecycle_events/test_lifecycle_vehicle_connection.py -v
"""

import importlib.util
import json
import sys
import uuid
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace

import boto3
import pytest
from moto import mock_aws

_HANDLER_PATH = Path(__file__).with_name("lambda_function.py")

CONNECTIONS_TABLE = "cms-test-iot-connections"
SUBSCRIPTIONS_TABLE = "cms-test-iot-subscriptions"
TOPICS_TABLE = "cms-test-iot-topics"
VEHICLES_TABLE = "cms-test-storage-vehicles"
REGION = "us-west-2"

THING = "VIN0TEST000000001"  # test-only id
VEHICLE_ID = "VEH-TEST-0001"  # deliberately not the VIN
SEEDED_VEHICLE = {
    "vehicleId": VEHICLE_ID,
    "vin": THING,
    "make": "Meridian",
    "model": "TestModel",
    "enrollmentStatus": "ACTIVE",
}

VEHICLE_ATTRS = {
    "connectionStatus",
    "lastSeenAt",
    "connectionSource",
    "lifecycleEventMs",
    "lifecycleSessionId",
}

# A certificate-shaped principal (64 lowercase hex): only these sessions write the row (D7).
CERT_PRINCIPAL = "0123456789abcdef" * 4


def _create_tables(ddb):
    """Create the IoT tables (iot_stack.py schemas) and the vehicles table (storage_stack.py)."""
    ddb.create_table(
        TableName=CONNECTIONS_TABLE,
        KeySchema=[{"AttributeName": "client_id", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "client_id", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    ddb.create_table(
        TableName=SUBSCRIPTIONS_TABLE,
        KeySchema=[
            {"AttributeName": "client_id", "KeyType": "HASH"},
            {"AttributeName": "topic_filter", "KeyType": "RANGE"},
        ],
        AttributeDefinitions=[
            {"AttributeName": "client_id", "AttributeType": "S"},
            {"AttributeName": "topic_filter", "AttributeType": "S"},
        ],
        BillingMode="PAY_PER_REQUEST",
    )
    ddb.create_table(
        TableName=TOPICS_TABLE,
        KeySchema=[{"AttributeName": "topic_name", "KeyType": "HASH"}],
        AttributeDefinitions=[{"AttributeName": "topic_name", "AttributeType": "S"}],
        BillingMode="PAY_PER_REQUEST",
    )
    # storage_stack.py VehiclesTable: partition key vehicleId (STRING), no sort key,
    # plus the vin-index GSI (HASH vin, KEYS_ONLY) as storage_stack.py deploys it.
    ddb.create_table(
        TableName=VEHICLES_TABLE,
        KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
        AttributeDefinitions=[
            {"AttributeName": "vehicleId", "AttributeType": "S"},
            {"AttributeName": "vin", "AttributeType": "S"},
        ],
        GlobalSecondaryIndexes=[
            {
                "IndexName": "vin-index",
                "KeySchema": [{"AttributeName": "vin", "KeyType": "HASH"}],
                "Projection": {"ProjectionType": "KEYS_ONLY"},
            }
        ],
        BillingMode="PAY_PER_REQUEST",
    )


@pytest.fixture
def handler(monkeypatch):
    """Load the handler under moto with all tables in place and the vehicle seeded."""
    monkeypatch.delenv("AWS_ENDPOINT_URL", raising=False)
    monkeypatch.delenv("AWS_PROFILE", raising=False)
    monkeypatch.setenv("AWS_DEFAULT_REGION", REGION)
    monkeypatch.setenv("AWS_ACCESS_KEY_ID", "testing")
    monkeypatch.setenv("AWS_SECRET_ACCESS_KEY", "testing")
    monkeypatch.setenv("CONNECTIONS_TABLE", CONNECTIONS_TABLE)
    monkeypatch.setenv("SUBSCRIPTIONS_TABLE", SUBSCRIPTIONS_TABLE)
    monkeypatch.setenv("TOPICS_TABLE", TOPICS_TABLE)
    monkeypatch.setenv("VEHICLES_TABLE", VEHICLES_TABLE)
    monkeypatch.setenv("POWERTOOLS_TRACE_DISABLED", "true")

    with mock_aws():
        ddb = boto3.client("dynamodb", region_name=REGION)
        _create_tables(ddb)
        _resource().Table(VEHICLES_TABLE).put_item(Item=dict(SEEDED_VEHICLE))

        name = "iot_lifecycle_events_vehicle_connection_under_test"
        spec = importlib.util.spec_from_file_location(name, _HANDLER_PATH)
        mod = importlib.util.module_from_spec(spec)
        sys.modules[name] = mod
        try:
            spec.loader.exec_module(mod)
            yield mod
        finally:
            sys.modules.pop(name, None)


def _resource():
    return boto3.resource("dynamodb", region_name=REGION)


def _context():
    return SimpleNamespace(
        function_name="cms-test-iot-lifecycle-processor",
        function_version="$LATEST",
        memory_limit_in_mb=128,
        invoked_function_arn=f"arn:aws:lambda:{REGION}:123456789012:function:cms-test-iot-lifecycle-processor",
        aws_request_id=str(uuid.uuid4()),
        log_group_name="/aws/lambda/cms-test-iot-lifecycle-processor",
        log_stream_name="test",
        get_remaining_time_in_millis=lambda: 30000,
    )


def _sqs_event(*payloads):
    """An SQS batch carrying one lifecycle event per record, in the given order."""
    return {
        "Records": [
            {
                "messageId": str(uuid.uuid4()),
                "receiptHandle": "rh",
                "body": json.dumps(p),
                "attributes": {
                    "ApproximateReceiveCount": "1",
                    "SentTimestamp": "1700000000000",
                    "SenderId": "AIDATEST",
                    "ApproximateFirstReceiveTimestamp": "1700000000000",
                },
                "messageAttributes": {},
                "md5OfBody": "0",
                "eventSource": "aws:sqs",
                "eventSourceARN": f"arn:aws:sqs:{REGION}:123456789012:cms-test-iot-lifecycle",
                "awsRegion": REGION,
            }
            for p in payloads
        ]
    }


def _send(handler, *payloads):
    """Deliver events one SQS batch each, in order, and require no partial failures."""
    for p in payloads:
        result = handler.lambda_handler(_sqs_event(p), _context())
        assert result == {"batchItemFailures": []}, f"handler failed {p}: {result}"


def _connected(client_id, ts, session, principal=CERT_PRINCIPAL):
    return {
        "clientId": client_id,
        "timestamp": ts,
        "eventType": "connected",
        "sessionIdentifier": session,
        "principalIdentifier": principal,
        "ipAddress": "10.0.0.1",
        "versionNumber": 0,
    }


def _disconnected(client_id, ts, session, reason="CLIENT_INITIATED_DISCONNECT", principal=CERT_PRINCIPAL):
    return {
        "clientId": client_id,
        "timestamp": ts,
        "eventType": "disconnected",
        "sessionIdentifier": session,
        "principalIdentifier": principal,
        "clientInitiatedDisconnect": reason == "CLIENT_INITIATED_DISCONNECT",
        "disconnectReason": reason,
        "versionNumber": 0,
    }


def _vehicle_row(vehicle_id=VEHICLE_ID):
    return _resource().Table(VEHICLES_TABLE).get_item(Key={"vehicleId": vehicle_id}).get("Item")


def _all_rows():
    return _resource().Table(VEHICLES_TABLE).scan()["Items"]


def _assert_table_keys(*extra):
    """The vehicles table holds exactly the seeded keys: no row keyed by the VIN appears."""
    assert {r["vehicleId"] for r in _all_rows()} == {VEHICLE_ID, *extra}


def _assert_connection(row, status, event_ms, session):
    """The vehicles row carries the seeded attributes plus exactly the five D7 attributes."""
    assert row is not None, "vehicles row missing"
    assert set(row) == set(SEEDED_VEHICLE) | VEHICLE_ATTRS
    assert {k: row[k] for k in SEEDED_VEHICLE} == SEEDED_VEHICLE
    assert {
        "connectionStatus": row["connectionStatus"],
        "connectionSource": row["connectionSource"],
        "lifecycleEventMs": row["lifecycleEventMs"],
        "lifecycleSessionId": row["lifecycleSessionId"],
    } == {
        "connectionStatus": status,
        "connectionSource": "iot-lifecycle",
        "lifecycleEventMs": event_ms,
        "lifecycleSessionId": session,
    }
    seen = datetime.fromisoformat(str(row["lastSeenAt"]).replace("Z", "+00:00"))
    if seen.tzinfo is None:
        seen = seen.replace(tzinfo=timezone.utc)
    assert seen == datetime.fromtimestamp(event_ms / 1000, tz=timezone.utc), (
        f"lastSeenAt {row['lastSeenAt']!r} is not the event instant {event_ms} ms"
    )


# ── Write rule (T3.3) ────────────────────────────────────────────────────────

def test_connected_writes_vehicle_connection(handler):
    _send(handler, _connected(THING, 1700000000123, "S1"))

    _assert_connection(_vehicle_row(), "connected", 1700000000123, "S1")
    _assert_table_keys()


def test_older_event_does_not_overwrite_newer(handler):
    """SQS reordering: the disconnect (t=2000) lands before the connect (t=1000)."""
    _send(
        handler,
        _disconnected(THING, 2000, "S1", reason="MQTT_KEEP_ALIVE_TIMEOUT"),
        _connected(THING, 1000, "S1"),
    )

    _assert_connection(_vehicle_row(), "disconnected", 2000, "S1")
    _assert_table_keys()


def test_duplicate_clientid_kick_keeps_new_session_connected(handler):
    """Reconnect as the same clientId kicks S1; its later disconnect must not mark the car offline."""
    _send(
        handler,
        _connected(THING, 2000, "S2"),
        _disconnected(THING, 2500, "S1", reason="DUPLICATE_CLIENTID"),
    )

    _assert_connection(_vehicle_row(), "connected", 2000, "S2")
    _assert_table_keys()


def test_same_session_disconnect_marks_disconnected(handler):
    _send(
        handler,
        _connected(THING, 1000, "S1"),
        _disconnected(THING, 2000, "S1", reason="MQTT_KEEP_ALIVE_TIMEOUT"),
    )

    _assert_connection(_vehicle_row(), "disconnected", 2000, "S1")
    _assert_table_keys()


def test_duplicate_clientid_kick_before_new_connect_keeps_car_connected(handler):
    """Reverse SQS order: S1 stored, the kick of S1 lands, then S2's (older-stamped) connect."""
    _send(
        handler,
        _connected(THING, 1000, "S1"),
        _disconnected(THING, 2500, "S1", reason="DUPLICATE_CLIENTID"),
        _connected(THING, 2000, "S2"),
    )

    _assert_connection(_vehicle_row(), "connected", 2000, "S2")
    _assert_table_keys()


def test_duplicate_clientid_kick_alone_is_ignored(handler):
    _send(
        handler,
        _connected(THING, 1000, "S1"),
        _disconnected(THING, 2500, "S1", reason="DUPLICATE_CLIENTID"),
    )

    _assert_connection(_vehicle_row(), "connected", 1000, "S1")
    _assert_table_keys()


def test_equal_timestamp_event_is_dropped(handler):
    _send(
        handler,
        _connected(THING, 1000, "S1"),
        _disconnected(THING, 1000, "S1", reason="MQTT_KEEP_ALIVE_TIMEOUT"),
    )

    _assert_connection(_vehicle_row(), "connected", 1000, "S1")
    _assert_table_keys()


def test_stale_session_disconnect_keeps_new_session_connected(handler):
    _send(
        handler,
        _connected(THING, 2000, "S2"),
        _disconnected(THING, 3000, "S1", reason="MQTT_KEEP_ALIVE_TIMEOUT"),
    )

    _assert_connection(_vehicle_row(), "connected", 2000, "S2")
    _assert_table_keys()


# ── Guards: pass today and after T3.3 ────────────────────────────────────────

@pytest.mark.parametrize("client_id", [f"{THING}-sim", f"{THING}-sim-run1"])
def test_suffixed_client_ids_leave_vehicle_row_unchanged(handler, client_id):
    """Only clientId == thing name writes the row; sidecar-style suffixes never do."""
    _send(
        handler,
        _connected(client_id, 1000, "S-sim"),
        _disconnected(client_id, 2000, "S-sim"),
    )

    assert _vehicle_row() == SEEDED_VEHICLE
    assert _all_rows() == [SEEDED_VEHICLE]
    _assert_table_keys()


def test_unknown_vin_creates_no_vehicle_row(handler):
    """A VIN with no vehicles row: nothing is written, no row keyed by the VIN appears."""
    _send(handler, _connected("VIN0TEST000000099", 1000, "S1"))

    assert _all_rows() == [SEEDED_VEHICLE]
    _assert_table_keys()


def test_two_rows_with_same_vin_are_not_written(handler):
    """More than one row for the VIN: fail closed, neither row changes."""
    other = dict(SEEDED_VEHICLE, vehicleId="VEH-TEST-0002", model="OtherModel")
    _resource().Table(VEHICLES_TABLE).put_item(Item=dict(other))

    _send(handler, _connected(THING, 1000, "S1"))

    assert _vehicle_row() == SEEDED_VEHICLE
    assert _vehicle_row("VEH-TEST-0002") == other
    _assert_table_keys("VEH-TEST-0002")


def test_connections_table_still_written(handler):
    _send(handler, _connected(THING, 1700000000123, "S1"))

    rows = _resource().Table(CONNECTIONS_TABLE).scan()["Items"]
    assert len(rows) == 1
    row = rows[0]
    assert {
        k: row[k]
        for k in (
            "client_id",
            "session_identifier",
            "thing_name",
            "ip_address",
            "principal_identifier",
            "connect_timestamp",
            "status",
            "protocol",
        )
    } == {
        "client_id": THING,
        "session_identifier": "S1",
        "thing_name": THING,
        "ip_address": "10.0.0.1",
        "principal_identifier": CERT_PRINCIPAL,
        "connect_timestamp": 1700000000123,
        "status": "CONNECTED",
        "protocol": "MQTT",
    }


# ── Certificate sessions only, and no stub rows (spec D7, security review Group 2) ──

@pytest.mark.parametrize(
    "principal",
    [
        "a" * 63,
        "a" * 65,
        CERT_PRINCIPAL.upper(),
        CERT_PRINCIPAL + "\n",
        "AIDAEXAMPLE:session",
        "us-west-2:0f1e2d3c-4b5a-6978-8796-a5b4c3d2e1f0",
    ],
    ids=["63-hex", "65-hex", "upper-hex", "hex-newline", "iam-shaped", "cognito-shaped"],
)
def test_non_certificate_principal_leaves_vehicle_row_unchanged(handler, principal):
    _send(
        handler,
        _connected(THING, 1000, "S1", principal=principal),
        _disconnected(THING, 2000, "S1", reason="MQTT_KEEP_ALIVE_TIMEOUT", principal=principal),
    )

    assert _vehicle_row() == SEEDED_VEHICLE
    _assert_table_keys()


def test_non_certificate_disconnect_does_not_demote_certificate_session(handler):
    """An IAM session using the VIN as client ID cannot mark the car disconnected."""
    _send(
        handler,
        _connected(THING, 1000, "S1"),
        _disconnected(THING, 2000, "S1", reason="MQTT_KEEP_ALIVE_TIMEOUT", principal="AIDAEXAMPLE:session"),
    )

    _assert_connection(_vehicle_row(), "connected", 1000, "S1")


def test_row_deleted_between_query_and_update_is_not_recreated(handler, monkeypatch):
    """The vin-index Query finds the row, it is deleted, then the update must not insert a stub."""
    table = handler.vehicles_table
    real_query = table.query

    def query_then_delete(**kwargs):
        resp = real_query(**kwargs)
        _resource().Table(VEHICLES_TABLE).delete_item(Key={"vehicleId": VEHICLE_ID})
        return resp

    monkeypatch.setattr(table, "query", query_then_delete)

    _send(handler, _connected(THING, 1000, "S1"))

    assert _all_rows() == []


def test_vehicles_query_uses_vin_index_and_update_is_keyed_by_vehicle_id(handler, monkeypatch):
    """Row resolution goes through vin-index; the update is keyed by vehicleId, never the VIN."""
    table = handler.vehicles_table
    calls = []
    real_query, real_update = table.query, table.update_item

    def rec_query(**kwargs):
        calls.append(("query", kwargs["IndexName"]))
        return real_query(**kwargs)

    def rec_update(**kwargs):
        calls.append(("update", kwargs["Key"]["vehicleId"], kwargs["ReturnValues"]))
        return real_update(**kwargs)

    monkeypatch.setattr(table, "query", rec_query)
    monkeypatch.setattr(table, "update_item", rec_update)

    _send(handler, _connected(THING, 1000, "S1"), _connected(f"{THING}-sim", 2000, "S2"))

    assert calls == [("query", "vin-index"), ("update", VEHICLE_ID, "NONE")]


def test_two_rows_with_same_vin_logs_an_error(handler, monkeypatch):
    other = dict(SEEDED_VEHICLE, vehicleId="VEH-TEST-0002")
    _resource().Table(VEHICLES_TABLE).put_item(Item=dict(other))
    errors = []
    monkeypatch.setattr(handler.logger, "error", lambda msg, *a, **k: errors.append(msg))

    _send(handler, _connected(THING, 1000, "S1"))

    assert errors == [f"2 vehicles rows for VIN {THING}; not writing connection status"]


def test_non_conditional_update_error_fails_the_record(handler, monkeypatch):
    """Only ConditionalCheckFailedException is swallowed; other errors reach SQS as a batch failure."""
    from botocore.exceptions import ClientError

    def throttled(**kwargs):
        raise ClientError(
            {"Error": {"Code": "ProvisionedThroughputExceededException", "Message": "slow down"}},
            "UpdateItem",
        )

    monkeypatch.setattr(handler.vehicles_table, "update_item", throttled)
    event = _sqs_event(_connected(THING, 1000, "S1"))

    # Every record in the batch failed, so Powertools raises rather than returning a
    # partial response: the whole batch goes back to SQS.
    with pytest.raises(Exception, match="ProvisionedThroughputExceededException"):
        handler.lambda_handler(event, _context())
