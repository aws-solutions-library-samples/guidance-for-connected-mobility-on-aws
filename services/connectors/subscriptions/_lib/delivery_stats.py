# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Delivery statistics: write pull counters and read rolling window.

Spec: `.kiro/specs/2026-11-09-cs-data-products/interfaces.md` § _lib/delivery_stats.py

Item: PK subscription_id (S), SK sk = "day#<YYYY-MM-DD>" (S).
Attrs: product_id, delivered (N), withheld_<reason> (N), vins_<reason> (SS),
       vins_delivered (SS, omitted when empty), last_pull_at (S ISO-8601),
       expires_at (N epoch-s, day + 35 days).
"""
from __future__ import annotations

import logging
import os
from datetime import date, datetime, timedelta, timezone
from decimal import Decimal
from typing import Iterable, Mapping

from boto3.dynamodb.types import TypeDeserializer

_LOG = logging.getLogger(__name__)
_DES = TypeDeserializer()

STATS_TTL_DAYS = 35


def stats_table_name() -> str:
    """Return the stats table name from the environment (no fallback)."""
    name = os.environ.get("DELIVERY_STATS_TABLE_NAME")
    if not name:
        raise RuntimeError("DELIVERY_STATS_TABLE_NAME is not set")
    return name


def _des_item(item: dict) -> dict:
    return {k: _DES.deserialize(v) for k, v in item.items()}


def record_pull(
    *,
    client,
    table_name: str,
    subscription_id: str,
    product_id: str,
    now: datetime,
    delivered: int,
    withheld: Mapping[str, Mapping[str, int]],
    delivered_vins: Iterable[str] = (),
) -> None:
    """Write or update one day's stats row using DynamoDB ADD.

    withheld: reason → {vin: count}.
    Zero-count reasons produce no withheld_* attributes (spec MUST 3).
    Counters ADD across calls; VIN sets union across calls.
    delivered_vins: VINs actually served in this pull.  When non-empty, unioned
    into the row's ``vins_delivered`` SS attribute (omitted when empty).
    """
    day_str = now.strftime("%Y-%m-%d")

    # TTL: midnight UTC of (day + 35)
    expire_day = now.date() + timedelta(days=STATS_TTL_DAYS)
    expire_dt = datetime(expire_day.year, expire_day.month, expire_day.day,
                         tzinfo=timezone.utc)
    expires_at_epoch = int(expire_dt.timestamp())

    last_pull_ts = now.isoformat(timespec="milliseconds").replace("+00:00", "Z")

    add_parts: list[str] = ["delivered :delivered"]
    set_parts: list[str] = [
        "last_pull_at = :last_pull_at",
        "expires_at = :expires_at",
        "product_id = :product_id",
    ]
    eav: dict = {
        ":delivered": {"N": str(delivered)},
        ":last_pull_at": {"S": last_pull_ts},
        ":expires_at": {"N": str(expires_at_epoch)},
        ":product_id": {"S": product_id},
    }

    # vins_delivered: union the set of VINs served in this pull.
    _vins_delivered = list({v for v in delivered_vins if isinstance(v, str) and v})
    if _vins_delivered:
        add_parts.append("vins_delivered :vins_delivered")
        eav[":vins_delivered"] = {"SS": _vins_delivered}

    for reason, vin_counts in withheld.items():
        total = sum(vin_counts.values())
        if total == 0:
            continue  # zero withheld → no withheld_* attribute
        vins = {v for v, cnt in vin_counts.items() if cnt > 0}
        if not vins:
            continue

        w_tok = f":w_{reason}"
        v_tok = f":v_{reason}"
        add_parts.append(f"withheld_{reason} {w_tok}")
        eav[w_tok] = {"N": str(total)}
        add_parts.append(f"vins_{reason} {v_tok}")
        eav[v_tok] = {"SS": list(vins)}

    update_expr = f"ADD {', '.join(add_parts)} SET {', '.join(set_parts)}"

    client.update_item(
        TableName=table_name,
        Key={
            "subscription_id": {"S": subscription_id},
            "sk": {"S": f"day#{day_str}"},
        },
        UpdateExpression=update_expr,
        ExpressionAttributeValues=eav,
    )


def read_window(
    *,
    client,
    table_name: str,
    subscription_id: str,
    end: date,
    days: int = 7,
) -> list[dict]:
    """Return stats for `days` days ending at `end`, oldest first.

    Missing days are filled with zeros (delivered=Decimal(0), no withheld fields).
    """
    start = end - timedelta(days=days - 1)
    day_range = [start + timedelta(days=i) for i in range(days)]

    resp = client.query(
        TableName=table_name,
        KeyConditionExpression="subscription_id = :sid AND sk BETWEEN :start AND :end",
        ExpressionAttributeValues={
            ":sid": {"S": subscription_id},
            ":start": {"S": f"day#{start.isoformat()}"},
            ":end": {"S": f"day#{end.isoformat()}"},
        },
    )

    found: dict[str, dict] = {}
    for raw in resp.get("Items", []):
        item = _des_item(raw)
        sk = item.get("sk", "")
        if sk.startswith("day#"):
            found[sk[len("day#"):]] = item

    result: list[dict] = []
    for day in day_range:
        day_str = day.isoformat()
        if day_str in found:
            result.append(found[day_str])
        else:
            result.append({
                "subscription_id": subscription_id,
                "sk": f"day#{day_str}",
                "delivered": Decimal(0),
            })

    return result
