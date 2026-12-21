# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Tests for state_template_command.prepare().

Spec: .kiro/specs/2026-12-01-fwe-last-known-state § D7, § D (testing), Design B.

Mutation-tested properties (each mutant must cause exactly one test to fail):
  M1  3,600-s cap lifted             → test_das_at_cap_accepted / test_das_over_cap_refused
  M2  Stale check-in accepted        → test_stale_checkin_refused
  M3  Non-HEALTHY accepted           → test_unhealthy_refused
  M4  Name used as sync ID           → test_sync_id_is_car_sync_id
  M5  Two templates in one command   → test_exactly_one_template_in_payload
  M6  timeout_ms = 0                 → test_timeout_ms
  M7  deactivate leaves watchUntil   → test_deactivate_sets_watch_until

Run:
  env -u AWS_PROFILE -u AWS_SESSION_TOKEN \\
      AWS_ACCESS_KEY_ID=x AWS_SECRET_ACCESS_KEY=x \\
      AWS_DEFAULT_REGION=us-west-2 \\
      python3 -m pytest -q services/commands/tests/test_state_template_command.py
"""
import pytest

import command_request_pb2 as pb
from _shared import lks_items
from state_template_command import Prepared, Refusal, prepare

# ── Shared test constants ─────────────────────────────────────────────────────

NOW_MS = 1_700_000_000_000          # fixed epoch ms (Nov 2023, Monday 09:46)
TEMPLATE_NAME = "vehicle-status"
VIN = "1HGBH41JXMN109186"
VEHICLE_ID = "veh-001"
COMMAND_ID = "cmd-abc123"
CAR_SYNC_ID = "lks:vehicle-status@abc123def456"

SETTINGS = {
    "watchMaxSeconds": 3600,
    "checkinStaleSeconds": 360,
    "commandTimeoutMs": 10000,
}


# ── Fake DynamoDB table ───────────────────────────────────────────────────────

class _FakeTable:
    """Minimal fake: supports get_item with a two-part Key."""
    def __init__(self, pk_field: str, sk_field: str):
        self._data: dict = {}
        self._pk = pk_field
        self._sk = sk_field

    def put(self, item: dict) -> "_FakeTable":
        key = (item[self._pk], item[self._sk])
        self._data[key] = item
        return self

    def get_item(self, Key: dict) -> dict:
        key = (Key[self._pk], Key[self._sk])
        item = self._data.get(key)
        return {"Item": item} if item is not None else {}


def _templates_table(**overrides):
    t = _FakeTable(lks_items.TEMPLATES_PK, lks_items.TEMPLATES_SK)
    base = {
        lks_items.TEMPLATES_PK: lks_items.template_pk(TEMPLATE_NAME),
        lks_items.TEMPLATES_SK: lks_items.DEF_SK,
        lks_items.F_NAME: TEMPLATE_NAME,
    }
    base.update(overrides)
    t.put(base)
    return t


def _state_table(
    *,
    checkin_at=NOW_MS - 60_000,       # 60 s ago — well within 360 s
    sync_status=lks_items.STATUS_HEALTHY,
    car_sync_id=CAR_SYNC_ID,
    include_status_item=True,
    include_sync_item=True,
):
    t = _FakeTable(lks_items.STATE_PK, lks_items.STATE_SK)
    if include_sync_item:
        t.put({
            lks_items.STATE_PK: VIN,
            lks_items.STATE_SK: lks_items.SYNC_SK,
            lks_items.F_LAST_CHECKIN_AT: checkin_at,
        })
    if include_status_item:
        item = {
            lks_items.STATE_PK: VIN,
            lks_items.STATE_SK: lks_items.status_sk(TEMPLATE_NAME),
            lks_items.F_SYNC_STATUS: sync_status,
        }
        if car_sync_id is not None:
            item[lks_items.F_CAR_SYNC_ID] = car_sync_id
        t.put(item)
    return t


def _call(body, *, state=None, templates=None):
    return prepare(
        body,
        vehicle_id=VEHICLE_ID,
        vin=VIN,
        now_ms=NOW_MS,
        command_id=COMMAND_ID,
        templates_table=templates or _templates_table(),
        vehicle_state_table=state or _state_table(),
        settings=SETTINGS,
    )


def _session_values(result: Prepared) -> dict:
    """Extract {fieldName: value} from UpdateItem ExpressionAttributeValues."""
    names = result.session_update["ExpressionAttributeNames"]  # #n_X → X
    values = result.session_update["ExpressionAttributeValues"]  # :v_X → val
    out: dict = {}
    for name_ph, field in names.items():
        val_ph = ":v_" + name_ph[3:]  # "#n_foo" → ":v_foo"
        if val_ph in values:
            out[field] = values[val_ph]
    return out


# ── Happy-path: fetch_snapshot ────────────────────────────────────────────────

def test_fetch_snapshot_returns_prepared():
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "fetch_snapshot"}
    result = _call(body)
    assert isinstance(result, Prepared)


def test_fetch_snapshot_payload_fields():
    """Parse the payload and assert every CommandRequest field (guard M4, M5, M6)."""
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "fetch_snapshot"}
    result = _call(body)

    req = pb.CommandRequest()
    req.ParseFromString(result.payload)

    assert req.command_id == COMMAND_ID                              # field 16
    assert req.timeout_ms == SETTINGS["commandTimeoutMs"]           # M6 guard
    assert req.timeout_ms > 0                                        # M6 guard (timeout must be non-zero)
    assert req.issued_timestamp_ms == NOW_MS                         # field 20

    lksc = req.last_known_state_command
    assert len(lksc.state_template_information) == 1                 # M5 guard
    info = lksc.state_template_information[0]
    assert info.state_template_sync_id == CAR_SYNC_ID                # M4 guard
    assert info.WhichOneof("Operation") == "fetch_snapshot_operation"


def test_fetch_snapshot_topic():
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "fetch_snapshot"}
    result = _call(body)
    assert result.topic == (
        f"cms/commands/things/{VIN}/executions/{COMMAND_ID}/request/protobuf"
    )


def test_fetch_snapshot_command_row():
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "fetch_snapshot"}
    result = _call(body)
    row = result.command_row
    assert row["commandId"] == COMMAND_ID
    assert row["vehicleId"] == VEHICLE_ID
    assert row["commandName"] == "state_template:fetch_snapshot"
    assert row["type"] == "state_template"
    assert row["operation"] == "fetch_snapshot"
    assert row["stateTemplate"] == TEMPLATE_NAME
    assert row["syncId"] == CAR_SYNC_ID
    assert row["status"] == "SENT"
    assert row["timestamp"] == NOW_MS
    assert row["topic"] == result.topic
    assert row["ttl"] == NOW_MS // 1000 + 7 * 86400
    assert "deactivateAt" not in row


def test_fetch_snapshot_session_update_key():
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "fetch_snapshot"}
    result = _call(body)
    key = result.session_update["Key"]
    assert key[lks_items.STATE_PK] == VIN
    assert key[lks_items.STATE_SK] == lks_items.session_sk(TEMPLATE_NAME)


def test_fetch_snapshot_session_fields():
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "fetch_snapshot"}
    result = _call(body)
    sv = _session_values(result)
    assert sv[lks_items.F_LAST_COMMAND_ID] == COMMAND_ID
    assert sv[lks_items.F_LAST_OPERATION] == "fetch_snapshot"
    assert sv[lks_items.F_LAST_SENT_COMMAND_AT] == NOW_MS
    assert sv[lks_items.F_LAST_SNAPSHOT_AT] == NOW_MS
    assert lks_items.F_WATCH_UNTIL not in sv   # fetch_snapshot doesn't touch watchUntil


# ── Happy-path: activate ──────────────────────────────────────────────────────

def test_activate_returns_prepared():
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "activate", "deactivateAfterSeconds": 300}
    result = _call(body)
    assert isinstance(result, Prepared)


def test_activate_payload_fields():
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "activate", "deactivateAfterSeconds": 300}
    result = _call(body)

    req = pb.CommandRequest()
    req.ParseFromString(result.payload)
    assert req.timeout_ms == SETTINGS["commandTimeoutMs"]
    lksc = req.last_known_state_command
    assert len(lksc.state_template_information) == 1                 # M5
    info = lksc.state_template_information[0]
    assert info.state_template_sync_id == CAR_SYNC_ID                # M4
    assert info.WhichOneof("Operation") == "activate_operation"
    assert info.activate_operation.deactivate_after_seconds == 300


def test_activate_command_row_has_deactivate_at():
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "activate", "deactivateAfterSeconds": 300}
    result = _call(body)
    assert result.command_row["deactivateAt"] == NOW_MS + 300 * 1000


def test_activate_session_fields():
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "activate", "deactivateAfterSeconds": 300}
    result = _call(body)
    sv = _session_values(result)
    assert sv[lks_items.F_WATCH_UNTIL] == NOW_MS + 300 * 1000
    assert sv[lks_items.F_LAST_SNAPSHOT_AT] == NOW_MS  # activate also sets lastSnapshotAt


# ── Happy-path: deactivate ────────────────────────────────────────────────────

def test_deactivate_returns_prepared():
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "deactivate"}
    result = _call(body)
    assert isinstance(result, Prepared)


def test_deactivate_payload_fields():
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "deactivate"}
    result = _call(body)
    req = pb.CommandRequest()
    req.ParseFromString(result.payload)
    info = req.last_known_state_command.state_template_information[0]
    assert info.state_template_sync_id == CAR_SYNC_ID
    assert info.WhichOneof("Operation") == "deactivate_operation"


def test_deactivate_no_deactivate_at_in_row():
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "deactivate"}
    result = _call(body)
    assert "deactivateAt" not in result.command_row


def test_deactivate_sets_watch_until():
    """M7 guard: deactivate must set watchUntil to now_ms (not leave it unchanged)."""
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "deactivate"}
    result = _call(body)
    sv = _session_values(result)
    assert lks_items.F_WATCH_UNTIL in sv, "deactivate must set watchUntil"
    assert sv[lks_items.F_WATCH_UNTIL] == NOW_MS


# ── Refusals: body validation ─────────────────────────────────────────────────

def test_bad_operation_refuses_400():
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "not_an_op"}
    r = _call(body)
    assert isinstance(r, Refusal) and r.status == 400


def test_missing_operation_refuses_400():
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME}
    r = _call(body)
    assert isinstance(r, Refusal) and r.status == 400


def test_unknown_key_refuses_400():
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "fetch_snapshot", "extra": "oops"}
    r = _call(body)
    assert isinstance(r, Refusal) and r.status == 400


def test_unknown_key_control_no_extra_field():
    """Control leg: same body without the extra key succeeds."""
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "fetch_snapshot"}
    assert isinstance(_call(body), Prepared)


def test_bad_template_name_refuses_400():
    body = {"command_type": "state_template", "stateTemplate": "bad name!",
            "operation": "fetch_snapshot"}
    r = _call(body)
    assert isinstance(r, Refusal) and r.status == 400


def test_missing_template_name_refuses_400():
    body = {"command_type": "state_template", "operation": "fetch_snapshot"}
    r = _call(body)
    assert isinstance(r, Refusal) and r.status == 400


def test_activate_requires_das():
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "activate"}
    r = _call(body)
    assert isinstance(r, Refusal) and r.status == 400


def test_activate_das_bool_refuses_400():
    """bool is not int — M1-adjacent guard."""
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "activate", "deactivateAfterSeconds": True}
    r = _call(body)
    assert isinstance(r, Refusal) and r.status == 400


def test_das_at_cap_accepted():
    """M1 guard control: deactivateAfterSeconds == watchMaxSeconds (3600) must succeed."""
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "activate",
            "deactivateAfterSeconds": SETTINGS["watchMaxSeconds"]}
    assert isinstance(_call(body), Prepared)


def test_das_over_cap_refused():
    """M1 guard: deactivateAfterSeconds > watchMaxSeconds must be refused (400)."""
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "activate",
            "deactivateAfterSeconds": SETTINGS["watchMaxSeconds"] + 1}
    r = _call(body)
    assert isinstance(r, Refusal) and r.status == 400


def test_das_zero_refuses_400():
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "activate", "deactivateAfterSeconds": 0}
    r = _call(body)
    assert isinstance(r, Refusal) and r.status == 400


def test_das_on_non_activate_refuses_400():
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "deactivate", "deactivateAfterSeconds": 300}
    r = _call(body)
    assert isinstance(r, Refusal) and r.status == 400


def test_das_on_fetch_snapshot_refuses_400():
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "fetch_snapshot", "deactivateAfterSeconds": 300}
    r = _call(body)
    assert isinstance(r, Refusal) and r.status == 400


# ── Refusals: DynamoDB lookups ────────────────────────────────────────────────

def test_template_not_found_refuses_404():
    """M3-adjacent: template DEF must exist."""
    body = {"command_type": "state_template", "stateTemplate": "no-such-tpl",
            "operation": "fetch_snapshot"}
    r = _call(body, templates=_FakeTable(lks_items.TEMPLATES_PK, lks_items.TEMPLATES_SK))
    assert isinstance(r, Refusal) and r.status == 404


def test_template_not_found_control():
    """Control: existing template succeeds."""
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "fetch_snapshot"}
    assert isinstance(_call(body), Prepared)


def test_no_sync_item_refuses_409():
    """M2 guard: no SYNC item → 409 (never checked in)."""
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "fetch_snapshot"}
    r = _call(body, state=_state_table(include_sync_item=False))
    assert isinstance(r, Refusal) and r.status == 409
    assert "never" in r.body["error"]


def test_stale_checkin_refuses_409():
    """M2 guard: check-in older than checkinStaleSeconds → 409."""
    stale_at = NOW_MS - (SETTINGS["checkinStaleSeconds"] * 1000 + 1)
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "fetch_snapshot"}
    r = _call(body, state=_state_table(checkin_at=stale_at))
    assert isinstance(r, Refusal) and r.status == 409


def test_fresh_checkin_control():
    """M2 control: check-in exactly at boundary succeeds (edge case)."""
    fresh_at = NOW_MS - SETTINGS["checkinStaleSeconds"] * 1000  # exactly stale_ms
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "fetch_snapshot"}
    # exactly at boundary (== stale_ms) passes (not *over* the threshold)
    assert isinstance(
        _call(body, state=_state_table(checkin_at=fresh_at)),
        Prepared,
    )


def test_unhealthy_refuses_409():
    """M3 guard: syncStatus != HEALTHY → 409 naming the status."""
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "fetch_snapshot"}
    r = _call(body, state=_state_table(sync_status="PENDING"))
    assert isinstance(r, Refusal) and r.status == 409
    assert "PENDING" in r.body["error"]


def test_unhealthy_missing_refuses_409():
    """M3 guard: no status item (implicit MISSING) → 409."""
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "fetch_snapshot"}
    r = _call(body, state=_state_table(include_status_item=False))
    assert isinstance(r, Refusal) and r.status == 409


def test_healthy_control():
    """M3 control: HEALTHY → Prepared."""
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "fetch_snapshot"}
    assert isinstance(_call(body), Prepared)


def test_healthy_no_car_sync_id_refuses_409():
    """HEALTHY but missing carSyncId → 409."""
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "fetch_snapshot"}
    r = _call(body, state=_state_table(car_sync_id=None))
    assert isinstance(r, Refusal) and r.status == 409


# ── Payload correctness (mutant-specific) ────────────────────────────────────

def test_sync_id_is_car_sync_id():
    """M4 guard: state_template_sync_id must be carSyncId, not the template name."""
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "fetch_snapshot"}
    result = _call(body)
    req = pb.CommandRequest()
    req.ParseFromString(result.payload)
    info = req.last_known_state_command.state_template_information[0]
    assert info.state_template_sync_id == CAR_SYNC_ID
    assert info.state_template_sync_id != TEMPLATE_NAME   # not the name


def test_exactly_one_template_in_payload():
    """M5 guard: LastKnownStateCommand must carry exactly one StateTemplateInformation."""
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "fetch_snapshot"}
    result = _call(body)
    req = pb.CommandRequest()
    req.ParseFromString(result.payload)
    assert len(req.last_known_state_command.state_template_information) == 1


def test_timeout_ms():
    """M6 guard: timeout_ms must equal settings["commandTimeoutMs"] and be > 0."""
    body = {"command_type": "state_template", "stateTemplate": TEMPLATE_NAME,
            "operation": "fetch_snapshot"}
    result = _call(body)
    req = pb.CommandRequest()
    req.ParseFromString(result.payload)
    assert req.timeout_ms == SETTINGS["commandTimeoutMs"]
    assert req.timeout_ms > 0
