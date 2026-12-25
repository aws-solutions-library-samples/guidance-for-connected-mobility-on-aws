# SPDX-License-Identifier: Apache-2.0
"""Tests for the data-processing Lambda's /state-templates hook (T3.3a).

What this file tests
--------------------
* Route dispatch: GET /state-templates and /state-templates/{name} reach
  state_templates_api.handle with a correctly-wired Deps.
* Fleet-viewer can list templates (GET → 200) but gets 403 on PUT.
* _caller_fleet_ids_for_state_templates returns None for admin/connected-services
  and the caller's own frozenset for fleet-operator and fleet-viewer.
* _build_state_template_deps raises when env vars are absent.

Mutants verified before commit (each edit-and-revert, recorded in hand-back):
  MH1: caller_fleet_ids returns None for a fleet-viewer
       → test_fleet_viewer_caller_fleet_ids_returns_own_set FAIL
  MH2: grant widened to '*' in the CDK stack
       → test_lks_state_templates_no_wildcard_resource FAIL (in stack test file)

Run:
  env -u AWS_PROFILE -u AWS_SESSION_TOKEN \\
      AWS_ACCESS_KEY_ID=x AWS_SECRET_ACCESS_KEY=x AWS_DEFAULT_REGION=us-west-2 \\
      python3 -m pytest -q services/data_processing/tests/test_state_templates_hook.py
"""
from __future__ import annotations

import json
import os
import sys
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# sys.path setup
# ---------------------------------------------------------------------------

_SERVICES = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_LAMBDA = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lambda"))
for _p in (_SERVICES, _LAMBDA):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# ---------------------------------------------------------------------------
# Import the module under test with dummy env vars
# ---------------------------------------------------------------------------

_ENV = {
    "SIGNAL_CATALOG_TABLE": "test-signal-catalog",
    "DATA_SOURCE_CONFIGS_TABLE": "test-data-sources",
    "MANIFESTS_BUCKET": "test-manifests",
    "STATE_TEMPLATES_TABLE": "test-state-templates",
    "LKS_VEHICLE_STATE_TABLE": "test-lks-vehicle-state",
    "LKS_SETTINGS_JSON": json.dumps({
        "maxSignalsPerTemplate": 500,
        "minPeriodMs": 1000,
        "maxPeriodMs": 86400000,
        "maxTemplatesPerCar": 20,
        "manifestName": "test-manifest",
        "watchMaxSeconds": 3600,
        "checkinStaleSeconds": 360,
    }),
}

with patch.dict(os.environ, _ENV):
    import data_processing_api as api


# ---------------------------------------------------------------------------
# Helpers — fake Cognito event builder
# ---------------------------------------------------------------------------

def _event(method: str, path: str = "/state-templates", groups: list | None = None,
           fleet_ids: str = "", body: dict | None = None) -> dict:
    """Build an API-GW-shaped event."""
    groups = groups or []
    claims: dict[str, Any] = {
        "aud": "cs-portal-client-test", "token_use": "id", "cognito:groups": ",".join(groups),
        "sub": f"test-sub-{method}",
    }
    if fleet_ids:
        claims["custom:fleetIds"] = fleet_ids
    return {
        "httpMethod": method,
        "path": path,
        "requestContext": {"authorizer": {"claims": claims}},
        "body": json.dumps(body) if body is not None else None,
        "queryStringParameters": None,
    }


# ---------------------------------------------------------------------------
# Tests for _caller_fleet_ids_for_state_templates
# ---------------------------------------------------------------------------

class TestCallerFleetIdsForStateTemplates:
    """Unit tests for the new auth helper."""

    def test_platform_admin_returns_none(self):
        """platform-admin → unrestricted (None)."""
        event = _event("GET", groups=["platform-admin"])
        result = api._caller_fleet_ids_for_state_templates(event)
        assert result is None

    def test_connected_services_returns_none(self):
        """connected-services → unrestricted (None)."""
        event = _event("GET", groups=["connected-services"])
        result = api._caller_fleet_ids_for_state_templates(event)
        assert result is None

    def test_fleet_operator_returns_own_fleet_set(self):
        """fleet-operator with valid custom:fleetIds → their frozenset."""
        event = _event("GET", groups=["fleet-operator"], fleet_ids="fleet-a")
        result = api._caller_fleet_ids_for_state_templates(event)
        assert result == frozenset({"fleet-a"})

    def test_fleet_operator_multi_fleet(self):
        """fleet-operator with two fleets → frozenset of both."""
        event = _event("GET", groups=["fleet-operator"], fleet_ids="fleet-a,fleet-b")
        result = api._caller_fleet_ids_for_state_templates(event)
        assert result == frozenset({"fleet-a", "fleet-b"})

    def test_fleet_viewer_caller_fleet_ids_returns_own_set(self):
        """MH1 guard: fleet-viewer → their own fleet set, NOT None.

        If this returns None a fleet-viewer would see every template from every
        tenant, violating the ownership model.
        """
        event = _event("GET", groups=["fleet-viewer"], fleet_ids="fleet-a")
        result = api._caller_fleet_ids_for_state_templates(event)
        # Must NOT be None (which would be unrestricted).
        assert result is not None, (
            "MH1: fleet-viewer must get their own fleet set, not unrestricted (None)"
        )
        assert result == frozenset({"fleet-a"})

    def test_fleet_viewer_no_fleet_ids_raises(self):
        """fleet-viewer with no custom:fleetIds → _Unauthorized."""
        event = _event("GET", groups=["fleet-viewer"])  # no fleet_ids
        with pytest.raises(api._Unauthorized):
            api._caller_fleet_ids_for_state_templates(event)

    def test_fleet_operator_no_fleet_ids_raises(self):
        """fleet-operator with no custom:fleetIds → _Unauthorized."""
        event = _event("GET", groups=["fleet-operator"])  # no fleet_ids
        with pytest.raises(api._Unauthorized):
            api._caller_fleet_ids_for_state_templates(event)

    def test_no_qualifying_group_raises(self):
        """Unknown group → _Unauthorized."""
        event = _event("GET", groups=["unknown-group"])
        with pytest.raises(api._Unauthorized):
            api._caller_fleet_ids_for_state_templates(event)

    def test_no_groups_raises(self):
        """No groups → _Unauthorized."""
        event = _event("GET", groups=[])
        with pytest.raises(api._Unauthorized):
            api._caller_fleet_ids_for_state_templates(event)


# ---------------------------------------------------------------------------
# Tests for _build_state_template_deps
# ---------------------------------------------------------------------------

class TestBuildStateTemplateDeps:
    """Tests for the Deps factory."""

    def test_build_deps_with_tables_set(self):
        """When DDB table objects are non-None, _build_state_template_deps returns a Deps."""
        import state_templates_api as _sta
        # The module may have been imported without LKS env vars by another test
        # file, leaving _state_templates_ddb=None. Patch them in for this test.
        fake_st = _FakeTable("test-state-templates")
        fake_vs = _FakeTable("test-lks-vehicle-state")
        with (patch.object(api, "_state_templates_ddb", fake_st),
              patch.object(api, "_lks_vehicle_state_ddb", fake_vs)):
            deps = api._build_state_template_deps()
        assert isinstance(deps, _sta.Deps)

    def test_deps_settings_populated(self):
        """Deps.settings contains the LKS config values."""
        fake_st = _FakeTable("test-state-templates")
        fake_vs = _FakeTable("test-lks-vehicle-state")
        with (patch.object(api, "_state_templates_ddb", fake_st),
              patch.object(api, "_lks_vehicle_state_ddb", fake_vs),
              patch.object(api, "_LKS_SETTINGS", {
                  "maxSignalsPerTemplate": 500,
                  "minPeriodMs": 1000,
              })):
            deps = api._build_state_template_deps()
        assert deps.settings.get("maxSignalsPerTemplate") == 500
        assert deps.settings.get("minPeriodMs") == 1000

    def test_deps_unauthorized_is_internal_class(self):
        """Deps.Unauthorized is the module-level _Unauthorized class."""
        fake_st = _FakeTable("test-state-templates")
        fake_vs = _FakeTable("test-lks-vehicle-state")
        with (patch.object(api, "_state_templates_ddb", fake_st),
              patch.object(api, "_lks_vehicle_state_ddb", fake_vs)):
            deps = api._build_state_template_deps()
        assert deps.Unauthorized is api._Unauthorized

    def test_build_deps_raises_when_tables_absent(self):
        """Without the LKS table objects, _build_state_template_deps raises RuntimeError."""
        with (patch.object(api, "_state_templates_ddb", None),
              patch.object(api, "_lks_vehicle_state_ddb", None)):
            with pytest.raises(RuntimeError, match="STATE_TEMPLATES_TABLE"):
                api._build_state_template_deps()


# ---------------------------------------------------------------------------
# End-to-end route tests through data_processing_api.handler
# ---------------------------------------------------------------------------

# We use a fake DynamoDB table that returns empty scan results so the API
# can process GETs without real AWS calls.

class _FakeTable:
    """Minimal in-memory DDB Table for route tests."""

    def __init__(self, name: str = "") -> None:
        self._name = name
        self.table_name = name
        self._store: dict = {}

    def scan(self, **kw) -> dict:
        return {"Items": []}

    def query(self, **kw) -> dict:
        return {"Items": []}

    def get_item(self, Key: dict, **kw) -> dict:
        return {}

    def put_item(self, **kw) -> dict:
        return {}

    def update_item(self, **kw) -> dict:
        return {}

    def delete_item(self, **kw) -> dict:
        return {}


def _make_handler_event(method: str, path: str, groups: list,
                         fleet_ids: str = "", body: dict | None = None) -> dict:
    return _event(method, path=path, groups=groups, fleet_ids=fleet_ids, body=body)


class TestStateTemplatesRouteDispatch:
    """Tests that /state-templates requests reach state_templates_api via handler()."""

    def _patched_deps(self, deps_instance) -> Any:
        """Return a context manager that replaces _build_state_template_deps."""
        return patch.object(api, "_build_state_template_deps", return_value=deps_instance)

    def _fake_deps_obj(self, groups: list, fleet_ids: str = "") -> Any:
        """Build a Deps instance with fake tables but real auth helpers wired."""
        import state_templates_api as _sta
        claims: dict[str, Any] = {
            "aud": "cs-portal-client-test", "token_use": "id", "cognito:groups": ",".join(groups),
            "sub": "test-sub",
        }
        if fleet_ids:
            claims["custom:fleetIds"] = fleet_ids

        def _make_event_for_caller(ev):
            return ev  # pass-through

        def _require_access(ev):
            method = (ev.get("httpMethod") or "GET").upper()
            write_groups = {"platform-admin", "fleet-operator", "connected-services"}
            read_groups = write_groups | {"fleet-viewer"}
            evgroups = set(ev.get("requestContext", {}).get(
                "authorizer", {}).get("claims", {}).get("cognito:groups", "").split(","))
            if method == "GET":
                if not (evgroups & read_groups):
                    raise api._Unauthorized("no read group")
            else:
                if not (evgroups & write_groups):
                    raise api._Unauthorized("no write group")
            return "test-sub"

        return _sta.Deps(
            require_access=_require_access,
            derive_owner=lambda ev: "oem",
            caller_fleet_ids=api._caller_fleet_ids_for_state_templates,
            is_platform_admin=lambda ev: "platform-admin" in set(
                (ev.get("requestContext", {}).get("authorizer", {})
                 .get("claims", {}).get("cognito:groups", "")).split(",")
            ),
            lookup_vin_fleet=lambda vin: None,
            lookup_vin_vehicle_id=lambda vin: None,
            templates_table=_FakeTable("test-state-templates"),
            vehicle_state_table=_FakeTable("test-lks-vehicle-state"),
            catalog_table=_FakeTable("test-signal-catalog"),
            decoder_table=_FakeTable("test-decoder"),
            settings=api._LKS_SETTINGS,
            now_ms=lambda: 1_700_000_000_000,
            response=lambda status, body: {"statusCode": status, "body": json.dumps(body)},
            Unauthorized=api._Unauthorized,
        )

    def test_list_route_reaches_api(self):
        """GET /state-templates returns 200 (not 404) for a platform-admin."""
        deps = self._fake_deps_obj(groups=["platform-admin"])
        with patch.object(api, "_build_state_template_deps", return_value=deps):
            ev = _make_handler_event("GET", "/api/v1/state-templates", ["platform-admin"])
            resp = api.handler(ev, None)
        assert resp["statusCode"] == 200

    def test_handler_returns_404_for_unknown_path(self):
        """Non-state-templates path → not intercepted by the LKS hook."""
        ev = _make_handler_event("GET", "/api/v1/unknown-path", ["platform-admin"])
        with patch.dict(os.environ, _ENV):
            resp = api.handler(ev, None)
        assert resp["statusCode"] == 404

    def test_state_templates_path_not_treated_as_404(self):
        """The /state-templates path must NOT return 404 (routing is wired)."""
        deps = self._fake_deps_obj(groups=["platform-admin"])
        with patch.object(api, "_build_state_template_deps", return_value=deps):
            ev = _make_handler_event("GET", "/state-templates", ["platform-admin"])
            resp = api.handler(ev, None)
        assert resp["statusCode"] != 404, (
            "/state-templates must be routed, not fall through to 404"
        )

    def test_lks_tables_absent_returns_500(self):
        """When LKS table objects are None, _handle_state_templates returns 500."""
        with (patch.object(api, "_state_templates_ddb", None),
              patch.object(api, "_lks_vehicle_state_ddb", None)):
            ev = _make_handler_event("GET", "/state-templates", ["platform-admin"])
            resp = api.handler(ev, None)
            assert resp["statusCode"] == 500


# ---------------------------------------------------------------------------
# Real Deps wiring and route order (architect fix after T3.3a)
# ---------------------------------------------------------------------------

class TestRealDepsAndRouteOrder:
    """Through handler() with the real _build_state_template_deps (fake tables only).

    Mutants:
      R1: the /state-templates branch moved back below '/signals' and '/campaigns'
          → test_template_named_like_another_route_reaches_templates fails (the
          signals/campaigns handler answers instead).
      R2: require_access wired to a read-only check → test_real_deps_viewer_put_403 fails.
    """

    @pytest.fixture(autouse=True)
    def _tables(self):
        with patch.object(api, "_state_templates_ddb", _FakeTable("t")), \
             patch.object(api, "_lks_vehicle_state_ddb", _FakeTable("v")):
            yield

    @pytest.mark.parametrize("name", ["signals", "campaigns", "manifests", "data-sources"])
    def test_template_named_like_another_route_reaches_templates(self, name):
        import state_templates_api as _sta
        seen = []

        def _record(event, deps):
            seen.append(event.get("path"))
            return {"statusCode": 299, "body": "{}"}

        with patch.object(_sta, "handle", side_effect=_record):
            ev = _make_handler_event("GET", f"/api/v1/state-templates/{name}", ["platform-admin"])
            resp = api.handler(ev, None)
        assert seen == [f"/api/v1/state-templates/{name}"], (
            f"/state-templates/{name} must reach state_templates_api, not another route"
        )
        assert resp["statusCode"] == 299

    def test_real_deps_viewer_list_200(self):
        ev = _make_handler_event("GET", "/api/v1/state-templates", ["fleet-viewer"],
                                 fleet_ids="fleet-a")
        assert api.handler(ev, None)["statusCode"] == 200

    def test_real_deps_viewer_put_403(self):
        ev = _make_handler_event("PUT", "/api/v1/state-templates/x", ["fleet-viewer"],
                                 fleet_ids="fleet-a", body={"description": "d"})
        assert api.handler(ev, None)["statusCode"] == 403


# ---------------------------------------------------------------------------
# Real _build_state_template_deps wiring tests (B-C1: N-A through N-D)
# ---------------------------------------------------------------------------

class _SeededTable:
    """In-memory DDB Table seeded with real items for C1 wiring tests.

    Implements the subset of the boto3 Table interface that
    state_templates_store uses: scan, query, get_item, put_item, update_item,
    delete_item.
    """

    def __init__(self, name: str = "", items: list | None = None) -> None:
        self.table_name = name
        # Key: (pk_value, sk_value)
        self._store: dict[tuple, dict] = {}
        for item in (items or []):
            # templates table uses TEMPLATES_PK / TEMPLATES_SK ("pk" / "sk")
            # vehicle-state table uses STATE_PK / STATE_SK ("vin" / "sk")
            pk = item.get("pk", item.get("vin", ""))
            sk = item.get("sk", "")
            self._store[(pk, sk)] = dict(item)

    def scan(self, **kw) -> dict:
        """Return all items (FilterExpression not applied — caller filters)."""
        return {"Items": list(self._store.values())}

    def query(self, **kw) -> dict:
        """Minimal begins_with query on (pk, sk) used by list_assignments."""
        vals = kw.get("ExpressionAttributeValues", {})
        # list_assignments passes :pk and :skp
        pk_val = vals.get(":pk", "")
        sk_prefix = vals.get(":skp", "")
        result = []
        for (pk, sk), item in self._store.items():
            if pk == pk_val and (not sk_prefix or sk.startswith(sk_prefix)):
                result.append(item)
        return {"Items": result}

    def get_item(self, Key: dict, **kw) -> dict:
        pk = Key.get("pk", Key.get("vin", ""))
        sk = Key.get("sk", "")
        item = self._store.get((pk, sk))
        return {"Item": dict(item)} if item else {}

    def put_item(self, Item: dict | None = None, **kw) -> dict:
        if not Item:
            return {}
        pk = Item.get("pk", Item.get("vin", ""))
        sk = Item.get("sk", "")
        # Mimic attribute_not_exists(pk) conditional put
        if kw.get("ConditionExpression") is not None and (pk, sk) in self._store:
            from botocore.exceptions import ClientError
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException",
                           "Message": "Condition failed"}},
                "PutItem",
            )
        self._store[(pk, sk)] = dict(Item)
        return {}

    def update_item(self, Key: dict | None = None, **kw) -> dict:
        if Key:
            pk = Key.get("pk", Key.get("vin", ""))
            sk = Key.get("sk", "")
            if (pk, sk) in self._store:
                # For tests, mark item as updated without fully parsing the expr.
                self._store[(pk, sk)] = dict(self._store[(pk, sk)])
        return {}

    def delete_item(self, Key: dict | None = None, **kw) -> dict:
        if Key:
            pk = Key.get("pk", Key.get("vin", ""))
            sk = Key.get("sk", "")
            self._store.pop((pk, sk), None)
        return {}

    def stored_item(self, pk: str, sk: str) -> dict | None:
        """Test helper: return the stored item dict or None."""
        return self._store.get((pk, sk))


def _make_def_item(name: str, owner: str, built_in: bool = False) -> dict:
    """Build a minimal TEMPLATE#/DEF item for seeding."""
    from decimal import Decimal
    return {
        "pk": f"TEMPLATE#{name}",
        "sk": "DEF",
        "name": name,
        "owner": owner,
        "builtIn": built_in,
        "signalIds": [Decimal(100)],
        "createdAt": "2026-01-01T00:00:00+00:00",
        "updatedAt": "2026-01-01T00:00:00+00:00",
        "contentUpdatedAt": "2026-01-01T00:00:00+00:00",
    }


def _make_catalog_item(signal_id: int, data_type: str = "float") -> dict:
    """Build a catalog item for seeding the signal catalog table."""
    return {"signal_id": signal_id, "data_type": data_type, "signal_name": "test"}


class TestRealDepsWiringC1:
    """Tests that catch N-A through N-D mutants in _build_state_template_deps.

    Each test calls api.handler() through the REAL _build_state_template_deps
    (not patched away) with injected fake tables seeded with known data, then
    asserts the result.  Patching _build_state_template_deps itself would miss
    any N-A..N-D mutation inside the function.

    Mutants caught:
      N-A   caller_fleet_ids=_campaign_read_scope      → test_viewer_sees_only_own_fleet FAIL
      N-A2  caller_fleet_ids=lambda e: None            → test_viewer_sees_only_own_fleet FAIL
      N-B   is_platform_admin=lambda e: True           → test_fleet_operator_cannot_put_builtin FAIL
      N-C   derive_owner=lambda e: 'oem'               → test_post_stores_fleet_owner FAIL
      N-D   lookup_vin_fleet / lookup_vin_vehicle_id   → test_assign_resolves_vin_fleet FAIL
            swapped
    """

    @pytest.fixture(autouse=True)
    def _lks_settings_patch(self):
        """Patch _LKS_SETTINGS to avoid manifest-name lookups in POST."""
        settings = {
            "maxSignalsPerTemplate": 500,
            "minPeriodMs": 1000,
            "maxPeriodMs": 86_400_000,
            "maxTemplatesPerCar": 20,
            "watchMaxSeconds": 3600,
            "checkinStaleSeconds": 360,
            # No manifestName → manifest check skipped, simplifying catalog setup.
        }
        with patch.object(api, "_LKS_SETTINGS", settings):
            yield

    @pytest.fixture()
    def fleet_a_tpl(self):
        return _make_def_item("tpl-fleet-a", owner="fleet:fleet-a")

    @pytest.fixture()
    def fleet_b_tpl(self):
        return _make_def_item("tpl-fleet-b", owner="fleet:fleet-b")

    @pytest.fixture()
    def oem_tpl(self):
        return _make_def_item("tpl-oem", owner="oem")

    @pytest.fixture()
    def builtin_tpl(self):
        return _make_def_item("tpl-builtin", owner="oem", built_in=True)

    def test_viewer_sees_only_own_fleet(
        self, fleet_a_tpl, fleet_b_tpl, oem_tpl, builtin_tpl
    ):
        """N-A/N-A2 guard: fleet-viewer only sees their fleet, oem, and built-in templates.

        Seeds four templates: fleet-a, fleet-b, oem, built-in.
        A fleet-a viewer must NOT see the fleet-b template.

        N-A  (caller_fleet_ids=_campaign_read_scope): _campaign_read_scope returns None for
             fleet-viewer, so the viewer would see ALL templates → both fleet-b names appear → FAIL.
        N-A2 (caller_fleet_ids=lambda e: None): same effect → FAIL.
        """
        st_table = _SeededTable("st", items=[fleet_a_tpl, fleet_b_tpl, oem_tpl, builtin_tpl])
        vs_table = _SeededTable("vs")

        with (patch.object(api, "_state_templates_ddb", st_table),
              patch.object(api, "_lks_vehicle_state_ddb", vs_table)):
            ev = _make_handler_event(
                "GET", "/api/v1/state-templates",
                ["fleet-viewer"], fleet_ids="fleet-a",
            )
            resp = api.handler(ev, None)

        assert resp["statusCode"] == 200, f"expected 200, got {resp}"
        body = json.loads(resp["body"])
        names = {t["name"] for t in body["templates"]}

        # Must see fleet-a, oem, built-in:
        assert "tpl-fleet-a" in names, (
            "N-A/N-A2: fleet-a viewer must see own-fleet template"
        )
        assert "tpl-oem" in names, "N-A/N-A2: fleet-a viewer must see oem template"
        assert "tpl-builtin" in names, (
            "N-A/N-A2: fleet-a viewer must see built-in template"
        )
        # Must NOT see fleet-b:
        assert "tpl-fleet-b" not in names, (
            "N-A/N-A2: fleet-a viewer must NOT see fleet-b template; "
            f"got names={names!r}"
        )

    def test_fleet_operator_cannot_put_builtin(self, builtin_tpl):
        """N-B guard: fleet-operator PUT on a built-in → 403.

        N-B (is_platform_admin=lambda e: True): any writer becomes admin, so the
        built-in check is bypassed and the PUT would proceed → response is not 403 → FAIL.
        """
        st_table = _SeededTable("st", items=[builtin_tpl])
        vs_table = _SeededTable("vs")

        with (patch.object(api, "_state_templates_ddb", st_table),
              patch.object(api, "_lks_vehicle_state_ddb", vs_table)):
            ev = _make_handler_event(
                "PUT", "/api/v1/state-templates/tpl-builtin",
                ["fleet-operator"], fleet_ids="fleet-a",
                body={"description": "attempt to modify built-in"},
            )
            resp = api.handler(ev, None)

        assert resp["statusCode"] == 403, (
            f"N-B: fleet-operator must NOT modify built-in; got {resp}"
        )

    def test_post_stores_fleet_owner(self):
        """N-C guard: POST as fleet-operator stores owner = 'fleet:fleet-a'.

        N-C (derive_owner=lambda e: 'oem'): every new template gets owner='oem'
        regardless of caller → GET returns a template owned by 'oem' → FAIL.
        """
        st_table = _SeededTable("st")
        vs_table = _SeededTable("vs")
        # Catalog with signal 100 so validate_template passes
        cat_table = _SeededTable("cat", items=[_make_catalog_item(100)])
        # Decoder and model tables empty: no ACTIVE model, nothing to warn about
        dec_table = _SeededTable("dec")
        model_table = _SeededTable("models")

        with (patch.object(api, "_state_templates_ddb", st_table),
              patch.object(api, "_lks_vehicle_state_ddb", vs_table),
              patch.object(api, "signal_catalog_table", cat_table),
              patch.object(api, "decoder_table", dec_table),
              patch.object(api, "model_manifest_table", model_table)):
            ev = _make_handler_event(
                "POST", "/api/v1/state-templates",
                ["fleet-operator"], fleet_ids="fleet-a",
                body={"name": "new-tpl", "signalIds": [100]},
            )
            resp = api.handler(ev, None)

        assert resp["statusCode"] == 201, (
            f"N-C: POST should succeed for fleet-operator; got {resp}"
        )
        body = json.loads(resp["body"])
        assert body["template"]["owner"] == "fleet:fleet-a", (
            f"N-C: template owner must be 'fleet:fleet-a'; got {body['template'].get('owner')!r}"
        )

    def test_assign_resolves_vin_fleet(self, fleet_a_tpl):
        """N-D guard: fleet-operator assign → lookup_vin_fleet/vehicle_id used correctly.

        N-D (functions swapped in _build_state_template_deps):
          lookup_vin_vehicle_id = _lookup_vin_fleet_id  → returns 'fleet-a' (fleet ID)
          lookup_vin_fleet       = _resolve_vin_to_vehicle_id → returns 'vehicle-a'

        With the swap:
          vehicle_id = 'fleet-a'  (not None → existence check passes)
          fleet_id   = 'vehicle-a' (not in frozenset({'fleet-a'})) → 403

        Without the swap: 201.
        """
        st_table = _SeededTable("st", items=[fleet_a_tpl])
        vs_table = _SeededTable("vs")

        with (patch.object(api, "_state_templates_ddb", st_table),
              patch.object(api, "_lks_vehicle_state_ddb", vs_table),
              patch.object(api, "_lookup_vin_fleet_id", return_value="fleet-a"),
              patch.object(api, "_resolve_vin_to_vehicle_id", return_value="vehicle-a")):
            ev = _make_handler_event(
                "POST", "/api/v1/state-templates/tpl-fleet-a/assign",
                ["fleet-operator"], fleet_ids="fleet-a",
                body={"vehicles": ["VIN001"], "strategy": {"periodic": {"periodMs": 5000}}},
            )
            resp = api.handler(ev, None)

        assert resp["statusCode"] in (200, 201), (
            f"N-D: fleet-operator assign to own-fleet VIN must succeed (200/201); "
            f"got {resp} — if 403, lookup functions are swapped"
        )


# ---------------------------------------------------------------------------
# W4: template-route errors must be logged (B-W4)
# ---------------------------------------------------------------------------

class TestStateTemplateErrorLogging:
    """W4 guard: a ClientError during dispatch must produce a log record and correlationId.

    Without the fix, exceptions inside state_templates_api.handle's dispatch try-block
    return a bare 500 with no log — leaving no trace in CloudWatch.
    """

    @pytest.fixture(autouse=True)
    def _tables(self):
        with patch.object(api, "_state_templates_ddb", _FakeTable("t")), \
             patch.object(api, "_lks_vehicle_state_ddb", _FakeTable("v")):
            yield

    def test_client_error_in_dispatch_logs_and_returns_correlation_id(self, caplog):
        """When the templates table raises ClientError, the error is logged
        and the response body carries a correlationId field."""
        import logging as _logging
        from botocore.exceptions import ClientError as BotoClientError

        import state_templates_api as _sta

        def _exploding_scan(**kw):
            raise BotoClientError(
                {"Error": {"Code": "ResourceNotFoundException", "Message": "table gone"}},
                "Scan",
            )

        exploding_table = _FakeTable("exploding")
        exploding_table.scan = _exploding_scan  # type: ignore[method-assign]

        with (patch.object(api, "_state_templates_ddb", exploding_table),
              caplog.at_level(_logging.ERROR, logger="state_templates_api")):
            ev = _make_handler_event(
                "GET", "/api/v1/state-templates",
                ["platform-admin"],
            )
            ev["requestContext"]["requestId"] = "test-req-id-123"
            resp = api.handler(ev, None)

        assert resp["statusCode"] == 500
        body = json.loads(resp["body"])
        assert "correlationId" in body, (
            "W4: 500 response from /state-templates must include correlationId; "
            f"got {body}"
        )
        assert body["correlationId"] == "test-req-id-123", (
            "W4-c: body correlationId must equal the requestId 'test-req-id-123'; "
            f"got {body.get('correlationId')!r}"
        )
        assert any("test-req-id-123" in r.message for r in caplog.records), (
            "W4: a log record containing the correlationId must be emitted; "
            f"log records: {[r.message for r in caplog.records]}"
        )

    def test_no_request_id_uses_uuid_not_sub(self, caplog):
        """W1: when requestId is absent two calls get different IDs, neither is the sub.

        Mutant W4-b-like: confirms uuid4 fallback is NOT the caller's Cognito sub.
        """
        import logging as _logging

        with (patch.object(api, "_state_templates_ddb", _FakeTable("t2")),
              patch.object(api, "_lks_vehicle_state_ddb", _FakeTable("v2")),
              caplog.at_level(_logging.ERROR, logger="state_templates_api")):
            # Event without requestId — only authorizer claims present
            ev1 = _make_handler_event("GET", "/api/v1/state-templates", ["platform-admin"])
            # Remove requestId key entirely
            ev1["requestContext"].pop("requestId", None)
            ev1["requestContext"]["authorizer"]["claims"]["sub"] = "sub-value-abc"
            resp1 = api.handler(ev1, None)

            ev2 = _make_handler_event("GET", "/api/v1/state-templates", ["platform-admin"])
            ev2["requestContext"].pop("requestId", None)
            ev2["requestContext"]["authorizer"]["claims"]["sub"] = "sub-value-abc"
            resp2 = api.handler(ev2, None)

        # Both calls must succeed (200 from empty list)
        # We trigger a 500 to get the correlationId in the body — use an exploding table
        from botocore.exceptions import ClientError as BotoClientError

        def _exploding(**kw):
            raise BotoClientError(
                {"Error": {"Code": "ResourceNotFoundException", "Message": "gone"}}, "Scan",
            )

        ex_table = _FakeTable("ex")
        ex_table.scan = _exploding  # type: ignore[method-assign]

        with (patch.object(api, "_state_templates_ddb", ex_table),
              patch.object(api, "_lks_vehicle_state_ddb", _FakeTable("v3")),
              caplog.at_level(_logging.ERROR, logger="state_templates_api")):
            ev3 = _make_handler_event("GET", "/api/v1/state-templates", ["platform-admin"])
            ev3["requestContext"].pop("requestId", None)
            ev3["requestContext"]["authorizer"]["claims"]["sub"] = "test-sub-GET"
            resp3 = api.handler(ev3, None)

            ev4 = _make_handler_event("GET", "/api/v1/state-templates", ["platform-admin"])
            ev4["requestContext"].pop("requestId", None)
            ev4["requestContext"]["authorizer"]["claims"]["sub"] = "test-sub-GET"
            resp4 = api.handler(ev4, None)

        assert resp3["statusCode"] == 500
        assert resp4["statusCode"] == 500
        body3 = json.loads(resp3["body"])
        body4 = json.loads(resp4["body"])
        id3 = body3.get("correlationId", "")
        id4 = body4.get("correlationId", "")

        assert id3 != id4, (
            "W1: without requestId two calls must get different correlationIds (uuid4 fallback); "
            f"both got {id3!r}"
        )
        assert id3 != "test-sub-GET", (
            f"W1: correlationId must not equal the caller's sub; got {id3!r}"
        )
        assert id4 != "test-sub-GET", (
            f"W1: correlationId must not equal the caller's sub; got {id4!r}"
        )

    def test_require_access_runtime_error_is_logged_with_correlation_id(self, caplog):
        """W4-b guard: RuntimeError in require_access must be logged with the correlationId.

        Mutant W4-b: logger.exception call in the require_access except-block removed
        → no log record matching the correlationId → this test FAILS.
        """
        import logging as _logging

        req_id = "test-req-id-456"

        def _exploding_require_access(ev):
            raise RuntimeError("unexpected auth error")

        with (patch.object(api, "_state_templates_ddb", _FakeTable("t5")),
              patch.object(api, "_lks_vehicle_state_ddb", _FakeTable("v5")),
              caplog.at_level(_logging.ERROR, logger="state_templates_api")):
            ev = _make_handler_event("GET", "/api/v1/state-templates", ["platform-admin"])
            ev["requestContext"]["requestId"] = req_id
            # Patch _build_state_template_deps to inject our exploding require_access
            import state_templates_api as _sta

            def _fake_deps_builder():
                import state_templates_api as __sta
                return __sta.Deps(
                    require_access=_exploding_require_access,
                    derive_owner=lambda e: "oem",
                    caller_fleet_ids=lambda e: None,
                    is_platform_admin=lambda e: True,
                    lookup_vin_fleet=lambda vin: None,
                    lookup_vin_vehicle_id=lambda vin: None,
                    templates_table=_FakeTable("t5"),
                    vehicle_state_table=_FakeTable("v5"),
                    catalog_table=_FakeTable("c5"),
                    decoder_table=_FakeTable("d5"),
                    settings=api._LKS_SETTINGS,
                    now_ms=lambda: 0,
                    response=lambda s, b: {"statusCode": s, "body": json.dumps(b)},
                    Unauthorized=api._Unauthorized,
                )

            with patch.object(api, "_build_state_template_deps", side_effect=_fake_deps_builder):
                resp = api.handler(ev, None)

        assert resp["statusCode"] == 500, (
            f"W4-b: RuntimeError in require_access must return 500; got {resp}"
        )
        body = json.loads(resp["body"])
        assert body.get("correlationId") == req_id, (
            f"W4-b: 500 body must carry correlationId={req_id!r}; got {body}"
        )
        assert any(req_id in r.message for r in caplog.records), (
            f"W4-b: a log record containing '{req_id}' must be emitted for RuntimeError "
            f"in require_access; log records: {[r.message for r in caplog.records]}"
        )

    def test_request_context_none_returns_403_not_500(self):
        """W1: requestContext=None must NOT raise AttributeError (→ 500).

        Before the fix, `event.get('requestContext', {}).get('requestId')` would
        raise AttributeError when requestContext is None, causing a 500 instead of
        the expected 403 (no auth claims → Unauthorized).
        """
        with (patch.object(api, "_state_templates_ddb", _FakeTable("t6")),
              patch.object(api, "_lks_vehicle_state_ddb", _FakeTable("v6"))):
            ev = _make_handler_event("GET", "/api/v1/state-templates", ["platform-admin"])
            ev["requestContext"] = None
            resp = api.handler(ev, None)

        assert resp["statusCode"] in (403, 400), (
            f"W1: requestContext=None must yield 403/400, not 500; got {resp['statusCode']}"
        )


# prompt 302: connected-services grants need a CS-portal ID token; claims above carry its aud.
import os as _p302_os  # noqa: E402
from unittest.mock import patch as _p302_patch  # noqa: E402

_CS_PORTAL_ENV = _p302_patch.dict(_p302_os.environ, {'CS_PORTAL_CLIENT_ID': 'cs-portal-client-test'})


def setUpModule():
    _CS_PORTAL_ENV.start()


def tearDownModule():
    _CS_PORTAL_ENV.stop()
