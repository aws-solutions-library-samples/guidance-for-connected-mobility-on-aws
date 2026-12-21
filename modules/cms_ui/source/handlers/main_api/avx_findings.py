"""Health findings for one CMS vehicle, read from AVX's findings table.

Spec `2026-09-30-cms-vehicle-detail-ia`, decision D11 / Task 5.3.alt. AVX's
vehicle health agent (a Tier 2 agent) writes its conclusions, with evidence, to
`vsa-{stage}-avx-findings`. The vehicle page narrates them on Overview.

Why the table and not AVX's API: AVX's `GET /findings/vehicle/{vin}` answers a
CMS fleet operator 403 or 503 and a fleet viewer 403, and `main_api` has no AVX
credential. CMS already decides which vehicles a caller may see, so the route
applies CMS's fleet-scope guard to the vehicle and then reads that vehicle's
findings here (see `docs/tech.md`, "Findings on the CMS vehicle page").

Rules, mirroring AVX's own readers:
  * match on VIN, re-checked in code after the query;
  * hide a finding whose `expires_at` has passed (AVX's `_not_expired`);
  * hide a finding stamped with a different fleet than the vehicle's current one;
  * return no scope or storage attributes (`owner_id`, `scope`, `fleet_id`, ...).

The one rule this module exists to keep, as `meridian_recalls` does for recalls:
an empty list means "no findings" only when `findingsStatus` is `"ok"`. A read
error, a result too large to read in full, a malformed matching row, or a
vehicle with no VIN answers `"unavailable"` with a `reason`: `findings_unreadable`
(read error, or no findings table configured on this stage), `findings_incomplete`
(the page cap was reached) or `vehicle_has_no_vin`.

Only VIN-scoped findings are read. AVX's fleet-scoped findings (`scope.fleet_id`,
per-VIN evidence) carry no top-level `vin` and are not on the `by_vin` index.

`computedAt` is the stored `computed_at`, or null when absent. It is never the
request time: substituting "now" would present a stale conclusion as fresh.
"""

from __future__ import annotations

from datetime import datetime, timezone
from decimal import Decimal
from typing import Any, Optional

SOURCE = "avx-findings"
INDEX_NAME = "by_vin"
# A VIN has a handful of findings (at most 3 on staging, 2026-10-01). Reaching
# this many pages means the answer cannot be read in full, and a partial list
# must not be presented as complete.
MAX_PAGES = 10
# `health.tires` findings carry 240 evidence entries each.
MAX_EVIDENCE = 10
# AVX's Finding schema allows five severities (`agents/tier2/schemas/finding.schema.json`);
# its writers emit attention, soon and routine today. Unknown values sort last.
_SEVERITY_RANK = {"p0": 0, "attention": 1, "soon": 2, "routine": 3, "informational": 4}


def table_name(environ: dict) -> Optional[str]:
    """The findings table for this stage, or None when the stage is not configured."""
    override = (environ.get("AVX_FINDINGS_TABLE_NAME") or "").strip()
    if override:
        return override
    stage = (environ.get("DEPLOYMENT_STAGE") or "").strip()
    return f"vsa-{stage}-avx-findings" if stage else None


def _iso(now: datetime) -> str:
    return now.astimezone(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z")


def _not_expired(item: dict, now_iso: str) -> bool:
    """False only when `expires_at` is a non-empty string at or before now (AVX's rule)."""
    expires_at = item.get("expires_at")
    return not (isinstance(expires_at, str) and expires_at and expires_at <= now_iso)


def _plain(value: Any) -> Any:
    """DynamoDB numbers arrive as Decimal; make the value JSON-serialisable."""
    if isinstance(value, Decimal):
        return int(value) if value % 1 == 0 else float(value)
    if isinstance(value, dict):
        return {str(k): _plain(v) for k, v in value.items()}
    if isinstance(value, (list, tuple, set)):
        return [_plain(v) for v in value]
    return value


def _str_or_none(value: Any) -> Optional[str]:
    return value if isinstance(value, str) and value else None


def _public_evidence(entry: dict) -> dict:
    return {
        "kind": _str_or_none(entry.get("kind")),
        "source": _str_or_none(entry.get("source")),
        "sourceRef": _str_or_none(entry.get("source_ref")),
        "value": _plain(entry.get("value")),
        "computedAt": _str_or_none(entry.get("computed_at")),
    }


def _public(item: dict) -> dict:
    evidence = item.get("evidence") if isinstance(item.get("evidence"), list) else []
    return {
        "findingId": item["finding_id"],
        "kind": _str_or_none(item.get("finding_kind")),
        "headline": item["headline"],
        "detail": _str_or_none(item.get("detail")),
        "severity": _str_or_none(item.get("severity")),
        "confidence": _str_or_none(item.get("confidence")),
        "computedAt": _str_or_none(item.get("computed_at")),
        "expiresAt": _str_or_none(item.get("expires_at")),
        "agentId": _str_or_none(item.get("agent_id")),
        "agentVersion": _str_or_none(item.get("agent_version")),
        "evidence": [_public_evidence(e) for e in evidence[:MAX_EVIDENCE] if isinstance(e, dict)],
        "evidenceTotal": len(evidence),
    }


def _read_by_vin(table: Any, vin: str) -> tuple[Optional[list], Optional[str]]:
    """All rows on the VIN's partition, or (None, reason) when they cannot all be read."""
    kwargs: dict = {
        "IndexName": INDEX_NAME,
        "KeyConditionExpression": "vin = :vin",
        "ExpressionAttributeValues": {":vin": vin},
    }
    items: list = []
    for _ in range(MAX_PAGES):
        try:
            response = table.query(**kwargs)
        except Exception as exc:  # noqa: BLE001 - any read failure is "unavailable"
            print(f"avx_findings: query failed ({type(exc).__name__})")
            return None, "findings_unreadable"
        items.extend(response.get("Items") or [])
        last_key = response.get("LastEvaluatedKey")
        if not last_key:
            return items, None
        kwargs["ExclusiveStartKey"] = last_key
    print("avx_findings: page cap reached; answer withheld")
    return None, "findings_incomplete"


def findings_envelope(
    vehicle_id: str,
    vin: Any,
    fleet_id: Any,
    table: Any,
    now: Optional[datetime] = None,
) -> dict:
    """Build the `GET /api/v1/vehicles/{vehicleId}/findings` response body.

    `table` is the findings table (a boto3 Table), or None when this stage has no
    findings table configured. `vin` and `fleet_id` come from the CMS vehicle
    record; the caller has already been checked against the vehicle's fleet.

    The fleet-stamp rule applies to every caller, platform-admin included: on a
    vehicle with no `fleetId`, a finding stamped with any fleet is hidden.
    """
    now_dt = now or datetime.now(timezone.utc)
    now_iso = _iso(now_dt)
    envelope: dict = {
        "vehicleId": vehicle_id,
        "sourcesChecked": [SOURCE],
        "findingsStatus": "ok",
        "checkedAt": now_iso,
        "findings": [],
    }

    def unavailable(reason: str) -> dict:
        envelope["findingsStatus"] = "unavailable"
        envelope["reason"] = reason
        envelope["findings"] = []
        return envelope

    target = vin.strip() if isinstance(vin, str) else ""
    if not target:
        return unavailable("vehicle_has_no_vin")
    if table is None:
        return unavailable("findings_unreadable")

    rows, reason = _read_by_vin(table, target)
    if rows is None:
        return unavailable(reason or "findings_unreadable")

    shown: list = []
    for row in rows:
        if not isinstance(row, dict) or row.get("vin") != target:
            continue
        if not _not_expired(row, now_iso):
            continue
        row_fleet = row.get("fleet_id")
        if row_fleet and row_fleet != fleet_id:
            continue
        # A matching row that cannot be rendered might be the only finding for
        # this vehicle; dropping it would make "no findings" a false clear.
        if not isinstance(row.get("finding_id"), str) or not isinstance(row.get("headline"), str):
            return unavailable("findings_unreadable")
        shown.append(_public(row))

    # Most recent first, then most severe first (stable sort keeps the recency order).
    shown.sort(key=lambda f: f["computedAt"] or "", reverse=True)
    shown.sort(key=lambda f: _SEVERITY_RANK.get(f["severity"] or "", len(_SEVERITY_RANK)))
    envelope["findings"] = shown
    return envelope
