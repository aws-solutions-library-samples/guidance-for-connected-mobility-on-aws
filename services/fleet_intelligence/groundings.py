"""Groundings module — G6-7, G6-8, G6-9.

Table key: pk=vehicleId, sk=actionId.
Sparse GSI: open-groundings-index (pk=openFleetId, sk=groundedAt, projection ALL).
"""
from __future__ import annotations

import datetime
import os
import re
from typing import Any

GROUNDINGS_TABLE = os.environ.get("GROUNDINGS_TABLE_NAME", "")
OPEN_INDEX = "open-groundings-index"

_CAMPAIGN_ID_RE = re.compile(r"^MRD-\d{4}-\d{3}$")
_PRINTABLE_RE = re.compile(r"^[!-~]{1,128}$")
# Stage D fault form (spec 2026-10-05-fi-fleet-health-stage-d D9; group7-notes G7-D7).
_FAULT_CODE_RE = re.compile(r"^[A-Z0-9_]{2,32}$")
MAX_FAULT_CODES = 10
REASON_FAULT = "fault"

_403 = '{"error": "Not authorized for the requested fleet scope"}'


def _utcnow() -> str:
    return datetime.datetime.now(datetime.timezone.utc).isoformat()


def _err_r(status: int, msg: str) -> dict[str, Any]:
    import json  # noqa: PLC0415
    return {"statusCode": status, "body": json.dumps({"error": msg})}


def resolve_vehicle(
    body: dict[str, Any],
    table_fn: Any,
    vehicles_table: str,
) -> "tuple[dict[str, Any], None] | tuple[None, dict[str, Any]]":
    """Resolve body → registry row, or return (None, error_response).

    G6-7: vehicleId → GetItem; vin only → vin-index Query (all pages);
    both given → GetItem, then verify vin matches; registry row without fleetId → 403.
    """
    from boto3.dynamodb.conditions import Key  # noqa: PLC0415

    vtable = table_fn(vehicles_table)
    raw_vid = body.get("vehicleId")
    if raw_vid is not None:
        if not isinstance(raw_vid, str):
            return None, _err_r(400, "vehicleId must be a string")
        vid = raw_vid.strip() or None
    else:
        vid = None
    raw_vin = body.get("vin")
    if raw_vin is not None:
        if not isinstance(raw_vin, str):
            return None, _err_r(400, "vin must be a string")
        vin = raw_vin.strip() or None
    else:
        vin = None

    if not vid and not vin:
        return None, _err_r(400, "vin or vehicleId required")

    if vid:
        # GetItem by vehicleId
        resp = vtable.get_item(Key={"vehicleId": vid})
        row = resp.get("Item")
        if row is None:
            return None, _err_r(403, "Not authorized for the requested fleet scope")
        # If vin was also provided, verify it names the same row
        if not row.get("vehicleId") or not row.get("vin"):
            return None, _err_r(403, "Not authorized for the requested fleet scope")
        if vin and str(row.get("vin", "")) != vin:
            return None, _err_r(400, "vehicleId and vin identify different vehicles")
        if not row.get("fleetId"):
            return None, _err_r(403, "Not authorized for the requested fleet scope")
        return row, None

    # vin-only path: Query vin-index, all pages, fail-closed on >1 hit
    kwargs: dict[str, Any] = {
        "IndexName": "vin-index",
        "KeyConditionExpression": Key("vin").eq(vin),
    }
    hits: list[dict] = []
    while True:
        r = vtable.query(**kwargs)
        page = r.get("Items") or []
        hits.extend(page)
        if len(hits) > 1:
            return None, _err_r(400, "VIN matches multiple vehicles")
        lk = r.get("LastEvaluatedKey") or None
        if not lk:
            break
        kwargs["ExclusiveStartKey"] = lk
    if not hits:
        return None, _err_r(403, "Not authorized for the requested fleet scope")
    index_row = hits[0]
    if not index_row.get("vehicleId") or not index_row.get("vin"):
        return None, _err_r(403, "Not authorized for the requested fleet scope")
    # G3-5: vin-index is KEYS_ONLY (vehicleId + vin only).
    # GetItem the base table to get fleetId and the full row.
    full_resp = vtable.get_item(Key={"vehicleId": index_row["vehicleId"]})
    row = full_resp.get("Item")
    if row is None or not row.get("fleetId"):
        return None, _err_r(403, "Not authorized for the requested fleet scope")
    if not row.get("vehicleId") or not row.get("vin"):
        return None, _err_r(403, "Not authorized for the requested fleet scope")
    # Security cycle 1 W2: vin-index is eventually consistent. After a VIN reassignment
    # a stale hit can name a vehicle whose base row now holds another VIN (and maybe
    # another fleet); authorising on that row would answer for the requested VIN.
    if str(row["vin"]) != vin:
        return None, _err_r(403, "Not authorized for the requested fleet scope")
    return row, None


def create_grounding(
    table_fn: Any,
    groundings_table: str,
    vehicle_id: str,
    action_id: str,
    vin: str,
    fleet_id: str,
    campaign_id: str,
    finding_id: str,
    approver_sub: str,
    *,
    grounded_by_kind: "str | None" = None,
) -> dict[str, Any]:
    """Conditional put (attribute_not_exists(actionId)). Returns HTTP response dict."""
    from boto3.dynamodb.conditions import Attr  # noqa: PLC0415
    from botocore.exceptions import ClientError  # noqa: PLC0415
    import json  # noqa: PLC0415

    gtable = table_fn(groundings_table)
    grounded_at = _utcnow()
    item: dict[str, Any] = {
        "vehicleId": vehicle_id,
        "actionId": action_id,
        "vin": vin,
        "fleetId": fleet_id,
        "openFleetId": fleet_id,
        "campaignId": campaign_id,
        "findingId": finding_id,
        "approverSub": approver_sub,
        "groundedAt": grounded_at,
    }
    if isinstance(grounded_by_kind, str):
        item["groundedByKind"] = grounded_by_kind
    try:
        gtable.put_item(
            Item=item,
            ConditionExpression=Attr("actionId").not_exists(),
        )
        return {"statusCode": 201, "body": json.dumps(item)}
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
    # CCF → read-back the stored record
    read = gtable.get_item(Key={"vehicleId": vehicle_id, "actionId": action_id})
    stored = read.get("Item")
    if stored is None:
        return {"statusCode": 503, "body": '{"error": "grounding lost between write and read-back"}'}
    if stored.get("fleetId") != fleet_id:
        return {"statusCode": 403, "body": _403}
    if stored.get("campaignId") == campaign_id and stored.get("findingId") == finding_id:
        return {"statusCode": 200, "body": json.dumps(stored)}
    return {"statusCode": 409, "body": '{"error": "grounding already recorded with different body"}'}


def validate_fault_codes(raw: Any) -> "list[str] | None":
    """Sorted unique fault codes, or None: 1-10 strings, each ``^[A-Z0-9_]{2,32}$``."""
    if not isinstance(raw, list) or not 1 <= len(raw) <= MAX_FAULT_CODES:
        return None
    if any(not isinstance(c, str) or not _FAULT_CODE_RE.match(c) for c in raw):
        return None
    if len(set(raw)) != len(raw):
        return None
    return sorted(raw)


def create_fault_grounding(
    table_fn: Any,
    groundings_table: str,
    vehicle_id: str,
    action_id: str,
    vin: str,
    fleet_id: str,
    fault_codes: "list[str]",
    finding_id: str,
    approver_sub: str,
    *,
    grounded_by_kind: "str | None" = None,
) -> dict[str, Any]:
    """Stage D's fault form of ``create_grounding`` (spec D9, group7-notes G7-D7).

    The row is Stage C's minus ``campaignId``, plus ``reason: fault`` and ``faultCodes``.
    Idempotent on (vehicleId, actionId): the same body again is 200, a different one 409.
    Another open fault grounding on the vehicle with an overlapping code is 409
    ``already_grounded``: the operator returns the vehicle to service first.
    """
    from boto3.dynamodb.conditions import Attr  # noqa: PLC0415
    from botocore.exceptions import ClientError  # noqa: PLC0415
    import json  # noqa: PLC0415

    codes = sorted(set(fault_codes))
    for row in open_groundings_for_vehicle(table_fn, groundings_table, vehicle_id):
        if (
            row.get("actionId") != action_id
            and row.get("reason") == REASON_FAULT
            and set(row.get("faultCodes") or []) & set(codes)
        ):
            return {"statusCode": 409, "body": json.dumps({
                "reason": "already_grounded",
                "message": "This vehicle is already grounded for one of these faults.",
            })}
    gtable = table_fn(groundings_table)
    item: dict[str, Any] = {
        "vehicleId": vehicle_id,
        "actionId": action_id,
        "vin": vin,
        "fleetId": fleet_id,
        "openFleetId": fleet_id,
        "reason": REASON_FAULT,
        "faultCodes": codes,
        "findingId": finding_id,
        "approverSub": approver_sub,
        "groundedAt": _utcnow(),
    }
    if isinstance(grounded_by_kind, str):
        item["groundedByKind"] = grounded_by_kind
    try:
        gtable.put_item(Item=item, ConditionExpression=Attr("actionId").not_exists())
        return {"statusCode": 201, "body": json.dumps(item)}
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
    stored = gtable.get_item(Key={"vehicleId": vehicle_id, "actionId": action_id}).get("Item")
    if stored is None:
        return {"statusCode": 503, "body": '{"error": "grounding lost between write and read-back"}'}
    if stored.get("fleetId") != fleet_id:
        return {"statusCode": 403, "body": _403}
    if (
        stored.get("reason") == REASON_FAULT
        and sorted(stored.get("faultCodes") or []) == codes
        and stored.get("findingId") == finding_id
    ):
        return {"statusCode": 200, "body": json.dumps(stored, default=str)}
    return {"statusCode": 409, "body": '{"error": "grounding already recorded with different body"}'}


def open_groundings_for_vehicle(
    table_fn: Any, groundings_table: str, vehicle_id: str
) -> list[dict[str, Any]]:
    """Query pk=vehicleId all pages; return rows without returnedAt (open)."""
    from boto3.dynamodb.conditions import Key  # noqa: PLC0415

    gtable = table_fn(groundings_table)
    kwargs: dict[str, Any] = {
        "KeyConditionExpression": Key("vehicleId").eq(vehicle_id),
    }
    items: list[dict] = []
    while True:
        r = gtable.query(**kwargs)
        items.extend(r.get("Items") or [])
        lk = r.get("LastEvaluatedKey") or None
        if not lk:
            break
        kwargs["ExclusiveStartKey"] = lk
    return [row for row in items if not row.get("returnedAt")]


def open_groundings_for_fleet(
    table_fn: Any, groundings_table: str, fleet_id: str
) -> list[dict[str, Any]]:
    """Sparse GSI query on open-groundings-index (pk=openFleetId), all pages."""
    from boto3.dynamodb.conditions import Key  # noqa: PLC0415

    gtable = table_fn(groundings_table)
    kwargs: dict[str, Any] = {
        "IndexName": OPEN_INDEX,
        "KeyConditionExpression": Key("openFleetId").eq(fleet_id),
    }
    items: list[dict] = []
    while True:
        r = gtable.query(**kwargs)
        items.extend(r.get("Items") or [])
        lk = r.get("LastEvaluatedKey") or None
        if not lk:
            break
        kwargs["ExclusiveStartKey"] = lk
    return items


def return_to_service(
    table_fn: Any,
    groundings_table: str,
    vehicle_id: str,
    vin: str,
    fleet_id: str,
    returner_sub: str,
    recall_cache: "dict | None",
    blocking_fn: Any,
    clock_fn: "Any | None" = None,
    fault_check_fn: "Any | None" = None,
    returner_kind: str = "operator",
    return_evidence: "Any | None" = None,
    rows_ok_fn: "Any | None" = None,
) -> dict[str, Any]:
    """G6-9: close open groundings or return 409 with reason.

    Stage D (spec D9, group7-notes G7-D8): after Stage C's checks, when an open row is a
    fault grounding, ``fault_check_fn(codes)`` must return ``(None, [])``; otherwise its
    ``(reason, codes)`` is the 409. With no ``fault_check_fn`` a fault grounding refuses
    (``health_cache_unavailable``), so the default fails closed.

    ``rows_ok_fn`` (optional): called on every open row the base-table query returns, before
    any recall check or write.  If any row fails (returns falsy), the call returns
    409 ``not_fi_fault`` without touching the table.  The stand-in passes
    ``sim_operator._rows_ok_for_fleet(fleet_id)`` (an FI grounding row, fault or recall,
    under the run's fleet) so it cannot close a row it never checked in the fleet GSI.
    The HTTP route passes nothing (``None``) so its answers are unchanged.
    """
    import json  # noqa: PLC0415
    from boto3.dynamodb.conditions import Attr  # noqa: PLC0415

    _now = clock_fn if clock_fn is not None else _utcnow

    open_rows = open_groundings_for_vehicle(table_fn, groundings_table, vehicle_id)
    if not open_rows:
        return {"statusCode": 409, "body": json.dumps({
            "reason": "not_grounded",
            "message": "No open grounding found for this vehicle.",
            "campaign_ids": [],
        })}

    # Refusal-only predicate: checked on the rows the base table returned, before any
    # recall check or write.  The stand-in passes an FI-fault-row-under-this-fleet predicate so
    # it cannot close a row it never saw in the fleet GSI (a campaign row, or a row on another
    # fleet's partition). The HTTP route passes None so its answers are unchanged.
    if rows_ok_fn is not None and not all(rows_ok_fn(r) for r in open_rows):
        return {"statusCode": 409, "body": json.dumps({
            "reason": "not_fi_fault",
            "message": "One or more open groundings are not FI groundings.",
            "campaign_ids": [],
        })}

    blocking = blocking_fn(vin, recall_cache)
    if blocking is None:
        return {"statusCode": 409, "body": json.dumps({
            "reason": "recall_status_unavailable",
            "message": "Recall status could not be determined; return to service refused.",
            "campaign_ids": [],
        })}
    if blocking:
        return {
            "statusCode": 409,
            "body": json.dumps({
                "reason": "open_safety_recall",
                "message": "Vehicle has open safety recall(s) that prevent return to service.",
                "campaign_ids": blocking,
            }),
        }

    fault_rows = [row for row in open_rows if row.get("reason") == REASON_FAULT]
    fault_codes = sorted({
        c for row in fault_rows for c in (row.get("faultCodes") or []) if isinstance(c, str)
    })
    if fault_rows:
        # A fault row counts only when its codes validate as create_fault_grounding writes them
        # (G7F1.2); a corrupt or hand-written row, or rows that yield no codes, fail closed here
        # rather than relying on fault_check_fn to refuse an empty list.
        malformed = any(validate_fault_codes(row.get("faultCodes")) is None for row in fault_rows)
        if fault_check_fn is None or malformed or not fault_codes:
            reason, unrepaired = "health_cache_unavailable", fault_codes
        else:
            reason, unrepaired = fault_check_fn(fault_codes)
        if reason == "fault_not_repaired":
            return {"statusCode": 409, "body": json.dumps({
                "reason": reason,
                "message": f"No repair is recorded for {', '.join(unrepaired)} yet.",
                "fault_codes": unrepaired,
                "campaign_ids": [],
            })}
        if reason is not None:
            return {"statusCode": 409, "body": json.dumps({
                "reason": "health_cache_unavailable",
                "message": "Vehicle health data is currently unavailable. Try again shortly.",
                "fault_codes": fault_codes,
                "campaign_ids": [],
            })}

    returned_at = _now()
    _evidence_value = None
    if return_evidence is not None:
        _evidence_value = return_evidence(fault_codes) if callable(return_evidence) else return_evidence
    gtable = table_fn(groundings_table)
    from botocore.exceptions import ClientError  # noqa: PLC0415
    for row in open_rows:
        try:
            _set_parts = "returnedAt = :at, returnedBySub = :sub, returnedByKind = :kind"
            _attr_vals: dict = {":at": returned_at, ":sub": returner_sub, ":kind": returner_kind}
            if _evidence_value is not None:
                _set_parts += ", returnEvidence = :evid"
                _attr_vals[":evid"] = _evidence_value
            gtable.update_item(
                Key={"vehicleId": row["vehicleId"], "actionId": row["actionId"]},
                UpdateExpression=f"SET {_set_parts} REMOVE openFleetId",
                ConditionExpression=Attr("actionId").exists() & Attr("returnedAt").not_exists(),
                ExpressionAttributeValues=_attr_vals,
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            reread = gtable.get_item(Key={"vehicleId": row["vehicleId"],
                                          "actionId": row["actionId"]})
            rr = reread.get("Item")
            if rr and rr.get("returnedAt"):
                continue  # row closed concurrently — idempotent
            raise
    return {"statusCode": 200, "body": json.dumps({"returnedAt": returned_at})}


# --------------------------------------------------------------------------- #
# Operator override (AVX spec 2026-11-02-fi-ground-book-return D8, Group 9)
# --------------------------------------------------------------------------- #
OVERRIDE_KIND = "operator_override"
OVERRIDE_REASON_MIN = 10
OVERRIDE_REASON_MAX = 500
HISTORY_LIMIT = 20
# Any C0/C1 control character except a newline (a textarea's line break), and the zero-width and
# bidi-control characters that can reorder or hide text in the history row (security review g9 c1 S1).
_OVERRIDE_CONTROL_RE = re.compile(r"[\x00-\x09\x0b-\x1f\x7f-\x9f\u200b-\u200f\u202a-\u202e\u2066-\u2069\ufeff]")


def validate_override_reason(raw: Any) -> "str | None":
    """The stripped reason, or None: a string of 10-500 characters, no control characters but ``\\n``."""
    if not isinstance(raw, str):
        return None
    reason = raw.strip()
    if not OVERRIDE_REASON_MIN <= len(reason) <= OVERRIDE_REASON_MAX:
        return None
    if _OVERRIDE_CONTROL_RE.search(reason):
        return None
    return reason


def _nonblank(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def is_fi_fault_row(row: dict[str, Any], fleet_id: str) -> bool:
    """True only for an FI fault grounding under ``fleet_id``: the only rows the override closes.

    A recall (campaign) row, a row whose codes don't validate, a row missing its Finding,
    Action or approver, or a row under another fleet is never closed by the override.
    """
    return (
        row.get("reason") == REASON_FAULT
        and validate_fault_codes(row.get("faultCodes")) is not None
        and _nonblank(row.get("findingId"))
        and _nonblank(row.get("actionId"))
        and _nonblank(row.get("approverSub"))
        and row.get("fleetId") == fleet_id
    )


def override_return_to_service(
    table_fn: Any,
    groundings_table: str,
    vehicle_id: str,
    vin: str,
    fleet_id: str,
    returner_sub: str,
    reason: str,
    recall_cache: "dict | None",
    blocking_fn: Any,
    health_check_fn: Any,
    clock_fn: "Any | None" = None,
) -> dict[str, Any]:
    """Close the vehicle's open FI fault groundings without a repair record (spec D8).

    Refusals (409, no write), in order: ``not_grounded``, ``no_fault_grounding``,
    ``recall_status_unavailable``, ``open_safety_recall``, then ``health_check_fn()``'s
    ``health_cache_unavailable`` or ``current_stop_driving_fault``. ``health_check_fn`` returns
    ``(reason | None, codes, evidence)``; it is called once, after the recall check.

    ``returner_sub`` must come from the verified claims; this function never reads a body.
    Only rows passing ``is_fi_fault_row`` are updated, and the update's condition also requires
    ``reason = "fault"``, so a recall row is refused by the table even if a filter regresses.
    """
    import json  # noqa: PLC0415
    from boto3.dynamodb.conditions import Attr  # noqa: PLC0415
    from botocore.exceptions import ClientError  # noqa: PLC0415

    _now = clock_fn if clock_fn is not None else _utcnow

    def _refuse(reason_code: str, message: str, **extra: Any) -> dict[str, Any]:
        return {"statusCode": 409, "body": json.dumps(
            {"reason": reason_code, "message": message, **extra}, default=str)}

    open_rows = open_groundings_for_vehicle(table_fn, groundings_table, vehicle_id)
    if not open_rows:
        return _refuse("not_grounded", "No open grounding found for this vehicle.", campaign_ids=[])
    closable = [row for row in open_rows if is_fi_fault_row(row, fleet_id)]
    if not closable:
        return _refuse(
            "no_fault_grounding",
            "This vehicle has no open fault grounding. The override never ends a recall grounding.",
            campaign_ids=[],
        )

    blocking = blocking_fn(vin, recall_cache)
    if blocking is None:
        return _refuse("recall_status_unavailable",
                       "Recall status could not be determined; return to service refused.",
                       campaign_ids=[])
    if blocking:
        return _refuse("open_safety_recall",
                       "Vehicle has open safety recall(s) that prevent return to service.",
                       campaign_ids=blocking)

    codes = sorted({c for row in closable for c in row["faultCodes"]})
    health_reason, health_codes, evidence = health_check_fn(codes)
    # D9c: fault_feed_not_live — its own 409 naming the date (or noting it's absent).
    if health_reason == "fault_feed_not_live":
        if health_codes:
            msg = (f"No new fault has reached the health data since {health_codes[0]}, so "
                   "the override can't rely on this vehicle having no current stop-driving "
                   "fault. Try again once the fault feed is current.")
        else:
            msg = ("The health data doesn't show when the fault feed last reported, so the "
                   "override can't rely on it. Try again after the next health refresh.")
        return _refuse("fault_feed_not_live", msg, fault_codes=codes, campaign_ids=[])
    if health_reason == "current_stop_driving_fault":
        return _refuse(
            health_reason,
            f"This vehicle has a current stop-driving fault ({', '.join(health_codes)}), "
            "so it can't be returned to service without a repair.",
            fault_codes=list(health_codes), campaign_ids=[],
        )
    if health_reason is not None or not isinstance(evidence, dict):
        return _refuse("health_cache_unavailable",
                       "Vehicle health data is currently unavailable. Try again shortly.",
                       fault_codes=codes, campaign_ids=[])

    returned_at = _now()
    gtable = table_fn(groundings_table)
    returned: list[str] = []
    for row in closable:
        key = {"vehicleId": row["vehicleId"], "actionId": row["actionId"]}
        try:
            gtable.update_item(
                Key=key,
                UpdateExpression=(
                    "SET returnedAt = :at, returnedBySub = :sub, returnedByKind = :kind, "
                    "overrideReason = :ovr, returnEvidence = :evid REMOVE openFleetId"
                ),
                ConditionExpression=(
                    Attr("actionId").exists() & Attr("returnedAt").not_exists()
                    & Attr("reason").eq(REASON_FAULT) & Attr("openFleetId").eq(fleet_id)
                ),
                ExpressionAttributeValues={
                    ":at": returned_at, ":sub": returner_sub, ":kind": OVERRIDE_KIND,
                    ":ovr": reason, ":evid": evidence,
                },
            )
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            reread = gtable.get_item(Key=key, ConsistentRead=True).get("Item")
            if reread and reread.get("returnedAt"):
                continue  # closed concurrently: idempotent, not ours to report
            raise
        returned.append(str(row["actionId"]))
    closable_ids = {str(row["actionId"]) for row in closable}
    still_grounded = any(str(r.get("actionId")) not in closable_ids for r in open_rows)
    return {"statusCode": 200, "body": json.dumps({
        "returnedAt": returned_at,
        "returnedActionIds": returned,
        "stillGrounded": still_grounded,
        "faultCodes": codes,
    })}


def returned_groundings_for_vehicle(
    table_fn: Any, groundings_table: str, vehicle_id: str, limit: int = HISTORY_LIMIT,
) -> list[dict[str, Any]]:
    """The vehicle's returned groundings, newest return first, at most ``limit`` (spec D8).

    Public fields only: no approver or returner sub, no evidence.
    """
    from boto3.dynamodb.conditions import Key  # noqa: PLC0415

    gtable = table_fn(groundings_table)
    kwargs: dict[str, Any] = {"KeyConditionExpression": Key("vehicleId").eq(vehicle_id)}
    items: list[dict] = []
    while True:
        r = gtable.query(**kwargs)
        items.extend(r.get("Items") or [])
        lk = r.get("LastEvaluatedKey") or None
        if not lk:
            break
        kwargs["ExclusiveStartKey"] = lk
    returned = [row for row in items if row.get("returnedAt")]
    returned.sort(key=lambda row: str(row.get("returnedAt")), reverse=True)
    out: list[dict[str, Any]] = []
    for row in returned[:limit]:
        is_fault = row.get("reason") == REASON_FAULT
        kind = row.get("returnedByKind")
        entry: dict[str, Any] = {
            "action_id": row.get("actionId"),
            "reason": "fault" if is_fault else "recall",
            "fault_codes": list(row.get("faultCodes") or []) if is_fault else [],
            "campaign_id": None if is_fault else row.get("campaignId"),
            "grounded_at": row.get("groundedAt"),
            "returned_at": row.get("returnedAt"),
            "returned_by_kind": kind if isinstance(kind, str) else None,
            "grounded_by_kind": row["groundedByKind"] if isinstance(row.get("groundedByKind"), str) else None,
        }
        if kind == OVERRIDE_KIND and isinstance(row.get("overrideReason"), str):
            entry["override_reason"] = row["overrideReason"]
        # D9b: bookings public shape (no subs, no ids)
        ob = row.get("overrideBookings")
        if kind == OVERRIDE_KIND and isinstance(ob, dict):
            cancelled_list = ob.get("cancelled") or []
            kept_list = ob.get("kept") or []
            entry["bookings"] = {
                "status": ob.get("status"),
                "cancelled": len(cancelled_list),
                "kept": [
                    {"status": k.get("status"), "kept_because": k.get("kept_because")}
                    for k in kept_list
                    if isinstance(k, dict)
                ],
            }
        out.append(entry)
    return out


def returned_override_rows_without_done(
    table_fn: Any,
    groundings_table: str,
    vehicle_id: str,
    fleet_id: str,
) -> list[dict[str, Any]]:
    """Returned override rows whose booking cancellation is not yet done (spec D9b).

    Filters for: returnedAt present, returnedByKind = OVERRIDE_KIND,
    fleetId = fleet_id, and overrideBookings absent or status != 'done'.
    ``partial`` and ``failed`` rows both qualify (the retry re-calls for both).
    """
    from boto3.dynamodb.conditions import Key  # noqa: PLC0415

    gtable = table_fn(groundings_table)
    kwargs: dict[str, Any] = {"KeyConditionExpression": Key("vehicleId").eq(vehicle_id)}
    items: list[dict] = []
    while True:
        r = gtable.query(**kwargs)
        items.extend(r.get("Items") or [])
        lk = r.get("LastEvaluatedKey") or None
        if not lk:
            break
        kwargs["ExclusiveStartKey"] = lk
    return [
        row for row in items
        if row.get("returnedAt")
        and row.get("returnedByKind") == OVERRIDE_KIND
        and str(row.get("fleetId", "")) == fleet_id
        and (
            not isinstance(row.get("overrideBookings"), dict)
            or row["overrideBookings"].get("status") != "done"
        )
    ]
