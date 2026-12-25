# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""HTTP handler for the /state-templates routes.

Spec: .kiro/specs/2026-12-01-fwe-last-known-state § D3-D5, Design B, tasks T2.1b.

This module is intentionally independent of data_processing_api.  Group 3
wires this handler by calling handle(event, deps) with a Deps instance whose
callables and tables are provided by data_processing_api.  No environment
variables are read here; all I/O is injected via Deps.

Routes (path sub-string after /state-templates):
    ''               GET  → list templates
    ''               POST → create template
    '/{name}'        GET  → get template + assignments
    '/{name}'        PUT  → update description / signalIds
    '/{name}'        DELETE → delete template and assignments
    '/{name}/assign' (any method) → dispatch to state_templates_assign
"""
from __future__ import annotations

import json
import logging
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from decimal import Decimal
from typing import Any

import campaign_manifests
import state_templates_store as sst
from _shared.lks_items import (
    F_BUILT_IN,
    F_DEFAULT_STRATEGY,
    F_DESCRIPTION,
    F_FLEET_ID,
    F_NAME,
    F_OWNER,
    F_SIGNAL_IDS,
    F_VIN,
    F_WATCH_UNTIL,
    SESSION_SK_PREFIX,
    STATE_PK,
    STATE_SK,
    TEMPLATES_PK,
    TEMPLATES_SK,
)
from _shared.state_template_ids import validate_name

logger = logging.getLogger(__name__)


@dataclass
class Deps:
    """Dependency bundle injected by Group 3's data_processing_api hook.

    All callables are plain functions so this module never imports
    data_processing_api and can be tested with simple fakes.
    """
    # Auth
    require_access: Any       # (event) -> actor: str; raises Unauthorized
    derive_owner: Any         # (event) -> str: "oem" or "fleet:<id>"
    caller_fleet_ids: Any     # (event) -> frozenset | None; None = unrestricted
    is_platform_admin: Any    # (event) -> bool
    # VIN resolution
    lookup_vin_fleet: Any     # (vin) -> str | None
    lookup_vin_vehicle_id: Any  # (vin) -> str | None
    # DynamoDB table objects (boto3 Table-like)
    templates_table: Any
    vehicle_state_table: Any
    catalog_table: Any
    decoder_table: Any
    # Settings (from lks.json settings block)
    settings: dict
    # Helpers
    now_ms: Any               # () -> int (epoch milliseconds)
    response: Any             # (status: int, body: dict) -> dict
    Unauthorized: type        # exception class raised by auth helpers
    # Model-manifest table: signals are checked against every ACTIVE model's
    # published manifest (spec 2026-12-07-retire-cms-fleet-model D4). None skips the check.
    model_table: Any = None


# ── Route entry point ─────────────────────────────────────────────────────────

def handle(event: dict, deps: Deps) -> dict:
    """Route an API-Gateway-shaped event to the appropriate handler.

    Authorizes first (raising deps.Unauthorized → 403), then dispatches.
    All other unhandled exceptions return a generic 500 without leaking text.
    """
    method = (event.get('httpMethod') or '').upper()
    path = event.get('path', '')
    correlation_id = (
        (event.get('requestContext') or {}).get('requestId') or
        str(uuid.uuid4())
    )

    idx = path.find('/state-templates')
    if idx == -1:
        return deps.response(404, {'error': 'Not found'})
    after = path[idx + len('/state-templates'):]

    try:
        deps.require_access(event)
    except Exception as exc:
        if isinstance(exc, deps.Unauthorized):
            return deps.response(403, {'error': 'Forbidden'})
        logger.exception("correlationId: %s — exception in require_access", correlation_id)
        return deps.response(500, {'error': 'internal error', 'correlationId': correlation_id})

    try:
        return _dispatch(after, method, event, deps)
    except Exception as exc:
        if isinstance(exc, deps.Unauthorized):
            return deps.response(403, {'error': 'Forbidden'})
        logger.exception("correlationId: %s — exception in dispatch", correlation_id)
        return deps.response(500, {'error': 'internal error', 'correlationId': correlation_id})


def _dispatch(after: str, method: str, event: dict, deps: Deps) -> dict:
    """Dispatch to the right handler based on sub-path and method."""
    segments = [s for s in after.split('/') if s]

    # /state-templates  or  /state-templates/
    if not segments:
        if method == 'GET':
            return _handle_list(event, deps)
        if method == 'POST':
            return _handle_create(event, deps)
        return deps.response(405, {'error': f'Method {method} not allowed'})

    # /state-templates/{name}/assign  (anything ending with /assign)
    if len(segments) == 2 and segments[1] == 'assign':
        name = segments[0]
        name_err = validate_name(name)
        if name_err:
            return deps.response(400, {'error': name_err})
        # Deferred import so the module can be monkeypatched in tests.
        import state_templates_assign  # noqa: PLC0415
        return state_templates_assign.handle_assign(event, deps, name)

    # /state-templates/{name}
    if len(segments) == 1:
        name = segments[0]
        name_err = validate_name(name)
        if name_err:
            return deps.response(400, {'error': name_err})
        if method == 'GET':
            return _handle_get(event, deps, name)
        if method == 'PUT':
            return _handle_update(event, deps, name)
        if method == 'DELETE':
            return _handle_delete(event, deps, name)
        return deps.response(405, {'error': f'Method {method} not allowed'})

    return deps.response(404, {'error': 'Not found'})


# ── List ──────────────────────────────────────────────────────────────────────

def _handle_list(event: dict, deps: Deps) -> dict:
    fleet_ids = deps.caller_fleet_ids(event)  # None = unrestricted
    all_templates = sst.list_templates(deps.templates_table)
    visible = [t for t in all_templates if _is_visible(t, fleet_ids)]
    return deps.response(200, {'templates': [_public(t) for t in visible]})


# ── Get ───────────────────────────────────────────────────────────────────────

def _handle_get(event: dict, deps: Deps, name: str) -> dict:
    fleet_ids = deps.caller_fleet_ids(event)
    item = sst.get_template(deps.templates_table, name)
    if item is None or not _is_visible(item, fleet_ids):
        return deps.response(404, {'error': 'Not found'})
    assignments = sst.list_assignments(deps.templates_table, name)
    visible_assigns = _filter_assignments(assignments, fleet_ids)
    return deps.response(200, {
        'template': _public(item),
        'assignments': [_public(a) for a in visible_assigns],
    })


# ── Create ────────────────────────────────────────────────────────────────────

def _handle_create(event: dict, deps: Deps) -> dict:
    body = _parse_body(event)
    if body is None:
        return deps.response(400, {'error': 'Invalid or missing JSON body'})

    # strategy is set per assignment, not on the template definition.
    if 'strategy' in body:
        return deps.response(400, {
            'errors': ['strategy: set per assignment, not on the template definition'],
        })

    catalog = sst.load_catalog(deps.catalog_table)
    per_model_ids = _active_model_signal_ids(deps)
    manifest_ids = _union(per_model_ids)

    result = sst.validate_template(
        body,
        catalog=catalog,
        manifest_signal_ids=manifest_ids,
        settings=deps.settings,
    )
    if result.errors:
        return deps.response(400, {'errors': result.errors})

    owner = deps.derive_owner(event)  # may raise Unauthorized → 403
    now_iso = _now_iso()
    item = sst.def_item(
        name=result.normalized['name'],
        signal_ids=result.normalized['signalIds'],
        owner=owner,
        created_at=now_iso,
        description=result.normalized.get('description'),
    )
    try:
        sst.put_template(deps.templates_table, item)
    except Exception as exc:
        from botocore.exceptions import ClientError
        if isinstance(exc, ClientError) and exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
            return deps.response(409, {'error': 'Template already exists'})
        raise

    created = sst.get_template(deps.templates_table, result.normalized['name'])
    return deps.response(201, {
        'template': _public(created),
        'undecodableSignals': result.undecodable_signals,
        'undecodableByModel': _undecodable_by_model(per_model_ids, result),
        'manifestChecked': result.manifest_checked,
    })


# ── Update ────────────────────────────────────────────────────────────────────

def _handle_update(event: dict, deps: Deps, name: str) -> dict:
    item = sst.get_template(deps.templates_table, name)
    if item is None:
        return deps.response(404, {'error': 'Not found'})

    is_built_in = bool(item.get(F_BUILT_IN))

    # Built-ins may only be edited by platform-admins.
    if is_built_in and not deps.is_platform_admin(event):
        return deps.response(403, {'error': 'Forbidden'})

    # Ownership check for non-built-ins (may raise Unauthorized → 403 via outer try).
    if not is_built_in:
        _check_ownership(item, deps.caller_fleet_ids(event), deps.Unauthorized)

    body = _parse_body(event)
    if body is None:
        return deps.response(400, {'error': 'Invalid or missing JSON body'})

    # Only description and signalIds may be changed on update.
    allowed_update_keys = {'description', 'signalIds'}
    unknown_keys = set(body.keys()) - allowed_update_keys
    if unknown_keys:
        return deps.response(400, {'errors': [f'unknown fields: {sorted(unknown_keys)}']})
    if not body:
        return deps.response(400, {
            'errors': ['body must include at least description or signalIds'],
        })

    catalog = sst.load_catalog(deps.catalog_table)
    per_model_ids = _active_model_signal_ids(deps)
    manifest_ids = _union(per_model_ids)

    result = sst.validate_template(
        body,
        catalog=catalog,
        manifest_signal_ids=manifest_ids,
        settings=deps.settings,
        partial=True,
    )
    if result.errors:
        return deps.response(400, {'errors': result.errors})

    updates: dict[str, Any] = {}
    signal_ids_changed = False
    if F_DESCRIPTION in result.normalized:
        updates[F_DESCRIPTION] = result.normalized[F_DESCRIPTION]
    if F_SIGNAL_IDS in result.normalized:
        updates[F_SIGNAL_IDS] = [Decimal(s) for s in result.normalized[F_SIGNAL_IDS]]
        signal_ids_changed = True

    sst.update_template(
        deps.templates_table,
        name=name,
        updates=updates,
        updated_at=_now_iso(),
        signal_ids_changed=signal_ids_changed,
    )

    updated = sst.get_template(deps.templates_table, name)
    cars_watching = None
    cars_watching_note = None
    if is_built_in:
        cars_watching_note = (
            "not computed for built-in templates (deployed to every FWE car); "
            "any watch on this template stops"
        )
    else:
        assignments = sst.list_assignments(deps.templates_table, name)
        cars_watching = _cars_watching(deps, name, assignments)

    return deps.response(200, {
        'template': _public(updated),
        'carsWatching': cars_watching,
        'carsWatchingNote': cars_watching_note,
        'undecodableSignals': result.undecodable_signals,
        'undecodableByModel': _undecodable_by_model(per_model_ids, result),
        'manifestChecked': result.manifest_checked,
    })


# ── Manifest check (every ACTIVE model) ───────────────────────────────────────

def _active_model_signal_ids(deps: Deps) -> dict | None:
    """{ACTIVE model name: signal IDs its published manifest decodes}, or None when unchecked.

    Same context as campaigns (campaign_manifests.load_manifest_context). A model
    whose ref is blank or unpublished has no cars to decode for (retire spec D3)
    and is left out. A published pointer without a usable snapshot skips the
    check: it only ever produces warnings.
    """
    if deps.model_table is None:
        return None
    try:
        ctx = campaign_manifests.load_manifest_context(deps.decoder_table, deps.model_table)
    except campaign_manifests.ManifestRefusal as exc:
        logger.warning("state-templates manifest check skipped: %s", exc)
        return None
    out: dict = {}
    for name in sorted(ctx.model_refs):
        base = ctx.base_for_model(name)[0]
        if base is not None:
            out[name] = ctx.published[base]['signalIds']
    return out


def _union(per_model_ids: dict | None) -> set | None:
    """Signals some ACTIVE model decodes; undecodableSignals then means no model decodes it."""
    if per_model_ids is None:
        return None
    out: set = set()
    for ids in per_model_ids.values():
        out |= ids
    return out


def _undecodable_by_model(per_model_ids: dict | None, result: Any) -> dict:
    """{model: [template signals that model can't decode]} for the signalIds in this request (warning)."""
    signal_ids = result.normalized.get('signalIds')
    if per_model_ids is None or signal_ids is None:
        return {}
    return {
        name: sorted(int(s) for s in signal_ids if int(s) not in ids)
        for name, ids in per_model_ids.items()
    }


# ── Delete ────────────────────────────────────────────────────────────────────

def _handle_delete(event: dict, deps: Deps, name: str) -> dict:
    item = sst.get_template(deps.templates_table, name)
    if item is None:
        return deps.response(404, {'error': 'Not found'})

    if bool(item.get(F_BUILT_IN)):
        return deps.response(409, {'error': 'Built-in templates cannot be deleted'})

    # Ownership check (may raise Unauthorized → 403 via outer try).
    _check_ownership(item, deps.caller_fleet_ids(event), deps.Unauthorized)

    sst.delete_template_and_assignments(deps.templates_table, name)
    return deps.response(200, {'deleted': True})


# ── Helpers ───────────────────────────────────────────────────────────────────

def _now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _parse_body(event: dict) -> dict | None:
    """Return parsed JSON body, {} for absent body, None on parse error."""
    raw = event.get('body')
    if not raw:
        return {}
    try:
        parsed = json.loads(raw)
        return parsed if isinstance(parsed, dict) else None
    except (ValueError, TypeError):
        return None


def _public(item: dict) -> dict:
    """Strip DynamoDB pk/sk keys from an item dict before returning to callers."""
    return {k: v for k, v in item.items() if k not in (TEMPLATES_PK, TEMPLATES_SK)}


def _is_visible(item: dict, fleet_ids) -> bool:
    """Return True if this template item is visible to the caller.

    fleet_ids=None means unrestricted (platform-admin, connected-services). A fleet-viewer must reach this with
    its own fleet set: Group 3's hook passes a caller_fleet_ids that returns it (the campaign helper raises for viewers).
    """
    if fleet_ids is None:
        return True
    if item.get(F_BUILT_IN):
        return True
    owner = item.get(F_OWNER, '')
    if owner == 'oem':
        return True
    if owner and owner.startswith('fleet:'):
        fleet_id = owner[len('fleet:'):]
        return fleet_id in fleet_ids
    return False


def _filter_assignments(assignments: list, fleet_ids) -> list:
    """Filter assignment items to those whose fleetId is in the caller's fleets."""
    if fleet_ids is None:
        return assignments
    return [a for a in assignments if a.get(F_FLEET_ID) in fleet_ids]


def _check_ownership(item: dict, fleet_ids, Unauthorized: type) -> None:
    """Raise Unauthorized if the caller may not mutate this row.

    Mirrors data_processing_api._check_campaign_ownership:
      - fleet_ids is None      → unrestricted (admin / OEM)
      - fleet_ids is frozenset → owner must be fleet:<id> for id in fleet_ids
      - absent owner           → refused (fail-closed)
    """
    if fleet_ids is None:
        return
    owner = item.get(F_OWNER)
    fleet_values = {f'fleet:{fid}' for fid in fleet_ids}
    if owner not in fleet_values:
        raise Unauthorized(
            f'{fleet_values!r} may not modify template with owner={owner!r}'
        )


def _cars_watching(deps: Deps, name: str, assignments: list) -> list:
    """Return VINs of assignments where SESSION#{name} has watchUntil > now_ms."""
    now = deps.now_ms()
    watching: list[str] = []
    for assignment in assignments:
        vin = assignment.get(F_VIN)
        if not vin:
            continue
        try:
            resp = deps.vehicle_state_table.get_item(
                Key={STATE_PK: vin, STATE_SK: f'{SESSION_SK_PREFIX}{name}'}
            )
        except Exception:
            continue
        sess = resp.get('Item')
        if not sess:
            continue
        watch_until = sess.get(F_WATCH_UNTIL)
        if watch_until is not None:
            try:
                if int(watch_until) > now:
                    watching.append(vin)
            except (TypeError, ValueError):
                pass
    return watching
