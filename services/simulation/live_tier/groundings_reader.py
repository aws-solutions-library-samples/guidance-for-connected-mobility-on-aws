# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Open groundings of one vehicle, for the live-tier dispatcher.

Table ``cms-{stage}-storage-vehicle-groundings`` (storage_stack.py): partition key
``vehicleId``, sort key ``actionId``. The only writer is Fleet Intelligence
(``services/fleet_intelligence/groundings.py``): a grounding is written with
``openFleetId``; return to service sets ``returnedAt`` and removes ``openFleetId`` in one
update. A row showing either sign of being open (``openFleetId`` present, or no
``returnedAt``) counts as open, so a half-written row keeps the vehicle off the road.
"""
from __future__ import annotations

from typing import Any

from boto3.dynamodb.conditions import Key


def open_grounding_ids(table: Any, vehicle_id: str) -> list[str]:
    """The ``actionId`` of every open grounding on ``vehicle_id``, sorted.

    Reads every page with a strongly consistent Query, so a grounding written a moment
    before is seen. Raises on any read error: the caller decides what a failed read means
    (the dispatcher defers the drive rather than start it unchecked).
    """
    kwargs: dict = {
        "KeyConditionExpression": Key("vehicleId").eq(vehicle_id),
        "ConsistentRead": True,
        "ProjectionExpression": "actionId, openFleetId, returnedAt",
    }
    open_ids: list[str] = []
    while True:
        resp = table.query(**kwargs)
        for row in resp.get("Items", []):
            if "openFleetId" in row or not row.get("returnedAt"):
                open_ids.append(str(row.get("actionId", "")))
        last = resp.get("LastEvaluatedKey")
        if not last:
            return sorted(open_ids)
        kwargs["ExclusiveStartKey"] = last
