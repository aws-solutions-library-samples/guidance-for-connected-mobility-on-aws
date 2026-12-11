# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Seed synthetic driver records for the four stage-1 demo fleets.

Reads the committed cohort manifest
``platform-foundation/source/data-products/cohort-vins-demo-fleets-stage1.txt``
(or an override path) to determine which VINs belong to which demo fleet, then
creates one driver per vehicle for the delivery / field-service / city cohorts.

Fleet | Driver count (§ D9)
------+--------------------
demo-rental-carshare    |     0  (rental has no per-vehicle drivers in stage 1)
demo-lastmile-delivery  |   800  (1 driver per vehicle)
demo-field-service      |   300  (1 driver per vehicle)
demo-city-public        |   150  (1 driver per vehicle)
                        |------
                        | 1,250  total

Driver schema (matches ``cms-{stage}-storage-drivers`` live attribute union)
-----------------------------------------------------------------------------
driverId, assignedVehicleId, fleetId, firstName, lastName, email, phone,
licenseNumber, licenseClass, licenseState, licenseExpiry, hireDate, homeBase,
certifications, status, safetyScore, incidentCount, totalMiles, totalTrips,
yearsExperience, createdAt, updatedAt

All values are synthetic and deterministic (fixed seed; same manifest → same
drivers every run).

``assignedVehicleId`` convention
---------------------------------
For vehicles enrolled through ``admin_bulk_enroll``, CMS sets
``vehicleId = VIN``.  This script uses the same convention for all manifest
VINs so that Group 6's enroll step and this seed step stay in sync.

Idempotency
-----------
On re-run, ``--check-existing`` mode (default) skips any driverId that
already has a row in DDB.  To overwrite, pass ``--overwrite``.

Usage
-----
    # Dry-run (default): print plan, no DynamoDB writes
    DEPLOYMENT_STAGE=staging \\
        python3 deployment/scripts/seed_demo_fleet_drivers.py

    # Apply (live writes): explicit --apply and --account-id required
    DEPLOYMENT_STAGE=staging \\
        python3 deployment/scripts/seed_demo_fleet_drivers.py --apply \\
            --account-id <12 digits>

    # Overwrite existing rows AND write new ones (use with care)
    DEPLOYMENT_STAGE=staging \\
        python3 deployment/scripts/seed_demo_fleet_drivers.py --apply --overwrite \\
            --account-id <12 digits>
"""
from __future__ import annotations

import argparse
import hashlib
import os
import random
import re
import sys
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from decimal import Decimal
from pathlib import Path
from typing import Iterator

import boto3
from boto3.dynamodb.conditions import Attr, Key

# ---------------------------------------------------------------------------
# readonly_guard is in the same directory; ensure importable regardless of cwd.
# ---------------------------------------------------------------------------
_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))
import readonly_guard  # noqa: E402

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

REGION: str = os.environ.get("AWS_REGION", "us-west-2")
STAGE: str = os.environ.get("DEPLOYMENT_STAGE", "prod")
DRIVERS_TABLE: str = f"cms-{STAGE}-storage-drivers"

# Guard: only run against staging (never dev, test, or prod)
_ALLOWED_STAGES = frozenset({"staging"})

# Default manifest location relative to this script's repo root
# (script = cms/deployment/scripts/, repo root = cms/)
_DEFAULT_MANIFEST = (
    Path(__file__).resolve().parents[3]           # cms/../
    / "automotive-data-platform-on-aws"
    / "platform-foundation"
    / "source"
    / "data-products"
    / "cohort-vins-demo-fleets-stage1.txt"
)

# Fleets that receive drivers (rental intentionally excluded per § D9)
DRIVER_FLEETS: frozenset[str] = frozenset({
    "demo-lastmile-delivery",
    "demo-field-service",
    "demo-city-public",
})
RENTAL_FLEET: str = "demo-rental-carshare"

# Driver ID prefix per fleet slug (for deterministic IDs)
_FLEET_PREFIX: dict[str, str] = {
    "demo-lastmile-delivery": "DEL",
    "demo-field-service":     "FLD",
    "demo-city-public":       "CTY",
}

# Reproducibility seed — never change without re-generating and re-seeding
_DRIVER_RNG_SEED: str = "demo-fleet-drivers-stage1-v1"

# ---------------------------------------------------------------------------
# Apply safety gate (spec § D common rules)
# ---------------------------------------------------------------------------

_ACCOUNT_RE = re.compile(r"^\d{12}$")


def _assert_apply_safe(account_id: str | None) -> None:
    """Refuse ``--apply`` unless STAGE ∈ _ALLOWED_STAGES and the STS account
    matches ``account_id``.

    Called once in ``main()`` immediately after argument parsing, before any
    mutating DynamoDB call. Exit 2 = refused before any write.
    """
    if STAGE not in _ALLOWED_STAGES:
        print(
            f"REFUSED: --apply refuses stage={STAGE!r}; "
            f"allowed stages: {sorted(_ALLOWED_STAGES)}",
            file=sys.stderr,
        )
        sys.exit(2)
    if not account_id or not _ACCOUNT_RE.fullmatch(account_id):
        print(
            "REFUSED: --apply needs --account-id (12-digit staging account ID, "
            "checked against sts:GetCallerIdentity)",
            file=sys.stderr,
        )
        sys.exit(2)
    sts = boto3.client("sts", region_name=REGION)
    try:
        live = sts.get_caller_identity()["Account"]
    except Exception as exc:  # noqa: BLE001
        # Catch BotoCoreError, ClientError, and any other credential failure.
        import botocore.exceptions as _bce  # noqa: PLC0415
        if isinstance(exc, (_bce.BotoCoreError, _bce.ClientError)):
            print(
                f"REFUSED: STS error while checking credentials: {exc}",
                file=sys.stderr,
            )
        else:
            print(
                f"REFUSED: unexpected error from sts:GetCallerIdentity: {exc!r}",
                file=sys.stderr,
            )
        sys.exit(2)
    if live != account_id:
        print(
            f"REFUSED: credentials are for account {live!r}, not --account-id "
            f"{account_id!r}; refusing to write.",
            file=sys.stderr,
        )
        sys.exit(2)

# ---------------------------------------------------------------------------
# Synthetic data tables
# ---------------------------------------------------------------------------

_FIRST_NAMES = [
    "James", "Maria", "Robert", "Linda", "Michael", "Sarah", "David", "Jennifer",
    "Carlos", "Emily", "William", "Jessica", "Daniel", "Ashley", "Jose", "Amanda",
    "Kevin", "Stephanie", "Brian", "Nicole", "Marcus", "Rachel", "Anthony", "Michelle",
    "Thomas", "Laura", "Christopher", "Angela", "Jason", "Megan", "Ryan", "Brittany",
    "Eric", "Samantha", "Tyler", "Rebecca", "Brandon", "Katherine", "Aaron", "Heather",
    "Derek", "Christina", "Travis", "Amber", "Cody", "Tiffany", "Shane", "Crystal",
    "Dustin", "Vanessa",
]
_LAST_NAMES = [
    "Smith", "Johnson", "Williams", "Brown", "Jones", "Garcia", "Miller", "Davis",
    "Rodriguez", "Martinez", "Anderson", "Taylor", "Thomas", "Moore", "Jackson",
    "Martin", "Lee", "Thompson", "White", "Harris", "Clark", "Lewis", "Robinson",
    "Walker", "Young", "Allen", "King", "Wright", "Scott", "Torres", "Hill",
    "Green", "Adams", "Baker", "Nelson", "Carter", "Mitchell", "Perez", "Roberts",
    "Turner",
]
_LICENSE_CLASSES = [("CDL-A", 0.30), ("CDL-B", 0.25), ("Class C", 0.35), ("Class D", 0.10)]
_CERTIFICATIONS = ["HAZMAT", "Tanker", "Doubles/Triples", "Passenger", "School Bus", "Air Brake"]
_HOME_BASES = [
    "Dallas", "Houston", "Phoenix", "Atlanta", "Chicago", "Miami",
    "Denver", "Seattle", "Portland", "Las Vegas",
]
_LICENSE_STATES = ["TX", "CA", "FL", "NY", "IL", "OH", "GA", "NC", "MI", "AZ",
                    "NV", "WA", "OR", "CO"]
_STATUSES = [("active", 0.60), ("active", 0.20), ("on_leave", 0.12), ("terminated", 0.08)]
# Note: "active" appears twice to weight it to 80%; the rng.choices weights handle it.


# ---------------------------------------------------------------------------
# Manifest loading
# ---------------------------------------------------------------------------

def load_manifest(manifest_path: Path) -> dict[str, list[str]]:
    """Return {fleet_slug: [vin, ...]} from the committed manifest.

    Only includes fleets in DRIVER_FLEETS (rental is excluded by design).
    """
    fleet_vins: dict[str, list[str]] = defaultdict(list)
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) != 3:
            raise ValueError(f"malformed manifest line: {line!r}")
        vin, fleet_slug, _source = parts
        if fleet_slug in DRIVER_FLEETS:
            fleet_vins[fleet_slug].append(vin)
    return dict(fleet_vins)


def load_cms_existing_vins(manifest_path: Path) -> frozenset[str]:
    """Return the set of VINs whose source column is 'cms-existing'.

    These are vehicles already in the CMS storage-vehicles table; their
    vehicleId differs from their VIN (e.g. VEH-CS-DEMO-*) and must be
    resolved at seed-time via the vin-index GSI.  Only VINs in DRIVER_FLEETS
    are included (rental is excluded by the same logic as load_manifest).
    """
    vins: set[str] = set()
    for line in manifest_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split("\t")
        if len(parts) != 3:
            raise ValueError(f"malformed manifest line: {line!r}")
        vin, fleet_slug, source = parts
        if fleet_slug in DRIVER_FLEETS and source == "cms-existing":
            vins.add(vin)
    return frozenset(vins)


# ---------------------------------------------------------------------------
# vehicleId resolution helpers (for cms-existing rows)
# ---------------------------------------------------------------------------

def resolve_vehicle_ids_for_existing(
    cms_existing_vins: frozenset[str] | set[str],
    ddb_resource,
    stage: str,
) -> dict[str, str]:
    """Query vin-index GSI to resolve vehicleId for each cms-existing VIN.

    Returns {vin: vehicleId}.  VINs not found in the table are omitted;
    callers treat a missing key as "keep assignedVehicleId = VIN" per the
    admin_bulk_enroll convention (vehicles enrolled but not yet in CMS keep
    vehicleId == VIN until Group 6 runs enroll).
    """
    if not cms_existing_vins:
        return {}
    table = ddb_resource.Table(f"cms-{stage}-storage-vehicles")
    resolved: dict[str, str] = {}
    for vin in sorted(cms_existing_vins):          # deterministic order
        resp = table.query(
            IndexName="vin-index",
            KeyConditionExpression=Key("vin").eq(vin),
            ProjectionExpression="vehicleId, #v",
            ExpressionAttributeNames={"#v": "vin"},
        )
        items = resp.get("Items", [])
        if items:
            resolved[vin] = items[0]["vehicleId"]
    return resolved


def get_assigned_vehicle_ids(ddb_resource) -> frozenset[str]:
    """Scan the drivers table once; return the set of assignedVehicleId values.

    Used to skip vehicles that already have a driver so the seed is safe to
    re-run (idempotent per-vehicle, not just per-driverId).
    """
    table = ddb_resource.Table(DRIVERS_TABLE)
    assigned: set[str] = set()
    kwargs: dict = {
        "ProjectionExpression": "assignedVehicleId",
        "FilterExpression": Attr("assignedVehicleId").exists(),
    }
    while True:
        resp = table.scan(**kwargs)
        for item in resp.get("Items", []):
            vid = item.get("assignedVehicleId")
            if vid:
                assigned.add(vid)
        token = resp.get("LastEvaluatedKey")
        if not token:
            break
        kwargs["ExclusiveStartKey"] = token
    return frozenset(assigned)


# ---------------------------------------------------------------------------
# Driver generation
# ---------------------------------------------------------------------------

def _driver_id(fleet_slug: str, seq: int) -> str:
    prefix = _FLEET_PREFIX[fleet_slug]
    return f"DRV-{prefix}-{seq:04d}"


def generate_drivers(
    fleet_vins: dict[str, list[str]],
    *,
    reference_date: datetime | None = None,
) -> list[dict]:
    """Generate one deterministic driver per VIN in each driver fleet.

    Each driver's attributes are seeded from (fleet_slug, ordinal) so that
    the full set is reproducible and adding a new fleet never changes
    existing drivers.

    *reference_date* is the "now" used for hire-date relative calculations and
    for ``createdAt``/``updatedAt``.  It defaults to a fixed anchor date so
    that the output is byte-reproducible across runs.  Pass
    ``datetime.now(timezone.utc)`` explicitly to get wall-clock timestamps.
    """
    rng = random.Random(_DRIVER_RNG_SEED)
    # Fixed anchor date — makes createdAt/updatedAt deterministic.
    # Chosen as the day after the manifest commit date (2026-10-02).
    now = reference_date or datetime(2026, 10, 3, 0, 0, 0, tzinfo=timezone.utc)
    drivers: list[dict] = []

    for fleet_slug in sorted(DRIVER_FLEETS):  # deterministic iteration order
        vins = fleet_vins.get(fleet_slug, [])
        for seq, vin in enumerate(vins, start=1):
            # Per-driver sub-seed: isolates each driver's RNG so reordering
            # fleets never changes within-fleet drivers.
            driver_rng = random.Random(
                hashlib.sha256(f"{_DRIVER_RNG_SEED}:{fleet_slug}:{seq}".encode()).digest()
            )

            first = driver_rng.choice(_FIRST_NAMES)
            last = driver_rng.choice(_LAST_NAMES)
            hire_date = now - timedelta(days=driver_rng.randint(180, 2500))
            license_class = driver_rng.choices(
                [lc[0] for lc in _LICENSE_CLASSES],
                [lc[1] for lc in _LICENSE_CLASSES],
            )[0]
            certs = (
                driver_rng.sample(_CERTIFICATIONS, k=driver_rng.randint(0, 3))
                if "CDL" in license_class
                else []
            )
            years_exp = driver_rng.randint(1, 25)
            base_score = driver_rng.gauss(82.0, 10.0)
            safety_score = round(max(40.0, min(100.0, base_score)), 1)
            status = driver_rng.choices(
                ["active", "on_leave", "terminated"],
                [0.80, 0.12, 0.08],
            )[0]

            driver: dict = {
                "driverId":          _driver_id(fleet_slug, seq),
                "assignedVehicleId": vin,   # vehicleId = VIN per admin_bulk_enroll convention
                "fleetId":           fleet_slug,
                "firstName":         first,
                "lastName":          last,
                "email":             f"{first.lower()}.{last.lower()}.{seq}@example.com",
                "phone":             f"555-{driver_rng.randint(1000, 9999)}",
                "licenseNumber":     f"DL-{license_class.replace(' ', '')}-{driver_rng.randint(100_000, 999_999)}",
                "licenseClass":      license_class,
                "licenseState":      driver_rng.choice(_LICENSE_STATES),
                "licenseExpiry":     (now + timedelta(days=driver_rng.randint(30, 1200))).strftime("%Y-%m-%d"),
                "hireDate":          hire_date.strftime("%Y-%m-%d"),
                "homeBase":          driver_rng.choice(_HOME_BASES),
                "certifications":    certs,
                "status":            status,
                "safetyScore":       Decimal(str(safety_score)),
                "incidentCount":     driver_rng.randint(0, 8),
                "totalMiles":        driver_rng.randint(5_000, 500_000),
                "totalTrips":        driver_rng.randint(50, 5_000),
                "yearsExperience":   years_exp,
                "createdAt":         hire_date.isoformat(),
                "updatedAt":         now.isoformat(),
            }
            # Omit empty certifications list to match live schema convention
            if not driver["certifications"]:
                del driver["certifications"]
            drivers.append(driver)

    return drivers


# ---------------------------------------------------------------------------
# DynamoDB write
# ---------------------------------------------------------------------------

def _existing_driver_ids(ddb_resource, batch_size: int = 100) -> set[str]:
    """Scan the drivers table and return all driverIds with the DRV-DEL/FLD/CTY prefix."""
    table = ddb_resource.Table(DRIVERS_TABLE)
    existing: set[str] = set()
    kwargs: dict = {
        "ProjectionExpression": "driverId",
        "FilterExpression": (
            "begins_with(driverId, :p1) OR "
            "begins_with(driverId, :p2) OR "
            "begins_with(driverId, :p3)"
        ),
        "ExpressionAttributeValues": {
            ":p1": "DRV-DEL-",
            ":p2": "DRV-FLD-",
            ":p3": "DRV-CTY-",
        },
    }
    while True:
        resp = table.scan(**kwargs)
        for item in resp.get("Items", []):
            existing.add(item["driverId"])
        token = resp.get("LastEvaluatedKey")
        if not token:
            break
        kwargs["ExclusiveStartKey"] = token
    return existing


def seed_drivers(
    drivers: list[dict],
    *,
    dry_run: bool = True,
    overwrite: bool = False,
    cms_existing_vins: frozenset[str] | set[str] | None = None,
) -> dict[str, int]:
    """Write drivers to DDB. Returns counts: written, skipped, skipped_assigned, total.

    When *cms_existing_vins* is supplied the function:
      1. Queries the vin-index GSI for each VIN to resolve the real vehicleId
         (vehicles not yet in CMS keep vehicleId = VIN per admin_bulk_enroll).
      2. Scans the drivers table once to find vehicles that already have a
         driver assigned; those drivers are skipped and counted separately.

    Both reads happen even in dry-run so the counts in the plan output are
    accurate.
    """
    if not dry_run and STAGE not in _ALLOWED_STAGES:
        raise RuntimeError(
            f"Refusing to write to stage={STAGE!r}. "
            f"Allowed stages: {sorted(_ALLOWED_STAGES)}"
        )

    ddb = boto3.resource("dynamodb", region_name=REGION)

    # ── Step 1: resolve vehicleIds for cms-existing VINs ─────────────────
    resolved_map: dict[str, str] = {}
    already_assigned: frozenset[str] = frozenset()
    if cms_existing_vins:
        resolved_map = resolve_vehicle_ids_for_existing(cms_existing_vins, ddb, STAGE)
        already_assigned = get_assigned_vehicle_ids(ddb)
        # cms-existing VINs that could not be resolved via vin-index are a hard
        # failure in apply mode: they mean a vehicle that is supposed to be in CMS
        # is not, so binding a driver to the VIN directly creates a dangling
        # assignedVehicleId. (In dry-run, we report the gap but continue.)
        unresolved = sorted(cms_existing_vins - set(resolved_map.keys()))
        if unresolved and not dry_run:
            raise RuntimeError(
                f"cms-existing VIN(s) not found via vin-index GSI in "
                f"cms-{STAGE}-storage-vehicles: {unresolved}. "
                "Run after Group 6 enroll step, or remove these VINs from the manifest."
            )

    # Apply vehicleId resolution (shallow copy; do not mutate caller's dicts)
    resolved_drivers: list[dict] = []
    for d in drivers:
        d = dict(d)
        vin = d["assignedVehicleId"]          # always VIN at this point
        if vin in resolved_map:
            d["assignedVehicleId"] = resolved_map[vin]
        resolved_drivers.append(d)

    # ── Step 2: skip vehicles that already have a driver ─────────────────
    skipped_assigned = 0
    after_skip: list[dict] = []
    for d in resolved_drivers:
        if d["assignedVehicleId"] in already_assigned:
            skipped_assigned += 1
        else:
            after_skip.append(d)

    # ── Step 3: skip driver rows that already exist (idempotency) ─────────
    existing_ids: set[str] = set()
    if not dry_run and not overwrite:
        existing_ids = _existing_driver_ids(ddb)

    to_write = [d for d in after_skip if overwrite or d["driverId"] not in existing_ids]
    skipped_existing = len(after_skip) - len(to_write)

    n_resolved = len(resolved_map)
    n_cms_existing = len(cms_existing_vins) if cms_existing_vins else 0
    n_not_yet_in_cms = n_cms_existing - n_resolved

    if dry_run:
        print(f"DRY-RUN: would write {len(to_write)} drivers to {DRIVERS_TABLE}")
        print(f"  skipped {skipped_existing} already-existing driver rows")
        print(f"  skipped {skipped_assigned} vehicles with an existing driver assignment")
        if cms_existing_vins:
            print(f"  resolved {n_resolved} vehicleIds via vin-index GSI "
                  f"({n_not_yet_in_cms} cms-existing VINs not yet in CMS → "
                  f"would FAIL in apply mode)")
        print(f"  total={len(drivers)}")
        for d in to_write[:5]:
            print(f"  + {d['driverId']:15s}  fleet={d['fleetId']:28s}  "
                  f"vehicle={d['assignedVehicleId']}")
        if len(to_write) > 5:
            print(f"  ... and {len(to_write) - 5} more")
        return {
            "written": 0,
            "skipped": skipped_existing,
            "skipped_assigned": skipped_assigned,
            "resolved": n_resolved,
            "dry_run_planned": len(to_write),
        }

    table = ddb.Table(DRIVERS_TABLE)
    with table.batch_writer() as batch:
        for d in to_write:
            batch.put_item(Item=d)

    return {
        "written": len(to_write),
        "skipped": skipped_existing,
        "skipped_assigned": skipped_assigned,
        "resolved": n_resolved,
        "total": len(drivers),
    }


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter,
    )
    parser.add_argument(
        "--manifest", default=str(_DEFAULT_MANIFEST), metavar="PATH",
        help="Path to cohort-vins-demo-fleets-stage1.txt",
    )
    parser.add_argument(
        "--apply", action="store_true",
        help="Execute live writes to DynamoDB (default: dry-run)",
    )
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Print plan; do not write to DynamoDB (default behaviour)",
    )
    parser.add_argument(
        "--overwrite", action="store_true",
        help="When combined with --apply: re-write rows that already exist",
    )
    parser.add_argument(
        "--account-id", dest="account_id", metavar="ACCOUNT_ID",
        help=(
            "12-digit AWS account ID, checked against sts:GetCallerIdentity "
            "before any write (required with --apply)"
        ),
    )
    args = parser.parse_args(argv)

    # --apply is the only flag that opts in to live writes; --overwrite extends it.
    dry_run: bool = not args.apply

    # Install the read-only guard in dry-run mode so every boto3 call made by
    # this process (directly or through a library) is provably non-mutating.
    # In apply mode, verify stage and account before any AWS write.
    if dry_run:
        readonly_guard.install_process_guard()
    else:
        _assert_apply_safe(args.account_id)

    manifest_path = Path(args.manifest)
    if not manifest_path.exists():
        print(f"ERROR: manifest not found: {manifest_path}", file=sys.stderr)
        print("  Run generate_demo_fleet_cohort.py first, or pass --manifest PATH",
              file=sys.stderr)
        return 1

    fleet_vins = load_manifest(manifest_path)
    cms_existing = load_cms_existing_vins(manifest_path)
    drivers = generate_drivers(fleet_vins)

    total = len(drivers)
    per_fleet = {}
    from collections import Counter
    fleet_counts = Counter(d["fleetId"] for d in drivers)

    print(f"Driver seed plan ({'DRY-RUN' if dry_run else 'LIVE'})")
    print(f"  region        = {REGION}")
    print(f"  stage         = {STAGE}")
    print(f"  table         = {DRIVERS_TABLE}")
    print(f"  manifest      = {manifest_path}")
    print(f"  total drivers = {total}")
    print("  Per fleet:")
    for fleet_slug in sorted(DRIVER_FLEETS):
        print(f"    {fleet_slug:30s}  {fleet_counts.get(fleet_slug, 0):4d}")
    print(f"  Rental fleet  = 0 drivers (§D9: rental has no assigned drivers in stage 1)")
    print("=" * 72)

    counts = seed_drivers(drivers, dry_run=dry_run, overwrite=args.overwrite,
                          cms_existing_vins=cms_existing)

    if dry_run:
        print("✅  Dry-run complete — no DynamoDB writes")
    else:
        print(f"✅  Seeded {counts['written']} drivers "
              f"(skipped {counts['skipped']} existing)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
