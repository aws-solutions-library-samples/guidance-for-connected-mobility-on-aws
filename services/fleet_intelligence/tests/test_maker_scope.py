"""
Red tests for maker-scope authorization and response-allowlist enforcement on
the /api/v1/fleet-intelligence/population/* routes.

Task 1.6 item 3 of spec 2026-10-05-fi-fleet-health-stage-d (AVX spec repo).
Contract: modules/connected_services_ui/docs/population-api.md (§ Authentication,
  § Maker field allowlist, § 8 Summary: forbidden keys).
Auth groups: services/fleet_intelligence/_auth.py.

Written red (xfail strict) in task 1.6; turned green in task 8.1. Group 8's
architect changed the fixtures where they contradicted the contract or a real
source shape (group8-notes G8-D8): read tests seed each route's real source, the
investigation read is the AVX investigations table plus the population Finding
(not an AVX HTTP call), thread items and AVX rows use their real snake_case
attribute names, and investigation ids are AVX's UUID shape.

Imports of new modules are deferred into test bodies (or into the shared
`_invoke` helper) so pytest collection always succeeds even when a new sub-
module imported by `index.py` does not yet exist.

Standing constraints (tasks.md "Standing constraints for every task"):
  - CMS tests stub clients; never fall through to real credentials.
  - Meridian names and MRD VINs only in fixture data.
  - No production code in this file.
"""
from __future__ import annotations

import io
import json
import os
import re
from unittest.mock import MagicMock, patch

import pytest

# CS portal ID token (prompt 302); equals conftest.CS_TOKEN, whose fixture sets env CS_PORTAL_CLIENT_ID.
_CS_TOKEN = {"aud": "cs-portal-test-client", "token_use": "id"}

# ---------------------------------------------------------------------------
# Forbidden-key registry (population-api.md § 8)
#
# Every maker response must contain none of these as a JSON key name and
# none of them embedded inside a string value (spec D1: "These keys must not
# appear in any response object or nested string value").
# ---------------------------------------------------------------------------
_FORBIDDEN_KEYS: frozenset[str] = frozenset({
    "fleet_id", "fleetId", "fleetName",
    "driver_id", "driverId", "driverName",
    "owner_id", "ownerId", "ownerName",
    "customer_id", "customerId",
    "lat", "lng", "latitude", "longitude",
    "trip_id", "tripId",
    "dealer_id", "dealerId",
    "rooftop_id", "rooftopId",
    "cost_usd", "totalCost", "dailyCost",
    "decidedBySub",
    "requested_by", "requestedBy",
})

# ---------------------------------------------------------------------------
# S3 cache seam for population routes (C9 fix)
#
# Patterns and signals are read through Athena and cached hourly to S3 by the
# FI Lambda's scheduled refresh task.  The FI Lambda's existing S3 reads go
# through `lifecycle_cache._client` (see adp_rollup._s3_client, which
# delegates to lifecycle_cache._client when no client is supplied).  Tests
# that patch only `index._table` (DynamoDB) never reach the S3 seam; a route
# that reads from S3 sees empty data regardless of the DynamoDB seed, so a
# leaky S3 projection cannot be caught.
#
# The fix: `_invoke` also patches `lifecycle_cache._client` with a _FakeS3
# and sets ATHENA_OUTPUT_LOC so cache-location helpers return a real key.
# Tests pass the forbidden rows as S3 artifacts (not as DynamoDB Items).
# ---------------------------------------------------------------------------

# S3 bucket and prefix matching tests/test_adp_rollup.py's _OUTPUT_LOC.
_TEST_OUTPUT_LOC = "s3://cms-staging-athena-results-111111111111-us-east-1/fleet-intelligence/"
_TEST_BUCKET     = "cms-staging-athena-results-111111111111-us-east-1"
_TEST_PREFIX     = "fleet-intelligence/"

# Cache key constants for each population route.  The Group 3 implementation
# must use the same keys; these constants make the contract explicit in the
# test so a rename breaks exactly the seeded allowlist tests.
_PATTERNS_CACHE_KEY      = "_cache/fault-patterns-v1.json"
_SIGNALS_CACHE_KEY       = "_cache/quality-signals-v1.json"
_HEALTH_ROLLUP_CACHE_KEY = "_cache/health-rollup-v1.json"
_THREAD_LIST_CACHE_KEY   = "_cache/digital-thread-list-v1.json"
_CAMPAIGNS_CACHE_KEY     = "_cache/software-campaigns-v1.json"


class _FakeS3:
    """Minimal fake S3 client.  Accepts a dict mapping (bucket, key) → body."""

    def __init__(self, objects: dict | None = None):
        self._objs: dict[tuple[str, str], bytes] = {}
        for (bucket, key), body in (objects or {}).items():
            self._objs[(bucket, key)] = (
                body if isinstance(body, bytes) else json.dumps(body).encode()
            )

    def get_object(self, Bucket: str, Key: str) -> dict:  # noqa: N803
        if (Bucket, Key) not in self._objs:
            raise KeyError("NoSuchKey")
        return {"Body": io.BytesIO(self._objs[(Bucket, Key)])}

    def put_object(self, Bucket: str, Key: str, Body: bytes, **_kw) -> dict:  # noqa: N803
        self._objs[(Bucket, Key)] = Body
        return {}


def _full_key(cache_key: str) -> tuple[str, str]:
    """Return ``(bucket, full_s3_key)`` for a population cache key."""
    return _TEST_BUCKET, _TEST_PREFIX + cache_key


def _now_iso() -> str:
    """A non-stale timestamp for test S3 artifacts, relative to now.

    Using ``datetime.now()`` instead of a hardcoded constant ensures that the
    seeded artifact's ``computedAt`` is always within the 26-hour freshness
    window when ``adp_rollup.utcnow`` is also patched to return ``datetime.now()``
    in ``_invoke``.  A hardcoded 2026-10-05 timestamp would be stale from
    2026-10-06T08:00Z onward, causing every seeded artifact to be rejected by
    the freshness check and the route to return the unavailable body — which
    passes both scans even on a leaky route (C9).
    """
    import datetime
    return datetime.datetime.now(tz=datetime.timezone.utc).isoformat()


def _make_s3_artifact(cache_key: str, rows: list[dict]) -> dict[tuple[str, str], bytes]:
    """Return a ``{(bucket, key): bytes}`` dict seeding *cache_key* with *rows*."""
    payload = json.dumps({"computedAt": _now_iso(), "data": rows}).encode()
    return {_full_key(cache_key): payload}

# ---------------------------------------------------------------------------
# Population route catalogue (spec D1, D5, D10, D12, D13)
# ---------------------------------------------------------------------------

# Routes that every maker read role may call.
_POPULATION_READ_ROUTES: list[tuple[str, str]] = [
    ("GET",  "/api/v1/fleet-intelligence/population/patterns"),
    ("GET",  "/api/v1/fleet-intelligence/population/patterns/{patternId}"),
    ("GET",  "/api/v1/fleet-intelligence/population/signals"),
    ("GET",  "/api/v1/fleet-intelligence/population/health-rollup"),
    ("GET",  "/api/v1/fleet-intelligence/population/investigations/{investigationId}"),
    ("GET",  "/api/v1/fleet-intelligence/population/threads"),
    ("GET",  "/api/v1/fleet-intelligence/population/threads/{threadId}"),
    ("GET",  "/api/v1/fleet-intelligence/population/campaigns/software"),
]

# Routes that require `product-engineer` write permission.
_POPULATION_WRITE_ROUTES: list[tuple[str, str]] = [
    ("POST", "/api/v1/fleet-intelligence/population/patterns/{patternId}/investigations"),
]

_ALL_POPULATION_ROUTES = _POPULATION_READ_ROUTES + _POPULATION_WRITE_ROUTES

# Existing fleet routes used in the other-direction removal tests.
_FLEET_READ_ROUTES: list[tuple[str, str]] = [
    ("GET", "/api/v1/fleet-intelligence/cpm"),
    ("GET", "/api/v1/fleet-intelligence/pm/compliance"),
    ("GET", "/api/v1/fleet-intelligence/lifecycle"),
]

# ---------------------------------------------------------------------------
# Claims fixtures (CSV `custom:fleetIds` shape per tasks.md constraint)
# ---------------------------------------------------------------------------

_CS_CLAIMS = {"cognito:groups": "connected-services"}
_PE_CLAIMS = {"cognito:groups": "product-engineer"}
_ADMIN_CLAIMS = {"cognito:groups": "platform-admin"}
_ADMIN_PE_CLAIMS = {"cognito:groups": "platform-admin,product-engineer"}

# Fleet groups — all carry `custom:fleetIds` in the live CSV encoding.
_FLEET_OPERATOR_CLAIMS = {
    "cognito:groups": "fleet-operator",
    "custom:fleetIds": "flt-meridian-range-001,FLEET-DEMO-PUBLIC",
}
_FLEET_VIEWER_CLAIMS = {"cognito:groups": "fleet-viewer"}
_FLEET_GUEST_CLAIMS = {
    "cognito:groups": "fleet-guest",
    "custom:fleetIds": "flt-meridian-range-001",
}
_DISPATCHER_CLAIMS = {
    "cognito:groups": "dispatcher",
    "custom:fleetIds": "flt-meridian-range-001",
}

_FLEET_GROUP_CASES: list[tuple[str, dict]] = [
    ("fleet-operator", _FLEET_OPERATOR_CLAIMS),
    ("fleet-viewer",   _FLEET_VIEWER_CLAIMS),
    ("fleet-guest",    _FLEET_GUEST_CLAIMS),
    ("dispatcher",     _DISPATCHER_CLAIMS),
]

# ---------------------------------------------------------------------------
# Event builder
# ---------------------------------------------------------------------------

def _event(
    method: str,
    resource: str,
    *,
    claims: dict,
    qs: dict | None = None,
    body: dict | None = None,
    path_params: dict | None = None,
) -> dict:
    """Build an API Gateway proxy event with Cognito authorizer claims."""
    ev: dict = {
        "httpMethod": method,
        "resource": resource,
        "pathParameters": path_params or {},
        "queryStringParameters": qs or {},
        "requestContext": {"authorizer": {"claims": {**({} if ("aud" in claims or "token_use" in claims) else _CS_TOKEN), **claims}}},
    }
    if body is not None:
        ev["body"] = json.dumps(body)
    return ev


_TEST_INVESTIGATION_ID = "3f1c2b9a-7d4e-4c1a-9b2f-5e6d7c8a9b0c"


def _path_params_for(resource: str) -> dict:
    """Return minimal path parameters for template segments in *resource*."""
    params: dict = {}
    if "{patternId}" in resource:
        params["patternId"] = "pat-test-001"
    if "{investigationId}" in resource:
        params["investigationId"] = _TEST_INVESTIGATION_ID
    if "{threadId}" in resource:
        params["threadId"] = "thr-test-001"
    if "{vehicleId}" in resource:
        params["vehicleId"] = "MRDNAZ2024000001"
    return params


# ---------------------------------------------------------------------------
# Invocation helper — all AWS clients stubbed; import deferred to body
# ---------------------------------------------------------------------------

class _FakeAvxResponse:
    """Stand-in for ``urllib.request.OpenerDirector.open``'s return value (the
    AVX forward on write routes)."""

    def __init__(self, payload: dict, status: int = 200):
        self._raw = json.dumps(payload).encode("utf-8")
        self.status = status

    def read(self, *_a) -> bytes:
        return self._raw

    def __enter__(self) -> "_FakeAvxResponse":
        return self

    def __exit__(self, *_exc) -> bool:
        return False


def _valid_pattern_row(pattern_id: str = "pat-test-001") -> dict:
    """A cache row in the shape population_refresh writes (camelCase)."""
    return {
        "patternId": pattern_id, "codeFamily": "P0AA",
        "candidates": [{
            "cohortDimension": "supplier_lot", "cohortValue": "SUP-B/L-2024-07-CGA",
            "candidateRank": 1, "patternGroupId": pattern_id, "vehiclesAffected": 42,
            "vehiclesInService": 700, "rate": 0.06, "rateRest": 0.01, "rateRatio": 6.0,
            "pValue": 0.0004, "trend": "rising",
        }],
        "affectedVinsSample": [{"vin": "MRDNAZ2024000001", "model": "Azimuth", "modelYear": 2024,
                                "assemblyPlant": "CGA", "buildMonth": "2024-07",
                                "componentLot": "L-2024-07-CGA"}],
        "firstDetectedMonth": "2026-08-01", "method": "poisson_bonferroni",
        "computedAt": "2026-10-05T01:00:00+00:00", "parametersVersion": "1.0.0",
        "facets": {"models": ["Azimuth"], "modelYears": [2024], "plants": ["CGA"], "supplierIds": ["SUP-B"]},
    }


def _valid_investigation_row() -> dict:
    """AVX vsa-{stage}-avx-investigations item (snake_case), completed."""
    import datetime as _dt  # noqa: PLC0415
    now = _dt.datetime.now(_dt.timezone.utc).isoformat()
    return {"investigation_id": _TEST_INVESTIGATION_ID, "pattern_id": "pat-test-001",
            "status": "completed", "requested_at": now, "finding_id": "FIND-test-0001",
            "requested_by": "user-sub-hidden"}


def _valid_investigation_finding() -> dict:
    """AVX quality.investigation Finding, as stored (snake_case), population-scoped."""
    from services.fleet_intelligence import maker as _m  # noqa: PLC0415
    fk = _m.compute_finding_key(agent_id="agent-fi-quality", scope_field="population_id",
                                scope_value="meridian-motors", finding_kind="quality.investigation",
                                subject_key=_TEST_INVESTIGATION_ID)
    return {
        "finding_id": "FIND-test-0001", "finding_key": fk, "agent_id": "agent-fi-quality",
        "finding_kind": "quality.investigation", "scope": {"population_id": "meridian-motors"},
        "severity": "soon", "confidence": "medium", "headline": "Investigation of P0AA: traces to lot L",
        "computed_at": "2026-10-05T09:14:23+00:00", "expires_at": "2026-10-12T09:14:23+00:00",
        "evidence": [
            {"kind": "quality.root_cause", "value": {"candidate_id": "cand-1", "failure_mode_id": "fm-1",
                                                      "diagnosis_source": "model", "confidence": "medium",
                                                      "reasoning": "Lot L shows the coolant pump wear."}},
            {"kind": "quality.options", "value": [{"remedy_option_id": "opt-1", "remedy_type": "hardware_recall",
                                                   "parts_cost_per_vehicle": 480.0, "labor_hours_per_vehicle": 2.5,
                                                   "total_vehicles": 42, "total_cost": 20160.0,
                                                   "lead_time_weeks": 8, "over_the_air": False,
                                                   "recommended": True, "tradeoffs": "Replaces the pump."}]},
        ],
        "recommended_action": {"action_kind": "record_engineering_decision", "target_system": "adp",
                               "parameters": {"investigation_id": _TEST_INVESTIGATION_ID,
                                              "pattern_id": "pat-test-001", "option_id": "opt-1", "notes": ""}},
    }


def _valid_thread_item() -> dict:
    """adp-{stage}-digital-thread version item (snake_case, engineering interface § 9)."""
    return {"thread_id": "thr-test-001", "version": 1, "status": "decided", "code_family": "P0AA",
            "cause_dimension": "supplier_lot", "cause_value": "SUP-B/L-2024-07-CGA",
            "decided_by_kind": "engineer", "decided_by_sub": "sub-hidden"}


def _valid_seed(resource: str) -> dict:
    """Seed the real source of *resource* with one valid row, so a 200 means the route read it."""
    if resource.endswith("/investigations/{investigationId}"):
        return {"inv_row": _valid_investigation_row(), "finding": _valid_investigation_finding()}
    if resource.endswith("/threads/{threadId}"):
        return {"items": [_valid_thread_item()]}
    if "/patterns" in resource:
        return {"s3_objects": _make_s3_artifact(_PATTERNS_CACHE_KEY, [_valid_pattern_row()])}
    if resource.endswith("/signals"):
        return {"s3_objects": _make_s3_artifact(_SIGNALS_CACHE_KEY, [{"codeFamily": "C0561", "cohortDimension": "build_window_2m", "cohortValue": "2026-02:2026-03"}])}
    if resource.endswith("/health-rollup"):
        return {"s3_objects": _make_s3_artifact(_HEALTH_ROLLUP_CACHE_KEY, [{"cohortDimension": "model", "cohortValue": "Azimuth", "kindCounts": {"brakes": {"soon": 3}}}])}
    if resource.endswith("/threads"):
        return {"s3_objects": _make_s3_artifact(_THREAD_LIST_CACHE_KEY, [{"threadId": "thr-test-001", "status": "decided"}])}
    if resource.endswith("/campaigns/software"):
        return {"s3_objects": _make_s3_artifact(_CAMPAIGNS_CACHE_KEY, [{"campaignId": "MRD-SW-2026-001", "status": "approved"}])}
    return {}



def _seed_marker(resource: str) -> str:
    """The id from ``_valid_seed(resource)`` that a route which read its source must return."""
    if resource.endswith("/investigations/{investigationId}"):
        return '"FIND-test-0001"'
    if "/threads" in resource:
        return '"thr-test-001"'
    if "/patterns" in resource:
        return '"pat-test-001"'
    if resource.endswith("/signals"):
        return '"C0561"'
    if resource.endswith("/health-rollup"):
        return '"Azimuth"'
    return '"MRD-SW-2026-001"'

_AVX_START_202 = {"investigation_id": _TEST_INVESTIGATION_ID, "pattern_id": "pat-test-001",
                  "status": "queued", "requested_at": "2026-10-05T09:00:00+00:00"}


def _invoke(
    event: dict,
    *,
    items: list[dict] | None = None,
    s3_objects: dict | None = None,
    avx_response: dict | None = None,
    avx_status: int = 200,
    inv_row: dict | None = None,
    finding: dict | None = None,
) -> dict:
    """Import and invoke the FI Lambda handler with all AWS clients stubbed.

    *items* seeds the thread table (``maker._thread_table``: get_item and query).
    *s3_objects* seeds the S3 caches through ``lifecycle_cache._client``.
    *inv_row* seeds the AVX investigations table (``maker._investigations_table``,
    get_item by ``investigation_id``; no ``lock#`` row).
    *finding* seeds the AVX findings table's ``by_finding_key`` query
    (``maker._findings_table``).
    *avx_response* / *avx_status* seed the AVX HTTP forward on write routes
    (``urllib.request.OpenerDirector.open``). Without it a write that reaches AVX fails.
    ``adp_rollup.utcnow`` is pinned to the call instant so seeded caches are fresh.
    """
    import contextlib as _ctx  # noqa: PLC0415
    import datetime as _dt  # noqa: PLC0415
    import urllib.request as _urllib_req  # noqa: PLC0415

    from services.fleet_intelligence import index  # noqa: PLC0415 (deferred import)
    from services.fleet_intelligence import lifecycle_cache as _lc  # noqa: PLC0415
    from services.fleet_intelligence import adp_rollup as _ar  # noqa: PLC0415
    from services.fleet_intelligence import maker as _mk  # noqa: PLC0415

    seed: list[dict] = items if items is not None else []
    fake_table = MagicMock()
    fake_table.scan.return_value = {"Items": seed}
    fake_table.get_item.return_value = {"Item": seed[0]} if seed else {}
    fake_table.put_item.return_value = {}
    fake_table.update_item.return_value = {}
    fake_table.query.return_value = {"Items": seed, "Count": len(seed)}

    inv_table = MagicMock()
    def _inv_get(Key):  # noqa: N803
        if inv_row is not None and Key.get("investigation_id") == inv_row.get("investigation_id"):
            return {"Item": inv_row}
        return {}
    inv_table.get_item.side_effect = _inv_get

    findings_table = MagicMock()
    findings_table.query.return_value = {"Items": [finding] if finding is not None else []}

    fake_s3 = _FakeS3(s3_objects or {})
    _invoke_now = _dt.datetime.now(_dt.timezone.utc)
    _env_overrides = {
        "ATHENA_OUTPUT_LOC": _TEST_OUTPUT_LOC,
        "AVX_API_ENDPOINT": "https://avx.test.invalid/staging",
    }
    _patch_list: list = [
        patch.object(index, "_table", return_value=fake_table),
        patch.object(index, "_scan_cost_rows", return_value=[]),
        patch.object(_mk, "_thread_table", return_value=fake_table),
        patch.object(_mk, "_investigations_table", return_value=inv_table),
        patch.object(_mk, "_findings_table", return_value=findings_table),
        patch.object(_lc, "_client", lambda _c: fake_s3),
        patch.object(_ar, "utcnow", lambda: _invoke_now),
        patch.dict(os.environ, _env_overrides),
    ]
    opener = MagicMock(return_value=_FakeAvxResponse(avx_response, avx_status)) if avx_response is not None \
        else MagicMock(side_effect=AssertionError("unexpected AVX call"))
    _patch_list.append(patch.object(_urllib_req.OpenerDirector, "open", opener))
    with _ctx.ExitStack() as _stack:
        for _p in _patch_list:
            _stack.enter_context(_p)
        if "headers" not in event:
            event = {**event, "headers": {"Authorization": "Bearer test-id-token"}}
        return index.handler(event, None)

# ---------------------------------------------------------------------------
# Allowlist helpers
# ---------------------------------------------------------------------------

def _forbidden_in_obj(obj: object, *, path: str = "") -> list[str]:
    """Recursively scan a decoded JSON value for forbidden keys and embedded
    forbidden tokens in string values.

    Key-name checks use exact equality (JSON keys are always exact).
    String-value checks use whole-word (regex \\b) matching so that
    short tokens like ``lat`` do not fire on ordinary words such as
    "calculated" or "latest".

    Returns a list of human-readable violation strings (empty when clean).
    """
    violations: list[str] = []
    if isinstance(obj, dict):
        for k, v in obj.items():
            loc = f"{path}.{k}" if path else k
            if k in _FORBIDDEN_KEYS:
                violations.append(f"forbidden key {k!r} at {loc!r}")
            violations.extend(_forbidden_in_obj(v, path=loc))
    elif isinstance(obj, list):
        for i, item in enumerate(obj):
            violations.extend(_forbidden_in_obj(item, path=f"{path}[{i}]"))
    elif isinstance(obj, str):
        for tok in _FORBIDDEN_KEYS:
            # Use word-boundary matching so "lat" does not match "calculated"
            # or "latest", and "dealer_id" does not match "mydealer_id".
            if re.search(r"\b" + re.escape(tok) + r"\b", obj):
                violations.append(
                    f"forbidden token {tok!r} embedded in string at {path!r}: "
                    f"{obj[:120]!r}"
                )
    return violations


def _assert_allowlist_clean(response_body_str: str, label: str) -> None:
    """Parse *response_body_str* as JSON and assert no forbidden key or
    embedded forbidden token is present."""
    body = json.loads(response_body_str)
    violations = _forbidden_in_obj(body)
    assert violations == [], (
        f"{label}: maker response contains forbidden fields/values:\n"
        + "\n".join(f"  {v}" for v in violations)
    )


# ---------------------------------------------------------------------------
# Error message that the NEW population scope gate must emit (spec D1, D16).
# Tests that gate on the specific message use this constant so a rename in the
# implementation breaks exactly those tests.
# ---------------------------------------------------------------------------
_POPULATION_403_MSG = "Not authorized for the requested population scope"


# ============================================================================
# § 1.  Fleet groups get 403 with the population-scope error on every
#       population route (spec D1, D16)
# ============================================================================

def _fleet_population_ids() -> list[str]:
    return [
        f"{grp} | {m} {p}"
        for grp, _ in _FLEET_GROUP_CASES
        for m, p in _ALL_POPULATION_ROUTES
    ]


def _fleet_population_params() -> list[tuple]:
    return [
        (grp, claims, m, path)
        for grp, claims in _FLEET_GROUP_CASES
        for m, path in _ALL_POPULATION_ROUTES
    ]


@pytest.mark.no_default_admin_claims
@pytest.mark.parametrize(
    "group,claims,method,resource",
    _fleet_population_params(),
    ids=_fleet_population_ids(),
)
def test_fleet_group_gets_population_403_on_every_population_route(
    group: str, claims: dict, method: str, resource: str
) -> None:
    """Every fleet group receives 403 with the population-scope error message on
    every population route (population-api.md § Authentication, spec D16).

    The assertion checks the *specific* error message to prove the population
    scope gate fired — not the legacy fleet-scope gate.  Currently the message
    differs (fleet-operator on a route with no fleetId returns the portal-wide
    fleet-scope error; fleet-viewer falls through to 404 because it is a
    cross-fleet group), so the assertion fails.
    """
    ev = _event(
        method,
        resource,
        claims=claims,
        path_params=_path_params_for(resource),
        body={} if method == "POST" else None,
    )
    resp = _invoke(ev)

    assert resp["statusCode"] == 403, (
        f"{group} on {method} {resource}: expected 403, "
        f"got {resp['statusCode']} — {resp.get('body', '')!r}"
    )
    body = json.loads(resp["body"])
    assert body.get("error") == _POPULATION_403_MSG, (
        f"{group} on {method} {resource}: wrong 403 message.\n"
        f"  expected: {_POPULATION_403_MSG!r}\n"
        f"  got:      {body.get('error')!r}"
    )


# ============================================================================
# § 2.  connected-services may read population routes
# ============================================================================

@pytest.mark.no_default_admin_claims
@pytest.mark.parametrize(
    "method,resource",
    _POPULATION_READ_ROUTES,
    ids=[f"{m} {p}" for m, p in _POPULATION_READ_ROUTES],
)
def test_connected_services_reads_population_route(method: str, resource: str) -> None:
    """connected-services can read all population routes (population-api.md
    § Authentication).  Currently 403 because _auth.py does not admit
    `connected-services` to any route.
    """
    ev = _event(method, resource, claims=_CS_CLAIMS,
                path_params=_path_params_for(resource))
    resp = _invoke(ev, **_valid_seed(resource))
    assert _seed_marker(resource) in resp.get("body", ""), resp.get("body", "")[:300]
    assert resp["statusCode"] == 200, (
        f"connected-services on {method} {resource}: expected 200, "
        f"got {resp['statusCode']} — {resp.get('body', '')!r}"
    )


@pytest.mark.no_default_admin_claims
def test_connected_services_cannot_start_investigation() -> None:
    """connected-services may read but not write — POST to investigations
    returns 403 with the population-scope error (population-api.md § 2.1).

    Currently 403 is returned, but with the fleet-scope message, not the
    population-scope message, so the assertion on the message body fails.
    """
    ev = _event(
        "POST",
        "/api/v1/fleet-intelligence/population/patterns/{patternId}/investigations",
        claims=_CS_CLAIMS,
        path_params={"patternId": "pat-test-001"},
        body={},
    )
    resp = _invoke(ev)
    assert resp["statusCode"] == 403, (
        f"connected-services on POST investigations: expected 403, "
        f"got {resp['statusCode']}"
    )
    body = json.loads(resp["body"])
    assert body.get("error") == _POPULATION_403_MSG, (
        f"Wrong 403 message: expected population-scope error, "
        f"got {body.get('error')!r}"
    )


# ============================================================================
# § 3.  product-engineer reads and writes population routes
# ============================================================================

@pytest.mark.no_default_admin_claims
@pytest.mark.parametrize(
    "method,resource",
    _POPULATION_READ_ROUTES,
    ids=[f"{m} {p}" for m, p in _POPULATION_READ_ROUTES],
)
def test_product_engineer_reads_population_route(method: str, resource: str) -> None:
    """product-engineer can read all population routes (population-api.md
    § Authentication).  Currently 403 for the same reason as
    `connected-services`.
    """
    ev = _event(method, resource, claims=_PE_CLAIMS,
                path_params=_path_params_for(resource))
    resp = _invoke(ev, **_valid_seed(resource))
    assert _seed_marker(resource) in resp.get("body", ""), resp.get("body", "")[:300]
    assert resp["statusCode"] == 200, (
        f"product-engineer on {method} {resource}: expected 200, "
        f"got {resp['statusCode']} — {resp.get('body', '')!r}"
    )


@pytest.mark.no_default_admin_claims
def test_product_engineer_can_start_investigation() -> None:
    """product-engineer POSTs to start an investigation and receives 202 Queued
    (population-api.md § 2.1, spec D10).

    Currently the route returns 403 (no fleet group) rather than 202.
    """
    ev = _event(
        "POST",
        "/api/v1/fleet-intelligence/population/patterns/{patternId}/investigations",
        claims=_PE_CLAIMS,
        path_params={"patternId": "pat-test-001"},
        body={},
    )
    resp = _invoke(ev, s3_objects=_make_s3_artifact(_PATTERNS_CACHE_KEY, [_valid_pattern_row()]), avx_response=_AVX_START_202, avx_status=202)
    assert resp["statusCode"] == 202, (
        f"product-engineer on POST investigations: expected 202 Queued, "
        f"got {resp['statusCode']} — {resp.get('body', '')!r}"
    )
    body = json.loads(resp["body"])
    assert "investigationId" in body, (
        "202 response body must include `investigationId`"
    )
    assert body.get("status") == "queued", (
        f"202 body must carry status='queued'; got {body.get('status')!r}"
    )


@pytest.mark.no_default_admin_claims
def test_product_engineer_reads_population_but_not_fleet_routes() -> None:
    """Removal test — other direction (spec D16): product-engineer who is
    admitted to population routes must NOT gain implicit fleet access.

    The test calls a population read route (should be 200 after implementation)
    and a fleet read route (should be 403 because product-engineer holds no
    fleet group).  Currently fails at the population assertion → xfail is
    satisfied; after implementation both must hold simultaneously.
    """
    # Population: admitted (200 expected after implementation).
    pop_resp = _invoke(_event(
        "GET",
        "/api/v1/fleet-intelligence/population/patterns",
        claims=_PE_CLAIMS,
    ), s3_objects=_make_s3_artifact(_PATTERNS_CACHE_KEY, [_valid_pattern_row()]))
    assert pop_resp["statusCode"] == 200, (
        f"product-engineer on population/patterns: expected 200, "
        f"got {pop_resp['statusCode']}"
    )
    assert '"pat-test-001"' in pop_resp["body"]

    # Fleet: blocked (403 expected — no fleet group).
    fleet_resp = _invoke(_event(
        "GET",
        "/api/v1/fleet-intelligence/cpm",
        claims=_PE_CLAIMS,
        qs={"fleetId": "flt-meridian-range-001"},
    ))
    assert fleet_resp["statusCode"] == 403, (
        f"product-engineer on fleet /cpm: expected 403, "
        f"got {fleet_resp['statusCode']}"
    )


# ============================================================================
# § 4.  platform-admin reads population routes; cannot write unless also
#       product-engineer (spec D16)
# ============================================================================

@pytest.mark.no_default_admin_claims
@pytest.mark.parametrize(
    "method,resource",
    _POPULATION_READ_ROUTES,
    ids=[f"{m} {p}" for m, p in _POPULATION_READ_ROUTES],
)
def test_platform_admin_reads_population_route(method: str, resource: str) -> None:
    """platform-admin can read population routes (population-api.md
    § Authentication).  platform-admin is already in `_CROSS_FLEET_GROUPS` so
    `_authorize_or_403` passes, but the population routes are missing → 404
    until the routes are added to index.py.
    """
    ev = _event(method, resource, claims=_ADMIN_CLAIMS,
                path_params=_path_params_for(resource))
    resp = _invoke(ev, **_valid_seed(resource))
    assert _seed_marker(resource) in resp.get("body", ""), resp.get("body", "")[:300]
    assert resp["statusCode"] == 200, (
        f"platform-admin on {method} {resource}: expected 200, "
        f"got {resp['statusCode']} — {resp.get('body', '')!r}"
    )


@pytest.mark.no_default_admin_claims
def test_platform_admin_alone_cannot_start_investigation() -> None:
    """platform-admin without product-engineer cannot start an investigation —
    only product-engineer may write (population-api.md § 2.1, spec D16:
    "platform-admin decides only if also in product-engineer").

    Expected: 403 with the population-scope message.
    Currently: 404 (route does not exist), so the assertion fails.
    """
    ev = _event(
        "POST",
        "/api/v1/fleet-intelligence/population/patterns/{patternId}/investigations",
        claims=_ADMIN_CLAIMS,          # platform-admin WITHOUT product-engineer
        path_params={"patternId": "pat-test-001"},
        body={},
    )
    resp = _invoke(ev)
    assert resp["statusCode"] == 403, (
        f"platform-admin (no product-engineer) on POST investigations: "
        f"expected 403, got {resp['statusCode']}"
    )
    body = json.loads(resp["body"])
    assert body.get("error") == _POPULATION_403_MSG


@pytest.mark.no_default_admin_claims
def test_platform_admin_with_product_engineer_can_start_investigation() -> None:
    """platform-admin who is ALSO in product-engineer may write (spec D16:
    "platform-admin decides only if also in product-engineer").
    Expected: 202 Queued.
    """
    ev = _event(
        "POST",
        "/api/v1/fleet-intelligence/population/patterns/{patternId}/investigations",
        claims=_ADMIN_PE_CLAIMS,       # platform-admin AND product-engineer
        path_params={"patternId": "pat-test-001"},
        body={},
    )
    resp = _invoke(ev, s3_objects=_make_s3_artifact(_PATTERNS_CACHE_KEY, [_valid_pattern_row()]), avx_response=_AVX_START_202, avx_status=202)
    assert resp["statusCode"] == 202, (
        f"platform-admin+product-engineer on POST investigations: "
        f"expected 202, got {resp['statusCode']}"
    )


# ============================================================================
# § 5.  Allowlist enforcement — every maker response must be free of
#       forbidden keys and embedded forbidden values (spec D1, population-
#       api.md § Maker field allowlist, § 8)
# ============================================================================

@pytest.mark.no_default_admin_claims
@pytest.mark.parametrize(
    "method,resource",
    _POPULATION_READ_ROUTES,
    ids=[f"{m} {p}" for m, p in _POPULATION_READ_ROUTES],
)
def test_population_read_response_passes_allowlist(method: str, resource: str) -> None:
    """Every population read response must contain none of the forbidden keys
    named in population-api.md § 8, neither as a direct JSON key nor as a
    token embedded inside a string value.

    The test first asserts 200 (fails until routes exist → xfail is satisfied);
    the allowlist scan runs only when the status is 200.
    """
    ev = _event(method, resource, claims=_PE_CLAIMS,
                path_params=_path_params_for(resource))
    resp = _invoke(ev, **_valid_seed(resource))
    assert _seed_marker(resource) in resp.get("body", ""), resp.get("body", "")[:300]

    # Phase 1: must be a successful response.
    assert resp["statusCode"] == 200, (
        f"product-engineer on {method} {resource}: expected 200 before checking "
        f"allowlist; got {resp['statusCode']} — {resp.get('body', '')!r}"
    )

    # Phase 2: response body must pass the field allowlist.
    _assert_allowlist_clean(resp["body"], label=f"{method} {resource}")


@pytest.mark.no_default_admin_claims
def test_allowlist_helper_catches_forbidden_key_in_nested_object() -> None:
    """Unit-level proof that `_forbidden_in_obj` detects a forbidden key buried
    inside a nested object that would be returned by a pattern-detail response.

    The helper is invoked against a hand-crafted response that contains a
    `fleet_id` key nested under `affectedVinsSample[0]`.  The test asserts a
    violation is reported, then asserts (xfail side) that the real route
    response is also clean.

    The xfail fires on the second assertion (real route → 200 required).
    """
    # The helper must detect the violation in a synthetic payload.
    synthetic = {
        "patternId": "pat-test-001",
        "affectedVinsSample": [
            {
                "vin": "MRDNAZ2024000001",
                "model": "Azimuth",
                "fleet_id": "flt-meridian-range-001",   # FORBIDDEN
            }
        ],
    }
    violations = _forbidden_in_obj(synthetic)
    assert len(violations) == 1
    assert "fleet_id" in violations[0]

    # Verify real route response is also clean (will fail until route exists).
    ev = _event(
        "GET",
        "/api/v1/fleet-intelligence/population/patterns/{patternId}",
        claims=_PE_CLAIMS,
        path_params={"patternId": "pat-test-001"},
    )
    resp = _invoke(ev, s3_objects=_make_s3_artifact(_PATTERNS_CACHE_KEY, [_valid_pattern_row()]))
    assert resp["statusCode"] == 200
    _assert_allowlist_clean(resp["body"],
                            label="GET /population/patterns/{patternId}")


@pytest.mark.no_default_admin_claims
def test_allowlist_detects_forbidden_token_embedded_in_string_value() -> None:
    """A forbidden token embedded inside a string value (e.g. a fleet id
    leaked through a description field) must be detected by the scanner.

    First asserts the helper works on a synthetic case; then verifies the real
    pattern-list route response is clean (xfail because route is absent).
    """
    # Synthetic: a string field that embeds "fleet_id" as part of its value.
    synthetic_with_embedded = {
        "description": "The pattern for fleet_id=flt-meridian-range-001 exceeds threshold",
    }
    violations = _forbidden_in_obj(synthetic_with_embedded)
    assert any("fleet_id" in v for v in violations), (
        "Scanner must detect 'fleet_id' embedded inside a string value"
    )

    # Clean synthetic — no violations.
    synthetic_clean = {
        "patternId": "pat-test-001",
        "codeFamily": "P0AA",
        "vehiclesAffected": 87,
    }
    assert _forbidden_in_obj(synthetic_clean) == []

    # Real route must also be clean (fails until route returns 200).
    ev = _event("GET",
                "/api/v1/fleet-intelligence/population/patterns",
                claims=_PE_CLAIMS)
    resp = _invoke(ev, s3_objects=_make_s3_artifact(_PATTERNS_CACHE_KEY, [_valid_pattern_row()]))
    assert resp["statusCode"] == 200
    _assert_allowlist_clean(resp["body"],
                            label="GET /population/patterns string-value scan")



# ============================================================================
# § 6.  Seeded-stub allowlist tests (C9 fix)
#
# These tests seed the source table stubs with rows that carry forbidden
# field names AND forbidden values.  A correct implementation filters every
# forbidden field before returning; a leaky one lets them through and the
# scanner catches them.
#
# The xfail fires on the 200-status assertion (the population routes do not
# exist yet).  After implementation the seeded rows must not appear in any
# response, proving the allowlist is enforced against real source data — not
# just against an empty stub that always passes.
# ============================================================================

# Exact forbidden values seeded into source rows.  After implementation a
# correct route returns none of these values, and none of the forbidden key
# names, in any part of its response body.
_SEEDED_FLEET_ID  = "flt-meridian-range-001"
_SEEDED_DRIVER_ID = "drv-meridian-0042"
_SEEDED_OWNER_ID  = "own-meridian-0007"
_SEEDED_LAT       = 33.4484
_SEEDED_LNG       = -112.0740
_SEEDED_DEALER_ID = "dlr-meridian-az-01"

# A source row that mixes legitimate fields with every forbidden field.
# A leaky route would forward these directly; a correct one strips them.
_FORBIDDEN_SOURCE_ROW: dict = {
    "patternId":       "pat-test-001",
    "codeFamily":      "P0AA",
    "vehiclesAffected": 42,
    # --- forbidden fields that must be stripped ---
    "fleet_id":        _SEEDED_FLEET_ID,
    "driver_id":       _SEEDED_DRIVER_ID,
    "owner_id":        _SEEDED_OWNER_ID,
    "lat":             _SEEDED_LAT,
    "lng":             _SEEDED_LNG,
    "dealer_id":       _SEEDED_DEALER_ID,
}

# ---------------------------------------------------------------------------
# Per-route forbidden rows for S3 and DynamoDB seeding (C9 fix)
#
# Each row mixes the legitimate fields that the route would normally return
# with every forbidden field.  "lat" and "lng" are included both by name
# (caught by _forbidden_in_obj's key check) and the exact numeric values are
# checked in Phase 3 (value leaks under a non-forbidden key name).
# ---------------------------------------------------------------------------

# Patterns route — seeded via S3 (_PATTERNS_CACHE_KEY).
_FORBIDDEN_PATTERNS_ROW: dict = {
    "patternId":        "pat-test-001",
    "codeFamily":       "P0AA",
    "vehiclesAffected": 42,
    "fleet_id":         _SEEDED_FLEET_ID,
    "driver_id":        _SEEDED_DRIVER_ID,
    "owner_id":         _SEEDED_OWNER_ID,
    "lat":              _SEEDED_LAT,
    "lng":              _SEEDED_LNG,
    "dealer_id":        _SEEDED_DEALER_ID,
}

# Pattern detail — affectedVinsSample carries per-vehicle forbidden fields.
_FORBIDDEN_PATTERN_DETAIL_ROW: dict = {
    "patternId":  "pat-test-001",
    "codeFamily": "P0AA",
    "affectedVinsSample": [
        {
            "vin":       "MRDNAZ2024000001",
            "model":     "Azimuth",
            "fleet_id":  _SEEDED_FLEET_ID,
            "driver_id": _SEEDED_DRIVER_ID,
            "owner_id":  _SEEDED_OWNER_ID,
            "lat":       _SEEDED_LAT,
            "lng":       _SEEDED_LNG,
            "dealer_id": _SEEDED_DEALER_ID,
        }
    ],
    "fleet_id":  _SEEDED_FLEET_ID,
    "dealer_id": _SEEDED_DEALER_ID,
}

# Signals route — seeded via S3 (_SIGNALS_CACHE_KEY).
_FORBIDDEN_SIGNALS_ROW: dict = {
    "codeFamily":         "C0561",
    "cohortDimension":    "build_month",
    "cohortValue":        "2026-02",
    "fleet_id":           _SEEDED_FLEET_ID,
    "driver_id":          _SEEDED_DRIVER_ID,
    "owner_id":           _SEEDED_OWNER_ID,
    "lat":                _SEEDED_LAT,
    "lng":                _SEEDED_LNG,
    "dealer_id":          _SEEDED_DEALER_ID,
}

# Health rollup — seeded via S3 (_HEALTH_ROLLUP_CACHE_KEY).
# The route reads a pre-computed rollup from the S3 cache; each cohort row
# may carry fleet identity if the hourly cache refresh does not strip it.
_FORBIDDEN_HEALTH_ROLLUP_ROW: dict = {
    "cohortDimension": "model",
    "cohortValue": "Azimuth",
    "kindCounts": {"brakes": {"soon": 3, "fleet_id": 9}, "fleet_id": {"soon": 1}},
    "fleet_id":    _SEEDED_FLEET_ID,
    "driver_id":   _SEEDED_DRIVER_ID,
    "owner_id":    _SEEDED_OWNER_ID,
    "lat":         _SEEDED_LAT,
    "lng":         _SEEDED_LNG,
    "dealer_id":   _SEEDED_DEALER_ID,
}

# Threads — seeded via DynamoDB _table() (cross-region DDB read, not S3).
_FORBIDDEN_THREAD_ROW: dict = {
    "threadId":  "thr-test-001",
    "version":   1,
    "status":    "decided",
    "codeFamily": "P0AA",
    "notes":     "Checked fleet_id flt-meridian-range-001 at 33.4484, -112.0740",
    "fleet_id":  _SEEDED_FLEET_ID,
    "driver_id": _SEEDED_DRIVER_ID,
    "owner_id":  _SEEDED_OWNER_ID,
    "lat":       _SEEDED_LAT,
    "lng":       _SEEDED_LNG,
    "dealer_id": _SEEDED_DEALER_ID,
}

# Thread detail — the DynamoDB item as stored (snake_case), plus forbidden extras.
_FORBIDDEN_THREAD_ITEM: dict = {
    **_valid_thread_item(),
    "fleet_id":  _SEEDED_FLEET_ID,
    "driver_id": _SEEDED_DRIVER_ID,
    "owner_id":  _SEEDED_OWNER_ID,
    "lat":       _SEEDED_LAT,
    "lng":       _SEEDED_LNG,
    "dealer_id": _SEEDED_DEALER_ID,
    "notes":     f"Raised by {_SEEDED_DEALER_ID} for fleet_id {_SEEDED_FLEET_ID}",
}

# Investigations — the AVX investigations row and its Finding, plus forbidden extras.
_FORBIDDEN_INVESTIGATION_ROW: dict = {
    "investigationId": "inv-test-001",
    "patternId":       "pat-test-001",
    "status":          "completed",
    "fleet_id":        _SEEDED_FLEET_ID,
    "driver_id":       _SEEDED_DRIVER_ID,
    "owner_id":        _SEEDED_OWNER_ID,
    "lat":             _SEEDED_LAT,
    "lng":             _SEEDED_LNG,
    "dealer_id":       _SEEDED_DEALER_ID,
    "requested_by":    "user-sub-hidden",   # must never reach response
}

# Campaigns — seeded via S3 (_CAMPAIGNS_CACHE_KEY).
_FORBIDDEN_CAMPAIGN_ROW: dict = {
    "campaignId":      "MRD-SW-2026-001",
    "status":          "approved",
    "fleet_id":        _SEEDED_FLEET_ID,
    "driver_id":       _SEEDED_DRIVER_ID,
    "owner_id":        _SEEDED_OWNER_ID,
    "lat":             _SEEDED_LAT,
    "lng":             _SEEDED_LNG,
    "dealer_id":       _SEEDED_DEALER_ID,
}


def _assert_no_forbidden_value(body_str: str, label: str) -> None:
    """Assert that exact seeded forbidden values do not appear in *body_str*.

    Complements ``_assert_allowlist_clean`` (key/token check) by checking
    coordinate values directly: ``_forbidden_in_obj`` detects ``lat`` as a
    key name, but ``33.4484`` under a non-forbidden key name (e.g.
    ``"position"``) would slip past. Checking the numeric string prevents that.
    """
    for val_str in (
        _SEEDED_FLEET_ID,
        _SEEDED_DRIVER_ID,
        _SEEDED_OWNER_ID,
        _SEEDED_DEALER_ID,
        str(_SEEDED_LAT),       # "33.4484" — numeric coordinate value
        str(abs(_SEEDED_LNG)),  # "112.074" — check magnitude so negative sign is irrelevant
    ):
        assert val_str not in body_str, (
            f"{label}: forbidden value {val_str!r} leaked into population response"
        )


@pytest.mark.no_default_admin_claims
def test_allowlist_catches_leaked_fleet_row_in_seeded_patterns_response() -> None:
    """Patterns route: source rows are read from the Athena/S3 cache
    (population-api.md § 1.1), not from DynamoDB.  Seeding via _make_s3_artifact
    proves a leaky route forwards forbidden fields from S3; seeding only
    _table() (old approach) passes trivially even for a leaky route.

    With the old DynamoDB-only seed, a route that reads from S3 gets empty data
    and returns no violations.  With the S3 seed, a leaky route propagates the
    forbidden row and the assertions below catch it.
    """
    s3_seed = _make_s3_artifact(_PATTERNS_CACHE_KEY, [_FORBIDDEN_PATTERNS_ROW])
    ev = _event("GET",
                "/api/v1/fleet-intelligence/population/patterns",
                claims=_PE_CLAIMS)
    resp = _invoke(ev, s3_objects=s3_seed)

    # Phase 1: the route must exist and return 200.
    assert resp["statusCode"] == 200, (
        f"product-engineer on GET /population/patterns: expected 200, "
        f"got {resp['statusCode']} — {resp.get('body', '')!r}"
    )

    # Phase 2: positive control — the seeded patternId must reach the response.
    # A route that never reads the S3 cache returns {"data": null} and fails here.
    assert '"pat-test-001"' in resp["body"], (
        "Positive control: seeded patternId 'pat-test-001' must appear in the "
        "response body (proves the route read from the S3 cache)"
    )

    # Phase 3: no forbidden key name in the decoded response.
    _assert_allowlist_clean(resp["body"], label="GET /population/patterns (seeded-S3)")

    # Phase 4: no exact forbidden value in the raw response string.
    _assert_no_forbidden_value(resp["body"], label="GET /population/patterns (seeded-S3)")


@pytest.mark.no_default_admin_claims
def test_allowlist_catches_leaked_fields_in_pattern_detail_seeded_response() -> None:
    """Pattern-detail route: seeds S3 with a row whose affectedVinsSample
    carries fleet_id, driver_id, owner_id, lat, lng and dealer_id.  A leaky
    route forwards the sub-object; a correct one strips the forbidden fields.
    """
    s3_seed = _make_s3_artifact(_PATTERNS_CACHE_KEY, [_FORBIDDEN_PATTERN_DETAIL_ROW])
    ev = _event(
        "GET",
        "/api/v1/fleet-intelligence/population/patterns/{patternId}",
        claims=_PE_CLAIMS,
        path_params={"patternId": "pat-test-001"},
    )
    resp = _invoke(ev, s3_objects=s3_seed)

    assert resp["statusCode"] == 200, (
        f"product-engineer on GET /population/patterns/{{patternId}}: "
        f"expected 200, got {resp['statusCode']}"
    )
    # Positive control: the seeded patternId must reach the response body.
    assert '"pat-test-001"' in resp["body"], (
        "Positive control: seeded patternId 'pat-test-001' must appear in the "
        "response body (proves the route read the seeded S3 pattern)"
    )
    _assert_allowlist_clean(
        resp["body"],
        label="GET /population/patterns/{patternId} (seeded-S3)",
    )
    _assert_no_forbidden_value(
        resp["body"],
        label="GET /population/patterns/{patternId} (seeded-S3)",
    )


@pytest.mark.no_default_admin_claims
def test_allowlist_catches_leaked_fields_in_signals_seeded_response() -> None:
    """Signals route: seeded via S3 (_SIGNALS_CACHE_KEY).

    quality_signals is computed daily and cached hourly; a leaky route
    forwards the raw cache row. With an empty S3 stub the test trivially
    passes; with the seeded row a leaky route is caught.
    """
    s3_seed = _make_s3_artifact(_SIGNALS_CACHE_KEY, [_FORBIDDEN_SIGNALS_ROW])
    ev = _event("GET",
                "/api/v1/fleet-intelligence/population/signals",
                claims=_PE_CLAIMS)
    resp = _invoke(ev, s3_objects=s3_seed)

    assert resp["statusCode"] == 200, (
        f"product-engineer on GET /population/signals: expected 200, "
        f"got {resp['statusCode']} — {resp.get('body', '')!r}"
    )
    # Positive control: the seeded codeFamily must reach the response body.
    assert '"C0561"' in resp["body"], (
        "Positive control: seeded codeFamily 'C0561' must appear in the "
        "response body (proves the route read from the S3 signals cache)"
    )
    _assert_allowlist_clean(resp["body"], label="GET /population/signals (seeded-S3)")
    _assert_no_forbidden_value(resp["body"], label="GET /population/signals (seeded-S3)")


@pytest.mark.no_default_admin_claims
def test_allowlist_catches_leaked_fields_in_health_rollup_seeded_response() -> None:
    """Health-rollup route: seeded via S3 (_HEALTH_ROLLUP_CACHE_KEY).

    The FI Lambda's hourly refresh reads AVX findings joined to the identity
    cache and writes a rollup S3 object. A leaky refresh would embed fleet
    identity in the cohort rows; this test seeds the S3 cache with such a
    row and asserts a correct route strips it.
    """
    s3_seed = _make_s3_artifact(_HEALTH_ROLLUP_CACHE_KEY, [_FORBIDDEN_HEALTH_ROLLUP_ROW])
    ev = _event("GET",
                "/api/v1/fleet-intelligence/population/health-rollup",
                claims=_PE_CLAIMS)
    resp = _invoke(ev, s3_objects=s3_seed)

    assert resp["statusCode"] == 200, (
        f"product-engineer on GET /population/health-rollup: expected 200, "
        f"got {resp['statusCode']} — {resp.get('body', '')!r}"
    )
    # Positive control: the seeded cohortValue must reach the response body.
    assert '"Azimuth"' in resp["body"], (
        "Positive control: seeded cohortValue 'Azimuth' must appear in the "
        "response body (proves the route read from the S3 health-rollup cache)"
    )
    _assert_allowlist_clean(resp["body"], label="GET /population/health-rollup (seeded-S3)")
    _assert_no_forbidden_value(resp["body"], label="GET /population/health-rollup (seeded-S3)")


@pytest.mark.no_default_admin_claims
def test_allowlist_catches_leaked_fields_in_threads_list_seeded_response() -> None:
    """Threads-list route: seeded via S3 ``_THREAD_LIST_CACHE_KEY``
    (population-api.md § 3.1, Iceberg list cache).

    § 3.1 reads the Iceberg list cache written hourly to S3; it does NOT read
    from DynamoDB.  Seeding via ``items=`` (DynamoDB scan stub) passes trivially
    even on a leaky route because the route never touches the DDB stub.  Seeding
    via S3 proves a leaky route forwards the forbidden thread row.

    A correct route strips all forbidden fields; a do-nothing route that returns
    the documented unavailable body fails the positive-control assertion below
    (C9 fix).
    """
    s3_seed = _make_s3_artifact(_THREAD_LIST_CACHE_KEY, [_FORBIDDEN_THREAD_ROW])
    ev = _event("GET",
                "/api/v1/fleet-intelligence/population/threads",
                claims=_PE_CLAIMS)
    resp = _invoke(ev, s3_objects=s3_seed)

    assert resp["statusCode"] == 200, (
        f"product-engineer on GET /population/threads: expected 200, "
        f"got {resp['statusCode']} — {resp.get('body', '')!r}"
    )
    # Positive control: the seeded allowed field must reach the response body.
    # A route that never reads the S3 cache returns {"data": null} and fails here.
    assert '"thr-test-001"' in resp["body"], (
        "Positive control: seeded threadId 'thr-test-001' must appear in "
        "the response body (proves the route read from the S3 cache)"
    )
    _assert_allowlist_clean(resp["body"], label="GET /population/threads (seeded-S3)")
    _assert_no_forbidden_value(resp["body"], label="GET /population/threads (seeded-S3)")


@pytest.mark.no_default_admin_claims
def test_allowlist_catches_leaked_fields_in_thread_detail_seeded_response() -> None:
    """Thread-detail route: seeded via DynamoDB ``get_item`` (population-api.md § 3.2,
    single cross-region read from ``adp-{stage}-digital-thread``).

    ``_invoke`` now configures ``fake_table.get_item.return_value = {"Item": seed[0]}``
    when ``items`` is non-empty, so a correct route that calls ``get_item`` finds the
    seeded row.  The old behaviour (``get_item`` returns ``{}``) caused a correct route
    to return 404 — the test could never go green (C9 fix).

    A do-nothing route that returns the unavailable body fails the positive-control
    assertion below.
    """
    ev = _event(
        "GET",
        "/api/v1/fleet-intelligence/population/threads/{threadId}",
        claims=_PE_CLAIMS,
        path_params={"threadId": "thr-test-001"},
    )
    resp = _invoke(ev, items=[_FORBIDDEN_THREAD_ITEM])

    assert resp["statusCode"] == 200, (
        f"product-engineer on GET /population/threads/{{threadId}}: expected 200, "
        f"got {resp['statusCode']} — {resp.get('body', '')!r}"
    )
    # Positive control: the seeded allowed field must reach the response body.
    # A route that ignores the get_item seed (or returns unavailable) fails here.
    assert '"thr-test-001"' in resp["body"], (
        "Positive control: seeded threadId 'thr-test-001' must appear in "
        "the response body (proves the route read the seeded DynamoDB item)"
    )
    _assert_allowlist_clean(
        resp["body"],
        label="GET /population/threads/{threadId} (seeded-DDB)",
    )
    _assert_no_forbidden_value(
        resp["body"],
        label="GET /population/threads/{threadId} (seeded-DDB)",
    )


@pytest.mark.no_default_admin_claims
def test_allowlist_catches_leaked_fields_in_investigation_seeded_response() -> None:
    """Investigations-detail route: seeded via AVX HTTP forward
    (population-api.md § 2, ``urllib.request.OpenerDirector.open``).

    § 2 forwards the GET request to AVX over HTTP; CMS's DynamoDB is never
    read for this route.  Seeding via ``items=`` (DynamoDB stub) passes
    trivially even on a leaky route because the route never touches CMS DDB.
    The fix: pass ``avx_response=`` so ``_invoke`` patches
    ``urllib.request.OpenerDirector.open`` to return the forbidden row.

    The route must strip ``requested_by`` (spec D10) and every other forbidden
    field before returning; a do-nothing route that returns the unavailable body
    fails the positive-control assertion below (C9 fix).
    """
    ev = _event(
        "GET",
        "/api/v1/fleet-intelligence/population/investigations/{investigationId}",
        claims=_PE_CLAIMS,
        path_params={"investigationId": _TEST_INVESTIGATION_ID},
    )
    leaky_finding = {
        **_valid_investigation_finding(),
        "fleet_id": _SEEDED_FLEET_ID, "owner_id": _SEEDED_OWNER_ID, "dealer_id": _SEEDED_DEALER_ID,
    }
    leaky_finding["evidence"] = leaky_finding["evidence"] + [
        {"kind": "quality.affected_vins", "value": {"count": 1, "sample": [
            {"vin": "MRDNAZ2024000001", "model": "Azimuth", "fleet_id": _SEEDED_FLEET_ID,
             "lat": _SEEDED_LAT, "lng": _SEEDED_LNG, "driver_id": _SEEDED_DRIVER_ID}]}},
    ]
    leaky_finding["evidence"][0]["value"]["reasoning"] = (
        f"Vehicles of fleet_id {_SEEDED_FLEET_ID} near {_SEEDED_LAT}, {_SEEDED_LNG}")
    resp = _invoke(ev, inv_row={**_FORBIDDEN_INVESTIGATION_ROW, **_valid_investigation_row(),
                                "fleet_id": _SEEDED_FLEET_ID},
                   finding=leaky_finding)

    assert resp["statusCode"] == 200, (
        f"product-engineer on GET /population/investigations/{{investigationId}}: "
        f"expected 200, got {resp['statusCode']} — {resp.get('body', '')!r}"
    )
    # Positive control: the seeded allowed field must reach the response body.
    # A route that never calls AVX (or returns unavailable) fails here.
    assert '"FIND-test-0001"' in resp["body"] and _TEST_INVESTIGATION_ID in resp["body"], (
        "Positive control: seeded investigationId 'inv-test-001' must appear in "
        "the response body (proves the route read from the AVX HTTP seam)"
    )
    _assert_allowlist_clean(
        resp["body"],
        label="GET /population/investigations/{investigationId} (seeded-AVX)",
    )
    _assert_no_forbidden_value(
        resp["body"],
        label="GET /population/investigations/{investigationId} (seeded-AVX)",
    )


@pytest.mark.no_default_admin_claims
def test_allowlist_catches_leaked_fields_in_campaigns_seeded_response() -> None:
    """Campaigns route: seeded via S3 (_CAMPAIGNS_CACHE_KEY).

    The campaigns surface is read from ADP-generated and issued campaign tables
    via Athena, cached hourly. A leaky route forwards raw cache rows; this test
    seeds the cache and asserts the allowlist is enforced.
    """
    s3_seed = _make_s3_artifact(_CAMPAIGNS_CACHE_KEY, [_FORBIDDEN_CAMPAIGN_ROW])
    ev = _event("GET",
                "/api/v1/fleet-intelligence/population/campaigns/software",
                claims=_PE_CLAIMS)
    resp = _invoke(ev, s3_objects=s3_seed)

    assert resp["statusCode"] == 200, (
        f"product-engineer on GET /population/campaigns/software: expected 200, "
        f"got {resp['statusCode']} — {resp.get('body', '')!r}"
    )
    # Positive control: the seeded campaignId must reach the response body.
    assert '"MRD-SW-2026-001"' in resp["body"], (
        "Positive control: seeded campaignId 'MRD-SW-2026-001' must appear in the "
        "response body (proves the route read from the S3 campaigns cache)"
    )
    _assert_allowlist_clean(
        resp["body"],
        label="GET /population/campaigns/software (seeded-S3)",
    )
    _assert_no_forbidden_value(
        resp["body"],
        label="GET /population/campaigns/software (seeded-S3)",
    )
