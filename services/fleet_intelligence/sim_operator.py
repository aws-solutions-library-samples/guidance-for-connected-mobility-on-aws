"""Simulated fleet operator stand-in for return-to-service (spec 2026-11-02-fi-ground-book-return D5).

Processes each fleet in ``fleet_ids`` via GetItem (no Scan); returns eligible FI-grounded
vehicles (fault or recall) through ``index.return_to_service_core`` so all writes go through
the shared gate.
"""
from __future__ import annotations

import json
import logging
import re
from collections import defaultdict
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import datetime
    from collections.abc import Callable

_LOG = logging.getLogger(__name__)
_LOG.setLevel(logging.INFO)

# AVX Action ID regex — same pattern as moves._ACTION_ID_RE.
_ACTION_ID_RE = re.compile(
    r"^AVX-ACT-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"
)

# Campaign ID regex — same pattern as groundings._CAMPAIGN_ID_RE.
_CAMPAIGN_ID_RE = re.compile(r"^MRD-\d{4}-\d{3}$")

# Stop starting new vehicles when this many seconds or fewer remain.
_DEADLINE_HEADROOM_SECONDS = 30.0


def _is_fi_fault_row(row: dict) -> bool:
    """Return True iff ``row`` is an FI fault grounding eligible for automated return.

    All open rows for a vehicle must pass before the vehicle is acted on (spec D5):
    - reason == "fault"
    - findingId present (identifies the FI finding that opened the grounding)
    - approverSub present (was approved by a person)
    - actionId is a non-empty string matching the AVX action ID pattern
    (a recall/campaign grounding has another reason, so it fails the first check)
    """
    if row.get("reason") != "fault":
        return False
    if not row.get("findingId"):
        return False
    if not row.get("approverSub"):
        return False
    action_id = str(row.get("actionId") or "")
    if not action_id:
        return False
    if not _ACTION_ID_RE.match(action_id):
        return False
    return True


def _is_fi_row(row: dict) -> bool:
    """Return True iff ``row`` is an FI grounding (fault OR recall) eligible for automated return.

    Fault row: delegates to ``_is_fi_fault_row`` (reason == "fault", findingId, approverSub,
    AVX actionId).

    Recall row: no ``reason`` attribute (or ``reason == "recall"``), campaignId matching
    ``_CAMPAIGN_ID_RE``, non-empty findingId, non-empty approverSub, actionId matching the AVX
    pattern.  The recall check itself is handled by ``return_to_service_core`` → do not add a
    second recall check here.

    Any other reason value, or a recall-shaped row without a valid campaignId / findingId /
    approverSub / actionId, returns False — left for a person.
    """
    reason = row.get("reason")
    if reason == "fault":
        return _is_fi_fault_row(row)
    # Recall form: reason absent or "recall"
    if reason is not None and reason != "recall":
        return False
    campaign_id = str(row.get("campaignId") or "")
    if not _CAMPAIGN_ID_RE.match(campaign_id):
        return False
    if not row.get("findingId"):
        return False
    if not row.get("approverSub"):
        return False
    action_id = str(row.get("actionId") or "")
    if not action_id:
        return False
    if not _ACTION_ID_RE.match(action_id):
        return False
    return True


def _rows_ok_for_fleet(fleet_id: str) -> "Callable[[dict], bool]":
    """Predicate for ``return_to_service``'s ``rows_ok_fn``: an FI row (fault or recall) under this fleet.

    The gate reads every open row for the vehicle from the base table, across fleets. Requiring
    the row's ``fleetId`` to be the run's fleet keeps the per-fleet opt-in
    (``simOperatorReturnToService``) true for every row the stand-in closes; a row open under
    another fleet refuses the vehicle (409 ``not_fi_fault``) and leaves it for a person.
    """
    def _ok(row: dict) -> bool:
        return _is_fi_row(row) and row.get("fleetId") == fleet_id
    return _ok


def run(
    now: "datetime.datetime",
    deadline_fn: "Callable[[], float]",
    *,
    table_fn: "Callable",
    groundings_table: str,
    fleets_table: str,
    fleet_ids: "list[str]",
    recall_cache_fn: "Callable",
    health_view_fn: "Callable",
) -> dict:
    """Return eligible FI-grounded vehicles (fault or recall) to service for each enabled fleet.

    ``fleet_ids`` are resolved via GetItem (no Scan).  Only fleets whose
    ``simOperatorReturnToService`` attribute is the **boolean** ``True`` are processed.
    Each vehicle is checked against the deadline before processing; vehicles are skipped
    when any of their open rows is not an FI grounding row (fault or recall).  All groundings
    writes come from ``index.return_to_service_core`` → ``groundings.return_to_service``.

    Returns dict with keys:
        returned             — count of vehicles successfully returned
        skipped_not_fi_fault — count of vehicles with a non-FI-fault open row
        refused              — {reason: count} from 409 responses
        errors               — count of unexpected exceptions
        deadline_cut         — True when the run stopped due to deadline
        fleet_setting_off    — count of fleets whose setting was off / absent
    """
    try:  # repo-root path (tests); flat path inside Lambda asset
        from services.fleet_intelligence import groundings as _groundings
        from services.fleet_intelligence import index as _idx
    except ModuleNotFoundError:  # pragma: no cover
        import groundings as _groundings  # type: ignore
        import index as _idx  # type: ignore

    returned = 0
    skipped_not_fi_fault = 0
    refused: dict[str, int] = {}
    errors = 0
    deadline_cut = False
    fleet_setting_off = 0

    ftable = table_fn(fleets_table)

    for fleet_id in fleet_ids:
        try:
            fleet_row = ftable.get_item(Key={"fleetId": fleet_id}).get("Item")
        except Exception as exc:  # noqa: BLE001 - one fleet's read must not stop the others
            _LOG.error("fi_sim_operator: fleet read failed fleetId=%s (%s)", fleet_id, type(exc).__name__)
            errors += 1
            continue

        # Only the boolean True enables the operator; strings, Decimals, False are all off.
        if fleet_row is None or fleet_row.get("simOperatorReturnToService") is not True:
            fleet_setting_off += 1
            continue

        # Page through the open-groundings index for this fleet.
        try:
            open_rows = _groundings.open_groundings_for_fleet(
                table_fn, groundings_table, fleet_id
            )
        except Exception as exc:  # noqa: BLE001
            _LOG.error("fi_sim_operator: open groundings read failed fleetId=%s (%s)",
                       fleet_id, type(exc).__name__)
            errors += 1
            continue

        # Group by vehicleId; dict preserves insertion order (Python 3.7+).
        by_vehicle: dict[str, list[dict]] = defaultdict(list)
        for row in open_rows:
            vid = str(row.get("vehicleId") or "")
            if vid:
                by_vehicle[vid].append(row)

        for vid, rows in by_vehicle.items():
            if deadline_fn() < _DEADLINE_HEADROOM_SECONDS:
                deadline_cut = True
                break  # stop within this fleet; propagated below

            # A vehicle is only eligible when every open row is an FI row (fault or recall).
            if not all(_is_fi_row(r) for r in rows):
                skipped_not_fi_fault += 1
                continue

            try:
                rts_resp = _idx.return_to_service_core(
                    rows[0], "simulated-fleet-operator", "simulated_fleet_operator",
                    table_fn=table_fn,
                    groundings_table=groundings_table,
                    recall_cache_fn=recall_cache_fn,
                    health_view_fn=health_view_fn,
                    rows_ok_fn=_rows_ok_for_fleet(fleet_id),
                )
            except Exception as exc:  # noqa: BLE001
                # Type only: a dependency's exception message can carry secrets (as index.py's
                # top-level handler, which logs frames only).
                _LOG.error("fi_sim_operator: unexpected error returning %s (%s)", vid, type(exc).__name__)
                errors += 1
                continue

            if rts_resp.get("statusCode") == 200:
                returned += 1
                _LOG.info(
                    "fi_sim_operator: returned vehicleId=%s fleetId=%s actionIds=%s codes=%s",
                    vid, fleet_id, ",".join(sorted(str(r.get("actionId")) for r in rows)),
                    ",".join(sorted({str(c) for r in rows for c in (r.get("faultCodes") or [])})),
                )
            elif rts_resp.get("statusCode") == 409:
                try:
                    reason = str(
                        json.loads(rts_resp.get("body") or "{}").get("reason") or "unknown"
                    )
                except (ValueError, TypeError):
                    reason = "unknown"
                refused[reason] = refused.get(reason, 0) + 1
            else:
                _LOG.error("fi_sim_operator: unexpected answer vehicleId=%s status=%s",
                           vid, rts_resp.get("statusCode"))
                errors += 1

        if deadline_cut:
            break  # stop processing further fleets

    return {
        "returned": returned,
        "skipped_not_fi_fault": skipped_not_fi_fault,
        "refused": refused if refused else {},
        "errors": errors,
        "deadline_cut": deadline_cut,
        "fleet_setting_off": fleet_setting_off,
    }
