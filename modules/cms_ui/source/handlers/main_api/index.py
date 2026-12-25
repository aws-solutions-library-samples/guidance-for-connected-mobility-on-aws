import hashlib
import json
import os
import re
import time
import urllib.error
import urllib.parse
import urllib.request
import boto3
import botocore.config
from datetime import datetime, timedelta, timezone
from cache_client import create_cached_dynamodb_client
from connection_status import resolve_connection_status, parse_timestamp_ms as _parse_ts_cms
import redis_pipeline
import fleet_vehicle_counts
from trip_units import trip_miles
from vehicle_list_summary import (
    cached_open_alert_vehicle_ids,
    cached_snapshot_data,
    summarize as summarize_vehicle_list,
)
from decimal import Decimal
from event_catalog_helper import enrich_event_with_catalog, normalize_event_response
# Connected Services proxy (spec 2026-09-10-cms-connected-services-consumer).
# Imported as a module, not `from ... import *`: every reference below is
# qualified so a reader of the route block can tell at a glance which behaviour
# is this file's and which is the proxy's — the proxy deliberately does NOT
# fleet-scope-filter, and that boundary is easier to keep straight when the
# call sites name it.
import connected_services_proxy
# One exit point for server errors: every 500 leaves with a static message, a
# correlation id and the security headers; exception text goes to CloudWatch only
# (issues/2026-12-09-main-api-error-text-leak).
import server_errors
# Restores Device Farm's remoteAccessSession.endpoints, which the python3.9
# runtime's botocore 1.40.4 drops (issues/2026-09-29-device-farm-viewer-endpoint-never-returned).
import device_farm_endpoints
# Server-side sign-in of the iOS app on a Device Farm session; keeps the demo
# password out of the browser.
import device_farm_autologin
# Per-vehicle health findings read from AVX's findings table (same spec, D11 /
# Task 5.3.alt).
import avx_findings
# Carmaker's connectivity platform (spec 2026-10-26-fleet-connectivity-panel).
# Per-vehicle connectivity read, SigV4-signed to a configured execute-api URL,
# re-projected into the CMS D6 key set.
import connectivity_platform
# Fleet Intelligence Action Queue: reads over AVX's tables and approve/decline/
# rule writes forwarded to AVX with the caller's token (AVX spec
# 2026-10-02-fi-action-queue-stage-a, Group 5).
import fi_action_queue
# Paging and cursors for the fleet-wide trips list
# (issues/2026-10-04-trips-list-no-fleet-scope).
import trips_list
# Bounded pages and cursor for the fleet-wide safety-events list
# (cms-adp-convergence-stage2 task 2.4).
import safety_events_list
import driver_names
# Vehicle rows' faultState in responses: a setter role, never the setter's identity
# (issues/2026-11-12-fleet-console-raw-labels).
import fault_state_view
# DTC rows in GET /dtcs: a clearer role, never the clearer's identity
# (issues/2026-11-12-console-api-identity-fields).
import dtc_row_view
# Precomputed dashboard and trip-count figures (spec 2026-10-04-cms-adp-convergence-stage2 D12).
import dashboard_aggregates
# Critical events read routes (spec 2026-12-08-critical-events-engine, T4.5):
# three GET routes for per-vehicle episodes, fleet-wide coverage, and rules.
import critical_events_routes
# Vehicle attribute reads and the owner-attribute strip (spec 2026-12-17-platform-core-modules D12, Design § 10).
import vehicle_attribute_routes
# Vehicle attribute writes (PATCH, imports) and the fleet vehicle-attributes-changed event (same spec).
import vehicle_attribute_writes
import maintenance_alerts_read
# Scoped GET /api/v1/safety-alerts page reader (latest-event table, fleet scale;
# issues/2026-10-01-safety-alerts-operator-scan).
import safety_alerts_scoped
# Highest `page` GET /api/v1/safety-alerts accepts; a larger one is a 400.
_SAFETY_ALERTS_MAX_PAGE = 1000
# GET /vehicles/{id}/dtcs with a status/source filter: rows read per page and
# the page bound (issues/2026-09-25-dtcs-api-status-filter-after-limit).
_DTC_FILTER_PAGE_ROWS = 200
_DTC_FILTER_MAX_PAGES = 25
# DTC clears mark every active row of the code, with the readers' own "cleared" rule
# (issues/2026-10-05-remote-clear-misses-legacy-active-rows).
import dtc_clear
import vehicle_health
# Plain fault text in place of the UDS path's decoder text
# (issues/2026-11-11-dl1-n1-diagnostics-session-detail, C2).
import dtc_text
# LKS read route and signal-merge helpers
# (spec 2026-12-01-fwe-last-known-state, task T4.1).
import last_known_state
# Create cached DynamoDB client
redis_endpoint = os.environ.get('REDIS_ENDPOINT')
dynamodb_client = create_cached_dynamodb_client(redis_endpoint)
dynamodb = boto3.resource('dynamodb', region_name=os.environ.get('AWS_REGION', 'us-east-1'))
s3_client = boto3.client('s3')

# ── G7: lazily built Cognito IDP client (FG7.1) ───────────────────────────
# Built once on the first FI actions request and reused across warm invocations.
# Short timeouts and at most one attempt bound the time name resolution can add
# to a request (FG7.9 / W2 in review-g7-cycle2.md).  One call's worst case:
# connect_timeout + read_timeout = 1 + 1 = 2 s, which is COGNITO_DEADLINE_S.
# A call that starts just before the deadline can therefore extend the Cognito
# phase by at most ~2 s beyond it.  The resolver's own COGNITO_DEADLINE_S
# provides the per-request ceiling; the client config keeps one call bounded.
_COGNITO_CLIENT = None
_COGNITO_CONFIG = botocore.config.Config(
    connect_timeout=1,
    read_timeout=1,
    retries={"mode": "standard", "total_max_attempts": 1},
)


def _get_cognito():
    """Return the module-level cognito-idp client, creating it on first call."""
    global _COGNITO_CLIENT
    if _COGNITO_CLIENT is None:
        _COGNITO_CLIENT = boto3.client(
            "cognito-idp",
            region_name=os.environ.get("AWS_REGION", "us-east-1"),
            config=_COGNITO_CONFIG,
        )
    return _COGNITO_CLIENT

# ── Fleet-actions response allowlist ──────────────────────────────────────────
# GET /api/v1/fleet-actions returned raw DynamoDB items. `_normalize_action()`
# canonicalises severity/priority and a few other fields but MUTATES IN PLACE and
# returns the whole row — it is a normaliser, not a projection. So every attribute
# on the row egressed.
#
# The prod table carries `tenantId` (a customer brand name) on ~1/3 of rows, which is
# the second half of the 2026-08-10 exposure audit
# (issues/2026-08-10-cms-demo-external-exposure/). The service-history allowlist
# closed 112 of the 144 affected rows; this closes the remaining 32.
#
# It also drops identity and session fields the UI never reads, which the audit did
# not specifically flag but which are the same class of accidental egress:
#   tenantId          customer brand name
#   driverId          an AUTHORIZATION input — main_api's _classify_driver_self
#                     grants driver-scoped access on it; no reason to hand it out
#   driverName        a person's name (e.g. a named demo persona)
#   resolvedBy        an operator identity; carries email addresses on ~1/3 of
#                     resolved rows
#   connectContactId  internal Connect contact id
#   voiceSessionId    internal voice-session id
#   triageSessionId   internal triage-session id
#
# Derived from what the sole consumer reads. `FleetCommandCenter.tsx` accesses exactly
# `actionId, agentResponse, createdAt, domain, priority, severity, status` — verified
# by enumerating every `a.<field>` in that file, and confirmed it does not spread or
# JSON.stringify a raw action. The four additions below are the action's own subject
# (`vehicleId`, `vin`, `actionType`) and its resolution time (`resolvedAt`), which
# `_normalize_action` explicitly sets and which carry no identity.
#
# Allowlist, not denylist: this table is written by FOUR independent producers (see the
# note in the GET route), so a denylist would silently pass the next field any of them
# adds.
_FLEET_ACTION_RESPONSE_FIELDS = frozenset({
    'actionId',
    'actionType',
    'agentResponse',
    'createdAt',
    'domain',
    'priority',
    'resolvedAt',
    'severity',
    'status',
    'vehicleId',
    'vin',
})


def _project_fleet_actions(items):
    """Return fleet-action items reduced to the response allowlist.

    Applied AFTER `_normalize_action()`, so the canonicalised severity/priority values
    survive and only the un-allowlisted attributes are dropped.
    """
    if not items:
        return []
    return [
        {k: v for k, v in item.items() if k in _FLEET_ACTION_RESPONSE_FIELDS}
        for item in items
    ]


# ── Service-history response allowlist ────────────────────────────────────────
# GET /api/v1/service-history previously returned raw DynamoDB items verbatim
# (`'serviceRecords': response.get('Items', [])`). That is how a data-layer value
# became an API-layer exposure: the prod table carries `tenantId` on 112 rows with
# a customer brand name, and the route handed it to every caller even though no UI
# consumer reads it.
#
# Found by the 2026-08-10 prod exposure audit —
# issues/2026-08-10-cms-demo-external-exposure/. Two findings there; this closes
# the *mechanism* half. The other half (`fleet-viewer` grants unscoped cross-fleet
# read, so who can call this is wider than intended) is a separate group-model
# decision tracked as backlog `Viewer scope defect`. This projection is worth
# having regardless of how that lands: it would have contained the brand exposure
# even with the group defect open, which is the argument for defence in depth
# rather than a single choke point.
#
# The allowlist is derived from what the UI actually consumes — every `r.<field>`
# and `serviceDetails.<field>` read in
# `components/alerts/maintenance/ServiceDashboard.tsx` (the sole GET consumer).
# `tenantId` is deliberately absent: it appears nowhere in that consumer.
#
# Allowlist, not denylist, on purpose. A denylist would have to enumerate every
# sensitive field, and would silently pass the next one a writer adds — the same
# reasoning that makes `.gitignore`-style guards the wrong shape for secrets
# (see ~/.kiro/steering/public-mirror-publish.md § the exclusion-mechanism rule).
_SERVICE_HISTORY_RESPONSE_FIELDS = frozenset({
    'alertId',
    'category',
    'cost',
    'createdAt',
    'dealerId',
    'description',
    'estimatedCost',
    'estimatedDuration',
    'notes',
    'provenance',
    'provider',
    'serviceDate',
    'serviceDetails',
    'serviceId',
    'serviceType',
    'status',
    'updatedAt',
    'vehicleId',
    'vin',
})


def _project_service_records(items):
    """Return service-history items reduced to the response allowlist.

    Non-recursive by design: `serviceDetails` is passed through whole because the
    UI reads several keys from it and its contents are written by this same
    Lambda. If a future writer starts putting tenant or account identifiers inside
    `serviceDetails`, this projection will NOT catch them — that is a known limit,
    recorded here rather than left implicit.
    """
    if not items:
        return []
    return [
        {k: v for k, v in item.items() if k in _SERVICE_HISTORY_RESPONSE_FIELDS}
        for item in items
    ]


# ── DMS-owned service fields (D-G5c, D-G5i) ──────────────────────────────────
# When GET /api/v1/service-history merges a DMS RO with a cache row, these keys
# (in CMS camelCase names) are authoritative from DMS. The merge is
# {**cache_extras, **mapped_dms_fields}, so a cache value cannot overwrite a DMS
# value on any of these keys.
#
# Derived from D-G5i's field map:
#   ro_id → serviceId, dealer_id → dealerId, dealer_name → provider,
#   status → status, description → description,
#   opened_at||created_at → serviceDate, created_at → createdAt,
#   updated_at → updatedAt, vehicle_vin → vin (only when ≠ vehicleId),
#   resolved vehicleId → vehicleId.
# NOT DMS-owned (cache supplies): serviceType, category, cost, estimatedCost,
#   estimatedDuration, notes, serviceDetails, alertId.
#
# The frozenset literal is the policy. A test in test_service_history_dms_backed.py
# pins it exactly, so adding a field requires updating both places and produces a
# visible diff rather than a silent widening.
_DMS_OWNED_SERVICE_FIELDS = frozenset({
    'serviceId',
    'vehicleId',
    'vin',
    'dealerId',
    'provider',
    'status',
    'description',
    'serviceDate',
    'createdAt',
    'updatedAt',
})


def _ro_to_service_record(
    dms_ro: dict,
    resolved_vehicle_id: str = '',
) -> dict:
    """Map a DMS narrow-projection RO to a CMS service-history record shape.

    Implements the D-G5i field table exactly.  A key is emitted only when it
    has a non-empty value, so a DMS row missing a field does not blank the
    corresponding cache entry on merge.

    Parameters
    ----------
    dms_ro:
        A single item from the ``{"items": [...]}`` envelope returned by
        DMS ``GET /api/dms/fleet/repair-orders``.  Fields present:
        ``ro_id``, ``vehicle_vin``, ``dealer_id``, ``dealer_name``
        (added by DMS's ``_project_narrow``), ``status``, ``opened_at``,
        ``created_at``, ``updated_at``, ``description``, plus optionally
        ``initiated_by`` and ``recall_id`` (not mapped into CMS allowlist).
    resolved_vehicle_id:
        The vehicleId resolved by the VIN hop (D-G5e).  May differ from
        ``vehicle_vin`` (3 of 8 sampled vehicles).  Empty string when
        unresolvable.
    """
    mapped: dict = {}

    # ro_id → serviceId (D-G5i row 1)
    _ro_id = str(dms_ro.get('ro_id') or '').strip()
    if _ro_id:
        mapped['serviceId'] = _ro_id

    # resolved vehicleId → vehicleId (D-G5i row 10)
    if resolved_vehicle_id:
        mapped['vehicleId'] = resolved_vehicle_id

    # vehicle_vin → vin ONLY when it differs from the resolved vehicleId (D-G5e, D-G5i row 9)
    _veh_vin = str(dms_ro.get('vehicle_vin') or '').strip()
    if _veh_vin and _veh_vin != resolved_vehicle_id:
        mapped['vin'] = _veh_vin

    # dealer_id → dealerId (D-G5i row 2)
    _dealer_id = str(dms_ro.get('dealer_id') or '').strip()
    if _dealer_id:
        mapped['dealerId'] = _dealer_id

    # dealer_name → provider (D-G5i row 3); empty string when unknown roster id
    _dealer_name = dms_ro.get('dealer_name')
    if _dealer_name is not None:
        # Always emit; an empty string signals "not in roster" cleanly (D-G3d)
        mapped['provider'] = str(_dealer_name)

    # status → status (D-G5i row 4); DMS vocabulary ('Draft'), not CMS's 'scheduled'
    _status = str(dms_ro.get('status') or '').strip()
    if _status:
        mapped['status'] = _status

    # description → description (D-G5i row 5)
    _desc = str(dms_ro.get('description') or '').strip()
    if _desc:
        mapped['description'] = _desc

    # opened_at || created_at → serviceDate (D-G5i row 6)
    _service_date = str(
        dms_ro.get('opened_at') or dms_ro.get('created_at') or ''
    ).strip()
    if _service_date:
        mapped['serviceDate'] = _service_date

    # created_at → createdAt (D-G5i row 7)
    _created_at = str(dms_ro.get('created_at') or '').strip()
    if _created_at:
        mapped['createdAt'] = _created_at

    # updated_at → updatedAt (D-G5i row 8)
    _updated_at = str(dms_ro.get('updated_at') or '').strip()
    if _updated_at:
        mapped['updatedAt'] = _updated_at

    # initiated_by and recall_id: NOT in CMS allowlist — deliberately unmapped (D-G5i)

    return mapped


# ── Redirect refusal for token-bearing outbound calls (D-G5f) ─────────────────
# Hoisted from inside GET /api/v1/dealers per D-G5f: T5.2 adds two more
# outbound calls that carry the caller's Cognito token and each needs identical
# treatment. Three copies of a security control is the drift shape; sharing is
# available here and strictly better.
#
# The dealers branch keeps its own response bodies, log lines and endpoint
# validation unchanged — only the class definition moved. The four redirect tests
# in test_dealers_endpoint.py patch HTTPSHandler.https_open / HTTPHandler.http_open
# (below the opener), so they pass identically whether the class is defined inside
# the branch or at module scope.
#
# The endpoint validation (`https://` check and empty check) is NOT merged into
# this class — that check is caller-specific and stays inline. This class only
# refuses the redirect.

class _RefuseRedirects(urllib.request.HTTPRedirectHandler):
    """Refuse every redirect on a request that carries the caller's token.

    The caller performs an `https://` check exactly once before the first byte
    is sent. The default ``urlopen`` opener installs ``HTTPRedirectHandler``,
    which re-issues the request to whatever ``Location`` the response names —
    carrying the ``Authorization`` header with it. A compromised or misconfigured
    downstream service could therefore answer ``302 Location: http://…`` and
    receive a live Cognito token that the one-shot scheme check never re-examined.

    Refusing outright rather than re-validating: these routes talk to exactly one
    known service at a configured address, so a redirect is never a legitimate
    outcome. Re-validating would be a policy to keep correct; refusing is a
    property.

    Raising ``HTTPError`` puts the 3xx on the existing error path, which maps
    anything outside (401, 403) to 502.
    """

    def redirect_request(self, req, fp, code, msg, headers, newurl):
        raise urllib.error.HTTPError(
            req.full_url, code,
            'redirect refused on a token-bearing request', headers, fp,
        )


# Client fields POST /api/dispatch forwards to DMS's fleet booking route (prompt 390). Everything else in the client
# body is dropped; vehicle_vin is always the CMS-resolved value. See the dispatch branch for why the route's other
# fields (lines, labor_op, recall_id, avx_action_id, customer_channel_pref) are not on this list.
_DISPATCH_FORWARDED_FIELDS = ('dealer_id', 'description', 'evidence')


# ── API field normalization (camelCase boundary) ──────────────────────────────
# Codified contract for the /api/v1/vehicles/{id} response shape. DDB writers
# may write snake_case or camelCase (see seed scripts, admin Lambdas, Flink
# processors); this Lambda normalizes on read so UI consumers see camelCase
# only — except for an allowlist of fields preserved as-is by convention
# (oem_source, oem1_*, subscription_service_activation_date,
# assigned_driver_id, enrollment_pending, lat, lng).
#
# Spec: cms/.kiro/specs/2026-06-09-cms-api-field-normalization/spec.md
# Contract: docs/tech.md § "Vehicle API field convention"
#
# Allowlist via omission: any key NOT in _SNAKE_TO_CAMEL passes through
# unchanged. Non-recursive: only top-level dict keys are renamed; nested
# dicts (e.g. inside `currentLocation`) are NOT recursed.
_SNAKE_TO_CAMEL = {
    # Vehicle metadata
    'license_plate':        'licensePlate',
    'vehicle_type':         'vehicleType',
    'fleet_id':             'fleetId',
    'fleet_name':           'fleetName',
    'fuel_type':            'fuelType',
    'fuel_level':           'fuelLevel',
    'battery_level':        'batteryLevel',
    'last_maintenance':     'lastMaintenance',
    'next_maintenance_due': 'nextMaintenanceDue',
    'insurance_expiry':     'insuranceExpiry',
    'registration_expiry':  'registrationExpiry',
    'driver_assigned':      'driverAssigned',
    'auto_registered':      'autoRegistered',
    'has_certificate':      'hasCertificate',
    'last_updated':         'updatedAt',         # legacy alias collapse
    'last_seen_at':         'lastSeenAt',
    'enrolled_at':          'enrolledAt',
    'activated_at':         'activatedAt',
    # Trip-shape (consolidated GET vehicle response 'trips' array)
    'trip_id':              'tripId',
    'driver_name':          'driverName',
    'assigned_driver':      'driverName',        # alias collapse
    'total_distance':       'totalDistance',
    'total_length':         'totalDistance',     # alias collapse
    # MaintenanceAlert-shape ('maintenance' array)
    'alert_type':           'alertType',
    'due_date':             'dueDate',
    'scheduled_date':       'dueDate',           # alias collapse
}


def _newest_by_vehicle_time(items):
    """The telemetry item with the largest car time, or None for no items (FWE parity 2b, spec D6, T8.3).

    ``vehicleTime`` (epoch ms, set by FWTelemetryProcessor for FWE uploads) wins; an item without it (simulator,
    OEM) is ranked by ``timestamp`` (IoT arrival, epoch ms). A tie keeps the earlier item, which is the newer by
    arrival because callers pass the query's newest-first order. Unparseable values rank lowest.
    """
    def _key(item):
        for field in ('vehicleTime', 'timestamp'):
            v = item.get(field)
            if v is None or isinstance(v, bool):
                continue
            try:
                return float(v)
            except (TypeError, ValueError):
                continue
        return float('-inf')

    best = None
    for item in items or []:
        if best is None or _key(item) > _key(best):
            best = item
    return best


def _camelize(d):
    """Rename known snake_case keys to camelCase per ``_SNAKE_TO_CAMEL``.

    Allowlist via omission: any key not in the map passes through unchanged.
    Non-recursive: nested dicts inside values are not walked. Non-dict input
    (None, list, str, etc.) is returned unchanged so callers can apply this
    safely to optional / mixed-type values.

    Multiple snake keys may map to the same camel target (alias collapse,
    e.g. ``assigned_driver`` and ``driver_name`` both → ``driverName``).
    Behavior is dict-comprehension last-key-wins on collision; in practice
    writers set only one of each alias pair.
    """
    if not isinstance(d, dict):
        return d
    return {_SNAKE_TO_CAMEL.get(k, k): v for k, v in d.items()}


# ── Fleet input validation constants ─────────────────────────────────────────
# Dual-read per 2026-06-09-cms-data-source-model-refactor Phase A
_VALID_DATA_SOURCES = frozenset({
    'vehicle-telemetry', 'cloud-telemetry',
    'onboard-fwe', 'cloud-oem1',
})
_MAX_MANIFEST_ID_LEN = 256
_MAX_DEFAULT_VEHICLE_MODEL_ID_LEN = 256
_MAX_MODEL_MANIFEST_NAME_LEN = 128  # spec 2026-08-28-cms-cert-follows-model § D1
_MAX_CAMPAIGN_TEMPLATE_REF_LEN = 128  # spec 2026-09-01-cms-campaign-follows-enrollment § W1
# Campaign start/expiry attributes copied from a template onto the rows main_api writes (spec
# 2026-12-23-campaign-schedule D2; services/data_processing/lambda/campaign_schedule.py SCHEDULE_KEYS).
_CAMPAIGN_SCHEDULE_KEYS = ('startTime', 'expiryTime')

# Valid `producer` values.  Distinct from `dataSource` (delivery) and
# `oem_source` (frozen legacy).  See spec
# 2026-09-14-cs-portal-data-model-backend § "Vehicle identity — producer vs
# delivery".  `producer` is mandatory on every vehicle write; no default, no
# derivation from other fields.
_VALID_PRODUCERS = frozenset({'meridian', 'oem1', 'cms-native'})


def _normalize_year(raw):
    """Coerce a vehicle `year` to an int, or None when there is no usable value.

    Why this exists: `year` reached DynamoDB as whatever the caller sent, and the
    create path defaulted a missing value to `''` — an empty **String**. One
    String among 154 Numbers made `sortBy=year` raise
    `TypeError: '<' not supported between instances of 'str' and 'decimal.Decimal'`
    and return HTTP 500 for the entire vehicles list. Writing a consistent type
    at the boundary is the actual closure; `_sort_key`'s tolerance is the safety
    net, not the fix. See
    issues/2026-09-23-vehicle-year-mixed-type-breaks-sort/.

    Returns None to mean "omit the attribute", NOT to be written as a value.
    Writing None would store a DynamoDB NULL, which is a *third* type and makes
    the original problem worse rather than better. Absent is honest, and
    `_sort_key` already orders absent predictably. 0 is deliberately not used —
    it would render as a real model year.

    Accepts an int-ish String ("2023", " 2023 ") because callers legitimately
    send form values as text; that is the one conversion worth doing silently.
    """
    if raw is None:
        return None
    if isinstance(raw, bool):  # bool is an int subclass; never a model year
        return None
    if isinstance(raw, (int, float, Decimal)):
        # Handled before the str path because `int("2023.0")` raises, so a JSON
        # float — which `json.loads` produces for `{"year": 2023.0}` — would
        # otherwise be silently dropped. NaN/inf raise here and fall through.
        try:
            return int(raw)
        except (ValueError, OverflowError):
            return None
    if isinstance(raw, str) and not raw.strip():
        return None
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return None


_DRIVER_ID_IDENTITY = re.compile(r'^DRV-[A-Za-z0-9][A-Za-z0-9-]*$')
_DRIVER_ID_LEGACY = re.compile(r'^DRIVER[-_](\d+)$', re.IGNORECASE)


def _canonical_driver_id(raw):
    """Normalise a trip's ``driverId`` to the drivers-table key, or None.

    ONE module-level copy on purpose. This logic previously existed as two
    nested functions inside the request handler — ``_canonical_driver_id_single``
    on the trip-detail path and ``_canonical_driver_id`` on the trip-list path —
    carrying the identical defect, untestable because neither was importable.

    The defect: both accepted only ``DRV-\\d{4}`` (``DRV-0054``) and the legacy
    ``DRIVER-54`` form, and returned None for everything else. Staging's drivers
    table holds 12 rows of which **6** are ``DRV-<TOKEN>-<digits>``
    (``DRV-MRDN-0015``, ``DRV-ENT-001``, ``DRV-SA-001``, ``DRV-TECH-001``, ...),
    a scheme introduced after this function was written. For all six, canonical
    resolution returned None, the batched name lookup never ran, and the caller
    fell through to its ``elif raw_did`` branch and emitted the raw ID as the
    driver's *name*. ``TripsTable.tsx`` then refuses to display a ``DRV-``
    prefixed string and renders **"Unassigned"** — so a trip carrying a correct
    ``driverName`` of "Marcus Reyes" in DynamoDB displayed as unassigned.
    See issues/2026-09-23-driver-id-canonicaliser-rejects-non-numeric-ids/.

    Being permissive is safe here and strictly better than being narrow: an
    unknown key passed to BatchGetItem simply returns no item, and the callers
    already degrade to showing the raw ID when resolution misses. A narrow regex
    does not prevent a bad lookup, it prevents a *good* one.

    Returns the drivers-table key, or None when `raw` is not a driver-ID shape
    at all (so the caller can distinguish "no driver" from "unresolvable driver").
    """
    if not raw or not isinstance(raw, str):
        return None
    raw = raw.strip()
    if _DRIVER_ID_IDENTITY.match(raw):
        # Already a table key — DRV-0054 and DRV-MRDN-0015 alike.
        return raw
    m = _DRIVER_ID_LEGACY.match(raw)
    if m:
        try:
            return f'DRV-{int(m.group(1)):04d}'
        except (TypeError, ValueError):
            return None
    return None


def _looks_like_driver_id(value) -> bool:
    """True when `value` is an ID rather than a person's name.

    Used to decide whether a trip's STORED ``driverName`` is usable. Rows exist
    whose ``driverName`` was written as the ID, and passing one through as a name
    is what the frontend guard exists to catch.
    """
    if not value or not isinstance(value, str):
        return False
    v = value.strip()
    return bool(_DRIVER_ID_IDENTITY.match(v) or _DRIVER_ID_LEGACY.match(v))


_ENERGY_SIGNAL_PREFERENCE = (
    # (telemetry field, basis, is_state_of_charge)
    # Reads stored telemetry rows by trip. FleetWise rows carry ev_soc (VSS 6.1);
    # MQTT/OEM rows still carry soc (D-2).
    ('ev_soc', 'ev_state_of_charge', True),
    # history until vss_rename --rewrite-stores (T3.3)
    ('powertrainEVStateOfCharge', 'ev_state_of_charge', True),
    ('soc', 'ev_state_of_charge', True),
    ('fuelLevel', 'fuel_level', False),
)


def _numeric_series(rows, field):
    """Non-null numeric values for `field`, in the order `rows` are given.

    Telemetry messages are HETEROGENEOUS — a FleetWise-style payload carries a
    subset of signals, so a given field is absent from most rows. Measured on
    staging: one vehicle's latest message had none of the energy fields, another
    had only `fuelLevel`. Taking the first and last ROW and reading the field off
    them therefore yields None most of the time; the series has to be built from
    the rows that actually carry it.
    """
    out = []
    for r in rows:
        v = r.get(field)
        if v is None or v == '':
            continue
        try:
            out.append(float(v))
        except (TypeError, ValueError):
            continue
    return out


def compute_trip_energy(rows, battery_capacity_kwh=None):
    """Energy consumed over a trip, or None when no signal reports it.

    `rows` must be telemetry dicts in ascending timestamp order.

    Returning None rather than zero is the whole point. On the Meridian fleet the
    EV signals are present in the schema but flat: `ev_soc`, `soc` and
    `ev_energy_consumed` all read 0 across every row of a trip (`is_ev` is 0 on
    those vehicles), while `fuelLevel` moves 89.5 -> 75.5. Reporting "0 kWh" for
    that trip would state that it consumed no energy, when the truth is that
    nothing reported it — the same class of error as rendering a missing driver
    as "Unassigned".

    A signal is usable only when it has at least two samples AND they are not all
    zero. "All zero" means unreported; values that vary and happen to net to zero
    are kept, because that is a real measurement.

    `usedKwh` is derived ONLY from a state-of-charge basis against a known pack
    capacity. A fuel percentage is not convertible to kWh without tank capacity
    and an energy density, neither of which is on the vehicle record — so the
    fuel basis reports percent only rather than inventing a number.
    """
    for field, basis, is_soc in _ENERGY_SIGNAL_PREFERENCE:
        series = _numeric_series(rows, field)
        if len(series) < 2:
            continue
        if all(v == 0 for v in series):
            continue  # present in the schema, never reported
        start, end = series[0], series[-1]
        used = start - end
        result = {
            'basis': basis,
            'signal': field,
            'startPercent': round(start, 2),
            'endPercent': round(end, 2),
            'usedPercent': round(used, 2),
            'samples': len(series),
        }
        if is_soc and battery_capacity_kwh:
            try:
                cap = float(battery_capacity_kwh)
                if cap > 0:
                    result['usedKwh'] = round(cap * used / 100.0, 2)
                    result['batteryCapacityKwh'] = cap
            except (TypeError, ValueError):
                pass
        return result
    return None


def _is_cloud_telemetry(data_source: str) -> bool:
    return data_source in {'cloud-telemetry', 'cloud-oem1'}

class UnclassifiableVehicleError(ValueError):
    """A vehicle row carries neither a dataSource nor a legacy oem_source
    hint sufficient to determine classification. Callers on the read path
    should catch this and fall back to a 'Unknown' rendering; callers on
    the write path should never see it (the write-path validation ensures
    every fresh row is classifiable).

    Spec: cms/.kiro/specs/2026-08-29-cms-vehicle-classification/spec.md § D1
    """


def _classify_vehicle(vehicle_item: dict) -> str:
    """Return 'onboard' or 'offboard' for a vehicle row.

    Precedence:
      1. vehicle_item['dataSource'] if present and in the closed enum
         (dual-read via _is_cloud_telemetry).
      2. vehicle_item['oem_source'] == 'oem1'  → offboard (legacy fallback).
      3. Raise UnclassifiableVehicleError otherwise.

    NEVER reads 'make'. NEVER reads a brand string. NEVER falls through
    silently to a default classification — that would replicate the
    fail-open pattern this spec exists to close.

    Spec: cms/.kiro/specs/2026-08-29-cms-vehicle-classification/spec.md § D1
    """
    ds = vehicle_item.get('dataSource')
    if isinstance(ds, str) and ds in _VALID_DATA_SOURCES:
        return 'offboard' if _is_cloud_telemetry(ds) else 'onboard'
    oem = vehicle_item.get('oem_source')
    if oem == 'oem1':
        return 'offboard'
    raise UnclassifiableVehicleError(
        f"Vehicle {vehicle_item.get('vehicleId')!r} carries no dataSource "
        "and no legacy oem_source hint. Run "
        "deployment/scripts/backfill_vehicle_classification.py before this "
        "row can be classified."
    )


def _model_manifest_exists(name: str) -> bool:
    """Closed-set check against the model-manifest catalog DDB table.
    Mirrors the access pattern in services/data_processing/lambda/data_processing_api.py:1163.
    Fails-closed when MODEL_MANIFEST_TABLE_NAME env var is not set.
    """
    table_name = os.environ.get('MODEL_MANIFEST_TABLE_NAME')
    if not table_name:
        return False
    table = dynamodb.Table(table_name)
    resp = table.scan(
        FilterExpression='sk = :sk',
        ExpressionAttributeValues={':sk': f'MODEL#{name}'},
    )
    return bool(resp.get('Items'))


def _load_model_manifest(name: str) -> 'dict | None':
    """Return the full model-manifest item dict, picking the highest ACTIVE version.

    Returns None when: MODEL_MANIFEST_TABLE_NAME unset (fail-closed), no rows match
    the sk, or all matching rows are non-ACTIVE. Handler validates ACTIVE + carries
    decoderManifestRef separately — this helper is a raw fetch.

    Spec: cms/.kiro/specs/2026-08-28-cms-cert-follows-model/spec.md § D1
    """
    table_name = os.environ.get('MODEL_MANIFEST_TABLE_NAME')
    if not table_name:
        return None
    table = dynamodb.Table(table_name)
    resp = table.scan(
        FilterExpression='sk = :sk',
        ExpressionAttributeValues={':sk': f'MODEL#{name}'},
    )
    items = resp.get('Items', [])
    active = [i for i in items if i.get('status') == 'ACTIVE']
    if not active:
        return None
    # Pick highest modelManifestVersion; stored as string — int-cast with lex fallback.
    def _version_key(item):
        v = item.get('modelManifestVersion', '0')
        try:
            return (1, int(v))
        except (ValueError, TypeError):
            return (0, str(v))
    return max(active, key=_version_key)


def _load_fleet(fleet_id):
    """Return the full fleet item dict or None.

    Fails-closed when FLEETS_TABLE_NAME env var is not set.
    Used by the vehicle-creation validator to look up the fleet's
    data_source and transform_manifest_id.

    NOTE: This helper is intentionally duplicated from
    services/connectors/oem1/admin_add_vehicle/handler.py — the two Lambda
    bundles are separate and cannot share code. Duplication by intent,
    per spec 2026-08-29-cms-vehicle-classification § D3.

    Spec: cms/.kiro/specs/2026-08-29-cms-vehicle-classification/spec.md § D3
    """
    if not fleet_id:
        return None
    table_name = os.environ.get('FLEETS_TABLE_NAME')
    if not table_name:
        return None
    table = dynamodb.Table(table_name)
    resp = table.get_item(Key={'fleetId': fleet_id})
    return resp.get('Item')


def _event_catalog_table():
    """The event catalog, named as the /api/v1/event-catalog route names it (dtc_text.py)."""
    return dynamodb.Table(os.environ.get(
        'EVENT_CATALOG_TABLE', f'cms-{os.environ.get("DEPLOYMENT_STAGE", "prod")}-event-catalog'))


# Statuses PATCH /api/v1/maintenance-alerts/{alertId} accepts: the ones the UI
# reads (vehicle Service tab filters and header, Service dashboard).
# issues/2026-10-05-trips-driver-filter-and-alert-status
_MAINTENANCE_ALERT_PATCH_STATUSES = frozenset({'OPEN', 'SCHEDULED', 'IN_PROGRESS', 'COMPLETED'})


def _credential_clients():
    """IoT and Secrets Manager clients for the vehicle DELETE route's credential
    teardown. A function so tests can replace both with fakes.
    issues/2026-10-05-vehicle-delete-leaves-iot-keys
    """
    return boto3.client('iot'), boto3.client('secretsmanager')


def _is_iana_time_zone(value) -> bool:
    """True when *value* names a zone in the IANA tz database (SDV OTA D8 ``timeZone``)."""
    if not isinstance(value, str) or not value or len(value) > 64:
        return False
    from zoneinfo import ZoneInfo, ZoneInfoNotFoundError
    try:
        ZoneInfo(value)
    except (ZoneInfoNotFoundError, ValueError):
        return False
    return True


def _issue_vehicle_certificate(iot_client, dynamodb, vehicle_item, model_manifest, on_minted=None):
    """Mints an IoT cert + Thing for a vehicle-telemetry vehicle, binds the cert to
    the thing exclusively, and attaches CMS-Vehicle-IoT-Policy-Scoped, which limits
    the cert to that one vehicle's topics. Idempotent on Thing
    (create-then-catch-exists); NOT idempotent on the cert itself (each call mints
    a fresh cert). The caller decides whether to invoke it.

    Spec 2026-10-01-cms-iot-device-policy-vin-binding § Design 2:
      - refuse before minting if another thing already carries this vehicleId,
        and re-check after setting the attribute (both fail closed)
      - create_keys_and_certificate(setAsActive=True)
      - ensure the model thing type (SDV OTA D4: name = modelManifestName,
        vehicleId searchable; a missing/invalid name refuses before any IoT call)
      - create_thing(thingName=vin, thingTypeName, attributePayload vehicleId), or
        update_thing(thingTypeName, ...) on AlreadyExists
      - create the scoped policy, or diff-and-publish a new version (5-version
        LRU trim); never write into the legacy CMS-Vehicle-IoT-Policy
      - attach_thing_principal(EXCLUSIVE_THING) + attach_principal_policy(scoped)
      - ensure CMS-Vehicle-IoT-Policy-Sim and attach it: CMS stores the key, so a
        simulator may connect as {vin}-sim / {vin}-sim-<run>
      - put_item into VEHICLE_CERTIFICATES_TABLE_NAME
      - mutate vehicle_item in-place to include hasCertificate=True + certificateId
      - on failure: mutate vehicle_item to hasCertificate=False + certificateError=str(e);
        do NOT re-raise

    The model_manifest argument is accepted for future use and currently unused.

    on_minted, when given, is called with the new certificate's ARN right after
    create_keys_and_certificate and before the secret is written; if it raises,
    the attempt fails like any other step. POST /api/v1/vehicles/{id}/certificate
    uses it to record the certificate so a failed attempt can retire it
    (spec 2026-10-09-provision-vehicle-certificate § D4).

    Spec: cms/.kiro/specs/2026-08-28-cms-cert-follows-model/spec.md § D2
    """
    try:
        # Check if environment variable exists
        cert_table_name = os.environ.get('VEHICLE_CERTIFICATES_TABLE_NAME')
        if not cert_table_name:
            print(f"🔐 ERROR: VEHICLE_CERTIFICATES_TABLE_NAME environment variable not set!")
            raise Exception("VEHICLE_CERTIFICATES_TABLE_NAME environment variable not set")

        print(f"🔐 Using certificates table: {cert_table_name}")

        # VIN is used as the IoT Thing name.
        thing_name = vehicle_item['vin']

        # Bounded paging for both uniqueness checks: raises instead of looping
        # on a response it cannot trust (issue
        # 2026-10-02-iot-create-path-list-things-loop-never-ends-on-mock).
        from iot_device_policy import (
            ensure_thing_type,
            list_things_with_vehicle_id,
            validate_thing_type_name,
        )

        # SDV OTA D4: the thing type is the row's modelManifestName. Refuse a
        # missing or unusable name before any IoT call (nothing minted).
        thing_type_name = validate_thing_type_name(vehicle_item.get('modelManifestName'))

        # S1.1 pre-mint uniqueness check (spec § Design 2):
        # Before minting a certificate, confirm no other thing already carries
        # this vehicleId.  list_things uses exact-match (no usePrefixAttributeValue).
        # Follow all pages.
        for _t in list_things_with_vehicle_id(iot_client, vehicle_item['vehicleId']):
            if _t["thingName"] != thing_name:
                # Name only the last 4 characters: this message reaches the
                # API caller as certificateError, and the other thing name is a VIN.
                raise Exception(
                    f"vehicleId {vehicle_item['vehicleId']!r} already assigned "
                    f"to another vehicle (...{_t['thingName'][-4:]})"
                )

        # Create certificate
        print(f"🔐 Creating IoT certificate...")
        cert_response = iot_client.create_keys_and_certificate(setAsActive=True)
        print(f"🔐 Certificate created: {cert_response['certificateId']}")
        if on_minted is not None:
            on_minted(cert_response['certificateArn'])

        # Spec 2026-10-03-cms-iot-key-delivery § D1, D4:
        # Order: mint → write the secret → provision → write the row.
        # The DynamoDB row MUST NOT carry certificatePem or privateKey.
        # On secret write failure retire the just-minted certificate and re-raise
        # (caught by the outer except) so no row is written.
        from vehicle_cert_store import store_material, row_fields, PLAINTEXT_ROW_FIELDS
        stage = os.environ.get('DEPLOYMENT_STAGE', 'prod')
        sm_client = boto3.client('secretsmanager')
        try:
            secret_arn = store_material(
                sm_client,
                stage=stage,
                vehicle_id=vehicle_item['vehicleId'],
                certificate_id=cert_response['certificateId'],
                certificate_pem=cert_response['certificatePem'],
                private_key=cert_response['keyPair']['PrivateKey'],
            )
            print(f"🔐 Certificate material stored in Secrets Manager: {cert_response['certificateId'][:8]}...")
        except Exception as sm_error:
            # Secret write failed. The just-minted certificate has no thing,
            # no policy, and its private key exists only in this Lambda's
            # memory — it cannot authenticate any device.
            # decisions.md 2026-10-04 (W5 ruling): UpdateCertificate /
            # DeleteCertificate grant dropped to prevent the public-facing
            # Lambda from reactivating retired certs.  Log the certificate ID
            # prefix for operator cleanup via rotate_vehicle_certs.py --phase
            # plan (orphan shows as ACTIVE cert with no thing).
            print(
                f"🔐 Secret write failed ({type(sm_error).__name__}); "
                f"orphan certificate {cert_response['certificateId'][:8]}... "
                "requires manual cleanup via rotate_vehicle_certs.py --phase plan"
            )
            raise

        # Create IoT Thing using VIN as thing name; set vehicleId attribute and
        # the model thing type (SDV OTA D4; type ensured first, as in
        # iot_device_policy.post_mint_provision).
        # Swallow AlreadyExists (re-enrollment); call update_thing to ensure the
        # attribute and type are set even on existing things.
        ensure_thing_type(iot_client, thing_type_name)
        try:
            iot_client.create_thing(
                thingName=thing_name,
                thingTypeName=thing_type_name,
                attributePayload={"attributes": {"vehicleId": vehicle_item['vehicleId']}},
            )
            print(f"🔗 Created IoT Thing: {thing_name}")
        except iot_client.exceptions.ResourceAlreadyExistsException:
            iot_client.update_thing(
                thingName=thing_name,
                thingTypeName=thing_type_name,
                attributePayload={
                    "attributes": {"vehicleId": vehicle_item['vehicleId']},
                    "merge": True,
                },
            )
            print(f"🔗 IoT Thing already exists, attribute updated: {thing_name}")
        except Exception as thing_error:
            print(f"🔗 Error creating IoT Thing: {str(thing_error)}")
            raise thing_error

        # S1.1 post-write uniqueness re-check (spec § Design 2):
        # After setting the attribute, confirm at most one thing carries this
        # vehicleId.  If a concurrent enrollment raced us, remove our attribute
        # and fail closed so both enrollments fail rather than either succeeding
        # with a shared vehicleId.
        _all_pw = list_things_with_vehicle_id(iot_client, vehicle_item['vehicleId'])
        _conflicts_pw = [_t for _t in _all_pw if _t["thingName"] != thing_name]
        if _conflicts_pw:
            # Remove this thing's attribute so neither side owns the vehicleId.
            # Setting attributePayload.attributes["vehicleId"] = "" with merge=True
            # clears the attribute (per AWS IoT update_thing docs: an empty string
            # value removes the attribute from the search index).
            iot_client.update_thing(
                thingName=thing_name,
                attributePayload={"attributes": {"vehicleId": ""}, "merge": True},
            )
            raise Exception(
                f"vehicleId conflict detected after write with "
                f"{len(_conflicts_pw)} other vehicle(s) "
                f"({', '.join('...' + _t['thingName'][-4:] for _t in _conflicts_pw)})"
            )

        # Use the scoped IoT policy, rendered from the single source of truth
        # (spec § Design 1: one module, one document). Each vehicle certificate
        # is attached exclusively to its own thing (EXCLUSIVE_THING), which
        # carries the vehicleId attribute, and holds this policy plus
        # CMS-Vehicle-IoT-Policy-Sim (attached below). Never
        # write into the legacy CMS-Vehicle-IoT-Policy name: that broad policy
        # was deleted once every certificate moved off it (spec
        # 2026-10-01-cms-iot-device-policy-vin-binding T3.3), and the role's
        # iot:CreatePolicy grant is limited to the scoped name.
        shared_policy_name = "CMS-Vehicle-IoT-Policy-Scoped"
        from iot_device_policy import render_device_policy
        shared_policy_document = render_device_policy(
            os.environ.get('DEPLOYMENT_STAGE', 'prod')
        )

        # Create or update the shared IoT policy.
        #
        # AWS IoT policies are versioned with a hard cap of 5
        # versions per policy. The previous "create-only" code
        # path silently no-op'd on `ResourceAlreadyExistsException`,
        # which meant any drift between the in-source
        # `shared_policy_document` and the live policy in IoT
        # Core stayed forever — exactly how the demo ended up
        # with a stale policy missing the `cms/fleetwise/.../
        # decoder_manifests` subscribe rule. New agent
        # provisionings attached that stale policy and
        # FleetWise Edge Agent rejected with reason code
        # 135 (Not authorized) on the decoder-manifest
        # subscribe.
        #
        # Now: create on first call, otherwise compare the
        # default version against the in-source document and
        # publish + set-default a new version when they
        # differ. Trim non-default versions if we'd cross the
        # 5-version limit.
        desired_doc_str = json.dumps(shared_policy_document, sort_keys=True, separators=(",", ":"))
        try:
            iot_client.create_policy(
                policyName=shared_policy_name,
                policyDocument=json.dumps(shared_policy_document)
            )
            print(f"🔐 Created shared IoT Policy: {shared_policy_name}")
        except iot_client.exceptions.ResourceAlreadyExistsException:
            # Compare the live default version's document to
            # what the source says. If they match, nothing to
            # do. If not, publish a new version (and prune
            # the oldest non-default if needed).
            try:
                live = iot_client.get_policy(policyName=shared_policy_name)
                live_doc_str = json.dumps(json.loads(live["policyDocument"]), sort_keys=True, separators=(",", ":"))
            except Exception as e:
                print(f"🔐 Could not read live policy for diff: {e}")
                live_doc_str = ""
            if live_doc_str == desired_doc_str:
                print(f"🔐 Shared IoT Policy already up-to-date: {shared_policy_name}")
            else:
                print(f"🔐 Shared IoT Policy drifted; publishing new version: {shared_policy_name}")
                try:
                    # Make room if we're at the 5-version cap.
                    vers = iot_client.list_policy_versions(policyName=shared_policy_name).get("policyVersions", [])
                    non_default = [v for v in vers if not v.get("isDefaultVersion")]
                    # Sort oldest-first by createDate.
                    non_default.sort(key=lambda v: v.get("createDate"))
                    while len(vers) >= 5 and non_default:
                        oldest = non_default.pop(0)
                        iot_client.delete_policy_version(
                            policyName=shared_policy_name,
                            policyVersionId=oldest["versionId"],
                        )
                        vers = [v for v in vers if v["versionId"] != oldest["versionId"]]
                    iot_client.create_policy_version(
                        policyName=shared_policy_name,
                        policyDocument=json.dumps(shared_policy_document),
                        setAsDefault=True,
                    )
                    print(f"🔐 New default policy version published")
                except Exception as vers_error:
                    # Don't fail provisioning if the version
                    # update can't go through — operator can
                    # heal the policy out of band.
                    print(f"🔐 Failed to publish new policy version: {vers_error}")
        except Exception as policy_error:
            print(f"🔐 Error creating shared IoT Policy: {str(policy_error)}")
            raise policy_error

        # Attach certificate to IoT Thing with EXCLUSIVE_THING association so
        # that both the FWE client ({vin}) and the simulator client ({vin}-sim)
        # resolve thing policy variables from the certificate, not the client ID
        # (spec § Design 2 and Decision).
        try:
            iot_client.attach_thing_principal(
                thingName=thing_name,
                principal=cert_response['certificateArn'],
                thingPrincipalType="EXCLUSIVE_THING",
            )
            print(f"🔗 Attached certificate to IoT Thing: {thing_name}")
        except Exception as attach_error:
            print(f"🔗 Error attaching certificate to thing: {str(attach_error)}")
            raise attach_error

        # Attach policy to certificate
        try:
            iot_client.attach_principal_policy(
                policyName=shared_policy_name,
                principal=cert_response['certificateArn']
            )
            print(f"🔐 Attached shared policy to certificate: {shared_policy_name}")
        except Exception as policy_attach_error:
            print(f"🔐 Error attaching policy to certificate: {str(policy_attach_error)}")
            raise policy_attach_error

        # CMS stores this certificate's key (above), so a simulator may use it:
        # ensure CMS-Vehicle-IoT-Policy-Sim (the {vin}-sim / {vin}-sim-<run>
        # client IDs) and attach it. Same as post_mint_provision(sim_clients=True)
        # step 6 (issue 2026-12-17-device-policy-sim-client-ids-any-cert).
        # Unlike the scoped publish above, a failure here fails the mint: without
        # the sim policy the stored key cannot serve the simulator, so a half-
        # provisioned certificate must not be reported as done.
        from iot_device_policy import SIM_POLICY_NAME, ensure_policy_current, render_sim_policy
        ensure_policy_current(iot_client, SIM_POLICY_NAME, render_sim_policy(stage))
        iot_client.attach_principal_policy(
            policyName=SIM_POLICY_NAME,
            principal=cert_response['certificateArn'],
        )
        print(f"🔐 Attached sim policy to certificate: {SIM_POLICY_NAME}")

        # Build the DynamoDB row with metadata only — no key material.
        certificate_item = {
                'vin': vehicle_item['vin'],
                'vehicleId': vehicle_item['vehicleId'],
                'certificateId': cert_response['certificateId'],
                'certificateArn': cert_response['certificateArn'],
                'publicKey': cert_response['keyPair']['PublicKey'],
                'thingName': vehicle_item['vin'],
                'policyName': shared_policy_name,
                'status': 'ACTIVE',
                'createdAt': datetime.utcnow().isoformat(),
                'updatedAt': datetime.utcnow().isoformat(),
                **row_fields(secret_arn, cert_response['certificateId']),
        }
        # Safety assertion: fail loudly if a plaintext field crept in.
        for _plain_field in PLAINTEXT_ROW_FIELDS:
                if _plain_field in certificate_item:
                        raise AssertionError(
                                f"BUG: plaintext field {_plain_field!r} in certificate row — "
                                "spec 2026-10-03-cms-iot-key-delivery § D3 violation"
                        )

        print(f"🔐 Saving certificate to DynamoDB table: {cert_table_name}")
        certificates_table = dynamodb.Table(cert_table_name)
        certificates_table.put_item(Item=certificate_item)
        print(f"🔐 Certificate saved successfully for VIN: {vehicle_item['vin']}")

        # Add certificate info to vehicle response
        vehicle_item['hasCertificate'] = True
        vehicle_item['certificateId'] = cert_response['certificateId']

    except Exception as cert_error:
        print(f"🔐 ERROR creating certificate: {str(cert_error)}")
        print(f"🔐 Certificate error type: {type(cert_error)}")
        import traceback
        print(f"🔐 Certificate error traceback: {traceback.format_exc()}")
        # Don't fail the vehicle creation if certificate fails, but log the error
        vehicle_item['hasCertificate'] = False
        vehicle_item['certificateError'] = str(cert_error)


# ── Redis Helper ──────────────────────────────────────────────────────────────
# Raw socket RESP client — no dependencies needed in Lambda
class _RedisClient:
    """Minimal Redis client using raw sockets. Supports HGETALL, XRANGE, GEOSEARCH."""

    def __init__(self, host, port=6379, timeout=2):
        self.host = host
        self.port = port
        self.timeout = timeout

    def _send(self, *args):
        import socket
        s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        s.settimeout(self.timeout)
        try:
            s.connect((self.host, self.port))
            cmd = f"*{len(args)}\r\n"
            for a in args:
                a = str(a)
                cmd += f"${len(a)}\r\n{a}\r\n"
            s.sendall(cmd.encode())
            buf = b""
            while True:
                try:
                    chunk = s.recv(16384)
                    if not chunk: break
                    buf += chunk
                    # Heuristic: complete when we have enough \r\n for the response
                    # Check if response is complete
                    if b"\r\n" in buf:
                        first = buf.split(b"\r\n")[0]
                        if first.startswith(b"*"):
                            n = int(first[1:])
                            if n <= 0: break  # Empty array *0\r\n
                            if buf.count(b"\r\n") >= 1 + n * 2: break
                        elif first.startswith(b"$") or first.startswith(b"+") or first.startswith(b"-") or first.startswith(b":"):
                            if buf.count(b"\r\n") >= 2: break  # Simple response
                except socket.timeout:
                    break
            s.close()
            return buf
        except Exception:
            try: s.close()
            except: pass
            return b""

    def _parse_resp(self, buf):
        """Parse RESP response into Python objects."""
        if not buf: return None
        parts = buf.split(b"\r\n")
        if not parts: return None
        first = parts[0]
        if first.startswith(b"+"):
            return first[1:].decode()
        if first.startswith(b"-"):
            return None
        if first.startswith(b":"):
            return int(first[1:])
        if first.startswith(b"$"):
            n = int(first[1:])
            if n < 0: return None
            return parts[1].decode('utf-8', errors='ignore') if len(parts) > 1 else None
        if first.startswith(b"*"):
            n = int(first[1:])
            if n <= 0: return []
            values = []
            i = 1
            while i < len(parts) - 1 and len(values) < n:
                if parts[i].startswith(b"$"):
                    i += 1
                    values.append(parts[i].decode('utf-8', errors='ignore') if i < len(parts) else "")
                    i += 1
                else:
                    i += 1
            return values
        return None

    def hgetall(self, key):
        buf = self._send("HGETALL", key)
        vals = self._parse_resp(buf)
        if not vals or not isinstance(vals, list): return {}
        return {vals[i]: vals[i+1] for i in range(0, len(vals)-1, 2)}

    def xrange(self, key, start="-", end="+", count=100):
        buf = self._send("XRANGE", key, start, end, "COUNT", str(count))
        # Stream entries are nested arrays — simplified parse
        vals = self._parse_resp(buf)
        if not vals or not isinstance(vals, list): return []
        # Flatten: entries come as [id, [field, val, field, val, ...], id, ...]
        entries = []
        i = 0
        while i < len(vals):
            entry_id = vals[i]
            i += 1
            fields = {}
            # Collect field-value pairs until next entry ID (contains '-')
            while i < len(vals):
                if i + 1 < len(vals) and '-' not in vals[i]:
                    fields[vals[i]] = vals[i+1]
                    i += 2
                else:
                    break
            entries.append({"id": entry_id, "signals": fields})
        return entries

    def geosearch(self, key, lon, lat, radius_km):
        # Parsed with redis_pipeline's RESP reader: the reply nests an array per
        # member ([member, [lng, lat]]), which _parse_resp flattens wrongly — one
        # live vehicle came back at (0, 0), and with three only the first survived
        # (issues/2026-10-07-fleet-map-locations-route-times-out). Raises
        # RedisPipelineError on a failed read; the caller skips the geo source.
        reply = redis_pipeline.pipeline(
            self.host, self.port,
            [("GEOSEARCH", key, "FROMLONLAT", str(lon), str(lat),
              "BYRADIUS", str(radius_km), "km", "WITHCOORD", "ASC", "COUNT", "500")],
            timeout=self.timeout)[0]
        if not isinstance(reply, list):
            raise redis_pipeline.RedisPipelineError(f"GEOSEARCH returned {type(reply).__name__}")
        results = []
        for entry in reply:
            try:
                vid, (lng_s, lat_s) = entry
                results.append({"vehicleId": vid, "lng": float(lng_s), "lat": float(lat_s)})
            except (ValueError, TypeError):
                continue
        return results


_redis_available = None  # None = untested, True/False = cached result
_redis_check_time = 0

def _is_recently_connected(meta, max_age_sec=300):
    """Check if a vehicle's Redis meta shows connection within max_age_sec."""
    lc = meta.get('lastConnectedAt') or meta.get('lastSeenAt') or '0'
    try:
        ts = int(lc) if lc.isdigit() else int(float(lc))
        if ts > 1000000000000:
            ts = ts / 1000
        return ts > 0 and (time.time() - ts) < max_age_sec
    except Exception:
        return False

def _get_redis():
    """Get Redis client if endpoint is configured and reachable. Caches availability for 60s."""
    global _redis_available, _redis_check_time
    ep = os.environ.get('REDIS_ENDPOINT', '')
    if not ep:
        return None
    # Cache availability check for 60s to avoid repeated timeout on unreachable Redis
    now = time.time()
    if _redis_available is False and (now - _redis_check_time) < 300:
        return None
    if _redis_available is None or (now - _redis_check_time) >= 300:
        import socket
        try:
            print(f"🔍 Redis PING check: {ep}:6379")
            s = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
            s.settimeout(1.5)
            s.connect((ep, 6379))
            s.sendall(b"*1\r\n$4\r\nPING\r\n")
            resp = s.recv(32)
            s.close()
            _redis_available = resp.startswith(b"+PONG")
            _redis_check_time = now
            print(f"🔍 Redis PING result: {resp} → available={_redis_available}")
            if not _redis_available:
                print(f"⚠️ Redis PING failed: {resp}")
        except Exception as e:
            _redis_available = False
            _redis_check_time = now
            print(f"⚠️ Redis unreachable ({ep}:6379): {type(e).__name__}: {e}")
            return None
    if not _redis_available:
        return None
    return _RedisClient(ep)


# Cached signal catalog (loaded once per Lambda cold start)
_signal_catalog = None

def _get_signal_catalog(redis_client):
    """Load signal catalog reverse map from Redis. Returns {signal_id: {name, vss, unit, type}}."""
    global _signal_catalog
    if _signal_catalog is not None:
        return _signal_catalog
    if redis_client is None:
        return {}
    raw = redis_client.hgetall("signal_catalog:reverse")
    catalog = {}
    for sig_id, meta in raw.items():
        parts = meta.split("|")
        catalog[sig_id] = {
            "name": parts[0] if len(parts) > 0 else sig_id,
            "vssPath": parts[1] if len(parts) > 1 else "",
            "unit": parts[2] if len(parts) > 2 else "",
            "dataType": parts[3] if len(parts) > 3 else "string",
        }
    _signal_catalog = catalog
    return catalog


def _page_connection_status(row_connection_status, merged_vehicle, live_state):
    """The vehicle page's connection status: one rule for GET /api/v1/vehicles/{id} and its /health.

    ``merged_vehicle`` is the vehicles row with ``_build_live_vehicle_state``'s overlay applied;
    ``row_connection_status`` is the row's own ``connectionStatus`` from BEFORE the overlay, as
    stored (normalised here, so every caller compares the same way). The Redis message time (``metaLastSeenAt``) counts as freshness only while the row
    says connected (issues/2026-10-30-charging-live-state/). The Vehicle Health card shows this
    status in its Connection tile and the health route's "Vehicle disconnected" deduction beside
    it, so both routes call this (issues/2026-11-04-health-score-stale-disconnected/).
    """
    return resolve_connection_status(
        merged_vehicle,
        message_ts=(
            (live_state or {}).get('metaLastSeenAt')
            if str(row_connection_status or '').strip().lower() == 'connected' else None
        ),
    )


def _build_live_vehicle_state(vehicle_id, redis_client, vin=None):
    """Build live vehicle state from Redis, merged with LKS current values (D9).

    When *vin* is provided and LKS_VEHICLE_STATE_TABLE_NAME is set, queries
    the LKS SIGNAL# items and merges them with the Redis campaign values: the
    newer value (by car time for LKS, by arrival time for Redis) wins per
    signal.  LKS values carry ``source: "last-known-state"`` and
    ``vehicleTimeMs``; Redis values carry ``source: "campaign"``.

    Returns {} when Redis has no meta for the vehicle (spec D9: "no Redis
    meta → still {}") — LKS values then appear only in the LKS route section.
    """
    if redis_client is None:
        print(f"🔍 LKS: no redis client for {vehicle_id}")
        return {}

    signals = redis_client.hgetall(f"vehicle:{vehicle_id}:signals")
    timestamps = redis_client.hgetall(f"vehicle:{vehicle_id}:timestamps")
    meta = redis_client.hgetall(f"vehicle:{vehicle_id}:meta")
    print(f"🔍 LKS: {vehicle_id} signals={len(signals)}, meta={len(meta)}")
    catalog = _get_signal_catalog(redis_client)

    if not meta:
        return {}  # No live data — vehicle is disconnected

    now_ms = int(time.time() * 1000)
    # Connectedness is decided in exactly one place — see connection_status.py.
    # This previously inlined the rule and parsed the stamp with
    # `int(lc) if lc.isdigit() else int(float(lc))`, which raises on the ISO-8601
    # lastSeenAt the simulator actually writes. A bare `except: pass` swallowed
    # it, the timestamp defaulted to 0, and every such vehicle was demoted to
    # disconnected regardless of freshness — a healthy, actuating vehicle read as
    # offline. See issues/2026-08-19-cms-presence-lastseenat-stale-and-no-reaper/.
    conn_status = resolve_connection_status(meta, now_ms=now_ms)
    result = {
        "connectionStatus": conn_status,
        "lastConnectedAt": meta.get("lastConnectedAt"),
        "lastSyncedAt": meta.get("lastSyncedAt"),
        "enrollmentStatus": "ACTIVE",
        "currentTripId": meta.get("tripId"),
        "currentDriverId": meta.get("driverId"),
        "telemetrySource": meta.get("source", "unknown"),
    }

    # Build signals array with metadata from catalog.
    # VSS 6.1 (3D.4b W4): a value written before VSS_UNITS_SWITCH_MS is old units and is
    # converted to VSS here, before every reader below (derived fields, latestTelemetry).
    # The Redis per-signal time: Flink write time (simulator/OEM path) or the FWE car
    # sample time (FWE path).
    from vehicle_values import to_vss_units as _to_vss, units_switch_ms as _switch_ms
    _vss_switch = _switch_ms()
    live_signals = []
    for sig_id, value in signals.items():
        sig_meta = catalog.get(sig_id, {"name": sig_id, "vssPath": "", "unit": "", "dataType": "string"})
        ts = timestamps.get(sig_id, "0")
        _ts_ms = int(ts) if ts.isdigit() else 0
        live_signals.append({
            "signalId": int(sig_id) if sig_id.isdigit() else 0,
            "name": sig_meta["name"],
            "vssPath": sig_meta["vssPath"],
            "value": _to_vss(sig_id, value, _ts_ms, _vss_switch),
            "unit": sig_meta["unit"],
            "dataType": sig_meta["dataType"],
            "timestamp": _ts_ms,
            "ageMs": now_ms - _ts_ms,
        })

    result["liveSignals"] = live_signals
    result["lastUpdated"] = meta.get("lastConnectedAt", meta.get("lastSeenAt", "0"))
    result["metaLastSeenAt"] = meta.get("lastSeenAt")  # S1: renamed from lastSeenAt to avoid overlay

    # ── D9 merge: LKS SIGNAL# items ───────────────────────────────────────
    # Runs BEFORE sig_by_name and the derived fields (speed, odometer, etc.)
    # so that a winning LKS value is reflected in every reader of the vehicle
    # detail route (D9: "the vehicle page, the health card and every reader of
    # the vehicle detail route get the merged values").
    #
    # Redis `timestamp` = arrival time; LKS `carTimeMs` = car time.
    # LKS wins when lks_car_time > redis_arrival_time (strictly later car
    # measurement).  On a Redis win we keep the existing Redis entry unchanged.
    # On an LKS win we update only the mutable fields (value, timestamp, ageMs,
    # source, vehicleTimeMs) and preserve the catalog-derived identity fields
    # (name, vssPath, unit, dataType) so name-keyed readers keep working.
    # LKS-only extras are looked up in the catalog by signal ID; FQN is the
    # fallback when the catalog has no entry.
    if vin:
        _lks_table_name = os.environ.get('LKS_VEHICLE_STATE_TABLE_NAME')
        if _lks_table_name:
            try:
                from decimal import Decimal as _D
                _lks_tbl = dynamodb.Table(_lks_table_name)
                _lks_sigs = last_known_state.query_lks_signal_items(vin, _lks_tbl)
                # Tag all existing Redis signals as "campaign" (whether or not
                # LKS has any signal items — the merge path is active).
                for _sig in result.get("liveSignals") or []:
                    _sig["source"] = "campaign"
                if _lks_sigs:
                    # Build a quick index of Redis signals by int signalId.
                    _redis_by_id: dict[int, dict] = {}
                    for _sig in result.get("liveSignals") or []:
                        _sid = _sig.get("signalId")
                        if isinstance(_sid, int) and _sid > 0:
                            _redis_by_id[_sid] = _sig
                    # Merge LKS signals.
                    _merged_extra: list[dict] = []
                    for _sid, _lks_item in _lks_sigs.items():
                        _lks_car_ms = _lks_item.get("carTimeMs")
                        if isinstance(_lks_car_ms, _D):
                            _lks_car_ms = int(_lks_car_ms)
                        _lks_car_ms = int(_lks_car_ms) if _lks_car_ms is not None else 0
                        _lks_val = _lks_item.get("value")
                        if isinstance(_lks_val, _D):
                            _lks_val = int(_lks_val) if _lks_val % 1 == 0 else float(_lks_val)
                        # W1: convert to Redis string form so derived-field readers see one type.
                        # bool → "true"/"false"; number → str(n); None stays None.
                        # bool must be checked before (int, float) because bool is a subclass of int.
                        if isinstance(_lks_val, bool):
                            _lks_val = "true" if _lks_val else "false"
                        elif isinstance(_lks_val, (int, float)):
                            _lks_val = str(_lks_val)
                        _lks_rcv = _lks_item.get("receivedAt")
                        if isinstance(_lks_rcv, _D):
                            _lks_rcv = int(_lks_rcv)
                        _lks_rcv_ms = _lks_rcv or 0
                        # VSS 6.1 (3D.4b W4, review g3d4b cycle 2 W1): LKS items are judged by
                        # the units marker, not by time. The release's ingest converts by the
                        # upload's decoder snapshot and marks every item it stores (vssUnits =
                        # "6.1"); the LKS stack deploys before VSS_UNITS_SWITCH_MS is recorded,
                        # so receivedAt can't tell. Marked: VSS, untouched. Unmarked, with a
                        # switch time set (or unparseable): old units, converted (no write time
                        # passed, so _is_old_units answers old). No switch time: untouched.
                        if not last_known_state.lks_item_is_vss(_lks_item):
                            _lks_val = _to_vss(_sid, _lks_val, None, _vss_switch)
                        if _sid in _redis_by_id:
                            _redis_ts = _redis_by_id[_sid].get("timestamp", 0) or 0
                            if _lks_car_ms > _redis_ts:
                                # LKS is newer — update only the mutable fields;
                                # keep catalog-derived name/vssPath/unit/dataType.
                                _redis_entry = _redis_by_id[_sid]
                                _redis_entry["value"] = _lks_val
                                _redis_entry["source"] = "last-known-state"
                                _redis_entry["vehicleTimeMs"] = _lks_car_ms
                                _redis_entry["timestamp"] = _lks_rcv_ms
                                _redis_entry["ageMs"] = now_ms - _lks_rcv_ms
                            # else: Redis wins; entry already has source="campaign"
                        else:
                            # LKS-only extra: use catalog identity; FQN fallback.
                            _cat_entry = catalog.get(str(_sid), {})
                            _extra_name = (
                                _cat_entry.get("name")
                                or _lks_item.get("name")
                                or str(_sid)
                            )
                            _merged_extra.append({
                                "signalId": _sid,
                                "name": _extra_name,
                                "vssPath": _cat_entry.get("vssPath", ""),
                                "value": _lks_val,
                                "unit": _cat_entry.get("unit", ""),
                                "dataType": _cat_entry.get("dataType", "string"),
                                "source": "last-known-state",
                                "vehicleTimeMs": _lks_car_ms,
                                "timestamp": _lks_rcv_ms,
                                "ageMs": now_ms - _lks_rcv_ms,
                            })
                    if _merged_extra:
                        result.setdefault("liveSignals", []).extend(_merged_extra)
            except Exception as _lks_err:
                print(f"⚠ LKS signal merge error for {vehicle_id}/{vin}: {_lks_err}")

    # Extract well-known fields for backward compat with UI.
    # Runs after the D9 merge so that a winning LKS value is used here too.
    sig_by_name = {s["name"]: s["value"] for s in result.get("liveSignals", [])}
    _sig_map = {s["name"]: s for s in result.get("liveSignals", [])}
    if sig_by_name.get("lat") and sig_by_name.get("lng"):
        try:
            # Location suggestion: when LKS wins lat/lng, use the winning signal's
            # vehicleTimeMs (car GPS time) rather than meta.lastConnectedAt, which
            # would be older than the LKS measurement it labels.
            _lat_sig = _sig_map.get("lat", {})
            if _lat_sig.get("source") == "last-known-state":
                _loc_ts = _lat_sig.get("vehicleTimeMs") or _lat_sig.get("timestamp") or 0
            else:
                _loc_ts = int(meta.get("lastConnectedAt", meta.get("lastSeenAt", 0)))
            result["currentLocation"] = {
                "latitude": float(sig_by_name["lat"]),
                "longitude": float(sig_by_name["lng"]),
                "lastUpdated": int(_loc_ts),
            }
        except ValueError:
            pass
    for field in ["speed", "fuelLevel", "engineTemp", "batteryVoltage", "engineRPM", "odometer", "heading"]:
        if sig_by_name.get(field):
            try: result[field] = float(sig_by_name[field])
            except ValueError: pass
    # Aliases for signal catalog names that differ from UI field names
    aliases = {
        "fuelLevel": ["fuelLevel", "fuel_level", "currentFuelLevel"],
        "odometer": ["odometer", "odo"],
        "batteryVoltage": ["batteryVoltage", "battery_voltage"],
    }
    for ui_field, candidates in aliases.items():
        if ui_field not in result or result.get(ui_field) is None:
            for candidate in candidates:
                if sig_by_name.get(candidate):
                    try:
                        result[ui_field] = float(sig_by_name[candidate])
                        break
                    except ValueError: pass
    # VSS 6.1 (3D.4 U6, D11): the fields above pass the live sample through, except
    # odometer. `speed` (66 Vehicle.Speed) is km/h after the switch; no CMS UI
    # reads this field (AVX reads Redis itself). `odometer` (243
    # Vehicle.TraveledDistance) arrives in metres but stays miles in this response by
    # contract (vehicle_values.py), so it is converted here, the one place it is copied.
    if result.get("odometer") is not None:
        from vehicle_values import live_odometer_miles as _odo_mi
        result["odometer"] = _odo_mi(result["odometer"])

    # Keep lastSeenAt as epoch ms — UI handles formatting
    if sig_by_name.get("ignitionOn"):
        result["ignitionOn"] = sig_by_name["ignitionOn"] == "true"

    return result


def _create_service_for_dtc(action_id, vehicle_id, vin, dtc_id, dtc_code,
                             system, severity, resolver, resolved_at_iso,
                             dtc_human_desc=None, notes=None):
    """Write a service-history row for a DTC. Does NOT clear the DTC.

    Returns dict with ``serviceId`` (str) on success, or raises on failure
    (caller decides whether to swallow).
    """
    stage = os.environ.get('DEPLOYMENT_STAGE', 'prod')

    severity_to_priority = {
        'CRITICAL': 'P0',
        'HIGH':     'P1',
        'MEDIUM':   'P2',
        'LOW':      'P3',
    }
    triage_priority = severity_to_priority.get((severity or '').upper(), 'P2')

    human_description = (
        f"DTC {dtc_code}: {dtc_human_desc}"
        if dtc_human_desc
        else f"Service for DTC {dtc_code} ({system} subsystem)"
    )

    service_id = f"SVC-{dtc_id[:8]}-{int(time.time())}"
    approval_note = (
        f"{human_description}. Approved by {resolver} via Fleet "
        f"Command Center pending-action {action_id}."
        if action_id
        else f"{human_description}. Scheduled by {resolver} via Fleet Command Center."
    )
    service_record = {
        'vehicleId': vehicle_id,
        'serviceDate': resolved_at_iso.split('T')[0],
        'serviceType': 'DIAGNOSTIC_REPAIR',
        'serviceId': service_id,
        'status': 'scheduled',
        'description': human_description,
        'provider': 'Fleet Command Center',
        'providerType': 'Operator Approved',
        'triagePriority': triage_priority,
        'requestNumber': f'DTC-{dtc_code}-{int(time.time())}',
        'reportedSymptom': dtc_human_desc or f'{system} subsystem issue',
        'notes': notes or approval_note,
        'category': 'DTC_TRIGGERED',
        'source': 'fleet-command-center',
        'dealerId': 'auto-scheduled',
        'technician': resolver,
        'serviceDetails': {
            'trigger': 'dtc-approved',
            'dtcCode': dtc_code,
            'dtcId': dtc_id,
            'system': system,
            'severity': severity,
            'description': human_description,
        },
        'triggerActionId': action_id,
        'triggerDtcId': dtc_id,
        'triggerDtcCode': dtc_code,
        'createdAt': resolved_at_iso,
        'updatedAt': resolved_at_iso,
    }
    service_history_table = dynamodb.Table(
        os.environ.get('SERVICE_HISTORY_TABLE_NAME', f'cms-{stage}-storage-service-history')
    )
    service_history_table.put_item(Item=service_record)
    return {'serviceId': service_id}


def _approve_dtc_action_followups(action_id, vehicle_id, vin, dtc_id, dtc_code,
                                  system, resolver, resolved_at_iso,
                                  severity='HIGH'):
    """Close the loop when a DTC-critical pending action is approved.

    Does two follow-up writes:

      1. **Schedule service**: creates a row in ``cms-<stage>-storage-
         service-history`` tagging the vehicle for inspection of the DTC's
         subsystem. Row is linked back to the original action via
         ``triggerActionId`` and to the DTC via ``triggerDtcId``.
      2. **Clear the DTC**: updates the matching row in ``cms-<stage>-
         storage-dtc-history`` to ``status=CLEARED``, sets ``clearedDate``
         and ``relatedServiceId``. Also REMOVEs ``activeCode`` so the row
         drops out of the sparse GSI.

    Both writes are best-effort — a failure on either one is logged but
    doesn't fail the approve. Caller returns whatever dict this produces
    so the UI can show a confirmation toast.

    Returns a dict with keys ``serviceScheduled`` (bool) and ``dtcCleared``
    (bool) + IDs of any created rows.
    """
    stage = os.environ.get('DEPLOYMENT_STAGE', 'prod')
    out = {'serviceScheduled': False, 'dtcCleared': False}

    # ── Look up the DTC's human-readable description ────────────────────
    dtc_human_desc = None
    try:
        dtc_table = dynamodb.Table(f'cms-{stage}-storage-dtc-history')
        # Paginated, and deliberately WITHOUT Limit.
        #
        # This previously passed Limit=50 alongside the dtcId FilterExpression.
        # DynamoDB applies Limit BEFORE the filter, so the query read at most 50
        # rows for the vehicle and filtered those — if the target dtcId was not in
        # that page the description came back None and the UI rendered a DTC with
        # no human-readable text. `dtcId` is an opaque per-row id, not the DTC code
        # (`code`), and it is neither a key nor a GSI key on this table
        # (vehicleId HASH + timestamp RANGE; GSI on activeCode), so it cannot be
        # promoted into the KeyConditionExpression — pagination is the fix.
        #
        # Latent rather than live when fixed on 2026-08-20: the busiest vehicle had
        # 32 DTC rows against the 50-row window, so nothing was missing yet. DTC
        # history only accumulates, so it would have started failing silently.
        #
        # ScanIndexForward=False walks newest-first: the DTC being approved is
        # almost always recent, so the match is normally found on the first page.
        # Found by deployment/scripts/test_source_trap_lint.py (trap B); third
        # relative of the instances fixed on 2026-08-19.
        dtc_query = {
            'KeyConditionExpression': 'vehicleId = :v',
            'FilterExpression': 'dtcId = :d',
            'ExpressionAttributeValues': {':v': vehicle_id, ':d': dtc_id},
            'ScanIndexForward': False,
        }
        dtc_item = None
        while True:
            dtc_resp = dtc_table.query(**dtc_query)
            items = dtc_resp.get('Items') or []
            if items:
                dtc_item = items[0]
                break
            lek = dtc_resp.get('LastEvaluatedKey')
            if not lek:
                break
            dtc_query['ExclusiveStartKey'] = lek

        if dtc_item:
            dtc_human_desc = dtc_item.get('description')
    except Exception as e:
        print(f"_approve_dtc_action_followups: DTC description lookup failed: {e}")

    # ── Write service-history row via shared helper ─────────────────────
    try:
        result = _create_service_for_dtc(
            action_id=action_id,
            vehicle_id=vehicle_id,
            vin=vin,
            dtc_id=dtc_id,
            dtc_code=dtc_code,
            system=system,
            severity=severity,
            resolver=resolver,
            resolved_at_iso=resolved_at_iso,
            dtc_human_desc=dtc_human_desc,
        )
        out['serviceScheduled'] = True
        out['serviceId'] = result['serviceId']
    except Exception as e:
        print(f"_approve_dtc_action_followups: service-history write failed: {e}")

    # ── Clear the DTC ───────────────────────────────────────────────────
    try:
        dtc_table = dynamodb.Table(
            os.environ.get('DTC_HISTORY_TABLE_NAME', f'cms-{stage}-storage-dtc-history')
        )
        items = []
        kwargs = {
            'KeyConditionExpression': 'vehicleId = :v',
            'FilterExpression': 'dtcId = :d',
            'ExpressionAttributeValues': {':v': vehicle_id, ':d': dtc_id},
            'ScanIndexForward': False,
            'Limit': 500,
        }
        resp = dtc_table.query(**kwargs)
        items.extend(resp.get('Items', []))
        for _ in range(5):
            if items or 'LastEvaluatedKey' not in resp:
                break
            kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']
            resp = dtc_table.query(**kwargs)
            items.extend(resp.get('Items', []))
        items = resp.get('Items') or []
        if items:
            latest = max(items, key=lambda x: int(x.get('timestamp', 0)))
            dtc_table.update_item(
                Key={
                    'vehicleId': latest['vehicleId'],
                    'timestamp': latest['timestamp'],
                },
                UpdateExpression='SET #s = :s, clearedDate = :c, relatedServiceId = :r REMOVE activeCode',
                ExpressionAttributeNames={'#s': 'status'},
                ExpressionAttributeValues={
                    ':s': 'CLEARED',
                    ':c': resolved_at_iso,
                    ':r': out.get('serviceId', ''),
                },
            )
            out['dtcCleared'] = True
        else:
            print(f"_approve_dtc_action_followups: dtc_id={dtc_id} not found in "
                  f"dtc-history for vehicle={vehicle_id}; skipping clear")
    except Exception as e:
        print(f"_approve_dtc_action_followups: dtc-history update failed: {e}")

    return out


# ──────────────────────────────────────────────────────────────────────────
# Driver-self principal classification + guard
#
# The iOS MeridianMotorsCompanion app reuses CMS capabilities (self-assigning a vehicle) by
# calling this API with its Cognito id-token. In staging the iOS app and the CMS
# Fleet UI share ONE consolidated Cognito pool, so the pool id cannot distinguish
# a driver from an operator — and the CMS API authorizer fronts a root {proxy+}
# ANY route + /api/v1/{proxy+}, so every /api/v1/* route is reachable by any
# trusted token. Driver tokens also carry no `cognito:groups`, which the handler's
# `is_admin = ... or not user_groups` default DID treat as platform-admin until
# 2026-08-05, when that fail-open was removed along with the parallel
# `not user_fleet_ids` one — see
# issues/2026-08-05-main-api-fail-open-authz-defaults/. Driver tokens are now
# unprivileged by default, so this guard is no longer the only thing standing
# between a driver token and admin. It remains necessary regardless: unprivileged
# is not the same as self-scoped, and only the allowlist below constrains a driver
# to their OWN record.
#
# This guard neutralizes that: it identifies driver-self tokens by CLAIMS
# (custom:driverId present + no operator group), gated by DRIVER_SELF_GUARD_ENABLED,
# and constrains them to an explicit, reviewable self-service allowlist — denying
# everything else. Adding a future driver-self capability is one allowlist entry.
# ──────────────────────────────────────────────────────────────────────────

# Body keys a driver is permitted to set on their own driver record. A driver
# may claim/assign a vehicle to themselves; they may NOT change status, fleetId,
# licenseClass, email, or any other field via this path.
_DRIVER_SELF_ALLOWED_PUT_KEYS = {'assignedVehicleId'}


# Cognito groups that denote a CMS operator (never a driver-self principal).
_OPERATOR_GROUPS = {'platform-admin', 'fleet-operator', 'fleet-viewer'}


def _driver_self_enabled():
    """Whether the driver-self guard is active. Off by default so the change is
    inert until a deployment explicitly opts in (DRIVER_SELF_GUARD_ENABLED)."""
    return os.environ.get('DRIVER_SELF_GUARD_ENABLED', '').strip().lower() in ('1', 'true', 'yes', 'on')


# 2026-09-02: `_sso_gated_admin_enabled()` deleted. It promoted a groupless
# caller to platform-admin when the pre-env-collapse edge gate was active — a
# valid design when the gate provided the identity boundary. Post-env-collapse
# the edge gate is gone, so the premise is false and the branch became a latent
# trap. See issues/2026-09-02-cms-sso-gated-admin-branch-removed/.


def _classify_driver_self(claims):
    """Return (is_driver_self, driver_self_id).

    Claim-based classification (NOT pool-id based): a caller is a "driver-self"
    principal when the guard is enabled, the token carries a `custom:driverId`,
    and the token is NOT a member of any operator group. This works whether
    drivers and operators share ONE consolidated Cognito pool (distinguished by
    group/claim) or live in separate pools.

    Safety properties:
      - `custom:driverId` is immutable in the pool (Mutable:false), so a driver
        cannot spoof another driver's id to defeat the self-scope.
      - operator group membership is Cognito-managed (not user-settable), so a
        driver cannot escape the guard by claiming a group.
      - operators are never classified as driver-self (they hold a group, and/or
        carry no `custom:driverId`), so they keep full admin.
      - a no-group token WITHOUT a `custom:driverId` (e.g. a demo/service account
        relying on the legacy no-groups admin default) is unaffected.
    """
    if not _driver_self_enabled():
        return False, ''
    driver_id = (claims.get('custom:driverId') or '').strip()
    if not driver_id:
        return False, ''
    groups = [g.strip() for g in (claims.get('cognito:groups') or '').split(',') if g.strip()]
    if any(g in _OPERATOR_GROUPS for g in groups):
        return False, ''
    return True, driver_id


def _driver_self_forbidden(msg):
    """403 body (headers attached by the caller)."""
    return {'statusCode': 403, 'body': json.dumps({'error': msg})}


def _driver_self_guard(path, method, raw_body, driver_self_id):
    """Deny-by-default allowlist for driver-self callers.

    Allowed:
      - GET /api/v1/vehicles                         (claim picker; fleet-scoped by caller)
      - PUT /api/v1/drivers/{driver_self_id}         body keys ⊆ _DRIVER_SELF_ALLOWED_PUT_KEYS
    Everything else → 403. Returns a 403 dict (no headers) or None if allowed.
    """
    p = (path or '').rstrip('/')

    if method == 'GET' and p == '/api/v1/vehicles':
        return None

    if method == 'PUT' and driver_self_id and p == f'/api/v1/drivers/{driver_self_id}':
        try:
            body = json.loads(raw_body) if raw_body else {}
        except (TypeError, ValueError):
            return _driver_self_forbidden('Malformed request body')
        if not isinstance(body, dict):
            return _driver_self_forbidden('Invalid request body')
        extra = set(body.keys()) - _DRIVER_SELF_ALLOWED_PUT_KEYS
        if extra:
            return _driver_self_forbidden(
                'Drivers may only set '
                f'{sorted(_DRIVER_SELF_ALLOWED_PUT_KEYS)} on their own record; '
                f'rejected keys: {sorted(extra)}'
            )
        return None

    # PUT to another driver's record, or any other route/method.
    return _driver_self_forbidden(
        'Driver tokens are limited to self-service vehicle assignment'
    )


def _lookup_driver_fleet(driver_id):
    """Return the driver's fleetId (or None). Used to force fleet-scoping of the
    vehicle list for a driver-self caller, whose token carries no custom:fleetIds."""
    if not driver_id:
        return None
    table_name = os.environ.get('DRIVERS_TABLE_NAME', '')
    if not table_name:
        return None
    try:
        item = dynamodb.Table(table_name).get_item(Key={'driverId': driver_id}).get('Item') or {}
        return (item.get('fleetId') or '').strip() or None
    except Exception as e:  # noqa: BLE001
        print(f"_lookup_driver_fleet failed for {driver_id}: {e}")
        return None


# ── Connected Services subscription feed — module-level seams ────────────────
#
# Spec `.kiro/specs/2026-09-10-cms-connected-services-consumer/` T2.3.
#
# These live at module level, not inside handler(), for two reasons: the token
# provider and its Secrets Manager read are cached across invocations in the
# execution environment (a per-request Cognito sign-in would add ~200ms to every
# call), and module-level functions are the seam the route tests replace. The
# route dispatch itself is inside handler() with the other routes.

_CS_FEED_ROUTE = '/api/v1/connected-services/subscription-feed'

#: Cached across invocations, per the TokenProvider's own caching contract.
_cs_token_provider_singleton = None
_cs_subscriber_secret_cache = None


def _cs_redact_vin(vin):
    """Return a log-safe suffix of the VIN (last 6 chars, prefixed with ***).

    Deliberately byte-identical in behaviour to `handler()`'s local
    `_redact_vin` — including the `***` prefix and the `len(vin) < 6` boundary —
    so the single grep for `***` that finds every redaction site still finds
    this one. It is a separate function only because that one is a closure
    defined inside `handler()` (index.py:7712), in a region owned by another
    active spec, and therefore unreachable from module scope.
    """
    if not vin or len(vin) < 6:  # noqa: PLR2004
        return '***'
    return f'***{vin[-6:]}'


def _cs_subscriber_credentials():
    """Read CMS's subscriber credential from Secrets Manager, cached.

    The secret's NAME comes from `CS_SUBSCRIBER_SECRET_NAME`, which
    `ui_stack.py` builds from the same expression it uses for the IAM resource
    ARN — so the grant and this read cannot drift. The handler cannot derive the
    name itself: it embeds the account id.

    Returns `{}` on any failure rather than raising, so the caller maps it to a
    502 `config_missing` alongside the other configuration faults. The
    exception TYPE is logged, never the exception — a botocore error can echo
    the request, and this request names a secret.
    """
    global _cs_subscriber_secret_cache
    if _cs_subscriber_secret_cache is not None:
        return _cs_subscriber_secret_cache
    secret_name = os.environ.get('CS_SUBSCRIBER_SECRET_NAME', '').strip()
    if not secret_name:
        print('connected-services: CS_SUBSCRIBER_SECRET_NAME is not set')
        return {}
    try:
        client = boto3.client('secretsmanager')
        raw = client.get_secret_value(SecretId=secret_name)['SecretString']
        parsed = json.loads(raw)
    except Exception as e:  # noqa: BLE001
        print(
            f'connected-services: subscriber secret read failed: '
            f'{type(e).__name__}'
        )
        return {}
    if not isinstance(parsed, dict):
        print('connected-services: subscriber secret is not a JSON object')
        return {}
    _cs_subscriber_secret_cache = parsed
    return parsed


def _cs_token_provider():
    """Build (once) the real TokenProvider for CMS's subscriber account.

    Returns None if the credential or the app-client id is unavailable, which
    the route maps to a 502 `config_missing`. `InitiateAuth` needs no IAM
    permission — see `connected_services_proxy.COGNITO_AUTH_FLOW` for why the
    admin flow was rejected — so the only prerequisites are the secret and
    `CLIENT_ID`.
    """
    global _cs_token_provider_singleton
    if _cs_token_provider_singleton is not None:
        return _cs_token_provider_singleton
    secret = _cs_subscriber_credentials()
    username = (secret.get('username') or '').strip()
    client_id = os.environ.get('CLIENT_ID', '').strip()
    if not username or not secret.get('password') or not client_id:
        return None
    # The provider takes a CALLABLE, not the password, so the value is not held
    # in the dataclass repr for the life of the container. Closing over the one
    # key rather than the whole secret dict is security-review SG2's fix,
    # preserved here.
    password = secret['password']
    _cs_token_provider_singleton = (
        connected_services_proxy.CognitoUserPasswordTokenProvider(
            user_pool_client_id=client_id,
            username=username,
            password_provider=lambda: password,
        )
    )
    return _cs_token_provider_singleton


def _cs_http_client():
    """The real producer transport. Replaced wholesale in the route tests."""
    return connected_services_proxy.UrllibHttpClient()


_cs_feed_cache_singleton = None


def _cs_feed_cache(config):
    """Return a `FeedCache` for `config`, or None when no cache is configured.

    None is a supported answer, not a degraded one: `CS_FEED_CACHE_TABLE_NAME` is
    unset wherever `cms-{stage}-connected-services-consumer` has not been
    deployed, and the feed is then served live exactly as T2.3 shipped it.

    Cached on the module (like `_cs_token_provider_singleton`) so a warm Lambda
    reuses one boto3 client. Keyed on the table name so a config change between
    invocations cannot silently keep pointing at the old table — that costs one
    string comparison and removes a class of "why is it still reading the old
    table" that is very expensive to diagnose from logs.
    """
    global _cs_feed_cache_singleton
    if not config.cache_enabled:
        return None
    if (
        _cs_feed_cache_singleton is not None
        and getattr(_cs_feed_cache_singleton, '_table_name', None)
        == config.feed_cache_table
    ):
        return _cs_feed_cache_singleton
    _cs_feed_cache_singleton = connected_services_proxy.DynamoFeedCache(
        config.feed_cache_table
    )
    return _cs_feed_cache_singleton


def _cs_resolve_vin_to_vehicle_id(vin):
    """Return the vehicleId for `vin`, or None if it cannot be resolved.

    NOT `handler()`'s `_resolve_vin_for_vehicle_id`, and the difference is the
    whole point. That function returns `(vehicle_id_value, None)` for an
    unresolvable value — it echoes its input back as the resolved id — which is
    correct for its own caller (a cache read that still wants the caller's rows)
    and fail-open-shaped for an authorization check: "resolved" and
    "unresolvable" become the same return value, so the deny decision collapses
    into whether the VIN string happens to collide with an allowed vehicleId.
    Since `vin == vehicleId` is a live vehicle shape in this repo
    (issues/2026-09-12-vin-equals-vehicleid-resolver-treats-as-unresolvable/),
    that collision is not hypothetical.

    So: None means "unresolvable", and the caller MUST deny on None.

    Two steps, ordered so the `vin == vehicleId` shape resolves correctly:
      1. Query `vin-index` — the authoritative VIN lookup. ui_stack.py grants
         exactly this one index ARN.
      2. GetItem on `vehicleId = vin` — covers the shape where a VIN IS the
         primary key. Only accepted if the row actually exists.

    No scan fallback: storage_stack.py:498 records that a scan fallback "made a
    MISSING index look merely like a slow one for months".
    """
    if not vin:
        return None
    table_name = os.environ.get('VEHICLES_TABLE_NAME', '')
    if not table_name:
        print('connected-services: VEHICLES_TABLE_NAME is not set')
        return None
    table = dynamodb.Table(table_name)
    # Step 1 — vin-index. A literal KeyConditionExpression with
    # ExpressionAttributeValues rather than a boto3 `Key()` object: the same
    # form index.py already uses for the service-history cache read, and it
    # keeps the queried value inspectable rather than wrapped in a condition
    # object.
    try:
        items = table.query(
            IndexName='vin-index',
            KeyConditionExpression='vin = :vin',
            ExpressionAttributeValues={':vin': vin},
            ProjectionExpression='vehicleId',
        ).get('Items') or []
        if items:
            resolved = (items[0].get('vehicleId') or '').strip()
            if resolved:
                return resolved
    except Exception as e:  # noqa: BLE001
        print(
            f'connected-services: vin-index query failed for '
            f'{_cs_redact_vin(vin)}: {type(e).__name__}'
        )
    # Step 2 — the VIN may itself be the vehicleId.
    try:
        hit = table.get_item(Key={'vehicleId': vin}).get('Item')
        if hit:
            return vin
    except Exception as e:  # noqa: BLE001
        print(
            f'connected-services: vehicleId lookup failed for '
            f'{_cs_redact_vin(vin)}: {type(e).__name__}'
        )
    print(
        f'connected-services: VIN {_cs_redact_vin(vin)} did not resolve to a '
        f'vehicle; denying'
    )
    return None


def _cs_filter_feed(payload, allowed_vehicle_ids):
    """Filter a producer records payload to the caller's fleet scope.

    `allowed_vehicle_ids is None` means unscoped access (platform-admin or
    fleet-viewer, per `get_allowed_vehicle_ids()`'s contract) — return the
    payload untouched.

    Three surfaces get filtered, not one:

    * `records` — on `vehicleId`, because that is what CMS authorizes against.
      A record with NO `vehicleId` is dropped: `vehicleId` is deliberately not
      in the proxy's `_RECORD_REQUIRED_KEYS` (so one odd record cannot black out
      the feed), which makes it a value this filter cannot rely on, and a record
      CMS cannot attribute to a vehicle is one it cannot authorize.
    * `vins_in_scope` — the subscription's whole scope list, which is a superset
      of any single operator's fleet. Passing it through while filtering
      `records` would leak precisely the identifiers the filter withholds, and
      would look correct in the UI because the card renders records.
    * `unresolved_vins` — VINs in scope that resolve to no vehicle. With no
      vehicleId there is nothing to authorize against, so a scoped caller sees
      none of them. Unscoped callers still do.
    * `withheld` — per-vehicle counts of records the producer did not serve, or
      CMS could not read (2026-09-30, issues/2026-09-30-cs-feed-rejected-
      onboard-vehicle-in-scope/). Filtered on `vehicleId` exactly like
      `records`, entries without one dropped. A kept entry's VIN counts as
      visible for `vins_in_scope`, so a vehicle whose every record was withheld
      still shows as enrolled to the operator who owns it, and can be unenrolled.

    `count` is recomputed. Passing the producer's through would make the card
    say "2 records" above a list of one — and the proxy's own validator enforces
    `count == len(records)` on the way in, so the same invariant must hold out.
    """
    if allowed_vehicle_ids is None:
        return payload
    if not isinstance(payload, dict):
        return payload
    filtered = dict(payload)
    records = payload.get('records')
    if isinstance(records, list):
        kept = [
            r for r in records
            if isinstance(r, dict)
            and (r.get('vehicleId') or '') in allowed_vehicle_ids
        ]
        filtered['records'] = kept
        filtered['count'] = len(kept)
        visible_vins = {r.get('vin') for r in kept}
    else:
        visible_vins = set()
    if isinstance(payload.get('withheld'), list):
        kept_withheld = [
            w for w in payload['withheld']
            if isinstance(w, dict)
            and (w.get('vehicleId') or '') in allowed_vehicle_ids
        ]
        filtered['withheld'] = kept_withheld
        visible_vins |= {w.get('vin') for w in kept_withheld}
    if isinstance(payload.get('vins_in_scope'), list):
        filtered['vins_in_scope'] = [
            v for v in payload['vins_in_scope'] if v in visible_vins
        ]
    if isinstance(payload.get('unresolved_vins'), list):
        # Always emptied for a scoped caller — see the docstring.
        filtered['unresolved_vins'] = []
    return filtered


def _max_buffer_for_scheme(template: dict) -> int:
    """Return the highest maxSampleCount across all signals in
    ``template['collectionScheme']['signalOptions']``.

    Handles both the stored map shape
    (``{"<signalId>": {"maxSampleCount": Decimal}}``) and the list
    shape (``[{"name": ..., "maxSampleCount": ...}]``).  Any missing,
    ``None``, or non-numeric value is treated as 1.  Returns 1 when
    ``signalOptions`` is absent or empty.
    """
    opts = (template.get('collectionScheme') or {}).get('signalOptions') or []
    if isinstance(opts, dict):
        opts = list(opts.values())
    result = 1
    for o in opts:
        if not isinstance(o, dict):
            continue
        raw = o.get('maxSampleCount')
        try:
            v = int(raw) if raw is not None else 1
        except (TypeError, ValueError):
            v = 1
        if v > result:
            result = v
    return result


def _has_snf_partitions(row: dict) -> bool:
    """Return True when *row* carries store-and-forward dataPartitions.

    True when ``row['collectionScheme']`` is a dict that **contains the key**
    ``dataPartitions``, whatever the value (``None``, ``[]``, a non-empty list,
    a dict, a string — all count).  This matches the validators' rule: Java
    ``containsKey``, Python ``PARTITION_COUNT``.
    A missing or non-dict ``collectionScheme``, or a ``collectionScheme`` dict
    without the ``dataPartitions`` key → False.
    """
    cs = row.get('collectionScheme')
    if not isinstance(cs, dict):
        return False
    return 'dataPartitions' in cs


# Critical-event campaigns (spec 2026-12-10-critical-events-stage-2 D6, S12) are written only by
# deployment/scripts/compile_critical_campaigns.py. Copies of CRITICAL_CAMPAIGN_PREFIX and _CRITICAL_REFUSAL in
# services/data_processing/lambda/campaign_names.py (a separate Lambda bundle, so not importable here);
# test_fleet_campaigns_critical_refusal.py fails if they differ.
_CRITICAL_CAMPAIGN_PREFIX = 'cms-critical-'
_CRITICAL_REFUSAL = (
    f"campaignName must not start with {_CRITICAL_CAMPAIGN_PREFIX}: critical-event campaigns are written "
    "only by the critical-event compiler, after its validators"
)


# The states POST /api/v1/fleet-campaigns/status may set (FleetDetailsPage sends SUSPENDED and RUNNING).
_FLEET_CAMPAIGN_STATUSES = frozenset({'RUNNING', 'SUSPENDED', 'STOPPED'})


def _critical_name_error(*names):
    """The S12 refusal when any of *names* starts with ``cms-critical-`` in any case, else ``None``.

    Fleet-assign, fleet-campaign status and vehicle create with ``campaignTemplateRef`` apply it to the request's
    name, ID or ref and to every campaign row they read, before any write.
    """
    for n in names:
        if isinstance(n, str) and n.lower().startswith(_CRITICAL_CAMPAIGN_PREFIX):
            return _CRITICAL_REFUSAL
    return None


# Groups that read the whole population on GET /api/v1/critical-events/episodes,
# matching services/command_center/scoping.py's maker-read rule (spec § D4).
_CEE_POPULATION_GROUPS = frozenset({'connected-services', 'product-engineer'})


def _is_cs_portal_token(claims) -> bool:
    """True only for an ID token issued to the CS portal's app client (prompt 302; OTA's ``is_user_client``).
    The client id comes from env ``CS_PORTAL_CLIENT_ID`` (UIStack), never the token. Empty -> False."""
    client_id = os.environ.get('CS_PORTAL_CLIENT_ID', '')
    if not isinstance(client_id, str) or not client_id or not isinstance(claims, dict):
        return False
    aud, use = claims.get('aud'), claims.get('token_use')
    return isinstance(aud, str) and use == 'id' and aud == client_id


def _cee_population_reader(user_groups, claims=None) -> bool:
    """True when the caller holds a population-read group (exact names, no prefix match) on a CS portal token.
    The population grant exists for the CS portal (prompt 302); other tokens keep their own scope rule."""
    try:
        in_group = any(g in _CEE_POPULATION_GROUPS for g in (user_groups or ()))
    except TypeError:
        return False
    return in_group and _is_cs_portal_token(claims)


def _critical_events_internal_error(route, e, context, cors_headers):
    """500 for the critical-events routes without the exception text (security
    review g4-cms cycle 1 W1). A boto3 ClientError's str() carries the role ARN,
    account id and table ARN; the caller gets an opaque correlationId and the SG5
    headers, CloudWatch gets the detail. ``context`` is None in tests, hence getattr.
    """
    _corr = str(getattr(context, 'aws_request_id', '') or 'no-request-id')
    print(
        f'{route}: unexpected error [correlationId={_corr}]: '
        f'{type(e).__name__}: {e}'
    )
    return connected_services_proxy.ProxyResult(
        status_code=500,
        body={'error': 'Internal server error', 'correlationId': _corr},
    ).to_lambda_response(cors_headers)


# CORS headers for a 500 built by server_errors when an exception escapes the
# route code. Same values as handler()'s own `cors_headers` (pinned by
# test_server_errors.py::test_cors_constant_matches_the_route_headers).
_CORS_HEADERS = {
    'Access-Control-Allow-Origin': '*',
    'Access-Control-Allow-Headers': 'Content-Type,X-Amz-Date,Authorization,X-Api-Key,X-Amz-Security-Token',
    'Access-Control-Allow-Methods': 'GET,POST,PUT,DELETE,OPTIONS'
}


# Platform split D6: one main_api bundle serves an owner set named by ROUTE_OWNER (comma-separated, exact names:
# "platform", "fleet"). Unset: every route (local runs and tests). Set: a request whose route_owners row is not in
# the set, or matches no row, answers 404 before any route code or table read; a malformed value fails closed on
# every route.
_ROUTE_OWNER_NAMES = frozenset({'platform', 'fleet'})


def _route_owner_allows(method, path):
    raw = os.environ.get('ROUTE_OWNER')
    if raw is None:
        return True
    owners = raw.split(',')
    if not owners or any(o not in _ROUTE_OWNER_NAMES for o in owners) or len(set(owners)) != len(owners):
        return False
    import route_owners  # needs cms_platform_runtime next to index.py (a symlink into shared/)
    row = route_owners.owner_of(method, path)
    return row is not None and row.owner in owners


@server_errors.exit_point(_CORS_HEADERS)
def handler(event, context):
    method = event.get('httpMethod', '')
    path = event.get('path', '')
    
    cors_headers = {
        'Access-Control-Allow-Origin': '*',
        'Access-Control-Allow-Headers': 'Content-Type,X-Amz-Date,Authorization,X-Api-Key,X-Amz-Security-Token',
        'Access-Control-Allow-Methods': 'GET,POST,PUT,DELETE,OPTIONS'
    }

    if not _route_owner_allows(method, path):
        return {'statusCode': 404, 'headers': cors_headers,
                'body': json.dumps({'error': 'NOT_FOUND', 'message': 'No such route'})}

    # ── Centralized VIN→vehicleId resolver (spec § D8) ──────────────────────
    # Replace the one-page Scan with GetItem-first / vin-index Query:
    #   Step 1: GetItem on vehicleId = X.  If it hits, X IS the vehicleId and
    #           the path is already correct — no rewrite needed.
    #   Step 2: Query vin-index with vin = X.  Maps a real VIN to its vehicleId.
    #           Never Scan: a Scan reads at most one page and silently misses VINs
    #           whose row falls beyond page 1 (~1 MB per page before projection).
    # GetItem runs BEFORE vin-index Query (unlike _cs_resolve_vin_to_vehicle_id,
    # which queries vin-index first): on a {vehicleId} route the primary key wins.
    # This ordering also gives the right answer during D4 migration, when one VIN
    # can briefly have two vin-index rows (old VEH-… row and new vehicleId=VIN row)
    # — GetItem on the primary key reliably picks the post-migration row.  A VIN
    # that equals another vehicle's vehicleId is also handled correctly: GetItem
    # hits and Query is never called, so the path is not mis-rewritten.
    # String-form KeyConditionExpression (no Attr/Key import), as in
    # _cs_resolve_vin_to_vehicle_id.
    # IAM: ui_stack.py already grants Query on the vin-index ARN (line ~2280,
    # pinned by deployment/stacks/test_main_api_vin_index_grant.py).
    if path.startswith('/api/v1/vehicles/'):
        parts = path.split('/')
        if len(parts) >= 5:
            candidate = parts[4]
            if candidate and not candidate.startswith('VEH-') and candidate != 'locations':
                try:
                    _vt = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
                    # Step 1: is X already a vehicleId?
                    _gi = _vt.get_item(Key={'vehicleId': candidate}).get('Item')
                    if not _gi:
                        # Step 2: resolve X as a VIN via vin-index.
                        _qi = _vt.query(
                            IndexName='vin-index',
                            KeyConditionExpression='vin = :vin',
                            ExpressionAttributeValues={':vin': candidate},
                            ProjectionExpression='vehicleId',
                        ).get('Items') or []
                        if _qi:
                            if len(_qi) > 1:
                                print(
                                    f"VIN resolver: {_cs_redact_vin(candidate)} matched "
                                    f"{len(_qi)} vin-index rows; using first"
                                )
                            _resolved = (_qi[0].get('vehicleId') or '').strip()
                            # A stored id is spliced into the path: refuse anything
                            # that could re-shape it (e.g. a '/').
                            if _resolved and re.fullmatch(r'[A-Za-z0-9_-]{1,64}', _resolved):
                                parts[4] = _resolved
                                path = '/'.join(parts)
                                event['path'] = path
                except Exception as _e:
                    print(
                        f"VIN resolver: failed for {_cs_redact_vin(candidate)}: "
                        f"{type(_e).__name__}"
                    )
    # ── End VIN resolver ──────────────────────────────────────────────────
    
    # Extract Cognito claims from API Gateway authorizer
    claims = (event.get('requestContext', {}).get('authorizer', {}) or {}).get('claims', {})
    user_groups = claims.get('cognito:groups', '').split(',') if claims.get('cognito:groups') else []
    user_fleet_ids = [fid.strip() for fid in claims.get('custom:fleetIds', '').split(',') if fid.strip()]
    user_email = claims.get('email', '')
    is_admin = 'platform-admin' in user_groups
    # 2026-09-02: SSO-gated-admin branch DELETED. It promoted a groupless caller
    # to platform-admin when the pre-env-collapse edge gate was active, on the
    # premise that reaching the API required a SSO-authenticated Amazon identity.
    # Post-env-collapse the edge gate is gone (see the env-collapse initiative
    # 2026-09-02 for the full teardown) so the premise no longer
    # holds. The env-var-guarded branch was disarmed but latent — anyone flipping
    # `CMS_SSO_GATED_ADMIN=true` on the current public URL would grant
    # platform-admin to any groupless internet caller. Deleted to close the trap.
    # See issues/2026-09-02-cms-sso-gated-admin-branch-removed/.
    is_viewer = 'fleet-viewer' in user_groups and 'fleet-operator' not in user_groups
    # ── fleet-guest: scoped read-only, for SELF-REGISTERED external users ────
    #
    # Deliberately a separate group from `fleet-viewer`, which despite its name is
    # an UNSCOPED global-read role (see `has_unscoped_access` below). Spec
    # 2026-08-07-cms-account-provisioning-model originally assigned `fleet-viewer`
    # to every self-registered external user, calling it "the least-privileged
    # backend-recognised group" — true for writes, false for reads, where it is the
    # most permissive non-admin role in the model. That would have given any
    # internet registrant read access to every fleet.
    # See decisions.md 2026-08-10 and issues/2026-08-10-cms-demo-external-exposure/.
    #
    # `fleet-guest` is NEVER unscoped: it reads only the fleets named in its
    # `custom:fleetIds`, which the provisioning trigger sets to a single
    # purpose-built public demo fleet at signup. A guest with no fleetIds sees
    # nothing, which is the correct fail-closed default.
    #
    # A higher group always wins, so an operator who also holds fleet-guest is
    # treated as an operator, not narrowed to guest.
    is_guest = (
        'fleet-guest' in user_groups
        and not is_admin
        and 'fleet-operator' not in user_groups
        and 'fleet-viewer' not in user_groups
    )
    # Unscoped (cross-fleet) access is GRANTED, never inferred. Previously an
    # empty custom:fleetIds claim granted unscoped access to any caller,
    # including non-admins. See issues/2026-08-05-main-api-fail-open-authz-defaults/.
    #
    # is_guest is deliberately ABSENT from this expression. That absence is the
    # entire security property of the group — if a future edit adds it here,
    # self-registered external users regain global read. Test-enforced by
    # test_fleet_guest_authz.py.
    has_unscoped_access = is_admin or is_viewer

    # Single predicate for "may not mutate anything". Mutating routes gate on THIS
    # (directly or through `_deny_viewer()`), never on a group name.
    #
    # Read-only is the DEFAULT (issue 2026-10-05-read-only-role-gap, user decision
    # 2026-10-05): only platform-admin and fleet-operator may write through
    # main_api. It used to list the read-only groups instead (fleet-viewer,
    # fleet-guest), so every other group could write by omission: dispatcher,
    # product-engineer, connect-agent, agent, service-advisor, connected-services,
    # subscriber, vehicle-owner, the DMS groups, and any group added later. A
    # driver acting for themself is cleared below and keeps the self-service
    # allowlist (`_driver_self_guard`).
    # fleet-viewer stays read-only even alongside platform-admin (`is_viewer` is
    # fleet-viewer without fleet-operator), as before. fleet-guest never narrows a
    # higher group (`is_guest` above), so it only ever applies to non-writers.
    _MAIN_API_WRITE_GROUPS = ('platform-admin', 'fleet-operator')
    is_read_only = is_viewer or is_guest or not any(g in user_groups for g in _MAIN_API_WRITE_GROUPS)

    # ── Driver-self principal gate ─────────────────────────────────────────
    # Claim-based: a token carrying custom:driverId and NOT in an operator group
    # is a driver acting on their own behalf (when DRIVER_SELF_GUARD_ENABLED).
    # Never let it inherit the no-groups admin default; constrain it to the
    # self-service allowlist and force the vehicle list to the driver's own fleet.
    is_driver_self, driver_self_id = _classify_driver_self(claims)
    if is_driver_self:
        is_admin = False
        is_viewer = False
        is_guest = False
        is_read_only = False
        has_unscoped_access = False
        _guard = _driver_self_guard(path, method, event.get('body'), driver_self_id)
        if _guard is not None:
            _guard['headers'] = cors_headers
            return _guard
        # Resolve the driver's OWN fleet and FAIL CLOSED if it can't be
        # determined. Without a known fleet we cannot safely scope the vehicle
        # list (GET /api/v1/vehicles) or rely on the cross-fleet assignment
        # invariant (PUT) — both handler paths disable their checks when
        # user_fleet_ids is empty, which would fail OPEN (cross-fleet enumeration
        # / self-attachment). Deny instead. (Security review C1 + C2.)
        if not user_fleet_ids:
            _self_fleet = _lookup_driver_fleet(driver_self_id) if driver_self_id else None
            if not _self_fleet:
                return {
                    'statusCode': 403,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'error': 'No fleet membership resolved for this driver; '
                                 'self-service vehicle assignment is unavailable.'
                    }),
                }
            user_fleet_ids = [_self_fleet]
    
    def get_allowed_vehicle_ids():
        """Return set of vehicleIds the user can access, or None if admin (no filter)."""
        if has_unscoped_access:
            return None
        enrollment_table = dynamodb.Table(os.environ.get('FLEET_ENROLLMENT_TABLE_NAME'))
        vehicle_ids = set()
        for fid in user_fleet_ids:
            resp = enrollment_table.query(
                KeyConditionExpression=boto3.dynamodb.conditions.Key('PK').eq(f'FLEET#{fid}')
            )
            for item in resp.get('Items', []):
                vehicle_ids.add(item['vehicleId'])
        return vehicle_ids

    def _deny_viewer():
        """Return 403 for read-only principals, else None.

        Read-only is every group except platform-admin and fleet-operator (see
        `is_read_only`), including fleet-viewer and fleet-guest. Name kept as
        `_deny_viewer` because it is called from 8 sites and renaming would touch
        every one for no behavioural gain; the docstring is the contract.
        """
        if is_read_only:
            return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Read-only access'})}
        return None

    def _check_fleet_access(fleet_id):
        """Return 403 if non-admin user doesn't have access to fleet_id, else None.

        Empty or None returns None (allow); callers MUST gate on truthiness before
        calling (``if fleet_id:``). Passing None without the guard silently skips
        the check for a scoped caller.
        """
        if has_unscoped_access:
            return None
        if fleet_id and fleet_id not in user_fleet_ids:
            return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Access denied to this fleet'})}
        return None

    def _deny_vehicle_out_of_scope(vehicle_item):
        """Return a 403 unless the caller may act on this vehicle, else None.

        `vehicle_item` is the vehicles-table row, or None if the vehicle does not
        exist. Unscoped callers (platform-admin, fleet-viewer) always pass and
        get whatever the route does for a missing vehicle (PUT and DELETE return
        404; the alert reads return an empty list).

        A scoped caller is denied when the vehicle is missing, has no `fleetId`,
        or its fleet is not in `custom:fleetIds`. A missing vehicle gets 403, not
        404, so a scoped caller cannot probe which vehicle ids exist. The
        fleetless case is checked here because `_check_fleet_access(None)` allows.
        Same guard as /dtcs (issues/2026-08-10-dtc-endpoint-idor) and /recalls;
        see issues/2026-10-01-vehicle-write-and-alert-routes-no-fleet-check.
        """
        if has_unscoped_access:
            return None
        fleet_id = (vehicle_item or {}).get('fleetId')
        if not fleet_id:
            return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Access denied to this fleet'})}
        return _check_fleet_access(fleet_id)

    def _deny_fleet_move_out_of_scope(target_fleet_id):
        """Return a 403 unless the caller may put a vehicle INTO `target_fleet_id`.

        Used by PUT /api/v1/vehicles/{id} when the body changes `fleetId`, after
        `_deny_vehicle_out_of_scope` has passed for the vehicle's current fleet,
        and by POST /api/v1/vehicles for the new vehicle's fleet.
        A scoped caller must hold the target fleet. That also denies an empty,
        None or non-string target, since `user_fleet_ids` holds only non-empty
        strings: only an unscoped caller may make a vehicle fleetless.
        """
        if has_unscoped_access:
            return None
        if target_fleet_id not in user_fleet_ids:
            return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Access denied to the target fleet'})}
        return None

    def _scoped_vehicle_ids(fleet_ids=None):
        """Ids of the vehicles in the caller's fleets, or None for an unscoped caller.

        `fleet_ids` narrows to a subset of the caller's fleets (a `?fleetId=` the
        caller holds); fleets the caller does not hold are dropped. Membership is
        the vehicle row's `fleetId`, the same test `_deny_vehicle_out_of_scope`
        applies. Used by the fleet-wide alert routes, whose rows carry `vehicleId`
        but no `fleetId`; callers filter rows to this set, so a row with no
        `vehicleId` is excluded. A scoped caller with no fleets gets an empty set
        (sees nothing).
        issues/2026-10-01-fleet-scope-second-pass
        """
        if has_unscoped_access:
            return None
        fleets = list(user_fleet_ids) if fleet_ids is None else [f for f in fleet_ids if f in user_fleet_ids]
        return _fleet_vehicle_ids(fleets)

    def _fleet_vehicle_ids(fleets):
        """Ids of the vehicles whose row names one of `fleets`. No scope check:
        callers check scope first. An empty list reads nothing."""
        if not fleets:
            return set()
        conditions, values = [], {}
        for i, fid in enumerate(fleets):
            conditions.append(f'fleetId = :_svf{i}')
            values[f':_svf{i}'] = fid
        scan_kwargs = {
            'FilterExpression': ' OR '.join(conditions),
            'ExpressionAttributeValues': values,
            'ProjectionExpression': 'vehicleId',
        }
        table = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
        ids = set()
        while True:
            resp = table.scan(**scan_kwargs)
            ids.update(item['vehicleId'] for item in resp.get('Items', []) if 'vehicleId' in item)
            if 'LastEvaluatedKey' not in resp:
                return ids
            scan_kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']

    def _deny_requested_fleet_out_of_scope(requested_fleet_id):
        """403 when a scoped caller names, in a query string, a fleet they do not hold.

        `None`, empty and `all` mean "my fleets" and pass. Same rule as the
        vehicle list's `fleetId` parameter.
        """
        if has_unscoped_access or not requested_fleet_id or requested_fleet_id == 'all':
            return None
        if requested_fleet_id not in user_fleet_ids:
            return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Access denied to this fleet'})}
        return None

    def _scope_fleet_filter():
        """Return (filter_expr, expr_values) to scope queries by user's fleets. Returns (None, {}) for admins."""
        if has_unscoped_access:
            return None, {}
        if len(user_fleet_ids) == 1:
            return 'fleetId = :_scope_fid', {':_scope_fid': user_fleet_ids[0]}
        # Multiple fleets — use OR conditions
        conditions = []
        values = {}
        for i, fid in enumerate(user_fleet_ids):
            conditions.append(f'fleetId = :_sf{i}')
            values[f':_sf{i}'] = fid
        return '(' + ' OR '.join(conditions) + ')', values
    
    # ── User Management (admin only) ────────────────────────────────
    cognito_client = boto3.client('cognito-idp')
    user_pool_id = os.environ.get('USER_POOL_ID', '')
    # SDV OTA v1a review g7a c3 C1: the pool is shared with the OTA API and the other portals. Every Federate
    # sign-in is a platform-admin on staging, so these routes may set only the CMS roles (UserManagement.tsx's
    # ROLE_OPTIONS plus fleet-guest). An OTA group (sw-release-manager, ota-campaign-operator, the hand-managed OTA
    # admin group) can't be granted here, and a role change never removes a group outside this set.
    _cms_assignable_groups = frozenset({'platform-admin', 'fleet-operator', 'fleet-viewer', 'fleet-guest',
                                        'connect-agent', 'product-engineer'})

    def _group_refused(group):
        return {'statusCode': 403, 'headers': cors_headers,
                'body': json.dumps({'error': 'GROUP_NOT_ASSIGNABLE',
                                    'message': f'group {group!r} cannot be assigned here'})}

    # SDV OTA v1a security g7a c2 W1: setting a password on a federated profile converts it to CONFIRMED and lets
    # anyone who knows the password sign in as that person, and disable/enable/delete act on any pool user. So these
    # actions refuse a target that holds a group outside the CMS roles (OTA groups, the OTA admin group, other
    # portals' groups), and the password actions also refuse a federated target. Any lookup error refuses.
    def _target_refusal(username, password_action):
        try:
            resp = cognito_client.admin_list_groups_for_user(UserPoolId=user_pool_id, Username=username)
            if resp.get('NextToken'):
                return 'USER_NOT_MANAGED_HERE'
            if any(g.get('GroupName') not in _cms_assignable_groups for g in resp.get('Groups', [])):
                return 'USER_NOT_MANAGED_HERE'
            if password_action:
                user = cognito_client.admin_get_user(UserPoolId=user_pool_id, Username=username)
                attrs = {a.get('Name'): a.get('Value') for a in user.get('UserAttributes', [])}
                if user.get('UserStatus') == 'EXTERNAL_PROVIDER' or attrs.get('identities'):
                    return 'FEDERATED_USER'
            return None
        except Exception:
            return 'USER_NOT_MANAGED_HERE'

    def _target_refused(code, username):
        return {'statusCode': 403, 'headers': cors_headers,
                'body': json.dumps({'error': code, 'message': f'{username} cannot be changed from CMS user management'})}

    if path == '/api/v1/users' and method == 'GET' and is_admin:
        try:
            resp = cognito_client.list_users(UserPoolId=user_pool_id, Limit=60)
            users = []
            for u in resp.get('Users', []):
                attrs = {a['Name']: a['Value'] for a in u.get('Attributes', [])}
                groups_resp = cognito_client.admin_list_groups_for_user(
                    UserPoolId=user_pool_id, Username=u['Username'])
                groups = [g['GroupName'] for g in groups_resp.get('Groups', [])]
                users.append({
                    'username': u['Username'],
                    'email': attrs.get('email', ''),
                    'status': u.get('UserStatus', ''),
                    'enabled': u.get('Enabled', True),
                    'groups': groups,
                    'fleetIds': attrs.get('custom:fleetIds', ''),
                    'vehicleIds': attrs.get('custom:vehicleIds', ''),
                    'createdAt': u.get('UserCreateDate', '').isoformat() if hasattr(u.get('UserCreateDate', ''), 'isoformat') else '',
                })
            return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({'users': users, 'total': len(users)})}
        except Exception as e:
            return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

    if path == '/api/v1/users' and method == 'POST' and is_admin:
        try:
            body = json.loads(event.get('body', '{}'))
            email = body.get('email', '')
            group = body.get('group', 'fleet-viewer')
            if not isinstance(group, str) or group not in _cms_assignable_groups:
                return _group_refused(group)
            fleet_ids = body.get('fleetIds', '')
            temp_password = body.get('tempPassword', 'Welcome1!')

            resp = cognito_client.admin_create_user(
                UserPoolId=user_pool_id,
                Username=email,
                UserAttributes=[
                    {'Name': 'email', 'Value': email},
                    {'Name': 'email_verified', 'Value': 'true'},
                    {'Name': 'custom:fleetIds', 'Value': fleet_ids},
                ],
                TemporaryPassword=temp_password,
            )
            cognito_client.admin_add_user_to_group(
                UserPoolId=user_pool_id, Username=email, GroupName=group)
            return {'statusCode': 201, 'headers': cors_headers, 'body': json.dumps({'user': {'username': email, 'group': group, 'fleetIds': fleet_ids}})}
        except Exception as e:
            return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

    if path.startswith('/api/v1/users/') and method == 'PUT' and is_admin:
        username = path.split('/')[-1]
        try:
            body = json.loads(event.get('body', '{}'))
            action = body.get('action', 'update')
            if action in ('disable', 'enable', 'resetPassword', 'setTempPassword', 'resendInvite'):
                refusal = _target_refusal(username, action in ('resetPassword', 'setTempPassword', 'resendInvite'))
                if refusal:
                    return _target_refused(refusal, username)
            
            if action == 'disable':
                cognito_client.admin_disable_user(UserPoolId=user_pool_id, Username=username)
                return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({'message': f'User {username} disabled'})}
            
            elif action == 'enable':
                cognito_client.admin_enable_user(UserPoolId=user_pool_id, Username=username)
                return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({'message': f'User {username} enabled'})}
            
            elif action == 'resetPassword':
                cognito_client.admin_reset_user_password(UserPoolId=user_pool_id, Username=username)
                return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({'message': f'Password reset email sent to {username}'})}
            
            elif action == 'setTempPassword':
                temp_pw = body.get('tempPassword', '')
                if not temp_pw:
                    return {'statusCode': 400, 'headers': cors_headers, 'body': json.dumps({'error': 'tempPassword required'})}
                cognito_client.admin_set_user_password(
                    UserPoolId=user_pool_id, Username=username, Password=temp_pw, Permanent=False)
                return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({'message': f'Temporary password set for {username}'})}
            
            elif action == 'resendInvite':
                cognito_client.admin_create_user(
                    UserPoolId=user_pool_id, Username=username,
                    MessageAction='RESEND', DesiredDeliveryMediums=['EMAIL'])
                return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({'message': f'Invite resent to {username}'})}
            
            elif action == 'assignVehicles':
                vehicle_ids = body.get('vehicleIds', [])
                cognito_client.admin_update_user_attributes(
                    UserPoolId=user_pool_id, Username=username,
                    UserAttributes=[{'Name': 'custom:vehicleIds', 'Value': ','.join(vehicle_ids)}])
                return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({'message': f'Vehicles assigned to {username}'})}
            
            else:
                # Default update: group and/or fleetIds
                if 'group' in body:
                    if not isinstance(body['group'], str) or body['group'] not in _cms_assignable_groups:
                        return _group_refused(body['group'])
                    existing = cognito_client.admin_list_groups_for_user(
                        UserPoolId=user_pool_id, Username=username)
                    for g in existing.get('Groups', []):
                        if g['GroupName'] not in _cms_assignable_groups:
                            continue   # OTA, Connected Services and DMS groups are not this route's to remove
                        cognito_client.admin_remove_user_from_group(
                            UserPoolId=user_pool_id, Username=username, GroupName=g['GroupName'])
                    cognito_client.admin_add_user_to_group(
                        UserPoolId=user_pool_id, Username=username, GroupName=body['group'])
                if 'fleetIds' in body:
                    cognito_client.admin_update_user_attributes(
                        UserPoolId=user_pool_id, Username=username,
                        UserAttributes=[{'Name': 'custom:fleetIds', 'Value': body['fleetIds']}])
                return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({'message': f'User {username} updated'})}
        except Exception as e:
            return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

    if path.startswith('/api/v1/users/') and method == 'DELETE' and is_admin:
        username = path.split('/')[-1]
        try:
            refusal = _target_refusal(username, False)
            if refusal:
                return _target_refused(refusal, username)
            cognito_client.admin_delete_user(UserPoolId=user_pool_id, Username=username)
            return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({'message': f'User {username} deleted'})}
        except Exception as e:
            return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

    if (path == '/api/v1/users' or path.startswith('/api/v1/users/')) and not is_admin:
        return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Admin access required'})}

    # ── Driver-facing (VSA) Cognito pool management ──────────────
    # The VSA pool (env: VSA_USER_POOL_ID) holds driver accounts used by
    # the iOS app. CMS operators can view status and lock/unlock accounts
    # without leaving the CMS UI. Full CRUD is handled by the seed script
    # (deployment/scripts/seed_driver_users.py).
    vsa_pool_id = os.environ.get('VSA_USER_POOL_ID', '')
    drivers_table_name = os.environ.get('DRIVERS_TABLE_NAME', '')

    def _driver_email_from_id(driver_id):
        """Resolve driverId → email via drivers table (same convention as seed script)."""
        if not drivers_table_name:
            return None
        try:
            drivers_tbl = dynamodb.Table(drivers_table_name)
            resp = drivers_tbl.get_item(Key={'driverId': driver_id})
            item = resp.get('Item')
            if not item:
                return None
            # Prefer the sign-in email actually stored on the driver row
            # (set by the seeders — persona drivers may use an address
            # that doesn't follow the firstName.lastName convention)
            # before falling back to that convention. Without this, persona drivers whose Cognito email
            # doesn't follow the name convention show a false "no account
            # provisioned" even though their iOS sign-in works.
            # (issue 2026-06-22-cms-driver-account-email-mismatch)
            stored = (item.get('cognitoEmail') or item.get('email') or '').strip()
            if stored:
                return stored
            fn = (item.get('firstName') or '').strip().lower()
            ln = (item.get('lastName') or '').strip().lower()
            if not (fn and ln):
                return None
            return f"{fn}.{ln}@example.com"
        except Exception:
            return None

    if path.startswith('/api/v1/driver-users/') and method == 'GET' and is_admin:
        driver_id = path.split('/')[-1]
        email = _driver_email_from_id(driver_id)
        if not email:
            return {'statusCode': 404, 'headers': cors_headers, 'body': json.dumps({'error': f'Driver {driver_id} not found'})}
        try:
            resp = cognito_client.admin_get_user(UserPoolId=vsa_pool_id, Username=email)
            attrs = {a['Name']: a['Value'] for a in resp.get('UserAttributes', [])}
            return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({
                'exists': True,
                'username': resp.get('Username'),
                'email': attrs.get('email', email),
                'status': resp.get('UserStatus'),
                'enabled': resp.get('Enabled', True),
                'createdAt': resp.get('UserCreateDate').isoformat() if resp.get('UserCreateDate') else None,
                'lastModified': resp.get('UserLastModifiedDate').isoformat() if resp.get('UserLastModifiedDate') else None,
                'driverId': attrs.get('custom:driverId', ''),
                'tenantId': attrs.get('custom:tenantId', ''),
                'vehicleId': attrs.get('custom:vehicleId', ''),
                'poolId': vsa_pool_id,
                'region': os.environ.get('AWS_REGION', 'us-east-1'),
            })}
        except cognito_client.exceptions.UserNotFoundException:
            # Account not provisioned yet. Still return 200 so the UI can
            # render an "Account not created" state and offer a CTA to run
            # the seeder.
            return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({
                'exists': False,
                'email': email,
                'poolId': vsa_pool_id,
                'region': os.environ.get('AWS_REGION', 'us-east-1'),
            })}
        except Exception as e:
            return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

    if path.startswith('/api/v1/driver-users/') and method == 'PUT' and is_admin:
        driver_id = path.split('/')[-1]
        email = _driver_email_from_id(driver_id)
        if not email:
            return {'statusCode': 404, 'headers': cors_headers, 'body': json.dumps({'error': f'Driver {driver_id} not found'})}
        try:
            body = json.loads(event.get('body', '{}'))
            action = body.get('action', '')
            if action == 'disable' or action == 'lock':
                cognito_client.admin_disable_user(UserPoolId=vsa_pool_id, Username=email)
                return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({'message': f'Driver {driver_id} account locked'})}
            elif action == 'enable' or action == 'unlock':
                cognito_client.admin_enable_user(UserPoolId=vsa_pool_id, Username=email)
                return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({'message': f'Driver {driver_id} account unlocked'})}
            else:
                return {'statusCode': 400, 'headers': cors_headers, 'body': json.dumps({'error': f'Unknown action: {action}. Use lock or unlock.'})}
        except cognito_client.exceptions.UserNotFoundException:
            return {'statusCode': 404, 'headers': cors_headers, 'body': json.dumps({'error': 'Cognito user not found for this driver. Run seed-driver-users to provision.'})}
        except Exception as e:
            return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

    if path.startswith('/api/v1/driver-users') and not is_admin:
        return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Admin access required'})}

    # ── Vehicle Link Codes (companion app self-service) ──────────
    link_codes_table = dynamodb.Table(os.environ.get('VEHICLE_LINK_CODES_TABLE_NAME', ''))

    # ── Subscription Plans ────────────────────────────────────────
    SUBSCRIPTION_TIERS = {
        'basic': {
            'name': 'Basic',
            'description': 'Core telemetry — location, speed, odometer, ignition',
            'signals': ['speed', 'odometer', 'lat', 'lng', 'heading', 'ignitionOn']
        },
        'standard': {
            'name': 'Standard',
            'description': 'Basic + safety and vehicle health signals',
            'signals': ['speed', 'odometer', 'lat', 'lng', 'heading', 'ignitionOn',
                        'engineRPM', 'engineTemp', 'fuelLevel', 'batteryVoltage',
                        'tire_fl', 'tire_fr', 'tire_rl', 'tire_rr', 'seatbeltStatus']
        },
        'premium': {
            'name': 'Premium',
            'description': 'All available signals from the signal catalog',
            'signals': ['*']
        }
    }
    subscriptions_table = dynamodb.Table(os.environ.get('SUBSCRIPTIONS_TABLE_NAME', ''))

    # List subscription tiers
    if path == '/api/v1/subscription-tiers' and method == 'GET':
        return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({'tiers': SUBSCRIPTION_TIERS})}

    # Get subscription for a vehicle
    if path.startswith('/api/v1/subscriptions/') and method == 'GET' and not path.endswith('/subscriptions/'):
        vehicle_id = path.split('/')[-1]
        try:
            resp = subscriptions_table.get_item(Key={'vehicleId': vehicle_id})
            item = resp.get('Item')
            if not item:
                return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({'subscription': None})}
            from decimal import Decimal
            def _dec(o):
                from decimal import Decimal  # def-local: see _sh_decimal_default
                if isinstance(o, Decimal): return int(o) if o % 1 == 0 else float(o)
                raise TypeError
            return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({'subscription': item}, default=_dec)}
        except Exception as e:
            return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

    # List all subscriptions (admin sees all, fleet operator sees own fleet)
    if path == '/api/v1/subscriptions' and method == 'GET':
        try:
            resp = subscriptions_table.scan()
            items = resp.get('Items', [])
            if not has_unscoped_access:
                items = [i for i in items if i.get('fleetId') in user_fleet_ids]
            from decimal import Decimal
            def _dec(o):
                from decimal import Decimal  # def-local: see _sh_decimal_default
                if isinstance(o, Decimal): return int(o) if o % 1 == 0 else float(o)
                raise TypeError
            return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({'subscriptions': items, 'total': len(items)}, default=_dec)}
        except Exception as e:
            return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

    # Create/update subscription (enroll vehicle in a tier)
    if path == '/api/v1/subscriptions' and method == 'POST':
        if is_read_only:
            return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Read-only access'})}
        try:
            body = json.loads(event.get('body', '{}'))
            vehicle_id = body.get('vehicleId', '')
            tier = body.get('tier', 'basic')
            fleet_id = body.get('fleetId', '')
            if not vehicle_id or tier not in SUBSCRIPTION_TIERS:
                return {'statusCode': 400, 'headers': cors_headers, 'body': json.dumps({'error': 'vehicleId and valid tier required'})}
            if not has_unscoped_access and fleet_id not in user_fleet_ids:
                return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Access denied'})}
            item = {
                'vehicleId': vehicle_id,
                'fleetId': fleet_id,
                'tier': tier,
                'tierName': SUBSCRIPTION_TIERS[tier]['name'],
                'signals': SUBSCRIPTION_TIERS[tier]['signals'],
                'status': 'active',
                'subscribedAt': datetime.utcnow().isoformat(),
                'subscribedBy': user_email,
            }
            subscriptions_table.put_item(Item=item)
            return {'statusCode': 201, 'headers': cors_headers, 'body': json.dumps({'subscription': item})}
        except Exception as e:
            return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

    # Cancel subscription
    if path.startswith('/api/v1/subscriptions/') and method == 'DELETE':
        if is_read_only:
            return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Read-only access'})}
        vehicle_id = path.split('/')[-1]
        try:
            subscriptions_table.update_item(
                Key={'vehicleId': vehicle_id},
                UpdateExpression='SET #s = :s, cancelledAt = :c',
                ExpressionAttributeNames={'#s': 'status'},
                ExpressionAttributeValues={':s': 'cancelled', ':c': datetime.utcnow().isoformat()})
            return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({'message': f'Subscription cancelled for {vehicle_id}'})}
        except Exception as e:
            return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

    # Admin: generate a link code for a vehicle
    if path == '/api/v1/vehicle-link-codes' and method == 'POST' and is_admin:
        try:
            body = json.loads(event.get('body', '{}'))
            vehicle_id = body.get('vehicleId', '')
            fleet_id = body.get('fleetId', '')
            expiry_hours = int(body.get('expiryHours', 72))
            if not vehicle_id or not fleet_id:
                return {'statusCode': 400, 'headers': cors_headers, 'body': json.dumps({'error': 'vehicleId and fleetId required'})}
            import secrets
            code = secrets.token_urlsafe(8).upper()[:8]
            link_codes_table.put_item(Item={
                'linkCode': code,
                'vehicleId': vehicle_id,
                'fleetId': fleet_id,
                'used': False,
                'createdAt': datetime.utcnow().isoformat(),
                'ttl': int(time.time()) + (expiry_hours * 3600),
            })
            return {'statusCode': 201, 'headers': cors_headers, 'body': json.dumps({'linkCode': code, 'vehicleId': vehicle_id, 'expiryHours': expiry_hours})}
        except Exception as e:
            return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

    # Any authenticated user: link themselves to a vehicle via code
    if path == '/api/v1/users/link-vehicle' and method == 'POST':
        try:
            body = json.loads(event.get('body', '{}'))
            code = body.get('vehicleCode', '').strip().upper()
            if not code:
                return {'statusCode': 400, 'headers': cors_headers, 'body': json.dumps({'error': 'vehicleCode required'})}
            
            resp = link_codes_table.get_item(Key={'linkCode': code})
            item = resp.get('Item')
            if not item:
                return {'statusCode': 404, 'headers': cors_headers, 'body': json.dumps({'error': 'Invalid or expired code'})}
            if item.get('used'):
                return {'statusCode': 409, 'headers': cors_headers, 'body': json.dumps({'error': 'Code already used'})}
            
            vehicle_id = item['vehicleId']
            fleet_id = item['fleetId']
            
            # Mark code as used
            link_codes_table.update_item(
                Key={'linkCode': code},
                UpdateExpression='SET used = :t, usedBy = :u, usedAt = :a',
                ExpressionAttributeValues={':t': True, ':u': user_email, ':a': datetime.utcnow().isoformat()})
            
            # Assign the caller to the SCOPED read-only group + set fleetIds and vehicleIds.
            #
            # This MUST NOT be `fleet-viewer`. `fleet-viewer` sets has_unscoped_access=True
            # (see :902), i.e. global cross-fleet read — which would make the fleetIds and
            # vehicleIds written immediately below meaningless, and would let any caller
            # holding one valid link code read EVERY fleet. That is a privilege escalation,
            # and it contradicts this route's own intent: it scopes the user, so the group it
            # grants has to respect scoping.
            #
            # `fleet-guest` is read-only AND scoped (is_read_only via is_guest, and never in
            # has_unscoped_access — asserted by test_fleet_guest_authz.py), which is exactly
            # "I linked my own vehicle, let me view it".
            #
            # Found by security review cycle 1 of spec 2026-08-07-cms-account-provisioning-model.
            # Unreachable on prod at the time (AllowAdminCreateUserOnly=True) but would have
            # gone live with Phase B external self-signup.
            cognito_client = boto3.client('cognito-idp')
            cognito_client.admin_add_user_to_group(
                UserPoolId=user_pool_id, Username=user_email, GroupName='fleet-guest')
            
            # Merge with existing fleetIds/vehicleIds
            existing_fleets = set(fid.strip() for fid in claims.get('custom:fleetIds', '').split(',') if fid.strip())
            existing_vehicles = set(vid.strip() for vid in claims.get('custom:vehicleIds', '').split(',') if vid.strip())
            existing_fleets.add(fleet_id)
            existing_vehicles.add(vehicle_id)
            
            cognito_client.admin_update_user_attributes(
                UserPoolId=user_pool_id, Username=user_email,
                UserAttributes=[
                    {'Name': 'custom:fleetIds', 'Value': ','.join(existing_fleets)},
                    {'Name': 'custom:vehicleIds', 'Value': ','.join(existing_vehicles)},
                ])
            
            return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({
                'message': 'Vehicle linked successfully',
                'vehicleId': vehicle_id,
                'fleetId': fleet_id,
            })}
        except Exception as e:
            return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

    if path == '/api/v1/signal-catalog' and method == 'GET':
        try:
            table_name = os.environ.get('SIGNAL_CATALOG_TABLE', 'cms-prod-signal-catalog')
            sc_table = dynamodb.Table(table_name)
            params = event.get('queryStringParameters') or {}
            group = params.get('group')
            if group:
                result = sc_table.query(KeyConditionExpression=boto3.dynamodb.conditions.Key('signal_group').eq(group))
            else:
                result = sc_table.scan()
            items = result.get('Items', [])
            # Convert Decimal to float
            import decimal
            def dec2float(obj):
                if isinstance(obj, decimal.Decimal): return float(obj)
                if isinstance(obj, dict): return {k: dec2float(v) for k, v in obj.items()}
                if isinstance(obj, list): return [dec2float(i) for i in obj]
                return obj
            return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({'signals': dec2float(items), 'count': len(items)})}
        except Exception as e:
            return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

    if path == '/api/v1/event-catalog' and method == 'GET':
        try:
            event_table = dynamodb.Table(os.environ.get('EVENT_CATALOG_TABLE', f'cms-{os.environ.get("DEPLOYMENT_STAGE", "prod")}-event-catalog'))
            resp = event_table.scan()
            events = resp.get('Items', [])
            # Convert Decimal to int/float for JSON
            import decimal
            def dec_default(obj):
                if isinstance(obj, decimal.Decimal):
                    return int(obj) if obj == int(obj) else float(obj)
                raise TypeError
            return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({'events': events, 'count': len(events)}, default=dec_default)}
        except Exception as e:
            # Fallback to hardcoded catalog
            from event_catalog_helper import EVENT_CATALOG
            events = [{'event_id': k, **v} for k, v in EVENT_CATALOG.items()]
            return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({'events': events, 'count': len(events)})}

    if path == '/api/v1/fleets' and method == 'POST':
        # Only platform admins can create fleets
        if not is_admin:
            return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Only platform admins can create fleets'})}
        try:
            body = json.loads(event.get('body', '{}'))
            entry = body.get('entry', {})

            # Validate data_source against closed enum (dual-read window)
            data_source = entry.get('data_source', 'vehicle-telemetry')
            if data_source not in _VALID_DATA_SOURCES:
                return {
                    'statusCode': 400,
                    'headers': cors_headers,
                    'body': json.dumps({'error': f"Invalid data_source: {data_source!r}"}),
                }

            # Bounded-length validation for transform_manifest_id
            transform_manifest_id = entry.get('transform_manifest_id')
            if transform_manifest_id is not None and (
                not isinstance(transform_manifest_id, str)
                or len(transform_manifest_id) > _MAX_MANIFEST_ID_LEN
            ):
                return {
                    'statusCode': 400,
                    'headers': cors_headers,
                    'body': json.dumps({'error': 'Invalid transform_manifest_id'}),
                }

            # Cross-field invariant: cloud-telemetry requires transform_manifest_id
            if _is_cloud_telemetry(data_source) and not transform_manifest_id:
                return {
                    'statusCode': 400,
                    'headers': cors_headers,
                    'body': json.dumps({'error': 'transform_manifest_id is required when data_source is cloud-telemetry'}),
                }

            # default_vehicle_model_id: bounded-length + closed-set catalog lookup
            default_vehicle_model_id = entry.get('default_vehicle_model_id')
            if default_vehicle_model_id is not None:
                if (not isinstance(default_vehicle_model_id, str)
                        or not default_vehicle_model_id
                        or len(default_vehicle_model_id) > _MAX_DEFAULT_VEHICLE_MODEL_ID_LEN):
                    return {
                        'statusCode': 400,
                        'headers': cors_headers,
                        'body': json.dumps({'error': 'Invalid default_vehicle_model_id'}),
                    }
                if not _model_manifest_exists(default_vehicle_model_id):
                    return {
                        'statusCode': 400,
                        'headers': cors_headers,
                        'body': json.dumps({'error': f"Unknown default_vehicle_model_id: {default_vehicle_model_id!r}"}),
                    }

            fleet_item = {
                'fleetId': f"FLEET-{int(time.time())}",
                'name': entry.get('name', ''),
                'description': entry.get('description', ''),
                'status': 'active',
                'vehicleCount': 0,
                'data_source': data_source,
            }
            if transform_manifest_id:
                fleet_item['transform_manifest_id'] = transform_manifest_id
            if default_vehicle_model_id:
                fleet_item['default_vehicle_model_id'] = default_vehicle_model_id

            fleets_table = dynamodb.Table(os.environ.get('FLEETS_TABLE_NAME'))
            fleets_table.put_item(Item=fleet_item)
            vehicle_attribute_writes.put_fleet_changed_event(fleet_item['fleetId'])

            # If a default vehicle model is set, register this fleet on the model manifest
            if default_vehicle_model_id:
                try:
                    _model_table = dynamodb.Table(os.environ.get('MODEL_MANIFEST_TABLE_NAME'))
                    _model_table.update_item(
                        Key={'pk': f'MODEL#{default_vehicle_model_id}#1', 'sk': f'MODEL#{default_vehicle_model_id}'},
                        UpdateExpression='SET fleetIds = list_append(if_not_exists(fleetIds, :empty), :fid)',
                        ExpressionAttributeValues={':fid': [fleet_item['fleetId']], ':empty': []},
                    )
                except Exception as model_err:
                    print(f"⚠️ Could not update model manifest fleetIds: {model_err}")
            
            # Invalidate cache
            try:
                cache_table = dynamodb.Table(os.environ.get('DASHBOARD_METRICS_CACHE_TABLE'))
                cache_table.delete_item(Key={'metricKey': 'fleets_list'})
                print("🗑️ Invalidated fleets cache after creation")
            except Exception as cache_error:
                print(f"Cache invalidation error: {cache_error}")
            
            return {
                'statusCode': 201,
                'headers': cors_headers,
                'body': json.dumps({'fleet': fleet_item})
            }
        except Exception as e:
            return {
                'statusCode': 500,
                'headers': cors_headers,
                'body': json.dumps({'error': str(e)})
            }
    
    if path == '/api/v1/vehicles' and method == 'POST':
        if is_read_only:
            return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Read-only access'})}
        print(f"🚗 Vehicle POST endpoint reached!")

        def _400(msg):
            return {'statusCode': 400, 'headers': cors_headers, 'body': json.dumps({'error': msg})}

        try:
            body = json.loads(event.get('body', '{}'))
            # Handle both direct data and entry-wrapped data
            entry = body.get('entry', body)
            print(f"🚗 Vehicle entry data: {entry}")

            # ── Stage 1: validate + resolve ──────────────────────────────────

            # 1) Retirement of the caller-supplied cert flag — reject explicitly
            #    rather than ignore. Applies to any value (True/False/null/string).
            if 'createCertificate' in entry:
                return _400(
                    "The 'createCertificate' field is retired. Certificates are now issued "
                    "automatically based on the vehicle's assigned model. "
                    "See spec 2026-08-28-cms-cert-follows-model."
                )

            # 1a-2) `sold_to` is DMS-owned and read-only in this repo.
            #
            # The ONLY write path is deployment/scripts/seed_vehicle_sold_to.py,
            # which stands in for the DMS sync that does not exist yet.  Any
            # request carrying `sold_to` in the body — at any role, including
            # platform-admin — is rejected.  A role check is insufficient here
            # because `sold_to` is on the entitlement path (spec
            # 2026-09-14-cs-portal-data-model-backend § "Entitlement — who may
            # subscribe to a VIN").  The guard is therefore stronger and simpler
            # than a role check: zero write sites in CMS and CS — enforced
            # source-structurally by test_vehicle_sold_to.py.
            if 'sold_to' in entry:
                return _400(
                    "'sold_to' is a DMS-owned entitlement field and is read-only "
                    "in this service. It cannot be set or updated via any CMS or CS "
                    "route. See spec 2026-09-14-cs-portal-data-model-backend "
                    "§ \"Entitlement — who may subscribe to a VIN\"."
                )

            # Fleet scope: a scoped caller may create a vehicle only in a fleet
            # they hold, and not with no fleet. After the body-only rejections
            # above, before any lookup or write.
            # issues/2026-10-01-fleet-scope-second-pass
            denied = _deny_fleet_move_out_of_scope(entry.get('fleetId'))
            if denied:
                return denied

            # 0) VIN is required and must be valid (ISO 3779: 17 chars, no I/O/Q).
            #    vehicleId = vin (normalised upper-case).
            #    Spec: 2026-10-28-vehicleid-equals-vin § D1.
            _vin_raw = entry.get('vin')
            if not _vin_raw or not isinstance(_vin_raw, str) or not _vin_raw.strip():
                return _400("vin is required")
            _vin_norm = _vin_raw.strip().upper()
            # Full match on repo convention (vehicle_cert_provision.py:81,
            # connectivity_platform.py:61, input-panel.tsx:83).
            if not re.fullmatch(r'^[A-HJ-NPR-Z0-9]{17}$', _vin_norm):
                return _400(
                    f"Invalid VIN: must be exactly 17 characters, uppercase, "
                    f"using only A-H/J-N/P-R/0-9 (no I, O, Q) "
                    f"(got {_vin_norm!r})"
                )

            # 1b) `producer` is mandatory — no default, no inference.
            #
            # `producer` records who built (and is responsible for) a vehicle:
            # `meridian`, `oem1`, or `cms-native`.  It is DISTINCT from
            # `dataSource` (how CMS receives data) and from the legacy
            # `oem_source` field (frozen; do not derive from it).
            #
            # Spec: 2026-09-14-cs-portal-data-model-backend
            # § "Vehicle identity — producer vs delivery".
            producer = entry.get('producer')
            if producer is None:
                return _400(
                    "'producer' is required. Every vehicle must declare its producer "
                    "(one of: 'meridian', 'oem1', 'cms-native'). "
                    "Do not derive from 'oem_source' — see spec "
                    "2026-09-14-cs-portal-data-model-backend § "
                    "\"Vehicle identity — producer vs delivery\"."
                )
            if not isinstance(producer, str) or producer not in _VALID_PRODUCERS:
                return _400(
                    f"Invalid 'producer' value: {producer!r}. "
                    f"Must be one of: {sorted(_VALID_PRODUCERS)!r}."
                )

            # 2) Model manifest is required — no defaulting.
            model_manifest_name = entry.get('modelManifestName')
            if not isinstance(model_manifest_name, str) or not model_manifest_name:
                return _400(
                    "modelManifestName is required. Every vehicle must be created against "
                    "a model manifest (see GET /api/v1/model-manifests for available models)."
                )
            if len(model_manifest_name) > _MAX_MODEL_MANIFEST_NAME_LEN:
                return _400("modelManifestName exceeds maximum length")

            # 3) Look up + validate — fail-closed if MODEL_MANIFEST_TABLE_NAME unset.
            manifest_table_name = os.environ.get('MODEL_MANIFEST_TABLE_NAME')
            if not manifest_table_name:
                return _400(
                    "Model manifest lookup is unavailable: MODEL_MANIFEST_TABLE_NAME is not configured."
                )

            # Raw sk-scan to distinguish "empty" vs "exists but not ACTIVE".
            _manifest_table = dynamodb.Table(manifest_table_name)
            _raw_resp = _manifest_table.scan(
                FilterExpression='sk = :sk',
                ExpressionAttributeValues={':sk': f'MODEL#{model_manifest_name}'},
            )
            _raw_items = _raw_resp.get('Items', [])

            model_manifest = _load_model_manifest(model_manifest_name)
            if model_manifest is None:
                if not _raw_items:
                    return _400(f"Unknown modelManifestName: {model_manifest_name!r}")
                # Rows exist but none are ACTIVE.
                statuses = list({i.get('status') for i in _raw_items})
                return _400(
                    f"modelManifestName {model_manifest_name!r} is not ACTIVE "
                    f"(found status(es): {statuses!r})"
                )

            # 4) Validate decoderManifestRef — deferred: checked per-classification below
            #    after effective_ds is resolved (spec 2026-08-29-cms-vehicle-classification § D2).

            # 5) Classification: vehicle owns truth. Body wins; fleet default fills the gap.
            #    Spec: 2026-08-29-cms-vehicle-classification § D2
            requested_ds = entry.get('dataSource')
            fleet_row = None
            fleet_ds = None
            if requested_ds is not None:
                if not isinstance(requested_ds, str) or requested_ds not in _VALID_DATA_SOURCES:
                    return _400(f"Invalid dataSource: {requested_ds!r}")
                effective_ds = requested_ds
                # Still load fleet for disagreement detection (step 7 below).
                fleet_row = _load_fleet(entry.get('fleetId'))
                fleet_ds = (fleet_row or {}).get('data_source')
            else:
                # Fleet default (already validated on fleet creation per spec 2026-06-10).
                fleet_row = _load_fleet(entry.get('fleetId'))
                fleet_ds = (fleet_row or {}).get('data_source', 'vehicle-telemetry')
                effective_ds = fleet_ds if fleet_ds in _VALID_DATA_SOURCES else 'vehicle-telemetry'

            # 6) Manifest-cluster cross-field invariant, per classification.
            if _is_cloud_telemetry(effective_ds):
                # For cloud-telemetry: fleet must carry transform_manifest_id.
                # fleet_row is already loaded above.
                if not (fleet_row or {}).get('transform_manifest_id'):
                    return _400(
                        "dataSource='cloud-telemetry' requires the fleet to carry "
                        "transform_manifest_id. Fleet "
                        f"{entry.get('fleetId')!r} does not."
                    )
                # Cloud-telemetry vehicles do not require a decoder manifest.
                # decoderManifestRef is optional for this path.
            else:
                # vehicle-telemetry: decoderManifestRef required (preserved from prior spec).
                if not model_manifest.get('decoderManifestRef'):
                    return _400(
                        f"Model {model_manifest_name!r} has no decoderManifestRef; it cannot "
                        "be assigned to a vehicle-telemetry vehicle. Create a cloud-telemetry "
                        "vehicle via the OEM1 flow, or assign a model that carries a decoder."
                    )

            # 7) Fleet-disagreement surfacing (populated into 201 response body if any).
            #    Spec: 2026-08-29-cms-vehicle-classification § D2
            classification_warnings = []
            if (fleet_row is not None and fleet_ds is not None
                    and fleet_ds in _VALID_DATA_SOURCES and fleet_ds != effective_ds):
                classification_warnings.append({
                    'code': 'fleet_disagreement',
                    'message': (
                        f"Vehicle dataSource {effective_ds!r} disagrees with fleet "
                        f"data_source {fleet_ds!r}. Vehicle wins per spec "
                        "2026-08-29-cms-vehicle-classification § D2."
                    ),
                    'vehicleDataSource': effective_ds,
                    'fleetDataSource': fleet_ds,
                })

            # ── Stage 2: build vehicle_item + issue cert ──────────────────────

            # SDV OTA D4: an onboard vehicle's thing is typed by its model, so
            # the model name must be a valid thing type name. Refused here,
            # before the row write and any IoT call.
            if effective_ds == 'vehicle-telemetry':
                from iot_device_policy import validate_thing_type_name as _vttn
                try:
                    _vttn(model_manifest['modelManifestName'])
                except ValueError as _tt_err:
                    return _400(str(_tt_err))

            # SDV OTA D8: optional IANA time zone for install windows. Absent
            # stays absent (windowed campaigns then refuse the car).
            _time_zone = entry.get('timeZone')
            if _time_zone is not None:
                if not _is_iana_time_zone(_time_zone):
                    return _400(f"timeZone {_time_zone!r} is not a valid IANA time zone name")

            vehicle_item = {
                'vehicleId': _vin_norm,
                'vin': _vin_norm,
                'make': entry.get('make', ''),
                'model': entry.get('model', ''),
                'licensePlate': entry.get('licensePlate', ''),
                'color': entry.get('color', ''),
                'vehicleType': entry.get('vehicleType', ''),
                'fuelType': entry.get('fuelType', ''),
                'fleetId': entry.get('fleetId', ''),
                'status': 'active',
                'connectionStatus': 'disconnected',
                'activityStatus': 'inactive',
                'lastConnected': None,
                'lastDisconnected': None,
                # Derived from model manifest (spec § D1 Stage 2)
                'modelManifestName': model_manifest['modelManifestName'],
                'modelManifestVersion': model_manifest['modelManifestVersion'],
                'decoderManifestRef': model_manifest.get('decoderManifestRef', ''),
                # Classification-derived dataSource (spec 2026-08-29 § D2)
                'dataSource': effective_ds,
                # Producer identity — mandatory on write, validated in Stage 1b.
                # Distinct from dataSource (delivery) and oem_source (frozen).
                # Spec: 2026-09-14-cs-portal-data-model-backend
                # § "Vehicle identity — producer vs delivery".
                'producer': producer,
                'createdAt': datetime.utcnow().isoformat(),
                'updatedAt': datetime.utcnow().isoformat(),
            }
            if _time_zone is not None:
                vehicle_item['timeZone'] = _time_zone

            # `year` is set conditionally, NOT with a default. It used to be
            # `entry.get('year', '')`, so a create that omitted it stored an
            # empty STRING while every seeded row stored a Number — the exact
            # mix that made `sortBy=year` 500 the whole list. Omitting the
            # attribute is correct: absent is honest, `_sort_key` orders it
            # predictably, and the frontend already renders "-" for a missing
            # year. Writing None instead would store a DynamoDB NULL, a third
            # type. See issues/2026-09-23-vehicle-year-mixed-type-breaks-sort/.
            _normalized_year = _normalize_year(entry.get('year'))
            if _normalized_year is not None:
                vehicle_item['year'] = _normalized_year
            # ecuConfigId: only write if non-None/non-empty.
            ecu_config_id = model_manifest.get('ecuConfigId')
            if ecu_config_id:
                vehicle_item['ecuConfigId'] = ecu_config_id

            print(f"🚗 Vehicle item to save: {vehicle_item}")

            # ── Stage 1b: campaign-template validation (before vehicle write) ─
            # Spec 2026-09-01-cms-campaign-follows-enrollment § D1 steps 1-3.
            # Only relevant for vehicle-telemetry with a campaignTemplateRef.
            # Cloud-telemetry: silently ignore the field (V24).
            campaign_template_ref = entry.get('campaignTemplateRef')
            _campaign_template_row = None  # populated by step 1 if present
            _campaign_skipped = None       # set when pin mismatch (spec 2026-12-01 § D5)

            if campaign_template_ref is not None:
                if not isinstance(campaign_template_ref, str):
                    return _400("campaignTemplateRef must be a string")
                if not campaign_template_ref.strip():
                    return _400("campaignTemplateRef is empty")
                if len(campaign_template_ref) > _MAX_CAMPAIGN_TEMPLATE_REF_LEN:
                    return _400("campaignTemplateRef exceeds maximum length")
                # S12: a critical-event template is refused like a bad ref, before anything is read or written.
                _critical_ref_error = _critical_name_error(campaign_template_ref)
                if _critical_ref_error:
                    return _400(_critical_ref_error)

            if campaign_template_ref and effective_ds == 'vehicle-telemetry':
                # Step 1: load template row
                _campaigns_table_name = os.environ.get(
                    'CAMPAIGNS_TABLE_NAME',
                    f'cms-{os.environ.get("DEPLOYMENT_STAGE", "prod")}-campaigns',
                )
                _campaigns_tbl = dynamodb.Table(_campaigns_table_name)
                _tmpl_resp = _campaigns_tbl.get_item(Key={'campaignId': campaign_template_ref})
                _campaign_template_row = _tmpl_resp.get('Item')
                if not _campaign_template_row:
                    return _400(f"Campaign template not found: {campaign_template_ref}")
                # S12: the stored row's ID and name too (a ref can differ in case from the stored name).
                _critical_row_error = _critical_name_error(
                    _campaign_template_row.get('campaignId'), _campaign_template_row.get('campaignName'),
                )
                if _critical_row_error:
                    return _400(_critical_row_error)

                # Step 2: pin check (spec 2026-12-01-fwe-per-model-manifests § D5;
                # retire spec D4 "Legacy" row: no baseline manifest).
                # A model with no decoderManifestRef can't take a campaign. An
                # unpinned template reaches every model; a pinned template only
                # assigns if the model's decoderManifestRef matches the pin. A
                # skipped car is still created, with campaignSkipped returned.
                _pin = (_campaign_template_row.get('restrictToDecoderManifest') or '').strip()
                _model_ref = (model_manifest.get('decoderManifestRef') or '').strip()
                if not _model_ref:
                    _campaign_skipped = {
                        'campaignTemplateRef': campaign_template_ref,
                        'reason': 'model has no decoderManifestRef',
                    }
                elif _pin:
                    if _pin != _model_ref:
                        _campaign_skipped = {
                            'campaignTemplateRef': campaign_template_ref,
                            'reason': (
                                f'RESTRICTED: restricted to {_pin}; '
                                f"this car's model {model_manifest_name} uses {_model_ref}"
                            ),
                        }
                else:
                    # No pin: any legacy decoderManifestId makes the template unusable.
                    _legacy_dmid = (
                        _campaign_template_row.get('decoderManifestId') or ''
                    ).strip()
                    if _legacy_dmid:
                        _campaign_skipped = {
                            'campaignTemplateRef': campaign_template_ref,
                            'reason': (
                                f'LEGACY_MANIFEST_ID: {_legacy_dmid}; '
                                'remove it, or set restrictToDecoderManifest'
                            ),
                        }

                # Spec 2026-12-23-campaign-schedule (review c2 S1): an expired or invalid schedule never runs on
                # the car; skip the row like the other unusable-template cases (the car is still created).
                if _campaign_skipped is None:
                    from _lib.campaign_coverage import schedule_state as _sched_state
                    _tmpl_sched = _sched_state(_campaign_template_row)
                    if _tmpl_sched in ('EXPIRED', 'INVALID'):
                        _campaign_skipped = {
                            'campaignTemplateRef': campaign_template_ref,
                            'reason': (f'SCHEDULE_EXPIRY_PAST: campaign {campaign_template_ref} has expired'
                                       if _tmpl_sched == 'EXPIRED' else
                                       f'SCHEDULE_TIME_INVALID: campaign {campaign_template_ref} has a startTime '
                                       'or expiryTime that is not a number of seconds'),
                        }

                # Step 3: verify targetArn == 'template' (not a per-vehicle row)
                if _campaign_template_row.get('targetArn') != 'template':
                    return _400(
                        f"campaignTemplateRef {campaign_template_ref!r} is not a campaign template "
                        f"(targetArn={_campaign_template_row.get('targetArn')!r}). Only rows with "
                        "targetArn='template' may be used as templates."
                    )

                # Step 4: refuse templates with maxSampleCount > 1.
                # This path fans out a campaign row for the new vehicle without
                # checking the sample lake or per-car memory. Multi-sample
                # campaigns must go through /api/v1/campaigns/assign
                # (data-processing) which runs both checks. Spec W1 fix F23.2.
                # Check here (before Stage 2a vehicle write) so nothing is written.
                # Only when step 2 kept the campaign (merge of 2b and 2c, 2026-12-06): a
                # skipped campaign writes no row, so the vehicle is created and
                # campaignSkipped returned, as for a buffer-1 template (spec 2c D5).
                if _campaign_skipped is None and _max_buffer_for_scheme(_campaign_template_row) > 1:
                    return {
                        'statusCode': 400,
                        'headers': cors_headers,
                        'body': json.dumps({
                            'error': (
                                'campaigns with sample buffers above 1 are assigned through '
                                '/api/v1/campaigns/assign, which checks the sample lake and '
                                "each car's memory"
                            )
                        }),
                    }
                if _campaign_skipped is None and _has_snf_partitions(_campaign_template_row):
                    return {
                        'statusCode': 400,
                        'headers': cors_headers,
                        'body': json.dumps({
                            'error': (
                                'store-and-forward campaigns are assigned through '
                                '/api/v1/campaigns/assign, which checks each '
                                "car's stored-data cap"
                            )
                        }),
                    }

            # ── Stage 2a: persist vehicle row ─────────────────────────────────
            vehicles_table = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
            print(f"🚗 Vehicles table name: {os.environ.get('VEHICLES_TABLE_NAME')}")
            # Pre-write: Query vin-index to catch any VIN duplicate regardless
            # of vehicleId (covers transition period where vehicleId ≠ vin).
            # Spec: 2026-10-28-vehicleid-equals-vin § D1; role already has
            # Query on vin-index (ui_stack.py, same grant as the VIN resolver).
            _vin_q = vehicles_table.query(
                IndexName='vin-index',
                KeyConditionExpression='vin = :v',
                ExpressionAttributeValues={':v': _vin_norm},
                Limit=1,
                ProjectionExpression='vehicleId',
            )
            if isinstance(_vin_q.get('Items'), list) and _vin_q['Items']:
                return {
                    'statusCode': 409,
                    'headers': cors_headers,
                    'body': json.dumps({'error': f"Vehicle with VIN {_vin_norm!r} already exists"}),
                }
            # Pre-write duplicate check (GetItem) + race-safe conditional put.
            # Existence check uses isinstance(..., dict) so MagicMock tables in
            # older unit tests pass through unaffected. Spec: 2026-10-28 § D1.
            _dup_resp = vehicles_table.get_item(Key={'vehicleId': _vin_norm})
            if isinstance(_dup_resp.get('Item'), dict):
                return {
                    'statusCode': 409,
                    'headers': cors_headers,
                    'body': json.dumps({'error': f"Vehicle with VIN {_vin_norm!r} already exists"}),
                }
            from botocore.exceptions import ClientError as _ClientErrorVehicle
            try:
                vehicles_table.put_item(
                    Item=vehicle_item,
                    ConditionExpression='attribute_not_exists(vehicleId)',
                )
            except _ClientErrorVehicle as _cve:
                if _cve.response['Error']['Code'] == 'ConditionalCheckFailedException':
                    return {
                        'statusCode': 409,
                        'headers': cors_headers,
                        'body': json.dumps({'error': f"Vehicle with VIN {_vin_norm!r} already exists"}),
                    }
                raise
            print(f"🚗 Vehicle saved successfully!")

            # Cert issuance: only for vehicle-telemetry (onboard) vehicles.
            # Spec: 2026-08-29-cms-vehicle-classification § D2
            if effective_ds == 'vehicle-telemetry':
                iot_client = boto3.client('iot')
                print(f"🔐 Issuing certificate for vehicle {vehicle_item['vin']}")
                _issue_vehicle_certificate(iot_client, dynamodb, vehicle_item, model_manifest)
            else:
                # Offboard vehicle — no certificate by design.
                vehicle_item['hasCertificate'] = False

            # ── Stage 2b: inline campaign row write ───────────────────────────
            # Spec 2026-09-01-cms-campaign-follows-enrollment § D1 steps 4-6.
            # Runs AFTER cert issuance; BEFORE the 201 response.
            # V26: on non-conditional put_item failure, vehicle+cert already exist.
            # Multi-sample refusal (W1 fix F23.2) already fired at step 1b (before
            # Stage 2a vehicle write), so this block only runs for msc==1 templates.
            if campaign_template_ref and effective_ds == 'vehicle-telemetry' and _campaign_template_row is not None and _campaign_skipped is None:
                from botocore.exceptions import ClientError as _ClientError
                _vin = vehicle_item.get('vin', '')
                _campaign_item = {
                    'campaignId': f'{campaign_template_ref}-{_vin}',
                    'targetArn': f'vehicle:{_vin}',
                    'status': 'RUNNING',
                    'syncStatus': 'PENDING',
                    'collectionScheme': _campaign_template_row.get('collectionScheme'),
                    'signalsToCollect': _campaign_template_row.get('signalsToCollect'),
                    'signalCount': _campaign_template_row.get('signalCount'),
                    'category': _campaign_template_row.get('category'),
                    'description': _campaign_template_row.get('description'),
                    # Spec 2026-12-23-campaign-schedule D2: the template's start/expiry reach the car through this row.
                    **{_k: _campaign_template_row[_k] for _k in _CAMPAIGN_SCHEDULE_KEYS
                       if _campaign_template_row.get(_k) is not None},
                    'owner': _campaign_template_row.get('owner', 'oem'),
                    'source': 'create-vehicle-inline',
                    'createdAt': datetime.utcnow().isoformat(),
                    'updatedAt': datetime.utcnow().isoformat(),
                    'specRef': '2026-09-01-cms-campaign-follows-enrollment',
                }
                # Copy restrictToDecoderManifest if the template is pinned
                if _pin:
                    _campaign_item["restrictToDecoderManifest"] = _pin
                # Copy campaignName from template if present
                if _campaign_template_row.get('campaignName'):
                    _campaign_item['campaignName'] = _campaign_template_row['campaignName']
                # Copy optional signalsToFetch if present
                if _campaign_template_row.get('signalsToFetch') is not None:
                    _campaign_item['signalsToFetch'] = _campaign_template_row['signalsToFetch']

                # Reuse the same campaigns table client loaded in Stage 1b
                _campaigns_tbl_write = dynamodb.Table(
                    os.environ.get(
                        'CAMPAIGNS_TABLE_NAME',
                        f'cms-{os.environ.get("DEPLOYMENT_STAGE", "prod")}-campaigns',
                    )
                )
                try:
                    _campaigns_tbl_write.put_item(
                        Item=_campaign_item,
                        ConditionExpression='attribute_not_exists(campaignId)',
                    )
                    print(f"🚗 Campaign row written: {_campaign_item['campaignId']}")
                except _ClientError as _ce:
                    if _ce.response['Error']['Code'] == 'ConditionalCheckFailedException':
                        # Row already exists — idempotent no-op (V25).
                        print(f"🚗 Campaign row already exists (idempotent): {_campaign_item['campaignId']}")
                    else:
                        # Non-conditional failure: vehicle+cert provisioned, campaign not.
                        # Caller must retry via the operator override.
                        print(f"🚗 Campaign put_item failed: {_ce}")
                        return {
                            'statusCode': 500,
                            'headers': cors_headers,
                            'body': json.dumps({
                                'error': (
                                    "The vehicle and its certificate were created, but "
                                    "attaching the data collection campaign failed. "
                                    "Attach one from the vehicle's Campaigns tab."
                                )
                            }),
                        }

            response_body = {'vehicle': vehicle_item}
            if classification_warnings:
                response_body['classificationWarnings'] = classification_warnings
            if _campaign_skipped is not None:
                response_body['campaignSkipped'] = _campaign_skipped

            return {
                'statusCode': 201,
                'headers': cors_headers,
                'body': json.dumps(response_body),
            }
        except Exception as e:
            print(f"🚗 Error creating vehicle: {str(e)}")
            return {
                'statusCode': 500,
                'headers': cors_headers,
                'body': json.dumps({'error': str(e)}),
            }
    
    # Validate required environment variables
    required_env_vars = [
        'SAFETY_EVENTS_TABLE_NAME',
        'VEHICLES_TABLE_NAME', 
        'FLEETS_TABLE_NAME',
        'DASHBOARD_METRICS_CACHE_TABLE',
        'DRIVERS_TABLE_NAME',
        'SERVICE_HISTORY_TABLE_NAME'
    ]
    
    for env_var in required_env_vars:
        if not os.environ.get(env_var):
            return {
                'statusCode': 500,
                'headers': {
                    'Access-Control-Allow-Origin': '*',
                    'Access-Control-Allow-Headers': 'Content-Type,X-Amz-Date,Authorization,X-Api-Key,X-Amz-Security-Token',
                    'Access-Control-Allow-Methods': 'GET,POST,PUT,DELETE,OPTIONS'
                },
                'body': json.dumps({'error': f'Missing required environment variable: {env_var}'})
            }
    
    cors_headers = {
        'Access-Control-Allow-Origin': '*',
        'Access-Control-Allow-Headers': 'Content-Type,X-Amz-Date,Authorization,X-Api-Key,X-Amz-Security-Token',
        'Access-Control-Allow-Methods': 'GET,POST,PUT,DELETE,OPTIONS'
    }
    
    try:
        method = event.get('httpMethod', 'GET')
        path = event.get('path', '')
        query_params = event.get('queryStringParameters') or {}

        # ── Fleet Intelligence Action Queue (AVX spec
        # 2026-10-02-fi-action-queue-stage-a, Group 5) ───────────────────────
        # Every path under /api/v1/fleet-intelligence/{actions,approval-rules}
        # is served here and nowhere else: unknown sub-paths answer 404 rather
        # than falling through to the routes below. The caller's standing is
        # what this handler already decided above; fi_action_queue applies it
        # (its read_scope() is the only gate on the reads, spec D7) and forwards
        # writes to AVX with the caller's own token after its fleet check (D6).
        if path.startswith(fi_action_queue.PATH_PREFIXES):
            _fiaq = fi_action_queue.route(
                method=method, path=path, query=query_params, raw_body=event.get('body'),
                headers=event.get('headers') or {},
                caller=fi_action_queue.Caller(
                    groups=frozenset(g.strip() for g in user_groups),
                    fleet_ids=tuple(user_fleet_ids),
                    unscoped=has_unscoped_access,
                    read_only=is_read_only,
                    sub=claims.get('sub', '') or '',
                ),
                dynamodb=dynamodb, environ=os.environ,
                cognito=_get_cognito(),
            )
            _fiaq['headers'] = cors_headers
            return _fiaq
        
        # Handle fleet PUT endpoint (update fleet)
        if path.startswith('/api/v1/fleets/') and method == 'PUT':
            if not is_admin:
                return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Only platform admins can update fleets'})}
            fleet_id = path.split('/')[-1]
            try:
                body = json.loads(event.get('body', '{}'))
                entry = body.get('entry', body)
                
                fleets_table = dynamodb.Table(os.environ.get('FLEETS_TABLE_NAME'))
                
                # Check if fleet exists
                response = fleets_table.get_item(Key={'fleetId': fleet_id})
                if 'Item' not in response:
                    return {
                        'statusCode': 404,
                        'headers': cors_headers,
                        'body': json.dumps({'error': f'Fleet {fleet_id} not found'})
                    }
                
                # Update fleet
                update_expression = 'SET updatedAt = :updated_at'
                expression_values = {':updated_at': datetime.utcnow().isoformat()}
                
                if 'name' in entry:
                    update_expression += ', #name = :name'
                    expression_values[':name'] = entry['name']
                if 'description' in entry:
                    update_expression += ', description = :description'
                    expression_values[':description'] = entry['description']
                if 'status' in entry:
                    update_expression += ', #status = :status'
                    expression_values[':status'] = entry['status']
                
                expression_names = {'#name': 'name', '#status': 'status'}
                
                response = fleets_table.update_item(
                    Key={'fleetId': fleet_id},
                    UpdateExpression=update_expression,
                    ExpressionAttributeValues=expression_values,
                    ExpressionAttributeNames=expression_names,
                    ReturnValues='ALL_NEW'
                )
                vehicle_attribute_writes.put_fleet_changed_event(fleet_id)
                
                def decimal_default(obj):
                    from decimal import Decimal
                    if isinstance(obj, Decimal):
                        return int(obj) if obj % 1 == 0 else float(obj)
                    raise TypeError
                
                # Invalidate cache
                try:
                    cache_table = dynamodb.Table(os.environ.get('DASHBOARD_METRICS_CACHE_TABLE'))
                    cache_table.delete_item(Key={'metricKey': 'fleets_list'})
                    print("🗑️ Invalidated fleets cache after update")
                except Exception as cache_error:
                    print(f"Cache invalidation error: {cache_error}")
                
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({'fleet': response['Attributes']}, default=decimal_default)
                }
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': str(e)})
                }
        
        # Handle vehicle PUT endpoint (update vehicle)
        if path.startswith('/api/v1/vehicles/') and method == 'PUT' and not path.endswith('/trips') and not path.endswith('/safety-alerts') and not path.endswith('/maintenance-alerts'):
            if is_read_only:
                return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Read-only access'})}
            vehicle_id = path.split('/')[-1]
            try:
                body = json.loads(event.get('body', '{}'))
                entry = body.get('entry', body)

                # `sold_to` is DMS-owned and read-only in this repo.  Reject at
                # every role — same rule as POST.  See comment at the POST guard
                # above and spec 2026-09-14-cs-portal-data-model-backend
                # § "Entitlement — who may subscribe to a VIN".
                if 'sold_to' in entry:
                    return {
                        'statusCode': 400,
                        'headers': cors_headers,
                        'body': json.dumps({
                            'error': (
                                "'sold_to' is a DMS-owned entitlement field and is "
                                "read-only in this service. It cannot be set or updated "
                                "via any CMS or CS route. See spec "
                                "2026-09-14-cs-portal-data-model-backend "
                                "§ \"Entitlement — who may subscribe to a VIN\"."
                            )
                        }),
                    }

                vehicles_table = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))

                # Check if vehicle exists
                response = vehicles_table.get_item(Key={'vehicleId': vehicle_id})
                # Fleet scope, before any write. Without it a scoped caller could
                # edit another fleet's vehicle, or move it into their own fleet
                # (the fleetId branch below also moves the enrollment row) and
                # then pass every fleet-scoped route for it.
                # issues/2026-10-01-vehicle-write-and-alert-routes-no-fleet-check
                denied = _deny_vehicle_out_of_scope(response.get('Item'))
                if denied:
                    return denied
                if 'Item' not in response:
                    return {
                        'statusCode': 404,
                        'headers': cors_headers,
                        'body': json.dumps({'error': f'Vehicle {vehicle_id} not found'})
                    }
                if 'fleetId' in entry and entry['fleetId'] != response['Item'].get('fleetId'):
                    denied = _deny_fleet_move_out_of_scope(entry['fleetId'])
                    if denied:
                        return denied

                # VIN change: same normalisation and duplicate check as POST,
                # before any write. Two rows holding one VIN make the lifecycle
                # processor drop every event for that car (D7, fail closed),
                # freezing another fleet's connection status.
                # security-review-group3-cycle1 Warning 2.
                _put_vin_norm = None
                if 'vin' in entry:
                    _put_vin_raw = entry['vin']
                    if not isinstance(_put_vin_raw, str) or not _put_vin_raw.strip():
                        return {'statusCode': 400, 'headers': cors_headers,
                                'body': json.dumps({'error': 'vin must be a non-empty string'})}
                    _put_vin_norm = _put_vin_raw.strip().upper()
                    _cur_vin = response['Item'].get('vin')
                    _cur_vin_norm = _cur_vin.strip().upper() if isinstance(_cur_vin, str) else None
                    if _put_vin_norm != _cur_vin_norm and not re.fullmatch(
                        r'^[A-HJ-NPR-Z0-9]{17}$', _put_vin_norm
                    ):
                        return {'statusCode': 400, 'headers': cors_headers, 'body': json.dumps({'error': (
                            f"Invalid VIN: must be exactly 17 characters, uppercase, "
                            f"using only A-H/J-N/P-R/0-9 (no I, O, Q) "
                            f"(got {_put_vin_norm!r})"
                        )})}
                    _dup_vin_409 = {
                        'statusCode': 409,
                        'headers': cors_headers,
                        'body': json.dumps({'error': f"Vehicle with VIN {_put_vin_norm!r} already exists"}),
                    }
                    # Every vin-index page: the vehicle's own row may be among
                    # the hits, so a Limit=1 probe could hide another holder.
                    _vq_kwargs = {
                        'IndexName': 'vin-index',
                        'KeyConditionExpression': 'vin = :v',
                        'ExpressionAttributeValues': {':v': _put_vin_norm},
                        'ProjectionExpression': 'vehicleId',
                    }
                    while True:
                        _vq = vehicles_table.query(**_vq_kwargs)
                        for _vq_item in _vq.get('Items', []):
                            if _vq_item.get('vehicleId') != vehicle_id:
                                return _dup_vin_409
                        if not _vq.get('LastEvaluatedKey'):
                            break
                        _vq_kwargs['ExclusiveStartKey'] = _vq['LastEvaluatedKey']
                    # A row keyed by the VIN itself (vehicleId == vin), as POST checks.
                    if _put_vin_norm != vehicle_id:
                        _vg = vehicles_table.get_item(Key={'vehicleId': _put_vin_norm})
                        if 'Item' in _vg:
                            return _dup_vin_409

                # Update vehicle
                update_expression = 'SET updatedAt = :updated_at'
                expression_values = {':updated_at': datetime.utcnow().isoformat()}
                expression_names = {}
                
                if 'vin' in entry:
                    update_expression += ', vin = :vin'
                    expression_values[':vin'] = _put_vin_norm
                if 'make' in entry:
                    update_expression += ', make = :make'
                    expression_values[':make'] = entry['make']
                if 'model' in entry:
                    update_expression += ', #model = :model'
                    expression_values[':model'] = entry['model']
                    expression_names['#model'] = 'model'
                if 'year' in entry:
                    # Normalised for the same reason as the create path: an
                    # unpinned type here reintroduces the mixed Number/String
                    # state that 500s `sortBy=year`. A value that does not
                    # resolve to an int is SKIPPED rather than written or
                    # removed — silently deleting an existing good year because
                    # a caller sent junk would be worse than ignoring the junk.
                    _upd_year = _normalize_year(entry['year'])
                    if _upd_year is not None:
                        update_expression += ', #year = :year'
                        expression_values[':year'] = _upd_year
                        expression_names['#year'] = 'year'
                if 'licensePlate' in entry:
                    update_expression += ', licensePlate = :license_plate'
                    expression_values[':license_plate'] = entry['licensePlate']
                if 'color' in entry:
                    update_expression += ', color = :color'
                    expression_values[':color'] = entry['color']
                if 'vehicleType' in entry:
                    update_expression += ', vehicleType = :vehicle_type'
                    expression_values[':vehicle_type'] = entry['vehicleType']
                if 'fuelType' in entry:
                    update_expression += ', fuelType = :fuel_type'
                    expression_values[':fuel_type'] = entry['fuelType']
                if 'fleetId' in entry:
                    update_expression += ', fleetId = :fleet_id'
                    expression_values[':fleet_id'] = entry['fleetId']
                    # Sync fleet enrollment table
                    try:
                        enrollment_table = dynamodb.Table(os.environ.get('FLEET_ENROLLMENT_TABLE_NAME'))
                        old_fleet = response.get('Item', {}).get('fleetId')
                        new_fleet = entry['fleetId']
                        if old_fleet and old_fleet != new_fleet:
                            enrollment_table.delete_item(Key={'PK': f'FLEET#{old_fleet}', 'SK': f'VEHICLE#{vehicle_id}'})
                        if new_fleet:
                            enrollment_table.put_item(Item={
                                'PK': f'FLEET#{new_fleet}',
                                'SK': f'VEHICLE#{vehicle_id}',
                                'fleetId': new_fleet,
                                'vehicleId': vehicle_id,
                                'enrolledAt': datetime.utcnow().isoformat(),
                            })
                    except Exception as enroll_err:
                        print(f"Enrollment sync error: {enroll_err}")
                if 'status' in entry:
                    update_expression += ', #status = :status'
                    expression_values[':status'] = entry['status']
                    expression_names['#status'] = 'status'
                
                update_kwargs = {
                    'Key': {'vehicleId': vehicle_id},
                    'UpdateExpression': update_expression,
                    'ExpressionAttributeValues': expression_values,
                    'ReturnValues': 'ALL_NEW'
                }
                
                if expression_names:
                    update_kwargs['ExpressionAttributeNames'] = expression_names
                
                _old_fleet_rs = response['Item'].get('fleetId')
                response = vehicles_table.update_item(**update_kwargs)

                # A fleet move restamps the vehicle's trips for the fleet-wide trip
                # list's index (ADP spec 2026-10-04-cms-adp-convergence-stage2, S6.5),
                # after the vehicle row's update succeeded. A failure part-way does
                # not fail the move: the list's vehicle-row filter keeps a stale
                # stamp from every scoped caller, and restamp_trip_fleet_ids.py
                # repairs it.
                if 'fleetId' in entry and entry['fleetId'] != _old_fleet_rs:
                    try:
                        _stage_rs = os.environ.get('DEPLOYMENT_STAGE', 'prod')
                        trips_list.restamp_vehicle_trips(
                            dynamodb.Table(os.environ.get('TRIPS_TABLE_NAME', f'cms-{_stage_rs}-storage-trips')),
                            vehicle_id, entry['fleetId'])
                    except Exception as _rs_err:
                        print(f"TRIP_RESTAMP_INCOMPLETE vehicleId={vehicle_id} "
                              f"error={type(_rs_err).__name__}: {_rs_err}")
                    # And the vehicle's safety events (ADP spec Fix Group 7, 7F.6).
                    # Called AFTER the trip restamp so a failure here does not
                    # abort the trips path. Same best-effort posture: a failure
                    # part-way logs SAFETY_RESTAMP_INCOMPLETE; the route's
                    # vehicle-row filter keeps a stale stamp from every scoped
                    # caller, and restamp_safety_event_fleet_ids.py repairs it.
                    try:
                        _stage_sr = os.environ.get('DEPLOYMENT_STAGE', 'prod')
                        safety_events_list.restamp_vehicle_safety_events(
                            dynamodb.Table(os.environ.get(
                                'SAFETY_EVENTS_TABLE_NAME',
                                f'cms-{_stage_sr}-storage-safety-events')),
                            vehicle_id, entry['fleetId'])
                    except Exception as _sr_err:
                        print(f"SAFETY_RESTAMP_INCOMPLETE vehicleId={vehicle_id} "
                              f"error={type(_sr_err).__name__}: {_sr_err}")

                def decimal_default(obj):
                    from decimal import Decimal
                    if isinstance(obj, Decimal):
                        return int(obj) if obj % 1 == 0 else float(obj)
                    raise TypeError
                
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    # Owner attributes (inServiceDate, attributes.fleetType) go to platform-admin only (question 10).
                    'body': json.dumps({'vehicle': vehicle_attribute_routes.strip_owner_attributes(
                        fault_state_view.redact_vehicle_fault_state(response['Attributes']), user_groups)},
                        default=decimal_default)
                }
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': str(e)})
                }
        
        # Handle fleet DELETE endpoint
        if path.startswith('/api/v1/fleets/') and method == 'DELETE':
            if not is_admin:
                return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Only platform admins can delete fleets'})}
            fleet_id = path.split('/')[-1]
            try:
                fleets_table = dynamodb.Table(os.environ.get('FLEETS_TABLE_NAME'))
                vehicles_table = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
                
                # Check if fleet exists
                response = fleets_table.get_item(Key={'fleetId': fleet_id})
                if 'Item' not in response:
                    return {
                        'statusCode': 404,
                        'headers': cors_headers,
                        'body': json.dumps({'error': f'Fleet {fleet_id} not found'})
                    }
                
                # Disassociate all vehicles from this fleet (don't delete vehicles)
                enrollment_table = dynamodb.Table(os.environ.get('FLEET_ENROLLMENT_TABLE_NAME'))
                scan_kwargs = {
                    'FilterExpression': 'fleetId = :fleet_id',
                    'ExpressionAttributeValues': {':fleet_id': fleet_id}
                }
                
                while True:
                    vehicles_response = vehicles_table.scan(**scan_kwargs)
                    
                    for vehicle in vehicles_response['Items']:
                        vehicles_table.update_item(
                            Key={'vehicleId': vehicle['vehicleId']},
                            UpdateExpression='REMOVE fleetId',
                            ReturnValues='NONE'
                        )
                        # Clean up enrollment record
                        try:
                            enrollment_table.delete_item(Key={'PK': f'FLEET#{fleet_id}', 'SK': f'VEHICLE#{vehicle["vehicleId"]}'})
                        except Exception:
                            pass
                    
                    if 'LastEvaluatedKey' not in vehicles_response:
                        break
                    scan_kwargs['ExclusiveStartKey'] = vehicles_response['LastEvaluatedKey']
                
                # Delete the fleet
                fleets_table.delete_item(Key={'fleetId': fleet_id})
                vehicle_attribute_writes.put_fleet_changed_event(fleet_id)
                
                # Invalidate cache
                try:
                    cache_table = dynamodb.Table(os.environ.get('DASHBOARD_METRICS_CACHE_TABLE'))
                    cache_table.delete_item(Key={'metricKey': 'fleets_list'})
                    print("🗑️ Invalidated fleets cache after deletion")
                except Exception as cache_error:
                    print(f"Cache invalidation error: {cache_error}")
                
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({'message': f'Fleet {fleet_id} deleted successfully'})
                }
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': str(e)})
                }

        # POST /api/v1/fleets/{fleetId}/vehicles/disassociate
        # issues/2026-10-03-associate-vehicles-writes-nothing
        #
        # Removes one or more vehicles from the fleet named in the path, leaving
        # each vehicle fleetless (no `fleetId` on the vehicle row, no row in
        # fleet-enrollment under FLEET#{fleetId}). The counterpart "Associate"
        # path is PUT /api/v1/vehicles/{id} with {fleetId: <target>} — that
        # route already exists and already handles a fleetless source vehicle
        # for an unscoped (platform-admin) caller; see
        # issues/2026-10-01-vehicle-write-and-alert-routes-no-fleet-check.
        #
        # Role gate: the UI's `canMutateEnrollment` on the vehicle's current
        # fleet, applied server-side so a caller cannot bypass the hidden
        # button. That is `is_admin` OR (`fleet-operator` AND the path fleetId
        # is in the caller's `custom:fleetIds`). Every other role is 403,
        # including fleet-viewer and fleet-guest (read-only) and dispatcher /
        # product-engineer / connect-agent (not an "operator" for enrollment).
        #
        # Batch shape: a 200 is always returned when the role gate passes, with
        # one entry in `results` per `vehicleId` in the body. A per-vehicle
        # failure (not found, not in this fleet, write error) does not fail the
        # batch — the UI reports failures per vehicle and keeps whatever it
        # succeeded in disassociating. The batch is capped at 100 to bound
        # execution time; a larger batch gets 413.
        if (path.startswith('/api/v1/fleets/')
                and path.endswith('/vehicles/disassociate')
                and method == 'POST'):
            if is_read_only:
                return {'statusCode': 403, 'headers': cors_headers,
                        'body': json.dumps({'error': 'Read-only access'})}
            # Extract fleetId: /api/v1/fleets/<fleetId>/vehicles/disassociate
            _prefix = '/api/v1/fleets/'
            _suffix = '/vehicles/disassociate'
            path_fleet_id = path[len(_prefix):-len(_suffix)]
            # A `/` in the segment is impossible given the suffix match + a
            # fleetId grammar of [A-Za-z0-9_-]+, but assert it before any gate.
            if not path_fleet_id or '/' in path_fleet_id:
                return {'statusCode': 400, 'headers': cors_headers,
                        'body': json.dumps({'error': 'Invalid fleet id in path'})}
            # Role gate — the server-side mirror of
            # frontend/.../vehicleWriteGate.ts::canMutateEnrollment. We check
            # it against the PATH fleetId (the "current fleet" the UI shows
            # the Disassociate button on). The per-vehicle check below pins
            # that the vehicle row's `fleetId` matches the path, so this gate
            # IS the fleet-scope gate for the whole batch.
            _can_mutate = is_admin or (
                'fleet-operator' in user_groups
                and path_fleet_id in user_fleet_ids
            )
            if not _can_mutate:
                return {'statusCode': 403, 'headers': cors_headers,
                        'body': json.dumps({'error': 'Access denied to this fleet'})}
            try:
                body = json.loads(event.get('body', '{}') or '{}')
                vehicle_ids_raw = body.get('vehicleIds')
                if not isinstance(vehicle_ids_raw, list):
                    return {'statusCode': 400, 'headers': cors_headers,
                            'body': json.dumps({'error': 'vehicleIds must be an array'})}
                # De-dup while preserving order, drop non-string / empty entries.
                _seen = set()
                vehicle_ids = []
                for v in vehicle_ids_raw:
                    if isinstance(v, str) and v and v not in _seen:
                        _seen.add(v)
                        vehicle_ids.append(v)
                if not vehicle_ids:
                    return {'statusCode': 400, 'headers': cors_headers,
                            'body': json.dumps({'error': 'vehicleIds must contain at least one non-empty string'})}
                if len(vehicle_ids) > 100:
                    return {'statusCode': 413, 'headers': cors_headers,
                            'body': json.dumps({'error': 'A single disassociate call may not exceed 100 vehicles'})}

                vehicles_table = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
                enrollment_table = dynamodb.Table(os.environ.get('FLEET_ENROLLMENT_TABLE_NAME'))
                # The scoped caller enumeration primitive, closed per security
                # review cycle 1 (Disassociate addendum). Three error strings
                # — "Vehicle not found" / "Vehicle is not in this fleet" / the
                # boto `str(e)` — distinguish "doesn't exist globally" from
                # "exists in another fleet" from "crafted id trips a specific
                # exception", which is exactly the cross-fleet VIN-existence
                # oracle `_deny_vehicle_out_of_scope` and the sibling routes
                # (/recalls, /dtcs, /safety-events) go out of their way to
                # suppress for a scoped caller. Admins keep distinct messages
                # for operator-troubleshooting (they can list across fleets
                # anyway). Scoped callers always get the opaque message.
                _opaque_scoped_err = 'Vehicle not available for this fleet'
                def _scoped_err(detail):
                    return detail if has_unscoped_access else _opaque_scoped_err
                results = []
                succeeded = 0
                failed = 0
                for vid in vehicle_ids:
                    try:
                        _vr = vehicles_table.get_item(Key={'vehicleId': vid})
                        _item = _vr.get('Item')
                        if not _item:
                            results.append({'vehicleId': vid, 'status': 'error',
                                            'error': _scoped_err('Vehicle not found')})
                            failed += 1
                            continue
                        _current_fleet = _item.get('fleetId')
                        if _current_fleet != path_fleet_id:
                            # Prevents an operator holding fleet A from using
                            # /fleets/<A>/vehicles/disassociate to touch a
                            # vehicle in fleet B. (The role gate already
                            # confines the operator to fleet A, so without
                            # this per-vehicle check they could pass a
                            # fleet-B vehicleId and corrupt its row.)
                            results.append({'vehicleId': vid, 'status': 'error',
                                            'error': _scoped_err('Vehicle is not in this fleet')})
                            failed += 1
                            continue
                        # Write order matches the PUT /vehicles/{id} fleet-move
                        # branch above: vehicle row first, then enrollment.
                        # If the enrollment delete fails below, the vehicle row
                        # is already fleetless; the stale enrollment row is a
                        # secondary record (the vehicle row is what the vehicle
                        # list, _scoped_vehicle_ids, and the UI read for the
                        # vehicle's fleet).
                        vehicles_table.update_item(
                            Key={'vehicleId': vid},
                            UpdateExpression='REMOVE fleetId SET updatedAt = :u',
                            ExpressionAttributeValues={':u': datetime.utcnow().isoformat()},
                        )
                        enrollment_table.delete_item(
                            Key={'PK': f'FLEET#{path_fleet_id}', 'SK': f'VEHICLE#{vid}'}
                        )
                        results.append({'vehicleId': vid, 'status': 'ok'})
                        succeeded += 1
                    except Exception as per_err:
                        # Isolate per-vehicle failure. A 5xx from DynamoDB on
                        # one vehicle must not abort the batch for the others.
                        # Scoped callers get the opaque message so a crafted
                        # vehicleId cannot be used to leak boto / DDB
                        # internals or distinguish "exists but errored" from
                        # the two other scoped-caller errors above.
                        print(f'Disassociate error for {vid}: {per_err}')
                        results.append({'vehicleId': vid, 'status': 'error',
                                        'error': _scoped_err(str(per_err))})
                        failed += 1
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'fleetId': path_fleet_id,
                        'succeeded': succeeded,
                        'failed': failed,
                        'results': results,
                    }),
                }
            except Exception as e:
                return {'statusCode': 500, 'headers': cors_headers,
                        'body': json.dumps({'error': str(e)})}

        # Provision an IoT certificate for an existing vehicle (Simulation tab's
        # "Provision certificate"; spec .kiro/specs/2026-10-09-provision-vehicle-certificate).
        # platform-admin on any vehicle; fleet-operator only on vehicles in their own
        # fleets (fleetless vehicles too are refused); everyone else 403. The checks,
        # claim and cleanup are vehicle_cert_provision's; the writer is the create
        # path's _issue_vehicle_certificate. The body is built from named fields only.
        if path.startswith('/api/v1/vehicles/') and path.endswith('/certificate') and method == 'POST':
            if is_read_only or is_driver_self:
                return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Read-only access'})}
            _cert_parts = path.split('/')
            if len(_cert_parts) != 6 or not _cert_parts[4]:
                return {'statusCode': 404, 'headers': cors_headers, 'body': json.dumps({'error': 'Not found'})}
            vehicle_id = _cert_parts[4]
            try:
                _cert_body = json.loads(event.get('body') or '{}')
            except (TypeError, ValueError):
                _cert_body = None
            if not isinstance(_cert_body, dict):
                return {'statusCode': 400, 'headers': cors_headers,
                        'body': json.dumps({'error': 'Request body must be a JSON object', 'reason': 'invalid_body'})}
            from vehicle_cert_provision import provision_vehicle_certificate, ProvisionError, RESULT_FIELDS
            try:
                _cert_vehicles = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
                _cert_vehicle = _cert_vehicles.get_item(Key={'vehicleId': vehicle_id}).get('Item')
                denied = _deny_vehicle_out_of_scope(_cert_vehicle)
                if denied:
                    return denied
                if _cert_vehicle is None:
                    return {'statusCode': 404, 'headers': cors_headers,
                            'body': json.dumps({'error': f'Vehicle {vehicle_id} not found', 'reason': 'vehicle_not_found'})}
                _cert_iot, _cert_sm = _credential_clients()
                _provisioned = provision_vehicle_certificate(
                    iot=_cert_iot,
                    sm=_cert_sm,
                    vehicles_table=_cert_vehicles,
                    cert_table=dynamodb.Table(os.environ.get('VEHICLE_CERTIFICATES_TABLE_NAME')),
                    stage=os.environ.get('DEPLOYMENT_STAGE', 'prod'),
                    vehicle_id=vehicle_id,
                    # Runs inside this Lambda's timeout, far within the claim lease, so
                    # the writer takes no checkpoint (spec D4).
                    issue=lambda _item, _manifest, _on_minted, _checkpoint: _issue_vehicle_certificate(
                        _cert_iot, dynamodb, _item, _manifest, on_minted=_on_minted),
                    load_model_manifest=_load_model_manifest,
                    model_manifest_name=_cert_body.get('modelManifestName'),
                    expected_fleet_id=None if has_unscoped_access else _cert_vehicle.get('fleetId'),
                )
            except ProvisionError as _refusal:
                print(f"🔐 Certificate provisioning refused for {vehicle_id}: {_refusal.reason}")
                return {'statusCode': _refusal.status, 'headers': cors_headers, 'body': json.dumps(_refusal.body())}
            except Exception as _cert_error:
                print(f"🔐 Certificate provisioning failed for {vehicle_id}: {type(_cert_error).__name__}")
                return {'statusCode': 502, 'headers': cors_headers,
                        'body': json.dumps({'error': 'Could not provision a certificate. Try again.',
                                            'reason': 'certificate_provisioning_failed'})}
            return {'statusCode': 201, 'headers': cors_headers,
                    'body': json.dumps({_k: _provisioned[_k] for _k in RESULT_FIELDS})}

        # Handle vehicle DELETE endpoint
        if path.startswith('/api/v1/vehicles/') and method == 'DELETE':
            if is_read_only:
                return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Read-only access'})}
            vehicle_id = path.split('/')[-1]
            try:
                vehicles_table = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
                trips_table = dynamodb.Table(os.environ.get('TRIPS_TABLE_NAME'))
                safety_events_table = dynamodb.Table(os.environ.get('SAFETY_EVENTS_TABLE_NAME'))
                maintenance_alerts_table = dynamodb.Table(os.environ.get('MAINTENANCE_ALERTS_TABLE_NAME'))
                
                # Check if vehicle exists
                response = vehicles_table.get_item(Key={'vehicleId': vehicle_id})
                # Fleet scope, before the cascade below deletes trips, safety
                # events and maintenance alerts.
                # issues/2026-10-01-vehicle-write-and-alert-routes-no-fleet-check
                denied = _deny_vehicle_out_of_scope(response.get('Item'))
                if denied:
                    return denied
                if 'Item' not in response:
                    return {
                        'statusCode': 404,
                        'headers': cors_headers,
                        'body': json.dumps({'error': f'Vehicle {vehicle_id} not found'})
                    }

                # Remove the vehicle's IoT credentials (certificates, thing,
                # secret, certificate row) BEFORE anything else is deleted, so a
                # failure leaves the vehicle in place and the delete can be
                # retried. issues/2026-10-05-vehicle-delete-leaves-iot-keys
                from vehicle_iot_teardown import remove_vehicle_credentials, CredentialsNotOwned
                try:
                    _iot_client, _sm_client = _credential_clients()
                    _removed = remove_vehicle_credentials(
                        _iot_client,
                        _sm_client,
                        dynamodb.Table(os.environ.get('VEHICLE_CERTIFICATES_TABLE_NAME')),
                        stage=os.environ.get('DEPLOYMENT_STAGE', 'prod'),
                        vehicle_id=vehicle_id,
                        vin=response['Item'].get('vin'),
                    )
                    print(f"🔐 Vehicle credentials removed for {vehicle_id}: {_removed}")
                except CredentialsNotOwned as cred_refusal:
                    print(f"🔐 Vehicle delete refused for {vehicle_id}: {cred_refusal.reason}: {cred_refusal}")
                    _refusal_text = {
                        'thing_not_bound_to_vehicle':
                            "This vehicle's IoT thing isn't bound to the vehicle (no vehicleId "
                            'attribute), so its credentials were not removed and the vehicle was not '
                            'deleted. An administrator can bind it with migrate_iot_vin_binding.py, '
                            'then try again.',
                        'thing_has_other_principals':
                            "This vehicle's IoT thing holds a principal that isn't a certificate, so "
                            'its credentials were not removed and the vehicle was not deleted.',
                    }.get(cred_refusal.reason,
                          'This vehicle shares an IoT certificate with another vehicle, so its '
                          'credentials were not removed and the vehicle was not deleted.')
                    return {
                        'statusCode': 409,
                        'headers': cors_headers,
                        'body': json.dumps({'error': _refusal_text, 'reason': cred_refusal.reason})
                    }
                except Exception as cred_error:
                    print(f"🔐 Vehicle credential removal failed for {vehicle_id}: "
                          f"{type(cred_error).__name__}: {cred_error}")
                    return {
                        'statusCode': 502,
                        'headers': cors_headers,
                        'body': json.dumps({
                            'error': "Could not remove the vehicle's IoT credentials, so the vehicle "
                                     'was not deleted. Try again.',
                            'reason': 'credential_removal_failed',
                        })
                    }

                # Delete all trips for this vehicle
                try:
                    query_kwargs = {
                        'IndexName': 'vehicleId-index',
                        'KeyConditionExpression': 'vehicleId = :vehicle_id',
                        'ExpressionAttributeValues': {':vehicle_id': vehicle_id}
                    }
                    
                    while True:
                        trips_response = trips_table.query(**query_kwargs)
                        
                        for trip in trips_response['Items']:
                            trips_table.delete_item(Key={'tripId': trip['tripId']})
                        
                        if 'LastEvaluatedKey' not in trips_response:
                            break
                        query_kwargs['ExclusiveStartKey'] = trips_response['LastEvaluatedKey']
                        
                except Exception:
                    # Fallback to scan if GSI not available
                    scan_kwargs = {
                        'FilterExpression': 'vehicleId = :vehicle_id',
                        'ExpressionAttributeValues': {':vehicle_id': vehicle_id}
                    }
                    
                    while True:
                        trips_response = trips_table.scan(**scan_kwargs)
                        
                        for trip in trips_response['Items']:
                            trips_table.delete_item(Key={'tripId': trip['tripId']})
                        
                        if 'LastEvaluatedKey' not in trips_response:
                            break
                        scan_kwargs['ExclusiveStartKey'] = trips_response['LastEvaluatedKey']
                
                # Delete all safety events for this vehicle
                try:
                    query_kwargs = {
                        'IndexName': 'vehicleId-index',
                        'KeyConditionExpression': 'vehicleId = :vehicle_id',
                        'ExpressionAttributeValues': {':vehicle_id': vehicle_id}
                    }
                    
                    while True:
                        safety_response = safety_events_table.query(**query_kwargs)
                        
                        for event in safety_response['Items']:
                            if 'eventId' in event:
                                safety_events_table.delete_item(Key={'eventId': event['eventId']})
                            elif 'timestamp' in event:
                                safety_events_table.delete_item(Key={'eventId': event.get('eventId', ''), 'timestamp': event['timestamp']})
                        
                        if 'LastEvaluatedKey' not in safety_response:
                            break
                        query_kwargs['ExclusiveStartKey'] = safety_response['LastEvaluatedKey']
                        
                except Exception:
                    # Fallback to scan if GSI not available
                    scan_kwargs = {
                        'FilterExpression': 'vehicleId = :vehicle_id',
                        'ExpressionAttributeValues': {':vehicle_id': vehicle_id}
                    }
                    
                    while True:
                        safety_response = safety_events_table.scan(**scan_kwargs)
                        
                        for event in safety_response['Items']:
                            if 'eventId' in event:
                                safety_events_table.delete_item(Key={'eventId': event['eventId']})
                            elif 'timestamp' in event:
                                safety_events_table.delete_item(Key={'eventId': event.get('eventId', ''), 'timestamp': event['timestamp']})
                        
                        if 'LastEvaluatedKey' not in safety_response:
                            break
                        scan_kwargs['ExclusiveStartKey'] = safety_response['LastEvaluatedKey']
                
                # Delete all maintenance alerts for this vehicle
                try:
                    query_kwargs = {
                        'IndexName': 'vehicleId-index',
                        'KeyConditionExpression': 'vehicleId = :vehicle_id',
                        'ExpressionAttributeValues': {':vehicle_id': vehicle_id}
                    }
                    
                    while True:
                        maintenance_response = maintenance_alerts_table.query(**query_kwargs)
                        
                        for alert in maintenance_response['Items']:
                            if 'alertId' in alert:
                                maintenance_alerts_table.delete_item(Key={'alertId': alert['alertId']})
                            elif 'timestamp' in alert:
                                maintenance_alerts_table.delete_item(Key={'alertId': alert.get('alertId', ''), 'timestamp': alert['timestamp']})
                        
                        if 'LastEvaluatedKey' not in maintenance_response:
                            break
                        query_kwargs['ExclusiveStartKey'] = maintenance_response['LastEvaluatedKey']
                        
                except Exception:
                    # Fallback to scan if GSI not available
                    scan_kwargs = {
                        'FilterExpression': 'vehicleId = :vehicle_id',
                        'ExpressionAttributeValues': {':vehicle_id': vehicle_id}
                    }
                    
                    while True:
                        maintenance_response = maintenance_alerts_table.scan(**scan_kwargs)
                        
                        for alert in maintenance_response['Items']:
                            if 'alertId' in alert:
                                maintenance_alerts_table.delete_item(Key={'alertId': alert['alertId']})
                            elif 'timestamp' in alert:
                                maintenance_alerts_table.delete_item(Key={'alertId': alert.get('alertId', ''), 'timestamp': alert['timestamp']})
                        
                        if 'LastEvaluatedKey' not in maintenance_response:
                            break
                        scan_kwargs['ExclusiveStartKey'] = maintenance_response['LastEvaluatedKey']
                
                # The certificate row was removed with the credentials above.
                # (It used to be deleted here with Key={'vin': ...} on a table
                # keyed by vehicleId, which failed silently.)

                # Delete the vehicle
                vehicles_table.delete_item(Key={'vehicleId': vehicle_id})
                
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({'message': f'Vehicle {vehicle_id} and all related data deleted successfully'})
                }
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': str(e)})
                }
        
        # Handle drivers CRUD operations
        if path == '/api/v1/drivers' and method == 'POST':
            denied = _deny_viewer()
            if denied: return denied
            try:
                body = json.loads(event.get('body', '{}'))
                entry = body.get('entry', body)
                fleet_id = entry.get('fleetId', '')
                denied = _check_fleet_access(fleet_id)
                if denied: return denied

                # Server-side `status` validation (added 2026-05-29 per spec
                # 2026-05-29-staging-drivers-simulator-cognito-parity Decision
                # 6). On create, `status` is required and must be one of
                # {active, on_leave, terminated}. The frontend already sends
                # `status='active'` as the default, so legitimate UI traffic
                # is unaffected; this rejects malformed clients and direct
                # API misuse.
                _VALID_DRIVER_STATUSES = ('active', 'on_leave', 'terminated')
                _status_create = entry.get('status')
                if _status_create is None or _status_create not in _VALID_DRIVER_STATUSES:
                    return {
                        'statusCode': 400,
                        'headers': cors_headers,
                        'body': json.dumps({
                            'error': 'status field is required, valid values: active|on_leave|terminated'
                        })
                    }

                driver_item = {
                    'driverId': f"DRV-{int(time.time())}",
                    'firstName': entry.get('firstName', ''),
                    'lastName': entry.get('lastName', ''),
                    'email': entry.get('email', ''),
                    'phone': entry.get('phone', ''),
                    'licenseNumber': entry.get('licenseNumber', ''),
                    'licenseExpiry': entry.get('licenseExpiry', ''),
                    'status': _status_create,
                    'fleetId': entry.get('fleetId', ''),
                    'createdAt': datetime.utcnow().isoformat(),
                    'updatedAt': datetime.utcnow().isoformat()
                }
                
                drivers_table = dynamodb.Table(os.environ.get('DRIVERS_TABLE_NAME'))
                drivers_table.put_item(Item=driver_item)
                
                return {
                    'statusCode': 201,
                    'headers': cors_headers,
                    'body': json.dumps({'driver': driver_item})
                }
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': str(e)})
                }
        
        if path == '/api/v1/drivers' and method == 'GET':
            try:
                drivers_table = dynamodb.Table(os.environ.get('DRIVERS_TABLE_NAME'))
                
                limit = min(int(query_params.get('limit', 25)), 1000)
                page = int(query_params.get('page', 1))
                fleet_id = query_params.get('fleetId')
                
                # Fleet operators: force scope to their fleets
                if not has_unscoped_access:
                    if not user_fleet_ids:
                        # Scoped caller with no fleet membership sees nothing.
                        return {'statusCode': 200, 'headers': cors_headers,
                                'body': json.dumps({'drivers': [], 'total': 0, 'page': page, 'totalPages': 0})}
                    if fleet_id and fleet_id != 'all' and fleet_id not in user_fleet_ids:
                        return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Access denied'})}
                    if not fleet_id or fleet_id == 'all':
                        fleet_id = user_fleet_ids[0] if len(user_fleet_ids) == 1 else None
                
                filter_expression = None
                expression_values = {}
                
                if fleet_id and fleet_id != 'all':
                    filter_expression = 'fleetId = :fleet_id'
                    expression_values[':fleet_id'] = fleet_id
                elif not has_unscoped_access and user_fleet_ids and len(user_fleet_ids) > 1:
                    scope_expr, scope_vals = _scope_fleet_filter()
                    filter_expression = scope_expr
                    expression_values = scope_vals
                
                scan_kwargs = {}
                if filter_expression:
                    scan_kwargs['FilterExpression'] = filter_expression
                    scan_kwargs['ExpressionAttributeValues'] = expression_values
                
                # Get total count
                count_kwargs = dict(scan_kwargs)
                count_kwargs['Select'] = 'COUNT'
                count_response = drivers_table.scan(**count_kwargs)
                total_count = count_response['Count']
                
                # Get paginated data
                scan_kwargs['Limit'] = limit * 50
                current_page = 1
                while current_page < page:
                    response = drivers_table.scan(**scan_kwargs)
                    if 'LastEvaluatedKey' not in response:
                        break
                    scan_kwargs['ExclusiveStartKey'] = response['LastEvaluatedKey']
                    current_page += 1
                
                drivers = []
                while len(drivers) < limit:
                    response = drivers_table.scan(**scan_kwargs)
                    drivers.extend(response['Items'])
                    if 'LastEvaluatedKey' not in response:
                        break
                    scan_kwargs['ExclusiveStartKey'] = response['LastEvaluatedKey']
                
                drivers = drivers[:limit]
                
                def decimal_default(obj):
                    from decimal import Decimal
                    if isinstance(obj, Decimal):
                        return int(obj) if obj % 1 == 0 else float(obj)
                    raise TypeError
                
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'drivers': drivers,
                        'total': total_count,
                        'page': page,
                        'limit': limit,
                        'totalPages': (total_count + limit - 1) // limit,
                        'hasNextPage': len(drivers) == limit,
                        'hasPrevPage': page > 1
                    }, default=decimal_default)
                }
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': str(e)})
                }
        
        if path.startswith('/api/v1/drivers/') and method == 'GET':
            # Check if this is a trips endpoint
            if path.endswith('/trips'):
                driver_id = path.split('/')[-2]  # /api/v1/drivers/{driverId}/trips
                limit = min(int(query_params.get('limit', 100)), 1000)
                page = int(query_params.get('page', 1))
                
                try:
                    # Verify driver belongs to user's fleet. A missing driver row,
                    # or one with no fleetId, is refused too, as on
                    # /api/v1/trips?driverId=: trips are read by driverId alone, so
                    # only the driver row can prove the scope, and
                    # `_check_fleet_access(None)` allows. Before, a scoped caller
                    # naming a driver with no row read that driverId's trips.
                    # issues/2026-10-07-driver-trips-route-skips-scope-without-driver-row
                    if not has_unscoped_access:
                        drivers_table = dynamodb.Table(os.environ.get('DRIVERS_TABLE_NAME'))
                        dr = drivers_table.get_item(Key={'driverId': driver_id})
                        _driver_fleet_dt = (dr.get('Item') or {}).get('fleetId')
                        if not _driver_fleet_dt:
                            return {'statusCode': 403, 'headers': cors_headers,
                                    'body': json.dumps({'error': 'Access denied to this fleet'})}
                        denied = _check_fleet_access(_driver_fleet_dt)
                        if denied: return denied

                    trips_table = dynamodb.Table(os.environ.get('TRIPS_TABLE_NAME'))
                    
                    # Query trips by driverId using GSI.
                    # Performance note (2026-05-04): previously this handler
                    # made 2 serial DDB GetItems per trip on the page (one
                    # for the vehicle's VIN and one for the driver's name).
                    # With limit=500 that's up to 1000 calls per request,
                    # ~15s wall time. Drivers typically drive a single
                    # vehicle at a time (enforced by our 1:1 invariant), so
                    # we now dedupe vehicle lookups to the distinct VINs
                    # on the page, and we skip the driver lookup entirely
                    # because the route path already scopes to one
                    # driverId — we resolve the driver name once up-front.
                    # ProjectionExpression added so we don't hydrate the
                    # full trip item (waypoints/routes are heavy).
                    _proj = (
                        'tripId, vehicleId, driverId, startTime, endTime, '
                        'completedAt, durationMs, totalDistance, distance, '
                        'startLocation, endLocation, maxSpeed, averageSpeed, '
                        'avgSpeed, currentFuelLevel, fuelConsumption, '
                        'driverScore, driverName, #ts'
                    )
                    all_items = []
                    query_kwargs = {
                        'IndexName': 'driverId-index',
                        'KeyConditionExpression': 'driverId = :driverId',
                        'ExpressionAttributeValues': {':driverId': driver_id},
                        'ProjectionExpression': _proj,
                        # "timestamp" is a reserved word in some contexts;
                        # safer to alias it.
                        'ExpressionAttributeNames': {'#ts': 'timestamp'},
                    }
                    response = trips_table.query(**query_kwargs)
                    all_items.extend(response.get('Items', []))
                    while 'LastEvaluatedKey' in response:
                        query_kwargs['ExclusiveStartKey'] = response['LastEvaluatedKey']
                        response = trips_table.query(**query_kwargs)
                        all_items.extend(response.get('Items', []))
                    
                    # Sort by startTime descending
                    all_items.sort(key=lambda x: x.get('startTime', x.get('timestamp', 0)), reverse=True)
                    
                    # Paginate
                    total_count = len(all_items)
                    start = (page - 1) * limit
                    page_items = all_items[start:start + limit]

                    # Resolve the driver name ONCE (route is driver-scoped).
                    # Use the pre-loaded record if the fleet-check branch
                    # already fetched it; otherwise best-effort.
                    driver_display_name = driver_id
                    try:
                        _dtbl = dynamodb.Table(os.environ.get('DRIVERS_TABLE_NAME'))
                        _dres = _dtbl.get_item(
                            Key={'driverId': driver_id},
                            ProjectionExpression='firstName, lastName',
                        )
                        _ditem = _dres.get('Item') or {}
                        _fn = (_ditem.get('firstName') or '').strip()
                        _ln = (_ditem.get('lastName') or '').strip()
                        if _fn or _ln:
                            driver_display_name = f'{_fn} {_ln}'.strip()
                    except Exception:
                        pass

                    # Dedupe vehicle lookups: collect distinct vehicleIds on
                    # the page and BatchGetItem them in one call (up to 100
                    # keys per request — well above our page-size limit).
                    vehicles_table_name = os.environ.get('VEHICLES_TABLE_NAME')
                    distinct_vids = list({
                        it.get('vehicleId') for it in page_items
                        if it.get('vehicleId')
                    })
                    vin_by_vid: dict = {}
                    if distinct_vids and vehicles_table_name:
                        # Try BatchGetItem first for scale, then fall back
                        # to per-VIN GetItem if the IAM role doesn't allow
                        # batch_get (our current prod role only has
                        # GetItem on this table). Either way, 1-3 calls
                        # per page is the common case (1:1 driver-vehicle
                        # invariant means most drivers have 1 distinct VID
                        # across their trips).
                        _used_batch = False
                        try:
                            for i in range(0, len(distinct_vids), 100):
                                chunk = distinct_vids[i:i + 100]
                                br = dynamodb.batch_get_item(
                                    RequestItems={
                                        vehicles_table_name: {
                                            'Keys': [{'vehicleId': v} for v in chunk],
                                            'ProjectionExpression': 'vehicleId, vin',
                                        }
                                    }
                                )
                                for vi in (br.get('Responses', {}) or {}).get(vehicles_table_name, []):
                                    vin_by_vid[vi.get('vehicleId')] = vi.get('vin')
                            _used_batch = True
                        except Exception as e:
                            # Common case in deployments without
                            # dynamodb:BatchGetItem in the role. Fall back
                            # to per-VID GetItem; still O(distinct_vids)
                            # which is tiny under the 1:1 invariant.
                            print(f'driver-trips: batch VIN lookup unavailable ({e}); falling back to per-VID GetItem')
                        if not _used_batch:
                            _vtbl = dynamodb.Table(vehicles_table_name)
                            for vid in distinct_vids:
                                try:
                                    vr = _vtbl.get_item(
                                        Key={'vehicleId': vid},
                                        ProjectionExpression='vehicleId, vin',
                                    )
                                    if 'Item' in vr:
                                        vin_by_vid[vid] = vr['Item'].get('vin')
                                except Exception as e:
                                    print(f'driver-trips: per-VID GetItem failed for {vid}: {e}')

                    trips = []
                    for item in page_items:
                        vid = item.get('vehicleId')
                        vin = vin_by_vid.get(vid) if vid else None

                        # Prefer the actually-stored driverName on the trip
                        # if it's already human-readable; fall back to the
                        # once-resolved driver_display_name. This preserves
                        # trips that were authored with a different driver
                        # (edge case for reassignments) while avoiding the
                        # per-row lookup.
                        dname = item.get('driverName') or ''
                        if (not dname) or dname.startswith('DRV-'):
                            dname = driver_display_name

                        trip = {
                            'tripId': item.get('tripId'),
                            'vehicleId': vid,
                            'vin': vin,
                            'startTime': item.get('startTime'),
                            'endTime': item.get('endTime', item.get('completedAt')),
                            'duration': (item.get('durationMs', 0) / 1000 / 60) if item.get('durationMs') else 0,  # Convert ms to minutes
                            'distance': item.get('totalDistance', item.get('distance', 0)),
                            'startLocation': item.get('startLocation', {}),
                            'endLocation': item.get('endLocation', {}),
                            'maxSpeed': item.get('maxSpeed', 0),
                            'avgSpeed': item.get('averageSpeed', item.get('avgSpeed', 0)),
                            'fuelConsumption': item.get('currentFuelLevel', item.get('fuelConsumption', 0)),
                            'driverScore': item.get('driverScore', 0),
                            'driverName': dname,
                            'assignedDriver': dname,
                        }
                        trips.append(trip)
                    
                    # Define decimal handler
                    def decimal_default(obj):
                        from decimal import Decimal
                        if isinstance(obj, Decimal):
                            return int(obj) if obj % 1 == 0 else float(obj)
                        raise TypeError
                    
                    return {
                        'statusCode': 200,
                        'headers': cors_headers,
                        'body': json.dumps({
                            'trips': trips,
                            'totalCount': total_count,
                            'page': page,
                            'limit': limit
                        }, default=decimal_default)
                    }
                except Exception as e:
                    return {
                        'statusCode': 500,
                        'headers': cors_headers,
                        'body': json.dumps({'error': str(e)})
                    }
            else:
                # Regular driver GET endpoint
                driver_id = path.split('/')[-1]
            try:
                drivers_table = dynamodb.Table(os.environ.get('DRIVERS_TABLE_NAME'))
                response = drivers_table.get_item(Key={'driverId': driver_id})
                
                if 'Item' not in response:
                    return {
                        'statusCode': 404,
                        'headers': cors_headers,
                        'body': json.dumps({'error': f'Driver {driver_id} not found'})
                    }
                
                driver = response['Item']
                
                # Fleet scoping: non-admin can only see drivers in their fleets
                denied = _check_fleet_access(driver.get('fleetId'))
                if denied: return denied

                # -----------------------------------------------------------------
                # Derived safetyScore (2026-05-05). See sibling logic in
                # vsa-prod-api-drivers-me handler.py — same formula kept
                # in sync so CMS and iOS show the same number.
                #
                #   weighted = HIGH*3 + MEDIUM*2 + LOW*1
                #   rate     = weighted / max(1, miles) * 1000
                #   score    = max(0, min(100, 100 - rate * 15))
                #
                # Scope: the driver's currently-assigned vehicle's
                # all-time safety events (paginated Query on the
                # vehicleId-timestamp-index GSI — no new GSI required).
                # Using lifetime events against lifetime miles keeps
                # the numerator and denominator on the same scale.
                # When assignedVehicleId is missing, or miles are below
                # _MIN_MILES_FOR_SCORE (500), we leave the seeded
                # value alone and tag safetyScoreSource='seeded' so
                # the UI knows the number isn't derived.
                # -----------------------------------------------------------------
                try:
                    _assigned_vid = driver.get('assignedVehicleId')
                    _miles_raw = driver.get('totalMiles')
                    from decimal import Decimal as _Dec
                    _miles = float(_miles_raw) if isinstance(_miles_raw, _Dec) else (float(_miles_raw) if _miles_raw is not None else 0.0)
                    if _assigned_vid and _miles >= 500:
                        _se_table_name = os.environ.get('SAFETY_EVENTS_TABLE_NAME', 'cms-prod-storage-safety-events')
                        _se_table = dynamodb.Table(_se_table_name)
                        _se_resp = _se_table.query(
                            IndexName='vehicleId-timestamp-index',
                            KeyConditionExpression='vehicleId = :v',
                            ExpressionAttributeValues={':v': _assigned_vid},
                            ProjectionExpression='severity',
                        )
                        _se_items = _se_resp.get('Items', [])
                        while 'LastEvaluatedKey' in _se_resp:
                            _se_resp = _se_table.query(
                                IndexName='vehicleId-timestamp-index',
                                KeyConditionExpression='vehicleId = :v',
                                ExpressionAttributeValues={':v': _assigned_vid},
                                ProjectionExpression='severity',
                                ExclusiveStartKey=_se_resp['LastEvaluatedKey'],
                            )
                            _se_items.extend(_se_resp.get('Items', []))
                        # Normalise severity variants. Some legacy rows
                        # store numeric severities ("1"/"2"/"3") instead
                        # of "LOW"/"MEDIUM"/"HIGH"; fold them in so they
                        # don't get silently dropped from the sum.
                        from collections import Counter as _Counter
                        def _norm_sev(raw):
                            s = (raw or '').upper() if isinstance(raw, str) else ''
                            return {'1':'LOW','2':'MEDIUM','3':'HIGH'}.get(s, s)
                        _sev = _Counter(_norm_sev(it.get('severity')) for it in _se_items)
                        _weighted = _sev.get('HIGH',0)*3 + _sev.get('MEDIUM',0)*2 + _sev.get('LOW',0)*1
                        _rate = _weighted / max(1.0, _miles) * 1000.0
                        _score = max(0, min(100, int(round(100 - _rate * 15))))
                        driver['safetyScore'] = _score
                        driver['safetyScoreSource'] = 'events-derived-2026-05-05'
                        print(f'safetyScore derived for {driver_id}: score={_score} events={len(_se_items)} weighted={_weighted} miles={_miles} rate={_rate:.2f}')
                    else:
                        driver['safetyScoreSource'] = 'seeded'
                        print(f'safetyScore fallback to seeded for {driver_id}: miles={_miles} assigned={_assigned_vid}')
                except Exception as _sse:
                    # Never fail the endpoint on a scoring error — keep the
                    # seeded value. Log so operators can spot index/permissions
                    # issues.
                    driver['safetyScoreSource'] = 'seeded'
                    print(f'safetyScore derivation failed for {driver_id}: {_sse}')

                def decimal_default(obj):
                    from decimal import Decimal
                    if isinstance(obj, Decimal):
                        return int(obj) if obj % 1 == 0 else float(obj)
                    raise TypeError
                
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({'driver': driver}, default=decimal_default)
                }
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': str(e)})
                }
        
        if path.startswith('/api/v1/drivers/') and method == 'PUT':
            denied = _deny_viewer()
            if denied: return denied
            driver_id = path.split('/')[-1]
            try:
                body = json.loads(event.get('body', '{}'))
                entry = body.get('entry', body)

                # Server-side `status` enum validation on update (added
                # 2026-05-29 per spec 2026-05-29-staging-drivers-simulator-
                # cognito-parity Decision 6). Validate only-if-present —
                # on PUT, omitting `status` leaves the existing value
                # unchanged (preserving previous behavior).
                _VALID_DRIVER_STATUSES = ('active', 'on_leave', 'terminated')
                if 'status' in entry and entry.get('status') not in _VALID_DRIVER_STATUSES:
                    return {
                        'statusCode': 400,
                        'headers': cors_headers,
                        'body': json.dumps({
                            'error': 'status field is required, valid values: active|on_leave|terminated'
                        })
                    }

                drivers_table = dynamodb.Table(os.environ.get('DRIVERS_TABLE_NAME'))
                
                # Check if driver exists
                response = drivers_table.get_item(Key={'driverId': driver_id})
                if 'Item' not in response:
                    return {
                        'statusCode': 404,
                        'headers': cors_headers,
                        'body': json.dumps({'error': f'Driver {driver_id} not found'})
                    }
                
                # Fleet scoping
                denied = _check_fleet_access(response['Item'].get('fleetId'))
                if denied: return denied
                # A scoped operator may move a driver only INTO one of their own
                # fleets (security review c1 W1, issue 2026-12-15-remote-command-
                # authz-gaps): before, `entry['fleetId']` was never scope-checked, so
                # an operator of fleet A could move a driver to fleet B with a fleet-B
                # car, and that driver could then command it. Unscoped callers pass.
                # Driver-self can't send fleetId (`_driver_self_guard`). Only a CHANGE is
                # checked: the web UI's edit form resends the driver's current fleetId
                # ('' for a fleetless driver) with every save.
                _current_driver_fleet = response['Item'].get('fleetId') or ''
                if (not is_driver_self and 'fleetId' in entry
                        and (entry.get('fleetId') or '') != _current_driver_fleet):
                    denied = _deny_fleet_move_out_of_scope(entry.get('fleetId'))
                    if denied: return denied

                # -----------------------------------------------------------------
                # assignedVehicleId validation
                #
                # Accepted in the body to (re)assign the driver to a vehicle.
                # Empty string / None → unassign (REMOVE the attribute + clear the
                # mirrored Cognito custom:vehicleId).
                #
                # Validation when assigning a vehicle:
                #   1. Vehicle must exist in the vehicles table.
                #   2. If BOTH the driver and the vehicle have a fleetId, they
                #      must match. Cross-fleet lends are rejected (start strict;
                #      loosen later if it bites). When the driver has no fleetId
                #      (most seeded rows don't), we skip the check — assigning
                #      a vehicle often IS the first time a driver gets a fleet.
                # -----------------------------------------------------------------
                assigned_vehicle_id_in_body = 'assignedVehicleId' in entry
                new_vehicle_id = (entry.get('assignedVehicleId') or '').strip() if assigned_vehicle_id_in_body else None
                is_unassign = assigned_vehicle_id_in_body and not new_vehicle_id

                vehicle_fleet_id_from_new = None  # captured if we looked it up
                if assigned_vehicle_id_in_body and not is_unassign:
                    vehicles_table = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
                    vresp = vehicles_table.get_item(Key={'vehicleId': new_vehicle_id})
                    vitem = vresp.get('Item')
                    _own_fleet_only = {
                        'statusCode': 403,
                        'headers': cors_headers,
                        'body': json.dumps({
                            'error': 'Drivers may only assign themselves a vehicle in their own fleet.'
                        }),
                    }
                    if not vitem:
                        if is_driver_self:
                            # Same refusal as a car outside the driver's fleet, so a
                            # driver can't probe which vehicle ids (often VINs) exist
                            # (security review c1 suggestion).
                            return _own_fleet_only
                        # A scoped operator gets the out-of-scope 403 for a missing car
                        # too (review c2): `_deny_vehicle_out_of_scope(None)` is a 403
                        # for scoped callers and None for unscoped ones.
                        denied = _deny_vehicle_out_of_scope(None)
                        if denied: return denied
                        return {
                            'statusCode': 400,
                            'headers': cors_headers,
                            'body': json.dumps({'error': f'Vehicle {new_vehicle_id} not found'})
                        }
                    # A scoped operator may assign only a car in one of their fleets
                    # (security review c1 W1): the car was never scope-checked here, so
                    # a fleetless car or one in another fleet could be handed to a
                    # driver, who could then command it. Unscoped callers pass.
                    if not is_driver_self:
                        denied = _deny_vehicle_out_of_scope(vitem)
                        if denied: return denied
                    vehicle_fleet_id_from_new = vitem.get('fleetId')
                    # Driver-self (issue 2026-12-15-remote-command-authz-gaps gap 2):
                    # the vehicle must be ENROLLED in the driver's own fleet. The
                    # both-sides-have-a-fleetId rule below skipped the check for a
                    # car in no fleet, so a driver could claim any fleetless car and
                    # then command it (the commands Lambda authorizes a driver on
                    # assignedVehicleId alone). Enrollment, not the vehicles row's
                    # fleetId, because enrollment is what the commands Lambda and the
                    # claim picker scope by. A read error is a refusal.
                    if is_driver_self:
                        driver_row_fleet = (response['Item'].get('fleetId') or '').strip()
                        enrolled = False
                        if driver_row_fleet:
                            enrolled = 'Item' in dynamodb.Table(
                                os.environ.get('FLEET_ENROLLMENT_TABLE_NAME')
                            ).get_item(
                                Key={'PK': f'FLEET#{driver_row_fleet}', 'SK': f'VEHICLE#{new_vehicle_id}'},
                                ProjectionExpression='PK',
                            )
                        # MUTANT target (fleetless car admitted): `if False:` here.
                        if not enrolled:
                            return _own_fleet_only
                    # Compare against the POST-update driver fleetId: if the
                    # caller is also changing fleetId in this same PUT
                    # (e.g. moving the driver to a new fleet and giving them
                    # a vehicle in that fleet atomically), honor their
                    # intent rather than the pre-update value.
                    effective_driver_fleet_id = (
                        entry['fleetId'] if 'fleetId' in entry else response['Item'].get('fleetId')
                    )
                    if (
                        effective_driver_fleet_id
                        and vehicle_fleet_id_from_new
                        and effective_driver_fleet_id != vehicle_fleet_id_from_new
                    ):
                        return {
                            'statusCode': 400,
                            'headers': cors_headers,
                            'body': json.dumps({
                                'error': (
                                    f'Vehicle {new_vehicle_id} belongs to fleet '
                                    f'{vehicle_fleet_id_from_new}, but driver '
                                    f'{driver_id} is in fleet {effective_driver_fleet_id}. '
                                    f'Cross-fleet assignments are not allowed.'
                                )
                            })
                        }

                # Update driver
                # -----------------------------------------------------------------
                # Enforce the "1 driver per vehicle at a time" invariant.
                # Added 2026-05-04. Prior to this, the PUT /api/v1/drivers/{id}
                # endpoint would happily assign `new_vehicle_id` to this driver
                # even if another driver's row still carried the same
                # `assignedVehicleId`. That produced the state where
                # /vehicles/{id}/context (which scans drivers by
                # assignedVehicleId) could return a non-deterministic driver
                # and where CMS and iOS would disagree about who "owns" the
                # vehicle. The fix: before writing the new assignment, find
                # every other driver who currently points at the target
                # vehicle and clear their assignedVehicleId + Cognito mirror
                # atomically. A failed lookup or displacement aborts the
                # primary assignment with 503 (gap 4 below): a holder left
                # behind would keep commanding the car.
                #
                # This only runs when the caller is actually (re)assigning a
                # vehicle (not on plain profile updates and not on unassign).
                # A driver un-assigning themselves doesn't create conflicts.
                displaced_drivers: list[str] = []
                if assigned_vehicle_id_in_body and not is_unassign and new_vehicle_id:
                    # Import under a local alias: other branches of this giant
                    # handler do their own `from boto3.dynamodb.conditions import
                    # Attr/Key`, which makes those names local throughout the
                    # function and raises UnboundLocalError here (which runs
                    # before those branches). See PEP 3104 / function scope rules.
                    from boto3.dynamodb.conditions import Key as _Key
                    # Issue 2026-12-15-remote-command-authz-gaps gap 4: this was one
                    # filtered Scan with no LastEvaluatedKey loop (the drivers table
                    # is several 1 MB pages, so holders past page 1 were never found),
                    # a scan error became "no holders", and a failed displacement was
                    # skipped while the new assignment was still written. A holder
                    # left behind keeps assignedVehicleId and, because the commands
                    # Lambda reads only the caller's own row, keeps commanding the
                    # car. Now: every page of the assignedVehicleId-index (KEYS_ONLY,
                    # so driverId only), and ANY lookup or displacement failure aborts
                    # with 503 BEFORE the new assignment is written. Holders already
                    # displaced stay displaced; the car is then unassigned, which is
                    # the safe side. The Cognito mirror clear stays best-effort: the
                    # commands Lambda reads the table, not the token claim.
                    prior_ids: list[str] = []
                    try:
                        q_kwargs = {
                            'IndexName': 'assignedVehicleId-index',
                            'KeyConditionExpression': _Key('assignedVehicleId').eq(new_vehicle_id),
                        }
                        while True:
                            page = drivers_table.query(**q_kwargs)
                            prior_ids.extend(
                                i['driverId'] for i in page.get('Items', [])
                                if i.get('driverId') and i['driverId'] != driver_id
                            )
                            # MUTANT target (first page only): `break` unconditionally.
                            if not page.get('LastEvaluatedKey'):
                                break
                            q_kwargs['ExclusiveStartKey'] = page['LastEvaluatedKey']
                    except Exception as e:
                        print(f'driver-assign: prior-holder lookup failed for vehicle={new_vehicle_id}: {e}; refusing')
                        # MUTANT target (swallow): `prior_ids = []` instead of returning.
                        return {
                            'statusCode': 503,
                            'headers': cors_headers,
                            'body': json.dumps({
                                'error': 'Could not check the vehicle\'s current driver; assignment not changed. Retry.'
                            }),
                        }

                    now_iso = datetime.utcnow().isoformat()
                    for prior_id in prior_ids:
                        try:
                            displaced = drivers_table.update_item(
                                Key={'driverId': prior_id},
                                UpdateExpression=(
                                    'SET unassignedFromVehicleId = :v, '
                                    'unassignedAt = :t, unassignedReason = :r '
                                    'REMOVE assignedVehicleId'
                                ),
                                # Only if the row still holds THIS car: the index is
                                # eventually consistent, so a stale hit must neither
                                # remove a newer assignment to another car nor create
                                # a stub row for a just-deleted driver.
                                ConditionExpression='assignedVehicleId = :v',
                                ExpressionAttributeValues={
                                    ':v': new_vehicle_id,
                                    ':t': now_iso,
                                    ':r': f'displaced by assignment to {driver_id}',
                                },
                                ReturnValues='ALL_OLD',
                            )
                            displaced_drivers.append(prior_id)
                        except Exception as e:
                            if (getattr(e, 'response', None) or {}).get('Error', {}).get('Code') == 'ConditionalCheckFailedException':
                                # Already not holding this car: nothing to displace.
                                continue
                            print(f'driver-assign: failed to displace prior holder {prior_id} from {new_vehicle_id}: {e}; refusing')
                            # MUTANT target (skip): `continue` instead of returning.
                            return {
                                'statusCode': 503,
                                'headers': cors_headers,
                                'body': json.dumps({
                                    'error': 'Could not unassign the vehicle\'s current driver; assignment not changed. Retry.',
                                    'displacedDrivers': displaced_drivers,
                                }),
                            }
                        prior_email = (displaced.get('Attributes') or {}).get('email')

                        # Clear the prior holder's Cognito custom:vehicleId
                        # so their iOS app, on next sign-in, doesn't still
                        # claim the vehicle. Best-effort — failures here do
                        # not fail the primary request.
                        if vsa_pool_id and prior_email:
                            try:
                                cognito_client.admin_update_user_attributes(
                                    UserPoolId=vsa_pool_id,
                                    Username=prior_email,
                                    UserAttributes=[{'Name': 'custom:vehicleId', 'Value': ''}],
                                )
                            except Exception as e:  # noqa: BLE001
                                print(f'driver-assign: could not clear Cognito mirror for displaced driver {prior_id}/{prior_email}: {e}')

                update_expression = 'SET updatedAt = :updated_at'
                expression_values = {':updated_at': datetime.utcnow().isoformat()}
                remove_attrs = []  # attributes to REMOVE (for unassign)
                
                if 'firstName' in entry:
                    update_expression += ', firstName = :first_name'
                    expression_values[':first_name'] = entry['firstName']
                if 'lastName' in entry:
                    update_expression += ', lastName = :last_name'
                    expression_values[':last_name'] = entry['lastName']
                if 'email' in entry:
                    update_expression += ', email = :email'
                    expression_values[':email'] = entry['email']
                if 'phone' in entry:
                    update_expression += ', phone = :phone'
                    expression_values[':phone'] = entry['phone']
                if 'licenseNumber' in entry:
                    update_expression += ', licenseNumber = :license_number'
                    expression_values[':license_number'] = entry['licenseNumber']
                if 'licenseExpiry' in entry:
                    update_expression += ', licenseExpiry = :license_expiry'
                    expression_values[':license_expiry'] = entry['licenseExpiry']
                if 'status' in entry:
                    update_expression += ', #status = :status'
                    expression_values[':status'] = entry['status']
                if 'fleetId' in entry:
                    update_expression += ', fleetId = :fleet_id'
                    expression_values[':fleet_id'] = entry['fleetId']
                # assignedVehicleId: SET on assign, REMOVE on unassign. Also
                # backfill fleetId from the vehicle if the driver didn't have
                # one — otherwise subsequent fleet-scoped reads filter this
                # driver out.
                if assigned_vehicle_id_in_body:
                    if is_unassign:
                        remove_attrs.append('assignedVehicleId')
                    else:
                        update_expression += ', assignedVehicleId = :assigned_vehicle_id'
                        expression_values[':assigned_vehicle_id'] = new_vehicle_id
                        if (
                            vehicle_fleet_id_from_new
                            and not response['Item'].get('fleetId')
                            and 'fleetId' not in entry
                        ):
                            update_expression += ', fleetId = :fleet_id_from_vehicle'
                            expression_values[':fleet_id_from_vehicle'] = vehicle_fleet_id_from_new

                if remove_attrs:
                    update_expression += ' REMOVE ' + ', '.join(remove_attrs)

                expression_names = {}
                if 'status' in entry:
                    expression_names['#status'] = 'status'
                
                update_kwargs = {
                    'Key': {'driverId': driver_id},
                    'UpdateExpression': update_expression,
                    'ExpressionAttributeValues': expression_values,
                    'ReturnValues': 'ALL_NEW'
                }
                
                if expression_names:
                    update_kwargs['ExpressionAttributeNames'] = expression_names
                
                response = drivers_table.update_item(**update_kwargs)

                # Mirror assignedVehicleId to the driver's VSA Cognito user so
                # the iOS app sees the new vehicle on the next sign-in. The
                # mirror is best-effort: a failure here shouldn't fail the
                # whole request since the drivers-table write already landed
                # and /drivers/me (which iOS uses authoritatively) will still
                # return the new vehicle.
                cognito_mirror_note = None
                if assigned_vehicle_id_in_body and vsa_pool_id:
                    email = _driver_email_from_id(driver_id)
                    if email:
                        try:
                            if is_unassign:
                                # Empty string clears the attribute for this user.
                                cognito_client.admin_update_user_attributes(
                                    UserPoolId=vsa_pool_id,
                                    Username=email,
                                    UserAttributes=[{'Name': 'custom:vehicleId', 'Value': ''}],
                                )
                            else:
                                cognito_client.admin_update_user_attributes(
                                    UserPoolId=vsa_pool_id,
                                    Username=email,
                                    UserAttributes=[{'Name': 'custom:vehicleId', 'Value': new_vehicle_id}],
                                )
                        except cognito_client.exceptions.UserNotFoundException:
                            cognito_mirror_note = f'No VSA Cognito user for {email}; iOS sign-in will use the drivers-table value directly.'
                        except Exception as e:  # noqa: BLE001
                            cognito_mirror_note = f'Failed to mirror assignment to Cognito: {e}'
                    else:
                        cognito_mirror_note = f'Could not resolve email for driver {driver_id}; Cognito mirror skipped.'

                def decimal_default(obj):
                    from decimal import Decimal
                    if isinstance(obj, Decimal):
                        return int(obj) if obj % 1 == 0 else float(obj)
                    raise TypeError

                resp_body = {'driver': response['Attributes']}
                if cognito_mirror_note:
                    resp_body['cognitoMirrorNote'] = cognito_mirror_note
                # Surface any displaced prior holders so the UI can render a
                # note like "Also un-assigned DRV-0001 from this vehicle."
                # Empty list is omitted from the response for backward
                # compatibility with clients that don't expect the field.
                if displaced_drivers:
                    resp_body['displacedDrivers'] = displaced_drivers

                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps(resp_body, default=decimal_default)
                }
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': str(e)})
                }
        
        if path.startswith('/api/v1/drivers/') and method == 'DELETE':
            denied = _deny_viewer()
            if denied: return denied
            driver_id = path.split('/')[-1]
            try:
                drivers_table = dynamodb.Table(os.environ.get('DRIVERS_TABLE_NAME'))
                
                # Check if driver exists
                response = drivers_table.get_item(Key={'driverId': driver_id})
                if 'Item' not in response:
                    return {
                        'statusCode': 404,
                        'headers': cors_headers,
                        'body': json.dumps({'error': f'Driver {driver_id} not found'})
                    }
                
                # Fleet scoping
                denied = _check_fleet_access(response['Item'].get('fleetId'))
                if denied: return denied
                
                # Delete the driver
                drivers_table.delete_item(Key={'driverId': driver_id})
                
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({'message': f'Driver {driver_id} deleted successfully'})
                }
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': str(e)})
                }
        
        # Handle trips by driver endpoint
        # Fleet-wide trips list. The driver-specific handler below intercepts
        # requests with ?driverId=..., so this only fires for general fleet
        # queries (paginated trips page, vehicle-specific via ?vehicle_id=).
        if path == '/api/v1/trips' and method == 'GET' and 'driverId' not in query_params:
            # Fleet scope (issues/2026-10-04-trips-list-no-fleet-scope) and the
            # fleet-keyed index (ADP spec 2026-10-04-cms-adp-convergence-stage2, S6).
            #   - `?vehicleId=`: a scoped caller must hold the vehicle's fleet
            #     (`_deny_vehicle_out_of_scope`, as /dtcs); that vehicle's trips,
            #     newest first, on vehicleId-startTime-index.
            #   - no vehicle, scoped caller with ONE fleet: one query per request
            #     on fleetId-startTime-index; the cursor is its LastEvaluatedKey.
            #   - no vehicle, scoped caller with several fleets, and unscoped
            #     callers over every fleet in the fleets table: one merged list,
            #     a seek merge over the fleet index (trips_list).
            #   - scoped callers keep only trips whose vehicleId is a vehicle row
            #     in their fleets: a stamp left stale by a move hides the trip
            #     and never shows it to another fleet. Unscoped callers are not
            #     filtered; a trip with no stamp is on its vehicle's page only.
            # The page kind is fixed from the claims before any read. A cursor of
            # the wrong kind, or a malformed one, is a 400; no trips scan anywhere.
            vehicle_id_filter = query_params.get('vehicle_id') or query_params.get('vehicleId')
            last_key_raw = query_params.get('last_key')
            _fleets_tl = sorted(set(user_fleet_ids))
            if vehicle_id_filter:
                _page_tl = 'vehicle'
            elif has_unscoped_access:
                _page_tl = 'all_fleets'
            elif len(_fleets_tl) == 1:
                _page_tl = 'fleet'
            else:
                _page_tl = 'fleets'  # no fleets at all: an empty page, no reads
            seek_after, fleet_start = None, None
            try:
                limit = trips_list.parse_limit(query_params.get('limit'))
            except ValueError:
                return {'statusCode': 400, 'headers': cors_headers,
                        'body': json.dumps({'error': 'limit must be an integer'})}
            try:
                if _page_tl == 'fleet':
                    fleet_start = trips_list.parse_fleet_cursor(last_key_raw, _fleets_tl[0])
                else:
                    seek_after = trips_list.parse_seek_cursor(last_key_raw)
            except ValueError as e:
                # The messages are trips_list's own, never the caller's input.
                return {'statusCode': 400, 'headers': cors_headers,
                        'body': json.dumps({'error': f'Invalid last_key: {e}'})}
            try:
                if vehicle_id_filter and not has_unscoped_access:
                    _vehicle_tl = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME')).get_item(
                        Key={'vehicleId': vehicle_id_filter}).get('Item')
                    denied = _deny_vehicle_out_of_scope(_vehicle_tl)
                    if denied:
                        return denied
                stage = os.environ.get('DEPLOYMENT_STAGE', 'prod')
                trips_table = dynamodb.Table(os.environ.get('TRIPS_TABLE_NAME', f'cms-{stage}-storage-trips'))

                # Strip heavy route/routeGeometry from list - only return on per-trip detail.
                # fleetId-startTime-index projects ALL attributes (storage_stack.py),
                # so this list can name any trip attribute.
                projection = (
                    'tripId, vehicleId, fleetId, driverId, driverName, vin, '
                    'startTime, endTime, startTimeISO, endTimeISO, '
                    '#ts, createdAt, durationMs, #du, distance, totalDistance, '
                    'averageSpeed, maxSpeed, fuelConsumed, driverScore, '
                    'safetyEventsCount, tripType, #st, attributes, realRoute, '
                    'startLocation, endLocation'
                )
                expr_names = {'#ts': 'timestamp', '#du': 'duration', '#st': 'status'}

                if _page_tl == 'vehicle':
                    items, has_more, next_key = trips_list.newest_first_page(
                        trips_table, {vehicle_id_filter}, limit, after=seek_after,
                        projection=projection, names=expr_names)
                elif _page_tl == 'all_fleets':
                    _all_fleets_tl = set()
                    _fleets_scan_tl = {'ProjectionExpression': 'fleetId'}
                    _fleets_table_tl = dynamodb.Table(os.environ.get('FLEETS_TABLE_NAME'))
                    while True:
                        _fresp_tl = _fleets_table_tl.scan(**_fleets_scan_tl)
                        _all_fleets_tl.update(
                            f['fleetId'] for f in _fresp_tl.get('Items', [])
                            if isinstance(f.get('fleetId'), str) and f['fleetId'])
                        if 'LastEvaluatedKey' not in _fresp_tl:
                            break
                        _fleets_scan_tl['ExclusiveStartKey'] = _fresp_tl['LastEvaluatedKey']
                    items, has_more, next_key = trips_list.fleets_newest_first_page(
                        trips_table, _all_fleets_tl, limit, after=seek_after,
                        projection=projection, names=expr_names)
                else:
                    # The vehicle-row filter: vehicles whose row names one of the
                    # caller's fleets (the same set /alerts and /dtcs scope by).
                    _allowed_tl = _scoped_vehicle_ids()
                    def _keep_tl(item):
                        return item.get('vehicleId') in _allowed_tl
                    if not _allowed_tl:
                        # Nothing can be kept, so nothing is read.
                        items, has_more, next_key = [], False, None
                    elif _page_tl == 'fleet':
                        items, has_more, next_key = trips_list.single_fleet_page(
                            trips_table, _fleets_tl[0], limit, start_key=fleet_start,
                            keep=_keep_tl, projection=projection, names=expr_names)
                    else:
                        items, has_more, next_key = trips_list.fleets_newest_first_page(
                            trips_table, _fleets_tl, limit, after=seek_after, keep=_keep_tl,
                            projection=projection, names=expr_names)

                body = {
                    'trips': items,
                    'count': len(items),
                    'hasMore': has_more,
                    'lastKey': next_key,
                }
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps(body, default=str),
                }
            except trips_list.ReadBudgetExceeded:
                # Many trips stamped with a fleet their vehicle has left (a move that
                # skipped the restamp). A 503 rather than a short page or a timeout.
                return {
                    'statusCode': 503,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'error': 'The trip list read too far past trips filtered out by '
                                 'fleet; restamp trip fleet ids '
                                 '(deployment/scripts/restamp_trip_fleet_ids.py).',
                        'reason': 'read_budget',
                    }),
                }
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': str(e)})
                }

        if path == '/api/v1/trips' and method == 'GET' and 'driverId' in query_params:
            driver_id = query_params.get('driverId')
            if not driver_id:
                return {'statusCode': 400, 'headers': cors_headers,
                        'body': json.dumps({'error': 'Invalid request: driverId must not be empty'})}
            # One page of the driver's trips, newest first, from `driverId-index`,
            # with a cursor (cms-adp-convergence-stage2 task 2.2). Before, this was
            # a table Scan with a FilterExpression and `Limit`: DynamoDB applies
            # `Limit` before the filter, so the page held whichever of the first
            # `limit` rows scanned happened to be this driver's, in no order.
            try:
                limit = trips_list.parse_limit(query_params.get('limit'),
                                               default=trips_list.DRIVER_DEFAULT_LIMIT)
                start_key = trips_list.parse_driver_cursor(query_params.get('last_key'), driver_id)
            except ValueError as e:
                return {'statusCode': 400, 'headers': cors_headers,
                        'body': json.dumps({'error': f'Invalid request: {e}'})}
            
            try:
                # Verify driver belongs to user's fleet. A missing driver or a
                # driver with no fleetId is refused too, as on
                # /api/v1/safety-events?driverId=: the trips are read by driverId
                # alone, so only the driver row can prove the scope. Before, a
                # scoped caller naming a driver with no row got past this check.
                # issues/2026-10-05-trips-driver-filter-and-alert-status
                if not has_unscoped_access:
                    drivers_table = dynamodb.Table(os.environ.get('DRIVERS_TABLE_NAME'))
                    dr = drivers_table.get_item(Key={'driverId': driver_id})
                    _driver_fleet_tr = (dr.get('Item') or {}).get('fleetId')
                    if not _driver_fleet_tr:
                        return {'statusCode': 403, 'headers': cors_headers,
                                'body': json.dumps({'error': 'Access denied to this fleet'})}
                    denied = _check_fleet_access(_driver_fleet_tr)
                    if denied: return denied

                trips_table = dynamodb.Table(os.environ.get('TRIPS_TABLE_NAME'))
                
                _query_dt = {
                    'IndexName': trips_list.TRIPS_BY_DRIVER_INDEX,
                    'KeyConditionExpression': 'driverId = :driverId',
                    'ExpressionAttributeValues': {':driverId': driver_id},
                    'ScanIndexForward': False,
                    'Limit': limit,
                }
                if start_key:
                    _query_dt['ExclusiveStartKey'] = start_key
                response = trips_table.query(**_query_dt)
                
                trips = []
                _vin_dt = {}  # one vehicle lookup per distinct vehicle on the page
                for item in response.get('Items', []):
                    # Get VIN from vehicles table
                    vehicle_id = item.get('vehicleId')
                    if vehicle_id not in _vin_dt:
                        _vin_dt[vehicle_id] = vehicle_id  # Default to vehicleId if VIN not found
                        try:
                            vehicles_table = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
                            vehicle_response = vehicles_table.get_item(Key={'vehicleId': vehicle_id})
                            if 'Item' in vehicle_response:
                                _vin_dt[vehicle_id] = vehicle_response['Item'].get('vin', vehicle_id)
                        except:
                            pass  # Use vehicleId as fallback
                    vin = _vin_dt[vehicle_id]
                    
                    # Convert DynamoDB format to API format
                    trip = {
                        'tripId': item.get('tripId'),
                        'vehicleId': vehicle_id,
                        'vin': vin,
                        'startTime': int(item.get('startTime', 0)),
                        'endTime': int(item.get('endTime', 0)),
                        'duration': float(item.get('durationMs', 0)) / 60000,  # Convert ms to minutes
                        'distance': float(item.get('totalDistance', 0)),
                        'startLocation': {
                            'latitude': float(item.get('route', [{}])[0].get('lat', 0)) if item.get('route') else 0,
                            'longitude': float(item.get('route', [{}])[0].get('lng', 0)) if item.get('route') else 0
                        },
                        'endLocation': {
                            'latitude': float(item.get('lat', 0)),
                            'longitude': float(item.get('lng', 0))
                        },
                        'maxSpeed': float(item.get('maxSpeed', 0)),
                        'avgSpeed': float(item.get('averageSpeed', 0)),
                        'fuelConsumption': float(item.get('currentFuelLevel', 0)),
                        'driverScore': float(item.get('driverScore', 0)),
                        'driverName': item.get('driverName', 'Unknown Driver'),
                        'assignedDriver': item.get('driverName', 'Unknown Driver')  # Fallback field
                    }
                    trips.append(trip)
                
                _lek_dt = response.get('LastEvaluatedKey')
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'trips': trips,
                        # The page's size, as before; there is no driver-wide total.
                        'totalCount': len(trips),
                        'count': len(trips),
                        'hasMore': bool(_lek_dt),
                        'lastKey': trips_list.encode_driver_cursor(_lek_dt) if _lek_dt else None,
                    })
                }
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': str(e)})
                }
        
        # Handle safety events by driver endpoint
        if path == '/api/v1/safety-events' and method == 'GET' and 'driverId' in query_params:
            driver_id = query_params.get('driverId')
            if not driver_id:
                return {'statusCode': 400, 'headers': cors_headers,
                        'body': json.dumps({'error': 'Invalid request: driverId must not be empty'})}
            limit = min(int(query_params.get('limit', 100)), 1000)
            
            try:
                # Verify driver belongs to user's fleet. A missing driver or a
                # driver with no fleetId is refused too: the events are read by
                # driverId alone, so only the driver row can prove the scope.
                # issues/2026-10-01-fleet-scope-second-pass
                if not has_unscoped_access:
                    drivers_table = dynamodb.Table(os.environ.get('DRIVERS_TABLE_NAME'))
                    dr = drivers_table.get_item(Key={'driverId': driver_id})
                    _driver_fleet = (dr.get('Item') or {}).get('fleetId')
                    if not _driver_fleet:
                        return {'statusCode': 403, 'headers': cors_headers,
                                'body': json.dumps({'error': 'Access denied to this fleet'})}
                    denied = _check_fleet_access(_driver_fleet)
                    if denied: return denied

                safety_table = dynamodb.Table(os.environ.get('SAFETY_EVENTS_TABLE_NAME'))
                
                # Query the driverId-index GSI. Previously this was a scan
                # with FilterExpression + Limit=100, which only looked at
                # the first 100 scanned items — drivers whose events landed
                # later in the scan order appeared to have zero events.
                # Now we get accurate counts regardless of event-table size.
                #
                # Two queries:
                #   1. A Select=COUNT query (cheap, paginated internally) to get
                #      the true total so the UI can render "Showing N of M".
                #   2. A regular query capped at `limit` for the page of events
                #      we'll return to the caller.
                total_count = 0
                count_token = None
                while True:
                    count_kwargs = {
                        'IndexName': 'driverId-index',
                        'KeyConditionExpression': 'driverId = :driverId',
                        'ExpressionAttributeValues': {':driverId': driver_id},
                        'Select': 'COUNT',
                    }
                    if count_token:
                        count_kwargs['ExclusiveStartKey'] = count_token
                    count_resp = safety_table.query(**count_kwargs)
                    total_count += count_resp.get('Count', 0)
                    count_token = count_resp.get('LastEvaluatedKey')
                    if not count_token:
                        break

                response = safety_table.query(
                    IndexName='driverId-index',
                    KeyConditionExpression='driverId = :driverId',
                    ExpressionAttributeValues={':driverId': driver_id},
                    ScanIndexForward=False,  # newest first
                    Limit=limit,
                )
                
                events = []
                for item in response.get('Items', []):
                    # Convert DynamoDB format to API format
                    event = {
                        'eventId': item.get('eventId'),
                        'tripId': item.get('tripId'),
                        'vehicleId': item.get('vehicleId'),
                        'eventType': item.get('eventType'),
                        'severity': item.get('severity'),
                        'timestamp': int(item.get('timestamp', 0)),
                        'location': {
                            'latitude': float(item.get('lat', 0)),
                            'longitude': float(item.get('lng', 0))
                        },
                        'description': item.get('message', '')
                    }
                    events.append(event)
                
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'events': events,
                        'totalCount': total_count,
                        'returnedCount': len(events),
                    })
                }
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': str(e)})
                }
        
        # Handle dashboard metrics endpoint
        if path == '/api/v1/dashboard/metrics' and method == 'GET':
            # Served from figures the scheduled refresher precomputes per scope
            # (dashboard_aggregates.py; spec 2026-10-04-cms-adp-convergence-stage2
            # D12, task 2.1). Before, every request scanned trips, safety events and
            # maintenance alerts in full, plus vehicles once per fleet: correct, but
            # past API Gateway's 29 s at fleet scale. A missing, stale, malformed or
            # unreadable figure is a 503 with a reason, never a 0. No table is
            # scanned, queried or written here.
            if not has_unscoped_access and not user_fleet_ids:
                # Scoped caller with no fleet membership: they hold nothing.
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'totalVehicles': 0, 'activeVehicles': 0, 'totalFleets': 0,
                        'totalTrips': 0, 'totalMiles': 0,
                        'safetyAlerts': {'total': 0, 'critical': 0, 'high': 0, 'medium': 0, 'low': 0},
                        'maintenanceAlerts': {'total': 0},
                        'fleetUtilization': {'milesPerVehicle': 0},
                        'fleetPerformance': {},
                        'lastUpdated': int(time.time()),
                    }),
                }
            # A scoped caller reads only their own fleets' items, never `all`.
            _scopes_dm = dashboard_aggregates.caller_scopes(has_unscoped_access, user_fleet_ids)
            try:
                _manifest_dm, _items_dm = dashboard_aggregates.read_scopes(
                    dynamodb.Table(os.environ.get('DASHBOARD_METRICS_CACHE_TABLE')),
                    _scopes_dm, time.time())
            except dashboard_aggregates.AggregateUnavailable as e:
                print(f"Dashboard metrics unavailable: {e}")
                return {'statusCode': 503, 'headers': cors_headers,
                        'body': json.dumps(dashboard_aggregates.unavailable_body(e))}
            _sum_dm = dashboard_aggregates.combine(_items_dm)
            _sev_dm = _sum_dm['safety30d']
            if has_unscoped_access:
                _all_dm = _items_dm[dashboard_aggregates.ALL_SCOPE]
                total_fleets = int(_all_dm['totalFleets'])
                fleet_performance = {
                    fid: {'fleetId': fid, 'name': fp['name'],
                          'totalVehicles': int(fp['totalVehicles']),
                          'activeVehicles': int(fp['totalVehicles'])}
                    for fid, fp in _all_dm['fleetPerformance'].items()
                }
            else:
                total_fleets = len(_items_dm)
                fleet_performance = {
                    fid: {'fleetId': fid, 'name': it['fleetName'],
                          'totalVehicles': int(it['totalVehicles']),
                          'activeVehicles': int(it['totalVehicles'])}
                    for fid, it in _items_dm.items()
                }
            total_vehicles = int(_sum_dm['totalVehicles'])
            total_miles = float(_sum_dm['totalMiles'])
            return {
                'statusCode': 200,
                'headers': cors_headers,
                'body': json.dumps({
                    'totalVehicles': total_vehicles,
                    # Kept from the previous route: 0 active shows the total.
                    'activeVehicles': int(_sum_dm['activeVehicles']) or total_vehicles,
                    'totalFleets': total_fleets,
                    'totalTrips': int(_sum_dm['totalTrips']),
                    'totalMiles': round(total_miles, 1),
                    'safetyAlerts': {
                        'total': sum(int(v) for v in _sev_dm.values()),
                        **{s: int(_sev_dm[s]) for s in dashboard_aggregates.SEVERITIES},
                    },
                    'maintenanceAlerts': {'total': int(_sum_dm['maintenanceAlerts'])},
                    'fleetUtilization': {'milesPerVehicle': round(total_miles / max(total_vehicles, 1), 1)},
                    'fleetPerformance': fleet_performance,
                    'generationId': _manifest_dm['generationId'],
                    'computedAt': int(float(_manifest_dm['refreshedAt'])),
                    'lastUpdated': int(float(_manifest_dm['refreshedAt'])),
                }),
            }

        # Handle safety-alerts endpoint with proper fleet filtering
        if (path == '/api/v1/safety-alerts' or path == '//api/v1/safety-alerts') and method == 'GET':
            fleet_id = query_params.get('fleetId')
            # Fleet scope. A scoped caller is served below from their vehicles:
            # the fleet they named (if they hold it) or all of theirs.
            # issues/2026-10-01-fleet-scope-second-pass
            denied = _deny_requested_fleet_out_of_scope(fleet_id)
            if denied:
                return denied
            _scope_fleets_sa = None
            if not has_unscoped_access:
                _scope_fleets_sa = [fleet_id] if fleet_id and fleet_id != 'all' else list(user_fleet_ids)
            time_range = query_params.get('timeRange', '7d')
            # `limit` and `page` must be integers (a bad value was a 500); `page`
            # is 1.._SAFETY_ALERTS_MAX_PAGE. `limit` keeps its cap of 100, and a
            # zero or negative limit still reads as 1.
            # issues/2026-10-18-safety-alerts-time-range-and-severity
            try:
                limit = min(int(query_params.get('limit', 20)), 100)
            except (TypeError, ValueError):
                return {'statusCode': 400, 'headers': cors_headers,
                        'body': json.dumps({'error': 'limit must be an integer'})}
            limit = max(limit, 1)
            try:
                page = int(query_params.get('page', 1))
            except (TypeError, ValueError):
                page = None
            if page is None or page < 1 or page > _SAFETY_ALERTS_MAX_PAGE:
                return {'statusCode': 400, 'headers': cors_headers,
                        'body': json.dumps({'error': f'page must be an integer from 1 to {_SAFETY_ALERTS_MAX_PAGE}'})}
            # Both paths use this window, in epoch MILLISECONDS (the unit every
            # stored `timestamp` and `latestTs` carries); an unknown range reads as 7d.
            _window_ms_sa = {'1h': 60 * 60, '7d': 7 * 24 * 60 * 60,
                             '30d': 30 * 24 * 60 * 60}.get(time_range, 7 * 24 * 60 * 60) * 1000
            _threshold_ms_sa = int(time.time() * 1000) - _window_ms_sa

            # A scoped caller's events come from the vehicleId-timestamp-index,
            # one query per vehicle in their fleets, so the read grows with their
            # own data instead of the table (a full scan took 3.8 s live). Each
            # vehicle contributes its newest events, enough to fill this page
            # plus one (for hasNextPage), following LastEvaluatedKey until it has
            # that many or runs out; so any page is exact and no request reads
            # more than the caller's own events. The window is in epoch ms, the unit
            # stored rows carry; the unscoped scan below applies the same window.
            # (A seconds threshold matched every ms row, so the page ignored
            # timeRange. issues/2026-10-18-safety-alerts-time-range-and-severity.) The response
            # keeps the unscoped path's shape. issues/2026-10-01-safety-alerts-operator-scan
            #
            # Fleet scale: with the latest-event table (one row per vehicle, its
            # newest event time) vehicles are queried newest first and the read
            # stops once the page is filled, so page 1 reads at most limit + 1
            # vehicles instead of all of them. Same rows, same order; falls back
            # to querying every vehicle when the table is not usable. See
            # safety_alerts_scoped.py and the issue's "Fleet scale" section.
            if _scope_fleets_sa is not None:
                try:
                    _ids_sa = _scoped_vehicle_ids(_scope_fleets_sa)
                    # `limit` is already at most 100; a zero or negative limit or
                    # page reads as 1 instead of a 500 or an empty page.
                    _limit_sa = max(limit, 1)
                    _start_sa = (max(page, 1) - 1) * _limit_sa
                    _threshold_sa = _threshold_ms_sa
                    _events_name_sa = os.environ.get('SAFETY_EVENTS_TABLE_NAME')
                    _latest_sa = None
                    if _ids_sa:
                        try:
                            _latest_sa = safety_alerts_scoped.load_latest(
                                dynamodb.Table(safety_alerts_scoped.latest_table_name(_events_name_sa)))
                        except Exception as _latest_err:
                            # Exception type only: DynamoDB error messages can echo keys.
                            print(f"safety-alerts: latest-event table unusable, querying every vehicle: "
                                  f"{type(_latest_err).__name__}")
                    _page_sa, _has_next_sa, _stats_sa = safety_alerts_scoped.read_page(
                        dynamodb.Table(_events_name_sa), _ids_sa, _start_sa, _limit_sa,
                        _threshold_sa, latest=_latest_sa)
                    print(f"safety-alerts scoped read: {json.dumps(_stats_sa, sort_keys=True)}")
                    for alert in _page_sa:
                        _vehicle_id_sa = alert.get('vehicleId', '')
                        alert['vin'] = f"VIN{_vehicle_id_sa.replace('VEH-', '')}" if _vehicle_id_sa.startswith('VEH-') else f"VIN{_vehicle_id_sa}"

                    # Total from refresher: sum safetyCounts[rng] over caller's fleets.
                    _cache_tbl_sa = dynamodb.Table(os.environ.get('DASHBOARD_METRICS_CACHE_TABLE'))
                    _rng_sa = time_range if time_range in dashboard_aggregates.SAFETY_RANGES else '7d'
                    _named_fleet_sa = bool(fleet_id and fleet_id != 'all')
                    _scopes_sa = dashboard_aggregates.caller_scopes(False, _scope_fleets_sa)
                    try:
                        _, _items_sa = dashboard_aggregates.read_scopes(
                            _cache_tbl_sa, _scopes_sa, time.time(),
                            skip_unlisted=not _named_fleet_sa)
                        _total_sa = sum(int(_items_sa[s]['safetyCounts'][_rng_sa]) for s in _items_sa)
                        _tp_sa = max(1, (_total_sa + _limit_sa - 1) // _limit_sa)
                        _unav_sa = None
                    except dashboard_aggregates.AggregateUnavailable as _au_sa:
                        _total_sa = None
                        _tp_sa = None
                        _unav_sa = dashboard_aggregates.unavailable_body(_au_sa)

                    def _decimal_default_sa(obj):
                        from decimal import Decimal
                        if isinstance(obj, Decimal):
                            return int(obj) if obj % 1 == 0 else float(obj)
                        raise TypeError

                    _body_sa = {
                        'alerts': _page_sa,
                        'total': _total_sa,
                        'page': page,
                        'limit': _limit_sa,
                        'totalPages': _tp_sa,
                        'hasNextPage': _has_next_sa,
                        'hasPrevPage': page > 1,
                    }
                    if _unav_sa is not None:
                        _body_sa['totalUnavailable'] = _unav_sa
                    return {
                        'statusCode': 200,
                        'headers': cors_headers,
                        'body': json.dumps(_body_sa, default=_decimal_default_sa)
                    }
                except Exception as e:
                    print(f"Error getting scoped safety events: {str(e)}")
                    return {
                        'statusCode': 500,
                        'headers': cors_headers,
                        'body': json.dumps({'error': f'Failed to fetch safety events: {str(e)}'})
                    }

            # Only unscoped callers reach the table scan below; it does not
            # filter by fleet. Fail closed if a future edit lets a scoped caller
            # through. Test the group predicate, not `_scope_fleets_sa is None`:
            # the guard must not depend on the value the branch above computes.
            # issues/2026-10-01-safety-alerts-operator-scan
            if not has_unscoped_access:
                return {'statusCode': 500, 'headers': cors_headers,
                        'body': json.dumps({'error': 'Failed to fetch safety events: scope not applied'})}
            
            try:
                # Total from refresher: scope = the named fleet or ALL_SCOPE.
                # Legacy safety_events_count_* keys removed; nothing wrote them.
                cache_table = dynamodb.Table(os.environ.get('DASHBOARD_METRICS_CACHE_TABLE'))
                _rng_u = time_range if time_range in dashboard_aggregates.SAFETY_RANGES else '7d'
                _scope_u = (fleet_id
                            if fleet_id and fleet_id != 'all'
                            else dashboard_aggregates.ALL_SCOPE)
                _named_fleet_u = bool(fleet_id and fleet_id != 'all')
                try:
                    _, _items_u = dashboard_aggregates.read_scopes(
                        cache_table, [_scope_u], time.time(),
                        skip_unlisted=not _named_fleet_u)
                    total_count = sum(int(it['safetyCounts'][_rng_u])
                                      for it in _items_u.values())
                    _tp_u = max(1, (total_count + limit - 1) // limit)
                    _unav_u = None
                except dashboard_aggregates.AggregateUnavailable as _au_u:
                    total_count = None
                    _tp_u = None
                    _unav_u = dashboard_aggregates.unavailable_body(_au_u)

                # Page listing: ?fleetId= prefix-guess filter retained as-is.
                safety_events_table = dynamodb.Table(os.environ.get('SAFETY_EVENTS_TABLE_NAME'))
                # Same ms window as the scoped path (this was a seconds threshold,
                # which every ms row passed).
                time_threshold = _threshold_ms_sa
                filter_expression = '#ts >= :time_threshold'
                expression_values = {':time_threshold': time_threshold}
                expression_names = {'#ts': 'timestamp'}
                if fleet_id and fleet_id != 'all':
                    fleet_code = 'MUN' if fleet_id == 'FLEET-MUNICH' else fleet_id.replace('FLEET-', '')
                    vehicle_prefix = f'VEH-{fleet_code}-'
                    filter_expression += ' AND begins_with(vehicleId, :prefix)'
                    expression_values[':prefix'] = vehicle_prefix
                response = safety_events_table.scan(
                    FilterExpression=filter_expression,
                    ExpressionAttributeNames=expression_names,
                    ExpressionAttributeValues=expression_values,
                    Limit=limit * 10,
                )
                all_items = response['Items']
                all_items.sort(key=lambda x: x.get('timestamp', 0), reverse=True)
                for alert in all_items:
                    if 'vehicleId' in alert:
                        vehicle_id = alert['vehicleId']
                        alert['vin'] = (f"VIN{vehicle_id.replace('VEH-', '')}"
                                        if vehicle_id.startswith('VEH-') else f"VIN{vehicle_id}")
                start_index = (page - 1) * limit
                paginated_items = all_items[start_index:start_index + limit]
                has_next_page = len(all_items) > start_index + limit or 'LastEvaluatedKey' in response

                def decimal_default(obj):
                    from decimal import Decimal
                    if isinstance(obj, Decimal):
                        return int(obj) if obj % 1 == 0 else float(obj)
                    raise TypeError

                _body_u = {
                    'alerts': paginated_items,
                    'total': total_count,
                    'page': page,
                    'limit': limit,
                    'totalPages': _tp_u,
                    'hasNextPage': has_next_page,
                    'hasPrevPage': page > 1,
                }
                if _unav_u is not None:
                    _body_u['totalUnavailable'] = _unav_u
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps(_body_u, default=decimal_default)
                }
            except Exception as e:
                print(f"Error getting safety events: {str(e)}")
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': f'Failed to fetch safety events: {str(e)}'})
                }
        
        # Handle individual fleet endpoint
        if path.startswith('/api/v1/fleets/') and method == 'GET':
            fleet_id = path.split('/')[-1]
            # Fleet operators can only access their own fleets
            if not has_unscoped_access and fleet_id not in user_fleet_ids:
                return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Access denied'})}
            try:
                fleets_table = dynamodb.Table(os.environ.get('FLEETS_TABLE_NAME'))
                vehicles_table = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
                
                response = fleets_table.get_item(Key={'fleetId': fleet_id})
                
                if 'Item' not in response:
                    return {
                        'statusCode': 404,
                        'headers': cors_headers,
                        'body': json.dumps({'error': f'Fleet {fleet_id} not found'})
                    }
                
                fleet = response['Item']
                
                # Calculate actual vehicle counts for this fleet: every scan page
                # (one page held about half the table: demo-city-public 87 of 150),
                # connected state from one pipelined Redis read.
                # issues/2026-10-07-fleet-vehicle-counts-single-scan-page
                try:
                    fleet.update(fleet_vehicle_counts.fleet_counts(
                        vehicles_table, fleet_id, _get_redis(), _is_recently_connected))
                    print(f"Fleet {fleet_id} has {fleet['vehicleCount']} total vehicles, "
                          f"{fleet['connectedVehicles']} connected, {fleet['activeVehicles']} active")
                except Exception as count_error:
                    print(f"Error counting vehicles for fleet {fleet_id}: {count_error}")
                    fleet['vehicleCount'] = fleet.get('vehicleCount', 0)
                    fleet['connectedVehicles'] = 0
                    fleet['activeVehicles'] = 0
                
                # Add timestamps if missing
                if 'createdAt' not in fleet:
                    fleet['createdAt'] = datetime.utcnow().isoformat()
                if 'updatedAt' not in fleet:
                    fleet['updatedAt'] = datetime.utcnow().isoformat()
                
                def decimal_default(obj):
                    from decimal import Decimal
                    if isinstance(obj, Decimal):
                        return int(obj) if obj % 1 == 0 else float(obj)
                    raise TypeError
                
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({'fleet': fleet}, default=decimal_default)
                }
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': f'Failed to fetch fleet: {str(e)}'})
                }
        
        # Handle fleets POST endpoint (create fleet)
        if 'fleets' in path and method == 'POST':
            return {
                'statusCode': 200,
                'headers': cors_headers,
                'body': json.dumps({'message': 'Fleet POST endpoint reached', 'path': path, 'method': method})
            }
        
        # Handle fleets endpoint
        # Handle fleets endpoint with caching
        if (path == '/api/v1/fleets' or path == '//api/v1/fleets') and method == 'GET':
            try:
                # Fleet operators only see their own fleets — skip cache for scoped users
                if not has_unscoped_access:
                    fleets_table = dynamodb.Table(os.environ.get('FLEETS_TABLE_NAME'))
                    vehicles_table = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
                    fleets = []
                    for fid in user_fleet_ids:
                        resp = fleets_table.get_item(Key={'fleetId': fid})
                        if 'Item' in resp:
                            fleet = resp['Item']
                            # Every scan page (issue 2026-10-07-fleet-vehicle-counts-single-scan-page).
                            fleet['vehicleCount'] = fleet_vehicle_counts.fleet_vehicle_count(vehicles_table, fid)
                            fleets.append(fleet)
                    from decimal import Decimal
                    def _dec(obj):
                        from decimal import Decimal  # def-local: see _sh_decimal_default
                        if isinstance(obj, Decimal): return int(obj) if obj % 1 == 0 else float(obj)
                        raise TypeError
                    return {
                        'statusCode': 200,
                        'headers': cors_headers,
                        'body': json.dumps({'fleets': fleets, 'total': len(fleets)}, default=_dec)
                    }
                
                # Admin path — check cache first
                # Check cache first
                cache_table = dynamodb.Table(os.environ.get('DASHBOARD_METRICS_CACHE_TABLE'))
                cache_key = 'fleets_list'
                
                try:
                    cache_response = cache_table.get_item(Key={'metricKey': cache_key})
                    if 'Item' in cache_response:
                        cached_data = cache_response['Item']
                        # Check if cache is less than 5 minutes old
                        cache_age = time.time() - cached_data.get('timestamp', 0)
                        if cache_age < 300:  # 5 minutes
                            print(f"🚀 Returning cached fleets data (age: {cache_age:.1f}s)")
                            return {
                                'statusCode': 200,
                                'headers': {
                                    **cors_headers,
                                    'Cache-Control': 'public, max-age=300',  # Cache for 5 minutes
                                    'X-Cache-Status': 'HIT'
                                },
                                'body': cached_data['data']
                            }
                except Exception as cache_error:
                    print(f"Cache read error: {cache_error}")
                
                # Cache miss or expired, fetch fresh data
                print("🔄 Cache miss, fetching fresh fleets data")
                fleets_table = dynamodb.Table(os.environ.get('FLEETS_TABLE_NAME'))
                vehicles_table = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
                
                response = fleets_table.scan()
                fleets = response['Items']
                
                while 'LastEvaluatedKey' in response:
                    response = fleets_table.scan(ExclusiveStartKey=response['LastEvaluatedKey'])
                    fleets.extend(response['Items'])
                
                # Calculate actual vehicle count for each fleet: ONE scan of every page,
                # grouped by fleetId, instead of three single-page scans per fleet
                # (issue 2026-10-07-fleet-vehicle-counts-single-scan-page).
                try:
                    counts_by_fleet = fleet_vehicle_counts.all_fleet_counts(
                        vehicles_table, _get_redis(), _is_recently_connected)
                except Exception as count_error:
                    print(f"Error counting vehicles for fleets: {count_error}")
                    counts_by_fleet = None  # keep existing counts
                for fleet in fleets:
                    fleet_id = fleet['fleetId']
                    if counts_by_fleet is not None:
                        fleet.update(counts_by_fleet.get(fleet_id, fleet_vehicle_counts.EMPTY_COUNTS))
                        print(f"Fleet {fleet_id} ({fleet.get('name', 'Unknown')}) has {fleet['vehicleCount']} total vehicles, "
                              f"{fleet['connectedVehicles']} connected, {fleet['activeVehicles']} active")
                
                def decimal_default(obj):
                    from decimal import Decimal
                    if isinstance(obj, Decimal):
                        return int(obj) if obj % 1 == 0 else float(obj)
                    raise TypeError
                
                response_body = json.dumps({'fleets': fleets}, default=decimal_default)
                
                # Cache the result
                try:
                    cache_table.put_item(Item={
                        'metricKey': cache_key,
                        'data': response_body,
                        'timestamp': int(time.time())
                    })
                    print("✅ Cached fleets data")
                except Exception as cache_error:
                    print(f"Cache write error: {cache_error}")
                
                return {
                    'statusCode': 200,
                    'headers': {
                        **cors_headers,
                        'Cache-Control': 'public, max-age=300',  # Cache for 5 minutes
                        'X-Cache-Status': 'MISS'
                    },
                    'body': response_body
                }
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': f'Failed to fetch fleets: {str(e)}'})
                }
        
        # Handle vehicles endpoint
        if (path == '/api/v1/vehicles' or path == '//api/v1/vehicles') and method == 'GET':
            try:
                vehicles_table = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
                
                limit = min(int(query_params.get('limit', 25)), 1000)
                page = int(query_params.get('page', 1))
                sort_by = query_params.get('sortBy', 'createdAt')
                # Outside platform-admin, a key the owner-attribute strip removes falls back to the default sort,
                # as an unknown key would: the order would leak the stripped values' ranking.
                if vehicle_attribute_routes.is_owner_sort_key(sort_by, user_groups):
                    sort_by = 'createdAt'
                sort_order = query_params.get('sortOrder', 'desc')
                fleet_id = query_params.get('fleetId')  # Add fleet filter parameter
                search_term = query_params.get('search')  # Add search parameter
                has_certificate = query_params.get('has_certificate')  # Add certificate filter
                onboard_only = query_params.get('onboard_only')  # Exclude off-board (OEM cloud-fed) vehicles
                
                # Fleet operators: force fleet filter to their fleets
                if not has_unscoped_access:
                    if not user_fleet_ids:
                        # Scoped caller with no fleet membership sees nothing.
                        def _dec_v(o):
                            from decimal import Decimal
                            if isinstance(o, Decimal): return float(o)
                            raise TypeError
                        return {'statusCode': 200, 'headers': cors_headers,
                                'body': json.dumps({'vehicles': [], 'totalCount': 0, 'page': page, 'limit': limit}, default=_dec_v)}
                    if fleet_id and fleet_id != 'all' and fleet_id not in user_fleet_ids:
                        return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Access denied'})}
                    if not fleet_id or fleet_id == 'all':
                        fleet_id = user_fleet_ids[0] if len(user_fleet_ids) == 1 else None
                
                print(f'🚗 Vehicles API - fleet_id parameter: {fleet_id}')
                print(f'🚗 Vehicles API - search parameter: {search_term}')
                print(f'🚗 Vehicles API - has_certificate parameter: {has_certificate}')
                print(f'🚗 Vehicles API - query_params: {query_params}')
                
                # Build filter expression for fleet filtering and search
                filter_expressions = []
                expression_attribute_values = {}
                expression_attribute_names = {}

                # Onboard-only filter (Trip Simulator): off-board OEM vehicles
                # (cloud-fed via an OEM connector) carry an `oem_source` attribute
                # and CANNOT be simulated — their telemetry originates from the
                # external feed, not the CMS simulator. Exclude them so only
                # onboard (FleetWise / MQTT) vehicles are selectable.
                if onboard_only == 'true':
                    filter_expressions.append('attribute_not_exists(#oem_source)')
                    expression_attribute_names['#oem_source'] = 'oem_source'
                
                if fleet_id and fleet_id != 'all':
                    filter_expressions.append('fleetId = :fleet_id')
                    expression_attribute_values[':fleet_id'] = fleet_id
                    print(f'🚗 Vehicles API - Using fleet filter: fleetId = :fleet_id with value: {fleet_id}')
                elif not has_unscoped_access:
                    # A scoped caller with more than one fleet and no fleetId (or
                    # `all`): filter to all of their fleets. Previously no filter
                    # was applied, so they saw every fleet's vehicles.
                    # issues/2026-10-01-fleet-scope-second-pass
                    _scope_expr, _scope_values = _scope_fleet_filter()
                    filter_expressions.append(_scope_expr)
                    expression_attribute_values.update(_scope_values)
                else:
                    print(f'🚗 Vehicles API - No fleet filter applied (fleet_id: {fleet_id})')
                
                # Add search filter if provided
                if search_term and search_term.strip():
                    search_filter = '(contains(vin, :search) OR contains(make, :search) OR contains(model, :search))'
                    filter_expressions.append(search_filter)
                    expression_attribute_values[':search'] = search_term.strip()
                    print(f'🚗 Vehicles API - Using search filter: {search_filter} with term: {search_term}')
                
                # Add certificate filter if requested
                if has_certificate == 'true':
                    print(f'🔐 Certificate filter requested - will filter vehicles with certificates')
                    
                    # Get all VINs that have certificates
                    certificates_table = dynamodb.Table(os.environ.get('VEHICLE_CERTIFICATES_TABLE_NAME'))
                    cert_response = certificates_table.scan(
                        ProjectionExpression='vin',
                        Select='SPECIFIC_ATTRIBUTES'
                    )
                    
                    certified_vins = set()
                    for item in cert_response.get('Items', []):
                        if 'vin' in item:
                            certified_vins.add(item['vin'])
                    
                    # Continue scanning if there are more items
                    while 'LastEvaluatedKey' in cert_response:
                        cert_response = certificates_table.scan(
                            ProjectionExpression='vin',
                            Select='SPECIFIC_ATTRIBUTES',
                            ExclusiveStartKey=cert_response['LastEvaluatedKey']
                        )
                        for item in cert_response.get('Items', []):
                            if 'vin' in item:
                                certified_vins.add(item['vin'])
                    
                    print(f'🔐 Found {len(certified_vins)} vehicles with certificates')
                    
                    if certified_vins:
                        # Add VIN filter to only include vehicles with certificates
                        vin_filter = ' OR '.join([f'vin = :vin{i}' for i in range(len(certified_vins))])
                        if vin_filter:
                            filter_expressions.append(f'({vin_filter})')
                            for i, vin in enumerate(certified_vins):
                                expression_attribute_values[f':vin{i}'] = vin
                    else:
                        # No certificates found, return empty result
                        print(f'🔐 No certificates found, returning empty result')
                        
                        def decimal_default(obj):
                            from decimal import Decimal
                            if isinstance(obj, Decimal):
                                return float(obj)
                            raise TypeError
                        
                        return {
                            'statusCode': 200,
                            'headers': cors_headers,
                            'body': json.dumps({
                                'vehicles': [],
                                'totalCount': 0,
                                'page': page,
                                'limit': limit
                            }, default=decimal_default)
                        }
                
                # Combine filter expressions
                filter_expression = None
                if filter_expressions:
                    filter_expression = ' AND '.join(filter_expressions)
                
                # Get total count with fleet filter
                count_kwargs = {'Select': 'COUNT'}
                if filter_expression:
                    count_kwargs['FilterExpression'] = filter_expression
                    count_kwargs['ExpressionAttributeValues'] = expression_attribute_values
                    if expression_attribute_names:
                        count_kwargs['ExpressionAttributeNames'] = expression_attribute_names
                # ExpressionAttributeValues must be omitted when empty (e.g. onboard_only
                # with no fleet/search filter, which uses only attribute_not_exists).
                if not expression_attribute_values:
                    count_kwargs.pop('ExpressionAttributeValues', None)
                
                count_response = vehicles_table.scan(**count_kwargs)
                total_count = count_response['Count']
                print(f'🚗 Vehicles API - Total count with filter: {total_count}')
                
                while 'LastEvaluatedKey' in count_response:
                    count_kwargs['ExclusiveStartKey'] = count_response['LastEvaluatedKey']
                    count_response = vehicles_table.scan(**count_kwargs)
                    total_count += count_response['Count']
                
                total_pages = (total_count + limit - 1) // limit
                
                # For filtered results, we need to collect items until we have enough for the requested page
                all_filtered_vehicles = []
                scan_kwargs = {}
                if filter_expression:
                    scan_kwargs['FilterExpression'] = filter_expression
                    if expression_attribute_values:
                        scan_kwargs['ExpressionAttributeValues'] = expression_attribute_values
                    if expression_attribute_names:
                        scan_kwargs['ExpressionAttributeNames'] = expression_attribute_names
                
                # Collect all filtered vehicles (for proper pagination)
                while True:
                    response = vehicles_table.scan(**scan_kwargs)
                    all_filtered_vehicles.extend(response['Items'])
                    
                    if 'LastEvaluatedKey' not in response:
                        break
                    scan_kwargs['ExclusiveStartKey'] = response['LastEvaluatedKey']
                
                # Sort before paginating.
                #
                # The key is type-normalised deliberately. A bare
                # `x.get(sort_by) or ''` raises
                # `TypeError: '<' not supported between instances of 'str' and
                # 'decimal.Decimal'` the moment ONE row stores a numeric
                # attribute as a DynamoDB String while the rest use Number —
                # boto3 hands back `str` and `Decimal` respectively and Python 3
                # refuses to compare them. The whole page then 500s, so a single
                # malformed row takes out the entire list for every caller.
                # That is not hypothetical: `year` was Number on 154 staging
                # rows and String on 1, which is why the UI shipped with Year
                # non-sortable. See
                # issues/2026-09-23-vehicle-year-mixed-type-breaks-sort/.
                #
                # `_NUMERIC_SORT_FIELDS` is an explicit allowlist rather than
                # "coerce everything to str", because a blanket str() would sort
                # numbers lexicographically and silently mis-order any future
                # multi-digit field (mileage 100 before 99). Numeric fields sort
                # numerically with a String value coerced in; every other field
                # sorts as text with a Decimal coerced out. Neither path can
                # compare a str to a Decimal.
                _NUMERIC_SORT_FIELDS = {'year'}

                def _sort_key(vehicle):
                    raw = vehicle.get(sort_by)
                    if sort_by in _NUMERIC_SORT_FIELDS:
                        try:
                            return float(raw)
                        except (TypeError, ValueError):
                            # Absent/blank/non-numeric sorts before every real
                            # value rather than aborting the request.
                            return float('-inf')
                    return str(raw) if raw is not None else ''

                all_filtered_vehicles.sort(
                    key=_sort_key,
                    reverse=(sort_order == 'desc')
                )
                # Calculate pagination for filtered results
                start_index = (page - 1) * limit
                end_index = start_index + limit
                vehicles = all_filtered_vehicles[start_index:end_index]
                
                # Connection status from the single rule (connection_status.py),
                # the same one the summary counts with. Computed BEFORE the Redis
                # enrichment below, which only adds a display-only lastConnected, so
                # neither rows nor the count depend on whether Redis answered.
                for vehicle in vehicles:
                    vehicle['connectionStatus'] = resolve_connection_status(vehicle)

                # Fleet-wide KPI counts over every vehicle matching the filters,
                # not just this page. issues/2026-10-01-cms-ig-capture-defects/
                # Stage B: also fetch snapshots for avgMileage and needsService.
                _snap_table_name_list = os.environ.get('VEHICLE_SNAPSHOT_TABLE_NAME', '')
                _snapshots_list = (
                    cached_snapshot_data(
                        lambda: dynamodb,
                        _snap_table_name_list,
                        [v.get('vehicleId', '') for v in all_filtered_vehicles if v.get('vehicleId')],
                    )
                    if _snap_table_name_list
                    else None
                )
                _summary = summarize_vehicle_list(
                    all_filtered_vehicles,
                    cached_open_alert_vehicle_ids(
                        lambda: dynamodb.Table(os.environ.get('MAINTENANCE_ALERTS_TABLE_NAME'))
                    ),
                    snapshots=_snapshots_list,
                    snapshots_attempted=bool(_snap_table_name_list),
                )
                try:
                    r = _get_redis()
                    if r:
                        for vehicle in vehicles:
                            vid = vehicle.get('vehicleId', '')
                            meta = r.hgetall(f'vehicle:{vid}:meta')
                            if meta:
                                lc = meta.get('lastConnectedAt') or meta.get('lastSeenAt')
                                if lc:
                                    try:
                                        ts = int(lc) if lc.isdigit() else int(float(lc))
                                        if ts > 1000000000000:
                                            ts_sec = ts / 1000
                                            vehicle['lastConnected'] = datetime.fromtimestamp(ts_sec, tz=timezone.utc).isoformat()
                                        else:
                                            ts_sec = ts
                                            vehicle['lastConnected'] = datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()
                                        # No promotion to 'connected' here.
                                        # This used to set 'connected' on a
                                        # fresh Redis stamp, a second rule
                                        # beside connection_status.py (which
                                        # never promotes). The row status is
                                        # set from that one rule above, so rows
                                        # and the summary count agree.
                                    except Exception:
                                        pass
                except Exception as e:
                    print(f'Redis enrichment error: {e}')

                # Add missing status fields to each vehicle (only if not present)
                for vehicle in vehicles:
                    if 'connectionStatus' not in vehicle:
                        vehicle['connectionStatus'] = 'disconnected'
                    if 'activityStatus' not in vehicle:
                        vehicle['activityStatus'] = 'inactive'
                    if 'lastConnected' not in vehicle:
                        vehicle['lastConnected'] = None
                    if 'lastDisconnected' not in vehicle:
                        vehicle['lastDisconnected'] = None

                # ── Classification projection (spec 2026-08-29 § D2, D7) ──────
                # Batch fleet reads: one _load_fleet per unique fleetId in the page.
                # Spec: 2026-08-29-cms-vehicle-classification § D2
                _fleet_cache: dict = {}
                for vehicle in vehicles:
                    fault_state_view.redact_vehicle_fault_state(vehicle)
                    try:
                        vehicle['classification'] = _classify_vehicle(vehicle)
                    except UnclassifiableVehicleError as _ce:
                        print(f"🚗 Classification failed for vehicle "
                              f"{vehicle.get('vehicleId')}: {_ce}")
                        vehicle['classification'] = 'unknown'
                
                print(f'🚗 Vehicles API - Collected {len(all_filtered_vehicles)} filtered vehicles, returning {len(vehicles)} for page {page}')
                
                reverse_sort = sort_order == 'desc'
                if sort_by == 'createdAt':
                    vehicles.sort(key=lambda x: str(x.get('createdAt', '')), reverse=reverse_sort)
                elif sort_by == 'vehicleId':
                    vehicles.sort(key=lambda x: str(x.get('vehicleId', '')), reverse=reverse_sort)
                
                has_next_page = 'LastEvaluatedKey' in response
                
                def decimal_default(obj):
                    from decimal import Decimal
                    if isinstance(obj, Decimal):
                        return int(obj) if obj % 1 == 0 else float(obj)
                    raise TypeError
                
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({
                        # Owner attributes only for platform-admin
                        # (issues/2026-12-22-vehicle-routes-return-owner-attributes).
                        'vehicles': [vehicle_attribute_routes.strip_owner_attributes(v, user_groups)
                                     for v in vehicles],
                        'total': total_count,
                        'page': page,
                        'limit': limit,
                        'totalPages': total_pages,
                        'hasNextPage': has_next_page,
                        'hasPrevPage': page > 1,
                        'summary': _summary,
                    }, default=decimal_default)
                }
            except Exception as e:
                print(f"Error fetching vehicles: {str(e)}")
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': f'Failed to fetch vehicles: {str(e)}'})
                }
        
        # Handle dashboard widgets data endpoint
        if path == '/api/v1/dashboard/widgets' and method == 'GET':
            try:
                from decimal import Decimal
                def _dec(obj):
                    from decimal import Decimal  # def-local: see _sh_decimal_default
                    if isinstance(obj, Decimal): return int(obj) if obj % 1 == 0 else float(obj)
                    raise TypeError

                # Check cache first (5 min TTL)
                cache_table = dynamodb.Table(os.environ.get('DASHBOARD_METRICS_CACHE_TABLE'))
                try:
                    cache_resp = cache_table.get_item(Key={'metricKey': 'dashboard_widgets_v1'})
                    if 'Item' in cache_resp:
                        cached_ts = int(cache_resp['Item'].get('timestamp', 0))
                        if time.time() - cached_ts < 300:  # 5 min
                            return {
                                'statusCode': 200,
                                'headers': cors_headers,
                                'body': cache_resp['Item']['data']
                            }
                except Exception:
                    pass

                vehicles_table = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
                trips_table = dynamodb.Table(os.environ.get('TRIPS_TABLE_NAME'))
                safety_table = dynamodb.Table(os.environ.get('SAFETY_EVENTS_TABLE_NAME'))
                maint_table = dynamodb.Table(os.environ.get('MAINTENANCE_ALERTS_TABLE_NAME'))

                # Vehicle Health — count by maintenance status
                v_resp = vehicles_table.scan(ProjectionExpression='vehicleId, #s, fleetId',
                                             ExpressionAttributeNames={'#s': 'status'})
                vehicles = v_resp.get('Items', [])
                total_v = len(vehicles)

                # Count maintenance alerts per vehicle to determine health
                maint_resp = maint_table.scan(ProjectionExpression='vehicleId, severity, #s',
                                              ExpressionAttributeNames={'#s': 'status'})
                maint_items = maint_resp.get('Items', [])
                vehicle_maint = {}
                for m in maint_items:
                    vid = m.get('vehicleId', '')
                    sev = str(m.get('severity', '')).upper()
                    if vid not in vehicle_maint:
                        vehicle_maint[vid] = {'CRITICAL': 0, 'HIGH': 0, 'MEDIUM': 0, 'LOW': 0}
                    vehicle_maint[vid][sev] = vehicle_maint[vid].get(sev, 0) + 1

                health_counts = {'Up to Date': 0, 'Action Soon': 0, 'Action Now': 0, 'Overdue': 0}
                for v in vehicles:
                    vid = v.get('vehicleId', '')
                    mc = vehicle_maint.get(vid, {})
                    if mc.get('CRITICAL', 0) > 0:
                        health_counts['Overdue'] += 1
                    elif mc.get('HIGH', 0) > 0:
                        health_counts['Action Now'] += 1
                    elif mc.get('MEDIUM', 0) > 0 or mc.get('LOW', 0) > 0:
                        health_counts['Action Soon'] += 1
                    else:
                        health_counts['Up to Date'] += 1

                # Driver Scores — bucket from trips
                # One paged scan feeds both the score buckets and the distance
                # series below (the trips table is ~66 MB; scanning it twice
                # doubled the cache-miss cost).
                _trip_proj = dict(ProjectionExpression='driverScore, totalDistance, durationMs, #ts',
                                  ExpressionAttributeNames={'#ts': 'timestamp'})
                t_resp = trips_table.scan(**_trip_proj)
                all_items = t_resp.get('Items', [])
                while 'LastEvaluatedKey' in t_resp:
                    t_resp = trips_table.scan(**_trip_proj,
                                              ExclusiveStartKey=t_resp['LastEvaluatedKey'])
                    all_items.extend(t_resp.get('Items', []))

                score_buckets = {'Excellent': 0, 'Average': 0, 'Below Average': 0, 'Needs Improvement': 0, 'Risky': 0}
                for t in all_items:
                    ds = float(t.get('driverScore', 0))
                    if ds >= 95: score_buckets['Excellent'] += 1
                    elif ds >= 85: score_buckets['Average'] += 1
                    elif ds >= 75: score_buckets['Below Average'] += 1
                    elif ds >= 60: score_buckets['Needs Improvement'] += 1
                    elif ds > 0: score_buckets['Risky'] += 1

                # Braking Events — count safety events by day (last 14 days)
                cutoff_14d = int(time.time()) - 14 * 86400
                s_resp = safety_table.scan(
                    FilterExpression='#ts >= :t',
                    ExpressionAttributeNames={'#ts': 'timestamp'},
                    ExpressionAttributeValues={':t': cutoff_14d},
                    ProjectionExpression='#ts, eventType')
                safety_items = s_resp.get('Items', [])
                while 'LastEvaluatedKey' in s_resp:
                    s_resp = safety_table.scan(
                        FilterExpression='#ts >= :t',
                        ExpressionAttributeNames={'#ts': 'timestamp'},
                        ExpressionAttributeValues={':t': cutoff_14d},
                        ProjectionExpression='#ts, eventType',
                        ExclusiveStartKey=s_resp['LastEvaluatedKey'])
                    safety_items.extend(s_resp.get('Items', []))

                from datetime import datetime as dt
                braking_by_day = {}
                for s in safety_items:
                    ts = int(s.get('timestamp', 0))
                    if ts > 1e12: ts = ts // 1000
                    day = dt.fromtimestamp(ts).strftime('%Y-%m-%d')
                    braking_by_day[day] = braking_by_day.get(day, 0) + 1

                braking_series = []
                for i in range(14):
                    d = dt.fromtimestamp(time.time() - (13 - i) * 86400).strftime('%Y-%m-%d')
                    braking_series.append({'date': d, 'numEvents': braking_by_day.get(d, 0)})

                # Distance Driven — miles per fleet from trips
                dist_by_fleet = {}
                for t in all_items:
                    # We don't have fleetId on trips, use total
                    pass
                # Simpler: total distance per day (last 14 days)
                dist_items = all_items  # same paged scan as the score buckets above
                dist_by_day = {}
                for t in dist_items:
                    ts = int(t.get('timestamp', 0))
                    if ts > 1e12: ts = ts // 1000
                    if ts < cutoff_14d: continue
                    day = dt.fromtimestamp(ts).strftime('%Y-%m-%d')
                    # Trips store km; the series field is `miles` (trip_units.py).
                    dist_by_day[day] = dist_by_day.get(day, 0) + trip_miles(t)

                distance_series = []
                for i in range(14):
                    d = dt.fromtimestamp(time.time() - (13 - i) * 86400).strftime('%Y-%m-%d')
                    distance_series.append({'date': d, 'miles': round(dist_by_day.get(d, 0), 1)})

                # Utilization — active vs total vehicles
                active_count = health_counts['Up to Date'] + health_counts['Action Soon']
                utilization = [
                    {'title': 'Active', 'value': active_count},
                    {'title': 'In Service', 'value': health_counts['Action Now']},
                    {'title': 'Out of Service', 'value': health_counts['Overdue']},
                ]

                result_body = json.dumps({
                        'vehicleHealth': [{'title': k, 'value': v} for k, v in health_counts.items() if v > 0],
                        'driverScores': [{'title': k, 'value': v} for k, v in score_buckets.items() if v > 0],
                        'brakingEvents': braking_series,
                        'distanceDriven': distance_series,
                        'utilization': utilization,
                        'totalVehicles': total_v,
                    }, default=_dec)

                # Cache result for 5 minutes
                try:
                    cache_table.put_item(Item={
                        'metricKey': 'dashboard_widgets_v1',
                        'data': result_body,
                        'timestamp': int(time.time()),
                    })
                except Exception:
                    pass

                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': result_body
                }
            except Exception as e:
                print(f"Dashboard widgets error: {e}")
                return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

        # Handle dashboard fleet-comparison endpoint
        if path == '/api/v1/dashboard/fleet-comparison' and method == 'GET':
            try:
                cache_table = dynamodb.Table(os.environ.get('DASHBOARD_METRICS_CACHE_TABLE'))
                
                # Try to get cached data first
                try:
                    cache_response = cache_table.get_item(
                        Key={'metricKey': 'fleet_comparison_v2'}
                    )
                    
                    if 'Item' in cache_response:
                        cached_data = json.loads(cache_response['Item']['data'])
                        # Add lastUpdated timestamp
                        cached_data['lastUpdated'] = int(cache_response['Item'].get('timestamp', time.time()))
                        
                        return {
                            'statusCode': 200,
                            'headers': cors_headers,
                            'body': json.dumps(cached_data)
                        }
                except Exception as cache_error:
                    print(f"Cache lookup failed: {cache_error}")
                
                # Fallback to basic fleet data if cache miss
                fleets_table = dynamodb.Table(os.environ.get('FLEETS_TABLE_NAME'))
                fleets_response = fleets_table.scan()
                fleets = fleets_response['Items']
                
                # Create real fleet performance data from DDB
                vehicles_table = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
                trips_table = dynamodb.Table(os.environ.get('TRIPS_TABLE_NAME'))
                safety_events_table = dynamodb.Table(os.environ.get('SAFETY_EVENTS_TABLE_NAME'))
                maint_table = dynamodb.Table(os.environ.get('MAINTENANCE_ALERTS_TABLE_NAME'))

                fleet_performance = {}
                for fleet in fleets:
                    fleet_id = fleet['fleetId']
                    # Real vehicle count
                    fv = vehicles_table.scan(
                        FilterExpression='fleetId = :f',
                        ExpressionAttributeValues={':f': fleet_id},
                        Select='COUNT')
                    vehicle_count = fv['Count']
                    if vehicle_count == 0:
                        continue

                    # Get vehicle IDs for this fleet
                    fv_ids = vehicles_table.scan(
                        FilterExpression='fleetId = :f',
                        ExpressionAttributeValues={':f': fleet_id},
                        ProjectionExpression='vehicleId')
                    vids = [v['vehicleId'] for v in fv_ids.get('Items', [])]

                    # Count trips and miles for fleet vehicles, collect driver scores
                    fleet_trips = 0
                    fleet_miles = 0
                    driver_scores = []
                    for vid in vids:
                        try:
                            tr = trips_table.query(
                                IndexName='vehicleId-index',
                                KeyConditionExpression='vehicleId = :v',
                                ExpressionAttributeValues={':v': vid},
                                ProjectionExpression='totalDistance, durationMs, driverScore')
                            for t in tr.get('Items', []):
                                fleet_trips += 1
                                fleet_miles += trip_miles(t)  # trips store km; trip_units.py
                                ds = t.get('driverScore')
                                if ds is not None:
                                    driver_scores.append(float(ds))
                        except Exception:
                            pass

                    # Count safety events for fleet vehicles
                    fleet_safety = 0
                    for vid in vids[:10]:  # Limit to avoid timeout
                        try:
                            sr = safety_events_table.scan(
                                FilterExpression='vehicleId = :v',
                                ExpressionAttributeValues={':v': vid},
                                Select='COUNT')
                            fleet_safety += sr['Count']
                        except Exception:
                            pass

                    # Count maintenance alerts for fleet vehicles
                    fleet_maint = 0
                    for vid in vids[:10]:
                        try:
                            mr = maint_table.scan(
                                FilterExpression='vehicleId = :v',
                                ExpressionAttributeValues={':v': vid},
                                Select='COUNT')
                            fleet_maint += mr['Count']
                        except Exception:
                            pass

                    miles_per_vehicle = round(fleet_miles / max(vehicle_count, 1), 1)
                    safety_per_1k = round(fleet_safety / max(fleet_miles / 1000, 1), 2) if fleet_miles > 0 else 0
                    maint_per_vehicle = round(fleet_maint / max(vehicle_count, 1), 2)

                    avg_driver_score = round(sum(driver_scores) / len(driver_scores), 1) if driver_scores else 0

                    # Safety score: starts at 100, penalizes proportional to events per 1000mi.
                    # Tuned so 0 events = 100, 5 events/1000mi = 80, 10 events/1000mi = 60,
                    # capped at 0. Previous formula (safety_per_1k * 10) was too harsh for
                    # our synthetic data which generates ~15 events per 1000 miles.
                    fleet_performance[fleet_id] = {
                        'fleetId': fleet_id,
                        'name': fleet.get('name', fleet_id),
                        'totalVehicles': vehicle_count,
                        'activeVehicles': vehicle_count,
                        'totalTrips': fleet_trips,
                        'totalMiles': round(fleet_miles, 1),
                        'avgDriverScore': avg_driver_score,
                        'safetyScore': round(max(100 - safety_per_1k * 4, 0), 1),
                        'safetyEventsTotal': fleet_safety,
                        'safetyEventsPer1000Miles': safety_per_1k,
                        'maintenanceAlertsTotal': fleet_maint,
                        'maintenanceAlertsPerVehicle': maint_per_vehicle,
                        'utilizationMilesPerVehicle': miles_per_vehicle,
                    }

                # Build rankings from real data
                perf_list = list(fleet_performance.values())
                safest = sorted(perf_list, key=lambda x: x['safetyScore'], reverse=True)
                best_drivers = sorted([f for f in perf_list if f['avgDriverScore'] > 0],
                                      key=lambda x: x['avgDriverScore'], reverse=True)
                most_miles = sorted(perf_list, key=lambda x: x['utilizationMilesPerVehicle'], reverse=True)
                least_maint = sorted(perf_list, key=lambda x: x['maintenanceAlertsPerVehicle'])
                
                fallback_data = {
                    'fleetPerformance': fleet_performance,
                    'rankings': {
                        'safestFleets': safest[:5],
                        'bestDriverScores': best_drivers[:5],
                        'mostEfficient': most_miles[:5],
                        'leastMaintenance': least_maint[:5],
                    },
                    'summary': {
                        'totalFleets': len(fleet_performance),
                        'totalVehicles': sum(f['totalVehicles'] for f in fleet_performance.values()),
                        'totalMiles': round(sum(f['totalMiles'] for f in fleet_performance.values()), 1),
                        'totalTrips': sum(f['totalTrips'] for f in fleet_performance.values()),
                        'avgSafetyScore': round(sum(f['safetyScore'] for f in perf_list) / max(len(perf_list), 1), 1),
                    },
                    'lastUpdated': int(time.time())
                }
                
                def decimal_default(obj):
                    from decimal import Decimal
                    if isinstance(obj, Decimal):
                        return int(obj) if obj % 1 == 0 else float(obj)
                    raise TypeError
                
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps(fallback_data, default=decimal_default)
                }
                
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': f'Failed to fetch fleet comparison: {str(e)}'})
                }
        
        # Per-vehicle health findings from AVX's vehicle health agent (spec
        # 2026-09-30-cms-vehicle-detail-ia, D11 / Task 5.3.alt). Reads AVX's
        # findings table on its by_vin index after CMS's own fleet-scope guard,
        # the same guard as /recalls: AVX's API refuses CMS fleet callers, and
        # CMS is the authority on which vehicles a CMS caller may see.
        #
        # `findingsStatus: "ok"` is the only state in which an empty `findings`
        # list means "no findings"; see avx_findings.findings_envelope.
        if path.startswith('/api/v1/vehicles/') and path.endswith('/findings') and method == 'GET':
            vehicle_id = path.split('/')[-2]
            _vehicle_fd = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME')).get_item(
                Key={'vehicleId': vehicle_id}).get('Item')
            if not has_unscoped_access:
                _fleet_fd = (_vehicle_fd or {}).get('fleetId')
                if not _fleet_fd:
                    return {'statusCode': 403, 'headers': cors_headers,
                            'body': json.dumps({'error': 'Access denied to this fleet'})}
                denied = _check_fleet_access(_fleet_fd)
                if denied:
                    return denied
            if _vehicle_fd is None:
                return {'statusCode': 404, 'headers': cors_headers,
                        'body': json.dumps({'error': f'Vehicle {vehicle_id} not found'})}
            _findings_table_name = avx_findings.table_name(os.environ)
            return {
                'statusCode': 200,
                'headers': cors_headers,
                'body': json.dumps(avx_findings.findings_envelope(
                    vehicle_id, _vehicle_fd.get('vin'), _vehicle_fd.get('fleetId'),
                    dynamodb.Table(_findings_table_name) if _findings_table_name else None,
                )),
            }

        # Handle vehicle safety events endpoint
        if path.startswith('/api/v1/vehicles/') and path.endswith('/safety-events') and method == 'GET':
            vehicle_id = path.split('/')[-2]
            # Fleet scope. This route had none: any signed-in scoped caller could
            # read any vehicle's safety events. Found by spec
            # 2026-09-30-cms-vehicle-detail-ia, whose design assumed the guard
            # existed. Same guard as /recalls and /dtcs.
            if not has_unscoped_access:
                _vehicle_se = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME')).get_item(
                    Key={'vehicleId': vehicle_id}).get('Item')
                _fleet_se = (_vehicle_se or {}).get('fleetId')
                if not _fleet_se:
                    return {'statusCode': 403, 'headers': cors_headers,
                            'body': json.dumps({'error': 'Access denied to this fleet'})}
                denied = _check_fleet_access(_fleet_se)
                if denied:
                    return denied
            limit = min(int(query_params.get('limit', 20)), 100)
            page = int(query_params.get('page', 1))
            trip_id = query_params.get('tripId')  # Optional trip filter
            
            try:
                safety_events_table = dynamodb.Table(os.environ.get('SAFETY_EVENTS_TABLE_NAME'))
                
                # Use scan with filter for vehicleId (no GSI available)
                scan_kwargs = {
                    'FilterExpression': 'vehicleId = :vehicle_id',
                    'ExpressionAttributeValues': {':vehicle_id': vehicle_id}
                }
                
                # Add trip filter if specified
                if trip_id:
                    scan_kwargs['FilterExpression'] += ' AND tripId = :trip_id'
                    scan_kwargs['ExpressionAttributeValues'][':trip_id'] = trip_id
                
                # Get all items first for pagination
                all_items = []
                response = safety_events_table.scan(**scan_kwargs)
                all_items.extend(response.get('Items', []))
                
                while 'LastEvaluatedKey' in response:
                    scan_kwargs['ExclusiveStartKey'] = response['LastEvaluatedKey']
                    response = safety_events_table.scan(**scan_kwargs)
                    all_items.extend(response.get('Items', []))
                
                # Sort by timestamp (newest first)
                all_items.sort(key=lambda x: x.get('timestamp', 0), reverse=True)
                
                # Apply pagination
                total_items = len(all_items)
                start_index = (page - 1) * limit
                end_index = start_index + limit
                paginated_items = all_items[start_index:end_index]
                
                # Convert to API format
                events = []
                for item in paginated_items:
                    # Fix timestamp - convert from milliseconds to seconds if needed
                    timestamp = item.get('timestamp')
                    if timestamp and isinstance(timestamp, (int, float)) and timestamp > 9999999999:
                        timestamp = int(timestamp / 1000)
                    
                    event = {
                        'eventId': item.get('eventId'),
                        'tripId': item.get('tripId'),
                        'vehicleId': item.get('vehicleId'),
                        'driverId': item.get('driverId'),
                        'eventType': item.get('eventType', 'unknown'),
                        # Task 6.6: return None (JSON null) for a missing severity so the UI
                        # can show "Unknown" (grey) instead of silently defaulting to "medium"
                        # and potentially mis-classifying an event.  Other routes that default
                        # severity are out of scope.
                        'severity': item.get('severity'),
                        'timestamp': timestamp,
                        'detection': item.get('detection', 'cloud'),
                        'campaignSyncId': item.get('campaignSyncId'),
                        'location': {
                            'latitude': float(item.get('latitude', 0)) if item.get('latitude') else float(item.get('lat', 0)),
                            'longitude': float(item.get('longitude', 0)) if item.get('longitude') else float(item.get('lng', 0))
                        },
                        'description': item.get('description', item.get('message', '')),
                        'speed': item.get('speed', 0),
                        'gForce': item.get('gForce', 0),
                        # driverName resolved below (keep slot for post-loop fill)
                        '_stored_driver_name': item.get('driverName'),
                    }
                    events.append(event)

                # FG24 F24.1 / W1 (cycle 2): resolve driverName using the same rule
                # as the trips route.  Pop _stored_driver_name unconditionally so it
                # never leaks into the response (W1 fix: old code skipped the pop for
                # events without a driverId).  Check stored name before driverId so a
                # no-driverId event with a real stored name gets it.
                # decisions.md 2026-10-26 ~19:55Z; ~22:25Z.
                _dn_table = os.environ.get('DRIVERS_TABLE_NAME', '')
                # Collect IDs that need lookup (those without a real stored name)
                _ids_to_lookup: list[str] = []
                for _evt in events:
                    # Always pop sentinel — must not appear in the response (W1)
                    _stored = _evt.pop('_stored_driver_name', None) or ''
                    _did = _evt.get('driverId')
                    if _stored and not _looks_like_driver_id(_stored):
                        # Real stored name — use it directly (same logic as trips route)
                        _evt['driverName'] = _stored.strip()
                        continue
                    if not _did:
                        # No driverId and no usable stored name → driverName absent
                        continue
                    _canon = _canonical_driver_id(_did)
                    _target = _canon if _canon else _did
                    # Stash target for batch lookup
                    _evt['_lookup_target'] = _target
                    _ids_to_lookup.append(_target)
                # Batch-resolve the IDs that need lookup
                _resolved: dict[str, str] = {}
                if _ids_to_lookup and _dn_table:
                    try:
                        _resolved = driver_names.driver_names_by_id(
                            dynamodb, _dn_table, _ids_to_lookup
                        )
                    except Exception as _dn_exc:
                        print(f'vehicle-safety-events: driver batch lookup failed: {_dn_exc}')
                for _evt in events:
                    if 'driverName' in _evt:
                        continue  # already resolved (stored name)
                    _did = _evt.get('driverId')
                    _target = _evt.pop('_lookup_target', None)
                    if _target is not None:
                        _evt['driverName'] = _resolved.get(_target) or _did
                    # events with no driverId and no stored name: driverName absent
                
                # Define decimal handler
                def decimal_default(obj):
                    from decimal import Decimal
                    if isinstance(obj, Decimal):
                        return int(obj) if obj % 1 == 0 else float(obj)
                    raise TypeError
                
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'events': events,
                        'pagination': {
                            'page': page,
                            'limit': limit,
                            'total': total_items,
                            'totalPages': (total_items + limit - 1) // limit
                        }
                    }, default=decimal_default)
                }
                
            except Exception as e:
                print(f"Error fetching vehicle safety events: {e}")
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': f'Failed to fetch safety events: {str(e)}'})
                }
        
        # Handle vehicle safety alerts endpoint
        if path.startswith('/api/v1/vehicles/') and path.endswith('/safety-alerts') and method == 'GET':
            vehicle_id = path.split('/')[-2]
            # Fleet scope. This route had none. Same guard as /safety-events.
            # issues/2026-10-01-vehicle-write-and-alert-routes-no-fleet-check
            if not has_unscoped_access:
                _vehicle_sa = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME')).get_item(
                    Key={'vehicleId': vehicle_id}).get('Item')
                denied = _deny_vehicle_out_of_scope(_vehicle_sa)
                if denied:
                    return denied
            limit = min(int(query_params.get('limit', 20)), 100)
            page = int(query_params.get('page', 1))
            trip_id = query_params.get('tripId')  # Optional trip filter
            
            try:
                safety_events_table = dynamodb.Table(os.environ.get('SAFETY_EVENTS_TABLE_NAME'))
                
                # Use query instead of scan if GSI exists, otherwise optimized scan
                try:
                    # Try to use GSI for vehicleId (much faster)
                    query_kwargs = {
                        'IndexName': 'vehicleId-timestamp-index',  # Assuming this GSI exists
                        'KeyConditionExpression': 'vehicleId = :vehicle_id',
                        'ExpressionAttributeValues': {':vehicle_id': vehicle_id},
                        'ScanIndexForward': False,  # Latest first
                        'Limit': limit
                    }
                    
                    # Add trip filter if specified
                    if trip_id:
                        query_kwargs['FilterExpression'] = 'tripId = :trip_id'
                        query_kwargs['ExpressionAttributeValues'][':trip_id'] = trip_id
                    
                    # Handle pagination with GSI
                    if page > 1:
                        # Skip to correct page
                        skip_count = (page - 1) * limit
                        temp_limit = skip_count + limit
                        query_kwargs['Limit'] = temp_limit
                        
                        response = safety_events_table.query(**query_kwargs)
                        alerts = response['Items'][skip_count:]
                    else:
                        response = safety_events_table.query(**query_kwargs)
                        alerts = response['Items']
                    
                    # Get approximate count (faster than exact count)
                    count_response = safety_events_table.query(
                        IndexName='vehicleId-timestamp-index',
                        KeyConditionExpression='vehicleId = :vehicle_id',
                        ExpressionAttributeValues={':vehicle_id': vehicle_id},
                        Select='COUNT'
                    )
                    total_count = count_response['Count']
                    
                    # Transform alerts to fix data issues (GSI path)
                    transformed_alerts = []
                    for alert in alerts:
                        # Fix timestamp - convert from milliseconds to seconds if needed
                        timestamp = alert.get('timestamp')
                        if timestamp and isinstance(timestamp, (int, float)) and timestamp > 9999999999:
                            timestamp = int(timestamp / 1000)
                        
                        transformed_alert = {
                            'eventId': alert.get('eventId'),
                            'tripId': alert.get('tripId'),
                            'vehicleId': alert.get('vehicleId'),  # Ensure this is vehicleId, not VIN
                            'timestamp': timestamp,
                            'eventType': alert.get('eventType'),
                            'message': alert.get('message'),
                            'speed': alert.get('speed'),
                            'lat': alert.get('lat'),
                            'lng': alert.get('lng'),  # Include longitude
                            'longitude': alert.get('lng'),  # Also include as longitude for compatibility
                            'severity': alert.get('severity'),
                            'driverId': alert.get('driverId')
                        }
                        
                        # Remove None values
                        transformed_alert = {k: v for k, v in transformed_alert.items() if v is not None}
                        transformed_alerts.append(transformed_alert)

                    def decimal_default(obj):
                        from decimal import Decimal
                        if isinstance(obj, Decimal):
                            return int(obj) if obj % 1 == 0 else float(obj)
                        raise TypeError
                    
                    return {
                        'statusCode': 200,
                        'headers': cors_headers,
                        'body': json.dumps({
                            'alerts': transformed_alerts,
                            'total': total_count,
                            'page': page,
                            'limit': limit,
                            'vehicleId': vehicle_id
                        }, default=decimal_default)
                    }
                    
                except Exception as gsi_error:
                    # Fallback to optimized scan if GSI doesn't exist
                    print(f"GSI not available, using optimized scan: {gsi_error}")
                    
                    scan_kwargs = {
                        'FilterExpression': 'vehicleId = :vehicle_id',
                        'ExpressionAttributeValues': {':vehicle_id': vehicle_id},
                        'Limit': limit * 2,  # Reduced from 50x
                        'ProjectionExpression': 'eventId, tripId, vehicleId, #ts, eventType, message, speed, lat, lng, severity, driverId',
                        'ExpressionAttributeNames': {'#ts': 'timestamp'}
                    }
                    
                    # Add trip filter if specified
                    if trip_id:
                        scan_kwargs['FilterExpression'] = scan_kwargs['FilterExpression'] + ' AND tripId = :trip_id'
                        scan_kwargs['ExpressionAttributeValues'][':trip_id'] = trip_id
                    
                    # Collect only what we need
                    alerts = []
                    scanned_pages = 0
                    max_scan_pages = 5  # Limit scan operations
                    
                    while len(alerts) < limit and scanned_pages < max_scan_pages:
                        response = safety_events_table.scan(**scan_kwargs)
                        alerts.extend(response['Items'])
                        scanned_pages += 1
                        
                        if 'LastEvaluatedKey' not in response:
                            break
                        scan_kwargs['ExclusiveStartKey'] = response['LastEvaluatedKey']
                    
                    alerts = alerts[:limit]
                    
                    # Estimate total count instead of exact scan
                    total_count = len(alerts) + (limit * (page - 1)) if len(alerts) == limit else len(alerts) + (limit * (page - 1))

                # Transform alerts to fix data issues
                transformed_alerts = []
                for alert in alerts:
                    # Fix timestamp - convert from milliseconds to seconds if needed
                    timestamp = alert.get('timestamp')
                    if timestamp and isinstance(timestamp, (int, float)) and timestamp > 9999999999:
                        timestamp = int(timestamp / 1000)
                    
                    transformed_alert = {
                        'eventId': alert.get('eventId'),
                        'tripId': alert.get('tripId'),
                        'vehicleId': alert.get('vehicleId'),  # Ensure this is vehicleId, not VIN
                        'timestamp': timestamp,
                        'eventType': alert.get('eventType'),
                        'message': alert.get('message'),
                        'speed': alert.get('speed'),
                        'lat': alert.get('lat'),
                        'lng': alert.get('lng'),  # Include longitude
                        'longitude': alert.get('lng'),  # Also include as longitude for compatibility
                        'severity': alert.get('severity'),
                        'driverId': alert.get('driverId')
                    }
                    
                    # Remove None values
                    transformed_alert = {k: v for k, v in transformed_alert.items() if v is not None}
                    transformed_alerts.append(transformed_alert)

                def decimal_default(obj):
                    from decimal import Decimal
                    if isinstance(obj, Decimal):
                        return int(obj) if obj % 1 == 0 else float(obj)
                    raise TypeError
                
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'alerts': transformed_alerts,
                        'total': total_count,
                        'page': page,
                        'limit': limit,
                        'vehicleId': vehicle_id
                    }, default=decimal_default)
                }
                
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': f'Failed to fetch safety alerts: {str(e)}'})
                }
        
        # Handle vehicle maintenance alerts endpoint
        if path.startswith('/api/v1/vehicles/') and path.endswith('/maintenance-alerts') and method == 'GET':
            vehicle_id = path.split('/')[-2]
            # Fleet scope. This route had none. Same guard as /safety-events.
            # issues/2026-10-01-vehicle-write-and-alert-routes-no-fleet-check
            if not has_unscoped_access:
                _vehicle_ma = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME')).get_item(
                    Key={'vehicleId': vehicle_id}).get('Item')
                denied = _deny_vehicle_out_of_scope(_vehicle_ma)
                if denied:
                    return denied

            try:
                maintenance_alerts_table = dynamodb.Table(os.environ.get('MAINTENANCE_ALERTS_TABLE_NAME'))

                # One vehicle's alerts, newest first, through vehicleId-timestamp-index;
                # total by a COUNT query on the same index. It used to scan the
                # table twice (rows, then a filtered count) and return scan order.
                # issues/2026-10-05-fleet-alert-routes-scan
                try:
                    limit, page = maintenance_alerts_read.parse_paging(
                        query_params.get('limit'), query_params.get('page'))
                except ValueError as e:
                    return {'statusCode': 400, 'headers': cors_headers,
                            'body': json.dumps({'error': str(e)})}
                alerts, total_count = maintenance_alerts_read.newest_first_page(
                    maintenance_alerts_table,
                    maintenance_alerts_read.vehicle_partitions([vehicle_id]),
                    page, limit)
                dtc_text.plain_fault_text(alerts, 'dtcCode', 'message', _event_catalog_table)
                dtc_text.fleet_reading_text(alerts, 'message')
                
                def decimal_default(obj):
                    from decimal import Decimal
                    if isinstance(obj, Decimal):
                        return int(obj) if obj % 1 == 0 else float(obj)
                    raise TypeError
                
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'alerts': alerts,
                        'total': total_count,
                        'page': page,
                        'limit': limit,
                        'vehicleId': vehicle_id
                    }, default=decimal_default)
                }
                
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': f'Failed to fetch maintenance alerts: {str(e)}'})
                }
        
        # Handle vehicle DTC history endpoint
        # Returns rows from cms-<stage>-storage-dtc-history for the given vehicle.
        # Uses Query on the (vehicleId, timestamp) key schema — no scan needed.
        # Sorted newest-first via ScanIndexForward=False. Results include rows
        # from all three DTC producers (threshold-based MaintenanceProcessor,
        # authentic UDS-DTC via FWTelemetryProcessor, and force_event.py), which
        # consumers can disambiguate via the `source` attribute.
        if path.startswith('/api/v1/vehicles/') and path.endswith('/dtcs') and method == 'GET':
            vehicle_id = path.split('/')[-2]
            limit = max(1, min(int(query_params.get('limit', 50)), 200))
            status_filter = query_params.get('status')  # Optional: 'ACTIVE' | 'CLEARED' | None
            source_filter = query_params.get('source')  # Optional: 'fwe-uds-dtc' | 'flink-maintenance-processor' | etc.

            # Fleet-scope check — IDOR fix (issues/2026-08-10-dtc-endpoint-idor).
            # Resolve the vehicle's owning fleet and reject callers not scoped to it.
            # Pattern matches `:2325` (driver trips) and `:2642` (driver PUT).
            # Admins (has_unscoped_access=True) bypass; everyone else must own the fleet.
            if not has_unscoped_access:
                _vt_dtc_get = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
                _vr_dtc_get = _vt_dtc_get.get_item(Key={'vehicleId': vehicle_id})
                if 'Item' not in _vr_dtc_get:
                    return {'statusCode': 404, 'headers': cors_headers,
                            'body': json.dumps({'error': f'Vehicle {vehicle_id} not found'})}
                _fleet_id_dtc_get = _vr_dtc_get['Item'].get('fleetId')
                if not _fleet_id_dtc_get:
                    return {'statusCode': 403, 'headers': cors_headers,
                            'body': json.dumps({'error': 'Access denied to this fleet'})}
                denied = _check_fleet_access(_fleet_id_dtc_get)
                if denied: return denied

            try:
                stage = os.environ.get('DEPLOYMENT_STAGE', 'prod')
                dtc_history_table = dynamodb.Table(
                    os.environ.get('DTC_HISTORY_TABLE_NAME', f'cms-{stage}-storage-dtc-history')
                )

                query_kwargs = {
                    'KeyConditionExpression': 'vehicleId = :vid',
                    'ExpressionAttributeValues': {':vid': vehicle_id},
                    'ScanIndexForward': False,  # newest first
                    'Limit': limit,
                }

                # Optional server-side filters — applied as FilterExpression.
                # DynamoDB applies a FilterExpression AFTER `Limit` rows are
                # read, so one page can hold fewer matching rows than the car
                # has. With a filter the route follows LastEvaluatedKey until it
                # has `limit` matches or the partition ends, bounded by
                # _DTC_FILTER_MAX_PAGES pages of _DTC_FILTER_PAGE_ROWS rows;
                # `truncated` says when rows may remain
                # (issues/2026-09-25-dtcs-api-status-filter-after-limit).
                filter_parts = []
                if status_filter:
                    filter_parts.append('#s = :status')
                    query_kwargs['ExpressionAttributeValues'][':status'] = status_filter
                    query_kwargs.setdefault('ExpressionAttributeNames', {})['#s'] = 'status'
                if source_filter:
                    filter_parts.append('#src = :src')
                    query_kwargs['ExpressionAttributeValues'][':src'] = source_filter
                    query_kwargs.setdefault('ExpressionAttributeNames', {})['#src'] = 'source'
                if filter_parts:
                    query_kwargs['FilterExpression'] = ' AND '.join(filter_parts)
                    query_kwargs['Limit'] = max(limit, _DTC_FILTER_PAGE_ROWS)

                dtcs = []
                pages = 0
                while True:
                    response = dtc_history_table.query(**query_kwargs)
                    pages += 1
                    dtcs.extend(response.get('Items', []))
                    last_key = response.get('LastEvaluatedKey')
                    if (len(dtcs) >= limit or not last_key or not filter_parts
                            or pages >= _DTC_FILTER_MAX_PAGES):
                        break
                    query_kwargs['ExclusiveStartKey'] = last_key
                # Rows may remain past what is returned (a page key is left, or
                # the last page held more matches than `limit`).
                truncated = len(dtcs) > limit or bool(last_key)
                dtcs = dtcs[:limit]

                def decimal_default(obj):
                    from decimal import Decimal
                    if isinstance(obj, Decimal):
                        return int(obj) if obj % 1 == 0 else float(obj)
                    raise TypeError

                # Normalize each row for the UI — converts timestamp to ISO string
                # for easy display, and tags rows by their source so the frontend
                # can render a "Source" badge without re-inferring.
                def _normalize(row):
                    ts = row.get('timestamp') or row.get('firstSeenAt')
                    if ts is not None:
                        # DDB stores as N (Decimal). May be seconds or millis — detect.
                        try:
                            ts_num = int(ts)
                            if ts_num > 9999999999:  # milliseconds
                                ts_iso = datetime.utcfromtimestamp(ts_num / 1000).isoformat() + 'Z'
                            else:  # seconds
                                ts_iso = datetime.utcfromtimestamp(ts_num).isoformat() + 'Z'
                            row['timestampIso'] = ts_iso
                        except (TypeError, ValueError):
                            pass
                    # Coerce numeric GSI dedup fields when present; pass-through absent (legacy rows).
                    if 'lastSeenAt' in row:
                        try:
                            row['lastSeenAt'] = int(row['lastSeenAt'])
                        except (TypeError, ValueError):
                            pass
                    if 'occurrenceCount' in row:
                        try:
                            row['occurrenceCount'] = int(row['occurrenceCount'])
                        except (TypeError, ValueError):
                            pass
                    return row

                # clearedBy and clearedAttestation.user_email stay in the table as the audit
                # record; the response carries a role (issues/2026-11-12-console-api-identity-fields).
                dtcs = [dtc_row_view.public_dtc_row(_normalize(r)) for r in dtcs]
                # The DTC table and the Dispatch evidence read `description`.
                dtc_text.plain_fault_text(dtcs, 'code', 'description', _event_catalog_table)
                dtc_text.fleet_reading_text(dtcs, 'description')

                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'dtcs': dtcs,
                        'total': len(dtcs),
                        'limit': limit,
                        'truncated': truncated,
                        'vehicleId': vehicle_id,
                        'filters': {
                            'status': status_filter,
                            'source': source_filter,
                        },
                    }, default=decimal_default)
                }

            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': f'Failed to fetch DTC history: {str(e)}'})
                }

        # GET /api/v1/vehicles/{vehicleId}/health — server-computed 0..100
        # health score + deduction breakdown. Moved into CMS 2026-09-18 from
        # CVX's vsa-staging-api-vehicle-context Lambda, whose IAM policy and
        # env vars pointed at a nonexistent cms-prod-* table, 502ing this
        # data for every vehicle. See
        # issues/2026-09-18-vsa-vehicle-context-points-at-nonexistent-cms-prod-table/
        # and modules/cms_ui/source/handlers/main_api/vehicle_health.py's own
        # docstring for the full rationale (this is now the single source of
        # truth for CMS UI; iOS's separate, unaffected copy is a filed
        # follow-on, not fixed by this route).
        if path.startswith('/api/v1/vehicles/') and path.endswith('/health') and method == 'GET':
            vehicle_id = path.split('/')[-2]

            # Same fleet-scope IDOR guard the /dtcs route above uses —
            # issues/2026-08-10-dtc-endpoint-idor's pattern, applied here
            # because this route reads the same class of per-vehicle data.
            if not has_unscoped_access:
                _vt_health_get = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
                _vr_health_get = _vt_health_get.get_item(Key={'vehicleId': vehicle_id})
                if 'Item' not in _vr_health_get:
                    return {'statusCode': 404, 'headers': cors_headers,
                            'body': json.dumps({'error': f'Vehicle {vehicle_id} not found'})}
                _fleet_id_health_get = _vr_health_get['Item'].get('fleetId')
                if not _fleet_id_health_get:
                    return {'statusCode': 403, 'headers': cors_headers,
                            'body': json.dumps({'error': 'Access denied to this fleet'})}
                denied = _check_fleet_access(_fleet_id_health_get)
                if denied: return denied

            try:
                from vehicle_health import (
                    HealthInputUnavailable,
                    compute_health_score,
                    load_active_dtcs,
                    load_first_scheduled_service,
                )

                stage = os.environ.get('DEPLOYMENT_STAGE', 'prod')
                vehicles_table_health = dynamodb.Table(
                    os.environ.get('VEHICLES_TABLE_NAME', f'cms-{stage}-storage-vehicles')
                )
                vehicle_resp_health = vehicles_table_health.get_item(Key={'vehicleId': vehicle_id})
                vehicle_item_health = vehicle_resp_health.get('Item')
                if not vehicle_item_health:
                    return {'statusCode': 404, 'headers': cors_headers,
                            'body': json.dumps({'error': f'Vehicle {vehicle_id} not found'})}

                dtc_history_table_name = os.environ.get(
                    'DTC_HISTORY_TABLE_NAME', f'cms-{stage}-storage-dtc-history'
                )
                service_history_table_name = os.environ.get(
                    'SERVICE_HISTORY_TABLE_NAME', f'cms-{stage}-storage-service-history'
                )
                # A failed input read answers 502, never a score: a failed fault
                # read used to score as "no faults" (100, 0 active DTCs).
                # issues/2026-10-05-cms-health-route-swallows-errors
                # Both reads are tried, and every failed one is named.
                _health_failed = []
                active_dtcs_health, scheduled_first_health = None, None
                for _load, _table_name in ((load_active_dtcs, dtc_history_table_name),
                                           (load_first_scheduled_service, service_history_table_name)):
                    try:
                        _value = _load(dynamodb, _table_name, vehicle_id)
                    except HealthInputUnavailable as _hiu:
                        print(f"vehicle health {vehicle_id}: {_hiu.input} read failed: "
                              f"{type(_hiu.__cause__).__name__ if _hiu.__cause__ else 'bad response'}")
                        _health_failed.append(_hiu.input)
                        continue
                    if _load is load_active_dtcs:
                        active_dtcs_health = _value
                    else:
                        scheduled_first_health = _value
                if _health_failed:
                    _what = " and ".join({'activeDtcs': "faults", 'scheduledService': "service history"}[i]
                                         for i in _health_failed)
                    return {'statusCode': 502, 'headers': cors_headers, 'body': json.dumps({
                        'error': f"Couldn't read this vehicle's {_what}, so no health score was computed.",
                        'unavailableInputs': _health_failed,
                    })}
                # The card's Connection tile shows GET /api/v1/vehicles/{id}'s status (the
                # row with the Redis live overlay), so the "Vehicle disconnected" deduction
                # comes from the same status, through the same rule. The bare row went stale
                # for FleetWise cars, which never rewrite it while sending
                # (issues/2026-11-04-health-score-stale-disconnected/). An unreachable Redis
                # gives the row rule here as it does on the vehicle page; a builder exception,
                # which 500s the vehicle page, falls back to the row rule here so the card
                # still gets a score.
                _row_status_health = vehicle_item_health.get('connectionStatus')
                try:
                    _live_health = _build_live_vehicle_state(vehicle_id, _get_redis()) or {}
                except Exception as _live_err:
                    print(f"vehicle health {vehicle_id}: live state read failed: "
                          f"{type(_live_err).__name__}")
                    _live_health = {}
                connection_status_health = _page_connection_status(
                    _row_status_health, {**vehicle_item_health, **_live_health}, _live_health)

                health_result = compute_health_score(
                    active_dtcs=active_dtcs_health,
                    scheduled_service_first_row=scheduled_first_health,
                    connection_status=connection_status_health,
                    battery_soh=vehicle_item_health.get('batterySoh'),
                    fuel_type=vehicle_item_health.get('fuelType'),
                )

                def decimal_default(obj):
                    from decimal import Decimal
                    if isinstance(obj, Decimal):
                        return int(obj) if obj % 1 == 0 else float(obj)
                    raise TypeError

                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'vehicleId': vehicle_id,
                        'healthScore': health_result['score'],
                        'healthScoreBreakdown': health_result,
                        # VehicleHealthScoreWidget's KPI strip reads these
                        # two — activeDtcs for the "Active DTCs / Highest
                        # severity" tiles, vehicle.connectionStatus +
                        # vehicle.lastSeenAt for the "Connection" tile.
                        # Matches the shape CVX's endpoint returned, so no
                        # further frontend change was needed beyond
                        # repointing the base URL.
                        'activeDtcs': active_dtcs_health,
                        'vehicle': {
                            'connectionStatus': connection_status_health,
                            'lastSeenAt': vehicle_item_health.get('lastSeenAt'),
                        },
                    }, default=decimal_default)
                }
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': f'Failed to compute vehicle health: {str(e)}'})
                }

        # PATCH /api/v1/vehicles/{vehicleId}/dtcs/{dtcId} — mark a DTC cleared.
        # Used by the "Mark Cleared" button on the Vehicle Detail DTCs tab
        # after service is complete. Sets status=CLEARED + clearedDate; does
        # NOT delete the row (we keep the history for audit).
        #
        # Request body is optional and may carry {relatedServiceId} to link
        # the cleared DTC back to the service-history row that resolved it.
        #
        # Primary key of dtc-history is (vehicleId, timestamp) — we only have
        # dtcId from the URL, so we query by vehicleId + filter by dtcId to
        # recover the timestamp before issuing the update.
        if path.startswith('/api/v1/vehicles/') and '/dtcs/' in path and method == 'PATCH':
            denied = _deny_viewer()
            if denied:
                return denied
            # ── Write-caller role check (Group 8 security review, Warning 1) ──
            # Since 2026-10-05 `_deny_viewer()` already refuses every group except
            # platform-admin and fleet-operator (issue 2026-10-05-read-only-role-gap),
            # so this check is now a second copy of that rule; kept as is.
            # Before that, `_deny_viewer()` rejected only fleet-viewer and fleet-guest,
            # not dispatcher, product-engineer or connect-agent, so a token in one
            # of those groups carrying `custom:fleetIds` for this vehicle's fleet
            # passed BOTH predicates above while the client gate
            # (vehicleWriteGate.canMutateEnrollment, Group 8) denied it. The only
            # thing preventing that today is that every seeded account in those groups
            # also happens to carry fleet-viewer — an operational coincidence, not a
            # control, and one with no test pinning it.
            #
            # A hidden button is not the boundary. This makes the server agree with
            # the client gate rather than relying on the account seeding to hold.
            # Mirrors `_is_dispatch_caller` at the dispatch endpoint in this file.
            _is_dtc_write_caller = is_admin or ('fleet-operator' in user_groups)
            if not _is_dtc_write_caller:
                return {'statusCode': 403, 'headers': cors_headers,
                        'body': json.dumps({
                            'error': 'Clearing a DTC requires fleet-operator or platform-admin.',
                        })}
            path_parts = path.split('/')
            # /api/v1/vehicles/{vehicleId}/dtcs/{dtcId}
            vehicle_id = path_parts[4]
            dtc_id = path_parts[6]

            # Fleet-scope check — IDOR fix (issues/2026-08-10-dtc-endpoint-idor).
            # _deny_viewer() above blocks the read-only role; this check blocks
            # callers scoped to a different fleet from mutating another fleet's DTCs.
            # Role and scope are independent guards — both are required.
            # Pattern matches `:2325` (driver trips) and `:2642` (driver PUT).
            if not has_unscoped_access:
                _vt_dtc_patch = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
                _vr_dtc_patch = _vt_dtc_patch.get_item(Key={'vehicleId': vehicle_id})
                if 'Item' not in _vr_dtc_patch:
                    return {'statusCode': 404, 'headers': cors_headers,
                            'body': json.dumps({'error': f'Vehicle {vehicle_id} not found'})}
                _fleet_id_dtc_patch = _vr_dtc_patch['Item'].get('fleetId')
                if not _fleet_id_dtc_patch:
                    return {'statusCode': 403, 'headers': cors_headers,
                            'body': json.dumps({'error': 'Access denied to this fleet'})}
                denied = _check_fleet_access(_fleet_id_dtc_patch)
                if denied: return denied

            try:
                body = json.loads(event.get('body', '{}') or '{}')
                related_service_id = body.get('relatedServiceId', '')
                # Optional attestation from the operator-facing Clear DTC modal.
                # Matches the shape written by command_response_handler.py:541 so a
                # platform-annotated clear is distinguishable from an unattested one
                # (spec § D-3 / task 15.6 Critical 3).
                #
                # ── FG17/W1: the client-supplied identity is NOT trusted ──────────
                # Security review of Groups 5-7 found that task 15.6 matched the
                # vehicle path's FIELD NAMES but not its TRUST MODEL. The vehicle
                # path server-overwrites user_email and timestamp_ms from the Cognito
                # claim (commands_lambda.py:961-963, "HARD GATE I audit integrity
                # depends on this"); this path stored body.get('clearedAttestation')
                # verbatim, so any signed-in caller could record a clear of a CRITICAL
                # fault code under another operator's email. The forged value then
                # reads as that person's certification of a repair.
                #
                # Same two overwrites as the vehicle path, for the same reason, plus a
                # length cap on the free-text note: it is the one attacker-controlled
                # field that legitimately remains, and an uncapped string is stored
                # verbatim in an audit record.
                cleared_attestation = body.get('clearedAttestation')
                if isinstance(cleared_attestation, dict):
                    cleared_attestation = dict(cleared_attestation)  # don't mutate the request body
                    cleared_attestation['user_email'] = user_email or 'operator'
                    cleared_attestation['timestamp_ms'] = int(
                        datetime.now(timezone.utc).timestamp() * 1000
                    )
                    _att_text = cleared_attestation.get('text')
                    if isinstance(_att_text, str):
                        # Keep printable characters and newlines; drop other control
                        # characters. 2000 chars is well beyond any legitimate repair
                        # note and bounds what lands in the audit row.
                        cleared_attestation['text'] = ''.join(
                            c for c in _att_text if c == '\n' or c.isprintable()
                        )[:2000]
                    elif _att_text is not None:
                        # SR cycle 2, S1: a non-string `text` (dict/list/number) bypassed
                        # the cap and strip above, so an arbitrary nested structure could
                        # land in the audit row. Identity is server-set either way, so
                        # this is audit-shape pollution rather than forgery — but the
                        # field has one legitimate type and anything else is a malformed
                        # request, not a repair note.
                        cleared_attestation['text'] = ''
                elif cleared_attestation is not None:
                    # A non-dict attestation is a malformed request, not an audit record.
                    # Drop it rather than storing an arbitrary client-supplied type.
                    cleared_attestation = None

                stage = os.environ.get('DEPLOYMENT_STAGE', 'prod')
                dtc_table = dynamodb.Table(
                    os.environ.get('DTC_HISTORY_TABLE_NAME', f'cms-{stage}-storage-dtc-history')
                )
                # Look up the row by vehicleId + dtcId to recover timestamp.
                # Paginated newest-first: our DTC is almost certainly recent,
                # but VEH-0025 has hundreds of historical rows and
                # FilterExpression applies AFTER the page-size Limit cut. A
                # too-small Limit would miss the match. See the equivalent
                # helper in _approve_dtc_action_followups for the same
                # pattern.
                items = []
                kwargs = {
                    'KeyConditionExpression': 'vehicleId = :v',
                    'FilterExpression': 'dtcId = :d',
                    'ExpressionAttributeValues': {':v': vehicle_id, ':d': dtc_id},
                    'ScanIndexForward': False,  # newest first
                    'Limit': 500,
                }
                resp = dtc_table.query(**kwargs)
                items.extend(resp.get('Items', []))
                for _ in range(5):
                    if items or 'LastEvaluatedKey' not in resp:
                        break
                    kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']
                    resp = dtc_table.query(**kwargs)
                    items.extend(resp.get('Items', []))
                if not items:
                    return {'statusCode': 404, 'headers': cors_headers,
                            'body': json.dumps({'error': f'DTC {dtc_id} not found on {vehicle_id}'})}
                # Most-recent match — defensive against duplicate rows.
                latest = max(items, key=lambda x: int(x.get('timestamp', 0)))

                # Every active row of the code, not only this one
                # (issues/2026-10-05-remote-clear-misses-legacy-active-rows): an older
                # active row of the same code would otherwise become the one every
                # reader shows. Rows already cleared keep their record, so "Mark
                # cleared" on a remote clear (CLEARED_REMOTE) no longer overwrites its
                # clearedBy and attestation.
                _code_dtc = latest.get('code')
                _rows_dtc = (dtc_clear.code_rows(dtc_table, vehicle_id, _code_dtc)
                             if isinstance(_code_dtc, str) and _code_dtc else [latest])
                if not any(r.get('timestamp') == latest.get('timestamp') for r in _rows_dtc):
                    _rows_dtc.append(latest)
                _targets_dtc = dtc_clear.active(_rows_dtc)
                _latest_was_cleared = vehicle_health._row_is_cleared(latest)
                _latest_status = str(latest.get('status') or '').upper()
                _status_out = (_latest_status if _latest_was_cleared
                               and _latest_status in vehicle_health._CLEARED_STATUSES else 'CLEARED')

                if not _targets_dtc:
                    # Idempotency: already cleared. Return 200 so the UI
                    # doesn't surface an error on a re-click.
                    _idem_body = {
                        'dtcId': dtc_id,
                        'vehicleId': vehicle_id,
                        'status': _status_out,
                        'idempotent': True,
                        'alertsCompleted': 0,
                    }
                    # Also complete the code's open alerts, so a retry repairs an alert
                    # write that failed on the first clear (spec 2026-11-12-dtc-clear-
                    # completes-alert); the alert PATCH route's form, conditioned writes.
                    if isinstance(_code_dtc, str) and _code_dtc:
                        _alerts_tbl_idem = dynamodb.Table(
                            os.environ.get('MAINTENANCE_ALERTS_TABLE_NAME',
                                           f'cms-{stage}-storage-maintenance-alerts')
                        )
                        _idem_completed, _idem_errors = dtc_clear.complete_code_alerts(
                            _alerts_tbl_idem, vehicle_id, _code_dtc,
                            datetime.now(timezone.utc).isoformat(),
                        )
                        _idem_body['alertsCompleted'] = _idem_completed
                        if _idem_errors:
                            _idem_body['alertCompletionErrors'] = _idem_errors
                        dtc_clear.emit_alert_completion_failed(stage, _idem_errors, 'main_api')
                    return {'statusCode': 200, 'headers': cors_headers,
                            'body': json.dumps(_idem_body)}

                now_iso = datetime.now(timezone.utc).isoformat()
                update_expr = (
                    'SET #s = :s, clearedDate = :c, relatedServiceId = :r, clearedBy = :cb'
                    + (', clearedAttestation = :cat' if cleared_attestation else '')
                    + ' REMOVE activeCode'
                )
                expr_values = {
                    ':s': 'CLEARED',
                    ':c': now_iso,
                    ':r': related_service_id,
                    ':cb': user_email or 'operator',
                }
                if cleared_attestation:
                    expr_values[':cat'] = cleared_attestation
                _cleared_n = sum(1 for r in _targets_dtc
                                 if dtc_clear.mark_cleared(dtc_table, r, update_expr, expr_values))
                # Then the code's open alerts (spec 2026-11-12-dtc-clear-completes-alert):
                # only after every row write above returned, so a code still active in
                # CMS is never hidden from DMS; an alert failure never fails the clear.
                _alert_completed_n, _alert_errors_n = 0, 0
                if isinstance(_code_dtc, str) and _code_dtc:
                    _alerts_tbl_dtc = dynamodb.Table(
                        os.environ.get('MAINTENANCE_ALERTS_TABLE_NAME',
                                       f'cms-{stage}-storage-maintenance-alerts')
                    )
                    _alert_completed_n, _alert_errors_n = dtc_clear.complete_code_alerts(
                        _alerts_tbl_dtc, vehicle_id, _code_dtc, now_iso,
                    )
                _active_body = {
                    'dtcId': dtc_id,
                    'vehicleId': vehicle_id,
                    'status': _status_out,
                    'clearedDate': now_iso,
                    'relatedServiceId': related_service_id,
                    'rowsCleared': _cleared_n,
                    'alertsCompleted': _alert_completed_n,
                }
                if _alert_errors_n:
                    _active_body['alertCompletionErrors'] = _alert_errors_n
                dtc_clear.emit_alert_completion_failed(stage, _alert_errors_n, 'main_api')
                return {'statusCode': 200, 'headers': cors_headers,
                        'body': json.dumps(_active_body)}
            except Exception as e:
                import traceback
                print(f"PATCH dtc failed: {e}\n{traceback.format_exc()}")
                return {'statusCode': 500, 'headers': cors_headers,
                        'body': json.dumps({'error': f'Failed to clear DTC: {str(e)}'})}

        # POST /api/v1/vehicles/{vehicleId}/dtcs/{dtcId}/schedule-service
        # Schedule a service appointment for an ACTIVE DTC without clearing it.
        # The DTC stays ACTIVE; only relatedServiceId is stamped on the row.
        # 403 viewer, 404 DTC not found, 409 already scheduled (idempotent).
        if (path.startswith('/api/v1/vehicles/') and '/dtcs/' in path
                and path.endswith('/schedule-service') and method == 'POST'):
            denied = _deny_viewer()
            if denied:
                return denied
            # ── Write-caller role check (Group 8 security review, Warning 1) ──
            # Same gap as the PATCH above (closed in `_deny_viewer()` since
            # 2026-10-05): it admitted dispatcher, product-engineer and connect-agent,
            # which the client gate denies.
            # Scheduling service creates a service record and stamps the DTC row,
            # so it is a write and takes the same role check.
            _is_sched_write_caller = is_admin or ('fleet-operator' in user_groups)
            if not _is_sched_write_caller:
                return {'statusCode': 403, 'headers': cors_headers,
                        'body': json.dumps({
                            'error': 'Scheduling service requires fleet-operator or platform-admin.',
                        })}
            path_parts = path.split('/')
            # /api/v1/vehicles/{vehicleId}/dtcs/{dtcId}/schedule-service
            vehicle_id = path_parts[4]
            dtc_id = path_parts[6]

            # Fleet-scope check — IDOR fix (issues/2026-08-10-dtc-endpoint-idor).
            # schedule-service mutates DTCs and creates service records; scope is required.
            # Same fail-closed pattern as GET (:4837) and PATCH (:4962).
            if not has_unscoped_access:
                _vt_sched = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
                _vr_sched = _vt_sched.get_item(Key={'vehicleId': vehicle_id})
                if 'Item' not in _vr_sched:
                    return {'statusCode': 404, 'headers': cors_headers,
                            'body': json.dumps({'error': f'Vehicle {vehicle_id} not found'})}
                _fleet_id_sched = _vr_sched['Item'].get('fleetId')
                if not _fleet_id_sched:
                    return {'statusCode': 403, 'headers': cors_headers,
                            'body': json.dumps({'error': 'Access denied to this fleet'})}
                denied = _check_fleet_access(_fleet_id_sched)
                if denied: return denied

            try:
                body = json.loads(event.get('body', '{}') or '{}')
                notes = body.get('notes')

                stage = os.environ.get('DEPLOYMENT_STAGE', 'prod')
                dtc_table = dynamodb.Table(
                    os.environ.get('DTC_HISTORY_TABLE_NAME', f'cms-{stage}-storage-dtc-history')
                )
                # Recover the DTC row (vehicleId, timestamp) via vehicleId Query + dtcId filter.
                items = []
                kwargs = {
                    'KeyConditionExpression': 'vehicleId = :v',
                    'FilterExpression': 'dtcId = :d',
                    'ExpressionAttributeValues': {':v': vehicle_id, ':d': dtc_id},
                    'ScanIndexForward': False,
                    'Limit': 500,
                }
                resp = dtc_table.query(**kwargs)
                items.extend(resp.get('Items', []))
                for _ in range(5):
                    if items or 'LastEvaluatedKey' not in resp:
                        break
                    kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']
                    resp = dtc_table.query(**kwargs)
                    items.extend(resp.get('Items', []))
                if not items:
                    return {'statusCode': 404, 'headers': cors_headers,
                            'body': json.dumps({'error': f'DTC {dtc_id} not found on {vehicle_id}'})}
                latest = max(items, key=lambda x: int(x.get('timestamp', 0)))

                # 409 idempotent — already has a service row
                existing_sid = latest.get('relatedServiceId', '')
                if existing_sid:
                    return {'statusCode': 409, 'headers': cors_headers,
                            'body': json.dumps({'serviceId': existing_sid,
                                                'vehicleId': vehicle_id,
                                                'dtcId': dtc_id,
                                                'relatedServiceId': existing_sid,
                                                'status': latest.get('status', 'ACTIVE'),
                                                'message': 'service already scheduled'})}

                now_iso = datetime.now(timezone.utc).isoformat()
                result = _create_service_for_dtc(
                    action_id=None,
                    vehicle_id=vehicle_id,
                    vin=latest.get('vin', ''),
                    dtc_id=dtc_id,
                    dtc_code=latest.get('code', ''),
                    system=latest.get('system', ''),
                    severity=latest.get('severity', 'HIGH'),
                    resolver=user_email or 'operator',
                    resolved_at_iso=now_iso,
                    dtc_human_desc=latest.get('description'),
                    notes=notes,
                )
                service_id = result['serviceId']

                # Stamp relatedServiceId on the DTC — status stays ACTIVE, activeCode stays.
                dtc_table.update_item(
                    Key={
                        'vehicleId': latest['vehicleId'],
                        'timestamp': latest['timestamp'],
                    },
                    UpdateExpression='SET relatedServiceId = :r',
                    ExpressionAttributeValues={':r': service_id},
                )

                return {'statusCode': 201, 'headers': cors_headers,
                        'body': json.dumps({
                            'serviceId': service_id,
                            'vehicleId': vehicle_id,
                            'dtcId': dtc_id,
                            'relatedServiceId': service_id,
                            'status': 'ACTIVE',
                        })}
            except Exception as e:
                import traceback
                print(f"POST schedule-service failed: {e}\n{traceback.format_exc()}")
                return {'statusCode': 500, 'headers': cors_headers,
                        'body': json.dumps({'error': f'Failed to schedule service: {str(e)}'})}

        # Handle individual trip detail endpoint
        if path.startswith('/api/v1/vehicles/') and '/trips/' in path and method == 'GET':
            path_parts = path.split('/')
            vehicle_id = path_parts[4]  # /api/v1/vehicles/{vehicleId}/trips/{tripId}
            trip_id = path_parts[6]
            
            try:
                trips_table = dynamodb.Table(os.environ.get('TRIPS_TABLE_NAME'))
                
                # Since trips table has composite key (tripId + timestamp), we need to query by tripId
                response = trips_table.query(
                    KeyConditionExpression='tripId = :trip_id',
                    ExpressionAttributeValues={':trip_id': trip_id}
                )
                
                # Fleet scope, on the trip's OWN vehicle (spec
                # 2026-09-30-cms-vehicle-detail-ia, Task 5.2b). This route had no
                # guard, and the trip is read by tripId alone, so the URL's vehicle
                # id proves nothing about it. A scoped caller gets 403 for a trip
                # that does not exist as well as for one whose vehicle is outside
                # their fleets, so trip ids cannot be probed. Unscoped callers keep
                # the 404s below.
                if not has_unscoped_access:
                    _trip_rows = response.get('Items') or []
                    _trip_vid = _trip_rows[0].get('vehicleId') if _trip_rows else None
                    _vehicle_td = (dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME')).get_item(
                        Key={'vehicleId': _trip_vid}).get('Item') if _trip_vid else None)
                    _fleet_td = (_vehicle_td or {}).get('fleetId')
                    if not _fleet_td:
                        return {'statusCode': 403, 'headers': cors_headers,
                                'body': json.dumps({'error': 'Access denied to this fleet'})}
                    denied = _check_fleet_access(_fleet_td)
                    if denied:
                        return denied
                
                if not response['Items']:
                    return {
                        'statusCode': 404,
                        'headers': cors_headers,
                        'body': json.dumps({'error': f'Trip {trip_id} not found'})
                    }
                
                # Get the first (and should be only) trip
                trip = response['Items'][0]
                
                # Convert timestamp fields to seconds if they're in milliseconds (for frontend compatibility)
                if 'startTime' in trip and trip['startTime']:
                    try:
                        start_timestamp = int(trip['startTime'])
                        # If timestamp is in milliseconds (13+ digits), convert to seconds
                        if start_timestamp > 9999999999:  # More than 10 digits = milliseconds
                            trip['startTime'] = start_timestamp // 1000
                    except (ValueError, TypeError):
                        pass
                
                if 'endTime' in trip and trip['endTime']:
                    try:
                        end_timestamp = int(trip['endTime'])
                        # If timestamp is in milliseconds (13+ digits), convert to seconds
                        if end_timestamp > 9999999999:  # More than 10 digits = milliseconds
                            trip['endTime'] = end_timestamp // 1000
                    except (ValueError, TypeError):
                        pass
                
                # Verify the trip belongs to the requested vehicle
                if trip.get('vehicleId') != vehicle_id:
                    return {
                        'statusCode': 404,
                        'headers': cors_headers,
                        'body': json.dumps({'error': f'Trip {trip_id} not found for vehicle {vehicle_id}'})
                    }
                
                # Resolve driver name from drivers table. Handles both
                # canonical DRV-NNNN IDs and legacy DRIVER-NN IDs (the
                # latter gets normalised by zero-padding the number).
                # Mirrors the logic in /api/v1/vehicles/{id}/trips list
                # endpoint so the two stay consistent. Added 2026-05-04.
                raw_did = trip.get('driverId')
                canon_did = _canonical_driver_id(raw_did)
                # Prefer the name already stored on the trip row. TripProcessor
                # writes driverName at trip creation, so re-deriving it is
                # unnecessary work that can only lose information — and did:
                # this row held 'Marcus Reyes' while the response carried the ID.
                stored_name = trip.get('driverName')
                if stored_name and not _looks_like_driver_id(stored_name):
                    trip['driverName'] = stored_name.strip()
                elif canon_did:
                    try:
                        drivers_table = dynamodb.Table(os.environ.get('DRIVERS_TABLE_NAME'))
                        dr = drivers_table.get_item(
                            Key={'driverId': canon_did},
                            ProjectionExpression='firstName, lastName',
                        )
                        if 'Item' in dr:
                            first = (dr['Item'].get('firstName') or '').strip()
                            last = (dr['Item'].get('lastName') or '').strip()
                            full = f'{first} {last}'.strip()
                            if full:
                                trip['driverName'] = full
                            else:
                                trip['driverName'] = canon_did
                        else:
                            # Driver ID resolves to a shape but no row — show raw ID.
                            trip['driverName'] = raw_did
                    except Exception as e:
                        print(f'vehicle-trip-detail: driver lookup failed for {canon_did}: {e}')
                        trip['driverName'] = raw_did
                elif raw_did:
                    # Non-canonical format we don't recognise — just show it.
                    trip['driverName'] = raw_did
                else:
                    # --- Fallback (2026-05-04): use currently-assigned
                    # driver for this vehicle when the trip has no
                    # driverId. TripProcessor historically didn't
                    # populate driverId on trip creation when the
                    # incoming telemetry lacked it, leaving us with
                    # many trips where the driver is "Unknown" on the
                    # UI despite there being exactly one assigned
                    # driver per our 1:1 invariant. Look up that driver
                    # and render their name. The write-time fix on
                    # TripProcessor removes the need for this fallback
                    # going forward, but it's kept so historical trips
                    # render correctly. ---
                    try:
                        drivers_table = dynamodb.Table(os.environ.get('DRIVERS_TABLE_NAME'))
                        # vehicle_id is already set from path_parts above.
                        # Full scan with pagination (DDB scan Limit is
                        # applied before FilterExpression — setting it
                        # small caused our filter to miss drivers that
                        # appear later in the table). Small table (75
                        # rows), 1:1 invariant → at most one match.
                        _assignment_items = []
                        _kwargs = {
                            'FilterExpression': 'assignedVehicleId = :v',
                            'ExpressionAttributeValues': {':v': vehicle_id},
                            'ProjectionExpression': 'driverId, firstName, lastName',
                        }
                        _resp = drivers_table.scan(**_kwargs)
                        _assignment_items.extend(_resp.get('Items', []))
                        for _ in range(10):  # defensive bound
                            if 'LastEvaluatedKey' not in _resp:
                                break
                            _kwargs['ExclusiveStartKey'] = _resp['LastEvaluatedKey']
                            _resp = drivers_table.scan(**_kwargs)
                            _assignment_items.extend(_resp.get('Items', []))
                        if _assignment_items:
                            _d = _assignment_items[0]
                            first = (_d.get('firstName') or '').strip()
                            last = (_d.get('lastName') or '').strip()
                            full = f'{first} {last}'.strip()
                            if full:
                                trip['driverName'] = full
                                trip['driverId'] = _d.get('driverId')
                                trip['driverSource'] = 'vehicle-assignment'
                            else:
                                trip['driverName'] = 'Unassigned'
                        else:
                            trip['driverName'] = 'Unassigned'
                    except Exception as e:
                        print(f'vehicle-trip-detail: assignment fallback failed for {vehicle_id}: {e}')
                        trip['driverName'] = 'Unassigned'
                
                # Get safety events for this trip (by time range, not tripId)
                try:
                    safety_events_table = dynamodb.Table(os.environ.get('SAFETY_EVENTS_TABLE_NAME'))
                    trip_start = int(trip.get('startTime', 0))
                    trip_end = int(trip.get('endTime', 0)) or int(time.time() * 1000)
                    # Ensure milliseconds — safety events use ms timestamps
                    if trip_start < 9999999999:
                        trip_start *= 1000
                    if trip_end < 9999999999:
                        trip_end *= 1000
                    vid = trip.get('vehicleId', vehicle_id)
                    
                    if trip_start and vid:
                        safety_response = safety_events_table.query(
                            IndexName='vehicleId-timestamp-index',
                            KeyConditionExpression='vehicleId = :v AND #ts BETWEEN :s AND :e',
                            ExpressionAttributeNames={'#ts': 'timestamp'},
                            ExpressionAttributeValues={
                                ':v': vid,
                                ':s': trip_start,
                                ':e': trip_end,
                            }
                        )
                    else:
                        safety_response = {'Items': []}
                    
                    safety_events = safety_response.get('Items', [])
                    
                    # Normalize coordinate fields and fix missing longitude
                    route = trip.get('route', [])
                    for event in safety_events:
                        # Ensure both lat/lng and latitude/longitude are available
                        if 'lat' in event and 'latitude' not in event:
                            event['latitude'] = event['lat']
                        if 'lng' in event and 'longitude' not in event:
                            event['longitude'] = event['lng']
                        if 'latitude' in event and 'lat' not in event:
                            event['lat'] = event['latitude']
                        if 'longitude' in event and 'lng' not in event:
                            event['lng'] = event['longitude']
                        
                        # If longitude is missing, try to find matching route point
                        if ('lng' not in event or not event.get('lng')) and ('longitude' not in event or not event.get('longitude')):
                            event_lat = float(event.get('lat') or event.get('latitude', 0))
                            if event_lat and route:
                                # Find closest route point by latitude
                                closest_point = None
                                min_diff = float('inf')
                                for point in route:
                                    if 'lat' in point and 'lng' in point:
                                        point_lat = float(point['lat'])
                                        diff = abs(point_lat - event_lat)
                                        if diff < min_diff:
                                            min_diff = diff
                                            closest_point = point
                                
                                if closest_point and min_diff < 0.001:  # Within ~100m
                                    event['lng'] = float(closest_point['lng'])
                                    event['longitude'] = float(closest_point['lng'])
                                    print(f"🚨 Fixed missing longitude for event at lat {event_lat}: lng={event['lng']}")
                    
                    trip['safetyEvents'] = safety_events
                except Exception as e:
                    print(f"Error fetching safety events for trip {trip_id}: {e}")
                    trip['safetyEvents'] = []
                
                # Maintenance events not included in trip detail — not location-dependent
                trip['maintenanceEvents'] = []

                # Energy consumed over the trip, from the trip's own telemetry.
                #
                # Unlike safety events, telemetry DOES carry tripId and has a
                # `tripId-timestamp-index` GSI, so this is a real foreign-key read
                # rather than a time-window correlation.
                #
                # Best-effort: a telemetry failure must not take down trip detail,
                # same posture as the safety-events block above. `energy` is None
                # when no signal reports consumption, and the UI renders that as
                # "Not reported" rather than as zero.
                trip['energy'] = None
                try:
                    telemetry_table = dynamodb.Table(os.environ.get('TELEMETRY_TABLE_NAME'))
                    tele_kwargs = {
                        'IndexName': 'tripId-timestamp-index',
                        'KeyConditionExpression': 'tripId = :tid',
                        'ExpressionAttributeValues': {':tid': trip_id},
                        'ProjectionExpression': (
                            # powertrainEVStateOfCharge: history until vss_rename --rewrite-stores (T3.3)
                            '#ts, ev_soc, powertrainEVStateOfCharge, soc, fuelLevel'
                        ),
                        # `timestamp` is a DynamoDB reserved word.
                        'ExpressionAttributeNames': {'#ts': 'timestamp'},
                    }
                    tele_rows = []
                    # Page to exhaustion — a long trip exceeds the 1 MB page and a
                    # single-page read would silently truncate the series, making
                    # the delta WRONG rather than absent. The cap is a safety stop,
                    # not a design limit.
                    while True:
                        tele_resp = telemetry_table.query(**tele_kwargs)
                        tele_rows.extend(tele_resp.get('Items', []))
                        lek = tele_resp.get('LastEvaluatedKey')
                        if not lek or len(tele_rows) >= 20000:
                            break
                        tele_kwargs['ExclusiveStartKey'] = lek
                    tele_rows.sort(key=lambda r: int(r.get('timestamp') or 0))

                    # Pack capacity, needed only to express a state-of-charge delta
                    # in kWh. Looked up separately because the trip-detail handler
                    # does not otherwise read the vehicle row.
                    _capacity = None
                    try:
                        _v = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME')).get_item(
                            Key={'vehicleId': vehicle_id},
                            ProjectionExpression='batteryCapacityKwh',
                        )
                        _capacity = (_v.get('Item') or {}).get('batteryCapacityKwh')
                    except Exception as e:
                        print(f'trip-detail: battery capacity lookup failed for {vehicle_id}: {e}')

                    trip['energy'] = compute_trip_energy(
                        tele_rows, battery_capacity_kwh=_capacity,
                    )
                except Exception as e:
                    print(f'trip-detail: energy computation failed for {trip_id}: {e}')
                
                def decimal_default(obj):
                    from decimal import Decimal
                    if isinstance(obj, Decimal):
                        return int(obj) if obj % 1 == 0 else float(obj)
                    raise TypeError
                
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps(trip, default=decimal_default)
                }
                
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': f'Failed to fetch trip: {str(e)}'})
                }
        
        # Handle vehicle trips endpoint using GSI for efficient querying
        if path.startswith('/api/v1/vehicles/') and path.endswith('/trips') and method == 'GET':
            vehicle_id = path.split('/')[-2]
            # Fleet scope. This route had none: any signed-in scoped caller could
            # list any vehicle's trips. Found by spec 2026-09-30-cms-vehicle-detail-ia
            # (Group 3 review) and guarded in its Task 5.2b, because the vehicle
            # page's Trips & Safety tab reads it. Same guard as /safety-events.
            if not has_unscoped_access:
                _vehicle_tr = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME')).get_item(
                    Key={'vehicleId': vehicle_id}).get('Item')
                _fleet_tr = (_vehicle_tr or {}).get('fleetId')
                if not _fleet_tr:
                    return {'statusCode': 403, 'headers': cors_headers,
                            'body': json.dumps({'error': 'Access denied to this fleet'})}
                denied = _check_fleet_access(_fleet_tr)
                if denied:
                    return denied
            limit = int(query_params.get('limit', 20))
            page = int(query_params.get('page', 1))
            
            try:
                # Try to get cached total count first
                cache_table = dynamodb.Table(os.environ.get('DASHBOARD_METRICS_CACHE_TABLE'))
                cache_key = f'vehicle_trips_count_{vehicle_id}_v2'
                
                total_count = None
                try:
                    cache_response = cache_table.get_item(Key={'metricKey': cache_key})
                    if 'Item' in cache_response:
                        total_count = int(cache_response['Item']['totalCount'])
                except Exception:
                    pass
                
                trips_table = dynamodb.Table(os.environ.get('TRIPS_TABLE_NAME'))
                
                # If no cached count, use GSI to count efficiently
                if total_count is None:
                    total_count = 0
                    count_response = trips_table.query(
                        IndexName='vehicleId-index',
                        KeyConditionExpression='vehicleId = :vehicle_id',
                        ExpressionAttributeValues={':vehicle_id': vehicle_id},
                        Select='COUNT'
                    )
                    
                    total_count += count_response['Count']
                    
                    # Handle pagination for count if needed
                    while 'LastEvaluatedKey' in count_response:
                        count_response = trips_table.query(
                            IndexName='vehicleId-index',
                            KeyConditionExpression='vehicleId = :vehicle_id',
                            ExpressionAttributeValues={':vehicle_id': vehicle_id},
                            Select='COUNT',
                            ExclusiveStartKey=count_response['LastEvaluatedKey']
                        )
                        total_count += count_response['Count']
                    
                    print(f"DEBUG: Calculated total_count for {vehicle_id}: {total_count}")
                    
                    # Cache the result for 5 minutes (shorter cache for debugging)
                    try:
                        cache_table.put_item(
                            Item={
                                'metricKey': cache_key,
                                'totalCount': total_count,
                                'timestamp': int(time.time()),
                                'ttl': int(time.time()) + 300  # 5 minutes instead of 1 hour
                            }
                        )
                    except Exception as cache_error:
                        print(f"Cache error: {cache_error}")
                        pass
                
                # Fast path: use the sorted GSI and only fetch what we need.
                # Falls back to the old fetch-all-and-sort-in-memory path if the new
                # index isn't available (e.g. backfill in progress on a newly-added GSI).
                all_items = []
                page_items = []
                used_fast_path = False
                try:
                    # Skip over (page-1)*limit items by paginating at the DDB layer.
                    fast_kwargs = {
                        'IndexName': 'vehicleId-startTime-index',
                        'KeyConditionExpression': 'vehicleId = :vehicle_id',
                        'ExpressionAttributeValues': {':vehicle_id': vehicle_id},
                        'ScanIndexForward': False,  # newest first
                        'Limit': limit,
                    }
                    skip = (page - 1) * limit
                    if skip > 0:
                        # Walk forward to the requested page using COUNT-only queries,
                        # which are cheap (no item payloads).
                        skip_remaining = skip
                        last_key = None
                        while skip_remaining > 0:
                            skip_batch = min(skip_remaining, 1000)
                            skip_q = {
                                'IndexName': 'vehicleId-startTime-index',
                                'KeyConditionExpression': 'vehicleId = :vehicle_id',
                                'ExpressionAttributeValues': {':vehicle_id': vehicle_id},
                                'ScanIndexForward': False,
                                'Limit': skip_batch,
                                'Select': 'COUNT',
                            }
                            if last_key:
                                skip_q['ExclusiveStartKey'] = last_key
                            skip_r = trips_table.query(**skip_q)
                            last_key = skip_r.get('LastEvaluatedKey')
                            skip_remaining -= skip_r.get('Count', 0)
                            if not last_key:
                                break
                        if last_key:
                            fast_kwargs['ExclusiveStartKey'] = last_key
                    fast_resp = trips_table.query(**fast_kwargs)
                    page_items = fast_resp.get('Items', [])
                    used_fast_path = True
                except Exception as fast_err:
                    print(f"Fast path (vehicleId-startTime-index) failed; using fallback: {fast_err}")

                if not used_fast_path:
                    # Legacy fallback: fetch ALL trips for this vehicle, sort, slice.
                    query_kwargs = {
                        'IndexName': 'vehicleId-index',
                        'KeyConditionExpression': 'vehicleId = :vehicle_id',
                        'ExpressionAttributeValues': {':vehicle_id': vehicle_id},
                    }
                    response = trips_table.query(**query_kwargs)
                    all_items.extend(response.get('Items', []))
                    while 'LastEvaluatedKey' in response:
                        query_kwargs['ExclusiveStartKey'] = response['LastEvaluatedKey']
                        response = trips_table.query(**query_kwargs)
                        all_items.extend(response.get('Items', []))

                    # Sort descending by startTime
                    all_items.sort(key=lambda x: int(x.get('startTime', 0) or 0), reverse=True)

                    # Paginate in code
                    start_idx = (page - 1) * limit
                    page_items = all_items[start_idx:start_idx + limit]
                
                # Transform trips to only include essential fields
                trips = []
                safety_table = dynamodb.Table(os.environ.get('SAFETY_EVENTS_TABLE_NAME', 'cms-prod-storage-safety-events'))

                # Resolve driver names in ONE batch rather than per-row.
                # Background (2026-05-04): the previous implementation
                # (a) only attempted resolution when driverName started
                # with 'DRV-' so legacy 'DRIVER-046' style IDs rendered
                # as raw IDs, (b) did a fresh drivers_table.scan(Limit=50)
                # per trip when the row had no driver (N+1 problem), and
                # (c) persisted a randomly-picked driver back to the trip
                # row, which both fabricated data and failed silently
                # because the UpdateItem used a composite key the trips
                # table doesn't actually have.
                #
                # New approach: collect distinct canonical driverIds
                # across the page, BatchGetItem them in one call, then
                # render. Legacy 'DRIVER-NNN' maps to 'DRV-NNNN' via
                # zero-pad of the trailing number — verified 50/50 match
                # in the current data. Rows with no driverId render as
                # 'Unassigned' rather than a fabricated name; rows whose
                # driverId doesn't resolve render as the raw ID so it's
                # visibly "something real but unknown" rather than a lie.
                distinct_driver_ids = []
                _seen = set()
                for trip in page_items:
                    did = _canonical_driver_id(trip.get('driverId'))
                    if did and did not in _seen:
                        distinct_driver_ids.append(did)
                        _seen.add(did)

                driver_name_by_id: dict = {}
                if distinct_driver_ids:
                    drivers_table_name = os.environ.get('DRIVERS_TABLE_NAME')
                    try:
                        # BatchGetItem in chunks of 100 (AWS limit).
                        for i in range(0, len(distinct_driver_ids), 100):
                            chunk = distinct_driver_ids[i:i + 100]
                            br = dynamodb.batch_get_item(
                                RequestItems={
                                    drivers_table_name: {
                                        'Keys': [{'driverId': d} for d in chunk],
                                        'ProjectionExpression': 'driverId, firstName, lastName',
                                    }
                                }
                            )
                            for di in (br.get('Responses', {}) or {}).get(drivers_table_name, []):
                                fn = (di.get('firstName') or '').strip()
                                ln = (di.get('lastName') or '').strip()
                                full = f'{fn} {ln}'.strip()
                                driver_name_by_id[di.get('driverId')] = full or di.get('driverId')
                    except Exception as e:
                        # Best-effort — if BatchGet fails, rows render
                        # with raw IDs and we log the error. Never fatal.
                        print(f'vehicle-trips: driver-name batch lookup failed: {e}')

                # Vehicle-assignment fallback (2026-05-04): TripProcessor
                # historically didn't always populate driverId on trip
                # creation (e.g. when telemetry lacked the field). The
                # 1:1 invariant means there's exactly one driver assigned
                # to any vehicle at a time, so for trips without a
                # driverId we fall back to the currently-assigned driver
                # of the vehicle. We look up the assigned driver ONCE
                # per request (the list is vehicle-scoped, so it's
                # constant across all trips on the page) and reuse.
                # Note: DDB scan Limit is applied BEFORE FilterExpression,
                # so we paginate fully rather than setting a small Limit.
                # The drivers table is small (~75 rows) and the 1:1
                # invariant ensures at most one match — this stays cheap.
                assigned_driver_fallback = None
                try:
                    drivers_table_name = os.environ.get('DRIVERS_TABLE_NAME')
                    drivers_table = dynamodb.Table(drivers_table_name)
                    _assignment_items = []
                    _kwargs = {
                        'FilterExpression': 'assignedVehicleId = :v',
                        'ExpressionAttributeValues': {':v': vehicle_id},
                        'ProjectionExpression': 'driverId, firstName, lastName',
                    }
                    _resp = drivers_table.scan(**_kwargs)
                    _assignment_items.extend(_resp.get('Items', []))
                    for _ in range(10):
                        if 'LastEvaluatedKey' not in _resp:
                            break
                        _kwargs['ExclusiveStartKey'] = _resp['LastEvaluatedKey']
                        _resp = drivers_table.scan(**_kwargs)
                        _assignment_items.extend(_resp.get('Items', []))
                    if _assignment_items:
                        _d = _assignment_items[0]
                        first = (_d.get('firstName') or '').strip()
                        last = (_d.get('lastName') or '').strip()
                        full = f'{first} {last}'.strip()
                        if full or _d.get('driverId'):
                            assigned_driver_fallback = {
                                'driverId': _d.get('driverId'),
                                'name': full or _d.get('driverId'),
                            }
                except Exception as e:
                    print(f'vehicle-trips: assigned-driver fallback lookup failed for {vehicle_id}: {e}')

                for trip in page_items:
                    # Count safety events within trip time range
                    safety_events_count = 0
                    t_start = trip.get('startTime')
                    t_end = trip.get('endTime') or trip.get('completedAt')
                    t_vid = trip.get('vehicleId')
                    if t_start and t_vid:
                        try:
                            s = int(t_start)
                            e = int(t_end) if t_end else int(time.time() * 1000)
                            if s < 9999999999: s *= 1000
                            if e < 9999999999: e *= 1000
                            se_kwargs = {
                                'IndexName': 'vehicleId-timestamp-index',
                                'KeyConditionExpression': 'vehicleId = :v AND #ts BETWEEN :s AND :e',
                                'ExpressionAttributeNames': {'#ts': 'timestamp'},
                                'ExpressionAttributeValues': {
                                    ':v': t_vid,
                                    ':s': s,
                                    ':e': e,
                                },
                                'Select': 'COUNT',
                            }
                            safety_events_count = safety_table.query(**se_kwargs).get('Count', 0)
                        except Exception:
                            pass

                    # Resolve driver name. Preference order:
                    #   0. driverName already stored on the trip row, when it is
                    #      a name and not an ID. TripProcessor writes it at trip
                    #      creation; re-deriving it can only lose information,
                    #      and did — rows held 'Marcus Reyes' while the response
                    #      carried 'DRV-MRDN-0015'.
                    #   1. known driverId on the trip → full name from
                    #      batched lookup
                    #   2. driverId present but not found in drivers
                    #      table → raw ID (visible, honest)
                    #   3. no driverId → currently-assigned driver of
                    #      this vehicle (1:1 invariant) if any
                    #   4. nothing known → 'Unassigned'
                    #
                    # Note on 2: the frontend does NOT render a raw ID — it treats
                    # a DRV-prefixed value as unassigned — so this branch reads as
                    # "Unassigned" in the UI rather than as the honest ID this
                    # comment intends. The contract mismatch is recorded in
                    # issues/2026-09-23-driver-id-canonicaliser-rejects-non-numeric-ids/;
                    # `driverId` is now emitted alongside so the UI can link to the
                    # driver regardless of whether the name resolved.
                    raw_did = trip.get('driverId')
                    canon_did = _canonical_driver_id(raw_did)
                    stored_name = trip.get('driverName')
                    if stored_name and not _looks_like_driver_id(stored_name):
                        driver_name = stored_name.strip()
                    elif canon_did and canon_did in driver_name_by_id:
                        driver_name = driver_name_by_id[canon_did]
                    elif raw_did:
                        driver_name = raw_did
                    elif assigned_driver_fallback:
                        driver_name = assigned_driver_fallback['name']
                    else:
                        driver_name = 'Unassigned'
                    
                    # Convert timestamp fields from milliseconds to seconds if needed
                    start_time = trip.get('startTime')
                    if start_time:
                        try:
                            start_timestamp = int(start_time)
                            # If timestamp is in milliseconds (13+ digits), convert to seconds
                            if start_timestamp > 9999999999:
                                start_time = start_timestamp // 1000
                        except (ValueError, TypeError):
                            pass
                    
                    end_time = trip.get('endTime')
                    if end_time:
                        try:
                            end_timestamp = int(end_time)
                            # If timestamp is in milliseconds (13+ digits), convert to seconds
                            if end_timestamp > 9999999999:
                                end_time = end_timestamp // 1000
                        except (ValueError, TypeError):
                            pass
                    
                    trips.append({
                        'tripId': trip.get('tripId'),
                        'vehicleId': trip.get('vehicleId'),
                        'startTime': start_time,
                        'endTime': end_time or trip.get('completedAt'),
                        'duration': (trip.get('durationMs', 0) / 1000 / 60) if trip.get('durationMs') else 0,  # Convert ms to minutes
                        'distance': trip.get('totalDistance', trip.get('distance', 0)),
                        'maxSpeed': trip.get('maxSpeed', 0),
                        'avgSpeed': trip.get('averageSpeed', trip.get('avgSpeed', 0)),
                        'fuelConsumption': trip.get('currentFuelLevel', trip.get('fuelConsumption', 0)),
                        'driverName': driver_name,
                        # Emitted so the UI can link to the driver's detail page
                        # even when the NAME could not be resolved — the case the
                        # user hit, where the row rendered as "Unassigned" with no
                        # way to reach the driver it actually had. Canonical key
                        # first so the link resolves for legacy DRIVER-54 forms too.
                        'driverId': canon_did or raw_did
                                    or (assigned_driver_fallback or {}).get('driverId'),
                        'driverScore': trip.get('driverScore', 0),
                        'safetyEventsCount': safety_events_count
                    })
                
                has_next_page = (page * limit) < total_count
                
                def decimal_default(obj):
                    from decimal import Decimal
                    if isinstance(obj, Decimal):
                        return int(obj) if obj % 1 == 0 else float(obj)
                    raise TypeError
                
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'trips': trips,
                        'total': total_count,
                        'page': page,
                        'limit': limit,
                        'vehicleId': vehicle_id,
                        'hasNextPage': has_next_page,
                        'hasPrevPage': page > 1
                    }, default=decimal_default)
                }
                
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': f'Failed to fetch trips: {str(e)}'})
                }
        
        # Carmaker's connectivity platform (spec
        # 2026-10-26-fleet-connectivity-panel D2, D5, D6). Placed ABOVE the
        # generic ``GET /api/v1/vehicles/{id}`` so the signed read runs before
        # the catch-all vehicle-detail path (which would return a different
        # row for the same path).
        #
        # Decisions.md Q3: CMS alone enforces fleet ownership. A scoped
        # caller who may not see this vehicle gets 403 with body key set
        # exactly ``{"error"}`` and the platform is NEVER called. Mutating
        # this guard — removing it, flipping the fleet check, letting a
        # fleetless car through — is caught by TestFleetScope in
        # test_vehicle_connectivity.py (strengthened methods
        # test_other_fleet_scoped_403_no_call,
        # test_fleetless_vehicle_scoped_403_no_call,
        # test_missing_vehicle_scoped_403_no_call); M-scope-1/2/3 recorded
        # in the spec's decisions.md.
        #
        # ``_check_fleet_access(None)`` allows, so the fleetless case is
        # checked explicitly here (same pattern as /findings, /dtcs,
        # /recalls — see issues/2026-10-01-vehicle-write-and-alert-routes-
        # no-fleet-check).
        if path.startswith('/api/v1/vehicles/') and path.endswith('/connectivity') and method == 'GET':
            vehicle_id = path.split('/')[-2]
            _conn_url = connectivity_platform.platform_url(os.environ)
            if not _conn_url:
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({'configured': False}),
                }
            _vehicle_conn = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME')).get_item(
                Key={'vehicleId': vehicle_id}).get('Item')
            if not has_unscoped_access:
                _fleet_conn = (_vehicle_conn or {}).get('fleetId')
                if not _fleet_conn:
                    return {
                        'statusCode': 403,
                        'headers': cors_headers,
                        'body': json.dumps({'error': 'Access denied to this fleet'}),
                    }
                denied = _check_fleet_access(_fleet_conn)
                if denied:
                    return denied
            if _vehicle_conn is None:
                return {
                    'statusCode': 404,
                    'headers': cors_headers,
                    'body': json.dumps({'error': f'Vehicle {vehicle_id} not found'}),
                }
            _conn_status, _conn_body = connectivity_platform.read_for_vehicle(
                _conn_url, _vehicle_conn.get('vin'),
            )
            return {
                'statusCode': _conn_status,
                'headers': cors_headers,
                'body': json.dumps(_conn_body),
            }

        # GET /api/v1/vehicles/{vehicleId}/critical-events
        # Fleet-scoped read: _deny_vehicle_out_of_scope gates on the vehicle's
        # fleet (spec S7).  Open episodes first, then last 30 days; evidence
        # and coverage included.  A fleetless car is refused for scoped callers.
        if (path.startswith('/api/v1/vehicles/')
                and path.endswith('/critical-events')
                and method == 'GET'):
            try:
                _ce_vehicle_id = path.split('/')[-2]
                _ce_vehicles_table = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
                _ce_vehicle_resp = _ce_vehicles_table.get_item(Key={'vehicleId': _ce_vehicle_id})
                _ce_vehicle_item = _ce_vehicle_resp.get('Item')
                # S7: use _deny_vehicle_out_of_scope (index.py ~2398), not a
                # fleet-id comparison.  Unscoped callers pass; scoped callers
                # without the car's fleet get 403.
                _ce_scope_denied = _deny_vehicle_out_of_scope(_ce_vehicle_item)
                if _ce_scope_denied:
                    return _ce_scope_denied
                _ce_episodes_table_name = os.environ.get('CRITICAL_EVENTS_TABLE_NAME')
                if not _ce_episodes_table_name:
                    return {
                        'statusCode': 503,
                        'headers': cors_headers,
                        'body': json.dumps({'error': 'Critical events not configured on this stage'}),
                    }
                _ce_episodes_table = dynamodb.Table(_ce_episodes_table_name)
                _ce_body = critical_events_routes.get_vehicle_critical_events(
                    _ce_vehicle_id, _ce_episodes_table
                )
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps(_ce_body),
                }
            except Exception as e:  # noqa: BLE001 — no exception text to the caller
                return _critical_events_internal_error(
                    'GET /api/v1/vehicles/{id}/critical-events', e, context, cors_headers
                )

        # GET /api/v1/vehicles/{vehicleId}/last-known-state
        # Fleet-scoped read: viewer of the car's fleet can read; another
        # fleet's car → 403 (spec T4.1, same check as /connectivity,
        # /health, /dtcs).
        if (path.startswith('/api/v1/vehicles/')
                and path.endswith('/last-known-state')
                and method == 'GET'):
            vehicle_id = path.split('/')[-2]
            _lks_vt = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
            _lks_vr = _lks_vt.get_item(Key={'vehicleId': vehicle_id})
            _lks_vehicle_item = _lks_vr.get('Item')
            if not has_unscoped_access:
                _lks_fleet_id = (_lks_vehicle_item or {}).get('fleetId')
                if not _lks_fleet_id:
                    return {
                        'statusCode': 403,
                        'headers': cors_headers,
                        'body': json.dumps({'error': 'Access denied to this fleet'}),
                    }
                _lks_denied = _check_fleet_access(_lks_fleet_id)
                if _lks_denied:
                    return _lks_denied
            _lks_state_table_name = os.environ.get('LKS_VEHICLE_STATE_TABLE_NAME')
            if not _lks_state_table_name:
                return {
                    'statusCode': 503,
                    'headers': cors_headers,
                    'body': json.dumps({'error': 'LKS not configured on this stage'}),
                }
            _lks_live_plan_table = dynamodb.Table(
                os.environ.get('LIVE_PLAN_TABLE_NAME', '')
            )
            _lks_state_table = dynamodb.Table(_lks_state_table_name)
            # commands table: not in env (handler uses default name), but already
            # in the MainApiTables IAM grant — GetItem is covered (ui_stack.py).
            _lks_commands_table = dynamodb.Table(
                os.environ.get(
                    'COMMANDS_TABLE',
                    f'cms-{os.environ.get("DEPLOYMENT_STAGE", "prod")}-storage-commands',
                )
            )
            _lks_body = last_known_state.get_lks_route_data(
                vehicle_id,
                _lks_vt,
                _lks_state_table,
                _lks_live_plan_table,
                _lks_commands_table,
                signal_catalog=_get_signal_catalog(_get_redis()),
                templates_table=(
                    dynamodb.Table(os.environ["STATE_TEMPLATES_TABLE_NAME"])
                    if os.environ.get("STATE_TEMPLATES_TABLE_NAME")
                    else None
                ),
            )

            def _decimal_lks(obj):
                from decimal import Decimal
                if isinstance(obj, Decimal):
                    return int(obj) if obj % 1 == 0 else float(obj)
                raise TypeError

            return {
                'statusCode': 200,
                'headers': cors_headers,
                'body': json.dumps(_lks_body, default=_decimal_lks),
            }

        # GET /api/v1/vehicle-attributes/catalogue: any signed-in user (Design § 10).
        if path == '/api/v1/vehicle-attributes/catalogue' and method == 'GET':
            if not claims:
                return {'statusCode': 401, 'headers': cors_headers, 'body': json.dumps({'error': 'Unauthorized'})}
            return vehicle_attribute_routes.get_catalogue(dynamodb=dynamodb, headers=cors_headers)

        # GET /api/v1/vehicles/{id}/attributes: the resolved view. Same fleet scope as the vehicle detail route
        # below (enrollment of the caller's fleets); owner attributes only for platform-admin (D12).
        if (path.startswith('/api/v1/vehicles/') and path.endswith('/attributes')
                and len(path.split('/')) == 6 and method == 'GET'):
            _va_vehicle_id = path.split('/')[-2]

            def _va_deny_out_of_scope(_vehicle_item):
                if has_unscoped_access:
                    return None
                _allowed = get_allowed_vehicle_ids()
                if _allowed is not None and _va_vehicle_id not in _allowed:
                    return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Access denied'})}
                return None

            return vehicle_attribute_routes.get_vehicle_attributes(
                _va_vehicle_id, dynamodb=dynamodb, groups=user_groups,
                deny_out_of_scope=_va_deny_out_of_scope, headers=cors_headers)

        # PATCH /api/v1/vehicles/{id}/attributes and POST /api/v1/vehicle-attributes/imports: platform-admin only,
        # and read-only when fleet-viewer sits beside it (is_read_only), Design § 10.
        _va_patch = (path.startswith('/api/v1/vehicles/') and path.endswith('/attributes')
                     and len(path.split('/')) == 6 and method == 'PATCH')
        _va_import = path == '/api/v1/vehicle-attributes/imports' and method == 'POST'
        if _va_patch or _va_import:
            if not is_admin or is_read_only:
                return {'statusCode': 403, 'headers': cors_headers,
                        'body': json.dumps({'error': 'Only platform admins can write vehicle attributes'})}
            if _va_patch:
                return vehicle_attribute_writes.patch_vehicle_attributes(
                    path.split('/')[-2], event, dynamodb=dynamodb, headers=cors_headers)
            return vehicle_attribute_writes.import_vehicle_attributes(event, dynamodb=dynamodb, headers=cors_headers)

        # Handle individual vehicle detail endpoint
        if path.startswith('/api/v1/vehicles/') and path != '/api/v1/vehicles/locations' and method == 'GET':
            vehicle_id = path.split('/')[-1]
            
            # Fleet operators can only access vehicles in their fleet
            if not has_unscoped_access:
                allowed = get_allowed_vehicle_ids()
                if allowed is not None and vehicle_id not in allowed:
                    return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Access denied'})}
            
            def decimal_default(obj):
                from decimal import Decimal
                if isinstance(obj, Decimal):
                    return int(obj) if obj % 1 == 0 else float(obj)
                raise TypeError
            
            try:
                from concurrent.futures import ThreadPoolExecutor, as_completed
                
                vehicles_table = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
                trips_table = dynamodb.Table(os.environ.get('TRIPS_TABLE_NAME'))
                safety_events_table = dynamodb.Table(os.environ.get('SAFETY_EVENTS_TABLE_NAME'))
                maintenance_table = dynamodb.Table(os.environ.get('MAINTENANCE_ALERTS_TABLE_NAME'))
                telemetry_table = dynamodb.Table(os.environ.get('TELEMETRY_TABLE_NAME', f'cms-{os.environ.get("DEPLOYMENT_STAGE","prod")}-storage-telemetry'))
                
                # ── Parallel fetch all data ──────────────────────────────
                def fetch_vehicle():
                    resp = vehicles_table.get_item(Key={'vehicleId': vehicle_id})
                    return resp.get('Item')
                
                def fetch_fleet(vehicle):
                    _s = _t.time()
                    if not vehicle or not vehicle.get('fleetId'): return None
                    try:
                        fleets_table = dynamodb.Table(os.environ.get('FLEETS_TABLE_NAME'))
                        resp = fleets_table.get_item(Key={'fleetId': vehicle['fleetId']})
                        print(f"⏱️ fetch_fleet: {(_t.time()-_s)*1000:.0f}ms")
                        fleet = resp.get('Item', {})
                        result = {
                            'name': fleet.get('name', 'Unknown Fleet'),
                            'defaultVehicleModelId': fleet.get('default_vehicle_model_id'),
                            'fleetType': fleet.get('fleetType'),
                        }
                        return result
                    except: return None
                
                def fetch_trips():
                    _s = _t.time()
                    try:
                        # Get total count first
                        count_resp = trips_table.query(
                            IndexName='vehicleId-index',
                            KeyConditionExpression='vehicleId = :vid',
                            ExpressionAttributeValues={':vid': vehicle_id},
                            Select='COUNT'
                        )
                        total = count_resp['Count']
                        while 'LastEvaluatedKey' in count_resp:
                            count_resp = trips_table.query(
                                IndexName='vehicleId-index',
                                KeyConditionExpression='vehicleId = :vid',
                                ExpressionAttributeValues={':vid': vehicle_id},
                                Select='COUNT',
                                ExclusiveStartKey=count_resp['LastEvaluatedKey']
                            )
                            total += count_resp['Count']

                        # Fetch trips WITHOUT the heavy route/routeGeometry fields -
                        # those are only needed on the dedicated last-trip detail below
                        # and on /api/v1/vehicles/{id}/trips/{tripId}. Shaves ~140KB
                        # off the response body for a 25-trip list.
                        projection = (
                            'tripId, vehicleId, fleetId, driverId, driverName, vin, '
                            'startTime, endTime, startTimeISO, endTimeISO, '
                            '#ts, createdAt, durationMs, #du, distance, totalDistance, '
                            'averageSpeed, maxSpeed, fuelConsumed, driverScore, '
                            'safetyEventsCount, tripType, #st, attributes, realRoute, '
                            'startLocation, endLocation'
                        )
                        expr_names = {'#ts': 'timestamp', '#du': 'duration', '#st': 'status'}

                        all_items = []
                        query_kwargs = {
                            'IndexName': 'vehicleId-index',
                            'KeyConditionExpression': 'vehicleId = :vid',
                            'ExpressionAttributeValues': {':vid': vehicle_id},
                            'ProjectionExpression': projection,
                            'ExpressionAttributeNames': expr_names,
                        }
                        resp = trips_table.query(**query_kwargs)
                        all_items.extend(resp.get('Items', []))
                        while 'LastEvaluatedKey' in resp:
                            query_kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']
                            resp = trips_table.query(**query_kwargs)
                            all_items.extend(resp.get('Items', []))

                        # Sort by startTime descending and take top 25
                        all_items.sort(key=lambda x: int(x.get('startTime', x.get('timestamp', 0)) or 0), reverse=True)
                        items = all_items[:25]
                        # Attach total count to first item for the response builder
                        if items:
                            items[0]['_totalCount'] = total
                        print(f"⏱️ fetch_trips: {(_t.time()-_s)*1000:.0f}ms ({total} total, {len(items)} returned)")
                        return items
                    except Exception as e:
                        print(f"fetch_trips error: {e}")
                        return []
                
                def fetch_last_trip_detail(trips):
                    if not trips: return None
                    try:
                        # Try recent trips until we find one with route data
                        for trip_summary in trips[:5]:
                            trip_id = trip_summary['tripId']
                            resp = trips_table.get_item(Key={'tripId': trip_id})
                            trip = resp.get('Item')
                            if not trip: continue

                            # Check if trip has embedded route (from TripProcessor)
                            route_attr = trip.get('route', [])
                            if isinstance(route_attr, list) and len(route_attr) > 1:
                                route = []
                                for pt in route_attr:
                                    if isinstance(pt, dict) and 'lat' in pt and 'lng' in pt:
                                        route.append({'lat': float(pt['lat']), 'lng': float(pt['lng'])})
                                if len(route) > 1:
                                    trip['route'] = route
                                    trip['startLocation'] = {'lat': route[0]['lat'], 'lng': route[0]['lng']}
                                    trip['endLocation'] = {'lat': route[-1]['lat'], 'lng': route[-1]['lng']}
                                    return trip

                            # Fallback: build route from telemetry via tripId GSI
                            try:
                                t_resp = telemetry_table.query(
                                    IndexName='tripId-timestamp-index',
                                    KeyConditionExpression='tripId = :t',
                                    ExpressionAttributeValues={':t': trip_id},
                                    ProjectionExpression='lat, lng, #ts, speed',
                                    ExpressionAttributeNames={'#ts': 'timestamp'},
                                    ScanIndexForward=True,
                                )
                                route = [{'lat': float(i['lat']), 'lng': float(i['lng']),
                                          'timestamp': int(i.get('timestamp', 0)), 'speed': float(i.get('speed', 0))}
                                         for i in t_resp.get('Items', []) if i.get('lat') and i.get('lng')]
                                if len(route) > 1:
                                    trip['route'] = route
                                    trip['startLocation'] = {'lat': route[0]['lat'], 'lng': route[0]['lng']}
                                    trip['endLocation'] = {'lat': route[-1]['lat'], 'lng': route[-1]['lng']}
                                    return trip
                            except Exception:
                                pass

                        # Last resort: scan telemetry for this vehicle's most common trip
                        resp = trips_table.get_item(Key={'tripId': trips[0]['tripId']})
                        trip = resp.get('Item', {})
                        try:
                            all_points = []
                            scan_kwargs = {
                                'FilterExpression': 'vehicleId = :v AND attribute_exists(lat)',
                                'ExpressionAttributeValues': {':v': vehicle_id},
                                'ProjectionExpression': 'lat, lng, #ts, tripId',
                                'ExpressionAttributeNames': {'#ts': 'timestamp'},
                            }
                            for _ in range(3):
                                t_resp = telemetry_table.scan(**scan_kwargs)
                                all_points.extend(t_resp.get('Items', []))
                                if 'LastEvaluatedKey' not in t_resp: break
                                scan_kwargs['ExclusiveStartKey'] = t_resp['LastEvaluatedKey']
                            if all_points:
                                from collections import Counter
                                trip_counts = Counter(p.get('tripId', '') for p in all_points if p.get('tripId'))
                                if trip_counts:
                                    best = trip_counts.most_common(1)[0][0]
                                    pts = sorted([p for p in all_points if p.get('tripId') == best],
                                                 key=lambda x: int(x.get('timestamp', 0)))
                                    route = [{'lat': float(p['lat']), 'lng': float(p['lng'])} for p in pts]
                                    if route:
                                        trip['route'] = route
                                        trip['startLocation'] = {'lat': route[0]['lat'], 'lng': route[0]['lng']}
                                        trip['endLocation'] = {'lat': route[-1]['lat'], 'lng': route[-1]['lng']}
                        except Exception:
                            pass
                        trip.setdefault('route', [])
                        return trip
                    except: return None
                
                def fetch_safety():
                    try:
                        resp = safety_events_table.query(
                            IndexName='vehicleId-index',
                            KeyConditionExpression='vehicleId = :vid',
                            ExpressionAttributeValues={':vid': vehicle_id},
                            Limit=25
                        )
                        items = resp.get('Items', [])
                        for a in items:
                            if a.get('timestamp') and int(a['timestamp']) > 9999999999:
                                a['timestamp'] = int(a['timestamp']) // 1000
                        return items
                    except: return []
                
                def fetch_maintenance():
                    try:
                        # Fetch open maintenance alerts
                        count_resp = maintenance_table.query(
                            IndexName='vehicleId-index',
                            KeyConditionExpression='vehicleId = :vid',
                            ExpressionAttributeValues={':vid': vehicle_id},
                            Select='COUNT'
                        )
                        alert_total = count_resp['Count']
                        while 'LastEvaluatedKey' in count_resp:
                            count_resp = maintenance_table.query(
                                IndexName='vehicleId-index',
                                KeyConditionExpression='vehicleId = :vid',
                                ExpressionAttributeValues={':vid': vehicle_id},
                                Select='COUNT',
                                ExclusiveStartKey=count_resp['LastEvaluatedKey']
                            )
                            alert_total += count_resp['Count']
                        resp = maintenance_table.query(
                            IndexName='vehicleId-index',
                            KeyConditionExpression='vehicleId = :vid',
                            ExpressionAttributeValues={':vid': vehicle_id},
                            Limit=50
                        )
                        alerts = resp.get('Items', [])
                        for a in alerts:
                            a['_recordType'] = 'ALERT'
                        # Service & Recalls shows `message` (dtc_text.py, C2).
                        dtc_text.plain_fault_text(alerts, 'dtcCode', 'message', _event_catalog_table)
                        dtc_text.fleet_reading_text(alerts, 'message')
                        
                        # Fetch service history (completed work orders)
                        service_items = []
                        service_total = 0
                        try:
                            sh_table = dynamodb.Table(os.environ.get('SERVICE_HISTORY_TABLE_NAME', 'cms-prod-storage-service-history'))
                            sh_resp = sh_table.query(
                                KeyConditionExpression='vehicleId = :vid',
                                ExpressionAttributeValues={':vid': vehicle_id},
                                ScanIndexForward=False
                            )
                            service_items = sh_resp.get('Items', [])
                            while 'LastEvaluatedKey' in sh_resp:
                                sh_resp = sh_table.query(
                                    KeyConditionExpression='vehicleId = :vid',
                                    ExpressionAttributeValues={':vid': vehicle_id},
                                    ScanIndexForward=False,
                                    ExclusiveStartKey=sh_resp['LastEvaluatedKey']
                                )
                                service_items.extend(sh_resp.get('Items', []))
                            service_total = len(service_items)
                            for s in service_items:
                                s['_recordType'] = 'SERVICE_HISTORY'
                        except Exception as e:
                            print(f"Service history fetch error: {e}")
                        
                        combined = alerts + service_items
                        # Sort by date descending — use serviceDate for history, createdDate/timestamp for alerts
                        import time as _time
                        for item in combined:
                            if item.get('serviceDate'):
                                try:
                                    from datetime import datetime as _dt
                                    item['_sortKey'] = int(_dt.strptime(str(item['serviceDate'])[:19], '%Y-%m-%dT%H:%M:%S').timestamp() * 1000)
                                except:
                                    item['_sortKey'] = 0
                            else:
                                item['_sortKey'] = int(item.get('createdDate', 0) or item.get('timestamp', 0) or 0)
                        combined.sort(key=lambda x: x.get('_sortKey', 0), reverse=True)
                        
                        total = alert_total + service_total
                        if combined:
                            combined[0]['_totalCount'] = total
                            combined[0]['_alertCount'] = alert_total
                            combined[0]['_serviceCount'] = service_total
                        return combined
                    except: return []
                
                # Run vehicle fetch first (need it for fleet lookup)
                import time as _t
                _t0 = _t.time()
                vehicle = fetch_vehicle()
                print(f"⏱️ fetch_vehicle: {(_t.time()-_t0)*1000:.0f}ms")
                if not vehicle:
                    return {
                        'statusCode': 404,
                        'headers': cors_headers,
                        'body': json.dumps({'error': f'Vehicle {vehicle_id} not found'})
                    }
                
                # Get Redis client once (outside thread pool)
                rc = _get_redis()

                # Cheap cert presence check — single DDB hash-key lookup.
                # Surfaces a `has_certificate: bool` on the vehicle so the UI
                # can disable the "Start Agent" button when no cert exists
                # (otherwise the simulation Lambda 400s with "No certificate
                # found for VEH-...". See
                # issues/2026-05-29-staging-no-fwe-agent-on-demand/report.md).
                def fetch_has_cert():
                    try:
                        cert_table_name = os.environ.get('VEHICLE_CERTIFICATES_TABLE_NAME')
                        if not cert_table_name:
                            return False
                        cert_table = dynamodb.Table(cert_table_name)
                        resp = cert_table.get_item(
                            Key={'vehicleId': vehicle_id},
                            ProjectionExpression='vehicleId',
                        )
                        return 'Item' in resp
                    except Exception as e:
                        # Fail-open: don't block the page if certs lookup errors;
                        # downstream simulation Lambda will still 400 if cert
                        # truly missing.
                        print(f"has_certificate lookup error: {e}")
                        return True

                # Run everything else in parallel
                with ThreadPoolExecutor(max_workers=10) as executor:
                    fleet_future = executor.submit(fetch_fleet, vehicle)
                    trips_future = executor.submit(fetch_trips)
                    safety_future = executor.submit(fetch_safety)
                    maintenance_future = executor.submit(fetch_maintenance)
                    redis_future = executor.submit(
                        _build_live_vehicle_state, vehicle_id, rc,
                        vehicle.get('vin'),  # D9: pass VIN for LKS signal merge
                    )
                    has_cert_future = executor.submit(fetch_has_cert)

                    # Assigned driver — reverse-lookup on drivers.assignedVehicleId.
                    # Authoritative source of truth is the driver record, not the
                    # vehicle record (see MANAGE_DRIVERS design note). Scans the
                    # drivers table (small, ~75 rows in the demo) for the first
                    # driver pointing at this vehicleId, and attaches name +
                    # driverId for UI link-out. No change to the drivers side.
                    #
                    # NOTE: paginates the full scan rather than using a Limit.
                    # DDB's FilterExpression evaluates AFTER the page-size limit,
                    # so a Limit-capped scan on a >Limit-size table may silently
                    # miss matching drivers that live in a later page. The
                    # simulator's _resolve_assigned_driver in simulation_lambda.py
                    # uses the same paginated pattern — keep them in sync.
                    def fetch_assigned_driver():
                        try:
                            drivers_tbl = dynamodb.Table(
                                os.environ.get('DRIVERS_TABLE_NAME')
                            )
                            items = []
                            kwargs = {
                                'FilterExpression': 'assignedVehicleId = :vid',
                                'ExpressionAttributeValues': {':vid': vehicle_id},
                                'ProjectionExpression': 'driverId, firstName, lastName, '
                                                         'assignedVehicleId, safetyScore',
                            }
                            resp = drivers_tbl.scan(**kwargs)
                            items.extend(resp.get('Items') or [])
                            for _ in range(10):  # defensive bound
                                if 'LastEvaluatedKey' not in resp:
                                    break
                                kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']
                                resp = drivers_tbl.scan(**kwargs)
                                items.extend(resp.get('Items') or [])
                            if not items:
                                return None
                            # Policy: "1 driver per vehicle at a time"
                            # (VSA_DATA_SEED.md §driver-vehicle-invariant,
                            # added 2026-05-04). Active PUT /drivers/{id}
                            # now displaces prior holders atomically, so
                            # `items` should have ≤1 entry. When it's
                            # multi we apply the read-time ladder so the
                            # CMS UI picks the same winner the VSA API
                            # picks: status=active first, then most-recent
                            # lastTripDate, then lowest driverId. This
                            # keeps CMS and iOS showing the same driver
                            # on the rare race/stale case. Replaces the
                            # old safetyScore tiebreaker which was
                            # non-deterministic across reseeds.
                            kwargs2 = {
                                'FilterExpression': 'assignedVehicleId = :vid',
                                'ExpressionAttributeValues': {':vid': vehicle_id},
                                'ProjectionExpression': 'driverId, firstName, lastName, '
                                                         'assignedVehicleId, safetyScore, '
                                                         '#st, lastTripDate',
                                'ExpressionAttributeNames': {'#st': 'status'},
                            }
                            # Re-fetch with the ladder fields if the first
                            # pass didn't include them. Most common case:
                            # items came from the first scan above (which
                            # only projected safetyScore/firstName/etc).
                            try:
                                resp2 = drivers_tbl.scan(**kwargs2)
                                items = resp2.get('Items') or items
                            except Exception:
                                pass  # fall back to the already-loaded items
                            actives = [x for x in items if x.get('status') == 'active']
                            pool = actives if actives else items
                            # Two-pass stable sort: primary = lastTripDate DESC,
                            # secondary = driverId ASC.
                            pool = sorted(pool, key=lambda x: (x.get('driverId') or ''))
                            pool = sorted(pool, key=lambda x: x.get('lastTripDate') or '1900-01-01', reverse=True)
                            best = pool[0]
                            first = (best.get('firstName') or '').strip()
                            last = (best.get('lastName') or '').strip()
                            full_name = (first + ' ' + last).strip() or best.get('driverId')
                            return {
                                'driverId': best.get('driverId'),
                                'firstName': first,
                                'lastName': last,
                                'fullName': full_name,
                            }
                        except Exception as e:  # noqa: BLE001
                            print(f"fetch_assigned_driver error: {e}")
                            return None
                    assigned_driver_future = executor.submit(fetch_assigned_driver)

                    def fetch_campaigns():
                        try:
                            vin = vehicle.get('vin', '')
                            if not vin: return {'items': [], 'total': 0}
                            # Cloud-telemetry cars have no FleetWise campaigns; skip GSI query.
                            if vehicle.get('dataSource', 'vehicle-telemetry') != 'vehicle-telemetry':
                                return {'items': [], 'total': 0}
                            fleet_id = vehicle.get('fleetId', '')
                            ct = dynamodb.Table(os.environ.get('CAMPAIGNS_TABLE_NAME', ''))
                            from _lib.campaign_coverage import fetch_campaigns_for_vin as _fetch_campaigns_for_vin
                            all_items = _fetch_campaigns_for_vin(
                                vin=vin,
                                fleet_id=fleet_id,
                                campaigns_table=ct,
                            )
                            items = []
                            for c in all_items:
                                if c.get('status') != 'RUNNING':
                                    continue
                                if c.get('targetArn') == 'template':
                                    continue
                                items.append({
                                    'campaignId': c.get('campaignId'),
                                    'campaignName': c.get('campaignName'),
                                    'status': c.get('status'),
                                    'targetArn': c.get('targetArn'),
                                    'signalCount': len(c.get('signalsToCollect', [])),
                                    'collectionScheme': c.get('collectionScheme'),
                                    'decoderManifestId': c.get('decoderManifestId'),
                                    'createdAt': c.get('createdAt'),
                                    'description': c.get('description', ''),
                                })
                            return {'items': items, 'total': len(items)}
                        except Exception as e:
                            print(f"Campaigns fetch error: {e}")
                            return {'items': [], 'total': 0}
                    campaigns_future = executor.submit(fetch_campaigns)

                    # Live-plan roster read: one GetItem to tell whether this
                    # vehicle is on the streaming roster (planDate='roster',
                    # sk=vehicleId, state='live').  Provisioning rows exist
                    # while a car is being brought live; only state='live' counts.
                    # Any read error → None (logged); never blocks the 200.
                    def fetch_live_tier():
                        try:
                            lp_table = dynamodb.Table(
                                os.environ.get('LIVE_PLAN_TABLE_NAME', '')
                            )
                            resp = lp_table.get_item(
                                Key={'planDate': 'roster', 'sk': vehicle_id},
                                ProjectionExpression='#st, #mo',
                                ExpressionAttributeNames={'#st': 'state', '#mo': 'mode'},
                            )
                            item = resp.get('Item')
                            on_roster = (
                                item is not None
                                and item.get('state') == 'live'
                            )
                            mode = item.get('mode') if on_roster else None
                            return {'onRoster': on_roster, 'mode': mode}
                        except Exception as _e:
                            print(f"fetch_live_tier error: {type(_e).__name__}: {_e}")
                            return None
                    live_tier_future = executor.submit(fetch_live_tier)

                    # Snapshot read — one GetItem on the vehicle-snapshot table.
                    # VEHICLE_SNAPSHOT_TABLE_NAME unset or error → (None, 'error'),
                    # item not found → (None, 'none'), item found → (item, 'ok').
                    # The page returns 200 regardless; missing/error → null values
                    # with snapshotStatus 'none'/'error' per decisions.md 23:20Z.
                    def fetch_snapshot():
                        snap_table_name = os.environ.get('VEHICLE_SNAPSHOT_TABLE_NAME')
                        if not snap_table_name:
                            print(f"fetch_snapshot: VEHICLE_SNAPSHOT_TABLE_NAME not set")
                            return None, 'error'
                        try:
                            snap_table = dynamodb.Table(snap_table_name)
                            resp = snap_table.get_item(Key={'vehicleId': vehicle_id})
                            item = resp.get('Item')
                            if item is None:
                                return None, 'none'
                            return item, 'ok'
                        except Exception as _se:
                            print(f"fetch_snapshot error: {type(_se).__name__}: {_se}")
                            return None, 'error'
                    snapshot_future = executor.submit(fetch_snapshot)
                
                fleet_result = fleet_future.result()
                fleet_name = fleet_result.get('name') if fleet_result else None
                print(f"⏱️ fleet: done")
                trips = trips_future.result()
                print(f"⏱️ trips: done")
                safety_items = safety_future.result()
                print(f"⏱️ safety: done")
                maintenance_items = maintenance_future.result()
                print(f"⏱️ maintenance: done")
                live_state = redis_future.result()
                print(f"⏱️ redis: done, live_state keys={list(live_state.keys())[:5] if live_state else 'empty'}")
                print(f"⏱️ parallel queries: {(_t.time()-_t0)*1000:.0f}ms total")
                campaigns_data = campaigns_future.result()
                live_tier = live_tier_future.result()
                snapshot_item, snapshot_status = snapshot_future.result()
                
                # Get last trip detail (depends on trips result)
                last_trip = fetch_last_trip_detail(trips) if trips else None
                
                # Assemble response
                if fleet_name: vehicle['fleetName'] = fleet_name
                if fleet_result and fleet_result.get('defaultVehicleModelId'):
                    vehicle['defaultVehicleModelId'] = fleet_result['defaultVehicleModelId']
                # The row's own status, before the Redis overlay writes over it. Only
                # PresenceLoop.notify_connected writes 'connected' here, and
                # notify_disconnected writes 'disconnected' at process exit; it gates
                # the message time below (issues/2026-10-30-charging-live-state/).
                _row_connection_status = str(vehicle.get('connectionStatus') or '').strip().lower()
                if live_state: vehicle.update(live_state)
                # Set after the Redis overlay so nothing else can supply them
                # (issue 2026-10-21-vehicle-page-no-tire-pressure).
                # fleetType comes from the fleet record only: a non-empty string,
                # else the key is absent (never a stale copy on the vehicle row).
                vehicle.pop('fleetType', None)
                if fleet_result and isinstance(fleet_result.get('fleetType'), str) and fleet_result['fleetType']:
                    vehicle['fleetType'] = fleet_result['fleetType']
                # liveTier: None on read error, {'onRoster': bool, 'mode': str|None} otherwise
                vehicle['liveTier'] = live_tier

                # _now_ms used by build_values below (called after latest_telemetry is built)
                import time as _time_mod
                _now_ms = int(_time_mod.time() * 1000)

                # Derive connectedness on the MERGED record, after the Redis
                # overlay. _build_live_vehicle_state returns {} when the Redis
                # `vehicle:{id}:meta` hash is absent (that hash is populated by
                # Flink from MSK telemetry — see
                # deployment/scripts/seed_engineering_fleets.py:183), and on that
                # path nothing above applies a staleness check, so the response
                # would carry the raw stored connectionStatus. A vehicle whose
                # telemetry stopped would then read `connected` indefinitely.
                #
                # Deriving here covers both paths with one rule. It uses the newest
                # of the timestamps that survived the merge (lastConnectedAt,
                # lastSeenAt, lastConnected;
                # issues/2026-10-18-last-seen-picks-first-timestamp).
                # See .kiro/specs/2026-08-19-cms-connection-status-single-source/.
                #
                # It is NOT a no-op re-run of the builder's derivation: the merge
                # keeps the row's own lastSeenAt (S1) and drops the stamp the
                # builder used, the Redis meta lastSeenAt (Flink's processing time
                # for every message; carried as metaLastSeenAt). For an MQTT-direct
                # car the row's lastSeenAt is the connect time while it drives or
                # charges (the heartbeat runs on the idle tick only), so without the
                # message time a car sending every 15 s read disconnected 180 s
                # after connect (issues/2026-10-30-charging-live-state/).
                #
                # The message time counts only while the ROW says connected. The
                # overlay's status comes from Redis, which Flink sets to connected
                # on every non-FleetWise message and never clears, so without this
                # gate a car whose session had ended (row 'disconnected') would read
                # connected for up to 180 s after its last frame.
                vehicle['connectionStatus'] = _page_connection_status(
                    _row_connection_status, vehicle, live_state)

                # Surface IoT cert presence so the UI can disable the
                # "Start Agent" button when no cert exists for this
                # vehicle (issues/2026-05-29-staging-no-fwe-agent-on-demand).
                vehicle['has_certificate'] = has_cert_future.result()

                # Attach assigned-driver reverse-lookup (single source of truth:
                # drivers.assignedVehicleId). Exposed as both currentDriverName
                # (existing UI key — see VehicleDetailView.tsx:768) and the
                # richer currentDriver object so newer UI can link out.
                assigned_driver = assigned_driver_future.result()
                if assigned_driver:
                    vehicle['currentDriverName'] = assigned_driver.get('fullName')
                    vehicle['currentDriverId'] = assigned_driver.get('driverId')
                    vehicle['currentDriver'] = assigned_driver
                else:
                    # Explicit null so the UI renders "Unassigned" instead of
                    # leaving a stale previous value if this response gets
                    # merged into a cached vehicle object client-side.
                    vehicle['currentDriverName'] = None
                    vehicle['currentDriverId'] = None
                    vehicle['currentDriver'] = None

                if 'connectionStatus' not in vehicle: vehicle['connectionStatus'] = 'disconnected'
                if 'enrollmentStatus' not in vehicle: vehicle['enrollmentStatus'] = 'NOT_ENROLLED'
                
                # Assign random driver to trips missing one (in-memory only;
                # the per-trip update_item loop used to fire on every page load,
                # adding ~3-4s of latency. Now we only attach a driver for
                # display purposes - persistent assignment is a separate job.)
                _drivers_cache = None
                for t in trips:
                    if not t.get('driverId') or t.get('driverName', '') in ('Unknown Driver', '', None):
                        try:
                            if _drivers_cache is None:
                                _drivers_cache = dynamodb.Table(os.environ.get('DRIVERS_TABLE_NAME')).scan(Limit=50).get('Items', [])
                            if _drivers_cache:
                                idx = int(hashlib.md5(t.get('tripId', '').encode()).hexdigest(), 16) % len(_drivers_cache)
                                picked = _drivers_cache[idx]
                                t['driverId'] = picked.get('driverId')
                                t['driverName'] = f"{picked.get('firstName', '')} {picked.get('lastName', '')}".strip() or picked.get('driverId')
                        except Exception:
                            pass

                trips_data = {
                    'items': trips[:20],
                    'total': trips[0].get('_totalCount', len(trips)) if trips else 0,
                    'hasMore': (trips[0].get('_totalCount', len(trips)) if trips else 0) > 20
                }
                safety_data = {
                    'items': safety_items[:20],
                    'total': len(safety_items),
                    'hasMore': len(safety_items) > 20
                }
                maintenance_data = {
                    'items': maintenance_items[:100],
                    'total': maintenance_items[0].get('_totalCount', len(maintenance_items)) if maintenance_items else 0,
                    'hasMore': (maintenance_items[0].get('_totalCount', len(maintenance_items)) if maintenance_items else 0) > 100
                }
                
                # Build latestTelemetry from live signals (F25.1: alias resolution)
                # build_latest_telemetry handles: flat dict build, alias group resolution
                # (newest timestamp wins per group), allDoorsLocked derivation from 4 door
                # locks when newer, and timestamp/source stamping.
                from vehicle_values import build_latest_telemetry as _build_lt
                latest_telemetry = _build_lt(live_state)

                # Fallback: if no Redis data, get latest telemetry from DDB
                if not latest_telemetry:
                    try:
                        telemetry_table = dynamodb.Table(os.environ.get('TELEMETRY_TABLE_NAME', f'cms-{os.environ.get("DEPLOYMENT_STAGE","prod")}-storage-telemetry'))
                        # Query the key schema directly — do NOT scan.
                        #
                        # This previously did scan(FilterExpression='vehicleId = :v')
                        # over at most 5 pages (~5000 items). The table's key schema
                        # is exactly vehicleId (HASH) + timestamp (RANGE), so an
                        # exact-key lookup should be a Query: it is deterministic,
                        # single-digit-ms, and costs one read unit instead of
                        # scanning up to 5000 items. The bounded scan would silently
                        # return nothing for a vehicle whose rows fall outside the
                        # first 5 pages — a latent correctness risk that grows with
                        # table size.
                        #
                        # Honest scope note: no production failure of the scan was
                        # ever observed. This was filed during Group 5 verification
                        # on the belief that it had failed; that observation turned
                        # out to be a parsing error in the verification script
                        # (reading `vehicle.latestTelemetry` instead of the
                        # top-level `latestTelemetry`). The change stands on its own
                        # merits, not on a bug report.
                        # See Fix Group 12 in
                        # .kiro/specs/2026-08-04-cms-vehicle-trip-lifecycle-split/tasks.md
                        from boto3.dynamodb.conditions import Key as _Key
                        t_resp = telemetry_table.query(
                            KeyConditionExpression=_Key('vehicleId').eq(vehicle_id),
                            ScanIndexForward=False,   # newest first
                            Limit=10,
                        )
                        found_items = t_resp.get('Items', [])
                        # FWE parity 2b (spec 2026-12-01-fwe-every-sample-stored D6, T8.3): the key is IoT
                        # arrival time, but a forwarded upload can arrive after a newer one. Of the newest 10
                        # items, take the one with the largest car time (vehicleTime), else arrival time.
                        found_item = _newest_by_vehicle_time(found_items)

                        if found_item:
                            latest_telemetry = {}
                            from decimal import Decimal as Dec
                            for k, v_val in found_item.items():
                                if k in ('vehicleId', 'telemetryId', 'ttl'):
                                    continue
                                try:
                                    if isinstance(v_val, Dec):
                                        latest_telemetry[k] = float(v_val)
                                    elif isinstance(v_val, str) and v_val.replace('.','',1).replace('-','',1).isdigit():
                                        latest_telemetry[k] = float(v_val)
                                    else:
                                        latest_telemetry[k] = v_val
                                except (ValueError, TypeError):
                                    latest_telemetry[k] = str(v_val)
                            # VSS 6.1 (3D.4b W4): a row that arrived (``timestamp``)
                            # before VSS_UNITS_SWITCH_MS holds old units.
                            from vehicle_values import (
                                row_to_vss_units as _row_vss, units_switch_ms as _row_switch_ms,
                            )
                            latest_telemetry = _row_vss(latest_telemetry, _row_switch_ms())
                    except Exception as e:
                        print(f"Telemetry fallback error: {e}")

                # ── Classification projection (spec 2026-08-29 § D2, D7) ─────────
                # Classify the vehicle and attach the result to the vehicle dict
                # before camelization. UnclassifiableVehicleError is caught here
                # and mapped to 'unknown' — no 500 propagation.
                fault_state_view.redact_vehicle_fault_state(vehicle)
                try:
                    vehicle['classification'] = _classify_vehicle(vehicle)
                except UnclassifiableVehicleError as _e:
                    print(f"🚗 Classification failed for vehicle {vehicle_id}: {_e}")
                    vehicle['classification'] = 'unknown'

                # Fleet-disagreement warning (vehicle wins over fleet per spec § D4)
                _detail_fleet_row = _load_fleet(vehicle.get('fleetId'))
                _detail_fleet_ds = (_detail_fleet_row or {}).get('data_source')
                _vehicle_ds = vehicle.get('dataSource')
                if (_detail_fleet_row is not None and _detail_fleet_ds is not None
                        and _vehicle_ds is not None
                        and _detail_fleet_ds in _VALID_DATA_SOURCES
                        and _vehicle_ds in _VALID_DATA_SOURCES
                        and _detail_fleet_ds != _vehicle_ds):
                    vehicle['classificationWarnings'] = [{
                        'code': 'fleet_disagreement',
                        'message': (
                            f"Vehicle dataSource {_vehicle_ds!r} disagrees with fleet "
                            f"data_source {_detail_fleet_ds!r}. Vehicle wins per spec "
                            "2026-08-29-cms-vehicle-classification § D2."
                        ),
                        'vehicleDataSource': _vehicle_ds,
                        'fleetDataSource': _detail_fleet_ds,
                    }]

                # ── hasCampaign projection (spec 2026-09-01-cms-campaign-follows-enrollment § D3) ──
                # Uses shared covers_vin (spec 2026-10-22-vehicle-data-consistency § D5):
                # checks vehicle:<vin>, fleet:<fleet_id> and 'all' targets so a fleet-wide
                # RUNNING campaign is not silently missed.  cloud-telemetry cars: False
                # unconditionally (no FleetWise campaigns).
                # hasCampaign is already camelCase so it passes through _camelize unchanged.
                #
                # THREE-STATE, deliberately. True = confirmed present.
                # False = confirmed absent. None = could not determine. Collapsing
                # None into False is what made a CDK wiring gap silently report
                # "no campaign" — see issues/2026-09-02-campaign-guard-queries-wrong-stage-table.
                # Do NOT reintroduce a stage-derived default table name here.
                try:
                    if vehicle.get('dataSource', 'vehicle-telemetry') == 'vehicle-telemetry':
                        _hc_tbl_name = os.environ.get('CAMPAIGNS_TABLE_NAME')
                        if not _hc_tbl_name:
                            # Fail closed to UNKNOWN, not to False.
                            print(
                                'hasCampaign: CAMPAIGNS_TABLE_NAME not configured; '
                                'reporting unknown rather than asserting absence'
                            )
                            vehicle['hasCampaign'] = None
                        else:
                            from _lib.campaign_coverage import covers_vin as _covers_vin
                            _hc_tbl = dynamodb.Table(_hc_tbl_name)
                            _hc_vin = vehicle.get('vin', '')
                            _hc_fleet = vehicle.get('fleetId', '')
                            vehicle['hasCampaign'] = _covers_vin(
                                vin=_hc_vin,
                                fleet_id=_hc_fleet,
                                campaigns_table=_hc_tbl,
                            )
                    else:
                        vehicle['hasCampaign'] = False  # cloud-telemetry: no FleetWise campaigns
                except Exception as _hce:
                    # UNKNOWN, not False — we genuinely do not know.
                    print(f"hasCampaign query error: {_hce}")
                    vehicle['hasCampaign'] = None

                # ── onboard/feed last-message fields ─────────────────────────
                # Called after latest_telemetry is built so DDB row fields are available.
                # W2: parse timestamps with connection_status.parse_timestamp_ms (handles
                #     ISO-8601 as well as epoch ms).  The old int(float(...)) returned 0
                #     for ISO stamps like '2026-10-24T00:40:20.810Z'.
                # Source field citations:
                # - live_state['lastUpdated']      index.py:1313  (epoch ms or ISO, str)
                # - live_state['telemetrySource']  index.py:1271  (from Redis meta.get("source"))
                # - latest_telemetry['timestamp']  index.py:8422  (epoch ms)
                # - latest_telemetry['source']     simulation_lambda.py:2763 (DDB row attr)
                _is_onboard_v = vehicle.get('dataSource', 'vehicle-telemetry') == 'vehicle-telemetry'
                _redis_ts_raw_v = live_state.get('metaLastSeenAt') if live_state else None  # W1: per-message stamp (renamed S1)
                _redis_ts_ms_v = _parse_ts_cms(_redis_ts_raw_v) or 0  # W2: shared parser
                _redis_src_v = live_state.get('telemetrySource') if live_state else None
                _ddb_ts_ms_v = 0
                _ddb_src_v = None
                if latest_telemetry:
                    _ddb_ts_ms_v = _parse_ts_cms(latest_telemetry.get('timestamp')) or 0  # W2
                    _ddb_src_v = latest_telemetry.get('source')

                def _normalise_source(src):
                    """B0.4: normalise telemetry source to the 1.3 interface.

                    'fleetwise' stays; 'simulator', 'live-tier', 'mqtt',
                    'mqtt_direct' or None/absent on an onboard car → 'mqtt_direct';
                    any other tag passes through.
                    (Brief B0.4; Redis meta.source from Flink
                    EventDrivenTelemetryProcessor.java:338 / FWTelemetryProcessor.java:191.)
                    """
                    if src == 'fleetwise':
                        return 'fleetwise'
                    if src in (None, 'simulator', 'live-tier', 'mqtt', 'mqtt_direct',
                                'unknown'):
                        return 'mqtt_direct'
                    return src

                if _is_onboard_v:
                    # W3: only set source when there is an actual message timestamp.
                    # A car that never sent a message has both times == 0; the old code
                    # picked the redis branch (0 >= 0) and normalised None → 'mqtt_direct'
                    # while onboardLastMsgAt was null — wrong.
                    if _redis_ts_ms_v > 0 and _redis_ts_ms_v >= _ddb_ts_ms_v:
                        vehicle['onboardLastMsgAt'] = _redis_ts_ms_v
                        vehicle['onboardLastMsgSource'] = _normalise_source(_redis_src_v)
                    elif _ddb_ts_ms_v > 0:
                        vehicle['onboardLastMsgAt'] = _ddb_ts_ms_v
                        vehicle['onboardLastMsgSource'] = _normalise_source(_ddb_src_v)
                    else:
                        vehicle['onboardLastMsgAt'] = None
                        vehicle['onboardLastMsgSource'] = None
                    vehicle['feedLastMsgAt'] = None
                else:
                    vehicle['onboardLastMsgAt'] = None
                    vehicle['onboardLastMsgSource'] = None
                    vehicle['feedLastMsgAt'] = _ddb_ts_ms_v or None

                # ── Precedence values (snapshot + live) ───────────────────────
                # Called here so latest_telemetry is available for DDB-row path.
                # live_state has already been overlaid on vehicle above.
                from vehicle_values import build_values as _build_values
                _vv = _build_values(
                    snapshot_item=snapshot_item,
                    snapshot_status=snapshot_status,
                    live_state=live_state or {},
                    latest_telemetry=latest_telemetry,
                    vehicle_row=vehicle,
                    now_ms=_now_ms,
                )
                vehicle['odometer'] = _vv['odometer']
                vehicle['fuelLevel'] = _vv['fuelLevel']
                vehicle['batterySoh'] = _vv['batterySoh']
                vehicle['values'] = _vv['values']
                vehicle['snapshot'] = _vv['snapshot']
                vehicle['snapshotStatus'] = _vv['snapshotStatus']

                # C3 / S3: values.service.open = snapshot open + OPEN CMS alert count.
                # C3: use maintenance_alerts_read.count_vehicles (exact indexed COUNT per
                #     vehicle, filtered to status=OPEN); it raising → service.open null.
                #     Old code used sum() over maintenance_items (Limit=50 unfiltered) —
                #     undercounted cars with >50 alerts and swallowed failures as 0.
                # S3: removed the ``or 0`` from ``(open or 0) + cnt``; the not-None guard
                #     above makes it dead code and it is forbidden by the brief rules.
                _snap_svc = (_vv.get('values') or {}).get('service')
                if _snap_svc is not None and _snap_svc.get('open') is not None:
                    try:
                        _open_alert_cnt = maintenance_alerts_read.count_vehicles(
                            maintenance_table,
                            sorted({vehicle_id, vehicle.get('vin') or ''} - {''}),  # W5+S9: VIN-keyed; `or ''` guards None
                            filters={'status': 'OPEN'}
                        )
                        _snap_svc['open'] = _snap_svc['open'] + _open_alert_cnt
                    except Exception as _cve:
                        print(f"service.open count failed: {type(_cve).__name__}: {_cve}")
                        # W4 (cycle 2): when open becomes null, null openItems and
                        # openItemsTotal too (contract: they are null exactly when open is
                        # null; decisions ~22:25Z).
                        _snap_svc['open'] = None
                        _snap_svc['openItems'] = None
                        _snap_svc['openItemsTotal'] = None

                response_data = {
                    # Spec 2026-06-09-cms-api-field-normalization: API field
                    # boundary normalization. _camelize() renames snake_case
                    # keys to camelCase per docs/tech.md § "Vehicle API field
                    # convention"; allowlist (oem_source, oem1_*, lat, lng,
                    # subscription_service_activation_date, etc.) preserved
                    # via map omission. Helper is non-recursive — top-level
                    # keys only; nested location dicts unchanged.
                    # S6: camelize first, then re-apply the precedence fields so
                    # that a DDB row's snake-case key (fuel_level → fuelLevel via
                    # _camelize, last-key-wins) does not overwrite build_values.
                    # Owner attributes (inServiceDate, attributes.fleetType) only for platform-admin
                    # (issues/2026-12-22-vehicle-routes-return-owner-attributes).
                    'vehicle': vehicle_attribute_routes.strip_owner_attributes(dict(_camelize(vehicle), **{
                        'odometer': _vv['odometer'],
                        'fuelLevel': _vv['fuelLevel'],
                        'batterySoh': _vv['batterySoh'],
                        'values': _vv['values'],
                        'snapshot': _vv['snapshot'],
                        'snapshotStatus': _vv['snapshotStatus'],
                    }), user_groups),
                    'trips': {
                        **trips_data,
                        'items': [_camelize(t) for t in trips_data.get('items', [])],
                    },
                    'safetyAlerts': {
                        **safety_data,
                        'items': [_camelize(s) for s in safety_data.get('items', [])],
                    },
                    'maintenanceAlerts': {
                        **maintenance_data,
                        'items': [_camelize(m) for m in maintenance_data.get('items', [])],
                    },
                    'campaigns': campaigns_data,
                    'lastTrip': _camelize(last_trip),
                    'latestTelemetry': latest_telemetry
                }
                
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps(response_data, default=decimal_default)
                }
                
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': f'Failed to fetch vehicle: {str(e)}'})
                }
        
        # Handle vehicles locations endpoint
        if (path == '/api/v1/vehicles/locations' or path == '//api/v1/vehicles/locations') and method == 'GET':
            try:
                # Fleet scope (issues/2026-10-07-fleet-map-locations-route-times-out):
                # this route returned every fleet's positions to any caller. While it
                # timed out nobody received them; once it answers, a scoped caller
                # (fleet operator, guest, driver) sees only their fleets' vehicles,
                # the same rule as GET /api/v1/vehicles.
                _loc_scope = None if has_unscoped_access else set(user_fleet_ids)

                # Check cache first (unscoped callers only: the cached body is not
                # filtered by fleet).
                cache_table = dynamodb.Table(os.environ.get('DASHBOARD_METRICS_CACHE_TABLE'))
                
                try:
                    cache_response = cache_table.get_item(
                        Key={'metricKey': 'vehicle_locations'}
                    ) if _loc_scope is None else {}
                    
                    if 'Item' in cache_response:
                        cached_data = json.loads(cache_response['Item']['data'])
                        return {
                            'statusCode': 200,
                            'headers': cors_headers,
                            'body': json.dumps(cached_data)
                        }
                except Exception:
                    pass
                
                # Fallback: generate vehicle locations from vehicles table
                vehicles_table = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
                
                # Scan all vehicles (remove limit to get all 3135 vehicles)
                vehicles = []
                scan_kwargs = {}
                
                while True:
                    response = vehicles_table.scan(**scan_kwargs)
                    vehicles.extend(response['Items'])
                    
                    if 'LastEvaluatedKey' not in response:
                        break
                    scan_kwargs['ExclusiveStartKey'] = response['LastEvaluatedKey']
                if _loc_scope is not None:
                    vehicles = [v for v in vehicles if v.get('fleetId') in _loc_scope]

                # B.2: fleet names dict — one scan, not per car.
                # Brief: fleetName from the fleet record (one read of the fleets table).
                _loc_fleet_names: dict = {}
                try:
                    _flt_tbl = dynamodb.Table(os.environ.get('FLEETS_TABLE_NAME'))
                    _flt_r = _flt_tbl.scan(
                        ProjectionExpression='fleetId, #nm',
                        ExpressionAttributeNames={'#nm': 'name'},
                    )
                    for _fi in (_flt_r.get('Items') or []):
                        _fid = _fi.get('fleetId'); _fn = _fi.get('name')
                        if _fid and _fn:
                            _loc_fleet_names[str(_fid)] = str(_fn)
                except Exception:
                    pass   # display-only; missing fleet name is acceptable

                # Generate locations based on vehicle data
                vehicle_locations = []
                for vehicle in vehicles:
                    vehicle_id = vehicle.get('vehicleId', '')
                    fleet_id = vehicle.get('fleetId', '')
                    status = vehicle.get('status', 'active')
                    make = vehicle.get('make', 'Unknown')
                    model = vehicle.get('model', 'Unknown')
                    
                    # Priority: stored lat/lng > telemetry > skip
                    lat = vehicle.get('lastLat') or vehicle.get('lat')
                    lng = vehicle.get('lastLng') or vehicle.get('lng')
                    
                    if lat is not None and lng is not None:
                        try:
                            lat = float(lat)
                            lng = float(lng)
                        except (ValueError, TypeError):
                            continue
                    else:
                        continue  # No location data, skip vehicle
                    
                    vehicle_locations.append({
                        'vehicleId': vehicle_id,
                        'vin': vehicle.get('vin', f'VIN{vehicle_id.replace("VEH-", "")}'),
                        'fleetId': fleet_id,
                        'status': status,
                        'make': make,
                        'model': model,
                        'lat': lat,
                        'lng': lng,
                        'lastUpdate': int(time.time()),
                        'connectionStatus': vehicle.get('connectionStatus', 'disconnected'),
                        'inTrip': False,   # B.2: not in Redis, no trip data
                    })
                
                # Redis geo index (vehicle:locations) is the authoritative live-
                # position SOURCE — the vehicles table stores no lat/lng, so the
                # base list above is normally empty. Build a location for every
                # geo member (joining make/model/fleet/status from the scanned
                # vehicles), and enrich any pre-existing entry in place.
                try:
                    rc = _get_redis()
                    if rc:
                        geo_results = rc.geosearch("vehicle:locations", 0, 0, 20000)  # global
                        if geo_results:
                            existing = {vl["vehicleId"]: vl for vl in vehicle_locations}
                            vehicles_by_id = {v.get("vehicleId", ""): v for v in vehicles}
                            for geo in geo_results:
                                vid = geo.get("vehicleId")
                                if not vid:
                                    continue
                                vl = existing.get(vid)
                                if vl is None:
                                    if vid not in vehicles_by_id:
                                        # Not a registry vehicle the caller may see: either
                                        # outside a scoped caller's fleets, or no registry row
                                        # at all. 76 such members (removed partner vehicles:
                                        # real-WMI VINs, OEM1 asset ids) sat in the geo index
                                        # on 2026-10-07 and were drawn as "connected" with no
                                        # fleet (issues/2026-10-07-fleet-map-locations-route-
                                        # times-out). The fleet map shows registry vehicles only.
                                        continue
                                    v = vehicles_by_id.get(vid, {})
                                    vl = {
                                        'vehicleId': vid,
                                        'vin': v.get('vin', vid),
                                        'fleetId': v.get('fleetId', ''),
                                        'status': v.get('status', 'active'),
                                        'make': v.get('make', 'Unknown'),
                                        'model': v.get('model', 'Unknown'),
                                        'lat': geo["lat"],
                                        'lng': geo["lng"],
                                        'lastUpdate': int(time.time()),
                                        'connectionStatus': 'connected',
                                    }
                                    vehicle_locations.append(vl)
                                    existing[vid] = vl
                                else:
                                    vl["lat"] = geo["lat"]
                                    vl["lng"] = geo["lng"]
                                    vl["connectionStatus"] = "connected"
                                meta = rc.hgetall(f"vehicle:{vid}:meta")
                                if meta.get("lastSeenAt"):
                                    try: vl["lastUpdate"] = int(float(meta["lastSeenAt"]) / 1000)
                                    except ValueError: pass
                                # C4: inTrip from Redis meta tripId AND confirmed moving.
                                # A parked car retains meta.tripId for the signal's 7-day TTL
                                # after a completed trip (no writer removes it).  Require at
                                # least one live motion signal: ignitionOn=true OR speed > 0.
                                # C1: also require connectionStatus == 'connected'; a car that
                                #     stopped sending mid-trip resolves disconnected even with
                                #     a moving last frame (probe P-C4a).
                                # W4: only build the full live state when tripId is present —
                                #     the 3-hgetall cost for every geo member was the root
                                #     cause of the 2026-10-07 map 504 (issues/2026-10-07-...).
                                if meta.get("tripId"):
                                    # W4 fix: one pipelined HGETALL for the signals hash
                                    # (plus the already-cached catalog); never the full
                                    # builder (3 new sockets, re-fetches meta).
                                    # connectionStatus re-derived from meta we already hold.
                                    _cat = _get_signal_catalog(rc)
                                    _sig_by_name = {}
                                    try:
                                        _sig_reply = redis_pipeline.pipeline(
                                            rc.host, rc.port,
                                            [("HGETALL", f"vehicle:{vid}:signals")],
                                            timeout=rc.timeout,
                                        )
                                        # RESP2 HGETALL → flat [key, val, key, val, …] list
                                        _raw = _sig_reply[0] if _sig_reply else []
                                        if isinstance(_raw, list) and len(_raw) >= 2:
                                            _sig_by_name = {
                                                _cat.get(str(_raw[i]), {}).get(
                                                    "name", str(_raw[i])): _raw[i + 1]
                                                for i in range(0, len(_raw) - 1, 2)
                                            }
                                    except Exception:
                                        pass  # pipeline failure → inTrip=False (safe closed)
                                    _ignition_val = _sig_by_name.get("ignitionOn")
                                    # F13 S1: a non-numeric speed ("null" from a JSON
                                    # null) reads as 0, as the builder does; raising
                                    # here dropped every later geo member.
                                    try:
                                        _geo_speed = float(_sig_by_name.get("speed") or 0)
                                    except (TypeError, ValueError):
                                        _geo_speed = 0.0
                                    _geo_moving = (_ignition_val == "true") or _geo_speed > 0
                                    _conn_status = resolve_connection_status(
                                        meta, now_ms=int(time.time() * 1000))
                                    vl["inTrip"] = bool(
                                        _conn_status == "connected" and _geo_moving
                                    )  # C1 + C4
                                else:
                                    vl["inTrip"] = False
                except Exception as redis_err:
                    print(f"Redis locations source skipped: {redis_err}")

                # Last-known-state fallback: surface vehicles with a persisted
                # position in Redis that are NOT in the live geo index — e.g. FWE
                # vehicles whose trip just ended / telemetry paused. Reuses
                # _build_live_vehicle_state (the SAME path vehicle-detail uses) so the
                # map shows every vehicle's last-known location, not only live ones.
                try:
                    rc2 = _get_redis()
                    if rc2:
                        located_ids = {vl.get("vehicleId") for vl in vehicle_locations}
                        # _build_live_vehicle_state returns {} for a vehicle with no
                        # Redis meta, and costs three new TCP connections per vehicle.
                        # Calling it for all ~4,250 registry vehicles took this route
                        # to 32-60 s, past API Gateway's 29 s, so the map got a 504 and
                        # drew nothing (issues/2026-10-07-fleet-map-locations-route-
                        # times-out). Ask Redis once, pipelined, which candidates have
                        # meta, and build state only for those. If that read fails it
                        # raises and the fallback is skipped (live geo vehicles stay).
                        candidates = [
                            v.get("vehicleId", "") for v in vehicles
                            if v.get("vehicleId") and v.get("vehicleId") not in located_ids
                        ]
                        with_meta = redis_pipeline.keys_with_meta(
                            rc2.host, rc2.port, candidates, timeout=rc2.timeout)
                        for v in vehicles:
                            vid = v.get("vehicleId", "")
                            if not vid or vid in located_ids or vid not in with_meta:
                                continue
                            state = _build_live_vehicle_state(vid, rc2) or {}
                            cl = state.get("currentLocation")
                            if not cl:
                                continue
                            try:
                                flat = float(cl["latitude"]); flng = float(cl["longitude"])
                            except (KeyError, ValueError, TypeError):
                                continue
                            lu = int(time.time())
                            try:
                                raw_lu = float(cl.get("lastUpdated") or 0)
                                if raw_lu > 0:
                                    lu = int(raw_lu / 1000) if raw_lu > 1e12 else int(raw_lu)
                            except (ValueError, TypeError):
                                pass
                            # 30-day activity window: only surface a last-known
                            # position if the vehicle reported within the last 30 days.
                            if lu < int(time.time()) - (30 * 86400):
                                continue
                            vehicle_locations.append({
                                'vehicleId': vid,
                                'vin': v.get('vin', vid),
                                'fleetId': v.get('fleetId', ''),
                                'status': v.get('status', 'active'),
                                'make': v.get('make', 'Unknown'),
                                'model': v.get('model', 'Unknown'),
                                'lat': flat,
                                'lng': flng,
                                'lastUpdate': lu,
                                'connectionStatus': state.get("connectionStatus", "last-known"),
                                'inTrip': bool(state.get("currentTripId")
                                               and state.get("connectionStatus") == "connected"  # C1
                                               and (state.get("ignitionOn") is True
                                                    or float(state.get("speed") or 0) > 0)),  # C4
                            })
                            located_ids.add(vid)
                except Exception as lks_err:
                    print(f"LKS locations fallback skipped: {lks_err}")

                # B.2: add fleetName to every entry; default inTrip to False for
                # entries that weren't enriched via geo/LKS paths.
                for _vl in vehicle_locations:
                    _fid = _vl.get('fleetId')
                    if _fid and _fid in _loc_fleet_names:
                        _vl['fleetName'] = _loc_fleet_names[_fid]
                    _vl.setdefault('inTrip', False)

                def decimal_default(obj):
                    from decimal import Decimal
                    if isinstance(obj, Decimal):
                        return int(obj) if obj % 1 == 0 else float(obj)
                    raise TypeError
                
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'vehicles': vehicle_locations,
                        'total': len(vehicles),  # Total vehicles in database
                        'withLocations': len(vehicle_locations),  # All vehicles have generated locations
                        'cached': False,
                        'timestamp': int(time.time())
                    }, default=decimal_default)
                }
                
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': f'Failed to fetch vehicle locations: {str(e)}'})
                }
        
        # Handle maintenance-alerts endpoint
        if (path == '/api/v1/maintenance-alerts' or path == '//api/v1/maintenance-alerts') and method == 'GET':
            try:
                maintenance_alerts_table = dynamodb.Table(os.environ.get('MAINTENANCE_ALERTS_TABLE_NAME'))

                # Read through indexes, newest first (issues/2026-10-05-fleet-alert-
                # routes-scan, Fleet health PRD Must Have 1). It used to scan the
                # whole table on every request.
                #   - scoped caller, or an unscoped caller naming a fleet: that
                #     fleet's (the caller's) vehicles, one vehicleId-timestamp-index
                #     query per vehicle, merged;
                #   - unscoped caller, no fleet: severity-timestamp-index, one
                #     partition per severity (or the one `?severity=` names), merged.
                # `?status=` is a filter on those queries.
                try:
                    limit, page = maintenance_alerts_read.parse_paging(
                        query_params.get('limit'), query_params.get('page'))
                    time_range = maintenance_alerts_read.parse_time_range(
                        query_params.get('startTime'), query_params.get('endTime'))
                    severity = maintenance_alerts_read.parse_severity(query_params.get('severity'))
                    status_filter = maintenance_alerts_read.parse_status(query_params.get('status'))
                except ValueError as e:
                    return {'statusCode': 400, 'headers': cors_headers,
                            'body': json.dumps({'error': str(e)})}
                fleet_id = query_params.get('fleetId')

                # Fleet scope. Alert rows carry vehicleId but no fleetId, so a
                # scoped caller's rows are found through their vehicles: the fleet
                # they named (if they hold it) or all of theirs.
                # issues/2026-10-01-fleet-scope-second-pass
                denied = _deny_requested_fleet_out_of_scope(fleet_id)
                if denied:
                    return denied
                named_fleet = fleet_id if fleet_id and fleet_id != 'all' else None
                if not has_unscoped_access:
                    vehicle_ids = _scoped_vehicle_ids([named_fleet] if named_fleet else None)
                elif named_fleet:
                    vehicle_ids = _fleet_vehicle_ids([named_fleet])
                else:
                    vehicle_ids = None

                filters = {}
                if status_filter:
                    filters['status'] = status_filter

                # Fleet scale (issues/2026-10-05-maintenance-alerts-fleet-scale): the
                # per-vehicle summary table orders a scoped read newest first (so it
                # stops early) and holds exact counters, so `total` needs no COUNT
                # queries. Unusable (no marker, read error, odd value) -> the reads
                # below without it. Counters can't answer a time range, so a ranged
                # request still counts with COUNT queries.
                summary = None
                if vehicle_ids is None or vehicle_ids:
                    try:
                        summary = maintenance_alerts_read.load_summary(dynamodb.Table(
                            maintenance_alerts_read.summary_table_name(
                                os.environ.get('MAINTENANCE_ALERTS_TABLE_NAME'))))
                        if summary is None:
                            # Fixed token, so a CloudWatch metric filter can count the
                            # slow path (review cycle 1 S5).
                            print("MAINT_ALERTS_SUMMARY_FALLBACK route=list reason=no-marker")
                    except Exception as _summary_err:
                        # Exception type only: DynamoDB error messages can echo keys.
                        print(f"MAINT_ALERTS_SUMMARY_FALLBACK route=list reason=error "
                              f"type={type(_summary_err).__name__}")
                if vehicle_ids is not None:
                    # A caller with no vehicles reads nothing.
                    if severity:
                        filters['severity'] = severity
                    if summary is not None:
                        alerts, _read_stats = maintenance_alerts_read.latest_first_page(
                            maintenance_alerts_table, vehicle_ids, summary, page, limit,
                            time_range=time_range, filters=filters,
                            skip_uncounted=bool(filters) and time_range is None)
                        print(f"maintenance-alerts scoped read: {json.dumps(_read_stats, sort_keys=True)}")
                        if time_range is None:
                            total_count = maintenance_alerts_read.summary_total(
                                summary, vehicle_ids, severity=severity, status=status_filter)
                        else:
                            # Vehicles whose newest alert is before the range hold none in it.
                            total_count = maintenance_alerts_read.count_vehicles(
                                maintenance_alerts_table,
                                [v for v in vehicle_ids
                                 if v in summary and summary[v].latest >= time_range[0]],
                                time_range=time_range, filters=filters)
                    else:
                        alerts, total_count = maintenance_alerts_read.newest_first_page(
                            maintenance_alerts_table,
                            maintenance_alerts_read.vehicle_partitions(vehicle_ids), page, limit,
                            time_range=time_range, filters=filters)
                else:
                    use_counters = summary is not None and time_range is None
                    alerts, total_count = maintenance_alerts_read.newest_first_page(
                        maintenance_alerts_table,
                        maintenance_alerts_read.severity_partitions(severity), page, limit,
                        time_range=time_range, filters=filters, count=not use_counters)
                    if use_counters:
                        total_count = maintenance_alerts_read.summary_total(
                            summary, None, severity=severity, status=status_filter,
                            standard_only=True)

                def decimal_default(obj):
                    from decimal import Decimal
                    if isinstance(obj, Decimal):
                        return int(obj) if obj % 1 == 0 else float(obj)
                    raise TypeError

                dtc_text.plain_fault_text(alerts, 'dtcCode', 'message', _event_catalog_table)
                dtc_text.fleet_reading_text(alerts, 'message')

                # Pages past MAX_DEPTH are refused (400), so don't advertise them;
                # `total` stays the full count.
                total_pages = min((total_count + limit - 1) // limit,
                                  maintenance_alerts_read.MAX_DEPTH // limit)

                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'alerts': alerts,
                        'total': total_count,
                        'page': page,
                        'limit': limit,
                        'totalPages': total_pages,
                        'hasNextPage': page < total_pages,
                        'hasPrevPage': page > 1
                    }, default=decimal_default)
                }

            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': f'Failed to fetch maintenance alerts: {str(e)}'})
                }
        
        # ── Dealer roster (DMS-backed) ────────────────────────────────────
        #
        # Spec 2026-09-02-cms-dms-service-convergence T4.2. Replaces the
        # hardcoded `SERVICE_CENTER_OPTIONS` array the scheduling pickers used
        # to embed. Server-side rather than browser-direct per D3: keeping the
        # call here means one origin and one auth story for the CMS UI, no CORS
        # on the DMS API, and no re-adding the `dmsApiEndpoint` runtimeConfig
        # key that spec 2026-08-31-dms-standalone-ui T4.4 removed.
        #
        # CMS makes NO authorization decision here. It forwards the caller's own
        # Cognito token so DMS authorizes the END USER — that is D2/D3, and it
        # is the specific shape the CMS fail-open P0 taught: an authorization
        # decision taken by the caller on the callee's behalf is a decision
        # taken in the wrong place
        # (issues/2026-08-05-main-api-fail-open-authz-defaults/). There is no
        # service role and no fleet-scope check in this branch.
        #
        # EVERY failure path returns an error status. None returns an empty
        # list, because `{"dealers": []}` renders as "there are no service
        # centers" — a claim about the world — where the truth is "we could not
        # ask". That is the D5 rule and the same defect class as the fabricated
        # dealer column this spec removed.
        if path == '/api/v1/dealers' and method == 'GET':
            dms_endpoint = os.environ.get('DMS_API_ENDPOINT', '').strip()
            if not dms_endpoint:
                # Fail closed and say so. A hardcoded fallback roster here would
                # reintroduce exactly what T4.2 deleted, and would do it in a
                # place no frontend reviewer would look.
                print('GET /api/v1/dealers: DMS_API_ENDPOINT is not set')
                return {
                    'statusCode': 503,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'error': 'Dealer directory unavailable',
                        'detail': 'DMS_API_ENDPOINT is not configured on this stage.',
                    })
                }

            # The caller's bearer token is about to travel over this URL, so the
            # scheme is a security property rather than a style preference. The
            # value is operator-supplied via CDK, but an http:// typo would put
            # a live Cognito token on the wire in plaintext.
            if not dms_endpoint.startswith('https://'):
                print('GET /api/v1/dealers: DMS_API_ENDPOINT is not https')
                return {
                    'statusCode': 503,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'error': 'Dealer directory unavailable',
                        'detail': 'DMS_API_ENDPOINT must be an https:// URL.',
                    })
                }

            # Case-insensitive lookup: API Gateway's REST proxy integration
            # passes the client's header casing through unchanged, and browsers
            # are not consistent about it.
            _req_headers = event.get('headers') or {}
            auth_header = ''
            for _k, _v in _req_headers.items():
                if _k and _k.lower() == 'authorization':
                    auth_header = _v or ''
                    break
            if not auth_header:
                return {
                    'statusCode': 401,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'error': 'Missing Authorization header',
                        'detail': 'The dealer directory requires the caller to be authenticated.',
                    })
                }

            # _RefuseRedirects is defined at module level (D-G5f hoist).
            _opener = urllib.request.build_opener(_RefuseRedirects)

            dms_url = dms_endpoint.rstrip('/') + '/api/dms/fleet/dealers'
            try:
                _req = urllib.request.Request(
                    dms_url,
                    method='GET',
                    headers={
                        'Authorization': auth_header,
                        'Content-Type': 'application/json',
                    },
                )
                with _opener.open(_req, timeout=8) as _resp:
                    _payload = json.loads(_resp.read().decode('utf-8'))
                _dealers = _payload.get('dealers') or []
                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'dealers': _dealers,
                        'dealerCount': len(_dealers),
                    })
                }
            except urllib.error.HTTPError as _he:
                # Pass the status through rather than flattening to 500: a 403
                # means "this caller may not read the roster", which the UI must
                # be able to distinguish from "DMS is broken". The DMS body is
                # deliberately NOT forwarded — it is another service's error
                # shape and could carry detail CMS has not reviewed.
                print(f'GET /api/v1/dealers: DMS returned {_he.code}')
                return {
                    'statusCode': _he.code if _he.code in (401, 403) else 502,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'error': 'Dealer directory unavailable',
                        'detail': f'DMS responded {_he.code}.',
                    })
                }
            except Exception as _e:
                print(f'GET /api/v1/dealers: DMS call failed: {_e}')
                return {
                    'statusCode': 504,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'error': 'Dealer directory unavailable',
                        'detail': 'Could not reach the DMS dealer directory.',
                    })
                }

        # ── Service History Endpoints (spec 2026-09-02-cms-dms-service-convergence T5.2) ──
        #
        # When DMS_API_ENDPOINT is configured with an https:// URL, GET hydrates from
        # DMS with cache fallback per D-G5d, and POST creates the RO in DMS and then
        # writes the cache row (D-G5h — cache write only after DMS 201). When
        # DMS_API_ENDPOINT is unset/empty the routes fall through to legacy behaviour
        # (D-G5b — inert on deploy until an operator opts in).
        #
        # VIN→vehicleId resolution (D-G5e): vehicleId != vin on some vehicles
        # (divergent on ~3/8 sampled). Resolution is two-step — GetItem first (the
        # backfilled case where vehicle_vin stores vehicleId), then Query on vin-index.
        # No scan fallback: an unresolvable value yields vin=None on that row and a log
        # line. ui_stack.py adds one IAM statement for the vin-index Query.
        #
        # D-G5c correlation key: roId (stamped on the cache row by POST) or the
        # deterministic prefix bfsh-<sha256(vehicleId|serviceDate)[:24]> — same pure
        # function as DMS's backfill_service_history.derive_ro_id so legacy rows
        # correlate without storing anything extra.
        #
        # D-G5f: _RefuseRedirects is defined at module level and shared with GET
        # /api/v1/dealers (the dealers branch now just uses it, no longer defines it).

        def _redact_vin(vin: str) -> str:  # noqa: F811
            """Return a log-safe suffix of the VIN (last 6 chars, prefixed with ***).

            Byte-for-byte copy of services/data_processing/lambda/dms_ro_cache_invalidator/
            handler.py:_redact_vin — deliberately including the *** prefix and the
            len(vin) < 6 boundary — so a single grep for *** finds every site and the
            copies cannot drift. F6.2 / security review Cycle 8 W2.
            VINs are NEVER written to logs in full. See the F2.2 decision (commit 18aff824).
            """
            if not vin or len(vin) < 6:  # noqa: PLR2004
                return "***"
            return f"***{vin[-6:]}"

        def _scrub_identifier(text, identifier):
            """Return *text* with every occurrence of *identifier* redacted.

            The property this enforces is **"the caller-supplied identifier does not
            reach CloudWatch by ANY channel"** — deliberately stated that way rather
            than as a list of call sites, because a site list is what let this defect
            through once already.

            F6.2 redacted the interpolated *format field* and left the adjacent
            exception interpolating raw. A botocore `ValidationException` echoes the
            offending value, so a single line both redacted and published the same
            VIN::

                step1 failed for ***109186: ValidationException:
                    value 1HGBH41JXMN109186 is invalid

            Any string built from an exception, a response, or a message that could
            have observed the identifier goes through here first. Security review
            Cycle 9 W1 / F7.1.

            SCOPE: "any channel" means any channel **that carries the
            caller-supplied vehicle identifier**, which is what W1 was about. It is
            not a module-wide claim about exception text in general — the DMS-path
            POST 500 deliberately logs its exception raw, because nothing on that
            path has observed the identifier and the operator needs the detail (see
            F7.2's log line and its correlationId).
            """
            _s = str(text)
            _id = str(identifier or '')
            # Substitution is declined below the _redact_vin boundary, and the reason
            # is corruption rather than disclosure: a <6-character identifier redacts
            # to a bare '***', so replacing it would rewrite every occurrence of a
            # short substring anywhere in the message, including in text that has
            # nothing to do with the identifier. The raw short value therefore DOES
            # remain in the exception text on this branch — accepted because a value
            # that short is not a VIN (ISO 3779 is 17 characters) and production
            # vehicleIds are ~10+, so the branch is unreachable with a real
            # identifier. Note this is the opposite of the format field, which
            # _redact_vin masks to '***' and which discloses nothing.
            if not _id or len(_id) < 6:  # noqa: PLR2004
                return _s
            return _s.replace(_id, _redact_vin(_id))

        def _resolve_vin_for_vehicle_id(vehicle_id_value):
            """Return (vehicleId, vin) for a caller-supplied value.

            Per D-G5e: vehicleId != vin on some vehicles, so a naive copy is wrong.

            Step 1: GetItem on vehicleId — a hit means the value already IS a vehicleId
            (the backfilled case where vehicle_vin stores vehicleId).
            Step 2: Query vin-index — for cases where the caller supplied a real VIN.

            Returns (resolved_vehicleId, vin) where:
              - resolved_vehicleId is the DDB primary key to query service-history
              - vin is the real VIN to forward to DMS (may be None if unresolvable —
                caller still gets their cache rows, just no DMS VIN filtering)

            No scan fallback: storage_stack.py:498 records that a scan fallback "made
            a MISSING index look merely like a slow one for months". An unresolvable
            value returns (vehicle_id_value, None) and logs — never a guessed id.
            """
            vehicles_tbl = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME'))
            # Step 1: try as vehicleId directly
            try:
                hit = vehicles_tbl.get_item(Key={'vehicleId': vehicle_id_value}).get('Item')
                if hit:
                    # 'vin' present-vs-absent on the record, NOT 'vin != vehicleId', is
                    # the signal that decides whether to forward a VIN filter to DMS.
                    #
                    # Some vehicles (e.g. Ford-style VINs used as the vehicleId) have a
                    # 'vin' attribute that legitimately equals vehicleId — that is the
                    # real VIN, not a synthesized copy. The prior guard
                    # (`vin_value != vehicle_id_value`) conflated "vin absent" with
                    # "vin present and equal", so it silently omitted the VIN filter for
                    # this vehicle shape and DMS fell back to its unscoped default —
                    # returning ~45 cross-fleet rows for a vehicle with 12 real ones.
                    # See issues/2026-09-12-vin-equals-vehicleid-resolver-treats-as-unresolvable/.
                    #
                    # D-G5e's original intent (do not FABRICATE a vin from vehicleId
                    # when the record has no vin at all) is preserved by checking
                    # `'vin' in hit` rather than truthiness of vin_value against
                    # vehicle_id_value.
                    if 'vin' in hit and hit.get('vin'):
                        return vehicle_id_value, hit['vin']
                    # vehicleId found but vin attribute absent/empty (backfilled row):
                    # return the vehicleId with None vin so DMS call omits VIN filter.
                    return vehicle_id_value, None
            except Exception as _e:
                # F7.1: the exception text goes through _scrub_identifier too. Naming
                # the class keeps the diagnostic — a resolver failure with no detail is
                # how a missing index looks merely slow (storage_stack.py:498).
                print(
                    f'service-history VIN resolver step1 failed for '
                    f'{_redact_vin(vehicle_id_value)}: {type(_e).__name__}: '
                    f'{_scrub_identifier(_e, vehicle_id_value)}'
                )

            # Step 2: query vin-index (vehicle_id_value might be a real VIN)
            vehicles_tbl_name = os.environ.get('VEHICLES_TABLE_NAME', '')
            try:
                from boto3.dynamodb.conditions import Key as _Key  # noqa: PLC0415
                _result = dynamodb.Table(vehicles_tbl_name).query(
                    IndexName='vin-index',
                    KeyConditionExpression=_Key('vin').eq(vehicle_id_value),
                    ProjectionExpression='vehicleId, vin',
                )
                _items = _result.get('Items', [])
                if _items:
                    resolved = _items[0]['vehicleId']
                    return resolved, vehicle_id_value  # value was a real VIN
                print(f'service-history VIN resolver: no vehicle found for {_redact_vin(vehicle_id_value)} (vin-index miss)')
            except Exception as _e:
                # F7.1: same treatment as step 1 — see _scrub_identifier.
                print(
                    f'service-history VIN resolver step2 failed for '
                    f'{_redact_vin(vehicle_id_value)} '
                    f'(index={vehicles_tbl_name}/vin-index): '
                    f'{type(_e).__name__}: {_scrub_identifier(_e, vehicle_id_value)}'
                )

            # Unresolvable — return as-is so cache path still works
            return vehicle_id_value, None

        def _sh_decimal_default(obj):
            """Local Decimal serialiser for service-history routes.

            Several other handlers define the same helper inline; Python treats
            `decimal_default` as a local variable for the whole handler because of
            those `def` lines, so code paths reaching this branch without first
            executing one of them would get UnboundLocalError. Named distinctly.

            The rename fixed the collision on the FUNCTION name and missed the
            same mechanism one level down on the TYPE name: `Decimal` is imported
            at module level AND re-imported 30 times inside handler(), which makes
            it a handler-local too. None of those 30 imports execute on the
            service-history path, so this closure referenced an unbound local and
            every GET that actually carried a Decimal returned 500. The def-local
            import below is the fix — it is what every sibling `decimal_default`
            already does. See test_no_nested_def_closes_over_a_shadowed_import,
            which asserts this structurally instead of by comment.
            """
            from decimal import Decimal
            if isinstance(obj, Decimal):
                return int(obj) if obj % 1 == 0 else float(obj)
            raise TypeError

        if path == '/api/v1/service-history' and method == 'GET':
            # D-G5g: CMS-side auth check stays on the CACHE path only. The existing
            # get_allowed_vehicle_ids() / has_unscoped_access checks are applied when
            # reading from CMS's own table. On the live DMS path, CMS forwards the
            # caller's token and lets DMS authorize the end user — no CMS-side fleet
            # filter on the DMS request. That is D2/D3 and the shape the fail-open
            # P0 taught; inverting it here is a security defect, not a convenience.
            dms_endpoint = os.environ.get('DMS_API_ENDPOINT', '').strip()

            if not dms_endpoint:
                # ── D-G5b: LEGACY path — DMS_API_ENDPOINT is unset ───────────────
                # Byte-for-byte unchanged behaviour. The cache table is still the
                # primary store on this stage. No dataSource envelope emitted, so
                # legFromBody() yields "live", which is true because the table IS
                # primary here.
                try:
                    vehicle_id = query_params.get('vehicleId')
                    service_type = query_params.get('serviceType')
                    limit = int(query_params.get('limit', 50))

                    if vehicle_id and not has_unscoped_access:
                        allowed = get_allowed_vehicle_ids()
                        if allowed is not None and vehicle_id not in allowed:
                            return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Access denied'})}

                    service_history_table = dynamodb.Table(os.environ.get('SERVICE_HISTORY_TABLE_NAME'))

                    if vehicle_id:
                        response = service_history_table.query(
                            KeyConditionExpression='vehicleId = :vehicleId',
                            ExpressionAttributeValues={':vehicleId': vehicle_id},
                            ScanIndexForward=False,
                            Limit=limit
                        )
                    elif service_type:
                        response = service_history_table.query(
                            IndexName='ServiceTypeIndex',
                            KeyConditionExpression='serviceType = :serviceType',
                            ExpressionAttributeValues={':serviceType': service_type},
                            ScanIndexForward=False,
                            Limit=limit
                        )
                        if not has_unscoped_access:
                            allowed = get_allowed_vehicle_ids()
                            if allowed is not None:
                                response['Items'] = [i for i in response.get('Items', []) if i.get('vehicleId') in allowed]
                    else:
                        response = service_history_table.scan(Limit=limit)
                        if not has_unscoped_access:
                            allowed = get_allowed_vehicle_ids()
                            if allowed is not None:
                                response['Items'] = [i for i in response.get('Items', []) if i.get('vehicleId') in allowed]

                    return {
                        'statusCode': 200,
                        'headers': cors_headers,
                        'body': json.dumps({
                            'serviceRecords': _project_service_records(response.get('Items', [])),
                            'count': len(response.get('Items', []))
                        }, default=_sh_decimal_default)
                    }
                except Exception as e:
                    return {
                        'statusCode': 500,
                        'headers': cors_headers,
                        'body': json.dumps({'error': f'Failed to fetch service history: {str(e)}'})
                    }

            # ── D-G5b: fail-closed on a non-https endpoint ────────────────────────
            # A misconfigured endpoint (e.g. http:// typo) is an operator error that
            # must be visible. Silently serving legacy data under a half-configured
            # integration is how the 18-day inert DRIVER_SELF_GUARD_ENABLED happened.
            if not dms_endpoint.startswith('https://'):
                print('GET /api/v1/service-history: DMS_API_ENDPOINT is not https')
                return {
                    'statusCode': 503,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'error': 'Service history unavailable',
                        'detail': 'DMS_API_ENDPOINT must be an https:// URL.',
                    })
                }

            # ── D-G5b: DMS-backed read-through path ──────────────────────────────
            vehicle_id = query_params.get('vehicleId')

            # D-G5g: CMS-side scope check on the CACHE path only (applied below when
            # we read from service_history_table). The DMS call carries the caller's
            # token; DMS authorises the end user.

            # D-G5g: Authorization header — same pattern as GET /api/v1/dealers.
            _req_headers_sh = event.get('headers') or {}
            auth_header_sh = ''
            for _k, _v in _req_headers_sh.items():
                if _k and _k.lower() == 'authorization':
                    auth_header_sh = _v or ''
                    break
            if not auth_header_sh:
                # D-G5d: "impossible" case — treat as a failed DMS leg.
                # Fall through to cache-or-502 path below.
                dms_records = None
                dms_failed = True
            else:
                # ── VIN hop (D-G5e) ──────────────────────────────────────────────
                # vehicleId may not equal vin; resolve before calling DMS.
                resolved_vehicle_id, resolved_vin = (
                    _resolve_vin_for_vehicle_id(vehicle_id)
                    if vehicle_id else (None, None)
                )

                # ── DMS call ─────────────────────────────────────────────────────
                _dms_opener = urllib.request.build_opener(_RefuseRedirects)
                _dms_path = '/api/dms/fleet/repair-orders'
                # D1 (spec 2026-09-10-service-history-read-path-correctness):
                # route scoped reads through DMS's ``vin-index`` GSI by
                # appending ``?vehicle_vin=<resolved>``.  DMS's
                # ``list_fleet_repair_orders`` reads that parameter and queries
                # the GSI once instead of falling back to the admin scan of
                # 100 of 43,200 rows (the defect this spec fixes).
                #
                # SUPERSEDES the earlier F4.3 stance ("do NOT append ?vin="),
                # which was correct for the admin-scan-only DMS handler that
                # existed BEFORE Group 2 of this spec added the parameter.
                #
                # ``urllib.parse.quote`` is used because a VIN is a URL path
                # value with a bounded alphabet, but a malicious or malformed
                # caller-supplied value could otherwise inject.  Same posture
                # as the rest of this module — encode at the boundary.
                #
                # Def-local ``import urllib.parse`` follows the same discipline
                # as ``_sh_decimal_default`` above: 35 function-local imports
                # inside ``handler()`` make several standard-lib names
                # handler-locals, so referencing an outer-scope
                # ``urllib.parse`` from within handler() is the class of bug
                # that test_no_shadowed_import_closures.py guards.  Local
                # import removes the entire class.
                import urllib.parse as _urllib_parse  # noqa: PLC0415
                _dms_query = ''
                if resolved_vin:
                    _dms_query = '?vehicle_vin=' + _urllib_parse.quote(
                        str(resolved_vin), safe='',
                    )
                _dms_url = dms_endpoint.rstrip('/') + _dms_path + _dms_query
                dms_records = None
                dms_failed = False
                try:
                    _dms_req = urllib.request.Request(
                        _dms_url,
                        method='GET',
                        headers={
                            'Authorization': auth_header_sh,
                            'Content-Type': 'application/json',
                        },
                    )
                    with _dms_opener.open(_dms_req, timeout=10) as _dms_resp:
                        _dms_payload = json.loads(_dms_resp.read().decode('utf-8'))
                    # F4.1: DMS returns {"items": [...]} (ok_response from
                    # list_fleet_repair_orders). A missing "items" key means a
                    # failed/malformed leg — treat as failure, not an empty list.
                    if 'items' not in _dms_payload:
                        print('GET /api/v1/service-history: DMS response missing "items" key')
                        dms_failed = True
                    else:
                        dms_records = _dms_payload['items']
                except Exception as _dms_e:
                    print(f'GET /api/v1/service-history: DMS call failed: {_dms_e}')
                    dms_failed = True

            # ── Cache read ────────────────────────────────────────────────────────
            # D-G5g: CMS-side fleet scope check applied HERE, on CMS's own table.
            # F4.3: read limit/serviceType from query params for merged-list filtering.
            cache_items = []
            _sh_limit = int(query_params.get('limit', 50))
            _sh_service_type = query_params.get('serviceType')
            try:
                service_history_table = dynamodb.Table(os.environ.get('SERVICE_HISTORY_TABLE_NAME'))
                if vehicle_id:
                    if vehicle_id and not has_unscoped_access:
                        allowed = get_allowed_vehicle_ids()
                        if allowed is not None and vehicle_id not in allowed:
                            return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Access denied'})}
                    _cache_resp = service_history_table.query(
                        KeyConditionExpression='vehicleId = :vehicleId',
                        ExpressionAttributeValues={':vehicleId': vehicle_id},
                        ScanIndexForward=False,
                        Limit=200
                    )
                    cache_items = _cache_resp.get('Items', [])
                else:
                    _cache_resp = service_history_table.scan(Limit=200)
                    cache_items = _cache_resp.get('Items', [])
                    if not has_unscoped_access:
                        allowed = get_allowed_vehicle_ids()
                        if allowed is not None:
                            cache_items = [i for i in cache_items if i.get('vehicleId') in allowed]
            except Exception as _ce:
                print(f'GET /api/v1/service-history: cache read failed: {_ce}')
                cache_items = []

            # ── D-G5d: failed DMS + empty cache = 502 ────────────────────────────
            # `200 {"serviceRecords": []}` after a failed upstream is a claim that
            # this vehicle has no service history; the truth is we could not ask.
            # D5 rule: failure never renders as an empty list.
            if dms_failed and not cache_items:
                return {
                    'statusCode': 502,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'error': 'Service history unavailable',
                        'detail': 'Could not retrieve service history from DMS and the cache is empty.',
                    })
                }

            # ── D-G5c: merge DMS records with cache row extras ────────────────────
            # Build a map from correlation key → cache row extras (fields DMS does not own).
            # Correlation: roId (stamped by POST) or the deterministic prefix
            # bfsh-sha256(vehicleId|serviceDate)[:24] — mirrors DMS's backfill function.
            def _bfsh_key(vid, sdate):
                return 'bfsh-' + hashlib.sha256(f'{vid}|{sdate}'.encode()).hexdigest()[:24]

            cache_by_key = {}
            for _ci in cache_items:
                _ck = _ci.get('roId') or _bfsh_key(
                    _ci.get('vehicleId', ''), _ci.get('serviceDate', '')
                )
                cache_by_key[_ck] = _ci

            merged_records = []
            dms_keys_seen = set()

            # F5.2: memoized VIN resolver for the unscoped GET (no vehicleId param).
            # D-G5j defect 2: when vehicle_id is absent, resolved_vehicle_id was ''
            # for every row, so the mapper never emitted vehicleId on any record and
            # (via the F5.1 defect) the cache's vehicleId was stripped too.
            # Fix: resolve each distinct vehicle_vin once per request; N rows on M
            # distinct vehicles cost M GetItem/Query calls, not N.
            # No scan fallback (storage_stack.py:498).
            _vin_resolve_memo: dict = {}  # vehicle_vin → (resolved_vehicle_id, resolved_vin)

            def _resolve_for_row(row_vehicle_vin: str):
                """Return (vehicleId, vin) for a DMS row's vehicle_vin, memoized."""
                _v = str(row_vehicle_vin or '').strip()
                if not _v:
                    return '', None
                if _v not in _vin_resolve_memo:
                    _vin_resolve_memo[_v] = _resolve_vin_for_vehicle_id(_v)
                return _vin_resolve_memo[_v]

            if not dms_failed and dms_records is not None:
                for _dr in dms_records:
                    # D1 (spec 2026-09-10-service-history-read-path-correctness):
                    # DMS filters server-side via the ``vin-index`` GSI query
                    # (``?vehicle_vin=<resolved>`` appended above).  The
                    # previous client-side VIN filter is DELETED — DMS now
                    # returns only rows for the requested VIN, and CMS trusts
                    # the answer.  R2 mutation target: restoring the filter
                    # causes DMS-trusted rows whose vehicle_vin differs from
                    # the resolved VIN (backfilled shape, F-G5a) to be
                    # dropped, which the T1.3(b) red test catches.

                    # F5.2: for unscoped GET, resolve vehicleId per row (memoized).
                    # For a scoped GET, resolved_vehicle_id/resolved_vin already exist.
                    if vehicle_id:
                        _row_vehicle_id = resolved_vehicle_id or ''
                    else:
                        _row_vehicle_id, _ = _resolve_for_row(
                            str(_dr.get('vehicle_vin') or '')
                        )

                    # F4.1: use _ro_to_service_record mapper per D-G5i field table.
                    # The mapper emits a key only when it has a value, so a DMS row
                    # missing a field does not blank the corresponding cache entry.
                    _mapped = _ro_to_service_record(_dr, resolved_vehicle_id=_row_vehicle_id)

                    # Derive correlation key from the mapped serviceId (ro_id)
                    _corr = _mapped.get('serviceId') or _bfsh_key(
                        _mapped.get('vehicleId', ''), _mapped.get('serviceDate', '')
                    )
                    dms_keys_seen.add(_corr)
                    _cache_extras = cache_by_key.get(_corr, {})
                    # F5.1 (D-G5j): merge is {**_cache_extras, **_mapped}.
                    # The prior code excluded cache keys in _DMS_OWNED_SERVICE_FIELDS
                    # unconditionally, discarding cache values for any DMS-owned key
                    # the mapper deliberately omitted (e.g. 'vin' when vehicle_vin ==
                    # resolved vehicleId). The mapper's omission is the signal; the
                    # merge must respect it by letting _mapped win only where _mapped
                    # actually supplies a key.  Merge order is the load-bearing property:
                    # _mapped appears second so it overwrites _cache_extras on overlap,
                    # but contributes nothing where it has no key.
                    _merged = {**_cache_extras, **_mapped}
                    # D3 (spec 2026-09-10): per-row provenance.  Set AFTER the
                    # merge so a stray ``provenance`` value in either input
                    # cannot spoof the label.  ``'dms'`` is authoritative here:
                    # the row was returned by DMS's GSI query, so its live-ness
                    # is derived from having reached the authoritative store,
                    # not from any field value.
                    _merged['provenance'] = 'dms'
                    merged_records.append(_merged)

            # D-G5c: cache-only rows — included, labelled dataSource: 'cache'
            # A cache row with no DMS counterpart is cached data not in the authoritative
            # store. Excluding it would make history vanish on stages where the backfill
            # hasn't run; including it unlabelled would assert freshness we don't have.
            #
            # D3 + D4 (spec 2026-09-10-service-history-read-path-correctness):
            # each cache-only row is stamped ``provenance: 'cache'`` (D3), and
            # a legacy row lacking ``serviceId`` projects ``roId`` into it (D4)
            # so a real record is never returned unidentified.  The stamp is
            # applied AFTER the merge (below the D1 DMS loop) so a cache row
            # that happened to carry a stray ``provenance`` field cannot spoof
            # the label.  Both fields are attached in place on the cache row
            # dict — safe because ``cache_by_key`` values are the mutable
            # projection-time copies, not the raw DDB items.
            cache_only_rows = [
                v for k, v in cache_by_key.items() if k not in dms_keys_seen
            ]
            for _c in cache_only_rows:
                _c['provenance'] = 'cache'
                # D4: serviceId falls back to roId for legacy cache rows.
                if not _c.get('serviceId') and _c.get('roId'):
                    _c['serviceId'] = _c['roId']
            has_cache_only = bool(cache_only_rows)
            # cacheOnlyCount is computed BEFORE the serviceType filter + limit
            # so the caller sees the true fraction of the payload sourced from
            # cache, not a post-limit count that could drop cache-only rows
            # from the visible page (their serviceDate is usually older, so
            # newest-first sort sinks them below a 50-row limit).  This
            # difference matters when the count is used to size a staleness
            # banner — the banner should describe reality, not the page.
            cache_only_count = len(cache_only_rows)
            merged_records.extend(cache_only_rows)

            # F4.3: sort merged list newest-first by serviceDate (already guaranteed
            # by DMS's own sort on the DMS records, but cache-only rows need ordering).
            merged_records.sort(
                key=lambda r: r.get('serviceDate') or r.get('createdAt') or '',
                reverse=True,
            )

            # F4.3: apply serviceType filter and limit to the merged list.
            if _sh_service_type:
                merged_records = [
                    r for r in merged_records
                    if r.get('serviceType') == _sh_service_type
                ]
            merged_records = merged_records[:_sh_limit]

            # D3 (spec 2026-09-10-service-history-read-path-correctness):
            # ``dataSource`` becomes a three-value enum — 'live' | 'cache' |
            # 'mixed' — and ``asOf`` is present ONLY when at least one
            # cache-only row exists AND is defined as the OLDEST cache-only
            # row's timestamp (worst-case staleness the user should see, not
            # the newest).  ``cacheOnlyCount`` is always emitted so the
            # frontend can distinguish "we don't know" (field absent) from
            # "explicitly zero" (field present and zero).
            #
            # Ordering matters: ``dms_failed`` overrides everything and
            # produces the pure ``cache`` label — regardless of whether any
            # DMS rows made it into merged_records (they didn't, because the
            # ``if not dms_failed`` guard skipped the DMS branch above).
            # Then mixed vs live is decided by whether ``has_cache_only`` is
            # true.  This preserves the "never present stale as live" property
            # that motivated the whole D3 change.
            if dms_failed:
                _data_source = 'cache'
                _as_of = min(
                    (
                        r.get('cachedAt') or r.get('createdAt', '')
                        for r in cache_items
                        if r.get('cachedAt') or r.get('createdAt')
                    ),
                    default=None,
                )
            elif has_cache_only:
                _data_source = 'mixed'
                _as_of = min(
                    (
                        r.get('cachedAt') or r.get('createdAt', '')
                        for r in cache_only_rows
                        if r.get('cachedAt') or r.get('createdAt')
                    ),
                    default=None,
                )
            else:
                _data_source = 'live'
                _as_of = None

            _envelope: dict = {
                'dataSource': _data_source,
                # Spec D3: cacheOnlyCount is always present.  Zero is
                # meaningful — a UI that sees an absent key would fall back to
                # "we don't know", which is a different fact.
                'cacheOnlyCount': cache_only_count if not dms_failed else len(cache_items),
            }
            # Spec D3: ``asOf`` omitted entirely when there are no cache-only
            # rows.  The T1.3(d) red test asserts absence with ``'asOf' not in
            # body``, not ``is None`` — so the key must not be present at all.
            if _as_of:
                _envelope['asOf'] = _as_of

            return {
                'statusCode': 200,
                'headers': cors_headers,
                'body': json.dumps({
                    'serviceRecords': _project_service_records(merged_records),
                    'count': len(merged_records),
                    **_envelope,
                }, default=_sh_decimal_default)
            }

        if path == '/api/v1/service-history' and method == 'POST':
            # D-G5g: _deny_viewer() stays unconditionally on POST — read-only principals
            # must not reach any write path.
            denied = _deny_viewer()
            if denied: return denied

            dms_endpoint = os.environ.get('DMS_API_ENDPOINT', '').strip()

            if not dms_endpoint:
                # ── D-G5b: LEGACY path — write to CMS table only ─────────────────
                try:
                    # parse_float=Decimal: DynamoDB rejects Python floats outright
                    # ("Float types are not supported"), so a body carrying
                    # cost.total: 249.99 would 500 at put_item. Parsing floats
                    # straight to Decimal means none ever exists. Responses are
                    # unaffected — _sh_decimal_default coerces Decimal back out.
                    #
                    # The local import is REQUIRED, not redundant: `Decimal` is
                    # shadowed into a handler-local by ~35 function-local imports
                    # elsewhere in handler(), none of which execute on this path,
                    # so referencing the module-level one here raises
                    # UnboundLocalError. Verified by test_post_with_a_float_cost_
                    # does_not_error, which caught exactly this while fixing the float bug.
                    from decimal import Decimal
                    body = json.loads(event.get('body', '{}'), parse_float=Decimal)
                    entry = body.get('entry', body)

                    if not has_unscoped_access:
                        allowed = get_allowed_vehicle_ids()
                        if allowed is not None and entry.get('vehicleId') not in allowed:
                            return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Access denied'})}

                    service_record = {
                        'vehicleId': entry['vehicleId'],
                        'serviceDate': entry['serviceDate'],
                        'serviceType': entry['serviceType'],
                        'dealerId': entry['dealerId'],
                        'mileage': entry.get('mileage'),
                        'serviceDetails': entry.get('serviceDetails', {}),
                        'cost': entry.get('cost', {}),
                        'technician': entry.get('technician'),
                        'warranty': entry.get('warranty', {}),
                        'createdAt': datetime.utcnow().isoformat(),
                        'updatedAt': datetime.utcnow().isoformat()
                    }

                    service_history_table = dynamodb.Table(os.environ.get('SERVICE_HISTORY_TABLE_NAME'))
                    service_history_table.put_item(Item=service_record)

                    return {
                        'statusCode': 201,
                        'headers': cors_headers,
                        'body': json.dumps({'serviceRecord': service_record}, default=_sh_decimal_default)
                    }
                except Exception as e:
                    return {
                        'statusCode': 500,
                        'headers': cors_headers,
                        'body': json.dumps({'error': f'Failed to create service record: {str(e)}'})
                    }

            # ── D-G5b: fail-closed on non-https endpoint ──────────────────────────
            if not dms_endpoint.startswith('https://'):
                print('POST /api/v1/service-history: DMS_API_ENDPOINT is not https')
                return {
                    'statusCode': 503,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'error': 'Service history unavailable',
                        'detail': 'DMS_API_ENDPOINT must be an https:// URL.',
                    })
                }

            # ── D-G5b: DMS-backed POST path ───────────────────────────────────────
            # D-G5h: write the cache row ONLY after DMS accepts the booking.
            # A failed booking must leave no CMS row claiming service was scheduled.
            # The inverse (write then call) is a silent-success shape.
            try:
                body_str = event.get('body', '{}') or '{}'
                # parse_float=Decimal, and it matters MORE on this branch than on
                # the legacy one. DynamoDB rejects Python floats, so a body with
                # cost.total: 249.99 raised TypeError at the cache put_item —
                # which D-G5h places AFTER the DMS booking commits. The caller got
                # a 500 while a real repair order existed at a real rooftop, and a
                # retry created a second one. Parsing here, before the DMS call,
                # removes this failure class from the post-commit window entirely
                # rather than just fixing the type.
                # See issues/2026-09-10-service-history-post-floats-500-after-dms-
                # commits-orphaning-repair-orders/.
                #
                # The local import is REQUIRED: `Decimal` is shadowed into a
                # handler-local by ~35 function-local imports elsewhere in
                # handler(), none of which run on this path, so the module-level
                # one is unreachable here and a bare reference raises
                # UnboundLocalError — the same class as the two 500s fixed today.
                from decimal import Decimal
                _body = json.loads(body_str, parse_float=Decimal)
                # F4.2: handle {entry: {...}} wrapped shape — ScheduleServiceModal.tsx
                # posts the wrapped shape; unwrap it so both callers work.
                _body = _body.get('entry', _body)

                vehicle_id_post = _body.get('vehicleId') or _body.get('vehicle_id', '')
                dealer_id_post = _body.get('dealerId') or _body.get('dealer_id', '')
                description_post = _body.get('description', '')
                recall_id_post = _body.get('recallId') or _body.get('recall_id')
                channel_pref_post = _body.get('customerChannelPref') or _body.get('customer_channel_pref')
                status_post = _body.get('status', 'scheduled')
                # F4.2: preserve caller's serviceDate — it is the table's sort key;
                # overwriting with today collapses two bookings for one vehicle into one row.
                service_date_post = _body.get('serviceDate') or datetime.utcnow().isoformat()[:10]

                # D-G5g: CMS-side fleet scope check on the POST path.
                if not has_unscoped_access:
                    allowed = get_allowed_vehicle_ids()
                    if allowed is not None and vehicle_id_post not in allowed:
                        return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Access denied'})}

                # D-G5e: resolve VIN for DMS call
                _resolved_vid_post, _resolved_vin_post = (
                    _resolve_vin_for_vehicle_id(vehicle_id_post)
                    if vehicle_id_post else (vehicle_id_post, None)
                )

                # F4.2: unresolvable VIN is an explicit error — do NOT substitute
                # vehicleId in vehicle_vin (D-G5d "impossible" case, D-G5e forbids it).
                if vehicle_id_post and _resolved_vin_post is None:
                    return {
                        'statusCode': 502,
                        'headers': cors_headers,
                        'body': json.dumps({
                            'error': 'Service history booking failed',
                            'detail': 'Vehicle VIN could not be resolved for DMS booking.',
                        })
                    }

                # Authorization header
                _req_headers_post = event.get('headers') or {}
                auth_header_post = ''
                for _k, _v in _req_headers_post.items():
                    if _k and _k.lower() == 'authorization':
                        auth_header_post = _v or ''
                        break
                if not auth_header_post:
                    # D-G5d "impossible" case on POST — treat as DMS failure
                    return {
                        'statusCode': 502,
                        'headers': cors_headers,
                        'body': json.dumps({
                            'error': 'Service history unavailable',
                            'detail': 'Authorization header required for DMS-backed booking.',
                        })
                    }

                # Forward the booking to DMS
                _dms_post_opener = urllib.request.build_opener(_RefuseRedirects)
                _dms_post_url = dms_endpoint.rstrip('/') + '/api/dms/fleet/repair-orders'
                # D-G5e: use the resolved real VIN; substitution with vehicleId is forbidden
                _dms_post_body_obj = {
                    'vehicle_vin': _resolved_vin_post,
                    'dealer_id': dealer_id_post,
                    'description': description_post,
                }
                if recall_id_post:
                    _dms_post_body_obj['recall_id'] = recall_id_post
                if channel_pref_post:
                    _dms_post_body_obj['customer_channel_pref'] = channel_pref_post
                _dms_post_bytes = json.dumps(_dms_post_body_obj).encode('utf-8')
                _dms_post_req = urllib.request.Request(
                    _dms_post_url,
                    data=_dms_post_bytes,
                    method='POST',
                    headers={
                        'Authorization': auth_header_post,
                        'Content-Type': 'application/json',
                    },
                )
                try:
                    with _dms_post_opener.open(_dms_post_req, timeout=10) as _dms_post_resp:
                        _dms_post_payload = json.loads(_dms_post_resp.read().decode('utf-8'))
                except urllib.error.HTTPError as _he_post:
                    print(f'POST /api/v1/service-history: DMS returned {_he_post.code}')
                    return {
                        'statusCode': _he_post.code if _he_post.code in (400, 401, 403) else 502,
                        'headers': cors_headers,
                        'body': json.dumps({
                            'error': 'Service history booking failed',
                            'detail': f'DMS responded {_he_post.code}.',
                        })
                    }
                except Exception as _dms_post_e:
                    print(f'POST /api/v1/service-history: DMS call failed: {_dms_post_e}')
                    return {
                        'statusCode': 502,
                        'headers': cors_headers,
                        'body': json.dumps({
                            'error': 'Service history booking failed',
                            'detail': 'Could not reach DMS.',
                        })
                    }

                # ── D-G5h: DMS accepted (201) — NOW write the cache row ───────────
                # Order is the whole property. put_item runs only after the DMS 201.
                # A failed booking leaves no CMS row claiming service was scheduled.
                dms_ro_post = _dms_post_payload.get('repairOrder') or _dms_post_payload
                ro_id_new = dms_ro_post.get('roId') or dms_ro_post.get('ro_id', '')
                now_iso = datetime.utcnow().isoformat()
                service_record = {
                    'vehicleId': _resolved_vid_post or vehicle_id_post,
                    # F4.2: keep the caller's serviceDate (table sort key)
                    'serviceDate': service_date_post,
                    'serviceType': _body.get('serviceType', 'REPAIR'),
                    'dealerId': dealer_id_post,
                    'description': description_post,
                    # CMS writes caller's status vocabulary ('scheduled') per D-G5h;
                    # DMS records 'Draft'. On a live read DMS status wins per D-G5c.
                    'status': status_post,
                    'createdAt': now_iso,
                    'updatedAt': now_iso,
                    # Stamp cachedAt (F4.3: asOf prefers cachedAt) and roId for correlation
                    'cachedAt': now_iso,
                    'roId': ro_id_new,
                    # F4.2: carry all the fields the cache exists to supply
                    'notes': _body.get('notes', ''),
                    'cost': _body.get('cost', {}),
                    'estimatedCost': _body.get('estimatedCost'),
                    'estimatedDuration': _body.get('estimatedDuration'),
                    'category': _body.get('category', ''),
                    'provider': _body.get('provider', ''),
                    'serviceDetails': _body.get('serviceDetails', {}),
                    'mileage': _body.get('mileage'),
                    'technician': _body.get('technician'),
                    'warranty': _body.get('warranty', {}),
                }
                # vin from the resolved VIN (only when it differs from vehicleId, D-G5e)
                if _resolved_vin_post and _resolved_vin_post != (_resolved_vid_post or vehicle_id_post):
                    service_record['vin'] = _resolved_vin_post
                if recall_id_post:
                    service_record['alertId'] = recall_id_post

                service_history_table = dynamodb.Table(os.environ.get('SERVICE_HISTORY_TABLE_NAME'))
                service_history_table.put_item(Item=service_record)

                return {
                    'statusCode': 201,
                    'headers': cors_headers,
                    'body': json.dumps({'serviceRecord': service_record}, default=_sh_decimal_default)
                }
            except Exception as e:
                # F7.2: F6.3 correctly stopped echoing str(e) to the client and left the
                # operator holding a log line the caller cannot quote. A correlation id
                # closes that: the client gets an opaque handle, CloudWatch gets the
                # detail, and neither carries the exception text. Adopts the convention
                # DMS already uses (auth.py::server_error_response).
                #
                # getattr with a fallback because `context` is None in every test in
                # this suite — a bare context.aws_request_id would raise inside the
                # handler's own error path, turning a 500 into an unhandled exception.
                _corr = getattr(context, 'aws_request_id', '') or 'no-request-id'
                print(
                    f'POST /api/v1/service-history: unexpected error '
                    f'[correlationId={_corr}]: {type(e).__name__}: {e}'
                )
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'error': 'Failed to create service record',
                        'correlationId': _corr,
                    })
                }
        
        if path.startswith('/api/v1/service-history/') and method == 'GET':
            try:
                # Extract vehicleId and serviceDate from path
                path_parts = path.split('/')
                if len(path_parts) >= 5:
                    vehicle_id = path_parts[4]
                    service_date = path_parts[5] if len(path_parts) > 5 else None
                    
                    # Verify vehicle belongs to user's fleet
                    if not has_unscoped_access:
                        allowed = get_allowed_vehicle_ids()
                        if allowed is not None and vehicle_id not in allowed:
                            return {'statusCode': 403, 'headers': cors_headers, 'body': json.dumps({'error': 'Access denied'})}
                    
                    service_history_table = dynamodb.Table(os.environ.get('SERVICE_HISTORY_TABLE_NAME'))
                    
                    if service_date:
                        # Get specific service record
                        response = service_history_table.get_item(
                            Key={'vehicleId': vehicle_id, 'serviceDate': service_date}
                        )
                        if 'Item' not in response:
                            return {
                                'statusCode': 404,
                                'headers': cors_headers,
                                'body': json.dumps({'error': 'Service record not found'})
                            }
                        return {
                            'statusCode': 200,
                            'headers': cors_headers,
                            'body': json.dumps({'serviceRecord': response['Item']}, default=decimal_default)
                        }
                    else:
                        # Get all service records for vehicle
                        response = service_history_table.query(
                            KeyConditionExpression='vehicleId = :vehicleId',
                            ExpressionAttributeValues={':vehicleId': vehicle_id},
                            ScanIndexForward=False
                        )
                        return {
                            'statusCode': 200,
                            'headers': cors_headers,
                            'body': json.dumps({
                                'serviceRecords': response.get('Items', []),
                                'count': len(response.get('Items', []))
                            }, default=decimal_default)
                        }
            except Exception as e:
                return {
                    'statusCode': 500,
                    'headers': cors_headers,
                    'body': json.dumps({'error': f'Failed to fetch service record: {str(e)}'})
                }
        
        # Fleet Campaign Endpoints
        if path == '/api/v1/fleet-campaigns' and method == 'GET':
            try:
                stage = os.environ.get('DEPLOYMENT_STAGE', 'prod')
                camp_table = dynamodb.Table(f'cms-{stage}-campaigns')
                fleet_id = query_params.get('fleetId')
                if not fleet_id:
                    return {'statusCode': 400, 'headers': cors_headers, 'body': json.dumps({'error': 'fleetId required'})}

                # Campaigns can be scoped three ways:
                #   targetArn = 'fleet:<fleetId>'  - fleet-specific campaign copy
                #   targetArn = 'all'              - fleet-agnostic default (seed_decoder_and_campaign.py)
                #   targetArn = 'template'         - base template for cloning
                # The fleet dashboard should surface both fleet-scoped
                # records and the 'all' default; exclude templates.
                fleet_resp = camp_table.query(
                    IndexName='targetArn-index',
                    KeyConditionExpression='targetArn = :t',
                    ExpressionAttributeValues={':t': f'fleet:{fleet_id}'}
                )
                all_resp = camp_table.query(
                    IndexName='targetArn-index',
                    KeyConditionExpression='targetArn = :t',
                    ExpressionAttributeValues={':t': 'all'}
                )
                campaigns = fleet_resp.get('Items', []) + all_resp.get('Items', [])
                _dd = lambda o: float(o) if hasattr(o, 'as_integer_ratio') else str(o)
                return {'statusCode': 200, 'headers': cors_headers,
                    'body': json.dumps({'campaigns': campaigns, 'count': len(campaigns)}, default=_dd)}
            except Exception as e:
                return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

        if path == '/api/v1/fleet-campaigns/assign' and method == 'POST':
            try:
                stage = os.environ.get('DEPLOYMENT_STAGE', 'prod')
                camp_table = dynamodb.Table(f'cms-{stage}-campaigns')
                vehicles_table = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME', f'cms-{stage}-storage-vehicles'))
                body = json.loads(event.get('body', '{}'))
                fleet_id = body.get('fleetId')
                campaign_name = body.get('campaignName')
                if not fleet_id or not campaign_name:
                    return {'statusCode': 400, 'headers': cors_headers, 'body': json.dumps({'error': 'fleetId and campaignName required'})}

                # AUTHZ — this route had NO authorization check until 2026-09-05.
                # It writes a fleet-level campaign record for a caller-supplied
                # fleetId, then fans out one vehicle-level record per vehicle in
                # that fleet with status=RUNNING. fleetId is trivially
                # enumerable: the sibling GET at :7632 returns fleet lists.
                #
                # Scoped per-fleet, NOT admin-only. This diverges deliberately
                # from the sibling fleet-actions approve/reject fix (e7aebff0),
                # which chose is_admin because the action-queue schema could not
                # support scoping — recall/rebalancing rows carry no vehicleId
                # and no row carries fleetId. That constraint does not apply
                # here: fleetId arrives in the request body, so a fleet-operator
                # can be held to their own fleets.
                #
                # Two checks, and both are load-bearing:
                #   1. is_read_only — every group but platform-admin and
                #      fleet-operator is read-only (issue 2026-10-05-read-only-role-gap).
                #      Without this a viewer holding the target fleet in
                #      custom:fleetIds would pass check 2 and gain a write.
                #   2. fleet membership — fails closed for a groupless token and
                #      for an operator with no custom:fleetIds, because an empty
                #      user_fleet_ids makes `fleet_id not in []` true. That is
                #      the CMS P0 shape-2 defect (absent claim widening scope)
                #      not being reintroduced here.
                #
                # See issues/2026-09-04-fleet-campaigns-post-routes-missing-authz/
                # and test_fleet_campaigns_authz.py.
                if is_read_only:
                    return {'statusCode': 403, 'headers': cors_headers,
                            'body': json.dumps({'error': 'Assigning fleet campaigns requires a write-capable role'})}
                if not is_admin and fleet_id not in user_fleet_ids:
                    return {'statusCode': 403, 'headers': cors_headers,
                            'body': json.dumps({'error': 'Assigning a fleet campaign requires platform-admin or membership of the target fleet'})}

                # S12 (spec 2026-12-10-critical-events-stage-2): critical-event campaigns are attached only by the
                # compiler's role. Refuse the request name before the table read, and every matched template's
                # stored ID and name before any write.
                _critical_error = _critical_name_error(campaign_name)
                if _critical_error:
                    return {'statusCode': 400, 'headers': cors_headers, 'body': json.dumps({'error': _critical_error})}

                # Get template campaign
                template_resp = camp_table.query(
                    IndexName='targetArn-index',
                    KeyConditionExpression='targetArn = :t',
                    FilterExpression='campaignName = :n',
                    ExpressionAttributeValues={':t': 'template', ':n': campaign_name}
                )
                templates = template_resp.get('Items', [])
                if not templates:
                    return {'statusCode': 404, 'headers': cors_headers, 'body': json.dumps({'error': f'Template campaign {campaign_name} not found'})}
                _critical_error = _critical_name_error(
                    *[v for t in templates for v in (t.get('campaignId'), t.get('campaignName'))]
                )
                if _critical_error:
                    return {'statusCode': 400, 'headers': cors_headers, 'body': json.dumps({'error': _critical_error})}
                template = templates[0]

                # Spec 2026-12-23-campaign-schedule (review c1 S2, c2 S2): an expired template, or one whose times
                # the sync refuses, would write rows that never run.
                from _lib.campaign_coverage import schedule_state as _sched_state
                _tmpl_sched = _sched_state(template)
                if _tmpl_sched == 'EXPIRED':
                    return {'statusCode': 400, 'headers': cors_headers, 'body': json.dumps({
                        'error': (f'SCHEDULE_EXPIRY_PAST: campaign {campaign_name} has expired; '
                                  'set a later expiryTime on the template before assigning it'),
                    })}
                if _tmpl_sched == 'INVALID':
                    return {'statusCode': 400, 'headers': cors_headers, 'body': json.dumps({
                        'error': (f'SCHEDULE_TIME_INVALID: campaign {campaign_name} has a startTime or expiryTime '
                                  'that is not a number of seconds; fix it on the template before assigning it'),
                    })}

                # Legacy decoderManifestId guard (spec 2026-12-01 § D5 / W1; retire
                # spec D4: no baseline exemption). A pin supersedes the
                # legacy value; any non-blank legacy value without a pin is refused.
                _fleet_pin = (template.get('restrictToDecoderManifest') or '').strip()
                if not _fleet_pin:
                    _fleet_legacy_dmid = (template.get('decoderManifestId') or '').strip()
                    if _fleet_legacy_dmid:
                        return {
                            'statusCode': 400,
                            'headers': cors_headers,
                            'body': json.dumps({
                                'error': (
                                    f'LEGACY_MANIFEST_ID: {_fleet_legacy_dmid}; '
                                    'remove it, or set restrictToDecoderManifest'
                                )
                            }),
                        }

                # Refuse templates with maxSampleCount > 1: fleet-assign fans out
                # to every car without checking the sample lake or per-car memory.
                # Multi-sample campaigns must go through /api/v1/campaigns/assign
                # (data-processing) which runs both checks. Spec W1 fix F23.2.
                if _max_buffer_for_scheme(template) > 1:
                    return {
                        'statusCode': 400,
                        'headers': cors_headers,
                        'body': json.dumps({
                            'error': (
                                'campaigns with sample buffers above 1 are assigned through '
                                '/api/v1/campaigns/assign, which checks the sample lake and '
                                "each car's memory"
                            )
                        }),
                    }
                if _has_snf_partitions(template):
                    return {
                        'statusCode': 400,
                        'headers': cors_headers,
                        'body': json.dumps({
                            'error': (
                                'store-and-forward campaigns are assigned through '
                                '/api/v1/campaigns/assign, which checks each '
                                "car's stored-data cap"
                            )
                        }),
                    }

                # Create fleet-level campaign record
                fleet_campaign_id = f'{campaign_name}-fleet:{fleet_id}'
                now = datetime.now(timezone.utc).isoformat()
                template_owner = template.get('owner', 'oem')
                fleet_record = {
                    'campaignId': fleet_campaign_id,
                    'campaignName': campaign_name,
                    'targetArn': f'fleet:{fleet_id}',
                    'targetType': 'FLEET',
                    'fleetId': fleet_id,
                    'status': 'RUNNING',
                    'createdAt': now,
                    'owner': template_owner,
                    'collectionScheme': template.get('collectionScheme', {}),
                    'signalsToCollect': template.get('signalsToCollect', []),
                }
                if template.get('restrictToDecoderManifest'):
                    fleet_record['restrictToDecoderManifest'] = template['restrictToDecoderManifest']
                # Spec 2026-12-23-campaign-schedule D2: start/expiry on the fleet row and every car row below.
                _sched_fields = {k: template[k] for k in _CAMPAIGN_SCHEDULE_KEYS if template.get(k) is not None}
                fleet_record.update(_sched_fields)
                camp_table.put_item(Item=fleet_record)

                # Get all vehicles in fleet
                fleet_resp = vehicles_table.scan(
                    FilterExpression='fleetId = :f',
                    ExpressionAttributeValues={':f': fleet_id}
                )
                fleet_vehicles = fleet_resp.get('Items', [])

                # Fan out: create vehicle-level records with sourceFleetId
                created = 0
                for v in fleet_vehicles:
                    vin = v.get('vin', v.get('vehicleId', ''))
                    vid = v.get('vehicleId', '')
                    vehicle_campaign_id = f'{campaign_name}-vehicle:{vin}'
                    vehicle_record = {
                        'campaignId': vehicle_campaign_id,
                        'campaignName': campaign_name,
                        'targetArn': f'vehicle:{vin}',
                        'targetType': 'VEHICLE',
                        'sourceFleetId': fleet_id,
                        'sourceFleetCampaignId': fleet_campaign_id,
                        'status': 'RUNNING',
                        'createdAt': now,
                        'owner': template_owner,
                        'collectionScheme': template.get('collectionScheme', {}),
                        'signalsToCollect': template.get('signalsToCollect', []),
                    }
                    if template.get('restrictToDecoderManifest'):
                        vehicle_record['restrictToDecoderManifest'] = template['restrictToDecoderManifest']
                    vehicle_record.update(_sched_fields)
                    camp_table.put_item(Item=vehicle_record)
                    created += 1

                return {'statusCode': 200, 'headers': cors_headers,
                    'body': json.dumps({'success': True, 'fleetCampaignId': fleet_campaign_id, 'vehiclesAssigned': created})}
            except Exception as e:
                import traceback; traceback.print_exc()
                return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

        if path == '/api/v1/fleet-campaigns/status' and method == 'POST':
            try:
                stage = os.environ.get('DEPLOYMENT_STAGE', 'prod')
                camp_table = dynamodb.Table(f'cms-{stage}-campaigns')
                body = json.loads(event.get('body', '{}'))
                campaign_id = body.get('campaignId')
                new_status = body.get('status')  # RUNNING, SUSPENDED, STOPPED
                if not campaign_id or not new_status:
                    return {'statusCode': 400, 'headers': cors_headers, 'body': json.dumps({'error': 'campaignId and status required'})}

                # AUTHZ — this route had NO authorization check until 2026-09-05.
                # It sets an arbitrary status on any campaignId AND on every
                # child vehicle record beneath it (the query at :7758).
                #
                # The fleet is derived with the SAME expression the route already
                # uses below to find its children, so the authz decision and the
                # write scope agree by construction. Deriving it a second way
                # would create two conventions that can drift apart — the defect
                # class behind the DENY-policy-name and EventBridge-bus-name
                # findings in the sibling DMS repo.
                #
                # Fail-closed on an underivable fleet: a campaignId with no
                # '-fleet:' segment yields '', which denies for non-admins.
                # "Cannot determine the fleet" must not mean "permitted" — that
                # would let a bare campaign id bypass the check entirely.
                #
                # See issues/2026-09-04-fleet-campaigns-post-routes-missing-authz/
                # and test_fleet_campaigns_authz.py.
                if is_read_only:
                    return {'statusCode': 403, 'headers': cors_headers,
                            'body': json.dumps({'error': 'Changing fleet campaign status requires a write-capable role'})}
                _campaign_fleet = campaign_id.rsplit('-fleet:', 1)[1] if '-fleet:' in campaign_id else ''
                if not is_admin and (not _campaign_fleet or _campaign_fleet not in user_fleet_ids):
                    return {'statusCode': 403, 'headers': cors_headers,
                            'body': json.dumps({'error': 'Changing a fleet campaign status requires platform-admin or membership of the campaign\'s fleet'})}

                # Only the three states the fleet UI sets (Suspend / Resume) and the sync processor knows.
                if not isinstance(new_status, str) or new_status not in _FLEET_CAMPAIGN_STATUSES:
                    return {'statusCode': 400, 'headers': cors_headers,
                            'body': json.dumps({'error': f'status must be one of {", ".join(sorted(_FLEET_CAMPAIGN_STATUSES))}'})}

                # S12 (spec 2026-12-10-critical-events-stage-2, security review g6 T6.2/T6.3 W1): only the compiler's
                # role changes a cms-critical-* row, platform-admin included. Refuse the request ID before any read,
                # then the stored row's name and every child row's ID and name (below) before any write.
                _critical_error = _critical_name_error(campaign_id)
                if _critical_error:
                    return {'statusCode': 400, 'headers': cors_headers, 'body': json.dumps({'error': _critical_error})}

                # Refuse a RUNNING transition when the row's scheme has buffers > 1.
                # Fleet-assign is already refused at assignment time; this closes the
                # gap where a user suspends, the template is edited to add buffers,
                # then the fleet is resumed here without the lake-gate or per-car check.
                # The child rows this route transitions: every row with this fleet's sourceFleetId (all of the
                # fleet's campaigns, not only this one). Read before any write so the RUNNING check below covers
                # exactly the rows the route sets (review g8 cycle 3 W1).
                fleet_id_part = campaign_id.rsplit('-fleet:', 1)[1] if '-fleet:' in campaign_id else ''
                child_resp = camp_table.query(
                    IndexName='sourceFleetId-index',
                    KeyConditionExpression='sourceFleetId = :f',
                    ExpressionAttributeValues={':f': fleet_id_part}
                )
                child_items = child_resp.get('Items', [])
                # Read for every status: the S12 check needs the stored name, the RUNNING checks the scheme.
                _status_row = camp_table.get_item(
                    Key={'campaignId': campaign_id}
                ).get('Item', {})
                _critical_error = _critical_name_error(
                    _status_row.get('campaignId'), _status_row.get('campaignName'),
                    *[v for c in child_items for v in (c.get('campaignId'), c.get('campaignName'))]
                )
                if _critical_error:
                    return {'statusCode': 400, 'headers': cors_headers, 'body': json.dumps({'error': _critical_error})}

                if new_status == 'RUNNING':
                    if any(_max_buffer_for_scheme(r) > 1 for r in [_status_row, *child_items]):
                        return {
                            'statusCode': 400,
                            'headers': cors_headers,
                            'body': json.dumps({
                                'error': (
                                    'campaigns with sample buffers above 1 are assigned through '
                                    '/api/v1/campaigns/assign, which checks the sample lake and '
                                    "each car's memory"
                                )
                            }),
                        }
                    if any(_has_snf_partitions(r) for r in [_status_row, *child_items]):
                        return {
                            'statusCode': 400,
                            'headers': cors_headers,
                            'body': json.dumps({
                                'error': (
                                    'store-and-forward campaigns are assigned through '
                                    '/api/v1/campaigns/assign, which checks each '
                                    "car's stored-data cap"
                                )
                            }),
                        }

                # Update fleet-level record.
                # ConditionExpression prevents upsert: a status update on a
                # non-existent campaignId must 404, not silently create an
                # ownerless row that becomes undeletable once the fail-closed
                # guard ships (spec 2026-09-15-cms-cs-campaign-ownership, FG4.2).
                # No owner field is set because this call cannot create a row —
                # (attribute_exists condition rejects absent keys) — it only
                # updates an existing row's status field.
                from botocore.exceptions import ClientError as _StatusClientError
                try:
                    camp_table.update_item(
                        Key={'campaignId': campaign_id},
                        UpdateExpression='SET #s = :s',
                        ExpressionAttributeNames={'#s': 'status'},
                        ExpressionAttributeValues={':s': new_status},
                        ConditionExpression='attribute_exists(campaignId)',
                    )
                except _StatusClientError as _sce:
                    if _sce.response['Error']['Code'] == 'ConditionalCheckFailedException':
                        return {'statusCode': 404, 'headers': cors_headers,
                                'body': json.dumps({'error': f'Campaign not found: {campaign_id}'})}
                    raise

                # Update all child vehicle records (read above)
                updated = 0
                for child in child_items:
                    # No owner field needed — same ConditionExpression guard as fleet record
                    # prevents upsert; child rows come from a query and must exist.
                    camp_table.update_item(
                        Key={'campaignId': child['campaignId']},
                        UpdateExpression='SET #s = :s',
                        ExpressionAttributeNames={'#s': 'status'},
                        ExpressionAttributeValues={':s': new_status},
                        ConditionExpression='attribute_exists(campaignId)',
                    )
                    updated += 1

                return {'statusCode': 200, 'headers': cors_headers,
                    'body': json.dumps({'success': True, 'campaignId': campaign_id, 'status': new_status, 'vehiclesUpdated': updated})}
            except Exception as e:
                return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

        # (Retired 2026-09-06) The `/api/v1/documents` VFO KB reader route was
        # removed per spec `2026-09-05-cms-vfo-teardown` — the VFO knowledge-base
        # S3 bucket has been deleted; the fleet-view surface is now served by
        # `services/fleet_intelligence/` (Tier 1 deterministic renderer).

        # ── Charging shared helpers ───────────────────────────────────────
        # Shared helper to coerce Decimals recursively (used by charging routes
        # below).
        def _dec2num(obj):
            import decimal
            if isinstance(obj, decimal.Decimal):
                return float(obj) if obj % 1 else int(obj)
            if isinstance(obj, dict):
                return {k: _dec2num(v) for k, v in obj.items()}
            if isinstance(obj, list):
                return [_dec2num(i) for i in obj]
            return obj

        stage = os.environ.get('DEPLOYMENT_STAGE', 'prod')
        charging_table_name = f'cms-{stage}-storage-charging-sessions'

        # ── Charging endpoints ─────────────────────────────────────────────
        def _charging_fleet_rows(charge_table, vehicle_ids, newest=None, fleets=None):
            """A scoped caller's charging sessions (issues/2026-10-05-charging-routes-unscoped).

            Same shape as `_tco_rows`: one query per fleet the caller holds on the
            table's fleetId-sessionStartTime-index (newest first), keeping only rows whose
            vehicle is in the caller's fleets by the vehicle row's fleetId. A row stamped
            with a stale fleetId can't show another fleet's vehicle; a vehicle moved into
            the caller's fleet loses sessions stamped with its old fleet. `newest` stops
            each fleet after that many kept rows; None reads every page. A caller with
            no vehicles reads nothing.

            `fleets` overrides which fleets to iterate — used by the admin+?fleetId=
            path (issues/2026-10-09-charging-fleet-filter/), where `user_fleet_ids`
            is empty but the caller still wants one specific fleet's rows.
            """
            rows = []
            if not vehicle_ids:
                return rows
            iter_fleets = sorted(set(fleets if fleets is not None else user_fleet_ids))
            for fid in iter_fleets:
                kwargs = {'IndexName': 'fleetId-sessionStartTime-index',
                          'KeyConditionExpression': 'fleetId = :f',
                          'ExpressionAttributeValues': {':f': fid},
                          'ScanIndexForward': False}
                kept = 0
                while True:
                    resp = charge_table.query(**kwargs)
                    if not isinstance(resp, dict):
                        raise TypeError('charging query returned a non-DynamoDB response')
                    for item in resp.get('Items', []):
                        if item.get('vehicleId') in vehicle_ids:
                            rows.append(item)
                            kept += 1
                    if (newest is not None and kept >= newest) or 'LastEvaluatedKey' not in resp:
                        break
                    kwargs['ExclusiveStartKey'] = resp['LastEvaluatedKey']
            return rows

        if path == '/api/v1/charging/summary' and method == 'GET':
            try:
                charge_table = dynamodb.Table(charging_table_name)
                now = datetime.now(timezone.utc)
                today_start = now.replace(hour=0, minute=0, second=0, microsecond=0).isoformat()
                this_month = now.strftime('%Y-%m')
                # issues/2026-10-09-charging-fleet-filter/: the UI picker can narrow
                # the view beyond the caller's token scope. A caller cannot escape
                # their claim via this parameter — _check_fleet_access enforces the
                # claim for scoped callers; for unscoped callers, the fleet is
                # resolved via _fleet_vehicle_ids directly.
                fleet_param_ch = query_params.get('fleetId') if isinstance(query_params, dict) else None
                # 'all' is a UI sentinel meaning "no narrowing" — treat as omitted.
                if fleet_param_ch == 'all':
                    fleet_param_ch = None
                denied_ch = _check_fleet_access(fleet_param_ch) if fleet_param_ch else None
                if denied_ch:
                    return denied_ch
                if fleet_param_ch:
                    # Defense in depth (spec .kiro/specs/2026-10-27-fi-sweep-sm T1.2): scoped callers
                    # look up vehicle ids through _scoped_vehicle_ids, which intersects with
                    # user_fleet_ids. A future caller that drops _check_fleet_access would
                    # get an empty result rather than a silent leak. Admin (_scoped_vehicle_ids
                    # returns None) falls back to _fleet_vehicle_ids as before.
                    _sid_ch = _scoped_vehicle_ids([fleet_param_ch])
                    narrow_ids_ch = _sid_ch if _sid_ch is not None else _fleet_vehicle_ids([fleet_param_ch])
                    all_sessions = _charging_fleet_rows(charge_table, narrow_ids_ch, fleets=[fleet_param_ch])
                    scope_tag_ch = 'fleet'
                else:
                    _scoped_ids_ch = _scoped_vehicle_ids()
                    if _scoped_ids_ch is None:
                        # Every page (it read one; review cycle 1 S6).
                        all_sessions, _scan_ch = [], {}
                        while True:
                            resp = charge_table.scan(**_scan_ch)
                            all_sessions.extend(resp.get('Items', []))
                            if 'LastEvaluatedKey' not in resp:
                                break
                            _scan_ch['ExclusiveStartKey'] = resp['LastEvaluatedKey']
                        scope_tag_ch = 'all'
                    else:
                        all_sessions = _charging_fleet_rows(charge_table, _scoped_ids_ch)
                        scope_tag_ch = 'fleets'
                today_sessions = [s for s in all_sessions if s.get('sessionStartTime', '') >= today_start]
                month_sessions = [s for s in all_sessions if s.get('sessionStartTime', '').startswith(this_month)]
                kwh_today = sum(float(s.get('kwhDelivered', 0)) for s in today_sessions)
                cost_mtd = sum(float(s.get('sessionCost', 0)) for s in month_sessions)
                bev_vehicles = len(set(s['vehicleId'] for s in all_sessions))
                return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({
                    'sessionsToday': len(today_sessions),
                    'kwhToday': round(kwh_today, 1),
                    'costMTD': round(cost_mtd, 2),
                    'bevVehicles': bev_vehicles,
                    'totalSessionsMTD': len(month_sessions),
                    'scope': scope_tag_ch,
                })}
            except Exception as e:
                return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

        if path == '/api/v1/charging/sessions' and method == 'GET':
            try:
                charge_table = dynamodb.Table(charging_table_name)
                # Same scope narrowing as /charging/summary.
                fleet_param_cs = query_params.get('fleetId') if isinstance(query_params, dict) else None
                # 'all' is a UI sentinel meaning "no narrowing" — treat as omitted.
                if fleet_param_cs == 'all':
                    fleet_param_cs = None
                denied_cs = _check_fleet_access(fleet_param_cs) if fleet_param_cs else None
                if denied_cs:
                    return denied_cs
                if fleet_param_cs:
                    # Defense in depth: same as /charging/summary — scoped callers use
                    # _scoped_vehicle_ids so a dropped check degrades to empty, not a leak.
                    _sid_cs = _scoped_vehicle_ids([fleet_param_cs])
                    narrow_ids_cs = _sid_cs if _sid_cs is not None else _fleet_vehicle_ids([fleet_param_cs])
                    items = _charging_fleet_rows(charge_table, narrow_ids_cs, newest=100, fleets=[fleet_param_cs])
                    scope_tag_cs = 'fleet'
                else:
                    _scoped_ids_cs = _scoped_vehicle_ids()
                    if _scoped_ids_cs is None:
                        resp = charge_table.scan(Limit=100)
                        items = resp.get('Items', [])
                        scope_tag_cs = 'all'
                    else:
                        items = _charging_fleet_rows(charge_table, _scoped_ids_cs, newest=100)
                        scope_tag_cs = 'fleets'
                items.sort(key=lambda x: x.get('sessionStartTime', ''), reverse=True)
                return {'statusCode': 200, 'headers': cors_headers, 'body': json.dumps({
                    'sessions': _dec2num(items[:50]),
                    'count': len(items),
                    'scope': scope_tag_cs,
                })}
            except Exception as e:
                return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

        # ── Summary / count endpoints that dashboards use for pagination totals ──
        if path == '/api/v1/trips/count' and method == 'GET':
            # Served from the refresher's precomputed figures (dashboard_aggregates.py;
            # spec 2026-10-04-cms-adp-convergence-stage2 D12, task 2.1): the caller's
            # fleets, or `all` for an unscoped caller. Before, a scoped caller cost one
            # index query per vehicle and an unscoped one a full table scan. A figure
            # that cannot be served is a 503 with a reason, never a 0.
            if not has_unscoped_access and not user_fleet_ids:
                return {'statusCode': 200, 'headers': cors_headers,
                        'body': json.dumps({'total': 0, 'count': 0})}
            _scopes_tc = dashboard_aggregates.caller_scopes(has_unscoped_access, user_fleet_ids)
            try:
                _manifest_tc, _items_tc = dashboard_aggregates.read_scopes(
                    dynamodb.Table(os.environ.get('DASHBOARD_METRICS_CACHE_TABLE')),
                    _scopes_tc, time.time())
            except dashboard_aggregates.AggregateUnavailable as e:
                print(f"Trip count unavailable: {e}")
                return {'statusCode': 503, 'headers': cors_headers,
                        'body': json.dumps(dashboard_aggregates.unavailable_body(e))}
            total = int(dashboard_aggregates.combine(_items_tc)['totalTrips'])
            return {'statusCode': 200, 'headers': cors_headers,
                    'body': json.dumps({
                        'total': total, 'count': total,
                        'generationId': _manifest_tc['generationId'],
                        'computedAt': int(float(_manifest_tc['refreshedAt'])),
                    })}

        if path == '/api/v1/safety-events' and method == 'GET':
            # Fleet-wide safety events with bounded pages and cursor
            # (cms-adp-convergence-stage2 task 2.4; driver-specific path is earlier ~line 1839)
            try:
                stage = os.environ.get('DEPLOYMENT_STAGE', 'prod')
                safety_tbl = dynamodb.Table(os.environ.get('SAFETY_EVENTS_TABLE_NAME', f'cms-{stage}-storage-safety-events'))
                limit = min(int(query_params.get('limit', 50)), 200)
                vehicle_id = query_params.get('vehicleId')
                raw_cursor = query_params.get('last_key')
                # Fleet scope. This route had none: with no parameters it scanned
                # every fleet, and `?vehicleId=` skipped the guard on
                # /vehicles/{id}/safety-events. issues/2026-10-01-fleet-scope-second-pass
                if vehicle_id and not has_unscoped_access:
                    _vehicle_fse = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME')).get_item(
                        Key={'vehicleId': vehicle_id}).get('Item')
                    denied = _deny_vehicle_out_of_scope(_vehicle_fse)
                    if denied:
                        return denied
                _scoped_ids_fse = None if vehicle_id else _scoped_vehicle_ids()
                _caller_fleets_fse = None if (vehicle_id or has_unscoped_access) else list(user_fleet_ids)
                try:
                    items, has_more, next_cursor = safety_events_list.list_safety_events(
                        safety_tbl,
                        vehicle_id=vehicle_id,
                        scoped_ids=_scoped_ids_fse,
                        caller_fleets=_caller_fleets_fse,
                        limit=limit,
                        raw_cursor=raw_cursor,
                    )
                except ValueError as _ve:
                    return {'statusCode': 400, 'headers': cors_headers,
                            'body': json.dumps({'error': str(_ve)})}
                # Driver display names for the Safety alerts screen (it showed raw
                # IDs). Best effort; see driver_names.py.
                driver_names.attach_driver_names(
                    dynamodb, os.environ.get('DRIVERS_TABLE_NAME'), items)
                body = {'events': items, 'count': len(items), 'hasMore': has_more}
                if next_cursor is not None:
                    body['lastKey'] = next_cursor
                return {'statusCode': 200, 'headers': cors_headers,
                        'body': json.dumps(body, default=str)}
            except Exception as e:
                return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

        # PATCH /api/v1/maintenance-alerts/{alertId} — update an alert's
        # status.  Used by ScheduleServiceModal after it posts a service-
        # history row so the Service tab shows the alert as SCHEDULED rather
        # than OPEN.  Minimal: accepts `status` in the body, nothing else.
        if path.startswith('/api/v1/maintenance-alerts/') and method == 'PATCH':
            denied = _deny_viewer()
            if denied:
                return denied
            # ── Write-caller role check (Group 8 security review Cycle 2) ──────
            # Same gap Fix Group 19 closed on the two DTC write routes, and this one
            # directly undermines that fix: ScheduleServiceModal calls THIS route
            # immediately after `POST .../dtcs/{id}/schedule-service`, so a dispatcher
            # denied there could still flip the alert's status here and reach most of
            # the same end state. Gating the first route and not this one leaves the
            # pair half-closed.
            #
            # The other routes carrying this shape (drivers, service-history,
            # connected-services) are deliberately NOT changed here — they are a
            # separate surface, tracked as a PO follow-on in
            # .kiro/specs/2026-09-30-cms-vehicle-detail-ia/decisions.md
            # ("main_api read-only groups"). This one is in scope only because it is
            # the companion call to a route this spec just gated.
            _is_alert_write_caller = is_admin or ('fleet-operator' in user_groups)
            if not _is_alert_write_caller:
                return {'statusCode': 403, 'headers': cors_headers,
                        'body': json.dumps({
                            'error': 'Updating a maintenance alert requires fleet-operator or platform-admin.',
                        })}
            # The id arrives percent-encoded: browsers send the `|` of the
            # `vehicleId|<ts>|code|severity` ids (UDS path since 2026-10-06, catalog
            # rules since 2026-12-09) as `%7C`, and API Gateway passes event.path
            # undecoded, so the raw segment matched no alert and every Schedule
            # Service PATCH on such an alert answered 404.
            # issues/2026-12-09-alert-patch-pipe-id-not-decoded
            alert_id = urllib.parse.unquote(path.split('/')[-1])
            try:
                # Fleet scope: a scoped caller may update only an alert on a
                # vehicle in their fleets. A missing alert, an alert with no
                # vehicleId, and a missing vehicle all return 403.
                # issues/2026-10-01-fleet-scope-second-pass
                if not has_unscoped_access:
                    _alert_pa = dynamodb.Table(os.environ.get('MAINTENANCE_ALERTS_TABLE_NAME')).get_item(
                        Key={'alertId': alert_id}).get('Item')
                    _vid_pa = (_alert_pa or {}).get('vehicleId')
                    _vehicle_pa = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME')).get_item(
                        Key={'vehicleId': _vid_pa}).get('Item') if _vid_pa else None
                    denied = _deny_vehicle_out_of_scope(_vehicle_pa)
                    if denied:
                        return denied
                body = json.loads(event.get('body', '{}') or '{}')
                new_status = body.get('status')
                if not new_status:
                    return {'statusCode': 400, 'headers': cors_headers,
                            'body': json.dumps({'error': 'status is required'})}
                # Only the statuses the UI reads (Service tab filters, vehicle
                # header, Service dashboard); ScheduleServiceModal writes
                # SCHEDULED. Any other value would put an alert in no filter.
                # issues/2026-10-05-trips-driver-filter-and-alert-status
                if not isinstance(new_status, str) or new_status not in _MAINTENANCE_ALERT_PATCH_STATUSES:
                    return {'statusCode': 400, 'headers': cors_headers,
                            'body': json.dumps({
                                'error': 'status must be one of '
                                         + ', '.join(sorted(_MAINTENANCE_ALERT_PATCH_STATUSES)),
                            })}

                maint_tbl = dynamodb.Table(
                    os.environ.get('MAINTENANCE_ALERTS_TABLE_NAME')
                )
                try:
                    maint_tbl.update_item(
                        Key={'alertId': alert_id},
                        UpdateExpression='SET #s = :s, updatedAt = :u',
                        # Without this, an unscoped caller PATCHing an unknown id
                        # created a row holding only status and updatedAt.
                        # issues/2026-10-05-trips-driver-filter-and-alert-status
                        ConditionExpression='attribute_exists(alertId)',
                        ExpressionAttributeNames={'#s': 'status'},
                        ExpressionAttributeValues={
                            ':s': new_status,
                            ':u': datetime.now(timezone.utc).isoformat(),
                        },
                    )
                except Exception as _upd_err:
                    _code = (getattr(_upd_err, 'response', None) or {}).get('Error', {}).get('Code')
                    if _code == 'ConditionalCheckFailedException':
                        return {'statusCode': 404, 'headers': cors_headers,
                                'body': json.dumps({'error': f'Maintenance alert {alert_id} not found'})}
                    raise
                return {'statusCode': 200, 'headers': cors_headers,
                        'body': json.dumps({'alertId': alert_id, 'status': new_status})}
            except Exception as e:
                import traceback
                print(f"PATCH maintenance-alert failed: {e}\n{traceback.format_exc()}")
                return {'statusCode': 500, 'headers': cors_headers,
                        'body': json.dumps({'error': str(e)})}

        if path == '/api/v1/maintenance-alerts/stats' and method == 'GET':
            try:
                stage = os.environ.get('DEPLOYMENT_STAGE', 'prod')
                _maint_name_st = os.environ.get('MAINTENANCE_ALERTS_TABLE_NAME', f'cms-{stage}-storage-maintenance-alerts')
                maint_tbl = dynamodb.Table(_maint_name_st)
                # Fleet scope: count only the caller's vehicles' alerts.
                # issues/2026-10-01-fleet-scope-second-pass
                _scoped_ids_st = _scoped_vehicle_ids()
                # Fleet scale (issues/2026-10-05-maintenance-alerts-fleet-scale): sum the
                # caller's counters in the per-vehicle summary table instead of scanning
                # the whole alerts table. Unusable (no marker, read error, odd value) ->
                # the scan below. A scoped caller with no vehicles reads nothing.
                _summary_st = None
                if _scoped_ids_st is None or _scoped_ids_st:
                    try:
                        _summary_st = maintenance_alerts_read.load_summary(dynamodb.Table(
                            maintenance_alerts_read.summary_table_name(_maint_name_st)))
                        if _summary_st is None:
                            print("MAINT_ALERTS_SUMMARY_FALLBACK route=stats reason=no-marker")
                    except Exception as _summary_err_st:
                        print(f"MAINT_ALERTS_SUMMARY_FALLBACK route=stats reason=error "
                              f"type={type(_summary_err_st).__name__}")
                if _summary_st is not None or _scoped_ids_st == set():
                    by_severity, by_status = (
                        maintenance_alerts_read.summary_stats(_summary_st, _scoped_ids_st)
                        if _summary_st is not None else ({}, {}))
                    _total_st = sum(by_severity.values())
                else:
                    items = []
                    resp = maint_tbl.scan()
                    items.extend(resp.get('Items', []))
                    while 'LastEvaluatedKey' in resp:
                        resp = maint_tbl.scan(ExclusiveStartKey=resp['LastEvaluatedKey'])
                        items.extend(resp.get('Items', []))
                    if _scoped_ids_st is not None:
                        items = [m for m in items if m.get('vehicleId') in _scoped_ids_st]
                    by_severity = {}
                    by_status = {}
                    for m in items:
                        s = m.get('severity', 'UNKNOWN')
                        st = m.get('status', 'UNKNOWN')
                        by_severity[s] = by_severity.get(s, 0) + 1
                        by_status[st] = by_status.get(st, 0) + 1
                    _total_st = len(items)
                return {'statusCode': 200, 'headers': cors_headers,
                        'body': json.dumps({
                            'total': _total_st,
                            'bySeverity': by_severity,
                            'byStatus': by_status,
                            'open': by_status.get('OPEN', 0),
                            'critical': by_severity.get('CRITICAL', 0) + by_severity.get('HIGH', 0),
                        }, default=str)}
            except Exception as e:
                return {'statusCode': 500, 'headers': cors_headers, 'body': json.dumps({'error': str(e)})}

        # ── POST /api/dispatch ────────────────────────────────────────────────
        #
        # CMS-side dispatch proxy: forwards a fleet-operator's repair-order
        # creation request to the DMS repair-orders API.
        #
        # F-G2b (security W2) — this endpoint carries the authorization that
        # makes the Draft-inclusive active-status set safe. A fleet-operator
        # can create a Draft RO naming any VIN; Draft ∈ RO_ACTIVE_STATUSES
        # means every technician at the chosen dealer gains STATIONARY invoke
        # on that vehicle. To close the composition hole:
        #
        #   1. Caller role check: only fleet-operator or platform-admin may
        #      dispatch (dms-technician, fleet-viewer, fleet-guest rejected).
        #   2. VIN fleet check: vehicleId → fleetId lookup in the vehicles
        #      table → must be in the caller's fleet assignments. Fail closed
        #      on a missing or unresolvable vehicleId.
        #   3. No outbound DMS call is issued until BOTH checks pass.
        #
        # F14 — _RefuseRedirects is defined at module level and shared here;
        # it was hoisted out of the dealers branch specifically because more
        # token-bearing outbound calls were coming. Not reusing it re-opens
        # the redirect-to-http hole the class was written to close.
        #
        # JWT logging prohibition: auth_header is deliberately never passed
        # to any print() or logging call in this branch.
        if path == '/api/dispatch' and method == 'POST':
            # ── 1. Endpoint validation (same pattern as /api/v1/dealers) ──
            dms_endpoint_dispatch = os.environ.get('DMS_API_ENDPOINT', '').strip()
            if not dms_endpoint_dispatch:
                print('POST /api/dispatch: DMS_API_ENDPOINT is not set')
                return {
                    'statusCode': 503,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'error': 'Dispatch unavailable',
                        'detail': 'DMS_API_ENDPOINT is not configured on this stage.',
                    })
                }
            # One-shot https:// check: the caller's JWT is about to travel over
            # this URL, so the scheme is a security property, not a style preference.
            if not dms_endpoint_dispatch.startswith('https://'):
                print('POST /api/dispatch: DMS_API_ENDPOINT is not https')
                return {
                    'statusCode': 503,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'error': 'Dispatch unavailable',
                        'detail': 'DMS_API_ENDPOINT must be an https:// URL.',
                    })
                }

            # ── 2. Caller role check ───────────────────────────────────────
            # Only fleet-operator or platform-admin may dispatch.
            # dms-technician is explicitly excluded: they receive, not dispatch
            # (T2.7 constraint). fleet-viewer/fleet-guest are read-only and
            # structurally cannot dispatch.
            _is_dispatch_caller = is_admin or ('fleet-operator' in user_groups)
            if not _is_dispatch_caller:
                return {
                    'statusCode': 403,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'error': 'Dispatch requires fleet-operator or platform-admin.',
                    })
                }

            # ── 3. JWT extraction (case-insensitive, same as dealers proxy) ─
            _dispatch_headers = event.get('headers') or {}
            auth_header_dispatch = ''
            for _k, _v in _dispatch_headers.items():
                if _k and _k.lower() == 'authorization':
                    auth_header_dispatch = _v or ''
                    break
            if not auth_header_dispatch:
                return {
                    'statusCode': 401,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'error': 'Missing Authorization header',
                        'detail': 'Dispatch requires the caller to be authenticated.',
                    })
                }

            # ── 4. VIN fleet check (_authorize_per_vin, F-G2b) ────────────
            # Resolve vehicleId → fleetId, then check against user_fleet_ids.
            # Fail closed: admin bypasses; non-admin with no or wrong fleet → 403.
            # The DMS call is NOT issued until this check passes.
            _dispatch_body: dict = {}
            try:
                _dispatch_body = json.loads(event.get('body') or '{}')
            except (json.JSONDecodeError, TypeError):
                return {
                    'statusCode': 400,
                    'headers': cors_headers,
                    'body': json.dumps({'error': 'Request body must be valid JSON.'}),
                }

            _dispatch_vehicle_id = _dispatch_body.get('vehicleId', '') if isinstance(_dispatch_body, dict) else ''
            if not _dispatch_vehicle_id:
                return {
                    'statusCode': 400,
                    'headers': cors_headers,
                    'body': json.dumps({'error': 'vehicleId is required in the dispatch body.'}),
                }

            # ── 4a. Vehicle lookup (all callers) ──────────────────────────
            # Always resolve the vehicle record so that (a) non-admin callers can
            # be checked against their fleet, and (b) ALL callers have their
            # outbound body's vehicle_vin replaced with the CMS-canonical value
            # (F-G6b: defence-in-depth against a caller supplying a mismatched VIN).
            _vehicles_tbl = dynamodb.Table(os.environ.get('VEHICLES_TABLE_NAME', ''))
            _vehicle_resp = _vehicles_tbl.get_item(Key={'vehicleId': _dispatch_vehicle_id})
            _vehicle_item = _vehicle_resp.get('Item')
            if not _vehicle_item:
                # Unknown vehicleId: fail closed with 404 (does not reveal whether
                # the vehicle exists in a different fleet).
                return {
                    'statusCode': 404,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'error': 'Vehicle not found.',
                    })
                }

            if not is_admin:
                # Non-admin callers must own the vehicle's fleet.
                _vehicle_fleet_id = _vehicle_item.get('fleetId', '')
                # _check_fleet_access is defined as a closure above this block
                # (index.py ~1505) and uses user_fleet_ids from the outer scope.
                _fleet_denied = _check_fleet_access(_vehicle_fleet_id)
                if _fleet_denied is not None:
                    # Return 403 without leaking internal fleet IDs or VINs.
                    return {
                        'statusCode': 403,
                        'headers': cors_headers,
                        'body': json.dumps({
                            'error': 'Access denied: vehicle is not in your fleet.',
                        })
                    }

            # ── 4b. VIN re-derivation (F-G6b) ─────────────────────────────
            # Overwrite the client-supplied vehicle_vin with the CMS-canonical
            # value from the vehicle record.  A caller who sends vehicleId=X but
            # vehicle_vin=Y (where Y != X.vin) would otherwise cause DMS to create
            # a Draft RO for an attacker-chosen VIN.  We overwrite silently rather
            # than rejecting on mismatch to avoid an enumeration channel.
            # If the vehicle row is missing its vin attribute the data-model is
            # inconsistent server-side; fail closed 502 rather than forwarding a
            # body with a caller-controlled VIN.
            _canonical_vin = _vehicle_item.get('vin')
            if not _canonical_vin:
                return {
                    'statusCode': 502,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'error': 'vehicle metadata incomplete',
                    })
                }
            # ── 4c. Field allowlist (prompt 390, p389 security suggestion) ──
            # Forward only the fields the dispatch modal sends and DMS's fleet booking route reads:
            # dealer_id, description, evidence, plus the canonical vehicle_vin above. The route also
            # reads lines (with pay_type), labor_op, recall_id, avx_action_id and customer_channel_pref;
            # CMS sends none of them, so a caller can't set them through this proxy either (a pay type
            # or an AVX finding link on a fleet RO is not the fleet operator's to pick here).
            # vehicleId stays CMS-side: it is how the vehicle was looked up.
            _dispatch_body = {
                **{_f: _dispatch_body[_f] for _f in _DISPATCH_FORWARDED_FIELDS if _f in _dispatch_body},
                'vehicle_vin': _canonical_vin,
            }
            # Types before the DMS call (security review p390 S2): a non-object `evidence` used to reach DMS and then
            # break the session stamp after DMS's 201, so the operator saw a 502 for an RO that existed and a retry
            # booked a second one.
            if (not isinstance(_dispatch_body.get('dealer_id', ''), str)
                    or not isinstance(_dispatch_body.get('description', ''), str)
                    or not isinstance(_dispatch_body.get('evidence', {}), dict)):
                return {
                    'statusCode': 400,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'error': 'dealer_id and description must be strings and evidence an object.',
                    }),
                }

            # ── 5. Outbound DMS call (reusing _RefuseRedirects, F14) ───────
            # _RefuseRedirects is defined at module level and must be reused
            # here — see the class docstring for the security rationale.
            _dispatch_opener = urllib.request.build_opener(_RefuseRedirects)
            # MUST be '/api/dms/fleet/repair-orders', NOT '/api/dms/repair-orders'.
            #
            # The fleet surface (dms_api_stack.py:1247 -> repair_orders.
            # create_fleet_repair_order) is the CMS-originated booking route: it is the
            # only handler that writes initiated_by='cms_booking' and the `evidence` map
            # v1.5 T2.7 depends on, and its group check admits `fleet-operator`
            # (platform-admin bypasses).
            #
            # '/api/dms/repair-orders' exists ONLY as a path prefix for
            # '/{roId}/notes' (dms_api_stack.py:1228-1232) and has NO POST method, so
            # posting there returns API Gateway's 403 'Missing Authentication Token'
            # for an unmatched route — which the handler below used to pass through as
            # an auth failure, disguising a routing bug as a permissions problem.
            # Dispatch was broken for every caller from its introduction until
            # 2026-09-24. See issues/2026-09-24-cms-dispatch-posts-to-unrouted-dms-path/.
            #
            # Every other CMS->DMS call in this file already used the fleet surface
            # (:8403, :8743, :9196) — this one line was a lone divergence, with the
            # correct value present three times elsewhere in the same module.
            #
            # Pinned by tests/test_dispatch_outbound_route.py — do not edit this literal
            # without reading that test.
            _dms_dispatch_url = dms_endpoint_dispatch.rstrip('/') + '/api/dms/fleet/repair-orders'
            try:
                _dms_req = urllib.request.Request(
                    _dms_dispatch_url,
                    data=json.dumps(_dispatch_body).encode('utf-8'),
                    method='POST',
                    headers={
                        'Authorization': auth_header_dispatch,
                        'Content-Type': 'application/json',
                    },
                )
                with _dispatch_opener.open(_dms_req, timeout=8) as _dms_resp:
                    _dms_payload = json.loads(_dms_resp.read().decode('utf-8'))

                # ── Stamp dispatched_ro_id + dispatched_at onto the session ──
                #
                # Spec 2026-09-24-cms-diagnostics-tab-ia-redesign § Constraint
                # amendment required by Q6. This is the ONE additive write the
                # amended constraint allows. The RO exists at this point; losing
                # the link is recoverable (the RO is in DMS), while telling the
                # operator their dispatch FAILED would be wrong — the DMS 201
                # has already been issued. Stamp failure MUST NOT fail the
                # dispatch.
                _stamped_ro_id = _dms_payload.get('ro_id', '')
                _session_id_to_stamp = (
                    _dispatch_body.get('evidence') or {}
                ).get('sessionId', '')
                if _stamped_ro_id and _session_id_to_stamp:
                    try:
                        _stamp_at = datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')
                        _commands_tbl = dynamodb.Table(
                            os.environ.get(
                                'COMMANDS_TABLE',
                                f'cms-{os.environ.get("DEPLOYMENT_STAGE", "prod")}-storage-commands',
                            )
                        )
                        _stamp_resp = _commands_tbl.query(
                            IndexName='vehicleId-index',
                            KeyConditionExpression='vehicleId = :v',
                            ExpressionAttributeValues={':v': _dispatch_vehicle_id},
                        )
                        for _cmd_row in _stamp_resp.get('Items', []):
                            if _cmd_row.get('session_id') != _session_id_to_stamp:
                                continue
                            _cmd_id = _cmd_row.get('commandId', '')
                            if not _cmd_id:
                                continue
                            _commands_tbl.update_item(
                                Key={'commandId': _cmd_id},
                                UpdateExpression=(
                                    'SET dispatched_ro_id = :ro_id, '
                                    'dispatched_at = :at_ts'
                                ),
                                ExpressionAttributeValues={
                                    ':ro_id': _stamped_ro_id,
                                    ':at_ts': _stamp_at,
                                },
                            )
                    except Exception as _stamp_exc:
                        print(
                            'POST /api/dispatch: stamp_session_failed — '
                            f'session={_session_id_to_stamp!r} ro_id={_stamped_ro_id!r} '
                            f'error={_stamp_exc!r}'
                        )

                return {
                    'statusCode': 201,
                    'headers': cors_headers,
                    'body': json.dumps(_dms_payload),
                }
            except urllib.error.HTTPError as _he:
                # Pass the status through for 401/403 (auth context); flatten
                # others to 502 (DMS unavailable). DMS body deliberately NOT
                # forwarded — it is another service's error shape and could
                # carry detail CMS has not reviewed.
                #
                # EXCEPTION — API Gateway overloads 403. It returns
                # 403 {"message":"Missing Authentication Token"} for a path/method it
                # does not have, which is indistinguishable from a genuine DMS
                # authorization refusal if the status alone is passed through. That
                # ambiguity cost two investigations: an operator and an architect both
                # read the resulting "DMS responded 403." as a Cognito groups problem
                # while the actual defect was CMS posting to an unrouted path
                # (issues/2026-09-24-cms-dispatch-posts-to-unrouted-dms-path/).
                #
                # So: inspect the body for that marker and report a routing failure
                # instead. The body is READ but still never FORWARDED — the security
                # rationale above is unchanged; CMS emits its own message.
                _he_marker = ''
                try:
                    _he_marker = _he.read(512).decode('utf-8', 'replace')
                except Exception:
                    pass
                if _he.code == 403 and 'Missing Authentication Token' in _he_marker:
                    print(
                        'POST /api/dispatch: DMS answered 403 Missing Authentication '
                        f'Token — {_dms_dispatch_url} is not a routed DMS method. '
                        'This is a routing defect, NOT an authorization failure.'
                    )
                    return {
                        'statusCode': 502,
                        'headers': cors_headers,
                        'body': json.dumps({
                            'error': 'Dispatch failed',
                            'detail': (
                                'The DMS dispatch endpoint is not routed on this '
                                'stage. This is a configuration defect, not a '
                                'permissions problem — retrying or changing your '
                                'access will not help.'
                            ),
                        })
                    }
                print(f'POST /api/dispatch: DMS returned {_he.code}')
                return {
                    'statusCode': _he.code if _he.code in (401, 403) else 502,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'error': 'Dispatch failed',
                        'detail': f'DMS responded {_he.code}.',
                    })
                }
            except Exception as _e:
                print(f'POST /api/dispatch: DMS call failed: {_e}')
                return {
                    'statusCode': 504,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'error': 'Dispatch failed',
                        'detail': 'Could not reach the DMS dispatch endpoint.',
                    })
                }

        # ── Device Farm Appium proxy ───────────────────────────────────────────
        # POST /api/v1/device-farm/appium
        #   Body: { "sessionArn": "<Device Farm session ARN>", "path": "/session/...",
        #           "method": "POST", "body": {...} }
        #   Proxies one WebDriver command server-side. The browser names the
        #   session; the Lambda checks it belongs to the configured project and
        #   looks the WebDriver endpoint up itself (cached per session). The
        #   endpoint URL carries credentials signed as this Lambda's role, so it
        #   never goes to the browser, and the proxy can only reach this
        #   project's sessions — never a caller-supplied URL.
        if path == '/api/v1/device-farm/appium' and method == 'POST':
            if not is_admin:
                return {'statusCode': 403, 'headers': cors_headers,
                        'body': json.dumps({'error': 'platform-admin required'})}
            if not os.environ.get('DEVICE_FARM_ENABLED', '').lower() in ('1', 'true', 'yes'):
                return {'statusCode': 503, 'headers': cors_headers,
                        'body': json.dumps({'error': 'Device Farm not enabled'})}
            try:
                req_body = json.loads(event.get('body') or '{}')
                if not isinstance(req_body, dict):
                    raise ValueError('body must be a JSON object')
                wd_arn = device_farm_endpoints.validate_session_arn(
                    req_body.get('sessionArn'), os.environ.get('DEVICE_FARM_PROJECT_ARN', ''))
                wd_path, wd_method = device_farm_endpoints.validate_wd_request(
                    req_body.get('path'), req_body.get('method', 'GET'))
            except ValueError as _ve:
                return {'statusCode': 400, 'headers': cors_headers,
                        'body': json.dumps({'error': str(_ve)})}
            try:
                wd_endpoint = device_farm_endpoints.resolve_remote_driver_endpoint(
                    lambda: device_farm_endpoints.register(boto3.client('devicefarm', region_name='us-west-2')),
                    wd_arn)
            except device_farm_endpoints.EndpointUnavailable as _eu:
                return {'statusCode': 409, 'headers': cors_headers,
                        'body': json.dumps({'error': str(_eu)})}
            wd_body = req_body.get('body')
            try:
                import urllib.request as _ur
                data = json.dumps(wd_body).encode() if wd_body is not None else None
                headers = {'Content-Type': 'application/json'} if data else {}
                req = _ur.Request(wd_endpoint.rstrip('/') + wd_path, data=data,
                                  method=wd_method, headers=headers)
                try:
                    resp = _ur.urlopen(req, timeout=25)
                    resp_body = resp.read().decode()
                    return {'statusCode': 200, 'headers': cors_headers, 'body': resp_body}
                except _ur.HTTPError as _he:
                    resp_body = _he.read().decode()
                    # WebDriver answers 500 for its own errors (`session not created`,
                    # `unknown error`); the viewer shows that body. An upstream 5xx is a
                    # bad gateway for this proxy, so it goes out as 502 with the body
                    # forwarded; a 500 would be rebuilt by server_errors and the
                    # WebDriver reason lost (issue 2026-12-09-main-api-error-text-leak,
                    # review cycle 1). 4xx is forwarded as is.
                    _wd_status = 502 if _he.code >= 500 else _he.code
                    return {'statusCode': _wd_status, 'headers': cors_headers, 'body': resp_body}
            except Exception as _ae:
                # Type only: urllib messages can include the request URL, which
                # carries credentials.
                print(f'[DeviceFarm] appium proxy {wd_method} failed: {type(_ae).__name__}')
                return {'statusCode': 502, 'headers': cors_headers,
                        'body': json.dumps({'error': f'WebDriver call failed ({type(_ae).__name__})'})}
        # ── End Device Farm Appium proxy ───────────────────────────────────────

        # POST /api/v1/device-farm/autologin
        #   Body: { "sessionArn": "<Device Farm session ARN>", "wdSessionId": "<Appium session id>" }
        #   Returns: { "result": "signed_in" | "not_on_sign_in" | "failed" | "timeout",
        #              "detail": "...", "email": "<demo driver>" }
        #   Signs the iOS app in as the demo driver, inside the Lambda. The caller
        #   is a platform-admin already signed in to CMS; the demo password goes
        #   from Secrets Manager to the device and never reaches the browser.
        #   The WebDriver endpoint is looked up from Device Farm by session ARN,
        #   never taken from the request.
        if path == '/api/v1/device-farm/autologin' and method == 'POST':
            if not is_admin:
                return {'statusCode': 403, 'headers': cors_headers,
                        'body': json.dumps({'error': 'platform-admin required'})}
            if not os.environ.get('DEVICE_FARM_ENABLED', '').lower() in ('1', 'true', 'yes'):
                return {'statusCode': 503, 'headers': cors_headers,
                        'body': json.dumps({'error': 'Device Farm not enabled'})}
            try:
                _al_body = json.loads(event.get('body') or '{}')
                _al_arn, _al_sid = device_farm_autologin.validate_request(
                    _al_body, os.environ.get('DEVICE_FARM_PROJECT_ARN', ''))
            except ValueError as _ve:
                return {'statusCode': 400, 'headers': cors_headers,
                        'body': json.dumps({'error': str(_ve)})}
            try:
                _al_endpoint = device_farm_endpoints.resolve_remote_driver_endpoint(
                    lambda: device_farm_endpoints.register(boto3.client('devicefarm', region_name='us-west-2')),
                    _al_arn)
            except device_farm_endpoints.EndpointUnavailable as _eu:
                return {'statusCode': 409, 'headers': cors_headers,
                        'body': json.dumps({'error': str(_eu)})}
            try:
                _al_password = boto3.client(
                    'secretsmanager', region_name=os.environ.get('AWS_REGION', 'us-west-2'),
                ).get_secret_value(
                    SecretId=f"cms-{os.environ.get('DEPLOYMENT_STAGE', 'staging')}-demo-user-password",
                )['SecretString']
            except Exception as _se:
                print(f'[DeviceFarm] autologin: could not read the demo password: {type(_se).__name__}')
                return {'statusCode': 503, 'headers': cors_headers,
                        'body': json.dumps({'error': 'demo password unavailable'})}
            _al_result = device_farm_autologin.sign_in(
                device_farm_autologin.make_webdriver(_al_endpoint), _al_sid,
                device_farm_autologin.DEMO_DRIVER_EMAIL, _al_password)
            print(f"[DeviceFarm] autologin {_al_result['result']} for {_al_arn}")
            return {'statusCode': 200, 'headers': cors_headers,
                    'body': json.dumps({**_al_result, 'email': device_farm_autologin.DEMO_DRIVER_EMAIL})}
        # ── End Device Farm autologin ──────────────────────────────────────────


        # POST /api/v1/device-farm/session
        #   Body (optional): { "vehicleId": "MRDN0000000000001" }
        #   Returns: { "sessionArn": "...", "status": "PENDING" }
        # GET  ?arn=...  → { "status", "driverReady", "installed", "deviceMinutes" }
        # DELETE ?arn=...
        #
        # Gated on DEVICE_FARM_ENABLED env var (default off) so the route is a
        # dead no-op in every deploy that hasn't explicitly opted in. Platform-admin
        # only. The session's WebDriver URL holds credentials signed as this
        # Lambda's role, so no route returns it: `driverReady` says it exists,
        # and /appium and /autologin look it up server-side.
        #
        # Device Farm is us-west-2 only. The boto3 client is created with an
        # explicit region rather than inheriting the Lambda's region so this works
        # even when the stack is deployed in a different region (e.g. ap-northeast-1).
        #
        # The route starts a Remote Access session and returns at once; the
        # frontend polls GET /api/v1/device-farm/session?arn=... until RUNNING
        # and driverReady, and the first RUNNING poll installs the IPA.
        if path == '/api/v1/device-farm/session' and method in ('POST', 'GET', 'DELETE'):
            if not is_admin:
                return {
                    'statusCode': 403,
                    'headers': cors_headers,
                    'body': json.dumps({'error': 'platform-admin required'}),
                }
            if not os.environ.get('DEVICE_FARM_ENABLED', '').lower() in ('1', 'true', 'yes'):
                return {
                    'statusCode': 503,
                    'headers': cors_headers,
                    'body': json.dumps({'error': 'Device Farm not enabled on this stage'}),
                }

            project_arn = os.environ.get('DEVICE_FARM_PROJECT_ARN', '')
            device_arn = os.environ.get('DEVICE_FARM_DEVICE_ARN', '')
            ipa_bucket = os.environ.get('DEVICE_FARM_IPA_S3_BUCKET', '')
            ipa_key = os.environ.get('DEVICE_FARM_IPA_S3_KEY', 'ios/MeridianMotorsCompanion.ipa')
            if not project_arn or not device_arn:
                return {
                    'statusCode': 503,
                    'headers': cors_headers,
                    'body': json.dumps({'error': 'Device Farm ARNs not configured'}),
                }

            # Device Farm is us-west-2 only regardless of stack region.
            # register() puts back the `endpoints` field the runtime SDK drops;
            # without it remoteDriverEndpoint is always empty.
            df = device_farm_endpoints.register(boto3.client('devicefarm', region_name='us-west-2'))

            if method == 'DELETE':
                # Stop a running session.
                session_arn = (event.get('queryStringParameters') or {}).get('arn', '')
                try:
                    device_farm_endpoints.validate_session_arn(session_arn, project_arn)
                except ValueError as _ve:
                    return {'statusCode': 400, 'headers': cors_headers,
                            'body': json.dumps({'error': str(_ve)})}
                device_farm_endpoints.forget_endpoint(session_arn)
                try:
                    df.stop_remote_access_session(arn=session_arn)
                except Exception as _e:
                    print(f'[DeviceFarm] stop failed: {_e}')
                return {'statusCode': 204, 'headers': cors_headers, 'body': ''}

            if method == 'GET':
                # Poll an existing session for its status and whether its WebDriver
                # endpoint exists yet. When status first becomes RUNNING, trigger
                # the install here (the session must be RUNNING for this to work).
                session_arn = (event.get('queryStringParameters') or {}).get('arn', '')
                try:
                    device_farm_endpoints.validate_session_arn(session_arn, project_arn)
                except ValueError as _ve:
                    return {'statusCode': 400, 'headers': cors_headers,
                            'body': json.dumps({'error': str(_ve)})}
                sess = df.get_remote_access_session(arn=session_arn)['remoteAccessSession']
                status = sess.get('status', '')
                # remoteDriverEndpoint is in 'endpoints' (plural), not 'endpoint' (singular).
                # 'endpoint' is the interactiveEndpoint (wss://) used by the AWS console only.
                endpoints = sess.get('endpoints', {}) or {}

                # Trigger IPA install once on first RUNNING poll — guard with a query param
                # so we only install once, not on every subsequent poll tick.
                # Uses a pre-uploaded IPA ARN (DEVICE_FARM_IPA_UPLOAD_ARN) so install
                # is a single fast API call rather than a 90-second upload+process loop
                # that would exceed the Lambda's 60s timeout.
                already_installed = (event.get('queryStringParameters') or {}).get('installed') == '1'
                upload_arn = os.environ.get('DEVICE_FARM_IPA_UPLOAD_ARN', '')
                if status == 'RUNNING' and upload_arn and not already_installed:
                    try:
                        df.install_to_remote_access_session(
                            remoteAccessSessionArn=session_arn,
                            appArn=upload_arn,
                        )
                        print(f'[DeviceFarm] IPA installed for {session_arn}')
                    except Exception as _ie:
                        print(f'[DeviceFarm] IPA install failed: {_ie}')

                return {
                    'statusCode': 200,
                    'headers': cors_headers,
                    'body': json.dumps({
                        'status': status,
                        'driverReady': status == 'RUNNING' and bool(endpoints.get('remoteDriverEndpoint')),
                        'installed': status == 'RUNNING',
                        'deviceMinutes': sess.get('deviceMinutes', {}),
                    }),
                }

            # POST — create a new session.
            try:
                body_str = event.get('body') or '{}'
                body_json = json.loads(body_str) if body_str else {}
            except Exception:
                body_json = {}
            vehicle_id = body_json.get('vehicleId', '')

            # Start the session — IPA install happens in the GET poll once RUNNING.
            sess = df.create_remote_access_session(
                projectArn=project_arn,
                deviceArn=device_arn,
                name=f'cms-viewer-{vehicle_id or "unknown"}',
                skipAppResign=False,
                remoteRecordEnabled=False,
            )['remoteAccessSession']
            session_arn = sess['arn']
            print(f'[DeviceFarm] created session {session_arn} for vehicle={vehicle_id}')

            # Return immediately — the frontend polls GET ?arn=... for RUNNING status.
            # No credentials here: the app is signed in server-side by
            # POST /api/v1/device-farm/autologin, so the demo password never
            # reaches the browser, and the WebDriver URL stays in the Lambda.
            return {
                'statusCode': 202,
                'headers': cors_headers,
                'body': json.dumps({
                    'sessionArn': session_arn,
                    'status': sess.get('status', 'PENDING'),
                    'message': 'Session starting — poll GET /api/v1/device-farm/session?arn=... for RUNNING status',
                }),
            }
        # ── End Device Farm ────────────────────────────────────────────────────

        # ── Connected Services subscription feed (spec
        # 2026-09-10-cms-connected-services-consumer, T2.3) ──────────────────
        #
        # Three routes proxying CMS's OWN subscriber account against the
        # producer's subscription plane. Placed at the end of the chain, before
        # the 404, because that is the one region of this 9000-line function no
        # other active spec is editing — six slugs are on currentspec.md.
        #
        # WHAT THIS BLOCK OWNS, AND THE PROXY DELIBERATELY DOES NOT: the entire
        # authorization decision. `connected_services_proxy`'s three public
        # functions do not filter by fleet scope and say so in their docstrings.
        # This is the DMS-proxy structure (index.py's service-history route
        # applies CMS's check on CMS's side of the call, not by asking the
        # upstream to scope for it), and it is what makes the boundary auditable:
        # the producer enforces that CMS's subscriber account sees only its own
        # subscription's VINs; CMS enforces that a given operator sees only their
        # own fleet's. Neither check is the other's.
        #
        # NOT A CACHE READ. Spec D3 describes cache-then-check against
        # `cms-{stage}-storage-cs-feed-cache-*`. That table is deployed and the
        # proxy has no code that reads or writes it, so this block filters the
        # LIVE producer response. D3's authorization property is fully satisfied
        # either way — the check is CMS-side and independent — but its freshness
        # and TTL property is not implemented, and claiming otherwise here would
        # be the more expensive mistake. Tracked as its own task; the missing
        # BatchWriteItem grant is asserted ABSENT in
        # stacks/tests/test_ui_stack_connected_services_consumer.py so the cache
        # cannot land half-wired.
        if path == _CS_FEED_ROUTE or path.startswith(_CS_FEED_ROUTE + '/'):
            _cs_suffix = path[len(_CS_FEED_ROUTE):].strip('/')

            # Config first, and as its own failure class. A stage with no
            # producer deployed has CS_PRODUCER_API_ENDPOINT set to '' by design
            # (ui_stack gates the CFN import on DEPLOY_SUBSCRIPTIONS), so this is
            # a SUPPORTED state, not an exceptional one. KeyError comes from
            # from_env for an unset var; ValueError from __post_init__ for an
            # empty or non-https one. Catching only KeyError would turn the most
            # likely real configuration into a 500 that reads as an app bug.
            try:
                _cs_config = connected_services_proxy.ProxyConfig.from_env()
            except (KeyError, ValueError) as _cs_cfg_err:
                print(
                    f'connected-services: configuration unusable: '
                    f'{type(_cs_cfg_err).__name__}'
                )
                return connected_services_proxy.ProxyResult(
                    status_code=502,
                    body={
                        'error': connected_services_proxy.ERROR_CONFIG_MISSING,
                        'detail': 'Connected Services is not configured on this '
                                  'stage.',
                    },
                ).to_lambda_response(cors_headers)

            _cs_tokens = _cs_token_provider()
            if _cs_tokens is None:
                return connected_services_proxy.ProxyResult(
                    status_code=502,
                    body={
                        'error': connected_services_proxy.ERROR_CONFIG_MISSING,
                        'detail': "CMS's Connected Services subscriber "
                                  'credential is unavailable.',
                    },
                ).to_lambda_response(cors_headers)

            # GET — a FILTER, not a gate. A scoped operator is entitled to this
            # route; they are just not entitled to every row in it. Returning
            # 403 would be wrong, and returning everything would be a leak.
            if not _cs_suffix and method == 'GET':
                _cs_result = connected_services_proxy.get_subscription_feed(
                    config=_cs_config,
                    token_provider=_cs_tokens,
                    http_client=_cs_http_client(),
                    # T2.6. Cache-then-producer per D3. The filter below stays
                    # exactly where it was — on the READ side, after this call —
                    # because the cache holds the producer-shaped, unfiltered
                    # payload. Moving the filter to the write side would key one
                    # operator's view under a subscription-scoped primary key and
                    # serve it to the next operator.
                    cache=_cs_feed_cache(_cs_config),
                )
                if _cs_result.status_code == 200:
                    _cs_result = connected_services_proxy.ProxyResult(
                        status_code=200,
                        body=_cs_filter_feed(
                            _cs_result.body, get_allowed_vehicle_ids()
                        ),
                    )
                # Non-200 bodies pass through UNFILTERED and that is deliberate:
                # a 502 producer_shape_drift body has no `records` key, and a
                # filter that read a missing key as an empty list would convert
                # "we could not read the feed" into "this vehicle has no
                # telemetry" — the substitution spec R1 and the DMS proxy's D5
                # rule both exist to prevent. Error bodies carry key names and
                # types only, never producer values (proxy `ShapeDrift`).
                return _cs_result.to_lambda_response(cors_headers)

            # POST / DELETE — a GATE. Both name exactly one VIN, so the answer
            # is binary.
            if _cs_suffix and method in ('POST', 'DELETE'):
                # Read-only principals first. `has_unscoped_access` is
                # `is_admin or is_viewer`, so a fleet-viewer PASSES the scope
                # check below — gating only on scope would let a read-only
                # auditor mutate CMS's subscription. `_deny_viewer()` is the
                # single read-only predicate (every group but platform-admin and
                # fleet-operator since 2026-10-05); this
                # file records that five routes once inlined `if is_viewer:` and
                # adding fleet-guest missed every one of them.
                _cs_denied = _deny_viewer()
                if _cs_denied:
                    # Re-emitted through ProxyResult rather than returned
                    # verbatim. `_deny_viewer()` builds a raw dict and is shared
                    # by eight call sites, so it cannot be changed from here
                    # (spec Constraints: additive only, do not modify existing
                    # route handlers) — but its response reaching the client
                    # unwrapped would be a third path on this route missing the
                    # SG5 headers, after the 405 and the scope-denial 403. Its
                    # status and body are preserved exactly; only the headers
                    # are added.
                    return connected_services_proxy.ProxyResult(
                        status_code=_cs_denied['statusCode'],
                        body=json.loads(_cs_denied['body']),
                    ).to_lambda_response(cors_headers)

                # Normalize through the proxy's own allow-list so this route and
                # the producer agree on what a VIN is. Rejecting here rather
                # than after resolution keeps a malformed value a 400 (the
                # caller's error) instead of a 403 (a permissions story) or a
                # 502 (an upstream-outage story, which is what a 16-character
                # VIN produced before T2.1 pinned the length to the producer's).
                _cs_vin = connected_services_proxy._normalize_vin(_cs_suffix)
                if _cs_vin is None:
                    return connected_services_proxy.ProxyResult(
                        status_code=400,
                        body={'error': 'vin format invalid'},
                    ).to_lambda_response(cors_headers)

                if not has_unscoped_access:
                    # `or set()` rather than a later `is not None` guard.
                    # Security-review cycle 1 Suggestion 1: the previous form
                    # was `if _cs_allowed is not None and (...)`, which meant a
                    # None from `get_allowed_vehicle_ids()` skipped the gate
                    # entirely. That is unreachable today — None is returned
                    # only for `has_unscoped_access`, which this branch has
                    # already excluded — but it ties an authorization gate to an
                    # invariant held in another function, and the failure
                    # direction if they ever decouple is OPEN. An empty set
                    # denies everything, which is the correct fail-closed
                    # default for a caller whose fleet resolves to nothing.
                    _cs_allowed = get_allowed_vehicle_ids() or set()
                    _cs_vehicle_id = _cs_resolve_vin_to_vehicle_id(_cs_vin)
                    # None means unresolvable, and unresolvable is a DENY — see
                    # `_cs_resolve_vin_to_vehicle_id` for why the neighbouring
                    # resolver cannot be used for this decision.
                    if _cs_vehicle_id is None or _cs_vehicle_id not in _cs_allowed:
                        print(
                            f'connected-services: denying {method} on '
                            f'{_cs_redact_vin(_cs_vin)} — not in caller fleet '
                            f'scope'
                        )
                        # Through ProxyResult, like every other response on this
                        # route. Security-review cycle 1's Warning caught this
                        # branch shipping without the SG5 headers — the same
                        # defect the general reviewer had found on the 405 path
                        # one cycle earlier. Two independent instances of one
                        # shape is why `test_every_cs_response_goes_through_
                        # proxyresult` now asserts structurally that no raw
                        # response dict exists in this block at all.
                        return connected_services_proxy.ProxyResult(
                            status_code=403,
                            body={'error': 'Access denied'},
                        ).to_lambda_response(cors_headers)

                # Only now does anything reach the producer. Calling first and
                # filtering the response would still have MUTATED CMS's
                # subscription scope upstream — for DELETE, a silent cross-fleet
                # unenrollment.
                if method == 'POST':
                    _cs_result = connected_services_proxy.enroll_vin(
                        vin=_cs_vin,
                        config=_cs_config,
                        token_provider=_cs_tokens,
                        http_client=_cs_http_client(),
                    )
                else:
                    _cs_result = connected_services_proxy.unenroll_vin(
                        vin=_cs_vin,
                        config=_cs_config,
                        token_provider=_cs_tokens,
                        http_client=_cs_http_client(),
                    )
                return _cs_result.to_lambda_response(cors_headers)

            # 405 goes through ProxyResult like every other response on this
            # route, not a hand-built dict. Review cycle 1 caught this path
            # shipping without the SG5 headers: it was the one response here
            # that bypassed `to_lambda_response`, and the header test
            # parametrized only the three SUPPORTED methods, so nothing
            # exercised it. Building responses one way is what makes the
            # invariant hold — which is the argument SG5 made for putting the
            # headers in `to_lambda_response` in the first place.
            return connected_services_proxy.ProxyResult(
                status_code=405,
                body={'error': f'{method} not supported on this Connected '
                               f'Services route'},
            ).to_lambda_response(cors_headers)

        # GET /api/v1/critical-events/coverage
        # Fleet-scoped: allowed_vehicle_ids=None for unscoped callers,
        # a set (possibly empty) for scoped callers.  Never a truthiness test
        # (spec S7).  A scoped caller with no fleets gets an empty result with
        # no table read.
        if path == '/api/v1/critical-events/coverage' and method == 'GET':
            _cec_table_name = os.environ.get('CRITICAL_EVENTS_TABLE_NAME')
            if not _cec_table_name:
                return connected_services_proxy.ProxyResult(
                    status_code=503,
                    body={'error': 'Critical events not configured on this stage'},
                ).to_lambda_response(cors_headers)
            try:
                _cec_allowed = _scoped_vehicle_ids()  # None or set
                _cec_table = dynamodb.Table(_cec_table_name)
                _cec_body = critical_events_routes.get_critical_events_coverage(
                    _cec_allowed, _cec_table
                )
                # Stage 2 D7 (T7.2): the car column. Reads only the cars already in the
                # (scoped) body; a missing table name or a failed read is carUnavailable.
                _cec_status_name = os.environ.get('VEHICLE_CAMPAIGN_STATUS_TABLE')
                _cec_vehicles_name = os.environ.get('VEHICLES_TABLE_NAME')
                if _cec_status_name and _cec_vehicles_name:
                    _cec_body = critical_events_routes.add_car_column(
                        _cec_body,
                        dynamodb.Table(_cec_vehicles_name),
                        dynamodb.Table(_cec_status_name),
                    )
                else:
                    _cec_body = dict(
                        _cec_body,
                        coverage=[dict(c, car=None) for c in _cec_body.get('coverage', [])],
                        carTruncated=False,
                        carUnavailable=True,
                    )
            except Exception as e:  # noqa: BLE001 — no exception text to the caller
                return _critical_events_internal_error(
                    'GET /api/v1/critical-events/coverage', e, context, cors_headers
                )
            return connected_services_proxy.ProxyResult(
                status_code=200,
                body=_cec_body,
            ).to_lambda_response(cors_headers)

        # GET /api/v1/critical-events/episodes?window=24h&status=open|all
        # (spec 2026-12-11-command-center § D7). Same scope rule as coverage:
        # None = unscoped, a set (possibly empty) = scoped; never a truthiness
        # test (spec S7). Params validated before any table read.
        if path == '/api/v1/critical-events/episodes' and method == 'GET':
            _cee_window = query_params.get('window')
            _cee_status = query_params.get('status')
            if _cee_window != '24h':
                return connected_services_proxy.ProxyResult(
                    status_code=400,
                    body={'error': 'Invalid window'},
                ).to_lambda_response(cors_headers)
            if _cee_status not in ('open', 'all'):
                return connected_services_proxy.ProxyResult(
                    status_code=400,
                    body={'error': 'Invalid status'},
                ).to_lambda_response(cors_headers)
            _cee_table_name = os.environ.get('CRITICAL_EVENTS_TABLE_NAME')
            if not _cee_table_name:
                return connected_services_proxy.ProxyResult(
                    status_code=503,
                    body={'error': 'Critical events not configured on this stage'},
                ).to_lambda_response(cors_headers)
            # `?fleetId=` narrows to one fleet, as on geofence-events (prompt 381;
            # issues/2026-12-16-episodes-fleetid-ignored/): before, it was ignored.
            # A scoped caller naming a fleet they don't hold gets 403 before any read;
            # `all`/empty = my fleets; an unscoped caller or a population reader
            # naming a fleet gets that fleet's cars.
            _cee_fleet = query_params.get('fleetId')
            # The Command Center's population readers (connected-services,
            # product-engineer; spec § D4) read every car's episodes here, the
            # same population their Safety tile counts. Without this, main_api
            # treats them as scoped with no fleets and the tile's click-through
            # lists nothing (review cycle 1, C4). This route only; every other
            # main_api route keeps its own scope rule.
            _cee_population = _cee_population_reader(user_groups, claims)
            if not _cee_population:
                _cee_denied = _deny_requested_fleet_out_of_scope(_cee_fleet)
                if _cee_denied:
                    return _cee_denied
            _cee_named = _cee_fleet if _cee_fleet and _cee_fleet != 'all' else None
            try:
                if _cee_population or has_unscoped_access:
                    _cee_allowed = _fleet_vehicle_ids([_cee_named]) if _cee_named else None
                else:
                    _cee_allowed = _scoped_vehicle_ids([_cee_named] if _cee_named else None)  # a set
                _cee_table = dynamodb.Table(_cee_table_name)
                _cee_body = critical_events_routes.get_critical_event_episodes(
                    _cee_allowed, _cee_table, window=_cee_window, status=_cee_status
                )
            except Exception as e:  # noqa: BLE001 — no exception text to the caller
                return _critical_events_internal_error(
                    'GET /api/v1/critical-events/episodes', e, context, cors_headers
                )
            return connected_services_proxy.ProxyResult(
                status_code=200,
                body=_cee_body,
            ).to_lambda_response(cors_headers)

        # GET /api/v1/geofence-events?window=24h|7d&status=open|all
        # (spec 2026-12-12-geofencing § D12). The episodes route above with a
        # family = geofence filter; same scope rule (None = unscoped, a set,
        # possibly empty, = scoped; never a truthiness test, spec S7). Params
        # validated before any table read.
        if path == '/api/v1/geofence-events' and method == 'GET':
            _gfe_window = query_params.get('window')
            _gfe_status = query_params.get('status')
            if not critical_events_routes.geofence_events_params_valid(_gfe_window, _gfe_status):
                return connected_services_proxy.ProxyResult(
                    status_code=400,
                    body={'error': 'Invalid window or status'},
                ).to_lambda_response(cors_headers)
            _gfe_table_name = os.environ.get('CRITICAL_EVENTS_TABLE_NAME')
            if not _gfe_table_name:
                return connected_services_proxy.ProxyResult(
                    status_code=503,
                    body={'error': 'Critical events not configured on this stage'},
                ).to_lambda_response(cors_headers)
            # `?fleetId=` narrows to one fleet (issues/2026-12-16-geofence-put-not-routed/,
            # prompt 376): before, it was ignored. Same rule as the maintenance-alerts list:
            # a scoped caller naming a fleet they don't hold gets 403; `all`/empty = my fleets;
            # an unscoped caller naming a fleet gets that fleet's cars.
            _gfe_fleet = query_params.get('fleetId')
            _gfe_denied = _deny_requested_fleet_out_of_scope(_gfe_fleet)
            if _gfe_denied:
                return _gfe_denied
            _gfe_named = _gfe_fleet if _gfe_fleet and _gfe_fleet != 'all' else None
            try:
                if not has_unscoped_access:
                    _gfe_allowed = _scoped_vehicle_ids([_gfe_named] if _gfe_named else None)
                elif _gfe_named:
                    _gfe_allowed = _fleet_vehicle_ids([_gfe_named])
                else:
                    _gfe_allowed = None  # unscoped, no fleet named: every car
                _gfe_body = critical_events_routes.get_geofence_events(
                    _gfe_allowed, dynamodb.Table(_gfe_table_name),
                    window=_gfe_window, status=_gfe_status,
                )
            except Exception as e:  # noqa: BLE001 — no exception text to the caller
                return _critical_events_internal_error(
                    'GET /api/v1/geofence-events', e, context, cors_headers
                )
            return connected_services_proxy.ProxyResult(
                status_code=200,
                body=_gfe_body,
            ).to_lambda_response(cors_headers)

        # GET /api/v1/critical-event-rules
        # Platform-admin and fleet-viewer only (spec D11).  IDs resolved to
        # current catalog names at read time.
        if path == '/api/v1/critical-event-rules' and method == 'GET':
            if not has_unscoped_access:
                return connected_services_proxy.ProxyResult(
                    status_code=403,
                    body={'error': 'Platform-admin or viewer access required'},
                ).to_lambda_response(cors_headers)
            _cer_table_name = os.environ.get('CRITICAL_EVENT_RULES_TABLE_NAME')
            if not _cer_table_name:
                return connected_services_proxy.ProxyResult(
                    status_code=503,
                    body={'error': 'Critical event rules not configured on this stage'},
                ).to_lambda_response(cors_headers)
            try:
                _cer_table = dynamodb.Table(_cer_table_name)
                _cer_catalog = _get_signal_catalog(_get_redis())
                _cer_body = critical_events_routes.get_critical_event_rules(_cer_table, _cer_catalog)
            except Exception as e:  # noqa: BLE001 — no exception text to the caller
                return _critical_events_internal_error(
                    'GET /api/v1/critical-event-rules', e, context, cors_headers
                )
            return connected_services_proxy.ProxyResult(
                status_code=200,
                body=_cer_body,
            ).to_lambda_response(cors_headers)

        return {
            'statusCode': 404,
            'headers': cors_headers,
            'body': json.dumps({'error': 'Endpoint not found'})
        }
        
    except Exception:
        # server_errors.exit_point logs the exception with its traceback and the
        # correlation id, and answers the generic 500. Returning str(e) here put
        # the account id and role/table ARNs in the body on every route.
        raise
