# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Writer for ``agent`` coverage intervals (spec § D9, task 10.1).

Opens or closes an ``agent`` coverage interval for a car running an all-day
CMS FleetWise agent (``/agent/start``, ECS ``startedBy cms-start-agent``).
The ``agent`` source covers only ``faults``: ADP reads CMS ``dtc-history`` rows
raised inside the interval; trips and charging are unchanged (``backfill``
intervals continue as-is).

Usage::

    # Dry run — describe what would happen; nothing written:
    python3 agent_fault_coverage.py --stage staging --region us-west-2 \\
        --vehicle-id MRDCW01H8PC00V7RD --open --from 2026-11-05

    # Write (open):
    python3 agent_fault_coverage.py --stage staging --region us-west-2 \\
        --vehicle-id MRDCW01H8PC00V7RD --open --from 2026-11-05 \\
        --apply --account-id <your-account-id>

    # Write (close):
    python3 agent_fault_coverage.py --stage staging --region us-west-2 \\
        --vehicle-id MRDCW01H8PC00V7RD --close --until 2026-11-10 \\
        --apply --account-id <your-account-id>

Refusals for ``--open`` (exit 2, nothing written):

- The car doesn't resolve to exactly one vehicles-table row (by vehicleId or VIN).
- Its ``dataSource`` doesn't classify as ``vehicle`` (fail-closed on ``None``).
- No RUNNING ``cms-{stage}-fwe-agent`` task with ``startedBy == "cms-start-agent"``
  carries its VIN (all ``ListTasks`` pages checked).
- The vehicle has a live-tier roster row.
- The ``--from`` date is before today UTC.
- Any required read fails.

The ``--apply`` flag requires ``--account-id`` equal to the STS caller's account
(exit 2 when they differ). Without ``--apply`` the repo's ``readonly_guard`` is
installed and nothing is written.
"""
from __future__ import annotations

import argparse
import datetime
import os
import sys

import boto3
from boto3.dynamodb.conditions import Key

# ---------------------------------------------------------------------------
# Path setup — services/ on sys.path for the shared vehicle_data_source module.
# ---------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", ".."))
_SERVICES = os.path.join(_REPO_ROOT, "services")
if _SERVICES not in sys.path:
    sys.path.insert(0, _SERVICES)

from _shared.vehicle_data_source import classify_vehicle_data_source  # noqa: E402

_WRITER = "agent_fault_coverage"
_WRITER_VERSION = "1.0"


# ---------------------------------------------------------------------------
# Vehicle resolution
# ---------------------------------------------------------------------------


def _resolve_vehicle(vehicles_table, identifier: str) -> dict:
    """Return exactly one vehicles-table item resolved by vehicleId or VIN.

    Raises ``ValueError`` when:
    - no row matches (identifier is unknown), or
    - more than one row matches by VIN GSI (ambiguous), or
    - the row's VIN resolves to more than one vehicleId on the VIN index
      (re-key midpoint residue — W2).
    """
    # Try vehicleId (primary key) first.
    resp = vehicles_table.get_item(
        Key={"vehicleId": identifier},
        ConsistentRead=True,
    )
    item = resp.get("Item")
    if item:
        # W2: After a base-table hit, verify the row's VIN resolves to exactly one
        # vehicleId on the vin-index.  The re-key midpoint leaves two rows sharing
        # the same VIN (the old vehicleId row and the new VIN-keyed row); opening an
        # interval on the residue row at that moment would attach coverage to an id
        # that is about to be deleted.
        row_vin = item.get("vin") or ""
        if row_vin:
            # S2: consistent base-table check for the re-key midpoint window
            # (GSI lag can make the new VIN-keyed row invisible to the index query).
            if row_vin != str(identifier):
                ck_resp = vehicles_table.get_item(
                    Key={"vehicleId": row_vin},
                    ConsistentRead=True,
                )
                if ck_resp.get("Item"):
                    raise ValueError(
                        f"VIN {row_vin!r} resolves to multiple vehicleId rows "
                        f"({identifier!r} and {row_vin!r}; re-key in progress); "
                        "re-run once the re-key is complete"
                    )
            resp_idx = vehicles_table.query(
                IndexName="vin-index",
                KeyConditionExpression=Key("vin").eq(row_vin),
                ConsistentRead=False,
            )
            idx_ids = sorted(str(i.get("vehicleId", "")) for i in (resp_idx.get("Items") or []))
            if idx_ids != [str(item.get("vehicleId", ""))]:
                raise ValueError(
                    f"VIN {row_vin!r} resolves to {len(idx_ids)} vehicleId row(s) "
                    f"({idx_ids}) — expected exactly [{item.get('vehicleId')!r}]; "
                    "re-run once the re-key is complete"
                )
        return item

    # Fall back: query the KEYS_ONLY vin-index GSI.
    resp2 = vehicles_table.query(
        IndexName="vin-index",
        KeyConditionExpression=Key("vin").eq(identifier),
        ConsistentRead=False,
    )
    items = resp2.get("Items") or []
    if not items:
        raise ValueError(
            f"no vehicle found for {identifier!r} "
            "(checked vehicleId and vin-index GSI)"
        )
    if len(items) > 1:
        vids = sorted(str(i.get("vehicleId")) for i in items)
        raise ValueError(
            f"VIN {identifier!r} resolves to multiple vehicle rows: {vids}; "
            "re-run with the exact vehicleId"
        )
    # vin-index is KEYS_ONLY; read non-projected attributes from the base table.
    vehicle_id = items[0].get("vehicleId", "")
    base = vehicles_table.get_item(
        Key={"vehicleId": vehicle_id},
        ConsistentRead=True,
    )
    full = base.get("Item")
    if not full:
        raise ValueError(
            f"vehicle {vehicle_id!r} found in vin-index but absent from base table"
        )
    return full


# ---------------------------------------------------------------------------
# ECS running-agent check
# ---------------------------------------------------------------------------


def _check_running_agent(ecs_client, stage: str, vin: str) -> bool:
    """True if a RUNNING ``cms-{stage}-fwe-agent`` task with
    ``startedBy == "cms-start-agent"`` carries *vin* in its ``VEHICLE_NAME``
    container override.

    Iterates all ``ListTasks`` pages and describes tasks in batches of 100.
    Only tasks whose ``lastStatus`` is ``"RUNNING"`` are considered (S1).
    Raises on any AWS error (caller must refuse rather than assume).
    """
    cluster = f"cms-{stage}-simulation"
    family = f"cms-{stage}-fwe-agent"
    arns: list[str] = []
    token = None
    while True:
        kw: dict = {
            "cluster": cluster,
            "family": family,
            "desiredStatus": "RUNNING",
        }
        if token:
            kw["nextToken"] = token
        resp = ecs_client.list_tasks(**kw)
        arns.extend(resp.get("taskArns", []))
        token = resp.get("nextToken")
        if not token:
            break
    for i in range(0, len(arns), 100):
        for task in ecs_client.describe_tasks(
            cluster=cluster, tasks=arns[i : i + 100]
        ).get("tasks", []):
            # S1: desiredStatus=RUNNING also returns PENDING/PROVISIONING tasks;
            # require lastStatus == "RUNNING" to match the spec's "a RUNNING task".
            if task.get("lastStatus") != "RUNNING":
                continue
            if task.get("startedBy") != "cms-start-agent":
                continue
            for co in (task.get("overrides") or {}).get("containerOverrides") or []:
                for kv in co.get("environment") or []:
                    # /agent/start sets VEHICLE_NAME to the VIN itself
                    # (simulation_lambda's agent env), so match it exactly: a prefix
                    # match would let a longer name stand in for this car.
                    if kv.get("name") == "VEHICLE_NAME" and (kv.get("value") or "") == vin:
                        return True
    return False


# ---------------------------------------------------------------------------
# Live-tier roster check
# ---------------------------------------------------------------------------


def _has_live_tier_row(plan_table, vehicle_id: str) -> bool:
    """True if *vehicle_id* has any live-tier plan row (state any value).

    A ``provisioning`` row means the vehicle is in the process of joining;
    a ``live`` row means it is on the tier. Either blocks agent-interval opening.
    """
    resp = plan_table.get_item(
        Key={"planDate": "roster", "sk": vehicle_id},
        ProjectionExpression="sk",
        ConsistentRead=True,
    )
    return "Item" in resp


# ---------------------------------------------------------------------------
# Coverage-table helpers
# ---------------------------------------------------------------------------


def _find_open_agent_interval(rec_table, vehicle_id: str) -> dict | None:
    """Return the open ``agent`` interval for *vehicle_id*, or ``None``."""
    from _lib import record_coverage as _rc  # noqa: PLC0415
    for item in _rc.read_intervals(rec_table, vehicle_id):
        if str(item.get(_rc.SK, "")).startswith("agent#") and "untilDate" not in item:
            return item
    return None


# ---------------------------------------------------------------------------
# Open operation
# ---------------------------------------------------------------------------


def _do_open(
    *,
    ecs_client,
    vehicles_table,
    plan_table,
    rec_table,
    stage: str,
    vehicle_identifier: str,
    from_date_str: str,
    apply: bool,
    now: datetime.datetime | None = None,
) -> int:
    """Open an agent coverage interval. Returns an exit code (0 ok, 2 refused)."""
    from _lib import record_coverage as _rc  # noqa: PLC0415

    # ── 1. Date validation ────────────────────────────────────────────────
    try:
        from_date = datetime.date.fromisoformat(from_date_str)
    except ValueError:
        print(
            f"REFUSED: --from {from_date_str!r} is not a valid YYYY-MM-DD date",
            file=sys.stderr,
        )
        return 2
    today = (now or datetime.datetime.now(datetime.timezone.utc)).date()
    if from_date < today:
        print(
            f"REFUSED: --from {from_date} is before today UTC ({today}); "
            "backdating is not allowed",
            file=sys.stderr,
        )
        return 2

    # ── 2. Resolve vehicle ────────────────────────────────────────────────
    try:
        vehicle = _resolve_vehicle(vehicles_table, vehicle_identifier)
    except Exception as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2

    vehicle_id: str = vehicle.get("vehicleId", "")
    vin: str = vehicle.get("vin") or vehicle_id

    # ── 3. Data source must classify as 'vehicle' ─────────────────────────
    ds_class = classify_vehicle_data_source(vehicle)
    if ds_class != "vehicle":
        print(
            f"REFUSED: {vehicle_id}'s dataSource classifies as {ds_class!r}, "
            "not 'vehicle'; agent-fault coverage requires on-vehicle telemetry",
            file=sys.stderr,
        )
        return 2

    # ── 4. RUNNING fwe-agent task with startedBy='cms-start-agent' ────────
    try:
        running = _check_running_agent(ecs_client, stage, vin)
    except Exception as exc:
        print(
            f"REFUSED: could not verify running agent "
            f"({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )
        return 2
    if not running:
        print(
            f"REFUSED: no RUNNING cms-{stage}-fwe-agent task with "
            f"startedBy='cms-start-agent' carries VIN {vin!r}; "
            "start the agent first (POST /api/simulation/vehicle/{id}/agent/start), "
            "then open the interval",
            file=sys.stderr,
        )
        return 2

    # ── 5. Must not have a live-tier roster row ───────────────────────────
    try:
        has_live = _has_live_tier_row(plan_table, vehicle_id)
    except Exception as exc:
        print(
            f"REFUSED: could not read live-plan table "
            f"({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )
        return 2
    if has_live:
        print(
            f"REFUSED: {vehicle_id} has a live-tier roster row; "
            "live-tier cars use the 'live' source, not 'agent'",
            file=sys.stderr,
        )
        return 2

    # ── Print plan ────────────────────────────────────────────────────────
    tag = "[apply]" if apply else "[dry-run]"
    print(f"{tag} open agent interval")
    print(f"  vehicleId   : {vehicle_id}")
    print(f"  vin         : {vin}")
    print(f"  source      : agent  (faults only)")
    print(f"  fromDate    : {from_date}")

    if not apply:
        # S2: dry run also checks I4 so it predicts --apply refusals (an existing
        # open agent interval would raise OverlapError on put).
        # W4: wrap the read so an unreadable table refuses with rc 2 (not a traceback).
        try:
            intervals = _rc.read_intervals(rec_table, vehicle_id)
        except Exception as exc:
            print(
                f"REFUSED: could not read coverage table ({type(exc).__name__}: {exc})",
                file=sys.stderr,
            )
            return 2
        try:
            _rc.check_no_overlap(vehicle_id, "agent", from_date, None, intervals)
        except _rc.OverlapError as exc:
            print(f"REFUSED: I4 overlap: {exc}", file=sys.stderr)
            return 2
        print()
        print("Dry run complete; re-run with --apply --account-id <account> to write.")
        return 0

    # ── Write ─────────────────────────────────────────────────────────────
    try:
        written_item = _rc.put_interval(
            rec_table,
            vehicle_id=vehicle_id,
            source="agent",
            from_date=from_date,
            until_date=None,
            writer=_WRITER,
            writer_version=_WRITER_VERSION,
            now=now,
        )
    except _rc.OverlapError as exc:
        print(f"REFUSED: I4 overlap: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"REFUSED: write failed ({type(exc).__name__}: {exc})", file=sys.stderr)
        return 2

    # ── Read-back (W3): consistent GetItem to confirm the write and to print
    #    the stored item (not just the locally-built dict). ─────────────────
    rb_resp = rec_table.get_item(
        Key={"vehicleId": vehicle_id, "coverageKey": f"agent#{from_date}"},
        ConsistentRead=True,
    )
    rb_item = rb_resp.get("Item")
    if not rb_item:
        print(
            "REFUSED: read-back returned no item after write; the record may not have committed",
            file=sys.stderr,
        )
        return 2
    # S1: a concurrent close is the realistic post-write difference; detect it
    # by checking for untilDate in the read-back (put_interval wrote no untilDate).
    if rb_item.get("untilDate") is not None:
        print(f"REFUSED: read-back shows concurrent close: {rb_item!r}", file=sys.stderr)
        return 2
    print("written:")
    for key in sorted(rb_item):
        print(f"  {key}: {rb_item[key]}")
    return 0


# ---------------------------------------------------------------------------
# Close operation
# ---------------------------------------------------------------------------


def _do_close(
    *,
    vehicles_table,
    rec_table,
    vehicle_identifier: str,
    until_date_str: str,
    apply: bool,
    now: datetime.datetime | None = None,
) -> int:
    """Close an open agent coverage interval. Returns an exit code."""
    from _lib import record_coverage as _rc  # noqa: PLC0415

    # ── 1. Resolve vehicle_id ─────────────────────────────────────────────
    try:
        vehicle = _resolve_vehicle(vehicles_table, vehicle_identifier)
    except Exception as exc:
        print(f"REFUSED: {exc}", file=sys.stderr)
        return 2
    vehicle_id: str = vehicle.get("vehicleId", "")

    # ── 2. Find open agent interval ───────────────────────────────────────
    try:
        open_iv = _find_open_agent_interval(rec_table, vehicle_id)
    except Exception as exc:
        print(
            f"REFUSED: could not read coverage table "
            f"({type(exc).__name__}: {exc})",
            file=sys.stderr,
        )
        return 2
    if open_iv is None:
        print(
            f"REFUSED: no open agent interval found for {vehicle_id!r}; "
            "check that the interval exists and is still open",
            file=sys.stderr,
        )
        return 2
    from_date_str = open_iv.get("fromDate", "")

    # ── 3. Date validation ────────────────────────────────────────────────
    try:
        until_date = datetime.date.fromisoformat(until_date_str)
    except ValueError:
        print(
            f"REFUSED: --until {until_date_str!r} is not a valid YYYY-MM-DD date",
            file=sys.stderr,
        )
        return 2
    # untilDate is exclusive. Closing on or before today would take today's (or past
    # days') faults out of ADP after they were read; like the roster's changes, a close
    # takes effect from the next UTC day at the earliest (spec § D9).
    today = (now or datetime.datetime.now(datetime.timezone.utc)).date()
    if until_date <= today:
        print(
            f"REFUSED: --until {until_date} must be after today UTC ({today}); "
            "a close never removes coverage from today or earlier",
            file=sys.stderr,
        )
        return 2
    # S2: also validate here (not just inside close_interval) so the dry run predicts
    # --apply refusals. untilDate must be strictly after the interval's fromDate.
    try:
        from_date_iv = datetime.date.fromisoformat(from_date_str)
        if until_date <= from_date_iv:
            print(
                f"REFUSED: --until {until_date} must be after the interval's "
                f"fromDate {from_date_iv}",
                file=sys.stderr,
            )
            return 2
    except ValueError:
        pass  # from_date_str invalid → close_interval will raise

    # ── Print plan ────────────────────────────────────────────────────────
    tag = "[apply]" if apply else "[dry-run]"
    print(f"{tag} close agent interval")
    print(f"  vehicleId   : {vehicle_id}")
    print(f"  source      : agent  (faults only)")
    print(f"  fromDate    : {from_date_str}  (open interval's start)")
    print(f"  untilDate   : {until_date}  (exclusive)")

    if not apply:
        print()
        print("Dry run complete; re-run with --apply --account-id <account> to write.")
        return 0

    # ── Write ─────────────────────────────────────────────────────────────
    try:
        updated = _rc.close_interval(
            rec_table,
            vehicle_id=vehicle_id,
            source="agent",
            from_date=from_date_str,
            until_date=until_date,
            writer=_WRITER,
            writer_version=_WRITER_VERSION,
            now=now,
        )
    except Exception as exc:
        print(f"REFUSED: close failed ({type(exc).__name__}: {exc})", file=sys.stderr)
        return 2

    # ── Read-back ─────────────────────────────────────────────────────────
    print("updated:")
    for key in sorted(updated):
        print(f"  {key}: {updated[key]}")
    return 0


# ---------------------------------------------------------------------------
# Argument parsing
# ---------------------------------------------------------------------------


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(
        description=(
            "Open or close an agent coverage interval for a car running an "
            "all-day FleetWise agent. Dry run by default; pass --apply to write."
        )
    )
    p.add_argument("--stage", required=True, choices=["staging"],
                   help="Deployment stage; currently only 'staging' is supported")
    p.add_argument(
        "--region", default="us-west-2", help="AWS region (default: us-west-2)"
    )
    p.add_argument(
        "--vehicle-id",
        dest="vehicle_id",
        required=True,
        metavar="ID",
        help="The vehicleId or VIN of the car",
    )

    op = p.add_mutually_exclusive_group(required=True)
    op.add_argument("--open", action="store_true", help="Open an agent interval")
    op.add_argument("--close", action="store_true", help="Close the open agent interval")

    p.add_argument(
        "--from",
        dest="from_date",
        metavar="YYYY-MM-DD",
        help="Start date (inclusive, UTC day boundary). Required with --open.",
    )
    p.add_argument(
        "--until",
        dest="until_date",
        metavar="YYYY-MM-DD",
        help="End date (exclusive, UTC day boundary). Required with --close.",
    )
    p.add_argument("--apply", action="store_true", help="Write to DynamoDB")
    p.add_argument(
        "--account-id",
        dest="account_id",
        metavar="ACCOUNT",
        help="12-digit AWS account ID; required with --apply",
    )

    args = p.parse_args(argv)

    if args.open and not args.from_date:
        p.error("--open requires --from YYYY-MM-DD")
    if args.close and not args.until_date:
        p.error("--close requires --until YYYY-MM-DD")
    if args.apply and not args.account_id:
        p.error("--apply requires --account-id")

    return args


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def run(argv=None) -> int:
    args = parse_args(argv)

    # Account guard — must check before any write (exit 2 when mismatch).
    if args.apply:
        sts = boto3.client("sts", region_name=args.region)
        actual = sts.get_caller_identity()["Account"]
        if actual != args.account_id:
            print(
                f"REFUSED: STS account {actual!r} != --account-id {args.account_id!r}",
                file=sys.stderr,
            )
            return 2

    session = boto3.Session(region_name=args.region)

    # Install the read-only guard before any boto3 resource/client is created
    # so the guard covers every call this process makes.
    if not args.apply:
        import readonly_guard  # noqa: PLC0415
        readonly_guard.install_process_guard()

    ddb = session.resource("dynamodb")
    vehicles_table = ddb.Table(f"cms-{args.stage}-storage-vehicles")
    rec_table = ddb.Table(f"cms-{args.stage}-storage-record-coverage")
    plan_table = ddb.Table(f"cms-{args.stage}-storage-live-plan")
    ecs_client = session.client("ecs", region_name=args.region)

    if args.open:
        return _do_open(
            ecs_client=ecs_client,
            vehicles_table=vehicles_table,
            plan_table=plan_table,
            rec_table=rec_table,
            stage=args.stage,
            vehicle_identifier=args.vehicle_id,
            from_date_str=args.from_date,
            apply=args.apply,
        )
    else:
        return _do_close(
            vehicles_table=vehicles_table,
            rec_table=rec_table,
            vehicle_identifier=args.vehicle_id,
            until_date_str=args.until_date,
            apply=args.apply,
        )


def main() -> None:
    sys.exit(run())


if __name__ == "__main__":
    main()
