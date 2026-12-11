"""pm_plans — preventive-maintenance plan routes over ``cms-{stage}-storage-pm-plans`` (spec D6).

Route contract: ``docs/fleet-health-api.md`` § 2.2–2.5. Design: AVX spec
`2026-10-05-fi-fleet-health-stage-d` ``group7-notes.md`` G7-D4 (storage shape) and G7-D5 (writes).

The table (pk ``fleetId``, sk ``planId``) streams to ADP's cms_ingest, whose whitelist reads
exactly these attributes: ``fleetId``, ``planId``, ``taskCode``, ``basis``, ``interval``,
``appliesTo`` (fleet-wide plans), ``vehicleId`` (single-vehicle plans), ``completions``,
``createdBySub``, ``updatedAt``, ``startDate``. No other attribute is written. The API keeps
the route doc's names (``intervalValue``, ``appliesTo.vehicleId``); this module maps both ways.

Writes: ``fleet-operator`` of the plan's fleet or ``platform-admin`` (``_auth``'s write rule).
The writer's ``sub`` comes from the token, never the body. Reads Query the fleet's partition;
nothing here Scans. A vehicle named by a plan or a completion is resolved through the CMS
registry by the caller-supplied ``resolve_vehicle`` and must belong to the plan's fleet.
"""
from __future__ import annotations

import datetime
import json
import re
import uuid
from decimal import Decimal
from typing import Any, Callable

try:  # repo-root import (tests); flat import inside the Lambda asset
    from services.fleet_intelligence import _auth
except ModuleNotFoundError:  # pragma: no cover - Lambda runtime path
    import _auth  # type: ignore

TASK_CODES = (
    "TIRE_ROTATION", "BRAKE_INSPECTION", "SCHEDULED_MAINTENANCE",
    "HV_BATTERY_CHECK", "CABIN_FILTER", "OIL_CHANGE",
)
BASES = ("calendar", "mileage")
POWERTRAINS = ("ev", "hybrid", "ice")
MAX_INTERVAL = 1_000_000
MAX_COMPLETIONS = 500
_ID_RE = re.compile(r"^[!-~]{1,128}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9 ._-]{1,64}$")
_SCOPE_KEYS = ("powertrains", "models", "modelYearMin", "modelYearMax")
_APPLIES_KEYS = _SCOPE_KEYS + ("vehicleId",)
_UPDATABLE = ("intervalValue", "appliesTo", "startDate")
_FORBIDDEN = "Not authorized for the requested fleet scope"
_CORS = {"Content-Type": "application/json", "Access-Control-Allow-Origin": "*"}

ResolveVehicle = Callable[[str], "dict[str, Any] | None"]


def _utcnow() -> datetime.datetime:
    """Current UTC time. Tests patch this symbol."""
    return datetime.datetime.now(datetime.timezone.utc)


def _plain(v: Any) -> Any:
    if isinstance(v, Decimal):
        return int(v) if v == v.to_integral_value() else float(v)
    if isinstance(v, dict):
        return {k: _plain(x) for k, x in v.items()}
    if isinstance(v, (list, tuple)):
        return [_plain(x) for x in v]
    return v


def _resp(status: int, body: dict) -> dict:
    return {"statusCode": status, "headers": dict(_CORS), "body": json.dumps(_plain(body), default=str)}


def _err(status: int, message: str) -> dict:
    return _resp(status, {"error": message})


def _may_write(claims: Any, fleet_id: str | None) -> bool:
    allowed, _ = _auth.authorize_fleet_write(claims if isinstance(claims, dict) else {}, fleet_id)
    return bool(allowed)


def _sub(claims: Any) -> str | None:
    sub = claims.get("sub") if isinstance(claims, dict) else None
    return sub.strip() if isinstance(sub, str) and sub.strip() else None


def _str_id(value: Any) -> str | None:
    return value.strip() if isinstance(value, str) and _ID_RE.match(value.strip()) else None


def _date_ok(value: Any) -> datetime.date | None:
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        return None


def _int_ok(value: Any) -> int | None:
    if isinstance(value, bool) or not isinstance(value, int):
        return None
    return value



# --------------------------------------------------------------------------- #
# Shape: API <-> DynamoDB
# --------------------------------------------------------------------------- #
def _validate_applies_to(raw: Any) -> tuple[dict | None, str | None, str | None]:
    """``(scope map, None, None)`` for a fleet-wide plan, ``(None, vehicleId, None)`` for a
    single-vehicle plan, or ``(None, None, error)``."""
    if not isinstance(raw, dict):
        return None, None, "appliesTo must be an object"
    if set(raw) - set(_APPLIES_KEYS):
        return None, None, "appliesTo has an unknown field"
    has_scope = any(raw.get(k) is not None for k in _SCOPE_KEYS)
    if raw.get("vehicleId") is not None:
        if has_scope:
            return None, None, "appliesTo.vehicleId can't be combined with scope fields"
        vid = _str_id(raw.get("vehicleId"))
        if vid is None:
            return None, None, "appliesTo.vehicleId is invalid"
        return None, vid, None
    if not has_scope:
        return None, None, "appliesTo needs a vehicleId or at least one scope field"
    scope: dict[str, Any] = {k: None for k in _SCOPE_KEYS}
    pts = raw.get("powertrains")
    if pts is not None:
        if (not isinstance(pts, list) or not pts or len(set(pts)) != len(pts)
                or any(p not in POWERTRAINS for p in pts)):
            return None, None, "appliesTo.powertrains must be a non-empty subset of ev, hybrid, ice"
        scope["powertrains"] = sorted(pts)
    models = raw.get("models")
    if models is not None:
        if (not isinstance(models, list) or not 1 <= len(models) <= 20
                or any(not isinstance(m, str) or not _MODEL_RE.match(m) for m in models)):
            return None, None, "appliesTo.models must be a list of 1-20 model names"
        scope["models"] = sorted(set(models))
    for key in ("modelYearMin", "modelYearMax"):
        val = raw.get(key)
        if val is not None:
            year = _int_ok(val)
            if year is None or not 1990 <= year <= 2100:
                return None, None, f"appliesTo.{key} must be a year"
            scope[key] = year
    if (scope["modelYearMin"] is not None and scope["modelYearMax"] is not None
            and scope["modelYearMin"] > scope["modelYearMax"]):
        return None, None, "appliesTo.modelYearMin is after modelYearMax"
    return scope, None, None


def _scope_key(scope: dict | None, vehicle_id: str | None) -> str:
    return json.dumps({"vehicleId": vehicle_id} if vehicle_id else {"scope": scope}, sort_keys=True)


def _item_scope(item: dict) -> tuple[dict | None, str | None]:
    vid = item.get("vehicleId")
    if isinstance(vid, str) and vid:
        return None, vid
    applies = _plain(item.get("appliesTo")) if isinstance(item.get("appliesTo"), dict) else {}
    return {k: applies.get(k) for k in _SCOPE_KEYS}, None


def from_item(item: dict) -> dict:
    """A stored plan in the route doc's shape (§ 2.2)."""
    scope, vid = _item_scope(item)
    applies = {k: None for k in _SCOPE_KEYS} if vid else dict(scope or {})
    applies["vehicleId"] = vid
    completions = []
    for c in _plain(item.get("completions") or []):
        if isinstance(c, dict):
            completions.append({
                "vehicleId": c.get("vehicleId"),
                "completedDate": c.get("completedOn"),
                "completedBySub": c.get("operatorSub"),
                "source": c.get("source"),
            })
    return {
        "planId": item.get("planId"),
        "fleetId": item.get("fleetId"),
        "taskCode": item.get("taskCode"),
        "basis": item.get("basis"),
        "intervalValue": _plain(item.get("interval")),
        "appliesTo": applies,
        "startDate": item.get("startDate"),
        "completions": completions,
        "createdBySub": item.get("createdBySub"),
        "updatedAt": item.get("updatedAt"),
    }


def _query_fleet(ddb_table: Any, fleet_id: str) -> list[dict]:
    """Every plan of one fleet (its partition), all pages."""
    from boto3.dynamodb.conditions import Key  # noqa: PLC0415

    kwargs: dict[str, Any] = {"KeyConditionExpression": Key("fleetId").eq(fleet_id)}
    items: list[dict] = []
    for _ in range(100):
        resp = ddb_table.query(**kwargs)
        items.extend(i for i in resp.get("Items", []) if isinstance(i, dict))
        last = resp.get("LastEvaluatedKey")
        if not last:
            return items
        kwargs["ExclusiveStartKey"] = last
    raise RuntimeError("pm plans read exceeded its page cap")


def _duplicate(plans: list[dict], task_code: str, key: str, except_plan: str | None = None) -> bool:
    for p in plans:
        if p.get("planId") == except_plan or p.get("taskCode") != task_code:
            continue
        scope, vid = _item_scope(p)
        if _scope_key(scope, vid) == key:
            return True
    return False


def _vehicle_in_fleet(resolve_vehicle: ResolveVehicle, vehicle_id: str, fleet_id: str) -> dict | None:
    row = resolve_vehicle(vehicle_id)
    if not isinstance(row, dict) or row.get("fleetId") != fleet_id or not row.get("vin"):
        return None
    return row



# --------------------------------------------------------------------------- #
# Routes
# --------------------------------------------------------------------------- #
def create_plan(claims: Any, body: Any, ddb_table: Any, *, resolve_vehicle: ResolveVehicle) -> dict:
    """POST /pm/plans (§ 2.3): 201, 400, 403 or 409."""
    from boto3.dynamodb.conditions import Attr  # noqa: PLC0415
    from botocore.exceptions import ClientError  # noqa: PLC0415

    if not isinstance(body, dict):
        return _err(400, "Request body must be a JSON object")
    fleet_id = _str_id(body.get("fleetId"))
    if fleet_id is None:
        return _err(400, "fleetId is required")
    if not _may_write(claims, fleet_id):
        return _err(403, _FORBIDDEN)
    sub = _sub(claims)
    if sub is None:
        return _err(403, _FORBIDDEN)
    task_code, basis = body.get("taskCode"), body.get("basis")
    if task_code not in TASK_CODES:
        return _err(400, "taskCode is not a PM task")
    if basis not in BASES:
        return _err(400, "basis must be calendar or mileage")
    interval = _int_ok(body.get("intervalValue"))
    if interval is None or not 1 <= interval <= MAX_INTERVAL:
        return _err(400, "intervalValue must be a positive integer")
    scope, vehicle_id, error = _validate_applies_to(body.get("appliesTo"))
    if error:
        return _err(400, error)
    today = _utcnow().date()
    start = today if body.get("startDate") is None else _date_ok(body.get("startDate"))
    if start is None or (start - today).days > 366:
        return _err(400, "startDate must be YYYY-MM-DD and within a year")
    if vehicle_id is not None and _vehicle_in_fleet(resolve_vehicle, vehicle_id, fleet_id) is None:
        return _err(400, "vehicle is not in this plan's fleet")
    if _duplicate(_query_fleet(ddb_table, fleet_id), task_code, _scope_key(scope, vehicle_id)):
        return _err(409, "A plan for this task and scope already exists")
    item: dict[str, Any] = {
        "fleetId": fleet_id,
        "planId": f"plan-{uuid.uuid4()}",
        "taskCode": task_code,
        "basis": basis,
        "interval": interval,
        "completions": [],
        "createdBySub": sub,
        "updatedAt": _utcnow().isoformat(),
        "startDate": start.isoformat(),
    }
    if vehicle_id is not None:
        item["vehicleId"] = vehicle_id
    else:
        item["appliesTo"] = scope
    try:
        ddb_table.put_item(Item=item, ConditionExpression=Attr("planId").not_exists())
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return _err(409, "A plan for this task and scope already exists")
        raise
    return _resp(201, from_item(item))


def list_plans(claims: Any, fleet_id: str | None, ddb_table: Any, *, vehicle_id: str | None = None) -> dict:
    """GET /pm/plans (§ 2.2). ``fleetId`` is required for every caller. With ``vehicleId``:
    that vehicle's single-vehicle plans and every fleet-wide plan (whether a fleet-wide plan's
    scope covers the vehicle is ADP's view's call)."""
    if fleet_id is None:
        return _err(400, "fleetId is required")
    allowed, _ = _auth.authorize_fleet_scope(claims if isinstance(claims, dict) else {}, fleet_id)
    if not allowed:
        return _err(403, _FORBIDDEN)
    if vehicle_id is not None and _str_id(vehicle_id) is None:
        return _err(400, "vehicleId is invalid")
    plans = [from_item(i) for i in _query_fleet(ddb_table, fleet_id) if i.get("fleetId") == fleet_id]
    if vehicle_id is not None:
        plans = [p for p in plans if p["appliesTo"]["vehicleId"] in (None, vehicle_id)]
    plans.sort(key=lambda p: (str(p["taskCode"]), str(p["planId"])))
    return _resp(200, {"data": plans})



def update_plan(claims: Any, plan_id: Any, fleet_id: str | None, body: Any, ddb_table: Any, *,
                resolve_vehicle: ResolveVehicle) -> dict:
    """PUT /pm/plans/{planId}?fleetId= (§ 2.4): only ``intervalValue``, ``appliesTo`` and
    ``startDate`` change; ``taskCode`` and ``basis`` never do. 200, 400, 403, 404 or 409."""
    from boto3.dynamodb.conditions import Attr  # noqa: PLC0415
    from botocore.exceptions import ClientError  # noqa: PLC0415

    if not isinstance(body, dict):
        return _err(400, "Request body must be a JSON object")
    if fleet_id is None:
        return _err(400, "fleetId is required")
    if not _may_write(claims, fleet_id):
        return _err(403, _FORBIDDEN)
    if "taskCode" in body or "basis" in body:
        return _err(400, "taskCode and basis can't change; create a new plan")
    if set(body) - set(_UPDATABLE) - {"fleetId"} or ("fleetId" in body and body["fleetId"] != fleet_id):
        return _err(400, "Only intervalValue, appliesTo and startDate can change")
    if not any(k in body for k in _UPDATABLE):
        return _err(400, "Nothing to change")
    pid = _str_id(plan_id)
    if pid is None:
        return _err(404, "Plan not found")
    stored = ddb_table.get_item(Key={"fleetId": fleet_id, "planId": pid}).get("Item")
    if not isinstance(stored, dict) or stored.get("fleetId") != fleet_id:
        return _err(404, "Plan not found")
    sets = {"updatedAt": _utcnow().isoformat()}
    removes: list[str] = []
    if "intervalValue" in body:
        interval = _int_ok(body["intervalValue"])
        if interval is None or not 1 <= interval <= MAX_INTERVAL:
            return _err(400, "intervalValue must be a positive integer")
        sets["interval"] = interval
    if "startDate" in body:
        start = _date_ok(body["startDate"])
        if start is None or (start - _utcnow().date()).days > 366:
            return _err(400, "startDate must be YYYY-MM-DD and within a year")
        sets["startDate"] = start.isoformat()
    if "appliesTo" in body:
        scope, vehicle_id, error = _validate_applies_to(body["appliesTo"])
        if error:
            return _err(400, error)
        if vehicle_id is not None and _vehicle_in_fleet(resolve_vehicle, vehicle_id, fleet_id) is None:
            return _err(400, "vehicle is not in this plan's fleet")
        if _duplicate(_query_fleet(ddb_table, fleet_id), stored.get("taskCode"),
                      _scope_key(scope, vehicle_id), except_plan=pid):
            return _err(409, "A plan for this task and scope already exists")
        if vehicle_id is not None:
            sets["vehicleId"], removes = vehicle_id, ["appliesTo"]
        else:
            sets["appliesTo"], removes = scope, ["vehicleId"]
    names = {f"#k{i}": k for i, k in enumerate(list(sets) + removes)}
    by_name = {v: k for k, v in names.items()}
    expr = "SET " + ", ".join(f"{by_name[k]} = :v{i}" for i, k in enumerate(sets))
    if removes:
        expr += " REMOVE " + ", ".join(by_name[k] for k in removes)
    try:
        resp = ddb_table.update_item(
            Key={"fleetId": fleet_id, "planId": pid},
            UpdateExpression=expr,
            ConditionExpression=Attr("planId").exists() & Attr("fleetId").eq(fleet_id),
            ExpressionAttributeNames=names,
            ExpressionAttributeValues={f":v{i}": v for i, v in enumerate(sets.values())},
            ReturnValues="ALL_NEW",
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return _err(404, "Plan not found")
        raise
    return _resp(200, from_item(resp.get("Attributes") or {**stored, **sets}))


def record_completion(claims: Any, plan_id: Any, body: Any, ddb_table: Any, *,
                      resolve_vehicle: ResolveVehicle) -> dict:
    """POST /pm/plans/{planId}/complete (§ 2.5): append an operator completion. The ``sub``
    stored is the token's; a body ``completedBySub`` is ignored. 200, 400, 403, 404 or 409."""
    from boto3.dynamodb.conditions import Attr  # noqa: PLC0415
    from botocore.exceptions import ClientError  # noqa: PLC0415

    if not isinstance(body, dict):
        return _err(400, "Request body must be a JSON object")
    fleet_id = _str_id(body.get("fleetId"))
    if fleet_id is None:
        return _err(400, "fleetId is required")
    if not _may_write(claims, fleet_id):
        return _err(403, _FORBIDDEN)
    sub = _sub(claims)
    if sub is None:
        return _err(403, _FORBIDDEN)
    vehicle_id = _str_id(body.get("vehicleId"))
    if vehicle_id is None:
        return _err(400, "vehicleId is required")
    done = _date_ok(body.get("completedDate"))
    today = _utcnow().date()
    if done is None or done > today + datetime.timedelta(days=1) or done.year < 2000:
        return _err(400, "completedDate must be YYYY-MM-DD and not in the future")
    pid = _str_id(plan_id)
    if pid is None:
        return _err(404, "Plan not found")
    stored = ddb_table.get_item(Key={"fleetId": fleet_id, "planId": pid}).get("Item")
    if not isinstance(stored, dict) or stored.get("fleetId") != fleet_id:
        return _err(404, "Plan not found")
    _scope, plan_vehicle = _item_scope(stored)
    if plan_vehicle is not None and plan_vehicle != vehicle_id:
        return _err(400, "vehicle is not covered by this plan")
    row = _vehicle_in_fleet(resolve_vehicle, vehicle_id, fleet_id)
    if row is None:
        return _err(400, "vehicle is not in this plan's fleet")
    entry = {
        "vehicleId": vehicle_id,
        "vin": str(row["vin"]),
        "completedOn": done.isoformat(),
        "operatorSub": sub,
        "source": "operator",
        "recordedAt": _utcnow().isoformat(),
    }
    try:
        ddb_table.update_item(
            Key={"fleetId": fleet_id, "planId": pid},
            UpdateExpression=(
                "SET completions = list_append(if_not_exists(completions, :empty), :c), "
                "updatedAt = :now"
            ),
            ConditionExpression=(
                Attr("planId").exists() & Attr("fleetId").eq(fleet_id)
                & (Attr("completions").not_exists() | Attr("completions").size().lt(MAX_COMPLETIONS))
            ),
            ExpressionAttributeValues={":c": [entry], ":empty": [], ":now": entry["recordedAt"]},
        )
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
            return _err(409, "Plan changed or has too many completions; reload and try again")
        raise
    return _resp(200, {
        "planId": pid,
        "completion": {
            "vehicleId": vehicle_id,
            "completedDate": entry["completedOn"],
            "completedBySub": sub,
            "source": "operator",
        },
    })
