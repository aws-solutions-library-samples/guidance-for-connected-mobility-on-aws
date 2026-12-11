#!/usr/bin/env python3
"""Live verification of FI ground-and-book → service lane → return-to-service.

Spec: .kiro/specs/2026-11-02-fi-ground-book-return (AVX repo) Group 5 task 5.1.
Run after the deploy described in deploy-plan.md.

Parts (run one at a time with ``--part``):
  pre              Find a car the user already approved with ground-and-book in the
                   browser.  Never approves anything itself.  Takes ``--vehicle-id``
                   or searches the four staging demo fleets.  Records discovery to
                   ``--manifest``.
  booked           Grounding row open (findingId, actionId present, no returnedAt);
                   booking Action ``in_progress`` with ``target_ref`` = DMS ``ro_id``;
                   DMS RO carries ``avx_action_id`` = bare UUID and a ``need_id`` line.
  advance          SKIP (exit 2) while the DMS RO status is not ``Ready``; reads only.
  repaired         CMS health-cache row for each fault code has ``repairRef`` = the RO
                   and ``repairedOn >= lastSeen``.
  returned         Grounding row closed by ``simulated-fleet-operator`` with
                   ``returnedByKind == "simulated_fleet_operator"`` and
                   ``returnEvidence`` naming the RO.
  negative_control Finds a car the stand-in must not return (open FI fault grounding
                   with at least one unrepaired code in the health cache) and verifies
                   that ``fault_repair_blockers`` returns ``fault_not_repaired``.

Read-only: the script never approves, books, grounds, or returns anything.  All writes
in this workflow are the user's browser approval and the scheduled stand-in job.

Table names derived from deployment/stacks/ui_stack.py (file:line):
  groundings   cms-{stage}-storage-vehicle-groundings   ui_stack.py:3160
  avx-findings vsa-{stage}-avx-findings                  ui_stack.py:3167
  avx-actions  vsa-{stage}-avx-actions                   ui_stack.py:4164
  dms-ros      dms-{stage}-repair-orders                 fi_stand_ins.py:59

Health view (repaired, negative_control):
  Loaded via index._health_views("faults", "faults", shard=health_refresh.vin_shard(vin))[0]
  — the same call the FI faults route uses — so the key path is always correct.
  The Lambda env vars are read with lambda:GetFunctionConfiguration before the FI modules
  are imported so lifecycle_cache can resolve the S3 bucket and table names.
  Gate: health_source.fault_repair_blockers(vin, codes, view).
  (services/fleet_intelligence/index.py:~3438; health_source.py:527)

AVX findings by_vin GSI:
  "by_vin" on vsa-{stage}-avx-findings  (fi_action_queue.py:2377)

Open groundings GSI:
  "open-groundings-index" pk=openFleetId  (groundings.py:OPEN_INDEX)

decision_id(finding_id):
  sha256(f"{finding_id}|fi-decision")[:32] formatted as AVX-ACT-...
  (fi_action_queue.py:decision_id:711-714)

avx_action_id in DMS RO:
  booking_action_id with "AVX-ACT-" prefix stripped
  (executors/dms.py:_dms_correlation_id:95-106)

LIVE_TESTS=1 required.  Exit 0=pass, 1=fail, 2=skip.
"""
from __future__ import annotations

import argparse
import datetime
import hashlib
import json
import os
import re
import sys
from pathlib import Path
from typing import Any

_SCRIPTS = Path(__file__).resolve().parent

# Demo fleet IDs the sim-operator-return job targets (set_sim_operator_fleets.py:DEMO_FLEET_IDS).
_DEMO_FLEET_IDS = (
    "demo-lastmile-delivery",
    "demo-field-service",
    "demo-city-public",
    "demo-rental-carshare",
)

_OPEN_INDEX = "open-groundings-index"   # groundings.py:OPEN_INDEX
_BY_VIN_INDEX = "by_vin"                # fi_action_queue.py:2377
_FH_AGENT = "agent-fi-fleet-health"     # fi_ground_book.py:_FH_AGENT
_SIM_SUB = "simulated-fleet-operator"
_SIM_KIND = "simulated_fleet_operator"
# AVX Action ID regex (sim_operator.py:_ACTION_ID_RE)
_ACTION_ID_RE = re.compile(
    r"^AVX-ACT-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)


# ─── pure helpers ─────────────────────────────────────────────────────────────

def _decision_id(finding_id: str) -> str:
    """AVX action_id for a Finding  (fi_action_queue.py:decision_id:711-714)."""
    h = hashlib.sha256(f"{finding_id}|fi-decision".encode()).hexdigest()[:32]
    return f"AVX-ACT-{h[0:8]}-{h[8:12]}-{h[12:16]}-{h[16:20]}-{h[20:32]}"


def _dms_correlation_id(action_id: str) -> str | None:
    """Bare UUID DMS receives as avx_action_id  (executors/dms.py:_dms_correlation_id:95-106)."""
    prefix = "AVX-ACT-"
    candidate = action_id[len(prefix):] if action_id.startswith(prefix) else action_id
    # UUID pattern: 8-4-4-4-12 hex
    if re.match(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$",
                candidate):
        return candidate
    return None


def _is_fi_fault_row(row: dict) -> bool:
    """True iff the row is an FI fault grounding eligible for automated return.

    Source: sim_operator.py:_is_fi_fault_row
    """
    return (
        row.get("reason") == "fault"
        and bool(row.get("findingId"))
        and bool(row.get("approverSub"))
        and bool(_ACTION_ID_RE.match(str(row.get("actionId") or "")))
    )


def _parse_date(s: Any) -> datetime.date | None:
    """ISO-8601 string → date, or None (health_source.py:_parse_date)."""
    if not isinstance(s, str):
        return None
    try:
        return datetime.date.fromisoformat(s[:10])
    except ValueError:
        return None


# ─── Lambda env helper ────────────────────────────────────────────────────────

def _fi_function_name(lam: Any, stage: str) -> str:
    """Find the FI Lambda function name by prefix (same as measure_sim_operator_dry_run.py)."""
    prefix = f"cms-{stage}-ui-FleetIntelligenceFunction"
    names = [
        f["FunctionName"]
        for page in lam.get_paginator("list_functions").paginate()
        for f in page["Functions"]
        if f["FunctionName"].startswith(prefix)
    ]
    if len(names) != 1:
        raise SystemExit(f"expected one {prefix}* Lambda function, found {len(names)}")
    return names[0]


# ─── DynamoDB query helpers ────────────────────────────────────────────────────

def _open_groundings_for_vehicle(groundings_table: Any, vehicle_id: str) -> list[dict]:
    """Query base-table pk=vehicleId, all pages; return rows without returnedAt.

    Source: groundings.py:open_groundings_for_vehicle
    """
    from boto3.dynamodb.conditions import Key  # noqa: PLC0415
    kwargs: dict[str, Any] = {"KeyConditionExpression": Key("vehicleId").eq(vehicle_id)}
    items: list[dict] = []
    while True:
        r = groundings_table.query(**kwargs)
        items.extend(r.get("Items") or [])
        lk = r.get("LastEvaluatedKey")
        if not lk:
            break
        kwargs["ExclusiveStartKey"] = lk
    return [row for row in items if not row.get("returnedAt")]


def _open_groundings_for_fleet(groundings_table: Any, fleet_id: str) -> list[dict]:
    """Query open-groundings-index GSI pk=openFleetId, all pages.

    Source: groundings.py:open_groundings_for_fleet
    """
    from boto3.dynamodb.conditions import Key  # noqa: PLC0415
    kwargs: dict[str, Any] = {
        "IndexName": _OPEN_INDEX,
        "KeyConditionExpression": Key("openFleetId").eq(fleet_id),
    }
    items: list[dict] = []
    while True:
        r = groundings_table.query(**kwargs)
        items.extend(r.get("Items") or [])
        lk = r.get("LastEvaluatedKey")
        if not lk:
            break
        kwargs["ExclusiveStartKey"] = lk
    return items


def _by_vin_query(avx_findings_table: Any, vin: str) -> list[dict]:
    """Query by_vin GSI on AVX findings, all pages  (fi_action_queue.py:2377)."""
    from boto3.dynamodb.conditions import Key  # noqa: PLC0415
    kwargs: dict[str, Any] = {
        "IndexName": _BY_VIN_INDEX,
        "KeyConditionExpression": Key("vin").eq(vin),
    }
    items: list[dict] = []
    while True:
        r = avx_findings_table.query(**kwargs)
        items.extend(r.get("Items") or [])
        lk = r.get("LastEvaluatedKey")
        if not lk:
            break
        kwargs["ExclusiveStartKey"] = lk
    return items


# ─── manifest helpers ─────────────────────────────────────────────────────────

def _load_manifest(path: str) -> dict:
    if os.path.exists(path):
        with open(path) as f:
            return json.load(f)
    return {}


def _save_manifest(path: str, data: dict) -> None:
    with open(path, "w") as f:
        json.dump(data, f, indent=2)
    print(f"  manifest written to {path}", flush=True)


# ─── Results collector ────────────────────────────────────────────────────────

class Results:
    def __init__(self) -> None:
        self.rows: list[tuple[str, str, str]] = []

    def check(self, item: str, ok: bool, detail: str) -> bool:
        label = "PASS" if ok else "FAIL"
        self.rows.append((item, label, detail))
        print(f"  [{label}] {item}: {detail}", flush=True)
        return ok

    def note(self, item: str, detail: str) -> None:
        self.rows.append((item, "NOTE", detail))
        print(f"  [NOTE] {item}: {detail}", flush=True)

    @property
    def failed(self) -> bool:
        return any(r[1] == "FAIL" for r in self.rows)


# ─── part implementations ─────────────────────────────────────────────────────

def run_pre(
    vehicle_id: str | None,
    stage: str,
    ddb: Any,
    res: Results,
    manifest_path: str,
) -> bool:
    """Find a car the user approved with ground-and-book; write manifest.

    ``vehicle_id``: if given, query groundings for that specific vehicleId.
    Otherwise, search the four staging demo fleets via the open-groundings GSI.
    Never approves anything.
    """
    groundings_t = ddb.Table(f"cms-{stage}-storage-vehicle-groundings")
    findings_t = ddb.Table(f"vsa-{stage}-avx-findings")
    actions_t = ddb.Table(f"vsa-{stage}-avx-actions")

    # ── Find a grounding row ───────────────────────────────────────────────────
    grounding_row: dict | None = None
    if vehicle_id:
        open_rows = _open_groundings_for_vehicle(groundings_t, vehicle_id)
        grounding_row = next((r for r in open_rows if _is_fi_fault_row(r)), None)
    else:
        for fleet_id in _DEMO_FLEET_IDS:
            rows = _open_groundings_for_fleet(groundings_t, fleet_id)
            grounding_row = next((r for r in rows if _is_fi_fault_row(r)), None)
            if grounding_row:
                break

    ok = res.check(
        "pre.grounding_found",
        grounding_row is not None,
        f"FI fault grounding found for vehicleId={vehicle_id!r}" if grounding_row
        else "no FI fault grounding found; pass --vehicle-id or approve one in the browser first",
    )
    if not ok:
        return False

    assert grounding_row is not None
    vin = str(grounding_row.get("vin") or "")
    fleet_id = str(grounding_row.get("fleetId") or "")
    vid = str(grounding_row.get("vehicleId") or "")
    gnd_action_id = str(grounding_row.get("actionId") or "")
    gnd_finding_id = str(grounding_row.get("findingId") or "")
    fault_codes: list[str] = grounding_row.get("faultCodes") or []

    res.note("pre.vehicle",
             f"vehicleId={vid!r} vin={vin!r} fleet={fleet_id!r} "
             f"groundedAt={grounding_row.get('groundedAt')!r}")
    res.note("pre.grounding",
             f"grounding actionId={gnd_action_id!r} findingId={gnd_finding_id!r} "
             f"faultCodes={fault_codes}")

    # ── Find the paired booking Finding via by_vin ────────────────────────────
    findings = _by_vin_query(findings_t, vin)
    booking_finding = next((
        f for f in findings
        if f.get("agent_id") == _FH_AGENT
        and isinstance(f.get("recommended_action"), dict)
        and f["recommended_action"].get("action_kind") == "book_fleet_service"
    ), None)
    ok = res.check(
        "pre.booking_finding",
        booking_finding is not None,
        f"book_fleet_service Finding found for vin={vin!r}" if booking_finding
        else f"no book_fleet_service Finding on by_vin for vin={vin!r}",
    )
    if not ok:
        return False

    assert booking_finding is not None
    bk_fid = str(booking_finding.get("finding_id") or "")
    bk_action_id = _decision_id(bk_fid)

    # ── Read the booking Action ────────────────────────────────────────────────
    bk_action_resp = actions_t.get_item(Key={"action_id": bk_action_id})
    bk_action = bk_action_resp.get("Item")
    ok = res.check(
        "pre.booking_action",
        bk_action is not None,
        f"booking Action {bk_action_id!r} found" if bk_action
        else f"booking Action {bk_action_id!r} not found (browser may not have approved yet)",
    )
    if not ok:
        return False

    assert bk_action is not None
    bk_status = bk_action.get("status")
    res.note("pre.booking_status", f"booking Action status={bk_status!r}")

    # ── Write manifest ─────────────────────────────────────────────────────────
    manifest = _load_manifest(manifest_path)
    manifest.update({
        "vehicle_id": vid,
        "vin": vin,
        "fleet_id": fleet_id,
        "grounding_action_id": gnd_action_id,
        "grounding_finding_id": gnd_finding_id,
        "booking_finding_id": bk_fid,
        "booking_action_id": bk_action_id,
        "fault_codes": fault_codes,
    })
    _save_manifest(manifest_path, manifest)
    return True


def run_booked(stage: str, ddb: Any, res: Results, manifest_path: str) -> bool:
    """Verify grounding open, booking in_progress with target_ref, DMS RO fields correct.

    The user has approved ground-and-book via the browser.  The booking Action
    should now be ``in_progress`` with ``target_ref`` = the DMS RO id (set by
    AVX's DMS executor: executors/dms.py:468).  The DMS RO should have
    ``avx_action_id`` = bare UUID (dms.py:_dms_correlation_id) and a line with
    ``need_id`` set (fi_stand_ins.py:101-117).
    """
    manifest = _load_manifest(manifest_path)
    vid = manifest.get("vehicle_id")
    gnd_action_id = manifest.get("grounding_action_id")
    bk_action_id = manifest.get("booking_action_id")
    if not vid or not gnd_action_id or not bk_action_id:
        res.check("booked.manifest", False,
                  "manifest missing vehicle_id/grounding_action_id/booking_action_id; "
                  "run pre first")
        return False

    groundings_t = ddb.Table(f"cms-{stage}-storage-vehicle-groundings")
    actions_t = ddb.Table(f"vsa-{stage}-avx-actions")
    dms_t = ddb.Table(f"dms-{stage}-repair-orders")

    # ── 1. Grounding row open ─────────────────────────────────────────────────
    open_rows = _open_groundings_for_vehicle(groundings_t, vid)
    g_row = next((r for r in open_rows if r.get("actionId") == gnd_action_id), None)
    ok = res.check(
        "booked.grounding_open",
        g_row is not None,
        f"grounding actionId={gnd_action_id!r} still open (no returnedAt)" if g_row
        else f"grounding actionId={gnd_action_id!r} not found or already closed",
    )
    if not ok:
        return False
    assert g_row is not None
    res.check(
        "booked.grounding_has_ids",
        bool(g_row.get("findingId")) and bool(g_row.get("actionId")),
        f"findingId={g_row.get('findingId')!r} actionId={g_row.get('actionId')!r}",
    )

    # ── 2. Booking Action in_progress with target_ref ─────────────────────────
    bk_resp = actions_t.get_item(Key={"action_id": bk_action_id})
    bk_action = bk_resp.get("Item")
    ok = res.check(
        "booked.booking_action_exists",
        bk_action is not None,
        f"booking Action {bk_action_id!r}" + (" found" if bk_action else " NOT FOUND"),
    )
    if not ok:
        return False
    assert bk_action is not None

    bk_status = bk_action.get("status")
    res.check(
        "booked.booking_status",
        bk_status == "in_progress",
        f"status={bk_status!r} (want in_progress)",
    )

    ro_id = bk_action.get("target_ref")
    ok = res.check(
        "booked.booking_has_target_ref",
        isinstance(ro_id, str) and bool(ro_id.strip()),
        f"target_ref={ro_id!r} (DMS ro_id set by AVX executor once RO is created)",
    )
    if not ok:
        return False
    assert isinstance(ro_id, str)

    # ── 3. DMS RO has avx_action_id + need_id line ────────────────────────────
    dms_resp = dms_t.get_item(Key={"ro_id": ro_id})
    dms_ro = dms_resp.get("Item")
    ok = res.check(
        "booked.dms_ro_exists",
        dms_ro is not None,
        f"DMS RO ro_id={ro_id!r}" + (" found" if dms_ro else " NOT FOUND"),
    )
    if not ok:
        return False
    assert dms_ro is not None

    # avx_action_id is the bare UUID after stripping "AVX-ACT-" (executors/dms.py:_dms_correlation_id)
    expected_correlation = _dms_correlation_id(bk_action_id)
    res.check(
        "booked.ro_avx_action_id",
        expected_correlation is not None and dms_ro.get("avx_action_id") == expected_correlation,
        f"avx_action_id={dms_ro.get('avx_action_id')!r} (want {expected_correlation!r})",
    )

    # need_id line (fi_stand_ins.py:101-117; set by executors/dms.py:_fleet_service_body)
    lines = dms_ro.get("lines") or []
    has_need_id = any(
        isinstance(ln.get("need_id"), str) and ln["need_id"].strip()
        for ln in lines
    )
    res.check(
        "booked.ro_need_id_line",
        has_need_id,
        f"lines[*].need_id present: {has_need_id} "
        f"(need_ids={[ln.get('need_id') for ln in lines]!r})",
    )

    # Update manifest with ro_id for later parts.
    manifest["ro_id"] = ro_id
    _save_manifest(manifest_path, manifest)
    return True


def run_advance(stage: str, ddb: Any, res: Results, manifest_path: str) -> int:
    """Return 0 if DMS RO is Ready, 2 (SKIP) if not Ready yet, 1 on error.

    DMS stand-in advances ROs once a day at 05:40 UTC: Draft→InProgress on day 1,
    InProgress→Ready on day 2 for p0 codes (no parts required).
    Source: fi_stand_ins.py:Q1 state machine.
    """
    manifest = _load_manifest(manifest_path)
    ro_id = manifest.get("ro_id")
    if not ro_id:
        res.check("advance.manifest", False,
                  "manifest missing ro_id; run booked first")
        return 1

    dms_t = ddb.Table(f"dms-{stage}-repair-orders")
    dms_resp = dms_t.get_item(Key={"ro_id": ro_id})
    dms_ro = dms_resp.get("Item")
    ok = res.check(
        "advance.dms_ro_exists",
        dms_ro is not None,
        f"DMS RO {ro_id!r}" + (" found" if dms_ro else " NOT FOUND"),
    )
    if not ok:
        return 1

    assert dms_ro is not None
    status = str(dms_ro.get("status") or "unknown")
    if status != "Ready":
        print(
            f"  [SKIP] advance.ro_status: status={status!r} — not Ready yet; "
            "re-run after the dealer stand-in job at 05:40 UTC",
            flush=True,
        )
        return 2

    res.check("advance.ro_status", True, f"status={status!r} ✓")
    return 0


def run_repaired(
    stage: str,
    ddb: Any,
    res: Results,
    manifest_path: str,
    *,
    health_view_fn: Any,
    fault_repair_blockers_fn: Any,
) -> bool:
    """Check health cache has repairRef=ro_id for every fault code.

    Uses the FI code's own view loader (``health_view_fn``) and the real gate
    (``fault_repair_blockers_fn``) so the check is identical to the stand-in's.
    Additionally asserts that each code's ``repairRef`` equals the RO id from the
    manifest (the gate only checks that a non-empty ref exists).

    Both callables are injected to allow test stubs:
      health_view_fn(vin) → view dict or raises lifecycle_cache.ViewUnavailable
      fault_repair_blockers_fn(vin, codes, view) → (reason|None, blocked_codes)
    """
    manifest = _load_manifest(manifest_path)
    vin = manifest.get("vin")
    ro_id = manifest.get("ro_id")
    fault_codes: list[str] = manifest.get("fault_codes") or []
    if not vin or not ro_id:
        res.check("repaired.manifest", False,
                  "manifest missing vin or ro_id; run booked first")
        return False

    # Load the same view the FI faults route passes the gate.
    try:
        view = health_view_fn(vin)
    except Exception:  # noqa: BLE001  (lifecycle_cache.ViewUnavailable or I/O error)
        res.check("repaired.health_view_loaded", False,
                  "health view unavailable (ViewUnavailable from health_view_fn)")
        return False
    res.check("repaired.health_view_loaded", True, "health view loaded")

    # Gate: same check the stand-in runs before calling return_to_service_core.
    reason, blocked = fault_repair_blockers_fn(vin, fault_codes, view)
    ok = res.check(
        "repaired.fault_repair_gate",
        reason is None,
        f"fault_repair_blockers → reason={reason!r} blocked={blocked}"
        if reason else "gate passed — all codes accepted",
    )
    if not ok:
        return False

    # Additional check: each code's repairRef must equal the specific ro_id from the manifest.
    items_by_code: dict[str, dict] = {}
    for row in view.get("items") or []:
        if row.get("vin") == vin:
            items_by_code[str(row.get("code") or "")] = row

    all_pass = True
    for code in sorted(set(fault_codes)):
        row = items_by_code.get(code)
        if row is None:
            # Shouldn't happen if the gate passed, but be defensive.
            ok = res.check(
                f"repaired.{code}.repair_ref",
                False,
                f"no row for code={code!r} in view after gate passed (unexpected)",
            )
            all_pass = all_pass and ok
            continue
        ok = res.check(
            f"repaired.{code}.repair_ref",
            row.get("repairRef") == ro_id,
            f"repairRef={row.get('repairRef')!r} (want {ro_id!r})",
        )
        all_pass = all_pass and ok
    return all_pass


def run_returned(stage: str, ddb: Any, res: Results, manifest_path: str) -> bool:
    """Check grounding row closed by simulated-fleet-operator with returnEvidence naming ro_id.

    The sim-operator-return job (D5) calls return_to_service_core which writes:
    returnedBySub="simulated-fleet-operator", returnedByKind="simulated_fleet_operator",
    returnEvidence={codes: {code: {repairRef, repairedOn, lastSeen}}, dataAsOf}
    (health_source.py:fault_repair_accepted_refs; groundings.py:return_to_service)
    """
    manifest = _load_manifest(manifest_path)
    vid = manifest.get("vehicle_id")
    gnd_action_id = manifest.get("grounding_action_id")
    ro_id = manifest.get("ro_id")
    if not vid or not gnd_action_id:
        res.check("returned.manifest", False,
                  "manifest missing vehicle_id or grounding_action_id; run pre first")
        return False

    groundings_t = ddb.Table(f"cms-{stage}-storage-vehicle-groundings")
    # The row is no longer in the open index; read from base table by pk+sk.
    resp = groundings_t.get_item(
        Key={"vehicleId": vid, "actionId": gnd_action_id}
    )
    row = resp.get("Item")
    ok = res.check(
        "returned.grounding_exists",
        row is not None,
        f"grounding row vehicleId={vid!r} actionId={gnd_action_id!r}"
        + (" found" if row else " NOT FOUND"),
    )
    if not ok:
        return False
    assert row is not None

    res.check(
        "returned.row_closed",
        bool(row.get("returnedAt")),
        f"returnedAt={row.get('returnedAt')!r} (must be set)",
    )
    res.check(
        "returned.returned_by_sub",
        row.get("returnedBySub") == _SIM_SUB,
        f"returnedBySub={row.get('returnedBySub')!r} (want {_SIM_SUB!r})",
    )
    res.check(
        "returned.returned_by_kind",
        row.get("returnedByKind") == _SIM_KIND,
        f"returnedByKind={row.get('returnedByKind')!r} (want {_SIM_KIND!r})",
    )

    # returnEvidence names the RO (health_source.py:fault_repair_accepted_refs)
    evidence = row.get("returnEvidence") or {}
    codes_map: dict = evidence.get("codes") if isinstance(evidence, dict) else {}
    has_ro = (
        isinstance(codes_map, dict)
        and ro_id is not None
        and any(
            isinstance(v, dict) and v.get("repairRef") == ro_id
            for v in codes_map.values()
        )
    )
    if ro_id:
        res.check(
            "returned.evidence_names_ro",
            has_ro,
            f"returnEvidence.codes[*].repairRef contains {ro_id!r}: {has_ro}",
        )
    else:
        res.note("returned.evidence_names_ro", "ro_id absent from manifest; skipping evidence check")
    return True


def run_negative_control(
    stage: str,
    ddb: Any,
    res: Results,
    manifest_path: str,
    negative_vehicle_id: str | None,
    *,
    health_view_fn: Any,
    fault_repair_blockers_fn: Any,
) -> bool:
    """Verify a car with an unrepaired code is refused with fault_not_repaired.

    Both callables are injected to allow test stubs (see run_repaired docstring).
    """
    manifest = _load_manifest(manifest_path)
    main_vid = manifest.get("vehicle_id")
    vid = negative_vehicle_id or manifest.get("negative_vehicle_id")

    groundings_t = ddb.Table(f"cms-{stage}-storage-vehicle-groundings")

    # ── Find a candidate ───────────────────────────────────────────────────────
    neg_row: dict | None = None
    if vid:
        open_rows = _open_groundings_for_vehicle(groundings_t, vid)
        neg_row = next((r for r in open_rows if _is_fi_fault_row(r)), None)
    else:
        for fleet_id in _DEMO_FLEET_IDS:
            rows = _open_groundings_for_fleet(groundings_t, fleet_id)
            for r in rows:
                if _is_fi_fault_row(r) and r.get("vehicleId") != main_vid:
                    neg_row = r
                    break
            if neg_row:
                break

    ok = res.check(
        "neg_ctrl.candidate_found",
        neg_row is not None,
        "found car with open FI fault grounding" if neg_row
        else "no candidate found; pass --negative-vehicle-id or wait for another grounded car",
    )
    if not ok:
        return False
    assert neg_row is not None

    neg_vin = str(neg_row.get("vin") or "")
    neg_codes: list[str] = neg_row.get("faultCodes") or []
    res.note("neg_ctrl.car",
             f"vehicleId={neg_row.get('vehicleId')!r} vin={neg_vin!r} codes={neg_codes}")

    # Load the health view via the FI code's loader.
    try:
        view = health_view_fn(neg_vin)
    except Exception:  # noqa: BLE001  (lifecycle_cache.ViewUnavailable or I/O error)
        res.check("neg_ctrl.health_view_loaded", False,
                  "health view unavailable (ViewUnavailable from health_view_fn)")
        return False
    res.check("neg_ctrl.health_view_loaded", True, "health view loaded")

    # Check gate refusal.
    reason, unrepaired = fault_repair_blockers_fn(neg_vin, neg_codes, view)
    ok = res.check(
        "neg_ctrl.gate_refuses",
        reason == "fault_not_repaired" and bool(unrepaired),
        f"fault_repair_blockers → reason={reason!r} unrepaired={unrepaired} "
        "(stand-in would be refused for this car)",
    )
    res.note("neg_ctrl.unrepaired_codes", f"{unrepaired}")
    return ok


# ─── entry point ──────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    if os.environ.get("LIVE_TESTS") != "1":
        print(
            "SKIPPED: set LIVE_TESTS=1.  This script reads real staging tables "
            "and S3 health-cache objects; no writes are made."
        )
        return 2

    # readonly_guard must be imported from the scripts directory and installed BEFORE
    # any boto3 client or resource is created.
    sys.path.insert(0, str(_SCRIPTS))
    import readonly_guard  # noqa: PLC0415
    readonly_guard.install_process_guard()

    import boto3  # noqa: PLC0415

    ap = argparse.ArgumentParser(description=__doc__[:80])
    ap.add_argument("--part",
                    choices=("pre", "booked", "advance", "repaired",
                             "returned", "negative_control"),
                    required=True)
    ap.add_argument("--manifest",
                    default="/tmp/live_verify_fi_ground_book_manifest.json",
                    help="JSON manifest path for cross-part state")
    ap.add_argument("--vehicle-id", dest="vehicle_id", default=None,
                    help="(pre) vehicleId to look up; otherwise searches demo fleets")
    ap.add_argument("--negative-vehicle-id", dest="negative_vehicle_id", default=None,
                    help="(negative_control) vehicleId for the negative-control car")
    ap.add_argument("--stage", default="staging")
    ap.add_argument("--region", default="us-west-2")
    args = ap.parse_args(argv)

    if args.stage != "staging":
        raise SystemExit("staging only — this script targets staging resources")

    # Load Lambda env vars so the FI modules can resolve table/bucket names.
    lam = boto3.client("lambda", region_name=args.region)
    fn_name = _fi_function_name(lam, args.stage)
    env_cfg = lam.get_function_configuration(FunctionName=fn_name)
    os.environ.update(env_cfg.get("Environment", {}).get("Variables", {}))
    os.environ["AWS_REGION"] = os.environ["AWS_DEFAULT_REGION"] = args.region

    # Import the FI service code from the repo root (same as measure_sim_operator_dry_run.py).
    sys.path.insert(0, str(_SCRIPTS.parents[1]))
    from services.fleet_intelligence import index as _fi_index       # noqa: PLC0415
    from services.fleet_intelligence import health_source as _fi_hs  # noqa: PLC0415
    from services.fleet_intelligence import health_refresh as _fi_hr  # noqa: PLC0415

    health_view_fn = lambda v: _fi_index._health_views(  # noqa: E731
        "faults", "faults", shard=_fi_hr.vin_shard(v))[0]
    fault_repair_blockers_fn = _fi_hs.fault_repair_blockers

    ddb = boto3.resource("dynamodb", region_name=args.region)

    res = Results()
    print(f"\npart={args.part!r}  stage={args.stage}  manifest={args.manifest!r}", flush=True)

    if args.part == "pre":
        ok = run_pre(args.vehicle_id, args.stage, ddb, res, args.manifest)
    elif args.part == "booked":
        ok = run_booked(args.stage, ddb, res, args.manifest)
    elif args.part == "advance":
        rc = run_advance(args.stage, ddb, res, args.manifest)
        if rc == 2:
            return 2
        ok = rc == 0
    elif args.part == "repaired":
        ok = run_repaired(args.stage, ddb, res, args.manifest,
                          health_view_fn=health_view_fn,
                          fault_repair_blockers_fn=fault_repair_blockers_fn)
    elif args.part == "returned":
        ok = run_returned(args.stage, ddb, res, args.manifest)
    elif args.part == "negative_control":
        ok = run_negative_control(
            args.stage, ddb, res, args.manifest, args.negative_vehicle_id,
            health_view_fn=health_view_fn,
            fault_repair_blockers_fn=fault_repair_blockers_fn,
        )
    else:  # pragma: no cover
        raise SystemExit(f"unknown part: {args.part!r}")

    print("\nSummary", flush=True)
    for item, status, detail in res.rows:
        if status in ("PASS", "FAIL"):
            print(f"  {status:4}  {item}: {detail}")
    passed = sum(r[1] == "PASS" for r in res.rows)
    failed = sum(r[1] == "FAIL" for r in res.rows)
    verdict = "FAIL" if res.failed else "PASS"
    print(f"\n{verdict}: {passed} passed, {failed} failed")
    return 1 if res.failed else 0


if __name__ == "__main__":
    sys.exit(main())
