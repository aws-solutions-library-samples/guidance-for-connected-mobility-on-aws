# SPDX-License-Identifier: Apache-2.0
"""Critical events read routes (spec 2026-12-08-critical-events-engine, T4.5).

Three route helpers:
  get_vehicle_critical_events   -- GET /api/v1/vehicles/{vehicleId}/critical-events
  get_critical_events_coverage  -- GET /api/v1/critical-events/coverage
  get_critical_event_rules      -- GET /api/v1/critical-event-rules

No writes; no module-level state.  Callers gate on group and fleet scope (spec S7)
before calling these functions.  index.py imports this module and dispatches here.

Security:
  S7: per-vehicle route uses _deny_vehicle_out_of_scope (index.py ~2398);
      coverage route uses allowed_vehicle_ids=None (unscoped) vs set (possibly
      empty, scoped) — never a truthiness test. A scoped caller with no fleets
      gets an empty result with no table read.
  D11: rules route is platform-admin and viewer only; index.py enforces with
      `if not has_unscoped_access`.
"""
from __future__ import annotations

import json
import logging
import os
import time
from decimal import Decimal
from typing import Any

_LOG = logging.getLogger(__name__)

_THIRTY_DAYS_MS: int = 30 * 24 * 60 * 60 * 1000
_TWENTY_FOUR_HOURS_MS: int = 24 * 60 * 60 * 1000

# alert_code → AVX template name (arch doc § Alert Codes and Spoken Instructions).
# Used by the rules route to add template_name to each rule row.
_ALERT_TEMPLATE: dict[str, str] = {
    "EVT_TIRE_FAST_LEAK": "pullover_safe_location",
    "EVT_ENGINE_OVERHEAT_FAST": "pullover_stop_engine",
    "EVT_TIRE_OVERHEAT": "pullover_safe_location",
    # Stage 2a P0 codes (AVX dtc_response_catalog.py DTC_TO_TEMPLATE).
    "EVT_OIL_PRESSURE_LOST": "pullover_stop_engine",
    "EVT_CHARGING_FAILED": "pullover_safe_location",
    "EVT_BATTERY_HEATING_FAST": "exit_vehicle",
    "EVT_DRIVE_OVERHEAT": "pullover_stop_engine",
    # Stage 2b P0 codes (AVX 77eb07c1).
    "EVT_CRASH_STOPPED": "stay_call_911",
    "EVT_TIRE_BLOWOUT": "pullover_safe_location",
    "EVT_ENGINE_STALLED": "pullover_safe_location",
    "EVT_WHEEL_VIBRATION": "pullover_safe_location",
}


def _dec(obj: Any) -> Any:
    """Recursively convert DynamoDB Decimal to int (whole) or float."""
    if isinstance(obj, Decimal):
        return int(obj) if obj == obj.to_integral_value() else float(obj)
    if isinstance(obj, dict):
        return {k: _dec(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_dec(v) for v in obj]
    return obj


# ── per-vehicle route ──────────────────────────────────────────────────────────

def get_vehicle_critical_events(
    vehicle_id: str,
    episodes_table,
    now_ms: int | None = None,
) -> dict:
    """Return open episodes first, then last 30 days (non-open), plus coverage items.

    Open episodes are EP# items whose status is OPEN.  Recent episodes are EP# items
    whose detectedAt is within 30 days.  Coverage items are COV# items.
    OPEN# marker items are not surfaced.

    Caller must have already applied _deny_vehicle_out_of_scope (spec S7).

    episodes_table: boto3.Table for cms-{stage}-critical-events (PK vehicleId, SK episodeKey).
    """
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    cutoff_ms = now_ms - _THIRTY_DAYS_MS

    from boto3.dynamodb.conditions import Key  # lazy: boto3 is stubbed in tests

    # Query all items for this vehicle (PK scan of one partition).
    resp = episodes_table.query(
        KeyConditionExpression=Key("vehicleId").eq(vehicle_id)
    )
    items = list(resp.get("Items", []))
    while "LastEvaluatedKey" in resp:
        resp = episodes_table.query(
            KeyConditionExpression=Key("vehicleId").eq(vehicle_id),
            ExclusiveStartKey=resp["LastEvaluatedKey"],
        )
        items.extend(resp.get("Items", []))

    open_episodes: list = []
    recent_episodes: list = []
    coverage: list = []

    for item in items:
        sk = item.get("episodeKey", "")
        if sk.startswith("EP#"):
            episode = _dec(item)
            if episode.get("status") == "OPEN":
                open_episodes.append(episode)
            elif (item.get("detectedAt") or 0) >= cutoff_ms:
                recent_episodes.append(episode)
        elif sk.startswith("COV#"):
            cov = _dec(item)
            cov = _derive_signal_missing(cov, now_ms)
            coverage.append(cov)
        # OPEN# markers: not surfaced in the API response

    open_episodes.sort(key=lambda e: e.get("detectedAt", 0), reverse=True)
    recent_episodes.sort(key=lambda e: e.get("detectedAt", 0), reverse=True)

    return {
        "openEpisodes": open_episodes,
        "recentEpisodes": recent_episodes,
        "coverage": coverage,
    }


# ── fleet-wide coverage route ─────────────────────────────────────────────────

# Pages of the coverage Scan read before the route answers with truncated: true.
_COVERAGE_SCAN_MAX_PAGES = 10


def get_critical_events_coverage(
    allowed_vehicle_ids,
    episodes_table,
    now_ms: int | None = None,
) -> dict:
    """Return coverage items (COV# items) across all vehicles or a scoped set.

    allowed_vehicle_ids:
      None  — unscoped (platform-admin, fleet-viewer): every car's COV# items.
      set() — scoped caller with an empty fleet set: empty result, no table read.
      {id, ...} — scoped: only those cars' COV# items.

    NEVER uses a truthiness test on allowed_vehicle_ids (spec S7): set() is falsy but
    means "scoped with no fleets", None means "unscoped".

    One paginated Scan for both shapes, filtered to the caller's cars in code. A
    per-vehicle Query loop would cost one call per car in scope (~3,000 for a demo-fleet
    operator, past API Gateway's 29 s); coverage items exist only for cars that send
    telemetry, so the table stays small. The grant is exactly ``dynamodb:Scan`` on the
    table ARN beside Query/GetItem (decisions.md "Group 4"). Stops after
    ``_COVERAGE_SCAN_MAX_PAGES`` pages and says so with ``truncated: true``.
    """
    if now_ms is None:
        now_ms = int(time.time() * 1000)

    from boto3.dynamodb.conditions import Attr  # lazy: boto3 is stubbed in tests

    # Explicit identity check — not a truthiness test (S7).
    if allowed_vehicle_ids is not None and len(allowed_vehicle_ids) == 0:
        return {"coverage": [], "count": 0, "truncated": False}

    items: list = []
    truncated = False
    kwargs = {"FilterExpression": Attr("episodeKey").begins_with("COV#")}
    for page in range(_COVERAGE_SCAN_MAX_PAGES):
        resp = episodes_table.scan(**kwargs)
        for item in resp.get("Items", []):
            if allowed_vehicle_ids is None or item.get("vehicleId") in allowed_vehicle_ids:
                items.append(item)
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    else:
        truncated = True

    coverage = []
    for item in items:
        cov = _dec(item)
        # FC1: derive eventId from episodeKey at read time — not stored by the engine.
        ep_key = cov.get("episodeKey", "")
        if ep_key.startswith("COV#"):
            cov = dict(cov, eventId=ep_key[len("COV#"):])
        cov = _derive_signal_missing(cov, now_ms)
        coverage.append(cov)

    return {"coverage": coverage, "count": len(coverage), "truncated": truncated}


# ── car column (stage 2 D7, T7.2) ─────────────────────────────────────────────

# The static half: per event and model, from compile_critical_campaigns.py --write-coverage-plan (same checked-in
# rows, catalog and manifests the T8.1 compiler run attaches). Pinned by
# deployment/scripts/tests/test_critical_car_coverage_plan.py.
_CAR_PLAN_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "critical_car_coverage.json")

# FWE patch 6 (window-function-only conditions not static). Every cms-fwe-agent image built from this repo has it:
# services/simulation/Dockerfile.fwe applies 0006-window-function-condition-not-static.patch with a count check
# that fails the build without it (decision 136). No car reports its agent build, so this is per deployment, not
# per car; test_critical_events_routes.py::TestCarState::test_patch_6_constant_matches_the_fwe_dockerfile pins it. False → AGENT_TOO_OLD on window-only rows.
FWE_AGENT_HAS_WINDOW_CONDITIONS = True

# A status row in this state means the car holds the campaign's current document (CheckinReconciler.Status).
_SYNCED_STATUS = "HEALTHY"
_VEHICLE_SCAN_MAX_PAGES = 20
_STATUS_QUERY_MAX_PAGES = 10
# Cars whose status partition one coverage request may Query (one Query each). Past it, a car gets state None
# and the body carTruncated, so a large fleet degrades the column instead of timing the route out at 29 s.
_CAR_QUERY_MAX_CARS = 300

_car_plan_cache: dict | None = None


def load_car_plan(path: str = _CAR_PLAN_PATH) -> dict:
    """``events`` of the committed car plan (read once per Lambda container)."""
    global _car_plan_cache
    if path != _CAR_PLAN_PATH:
        with open(path, encoding="utf-8") as fh:
            return json.load(fh)["events"]
    if _car_plan_cache is None:
        with open(path, encoding="utf-8") as fh:
            _car_plan_cache = json.load(fh)["events"]
    return _car_plan_cache


def _vehicle_models(vehicles_table, vehicle_ids: set) -> tuple[dict, bool]:
    """``({vehicleId: modelManifestName or None}, truncated)`` for *vehicle_ids*, one paged Scan (projection only).

    A car missing from the dict was not read (truncated scan or no vehicle row); a car mapped to None has a row
    without ``modelManifestName``.
    """
    models: dict = {}
    kwargs = {
        "ProjectionExpression": "#v, #m",
        "ExpressionAttributeNames": {"#v": "vehicleId", "#m": "modelManifestName"},
    }
    for _page in range(_VEHICLE_SCAN_MAX_PAGES):
        resp = vehicles_table.scan(**kwargs)
        for item in resp.get("Items", []):
            vid = item.get("vehicleId")
            if vid in vehicle_ids:
                model = item.get("modelManifestName")
                models[vid] = model if isinstance(model, str) and model else None
        lek = resp.get("LastEvaluatedKey")
        if not lek or len(models) == len(vehicle_ids):  # every listed car found (security t72 c1 S1)
            return models, False
        kwargs["ExclusiveStartKey"] = lek
    return models, True


_CRITICAL_STATUS_SK_PREFIX = "CAMPAIGN#cms-critical-"


def _plan_campaign_name(campaign_id) -> str | None:
    """The campaignName of a compiled plan ``campaignId`` (``<campaignName>#<decoderManifestRef>``)."""
    if not isinstance(campaign_id, str) or not campaign_id:
        return None
    return campaign_id.split("#", 1)[0] or None


def _car_campaign_rows(status_table, vehicle_id: str) -> tuple[dict, bool]:
    """``({campaignName: status row}, truncated)`` for one car's ``cms-critical-*`` status rows.

    Cars sync per-car campaign rows (``campaignId <campaignName>-<VIN>``), so the status table never carries the
    compiled ``<campaignName>#<ref>``; the car's partition, matched by ``campaignName``, is the join (issue
    2026-12-18-coverage-car-column-campaign-id-mismatch). With more than one row of a name on the car (the sync
    processor writes the losers ``syncStatus NOT_SENT`` with ``syncReason "DUPLICATE: superseded by …"``), a HEALTHY
    row wins, then the ``<campaignName>-<VIN>`` row, then the first.
    """
    from boto3.dynamodb.conditions import Key  # lazy: boto3 is stubbed in tests

    rows: dict = {}
    kwargs = {"KeyConditionExpression": Key("vehicleId").eq(vehicle_id)
              & Key("sk").begins_with(_CRITICAL_STATUS_SK_PREFIX)}

    def _rank(row):
        own_id = f"{row['campaignName']}-{vehicle_id}"
        return (row.get("syncStatus") == _SYNCED_STATUS, row.get("campaignId") == own_id)

    for _page in range(_STATUS_QUERY_MAX_PAGES):
        resp = status_table.query(**kwargs)
        for item in resp.get("Items", []):
            name = item.get("campaignName")
            if item.get("vehicleId") != vehicle_id or not isinstance(name, str) or not name:
                continue
            if name not in rows or _rank(item) > _rank(rows[name]):
                rows[name] = item
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            return rows, False
        kwargs["ExclusiveStartKey"] = lek
    return rows, True


def car_state(event_plan: dict | None, model, model_known: bool, status_row: dict | None,
              agent_has_window_conditions: bool = FWE_AGENT_HAS_WINDOW_CONDITIONS,
              status_known: bool = True) -> dict | None:
    """One car's car-column verdict for one event (spec D7), or None when the event has no car side.

    Order: NOT_CAR_EXPRESSIBLE (rule type) → the model's static verdict (NOT_DECODED with the inputs named,
    NOT_APPLICABLE) → AGENT_TOO_OLD (window-only condition without patch 6, even if a campaign synced: it never
    fires) → ACTIVE (status row ``HEALTHY``) → COULD_RUN (no campaign yet, or one that hasn't synced; the reason
    says which). A status row whose ``undecodableSignals`` names an input is NOT_DECODED from the car's own report
    (its live decoder manifest lags the plan). *model_known* False (the vehicle row wasn't read) or *status_known*
    False with no row (the campaign's status read was capped) gives ``state: None``, never a guessed state; so does
    a plan state this code doesn't know.
    """
    if not event_plan:
        return None
    if not event_plan.get("carForm"):
        reason = event_plan.get("notCarExpressible")
        return {"state": "NOT_CAR_EXPRESSIBLE", "reason": reason} if reason else None
    if not model_known:
        return {"state": None, "reason": "vehicle model not read"}
    model_plan = (event_plan.get("models") or {}).get(model) if model else None
    if model_plan is None:
        inputs = list(event_plan.get("inputs") or [])
        why = f"model {model} has no FWE decoder manifest" if model else "vehicle has no modelManifestName"
        return {"state": "NOT_DECODED", "reason": why, "missingInputs": inputs}
    state = model_plan.get("state")
    if state == "NOT_DECODED":
        missing = list(model_plan.get("missing") or [])
        named = ", ".join(f"{m.get('name') or 'signal'} ({m.get('signalId')})" for m in missing)
        return {"state": "NOT_DECODED", "reason": f"{model} does not decode {named}", "missingInputs": missing}
    if state == "NOT_APPLICABLE":
        return {"state": "NOT_APPLICABLE", "reason": model_plan.get("reason")}
    if state != "COULD_RUN":
        return {"state": None, "reason": "unknown plan state"}
    campaign_id = model_plan.get("campaignId")
    if status_row is not None:
        inputs = {int(i["signalId"]): i.get("name", "") for i in event_plan.get("inputs") or []}
        reported = []
        listed = status_row.get("undecodableSignals")
        for sid in listed if isinstance(listed, (list, set, tuple)) else []:
            try:
                sid = int(sid)
            except (TypeError, ValueError):
                continue
            if sid in inputs:
                reported.append({"signalId": sid, "name": inputs[sid]})
        if reported:
            named = ", ".join(f"{m['name'] or 'signal'} ({m['signalId']})" for m in reported)
            return {"state": "NOT_DECODED", "reason": f"the car reports {named} undecodable",
                    "missingInputs": reported, "campaignId": campaign_id}
    if event_plan.get("windowOnly") and not agent_has_window_conditions:
        return {"state": "AGENT_TOO_OLD", "reason": "window-only car condition needs FWE patch 6",
                "campaignId": campaign_id}
    if status_row is not None and status_row.get("syncStatus") == _SYNCED_STATUS:
        out = {"state": "ACTIVE", "reason": None, "campaignId": campaign_id}
        if status_row.get("carSyncSince") is not None:
            out["syncedSinceMs"] = _dec(status_row["carSyncSince"])
        return out
    if status_row is None and not status_known:
        return {"state": None, "reason": "campaign status not read", "campaignId": campaign_id}
    if status_row is not None:
        status = status_row.get("syncStatus") or "UNKNOWN"
        why = f"campaign {status}"
        if status_row.get("syncReason"):
            why += f": {status_row['syncReason']}"
        return {"state": "COULD_RUN", "reason": why, "campaignId": campaign_id}
    return {"state": "COULD_RUN", "reason": "no campaign on this car yet", "campaignId": campaign_id}


def add_car_column(body: dict, vehicles_table, status_table, plan: dict | None = None,
                   agent_has_window_conditions: bool = FWE_AGENT_HAS_WINDOW_CONDITIONS) -> dict:
    """Add ``car`` (car_state's verdict) to each coverage item of *body* (get_critical_events_coverage's result).

    Reads only for cars and events already in *body* (so already scoped): one projected Scan of the vehicles table
    and one paged Query of the car's status partition (``sk`` beginning ``CAMPAIGN#cms-critical-``) per listed car
    with a COULD_RUN car-form plan, for at most ``_CAR_QUERY_MAX_CARS`` cars (in id order). A car's status row for
    an event is the one whose ``campaignName`` is the plan ``campaignId``'s part before ``#``. A failed read never
    becomes a state: every item gets ``car: None`` and the body ``carUnavailable: true``. A capped read, or a car
    past the budget, sets ``carTruncated: true``; a car whose vehicle row, or whose status rows, weren't fully read
    (or weren't read at all) gets ``state: None`` when no matching row was read.
    """
    plan = load_car_plan() if plan is None else plan
    coverage = body.get("coverage") or []
    out = dict(body, carTruncated=False, carUnavailable=False)
    needs_model = {c.get("vehicleId") for c in coverage
                   if (plan.get(c.get("eventId")) or {}).get("carForm") and c.get("vehicleId")}
    try:
        models, truncated = _vehicle_models(vehicles_table, needs_model) if needs_model else ({}, False)
        cars = set()
        for c in coverage:
            event_plan = plan.get(c.get("eventId")) or {}
            model_plan = (event_plan.get("models") or {}).get(models.get(c.get("vehicleId")))
            if event_plan.get("carForm") and model_plan and model_plan.get("state") == "COULD_RUN":
                cars.add(c.get("vehicleId"))
        rows: dict = {}
        capped: set = set()
        ordered = sorted(cars)
        capped.update(ordered[_CAR_QUERY_MAX_CARS:])  # past the budget: not read, so no state
        for vid in ordered[:_CAR_QUERY_MAX_CARS]:
            rows[vid], t = _car_campaign_rows(status_table, vid)
            if t:
                capped.add(vid)
        truncated = truncated or bool(capped)
    except Exception:  # noqa: BLE001 — a failed read is "couldn't verify", never a state
        _LOG.exception("critical-events coverage: car column read failed")
        out["coverage"] = [dict(c, car=None) for c in coverage]
        out["carUnavailable"] = True
        return out
    new_items = []
    for c in coverage:
        vid = c.get("vehicleId")
        event_plan = plan.get(c.get("eventId"))
        model = models.get(vid)
        model_plan = ((event_plan or {}).get("models") or {}).get(model) or {}
        name = _plan_campaign_name(model_plan.get("campaignId"))
        status_row = rows.get(vid, {}).get(name) if name else None
        try:
            car = car_state(event_plan, model, vid in models, status_row,
                            agent_has_window_conditions, status_known=vid not in capped)
        except Exception:  # noqa: BLE001 — one malformed row degrades that car only (security t72 c1 S2)
            _LOG.exception("critical-events coverage: car state failed for one item")
            car = {"state": None, "reason": "car state not computed"}
        new_items.append(dict(c, car=car))
    out["coverage"] = new_items
    out["carTruncated"] = truncated
    return out


def _derive_signal_missing(coverage_item: dict, now_ms: int) -> dict:
    """Promote a form's state to SIGNAL_MISSING when any input was last seen > 24 h ago.

    spec D9/D12: SIGNAL_MISSING is derived at read time by the API from lastSeenAtCarMs;
    it is not written by the engine.

    NOT_APPLICABLE (stage 2 D5: the rule does not apply to this car, e.g.
    ``reason: "powertrain EV"``) passes through unchanged with its reason: a car
    property, not a signal, so staleness never applies to it.
    """
    forms = coverage_item.get("forms")
    if not isinstance(forms, dict):
        return coverage_item
    new_forms: dict = {}
    for form_name, form_data in forms.items():
        last_seen = form_data.get("lastSeenAtCarMs") or {}
        state = form_data.get("state")
        if state not in ("SIGNAL_MISSING", "NOT_APPLICABLE") and any(
            (now_ms - ts) > _TWENTY_FOUR_HOURS_MS for ts in last_seen.values()
        ):
            form_data = dict(form_data, state="SIGNAL_MISSING")
        new_forms[form_name] = form_data
    return dict(coverage_item, forms=new_forms)


# ── rules route ───────────────────────────────────────────────────────────────

def get_critical_event_rules(rules_table, signal_catalog: dict) -> dict:
    """Scan the rules table; resolve signal_name and vss_path at read time.

    signal_catalog: {str(signal_id): {"name": ..., "vssPath": ..., ...}}
      (the shape _get_signal_catalog returns in index.py).
    Caller must have verified the caller is platform-admin or fleet-viewer (D11).
    """
    resp = rules_table.scan()
    rows = list(resp.get("Items", []))
    while "LastEvaluatedKey" in resp:
        resp = rules_table.scan(ExclusiveStartKey=resp["LastEvaluatedKey"])
        rows.extend(resp.get("Items", []))

    rules = []
    for row in rows:
        rule = _dec(row)
        rule = _add_template_name(rule)
        rule = _resolve_signal_names(rule, signal_catalog)
        rules.append(rule)

    return {"rules": rules, "count": len(rules)}


def _add_template_name(rule: dict) -> dict:
    """Add template_name derived from alert_code (arch doc § Alert Codes)."""
    alert_code = rule.get("alert_code", "")
    return dict(rule, template_name=_ALERT_TEMPLATE.get(alert_code, ""))


def _resolve_signal_names(rule: dict, catalog: dict) -> dict:
    """Add signal_name and vss_path to every input row using the signal catalog."""
    if "inputs" in rule:
        rule = dict(rule, inputs=_enrich_inputs(rule["inputs"], catalog))
    if "forms" in rule:
        new_forms = []
        for form in rule["forms"]:
            if "inputs" in form:
                form = dict(form, inputs=_enrich_inputs(form["inputs"], catalog))
            new_forms.append(form)
        rule = dict(rule, forms=new_forms)
    return rule


def _enrich_inputs(inputs: list, catalog: dict) -> list:
    """Return inputs with signal_name and vss_path added from the catalog."""
    result = []
    for inp in inputs:
        inp = dict(inp)
        sig_id = inp.get("signal_id")
        entry = catalog.get(str(sig_id)) or catalog.get(sig_id) or {}
        inp["signal_name"] = entry.get("name", "")
        inp["vss_path"] = entry.get("vssPath", "")
        result.append(inp)
    return result


# ── fleet-wide episodes route (spec 2026-12-11-command-center § D7) ───────────

_EPISODE_WINDOWS = frozenset({"24h"})
_EPISODE_STATUSES = frozenset({"open", "all"})


def _iso_utc_ms(ms) -> str | None:
    """ISO-8601 UTC with millisecond precision and a ``Z`` suffix; None passes through."""
    if ms is None:
        return None
    from datetime import datetime, timezone

    dt = datetime.fromtimestamp(int(ms) / 1000, tz=timezone.utc)
    return dt.isoformat(timespec="milliseconds").replace("+00:00", "Z")


def get_critical_event_episodes(
    allowed_vehicle_ids,
    episodes_table,
    *,
    window: str,
    status: str,
    now_ms: int | None = None,
) -> dict:
    """Fleet-wide episode list behind the Command Center Safety tile click-through.

    window: only ``"24h"``. status:
      ``"all"``  — every EP# item opened (detectedAt) in the last 24 h, whatever its status.
      ``"open"`` — every EP# item with status OPEN, at any age (the Safety tile's
                   ``open_now`` counts still-open episodes from earlier, so the list must too).
    Raises ValueError on any other window/status; the route maps that to 400 first.

    allowed_vehicle_ids has the same contract as get_critical_events_coverage: None =
    unscoped; an empty set = empty result with no table read (identity check, never
    truthiness, spec S7); otherwise filtered to those cars in code.

    Items carry ``vehicleId`` (what the table stores and every CMS screen links with),
    not the ``vin`` spec § D7 named. Same paginated Scan and page cap as coverage;
    pages left → ``truncated: true``.
    """
    if window not in _EPISODE_WINDOWS:
        raise ValueError("Invalid window")
    if status not in _EPISODE_STATUSES:
        raise ValueError("Invalid status")
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    cutoff_ms = now_ms - _TWENTY_FOUR_HOURS_MS

    empty = {"episodes": [], "count": 0, "truncated": False, "window": window}
    # Explicit identity check — not a truthiness test (S7).
    if allowed_vehicle_ids is not None and len(allowed_vehicle_ids) == 0:
        return empty

    from boto3.dynamodb.conditions import Attr  # lazy: boto3 is stubbed in tests

    kept: list = []
    truncated = False
    kwargs = {"FilterExpression": Attr("episodeKey").begins_with("EP#")}
    for _page in range(_COVERAGE_SCAN_MAX_PAGES):
        resp = episodes_table.scan(**kwargs)
        for item in resp.get("Items", []):
            ep_key = item.get("episodeKey") or ""
            if not isinstance(ep_key, str) or not ep_key.startswith("EP#"):
                continue  # COV# / OPEN# markers, or a fake that ignores the filter
            if allowed_vehicle_ids is not None and item.get("vehicleId") not in allowed_vehicle_ids:
                continue
            detected = item.get("detectedAt")
            if detected is None:
                continue
            is_open = item.get("status") == "OPEN"
            in_window = int(detected) >= cutoff_ms
            if (status == "open" and is_open) or (status == "all" and in_window):
                kept.append(item)
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    else:
        truncated = True

    kept.sort(key=lambda it: int(it.get("detectedAt") or 0), reverse=True)
    episodes = []
    for item in kept:
        event_id, geofence_id = episode_subject(item)
        episode = {
            "vehicleId": item.get("vehicleId"),
            "eventId": event_id,
            "status": item.get("status"),
            "openedAt": _iso_utc_ms(item.get("detectedAt")),
            "closedAt": _iso_utc_ms(item.get("closedAtMs")),
            "notified": item.get("notified") is True,
        }
        # Fence episodes add the CS portal's Fence column fields (spec D12). Identifiers and the
        # validated name only, never coordinates (S18). Other episodes keep the keys above.
        if geofence_id is not None or item.get("family") == "geofence":
            episode["geofenceId"] = geofence_id
            episode["fenceName"] = item.get("fenceName") or None
            episode["family"] = item.get("family") or "geofence"
        episodes.append(episode)

    return {"episodes": episodes, "count": len(episodes), "truncated": truncated, "window": window}


def episode_subject(item: dict) -> tuple[str, str | None]:
    """(eventId, geofenceId or None) of an EP# item (spec 2026-12-12-geofencing D4).

    Prefers the ``eventId`` / ``geofenceId`` attributes stage 3 writes. Otherwise parses the key
    ``EP#<eventId>[@<geofenceId>]#<openedAtCarMs>``: rsplit keeps any '#' inside the subject (F12),
    and ``@…`` is stripped. Old-style keys (no ``@``) parse as before.
    """
    subject = (item.get("episodeKey") or "")[len("EP#"):].rsplit("#", 1)[0]
    key_event, _, key_fence = subject.partition("@")
    event_id = item.get("eventId") or key_event
    geofence_id = item.get("geofenceId") or key_fence or None
    return event_id, geofence_id


# ── geofence events route (spec 2026-12-12-geofencing § D12) ─────────────────

GEOFENCE_EVENT_WINDOWS_MS: dict[str, int] = {"24h": _TWENTY_FOUR_HOURS_MS, "7d": 7 * _TWENTY_FOUR_HOURS_MS}
GEOFENCE_EVENT_STATUSES = frozenset({"open", "all"})

# Only what the page and the D8 text slots need: never `evidence` or any coordinate (spec S18).
# Every name goes through ExpressionAttributeNames so a DynamoDB reserved word can't break the read.
_GEOFENCE_FIELDS = (
    "vehicleId", "episodeKey", "status", "detectedAt", "closedAtMs", "severity", "eventId", "geofenceId",
    "notified", "fenceName", "openedAtCarMs", "form", "activeHours", "minutes", "limitKph", "speedUnit",
    "alertCode",
)
_GEOFENCE_NAMES = {f"#g{i}": name for i, name in enumerate(_GEOFENCE_FIELDS)}
_GEOFENCE_PROJECTION = ", ".join(_GEOFENCE_NAMES)


def _opened_at_car_ms(item) -> int | None:
    """The ``openedAtCarMs`` attribute, else the SK suffix (``EP#<subject>#<openedAtCarMs>``, F12)."""
    value = item.get("openedAtCarMs")
    if value is not None:
        return int(value)
    suffix = (item.get("episodeKey") or "").rsplit("#", 1)[-1]
    return int(suffix) if suffix.isdigit() else None


def geofence_events_params_valid(window, status) -> bool:
    """True when ``window``/``status`` are accepted; the route answers 400 before any read otherwise."""
    return window in GEOFENCE_EVENT_WINDOWS_MS and status in GEOFENCE_EVENT_STATUSES


def get_geofence_events(
    allowed_vehicle_ids,
    episodes_table,
    *,
    window: str,
    status: str,
    now_ms: int | None = None,
) -> dict:
    """Fleet-wide geofence episodes behind the Geofence Events page.

    The Command Center episodes route with a ``family = geofence`` filter (evaluated by DynamoDB):
      ``"all"``  — EP# items opened (detectedAt) inside the window (``24h`` | ``7d``).
      ``"open"`` — EP# items with status OPEN at any age. Any other status counts as closed.
    Raises ValueError on any other window/status.

    allowed_vehicle_ids: None = unscoped; an empty set = empty result with no table read (identity
    check, never truthiness, spec S7); otherwise filtered to those cars in code. Follows every
    LastEvaluatedKey up to the page cap; pages left → ``truncated: true``.
    """
    if not geofence_events_params_valid(window, status):
        raise ValueError("Invalid window or status")
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    cutoff_ms = now_ms - GEOFENCE_EVENT_WINDOWS_MS[window]

    empty = {"episodes": [], "count": 0, "truncated": False, "window": window}
    # Explicit identity check — not a truthiness test (S7).
    if allowed_vehicle_ids is not None and len(allowed_vehicle_ids) == 0:
        return empty

    from boto3.dynamodb.conditions import Attr  # lazy: boto3 is stubbed in tests

    kept: list = []
    truncated = False
    kwargs = {
        "FilterExpression": Attr("episodeKey").begins_with("EP#") & Attr("family").eq("geofence"),
        "ProjectionExpression": _GEOFENCE_PROJECTION,
        "ExpressionAttributeNames": dict(_GEOFENCE_NAMES),
    }
    for _page in range(_COVERAGE_SCAN_MAX_PAGES):
        resp = episodes_table.scan(**kwargs)
        for item in resp.get("Items", []):
            ep_key = item.get("episodeKey") or ""
            if not isinstance(ep_key, str) or not ep_key.startswith("EP#"):
                continue
            if allowed_vehicle_ids is not None and item.get("vehicleId") not in allowed_vehicle_ids:
                continue
            detected = item.get("detectedAt")
            if detected is None:
                continue
            is_open = item.get("status") == "OPEN"
            if (status == "open" and is_open) or (status == "all" and int(detected) >= cutoff_ms):
                kept.append(item)
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        kwargs["ExclusiveStartKey"] = lek
    else:
        truncated = True

    kept.sort(key=lambda it: int(it.get("detectedAt") or 0), reverse=True)
    episodes = []
    for item in kept:
        event_id, geofence_id = episode_subject(item)
        episodes.append({
            "vehicleId": item.get("vehicleId"),
            "eventId": event_id,
            "geofenceId": geofence_id,
            "status": item.get("status"),
            "severity": item.get("severity"),
            "openedAt": _iso_utc_ms(item.get("detectedAt")),
            "closedAt": _iso_utc_ms(item.get("closedAtMs")),
            "notified": item.get("notified") is True,
            "episodeKey": item.get("episodeKey"),
            "fenceName": item.get("fenceName"),
            "openedAtCarMs": _opened_at_car_ms(item),
            "form": item.get("form"),
            "activeHours": _dec(item.get("activeHours")),
            "minutes": _dec(item.get("minutes")),
            "limitKph": _dec(item.get("limitKph")),
            "speedUnit": item.get("speedUnit"),
            "alertCode": item.get("alertCode"),
        })

    return {"episodes": episodes, "count": len(episodes), "truncated": truncated, "window": window}
