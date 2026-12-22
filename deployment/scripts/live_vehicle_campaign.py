# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Create and assign the live-vehicle campaign to roster cars.

Spec: ``.kiro/specs/2026-10-22-vehicle-data-consistency/`` § D8 task 5.5.

Reads the live roster from the live-plan table (planDate=roster, state=live)
and creates one RUNNING campaign item per live car so that the shared
``covers_vin`` check in ``_lib/campaign_coverage.py`` finds it.

Usage (dry run — reads only, no writes)::

    python3 deployment/scripts/live_vehicle_campaign.py --stage staging

Usage (apply — creates campaign assignments)::

    python3 deployment/scripts/live_vehicle_campaign.py --stage staging --apply

Usage (one named car, on the roster or not; dry run without --apply)::

    python3 deployment/scripts/live_vehicle_campaign.py --stage staging --vin <VIN> --apply

Design:
* Dry run (default): installs the process-level read-only guard before any
  client is built so no write call can slip through, then prints every live
  car the script would assign the campaign to.
* Apply: installs an allowlist guard that permits only ``PutItem`` (the single
  write the script makes), then creates one campaign row per live car.
* The core logic lives in ``run()`` so tests can inject a moto session and
  call it directly without touching the process guard.

Guards:
* Dry run:  ``readonly_guard.install_process_guard()``
* Apply:    ``readonly_guard.install_allowlist_guard(frozenset({"PutItem"}))``

Mutations to verify (test_live_vehicle_campaign.py):
M1. dry run writes to campaigns table → readonly guard raises ReadOnlyViolation
    → ``test_dry_run_makes_no_write_call`` fails.
M2. apply skips a live car → campaign item missing for that car
    → ``test_apply_creates_one_item_per_live_car`` fails.
M3. apply uses state other than RUNNING → covers_vin returns False
    → ``test_apply_items_are_running_with_nonempty_signals`` fails.
M4. apply sets empty signalsToCollect → covers_vin returns False
    → same test fails.
M5-M8 (``--vin``, prompt 284): ignore ``vin``; build a row on a vehicles-table miss;
    drop the VIN-mismatch check; drop fleetId → T12/T14/T15 fail.
M9. ``main()`` drops ``vin=args.vin`` → ``test_main_passes_vin_to_run`` fails.
M10. empty ``--vin`` falls back to the roster → ``test_vin_empty_*`` fail.
"""
from __future__ import annotations

import argparse
import os
import sys
import time

# ── sys.path setup so tests can import this module ─────────────────────────
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

CAMPAIGN_NAME = "cms-live-vehicle-signals"
_REGION_DEFAULT = "us-west-2"

# D8 signal set — imported from the side-effect-free _lib module so that
# loading this script (and its tests) never triggers a boto3 session.
# live_vehicle_campaign and seed_decoder_and_campaign both import from the
# same source so there is no risk of the two scripts carrying different lists.
_LIB = os.path.join(_HERE, "_lib")
if _LIB not in sys.path:
    sys.path.insert(0, _LIB)
from d8_signals import D8_LIVE_CAMPAIGN_SIGNALS, LIVE_CAMPAIGN_PERIOD_MS, LIVE_CAMPAIGN_SCHEME  # noqa: E402


def _resolve_signal_ids(catalog_tbl) -> dict[str, int]:
    """Resolve every D8 FQN to its catalog signal_id.

    Scans the signal catalog table for vss_path → signal_id.
    Returns a mapping for ALL entries so callers can look up by FQN.
    Raises ``RuntimeError`` if the catalog scan yields no rows (fail closed).
    """
    items: list[dict] = []
    kwargs: dict = {"ProjectionExpression": "vss_path, signal_id"}
    while True:
        resp = catalog_tbl.scan(**kwargs)
        items.extend(resp.get("Items", []))
        cursor = resp.get("LastEvaluatedKey")
        if not cursor:
            break
        kwargs["ExclusiveStartKey"] = cursor
    if not items:
        raise RuntimeError(
            "Signal catalog scan returned 0 rows — "
            "run 'make seed-signal-catalog' before live_vehicle_campaign."
        )
    return {
        it["vss_path"]: int(it["signal_id"])
        for it in items
        if "vss_path" in it and "signal_id" in it
    }


def _build_signal_ids(catalog_tbl) -> list[int]:
    """Map D8_LIVE_CAMPAIGN_SIGNALS FQNs to catalog signal IDs (as ints).

    Fails closed: raises ``RuntimeError`` listing any FQN with no catalog row,
    so a misconfigured campaign can never be written silently.
    CampaignSyncProcessor.buildScheme calls Integer.parseInt(sigVal.n()) for
    each entry, so every entry must be a Number (boto3 Decimal).
    """
    catalog = _resolve_signal_ids(catalog_tbl)
    missing: list[str] = [
        fqn for fqn in D8_LIVE_CAMPAIGN_SIGNALS if fqn not in catalog
    ]
    if missing:
        raise RuntimeError(
            f"D8 FQN(s) not found in signal catalog — cannot write campaign: "
            f"{missing}. "
            "Check that seed-signal-catalog has been run for this stage."
        )
    return [catalog[fqn] for fqn in D8_LIVE_CAMPAIGN_SIGNALS]


def _load_live_roster(plan_tbl) -> list[dict]:
    """Return all planDate=roster rows with state='live', all pages."""
    items: list[dict] = []
    kwargs: dict = {
        "KeyConditionExpression": "planDate = :r",
        "ExpressionAttributeValues": {":r": "roster"},
    }
    while True:
        resp = plan_tbl.query(**kwargs)
        for row in resp.get("Items", []):
            # Skip metadata rows (sk starts with '#') and provisioning rows.
            sk = row.get("sk", "")
            if sk and not sk.startswith("#") and row.get("state") == "live":
                items.append(row)
        cursor = resp.get("LastEvaluatedKey")
        if not cursor:
            break
        kwargs["ExclusiveStartKey"] = cursor
    return items


def _campaign_item(
    vin: str,
    vehicle_id: str,
    fleet_id: str,
    stage: str,
    signal_ids: list[int],
) -> dict:
    """Build a RUNNING campaign DDB item for one live car.

    targetArn is ``vehicle:<vin>`` so the covers_vin check finds it when
    looking up by VIN.

    signalsToCollect is a list of integer catalog signal IDs — CampaignSyncProcessor
    calls Integer.parseInt(sigVal.n()) for each entry, so FQN strings would
    cause ``buildScheme`` to throw and silently skip the campaign (S-C6 fix).
    """
    from decimal import Decimal  # noqa: PLC0415
    return {
        "campaignId":       f"{CAMPAIGN_NAME}-{vin}",
        "campaignName":     CAMPAIGN_NAME,
        "targetArn":        f"vehicle:{vin}",
        "status":           "RUNNING",
        # F25.7: 15 s period (was 30 s) so position fixes are collected at the
        # same rate as MQTT direct, reducing the 3–4 % trip-distance gap and
        # aligning tire_temp_max frequency with the MQTT path.
        # Uses the shared scheme dict from d8_signals so both type and period
        # stay in sync (S1: M16 guard).  ``dict(…)`` makes a per-row shallow
        # copy so a later in-place edit of one row's scheme does not leak
        # into every other row's or the module constant (S3 c3 fix).
        "collectionScheme": dict(LIVE_CAMPAIGN_SCHEME),
        "signalsToCollect": [Decimal(sid) for sid in signal_ids],
        "signalCount":      len(signal_ids),
        "vehicleId":        vehicle_id,
        "fleetId":          fleet_id or "",
        "description":      (
            "Live-vehicle D8 signal collection — "
            "created by live_vehicle_campaign.py"
        ),
        "owner":            "oem",
        "createdAt":        time.strftime("%Y-%m-%dT%H:%M:%S+00:00"),
    }


def _load_one_car(vehicles_tbl, vin: str) -> list[dict]:
    """Return the named car as a one-row roster, from its vehicles-table row.

    ``--vin`` mode: assign the campaign to one named car whether or not it is
    on the live roster (an owner test car, for instance). Fails closed when the
    car has no vehicles row or its row names a different VIN, so a typo can't
    create a campaign for a car that doesn't exist.
    """
    item = vehicles_tbl.get_item(Key={"vehicleId": vin}).get("Item")
    if not item:
        raise RuntimeError(f"--vin {vin}: no row in the vehicles table — nothing written")
    row_vin = item.get("vin")
    if row_vin != vin:
        raise RuntimeError(
            f"--vin {vin}: vehicles row names vin {row_vin!r} — nothing written"
        )
    return [{"vin": vin, "vehicleId": item.get("vehicleId", vin),
             "fleetId": item.get("fleetId", "")}]


def run(
    stage: str,
    apply: bool,
    session=None,  # inject for tests; None → real boto3
    print_fn=print,
    vin: str | None = None,
) -> list[str]:
    """Core logic.

    Returns the list of VINs for the cars named in the output: the live roster,
    or with ``vin`` only that one car (read from the vehicles table; the roster
    is not read). Raises if the source table is unreachable.  In dry-run mode
    (apply=False) no writes are made.
    """
    if session is None:
        import boto3  # noqa: PLC0415
        session = boto3.Session(region_name=_REGION_DEFAULT)

    ddb = session.resource("dynamodb")
    plan_tbl = ddb.Table(f"cms-{stage}-storage-live-plan")
    campaigns_tbl = ddb.Table(f"cms-{stage}-campaigns")
    catalog_tbl = ddb.Table(f"cms-{stage}-signal-catalog")

    if vin is not None:
        if not vin.strip():
            raise RuntimeError("--vin is empty — nothing written")
        roster = _load_one_car(ddb.Table(f"cms-{stage}-storage-vehicles"), vin)
        source = f"one car, --vin ({stage})"
    else:
        roster = _load_live_roster(plan_tbl)
        source = f"Live roster ({stage})"
    vins = [car["vin"] for car in roster]

    print_fn(f"{source}: {len(roster)} car(s)")
    for car in roster:
        print_fn(
            f"  {car.get('vehicleId', '?')!s:26s} "
            f"vin={car.get('vin', '?')!s:22s} "
            f"fleet={car.get('fleetId', '') or '—'}"
        )

    if not apply:
        if vin is not None:
            existing = campaigns_tbl.get_item(
                Key={"campaignId": f"{CAMPAIGN_NAME}-{vin}"}
            ).get("Item")
            print_fn(
                f"  existing {CAMPAIGN_NAME}-{vin}: "
                + (f"yes, status={existing.get('status')} (apply overwrites)" if existing else "none (apply creates)")
            )
        # Dry run: if there are live cars, resolve catalog IDs now (a Scan the
        # read-only guard admits) so operators can verify the catalog is populated
        # before running --apply.  Fails closed: any unresolvable D8 FQN raises
        # RuntimeError and the exit code is non-zero, catching a catalog gap
        # before a write-permitted --apply process touches anything.
        if roster:
            signal_ids = _build_signal_ids(catalog_tbl)
            print_fn(
                f"\n(dry run) D8 signal IDs resolved from catalog ({len(signal_ids)} signals): "
                + ", ".join(str(sid) for sid in signal_ids[:6])
                + ("…" if len(signal_ids) > 6 else "")
            )
        print_fn("(dry run — no campaign assignments written)")
        return vins

    # apply: resolve D8 FQNs to catalog signal IDs once, then write one item
    # per live car.  Fails closed if any FQN is absent from the catalog.
    signal_ids = _build_signal_ids(catalog_tbl)
    print_fn(
        f"\nCreating {len(roster)} campaign assignment(s) "
        f"({len(signal_ids)} D8 signals each) …"
    )
    for car in roster:
        vin = car["vin"]
        item = _campaign_item(
            vin=vin,
            vehicle_id=car.get("vehicleId", ""),
            fleet_id=car.get("fleetId", ""),
            stage=stage,
            signal_ids=signal_ids,
        )
        campaigns_tbl.put_item(Item=item)
        print_fn(f"  ✓ {vin}  → targetArn=vehicle:{vin}")

    print_fn(f"\n✅ {len(roster)} campaign assignment(s) written to cms-{stage}-campaigns")
    return vins


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=(
            "Create / assign the live-vehicle campaign to roster cars. "
            "Dry run by default (reads only).  Use --apply to write."
        )
    )
    parser.add_argument("--stage", default="staging", help="Deployment stage (default: staging)")
    parser.add_argument(
        "--apply", action="store_true",
        help="Write campaign assignments (default: dry run, reads only)"
    )
    parser.add_argument(
        "--vin", default=None,
        help=(
            "Assign the campaign to this one car only (read from the vehicles "
            "table; need not be on the live roster). Default: every live roster car."
        ),
    )
    args = parser.parse_args(argv)

    # Install the appropriate guard BEFORE any client is built.
    import readonly_guard  # noqa: PLC0415
    if not args.apply:
        readonly_guard.install_process_guard()
    else:
        readonly_guard.install_allowlist_guard(frozenset({"PutItem"}))

    try:
        vins = run(stage=args.stage, apply=args.apply, vin=args.vin)
    except Exception as exc:  # noqa: BLE001
        print(f"[error] {exc}", file=sys.stderr)
        return 1

    return 0


if __name__ == "__main__":
    sys.exit(main())
