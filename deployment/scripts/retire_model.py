#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Retire a model manifest and move its cars to a replacement.

Spec: .kiro/specs/2026-12-07-retire-cms-fleet-model § D11.

Usage summary (CLI help below for the full form)::

    # Report (read-only, no writes):
    retire_model.py --model CMS-FLEET-MODEL --check [--out-dir DIR]

    # Phase dry run (read-only through readonly_guard):
    retire_model.py --model CMS-FLEET-MODEL --phase P1 --map vin-to-model.json --out-dir DIR

    # Phase apply (writes conditional updates and before-image JSON):
    retire_model.py --model CMS-FLEET-MODEL --phase P1 --map vin-to-model.json --out-dir DIR --apply

    # Phase undo (restores an earlier before-image exactly):
    retire_model.py --undo DIR/<phase>-before-<utc>.json --apply

Phases
------
P1  Cars: for each car naming ``--model``, update
    ``modelManifestName``/``modelManifestVersion``/``decoderManifestRef`` and
    optionally the display ``model`` and ``name`` fields, through the move
    guard. Also fixes other cars whose copied ``decoderManifestRef`` names a
    retired base (so there is one stale-ref fix per run, not one per model).
P2  Campaign rows (T3.2).
P3  Event catalog rows (T3.2).
P4  Model status ACTIVE → RETIRED (T3.2).
P5  Decoder-manifest records → RETIRED (T3.2).
P6  Pointer delete (T3.2).

--check
-------
Dry-run report over the six D11 lists (list 6 reads status table + processor
check-in log via FilterLogEvents). Exits 0 only when every list is empty;
exits 2 otherwise. The OEM1 predicate (``dataSource != 'vehicle-telemetry'``,
spec D2) filters cars with no model: onboard-no-model is an error, others are
information only.

Parameters
~~~~~~~~~~
``--accepted-vins FILE`` reads one VIN per line (comments after ``#``); those
VINs are printed as accepted and not counted against list 6.

Safety
------
- Every write is a conditional ``UpdateItem`` whose condition pins the
  before-image of each attribute the write changes. No batch deletes.
- Every phase writes a JSON before-image first and refuses to start if it
  can't (D11).
- Dry run (no ``--apply``) installs the process-wide read-only guard
  (``readonly_guard.install_process_guard``) before any client is built, so
  a bug in a phase cannot mutate anything.
- ``--apply`` installs the process-wide allowlist guard
  (``readonly_guard.install_allowlist_guard``) before any client is built,
  admitting ONLY the three write operations the phases + undo issue
  (UpdateItem, DeleteItem, PutItem) and refusing every other mutation.
  The session-level event guard is NOT installed in ``--apply`` — adding
  it on the same session the phases' write clients live on would refuse
  the very writes the allowlist admits, and would be strictly weaker than
  the process-wide wrapper anyway (which covers clients the script didn't
  build, too).
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import pathlib
import re
import sys
from typing import Iterable, Optional

_SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_SCRIPT_DIR, "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)


# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# One UTC stamp per run (shared across before-image, reports, undo pointer).
_UTC_STAMP: Optional[str] = None


def _utc_stamp() -> str:
    global _UTC_STAMP
    if _UTC_STAMP is None:
        _UTC_STAMP = datetime.datetime.now(datetime.timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    return _UTC_STAMP


class RetireError(Exception):
    """Raised by phases to refuse the step; caught in main for exit 2."""


# ---------------------------------------------------------------------------
# AWS clients
# ---------------------------------------------------------------------------


def _build_clients(stage: str, region: str):
    """Build boto3 clients used by every phase. Returns a dict for easy mocking.

    This function installs NO readonly_guard. The process-wide guard is installed
    in ``main()`` before this function is called — either
    ``install_process_guard`` (dry run) or ``install_allowlist_guard`` (--apply).
    Those guards wrap ``botocore.client.BaseClient._make_api_call`` at the class
    level, so every client built here (and anywhere else in the process)
    inherits the guard. Installing ``install(session)`` here was the Group 4
    cycle-1 C1 defect: ``install``'s ``_handler`` refuses every non-read on
    every client of this session, which includes the phases' writing clients
    — so ``--apply`` could never issue a single UpdateItem/DeleteItem/PutItem.
    """
    import boto3  # noqa: PLC0415

    session = boto3.Session(region_name=region)
    ddb = session.resource("dynamodb", region_name=region)
    logs = session.client("logs", region_name=region)

    return {
        "session": session,
        "ddb": ddb,
        "logs": logs,
        "vehicles": ddb.Table(f"cms-{stage}-storage-vehicles"),
        "model_manifest": ddb.Table(f"cms-{stage}-model-manifest"),
        "decoder_manifest": ddb.Table(f"cms-{stage}-decoder-manifest"),
        "campaigns": ddb.Table(f"cms-{stage}-campaigns"),
        "event_catalog": ddb.Table(f"cms-{stage}-event-catalog"),
        "campaign_status": ddb.Table(f"cms-{stage}-vehicle-campaign-status"),
        "signal_catalog": ddb.Table(f"cms-{stage}-signal-catalog"),
    }


# Allowlist for --apply mode: the three write operations the phases + undo
# issue. UpdateItem for P1-P5 and their undos; DeleteItem for P6; PutItem for
# P6's undo (restores the pointer item from the before-image). Pinned here so
# the mutation "allowlist = frozenset()" caught at the per-phase --apply tests.
_APPLY_WRITE_ALLOWLIST = frozenset({"UpdateItem", "DeleteItem", "PutItem"})


# ---------------------------------------------------------------------------
# Map file for P1
# ---------------------------------------------------------------------------


def load_map(path: str) -> dict:
    """Parse the ``--map`` JSON file. Entry shape::

        {
          "<vin>": {
            "modelManifestName": "MERIDIAN-MISTRAL",
            "model": "Mistral",            # optional display-name update
            "name":  "Meridian Mistral #001"  # optional display-name update
          }
        }

    Returns a dict; validates minimum shape (every entry must have
    ``modelManifestName``) and raises ``ValueError`` on malformed input.
    """
    with open(path, "r", encoding="utf-8") as fh:
        data = json.load(fh)
    if not isinstance(data, dict):
        raise ValueError(f"map file {path!r}: expected object at top level, got {type(data).__name__}")
    out: dict = {}
    for vin, entry in data.items():
        if not isinstance(vin, str) or not vin:
            raise ValueError(f"map file {path!r}: empty or non-string vin {vin!r}")
        if not isinstance(entry, dict):
            raise ValueError(f"map file {path!r}: vin {vin!r}: entry must be object, got {type(entry).__name__}")
        target = entry.get("modelManifestName")
        if not isinstance(target, str) or not target:
            raise ValueError(f"map file {path!r}: vin {vin!r}: modelManifestName missing or empty")
        # Optional fields
        clean: dict = {"modelManifestName": target}
        for k in ("model", "name"):
            if k in entry:
                v = entry[k]
                if not isinstance(v, str) or not v:
                    raise ValueError(f"map file {path!r}: vin {vin!r}: {k} must be a non-empty string")
                clean[k] = v
        out[vin] = clean
    return out


def load_accepted_vins(path: Optional[str]) -> set:
    """Read ``--accepted-vins`` file. Each line is one VIN; ``#`` starts a comment."""
    if not path:
        return set()
    vins: set = set()
    with open(path, "r", encoding="utf-8") as fh:
        for raw in fh:
            line = raw.split("#", 1)[0].strip()
            if line:
                vins.add(line)
    return vins


# ``load_skip_vins`` has the same file format as ``load_accepted_vins`` but
# different semantics: accepted-vins silences --check list 6, skip-vins
# refuses writes in P1. Keep the aliases distinct so a future reader cannot
# conflate the two.
load_skip_vins = load_accepted_vins


# ---------------------------------------------------------------------------
# Scans
# ---------------------------------------------------------------------------


def _paginate_scan(table, **kwargs) -> list:
    """Paginated Scan returning Items. Pure pagination — no filter composed here."""
    items: list = []
    kw = dict(kwargs)
    while True:
        resp = table.scan(**kw)
        items.extend(resp.get("Items", []))
        if not resp.get("LastEvaluatedKey"):
            return items
        kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def _paginate_query(table, **kwargs) -> list:
    """Paginated Query returning Items."""
    items: list = []
    kw = dict(kwargs)
    while True:
        resp = table.query(**kw)
        items.extend(resp.get("Items", []))
        if not resp.get("LastEvaluatedKey"):
            return items
        kw["ExclusiveStartKey"] = resp["LastEvaluatedKey"]


def scan_all_models(model_table) -> list:
    return _paginate_scan(model_table)


def scan_all_vehicles(vehicles_table) -> list:
    return _paginate_scan(vehicles_table)


def scan_all_campaigns(campaigns_table) -> list:
    return _paginate_scan(campaigns_table)


def scan_all_events(event_catalog_table) -> list:
    return _paginate_scan(event_catalog_table)


# The status table's check-in time (epoch ms), written by VehicleCampaignStatusSink.writeCarStatus; no writer sets
# ``updatedAt`` (review g10 C2). Pinned by test_status_checkin_attr_matches_the_sink.
STATUS_CHECKIN_ATTR = "lastCheckinAt"


def scan_recent_sync_status(campaign_status_table, since_ms: int) -> list:
    """Items in the last 24 h that carry ``manifestFallback``. The status table is
    not indexed by timestamp; use a filtered Scan over it.
    """
    return _paginate_scan(
        campaign_status_table,
        FilterExpression="attribute_exists(manifestFallback) AND #ut >= :s",
        ExpressionAttributeNames={"#ut": STATUS_CHECKIN_ATTR},
        ExpressionAttributeValues={":s": since_ms},
    )


# ---------------------------------------------------------------------------
# D11 list 6: FilterLogEvents on the processor's check-in log.
# ---------------------------------------------------------------------------

# "Vehicle checkin: <thing-name>" — thing name may carry a "-<10+ digits>" suffix
# that the processor strips (CampaignSyncProcessor.java:669). Strip the same
# suffix here. Pattern: trailing "-<10+ digits>" at end of string.
_CHECKIN_PATTERN = re.compile(r"Vehicle checkin:\s*([A-Za-z0-9_\-]+)")
_THING_SUFFIX = re.compile(r"-\d{10,}$")


def _thing_to_vin(raw: str) -> str:
    """Convert "Vehicle checkin: <thing>" output to a plain VIN (strip the suffix)."""
    m = _CHECKIN_PATTERN.search(raw)
    if not m:
        return ""
    return _THING_SUFFIX.sub("", m.group(1))


def scan_checkin_log_vins(logs_client, log_group: str, since_ms: int) -> set:
    """VINs seen in "Vehicle checkin: " lines of the last 24 h.

    Paginates ``FilterLogEvents`` with ``nextToken`` (admitted exactly by
    ``readonly_guard``). Returns a set of VINs.
    """
    vins: set = set()
    token: Optional[str] = None
    while True:
        kw = dict(
            logGroupName=log_group,
            filterPattern='"Vehicle checkin:"',
            startTime=since_ms,
        )
        if token:
            kw["nextToken"] = token
        resp = logs_client.filter_log_events(**kw)
        for ev in resp.get("events", []):
            msg = ev.get("message", "")
            vin = _thing_to_vin(msg)
            if vin:
                vins.add(vin)
        token = resp.get("nextToken")
        if not token:
            return vins


# ---------------------------------------------------------------------------
# D11 --check: six lists (+ OEM1 information-only predicate)
# ---------------------------------------------------------------------------


def _active_models_by_name(model_rows: list) -> dict:
    """Return {model_name: highest-version-ACTIVE row}. Non-ACTIVE rows not included."""
    from _lib.model_check import _version_key, highest_active  # noqa: PLC0415

    by_name: dict = {}
    for row in model_rows:
        sk = row.get("sk", "")
        if not isinstance(sk, str) or not sk.startswith("MODEL#"):
            continue
        by_name.setdefault(sk[len("MODEL#"):], []).append(row)
    active: dict = {}
    for name, rows in by_name.items():
        best = highest_active(rows)
        if best is not None:
            active[name] = best
    return active


def _resolve_sync_id_for_vehicle(
    v_item: dict,
    active_models_by_name: dict,
    pointers_by_ref: dict,
) -> tuple[Optional[str], Optional[str]]:
    """Mirror of the campaign_validation chain (D3 § B). Returns (sync_id, reason).

    reason is None on success, else one of D3's four strings.
    """
    model = v_item.get("modelManifestName")
    if not model:
        return None, "no model"
    active = active_models_by_name.get(model)
    if active is None:
        return None, f"unknown model {model}"
    ref = active.get("decoderManifestRef")
    if not ref:
        return None, "model has no decoderManifestRef"
    item = pointers_by_ref.get(ref)
    if item is None:
        return None, f"{ref} not published"
    sync_id = item.get("syncId")
    if not sync_id:
        return None, f"{ref} not published"
    return sync_id, None


# Primary keys of the tables P2 and P3 write (live DescribeTable, staging 2026-12-12; the campaigns table has no sort
# key, the event catalog's partition key is ``event_id``). T10.2 found P2/P3 addressing ``pk``/``sk`` on both: every
# UpdateItem failed ValidationException and the undo paths skipped every row. Pinned by
# test_p2_p3_key_attrs_match_the_stack.
CAMPAIGNS_KEY_ATTRS = ("campaignId",)
EVENT_CATALOG_KEY_ATTRS = ("event_id",)


def _row_key(row: dict, attrs: tuple) -> dict:
    """The row's primary key; raises RetireError when an attribute is missing (never writes a partial key)."""
    key = {a: row.get(a) for a in attrs}
    missing = [a for a, v in key.items() if v is None]
    if missing:
        raise RetireError(f"row lacks key attribute(s) {missing}: {sorted(row)[:8]}")
    return key


def decoder_meta_key(ref: str) -> dict:
    """Key of a decoder manifest's metadata record (``data_processing_api.py`` reads and writes
    ``pk = DECODER#<ref>#1, sk = DECODER#<ref>``). ``sk = MANIFEST`` is the per-sync-ID snapshot, keyed by sync ID;
    T10.2 found P5 reading that key by ref, getting nothing, and reporting the phase done with 0 writes."""
    return {"pk": f"DECODER#{ref}#1", "sk": f"DECODER#{ref}"}


def checkin_log_group(stage: str) -> str:
    """Log group of the campaign-sync Flink app (``fwe_telemetry_stack.py`` ``log_group_name``)."""
    return f"/aws/kinesis-analytics/cms-{stage}-flink-campaign-sync-processor"


def check_report(clients: dict, model_being_retired: str, accepted_vins: set) -> dict:
    """Build the six D11 check lists. Returns a dict with per-list entries and
    the exit code (0 when every list is empty, 2 otherwise).
    """
    report: dict = {
        "model_being_retired": model_being_retired,
        "timestamp_utc": _utc_stamp(),
        "accepted_vins": sorted(accepted_vins),
        "list1_cars_unknown_or_inactive_model": [],
        "list1b_onboard_no_model": [],
        "list1_info_only_no_model_oem1": [],
        "list2_active_models_without_pointer": [],
        "list3_retired_model_still_active_or_draft": [],
        "list4_campaign_rows_with_manifest_id": {"RUNNING": [], "other": []},
        "list5_event_rows_with_applicable_models": [],
        "list6_recent_fallback_vins": [],
    }

    # Load model manifests and decoder pointers
    model_rows = scan_all_models(clients["model_manifest"])
    active_by_name = _active_models_by_name(model_rows)
    # Decoder pointers — scan every CURRENT_BUILD item.
    pointers_by_ref: dict = {}
    dm_items = _paginate_scan(
        clients["decoder_manifest"],
        FilterExpression="sk = :cb",
        ExpressionAttributeValues={":cb": "CURRENT_BUILD"},
    )
    for item in dm_items:
        pk = item.get("pk", "")
        # DECODER#<ref>#1 → ref
        if pk.startswith("DECODER#") and pk.endswith("#1"):
            ref = pk[len("DECODER#"):-2]
            # Item is only a usable pointer if syncId and s3Key look sane
            sync_id = item.get("syncId")
            s3_key = item.get("s3Key")
            if (
                isinstance(sync_id, str)
                and "@" in sync_id
                and sync_id.rsplit("@", 1)[0] == ref
                and isinstance(s3_key, str)
                and s3_key
            ):
                pointers_by_ref[ref] = item

    # List 2: ACTIVE models whose ref has no published pointer.
    for name, row in active_by_name.items():
        ref = row.get("decoderManifestRef")
        if not ref or ref not in pointers_by_ref:
            report["list2_active_models_without_pointer"].append(
                {"model": name, "decoderManifestRef": ref or None}
            )

    # List 3: any ACTIVE or DRAFT row of the retired model.
    for row in model_rows:
        sk = row.get("sk", "")
        if sk != f"MODEL#{model_being_retired}":
            continue
        status = row.get("status")
        if status in ("ACTIVE", "DRAFT"):
            report["list3_retired_model_still_active_or_draft"].append(
                {
                    "model": model_being_retired,
                    "version": str(row.get("modelManifestVersion")),
                    "status": status,
                }
            )

    # Load vehicles; list 1 + list 1b + list 1 info-only.
    v_rows = scan_all_vehicles(clients["vehicles"])
    for v in v_rows:
        vin = v.get("vehicleId") or v.get("vin")
        if not vin:
            continue
        if vin in accepted_vins:
            continue
        model = v.get("modelManifestName")
        data_source = v.get("dataSource")
        onboard = data_source == "vehicle-telemetry"
        if not model:
            # D2: OEM1 partner cars are information only.
            entry = {"vin": vin, "dataSource": data_source}
            if onboard:
                report["list1b_onboard_no_model"].append(entry)
            else:
                report["list1_info_only_no_model_oem1"].append(entry)
            continue
        # Unknown or non-ACTIVE
        if model not in active_by_name:
            # Does the model exist at all (any version)?
            has_any = any(
                r.get("sk") == f"MODEL#{model}" for r in model_rows
            )
            why = "non_active" if has_any else "unknown_model"
            report["list1_cars_unknown_or_inactive_model"].append(
                {"vin": vin, "modelManifestName": model, "why": why}
            )

    # List 4: campaign rows with non-blank ``decoderManifestId``.
    camp_rows = scan_all_campaigns(clients["campaigns"])
    for row in camp_rows:
        dmid = row.get("decoderManifestId")
        if not isinstance(dmid, str) or not dmid.strip():
            continue
        # Field name varies: the campaigns table in staging uses ``status`` (data
        # seeded through the 2c refactor); earlier rows used ``state``. Either carries
        # "RUNNING"/"SUSPENDED".
        row_state = row.get("state") or row.get("status")
        entry = {
            "campaignId": row.get("campaignId"),
            "decoderManifestId": dmid,
            "state": row_state,
        }
        if row_state == "RUNNING":
            report["list4_campaign_rows_with_manifest_id"]["RUNNING"].append(entry)
        else:
            report["list4_campaign_rows_with_manifest_id"]["other"].append(entry)

    # List 5: event rows with ``applicableModels``.
    ev_rows = scan_all_events(clients["event_catalog"])
    for row in ev_rows:
        if "applicableModels" in row:
            # Prefer the natural key: event_id if present, else pk/sk.
            report["list5_event_rows_with_applicable_models"].append(
                {"event_id": row.get("event_id")}
            )

    # List 6: recent fallback VINs. Two sources:
    #   (a) campaign-sync status items updated in the last 24 h with manifestFallback
    #   (b) processor check-in log lines of the last 24 h, resolved through D3
    since_ms = int((datetime.datetime.now(datetime.timezone.utc).timestamp() - 24 * 3600) * 1000)
    fallback_vins: dict = {}  # vin → source list

    try:
        status_items = scan_recent_sync_status(clients["campaign_status"], since_ms)
    except Exception as exc:  # noqa: BLE001
        status_items = []
        report["list6_status_scan_error"] = str(exc)
    for it in status_items:
        vin = it.get("vehicleId") or it.get("vin") or it.get("pk")
        if vin and vin not in accepted_vins:
            fallback_vins.setdefault(vin, []).append("status")

    # Processor check-in log: the group fwe_telemetry_stack.py creates for the campaign-sync app
    # (pinned by test_checkin_log_group_matches_the_stack).
    log_group_candidates = [checkin_log_group(clients.get('_stage', 'staging'))]
    checkin_vins: set = set()
    list6_lookup_errors: list = []  # W2: record per-candidate errors, do NOT silently swallow
    for lg in log_group_candidates:
        try:
            got = scan_checkin_log_vins(clients["logs"], lg, since_ms)
        except Exception as exc:  # noqa: BLE001  # log group may not exist, or misnamed
            # W2: silently skipping meant the dry-run report's "0 recent
            # fallback VINs" could not distinguish "we looked and nothing was
            # there" from "we didn't look because the group name was wrong".
            # Record the error; fail-closed in the exit code below.
            list6_lookup_errors.append({"log_group": lg, "error": f"{type(exc).__name__}: {exc}"})
            continue
        checkin_vins |= got
    # A fail-closed report: if every candidate log group raised, the list is
    # untrusted. The exit code below treats this as non-empty.
    if list6_lookup_errors:
        report["list6_lookup_errors"] = list6_lookup_errors
    for vin in checkin_vins:
        if vin in accepted_vins:
            continue
        # Resolve through D3: a hit is a VIN whose resolution gives a non-None
        # ``fallbackReason`` or no base. In this check we approximate: a VIN
        # that resolves to a syncId whose base is the retired model is a hit.
        # The live-tier resolution (campaign_validation) is the authoritative
        # check; for staging it reduces to: look the car up and see if it
        # resolves to a sync_id; if it resolves to None or to the retired base,
        # it's a hit.
        v_item = next((r for r in v_rows if (r.get("vehicleId") or r.get("vin")) == vin), None)
        if v_item is None:
            fallback_vins.setdefault(vin, []).append("checkin_no_row")
            continue
        sync_id, reason = _resolve_sync_id_for_vehicle(v_item, active_by_name, pointers_by_ref)
        if sync_id is None:
            fallback_vins.setdefault(vin, []).append(f"checkin_{reason}")
            continue
        # Resolved: compare base against the model being retired's ref
        retired_rows = [r for r in model_rows if r.get("sk") == f"MODEL#{model_being_retired}"]
        retired_ref = retired_rows[0].get("decoderManifestRef") if retired_rows else None
        if retired_ref and sync_id.rsplit("@", 1)[0] == retired_ref:
            fallback_vins.setdefault(vin, []).append("checkin_resolves_to_retired_ref")

    for vin, sources in sorted(fallback_vins.items()):
        report["list6_recent_fallback_vins"].append({"vin": vin, "sources": sources})

    non_empty = (
        report["list1_cars_unknown_or_inactive_model"]
        or report["list1b_onboard_no_model"]
        or report["list2_active_models_without_pointer"]
        or report["list3_retired_model_still_active_or_draft"]
        or report["list4_campaign_rows_with_manifest_id"]["RUNNING"]
        or report["list4_campaign_rows_with_manifest_id"]["other"]
        or report["list5_event_rows_with_applicable_models"]
        or report["list6_recent_fallback_vins"]
        # W2: a log-group lookup error is treated as non-empty — we cannot
        # certify list 6 as clean if we couldn't read every candidate.
        or report.get("list6_lookup_errors")
        # Same for the status-table scan: a failure leaves the list
        # incomplete; a failure must not be dismissed as "empty".
        or report.get("list6_status_scan_error")
    )
    # Info-only lists do NOT affect the exit code.
    report["exit_code"] = 2 if non_empty else 0
    return report


# ---------------------------------------------------------------------------
# P1 — move cars (D11)
# ---------------------------------------------------------------------------


def _powertrain_for_model_from_yaml(yaml_cfg: dict, model_name: str) -> Optional[str]:
    """Return the yaml's ``powertrain`` for a model, or None when absent."""
    spec = yaml_cfg.get("models", {}).get(model_name, {})
    return spec.get("powertrain") if isinstance(spec, dict) else None


def _powertrain_for_row(row: dict) -> Optional[str]:
    """Return a model row's ``powertrain``, or None (the ``CMS-FLEET-MODEL`` row has none)."""
    pt = row.get("powertrain")
    return pt if isinstance(pt, str) and pt else None


def _signal_groups_from_catalog(clients: dict) -> dict:
    """Load the catalog read-only and return {int(signal_id): signal_group} from primary rows only.

    Alias rows (``alias_of_signal_id`` set) carry other groups for the same ID (276: primary ``ev_charging``, aliases
    ``core_telemetry`` and ``ev_specific``); taking every row made the group depend on scan order (review p358 c1 W1).
    The publish path's ``signal_groups()`` reads primary rows the same way."""
    items = _paginate_scan(clients["signal_catalog"])
    out: dict = {}
    for it in items:
        if "signal_id" in it and "signal_group" in it and not it.get("alias_of_signal_id"):
            try:
                out[int(it["signal_id"])] = it["signal_group"]
            except (TypeError, ValueError):
                continue
    return out


def _primary_ids_from_catalog(clients: dict) -> "set | None":
    """IDs with a primary (non-alias) catalog row, read-only; None when the scan fails or is empty (no D10 merge).

    Same rule as ``fwe_manifest_move_guard_clients.primary_signal_ids`` and ``_load_primary_ids``: an empty read is
    "unavailable", never "no primary rows" (an empty set would merge every retired ID)."""
    try:
        items = _paginate_scan(clients["signal_catalog"])
    except Exception:  # noqa: BLE001  fail closed: no merge
        return None
    ids: set = set()
    for it in items:
        if "signal_id" in it and not it.get("alias_of_signal_id"):
            try:
                ids.add(int(it["signal_id"]))
            except (TypeError, ValueError):
                continue
    return ids or None


def _car_current_signal_ids(v_item: dict, active_by_name: dict, pointers_by_ref: dict, clients: dict) -> set:
    """Return the set of signal IDs the car's current manifest decodes.

    Looks up the MANIFEST item via the resolved sync_id; returns an empty set
    when no base resolves (mirrors D3's SKIP; fail-closed in the guard's
    ``evaluate`` so the car then can't be moved without the user).
    """
    sync_id, _ = _resolve_sync_id_for_vehicle(v_item, active_by_name, pointers_by_ref)
    if sync_id is None:
        return set()
    item = clients["decoder_manifest"].get_item(
        Key={"pk": f"DECODER#{sync_id}#1", "sk": "MANIFEST"}
    ).get("Item")
    if not item:
        return set()
    ids = item.get("signalIds") or set()
    return {int(x) for x in ids}


def _car_target_signal_ids(target_sync_id: str, clients: dict) -> set:
    """Return the set of signal IDs the target manifest decodes."""
    item = clients["decoder_manifest"].get_item(
        Key={"pk": f"DECODER#{target_sync_id}#1", "sk": "MANIFEST"}
    ).get("Item")
    if not item:
        return set()
    ids = item.get("signalIds") or set()
    return {int(x) for x in ids}


def phase_p1(
    clients: dict,
    args: argparse.Namespace,
    model_being_retired: str,
    mapping: dict,
    out_dir: str,
    apply: bool,
    skip_vins: Optional[set] = None,
) -> dict:
    """P1 — move every car on ``model_being_retired`` to its mapped target.

    Returns a dict with per-car decisions:
      {
        "moved": [{"vin", "from", "to", "lost", "gained", "write"}],
        "stale_ref_fixes": [...],
        "stops": [{"vin", "reasons"}],
        "refused": [{"vin", "reason"}],  # unmapped, bad target, bad profile
        "skipped": [{"vin", "reason"}],  # excluded by --skip-vins (Group 4 cycle 1 W1)
        "write_count": int,
      }

    Dry run (``apply=False``) builds every write-item but never calls
    UpdateItem. A STOP for any car refuses that car (its write is dropped,
    its reason is recorded) but does NOT abort the phase: the report names
    every car's verdict. The caller decides whether the per-car STOPs block
    the --apply step.
    """
    from powertrain_profiles import get_profile_for_fuel_type  # noqa: PLC0415
    from fwe_manifest_move_guard import evaluate as guard_evaluate  # noqa: PLC0415

    # Load yaml + readers inventory
    try:
        import yaml as _yaml  # noqa: PLC0415
        _yaml_path = pathlib.Path(_SCRIPT_DIR).parent / "config" / "fwe_model_manifests.yaml"
        with open(_yaml_path, "r", encoding="utf-8") as fh:
            yaml_cfg = _yaml.safe_load(fh) or {}
    except Exception as exc:  # noqa: BLE001
        raise RetireError(f"could not load fwe_model_manifests.yaml: {exc}")

    config_dir = pathlib.Path(_SCRIPT_DIR).parent / "config"
    with open(config_dir / "fwe_manifest_readers.json", "r", encoding="utf-8") as fh:
        manifest_readers = json.load(fh)
    with open(config_dir / "fwe_live_reader_signals.json", "r", encoding="utf-8") as fh:
        readers_data = json.load(fh)

    signal_groups = _signal_groups_from_catalog(clients)
    # VSS 6.1 D10 (prompt 358): a car still on a pre-rename snapshot decodes retired IDs; the guard merges each one
    # whose canonical the target decodes, as the publish path's guard does (fwe_manifest_move_guard.run_guard_for_move).
    # Without these two the v0.5.x upgrade's P1 STOPped every car on CMS-FLEET-MODEL. A map that doesn't load refuses
    # the phase; primary IDs unavailable → no merge, the losses count (fail closed).
    from fwe_manifest_move_guard import _load_retired_map  # noqa: PLC0415
    retired_map, _retired_err = _load_retired_map()
    if _retired_err:
        # Fail closed and say why (review p358 c1 S1): without the map every retired ID would count as lost.
        raise RetireError(f"P1 refused: {_retired_err}")
    primary_ids = _primary_ids_from_catalog(clients)

    # Load model rows and build pointer map
    model_rows = scan_all_models(clients["model_manifest"])
    active_by_name = _active_models_by_name(model_rows)

    pointers_by_ref: dict = {}
    dm_items = _paginate_scan(
        clients["decoder_manifest"],
        FilterExpression="sk = :cb",
        ExpressionAttributeValues={":cb": "CURRENT_BUILD"},
    )
    for item in dm_items:
        pk = item.get("pk", "")
        if pk.startswith("DECODER#") and pk.endswith("#1"):
            ref = pk[len("DECODER#"):-2]
            if (
                isinstance(item.get("syncId"), str)
                and isinstance(item.get("s3Key"), str)
                and item["s3Key"]
            ):
                pointers_by_ref[ref] = item

    v_rows = scan_all_vehicles(clients["vehicles"])

    # Normalize the skip set: an empty-or-None value means "no exclusions".
    # The W1 fix enforces exclusion in CODE (not RESUME.md prose) so an
    # unattended cron/CI run of ``--apply`` cannot miss it. Staging today:
    # MRDN0000000000009 (LKS soak contract; see spec RESUME.md "Rules carried").
    _skip: set = set(skip_vins) if skip_vins else set()
    skipped: list = []

    # Cars on the retired model
    cars = [
        r for r in v_rows
        if r.get("modelManifestName") == model_being_retired
    ]

    # Stale-ref cars: NOT on the retired model, but whose decoderManifestRef
    # names a base that is a retired-model base OR any ref whose current
    # active row's ref disagrees (D11 P1 last sentence).
    retired_refs: set = set()
    for r in model_rows:
        if r.get("sk") == f"MODEL#{model_being_retired}":
            if r.get("decoderManifestRef"):
                retired_refs.add(r["decoderManifestRef"])

    stale_ref_fixes: list = []
    for r in v_rows:
        if r.get("modelManifestName") == model_being_retired:
            continue
        copied = r.get("decoderManifestRef")
        if not copied:
            continue
        if copied not in retired_refs:
            continue
        # Car on another model carrying a retired base in decoderManifestRef
        other_model = r.get("modelManifestName")
        active = active_by_name.get(other_model)
        if active is None:
            # Non-ACTIVE target model on this car is picked up by --check list 1.
            continue
        new_ref = active.get("decoderManifestRef")
        if not new_ref or new_ref == copied:
            continue
        vin = r.get("vehicleId") or r.get("vin")
        # W1: --skip-vins excludes stale-ref targets too. A skipped VIN never
        # appears in stale_ref_fixes, so no write (dry-run or --apply) is issued
        # for it.
        if vin in _skip:
            skipped.append({"vin": vin, "reason": "excluded by --skip-vins (stale-ref)",
                            "model": other_model})
            continue
        stale_ref_fixes.append({
            "vin": vin,
            "model": other_model,
            "fromRef": copied,
            "toRef": new_ref,
        })

    result: dict = {
        "moved": [],
        "stale_ref_fixes": stale_ref_fixes,
        "stops": [],
        "refused": [],
        "skipped": skipped,  # W1: --skip-vins excluded these; never written
        "write_count": 0,
    }

    # Per-car processing
    for v_item in cars:
        vin = v_item.get("vehicleId") or v_item.get("vin")
        if not vin:
            continue
        # W1: --skip-vins refuses writes for this VIN; record and continue.
        # Enforced BEFORE the mapping lookup so a mapping that accidentally
        # names a skipped VIN can never produce a write.
        if vin in _skip:
            result["skipped"].append({"vin": vin, "reason": "excluded by --skip-vins (moved)"})
            continue
        entry = mapping.get(vin)
        if entry is None:
            result["refused"].append({"vin": vin, "reason": "unmapped"})
            continue
        target_name = entry["modelManifestName"]
        target_row = active_by_name.get(target_name)
        if target_row is None:
            result["refused"].append({
                "vin": vin, "reason": f"target {target_name} not ACTIVE"
            })
            continue
        target_ref = target_row.get("decoderManifestRef")
        target_pointer = pointers_by_ref.get(target_ref) if target_ref else None
        if target_ref is None or target_pointer is None:
            result["refused"].append({
                "vin": vin, "reason": f"target {target_name} ref {target_ref!r} not published"
            })
            continue

        # Profile exact match
        try:
            car_profile = get_profile_for_fuel_type(v_item.get("fuelType"))
        except Exception as exc:  # noqa: BLE001  # ValueError, TypeError
            result["refused"].append({"vin": vin, "reason": f"fuelType unknown: {exc}"})
            continue
        target_pt = _powertrain_for_model_from_yaml(yaml_cfg, target_name)
        if target_pt is None:
            # The yaml should list every seeded model's powertrain.
            result["refused"].append({
                "vin": vin, "reason": f"target {target_name}: no powertrain in yaml"
            })
            continue
        if car_profile != target_pt:
            result["refused"].append({
                "vin": vin,
                "reason": f"profile mismatch: car {car_profile} vs target {target_pt}",
            })
            continue

        # Build the per-car evaluate() input (D4 P1 order):
        # - If yaml lists --model, its DynamoDB row must agree with the entry.
        # - If yaml doesn't list --model, use the row's powertrain.
        # - A row with no powertrain → False (baseline case).
        yaml_has_retired = model_being_retired in yaml_cfg.get("models", {})
        retired_row = next(
            (r for r in model_rows if r.get("sk") == f"MODEL#{model_being_retired}"),
            None,
        )
        build_for_profile: Optional[bool]
        if yaml_has_retired:
            yaml_pt = _powertrain_for_model_from_yaml(yaml_cfg, model_being_retired)
            row_pt = _powertrain_for_row(retired_row or {})
            if yaml_pt and row_pt and yaml_pt != row_pt:
                result["refused"].append({
                    "vin": vin,
                    "reason": f"--model yaml/row powertrain disagree ({yaml_pt} vs {row_pt})",
                })
                continue
            build_for_profile = (car_profile == yaml_pt) if yaml_pt else False
        else:
            row_pt = _powertrain_for_row(retired_row or {})
            if row_pt is None:
                build_for_profile = False
            else:
                build_for_profile = (car_profile == row_pt)

        current_ids = _car_current_signal_ids(v_item, active_by_name, pointers_by_ref, clients)
        target_sync_id = target_pointer["syncId"]
        target_ids = _car_target_signal_ids(target_sync_id, clients)

        guard_result = guard_evaluate(
            model=target_name,
            powertrain=target_pt,
            target_signal_ids=target_ids,
            cars=[{
                "vin": vin,
                "liveTier": False,
                "current": current_ids,
                "observed": set(),  # P1 doesn't read telemetry; fail-closed on the catalog alone
                "fuelType": v_item.get("fuelType"),
                "buildForProfile": build_for_profile,
            }],
            readers=readers_data,
            manifest_readers=manifest_readers,
            grep_hits=[],
            target=target_sync_id,
            signal_groups=signal_groups,
            retired=retired_map,
            catalog_primary_ids=primary_ids,
        )

        if guard_result.verdict == "STOP":
            result["stops"].append({
                "vin": vin,
                "reasons": guard_result.reasons,
                "lost": guard_result.lost.get(vin, []),
            })
            continue

        # Build the write — conditional UpdateItem with old values pinned
        before = {
            "vehicleId": vin,
            "modelManifestName": v_item.get("modelManifestName"),
            "modelManifestVersion": str(v_item.get("modelManifestVersion"))
                if v_item.get("modelManifestVersion") is not None else None,
            "decoderManifestRef": v_item.get("decoderManifestRef"),
        }
        set_parts = [
            "modelManifestName = :newModel",
            "modelManifestVersion = :newVer",
            "decoderManifestRef = :newRef",
        ]
        eav: dict = {
            ":newModel": target_name,
            ":newVer": str(target_row.get("modelManifestVersion")),
            ":newRef": target_ref,
            ":oldModel": model_being_retired,
        }
        cond_parts = ["modelManifestName = :oldModel"]
        if "model" in entry:
            set_parts.append("#m = :newDisplay")
            eav[":newDisplay"] = entry["model"]
            eav[":oldDisplay"] = v_item.get("model")
            cond_parts.append("#m = :oldDisplay")
            before["model"] = v_item.get("model")
        if "name" in entry:
            set_parts.append("#n = :newName")
            eav[":newName"] = entry["name"]
            eav[":oldName"] = v_item.get("name")
            cond_parts.append("#n = :oldName")
            before["name"] = v_item.get("name")
        ean: dict = {}
        if "model" in entry:
            ean["#m"] = "model"
        if "name" in entry:
            ean["#n"] = "name"

        write_kw = dict(
            Key={"vehicleId": vin},
            UpdateExpression="SET " + ", ".join(set_parts),
            ConditionExpression=" AND ".join(cond_parts),
            ExpressionAttributeValues=eav,
        )
        if ean:
            write_kw["ExpressionAttributeNames"] = ean

        result["moved"].append({
            "vin": vin,
            "from": model_being_retired,
            "to": target_name,
            "gained": guard_result.gained.get(vin, []),
            "write": write_kw,
            "before": before,
        })

    # Before-image file — always written (dry run too; names the planned moves).
    before_path = write_before_image(
        out_dir=out_dir,
        phase="P1",
        model=model_being_retired,
        payload={
            "phase": "P1",
            "moved_before": [m["before"] for m in result["moved"]],
            "stale_ref_fixes_before": [
                # W3: record modelManifestName so --undo can condition on it
                # when it reverses the stale-ref write (which SET
                # decoderManifestRef conditioned on both old ref AND model).
                {"vin": f["vin"], "decoderManifestRef": f["fromRef"],
                 "modelManifestName": f["model"]}
                for f in stale_ref_fixes
            ],
            "generated_at": _utc_stamp(),
            "apply": apply,
        },
    )
    result["before_image"] = before_path

    if apply:
        for m in result["moved"]:
            clients["vehicles"].update_item(**m["write"])
            result["write_count"] += 1
        for f in stale_ref_fixes:
            vin = f["vin"]
            # Match existing row precisely
            v_item = next(
                (r for r in v_rows if (r.get("vehicleId") or r.get("vin")) == vin),
                None,
            )
            if v_item is None:
                continue
            clients["vehicles"].update_item(
                Key={"vehicleId": vin},
                UpdateExpression="SET decoderManifestRef = :newRef",
                ConditionExpression=(
                    "decoderManifestRef = :oldRef AND modelManifestName = :mdl"
                ),
                ExpressionAttributeValues={
                    ":newRef": f["toRef"],
                    ":oldRef": f["fromRef"],
                    ":mdl": f["model"],
                },
            )
            result["write_count"] += 1

    return result


# ---------------------------------------------------------------------------
# Before-image helpers (shared across phases)
# ---------------------------------------------------------------------------


def write_before_image(out_dir: str, phase: str, model: str, payload: dict) -> str:
    """Write ``<phase>-before-<stamp>.json`` under ``out_dir``. Refuses if the
    file cannot be written (returns path on success, raises on failure)."""
    out_path = pathlib.Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    name = f"{phase}-{model}-before-{_utc_stamp()}.json"
    target = out_path / name
    body = json.dumps(payload, indent=2, default=str)
    try:
        target.write_text(body, encoding="utf-8")
    except OSError as exc:
        raise RetireError(f"could not write before-image to {target}: {exc}")
    return str(target)


def write_report(out_dir: str, name: str, payload: dict) -> str:
    """Write a JSON report under ``out_dir``. Refuses if the file can't be written."""
    out_path = pathlib.Path(out_dir)
    out_path.mkdir(parents=True, exist_ok=True)
    target = out_path / f"{name}.json"
    body = json.dumps(payload, indent=2, default=str)
    try:
        target.write_text(body, encoding="utf-8")
    except OSError as exc:
        raise RetireError(f"could not write report to {target}: {exc}")
    return str(target)


# ---------------------------------------------------------------------------
# --undo
# ---------------------------------------------------------------------------


def undo_from_before_image(clients: dict, before_image_path: str, apply: bool) -> dict:
    """Restore a before-image exactly: every attribute returns to its recorded
    value; attributes that were ABSENT before are REMOVED again.

    Refuses to start when the file can't be read. Each restore is a conditional
    write whose condition pins the row's current (post-phase) state.

    Dispatches on the payload's ``phase`` field (added for every P1-P6
    before-image written by this tool from Group 4 cycle 2 onwards). For
    backward compatibility with before-images that pre-date the ``phase``
    field, the phase is inferred from the file name's ``P<N>-`` prefix.

    Fix for Group 4 cycle 1 Critical C2: the previous implementation only
    restored P1's ``moved_before`` list; every other phase's undo wrote
    nothing. Now every phase (P1 moves, P1 stale-ref fixes, P2-P6) has a
    dedicated restorer that issues the exact inverse write (SET → REMOVE,
    REMOVE → SET, DeleteItem → PutItem).
    """
    with open(before_image_path, "r", encoding="utf-8") as fh:
        payload = json.load(fh)

    phase = payload.get("phase")
    if not phase:
        # Pre-phase-field before-image: infer from filename "P<N>-..."
        base = os.path.basename(before_image_path)
        m = re.match(r"^(P[1-6])-", base)
        if m:
            phase = m.group(1)
    if phase not in ("P1", "P2", "P3", "P4", "P5", "P6"):
        raise RetireError(
            f"undo: cannot determine phase from payload or filename "
            f"{before_image_path!r} (payload['phase']={payload.get('phase')!r})"
        )

    result = {
        "phase": phase,
        "restored": 0,
        "skipped": [],
        "reads_only": not apply,
    }

    if phase == "P1":
        _undo_p1(clients, payload, apply, result)
    elif phase == "P2":
        _undo_p2(clients, payload, apply, result)
    elif phase == "P3":
        _undo_p3(clients, payload, apply, result)
    elif phase == "P4":
        _undo_p4(clients, payload, apply, result)
    elif phase == "P5":
        _undo_p5(clients, payload, apply, result)
    elif phase == "P6":
        _undo_p6(clients, payload, apply, result)

    return result


# ---------------------------------------------------------------------------
# Per-phase restorers (C2 fix)
# ---------------------------------------------------------------------------


def _undo_p1(clients: dict, payload: dict, apply: bool, result: dict) -> None:
    """Restore P1's two write surfaces: ``moved_before`` (per-car model moves)
    and ``stale_ref_fixes_before`` (per-car decoderManifestRef fixes).

    Both go against the vehicles table. ``moved_before`` carries the row's
    original (pre-move) state for modelManifestName/Version, decoderManifestRef,
    model, name — restored with the same aliased-attribute approach as the
    original P1 undo, extended to REMOVE attributes that were absent.

    ``stale_ref_fixes_before`` was previously skipped — the stale-ref writes
    were permanent after apply. Now restored: REMOVE decoderManifestRef when
    the recorded ``decoderManifestRef`` was None, otherwise SET it back,
    conditioned on the car still naming the recorded ``modelManifestName``.
    """
    # Part 1 — moved_before: the pre-P1 car state, one UpdateItem per car.
    for before in payload.get("moved_before", []):
        vin = before.get("vehicleId")
        if not vin:
            result["skipped"].append({"entry": before, "error": "moved_before entry lacks vehicleId", "phase": "P1/moved"})
            continue
        sets: list = []
        removes: list = []
        eav: dict = {}
        ean: dict = {}
        cond_parts: list = []
        for attr in ("modelManifestName", "modelManifestVersion", "decoderManifestRef", "model", "name"):
            if attr not in before:
                continue
            before_val = before[attr]
            placeholder_name = f"#{attr}"
            ean[placeholder_name] = attr
            if before_val is None:
                removes.append(placeholder_name)
            else:
                placeholder_val = f":{attr}"
                eav[placeholder_val] = before_val
                sets.append(f"{placeholder_name} = {placeholder_val}")
                cond_parts.append(
                    f"attribute_not_exists({placeholder_name}) OR {placeholder_name} <> {placeholder_val}"
                )
        if not sets and not removes:
            continue
        expr_parts: list = []
        if sets:
            expr_parts.append("SET " + ", ".join(sets))
        if removes:
            expr_parts.append("REMOVE " + ", ".join(removes))
        upd_expr = " ".join(expr_parts)

        if apply:
            kwargs = dict(
                Key={"vehicleId": vin},
                UpdateExpression=upd_expr,
                ExpressionAttributeNames=ean,
            )
            if eav:
                kwargs["ExpressionAttributeValues"] = eav
            # Idempotency + partial-concurrency safety (security review cycle 1
            # Warning, Level-1 fix): pass the cond_parts we built so undo
            # refuses when the current row still matches the before-image on
            # EVERY in-scope attribute. Two cases this catches:
            #   (a) a second --undo on the same row (every attribute already
            #       restored → condition fails → no second write);
            #   (b) a manual restore between forward and undo (someone put the
            #       row back to its pre-P1 state → condition fails).
            # NOT caught (security review cycle 2 Suggestion #1 — Level-2
            # race-safety deferred): a legitimate concurrent writer moves the
            # car ONWARDS (e.g. CMS-FLEET-MODEL → MISTRAL → SIROCCO). In that
            # case the current modelManifestName = SIROCCO differs from the
            # before-image CMS-FLEET-MODEL, so the "X <> :val" conjunct is
            # TRUE and the write proceeds, clobbering SIROCCO. Full
            # race-safety requires recording post-forward values in a
            # ``moved_after`` section of the before-image and conditioning
            # undo on the current row equalling those post-forward values —
            # the shape P2-P6 undo use. Filed as a follow-on; the T10.2
            # runbook's maintenance-window coordination is the compensating
            # operational control for the moved-onwards race.
            if cond_parts:
                kwargs["ConditionExpression"] = " AND ".join(cond_parts)
            try:
                clients["vehicles"].update_item(**kwargs)
                result["restored"] += 1
            except Exception as exc:  # noqa: BLE001
                result["skipped"].append({"vin": vin, "error": str(exc), "phase": "P1/moved"})

    # Part 2 — stale_ref_fixes_before: restore each car's decoderManifestRef.
    # The forward write was: SET decoderManifestRef = :newRef conditioned on
    # decoderManifestRef = :oldRef AND modelManifestName = :mdl, where :newRef
    # was the new active ref and :oldRef was the recorded stale value.
    # Undo reverses that: if the recorded old value was absent (None), REMOVE;
    # otherwise SET it back. Condition on the current car still naming the
    # recorded modelManifestName so we don't clobber a later P1 move.
    for before in payload.get("stale_ref_fixes_before", []):
        vin = before.get("vin")
        if not vin:
            result["skipped"].append({"entry": before, "error": "stale_ref_fixes_before entry lacks vin",
                                      "phase": "P1/stale-ref"})
            continue
        model = before.get("modelManifestName")
        old_ref = before.get("decoderManifestRef")
        if model is None:
            # Pre-W3 before-image (no modelManifestName): fall back to writing
            # unconditionally; this is a best-effort restore and we record the
            # fact as a skipped row so the operator can see it.
            result["skipped"].append({"vin": vin, "reason": "stale-ref before-image lacks modelManifestName (pre-W3)"})
            continue
        if old_ref is None:
            upd_expr = "REMOVE decoderManifestRef"
            eav = {":mdl": model}
            cond = "modelManifestName = :mdl"
        else:
            upd_expr = "SET decoderManifestRef = :oldRef"
            eav = {":oldRef": old_ref, ":mdl": model}
            cond = "modelManifestName = :mdl"
        if apply:
            try:
                clients["vehicles"].update_item(
                    Key={"vehicleId": vin},
                    UpdateExpression=upd_expr,
                    ConditionExpression=cond,
                    ExpressionAttributeValues=eav,
                )
                result["restored"] += 1
            except Exception as exc:  # noqa: BLE001
                result["skipped"].append({"vin": vin, "error": str(exc), "phase": "P1/stale_ref"})


def _undo_p2(clients: dict, payload: dict, apply: bool, result: dict) -> None:
    """Restore P2: SET decoderManifestId = :old on every touched campaign row,
    conditioned on ``attribute_not_exists(decoderManifestId)`` (the forward
    write REMOVED the attribute; undo refuses if someone has SET it in the
    meantime to avoid clobbering a concurrent change).

    Mutation test (SET → REMOVE): swapping to REMOVE here wipes the attribute
    the forward phase removed and undo then issues no write — the per-phase
    undo test asserts a SET was issued with the recorded old value.
    """
    for touched in payload.get("touched_before", []):
        key = touched.get("key")
        old = touched.get("decoderManifestId")
        if not key or old is None:
            result["skipped"].append({"key": key, "error": "before-image entry lacks key or value", "phase": "P2"})
            continue
        if apply:
            try:
                clients["campaigns"].update_item(
                    Key=key,
                    UpdateExpression="SET decoderManifestId = :old",
                    ConditionExpression="attribute_not_exists(decoderManifestId)",
                    ExpressionAttributeValues={":old": old},
                )
                result["restored"] += 1
            except Exception as exc:  # noqa: BLE001
                result["skipped"].append({"key": key, "error": str(exc), "phase": "P2"})


def _undo_p3(clients: dict, payload: dict, apply: bool, result: dict) -> None:
    """Restore P3: SET applicableModels and applicableModelsUpdatedAt back on
    event rows whose values were recorded, conditioned on each attribute being
    absent (forward phase removed them; undo refuses if either has been set
    again).
    """
    for touched in payload.get("touched_before", []):
        key = touched.get("key")
        if not key:
            result["skipped"].append({"key": key, "error": "before-image entry lacks key", "phase": "P3"})
            continue
        has_am = touched.get("has_am")
        has_at = touched.get("has_at")
        sets: list = []
        cond_parts: list = []
        eav: dict = {}
        if has_am and touched.get("applicableModels") is not None:
            sets.append("applicableModels = :am")
            cond_parts.append("attribute_not_exists(applicableModels)")
            eav[":am"] = touched["applicableModels"]
        if has_at and touched.get("applicableModelsUpdatedAt") is not None:
            sets.append("applicableModelsUpdatedAt = :at")
            cond_parts.append("attribute_not_exists(applicableModelsUpdatedAt)")
            eav[":at"] = touched["applicableModelsUpdatedAt"]
        if not sets:
            continue
        if apply:
            try:
                clients["event_catalog"].update_item(
                    Key=key,
                    UpdateExpression="SET " + ", ".join(sets),
                    ConditionExpression=" AND ".join(cond_parts),
                    ExpressionAttributeValues=eav,
                )
                result["restored"] += 1
            except Exception as exc:  # noqa: BLE001
                result["skipped"].append({"key": key, "error": str(exc), "phase": "P3"})


def _undo_p4(clients: dict, payload: dict, apply: bool, result: dict) -> None:
    """Restore P4: SET status back to ACTIVE on each model_manifest row that
    the forward phase set to RETIRED, conditioned on status=RETIRED.

    Mutation test (SET direction swap): swapping ACTIVE and RETIRED here
    means undo sets the status to RETIRED — the per-phase undo test
    asserts ``:new == ACTIVE`` and ``:old == RETIRED``.
    """
    for touched in payload.get("touched_before", []):
        pk = touched.get("pk")
        sk = touched.get("sk")
        old_status = touched.get("status")
        if pk is None or sk is None or old_status is None:
            result["skipped"].append({"entry": touched, "error": "entry lacks pk, sk or status", "phase": "P4"})
            continue
        if apply:
            try:
                clients["model_manifest"].update_item(
                    Key={"pk": pk, "sk": sk},
                    UpdateExpression="SET #st = :new",
                    ConditionExpression="#st = :old",
                    ExpressionAttributeNames={"#st": "status"},
                    ExpressionAttributeValues={":new": old_status, ":old": "RETIRED"},
                )
                result["restored"] += 1
            except Exception as exc:  # noqa: BLE001
                result["skipped"].append({"pk": pk, "sk": sk, "error": str(exc), "phase": "P4"})


def _undo_p5(clients: dict, payload: dict, apply: bool, result: dict) -> None:
    """Restore P5: for each decoder metadata record P5 touched,
    SET the status back to its recorded old value (or REMOVE status when
    old was absent), conditioned on status=RETIRED.

    A row recorded as ``present=False`` was not written by P5 and is skipped.
    """
    for touched in payload.get("touched_before", []):
        ref = touched.get("ref")
        if not ref:
            result["skipped"].append({"entry": touched, "error": "entry lacks ref", "phase": "P5"})
            continue
        if not touched.get("present"):
            continue  # P5 wrote nothing for a record that wasn't there
        old_status = touched.get("status")
        key = decoder_meta_key(ref)
        if old_status is None:
            # Old was absent → REMOVE status now. Conditioned on status=RETIRED.
            upd_expr = "REMOVE #st"
            ean = {"#st": "status"}
            cond = "#st = :cur"
            eav = {":cur": "RETIRED"}
        else:
            upd_expr = "SET #st = :new"
            ean = {"#st": "status"}
            cond = "#st = :cur"
            eav = {":new": old_status, ":cur": "RETIRED"}
        if apply:
            try:
                clients["decoder_manifest"].update_item(
                    Key=key,
                    UpdateExpression=upd_expr,
                    ConditionExpression=cond,
                    ExpressionAttributeNames=ean,
                    ExpressionAttributeValues=eav,
                )
                result["restored"] += 1
            except Exception as exc:  # noqa: BLE001
                result["skipped"].append({"ref": ref, "error": str(exc), "phase": "P5"})


def _undo_p6(clients: dict, payload: dict, apply: bool, result: dict) -> None:
    """Restore P6: PutItem the saved CURRENT_BUILD pointer back on each ref
    that P6 deleted. The forward write was a conditional DeleteItem; undo is
    a conditional PutItem that refuses if the pointer has been re-created.

    The before-image recorded the full item (every attribute), so the
    restored row is bit-identical to what was deleted.
    """
    for touched in payload.get("touched_before", []):
        item = touched.get("item")
        if not item:
            # No item was present at before-image time → nothing was deleted.
            continue
        if apply:
            try:
                clients["decoder_manifest"].put_item(
                    Item=item,
                    ConditionExpression="attribute_not_exists(pk) AND attribute_not_exists(sk)",
                )
                result["restored"] += 1
            except Exception as exc:  # noqa: BLE001
                result["skipped"].append({"ref": touched.get("ref"), "error": str(exc), "phase": "P6"})


# ---------------------------------------------------------------------------
# P2 — campaign rows: REMOVE decoderManifestId where it equals the model's ref
# ---------------------------------------------------------------------------


def phase_p2(clients: dict, model_being_retired: str, out_dir: str, apply: bool) -> dict:
    """P2 — REMOVE ``decoderManifestId`` on every campaign row where that
    field equals the model's ref. Conditional on the exact value. Absent
    and the retired ref route the same (2c D5), so the field isn't in the
    scheme hash — no sync-ID change.

    The retired model's ref is resolved from its highest-version row; if the
    model has multiple ACTIVE versions, every version's ref is targeted (the
    staging case has version 1 only).
    """
    model_rows = scan_all_models(clients["model_manifest"])
    retired_refs: set = set()
    for r in model_rows:
        if r.get("sk") == f"MODEL#{model_being_retired}":
            if r.get("decoderManifestRef"):
                retired_refs.add(r["decoderManifestRef"])
    if not retired_refs:
        raise RetireError(
            f"model {model_being_retired!r} has no decoderManifestRef — nothing to migrate"
        )

    camp_rows = scan_all_campaigns(clients["campaigns"])
    touched: list = []
    for row in camp_rows:
        dmid = row.get("decoderManifestId")
        if not isinstance(dmid, str) or dmid.strip() not in retired_refs:
            continue
        # staging rows carry ``status``; older rows used ``state`` (D11 list 4).
        row_state = row.get("state") or row.get("status")
        touched.append({
            "key": _row_key(row, CAMPAIGNS_KEY_ATTRS),
            "decoderManifestId": dmid,
            "state": row_state,
        })

    before_path = write_before_image(
        out_dir, "P2", model_being_retired,
        {"phase": "P2", "touched_before": touched, "retired_refs": sorted(retired_refs),
         "generated_at": _utc_stamp(), "apply": apply},
    )

    writes = 0
    if apply:
        for b in touched:
            clients["campaigns"].update_item(
                Key=b["key"],
                UpdateExpression="REMOVE decoderManifestId",
                ConditionExpression="decoderManifestId = :old",
                ExpressionAttributeValues={":old": b["decoderManifestId"]},
            )
            writes += 1

    return {
        "model": model_being_retired,
        "retired_refs": sorted(retired_refs),
        "touched_count": len(touched),
        "running_count": sum(1 for t in touched if t["state"] == "RUNNING"),
        "write_count": writes,
        "before_image": before_path,
    }


# ---------------------------------------------------------------------------
# P3 — event catalog: REMOVE applicableModels(+UpdatedAt)
# ---------------------------------------------------------------------------


def phase_p3(clients: dict, model_being_retired: str, out_dir: str, apply: bool) -> dict:
    """P3 — REMOVE ``applicableModels`` and ``applicableModelsUpdatedAt`` on
    every event row that carries either. Display only (D5). The before-image
    records the exact previous values so ``--undo`` restores them.
    """
    ev_rows = scan_all_events(clients["event_catalog"])
    touched: list = []
    for row in ev_rows:
        has_am = "applicableModels" in row
        has_at = "applicableModelsUpdatedAt" in row
        if not (has_am or has_at):
            continue
        touched.append({
            "key": _row_key(row, EVENT_CATALOG_KEY_ATTRS),
            "applicableModels": row.get("applicableModels") if has_am else None,
            "applicableModelsUpdatedAt": row.get("applicableModelsUpdatedAt") if has_at else None,
            "has_am": has_am,
            "has_at": has_at,
        })

    before_path = write_before_image(
        out_dir, "P3", model_being_retired,
        {"phase": "P3", "touched_before": touched, "generated_at": _utc_stamp(), "apply": apply},
    )

    writes = 0
    if apply:
        for b in touched:
            removes = []
            cond_parts = []
            eav: dict = {}
            if b["has_am"]:
                removes.append("applicableModels")
                cond_parts.append("attribute_exists(applicableModels)")
            if b["has_at"]:
                removes.append("applicableModelsUpdatedAt")
                cond_parts.append("attribute_exists(applicableModelsUpdatedAt)")
            kwargs = dict(
                Key=b["key"],
                UpdateExpression="REMOVE " + ", ".join(removes),
                ConditionExpression=" AND ".join(cond_parts),
            )
            if eav:
                kwargs["ExpressionAttributeValues"] = eav
            clients["event_catalog"].update_item(**kwargs)
            writes += 1

    return {
        "model": model_being_retired,
        "touched_count": len(touched),
        "write_count": writes,
        "before_image": before_path,
    }


# ---------------------------------------------------------------------------
# P4 — model row(s) ACTIVE → RETIRED
# ---------------------------------------------------------------------------


def phase_p4(clients: dict, model_being_retired: str, out_dir: str, apply: bool) -> dict:
    """P4 — set ``status = RETIRED`` on every version of the retired model.

    Refuses while any car still names the model (M10). Conditional on the
    old status to catch a concurrent change. A retired row stays as a record
    (D2); P6 later deletes only the pointer.
    """
    # Refuse while any car still names it (M10).
    v_rows = scan_all_vehicles(clients["vehicles"])
    still_on_model = [
        (r.get("vehicleId") or r.get("vin"))
        for r in v_rows
        if r.get("modelManifestName") == model_being_retired
    ]
    if still_on_model:
        raise RetireError(
            f"P4 refused: {len(still_on_model)} cars still name {model_being_retired!r}: "
            f"{sorted(still_on_model)[:5]}... — run P1 first"
        )

    model_rows = scan_all_models(clients["model_manifest"])
    active_rows = [
        r for r in model_rows
        if r.get("sk") == f"MODEL#{model_being_retired}" and r.get("status") == "ACTIVE"
    ]

    before: list = []
    for row in active_rows:
        before.append({
            "pk": row.get("pk"),
            "sk": row.get("sk"),
            "status": "ACTIVE",
            "modelManifestVersion": str(row.get("modelManifestVersion")),
        })

    before_path = write_before_image(
        out_dir, "P4", model_being_retired,
        {"phase": "P4", "touched_before": before, "generated_at": _utc_stamp(), "apply": apply},
    )

    writes = 0
    if apply:
        for row in active_rows:
            clients["model_manifest"].update_item(
                Key={"pk": row.get("pk"), "sk": row.get("sk")},
                UpdateExpression="SET #st = :new",
                ConditionExpression="#st = :old",
                ExpressionAttributeNames={"#st": "status"},
                ExpressionAttributeValues={":new": "RETIRED", ":old": "ACTIVE"},
            )
            writes += 1

    return {
        "model": model_being_retired,
        "versions_retired": [b["modelManifestVersion"] for b in before],
        "write_count": writes,
        "before_image": before_path,
    }


# ---------------------------------------------------------------------------
# P5 — decoder metadata records → RETIRED (model's ref + --also-retire refs)
# ---------------------------------------------------------------------------


def phase_p5(
    clients: dict,
    model_being_retired: str,
    also_retire_refs: list,
    out_dir: str,
    apply: bool,
) -> dict:
    """P5 — set ``status = RETIRED`` on the metadata record (``decoder_meta_key``)
    of the retired model's ref and of ``--also-retire`` refs.

    ``--also-retire`` is the user-supplied list of refs without an active
    model (e.g. ``cms-fleet-v4``). This phase never touches pointers, rows,
    or snapshots — it only labels the metadata as RETIRED (hides them from
    ``GET /decoder-manifests`` per D6).
    """
    model_rows = scan_all_models(clients["model_manifest"])
    retired_refs: list = []
    for r in model_rows:
        if r.get("sk") == f"MODEL#{model_being_retired}":
            if r.get("decoderManifestRef"):
                retired_refs.append(r["decoderManifestRef"])
    retired_refs.extend(also_retire_refs)
    retired_refs = sorted(set(retired_refs))

    before: list = []
    for ref in retired_refs:
        item = clients["decoder_manifest"].get_item(
            Key=decoder_meta_key(ref), ConsistentRead=True
        ).get("Item")
        if not item:
            # No metadata record: recorded in missing_metadata; the CLI exits 2 (T10.2)
            before.append({"ref": ref, "present": False})
            continue
        before.append({
            "ref": ref,
            "present": True,
            "status": item.get("status"),
        })

    before_path = write_before_image(
        out_dir, "P5", model_being_retired,
        {"phase": "P5", "touched_before": before, "generated_at": _utc_stamp(), "apply": apply},
    )

    writes = 0
    if apply:
        for b in before:
            if not b.get("present"):
                continue
            ref = b["ref"]
            old_status = b.get("status")
            # Conditional on old status (supports rows that had no 'status' yet)
            if old_status is None:
                cond = "attribute_not_exists(#st)"
                eav = {":new": "RETIRED"}
                ean = {"#st": "status"}
            else:
                cond = "#st = :old"
                eav = {":new": "RETIRED", ":old": old_status}
                ean = {"#st": "status"}
            clients["decoder_manifest"].update_item(
                Key=decoder_meta_key(ref),
                UpdateExpression="SET #st = :new",
                ConditionExpression=cond,
                ExpressionAttributeNames=ean,
                ExpressionAttributeValues=eav,
            )
            writes += 1

    return {
        "model": model_being_retired,
        "refs": retired_refs,
        "missing_metadata": [b["ref"] for b in before if not b.get("present")],
        "write_count": writes,
        "before_image": before_path,
    }


# ---------------------------------------------------------------------------
# P6 — delete the pointer DECODER#<ref>#1 CURRENT_BUILD
# ---------------------------------------------------------------------------


def phase_p6(clients: dict, model_being_retired: str, out_dir: str, apply: bool) -> dict:
    """P6 — delete the retired model's ref pointer item, conditioned on its
    ``syncId``. Refuses while any ACTIVE model names the base (M19).

    This is ``spec § E step 9`` and runs after the 7-day no-reader window
    (§ F LC1). Before-image saves the full item so ``--undo`` can PutItem
    it back.
    """
    model_rows = scan_all_models(clients["model_manifest"])

    # Resolve every ref the retired model ever named (any version)
    retired_refs: set = set()
    for r in model_rows:
        if r.get("sk") == f"MODEL#{model_being_retired}":
            if r.get("decoderManifestRef"):
                retired_refs.add(r["decoderManifestRef"])
    if not retired_refs:
        raise RetireError(f"model {model_being_retired!r} has no decoderManifestRef")

    # Refuse while any ACTIVE model still names a base in retired_refs (M19)
    for r in model_rows:
        if r.get("status") != "ACTIVE":
            continue
        if r.get("sk") == f"MODEL#{model_being_retired}":
            continue  # itself — may or may not be ACTIVE, doesn't block
        if r.get("decoderManifestRef") in retired_refs:
            name = r.get("sk", "").removeprefix("MODEL#")
            raise RetireError(
                f"P6 refused: ACTIVE model {name!r} still names base "
                f"{r.get('decoderManifestRef')!r} — do not delete pointer"
            )

    before: list = []
    for ref in sorted(retired_refs):
        item = clients["decoder_manifest"].get_item(
            Key={"pk": f"DECODER#{ref}#1", "sk": "CURRENT_BUILD"}
        ).get("Item")
        before.append({
            "ref": ref,
            "pk": f"DECODER#{ref}#1",
            "sk": "CURRENT_BUILD",
            "item": item,
        })

    before_path = write_before_image(
        out_dir, "P6", model_being_retired,
        {"phase": "P6", "touched_before": before, "generated_at": _utc_stamp(), "apply": apply},
    )

    writes = 0
    if apply:
        for b in before:
            item = b.get("item")
            if not item:
                continue
            sync_id = item.get("syncId")
            if not sync_id:
                raise RetireError(
                    f"P6 refused: CURRENT_BUILD on {b['pk']!r} has no syncId; "
                    "cannot condition the delete"
                )
            clients["decoder_manifest"].delete_item(
                Key={"pk": b["pk"], "sk": b["sk"]},
                ConditionExpression="syncId = :sid",
                ExpressionAttributeValues={":sid": sync_id},
            )
            writes += 1

    return {
        "model": model_being_retired,
        "refs_deleted": [b["ref"] for b in before if b.get("item")],
        "write_count": writes,
        "before_image": before_path,
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------


def build_arg_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="retire_model.py",
        description="Retire a model manifest and move its cars (spec 2026-12-07-retire-cms-fleet-model § D11).",
    )
    p.add_argument("--stage", default=os.environ.get("DEPLOYMENT_STAGE", "staging"))
    p.add_argument("--region", default=os.environ.get("AWS_DEFAULT_REGION", "us-west-2"))
    p.add_argument("--model", help="Model manifest name to retire.")
    p.add_argument("--map", help="JSON map file for P1 (vin → {modelManifestName, model?, name?}).")
    p.add_argument("--also-retire", action="append", default=[],
                   help="Additional decoder-manifest refs whose metadata records should move to RETIRED in P5. (T3.2)")
    p.add_argument("--accepted-vins", help="VINs the user has accepted and that should not be counted in --check list 6.")
    p.add_argument("--skip-vins", help=(
        "Path to a file listing VINs the P1 phase must NEVER write. One VIN per line; "
        "``#`` starts a comment. Enforced for BOTH the map-driven moves and the "
        "stale-ref fixes (Group 4 cycle 1 W1). Written in code, not prose, so a "
        "cron/CI run of ``--apply`` cannot miss the exclusion. Staging has one such "
        "VIN today: MRDN0000000000009 (LKS soak contract)."
    ))
    p.add_argument("--out-dir", default="live-check", help="Where before-images and reports are written.")

    action = p.add_mutually_exclusive_group(required=True)
    action.add_argument("--check", action="store_true", help="Report-only; exits 0 when every list is empty.")
    action.add_argument(
        "--phase",
        choices=["P1", "P2", "P3", "P4", "P5", "P6"],
        help="Run a phase (dry run by default; add --apply to write).",
    )
    action.add_argument("--undo", help="Restore from a before-image file.")

    p.add_argument("--apply", action="store_true",
                   help="Actually write; without it the phase is a dry run through readonly_guard.")
    return p


def main(argv: Optional[list] = None) -> int:
    args = build_arg_parser().parse_args(argv)

    import readonly_guard  # noqa: PLC0415

    if args.apply:
        # Apply mode: install the process-wide allowlist guard BEFORE any
        # client is built, admitting only the three writes the phases + undo
        # issue. Any other mutation raises ReadOnlyViolation.
        readonly_guard.install_allowlist_guard(_APPLY_WRITE_ALLOWLIST)
    else:
        # Dry run: install the process-wide read-only guard BEFORE any client
        # is built. Refuses every non-read on every client in the process.
        readonly_guard.install_process_guard()

    clients = _build_clients(args.stage, args.region)
    clients["_stage"] = args.stage

    if args.check:
        if not args.model:
            print("ERROR: --check requires --model", file=sys.stderr)
            return 2
        accepted = load_accepted_vins(args.accepted_vins)
        report = check_report(clients, args.model, accepted)
        path = write_report(args.out_dir, f"check-{args.model}-{_utc_stamp()}", report)
        print(json.dumps(report, indent=2, default=str))
        print(f"\n# --check report: {path}", file=sys.stderr)
        return report["exit_code"]

    if args.undo:
        result = undo_from_before_image(clients, args.undo, apply=args.apply)
        print(json.dumps(result, indent=2, default=str))
        # Exit non-zero when any entry wasn't restored (review g10 W2): an operator checking the exit code must not
        # see success when the undo skipped rows.
        return 2 if result["skipped"] else 0

    # args.phase is set
    phase = args.phase
    if phase == "P1":
        if not args.model:
            print("ERROR: --phase P1 requires --model", file=sys.stderr)
            return 2
        if not args.map:
            print("ERROR: --phase P1 requires --map", file=sys.stderr)
            return 2
        mapping = load_map(args.map)
        skip_vins = load_skip_vins(args.skip_vins)
        try:
            result = phase_p1(
                clients, args, args.model, mapping, args.out_dir, apply=args.apply,
                skip_vins=skip_vins,
            )
        except RetireError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        path = write_report(args.out_dir, f"P1-{args.model}-{_utc_stamp()}", result)
        print(f"P1 result: moved={len(result['moved'])} stops={len(result['stops'])} "
              f"refused={len(result['refused'])} skipped={len(result.get('skipped', []))} "
              f"stale_ref_fixes={len(result['stale_ref_fixes'])} "
              f"writes={result['write_count']}", file=sys.stderr)
        print(f"P1 report: {path}", file=sys.stderr)
        if result["stops"] or result["refused"]:
            return 2
        return 0

    # P2-P6 — T3.2 phases
    if phase == "P2":
        if not args.model:
            print("ERROR: --phase P2 requires --model", file=sys.stderr)
            return 2
        try:
            result = phase_p2(clients, args.model, args.out_dir, apply=args.apply)
        except RetireError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        path = write_report(args.out_dir, f"P2-{args.model}-{_utc_stamp()}", result)
        print(f"P2 report: {path}", file=sys.stderr)
        return 0

    if phase == "P3":
        if not args.model:
            print("ERROR: --phase P3 requires --model", file=sys.stderr)
            return 2
        try:
            result = phase_p3(clients, args.model, args.out_dir, apply=args.apply)
        except RetireError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        path = write_report(args.out_dir, f"P3-{args.model}-{_utc_stamp()}", result)
        print(f"P3 report: {path}", file=sys.stderr)
        return 0

    if phase == "P4":
        if not args.model:
            print("ERROR: --phase P4 requires --model", file=sys.stderr)
            return 2
        try:
            result = phase_p4(clients, args.model, args.out_dir, apply=args.apply)
        except RetireError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        path = write_report(args.out_dir, f"P4-{args.model}-{_utc_stamp()}", result)
        print(f"P4 report: {path}", file=sys.stderr)
        return 0

    if phase == "P5":
        if not args.model:
            print("ERROR: --phase P5 requires --model", file=sys.stderr)
            return 2
        try:
            result = phase_p5(
                clients, args.model, list(args.also_retire or []),
                args.out_dir, apply=args.apply,
            )
        except RetireError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        path = write_report(args.out_dir, f"P5-{args.model}-{_utc_stamp()}", result)
        print(f"P5 report: {path}", file=sys.stderr)
        if result["missing_metadata"]:
            # T10.2: a P5 that finds no record must not look done (review g10 W1).
            print(f"ERROR: P5 found no metadata record for {result['missing_metadata']}", file=sys.stderr)
            return 2
        return 0

    if phase == "P6":
        if not args.model:
            print("ERROR: --phase P6 requires --model", file=sys.stderr)
            return 2
        try:
            result = phase_p6(clients, args.model, args.out_dir, apply=args.apply)
        except RetireError as exc:
            print(f"ERROR: {exc}", file=sys.stderr)
            return 2
        path = write_report(args.out_dir, f"P6-{args.model}-{_utc_stamp()}", result)
        print(f"P6 report: {path}", file=sys.stderr)
        return 0

    # Should be unreachable given argparse's choices=...
    print(f"ERROR: unknown phase {phase!r}", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())