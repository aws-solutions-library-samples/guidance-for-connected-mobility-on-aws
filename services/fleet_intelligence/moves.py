"""Fleet-intelligence move route helpers — G7E-D5, D6.

Spec: 2026-10-06-fi-rebalancing-stage-e, group7-notes.md decisions G7E-D1, D5, D6.
Contract: docs/fi-rebalancing-api.md § POST /moves, GET /moves.

``create_move`` implements the D5 ordered checks and the conditional transaction.
``list_moves`` queries the fleet partition, drops seed records, joins the outcomes view.
"""
from __future__ import annotations

import datetime
import json
import logging
import math
import os
import re
from decimal import Decimal
from typing import Any

try:
    from services.fleet_intelligence import _auth, groundings as gnd, lifecycle_cache
    from services.fleet_intelligence.maker import _HEADERS as _CORS
except ModuleNotFoundError:  # pragma: no cover - Lambda path
    import _auth, groundings as gnd, lifecycle_cache  # type: ignore
    from maker import _HEADERS as _CORS  # type: ignore

_LOG = logging.getLogger(__name__)
if not _LOG.handlers:
    _LOG.setLevel(logging.INFO)

# EMF metric names / namespace shared by move-route guard.
_METRICS_NAMESPACE = "CMS/FleetIntelligence"
_METRIC_MOVE_FLEET_MISMATCH = "MoveFleetMismatch"

# ---------------------------------------------------------------------------
# Regex constants (D5 step 1)
# ---------------------------------------------------------------------------
_ACTION_ID_RE = re.compile(
    r"^AVX-ACT-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)
_VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
_MAX_VINS = 50

_MSG_403 = "Not authorized for the requested fleet scope"

# ---------------------------------------------------------------------------
# Tiny helpers
# ---------------------------------------------------------------------------

def _plain(v: Any) -> Any:
    """Convert Decimal → int/float for JSON serialisation."""
    if isinstance(v, Decimal):
        return int(v) if v % 1 == 0 else float(v)
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_plain(x) for x in v]
    return v


def _to_ddb_val(v: Any) -> Any:
    """Convert Python floats to Decimal, as the boto3 resource client needs (inverse of _plain
    for numbers). The client serializes the values itself (G8-F1)."""
    if isinstance(v, float):
        from decimal import Decimal as _D
        return _D(str(v))
    if isinstance(v, dict):
        return {k: _to_ddb_val(x) for k, x in v.items()}
    if isinstance(v, list):
        return [_to_ddb_val(x) for x in v]
    return v


def _resp(status: int, body: dict) -> dict:
    return {"statusCode": status, "headers": _CORS, "body": json.dumps(_plain(body), default=str)}


def _err(status: int, message: str) -> dict:
    return _resp(status, {"error": message})


# The move route's response fields (G7E-D5 step 10). A replay answers with the same
# fields plus "replayed", never the stored record, which also carries the approving
# operator's Cognito sub, the VINs, the Finding id and the cost figures.
_RESPONSE_FIELDS = ("moveId", "effectiveDate", "vehiclesRecommended", "vehiclesApproved", "decision")


def _move_response(record: dict, *, replayed: bool = False) -> dict:
    plain = _plain(record)
    body = {k: plain.get(k) for k in _RESPONSE_FIELDS}
    if replayed:
        body["replayed"] = True
    return _ok(200, body)


def _ok(status: int, body: dict) -> dict:
    return _resp(status, body)


def _next_utc_date(now: datetime.datetime) -> str:
    """ISO date of the next UTC day."""
    return (now.date() + datetime.timedelta(days=1)).isoformat()


# ---------------------------------------------------------------------------
# Post-commit fleet consistency guard (Decision 1c)
# ---------------------------------------------------------------------------

def _emit_move_fleet_mismatch(count: int) -> None:
    """Print one EMF record for post-commit fleet mismatches.  Never raises."""
    import time as _time  # noqa: PLC0415

    try:
        record = {
            "_aws": {
                "Timestamp": int(_time.time() * 1000),
                "CloudWatchMetrics": [{
                    "Namespace": _METRICS_NAMESPACE,
                    "Dimensions": [["Stage"]],
                    "Metrics": [{"Name": _METRIC_MOVE_FLEET_MISMATCH, "Unit": "Count"}],
                }],
            },
            "Stage": os.environ.get("ADP_STAGE") or "unknown",
            _METRIC_MOVE_FLEET_MISMATCH: count,
        }
        print(json.dumps(record, separators=(",", ":")), flush=True)
    except Exception as exc:  # noqa: BLE001
        _LOG.warning("move fleet mismatch metric not emitted: %s", type(exc).__name__)


def _guard_fleet_consistency(
    vins: list,
    vehicle_rows: dict,
    fleet_id: str,
    action_id: str,
    table_fn: Any,
    vehicles_tbl: str,
) -> None:
    """After a committed transaction, re-read each moved vehicle and verify fleetId.

    IAM cannot condition the vehicles Update on ``fleetId`` (G7E-D12), so a fleet
    reassignment that races the transaction may have succeeded silently.  This guard
    detects the drift post-hoc, logs once per affected vehicle (move id + vehicle id,
    no other fields) and emits one EMF record with ``MoveFleetMismatch`` = total count.
    Read errors are counted the same way, never raised.  The committed move stands and
    the caller returns 200 unchanged.
    """
    mismatch_count = 0
    for v in vins:
        vid = vehicle_rows[v]["vehicleId"]
        try:
            row = table_fn(vehicles_tbl).get_item(Key={"vehicleId": vid}, ConsistentRead=True).get("Item")
            if row is None or row.get("fleetId") != fleet_id:
                _LOG.error("MoveFleetMismatch move=%s vehicle=%s", action_id, vid)
                mismatch_count += 1
        except Exception:  # noqa: BLE001
            _LOG.error("MoveFleetMismatch move=%s vehicle=%s", action_id, vid)
            mismatch_count += 1
    if mismatch_count > 0:
        _emit_move_fleet_mismatch(mismatch_count)


def _vehicles_recommended(action: dict) -> int:
    """Distinct VINs in evidence entries with kind='rebalance.vehicle', else rec list len."""
    evidence = action.get("evidence") or []
    vins = {e["vin"] for e in evidence if e.get("kind") == "rebalance.vehicle" and e.get("vin")}
    if vins:
        return len(vins)
    return len((action.get("parameters") or {}).get("vehicle_vins") or [])


# ---------------------------------------------------------------------------
# create_move
# ---------------------------------------------------------------------------

def create_move(
    body: dict,
    claims: dict,
    *,
    table_fn: Any,
    tables: dict,
    now: datetime.datetime,
) -> dict:
    """POST /moves — D5 ordered checks + conditional transaction.

    ``tables`` must map: avx_actions, moves, vehicles, groundings, locations.
    """
    # ------------------------------------------------------------------
    # Step 1: body validation
    # ------------------------------------------------------------------
    if not isinstance(body, dict):
        return _err(400, "Request body is required.")
    action_id = body.get("actionId", "")
    if not isinstance(action_id, str) or not _ACTION_ID_RE.match(action_id):
        return _err(400, "actionId must match AVX-ACT-<uuid>.")
    raw_vins = body.get("vehicle_vins")
    if not isinstance(raw_vins, list) or not raw_vins:
        return _err(400, "vehicle_vins must be a non-empty list.")
    if len(raw_vins) > _MAX_VINS:
        return _err(400, f"vehicle_vins may contain at most {_MAX_VINS} VINs.")
    if len(set(raw_vins)) != len(raw_vins):
        return _err(400, "vehicle_vins must not contain duplicates.")
    if any(not isinstance(v, str) or not _VIN_RE.match(v) for v in raw_vins):
        return _err(400, "vehicle_vins must be 17-character VINs (A-HJ-NPR-Z0-9).")
    vins: list[str] = list(raw_vins)

    # ------------------------------------------------------------------
    # Step 2: write standing (group check; fleet check comes after Action read)
    # ------------------------------------------------------------------
    if not _auth.has_write_standing(claims):
        return _err(403, _MSG_403)

    # ------------------------------------------------------------------
    # Step 2b: sub must be present and a non-empty string (Decision 1a)
    # ------------------------------------------------------------------
    sub = claims.get("sub")
    if not isinstance(sub, str) or not sub.strip():
        return _err(403, _MSG_403)
    sub = sub.strip()

    # ------------------------------------------------------------------
    # Step 3: read the Action
    # ------------------------------------------------------------------
    act_row = table_fn(tables["avx_actions"]).get_item(
        Key={"action_id": action_id}, ConsistentRead=True
    ).get("Item")
    if not act_row:
        return _err(404, "Action not found.")
    if act_row.get("action_kind") != "move_vehicles":
        return _err(400, "Action is not a move_vehicles action.")
    act_decision = act_row.get("decision", "")
    if act_decision not in ("approved", "overridden"):
        return _err(409, "This move wasn't approved by an operator.")
    params = act_row.get("parameters") or {}
    fleet_id = params.get("fleet_id")
    from_loc = params.get("from_location_id")
    to_loc = params.get("to_location_id")
    rec_vins: list = params.get("vehicle_vins") or []
    forecast_week = params.get("forecast_week")
    transfer_cost = params.get("transfer_cost_usd")
    hours_gain = params.get("predicted_on_rent_hours_gain")
    turnaways = params.get("predicted_turnaways_avoided")
    if (
        not isinstance(fleet_id, str) or not fleet_id
        or not isinstance(from_loc, str) or not from_loc
        or not isinstance(to_loc, str) or not to_loc
        or not isinstance(rec_vins, list) or not rec_vins
        or any(v is None for v in [forecast_week, transfer_cost, hours_gain, turnaways])
    ):
        return _err(409, "The approved move is incomplete.")

    # ------------------------------------------------------------------
    # Step 4: Check 1 — fleet scope + VINs subset + registry
    # ------------------------------------------------------------------
    allowed, _ = _auth.authorize_fleet_write(claims, fleet_id)
    if not allowed:
        return _err(403, _MSG_403)
    rec_set = set(rec_vins)
    for v in vins:
        if v not in rec_set:
            return _err(400, f"vehicle_vins contains a VIN not in the recommendation: {v}")
    vehicles_tbl = tables["vehicles"]
    vehicle_rows: dict[str, dict] = {}
    for v in vins:
        row, err = gnd.resolve_vehicle({"vin": v}, table_fn, vehicles_tbl)
        if err:
            # W5: map any registry miss to 400 "Vehicle {v} is not in this fleet."
            # The generic 403 from groundings.resolve_vehicle (not-authorized shape)
            # causes AVX's executor to treat the error as a terminal client error.
            return _err(400, f"Vehicle {v} is not in this fleet.")
        if row.get("fleetId") != fleet_id:
            return _err(400, f"Vehicle {v} is not in this fleet.")
        vehicle_rows[v] = row

    final_decision = (
        "overridden"
        if act_decision == "overridden" or len(vins) < len(rec_vins)
        else "approved"
    )
    return _check_and_commit(
        table_fn=table_fn,
        tables=tables,
        action_id=action_id,
        act_row=act_row,
        fleet_id=fleet_id,
        from_loc=from_loc,
        to_loc=to_loc,
        vins=vins,
        rec_vins=rec_vins,
        vehicle_rows=vehicle_rows,
        figures=(forecast_week, transfer_cost, hours_gain, turnaways),
        decided={
            "decidedByKind": "operator",
            "approverSub": sub,
            "decision": final_decision,
        },
        now=now,
    )


def _check_and_commit(
    *,
    table_fn: Any,
    tables: dict,
    action_id: str,
    act_row: dict,
    fleet_id: str,
    from_loc: str,
    to_loc: str,
    vins: list,
    rec_vins: list,
    vehicle_rows: dict,
    figures: tuple,
    decided: dict,
    now: datetime.datetime,
) -> dict:
    """Replay, checks 2-4 and the conditional transaction, shared by both move routes.

    Runs after the caller is authorized and every VIN is resolved in the fleet
    (``vehicle_rows``). ``decided`` holds the record's ``decidedByKind``, ``decision`` and
    the approver (``approverSub`` for an operator, ``ruleId`` for a rule, G8-D4).
    """
    from botocore.exceptions import ClientError  # noqa: PLC0415

    forecast_week, transfer_cost, hours_gain, turnaways = figures
    vehicles_tbl = tables["vehicles"]

    # ------------------------------------------------------------------
    # Step 5: Replay — BEFORE checks 2-4 (D5 note on idempotency)
    # ------------------------------------------------------------------
    moves_tbl = table_fn(tables["moves"])
    replay = moves_tbl.get_item(
        Key={"fleetId": fleet_id, "moveId": action_id}, ConsistentRead=True
    ).get("Item")
    if replay is not None:
        return _move_response(replay, replayed=True)

    # ------------------------------------------------------------------
    # Step 6: Check 2 — open groundings (fail-closed on read error)
    # ------------------------------------------------------------------
    gt = tables["groundings"]
    for v in vins:
        vid = vehicle_rows[v]["vehicleId"]
        try:
            open_rows = gnd.open_groundings_for_vehicle(table_fn, gt, vid)
        except Exception:
            return _err(409, "Groundings couldn't be read, so the move was refused.")
        if open_rows:
            return _err(409, f"Vehicle {v} is grounded and can't be moved.")

    # ------------------------------------------------------------------
    # Step 7: Check 3 — still at origin
    # ------------------------------------------------------------------
    for v in vins:
        if vehicle_rows[v].get("locationId") != from_loc:
            return _err(409, f"Vehicle {v} is no longer at {from_loc}.")

    # ------------------------------------------------------------------
    # Step 8: Check 4 — destination capacity
    # ------------------------------------------------------------------
    loc_resp = table_fn(tables["locations"]).get_item(
        Key={"fleetId": fleet_id, "locationId": to_loc}
    ).get("Item")
    if not loc_resp:
        return _err(409, f"Destination {to_loc} not found in this fleet.")
    parking = int(_plain(loc_resp.get("parkingSpaces", 0)))
    assigned = _count_at_location(table_fn, vehicles_tbl, fleet_id, to_loc)
    if assigned + len(vins) > parking:
        spare = max(0, parking - assigned)
        return _err(409, f"{to_loc} has room for {spare} more vehicles.")

    # ------------------------------------------------------------------
    # Step 9: Build move record + transaction
    # ------------------------------------------------------------------
    scale = len(vins) / len(rec_vins) if rec_vins else 1.0
    created_at = now.isoformat() if isinstance(now, datetime.datetime) else str(now)
    effective_date = _next_utc_date(
        now if isinstance(now, datetime.datetime) else datetime.datetime.now(datetime.timezone.utc)
    )
    move_record: dict[str, Any] = {
        "moveId": action_id,
        "fleetId": fleet_id,
        "fromLocationId": from_loc,
        "toLocationId": to_loc,
        "vins": vins,
        "vehiclesRecommended": _vehicles_recommended(act_row),
        "vehiclesApproved": len(vins),
        "effectiveDate": effective_date,
        "forecastWeek": forecast_week,
        "transferCostUsd": round(float(_plain(transfer_cost)) * scale, 2),
        "predictedOnRentHoursGain": round(float(_plain(hours_gain)) * scale, 2),
        "predictedTurnawaysAvoided": math.floor(float(_plain(turnaways)) * scale),
        "actionId": action_id,
        "findingId": act_row.get("finding_id", ""),
        "createdAt": created_at,
    }
    move_record.update(decided)

    # Plain Python values (Decimal for numbers), never TypeSerializer output: ``table_fn``
    # returns a boto3 resource Table, and its ``meta.client`` serializes every attribute
    # value itself, so typed input would be sent as maps (``{"M": {"S": {"S": ...}}}``) and
    # DynamoDB would refuse the key (AVX spec group8-notes, G8-F1).
    client_token = action_id[len("AVX-ACT-"):]  # uuid part, 36 chars

    txn_items: list[dict] = [
        {
            "Put": {
                "TableName": tables["moves"],
                "Item": _to_ddb_val(move_record),
                "ConditionExpression": "attribute_not_exists(moveId)",
            }
        }
    ]
    for v in vins:
        vid = vehicle_rows[v]["vehicleId"]
        txn_items.append({
            "Update": {
                "TableName": tables["vehicles"],
                "Key": {"vehicleId": vid},
                "UpdateExpression": "SET locationId = :to, locationAssignedAt = :now",
                "ConditionExpression": "locationId = :from",
                "ExpressionAttributeValues": {
                    ":to":    to_loc,
                    ":from":  from_loc,
                    ":now":   created_at,
                },
            }
        })

    ddb_client = table_fn(tables["moves"]).meta.client
    try:
        ddb_client.transact_write_items(
            TransactItems=txn_items, ClientRequestToken=client_token
        )
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code == "IdempotentParameterMismatchException":
            return _err(409, "Move idempotency conflict: same token, different parameters.")
        if code != "TransactionCanceledException":
            raise
        reasons = exc.response.get("CancellationReasons") or []
        put_reason = reasons[0] if reasons else {}
        upd_reasons = reasons[1:] if len(reasons) > 1 else []
        if put_reason.get("Code") == "ConditionalCheckFailed":
            # Replay: re-read and return the stored record
            stored = moves_tbl.get_item(
                Key={"fleetId": fleet_id, "moveId": action_id}
            ).get("Item")
            if stored:
                return _move_response(stored, replayed=True)
            return _err(503, "Move record lost between write and read-back.")
        if any(r.get("Code") == "ConditionalCheckFailed" for r in upd_reasons):
            return _err(409, "A vehicle moved while this move was checked; nothing was changed.")
        return _err(503, "Move transaction failed unexpectedly.")

    _guard_fleet_consistency(
        vins=vins,
        vehicle_rows=vehicle_rows,
        fleet_id=fleet_id,
        action_id=action_id,
        table_fn=table_fn,
        vehicles_tbl=vehicles_tbl,
    )
    return _move_response(move_record)


def _count_at_location(table_fn: Any, vehicles_tbl: str, fleet_id: str, location_id: str) -> int:
    """Paged Scan COUNT of vehicles at a destination."""
    from boto3.dynamodb.conditions import Attr  # noqa: PLC0415

    table = table_fn(vehicles_tbl)
    kw: dict = {
        "FilterExpression": Attr("fleetId").eq(fleet_id) & Attr("locationId").eq(location_id),
        "Select": "COUNT",
    }
    total = 0
    while True:
        r = table.scan(**kw)
        total += r.get("Count", 0)
        lk = r.get("LastEvaluatedKey")
        if not lk:
            break
        kw["ExclusiveStartKey"] = lk
    return total



# ---------------------------------------------------------------------------
# list_moves
# ---------------------------------------------------------------------------

_DEFAULT_LIMIT = 50
_MAX_LIMIT = 200
_SEED_KIND = "seed"
_PAGE_BUDGET = 20  # max DDB pages to read per request (~1 MB each)

# Outcome fields copied into the joined row (D11 outcomes-<scope> shape).
_OUTCOME_FIELDS = (
    "actualOnRentHoursGain",
    "actualTurnawaysAtDestination",
    "sourceActualTurnaways",
    "ratioHours",
    "method",
    "predictedOnRentHoursGain",
    "predictedTurnawaysAvoided",
)
_REVIEW_OFFSET_DAYS = 7


def list_moves(
    fleet_id: str,
    qs: dict,
    *,
    table_fn: Any,
    moves_table: str,
    outcomes_loader: Any,
) -> dict:
    """GET /moves — D6 query, seed filter, locationId/vin filter, sort, offset pagination.

    ``outcomes_loader()`` returns the outcomes view rows list or raises
    ``lifecycle_cache.ViewUnavailable``.

    Pagination: the whole fleet partition is read (up to _PAGE_BUDGET DDB pages),
    filtered and sorted in Python, then paginated with an integer offset encoded
    in the nextToken.  400 on a bad limit or nextToken.
    """
    import base64 as _b64  # noqa: PLC0415
    from boto3.dynamodb.conditions import Key  # noqa: PLC0415

    # ------------------------------------------------------------------
    # Parse and validate query params
    # ------------------------------------------------------------------
    vin_filter = (qs.get("vin") or "").strip() or None
    loc_filter = (qs.get("locationId") or "").strip() or None

    raw_limit = qs.get("limit")
    try:
        limit = int(raw_limit) if raw_limit is not None else _DEFAULT_LIMIT
        if not (1 <= limit <= _MAX_LIMIT):
            raise ValueError("out of range")
    except (TypeError, ValueError):
        return _err(400, f"limit must be an integer between 1 and {_MAX_LIMIT}.")

    raw_token = (qs.get("nextToken") or "").strip() or None
    offset = 0
    if raw_token:
        try:
            offset = int(_b64.b64decode(raw_token.encode()).decode())
            if offset < 0:
                raise ValueError("negative offset")
        except Exception:
            return _err(400, "nextToken is invalid.")

    # ------------------------------------------------------------------
    # Read the full fleet partition (all DDB pages, up to _PAGE_BUDGET)
    # ------------------------------------------------------------------
    table = table_fn(moves_table)
    kw: dict = {"KeyConditionExpression": Key("fleetId").eq(fleet_id)}
    all_rows: list[dict] = []
    for _ in range(_PAGE_BUDGET):
        r = table.query(**kw)
        all_rows.extend(r.get("Items") or [])
        lk = r.get("LastEvaluatedKey")
        if not lk:
            break
        kw["ExclusiveStartKey"] = lk

    # ------------------------------------------------------------------
    # Filter: seed, vin, locationId; sort newest-first
    # ------------------------------------------------------------------
    rows = [row for row in all_rows if _plain(row.get("decidedByKind")) != _SEED_KIND]

    if vin_filter:
        rows = [r for r in rows if vin_filter in (_plain(r.get("vins")) or [])]

    if loc_filter:
        rows = [
            r for r in rows
            if (
                _plain(r.get("fromLocationId")) == loc_filter
                or _plain(r.get("toLocationId")) == loc_filter
            )
        ]

    rows.sort(key=lambda r: _plain(r.get("createdAt")) or "", reverse=True)

    # ------------------------------------------------------------------
    # Offset-based pagination
    # ------------------------------------------------------------------
    page = rows[offset: offset + limit]
    next_offset = offset + limit
    response_token: str | None = None
    if next_offset < len(rows):
        response_token = _b64.b64encode(str(next_offset).encode()).decode()

    # ------------------------------------------------------------------
    # Load outcomes view (fail open: missing/stale → outcomesUnavailable)
    # ------------------------------------------------------------------
    outcomes_unavailable = False
    outcome_by_move: dict[str, dict] = {}
    try:
        outcome_rows = outcomes_loader()
        for o in (outcome_rows or []):
            mid = _plain(o.get("moveId")) or ""
            if mid:
                outcome_by_move[mid] = {
                    f: _plain(o.get(f)) for f in _OUTCOME_FIELDS
                }
    except lifecycle_cache.ViewUnavailable:
        outcomes_unavailable = True

    # Build response rows
    result_rows = []
    for row in page:
        plain = _plain(row)
        move_id = plain.get("moveId") or plain.get("actionId") or ""
        effective = plain.get("effectiveDate") or ""
        if outcomes_unavailable:
            plain["outcome"] = None
            plain["outcomesUnavailable"] = True
        elif move_id in outcome_by_move:
            plain["outcome"] = outcome_by_move[move_id]
        else:
            plain["outcome"] = None
            # reviewAvailableOn = effectiveDate + 7
            if effective:
                try:
                    rev_date = (
                        datetime.date.fromisoformat(effective)
                        + datetime.timedelta(days=_REVIEW_OFFSET_DAYS)
                    ).isoformat()
                    plain["reviewAvailableOn"] = rev_date
                except ValueError:
                    pass
        result_rows.append(plain)

    body: dict[str, Any] = {"fleetId": fleet_id, "rows": result_rows}
    if response_token:
        body["nextToken"] = response_token
    if outcomes_unavailable:
        body["outcomesUnavailable"] = True
    return _ok(200, body)


# ---------------------------------------------------------------------------
# create_internal_move — the rule path (U6; AVX spec group8-notes G8-D3..D5)
# ---------------------------------------------------------------------------

#: The internal route's resource on its own IAM-authorized REST API (G8-D1).
INTERNAL_MOVES_RESOURCE = "/api/v1/fleet-intelligence/internal/moves"

_AUTO_DECISION = "auto_approved"
_RULE_KIND = "rule"
_MOVE_KIND = "move_vehicles"
_ROLE_ARN_RE = re.compile(r"^arn:aws:iam::(\d{12}):role/([\w+=,.@-]{1,64})$")
_RULE_ID_RE = re.compile(r"^[^/\s]{1,128}$")

#: The bounds parameter's keys, exactly (AVX `deployment/config/avx-policy-defaults.json`,
#: `/vsa/{stage}/avx/fi-rebalancing/auto-approval-bounds`).
BOUNDS_KEYS = frozenset({"max_limit_usd", "max_vehicles_per_auto_move"})
#: Ceilings that turn a typo in the bounds parameter into a refusal, not a wider rule.
_BOUND_LIMIT_CEILING_USD = 100_000
_BOUND_VEHICLES_CEILING = _MAX_VINS


class BoundsUnavailable(RuntimeError):
    """The auto-approval bounds are absent, unreadable or malformed; refuse the move."""


def _finite_number(value: Any) -> "float | None":
    """A finite float from an int, float or Decimal (never a bool), else None."""
    if isinstance(value, bool) or not isinstance(value, (int, float, Decimal)):
        return None
    try:
        out = float(value)
    except OverflowError:  # an int beyond float range
        return None
    return out if math.isfinite(out) else None


def parse_auto_approval_bounds(value: Any) -> dict:
    """The validated bounds from a JSON string or dict, else :class:`BoundsUnavailable`.

    Exactly :data:`BOUNDS_KEYS`; ``max_limit_usd`` a number in (0, 100,000];
    ``max_vehicles_per_auto_move`` an integer from 1 to 50.
    """
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError as exc:
            raise BoundsUnavailable("bounds are not JSON") from exc
    if not isinstance(value, dict) or set(value) != BOUNDS_KEYS:
        raise BoundsUnavailable(f"bounds must be an object with exactly {sorted(BOUNDS_KEYS)}")
    limit = _finite_number(value["max_limit_usd"])
    if limit is None or not 0 < limit <= _BOUND_LIMIT_CEILING_USD:
        raise BoundsUnavailable("max_limit_usd must be a number in (0, 100000]")
    veh = value["max_vehicles_per_auto_move"]
    if isinstance(veh, bool) or not isinstance(veh, int) or not 1 <= veh <= _BOUND_VEHICLES_CEILING:
        raise BoundsUnavailable(
            f"max_vehicles_per_auto_move must be an integer from 1 to {_BOUND_VEHICLES_CEILING}"
        )
    return {"max_limit_usd": limit, "max_vehicles_per_auto_move": veh}


def load_auto_approval_bounds(ssm_client: Any, name: str) -> dict:
    """Read and validate the bounds parameter, or raise :class:`BoundsUnavailable`."""
    if not isinstance(name, str) or not name.startswith("/"):
        raise BoundsUnavailable("no bounds parameter is configured")
    try:
        raw = ssm_client.get_parameter(Name=name)["Parameter"]["Value"]
    except Exception as exc:  # noqa: BLE001 — any read failure refuses the move
        raise BoundsUnavailable(type(exc).__name__) from exc
    return parse_auto_approval_bounds(raw)


def is_internal_caller(event: Any, role_arn: Any) -> bool:
    """True only for an IAM-signed call from an STS session of exactly ``role_arn`` (G8-D3).

    API Gateway's resource policy already denies every other principal (G8-D2); this is the
    Lambda's own check. An event carrying Cognito claims is never the internal caller, and an
    unset or malformed ``role_arn`` admits nobody.
    """
    match = _ROLE_ARN_RE.fullmatch(role_arn) if isinstance(role_arn, str) else None
    if match is None or not isinstance(event, dict):
        return False
    ctx = event.get("requestContext")
    if not isinstance(ctx, dict):
        return False
    authorizer = ctx.get("authorizer")
    if isinstance(authorizer, dict) and authorizer.get("claims"):
        return False
    identity = ctx.get("identity")
    user_arn = identity.get("userArn") if isinstance(identity, dict) else None
    if not isinstance(user_arn, str):
        return False
    account, role_name = match.groups()
    prefix = f"arn:aws:sts::{account}:assumed-role/{role_name}/"
    session = user_arn[len(prefix):] if user_arn.startswith(prefix) else ""
    return bool(session) and "/" not in session


def create_internal_move(
    event: dict,
    body: Any,
    *,
    table_fn: Any,
    tables: dict,
    bounds_loader: Any,
    role_arn: str,
    now: datetime.datetime,
) -> dict:
    """POST /internal/moves — a rule-approved move, re-checked against AVX's tables (G8-D4).

    ``tables`` maps the five ``create_move`` tables plus ``approval_rules``.
    ``bounds_loader()`` returns :func:`parse_auto_approval_bounds` output or raises
    :class:`BoundsUnavailable`.
    """
    if not is_internal_caller(event, role_arn):
        return _err(403, _MSG_403)
    needed = ("avx_actions", "approval_rules", "moves", "vehicles", "groundings", "locations")
    if not all(isinstance(tables.get(k), str) and tables.get(k) for k in needed):
        return _err(503, "The internal move route is not configured.")

    # Body: the Action id, and optionally the VIN list (which must be the Action's own).
    if not isinstance(body, dict):
        return _err(400, "Request body is required.")
    action_id = body.get("actionId", "")
    if not isinstance(action_id, str) or not _ACTION_ID_RE.match(action_id):
        return _err(400, "actionId must match AVX-ACT-<uuid>.")

    # Re-check 1: the Action exists and is a move.
    act_row = table_fn(tables["avx_actions"]).get_item(
        Key={"action_id": action_id}, ConsistentRead=True
    ).get("Item")
    if not act_row:
        return _err(404, "Action not found.")
    if act_row.get("action_kind") != _MOVE_KIND:
        return _err(400, "Action is not a move_vehicles action.")

    # Re-check 2: a rule decided it.
    decided_by = act_row.get("decided_by")
    if (
        act_row.get("decision") != _AUTO_DECISION
        or not isinstance(decided_by, dict)
        or decided_by.get("kind") != _RULE_KIND
    ):
        return _err(409, "This move wasn't approved by a rule.")

    # Re-check 2a: the Action carries everything the move needs.
    params = act_row.get("parameters") or {}
    fleet_id = params.get("fleet_id")
    from_loc = params.get("from_location_id")
    to_loc = params.get("to_location_id")
    vins = params.get("vehicle_vins")
    forecast_week = params.get("forecast_week")
    transfer_cost = params.get("transfer_cost_usd")
    hours_gain = params.get("predicted_on_rent_hours_gain")
    turnaways = params.get("predicted_turnaways_avoided")
    if (
        not isinstance(fleet_id, str) or not fleet_id
        or not isinstance(from_loc, str) or not from_loc
        or not isinstance(to_loc, str) or not to_loc
        or not isinstance(vins, list) or not vins
        or any(not isinstance(v, str) or not _VIN_RE.match(v) for v in vins)
        or len(set(vins)) != len(vins)
        or any(v is None for v in [forecast_week, transfer_cost, hours_gain, turnaways])
    ):
        return _err(409, "The approved move is incomplete.")

    # Re-check 3: the decision's fleet is the move's fleet.
    if act_row.get("fleet_id") != fleet_id:
        return _err(409, "The rule's decision doesn't match the move's fleet.")

    # Re-check 4: decided_by.id names a rule of that fleet.
    did = decided_by.get("id")
    prefix = f"{fleet_id}/"
    rule_id = did[len(prefix):] if isinstance(did, str) and did.startswith(prefix) else ""
    if not _RULE_ID_RE.fullmatch(rule_id):
        return _err(409, "The rule named by this decision isn't in the move's fleet.")

    # A committed move answers its replay before the rule and bounds are read again: AVX
    # retries a call whose response was lost, and by then the rule may be disabled or the
    # bounds unreadable. The record exists only because every check passed when it was written;
    # answering it changes nothing (_check_and_commit repeats this read for the operator path).
    replay = table_fn(tables["moves"]).get_item(
        Key={"fleetId": fleet_id, "moveId": action_id}, ConsistentRead=True
    ).get("Item")
    if replay is not None:
        return _move_response(replay, replayed=True)

    # Re-check 5: the bounds read and parse.
    try:
        bounds = bounds_loader()
    except BoundsUnavailable:
        return _err(409, "Auto-approval bounds couldn't be read, so the move was refused.")

    # Re-check 6: the rule exists, is enabled, is a move rule, and covers the cost.
    rule = table_fn(tables["approval_rules"]).get_item(
        Key={"fleet_id": fleet_id, "rule_id": rule_id}, ConsistentRead=True
    ).get("Item")
    if not rule or rule.get("action_kind") != _MOVE_KIND or rule.get("enabled") is not True:
        return _err(409, "The rule that approved this move is missing or disabled.")
    limit = _finite_number(rule.get("limit"))
    cost = _finite_number(transfer_cost)
    if (
        limit is None or cost is None
        or not 0 <= limit <= bounds["max_limit_usd"]
        or not 0 <= cost <= limit
    ):
        return _err(409, "The move's transfer cost is over the rule's limit.")

    # Re-check 7: no more vehicles than a rule may move.
    if len(vins) > bounds["max_vehicles_per_auto_move"]:
        return _err(409, "The move names more vehicles than a rule may approve.")

    # Re-check 8: a body VIN list, if sent, is the Action's own.
    body_vins = body.get("vehicle_vins")
    if body_vins is not None and body_vins != vins:
        return _err(400, "vehicle_vins must equal the auto-approved move's list.")

    # Re-check 9: every VIN is in the fleet by the registry (never by the body).
    vehicle_rows: dict[str, dict] = {}
    for v in vins:
        row, err = gnd.resolve_vehicle({"vin": v}, table_fn, tables["vehicles"])
        if err or row.get("fleetId") != fleet_id:
            return _err(400, f"Vehicle {v} is not in this fleet.")
        vehicle_rows[v] = row

    # Replay, grounding (U7), origin, capacity and the transaction: the operator path's.
    return _check_and_commit(
        table_fn=table_fn,
        tables=tables,
        action_id=action_id,
        act_row=act_row,
        fleet_id=fleet_id,
        from_loc=from_loc,
        to_loc=to_loc,
        vins=list(vins),
        rec_vins=list(vins),
        vehicle_rows=vehicle_rows,
        figures=(forecast_week, transfer_cost, hours_gain, turnaways),
        decided={"decidedByKind": _RULE_KIND, "ruleId": rule_id, "decision": _AUTO_DECISION},
        now=now,
    )
