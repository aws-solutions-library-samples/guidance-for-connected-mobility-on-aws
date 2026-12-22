#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Type existing vehicle things by model and give registry rows a ``timeZone`` (SDV OTA v1a D4, D8).

Spec: SDV OTA v1a D4 (one thing type per model, ``vehicleId`` searchable; the credential
provider's S3 grant is ``ota/artifacts/${credentials-iot:ThingTypeName}/*``) and D8
(``timeZone``, an IANA name on the vehicles row, read for install windows).

For every row in ``cms-<stage>-storage-vehicles`` whose VIN names an IoT thing:
  1. ``ensure_thing_type(<modelManifestName>)`` (once per model), then
     ``update_thing(thingName=<vin>, thingTypeName=<modelManifestName>)`` when the thing's
     type differs.
  2. ``timeZone``: set from ``--default-time-zone`` only on rows lacking one. Without the
     argument, rows lacking it are listed and not written.

A row whose ``modelManifestName`` is not a valid thing type name is reported and skipped:
its thing is never typed and its row is not written.

Modes
-----
(default) dry run   Prints every change. Reads only (Scan, DescribeThing).
--apply             Makes exactly the printed changes.

Before ``--apply`` on a stage, confirm live that ``ListThings(attributeName="vehicleId")``
still finds a typed thing (spec R-C6): the vehicleId uniqueness gate depends on it.

Thing names are printed as their last 4 characters only.
"""
from __future__ import annotations

import argparse
import os
import sys
from dataclasses import dataclass, field
from typing import Iterable, Optional

_HANDLER_DIR = os.path.join(
    os.path.dirname(os.path.abspath(__file__)),
    "..", "..", "modules", "cms_ui", "source", "handlers", "main_api",
)
if _HANDLER_DIR not in sys.path:
    sys.path.insert(0, _HANDLER_DIR)
from iot_device_policy import ensure_thing_type, validate_thing_type_name  # noqa: E402

_DEFAULT_REGION = "us-west-2"


def _last4(s: str) -> str:
    return s[-4:] if isinstance(s, str) and len(s) >= 4 else str(s)


def is_iana_time_zone(value) -> bool:
    """Same rule as main_api ``POST /api/v1/vehicles``: a name ``zoneinfo`` resolves."""
    if not isinstance(value, str) or not value or len(value) > 64:
        return False
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


@dataclass
class Plan:
    type_things: list = field(default_factory=list)   # (vehicleId, vin, thing type)
    set_time_zone: list = field(default_factory=list)  # (vehicleId, time zone)
    lacks_time_zone: list = field(default_factory=list)  # vehicleId, no default given
    skipped: list = field(default_factory=list)       # (vehicleId, reason)

    @property
    def thing_types(self) -> list:
        return sorted({t for _, _, t in self.type_things})


def scan_vehicles(table) -> Iterable[dict]:
    """Every row of the vehicles table, all pages."""
    kw: dict = {}
    while True:
        resp = table.scan(**kw)
        yield from resp.get("Items", [])
        key = resp.get("LastEvaluatedKey")
        if not key:
            return
        kw["ExclusiveStartKey"] = key


def _thing_type_of(iot, vin: str) -> tuple[bool, Optional[str]]:
    """(thing exists, its current type)."""
    try:
        thing = iot.describe_thing(thingName=vin)
    except iot.exceptions.ResourceNotFoundException:
        return False, None
    return True, thing.get("thingTypeName")


def build_plan(rows: Iterable[dict], iot, default_time_zone: Optional[str]) -> Plan:
    if default_time_zone is not None and not is_iana_time_zone(default_time_zone):
        raise ValueError(f"--default-time-zone {default_time_zone!r} is not a valid IANA time zone")
    plan = Plan()
    for row in rows:
        vid = row.get("vehicleId")
        vin = row.get("vin")
        if not isinstance(vin, str) or not vin:
            plan.skipped.append((vid, "no vin"))
            continue
        exists, current = _thing_type_of(iot, vin)
        if not exists:
            plan.skipped.append((vid, "no thing"))
            continue
        try:
            model = validate_thing_type_name(row.get("modelManifestName"))
        except ValueError as exc:
            plan.skipped.append((vid, str(exc)))
            continue
        if current != model:
            plan.type_things.append((vid, vin, model))
        if "timeZone" not in row:
            if default_time_zone is None:
                plan.lacks_time_zone.append(vid)
            else:
                plan.set_time_zone.append((vid, default_time_zone))
    return plan


def print_plan(plan: Plan, *, dry_run: bool, out=print) -> None:
    pfx = "[DRY-RUN] " if dry_run else ""
    for t in plan.thing_types:
        out(f"{pfx}ensure thing type {t} (vehicleId searchable)")
    for vid, vin, t in plan.type_things:
        out(f"{pfx}{vid} (...{_last4(vin)}): update_thing thingTypeName={t}")
    for vid, tz in plan.set_time_zone:
        out(f"{pfx}{vid}: set timeZone={tz}")
    for vid in plan.lacks_time_zone:
        out(f"[LACKS timeZone] {vid}: not written (pass --default-time-zone)")
    for vid, reason in plan.skipped:
        out(f"[SKIP] {vid}: {reason}")


def apply_plan(plan: Plan, iot, table) -> None:
    """Make exactly the planned changes. Any error stops the run (re-run is idempotent)."""
    for t in plan.thing_types:
        ensure_thing_type(iot, t)
    for _vid, vin, t in plan.type_things:
        iot.update_thing(thingName=vin, thingTypeName=t)
    for vid, tz in plan.set_time_zone:
        # Never over a value set since the scan, never onto a deleted row.
        table.update_item(
            Key={"vehicleId": vid},
            UpdateExpression="SET #tz = :tz",
            ConditionExpression="attribute_exists(vehicleId) AND attribute_not_exists(#tz)",
            ExpressionAttributeNames={"#tz": "timeZone"},
            ExpressionAttributeValues={":tz": tz},
        )


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--stage", required=True, choices=["staging", "prod"])
    p.add_argument("--region", default=_DEFAULT_REGION)
    p.add_argument("--profile", default=None)
    p.add_argument("--default-time-zone", default=None,
                   help="IANA name written to rows lacking timeZone. No default.")
    p.add_argument("--apply", action="store_true", default=False,
                   help="Write the changes. Without it, a dry run prints them.")
    args = p.parse_args(argv)

    import boto3
    session = boto3.Session(profile_name=args.profile, region_name=args.region)
    iot = session.client("iot")
    table = session.resource("dynamodb").Table(f"cms-{args.stage}-storage-vehicles")

    plan = build_plan(scan_vehicles(table), iot, args.default_time_zone)
    print_plan(plan, dry_run=not args.apply)
    if args.apply:
        apply_plan(plan, iot, table)
        print(f"applied: {len(plan.type_things)} thing(s) typed, "
              f"{len(plan.set_time_zone)} row(s) given timeZone")
    return 0


if __name__ == "__main__":
    sys.exit(main())
