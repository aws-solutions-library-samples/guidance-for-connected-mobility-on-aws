# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
Prepare a state_template command for publishing to FWE.

Spec: .kiro/specs/2026-12-01-fwe-last-known-state § D7 (Design B).

Group 3 calls prepare() from commands_lambda.py after
_authorize_per_vin(..., write_route=True).  This module has no boto3 or
IoT side-effects: it only validates, looks up two DynamoDB items via the
injected table handles, and returns a Prepared package or a Refusal.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Union

import command_request_pb2 as _pb
from _shared import lks_items, state_template_ids

# Allowed body keys per operation
_BASE_KEYS = frozenset({"command_type", "stateTemplate", "operation"})
_ACTIVATE_KEYS = _BASE_KEYS | frozenset({"deactivateAfterSeconds"})


@dataclass
class Refusal:
    status: int
    body: dict


@dataclass
class Prepared:
    payload: bytes          # serialized CommandRequest protobuf
    topic: str              # FWE request topic
    command_row: dict       # ready for COMMANDS_TABLE.put_item(Item=...)
    session_update: dict    # ready for VEHICLE_STATE_TABLE.update_item(**...)


# ── Public entry point ────────────────────────────────────────────────────────

def prepare(
    body: dict,
    *,
    vehicle_id: str,
    vin: str,
    now_ms: int,
    command_id: str,
    templates_table,
    vehicle_state_table,
    settings: dict,
) -> Union[Prepared, Refusal]:
    """Validate body, look up DynamoDB, and return Prepared or Refusal.

    Does NOT publish to IoT or write to DynamoDB — the caller does both.
    """
    # 1. Validate operation (must be known before checking allowed keys).
    operation = body.get("operation")
    if operation not in lks_items.OPERATIONS:
        return Refusal(400, {"error": f"operation must be one of {list(lks_items.OPERATIONS)}"})

    # 2. Reject unknown keys (operation determines whether deactivateAfterSeconds is allowed).
    allowed_keys = _ACTIVATE_KEYS if operation == "activate" else _BASE_KEYS
    unknown = set(body.keys()) - allowed_keys
    if unknown:
        return Refusal(400, {"error": f"unknown field(s): {sorted(unknown)}"})

    # 3. Validate stateTemplate name.
    template_name = body.get("stateTemplate")
    name_error = (
        state_template_ids.validate_name(template_name)
        if template_name is not None
        else "stateTemplate is required"
    )
    if name_error:
        return Refusal(400, {"error": name_error})

    # 4. Validate deactivateAfterSeconds for activate; refuse it for others.
    if operation == "activate":
        das = body.get("deactivateAfterSeconds")
        if das is None:
            return Refusal(400, {"error": "activate requires deactivateAfterSeconds"})
        # bool is a subclass of int in Python — reject it explicitly.
        if isinstance(das, bool) or not isinstance(das, int):
            return Refusal(400, {"error": "deactivateAfterSeconds must be an int, not bool"})
        watch_max = settings["watchMaxSeconds"]
        if not (1 <= das <= watch_max):
            return Refusal(
                400,
                {"error": f"deactivateAfterSeconds must be 1..{watch_max}; got {das}"},
            )
    elif "deactivateAfterSeconds" in body:
        return Refusal(
            400,
            {"error": f"deactivateAfterSeconds is not valid for {operation!r}"},
        )

    # 5. Template DEF must exist.
    def_resp = templates_table.get_item(Key={
        lks_items.TEMPLATES_PK: lks_items.template_pk(template_name),
        lks_items.TEMPLATES_SK: lks_items.DEF_SK,
    })
    if "Item" not in def_resp:
        return Refusal(404, {"error": f"template {template_name!r} not found"})

    # 6. Car check-in must be fresh (SYNC item).
    sync_resp = vehicle_state_table.get_item(Key={
        lks_items.STATE_PK: vin,
        lks_items.STATE_SK: lks_items.SYNC_SK,
    })
    sync_item = sync_resp.get("Item")
    last_checkin = sync_item.get(lks_items.F_LAST_CHECKIN_AT) if sync_item else None
    stale_ms = settings["checkinStaleSeconds"] * 1000
    if last_checkin is None or (now_ms - int(last_checkin)) > stale_ms:
        checkin_desc = (
            datetime.fromtimestamp(int(last_checkin) / 1000, tz=timezone.utc).isoformat()
            if last_checkin is not None
            else "never"
        )
        return Refusal(
            409,
            {"error": (
                "the car's FleetWise Edge Agent is not connected; "
                f"last check-in {checkin_desc}"
            )},
        )

    # 7. Template must be HEALTHY on this car and carry a carSyncId.
    status_resp = vehicle_state_table.get_item(Key={
        lks_items.STATE_PK: vin,
        lks_items.STATE_SK: lks_items.status_sk(template_name),
    })
    status_item = status_resp.get("Item")
    sync_status = status_item.get(lks_items.F_SYNC_STATUS) if status_item else None
    if sync_status != lks_items.STATUS_HEALTHY:
        current = sync_status or "MISSING"
        return Refusal(
            409,
            {"error": f"template {template_name!r} is not HEALTHY on this vehicle; status: {current}"},
        )
    car_sync_id = status_item.get(lks_items.F_CAR_SYNC_ID)
    if not car_sync_id:
        return Refusal(
            409,
            {"error": f"template {template_name!r} is HEALTHY but has no carSyncId"},
        )

    # 8. Build protobuf payload (exactly one StateTemplateInformation).
    req = _pb.CommandRequest()
    req.command_id = command_id
    req.timeout_ms = settings["commandTimeoutMs"]
    req.issued_timestamp_ms = now_ms
    info = req.last_known_state_command.state_template_information.add()
    info.state_template_sync_id = car_sync_id
    if operation == "activate":
        info.activate_operation.deactivate_after_seconds = body["deactivateAfterSeconds"]
    elif operation == "deactivate":
        info.deactivate_operation.CopyFrom(
            _pb.LastKnownStateCommand.DeactivateOperation()
        )
    else:  # fetch_snapshot
        info.fetch_snapshot_operation.CopyFrom(
            _pb.LastKnownStateCommand.FetchSnapshotOperation()
        )
    payload = req.SerializeToString()

    # 9. Derived values.
    topic = f"cms/commands/things/{vin}/executions/{command_id}/request/protobuf"
    now_sec = now_ms // 1000
    issued_at = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).isoformat()

    # 10. Command row (written to cms-{stage}-storage-commands by the caller).
    command_row: dict = {
        "commandId": command_id,
        "vehicleId": vehicle_id,
        "commandName": f"state_template:{operation}",
        "type": "state_template",
        "operation": operation,
        "stateTemplate": template_name,
        "syncId": car_sync_id,
        "status": "SENT",
        "issuedAt": issued_at,
        "timestamp": now_ms,
        "topic": topic,
        "ttl": now_sec + 7 * 86400,
    }
    if operation == "activate":
        command_row["deactivateAt"] = now_ms + body["deactivateAfterSeconds"] * 1000

    # 11. Session update (written to vehicle_state_table SESSION#{name} by the caller).
    session_update = _build_session_update(
        vin=vin,
        template_name=template_name,
        operation=operation,
        command_id=command_id,
        now_ms=now_ms,
        das=body.get("deactivateAfterSeconds"),
    )

    return Prepared(
        payload=payload,
        topic=topic,
        command_row=command_row,
        session_update=session_update,
    )


# ── Internal helpers ──────────────────────────────────────────────────────────

def _build_session_update(
    *,
    vin: str,
    template_name: str,
    operation: str,
    command_id: str,
    now_ms: int,
    das,  # int | None; set only for activate
) -> dict:
    """Return UpdateItem kwargs for the SESSION#{template_name} item.

    Uses '#n_{fieldName}' / ':v_{fieldName}' placeholders so callers can
    extract specific values without parsing the UpdateExpression string.
    """
    now_sec = now_ms // 1000
    sets: dict = {
        lks_items.F_LAST_COMMAND_ID: command_id,
        lks_items.F_LAST_OPERATION: operation,
        lks_items.F_LAST_SENT_COMMAND_AT: now_ms,
        lks_items.F_TTL: now_sec + 7 * 86400,
    }
    if operation == "activate":
        sets[lks_items.F_WATCH_UNTIL] = now_ms + das * 1000
        sets[lks_items.F_LAST_SNAPSHOT_AT] = now_ms
    elif operation == "deactivate":
        sets[lks_items.F_WATCH_UNTIL] = now_ms
    else:  # fetch_snapshot
        sets[lks_items.F_LAST_SNAPSHOT_AT] = now_ms

    names: dict = {}
    values: dict = {}
    parts: list = []
    for field, val in sets.items():
        names[f"#n_{field}"] = field
        values[f":v_{field}"] = val
        parts.append(f"#n_{field} = :v_{field}")

    return {
        "Key": {
            lks_items.STATE_PK: vin,
            lks_items.STATE_SK: lks_items.session_sk(template_name),
        },
        "UpdateExpression": "SET " + ", ".join(parts),
        "ExpressionAttributeNames": names,
        "ExpressionAttributeValues": values,
    }
