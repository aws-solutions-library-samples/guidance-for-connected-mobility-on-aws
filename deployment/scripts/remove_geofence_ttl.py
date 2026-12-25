# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Remove the 90-day ``ttl`` from existing geofence rows (spec 2026-12-12-geofencing D13 item 1).

``_create_geofence`` used to write ``ttl = now + 90 days`` and the table's TTL is on ``ttl``, so
DynamoDB deleted every fence 90 days after it was drawn
(issues/2026-12-12-geofence-rows-90-day-ttl/). The Lambda no longer writes it; this one-off script
removes it from rows that already carry it. The table's TTL setting is left as it is: a row
without the attribute never expires.

Usage::

    # Dry run (default): list the rows that carry ttl; nothing written.
    python3 remove_geofence_ttl.py --stage staging --region us-west-2

    # Write: one conditional UpdateItem (REMOVE ttl, attribute_exists(ttl)) per row.
    python3 remove_geofence_ttl.py --stage staging --region us-west-2 \\
        --apply --account-id <your-account-id>

Prints one line per row (``would remove`` / ``removed`` / ``skipped (ttl already gone)``) and a
count. Idempotent: a second ``--apply`` changes 0 rows. The scan follows ``LastEvaluatedKey``.
``--apply`` needs ``--account-id`` equal to the STS caller's account (exit 2 otherwise); without
``--apply`` the repo's ``readonly_guard`` is installed so no write can happen.
Exit: 0 done; 1 a row failed to update; 2 refused.
"""
from __future__ import annotations

import argparse
import datetime
import sys

import boto3
from botocore.exceptions import ClientError

PAGE_LIMIT: int | None = None  # None = DynamoDB default page; tests set 1 to force pages


def rows_with_ttl(client, table: str) -> list[dict]:
    """Every row carrying ``ttl`` (paginated Scan, projection geofenceId/vehicleId/ttl)."""
    kwargs = {
        "TableName": table,
        "FilterExpression": "attribute_exists(#t)",
        "ProjectionExpression": "geofenceId, vehicleId, #t",
        "ExpressionAttributeNames": {"#t": "ttl"},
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


def _expiry(item: dict) -> str:
    try:
        return datetime.datetime.fromtimestamp(int(item["ttl"]["N"]), datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    except (KeyError, ValueError):
        return "?"


def remove_ttl(client, table: str, apply: bool, out=print) -> tuple[int, int]:
    """``(changed, failed)``. Dry run returns the number that would change."""
    changed = failed = 0
    for item in rows_with_ttl(client, table):
        gf = item["geofenceId"]["S"]
        vid = item.get("vehicleId", {}).get("S", "?")
        label = f"{gf} vehicleId={vid} expires={_expiry(item)}"
        if not apply:
            out(f"would remove ttl: {label}")
            changed += 1
            continue
        try:
            client.update_item(
                TableName=table,
                Key={"geofenceId": {"S": gf}},
                UpdateExpression="REMOVE #t",
                ConditionExpression="attribute_exists(#t)",
                ExpressionAttributeNames={"#t": "ttl"},
            )
        except ClientError as e:
            if e.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                out(f"skipped (ttl already gone): {gf}")
                continue
            out(f"FAILED: {gf}: {e.response.get('Error', {}).get('Code')}")
            failed += 1
            continue
        out(f"removed ttl: {label}")
        changed += 1
    verb = "changed" if apply else "would change"
    out(f"{verb}: {changed} row(s); failed: {failed}")
    return changed, failed


def parse_args(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--stage", required=True)
    p.add_argument("--region", required=True)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--account-id")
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
    _, failed = remove_ttl(client, f"cms-{a.stage}-storage-geofences", a.apply)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(run())
