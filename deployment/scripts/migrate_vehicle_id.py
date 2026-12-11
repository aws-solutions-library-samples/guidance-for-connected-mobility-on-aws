#!/usr/bin/env python3
"""Migrate a vehicleId across every surface that references it.

WHY THIS EXISTS

`vehicleId` is the partition key of `cms-<stage>-storage-vehicles` and is
embedded in the key of multiple other tables, so it cannot be renamed with an
UpdateItem.  Renaming requires copy-then-delete per item, plus in-place
attribute updates on the tables where it is a plain attribute, plus Cognito
user-attribute updates and an IoT thing attribute update.

Written 2026-09-22 to retire `VEH-FORD-001`.  Extended 2026-10-28 for the
full vehicleId=VIN migration (spec `.kiro/specs/2026-10-28-vehicleid-equals-vin`
§ D2-D5).

SAFETY MODEL

  * Dry-run is the default. `--apply` is required for any mutation.
  * Per table, the order is COPY ALL -> VERIFY KEY SET -> DELETE.  A delete is
    never issued for a table whose copy did not verify, so an interrupted run
    leaves duplicated data (recoverable by re-running) rather than lost data.
  * Copies are conditional puts (attribute_not_exists on the partition key).
    A destination row that already exists and differs stops that table and
    returns deleted=0.  An identical pre-existing row counts as already copied.
  * Idempotent.  A re-run of an interrupted copy skips identical destination
    rows and retries only missing ones.
  * `storage-vehicles` migrates LAST within each car.  The anchor row must
    already exist before history moves (D4 step 2); it is deleted last (step 6).
  * Pre-flight (--old/--new mode) aborts if the destination vehicleId already
    exists in `storage-vehicles`, so this can never merge two vehicles.
  * `--map` batch mode re-derives the VIN->id mapping from the live vehicles
    table and stops if it differs from the file (a car added, removed or
    already moved).  A preflight verifies every listed surface table exists
    before any write.

SURFACES (spec § D2)

  Key-rewrite (copy->verify->delete, KEY_REWRITE list, Phase 3/4):
    storage-vehicles (anchor), vehicle-snapshot, telemetry, dtc-history,
    service-history, charging-sessions, record-coverage, safety-events-latest,
    maintenance-alerts-latest, vehicle-certificates, live-plan, fleet-enrollment.

  Attribute updates in place (ATTR_UPDATE list):
    trips, safety-events, maintenance-alerts, maintenance-alerts-counted,
    drivers, pm-plans (+completions[].vehicleId), geofences, commands,
    vsa/avx-findings (vehicle_id), vsa/rsa-dispatch, vsa/triage-decisions,
    dms/telematics-events (vehicle_id).

  Outside DynamoDB:
    IoT thing attribute vehicleId (UpdateThing merge=True, via migrate_iot).
    Cognito custom:vehicleId in both CMS and AVX pools (migrate_cognito_pools).

PER-CAR ORDER (spec § D4)

  1. Preflight: no running ECS simulation or FWE agent task (group=sim:<id>
     OR VEHICLE_NAME env prefix == VIN), not connected, not on live-tier roster.
  2. Copy storage-vehicles row to new key first (anchor before history).
  3. Copy every other key-rewrite table.
  4. Attribute updates, IoT attribute merge, Cognito pool updates.
  5. Delete old rows of verified key-rewrite tables (not vehicles).
  6. Delete old storage-vehicles row last.
  7. Step 8: rebuild safety-events-latest and recompute maintenance-alerts-latest
     for the new id (not a copy — full recompute from live alerts).

RESIDUE MODE (--repair-residue, spec § D5)

  Run before cohort 1.  Reads a JSON residue file:
    [{table_suffix, key, expected, [action], [vin]}]
  For each entry:
    - Fetches the current row and compares it against `expected` (inventory).
    - If unchanged: deletes (action="delete", default) or updates the vin
      attribute (action="set_vin") conditionally (ConditionExpression on all
      expected values, TOCTOU-safe).
    - If changed since inventory: skips it and reports it.
  Dry-run (no --apply) prints plans and counts; writes nothing.

RUN RECORD

  Every invocation writes to --run-dir (default /private/tmp/<stamp>-vehicleid-vin/):
    plan.jsonl  -- dry-run: one line per planned action {action, table}
    writes.jsonl -- --apply: one line per write {action, table, key} (one per row)
  Account IDs in table names are replaced with <acct>.

USAGE

    # Single-pair dry-run
    python3 scripts/migrate_vehicle_id.py --stage staging \
        --old VEH-FORD-001 --new MRDN0000000000015

    # Single-pair dry-run only (--apply refused; use --map instead)
    python3 scripts/migrate_vehicle_id.py --stage staging \
        --old VEH-FORD-001 --new MRDN0000000000015

    # Batch dry-run (cohort file)
    python3 scripts/migrate_vehicle_id.py --stage staging \
        --map cohorts/cohort1.json

    # Batch apply
    python3 scripts/migrate_vehicle_id.py --stage staging \
        --map cohorts/cohort1.json --apply

    # Residue repair before cohort 1 (dry run first)
    python3 scripts/migrate_vehicle_id.py --stage staging \
        --repair-residue residue.json
    python3 scripts/migrate_vehicle_id.py --stage staging \
        --repair-residue residue.json --apply

    # Verify after (counts old vs new on every surface)
    python3 scripts/migrate_vehicle_id.py --stage staging \
        --old VEH-FORD-001 --new MRDN0000000000015 --verify-only
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from decimal import Decimal
from typing import Any, Callable, Iterator

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import BotoCoreError, ClientError

# ---------------------------------------------------------------------------
# Table plan  (spec § D2)
# ---------------------------------------------------------------------------
#
# `suffix`    — appended to `<prefix>-<stage>-` to form the table name.
# `prefix`    — service prefix; defaults to "cms".
# `collect`   — how to find items: ("pk",) query on vehicleId as the partition
#               key, ("gsi", index) query that index, or ("scan", attr) a
#               filtered scan on `attr`.
# `key_attrs` — the table's key schema (needed to build a DeleteItem key).
#
# KEY_REWRITE tables carry vehicleId inside their key -> conditional put + delete.
# ATTR_UPDATE tables carry it as a plain attribute -> UpdateItem in place.
#
# D4 order note (decisions.md ~22:35Z swap of steps 2 and 3):
#   The new vehicles row is put FIRST; then other key-rewrite tables are
#   copied.  This ordering is implemented in the per-car migration loop
#   (Group 2 T2.1); the lists below preserve storage-vehicles last within
#   KEY_REWRITE, and the loop moves it to the front at Phase 1 time.

KEY_REWRITE: list[dict[str, Any]] = [
    # key = vehicleId only (no range key in real schema)
    {"suffix": "storage-vehicle-snapshot", "collect": ("pk",),
     "key_attrs": ["vehicleId"]},
    {"suffix": "storage-telemetry", "collect": ("pk",),
     "key_attrs": ["vehicleId", "timestamp"]},
    {"suffix": "storage-dtc-history", "collect": ("pk",),
     "key_attrs": ["vehicleId", "timestamp"]},
    {"suffix": "storage-service-history", "collect": ("pk",),
     "key_attrs": ["vehicleId", "serviceDate"]},
    {"suffix": "storage-charging-sessions", "collect": ("pk",),
     "key_attrs": ["vehicleId", "sessionStartTime"]},
    # coverageKey is the real range-key name (not recordDate)
    {"suffix": "storage-record-coverage", "collect": ("pk",),
     "key_attrs": ["vehicleId", "coverageKey"]},
    {"suffix": "storage-safety-events-latest", "collect": ("pk",),
     "key_attrs": ["vehicleId"]},
    {"suffix": "storage-maintenance-alerts-latest", "collect": ("pk",),
     "key_attrs": ["vehicleId"],
     # Step 8 recomputes this row from live alerts — don't copy stale counters
     # in Phase 1.  The old-id row is deleted with the other old rows (Phase 3).
     "skip_copy": True, "delete_always": True},
    {"suffix": "storage-vehicle-certificates", "collect": ("pk",),
     "key_attrs": ["vehicleId"]},
    # live-plan: keyed (planDate HASH, sk RANGE); no vehicle GSI → Scan.
    # sk encodes vehicleId as prefix: "<vehicleId>#NNN" or bare "<vehicleId>".
    # _transform rewrites sk prefix and the vehicleId attribute.
    # nested_attrs declares that vehicleId is also rewritten (for D2-S3 coverage).
    {"suffix": "storage-live-plan", "collect": ("scan", "vehicleId"),
     "key_attrs": ["planDate", "sk"], "nested_attrs": ["vehicleId"]},
    # fleet-enrollment: SK = VEHICLE#<vehicleId>; vehicleId attr also rewritten.
    # nested_attrs declared so test D2-S3 knows vehicleId is covered.
    {"suffix": "storage-fleet-enrollment", "collect": ("gsi", "vehicleId-index"),
     "key_attrs": ["PK", "SK"], "nested_attrs": ["vehicleId"]},
    # vehicles: LAST — the anchor row (see SAFETY MODEL, D4 ordering)
    {"suffix": "storage-vehicles", "collect": ("pk",),
     "key_attrs": ["vehicleId"]},
]

ATTR_UPDATE: list[dict[str, Any]] = [
    {"suffix": "storage-trips", "collect": ("gsi", "vehicleId-index"),
     "key_attrs": ["tripId"], "attr": "vehicleId"},
    {"suffix": "storage-safety-events", "collect": ("gsi", "vehicleId-index"),
     "key_attrs": ["eventId"], "attr": "vehicleId"},
    {"suffix": "storage-maintenance-alerts", "collect": ("gsi", "vehicleId-index"),
     "key_attrs": ["alertId"], "attr": "vehicleId"},
    # maintenance-alerts-counted: no GSI → filtered Scan.
    {"suffix": "storage-maintenance-alerts-counted",
     "collect": ("scan", "vehicleId"),
     "key_attrs": ["alertId"], "attr": "vehicleId"},
    {"suffix": "storage-drivers", "collect": ("scan", "assignedVehicleId"),
     "key_attrs": ["driverId"], "attr": "assignedVehicleId",
     # unassignedFromVehicleId is also a vehicleId ref; scanned in a secondary pass
     "nested_attrs": ["unassignedFromVehicleId"]},
    # pm-plans: (fleetId HASH, planId RANGE), no GSI → filtered Scan.
    # completions[].vehicleId is a nested list path that also needs updating.
    {"suffix": "storage-pm-plans", "collect": ("scan", "vehicleId"),
     "key_attrs": ["fleetId", "planId"], "attr": "vehicleId",
     "nested_attrs": ["completions[].vehicleId"]},
    {"suffix": "storage-geofences", "collect": ("gsi", "vehicleId-index"),
     "key_attrs": ["geofenceId"], "attr": "vehicleId"},
    {"suffix": "storage-commands", "collect": ("gsi", "vehicleId-index"),
     "key_attrs": ["commandId"], "attr": "vehicleId"},
    # Cross-service attribute updates (spec § D2)
    # avx-findings: PK = finding_id; GSI by_vehicle on vehicle_id.
    {"suffix": "avx-findings", "prefix": "vsa",
     "collect": ("gsi", "by_vehicle"),
     "key_attrs": ["finding_id"], "attr": "vehicle_id"},
    # rsa-dispatch: dispatchId HASH, no vehicle GSI → filtered Scan.
    {"suffix": "rsa-dispatch", "prefix": "vsa",
     "collect": ("scan", "vehicleId"),
     "key_attrs": ["dispatchId"], "attr": "vehicleId"},
    # triage-decisions: sessionId HASH, no GSI → filtered Scan.
    {"suffix": "triage-decisions", "prefix": "vsa",
     "collect": ("scan", "vehicleId"),
     "key_attrs": ["sessionId"], "attr": "vehicleId"},
    # telematics-events: PK = vehicle_vin (= VIN = new_id); no vehicle_id GSI.
    # Collect by scan on vehicle_id attribute.
    {"suffix": "telematics-events", "prefix": "dms",
     "collect": ("scan", "vehicle_id"),
     "key_attrs": ["vehicle_vin", "event_ts"], "attr": "vehicle_id"},
    # campaigns: campaignId HASH; vehicleId attribute; no vehicleId GSI → filtered Scan.
    {"suffix": "campaigns", "prefix": "cms",
     "collect": ("scan", "vehicleId"),
     "key_attrs": ["campaignId"], "attr": "vehicleId"},
]


# ---------------------------------------------------------------------------
# AWS helpers
# ---------------------------------------------------------------------------

def _ddb(region: str):
    return boto3.resource("dynamodb", region_name=region)


def _ecs(region: str):
    return boto3.client("ecs", region_name=region)


def _iot(region: str):
    return boto3.client("iot", region_name=region)


def _idp(region: str):
    return boto3.client("cognito-idp", region_name=region)


def _resolve_pool_ids_by_name(idp_client, pool_names: list[str]) -> tuple[list[str], list[str]]:
    """Page through ListUserPools and return (pool_ids, errors).

    pool_ids: IDs for names that resolved to exactly one pool, in pool_names order.
    errors:   human-readable strings for any missing or duplicate names.

    A missing name is always an error.  A duplicate name (same name listed by
    two distinct pool IDs) is also an error: the update would go to an arbitrary
    pool, which is unsafe.
    """
    found: dict[str, list[str]] = {}   # name -> [id, ...]
    token = None
    while True:
        kw: dict = {"MaxResults": 60}
        if token:
            kw["NextToken"] = token
        resp = idp_client.list_user_pools(**kw)
        for p in resp.get("UserPools", []):
            if p["Name"] in pool_names:
                found.setdefault(p["Name"], []).append(p["Id"])
        token = resp.get("NextToken") or None
        if not token:
            break
    errors = []
    missing = [n for n in pool_names if n not in found]
    if missing:
        errors.append(f"pool(s) not found by name: {missing}")
    duplicates = [n for n, ids in found.items() if len(ids) > 1]
    if duplicates:
        errors.append(f"pool name(s) not unique (duplicate): {duplicates}")
    # Return only the first ID for each name that resolved uniquely.
    ids = [found[n][0] for n in pool_names if n in found and len(found[n]) == 1]
    return ids, errors


def _table_name(stage: str, suffix: str, prefix: str = "cms") -> str:
    return f"{prefix}-{stage}-{suffix}"


def _paginate(fn: Callable[..., dict], **kwargs) -> Iterator[dict]:
    """Drive a query/scan to exhaustion.

    Following LastEvaluatedKey is not optional: a single-page read here would
    silently migrate the first ~1 MB of telemetry and report success, leaving
    the rest behind under the old ID.
    """
    start_key = None
    while True:
        if start_key:
            kwargs["ExclusiveStartKey"] = start_key
        resp = fn(**kwargs)
        for item in resp.get("Items", []):
            yield item
        start_key = resp.get("LastEvaluatedKey")
        if not start_key:
            return


def _collect(table, spec: dict, vehicle_id: str) -> list[dict]:
    mode = spec["collect"][0]
    if mode == "pk":
        return list(_paginate(
            table.query,
            KeyConditionExpression=Key("vehicleId").eq(vehicle_id),
        ))
    if mode == "gsi":
        # The GSI key attribute may differ from "vehicleId" for cross-service
        # tables (e.g. "vehicle_id").  The spec's "attr" field names it when
        # present, otherwise we fall back to "vehicleId".
        gsi_key = spec.get("attr", "vehicleId")
        return list(_paginate(
            table.query,
            IndexName=spec["collect"][1],
            KeyConditionExpression=Key(gsi_key).eq(vehicle_id),
        ))
    if mode == "scan":
        attr = spec["collect"][1]
        return list(_paginate(
            table.scan,
            FilterExpression=Attr(attr).eq(vehicle_id),
        ))
    raise ValueError(f"unknown collect mode {mode!r}")


def _key_of(item: dict, key_attrs: list[str]) -> dict:
    return {k: item[k] for k in key_attrs}


def _transform(item: dict, old: str, new: str) -> dict:
    """Produce the destination item for a key-rewrite table.

    Rewrites the `vehicleId` attribute and any key component that embeds the
    old ID:
    - fleet-enrollment `SK`: `VEHICLE#<id>` → `VEHICLE#<new>`
    - storage-live-plan `sk`: `<id>#NNN` → `<new>#NNN` (or bare `<id>`)
    Every other attribute is copied byte-for-byte.
    """
    out = dict(item)
    if out.get("vehicleId") == old:
        out["vehicleId"] = new
    for k, v in list(out.items()):
        if not isinstance(v, str):
            continue
        if v == f"VEHICLE#{old}":
            out[k] = f"VEHICLE#{new}"
        elif v == old:
            # bare sk = vehicleId (live-plan edge case where seq is absent)
            out[k] = new
        elif v.startswith(f"{old}#"):
            # sk = "<vehicleId>#NNN" pattern (storage-live-plan)
            out[k] = new + v[len(old):]
    return out


# ---------------------------------------------------------------------------
# Phases
# ---------------------------------------------------------------------------

def _delete_key_rewrite_rows(ddb, stage: str, spec: dict, old: str,
                              items_to_delete: list | None = None,
                              _on_delete: "Callable[[str, dict], None] | None" = None,
                              _on_newcomer: "Callable[[dict], None] | None" = None,
                              _on_hold: "Callable[[str, str, dict], None] | None" = None,
                              _save_row: "Callable[[str, dict], None] | None" = None) -> int:
    """Delete the old-ID rows from a key-rewrite table.

    items_to_delete: if provided, delete only those items (the Phase 1 snapshot)
    conditioned on the values that were present at copy time.  A row whose values
    have changed since Phase 1 is reported via _on_newcomer and ends under the old
    id: refused by the condition, or (a change in an attribute the bounded
    condition doesn't name, or an attribute added since) deleted, found different
    in the ALL_OLD row and put back (HOLD).
    If None, falls back to a live re-scan (legacy path).

    _on_delete: called with (table_name, key_dict) after each successful delete.
    _on_newcomer: called with the original item when its row changed since Phase 1.
    _on_hold: called with (action, table_name, key_dict) for HOLD-delete events:
              "delete" before the restore-put, "restore-put" after (keys only).
    _save_row: called with (table_name, full_row) BEFORE the restore-put, so a
              restore-put that fails or is refused leaves the row on record (the
              run's holds.jsonl); review wide-delete cycle 1 W1.

    Returns the number of rows deleted.
    """
    prefix = spec.get("prefix", "cms")
    name = _table_name(stage, spec["suffix"], prefix)
    table = ddb.Table(name)
    key_attrs = spec["key_attrs"]

    if items_to_delete is not None:
        src = items_to_delete
    else:
        src = _collect(table, spec, old)

    deleted = 0
    for item in src:
        item_key = _key_of(item, key_attrs)
        if items_to_delete is not None:
            # Conditioned delete: only delete if current values still match Phase 1.
            # Bounded (issue 2026-11-06-vin-migration-delete-condition-too-wide): a
            # condition on every attribute of a wide telemetry row overflows botocore's
            # deepcopy and DynamoDB's 4 KB expression limit. The ALL_OLD comparison
            # below covers the attributes the condition leaves out.
            condition = _build_bounded_expected_condition(item, key_attrs)
            try:
                resp = table.delete_item(Key=item_key,
                                         ConditionExpression=condition,
                                         ReturnValues="ALL_OLD")
                returned = resp.get("Attributes")
                # If the deleted row differs from the Phase 1 snapshot (an attribute
                # added mid-run, or a change the bounded condition didn't name), put it
                # back under the old id so nothing is lost, then count it as a newcomer.
                if returned and returned != item:
                    print(
                        f"    HOLD delete {item_key}: row differs from the Phase 1 "
                        f"snapshot — restoring under old id"
                    )
                    if _on_hold:
                        _on_hold("delete", name, item_key)
                    # Keep the full row on record before the restore-put (W1). A failed
                    # save must not skip the restore-put (W3): restore first, then raise.
                    save_exc = None
                    if _save_row:
                        try:
                            _save_row(name, returned)
                        except Exception as _se:  # noqa: BLE001 - re-raised after the restore
                            save_exc = _se
                            print(f"    HOLD save failed for {item_key}: "
                                  f"{type(_se).__name__}: {_se}; restoring anyway")
                    try:
                        table.put_item(
                            Item=returned,
                            ConditionExpression=Attr(key_attrs[0]).not_exists(),
                        )
                        if _on_hold:
                            _on_hold("restore-put", name, item_key)
                    except ClientError as _put_exc:
                        if _put_exc.response["Error"]["Code"] != "ConditionalCheckFailedException":
                            raise
                        # Key already re-exists (another writer beat us back): the
                        # restore put did not happen, so the record says so.
                        if _on_hold:
                            _on_hold("restore-put-refused", name, item_key)
                    if save_exc is not None:
                        raise save_exc
                    if _on_newcomer:
                        _on_newcomer(item)
                else:
                    deleted += 1
                    if _on_delete:
                        _on_delete(name, item_key)
            except ClientError as exc:
                if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                    print(f"    SKIP delete {item_key}: row changed since Phase 1 "
                          f"(newcomer — not deleted)")
                    if _on_newcomer:
                        _on_newcomer(item)
                else:
                    raise
        else:
            table.delete_item(Key=item_key)
            deleted += 1
            if _on_delete:
                _on_delete(name, item_key)
        if deleted % 5000 == 0 and deleted > 0:
            print(f"    {name}: deleted {deleted}…")
    if deleted:
        print(f"    {name}: deleted {deleted} old item(s)")
    return deleted


def migrate_key_rewrite(ddb, stage: str, spec: dict, old: str, new: str,
                        apply: bool, skip_delete: bool = False,
                        _src_out: list | None = None,
                        _on_copy: "Callable[[str, str, dict], None] | None" = None) -> tuple[int, int, bool]:
    # _on_copy(action, table_name, key) — action is "copy" or "skip-identical"
    """Copy every item to the new key, verify, then (unless skip_delete) delete originals.

    Copies use attribute_not_exists conditional puts:
      - A destination row that is identical to what would be written counts as
        already copied (idempotent re-run).
      - A destination row that exists with different content is always a CONFLICT:
        the table is stopped, old rows are not deleted, and the run exits non-zero.
        The operator must resolve it manually and re-run.

    skip_delete=True: perform copy + verify but skip the delete phase.
    The caller (e.g. the split-phase loop in main()) is responsible for
    calling _delete_key_rewrite_rows() separately.

    Returns (copied, deleted, verified).
    """
    prefix = spec.get("prefix", "cms")
    name = _table_name(stage, spec["suffix"], prefix)
    table = ddb.Table(name)
    key_attrs = spec["key_attrs"]
    key_pk = key_attrs[0]   # partition key attr name (for attribute_not_exists)

    src = _collect(table, spec, old)

    print(f"\n  {name}")
    print(f"    found {len(src)} item(s) under {old}")

    if _src_out is not None:
        _src_out.extend(src)   # expose Phase 1 snapshot to caller (for conditioned deletes)

    if not src:
        print("    nothing to do")
        return (0, 0, True)

    # --- copy (conditional puts) -------------------------------------------
    copied = 0
    already_copied = 0
    if apply:
        for item in src:
            dest = _transform(item, old, new)
            try:
                table.put_item(
                    Item=dest,
                    ConditionExpression=Attr(key_pk).not_exists(),
                )
                copied += 1
                if _on_copy:
                    _on_copy("copy", name, _key_of(dest, key_attrs))
            except ClientError as e:
                if e.response["Error"]["Code"] == "ConditionalCheckFailedException":
                    # Destination key already occupied — compare content.
                    existing = table.get_item(
                        Key=_key_of(dest, key_attrs),
                        ConsistentRead=True,
                    ).get("Item")
                    if existing == dest:
                        already_copied += 1      # identical → idempotent ok
                        if _on_copy:
                            _on_copy("skip-identical", name, _key_of(dest, key_attrs))
                    else:
                        _conflict_key = _key_of(dest, key_attrs)
                        print(
                            f"    CONFLICT at {_conflict_key}: "
                            f"destination exists with different content; "
                            f"manual resolution required: compare {_conflict_key} "
                            f"(new id={new!r}) with the old-id row (old id={old!r}), "
                            f"delete whichever is stale, then re-run."
                        )
                        return (copied, 0, False)
                else:
                    raise
            total = copied + already_copied
            if total % 5000 == 0 and total > 0:
                print(f"    copied {total}/{len(src)}…")
        if already_copied:
            print(f"    {already_copied} item(s) already present at destination "
                  f"(identical — idempotent re-run)")
    else:
        copied = len(src)
        print(f"    [dry-run] would copy {copied} item(s) to {new}")

    # --- verify before deleting anything ------------------------------------
    if apply:
        time.sleep(1)      # GSI path (fleet-enrollment) is eventual-consistent.
        # Verify by key set: all transformed destination keys must be present.
        src_dest_key_set = frozenset(
            json.dumps(_key_of(_transform(item, old, new), key_attrs),
                       sort_keys=True, default=_json_serial)
            for item in src
        )
        dest_items = _collect(table, spec, new)
        dest_key_set = frozenset(
            json.dumps(_key_of(item, key_attrs), sort_keys=True,
                       default=_json_serial)
            for item in dest_items
        )
        verified = src_dest_key_set <= dest_key_set
        print(f"    verify: {len(dest_items)} item(s) now under {new} "
              f"(need {len(src)}) -> {'OK' if verified else 'MISMATCH'}")
        if not verified:
            print("    REFUSING to delete — copy did not verify. "
                  "Re-run to finish the copy.")
            return (copied, 0, False)
    else:
        print(f"    [dry-run] would verify {len(src)} item(s) landed, "
              f"then delete {len(src)} original(s)")
        return (copied, len(src), True)

    # --- skip-delete mode: caller handles delete separately (split-phase loop) --
    if skip_delete:
        return (copied, 0, True)

    # --- delete (individual delete_item calls for correct ordering and MV12/MV11 hooks) -
    if apply:
        raise RuntimeError(
            "migrate_key_rewrite: unconditioned delete loop reached with apply=True; "
            "use skip_delete=True and call _delete_key_rewrite_rows() separately"
        )
    deleted = 0
    for item in src:
        table.delete_item(Key=_key_of(item, key_attrs))
        deleted += 1
        if deleted % 5000 == 0:
            print(f"    deleted {deleted}/{len(src)}…")
    print(f"    copied {copied}, deleted {deleted}")
    return (copied, deleted, True)


def migrate_attr_update(ddb, stage: str, spec: dict, old: str, new: str,
                        apply: bool, rewrite_narratives: bool,
                        _on_update: "Callable[[str, dict], None] | None" = None) -> int:
    """UpdateItem the vehicleId attribute in place (key is untouched).

    If the spec declares `nested_attrs`, those nested-list paths are also
    updated in the same operation.  Supported format: "list[].attr" where
    `list` is a top-level list attribute and `attr` is the field inside each
    element to rewrite.
    """
    prefix = spec.get("prefix", "cms")
    name = _table_name(stage, spec["suffix"], prefix)
    table = ddb.Table(name)
    attr = spec["attr"]
    narrative_attrs = spec.get("narrative_attrs", [])
    nested_attr_specs: list[tuple[str, str]] = []
    for na in spec.get("nested_attrs", []):
        if "[" in na:
            # "completions[].vehicleId" → list_attr="completions", inner="vehicleId"
            list_part, inner = na.split("[].", 1)
            nested_attr_specs.append((list_part, inner))

    src = _collect(table, spec, old)
    print(f"\n  {name}")
    print(f"    found {len(src)} item(s) with {attr}={old}")

    # Plain nested_attrs without '[]' are same-level vehicleId-style attrs
    # scanned and updated in a secondary pass (e.g. drivers.unassignedFromVehicleId).
    plain_nested = [na for na in spec.get("nested_attrs", []) if "[" not in na]

    if not src and not plain_nested:
        print("    nothing to do")
        return 0

    updated = 0

    for item in src:
        sets: dict[str, Any] = {attr: new}
        if rewrite_narratives:
            for na in narrative_attrs:
                val = item.get(na)
                if isinstance(val, str) and old in val:
                    sets[na] = val.replace(old, new)

        # Nested list attributes (e.g. completions[].vehicleId in pm-plans)
        for list_key, inner_attr in nested_attr_specs:
            lst = item.get(list_key)
            if isinstance(lst, list) and any(
                entry.get(inner_attr) == old for entry in lst
            ):
                sets[list_key] = [
                    {**entry, inner_attr: new}
                    if entry.get(inner_attr) == old
                    else entry
                    for entry in lst
                ]

        if not apply:
            extra = [k for k in sets if k != attr]
            if extra:
                for k in extra:
                    old_val = item.get(k, "")
                    preview = str(old_val)[:160]
                    print(f"    [dry-run] would update nested attr "
                          f"{_key_of(item, spec['key_attrs'])} .{k}")
                    print(f"              - {preview[:80]}")
                    print(f"              + (updated)")
            updated += 1
            continue

        expr = ", ".join(f"#{i} = :{i}" for i in range(len(sets)))
        names = {f"#{i}": k for i, k in enumerate(sets)}
        vals: dict[str, Any] = {f":{i}": v for i, v in enumerate(sets.values())}
        table.update_item(
            Key=_key_of(item, spec["key_attrs"]),
            UpdateExpression=f"SET {expr}",
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=vals,
        )
        updated += 1
        if _on_update:
            _on_update(name, _key_of(item, spec["key_attrs"]))

    if src:
        print(f"    {'updated' if apply else '[dry-run] would update'} "
              f"{updated} item(s)")

    # Secondary pass: plain_nested attrs (same level, different vehicleId field).
    for plain_na in plain_nested:
        sec_src = list(_paginate(
            table.scan,
            FilterExpression=Attr(plain_na).eq(old),
        ))
        if sec_src:
            print(f"\n  {name} ({plain_na}={old})")
            print(f"    found {len(sec_src)} item(s)")
        for sec_item in sec_src:
            if not apply:
                print(f"    [dry-run] would update {plain_na}")
                updated += 1
                continue
            table.update_item(
                Key=_key_of(sec_item, spec["key_attrs"]),
                UpdateExpression="SET #sna = :sna",
                ExpressionAttributeNames={"#sna": plain_na},
                ExpressionAttributeValues={":sna": new},
            )
            updated += 1
            if _on_update:
                _on_update(name, _key_of(sec_item, spec["key_attrs"]))
        if sec_src and apply:
            print(f"    updated {len(sec_src)} item(s)")

    return updated


def migrate_cognito(stage: str, region: str, old: str, new: str,
                    apply: bool) -> int:
    """Re-point any `custom:vehicleId` binding at the new ID (single-pool mode).

    Used by the legacy --old/--new path.  For the batch --map path use
    migrate_cognito_pools which accepts an explicit pool list.
    """
    cfn = boto3.client("cloudformation", region_name=region)
    idp = boto3.client("cognito-idp", region_name=region)

    outs = cfn.describe_stacks(StackName=f"cms-{stage}-ui")["Stacks"][0]["Outputs"]
    pool_id = next(
        o["OutputValue"] for o in outs if "UserPoolId" in o["OutputKey"]
    )
    return migrate_cognito_pools(
        region, [pool_id], old, new, apply, idp_client=idp,
    )


def migrate_cognito_pools(region: str, pool_ids: list[str],
                          old: str, new: str, apply: bool,
                          idp_client=None,
                          _on_update: "Callable[[str, str], None] | None" = None) -> int:
    """Update `custom:vehicleId` in every pool in pool_ids.

    Matches users by their current custom:vehicleId == old and sets it to new.
    Returns the total number of users updated (or that would be updated).

    idp_client: injected Cognito IDP client (for tests); if None, a real boto3
    client is built for `region`.
    """
    if idp_client is None:
        idp_client = boto3.client("cognito-idp", region_name=region)

    total = 0
    for pool_id in pool_ids:
        print(f"\n  Cognito pool {pool_id}")
        paginator = idp_client.get_paginator("list_users")
        matched = []
        for page in paginator.paginate(UserPoolId=pool_id):
            for u in page.get("Users", []):
                for a in u.get("Attributes", []):
                    if a["Name"] == "custom:vehicleId" and a["Value"] == old:
                        matched.append(u["Username"])

        print(f"    found {len(matched)} user(s) with custom:vehicleId={old}")
        for username in matched:
            if apply:
                idp_client.admin_update_user_attributes(
                    UserPoolId=pool_id,
                    Username=username,
                    UserAttributes=[{"Name": "custom:vehicleId", "Value": new}],
                )
                print(f"    updated {username}")
                if _on_update:
                    _on_update(pool_id, username)
            else:
                print(f"    [dry-run] would update {username} -> {new}")
        total += len(matched)
    return total


def migrate_iot(iot_client, thing_name: str,
                old: str, new: str, apply: bool) -> None:
    """Update the vehicleId attribute on an IoT Thing using merge=True.

    merge=True preserves all other attributes on the thing (spec § D3).
    """
    print(f"\n  IoT thing {thing_name}")
    if not apply:
        print(f"    [dry-run] would set vehicleId={new} on {thing_name}")
        return
    iot_client.update_thing(
        thingName=thing_name,
        attributePayload={
            "attributes": {"vehicleId": new},
            "merge": True,
        },
    )
    print(f"    updated vehicleId on {thing_name}")


def verify(ddb, stage: str, region: str, old: str, new: str) -> bool:
    """Count both IDs on every surface. Clean means old==0 everywhere."""
    print(f"\n{'=' * 72}\nVERIFY  old={old}  new={new}\n{'=' * 72}")
    clean = True
    for spec in KEY_REWRITE + ATTR_UPDATE:
        prefix = spec.get("prefix", "cms")
        name = _table_name(stage, spec["suffix"], prefix)
        table = ddb.Table(name)
        try:
            n_old = len(_collect(table, spec, old))
            n_new = len(_collect(table, spec, new))
        except (BotoCoreError, ClientError) as e:
            print(f"  {name:<56} ERROR {e}")
            clean = False
            continue
        flag = "" if n_old == 0 else "  <-- STALE"
        if n_old:
            clean = False
        print(f"  {name:<56} old={n_old:<7} new={n_new:<7}{flag}")

    n = migrate_cognito(stage, region, old, new, apply=False)
    if n:
        clean = False
    return clean


# ---------------------------------------------------------------------------
# --map helpers
# ---------------------------------------------------------------------------

def _rederive_map(ddb, stage: str,
                  pairs: list[dict],
                  apply: bool = False) -> list[dict] | None:
    """Validate a cohort file against the live vehicles table.

    Structural checks (all modes):
      - old must not equal new;
      - each old_id and new_id must be unique within the map.

    Live-table checks:
      - (apply only) new_id must not already exist in vehicles;
      - old_id row must exist and its `vin` must equal new_id.

    Returns the validated pairs on success, or None (with a printed reason).
    """
    vehicles = ddb.Table(f"cms-{stage}-storage-vehicles")

    # Pass 1: structural checks (no DynamoDB reads needed)
    seen_old: set[str] = set()
    seen_new: set[str] = set()
    for pair in pairs:
        old_id = pair["old"]
        new_id = pair["new"]

        if old_id == new_id:
            print(
                f"MAP REFUSED: old == new ({old_id!r}); "
                "a self-move would delete the car's data (spec § D3)"
            )
            return None

        if old_id in seen_old:
            print(f"MAP REFUSED: duplicate old id {old_id!r} in cohort")
            return None
        if new_id in seen_new:
            print(f"MAP REFUSED: duplicate new id {new_id!r} in cohort")
            return None

        seen_old.add(old_id)
        seen_new.add(new_id)

    # Pass 2: live-table checks
    for pair in pairs:
        old_id = pair["old"]
        new_id = pair["new"]

        # Check old row first — so we can detect the "done" state.
        item = vehicles.get_item(Key={"vehicleId": old_id}).get("Item")
        if item is None:
            # Old row absent: might be done (moved) or genuinely missing.
            new_item = vehicles.get_item(Key={"vehicleId": new_id}).get("Item")
            if (new_item is not None
                    and new_item.get("vin") == new_id
                    and new_item.get("vehicleId") == new_id):
                # Car is fully done: skip key-rewrite/attr-update but still
                # allow step 8 to run.
                pair["_done"] = True
                continue
            print(
                f"MAP: {old_id} not found in vehicles table "
                f"(absent or already moved)"
            )
            return None

        # In --apply mode, refuse if new_id already exists as a different vehicle
        # row (would merge two vehicles).  Dry-run skips this so the copy pass
        # can still preview what would happen (the copy detects the conflict anyway).
        # Exception: if new_id looks like a previously-migrated copy of old_id
        # (vehicleId == vin == new_id), it's an idempotent re-run — allow it;
        # any content difference is caught by the copy phase.
        if apply:
            new_item = vehicles.get_item(Key={"vehicleId": new_id}).get("Item")
            if new_item is not None:
                looks_migrated = (new_item.get("vehicleId") == new_id
                                  and new_item.get("vin") == new_id)
                if not looks_migrated:
                    print(
                        f"MAP REFUSED: {new_id} already exists in vehicles table "
                        "(destination conflict — migrating would merge two vehicles; "
                        "spec § D3)"
                    )
                    return None

        actual_vin = item.get("vin")
        if actual_vin != new_id:
            print(
                f"MAP VIN mismatch for {old_id}: "
                f"live vin={actual_vin!r}, map says new={new_id!r}; "
                f"run stops (spec § D3)"
            )
            return None

    return pairs


def _preflight_car(ddb, stage: str, old_id: str, ecs_client) -> list[str]:
    """Per-car safety checks before any writes.  Returns a list of refusal reasons
    (empty = safe to proceed).

    Checks (in order):
      a) A RUNNING ECS task in cluster cms-<stage>-simulation names this car via
         EITHER group=f"sim:{vehicle_id}" (simulation lambda ~line 2909) OR a
         VEHICLE_NAME container-override env whose value before the first '-'
         equals the car's VIN (FWE agent tasks with no group field;
         _agent_stop ~3745 / _check_running_tasks).
         ECS calls are read-only: list_tasks (desiredStatus=RUNNING, nextToken
         followed) + describe_tasks (chunks of 100) only.  Only VEHICLE_NAME is
         read from override envs; no other value is printed or retained (they
         can carry key material).
      b) The vehicles row has connectionStatus='connected'.
      c) The car is on the live-tier roster (storage-live-plan planDate='roster',
         sk=vehicle_id).
    """
    reasons: list[str] = []

    # Fetch vehicles row first: VIN is needed for the VEHICLE_NAME check in (a).
    vehicles_table = ddb.Table(_table_name(stage, "storage-vehicles"))
    row = vehicles_table.get_item(Key={"vehicleId": old_id}).get("Item") or {}
    vin = row.get("vin", old_id)   # for divergent cars vin != old_id

    # (a) Running simulation or FWE agent task
    cluster = f"cms-{stage}-simulation"
    try:
        # Collect all RUNNING task ARNs, following nextToken until exhausted.
        all_arns: list[str] = []
        next_token: str = ""
        while True:
            kw: dict[str, Any] = {"cluster": cluster, "desiredStatus": "RUNNING"}
            if next_token:
                kw["nextToken"] = next_token
            resp = ecs_client.list_tasks(**kw)
            all_arns.extend(resp.get("taskArns", []))
            next_token = resp.get("nextToken", "")
            if not next_token:
                break

        # Describe in chunks of 100 (real ECS API limit is 100 per call).
        found_task = False
        for i in range(0, len(all_arns), 100):
            chunk = all_arns[i : i + 100]
            tasks = ecs_client.describe_tasks(
                cluster=cluster, tasks=chunk
            ).get("tasks", [])
            for task in tasks:
                # Simulation task: group = "sim:<vehicleId>"
                if task.get("group") == f"sim:{old_id}":
                    reasons.append(
                        f"vehicle {old_id} has a RUNNING simulation task "
                        f"in cluster {cluster} (group=sim:{old_id}); "
                        f"stop simulation before migrating"
                    )
                    found_task = True
                    break
                # FWE agent task: VEHICLE_NAME before first '-' == car's VIN.
                # Only VEHICLE_NAME is read; other override values are skipped
                # (they can carry TLS private keys and similar key material).
                for override in task.get("overrides", {}).get(
                    "containerOverrides", []
                ):
                    for env in override.get("environment", []):
                        if env["name"] == "VEHICLE_NAME":
                            prefix = env["value"].split("-", 1)[0]
                            if prefix == vin:
                                reasons.append(
                                    f"vehicle {old_id} (VIN {vin}) has a "
                                    f"RUNNING FWE agent task in cluster "
                                    f"{cluster} (VEHICLE_NAME env starts "
                                    f"with VIN); stop the agent before "
                                    f"migrating"
                                )
                                found_task = True
                            break  # read only VEHICLE_NAME; stop after it
                    if found_task:
                        break
                if found_task:
                    break
            if found_task:
                break
    except ClientError as exc:
        code = exc.response.get("Error", {}).get("Code", "")
        if code == "ClusterNotFoundException":
            # Cluster absent -> no simulation tasks running -> safe to proceed.
            pass
        else:
            reasons.append(f"ECS preflight error for {old_id}: {exc}")
    except Exception as exc:  # noqa: BLE001
        reasons.append(f"ECS preflight error for {old_id}: {exc}")

    # (b) Connected car -- row already fetched above.
    if row.get("connectionStatus") == "connected":
        reasons.append(
            f"vehicle {old_id} is connected (connectionStatus=connected); "
            f"migrate only disconnected vehicles"
        )

    # (c) Live-tier roster
    plan_table = ddb.Table(_table_name(stage, "storage-live-plan"))
    roster_row = plan_table.get_item(
        Key={"planDate": "roster", "sk": old_id}
    ).get("Item")
    if roster_row is not None:
        reasons.append(
            f"vehicle {old_id} is on the live-tier roster "
            f"(planDate='roster', sk={old_id!r}); "
            f"remove from roster before migrating"
        )

    return reasons


def _dryrun_dest_counts(table, src: list[dict], old: str, new: str,
                        key_attrs: list[str]) -> tuple[int, int]:
    """Dry-run helper: check destination keys for planned copies using BatchGetItem.

    Fetches up to 100 keys per call (ConsistentRead=True, follow UnprocessedKeys).
    Returns (identical_count, differing_count).
    """
    if not src:
        return (0, 0)

    dests = [_transform(item, old, new) for item in src]
    dest_keys = [_key_of(d, key_attrs) for d in dests]
    dest_by_key = {json.dumps(k, sort_keys=True, default=_json_serial): d
                   for k, d in zip(dest_keys, dests)}

    identical = 0
    differing = 0
    # Use the DynamoDB resource (Python-native types) for batch_get_item.
    _region = table.meta.client.meta.region_name
    _ddb_res = boto3.resource("dynamodb", region_name=_region)
    _tname = table.name
    chunk_size = 100
    for i in range(0, len(dest_keys), chunk_size):
        chunk_keys = dest_keys[i:i + chunk_size]
        request: dict = {_tname: {"Keys": chunk_keys, "ConsistentRead": True}}
        while request:
            resp = _ddb_res.batch_get_item(RequestItems=request)
            for existing in resp.get("Responses", {}).get(_tname, []):
                k = _key_of(existing, key_attrs)
                k_str = json.dumps(k, sort_keys=True, default=_json_serial)
                desired = dest_by_key.get(k_str)
                if desired is None:
                    continue
                if existing == desired:
                    identical += 1
                else:
                    differing += 1
            request = resp.get("UnprocessedKeys") or {}
    return identical, differing


def _preflight_tables(ddb, stage: str) -> bool:
    """Verify every D2 surface table exists.  Print and return False if any are absent."""
    missing = []
    for spec in KEY_REWRITE + ATTR_UPDATE:
        prefix = spec.get("prefix", "cms")
        name = _table_name(stage, spec["suffix"], prefix)
        table = ddb.Table(name)
        try:
            table.scan(Limit=1)
        except ClientError as e:
            code = e.response["Error"]["Code"]
            if code in ("ResourceNotFoundException", "ResourceNotFound"):
                missing.append(name)
                print(f"PREFLIGHT: table not found: {name}")
            else:
                raise
    return not missing


def _rebuild_latest_rows(stage: str, region: str, new_id: str, apply: bool,
                         _on_write: "Callable[[str, str, dict], None] | None" = None) -> None:
    """Step 8 (spec § D4): rebuild safety-events-latest and
    maintenance-alerts-latest rows for the new vehicleId by importing and
    calling functions from the authoritative backfill scripts.

    maintenance-alerts-latest is rebuilt via a full recompute (exact counts
    from the current alerts — not a copy or delta).

    Dry-run: prints what would be done; does NOT call the backfill functions.
    """
    import backfill_safety_events_latest as _sel
    import backfill_maintenance_alerts_latest as _mal

    if not apply:
        print(f"    [dry-run step 8] would rebuild safety-events-latest for "
              f"{new_id} via backfill_safety_events_latest.newest_per_vehicle")
        print(f"    [dry-run step 8] would recompute maintenance-alerts-latest for "
              f"{new_id} via backfill_maintenance_alerts_latest.recompute_vehicle")
        return

    ddb_client = boto3.client("dynamodb", region_name=region)
    ddb_resource = _ddb(region)

    # Rebuild safety-events-latest for new_id.
    events_table = _table_name(stage, "storage-safety-events")
    sel_latest = _table_name(stage, "storage-safety-events-latest")
    best, _, _ = _sel.newest_per_vehicle(ddb_client, events_table)
    if new_id in best:
        try:
            ddb_client.update_item(
                TableName=sel_latest,
                Key={"vehicleId": {"S": new_id}},
                UpdateExpression=_sel._UPDATE,
                ConditionExpression=_sel._CONDITION,
                ExpressionAttributeValues={":ts": {"N": str(best[new_id])}},
            )
            print(f"    step 8: rebuilt safety-events-latest for {new_id}")
            if _on_write:
                _on_write("step8-update", sel_latest, {"vehicleId": new_id})
        except ClientError as e:
            if e.response["Error"]["Code"] != "ConditionalCheckFailedException":
                print(f"    step 8: safety-events-latest update error: {e}")
    else:
        print(f"    step 8: no safety events for {new_id} in safety-events table")

    # Full-recompute maintenance-alerts-latest for new_id (exact counts, not delta).
    names = _mal.table_names(stage)
    result = _mal.recompute_vehicle(ddb_client, names, new_id)
    if result:
        print(f"    step 8: recomputed maintenance-alerts-latest for {new_id} "
              f"({len([k for k in result if k != 'latestTs'])} counter(s))")
        if _on_write:
            _on_write("step8-update", _table_name(stage, "storage-maintenance-alerts-latest"),
                      {"vehicleId": new_id})
    else:
        print(f"    step 8: no countable alerts for {new_id} — latest row not written")



# ---------------------------------------------------------------------------
# --repair-residue helpers  (spec § D5)
# ---------------------------------------------------------------------------

def _build_expected_condition(expected: dict):
    """Build a ConditionExpression that checks all expected attribute values.

    Used by repair_residue to ensure a delete or update only proceeds when the
    row still matches the snapshot taken during the inventory (TOCTOU guard).
    """
    condition = None
    for attr, val in expected.items():
        cond = Attr(attr).eq(val)
        condition = cond if condition is None else condition & cond
    return condition


def _hold_line(table: str, row: dict) -> str:
    """One holds.jsonl line: the full row as DynamoDB JSON (TypeSerializer; B/BS as
    base64), so every type round-trips and the row can go back with
    `aws dynamodb put-item --item` (review wide-delete cycle 2 W3)."""
    import base64
    from boto3.dynamodb.types import TypeSerializer
    ser = TypeSerializer()

    def b64(v):
        if isinstance(v, dict):
            return {k: b64(x) for k, x in v.items()}
        if isinstance(v, list):
            return [b64(x) for x in v]
        if isinstance(v, (bytes, bytearray)):
            return base64.b64encode(bytes(v)).decode("ascii")
        return v
    return json.dumps({"table": table, "item": {k: b64(ser.serialize(v)) for k, v in row.items()}},
                      sort_keys=True)


def _hold_line_to_item(line: str) -> tuple[str, dict]:
    """Inverse of _hold_line: (table, row) with boto3 resource types."""
    import base64
    from boto3.dynamodb.types import TypeDeserializer
    de = TypeDeserializer()
    d = json.loads(line)

    def unb64(v, tag=None):
        if tag in ("B",):
            return base64.b64decode(v)
        if tag in ("BS",):
            return [base64.b64decode(x) for x in v]
        if isinstance(v, dict):
            return {k: unb64(x, k) for k, x in v.items()}
        if isinstance(v, list):
            return [unb64(x) for x in v]
        return v
    return d["table"], {k: de.deserialize(unb64(v)) for k, v in d["item"].items()}


# Most attributes a Phase 3 delete condition names. Three limits, the first of which
# binds at 151 terms: DynamoDB allows 300 operators in an expression and N terms make
# 2N-1 (each `=` and each `AND`); botocore's deepcopy of boto3's left-deep `&` tree
# overflows the default recursion limit at ~160 terms; the 4 KB expression limit is
# reached at ~200 (~1.8 KB at 100). Rows of up to 269 attributes seen 2026-11-06
# (issue 2026-11-06-vin-migration-delete-condition-too-wide). Keep this <= 150.
_DELETE_CONDITION_MAX_ATTRS = 100


def _build_bounded_expected_condition(item: dict, key_attrs) -> "Any":
    """Phase 3 delete condition: the row's key attributes, then its other attributes
    in name order, at most _DELETE_CONDITION_MAX_ATTRS in all.

    A row no wider than the cap gets the full check (same as
    _build_expected_condition). For a wider row the attributes left out are checked
    after the delete: _delete_key_rewrite_rows compares the ALL_OLD row with the
    Phase 1 snapshot and puts a differing row back under the old id (HOLD).
    """
    names = [k for k in key_attrs if k in item]
    names += sorted(k for k in item if k not in names)
    return _build_expected_condition({k: item[k] for k in names[:_DELETE_CONDITION_MAX_ATTRS]})


_DEC_FRAC_RE = re.compile(
    r'^-?\d+\.\d*(?:[eE][+-]?\d+)?$'   # "0.85", "37.774929123456789"
    r'|^-?\d+[eE][+-]?\d+$'             # "1e10", "-3E-5"
)


def _parse_decimal_strings(obj: Any) -> Any:
    """Undo str()-encoded Decimals produced by _json_serial.

    _json_serial writes non-integer Decimals as str() so that 16-17 significant
    digit values survive a JSON round-trip without precision loss.  Strings that
    look like fractional decimal numbers (contain '.' or an exponent but no
    letters other than 'e'/'E') are converted back to Decimal; all other strings
    are left untouched.
    """
    if isinstance(obj, str) and _DEC_FRAC_RE.match(obj):
        try:
            return Decimal(obj)
        except Exception:  # pragma: no cover – malformed edge cases
            pass
    if isinstance(obj, dict):
        return {k: _parse_decimal_strings(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_parse_decimal_strings(v) for v in obj]
    return obj


def _load_residue(f) -> list[dict]:
    """Read a residue file; accepts a JSON array OR newline-delimited JSON.

    Floats (JSON number literals) are parsed as Decimal via parse_float=Decimal.
    Fractional Decimals written as strings by _json_serial are converted back
    to Decimal by _parse_decimal_strings, preserving full precision.
    """
    text = f.read().strip()
    if not text:
        return []
    if text[0] == "[":
        items = json.loads(text, parse_float=Decimal)
    else:
        items = [json.loads(line, parse_float=Decimal)
                 for line in text.splitlines() if line.strip()]
    return [_parse_decimal_strings(item) for item in items]


def _json_serial(obj: Any) -> Any:
    """JSON default: convert Decimal to int or str so values round-trip exactly.

    Non-integer Decimals are serialised as str (not float) so that values
    with 16-17 significant digits survive a JSON round-trip without precision
    loss.  _load_residue / json.loads(…, parse_float=Decimal) restores them.
    """
    if isinstance(obj, Decimal):
        return int(obj) if obj % 1 == 0 else str(obj)
    return str(obj)


def repair_residue(ddb, stage: str, residue: list[dict], apply: bool,
                   region: str = "us-west-2",
                   _on_write: "Callable[[str, str, dict], None] | None" = None) -> int:
    """Process residue entries from spec § D5.

    Each entry is:
      {table_suffix: str, key: dict, expected: dict, [action: str], [vin: str],
       [rebuild_latest_for: str]}

    action "delete" (default) — delete the row if current values == expected.
      If the entry has rebuild_latest_for, call recompute_vehicle for that id
      after the delete so the summary row reflects the remaining alerts.
    action "set_vin" + "vin"  — update the vin attribute if the row matches
        expected AND the current vin != the target vin (empty-string vin is
        treated as stale per § D5 c).

    A row whose current values differ from expected is skipped and reported
    (it has changed since the inventory; never touched).

    Dry run (apply=False): prints planned actions and row counts; writes nothing.

    Returns the number of error-skipped rows (changed since inventory or
    condition failed); idempotent skips (row not found, vin already correct,
    destination already present) do not count toward the return value.
    Callers should exit non-zero when the return value > 0.
    """
    skipped = 0
    error_skipped = 0
    processed = 0
    for entry in residue:
        suffix = entry["table_suffix"]
        key = entry["key"]
        expected = entry["expected"]
        action = entry.get("action", "delete")
        prefix = entry.get("prefix", "cms")

        name = _table_name(stage, suffix, prefix)
        table = ddb.Table(name)

        print(f"\n  {name} {key}")

        # Fetch the current row; compare against the inventory snapshot.
        current = table.get_item(Key=key).get("Item")

        if current is None:
            print("    SKIP: row not found (already gone or never existed)")
            skipped += 1
            continue

        # Subset check: every field recorded in `expected` must still match.
        # (expected may be a projection-only snapshot; extra attrs on current
        # are ignored so that large rows can be planned efficiently.)
        if not all(current.get(k) == v for k, v in expected.items()):
            print(
                f"    SKIP: values changed since inventory "
                f"(expected={expected!r}, got={current!r})"
            )
            skipped += 1
            error_skipped += 1
            continue

        if action == "delete":
            if not apply:
                print("    [dry-run] would delete")
                processed += 1
                continue
            condition = _build_expected_condition(expected)
            try:
                kwargs: dict = {"Key": key}
                if condition is not None:
                    kwargs["ConditionExpression"] = condition
                table.delete_item(**kwargs)
                print("    DELETED")
                processed += 1
                if _on_write:
                    _on_write("delete", name, key)
            except ClientError as exc:
                if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                    print("    SKIP: conditional check failed (row changed)")
                    skipped += 1
                    error_skipped += 1
                else:
                    raise
            # rebuild_latest_for: recompute the summary after deleting its entry
            rebuild_for = entry.get("rebuild_latest_for")
            if rebuild_for and apply:
                import backfill_maintenance_alerts_latest as _mal_rr
                _rr_client = boto3.client("dynamodb", region_name=region)
                _rr_names = _mal_rr.table_names(stage)
                _rr_result = _mal_rr.recompute_vehicle(_rr_client, _rr_names, rebuild_for)
                if _rr_result:
                    print(f"    step 8: recomputed maintenance-alerts-latest for "
                          f"{rebuild_for}")
                    if _on_write:
                        _on_write("step8-update",
                                  _table_name(stage, "storage-maintenance-alerts-latest"),
                                  {"vehicleId": rebuild_for})
                else:
                    print(f"    step 8: no alerts remain for {rebuild_for} — "
                          f"latest row not written")

        elif action == "set_vin":
            target_vin = entry["vin"]
            current_vin = current.get("vin")
            if current_vin == target_vin:
                print(f"    SKIP: vin already correct ({target_vin!r})")
                skipped += 1
                continue
            if not apply:
                print(f"    [dry-run] would set vin={target_vin!r}")
                processed += 1
                continue
            condition = _build_expected_condition(expected)
            # Absent-vin rows: expected has no 'vin' key → add attribute_not_exists
            # guard so a vin that appeared between derive and repair is not clobbered.
            if "vin" not in expected:
                absent_cond = Attr("vin").not_exists()
                condition = absent_cond if condition is None else condition & absent_cond
            try:
                kwargs_u: dict = {
                    "Key": key,
                    "UpdateExpression": "SET #v = :v",
                    "ExpressionAttributeNames": {"#v": "vin"},
                    "ExpressionAttributeValues": {":v": target_vin},
                }
                if condition is not None:
                    kwargs_u["ConditionExpression"] = condition
                table.update_item(**kwargs_u)
                print(f"    SET vin={target_vin!r}")
                processed += 1
                if _on_write:
                    _on_write("set_vin", name, key)
            except ClientError as exc:
                if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                    print("    SKIP: conditional check failed (row changed)")
                    skipped += 1
                    error_skipped += 1
                else:
                    raise

        elif action == "move":
            new_key   = entry.get("new_key", {})
            new_attrs = entry.get("new_attrs", {})

            # Build new item: copy current, overlay new_key, then new_attrs.
            new_item = dict(current)
            new_item.update(new_key)
            new_item.update(new_attrs)

            # Use the first attribute in new_key as the attribute_not_exists guard.
            pk_attr = next(iter(new_key)) if new_key else list(new_item.keys())[0]

            if not apply:
                print(f"    [dry-run] would move to {new_key}")
                processed += 1
                continue

            # PUT new row (conditional on destination absent).
            put_ok = False
            put_actually_done = False   # True only when we issued a real put
            try:
                table.put_item(
                    Item=new_item,
                    ConditionExpression=Attr(pk_attr).not_exists(),
                )
                put_ok = True
                put_actually_done = True
            except ClientError as exc:
                if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                    existing_at_dest = table.get_item(Key=new_key).get("Item")
                    if existing_at_dest == new_item:
                        put_ok = True
                        print("    already at destination (identical — idempotent)")
                    else:
                        print(
                            f"    SKIP: destination {new_key} has different content; "
                            f"old row kept"
                        )
                        skipped += 1
                        error_skipped += 1
                        continue
                else:
                    raise

            if put_ok:
                # Log: actual put → "move-put"; identical existing → "move-skip-identical".
                if _on_write:
                    _on_write("move-put" if put_actually_done else "move-skip-identical",
                              name, new_key)
                # DELETE old row — only after put verified.
                condition = _build_expected_condition(expected)
                try:
                    kwargs_del: dict = {"Key": key}
                    if condition is not None:
                        kwargs_del["ConditionExpression"] = condition
                    table.delete_item(**kwargs_del)
                    print(f"    MOVED to {new_key}")
                    processed += 1
                    if _on_write:
                        _on_write("move-delete", name, key)
                except ClientError as exc:
                    if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                        print("    SKIP: conditional check failed on delete (row changed)")
                        skipped += 1
                        error_skipped += 1
                        if _on_write:
                            _on_write("move-delete-failed", name, key)
                    else:
                        raise

        else:
            print(f"    WARN: unknown action {action!r}, skipping")
            skipped += 1

    print(f"\n  repair-residue summary: processed={processed}, skipped={skipped} "
          f"(error_skipped={error_skipped})")
    return error_skipped


# ---------------------------------------------------------------------------
# --derive-residue  (spec § D5, C2)
# ---------------------------------------------------------------------------

# Hardcoded D5 constants (spec § D5 a/b/c).
_D5_MRDN15    = "MRDN0000000000015"
_D5_MRDN12    = "MRDN0000000000012"
_D5_VO_VIN    = "MRDCW01H8PC00V7RD"
_D5_P0171_TS  = 1792426127177
_D5_P0171_AID = f"{_D5_MRDN15}|{_D5_P0171_TS}|P0171|MEDIUM"

# Tables scanned for stale vin in (c): (prefix, suffix, [key_attr, ...])
_D5_SET_VIN_TABLES: list[tuple[str, str, list[str]]] = [
    ("cms", "storage-telemetry",       ["vehicleId", "timestamp"]),
    ("cms", "storage-safety-events",   ["eventId"]),
    ("cms", "storage-dtc-history",     ["vehicleId", "timestamp"]),
    ("cms", "storage-service-history", ["vehicleId", "serviceDate"]),
]

_DERIVE_PARALLEL_SEGS = 4   # 4 for lightweight; bump to 32 for production


def derive_residue(ddb, stage: str, out_path: str,
                   parallel_segs: int = _DERIVE_PARALLEL_SEGS) -> None:
    """Read live data; write one JSON line per planned action to out_path.

    Never writes to DynamoDB.  The output is suitable as input to
    --repair-residue (JSON array or JSONL — both accepted by _load_residue).

    Per spec § D5:
      (a) Delete the four P0171 rows for MRDN0000000000015.
      (b) Move storage-telemetry rows stored under vehicleId=MRDN0000000000012
          to vehicleId=MRDCW01H8PC00V7RD with vin set to it.
      (c) set_vin every row of telemetry/safety-events/dtc-history/service-history
          whose vin differs from the registry VIN of its vehicleId (empty-string
          counts as stale; orphan vehicleId is reported, not planned).
          Move DMS telematics-events rows with vehicle_vin=MRDN0000000000012 to
          vehicle_vin=MRDCW01H8PC00V7RD.

    Prints per-table planned counts.  Writes output as newline-delimited JSON.
    """
    entries: list[dict] = []

    print(f"\nDERIVE-RESIDUE  stage={stage}")

    # ── (a) P0171 rows ────────────────────────────────────────────────────
    print("\n--- (a) P0171 deletes ---")
    _p0171_specs: list[tuple[str, str, dict]] = [
        ("cms", "storage-maintenance-alerts",
         {"alertId": _D5_P0171_AID}),
        ("cms", "storage-maintenance-alerts-counted",
         {"alertId": _D5_P0171_AID}),
        ("cms", "storage-dtc-history",
         {"vehicleId": _D5_MRDN15, "timestamp": _D5_P0171_TS}),
        ("cms", "storage-maintenance-alerts-latest",
         {"vehicleId": _D5_MRDN15}),
    ]
    for pfx, sfx, key in _p0171_specs:
        name = _table_name(stage, sfx, pfx)
        item = ddb.Table(name).get_item(Key=key).get("Item")
        if item is None:
            print(f"  {name} {key}: NOT FOUND (reported, not planned)")
            continue
        entry: dict = {
            "table_suffix": sfx, "prefix": pfx,
            "key": key, "expected": item, "action": "delete",
        }
        if sfx == "storage-maintenance-alerts-latest":
            entry["rebuild_latest_for"] = _D5_MRDN15
        entries.append(entry)
        print(f"  {name}: planned delete")

    # ── (b) storage-telemetry move from MRDN12 → VO_VIN ──────────────────
    print(f"\n--- (b) storage-telemetry move {_D5_MRDN12} → {_D5_VO_VIN} ---")
    tel_name  = _table_name(stage, "storage-telemetry")
    tel_table = ddb.Table(tel_name)
    b_rows = list(_paginate(
        tel_table.query,
        KeyConditionExpression=Key("vehicleId").eq(_D5_MRDN12),
    ))
    for row in b_rows:
        row_key = {"vehicleId": row["vehicleId"], "timestamp": row["timestamp"]}
        new_key = {"vehicleId": _D5_VO_VIN, "timestamp": row["timestamp"]}
        entries.append({
            "table_suffix": "storage-telemetry", "prefix": "cms",
            "key":      row_key,
            "expected": {k: row[k] for k in row_key},
            "action":   "move",
            "new_key":  new_key,
            "new_attrs": {"vehicleId": _D5_VO_VIN, "vin": _D5_VO_VIN},
        })
    _D5_EXPECTED_TEL = 2680
    _tel_note = (f" (expected ~{_D5_EXPECTED_TEL}; verify against inventory)"
                 if len(b_rows) != _D5_EXPECTED_TEL else "")
    print(f"  {tel_name}: planned {len(b_rows)} move(s){_tel_note}")

    # ── (c) stale vin — build VIN lookup once ─────────────────────────────
    print("\n--- (c) stale vin set_vin ---")
    veh_name = _table_name(stage, "storage-vehicles")
    vin_map: dict[str, str] = {}
    for row in _paginate(
        ddb.Table(veh_name).scan,
        ProjectionExpression="#vid, #v",
        ExpressionAttributeNames={"#vid": "vehicleId", "#v": "vin"},
    ):
        vin_map[row["vehicleId"]] = row.get("vin", "")

    for pfx, sfx, key_attrs in _D5_SET_VIN_TABLES:
        name  = _table_name(stage, sfx, pfx)
        table = ddb.Table(name)
        # Project: key attrs + vehicleId + vin (deduplicated)
        proj_list = list(dict.fromkeys(key_attrs + ["vehicleId", "vin"]))
        aliases   = {f"#f{i}": a for i, a in enumerate(proj_list)}
        proj_expr = ", ".join(sorted(aliases))  # "#f0, #f1, ..."
        n_sv = 0
        n_orphans = 0
        for seg in range(parallel_segs):
            for row in _paginate(
                table.scan,
                Segment=seg,
                TotalSegments=parallel_segs,
                ProjectionExpression=proj_expr,
                ExpressionAttributeNames=aliases,
            ):
                vid = row.get("vehicleId")
                if vid is None:
                    continue
                if vid not in vin_map:
                    n_orphans += 1
                    continue
                registry_vin = vin_map[vid]
                row_vin = row.get("vin", "")
                if row_vin == registry_vin:
                    continue   # already correct — not planned
                rkey = {k: row[k] for k in key_attrs if k in row}
                # Only an ABSENT vin is left out of expected, so repair_residue
                # adds attribute_not_exists(vin). A present vin, even "" (the
                # demo seed writes "" on purpose), stays in expected, so the
                # condition is vin = "" (issue 2026-11-05-residue-repair-
                # skips-empty-vin-rows).
                expected_sv = dict(rkey, vin=row_vin) if "vin" in row else dict(rkey)
                entries.append({
                    "table_suffix": sfx, "prefix": pfx,
                    "key":      rkey,
                    "expected": expected_sv,
                    "action":   "set_vin",
                    "vin":      registry_vin,
                })
                n_sv += 1
        print(f"  {name}: {n_sv} set_vin planned, {n_orphans} orphan(s) reported")

    # ── (c) DMS telematics-events key move ────────────────────────────────
    print(f"\n--- (c) DMS telematics-events move {_D5_MRDN12} → {_D5_VO_VIN} ---")
    dms_name  = _table_name(stage, "telematics-events", "dms")
    dms_table = ddb.Table(dms_name)
    dms_rows = list(_paginate(
        dms_table.query,
        KeyConditionExpression=Key("vehicle_vin").eq(_D5_MRDN12),
    ))
    for row in dms_rows:
        row_key = {"vehicle_vin": row["vehicle_vin"], "event_ts": row["event_ts"]}
        new_key = {"vehicle_vin": _D5_VO_VIN, "event_ts": row["event_ts"]}
        entries.append({
            "table_suffix": "telematics-events", "prefix": "dms",
            "key":      row_key,
            "expected": {k: row[k] for k in row_key},
            "action":   "move",
            "new_key":  new_key,
        })
    _D5_EXPECTED_DMS = 1710
    _dms_note = (f" (expected ~{_D5_EXPECTED_DMS}; verify against inventory)"
                 if len(dms_rows) != _D5_EXPECTED_DMS else "")
    print(f"  {dms_name}: planned {len(dms_rows)} move(s){_dms_note}")

    # ── write output ──────────────────────────────────────────────────────
    # Deduplicate entries by (table_suffix, key) — parallel scan segments in moto
    # return each row once per segment; in production this prevents double-planning
    # when a row genuinely spans the segment boundary.
    seen_entry_keys: set[str] = set()
    unique_entries: list[dict] = []
    for _e in entries:
        _ek = json.dumps((_e.get("table_suffix"), _e.get("key")), sort_keys=True,
                         default=_json_serial)
        if _ek not in seen_entry_keys:
            seen_entry_keys.add(_ek)
            unique_entries.append(_e)
    if len(unique_entries) < len(entries):
        print(f"\nDEDUPE: removed {len(entries) - len(unique_entries)} duplicate entries")
    entries = unique_entries

    with open(out_path, "w") as _out:
        for entry in entries:
            _out.write(json.dumps(entry, default=_json_serial) + "\n")

    print(f"\nDERIVE-RESIDUE: {len(entries)} entries written to {out_path}")


# ---------------------------------------------------------------------------
# main
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(
        description="Migrate a vehicleId across all referencing surfaces.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    p.add_argument("--stage", required=True)
    p.add_argument("--region", default="us-west-2")

    # Single-pair mode (legacy)
    p.add_argument("--old", help="current vehicleId (--old/--new mode)")
    p.add_argument("--new", help="replacement vehicleId (--old/--new mode)")

    # Batch mode
    p.add_argument("--map", metavar="COHORT_FILE",
                   help='JSON file with [{"old":…,"new":…}] pairs')
    p.add_argument("--cognito-pool-names", nargs="+", metavar="NAME",
                   help="Cognito user pool names to update (resolved by name via "
                        "ListUserPools; default: cms-<stage>-ui-users "
                        "vsa-<stage>-meridian-fleet)")

    p.add_argument("--rebuild-latest-only", action="store_true",
                   help="with --map: run step 8 for every car in the map and "
                        "delete any latest row still under the old id; "
                        "run again 10+ minutes after each cohort to let the "
                        "MaintenanceAlertsLatestUpdater Lambda settle")
    p.add_argument("--repair-residue", metavar="RESIDUE_FILE",
                   help="process residue file (spec § D5): conditional "
                        "delete / set-vin / move per entry; exits non-zero "
                        "if any entry was skipped (changed since inventory)")

    p.add_argument("--derive-residue", metavar="OUT_FILE",
                   help="derive the D5 residue plan from live data; writes one "
                        "JSON line per planned action to OUT_FILE; read-only — "
                        "refuses --apply")

    p.add_argument("--apply", action="store_true",
                   help="perform mutations (default is dry-run)")
    p.add_argument("--rewrite-narratives", action="store_true",
                   help="also rewrite the ID where it is embedded in free-text "
                        "agent output (fabricates a record of what an agent said"
                        " — acceptable only for synthetic demo data)")
    p.add_argument("--verify-only", action="store_true",
                   help="report counts for both IDs and exit (--old/--new mode only)")
    p.add_argument("--run-dir", metavar="DIR",
                   help="directory for run records: plan.jsonl (dry-run) or "
                        "writes.jsonl (--apply); created if absent; "
                        "default: /private/tmp/<UTC stamp>-vehicleid-vin/")
    args = p.parse_args(argv)

    # ── run-dir setup ───────────────────────────────────────────────────────
    import os as _os
    from datetime import datetime, timezone
    if args.run_dir:
        run_dir = args.run_dir
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        run_dir = f"/private/tmp/{stamp}-vehicleid-vin"
    _os.makedirs(run_dir, exist_ok=True)
    _plan_file   = _os.path.join(run_dir, "plan.jsonl")
    _writes_file = _os.path.join(run_dir, "writes.jsonl")

    import re as _re
    _ACCT_RE = _re.compile(r"\b\d{12}\b")

    def _scrub(name: str) -> str:
        """Replace 12-digit account IDs in table names with <acct>."""
        return _ACCT_RE.sub("<acct>", name)

    def _record_plan(action: str, table: str) -> None:
        entry = json.dumps({"action": action, "table": _scrub(table)})
        with open(_plan_file, "a") as _f:
            _f.write(entry + "\n")

    def _record_write(action: str, table: str, key: dict) -> None:
        entry = json.dumps({"action": action, "table": _scrub(table), "key": key},
                           default=_json_serial)
        with open(_writes_file, "a") as _f:
            _f.write(entry + "\n")

    def _record_hold_row(table: str, row: dict) -> None:
        # Full row a HOLD delete removed, written before its restore-put (W1, W3).
        with open(_os.path.join(run_dir, "holds.jsonl"), "a") as _f:
            _f.write(_hold_line(_scrub(table), row) + "\n")

    # Validate mode selection
    if (not args.repair_residue and not args.map
            and not (args.old and args.new) and not args.derive_residue
            and not getattr(args, "rebuild_latest_only", False)):
        print("ERROR: one of --repair-residue, --derive-residue, --map, "
              "--rebuild-latest-only, "
              "or both --old and --new is required.")
        return 2
    if args.map and (args.old or args.new):
        print("ERROR: --map and --old/--new are mutually exclusive.")
        return 2

    if args.stage == "prod" and args.apply:
        print("REFUSED: this script has no prod path. "
              "Migrating a prod vehicleId needs its own reviewed plan.")
        return 2

    ddb = _ddb(args.region)

    # ── --derive-residue (read-only) ─────────────────────────────────────
    if args.derive_residue:
        if args.apply:
            print("ERROR: --derive-residue is read-only; --apply is not allowed")
            return 2
        derive_residue(ddb, args.stage, args.derive_residue)
        return 0

    # ── --rebuild-latest-only mode ────────────────────────────────────────
    if getattr(args, "rebuild_latest_only", False):
        if not args.map:
            print("ERROR: --rebuild-latest-only requires --map")
            return 2
        with open(args.map) as _mf:
            _rlo_pairs = json.load(_mf)
        _rlo_validated = _rederive_map(ddb, args.stage, _rlo_pairs, apply=False)
        if _rlo_validated is None:
            return 1
        # Act only on already-migrated (done) pairs: old row absent, new row
        # present with vehicleId == vin == new.  Un-migrated cars keep all their
        # existing rows — their alerts and events are still under the old id so
        # step 8 for the new id would find nothing, and deleting the old latest
        # row would silently zero out the Service tab.
        _rlo_done = [p for p in _rlo_validated if p.get("_done")]
        _rlo_undone = [p for p in _rlo_validated if not p.get("_done")]
        for _up in _rlo_undone:
            print(f"  SKIP {_up['old']}: not yet migrated — old vehicles row still "
                  "present; --rebuild-latest-only acts only on completed migrations")
        mode = "APPLY" if args.apply else "DRY-RUN"
        _latest_suffixes = ("storage-maintenance-alerts-latest",
                            "storage-safety-events-latest")
        _latest_specs = {s["suffix"]: s for s in KEY_REWRITE
                         if s["suffix"] in _latest_suffixes}
        for _pair in _rlo_done:
            _old_id, _new_id = _pair["old"], _pair["new"]
            print(f"\n{'=' * 72}")
            print(f"REBUILD-LATEST  {mode}  {_old_id}  ->  {_new_id}")
            # Delete any old-id latest rows still present (e.g. after Lambda decrements)
            for _sfx, _spec in _latest_specs.items():
                _tbl = ddb.Table(_table_name(args.stage, _sfx))
                _old_rows = _collect(_tbl, _spec, _old_id)
                if _old_rows:
                    if args.apply:
                        for _row in _old_rows:
                            _tbl.delete_item(Key=_key_of(_row, _spec["key_attrs"]))
                            _record_write("delete", _tbl.name,
                                          _key_of(_row, _spec["key_attrs"]))
                        print(f"    {_sfx}: deleted {len(_old_rows)} old-id row(s)")
                    else:
                        print(f"    {_sfx}: [dry-run] would delete {len(_old_rows)} "
                              f"old-id row(s)")
            # Step 8: recompute latest rows for new_id
            _rebuild_latest_rows(args.stage, args.region, _new_id, args.apply,
                                 _on_write=_record_write if args.apply else None)
        return 0

    # ── --repair-residue mode ─────────────────────────────────────────────
    if args.repair_residue:
        with open(args.repair_residue) as _rf:
            _residue = _load_residue(_rf)
        mode = "APPLY" if args.apply else "DRY-RUN"
        print(f"{'=' * 72}")
        print(f"REPAIR-RESIDUE  stage={args.stage}  mode={mode}")
        print(f"  file: {args.repair_residue}  entries: {len(_residue)}")
        print(f"{'=' * 72}")
        _skipped = repair_residue(ddb, args.stage, _residue, args.apply, region=args.region,
                                  _on_write=_record_write if args.apply else None)
        return 1 if _skipped else 0


    if args.map:
        with open(args.map) as f:
            pairs = json.load(f)

        validated = _rederive_map(ddb, args.stage, pairs, apply=args.apply)
        if validated is None:
            return 1

        if not _preflight_tables(ddb, args.stage):
            return 1

        mode = "APPLY" if args.apply else "DRY-RUN"
        total_failures: list[str] = []
        # Dry-run plan-summary: {car_id: {table: {counts}}, "refused": {car_id: reason}}
        _plan_summary: dict[str, Any] = {"refused": {}}
        ecs_client = _ecs(args.region)
        iot_client = _iot(args.region)
        pool_names = (args.cognito_pool_names or [
            f"cms-{args.stage}-ui-users",
            f"vsa-{args.stage}-meridian-fleet",
        ])
        try:
            idp_client = _idp(args.region)
            pool_ids, _pool_errors = _resolve_pool_ids_by_name(idp_client, pool_names)
        except (BotoCoreError, ClientError, ImportError) as _idp_err:
            print(f"  Cognito: IDP init/resolution failed: {_idp_err!r}")
            if args.apply:
                print("  ERROR: refusing to start --apply with Cognito unavailable "
                      "(use --cognito-pool-ids to bypass name resolution)")
                return 1
            print("  WARNING: Cognito pool updates will be skipped this dry-run")
            idp_client = None
            pool_ids = []
            _pool_errors = []
        else:
            if _pool_errors:
                for _pe in _pool_errors:
                    print(f"  Cognito: {_pe}")
                if args.apply:
                    print("  ERROR: refusing to start --apply until all Cognito pool "
                          "names resolve to exactly one pool "
                          "(use --cognito-pool-ids to bypass name resolution)")
                    return 1

        for pair in validated:
            old_id, new_id = pair["old"], pair["new"]

            print(f"\n{'=' * 72}")
            print(f"{mode}  stage={args.stage}  {old_id}  ->  {new_id}")
            print(f"{'=' * 72}")

            # Already-done car: old row gone, new row present with vin==vehicleId==new.
            # Skip copy/update/delete phases; still run step 8 to repair latest rows.
            if pair.get("_done"):
                print(f"  {old_id} already migrated — sweeping residue under {old_id}")
                done_failures: list[str] = []

                # Key-move tables (not vehicles, not skip_copy): copy+verify+delete.
                print(f"\n--- [done-car] key-rewrite residue sweep{'' if args.apply else ' (dry-run)'} ---")
                for _ds in KEY_REWRITE:
                    if _ds["suffix"] == "storage-vehicles":
                        continue
                    if _ds.get("skip_copy"):
                        continue
                    try:
                        _ds_snap: list = []
                        _, _, _dok = migrate_key_rewrite(
                            ddb, args.stage, _ds, old_id, new_id, args.apply,
                            skip_delete=True,
                            _src_out=_ds_snap,
                            _on_copy=(lambda _act, _tn, _dk: _record_write(_act, _tn, _dk))
                                     if args.apply else None,
                        )
                        if not _dok:
                            done_failures.append(_ds["suffix"])
                        elif args.apply and _ds_snap:
                            _done_newcomers: list = []
                            _delete_key_rewrite_rows(
                                ddb, args.stage, _ds, old_id,
                                items_to_delete=_ds_snap,
                                _on_delete=lambda _tn, _k: _record_write("delete", _tn, _k),
                                _on_newcomer=lambda _it: _done_newcomers.append(_it),
                                _on_hold=lambda _act, _tn, _k: _record_write(_act, _tn, _k),
                                _save_row=_record_hold_row,
                            )
                            if _done_newcomers:
                                print(f"    {_ds['suffix']}: {len(_done_newcomers)} newcomer(s) "
                                      f"held — row changed after copy")
                                done_failures.append(_ds["suffix"])
                    except (BotoCoreError, ClientError) as _de:
                        print(f"    ERROR {_ds['suffix']}: {_de}")
                        done_failures.append(_ds["suffix"])

                # Attribute-update tables.
                print(f"\n--- [done-car] attribute-update residue sweep{'' if args.apply else ' (dry-run)'} ---")
                for _das in ATTR_UPDATE:
                    try:
                        migrate_attr_update(
                            ddb, args.stage, _das, old_id, new_id, args.apply,
                            args.rewrite_narratives,
                            _on_update=(lambda _tn, _ik: _record_write("update", _tn, _ik))
                                       if args.apply else None,
                        )
                    except (BotoCoreError, ClientError) as _de:
                        print(f"    ERROR {_das['suffix']}: {_de}")
                        done_failures.append(_das["suffix"])

                # Step 8: rebuild latest rows.
                print(f"\n--- Step 8: rebuild latest rows for {new_id} ---")
                try:
                    _rebuild_latest_rows(args.stage, args.region, new_id, args.apply,
                                         _on_write=_record_write if args.apply else None)
                except (BotoCoreError, ClientError, Exception) as _s8_err:
                    print(f"    step 8 ERROR for {new_id}: {_s8_err}")
                    done_failures.append(f"step8:{new_id}")

                if done_failures:
                    total_failures.extend(done_failures)
                continue

            # Per-car preflight (ECS, connected, live-tier roster)
            # Run in both apply and dry-run modes (read-only checks).
            car_preflight = _preflight_car(ddb, args.stage, old_id, ecs_client)
            if car_preflight:
                for reason in car_preflight:
                    print(f"{'PREFLIGHT REFUSED' if args.apply else 'PREFLIGHT WARN (dry-run)'} "
                          f"{old_id}: {reason}")
                if not args.apply:
                    _plan_summary["refused"][old_id] = "; ".join(car_preflight)
                if args.apply:
                    total_failures.append(f"preflight:{old_id}")
                    continue
                # dry-run: report but continue so plan is still printed

            print(f"\n--- Phase 1: key-rewrite tables (copy pass — vehicles FIRST) ---")
            pair_failures: list[str] = []
            verified_kr: set[str] = set()   # suffixes whose copy verified
            # D4 ordering (decisions.md ~22:35Z): copy vehicles row FIRST so the
            # anchor exists before any history moves.  Deletes are deferred: all
            # non-vehicles deletes happen in Phase 3, vehicles delete in Phase 4
            # (LAST), so the anchor is never missing during the migration window.
            kr_copy_ordered = (
                [s for s in KEY_REWRITE if s["suffix"] == "storage-vehicles"]
                + [s for s in KEY_REWRITE if s["suffix"] != "storage-vehicles"]
            )
            # Phase-1 snapshot: src items collected at copy time, used in Phase 3/4
            # to delete exactly what was copied (conditioned on original values).
            kr_src: dict[str, list] = {}   # suffix -> list of source items
            for spec in kr_copy_ordered:
                _pfx = spec.get("prefix", "cms")
                _tname = _table_name(args.stage, spec["suffix"], _pfx)
                # skip_copy: step 8 will recompute this table — don't copy stale data
                if spec.get("skip_copy"):
                    print(f"    [{spec['suffix']}] skip copy — step 8 recomputes")
                    # Plan summary: record the Phase-3 delete that will still happen.
                    if not args.apply:
                        _old_rows_plan = _collect(ddb.Table(_tname), spec, old_id)
                        _plan_summary.setdefault(old_id, {})[_tname] = {
                            "copy": 0,
                            "update": 0,
                            "delete": len(_old_rows_plan),
                            "dest_identical": 0,
                            "dest_differing": 0,
                        }
                    continue
                _spec_src: list = []
                try:
                    _, _, ok = migrate_key_rewrite(
                        ddb, args.stage, spec, old_id, new_id, args.apply,
                        skip_delete=True,
                        _src_out=_spec_src,
                        _on_copy=(lambda _act, _tn, _dk: _record_write(_act, _tn, _dk))
                                 if args.apply else None,
                    )
                    if not args.apply:
                        _record_plan("copy", _tname)
                    kr_src[spec["suffix"]] = _spec_src
                    # Dry-run: check destination keys (read-only) for plan-summary.
                    if not args.apply:
                        _ni, _nd = _dryrun_dest_counts(
                            ddb.Table(_tname), _spec_src, old_id, new_id,
                            spec["key_attrs"])
                        _plan_summary.setdefault(old_id, {})[_tname] = {
                            "copy": len(_spec_src),
                            "update": 0,
                            "delete": len(_spec_src),
                            "dest_identical": _ni,
                            "dest_differing": _nd,
                        }
                    if ok:
                        verified_kr.add(spec["suffix"])
                    else:
                        pair_failures.append(spec["suffix"])
                        # If the vehicles anchor copy failed, abort Phase 1 immediately.
                        # Other tables must not be copied without a verified anchor row.
                        if spec["suffix"] == "storage-vehicles":
                            print(
                                "    STOPPED Phase 1: vehicles copy failed — "
                                "skipping remaining tables"
                            )
                            break
                except (BotoCoreError, ClientError) as e:
                    print(f"    ERROR on {spec['suffix']}: {e}")
                    pair_failures.append(spec["suffix"])
                    if spec["suffix"] == "storage-vehicles":
                        print(
                            "    STOPPED Phase 1: vehicles copy errored — "
                            "skipping remaining tables"
                        )
                        break

            print("\n--- Phase 2: in-place attribute updates ---")
            # Guard: if the vehicles copy did not verify, stop this car now.
            # All other phases depend on the anchor row being correct.
            if "storage-vehicles" not in verified_kr:
                print(
                    f"\n  STOPPED {old_id}: vehicles copy did not verify — "
                    "skipping Phase 2 and later (spec § D4 anchor requirement)"
                )
                total_failures.append(f"vehicles:{old_id}")
                continue
            for spec in ATTR_UPDATE:
                _pfx = spec.get("prefix", "cms")
                _tname = _table_name(args.stage, spec["suffix"], _pfx)
                try:
                    _n_au = migrate_attr_update(
                        ddb, args.stage, spec, old_id, new_id,
                        args.apply, args.rewrite_narratives,
                        _on_update=(lambda _tn, _ik: _record_write("update", _tn, _ik))
                                   if args.apply else None)
                    if not args.apply:
                        _record_plan("update", _tname)
                        _plan_summary.setdefault(old_id, {})[_tname] = {
                            "copy": 0,
                            "update": _n_au,
                            "delete": 0,
                            "dest_identical": 0,
                            "dest_differing": 0,
                        }
                except (BotoCoreError, ClientError) as e:
                    print(f"    ERROR on {spec['suffix']}: {e}")
                    pair_failures.append(spec["suffix"])

            # D4 step 5: IoT thing attribute and Cognito pool updates
            # (thing name = VIN = new_id; pools resolved by name at batch start)
            print(f"\n--- D4 step 5: IoT and Cognito updates ---")
            _thing_name = new_id   # spec § D2: thing names are VIN-keyed
            try:
                _thing = iot_client.describe_thing(thingName=_thing_name)
                _vid_attr = _thing.get("attributes", {}).get("vehicleId")
                if _vid_attr == old_id:
                    migrate_iot(iot_client, _thing_name, old_id, new_id, args.apply)
                    if args.apply:
                        _record_write("iot-update", _thing_name,
                                      {"thingName": _thing_name})
                else:
                    print(
                        f"  IoT: thing {_thing_name} vehicleId={_vid_attr!r} "
                        f"!= {old_id!r} — skipping (not this car's thing)"
                    )
            except iot_client.exceptions.ResourceNotFoundException:
                print(f"  IoT: thing {_thing_name} not found — skipping")
            except (BotoCoreError, ClientError) as e:
                print(f"  ERROR IoT {_thing_name}: {e}")
                pair_failures.append("iot")

            try:
                if idp_client is not None and pool_ids:
                    migrate_cognito_pools(
                        args.region, pool_ids, old_id, new_id, args.apply,
                        idp_client=idp_client,
                        _on_update=(lambda _pid, _un: _record_write(
                            "cognito-update", f"pool/{_pid}",
                            {"poolId": _pid, "username": _un}))
                                   if args.apply else None,
                    )
                elif idp_client is None:
                    print("  Cognito: skipped (IDP client not available)")
                else:
                    print("  Cognito: no pools resolved — skipping")
            except (BotoCoreError, ClientError) as e:
                print(f"  ERROR Cognito: {e}")
                pair_failures.append("cognito")

            # Phase 3: delete old rows for non-vehicles key-rewrite tables
            #          (only those whose copy verified; skipped in dry-run)
            print(f"\n--- Phase 3: key-rewrite deletes (non-vehicles, verified only) ---")
            if args.apply:
                for spec in KEY_REWRITE:
                    if spec["suffix"] == "storage-vehicles":
                        continue
                    # delete_always: skip_copy entries still need their old row deleted,
                    # but only when Phase 2 succeeded — if alerts or -counted failed,
                    # step 8 won't be able to reconstruct the summary row correctly.
                    if spec["suffix"] in verified_kr or (spec.get("delete_always") and not pair_failures):
                        _pfx3 = spec.get("prefix", "cms")
                        _tname3 = _table_name(args.stage, spec["suffix"], _pfx3)
                        _newcomers: list = []
                        try:
                            _delete_key_rewrite_rows(
                                ddb, args.stage, spec, old_id,
                                items_to_delete=kr_src.get(spec["suffix"]),
                                _on_delete=lambda _tn, _k: _record_write(
                                    "delete", _tn, _k),
                                _on_newcomer=lambda _it: _newcomers.append(_it),
                                _on_hold=lambda _act, _tn, _k: _record_write(_act, _tn, _k),
                                _save_row=_record_hold_row,
                            )
                            if _newcomers:
                                print(f"    {spec['suffix']}: {len(_newcomers)} "
                                      f"newcomer(s) kept under the old id (changed after Phase 1)")
                                pair_failures.append(spec["suffix"])
                        except (BotoCoreError, ClientError) as e:
                            print(f"    ERROR deleting {spec['suffix']}: {e}")
                            pair_failures.append(spec["suffix"])
            else:
                print("    [dry-run] deletes deferred to Phase 4")

            # Post-Phase 3 residue scan (W3): any row still under the old id
            # in each key-move or attribute-update table.  A row the conditioned
            # delete already held may be counted again; that's fine — it holds.
            if args.apply:
                for _spec3r in KEY_REWRITE + ATTR_UPDATE:
                    if _spec3r["suffix"] == "storage-vehicles":
                        continue
                    if _spec3r.get("skip_copy"):
                        continue
                    _pfx3r = _spec3r.get("prefix", "cms")
                    _tname3r = _table_name(args.stage, _spec3r["suffix"], _pfx3r)
                    _leftover3 = list(_collect(ddb.Table(_tname3r), _spec3r, old_id))
                    # Also scan plain nested_attrs (secondary vehicleId-style attrs,
                    # e.g. drivers.unassignedFromVehicleId) which _collect doesn't cover.
                    _plain_na3r = [na for na in _spec3r.get("nested_attrs", [])
                                   if "[" not in na]
                    for _na3r in _plain_na3r:
                        _na_hits = list(_paginate(
                            ddb.Table(_tname3r).scan,
                            FilterExpression=Attr(_na3r).eq(old_id),
                        ))
                        _leftover3.extend(_na_hits)
                    if _leftover3:
                        print(
                            f"\n    POST-PHASE-3 RESIDUE {_spec3r['suffix']}: "
                            f"{len(_leftover3)} row(s) under {old_id} "
                            f"— re-run will copy/update them"
                        )
                        for _rn3 in _leftover3:
                            print(f"      {_key_of(_rn3, _spec3r['key_attrs'])}")
                        pair_failures.append(f"residue:{_spec3r['suffix']}")

            # Phase 4: delete vehicles old row LAST (only when all copies verified)
            _vehicles_spec = next(
                s for s in KEY_REWRITE if s["suffix"] == "storage-vehicles"
            )
            if args.apply:
                if not pair_failures:
                    print(f"\n--- Phase 4: delete old vehicles row (LAST) ---")
                    _newcomers4: list = []
                    try:
                        _delete_key_rewrite_rows(
                            ddb, args.stage, _vehicles_spec, old_id,
                            items_to_delete=kr_src.get("storage-vehicles"),
                            _on_delete=lambda _tn, _k: _record_write(
                                "delete", _tn, _k),
                            _on_newcomer=lambda _it: _newcomers4.append(_it),
                            _on_hold=lambda _act, _tn, _k: _record_write(_act, _tn, _k),
                            _save_row=_record_hold_row,
                        )
                        if _newcomers4:
                            print(f"    vehicles: {len(_newcomers4)} newcomer(s) "
                                  f"skipped — old vehicles row kept")
                            pair_failures.append("storage-vehicles")
                    except (BotoCoreError, ClientError) as e:
                        print(f"    ERROR deleting vehicles old row: {e}")
                        pair_failures.append("storage-vehicles")
                else:
                    print(
                        f"\n--- Phase 4: SKIPPED — copy failures prevent "
                        f"deleting old vehicles row: "
                        f"{', '.join(sorted(set(pair_failures)))} ---"
                    )
            else:
                print(f"\n--- Phase 4: [dry-run] would delete old vehicles row last ---")

            # Step 8: rebuild latest rows for new_id (spec § D4)
            print(f"\n--- Step 8: rebuild latest rows for {new_id} ---")
            try:
                _rebuild_latest_rows(args.stage, args.region, new_id, args.apply,
                                     _on_write=_record_write if args.apply else None)
            except (BotoCoreError, ClientError, Exception) as _s8_err:
                print(f"    step 8 ERROR: {_s8_err}")
                pair_failures.append("step8")

            total_failures.extend(pair_failures)

        print(f"\n{'=' * 72}")
        if total_failures:
            print(f"COMPLETED WITH FAILURES: {', '.join(sorted(set(total_failures)))}")
            print("Re-run to finish (the script is idempotent).")
        if args.apply:
            if not total_failures:
                print("Batch migration complete. Run --verify-only (per pair) to confirm.")
        else:
            import os as _ps_os
            _ps_path = _ps_os.path.join(run_dir, "plan-summary.json")
            with open(_ps_path, "w") as _ps_f:
                json.dump(_plan_summary, _ps_f, default=_json_serial)
            print(f"Dry-run plan summary written to {_ps_path}")
            if not total_failures:
                print("Dry-run complete. Re-run with --apply to execute.")
        print(f"{'=' * 72}")
        return 1 if total_failures else 0

    # ── --old/--new single-pair mode ────────────────────────────────────────
    if args.old == args.new:
        print("REFUSED: --old and --new are identical.")
        return 2

    if args.apply:
        print(
            "REFUSED: --old/--new --apply is no longer supported. "
            "Use --map with a cohort file instead "
            "(see the --map / BATCH DRY-RUN usage in the module docstring)."
        )
        return 2

    ddb = _ddb(args.region)

    if args.verify_only:
        return 0 if verify(ddb, args.stage, args.region, args.old, args.new) else 1

    vehicles = ddb.Table(_table_name(args.stage, "storage-vehicles"))
    if vehicles.get_item(Key={"vehicleId": args.new}).get("Item"):
        print(f"REFUSED: {args.new} already exists in "
              f"{_table_name(args.stage, 'storage-vehicles')}. "
              "Migrating onto it would merge two vehicles.")
        return 2
    if not vehicles.get_item(Key={"vehicleId": args.old}).get("Item"):
        print(f"REFUSED: {args.old} not found in "
              f"{_table_name(args.stage, 'storage-vehicles')}.")
        return 2

    mode = "APPLY" if args.apply else "DRY-RUN"
    print(f"{'=' * 72}")
    print(f"{mode}  stage={args.stage}  region={args.region}")
    print(f"  {args.old}  ->  {args.new}")
    print(f"  narratives: {'REWRITE' if args.rewrite_narratives else 'left as-is'}")
    print(f"{'=' * 72}")

    print("\n--- Phase 1: key-rewrite tables (copy -> verify -> delete) ---")
    failures = []
    for spec in KEY_REWRITE:
        try:
            _, _, ok = migrate_key_rewrite(
                ddb, args.stage, spec, args.old, args.new, args.apply)
            if not ok:
                failures.append(spec["suffix"])
        except (BotoCoreError, ClientError) as e:
            print(f"    ERROR on {spec['suffix']}: {e}")
            failures.append(spec["suffix"])

    print("\n--- Phase 2: in-place attribute updates ---")
    for spec in ATTR_UPDATE:
        try:
            migrate_attr_update(ddb, args.stage, spec, args.old, args.new,
                                args.apply, args.rewrite_narratives)
        except (BotoCoreError, ClientError) as e:
            print(f"    ERROR on {spec['suffix']}: {e}")
            failures.append(spec["suffix"])

    print("\n--- Phase 3: Cognito ---")
    if not args.apply:
        print("    [dry-run] would update Cognito pools — use --map --apply for Cognito updates")
    else:
        try:
            migrate_cognito(args.stage, args.region, args.old, args.new, args.apply)
        except (BotoCoreError, ClientError, ImportError) as e:
            print(f"    ERROR on Cognito: {e}")
            failures.append("cognito")

    print(f"\n{'=' * 72}")
    if failures:
        print(f"COMPLETED WITH FAILURES: {', '.join(sorted(set(failures)))}")
        print("Re-run to finish (the script is idempotent).")
        return 1
    if args.apply:
        print("Migration complete. Now run --verify-only to confirm.")
    else:
        print("Dry-run complete. Re-run with --apply to execute.")
    print(f"{'=' * 72}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
