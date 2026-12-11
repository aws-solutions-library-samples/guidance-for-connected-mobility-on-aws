"""health_source — pure read functions over the precomputed fleet-health views.

Spec: AVX `.kiro/specs/2026-10-05-fi-fleet-health-stage-d/` D4 (fleet faults), D6 (PM
compliance), D7 (health findings), D9 (return to service after a fault grounding).
Route contract: `docs/fleet-health-api.md`. Design: that spec's `group7-notes.md` G7-D1..D8.

Every function takes an already-loaded view (``{computed_at, items, ...}``, written hourly by
the ``refresh-health-cache`` task in ``index.py``) and does no I/O. Each one checks fleet scope
itself (``_auth.authorize_fleet_scope``) as well as the route's ``_authorize_or_403``.

A view that is absent, unreadable, malformed or older than 26 hours is "unavailable": the
response says so with ``data: null`` and an ``unavailableReason``, never an empty list, so a
missing source can't read as "no faults". Fields are copied one by one from allowlists.
"""
from __future__ import annotations

import base64
import binascii
import datetime
import json
import re
from typing import Any, Iterable

try:  # repo-root import (tests); flat import inside the Lambda asset
    from services.fleet_intelligence import _auth
except ModuleNotFoundError:  # pragma: no cover - Lambda runtime path
    import _auth  # type: ignore

HEALTH_MAX_AGE_SECONDS = 26 * 3600
_MAX_FUTURE_SKEW_SECONDS = 5 * 60
PROVENANCE = "generated"

REASON_NOT_COMPUTED = "not_computed"
REASON_STALE = "stale"
REASON_READ_FAILED = "read_failed"
REASON_UNEXPECTED_SHAPE = "unexpected_shape"
FRESH = "fresh"

# Return-to-service refusal reasons (fleet-health-api.md § 4.2, § 4.3).
RTS_FAULT_NOT_REPAIRED = "fault_not_repaired"
RTS_HEALTH_CACHE_UNAVAILABLE = "health_cache_unavailable"
RTS_FAULT_FEED_NOT_LIVE = "fault_feed_not_live"

SEVERITIES = ("p0", "attention", "soon", "routine")
# AVX Finding severities (finding.schema.json); Agent 2's include `informational`.
FINDING_SEVERITIES = SEVERITIES + ("informational",)
_SEVERITY_RANK = {s: i for i, s in enumerate(SEVERITIES)}
FAULT_STATUSES = ("open", "cleared")
PM_TASKS = (
    "TIRE_ROTATION", "BRAKE_INSPECTION", "SCHEDULED_MAINTENANCE",
    "HV_BATTERY_CHECK", "CABIN_FILTER", "OIL_CHANGE",
)
PM_STATUSES = ("overdue", "due", "current", "no_history")
_PM_STATUS_RANK = {"overdue": 0, "due": 1, "no_history": 2, "current": 3}

_CODE_RE = re.compile(r"^[A-Z0-9_]{2,32}$")
_MODEL_YEAR_RE = re.compile(r"^\d{4}$")
_MODEL_RE = re.compile(r"^[A-Za-z0-9 ._-]{1,64}$")
_KIND_RE = re.compile(r"^[a-z_]{1,32}$")
_LIMIT_RE = re.compile(r"^\d{1,4}$")

DEFAULT_LIMIT = 100
MAX_LIMIT = 500

_FAULT_FIELDS = (
    "vin", "vehicleId", "code", "fleetId", "firstSeen", "lastSeen", "occurrences",
    "severityBand", "system", "componentId", "status", "repairRef", "repairedOn",
    "catalogVersion", "dataAsOf", "model", "modelYear",
)
_VEHICLE_FAULT_FIELDS = (
    "code", "firstSeen", "lastSeen", "occurrences", "severityBand", "system",
    "componentId", "status", "repairRef", "repairedOn", "catalogVersion", "dataAsOf",
)
_SUMMARY_FIELDS = (
    "fleetId", "code", "severityBand", "vehiclesOpen", "vehiclesCleared",
    "firstSeenFleet", "lastSeenFleet", "dataAsOf",
)
_FINDING_FIELDS = (
    "findingId", "vin", "vehicleId", "fleetId", "kind", "severity", "agentId",
    "computedAt", "expiresAt", "headline", "evidence",
)
_PM_FIELDS = (
    "vin", "vehicleId", "fleetId", "taskCode", "basis", "intervalValue", "lastDoneDate",
    "lastDoneSource", "nextDueDate", "nextDueMiles", "status", "dataAsOf",
)

_CORS = {"Content-Type": "application/json", "Access-Control-Allow-Origin": "*"}
_FORBIDDEN_MESSAGE = "Not authorized for the requested fleet scope"


def _utcnow() -> datetime.datetime:
    """Current UTC time. Tests patch this symbol."""
    return datetime.datetime.now(datetime.timezone.utc)


def _parse_ts(value: Any) -> datetime.datetime | None:
    if not isinstance(value, str) or len(value) > 64:
        return None
    try:
        parsed = datetime.datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _parse_date(value: Any) -> datetime.date | None:
    if not isinstance(value, str) or len(value) != 10:
        return None
    try:
        return datetime.date.fromisoformat(value)
    except ValueError:
        return None


def classify_cache(cache_obj: Any, now_utc: datetime.datetime | None = None) -> str:
    """``fresh`` | ``stale`` | ``not_computed`` | ``read_failed`` | ``unexpected_shape``.

    Stale at 26 hours or more (spec D4); the age is checked before the shape, so an old
    view with a bad shape reads as stale.
    """
    if cache_obj is None:
        return REASON_NOT_COMPUTED
    if not isinstance(cache_obj, dict):
        return REASON_UNEXPECTED_SHAPE
    computed = _parse_ts(cache_obj.get("computed_at"))
    if computed is None:
        return REASON_UNEXPECTED_SHAPE
    age = ((now_utc or _utcnow()) - computed).total_seconds()
    if age < -_MAX_FUTURE_SKEW_SECONDS:
        return REASON_UNEXPECTED_SHAPE
    if age >= HEALTH_MAX_AGE_SECONDS:
        return REASON_STALE
    items = cache_obj.get("items")
    if not isinstance(items, list) or not all(isinstance(r, dict) for r in items):
        return REASON_UNEXPECTED_SHAPE
    return FRESH


def build_unavailable_response(reason: str, last_computed_at: str | None = None) -> dict:
    """The unavailable body: ``data`` is null, never a list (spec D4)."""
    return {
        "data": None,
        "unavailableReason": reason,
        "lastComputedAt": last_computed_at,
        "provenance": PROVENANCE,
    }


def _resp(status: int, body: dict) -> dict:
    return {"statusCode": status, "headers": dict(_CORS), "body": json.dumps(body, default=str)}


def _forbidden() -> dict:
    return _resp(403, {"error": _FORBIDDEN_MESSAGE})


def _bad_request(message: str) -> dict:
    return _resp(400, {"error": message})


def _unavailable(reason: str, cache_obj: Any) -> dict:
    last = None
    if isinstance(cache_obj, dict):
        parsed = _parse_ts(cache_obj.get("computed_at"))
        last = parsed.isoformat() if parsed is not None else None  # never raw content
    return _resp(200, build_unavailable_response(reason, last))


def _authorized(claims: Any, fleet_id: str | None) -> bool:
    allowed, _reason = _auth.authorize_fleet_scope(claims if isinstance(claims, dict) else {}, fleet_id)
    return bool(allowed)


def _in_scope(rows: Iterable[dict], fleet_id: str | None) -> list[dict]:
    """Rows of ``fleet_id``; every row for a portal-wide (cross-fleet) read."""
    if fleet_id is None:
        return list(rows)
    return [r for r in rows if r.get("fleetId") == fleet_id]


def _pick(row: dict, fields: tuple[str, ...]) -> dict:
    return {k: row.get(k) for k in fields}


def _coverage_fields(coverage: Any, fleet_id: str | None) -> dict:
    """``fleetCovered``/``managedVehicles`` from the coverage view; nulls when it's missing."""
    managed = coverage.get("managedFleets") if isinstance(coverage, dict) else None
    if not isinstance(managed, dict):
        return {"fleetCovered": None, "managedVehicles": None}
    counts = {k: v for k, v in managed.items() if isinstance(v, int) and not isinstance(v, bool)}
    if fleet_id is None:
        total = sum(counts.values())
        return {"fleetCovered": total > 0, "managedVehicles": total}
    n = counts.get(fleet_id, 0)
    return {"fleetCovered": n > 0, "managedVehicles": n}



# --------------------------------------------------------------------------- #
# Paging: an opaque token bound to the view generation, so a page from one
# refresh is never continued against another.
# --------------------------------------------------------------------------- #
def _encode_token(offset: int, generation: Any) -> str:
    raw = json.dumps({"o": offset, "g": generation}, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def _decode_token(token: Any, generation: Any) -> int:
    if token is None:
        return 0
    if not isinstance(token, str) or not token or len(token) > 256:
        raise ValueError("Invalid pageToken")
    try:
        obj = json.loads(base64.urlsafe_b64decode(token + "=" * (-len(token) % 4)))
    except (ValueError, binascii.Error, UnicodeDecodeError):
        raise ValueError("Invalid pageToken") from None
    offset = obj.get("o") if isinstance(obj, dict) else None
    if not isinstance(offset, int) or isinstance(offset, bool) or offset < 0:
        raise ValueError("Invalid pageToken")
    if obj.get("g") != generation:
        raise ValueError("pageToken is from an earlier refresh; start again")
    return offset


def _parse_limit(limit: Any) -> int:
    if limit is None:
        return DEFAULT_LIMIT
    if isinstance(limit, bool):
        raise ValueError("limit must be an integer from 1 to 500")
    if isinstance(limit, str):
        if not _LIMIT_RE.match(limit):
            raise ValueError("limit must be an integer from 1 to 500")
        limit = int(limit)
    if not isinstance(limit, int) or not 1 <= limit <= MAX_LIMIT:
        raise ValueError("limit must be an integer from 1 to 500")
    return limit


def _page(rows: list[dict], page_token: Any, limit: Any, generation: Any) -> tuple[list[dict], str | None]:
    """Raises ValueError on a bad token or limit."""
    size = _parse_limit(limit)
    start = _decode_token(page_token, generation)
    chunk = rows[start:start + size]
    nxt = start + size
    return chunk, (_encode_token(nxt, generation) if nxt < len(rows) else None)


def _check(value: Any, allowed: Any, name: str) -> Any:
    """``value`` if None or valid, else ValueError naming the parameter (never echoing it)."""
    if value is None:
        return None
    ok = (value in allowed) if isinstance(allowed, tuple) else (
        isinstance(value, str) and bool(allowed.match(value))
    )
    if not ok:
        raise ValueError(f"Invalid {name}")
    return value


def _fresh_body(cache_obj: dict, coverage: Any, fleet_id: str | None) -> dict:
    return {
        "computedAt": cache_obj.get("computed_at"),
        "provenance": PROVENANCE,
        **_coverage_fields(coverage, fleet_id),
    }


def _data_as_of(rows: Iterable[dict]) -> str | None:
    """Newest ADP ``data_as_of`` among the scope's rows (G7-D14): how old ADP's data is, which
    the hourly cache's own ``computedAt`` can't tell. ``None`` when the scope has no rows."""
    return max((str(r.get("dataAsOf")) for r in rows if r.get("dataAsOf")), default=None)


# --------------------------------------------------------------------------- #
# Faults (fleet-health-api.md § 1)
# --------------------------------------------------------------------------- #
def get_faults(
    claims: Any, fleet_id: str | None, cache_obj: Any, *,
    code: str | None = None, severity: str | None = None, model: str | None = None,
    model_year: str | None = None, status: str | None = None,
    page_token: str | None = None, limit: Any = None,
    now_utc: datetime.datetime | None = None, coverage: Any = None,
) -> dict:
    """GET /faults — one row per (vin, code), most severe first, paged."""
    if not _authorized(claims, fleet_id):
        return _forbidden()
    try:
        _check(code, _CODE_RE, "code")
        _check(severity, SEVERITIES, "severity")
        _check(status, FAULT_STATUSES, "status")
        _check(model, _MODEL_RE, "model")
        _check(model_year, _MODEL_YEAR_RE, "modelYear")
        _parse_limit(limit)
    except ValueError as exc:
        return _bad_request(str(exc))
    state = classify_cache(cache_obj, now_utc)
    if state != FRESH:
        return _unavailable(state, cache_obj)
    rows = [_pick(r, _FAULT_FIELDS) for r in _in_scope(cache_obj["items"], fleet_id)]
    data_as_of = _data_as_of(rows)
    if code is not None:
        rows = [r for r in rows if r["code"] == code]
    if severity is not None:
        rows = [r for r in rows if r["severityBand"] == severity]
    if status is not None:
        rows = [r for r in rows if r["status"] == status]
    if model is not None:
        rows = [r for r in rows if r["model"] == model]
    if model_year is not None:
        rows = [r for r in rows if str(r["modelYear"]) == model_year]
    rows.sort(key=lambda r: (str(r["vin"]), str(r["code"])))
    rows.sort(key=lambda r: str(r["lastSeen"] or ""), reverse=True)
    rows.sort(key=lambda r: _SEVERITY_RANK.get(r["severityBand"], len(SEVERITIES)))
    try:
        page, nxt = _page(rows, page_token, limit, cache_obj.get("generation"))
    except ValueError as exc:
        return _bad_request(str(exc))
    body = {"data": page, "total": len(rows), "dataAsOf": data_as_of,
            **_fresh_body(cache_obj, coverage, fleet_id)}
    if nxt is not None:
        body["nextPageToken"] = nxt
    return _resp(200, body)


def _open_fault_groundings(groundings_items: Iterable[Any]) -> list[dict]:
    return [
        g for g in (groundings_items or ())
        if isinstance(g, dict) and not g.get("returnedAt") and g.get("reason") == "fault"
        and isinstance(g.get("faultCodes"), list)
    ]


def get_faults_summary(
    claims: Any, fleet_id: str | None, cache_obj: Any, groundings_items: Iterable[Any] = (), *,
    severity: str | None = None, now_utc: datetime.datetime | None = None, coverage: Any = None,
) -> dict:
    """GET /faults/summary — per fleet, code and band; grounded counts from CMS's groundings."""
    if not _authorized(claims, fleet_id):
        return _forbidden()
    try:
        _check(severity, SEVERITIES, "severity")
    except ValueError as exc:
        return _bad_request(str(exc))
    state = classify_cache(cache_obj, now_utc)
    if state != FRESH:
        return _unavailable(state, cache_obj)
    open_rows = [
        g for g in (groundings_items or ())
        if isinstance(g, dict) and not g.get("returnedAt")
        and (fleet_id is None or g.get("fleetId") == fleet_id)
    ]
    fault_rows = _open_fault_groundings(open_rows)
    rows = [_pick(r, _SUMMARY_FIELDS) for r in _in_scope(cache_obj["items"], fleet_id)]
    data_as_of = _data_as_of(rows)
    if severity is not None:
        rows = [r for r in rows if r["severityBand"] == severity]
    for r in rows:
        r["vehiclesGrounded"] = len({
            g.get("vehicleId") for g in fault_rows
            if g.get("fleetId") == r["fleetId"] and r["code"] in g["faultCodes"]
        })
    rows.sort(key=lambda r: (str(r["fleetId"]), str(r["code"])))
    rows.sort(key=lambda r: _SEVERITY_RANK.get(r["severityBand"], len(SEVERITIES)))
    by_band = cache_obj.get("openVehiclesByBand")
    if not (isinstance(by_band, dict) and set(by_band) == set(SEVERITIES)
            and all(type(v) is int and v >= 0 for v in by_band.values())):
        by_band = None  # a view without it (or malformed) reads as unknown, never as zero
    body = {
        "data": rows,
        # Any open grounding (recall or fault) in the requested fleet (G7-D16). A cross-fleet read
        # only sees the fleets that have summary rows, so its total would undercount: unknown.
        "groundedVehicles": len({g.get("vehicleId") for g in open_rows}) if fleet_id is not None else None,
        "openVehiclesByBand": by_band,
        "dataAsOf": data_as_of,
        **_fresh_body(cache_obj, coverage, fleet_id),
    }
    return _resp(200, body)


def get_vehicle_faults(
    claims: Any, fleet_id: str | None, vin: str, cache_obj: Any, *,
    now_utc: datetime.datetime | None = None,
) -> dict:
    """GET /vehicles/{vin}/faults. ``fleet_id`` is the vehicle's registry fleet (the route
    resolves it); rows the cache holds under another fleet are not shown (ADP lags a move)."""
    if not _authorized(claims, fleet_id):
        return _forbidden()
    state = classify_cache(cache_obj, now_utc)
    if state != FRESH:
        return _unavailable(state, cache_obj)
    rows = [r for r in _in_scope(cache_obj["items"], fleet_id) if r.get("vin") == vin]
    if not rows:
        return _resp(404, {"error": "No fault history for this vehicle"})
    data = [_pick(r, _VEHICLE_FAULT_FIELDS) for r in rows]
    data.sort(key=lambda r: str(r["code"]))
    data.sort(key=lambda r: _SEVERITY_RANK.get(r["severityBand"], len(SEVERITIES)))
    return _resp(200, {
        "vin": vin,
        "fleetId": rows[0].get("fleetId"),
        "data": data,
        "computedAt": cache_obj.get("computed_at"),
        "dataAsOf": max((str(r.get("dataAsOf") or "") for r in rows), default=None) or None,
        "provenance": PROVENANCE,
    })



# --------------------------------------------------------------------------- #
# Health findings (fleet-health-api.md § 3; Agent 2's findings, AVX `by_fleet`)
# --------------------------------------------------------------------------- #
def get_health_findings(
    claims: Any, fleet_id: str | None, cache_obj: Any, *,
    severity: str | None = None, kind: str | None = None,
    page_token: str | None = None, limit: Any = None,
    now_utc: datetime.datetime | None = None, coverage: Any = None,
) -> dict:
    """GET /health-findings — counts by severity and kind over the scope, then a filtered page."""
    if not _authorized(claims, fleet_id):
        return _forbidden()
    try:
        _check(severity, FINDING_SEVERITIES, "severity")
        _check(kind, _KIND_RE, "kind")
        _parse_limit(limit)
    except ValueError as exc:
        return _bad_request(str(exc))
    state = classify_cache(cache_obj, now_utc)
    if state != FRESH:
        return _unavailable(state, cache_obj)
    scoped = [_pick(r, _FINDING_FIELDS) for r in _in_scope(cache_obj["items"], fleet_id)]
    summary = {s: 0 for s in FINDING_SEVERITIES}
    by_kind: dict[str, int] = {}
    for r in scoped:
        if r["severity"] in summary:
            summary[r["severity"]] += 1
        k = str(r["kind"])
        by_kind[k] = by_kind.get(k, 0) + 1
    rows = scoped
    if severity is not None:
        rows = [r for r in rows if r["severity"] == severity]
    if kind is not None:
        rows = [r for r in rows if r["kind"] == kind]
    rows.sort(key=lambda r: str(r["findingId"]))
    rows.sort(key=lambda r: str(r["computedAt"] or ""), reverse=True)
    rows.sort(key=lambda r: _SEVERITY_RANK.get(r["severity"], len(SEVERITIES)))
    try:
        page, nxt = _page(rows, page_token, limit, cache_obj.get("generation"))
    except ValueError as exc:
        return _bad_request(str(exc))
    body = {
        "fleetId": fleet_id,
        "summary": summary,
        "byKind": dict(sorted(by_kind.items())),
        "data": page,
        "total": len(rows),
        **_fresh_body(cache_obj, coverage, fleet_id),
    }
    if nxt is not None:
        body["nextPageToken"] = nxt
    return _resp(200, body)


# --------------------------------------------------------------------------- #
# PM compliance (fleet-health-api.md § 2.1; ADP `pm_vehicle_status`)
# --------------------------------------------------------------------------- #
def get_pm_compliance(
    claims: Any, fleet_id: str | None, cache_obj: Any, *,
    task_code: str | None = None, status: str | None = None,
    page_token: str | None = None, limit: Any = None,
    now_utc: datetime.datetime | None = None, coverage: Any = None,
) -> dict:
    """GET /pm/compliance — per (vin, task) rows and a rollup by status and by task.

    ``no_history`` is its own status and is never counted as overdue (spec D6).
    """
    if not _authorized(claims, fleet_id):
        return _forbidden()
    try:
        _check(task_code, PM_TASKS, "taskCode")
        _check(status, PM_STATUSES, "status")
        _parse_limit(limit)
    except ValueError as exc:
        return _bad_request(str(exc))
    state = classify_cache(cache_obj, now_utc)
    if state != FRESH:
        return _unavailable(state, cache_obj)
    scoped = [_pick(r, _PM_FIELDS) for r in _in_scope(cache_obj["items"], fleet_id)]
    # No rows + not covered (or coverage unknown): summary is null, same gate as faults/summary
    # openVehiclesByBand (cycle 2 A-W1). A covered fleet with no rows keeps zero counts.
    if not scoped and _coverage_fields(coverage, fleet_id)["fleetCovered"] is not True:
        summary: dict[str, Any] | None = None
    else:
        by_status = {s: 0 for s in PM_STATUSES}
        by_task: dict[str, dict[str, int]] = {}
        for r in scoped:
            if r["status"] not in by_status:
                continue
            by_status[r["status"]] += 1
            task = by_task.setdefault(str(r["taskCode"]), {s: 0 for s in PM_STATUSES})
            task[r["status"]] += 1
        summary = {"byStatus": by_status, "byTask": dict(sorted(by_task.items()))}
    rows = scoped
    if task_code is not None:
        rows = [r for r in rows if r["taskCode"] == task_code]
    if status is not None:
        rows = [r for r in rows if r["status"] == status]
    rows.sort(key=lambda r: (str(r["vin"]), str(r["taskCode"])))
    rows.sort(key=lambda r: str(r["nextDueDate"] or "9999-12-31"))
    rows.sort(key=lambda r: _PM_STATUS_RANK.get(r["status"], len(_PM_STATUS_RANK)))
    try:
        page, nxt = _page(rows, page_token, limit, cache_obj.get("generation"))
    except ValueError as exc:
        return _bad_request(str(exc))
    body = {
        "summary": summary,
        "data": page,
        "total": len(rows),
        "dataAsOf": max((str(r["dataAsOf"] or "") for r in scoped), default="") or None,
        **_fresh_body(cache_obj, coverage, fleet_id),
    }
    if nxt is not None:
        body["nextPageToken"] = nxt
    return _resp(200, body)


# --------------------------------------------------------------------------- #
# Return to service after a fault grounding (spec D9; group7-notes G7-D8)
# --------------------------------------------------------------------------- #
def fault_repair_blockers(
    vin: str, codes: Iterable[str], cache_obj: Any, *,
    now_utc: datetime.datetime | None = None,
) -> tuple[str | None, list[str]]:
    """``(None, [])`` when every code on the vehicle's open fault groundings is repaired.

    Otherwise ``(reason, codes)``: ``health_cache_unavailable`` (view not fresh, a row's
    ``dataAsOf`` more than a day old, or two rows for one code) or ``fault_not_repaired``
    with the codes that lack a repair dated on or after their latest sighting. Every code is
    checked whatever its current band; a self-clear or remote clear never sets ``repairRef``.
    """
    wanted = sorted({c for c in codes if isinstance(c, str)})
    if not wanted:
        return None, []
    now = now_utc or _utcnow()
    if classify_cache(cache_obj, now) != FRESH:
        return RTS_HEALTH_CACHE_UNAVAILABLE, wanted
    by_code: dict[str, list[dict]] = {}
    for r in cache_obj["items"]:
        if r.get("vin") == vin and r.get("code") in wanted:
            by_code.setdefault(r["code"], []).append(r)
    today = now.date()
    unrepaired: list[str] = []
    for code in wanted:
        found = by_code.get(code, [])
        if len(found) > 1:
            return RTS_HEALTH_CACHE_UNAVAILABLE, wanted
        if not found:
            unrepaired.append(code)
            continue
        row = found[0]
        as_of = _parse_date(row.get("dataAsOf"))
        if as_of is None or not -1 <= (today - as_of).days <= 1:
            return RTS_HEALTH_CACHE_UNAVAILABLE, wanted
        ref = row.get("repairRef")
        repaired_on = _parse_date(row.get("repairedOn"))
        last_seen = _parse_date(row.get("lastSeen"))
        if (
            not isinstance(ref, str) or not ref.strip()
            or repaired_on is None or last_seen is None or repaired_on < last_seen
        ):
            unrepaired.append(code)
    if unrepaired:
        return RTS_FAULT_NOT_REPAIRED, unrepaired
    return None, []


def fault_repair_accepted_refs(
    vin: str, codes: Iterable[str], cache_obj: Any, *,
    now_utc: datetime.datetime | None = None,
) -> dict:
    """Return repair refs for the codes that fault_repair_blockers accepted.

    Shape: ``{"codes": {code: {"repairRef": str, "repairedOn": str, "lastSeen": str}},
              "dataAsOf": str | None}``.
    """
    wanted = {c for c in codes if isinstance(c, str)}
    code_map: dict[str, dict] = {}
    data_as_ofs: list[str] = []
    for r in (cache_obj or {}).get("items", []):
        if r.get("vin") == vin and r.get("code") in wanted:
            code_map[r["code"]] = {
                "repairRef": r.get("repairRef"),
                "repairedOn": r.get("repairedOn"),
                "lastSeen": r.get("lastSeen"),
            }
            if r.get("dataAsOf"):
                data_as_ofs.append(r["dataAsOf"])
    data_as_of = max(data_as_ofs) if data_as_ofs else None
    return {"codes": code_map, "dataAsOf": data_as_of}


RTS_CURRENT_STOP_DRIVING_FAULT = "current_stop_driving_fault"


def override_blockers(
    vin: str, codes: Iterable[str], cache_obj: Any, *,
    now_utc: datetime.datetime | None = None,
) -> tuple[str | None, list[str], dict | None]:
    """The operator override's health gate (AVX spec 2026-11-02-fi-ground-book-return D8).

    ``(None, [], evidence)`` only when the view proves, on current data, that the vehicle has
    no current stop-driving fault. Otherwise ``(health_cache_unavailable, [], None)`` (view not
    fresh, no items, newest ``dataAsOf`` or any of this VIN's ``dataAsOf`` unparseable or more
    than a day from today) or ``(current_stop_driving_fault, codes, None)``: every code of this
    VIN, grounded or not, whose band is ``p0`` or unknown and whose status is not exactly
    ``cleared``. A missing row is no evidence of a live fault here, unlike the repair rule.
    """
    now = now_utc or _utcnow()
    if classify_cache(cache_obj, now) != FRESH:
        return RTS_HEALTH_CACHE_UNAVAILABLE, [], None
    items = cache_obj["items"]
    if not items:
        return RTS_HEALTH_CACHE_UNAVAILABLE, [], None
    today = now.date()

    def _current(day: datetime.date | None) -> bool:
        return day is not None and -1 <= (today - day).days <= 1

    newest = max((d for d in (_parse_date(r.get("dataAsOf")) for r in items) if d is not None),
                 default=None)
    if not _current(newest):
        return RTS_HEALTH_CACHE_UNAVAILABLE, [], None
    rows = [r for r in items if r.get("vin") == vin]
    if any(not _current(_parse_date(r.get("dataAsOf"))) for r in rows):
        return RTS_HEALTH_CACHE_UNAVAILABLE, [], None
    # D9c: refuse when the fault feed itself may be stalled.
    _fsn_raw = cache_obj.get("faultSourceNewest") if isinstance(cache_obj, dict) else None
    _fsn_date = _parse_date(_fsn_raw) if isinstance(_fsn_raw, str) else None
    if _fsn_date is None:
        return RTS_FAULT_FEED_NOT_LIVE, [], None
    if (newest - _fsn_date).days > 2:
        return RTS_FAULT_FEED_NOT_LIVE, [_fsn_raw], None
    live = sorted({
        str(r.get("code")) for r in rows
        if (r.get("severityBand") == "p0" or r.get("severityBand") not in SEVERITIES)
        and r.get("status") != "cleared"
    })
    if live:
        return RTS_CURRENT_STOP_DRIVING_FAULT, live, None
    wanted = sorted({c for c in codes if isinstance(c, str)})
    code_rows: dict[str, Any] = {}
    for code in wanted:
        found = [r for r in rows if r.get("code") == code]
        code_rows[code] = (
            {k: found[0].get(k) for k in ("severityBand", "status", "lastSeen", "repairRef", "repairedOn")}
            if found else None
        )
    return None, [], {
        "kind": "operator_override",
        "healthComputedAt": cache_obj.get("computed_at"),
        "dataAsOf": newest.isoformat(),
        "faultSourceNewest": _fsn_raw,
        "faultCodes": wanted,
        "codeRows": code_rows,
    }


def fault_not_repaired_message(codes: list[str]) -> str:
    """The vehicle page shows this word for word (spec D17)."""
    return f"No repair is recorded for {', '.join(codes)} yet."
