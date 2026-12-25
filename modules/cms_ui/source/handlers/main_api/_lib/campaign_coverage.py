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
            that has a non-empty ``signalsToCollect`` and whose schedule
            hasn't expired (``counts_as_coverage``).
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

import time
from decimal import Decimal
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


# 9999-12-31T00:00:00Z in seconds: the largest time the Flink sync accepts (CampaignSchemeValidator).
_SCHEDULE_MAX_SECONDS = 253_402_214_400
SCHEDULED = "SCHEDULED"
RUNNING = "RUNNING"
EXPIRED = "EXPIRED"
INVALID = "INVALID"


def schedule_state(item: dict, now: "float | None" = None) -> str:
    """The row's place in its schedule (spec 2026-12-23-campaign-schedule): SCHEDULED, RUNNING, EXPIRED or INVALID.

    Absent times mean "from assignment" and "never". INVALID: what the Flink sync refuses (``SCHEDULE_INVALID``), so the
    car never gets the row: a value that isn't a whole number of seconds in [0, 9999-12-31T00:00:00Z], or an expiry
    not after the start. Start is inclusive, expiry exclusive.
    """
    now_s = time.time() if now is None else now
    bounds = []
    for key in ("startTime", "expiryTime"):
        v = item.get(key)
        if v is None:
            bounds.append(None)
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float, Decimal)):
            return INVALID
        try:
            d = Decimal(v)
        except Exception:  # noqa: BLE001
            return INVALID
        if not d.is_finite() or d != d.to_integral_value() or d < 0 or d > _SCHEDULE_MAX_SECONDS:
            return INVALID
        bounds.append(float(d))
    start, expiry = bounds
    if (expiry if expiry is not None else float(_SCHEDULE_MAX_SECONDS)) <= (start or 0.0):
        return INVALID
    if expiry is not None and now_s >= expiry:
        return EXPIRED
    if start is not None and now_s < start:
        return SCHEDULED
    return RUNNING


def counts_as_coverage(item: dict, now: "float | None" = None) -> bool:
    """A RUNNING row with signals covers the car unless its schedule has EXPIRED or is INVALID.

    A SCHEDULED row counts: it is assigned and the car starts it at its start time, so a simulator can be started
    ahead of the window (review cycle 2 W1). The CS simulate readiness scan applies the same rule.
    """
    return (
        item.get("status") == "RUNNING"
        and bool(item.get("signalsToCollect"))
        and schedule_state(item, now) in (SCHEDULED, RUNNING)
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
                if counts_as_coverage(item):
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
