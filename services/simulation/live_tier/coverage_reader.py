# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Read-side helpers for the live-tier coverage table.

Coverage table: ``cms-{stage}-storage-record-coverage``
  PK  vehicleId   (S)
  SK  coverageKey (S) — ``"<source>#<fromDate>"`` e.g. ``"live#2026-10-09"``

See ``deployment/scripts/_lib/record_coverage.py`` for the write-side and the
``KINDS_BY_SOURCE`` constant.
"""
from __future__ import annotations

from typing import Any, Optional

from boto3.dynamodb.conditions import Key


def open_live_interval(
    coverage_table: Any,
    vehicle_id: str,
    day: str,
) -> Optional[dict]:
    """Return the live coverage interval that contains ``day``, or ``None``.

    A live interval contains ``day`` when:
    * ``fromDate <= day``  (inclusive lower bound)
    * ``untilDate`` is absent (open interval) OR ``day < untilDate`` (exclusive upper bound)

    Only rows whose ``coverageKey`` starts with ``"live#"`` are examined.
    All pages are fetched before evaluating (paged via ``ExclusiveStartKey``).

    Args:
        coverage_table: A boto3 DynamoDB ``Table`` resource.
        vehicle_id:     The vehicle to query.
        day:            An ISO-8601 date string ``"YYYY-MM-DD"``.

    Returns:
        The matching item as a plain ``dict``, or ``None`` if no live interval
        contains ``day``.
    """
    from boto3.dynamodb.conditions import Key

    kwargs: dict = {
        "KeyConditionExpression": (
            Key("vehicleId").eq(vehicle_id)
            & Key("coverageKey").begins_with("live#")
        ),
    }
    items: list[dict] = []
    while True:
        resp = coverage_table.query(**kwargs)
        items.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek

    for item in items:
        from_date = str(item.get("fromDate", ""))
        until_date = item.get("untilDate")

        # fromDate <= day (inclusive lower bound)
        if not from_date or from_date > day:
            continue

        # untilDate absent (open) OR day < untilDate (exclusive upper bound)
        if until_date and day >= str(until_date):
            continue

        return dict(item)

    return None
