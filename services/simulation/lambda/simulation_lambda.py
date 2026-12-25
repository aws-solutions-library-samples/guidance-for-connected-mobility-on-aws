"""
Simulation API Lambda — thin orchestrator that manages ECS Fargate sim workers.
Routes: /api/simulation/{start,stop,status,list,health,drivers,presets,discover-iot-endpoint}
"""
import hashlib, json, math, os, re, time, uuid, boto3
from boto3.dynamodb.conditions import Key
from datetime import datetime, timezone, timedelta
from typing import Optional

from _lib.fleet_membership import classify_driver_self, resolve_vins_to_fleets

ecs = boto3.client("ecs")
ddb = boto3.resource("dynamodb")
# Non-resource low-level DynamoDB client, for callers that pass items ALREADY
# in low-level AttributeValue format (e.g. `change_items()` for the realistic-bus
# settings TransactWriteItems).  ``ddb.meta.client`` is the resource layer's
# typed client — it registers ``before-parameter-build.dynamodb.*`` serializers
# that auto-wrap values as AttributeValue, so passing already-typed input through
# it double-wraps ``{"S": "foo"}`` to ``{"M": {"S": {"S": "foo"}}}`` and DynamoDB
# rejects the request with ``Type mismatch for key <pk> expected: S actual: M``.
# Issue: 2026-12-10-a1b-sim-put-resource-client-double-wrap.
_ddb_ll = boto3.client("dynamodb")
iot = boto3.client("iot")
logs_client = boto3.client("logs")

CLUSTER = os.environ["ECS_CLUSTER"]
# Strip revision number so ECS always uses latest active revision
def _task_family(arn_or_name):
    # "arn:aws:ecs:...:task-definition/family:33" → "arn:aws:ecs:...:task-definition/family"
    # "family:33" → "family"
    if "/" in arn_or_name:
        base, name_rev = arn_or_name.rsplit("/", 1)
        return base + "/" + name_rev.split(":")[0]
    return arn_or_name.split(":")[0]


def _task_family_name(arn_or_name) -> str:
    """Extract just the task-definition family name without revision or ARN prefix.

    ``_task_family`` strips the revision but keeps the full ARN prefix, which
    makes comparing an env-var shortname (``family:N``) with a full ARN fail.
    This helper gives the bare family name in both forms.
    """
    base = _task_family(arn_or_name) if arn_or_name else ""
    if "/" in base:
        return base.rsplit("/", 1)[-1]
    return base

TASK_DEF = _task_family(os.environ["WORKER_TASK_DEF"])
SUBNETS = os.environ["WORKER_SUBNETS"].split(",")
SG = os.environ["WORKER_SECURITY_GROUP"]
SIM_TABLE = ddb.Table(os.environ["SIMULATIONS_TABLE"])
STAGE = os.environ.get("DEPLOYMENT_STAGE", "dev")
REGION = os.environ.get("AWS_REGION_NAME", os.environ.get("AWS_REGION", "us-east-1"))
WORKER_LOG_GROUP = f"/ecs/cms-{STAGE}/sim-worker"

# ── Cert-delivery constants (spec § D1, D3) ──────────────────────────────────
# Fields the launcher must never read. A ProjectionExpression scoped to
# _CERT_ROW_METADATA_PROJECTION ensures that even a stale DDB item's plaintext
# columns are not loaded into Lambda memory or echoed into overrides.
_PLAINTEXT_ROW_FIELDS = (
    "certificatePem", "privateKey", "pendingCertificatePem", "pendingPrivateKey",
)
_CERT_ROW_METADATA_PROJECTION = (
    "vehicleId, vin, thingName, certificateId, certificateArn, "
    "certSecretArn, certSecretCertificateId"
)

# ── Console log-read window (issues/2026-09-23-sim-logs-pane-empty-heartbeat-
#    crowds-out-run-output/) ─────────────────────────────────────────────────
# `_get_worker_logs` post-filters MQTT keepalive lines, so the CloudWatch limit
# must be large enough that the filter has material left after it runs, and the
# read must be BOUNDED TO THE RUN or a long-lived idle agent's keepalive traffic
# is all that a stream-relative "newest N" ever returns.
#
# Measured on the defect: 100 of the vehicle-ecu stream's latest 100 events were
# keepalive noise and 0 survived the filter, so `output` came back empty while
# the run's CAN-frame lines sat in CloudWatch inside the run window.
LOG_EVENT_FETCH_LIMIT = 1000
# `get_log_events` treats endTime as exclusive; a completed run's final lines can
# land just after the recorded endTime, so extend the window past it.
LOG_WINDOW_TAIL_GRACE_MS = 120_000

# ── Connected-services fleet allowlist (T7.5; a LIST since 2026-10-07) ────
# The fleets that connected-services callers are allowed to start/stop/status
# simulations (and agents) for. Until 2026-10-07 this was ONE fleet,
# `flt-meridian-range-001`, which CMS→ADP stage 1 emptied on 2026-10-06 when it
# moved every vehicle into the four managed demo fleets, so CS could start
# nothing. issues/2026-10-07-cs-simulate-picker-defaults-to-unstartable-vehicle/.
#
# Default in code (no CDK env var) so a code-only deploy carries it;
# `CS_ALLOWED_FLEET_IDS` (comma-separated) overrides it. An override that is SET
# but empty admits NO fleet — never "every fleet". The CS list's readiness
# (`subscriptions/simulate_vehicle/handler.py`, `_DEFAULT_CS_ALLOWED_FLEET_IDS`)
# reads the same list; the two share no import path, and a test in that suite
# pins the defaults equal.
_DEFAULT_CS_ALLOWED_FLEET_IDS = (
    "demo-city-public",
    "demo-field-service",
    "demo-lastmile-delivery",
    "demo-rental-carshare",
)


def _parse_cs_allowed_fleet_ids(raw):
    """``None`` (unset) → the code default; set-but-blank → empty set (admits nothing)."""
    if raw is None:
        return frozenset(_DEFAULT_CS_ALLOWED_FLEET_IDS)
    return frozenset(part.strip() for part in raw.split(",") if part.strip())


CS_ALLOWED_FLEET_IDS = _parse_cs_allowed_fleet_ids(os.environ.get("CS_ALLOWED_FLEET_IDS"))

# ── Allowlisted MSK rule names (T7.6) ────────────────────────────────────────
# A caller-supplied rule_name is a caller-chosen data destination.  Only the
# known product rules may be forwarded into the ECS task argv — an unvalidated
# routing primitive reachable from a browser must never route telemetry to an
# attacker-controlled MSK topic.  The CMS-native default is always the fallback.
# Both names are stage-parameterised at use time (see _start()).
_ALLOWED_RULE_SUFFIXES = (
    "iot_msk_rule",                 # CMS-native: cms_{STAGE}_iot_msk_rule
    "cs_product_meridian_ev_rule",  # Connected-services product: cms_{STAGE}_cs_product_meridian_ev_rule
)

# Template campaign whose signal list + collection scheme define the baseline
# telemetry a vehicle needs to produce ANY data on the FWE path. See
# _ensure_telemetry_campaign.
_TELEMETRY_TEMPLATE = "cms-fleet-gps-10s"

# RunTask `startedBy` for an agent the `/agent/start` route launches (the vehicle
# page's Start agent, the Simulation tab, the CS portal). That route writes no
# simulations row, so cms-{stage}-fwe-agent-counter would count the agent as an
# orphan and page the operator; the counter skips agents carrying exactly this
# value instead. The route sets it, so does _start for a fresh run whose trip the new
# agent's sidecar drives (the agent stays on after that run completes;
# issues/2026-11-11-trip-end-two-position-writers/), and fwe_host_refresh passes it
# on to the relaunch of an agent that already had it. The counter's asset holds its own copy
# (services/simulation/agent_counter/agent_counter.py); a test pins the two equal.
# issues/2026-10-23-orphan-alarm-fires-on-start-agent/
START_AGENT_STARTED_BY = "cms-start-agent"
# RunTask `startedBy` for an agent the live-tier dispatcher launches via
# _agent_start. The planner counts agents as non-live-tier only when their
# startedBy differs from this value: `n_non_live_tier` = running agents whose
# `startedBy` != LIVE_TIER_STARTED_BY (so leftover live-tier agents from the
# prior day don't eat tomorrow's quota). Must equal
# services/simulation/live_tier/planner.py::LIVE_TIER_STARTED_BY.
# Test: test_live_tier_start_kwarg.py::test_started_by_constants_are_equal.
# fwe_host_refresh never relaunches an agent carrying this value: the dispatcher
# owns it (issues/2026-11-07-orphan-live-tier-agents-hold-cap/).
LIVE_TIER_STARTED_BY = "cms-live-tier"
# Maximum pages to follow when querying the targetArn-index GSI.
# A client returning a non-advancing LastEvaluatedKey would otherwise spin
# forever inside the deployed Lambda's timeout.  20 pages × 1 MB = 20 MB of
# campaigns data, far beyond any realistic table size for a single targetArn.
_GSI_QUERY_MAX_PAGES = 20

# ── Parked-vehicle DTC timing constants ──────────────────────────────────────
# Live-measured end-to-end latency breakdown (2026-08-05):
#   ~9 s  presence idle tick (ceiling 10 s, by design)
#   ~N s  waiting for next DTC_QUERY (executionFrequencyMs)
#   ~N s  FWE batching + MSK + Flink pipeline (collectionScheme.periodMs)
# These two constants represent the fixed/measured contributions so that
# _set_faults can derive appliesWithinSeconds from the campaign's cadence
# fields rather than a magic number that drifts when cadences change.
_PRESENCE_IDLE_TICK_S = 10    # 10s ceiling; observed ~9s in live measurement
_PIPELINE_ALLOWANCE_S = 10    # ~10s for FWE batching + MSK + Flink overhead
# FWE polls the campaign's ECUs in turn (one signalsToFetch entry per ECU) and each
# silent ECU costs one ISO-TP read timeout (`ISOTPOverCANSenderReceiver.cpp:157`,
# 10 s). With 9 ECUs at 30 s one ECU is revisited every ~103-110 s (sidecar RX lines,
# 2026-10-29; CMS issue issues/2026-10-30-uds-dtc-path/).
_UDS_ISOTP_TIMEOUT_S = 10
# Cadence assumed when the campaign row's fields can't be read: the standing
# uds-dtc-polling template (9 ECUs, 30 s fetch, 30 s period).
_DEFAULT_UDS_ECUS, _DEFAULT_FETCH_S, _DEFAULT_PERIOD_S = 9, 30, 30
_APPLIES_WITHIN_FALLBACK_S = (
    _PRESENCE_IDLE_TICK_S
    + _DEFAULT_FETCH_S + (_DEFAULT_UDS_ECUS - 1) * _UDS_ISOTP_TIMEOUT_S
    + _DEFAULT_PERIOD_S
    + _PIPELINE_ALLOWANCE_S
)
# PUT /faults promises seconds only if the vehicle row says connected and its freshest
# heartbeat is within this window (the sidecar's idle loop heartbeats every 60 s; see
# _fault_agent_online). Same value and timestamp rule as main_api's connection_status
# (pinned by test_staleness_window_matches_main_api and the parity test; the two Lambdas
# ship separate assets, so the rule can't be imported).
_FAULTS_AGENT_STALENESS_S = 180
_FAULTS_HEARTBEAT_FIELDS = ("lastConnectedAt", "lastSeenAt", "lastConnected")
# Lower bound on a DERIVED value.  Guards against a campaign row with an
# implausibly small cadence promising the operator a latency the pipeline
# cannot meet; the ~10 s MSK+Flink leg alone makes anything under this
# unachievable.  Distinct from the fallback, which covers derivation failure.
_APPLIES_WITHIN_MINIMUM_S = 25  # conservative default when campaign fields are absent
# ─────────────────────────────────────────────────────────────────────────────

CORS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Allow-Headers": "Content-Type,Authorization",
    "Access-Control-Allow-Methods": "GET,POST,OPTIONS",
    "Content-Type": "application/json",
}

def _resp(code, body):
    return {"statusCode": code, "headers": CORS, "body": json.dumps(body, default=str)}


def _decimal_to_number(obj):
    """Recursively convert DynamoDB Decimal values to int or float.

    ``_resp`` uses ``default=str`` for Decimals, which makes ``seed`` and
    ``startMs`` come back as strings.  Scenario and scenarioEvents fields in
    the status response need numbers so callers can read them without casting.
    """
    from decimal import Decimal  # noqa: PLC0415 — standard-library, cheap
    if isinstance(obj, Decimal):
        return int(obj) if obj == obj.to_integral_value() else float(obj)
    if isinstance(obj, dict):
        return {k: _decimal_to_number(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_decimal_to_number(v) for v in obj]
    return obj


def _rb_for_caller(rb_field, caller):
    """Return the realisticBus field with numbers and optional requestedBy.

    Converts Decimal values to int/float; strips requestedBy unless caller
    is a platform-admin (spec D6 / M28).
    """
    if rb_field is None:
        return None
    result = _decimal_to_number(dict(rb_field))
    if not (caller and caller.get("is_admin")):
        result.pop("requestedBy", None)
    return result


# ── Authorization helpers — Task 3.1 ─────────────────────────────────────────
# Identity extraction and per-route gate helpers.  All follow the post-fix
# main_api/index.py pattern (commit d235fb31): NO `or not user_groups`
# fallback.  Groupless callers are denied, not promoted to admin.

_OPERATOR_GROUPS = {'platform-admin', 'fleet-operator'}


def is_cs_portal_token(claims, client_id) -> bool:
    """True only for an ID token issued to the CS portal's app client (prompt 302; OTA's ``is_user_client``).
    *client_id* comes from env ``CS_PORTAL_CLIENT_ID`` (deployment config), never the token. Empty -> False."""
    if not isinstance(client_id, str) or not client_id:
        return False
    if not isinstance(claims, dict):
        return False
    aud, use = claims.get("aud"), claims.get("token_use")
    return isinstance(aud, str) and use == "id" and aud == client_id


def _extract_caller(event: dict) -> dict:
    """Extract and classify caller identity from the API Gateway authorizer claims.

    SINGLE QUOTES around 'platform-admin' to match test_no_fail_open_invariant.
    The fail-open pattern is absent: no fallback grants groupless callers admin.

    Mirrors main_api/index.py:1241-1262 (post-fix shape).
    """
    claims = (event.get('requestContext') or {}).get('authorizer', {}).get('claims', {})
    groups_raw = claims.get('cognito:groups', '') or ''
    user_groups = [g.strip() for g in groups_raw.split(',') if g.strip()]
    user_fleet_ids = set(
        fid.strip()
        for fid in (claims.get('custom:fleetIds') or '').split(',')
        if fid.strip()
    )

    is_driver_self, driver_id = classify_driver_self(claims, driver_self_enabled=True)
    # NO fail-open: is_admin is strictly 'platform-admin' in user_groups.
    # Removed `or not user_groups` — that was the P0 fail-open.
    is_admin = 'platform-admin' in user_groups
    is_viewer = 'fleet-viewer' in user_groups and 'fleet-operator' not in user_groups
    is_operator = 'fleet-operator' in user_groups
    is_guest = 'fleet-guest' in user_groups
    user_email = claims.get('email') or claims.get('cognito:username') or 'operator'

    return {
        'claims': claims,
        'user_groups': user_groups,
        'user_fleet_ids': user_fleet_ids,
        'is_admin': is_admin,
        'is_viewer': is_viewer,
        'is_operator': is_operator,
        'is_guest': is_guest,
        'is_driver_self': is_driver_self,
        'driver_self_id': driver_id,
        'user_email': user_email,
        # Prompt 302: connected-services grants only for an ID token of the CS portal's app client.
        'is_cs_portal': is_cs_portal_token(claims, os.environ.get("CS_PORTAL_CLIENT_ID", "")),
    }


def _authorize_admin_only(caller: dict) -> Optional[dict]:
    """Return 403 unless caller is platform-admin.  Driver-self always 403.

    Used by /agent/stop (broad operation — all FWE agent tasks) and the
    /realistic-bus admin routes.

    Both 403 bodies carry a stable `reason` key alongside the human `error`
    message so L1's step 7 can assert the reason and clients can branch on
    the key rather than parse the English string. Added 2026-12-10 after
    L1 run 20261210T0151Z surfaced the gap — every other 4xx body from the
    realistic-bus admin routes already carried `reason` (body_invalid,
    expected_version_invalid, etc.); this path was missed.
    Issue: issues/2026-12-10-a1b-l1-followons/report.md § F2.
    """
    if caller['is_driver_self']:
        return _resp(403, {
            'error': 'Driver-self tokens may not call the simulation API.',
            'reason': 'driver_self_denied',
        })
    if not caller['is_admin']:
        return _resp(403, {
            'error': 'Requires platform-admin role.',
            'reason': 'requires_platform_admin',
        })
    return None


def _authorize_authenticated(caller: dict, allow_connected_services: bool = False) -> Optional[dict]:
    """Return 403 for driver-self only.  All non-driver-self authenticated callers pass.

    Used by /presets and /discover-iot-endpoint (read-only, no fleet scope needed).
    Groupless callers are denied because they carry no group claim — not a driver-self,
    but also not an authenticated operator/viewer.

    `allow_connected_services` is opt-in per call site, mirroring
    `_authorize_per_vin`. Default False so /presets and /discover-iot-endpoint keep
    their existing posture; only /agent/status passes True, and it SCOPES the
    response it returns. A connected-services group satisfies none of the four
    flags below, so without this it was refused outright — see
    issues/2026-09-23-agent-routes-do-not-authorize-connected-services-callers/.
    """
    if caller['is_driver_self']:
        return _resp(403, {'error': 'Driver-self tokens may not call the simulation API.'})
    cs_member = allow_connected_services and 'connected-services' in caller['user_groups']
    if cs_member and caller['is_cs_portal']:
        return None
    if (
        not caller['is_admin']
        and not caller['is_operator']
        and not caller['is_viewer']
        and not caller['is_guest']
    ):
        if cs_member:
            return _resp(403, {'error': 'connected-services requires a CS portal ID token.', 'reason': 'WRONG_CLIENT'})
        return _resp(403, {'error': 'Requires fleet-operator, fleet-viewer, or platform-admin.'})
    return None


def _authorize_listing(caller: dict) -> Optional[dict]:
    """Return 403 for driver-self or unauthenticated (groupless) callers.

    Used by /list, /drivers, /campaigns — listing routes that return filtered results
    for operator/viewer but full results for admin.  Driver-self is always denied.
    """
    if caller['is_driver_self']:
        return _resp(403, {'error': 'Driver-self tokens may not call the simulation API.'})
    if (
        not caller['is_admin']
        and not caller['is_operator']
        and not caller['is_viewer']
    ):
        return _resp(403, {'error': 'Requires fleet-operator, fleet-viewer, or platform-admin.'})
    return None


def _resolve_vehicle_id_to_vin(vehicle_id: str) -> Optional[str]:
    """Look up the VIN for a vehicleId from the vehicles table.

    Reads cms-{STAGE}-storage-vehicles for the `vin` attribute.
    Returns the VIN string, or None if the vehicle does not exist or has no VIN.

    IAM: sim Lambda role already has read access to cms-{STAGE}-storage-vehicles
    via the existing _set_faults and _get_faults paths (same table, same key).
    No new IAM grants required.
    """
    try:
        vehicles_table = ddb.Table(f"cms-{STAGE}-storage-vehicles")
        resp = vehicles_table.get_item(Key={"vehicleId": vehicle_id})
        item = resp.get("Item")
        if not item:
            return None
        return item.get("vin") or None
    except Exception as e:
        print(f"⚠ _resolve_vehicle_id_to_vin({vehicle_id!r}): {type(e).__name__}: {e}")


#: Mirrors main_api/index.py's `_VALID_DATA_SOURCES` / `_is_cloud_telemetry` /
#: `_classify_vehicle` exactly — same enum, same precedence
#: (dataSource first, oem_source == 'oem1' as legacy fallback). Duplicated
#: rather than imported: this Lambda is bundled and deployed separately
#: from main_api, and a cross-module import across two independently
#: deployed Lambdas would couple their release cadence for no benefit.
#: If the source-of-truth enum in main_api/index.py ever changes, this
#: copy must be updated alongside it — same discipline this repo already
#: applies to `_lib/source_dispatch.py`'s own single-source-of-truth
#: comment, just without a shared import path available here.
_SIM_VALID_DATA_SOURCES = frozenset({
    'vehicle-telemetry', 'cloud-telemetry',
    'onboard-fwe', 'cloud-oem1',
})


def _sim_is_cloud_telemetry(data_source: str) -> bool:
    return data_source in {'cloud-telemetry', 'cloud-oem1'}


def _vehicle_is_onboard(vehicle_id: str) -> Optional[bool]:
    """Return whether *vehicle_id* is classified Onboard, or None if its
    classification cannot be determined.

    Backs the `/agent/start` route's classification gate —
    issues/2026-09-18-start-agent-button-shown-for-offboard-vehicles/.
    Starting the onboard FWE agent for an Offboard-classified vehicle would
    write onboard-shaped telemetry into the canonical table for a vehicle
    whose data is supposed to come from a cloud producer, recreating the
    exact shape-mixing defect
    issues/2026-09-18-meridian-vehicles-misclassified-onboard-generator-died/
    fixed. The frontend already hides the "Start Agent" button for
    non-Onboard vehicles (`VehicleDetailView.tsx`'s
    `canUseOnboardAgentActions`) — this is the backend half of that same
    fix, because a hidden button is not a security boundary; a direct API
    call must be denied independently.

    None (not False) covers both "vehicle not found" and "no dataSource
    and no oem_source hint" — an unclassifiable vehicle's onboard status is
    unknown by definition, and the caller must deny on None just as it
    denies on False. Collapsing None into False here would read as a
    confident "this vehicle is Offboard" when the honest answer is "cannot
    tell", which is the same false-precision issue commit history in this
    file has flagged for the campaign-follows-enrollment banner's own
    three-state (`true | false | null`) design.
    """
    try:
        vehicles_table = ddb.Table(f"cms-{STAGE}-storage-vehicles")
        resp = vehicles_table.get_item(Key={"vehicleId": vehicle_id})
        item = resp.get("Item")
    except Exception as e:
        print(f"⚠ _vehicle_is_onboard({vehicle_id!r}): {type(e).__name__}: {e}")
        return None
    if not item:
        return None
    data_source = item.get("dataSource")
    if isinstance(data_source, str) and data_source in _SIM_VALID_DATA_SOURCES:
        return not _sim_is_cloud_telemetry(data_source)
    if item.get("oem_source") == "oem1":
        return False
    return None


def _authorize_per_vin(
    caller: dict,
    vehicle_ids: list,
    write_route: bool = False,
    allow_connected_services: bool = False,
    *,
    require_resolved_vehicle_ids: bool = False,
) -> Optional[dict]:
    """Return None if authorized, else a 403/404 _resp().

    Per spec § R2:
      - driver-self  → always 403
      - admin        → unconditional bypass
      - operator/viewer with matching fleet → admitted (viewer denied on write routes)
      - no fleet ids / non-matching fleet  → 403
      - empty/unresolvable vehicleId list on a single-phase route → 403
        (`require_resolved_vehicle_ids=True`; see that arg's docstring)

    IMPORTANT — despite this parameter's original name (`vins`, renamed to
    `vehicle_ids` 2026-09-18) and the T7.5 history below still saying "VIN"
    throughout, the fleet-membership check resolves `vehicleId`s, NOT VINs.
    `resolve_vins_to_fleets` queries `cms-{stage}-storage-fleet-enrollment`'s
    `vehicleId-index` GSI, and that table carries no `vin` attribute at all.
    Every caller of this function was passing a real VIN (silently failing
    for the ~21 of 69 staging vehicles where vehicleId != vin) until
    issues/2026-09-18-fleet-membership-resolves-vehicleid-not-vin/ fixed each
    call site to pass vehicleId instead. `platform-admin` callers were never
    affected — the `is_admin` bypass below fires before this list is used.
    The T7.5-era `require_resolved_vehicle_ids` keyword name and its "REAL VINs"
    phrasing are kept verbatim below because they document real security
    history (T7.5a/b/c) that predates and is independent of this correction —
    read "VINs" there as "vehicleIds" throughout; the *shape* of the
    single-phase-vs-two-phase distinction they describe is unchanged by this
    fix, only the value being checked is.

    allow_connected_services: when True (set explicitly at /start, /stop/, /status/
      dispatch sites — never inside this function unconditionally), a caller whose
      Cognito group is exactly 'connected-services' is admitted provided every
      resolved vehicleId belongs to a fleet in CS_ALLOWED_FLEET_IDS.  Driver-self is still denied
      first.  The flag is NOT passed at /agent/start or /agent/logs/, so those routes
      are unaffected by the widening (T7.5 constraint).

    require_resolved_vehicle_ids: keyword-only; when True, a caller on EITHER the
      connected-services branch or the fleet-operator/viewer branch that presents an
      empty or non-resolvable vehicleId list is DENIED (403) rather than admitted via
      the fast-path.  Pass True at every call site that carries REAL
      vehicleIds — that is POST /start (single-phase, no downstream re-check) and the
      SECOND-phase calls of /stop and /status (after vehicleIds are read from
      SIM_TABLE).  Do NOT pass it on the FIRST call of /stop or /status: those
      intentionally pass [] as an early group/viewer check before paying for a
      SIM_TABLE read, and must remain admitted via the fast-path.
      History, because getting this split wrong is the whole reason the flag exists:
      T7.5b introduced it for /start only, and the identical bypass survived on the
      two-phase routes' second call — a persisted row whose config yields no
      extractable vehicleIds also produces sim_vins == []. T7.5c closed that. The
      rule is "real vehicleIds required", not "/start only".
      Renamed from `cs_require_resolved_vins` 2026-09-20: T7.5a-c applied it to the
      connected-services branch ONLY, and the operator/viewer branch below kept its
      own admit-on-empty fast-path — a fleet-scoping bypass reachable by omitting
      `vehicles` from a POST /start body, or sending a non-list value, which makes
      `_start` fall through to its `config.get("vehicles", 10)` default and simulate
      10 vehicles the caller never named and holds no fleet authority over.  Closed by
      issues/2026-09-13-simulation-start-empty-vehicles-bypasses-fleet-scoping/.  The
      `cs_` prefix was dropped because a flag governing both branches must not read as
      CS-specific — the old name is exactly why the operator branch was overlooked for
      five days.

    Args:
        caller: caller dict from _extract_caller()
        vehicle_ids: list of vehicleIds to check fleet membership for
        write_route: if True, fleet-viewer is denied (viewers are read-only)
        allow_connected_services: if True, admit connected-services on the allowlisted fleet
        require_resolved_vehicle_ids: if True, deny (403) ANY non-admin caller whose
            vehicleId list is empty — both the CS and the operator/viewer branches
    """
    if caller['is_driver_self']:
        return _resp(403, {'error': 'Driver-self tokens may not call the simulation API.'})
    if caller['is_admin']:
        return None
    # ── connected-services path (T7.5) — only when explicitly enabled per dispatch ──
    # fleet-viewer is read-only; deny on write routes even in the CS branch (T7.5a).
    if (allow_connected_services and 'connected-services' in caller['user_groups'] and caller['is_cs_portal']
            and not (write_route and caller['is_viewer'])):
        clean_vehicle_ids = [v for v in vehicle_ids if v]
        if not clean_vehicle_ids:
            # Fast-path for two-phase routes (/stop, /status): the caller passes an
            # empty vehicleId list on the pre-check, and the actual fleet check fires
            # on the second call after vehicleIds are read from SIM_TABLE.
            # /start is single-phase — it has NO downstream re-check — so passing
            # require_resolved_vehicle_ids=True at that dispatch site makes this path
            # deny instead of admit, closing the fleet-allowlist bypass (C1).
            if require_resolved_vehicle_ids:
                return _resp(403, {'error': 'connected-services: vehicles must be a non-empty list of vehicleIds for this route.'})
            return None
        vehicle_id_to_fleet = resolve_vins_to_fleets(clean_vehicle_ids)
        unresolved = [v for v in clean_vehicle_ids if v not in vehicle_id_to_fleet]
        if unresolved:
            return _resp(404, {'error': f'Unknown vehicle(s): {unresolved}'})
        off_fleet = [v for v, f in vehicle_id_to_fleet.items() if f not in CS_ALLOWED_FLEET_IDS]
        if off_fleet:
            return _resp(403, {'error': f'connected-services caller not authorized for fleet of vehicle(s): {off_fleet}'})
        return None
    # ── end connected-services path ──────────────────────────────────────────
    if write_route and caller['is_viewer']:
        return _resp(403, {'error': 'Read-only (fleet-viewer) tokens may not call write routes.'})
    if not caller['is_operator'] and not caller['is_viewer']:
        if allow_connected_services and 'connected-services' in caller['user_groups'] and not caller['is_cs_portal']:
            return _resp(403, {'error': 'connected-services requires a CS portal ID token.', 'reason': 'WRONG_CLIENT'})
        return _resp(403, {'error': 'Requires fleet-operator, fleet-viewer, or platform-admin.'})
    if not caller['user_fleet_ids']:
        return _resp(403, {'error': 'Caller has no fleet assignments.'})
    clean_vehicle_ids = [v for v in vehicle_ids if v]
    if not clean_vehicle_ids:
        # Fast-path for two-phase routes (/stop, /status): their FIRST call
        # deliberately passes [] as an early group/viewer screen before paying for a
        # SIM_TABLE read, and the real fleet check fires on the SECOND call once
        # vehicleIds are known. Those sites must stay admitted here.
        #
        # Single-phase write routes have NO downstream re-check, so admitting on an
        # empty list means NO fleet-membership check runs at all. POST /start is the
        # reachable case: omitting `vehicles` from the body, or sending a non-list
        # value, yields [] at the dispatch site (:487-497) — and `_start` then reads
        # `config.get("vehicles", 10)` on an ABSENT key, defaults to the integer 10,
        # and simulates 10 vehicles the caller never named and holds no fleet
        # authority over. The comment that used to sit here ("let the handler return
        # its own error shape") was the bug: the handler returns no error for this
        # shape, it picks vehicles.
        #
        # This mirrors the connected-services branch above, which has denied the
        # identical shape since T7.5b/c. The operator branch was left out of that fix
        # and the flag's old `cs_`-prefixed name is why — see the docstring.
        # Closes issues/2026-09-13-simulation-start-empty-vehicles-bypasses-fleet-scoping/.
        if require_resolved_vehicle_ids:
            return _resp(403, {'error': 'vehicles must be a non-empty list of vehicleIds for this route.'})
        return None
    vehicle_id_to_fleet = resolve_vins_to_fleets(clean_vehicle_ids)
    unresolved = [v for v in clean_vehicle_ids if v not in vehicle_id_to_fleet]
    if unresolved:
        return _resp(404, {'error': f'Unknown vehicle(s): {unresolved}'})
    off_fleet = [v for v, f in vehicle_id_to_fleet.items() if f not in caller['user_fleet_ids']]
    if off_fleet:
        return _resp(403, {'error': f'Caller not authorized for fleet of vehicle(s): {off_fleet}'})
    return None


def _start_entry_authz_key(entry) -> Optional[str]:
    """The vehicle key `POST /start` must authorize for one `vehicles` entry, or None.

    `_start` keys a dict entry on `vehicleId`, falling back to `vin` when vehicleId is
    absent or empty, so the fleet check authorizes the same: `vehicleId or vin`. A bare
    string entry is its own key. Anything else (no usable key, a non-string key, a
    non-dict non-string entry) is None, which the /start dispatch refuses for non-admin
    callers (`_authorize_per_vin` drops Nones, so it would otherwise go unchecked).
    """
    if isinstance(entry, dict):
        key = entry.get("vehicleId") or entry.get("vin")
    else:
        key = entry
    return key if isinstance(key, str) and key else None


def _strip_internal_keys(body):
    """The request body without `_`-prefixed keys: those are internal to `_start` and friends.

    `_start` persisted `config.get("_agent_task_arn")` as the sim row's agentTaskArn on the MQTT
    Direct path, and `POST /stop/{id}` then stopped that task, so a caller could stop any fleet's
    agent; `_trip_vin_for` honoured a body `_vin`. No UI caller sends such a key. Security review
    p225 cycle 1 W1, issues/2026-12-11-sim-start-vin-only-entry-skips-fleet-check/.
    """
    if not isinstance(body, dict):
        return body
    return {k: v for k, v in body.items() if not (isinstance(k, str) and k.startswith("_"))}


def _driver_fleet_refusal(caller: dict, vehicle_ids, config) -> Optional[dict]:
    """403/400/503 when a non-admin's `driver_id` is not a driver of the requested cars' fleets.

    `_start` hands `driver_id` to the simulator (trip and safety events carry it) and the trip
    intent; `_agent_start` puts it in the FWE-only agent's vehicle config. It was checked only
    for format, so a fleet-scoped caller could attribute its own car's trips to another fleet's
    driver. The driver row's `fleetId` (cms-{stage}-storage-drivers, keyed driverId) must be the
    fleet of one of the authorized vehicles; a missing row or fleetId refuses, a failed read
    answers 503. Absent, empty or "None" means no driver (the routes then pick the assigned one).
    Security review p225 cycle 1 W2.
    """
    if caller.get("is_admin"):
        return None
    raw = (config or {}).get("driver_id") if isinstance(config, dict) else None
    if raw is not None and not isinstance(raw, str):
        return _resp(400, {"error": "driver_id must be a string."})
    driver_id = _intent_driver_id(config)
    if not driver_id:
        return None
    try:
        row = ddb.Table(f"cms-{STAGE}-storage-drivers").get_item(
            Key={"driverId": driver_id}, ProjectionExpression="fleetId").get("Item") or {}
        keys = [v for v in (vehicle_ids or []) if isinstance(v, str) and v]
        vehicle_fleets = set(resolve_vins_to_fleets(keys).values()) if keys else set()
    except Exception as e:
        print(f"⚠️ DRIVER-FLEET-UNVERIFIED: {driver_id!r}: {type(e).__name__}: {e}")
        return _resp(503, {"error": "could not verify the driver; retry."})
    driver_fleet = str(row.get("fleetId") or "").strip()
    if not driver_fleet or driver_fleet not in vehicle_fleets:
        print(f"⚠️ DRIVER-FLEET-REFUSED: driver {driver_id!r} (fleet {driver_fleet!r}) not in {sorted(vehicle_fleets)}")
        return _resp(403, {"error": "driver_id is not a driver of this vehicle's fleet."})
    return None


def _vin_mismatch_refusal(caller: dict, vehicle_id, vin) -> Optional[dict]:
    """403/400 when a `vin` sent next to an authorized `vehicleId` is not that car's VIN.

    `/start` and `/agent/start` authorize the `vehicleId`, but `_start` and `_agent_start`
    then use the request's separate `vin` field: the running-agent lookup and its
    ``stop_task`` ("Replaced by new agent start for {vin}"), the campaign coverage check,
    the MQTT Direct simulator's vehicle config, and (when the certificate row carries no
    VIN) the agent's identity. A fleet-scoped caller could therefore pair its own
    `vehicleId` with another fleet's VIN. Issue
    issues/2026-12-11-sim-start-vin-only-entry-skips-fleet-check/ (the vin-next-to-
    vehicleId part).

    The VIN must equal the registry VIN of the authorized vehicleId, or the vehicleId
    itself when the row carries no VIN (the routes default an absent VIN to the
    vehicleId). A failed or empty read compares against the vehicleId, so it refuses
    any other VIN: fail closed. Admin callers bypass, as they bypass the fleet check.
    Returns None when there is nothing to refuse (no `vin`, or no `vehicleId`, which the
    callers' own checks handle).
    """
    if caller.get("is_admin"):
        return None
    if vin is None or vin == "" or not vehicle_id:
        return None
    if not isinstance(vin, str):
        return _resp(400, {"error": "vin must be a string."})
    expected = _vehicle_vin(vehicle_id) or vehicle_id
    if vin != expected:
        print(f"⚠️ VIN-MISMATCH-REFUSED: vin {vin!r} is not the VIN of vehicleId {vehicle_id!r}")
        return _resp(403, {"error": "vin does not belong to the vehicleId in the request."})
    return None


def _filter_to_caller_fleets(caller: dict, rows: list, row_to_vehicle_ids_fn) -> list:
    """Filter a list of rows to those whose vehicles belong to the caller's fleets.

    Used by /list (/campaigns and /drivers filter inline).
    Admin callers receive the full list unmodified.
    Non-admin callers receive only rows whose vehicleIds resolve to their fleet(s).

    `row_to_vehicle_ids_fn(row) -> list[str]` extracts the vehicleIds from a
    single row. Despite the historical parameter/callback name ("vin"), the
    fleet-membership check underneath (`resolve_vins_to_fleets`) resolves
    vehicleIds, not VINs — see
    issues/2026-09-18-fleet-membership-resolves-vehicleid-not-vin/.
    """
    if caller['is_admin']:
        return rows
    if not caller['user_fleet_ids']:
        return []
    # Resolve each distinct vehicleId once: /list passes every row in the table
    # (issues/2026-12-23-sim-list-misses-running-runs/), and many rows share a car.
    ids_by_row = [row_to_vehicle_ids_fn(row) for row in rows]
    distinct = list(dict.fromkeys(v for ids in ids_by_row for v in (ids or [])))
    resolved = resolve_vins_to_fleets(distinct) if distinct else {}
    result = []
    for row, vehicle_ids in zip(rows, ids_by_row):
        if not vehicle_ids:
            continue
        vehicle_id_to_fleet = {v: resolved[v] for v in vehicle_ids if v in resolved}
        if not vehicle_id_to_fleet:
            continue  # unresolvable row — fail-closed for non-admin
        if all(f in caller['user_fleet_ids'] for f in vehicle_id_to_fleet.values()):
            result.append(row)
    return result

# ── End authorization helpers ─────────────────────────────────────────────────


def handler(event, context):
    try:
        return _handle(event)
    except Exception as e:
        print(f"Unhandled error: {e}")
        return _resp(500, {"error": str(e)})


def _handle(event):
    path = event.get("path", "")
    method = event.get("httpMethod", "")

    if method == "OPTIONS":
        return _resp(200, {})

    if path.endswith("/health"):
        return _resp(200, {"status": "healthy", "timestamp": datetime.now(timezone.utc).isoformat()})

    # ── Identity extraction — once at dispatch entry per spec § R1 ────────────
    # All routes below this point share the same caller dict.  OPTIONS and
    # /health are unauthenticated and are handled above.
    caller = _extract_caller(event)

    if path.endswith("/agent/start") and method == "POST":
        config = _strip_internal_keys(json.loads(event.get("body", "{}")))
        # Fleet-membership check is keyed on vehicleId, not vin — see
        # issues/2026-09-18-fleet-membership-resolves-vehicleid-not-vin/.
        denied = _authorize_per_vin(caller, [config.get("vehicleId")], write_route=True,
                                    allow_connected_services=True,
                                    require_resolved_vehicle_ids=True)
        if denied:
            return denied
        # The separate `vin` field must be the authorized car's VIN (_agent_start stops
        # the agent running for that VIN). issues/2026-12-11-sim-start-vin-only-entry-skips-fleet-check/.
        denied = (_vin_mismatch_refusal(caller, config.get("vehicleId"), config.get("vin"))
                  or _driver_fleet_refusal(caller, [config.get("vehicleId")], config))
        if denied:
            return denied
        # Classification gate — issues/2026-09-18-start-agent-button-shown-
        # for-offboard-vehicles/. Deny on both False (confirmed Offboard)
        # and None (unresolvable/unclassifiable) — fail closed, same
        # direction _cs_resolve_vin_to_vehicle_id() and this route's own
        # fleet-membership check already take on an unresolvable input.
        if _vehicle_is_onboard(config.get("vehicleId")) is not True:
            return _resp(403, {
                "error": "Starting the onboard FWE agent is only available "
                         "for vehicles classified Onboard.",
            })
        return _agent_start(config, started_by=START_AGENT_STARTED_BY)

    if path.endswith("/agent/stop") and method == "POST":
        stop_config = json.loads(event.get("body", "{}"))
        # Two scopes, two gates. A vehicle-scoped stop is a per-vehicle write and
        # is available to a connected-services caller on the allowlisted fleet; the
        # untargeted form stops EVERY agent task in the cluster and stays
        # admin-only. require_resolved_vehicle_ids=True because this route is
        # single-phase — there is no downstream re-check, so admitting on an
        # unresolvable target would mean no fleet check ran at all.
        # See issues/2026-09-23-agent-routes-do-not-authorize-connected-services-callers/.
        if stop_config.get("vehicleId"):
            denied = _authorize_per_vin(caller, [stop_config.get("vehicleId")],
                                        write_route=True,
                                        allow_connected_services=True,
                                        require_resolved_vehicle_ids=True)
        else:
            denied = _authorize_admin_only(caller)
        if denied:
            return denied
        return _agent_stop(stop_config)

    if path.endswith("/agent/status") and method == "GET":
        # Connected-services callers are admitted here but SCOPED. The
        # unrestricted response enumerates every running agent's VIN across every
        # fleet; a CS caller is confined to one fleet everywhere else in this API,
        # so returning the full list would trade a 403 for a cross-fleet leak.
        # Admin/operator/viewer keep the unrestricted view.
        denied = _authorize_authenticated(caller, allow_connected_services=True)
        if denied:
            return denied
        cs_scoped = (
            'connected-services' in caller['user_groups']
            and not caller['is_admin']
            and not caller['is_operator']
            and not caller['is_viewer']
        )
        return _agent_status(restrict_to_fleets=CS_ALLOWED_FLEET_IDS if cs_scoped else None)

    if "/agent/logs/" in path and method == "GET":
        vin = path.split("/agent/logs/")[-1].split("?")[0]
        # The route is keyed by VIN but fleet membership resolves on vehicleId —
        # a VIN never matches the vehicleId-keyed index, so authorizing on the raw
        # VIN would 404 every caller. Resolve first, then authorize on the
        # vehicleId. An unresolvable VIN yields [] which, with
        # require_resolved_vehicle_ids=True, denies rather than admits.
        # See issues/2026-09-18-fleet-membership-resolves-vehicleid-not-vin/.
        logs_vehicle_id = _resolve_vin_to_vehicle_id(vin)
        denied = _authorize_per_vin(caller,
                                    [logs_vehicle_id] if logs_vehicle_id else [],
                                    allow_connected_services=True,
                                    require_resolved_vehicle_ids=True)
        if denied:
            return denied
        return _agent_logs(vin)

    # NOTE on the `vehicles` payload shape, for the /start route below.
    # It arrives in two shapes from two different UI callers, and this boundary
    # must tolerate both:
    #   FleetSimulationPanel.tsx  -> [{"vin": ..., "vehicleId": ...}, ...]
    #   TripSimulatorModal.tsx    -> ["VIN", ...]   (bare strings)
    # The original extraction was `v.get("vin") or v`, which cannot work: Python
    # evaluates `.get()` before the `or`, so a str element raised
    # `'str' object has no attribute 'get'` and every Trip Simulator run 500'd.
    # See issues/2026-09-01-trip-simulator-str-has-no-attribute-get/.
    # Keep the extraction and the _authorize_per_vin call tight together —
    # TestAuthzSourceInvariants::test_route_coverage_invariant requires an
    # _authorize_* call within 10 lines of each route dispatch.
    if path.endswith("/start") and method == "POST":
        config = _strip_internal_keys(json.loads(event.get("body", "{}")))
        vehicles = config.get("vehicles", [])
        # Fleet-membership checks are keyed on vehicleId, NOT vin — see
        # issues/2026-09-18-fleet-membership-resolves-vehicleid-not-vin/.
        # cms-{stage}-storage-fleet-enrollment's vehicleId-index has no `vin`
        # attribute at all; passing a VIN here silently fails the fleet check
        # for the ~21 of 69 staging vehicles where vehicleId != vin (a
        # platform-admin caller never notices — _authorize_per_vin short-
        # circuits on is_admin before this list is ever used).
        # Authorize the key `_start` actually uses for each entry (vehicleId, else vin);
        # a vin-only entry used to be dropped here and never checked. See
        # issues/2026-12-11-sim-start-vin-only-entry-skips-fleet-check/.
        vehicle_ids_for_authz = [
            _start_entry_authz_key(v) for v in vehicles
        ] if isinstance(vehicles, list) else []
        denied = _authorize_per_vin(caller, vehicle_ids_for_authz, write_route=True, allow_connected_services=True, require_resolved_vehicle_ids=True)
        if denied:
            return denied
        if not caller['is_admin'] and None in vehicle_ids_for_authz:
            return _resp(400, {"error": "each vehicles entry needs a vehicleId or vin string."})
        # A `vin` next to the authorized `vehicleId` must be that car's VIN: _start uses
        # the vin for the running-agent lookup, campaign coverage and the simulator config.
        for v in vehicles if isinstance(vehicles, list) else []:
            if isinstance(v, dict):
                denied = _vin_mismatch_refusal(caller, v.get("vehicleId"), v.get("vin"))
                if denied:
                    return denied
        denied = _driver_fleet_refusal(caller, vehicle_ids_for_authz, config)
        if denied:
            return denied
        return _start(config, caller=caller)

    if "/stop/" in path and method == "POST":
        sim_id = path.split("/stop/")[-1]
        # Early deny: check group membership + viewer exclusion before reading SIM_TABLE.
        # _authorize_per_vin with empty vins returns None for admin/operator-with-fleet,
        # 403 for driver-self, viewer (write_route), groupless, or no-fleet-ids.
        # Invariant: for a CS caller the fleet check fires only on the SECOND call
        # (below), and only when sim_vins is non-empty (require_resolved_vehicle_ids=True).
        # This pre-check intentionally passes [] — it screens out unauthorized groups
        # before we pay the cost of reading SIM_TABLE.
        pre_check = _authorize_per_vin(caller, [], write_route=True, allow_connected_services=True)
        if pre_check:
            return pre_check
        # Read sim row to extract VINs for per-fleet authorization; 404 if nonexistent.
        sim_raw = SIM_TABLE.get_item(Key={"simulationId": sim_id})
        sim_item = sim_raw.get("Item") if isinstance(sim_raw, dict) else None
        if not sim_item or not isinstance(sim_item, dict):
            return _resp(404, {"error": f"Simulation {sim_id} not found."})
        try:
            sim_config = json.loads(sim_item.get("config", "{}") or "{}")
        except (TypeError, ValueError):
            sim_config = {}
        sim_vehicles = sim_config.get("vehicles", [])
        # T7.5a: resolve_vins_to_fleets queries vehicleId-index on vehicleId.
        # Persisted sim rows carry {"vehicleId": ..., "vin": ...}; use vehicleId
        # when present, fall back to vin for legacy rows that carry only one key.
        sim_vins = [
            v.get("vehicleId") or v.get("vin")
            for v in sim_vehicles
            if isinstance(v, dict) and (v.get("vehicleId") or v.get("vin"))
        ]
        denied = _authorize_per_vin(caller, sim_vins, write_route=True, allow_connected_services=True, require_resolved_vehicle_ids=True)
        if denied:
            return denied
        return _stop(sim_id)

    if "/status/" in path and method == "GET":
        sim_id = path.split("/status/")[-1]
        # Early deny: check group membership before reading SIM_TABLE.
        # Invariant: for a CS caller the fleet check fires only on the SECOND call
        # (below), and only when sim_vins is non-empty (require_resolved_vehicle_ids=True).
        # This pre-check intentionally passes [] — it screens out unauthorized groups
        # before we pay the cost of reading SIM_TABLE.
        pre_check = _authorize_per_vin(caller, [], allow_connected_services=True)
        if pre_check:
            return pre_check
        # Read sim row to extract VINs for per-fleet authorization; 404 if nonexistent.
        sim_raw = SIM_TABLE.get_item(Key={"simulationId": sim_id})
        sim_item = sim_raw.get("Item") if isinstance(sim_raw, dict) else None
        if not sim_item or not isinstance(sim_item, dict):
            return _resp(404, {"error": f"Simulation {sim_id} not found."})
        try:
            sim_config = json.loads(sim_item.get("config", "{}") or "{}")
        except (TypeError, ValueError):
            sim_config = {}
        sim_vehicles = sim_config.get("vehicles", [])
        # T7.5a: same vehicleId-first extraction as /stop (see above).
        sim_vins = [
            v.get("vehicleId") or v.get("vin")
            for v in sim_vehicles
            if isinstance(v, dict) and (v.get("vehicleId") or v.get("vin"))
        ]
        denied = _authorize_per_vin(caller, sim_vins, allow_connected_services=True, require_resolved_vehicle_ids=True)
        if denied:
            return denied
        return _status(sim_id, caller=caller)

    if path.endswith("/list"):
        denied = _authorize_listing(caller)
        if denied:
            return denied
        # Non-admins: filter to the caller's fleets first, then cap the
        # history, so other fleets' newer runs can't push theirs out.
        list_resp = _list(caller=caller, cap=caller["is_admin"])
        if not caller["is_admin"] and list_resp.get("statusCode") == 200:
            body = json.loads(list_resp["body"])
            sims = body.get("simulations", [])
            def _sim_to_vehicle_ids(sim):
                # Fleet-membership check is keyed on vehicleId, not vin — see
                # issues/2026-09-18-fleet-membership-resolves-vehicleid-not-vin/.
                vehicles = sim.get("config", {}).get("vehicles", [])
                if isinstance(vehicles, list):
                    return [v.get("vehicleId") for v in vehicles if isinstance(v, dict) and v.get("vehicleId")]
                return []
            filtered = _cap_list_history(
                _filter_to_caller_fleets(caller, sims, _sim_to_vehicle_ids))
            body["simulations"] = filtered
            body["count"] = len(filtered)
            list_resp = _resp(200, body)
        return list_resp

    if path.endswith("/drivers"):
        denied = _authorize_listing(caller)
        if denied:
            return denied
        drivers_resp = _drivers()
        if not caller["is_admin"] and drivers_resp.get("statusCode") == 200:
            body = json.loads(drivers_resp["body"])
            drivers = body.get("drivers", [])
            # Filter drivers to those assigned to the caller's fleets.
            # Drivers with no fleetId visible to the caller are excluded.
            def _driver_to_fleets(driver):
                fleet_id = driver.get("fleetId") or driver.get("fleet_id") or ""
                return [fleet_id] if fleet_id else []
            if caller["user_fleet_ids"]:
                filtered = [
                    d for d in drivers
                    if any(
                        fid in caller["user_fleet_ids"]
                        for fid in _driver_to_fleets(d)
                    )
                ]
            else:
                filtered = []
            body["drivers"] = filtered
            body["count"] = len(filtered)
            drivers_resp = _resp(200, body)
        return drivers_resp

    if path.endswith("/presets"):
        denied = _authorize_authenticated(caller)
        if denied:
            return denied
        return _presets()

    if path.endswith("/discover-iot-endpoint"):
        denied = _authorize_authenticated(caller)
        if denied:
            return denied
        return _discover_iot()

    if path.endswith("/campaigns") and method == "GET":
        denied = _authorize_listing(caller)
        if denied:
            return denied
        campaigns_resp = _campaigns()
        if not caller["is_admin"] and campaigns_resp.get("statusCode") == 200:
            body = json.loads(campaigns_resp["body"])
            campaigns = body.get("campaigns", {})
            # campaigns is a dict keyed by vin/broadcast; filter to caller fleets.
            #
            # Two target types arrive here:
            #   fleet: entries carry fleet_id (set by _campaigns()); scope them
            #           by checking fleet_id directly — no extra DB call needed.
            #   vehicle: entries carry only the VIN; resolve VIN → vehicleId via
            #           the vehicles table's vin-index GSI (one Query per VIN,
            #           not a full-table scan per VIN), then feed vehicleIds to
            #           resolve_vins_to_fleets (vehicleId-index GSI).
            #           Passing VINs directly to resolve_vins_to_fleets is
            #           wrong: the table has no vin attribute
            #           (see services/connectors/oem1/_lib/fleet_membership.py).
            if caller["user_fleet_ids"] and isinstance(campaigns, dict):
                # Collect VINs for vehicle: entries only
                vehicle_vins = [
                    k for k, v in campaigns.items()
                    if k != "_broadcast" and v.get("target") != "fleet"
                ]
                # Resolve each VIN → vehicleId so resolve_vins_to_fleets can
                # look them up on the vehicleId-index GSI.
                vin_to_vehicle_id = _resolve_vins_to_vehicle_ids(vehicle_vins)
                vehicle_id_to_fleet = (
                    resolve_vins_to_fleets(list(vin_to_vehicle_id.values()))
                    if vin_to_vehicle_id else {}
                )
                # Build VIN → fleetId for vehicle: entries (via vehicleId hop)
                vin_to_fleet = {
                    vin: vehicle_id_to_fleet[vid]
                    for vin, vid in vin_to_vehicle_id.items()
                    if vid in vehicle_id_to_fleet
                }

                filtered = {}
                for k, v in campaigns.items():
                    if k == "_broadcast":
                        filtered[k] = v
                    elif v.get("target") == "fleet":
                        # fleet: entries carry fleet_id; scope without a DB round-trip.
                        if v.get("fleet_id") in caller["user_fleet_ids"]:
                            filtered[k] = v
                    else:
                        # vehicle: entry — admission via resolved fleet membership.
                        if vin_to_fleet.get(k) in caller["user_fleet_ids"]:
                            filtered[k] = v
                body["campaigns"] = filtered
                campaigns_resp = _resp(200, body)
            else:
                body["campaigns"] = {}
                campaigns_resp = _resp(200, body)
        return campaigns_resp

    # ── Fault injection routes ────────────────────────────────────────────
    # PUT/GET /api/simulation/vehicle/{vehicleId}/faults
    # Retrofitted per spec § R2 + Constraints 2 (Group 3.3) and fully
    # completed per Task 3.5.1:
    #   - Removed the fail-open `or not _user_groups` (closed in Group 3.3).
    #   - Removed the per-faults-only auth helper (no dead code per Task 3.5.1).
    #   - Added _resolve_vehicle_id_to_vin: vehicleId → VIN lookup so
    #     _authorize_per_vin can enforce per-fleet scoping on this route.
    #   - Returns 404 (before authz check) if vehicle_id resolves to no VIN.
    #   - GET /faults: authenticated callers (operator/viewer/admin) who
    #     belong to the vehicle's fleet are admitted; driver-self 403;
    #     groupless 403.
    if "/vehicle/" in path and path.endswith("/faults"):
        vehicle_id = path.split("/vehicle/")[-1].split("/faults")[0]
        # Resolve vehicleId → VIN for per-fleet authorization.
        # 404 before the authz check if vehicleId is unknown.
        resolved_vin = _resolve_vehicle_id_to_vin(vehicle_id)
        if resolved_vin is None:
            return _resp(404, {"error": f"Vehicle {vehicle_id!r} not found."})
        if method == "PUT":
            # Fault injection is per-fleet: deny driver-self, viewer (write_route=True),
            # groupless, and operators whose fleet does not include the vehicle's fleet.
            denied = _authorize_per_vin(caller, [resolved_vin], write_route=True)
            if denied:
                return denied
            body = json.loads(event.get("body") or "{}")
            return _set_faults(vehicle_id, body, caller["user_email"])
        if method == "GET":
            # GET /faults is a read — viewer admitted if in fleet.
            denied = _authorize_per_vin(caller, [resolved_vin])
            if denied:
                return denied
            return _get_faults(vehicle_id)

    # T5.1: Admin routes for realistic-bus settings
    # Placed before the catch-all; no existing arm's endswith/in test matches
    # /realistic-bus. _authorize_admin_only within 2 lines (invariant requires ≤10).
    if path.endswith("/realistic-bus"):
        denied = _authorize_admin_only(caller)
        if denied:
            return denied
        if method == "GET":
            return _get_realistic_bus_admin()
        if method == "PUT":
            return _put_realistic_bus_admin(event, caller)
        return _resp(405, {"error": "Method not allowed"})

    return _resp(404, {"error": f"Unknown route: {method} {path}"})


from decimal import Decimal as _Decimal


def _to_ddb_num(v) -> "_Decimal | None":
    """Convert a Python number to DynamoDB-safe Decimal.

    boto3's DynamoDB resource rejects Python floats with
    ``TypeError: Float types are not supported``. Values from DynamoDB are
    already Decimal; values from a JSON request body or config dict may be
    float. Converting via ``str`` avoids float-to-Decimal precision surprises.
    Returns None unchanged (written as DDB null).
    """
    if v is None:
        return None
    if isinstance(v, _Decimal):
        return v
    return _Decimal(str(v))


def _to_ddb_map(d: dict) -> dict:
    """Recursively convert float values in a dict/list to Decimal."""
    if isinstance(d, dict):
        return {k: _to_ddb_map(v) for k, v in d.items()}
    if isinstance(d, list):
        return [_to_ddb_map(v) for v in d]
    if isinstance(d, float):
        return _Decimal(str(d))
    return d


def _parse_extra_args_value(extra_args: list, flag: str):
    """Return the value after *flag* in *extra_args*, or None if absent."""
    for i, arg in enumerate(extra_args):
        if arg == flag and i + 1 < len(extra_args):
            return extra_args[i + 1]
    return None


def _merge_live_tier_intent_fields(live_tier: dict, config: dict) -> None:
    """Extract per-drive routing/maintenance fields from live_tier and merge into config.

    The live-tier dispatcher passes these as argv flags in extra_args for the
    fresh-task path.  We extract them so the warm-agent intent path also carries
    them: cityLat/cityLng (GPS coordinates), chargePlan (charge-stop list),
    randomMaintenanceRate (0 for live cars), progressiveDegradation (False).
    """
    import json as _json
    extra_args = live_tier.get("extra_args") or []

    lat = _parse_extra_args_value(extra_args, "--city-lat")
    lng = _parse_extra_args_value(extra_args, "--city-lng")
    if lat is not None:
        config.setdefault("cityLat", lat)
    if lng is not None:
        config.setdefault("cityLng", lng)

    charge_plan_str = _parse_extra_args_value(extra_args, "--charge-plan")
    if charge_plan_str is not None:
        try:
            config.setdefault("chargePlan", _json.loads(charge_plan_str))
        except Exception:
            pass

    rmr = _parse_extra_args_value(extra_args, "--random-maintenance-rate")
    if rmr is not None:
        try:
            config.setdefault("randomMaintenanceRate", float(rmr))
        except Exception:
            pass
    else:
        config.setdefault("randomMaintenanceRate", 0)

    if "--no-progressive-degradation" in extra_args:
        config.setdefault("progressiveDegradation", False)
    else:
        config.setdefault("progressiveDegradation", True)


def _write_trip_intent_num(v, name: str, *,
                            min_v: float = None, max_v: float = None,
                            exclusive_min: bool = False) -> "_Decimal | None":
    """Validate and convert a numeric intent field to DDB-safe Decimal.

    Raises ``ValueError(f"{name}: {v} out of range [{min_v}, {max_v}]")``
    if bounds are violated. None input returns None (absent = container default).
    NaN and infinity are always refused.
    """
    if v is None:
        return None
    try:
        fv = float(v)
    except (TypeError, ValueError) as exc:
        raise ValueError(f"{name}: cannot convert {v!r} to number: {exc}") from exc
    import math as _math
    if not _math.isfinite(fv):
        raise ValueError(f"{name}: {fv} is not a finite number (NaN/inf not allowed)")
    if min_v is not None:
        if exclusive_min:
            if fv <= min_v:
                raise ValueError(f"{name}: {fv} must be > {min_v}")
        else:
            if fv < min_v:
                raise ValueError(f"{name}: {fv} must be >= {min_v}")
    if max_v is not None and fv > max_v:
        raise ValueError(f"{name}: {fv} must be <= {max_v}")
    return _Decimal(str(fv))


def _write_trip_intent_tread(v) -> "dict | None":
    """Convert a startTreadMm dict to DDB-safe form."""
    if not v or not isinstance(v, dict):
        return None
    result = {}
    for corner in ("FL", "FR", "RL", "RR"):
        cv = v.get(corner)
        if cv is not None:
            result[corner] = _to_ddb_num(cv)
    return result or None


def _write_trip_intent_charge_plan(v) -> "list | None":
    """Convert a chargePlan list-of-dicts to DDB-safe form."""
    if not v:
        return None
    if isinstance(v, str):
        import json as _json
        try:
            v = _json.loads(v)
        except Exception:
            return None
    if not isinstance(v, list):
        return None
    return [_to_ddb_map(entry) for entry in v] or None


def _derive_scenario_seed(config: dict, sim_id: str) -> int:
    """Return the scenario RNG seed from config or derive it from sim_id.

    When ``config["scenario_seed"]`` is absent or None, the seed is derived
    deterministically from the simulation ID so that rerunning the same ID
    replays the same drive:

        ``int(sha256(sim_id).hexdigest()[:8], 16) & 0x7fffffff``

    Validation (the seed is an int in [0, 2147483647], not bool) is done in
    ``_start`` before this is called; here we trust the value.
    """
    raw = config.get("scenario_seed")
    if raw is None:
        return int(hashlib.sha256(sim_id.encode()).hexdigest()[:8], 16) & 0x7fffffff
    return int(raw)


#: The simulator's `--force-safety-event` argparse choices
#: (realtime_telemetry_simulator.py main(); PresenceLoop._FORCE_SAFETY_EVENT_CHOICES
#: holds the same list for the trip intent). A Lambda zip and a container image share
#: no module, so each side names them; test_force_safety_event_parity.py pins all three.
_FORCE_SAFETY_EVENT_CHOICES = (
    "hard_braking", "collision_avoidance", "seatbelt_violation", "phone_usage",
    "harsh_cornering",
)


def _force_safety_event_value(config) -> "str | None":
    """The run's `force_safety_event`, or None when unset.

    Same "set" test as the argv builder's `--force-safety-event`: None, "None",
    "none", "" (and any falsy value) add no flag there, so they are unset here too.
    """
    v = config.get("force_safety_event")
    if not v or v in ("None", "none", ""):
        return None
    return v


def _write_trip_intent_force_safety_event(config) -> str:
    """`forceSafetyEvent` for a trip intent: the validated value, or "" when unset.

    An unknown value raises ValueError (a 400 at the caller): the trip task's argparse
    would refuse it, so the sidecar must not quietly drive a plain trip instead.
    """
    v = _force_safety_event_value(config)
    if v is None:
        return ""
    if v not in _FORCE_SAFETY_EVENT_CHOICES:
        raise ValueError(f"force_safety_event: {str(v)[:60]!r} is not one of "
                         f"{list(_FORCE_SAFETY_EVENT_CHOICES)}")
    return v


def _single_sim_process_on() -> bool:
    """`FWE_SINGLE_SIM_PROCESS` (spec D8), read per call; default off.

    On: a fresh FWE run never starts a separate `fwe-simulator` trip task.
    """
    return os.environ.get("FWE_SINGLE_SIM_PROCESS", "").strip().lower() in (
        "1", "true", "on", "yes")


def _intent_driver_id(config) -> str:
    """The run's driverId from `config["driver_id"]`, or "" when none resolved."""
    raw = (config or {}).get("driver_id")
    if raw is None:
        return ""
    s = str(raw).strip()
    return "" if s in ("", "None", "none") else s


def _config_safety_rate(config):
    """The run's asked safety rate: camelCase `safetyRate`, else snake_case `safety_rate`.

    camelCase wins when both are set (as in `_sidecar_trip_config`). None when neither is.
    """
    camel = config.get("safetyRate")
    return camel if camel is not None else config.get("safety_rate")


def _write_trip_intent(vehicle_id: str, sim_id: str, trips_count: int,
                       agent_task_arn: str, config: dict,
                       uds_dtc_map_json: str = "",
                       realistic_bus_until_ms=None) -> None:
    """Write a trip-intent record to the vehicle's DDB item.

    The presence loop running inside the vehicle-ecu sidecar polls its own
    vehicle's item on each idle tick.  On finding a ``tripIntent`` attribute
    it performs a conditional remove (prevents double-trigger) and starts the
    trip phase.

    Intent record shape (written as a map attribute on the vehicles item).
    **Grouped and enforced by ``scripts/check_trip_intent_contract.py``**, which
    fails the build if a key is added here without a reader in
    ``realtime_telemetry_simulator.py``:

    Consumed by the presence loop today:
    {
        "simulationId":  str,   -- used for SIM_TABLE correlation
        "tripsCount":    int,   -- how many trips the presence loop should run
        "uds_dtc_map":   str,   -- JSON UDS map (same long form as the fresh-launch
                                   UDS_DTC_MAP env var) of the codes this run's
                                   maintenance scenarios raise; "" = none. The
                                   presence loop serves them on the bus for this
                                   trip only (issues/2026-10-19-reuse-path-sim-dtc-
                                   never-on-bus/).
        "driverId":      str,   -- optional; the run's driver, written only when one
                                   resolves. The sidecar seeds the trip's driver from
                                   it instead of a drivers Scan (spec 2026-12-10 D10).
    }

    Per-trip parameters — WRITTEN BUT NOT YET READ (see the comment at the write site,
    and issues/2026-09-20-trip-intent-reuse-path-ignores-city-route-length-scenarios/).
    **Note the absent-input sentinels: these are NOT the argv defaults.** An omitted
    parameter is written as ``""`` / ``0``, whereas the fresh-launch argv path defaults to
    ``seattle`` / ``20``. A reader must map the sentinel to "absent" BEFORE clamping —
    ``max(5, min(60, 0))`` is 5, not 20:
    {
        "city":                 str,        -- target city; "" means absent
        "routeLength":          int,        -- GPS points per trip; 0 means absent.
                                               Effective range when present: [5, 60]
        "safetyScenarios":      list[str],  -- safety event ids to force; [] means none
        "maintenanceScenarios": list[str],  -- maintenance conditions to force; [] means none
        "forceSafetyEvent":     str,        -- optional; the trip task's --force-safety-event, written only when set
    }

    Write-only by design; no reader is expected:
    {
        "requestedAt":   str,   -- ISO-8601 UTC; for observability + TTL reasoning
        "agentTaskArn":  str,   -- ARN of the vehicle-ecu/fwe-agent task that owns
                                   this vehicle; written for observability and future
                                   anti-misrouting logic (not currently validated by
                                   the presence loop — per-vehicle DDB scoping bounds
                                   the impact of a misrouted intent to the vehicle's
                                   own presence loop)
    }

    Authentication: the Lambda uses its own execution role; the presence loop
    uses the ECS task role.  Both have DDB access on ``{prefix}-storage-*``.
    Neither is a device certificate, so neither route is gated by the
    unscoped ``cms/*`` IoT device policy.

    See decisions.md AMENDMENT (2026-08-04) for why DDB was chosen over the
    MQTT control topic despite both policies permitting it.
    """
    from decimal import Decimal as _Decimal  # noqa: PLC0415 — localised to avoid module-level dep
    vehicles_table = ddb.Table(f"cms-{STAGE}-storage-vehicles")
    now_ts = datetime.now(timezone.utc).isoformat()
    intent = {
                "simulationId": sim_id,
                "tripsCount": trips_count,
                "requestedAt": now_ts,
                "agentTaskArn": agent_task_arn,
                # Per-trip parameters — all now have readers in PresenceLoop._resolve_trip_overrides.
                # Sentinel convention: "" / 0 mean absent (not the argv defaults);
                # a reader must check for these sentinels before any clamp.
                "city": config.get("city") or "",
                "routeLength": config.get("route_length") or 0,
                "safetyScenarios": config.get("safety_scenarios") or [],
                "maintenanceScenarios": config.get("maintenance_scenarios") or [],
                # The trip's fault codes. Fresh launches pass the same map as the
                # UDS_DTC_MAP env var; here the presence loop reads it from the
                # intent. Was always "", so DTC scenarios on a warm agent never
                # reached the bus (issues/2026-10-19-reuse-path-sim-dtc-never-on-bus/).
                "uds_dtc_map": uds_dtc_map_json or "",
                # === Start values and per-trip settings (spec § D4, task 5.4) ===
                # Optional; absent key / None value = container default (no override).
                # Written by the live-tier dispatcher (5.3) from the snapshot; manual
                # runs from the UI pass the same fields when the user sets them.
                # ALL NUMERIC VALUES ARE CONVERTED TO DECIMAL: boto3 DDB resource
                # rejects Python floats. Values from DynamoDB are already Decimal;
                # values from a JSON request body or config dict may be floats.
                # Bounds are validated before writing; out of range → ValueError raised
                # to caller (mapped to 400). Sentinel: None = absent = container default.
                # Either key: a run on a car whose agent already runs reaches here
                # without _sidecar_trip_config, so snake_case `safety_rate` (the
                # README's and argv's name) was dropped and the agent drove at its
                # default rate (issues/2026-12-15-warm-agent-drops-snake-safety-rate/).
                "safetyRate": _write_trip_intent_num(_config_safety_rate(config),
                                                     "safetyRate", min_v=0.0, max_v=1.0),
                "startSocPct": _write_trip_intent_num(config.get("startSocPct"),
                                                      "startSocPct", min_v=15.0, max_v=100.0),
                "startOdometerMi": _write_trip_intent_num(config.get("startOdometerMi"),
                                                          "startOdometerMi", min_v=0.0),
                "tripMiles": _write_trip_intent_num(config.get("tripMiles"),
                                                    "tripMiles", min_v=0.0, max_v=100.0,
                                                    exclusive_min=True),
                "startTreadMm": _write_trip_intent_tread(config.get("startTreadMm")),
                "minSocPct": _write_trip_intent_num(config.get("minSocPct"),
                                                    "minSocPct", min_v=15.0, max_v=100.0),
                "maxCoolantC": _write_trip_intent_num(config.get("maxCoolantC"),
                                                      "maxCoolantC"),
                "maxOilC": _write_trip_intent_num(config.get("maxOilC"), "maxOilC"),
                # === New per-drive routing and maintenance fields (spec S-C1) ===
                # cityLat / cityLng: the drive's GPS coordinates (from planner); the
                # sidecar routes from these rather than its container-startup city.
                "cityLat": _write_trip_intent_num(config.get("cityLat"), "cityLat",
                                                  min_v=-90.0, max_v=90.0),
                "cityLng": _write_trip_intent_num(config.get("cityLng"), "cityLng",
                                                  min_v=-180.0, max_v=180.0),
                # chargePlan: the plan item's chargeAfter map (list of charge-stop
                # dicts), or absent when no charge stop follows this drive.
                "chargePlan": _write_trip_intent_charge_plan(config.get("chargePlan")),
                # randomMaintenanceRate: 0 for live-tier drives (no synthetic faults
                # on a real car); the sidecar applies this to the generator.
                "randomMaintenanceRate": _write_trip_intent_num(
                    config.get("randomMaintenanceRate", 0), "randomMaintenanceRate",
                    min_v=0.0, max_v=1.0),
                # progressiveDegradation: False for live-tier drives so catalog
                # degradation events don't stack on a real car's tread/brake wear.
                "progressiveDegradation": bool(config.get("progressiveDegradation", False)),
                # === Scenario fields (spec D8, task T4.2) ===
                # scenario: name of the library scenario; "" means absent (sentinel,
                #   same convention as "city").
                # scenarioSeed: RNG seed for the motion model and event player.
                #   Written as a Decimal (DDB). Default derived from sim_id when not
                #   provided by the caller so reruns with the same id are deterministic.
                # NOTE: read by the sidecar since T5.2 landed.
                "scenario": config.get("scenario") or "",
                "scenarioSeed": _write_trip_intent_num(
                    _derive_scenario_seed(config, sim_id),
                    "scenarioSeed",
                    min_v=0.0,
                    max_v=2147483647.0,
                ),
    }
    # spec 2026-12-07-fwe-realistic-bus-switch D8: conditional key added after the
    # main literal so the checker can extract both the literal and the if-branch keys.
    if realistic_bus_until_ms is not None:
        intent["realisticBus"] = {"untilMs": _Decimal(str(realistic_bus_until_ms))}
    # spec 2026-12-10-one-cloud-connection-per-car D8: the run's forced safety event
    # (the trip task's --force-safety-event), validated against the simulator's argparse
    # choices (ValueError → 400, before the write). Written only when set, so a run
    # without one writes the same intent as before. A warm agent's run used to drop it
    # (R5 (a)).
    _fse = _write_trip_intent_force_safety_event(config)
    if _fse:
        intent["forceSafetyEvent"] = _fse
    # spec 2026-12-10-one-cloud-connection-per-car D10: the run's driver (the car's
    # assigned driver _start resolved, or the caller's driver_id), so the sidecar
    # never Scans the drivers table (FweCarTaskRole has no drivers Scan). Written
    # only when one resolves, so an intent without a driver is unchanged.
    _driver_id = _intent_driver_id(config)
    if _driver_id:
        intent["driverId"] = _driver_id
    vehicles_table.update_item(
        Key={"vehicleId": vehicle_id},
        UpdateExpression="SET tripIntent = :i",
        ExpressionAttributeValues={
            ":i": intent,
        },
    )
    print(f"✅ Trip intent written for {vehicle_id}: sim={sim_id}, trips={trips_count}")


def _parse_task_def_revision(arn_or_name) -> "int | None":
    """Return the integer revision from a task definition ARN or family:N string.

    Returns None if no revision is present (unparseable or absent ``:N`` suffix).
    """
    s = str(arn_or_name) if arn_or_name else ""
    if ":" in s:
        suffix = s.rsplit(":", 1)[-1]
        try:
            return int(suffix)
        except ValueError:
            pass
    return None


def _check_agent_revision_for_scenario(agent_task_arn) -> "dict | None":
    """Verify the warm agent's task-definition revision against FWE_TASK_DEF.

    Returns a 409 ``agent_restart_needed_for_scenario`` response dict when the
    agent is older than the deployed revision, when the revision cannot be
    parsed, or when the ECS describe call fails.  Returns None when the check
    passes (agent revision >= expected revision and task family matches).

    Uses ``ecs:DescribeTasks`` only — no ``ecs:DescribeTaskDefinition`` needed
    (spec D8, confirmed in docs/tech.md T1.1).
    """
    _fwe_task_def_raw = os.environ.get("FWE_TASK_DEF", "")
    expected_rev = _parse_task_def_revision(_fwe_task_def_raw)
    if expected_rev is None:
        # FWE_TASK_DEF carries no revision → cannot verify → fail closed
        return _resp(409, {
            "reason": "agent_restart_needed_for_scenario",
            "error": (
                "Cannot verify agent task-definition revision: FWE_TASK_DEF "
                "has no revision suffix. Restart the agent and retry."
            ),
        })
    try:
        resp = ecs.describe_tasks(cluster=CLUSTER, tasks=[agent_task_arn])
        tasks = resp.get("tasks", [])
        if not tasks:
            raise ValueError("task not found in describe response")
        agent_task_def_arn = tasks[0].get("taskDefinitionArn", "")
        agent_rev = _parse_task_def_revision(agent_task_def_arn)
    except Exception as exc:
        print(f"⚠ scenario revision check failed for {agent_task_arn}: {exc}")
        return _resp(409, {
            "reason": "agent_restart_needed_for_scenario",
            "error": (
                "Could not read agent task-definition revision. "
                "Restart the agent and retry."
            ),
        })
    # Compare task family first: a higher revision in a *different* fwe-agent
    # family (e.g. a sibling staging stack) must not pass (suggestion fix).
    expected_family = _task_family_name(_fwe_task_def_raw)
    agent_family = _task_family_name(agent_task_def_arn)
    if expected_family and agent_family != expected_family:
        return _resp(409, {
            "reason": "agent_restart_needed_for_scenario",
            "error": (
                f"Agent task family {agent_family!r} does not match the "
                f"expected family {expected_family!r}. "
                "Stop the agent and start a fresh run with the correct task definition."
            ),
        })
    if agent_rev is None or agent_rev < expected_rev:
        return _resp(409, {
            "reason": "agent_restart_needed_for_scenario",
            "error": (
                f"Agent task definition revision {agent_rev!r} is older than "
                f"the deployed revision {expected_rev} required for scenario "
                "intent support. Stop the agent and start a fresh run to get "
                "the new task definition."
            ),
        })
    return None


def _check_running_tasks(vin, *, strict=False):
    """Return task ARN of the FWE *agent* task currently running for this VIN.

    Returns None if no agent task matches. Simulator tasks for the same VIN
    are intentionally ignored — callers (notably _start) want the persistent
    agent's task ARN so they can read its CAN_BUS0 binding, not an in-flight
    simulator's overrides which may carry a stale value from a previous run.

    Filter rationale (issues/2026-05-29-cms-sim-fwe-lifecycle-and-lookup-hardening):
    iteration order over describe_tasks() is non-deterministic. Without the
    'fwe-agent' family scope, a recently-started simulator task whose
    VEHICLE_NAME matches the VIN can be returned ahead of the actual agent.
    Downstream code then misroutes by reading the simulator's CAN_BUS0.

    B-W2: pages through all running tasks via nextToken so agents on page 2+
    are not missed when the cluster exceeds 100 tasks.  Describes in chunks of
    ≤ 100 (ECS API limit).  strict=False (default) swallows errors and returns
    None — existing callers are unchanged.  strict=True re-raises so the caller
    can return a retryable error instead of silently starting a duplicate agent.

    An empty or non-string `vin` matches nothing: the VEHICLE_NAME test is a prefix match, and
    every name starts with "" (issues/2026-12-11-sim-start-vin-only-entry-skips-fleet-check/,
    review p225 cycle 1 W1).
    """
    if not isinstance(vin, str) or not vin:
        return None
    try:
        # Page through all running task ARNs.
        all_arns: list = []
        list_kwargs: dict = {"cluster": CLUSTER}
        while True:
            resp = ecs.list_tasks(**list_kwargs)
            all_arns.extend(resp.get("taskArns", []))
            next_token = resp.get("nextToken")
            if not next_token:
                break
            list_kwargs["nextToken"] = next_token

        if not all_arns:
            return None

        # Describe in chunks of ≤ 100 (ECS DescribeTasks API limit).
        tasks: list = []
        for i in range(0, len(all_arns), 100):
            chunk = all_arns[i : i + 100]
            tasks.extend(
                ecs.describe_tasks(cluster=CLUSTER, tasks=chunk).get("tasks", [])
            )

        for t in tasks:
            # Scope strictly to FWE agent tasks. The substring match is robust
            # across stage prefixes (cms-staging-fwe-agent, cms-prod-fwe-agent)
            # and across task-definition revisions (...:N).
            if "fwe-agent" not in t.get("taskDefinitionArn", ""):
                continue
            if t["lastStatus"] in ("RUNNING", "PENDING", "PROVISIONING"):
                for c in t.get("overrides", {}).get("containerOverrides", []):
                    for env in c.get("environment", []):
                        if env.get("name") == "VEHICLE_NAME" and env.get("value", "").startswith(vin):
                            return t["taskArn"]
    except Exception:
        if strict:
            raise
        pass
    return None


def _has_running_tasks(ci_arn: str) -> bool:
    """Return True if the container instance has any RUNNING or PENDING tasks.

    Pages through all results (desiredStatus=RUNNING includes PENDING).
    Raises on ECS errors — caller must handle (fail closed).

    Used by _agent_start to guard the host reboot: do not reboot an instance
    that is running active ECS tasks (issue 2026-10-30-dispatcher-host-reboot).
    """
    kwargs: dict = {"cluster": CLUSTER, "containerInstance": ci_arn, "desiredStatus": "RUNNING"}
    while True:
        resp = ecs.list_tasks(**kwargs)
        if resp.get("taskArns"):
            return True
        next_token = resp.get("nextToken")
        if not next_token:
            return False
        kwargs["nextToken"] = next_token


def _resolve_agent_ec2_instance_id(task_arn):
    """Return the EC2 instance id hosting the given ECS task, or None on any failure.

    Flow: ecs.describe_tasks → containerInstanceArn →
          ecs.describe_container_instances → ec2InstanceId.

    Returns None (not raises) so the caller can fall back gracefully per WS4 spec.
    """
    try:
        tasks = ecs.describe_tasks(cluster=CLUSTER, tasks=[task_arn]).get("tasks", [])
        if not tasks:
            return None
        ci_arn = tasks[0].get("containerInstanceArn")
        if not ci_arn:
            return None
        cis = ecs.describe_container_instances(
            cluster=CLUSTER, containerInstances=[ci_arn]
        ).get("containerInstances", [])
        if not cis:
            return None
        return cis[0].get("ec2InstanceId") or None
    except Exception as e:
        print(f"⚠ _resolve_agent_ec2_instance_id({task_arn}): {type(e).__name__}: {e} — proceeding without placement constraint")
        return None


def _resolve_agent_vcan(task_arn):
    """Return the CAN_BUS0 vcan name (e.g., 'vcan2') used by an existing FWE
    agent task, or raise ValueError with a diagnostic message.

    Replaces the prior pattern (issues/2026-05-29-cms-sim-fwe-lifecycle-and-
    lookup-hardening, Bug 3) of a silent fallback to 'vcan0' when discovery
    failed. A misrouted simulator looks healthy but writes to a vcan no
    agent is listening on, producing zero-frame trips with no log signal.

    Failure modes that MUST raise:
        - ecs.describe_tasks() exception (throttle, IAM, transient)
        - tasks list empty (agent stopped between list_tasks and describe_tasks)
        - no containerOverrides on the task
        - no CAN_BUS0 env var in any containerOverride
    """
    try:
        resp = ecs.describe_tasks(cluster=CLUSTER, tasks=[task_arn])
    except Exception as e:
        raise ValueError(
            f"FWE agent vcan discovery failed for task {task_arn}: "
            f"ecs.describe_tasks raised {type(e).__name__}: {e}"
        ) from e

    tasks = resp.get("tasks", [])
    if not tasks:
        failures = resp.get("failures", [])
        raise ValueError(
            f"FWE agent vcan discovery failed for task {task_arn}: "
            f"describe_tasks returned no tasks (failures={failures})"
        )

    overrides = tasks[0].get("overrides", {}).get("containerOverrides", [])
    if not overrides:
        raise ValueError(
            f"FWE agent vcan discovery failed for task {task_arn}: "
            "task has no containerOverrides — cannot determine CAN_BUS0"
        )

    for c in overrides:
        for env in c.get("environment", []):
            if env.get("name") == "CAN_BUS0":
                val = env.get("value", "")
                if val:
                    return val

    raise ValueError(
        f"FWE agent vcan discovery failed for task {task_arn}: "
        "no CAN_BUS0 env var found in any containerOverride"
    )


#: CAN buses in the whole FWE cluster. Every FWE host creates vcan0..vcan9
#: (deployment/stacks/simulation_stack.py: the user data loop and the cms-vcan systemd
#: unit), and indexes are handed out cluster-wide, so a second or third host adds no
#: buses. Same number as live_tier/planner.py CLUSTER_FWE_SLOTS; test_can_bus_cap.py
#: pins all three together. Raising it needs more interfaces per host first.
FWE_CAN_BUS_COUNT = 10


#: lastStatus values of a listed task that no longer holds its CAN bus.
_BUS_FREE_STATUSES = ("STOPPED", "DEPROVISIONING", "DELETED")

#: Buses this process handed out recently: task ARN -> (vcan index, epoch seconds).
#: ListTasks lags a RunTask that just returned, so without this two starts in a row
#: in one process (the live-tier dispatcher's tick, a warm sim API container) could
#: both be given the same bus, past the cap too. An entry is dropped once
#: DescribeTasks returns the task, or after _RECENT_BUS_TTL_S. It can't see another
#: process's starts (see the residual in issue 2026-11-11-fwe-agent-cap-not-enforced).
#: Wall-clock time, not monotonic, so a frozen Lambda environment still ages entries.
_RECENT_BUS_STARTS = {}
_RECENT_BUS_TTL_S = 120.0
_bus_clock = time.time  # indirected so tests can move the clock


def _note_bus_start(task_arn, can_iface):
    """Remember a bus handed to a task this process just started (see _RECENT_BUS_STARTS)."""
    if task_arn and isinstance(can_iface, str) and can_iface[4:].isdecimal():
        _RECENT_BUS_STARTS[task_arn] = (int(can_iface[4:]), _bus_clock())


def _vcan_claims():
    """Map task ARN -> vcan index for every task in the cluster that holds a CAN bus.

    Lists every task ECS reports with desiredStatus RUNNING (which includes PENDING and
    PROVISIONING tasks) or STOPPED (a task told to stop keeps its containers, and its
    bus, for up to its stop timeout), every page, and describes them in chunks of 100
    (the DescribeTasks limit). A task holds the index in its `CAN_BUS0` container
    override unless its lastStatus is in _BUS_FREE_STATUSES. Fwe-simulator trip tasks
    carry their agent's index, so they count too. Then adds the buses this process
    handed out in the last _RECENT_BUS_TTL_S seconds to tasks ECS doesn't describe yet.

    Raises on any ECS error. Before issue 2026-11-11-fwe-agent-cap-not-enforced a failed
    read returned "nothing in use" and the next agent was given vcan0 while another car
    held it; it also read only the first ListTasks page.
    """
    arns = []
    for desired in ("RUNNING", "STOPPED"):
        kwargs = {"cluster": CLUSTER, "desiredStatus": desired}
        while True:
            resp = ecs.list_tasks(**kwargs)
            arns.extend(resp.get("taskArns", []))
            token = resp.get("nextToken")
            if not token:
                break
            kwargs["nextToken"] = token
    arns = list(dict.fromkeys(arns))
    claims = {}
    described = set()
    for i in range(0, len(arns), 100):
        resp = ecs.describe_tasks(cluster=CLUSTER, tasks=arns[i:i + 100])
        for t in resp.get("tasks", []):
            described.add(t.get("taskArn"))
            if t.get("lastStatus") in _BUS_FREE_STATUSES:
                continue
            for c in t.get("overrides", {}).get("containerOverrides", []):
                for env in c.get("environment", []):
                    if env.get("name") != "CAN_BUS0":
                        continue
                    val = env.get("value", "")
                    if val.startswith("vcan") and val[4:].isdecimal():
                        claims[t["taskArn"]] = int(val[4:])
    now = _bus_clock()
    for arn, (idx, at) in list(_RECENT_BUS_STARTS.items()):
        if arn in described or now - at > _RECENT_BUS_TTL_S:
            del _RECENT_BUS_STARTS[arn]
        else:
            claims[arn] = idx
    return claims


def _pick_can_bus(*, replacing_task_arn=None):
    """Pick the CAN bus for a new FWE agent: ("vcanN", None), or (None, refusal).

    Gives the lowest of vcan0..vcan{FWE_CAN_BUS_COUNT - 1} that no task holds (see
    _vcan_claims: running, starting and stopping tasks, and this process's recent
    starts). When the start replaces the vehicle's running agent (`replacing_task_arn`),
    that agent's own bus is given only if no other bus is free and no other task is on
    it, so the old and new agent share a bus only when they must (the old one is being
    stopped). A caller that starts a task on the bus records it with _note_bus_start.

    Refuses with a retryable 503 when every bus is taken (`no_free_can_bus`) or the ECS
    read fails (`can_bus_lookup_failed`). Call it before anything is stopped, started or
    written, and return the refusal as is. Before issue
    2026-11-11-fwe-agent-cap-not-enforced an 11th agent was given vcan10, which no host
    has, and started with no CAN bus. The live-tier dispatcher's main pass reads the
    503 as a deferral (the item goes back to PENDING); its heal pass counts it failed
    and retries next tick.
    """
    try:
        claims = _vcan_claims()
    except Exception as e:
        print(f"⚠ CAN-BUS-REFUSED: couldn't read which CAN buses are in use: "
              f"{type(e).__name__}: {e}")
        return None, _resp(503, {
            "success": False,
            "error": (
                "Couldn't check which simulated-car CAN buses are free (the ECS read "
                "failed), so no agent was started. Try again in a minute."
            ),
            "reason": "can_bus_lookup_failed",
            "retryable": True,
        })
    own = claims.get(replacing_task_arn) if replacing_task_arn else None
    held = {idx for arn, idx in claims.items() if arn != replacing_task_arn}
    for idx in range(FWE_CAN_BUS_COUNT):
        if idx not in held and idx != own:
            return f"vcan{idx}", None
    if own is not None and 0 <= own < FWE_CAN_BUS_COUNT and own not in held:
        return f"vcan{own}", None
    last = FWE_CAN_BUS_COUNT - 1
    error = (
        f"All {FWE_CAN_BUS_COUNT} simulated-car slots are in use: each CAN bus "
        f"(vcan0-vcan{last}) in cluster {CLUSTER} already has an agent, so no agent "
        "was started. Stop another simulated car's agent, or wait for a live-tier "
        "drive to end, then try again."
    )
    print(f"⚠ CAN-BUS-REFUSED: {error}")
    return None, _resp(503, {
        "success": False,
        "error": error,
        "reason": "no_free_can_bus",
        "retryable": True,
        "busesInUse": len({i for i in held if 0 <= i < FWE_CAN_BUS_COUNT}),
        "busCount": FWE_CAN_BUS_COUNT,
    })


# ── UDS-DTC support (CP8) ────────────────────────────────────────────
#
# The DTC-prefix → ECU mapping matches the handoff's 9-ECU grouping.
# Each of the 19 demo DTCs in cms-<stage>-event-catalog is routed to
# exactly one of the 9 virtual ECUs wired into FWE's static config
# (CP6) and the decoder manifest (CP3).
#
# This map is *authoritative*: it agrees with (a) the 9 ECUs in the
# FWE static config (simulation_stack.py), (b) the 9 Vehicle.ECUx.DTC_INFO
# signals in the decoder manifest (generate_decoder_manifest.py) and
# signal catalog (signal_catalog_seed.json), and (c) the CAN IDs the
# UDS responder listens on (uds_dtc_responder.py short-form).
#
# If we add ECU-specific DTCs to the event catalog, add the mapping
# here AND extend the _ECU_BY_CODE dict below.
_ECU_BY_NUMBER = {
    1: {"name": "ECU_BRAKE",      "req": "0x7E0", "resp": "0x7E8", "target": 1},
    2: {"name": "ECU_ENGINE",     "req": "0x7E1", "resp": "0x7E9", "target": 2},
    3: {"name": "ECU_POWERTRAIN", "req": "0x7E2", "resp": "0x7EA", "target": 3},
    4: {"name": "ECU_PCM",        "req": "0x7E3", "resp": "0x7EB", "target": 4},
    5: {"name": "ECU_COMM",       "req": "0x7E4", "resp": "0x7EC", "target": 5},
    6: {"name": "ECU_BATTERY_HV", "req": "0x7E5", "resp": "0x7ED", "target": 6},
    7: {"name": "ECU_BATTERY_12V","req": "0x7E6", "resp": "0x7EE", "target": 7},
    8: {"name": "ECU_EVAP",       "req": "0x7E7", "resp": "0x7EF", "target": 8},
    9: {"name": "ECU_BODY",       "req": "0x18DA09F1", "resp": "0x18DAF109", "target": 9},
}

# ── ECU derivation (decisions.md § AMENDMENT: derive the ECU from the DTC prefix) ──
#
# ECU number is derived from the SAE DTC prefix (P/C/B/U) plus a small override
# table for codes whose real subsystem differs from the prefix default.
#
# Prefix defaults:
#   C → ECU1  (ECU_BRAKE)
#   P → ECU2  (ECU_ENGINE)
#   U → ECU5  (ECU_COMM)
#   B → ECU9  (ECU_BODY)
#
# Eight overrides replace the former 27-entry exhaustive dict.  Every future
# catalog code with a standard P/C/B/U prefix resolves without a code change.
# The three now-unreachable entries (C0710, C1213, P0118) are deliberately
# NOT ported — they had no catalog event_id and could never be injected.

_ECU_PREFIX_DEFAULT = {
    "C": 1,  # Chassis  → ECU_BRAKE
    "P": 2,  # Powertrain → ECU_ENGINE (default; many P-codes override below)
    "U": 5,  # Network/comms → ECU_COMM
    "B": 9,  # Body → ECU_BODY
}

# Overrides — codes whose real subsystem differs from the prefix default.
# Exactly 8 entries per decisions.md, each paired with a sibling for legibility.
_ECU_CODE_OVERRIDE = {
    "P0700": 3,  # transmission, distinct from engine → ECU_POWERTRAIN
    "P0606": 4,  # PCM processor fault → ECU_PCM
    "P0607": 4,  # pairs P0606 — both control-module faults → ECU_PCM
    "P0A80": 6,  # HV battery thermal → ECU_BATTERY_HV
    "P0562": 7,  # 12V battery low → ECU_BATTERY_12V
    "P0620": 7,  # pairs P0562 — generator/charge circuit → ECU_BATTERY_12V
    "P0442": 8,  # EVAP small leak → ECU_EVAP
    "P205B": 8,  # pairs P0442 — DEF/SCR emissions aftertreatment → ECU_EVAP
}


def _resolve_ecu_from_code(dtc_code: str) -> int:
    """Return the ECU number for a DTC code using prefix derivation + override table.

    Derivation (decisions.md § AMENDMENT: derive the ECU from the DTC prefix):
      1. Check the 8-entry override table — explicit mapping wins.
      2. Look up the SAE prefix (first character) in _ECU_PREFIX_DEFAULT.
      3. Raise ValueError/KeyError if the prefix is not P/C/B/U.

    Args:
        dtc_code: a raw DTC string, e.g. "P0420" or "C1234".

    Returns:
        ECU number (1-9).

    Raises:
        ValueError or KeyError for an unknown or unsupported prefix.
    """
    if dtc_code in _ECU_CODE_OVERRIDE:
        return _ECU_CODE_OVERRIDE[dtc_code]
    prefix = dtc_code[0].upper() if dtc_code else ""
    if prefix not in _ECU_PREFIX_DEFAULT:
        raise ValueError(
            f"DTC code {dtc_code!r} has unsupported prefix {prefix!r}; "
            f"expected one of P, C, B, U"
        )
    return _ECU_PREFIX_DEFAULT[prefix]


# Guard the uds_dtc_responder import: the Lambda environment ships only
# the Python source; can/isotp C extensions may be absent in some test
# environments.  The import is attempted once at module load; callers that
# need encode_dtc use _is_dtc_encodable(), which handles ImportError.
import sys as _sys
import os as _os
_RESPONDER_DIR = _os.path.join(_os.path.dirname(_os.path.abspath(__file__)), "..")
if _RESPONDER_DIR not in _sys.path:
    _sys.path.insert(0, _RESPONDER_DIR)

try:
    import uds_dtc_responder as _udr_module
    _encode_dtc_fn = _udr_module.encode_dtc
except ImportError:
    _encode_dtc_fn = None


def _is_dtc_encodable(dtc_code: str) -> bool:
    """Return True iff uds_dtc_responder.encode_dtc() accepts the code.

    This is the API-boundary gate for injectable codes.  It MUST call
    encode_dtc() rather than restate its rule — a test enforces this coupling
    so the Lambda gate and the responder cannot drift independently.

    When uds_dtc_responder is unavailable (missing can/isotp in test env),
    falls back to the minimal 5-char rule that encode_dtc itself checks first.
    The coupling test skips its encode_dtc half in that environment; the
    _is_dtc_encodable half still runs and will agree because the fallback
    mirrors the function's first guard.
    """
    if _encode_dtc_fn is not None:
        try:
            _encode_dtc_fn(dtc_code)
            return True
        except (ValueError, Exception):
            return False
    # Fallback when can/isotp are absent: mirror encode_dtc's first check.
    # This is a best-effort approximation — if encode_dtc ever adds more
    # validation beyond length+charset, this fallback may diverge.  The
    # real function is always used in production (where can/isotp are present).
    if not dtc_code or len(dtc_code) != 5:
        return False
    letter = dtc_code[0].upper()
    hex_part = dtc_code[1:]
    try:
        int(hex_part, 16)
    except ValueError:
        return False
    return letter in ("P", "C", "B", "U")

# ── Scenario library (spec D8) ────────────────────────────────────────────────
# Lazy-loaded on first scenario request (W1 fix): a fresh-interpreter test that
# never exercises a scenario route (e.g. TestCsAllowedFleetIdsEnvWiring) sets
# PYTHONPATH = [lambda dir, connectors/oem1] where neither _shared/ nor
# services._shared resolves, so a module-level import would break every other
# route.  On success the library is cached for the process lifetime; on failure
# a flag is set so repeated calls don't retry.
_ss_load_library = None          # type: ignore[assignment]
_ss_index = None                 # type: ignore[assignment]
_ss_min_route_length = None      # type: ignore[assignment]
_SCENARIO_NAME_RE = None         # type: ignore[assignment]
_SCENARIO_LIBRARY: "dict | None" = None   # None = not yet loaded
_SCENARIO_LIBRARY_LOAD_ERROR: bool = False  # True after any import/load failure


def _load_scenario_library() -> "dict | None":
    """Lazily import sim_scenarios, load the library, and cache the result.

    Returns the library dict on success.  On any import or load failure,
    prints a warning, sets ``_SCENARIO_LIBRARY_LOAD_ERROR`` and returns None.
    Callers must refuse scenario requests with 400 ``scenario_library_unavailable``
    when None is returned; non-scenario routes are unaffected.
    """
    global _ss_load_library, _ss_index, _ss_min_route_length, _SCENARIO_NAME_RE
    global _SCENARIO_LIBRARY, _SCENARIO_LIBRARY_LOAD_ERROR
    if _SCENARIO_LIBRARY is not None:
        return _SCENARIO_LIBRARY
    if _SCENARIO_LIBRARY_LOAD_ERROR:
        return None
    try:
        try:
            from _shared.sim_scenarios import (  # type: ignore[import]
                load_library as __load,
                index as __index,
                min_route_length as __min_rl,
                NAME_RE as __name_re,
            )
        except ImportError:
            from services._shared.sim_scenarios import (  # type: ignore[import,no-redef]
                load_library as __load,
                index as __index,
                min_route_length as __min_rl,
                NAME_RE as __name_re,
            )
        _ss_load_library = __load
        _ss_index = __index
        _ss_min_route_length = __min_rl
        _SCENARIO_NAME_RE = __name_re
        _SCENARIO_LIBRARY = __load()
        return _SCENARIO_LIBRARY
    except Exception as exc:
        print(f"⚠ Scenario library unavailable: {exc}")
        _SCENARIO_LIBRARY_LOAD_ERROR = True
        return None

# ── Realistic-bus switch (spec 2026-12-07-fwe-realistic-bus-switch) ──────────
# Lazy-loaded on first use, same pattern as _load_scenario_library.
# NOTHING from _shared is imported at module level: a fresh-interpreter test
# (TestCsAllowedFleetIdsEnvWiring) must import the Lambda without _shared present.
_REALISTIC_BUS_MODULE = None           # None = not yet attempted
_REALISTIC_BUS_MODULE_LOAD_ERROR: bool = False  # True after any import failure


def _load_realistic_bus_module():
    """Lazily import sim_realistic_bus and cache the module object.

    Returns the module on success.  On any import failure, logs a warning once,
    sets ``_REALISTIC_BUS_MODULE_LOAD_ERROR``, and returns None.
    Non-realistic-bus routes are unaffected.
    """
    global _REALISTIC_BUS_MODULE, _REALISTIC_BUS_MODULE_LOAD_ERROR
    if _REALISTIC_BUS_MODULE is not None:
        return _REALISTIC_BUS_MODULE
    if _REALISTIC_BUS_MODULE_LOAD_ERROR:
        return None
    try:
        try:
            import _shared.sim_realistic_bus as _rbm  # type: ignore[import]
        except ImportError:
            import services._shared.sim_realistic_bus as _rbm  # type: ignore[import,no-redef]
        _REALISTIC_BUS_MODULE = _rbm
        return _REALISTIC_BUS_MODULE
    except Exception as exc:
        print(f"⚠ Realistic-bus module unavailable: {exc}")
        _REALISTIC_BUS_MODULE_LOAD_ERROR = True
        return None


# Default trip count used by _start's argv builder and the staleness bound.
_DEFAULT_TRIPS = 3


def _read_realistic_bus_settings():
    """Return *(doc, version, problem)* from the settings table.

    ``problem`` is ``None`` (success / absent), ``"unreadable"`` (DDB error), or
    ``"invalid"`` (item present but settings string failed ``parse``).

    Returns ``(None, 0, None)`` immediately when ``SIM_SETTINGS_TABLE`` is absent —
    no DDB call is made.  Never opens the table by the computed name
    ``cms-{STAGE}-simulation-settings``.
    """
    table_name = os.environ.get("SIM_SETTINGS_TABLE")
    if not table_name:
        return (None, 0, None)
    try:
        resp = ddb.Table(table_name).get_item(
            Key={"settingId": "realistic-bus", "sk": "CURRENT"},
            ConsistentRead=True,
        )
    except Exception as exc:
        print(f"⚠ realistic-bus settings read error: {exc}")
        return (None, 0, "unreadable")
    item = (resp or {}).get("Item")
    if not item:
        return (None, 0, None)
    try:
        version = int(item.get("version", 0))
    except (TypeError, ValueError):
        version = 0
    settings_str = item.get("settings")
    if settings_str is None:
        return (None, version, None)
    mod = _load_realistic_bus_module()
    if mod is None:
        return (None, version, "invalid")
    try:
        doc = mod.parse(settings_str)
        return (doc, version, None)
    except Exception:
        print(f"⚠ realistic-bus settings parse warning: settings string failed parse")
        return (None, version, "invalid")


def _active_realistic_runs(now):
    """Return active realistic-bus and scenario runs from SIM_TABLE.

    Paginated filtered scan on status IN (intent_pending, running).  A row is
    kept when it is a scenario run (non-empty ``scenario`` in its stored config
    JSON) OR its ``realisticBus.status`` is ``on`` or ``running``, AND it is
    not stale: requested within trips x MAX_TRIP_SECONDS + charge-stop
    durations + 600 s of *now*.  Spec D7 item 2 (T4.1).

    Returns list of dicts: {vin, simulationId, kind, requestedAt, untilMs}.
    Raises on DynamoDB scan error (caller — _realistic_bus_decision — treats
    a raise as cap_reached for ``on``, and as off for ``auto``).
    """
    mod = _load_realistic_bus_module()
    max_trip_s = mod.MAX_TRIP_SECONDS if mod is not None else 29 * 60

    # Paginated scan.  Scan errors re-raise to caller (_realistic_bus_decision
    # wraps this call; spec D3: fail closed for `on`, off for `auto`).
    # NOTE: in the test suite the simulations table has no credentials; the
    # decision function's try/except is exercised via monkeypatching this
    # function to raise.  In production, a ClientError from DDB propagates.
    items = []
    scan_kwargs = {
        "FilterExpression": "#s IN (:p, :r)",
        "ExpressionAttributeNames": {"#s": "status"},
        "ExpressionAttributeValues": {":p": "intent_pending", ":r": "running"},
    }
    _page_guard = 0
    while True:
        resp = SIM_TABLE.scan(**scan_kwargs)
        items.extend(resp.get("Items", []))
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        _page_guard += 1
        if _page_guard > 1000:
            break
        scan_kwargs["ExclusiveStartKey"] = last

    now_ts = now.timestamp()
    result = []
    for row in items:
        try:
            cfg = json.loads(row.get("config", "{}") or "{}")
        except (TypeError, ValueError):
            cfg = {}

        scenario_raw = cfg.get("scenario")
        is_scenario = bool(
            scenario_raw and str(scenario_raw) not in ("", "None", "none")
        )
        rb = row.get("realisticBus")
        rb_map = rb if isinstance(rb, dict) else {}
        rb_status = rb_map.get("status", "")
        is_realistic = rb_status in ("on", "running")

        if not is_scenario and not is_realistic:
            continue

        # C1: run-level status check — only rows the scan filter should have
        # kept (intent_pending, running) are counted.  The DDB FilterExpression
        # may be ignored by test fakes, so enforce it here too.
        _row_status = row.get("status", "")
        if _row_status not in ("intent_pending", "running"):
            continue

        # Staleness: trips x MAX_TRIP_SECONDS + charge-stop durations + 600 s
        try:
            trips = int(cfg.get("trips", _DEFAULT_TRIPS))
            if trips < 1:
                trips = 1
        except (TypeError, ValueError):
            trips = _DEFAULT_TRIPS

        charge_plan = cfg.get("chargePlan") or []
        if isinstance(charge_plan, str):
            try:
                charge_plan = json.loads(charge_plan)
            except Exception:
                charge_plan = []
        stop_secs = 0
        if isinstance(charge_plan, list):
            for stop in charge_plan:
                if isinstance(stop, dict):
                    try:
                        stop_secs += int(stop.get("durationS", 0) or 0)
                    except (TypeError, ValueError):
                        pass

        bound_s = trips * max_trip_s + stop_secs + 600

        start_time = row.get("startTime")
        if not start_time:
            continue
        try:
            requested_ts = datetime.fromisoformat(str(start_time)).timestamp()
            if now_ts - requested_ts > bound_s:
                continue
            requested_at_iso = datetime.fromtimestamp(
                requested_ts, tz=timezone.utc
            ).isoformat()
        except Exception:
            continue

        vehicles = cfg.get("vehicles", [])
        vin = ""
        if isinstance(vehicles, list) and vehicles:
            v0 = vehicles[0] if isinstance(vehicles[0], dict) else {}
            vin = v0.get("vin") or v0.get("vehicleId") or ""

        kind = "scenario" if is_scenario else "realistic"
        try:
            until_ms = int(rb_map.get("untilMs", 0) or 0)
        except (TypeError, ValueError):
            until_ms = 0

        result.append({
            "vin": vin,
            "simulationId": row.get("simulationId", ""),
            "kind": kind,
            "requestedAt": requested_at_iso,
            "untilMs": until_ms,
        })

    return result


def _caller_display_name(caller):
    """Return the display name for a caller: email, else cognito:username, else username.

    Used by requestedBy in the realistic-bus run record and by PUT's who.name (S6).
    """
    if caller is None:
        return ""
    email = caller.get("user_email") or ""
    if email:
        return email
    claims = caller.get("claims") or {}
    return claims.get("cognito:username") or claims.get("username") or ""


def _realistic_bus_car_set(doc):
    """Return VIN → on_roster for all cars relevant to the realistic-bus switch.

    Paginated Scan of the vehicles table (vehicleId, vin, dataSource) and a
    paginated Query of the live-plan roster partition, then delegates to the
    shared ``car_set`` function.  Spec D9 car set (T4.1).
    """
    mod = _load_realistic_bus_module()
    if mod is None:
        return {}

    # --- vehicles table scan ------------------------------------------------
    vehicles_table = ddb.Table(f"cms-{STAGE}-storage-vehicles")
    vehicle_rows = []
    v_scan_kwargs = {
        "ProjectionExpression": "#vid, #vin, dataSource",
        "ExpressionAttributeNames": {"#vid": "vehicleId", "#vin": "vin"},
    }
    _pg = 0
    while True:
        v_resp = vehicles_table.scan(**v_scan_kwargs)
        vehicle_rows.extend(v_resp.get("Items", []))
        last = v_resp.get("LastEvaluatedKey")
        if not last:
            break
        _pg += 1
        if _pg > 1000:
            break
        v_scan_kwargs["ExclusiveStartKey"] = last

    # --- roster query -------------------------------------------------------
    live_plan_table = ddb.Table(f"cms-{STAGE}-storage-live-plan")
    roster_items = []
    r_query_kwargs = {
        "KeyConditionExpression": Key("planDate").eq("roster"),
    }
    _rg = 0
    while True:
        r_resp = live_plan_table.query(**r_query_kwargs)
        roster_items.extend(r_resp.get("Items", []))
        last = r_resp.get("LastEvaluatedKey")
        if not last:
            break
        _rg += 1
        if _rg > 1000:
            break
        r_query_kwargs["ExclusiveStartKey"] = last

    roster_ids = {
        item["sk"]
        for item in roster_items
        if item.get("sk")
    }
    entry_vins = set((doc or {}).get("cars", {}).keys())

    return mod.car_set(vehicle_rows, roster_ids, entry_vins)


def _realistic_bus_decision(config, *, caller, vin, vehicle_id, live_tier,
                             existing_agent, now):
    """Resolve the realistic-bus switch for one ``/start`` call.

    Returns ``{"on": bool, "record": dict|None, "refusal": response|None}``.
    ``refusal`` is a complete ``_resp(...)`` response; when set, callers must
    return it immediately with nothing launched or written.

    Rules run in order; the first that decides wins (spec D3, D4, D5).
    """
    from decimal import Decimal as _D

    _rb_raw = config.get("realistic_bus")
    _field = "auto" if (_rb_raw is None) else _rb_raw

    # --- helpers ---
    def _off():
        return {"on": False, "record": None, "refusal": None}

    def _refuse(status, body):
        return {"on": False, "record": None, "refusal": _resp(status, body)}

    def _skip(reason, **extra):
        """Build a skipped record (no refusal, no launch)."""
        rec = {"status": "skipped", "reason": reason}
        rec.update(extra)
        return {"on": False, "record": rec, "refusal": None}

    # Asked safety rate (Decimal; None when absent in config)
    _sr_raw = _config_safety_rate(config)
    def _asked_sr():
        if _sr_raw is None:
            return {}
        try:
            return {"askedSafetyRate": _D(str(float(_sr_raw)))}
        except (TypeError, ValueError):
            return {}

    # -- Rule 1: live-tier is an exclusive path; off before any read --------
    if live_tier is not None:
        return _off()

    # -- Rule 2: validate the field value ------------------------------------
    if _field not in ("auto", "on", "off"):
        return _refuse(400, {"reason": "realistic_bus_invalid"})

    # -- Rule 3: scenario present → field must be absent/auto ---------------
    _scenario_raw = config.get("scenario")
    _has_scenario = bool(_scenario_raw and str(_scenario_raw) not in ("", "None", "none"))
    if _has_scenario:
        if _field != "auto":
            return _refuse(400, {"reason": "realistic_bus_with_scenario"})
        return _off()

    # -- Rule 4: `on` requires platform-admin --------------------------------
    if _field == "on":
        _is_admin = caller is not None and caller.get("is_admin")
        if not _is_admin:
            return _refuse(403, {"reason": "realistic_bus_on_needs_admin"})

    # -- Rule 5: `off` → skipped, no settings read ---------------------------
    if _field == "off":
        return _skip("request_off", **_asked_sr())

    # -- Rule 6: non-call D5 checks (remembered for auto; refused for on) ----
    _d5_reason = None
    _vehicles = config.get("vehicles")
    if config.get("mode") != "fwe":
        _d5_reason = "not_fwe"
    elif isinstance(_vehicles, list) and len(_vehicles) > 1:
        _d5_reason = "trip_task_path"
    elif (
        (config.get("force_safety_event")
         and config["force_safety_event"] not in (None, "None", "none", ""))
        or any(config.get(f) for f in _ARGV_ONLY_START_FLAGS)
    ):
        _d5_reason = "force_option"
    elif config.get("safety_scenarios"):
        _d5_reason = "safety_scenarios"
    elif config.get("route_length") is not None:
        try:
            _rl = int(config["route_length"])
        except (TypeError, ValueError):
            _rl = 0
        if _rl < 6:
            _d5_reason = "route_too_short"

    if _d5_reason and _field == "on":
        return _refuse(400, {"reason": f"realistic_bus_{_d5_reason}"})
    # auto: _d5_reason remembered; applied only if rule 8 would have turned on

    # -- Rule 7: `on` → load module, read settings for the cap ---------------
    if _field == "on":
        mod = _load_realistic_bus_module()
        if mod is None:
            return _refuse(503, {"reason": "realistic_bus_unavailable", "retryable": True})
        doc, settings_version, problem = _read_realistic_bus_settings()
        cap = mod.DEFAULT_MAX_CONCURRENT_CARS
        if doc is not None and problem is None:
            mc = doc.get("maxConcurrentCars")
            if (isinstance(mc, int) and not isinstance(mc, bool)
                    and 1 <= mc <= mod.HARD_MAX_CONCURRENT_CARS):
                cap = mc
        # source / untilMs for the final record
        _source = "request"
        _until_ms = 0
        _sv = settings_version  # may be 0 when no item

    # -- Rule 8: `auto` → resolve via the shared module ----------------------
    if _field == "auto":
        mod = _load_realistic_bus_module()
        if mod is None:
            print("⚠ realistic-bus module unavailable — auto resolves off")
            return _off()
        doc, settings_version, problem = _read_realistic_bus_settings()
        if problem or doc is None:
            return _off()
        # First resolve without roster flag
        decision = mod.resolve(doc, vin, on_roster=False, now=now)
        # If fleet-wide says on, check the roster (spec D3)
        if decision.on and decision.source == "fleet":
            try:
                _roster_resp = ddb.Table(
                    f"cms-{STAGE}-storage-live-plan"
                ).get_item(Key={"planDate": "roster", "sk": vehicle_id})
                _on_roster = "Item" in (_roster_resp or {})
            except Exception:
                _on_roster = True  # failed read → treat as on roster
            decision = mod.resolve(doc, vin, on_roster=_on_roster, now=now)
        if not decision.on:
            return _off()
        # Decision says on; check D5 ineligibility
        if _d5_reason:
            return _skip(_d5_reason)
        cap = mod.DEFAULT_MAX_CONCURRENT_CARS
        mc = doc.get("maxConcurrentCars")
        if (isinstance(mc, int) and not isinstance(mc, bool)
                and 1 <= mc <= mod.HARD_MAX_CONCURRENT_CARS):
            cap = mc
        _source = decision.source  # "car" or "fleet"
        _until_ms = decision.until_ms
        _sv = settings_version

    # -- Rule 9: call-making checks (reached only when on) -------------------
    _call_reason = None
    # Agent revision check (A1's _check_agent_revision_for_scenario logic)
    if existing_agent:
        _fwe_raw = os.environ.get("FWE_TASK_DEF", "")
        _exp_rev = _parse_task_def_revision(_fwe_raw)
        if _exp_rev is None:
            _call_reason = "agent_too_old"
        else:
            try:
                _dr = ecs.describe_tasks(cluster=CLUSTER, tasks=[existing_agent])
                _tasks = _dr.get("tasks", [])
                if not _tasks:
                    raise ValueError("no tasks in describe response")
                _agent_td = _tasks[0].get("taskDefinitionArn", "")
                _exp_family = _task_family_name(_fwe_raw)
                _agent_family = _task_family_name(_agent_td)
                _agent_rev = _parse_task_def_revision(_agent_td)
                if (_exp_family and _agent_family != _exp_family) or \
                        _agent_rev is None or _agent_rev < _exp_rev:
                    _call_reason = "agent_too_old"
            except Exception:
                _call_reason = "agent_check_failed"

    # Concurrency cap: a scan error is treated as cap_reached for `on`
    # (spec D3: fail closed) and as off for `auto`.
    if _call_reason is None:
        try:
            if len(_active_realistic_runs(now)) >= cap:
                _call_reason = "cap_reached"
        except Exception as _scan_err:
            print(f"⚠ realistic-bus cap scan failed: {_scan_err}")
            if _field == "on":
                return _refuse(409, {"reason": "realistic_bus_cap_reached",
                                     "retryable": True})
            else:  # auto
                return _off()

    if _call_reason:
        if _field == "on":
            return _refuse(409, {
                "reason": f"realistic_bus_{_call_reason}",
                "retryable": True,
            })
        else:  # auto
            return _skip(_call_reason)

    # -- Rule 10: on → build the final record --------------------------------
    _record = {
        "status": "on",
        "source": _source,
        "reason": None,
        "untilMs": _D(str(_until_ms)),
        "settingsVersion": _D(str(_sv)),
        "tripsPlayed": _D("0"),
    }
    _record.update(_asked_sr())
    if _source == "request":
        # requestedBy: the token's name, only for source=request
        _record["requestedBy"] = _caller_display_name(caller)
    return {"on": True, "record": _record, "refusal": None}


# ── Admin routes for realistic-bus settings (T5.1) ───────────────────────────

def _build_rb_summary(old_str, new_str):
    """Build a human-readable change summary from canonical settings strings.

    Returns "all off" when new is null, "no change" when equal, else a
    semicolon-joined list of fleet-wide, car and cap differences.
    """
    if new_str is None:
        return "all off"
    if old_str == new_str:
        return "no change"
    try:
        old = json.loads(old_str) if old_str else None
        new_parsed = json.loads(new_str)
    except Exception:
        return "changed"

    changes = []
    old_fw = (old or {}).get("fleetWide") or {}
    new_fw = (new_parsed or {}).get("fleetWide") or {}
    if bool(old_fw.get("enabled")) != bool(new_fw.get("enabled")):
        changes.append(
            "fleet-wide off \u2192 on" if new_fw.get("enabled") else "fleet-wide on \u2192 off"
        )
    if old_fw.get("expiresAt") != new_fw.get("expiresAt"):
        changes.append("fleet-wide expiry changed")
    if (old_fw.get("windows") or None) != (new_fw.get("windows") or None):
        changes.append("fleet-wide windows changed")

    old_cars = (old or {}).get("cars") or {}
    new_cars = (new_parsed or {}).get("cars") or {}
    for vin in sorted(set(new_cars) - set(old_cars)):
        changes.append(f"car {vin} added")
    for vin in sorted(set(old_cars) - set(new_cars)):
        changes.append(f"car {vin} removed")
    for vin in sorted(set(old_cars) & set(new_cars)):
        oc = old_cars[vin] if isinstance(old_cars[vin], dict) else {}
        nc = new_cars[vin] if isinstance(new_cars[vin], dict) else {}
        if bool(oc.get("enabled")) != bool(nc.get("enabled")):
            changes.append(
                f"car {vin} on \u2192 excluded" if not nc.get("enabled") else f"car {vin} excluded \u2192 on"
            )
        if oc.get("expiresAt") != nc.get("expiresAt"):
            changes.append(f"car {vin} expiry changed")
        if (oc.get("windows") or None) != (nc.get("windows") or None):
            changes.append(f"car {vin} windows changed")

    old_cap = (old or {}).get("maxConcurrentCars")
    new_cap = (new_parsed or {}).get("maxConcurrentCars")
    if old_cap != new_cap:
        changes.append(f"cap {old_cap} \u2192 {new_cap}")

    old_note = (old or {}).get("note")
    new_note = (new_parsed or {}).get("note")
    if old_note != new_note:
        changes.append("settings note changed")

    return "; ".join(changes) if changes else "no change"


def _get_realistic_bus_admin(now_dt=None):
    """Return GET /api/simulation/realistic-bus state response.

    Builds the full state dict: settings, version, updatedAt/By, now,
    resolved (fleet-wide + cars), nextChange, running and recentChanges.
    Returns _resp(200, state) or _resp(500, {"reason": "internal"}).
    """
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)

    mod = _load_realistic_bus_module()
    if mod is None:
        return _resp(500, {"reason": "internal"})

    table_name = os.environ.get("SIM_SETTINGS_TABLE")
    if not table_name:
        return _resp(500, {"reason": "internal"})

    try:
        now_iso = now_dt.strftime("%Y-%m-%dT%H:%M:%SZ")
        table = ddb.Table(table_name)

        # Read CURRENT
        try:
            raw = table.get_item(
                Key={"settingId": mod.SETTING_ID, "sk": "CURRENT"},
                ConsistentRead=True,
            )
        except Exception as exc:
            print(f"⚠ GET realistic-bus: get_item error: {exc}")
            return _resp(500, {"reason": "internal"})

        item = (raw or {}).get("Item")
        version = 0
        doc = None
        updated_at = None
        updated_by = None
        problem = None

        if item:
            try:
                version = int(item.get("version") or 0)
            except (TypeError, ValueError):
                version = 0
            updated_at = item.get("updatedAt")
            raw_by = item.get("updatedBy")
            if isinstance(raw_by, dict):
                nm = raw_by.get("name")
                src = raw_by.get("source")
                updated_by = {k: v for k, v in {"name": nm, "source": src}.items() if v is not None} or None
            settings_str = item.get("settings")
            if settings_str:
                try:
                    doc = mod.parse(settings_str)
                except Exception:
                    problem = "invalid"

        # Build car set
        cars_map = {}
        car_set_problem = None
        try:
            cars_map = _realistic_bus_car_set(doc)
        except Exception as exc:
            print(f"⚠ GET realistic-bus: car_set unavailable: {exc}")
            car_set_problem = "car_set_unreadable"

        # Fleet-wide entry (a VIN not in cars dict, on_roster=False)
        fw_decision = mod.resolve(doc, "", on_roster=False, now=now_dt)
        fw_nc = mod.next_change(doc, None, on_roster=False, now=now_dt)
        fw_entry = {
            "on": fw_decision.on,
            "source": fw_decision.source,
            "reason": fw_decision.reason,
            "untilMs": int(fw_decision.until_ms),
            "nextChange": fw_nc.strftime("%Y-%m-%dT%H:%M:%SZ") if fw_nc else None,
        }

        # Per-car entries
        cars_entries = {}
        for vin, on_roster in cars_map.items():
            d = mod.resolve(doc, vin, on_roster=on_roster, now=now_dt)
            nc = mod.next_change(doc, vin, on_roster=on_roster, now=now_dt)
            cars_entries[vin] = {
                "on": d.on,
                "source": d.source,
                "reason": d.reason,
                "untilMs": int(d.until_ms),
                "nextChange": nc.strftime("%Y-%m-%dT%H:%M:%SZ") if nc else None,
            }

        # Earliest next change across fleet-wide and all cars
        all_nc = [
            e["nextChange"]
            for e in [fw_entry] + list(cars_entries.values())
            if e["nextChange"]
        ]
        top_nc = min(all_nc) if all_nc else None

        # Running
        runs = _active_realistic_runs(now_dt)
        cap = mod.DEFAULT_MAX_CONCURRENT_CARS
        if doc and "maxConcurrentCars" in doc:
            try:
                cap = int(doc["maxConcurrentCars"])
            except (TypeError, ValueError):
                pass

        running = {
            "count": len(runs),
            "cap": cap,
            "hardMax": mod.HARD_MAX_CONCURRENT_CARS,
            "runs": [
                {
                    "vin": r.get("vin"),
                    "simulationId": r.get("simulationId"),
                    "kind": r.get("kind"),
                    "requestedAt": r.get("requestedAt"),
                    "untilMs": r.get("untilMs"),
                }
                for r in runs
            ],
        }

        # Recent changes: query AUDIT# partition, newest first, limit 20
        recent_changes = []
        try:
            q_resp = table.query(
                KeyConditionExpression=Key("settingId").eq(mod.SETTING_ID)
                & Key("sk").begins_with("AUDIT#"),
                ScanIndexForward=False,
                Limit=20,
            )
            for audit in q_resp.get("Items", []):
                who_raw = audit.get("who") or {}
                # Project to exactly {name, source} — never sub, groups, principal
                who_proj = {}
                if who_raw.get("name") is not None:
                    who_proj["name"] = who_raw["name"]
                if who_raw.get("source") is not None:
                    who_proj["source"] = who_raw["source"]

                entry = {
                    "version": int(audit.get("version") or 0),
                    "when": audit.get("when"),
                    "who": who_proj,
                    "oldVersion": int(audit.get("oldVersion") or 0),
                    "summary": _build_rb_summary(audit.get("old"), audit.get("new")),
                    "expiries": audit.get("expiries"),
                    "note": audit.get("note"),  # None when absent
                }
                recent_changes.append(entry)
        except Exception as exc:
            print(f"⚠ GET realistic-bus: query error: {exc}")

        state = {
            "settings": doc,
            "version": version,
            "updatedAt": updated_at,
            "updatedBy": updated_by,
            "now": now_iso,
            "resolved": {"fleetWide": fw_entry, "cars": cars_entries},
            "nextChange": top_nc,
            "running": running,
            "recentChanges": recent_changes,
        }
        if problem:
            state["problem"] = problem
        if car_set_problem:
            state["carSetProblem"] = car_set_problem

        return _resp(200, state)

    except Exception as exc:
        print(f"⚠ GET realistic-bus: unexpected error: {exc}")
        return _resp(500, {"reason": "internal"})


def _put_realistic_bus_admin(event, caller, now_dt=None):
    """Handle PUT /api/simulation/realistic-bus.

    Validates body, checks version, writes settings in one transaction,
    returns the new GET state on success.
    """
    if now_dt is None:
        now_dt = datetime.now(timezone.utc)

    mod = _load_realistic_bus_module()
    if mod is None:
        return _resp(500, {"reason": "internal"})

    table_name = os.environ.get("SIM_SETTINGS_TABLE")
    if not table_name:
        return _resp(500, {"reason": "internal"})

    try:
        # --- Parse and validate body -----------------------------------------
        try:
            body = json.loads(event.get("body") or "{}")
        except (json.JSONDecodeError, TypeError, ValueError):
            return _resp(400, {"reason": "body_invalid"})

        if not isinstance(body, dict):
            return _resp(400, {"reason": "body_invalid"})

        _VALID_PUT_KEYS = frozenset({"expectedVersion", "settings", "note", "clientHint"})
        if set(body.keys()) - _VALID_PUT_KEYS:
            return _resp(400, {"reason": "body_invalid"})

        # expectedVersion: int >= 0, not bool
        ev = body.get("expectedVersion")
        if ev is None or isinstance(ev, bool) or not isinstance(ev, int) or ev < 0:
            return _resp(400, {"reason": "expected_version_invalid"})

        # note: absent/null or string passing check_note
        note = body.get("note")
        if note is not None:
            try:
                mod.check_note(note)
            except mod.SettingsError as se:
                return _resp(400, {"reason": se.code})

        # clientHint: absent or string
        if "clientHint" in body and not isinstance(body["clientHint"], str):
            return _resp(400, {"reason": "body_invalid"})
        client_hint = body.get("clientHint")

        # settings: absent/null or dict
        new_settings = body.get("settings")
        if new_settings is not None and not isinstance(new_settings, dict):
            return _resp(400, {"reason": "body_invalid"})

        # --- Read CURRENT ------------------------------------------------------
        table = ddb.Table(table_name)
        try:
            cur_raw = table.get_item(
                Key={"settingId": mod.SETTING_ID, "sk": "CURRENT"},
                ConsistentRead=True,
            )
        except Exception as exc:
            print(f"⚠ PUT realistic-bus: get_item error: {exc}")
            return _resp(500, {"reason": "internal"})

        item = (cur_raw or {}).get("Item")
        current_version = 0
        if item:
            try:
                current_version = int(item.get("version") or 0)
            except (TypeError, ValueError):
                current_version = 0

        # --- Version conflict --------------------------------------------------
        if ev != current_version:
            return _resp(409, {"reason": "settings_version_conflict", "version": current_version})

        # --- Build who ---------------------------------------------------------
        claims = caller.get("claims", {})
        sub = claims.get("sub")
        name = _caller_display_name(caller) or "unknown"
        groups = caller.get("user_groups") or []
        source = "ui" if client_hint == "panel" else "api"

        who = {"name": name, "source": source}
        if sub:
            who["sub"] = sub
        if groups:
            who["groups"] = list(groups)

        # --- Build transaction items (applies write-time rules) ----------------
        try:
            tx_items = mod.change_items(
                table=table_name,
                current=item,
                new_doc=new_settings,
                who=who,
                note=note,
                now=now_dt,
            )
        except mod.SettingsError as se:
            return _resp(400, {"reason": se.code})

        # --- Write transaction ------------------------------------------------
        try:
            # Low-level client (NOT ``ddb.meta.client``): ``change_items`` returns
            # items in low-level AttributeValue format; the resource layer's
            # typed client would double-wrap them.  See ``_ddb_ll`` comment and
            # issue 2026-12-10-a1b-sim-put-resource-client-double-wrap.
            _ddb_ll.transact_write_items(TransactItems=tx_items)
        except Exception as exc:
            code = ""
            if hasattr(exc, "response") and isinstance(exc.response, dict):
                code = exc.response.get("Error", {}).get("Code", "")
            if code == "TransactionCanceledException":
                reasons = exc.response.get("CancellationReasons", []) if hasattr(exc, "response") else []
                if any(r.get("Code") == "ConditionalCheckFailed" for r in reasons):
                    # Re-read to get the winning version
                    try:
                        r2 = table.get_item(
                            Key={"settingId": mod.SETTING_ID, "sk": "CURRENT"},
                            ConsistentRead=True,
                        )
                        cur2 = (r2 or {}).get("Item")
                        cur_ver2 = int(cur2.get("version") or 0) if cur2 else 0
                    except Exception:
                        cur_ver2 = current_version
                    return _resp(409, {"reason": "settings_version_conflict", "version": cur_ver2})
            print(f"⚠ PUT realistic-bus: transact error: {exc}")
            return _resp(500, {"reason": "internal"})

        # --- Return new state -------------------------------------------------
        new_version = current_version + 1
        state_resp = _get_realistic_bus_admin(now_dt=now_dt)
        if (state_resp or {}).get("statusCode") == 500:
            return _resp(200, {"version": new_version, "stateUnavailable": True})
        return state_resp

    except Exception as exc:
        print(f"⚠ PUT realistic-bus: unexpected error: {exc}")
        return _resp(500, {"reason": "internal"})


# Signal IDs 901..909 matching CP3 (decoder manifest) and CP7 (catalog).
_ECU_SIGNAL_ID = {n: 900 + n for n in range(1, 10)}


def _build_uds_dtc_map(maintenance_scenarios):
    """Build the UDS_DTC_MAP JSON and the campaign signalsToFetch list
    from a list of maintenance scenario event_ids.

    Args:
        maintenance_scenarios: list of event_id strings like
            ["maintenance.brake_system_fault", "maintenance.coolant_critical_overheat"]

    Returns:
        (uds_dtc_map, signals_to_fetch, ecus_in_play) tuple where:
        - uds_dtc_map: dict ready to serialize as UDS_DTC_MAP env var
          for uds_dtc_responder.py. Keyed by "ECU1".."ECU9".
        - signals_to_fetch: list of dicts in the shape CampaignSyncProcessor's
          buildFetchInformation() expects (signalId, functionName, params).
          Only ECUs that have at least one DTC get a fetch entry — no
          point querying an empty ECU.
        - ecus_in_play: set of ECU numbers that will be queried. Used
          for the campaign's signalsToCollect so FWE knows to collect
          the resulting DTC_INFO STRING signals.
    """
    if not maintenance_scenarios:
        return {}, [], set()

    # Look up dtc_code for each selected event from cms-<stage>-event-catalog
    event_table = ddb.Table(f"cms-{STAGE}-event-catalog")
    dtcs_by_ecu = {}  # ECU# → [DTC codes]
    missing = []
    for event_id in maintenance_scenarios:
        try:
            item = event_table.get_item(Key={"event_id": event_id}).get("Item", {})
        except Exception as e:
            print(f"event_catalog lookup failed for {event_id}: {e}")
            continue
        dtc = item.get("dtc_code")
        if not dtc:
            # Event has no DTC (some maintenance events are threshold-only) — skip
            continue
        try:
            ecu_num = _resolve_ecu_from_code(dtc)
        except (ValueError, KeyError):
            missing.append((event_id, dtc))
            continue
        dtcs_by_ecu.setdefault(ecu_num, []).append(dtc)

    if missing:
        print(f"⚠️ DTCs with unresolvable ECU prefix: {missing}")

    # Build UDS_DTC_MAP in long form (with explicit req/resp IDs).
    # uds_dtc_responder.py accepts both short form (auto-assigns IDs from index)
    # and long form; using long form here is more explicit + forward-compatible
    # if the ECU numbering ever changes.
    uds_dtc_map = {}
    for ecu_num, codes in sorted(dtcs_by_ecu.items()):
        ecu_cfg = _ECU_BY_NUMBER[ecu_num]
        uds_dtc_map[f"ECU{ecu_num}"] = {
            "req": ecu_cfg["req"],
            "resp": ecu_cfg["resp"],
            "dtcs": codes,
        }

    # Build signalsToFetch — one entry per ECU being queried.
    # Params are [targetAddress, subfunction, statusMask]:
    # - targetAddress = ECU number (int). FWE's RemoteDiagnosticDataSource
    #   passes this to ExampleUDSInterface.findTargetAddress.
    # - subfunction = 2 → UDS 0x19 0x02 reportDTCByStatusMask
    # - statusMask = -1 → any status (FWE treats -1 specially)
    signals_to_fetch = []
    for ecu_num in sorted(dtcs_by_ecu.keys()):
        signals_to_fetch.append({
            "signalId": _ECU_SIGNAL_ID[ecu_num],
            "functionName": "DTC_QUERY",
            "params": [ecu_num, 2, -1],
            # Fire every 10s — matches the uds-dtc-polling campaign cadence.
            "executionFrequencyMs": 30_000,
            "maxExecutionCount": 0,
        })

    return uds_dtc_map, signals_to_fetch, set(dtcs_by_ecu.keys())


class _EnsureResult(tuple):
    """Return type for _ensure_telemetry_campaign: (campaign_id, created) tuple + reason.

    Existing callers that do ``campaign_id, created = _ensure_telemetry_campaign(vin)``
    work unchanged.  New callers that need the failure reason use ``.reason``.
    """
    def __new__(cls, campaign_id, created, reason=None):
        inst = super().__new__(cls, (campaign_id, created))
        inst.reason = reason
        return inst


def _max_buffer_for_scheme(template: dict) -> int:
    """Return the highest maxSampleCount across all signals in
    ``template['collectionScheme']['signalOptions']``.

    Handles both the stored map shape (signalId -> {maxSampleCount: Decimal})
    and the list shape ([{name: ..., maxSampleCount: ...}]).
    Any missing, None, or non-numeric value is treated as 1.
    Returns 1 when signalOptions is absent or empty.
    """
    _cs = template.get('collectionScheme') or {}
    if not isinstance(_cs, dict):
        return 1
    opts = _cs.get('signalOptions') or []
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


def _ensure_telemetry_campaign(vin):
    """Ensure the vehicle has a RUNNING telemetry campaign before a trip starts.

    ``_ensure_uds_campaign`` states the assumption this function exists to
    guarantee: *"The existing RUNNING campaign continues to drive normal
    telemetry collection."* That assumption silently fails for any vehicle that
    was never given a baseline campaign — FleetWise Edge collects only signals an
    active collection scheme asks for, so with none it reads the CAN bus and
    discards every frame while reporting ``with 0 documents: []`` in its checkin.

    The observable failure is a trip that emits CAN frames, reaches
    ``status: completed``, and materialises zero telemetry and zero trip rows,
    with no error at any layer. See
    ``issues/2026-09-01-trip-simulation-zero-telemetry-no-campaign/``.

    Coverage is satisfied by ANY of:
      * a RUNNING campaign targeting ``vehicle:{vin}``
      * a RUNNING campaign targeting ``all`` (broadcast)
    Fleet-scoped campaigns (``fleet:{id}``) are deliberately NOT counted: the
    caller does not resolve the vehicle's fleet here, and treating an unverified
    fleet campaign as coverage would reintroduce the silent failure this guard
    exists to remove. Worst case we create a redundant per-vehicle row, which is
    harmless and idempotent.

    Returns:
        (campaign_id, created) on success — ``created`` False when coverage
        already existed. ``(None, False)`` if no campaign could be ensured, which
        the caller MUST surface as an error rather than starting a doomed trip.
    """
    camp_table = ddb.Table(f"cms-{STAGE}-campaigns")

    # ── 1. Already covered? ───────────────────────────────────────────────
    # Query the targetArn-index GSI rather than scanning — scan is unpaginated
    # and will miss coverage once the table exceeds one 1 MB page.
    # Coverage predicate: status == "RUNNING" AND targetArn in (vehicle:{vin}, "all").
    # Templates carry status="ACTIVE" — they do NOT count as coverage.
    # SUSPENDED does NOT count — only a live (RUNNING) campaign covers a vehicle.
    # (See decisions.md § "Coverage requires an ACTIVE campaign, which in this schema
    # means status == 'RUNNING'".)
    # Two queries: one for the per-vehicle assignment, one for the broadcast "all".
    try:
        def _query_gsi_running(target_arn):
            """Return the first RUNNING item for target_arn, following pagination.

            Bounded to _GSI_QUERY_MAX_PAGES pages to prevent an infinite loop when
            a client (or a stubbed test) returns a non-advancing LastEvaluatedKey.
            On exhausting the cap, raises RuntimeError so the caller's fail-closed
            except branch refuses the trip start rather than treating the outcome as
            coverage-absent (which would create a baseline instead).
            """
            kwargs = {
                "IndexName": "targetArn-index",
                "KeyConditionExpression": "targetArn = :t",
                "FilterExpression": "#s = :running",
                "ExpressionAttributeNames": {"#s": "status"},
                "ExpressionAttributeValues": {
                    ":t": target_arn,
                    ":running": "RUNNING",
                },
            }
            for page_num in range(1, _GSI_QUERY_MAX_PAGES + 1):
                resp = camp_table.query(**kwargs)
                item = next(iter(resp.get("Items", [])), None)
                if item is not None:
                    return item
                last_key = resp.get("LastEvaluatedKey")
                if not last_key:
                    return None
                kwargs["ExclusiveStartKey"] = last_key
            # Page cap exhausted — coverage undetermined.  Raise so the except
            # branch (not the absent-coverage branch) handles this.
            raise RuntimeError(
                f"_query_gsi_running: page cap ({_GSI_QUERY_MAX_PAGES}) exhausted "
                f"for target_arn={target_arn!r}; coverage undetermined"
            )

        # Check per-vehicle assignment first, then the broadcast "all" row.
        found = _query_gsi_running(f"vehicle:{vin}") or _query_gsi_running("all")
        if found:
            cid = found.get("campaignId", "?")
            print(f"✓ Telemetry campaign already covers {vin}: {cid}")
            return _EnsureResult(cid, False)
    except Exception as e:
        # A query failure must not silently start a doomed trip.
        print(f"⚠ _ensure_telemetry_campaign: coverage query failed for {vin}: "
              f"{type(e).__name__}: {e}")
        return _EnsureResult(None, False)

    # ── 2. Derive from the template, else fall back to the known-good shape ──
    signals_to_collect = None
    scheme = {"type": "TIME_BASED", "periodMs": 30000}
    _tpl_pin = ""
    try:
        t = camp_table.scan(
            FilterExpression="campaignName = :n AND targetArn = :t",
            ExpressionAttributeValues={
                ":n": _TELEMETRY_TEMPLATE, ":t": "template"},
        ).get("Items", [])
        if t:
            tpl = t[0]
            # Legacy decoderManifestId guard (spec 2026-12-07-retire-cms-fleet-model § D4).
            # A pin supersedes; with no pin, ANY non-blank value is LEGACY_MANIFEST_ID
            # (no baseline exemption: there is no baseline manifest any more).
            _tpl_pin = (tpl.get("restrictToDecoderManifest") or "").strip()
            if not _tpl_pin:
                _tpl_legacy_dmid = (tpl.get("decoderManifestId") or "").strip()
                if _tpl_legacy_dmid:
                    print(
                        f"⚠ _ensure_telemetry_campaign: template '{_TELEMETRY_TEMPLATE}' "
                        f"has LEGACY_MANIFEST_ID: {_tpl_legacy_dmid}; "
                        "template unusable — no campaign row will be written"
                    )
                    return _EnsureResult(None, False, reason="LEGACY_MANIFEST_ID")
                else:
                    signals_to_collect = tpl.get("signalsToCollect")
                    scheme = tpl.get("collectionScheme", scheme)
            else:
                signals_to_collect = tpl.get("signalsToCollect")
                scheme = tpl.get("collectionScheme", scheme)
    except Exception as e:
        print(f"⚠ _ensure_telemetry_campaign: template lookup failed: "
              f"{type(e).__name__}: {e}")

    if not signals_to_collect:
        # No template. Refuse rather than invent a signal list — a campaign
        # asking for signals the decoder manifest does not define collects
        # nothing, which is the same silent failure wearing a different hat.
        print(f"⚠ _ensure_telemetry_campaign: no '{_TELEMETRY_TEMPLATE}' template "
              f"row in cms-{STAGE}-campaigns; cannot ensure coverage for {vin}")
        return _EnsureResult(None, False)

    campaign_id = f"{_TELEMETRY_TEMPLATE}-{vin}"
    # Refuse if the template carries a sample buffer > 1.  A buffered scheme
    # must route through /api/v1/campaigns/assign (data-processing), which runs
    # the lake gate and the per-car estimator.  Writing a vehicle:{vin} row here
    # bypasses both checks.  Spec W1 fix F24.1.
    if not isinstance(scheme, dict):
        print(
            f"ERROR _ensure_telemetry_campaign: template {_TELEMETRY_TEMPLATE!r} "
            f"collectionScheme is not a dict (type={type(scheme).__name__!r}); "
            f"must be assigned through /api/v1/campaigns/assign for {vin}; skipping"
        )
        return _EnsureResult(None, False)
    _buf = _max_buffer_for_scheme({"collectionScheme": scheme})
    if _buf > 1:
        print(
            f"ERROR _ensure_telemetry_campaign: template {_TELEMETRY_TEMPLATE!r} "
            f"has maxSampleCount={_buf}; a buffered scheme must be assigned "
            f"through /api/v1/campaigns/assign for {vin}; skipping"
        )
        # No reason on purpose (review m2b c2): the trip-start 409 then says no_telemetry_campaign, which is what the
        # CS portal's quick-assign button keys on, and that button posts this template to /campaigns/assign, the
        # route that runs the lake and per-car checks.
        return _EnsureResult(None, False)
    if "dataPartitions" in scheme:
        print(
            f"ERROR _ensure_telemetry_campaign: template {_TELEMETRY_TEMPLATE!r} "
            f"has store-and-forward dataPartitions; a store-and-forward campaign "
            f"must be assigned through /api/v1/campaigns/assign for {vin}; skipping"
        )
        return _EnsureResult(None, False)
    # The row carries no decoderManifestId (retire D4); a pin is copied as is.
    item = {
        "campaignId": campaign_id,
        "campaignName": _TELEMETRY_TEMPLATE,
        "targetArn": f"vehicle:{vin}",
        "status": "RUNNING",
        "collectionScheme": scheme,
        "signalsToCollect": signals_to_collect,
        "signalCount": len(signals_to_collect),
        "category": "telemetry",
        "description": (
            f"Baseline telemetry campaign auto-ensured at trip start for {vin}"
        ),
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "source": "_ensure_telemetry_campaign",
        "owner": "platform",
    }
    if _tpl_pin:
        item["restrictToDecoderManifest"] = _tpl_pin
    try:
        camp_table.put_item(Item=item)
        print(f"✓ Ensured baseline telemetry campaign {campaign_id} for {vin} "
              f"({len(signals_to_collect)} signals, pin={_tpl_pin!r})")
        return _EnsureResult(campaign_id, True)
    except Exception as e:
        print(f"⚠ Failed to ensure telemetry campaign {campaign_id}: "
              f"{type(e).__name__}: {e}")
        return _EnsureResult(None, False)


def _ensure_uds_campaign(vin, signals_to_fetch, ecus_in_play, sim_id):
    """Upsert an ephemeral per-vehicle campaign row that adds the UDS
    signalsToFetch to what CampaignSyncProcessor will deliver to FWE.

    We don't modify the user's existing RUNNING campaign — instead we
    create a second, trip-specific campaign row with the same decoder
    manifest but augmented with the DTC fetch actions. The existing
    RUNNING campaign continues to drive normal telemetry collection.

    Args:
        vin: vehicle VIN (the FWE thing name).
        signals_to_fetch: list of dicts from _build_uds_dtc_map.
        ecus_in_play: set of ECU numbers being queried.
        sim_id: simulation UUID (used to tag the ephemeral campaign
            for future cleanup).

    Returns:
        The campaign_id (string) that was created.
    """
    if not signals_to_fetch:
        return None

    camp_table = ddb.Table(f"cms-{STAGE}-campaigns")
    campaign_id = f"uds-dtc-{vin[:12]}-{sim_id}"

    # signalsToCollect: the 9 DTC_INFO signals that this campaign fetches.
    # Without these, FWE will fire the DTC_QUERY actions but won't actually
    # collect the resulting string values into captured_signals.
    signals_to_collect = [_ECU_SIGNAL_ID[n] for n in sorted(ecus_in_play)]

    # Match the shape CampaignSyncProcessor.buildScheme expects.
    # Reuse the same decoder manifest name as the default fleet campaign
    # so FWE matches the decoder_sync_id correctly.
    item = {
        "campaignId": campaign_id,
        "targetArn": f"vehicle:{vin}",
        "status": "RUNNING",
        "campaignName": campaign_id,
        "collectionScheme": {"type": "TIME_BASED", "periodMs": 30000},
        "signalsToCollect": signals_to_collect,
        "signalsToFetch": signals_to_fetch,
        "signalCount": len(signals_to_collect),
        "description": f"Ephemeral UDS-DTC campaign for sim {sim_id}, ECUs={sorted(ecus_in_play)}",
        "createdAt": datetime.now(timezone.utc).isoformat(),
        "simulationId": sim_id,  # for future cleanup in _stop
        "owner": "platform",
    }
    try:
        camp_table.put_item(Item=item)
        print(f"✓ Ephemeral UDS campaign: {campaign_id} "
              f"(ECUs={sorted(ecus_in_play)}, fetches={len(signals_to_fetch)})")
        return campaign_id
    except Exception as e:
        print(f"⚠ Failed to write ephemeral UDS campaign {campaign_id}: {e}")
        return None


def _suspend_uds_campaigns_for_sim(sim_id):
    """Suspend ephemeral UDS-DTC campaign rows tagged with this sim_id.

    Cleans up the per-run campaigns created by ``_ensure_uds_campaign`` in
    ``_start``. Not calling this leaks campaign rows that continue polling
    forever against ``DataFetchManager``, worsening dispatch contention and
    silently pinning UDS poll cadence for the affected vehicle (backlog row
    "Ephemeral campaign leak", filed 2026-08-06 from the parked-DTC
    injection closeout — 4 leaked rows found in staging, oldest from
    2026-06-23).

    SUSPENDs rather than deletes: the sim Lambda's IAM grant on
    ``cms-{stage}-campaigns`` does NOT include ``dynamodb:DeleteItem`` —
    only GetItem/Query/Scan/UpdateItem/PutItem. Hard deletes fail silently
    (AccessDenied swallowed by the except clause below), which is exactly why
    campaigns were accumulating. SUSPEND sets status to "SUSPENDED" via
    UpdateItem (already granted) and preserves the audit trail.
    See issues/2026-09-23-per-run-dtc-campaigns-accumulate-unbounded/.

    Name guard: only rows whose campaignId starts with "uds-dtc-" are
    touched. This is defence-in-depth — simulationId already scopes to this
    run's rows, and the scan filter means non-DTC campaigns sharing this
    sim_id (if any ever existed) are skipped rather than suspended.

    Failures here MUST NOT break the user-visible stop response, mirroring
    the existing agent-stop_task error handling in ``_stop``. Logged and
    swallowed.

    Args:
        sim_id: simulation UUID whose ephemeral UDS-DTC campaigns to suspend.
    """
    camp_table = ddb.Table(f"cms-{STAGE}-campaigns")
    suspended = 0
    scan_kwargs = {
        "FilterExpression": "simulationId = :sid",
        "ExpressionAttributeValues": {":sid": sim_id},
        "ProjectionExpression": "campaignId, #s",
        "ExpressionAttributeNames": {"#s": "status"},
    }
    try:
        while True:
            resp = camp_table.scan(**scan_kwargs)
            for entry in resp.get("Items", []):
                cid = entry.get("campaignId")
                # Name guard: only touch uds-dtc-* rows. Defence-in-depth on
                # top of the simulationId filter — any non-DTC row that somehow
                # carries this sim_id is left alone.
                if not cid or not cid.startswith("uds-dtc-"):
                    continue
                if entry.get("status") == "SUSPENDED":
                    continue  # already done; idempotent skip
                try:
                    # attribute_exists: a row deleted between the scan and this
                    # write must not be re-created as an ownerless SUSPENDED
                    # phantom (UpdateItem upserts by default).
                    camp_table.update_item(
                        Key={"campaignId": cid},
                        UpdateExpression="SET #s = :s",
                        ConditionExpression="attribute_exists(campaignId)",
                        ExpressionAttributeNames={"#s": "status"},
                        ExpressionAttributeValues={":s": "SUSPENDED"},
                    )
                    print(f"✓ Suspended ephemeral UDS campaign: {cid}")
                    suspended += 1
                except Exception as e:
                    print(f"⚠ Failed to suspend campaign {cid}: "
                          f"{type(e).__name__}: {e}")
            last = resp.get("LastEvaluatedKey")
            if not last:
                break
            scan_kwargs["ExclusiveStartKey"] = last
    except Exception as e:
        # Scan or paginate failed. Log and return — do not let campaign
        # cleanup break the user-visible stop response.
        print(f"_suspend_uds_campaigns_for_sim({sim_id}): scan failed: "
              f"{type(e).__name__}: {e}")
        return

    if suspended == 0:
        print(f"_suspend_uds_campaigns_for_sim({sim_id}): no ephemeral "
              "UDS campaigns found (mqtt_direct sims or no DTC injection).")


# Maximum age for an ``intent_pending`` sim row before the sweep treats it
# as stale and proceeds to suspend its campaigns.  An intent older than this
# means the ECS task probably never launched.
_INTENT_PENDING_MAX_AGE_S = 600  # 10 minutes
# Warm-agent (reuse-path) runs can't be checked through ECS: the row's taskArn is
# the agent's task, which outlives the run. Longest planned run: 5 trips x 60 GPS
# points x 15 s ~ 75 min plus gaps; 2 h leaves headroom. A same-VIN start more than
# 2 h into a still-live warm run would suspend its DTC campaign (accepted).
_WARM_RUN_MAX_AGE_S = 2 * 3600


def _sim_row_younger_than(sim_row, max_age_s):
    """True if the sim row's startTime parses and is younger than max_age_s."""
    start_str = sim_row.get("startTime")
    if not start_str:
        return False
    try:
        start_dt = datetime.fromisoformat(str(start_str).replace("Z", "+00:00"))
    except Exception:
        return False
    if start_dt.tzinfo is None:
        start_dt = start_dt.replace(tzinfo=timezone.utc)
    return (datetime.now(timezone.utc) - start_dt).total_seconds() < max_age_s


def _is_sim_still_live_for_sweep(sim_id, sim_row, cache):
    """Return True only when the owning sim is confirmed still in-progress.

    Used by ``_suspend_stale_uds_campaigns_for_vin`` to decide whether to skip
    a campaign row whose owning sim reports ``running`` or ``intent_pending``.
    Trusting the row status alone is insufficient (N3 finding, review cycle 2):
    a fresh-path run whose page was closed keeps status ``running`` until ECS
    reconciliation fires, and an ``intent_pending`` entry can go stale if the
    ECS launch never happened.

    ``running`` rows (fresh path): calls ECS DescribeTasks on the row's
    ``taskArn``. Finished only on lastStatus STOPPED or a MISSING failure; any
    other status (PENDING, PROVISIONING, RUNNING, ...) or an ECS error → live,
    so the sweep skips (review cycle 3, W2). ``running`` rows on the warm-agent
    path (taskArn == agentTaskArn) or with no taskArn: an age bound on
    ``startTime`` (``_WARM_RUN_MAX_AGE_S``), because the agent task outlives the
    run (review cycle 3, W1).

    ``intent_pending`` rows: applies an age bound on ``startTime``.  An intent
    older than ``_INTENT_PENDING_MAX_AGE_S`` is treated as stale (ECS task
    never launched).

    Results are cached by sim_id so multiple campaign entries sharing the same
    owning sim only trigger one ECS call.

    Args:
        sim_id: simulation UUID (key for the cache).
        sim_row: DynamoDB Item dict for the sim row.
        cache: mutable dict passed in by the caller; mutated in place.
    Returns:
        bool — True if the sim is confirmed still in-progress; False if stale
        or unconfirmable.
    """
    if sim_id in cache:
        return cache[sim_id]

    sim_status = sim_row.get("status", "")

    if sim_status == "running":
        task_arn = sim_row.get("taskArn")
        agent_arn = sim_row.get("agentTaskArn")
        if not task_arn or (agent_arn and task_arn == agent_arn):
            # W1 (review cycle 3): on the warm-agent reuse path the row's taskArn
            # IS the agent's task, which stays RUNNING after the run ends (the
            # presence loop leaves the row `running` when run_trips raises), so ECS
            # cannot say whether the RUN is live. Bound it by age instead. A row
            # with no taskArn has nothing to ask ECS about; same bound.
            live = _sim_row_younger_than(sim_row, _WARM_RUN_MAX_AGE_S)
            cache[sim_id] = live
            return live
        try:
            resp = ecs.describe_tasks(cluster=CLUSTER, tasks=[task_arn])
        except Exception as e:
            # W2 (review cycle 3): an unreadable status is not evidence the run
            # ended. Skipping leaves the cleanup to a later sweep (a gap the
            # module already accepts); suspending would cut a live DTC session.
            print(f"⚠ Pre-run sweep: ecs.describe_tasks for {sim_id!r} "
                  f"raised {type(e).__name__}: {e}; treating as live (skip)")
            cache[sim_id] = True
            return True
        tasks = resp.get("tasks") or []
        failures = resp.get("failures") or []
        if tasks:
            # Finished only on STOPPED, matching _status/_list. PENDING,
            # PROVISIONING, ACTIVATING, RUNNING, DEACTIVATING and STOPPING all
            # count as live.
            live = tasks[0].get("lastStatus") != "STOPPED"
        else:
            # Task not found (ECS forgets stopped tasks after ~1 h) → finished.
            # An empty response with no MISSING failure is unexplained → skip.
            live = not any(f.get("reason") == "MISSING" for f in failures)
        cache[sim_id] = live
        return live

    if sim_status == "intent_pending":
        start_str = sim_row.get("startTime")
        if start_str:
            try:
                start_dt = datetime.fromisoformat(start_str.replace("Z", "+00:00"))
                age_s = (datetime.now(timezone.utc) - start_dt).total_seconds()
                live = age_s < _INTENT_PENDING_MAX_AGE_S
            except Exception:
                live = False
        else:
            live = False
        cache[sim_id] = live
        return live

    # Completed, unknown, or any other status → not live.
    cache[sim_id] = False
    return False


def _suspend_uds_campaigns_for_sims(sim_ids):
    """Batch variant of ``_suspend_uds_campaigns_for_sim`` for a set of sim IDs.

    Scans the campaigns table once for the whole batch, rather than once per
    sim.  Called by ``_list``'s reconciliation path which may complete several
    sims in a single GET /list call.

    Args:
        sim_ids: iterable of simulation UUIDs whose ephemeral UDS-DTC campaigns
                 to suspend.
    """
    sim_ids = list(sim_ids)
    if not sim_ids:
        return
    camp_table = ddb.Table(f"cms-{STAGE}-campaigns")
    # Build FilterExpression: simulationId IN (:s0, :s1, ...)
    expr_vals = {f":sid{i}": sid for i, sid in enumerate(sim_ids)}
    in_clause = ", ".join(expr_vals.keys())
    scan_kwargs = {
        "FilterExpression": f"simulationId IN ({in_clause})",
        "ExpressionAttributeValues": expr_vals,
        "ProjectionExpression": "campaignId, #s",
        "ExpressionAttributeNames": {"#s": "status"},
    }
    suspended = 0
    try:
        while True:
            resp = camp_table.scan(**scan_kwargs)
            for entry in resp.get("Items", []):
                cid = entry.get("campaignId")
                if not cid or not cid.startswith("uds-dtc-"):
                    continue
                if entry.get("status") == "SUSPENDED":
                    continue
                try:
                    # attribute_exists: never upsert a phantom row (see
                    # _suspend_uds_campaigns_for_sim).
                    camp_table.update_item(
                        Key={"campaignId": cid},
                        UpdateExpression="SET #s = :s",
                        ConditionExpression="attribute_exists(campaignId)",
                        ExpressionAttributeNames={"#s": "status"},
                        ExpressionAttributeValues={":s": "SUSPENDED"},
                    )
                    suspended += 1
                except Exception as e:
                    print(f"⚠ _suspend_uds_campaigns_for_sims: suspend {cid} failed: "
                          f"{type(e).__name__}: {e}")
            last = resp.get("LastEvaluatedKey")
            if not last:
                break
            scan_kwargs["ExclusiveStartKey"] = last
    except Exception as e:
        print(f"_suspend_uds_campaigns_for_sims: scan failed: "
              f"{type(e).__name__}: {e}")
        return

    if suspended:
        print(f"_suspend_uds_campaigns_for_sims: suspended {suspended} campaign(s) "
              f"across {len(sim_ids)} completed sim(s)")


def _suspend_stale_uds_campaigns_for_vin(vin):
    """Suspend any existing uds-dtc-<vin[:12]>-* campaigns for this vehicle.

    Called in ``_start`` just before ``_ensure_uds_campaign`` so that stale
    per-run campaigns from previous runs stop collecting before the new run's
    campaign is created. Without this, each new run adds another RUNNING
    per-run row and old ones never stop.
    See issues/2026-09-23-per-run-dtc-campaigns-accumulate-unbounded/.

    Scope rules (mutation-tested):
    - VIN scope: campaignId must start with ``uds-dtc-{vin[:12]}-`` — the
      first 12 chars of the VIN are baked into the name by _ensure_uds_campaign.
      Scope is actually enforced by ``KeyConditionExpression targetArn =
      vehicle:{full VIN}``; the VIN-prefix guard is defence-in-depth only and
      would *not* reliably separate same-prefix VINs (e.g. all Meridian VINs
      share ``MRDN00000000``).  Do not replace the GSI Query with a prefix-
      filtered Scan.
    - Name scope: the prefix implicitly enforces that only per-run DTC
      campaigns (not standing uds-dtc-polling-<vin> rows or any other
      campaign type) are touched.
    - In-progress exclusion: rows whose ``simulationId`` sim row is still
      ``running`` or ``intent_pending`` are skipped — suspending the in-flight
      run's campaign mid-trip would break an ongoing DTC session.

    Uses the ``targetArn-index`` GSI — a bounded Query rather than a full-table
    Scan. UpdateItem is already in the Lambda IAM grant; no CDK change needed.

    Failures are logged and swallowed; they must not block _start.

    Args:
        vin: vehicle VIN whose stale per-run UDS-DTC campaigns to suspend.
    """
    camp_table = ddb.Table(f"cms-{STAGE}-campaigns")
    target_arn = f"vehicle:{vin}"
    # Prefix that exactly identifies this vehicle's per-run DTC campaigns.
    # vin[:12] matches _ensure_uds_campaign's naming — campaign_id = f"uds-dtc-{vin[:12]}-{sim_id}"
    vin_prefix = f"uds-dtc-{vin[:12]}-"
    suspended = 0
    query_kwargs = {
        "IndexName": "targetArn-index",
        "KeyConditionExpression": "targetArn = :arn",
        "ExpressionAttributeValues": {":arn": target_arn},
        "ProjectionExpression": "campaignId, #s, simulationId",
        "ExpressionAttributeNames": {"#s": "status"},
    }
    try:
        while True:
            resp = camp_table.query(**query_kwargs)
            _sim_live_cache: dict = {}   # avoids duplicate ECS calls per sim within one sweep
            for entry in resp.get("Items", []):
                cid = entry.get("campaignId", "")
                # VIN + name scope guard — only per-run DTC rows for this exact vehicle.
                if not cid.startswith(vin_prefix):
                    continue
                if entry.get("status") == "SUSPENDED":
                    continue
                # Confirm the owning sim is still in-progress before skipping.
                # Trusting the DDB status alone is not enough: a fresh-path run
                # whose page was closed keeps ``running`` until ECS reconciliation
                # fires; an ``intent_pending`` entry can go stale if the task never
                # launched.  Ask ECS (for running rows) or check age (intent_pending).
                owning_sim_id = entry.get("simulationId")
                if owning_sim_id:
                    try:
                        sim_row = SIM_TABLE.get_item(
                            Key={"simulationId": owning_sim_id}
                        ).get("Item", {})
                        sim_status = sim_row.get("status", "")
                        if sim_status in ("running", "intent_pending"):
                            if _is_sim_still_live_for_sweep(
                                owning_sim_id, sim_row, _sim_live_cache
                            ):
                                print(f"⏭ Pre-run sweep: skipping {cid} — "
                                      f"owning sim {owning_sim_id!r} confirmed "
                                      f"live ({sim_status!r})")
                                continue
                            print(f"⚠ Pre-run sweep: {cid} — owning sim "
                                  f"{owning_sim_id!r} has stale {sim_status!r} "
                                  f"status (ECS stopped or intent expired); suspending")
                    except Exception as _se:
                        # Unknown liveness: skip, as for an ECS error. A false
                        # "finished" would break a live DTC session; a false
                        # "live" only leaves the row for the next start.
                        print(f"⚠ Pre-run sweep: sim status check for "
                              f"{owning_sim_id!r} failed: {_se}; skipping {cid}")
                        continue
                try:
                    # attribute_exists: never upsert a phantom row (see
                    # _suspend_uds_campaigns_for_sim).
                    camp_table.update_item(
                        Key={"campaignId": cid},
                        UpdateExpression="SET #s = :s",
                        ConditionExpression="attribute_exists(campaignId)",
                        ExpressionAttributeNames={"#s": "status"},
                        ExpressionAttributeValues={":s": "SUSPENDED"},
                    )
                    print(f"✓ Pre-run sweep: suspended stale UDS campaign {cid}")
                    suspended += 1
                except Exception as e:
                    print(f"⚠ Pre-run sweep: suspend {cid} failed: "
                          f"{type(e).__name__}: {e}")
            last = resp.get("LastEvaluatedKey")
            if not last:
                break
            query_kwargs["ExclusiveStartKey"] = last
    except Exception as e:
        print(f"_suspend_stale_uds_campaigns_for_vin({vin!r}): "
              f"{type(e).__name__}: {e}")
        return

    if suspended:
        print(f"_suspend_stale_uds_campaigns_for_vin: suspended {suspended} "
              f"stale campaign(s) for {vin}")


def _resolve_assigned_driver(vehicle_id):
    """Return the driverId currently assigned to vehicle_id, or None.

    Authoritative source is `drivers.assignedVehicleId` — a driver is
    "assigned" when their row points at this vehicle. Mirrors the reverse-
    scan the UI's /api/v1/vehicles/{id} route does (see
    modules/cms_ui/source/handlers/main_api/index.py :: fetch_assigned_driver).

    When multiple drivers point at the same vehicle (data quirk; shouldn't
    normally happen), pick the one with highest safetyScore. This matches
    the UI tiebreak exactly so the CMS UI and the simulator agree on the
    "primary" driver.

    Returns None if no driver is assigned OR if the drivers table isn't
    readable from this Lambda for any reason — callers should fall back to
    their configured selection mode in that case.

    NOTE: we paginate the full scan rather than using a Limit. DDB's
    FilterExpression evaluates AFTER the page-size limit is applied, so a
    `Limit=50` scan on a 75-row table may only check the first 50 rows
    and miss a matching driver that happens to live in the second page.
    Drivers table is small (~75 rows), so a single paginated pass is fast.
    """
    if not vehicle_id:
        return None
    try:
        drivers_tbl = ddb.Table(f"cms-{STAGE}-storage-drivers")
        items = []
        kwargs = {
            "FilterExpression": "assignedVehicleId = :vid",
            "ExpressionAttributeValues": {":vid": vehicle_id},
            "ProjectionExpression": "driverId, safetyScore",
        }
        resp = drivers_tbl.scan(**kwargs)
        items.extend(resp.get("Items", []))
        # Bound pagination defensively — >10 rounds on a drivers table this
        # small would indicate something is very wrong, and we'd rather
        # return a partial answer than spin forever.
        for _ in range(10):
            if "LastEvaluatedKey" not in resp:
                break
            kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
            resp = drivers_tbl.scan(**kwargs)
            items.extend(resp.get("Items", []))

        if not items:
            return None

        def _score(it):
            try:
                return float(it.get("safetyScore", 0) or 0)
            except (TypeError, ValueError):
                return 0.0

        best = max(items, key=_score)
        return best.get("driverId")
    except Exception as e:
        print(f"_resolve_assigned_driver({vehicle_id!r}): {type(e).__name__}: {e}")
        return None


def _get_cert_launch_override(vehicle_id, cert_table):
    """Return a cert-init containerOverride dict, or a failure response dict (has 'statusCode').

    Spec § D3. Reads only row metadata via ProjectionExpression — the Lambda never
    loads key material. Returns 409 certificate_store_out_of_sync when certSecretArn is
    absent or certSecretCertificateId != certificateId. Returns 400 when the row is absent.
    On success returns {'cert_init_override': {...}, 'vin': <str|None>} so the caller
    can add cert-init to containerOverrides and optionally update its vin variable.

    Callers: _start (fwe mode, fresh-agent path) and _agent_start.
    No override value may carry a PEM block — test item 1 pins this.
    """
    try:
        resp = cert_table.get_item(
            Key={"vehicleId": vehicle_id},
            ProjectionExpression=_CERT_ROW_METADATA_PROJECTION,
        )
    except Exception as e:
        return _resp(400, {
            "success": False,
            "error": f"Cert table lookup failed for {vehicle_id}: {e}",
        })
    item = resp.get("Item")
    if not item:
        return _resp(400, {
            "success": False,
            "error": (
                f"No certificate found for {vehicle_id}. "
                "Check vehicle-certificates table."
            ),
        })
    cert_secret_arn = item.get("certSecretArn")
    cert_secret_cert_id = item.get("certSecretCertificateId")
    certificate_id = item.get("certificateId")
    if not cert_secret_arn or cert_secret_cert_id != certificate_id:
        return _resp(409, {
            "success": False,
            "reason": "certificate_store_out_of_sync",
            "error": (
                f"Vehicle {vehicle_id} has not been migrated to Secrets Manager delivery "
                f"(certSecretArn missing or certSecretCertificateId mismatch). "
                f"Run: python deployment/scripts/migrate_vehicle_cert_secrets.py "
                f"--stage {STAGE} --phase copy --apply"
            ),
        })
    return {
        "cert_init_override": {
            "name": "cert-init",
            "environment": [
                {"name": "CERT_SECRET_ARN", "value": cert_secret_arn},
                {"name": "EXPECTED_CERTIFICATE_ID", "value": certificate_id},
            ],
        },
        "vin": item.get("vin"),
    }


def _build_fwe_container_overrides(vehicle_id, vin, can_iface, fuel_type="", *, idle_coords,
                                   edge_path=None, driver_id=None):
    """Return the (fwe_agent_override, vehicle_ecu_override) pair for a new fwe-agent task.

    Both launch paths that start an fwe-agent task — _start (fresh-agent branch) and
    _agent_start — must supply BOTH overrides so the vehicle-ecu sidecar has an explicit
    vehicle identity and the correct vcan interface.  Without the vehicle-ecu override the
    sidecar falls through to "Getting active vehicles from database"
    (realtime_telemetry_simulator.py) and binds to an arbitrary vehicle, corrupting
    telemetry and misrouting commands (Fix Group 8 / Fix Group 9,
    spec 2026-08-04-cms-vehicle-trip-lifecycle-split).

    The caller is responsible for supplying cert_pem, private_key, iot_endpoint, and the
    fwe-agent-specific env vars (CERTIFICATE, PRIVATE_KEY, ENDPOINT_URL, TOPIC_PREFIX) in
    the returned fwe_agent_override — those are per-path and should NOT be added here.

    HARD GATE: do NOT add CERTIFICATE or PRIVATE_KEY to the vehicle_ecu_override here.
    The presence loop obtains credentials via the ECS task IAM role (DynamoDB Scan on
    vehicle-certificates + iot:DescribeEndpoint).  See security review Cycle 1, Warning 2.

    Args:
        vehicle_id: The vehicleId string (e.g. "MRDN0000000000014").
        vin:        The VIN string used as the fwe-agent VEHICLE_NAME.
        can_iface:  The vcan interface name (e.g. "vcan2").  MUST already be resolved by
                    the caller — this helper never defaults to vcan0 on failure (Bug 3 of
                    issues/2026-05-29-cms-sim-fwe-lifecycle-and-lookup-hardening).
        fuel_type:  The registry fuelType string (e.g. "hybrid", "electric").  Passed
                    through to --vehicle-config so vehicle_is_ev() can use it instead
                    of the crc32 hash fallback (issue 2026-10-06-sim-powertrain-chosen-by-hash).
        idle_coords: Required (lat, lng) where the sidecar idles, passed as
                    --city-lat/--city-lng. Without them it idles at its argparse default,
                    New York (40.7128, -74.0060), which becomes the car's live position.
                    Required here, not appended by each caller, because _start's
                    fresh-agent branch was the second path to forget them
                    (issues/2026-11-04-hand-started-agent-idles-in-new-york/,
                    issues/2026-11-11-trip-start-agent-idles-in-new-york/). Raises
                    ValueError unless _usable_coords accepts the pair.
        edge_path:  `CMS_EDGE_PATH` of the revision run_task will start (_launch_revision).
                    "fwe-only" gets the FWE-only command (--presence-local
                    --body-cmd-responder --sovd-socket, no --commands-mqtt); anything
                    else gets the old revision's command, byte for byte.
        driver_id:  The car's driver. On "fwe-only" a non-empty value goes into the
                    --vehicle-config entry as "driverId", so the idle car's trips carry
                    it without a drivers Scan (FweCarTaskRole has none; spec D10).
                    Ignored on the old revision, whose command stays byte for byte.
    Returns:
        (fwe_agent_base_override, vehicle_ecu_override) — two dicts ready to append to
        containerOverrides.  The fwe_agent_base_override carries only the identity env vars
        (VEHICLE_NAME, CAN_BUS0); the caller must merge in the credential/endpoint env vars.
    """
    try:
        lat, lng = idle_coords
    except (TypeError, ValueError):
        raise ValueError("idle_coords must be a (latitude, longitude) pair") from None
    coords = _usable_coords(lat, lng)
    if coords is None:
        raise ValueError("idle_coords must be a usable (latitude, longitude) pair")
    _vehicle_cfg_entry = {"vehicleId": vehicle_id, "vin": vin, "fuelType": fuel_type}
    _cfg_driver = _intent_driver_id({"driver_id": driver_id})
    if edge_path == EDGE_PATH_FWE_ONLY and _cfg_driver:
        _vehicle_cfg_entry["driverId"] = _cfg_driver
    vehicle_ecu_vehicle_config = json.dumps([_vehicle_cfg_entry])
    if edge_path == EDGE_PATH_FWE_ONLY:
        # The FWE-only revision (spec 2026-12-10 T4.4): no second MQTT client. The
        # override replaces the task definition's command, so it carries the new flags
        # itself (Group 4 review cycle 1, Critical 1).
        mode_args = [
            "--mode", "can",
            "--skip-mqtt",
            "--presence-local",
            "--body-cmd-responder",
            "--sovd-socket", VEHICLE_ECU_SOVD_SOCKET,
        ]
    else:
        mode_args = [
            "--mode", "can",
            "--skip-mqtt",
            "--commands-mqtt",
        ]
    vehicle_ecu_override = {
        "name": "vehicle-ecu",
        "command": [
            "python3", "realtime_telemetry_simulator.py",
            *mode_args,
            "--trips", "0",
            "--vehicles", "1",
            "--vehicle-config", vehicle_ecu_vehicle_config,
            "--city-lat", _argv_coord(coords[0]),
            "--city-lng", _argv_coord(coords[1]),
        ],
        "environment": [
            {"name": "CAN_BUS0", "value": can_iface},
            # HARD GATE: CERTIFICATE and PRIVATE_KEY must NOT be listed here.
        ],
    }
    fwe_agent_base_override = {
        "name": "fwe-agent",
        "environment": [
            {"name": "VEHICLE_NAME", "value": vin},
            {"name": "CAN_BUS0", "value": can_iface},
            # Caller appends: ENDPOINT_URL, CERTIFICATE, PRIVATE_KEY, TOPIC_PREFIX
        ],
    }
    return fwe_agent_base_override, vehicle_ecu_override


def _resolve_rule_name(config: dict) -> str:
    """Return the MSK rule name to pass to the sim worker.

    Follows the config.get(<key>, <default>) pattern used for trips / city /
    route_length immediately above in _start().  A caller-supplied rule_name is
    validated against _ALLOWED_RULE_SUFFIXES (T7.6 constraint: known product
    rule names only, not a regex or prefix).  Any value not on the allowlist —
    including arbitrary attacker strings — falls back to the CMS-native default.

    The CMS-native default IS the regression guard (spec R6): changing it here
    without updating the test baseline would break test_a immediately.
    """
    default = f"cms_{STAGE}_iot_msk_rule"
    raw = config.get("rule_name", None)
    if not isinstance(raw, str) or not raw:
        return default
    # Allowlist check: rule_name must be exactly cms_{STAGE}_{suffix} for a
    # known suffix.  No substring / regex / prefix matching — full equality only.
    allowed = {f"cms_{STAGE}_{suffix}" for suffix in _ALLOWED_RULE_SUFFIXES}
    if raw in allowed:
        return raw
    return default


_LIVE_TIER_ALLOWED_FLAGS = {
    "--min-soc", "--start-soc", "--charge-plan",
    "--city-lat", "--city-lng", "--random-maintenance-rate",
    "--no-progressive-degradation",
    "--exit-after-trips",
    "--trip-miles",
}

#: Bounds on --trip-miles (6.6a F3). The planner's longest drive is a one-trip rental
#: booking, trips_per_day x miles_per_trip = 50 mi today; a lambda test pins that the
#: duty cycle stays under this bound.
_LIVE_TIER_TRIP_MILES_MAX = 100.0


def _validate_live_tier_extra_args(extra_args):
    """Validate extra_args from a live_tier dict.  Returns _resp(400,...) on error, None on success."""
    import re as _re
    i = 0
    while i < len(extra_args):
        flag = extra_args[i]
        if not isinstance(flag, str) or not flag.startswith("--"):
            return _resp(400, {"error": f"live_tier extra_args: invalid token {flag!r}"})
        if flag not in _LIVE_TIER_ALLOWED_FLAGS:
            return _resp(400, {"error": f"live_tier extra_args: disallowed flag {flag!r}"})
        if flag == "--no-progressive-degradation":
            i += 1
            continue
        if flag == "--exit-after-trips":
            i += 1
            continue
        # All remaining allowed flags take one argument
        i += 1
        if i >= len(extra_args):
            return _resp(400, {"error": f"live_tier extra_args: {flag} requires a value"})
        val = extra_args[i]
        if flag in ("--min-soc", "--start-soc"):
            try:
                n = float(val)
            except (TypeError, ValueError):
                return _resp(400, {"error": f"live_tier extra_args: {flag} must be a number"})
            if not (15 <= n <= 100):
                return _resp(400, {"error": f"live_tier extra_args: {flag} must be 15..100"})
        elif flag == "--random-maintenance-rate":
            if str(val) != "0":
                return _resp(400, {"error": f"live_tier extra_args: --random-maintenance-rate only accepts 0"})
        elif flag == "--trip-miles":
            try:
                n = float(val)
            except (TypeError, ValueError):
                return _resp(400, {"error": f"live_tier extra_args: {flag} must be a number"})
            if not (0 < n <= _LIVE_TIER_TRIP_MILES_MAX):  # NaN fails every comparison
                return _resp(400, {"error": f"live_tier extra_args: {flag} must be in (0, {_LIVE_TIER_TRIP_MILES_MAX:g}]"})
        elif flag == "--city-lat":
            try:
                n = float(val)
            except (TypeError, ValueError):
                return _resp(400, {"error": f"live_tier extra_args: {flag} must be a number"})
            if not (-90 <= n <= 90):
                return _resp(400, {"error": f"live_tier extra_args: {flag} must be -90..90"})
        elif flag == "--city-lng":
            try:
                n = float(val)
            except (TypeError, ValueError):
                return _resp(400, {"error": f"live_tier extra_args: {flag} must be a number"})
            if not (-180 <= n <= 180):
                return _resp(400, {"error": f"live_tier extra_args: {flag} must be -180..180"})
        # --charge-plan: any string value (JSON array) — no further validation needed
        i += 1
    return None


def _live_tier_tags(live_tier):
    """Return the two ECS tags required for every live-tier run_task call.

    ECS TagValue allows only [\\p{L}\\p{Z}\\p{N}_.:/=+\\-@]* (botocore ecs model).
    The plan_item uses '#' as separator (e.g. '2026-10-09#VEH-001#001'); we
    normalise to '/' so the value is always valid without changing any consumer
    (no consumer parses the tag yet).
    """
    return [
        {"key": "cms:tier", "value": "live"},
        {"key": "LivePlanItem", "value": live_tier["plan_item"].replace("#", "/")},
    ]


#: `/start` options that only the separate fwe-simulator trip task's argv can carry
#: (a trip intent has no field for them). A fresh FWE run that asks for one keeps the
#: old two-task launch; every other single-car fresh run hands its trip to the new
#: agent's own sidecar (_fresh_trip_on_sidecar).
_ARGV_ONLY_START_FLAGS = (
    "force_tire_blowout", "force_engine_overheat", "force_battery_critical",
    "force_brake_failure", "force_oil_pressure_low", "force_maintenance_alert",
    "tire_fast_leak", "tire_gradual_leak", "tire_overheat",
    "critical_scenario",
)

#: Critical events stage 2a scenarios a /start may ask for (``critical_scenario``); each is a
#: realtime_telemetry_simulator --scenario preset and rides the fwe-simulator task argv
#: (spec 2026-12-10-critical-events-stage-2 T2.3). Anything else is refused with 400.
_CRITICAL_SCENARIOS = (
    "oil_pressure_lost", "charging_system_failed", "ev_battery_heating_fast",
    "motor_overheat", "transmission_overheat", "stranded_hazards", "stranded_hazards_depot",
    "running_dry_fuel", "running_dry_soc", "dead_12v_parked",
    # Stage 2b (D10, T6.1b): impact spike, crash 1407 latched, stopped.
    "crash",
    # Stage 2b W0 (deploy-plan-2b.md): the simulator's CE2B_SCENARIO_NAMES.
    "tire_blowout", "wheel_vibration_severe", "engine_stalled_moving", "tire_sensor_fault",
)
#: Geofencing (spec 2026-12-12-geofencing T4.4): mirrors the simulator's
#: GEOFENCE_SCENARIO_NAMES (test_tire_flags_argv.py checks they are equal).
_GEOFENCE_CRITICAL_SCENARIOS = (
    "fence_route", "fence_dwell", "fence_speeding", "towed", "missed_arrival",
)
_CRITICAL_SCENARIOS += _GEOFENCE_CRITICAL_SCENARIOS

#: Optional fence parameters of a /start (config key, simulator CLI flag, bounds); a bool has
#: bounds None. Validated in _start, passed to the fwe-simulator argv only with a geofence
#: ``critical_scenario`` (that option rides the trip task argv, never a trip intent).
_GEOFENCE_START_PARAMS = (
    ("fence_lat", "--fence-lat", (-90.0, 90.0)),
    ("fence_lon", "--fence-lon", (-180.0, 180.0)),
    ("fence_radius_m", "--fence-radius-m", (50.0, 5000.0)),
    ("fence_dwell_min", "--fence-dwell-min", (1.0, 120.0)),
    ("fence_speed_limit_mph", "--fence-speed-limit-mph", (5.0, 100.0)),
    ("fence_deadline_min", "--fence-deadline-min", (1.0, 240.0)),
    ("gps_jump", "--fence-gps-jump", None),
)


#: Optional depot position of a /start (config key, simulator CLI flag, bounds), passed to the fwe-simulator
#: argv only with ``critical_scenario=stranded_hazards_depot`` (spec 2026-12-10-critical-events-stage-2,
#: decision 104): without it the simulator's "depot" is the car's own location, which need not be a known place.
#: They are validated on every /start (a malformed or half pair is a 400 even for another scenario), so a bad
#: value is never silently ignored.
_DEPOT_SCENARIO = "stranded_hazards_depot"
_DEPOT_START_PARAMS = (
    ("depot_lat", "--depot-lat", (-90.0, 90.0)),
    ("depot_lon", "--depot-lon", (-180.0, 180.0)),
)


#: Optional crash silence of a /start (config key, simulator CLI flag, bounds in seconds of car time), passed to
#: the fwe-simulator argv only with ``critical_scenario=crash`` (spec 2026-12-10-critical-events-stage-2 D10,
#: T6.1b). Validated on every /start, so a bad value is a 400 rather than silently ignored.
_CRASH_SCENARIO = "crash"
_CRASH_START_PARAMS = (
    ("crash_silence_s", "--crash-silence-s", (0.0, 600.0)),
)


#: Optional fault onset of a /start (config key, simulator CLI flag, bounds in seconds of driving), passed to the
#: fwe-simulator argv only with a preset in ``_ONSET_SCENARIOS`` (the simulator's CE_ONSET_SCENARIO_NAMES). Prompt
#: 460: a P0 car trigger in a drive's first seconds, after FWE has just loaded its campaigns. Validated on every
#: /start, so a bad value is a 400 rather than silently ignored.
_ONSET_SCENARIOS = ("crash", "tire_blowout", "wheel_vibration_severe", "engine_stalled_moving", "tire_sensor_fault")
_ONSET_START_PARAMS = (
    ("ce_onset_s", "--ce-onset-s", (0.0, 300.0)),
)


def _onset_param_error(config):
    """The 400 body for a bad onset parameter in *config*, else None. Values are not echoed."""
    for key, _flag, (lo, hi) in _ONSET_START_PARAMS:
        val = config.get(key)
        if val is None:
            continue
        if isinstance(val, bool) or not isinstance(val, (int, float, str)):
            return {"reason": "invalid_onset_param", "error": f"{key} must be a number"}
        try:
            n = float(val)
        except (TypeError, ValueError, OverflowError):
            return {"reason": "invalid_onset_param", "error": f"{key} must be a number"}
        if not (math.isfinite(n) and lo <= n <= hi):
            return {"reason": "invalid_onset_param", "error": f"{key} must be in [{lo:g}, {hi:g}]"}
    return None


def _crash_param_error(config):
    """The 400 body for a bad crash parameter in *config*, else None. Values are not echoed."""
    for key, _flag, (lo, hi) in _CRASH_START_PARAMS:
        val = config.get(key)
        if val is None:
            continue
        if isinstance(val, bool) or not isinstance(val, (int, float, str)):
            return {"reason": "invalid_crash_param", "error": f"{key} must be a number"}
        try:
            n = float(val)
        except (TypeError, ValueError, OverflowError):
            return {"reason": "invalid_crash_param", "error": f"{key} must be a number"}
        if not (math.isfinite(n) and lo <= n <= hi):
            return {"reason": "invalid_crash_param", "error": f"{key} must be in [{lo:g}, {hi:g}]"}
    return None


def _depot_param_error(config):
    """The 400 body for a bad depot parameter in *config*, else None. Values are not echoed."""
    for key, _flag, (lo, hi) in _DEPOT_START_PARAMS:
        val = config.get(key)
        if val is None:
            continue
        if isinstance(val, bool) or not isinstance(val, (int, float, str)):
            return {"reason": "invalid_depot_param", "error": f"{key} must be a number"}
        try:
            n = float(val)
        except (TypeError, ValueError, OverflowError):
            return {"reason": "invalid_depot_param", "error": f"{key} must be a number"}
        if not (math.isfinite(n) and lo <= n <= hi):
            return {"reason": "invalid_depot_param", "error": f"{key} must be in [{lo:g}, {hi:g}]"}
    # A half pair would make the simulator fall back to the car's location silently.
    if (config.get("depot_lat") is None) != (config.get("depot_lon") is None):
        return {"reason": "invalid_depot_param", "error": "depot_lat and depot_lon must be given together"}
    return None


def _geofence_param_error(config):
    """The 400 body for the first bad fence parameter in *config*, else None. Values are not echoed."""
    for key, _flag, bounds in _GEOFENCE_START_PARAMS:
        val = config.get(key)
        if val is None:
            continue
        if bounds is None:
            if not isinstance(val, bool):
                return {"reason": "invalid_geofence_param", "error": f"{key} must be true or false"}
            continue
        if isinstance(val, bool) or not isinstance(val, (int, float, str)):
            return {"reason": "invalid_geofence_param", "error": f"{key} must be a number"}
        try:
            n = float(val)
        except (TypeError, ValueError, OverflowError):  # an int too big for a float → 400, not 500
            return {"reason": "invalid_geofence_param", "error": f"{key} must be a number"}
        lo, hi = bounds
        if not (math.isfinite(n) and lo <= n <= hi):  # NaN fails every comparison
            return {"reason": "invalid_geofence_param", "error": f"{key} must be in [{lo:g}, {hi:g}]"}
    # A half pair would make the simulator fall back to the depot position silently (review g4 c2 S3).
    if (config.get("fence_lat") is None) != (config.get("fence_lon") is None):
        return {"reason": "invalid_geofence_param", "error": "fence_lat and fence_lon must be given together"}
    return None


def _fresh_trip_on_sidecar(config) -> bool:
    """True when a fresh FWE run (no agent running) drives on the new agent's sidecar.

    The car's position has one writer: the agent's `vehicle-ecu` sidecar idles at the
    car's location, drives the trip from a trip intent, and then idles where the trip
    ended (PresenceLoop.idle_emit reads the route's last point). A second fwe-simulator
    task on the same vcan made two writers, so live state flipped between the car's
    location and the trip's end, and the last write won after the stop
    (issues/2026-11-11-trip-end-two-position-writers/).

    False (the old separate trip task) only for what a trip intent can't carry: more
    than one car in the run (one agent, one sidecar), or an argv-only force option.
    `force_safety_event` is carried by the intent (`forceSafetyEvent`); it still diverts
    the run to the trip task unless FWE_SINGLE_SIM_PROCESS is on (spec D8: off keeps
    today's launch until the live check L6 passes).
    """
    vehicles = config.get("vehicles")
    if not isinstance(vehicles, list) or len(vehicles) != 1:
        return False
    if any(config.get(flag) for flag in _ARGV_ONLY_START_FLAGS):
        return False
    # Same test as the argv builder's --force-safety-event, so a value that adds no
    # flag there doesn't divert the run here.
    if _force_safety_event_value(config) is not None and not _single_sim_process_on():
        return False
    return True


#: The city a fresh run drives in when it names none and the car has no assigned
#: location to start from (the trip task's argv default before prompt 303).
_FRESH_RUN_FALLBACK_CITY = "seattle"


def _argv_coord(v) -> str:
    """A coordinate as a fixed-point argv value: argparse reads an exponent form such as
    `-1e-05` (str() of a value in (-1e-4, 0)) as a flag and exits (security review p303 c1 S1).
    Six decimals (~0.1 m). A pair within 5e-7 of (0, 0) rounds to "0"/"0", which the
    simulator's start_coordinates reads as no coordinates; not a real fleet location."""
    return f"{float(v):.6f}".rstrip("0").rstrip(".")


def _names_no_city(config) -> bool:
    """True when a run request picks no place to drive: no `city` and no `cityLat`."""
    return not config.get("city") and config.get("cityLat") is None


def _sidecar_trip_config(config, *, home_coords=None) -> dict:
    """The run config a fresh-run trip intent is written from (argv-path parity).

    The fwe-simulator argv path took `safety_rate` and the simulator's
    progressive-degradation default (on); the intent reads `safetyRate` and defaults
    degradation off. Map them so the same request drives the same trip on either path.
    Caller-given camelCase values win.

    A request that names no city drives from the car's assigned location
    (`home_coords`, the (lat, lng) its new sidecar idles at), so the trip starts and
    ends near the car instead of in Seattle (prompt 303, from p292 Q1). Only with no
    `home_coords` does it fall back to `_FRESH_RUN_FALLBACK_CITY`, logged.
    """
    out = dict(config)
    _sr = _config_safety_rate(out)   # set only when asked: a run that names none keeps the old row bytes
    if _sr is not None:
        out["safetyRate"] = _sr
    if _names_no_city(out):
        if home_coords is not None:
            out["cityLat"], out["cityLng"] = home_coords[0], home_coords[1]
        else:
            print(f"_start: run names no city and the car has no location; trip drives in "
                  f"{_FRESH_RUN_FALLBACK_CITY} (fallback)")
            out["city"] = _FRESH_RUN_FALLBACK_CITY
    out.setdefault("progressiveDegradation", True)
    return out


def _trip_task_args_from_home(args, config, home_coords, *, one_car) -> list:
    """The trip task's argv, starting a no-city single-car run at the car's location.

    `args` carries `--city <name>` (the fallback city when the request named none). For a
    one-car run that names no city, append `--city-lat/--city-lng` from `home_coords`
    (the simulator's own override of `--city`), so the trip drives from the car's
    assigned location and parks at its route end there, not in Seattle (prompt 303).
    A run that gives `cityLat`/`cityLng` and no city routes from those (as on the sidecar
    path). A run that names a city, a multi-car run (one trip task drives every car from
    one place, and only the first car's location is known here) and a car with no
    `home_coords` keep `args` unchanged; the last two are logged.
    """
    if not _names_no_city(config):
        if not config.get("city"):
            # The caller gave coordinates and no city: route from them, the same as
            # the sidecar path does (review c1 S2), rather than the fallback city.
            caller = _usable_coords(config.get("cityLat"), config.get("cityLng"))
            if caller is not None:
                return list(args) + ["--city-lat", _argv_coord(caller[0]),
                                     "--city-lng", _argv_coord(caller[1])]
            print("_start: run's cityLat/cityLng are not usable; trip task drives in "
                  f"{_FRESH_RUN_FALLBACK_CITY} (fallback)")
        return list(args)
    if not one_car or home_coords is None:
        why = "more than one car" if not one_car else "the car has no location"
        print(f"_start: run names no city ({why}); trip task drives in "
              f"{_FRESH_RUN_FALLBACK_CITY} (fallback)")
        return list(args)
    return list(args) + ["--city-lat", _argv_coord(home_coords[0]),
                         "--city-lng", _argv_coord(home_coords[1])]


def _driver_args(args) -> list:
    """The `--driver-id` / `--driver-selection` pairs of a built trip argv, in order.

    _start resolves the car's assigned driver (or honours the caller's choice) into the
    trip argv; a fresh run that drives on the sidecar passes the same pairs on the
    sidecar's command, so its trips carry the same driver as the trip task's would.
    """
    out = []
    for i, arg in enumerate(args):
        if arg in ("--driver-id", "--driver-selection") and i + 1 < len(args):
            out += [arg, args[i + 1]]
    return out


def _with_trip_task_owns_bus(vehicle_ecu_override) -> dict:
    """A copy of the vehicle-ecu override that tells the sidecar a separate trip task
    drives the car's bus (`CMS_TRIP_TASK_OWNS_BUS=1`, read by the simulator's
    trip_task_owns_bus). Set only when _start launches that trip task beside a fresh agent.
    """
    out = dict(vehicle_ecu_override)
    env = [e for e in (out.get("environment") or []) if e.get("name") != "CMS_TRIP_TASK_OWNS_BUS"]
    out["environment"] = env + [{"name": "CMS_TRIP_TASK_OWNS_BUS", "value": "1"}]
    return out


def _intent_trips_count(args) -> int:
    """`--trips` from a built trip argv, clamped to [1, _MAX_TRIPS_PER_INTENT].

    99 is the ceiling because MQTT-Direct is launched with --trips 99 today; a lower
    cap would break an existing path. Duplicated as _MAX_TRIPS_PER_INTENT in
    services/simulation/realtime_telemetry_simulator.py (PresenceLoop.run): the two
    live in different deployment units (a Lambda bundle and a container image) with no
    shared module, so they are named on both sides; if either changes, change both.
    Security review Cycle 5, Suggestion 2.
    """
    trips_count = 1
    for i, arg in enumerate(args):
        if arg == "--trips" and i + 1 < len(args):
            try:
                trips_count = int(args[i + 1])
            except (ValueError, IndexError):
                pass
            break
    _MAX_TRIPS_PER_INTENT = 99
    return max(1, min(_MAX_TRIPS_PER_INTENT, trips_count))


def _hand_trip_to_sidecar(*, vehicle_id, sim_id, agent_task_arn, config, args,
                          uds_dtc_map_json, realistic_bus_until_ms=None,
                          realistic_bus_record=None):
    """Write the trip intent for the car's agent and record the run; return the response.

    The agent's presence loop (vehicle-ecu sidecar) picks the intent up on its next
    idle tick, drives the trips and marks the run `running` and then `completed`. Used
    for a run on a car whose agent already runs and for a fresh run, whose agent _start
    has just launched. Returns a response for every outcome, never raises: an invalid
    intent field is a 400, a failed intent write a 500, and a failed SIM_TABLE write a
    500 after removing the intent it wrote (so no agent drives an unrecorded trip).
    """
    trips_count = _intent_trips_count(args)
    try:
        _write_trip_intent(
            vehicle_id=vehicle_id,
            sim_id=sim_id,
            trips_count=trips_count,
            agent_task_arn=agent_task_arn,
            config=config,
            uds_dtc_map_json=uds_dtc_map_json,
            realistic_bus_until_ms=realistic_bus_until_ms,
        )
    except ValueError as e:
        # Out-of-range field or NaN/inf: caller error, not a server fault.
        # 400 so _parse_start_resp treats it as non-retryable without FAILED.
        return _resp(400, {"success": False, "error": f"Invalid intent field: {e}"})
    except Exception as e:
        print(f"⚠ trip-intent write failed: {e}")
        return _resp(500, {"success": False, "error": f"Failed to write trip intent: {e}"})

    # Record the intent in the simulations table so /status and /stop work
    # the same way regardless of whether a fresh task or the presence loop
    # services the trip.  taskArn is the agent's ARN; no separate sim task.
    config["_agent_task_arn"] = agent_task_arn
    now_intent = datetime.now(timezone.utc).isoformat()
    # Baseline for zero-data detection: capture the vehicle's trip count
    # BEFORE the run. A simulation that reaches `completed` without this
    # number advancing produced no data — which is exactly the silent
    # failure in issues/2026-09-01-trip-simulation-zero-telemetry-no-campaign/,
    # where a trip emitted 800 CAN frames, completed, and materialised
    # nothing. Without a baseline there is no way for /status to tell the
    # difference between a good run and a doomed one.
    _trips_at_start = None
    try:
        _vrow = ddb.Table(f"cms-{STAGE}-storage-vehicles").get_item(
            Key={"vehicleId": vehicle_id}).get("Item") or {}
        if _vrow.get("totalTrips") is not None:
            _trips_at_start = int(_vrow["totalTrips"])
    except Exception as e:
        print(f"⚠ tripsAtStart baseline unavailable for {vehicle_id}: "
              f"{type(e).__name__}: {e}")

    _item = {
        "simulationId": sim_id,
        "taskArn": agent_task_arn,       # presence loop's host task
        "agentTaskArn": agent_task_arn,
        "status": "intent_pending",      # transitions to 'running' when the
                                          # presence loop picks up the intent
        "config": json.dumps(config),
        "startTime": now_intent,
        "ttl": int(time.time()) + 86400,
    }
    if _trips_at_start is not None:
        _item["tripsAtStart"] = _trips_at_start
        _item["vehicleIdForTrips"] = vehicle_id
    if realistic_bus_record is not None:
        _item["realisticBus"] = realistic_bus_record
    try:
        SIM_TABLE.put_item(Item=_item)
    except Exception as e:
        print(f"⚠ simulations row write failed for sim={sim_id}: {type(e).__name__}: {e}")
        _remove_trip_intent(vehicle_id, sim_id)
        return _resp(500, {"success": False, "error": f"Failed to record the simulation: {e}"})

    resp_body = {"success": True, "simulation_id": sim_id, "task_arn": agent_task_arn}
    return _resp(200, resp_body)


def _remove_trip_intent(vehicle_id, sim_id):
    """Remove the vehicle's trip intent if it is still this run's (best effort).

    Conditional on the intent's simulationId, so a newer run's intent is never touched;
    an intent a sidecar has already consumed is gone, which the condition reports.
    """
    try:
        ddb.Table(f"cms-{STAGE}-storage-vehicles").update_item(
            Key={"vehicleId": vehicle_id},
            UpdateExpression="REMOVE tripIntent",
            ConditionExpression="attribute_exists(tripIntent) AND tripIntent.simulationId = :sid",
            ExpressionAttributeValues={":sid": sim_id},
        )
        print(f"_remove_trip_intent: removed sim={sim_id}'s intent from {vehicle_id}")
    except Exception as e:
        if "ConditionalCheckFailed" in str(e) or "ConditionalCheckFailed" in type(e).__name__:
            print(f"_remove_trip_intent: no intent of sim={sim_id} on {vehicle_id} to remove")
        else:
            print(f"_remove_trip_intent({vehicle_id}, {sim_id}): {type(e).__name__}: {e}")


#: `--driver-selection` choices of realtime_telemetry_simulator.py's argparse (pinned
#: equal by test_fresh_start_single_writer.py). A value outside them makes the sidecar
#: exit 2 at startup, so it is refused before anything is written.
_SIDECAR_DRIVER_SELECTIONS = ("random", "consistent", "specific")
_SIDECAR_DRIVER_ID_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_.:@-]{0,127}")


def _sidecar_driver_refusal(driver_args):
    """400 if a driver value would stop the car's sidecar from starting, else None.

    The values go on the agent's own vehicle-ecu command, which outlives the run: the
    sidecar exits at argument parsing and its restart policy loops, so the agent runs
    with no presence loop and every later run on the car writes an intent nobody reads.
    Exec-form argv, so this is about a stuck agent, not injection.
    """
    for flag, value in zip(driver_args[0::2], driver_args[1::2]):
        if flag == "--driver-selection" and value not in _SIDECAR_DRIVER_SELECTIONS:
            return _resp(400, {"success": False, "error": (
                f"driver_selection must be one of {', '.join(_SIDECAR_DRIVER_SELECTIONS)}")})
        if flag == "--driver-id" and not _SIDECAR_DRIVER_ID_RE.fullmatch(str(value)):
            return _resp(400, {"success": False, "error": "driver_id is not a valid driver id"})
    return None


def _list_family_tasks(family, desired_status):
    """Every task ARN of a task family with this desiredStatus (all pages)."""
    arns: list = []
    kwargs = {"cluster": CLUSTER, "desiredStatus": desired_status, "family": family}
    while True:
        resp = ecs.list_tasks(**kwargs)
        arns.extend(resp.get("taskArns", []))
        token = resp.get("nextToken")
        if not token:
            break
        kwargs["nextToken"] = token
    return arns


def _describe_all(arns):
    tasks: list = []
    for i in range(0, len(arns), 100):
        tasks.extend(ecs.describe_tasks(cluster=CLUSTER, tasks=arns[i:i + 100]).get("tasks", []))
    return tasks


def _trip_task_cars(task):
    """(vehicleIds, vins) a fwe-simulator trip task drives, from its --vehicle-config."""
    ids, vins = set(), set()
    for c in task.get("overrides", {}).get("containerOverrides", []):
        if c.get("name") != "fwe-simulator":
            continue
        cmd = c.get("command") or []
        for i, arg in enumerate(cmd):
            if arg == "--vehicle-config" and i + 1 < len(cmd):
                try:
                    for v in json.loads(cmd[i + 1]):
                        if isinstance(v, dict):
                            ids.add(str(v.get("vehicleId", "")))
                            vins.add(str(v.get("vin", "")))
                except (TypeError, ValueError):
                    pass
    ids.discard("")
    vins.discard("")
    return ids, vins


def _task_env(task, container, name):
    for c in task.get("overrides", {}).get("containerOverrides", []):
        if c.get("name") == container:
            for env in c.get("environment", []):
                if env.get("name") == name:
                    return env.get("value", "")
    return ""


def _car_presence_refusal(vin, vehicle_id, fwe_agent_task_def, fwe_sim_task_def):
    """409 if another process could take this car's trip intent, else None.

    Every presence loop on the car polls its `tripIntent` (PresenceLoop.run), and the
    first to consume it drives the trip. A fresh run's intent is meant for the agent
    _start is about to launch, which takes a minute or two to start, so refuse while:
    - a previous FWE agent of this car was told to stop and hasn't stopped: its sidecar
      polls once more after SIGTERM (it checks its stop event only after the poll) and
      would mark the run completed with no trip;
    - a fwe-simulator trip task (an older fresh run, a force-option run, or a multi-car
      run naming this car) is not stopped: it idles in a presence loop on the bus of the
      agent it started with, so it would drive the trip where no agent listens.
    Raises on an ECS error; the caller refuses.
    """
    agent_family = fwe_agent_task_def.rsplit("/", 1)[-1]
    for t in _describe_all(_list_family_tasks(agent_family, "STOPPED")):
        if t.get("lastStatus") == "STOPPED" or "fwe-agent" not in t.get("taskDefinitionArn", ""):
            continue
        if _task_env(t, "fwe-agent", "VEHICLE_NAME").startswith(vin):
            return _resp(409, {"success": False, "retryable": True,
                               "reason": "previous_agent_stopping",
                               "error": ("This car's previous FWE agent is still stopping. "
                                         "Retry in about 30 seconds.")})
    sim_family = fwe_sim_task_def.rsplit("/", 1)[-1]
    # A task can change desiredStatus between the two listings and appear in both.
    sim_arns = list(dict.fromkeys(
        _list_family_tasks(sim_family, "RUNNING") + _list_family_tasks(sim_family, "STOPPED")))
    for t in _describe_all(sim_arns):
        if t.get("lastStatus") == "STOPPED":
            continue
        ids, vins = _trip_task_cars(t)
        if vehicle_id in ids or vin in vins:
            other = _task_env(t, "fwe-simulator", "SIM_ID") or "unknown"
            # The task id too: once the run's row has expired (24 h TTL) /stop/<id> is a
            # 404, and only an operator can stop the task (aws ecs stop-task). The id, not
            # the ARN: the CMS and CS UIs show this text, and the ARN carries the account id.
            task_id = t.get("taskArn", "").rsplit("/", 1)[-1]
            if t.get("desiredStatus") == "STOPPED":
                return _resp(409, {"success": False, "retryable": True,
                                   "reason": "trip_task_stopping", "simulation_id": other,
                                   "task_id": task_id,
                                   "error": ("Another simulation of this car is still stopping. "
                                             "Retry in about 30 seconds.")})
            return _resp(409, {"success": False, "retryable": False,
                               "reason": "trip_task_running", "simulation_id": other,
                               "task_id": task_id,
                               "error": (f"Simulation {other} is still running on this car. "
                                         "Stop it, then start the trip again. If it can't be "
                                         f"stopped from the app, an operator can stop ECS task {task_id}.")})
    return None


def _release_fresh_agent(agent_task_arn, sim_id, why, *, vehicle_key):
    """Undo a fresh run whose trip could not be handed to its new agent.

    Stops the agent _start just launched (nothing else owns it), removes the `edgePath`
    marker its start recorded once the stop succeeds, and suspends the run's per-run UDS
    campaigns. Best effort: each step logs and continues.
    """
    if agent_task_arn:
        try:
            ecs.stop_task(cluster=CLUSTER, task=agent_task_arn,
                          reason=f"sim {sim_id}: {why}; releasing the agent it started")
        except Exception as e:
            print(f"_release_fresh_agent({sim_id}): stop_task({agent_task_arn}) failed: "
                  f"{type(e).__name__}: {e}")
        else:
            _clear_edge_path(vehicle_key, caller="_release_fresh_agent")
    _suspend_uds_campaigns_for_sim(sim_id)


def _start(config, *, live_tier=None, caller=None):
    if live_tier is not None:
        _err = _validate_live_tier_extra_args(live_tier.get("extra_args") or [])
        if _err:
            return _err

    sim_id = str(uuid.uuid4())[:8]
    now = datetime.now(timezone.utc).isoformat()

    # Route length — how many GPS points the simulator samples per trip.
    # Clamped to [5, 60] so a bad client value can't hang an ECS task
    # indefinitely. Default 20 (~5 min at 15s interval) matches the
    # simulator's internal default. See realtime_telemetry_simulator.py
    # self.route_length for the underlying knob.
    try:
        _route_len = int(config.get("route_length", 20))
    except (TypeError, ValueError):
        _route_len = 20
    _route_len = max(5, min(60, _route_len))

    _crit = config.get("critical_scenario")
    if _crit and _crit not in _CRITICAL_SCENARIOS:
        return _resp(400, {
            "reason": "unknown_critical_scenario",
            "error": f"Unknown critical_scenario {str(_crit)[:60]!r}. Known: {list(_CRITICAL_SCENARIOS)}",
        })
    _gf_err = (_geofence_param_error(config) or _depot_param_error(config) or _crash_param_error(config)
               or _onset_param_error(config))
    if _gf_err:
        return _resp(400, _gf_err)

    # ── Scenario validation (spec D8) ────────────────────────────────────────
    # All checks happen BEFORE anything is launched or written.
    # Normalise once: "None"/"none"/None → "" so _write_trip_intent always
    # receives a clean string (W9).
    _raw_scenario = config.get("scenario")
    if _raw_scenario and str(_raw_scenario) not in ("None", "none", ""):
        _scenario = str(_raw_scenario)
    else:
        _scenario = ""
    if _scenario:
        # live-tier is an exclusive path that sends no scenario (spec D10)
        if live_tier is not None:
            return _resp(400, {
                "reason": "scenario_not_for_live_tier",
                "error": "scenario is not supported on live-tier drives",
            })
        # Load the library lazily; refuse with a distinct code if unavailable.
        _lib = _load_scenario_library()
        if _lib is None:
            return _resp(400, {
                "reason": "scenario_library_unavailable",
                "error": "Scenario library could not be loaded. Non-scenario routes are unaffected.",
            })
        # Name must match NAME_RE and be a known library scenario; both are
        # checked together so an invalid-format name gives the same code as an
        # unrecognised one — no information leak about format constraints.
        if not _SCENARIO_NAME_RE.match(_scenario) or _scenario not in _lib:
            known = sorted(_lib.keys())
            return _resp(400, {
                "reason": "unknown_scenario",
                "error": (
                    f"Unknown scenario {_scenario[:60]!r}. "
                    f"Known scenarios: {known}"
                ),
                "knownScenarios": known,
            })
        # Scenario runs require FWE mode (the sidecar is on the CAN bus)
        if config.get("mode") != "fwe":
            return _resp(400, {
                "reason": "scenario_needs_fwe_mode",
                "error": "scenario requires mode=fwe (the sidecar drives the CAN bus)",
            })
        # Scenario runs require exactly one vehicle (one sidecar, one bus)
        _scen_vehicles = config.get("vehicles")
        if not (isinstance(_scen_vehicles, list) and len(_scen_vehicles) == 1):
            return _resp(400, {
                "reason": "scenario_one_vehicle_only",
                "error": "scenario requires exactly one vehicle",
            })
        # Force options are incompatible with scenario runs (the scenario owns
        # all event signals; a force flag would add a second writer on shared
        # CAN signals and corrupt the scenario's trace)
        for _flag in _ARGV_ONLY_START_FLAGS:
            if config.get(_flag):
                return _resp(400, {
                    "reason": "scenario_with_force_option",
                    "error": f"{_flag} cannot be combined with a scenario",
                })
        _fse = config.get("force_safety_event")
        if _fse and _fse not in ("None", "none", ""):
            return _resp(400, {
                "reason": "scenario_with_force_option",
                "error": "force_safety_event cannot be combined with a scenario",
            })
        # safety_rate / safetyRate must not be non-zero alongside a scenario
        # (the scenario drives with safetyRate 0; a conflicting value from the
        # caller would be silently ignored, which is confusing). C1 fix.
        # Sugg-2: non-numeric values cannot be zero, so refuse them too (coded
        # 400, not 500 from an uncaught ValueError/TypeError).
        def _sr_nonzero(v):
            try:
                return float(v) != 0.0
            except (TypeError, ValueError):
                return True  # non-numeric → treat as non-zero, refuse
        _sr_snake = config.get("safety_rate")
        _sr_camel = config.get("safetyRate")
        if (_sr_snake is not None and _sr_nonzero(_sr_snake)) or \
                (_sr_camel is not None and _sr_nonzero(_sr_camel)):
            return _resp(400, {
                "reason": "scenario_with_safety_rate",
                "error": (
                    "safety_rate / safetyRate must not be set alongside a scenario "
                    "(the scenario pins safetyRate to 0 to suppress random safety events)"
                ),
            })
        # Route must be long enough for the scenario's minimum trip time
        _scen_min_len = _ss_min_route_length(_lib[_scenario])
        if _route_len < _scen_min_len:
            return _resp(400, {
                "reason": "route_too_short_for_scenario",
                "minRouteLength": _scen_min_len,
                "error": (
                    f"scenario {_scenario!r} needs at least {_scen_min_len} route "
                    f"points (minTripSeconds / 15 s tick); got {_route_len}"
                ),
            })
        # Seed validation: must be an int 0..2147483647, not a bool
        _seed_raw = config.get("scenario_seed")
        if _seed_raw is not None:
            if isinstance(_seed_raw, bool):
                return _resp(400, {
                    "reason": "scenario_seed_invalid",
                    "error": "scenario_seed must be an integer, not a boolean",
                })
            if not isinstance(_seed_raw, int):
                return _resp(400, {
                    "reason": "scenario_seed_invalid",
                    "error": "scenario_seed must be an integer",
                })
            _seed_int = _seed_raw
            if not (0 <= _seed_int <= 2147483647):
                return _resp(400, {
                    "reason": "scenario_seed_invalid",
                    "error": "scenario_seed must be in [0, 2147483647]",
                })
        # Pin safetyRate and safety_rate to 0 so the intent and ECS argv never
        # carry a non-zero value from an earlier config default (C1 fix).
        config["safety_rate"] = 0
        config["safetyRate"] = 0

    # W9: write the normalised scenario back so _write_trip_intent always
    # receives a clean value ("" for absent, validated name for present).
    config["scenario"] = _scenario
    # Remove scenario_seed when no scenario; _derive_scenario_seed parses it
    # for every intent and would raise on a stale/invalid value.
    if not _scenario:
        config.pop("scenario_seed", None)

    args = ["python3", "realtime_telemetry_simulator.py",
            "--region", REGION,
            "--trips", str(config.get("trips", _DEFAULT_TRIPS)),
            "--route-length", str(_route_len),
            # `or`: an empty or null city would put "" / None in the argv. A fresh FWE
            # run that names none starts at the car's location instead (below).
            "--city", config.get("city") or _FRESH_RUN_FALLBACK_CITY,
            "--mode", "can" if config.get("mode") == "fwe" else "mqtt_direct",
            "--rule-name", _resolve_rule_name(config),
            "--table-suffix", f"{STAGE}-storage"]
    if config.get("mode") == "fwe":
        args.append("--skip-mqtt")
        # Still need MQTT for remote commands — pass IoT endpoint
        args.extend(["--commands-mqtt"])

    vehicles = config.get("vehicles", 10)
    if isinstance(vehicles, list):
        # Normalize: convert string vehicle IDs to objects with vin lookup
        normalized = []
        for v in vehicles:
            if isinstance(v, str):
                # Look up vin from vehicleId
                try:
                    veh = ddb.Table(f"cms-{STAGE}-storage-vehicles").get_item(Key={"vehicleId": v}).get("Item", {})
                    normalized.append({"vehicleId": v, "vin": veh.get("vin", v),
                                       "fuelType": veh.get("fuelType", "")})
                except:
                    normalized.append({"vehicleId": v, "vin": v, "fuelType": ""})
            else:
                # Dict vehicle from FleetSimulationPanel: {"vehicleId": ..., "vin": ...}.
                # The UI never sends fuelType, so look it up from the registry when absent
                # (issue 2026-10-06-sim-powertrain-chosen-by-hash).
                if not v.get("fuelType"):
                    try:
                        _vid = v.get("vehicleId") or v.get("vin")
                        _veh = ddb.Table(f"cms-{STAGE}-storage-vehicles").get_item(
                            Key={"vehicleId": _vid}
                        ).get("Item", {})
                        v = dict(v)  # don't mutate the caller's list
                        v["fuelType"] = _veh.get("fuelType", "")
                    except Exception:
                        pass
                normalized.append(v)
        vehicles = normalized
        config["vehicles"] = normalized  # Update config so FWE mode can access normalized vehicles
        args += ["--vehicles", str(len(vehicles)), "--vehicle-config", json.dumps(vehicles)]
    else:
        args += ["--vehicles", str(vehicles)]

    if config.get("safety_rate") is not None:
        args += ["--safety-rate", str(config["safety_rate"])]
    for flag in ("force_tire_blowout", "force_engine_overheat", "force_battery_critical",
                 "force_brake_failure", "force_oil_pressure_low",
                 "tire_fast_leak", "tire_gradual_leak", "tire_overheat"):
        if config.get(flag):
            args.append(f"--{flag.replace('_', '-')}")
    if config.get("force_maintenance_alert"):
        args.append("--force-maintenance-alert")
    if config.get("critical_scenario") in _CRITICAL_SCENARIOS:
        args += ["--scenario", config["critical_scenario"]]
        if config["critical_scenario"] in _GEOFENCE_CRITICAL_SCENARIOS:
            for key, cli_flag, bounds in _GEOFENCE_START_PARAMS:
                val = config.get(key)
                if bounds is None:
                    if val is True:
                        args.append(cli_flag)
                elif val is not None:
                    args += [cli_flag, repr(float(val))]
        if config["critical_scenario"] == _DEPOT_SCENARIO:
            for key, cli_flag, _bounds in _DEPOT_START_PARAMS:
                if config.get(key) is not None:
                    args += [cli_flag, repr(float(config[key]))]
        if config["critical_scenario"] == _CRASH_SCENARIO:
            for key, cli_flag, _bounds in _CRASH_START_PARAMS:
                if config.get(key) is not None:
                    args += [cli_flag, repr(float(config[key]))]
        if config["critical_scenario"] in _ONSET_SCENARIOS:
            for key, cli_flag, _bounds in _ONSET_START_PARAMS:
                if config.get(key) is not None:
                    args += [cli_flag, repr(float(config[key]))]
    if config.get("force_safety_event") and config["force_safety_event"] not in (None, "None", "none", ""):
        args += ["--force-safety-event", config["force_safety_event"]]
    # Catalog-driven events from UI multi-select
    all_events = (config.get("safety_scenarios") or []) + (config.get("maintenance_scenarios") or [])
    if all_events:
        args += ["--events", ",".join(all_events)]
    # Resolve the vehicle's assigned driver when the caller didn't pass an
    # explicit driver_id. Mirrors the "authoritative source" logic the UI
    # uses on /api/v1/vehicles/{id}: scan drivers by assignedVehicleId,
    # pick highest safetyScore as tiebreak. Only fires for single-vehicle
    # sims since fleet-wide sims should keep the caller's random/
    # consistent semantics (picking one driver for 10 vehicles would be
    # nonsensical).
    # Normalized the same way _driver_fleet_refusal checks it, so the id the
    # simulator gets is the id that was checked (" drv-own " -> "drv-own").
    explicit_driver_id = _intent_driver_id(config)
    if not explicit_driver_id \
            and isinstance(vehicles, list) and len(vehicles) == 1:
        resolved = _resolve_assigned_driver(vehicles[0].get("vehicleId"))
        if resolved:
            config["driver_id"] = resolved  # Persisted in DDB sim row for audit
            args += ["--driver-id", resolved,
                     "--driver-selection", "specific"]
            print(f"Resolved assigned driver {resolved} for "
                  f"{vehicles[0].get('vehicleId')}; overriding "
                  f"driver_selection={config.get('driver_selection')!r} → 'specific'")
        else:
            # No assigned driver for this vehicle — fall through to the
            # caller's requested selection mode (random/consistent).
            if config.get("driver_selection"):
                args += ["--driver-selection", config["driver_selection"]]
    else:
        # Explicit driver_id or fleet-wide sim — honor the caller's config.
        # The simulator reads --driver-id only in "specific" mode, so an explicit
        # (fleet-checked) id pins "specific"; otherwise another mode would pick
        # from every fleet's drivers.
        if explicit_driver_id:
            args += ["--driver-id", explicit_driver_id, "--driver-selection", "specific"]
        elif config.get("driver_selection"):
            args += ["--driver-selection", config["driver_selection"]]
    if not config.get("cleanup", True):
        args.append("--no-cleanup")
    if live_tier is not None:
        args.extend(live_tier.get("extra_args") or [])

    env_overrides = [
        {"name": "SIM_ID", "value": sim_id},
        {"name": "DEPLOYMENT_STAGE", "value": STAGE},
        {"name": "AWS_REGION", "value": REGION},
        {"name": "ROUTE_CALCULATOR_NAME", "value": f"cms-{STAGE}-ui-route-calculator"},
    ]

    # Choose task def and launch config based on mode
    mode = config.get("mode", "mqtt_direct")
    # Realistic-bus decision (spec 2026-12-07-fwe-realistic-bus-switch D3/D4): the FWE branch
    # decides below, once the agent is known; any other mode decides here, before anything
    # is launched, so a bad value, `on` (not_fwe) and `off` are handled the same way.
    _rb_record = None
    _rb_until_ms = None
    if mode != "fwe":
        _rb_vs = config.get("vehicles")
        _rb_v0 = _rb_vs[0] if isinstance(_rb_vs, list) and _rb_vs else {}
        _rb_v0 = _rb_v0 if isinstance(_rb_v0, dict) else {"vehicleId": str(_rb_v0)}
        _rb_dec = _realistic_bus_decision(
            config,
            caller=caller,
            vin=_rb_v0.get("vin") or _rb_v0.get("vehicleId") or "",
            vehicle_id=_rb_v0.get("vehicleId") or "",
            live_tier=live_tier,
            existing_agent=None,
            now=datetime.now(timezone.utc),
        )
        if _rb_dec["refusal"] is not None:
            return _rb_dec["refusal"]
        _rb_record = _rb_dec["record"]
    if mode == "fwe":
        fwe_agent_task_def = _task_family(os.environ.get("FWE_TASK_DEF", TASK_DEF))
        fwe_sim_task_def = _task_family(os.environ.get("FWE_SIM_TASK_DEF", TASK_DEF))
        fwe_cap_provider = os.environ.get("FWE_CAPACITY_PROVIDER", "")

        vin = "SIM-VEHICLE"
        vehicle_id = vin  # default; overwritten when vehicles list is present
        # A fresh agent's vehicle-ecu sidecar idles at the location this vehicle row
        # assigns (read below for campaign coverage); see the location check before the
        # bus pick.
        fresh_vehicle_row, fresh_vehicle_key = {}, vin
        if isinstance(config.get("vehicles"), list) and config["vehicles"]:
            v = config["vehicles"][0]
            # `or`, not a .get default: an empty vin falls back to the vehicleId (review p225 W1).
            vin = v.get("vin") or v.get("vehicleId") or "SIM-VEHICLE"
            vehicle_id = v.get("vehicleId", vin)
            fuel_type = v.get("fuelType", "")
            fresh_vehicle_key = vehicle_id or vin

            # Detect whether a RUNNING campaign with a non-empty
            # signalsToCollect exists for this vehicle. Historically this
            # was a mandatory gate: absence returned 400 and refused to
            # start the FWE agent, on the theory that an agent without a
            # collection scheme would transmit zero signals (the
            # 2026-05-04 empty-signalsToCollect regression referenced in
            # deployment/scripts/seed_decoder_and_campaign.py).
            #
            # Per user direct instruction (2026-07-16), that is now a
            # WARNING rather than a BLOCKER — the operator may
            # legitimately want to start the agent before assigning a
            # campaign (e.g., to validate connectivity, to warm the vcan
            # slot, to demo an idle-checkin path). We keep the detection
            # so the response carries an advisory that the frontend can
            # surface as an informational flash, and log a distinctive
            # warning to CloudWatch so the risk is visible in ops
            # tooling. See issues/2026-07-16-fwe-agent-start-mandatory-
            # campaign-gate/ for full context.
            camp_table = ddb.Table(f"cms-{STAGE}-campaigns")
            vehicles_table = ddb.Table(f"cms-{STAGE}-storage-vehicles")
            # Resolve fleet_id for the shared covers_vin check (spec 2026-10-22-vehicle-data-consistency § D5).
            fleet_id = ""
            _fleet_read_ok = True
            try:
                veh = vehicles_table.get_item(Key={"vehicleId": vehicle_id or vin}).get("Item", {})
                fleet_id = veh.get("fleetId", "") or ""
                fresh_vehicle_row = veh
            except Exception:
                # Can't determine the fleet → fleet-covered cars would be mistakenly
                # reported as absent.  Treat the whole coverage check as undetermined
                # (None) rather than forcing False and blocking fleet-covered cars.
                _fleet_read_ok = False
            from _lib.campaign_coverage import covers_vin as _covers_vin
            if not _fleet_read_ok:
                has_campaign = None  # vehicles read failed; coverage undetermined
            else:
                has_campaign = _covers_vin(vin=vin, fleet_id=fleet_id, campaigns_table=camp_table)
            if has_campaign is False:
                # Refuse — a trip that runs with no campaign transmits nothing,
                # with no error anywhere for the operator to see. Previously this
                # only warned ("Warn (but do NOT abort) — surfaces the risk
                # without blocking the operator"); changed 2026-09-18 per
                # issues/2026-09-18-cs-simulate-no-campaign-gate-and-picker-labels/
                # — the frontend's `no_telemetry_campaign` branch in
                # `describeStartFailure()` already existed for exactly this
                # reason token and was dead code until this change, because the
                # backend never actually refused.
                campaign_reason = "no_telemetry_campaign"
                campaign_error = (
                    f"Cannot start simulation: {vin} has no active telemetry "
                    "campaign, so the FWE agent would start but transmit "
                    "nothing. A campaign whose expiry time has passed doesn't "
                    "count. Assign a campaign and retry."
                )
                print(f"⚠️ CAMPAIGN-REFUSED: {campaign_error}")
                return _resp(409, {
                    "error": campaign_error,
                    "reason": campaign_reason,
                    "vin": vin,
                })
            elif has_campaign is None:
                # Coverage undetermined — a query failed or the fleet could not be
                # read.  Spec § D5: 'Couldn't verify' stays for a failed read.
                campaign_error = (
                    f"Cannot start simulation: couldn't verify telemetry campaign "
                    f"coverage for {vin}. Check campaigns table access and retry."
                )
                print(f"⚠️ CAMPAIGN-REFUSED: {campaign_error}")
                return _resp(409, {
                    "error": campaign_error,
                    "reason": "couldnt_verify_campaign",
                    "vin": vin,
                })

            cert_table = ddb.Table(f"cms-{STAGE}-storage-vehicle-certificates")
            _cert_result = _get_cert_launch_override(vehicle_id, cert_table)
            if "statusCode" in _cert_result:
                # 400 (no row) or 409 (not migrated / out of sync) — fail closed.
                return _cert_result
            _cert_init_override = _cert_result["cert_init_override"]
            if _cert_result.get("vin"):
                vin = _cert_result["vin"]

        iot_endpoint = iot.describe_endpoint(endpointType="iot:Data-ATS")["endpointAddress"]
        cap_strategy = [{"capacityProvider": fwe_cap_provider, "weight": 1, "base": 1}] if fwe_cap_provider else []

        # A run with no agent starts one below: pick its CAN bus now, before the
        # campaign writes, so a refusal (every bus taken, or the ECS read failed)
        # leaves nothing behind (issue 2026-11-11-fwe-agent-cap-not-enforced). A
        # live-tier drive never starts its own agent (503 below).
        existing_agent = _check_running_tasks(vin)
        # A warm agent started before this deploy runs an older sidecar, which would drop the
        # scenario intent keys and drive a plain trip: refuse before any campaign write (spec D8).
        if existing_agent and _scenario and str(_scenario) not in ("", "None", "none"):
            _rev_resp = _check_agent_revision_for_scenario(existing_agent)
            if _rev_resp is not None:
                return _rev_resp
        fresh_can_iface = None
        fresh_idle_coords = None
        fresh_revision = None  # (taskDefinitionArn, CMS_EDGE_PATH) for a new agent
        # ── Realistic-bus decision (spec 2026-12-07-fwe-realistic-bus-switch T3.1b) ──
        # Runs AFTER existing_agent is known (rule 9 needs it), BEFORE any campaign
        # write or ECS launch, so a refusal leaves nothing behind.
        _rb_dec = _realistic_bus_decision(
            config,
            caller=caller,
            vin=vin,
            vehicle_id=vehicle_id,
            live_tier=live_tier,
            existing_agent=existing_agent,
            now=datetime.now(timezone.utc),
        )
        if _rb_dec["refusal"] is not None:
            return _rb_dec["refusal"]
        # force_safety_event outside the simulator's choices: the trip task's argparse
        # would exit and the sidecar would drive a plain trip, so refuse before any
        # write (spec D8).
        _fse_val = _force_safety_event_value(config)
        if _fse_val is not None and _fse_val not in _FORCE_SAFETY_EVENT_CHOICES:
            return _resp(400, {
                "success": False,
                "reason": "force_safety_event_invalid",
                "error": (f"force_safety_event {str(_fse_val)[:60]!r} is not one of "
                          f"{list(_FORCE_SAFETY_EVENT_CHOICES)}"),
            })
        # A warm agent started before the sidecar read `forceSafetyEvent` from the trip
        # intent drives a plain trip: refuse it the way a scenario is refused (spec D8,
        # Group 3 review cycle 1 Suggestion 2). Same threshold: the deployed FWE_TASK_DEF
        # revision. A scenario and force_safety_event are exclusive (400 above), so this
        # never runs twice.
        if existing_agent and _fse_val is not None:
            _rev_resp = _check_agent_revision_for_scenario(existing_agent)
            if _rev_resp is not None:
                return _rev_resp
        # FWE_SINGLE_SIM_PROCESS (spec D8): a fresh run never starts the separate
        # fwe-simulator trip task, so what only that task can carry is refused here,
        # before the campaign writes and any launch.
        if (not existing_agent and live_tier is None and _single_sim_process_on()
                and not _fresh_trip_on_sidecar(config)):
            _argv_only = [f for f in _ARGV_ONLY_START_FLAGS if config.get(f)]
            _vs = config.get("vehicles")
            _one_car = isinstance(_vs, list) and len(_vs) == 1
            return _resp(400, {
                "success": False,
                "reason": "needs_separate_trip_task",
                "argvOnlyOptions": _argv_only,
                "error": (
                    "This FWE run needs a separate simulator task, which is off "
                    "(FWE_SINGLE_SIM_PROCESS): "
                    + (f"{', '.join(_argv_only)} can't be carried by a trip intent"
                       if _argv_only else "")
                    + ("" if _one_car else
                       ("; " if _argv_only else "") + "a run drives exactly one car")
                    + ". Nothing was started."
                ),
            })
        _rb_on = _rb_dec["on"]
        _rb_record = _rb_dec["record"]
        _rb_until_ms = int(_rb_dec["record"]["untilMs"]) if _rb_on else None
        if not existing_agent and live_tier is None:
            # The new agent's vehicle-ecu sidecar idles at the vehicle's assigned location
            # (the same lookup and refusals as _agent_start), never at its New York default:
            # that position becomes the car's live position, before the drive and after it
            # (issue 2026-11-11-trip-start-agent-idles-in-new-york). Checked before the bus
            # pick and the campaign writes, so a refusal leaves nothing behind.
            fresh_idle_coords, _loc_refusal = _vehicle_location_coords(
                fresh_vehicle_key, fresh_vehicle_row, caller="_start", coordinates_hint=False)
            if _loc_refusal is not None:
                return _loc_refusal
            print(f"_start: {fresh_vehicle_key} agent idles at {fresh_idle_coords[0]}, "
                  f"{fresh_idle_coords[1]} (vehicle location)")
            fresh_can_iface, _bus_refusal = _pick_can_bus()
            if _bus_refusal is not None:
                return _bus_refusal
            # The revision the new agent will run, read before any write: its
            # CMS_EDGE_PATH picks the vehicle-ecu command (Group 4 review cycle 1,
            # Critical 1) and run_task is pinned to it.
            try:
                fresh_revision = _launch_revision(fwe_agent_task_def)
            except Exception as _rev_exc:
                return _launch_revision_refusal(fwe_agent_task_def, fresh_vehicle_key, _rev_exc)
            if _fresh_trip_on_sidecar(config):
                # The new agent's sidecar will drive this trip (below). Refuse, before
                # any write, what would leave it unable to: a driver value its argparse
                # rejects, or another presence loop on this car (a stopping agent, a
                # trip task) that could take this run's intent
                # (issues/2026-11-11-trip-end-two-position-writers/, reviews c1, c2).
                _drv_refusal = _sidecar_driver_refusal(_driver_args(args))
                if _drv_refusal is not None:
                    return _drv_refusal
                try:
                    _presence_refusal = _car_presence_refusal(
                        vin, vehicle_id, fwe_agent_task_def, fwe_sim_task_def)
                except Exception as e:
                    print(f"_start: presence check failed for {vin}: {type(e).__name__}: {e}")
                    return _resp(503, {"success": False, "retryable": True,
                                       "reason": "agent_state_unknown",
                                       "error": "Couldn't check this car's FWE agent. Retry."})
                if _presence_refusal is not None:
                    return _presence_refusal

        # ── CP8: UDS-DTC wiring ──────────────────────────────────────
        # If the user selected DTC-producing maintenance_scenarios, build
        # the UDS_DTC_MAP env var (consumed by uds_dtc_responder.py inside
        # the fwe-simulator task) and write an ephemeral campaign row with
        # signalsToFetch so CampaignSyncProcessor emits DTC_QUERY actions
        # to the FWE agent. Events without a dtc_code in the event catalog
        # flow through the regular threshold-based path (MaintenanceProcessor),
        # unchanged.
        # ── Baseline telemetry campaign (pre-flight) ─────────────────
        # FWE collects only what a RUNNING campaign asks for. Without one the
        # trip runs, emits CAN frames, completes, and produces NOTHING — with no
        # error anywhere. Ensure coverage before launching rather than letting
        # the operator discover it from an empty trips table.
        _tele_result = _ensure_telemetry_campaign(vin)
        _tele_campaign, _tele_created = _tele_result
        if not _tele_campaign:
            _tele_reason = getattr(_tele_result, 'reason', None) or "no_telemetry_campaign"
            return _resp(409, {
                "success": False,
                "error": (
                    f"No telemetry campaign covers vehicle {vin}, and one could "
                    f"not be created automatically. The trip would run and "
                    f"produce zero telemetry. Reason: {_tele_reason}."
                ),
                "vin": vin,
                "reason": _tele_reason,
            })

        uds_dtc_map, signals_to_fetch, ecus_in_play = _build_uds_dtc_map(
            config.get("maintenance_scenarios") or []
        )
        if signals_to_fetch:
            # Suspend stale per-run DTC campaigns for this vehicle before
            # creating the new one. Without this, old runs that ended without
            # a user-initiated /stop accumulate RUNNING per-run campaigns
            # indefinitely. VIN+name scope: only uds-dtc-{vin[:12]}-* touched.
            _suspend_stale_uds_campaigns_for_vin(vin)
            _ensure_uds_campaign(vin, signals_to_fetch, ecus_in_play, sim_id)
        uds_dtc_map_json = json.dumps(uds_dtc_map) if uds_dtc_map else ""

        # 1. Start FWE agent task if not already running (existing_agent was
        # looked up above, before the campaign writes)
        agent_task_arn = existing_agent
        # Per issues/2026-05-29-cms-sim-fwe-lifecycle-and-lookup-hardening Bug 3:
        # do NOT default can_iface to "vcan0". Either we start a new agent
        # (on the bus _pick_can_bus chose above) or we
        # discover the existing agent's vcan via _resolve_agent_vcan, which
        # raises ValueError on any failure mode rather than falling through.
        can_iface = None
        if not existing_agent:
            # Live-tier drives require the agent to already be running (started
            # 5 minutes earlier by ensure_agent). If there is no agent, return
            # a retryable 503 rather than starting an uncounted agent that the
            # planner's cluster-cap accounting doesn't know about.
            if live_tier is not None and config.get("mode") == "fwe":
                return _resp(503, {
                    "success": False,
                    "error": (
                        "live-tier FWE drive requires the agent to be RUNNING before "
                        "the drive starts; no agent found for this vehicle. "
                        "The dispatcher should have called ensure_agent 5 minutes earlier."
                    ),
                    "reason": "live_tier_fwe_agent_not_running",
                    "retryable": True,
                })
            # The free CAN bus picked before the campaign writes
            can_iface = fresh_can_iface
            # One position writer: unless the request needs the separate trip task, the
            # new agent's own sidecar drives this run's trip (trip intent below) and stays
            # where it ended (issues/2026-11-11-trip-end-two-position-writers/).
            sidecar_trip = _fresh_trip_on_sidecar(config)
            if fresh_revision is None:
                try:
                    fresh_revision = _launch_revision(fwe_agent_task_def)
                except Exception as _rev_exc:
                    return _launch_revision_refusal(
                        fwe_agent_task_def, fresh_vehicle_key, _rev_exc)
            fresh_task_rev, fresh_edge_path = fresh_revision
            try:
                # Build both container overrides via the shared helper so the
                # fwe-agent/vehicle-ecu pairing is structural — no call site can
                # accidentally omit the sidecar override (Fix Group 8 / Fix Group 9,
                # spec 2026-08-04-cms-vehicle-trip-lifecycle-split).
                fwe_agent_base_override, vehicle_ecu_override = (
                    _build_fwe_container_overrides(vehicle_id, vin, can_iface, fuel_type=fuel_type,
                                                   idle_coords=fresh_idle_coords,
                                                   edge_path=fresh_edge_path,
                                                   driver_id=_intent_driver_id(config))
                )
                if sidecar_trip:
                    # The sidecar drives the trip, so it carries the driver the trip
                    # task's argv would have (the car's assigned driver, or the
                    # caller's choice).
                    vehicle_ecu_override = dict(vehicle_ecu_override)
                    vehicle_ecu_override["command"] = (
                        list(vehicle_ecu_override["command"]) + _driver_args(args))
                else:
                    # A separate trip task writes this car's frames for the whole run
                    # (driving, then parked at its route's end until /stop), so the sidecar
                    # sends only its hold frame: its parked tick masked the drive at FWE
                    # (issues/2026-12-14-fwe-scenario-drive-reads-parked). An env var, so
                    # an image without trip_task_owns_bus just ignores it.
                    vehicle_ecu_override = _with_trip_task_owns_bus(vehicle_ecu_override)
                # D2: credentials reach fwe-agent via the cert-init sidecar,
                # never via container env. cert-init carries CERT_SECRET_ARN
                # and EXPECTED_CERTIFICATE_ID; fwe-agent carries endpoint only.
                fwe_agent_override = dict(fwe_agent_base_override)
                fwe_agent_override["environment"] = (
                    fwe_agent_base_override["environment"] + [
                        {"name": "ENDPOINT_URL", "value": iot_endpoint},
                        {"name": "TOPIC_PREFIX", "value": "cms/fleetwise/"},
                    ]
                )
                _agent_run_kwargs = dict(
                    cluster=CLUSTER,
                    taskDefinition=fresh_task_rev,
                    capacityProviderStrategy=cap_strategy,
                    overrides={"containerOverrides": [
                        _cert_init_override,
                        fwe_agent_override,
                        vehicle_ecu_override,
                    ]},
                )
                if live_tier is not None:
                    _agent_run_kwargs["tags"] = _live_tier_tags(live_tier)
                if sidecar_trip:
                    # The agent outlives the run: once the trip completes the run's row
                    # is `completed` and the agent stays on as the car's own agent,
                    # parked where the trip ended. Mark it like a Start agent launch so
                    # the agent counter doesn't page it as an orphan and the host
                    # refresh keeps the marker; /simulation/stop/<id> and a
                    # vehicle-scoped /agent/stop both still stop it.
                    _agent_run_kwargs["startedBy"] = START_AGENT_STARTED_BY
                agent_resp = ecs.run_task(**_agent_run_kwargs)
                agent_task_arn = agent_resp.get("tasks", [{}])[0].get("taskArn")
                _note_bus_start(agent_task_arn, can_iface)
                print(f"Started FWE agent task: {agent_task_arn} on {can_iface}")
                if agent_task_arn:
                    # spec D12: the revision actually started decides the car's edgePath,
                    # as in _agent_start (never raises).
                    _record_edge_path(
                        fresh_vehicle_key,
                        agent_resp["tasks"][0].get("taskDefinitionArn") or fresh_task_rev,
                        edge_path=fresh_edge_path)
            except Exception as e:
                print(f"FWE agent run_task error: {e}")
            if sidecar_trip:
                if not agent_task_arn:
                    _release_fresh_agent(None, sim_id, "agent did not start",
                                         vehicle_key=fresh_vehicle_key)
                    return _resp(500, {
                        "success": False,
                        "error": "The FWE agent did not start, so the trip was not started. Retry.",
                    })
                print(f"_start: {vehicle_id} trip runs on the new agent's sidecar "
                      f"(sim={sim_id}, agent={agent_task_arn})")
                _handed = _hand_trip_to_sidecar(
                    vehicle_id=vehicle_id, sim_id=sim_id, agent_task_arn=agent_task_arn,
                    config=_sidecar_trip_config(config, home_coords=fresh_idle_coords),
                    args=args,
                    uds_dtc_map_json=uds_dtc_map_json,
                    realistic_bus_until_ms=_rb_until_ms,
                    realistic_bus_record=_rb_record,
                )
                if _handed.get("statusCode") != 200:
                    _release_fresh_agent(agent_task_arn, sim_id, "trip intent not written",
                                         vehicle_key=fresh_vehicle_key)
                return _handed
        else:
            # Existing presence process (vehicle-ecu sidecar or presence loop on the
            # agent task) is running.  DDB-poll control channel: write a trip-intent
            # record to the vehicle's DDB item so the presence loop picks it up on
            # its next idle tick.  Do NOT spawn a second fwe-simulator task — that
            # would create a second state owner (VehicleState + command subscriber) on
            # the same vehicle, which is the defect this spec exists to eliminate.
            #
            # When live_tier is set, resolve the per-drive routing and maintenance
            # fields from extra_args (the fresh-task argv flags) and merge them into
            # config so _write_trip_intent can carry them in the intent.
            if live_tier is not None:
                config = dict(config)
                _merge_live_tier_intent_fields(live_tier, config)
            # Per issues/2026-05-29-cms-sim-fwe-lifecycle-and-lookup-hardening Bug 3:
            # even in the reuse path, _resolve_agent_vcan is called so the SIM_TABLE
            # row carries the correct can_iface.  A failure here returns 500; we do
            # NOT fall back to vcan0 (that is the hard constraint).
            try:
                can_iface = _resolve_agent_vcan(existing_agent)
            except ValueError as e:
                msg = str(e)
                print(f"⚠ {msg} — refusing to start simulator on vcan0 fallback")
                return _resp(500, {"success": False, "error": msg})

            return _hand_trip_to_sidecar(
                vehicle_id=vehicle_id, sim_id=sim_id, agent_task_arn=existing_agent,
                config=config, args=args, uds_dtc_map_json=uds_dtc_map_json,
                realistic_bus_until_ms=_rb_until_ms,
                realistic_bus_record=_rb_record,
            )

        # 2. A fresh run the new agent's sidecar can't drive (more than one car, or an
        # argv-only force option; see _fresh_trip_on_sidecar): start a separate
        # simulator task for the trip, the old task-per-trip model. Its presence loop
        # writes the car's position alongside the sidecar's, so this path keeps the
        # two-writer defect of issues/2026-11-11-trip-end-two-position-writers/.
        # Pass UDS_DTC_MAP so the simulator can spawn uds_dtc_responder.py
        # as a subprocess. Empty string means no DTC responder needed.
        sim_env = env_overrides + [
            {"name": "CAN_BUS0", "value": can_iface},
            {"name": "UDS_DTC_MAP", "value": uds_dtc_map_json},
        ]

        # WS4: pin the simulator to the same EC2 instance as the agent so
        # both tasks share the same physical vcan bus. Fall back without
        # constraint if instance resolution fails — do NOT hard-fail the sim.
        placement_constraints = []
        if agent_task_arn:
            ec2_id = _resolve_agent_ec2_instance_id(agent_task_arn)
            if ec2_id:
                placement_constraints = [
                    {"type": "memberOf", "expression": f"ec2InstanceId == {ec2_id}"}
                ]
            else:
                print(f"⚠ WS4: could not resolve EC2 instance for agent {agent_task_arn} — starting simulator without placement constraint")

        # A run that names no city drives from the car's assigned location (the new
        # sidecar's idle position), not the fallback city (prompt 303).
        _vs = config.get("vehicles")
        trip_task_args = _trip_task_args_from_home(
            args, config, fresh_idle_coords,
            one_car=isinstance(_vs, list) and len(_vs) == 1)
        try:
            container_overrides = [
                {"name": "fwe-simulator", "command": trip_task_args, "environment": sim_env},
            ]
            run_task_kwargs = dict(
                cluster=CLUSTER,
                taskDefinition=fwe_sim_task_def,
                capacityProviderStrategy=cap_strategy,
                overrides={"containerOverrides": container_overrides},
            )
            if placement_constraints:
                run_task_kwargs["placementConstraints"] = placement_constraints
            if live_tier is not None:
                run_task_kwargs["tags"] = _live_tier_tags(live_tier)
            resp = ecs.run_task(**run_task_kwargs)
        except Exception as e:
            print(f"FWE sim run_task error: {e}")
            # The agent started above for this run would otherwise stay on, reused by later
            # runs with its sidecar yielding the bus to a trip task that never came.
            _release_fresh_agent(agent_task_arn, sim_id, "trip task did not start",
                                 vehicle_key=fresh_vehicle_key)
            return _resp(500, {"success": False, "error": str(e)})
        if not resp.get("tasks"):
            print(f"FWE sim run_task started no task: {resp.get('failures', [])}")
            _release_fresh_agent(agent_task_arn, sim_id, "trip task did not start",
                                 vehicle_key=fresh_vehicle_key)
            return _resp(500, {"success": False,
                               "error": f"ECS RunTask failed: {resp.get('failures', [])}"})
        config["_agent_task_arn"] = agent_task_arn or ""
    else:
        # Extract vehicle ID for tagging
        vehicle_id = ""
        if isinstance(vehicles, list) and len(vehicles) > 0:
            v = vehicles[0]
            vehicle_id = (v.get("vin") or v.get("vehicleId") or "") if isinstance(v, dict) else str(v)

        # spec 2026-12-10 D12: an MQTT Direct car reads only the legacy JSON, so a stale
        # `edgePath = fwe-only` from an earlier FWE run would make every command
        # undeliverable. Remove it for each car before anything is launched; a failed
        # removal refuses the start.
        if isinstance(vehicles, list):
            for _v in vehicles:
                _key = ((_v.get("vehicleId") or _v.get("vin")) if isinstance(_v, dict)
                        else str(_v))
                if not _key:
                    continue
                if not _clear_edge_path(_key, caller="_start"):
                    return _resp(503, {
                        "success": False, "retryable": True,
                        "reason": "edge_path_not_cleared",
                        "error": (f"Couldn't clear the FWE routing marker on {_key}, so its "
                                  "commands could go undelivered. Nothing was started. Retry."),
                    })

        resp = ecs.run_task(
            cluster=CLUSTER,
            taskDefinition=TASK_DEF,
            launchType="FARGATE",
            networkConfiguration={"awsvpcConfiguration": {
                "subnets": SUBNETS,
                "securityGroups": [SG],
                "assignPublicIp": "DISABLED",
            }},
            overrides={"containerOverrides": [{
                "name": "worker",
                "command": args,
                "environment": env_overrides,
            }]},
            tags=(
                [
                    {"key": "SimulationId", "value": sim_id},
                    {"key": "VehicleId", "value": vehicle_id},
                ] + (_live_tier_tags(live_tier) if live_tier is not None else [])
            ),
            group=f"sim:{vehicle_id}" if vehicle_id else f"sim:{sim_id}",
        )

    task_arn = resp["tasks"][0]["taskArn"] if resp.get("tasks") else None
    if not task_arn:
        return _resp(500, {"success": False, "error": f"ECS RunTask failed: {resp.get('failures', [])}"})

    _sim_row = {
        "simulationId": sim_id,
        "taskArn": task_arn,
        "agentTaskArn": config.get("_agent_task_arn", ""),
        "status": "running",
        "config": json.dumps(config),
        "startTime": now,
        "ttl": int(time.time()) + 86400,
    }
    if live_tier is not None:
        _sim_row["source"] = "live-tier"
        _sim_row["planItem"] = live_tier["plan_item"]
    if _rb_record is not None:
        _sim_row["realisticBus"] = _rb_record
    SIM_TABLE.put_item(Item=_sim_row)

    resp_body = {"success": True, "simulation_id": sim_id, "task_arn": task_arn}
    return _resp(200, resp_body)


def _stop(sim_id):
    item = SIM_TABLE.get_item(Key={"simulationId": sim_id}).get("Item")
    if not item:
        return _resp(404, {"success": False, "error": "Simulation not found"})

    task_arn = item.get("taskArn")
    agent_task_arn = item.get("agentTaskArn") or ""
    # A sidecar run's taskArn is its agent (_hand_trip_to_sidecar), so either stop below
    # can be the one that stops the car's agent.
    agent_stopped = False
    if task_arn:
        try:
            ecs.stop_task(cluster=CLUSTER, task=task_arn, reason="User stopped simulation")
            agent_stopped = bool(agent_task_arn) and task_arn == agent_task_arn
        except Exception:
            pass

    # Per issues/2026-05-29-cms-sim-fwe-lifecycle-and-lookup-hardening Bug 1:
    # also stop the paired FWE agent task so we don't leak one persistent
    # agent (and its vcan slot) per unique VIN ever simulated. agentTaskArn
    # is set by _start when mode=fwe; mqtt_direct sims have no agent and
    # this branch is a no-op.
    if agent_task_arn:
        try:
            ecs.stop_task(cluster=CLUSTER, task=agent_task_arn,
                          reason=f"User stopped sim {sim_id}; releasing paired FWE agent")
            agent_stopped = True
        except Exception as e:
            # Stale or already-stopped agent ARN must not break the
            # user-visible stop. Log and continue.
            print(f"_stop({sim_id}): agent stop_task({agent_task_arn}) failed: "
                  f"{type(e).__name__}: {e}")

    # Clean up ephemeral UDS-DTC campaigns tagged with this sim_id.
    # SUSPEND rather than delete — Lambda IAM has UpdateItem but not DeleteItem
    # on cms-{stage}-campaigns. See _suspend_uds_campaigns_for_sim docstring.
    # Failures logged and swallowed — must not break the stop response.
    _suspend_uds_campaigns_for_sim(sim_id)

    # A run stopped before a sidecar picked up its trip intent leaves the intent on the
    # vehicle row, and the car's next agent start (Start agent, the video kit's
    # restore, the host refresh) would drive it. A fresh run's intent waits through
    # its agent's 1-2 min start, so this is easy to hit. Conditional on this run's id.
    # issues/2026-11-11-trip-end-two-position-writers/
    # The vehicle is picked the way _start picked it (the first car's vehicleId, else its
    # vin); the removal is conditional on this run's id, so any other car is untouched.
    _vid = item.get("vehicleIdForTrips")
    if not _vid:
        try:
            _vehs = json.loads(item.get("config") or "{}").get("vehicles")
            if isinstance(_vehs, list) and _vehs and isinstance(_vehs[0], dict):
                _vid = _vehs[0].get("vehicleId") or _vehs[0].get("vin")
        except (TypeError, ValueError, AttributeError):
            _vid = None
    # spec D12: the stopped agent's `edgePath` marker goes with it. Before the intent
    # removal; a failed write is logged (the stop itself already happened).
    if agent_stopped:
        if _vid:
            _clear_edge_path(_vid, caller="_stop")
        else:
            print(f"⚠ _stop({sim_id}): agent stopped but no vehicle on the run; "
                  "edgePath not cleared")
    if _vid:
        _remove_trip_intent(_vid, sim_id)

    SIM_TABLE.update_item(
        Key={"simulationId": sim_id},
        UpdateExpression="SET #s = :s, endTime = :t",
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues={":s": "stopped", ":t": datetime.now(timezone.utc).isoformat()})

    return _resp(200, {"success": True})


def _trip_vin_for(config, vehicle_id):
    """VIN to count trips under for ``vehicle_id``, read from the run's config.

    Flink keys most trip rows by VIN, so ``_trips_since`` needs it alongside the
    vehicleId. ``config["_vin"]`` is honoured if present, but no writer sets it;
    the VIN normally comes from the ``config["vehicles"]`` entry whose
    ``vehicleId`` matches. Without this, a run that produced a VIN-keyed trip was
    reported as "NO trip was materialised"
    (issues/2026-10-19-sim-zero-data-warning-misses-vin-keyed-trips/).

    Matches on vehicleId only, so another vehicle's trips are never counted.
    Returns None when no VIN can be found.
    """
    if config.get("_vin"):
        return config["_vin"]
    if not vehicle_id:
        return None
    vehicles = config.get("vehicles")
    if not isinstance(vehicles, list):
        return None
    for v in vehicles:
        if isinstance(v, dict) and v.get("vehicleId") == vehicle_id and v.get("vin"):
            return v["vin"]
    return None


def _trips_since(vehicle_id, vin, since_ms):
    """Count trip rows created for this vehicle at/after ``since_ms``.

    Uses the ``vehicleId-startTime-index`` GSI, so this is a bounded Query — NOT
    a scan of the ~93k-row trips table. That matters because /status is polled.

    **Checks BOTH identifiers on purpose.** The trips table is inconsistent about
    what goes in ``vehicleId``: most rows carry a VIN-shaped value
    (e.g. ``1FMUK8KH6SGB16760``) but some rows carry the car's pre-migration id
    (still present in historical trip rows per spec D2).
    Querying only one identifier makes a successful trip look
    like a total failure — which is exactly what happened during the 2026-09-01
    investigation, twice. Until that drift is fixed
    (issues/2026-09-01-trip-vehicleid-identifier-drift/), check both.

    Returns the count, or None if it could not be determined — callers must treat
    None as "unknown", never as zero.
    """
    if not since_ms:
        return None
    table = ddb.Table(f"cms-{STAGE}-storage-trips")
    total = 0
    found_any = False
    for ident in {v for v in (vehicle_id, vin) if v}:
        try:
            resp = table.query(
                IndexName="vehicleId-startTime-index",
                KeyConditionExpression=(
                    Key("vehicleId").eq(ident) & Key("startTime").gte(int(since_ms))
                ),
                Select="COUNT",
            )
            total += int(resp.get("Count", 0))
            found_any = True
        except Exception as e:
            print(f"⚠ _trips_since: query failed for vehicleId={ident!r}: "
                  f"{type(e).__name__}: {e}")
    return total if found_any else None


def _stopped_task_outcome(task):
    """Terminal status for a sim whose ECS task has STOPPED: ``(status, reason)``.

    ``completed`` only when the task ran and every container that reports an
    exit code exited 0. A container exiting non-zero, or a task that never
    started, is ``failed`` with a short reason. Before this, every STOPPED task
    was recorded ``completed``, so a run whose MQTT clients all failed (sim
    44f5fc0e, no IoT certificate for any of its vehicles) read as a success
    (issues/2026-10-07-fleet-map-locations-route-times-out).
    """
    if (task or {}).get("stopCode") == "TaskFailedToStart":
        return "failed", "task failed to start"
    for c in (task or {}).get("containers") or []:
        code = c.get("exitCode")
        if code is not None and code != 0:
            return "failed", f"container {c.get('name', '?')} exited {code}"
    return "completed", None


def _record_stopped(sim_id, status, reason, when_iso):
    """Write a reconciled terminal status (and its reason, if any) to the sim row."""
    expr = "SET #s = :s, endTime = :t"
    values = {":s": status, ":t": when_iso}
    if reason:
        expr += ", failureReason = :r"
        values[":r"] = reason
    SIM_TABLE.update_item(
        Key={"simulationId": sim_id},
        UpdateExpression=expr,
        ExpressionAttributeNames={"#s": "status"},
        ExpressionAttributeValues=values)


def _status(sim_id, *, caller=None):
    item = SIM_TABLE.get_item(Key={"simulationId": sim_id}).get("Item")
    if not item:
        return _resp(404, {"error": "Simulation not found"})

    task_arn = item.get("taskArn")
    ecs_status = None
    if task_arn and item.get("status") == "running":
        try:
            resp = ecs.describe_tasks(cluster=CLUSTER, tasks=[task_arn])
            tasks = resp.get("tasks", [])
            failures = resp.get("failures", [])
            if tasks:
                ecs_status = tasks[0]["lastStatus"]
                if ecs_status == "STOPPED":
                    _outcome, _reason = _stopped_task_outcome(tasks[0])
                    item["status"] = _outcome
                    if _reason:
                        item["failureReason"] = _reason
                    _record_stopped(sim_id, _outcome, _reason, datetime.now(timezone.utc).isoformat())
                    # ECS task finished naturally (not via /stop). Clean up
                    # ephemeral UDS-DTC campaigns now that the run is over.
                    # Mirrors the same call in _stop for user-initiated stops.
                    _suspend_uds_campaigns_for_sim(sim_id)
            elif failures:
                # Task expired from ECS — mark as completed
                ecs_status = "GONE"
                item["status"] = "completed"
                SIM_TABLE.update_item(
                    Key={"simulationId": sim_id},
                    UpdateExpression="SET #s = :s, endTime = :t",
                    ExpressionAttributeNames={"#s": "status"},
                    ExpressionAttributeValues={":s": "completed", ":t": datetime.now(timezone.utc).isoformat()})
                # Task expired; same cleanup as the STOPPED path.
                _suspend_uds_campaigns_for_sim(sim_id)
        except Exception:
            pass

    # ── Zero-data detection ───────────────────────────────────────────────
    # A simulation that reaches `completed` without the vehicle's trip count
    # advancing produced NO data. That is a silent failure the operator cannot
    # otherwise see: the run looks successful at every layer. Surfacing it here
    # means the status the UI already polls carries the verdict.
    # See issues/2026-09-01-trip-simulation-zero-telemetry-no-campaign/.
    # CORRECTED 2026-09-01. The first version of this check compared the
    # vehicle's `totalTrips` counter against a baseline, and that produced a FALSE
    # POSITIVE: sim 4b33add3 materialised a real COMPLETED trip (distance 3.74,
    # a real GPS fix) while `totalTrips` stayed at 210, because trip completion
    # does not update the vehicle aggregate. The counter answers a different
    # question than "did this run produce data".
    #
    # Authoritative signal = trip ROWS created since the run started.
    _zero_data = None
    # Materialised trip count. Computed for EVERY status, not only `completed`.
    #
    # It was previously computed inside the `completed` branch, used once for the
    # zero-data verdict, and then discarded — so the one real measure of whether a
    # run is producing data existed server-side and reached no caller. Meanwhile the
    # UI's two data rows read `message_count` and `last_message_at`, which this
    # endpoint has never returned, and rendered a permanent em-dash.
    # See issues/2026-09-22-cs-simulate-session-panel-reads-fields-that-never-existed/.
    #
    # Running it on every poll is deliberate and cheap: `_trips_since` is a bounded
    # COUNT Query against `vehicleId-startTime-index` (never a table scan) — its own
    # docstring notes it is shaped that way precisely because /status is polled.
    _since = item.get("runStart") or item.get("startTime")
    _since_ms = None
    if _since:
        try:
            _since_ms = int(
                datetime.fromisoformat(str(_since)).timestamp() * 1000)
        except Exception:
            _since_ms = None
    _trips_vehicle_id = item.get("vehicleIdForTrips")
    _trips_materialised = _trips_since(
        _trips_vehicle_id,
        _trip_vin_for(json.loads(item.get("config", "{}")) or {}, _trips_vehicle_id),
        _since_ms)
    if item.get("status") == "completed":
        if _trips_materialised is not None:
            # None means "could not determine" and must never read as zero — the
            # zero-data verdict is only meaningful on a real count.
            _zero_data = (_trips_materialised == 0)
            print(f"ℹ sim={sim_id} trips materialised since run start: {_trips_materialised}")

    config = json.loads(item.get("config", "{}"))
    vehicles = config.get("vehicles", config.get("vehicles", 10))
    vehicle_count = len(vehicles) if isinstance(vehicles, list) else vehicles
    total_trips = config.get("trips", 3) * vehicle_count

    # Fetch logs from CloudWatch
    mode = config.get("mode", "mqtt_direct")
    # Bound the console read to this run. `_since_ms` is already parsed above for
    # `_trips_since`; reuse it rather than re-parsing. The tail bound is applied
    # ONLY once the run is no longer producing output — for a running sim the
    # newest events in [runStart, now) are exactly what the live console wants.
    # See issues/2026-09-23-sim-logs-pane-empty-heartbeat-crowds-out-run-output/.
    _log_end_ms = None
    if item.get("status") != "running" and item.get("endTime"):
        try:
            _log_end_ms = int(
                datetime.fromisoformat(str(item.get("endTime"))).timestamp() * 1000
            ) + LOG_WINDOW_TAIL_GRACE_MS
        except Exception:
            _log_end_ms = None
    sim_logs, fwe_logs = _get_worker_logs(
        task_arn, mode,
        agent_task_arn=item.get("agentTaskArn"),
        start_time_ms=_since_ms,
        end_time_ms=_log_end_ms,
    )
    _data_warning = None
    if _zero_data:
        _data_warning = (
            "Simulation completed but NO trip was materialised for this vehicle. "
            "The most common cause is no RUNNING FleetWise campaign covering it, "
            "so the agent reads the CAN bus and discards every frame. Check: "
            "python3 deployment/scripts/deploy_vehicle_campaign.py "
            f"--vehicle-name <the agent's VEHICLE_NAME, not the cert thingName>"
        )
        print(f"⚠ ZERO-DATA: sim={sim_id} completed with no trip-count advance")

    # Surface the zero-data verdict on the payload the UI already polls.
    _extra = {'dataWarning': _data_warning} if _data_warning else {}
    # A reconciled failure says why; the CS Simulate screen shows `error` when a
    # poll ends `failed` (built only from the container name and exit code).
    if item.get("status") == "failed" and item.get("failureReason"):
        _extra["error"] = f"Simulation failed: {item['failureReason']}."
    return _resp(200, {
        **_extra,
        "id": sim_id,
        "status": item.get("status"),
        "start_time": item.get("startTime"),
        "end_time": item.get("endTime"),
        "task_arn": task_arn,
        "ecs_status": ecs_status,
        "config": config,
        # Last telemetry timestamp for the vehicle this run drives.
        #
        # The UI has always read `last_message_at` and this endpoint has never sent
        # it. The value is real and live — `lastSeenAt` on the vehicle row, written
        # by the telemetry path — it simply was never plumbed through.
        #
        # `None` when unknown, never a placeholder string: the caller renders its own
        # em-dash, and a fabricated timestamp would be worse than a blank.
        "last_message_at": _vehicle_last_seen_at(item.get("vehicleIdForTrips")),
        "trips": {
            # Requested, not achieved: config.trips x vehicle_count. Kept under its
            # original name so existing callers are unaffected, but it is an echo of
            # the request and must not be read as progress.
            "total": total_trips,
            # Achieved. The real count of trip rows created since this run started,
            # or None when it could not be determined ("unknown", never zero).
            "materialised": _trips_materialised,
            # Placeholders from the original implementation, never populated. Left in
            # place because removing a key is a breaking change for any caller that
            # reads it; verified 2026-09-22 that nothing does. Prefer `materialised`.
            "completed": 0,
            "progress": 0,
        },
        "output": sim_logs,
        "fwe_logs": fwe_logs,
        # Scenario fields (spec D8): present only when this was a scenario run
        # (the sidecar writes them to the simulations row).  Convert Decimals
        # to int/float so callers read numbers, not strings (suggestion fix).
        **({
            "scenario": _decimal_to_number(item["scenario"]),
        } if "scenario" in item else {}),
        **({
            "scenarioEvents": _decimal_to_number(item["scenarioEvents"]),
        } if "scenarioEvents" in item else {}),
        # realisticBus: present when the switch wrote a record (spec D6, D9).
        # Numbers converted from Decimal; requestedBy stripped for non-admins (M28).
        **({
            "realisticBus": _rb_for_caller(item["realisticBus"], caller),
        } if "realisticBus" in item else {}),
    })


def _vehicle_last_seen_at(vehicle_id):
    """Return a vehicle's last telemetry timestamp (``lastSeenAt``), or None.

    Best-effort and fail-soft by design: /status is polled, and a status response
    that 500s because a supplementary field could not be read would take the log
    panes down with it. Every failure path yields None, which the caller renders as
    "unknown" rather than as a zero or a stale value.

    One GetItem on the primary key per poll. The same table is already read
    elsewhere in this handler, so this adds no IAM surface.
    """
    if not vehicle_id:
        return None
    try:
        row = ddb.Table(f"cms-{STAGE}-storage-vehicles").get_item(
            Key={"vehicleId": vehicle_id}).get("Item") or {}
    except Exception:
        return None
    seen = row.get("lastSeenAt")
    return str(seen) if seen else None


def _get_worker_logs(task_arn, mode="mqtt_direct", agent_task_arn=None,
                     start_time_ms=None, end_time_ms=None):
    """Fetch this run's logs from CloudWatch. Returns (sim_logs, fwe_logs).

    `start_time_ms` / `end_time_ms` bound the read to THE RUN rather than to the
    stream. They protect DIFFERENT properties — established by mutation testing,
    not by reasoning — see
    issues/2026-09-23-sim-logs-pane-empty-heartbeat-crowds-out-run-output/:

      * `end_time_ms` protects OUTPUT PRESENCE on a completed run. Without it the
        window runs to `now`; `startFromHead=False` then lands on the newest
        events, which are the keepalive the long-lived agent has emitted since —
        the filter below drops all of them and the console shows "Waiting for
        simulator output..." for a run that produced output normally. A 17-hour-old
        run accrues tens of thousands of keepalive events after its last real line,
        so no value of `limit` rescues an unbounded upper edge.
      * `start_time_ms` protects OUTPUT ATTRIBUTION. It does NOT affect presence:
        keepalive is filtered regardless, so dropping the lower bound leaves the
        pane populated. What it prevents is an EARLIER run's real output appearing
        as this run's, because the agent outlives runs and one stream spans several.

    Pass `end_time_ms=None` for a RUNNING sim: the window is then [runStart, now),
    whose newest events are what a live console wants.

    FWE mode reads three sources:
      [0] /ecs/cms-{STAGE}/fwe-simulator — fresh-path sim task stdout
      [1] /ecs/cms-{STAGE}/fwe-agent     — C++ agent binary stdout (returned as fwe_logs)
      [2] /ecs/cms-{STAGE}/vehicle-ecu   — PresenceLoop stdout inside the agent's
                                            vehicle-ecu sidecar (reuse-path sim output)

    Reuse-path sims (spec 2026-08-04-cms-vehicle-trip-lifecycle-split) drive trips from
    PresenceLoop.run_trips() inside the persistent agent's vehicle-ecu sidecar, not from
    a separately-spawned fwe-simulator task. That output lives in the vehicle-ecu log
    group. Fresh-path sims spawn a real fwe-simulator task, so source [0] is populated
    and source [2] returns empty. At most one of the two is non-empty per sim; sorting
    by timestamp keeps interleaved lines correct if both ever coexist.
    """
    if not task_arn:
        return [], []
    task_id = task_arn.split("/")[-1]
    if mode == "fwe":
        agent_task_id = agent_task_arn.split("/")[-1] if agent_task_arn else task_id
        sources = [
            (f"/ecs/cms-{STAGE}/fwe-simulator", f"sim/fwe-simulator/{task_id}"),
            (f"/ecs/cms-{STAGE}/fwe-agent", f"fwe/fwe-agent/{agent_task_id}"),
            # vehicle-ecu sidecar shares the agent's task ID (same-task sidecar).
            (f"/ecs/cms-{STAGE}/vehicle-ecu", f"vehicle-ecu/vehicle-ecu/{agent_task_id}"),
        ]
    else:
        sources = [(WORKER_LOG_GROUP, f"worker/worker/{task_id}")]
    results = []
    for log_group, stream_name in sources:
        entries = []
        try:
            # Window the read to the run. The noise filter below runs AFTER the
            # limit, so it can only ever shrink an already-crowded window —
            # bounding the window is what gives the filter something to keep.
            read_kwargs = {
                "logGroupName": log_group,
                "logStreamName": stream_name,
                "limit": LOG_EVENT_FETCH_LIMIT,
                "startFromHead": False,
            }
            if start_time_ms is not None:
                read_kwargs["startTime"] = int(start_time_ms)
            if end_time_ms is not None:
                read_kwargs["endTime"] = int(end_time_ms)
            resp = logs_client.get_log_events(**read_kwargs)
            for ev in resp.get("events", []):
                msg = ev.get("message", "").strip()
                if not msg:
                    continue
                for line in msg.split("\t"):
                    line = line.strip()
                    if line and not line.startswith("🔍 MQTT LOG") and not line.startswith("🔍 Socket"):
                        entries.append({
                            "timestamp": datetime.fromtimestamp(ev["timestamp"] / 1000, tz=timezone.utc).isoformat(),
                            "message": line,
                        })
        except Exception as e:
            # NEVER swallow this silently. An AccessDenied here is
            # indistinguishable from "no output yet" to the caller, and that is
            # exactly how a missing IAM grant on /ecs/{stage}/vehicle-ecu
            # presented as the UI waiting forever on "Waiting for simulator
            # output..." while the trip ran normally. A log line is the only
            # thing that makes an unreadable log group observable.
            # See issues/2026-09-01-simulator-output-invisible-vehicle-ecu-logs-ungranted/.
            print(f"⚠ _get_worker_logs: cannot read {log_group} "
                  f"stream={stream_name}: {type(e).__name__}: {e}")
        results.append(entries[-50:])
    # Merge fwe-simulator (fresh-path) + vehicle-ecu (reuse-path) into sim_logs so both
    # paths surface through d.output without a UI change. fwe-agent stays as fwe_logs.
    sim_entries = results[0] if results else []
    fwe_entries = results[1] if len(results) > 1 else []
    ecu_entries = results[2] if len(results) > 2 else []
    sim_logs = sorted(sim_entries + ecu_entries, key=lambda e: e["timestamp"])[-100:]
    return sim_logs, fwe_entries


# /list returns every running row plus this many of the newest other rows.
# Running rows are never capped: a run missing from the list has no Stop button
# (issues/2026-12-23-sim-list-misses-running-runs/).
_LIST_HISTORY_LIMIT = 50
# Scan pages to follow on /list (1 MB each). The table is TTL-bounded (1-2 days)
# and holds a few hundred rows, so one page is the norm; the cap only stops a
# runaway loop.
_LIST_SCAN_MAX_PAGES = 50
# ECS DescribeTasks accepts at most 100 task ARNs per call.
_DESCRIBE_TASKS_BATCH = 100


def _scan_all_simulations():
    """Every SIM_TABLE row, following LastEvaluatedKey (bounded)."""
    items = []
    kwargs = {}
    for _ in range(_LIST_SCAN_MAX_PAGES):
        resp = SIM_TABLE.scan(**kwargs)
        items.extend(resp.get("Items", []))
        last = resp.get("LastEvaluatedKey")
        if not last:
            return items
        kwargs["ExclusiveStartKey"] = last
    print(f"_list: scan page cap ({_LIST_SCAN_MAX_PAGES}) reached; "
          f"listing the {len(items)} rows read so far")
    return items


def _cap_list_history(sims, limit=None):
    """Keep every live sim (running or intent_pending) and the newest `limit` others, newest first."""
    limit = _LIST_HISTORY_LIMIT if limit is None else limit
    ordered = sorted(sims, key=lambda s: s.get("start_time") or "", reverse=True)
    kept, others = [], 0
    for s in ordered:
        if s.get("status") in ("running", "intent_pending"):
            kept.append(s)
        elif others < limit:
            kept.append(s)
            others += 1
    return kept


def _list(*, caller=None, cap=True):
    items = _scan_all_simulations()

    # Lazily reconcile stale "running" rows before returning. Mirrors the
    # logic in _status(): when a row claims status=running but the
    # referenced ECS task is either STOPPED or gone (failure), update the
    # row to status=completed. Without this, the /simulation/list endpoint
    # accumulates stale "running" rows whenever an ECS task terminates
    # without a user hitting /stop (e.g., natural completion, container
    # crash, instance refresh), which pollutes the UI's live-sim view.
    #
    # Batched: one ECS DescribeTasks call per 100 running rows (the API's
    # per-call limit), rather than one per row.
    running_items = [i for i in items if i.get("status") == "running" and i.get("taskArn")]
    ecs_status_by_arn = {}
    ecs_task_by_arn = {}
    task_arns = list(dict.fromkeys(i["taskArn"] for i in running_items))
    for start in range(0, len(task_arns), _DESCRIBE_TASKS_BATCH):
        batch = task_arns[start:start + _DESCRIBE_TASKS_BATCH]
        try:
            resp_ecs = ecs.describe_tasks(cluster=CLUSTER, tasks=batch)
            for t in resp_ecs.get("tasks", []):
                ecs_status_by_arn[t["taskArn"]] = t.get("lastStatus")
                ecs_task_by_arn[t["taskArn"]] = t
            # Tasks that ECS couldn't find (aged out / never existed) come
            # back as failures with a .arn field. Treat as GONE.
            for f in resp_ecs.get("failures", []):
                arn = f.get("arn")
                if arn:
                    ecs_status_by_arn[arn] = "GONE"
        except Exception as e:
            # Don't let an ECS hiccup break the list endpoint — just
            # return rows as-is and let _status() reconcile them later.
            print(f"_list reconciliation: ecs.describe_tasks failed: {e}")

    now_iso = datetime.now(timezone.utc).isoformat()
    newly_completed_sim_ids = []
    for item in running_items:
        ecs_status = ecs_status_by_arn.get(item["taskArn"])
        if ecs_status in ("STOPPED", "GONE"):
            # GONE carries no exit codes, so it stays `completed` as before.
            outcome, reason = (_stopped_task_outcome(ecs_task_by_arn.get(item["taskArn"]))
                               if ecs_status == "STOPPED" else ("completed", None))
            item["status"] = outcome
            item["endTime"] = now_iso
            if reason:
                item["failureReason"] = reason
            try:
                _record_stopped(item["simulationId"], outcome, reason, now_iso)
                newly_completed_sim_ids.append(item["simulationId"])
            except Exception as e:
                # Best-effort — if the DDB write fails we still return the
                # corrected in-memory view for THIS response; next read
                # will retry.
                print(f"_list reconciliation: DDB update failed for "
                      f"{item['simulationId']}: {e}")

    # Suspend per-run UDS-DTC campaigns for all newly-completed sims in one
    # campaigns-table scan rather than one scan per sim.
    if newly_completed_sim_ids:
        _suspend_uds_campaigns_for_sims(newly_completed_sim_ids)

    sims = []
    for item in items:
        config = json.loads(item.get("config", "{}"))
        vehicles = config.get("vehicles", 10)
        vehicle_count = len(vehicles) if isinstance(vehicles, list) else vehicles
        sim_entry = {
            "id": item["simulationId"],
            "status": item.get("status"),
            "start_time": item.get("startTime"),
            "end_time": item.get("endTime"),
            "task_arn": item.get("taskArn"),
            "config": config,
            "trips": {
                "total": config.get("trips", 3) * vehicle_count,
                "completed": 0,
                "progress": 0,
            },
        }
        if "realisticBus" in item:
            sim_entry["realisticBus"] = _rb_for_caller(item["realisticBus"], caller)
        sims.append(sim_entry)
    sims.sort(key=lambda s: s.get("start_time") or "", reverse=True)
    if cap:
        sims = _cap_list_history(sims)
    return _resp(200, {"simulations": sims, "count": len(sims)})


def _drivers():
    try:
        drivers_table = ddb.Table(f"cms-{STAGE}-storage-drivers")
        resp = drivers_table.scan(
            FilterExpression="attribute_exists(driverId)",
            ProjectionExpression="driverId, firstName, lastName, email, #s",
            ExpressionAttributeNames={"#s": "status"})
        drivers = [{"driverId": d["driverId"],
                     "name": f"{d.get('firstName', '')} {d.get('lastName', '')}".strip(),
                     "email": d.get("email", ""),
                     "status": d.get("status", "active")}
                    for d in resp.get("Items", [])]
        return _resp(200, {"success": True, "drivers": drivers, "count": len(drivers)})
    except Exception as e:
        return _resp(200, {"success": False, "drivers": [], "count": 0, "error": str(e)})


def _presets():
    _lib = _load_scenario_library()
    return _resp(200, {
        "presets": [
            {"id": "quick", "name": "Quick Test", "description": "1 vehicle, 1 trip",
             "config": {"trips": 1, "vehicles": 1, "city": "seattle", "safety_rate": 0.1}},
            {"id": "fleet", "name": "Fleet Demo", "description": "5 vehicles, 3 trips each",
             "config": {"trips": 3, "vehicles": 5, "city": "seattle", "safety_rate": 0.15}},
            {"id": "stress", "name": "Stress Test", "description": "10 vehicles, 5 trips, high safety events",
             "config": {"trips": 5, "vehicles": 10, "city": "nyc", "safety_rate": 0.5}},
        ],
        # Scenario library (spec D8): names, titles, descriptions and minimum
        # route lengths for the simulator's scenario picker.
        "scenarios": _ss_index(_lib) if _lib is not None else [],
    })




def _vehicle_vin(vehicle_id):
    """VIN for a vehicleId, or None. A GetItem — the table is keyed on vehicleId."""
    if not vehicle_id:
        return None
    try:
        row = ddb.Table(f"cms-{STAGE}-storage-vehicles").get_item(
            Key={"vehicleId": vehicle_id},
            ProjectionExpression="vin",
        ).get("Item") or {}
        vin = row.get("vin")
        return str(vin) if vin else None
    except Exception as e:
        print(f"⚠️ _vehicle_vin({vehicle_id}) failed: {type(e).__name__}: {e}")
        return None


def _resolve_vin_to_vehicle_id(vin):
    """vehicleId for a VIN, or None.

    Paginated scan, deliberately WITHOUT Limit. There is no VIN GSI on the
    vehicles table (verified), and DynamoDB applies Limit BEFORE the
    FilterExpression — so `scan(FilterExpression="vin = :v", Limit=1)` examines
    exactly one item and filters it, returning 0 matches unless the target VIN
    happens to be scanned first. Measured 2026-08-19 on the 59-row staging table:
    Limit=1 -> ScannedCount 1 / Count 0; unlimited -> ScannedCount 59 / Count 1.

    Extracted from the identical block inlined in `_agent_stop`, which carried
    that whole explanation and was the only copy. Callers that authorize on the
    result need one shared implementation, not two.
    """
    if not vin:
        return None
    try:
        table = ddb.Table(f"cms-{STAGE}-storage-vehicles")
        scan_kwargs = {
            "FilterExpression": "vin = :v",
            "ExpressionAttributeValues": {":v": vin},
            "ProjectionExpression": "vehicleId",
        }
        while True:
            resp = table.scan(**scan_kwargs)
            items = resp.get("Items") or []
            if items:
                return items[0]["vehicleId"]
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                return None
            scan_kwargs["ExclusiveStartKey"] = lek
    except Exception as e:
        print(f"⚠️ _resolve_vin_to_vehicle_id({vin}) failed: {type(e).__name__}: {e}")
        return None


def _resolve_vins_to_vehicle_ids(vins):
    """{vin: vehicleId} for the VINs that resolve, via the vehicles table's vin-index GSI.

    Used by the non-admin `/campaigns` filter, which resolves one VIN per `vehicle:`
    campaign entry. `_resolve_vin_to_vehicle_id` above pages a full-table scan per
    VIN (its docstring predates the GSI); at 4,000+ vehicles that is several pages per
    VIN, repeated per entry, inside a request API Gateway cuts off at 29 s. The API
    role's `{prefix}-storage-*` grant covers the index ARN. `_resolve_vin_to_vehicle_id`
    is left as it is because the FWE host-refresh Lambda imports it and its role grants
    GetItem/Scan on the table only, not Query on the index.

    Fails closed: a VIN whose lookup errors or finds nothing is absent from the result,
    so the caller does not admit its entry.
    """
    out = {}
    if not vins:
        return out
    table = ddb.Table(f"cms-{STAGE}-storage-vehicles")
    for vin in dict.fromkeys(v for v in vins if v):
        try:
            resp = table.query(
                IndexName="vin-index",
                KeyConditionExpression=Key("vin").eq(vin),
                ProjectionExpression="vehicleId",
                Limit=1,
            )
            items = resp.get("Items") or []
            if items and items[0].get("vehicleId"):
                out[vin] = items[0]["vehicleId"]
        except Exception as e:
            print(f"⚠️ _resolve_vins_to_vehicle_ids({vin}) failed: {type(e).__name__}: {e}")
    return out


def _usable_coords(lat, lng):
    """(lat, lng) as floats when both are numbers, finite and in range; else None.

    (0, 0) counts as missing: seeds and injectors write 0 for an absent position.
    Strings and Decimals that parse are accepted (request bodies and DynamoDB rows).
    """
    if isinstance(lat, bool) or isinstance(lng, bool):
        return None
    try:
        la, ln = float(lat), float(lng)
    except (TypeError, ValueError, ArithmeticError):
        return None
    # Also rejects NaN and infinities: every comparison with NaN is False.
    if not (-90.0 <= la <= 90.0 and -180.0 <= ln <= 180.0):
        return None
    if la == 0.0 and ln == 0.0:
        return None
    return la, ln


def _location_unknown(vehicle_key, why, *, coordinates_hint=True):
    # Only /agent/start uses cityLat/cityLng for the agent's idle position; a trip start
    # (_start) uses them only as the trip's start (prompt 303), so it doesn't offer them.
    what_to_do = ("Assign the vehicle a location, or pass cityLat and cityLng."
                  if coordinates_hint else "Assign the vehicle a location.")
    return _resp(409, {
        "error": (f"Can't start the agent for {vehicle_key}: {why}, so it has no location to "
                  f"start at. {what_to_do}"),
        "reason": "vehicle_location_unknown",
    })


# AWS error codes that clear on their own. Any other ClientError (AccessDenied, a missing
# table) is permanent: retrying it every dispatcher tick would hide it in `Deferred`, which
# has no alarm, where a non-retryable refusal fails the item and `lt-failed` pages.
_TRANSIENT_READ_ERRORS = frozenset({
    "ThrottlingException", "ProvisionedThroughputExceededException", "RequestLimitExceeded",
    "InternalServerError", "ServiceUnavailable",
})


def _location_unreadable(vehicle_key, exc):
    """503 + retryable for a transient read error (throttling, 5xx, connection), so the
    live-tier dispatcher retries on its next tick; 500 for a permanent one."""
    error = getattr(exc, "response", None)
    code = (error.get("Error") or {}).get("Code") if isinstance(error, dict) else None
    transient = code is None or code in _TRANSIENT_READ_ERRORS
    body = {
        "error": f"Couldn't read the location of {vehicle_key}; the agent was not started.",
        "reason": "vehicle_location_unreadable",
    }
    if transient:
        body["retryable"] = True
    return _resp(503 if transient else 500, body)


def _vehicle_location_coords(vehicle_key, vehicle_row, *, caller="_agent_start",
                             coordinates_hint=True):
    """Coordinates of the location the vehicle row assigns, or a refusal.

    The key is the vehicle row's own `fleetId` + `locationId` in
    `cms-{stage}-storage-fleet-locations`, the table the live-tier planner starts every drive
    from (the planner takes `fleetId` from the roster entry; for the 18 roster cars the two
    agreed on 2026-11-04). The row's `lastLatitude`/`lastLongitude` are not used: only seeds
    and backfills write them, and on 2026-11-04 they were absent on 102 staging vehicles and
    74-655 mi from the assigned location on all 79 VEH-CS-DEMO cars
    (issues/2026-11-04-hand-started-agent-idles-in-new-york/).

    `caller` names the start path in the log line; `coordinates_hint` is False for a
    caller whose cityLat/cityLng don't set the agent's idle position (_start: they only
    set the trip's start, prompt 303), so the refusal doesn't offer them.

    Returns ((lat, lng), None) or (None, response).
    """
    row = vehicle_row if isinstance(vehicle_row, dict) else {}
    fleet_id, location_id = row.get("fleetId"), row.get("locationId")
    if not (isinstance(fleet_id, str) and fleet_id and isinstance(location_id, str) and location_id):
        why = "its vehicle row names no fleetId and locationId" if row else "it has no vehicle row"
        return None, _location_unknown(vehicle_key, why, coordinates_hint=coordinates_hint)
    try:
        loc = ddb.Table(f"cms-{STAGE}-storage-fleet-locations").get_item(
            Key={"fleetId": fleet_id, "locationId": location_id}
        ).get("Item")
    except Exception as exc:
        print(f"⚠ {caller}: location lookup for {vehicle_key!r} "
              f"({fleet_id}/{location_id}) failed: {type(exc).__name__}: {exc}")
        return None, _location_unreadable(vehicle_key, exc)
    if not isinstance(loc, dict):
        return None, _location_unknown(
            vehicle_key, f"its location {location_id} is not in fleet {fleet_id}",
            coordinates_hint=coordinates_hint)
    coords = _usable_coords(loc.get("latitude"), loc.get("longitude"))
    if coords is None:
        return None, _location_unknown(
            vehicle_key, f"its location {location_id} has no usable latitude and longitude",
            coordinates_hint=coordinates_hint)
    return coords, None


EDGE_PATH_FWE_ONLY = "fwe-only"
# The car-local SOVD socket; same path as the vehicle-ecu task-definition command
# (deployment/stacks/simulation_stack.py).
VEHICLE_ECU_SOVD_SOCKET = "/run/cms-car-local/sovd.sock"


def _task_def_edge_path(task_def_arn):
    """The `CMS_EDGE_PATH` value in the fwe-agent container of this exact revision.

    None when the container or the entry is absent. Raises when the task definition
    can't be read; the caller fails closed.
    """
    td = ecs.describe_task_definition(taskDefinition=task_def_arn)["taskDefinition"]
    return _edge_path_of(td)


def _edge_path_of(td):
    """`CMS_EDGE_PATH` of the fwe-agent container in a described task definition."""
    for container in td.get("containerDefinitions", []):
        if container.get("name") != "fwe-agent":
            continue
        for env in container.get("environment", []):
            if env.get("name") == "CMS_EDGE_PATH":
                return env.get("value")
    return None


_EDGE_PATH_UNREAD = object()


def _launch_revision(task_def):
    """Describe the revision `run_task` will start: (taskDefinitionArn, CMS_EDGE_PATH).

    Launch paths pass the returned ARN to `run_task`, so the vehicle-ecu override built
    from this edge path and the revision that runs are the same one (Group 4 review
    cycle 1, Critical 1). Raises when the revision can't be read or carries no ARN;
    the caller refuses the launch.
    """
    td = ecs.describe_task_definition(taskDefinition=task_def)["taskDefinition"]
    arn = td.get("taskDefinitionArn")
    if not isinstance(arn, str) or not arn:
        raise ValueError(f"describe_task_definition({task_def!r}) returned no taskDefinitionArn")
    return arn, _edge_path_of(td)


def _launch_revision_refusal(task_def, vehicle_key, exc):
    print(f"⚠ could not read the FWE agent revision {task_def!r} for {vehicle_key!r}: "
          f"{type(exc).__name__}: {exc}; launch refused")
    return _resp(503, {
        "success": False, "retryable": True, "reason": "agent_revision_unreadable",
        "error": "Couldn't read the FWE agent task definition, so nothing was started. Retry.",
    })


def _record_edge_path(vehicle_key, task_def_arn, edge_path=_EDGE_PATH_UNREAD):
    """Record on the vehicle row whether the started agent's revision is FWE-only.

    spec 2026-12-10-one-cloud-connection-per-car D12: the commands Lambda sends protobuf
    only when `edgePath == "fwe-only"`. Exact match, no case folding or strip. Any other
    value, an absent marker or a task definition we can't read leaves the car without
    `edgePath` (fail closed: it keeps today's dual publish). A failure here never fails
    the start, which already succeeded.

    Launch paths pass `edge_path`, the value `_launch_revision` read before `run_task`
    (one read per launch); without it the revision is described here.
    """
    if edge_path is not _EDGE_PATH_UNREAD:
        value = edge_path
    else:
        try:
            value = _task_def_edge_path(task_def_arn)
        except Exception as exc:
            print(f"⚠ _agent_start: could not read CMS_EDGE_PATH from {task_def_arn!r} for "
                  f"{vehicle_key!r}: {type(exc).__name__}: {exc}; edgePath not set")
            value = None
    if value == EDGE_PATH_FWE_ONLY:
        update = {"UpdateExpression": "SET edgePath = :v",
                  "ExpressionAttributeValues": {":v": EDGE_PATH_FWE_ONLY}}
    else:
        update = {"UpdateExpression": "REMOVE edgePath"}
    try:
        ddb.Table(f"cms-{STAGE}-storage-vehicles").update_item(
            Key={"vehicleId": vehicle_key},
            ConditionExpression="attribute_exists(vehicleId)", **update)
    except Exception as exc:
        if "ConditionalCheckFailed" in str(exc) or "ConditionalCheckFailed" in type(exc).__name__:
            # No vehicle row under this key: write nothing rather than create a stub row.
            print(f"⚠ _agent_start: no vehicle row for {vehicle_key!r}; edgePath not written")
            return
        print(f"⚠ _agent_start: failed to write edgePath for {vehicle_key!r}: "
              f"{type(exc).__name__}: {exc}")


def _clear_edge_path(vehicle_key, *, caller):
    """`REMOVE edgePath` from the vehicle row (spec 2026-12-10 D12). True when the row
    now carries no marker (removed, or there was none); False when the write failed.

    Conditional on the marker existing, so a key with no row never creates one.
    """
    try:
        ddb.Table(f"cms-{STAGE}-storage-vehicles").update_item(
            Key={"vehicleId": vehicle_key},
            UpdateExpression="REMOVE edgePath",
            ConditionExpression="attribute_exists(edgePath)",
        )
        return True
    except Exception as exc:
        if "ConditionalCheckFailed" in str(exc) or "ConditionalCheckFailed" in type(exc).__name__:
            return True
        print(f"⚠ {caller}: failed to remove edgePath from {vehicle_key!r}: "
              f"{type(exc).__name__}: {exc}")
        return False


def _agent_start(config, *, live_tier=None, started_by=None):
    """Start FWE agent only (no simulator) for a specific VIN.

    The vehicle-ecu sidecar idles at `cityLat`/`cityLng` when the request carries a usable
    pair (the live-tier dispatcher passes the first drive's), else at the location the
    vehicle row assigns (_vehicle_location_coords). With neither, the start is refused
    (409 vehicle_location_unknown; vehicle_location_unreadable, 503 retryable when transient,
    else 500) before any running agent is stopped; it never falls back to the sidecar's New
    York default.

    `started_by` is None or START_AGENT_STARTED_BY. The `/agent/start` route passes
    the marker, and fwe_host_refresh passes it on for an agent that already had it;
    every other caller passes nothing, so its agent is an orphan to the agent
    counter unless a simulations row names it. Anything else raises ValueError
    before any AWS call. A live-tier start can't carry the marker: its row is what
    accounts for it.
    """
    if started_by is not None:
        if started_by != START_AGENT_STARTED_BY:
            raise ValueError(f"started_by must be None or {START_AGENT_STARTED_BY!r}")
        if live_tier is not None:
            raise ValueError("started_by can't be combined with live_tier")
    vin = config.get("vin", "")
    vehicle_id = config.get("vehicleId", "")
    if not vin:
        return _resp(400, {"error": "vin is required"})

    # Check if there's a healthy container instance before attempting to run
    try:
        ci_resp = ecs.list_container_instances(cluster=CLUSTER, status="ACTIVE")
        if not ci_resp.get("containerInstanceArns"):
            # No instances at all — scale up the ASG
            try:
                import boto3 as _b3
                asg_client = _b3.client("autoscaling", region_name=REGION)
                # Find the ASG by cluster tag
                asgs = asg_client.describe_auto_scaling_groups()
                for g in asgs.get("AutoScalingGroups", []):
                    if any(t.get("Key") == "aws:cloudformation:stack-name" and STAGE in t.get("Value", "") for t in g.get("Tags", [])):
                        if "simulation" in g["AutoScalingGroupName"].lower():
                            asg_client.set_desired_capacity(
                                AutoScalingGroupName=g["AutoScalingGroupName"],
                                DesiredCapacity=1
                            )
                            print(f"Scaled up ASG {g['AutoScalingGroupName']} to 1")
                            break
            except Exception as scale_err:
                print(f"ASG scale-up failed: {scale_err}")
            return _resp(503, {"error": "No ECS instances available. Scaling up — try again in 3 minutes.", "retryable": True})
        
        ci_details = ecs.describe_container_instances(cluster=CLUSTER, containerInstances=ci_resp["containerInstanceArns"])
        connected = [ci for ci in ci_details.get("containerInstances", []) if ci.get("agentConnected")]
        if not connected:
            # Instances exist but agent disconnected.
            # Only reboot instances with no RUNNING/PENDING tasks; rebooting
            # one with active tasks stops all-day agents like MRDN0000000000015
            # (issue 2026-10-30-dispatcher-host-reboot-stops-all-day-agents).
            # Fail closed: if we cannot read tasks, skip the reboot.
            skipped_count = 0
            rebooted_count = 0
            ec2_client = boto3.client("ec2", region_name=REGION)
            for ci in ci_details.get("containerInstances", []):
                ec2_id = ci.get("ec2InstanceId")
                ci_arn = ci.get("containerInstanceArn", "")
                if not ec2_id:
                    continue
                try:
                    has_tasks = _has_running_tasks(ci_arn)
                except Exception as _task_err:
                    print(f"⚠ task check failed for {ec2_id}: {_task_err}; skipping reboot (fail closed)")
                    skipped_count += 1
                    continue
                if has_tasks:
                    print(f"⚠ skipping reboot of {ec2_id}: has running/pending tasks")
                    skipped_count += 1
                else:
                    try:
                        ec2_client.reboot_instances(InstanceIds=[ec2_id])
                        rebooted_count += 1
                        print(f"Rebooted stale instance {ec2_id}")
                    except Exception as reboot_err:
                        print(f"Auto-reboot failed for {ec2_id}: {reboot_err}")

            if skipped_count > 0:
                _ts_ms = int(time.time() * 1000)
                print(json.dumps({
                    "_aws": {
                        "Timestamp": _ts_ms,
                        "CloudWatchMetrics": [{
                            "Namespace": "FWE/Cluster",
                            "Dimensions": [["Stage"]],
                            "Metrics": [{"Name": "HostRebootSkipped", "Unit": "Count"}],
                        }],
                    },
                    "Stage": STAGE,
                    "HostRebootSkipped": skipped_count,
                }))

            if skipped_count > 0:
                _error_msg = (
                    "ECS agent disconnected on a host that is still running agents; "
                    "not rebooting it (that would stop them). "
                    f"Operators are alerted (cms-{STAGE}-fwe-host-reboot-skipped). "
                    "Try again later."
                )
            elif rebooted_count > 0:
                _error_msg = "ECS agent disconnected. Instance is being rebooted — try again in 2 minutes."
            else:
                _error_msg = "ECS agent disconnected. Try again later."
            return _resp(503, {"error": _error_msg, "retryable": True})
    except Exception as e:
        print(f"Container instance check failed: {e}")

    fwe_task_def = _task_family(os.environ.get("FWE_TASK_DEF", TASK_DEF))
    fwe_cap_provider = os.environ.get("FWE_CAPACITY_PROVIDER", "")

    # D3: read only row metadata; never load key material.
    # Checked BEFORE the running agent is stopped (issues/2026-10-05-agent-start-stops-
    # before-cert-check): a refused start (409, certificate store out of sync) used to
    # stop the vehicle's working agent first, taking the vehicle offline for a start
    # that never happened.
    cert_table = ddb.Table(f"cms-{STAGE}-storage-vehicle-certificates")
    _cert_result = _get_cert_launch_override(vehicle_id or vin, cert_table)
    if "statusCode" in _cert_result:
        return _cert_result
    _cert_init_override = _cert_result["cert_init_override"]

    # Registry row: fuelType (optional) and, when the request carries no usable
    # coordinates, the vehicle's location. Read BEFORE the running agent is stopped, so a
    # start refused for want of a location leaves the car online (same rule as the cert
    # check above). fuelType: issue 2026-10-06-sim-powertrain-chosen-by-hash, this was the
    # second launch path that did not forward it.
    vehicle_key = vehicle_id or vin
    _vrow, _vrow_error = {}, None
    try:
        _vrow = ddb.Table(f"cms-{STAGE}-storage-vehicles").get_item(
            Key={"vehicleId": vehicle_key}
        ).get("Item", {})
    except Exception as _ft_exc:
        _vrow_error = _ft_exc
        print(f"⚠ _agent_start: registry row lookup for "
              f"{vehicle_key!r} failed: "
              f"{type(_ft_exc).__name__}: {_ft_exc}")
    _ft = _vrow.get("fuelType", "") if isinstance(_vrow, dict) else ""
    fuel_type = _ft if isinstance(_ft, str) else ""

    idle_coords = _usable_coords(config.get("cityLat"), config.get("cityLng"))
    idle_source = "request"
    if idle_coords is None:
        if _vrow_error is not None:
            return _location_unreadable(vehicle_key, _vrow_error)
        idle_coords, _refusal = _vehicle_location_coords(vehicle_key, _vrow)
        if _refusal is not None:
            return _refusal
        idle_source = "vehicle location"
    print(f"_agent_start: {vehicle_key} idles at {idle_coords[0]}, {idle_coords[1]} "
          f"({idle_source})")

    # The revision run_task will start, read once, BEFORE the running agent is stopped:
    # its CMS_EDGE_PATH picks the vehicle-ecu command, and run_task is pinned to it.
    try:
        fwe_task_rev, edge_path = _launch_revision(fwe_task_def)
    except Exception as _rev_exc:
        return _launch_revision_refusal(fwe_task_def, vehicle_key, _rev_exc)

    existing = _check_running_tasks(vin)
    # The bus is picked BEFORE the running agent is stopped, so a refused start (every
    # bus taken, or the ECS read failed) leaves the car online. The agent being
    # replaced gives up its own bus only if no other is free
    # (issue 2026-11-11-fwe-agent-cap-not-enforced).
    can_iface, _bus_refusal = _pick_can_bus(replacing_task_arn=existing)
    if _bus_refusal is not None:
        return _bus_refusal
    if existing:
        try:
            ecs.stop_task(cluster=CLUSTER, task=existing, reason=f"Replaced by new agent start for {vin}")
        except Exception:
            pass
        else:
            # The replaced agent's marker goes with it; the new start records its own below.
            _clear_edge_path(vehicle_key, caller="_agent_start")

    iot_endpoint = iot.describe_endpoint(endpointType="iot:Data-ATS")["endpointAddress"]

    # Build BOTH container overrides via the shared helper so the
    # fwe-agent/vehicle-ecu pairing is structural — no call site can
    # accidentally omit the sidecar override (Fix Group 8 / Fix Group 9,
    # spec 2026-08-04-cms-vehicle-trip-lifecycle-split).
    # The idle car's driver on the FWE-only revision (spec D10): the caller's
    # driver_id, else the car's assigned driver. The old revision is not asked.
    agent_driver_id = None
    if edge_path == EDGE_PATH_FWE_ONLY:
        agent_driver_id = (_intent_driver_id(config)
                           or _resolve_assigned_driver(vehicle_key))
    fwe_agent_base_override, vehicle_ecu_override = _build_fwe_container_overrides(
        vehicle_key, vin, can_iface, fuel_type=fuel_type, idle_coords=idle_coords,
        edge_path=edge_path, driver_id=agent_driver_id,
    )
    # D2: cert-init sidecar delivers credentials; no plaintext credential env on fwe-agent.
    fwe_agent_override = dict(fwe_agent_base_override)
    fwe_agent_override["environment"] = (
        fwe_agent_base_override["environment"] + [
            {"name": "ENDPOINT_URL", "value": iot_endpoint},
            {"name": "TOPIC_PREFIX", "value": "cms/fleetwise/"},
        ]
    )

    try:
        _agent_start_kwargs = dict(
            cluster=CLUSTER,
            taskDefinition=fwe_task_rev,
            capacityProviderStrategy=[{
                "capacityProvider": fwe_cap_provider, "weight": 1, "base": 1,
            }] if fwe_cap_provider else [],
            overrides={"containerOverrides": [
                _cert_init_override,
                fwe_agent_override,
                vehicle_ecu_override,
            ]},
        )
        if live_tier is not None:
            _agent_start_kwargs["tags"] = _live_tier_tags(live_tier)
        if started_by is not None:
            _agent_start_kwargs["startedBy"] = started_by
        elif live_tier is not None:
            # Live-tier agents carry LIVE_TIER_STARTED_BY so the planner's
            # n_non_live_tier count excludes them (leftover live-tier agents
            # from the prior day must not eat tomorrow's cluster quota).
            _agent_start_kwargs["startedBy"] = LIVE_TIER_STARTED_BY
        resp = ecs.run_task(**_agent_start_kwargs)
    except Exception as e:
        return _resp(500, {"error": str(e)})

    task_arn = resp["tasks"][0]["taskArn"] if resp.get("tasks") else None
    if not task_arn:
        return _resp(500, {"error": f"RunTask failed: {resp.get('failures', [])}"})
    _note_bus_start(task_arn, can_iface)
    # The revision actually started: the one described above (run_task was pinned to it).
    _started_td = resp["tasks"][0].get("taskDefinitionArn") or fwe_task_rev
    _record_edge_path(vehicle_key, _started_td, edge_path=edge_path)

    if live_tier is not None:
        _now = datetime.now(timezone.utc)
        SIM_TABLE.put_item(Item={
            "simulationId": f"live-agent-{vin}-{int(_now.timestamp())}",
            "taskArn": task_arn,
            "agentTaskArn": task_arn,
            "status": "running",
            "source": "live-tier",
            "planItem": live_tier["plan_item"],
            "startTime": _now.isoformat(),
            "ttl": int(_now.timestamp()) + 172800,
        })

    return _resp(200, {"success": True, "task_arn": task_arn, "vin": vin})


def _agent_stop(config):
    """Stop FWE agent tasks and mark the affected vehicles disconnected.

    Two scopes, and the difference is an authorization boundary, not a
    convenience:

      * `config['vehicleId']` present -> stop ONLY that vehicle's agent task.
        This is the form a connected-services caller may use, gated at the
        dispatch site by the CS fleet allowlist.
      * no target -> stop EVERY agent task in the cluster. Fleet-wide, and
        therefore admin-only at the dispatch site.

    Both scopes are implemented here rather than in two functions so the
    disconnect-marking below cannot drift between them.
    See issues/2026-09-23-agent-routes-do-not-authorize-connected-services-callers/.

    200 means the desired end state holds: every targeted task was stopped, or the
    vehicle had none. An ECS failure is never reported as success: a failed lookup
    of the vehicle's task, or a `stop_task` that raises, returns 503 with
    `retryable: true` (and `stopped`/`failed` counts), and only a vehicle whose
    task actually stopped is marked disconnected. The live-tier dispatcher marks
    an agent item STOPPED, a terminal state, only on a 200, so a false 200 here
    left agents running all night after an ECS outage
    (issues/2026-11-07-orphan-live-tier-agents-hold-cap/).
    """
    target_vehicle_id = (config or {}).get("vehicleId")
    scope = "vehicle" if target_vehicle_id else "cluster"
    stopped = 0
    failed = 0
    # (task ARN, VIN or None) for every task this call will stop.
    targets = []

    if target_vehicle_id:
        target_vin = _vehicle_vin(target_vehicle_id)
        if not target_vin:
            return _resp(404, {
                "error": f"Unknown vehicle {target_vehicle_id}, or it has no VIN.",
            })
        try:
            task_arn = _check_running_tasks(target_vin, strict=True)
        except Exception as e:
            print(f"⚠️ agent stop: agent task lookup failed for {target_vehicle_id}: "
                  f"{type(e).__name__}: {e}")
            return _resp(503, {
                "success": False, "stopped": 0, "failed": 0, "scope": scope,
                "vehicleId": target_vehicle_id, "retryable": True,
                "error": "Could not read the cluster's agent tasks; nothing was stopped.",
            })
        if not task_arn:
            # Idempotent: nothing running is the desired end state, not a failure.
            return _resp(200, {
                "success": True, "stopped": 0, "scope": scope,
                "vehicleId": target_vehicle_id,
                "detail": "No FWE agent task was running for this vehicle.",
            })
        targets.append((task_arn, target_vin))
    else:
        tasks = ecs.list_tasks(cluster=CLUSTER)["taskArns"]
        vin_by_arn = {}
        if tasks:
            details = ecs.describe_tasks(cluster=CLUSTER, tasks=tasks)["tasks"]
            for t in details:
                for c in t.get("overrides", {}).get("containerOverrides", []):
                    for env in c.get("environment", []):
                        if env.get("name") == "VEHICLE_NAME":
                            # Strip timestamp suffix
                            vin_by_arn[t["taskArn"]] = env["value"].split("-")[0]
        # Every listed task is stopped, described or not, as before.
        targets = [(arn, vin_by_arn.get(arn)) for arn in tasks]

    vins = set()
    for arn, vin in targets:
        try:
            ecs.stop_task(cluster=CLUSTER, task=arn)
            stopped += 1
            if vin:
                vins.add(vin)
        except Exception as e:
            # Was `except: pass`. A bare except also swallows KeyboardInterrupt and
            # SystemExit, and silence here means an un-stopped task looks stopped.
            print(f"⚠️ stop_task failed for {arn}: {type(e).__name__}: {e}")
            failed += 1
    # Mark vehicles as disconnected and clear edgePath (spec 2026-12-10 D12). Only cars
    # whose stop_task succeeded are in `vins`: a stop that did not confirm leaves
    # edgePath, because the car may still be running on the FWE-only revision.
    for vin in vins:
        vehicle_id = _resolve_vin_to_vehicle_id(vin)
        if not vehicle_id:
            print(f"⚠️ stop: no vehicle row found for vin={vin}; "
                  "connectionStatus not updated")
            continue
        try:
            ddb.Table(f"cms-{STAGE}-storage-vehicles").update_item(
                Key={"vehicleId": vehicle_id},
                UpdateExpression="SET connectionStatus = :cs REMOVE edgePath",
                ExpressionAttributeValues={":cs": "disconnected"}
            )
        except Exception as e:
            print(f"⚠️ stop: failed to mark vin={vin} disconnected: "
                  f"{type(e).__name__}: {e}")
    if failed:
        result = {"success": False, "stopped": stopped, "failed": failed, "scope": scope,
                  "retryable": True,
                  "error": f"{failed} of {len(targets)} agent task(s) could not be stopped."}
        if target_vehicle_id:
            result["vehicleId"] = target_vehicle_id
        return _resp(503, result)
    result = {"success": True, "stopped": stopped, "scope": scope}
    if target_vehicle_id:
        result["vehicleId"] = target_vehicle_id
    return _resp(200, result)



def _agent_logs(vin):
    """Get recent FWE agent logs from CloudWatch for the specified VIN's task only."""
    try:
        # Find the running task for this VIN
        task_arn = _check_running_tasks(vin)
        if task_arn:
            task_id = task_arn.split("/")[-1]
            try:
                resp = logs_client.get_log_events(
                    logGroupName=f"/ecs/cms-{STAGE}/fwe-agent",
                    logStreamName=f"fwe/fwe-agent/{task_id}",
                    limit=100, startFromHead=False,
                )
                lines = [e["message"] for e in resp.get("events", [])]
                return _resp(200, {"logs": lines if lines else ["Agent starting, waiting for logs..."], "vin": vin})
            except logs_client.exceptions.ResourceNotFoundException:
                return _resp(200, {"logs": ["Agent starting, waiting for logs..."], "vin": vin})
        # No running task for this VIN
        return _resp(200, {"logs": [f"No FWE agent running for {vin}"], "vin": vin})
    except Exception as e:
        return _resp(200, {"logs": [f"No logs available: {e}"], "vin": vin})

def _agent_status(restrict_to_fleets=None):
    """Get running FWE agent tasks with VIN info.

    `restrict_to_fleets` (a set of fleetIds) limits the returned agents to
    vehicles enrolled in one of those fleets. Passed for a connected-services
    caller, which is what makes admitting them to this route safe: the
    unrestricted response enumerates every running agent's VIN across every
    fleet, and a CS caller is scoped to its allowed fleets everywhere else in
    this API. Admitting them without scoping would have traded a 403 for a
    cross-fleet information leak.
    See issues/2026-09-23-agent-routes-do-not-authorize-connected-services-callers/.

    ``None`` means unrestricted (admin/operator/viewer). An EMPTY set means
    "no fleet allowed" and returns no agents — tested with ``is not None``,
    never truthiness, because an empty set is falsy and a truthiness test would
    turn a blank CS allowlist into the unrestricted view.
    """
    # Check cluster health first
    cluster_healthy = True
    try:
        ci_resp = ecs.list_container_instances(cluster=CLUSTER, status="ACTIVE")
        if ci_resp.get("containerInstanceArns"):
            ci_details = ecs.describe_container_instances(cluster=CLUSTER, containerInstances=ci_resp["containerInstanceArns"])
            connected = [ci for ci in ci_details.get("containerInstances", []) if ci.get("agentConnected")]
            cluster_healthy = len(connected) > 0
        else:
            cluster_healthy = False
    except Exception:
        pass

    tasks = ecs.list_tasks(cluster=CLUSTER)["taskArns"]
    agents = []
    if tasks:
        details = ecs.describe_tasks(cluster=CLUSTER, tasks=tasks)["tasks"]
        for t in details:
            containers = {c["name"]: c for c in t["containers"]}
            fwe = containers.get("fwe-agent", {})
            vin = ""
            for co in t.get("overrides", {}).get("containerOverrides", []):
                for env in co.get("environment", []):
                    if env.get("name") == "VEHICLE_NAME":
                        vin = env["value"]
            agents.append({
                "taskArn": t["taskArn"],
                "status": t["lastStatus"],
                "health": fwe.get("healthStatus", "UNKNOWN"),
                "container": fwe.get("runtimeId", ""),
                "vin": vin,
                "vehicleName": vin,
            })
    if restrict_to_fleets is not None:
        # Fail CLOSED: an agent whose VIN cannot be resolved to a vehicle, or
        # whose vehicle cannot be resolved to a fleet, is withheld rather than
        # shown. An unresolvable row is exactly the case where we do not know
        # whether the caller is entitled to see it.
        scoped = []
        for a in agents:
            vehicle_id = _resolve_vin_to_vehicle_id(a.get("vin"))
            if not vehicle_id:
                continue
            try:
                if resolve_vins_to_fleets([vehicle_id]).get(vehicle_id) in restrict_to_fleets:
                    scoped.append(a)
            except Exception as e:
                print(f"⚠️ _agent_status: fleet resolution failed for "
                      f"{vehicle_id}: {type(e).__name__}: {e}")
        agents = scoped
    return _resp(200, {"agents": agents, "clusterHealthy": cluster_healthy})

def _get_fleet_vehicle_ids(enrollment_table, fleet_id: str) -> list:
    """Return all vehicleIds enrolled in fleet_id via the fleet-enrollment table.

    Queries on the primary key PK = FLEET#{fleet_id} (one row per enrolled
    vehicle, SK = VEHICLE#{vehicleId}).  Paginates to completion.  Returns an
    empty list on any DynamoDB failure so a single bad fleet does not block the
    entire /campaigns response.
    """
    vehicle_ids = []
    try:
        kwargs = {
            "KeyConditionExpression": "PK = :pk",
            "ExpressionAttributeValues": {":pk": f"FLEET#{fleet_id}"},
            "ProjectionExpression": "vehicleId",
        }
        while True:
            resp = enrollment_table.query(**kwargs)
            for item in resp.get("Items", []):
                vid = item.get("vehicleId")
                if vid:
                    vehicle_ids.append(vid)
            last_key = resp.get("LastEvaluatedKey")
            if not last_key:
                break
            kwargs["ExclusiveStartKey"] = last_key
    except Exception as exc:
        print(f"⚠ _get_fleet_vehicle_ids({fleet_id!r}): {type(exc).__name__}: {exc}")
    return vehicle_ids


def _campaigns():
    """Return vehicles with active FWE campaigns (RUNNING + signalsToCollect).

    Handles three targetArn forms:
      ``vehicle:{vin}``   — per-vehicle campaign; VIN added directly.
      ``fleet:{fleetId}`` — fleet-scoped campaign; expanded to each enrolled
                            VIN via the fleet-enrollment table so the consumer
                            (VehicleSelectionModal) sees normal VIN keys.
      ``all``             — broadcast campaign; stored under ``_broadcast``
                            sentinel so non-broadcast VINs remain enumerable.

    Paginates the campaigns scan to completion (same defect class as the
    pre-brief DDB scan fixed in e5084ec).
    """
    try:
        camp_table = ddb.Table(f"cms-{STAGE}-campaigns")
        enrollment_table = ddb.Table(
            os.environ.get("FLEET_ENROLLMENT_TABLE_NAME", f"cms-{STAGE}-storage-fleet-enrollment")
        )
        scan_kwargs: dict = {
            "FilterExpression": "#s = :r",
            "ExpressionAttributeNames": {"#s": "status"},
            "ExpressionAttributeValues": {":r": "RUNNING"},
            "ProjectionExpression": "campaignId, targetArn, signalsToCollect",
        }
        raw_items: list = []
        while True:
            resp = camp_table.scan(**scan_kwargs)
            raw_items.extend(resp.get("Items", []))
            last_key = resp.get("LastEvaluatedKey")
            if not last_key:
                break
            scan_kwargs["ExclusiveStartKey"] = last_key

        result: dict = {}
        for c in raw_items:
            target = c.get("targetArn", "")
            has_signals = bool(c.get("signalsToCollect"))
            campaign_entry = {"campaignId": c.get("campaignId"), "hasSignals": has_signals}
            if target.startswith("vehicle:"):
                vin = target.split(":", 1)[1]
                result[vin] = {**campaign_entry, "target": "vehicle"}
            elif target.startswith("fleet:"):
                fleet_id = target.split(":", 1)[1]
                vehicle_ids = _get_fleet_vehicle_ids(enrollment_table, fleet_id)
                for vehicle_id in vehicle_ids:
                    vin = _resolve_vehicle_id_to_vin(vehicle_id)
                    if vin:
                        # Carry fleet_id so the non-admin filter can scope by it
                        # directly without a second fleet-membership lookup.
                        result[vin] = {**campaign_entry, "target": "fleet", "fleet_id": fleet_id}
            elif target == "all":
                result["_broadcast"] = {**campaign_entry, "target": "broadcast"}
        return _resp(200, {"campaigns": result})
    except Exception as e:
        return _resp(500, {"error": str(e)})

def _derives_applies_within_seconds(campaign: dict | None) -> int:
    """Derive appliesWithinSeconds from the vehicle's standing UDS campaign.

    The end-to-end latency for a fault to appear after _set_faults writes
    faultState has these measured components:
      _PRESENCE_IDLE_TICK_S   — presence check idle tick (~9 s, 10 s ceiling)
      poll cycle              — time until FWE next polls the faulted ECU: the
                                fetch interval (signalsToFetch[0].executionFrequencyMs)
                                plus one ISO-TP timeout per other polled ECU
                                (len(signalsToFetch) - 1, each silent ECU costs
                                _UDS_ISOTP_TIMEOUT_S); ~110 s for the 9-ECU template
      collect_interval        — FWE batching window
                                (collectionScheme.periodMs / 1000)
      _PIPELINE_ALLOWANCE_S   — MSK + Flink processing overhead (~10 s)

    If the campaign row is absent or either cadence field is missing /
    unparseable, returns _APPLIES_WITHIN_FALLBACK_S (the same sum for the
    standing 9-ECU, 30 s / 30 s template).

    The fallback applies ONLY when the derivation cannot run.  It is NOT a
    floor: an earlier revision returned ``max(derived, fallback)``, which made
    the whole derivation dead code because the 60 s fallback always exceeded
    the 40 s derived value — reinstating the hardcoded number this helper
    exists to remove, and pinning it with a test that asserted the dead
    behaviour.  Clamped only at the low end against an absurd reading, so a
    campaign claiming a 0.5 s cadence cannot promise the operator 21 s.
    """
    try:
        signals = campaign.get("signalsToFetch") or []
        fetch_ms = int(signals[0]["executionFrequencyMs"]) if signals else None
        period_ms = int(
            (campaign.get("collectionScheme") or {}).get("periodMs", 0) or 0
        )
        if not fetch_ms or not period_ms:
            return _APPLIES_WITHIN_FALLBACK_S
        poll_cycle_s = fetch_ms // 1000 + (len(signals) - 1) * _UDS_ISOTP_TIMEOUT_S
        derived = (
            _PRESENCE_IDLE_TICK_S
            + poll_cycle_s
            + period_ms // 1000
            + _PIPELINE_ALLOWANCE_S
        )
        # Floor only against an implausibly fast campaign, not against the
        # fallback — see the docstring.
        return max(derived, _APPLIES_WITHIN_MINIMUM_S)
    except Exception:
        return _APPLIES_WITHIN_FALLBACK_S


def _parse_heartbeat_ms(value) -> int | None:
    """Epoch ms from an epoch-ms number/string or an ISO-8601 string; None if unparseable.

    Same accepted shapes as main_api ``connection_status.parse_timestamp_ms``.
    """
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float, _Decimal)):
        try:
            return int(value)
        except (OverflowError, ValueError):  # inf / nan
            return None
    if not isinstance(value, str) or not value.strip():
        return None
    raw = value.strip()
    try:
        return int(float(raw))
    except OverflowError:  # "inf", "1e400": unparseable, never fresh
        return None
    except ValueError:
        pass
    try:
        dt = datetime.fromisoformat(raw[:-1] + "+00:00" if raw.endswith("Z") else raw)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return int(dt.timestamp() * 1000)


def _fault_agent_online(veh_item: dict, now_ms: int | None = None) -> bool:
    """True if the vehicle's sidecar idle loop has heartbeated within the window.

    Only an agent task whose vehicle-ecu sidecar is in its idle loop puts a stored
    fault on the bus: ``reconcile_fault_state`` runs on the idle tick, and so does
    ``PresenceLoop.heartbeat()``, which refreshes ``lastSeenAt`` every 60 s. During a
    trip or a charge stop (``run_trips``, ``_run_charge_stop``) neither runs, so a car
    whose agent IS running reads as not idle here, and that is correct for this route:
    a fault set mid-trip reaches the bus only after the trip. So False means "the agent
    is stopped, or the car is on a trip".

    Same window and timestamp rule as main_api ``connection_status`` (freshest of the
    known fields wins), but different inputs: main_api also merges the Redis meta
    hash, whose ``lastConnectedAt`` Flink refreshes on every FWE check-in, mid-trip
    included. So mid-drive the vehicle page can say connected while this says not idle.

    Fails closed: not connected, no parseable stamp, or a stamp older than
    _FAULTS_AGENT_STALENESS_S all give False. If a heartbeat during trips is ever
    added, this route would promise seconds mid-trip; reconcile faultState mid-trip
    first.
    """
    if str(veh_item.get("connectionStatus") or "").strip().lower() != "connected":
        return False
    stamps = [_parse_heartbeat_ms(veh_item.get(f)) for f in _FAULTS_HEARTBEAT_FIELDS]
    stamps = [s for s in stamps if s is not None]
    if not stamps:
        return False
    if now_ms is None:
        now_ms = int(time.time() * 1000)
    return (now_ms - max(stamps)) <= _FAULTS_AGENT_STALENESS_S * 1000


def _set_faults(vehicle_id: str, body: dict, user: str):
    """PUT /api/simulation/vehicle/{vehicleId}/faults

    Full-replacement write of faultState on the vehicle's DDB item.
    An empty maintenance_scenarios list clears all faults (REMOVE).

    Validation (fail-fast; converts _build_uds_dtc_map's silent-skip paths
    into explicit 400s):
      - Vehicle must exist and be FWE-class (vehicle-telemetry data source).
      - Standing uds-dtc-polling-<vin> campaign must be RUNNING → 409 otherwise.
      - Every event_id must exist in the catalog → 400.
      - Every catalog entry must carry a dtc_code → 400.
      - Every dtc_code must be resolvable to an ECU (valid P/C/B/U prefix) → 400.
      - Every dtc_code must be accepted by uds_dtc_responder.encode_dtc() → 400.
      - Must NOT call _ensure_uds_campaign (spec § Campaign side).

    Not a refusal: if the vehicle's sidecar hasn't heartbeated recently (its agent is
    stopped or the car is on a trip; _fault_agent_online), faultState is still written
    and the reply is 200 with ``pending: "no-recent-heartbeat"``,
    ``appliesWithinSeconds: null`` and a ``pendingMessage``.
    """
    vehicles_table = ddb.Table(f"cms-{STAGE}-storage-vehicles")

    # --- vehicle class gate ---
    try:
        veh_resp = vehicles_table.get_item(Key={"vehicleId": vehicle_id})
    except Exception as e:
        return _resp(500, {"error": f"Vehicle lookup failed: {e}"})

    veh_item = veh_resp.get("Item")
    if not veh_item:
        return _resp(404, {"error": f"Vehicle {vehicle_id!r} not found"})

    # Determine vehicle class via the data-source field convention.
    # "cloud-telemetry" is MQTT-Direct; "vehicle-telemetry" is FWE.
    # Both the new canonical name and legacy alias are checked.
    #
    # A vehicle item lacking BOTH keys defaults to "vehicle-telemetry"
    # (FWE-class). This matches the doctrine in
    # services/connectors/oem1/_lib/data_source.py::is_cloud_telemetry_fleet,
    # whose docstring states: "Missing data_source defaults to
    # vehicle-telemetry". Staging seed data does not populate this
    # attribute on FWE vehicles (e.g. MRDN0000000000014), so this default is
    # required for the shipping code path to work — see Fix Group 2 of
    # 2026-08-05-cms-parked-vehicle-dtc-injection/tasks.md.
    data_source = (
        veh_item.get("dataSource")
        or veh_item.get("data_source")
        or "vehicle-telemetry"
    )
    _FWE_SOURCES = {"vehicle-telemetry", "onboard-fwe"}
    if data_source not in _FWE_SOURCES:
        return _resp(400, {
            "error": (
                f"Vehicle {vehicle_id!r} uses data source {data_source!r} "
                f"and does not support UDS DTC injection. "
                f"UDS/CAN is only available for FWE vehicles."
            )
        })

    maintenance_scenarios = body.get("maintenance_scenarios", [])

    # ── Input validation (Fix Group 1, Task 2 — Suggestion 1) ────────────
    # Type-validate and cap maintenance_scenarios before any DDB calls to
    # prevent malformed shapes from reaching the catalog loop and to bound
    # the per-invocation DDB call count.
    # Cap is 100: above 9 ECUs × 10 codes (= 90 max injectable) and well
    # below anything a legitimate caller would send.
    if not isinstance(maintenance_scenarios, list):
        return _resp(400, {"error": "maintenance_scenarios must be a list"})
    if len(maintenance_scenarios) > 100:
        return _resp(400, {"error": "maintenance_scenarios exceeds cap of 100"})
    if any(not isinstance(x, str) for x in maintenance_scenarios):
        return _resp(400, {"error": "maintenance_scenarios must contain strings"})
    # ── End input validation ──────────────────────────────────────────────

    # --- REMOVE path: empty list clears faultState ---
    if not maintenance_scenarios:
        try:
            vehicles_table.update_item(
                Key={"vehicleId": vehicle_id},
                UpdateExpression="REMOVE faultState",
            )
        except Exception as e:
            return _resp(500, {"error": f"Failed to clear faultState: {e}"})
        return _resp(200, {"success": True, "cleared": True})

    # --- validate: standing campaign precondition ---
    vin = veh_item.get("vin", vehicle_id)
    camp_table = ddb.Table(f"cms-{STAGE}-campaigns")
    has_running = False
    standing_campaign = None
    try:
        cr = camp_table.query(
            IndexName="targetArn-index",
            KeyConditionExpression="targetArn = :t",
            FilterExpression="#s = :r",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":t": f"vehicle:{vin}",
                ":r": "RUNNING",
            },
        )
        for c in cr.get("Items", []):
            cid = c.get("campaignId", "") or c.get("campaignName", "")
            if "uds-dtc-polling" in cid:
                has_running = True
                standing_campaign = c
                break
    except Exception as e:
        print(f"_set_faults: campaign query failed for {vin}: {e}")

    if not has_running:
        return _resp(409, {
            "error": (
                f"No standing 'uds-dtc-polling-{vin}' campaign is RUNNING for "
                f"vehicle {vehicle_id!r}. Assign the 'uds-dtc-polling' template "
                f"from the Campaigns tab, then retry."
            )
        })

    # --- validate and resolve each event_id → ECU ---
    event_table = ddb.Table(f"cms-{STAGE}-event-catalog")
    dtcs_by_ecu: dict = {}   # ECU# → [dtc_code, ...]
    all_event_ids = []

    for event_id in maintenance_scenarios:
        # Look up catalog entry
        try:
            item = event_table.get_item(Key={"event_id": event_id}).get("Item")
        except Exception as e:
            return _resp(500, {"error": f"Event catalog lookup failed for {event_id!r}: {e}"})

        if not item:
            return _resp(400, {"error": f"Unknown event_id {event_id!r}"})

        dtc = item.get("dtc_code")
        if not dtc:
            return _resp(400, {
                "error": (
                    f"Event {event_id!r} has no dtc_code in the catalog "
                    f"and cannot be injected via UDS."
                )
            })

        # Resolve ECU via prefix derivation (raises on unknown prefix)
        try:
            ecu_num = _resolve_ecu_from_code(dtc)
        except (ValueError, KeyError):
            return _resp(400, {
                "error": (
                    f"DTC code {dtc!r} (from event {event_id!r}) cannot be resolved "
                    f"to an ECU — the prefix is not one of P, C, B, U."
                )
            })

        # Gate on encodability — must call encode_dtc, not restate its rule
        if not _is_dtc_encodable(dtc):
            return _resp(400, {
                "error": (
                    f"DTC code {dtc!r} (from event {event_id!r}) is a synthetic code "
                    f"and is not UDS-encodable."
                )
            })

        dtcs_by_ecu.setdefault(ecu_num, []).append(dtc)
        all_event_ids.append(event_id)

    # --- build ecus map (long-form, matching uds_dtc_responder._parse_map) ---
    ecus: dict = {}
    for ecu_num, codes in sorted(dtcs_by_ecu.items()):
        ecu_cfg = _ECU_BY_NUMBER[ecu_num]
        ecus[str(ecu_num)] = {
            "req": ecu_cfg["req"],
            "resp": ecu_cfg["resp"],
            "dtcs": codes,
        }

    now_ts = datetime.now(timezone.utc).isoformat()
    request_id = str(uuid.uuid4())[:8]
    fault_state = {
        "ecus": ecus,
        "eventIds": all_event_ids,
        "setAt": now_ts,
        "setBy": user,
        "requestId": request_id,
    }

    try:
        vehicles_table.update_item(
            Key={"vehicleId": vehicle_id},
            UpdateExpression="SET faultState = :fs",
            ExpressionAttributeValues={":fs": fault_state},
        )
    except Exception as e:
        return _resp(500, {"error": f"Failed to write faultState: {e}"})

    applies_s = _derives_applies_within_seconds(standing_campaign)
    clear_guidance = (
        f"To clear: (1) Remove codes from faultState via PUT /faults with "
        f"maintenance_scenarios=[], then wait ~{applies_s} s for the ECU to stop "
        f"reporting. (2) Then mark cleared in the UI (Mark Cleared button). "
        f"Do NOT clear the UI row while the fault is still injected — "
        f"it will resurrect on the next FWE poll."
    )
    # faultState is saved either way: the vehicle-ecu sidecar reads it on its next idle
    # tick (after a trip ends, or in the next agent task). Until then nothing reports
    # the fault, so promising seconds would be false (CMS issue
    # issues/2026-10-30-uds-dtc-path/: four demo seeds waited on a car with no agent).
    if not _fault_agent_online(veh_item):
        return _resp(200, {
            "success": True,
            "ecus": ecus,
            "appliesWithinSeconds": None,
            "pending": "no-recent-heartbeat",
            "pendingMessage": (
                "Saved. No heartbeat from this vehicle's sidecar in the last 3 min (its "
                "FleetWise agent is stopped, or the car is on a trip). The fault goes on "
                "the bus at the sidecar's next idle tick, after the trip ends or an agent "
                f"starts, and then reports within ~{applies_s} s."
            ),
            "clearGuidance": clear_guidance,
        })
    return _resp(200, {
        "success": True,
        "ecus": ecus,
        "appliesWithinSeconds": applies_s,
        "clearGuidance": clear_guidance,
    })


_SCRIPT_PRINCIPAL_SUFFIX = "@script.cms.internal"


def _fault_setter_role(set_by) -> Optional[str]:
    """Who set a fault, as a role: ``"script"`` or ``"operator"``. Never the identity.

    ``faultState.setBy`` holds the caller's email claim: a person's email for a
    console user, or ``<IAM user>+<script>@script.cms.internal`` for a script
    (``deployment/scripts/script_principal.py``). Scripts that write the row
    directly use a bare name (``pattern-sample-online``). The stored value stays
    as the audit record; responses carry only this role.
    """
    if not isinstance(set_by, str) or not set_by.strip():
        return None
    value = set_by.strip().lower()
    if value == "operator":
        # The simulation API's own fallback when a caller has no email claim.
        return "operator"
    if value.endswith(_SCRIPT_PRINCIPAL_SUFFIX) or "@" not in value:
        return "script"
    return "operator"


def _public_fault_state(fault_state):
    """faultState for a response: ``setBy`` dropped, ``setByRole`` added.

    Issue 2026-11-12-fleet-console-raw-labels: the fleet console's DTC section
    printed ``setBy``, an operator's IAM user name or email.
    """
    if not isinstance(fault_state, dict):
        return fault_state
    public = {k: v for k, v in fault_state.items() if k != "setBy"}
    role = _fault_setter_role(fault_state.get("setBy"))
    if role is not None:
        public["setByRole"] = role
    return public


def _get_faults(vehicle_id: str):
    """GET /api/simulation/vehicle/{vehicleId}/faults

    Returns the current faultState and the injectable set. ``faultState.setBy``
    (an identity) is replaced by ``setByRole`` (_public_fault_state).

    injectable: [{eventId, dtcCode, ecu, description}] — catalog codes that:
      1. carry a dtc_code
      2. resolve to an ECU via _resolve_ecu_from_code()
      3. are accepted by _is_dtc_encodable()

    This is the intersection that PUT /faults will accept.  Returned
    server-side so the UI shows exactly what can be injected without
    a separate derive step.
    """
    vehicles_table = ddb.Table(f"cms-{STAGE}-storage-vehicles")
    try:
        veh_resp = vehicles_table.get_item(Key={"vehicleId": vehicle_id})
    except Exception as e:
        return _resp(500, {"error": f"Vehicle lookup failed: {e}"})

    veh_item = veh_resp.get("Item")
    if not veh_item:
        return _resp(404, {"error": f"Vehicle {vehicle_id!r} not found"})

    fault_state = veh_item.get("faultState")
    vin = veh_item.get("vin", vehicle_id)

    # Check standing campaign status
    camp_table = ddb.Table(f"cms-{STAGE}-campaigns")
    campaign_running = False
    try:
        cr = camp_table.query(
            IndexName="targetArn-index",
            KeyConditionExpression="targetArn = :t",
            FilterExpression="#s = :r",
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={
                ":t": f"vehicle:{vin}",
                ":r": "RUNNING",
            },
        )
        for c in cr.get("Items", []):
            cid = c.get("campaignId", "") or c.get("campaignName", "")
            if "uds-dtc-polling" in cid:
                campaign_running = True
                break
    except Exception as e:
        print(f"_get_faults: campaign query failed for {vin}: {e}")

    # Build injectable set: scan event catalog, filter by resolvability + encodability
    event_table = ddb.Table(f"cms-{STAGE}-event-catalog")
    injectable = []
    try:
        scan_resp = event_table.scan()
        for entry in scan_resp.get("Items", []):
            dtc = entry.get("dtc_code")
            if not dtc:
                continue  # no DTC — not injectable via UDS
            try:
                ecu_num = _resolve_ecu_from_code(dtc)
            except (ValueError, KeyError):
                continue  # unknown prefix
            if not _is_dtc_encodable(dtc):
                continue  # synthetic/malformed code
            injectable.append({
                "eventId": entry.get("event_id", ""),
                "dtcCode": dtc,
                "ecu": ecu_num,
                "description": entry.get("description", ""),
            })
    except Exception as e:
        print(f"_get_faults: event catalog scan failed: {e}")

    return _resp(200, {
        "faultState": _public_fault_state(fault_state),
        "campaignRunning": campaign_running,
        "injectable": injectable,
    })


def _discover_iot():
    try:
        endpoint = iot.describe_endpoint(endpointType="iot:Data-ATS")["endpointAddress"]
        sts = boto3.client("sts")
        account = sts.get_caller_identity()["Account"]
        return _resp(200, {"success": True, "endpoint": endpoint, "region": REGION, "account": account})
    except Exception as e:
        return _resp(500, {"success": False, "error": str(e)})
