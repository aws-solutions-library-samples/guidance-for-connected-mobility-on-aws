# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Route-owner catalog for ``main_api`` (spec 2026-12-17-platform-core-modules, D6, interfaces.md).

``modules/cms_ui/source/handlers/main_api/route_owners.py`` holds ``ROUTES`` (one ``RouteOwner`` row per template and
method set) and ``owner_of(method, path, routes=ROUTES)``. The row type, the matcher and ``AmbiguousRoute`` live in
``shared/python/cms_platform_runtime/route_catalog.py``. The request corpus
``main_api/tests/route_corpus.json`` is a list of ``{method, path, row}`` entries, ``row`` being the template of the
row that must own the request; it names a ``ROUTES`` template, and the entry's method picks the row when two rows
share a template. The handler reads ``ROUTE_OWNER`` (a comma-separated owner set) and answers 404 for a
request it doesn't own before any handler code or table read runs.
"""
import importlib
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SHARED = REPO / "shared"
sys.path.insert(0, str(SHARED / "python"))

MAIN_API = REPO / "modules" / "cms_ui" / "source" / "handlers" / "main_api"


def _drop_shadowing_modules(monkeypatch) -> None:
    """Drop cached top-level modules that share a name with a main_api module but were loaded from elsewhere.

    In a whole-directory pytest run an earlier test can import e.g. ``deployment/scripts/trip_units.py``; main_api's
    ``import trip_units`` then gets that module and ``index`` fails to import. monkeypatch puts them back afterwards.
    """
    local = {p.stem for p in MAIN_API.glob("*.py")}
    roots = (str(MAIN_API), os.path.realpath(MAIN_API))
    for name in list(sys.modules):
        if name.split(".")[0] not in local:
            continue
        path = getattr(sys.modules[name], "__file__", None) or ""
        if not (os.path.abspath(path).startswith(roots[0]) or os.path.realpath(path).startswith(roots[1])):
            monkeypatch.delitem(sys.modules, name, raising=False)
ROUTE_OWNERS_PY = MAIN_API / "route_owners.py"
CORPUS_JSON = MAIN_API / "tests" / "route_corpus.json"

# Inventory § 3 prefixes, written as full templates (``{id}`` = one segment). Owner labels are the inventory's
# column for reference only; the test checks that each prefix has a row whose template equals it (placeholder names
# ignored), not who owns it. A deeper row doesn't assign the prefix itself.
INVENTORY_PREFIXES = (
    # Platform
    "/api/v1/vehicles",
    "/api/v1/vehicles/{id}/certificate",
    "/api/v1/vehicles/{id}/connectivity",
    "/api/v1/vehicles/{id}/last-known-state",
    "/api/v1/vehicles/{id}/health",
    "/api/v1/vehicles/{id}/dtcs",
    "/api/v1/vehicles/{id}/locations",
    "/api/v1/users",
    "/api/v1/signal-catalog",
    "/api/v1/event-catalog",
    "/api/v1/critical-events",
    "/api/v1/critical-event-rules",
    "/api/v1/fleet-campaigns",
    "/api/v1/fleet-campaigns/{id}/assign",
    "/api/v1/fleet-campaigns/{id}/status",
    "/api/v1/vehicle-link-codes",
    "/api/v1/dealers",
    "/api/dispatch",
    # Owner (AVX app, platform-hosted)
    "/api/v1/subscriptions",
    "/api/v1/subscription-tiers",
    "/api/v1/vehicles/{id}/findings",
    "/api/v1/vehicles/{id}/dtcs/{id}/schedule-service",
    # Fleet
    "/api/v1/fleets",
    "/api/v1/drivers",
    "/api/v1/driver-users",
    "/api/v1/trips",
    "/api/v1/safety-events",
    "/api/v1/safety-alerts",
    "/api/v1/maintenance-alerts",
    "/api/v1/service-history",
    "/api/v1/dashboard",
    "/api/v1/charging",
    "/api/v1/geofence-events",
    "/api/v1/vehicles/{id}/trips",
    "/api/v1/vehicles/{id}/safety-alerts",
    "/api/v1/vehicles/{id}/maintenance-alerts",
    "/api/v1/realtime",
    "/api/v1/fleet-intelligence",
    # OEM (moves to SDV) and the fleet-side connected-services proxy
    "/api/v1/connected-services",
    "/api/v1/fleet-intelligence/population",
    "/api/v1/command-center",
    # Staging tooling
    "/api/v1/device-farm",
)

# A platform row and a fleet row with synthetic IDs, for the handler-level tests.
PLATFORM_REQUEST = ("GET", "/api/v1/signal-catalog")
FLEET_REQUEST = ("GET", "/api/v1/fleets")
# A fleet row under /vehicles/{id}: main_api resolves the VIN (reads the vehicles table) for these paths first.
FLEET_VEHICLE_REQUEST = ("GET", "/api/v1/vehicles/MRSYN00000000001/trips")


def load_route_owners():
    if not ROUTE_OWNERS_PY.is_file():
        pytest.fail(f"{ROUTE_OWNERS_PY.relative_to(REPO)} does not exist yet (D6 route-owner catalog)")
    if not (SHARED / "python").is_dir():
        pytest.fail("shared/ submodule not initialised: run make init")
    spec = importlib.util.spec_from_file_location("route_owners_under_test", ROUTE_OWNERS_PY)
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:  # noqa: BLE001 - any import failure is a red test, not a collection error
        pytest.fail(f"route_owners.py does not import: {type(exc).__name__}: {exc}")
    return module


def load_route_catalog():
    if not (SHARED / "python").is_dir():
        pytest.fail("shared/ submodule not initialised: run make init")
    try:
        return importlib.import_module("cms_platform_runtime.route_catalog")
    except ImportError as exc:
        pytest.fail(f"shared/python/cms_platform_runtime/route_catalog does not import: {exc}")


def load_corpus(ro) -> list:
    """The corpus entries; each ``row`` must be a string naming a template in ``ro.ROUTES``."""
    if not CORPUS_JSON.is_file():
        pytest.fail(f"{CORPUS_JSON.relative_to(REPO)} does not exist yet (D6 request corpus)")
    entries = json.loads(CORPUS_JSON.read_text())
    assert isinstance(entries, list) and entries, "route corpus is empty"
    templates = {r.template for r in ro.ROUTES}
    for entry in entries:
        assert isinstance(entry, dict) and set(entry) >= {"method", "path", "row"}, entry
        assert isinstance(entry["row"], str) and entry["row"] in templates, f"row is not a ROUTES template: {entry}"
    return entries


def tagged_row(ro, entry):
    """The ``ROUTES`` row an entry is tagged with: same template and the entry's method in the row's methods."""
    method = entry["method"].upper()
    rows = [r for r in ro.ROUTES if r.template == entry["row"] and method in r.methods]
    assert len(rows) == 1, f"{entry}: {len(rows)} rows match (template, method)"
    return rows[0]


def _segments(template: str) -> list:
    return [s for s in template.strip("/").split("/") if s]


def _is_param(segment: str) -> bool:
    return segment.startswith("{") and segment.endswith("}")


def _same_template(row_template: str, prefix: str) -> bool:
    """True when ``row_template`` equals ``prefix``, a placeholder matching any placeholder."""
    row, want = _segments(row_template), _segments(prefix)
    if len(row) != len(want):
        return False
    for got, expected in zip(row, want):
        if _is_param(expected) or _is_param(got):
            if not (_is_param(expected) and _is_param(got)):
                return False
        elif got != expected:
            return False
    return True


# --- catalog and corpus -------------------------------------------------------------------------------------------


def test_every_corpus_entry_resolves_to_its_tagged_row():
    ro = load_route_owners()
    wrong = []
    for entry in load_corpus(ro):
        expected = tagged_row(ro, entry)
        got = ro.owner_of(entry["method"], entry["path"])
        if got != expected:
            wrong.append(f"{entry['method']} {entry['path']}: expected {expected}, got {got}")
    assert not wrong, "corpus entries resolve to the wrong row:\n" + "\n".join(wrong)


def test_every_row_has_a_corpus_entry():
    ro = load_route_owners()
    tagged = {(e["row"], e["method"].upper()) for e in load_corpus(ro)}
    missing = [f"{sorted(r.methods)} {r.template}" for r in ro.ROUTES
               if not any((r.template, m) in tagged for m in r.methods)]
    assert not missing, "rows with no corpus entry:\n" + "\n".join(missing)


def test_rows_are_well_formed():
    ro = load_route_owners()
    assert ro.ROUTES, "ROUTES is empty"
    for row in ro.ROUTES:
        assert row.owner in {"platform", "fleet"}, row
        assert row.methods, f"{row.template}: empty methods (no all-methods row)"


def test_every_inventory_prefix_is_matched_by_a_row():
    ro = load_route_owners()
    templates = [r.template for r in ro.ROUTES]
    uncovered = [p for p in INVENTORY_PREFIXES if not any(_same_template(t, p) for t in templates)]
    assert not uncovered, "inventory § 3 prefixes with no row:\n" + "\n".join(uncovered)


def test_the_cms_catalog_is_unambiguous_over_the_corpus():
    ro = load_route_owners()
    rc = load_route_catalog()
    corpus = [(e["method"], e["path"]) for e in load_corpus(ro)]
    rc.check_unambiguous(ro.ROUTES, corpus)


def test_two_rows_with_the_same_score_raise_ambiguous_route():
    rc = load_route_catalog()
    # Same literal count (4) and same template length: a request for /api/v1/things/x/x matches both.
    rows = (
        rc.RouteOwner(template="/api/v1/things/{id}/x", owner="platform", methods=frozenset({"GET"})),
        rc.RouteOwner(template="/api/v1/things/x/{id}", owner="fleet", methods=frozenset({"GET"})),
    )
    # At run time a tie answers None (the handler then 404s: fail closed); the catalog test raises.
    assert rc.owner_of("GET", "/api/v1/things/x/x", rows) is None
    with pytest.raises(rc.AmbiguousRoute):
        rc.check_unambiguous(rows, [("GET", "/api/v1/things/x/x")])


def test_more_literal_segments_win_over_a_placeholder_row():
    rc = load_route_catalog()
    literal = rc.RouteOwner(template="/api/v1/vehicles/locations", owner="fleet", methods=frozenset({"GET"}))
    param = rc.RouteOwner(template="/api/v1/vehicles/{id}", owner="platform", methods=frozenset({"GET"}))
    assert rc.owner_of("GET", "/api/v1/vehicles/locations", (param, literal)) == literal
    assert rc.owner_of("GET", "/api/v1/vehicles/MRSYN00000000001", (param, literal)) == param
    assert rc.owner_of("POST", "/api/v1/vehicles/MRSYN00000000001", (param, literal)) is None


def _direct_rows(rc):
    return (
        rc.RouteOwner(template="/api/v1/vehicles", owner="platform", methods=frozenset({"GET"})),
        rc.RouteOwner(template="/api/v1/vehicles/{id}", owner="platform", methods=frozenset({"GET"})),
        rc.RouteOwner(template="/api/v1/vehicles/{id}/trips", owner="fleet", methods=frozenset({"GET"})),
    )


@pytest.mark.parametrize("path", [
    pytest.param("/api/v1/vehicles/MRSYN00000000001/trips/extra", id="one-segment-longer-than-every-row"),
    pytest.param("/api/v1", id="one-segment-shorter-than-every-row"),
    pytest.param("/api/v1/vehicles//trips", id="empty-segment-for-a-placeholder"),
    pytest.param("/api/v1//vehicles", id="empty-segment-between-literals"),
    pytest.param("/api/v1/vehicles/", id="trailing-slash"),
    pytest.param("/api/v1/vehicles/MRSYN00000000001/", id="trailing-slash-after-placeholder"),
    pytest.param("/api/v1/vehicles/MRSYN00000000001/tripsx", id="partial-literal"),
])
def test_owner_of_has_no_partial_match_fallback(path):
    rc = load_route_catalog()
    rows = _direct_rows(rc)
    # Each path shares a prefix with an earlier row; a matcher that falls back to the first partial match answers it.
    assert rc.owner_of("GET", path, rows) is None
    assert rc.owner_of("GET", path, tuple(reversed(rows))) is None


def test_owner_of_matches_whole_paths_exactly():
    rc = load_route_catalog()
    rows = _direct_rows(rc)
    assert rc.owner_of("GET", "/api/v1/vehicles", rows) == rows[0]
    assert rc.owner_of("GET", "/api/v1/vehicles/MRSYN00000000001", rows) == rows[1]
    assert rc.owner_of("GET", "/api/v1/vehicles/MRSYN00000000001/trips", rows) == rows[2]


# --- handler: ROUTE_OWNER gate ------------------------------------------------------------------------------------


class _RecordingResource:
    """Stands in for ``index.dynamodb``: records every table touched, returns nothing."""

    def __init__(self):
        self.calls = []

    def Table(self, name):  # noqa: N802 - boto3 name
        resource = self

        class _Table:
            def __getattr__(self, op):
                def _call(*args, **kwargs):
                    resource.calls.append((name, op))
                    return {"Items": [], "Count": 0}

                return _call

        return _Table()


@pytest.fixture
def main_api(monkeypatch):
    for key, value in {
        "AWS_REGION": "us-west-2",
        "AWS_DEFAULT_REGION": "us-west-2",
        "AWS_ACCESS_KEY_ID": "testing",
        "AWS_SECRET_ACCESS_KEY": "testing",
        "AWS_ENDPOINT_URL": "http://127.0.0.1:9",  # any real AWS call fails fast instead of reaching an account
        "REDIS_ENDPOINT": "",
        "DEPLOYMENT_STAGE": "test",
        "VEHICLES_TABLE_NAME": "test-vehicles",
        "FLEETS_TABLE_NAME": "test-fleets",
        "SAFETY_EVENTS_TABLE_NAME": "test-safety-events",
        "DASHBOARD_METRICS_CACHE_TABLE": "test-dashboard-metrics",
        "DRIVERS_TABLE_NAME": "test-drivers",
        "SERVICE_HISTORY_TABLE_NAME": "test-service-history",
    }.items():
        monkeypatch.setenv(key, value)
    monkeypatch.syspath_prepend(str(MAIN_API))
    _drop_shadowing_modules(monkeypatch)
    try:
        index = importlib.import_module("index")
    except Exception as exc:  # noqa: BLE001
        pytest.fail(f"main_api/index.py does not import: {type(exc).__name__}: {exc}")
    if not callable(getattr(index, "handler", None)):
        pytest.fail("main_api/index.py has no handler()")
    resource = _RecordingResource()
    monkeypatch.setattr(index, "dynamodb", resource, raising=False)
    return index, resource


def _event(method: str, path: str, groups: str = "platform-admin") -> dict:
    return {
        "httpMethod": method,
        "path": path,
        "headers": {},
        "queryStringParameters": None,
        "pathParameters": None,
        "body": None,
        "requestContext": {"authorizer": {"claims": {"cognito:groups": groups, "email": "syn@example.com"}}},
    }


@pytest.mark.parametrize("request_", [FLEET_REQUEST, FLEET_VEHICLE_REQUEST], ids=["fleets", "vehicle-trips"])
def test_platform_deployment_answers_404_on_a_fleet_route_before_any_handler(main_api, monkeypatch, request_):
    index, resource = main_api
    load_route_owners()  # the gate is defined by the catalog
    monkeypatch.setenv("ROUTE_OWNER", "platform")
    response = index.handler(_event(*request_), None)
    assert response.get("statusCode") == 404, response
    assert resource.calls == [], f"tables read before the owner check: {resource.calls}"


def test_platform_deployment_answers_404_on_an_unknown_route(main_api, monkeypatch):
    index, resource = main_api
    load_route_owners()
    monkeypatch.setenv("ROUTE_OWNER", "platform")
    response = index.handler(_event("GET", "/api/v1/no-such-route-syn"), None)
    assert response.get("statusCode") == 404, response
    assert resource.calls == [], f"tables read before the owner check: {resource.calls}"


def test_unknown_route_under_a_vehicle_answers_404_before_the_vin_lookup(main_api, monkeypatch):
    """An unknown path under ``/vehicles/{id}`` would otherwise reach the VIN resolver, which reads the table."""
    index, resource = main_api
    load_route_owners()
    monkeypatch.setenv("ROUTE_OWNER", "fleet,platform")
    response = index.handler(_event("GET", "/api/v1/vehicles/MRSYN00000000001/no-such-route-syn"), None)
    assert response.get("statusCode") == 404, response
    assert resource.calls == [], f"tables read before the owner check: {resource.calls}"


@pytest.mark.parametrize("owners,request_,allowed", [
    ("fleet,platform", ("GET", "/api/v1/no-such-route-syn"), False),
    ("fleet,platform", PLATFORM_REQUEST, True),
    ("fleet,platform", FLEET_REQUEST, True),
    ("platform", FLEET_REQUEST, False),
    ("fleet", PLATFORM_REQUEST, False),
    ("platform,platform", PLATFORM_REQUEST, False),
    (None, ("GET", "/api/v1/no-such-route-syn"), True),  # unset: every route, as before the split
])
def test_route_owner_gate(main_api, monkeypatch, owners, request_, allowed):
    index, _ = main_api
    if owners is None:
        monkeypatch.delenv("ROUTE_OWNER", raising=False)
    else:
        monkeypatch.setenv("ROUTE_OWNER", owners)
    assert index._route_owner_allows(*request_) is allowed


# A set but malformed ROUTE_OWNER fails closed on every route, including platform rows: an empty string is not
# "unset", and owner names are exact (lower case, comma-separated, no spaces, known owners only).
BAD_ROUTE_OWNERS = ["", " ", "Platform", "fleet, platform", "platform,", "all", "*"]


@pytest.mark.parametrize("value", BAD_ROUTE_OWNERS, ids=[repr(v) for v in BAD_ROUTE_OWNERS])
@pytest.mark.parametrize("request_", [PLATFORM_REQUEST, FLEET_REQUEST], ids=["signal-catalog", "fleets"])
def test_malformed_route_owner_answers_404_on_every_route(main_api, monkeypatch, value, request_):
    index, resource = main_api
    load_route_owners()
    monkeypatch.setenv("ROUTE_OWNER", value)
    response = index.handler(_event(*request_), None)
    assert response.get("statusCode") == 404, response
    assert resource.calls == [], f"tables read before the owner check: {resource.calls}"


@pytest.mark.parametrize("request_", [PLATFORM_REQUEST], ids=["signal-catalog"])
def test_governed_platform_row_answers_the_same_on_both_deployments(main_api, monkeypatch, request_):
    index, _ = main_api
    ro = load_route_owners()
    row = ro.owner_of(*request_)
    assert row is not None and row.owner == "platform", f"{request_}: not a platform row ({row})"
    answers = {}
    for owner_set in ("platform", "fleet,platform"):
        monkeypatch.setenv("ROUTE_OWNER", owner_set)
        response = index.handler(_event(*request_, groups="fleet-guest"), None)
        answers[owner_set] = (response.get("statusCode"), response.get("body"))
    assert answers["platform"][0] != 404, "platform deployment refused its own row"
    assert answers["platform"] == answers["fleet,platform"], answers


# --- CDK side -----------------------------------------------------------------------------------------------------
#
# D6: the same main_api bundle deploys twice, once with ROUTE_OWNER=platform and once with ROUTE_OWNER=fleet,platform.
# The two functions may differ only in ROUTE_OWNER; a governed platform row then answers the same on both. Each
# function is described as {"logical_id", "environment": {name: value}, "statements": [IAM statements on its role]}.

ROUTE_OWNER_SETS = {"platform", "fleet,platform"}


def _canonical_statements(statements) -> list:
    return sorted(json.dumps(s, sort_keys=True) for s in statements)


def assert_main_api_pair(functions) -> None:
    """Fail unless ``functions`` are exactly two main_api deployments that differ only in ``ROUTE_OWNER``."""
    assert len(functions) == 2, f"expected exactly two main_api functions, got {[f['logical_id'] for f in functions]}"
    a, b = functions
    owners = [f["environment"].get("ROUTE_OWNER") for f in functions]
    assert set(owners) == ROUTE_OWNER_SETS, f"ROUTE_OWNER values {owners}, expected one each of {ROUTE_OWNER_SETS}"
    env_a = {k: v for k, v in a["environment"].items() if k != "ROUTE_OWNER"}
    env_b = {k: v for k, v in b["environment"].items() if k != "ROUTE_OWNER"}
    differing = sorted(k for k in set(env_a) | set(env_b) if env_a.get(k) != env_b.get(k))
    assert not differing, f"environment differs apart from ROUTE_OWNER: {differing}"
    stmts_a, stmts_b = _canonical_statements(a["statements"]), _canonical_statements(b["statements"])
    only_a = sorted(set(stmts_a) - set(stmts_b))
    only_b = sorted(set(stmts_b) - set(stmts_a))
    assert stmts_a == stmts_b, (f"IAM statements differ: only {a['logical_id']}: {only_a}; "
                                f"only {b['logical_id']}: {only_b}")


@pytest.fixture
def main_api_functions():
    """The synthesized Lambda functions whose code is the main_api bundle, as ``assert_main_api_pair`` takes them."""
    pytest.fail("G3/G5: synth fixture for the two main_api functions not built")


def test_both_deployed_main_api_functions_differ_only_in_route_owner(main_api_functions):
    assert_main_api_pair(main_api_functions)


def _hand_built_pair():
    env = {"SEGMENTS": "cms-test-sdv-segments", "VEHICLES_TABLE_NAME": "cms-test-vehicles"}
    grant = {"Effect": "Allow", "Action": "dynamodb:GetItem", "Resource": "arn:aws:dynamodb:::table/cms-test-vehicles"}
    logs = {"Effect": "Allow", "Action": "logs:PutLogEvents", "Resource": "*"}
    platform = {"logical_id": "PlatformMainApi", "environment": {**env, "ROUTE_OWNER": "platform"},
                "statements": [grant, logs]}
    fleet = {"logical_id": "FleetMainApi", "environment": {**env, "ROUTE_OWNER": "fleet,platform"},
             "statements": [logs, grant]}
    return platform, fleet


def test_assert_main_api_pair_accepts_an_equal_pair():
    assert_main_api_pair(list(_hand_built_pair()))


@pytest.mark.parametrize("break_", ["segments-env", "missing-grant", "same-route-owner", "one-function",
                                    "missing-env-var"])
def test_assert_main_api_pair_refuses_a_differing_pair(break_):
    platform, fleet = _hand_built_pair()
    functions = [platform, fleet]
    if break_ == "segments-env":
        fleet["environment"]["SEGMENTS"] = "cms-test-sdv-segments-other"
    elif break_ == "missing-grant":
        fleet["statements"] = fleet["statements"][:1]
    elif break_ == "same-route-owner":
        fleet["environment"]["ROUTE_OWNER"] = "platform"
    elif break_ == "one-function":
        functions = [platform]
    elif break_ == "missing-env-var":
        del fleet["environment"]["SEGMENTS"]
    with pytest.raises(AssertionError):
        assert_main_api_pair(functions)
