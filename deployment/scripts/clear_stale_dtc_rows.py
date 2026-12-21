#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Bulk-clear stale and orphaned ACTIVE dtc-history rows.

Spec: .kiro/specs/2026-09-29-dtc-clear-and-injection-truth-model/ (Group 6, task 6.2)

DRY-RUN by default.  Pass --apply to write.  The staleness cutoff is
REQUIRED via --older-than-days (DU-2: the agreed value is 30).  The blast-radius
ceiling is REQUIRED via --max-rows (applied only when --apply is set; a dry-run
with more eligible rows than the ceiling is a warning, not an abort).

Eligibility vs. audit verdict
------------------------------
This script RE-DERIVES eligibility from first principles rather than consuming
the verdicts emitted by audit_dtc_active_rows.py.  Both scripts delegate to
``classify_vehicle_data_source`` in ``services/_shared/vehicle_data_source.py``
(the single source of truth), so their conclusions agree on every row:

  audit KEEP        → clear_script: fault_state_refused  (never cleared)
  audit REINJECT    → clear_script: eligible             (cleared if stale enough)
  audit ORPHAN      → clear_script: eligible             (cleared)
  audit CLEAR_STALE → clear_script: cloud_vehicle_refused (refused; see Guard 2)

The deliberate divergence on CLEAR_STALE is by design (spec § D-5): cloud-telemetry
rows whose status is owned by Flink re-assert as NEW ACTIVE on the next canonical
message, so the clear silently undoes itself.  Pass --include-oem1 only after
establishing on ONE row that the cleared state persists.

Which rows are eligible
-----------------------
A row is cleared when ALL of the following hold:

  1. status == 'ACTIVE'
  2. age > --older-than-days  (based on firstSeenAt; rows with no firstSeenAt
     use the row's timestamp as the fallback — that is always older than now)
  3. The VEHICLE's data source is NOT cloud-classified (spec § D-5 corollary: the
     row cannot tell you — a row with source='flink-maintenance-processor' on a
     cloud-telemetry vehicle must be refused just as surely as one whose source is
     'oem1-uds-dtc').  Cloud classification uses the same dual-read as the audit:
       - vehicle.dataSource in {cloud-telemetry, cloud-oem1} → cloud
       - vehicle.oem_source == 'oem1' (legacy fallback, absent dataSource) → cloud
     This check can be overridden with --include-oem1, but ONLY AFTER establishing
     on ONE row that the cleared state persists.
  4. The vehicle has NO live faultState entry carrying this code.  Such rows
     are vehicle-backed and must go through the vehicle path (spec § D-1).

Write semantics (UpdateItem only — never DeleteItem)
----------------------------------------------------
Mirrors the web "Mark Cleared" button (PATCH /api/v1/vehicles/{id}/dtcs/{dtcId}):
  SET status = 'CLEARED'
  SET clearedDate = <now ISO>
  SET clearedBy   = 'clear_stale_dtc_rows.py'
  SET clearedNote = 'bulk-clear 2026-09-29-dtc-clear-and-injection-truth-model'
  REMOVE activeCode

ConditionExpression = "#s = :active" ensures the write is a no-op if the row
was already cleared by the time this run touches it — making a second --apply
write ZERO rows (idempotency).

Then, per (vehicleId, code) whose rows this run cleared (or found cleared) with no
row error, the code's OPEN/SCHEDULED/IN_PROGRESS maintenance alerts are completed,
but only when no row of the code is still active on the vehicle
(``dtc_alert_completion``; spec 2026-11-12-alert-completion-followons). A failed
alert completion exits 1; complete the alert by hand (PATCH it COMPLETED).

EXECUTION PENDING — do NOT run against live data until reviewed.  When ready:

  # Step 1 — dry-run (see what would be cleared)
  ./.venv/bin/python deployment/scripts/clear_stale_dtc_rows.py \\
      --stage staging --region us-west-2 --older-than-days 30 --max-rows 200

  # Step 2 — apply
  ./.venv/bin/python deployment/scripts/clear_stale_dtc_rows.py \\
      --stage staging --region us-west-2 --older-than-days 30 --max-rows 200 --apply

  # Step 3 — verify idempotency (should show 0 writes)
  ./.venv/bin/python deployment/scripts/clear_stale_dtc_rows.py \\
      --stage staging --region us-west-2 --older-than-days 30 --max-rows 200 --apply

  # Step 4 — re-run 6.1 and confirm CLEAR_STALE/ORPHAN buckets are empty.
"""
from __future__ import annotations

import argparse
import os
import sys
import time
from collections import defaultdict
from datetime import datetime, timezone
from typing import Any

import boto3

# Ensure the shared services package is importable when this script is run directly
# (e.g. `./.venv/bin/python deployment/scripts/clear_stale_dtc_rows.py ...`).
# When run via pytest the conftest already inserts services/ on sys.path, so the
# insert is a no-op.
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", ".."))
_SERVICES = os.path.join(_REPO_ROOT, "services")
if _SERVICES not in sys.path:
    sys.path.insert(0, _SERVICES)

from _shared.vehicle_data_source import classify_vehicle_data_source  # noqa: E402

# The audit's verdict function, reused rather than reimplemented. Review Cycle 1 found
# this script "has no verdict concept at all — it re-derives eligibility", so at
# --older-than-days 30 it also selected the REINJECT rows task 6.3 exists to re-inject.
# The 2026-10-01 dry run confirmed it: 39 eligible where the audit said 13 ORPHAN.
# Importing _verdict means the two scripts cannot disagree about what a row is.
from audit_dtc_active_rows import (  # noqa: E402
    _verdict as _audit_verdict,
    _vehicle_data_source as _audit_vehicle_data_source,
)
import dtc_alert_completion as _dac  # noqa: E402  (scripts/)

_MS_PER_DAY: int = 86_400_000

_CLEARED_BY = "clear_stale_dtc_rows.py"
_CLEARED_NOTE = "bulk-clear 2026-09-29-dtc-clear-and-injection-truth-model"


# ── DDB helpers ──────────────────────────────────────────────────────────────

def _scan_all(table: Any) -> list[dict]:
    """Paginate-scan; return all items."""
    items: list[dict] = []
    resp = table.scan()
    items.extend(resp.get("Items", []))
    while "LastEvaluatedKey" in resp:
        resp = table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
        items.extend(resp.get("Items", []))
    return items


def _get_vehicle(vehicles_table: Any, vehicle_id: str) -> dict | None:
    resp = vehicles_table.get_item(Key={"vehicleId": vehicle_id})
    return resp.get("Item")


# ── Guards ───────────────────────────────────────────────────────────────────

def _is_cloud_classified(vehicle_item: dict | None) -> bool:
    """Return True if the VEHICLE's data source is cloud-classified.

    Delegates to ``classify_vehicle_data_source`` (the single source of truth
    in ``services/_shared/vehicle_data_source.py``), which uses the dual-read
    precedence identical to ``audit_dtc_active_rows._vehicle_data_source``:

      - vehicle.dataSource in {cloud-telemetry, cloud-oem1} → cloud (True)
      - vehicle.oem_source == 'oem1' (legacy fallback)       → cloud (True)
      - vehicle.dataSource in {vehicle-telemetry, onboard-fwe} → vehicle (False)
      - absent / unrecognised                                 → None  (False)

    The row's own 'source' attribute is NOT consulted (spec § D-5 corollary):
    a row with source='flink-maintenance-processor' on a cloud-telemetry vehicle
    must be refused just as surely as a row whose source='oem1-uds-dtc'.

    When vehicle_item is None (orphan), returns False — orphan rows are eligible.
    """
    if vehicle_item is None:
        return False
    return classify_vehicle_data_source(vehicle_item) == "cloud"


def _has_fault_state_match(vehicle_item: dict, code: str) -> bool:
    """Return True if the vehicle's faultState carries this code in any ECU.

    faultState.ecus may be keyed by '2' or 'ECU2' — both spellings are valid
    (decisions.md § FG8.1).  We iterate all entries.
    """
    fault_state = vehicle_item.get("faultState") or {}
    ecus = fault_state.get("ecus") or {}
    for ecu_data in ecus.values():
        if isinstance(ecu_data, dict):
            if code in (ecu_data.get("dtcs") or []):
                return True
    return False


def _is_stale(row: dict, older_than_ms: int, now_ms: int) -> bool:
    """Return True if the row is older than the cutoff.

    Uses firstSeenAt if present; falls back to the timestamp range key.
    Both are in milliseconds.
    """
    first_seen = row.get("firstSeenAt")
    ref_ms = int(first_seen) if first_seen is not None else int(row.get("timestamp", 0))
    return (now_ms - ref_ms) > older_than_ms


# ── Clear write ───────────────────────────────────────────────────────────────

def _clear_row(dtc_table: Any, row: dict, now_iso: str) -> str:
    """Attempt to clear one row.

    Returns:
      'cleared'        — UpdateItem succeeded
      'skipped'        — ConditionalCheckFailed (row was already not ACTIVE)
      'error:<msg>'    — unexpected DDB error (row left untouched)
    """
    try:
        dtc_table.update_item(
            Key={"vehicleId": row["vehicleId"], "timestamp": row["timestamp"]},
            UpdateExpression=(
                "SET #s = :cleared, clearedDate = :d, clearedBy = :by, "
                "clearedNote = :note REMOVE activeCode"
            ),
            ConditionExpression="#s = :active",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":cleared": "CLEARED",
                ":active": "ACTIVE",
                ":d": now_iso,
                ":by": _CLEARED_BY,
                ":note": _CLEARED_NOTE,
            },
        )
        return "cleared"
    except Exception as exc:  # noqa: BLE001  avoid importing botocore in tests
        code_str = (
            getattr(exc, "response", {}).get("Error", {}).get("Code", "") or ""
        )
        if code_str == "ConditionalCheckFailedException":
            return "skipped"
        return f"error:{exc}"


# ── Core logic ────────────────────────────────────────────────────────────────

def run(
    dtc_table: Any,
    vehicles_table: Any,
    *,
    alerts_table: Any,
    apply: bool,
    older_than_days: int,
    include_oem1: bool = False,
    max_rows: int | None = None,
    verdicts: frozenset[str] | set[str] | None = None,
    out: Any | None = None,
    _now_ms: int | None = None,
) -> dict[str, int]:
    """Classify and (with apply=True) clear eligible ACTIVE DTC rows.

    Parameters
    ----------
    dtc_table:         boto3 resource Table for cms-{stage}-storage-dtc-history
    vehicles_table:    boto3 resource Table for cms-{stage}-storage-vehicles
    apply:             if False (default), dry-run only — no writes
    older_than_days:   required staleness cutoff (no default; DU-2 value = 30)
    include_oem1:      if False (default), cloud-classified vehicles are refused;
                       if True, bypasses the cloud-vehicle guard.  READ spec § D-5
                       before using — a cleared OEM1 row may be re-asserted as a
                       NEW ACTIVE row by Flink on the next canonical message.
    max_rows:          blast-radius ceiling; --apply refuses if eligible > max_rows.
                       Dry-run emits a warning but does not abort.
    out:               file-like output (default: sys.stdout)
    _now_ms:           override current time in ms (testing only)

    Returns a counts dict with keys:
      scanned, eligible, cloud_vehicle_refused, fault_state_refused, too_recent,
      cleared, skipped_not_active, errors, (aborted if max_rows exceeded)
    """
    if out is None:
        out = sys.stdout
    if apply and alerts_table is None:
        # Fail closed: a write run without the alerts table would clear rows and leave
        # their alerts OPEN (spec 2026-11-12-alert-completion-followons, Decision 1).
        raise ValueError("alerts_table is required with apply=True")

    now_ms = _now_ms if _now_ms is not None else int(time.time() * 1000)
    older_than_ms = older_than_days * _MS_PER_DAY
    now_iso = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc).isoformat()

    mode = "APPLY" if apply else "DRY-RUN (pass --apply to write)"
    print(
        f"[{mode}] older_than_days={older_than_days}"
        f"  include_oem1={include_oem1}"
        f"  max_rows={max_rows}",
        file=out,
    )

    active_rows = [
        r for r in _scan_all(dtc_table) if r.get("status") == "ACTIVE"
    ]
    print(f"[INFO] scanned {len(active_rows)} ACTIVE rows", file=out)

    # Cache vehicle lookups (shared by the cloud-vehicle and faultState guards)
    vehicle_cache: dict[str, dict | None] = {}

    counts: dict[str, int] = defaultdict(int)
    # Seeded explicitly (review Suggestion S2): with a bare defaultdict, a test
    # asserting counts["x"] == 0 passes only because _print_summary happens to
    # materialise the key — so the assertion proves nothing about the guard it names.
    for _k in (
        "scanned", "too_recent", "cloud_vehicle_refused", "fault_state_refused",
        "unclassifiable_refused", "verdict_refused", "eligible", "cleared",
        "skipped_not_active", "errors",
        "alerts_completed", "alerts_kept", "alert_errors",
    ):
        counts[_k] = 0
    counts["scanned"] = len(active_rows)

    # ── Phase 1: classify all rows ──────────────────────────────────────────
    eligible_rows: list[dict] = []

    for row in active_rows:
        vehicle_id = row.get("vehicleId", "")
        code = row.get("code", "")
        source = row.get("source") or "(none)"

        # Guard 1 — staleness cutoff (required, no default)
        if not _is_stale(row, older_than_ms, now_ms):
            counts["too_recent"] += 1
            print(f"  keep-recent\t{vehicle_id}\t{code}\t{source}", file=out)
            continue

        # Load vehicle once — both Guard 2 and Guard 3 need it
        if vehicle_id not in vehicle_cache:
            vehicle_cache[vehicle_id] = _get_vehicle(vehicles_table, vehicle_id)
        vehicle_item = vehicle_cache[vehicle_id]

        # Guard 2 — cloud vehicle refusal (keyed on VEHICLE's data source, not row's source)
        # A row whose vehicle is cloud-classified is refused regardless of the row's
        # own 'source' attribute — spec § D-5 corollary.
        if _is_cloud_classified(vehicle_item) and not include_oem1:
            counts["cloud_vehicle_refused"] += 1
            print(
                f"  cloud-vehicle-refused\t{vehicle_id}\t{code}\t{source}"
                f"  (vehicle is cloud-classified — pass --include-oem1 to override;"
                f"  read spec § D-5 first)",
                file=out,
            )
            continue

        # Guard 3 — faultState refusal: must go through the vehicle path
        if vehicle_item is not None and _has_fault_state_match(vehicle_item, code):
            counts["fault_state_refused"] += 1
            print(
                f"  fault-state-refused\t{vehicle_id}\t{code}\t{source}"
                f"  (vehicle has live faultState — use vehicle path)",
                file=out,
            )
            continue

        # Guard 3b — fail closed on a vehicle we cannot classify.
        #
        # classify_vehicle_data_source returns None for an unrecognised or absent
        # dataSource, and its own docstring says the caller MUST fail closed on that.
        # Guard 2 does not: it refuses only vehicles classified as *cloud*, so an
        # unclassifiable vehicle passed straight through — and the audit's _verdict
        # calls it CLEAR_STALE, so `--verdict CLEAR_STALE` cleared rows on vehicles we
        # cannot classify.
        #
        # Deliberately OUTSIDE the `verdicts is not None` block (review Suggestion S1):
        # whether a vehicle can be classified is a property of the VEHICLE, not of the
        # verdict filter. Nested inside, the fail-closed behaviour vanished on the
        # library path — unreachable from the CLI, which requires --verdict, but that is
        # the "fail-open kept alive for the library/tests" shape this spec has now found
        # four separate times.
        #
        # Not live-reachable in staging today (zero unclassifiable vehicles), but the
        # next planned run is `--verdict CLEAR_STALE --include-oem1` over the 137 cloud
        # rows, so the guard lands before that run rather than after it.
        if vehicle_item is not None and classify_vehicle_data_source(vehicle_item) is None:
            counts["unclassifiable_refused"] += 1
            print(
                f"  unclassifiable-refused\t{vehicle_id}\t{code}\t{source}"
                f"  (vehicle data source unrecognised — cannot classify, refusing)",
                file=out,
            )
            continue

        # Guard 4 — audit-verdict filter (review Cycle 1, second divergence)
        # Guards 1-3 happen to exclude KEEP (faultState) and CLEAR_STALE (cloud
        # vehicle), but nothing distinguished REINJECT from ORPHAN: a row on an
        # existing vehicle-telemetry vehicle with no faultState entry is REINJECT to
        # the audit and was silently eligible here. That is the 29 rows task 6.3
        # exists to re-inject, and clearing them would have destroyed its input.
        #
        # The verdict comes from audit_dtc_active_rows._verdict, not a local copy, so
        # "what the audit called this row" and "what this script will clear" are the
        # same answer by construction.
        if verdicts is not None:
            # Both the verdict function AND its data-source input come from the audit
            # module. Review of this filter caught that importing _verdict alone left
            # the INPUT mapping as a local reimplementation — "the fork moved one
            # function upstream". Mutating that local mapping to a constant survived
            # the whole suite and cleared a REINJECT row under --verdict CLEAR_STALE,
            # which is the 29-row destruction this filter exists to prevent.
            _ds_label = _audit_vehicle_data_source(vehicle_item or {})
            _vd = _audit_verdict(
                veh_exists=vehicle_item is not None,
                veh_data_source=_ds_label,
                fault_state_match=(
                    vehicle_item is not None
                    and _has_fault_state_match(vehicle_item, code)
                ),
            )

            if _vd not in verdicts:
                counts["verdict_refused"] += 1
                print(
                    f"  verdict-refused\t{vehicle_id}\t{code}\t{source}"
                    f"  (audit verdict {_vd}, not in {sorted(verdicts)})",
                    file=out,
                )
                continue

        eligible_rows.append(row)

    counts["eligible"] = len(eligible_rows)

    # ── max_rows guard: refuse to exceed blast-radius ceiling ───────────────
    if apply and max_rows is not None and len(eligible_rows) > max_rows:
        print(
            f"\n[ABORTED] {len(eligible_rows)} eligible rows exceed"
            f" --max-rows={max_rows}.  Reduce --older-than-days, add a"
            f" vehicle filter, or raise --max-rows after reviewing the"
            f" dry-run output.",
            file=out,
        )
        counts["aborted"] = 1
        _print_summary(counts, mode, out)
        return dict(counts)

    if not apply:
        # Dry-run: report without writing
        if max_rows is not None and len(eligible_rows) > max_rows:
            print(
                f"\n[WARNING] {len(eligible_rows)} eligible rows exceed"
                f" --max-rows={max_rows}.  --apply would be refused.",
                file=out,
            )
        for row in eligible_rows:
            vehicle_id = row.get("vehicleId", "")
            code = row.get("code", "")
            source = row.get("source") or "(none)"
            print(f"  would-clear\t{vehicle_id}\t{code}\t{source}", file=out)
        _print_summary(counts, mode, out)
        return dict(counts)

    # ── Phase 2: apply writes ───────────────────────────────────────────────
    # Track per (vehicleId, code): has_success (cleared/skipped) and has_error.
    # Alert completion runs after all row writes, once per code, only when
    # has_success and not has_error.
    code_write_state: dict[tuple, dict] = {}

    for row in eligible_rows:
        vehicle_id = row.get("vehicleId", "")
        code = row.get("code", "")
        source = row.get("source") or "(none)"

        result = _clear_row(dtc_table, row, now_iso)
        key = (vehicle_id, code)
        if key not in code_write_state:
            code_write_state[key] = {"has_success": False, "has_error": False}
        if result == "cleared":
            counts["cleared"] += 1
            code_write_state[key]["has_success"] = True
            print(f"  cleared\t{vehicle_id}\t{code}\t{source}", file=out)
        elif result == "skipped":
            counts["skipped_not_active"] += 1
            code_write_state[key]["has_success"] = True
            print(f"  skipped-not-active\t{vehicle_id}\t{code}\t{source}", file=out)
        else:
            counts["errors"] += 1
            code_write_state[key]["has_error"] = True
            print(f"  error\t{vehicle_id}\t{code}\t{source}\t{result}", file=out)

    # ── Phase 3: alert completion (write path only) ─────────────────────────
    # For each code where at least one row was cleared/skipped and no row errored,
    # complete the code's open alerts — but only when no row of the code is still
    # active (the helper checks this via dtc_clear.code_rows + dtc_clear.active).
    # Codes with an error row touch no alert.
    for (vid, code), state in code_write_state.items():
        if state["has_success"] and not state["has_error"]:
            r = _dac.complete_alerts_after_clear(
                dtc_table, alerts_table, vid, code, now_iso
            )
            outcome = r["outcome"]
            completed = r["completed"]
            errors = r["errors"]
            active = r["activeRows"]
            print(
                f"  alerts-{outcome}\t{vid}\t{code}\t"
                f"completed={completed} errors={errors} active={active}",
                file=out,
            )
            counts["alerts_completed"] += completed
            if outcome == "kept":
                counts["alerts_kept"] += 1
            counts["alert_errors"] += errors

    _print_summary(counts, mode, out)
    return dict(counts)


def _print_summary(counts: dict, mode: str, out: Any) -> None:
    print(
        f"\n[{mode}] scanned={counts['scanned']}"
        f"  too_recent={counts['too_recent']}"
        f"  cloud_vehicle_refused={counts['cloud_vehicle_refused']}"
        f"  fault_state_refused={counts['fault_state_refused']}"
        f"  verdict_refused={counts['verdict_refused']}"
        f"  unclassifiable_refused={counts['unclassifiable_refused']}"
        f"  eligible={counts['eligible']}"
        f"  cleared={counts['cleared']}"
        f"  skipped_not_active={counts['skipped_not_active']}"
        f"  errors={counts['errors']}"
        f"  alerts_completed={counts['alerts_completed']}"
        f"  alerts_kept={counts['alerts_kept']}"
        f"  alert_errors={counts['alert_errors']}",
        file=out,
    )


# ── Entry point ───────────────────────────────────────────────────────────────

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n", 1)[0])
    parser.add_argument("--stage", required=True, choices=["staging", "prod"])
    parser.add_argument("--region", required=True, metavar="<region>")
    parser.add_argument("--profile", default=None)
    parser.add_argument(
        "--older-than-days",
        required=True,
        type=int,
        metavar="<N>",
        help=(
            "REQUIRED.  Clear rows whose firstSeenAt (or timestamp) is older than N days."
            "  No default — the policy is a user decision (DU-2: agreed value is 30)."
        ),
    )
    parser.add_argument(
        "--max-rows",
        required=True,
        type=int,
        metavar="<N>",
        help=(
            "REQUIRED.  Blast-radius ceiling: --apply refuses to write if the eligible"
            " row count exceeds N.  Dry-run emits a warning but does not abort."
            "  Forces the operator to be explicit about scope before writing."
        ),
    )
    parser.add_argument(
        "--verdict",
        required=True,
        action="append",
        choices=["ORPHAN", "CLEAR_STALE"],
        metavar="<VERDICT>",
        help=(
            "REQUIRED, repeatable. Clear only rows carrying this audit verdict "
            "(audit_dtc_active_rows.py). Accept 6.2 scopes the bulk clear to "
            "CLEAR_STALE and ORPHAN; REINJECT and KEEP are deliberately not "
            "offerable here — KEEP must never be cleared, and REINJECT is task 6.3's "
            "input. Without this filter the script re-derives eligibility and also "
            "selects REINJECT rows (39 vs 13 on staging, 2026-10-01)."
        ),
    )
    parser.add_argument(
        "--apply",
        action="store_true",
        default=False,
        help="Write the clears.  Without this flag the script is a dry-run.",
    )
    parser.add_argument(
        "--include-oem1",
        action="store_true",
        default=False,
        help=(
            "Also clear rows on cloud-classified vehicles (vehicles whose dataSource is"
            " cloud-telemetry or cloud-oem1, or whose oem_source is 'oem1')."
            "  READ spec § D-5 before using this: a cleared cloud-vehicle row may be"
            " re-asserted as NEW ACTIVE by Flink on the next canonical message."
            "  Establish on ONE row that the cleared state persists before using this"
            " flag on the full set."
        ),
    )
    args = parser.parse_args(argv)

    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    ddb = session.resource("dynamodb")
    prefix = f"cms-{args.stage}"

    dtc_table = ddb.Table(f"{prefix}-storage-dtc-history")
    vehicles_table = ddb.Table(f"{prefix}-storage-vehicles")
    alerts_table = ddb.Table(f"{prefix}-storage-maintenance-alerts")

    stats = run(
        dtc_table,
        vehicles_table,
        alerts_table=alerts_table,
        apply=args.apply,
        older_than_days=args.older_than_days,
        include_oem1=args.include_oem1,
        max_rows=args.max_rows,
        verdicts=frozenset(args.verdict),
    )
    return 1 if (stats.get("errors", 0) > 0 or stats.get("aborted", 0) > 0 or stats.get("alert_errors", 0) > 0) else 0


if __name__ == "__main__":
    sys.exit(main())
