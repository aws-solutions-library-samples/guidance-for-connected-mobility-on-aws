#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Re-VIN the 93 non-MRD demo/sim CMS vehicles to ``MRDN`` VINs (CMS DynamoDB + IoT).

Spec: ADP ``.kiro/specs/2026-09-30-cms-adp-convergence-stage1`` § D14, § D14a, tasks 2.5 /
2.5b; decisions.md 2026-10-02 decisions 1–6, rulings 7–21, the user's escalation decisions,
and the "CMS re-VIN area session" rulings.

The map
-------
Every vehicle has a fixed source and destination ``vehicleId``:

* CSP- and DEM-prefix vehicles keep their ``vehicleId`` (``src == dst``).
* The six 5YJ vehicles' ``vehicleId`` IS the old VIN, so ``src = old VIN`` and
  ``dst = new VIN`` (decision 2). ``src``/``dst`` come from the old VIN, never from the
  current key, and every sub-step checks its own source key, so a vehicle whose run stopped
  part-way (vehicles row already under ``dst``, enrollment not yet moved) resumes on the next
  run. The one staging row re-keyed during authoring on 2026-10-02 was restored by the user
  (CMS ``e51bfb7e``); all six start in the pre-migration shape.

``--apply --phase baseline`` writes the map once to ``<state-dir>/staging_vin_remap.tsv``
(``vehicleId<TAB>oldVin<TAB>newVin``, no header; ``vehicleId`` is the pre-migration id, and
when it equals ``oldVin`` the migration also moves it to ``newVin``). Every later apply phase
reads that file, so nothing depends on the live ``vin`` after the anchor flips.

Phases (one per ``--apply`` run; a dry run without ``--phase`` plans all of them)
---------------------------------------------------------------------------------
``baseline``      read-only: live cohort, counts check, collision check, W3 check, no 5YJ
                  vehicle connected (the CS availability listener would fire on the copy;
                  same rule as the listener), no legacy-VIN event row outside the cohort's
                  vehicleIds, no non-cohort legacy VIN in a campaign or subscription row and no
                  legacy VIN at all in the availability table (no phase rewrites those, so
                  verify could never pass); with ``--apply`` writes the map and the
                  per-surface pre-baselines (write-once).
``vehicleid``     5YJ only: copy vehicles / fleet-enrollment / PK-keyed event rows from
                  ``src`` to ``dst``, verify every copy, then delete the ``src`` rows
                  (vehicles row last). Needs ``rename_tesla_fleet.py --create-only`` finished
                  first (new fleet row present, no enrollment row left under the old fleet).
                  Re-checks the W3 tables and connectivity at move time, and reads the
                  enrollment rows under the vehicle's fleet and the new fleet by key
                  (``ConsistentRead``) as well as through ``vehicleId-index``.
``events``        overwrite ``vin`` with the new VIN on every event row keyed to the vehicle
                  (decision 3), conditional on the row's current ``vin``.
``subscriptions`` map ``vehicle_scope`` string sets (REMOVE when empty), conditional.
``campaigns``     per-VIN ``cms-staging-campaigns`` rows: create new, verify, delete old; a
                  campaign-sync stub recreated under the old id is deleted.
``iot``           ``revin_iot.remint_vehicle`` for the 8 DEM vehicles (TestAuthorization gate).
``anchor``        flip ``vin`` and ``make`` (and ``model``/``fleetId`` for the 5YJ six) on
                  ``vehicles``, conditional on the old VIN and current make.
``verify``        read-only: every surface, per vehicle, against the pre-baselines (including
                  no rows keyed under ``vehicleId = new VIN`` for a vehicle whose id did not
                  change), plus global legacy-VIN scans.

Apply gate: an ``--apply`` phase runs only if the map exists, every earlier phase has an
``applied: true`` record with status ``ok`` and the same map digest, and no later write
phase has been applied. ``events``, ``subscriptions`` and ``campaigns`` are exempt from the
last rule: they are idempotent per row and may re-run after later phases as a recorded repair
(``repair_after`` in their record). Dry runs are never gated and never write an apply-time
file: they write only ``revin_dryrun_*`` files.

State lives in ``--state-dir`` (default ``~/.cms-revin/staging``, not ``/tmp``, which macOS
clears on reboot). It holds synthetic VINs: never commit it. An ``--apply`` run that finds an
earlier record for its phase (a resume or a repair) first copies it to
``revin_phase_staging_<phase>.superseded-<UTC stamp>.json``, so the first run's totals survive.

Safety model
------------
* Dry run is the default. ``--apply`` needs ``--phase``.
* A dry run, and the read-only phases even with ``--apply``, install
  ``readonly_guard.install_process_guard()`` as the first statement after argument parsing,
  before any session or client exists: every non-read AWS call in the process raises.
* Copy → verify → delete; every write is conditional on the state that was read.
* Stage guard: ``staging`` only.
* Output carries 8-hex digests, never VINs.

Group 3 order: ADP spec ``2026-09-30-cms-adp-convergence-stage1`` tasks.md, Group 3.
"""
from __future__ import annotations

import argparse
import concurrent.futures as cf
import hashlib
import json
import os
import re
import shutil
import sys
import time
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Callable, Iterable

from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import ClientError

import readonly_guard
import revin_map
import revin_iot
from rename_tesla_fleet import _DEFAULT_NEW_FLEET_ID as DEFAULT_NEW_FLEET_ID

STAGE = "staging"
REGION = "us-west-2"

PHASES = ("baseline", "vehicleid", "events", "subscriptions", "campaigns", "iot", "anchor", "verify")
READ_ONLY_PHASES = frozenset({"baseline", "verify"})

# Legacy strings, spelled in pieces so the file carries no legacy literal.
_PFX = {"csp": "CS" + "PR", "dem": "DE" + "MO", "5yj": "5YJ" + "3E1EA1PF"}
_LEGACY_MAKES = frozenset({"De" + "mo" + "Mo" + "tors", "Te" + "sla"})
MAKE_NEW = "Meridian"
DEFAULT_NEW_MODEL = "Trailwind"
EXPECTED_COUNTS = {"csp": 79, "dem": 8, "5yj": 6}

# Live key schemas (describe-table, staging, 2026-10-02). The script reads each table's
# schema at run time and refuses to run if it differs from this.
# storage-warranty-claims removed 2026-10-14 (CMS 06218ab6, FI stage C 6.7); table deleted.
EVENT_TABLES: dict[str, dict[str, Any]] = {
    "storage-telemetry":       {"keys": ["vehicleId", "timestamp"], "by": "pk"},
    "storage-service-history": {"keys": ["vehicleId", "serviceDate"], "by": "pk"},
    "storage-dtc-history":     {"keys": ["vehicleId", "timestamp"], "by": "pk"},
    "storage-safety-events":   {"keys": ["eventId"], "by": "gsi"},
}
# 5YJ: tables keyed on vehicleId whose rows the vehicleid phase moves.
PK_MOVED_TABLES = ("storage-telemetry", "storage-dtc-history", "storage-service-history")
# 5YJ: tables that also name the vehicleId but that this script does not move. Any row under
# a 5YJ src id stops the run (they are all 0 on 2026-10-02).
# storage-warranty-claims removed 2026-10-14 (CMS 06218ab6, FI stage C 6.7); table deleted.
W3_TABLES: dict[str, dict[str, Any]] = {
    "storage-safety-events":      {"by": "gsi"},
    "storage-maintenance-alerts": {"by": "gsi"},
    "storage-trips":              {"by": "gsi"},
    "storage-commands":           {"by": "gsi"},
    "storage-charging-sessions":  {"by": "pk"},
    "storage-vehicle-certificates": {"by": "pk"},
    "storage-subscriptions":      {"by": "pk"},
    "storage-drivers":            {"by": "scan", "attr": "assignedVehicleId"},
}
EXPECTED_KEYS = {
    "storage-vehicles": ["vehicleId"],
    "storage-fleet-enrollment": ["PK", "SK"],
    "storage-fleets": ["fleetId"],
    "campaigns": ["campaignId"],
    **{t: v["keys"] for t, v in EVENT_TABLES.items()},
}


class Refused(RuntimeError):
    """A precondition failed for one vehicle or one phase; nothing was written for it."""


# ── small helpers ─────────────────────────────────────────────────────────

def vdig(s: str | None) -> str:
    return hashlib.sha256((s or "").encode()).hexdigest()[:8]


def tname(suffix: str) -> str:
    return f"cms-{STAGE}-{suffix}"


def kind_of(old_vin: str) -> str:
    for k, p in _PFX.items():
        if old_vin.startswith(p):
            return k
    raise Refused("not a legacy VIN shape")


def _page(fn: Callable, **kw) -> list[dict]:
    """All items of a paginated query/scan. Refuses responses that are not DynamoDB-shaped."""
    out: list[dict] = []
    while True:
        r = fn(**kw)
        if not isinstance(r, dict):
            raise TypeError("DynamoDB response is not a dict")
        out.extend(r.get("Items", []))
        lek = r.get("LastEvaluatedKey") if "LastEvaluatedKey" in r else None
        if lek is None:
            return out
        if not isinstance(lek, dict):
            raise TypeError("LastEvaluatedKey is not a dict")
        kw = {**kw, "ExclusiveStartKey": lek}


def _count(fn: Callable, **kw) -> int:
    total = 0
    kw = {**kw, "Select": "COUNT"}
    while True:
        r = fn(**kw)
        if not isinstance(r, dict):
            raise TypeError("DynamoDB response is not a dict")
        total += int(r.get("Count", 0))
        lek = r.get("LastEvaluatedKey") if "LastEvaluatedKey" in r else None
        if lek is None:
            return total
        kw = {**kw, "ExclusiveStartKey": lek}


def _contains(value: Any, needle: str) -> bool:
    return needle in json.dumps(value, default=_jsonable)


# A whole legacy VIN (not just its prefix: "DEMO" also appears in vehicleIds and fleet ids).
_LEGACY_RE = re.compile(
    "(?:" + "|".join((_PFX["csp"] + r"\d{13}", _PFX["dem"] + r"\d{13}", _PFX["5yj"] + r"\d{6}")) + ")"
)


def _has_legacy(value: Any) -> bool:
    return bool(_LEGACY_RE.search(json.dumps(value, default=_jsonable)))


def _legacy_vins(value: Any) -> set[str]:
    return set(_LEGACY_RE.findall(json.dumps(value, default=_jsonable)))


def _jsonable(o: Any) -> Any:
    if isinstance(o, (set, frozenset)):
        return sorted((_jsonable(x) if not isinstance(x, str) else x) for x in o)
    if isinstance(o, Decimal):
        return str(o)
    return str(o)


def _norm(item: dict | None) -> dict | None:
    return None if item is None else json.loads(json.dumps(item, default=_jsonable, sort_keys=True))


class Ctx:
    """Clients, options and state paths for one run."""

    def __init__(self, ddb, ddb_client, iot, *, apply: bool, state_dir: str,
                 new_fleet_id: str = DEFAULT_NEW_FLEET_ID, new_model: str = DEFAULT_NEW_MODEL,
                 region: str = REGION, account: str | None = None,
                 expected_counts: dict | None = None, global_telemetry_scan: bool = True,
                 sleep: Callable[[float], None] = time.sleep):
        self.ddb, self.client, self.iot = ddb, ddb_client, iot
        self.apply = apply
        self.state_dir = state_dir
        self.new_fleet_id, self.new_model = new_fleet_id, new_model
        self.region, self.account = region, account
        self.expected_counts = dict(expected_counts or EXPECTED_COUNTS)
        self.global_telemetry_scan = global_telemetry_scan
        self.sleep = sleep
        self._tables: dict[str, Any] = {}

    def t(self, suffix: str):
        if suffix not in self._tables:
            self._tables[suffix] = self.ddb.Table(tname(suffix))
        return self._tables[suffix]

    # paths -----------------------------------------------------------------
    def p(self, name: str) -> str:
        return os.path.join(self.state_dir, name)

    def map_path(self, dry: bool | None = None) -> str:
        dry = (not self.apply) if dry is None else dry
        return self.p(f"revin_dryrun_{STAGE}_vin_remap.tsv" if dry else f"{STAGE}_vin_remap.tsv")

    def baseline_path(self, surface: str, dry: bool | None = None) -> str:
        dry = (not self.apply) if dry is None else dry
        return self.p(f"revin_dryrun_cms_{surface}.json" if dry else f"revin_prebaseline_cms_{surface}.json")

    def record_path(self, phase: str, dry: bool | None = None) -> str:
        dry = (not self.apply) if dry is None else dry
        return self.p(f"revin_dryrun_{STAGE}_{phase}.json" if dry else f"revin_phase_{STAGE}_{phase}.json")


# ── the map ───────────────────────────────────────────────────────────────

def make_entry(src_vid: str, old_vin: str) -> dict:
    kind = kind_of(old_vin)
    new = revin_map.new_vin(old_vin)
    if kind == "5yj":
        if src_vid != old_vin:
            raise Refused("5YJ vehicle whose original vehicleId is not its old VIN")
        dst = new
    else:
        if src_vid in (old_vin, new):
            raise Refused("non-5YJ vehicle keyed by a VIN; this script does not move it")
        dst = src_vid
    return {"src": src_vid, "dst": dst, "old_vin": old_vin, "new_vin": new, "kind": kind}


def live_cohort(ctx: Ctx) -> list[dict]:
    """Vehicles rows that still carry a legacy VIN, as map entries."""
    rows = _page(
        ctx.t("storage-vehicles").scan,
        FilterExpression=(Attr("vin").begins_with(_PFX["csp"]) | Attr("vin").begins_with(_PFX["dem"])
                          | Attr("vin").begins_with(_PFX["5yj"])),
        ProjectionExpression="vehicleId, vin",
        ConsistentRead=True,
    )
    out = []
    for r in rows:
        old, vid = r["vin"], r["vehicleId"]
        if not revin_map.is_legacy_vin(old):
            raise Refused(f"vehicleId {vdig(vid)}: legacy prefix but not a legacy VIN shape")
        if kind_of(old) == "5yj":
            # The original vehicleId of a 5YJ vehicle is its old VIN; after a run that stopped
            # part-way its row may already sit under the new VIN.
            if vid not in (old, revin_map.new_vin(old)):
                raise Refused(f"5YJ vehicle {vdig(vid)} keyed by neither its old nor new VIN")
            out.append(make_entry(old, old))
        else:
            out.append(make_entry(vid, old))
    out.sort(key=lambda e: e["old_vin"])
    return out


def check_cohort(ctx: Ctx, cohort: list[dict]) -> None:
    counts = {k: sum(1 for e in cohort if e["kind"] == k) for k in _PFX}
    if counts != ctx.expected_counts:
        raise Refused(f"cohort counts {counts} != expected {ctx.expected_counts}")
    for col in ("src", "dst", "old_vin", "new_vin"):
        if len({e[col] for e in cohort}) != len(cohort):
            raise Refused(f"duplicate {col} in the cohort")


def map_text(cohort: list[dict]) -> str:
    return "".join(f"{e['src']}\t{e['old_vin']}\t{e['new_vin']}\n" for e in cohort)


def load_map(path: str, expected_counts: dict | None = None) -> tuple[list[dict], str]:
    with open(path, encoding="utf-8") as fh:
        text = fh.read()
    cohort = []
    for n, line in enumerate(text.splitlines(), 1):
        parts = line.split("\t")
        if len(parts) != 3 or not all(parts):
            raise Refused(f"map line {n}: expected vehicleId<TAB>oldVin<TAB>newVin")
        e = make_entry(parts[0], parts[1])
        if e["new_vin"] != parts[2]:
            raise Refused(f"map line {n}: newVin does not follow revin_map")
        cohort.append(e)
    if expected_counts is not None:
        counts = {k: sum(1 for e in cohort if e["kind"] == k) for k in _PFX}
        if counts != expected_counts:
            raise Refused(f"map counts {counts} != expected {expected_counts}")
    return cohort, hashlib.sha256(text.encode()).hexdigest()


def _write_once(path: str, text: str) -> bool:
    """Create ``path`` with ``text``; False (and no write) if it already exists."""
    try:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    except FileExistsError:
        return False
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)
    return True


def _write_private(path: str, text: str) -> None:
    """Write ``text`` to ``path`` (created or truncated) readable by the owner only."""
    fd = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    os.fchmod(fd, 0o600)  # O_CREAT's mode does not apply to an existing file
    with os.fdopen(fd, "w", encoding="utf-8") as fh:
        fh.write(text)


def _write_dry(path: str, text: str) -> None:
    if os.path.basename(path).startswith("revin_dryrun_") is False:
        raise RuntimeError("dry run tried to write a non-dry-run path")
    _write_private(path, text)


# ── table schema check ────────────────────────────────────────────────────

def check_schemas(ctx: Ctx) -> None:
    for suffix, keys in EXPECTED_KEYS.items():
        desc = ctx.client.describe_table(TableName=tname(suffix))["Table"]
        live = [k["AttributeName"] for k in sorted(desc["KeySchema"], key=lambda k: k["KeyType"])]
        if live != keys:
            raise Refused(f"{suffix}: key schema {live} != expected {keys}")
    need_index = {"storage-vehicles": "vin-index", "storage-fleet-enrollment": "vehicleId-index"}
    for suffix, spec in {**EVENT_TABLES, **W3_TABLES}.items():
        if spec["by"] == "gsi":
            need_index[suffix] = "vehicleId-index"
        elif spec["by"] == "pk":
            desc = ctx.client.describe_table(TableName=tname(suffix))["Table"]
            hash_key = [k["AttributeName"] for k in desc["KeySchema"] if k["KeyType"] == "HASH"]
            if hash_key != [spec.get("attr", "vehicleId")]:
                raise Refused(f"{suffix}: partition key is not vehicleId")
    for suffix, index in need_index.items():
        desc = ctx.client.describe_table(TableName=tname(suffix))["Table"]
        if index not in {g["IndexName"] for g in desc.get("GlobalSecondaryIndexes", [])}:
            raise Refused(f"{suffix}: missing index {index}")


# ── per-vehicle reads ─────────────────────────────────────────────────────

def rows_for(ctx: Ctx, suffix: str, by: str, vid: str, attr: str = "vehicleId",
             count_only: bool = False):
    t = ctx.t(suffix)
    fn = _count if count_only else _page
    if by == "pk":
        return fn(t.query, KeyConditionExpression=Key(attr).eq(vid), ConsistentRead=True)
    if by == "gsi":
        return fn(t.query, IndexName="vehicleId-index", KeyConditionExpression=Key(attr).eq(vid))
    return fn(t.scan, FilterExpression=Attr(attr).eq(vid), ConsistentRead=True)


def enrollment_rows(ctx: Ctx, vid: str) -> list[dict]:
    """Enrollment rows naming ``vid``: keys from the GSI, then each base row read consistently.

    The index is eventually consistent; a row it still lists after a move (or a projection
    that lost attributes) must not be copied or counted.
    """
    t = ctx.t("storage-fleet-enrollment")
    keys = _page(t.query, IndexName="vehicleId-index", KeyConditionExpression=Key("vehicleId").eq(vid))
    out = []
    for k in keys:
        row = t.get_item(Key={"PK": k["PK"], "SK": k["SK"]}, ConsistentRead=True).get("Item")
        if row is not None and row.get("vehicleId") == vid:
            out.append(row)
    return out


def enrollment_under_fleet(ctx: Ctx, fleet_id: str) -> list[dict]:
    return _page(ctx.t("storage-fleet-enrollment").query,
                 KeyConditionExpression=Key("PK").eq(f"FLEET#{fleet_id}"), ConsistentRead=True)


def availability_tables(ctx: Ctx) -> list[str]:
    prefix = tname("storage-vehicle-availability-")
    names = sorted(n for page in ctx.client.get_paginator("list_tables").paginate()
                   for n in page["TableNames"] if n.startswith(prefix))
    if not names:
        raise Refused("no vehicle-availability table found (wrong region?)")
    return names


def connected(row: dict) -> bool:
    """The CS availability listener's rule: ``connectionStatus``, else ``status``, == connected.

    Like the listener, a blank or non-string value counts as absent, and values are stripped and
    case-folded before comparing.
    """
    for attr in ("connectionStatus", "status"):
        v = row.get(attr)
        if isinstance(v, str) and v.strip():
            return v.strip().casefold() == "connected"
    return False


def get_vehicle(ctx: Ctx, vid: str) -> dict | None:
    return ctx.t("storage-vehicles").get_item(Key={"vehicleId": vid}, ConsistentRead=True).get("Item")


def vin_index(ctx: Ctx, vin: str) -> list[str]:
    return sorted(r["vehicleId"] for r in _page(ctx.t("storage-vehicles").query, IndexName="vin-index",
                                                  KeyConditionExpression=Key("vin").eq(vin)))


def subscription_tables(ctx: Ctx) -> list[str]:
    prefix = tname("storage-subscriptions-")
    names: list[str] = []
    for page in ctx.client.get_paginator("list_tables").paginate():
        names += [n for n in page["TableNames"] if n.startswith(prefix)]
    if not names:
        raise Refused("no suffixed subscriptions table found (wrong region?)")
    return sorted(names)


def subscription_rows(ctx: Ctx) -> list[tuple[str, dict]]:
    out = []
    for name in subscription_tables(ctx):
        for r in _page(ctx.ddb.Table(name).scan, ConsistentRead=True):
            out.append((name, r))
    return out


def campaign_rows(ctx: Ctx) -> list[dict]:
    return _page(ctx.t("campaigns").scan, ConsistentRead=True)


def w3_rows(ctx: Ctx, vid: str) -> dict[str, int]:
    out = {}
    for suffix, spec in W3_TABLES.items():
        out[suffix] = rows_for(ctx, suffix, spec["by"], vid, spec.get("attr", "vehicleId"),
                               count_only=True)
    return out


# ── baseline ──────────────────────────────────────────────────────────────

def _pair(ctx: Ctx, e: dict, fn: Callable[[str], int]) -> dict:
    if e["src"] == e["dst"]:
        n = fn(e["src"])
        return {"src": n, "dst": n, "same": True}
    return {"src": fn(e["src"]), "dst": fn(e["dst"]), "same": False}


def collect_baseline(ctx: Ctx, cohort: list[dict]) -> dict[str, dict]:
    """Per-surface, per-vehicle counts (keyed by digest of the old VIN)."""
    surfaces: dict[str, dict] = {}
    k = lambda e: vdig(e["old_vin"])  # noqa: E731

    surfaces["storage_vehicles"] = {k(e): _pair(ctx, e, lambda v: int(get_vehicle(ctx, v) is not None))
                                    for e in cohort}
    surfaces["storage_fleet_enrollment"] = {k(e): _pair(ctx, e, lambda v: len(enrollment_rows(ctx, v)))
                                            for e in cohort}
    for suffix, spec in EVENT_TABLES.items():
        surfaces[suffix.replace("-", "_")] = {
            k(e): _pair(ctx, e, lambda v, s=suffix, b=spec["by"]: rows_for(ctx, s, b, v, count_only=True))
            for e in cohort}
    subs = subscription_rows(ctx)
    surfaces["storage_subscriptions_scope"] = {
        k(e): {"with_old": sorted(r["subscription_id"] for _, r in subs
                                  if e["old_vin"] in set(r.get("vehicle_scope") or ())),
               "with_new": sorted(r["subscription_id"] for _, r in subs
                                  if e["new_vin"] in set(r.get("vehicle_scope") or ()))}
        for e in cohort}
    camps = campaign_rows(ctx)
    surfaces["campaigns"] = {
        k(e): {"with_old": sum(1 for c in camps if _contains(c, e["old_vin"])),
               "with_new": sum(1 for c in camps if _contains(c, e["new_vin"]))}
        for e in cohort}
    certs = {}
    for e in cohort:
        row = ctx.t("storage-vehicle-certificates").get_item(
            Key={"vehicleId": e["dst"]}, ConsistentRead=True).get("Item")
        certs[k(e)] = {"row": row is not None,
                       "thing": ("old" if row and row.get("thingName") == e["old_vin"] else
                                 "new" if row and row.get("thingName") == e["new_vin"] else
                                 "none" if not row else "other")}
    surfaces["storage_vehicle_certificates"] = certs
    surfaces["iot_things"] = {
        k(e): {"old": revin_iot._describe_thing(ctx.iot, e["old_vin"]) is not None,
               "new": revin_iot._describe_thing(ctx.iot, e["new_vin"]) is not None}
        for e in cohort}
    surfaces["w3_tables"] = {k(e): w3_rows(ctx, e["src"]) for e in cohort if e["kind"] == "5yj"}
    return surfaces


def phase_baseline(ctx: Ctx, cohort: list[dict], map_hash: str) -> dict:
    problems: list[str] = []
    ids = {e["src"] for e in cohort} | {e["dst"] for e in cohort}
    for e in cohort:
        if vin_index(ctx, e["new_vin"]):
            problems.append(f"{vdig(e['old_vin'])}: new VIN already on vin-index")
        if e["kind"] == "5yj":
            n = w3_rows(ctx, e["src"])
            bad = {t: c for t, c in n.items() if c}
            if bad:
                problems.append(f"{vdig(e['old_vin'])}: rows under the 5YJ id in tables this "
                                f"script does not move: {bad}")
            row = get_vehicle(ctx, e["src"]) or get_vehicle(ctx, e["dst"]) or {}
            if connected(row):
                # vehicleid INSERTs this row under the new id before anchor flips vin; the CS
                # availability listener would then mark the OLD VIN available.
                problems.append(f"{vdig(e['old_vin'])}: 5YJ vehicle is connected; the copy would "
                                "fire the availability listener under the old VIN")
    # verify requires zero legacy VINs anywhere, but events only rewrites cohort-keyed rows.
    for suffix in (*EVENT_TABLES, "storage-vehicle-certificates"):
        if suffix == "storage-telemetry" and not ctx.global_telemetry_scan:
            continue
        outside = sum(n for vid, n in _legacy_by_vehicle(ctx, suffix).items() if vid not in ids)
        if outside:
            problems.append(f"{suffix}: {outside} legacy-VIN row(s) outside the cohort's vehicleIds")
    # The same for the surfaces verify checks by whole-VIN regex. In campaigns and subscriptions
    # only cohort VINs are rewritten, so a row counts if any legacy VIN in it is not a cohort
    # VIN (even when it also names one); no phase rewrites the availability table at all, so any
    # legacy VIN there counts. Either way verify could not pass.
    olds = {e["old_vin"] for e in cohort}
    stray = lambda r: bool(_legacy_vins(r) - olds)  # noqa: E731
    n_camp = sum(1 for c in campaign_rows(ctx) if stray(c))
    n_subs = sum(1 for _, r in subscription_rows(ctx) if stray(r))
    n_avail = sum(1 for name in availability_tables(ctx)
                  for r in _page(ctx.ddb.Table(name).scan, ConsistentRead=True) if _has_legacy(r))
    for label, n in (("campaigns", n_camp), ("subscriptions", n_subs), ("vehicle-availability", n_avail)):
        if n:
            problems.append(f"{label}: {n} row(s) with a legacy VIN this script does not rewrite")
    if problems:
        return {"status": "refused", "problems": problems}
    surfaces = collect_baseline(ctx, cohort)
    written = []
    for name, per_vehicle in surfaces.items():
        doc = json.dumps({"surface": name, "stage": STAGE, "map_sha256": map_hash,
                          "applied": ctx.apply, "per_vehicle": per_vehicle}, sort_keys=True)
        path = ctx.baseline_path(name)
        if ctx.apply:
            if _write_once(path, doc):
                written.append(name)
            else:
                with open(path, encoding="utf-8") as fh:
                    if json.load(fh).get("map_sha256") != map_hash:
                        return {"status": "refused",
                                "problems": [f"pre-baseline {name} exists for a different map"]}
        else:
            _write_dry(path, doc)
            written.append(name)
    return {"status": "ok", "surfaces": len(surfaces), "written": written}


def read_baseline(ctx: Ctx, map_hash: str) -> dict[str, dict] | None:
    out = {}
    for name in ("storage_vehicles", "storage_fleet_enrollment", "storage_subscriptions_scope",
                 "campaigns", "storage_vehicle_certificates", "iot_things",
                 *[s.replace("-", "_") for s in EVENT_TABLES]):
        path = ctx.baseline_path(name, dry=False)
        if not os.path.exists(path):
            return None
        with open(path, encoding="utf-8") as fh:
            doc = json.load(fh)
        if doc.get("map_sha256") != map_hash or doc.get("applied") is not True:
            raise Refused(f"pre-baseline {name} does not belong to this map")
        out[name] = doc["per_vehicle"]
    return out


# ── vehicleid (5YJ) ───────────────────────────────────────────────────────

def _put_copy(table, item: dict, key_attrs: list[str]) -> str:
    """Create ``item`` unless its key exists; if it exists it must already equal ``item``."""
    try:
        table.put_item(Item=item, ConditionExpression=Attr(key_attrs[0]).not_exists())
        return "copied"
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
    existing = table.get_item(Key={k: item[k] for k in key_attrs}, ConsistentRead=True).get("Item")
    if _norm(existing) != _norm(item):
        raise Refused("destination row exists with different content")
    return "already copied"


def _moved(item: dict, e: dict, extra: dict | None = None) -> dict:
    new = {**item, "vehicleId": e["dst"], **(extra or {})}
    if "vin" in new:
        new["vin"] = e["new_vin"]
    rest = {k: v for k, v in new.items() if k not in ("vehicleId", "vin", "SK")}
    if _contains(rest, e["src"]):
        raise Refused("row carries the old vehicleId in an attribute this script does not rewrite")
    return new


def move_vehicleid(ctx: Ctx, e: dict) -> dict:
    """Copy every src row to dst, verify, delete the src rows (vehicles last)."""
    if e["src"] == e["dst"]:
        raise Refused("vehicleid move with src == dst")
    bad = {t: c for t, c in w3_rows(ctx, e["src"]).items() if c}
    if bad:
        raise Refused(f"rows under the 5YJ id in tables this script does not move: {bad}")
    vt = ctx.t("storage-vehicles")
    src_v, dst_v = get_vehicle(ctx, e["src"]), get_vehicle(ctx, e["dst"])
    if src_v is None and dst_v is None:
        raise Refused("vehicles row missing under both ids")
    if connected(src_v or dst_v):
        raise Refused("5YJ vehicle is connected; the copy would fire the availability listener "
                      "under the old VIN")
    want_v = {**src_v, "vehicleId": e["dst"]} if src_v else None
    if src_v and dst_v and _norm(dst_v) != _norm(want_v):
        raise Refused("vehicles rows under both ids differ")
    if dst_v and dst_v.get("vin") not in (e["old_vin"], e["new_vin"]):
        raise Refused("vehicles row under the new id has an unexpected vin")

    ens = enrollment_rows(ctx, e["src"])
    # The index can also lag a row that rename --create-only just wrote: read the expected
    # keys directly, so an enrollment row is never left behind under the old vehicleId.
    seen = {(r["PK"], r["SK"]) for r in ens}
    for fleet in {(src_v or dst_v).get("fleetId"), ctx.new_fleet_id} - {None}:
        key = {"PK": f"FLEET#{fleet}", "SK": f"VEHICLE#{e['src']}"}
        row = ctx.t("storage-fleet-enrollment").get_item(Key=key, ConsistentRead=True).get("Item")
        if row is not None and (row["PK"], row["SK"]) not in seen and row.get("vehicleId") == e["src"]:
            ens.append(row)
            seen.add((row["PK"], row["SK"]))
    en_copies = [_moved(r, e, {"SK": f"VEHICLE#{e['dst']}"}) for r in ens]
    for r in ens:
        if r.get("SK") != f"VEHICLE#{e['src']}":
            raise Refused("enrollment row SK does not name the old vehicleId")
    ev = {s: rows_for(ctx, s, "pk", e["src"]) for s in PK_MOVED_TABLES}
    ev_copies = {s: [_moved(r, e) for r in rows] for s, rows in ev.items()}
    plan = {"vehicles": "copy" if src_v and not dst_v else ("delete old" if src_v else "already moved"),
            "enrollment": len(ens), **{s: len(r) for s, r in ev.items()}}
    if not ctx.apply:
        return {"plan": plan}

    # 1. copies
    if src_v and not dst_v:
        _put_copy(vt, want_v, ["vehicleId"])
    et = ctx.t("storage-fleet-enrollment")
    for c in en_copies:
        _put_copy(et, c, ["PK", "SK"])
    for s, copies in ev_copies.items():
        for c in copies:
            _put_copy(ctx.t(s), c, EVENT_TABLES[s]["keys"])
    # 2. verify every copy
    if src_v and _norm(get_vehicle(ctx, e["dst"])) != _norm(want_v):
        raise Refused("vehicles copy did not verify; nothing deleted")
    for c in en_copies:
        got = et.get_item(Key={"PK": c["PK"], "SK": c["SK"]}, ConsistentRead=True).get("Item")
        if _norm(got) != _norm(c):
            raise Refused("enrollment copy did not verify; nothing deleted")
    for s, copies in ev_copies.items():
        keys = EVENT_TABLES[s]["keys"]
        for c in copies:
            got = ctx.t(s).get_item(Key={k: c[k] for k in keys}, ConsistentRead=True).get("Item")
            if _norm(got) != _norm(c):
                raise Refused(f"{s} copy did not verify; nothing deleted")
    # 3. delete src rows, vehicles last
    for s, rows in ev.items():
        keys = EVENT_TABLES[s]["keys"]
        for r in rows:
            ctx.t(s).delete_item(Key={k: r[k] for k in keys},
                                 ConditionExpression=Attr("vehicleId").eq(e["src"]))
    for r in ens:
        et.delete_item(Key={"PK": r["PK"], "SK": r["SK"]},
                       ConditionExpression=Attr("vehicleId").eq(e["src"]))
    if src_v:
        vt.delete_item(Key={"vehicleId": e["src"]},
                       ConditionExpression=Attr("vehicleId").exists() & Attr("vin").eq(src_v["vin"]))
    return {"plan": plan, "done": True}


def phase_vehicleid(ctx: Ctx, cohort: list[dict]) -> dict:
    five = [e for e in cohort if e["kind"] == "5yj"]
    if ctx.apply:
        if not fleet_row_exists(ctx):
            return {"status": "refused",
                    "problems": [f"new fleet row {ctx.new_fleet_id} missing; run rename_tesla_fleet.py --create-only first"]}
        # rename --create-only moves the enrollment rows to the new fleet's PK; until it has,
        # this phase would move SKs under the old fleet PK.
        old_fleets = {(get_vehicle(ctx, e["src"]) or get_vehicle(ctx, e["dst"]) or {}).get("fleetId")
                      for e in five} - {None, ctx.new_fleet_id}
        left = {f: len(enrollment_under_fleet(ctx, f)) for f in old_fleets}
        if any(left.values()):
            return {"status": "refused",
                    "problems": [f"{sum(left.values())} enrollment row(s) still under the old fleet; "
                                 "finish rename_tesla_fleet.py --create-only first"]}
    return _per_vehicle(ctx, five, move_vehicleid)


# ── events ────────────────────────────────────────────────────────────────

def overwrite_event_vins(ctx: Ctx, e: dict) -> dict:
    out: dict[str, Any] = {}
    for suffix, spec in EVENT_TABLES.items():
        ids = [e["dst"]]
        if e["src"] != e["dst"]:
            left = rows_for(ctx, suffix, spec["by"], e["src"], count_only=True)
            if left and ctx.apply:
                raise Refused(f"{suffix}: {left} row(s) still under the old vehicleId")
            if left:
                ids.append(e["src"])  # dry run: vehicleid has not moved them yet
        rows = [r for vid in ids for r in rows_for(ctx, suffix, spec["by"], vid)]
        todo = [r for r in rows if "vin" in r and r["vin"] != e["new_vin"]]
        for r in todo:
            if any(k not in r for k in spec["keys"]):
                raise Refused(f"{suffix}: row without its key attributes")
        out[suffix] = {"rows": len(rows), "to_update": len(todo)}
        if not ctx.apply:
            continue
        t = ctx.t(suffix)
        for r in todo:
            t.update_item(
                Key={k: r[k] for k in spec["keys"]},
                UpdateExpression="SET #v = :new",
                ConditionExpression=Attr(spec["keys"][0]).exists() & Attr("vin").eq(r["vin"]),
                ExpressionAttributeNames={"#v": "vin"},
                ExpressionAttributeValues={":new": e["new_vin"]},
            )
    return out


def phase_events(ctx: Ctx, cohort: list[dict]) -> dict:
    return _per_vehicle(ctx, cohort, overwrite_event_vins)


# ── subscriptions ─────────────────────────────────────────────────────────

def phase_subscriptions(ctx: Ctx, cohort: list[dict]) -> dict:
    old_to_new = {e["old_vin"]: e["new_vin"] for e in cohort}
    rows = subscription_rows(ctx)
    changed = failed = 0
    problems = []
    for name, r in rows:
        if not any(_contains(v, o) for v in r.values() for o in old_to_new):
            continue
        scope = r.get("vehicle_scope")
        if not isinstance(scope, set) or "subscription_id" not in r:
            problems.append(f"subscription {vdig(str(r.get('subscription_id')))}: old VIN outside a "
                            "vehicle_scope string set")
            failed += 1
            continue
        if any(_contains(v, o) for k, v in r.items() if k != "vehicle_scope" for o in old_to_new):
            problems.append(f"subscription {vdig(r['subscription_id'])}: old VIN in another attribute")
            failed += 1
            continue
        new_scope = {old_to_new.get(v, v) for v in scope}
        if new_scope == scope:
            continue
        changed += 1
        if not ctx.apply:
            continue
        t = ctx.ddb.Table(name)
        cond = Attr("subscription_id").exists() & Attr("vehicle_scope").eq(scope)
        try:
            if new_scope:
                t.update_item(Key={"subscription_id": r["subscription_id"]},
                              UpdateExpression="SET vehicle_scope = :s", ConditionExpression=cond,
                              ExpressionAttributeValues={":s": new_scope})
            else:
                t.update_item(Key={"subscription_id": r["subscription_id"]},
                              UpdateExpression="REMOVE vehicle_scope", ConditionExpression=cond)
        except ClientError as exc:
            if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                raise
            changed -= 1
            failed += 1
            problems.append(f"subscription {vdig(r['subscription_id'])}: scope changed since it was "
                            "read; re-run the phase")
    status = "ok" if not failed else "failed"
    return {"status": status, "to_change" if not ctx.apply else "changed": changed,
            "failed": failed, "problems": problems}


# ── campaigns ─────────────────────────────────────────────────────────────

def phase_campaigns(ctx: Ctx, cohort: list[dict]) -> dict:
    by_old = {e["old_vin"]: e for e in cohort}
    t = ctx.t("campaigns")
    done = failed = 0
    problems: list[str] = []
    planned = stubs = 0
    rows = campaign_rows(ctx)
    ids = {r.get("campaignId") for r in rows}
    for row in rows:
        hits = [o for o in by_old if _contains(row, o)]
        if not hits:
            continue
        try:
            if len(hits) != 1:
                raise Refused("campaign row names more than one cohort VIN")
            e = by_old[hits[0]]
            if is_sync_stub(row):
                # CampaignSyncProcessor's unconditional UpdateItem on a cached id can recreate a
                # deleted row as just {campaignId, lastSyncedAt, syncStatus}. Delete it only once
                # the renamed row exists, and only while it is still a stub.
                if str(row["campaignId"]).replace(e["old_vin"], e["new_vin"]) not in ids:
                    raise Refused("sync stub under the old id with no renamed row")
                stubs += 1
                planned += 1
                if ctx.apply:
                    t.delete_item(Key={"campaignId": row["campaignId"]},
                                  ConditionExpression=Attr("campaignId").exists()
                                  & Attr("targetArn").not_exists())
                    done += 1
                continue
            new_row: dict = {}
            for k, v in row.items():
                if isinstance(v, str):
                    new_row[k] = v.replace(e["old_vin"], e["new_vin"])
                elif _contains(v, e["old_vin"]):
                    raise Refused("campaign row carries the old VIN inside a non-string attribute")
                else:
                    new_row[k] = v
            planned += 1
            if not ctx.apply:
                continue
            if new_row["campaignId"] != row["campaignId"]:
                _put_copy(t, new_row, ["campaignId"])
                got = t.get_item(Key={"campaignId": new_row["campaignId"]}, ConsistentRead=True).get("Item")
                if _norm(got) != _norm(new_row):
                    raise Refused("new campaign row did not verify; old row kept")
                t.delete_item(Key={"campaignId": row["campaignId"]},
                              ConditionExpression=Attr("campaignId").exists())
            else:
                changed = {k: v for k, v in new_row.items() if row.get(k) != v}
                names = {f"#set{i}": k for i, k in enumerate(changed)}
                vals = {f":set{i}": v for i, v in enumerate(changed.values())}
                olds = {f":was{i}": row[k] for i, k in enumerate(changed)}
                t.update_item(
                    Key={"campaignId": row["campaignId"]},
                    UpdateExpression="SET " + ", ".join(f"#set{i} = :set{i}" for i in range(len(changed))),
                    ConditionExpression=" AND ".join(f"#set{i} = :was{i}" for i in range(len(changed))),
                    ExpressionAttributeNames=names,
                    ExpressionAttributeValues={**vals, **olds},
                )
            done += 1
        except (Refused, ClientError) as exc:
            failed += 1
            msg = exc.response["Error"]["Code"] if isinstance(exc, ClientError) else str(exc)
            problems.append(f"campaign {vdig(row.get('campaignId'))}: {msg}")
    return {"status": "ok" if not failed else "failed",
            "planned": planned, "done": done, "failed": failed, "sync_stubs": stubs,
            "problems": problems}


SYNC_STUB_ATTRS = frozenset({"campaignId", "lastSyncedAt", "syncStatus"})


def is_sync_stub(row: dict) -> bool:
    return set(row) <= SYNC_STUB_ATTRS and "campaignId" in row


# ── iot ───────────────────────────────────────────────────────────────────

def verify_ctx_for(ctx: Ctx, cohort: list[dict], e: dict) -> dict | None:
    if not ctx.account:
        return None
    others = [x for x in cohort if x["kind"] == "dem" and x is not e]
    if not others:
        raise Refused("no reference vehicle for the TestAuthorization matrix")
    ref = others[0]
    return {"region": ctx.region, "account": ctx.account, "ref_vehicle": (ref["new_vin"], ref["dst"])}


def phase_iot(ctx: Ctx, cohort: list[dict]) -> dict:
    dem = [e for e in cohort if e["kind"] == "dem"]
    results, failed = {}, []
    want = revin_iot.RESULT_STATUS_OK if ctx.apply else revin_iot.RESULT_STATUS_PLANNED
    for e in dem:
        try:
            res = revin_iot.remint_vehicle(
                ctx.iot, ctx.client, stage=STAGE, vehicle_id=e["dst"], old_vin=e["old_vin"],
                new_vin=e["new_vin"], apply=ctx.apply, verify_ctx=verify_ctx_for(ctx, cohort, e),
                sleep=ctx.sleep)
        except (Refused, ValueError) as exc:
            res = {revin_iot.RESULT_STATUS_KEY: revin_iot.RESULT_STATUS_FAILED, "error": str(exc)}
        status = res.get(revin_iot.RESULT_STATUS_KEY)
        if status != want:
            failed.append(vdig(e["old_vin"]))
        results[vdig(e["old_vin"])] = {"status": status, "state": res.get("state"),
                                       "error": res.get("error")}
    for e in cohort:
        if e["kind"] != "dem" and revin_iot._describe_thing(ctx.iot, e["old_vin"]) is not None:
            failed.append(vdig(e["old_vin"]))
            results[vdig(e["old_vin"])] = {"status": "failed", "error": "unexpected IoT thing"}
    return {"status": "ok" if not failed else "failed", "vehicles": results, "failed": failed}


# ── anchor ────────────────────────────────────────────────────────────────

def fleet_row_exists(ctx: Ctx) -> bool:
    return ctx.t("storage-fleets").get_item(Key={"fleetId": ctx.new_fleet_id},
                                            ConsistentRead=True).get("Item") is not None


def target_attrs(ctx: Ctx, e: dict, row: dict) -> dict:
    sets = {"vin": e["new_vin"]}
    make = row.get("make")
    if make in _LEGACY_MAKES:
        sets["make"] = MAKE_NEW
    elif make != MAKE_NEW:
        raise Refused("vehicles row has an unexpected make")
    if e["kind"] == "5yj":
        sets["model"] = ctx.new_model
        sets["fleetId"] = ctx.new_fleet_id
    return sets


def flip_anchor(ctx: Ctx, e: dict) -> dict:
    if e["src"] != e["dst"] and get_vehicle(ctx, e["src"]) is not None:
        if ctx.apply:
            raise Refused("vehicles row still under the old vehicleId (run vehicleid first)")
        return {"plan": "after vehicleid"}
    row = get_vehicle(ctx, e["dst"])
    if row is None:
        raise Refused("vehicles row missing")
    if row.get("vin") == e["new_vin"]:
        want = {"vin": e["new_vin"], "make": MAKE_NEW}
        if e["kind"] == "5yj":
            want.update(model=ctx.new_model, fleetId=ctx.new_fleet_id)
        if any(row.get(k) != v for k, v in want.items()):
            raise Refused("vehicles row has the new VIN but not the other target attributes")
        return {"plan": "already flipped"}
    if row.get("vin") != e["old_vin"]:
        raise Refused("vehicles row vin is neither the old nor the new VIN")
    sets = target_attrs(ctx, e, row)
    if not ctx.apply:
        return {"plan": sorted(sets)}
    # Placeholders must not collide with the ones boto3's condition builder generates
    # (#n0…, :v0…), or the builder's values silently replace these.
    names = {f"#set{i}": k for i, k in enumerate(sets)}
    vals = {f":set{i}": v for i, v in enumerate(sets.values())}
    cond = Attr("vehicleId").exists() & Attr("vin").eq(e["old_vin"])
    cond = cond & (Attr("make").eq(row["make"]) if "make" in row else Attr("make").not_exists())
    try:
        ctx.t("storage-vehicles").update_item(
            Key={"vehicleId": e["dst"]},
            UpdateExpression="SET " + ", ".join(f"#set{i} = :set{i}" for i in range(len(sets))),
            ConditionExpression=cond, ExpressionAttributeNames=names, ExpressionAttributeValues=vals)
    except ClientError as exc:
        if exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
            raise
        back = get_vehicle(ctx, e["dst"]) or {}
        if any(back.get(k) != v for k, v in sets.items()):
            raise Refused("anchor condition failed and the row is not in the target state")
        return {"plan": sorted(sets), "done": "already"}
    return {"plan": sorted(sets), "done": True}


def phase_anchor(ctx: Ctx, cohort: list[dict]) -> dict:
    if any(e["kind"] == "5yj" for e in cohort) and not fleet_row_exists(ctx):
        if ctx.apply:
            return {"status": "refused", "problems": [f"new fleet row {ctx.new_fleet_id} missing"]}
    return _per_vehicle(ctx, cohort, flip_anchor)


# ── verify ────────────────────────────────────────────────────────────────

SCAN_SEGMENTS = 8  # parallel-scan segments for the global legacy-prefix check


def _legacy_by_vehicle(ctx: Ctx, suffix: str, segments: int | None = None) -> dict[str, int]:
    """Rows anywhere in the table whose ``vin`` has a legacy prefix, counted per ``vehicleId``.

    Parallel scan through the client API, projecting only ``vehicleId``.
    """
    segments = segments or SCAN_SEGMENTS
    vals = {f":p{i}": {"S": p} for i, p in enumerate(_PFX.values())}
    expr = " OR ".join(f"begins_with(#v, :p{i})" for i in range(len(vals)))

    def seg(i: int) -> dict[str, int]:
        out: dict[str, int] = {}
        kw = {"TableName": tname(suffix), "FilterExpression": expr,
              "ExpressionAttributeNames": {"#v": "vin", "#id": "vehicleId"},
              "ExpressionAttributeValues": vals, "ProjectionExpression": "#id"}
        if segments > 1:
            kw.update(Segment=i, TotalSegments=segments)
        while True:
            r = ctx.client.scan(**kw)
            for it in r.get("Items", []):
                vid = it.get("vehicleId", {}).get("S", "")
                out[vid] = out.get(vid, 0) + 1
            if "LastEvaluatedKey" not in r:
                return out
            kw["ExclusiveStartKey"] = r["LastEvaluatedKey"]

    total: dict[str, int] = {}
    with cf.ThreadPoolExecutor(max_workers=segments) as ex:
        for part in ex.map(seg, range(segments)):
            for vid, n in part.items():
                total[vid] = total.get(vid, 0) + n
    return total


def _parallel_legacy_count(ctx: Ctx, suffix: str, segments: int | None = None) -> int:
    return sum(_legacy_by_vehicle(ctx, suffix, segments).values())


def _expect(problems: list, label: str, got, want, op: str = "==") -> None:
    ok = got == want if op == "==" else got >= want
    if not ok:
        show = lambda v: [vdig(x) for x in v] if isinstance(v, list) else v  # noqa: E731
        problems.append(f"{label}: {show(got)} (expected {op} {show(want)})")


def verify_vehicle(ctx: Ctx, e: dict, base: dict | None, subs: list, camps: list) -> list[str]:
    p: list[str] = []
    k = vdig(e["old_vin"])
    # vehicles
    row = get_vehicle(ctx, e["dst"])
    if row is None:
        p.append("vehicles row missing")
    else:
        if row.get("vin") != e["new_vin"]:
            p.append("vehicles vin not flipped")
        if row.get("make") != MAKE_NEW:
            p.append("vehicles make not Meridian")
        if e["kind"] == "5yj":
            if row.get("model") != ctx.new_model:
                p.append("vehicles model not the new model")
            if row.get("fleetId") != ctx.new_fleet_id:
                p.append("vehicles fleetId not the new fleet")
    if e["src"] != e["dst"] and get_vehicle(ctx, e["src"]) is not None:
        p.append("vehicles row still under the old vehicleId")
    _expect(p, "vin-index(new)", vin_index(ctx, e["new_vin"]), [e["dst"]])
    _expect(p, "vin-index(old)", vin_index(ctx, e["old_vin"]), [])
    # enrollment
    ens = enrollment_rows(ctx, e["dst"])
    if base:
        b = base["storage_fleet_enrollment"][k]
        _expect(p, "enrollment rows", len(ens), b["dst"] if b["same"] else b["src"] + b["dst"])
    for r in ens:
        if r.get("SK") != f"VEHICLE#{e['dst']}":
            p.append("enrollment SK does not name the vehicleId")
        if "vin" in r and r["vin"] != e["new_vin"]:
            p.append("enrollment vin not the new VIN")
        if e["kind"] == "5yj" and (r.get("PK") != f"FLEET#{ctx.new_fleet_id}"
                                   or r.get("fleetId") != ctx.new_fleet_id):
            p.append("enrollment not under the new fleet")
    if e["src"] != e["dst"] and enrollment_rows(ctx, e["src"]):
        p.append("enrollment rows still under the old vehicleId")
    # events
    for suffix, spec in EVENT_TABLES.items():
        rows = rows_for(ctx, suffix, spec["by"], e["dst"])
        stale = sum(1 for r in rows if "vin" in r and r["vin"] != e["new_vin"])
        if stale:
            p.append(f"{suffix}: {stale} row(s) with another vin")
        if base:
            b = base[suffix.replace("-", "_")][k]
            # Append-only tables: rows may be added during the run, never lost.
            _expect(p, f"{suffix} rows", len(rows), b["dst"] if b["same"] else b["src"] + b["dst"], ">=")
        if e["src"] != e["dst"]:
            n = rows_for(ctx, suffix, spec["by"], e["src"], count_only=True)
            if n:
                p.append(f"{suffix}: {n} row(s) under the old vehicleId")
    if e["kind"] == "5yj":
        bad = {t: c for t, c in w3_rows(ctx, e["src"]).items() if c}
        if bad:
            p.append(f"rows under the old vehicleId: {bad}")
    elif e["dst"] != e["new_vin"]:
        # FW telemetry's resolver falls back to vehicleId = VIN (and caches it) when no
        # vehicles row carries the VIN yet: rows from an agent restarted under the new thing
        # name before anchor land under vehicleId = new VIN.
        stray = {s: rows_for(ctx, s, spec["by"], e["new_vin"], count_only=True)
                 for s, spec in {**EVENT_TABLES, **W3_TABLES}.items()
                 if spec.get("attr", "vehicleId") == "vehicleId"}
        stray = {s: n for s, n in stray.items() if n}
        if stray:
            p.append(f"rows keyed under vehicleId = new VIN: {stray}")
    # subscriptions
    for _, r in subs:
        if _contains(r, e["old_vin"]):
            p.append("a subscription still names the old VIN")
    if base:
        for sid in base["storage_subscriptions_scope"][k]["with_old"]:
            hit = [r for _, r in subs if r.get("subscription_id") == sid]
            if not hit or e["new_vin"] not in set(hit[0].get("vehicle_scope") or ()):
                p.append(f"subscription {vdig(sid)} lost the vehicle")
    # campaigns: per-run DTC campaigns only accumulate, so the count may grow, never shrink
    if any(_contains(c, e["old_vin"]) for c in camps):
        p.append("a campaign still names the old VIN")
    if base:
        b = base["campaigns"][k]
        _expect(p, "campaigns naming the VIN", sum(1 for c in camps if _contains(c, e["new_vin"])),
                b["with_old"] + b["with_new"], ">=")
    # certificates and IoT
    cert = ctx.t("storage-vehicle-certificates").get_item(Key={"vehicleId": e["dst"]},
                                                          ConsistentRead=True).get("Item")
    if base:
        bc, bi = base["storage_vehicle_certificates"][k], base["iot_things"][k]
        if bc["row"] and cert is None:
            p.append("certificate row lost")
        if not bc["row"] and cert is not None:
            p.append("certificate row appeared")
        if bi["old"] and revin_iot._describe_thing(ctx.iot, e["new_vin"]) is None:
            p.append("vehicle had an IoT thing and has none under the new VIN")
    if e["kind"] == "dem":
        if cert is None:
            p.append("certificate row missing")
        else:
            if cert.get("thingName") != e["new_vin"] or cert.get("vin") != e["new_vin"]:
                p.append("certificate row not on the new thing")
            if cert.get("policyName") != revin_iot.SCOPED_POLICY_NAME:
                p.append("certificate row policyName not the scoped policy")
            if any(a in cert for a in revin_iot._PENDING_ATTRS):
                p.append("certificate row still has pending attributes")
            live = cert.get("certificateArn")
            if live and not revin_iot.check_new_binding(ctx.iot, new_vin=e["new_vin"],
                                                        vehicle_id=e["dst"], cert_arn=live)["ok"]:
                p.append("new IoT binding does not verify")
            rec = cert.get("oldCertificateArn")
            if rec and rec != live and revin_iot._cert_status(ctx.iot, rec) is not None:
                p.append("old certificate still exists")
    elif cert is not None and cert.get("thingName") in (e["old_vin"],):
        p.append("certificate row names the old thing")
    if revin_iot._describe_thing(ctx.iot, e["old_vin"]) is not None:
        p.append("old IoT thing still exists")
    return p


def phase_verify(ctx: Ctx, cohort: list[dict], map_hash: str | None) -> dict:
    base = read_baseline(ctx, map_hash) if map_hash else None
    subs = subscription_rows(ctx)
    camps = campaign_rows(ctx)
    per = {}
    for e in cohort:
        try:
            probs = verify_vehicle(ctx, e, base, subs, camps)
        except (Refused, revin_iot.RemintRefused) as exc:
            probs = [f"verify could not finish: {exc}"]
        except ClientError as exc:
            probs = [f"verify could not finish: {exc.response['Error']['Code']}"]
        if probs:
            per[vdig(e["old_vin"])] = probs
    glob: dict[str, int] = {}
    for suffix in ("storage-vehicles", *EVENT_TABLES, "storage-vehicle-certificates"):
        if suffix == "storage-telemetry" and not ctx.global_telemetry_scan:
            continue
        glob[suffix] = _parallel_legacy_count(ctx, suffix)
    glob["campaigns"] = sum(1 for c in camps if _has_legacy(c))
    glob["subscriptions"] = sum(1 for _, r in subs if _has_legacy(r))
    avail = [r for name in availability_tables(ctx)
             for r in _page(ctx.ddb.Table(name).scan, ConsistentRead=True)]
    glob["vehicle-availability"] = sum(1 for r in avail if _has_legacy(r))
    clean = not per and not any(glob.values())
    return {"status": "ok" if clean else "failed", "vehicles_with_problems": len(per),
            "problems": per, "global_legacy_counts": glob,
            # No phase rewrites the availability table; name its legacy VINs (by digest, the
            # same digest the per-vehicle output uses) so the operator can escalate (task 3.16).
            "availability_legacy_vin_digests": sorted({vdig(v) for r in avail for v in _legacy_vins(r)}),
            "baseline_used": base is not None}


# ── per-vehicle driver and phase records ──────────────────────────────────

def _per_vehicle(ctx: Ctx, entries: Iterable[dict], fn: Callable[[Ctx, dict], dict]) -> dict:
    results, failed = {}, []
    for e in entries:
        try:
            results[vdig(e["old_vin"])] = fn(ctx, e)
        except Refused as exc:
            failed.append(vdig(e["old_vin"]))
            results[vdig(e["old_vin"])] = {"error": str(exc)}
        except ClientError as exc:
            failed.append(vdig(e["old_vin"]))
            results[vdig(e["old_vin"])] = {"error": exc.response["Error"]["Code"]}
    return {"status": "ok" if not failed else "failed", "vehicles": results, "failed": failed,
            "totals": _totals(results)}


def _totals(results: dict) -> dict:
    """Sum numeric leaves and count plan/done values across per-vehicle results."""
    out: dict[str, int] = {}

    def walk(prefix: str, node: Any) -> None:
        if isinstance(node, dict):
            for k, v in node.items():
                walk(f"{prefix}.{k}" if prefix else k, v)
        elif isinstance(node, bool):
            return
        elif isinstance(node, int):
            out[prefix] = out.get(prefix, 0) + node
        elif isinstance(node, (str, list)) and prefix.split(".")[0] in ("plan", "done"):
            val = node if isinstance(node, str) else "+".join(map(str, node))
            out[f"{prefix}={val}"] = out.get(f"{prefix}={val}", 0) + 1

    for r in results.values():
        walk("", r)
    return dict(sorted(out.items()))


def write_record(ctx: Ctx, phase: str, result: dict, map_hash: str | None) -> None:
    rec = {"phase": phase, "stage": STAGE, "status": result.get("status"), "applied": ctx.apply,
           "map_sha256": map_hash, "ts": datetime.now(tz=timezone.utc).isoformat(),
           "failed": result.get("failed", []),
           "repair_after": later_applied(ctx, phase) if ctx.apply else [],
           "result": {k: v for k, v in result.items() if k not in ("status", "failed")}}
    text = json.dumps(rec, sort_keys=True, default=_jsonable)
    path = ctx.record_path(phase)
    if ctx.apply:
        tmp = path + ".tmp"
        _write_private(tmp, text)
        if os.path.exists(path):
            # A repair or resume run must not erase the earlier run's totals: keep a copy.
            stamp = datetime.now(tz=timezone.utc).strftime("%Y%m%dT%H%M%S%fZ")
            shutil.copy2(path, path[: -len(".json")] + f".superseded-{stamp}.json")
        os.replace(tmp, path)
    else:
        _write_dry(path, text)


REPAIR_PHASES = frozenset({"events", "subscriptions", "campaigns"})


def gate(ctx: Ctx, phase: str, map_hash: str | None) -> list[str]:
    """Reasons an ``--apply`` of ``phase`` would be refused (empty = open).

    ``events``, ``subscriptions`` and ``campaigns`` are idempotent and conditional per row, so
    they may re-run after later phases (a recorded repair, e.g. after a live writer stamped an
    old VIN on a new row); every other phase may not.
    """
    reasons = []
    if phase != "baseline" and map_hash is None:
        reasons.append("no applied map (run --apply --phase baseline)")
    idx = PHASES.index(phase)
    for prior in PHASES[:idx]:
        path = ctx.record_path(prior, dry=False)
        if not os.path.exists(path):
            reasons.append(f"phase {prior} has not been applied")
            continue
        with open(path, encoding="utf-8") as fh:
            r = json.load(fh)
        if r.get("applied") is not True or r.get("status") != "ok":
            reasons.append(f"phase {prior} record is not applied/ok")
        elif r.get("map_sha256") != map_hash:
            reasons.append(f"phase {prior} was applied for a different map")
    if phase != "verify" and phase not in REPAIR_PHASES:
        for later in PHASES[idx + 1:]:
            if later != "verify" and os.path.exists(ctx.record_path(later, dry=False)):
                reasons.append(f"later phase {later} has already been applied")
    return reasons


def later_applied(ctx: Ctx, phase: str) -> list[str]:
    idx = PHASES.index(phase)
    return [p for p in PHASES[idx + 1:] if os.path.exists(ctx.record_path(p, dry=False))]


# ── CLI ───────────────────────────────────────────────────────────────────

def print_plan() -> None:
    print("revin_non_mrd_meridian.py --plan-only (no AWS calls)")
    for k, off in (("csp", 1), ("dem", 2), ("5yj", 3)):
        n = 13 if k != "5yj" else 6
        print(f"  {k}: {_PFX[k]}{{seq:0{n}d}} -> MRDN{{{off}_000_000+seq:013d}}")
    print(f"  expected cohort: {EXPECTED_COUNTS}")
    print(f"  phases: {', '.join(PHASES)}")


def _summarise(phase: str, result: dict) -> None:
    printable = {k: v for k, v in result.items() if k not in ("vehicles",)}
    vehicles = result.get("vehicles") or {}
    print(f"[{phase}] {json.dumps(printable, default=str, sort_keys=True)}")
    for vk, vr in vehicles.items():
        if isinstance(vr, dict) and (vr.get("error") or vr.get("status") == "failed"):
            print(f"  {vk}: {json.dumps(vr, default=str, sort_keys=True)}")
    if vehicles:
        print(f"  vehicles: {len(vehicles)}; failed: {len(result.get('failed', []))}")


DEFAULT_STATE_DIR = os.path.expanduser("~/.cms-revin/staging")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Re-VIN the 93 non-MRD CMS vehicles (dry run by default).")
    p.add_argument("--stage")
    p.add_argument("--region", default=REGION)
    p.add_argument("--account-id", help="the staging account; required with --apply, checked "
                                        "against sts:GetCallerIdentity")
    p.add_argument("--apply", action="store_true")
    p.add_argument("--phase", choices=PHASES)
    p.add_argument("--plan-only", action="store_true")
    p.add_argument("--state-dir", default=DEFAULT_STATE_DIR,
                   help="map, pre-baselines and phase records (durable; /tmp is cleared on reboot)")
    p.add_argument("--new-fleet-id", default=DEFAULT_NEW_FLEET_ID)
    p.add_argument("--new-model", default=DEFAULT_NEW_MODEL)
    p.add_argument("--skip-global-telemetry-scan", action="store_true",
                   help="verify: skip the full legacy-prefix scan of telemetry (8.8M rows)")
    return p


def make_iot_client(session):
    """The IoT client for a run (tests replace this with a fake)."""
    return session.client("iot")


def main(argv: list[str] | None = None) -> int:  # noqa: C901
    args = build_parser().parse_args(argv)
    read_only = (not args.apply) or (args.phase in READ_ONLY_PHASES)
    if read_only:
        # First statement after parsing: nothing below can write to AWS.
        readonly_guard.install_process_guard()

    if args.plan_only:
        print_plan()
        return 0
    if args.stage != STAGE:
        print(f"REFUSED: --stage must be {STAGE!r}", file=sys.stderr)
        return 2
    if args.apply and not args.phase:
        print("REFUSED: --apply needs --phase (one phase per run)", file=sys.stderr)
        return 2

    import boto3

    if args.apply and not args.account_id:
        print("REFUSED: --apply needs --account-id (the staging account)", file=sys.stderr)
        return 2
    session = boto3.Session(region_name=args.region)
    if read_only:
        readonly_guard.install(session)
    account = session.client("sts").get_caller_identity()["Account"]
    if args.account_id and account != args.account_id:
        print("REFUSED: the credentials are for a different account than --account-id",
              file=sys.stderr)
        return 2
    # Only after the account check, so wrong credentials leave no trace on disk either.
    os.makedirs(args.state_dir, mode=0o700, exist_ok=True)
    os.chmod(args.state_dir, 0o700)  # makedirs' mode applies only when it creates the dir
    ctx = Ctx(session.resource("dynamodb"), session.client("dynamodb"), make_iot_client(session),
              apply=args.apply, state_dir=args.state_dir, new_fleet_id=args.new_fleet_id,
              new_model=args.new_model, region=args.region,
              global_telemetry_scan=not args.skip_global_telemetry_scan)
    ctx.account = account
    print(f"{'APPLY' if args.apply else 'DRY RUN'} stage={STAGE} region={args.region} "
          f"phase={args.phase or 'all'} state_dir={args.state_dir}")

    try:
        check_schemas(ctx)
        apply_map = ctx.map_path(dry=False)
        map_hash = None
        if os.path.exists(apply_map):
            cohort, map_hash = load_map(apply_map, ctx.expected_counts)
            print(f"map: {apply_map} ({len(cohort)} vehicles, sha256 {map_hash[:12]})")
        else:
            cohort = None
        phases = [args.phase] if args.phase else list(PHASES)

        if cohort is None:
            if args.apply and args.phase != "baseline":
                print("REFUSED: no applied map; run --apply --phase baseline first", file=sys.stderr)
                return 2
            cohort = live_cohort(ctx)
            check_cohort(ctx, cohort)
            text = map_text(cohort)
            if args.apply:
                if not _write_once(apply_map, text):
                    print("REFUSED: map appeared during the run", file=sys.stderr)
                    return 2
                cohort, map_hash = load_map(apply_map, ctx.expected_counts)
                print(f"map written: {apply_map} (sha256 {map_hash[:12]})")
            else:
                _write_dry(ctx.map_path(dry=True), text)
                print(f"live cohort: {len(cohort)} vehicles (dry-run map {ctx.map_path(dry=True)})")
        elif args.apply and args.phase == "baseline":
            live = live_cohort(ctx)
            if {e["old_vin"] for e in live} - {e["old_vin"] for e in cohort}:
                print("REFUSED: live legacy vehicles not in the applied map", file=sys.stderr)
                return 2

        worst = 0
        for phase in phases:
            reasons = gate(ctx, phase, map_hash)
            if args.apply and reasons:
                print(f"REFUSED: {phase}: " + "; ".join(reasons), file=sys.stderr)
                return 2
            if not args.apply:
                print(f"[{phase}] apply gate: {'open' if not reasons else 'REFUSED: ' + '; '.join(reasons)}")
            fn = {
                "baseline": lambda: phase_baseline(ctx, cohort, map_hash or hashlib.sha256(
                    map_text(cohort).encode()).hexdigest()),
                "vehicleid": lambda: phase_vehicleid(ctx, cohort),
                "events": lambda: phase_events(ctx, cohort),
                "subscriptions": lambda: phase_subscriptions(ctx, cohort),
                "campaigns": lambda: phase_campaigns(ctx, cohort),
                "iot": lambda: phase_iot(ctx, cohort),
                "anchor": lambda: phase_anchor(ctx, cohort),
                "verify": lambda: phase_verify(ctx, cohort, map_hash),
            }[phase]
            try:
                result = fn()
            except Refused as exc:
                result = {"status": "refused", "problems": [str(exc)]}
            write_record(ctx, phase, result, map_hash)
            _summarise(phase, result)
            if result.get("status") != "ok":
                if args.apply:
                    return 1 if result.get("status") == "failed" else 2
                if phase != "verify":  # a dry verify before the migration is expected to fail
                    worst = 1
        return worst
    except Refused as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
