# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Migrate existing geofence rows to schema 2 (spec 2026-12-12-geofencing D10).

For each row without ``schemaVersion``: ``SET schemaVersion = 2``, ``scope`` (``all`` when
``vehicleId`` is ``ALL``, else ``vehicle``), ``shape = circle``, ``rules = [{type: exit}]`` (today's
behaviour: an event when the car leaves the circle), ``version = 1``, and ``REMOVE ttl`` so the fence
no longer expires (F5). Every other attribute is kept; inactive rows are migrated too and stay
inactive. Each write is conditional on ``attribute_not_exists(schemaVersion)``, so a row migrated or
rewritten by the API between the Scan and the write is skipped, and a second ``--apply`` changes 0.
A row with no ``vehicleId`` is reported and left alone (it must never be widened to every car).

Usage::

    # Dry run (default): list the rows that would change; nothing written.
    python3 migrate_geofences_v2.py --stage staging --region us-west-2

    # Write, with a JSON report of every row changed:
    python3 migrate_geofences_v2.py --stage staging --region us-west-2 \\
        --apply --account-id <your-account-id> --report migration-report.json

``--apply`` needs ``--account-id`` equal to the STS caller's account (exit 2 otherwise); without
``--apply`` the repo's ``readonly_guard`` is installed so no write can happen.
Exit: 0 done; 1 a row failed to update; 2 refused.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys

import boto3
from botocore.exceptions import ClientError

PAGE_LIMIT: int | None = None  # None = DynamoDB default page; tests set 1 to force pages

_UPDATE = ("SET schemaVersion = :two, #sc = :scope, #sh = :circle, #r = :rules, version = :one "
           "REMOVE #t")
_CONDITION = "attribute_not_exists(schemaVersion)"


def old_rows(client, table: str) -> list[dict]:
    """Every row without ``schemaVersion`` (paginated Scan, follows ``LastEvaluatedKey``)."""
    kwargs = {
        "TableName": table,
        "FilterExpression": "attribute_not_exists(schemaVersion)",
        "ProjectionExpression": "geofenceId, vehicleId, active, #n, radiusKm",
        "ExpressionAttributeNames": {"#n": "name"},
    }
    if PAGE_LIMIT:
        kwargs["Limit"] = PAGE_LIMIT
    out: list[dict] = []
    while True:
        resp = client.scan(**kwargs)
        out.extend(resp.get("Items", []))
        last = resp.get("LastEvaluatedKey")
        if not last:
            return out
        kwargs["ExclusiveStartKey"] = last


_SERVICES_COMMANDS = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", "services", "commands"))
MIN_RADIUS_KM, MAX_RADIUS_KM = 0.05, 100.0  # FenceGeometry / geofence_validation.validate_circle


def engine_refusal(item: dict) -> str | None:
    """Why the engine would refuse this row once migrated (name S16, radius 0.05-100 km), else None.

    The name check is the API's ``geofence_validation.validate_name``, which mirrors the engine's
    ``FenceRow.checkName``. Reported in the dry run so the operator sees these rows before ``--apply``
    (review g3 cycle 1 suggestion); the row is still migrated.
    """
    if _SERVICES_COMMANDS not in sys.path:
        sys.path.insert(0, _SERVICES_COMMANDS)
    import geofence_validation as gv  # noqa: PLC0415  (pure, no AWS)

    attr = item.get("name") or {}
    try:
        gv.validate_name(attr.get("S") if "S" in attr else None)
    except gv.FenceInvalid as e:
        return str(e)
    raw = item.get("radiusKm") or {}
    try:
        radius = float(raw.get("N", raw.get("S")))
    except (TypeError, ValueError):
        return "radiusKm is not a number"
    if not math.isfinite(radius) or not (MIN_RADIUS_KM <= radius <= MAX_RADIUS_KM):
        return "radiusKm must be a number from 0.05 to 100"
    return None


def migrate(client, table: str, apply: bool, out=print, report: list | None = None) -> tuple[int, int]:
    """``(changed, failed)``. Dry run returns the number that would change. ``report``, when given,
    receives one dict per row changed (``geofenceId``, ``vehicleId``, ``scope``, ``active``)."""
    changed = failed = 0
    for item in old_rows(client, table):
        gf = item["geofenceId"]["S"]
        vid = item.get("vehicleId", {}).get("S")
        active = item.get("active", {}).get("BOOL", True)
        if not vid:
            out(f"skipped (no vehicleId, not migrated): {gf}")
            continue
        scope = "all" if vid == "ALL" else "vehicle"
        label = f"{gf} vehicleId={vid} scope={scope} active={active}"
        if apply:
            try:
                client.update_item(
                    TableName=table,
                    Key={"geofenceId": {"S": gf}},
                    UpdateExpression=_UPDATE,
                    ConditionExpression=_CONDITION,
                    ExpressionAttributeNames={"#sc": "scope", "#sh": "shape", "#r": "rules", "#t": "ttl"},
                    ExpressionAttributeValues={
                        ":two": {"N": "2"}, ":one": {"N": "1"}, ":scope": {"S": scope},
                        ":circle": {"S": "circle"},
                        ":rules": {"L": [{"M": {"type": {"S": "exit"}}}]},
                    },
                )
            except ClientError as e:
                code = e.response.get("Error", {}).get("Code")
                if code == "ConditionalCheckFailedException":
                    out(f"skipped (already schema 2): {gf}")
                    continue
                out(f"FAILED: {gf}: {code}")
                failed += 1
                continue
        out(f"{'migrated' if apply else 'would migrate'}: {label}")
        refusal = engine_refusal(item)
        if refusal:
            out(f"would be refused by the engine: {refusal}: {gf}")
        changed += 1
        if report is not None:
            report.append({"geofenceId": gf, "vehicleId": vid, "scope": scope, "active": active})
    verb = "changed" if apply else "would change"
    out(f"{verb}: {changed} row(s); failed: {failed}")
    return changed, failed


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--stage", required=True)
    p.add_argument("--region", required=True)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--account-id")
    p.add_argument("--report", help="write a JSON list of every row changed to this path")
    a = p.parse_args(argv)
    if a.apply and not a.account_id:
        p.error("--apply requires --account-id")
    return a


def run(argv=None, session=None) -> int:
    a = parse_args(argv)
    session = session or boto3.Session(region_name=a.region)
    if a.apply:
        actual = session.client("sts", region_name=a.region).get_caller_identity()["Account"]
        if actual != a.account_id:
            print(f"REFUSED: STS account {actual!r} != --account-id {a.account_id!r}", file=sys.stderr)
            return 2
    else:
        import readonly_guard  # noqa: PLC0415
        readonly_guard.install_process_guard()
    client = session.client("dynamodb", region_name=a.region)
    entries: list[dict] = []
    _, failed = migrate(client, f"cms-{a.stage}-storage-geofences", a.apply, report=entries)
    if a.report:
        with open(a.report, "w", encoding="utf-8") as f:
            json.dump(entries, f, indent=2)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run())
