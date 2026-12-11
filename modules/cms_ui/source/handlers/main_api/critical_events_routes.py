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

import logging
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


def _derive_signal_missing(coverage_item: dict, now_ms: int) -> dict:
    """Promote a form's state to SIGNAL_MISSING when any input was last seen > 24 h ago.

    spec D9/D12: SIGNAL_MISSING is derived at read time by the API from lastSeenAtCarMs;
    it is not written by the engine.
    """
    forms = coverage_item.get("forms")
    if not isinstance(forms, dict):
        return coverage_item
    new_forms: dict = {}
    for form_name, form_data in forms.items():
        last_seen = form_data.get("lastSeenAtCarMs") or {}
        state = form_data.get("state")
        if state != "SIGNAL_MISSING" and any(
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
