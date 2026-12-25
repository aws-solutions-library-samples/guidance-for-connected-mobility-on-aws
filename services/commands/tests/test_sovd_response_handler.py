# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
#
# Tests for the SOVD branch of services/commands/command_response_handler.py
# Spec: 2026-09-29-dtc-clear-and-injection-truth-model §D-4
#
# DDB tables used:
#   cms-test-storage-commands     — keyed by commandId (string)
#   cms-test-storage-dtc-history  — keyed by vehicleId (HASH) + timestamp (RANGE)
#                                   real production schema; active-code-index GSI
#
# All AWS calls use moto==5.0.10 (matching test_command_response_handler.py).
# Task 2.3: the wrong-schema `tables` fixture (dtcCode RANGE) was removed; all
# tests now use `tables_real_schema` / `handler_mod_real_schema`.

import importlib
import os
import sys
from decimal import Decimal

import boto3
import pytest
from moto import mock_aws

# ---------------------------------------------------------------------------
# Environment bootstrap (must happen before the handler module imports boto3)
# ---------------------------------------------------------------------------

_STAGE = "test"
_REGION = "us-west-2"
_COMMANDS_TABLE = f"cms-{_STAGE}-storage-commands"
_DTC_HISTORY_TABLE = f"cms-{_STAGE}-storage-dtc-history"
_SOVD_BUCKET = f"cms-{_STAGE}-storage-sovd-responses"

os.environ.setdefault("AWS_DEFAULT_REGION", _REGION)
os.environ.setdefault("AWS_ACCESS_KEY_ID", "test")
os.environ.setdefault("AWS_SECRET_ACCESS_KEY", "test")
os.environ["DEPLOYMENT_STAGE"] = _STAGE
os.environ["COMMANDS_TABLE"] = _COMMANDS_TABLE
os.environ["DTC_HISTORY_TABLE"] = _DTC_HISTORY_TABLE

# Ensure the commands dir is on sys.path so `import command_response_handler` works
_COMMANDS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_PACKAGE_DIR = os.path.join(_COMMANDS_DIR, "package")
for p in (_PACKAGE_DIR, _COMMANDS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)


# ---------------------------------------------------------------------------
# Shared fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def aws_mocked():
    """Activate moto mocking for the full test."""
    with mock_aws():
        yield


# ---------------------------------------------------------------------------
# NOTE (task 2.3): the wrong-schema `tables` fixture and its `handler_mod`
# dependent were removed here.  Both created dtc-history with key
# (vehicleId HASH, dtcCode RANGE) — a table shape that does not exist in
# production.  That schema matched the broken item (dtcCode present,
# timestamp absent) and allowed tests to pass against a nonexistent layout,
# which is how D5 survived.  All tests now use `tables_real_schema` and
# `handler_mod_real_schema` (defined below, near the Task 1.1 section).
# ---------------------------------------------------------------------------


def _seed_command(commands_table, command_id: str, status: str = "SENT") -> None:
    commands_table.put_item(Item={
        "commandId": command_id,
        "vehicleId": "VEH-TEST-001",
        # FG7.1: vin is written onto the commands row at issue time by
        # commands_lambda._send_sovd_command.  It must differ from vehicleId
        # to satisfy mutation-2 of the VIN cross-check: comparing topic VIN
        # ("1FT8W3DT5MEC55401") against vehicleId ("VEH-TEST-001") must fail.
        "vin": "1FT8W3DT5MEC55401",
        "commandType": "read_dtcs",
        "status": status,
        "timestamp": 1785854347000,
    })


def _make_sovd_read_event(
    command_id: str,
    vehicle_id: str = "VEH-TEST-001",
    storage_uri=None,
    components=None,
) -> dict:
    """Build an IoT rule event for a sovd_read_dtcs response.

    Production shape: the SOVD IoT rule at commands_stack.py:389 projects only
    topic() — NOT vehicleId.  The sidecar publishes {correlation_id, status,
    components, latency_ms, storage_uri}; no vehicleId in the payload either.
    vehicleId is intentionally absent from this event so the handler's read of
    the commands row is the only path that yields a vehicle_id.  Do NOT add
    'vehicleId' back here — that is the defect this fixture was corrected to close.
    vehicle_id is kept as a parameter only to seed the commands row via
    _seed_command, not to inject into the event.
    """
    if components is None:
        components = {
            "ECU_ENGINE": {
                "id": "ECU_ENGINE",
                "protocol": "ISO 15765-4",
                "dtcs": [
                    {
                        "code": "P0420",
                        "status": "confirmed",
                        "occurrence_count": 1,
                        "first_seen_ms": 1735000000000,
                        "last_seen_ms": 1735000000000,
                        "freeze_frame": {
                            "engineRpm": {"value": 2800, "unit": "rpm",
                                         "timestamp": "2026-08-31T00:00:00Z"},
                            "coolantTemp": {"value": 88, "unit": "degC",
                                           "timestamp": "2026-08-31T00:00:00Z"},
                        },
                    }
                ],
            }
        }

    # vehicle_id NOT included — production SOVD IoT rule never projects vehicleId.
    # See field-provenance block in command_response_handler._handle_sovd_response.
    event = {
        "topic": "cms/commands/things/1FT8W3DT5MEC55401/executions/corr-001/sovd/response",
        "commandId": command_id,
        "correlationId": "corr-001",
        "commandType": "sovd_read_dtcs",
        "status": "SUCCEEDED",
        "components": components,
        "storage_uri": storage_uri,
        "latency_ms": 1400,
    }
    return event


# ---------------------------------------------------------------------------
# Test: below-threshold — inline components, no S3 key
# ---------------------------------------------------------------------------

def test_sovd_response_below_threshold_inlines(tables_real_schema, handler_mod_real_schema):
    """HARD GATE G: S3 branch does NOT fire when response payload is under 80 KB.

    When storage_uri is None (inline payload), the handler must:
    - Write dtc-history rows for each DTC in each component.
    - NOT write an s3Key field to the commands row.
    """
    commands_table, dtc_history_table = tables_real_schema
    _seed_command(commands_table, "cmd-inline-1")

    event = _make_sovd_read_event("cmd-inline-1", storage_uri=None)
    handler_mod_real_schema.handler(event, None)

    # Verify dtc-history row was written (real schema: scan by code, not get_item by dtcCode)
    rows = dtc_history_table.scan(
        FilterExpression=boto3.dynamodb.conditions.Attr("vehicleId").eq("VEH-TEST-001")
        & boto3.dynamodb.conditions.Attr("code").eq("P0420")
    ).get("Items", [])
    assert len(rows) == 1, "dtc-history row should be written for inline response"
    assert rows[0]["source"] == "sovd"

    # Verify NO s3Key on commands row
    cmd_row = commands_table.get_item(Key={"commandId": "cmd-inline-1"}).get("Item", {})
    assert "s3Key" not in cmd_row, (
        "commands row must NOT carry s3Key when storage_uri is None (no S3 upload)"
    )


# ---------------------------------------------------------------------------
# Test: over-threshold — S3 key stored, dtc-history still written from summary
# ---------------------------------------------------------------------------

def test_sovd_response_over_threshold_uses_s3(tables_real_schema, handler_mod_real_schema):
    """HARD GATE G: response handler writes S3 key (not URL) to commands row when storage_uri present.

    When the sidecar uploads the full payload to S3 and provides storage_uri,
    the handler must:
    - Extract the S3 object KEY from the URI and store it on the commands row.
    - NOT store the full pre-signed URL or the s3:// URI.
    - Still write dtc-history rows from the payload's components (summary).
    """
    commands_table, dtc_history_table = tables_real_schema
    _seed_command(commands_table, "cmd-s3-1")

    storage_uri = "s3://cms-test-storage-sovd-responses/VEH-TEST-001/corr-s3-1.json"
    event = _make_sovd_read_event("cmd-s3-1", storage_uri=storage_uri)
    handler_mod_real_schema.handler(event, None)

    # Verify commands row has s3Key — the KEY portion only, not the full URI
    cmd_row = commands_table.get_item(Key={"commandId": "cmd-s3-1"}).get("Item", {})
    assert "s3Key" in cmd_row, "commands row must carry s3Key when storage_uri is present"
    s3_key = cmd_row["s3Key"]
    # Key should be the path component, not the full s3:// URI
    assert not s3_key.startswith("s3://"), (
        f"s3Key must be the object key, not the full URI. Got: {s3_key!r}"
    )
    assert "VEH-TEST-001/corr-s3-1.json" in s3_key, (
        f"s3Key should contain the object key path. Got: {s3_key!r}"
    )

    # dtc-history rows should still be written from the inline components summary
    # (real schema: scan by code, not get_item by dtcCode)
    rows = dtc_history_table.scan(
        FilterExpression=boto3.dynamodb.conditions.Attr("vehicleId").eq("VEH-TEST-001")
        & boto3.dynamodb.conditions.Attr("code").eq("P0420")
    ).get("Items", [])
    assert len(rows) == 1, "dtc-history row should be written even for S3-path response"


# ---------------------------------------------------------------------------
# Test: no pre-signed URL in any DDB row
# ---------------------------------------------------------------------------

def test_history_row_has_no_presigned_url(tables_real_schema, handler_mod_real_schema):
    """R2: dtc-history and commands DDB rows store the S3 object key, never a pre-signed URL.

    Pre-signed URLs contain query-string parameters like X-Amz-Signature and
    X-Amz-Expires.  Storing them would embed a bearer token with a fixed expiry
    in the audit record.  The handler must never write such strings.

    Migrated from wrong-schema `tables` fixture (task 2.3): now uses the real
    (vehicleId HASH, timestamp RANGE) key schema.  Row lookup uses scan instead
    of get_item(dtcCode=...) because dtcCode is not a key attribute.
    """
    commands_table, dtc_history_table = tables_real_schema
    _seed_command(commands_table, "cmd-nopresign-1")

    storage_uri = "s3://cms-test-storage-sovd-responses/VEH-TEST-001/corr-nopresign.json"
    event = _make_sovd_read_event("cmd-nopresign-1", storage_uri=storage_uri)
    handler_mod_real_schema.handler(event, None)

    # Check commands row
    cmd_row = commands_table.get_item(Key={"commandId": "cmd-nopresign-1"}).get("Item", {})
    for field_name, field_value in cmd_row.items():
        value_str = str(field_value)
        assert "X-Amz-Signature" not in value_str, (
            f"commands row field '{field_name}' contains X-Amz-Signature — "
            f"pre-signed URL must not be stored in DDB"
        )
        assert "X-Amz-Expires" not in value_str, (
            f"commands row field '{field_name}' contains X-Amz-Expires — "
            f"pre-signed URL must not be stored in DDB"
        )

    # Check dtc-history rows — real schema: scan by (vehicleId, code), not get_item(dtcCode)
    rows = dtc_history_table.scan(
        FilterExpression=boto3.dynamodb.conditions.Attr("vehicleId").eq("VEH-TEST-001")
        & boto3.dynamodb.conditions.Attr("code").eq("P0420")
    ).get("Items", [])
    for history_row in rows:
        for field_name, field_value in history_row.items():
            value_str = str(field_value)
            assert "X-Amz-Signature" not in value_str, (
                f"dtc-history row field '{field_name}' contains X-Amz-Signature"
            )
            assert "X-Amz-Expires" not in value_str, (
                f"dtc-history row field '{field_name}' contains X-Amz-Expires"
            )


# ---------------------------------------------------------------------------
# Test: clear_dtcs marks CLEARED_REMOTE, never DeleteItem
# ---------------------------------------------------------------------------

# ---------------------------------------------------------------------------
# Test: every dtc-history write carries source='sovd'
# ---------------------------------------------------------------------------

def test_sovd_dtc_history_write_carries_source_sovd(tables_real_schema, handler_mod_real_schema):
    """§ Design § 7: every dtc-history row written by SOVD response handler has source='sovd'.

    The source discriminator is critical for:
    - Filtering dtc-history by source in the UI.
    - Preventing SOVD rows from interfering with FWE-campaign rows.
    - Downstream dedup service routing (2026-06-17-dtc-dedup-first-last-seen).
    """
    commands_table, dtc_history_table = tables_real_schema

    # Build multi-ECU, multi-DTC event
    components = {
        "ECU_ENGINE": {
            "id": "ECU_ENGINE",
            "protocol": "ISO 15765-4",
            "dtcs": [
                {"code": "P0420", "status": "confirmed",
                 "freeze_frame": {"engineRpm": {"value": 2800, "unit": "rpm",
                                                "timestamp": "2026-08-31T00:00:00Z"}}},
                {"code": "P0300", "status": "confirmed", "freeze_frame": {}},
            ],
        },
        "ECU_BODY": {
            "id": "ECU_BODY",
            "protocol": "ISO 15765-4",
            "dtcs": [
                {"code": "B0001", "status": "confirmed", "freeze_frame": {}},
            ],
        },
    }

    _seed_command(commands_table, "cmd-source-1")
    event = _make_sovd_read_event(
        "cmd-source-1",
        components=components,
        storage_uri=None,
    )
    handler_mod_real_schema.handler(event, None)

    # All three DTC rows must carry source='sovd'
    # Real schema: scan by code (not get_item by dtcCode)
    for dtc_code in ["P0420", "P0300", "B0001"]:
        rows = dtc_history_table.scan(
            FilterExpression=boto3.dynamodb.conditions.Attr("vehicleId").eq("VEH-TEST-001")
            & boto3.dynamodb.conditions.Attr("code").eq(dtc_code)
        ).get("Items", [])
        assert len(rows) == 1, f"Expected dtc-history row for {dtc_code}"
        assert rows[0].get("source") == "sovd", (
            f"dtc-history row for {dtc_code} has source={rows[0].get('source')!r}, "
            f"expected 'sovd'"
        )


# ---------------------------------------------------------------------------
# Test: dedup window increments occurrenceCount
# ---------------------------------------------------------------------------

def test_sovd_dedup_window_increments_occurrence_count(tables_real_schema, handler_mod_real_schema):
    """D3: second SOVD read within 24 h window increments occurrenceCount in place.

    Dedup via GSI active-code-index (real schema: vehicleId HASH, timestamp RANGE).
    First call:  PutItem → occurrenceCount=1, activeCode=code written.
    Second call: GSI query finds the existing row → UpdateItem increments count.
    """
    commands_table, dtc_history_table = tables_real_schema

    # --- First scan (fresh row) ---
    _seed_command(commands_table, "cmd-dedup-1")
    event1 = _make_sovd_read_event("cmd-dedup-1", storage_uri=None)
    handler_mod_real_schema.handler(event1, None)

    rows_after_first = dtc_history_table.scan(
        FilterExpression=boto3.dynamodb.conditions.Attr("vehicleId").eq("VEH-TEST-001")
        & boto3.dynamodb.conditions.Attr("code").eq("P0420")
    ).get("Items", [])
    assert len(rows_after_first) == 1, "Row must exist after first scan"
    assert int(rows_after_first[0]["occurrenceCount"]) == 1, (
        f"occurrenceCount should be 1 after first scan, got {rows_after_first[0]['occurrenceCount']}"
    )

    # --- Second scan (duplicate within window) ---
    # GSI finds the existing row → UpdateItem increments occurrenceCount.
    _seed_command(commands_table, "cmd-dedup-2")
    event2 = _make_sovd_read_event("cmd-dedup-2", storage_uri=None)
    handler_mod_real_schema.handler(event2, None)

    rows_after_second = dtc_history_table.scan(
        FilterExpression=boto3.dynamodb.conditions.Attr("vehicleId").eq("VEH-TEST-001")
        & boto3.dynamodb.conditions.Attr("code").eq("P0420")
    ).get("Items", [])
    assert len(rows_after_second) == 1, "Row must still exist after second scan"
    assert int(rows_after_second[0]["occurrenceCount"]) == 2, (
        f"occurrenceCount should be 2 after second scan within 24 h window, "
        f"got {rows_after_second[0]['occurrenceCount']!r}"
    )

    # Verify there is still only ONE row (dedup — not two separate rows)
    all_items = dtc_history_table.scan(
        FilterExpression=boto3.dynamodb.conditions.Attr("code").eq("P0420")
        & boto3.dynamodb.conditions.Attr("vehicleId").eq("VEH-TEST-001")
    ).get("Items", [])
    assert len(all_items) == 1, (
        f"Dedup should result in exactly 1 row; found {len(all_items)}"
    )


# ---------------------------------------------------------------------------
# FG2.2: _extract_s3_key_from_uri hardening tests
# ---------------------------------------------------------------------------

def test_extract_s3_key_rejects_https_presigned_url(tables_real_schema, handler_mod_real_schema):
    """FG2.2 / SR Cycle 2 Warning #2: https:// pre-signed URL is rejected; DDB row has no X-Amz-* params.

    A rogue sidecar could supply a pre-signed URL as storage_uri to inject a bearer
    token into the DDB audit record. _extract_s3_key_from_uri must return None for
    any non-s3:// URI, and the handler must NOT store the string in the DDB s3Key field.

    Migrated from wrong-schema `tables` fixture (task 2.3).
    """
    commands_table, dtc_history_table = tables_real_schema
    _seed_command(commands_table, "cmd-presign-reject-1")

    # Simulate a rogue sidecar providing a pre-signed URL instead of an s3:// URI
    presigned_url = (
        "https://cms-staging-storage-sovd-responses-us-west-2-123456789012"
        ".s3.amazonaws.com/VIN-TEST/abc.json"
        "?X-Amz-Signature=deadbeef&X-Amz-Expires=900"
    )

    # Direct test of the helper function
    from command_response_handler import _extract_s3_key_from_uri
    result = _extract_s3_key_from_uri(presigned_url)
    assert result is None, (
        f"_extract_s3_key_from_uri must return None for https:// URI; got {result!r}"
    )

    # End-to-end: feed the presigned URL through the handler and check the DDB row
    event = _make_sovd_read_event("cmd-presign-reject-1", storage_uri=presigned_url)
    handler_mod_real_schema.handler(event, None)

    cmd_row = commands_table.get_item(Key={"commandId": "cmd-presign-reject-1"}).get("Item", {})
    # The DDB row must NOT contain X-Amz-Signature or X-Amz-Expires anywhere
    row_str = str(cmd_row)
    assert "X-Amz-Signature" not in row_str, (
        "DDB commands row must not contain X-Amz-Signature — "
        "pre-signed URL was incorrectly stored"
    )
    assert "X-Amz-Expires" not in row_str, (
        "DDB commands row must not contain X-Amz-Expires — "
        "pre-signed URL was incorrectly stored"
    )
    # s3Key field must be absent
    assert "s3Key" not in cmd_row, (
        f"DDB commands row must not have s3Key when a non-s3:// URI was supplied; "
        f"row: {cmd_row}"
    )


def test_extract_s3_key_accepts_s3_scheme(handler_mod_real_schema):
    """FG2.2: s3:// URI is accepted; returns the object key.

    Migrated from wrong-schema `handler_mod` fixture (task 2.3).
    """
    from command_response_handler import _extract_s3_key_from_uri

    s3_uri = "s3://cms-staging-storage-sovd-responses-us-west-2-123456789012/VIN-TEST/abc.json"
    result = _extract_s3_key_from_uri(s3_uri)
    assert result == "VIN-TEST/abc.json", (
        f"_extract_s3_key_from_uri must return 'VIN-TEST/abc.json' for s3:// URI; "
        f"got {result!r}"
    )



# ---------------------------------------------------------------------------
# Group 2A T2A.1: response Map persistence (decisions.md 2026-09-13)
# ---------------------------------------------------------------------------

def test_response_payload_persisted(tables_real_schema, handler_mod_real_schema):
    """G2A T2A.1: inline SOVD response is written as `response` Map on the command row.

    When no storage_uri is present (payload below the 80 KB sidecar threshold),
    the full parsed SOVD JSON payload must be persisted as a `response` Map attribute
    on the DDB command row alongside status, respondedAt, and latencyMs.

    Migrated from wrong-schema `tables` fixture (task 2.3).
    """
    commands_table, _dtc_history_table = tables_real_schema
    _seed_command(commands_table, "cmd-resp-inline-1")

    event = _make_sovd_read_event("cmd-resp-inline-1", storage_uri=None)
    handler_mod_real_schema.handler(event, None)

    cmd_row = commands_table.get_item(Key={"commandId": "cmd-resp-inline-1"}).get("Item", {})
    assert "response" in cmd_row, (
        "commands row must carry `response` Map when payload is inline (no storage_uri)"
    )
    # The response attribute must be a dict (DynamoDB Map)
    resp = cmd_row["response"]
    assert isinstance(resp, dict), (
        f"`response` must be a Map, got {type(resp).__name__}"
    )
    # It must carry identifying fields from the payload
    assert resp.get("commandId") == "cmd-resp-inline-1" or resp.get("commandType") == "sovd_read_dtcs", (
        f"`response` Map should contain payload fields, got keys: {list(resp.keys())}"
    )

    # Existing fields must still be present (additive, not replacing)
    assert cmd_row.get("status") == "SUCCEEDED"
    assert "respondedAt" in cmd_row


def test_response_not_persisted_when_storage_uri_present(tables_real_schema, handler_mod_real_schema):
    """G2A T2A.1: when storage_uri is present, the payload is in S3 and `response` is NOT inlined.

    The sidecar has already offloaded the payload to S3 and stored the key in s3Key.
    Inlining would duplicate data; the client reads from S3 via the s3Key pointer.

    Migrated from wrong-schema `tables` fixture (task 2.3).
    """
    commands_table, _dtc_history_table = tables_real_schema
    _seed_command(commands_table, "cmd-resp-s3-path-1")

    storage_uri = "s3://cms-test-storage-sovd-responses/VEH-TEST-001/corr-s3-path.json"
    event = _make_sovd_read_event("cmd-resp-s3-path-1", storage_uri=storage_uri)
    handler_mod_real_schema.handler(event, None)

    cmd_row = commands_table.get_item(Key={"commandId": "cmd-resp-s3-path-1"}).get("Item", {})
    assert "response" not in cmd_row, (
        "commands row must NOT carry `response` when storage_uri is present "
        "(payload lives in S3, accessed via s3Key)"
    )
    # s3Key must still be written
    assert "s3Key" in cmd_row, (
        "commands row must carry s3Key when storage_uri is present"
    )


def test_oversized_response_payload_status_still_succeeds(tables_real_schema, handler_mod_real_schema):
    """G2A T2A.1 CRITICAL INVARIANT: oversized payload must NOT cause the status write to fail.

    The `run_routine` sim path bypasses the sidecar's 80 KB size guard
    (storage_uri=None, early-return before threshold check). If an oversized body
    were written as `response` in the same update_item call as status/respondedAt,
    DDB would reject the whole call and the command would LOSE its terminal status —
    worse than today's discard behaviour.

    This test verifies that when the payload exceeds _RESPONSE_SIZE_THRESHOLD_BYTES:
    - status is still written as SUCCEEDED (the status write succeeded)
    - respondedAt is still written
    - `response` is NOT written (guard correctly discarded the oversized body)

    Migrated from wrong-schema `tables` fixture (task 2.3).
    """
    commands_table, _dtc_history_table = tables_real_schema
    _seed_command(commands_table, "cmd-resp-oversized-1")

    # Build a payload that exceeds 80 KB. Use a large components dict.
    big_components = {
        "ECU_ENGINE": {
            "id": "ECU_ENGINE",
            "protocol": "ISO 15765-4",
            # Pad with a large blob to exceed the threshold
            "raw_data": "x" * (handler_mod_real_schema._RESPONSE_SIZE_THRESHOLD_BYTES + 1000),
            "dtcs": [{"code": "P0420", "status": "confirmed", "freeze_frame": {}}],
        }
    }

    event = {
        "topic": "cms/commands/things/1FT8W3DT5MEC55401/executions/corr-oversized-1/sovd/response",
        # vehicleId intentionally absent — production SOVD IoT rule never projects it.
        # The handler reads vehicle_id from the commands row (vehicleId: "VEH-TEST-001").
        # Do NOT add vehicleId back — it being absent is a precondition for the
        # vehicle_id-from-commands-row path to be the only live path (FG3.1/FG4.1).
        "commandId": "cmd-resp-oversized-1",
        "correlationId": "corr-oversized-1",
        "commandType": "sovd_read_dtcs",
        "status": "SUCCEEDED",
        "components": big_components,
        "storage_uri": None,
    }
    handler_mod_real_schema.handler(event, None)

    cmd_row = commands_table.get_item(Key={"commandId": "cmd-resp-oversized-1"}).get("Item", {})

    # Critical: the terminal status MUST be written even when the payload is too large
    assert cmd_row.get("status") == "SUCCEEDED", (
        "CRITICAL: oversized response payload must NOT prevent the status write. "
        f"Got status={cmd_row.get('status')!r}. "
        "The `response` write is a separate, best-effort enrichment."
    )
    assert "respondedAt" in cmd_row, (
        "respondedAt must be written even when the response payload is too large to inline"
    )

    # The oversized payload must NOT be written as `response`
    assert "response" not in cmd_row, (
        "commands row must NOT carry `response` Map when payload exceeds "
        f"{handler_mod_real_schema._RESPONSE_SIZE_THRESHOLD_BYTES} bytes"
    )


def test_progress_branch_does_not_write_response(tables_real_schema, handler_mod_real_schema):
    """G2A T2A.1: PROGRESS messages must not trigger the response-payload write.

    PROGRESS is not a terminal status and must only update the progress sub-map,
    not the status/respondedAt/response fields.

    Migrated from wrong-schema `tables` fixture (task 2.3).
    """
    commands_table, _dtc_history_table = tables_real_schema
    _seed_command(commands_table, "cmd-resp-progress-1")

    event = {
        "topic": "cms/commands/things/1FT8W3DT5MEC55401/executions/corr-prog-1/sovd/response",
        # vehicleId intentionally absent — production SOVD IoT rule never projects it.
        # Do NOT add vehicleId back — FG3.1/FG4.1 correction.
        "commandId": "cmd-resp-progress-1",
        "correlationId": "corr-prog-1",
        "commandType": "sovd_read_dtcs",
        "status": "PROGRESS",
        "progress": {"ecu_name": "ECU_ENGINE", "ecu_index": 1, "ecu_total": 3},
        "components": {},
        "storage_uri": None,
    }
    handler_mod_real_schema.handler(event, None)

    cmd_row = commands_table.get_item(Key={"commandId": "cmd-resp-progress-1"}).get("Item", {})
    # PROGRESS must not write `response`
    assert "response" not in cmd_row, (
        "PROGRESS message must not write `response` Map — only terminal statuses do"
    )
    # PROGRESS must not change the status field either
    assert cmd_row.get("status") == "SENT", (
        "PROGRESS must not change the row's status from SENT to PROGRESS"
    )



# ---------------------------------------------------------------------------
# Task 1.1 RED TESTS — real key schema (vehicleId HASH, timestamp RANGE)
# Spec: 2026-09-29-dtc-clear-and-injection-truth-model §D-4 + §"Why D5 is
#       the root cause"
#
# These tests MUST FAIL against current code.  Expected failure reason:
#   _write_dtc_history_rows builds a PutItem with no 'timestamp' attribute.
#   The real dtc-history key schema is (vehicleId HASH, timestamp RANGE).
#   moto raises ValidationException for the missing RANGE key; the handler's
#   outer `except Exception` swallows it silently; no row is ever written.
#   Every assertion below that expects a row to exist therefore fails with
#   "got 0 rows" — the correct failure for a missing key attribute.
#
#   Secondary field-name failures after timestamp is fixed (task 2.1):
#     - 'dtcCode' is in item instead of 'code'
#     - 'ecuId' is in item instead of 'ecu'
#     - dedup UpdateItem Key uses {'vehicleId': v, 'dtcCode': code} instead
#       of {'vehicleId': v, 'timestamp': t} (wrong RANGE key for the table)
# ---------------------------------------------------------------------------


@pytest.fixture
def tables_real_schema(aws_mocked):
    """Create DDB tables with the REAL production key schema.

    dtc-history real schema: vehicleId (HASH), timestamp (RANGE).
    Source: dedup spec 2026-06-17-dtc-dedup-first-last-seen-schedule-service
    §Design — "No schema changes to the existing (vehicleId, timestamp) primary key".

    The `tables` fixture above uses dtcCode as the RANGE key.  That wrong schema
    matches the broken item (which has dtcCode but no timestamp) and lets the
    broken PutItem PASS — exactly how D5 survived 946 rows without any ECU.
    This fixture declares the real schema so the broken PutItem FAILS moto
    validation and exposes the defect.

    The schema is ASSERTED in this fixture body.  A future maintainer cannot
    silently revert to dtcCode-range without breaking this assertion first.

    The active-code-index GSI is included so the dedup path (task 2.1) can
    query by (vehicleId, activeCode) without recreating the fixture.
    """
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
        GlobalSecondaryIndexes=[
            {
                "IndexName": "active-code-index",
                "KeySchema": [
                    {"AttributeName": "vehicleId", "KeyType": "HASH"},
                    {"AttributeName": "activeCode", "KeyType": "RANGE"},
                ],
                "Projection": {"ProjectionType": "ALL"},
            }
        ],
        BillingMode="PAY_PER_REQUEST",
    )

    # --- Schema assertion: a single-key fixture lets the broken code pass ---
    desc = client.describe_table(TableName=_DTC_HISTORY_TABLE)["Table"]
    key_map = {k["AttributeName"]: k["KeyType"] for k in desc["KeySchema"]}
    assert key_map.get("vehicleId") == "HASH", (
        f"dtc-history HASH key must be 'vehicleId'; got {key_map}"
    )
    assert key_map.get("timestamp") == "RANGE", (
        f"dtc-history RANGE key must be 'timestamp'; got {key_map}. "
        "A dtcCode RANGE key would let the broken code pass — that is how D5 survived."
    )
    assert "dtcCode" not in key_map, (
        "'dtcCode' must NOT be a key attribute. "
        "The `tables` fixture uses it as RANGE key, matching the broken item that "
        "omits 'timestamp' and writes 'dtcCode' instead of 'code'."
    )

    ddb = boto3.resource("dynamodb", region_name=_REGION)
    yield ddb.Table(_COMMANDS_TABLE), ddb.Table(_DTC_HISTORY_TABLE)


@pytest.fixture
def handler_mod_real_schema(tables_real_schema):
    """Reload the handler module inside the moto context with real-schema tables live."""
    sys.modules.pop("command_response_handler", None)
    import command_response_handler as mod  # noqa: E402
    importlib.reload(mod)
    yield mod


def test_read_dtcs_row_has_both_key_attrs_vehicleid_and_timestamp(
    tables_real_schema, handler_mod_real_schema
):
    """D5 root cause (a): read_dtcs must write a row with BOTH vehicleId AND timestamp.

    EXPECTED FAILURE — current code:
      _write_dtc_history_rows builds item = {'vehicleId': v, 'dtcCode': code, ...}
      with NO 'timestamp' attribute.  The real RANGE key is 'timestamp'.
      moto raises ValidationException; handler's outer except swallows it.
      No row written → scan returns [] → assert len == 1 FAILS.

    Task 2.1 fix: add `'timestamp': now_ms` to the item dict alongside firstSeenAt.
    """
    commands_table, dtc_history_table = tables_real_schema
    _seed_command(commands_table, "cmd-ts-key-red-1")

    event = _make_sovd_read_event("cmd-ts-key-red-1")
    handler_mod_real_schema.handler(event, None)

    rows = dtc_history_table.scan(
        FilterExpression=boto3.dynamodb.conditions.Attr("vehicleId").eq("VEH-TEST-001")
    ).get("Items", [])

    assert len(rows) == 1, (
        f"Expected 1 dtc-history row after read_dtcs; got {len(rows)}. "
        "D5 root cause: item has no 'timestamp' RANGE key — PutItem fails "
        "moto validation and no row is written."
    )
    row = rows[0]
    assert "vehicleId" in row, "Row must carry vehicleId HASH key attribute"
    assert "timestamp" in row, (
        "Row must carry timestamp RANGE key attribute. "
        "Current code omits it — this is D5's root cause."
    )


def test_read_dtcs_row_uses_code_not_dtccode(
    tables_real_schema, handler_mod_real_schema
):
    """D5/D-4 (b): dtc-history row must use field name 'code', not 'dtcCode'.

    All 946 existing rows use 'code'.  Current code writes 'dtcCode' —
    a mismatch against every consumer and every other producer.

    EXPECTED FAILURE — current code:
      Same as (a): no row is written (missing 'timestamp').
      len(rows) == 0 → assert fails.
    After task 2.1 adds 'timestamp', this test will then additionally fail on
    'assert "code" in row' until 'dtcCode' is renamed to 'code'.
    """
    commands_table, dtc_history_table = tables_real_schema
    _seed_command(commands_table, "cmd-code-field-red-1")

    event = _make_sovd_read_event("cmd-code-field-red-1")
    handler_mod_real_schema.handler(event, None)

    rows = dtc_history_table.scan(
        FilterExpression=boto3.dynamodb.conditions.Attr("vehicleId").eq("VEH-TEST-001")
    ).get("Items", [])

    assert len(rows) == 1, (
        f"Expected 1 dtc-history row; got {len(rows)}. "
        "Row not written: 'timestamp' RANGE key is missing in the item (D5 root cause)."
    )
    row = rows[0]
    assert "code" in row, (
        f"Row must carry field 'code'. Current code writes 'dtcCode'. "
        f"Row keys: {sorted(row.keys())}"
    )
    assert "dtcCode" not in row, (
        "'dtcCode' must not be in the row. "
        "All 946 existing rows use 'code'; 'dtcCode' is in exactly one unreachable "
        "code path with no consumers."
    )
    assert row["code"] == "P0420", (
        f"'code' value must be 'P0420'; got {row.get('code')!r}"
    )


def test_read_dtcs_row_carries_ecu_from_component_key(
    tables_real_schema, handler_mod_real_schema
):
    """D5/D-4 (c): dtc-history row must carry 'ecu' from the SOVD response component key.

    0 of 946 rows carry any ECU attribute.  Current code writes 'ecuId'; the
    frontend reads 'ecu'; dtc_ecu.py writes 'ecu'.  D-4 decision: field name
    is 'ecu' because that is what all consumers read.

    EXPECTED FAILURE — current code:
      No row written (missing 'timestamp').  len == 0 → assert fails.
    After task 2.1 adds 'timestamp', test will additionally fail on
    'assert "ecu" in row' until 'ecuId' is renamed to 'ecu'.
    """
    commands_table, dtc_history_table = tables_real_schema
    _seed_command(commands_table, "cmd-ecu-field-red-1")

    components = {
        "ECU_ENGINE": {
            "id": "ECU_ENGINE",
            "protocol": "ISO 15765-4",
            "dtcs": [{"code": "P0420", "status": "confirmed", "freeze_frame": {}}],
        }
    }
    event = _make_sovd_read_event("cmd-ecu-field-red-1", components=components)
    handler_mod_real_schema.handler(event, None)

    rows = dtc_history_table.scan(
        FilterExpression=boto3.dynamodb.conditions.Attr("vehicleId").eq("VEH-TEST-001")
    ).get("Items", [])

    assert len(rows) == 1, (
        f"Expected 1 dtc-history row; got {len(rows)}. "
        "Row not written: 'timestamp' RANGE key is missing (D5 root cause)."
    )
    row = rows[0]
    assert "ecu" in row, (
        f"Row must carry field 'ecu' (value = the SOVD component key). "
        f"Current code writes 'ecuId'. "
        f"D-4: 'ecu' is what the frontend reads and what dtc_ecu.py writes. "
        f"Row keys: {sorted(row.keys())}"
    )
    assert row["ecu"] == "ECU_ENGINE", (
        f"ecu value must equal the component key 'ECU_ENGINE'; got {row.get('ecu')!r}"
    )
    assert "ecuId" not in row, (
        "'ecuId' must not be in the row. D-4 decision: field name is 'ecu'."
    )


def test_second_read_dedup_produces_single_row_with_incremented_count(
    tables_real_schema, handler_mod_real_schema
):
    """D-4 (d): second read_dtcs of the same code within 24h window MUST produce
    exactly ONE row with occurrenceCount=2, not two rows.

    Dedup mechanism (per dedup spec 2026-06-17):
      First read  → PutItem: occurrenceCount=1, activeCode=code.
      Second read → Query active-code-index by (vehicleId, activeCode=code);
                    hit found → UpdateItem on (vehicleId, timestamp): bump count.
      Result: 1 row, occurrenceCount=2.

    EXPECTED FAILURE — current code (two stacked problems):
    1. No first row written (missing 'timestamp' key) → scan returns [].
       len == 0 → first assert fails.
    2. Even if a row existed, the dedup UpdateItem uses:
         Key={'vehicleId': v, 'dtcCode': code}
       'dtcCode' is NOT the RANGE key — moto raises ValidationException, caught
       silently.  The dedup UPDATE would fail and a second PutItem would create
       a duplicate row.

    Task 2.1 fix:
    - Add 'timestamp': now_ms to PutItem item.
    - Add 'activeCode': dtc_code to PutItem item (sparse GSI key, REMOVED on clear).
    - Replace the dedup UpdateItem Key with GSI query result's (vehicleId, timestamp).
    - Follow the upsert shape from dedup spec §Design §upsertActiveDtc.
    """
    commands_table, dtc_history_table = tables_real_schema

    # First scan
    _seed_command(commands_table, "cmd-dedup-red-1")
    event1 = _make_sovd_read_event("cmd-dedup-red-1")
    handler_mod_real_schema.handler(event1, None)

    # Second scan — same vehicle, same DTC code, within the 24h window
    _seed_command(commands_table, "cmd-dedup-red-2")
    event2 = _make_sovd_read_event("cmd-dedup-red-2")
    handler_mod_real_schema.handler(event2, None)

    rows = dtc_history_table.scan(
        FilterExpression=boto3.dynamodb.conditions.Attr("vehicleId").eq("VEH-TEST-001")
    ).get("Items", [])

    assert len(rows) == 1, (
        f"Dedup must produce exactly 1 row for P0420 on VEH-TEST-001; got {len(rows)}. "
        "Current code: no rows written at all (missing 'timestamp' key in PutItem)."
    )
    assert int(rows[0].get("occurrenceCount", 0)) == 2, (
        f"occurrenceCount must be 2 after second scan within 24h window; "
        f"got {rows[0].get('occurrenceCount')!r}"
    )



# ---------------------------------------------------------------------------
# Test: Warning 4 — read path PutItem failure must surface clearError
# ---------------------------------------------------------------------------

def test_read_dtcs_putitem_failure_surfaces_clearerror(tables_real_schema, handler_mod_real_schema):
    """Warning 4: a PutItem failure in _write_dtc_history_rows must surface clearError.

    Mutation 3 verification: swapping _surface_clear_error(command_id, msg) back to
    print(...) would leave clearError absent from the command row, failing this test.

    Forcing the PutItem failure: monkeypatch DTC_HISTORY_TABLE.put_item to raise, and
    DTC_HISTORY_TABLE.query to return no GSI items (forcing the PutItem branch, not
    the UpdateItem dedup branch).
    """
    import unittest.mock as mock

    commands_table, dtc_history_table = tables_real_schema
    cmd_id = "cmd-put-fail-001"
    _seed_command(commands_table, cmd_id)

    with mock.patch.object(
        handler_mod_real_schema.DTC_HISTORY_TABLE, 'query',
        return_value={'Items': []},
    ):
        with mock.patch.object(
            handler_mod_real_schema.DTC_HISTORY_TABLE, 'put_item',
            side_effect=Exception("simulated PutItem failure"),
        ):
            event = _make_sovd_read_event(cmd_id)
            handler_mod_real_schema.handler(event, None)

    row = commands_table.get_item(Key={"commandId": cmd_id}).get("Item", {})
    assert "clearError" in row, (
        "A PutItem failure in _write_dtc_history_rows must surface clearError on the "
        "command row — a read_dtcs that persisted nothing is not a successful scan. "
        "Mutation test: swapping _surface_clear_error back to print would leave "
        "clearError absent and fail this assertion."
    )
    assert "simulated PutItem failure" in row["clearError"], (
        f"clearError must contain the failure message; got {row['clearError']!r}"
    )



# ---------------------------------------------------------------------------
# FG4.1 Warning 5 — mutation 2 catch for vehicle_id source
# ---------------------------------------------------------------------------

def test_vehicle_id_from_commands_row_not_event_read_path(tables_real_schema, handler_mod_real_schema):
    """FG4.1 mutation 2: vehicle_id is taken from the commands row on the read path.

    The two hand-built events previously carried vehicleId = "VEH-TEST-001",
    which is the same value the commands row carries, so the mutation
    event.get('vehicleId') or cmd_item.get('vehicleId', '') would have passed
    all 422 tests.  This test injects a WRONG vehicleId onto the event and
    asserts the dtc-history row lands on the commands-row vehicle.

    Mutation 2 catch: with the fallback, the handler would attempt to read
    vehicle_id from the event's WRONG_VID first, write dtc-history rows under
    WRONG_VID, and the assertion that REAL_VID's row was written would fail.
    """
    commands_table, dtc_history_table = tables_real_schema

    REAL_VID = "VEH-REAL-CMD-001"
    WRONG_VID = "VEH-WRONG-EVENT-999"

    # Seed the commands row carrying REAL_VID.
    commands_table.put_item(Item={
        "commandId": "cmd-vid-read-001",
        "vehicleId": REAL_VID,
        "vin": "1FT8W3DT5MEC55401",  # FG7.1: match the topic VIN from _make_sovd_read_event
        "commandType": "read_dtcs",
        "status": "SENT",
        "timestamp": 1785854347000,
    })

    # Build a sovd_read_dtcs event and inject a WRONG vehicleId.
    event = _make_sovd_read_event("cmd-vid-read-001")
    event["vehicleId"] = WRONG_VID  # must be ignored; commands row is authoritative

    handler_mod_real_schema.handler(event, None)

    # dtc-history row must land on REAL_VID (from the commands row).
    real_rows = dtc_history_table.scan(
        FilterExpression=boto3.dynamodb.conditions.Attr("vehicleId").eq(REAL_VID)
        & boto3.dynamodb.conditions.Attr("code").eq("P0420")
    ).get("Items", [])
    assert len(real_rows) >= 1, (
        f"dtc-history row must be written under REAL_VID ({REAL_VID!r}) — "
        "vehicle_id must come from the commands row, not the event. "
        "Mutation 2 catch: if event.get('vehicleId') were used as a fallback, "
        "the row would land under WRONG_VID and this assertion would fail."
    )

    # No dtc-history rows under WRONG_VID.
    wrong_rows = dtc_history_table.scan(
        FilterExpression=boto3.dynamodb.conditions.Attr("vehicleId").eq(WRONG_VID)
    ).get("Items", [])
    assert len(wrong_rows) == 0, (
        f"No dtc-history rows must land under WRONG_VID ({WRONG_VID!r}). "
        "Mutation 2 catch: the event vehicleId is not an authoritative source."
    )



# ---------------------------------------------------------------------------
# FG5.1 — Round-trip through commands_lambda._resp (Critical 1 regression guard)
# ---------------------------------------------------------------------------
# No test has ever serialised a command row through commands_lambda._resp.
# That absence let a permanent-500-per-vehicle regression ship past three review
# cycles and eight mutation batteries: revokedEcus was written as a Python set
# (DynamoDB StringSet), _resp's default handler only covers Decimal/datetime,
# and json.dumps raises TypeError for sets.  _get_history swallows the TypeError
# into _resp(500, {'error': str(e)}), and str(TypeError()) is '' — so every
# GET /api/commands/{vehicleId} returned 500 with an empty error body.
#
# These tests assert that a command row carrying every field this spec writes
# round-trips through the REAL _resp without raising (not a reimplementation).
# ---------------------------------------------------------------------------

def test_resp_round_trip_post_clear_command_row():
    """FG6.1 Critical: a handler-produced post-clear command row serialises without error.

    Drives the real handler with a sovd_clear_dtcs SUCCEEDED event inside a moto
    context, reads the row the handler actually wrote back from DynamoDB, and passes
    it through the real commands_lambda._resp.

    This is the property being guarded: _handle_sovd_response stores revokedEcus
    as a DynamoDB List (Python list, type L), not a StringSet (Python set, type SS).
    A set-typed revokedEcus causes json.dumps to raise TypeError inside _resp, which
    _get_history swallows into _resp(500, {'error': str(e)}) — returning 500 with an
    empty error body on every GET /api/commands/{vehicleId}.

    Mutation catch: remove list_append so revokedEcus is written as a Python set.
    The handler-produced row then carries a Python set; _resp's json.dumps raises
    TypeError; this test fails.  That mutation currently passes against the prior
    literal-fixture version of this test — that is the entire finding.
    """
    _vehicles_table_name = f"cms-{_STAGE}-storage-vehicles"
    os.environ["VEHICLES_TABLE"] = _vehicles_table_name

    with mock_aws():
        client = boto3.client("dynamodb", region_name=_REGION)
        ddb_res = boto3.resource("dynamodb", region_name=_REGION)

        # commands table
        client.create_table(
            TableName=_COMMANDS_TABLE,
            KeySchema=[{"AttributeName": "commandId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "commandId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )

        # vehicles table — required by _compute_clear_plan
        client.create_table(
            TableName=_vehicles_table_name,
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )

        # dtc-history table with real production key schema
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

        commands_table = ddb_res.Table(_COMMANDS_TABLE)
        vehicles_table = ddb_res.Table(_vehicles_table_name)

        # Seed a vehicle with faultState — ECU_ENGINE (key "2") has P0420.
        # faultState.ecus is keyed by stringified ECU number (simulation_lambda shape).
        vehicles_table.put_item(Item={
            "vehicleId": "VEH-RTT-001",
            "vin": "WME4530001K000099",
            "faultState": {
                "ecus": {
                    "2": {
                        "req": "0x7E1",
                        "resp": "0x7E9",
                        "dtcs": ["P0420"],
                    }
                },
                "eventIds": ["ev-rtt-001"],
                "setAt": "2026-09-29T10:00:00+00:00",
                "setBy": "test-operator",
                "requestId": "deadbeef",
            },
        })

        # Seed a clear command with the fields the handler reads (issuedBy, attestation).
        commands_table.put_item(Item={
            "commandId": "cmd-rtt-001",
            "vehicleId": "VEH-RTT-001",
            "vin": "VEH-RTT-001",    # FG7.1: match the topic VIN used in the event below
            "commandType": "sovd_clear_dtcs",
            "commandName": "clear_dtcs",
            "status": "SENT",
            "issuedBy": "operator@test.com",
            "attestation": {
                "text": "I have verified the underlying repair is complete",
                "user_email": "operator@test.com",
                "timestamp_ms": 1785854347000,
            },
            "timestamp": 1785854347000,
        })

        # Reload handler inside moto context so its module-level Table() calls bind here.
        sys.modules.pop("command_response_handler", None)
        import command_response_handler as mod  # noqa: E402
        importlib.reload(mod)

        # Build a clear event — no 'dtcs' list in the component (real SOVD clear shape).
        # vehicleId absent: the handler reads it from the commands row (FG2.1/FG2.2).
        event = {
            "topic": "cms/commands/things/VEH-RTT-001/executions/cmd-rtt-001/sovd/response",
            "commandId": "cmd-rtt-001",
            "correlationId": "cmd-rtt-001",
            "commandType": "sovd_clear_dtcs",
            "status": "SUCCEEDED",
            "components": {
                "ECU_ENGINE": {"status": "CLEARED"},
            },
        }

        mod.handler(event, None)

        # --- Two lines: read the row the handler actually wrote, pass it through _resp ---
        row = commands_table.get_item(Key={"commandId": "cmd-rtt-001"})["Item"]

        sys.modules.pop("commands_lambda", None)
        import commands_lambda as cmd_mod  # noqa: E402

        try:
            result = cmd_mod._resp(200, {"commands": [row], "count": 1})
        except TypeError as exc:
            raise AssertionError(
                f"commands_lambda._resp raised TypeError on the handler-produced "
                f"post-clear row: {exc}.\n"
                "revokedEcus must be stored as a DynamoDB List (Python list), "
                "not a StringSet (Python set).  "
                "Mutation catch: removing list_append makes the write set-typed; "
                "the handler-produced row then carries a set; _resp raises TypeError."
            ) from exc

        assert result["statusCode"] == 200, f"Expected 200, got {result['statusCode']}"

        import json
        body = json.loads(result["body"])
        cmd_row = body["commands"][0]
        assert isinstance(cmd_row["revokedEcus"], list), (
            f"revokedEcus must serialise as a JSON array; "
            f"got {type(cmd_row['revokedEcus'])}: {cmd_row['revokedEcus']!r}"
        )
        assert cmd_row["revokedEcus"] == ["ECU_ENGINE"], (
            f"revokedEcus must be ['ECU_ENGINE'] after clearing ECU_ENGINE; "
            f"got {cmd_row['revokedEcus']!r}"
        )
        assert cmd_row["status"] == "SUCCEEDED"


def test_resp_raises_on_set_typed_revokedEcus():
    """FG5.1 negative control: _resp raises TypeError if revokedEcus is a Python set.

    This is the regression that shipped in Fix Group 4 (pre-FG5.1).
    Confirms that the bare raise TypeError in _resp's default handler is still
    visible — we are NOT widening the default to accept sets.  Widening would
    silently serialise future set-typed fields as something (the task constraint).
    """
    commands_dir = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
    if commands_dir not in sys.path:
        sys.path.insert(0, commands_dir)

    sys.modules.pop("commands_lambda", None)
    import commands_lambda as cmd_mod  # noqa: E402

    # A row with revokedEcus as a Python set — the pre-FG5.1 shape.
    row_with_set = {
        "commandId": "cmd-set-test-001",
        "status": "SUCCEEDED",
        "revokedEcus": {"ECU_ENGINE"},   # set — the broken type
    }

    import json
    with pytest.raises((TypeError, ValueError)):
        _ = json.loads(
            cmd_mod._resp(200, {"commands": [row_with_set]})["body"]
        )
        # Note: json.dumps raises TypeError; json.loads never runs.
        # The with-block catches TypeError from _resp's json.dumps call.


# FG6.4 — clearPending written in the same update_item as the terminal status
# ---------------------------------------------------------------------------
#
# Warning 4 (Cycle 4): after FG5.1's atomic terminal write, _apply_revocations
# runs AFTER status=SUCCEEDED.  A reader polling for SUCCEEDED may therefore call
# onSuccess() before faultState / dtc-history writes complete.
#
# Fix: the atomic terminal write also sets clearPending=True when pending
# revocations exist.  _apply_revocations removes it on success; _surface_clear_error
# removes it on failure (and sets clearError instead).  The modal must not call
# onSuccess() while clearPending is set.
# ---------------------------------------------------------------------------


def test_clear_pending_set_in_same_update_item_as_status():
    """FG6.4: clearPending is written in the same update_item as status=SUCCEEDED.

    Drives the real handler with a sovd_clear_dtcs SUCCEEDED event inside a moto
    context.  _apply_revocations is patched to a no-op so clearPending is never
    removed, letting us assert it is present on the row immediately after the
    terminal write.

    Property guarded: the atomic terminal update_item carries BOTH '#s = :s'
    (status=SUCCEEDED) AND 'clearPending = :clear_pending' (True) when there are
    pending revocations.  A reader that sees SUCCEEDED+clearPending=True must not
    call onSuccess() — it must re-poll.

    Mutation catch: remove 'clearPending = :clear_pending' from update_expr.
    The row then has status=SUCCEEDED but no clearPending attribute.
    row.get("clearPending") is not True → this assertion fails.
    """
    _vehicles_table_name = f"cms-{_STAGE}-storage-vehicles"
    os.environ["VEHICLES_TABLE"] = _vehicles_table_name

    with mock_aws():
        client = boto3.client("dynamodb", region_name=_REGION)
        ddb_res = boto3.resource("dynamodb", region_name=_REGION)

        # commands table
        client.create_table(
            TableName=_COMMANDS_TABLE,
            KeySchema=[{"AttributeName": "commandId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "commandId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )

        # vehicles table — required by _compute_clear_plan
        client.create_table(
            TableName=_vehicles_table_name,
            KeySchema=[{"AttributeName": "vehicleId", "KeyType": "HASH"}],
            AttributeDefinitions=[{"AttributeName": "vehicleId", "AttributeType": "S"}],
            BillingMode="PAY_PER_REQUEST",
        )

        # dtc-history table with real production key schema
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

        commands_table = ddb_res.Table(_COMMANDS_TABLE)
        vehicles_table = ddb_res.Table(_vehicles_table_name)

        # Seed a vehicle with faultState so _compute_clear_plan finds pending work.
        vehicles_table.put_item(Item={
            "vehicleId": "VEH-CP-001",
            "vin": "WME4530001K099901",
            "faultState": {
                "ecus": {
                    "2": {
                        "req": "0x7E1",
                        "resp": "0x7E9",
                        "dtcs": ["P0420"],
                    }
                },
                "eventIds": ["ev-cp-001"],
                "setAt": "2026-09-29T10:00:00+00:00",
                "setBy": "test-operator",
                "requestId": "deadbeef11",
            },
        })

        commands_table.put_item(Item={
            "commandId": "cmd-cp-001",
            "vehicleId": "VEH-CP-001",
            "vin": "VEH-CP-001",     # FG7.1: match the topic VIN used in the event below
            "commandType": "sovd_clear_dtcs",
            "commandName": "clear_dtcs",
            "status": "SENT",
            "issuedBy": "operator@test.com",
            "attestation": {
                "text": "I have verified the underlying repair is complete",
                "user_email": "operator@test.com",
                "timestamp_ms": 1785854347000,
            },
            "timestamp": 1785854347000,
        })

        sys.modules.pop("command_response_handler", None)
        import command_response_handler as mod  # noqa: E402
        importlib.reload(mod)

        # Patch _apply_revocations to a no-op so clearPending is never removed.
        # This isolates the atomic terminal write: if clearPending is set there,
        # the row carries it; if not, the assertion below fails.
        original_apply = mod._apply_revocations
        mod._apply_revocations = lambda **kw: None

        try:
            event = {
                "topic": "cms/commands/things/VEH-CP-001/executions/cmd-cp-001/sovd/response",
                "commandId": "cmd-cp-001",
                "correlationId": "cmd-cp-001",
                "commandType": "sovd_clear_dtcs",
                "status": "SUCCEEDED",
                "components": {
                    "ECU_ENGINE": {"status": "CLEARED"},
                },
            }
            mod.handler(event, None)
        finally:
            mod._apply_revocations = original_apply

        row = commands_table.get_item(Key={"commandId": "cmd-cp-001"})["Item"]

        assert row.get("status") == "SUCCEEDED", (
            f"Expected status=SUCCEEDED; got {row.get('status')!r}"
        )
        assert row.get("clearPending") is True, (
            "clearPending must be True immediately after the terminal write when "
            "pending revocations exist.\n"
            "Mutation catch: remove 'clearPending = :clear_pending' from the "
            "update_expr in _handle_sovd_response — this assertion then fails "
            "because clearPending is absent from the row."
        )



# ---------------------------------------------------------------------------
# FG7.1 — VIN cross-check tests (security-review Cycle 1 Warning 1) — read path
# ---------------------------------------------------------------------------

def test_vin_mismatch_on_read_rejects_dtc_write(tables_real_schema, handler_mod_real_schema):
    """(FG7.1 mutation-1 catch — read path) A read whose topic VIN does not match
    the commands-row vin is rejected: no dtc-history row is written.

    A forged read_dtcs response on another vehicle's topic would write dtc-history
    rows attributed to the wrong vehicle.  The cross-check must catch the mismatch
    and return early before any DDB write.

    Mutation catch (1): drop the VIN comparison → write proceeds → dtc-history rows
    are created for the wrong vehicle → the empty-scan assertion below fails.
    """
    commands_table, dtc_history_table = tables_real_schema

    cmd_id = "cmd-vin-mismatch-read-001"
    # commands row: vehicleId differs from topic VIN (as in production with divergent vehicles)
    commands_table.put_item(Item={
        "commandId": cmd_id,
        "vehicleId": "VEH-TEST-001",
        "vin": "1FT8W3DT5MEC55401",  # must match the legitimate topic VIN
        "commandType": "read_dtcs",
        "status": "SENT",
        "timestamp": 1785854347000,
    })

    # Forged event: topic VIN is FOREIGN-VIN-99, not 1FT8W3DT5MEC55401.
    forged_event = {
        "topic": "cms/commands/things/FOREIGN-VIN-99/executions/corr-mismatch-r/sovd/response",
        "commandId": cmd_id,
        "correlationId": "corr-mismatch-r",
        "commandType": "sovd_read_dtcs",
        "status": "SUCCEEDED",
        "components": {
            "ECU_ENGINE": {
                "dtcs": [{"code": "P0420", "status": "confirmed",
                           "occurrence_count": 1, "first_seen_ms": 1735000000000,
                           "last_seen_ms": 1735000000000}],
            }
        },
    }
    handler_mod_real_schema.handler(forged_event, None)

    # No dtc-history row must be written.
    rows = dtc_history_table.scan()["Items"]
    assert len(rows) == 0, (
        f"No dtc-history rows must be written when topic VIN does not match "
        f"the command row's vin. Got {len(rows)} row(s). "
        "FG7.1 mutation-1 catch: dropping the VIN comparison lets the write proceed."
    )


def test_missing_topic_on_read_rejects_dtc_write(tables_real_schema, handler_mod_real_schema):
    """(FG7.1 mutation-3 catch — read path) A read response with no topic is
    rejected: fail closed — no dtc-history row is written.

    Mutation catch (3): treat missing topic as a pass → write proceeds →
    dtc-history rows are created → the empty-scan assertion below fails.
    """
    commands_table, dtc_history_table = tables_real_schema

    cmd_id = "cmd-no-topic-read-001"
    commands_table.put_item(Item={
        "commandId": cmd_id,
        "vehicleId": "VEH-TEST-001",
        "vin": "1FT8W3DT5MEC55401",
        "commandType": "read_dtcs",
        "status": "SENT",
        "timestamp": 1785854347000,
    })

    no_topic_payload = {
        # "topic" intentionally absent
        "commandId": cmd_id,
        "correlationId": "corr-no-topic-r",
        "commandType": "sovd_read_dtcs",
        "status": "SUCCEEDED",
        "components": {
            "ECU_ENGINE": {
                "dtcs": [{"code": "P0420", "status": "confirmed",
                           "occurrence_count": 1, "first_seen_ms": 1735000000000,
                           "last_seen_ms": 1735000000000}],
            }
        },
    }
    handler_mod_real_schema._handle_sovd_response(
        no_topic_payload, no_topic_payload,
        __import__("datetime").datetime.now(__import__("datetime").timezone.utc),
    )

    rows = dtc_history_table.scan()["Items"]
    assert len(rows) == 0, (
        f"No dtc-history rows must be written when topic is absent (fail-closed). "
        f"Got {len(rows)} row(s). "
        "FG7.1 mutation-3 catch: treating a missing topic as a pass lets the write proceed."
    )



# ---------------------------------------------------------------------------
# FG9: the dedup hit path must backfill `ecu` onto an ECU-less row.
#
# Found by the FIRST live run of the Group 4 gate, 2026-09-30, against staging.
# Everything below had already passed: 441 unit tests, four review cycles, one
# security review, twelve mutation batteries, and a deploy.
#
# What the live run showed. A P0420 fault was injected via `/faults`, the ECU
# reported it, and the SOVD scan's response carried
# `components.ECU_ENGINE.dtcs[0].code == "P0420"` — the observing path worked.
# And yet NO row with `source='sovd'` existed afterwards. The reason: the
# `fwe-uds-dtc` producer (FWE agent → Flink) had already written an ACTIVE
# P0420 row ~40 s earlier with no `ecu`. So the sparse-GSI dedup HIT, the
# UpdateItem branch ran, and the observed ECU was thrown away.
#
# D5's premise is that this path is the only producer that observes the ECU.
# True — but it is not the only producer that writes the ROW, and the other one
# usually gets there first. So D5 was closed in the unit tests and still open in
# production: the row stays ECU-less exactly as all 946 legacy rows are.
#
# No fixture could have caught this, because no fixture had a competing
# producer's row already sitting in the GSI. Only live data does.
# ---------------------------------------------------------------------------


def test_dedup_hit_backfills_ecu_onto_an_ecu_less_row(tables_real_schema, handler_mod_real_schema):
    """An existing ACTIVE row from another producer must gain the observed ECU.

    This is the live `fwe-uds-dtc` shape: ACTIVE, carries `activeCode` so it is
    in the sparse GSI, and has no `ecu`.

    Mutation catch: drop the `ecu = if_not_exists(...)` clause from the dedup
    UpdateItem and this fails while every other test in the file still passes —
    which is precisely the state that was deployed.
    """
    commands_table, dtc_table = tables_real_schema
    mod = handler_mod_real_schema

    _seed_command(commands_table, "cmd-fg9")

    # A row from the NON-observing producer: no `ecu`, but present in the GSI.
    dtc_table.put_item(Item={
        "vehicleId": "VEH-TEST-001",
        "timestamp": Decimal("1790769032832"),
        "code": "P0420",
        "activeCode": "P0420",
        "status": "ACTIVE",
        "source": "fwe-uds-dtc",
        "occurrenceCount": Decimal("1"),
    })

    mod.handler(_make_sovd_read_event(
        "cmd-fg9",
        components={"ECU_ENGINE": {"dtcs": [{"code": "P0420"}]}},
    ), None)

    rows = [r for r in dtc_table.scan()["Items"] if r.get("code") == "P0420"]
    assert len(rows) == 1, (
        f"dedup must still produce exactly one row for (vehicle, code); got {len(rows)}"
    )
    row = rows[0]
    assert row.get("ecu") == "ECU_ENGINE", (
        "the observing path must backfill the ECU it measured onto the existing "
        f"ECU-less row — that is the whole of D5. got ecu={row.get('ecu')!r}"
    )
    assert row.get("ecuObservedBy") == "sovd", (
        "provenance must record that this ECU was MEASURED, not derived from the "
        "code prefix — spec § 'Explicitly NOT backfilling' protects that "
        f"distinction. got {row.get('ecuObservedBy')!r}"
    )
    assert row.get("ecuObservedAt"), "ecuObservedAt must be set alongside ecu"
    # The dedup's own job must still be done.
    assert int(row["occurrenceCount"]) == 2, (
        f"occurrenceCount must still increment; got {row.get('occurrenceCount')}"
    )


def test_dedup_hit_does_not_overwrite_an_already_observed_ecu(tables_real_schema, handler_mod_real_schema):
    """A real prior observation must win over a later one.

    `if_not_exists` guarantees this, which also makes the backfill idempotent
    under QoS-1 redelivery.
    """
    commands_table, dtc_table = tables_real_schema
    mod = handler_mod_real_schema

    _seed_command(commands_table, "cmd-fg9b")

    dtc_table.put_item(Item={
        "vehicleId": "VEH-TEST-001",
        "timestamp": Decimal("1790769032833"),
        "code": "P0420",
        "activeCode": "P0420",
        "status": "ACTIVE",
        "source": "sovd",
        "ecu": "ECU_POWERTRAIN",        # an earlier, genuine observation
        "ecuObservedBy": "sovd",
        "ecuObservedAt": Decimal("1790769000000"),
        "occurrenceCount": Decimal("1"),
    })

    mod.handler(_make_sovd_read_event(
        "cmd-fg9b",
        components={"ECU_ENGINE": {"dtcs": [{"code": "P0420"}]}},
    ), None)

    rows = [r for r in dtc_table.scan()["Items"] if r.get("code") == "P0420"]
    assert len(rows) == 1
    assert rows[0].get("ecu") == "ECU_POWERTRAIN", (
        "an existing observed ECU must NOT be overwritten; got "
        f"{rows[0].get('ecu')!r}"
    )



# ---------------------------------------------------------------------------
# FG10: `sovdLastSeenAt` must be written on BOTH write paths, and refreshed.
#
# This is the field the Group 4 live gate keys its freshness floor on, so if it
# is missing or stale the gate silently stops asserting anything about the run
# it is in — the same vacuity FG5.2's commandId floor was added to prevent, and
# which FG9 reopened by making the commandId-bearing row the uncommon case.
#
# It is not test-only scaffolding: it answers "when did a real diagnostic read of
# the vehicle last confirm this fault?", which no other field on the row can.
# `lastSeenAt` cannot, because the cloud producers bump it too. `ecuObservedAt`
# cannot, because if_not_exists pins it to the first observation ever made.
# ---------------------------------------------------------------------------


def test_sovd_last_seen_at_written_on_insert(tables_real_schema, handler_mod_real_schema):
    """The PutItem (dedup MISS) path sets sovdLastSeenAt."""
    commands_table, dtc_table = tables_real_schema
    mod = handler_mod_real_schema

    _seed_command(commands_table, "cmd-fg10a")
    mod.handler(_make_sovd_read_event(
        "cmd-fg10a",
        components={"ECU_ENGINE": {"dtcs": [{"code": "P0171"}]}},
    ), None)

    rows = [r for r in dtc_table.scan()["Items"] if r.get("code") == "P0171"]
    assert len(rows) == 1
    assert rows[0].get("sovdLastSeenAt"), (
        "the insert path must record sovdLastSeenAt — the live gate's freshness "
        f"floor reads it. got keys {sorted(rows[0])}"
    )
    # Provenance must match the dedup-update branch. A row this path CREATED is
    # unambiguously measured, so it must not be less well-attributed than a
    # backfill onto another producer's row. The two branches disagreeing meant a
    # row's provenance depended on which producer won a race — caught live.
    assert rows[0].get("ecuObservedBy") == "sovd", (
        "the insert path must record ecu provenance too, not just the dedup path; "
        f"got {rows[0].get('ecuObservedBy')!r}"
    )
    assert rows[0].get("ecuObservedAt"), "insert path must set ecuObservedAt"


def test_sovd_last_seen_at_refreshed_on_dedup_hit(tables_real_schema, handler_mod_real_schema):
    """The dedup-hit path REFRESHES sovdLastSeenAt — no if_not_exists.

    This is the assertion that matters. `ecu`/`ecuObservedBy`/`ecuObservedAt` are
    deliberately if_not_exists so a real first observation is never overwritten;
    `sovdLastSeenAt` must NOT be, or it goes stale from the second observation
    onward and the live gate's floor can never be satisfied again.

    Mutation catch: wrap it in if_not_exists and this fails.
    """
    commands_table, dtc_table = tables_real_schema
    mod = handler_mod_real_schema

    stale = 1_700_000_000_000
    dtc_table.put_item(Item={
        "vehicleId": "VEH-TEST-001",
        "timestamp": Decimal("1790769032834"),
        "code": "P0171",
        "activeCode": "P0171",
        "status": "ACTIVE",
        "source": "fwe-uds-dtc",
        "sovdLastSeenAt": Decimal(str(stale)),   # a prior run's observation
        "ecu": "ECU_ENGINE",
        "ecuObservedBy": "sovd",
        "ecuObservedAt": Decimal(str(stale)),
        "occurrenceCount": Decimal("1"),
    })

    _seed_command(commands_table, "cmd-fg10b")
    mod.handler(_make_sovd_read_event(
        "cmd-fg10b",
        components={"ECU_ENGINE": {"dtcs": [{"code": "P0171"}]}},
    ), None)

    rows = [r for r in dtc_table.scan()["Items"] if r.get("code") == "P0171"]
    assert len(rows) == 1, f"dedup must keep one row; got {len(rows)}"
    row = rows[0]
    assert int(row["sovdLastSeenAt"]) > stale, (
        "sovdLastSeenAt must be REFRESHED on every observation. Still at the stale "
        f"value {stale} means it is wrapped in if_not_exists, which makes the live "
        "gate's freshness floor unsatisfiable from run 2 onward."
    )
    # The first-observation provenance must NOT have moved.
    assert int(row["ecuObservedAt"]) == stale, (
        "ecuObservedAt records the FIRST observation and must not be refreshed; "
        f"got {row.get('ecuObservedAt')}"
    )



def test_insert_path_does_not_claim_provenance_without_an_ecu(
    tables_real_schema, handler_mod_real_schema
):
    """An empty component key must not produce `ecuObservedBy='sovd'` beside `ecu=''`.

    Review Cycle 5 Suggestion: the dedup-update branch guards its provenance trio on
    `if ecu_id:` while the insert branch wrote it unconditionally, so an empty
    component key yielded a row claiming a MEASURED ECU that carries no ECU. That is
    worse than recording neither — `ecuObservedBy` exists precisely to let a reader
    distinguish measured from inferred, and a measurement of nothing corrupts that
    signal.

    Caught only because the mutation was run: the guard was added with no test, and
    removing it left all 47 tests in these two files passing.
    """
    commands_table, dtc_table = tables_real_schema
    mod = handler_mod_real_schema

    _seed_command(commands_table, "cmd-noecu")
    mod.handler(_make_sovd_read_event(
        "cmd-noecu",
        components={"": {"dtcs": [{"code": "P0128"}]}},   # empty ECU name
    ), None)

    rows = [r for r in dtc_table.scan()["Items"] if r.get("code") == "P0128"]
    if not rows:
        # Acceptable: the handler may reject an empty component outright. What must
        # NOT happen is a row asserting provenance it does not have.
        return
    row = rows[0]
    assert not row.get("ecuObservedBy"), (
        "a row with no usable ECU must not claim ecuObservedBy='sovd' — that asserts "
        f"a measurement of nothing. got ecu={row.get('ecu')!r} "
        f"ecuObservedBy={row.get('ecuObservedBy')!r}"
    )
    assert not row.get("ecuObservedAt"), (
        f"ecuObservedAt must not be set without an ecu; got {row.get('ecuObservedAt')!r}"
    )
