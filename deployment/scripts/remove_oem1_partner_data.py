#!/usr/bin/env python3
"""Remove OEM1 partner data from CMS staging and its DMS and CVX copies.

Modes
-----
--build-list (read-only)
    Derives the 48 partner vehicleIds from the vehicles table and the 57 extra
    telemetry IDs from /tmp/revin_inventory/partner_extra_telemetry_ids.json.
    Writes /tmp/oem1_partner_ids.json.  Refuses to overwrite an existing file
    unless --rebaseline is passed.  Asserts 48 vehicles / 57 extras / fleet.
    A sha256 of the list is stored with it and verified on every load.

(default — dry run)
    Queries every table for partner rows, prints a per-table summary, and
    writes /tmp/oem1_removal_baseline.json.  Runs under readonly_guard so no
    mutating AWS call can be made.  Refuses to overwrite an existing baseline
    unless --rebaseline is passed (which first removes the old marker).  After
    saving all 10 non-partner key files, writes a completion marker
    (/tmp/oem1_removal_baseline_complete.json) that records the list hash, the
    sha256 of the baseline file, and the line count and sha256 of every key
    file.  Also resolves the FleetMembershipPublisher log group (read-only),
    so the read path --apply relies on is exercised before anything is deleted.

--apply
    Deletes partner rows via BatchWriteItem with UnprocessedItems retry.
    Refuses to start without a completion marker whose integrity checks pass,
    and without a resolvable FleetMembershipPublisher log group.  Before
    deleting the fleet-enrollment rows it records a drain checkpoint (start
    time + the last 6 VIN characters the publisher will log for each vehicle).
    Before deleting vehicles and fleets it requires (1) no pre-vehicle table
    refused, (2) no partner fleet-enrollment row left, and (3) a
    FleetMembershipPublisher "action=unenrolled" log line for every recorded
    vehicle since the drain start (polled up to --drain-timeout, default
    900 s).  Any failure stops before the vehicles step.  Resumable via
    per-table checkpoint files under /tmp/oem1_checkpoints/.

--verify
    Full-table Scan of each of the 10 tables; counts every item whose
    vehicleId/fleetId/SK is on the full partner list.  Zero matches is the
    (a) pass condition.  Then GetItem-checks every baseline non-partner key
    for (b), and fails on any negative non-partner delta.  Runs under
    readonly_guard.  Requires a completion marker whose integrity checks pass.

Outside CMS (scope extension 2026-10-02, "clear them all")
----------------------------------------------------------
Same 48-VIN list.  After the CMS vehicles and fleets, --apply runs, in order and stopping on
any refusal: DMS fleet membership (wait --fm-timeout for FleetMembershipPublisher to clear it,
then delete residue by (vehicle_vin, fleet_id)); DMS repair orders (vin-index → ro_id); the
raw export files (once Firehose has landed every REMOVE record, rewrite only the objects that
hold partner lines); the lake (Athena DELETE by list on dms_{stage}.repair_orders in
us-east-1 — after the raw step, so a working MERGE has nothing to re-insert); CVX findings
(stream-consumer check, fresh backup, by_vin and by_vehicle → finding_id).  Before any delete
it checks an AVAILABLE "oem1-removal" backup exists for all 13 tables, the export bucket is
versioned, the workgroup is ENABLED, no findings consumer receives REMOVE and, on a first
run, all 48 listed vehicles still exist.  The dry run makes the same preflight reads, reads
the Iceberg snapshot id and every export-bucket prefix, and writes the external inventory to
/tmp/oem1_removal_external.json (hashed into the marker; the gate checks its shape); verify
checks every external surface, CVX only 10 minutes after its delete.  Athena runs behind
install_athena_guard: four API calls, SELECT only, plus the one DELETE in --apply.

Safety guards
-------------
- --stage is required (no default) and must be "staging".
- Before any call, sts:GetCallerIdentity confirms the expected account (passed
  via --expected-account) and region us-west-2.  Staging and prod share one
  account (deployment/config/staging.env), so the region is what tells the
  stages apart; take --expected-account from the AWS_ACCOUNT_ID convention,
  not from the same credentials' get-caller-identity.
- Partner list is write-once: --build-list refuses to overwrite unless
  --rebaseline is passed, and asserts 48 vehicles / 57 extras.  sha256 stored
  in the file and verified on every load.
- Baseline is write-once: dry-run refuses to overwrite unless --rebaseline.
- --apply and --verify run one shared integrity gate first, which fails
  closed: a missing list hash, baseline hash, baseline table, key file, key
  count or key hash is a failure, not a skip.
- Verify (b) fails on a negative non-partner delta.
- Before deleting any item its vehicleId (or fleetId for fleets /
  fleet-enrollment) must be in the partner list.  For the single-batch tables
  (trips, safety-events, maintenance-alerts, warranty-claims, enrollment,
  vehicles, fleets) one mismatch aborts the table before any delete.
  telemetry, dtc-history and service-history are queried and deleted one
  vehicle at a time, so a mismatch aborts at that vehicle; earlier vehicles
  are already deleted.
- fleet-enrollment guard derives fleet and vehicle from the PK/SK it deletes;
  the fleetId/vehicleId attributes, where present, must agree.  Partner
  vehicles enrolled in other fleets are found via vehicleId-index and refused.
- The 57 extra IDs are applied to ALL vehicleId-keyed tables (W1).
- Dry run, --build-list and --verify run under readonly_guard, installed on
  the session before any client exists; any mutating call raises.
- The marker's key counts may differ from baseline (= exact count - partner
  rows) by live writes between the two passes and by rows with no vehicleId,
  which the key writer skips.  A difference above 100 is printed as a
  warning; it does not fail, because exact equality is infeasible with live
  writers.  Integrity is checked against the marker's own counts and hashes.

Table schemas (CDK-derived)
----------------------------
telemetry          PK=vehicleId(S)  SK=timestamp(N)   GSI: tripId-timestamp
service-history    PK=vehicleId(S)  SK=serviceDate(S)
dtc-history        PK=vehicleId(S)  SK=timestamp(N)
trips              PK=tripId(S)     find via vehicleId-index GSI
safety-events      PK=eventId(S)    find via vehicleId-index GSI
maintenance-alerts PK=alertId(S)    find via vehicleId-index GSI
warranty-claims    PK=claimId(S)    find via vehicleId-index GSI
fleet-enrollment   PK=PK(S)         SK=SK(S)          query by FLEET#fleet_id
                                    GSI: vehicleId-index (PK=vehicleId,SK=fleetId)
vehicles           PK=vehicleId(S)  GetItem per VIN
fleets             PK=fleetId(S)    GetItem

Usage
-----
    export AWS_ACCOUNT_ID=<staging account id>      # from the deploy config, not sts
    python3 remove_oem1_partner_data.py --stage staging --expected-account "$AWS_ACCOUNT_ID" --build-list
    python3 remove_oem1_partner_data.py --stage staging --expected-account "$AWS_ACCOUNT_ID"            # dry run
    python3 remove_oem1_partner_data.py --stage staging --expected-account "$AWS_ACCOUNT_ID" --apply
    python3 remove_oem1_partner_data.py --stage staging --expected-account "$AWS_ACCOUNT_ID" --verify
"""
from __future__ import annotations

import argparse
import gzip
import hashlib
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Set, Tuple

import boto3

# ─── file paths ───────────────────────────────────────────────────────────────
PARTNER_IDS_PATH = "/tmp/oem1_partner_ids.json"
BASELINE_PATH = "/tmp/oem1_removal_baseline.json"
BASELINE_KEYS_DIR = "/tmp/oem1_removal_baseline_keys"
BASELINE_MARKER_PATH = "/tmp/oem1_removal_baseline_complete.json"
CHECKPOINT_DIR = "/tmp/oem1_checkpoints"
EXTRA_TEL_PATH = "/tmp/revin_inventory/partner_extra_telemetry_ids.json"
EXT_BASELINE_PATH = "/tmp/oem1_removal_external.json"  # DMS + CVX inventory (scope extension)
FLEET_ID = "oem1-staging-fleet"
REGION = "us-west-2"
# W5: expected counts verified from the inventory run
EXPECTED_VEHICLE_COUNT = 48
EXPECTED_EXTRA_COUNT = 57
BATCH_SIZE = 25  # BatchWriteItem limit
TELEMETRY_PARALLEL_SEGMENTS = 4
# The 10 tables the baseline, marker and integrity gate must all cover.
ALL_TABLE_KEYS = (
    "telemetry", "dtc_history", "service_history",
    "trips", "safety_events", "maintenance_alerts", "warranty_claims",
    "fleet_enrollment", "vehicles", "fleets",
)

# W1 (cycle 3): FleetMembershipPublisher drain confirmation.
DRAIN_CP_KEY = "enrollment_drain"
PUBLISHER_OUTPUT_KEY = "FleetMembershipPublisherArn"  # CfnOutput in cms-{stage}-storage
DRAIN_TIMEOUT_DEFAULT = 900
DRAIN_POLL_SECONDS = 15
DRAIN_LOG_SLACK_SECONDS = 120  # clock skew between this host and Lambda log timestamps
MAX_LOG_PAGES = 1000
# Log lines written by services/data_processing/lambda/fleet_membership_publisher/handler.py
_PUBLISHED_RE = re.compile(
    r"Published fleet-membership: action=(?P<action>\S+) "
    r"vin=\*\*\*(?P<suffix>\S{6}) fleet_id=(?P<fleet>\S+)"
)
_SKIPPED_RE = re.compile(
    r"Skipping pair — VIN not resolved: vehicle_id=(?P<vid>\S+) "
    r"fleet_id=(?P<fleet>\S+) action=(?P<action>\S+)"
)


# ─── W5: list integrity hash ──────────────────────────────────────────────────

def _list_hash(data: Dict) -> str:
    """sha256 of canonical JSON excluding the 'sha256' key itself."""
    payload = {k: data[k] for k in sorted(data) if k != "sha256"}
    content = json.dumps(payload, sort_keys=True)
    return "sha256:" + hashlib.sha256(content.encode()).hexdigest()


def _file_sha256(path: str) -> str:
    """sha256 of a file's bytes, in the same 'sha256:<hex>' form as _list_hash."""
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1 << 20), b""):
            h.update(block)
    return "sha256:" + h.hexdigest()


def _load_readonly_guard() -> Any:
    """Import readonly_guard from this script's directory, failing closed (W5)."""
    here = os.path.dirname(os.path.abspath(__file__))
    if here not in sys.path:
        sys.path.insert(0, here)
    try:
        import readonly_guard  # noqa: PLC0415
    except ImportError:
        sys.exit(
            "[ABORT] readonly_guard not importable — a read-only mode cannot proceed safely. "
            "Ensure readonly_guard.py is committed alongside this script."
        )
    return readonly_guard


# ─── W6: stage + env guard ───────────────────────────────────────────────────

def _guard_stage(stage: str) -> None:
    if stage != "staging":
        sys.exit(f"[ABORT] stage guard: expected 'staging', got {stage!r}.")


def _guard_env(
    profile: Optional[str] = None,
    expected_account: str = "",
    expected_region: str = REGION,
) -> None:
    """Assert caller is the expected account and region via sts:GetCallerIdentity.

    C1: expected_account comes from --expected-account flag (no literal in code).
    W1: expected_region is also checked so --region us-east-1 is refused.
    """
    if not expected_account:
        sys.exit("[ABORT] env guard: --expected-account is required.")
    if expected_region != REGION:
        sys.exit(
            f"[ABORT] env guard: expected region {REGION!r}, "
            f"got {expected_region!r}.  Only us-west-2 is supported."
        )
    session = boto3.Session(profile_name=profile, region_name=REGION)
    sts = session.client("sts")
    identity = sts.get_caller_identity()
    account = identity["Account"]
    if account != expected_account:
        sys.exit(
            f"[ABORT] env guard: expected account {expected_account!r}, "
            f"got {account!r}.  Pass --profile if using a named profile."
        )
    print(f"[env] Account {account} ✓  Region {REGION} ✓")


# ─── table name builders ──────────────────────────────────────────────────────
def _st(stage: str, suffix: str) -> str:
    """cms-{stage}-storage-{suffix}"""
    return f"cms-{stage}-storage-{suffix}"


# ─── ID list I/O ─────────────────────────────────────────────────────────────

def _load_ids() -> Dict:
    """Load and validate partner ID list; check counts and sha256 (W5)."""
    if not os.path.exists(PARTNER_IDS_PATH):
        sys.exit(f"[ERROR] {PARTNER_IDS_PATH} not found — run --build-list first.")
    with open(PARTNER_IDS_PATH) as f:
        data: Dict = json.load(f)
    # W5: assert pinned counts
    n_veh = len(data.get("vehicle_ids", []))
    n_ext = len(data.get("extra_telemetry_ids", []))
    if n_veh != EXPECTED_VEHICLE_COUNT:
        sys.exit(
            f"[ERROR] Expected {EXPECTED_VEHICLE_COUNT} vehicle_ids, got {n_veh}. "
            f"Re-run --build-list --rebaseline if the fleet changed."
        )
    if n_ext != EXPECTED_EXTRA_COUNT:
        sys.exit(
            f"[ERROR] Expected {EXPECTED_EXTRA_COUNT} extra_telemetry_ids, got {n_ext}. "
            f"Re-run --build-list --rebaseline if the extras changed."
        )
    if data.get("fleet_id") != FLEET_ID:
        sys.exit(
            f"[ERROR] Expected fleet_id {FLEET_ID!r}, got {data.get('fleet_id')!r}."
        )
    # W5: verify stored sha256
    stored = data.get("sha256")
    if not stored:
        sys.exit(
            f"[ERROR] No sha256 in {PARTNER_IDS_PATH} — "
            f"regenerate with --build-list --rebaseline."
        )
    computed = _list_hash(data)
    if computed != stored:
        sys.exit(
            f"[ERROR] sha256 mismatch in {PARTNER_IDS_PATH} — "
            f"file may be corrupted.  Re-run --build-list --rebaseline."
        )
    return data


def _all_tel_ids(ids: Dict) -> List[str]:
    """Full 105-ID list: 48 vehicle_ids + 57 extra_telemetry_ids."""
    return ids["vehicle_ids"] + ids["extra_telemetry_ids"]


# ─── DDB read primitives ──────────────────────────────────────────────────────
def _paginate_query(ddb: Any, **kwargs: Any) -> List[Dict]:
    """Paginate a DDB Query, returning all items."""
    items: List[Dict] = []
    while True:
        resp = ddb.query(**kwargs)
        items.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    return items


def _paginate_scan(ddb: Any, **kwargs: Any) -> List[Dict]:
    """Paginate a DDB Scan, returning all matching items."""
    items: List[Dict] = []
    while True:
        resp = ddb.scan(**kwargs)
        items.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    return items


def _exact_count(ddb: Any, table: str, parallel_segments: int = 1) -> int:
    """Return the exact item count via Scan Select=COUNT."""
    if parallel_segments <= 1:
        total = 0
        lek: Optional[Dict] = None
        while True:
            kwargs: Dict = {"TableName": table, "Select": "COUNT"}
            if lek:
                kwargs["ExclusiveStartKey"] = lek
            resp = ddb.scan(**kwargs)
            total += resp["Count"]
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                return total
    else:
        total = 0
        for seg in range(parallel_segments):
            lek = None
            while True:
                kwargs = {
                    "TableName": table,
                    "Select": "COUNT",
                    "Segment": seg,
                    "TotalSegments": parallel_segments,
                }
                if lek:
                    kwargs["ExclusiveStartKey"] = lek
                resp = ddb.scan(**kwargs)
                total += resp["Count"]
                lek = resp.get("LastEvaluatedKey")
                if not lek:
                    break
        return total


# ─── guard + delete-request builder ──────────────────────────────────────────
def _guard_and_build(
    items: List[Dict],
    guard_attr: str,
    guard_set: Set[str],
    key_fn: Callable[[Dict], Dict],
) -> tuple[List[Dict], int]:
    """
    Verify guard on each item, build BatchWriteItem delete requests.

    Returns (requests, refused_count).  If refused_count > 0 the caller MUST
    abort the table — do not delete anything.
    """
    requests: List[Dict] = []
    refused = 0
    for item in items:
        val = item.get(guard_attr, {}).get("S", "")
        if val not in guard_set:
            refused += 1
        else:
            requests.append({"DeleteRequest": {"Key": key_fn(item)}})
    return requests, refused


# ─── BatchWriteItem with retry ────────────────────────────────────────────────
def _batch_delete(ddb: Any, table: str, requests: List[Dict], label: str) -> int:
    """BatchWriteItem with exponential-backoff retry on UnprocessedItems."""
    total = 0
    pending = list(requests)
    backoff = 0.1
    while pending:
        chunk, pending = pending[:BATCH_SIZE], pending[BATCH_SIZE:]
        resp = ddb.batch_write_item(RequestItems={table: chunk})
        unprocessed = resp.get("UnprocessedItems", {}).get(table, [])
        total += len(chunk) - len(unprocessed)
        if unprocessed:
            pending = unprocessed + pending
            time.sleep(backoff)
            backoff = min(backoff * 2, 4.0)
        else:
            backoff = 0.1
        print(f"\r  {label}: {total} deleted ...", end="", flush=True)
    if requests:
        print()  # newline after progress
    return total


# ─── checkpoint helpers ───────────────────────────────────────────────────────
def _cp_path(key: str) -> str:
    return os.path.join(CHECKPOINT_DIR, f"{key}.json")


def _cp_load(key: str) -> Optional[Dict]:
    p = _cp_path(key)
    if os.path.exists(p):
        with open(p) as f:
            return json.load(f)
    return None


def _cp_save(key: str, data: Dict) -> None:
    os.makedirs(CHECKPOINT_DIR, exist_ok=True)
    with open(_cp_path(key), "w") as f:
        json.dump(data, f)


def _cp_clear(key: str) -> None:
    p = _cp_path(key)
    if os.path.exists(p):
        os.remove(p)


# ─── C1: baseline marker ──────────────────────────────────────────────────────

def _read_marker() -> Optional[Dict]:
    """Load completion marker, or return None if not found."""
    if os.path.exists(BASELINE_MARKER_PATH):
        with open(BASELINE_MARKER_PATH) as f:
            return json.load(f)
    return None


def _write_marker(key_counts: Dict[str, int], baseline: Dict, list_hash: str) -> None:
    """Write the completion marker that the integrity gate checks.

    Records the partner-list hash, the sha256 of BASELINE_PATH, and the line
    count and sha256 of every key file.  Fails closed (W2, cycle 3) if the list
    hash is empty or any of the 10 tables is missing from key_counts or
    baseline: a marker that leaves a field out would let the gate skip it.

    Key counts may differ from baseline[tkey] (= exact_count - partner_rows):
    rows with no vehicleId are counted in the total but skipped by the key
    writer, and live writers add rows between the two passes.  A difference
    above 100 is printed as a warning only.
    """
    if not list_hash:
        sys.exit("[ABORT] marker: empty list_hash — refusing to write a marker the gate cannot check.")
    missing = [k for k in ALL_TABLE_KEYS if k not in key_counts or k not in baseline]
    if missing:
        sys.exit(f"[ABORT] marker: tables missing from key counts or baseline: {missing}")
    for tkey, count in key_counts.items():
        expected = baseline.get(tkey)
        if expected is not None:
            delta = abs(count - expected)
            if delta > 100:  # alert on large unexpected discrepancies
                print(
                    f"  [WARN] {tkey}: key file has {count} keys vs baseline {expected} "
                    f"(delta={delta}) — check for rows without vehicleId.",
                    file=sys.stderr,
                )
    data = {
        "completed_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
        "table_key_counts": {k: key_counts[k] for k in ALL_TABLE_KEYS},
        "table_key_sha256": {k: _file_sha256(_nk_path(k)) for k in ALL_TABLE_KEYS},
        "baseline_sha256": _file_sha256(BASELINE_PATH),
        "external_sha256": _file_sha256(EXT_BASELINE_PATH),
        "list_hash": list_hash,
    }
    with open(BASELINE_MARKER_PATH, "w") as f:
        json.dump(data, f, indent=2)
    print(f"[dry-run] Completion marker written: {BASELINE_MARKER_PATH}")


# ─── per-table find functions ─────────────────────────────────────────────────

def _find_pk_with_sk(
    ddb: Any, table: str,
    pk_attr: str, pk_type: str,
    sk_attr: str, sk_type: str,
    id_list: List[str],
    sk_reserved: bool = False,
) -> List[Dict]:
    """
    Query by PK, projecting PK + SK.
    sk_reserved=True aliases the SK attribute to work around DDB reserved words.
    """
    if sk_reserved:
        proj = f"{pk_attr},#sk_alias"
        enames: Optional[Dict] = {"#sk_alias": sk_attr}
    else:
        proj = f"{pk_attr},{sk_attr}"
        enames = None

    items: List[Dict] = []
    for vid in id_list:
        kwargs: Dict = {
            "TableName": table,
            "KeyConditionExpression": f"{pk_attr} = :pk",
            "ExpressionAttributeValues": {":pk": {pk_type: vid}},
            "ProjectionExpression": proj,
        }
        if enames:
            kwargs["ExpressionAttributeNames"] = enames
        items.extend(_paginate_query(ddb, **kwargs))
    return items


def _find_gsi_vehicleid(
    ddb: Any, table: str,
    base_pk_attr: str,
    vid_list: List[str],
) -> List[Dict]:
    """Query vehicleId-index GSI for each vehicleId (full 105-ID list, W1)."""
    items: List[Dict] = []
    for vid in vid_list:
        rows = _paginate_query(
            ddb,
            TableName=table,
            IndexName="vehicleId-index",
            KeyConditionExpression="vehicleId = :vid",
            ExpressionAttributeValues={":vid": {"S": vid}},
            ProjectionExpression=f"{base_pk_attr},vehicleId",
        )
        items.extend(rows)
    return items


def _find_fleet_enrollment(
    ddb: Any, table: str, vid_list: Optional[List[str]] = None,
) -> List[Dict]:
    """
    Query fleet-enrollment by PK = FLEET#{FLEET_ID} and (W2) by vehicleId-index
    GSI for partner vehicles enrolled in other fleets.

    Returns items with PK, SK, vehicleId, fleetId projected so the guard can
    check both the fleet and the vehicle.
    """
    # Primary query: all rows in the partner fleet
    fleet_pk = f"FLEET#{FLEET_ID}"
    items = _paginate_query(
        ddb,
        TableName=table,
        KeyConditionExpression="#pk = :pk",
        ExpressionAttributeValues={":pk": {"S": fleet_pk}},
        ExpressionAttributeNames={"#pk": "PK", "#sk": "SK"},
        ProjectionExpression="#pk,#sk,vehicleId,fleetId",
    )

    # W2: also find partner vehicles enrolled in other fleets
    if vid_list:
        seen_sks: Set[str] = {
            (item.get("SK") or {}).get("S", "") for item in items
        }
        for vid in vid_list:
            gsi_rows = _paginate_query(
                ddb,
                TableName=table,
                IndexName="vehicleId-index",
                KeyConditionExpression="vehicleId = :vid",
                ExpressionAttributeValues={":vid": {"S": vid}},
                ExpressionAttributeNames={"#pk": "PK", "#sk": "SK"},
                ProjectionExpression="#pk,#sk,vehicleId,fleetId",
            )
            for row in gsi_rows:
                sk = (row.get("SK") or {}).get("S", "")
                if sk not in seen_sks:
                    items.append(row)
                    seen_sks.add(sk)

    return items


def _find_vehicles(ddb: Any, table: str, vid_list: List[str]) -> List[Dict]:
    """GetItem per vehicleId; returns only items that exist."""
    items: List[Dict] = []
    for vid in vid_list:
        resp = ddb.get_item(
            TableName=table,
            Key={"vehicleId": {"S": vid}},
            ProjectionExpression="vehicleId",
        )
        if "Item" in resp:
            items.append(resp["Item"])
    return items


def _first_run_vehicle_check(ddb: Any, stage: str, ids: Dict) -> Tuple[int, int]:
    """(listed vehicles present, present vehicles whose vin is not vehicleId or not listed).

    Review cycle 5 S2: every external find is keyed on the VIN, so a vehicle whose vin moved
    while its vehicleId stayed would make those finds return 0.
    """
    vins = set(ids.get("vins") or [])
    present = drifted = 0
    for vid in ids["vehicle_ids"]:
        resp = ddb.get_item(TableName=_st(stage, "vehicles"), Key={"vehicleId": {"S": vid}},
                            ProjectionExpression="vehicleId,vin")
        if "Item" not in resp:
            continue
        present += 1
        vin = ((resp["Item"].get("vin") or {}).get("S"))
        if vin != vid or vin not in vins:
            drifted += 1
    return present, drifted


def _find_fleet(ddb: Any, table: str) -> List[Dict]:
    """GetItem for the fleet row."""
    resp = ddb.get_item(
        TableName=table,
        Key={"fleetId": {"S": FLEET_ID}},
        ProjectionExpression="fleetId",
    )
    if "Item" in resp:
        return [resp["Item"]]
    return []


# ─── table result dataclass ───────────────────────────────────────────────────
@dataclass
class TableResult:
    key: str
    table: str
    found: int
    total: int
    refused: int
    deleted: int  # 0 in dry-run


# ─── per-table processors ─────────────────────────────────────────────────────

def _process_telemetry(ddb: Any, stage: str, ids: Dict, mode: str) -> TableResult:
    """Process telemetry table.

    W3: the abort-on-refusal property is per-vehicle (not per-table-before-any-delete),
    because rows are queried and deleted vehicle by vehicle.  A guard failure on
    vehicle N stops processing at N and returns; rows for vehicles 0..N-1 that were
    already deleted are not rolled back.  The docstring now reflects this accurately.
    """
    key = "telemetry"
    table = _st(stage, "telemetry")
    tel_ids = _all_tel_ids(ids)   # W1: full 105-ID list
    tel_set = set(tel_ids)

    cp = _cp_load(key) if mode == "apply" else None
    done_ids: Set[str] = set((cp or {}).get("completed_ids", []))
    total_deleted = (cp or {}).get("deleted_count", 0)

    ids_to_process = [v for v in tel_ids if v not in done_ids]
    found = 0
    refused_total = 0

    for vid in ids_to_process:
        items = _find_pk_with_sk(
            ddb, table, "vehicleId", "S", "timestamp", "N",
            [vid], sk_reserved=True,
        )
        key_fn = lambda it: {"vehicleId": it["vehicleId"], "timestamp": it["timestamp"]}
        reqs, refused = _guard_and_build(items, "vehicleId", tel_set, key_fn)

        if refused:
            refused_total += refused
            print(
                f"  [GUARD FAIL] {key}: {refused} items with unexpected vehicleId "
                f"for vehicle {vid[:8]}... — aborting table.",
                file=sys.stderr,
            )
            total = _exact_count(ddb, table, TELEMETRY_PARALLEL_SEGMENTS)
            return TableResult(
                key=key, table=table,
                found=found + len(items),
                total=total, refused=refused_total, deleted=total_deleted,
            )

        found += len(reqs)
        if mode == "apply" and reqs:
            n = _batch_delete(ddb, table, reqs, f"{key}/{vid[:8]}")
            total_deleted += n
            # C3 (checkpoint): save AFTER the delete so a crash during delete
            # re-processes the vehicle rather than silently skipping it.
            done_ids.add(vid)
            _cp_save(key, {"completed_ids": list(done_ids), "deleted_count": total_deleted})

    total = _exact_count(ddb, table, TELEMETRY_PARALLEL_SEGMENTS)
    if mode == "apply":
        _cp_clear(key)
    return TableResult(key=key, table=table, found=found,
                       total=total, refused=refused_total, deleted=total_deleted)


def _process_pk_with_sk_table(
    ddb: Any, stage: str, ids: Dict, mode: str,
    key: str, suffix: str,
    pk_attr: str, pk_type: str,
    sk_attr: str, sk_type: str,
    sk_reserved: bool = False,
) -> TableResult:
    """Generic processor for vehicleId-as-PK tables (dtc_history, service_history).

    W1: uses the full 105-ID list so that extra telemetry IDs with rows here
    are also found and deleted.  W3: abort-on-refusal is per-vehicle (same
    caveat as _process_telemetry).
    """
    table = _st(stage, suffix)
    # W1: full 105-ID list
    vid_list = _all_tel_ids(ids)
    vid_set = set(vid_list)

    cp = _cp_load(key) if mode == "apply" else None
    done_ids: Set[str] = set((cp or {}).get("completed_ids", []))
    total_deleted = (cp or {}).get("deleted_count", 0)

    ids_to_process = [v for v in vid_list if v not in done_ids]
    found = 0
    refused_total = 0

    for vid in ids_to_process:
        items = _find_pk_with_sk(ddb, table, pk_attr, pk_type,
                                  sk_attr, sk_type, [vid], sk_reserved=sk_reserved)
        key_fn = lambda it, _sk=sk_attr: {pk_attr: it[pk_attr], _sk: it[_sk]}
        reqs, refused = _guard_and_build(items, pk_attr, vid_set, key_fn)

        if refused:
            refused_total += refused
            print(f"  [GUARD FAIL] {key}: {refused} items with unexpected vehicleId — aborting.",
                  file=sys.stderr)
            total = _exact_count(ddb, table)
            return TableResult(key=key, table=table, found=found + len(items),
                               total=total, refused=refused_total, deleted=total_deleted)

        found += len(reqs)
        if mode == "apply" and reqs:
            n = _batch_delete(ddb, table, reqs, key)
            total_deleted += n
            done_ids.add(vid)
            _cp_save(key, {"completed_ids": list(done_ids), "deleted_count": total_deleted})

    total = _exact_count(ddb, table)
    if mode == "apply":
        _cp_clear(key)
    return TableResult(key=key, table=table, found=found,
                       total=total, refused=refused_total, deleted=total_deleted)


def _process_gsi_table(
    ddb: Any, stage: str, ids: Dict, mode: str,
    key: str, suffix: str,
    base_pk_attr: str,
) -> TableResult:
    """Generic processor for tables found via vehicleId-index GSI.

    W1: uses the full 105-ID list.
    """
    table = _st(stage, suffix)
    # W1: full 105-ID list
    vid_list = _all_tel_ids(ids)
    vid_set = set(vid_list)

    items = _find_gsi_vehicleid(ddb, table, base_pk_attr, vid_list)
    key_fn = lambda it: {base_pk_attr: it[base_pk_attr]}
    reqs, refused = _guard_and_build(items, "vehicleId", vid_set, key_fn)

    found = len(reqs)
    refused_total = refused
    total = _exact_count(ddb, table)
    deleted = 0

    if refused:
        print(f"  [GUARD FAIL] {key}: {refused} items with unexpected vehicleId — aborting.",
              file=sys.stderr)
    elif mode == "apply" and reqs:
        deleted = _batch_delete(ddb, table, reqs, key)

    return TableResult(key=key, table=table, found=found,
                       total=total, refused=refused_total, deleted=deleted)


def _record_enrollment_drain_start(ddb: Any, stage: str, vehicle_ids: List[str]) -> None:
    """Save the drain checkpoint BEFORE any fleet-enrollment row is deleted (W1).

    Each enrollment REMOVE makes FleetMembershipPublisher look the vehicle up in
    the vehicles table and log "action=unenrolled vin=***<last 6>".  This
    resolves the same VIN the publisher will (vehicles.vin) while the vehicles
    rows still exist, and records the start time and the expected suffixes, so a
    later run can confirm the drain even after a crash.  The earliest start time
    is kept on resume.  Refuses if any vehicle has no usable VIN: the publisher
    would skip it, and its DMS membership would never be revoked.
    """
    table = _st(stage, "vehicles")
    suffixes: Dict[str, str] = {}
    for vid in vehicle_ids:
        resp = ddb.get_item(
            TableName=table,
            Key={"vehicleId": {"S": vid}},
            ProjectionExpression="vin",
        )
        vin = ((resp.get("Item") or {}).get("vin") or {}).get("S", "")
        if len(vin) < 6:
            sys.exit(
                f"[ABORT] fleet_enrollment: vehicle {vid[:8]}... has no usable vin in {table}; "
                f"the publisher could not unenroll it.  No enrollment row deleted."
            )
        suffixes[vid] = vin[-6:]
    cp = _cp_load(DRAIN_CP_KEY) or {}
    vehicles: Dict[str, str] = dict(cp.get("vehicles") or {})
    vehicles.update(suffixes)
    started_at = cp.get("started_at") or time.time()
    _cp_save(DRAIN_CP_KEY, {"started_at": started_at, "vehicles": vehicles})


def _process_fleet_enrollment(ddb: Any, stage: str, ids: Dict, mode: str) -> TableResult:
    """Process fleet-enrollment.

    W2: guard requires BOTH PK fleet in fleet_set AND SK vehicle in vid_set.
    Also finds partner vehicles via vehicleId-index (other-fleet enrollments).
    """
    key = "fleet_enrollment"
    table = _st(stage, "fleet-enrollment")
    fleet_set = {ids["fleet_id"]}
    vid_set = set(ids["vehicle_ids"])  # 48 vehicle IDs only (not extra telemetry UUIDs)

    # W2: pass vid_list so _find_fleet_enrollment also queries vehicleId-index
    items = _find_fleet_enrollment(ddb, table, vid_list=ids["vehicle_ids"])

    def fleet_key_fn(item: Dict) -> Dict:
        return {"PK": item["PK"], "SK": item["SK"]}

    # W2: guard checks both fleet (from fleetId attribute or PK) AND vehicle (from vehicleId attribute or SK)
    def _fleet_enrollment_guard(items: List[Dict]) -> tuple[List[Dict], int]:
        reqs: List[Dict] = []
        refused = 0
        for item in items:
            # W2: derive fleet and vehicle from the actual delete key (PK/SK), not attributes.
            pk_val = (item.get("PK") or {}).get("S", "")
            sk_val = (item.get("SK") or {}).get("S", "")
            fleet_id = pk_val.removeprefix("FLEET#")   # authoritative
            vehicle_id = sk_val.removeprefix("VEHICLE#")  # authoritative

            # If stored attributes are present they must agree with the key;
            # a mismatch means the row is inconsistent — refuse it.
            fleet_from_attr = (item.get("fleetId") or {}).get("S", "")
            vid_from_attr = (item.get("vehicleId") or {}).get("S", "")
            if fleet_from_attr and fleet_from_attr != fleet_id:
                refused += 1
                continue
            if vid_from_attr and vid_from_attr != vehicle_id:
                refused += 1
                continue

            # W2: BOTH PK fleet AND SK vehicle must be on the partner list.
            if fleet_id not in fleet_set or vehicle_id not in vid_set:
                refused += 1
            else:
                reqs.append({"DeleteRequest": {"Key": fleet_key_fn(item)}})
        return reqs, refused

    reqs, refused = _fleet_enrollment_guard(items)
    found = len(reqs)
    total = _exact_count(ddb, table)
    deleted = 0

    if refused:
        print(f"  [GUARD FAIL] {key}: {refused} items with unexpected fleet/vehicle — aborting.",
              file=sys.stderr)
    elif mode == "apply" and reqs:
        # W1: drain checkpoint is saved before the first delete, not after.
        _record_enrollment_drain_start(
            ddb, stage,
            [r["DeleteRequest"]["Key"]["SK"]["S"].removeprefix("VEHICLE#") for r in reqs],
        )
        deleted = _batch_delete(ddb, table, reqs, key)

    return TableResult(key=key, table=table, found=found,
                       total=total, refused=refused, deleted=deleted)


def _process_vehicles(ddb: Any, stage: str, ids: Dict, mode: str) -> TableResult:
    key = "vehicles"
    table = _st(stage, "vehicles")
    vid_list = ids["vehicle_ids"]
    vid_set = set(vid_list)

    items = _find_vehicles(ddb, table, vid_list)
    key_fn = lambda it: {"vehicleId": it["vehicleId"]}
    reqs, refused = _guard_and_build(items, "vehicleId", vid_set, key_fn)

    found = len(reqs)
    total = _exact_count(ddb, table)
    deleted = 0

    if refused:
        print(f"  [GUARD FAIL] {key}: {refused} items with unexpected vehicleId — aborting.",
              file=sys.stderr)
    elif mode == "apply" and reqs:
        deleted = _batch_delete(ddb, table, reqs, key)

    return TableResult(key=key, table=table, found=found,
                       total=total, refused=refused, deleted=deleted)


def _process_fleets(ddb: Any, stage: str, ids: Dict, mode: str) -> TableResult:
    key = "fleets"
    table = _st(stage, "fleets")
    fleet_set = {ids["fleet_id"]}

    items = _find_fleet(ddb, table)
    key_fn = lambda it: {"fleetId": it["fleetId"]}
    reqs, refused = _guard_and_build(items, "fleetId", fleet_set, key_fn)

    found = len(reqs)
    total = _exact_count(ddb, table)
    deleted = 0

    if refused:
        print(f"  [GUARD FAIL] {key}: {refused} items with unexpected fleetId — aborting.",
              file=sys.stderr)
    elif mode == "apply" and reqs:
        deleted = _batch_delete(ddb, table, reqs, key)

    return TableResult(key=key, table=table, found=found,
                       total=total, refused=refused, deleted=deleted)


# ─── collect helpers (W4: split vehicle tables from pre-vehicle tables) ────────

def _collect_pre_vehicle(ddb: Any, stage: str, ids: Dict, mode: str) -> List[TableResult]:
    """All tables except vehicles and fleets (8 tables).

    W4: In apply mode, this runs first.  After it completes, the caller must
    wait for FleetMembershipPublisher to drain before calling _collect_vehicle_tables.
    """
    results: List[TableResult] = []
    results.append(_process_telemetry(ddb, stage, ids, mode))

    for (key, suffix, sk_attr, sk_type, sk_res) in [
        ("dtc_history",    "dtc-history",    "timestamp",   "N", True),
        ("service_history","service-history", "serviceDate", "S", False),
    ]:
        results.append(_process_pk_with_sk_table(
            ddb, stage, ids, mode,
            key=key, suffix=suffix,
            pk_attr="vehicleId", pk_type="S",
            sk_attr=sk_attr, sk_type=sk_type,
            sk_reserved=sk_res,
        ))

    for (key, suffix, base_pk) in [
        ("trips",              "trips",              "tripId"),
        ("safety_events",      "safety-events",      "eventId"),
        ("maintenance_alerts", "maintenance-alerts", "alertId"),
        ("warranty_claims",    "warranty-claims",    "claimId"),
    ]:
        results.append(_process_gsi_table(ddb, stage, ids, mode,
                                           key=key, suffix=suffix,
                                           base_pk_attr=base_pk))

    results.append(_process_fleet_enrollment(ddb, stage, ids, mode))
    return results


def _collect_vehicle_tables(ddb: Any, stage: str, ids: Dict, mode: str) -> List[TableResult]:
    """Vehicles and fleets (2 tables).

    W4: In apply mode, called only after FleetMembershipPublisher has drained.
    """
    return [
        _process_vehicles(ddb, stage, ids, mode),
        _process_fleets(ddb, stage, ids, mode),
    ]


def _collect_all(ddb: Any, stage: str, ids: Dict, mode: str) -> List[TableResult]:
    """All 10 tables (used by dry-run for the summary)."""
    return _collect_pre_vehicle(ddb, stage, ids, mode) + _collect_vehicle_tables(ddb, stage, ids, mode)


# ─── non-partner key baseline ─────────────────────────────────────────────────

def _nk_path(key: str) -> str:
    """Path for the per-table non-partner key JSONL file."""
    return os.path.join(BASELINE_KEYS_DIR, f"{key}.jsonl")


def _save_non_partner_keys(ddb: Any, stage: str, ids: Dict) -> Dict[str, int]:
    """Full-scan every table, save non-partner primary keys, return per-table counts.

    C1: returns key counts so the completion marker can verify them against
    the baseline non-partner counts from the same dry-run pass.
    """
    os.makedirs(BASELINE_KEYS_DIR, exist_ok=True)
    partner_vids: Set[str] = set(ids["vehicle_ids"] + ids["extra_telemetry_ids"])
    partner_fleet: str = ids["fleet_id"]
    key_counts: Dict[str, int] = {}

    # ── vehicleId-as-PK tables ────────────────────────────────────────────
    for (tkey, suffix, sk_attr, sk_type_char) in [
        ("telemetry",      "telemetry",      "timestamp",   "N"),
        ("dtc_history",    "dtc-history",    "timestamp",   "N"),
        ("service_history","service-history","serviceDate", "S"),
    ]:
        table = _st(stage, suffix)
        out_path = _nk_path(tkey)
        written = 0
        with open(out_path, "w") as fh:
            lek = None
            while True:
                kwargs: Dict = {
                    "TableName": table,
                    "ProjectionExpression": f"vehicleId,#{sk_attr}",
                    "ExpressionAttributeNames": {f"#{sk_attr}": sk_attr},
                }
                if lek:
                    kwargs["ExclusiveStartKey"] = lek
                resp = ddb.scan(**kwargs)
                for item in resp.get("Items", []):
                    vid = (item.get("vehicleId") or {}).get("S", "")
                    if vid and vid not in partner_vids:
                        fh.write(json.dumps(item) + "\n")
                        written += 1
                lek = resp.get("LastEvaluatedKey")
                if not lek:
                    break
        key_counts[tkey] = written
        print(f"  baseline keys: {tkey}  {written:,} non-partner rows → {out_path}")

    # ── base-PK tables found via vehicleId-index GSI ──────────────────────
    for (tkey, suffix, base_pk) in [
        ("trips",              "trips",              "tripId"),
        ("safety_events",      "safety-events",      "eventId"),
        ("maintenance_alerts", "maintenance-alerts", "alertId"),
        ("warranty_claims",    "warranty-claims",    "claimId"),
    ]:
        table = _st(stage, suffix)
        out_path = _nk_path(tkey)
        written = 0
        with open(out_path, "w") as fh:
            lek = None
            while True:
                kwargs = {
                    "TableName": table,
                    "ProjectionExpression": f"{base_pk},vehicleId",
                }
                if lek:
                    kwargs["ExclusiveStartKey"] = lek
                resp = ddb.scan(**kwargs)
                for item in resp.get("Items", []):
                    vid = (item.get("vehicleId") or {}).get("S", "")
                    if vid and vid not in partner_vids:
                        fh.write(json.dumps({base_pk: item[base_pk]}) + "\n")
                        written += 1
                lek = resp.get("LastEvaluatedKey")
                if not lek:
                    break
        key_counts[tkey] = written
        print(f"  baseline keys: {tkey}  {written:,} non-partner rows → {out_path}")

    # ── fleet-enrollment ──────────────────────────────────────────────────
    tkey = "fleet_enrollment"
    table = _st(stage, "fleet-enrollment")
    out_path = _nk_path(tkey)
    written = 0
    with open(out_path, "w") as fh:
        lek = None
        while True:
            kwargs = {
                "TableName": table,
                "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
                "ProjectionExpression": "#pk,#sk",
            }
            if lek:
                kwargs["ExclusiveStartKey"] = lek
            resp = ddb.scan(**kwargs)
            for item in resp.get("Items", []):
                pk_val = (item.get("PK") or {}).get("S", "")
                fleet_id_in_pk = pk_val.removeprefix("FLEET#")
                if fleet_id_in_pk != partner_fleet:
                    fh.write(json.dumps({"PK": item["PK"], "SK": item["SK"]}) + "\n")
                    written += 1
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                break
    key_counts[tkey] = written
    print(f"  baseline keys: {tkey}  {written:,} non-partner rows → {out_path}")

    # ── vehicles ──────────────────────────────────────────────────────────
    tkey = "vehicles"
    table = _st(stage, "vehicles")
    out_path = _nk_path(tkey)
    written = 0
    with open(out_path, "w") as fh:
        lek = None
        while True:
            kwargs = {"TableName": table, "ProjectionExpression": "vehicleId"}
            if lek:
                kwargs["ExclusiveStartKey"] = lek
            resp = ddb.scan(**kwargs)
            for item in resp.get("Items", []):
                vid = (item.get("vehicleId") or {}).get("S", "")
                if vid and vid not in partner_vids:
                    fh.write(json.dumps({"vehicleId": item["vehicleId"]}) + "\n")
                    written += 1
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                break
    key_counts[tkey] = written
    print(f"  baseline keys: {tkey}  {written:,} non-partner rows → {out_path}")

    # ── fleets ────────────────────────────────────────────────────────────
    tkey = "fleets"
    table = _st(stage, "fleets")
    out_path = _nk_path(tkey)
    written = 0
    with open(out_path, "w") as fh:
        lek = None
        while True:
            kwargs = {"TableName": table, "ProjectionExpression": "fleetId"}
            if lek:
                kwargs["ExclusiveStartKey"] = lek
            resp = ddb.scan(**kwargs)
            for item in resp.get("Items", []):
                fid = (item.get("fleetId") or {}).get("S", "")
                if fid and fid != partner_fleet:
                    fh.write(json.dumps({"fleetId": item["fleetId"]}) + "\n")
                    written += 1
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                break
    key_counts[tkey] = written
    print(f"  baseline keys: {tkey}  {written:,} non-partner rows → {out_path}")

    return key_counts


def _load_non_partner_keys(key: str) -> List[Dict]:
    """Load non-partner primary keys from a JSONL file."""
    path = _nk_path(key)
    if not os.path.exists(path):
        return []
    keys: List[Dict] = []
    with open(path) as fh:
        for line in fh:
            line = line.strip()
            if line:
                keys.append(json.loads(line))
    return keys


def _verify_non_partner_keys(ddb: Any, key: str, table_name: str,
                              table_pk_attrs: List[str]) -> tuple[int, int]:
    """GetItem every baseline non-partner key; return (checked, missing) counts."""
    keys = _load_non_partner_keys(key)
    missing = 0
    for k in keys:
        item_key = {attr: k[attr] for attr in table_pk_attrs if attr in k}
        resp = ddb.get_item(TableName=table_name, Key=item_key,
                            ProjectionExpression=table_pk_attrs[0])
        if "Item" not in resp:
            missing += 1
    return len(keys), missing


# ─── C2: fresh full-table scan verify ─────────────────────────────────────────

def _verify_scan_partner_rows(ddb: Any, stage: str, ids: Dict) -> Dict[str, int]:
    """Full Scan of each of the 10 tables; count items whose key is on the partner list.

    C2: verify (a) uses a fresh Scan (not targeted queries) so it catches rows
    that the find path could not reach.  Zero matches for all tables is PASS.

    Returns {table_key: partner_row_count}.
    """
    all_vids: Set[str] = set(ids["vehicle_ids"] + ids["extra_telemetry_ids"])
    fleet_id: str = ids["fleet_id"]
    counts: Dict[str, int] = {}

    # vehicleId-as-PK tables
    for (tkey, suffix) in [
        ("telemetry",      "telemetry"),
        ("dtc_history",    "dtc-history"),
        ("service_history","service-history"),
    ]:
        table = _st(stage, suffix)
        count = 0
        lek = None
        while True:
            kwargs: Dict = {"TableName": table, "ProjectionExpression": "vehicleId"}
            if lek:
                kwargs["ExclusiveStartKey"] = lek
            resp = ddb.scan(**kwargs)
            for item in resp.get("Items", []):
                if (item.get("vehicleId") or {}).get("S", "") in all_vids:
                    count += 1
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                break
        counts[tkey] = count

    # GSI tables (vehicleId is a stored attribute)
    for (tkey, suffix) in [
        ("trips",              "trips"),
        ("safety_events",      "safety-events"),
        ("maintenance_alerts", "maintenance-alerts"),
        ("warranty_claims",    "warranty-claims"),
    ]:
        table = _st(stage, suffix)
        count = 0
        lek = None
        while True:
            kwargs = {"TableName": table, "ProjectionExpression": "vehicleId"}
            if lek:
                kwargs["ExclusiveStartKey"] = lek
            resp = ddb.scan(**kwargs)
            for item in resp.get("Items", []):
                if (item.get("vehicleId") or {}).get("S", "") in all_vids:
                    count += 1
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                break
        counts[tkey] = count

    # fleet-enrollment: check PK fleet OR SK vehicle (C2)
    tkey = "fleet_enrollment"
    table = _st(stage, "fleet-enrollment")
    count = 0
    lek = None
    while True:
        kwargs = {
            "TableName": table,
            "ExpressionAttributeNames": {"#pk": "PK", "#sk": "SK"},
            "ProjectionExpression": "#pk,#sk",
        }
        if lek:
            kwargs["ExclusiveStartKey"] = lek
        resp = ddb.scan(**kwargs)
        for item in resp.get("Items", []):
            pk_val = (item.get("PK") or {}).get("S", "")
            sk_val = (item.get("SK") or {}).get("S", "")
            enrolled_fleet = pk_val.removeprefix("FLEET#")
            enrolled_vehicle = sk_val.removeprefix("VEHICLE#")
            if enrolled_fleet == fleet_id or enrolled_vehicle in all_vids:
                count += 1
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
    counts[tkey] = count

    # vehicles
    tkey = "vehicles"
    table = _st(stage, "vehicles")
    count = 0
    lek = None
    while True:
        kwargs = {"TableName": table, "ProjectionExpression": "vehicleId"}
        if lek:
            kwargs["ExclusiveStartKey"] = lek
        resp = ddb.scan(**kwargs)
        for item in resp.get("Items", []):
            if (item.get("vehicleId") or {}).get("S", "") in all_vids:
                count += 1
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
    counts[tkey] = count

    # fleets
    tkey = "fleets"
    table = _st(stage, "fleets")
    count = 0
    lek = None
    while True:
        kwargs = {"TableName": table, "ProjectionExpression": "fleetId"}
        if lek:
            kwargs["ExclusiveStartKey"] = lek
        resp = ddb.scan(**kwargs)
        for item in resp.get("Items", []):
            if (item.get("fleetId") or {}).get("S", "") == fleet_id:
                count += 1
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
    counts[tkey] = count

    return counts


# ═══ Scope extension (2026-10-02, "clear them all"): partner rows outside CMS ═══
#
# Same explicit list (the 48 VINs in PARTNER_IDS_PATH), never carmaker names.  Order inside
# --apply, after the CMS vehicles and fleets: DMS fleet membership, DMS repair orders, the
# DMS lake (Iceberg rows and raw stream files), CVX findings.  See the issue's decisions.md.

LAKE_REGION = "us-east-1"
EXT_KEYS = ("dms_fleet_membership", "dms_repair_orders", "dms_ro_rollups",
            "dms_lake_repair_orders", "dms_raw_files", "cvx_findings")
FM_DRAIN_TIMEOUT_DEFAULT = 300
RAW_TOMBSTONE_TIMEOUT_DEFAULT = 1200
EXT_POLL_SECONDS = 15
CVX_RECREATE_WINDOW_SECONDS = 600  # two Tier 2 diagnostics cycles
ATHENA_TIMEOUT_SECONDS = 600
BACKUP_NAME_MARK = "oem1-removal"
_VIN_RE = re.compile(r"^[A-HJ-NPR-Z0-9]{17}$")
_ATHENA_OPS = frozenset({"StartQueryExecution", "GetQueryExecution", "GetQueryResults",
                         "GetWorkGroup"})


class AthenaStatementRefused(RuntimeError):
    """Raised before an Athena call or statement the run is not allowed to make."""


class PartnerMentionOutsideVinField(RuntimeError):
    """A raw record names a partner VIN somewhere other than its vehicle_vin field."""


@dataclass
class ExtClients:
    """Clients for the surfaces outside CMS (DynamoDB is the shared us-west-2 client)."""
    s3: Any
    lam: Any
    pipes: Any
    athena: Any


def _fm_table(stage: str) -> str:
    return f"dms-{stage}-fleet-membership"


def _ro_table(stage: str) -> str:
    return f"dms-{stage}-repair-orders"


def _rollup_table(stage: str) -> str:
    return f"dms-{stage}-ro-rollups"


def _findings_table(stage: str) -> str:
    return f"vsa-{stage}-avx-findings"


def _lake_table(stage: str) -> str:
    return f"dms_{stage}.repair_orders"


def _athena_workgroup(stage: str) -> str:
    return f"dms-{stage}-analytics"


def _raw_prefixes(stage: str) -> Dict[str, str]:
    """Raw stream prefixes that can hold partner records → their record kind."""
    return {f"dms-{stage}-repair-orders/": "ro", f"dms-{stage}-fleet-membership/": "fm"}


def _validated_vins(ids: Dict) -> List[str]:
    """The 48 partner VINs, each checked against the VIN alphabet before any use in SQL."""
    vins = sorted(ids.get("vins") or [])
    bad = [v for v in vins if not _VIN_RE.match(v)]
    if len(vins) != EXPECTED_VEHICLE_COUNT or len(set(vins)) != len(vins) or bad:
        sys.exit(f"[ABORT] partner list must hold {EXPECTED_VEHICLE_COUNT} distinct 17-character "
                 f"VINs; {len(bad)} malformed.")
    return vins


def _vin_sql_list(vins: List[str]) -> str:
    """SQL literal list; every value has already matched _VIN_RE (no quotes possible)."""
    for v in vins:
        if not _VIN_RE.match(v):
            raise ValueError("refusing to put an unvalidated value into SQL")
    return ", ".join(f"'{v}'" for v in vins)


def _lake_delete_sql(stage: str, vins: List[str]) -> str:
    return f"DELETE FROM {_lake_table(stage)} WHERE vehicle_vin IN ({_vin_sql_list(vins)})"


def install_athena_guard(athena: Any, allowed_delete: Optional[str] = None) -> None:
    """Allow only the Athena calls this script needs, and only SELECT statements.

    ``allowed_delete`` (apply only) is the one DELETE statement that may also run, compared
    by exact string.
    """
    def _ops(model, **_):
        if model.name not in _ATHENA_OPS:
            raise AthenaStatementRefused(f"refused athena:{model.name}")

    def _sql(params, **_):
        sql = params.get("QueryString", "")
        if sql.lstrip().upper().startswith(("SELECT ", "WITH ")):
            return
        if allowed_delete is not None and sql == allowed_delete:
            return
        raise AthenaStatementRefused("refused a non-SELECT Athena statement")

    # "before-call.*.*" + register_first: a handler on the narrower "before-call.athena.*"
    # runs after any generic before-call handler that returns a response (seen with
    # botocore's Stubber), so the narrow name could be bypassed.
    athena.meta.events.register_first("before-call.*.*", _ops, unique_id="oem1-athena-ops")
    athena.meta.events.register_first("before-parameter-build.athena.StartQueryExecution", _sql,
                                      unique_id="oem1-athena-sql")


def _athena_query(athena: Any, sql: str, workgroup: str,
                  poll: float = 2, timeout: int = ATHENA_TIMEOUT_SECONDS) -> List[List[Optional[str]]]:
    """Run one statement and return its data rows (header dropped)."""
    qid = athena.start_query_execution(QueryString=sql, WorkGroup=workgroup)["QueryExecutionId"]
    deadline = time.time() + timeout
    while True:
        status = athena.get_query_execution(QueryExecutionId=qid)["QueryExecution"]["Status"]
        state = status["State"]
        if state == "SUCCEEDED":
            break
        if state in ("FAILED", "CANCELLED"):
            raise RuntimeError(f"Athena {state}: {status.get('StateChangeReason', '')[:300]}")
        if time.time() >= deadline:
            raise RuntimeError(f"Athena query {qid} did not finish in {timeout}s")
        time.sleep(poll)
    rows: List[List[Optional[str]]] = []
    kwargs: Dict = {"QueryExecutionId": qid}
    first = True
    while True:
        resp = athena.get_query_results(**kwargs)
        page = [[c.get("VarCharValue") for c in r["Data"]] for r in resp["ResultSet"]["Rows"]]
        rows.extend(page[1:] if first else page)
        first = False
        token = resp.get("NextToken")
        if not token:
            return rows
        kwargs["NextToken"] = token


def _lake_counts(athena: Any, stage: str, vins: List[str]) -> Tuple[int, int]:
    """(partner rows, non-partner rows) in the lake table."""
    rows = _athena_query(athena, f"SELECT count_if(vehicle_vin IN ({_vin_sql_list(vins)})), "
                                 f"count(*) FROM {_lake_table(stage)}", _athena_workgroup(stage))
    partner, total = int(rows[0][0]), int(rows[0][1])
    return partner, total - partner


def _lake_snapshot(athena: Any, stage: str) -> str:
    db, table = _lake_table(stage).split(".")
    rows = _athena_query(athena, f'SELECT snapshot_id FROM "{db}"."{table}$snapshots" '
                                 f"ORDER BY committed_at DESC LIMIT 1", _athena_workgroup(stage))
    return rows[0][0] if rows else ""


# ── DynamoDB surfaces ─────────────────────────────────────────────────────────

def _find_fm(ddb: Any, stage: str, vins: List[str]) -> List[Dict]:
    items: List[Dict] = []
    for vin in vins:
        items.extend(_paginate_query(
            ddb, TableName=_fm_table(stage),
            KeyConditionExpression="vehicle_vin = :v",
            ExpressionAttributeValues={":v": {"S": vin}},
            ProjectionExpression="vehicle_vin,fleet_id"))
    return items


def _process_ext_fm(ddb: Any, stage: str, ids: Dict, mode: str,
                    timeout: int = FM_DRAIN_TIMEOUT_DEFAULT,
                    poll: int = EXT_POLL_SECONDS) -> TableResult:
    """DMS fleet membership: expected to clear through FleetMembershipPublisher.

    Apply waits up to ``timeout`` for the projection to drop the partner rows, then deletes
    any residue by (vehicle_vin, fleet_id).  A listed VIN in any other fleet is refused and
    nothing is deleted.
    """
    key, table = "dms_fleet_membership", _fm_table(stage)
    vins = _validated_vins(ids)
    vin_set, fleet = set(vins), ids["fleet_id"]
    items = _find_fm(ddb, stage, vins)
    if mode == "apply" and items:
        deadline = time.time() + timeout
        while items and time.time() < deadline:
            print(f"  {key}: {len(items)} partner rows still present; waiting for the publisher ...")
            time.sleep(poll)
            items = _find_fm(ddb, stage, vins)
    reqs: List[Dict] = []
    refused = 0
    for it in items:
        vin = (it.get("vehicle_vin") or {}).get("S", "")
        fid = (it.get("fleet_id") or {}).get("S", "")
        if vin in vin_set and fid == fleet:
            reqs.append({"DeleteRequest": {"Key": {"vehicle_vin": {"S": vin},
                                                   "fleet_id": {"S": fid}}}})
        else:
            refused += 1
    total = _exact_count(ddb, table)
    deleted = 0
    if refused:
        print(f"  [GUARD FAIL] {key}: {refused} rows for a listed VIN in another fleet — aborting.",
              file=sys.stderr)
    elif mode == "apply" and reqs:
        print(f"  {key}: deleting {len(reqs)} residue rows the publisher did not clear.")
        deleted = _batch_delete(ddb, table, reqs, key)
    return TableResult(key=key, table=table, found=len(reqs), total=total,
                       refused=refused, deleted=deleted)


def _find_ro(ddb: Any, stage: str, vins: List[str]) -> List[Dict]:
    items: List[Dict] = []
    for vin in vins:
        items.extend(_paginate_query(
            ddb, TableName=_ro_table(stage), IndexName="vin-index",
            KeyConditionExpression="vehicle_vin = :v",
            ExpressionAttributeValues={":v": {"S": vin}},
            ProjectionExpression="ro_id,vehicle_vin"))
    return items


def _process_ext_ro(ddb: Any, stage: str, ids: Dict, mode: str) -> TableResult:
    """DMS repair orders: found through vin-index, deleted by ro_id; one mismatch aborts."""
    key, table = "dms_repair_orders", _ro_table(stage)
    vins = _validated_vins(ids)
    items = _find_ro(ddb, stage, vins)
    reqs, refused = _guard_and_build(items, "vehicle_vin", set(vins),
                                     lambda it: {"ro_id": it["ro_id"]})
    total = _exact_count(ddb, table)
    deleted = 0
    if refused:
        print(f"  [GUARD FAIL] {key}: {refused} items with unexpected vehicle_vin — aborting.",
              file=sys.stderr)
    elif mode == "apply" and reqs:
        deleted = _batch_delete(ddb, table, reqs, key)
    return TableResult(key=key, table=table, found=len(reqs), total=total,
                       refused=refused, deleted=deleted)


def _excludes_remove(pattern: Dict) -> bool:
    names = pattern.get("eventName")
    return (isinstance(names, list) and bool(names)
            and all(isinstance(n, str) for n in names) and "REMOVE" not in names)


def _check_findings_consumers(ddb: Any, lam: Any, pipes: Any, stage: str) -> str:
    """Exit unless every consumer of the findings stream filters out REMOVE records."""
    arn = ddb.describe_table(TableName=_findings_table(stage))["Table"].get("LatestStreamArn")
    if not arn:
        return "no stream"
    mappings: List[Dict] = []
    kwargs: Dict = {"EventSourceArn": arn}
    while True:
        resp = lam.list_event_source_mappings(**kwargs)
        mappings.extend(resp.get("EventSourceMappings") or [])
        if not resp.get("NextMarker"):
            break
        kwargs["Marker"] = resp["NextMarker"]
    for m in mappings:
        filters = (m.get("FilterCriteria") or {}).get("Filters") or []
        patterns = [json.loads(f.get("Pattern") or "{}") for f in filters]
        if not patterns or not all(_excludes_remove(p) for p in patterns):
            sys.exit(f"[ABORT] {m.get('FunctionArn', '?')} consumes the findings stream without "
                     f"filtering out REMOVE; deleting findings would reach it.")
    if pipes.list_pipes(SourcePrefix=arn).get("Pipes"):
        sys.exit("[ABORT] an EventBridge Pipe reads the findings stream; check it before deleting.")
    return f"{len(mappings)} consumer(s), all filter out REMOVE"


def _fresh_backup(ddb: Any, table: str, timeout: int = 600, poll: int = 5) -> str:
    """Take an on-demand backup and wait until it is AVAILABLE."""
    stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
    arn = ddb.create_backup(TableName=table,
                            BackupName=f"{BACKUP_NAME_MARK}-{table}-{stamp}")["BackupDetails"]["BackupArn"]
    deadline = time.time() + timeout
    while True:
        status = ddb.describe_backup(BackupArn=arn)["BackupDescription"]["BackupDetails"]["BackupStatus"]
        if status == "AVAILABLE":
            return arn
        if time.time() >= deadline:
            sys.exit(f"[ABORT] backup of {table} not AVAILABLE after {timeout}s — nothing deleted.")
        time.sleep(poll)


def _find_findings(ddb: Any, stage: str, vins: List[str]) -> List[Dict]:
    """Findings for the listed vehicles via by_vin and by_vehicle (partner vehicleId == VIN),
    de-duplicated by finding_id (review cycle 4 S3)."""
    seen: Dict[str, Dict] = {}
    for index, attr in (("by_vin", "vin"), ("by_vehicle", "vehicle_id")):
        for vin in vins:
            for it in _paginate_query(
                    ddb, TableName=_findings_table(stage), IndexName=index,
                    KeyConditionExpression=f"{attr} = :v",
                    ExpressionAttributeValues={":v": {"S": vin}},
                    ExpressionAttributeNames={"#s": "scope"},
                    ProjectionExpression="finding_id,vin,vehicle_id,#s"):
                seen.setdefault(it["finding_id"]["S"], it)
    return list(seen.values())


def _process_ext_findings(ddb: Any, ext: ExtClients, stage: str, ids: Dict,
                          mode: str) -> TableResult:
    """CVX findings: consumer check, fresh backup, then delete by finding_id.

    Guard: ``vin`` on the list, and ``scope.vin`` (where present) equal to it.
    """
    key, table = "cvx_findings", _findings_table(stage)
    vins = _validated_vins(ids)
    vin_set = set(vins)
    print(f"  {key}: stream consumers: {_check_findings_consumers(ddb, ext.lam, ext.pipes, stage)}")
    items = _find_findings(ddb, stage, vins)
    reqs: List[Dict] = []
    refused = 0
    for it in items:
        vin = (it.get("vin") or {}).get("S")
        vehicle_id = (it.get("vehicle_id") or {}).get("S")
        scope_vin = ((it.get("scope") or {}).get("M") or {}).get("vin", {}).get("S")
        ids_present = [x for x in (vin, vehicle_id, scope_vin) if x is not None]
        if ids_present and all(x in vin_set for x in ids_present) and len(set(ids_present)) == 1:
            reqs.append({"DeleteRequest": {"Key": {"finding_id": it["finding_id"]}}})
        else:
            refused += 1
    total = _exact_count(ddb, table)
    deleted = 0
    if refused:
        print(f"  [GUARD FAIL] {key}: {refused} findings with inconsistent vin — aborting.",
              file=sys.stderr)
    elif mode == "apply" and reqs:
        print(f"  {key}: fresh backup {_fresh_backup(ddb, table).rsplit('/', 1)[-1]}")
        deleted = _batch_delete(ddb, table, reqs, key)
        _cp_save("ext_cvx", {"deleted_at": time.time(), "deleted": deleted})
    return TableResult(key=key, table=table, found=len(reqs), total=total,
                       refused=refused, deleted=deleted)


def _scan_mentions(ddb: Any, table: str, vins: Set[str]) -> Tuple[int, int]:
    """(rows naming a partner VIN anywhere, total rows) by full scan."""
    hits = total = 0
    for item in _paginate_scan(ddb, TableName=table):
        total += 1
        blob = json.dumps(item)
        if any(v in blob for v in vins):
            hits += 1
    return hits, total


# ── raw stream files (DMS export bucket) ──────────────────────────────────────

def _export_bucket(s3: Any, stage: str) -> str:
    """The one DMS export bucket for the stage, which must have versioning Enabled."""
    prefix = f"dms-{stage}-export-{REGION}-"
    names = [b["Name"] for b in s3.list_buckets().get("Buckets", [])
             if b["Name"].startswith(prefix)]
    if len(names) != 1:
        sys.exit(f"[ABORT] expected one bucket named {prefix}<account>, found {len(names)}.")
    if s3.get_bucket_versioning(Bucket=names[0]).get("Status") != "Enabled":
        sys.exit(f"[ABORT] {names[0]} is not versioned; a rewrite would leave no backup.")
    return names[0]


def _all_raw_prefixes(s3: Any, bucket: str) -> List[str]:
    """Every top-level prefix in the export bucket (verify and the dry run read them all)."""
    return sorted({o["Key"].split("/", 1)[0] + "/"
                   for o in _list_objects(s3, bucket, "") if "/" in o["Key"]})


def _list_objects(s3: Any, bucket: str, prefix: str) -> List[Dict]:
    objs: List[Dict] = []
    kwargs: Dict = {"Bucket": bucket, "Prefix": prefix}
    while True:
        resp = s3.list_objects_v2(**kwargs)
        objs.extend(resp.get("Contents") or [])
        if not resp.get("IsTruncated"):
            return objs
        kwargs["ContinuationToken"] = resp["NextContinuationToken"]


def split_partner_lines(body: bytes, vins: Set[str]) -> Tuple[bytes, List[Dict], int]:
    """Drop the records whose ``vehicle_vin`` is on the list; keep every other line as-is.

    Returns (new body, removed records, kept record count).  The body stays gzip if it was
    gzip.  Raises PartnerMentionOutsideVinField if a line names a partner VIN but its
    vehicle_vin is not on the list: that line cannot be classified safely.
    """
    gz = body[:2] == b"\x1f\x8b"
    data = gzip.decompress(body) if gz else body
    kept: List[bytes] = []
    removed: List[Dict] = []
    kept_records = 0
    encoded = [v.encode() for v in vins]
    for line in data.split(b"\n"):
        if not line.strip() or not any(v in line for v in encoded):
            kept.append(line)
            kept_records += bool(line.strip())
            continue
        rec = json.loads(line)
        if rec.get("vehicle_vin") not in vins:
            raise PartnerMentionOutsideVinField("a record names a partner VIN outside vehicle_vin")
        removed.append(rec)
    new = b"\n".join(kept)
    return (gzip.compress(new, mtime=0) if gz else new), removed, kept_records


def _tombstone_key(kind: str, rec: Dict) -> str:
    if kind == "ro":
        return str(rec.get("ro_id"))
    return f"{rec.get('vehicle_vin')}|{rec.get('fleet_id')}"


def _scan_raw(s3: Any, bucket: str, stage: str, vins: Set[str],
              prefixes: Optional[List[str]] = None) -> Dict[str, Dict]:
    """Per prefix: files, records, partner files/records, REMOVE keys and objects to rewrite."""
    kinds = _raw_prefixes(stage)
    out: Dict[str, Dict] = {}
    for prefix in prefixes if prefixes is not None else list(kinds):
        p = {"files": 0, "records": 0, "partner_files": 0, "partner_records": 0,
             "non_partner_records": 0, "remove_keys": [], "partner_objects": []}
        for obj in _list_objects(s3, bucket, prefix):
            body = s3.get_object(Bucket=bucket, Key=obj["Key"])["Body"].read()
            _new, removed, kept = split_partner_lines(body, vins)
            p["files"] += 1
            p["records"] += kept + len(removed)
            p["non_partner_records"] += kept
            if removed:
                p["partner_files"] += 1
                p["partner_records"] += len(removed)
                p["partner_objects"].append(obj["Key"])
                kind = kinds.get(prefix, "ro")
                p["remove_keys"].extend(_tombstone_key(kind, r) for r in removed
                                        if r.get("_change_kind") == "REMOVE")
        out[prefix] = p
    return out


def _rewrite_raw_object(s3: Any, bucket: str, key: str, vins: Set[str],
                        before_put: Optional[Callable[[List[Dict]], None]] = None) -> Dict:
    """Rewrite one object without its partner lines; verify the result byte-for-byte.

    ``before_put`` receives the removed records before the PUT, so the caller can record
    them first (review cycle 4 W1): a crash after the PUT then still leaves a resumable run.
    """
    head = s3.get_object(Bucket=bucket, Key=key)
    body = head["Body"].read()
    new, removed, kept = split_partner_lines(body, vins)
    if not removed:
        return {"removed": 0}
    if before_put is not None:
        before_put(removed)
    put_kwargs: Dict = {"Bucket": bucket, "Key": key, "Body": new, "IfMatch": head["ETag"],
                        "ContentType": head.get("ContentType") or "application/octet-stream"}
    if head.get("ContentEncoding"):
        put_kwargs["ContentEncoding"] = head["ContentEncoding"]
    put = s3.put_object(**put_kwargs)
    after = s3.get_object(Bucket=bucket, Key=key)
    after_body = after["Body"].read()
    if after_body != new or split_partner_lines(after_body, vins)[1]:
        sys.exit(f"[ABORT] rewrite of {key} did not read back as written — stop and inspect.")
    return {"removed": len(removed), "kept": kept, "old_version": head.get("VersionId"),
            "new_version": put.get("VersionId")}


def _process_ext_raw(s3: Any, stage: str, ids: Dict, ext_baseline: Dict,
                     timeout: int = RAW_TOMBSTONE_TIMEOUT_DEFAULT,
                     poll: int = EXT_POLL_SECONDS) -> TableResult:
    """Apply: wait for the REMOVE records of every deleted partner row, then strip all
    partner records from the raw prefixes.  Resumable through the ``ext_raw`` checkpoint."""
    vins = set(_validated_vins(ids))
    bucket = _export_bucket(s3, stage)
    kinds = _raw_prefixes(stage)
    expected = {
        p: set(ext_baseline["dms_repair_orders"]["partner_ro_ids"]) if k == "ro"
        else {f"{v}|{f}" for v, f in ext_baseline["dms_fleet_membership"]["partner_keys"]}
        for p, k in kinds.items()}
    cp = _cp_load("ext_raw") or {"stripped_remove_keys": {}, "objects": {}}
    deadline = time.time() + timeout
    while True:
        scan = _scan_raw(s3, bucket, stage, vins)
        missing = {p: expected[p] - set(scan[p]["remove_keys"])
                   - set(cp["stripped_remove_keys"].get(p, [])) for p in kinds}
        outstanding = sum(len(m) for m in missing.values())
        if not outstanding:
            break
        if time.time() >= deadline:
            sys.exit(f"[ABORT] {outstanding} REMOVE records have not reached the raw prefixes "
                     f"after {timeout}s; nothing rewritten.  Re-run --apply to resume.")
        print(f"  dms_raw_files: waiting for {outstanding} REMOVE records from Firehose ...")
        time.sleep(poll)
    removed_total = 0
    for prefix in kinds:
        for key in scan[prefix]["partner_objects"]:
            def _record(removed: List[Dict], _p: str = prefix) -> None:
                stripped = cp["stripped_remove_keys"].setdefault(_p, [])
                stripped.extend(_tombstone_key(kinds[_p], r) for r in removed
                                if r.get("_change_kind") == "REMOVE")
                _cp_save("ext_raw", cp)
            rec = _rewrite_raw_object(s3, bucket, key, vins, before_put=_record)
            removed_total += rec["removed"]
            cp["objects"][key] = rec
            _cp_save("ext_raw", cp)
    after = _scan_raw(s3, bucket, stage, vins)
    left = sum(p["partner_records"] for p in after.values())
    if left:
        sys.exit(f"[ABORT] {left} partner records remain in the raw prefixes after the rewrite.")
    return TableResult(key="dms_raw_files", table=bucket, found=removed_total,
                       total=sum(p["records"] for p in after.values()) + removed_total,
                       refused=0, deleted=removed_total)


def _process_ext_lake(athena: Any, stage: str, ids: Dict) -> TableResult:
    """Apply: Athena DELETE by list, checked before and after; resumable via ``ext_lake``."""
    vins = _validated_vins(ids)
    partner, non_partner = _lake_counts(athena, stage, vins)
    cp = _cp_load("ext_lake") or {}
    if partner:
        snapshot = _lake_snapshot(athena, stage)
        if not snapshot:
            sys.exit("[ABORT] lake: no current Iceberg snapshot id — no rollback point; "
                     "nothing deleted.")
        if not cp.get("pre_delete_snapshot_id"):  # keep the earliest (review cycle 4 S5)
            _cp_save("ext_lake", {"pre_delete_snapshot_id": snapshot, "partner": partner,
                                  "non_partner": non_partner})
        print(f"  dms_lake_repair_orders: deleting {partner} rows (rollback snapshot {snapshot}).")
        _athena_query(athena, _lake_delete_sql(stage, vins), _athena_workgroup(stage))
        after_partner, after_non = _lake_counts(athena, stage, vins)
        # Non-partner rows may grow (a fixed MERGE committing meanwhile), never shrink.
        if after_partner or after_non < non_partner:
            sys.exit(f"[ABORT] lake DELETE left {after_partner} partner rows and moved "
                     f"non-partner rows {non_partner} → {after_non} — stop and inspect.")
        print(f"  dms_lake_repair_orders: deleted; non-partner {non_partner} → {after_non}.")
        deleted = partner
    else:
        deleted = 0
        print(f"  dms_lake_repair_orders: no partner rows (earlier run: {cp or 'none'}).")
    return TableResult(key="dms_lake_repair_orders", table=_lake_table(stage), found=partner,
                       total=partner + non_partner, refused=0, deleted=deleted)


# ── dry run, preflight, apply, verify for the external surfaces ──────────────

def _ext_dry_run(ddb: Any, ext: ExtClients, stage: str, ids: Dict) -> Dict:
    """Read-only inventory of every external surface; the result is the external baseline."""
    vins = _validated_vins(ids)
    vin_set = set(vins)
    fm = _process_ext_fm(ddb, stage, ids, mode="dry")
    fm_items = _find_fm(ddb, stage, vins)
    ro = _process_ext_ro(ddb, stage, ids, mode="dry")
    ro_partner = sorted({it["ro_id"]["S"] for it in _find_ro(ddb, stage, vins)})
    ro_non = sorted(it["ro_id"]["S"] for it in _paginate_scan(
        ddb, TableName=_ro_table(stage), ProjectionExpression="ro_id,vehicle_vin")
        if (it.get("vehicle_vin") or {}).get("S") not in vin_set)
    rollup_hits, rollup_rows = _scan_mentions(ddb, _rollup_table(stage), vin_set)
    findings = _process_ext_findings(ddb, ext, stage, ids, mode="dry")
    lake_partner, lake_non = _lake_counts(ext.athena, stage, vins)
    snapshot = _lake_snapshot(ext.athena, stage)
    _ext_preflight(ddb, ext, stage, ids)  # the same reads --apply makes before any delete
    bucket = _export_bucket(ext.s3, stage)
    raw = _scan_raw(ext.s3, bucket, stage, vin_set, prefixes=_all_raw_prefixes(ext.s3, bucket))
    results = [fm, ro, findings]
    for r in results:
        print(f"  {r.key:<24} partner {r.found:>6,}  total {r.total:>7,}  refused {r.refused}")
    print(f"  {'dms_ro_rollups':<24} rows naming a partner VIN {rollup_hits} of {rollup_rows}")
    print(f"  {'dms_lake_repair_orders':<24} partner {lake_partner:>6,}  total {lake_partner + lake_non:>7,}"
          f"  snapshot {snapshot or 'NONE'}")
    for prefix, p in raw.items():
        print(f"  raw {prefix:<34} partner records {p['partner_records']:>5,} in "
              f"{p['partner_files']} of {p['files']} files ({p['records']:,} records)")
    return {
        "refused": sum(r.refused for r in results),
        "dms_fleet_membership": {
            "partner": fm.found, "non_partner": fm.total - fm.found,
            "partner_keys": sorted([it["vehicle_vin"]["S"], it["fleet_id"]["S"]] for it in fm_items)},
        "dms_repair_orders": {"partner": ro.found, "non_partner": ro.total - ro.found,
                              "partner_ro_ids": ro_partner, "non_partner_ro_ids": ro_non},
        "dms_ro_rollups": {"rows": rollup_rows, "rows_naming_partner": rollup_hits},
        "dms_lake_repair_orders": {"partner": lake_partner, "non_partner": lake_non,
                                   "snapshot_id": snapshot},
        "dms_raw_files": {"bucket": bucket, "prefixes": {
            p: {k: v for k, v in d.items() if k not in ("remove_keys", "partner_objects")}
            for p, d in raw.items()}},
        "cvx_findings": {"partner": findings.found, "non_partner": findings.total - findings.found},
    }


def _ext_preflight(ddb: Any, ext: ExtClients, stage: str, ids: Dict) -> None:
    """Before any delete: backups, export bucket versioning, workgroup, findings consumers."""
    _validated_vins(ids)
    tables = [_st(stage, s) for s in ("telemetry", "dtc-history", "service-history", "trips",
                                      "safety-events", "maintenance-alerts", "warranty-claims",
                                      "fleet-enrollment", "vehicles", "fleets")]
    tables += [_fm_table(stage), _ro_table(stage), _findings_table(stage)]
    missing = []
    for table in tables:
        found = False
        kwargs: Dict = {"TableName": table, "BackupType": "USER"}
        while not found:
            resp = ddb.list_backups(**kwargs)
            found = any(BACKUP_NAME_MARK in b.get("BackupName", "") and
                        b.get("BackupStatus") == "AVAILABLE"
                        for b in resp.get("BackupSummaries") or [])
            if not resp.get("LastEvaluatedBackupArn"):
                break
            kwargs["ExclusiveStartBackupArn"] = resp["LastEvaluatedBackupArn"]
        if not found:
            missing.append(table)
    if missing:
        sys.exit(f"[ABORT] no AVAILABLE on-demand backup named *{BACKUP_NAME_MARK}* for {missing}.")
    _export_bucket(ext.s3, stage)
    wg = ext.athena.get_work_group(WorkGroup=_athena_workgroup(stage))["WorkGroup"]
    if wg.get("State") != "ENABLED":
        sys.exit(f"[ABORT] Athena workgroup {_athena_workgroup(stage)} is not ENABLED.")
    _check_findings_consumers(ddb, ext.lam, ext.pipes, stage)
    print(f"[preflight] External checks OK: {len(tables)} backups, versioned export bucket, "
          f"workgroup, findings consumers.")


def _ext_apply(ddb: Any, ext: ExtClients, stage: str, ids: Dict, ext_baseline: Dict,
               fm_timeout: int, raw_timeout: int, poll: int) -> List[TableResult]:
    """The five external steps, in order; any refusal stops before the next step.

    Raw before lake (review cycle 4 W2): once the raw prefixes hold no partner record, a
    working MERGE has nothing to re-insert, so the Iceberg DELETE that follows sticks.
    """
    results: List[TableResult] = []
    for step in ("fm", "ro", "raw", "lake", "cvx"):
        if step == "fm":
            r = _process_ext_fm(ddb, stage, ids, mode="apply", timeout=fm_timeout, poll=poll)
        elif step == "ro":
            r = _process_ext_ro(ddb, stage, ids, mode="apply")
        elif step == "lake":
            r = _process_ext_lake(ext.athena, stage, ids)
        elif step == "raw":
            r = _process_ext_raw(ext.s3, stage, ids, ext_baseline, timeout=raw_timeout, poll=poll)
        else:
            r = _process_ext_findings(ddb, ext, stage, ids, mode="apply")
        results.append(r)
        if r.refused:
            sys.exit(f"[ABORT] guard failure on {r.key}; later external steps NOT run.")
    return results


def _ext_verify(ddb: Any, ext: ExtClients, stage: str, ids: Dict, ext_baseline: Dict) -> List[str]:
    """Return the external surfaces that fail; prints one line per check."""
    vins = _validated_vins(ids)
    vin_set = set(vins)
    fails: List[str] = []

    def check(name: str, ok: bool, detail: str) -> None:
        print(f"  {name:<28} {'✓' if ok else '✗'}  {detail}")
        if not ok:
            fails.append(name)

    fm_left = len(_find_fm(ddb, stage, vins))
    fm_hits, fm_rows = _scan_mentions(ddb, _fm_table(stage), vin_set)
    check("dms_fleet_membership", fm_left == 0 and fm_hits == 0,
          f"partner rows {fm_left} (scan {fm_hits} of {fm_rows})")
    ro_left = len(_find_ro(ddb, stage, vins))
    ro_scan = [it for it in _paginate_scan(ddb, TableName=_ro_table(stage),
                                           ProjectionExpression="ro_id,vehicle_vin")]
    ro_hits = sum(1 for it in ro_scan if (it.get("vehicle_vin") or {}).get("S") in vin_set)
    present = {it["ro_id"]["S"] for it in ro_scan}
    lost = [r for r in ext_baseline["dms_repair_orders"]["non_partner_ro_ids"] if r not in present]
    check("dms_repair_orders", ro_left == 0 and ro_hits == 0 and not lost,
          f"partner rows {ro_left} (scan {ro_hits}); non-partner ROs missing {len(lost)}")
    rr_hits, rr_rows = _scan_mentions(ddb, _rollup_table(stage), vin_set)
    check("dms_ro_rollups", rr_hits == 0, f"rows naming a partner VIN {rr_hits} of {rr_rows}")
    lake_partner, lake_non = _lake_counts(ext.athena, stage, vins)
    base_non = ext_baseline["dms_lake_repair_orders"]["non_partner"]
    check("dms_lake_repair_orders", lake_partner == 0 and lake_non >= base_non,
          f"partner rows {lake_partner}; non-partner {lake_non} (baseline {base_non})")
    bucket = _export_bucket(ext.s3, stage)
    all_prefixes = _all_raw_prefixes(ext.s3, bucket)
    raw = _scan_raw(ext.s3, bucket, stage, vin_set, prefixes=all_prefixes)
    raw_left = sum(p["partner_records"] for p in raw.values())
    base = ext_baseline["dms_raw_files"]["prefixes"]
    # Shrink check only where this script rewrites (review cycle 5 W1): other prefixes, such
    # as glue-scripts/, can legitimately get smaller.  The partner scan still covers them all.
    shrunk = [p for p, d in base.items() if p in _raw_prefixes(stage)
              and raw.get(p, {}).get("non_partner_records", 0) < d["non_partner_records"]]
    check("dms_raw_files", raw_left == 0 and not shrunk,
          f"partner records {raw_left} in {len(all_prefixes)} prefixes; non-partner shrank in {shrunk}")
    cp = _cp_load("ext_cvx") or {}
    elapsed = time.time() - cp["deleted_at"] if cp.get("deleted_at") else None
    fi_left = len(_find_findings(ddb, stage, vins))
    fi_hits, fi_rows = _scan_mentions(ddb, _findings_table(stage), vin_set)
    waited = elapsed is not None and elapsed >= CVX_RECREATE_WINDOW_SECONDS
    check("cvx_findings", fi_left == 0 and fi_hits == 0 and waited,
          f"partner rows {fi_left} (scan {fi_hits} of {fi_rows}); "
          f"{'no delete recorded' if elapsed is None else f'{elapsed:.0f}s since delete'} "
          f"(needs {CVX_RECREATE_WINDOW_SECONDS}s)")
    return fails


def _ext_baseline_shape_errors(ext: Dict) -> List[str]:
    """Review cycle 4 S1/S2: the fields --apply and --verify rely on must be well formed."""
    errs: List[str] = []
    if ext.get("refused") != 0:
        errs.append(f"external dry run recorded refusals ({ext.get('refused')!r})")
    ro, fm = ext["dms_repair_orders"], ext["dms_fleet_membership"]
    lake, cvx = ext["dms_lake_repair_orders"], ext["cvx_findings"]
    for name, sec in (("dms_repair_orders", ro), ("dms_fleet_membership", fm),
                      ("dms_lake_repair_orders", lake), ("cvx_findings", cvx)):
        for field_name in ("partner", "non_partner"):
            if type(sec.get(field_name)) is not int:
                errs.append(f"{name}.{field_name} is not an integer")
    if not isinstance(ro.get("partner_ro_ids"), list) or len(ro["partner_ro_ids"]) != ro.get("partner"):
        errs.append("dms_repair_orders.partner_ro_ids does not match its partner count")
    if not isinstance(ro.get("non_partner_ro_ids"), list) or len(ro["non_partner_ro_ids"]) != ro.get("non_partner"):
        errs.append("dms_repair_orders.non_partner_ro_ids does not match its non-partner count")
    if not isinstance(fm.get("partner_keys"), list) or len(fm["partner_keys"]) != fm.get("partner"):
        errs.append("dms_fleet_membership.partner_keys does not match its partner count")
    if not lake.get("snapshot_id"):
        errs.append("dms_lake_repair_orders has no snapshot_id")
    prefixes = (ext["dms_raw_files"].get("prefixes") or {})
    for p in ("dms-staging-repair-orders/", "dms-staging-fleet-membership/"):
        if not isinstance(prefixes.get(p), dict):
            errs.append(f"dms_raw_files has no inventory for {p}")
    return errs


def _load_ext_baseline() -> Dict:
    with open(EXT_BASELINE_PATH) as f:
        return json.load(f)


# ─── commands ─────────────────────────────────────────────────────────────────

def cmd_build_list(ddb: Any, stage: str, rebaseline: bool = False) -> None:
    """Read partner vehicles and write PARTNER_IDS_PATH. No mutating calls.

    W5: refuses to overwrite unless rebaseline=True; asserts 48 vehicles /
    57 extras; stores sha256.
    """
    # W5: write-once
    if os.path.exists(PARTNER_IDS_PATH) and not rebaseline:
        sys.exit(
            f"[ABORT] {PARTNER_IDS_PATH} already exists.  "
            f"Pass --rebaseline to overwrite (requires operator review)."
        )

    table = _st(stage, "vehicles")
    print(f"[build-list] Scanning {table} for fleetId={FLEET_ID!r} ...")

    vehicle_ids: List[str] = []
    vins: List[str] = []
    kwargs: Dict = {
        "TableName": table,
        "FilterExpression": "fleetId = :f",
        "ExpressionAttributeValues": {":f": {"S": FLEET_ID}},
        "ProjectionExpression": "vehicleId,#v",
        "ExpressionAttributeNames": {"#v": "vin"},
    }
    while True:
        resp = ddb.scan(**kwargs)
        for item in resp.get("Items", []):
            vid = item.get("vehicleId", {}).get("S", "")
            vin = item.get("vin", {}).get("S", "")
            if vid:
                vehicle_ids.append(vid)
            if vin:
                vins.append(vin)
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek

    # Extra telemetry IDs
    if os.path.exists(EXTRA_TEL_PATH):
        with open(EXTRA_TEL_PATH) as f:
            extra_ids: List[str] = json.load(f)
    else:
        print(f"[WARN] {EXTRA_TEL_PATH} not found — extra_telemetry_ids will be empty.",
              file=sys.stderr)
        extra_ids = []

    # W5: assert expected counts
    if len(vehicle_ids) != EXPECTED_VEHICLE_COUNT:
        sys.exit(
            f"[ABORT] Expected {EXPECTED_VEHICLE_COUNT} vehicles from fleet scan, "
            f"got {len(vehicle_ids)}.  Verify the fleet has not changed."
        )
    if len(extra_ids) != EXPECTED_EXTRA_COUNT:
        sys.exit(
            f"[ABORT] Expected {EXPECTED_EXTRA_COUNT} extra telemetry IDs, "
            f"got {len(extra_ids)}.  Verify {EXTRA_TEL_PATH}."
        )

    id_list: Dict = {
        "vehicle_ids": sorted(vehicle_ids),
        "vins": sorted(vins),
        "extra_telemetry_ids": sorted(extra_ids),
        "fleet_id": FLEET_ID,
    }
    # W5: compute and store sha256
    id_list["sha256"] = _list_hash(id_list)

    with open(PARTNER_IDS_PATH, "w") as f:
        json.dump(id_list, f, indent=2)

    print(f"[build-list] {len(vehicle_ids)} vehicles, {len(extra_ids)} extra telemetry IDs.")
    print(f"[build-list] sha256: {id_list['sha256']}")
    print(f"[build-list] Written: {PARTNER_IDS_PATH}")


def _print_summary(results: List[TableResult]) -> None:
    print()
    hdr = f"{'Table':<30} {'Partner':>10} {'Total':>12} {'Remain':>12} {'Refused':>8}"
    print(hdr)
    print("-" * len(hdr))
    for r in results:
        remain = r.total - r.found
        refused_flag = " !" if r.refused else ""
        print(f"{r.table:<30} {r.found:>10,} {r.total:>12,} {remain:>12,} {r.refused:>8}{refused_flag}")
    total_found = sum(r.found for r in results)
    total_items = sum(r.total for r in results)
    total_remain = sum(r.total - r.found for r in results)
    print("-" * len(hdr))
    print(f"{'TOTAL':<30} {total_found:>10,} {total_items:>12,} {total_remain:>12,}")
    print()


def _check_baseline_integrity(marker: Dict, ids: Dict) -> Dict:
    """W4/W2: shared integrity gate, called first by both --apply and --verify.

    Fails closed (W2, cycle 3): every field the gate checks is required, so an
    absent or empty field is a failure, never a skip.  Checks that:
    - the marker's list_hash is present and equals the partner list's sha256;
    - BASELINE_PATH exists, its sha256 equals the marker's baseline_sha256, and
      it holds an integer count for all 10 tables;
    - all 10 key files exist, and each one's line count and sha256 equal the
      marker's recorded values.

    Returns the parsed baseline.  Exits 1 listing every failure otherwise.
    """
    failures: List[str] = []

    stored_list_hash = marker.get("list_hash")
    if not stored_list_hash:
        failures.append("marker has no list_hash")
    elif _list_hash(ids) != stored_list_hash:
        failures.append("marker list_hash does not match the current partner ID list")

    baseline: Dict = {}
    if not os.path.exists(BASELINE_PATH):
        failures.append(f"baseline missing ({BASELINE_PATH})")
    else:
        stored_bl_hash = marker.get("baseline_sha256")
        if not stored_bl_hash:
            failures.append("marker has no baseline_sha256")
        elif _file_sha256(BASELINE_PATH) != stored_bl_hash:
            failures.append(f"baseline modified since the marker was written ({BASELINE_PATH})")
        with open(BASELINE_PATH) as f:
            baseline = json.load(f)
        missing_bl = [k for k in ALL_TABLE_KEYS if type(baseline.get(k)) is not int]
        if missing_bl:
            failures.append(f"baseline has no count for {missing_bl}")

    # Scope extension: the external (DMS + CVX) baseline is covered the same way.
    if not os.path.exists(EXT_BASELINE_PATH):
        failures.append(f"external baseline missing ({EXT_BASELINE_PATH})")
    else:
        stored_ext_hash = marker.get("external_sha256")
        if not stored_ext_hash:
            failures.append("marker has no external_sha256")
        elif _file_sha256(EXT_BASELINE_PATH) != stored_ext_hash:
            failures.append("external baseline modified since the marker was written")
        with open(EXT_BASELINE_PATH) as f:
            ext = json.load(f)
        missing_ext = [k for k in EXT_KEYS if not isinstance(ext.get(k), dict)]
        if missing_ext:
            failures.append(f"external baseline has no section for {missing_ext}")
        else:
            failures.extend(_ext_baseline_shape_errors(ext))

    marker_counts = marker.get("table_key_counts") or {}
    marker_hashes = marker.get("table_key_sha256") or {}
    for tkey in ALL_TABLE_KEYS:
        key_file = _nk_path(tkey)
        if not os.path.exists(key_file):
            failures.append(f"{tkey}: key file missing ({key_file})")
            continue
        expected = marker_counts.get(tkey)
        if type(expected) is not int:
            failures.append(f"{tkey}: marker has no key count")
        else:
            with open(key_file) as fh:
                actual = sum(1 for line in fh if line.strip())
            if actual != expected:
                failures.append(f"{tkey}: key file has {actual} lines, marker expects {expected}")
        expected_hash = marker_hashes.get(tkey)
        if not expected_hash:
            failures.append(f"{tkey}: marker has no key-file sha256")
        elif _file_sha256(key_file) != expected_hash:
            failures.append(f"{tkey}: key file modified since the marker was written")

    if failures:
        print(
            "[ABORT] Baseline integrity check failed (re-run the dry run with --rebaseline):\n"
            + "\n".join(f"  - {f}" for f in failures),
            file=sys.stderr,
        )
        sys.exit(1)
    return baseline


# ─── W1 (cycle 3): FleetMembershipPublisher drain confirmation ────────────────

def _publisher_log_group(cfn: Any, logs: Any, stage: str) -> str:
    """Resolve the FleetMembershipPublisher log group from the storage stack output.

    Read-only (DescribeStacks, DescribeLogGroups).  Exits if the output or the log
    group is missing: without it the drain cannot be confirmed.
    """
    stack = f"cms-{stage}-storage"
    resp = cfn.describe_stacks(StackName=stack)
    stacks = resp.get("Stacks") or []
    outputs = (stacks[0].get("Outputs") or []) if stacks else []
    arn = next((o.get("OutputValue", "") for o in outputs
                if o.get("OutputKey") == PUBLISHER_OUTPUT_KEY), "")
    if ":function:" not in arn:
        sys.exit(f"[ABORT] {stack} has no {PUBLISHER_OUTPUT_KEY} output — cannot confirm the "
                 f"FleetMembershipPublisher drain.")
    name = arn.split(":function:", 1)[1].split(":", 1)[0]
    log_group = f"/aws/lambda/{name}"
    groups = logs.describe_log_groups(logGroupNamePrefix=log_group).get("logGroups") or []
    if not any(g.get("logGroupName") == log_group for g in groups):
        sys.exit(f"[ABORT] publisher log group {log_group} not found — cannot confirm the drain.")
    return log_group


def _scan_publisher_logs(
    logs: Any, log_group: str, start_ms: int, end_ms: int, fleet_id: str,
) -> Tuple[Set[str], Set[str]]:
    """Read the publisher's log lines for fleet_id between start_ms and end_ms.

    Returns (VIN suffixes with an "action=unenrolled" Published line,
    vehicleIds with an "action=unenrolled" VIN-not-resolved Skipping line).
    Follows nextToken to the end; raises on a malformed page, a repeated token
    or more than MAX_LOG_PAGES pages, because this read gates a delete.
    """
    unenrolled: Set[str] = set()
    unresolved: Set[str] = set()
    kwargs: Dict = {
        "logGroupName": log_group,
        "startTime": start_ms,
        "endTime": end_ms,
        "filterPattern": f'"fleet_id={fleet_id}"',
    }
    seen_tokens: Set[str] = set()
    for _ in range(MAX_LOG_PAGES):
        resp = logs.filter_log_events(**kwargs)
        if not isinstance(resp, dict):
            raise TypeError(f"filter_log_events returned {type(resp).__name__}, not dict")
        for event in resp.get("events") or []:
            msg = event.get("message", "")
            m = _PUBLISHED_RE.search(msg)
            if m:
                if m["fleet"] == fleet_id and m["action"] == "unenrolled":
                    unenrolled.add(m["suffix"])
                continue
            m = _SKIPPED_RE.search(msg)
            if m and m["fleet"] == fleet_id and m["action"] == "unenrolled":
                unresolved.add(m["vid"])
        token = resp.get("nextToken")
        if not token:
            return unenrolled, unresolved
        if not isinstance(token, str) or token in seen_tokens:
            raise RuntimeError("filter_log_events returned a repeated or malformed nextToken")
        seen_tokens.add(token)
        kwargs["nextToken"] = token
    raise RuntimeError(f"filter_log_events exceeded {MAX_LOG_PAGES} pages")


def _confirm_enrollment_drain(
    logs: Any, log_group: str, drain_cp: Dict, timeout: int, poll: int,
) -> None:
    """Block until the publisher has logged an unenroll for every recorded vehicle.

    Exits (vehicles NOT deleted) if the checkpoint is malformed, if the publisher
    logged a VIN-not-resolved skip for a recorded vehicle, or if any vehicle is
    still unconfirmed after `timeout` seconds.  Re-running --apply resumes here.
    """
    vehicles: Dict[str, str] = drain_cp.get("vehicles") or {}
    started_at = drain_cp.get("started_at")
    if not vehicles or not isinstance(started_at, (int, float)):
        sys.exit("[ABORT] drain checkpoint is malformed — vehicles NOT deleted.")
    expected = set(vehicles.values())
    if len(expected) != len(vehicles):
        sys.exit("[ABORT] two recorded vehicles share a VIN suffix, so the drain cannot be "
                 "confirmed per vehicle — vehicles NOT deleted.")
    start_ms = int((started_at - DRAIN_LOG_SLACK_SECONDS) * 1000)
    deadline = time.time() + timeout
    while True:
        unenrolled, unresolved = _scan_publisher_logs(
            logs, log_group, start_ms, int(time.time() * 1000), FLEET_ID)
        skipped = unresolved & set(vehicles)
        if skipped:
            sys.exit(f"[ABORT] the publisher could not resolve a VIN for {len(skipped)} "
                     f"vehicle(s); their DMS membership was not revoked — vehicles NOT deleted.")
        missing = expected - unenrolled
        if not missing:
            print(f"[apply] Drain confirmed: {len(expected)} unenroll events published.")
            return
        if time.time() >= deadline:
            sys.exit(f"[ABORT] drain not confirmed after {timeout}s: {len(missing)} of "
                     f"{len(expected)} vehicles have no unenroll event in {log_group} — vehicles "
                     f"NOT deleted.  Investigate, then re-run --apply to resume.")
        print(f"[apply] Waiting for the publisher: {len(missing)} of {len(expected)} "
              f"unenroll events outstanding ...")
        time.sleep(poll)


def cmd_dry_run(ddb: Any, stage: str, rebaseline: bool = False,
                logs: Any = None, cfn: Any = None, ext: Optional[ExtClients] = None) -> None:
    """Query partner rows across all tables, print summary, write baseline and marker.

    C1: write-once — refuses to overwrite existing baseline unless rebaseline=True.
    With rebaseline the old marker is removed first, so an interrupted run never
    leaves a marker describing files it did not write.
    Installs readonly_guard on every client it is given (fail closed on ImportError).
    W1: resolves the publisher log group, the read path --apply depends on.
    """
    ids = _load_ids()

    # C1: write-once baseline
    if (os.path.exists(BASELINE_PATH) or os.path.exists(BASELINE_MARKER_PATH)) and not rebaseline:
        sys.exit(
            f"[ABORT] Baseline already exists ({BASELINE_PATH}).  "
            f"Pass --rebaseline to overwrite (operator review required)."
        )

    if ext is None:
        sys.exit("[ABORT] the dry run needs the external (DMS/CVX) clients.")

    # Install readonly_guard — fail closed if not importable (W5)
    rg = _load_readonly_guard()
    for client in (ddb, logs, cfn, ext.s3, ext.lam, ext.pipes):
        if client is not None:
            rg.install_on_client(client)
    install_athena_guard(ext.athena)  # SELECT statements only
    print("[dry-run] readonly_guard installed — mutating calls will raise.")

    print(f"[dry-run] stage={stage!r}  partner vehicles={len(ids['vehicle_ids'])}"
          f"  extra telemetry IDs={len(ids['extra_telemetry_ids'])}")

    if logs is not None and cfn is not None:
        log_group = _publisher_log_group(cfn, logs, stage)
        print(f"[dry-run] Drain confirmation will read {log_group}")
    else:
        print("[dry-run] No logs/cloudformation client given — publisher log group not checked.")

    if rebaseline and os.path.exists(BASELINE_MARKER_PATH):
        os.remove(BASELINE_MARKER_PATH)
        print(f"[dry-run] --rebaseline: removed old marker {BASELINE_MARKER_PATH}")

    print("[dry-run] Querying all tables (read-only) ...")
    results = _collect_all(ddb, stage, ids, mode="dry")
    _print_summary(results)

    baseline = {r.key: r.total - r.found for r in results}
    with open(BASELINE_PATH, "w") as f:
        json.dump(baseline, f, indent=2)
    print(f"[dry-run] Baseline written: {BASELINE_PATH}")

    print("[dry-run] Outside CMS (DMS, lake, CVX), read-only ...")
    ext_baseline = _ext_dry_run(ddb, ext, stage, ids)
    with open(EXT_BASELINE_PATH, "w") as f:
        json.dump(ext_baseline, f, indent=1)
    print(f"[dry-run] External baseline written: {EXT_BASELINE_PATH}")

    print(f"[dry-run] Collecting non-partner primary keys → {BASELINE_KEYS_DIR}/")
    key_counts = _save_non_partner_keys(ddb, stage, ids)
    print("[dry-run] Non-partner key baseline complete.")

    # C1: write completion marker last; it records hashes of what was written
    _write_marker(key_counts, baseline, ids["sha256"])

    any_refused = any(r.refused for r in results) or ext_baseline.get("refused")
    if any_refused:
        print("[dry-run] WARNING: guard failures detected — review before running --apply.",
              file=sys.stderr)


def cmd_apply(ddb: Any, stage: str, logs: Any = None, cfn: Any = None,
              drain_timeout: int = DRAIN_TIMEOUT_DEFAULT,
              poll_interval: int = DRAIN_POLL_SECONDS,
              ext: Optional[ExtClients] = None,
              fm_timeout: int = FM_DRAIN_TIMEOUT_DEFAULT,
              raw_timeout: int = RAW_TOMBSTONE_TIMEOUT_DEFAULT) -> None:
    """Delete partner rows.  Requires completion marker.  Resumable.

    W4: validates baseline integrity before starting any deletes.
    W1: resolves the publisher log group before any delete.
    W3: aborts before vehicle/fleet deletes if any pre-vehicle table was refused,
        if any partner enrollment row remains, or if the publisher drain is not
        confirmed for every enrollment row this script deleted.
    """
    ids = _load_ids()

    # C1: require completion marker
    marker = _read_marker()
    if marker is None:
        sys.exit(
            f"[ABORT] Completion marker not found ({BASELINE_MARKER_PATH}).  "
            f"Run --dry-run --stage {stage} first and verify it completes successfully."
        )
    print(f"[apply] Completion marker OK (dry-run completed {marker.get('completed_at', '?')}).")

    # W4: check baseline integrity before starting
    _check_baseline_integrity(marker, ids)
    print("[apply] Baseline integrity OK.")

    # W1: the drain must be confirmable before anything is deleted
    if logs is None or cfn is None:
        sys.exit("[ABORT] --apply needs logs and cloudformation clients to confirm the drain.")
    log_group = _publisher_log_group(cfn, logs, stage)
    print(f"[apply] Publisher log group: {log_group}")

    # Scope extension: everything the external steps need is checked before any delete.
    if ext is None:
        sys.exit("[ABORT] --apply needs the external (DMS/CVX) clients.")
    install_athena_guard(ext.athena, allowed_delete=_lake_delete_sql(stage, _validated_vins(ids)))
    ext_baseline = _load_ext_baseline()
    _ext_preflight(ddb, ext, stage, ids)

    # Review cycle 4 S9: on a first run (no checkpoint yet) all 48 listed vehicles must
    # still exist, so a renamed or re-keyed vehicle cannot turn every find into a quiet 0.
    if not (os.path.isdir(CHECKPOINT_DIR) and os.listdir(CHECKPOINT_DIR)):
        present, drifted = _first_run_vehicle_check(ddb, stage, ids)
        if present != len(ids["vehicle_ids"]) or drifted:
            sys.exit(f"[ABORT] first run, but only {present} of {len(ids['vehicle_ids'])} listed "
                     f"vehicles exist and {drifted} have a VIN off the list — the list may have "
                     f"drifted.  Nothing deleted.")

    print(f"[apply] stage={stage!r}  partner vehicles={len(ids['vehicle_ids'])}"
          f"  extra telemetry IDs={len(ids['extra_telemetry_ids'])}")
    print("[apply] Starting deletion (pre-vehicle tables) ...")

    # W4: process non-vehicle tables (incl. fleet-enrollment) first
    pre_results = _collect_pre_vehicle(ddb, stage, ids, mode="apply")

    # W3 hole 1: abort before vehicle/fleet step if any pre-vehicle table refused.
    # A refused fleet-enrollment means partner vehicles may still be enrolled,
    # so the downstream REMOVE events cannot revoke their DMS membership rows.
    refused_pre = [r.key for r in pre_results if r.refused]
    if refused_pre:
        sys.exit(
            f"[ABORT] Guard failure on pre-vehicle tables {refused_pre!r}.  "
            f"Vehicles and fleets were NOT deleted.  Investigate and re-run --apply."
        )

    # W3 hole 1: no partner enrollment row may remain when the vehicles go.
    remaining = _find_fleet_enrollment(ddb, _st(stage, "fleet-enrollment"),
                                       vid_list=ids["vehicle_ids"])
    if remaining:
        sys.exit(
            f"[ABORT] {len(remaining)} partner fleet-enrollment row(s) remain.  "
            f"Vehicles and fleets were NOT deleted.  Investigate and re-run --apply."
        )

    # W1 + W3 hole 2/3: confirm the drain from the checkpoint written before the
    # first enrollment delete; the checkpoint survives a crash and a resume.
    enroll_result = next((r for r in pre_results if r.key == "fleet_enrollment"), None)
    enroll_deleted = enroll_result.deleted if enroll_result else 0
    drain_cp = _cp_load(DRAIN_CP_KEY)
    if drain_cp is None:
        if enroll_deleted > 0:
            sys.exit(
                f"[ABORT] {enroll_deleted} enrollment rows were deleted but no drain "
                f"checkpoint exists — vehicles NOT deleted."
            )
        print("[apply] No enrollment rows deleted by this script — no drain to confirm.")
    else:
        _confirm_enrollment_drain(logs, log_group, drain_cp, drain_timeout, poll_interval)

    # W4: now delete vehicles and fleets
    print("[apply] Deleting vehicles and fleets ...")
    vehicle_results = _collect_vehicle_tables(ddb, stage, ids, mode="apply")

    if any(r.refused for r in vehicle_results):
        _print_summary(pre_results + vehicle_results)
        print("[apply] Guard failure on vehicles/fleets — external steps NOT run.", file=sys.stderr)
        sys.exit(1)

    # Scope extension: DMS fleet membership, DMS repair orders, lake, CVX findings.
    print("[apply] Outside CMS: fleet membership, repair orders, raw files, lake, findings ...")
    ext_results = _ext_apply(ddb, ext, stage, ids, ext_baseline,
                             fm_timeout=fm_timeout, raw_timeout=raw_timeout,
                             poll=poll_interval)

    results = pre_results + vehicle_results + ext_results
    _print_summary(results)

    total_deleted = sum(r.deleted for r in results)
    any_refused = any(r.refused for r in results)
    print(f"[apply] Total deleted: {total_deleted:,}")
    if any_refused:
        print("[apply] WARNING: some tables were refused (guard failure) — verify manually.",
              file=sys.stderr)
        sys.exit(1)


def cmd_verify(ddb: Any, stage: str, ext: Optional[ExtClients] = None) -> None:
    """Prove (a) zero partner rows remain and (b) every baseline non-partner key exists.

    C1: requires completion marker; fails on negative delta.
    C2: verify (a) uses a fresh full-table Scan, not the targeted find queries.
    W4/W2: the shared integrity gate (key files, counts, hashes, list_hash,
    baseline) runs before any scan, and returns the baseline used below.
    """
    ids = _load_ids()

    # C1: require completion marker
    marker = _read_marker()
    if marker is None:
        sys.exit(
            f"[ABORT] Completion marker not found ({BASELINE_MARKER_PATH}).  "
            f"Run --dry-run --stage {stage} first."
        )

    # W4: validate baseline integrity first
    baseline = _check_baseline_integrity(marker, ids)
    print("[verify] Baseline integrity OK.")
    if ext is None:
        sys.exit("[ABORT] --verify needs the external (DMS/CVX) clients.")
    install_athena_guard(ext.athena)  # SELECT statements only

    # ── (a) Fresh full-table scan for partner rows (C2) ───────────────────
    print(f"[verify] Full-table scan for partner rows (stage={stage!r}) ...")
    scan_violations = _verify_scan_partner_rows(ddb, stage, ids)

    print()
    hdr = f"{'Table key':<28} {'Partner rows (must=0)':>22} {'OK':>4}"
    print(hdr)
    print("-" * len(hdr))
    partner_fail: List[str] = []
    for tkey, count in scan_violations.items():
        ok = "✓" if count == 0 else "✗"
        if count != 0:
            partner_fail.append(tkey)
        print(f"{tkey:<28} {count:>22,} {ok:>4}")
    print()

    # ── (b) Non-partner key existence check ───────────────────────────────
    print("[verify] Checking baseline non-partner keys still exist ...")

    _table_schemas: Dict[str, tuple] = {
        "telemetry":          (_st(stage, "telemetry"),          ["vehicleId", "timestamp"]),
        "dtc_history":        (_st(stage, "dtc-history"),        ["vehicleId", "timestamp"]),
        "service_history":    (_st(stage, "service-history"),    ["vehicleId", "serviceDate"]),
        "trips":              (_st(stage, "trips"),              ["tripId"]),
        "safety_events":      (_st(stage, "safety-events"),      ["eventId"]),
        "maintenance_alerts": (_st(stage, "maintenance-alerts"), ["alertId"]),
        "warranty_claims":    (_st(stage, "warranty-claims"),    ["claimId"]),
        "fleet_enrollment":   (_st(stage, "fleet-enrollment"),   ["PK", "SK"]),
        "vehicles":           (_st(stage, "vehicles"),           ["vehicleId"]),
        "fleets":             (_st(stage, "fleets"),             ["fleetId"]),
    }

    key_fail: List[str] = []
    total_checked = 0
    total_missing = 0

    for tkey in ALL_TABLE_KEYS:
        tname, pk_attrs = _table_schemas[tkey]
        # Key-file presence and line counts were checked by the gate above (S4:
        # the duplicate checks that used to sit here could not be reached).

        # C1: fail on negative delta (non-partner rows went missing).  The gate
        # guarantees an integer baseline count for every table.
        baseline_count = baseline[tkey]
        exact_total = _exact_count(
            ddb, tname,
            TELEMETRY_PARALLEL_SEGMENTS if tkey == "telemetry" else 1,
        )
        partner_count = scan_violations.get(tkey, 0)
        non_partner_now = exact_total - partner_count
        delta = non_partner_now - baseline_count
        if delta < 0:
            print(
                f"  {tkey:<28} negative delta {delta} "
                f"(non-partner count fell from {baseline_count} to {non_partner_now}) — FAIL",
                file=sys.stderr,
            )
            key_fail.append(tkey)
            continue

        checked, missing = _verify_non_partner_keys(ddb, tkey, tname, pk_attrs)
        total_checked += checked
        total_missing += missing
        status = "✓" if missing == 0 else f"✗ {missing} missing"
        print(f"  {tkey:<28} {checked:>8,} keys checked  {status}")
        if missing:
            key_fail.append(tkey)

    print()
    print("[verify] Outside CMS:")
    ext_fail = _ext_verify(ddb, ext, stage, ids, _load_ext_baseline())
    print()

    partner_ok = not partner_fail
    keys_ok = not key_fail
    print(f"[verify] (a) Partner rows = 0:              {'PASS' if partner_ok else f'FAIL — {partner_fail}'}")
    print(f"[verify] (b) Non-partner keys all present:  {'PASS' if keys_ok else f'FAIL — {key_fail}'}")
    print(f"[verify] Counts use exact Scan (no staleness).")
    print(f"         Delta > 0 = live writers added rows after baseline — expected, not a failure.")
    print(f"         {total_checked:,} non-partner keys checked, {total_missing:,} missing.")
    print(f"[verify] (c) Outside CMS:                   {'PASS' if not ext_fail else f'FAIL — {ext_fail}'}")

    if not (partner_ok and keys_ok) or ext_fail:
        sys.exit(1)


# ─── main ─────────────────────────────────────────────────────────────────────

def main() -> None:
    parser = argparse.ArgumentParser(
        description="Remove OEM1 partner data from CMS staging and its DMS and CVX copies.")
    # W6: --stage is required (no default); N35: must stay required
    parser.add_argument("--stage", required=True,
                        help="Deployment stage (must be 'staging').")
    # C1: expected account from flag — no literal account ID in code
    parser.add_argument("--expected-account", required=True,
                        help="Expected AWS account ID verified via sts:GetCallerIdentity.")
    parser.add_argument("--region", default=REGION)
    parser.add_argument("--profile", default=None)
    # C1/W5: --rebaseline allows overwriting existing baseline/list files
    parser.add_argument("--rebaseline", action="store_true",
                        help="Allow overwriting existing baseline and partner-list files.")
    # W1 (cycle 3): the fixed drain sleep is replaced by a confirmed drain
    parser.add_argument("--drain-timeout", type=int, default=DRAIN_TIMEOUT_DEFAULT,
                        help="Seconds --apply waits for FleetMembershipPublisher to log an "
                             f"unenroll for every deleted enrollment row (default "
                             f"{DRAIN_TIMEOUT_DEFAULT}).  On timeout it stops before deleting "
                             f"vehicles.")
    parser.add_argument("--fm-timeout", type=int, default=FM_DRAIN_TIMEOUT_DEFAULT,
                        help="Seconds --apply waits for DMS fleet membership to clear before "
                             "deleting residue by list.")
    parser.add_argument("--raw-timeout", type=int, default=RAW_TOMBSTONE_TIMEOUT_DEFAULT,
                        help="Seconds --apply waits for Firehose to land the REMOVE records "
                             "before rewriting the raw files.")
    grp = parser.add_mutually_exclusive_group()
    grp.add_argument("--build-list", action="store_true", help="Build partner ID list (read-only).")
    grp.add_argument("--apply", action="store_true", help="Delete partner rows.")
    grp.add_argument("--verify", action="store_true", help="Verify deletion is complete.")
    args = parser.parse_args()

    # W6: string guard first, then env guard (N34: must not be skippable)
    _guard_stage(args.stage)
    # C1/W1: pass expected account and region — no literals here
    _guard_env(args.profile, expected_account=args.expected_account, expected_region=args.region)

    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    if not args.apply:
        # Every mode except --apply is read-only: guard the session before any
        # client exists, so every client it creates inherits the guard.
        _load_readonly_guard().install(session)
    ddb = session.client("dynamodb")

    if args.build_list:
        cmd_build_list(ddb, args.stage, rebaseline=args.rebaseline)
        return
    # The lake is in us-east-1.  Its Athena client is not on the read-only session (Athena
    # has no read-only StartQueryExecution); install_athena_guard allowlists it instead.
    lake_session = boto3.Session(profile_name=args.profile, region_name=LAKE_REGION)
    ext = ExtClients(s3=session.client("s3"), lam=session.client("lambda"),
                     pipes=session.client("pipes"), athena=lake_session.client("athena"))
    if args.apply:
        cmd_apply(ddb, args.stage, logs=session.client("logs"),
                  cfn=session.client("cloudformation"), drain_timeout=args.drain_timeout,
                  ext=ext, fm_timeout=args.fm_timeout, raw_timeout=args.raw_timeout)
    elif args.verify:
        cmd_verify(ddb, args.stage, ext=ext)
    else:
        cmd_dry_run(ddb, args.stage, rebaseline=args.rebaseline,
                    logs=session.client("logs"), cfn=session.client("cloudformation"), ext=ext)


if __name__ == "__main__":
    main()
