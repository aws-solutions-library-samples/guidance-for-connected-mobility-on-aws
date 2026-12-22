"""health_refresh — reads behind the hourly ``refresh-health-cache`` task (spec D4, D6, D7).

Design: AVX spec `2026-10-05-fi-fleet-health-stage-d` `group7-notes.md` G7-D1. Athena reads
ADP's `adp_{stage}_fleet_health` views (one ``SELECT`` each, paged to the end by
``adp_source.run_query``); DynamoDB reads Agent 2's findings from AVX's ``by_fleet`` index.
Rows are parsed strictly (a NULL in a never-null column raises, numbers are numbers) and
written in the route's field names. ``index._refresh_health_cache`` publishes the results.
"""
from __future__ import annotations

import datetime
import hashlib
import os
from typing import Any, Callable

try:  # repo-root import (tests); flat import inside the Lambda asset
    from services.fleet_intelligence import adp_source
except ModuleNotFoundError:  # pragma: no cover - Lambda runtime path
    import adp_source  # type: ignore

AGENT_2 = "agent-2-vehicle-health"
FINDINGS_INDEX = "by_fleet"
FINDINGS_MAX_PAGES_PER_FLEET = 50
VIN_SHARDS = 16
# The refresh's deadline bounds the wait; Athena queue time has run to 354 s.
_MAX_POLLS = 600
_POLL_INTERVAL = 2.0

_SQL_FAULTS = (
    "SELECT f.vin, f.code, f.fleet_id, f.first_seen, f.last_seen, f.occurrences, "
    "f.severity_band, f.system, f.component_id, f.status, f.repair_ref, f.repaired_on, "
    "f.catalog_version, f.data_as_of, vi.model, vi.model_year "
    "FROM adp_{stage}_fleet_health.vehicle_fault_status f "
    "LEFT JOIN adp_{stage}_vehicle_identity.vehicle_identity vi ON vi.vin = f.vin"
)
_SQL_SUMMARY = (
    "SELECT fleet_id, code, severity_band, vehicles_open, vehicles_cleared, "
    "first_seen_fleet, last_seen_fleet, data_as_of "
    "FROM adp_{stage}_fleet_health.fault_fleet_summary"
)
_SQL_PM = (
    "SELECT vin, fleet_id, task_code, basis, interval_value, last_done_date, "
    "last_done_source, next_due_date, next_due_miles, status, data_as_of "
    "FROM adp_{stage}_fleet_health.pm_vehicle_status"
)
_SQL_COVERAGE = (
    "SELECT fleet_id, COUNT(*) AS vehicles "
    "FROM adp_{stage}_cms_ingest.vin_cms_fleet WHERE tier = 'managed' AND fleet_id IS NOT NULL "
    "GROUP BY fleet_id"
)


def _utcnow() -> datetime.datetime:
    """Current UTC time. Tests patch this symbol."""
    return datetime.datetime.now(datetime.timezone.utc)


def vin_shard(vin: str) -> int:
    """sha256(vin) mod 16, the same shard rule as the recall views."""
    return int.from_bytes(hashlib.sha256(vin.encode("utf-8")).digest()[:4], "big") % VIN_SHARDS


def _require(row: dict, col: str) -> str:
    val = row.get(col)
    if val is None or val == "":
        raise ValueError(f"NULL in non-nullable column {col!r}")  # never the row: it holds VINs
    return val


def _int(raw: str | None, col: str) -> int:
    try:
        return int(_require({col: raw}, col))
    except (TypeError, ValueError):
        raise ValueError(f"non-integer in column {col!r}") from None


def _opt_int(raw: str | None, col: str) -> int | None:
    return None if raw in (None, "") else _int(raw, col)


def _date(raw: str | None, col: str) -> str:
    val = _require({col: raw}, col)
    try:
        return datetime.date.fromisoformat(val[:10]).isoformat()
    except ValueError:
        raise ValueError(f"non-date in column {col!r}") from None


def _opt_date(raw: str | None, col: str) -> str | None:
    return None if raw in (None, "") else _date(raw, col)


def _opt_str(raw: str | None) -> str | None:
    return None if raw in (None, "") else raw


def _one_of(raw: str | None, col: str, allowed: tuple[str, ...]) -> str:
    val = _require({col: raw}, col)
    if val not in allowed:
        raise ValueError(f"unexpected value in column {col!r}")
    return val


def parse_fault(row: dict, vehicle_ids: dict[str, str | None]) -> dict:
    vin = _require(row, "vin")
    if (_opt_str(row.get("repair_ref")) is None) != (row.get("repaired_on") in (None, "")):
        # interface.md § 4: repaired_on is non-null exactly when repair_ref is.
        raise ValueError("repair_ref and repaired_on must be both set or both null")
    return {
        "vin": vin,
        "vehicleId": vehicle_ids.get(vin),
        "code": _require(row, "code"),
        "fleetId": _require(row, "fleet_id"),
        "firstSeen": _date(row.get("first_seen"), "first_seen"),
        "lastSeen": _date(row.get("last_seen"), "last_seen"),
        "occurrences": _int(row.get("occurrences"), "occurrences"),
        "severityBand": _one_of(row.get("severity_band"), "severity_band", ("p0", "attention", "soon", "routine")),
        "system": _require(row, "system"),
        "componentId": _opt_str(row.get("component_id")),
        "status": _one_of(row.get("status"), "status", ("open", "cleared")),
        "repairRef": _opt_str(row.get("repair_ref")),
        "repairedOn": _opt_date(row.get("repaired_on"), "repaired_on"),
        "catalogVersion": _require(row, "catalog_version"),
        "dataAsOf": _date(row.get("data_as_of"), "data_as_of"),
        "model": _opt_str(row.get("model")),
        "modelYear": _opt_int(row.get("model_year"), "model_year"),
    }


def parse_summary(row: dict) -> dict:
    return {
        "fleetId": _require(row, "fleet_id"),
        "code": _require(row, "code"),
        "severityBand": _one_of(row.get("severity_band"), "severity_band", ("p0", "attention", "soon", "routine")),
        "vehiclesOpen": _int(row.get("vehicles_open"), "vehicles_open"),
        "vehiclesCleared": _int(row.get("vehicles_cleared"), "vehicles_cleared"),
        "firstSeenFleet": _date(row.get("first_seen_fleet"), "first_seen_fleet"),
        "lastSeenFleet": _date(row.get("last_seen_fleet"), "last_seen_fleet"),
        "dataAsOf": _date(row.get("data_as_of"), "data_as_of"),
    }


def parse_pm(row: dict, vehicle_ids: dict[str, str | None]) -> dict:
    vin = _require(row, "vin")
    status = _one_of(row.get("status"), "status", ("overdue", "due", "current", "no_history"))
    last_done = _opt_date(row.get("last_done_date"), "last_done_date")
    source = _opt_str(row.get("last_done_source"))
    if (last_done is None) != (source is None):
        raise ValueError("last_done_date and last_done_source must be both set or both null")
    return {
        "vin": vin,
        "vehicleId": vehicle_ids.get(vin),
        "fleetId": _require(row, "fleet_id"),
        "taskCode": _require(row, "task_code"),
        "basis": _one_of(row.get("basis"), "basis", ("calendar", "mileage")),
        "intervalValue": _int(row.get("interval_value"), "interval_value"),
        "lastDoneDate": last_done,
        "lastDoneSource": source,
        "nextDueDate": _opt_date(row.get("next_due_date"), "next_due_date"),
        "nextDueMiles": _opt_int(row.get("next_due_miles"), "next_due_miles"),
        "status": status,
        "dataAsOf": _date(row.get("data_as_of"), "data_as_of"),
    }



# --------------------------------------------------------------------------- #
# Athena reads
# --------------------------------------------------------------------------- #
def _query_kw(athena_client: Any, deadline: float | None, clock: Any) -> dict:
    # The FI Lambda's own env names (ui_stack.py), with no defaults: a missing value fails
    # the refresh instead of querying another stage's workgroup.
    return dict(
        athena_client=athena_client,
        workgroup=os.environ["ATHENA_WORKGROUP"],
        results_s3_path=os.environ["ATHENA_OUTPUT_LOC"],
        max_polls=_MAX_POLLS,
        poll_interval=_POLL_INTERVAL,
        deadline=deadline,
        clock=clock,
    )


def _rows(sql: str, athena_client: Any, deadline: float | None, clock: Any) -> list[dict]:
    stage = adp_source._require_stage()
    return adp_source.run_query(sql.format(stage=stage), **_query_kw(athena_client, deadline, clock))


def read_faults(athena_client: Any, vehicle_ids: dict[str, str | None], *,
                deadline: float | None = None, clock: Any = None) -> tuple[list[dict], list[dict]]:
    """``(faults, summary)``. Two rows for one (vin, code) fail the read: the identity join
    must not duplicate a fault."""
    faults = [parse_fault(r, vehicle_ids) for r in _rows(_SQL_FAULTS, athena_client, deadline, clock)]
    keys = [(f["vin"], f["code"]) for f in faults]
    if len(keys) != len(set(keys)):
        raise ValueError("duplicate (vin, code) rows in vehicle_fault_status")
    summary = [parse_summary(r) for r in _rows(_SQL_SUMMARY, athena_client, deadline, clock)]
    return faults, summary


_PM_URGENCY = {"overdue": 0, "due": 1, "no_history": 2, "current": 3}


def read_pm(athena_client: Any, vehicle_ids: dict[str, str | None], *,
            deadline: float | None = None, clock: Any = None) -> list[dict]:
    """One row per (vin, task). Two plans can cover one (vin, task) — a single-vehicle plan
    beside a fleet-wide one — and ADP's view then emits both rows without a plan id
    (group7-notes H1). Until it picks one, the more urgent row is kept, so a vehicle never
    reads current while another plan has it overdue."""
    best: dict[tuple[str, str], dict] = {}
    for r in _rows(_SQL_PM, athena_client, deadline, clock):
        row = parse_pm(r, vehicle_ids)
        key = (row["vin"], row["taskCode"])
        held = best.get(key)
        if held is None or _PM_URGENCY[row["status"]] < _PM_URGENCY[held["status"]]:
            best[key] = row
    return [best[k] for k in sorted(best)]


def read_coverage(athena_client: Any, *, deadline: float | None = None, clock: Any = None) -> dict[str, int]:
    """``{fleetId: managed vehicle count}`` from ``vin_cms_fleet``."""
    out: dict[str, int] = {}
    for r in _rows(_SQL_COVERAGE, athena_client, deadline, clock):
        fid = _require(r, "fleet_id")
        if fid in out:
            raise ValueError("duplicate fleet_id in coverage")
        out[fid] = _int(r.get("vehicles"), "vehicles")
    return out


# --------------------------------------------------------------------------- #
# Agent 2 findings from AVX's findings table (spec D7)
# --------------------------------------------------------------------------- #
_EVIDENCE_FIELDS = ("kind", "source", "value", "computed_at", "provenance", "vin")


def _ddb_str(attr: Any) -> str | None:
    return attr.get("S") if isinstance(attr, dict) and isinstance(attr.get("S"), str) else None


def _ddb_plain(attr: Any) -> Any:
    """A low-level DynamoDB attribute as plain JSON (numbers as int/float)."""
    from boto3.dynamodb.types import TypeDeserializer  # noqa: PLC0415

    value = TypeDeserializer().deserialize(attr)

    def _fix(v: Any) -> Any:
        if isinstance(v, dict):
            return {k: _fix(x) for k, x in v.items()}
        if isinstance(v, (list, set, tuple)):
            return [_fix(x) for x in v]
        if type(v).__name__ == "Decimal":
            return int(v) if v == v.to_integral_value() else float(v)
        return v

    return _fix(value)


def _finding_item(raw: dict, fleet_id: str, vehicle_ids: dict[str, str | None]) -> dict:
    kind = _ddb_str(raw.get("finding_kind")) or ""
    evidence: list[dict] = []
    ev = raw.get("evidence")
    if isinstance(ev, dict) and "L" in ev:
        for entry in _ddb_plain(ev):
            if isinstance(entry, dict):
                evidence.append({k: entry.get(k) for k in _EVIDENCE_FIELDS if k in entry})
    vin = _ddb_str(raw.get("vin"))
    return {
        "findingId": _ddb_str(raw.get("finding_id")),
        "vin": vin,
        "vehicleId": vehicle_ids.get(vin) if vin else None,
        "fleetId": fleet_id,
        "kind": kind[len("health."):] if kind.startswith("health.") else kind,
        "severity": _ddb_str(raw.get("severity")),
        "agentId": AGENT_2,
        "computedAt": _ddb_str(raw.get("computed_at")),
        "expiresAt": _ddb_str(raw.get("expires_at")),
        "headline": _ddb_str(raw.get("headline")),
        "evidence": evidence,
    }


def read_health_findings(ddb_client: Any, table_name: str, fleet_ids: list[str],
                         vehicle_ids: dict[str, str | None], *,
                         now: datetime.datetime | None = None,
                         deadline: float | None = None, clock: Callable[[], float] | None = None) -> list[dict]:
    """Live Agent 2 findings for each fleet, read through ``by_fleet`` to the last page.

    A row is kept only when its ``fleet_id`` is the fleet read, its agent is Agent 2 and
    ``expires_at`` is later than now. More than ``FINDINGS_MAX_PAGES_PER_FLEET`` pages for
    one fleet raises, so a cut list never publishes as complete.
    """
    if not table_name:
        raise ValueError("AVX findings table name is not configured")
    now_iso = (now or _utcnow()).isoformat()
    out: list[dict] = []
    for fid in sorted(set(fleet_ids)):
        kwargs: dict[str, Any] = {
            "TableName": table_name,
            "IndexName": FINDINGS_INDEX,
            "KeyConditionExpression": "#f = :f",
            "ExpressionAttributeNames": {"#f": "fleet_id"},
            "ExpressionAttributeValues": {":f": {"S": fid}},
        }
        for _page in range(FINDINGS_MAX_PAGES_PER_FLEET):
            if deadline is not None and clock is not None and clock() >= deadline:
                raise TimeoutError("findings read stopped at the refresh deadline")
            resp = ddb_client.query(**kwargs)
            for raw in resp.get("Items", []):
                if (
                    _ddb_str(raw.get("fleet_id")) == fid
                    and _ddb_str(raw.get("agent_id")) == AGENT_2
                    and (_ddb_str(raw.get("expires_at")) or "") > now_iso
                ):
                    out.append(_finding_item(raw, fid, vehicle_ids))
            last = resp.get("LastEvaluatedKey")
            if not last:
                break
            kwargs["ExclusiveStartKey"] = last
        else:
            raise RuntimeError("findings read exceeded its page cap")
    return out



# --------------------------------------------------------------------------- #
# Views: one object per (dataset, scope); `index` publishes each group's list.
# Scope dicts are what `lifecycle_cache.load_view` checks on read.
# --------------------------------------------------------------------------- #
def view_name(dataset: str, *, fleet_id: str | None = None, shard: int | None = None,
              scope_name: Callable[[str | None], str]) -> str:
    if shard is not None:
        return f"{dataset}-vin-shard-{shard:02d}"
    return f"{dataset}-{scope_name(fleet_id)}"


def view_scope(dataset: str, *, fleet_id: str | None = None, shard: int | None = None) -> dict:
    if shard is not None:
        return {"dataset": dataset, "shard": shard}
    return {"dataset": dataset, "fleetId": fleet_id}


def fleets_of(*datasets: list[dict]) -> list[str]:
    """Every fleet id with a row in any of ``datasets``: the group manifest's ``fleets``."""
    return sorted({r["fleetId"] for rows in datasets for r in rows if r.get("fleetId")})


def _dataset_views(dataset: str, items: list[dict], computed_at: str, fleet_ids: list[str], *,
                   scope_name: Callable[[str | None], str], shards: bool) -> list[tuple[str, dict, dict]]:
    """``all``, then one view per fleet in ``fleet_ids`` (empty when the fleet has no rows
    here), then 16 VIN shards when ``shards``. A fleet outside the manifest's ``fleets`` has
    no rows in any dataset; the route answers it from the manifest, not a missing object."""
    body = lambda rows: {"computed_at": computed_at, "provenance": "generated", "items": rows}  # noqa: E731
    out = [(view_name(dataset, scope_name=scope_name), view_scope(dataset), body(items))]
    for fid in fleet_ids:
        out.append((
            view_name(dataset, fleet_id=fid, scope_name=scope_name),
            view_scope(dataset, fleet_id=fid),
            body([r for r in items if r.get("fleetId") == fid]),
        ))
    if shards:
        for shard in range(VIN_SHARDS):
            out.append((
                view_name(dataset, shard=shard, scope_name=scope_name),
                view_scope(dataset, shard=shard),
                body([r for r in items if r.get("vin") and vin_shard(r["vin"]) == shard]),
            ))
    return out


_BAND_ORDER = ("p0", "attention", "soon", "routine")


def open_vehicles_by_band(faults: list[dict]) -> dict[str, int]:
    """Distinct vehicles with an open fault, each counted once under its most severe open
    band (the Service page's KPI band; summing the per-code summary would count a vehicle
    once per code)."""
    worst: dict[str, int] = {}
    for f in faults:
        if f.get("status") != "open" or f.get("severityBand") not in _BAND_ORDER:
            continue
        rank = _BAND_ORDER.index(f["severityBand"])
        worst[f["vin"]] = min(rank, worst.get(f["vin"], rank))
    counts = {b: 0 for b in _BAND_ORDER}
    for rank in worst.values():
        counts[_BAND_ORDER[rank]] += 1
    return counts


def coverage_view(managed_fleets: dict[str, int], computed_at: str) -> tuple[str, dict, dict]:
    return ("coverage-all", {"dataset": "coverage"},
            {"computed_at": computed_at, "provenance": "generated", "items": [],
             "managedFleets": dict(sorted(managed_fleets.items()))})


def fault_group_views(faults: list[dict], summary: list[dict], computed_at: str,
                      managed_fleets: dict[str, int] | None, *,
                      scope_name: Callable[[str | None], str]) -> list[tuple[str, dict, dict]]:
    # D9c: stamp every faults view body with the newest lastSeen over ALL fault rows.
    _last_seens = sorted(r["lastSeen"] for r in faults
                         if isinstance(r.get("lastSeen"), str) and r["lastSeen"])
    _fault_source_newest: str | None = _last_seens[-1] if _last_seens else None

    fleets = fleets_of(faults, summary)
    views = _dataset_views("faults", faults, computed_at, fleets, scope_name=scope_name, shards=True)
    for _name, _scope, _body in views:
        _body["faultSourceNewest"] = _fault_source_newest
    for _name, scope, body in _dataset_views("summary", summary, computed_at, fleets,
                                             scope_name=scope_name, shards=False):
        fid = scope.get("fleetId")
        in_scope = [f for f in faults if fid is None or f.get("fleetId") == fid]
        views.append((_name, scope, {**body, "openVehiclesByBand": open_vehicles_by_band(in_scope)}))
    if managed_fleets is not None:
        views.append(coverage_view(managed_fleets, computed_at))
    return views


def pm_group_views(pm: list[dict], computed_at: str, managed_fleets: dict[str, int] | None, *,
                   scope_name: Callable[[str | None], str]) -> list[tuple[str, dict, dict]]:
    views = _dataset_views("pm", pm, computed_at, fleets_of(pm), scope_name=scope_name, shards=False)
    if managed_fleets is not None:
        views.append(coverage_view(managed_fleets, computed_at))
    return views


def findings_group_views(findings: list[dict], computed_at: str, *,
                         scope_name: Callable[[str | None], str]) -> list[tuple[str, dict, dict]]:
    return _dataset_views("findings", findings, computed_at, fleets_of(findings),
                          scope_name=scope_name, shards=False)
