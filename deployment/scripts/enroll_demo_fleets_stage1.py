# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Enroll the four stage-1 demo fleets in CMS (ADP spec 2026-09-30 tasks 6.1 and 7.5).

Spec: ADP ``.kiro/specs/2026-09-30-cms-adp-convergence-stage1/`` § D9 and
``group6-7-prep.md`` § "E" (the contract this file implements) and findings G6-1 to G6-6.

Why not ``admin_bulk_enroll``: that handler is the OEM1 partner path (it calls OEM1's
liteCheck and enroll APIs, refuses non-cloud-telemetry fleets and writes ``producer=oem1``).
This script writes CMS DynamoDB directly with the item shapes CMS's own writers use and keeps
CMS's one-fleet-per-vehicle invariant (``seed_fleet_enrollment.py``): ``vehicles.fleetId`` and
exactly one fleet-enrollment row per ``vehicleId``.

Input: the committed manifest ``cohort-vins-demo-fleets-stage1.txt`` (ADP repo), 4,250 lines
``vin<TAB>fleet_slug<TAB>source``: 4,143 ``adp-dense`` VINs (new CMS vehicles) and the 107
``cms-existing`` CMS vehicles.

Phases (``--phase``; a dry run with no phase plans all three):
  fleets        create the four ``cms-<stage>-storage-fleets`` rows if absent.
  adp-dense     for each new VIN, a ``vehicles`` row (attributes from ADP
                ``adp_<stage>_dimensions.vins``; ``make`` written as ``Meridian``), then a
                fleet-enrollment row. All vehicle puts run before any enrollment put, because
                the ADP transformer and the DMS fleet-membership publisher look the VIN up in
                ``vehicles`` when they see the enrollment.
  cms-existing  move each of the 107 vehicles into its demo fleet: put the new enrollment
                row, update ``vehicles.fleetId``, delete the old enrollment rows. This empties
                six existing fleets (group6-7-prep.md G6-3, decision P1).
``--verify`` (read-only) checks every manifest VIN is in place and prints
``<n> new, <m> already enrolled`` (task 7.5 expects ``0 new, 4250 already enrolled``).
``--rollback PHASE`` returns the tables to their state before PHASE's first applied run, from
every run record of that phase in ``--state-dir`` (dry run unless ``--apply``). adp-dense rolls
back in two invocations: enrollment rows first, then, ``--settle-min`` minutes after that step
completed, the vehicle rows (the DMS publisher and the ADP transformer resolve each enrollment
REMOVE's VIN from the vehicle row). cms-existing restores each vehicle from the latest backup
taken before this script touched it; a vehicle someone has since moved to another fleet is left
as it is and counted only if its enrollment rows match that state: one row under its current
fleet, or none when it has no fleet or its vehicle row is gone (otherwise the run refuses).

Safety:
* ``--stage`` accepts only ``staging``; ``--account-id`` is required and the STS caller
  account must match before any other call, in dry run too.
* Dry run is the default. Every client is built from a session carrying this script's guard
  (installed before the first client), which refuses every write in dry run and, under
  ``--apply``, admits only the exact ``PutItem`` / ``UpdateItem`` / ``DeleteItem`` /
  ``CreateBackup`` parameter sets this run planned (compared as whole dicts), plus Athena
  ``StartQueryExecution`` for this script's own ``SELECT`` statements on one workgroup in both
  modes. (``readonly_guard``'s process guard is not used: it refuses Athena
  ``StartQueryExecution``, which the dimension read needs.)
* ``--apply`` needs one ``--phase``, ``--expected-manifest-sha256`` (the dry run prints it) and,
  for adp-dense / cms-existing, ``--gates-met``: the operator's assertion that the safety-alerts
  and Fleet Intelligence scale gates hold (FI fails above 999 fleet vehicles until G6-2 is fixed)
  and the ADP pipeline is live. It refuses unless point-in-time recovery is ENABLED on the
  three tables, every stream reader on them is a known one, and (for adp-dense /
  cms-existing) the four fleet rows exist; then takes an on-demand backup of each table and
  waits for AVAILABLE, and writes a write-once run record before the first data write.
* Every put is conditional (key absent); updates and deletes are conditional on the values
  read at plan time. Any conditional failure or error stops the run (exit 1) rather than being
  re-read: a re-run re-plans from live state, so it resumes where the first stopped.
* Fleet-enrollment rows are identified by their key (``PK=FLEET#…``, ``SK=VEHICLE#…``); a row
  whose ``fleetId``/``vehicleId`` attributes disagree with its key is refused, not touched.
  The dry run also runs the PITR and stream-reader checks and prints what ``--apply`` would
  refuse.

State: ``--state-dir`` (default ``~/.cms-demo-fleets/staging``, mode 0700, outside every temp
dir and any git checkout; an existing dir with another mode is refused). Dry runs write nothing there. Output names vehicles by ``sha256(vin)[:8]``.

Usage::

    PY=~/connected-mobility-guidance-on-aws/.venv/bin/python
    $PY deployment/scripts/enroll_demo_fleets_stage1.py --stage staging --account-id <id>
    SHA=<manifest sha256 printed by the dry run>
    $PY ... --apply --phase fleets --expected-manifest-sha256 $SHA
    $PY ... --apply --phase adp-dense --expected-manifest-sha256 $SHA --gates-met
    $PY ... --apply --phase cms-existing --expected-manifest-sha256 $SHA --gates-met  # after P1
    $PY ... --verify
    $PY ... --rollback adp-dense [--apply --expected-manifest-sha256 $SHA]

Exit codes: 0 done (or nothing to do); 1 a write or check failed; 2 refused before writing.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import os
import re
import stat
import sys
import tempfile
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from decimal import Decimal
from pathlib import Path
from typing import Any, Callable, Optional

import boto3
from botocore.exceptions import BotoCoreError, ClientError
from vehicle_starting_facts import derive_starting_facts as _derive_starting_facts, body_type_to_vehicle_type as _bttovt
from _lib.model_check import ModelNotActive, require_active_model  # noqa: E402  spec 2026-12-07-retire-cms-fleet-model D2

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

REGION_CMS = "us-west-2"
REGION_ADP = "us-east-1"
DEFAULT_WORKGROUP = "cms-staging-analytics"
PHASES = ("fleets", "adp-dense", "cms-existing")

SOURCE_ADP = "adp-dense"
SOURCE_CMS = "cms-existing"
SLUG_COUNTS = {
    "demo-rental-carshare": 3000,
    "demo-lastmile-delivery": 800,
    "demo-field-service": 300,
    "demo-city-public": 150,
}
SOURCE_COUNTS = {SOURCE_ADP: 4143, SOURCE_CMS: 107}
TOTAL = 4250

#: Spec D9 table: name and type per fleet.
FLEETS = {
    "demo-rental-carshare": ("Rental / car share", "rental"),
    "demo-lastmile-delivery": ("Last-mile delivery", "delivery"),
    "demo-field-service": ("Field service", "field"),
    "demo-city-public": ("City / public sector", "public"),
}
FLEET_DATA_SOURCE = "vehicle-telemetry"

#: Onboard (FWE) Meridian model lines (seed_demo_population.py); Mistral is cloud-only.
ONBOARD_MODELS = frozenset({"Azimuth", "Windrose", "Trailwind", "Crestwind", "Zephyr", "Sirocco"})
#: ``make`` values the ADP dimension may carry; CMS rows always say ``Meridian`` because the
#: ADP transformer admits only ``make.lower() == 'meridian'`` (group6-7-prep.md G6-4).
DIMENSION_MAKES = frozenset({"Meridian", "Meridian Motors"})
CMS_MAKE = "Meridian"

#: Stream readers on the three tables that may see these writes (group6-7-prep.md G6-3).
KNOWN_READER_PREFIXES = (
    "adp-{stage}-foundation-cms-ingest-transformer",
    "cms-{stage}-subscriptions-availability-listener",
    "cms-{stage}-storage-FleetMembershipPublisher",
)

_VIN_RE = re.compile(r"[A-HJ-NPR-Z0-9]{17}")
_ACCOUNT_RE = re.compile(r"[0-9]{12}")
_READ_PREFIXES = ("Describe", "Get", "List", "Scan", "Query", "BatchGet")
_STS_CREDENTIAL_OPS = ("AssumeRole", "AssumeRoleWithWebIdentity", "AssumeRoleWithSAML")
_WRITE_OPS = ("PutItem", "UpdateItem", "DeleteItem", "CreateBackup")
_ATHENA_CHUNK = 1000


class Refused(Exception):
    """A precondition failed before any write (exit 2)."""


class Stopped(Exception):
    """A write failed or met a conditional failure; the run stopped (exit 1)."""


def vdig(s: str) -> str:
    return hashlib.sha256((s or "").encode()).hexdigest()[:8]


def tables(stage: str) -> dict[str, str]:
    return {
        "vehicles": f"cms-{stage}-storage-vehicles",
        "fleets": f"cms-{stage}-storage-fleets",
        "enrollment": f"cms-{stage}-storage-fleet-enrollment",
        "manifest": f"cms-{stage}-model-manifest",
    }


# ---------------------------------------------------------------------------
# Manifest
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class Row:
    vin: str
    slug: str
    source: str


def load_manifest(path: Path) -> list[Row]:
    rows: list[Row] = []
    seen: set[str] = set()
    for n, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
        if not line.strip():
            continue
        parts = line.split("\t")
        if len(parts) != 3:
            raise Refused(f"manifest line {n}: expected vin<TAB>fleet_slug<TAB>source")
        vin, slug, source = parts
        if not _VIN_RE.fullmatch(vin) or not vin.startswith("MRD"):
            raise Refused(f"manifest line {n}: not an ISO 3779 MRD VIN")
        if slug not in SLUG_COUNTS:
            raise Refused(f"manifest line {n}: unknown fleet slug {slug!r}")
        if source not in SOURCE_COUNTS:
            raise Refused(f"manifest line {n}: unknown source {source!r}")
        if vin in seen:
            raise Refused(f"manifest line {n}: duplicate VIN {vdig(vin)}")
        seen.add(vin)
        rows.append(Row(vin, slug, source))
    if len(rows) != TOTAL:
        raise Refused(f"manifest has {len(rows)} rows, expected {TOTAL}")
    for slug, want in SLUG_COUNTS.items():
        got = sum(1 for r in rows if r.slug == slug)
        if got != want:
            raise Refused(f"manifest {slug}: {got} rows, expected {want}")
    for src, want in SOURCE_COUNTS.items():
        got = sum(1 for r in rows if r.source == src)
        if got != want:
            raise Refused(f"manifest {src}: {got} rows, expected {want}")
    return rows


# ---------------------------------------------------------------------------
# Items (DynamoDB AttributeValue form)
# ---------------------------------------------------------------------------


def _s(v: str) -> dict:
    return {"S": v}


def fleet_item(slug: str, ts: str) -> dict:
    name, ftype = FLEETS[slug]
    return {
        "fleetId": _s(slug), "name": _s(name), "fleetName": _s(name), "fleetType": _s(ftype),
        "description": _s(f"Stage 1 demo fleet: {name.lower()}"),
        "status": _s("active"), "tenantType": _s("external"),
        "data_source": _s(FLEET_DATA_SOURCE), "createdAt": _s(ts), "updatedAt": _s(ts),
    }


def vehicle_item(row: Row, dim: dict, manifest: dict, ts: str) -> dict:
    """The new CMS vehicle row for an ``adp-dense`` VIN. Refuses data it can't map."""
    if dim.get("vin") != row.vin:
        raise Refused(f"{vdig(row.vin)}: dimension row is for another VIN")
    if dim.get("make") not in DIMENSION_MAKES:
        raise Refused(f"{vdig(row.vin)}: dimension make {dim.get('make')!r} is not Meridian")
    model = dim.get("model") or ""
    if model not in ONBOARD_MODELS:
        raise Refused(f"{vdig(row.vin)}: model {model!r} is not an onboard Meridian line")
    try:
        year = int(dim.get("model_year") or "")
    except ValueError:
        raise Refused(f"{vdig(row.vin)}: model year {dim.get('model_year')!r}") from None
    in_service = dim.get("in_service_date") or ""
    if not re.fullmatch(r"\d{4}-\d{2}-\d{2}", in_service):
        raise Refused(f"{vdig(row.vin)}: in-service date {in_service!r}")
    powertrain = dim.get("powertrain_type") or ""
    if not re.fullmatch(r"[a-z_-]{1,32}", powertrain):
        raise Refused(f"{vdig(row.vin)}: powertrain {powertrain!r}")
    caps = manifest.get("telemetryCapability")
    if caps is not None and "onboard-fwe" not in caps:
        raise Refused(f"model {model}: manifest telemetryCapability lacks onboard-fwe")
    if not manifest.get("vehicleType"):
        raise Refused(f"model {model}: manifest has no vehicleType")
    if not manifest.get("decoderManifestRef"):
        # main_api refuses a vehicle-telemetry vehicle whose model has no decoder manifest
        raise Refused(f"model {model}: manifest has no decoderManifestRef")
    item = {
        "vehicleId": _s(row.vin), "vin": _s(row.vin), "make": _s(CMS_MAKE), "model": _s(model),
        "year": {"N": str(year)}, "fuelType": _s(powertrain), "purchaseDate": _s(in_service),
        "modelManifestName": _s(f"MERIDIAN-{model.upper()}"), "modelManifestVersion": _s(str(manifest.get("modelManifestVersion") or "1")),
        "fleetId": _s(row.slug), "dataSource": _s("vehicle-telemetry"), "producer": _s("meridian"),
        "status": _s("active"), "connectionStatus": _s("disconnected"),
        "enrollmentStatus": _s("ACTIVE"), "isDemoVehicle": {"BOOL": True},
        "vehicleEnvironment": _s("demo"), "tenantType": _s("external"),
        "telemetryTier": _s("standard"), "createdAt": _s(ts), "updatedAt": _s(ts),
        "vehicleType": _s(str(manifest["vehicleType"])),
    }
    return item


def enrollment_item(slug: str, vehicle_id: str, ts: str) -> dict:
    return {"PK": _s(f"FLEET#{slug}"), "SK": _s(f"VEHICLE#{vehicle_id}"), "fleetId": _s(slug),
            "vehicleId": _s(vehicle_id), "enrolledAt": _s(ts)}


def _plain(av: Any) -> Any:
    if not isinstance(av, dict) or len(av) != 1:
        return av
    (t, v), = av.items()
    if t in ("S", "N", "BOOL"):
        return v
    if t == "NULL":
        return None
    if t == "L":
        return [_plain(x) for x in v]
    if t == "SS":
        return list(v)
    return v


def plain(item: Optional[dict]) -> dict:
    return {k: _plain(v) for k, v in (item or {}).items()}


# ---------------------------------------------------------------------------
# Plan and guard
# ---------------------------------------------------------------------------


def canon(params: dict) -> str:
    return json.dumps(params, sort_keys=True, separators=(",", ":"))


@dataclass
class Write:
    op: str        # PutItem | UpdateItem | DeleteItem
    params: dict   # exactly what is passed to the client
    label: str     # what it is, for output (digests only)


@dataclass
class Plan:
    writes: list[Write] = field(default_factory=list)
    backups: list[dict] = field(default_factory=list)   # CreateBackup params
    counts: dict[str, int] = field(default_factory=dict)
    restore: list[dict] = field(default_factory=list)   # cms-existing: pre-move state
    vins_put: list[str] = field(default_factory=list)   # adp-dense: vehicle rows this run puts
    fleets_put: list[str] = field(default_factory=list)  # fleets: rows this run puts
    step: str = ""                                      # rollback step
    # starting_facts_writes: separate from plan.writes so existing assertions on
    # plan.writes table sequence and count are unchanged (spec § D1 follow-up update).
    starting_facts_writes: list[Write] = field(default_factory=list)

    def add(self, op: str, params: dict, label: str) -> None:
        self.writes.append(Write(op, params, label))

    def admitted(self) -> dict[str, set[str]]:
        out: dict[str, set[str]] = {op: set() for op in _WRITE_OPS}
        for w in self.writes:
            out[w.op].add(canon(w.params))
        for b in self.backups:
            out["CreateBackup"].add(canon(b))
        return out


@dataclass
class GuardState:
    apply: bool
    workgroup: str
    allowed_sql: set[str] = field(default_factory=set)
    armed: dict[str, set[str]] = field(default_factory=lambda: {op: set() for op in _WRITE_OPS})


def install_guard(session: Any, state: GuardState) -> None:
    """Register the guard on ``session``; build every client after this.

    Writes are admitted only under ``apply`` and only when the whole parameter dict equals
    one this run armed (``state.armed``, filled from the plan just before executing it).
    """
    ev = session.events

    def _before_call(model, **_kw):
        svc, name = model.service_model.service_name, model.name
        if name.startswith(_READ_PREFIXES):
            return
        if svc == "sts" and name in _STS_CREDENTIAL_OPS:
            return
        if svc == "athena" and name == "StartQueryExecution":
            return  # checked at parameter build
        if state.apply and svc == "dynamodb" and name in _WRITE_OPS:
            return  # checked at parameter build
        raise RuntimeError(f"ReadOnlyViolation: refused {svc}:{name}" + ("" if state.apply else " (dry run)"))

    def _check_athena(params, **_kw):
        if set(params) - {"QueryString", "WorkGroup", "ClientRequestToken"}:
            raise RuntimeError(f"ReadOnlyViolation: StartQueryExecution parameters {sorted(params)}")
        if params.get("WorkGroup") != state.workgroup:
            raise RuntimeError("ReadOnlyViolation: StartQueryExecution workgroup")
        if params.get("QueryString") not in state.allowed_sql:
            raise RuntimeError("ReadOnlyViolation: StartQueryExecution statement not allowlisted")

    def _checker(op):
        def _check(params, **_kw):
            if not state.apply or canon(params) not in state.armed[op]:
                raise RuntimeError(f"ReadOnlyViolation: {op} not in this run's plan")
        return _check

    ev.register_first("before-call.*.*", _before_call)
    ev.register_first("before-parameter-build.athena.StartQueryExecution", _check_athena)
    for op in _WRITE_OPS:
        ev.register_first(f"before-parameter-build.dynamodb.{op}", _checker(op))


# ---------------------------------------------------------------------------
# Reads
# ---------------------------------------------------------------------------


def _pages(fn: Callable, kwargs: dict) -> list[dict]:
    items: list[dict] = []
    while True:
        page = fn(**kwargs)
        items.extend(page.get("Items", []))
        last = page.get("LastEvaluatedKey")
        if not last:
            return items
        kwargs = {**kwargs, "ExclusiveStartKey": last}


def scan_all(ddb, table: str, projection: Optional[str] = None, names: Optional[dict] = None) -> list[dict]:
    kw: dict = {"TableName": table, "ConsistentRead": True}
    if projection:
        kw["ProjectionExpression"] = projection
        kw["ExpressionAttributeNames"] = names or {}
    return _pages(ddb.scan, kw)


def run_athena(athena, sql: str, workgroup: str, *, sleep=time.sleep, max_polls: int = 300) -> list[dict]:
    qid = athena.start_query_execution(QueryString=sql, WorkGroup=workgroup)["QueryExecutionId"]
    for _ in range(max_polls):
        st = athena.get_query_execution(QueryExecutionId=qid)["QueryExecution"]["Status"]
        if st["State"] in ("SUCCEEDED", "FAILED", "CANCELLED"):
            break
        sleep(2)
    else:
        raise Refused("Athena query still running after its poll budget")
    if st["State"] != "SUCCEEDED":
        raise Refused(f"Athena {st['State']}: {st.get('StateChangeReason', '')[:200]}")
    out: list[dict] = []
    header: Optional[list] = None
    for page in athena.get_paginator("get_query_results").paginate(QueryExecutionId=qid):
        rs = page["ResultSet"]["Rows"]
        if header is None:
            header = [c.get("VarCharValue") for c in rs[0]["Data"]]
            rs = rs[1:]
        out.extend(dict(zip(header, [c.get("VarCharValue") for c in r["Data"]])) for r in rs)
    return out


def dimension_sql(stage: str, vins: list[str]) -> str:
    for v in vins:
        if not _VIN_RE.fullmatch(v):
            raise Refused("refusing to interpolate a non-VIN value into SQL")
    lst = ", ".join(f"'{v}'" for v in vins)
    # LEFT JOIN with vehicle_identity to fetch battery_pack_kwh in one query.
    # Spec § D1: "Battery size and in-service date come from the ADP dimension rows."
    return (
        "SELECT v.vin, v.make, v.model, v.model_year, v.powertrain_type, v.in_service_date, "
        "vi.battery_pack_kwh "
        f"FROM adp_{stage}_dimensions.vins v "
        f"LEFT JOIN adp_{stage}_vehicle_identity.vehicle_identity vi ON v.vin = vi.vin "
        f"WHERE v.vin IN ({lst})"
    )


def fetch_dimensions(athena, stage: str, vins: list[str], gs: GuardState) -> dict[str, dict]:
    """Exactly one dimension row per VIN, or refuse."""
    rows: list[dict] = []
    for i in range(0, len(vins), _ATHENA_CHUNK):
        sql = dimension_sql(stage, vins[i:i + _ATHENA_CHUNK])
        gs.allowed_sql.add(sql)
        rows.extend(run_athena(athena, sql, gs.workgroup))
    by_vin: dict[str, dict] = {}
    for r in rows:
        if r.get("vin") in by_vin:
            raise Refused(f"{vdig(r['vin'])}: more than one dimension row")
        by_vin[r.get("vin")] = r
    missing = [v for v in vins if v not in by_vin]
    if missing:
        raise Refused(f"{len(missing)} VINs have no dimension row (first {vdig(missing[0])})")
    return by_vin


def fetch_manifests(ddb, stage: str, models: set[str]) -> dict[str, dict]:
    out = {}
    for model in sorted(models):
        key = f"MODEL#MERIDIAN-{model.upper()}"
        item = ddb.get_item(TableName=tables(stage)["manifest"],
                            Key={"pk": _s(f"{key}#1"), "sk": _s(key)}, ConsistentRead=True).get("Item")
        p = plain(item)
        if not item or str(p.get("status", "")).upper() != "ACTIVE":
            raise Refused(f"model manifest {key} missing or not ACTIVE")
        out[model] = p
    return out


@dataclass
class Enrollment:
    """One fleet-enrollment row. Its fleet and vehicle come from the key (``PK=FLEET#…``,
    ``SK=VEHICLE#…``); ``attrs_ok`` says whether the ``fleetId``/``vehicleId`` attributes agree."""
    fleet: str
    vid: str
    raw: dict
    attrs_ok: bool

    @property
    def plain(self) -> dict:
        return plain(self.raw)


@dataclass
class Live:
    """Consistent reads of the three tables (all small at stage 1: < 5,000 rows)."""
    vehicles: dict[str, dict]                 # vehicleId -> plain item
    by_vin: dict[str, list[str]]              # vin -> [vehicleId]
    enrollment: dict[str, list[Enrollment]]   # vehicleId (from SK) -> rows
    fleets: dict[str, dict]                   # fleetId -> plain item


def _enrollment(raw: dict) -> Enrollment:
    p = plain(raw)
    pk, sk = str(p.get("PK", "")), str(p.get("SK", ""))
    if not (pk.startswith("FLEET#") and sk.startswith("VEHICLE#")):
        raise Refused("a fleet-enrollment row has a key that isn't FLEET#…/VEHICLE#…")
    fleet, vid = pk[len("FLEET#"):], sk[len("VEHICLE#"):]
    return Enrollment(fleet, vid, raw, p.get("fleetId") == fleet and p.get("vehicleId") == vid)


def read_live(ddb, stage: str) -> Live:
    t = tables(stage)
    vehicles = {plain(i)["vehicleId"]: plain(i) for i in scan_all(ddb, t["vehicles"])}
    by_vin: dict[str, list[str]] = {}
    for vid, v in vehicles.items():
        if v.get("vin"):
            by_vin.setdefault(v["vin"], []).append(vid)
    enrollment: dict[str, list[Enrollment]] = {}
    for i in scan_all(ddb, t["enrollment"]):
        en = _enrollment(i)
        enrollment.setdefault(en.vid, []).append(en)
    fleets = {plain(i)["fleetId"]: plain(i) for i in scan_all(ddb, t["fleets"])}
    return Live(vehicles, by_vin, enrollment, fleets)


# ---------------------------------------------------------------------------
# Planning
# ---------------------------------------------------------------------------

_PUT_VEHICLE = "attribute_not_exists(vehicleId)"
_PUT_ENROLLMENT = "attribute_not_exists(PK)"
_PUT_FLEET = "attribute_not_exists(fleetId)"


def _ddb_val(v: Any) -> dict:
    """Convert a scalar Python value to a DynamoDB attribute-value dict (CLIENT format)."""
    if isinstance(v, str):
        return {"S": v}
    if isinstance(v, Decimal):
        return {"N": str(v)}
    raise TypeError(f"_ddb_val: cannot convert {type(v).__name__} {v!r}")


def _sf_client_update_params(stage: str, vin: str, facts: dict) -> dict:
    """Build a DynamoDB CLIENT update_item param dict that writes startingFacts once.

    Mirrors write_starting_facts() (vehicle_starting_facts.py) but in CLIENT format
    (attribute-value dicts, TableName) for use in plan.starting_facts_writes / execute().
    ConditionExpression: attribute_not_exists(startingFacts) — write-once (spec § D1).
    Uses ExpressionAttributeNames aliases for every SET attribute so FakeDdb can resolve them.
    """
    cleaned = {k: v for k, v in facts.items() if v is not None}
    sf_map = {"M": {k: _ddb_val(v) for k, v in cleaned.items()}}

    update_parts = ["#sf = :sf"]
    names: dict[str, str] = {"#sf": "startingFacts"}
    values: dict[str, Any] = {":sf": sf_map}

    # Mirror top-level fields to match the startingFacts values (spec § D1).
    # N-W1 fix: explicit mapping via body_type_to_vehicle_type ("suv" → "SUV", not "Suv").
    _body = facts.get("bodyType")
    _mirrors = [
        ("make",         "#mk",  ":mk",  facts.get("make")),
        ("model",        "#mdl", ":mdl", facts.get("model")),
        ("vehicleType",  "#vt",  ":vt",  _bttovt(_body)),
        ("fuelType",     "#ft",  ":ft",  facts.get("powertrain")),
        ("year",         "#yr",  ":yr",  facts.get("modelYear")),
        ("purchaseDate", "#pd",  ":pd",  facts.get("inServiceDate")),
    ]
    for attr, nk, vk, val in _mirrors:
        if val is not None:
            update_parts.append(f"{nk} = {vk}")
            names[nk] = attr
            values[vk] = _ddb_val(val)

    return {
        "TableName":                  tables(stage)["vehicles"],
        "Key":                        {"vehicleId": {"S": vin}},
        "UpdateExpression":           "SET " + ", ".join(update_parts),
        "ConditionExpression":        "attribute_not_exists(startingFacts)",
        "ExpressionAttributeNames":   names,
        "ExpressionAttributeValues":  values,
    }


def _delete_enrollment(stage: str, en: Enrollment, label: str) -> Write:
    """A conditional delete of one enrollment row; refuses a row whose attributes disagree
    with its key (it can't be conditioned safely)."""
    if not en.attrs_ok:
        raise Refused(f"{label}: an enrollment row's fleetId/vehicleId don't match its key")
    return Write("DeleteItem", {"TableName": tables(stage)["enrollment"],
                                "Key": {"PK": en.raw["PK"], "SK": en.raw["SK"]},
                                "ConditionExpression": "#vid = :vid AND #f = :f",
                                "ExpressionAttributeNames": {"#vid": "vehicleId", "#f": "fleetId"},
                                "ExpressionAttributeValues": {":vid": _s(en.vid), ":f": _s(en.fleet)}},
                 label)


def plan_fleets(stage: str, live: Live, ts: str, plan: Plan) -> None:
    new = already = 0
    for slug in sorted(SLUG_COUNTS):
        want = fleet_item(slug, ts)
        have = live.fleets.get(slug)
        if have is None:
            plan.add("PutItem", {"TableName": tables(stage)["fleets"], "Item": want,
                                 "ConditionExpression": _PUT_FLEET}, f"fleet {slug}")
            plan.fleets_put.append(slug)
            new += 1
        elif all(have.get(k) == _plain(want[k]) for k in ("fleetType", "data_source")):
            already += 1
        else:
            raise Refused(f"fleet {slug} exists with another fleetType/data_source")
    plan.counts.update({"fleets_new": new, "fleets_already": already})


def plan_adp_dense(stage: str, rows: list[Row], live: Live, dims: dict[str, dict],
                   manifests: dict[str, dict], ts: str, plan: Plan) -> None:
    t = tables(stage)
    vehicle_puts, enrollment_puts = [], []
    new = already = not_in_service = 0
    today = datetime.now(timezone.utc).date().isoformat()
    for r in (r for r in rows if r.source == SOURCE_ADP):
        d = dims[r.vin]
        want = vehicle_item(r, d, manifests.get(d.get("model"), {}), ts)
        if d["in_service_date"] > today:
            not_in_service += 1
        holders = live.by_vin.get(r.vin, [])
        have = live.vehicles.get(r.vin)
        if holders not in ([], [r.vin]) or (have is not None and holders != [r.vin]):
            raise Refused(f"{vdig(r.vin)}: CMS already holds this VIN or vehicleId elsewhere")
        if have is None:
            vehicle_puts.append(Write("PutItem", {"TableName": t["vehicles"], "Item": want,
                                                  "ConditionExpression": _PUT_VEHICLE}, f"vehicle {vdig(r.vin)}"))
        elif (have.get("vin"), have.get("make"), have.get("fleetId")) != (r.vin, CMS_MAKE, r.slug):
            raise Refused(f"{vdig(r.vin)}: existing vehicle row differs from the plan")
        ens = live.enrollment.get(r.vin, [])
        if not ens:
            enrollment_puts.append(Write("PutItem", {"TableName": t["enrollment"],
                                                     "Item": enrollment_item(r.slug, r.vin, ts),
                                                     "ConditionExpression": _PUT_ENROLLMENT},
                                         f"enrollment {vdig(r.vin)}"))
        elif [e.fleet for e in ens] != [r.slug] or not ens[0].attrs_ok:
            raise Refused(f"{vdig(r.vin)}: enrolled in another fleet, or a malformed enrollment row")
        if have is not None and ens:
            already += 1
        else:
            new += 1
        # Starting facts: write only for cars this run creates (W1 decision: existing
        # cars without startingFacts go through the correction script in 7.1, which has
        # a backup, a rate limit and the pause window).  Spec § D1: written once.
        if have is None:
            raw_kwh = d.get("battery_pack_kwh") or ""
            vi_data = {
                "battery_pack_kwh": Decimal(raw_kwh) if raw_kwh else None,
                "in_service_date": d.get("in_service_date") or None,
            }
            _raw_yr = d.get("model_year") or None   # absent/empty → None, never Decimal("0")
            row_plain = {
                "vehicleId": r.vin, "vin": r.vin,
                "make": CMS_MAKE, "model": d.get("model") or None,
                "year": Decimal(_raw_yr) if _raw_yr else None,
                "purchaseDate": d.get("in_service_date") or None,
            }
            facts = _derive_starting_facts(row_plain, vehicle_identity=vi_data)
            params = _sf_client_update_params(stage, r.vin, facts)
            plan.starting_facts_writes.append(Write("UpdateItem", params, f"startingFacts {vdig(r.vin)}"))
    plan.writes.extend(vehicle_puts + enrollment_puts)
    plan.vins_put.extend(w.params["Item"]["vehicleId"]["S"] for w in vehicle_puts)
    plan.counts.update({"adp_new": new, "adp_already": already, "adp_not_in_service": not_in_service,
                        "vehicle_puts": len(vehicle_puts), "enrollment_puts": len(enrollment_puts),
                        "starting_facts_writes": len(plan.starting_facts_writes)})


def plan_cms_existing(stage: str, rows: list[Row], live: Live, ts: str, plan: Plan) -> None:
    t = tables(stage)
    new = already = ds_missing = ds_other = 0
    for r in (r for r in rows if r.source == SOURCE_CMS):
        holders = live.by_vin.get(r.vin, [])
        if len(holders) != 1:
            raise Refused(f"{vdig(r.vin)}: {len(holders)} CMS vehicle rows carry this VIN, expected 1")
        vid = holders[0]
        veh = live.vehicles[vid]
        old = veh.get("fleetId")
        ens = live.enrollment.get(vid, [])
        label = vdig(r.vin)
        if old == r.slug and [e.fleet for e in ens] == [r.slug] and ens[0].attrs_ok:
            already += 1
            continue
        new += 1
        if veh.get("dataSource") is None:
            ds_missing += 1
        elif veh.get("dataSource") != FLEET_DATA_SOURCE:
            ds_other += 1
        plan.restore.append({"digest": label, "vehicleId": vid, "fleetId": old,
                             "enrollment_raw": [e.raw for e in ens]})
        if r.slug not in [e.fleet for e in ens]:
            plan.add("PutItem", {"TableName": t["enrollment"], "Item": enrollment_item(r.slug, vid, ts),
                                 "ConditionExpression": _PUT_ENROLLMENT}, f"move {label}: new enrollment")
        if old != r.slug:
            cond = "#f = :old AND #v = :vin" if old is not None else "attribute_not_exists(#f) AND #v = :vin"
            values = {":new": _s(r.slug), ":ts": _s(ts), ":vin": _s(r.vin)}
            if old is not None:
                values[":old"] = _s(old)
            plan.add("UpdateItem", {"TableName": t["vehicles"], "Key": {"vehicleId": _s(vid)},
                                    "UpdateExpression": "SET #f = :new, #u = :ts",
                                    "ConditionExpression": cond,
                                    "ExpressionAttributeNames": {"#f": "fleetId", "#u": "updatedAt", "#v": "vin"},
                                    "ExpressionAttributeValues": values}, f"move {label}: vehicles.fleetId")
        for e in ens:
            if e.fleet == r.slug:
                if not e.attrs_ok:
                    raise Refused(f"{label}: the target fleet's enrollment row is malformed")
                continue
            plan.writes.append(_delete_enrollment(stage, e, f"move {label}: old enrollment"))
    plan.counts.update({"cms_new": new, "cms_already": already,
                        "cms_moving_without_dataSource": ds_missing,
                        "cms_moving_with_another_dataSource": ds_other})


# ---------------------------------------------------------------------------
# Rollback (by phase, from every applied run record of that phase)
# ---------------------------------------------------------------------------


def load_records(state_dir: Path, stage: str, kind: str, phase: str) -> list[dict]:
    out = []
    for p in sorted(state_dir.glob(f"run-*-{kind}-{phase}*.json")):
        if p.name.endswith(".done.json"):
            continue
        doc = json.loads(p.read_text(encoding="utf-8"))
        if doc.get("applied") is True and doc.get("stage") == stage and doc.get("kind") == kind \
                and doc.get("phase") == phase:
            done = p.with_name(p.stem + ".done.json")
            if done.exists():
                doc["_completed_at"] = json.loads(done.read_text(encoding="utf-8")).get("completed_at")
            out.append(doc)
    return sorted(out, key=lambda d: d["ts"])


def plan_rollback(stage: str, phase: str, records: list[dict], rollbacks: list[dict], live: Live,
                  ts: str, plan: Plan, *, now: datetime, settle_min: float) -> None:
    """Return the tables to their state before the phase's first applied run.

    adp-dense runs in two steps: enrollment rows first; vehicle rows only after no enrollment
    row of a script-created vehicle is left and ``settle_min`` minutes have passed since the
    enrollment step, so the DMS publisher and the ADP transformer can still resolve each
    enrollment REMOVE's VIN from its vehicle row.
    """
    t = tables(stage)
    if not records:
        raise Refused(f"no applied {phase} run records in the state dir")
    run_ts = {r["ts"] for r in records}
    plan.step = "all"
    if phase == "adp-dense":
        put_vins = {v for r in records for v in r.get("vins_put", [])}
        mine = {vid for vid in put_vins
                if vid in live.vehicles and live.vehicles[vid].get("createdAt") in run_ts}
        ens = [e for vid in sorted(mine) for e in live.enrollment.get(vid, [])]
        if ens:
            plan.step = "enrollment"
            for e in ens:
                plan.writes.append(_delete_enrollment(stage, e, f"rollback enrollment {vdig(e.vid)}"))
            return
        done = [r for r in rollbacks if r.get("step") == "enrollment"]
        if done:
            # from the enrollment step's completion when recorded, else from its start
            since = done[-1].get("_completed_at") or done[-1]["ts"]
            age = (now - datetime.strptime(since, "%Y-%m-%dT%H:%M:%S.%fZ")
                   .replace(tzinfo=timezone.utc)).total_seconds() / 60
            if age < settle_min:
                raise Refused(f"enrollment rows were deleted {age:.1f} min ago; wait {settle_min} min "
                              "so stream readers resolve their VINs, then re-run")
        plan.step = "vehicles"
        for vid in sorted(mine):
            plan.add("DeleteItem", {"TableName": t["vehicles"], "Key": {"vehicleId": _s(vid)},
                                    "ConditionExpression": "#c = :c AND #v = :vin",
                                    "ExpressionAttributeNames": {"#c": "createdAt", "#v": "vin"},
                                    "ExpressionAttributeValues": {":c": _s(live.vehicles[vid]["createdAt"]),
                                                                  ":vin": _s(vid)}},
                     f"rollback vehicle {vdig(vid)}")
    elif phase == "fleets":
        put = {s for r in records for s in r.get("fleets_put", [])}
        for slug in sorted(put):
            f = live.fleets.get(slug)
            if not f or f.get("createdAt") not in run_ts:
                continue
            named = any(v.get("fleetId") == slug for v in live.vehicles.values()) or \
                any(e.fleet == slug for es in live.enrollment.values() for e in es)
            if named:
                raise Refused(f"fleet {slug} still has vehicles or enrollments; roll those back first")
            plan.add("DeleteItem", {"TableName": t["fleets"], "Key": {"fleetId": _s(slug)},
                                    "ConditionExpression": "#c = :c",
                                    "ExpressionAttributeNames": {"#c": "createdAt"},
                                    "ExpressionAttributeValues": {":c": _s(f["createdAt"])}},
                     f"rollback fleet {slug}")
    elif phase == "cms-existing":
        # Per vehicle, the latest backed-up state from before this script touched it (neither
        # its fleetId nor any enrollment row in a demo fleet); an operator's change made between
        # runs to a vehicle the earlier run never reached is then kept. Earliest as a fallback.
        chosen: dict[str, dict] = {}
        for r in records:
            for rec in r.get("restore", []):
                vid = rec["vehicleId"]
                untouched = rec["fleetId"] not in SLUG_COUNTS and not any(
                    plain(x)["PK"][len("FLEET#"):] in SLUG_COUNTS for x in rec["enrollment_raw"])
                if vid not in chosen or untouched:
                    chosen[vid] = rec
        skipped: list[str] = []
        no_fleet_row = 0
        for vid, rec in sorted(chosen.items()):
            label = rec["digest"]
            old = rec["fleetId"]
            backed = {(plain(x)["PK"], plain(x)["SK"]) for x in rec["enrollment_raw"]}
            current = live.enrollment.get(vid, [])
            have = {(e.raw["PK"]["S"], e.raw["SK"]["S"]) for e in current}
            cur = (live.vehicles.get(vid) or {}).get("fleetId")
            if cur != old and cur not in SLUG_COUNTS:
                # Someone else has moved it on (another fleet, no fleet, or the vehicle row gone).
                # Skip it only if its enrollment rows are exactly what that state implies: one row
                # under its current fleet, or none when it has no fleet. Anything else (e.g. a run
                # stopped between a move's update and delete, then an operator move) refuses.
                rows = sorted(str(e.fleet) for e in current)
                if rows != ([cur] if cur else []):          # an empty fleetId is no fleet
                    where = ("its vehicle row is gone" if vid not in live.vehicles
                             else f"it is now in {cur}" if cur else "it now has no fleet")
                    raise Refused(f"{label}: {where} (not a fleet this script set) but it has "
                                  f"{len(rows)} enrollment row(s) under {rows}; not touching it")
                skipped.append(label)      # nothing of this script's is left on it
                continue
            if old is not None and old not in live.fleets:
                no_fleet_row += 1
            for raw in rec["enrollment_raw"]:
                if (plain(raw)["PK"], plain(raw)["SK"]) not in have:
                    plan.add("PutItem", {"TableName": t["enrollment"], "Item": raw,
                                         "ConditionExpression": _PUT_ENROLLMENT},
                             f"rollback {label}: old enrollment")
            if cur != old:
                expr = "SET #f = :old, #u = :now" if old is not None else "SET #u = :now REMOVE #f"
                values = {":cur": _s(cur), ":now": _s(ts)}
                if old is not None:
                    values[":old"] = _s(old)
                plan.add("UpdateItem", {"TableName": t["vehicles"], "Key": {"vehicleId": _s(vid)},
                                        "UpdateExpression": expr, "ConditionExpression": "#f = :cur",
                                        "ExpressionAttributeNames": {"#f": "fleetId", "#u": "updatedAt"},
                                        "ExpressionAttributeValues": values}, f"rollback {label}: fleetId")
            for e in current:
                if e.fleet in SLUG_COUNTS and (e.raw["PK"]["S"], e.raw["SK"]["S"]) not in backed:
                    plan.writes.append(_delete_enrollment(stage, e, f"rollback {label}: demo enrollment"))
        plan.counts["rollback_skipped_moved_by_others"] = len(skipped)
        plan.counts["rollback_restored_into_a_fleet_without_a_fleets_row"] = no_fleet_row
        for label in skipped:
            print(f"  skipped {label}: moved on since (another fleet, no fleet, or deleted); left as it is",
                  flush=True)
    else:
        raise Refused(f"unknown phase {phase!r}")


# ---------------------------------------------------------------------------
# Preflight, backups, records, execution
# ---------------------------------------------------------------------------


def check_pitr(ddb, stage: str) -> list[str]:
    """Tables without point-in-time recovery ENABLED (empty = fine)."""
    bad = []
    for key in ("vehicles", "fleets", "enrollment"):
        table = tables(stage)[key]
        st = (ddb.describe_continuous_backups(TableName=table)["ContinuousBackupsDescription"]
              .get("PointInTimeRecoveryDescription", {}).get("PointInTimeRecoveryStatus"))
        if st != "ENABLED":
            bad.append(f"{table}: point-in-time recovery is {st}")
    return bad


def check_readers(ddb, lam, stage: str) -> tuple[list[str], list[str]]:
    """``(readers, unknown readers)`` of the three tables' streams."""
    known = tuple(p.format(stage=stage) for p in KNOWN_READER_PREFIXES)
    names: list[str] = []
    unknown: list[str] = []
    for key in ("vehicles", "fleets", "enrollment"):
        table = tables(stage)[key]
        stream = ddb.describe_table(TableName=table)["Table"].get("LatestStreamArn")
        if not stream:
            continue
        for page in lam.get_paginator("list_event_source_mappings").paginate(EventSourceArn=stream):
            for m in page.get("EventSourceMappings", []):
                fn = m["FunctionArn"].split(":function:", 1)[-1]
                names.append(f"{key}:{fn}")
                if not fn.startswith(known):
                    unknown.append(f"{table}: {fn}")
    return names, unknown


def take_backups(ddb, stage: str, stamp: str, plan: Plan, gs: GuardState,
                 *, sleep=time.sleep, max_polls: int = 120) -> list[str]:
    arns = []
    for key in ("vehicles", "fleets", "enrollment"):
        params = {"TableName": tables(stage)[key], "BackupName": f"g6-enroll-{stamp}-{key}"}
        plan.backups.append(params)
        gs.armed["CreateBackup"].add(canon(params))
        arn = ddb.create_backup(**params)["BackupDetails"]["BackupArn"]
        for _ in range(max_polls):
            st = ddb.describe_backup(BackupArn=arn)["BackupDescription"]["BackupDetails"]["BackupStatus"]
            if st == "AVAILABLE":
                break
            sleep(5)
        else:
            raise Stopped(f"backup {params['BackupName']} not AVAILABLE")
        arns.append(arn)
    return arns


def _tmp_roots() -> set[Path]:
    roots = {Path("/tmp"), Path("/private/tmp"), Path("/var/tmp"), Path("/var/folders"),
             Path(tempfile.gettempdir())}
    return {r.resolve() for r in roots} | roots


def check_state_dir(path: Path) -> None:
    """Refuse a state dir under a temp dir or inside a git checkout, one that is your home,
    or an existing one whose mode isn't 0700."""
    resolved = path.expanduser().resolve()
    if any(resolved == r or r in resolved.parents for r in _tmp_roots()):
        raise Refused("--state-dir must not be under a temp dir (it holds the rollback state)")
    if resolved == Path.home().resolve():
        raise Refused("--state-dir must not be your home directory")
    for parent in [resolved, *resolved.parents]:
        if (parent / ".git").exists():
            raise Refused("--state-dir must be outside any git checkout")
    if resolved.exists() and stat.S_IMODE(resolved.stat().st_mode) != 0o700:
        raise Refused(f"--state-dir exists with mode {oct(stat.S_IMODE(resolved.stat().st_mode))}; "
                      "it must be 0700")


def write_once(path: Path, doc: dict) -> None:
    if not path.parent.exists():
        path.parent.mkdir(parents=True, mode=0o700)
    text = json.dumps(doc, indent=2, sort_keys=True)   # fails before any file exists
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


def execute(ddb, plan: Plan, gs: GuardState) -> int:
    """Run every write in order; stop at the first failure. Returns the count done."""
    for op in ("PutItem", "UpdateItem", "DeleteItem"):
        gs.armed[op] = {canon(w.params) for w in plan.writes if w.op == op}
    # Also arm the starting-facts UpdateItems (separate list, not in plan.writes).
    for w in plan.starting_facts_writes:
        gs.armed[w.op].add(canon(w.params))
    call = {"PutItem": ddb.put_item, "UpdateItem": ddb.update_item, "DeleteItem": ddb.delete_item}
    for done, w in enumerate(plan.writes):
        try:
            call[w.op](**w.params)
        except (ClientError, BotoCoreError, RuntimeError) as exc:
            code = exc.response["Error"]["Code"] if isinstance(exc, ClientError) else type(exc).__name__
            raise Stopped(f"{w.label}: {w.op} failed ({code}) after {done} of {len(plan.writes)} "
                          "writes; re-run to resume from live state") from None
    # Write startingFacts after all enrollment writes succeed.
    # CCF = already written (attribute_not_exists guard fires) — idempotent, not an error.
    sf_done = 0
    for w in plan.starting_facts_writes:
        try:
            call[w.op](**w.params)
            sf_done += 1
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                sf_done += 1   # already present — write-once property held
            else:
                code = exc.response["Error"]["Code"]
                raise Stopped(f"{w.label}: {w.op} failed ({code})") from None
        except (BotoCoreError, RuntimeError) as exc:
            raise Stopped(f"{w.label}: {w.op} failed ({type(exc).__name__})") from None
    return len(plan.writes) + sf_done


# ---------------------------------------------------------------------------
# Verify
# ---------------------------------------------------------------------------


def verify(rows: list[Row], live: Live) -> tuple[int, list[str]]:
    """``(vehicles fully in place, problems)``. Enrollment rows are counted by their key."""
    problems: list[str] = []
    for slug in SLUG_COUNTS:
        if slug not in live.fleets:
            problems.append(f"fleet row {slug} missing")
    ok = 0
    for r in rows:
        holders = live.by_vin.get(r.vin, [])
        if len(holders) != 1:
            problems.append(f"{vdig(r.vin)}: {len(holders)} vehicle rows")
            continue
        vid = holders[0]
        ens = live.enrollment.get(vid, [])
        if live.vehicles[vid].get("fleetId") != r.slug:
            problems.append(f"{vdig(r.vin)}: vehicles.fleetId is not {r.slug}")
        elif [e.fleet for e in ens] != [r.slug] or not ens[0].attrs_ok:
            problems.append(f"{vdig(r.vin)}: {len(ens)} enrollment rows, expected one well-formed row under {r.slug}")
        else:
            ok += 1
    for slug, want in SLUG_COUNTS.items():
        nv = sum(1 for v in live.vehicles.values() if v.get("fleetId") == slug)
        ne = sum(1 for es in live.enrollment.values() for e in es if e.fleet == slug)
        print(f"  {slug}: vehicles {nv}, enrollment rows {ne} (manifest {want})", flush=True)
        if nv != want or ne != want:
            problems.append(f"{slug}: vehicles {nv} / enrollment {ne}, expected {want}")
    return ok, problems


# ---------------------------------------------------------------------------
# Main
# ---------------------------------------------------------------------------

_DEFAULT_MANIFEST = (Path(__file__).resolve().parents[3] / "automotive-data-platform-on-aws" /
                     "platform-foundation" / "source" / "data-products" /
                     "cohort-vins-demo-fleets-stage1.txt")

#: What an operator asserts with ``--gates-met`` before enrolling vehicles (group6-7-prep.md).
GATES = ("safety-alerts page under 3 s at 3,000 vehicles (met 2026-10-04)",
         "Fleet Intelligence handles more than 999 fleet vehicles (G6-2), measured at 4,250",
         "the ADP cms_ingest pipeline is live (Group 4)")


def parse_args(argv: Optional[list[str]] = None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--stage", required=True, choices=("staging",))
    p.add_argument("--account-id", required=True)
    p.add_argument("--manifest", type=Path, default=_DEFAULT_MANIFEST)
    p.add_argument("--expected-manifest-sha256", default=None)
    p.add_argument("--phase", choices=PHASES, default=None)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--verify", action="store_true")
    p.add_argument("--rollback", choices=PHASES, default=None, metavar="PHASE",
                   help="undo every applied run of PHASE (dry run unless --apply)")
    p.add_argument("--settle-min", type=float, default=10.0,
                   help="adp-dense rollback: minutes between deleting enrollments and vehicles")
    p.add_argument("--gates-met", action="store_true",
                   help="assert, for --apply of adp-dense or cms-existing: " + "; ".join(GATES))
    p.add_argument("--state-dir", type=Path, default=Path.home() / ".cms-demo-fleets" / "staging")
    p.add_argument("--workgroup", default=DEFAULT_WORKGROUP)
    a = p.parse_args(argv)
    if not _ACCOUNT_RE.fullmatch(a.account_id):
        p.error("--account-id must be 12 digits")
    if a.verify and (a.apply or a.phase or a.rollback):
        p.error("--verify is read-only and takes no --apply/--phase/--rollback")
    if a.rollback and a.phase:
        p.error("--rollback names its own phase")
    if a.apply and not a.rollback and a.phase is None:
        p.error("--apply needs one --phase")
    if a.apply and not a.expected_manifest_sha256:
        p.error("--apply needs --expected-manifest-sha256 (printed by the dry run)")
    if a.apply and a.phase in ("adp-dense", "cms-existing") and not a.gates_met:
        p.error("--apply --phase %s needs --gates-met: %s" % (a.phase, "; ".join(GATES)))
    return a


def main(argv: Optional[list[str]] = None, *, session_factory=boto3.Session,
         now: Callable[[], datetime] = lambda: datetime.now(timezone.utc),
         model_manifest_table=None) -> int:
    args = parse_args(argv)
    gs = GuardState(apply=args.apply, workgroup=args.workgroup)
    west = session_factory(region_name=REGION_CMS)
    east = session_factory(region_name=REGION_ADP)
    for s in (west, east):
        install_guard(s, gs)
    sts, ddb, lam = west.client("sts"), west.client("dynamodb"), west.client("lambda")
    athena = east.client("athena")
    t0 = now()
    ts = t0.strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    stamp = t0.strftime("%Y%m%dT%H%M%S%fZ")
    label = args.phase or (f"rollback {args.rollback}" if args.rollback else "all")
    mode = "APPLY" if args.apply else ("VERIFY" if args.verify else "DRY RUN")
    print(f"[{mode}] {ts} stage={args.stage} phase={label}", flush=True)
    plan = Plan()
    try:
        caller = sts.get_caller_identity()["Account"]
        if caller != args.account_id:
            raise Refused(f"credentials are for account {caller}, not --account-id {args.account_id}")
        if not args.verify:
            check_state_dir(args.state_dir)
        sha = hashlib.sha256(args.manifest.read_bytes()).hexdigest()
        print(f"  manifest sha256 {sha}", flush=True)
        if args.expected_manifest_sha256 and sha != args.expected_manifest_sha256:
            raise Refused("manifest sha256 differs from --expected-manifest-sha256")
        rows = load_manifest(args.manifest)
        live = read_live(ddb, args.stage)
        if args.verify:
            ok, problems = verify(rows, live)
            for p in problems[:50]:
                print(f"FAIL {p}", flush=True)
            print(f"  {TOTAL - ok} new, {ok} already enrolled", flush=True)
            return 1 if problems else 0
        if args.rollback:
            records = load_records(args.state_dir, args.stage, "apply", args.rollback)
            rollbacks = load_records(args.state_dir, args.stage, "rollback", args.rollback)
            plan_rollback(args.stage, args.rollback, records, rollbacks, live, ts, plan,
                          now=t0, settle_min=args.settle_min)
            print(f"  rollback step: {plan.step}", flush=True)
        else:
            phases = [args.phase] if args.phase else list(PHASES)
            if "fleets" in phases:
                plan_fleets(args.stage, live, ts, plan)
            if "adp-dense" in phases:
                vins = [r.vin for r in rows if r.source == SOURCE_ADP]
                dims = fetch_dimensions(athena, args.stage, vins, gs)
                adp_model_names = {d.get("model") for d in dims.values()} & ONBOARD_MODELS
                # Spec 2026-12-07-retire-cms-fleet-model D2: before the first write, verify
                # every Meridian model this run will name in a vehicle row is ACTIVE.
                _mmtable = model_manifest_table
                if _mmtable is None:
                    _mmtable = west.resource("dynamodb").Table(tables(args.stage)["manifest"])
                for _m in sorted(adp_model_names):
                    _mname = f"MERIDIAN-{_m.upper()}"
                    try:
                        require_active_model(_mmtable, _mname)
                    except ModelNotActive as _exc:
                        raise Refused(str(_exc)) from _exc
                manifests = fetch_manifests(ddb, args.stage, adp_model_names)
                plan_adp_dense(args.stage, rows, live, dims, manifests, ts, plan)
            if "cms-existing" in phases:
                plan_cms_existing(args.stage, rows, live, ts, plan)
        for k, v in sorted(plan.counts.items()):
            print(f"  {k}: {v}", flush=True)
        print(f"  planned writes: {len(plan.writes)} "
              f"({', '.join(f'{op} {sum(1 for w in plan.writes if w.op == op)}' for op in ('PutItem', 'UpdateItem', 'DeleteItem'))})",
              flush=True)
        if not args.rollback and args.phase in (None, "adp-dense", "cms-existing"):
            new = plan.counts.get("adp_new", 0) + plan.counts.get("cms_new", 0)
            already = plan.counts.get("adp_already", 0) + plan.counts.get("cms_already", 0)
            print(f"  {new} new, {already} already enrolled", flush=True)
        pitr = check_pitr(ddb, args.stage)
        readers, unknown = check_readers(ddb, lam, args.stage)
        print(f"  stream readers: {readers}", flush=True)
        for p in pitr + [f"unknown stream reader {u}" for u in unknown]:
            print(f"  {'REFUSE' if args.apply else 'WOULD REFUSE --apply'}: {p}", flush=True)
        fleets_missing = sorted(set(SLUG_COUNTS) - set(live.fleets))
        if not args.apply:
            print("  dry run: nothing written", flush=True)
            return 0
        if not plan.writes and not plan.starting_facts_writes:
            print("  nothing to do: 0 writes", flush=True)
            return 0
        if pitr or unknown:
            raise Refused("; ".join(pitr + [f"unknown stream reader {u}" for u in unknown]))
        if args.phase in ("adp-dense", "cms-existing") and fleets_missing:
            raise Refused("the four demo fleet rows don't all exist; run --phase fleets first")
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    except (ClientError, BotoCoreError, OSError, ValueError, KeyError, RuntimeError) as exc:
        print(f"REFUSED: {type(exc).__name__}: {str(exc)[:300]}", file=sys.stderr)
        return 2

    # --- apply ---
    kind = "rollback" if args.rollback else "apply"
    phase = args.rollback or args.phase
    run_record = {
        "applied": True, "stage": args.stage, "phase": phase, "ts": ts, "kind": kind,
        "step": plan.step, "manifest_sha256": sha, "planned_writes": len(plan.writes),
        "counts": plan.counts, "vins_put": plan.vins_put, "fleets_put": plan.fleets_put,
        "restore": plan.restore,
    }
    path = args.state_dir / f"run-{stamp}-{kind}-{phase}.json"
    try:
        arns = take_backups(ddb, args.stage, stamp, plan, gs)
        run_record["backups"] = arns
        write_once(path, run_record)
        print(f"  backups AVAILABLE: {len(arns)}; run record {path}", flush=True)
        done = execute(ddb, plan, gs)
    except Stopped as exc:
        print(f"STOPPED: {exc}", file=sys.stderr)
        return 1
    except (ClientError, BotoCoreError, OSError, RuntimeError, TypeError, ValueError) as exc:
        print(f"STOPPED: {type(exc).__name__}: {str(exc)[:300]}", file=sys.stderr)
        return 1
    done_at = now().strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"
    write_once(args.state_dir / f"run-{stamp}-{kind}-{phase}.done.json",
               {"applied": True, "ts": ts, "completed_at": done_at, "writes_done": done})
    print(f"  done: {done} writes", flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
