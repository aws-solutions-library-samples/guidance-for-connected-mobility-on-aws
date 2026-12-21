# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Shared campaign-coverage check.

Spec: ``.kiro/specs/2026-10-22-vehicle-data-consistency/`` § D5 (decision 7).

Canonical locations
-------------------
* main_api Lambda  :  modules/cms_ui/source/handlers/main_api/_lib/campaign_coverage.py
* simulation Lambda:  services/connectors/oem1/_lib/campaign_coverage.py  (byte-identical)

Both Lambdas import as ``from _lib.campaign_coverage import …``.

Interface
---------
covers_vin(vin, fleet_id, campaigns_table) -> True | False | None
    True  = at least one RUNNING campaign whose targetArn is in
            {``vehicle:<vin>``, ``fleet:<fleet_id>``, ``"all"``}
            that has a non-empty ``signalsToCollect``.
            The ``fleet:<fleet_id>`` target is skipped when ``fleet_id`` is
            falsy (``None``, ``""``, or any other falsy value).
    False = all applicable queries completed; no match found.
    None  = DynamoDB raised; caller shows "Couldn't verify".
            A failed read is NEVER collapsed into False.

fetch_campaigns_for_vin(vin, fleet_id, campaigns_table) -> list[dict]
    All RUNNING items from the applicable target set, paged to completion.
    Skips the fleet target when fleet_id is falsy.
    Raises on DynamoDB error; caller wraps in try/except → None.
"""
from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from typing import Any

_TARGETS_TMPL = ("vehicle:{vin}", "fleet:{fleet_id}", "all")

# Maximum pages per target to guard against a LastEvaluatedKey that never
# advances.  Matches simulation_lambda._GSI_QUERY_MAX_PAGES.
_QUERY_MAX_PAGES = 20


def _query_target(campaigns_table: "Any", target: str) -> list[dict]:
    """Query targetArn-index for a single target; page to completion.

    Bounded to _QUERY_MAX_PAGES pages to guard against a LastEvaluatedKey
    that never advances.  Raises RuntimeError on exhaustion so the caller's
    except branch reports coverage as undetermined (None) rather than absent
    (False).
    """
    items: list[dict] = []
    kwargs: dict = {
        "IndexName": "targetArn-index",
        "KeyConditionExpression": "targetArn = :t",
        "ExpressionAttributeValues": {":t": target},
    }
    for _page in range(_QUERY_MAX_PAGES):
        resp = campaigns_table.query(**kwargs)
        items.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            return items
        kwargs["ExclusiveStartKey"] = lek
    raise RuntimeError(
        f"_query_target: page cap ({_QUERY_MAX_PAGES}) exhausted for "
        f"target={target!r}; coverage undetermined"
    )


def covers_vin(vin: str, fleet_id: str, campaigns_table: "Any") -> "bool | None":
    """Return True/False/None as documented above."""
    targets = [f"vehicle:{vin}"]
    if fleet_id:
        targets.append(f"fleet:{fleet_id}")
    targets.append("all")
    try:
        for target in targets:
            for item in _query_target(campaigns_table, target):
                if (
                    item.get("status") == "RUNNING"
                    and item.get("signalsToCollect")
                ):
                    return True
        return False
    except Exception:  # noqa: BLE001
        return None


def fetch_campaigns_for_vin(
    vin: str, fleet_id: str, campaigns_table: "Any"
) -> list[dict]:
    """Return all RUNNING items across the applicable targets, paged to completion.

    Skips the fleet target when fleet_id is falsy (None, "", or any other
    falsy value) — never queries ``fleet:None`` or ``fleet:``.

    Raises on DynamoDB error; caller converts to None via try/except.
    """
    targets = [f"vehicle:{vin}"]
    if fleet_id:
        targets.append(f"fleet:{fleet_id}")
    targets.append("all")
    results: list[dict] = []
    for target in targets:
        results.extend(_query_target(campaigns_table, target))
    return results
