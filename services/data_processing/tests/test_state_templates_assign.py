# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for services/data_processing/lambda/state_templates_assign.py.

Spec: .kiro/specs/2026-12-01-fwe-last-known-state § D4, Design B, tasks T2.1c.

Run:
  env -u AWS_PROFILE -u AWS_SESSION_TOKEN \\
      AWS_ACCESS_KEY_ID=x AWS_SECRET_ACCESS_KEY=x AWS_DEFAULT_REGION=us-west-2 \\
      python3 -m pytest -q services/data_processing/tests/test_state_templates_assign.py \\
                           services/data_processing/tests/test_state_templates_api.py

Mutants caught (each mutation was applied, the named test observed failing, then reverted):
  M1 first VIN written before later VIN check fails  → test_all_or_nothing_no_write_on_later_failure
  M2 restricted caller allowed on another fleet's VIN → test_other_fleet_vin_forbidden +
                                                         test_own_fleet_vin_allowed_control
  M3 built-in assign allowed                         → test_builtin_409 + test_non_builtin_post_allowed_control
  M4 per-car limit off by one                        → test_per_car_limit_at_max_passes +
                                                         test_per_car_limit_one_over_fails
  M5 single-page vin-index Query                     → test_per_car_limit_vin_index_paginated
  M6 DELETE skips fleet check                        → test_delete_other_fleet_vin_forbidden +
                                                         test_delete_own_fleet_vin_allowed_control
"""
from __future__ import annotations

import json
import os
import sys
from decimal import Decimal
from typing import Any

import pytest
from botocore.exceptions import ClientError

# ── sys.path: add services/ and lambda/ so imports resolve ───────────────────
_SERVICES = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_LAMBDA = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lambda"))
for _p in (_SERVICES, _LAMBDA):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import state_templates_assign as sta  # noqa: E402
import state_templates_store as sst  # noqa: E402
from _shared.lks_items import (  # noqa: E402
    ASSIGN_SK_PREFIX,
    DEF_SK,
    F_ASSIGNED_AT,
    F_ASSIGNED_BY,
    F_AUTO_DEPLOY,
    F_BUILT_IN,
    F_FLEET_ID,
    F_NAME,
    F_SIGNAL_IDS,
    F_STRATEGY,
    F_VIN,
    F_VEHICLE_ID,
    TEMPLATES_PK,
    TEMPLATES_SK,
    assign_sk,
    template_pk,
)

# ── Settings ──────────────────────────────────────────────────────────────────
_SETTINGS = {
    "minPeriodMs": 1000,
    "maxPeriodMs": 86_400_000,
    "maxTemplatesPerCar": 20,
    "maxSignalsPerTemplate": 500,
}


# ════════════════════════════════════════════════════════════════════════════
# Fake DynamoDB table — copied from test_state_templates_store._FakeTable
# with explicit IndexName support added to query().
# ════════════════════════════════════════════════════════════════════════════

class _FakeTable:
    """Minimal in-memory DynamoDB Table substitute.

    Enforces ConditionExpression for put_item/update_item.
    Returns LastEvaluatedKey pages for scan/query (page_size items per page).
    query() accepts IndexName and uses it only to route the key condition —
    since all items share one flat dict the existing condition evaluator already
    matches by any named attribute, so IndexName is accepted and ignored here.
    """

    _MAX_CALLS = 200

    def __init__(self, page_size: int = 20) -> None:
        self._store: dict[tuple, dict] = {}
        self._call_count = 0
        self._page_size = page_size

    def _tick(self) -> None:
        self._call_count += 1
        if self._call_count > self._MAX_CALLS:
            raise RuntimeError("Exceeded _MAX_CALLS; possible infinite loop")

    @staticmethod
    def _eval_cond(item: dict | None, condition: Any) -> bool:
        if condition is None:
            return True
        cls = type(condition).__name__
        vals = condition._values

        def _attr_name(v: Any) -> str:
            return v.name if hasattr(v, "name") else str(v)

        def _literal(v: Any, item: dict | None) -> Any:
            if hasattr(v, "name"):
                return item.get(v.name) if item else None
            return v

        if cls == "AttributeNotExists":
            name = _attr_name(vals[0])
            return not (item is not None and name in item)
        if cls == "AttributeExists":
            name = _attr_name(vals[0])
            return item is not None and name in item
        if cls == "Equals":
            lhs = _attr_name(vals[0])
            rhs = _literal(vals[1], item)
            return (item.get(lhs) if item else None) == rhs
        if cls == "BeginsWith":
            attr_name = _attr_name(vals[0])
            prefix = _literal(vals[1], item)
            item_val = item.get(attr_name, "") if item else ""
            return str(item_val).startswith(str(prefix))
        if cls == "And":
            return all(_FakeTable._eval_cond(item, v) for v in vals)
        if cls == "Or":
            return any(_FakeTable._eval_cond(item, v) for v in vals)
        return True

    def _pk_sk(self, item_or_key: dict) -> tuple:
        return (item_or_key.get("pk", ""), item_or_key.get("sk", ""))

    def put_item(self, Item: dict, ConditionExpression: Any = None, **kw) -> dict:
        self._tick()
        key = self._pk_sk(Item)
        existing = self._store.get(key)
        if not self._eval_cond(existing, ConditionExpression):
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException",
                           "Message": "condition failed"}},
                "PutItem",
            )
        self._store[key] = dict(Item)
        return {}

    def update_item(self, Key: dict, UpdateExpression: str = "",
                    ExpressionAttributeNames: dict | None = None,
                    ExpressionAttributeValues: dict | None = None,
                    ConditionExpression: Any = None, **kw) -> dict:
        self._tick()
        key = self._pk_sk(Key)
        existing = self._store.get(key)
        if not self._eval_cond(existing, ConditionExpression):
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException",
                           "Message": "condition failed"}},
                "UpdateItem",
            )
        item = dict(existing) if existing else dict(Key)
        if UpdateExpression and ExpressionAttributeNames and ExpressionAttributeValues:
            set_part = UpdateExpression.strip()
            if set_part.upper().startswith("SET "):
                set_part = set_part[4:]
            for assignment in set_part.split(","):
                assignment = assignment.strip()
                if "=" not in assignment:
                    continue
                lhs, rhs = assignment.split("=", 1)
                lhs = lhs.strip()
                rhs = rhs.strip()
                attr_name = ExpressionAttributeNames.get(lhs, lhs)
                attr_val = ExpressionAttributeValues.get(rhs, rhs)
                item[attr_name] = attr_val
        self._store[key] = item
        return {}

    def get_item(self, Key: dict, **kw) -> dict:
        self._tick()
        item = self._store.get(self._pk_sk(Key))
        return {"Item": dict(item)} if item else {}

    def delete_item(self, Key: dict, **kw) -> dict:
        self._tick()
        self._store.pop(self._pk_sk(Key), None)
        return {}

    def scan(self, FilterExpression: Any = None,
             ExclusiveStartKey: Any = None, **kw) -> dict:
        self._tick()
        all_items = [i for i in self._store.values()
                     if self._eval_cond(i, FilterExpression)]
        start = 0
        if ExclusiveStartKey is not None:
            start = ExclusiveStartKey.get("_page_start", 0)
        page = all_items[start:start + self._page_size]
        resp: dict = {"Items": [dict(i) for i in page]}
        if start + self._page_size < len(all_items):
            resp["LastEvaluatedKey"] = {"_page_start": start + self._page_size}
        return resp

    def query(self, KeyConditionExpression: Any = None,
              ExclusiveStartKey: Any = None,
              IndexName: str | None = None,
              **kw) -> dict:
        """Query with optional IndexName.

        IndexName is accepted explicitly so callers can pass it; the flat
        in-memory store evaluates KeyConditionExpression against any attribute
        regardless of which index is named.
        """
        self._tick()
        all_items = [i for i in self._store.values()
                     if self._eval_cond(i, KeyConditionExpression)]
        start = 0
        if ExclusiveStartKey is not None:
            start = ExclusiveStartKey.get("_page_start", 0)
        page = all_items[start:start + self._page_size]
        resp: dict = {"Items": [dict(i) for i in page]}
        if start + self._page_size < len(all_items):
            resp["LastEvaluatedKey"] = {"_page_start": start + self._page_size}
        return resp


# ════════════════════════════════════════════════════════════════════════════
# Fake exception and Deps
# ════════════════════════════════════════════════════════════════════════════

class _FakeUnauthorized(Exception):
    pass


# vehicle registry: vin → (vehicle_id, fleet_id)  or None
_VEHICLES: dict[str, tuple[str, str]] = {
    "VIN-A": ("VEH-A", "fleet-a"),
    "VIN-B": ("VEH-B", "fleet-b"),
    "VIN-C": ("VEH-C", "fleet-a"),
}


class _FakeDeps:
    """Injectable Deps for state_templates_assign tests."""

    def __init__(
        self,
        fleet_ids=None,          # frozenset | None (None = unrestricted)
        actor: str = "test-actor",
        vehicles: dict | None = None,  # vin → (vehicle_id, fleet_id)
        settings: dict | None = None,
        raise_unauth: bool = False,
        page_size: int = 20,
    ) -> None:
        self.templates_table = _FakeTable(page_size=page_size)
        self._fleet_ids = fleet_ids
        self._actor = actor
        self._vehicles = vehicles if vehicles is not None else dict(_VEHICLES)
        self.settings = settings if settings is not None else dict(_SETTINGS)
        self._raise_unauth = raise_unauth
        self._now_ms_val = 1_700_000_000_000
        self.Unauthorized = _FakeUnauthorized

    def require_access(self, event: dict) -> str:
        if self._raise_unauth:
            raise self.Unauthorized("forbidden")
        return self._actor

    def caller_fleet_ids(self, event: dict):
        return self._fleet_ids  # None = unrestricted; frozenset = restricted

    def lookup_vin_vehicle_id(self, vin: str) -> str | None:
        entry = self._vehicles.get(vin)
        return entry[0] if entry else None

    def lookup_vin_fleet(self, vin: str) -> str | None:
        entry = self._vehicles.get(vin)
        return entry[1] if entry else None

    def now_ms(self) -> int:
        return self._now_ms_val

    def response(self, status: int, body: dict) -> dict:
        return {"statusCode": status, "body": json.dumps(body, default=str)}

    # ── Convenience helpers ───────────────────────────────────────────────

    def status(self, resp: dict) -> int:
        return resp["statusCode"]

    def body(self, resp: dict) -> dict:
        return json.loads(resp["body"])

    def seed_template(
        self, name: str, owner: str = "oem",
        built_in: bool = False, auto_deploy: bool = False,
        signal_ids: list | None = None,
    ) -> None:
        item = sst.def_item(
            name=name,
            signal_ids=signal_ids or [66],
            owner=owner,
            created_at="2026-12-01T00:00:00+00:00",
            built_in=built_in,
            auto_deploy=auto_deploy,
        )
        self.templates_table._store[self.templates_table._pk_sk(item)] = item

    def seed_assignment(
        self, name: str, vehicle_id: str, vin: str,
        fleet_id: str = "fleet-a",
    ) -> None:
        item = sst.assign_item(
            name=name,
            vehicle_id=vehicle_id,
            vin=vin,
            strategy={"periodic": {"periodMs": 5000}},
            assigned_by="admin",
            assigned_at="2026-12-01T00:00:00+00:00",
        )
        item[F_FLEET_ID] = fleet_id
        self.templates_table._store[self.templates_table._pk_sk(item)] = item

    def assignment_exists(self, name: str, vehicle_id: str) -> bool:
        key = (template_pk(name), assign_sk(vehicle_id))
        return key in self.templates_table._store


def _event(method: str, name: str = "my-tpl",
           body: dict | None = None) -> dict:
    return {
        "httpMethod": method,
        "path": f"/state-templates/{name}/assign",
        "body": json.dumps(body) if body is not None else None,
    }


# ════════════════════════════════════════════════════════════════════════════
# Method dispatch
# ════════════════════════════════════════════════════════════════════════════

class TestMethodDispatch:

    def test_get_returns_405(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(_event("GET"), deps, "my-tpl")
        assert deps.status(resp) == 405

    def test_put_returns_405(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(_event("PUT"), deps, "my-tpl")
        assert deps.status(resp) == 405

    def test_patch_returns_405(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(_event("PATCH"), deps, "my-tpl")
        assert deps.status(resp) == 405


# ════════════════════════════════════════════════════════════════════════════
# Body parsing
# ════════════════════════════════════════════════════════════════════════════

class TestBodyParsing:

    def test_bad_json_returns_400(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        event = {
            "httpMethod": "POST",
            "path": "/state-templates/my-tpl/assign",
            "body": "not json",
        }
        resp = sta.handle_assign(event, deps, "my-tpl")
        assert deps.status(resp) == 400

    def test_unknown_key_post_returns_400(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"], "strategy": {"onChange": {}},
                                 "extra": "bad"}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 400

    def test_unknown_key_delete_returns_400(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("DELETE", body={"vehicles": ["VIN-A"], "extra": "bad"}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 400

    def test_strategy_key_refused_on_delete(self):
        """strategy is not an allowed key for DELETE (unknown field)."""
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("DELETE", body={"vehicles": ["VIN-A"],
                                   "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 400


# ════════════════════════════════════════════════════════════════════════════
# Vehicle list validation
# ════════════════════════════════════════════════════════════════════════════

class TestVehicleValidation:

    def test_missing_vehicles_400(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 400

    def test_empty_vehicles_400(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": [], "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 400

    def test_too_many_vehicles_400(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        vins = [f"VIN-{i:04d}" for i in range(101)]
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": vins, "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 400

    def test_exactly_100_vehicles_accepted_input_check(self):
        """Boundary: 100 vehicles must NOT be rejected with 'at most 100 entries'.
        Uses an empty vehicle registry so the VIN checks (not validation) handle the response.
        """
        deps = _FakeDeps(vehicles={})  # all VINs unknown → will 404 on first VIN check
        deps.seed_template("my-tpl")
        vins = [f"VIN-{i:04d}" for i in range(100)]
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": vins, "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        # Must NOT be a 400 for "at most 100 entries" — the validation layer accepts 100.
        body = deps.body(resp)
        assert deps.status(resp) != 400 or "100" not in body.get("error", "")

    def test_vin_not_string_400(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": [123], "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 400

    def test_vin_invalid_chars_400(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["bad vin!"],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 400

    def test_vin_valid_chars(self):
        """VINs with colons, underscores, hyphens are valid."""
        vehicles = {"ABC:def_123-456": ("VEH-X", "fleet-a")}
        deps = _FakeDeps(vehicles=vehicles)
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["ABC:def_123-456"],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 200

    def test_vin_too_long_400(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        long_vin = "A" * 129
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": [long_vin],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 400

    def test_vin_exactly_128_chars_ok(self):
        """128-character VIN is at the boundary — valid."""
        vin_128 = "A" * 128
        vehicles = {vin_128: ("VEH-LONG", "fleet-a")}
        deps = _FakeDeps(vehicles=vehicles)
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": [vin_128],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 200

    def test_duplicate_vins_deduplicated(self):
        """Duplicate VINs in the list are written only once."""
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A", "VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 200
        body = deps.body(resp)
        assert body["assigned"].count("VIN-A") == 1


# ════════════════════════════════════════════════════════════════════════════
# Strategy validation
# ════════════════════════════════════════════════════════════════════════════

class TestStrategyValidation:

    def test_missing_strategy_on_post_400(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"]}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 400

    def test_invalid_strategy_400(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"bad": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 400

    def test_valid_on_change(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 200

    def test_valid_periodic(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"periodic": {"periodMs": 5000}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 200

    def test_period_below_min_setting_400(self):
        """periodMs below settings["minPeriodMs"] → 400."""
        settings = dict(_SETTINGS, minPeriodMs=2000)
        deps = _FakeDeps(settings=settings)
        deps.seed_template("my-tpl")
        # 1000 is valid per validate_strategy, but < minPeriodMs=2000
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"periodic": {"periodMs": 1000}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 400

    def test_period_above_max_setting_400(self):
        """periodMs above settings["maxPeriodMs"] → 400."""
        settings = dict(_SETTINGS, maxPeriodMs=10000)
        deps = _FakeDeps(settings=settings)
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"periodic": {"periodMs": 20000}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 400

    def test_period_at_min_setting_ok(self):
        """periodMs == minPeriodMs is valid."""
        settings = dict(_SETTINGS, minPeriodMs=2000)
        deps = _FakeDeps(settings=settings)
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"periodic": {"periodMs": 2000}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 200

    def test_period_at_max_setting_ok(self):
        """periodMs == maxPeriodMs is valid."""
        settings = dict(_SETTINGS, maxPeriodMs=10000)
        deps = _FakeDeps(settings=settings)
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"periodic": {"periodMs": 10000}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 200


# ════════════════════════════════════════════════════════════════════════════
# Template checks (existence, visibility, built-in)
# ════════════════════════════════════════════════════════════════════════════

class TestTemplateChecks:

    def test_template_not_found_404(self):
        deps = _FakeDeps()
        # no template seeded
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps, "ghost",
        )
        assert deps.status(resp) == 404

    def test_template_invisible_to_fleet_404(self):
        """Control: fleet-a sees its own template.
        Refusal: fleet-b cannot see fleet-a template → 404."""
        # Control: fleet-a CAN see the template.
        deps_a = _FakeDeps(fleet_ids=frozenset({"fleet-a"}))
        deps_a.seed_template("fleet-tpl", owner="fleet:fleet-a")
        resp_ok = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps_a, "fleet-tpl",
        )
        assert deps_a.status(resp_ok) == 200, "control leg: fleet-a must see its own template"

        # Refusal: fleet-b cannot see it.
        deps_b = _FakeDeps(fleet_ids=frozenset({"fleet-b"}))
        deps_b.seed_template("fleet-tpl", owner="fleet:fleet-a")
        resp_no = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-B"],
                                 "strategy": {"onChange": {}}}),
            deps_b, "fleet-tpl",
        )
        assert deps_b.status(resp_no) == 404

    def test_oem_template_visible_to_all(self):
        """An OEM-owned template is visible to any fleet."""
        deps = _FakeDeps(fleet_ids=frozenset({"fleet-a"}))
        deps.seed_template("oem-tpl", owner="oem")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps, "oem-tpl",
        )
        assert deps.status(resp) == 200

    def test_builtin_409(self):
        """M3: built-in template must return 409.
        Control: non-built-in template at the same route succeeds."""
        # Control: non-built-in succeeds.
        deps_ok = _FakeDeps()
        deps_ok.seed_template("custom-tpl", built_in=False)
        resp_ok = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps_ok, "custom-tpl",
        )
        assert deps_ok.status(resp_ok) == 200, (
            "control: non-built-in should succeed; M3 guard relies on this"
        )

        # Refusal: built-in → 409.
        deps_bi = _FakeDeps()
        deps_bi.seed_template("vehicle-status", built_in=True, auto_deploy=True)
        resp_no = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps_bi, "vehicle-status",
        )
        assert deps_bi.status(resp_no) == 409

    def test_non_builtin_post_allowed_control(self):
        """Non-built-in template can be assigned (M3 control leg, also standalone)."""
        deps = _FakeDeps()
        deps.seed_template("my-tpl", built_in=False)
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 200


# ════════════════════════════════════════════════════════════════════════════
# Per-VIN pre-write checks
# ════════════════════════════════════════════════════════════════════════════

class TestVinPreChecks:

    def test_vin_no_vehicle_id_404(self):
        """Control: known VIN passes. Refusal: unknown VIN → 404."""
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        # Control.
        resp_ok = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp_ok) == 200, "control: known VIN should succeed"

        # Refusal.
        deps2 = _FakeDeps()
        deps2.seed_template("my-tpl")
        resp_no = sta.handle_assign(
            _event("POST", body={"vehicles": ["UNKNOWN"],
                                 "strategy": {"onChange": {}}}),
            deps2, "my-tpl",
        )
        assert deps2.status(resp_no) == 404

    def test_vin_no_fleet_404(self):
        """VIN with a vehicle_id but no fleet → 404."""
        vehicles = {"VIN-NF": ("VEH-NF", None)}  # fleet_id=None

        class _NullFleetDeps(_FakeDeps):
            def lookup_vin_fleet(self, vin: str) -> str | None:
                return None

        deps = _NullFleetDeps(vehicles=vehicles)
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-NF"],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 404

    def test_own_fleet_vin_allowed_control(self):
        """M2 control: restricted caller on its own fleet's VIN → 200."""
        deps = _FakeDeps(fleet_ids=frozenset({"fleet-a"}))
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],  # fleet-a
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 200, "M2 control: own-fleet VIN must succeed"

    def test_other_fleet_vin_forbidden(self):
        """M2: restricted caller on another fleet's VIN → 403."""
        # fleet_ids=frozenset({"fleet-a"}), VIN-B belongs to fleet-b
        deps = _FakeDeps(fleet_ids=frozenset({"fleet-a"}))
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-B"],  # fleet-b
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 403, "M2: other-fleet VIN must be forbidden"

    def test_unrestricted_caller_any_fleet_allowed(self):
        """fleet_ids=None (unrestricted) may assign any fleet's VIN."""
        deps = _FakeDeps(fleet_ids=None)
        deps.seed_template("my-tpl")
        for vin in ("VIN-A", "VIN-B", "VIN-C"):
            resp = sta.handle_assign(
                _event("POST", body={"vehicles": [vin],
                                     "strategy": {"onChange": {}}}),
                deps, "my-tpl",
            )
            assert deps.status(resp) == 200


# ════════════════════════════════════════════════════════════════════════════
# Per-car template limit (M4, M5)
# ════════════════════════════════════════════════════════════════════════════

class TestPerCarLimit:

    def test_per_car_limit_at_max_passes(self):
        """M4 boundary: existing=0, auto=0, +1 ≤ max=1 → 200 (control for off-by-one)."""
        settings = dict(_SETTINGS, maxTemplatesPerCar=1)
        deps = _FakeDeps(settings=settings)
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 200, "M4 control: total=1 ≤ max=1 must pass"

    def test_per_car_limit_one_over_fails(self):
        """M4: existing=1 (other-tpl), auto=0, +1=2 > max=1 → 409."""
        settings = dict(_SETTINGS, maxTemplatesPerCar=1)
        deps = _FakeDeps(settings=settings)
        deps.seed_template("other-tpl")
        deps.seed_template("my-tpl")
        deps.seed_assignment("other-tpl", "VEH-A", "VIN-A")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 409, "M4: total=2 > max=1 must fail"

    def test_per_car_limit_includes_auto_deploy(self):
        """M4: autoDeploy built-ins count toward the limit."""
        settings = dict(_SETTINGS, maxTemplatesPerCar=2)
        deps = _FakeDeps(settings=settings)
        # Two built-in templates with autoDeploy=True.
        deps.seed_template("builtin-1", built_in=True, auto_deploy=True)
        deps.seed_template("builtin-2", built_in=True, auto_deploy=True)
        deps.seed_template("my-tpl")
        # auto=2, existing=0, +1=3 > max=2 → 409
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 409

    def test_per_car_limit_excludes_this_template(self):
        """Re-assigning the same template does not double-count it.

        existing=1 (this same template), auto=0, +1=1 ≤ max=1 → 200.
        Without the exclude logic: 1+0+1=2 > 1 → wrong 409.
        """
        settings = dict(_SETTINGS, maxTemplatesPerCar=1)
        deps = _FakeDeps(settings=settings)
        deps.seed_template("my-tpl")
        # Pre-existing assignment of this same template on this VIN.
        deps.seed_assignment("my-tpl", "VEH-A", "VIN-A")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"periodic": {"periodMs": 5000}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 200

    def test_per_car_limit_vin_index_paginated(self):
        """M5: single-page VIN-index query would miss later-page assignments.

        Setup: page_size=1, three other templates already assigned to VIN-A.
        max=3, auto=0 → existing(paginated)=3 + 0 + 1 = 4 > max=3 → 409.
        With single-page read: existing=1 + 0 + 1 = 2 ≤ 3 → wrong 200.
        """
        settings = dict(_SETTINGS, maxTemplatesPerCar=3)
        # page_size=1 forces 3 pages to read all 3 existing assignments.
        deps = _FakeDeps(settings=settings, page_size=1)
        for i in range(1, 4):
            tname = f"other-{i}"
            deps.seed_template(tname)
            deps.seed_assignment(tname, f"VEH-{i}", "VIN-A")
        deps.seed_template("my-tpl")

        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        # Correct: 3 existing + 0 auto + 1 new = 4 > max=3 → 409.
        assert deps.status(resp) == 409, (
            "M5: paginated VIN index must count all 3 existing assignments"
        )


# ════════════════════════════════════════════════════════════════════════════
# All-or-nothing write guarantee (M1)
# ════════════════════════════════════════════════════════════════════════════

class TestAllOrNothing:

    def test_all_or_nothing_no_write_on_later_failure(self):
        """M1: first VIN passes all checks; second VIN has no fleet → 404,
        and no assignment row must have been written for the first VIN."""
        # VIN-A is valid; VIN-NF has no fleet.
        vehicles = {
            "VIN-A": ("VEH-A", "fleet-a"),
            "VIN-NF": ("VEH-NF", None),  # no fleet
        }

        class _NoFleetDeps(_FakeDeps):
            def lookup_vin_fleet(self, vin: str) -> str | None:
                return _VEHICLES.get(vin, (None, None))[1] if vin != "VIN-NF" else None

        deps = _NoFleetDeps(vehicles=vehicles)
        deps.seed_template("my-tpl")

        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A", "VIN-NF"],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        # Must fail on VIN-NF.
        assert deps.status(resp) == 404

        # Zero writes: VIN-A must NOT have been written (all-or-nothing).
        assert not deps.assignment_exists("my-tpl", "VEH-A"), (
            "M1: VIN-A must NOT be written before VIN-NF check fails"
        )

    def test_all_or_nothing_post_limit_no_write(self):
        """POST: second VIN exceeds per-car limit → 409, first VIN not written."""
        settings = dict(_SETTINGS, maxTemplatesPerCar=1)
        # VIN-A has 1 existing assignment, so adding +1 = 2 > max=1 for it too.
        # VIN-C has 0 existing. Use VIN-A as second (failing) and VIN-C as first.
        deps = _FakeDeps(settings=settings)
        deps.seed_template("other-tpl")
        deps.seed_template("my-tpl")
        deps.seed_assignment("other-tpl", "VEH-A", "VIN-A")

        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-C", "VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        # VIN-C passes (0 existing + 0 auto + 1 = 1 ≤ 1); VIN-A fails (1+0+1=2>1).
        assert deps.status(resp) == 409

        # VIN-C must NOT have been written.
        assert not deps.assignment_exists("my-tpl", "VEH-C"), (
            "all-or-nothing: VIN-C must not be written before VIN-A's limit check"
        )

    def test_delete_all_or_nothing_fleet_check(self):
        """M6: DELETE checks fleet for every VIN before writing.
        First VIN (fleet-a) would pass, second (fleet-b) is forbidden → 403,
        first VIN's assignment must still exist.
        """
        # Pre-assign both VINs so delete has something to remove.
        deps = _FakeDeps(fleet_ids=frozenset({"fleet-a"}))
        deps.seed_template("my-tpl")
        deps.seed_assignment("my-tpl", "VEH-A", "VIN-A", fleet_id="fleet-a")
        deps.seed_assignment("my-tpl", "VEH-B", "VIN-B", fleet_id="fleet-b")

        resp = sta.handle_assign(
            _event("DELETE", body={"vehicles": ["VIN-A", "VIN-B"]}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 403

        # VIN-A's assignment must NOT have been removed (all-or-nothing, M6).
        assert deps.assignment_exists("my-tpl", "VEH-A"), (
            "M6: VIN-A must not be deleted before VIN-B's fleet check"
        )

    def test_delete_own_fleet_vin_allowed_control(self):
        """M6 control: restricted caller deletes its own fleet's VIN → 200."""
        deps = _FakeDeps(fleet_ids=frozenset({"fleet-a"}))
        deps.seed_template("my-tpl")
        deps.seed_assignment("my-tpl", "VEH-A", "VIN-A", fleet_id="fleet-a")
        resp = sta.handle_assign(
            _event("DELETE", body={"vehicles": ["VIN-A"]}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 200, "M6 control: own-fleet delete must succeed"
        assert not deps.assignment_exists("my-tpl", "VEH-A")

    def test_delete_other_fleet_vin_forbidden(self):
        """M6: DELETE restricted caller on another fleet's VIN → 403."""
        deps = _FakeDeps(fleet_ids=frozenset({"fleet-a"}))
        deps.seed_template("my-tpl")
        deps.seed_assignment("my-tpl", "VEH-B", "VIN-B", fleet_id="fleet-b")
        resp = sta.handle_assign(
            _event("DELETE", body={"vehicles": ["VIN-B"]}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 403, "M6: other-fleet VIN on DELETE must be forbidden"
        # Assignment untouched.
        assert deps.assignment_exists("my-tpl", "VEH-B")


# ════════════════════════════════════════════════════════════════════════════
# Happy-path POST
# ════════════════════════════════════════════════════════════════════════════

class TestPostHappyPath:

    def _post(self, vehicles, strategy=None):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": vehicles,
                                 "strategy": strategy or {"onChange": {}}}),
            deps, "my-tpl",
        )
        return deps, resp

    def test_post_returns_200(self):
        _, resp = self._post(["VIN-A"])
        assert resp["statusCode"] == 200

    def test_post_response_contains_assigned_and_strategy(self):
        deps, resp = self._post(["VIN-A"], strategy={"onChange": {}})
        body = deps.body(resp)
        assert "assigned" in body
        assert "strategy" in body
        assert "VIN-A" in body["assigned"]
        assert body["strategy"] == {"onChange": {}}

    def test_post_writes_assignment_row(self):
        deps, resp = self._post(["VIN-A"])
        assert deps.assignment_exists("my-tpl", "VEH-A")

    def test_post_fleet_id_set_on_assignment(self):
        """Assignment row must include F_FLEET_ID from lookup_vin_fleet."""
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        key = (template_pk("my-tpl"), assign_sk("VEH-A"))
        row = deps.templates_table._store[key]
        assert row.get(F_FLEET_ID) == "fleet-a"

    def test_post_assigned_by_is_actor(self):
        """assignedBy must equal the return value of require_access."""
        deps = _FakeDeps(actor="user-sub-123")
        deps.seed_template("my-tpl")
        sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        key = (template_pk("my-tpl"), assign_sk("VEH-A"))
        row = deps.templates_table._store[key]
        assert row.get(F_ASSIGNED_BY) == "user-sub-123"

    def test_post_assigned_at_is_now_iso(self):
        """assignedAt must be ISO-8601 derived from deps.now_ms()."""
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        key = (template_pk("my-tpl"), assign_sk("VEH-A"))
        row = deps.templates_table._store[key]
        assigned_at = row.get(F_ASSIGNED_AT, "")
        # Must be a non-empty ISO string containing the year 2023.
        assert "2023" in assigned_at

    def test_post_strategy_stored_on_row(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"periodic": {"periodMs": 7000}}}),
            deps, "my-tpl",
        )
        key = (template_pk("my-tpl"), assign_sk("VEH-A"))
        row = deps.templates_table._store[key]
        assert row.get(F_STRATEGY) == {"periodic": {"periodMs": 7000}}

    def test_post_multiple_vehicles(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A", "VIN-C"],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 200
        body = deps.body(resp)
        assert set(body["assigned"]) == {"VIN-A", "VIN-C"}
        assert deps.assignment_exists("my-tpl", "VEH-A")
        assert deps.assignment_exists("my-tpl", "VEH-C")


# ════════════════════════════════════════════════════════════════════════════
# Happy-path DELETE
# ════════════════════════════════════════════════════════════════════════════

class TestDeleteHappyPath:

    def test_delete_returns_200(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        deps.seed_assignment("my-tpl", "VEH-A", "VIN-A")
        resp = sta.handle_assign(
            _event("DELETE", body={"vehicles": ["VIN-A"]}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 200

    def test_delete_response_contains_removed(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        deps.seed_assignment("my-tpl", "VEH-A", "VIN-A")
        resp = sta.handle_assign(
            _event("DELETE", body={"vehicles": ["VIN-A"]}),
            deps, "my-tpl",
        )
        body = deps.body(resp)
        assert "removed" in body
        assert "VIN-A" in body["removed"]

    def test_delete_removes_assignment_row(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        deps.seed_assignment("my-tpl", "VEH-A", "VIN-A")
        sta.handle_assign(
            _event("DELETE", body={"vehicles": ["VIN-A"]}),
            deps, "my-tpl",
        )
        assert not deps.assignment_exists("my-tpl", "VEH-A")

    def test_delete_multiple_vehicles(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        for vin, vid in (("VIN-A", "VEH-A"), ("VIN-C", "VEH-C")):
            deps.seed_assignment("my-tpl", vid, vin)
        resp = sta.handle_assign(
            _event("DELETE", body={"vehicles": ["VIN-A", "VIN-C"]}),
            deps, "my-tpl",
        )
        assert deps.status(resp) == 200
        assert not deps.assignment_exists("my-tpl", "VEH-A")
        assert not deps.assignment_exists("my-tpl", "VEH-C")

    def test_delete_no_strategy_key_returned(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        deps.seed_assignment("my-tpl", "VEH-A", "VIN-A")
        resp = sta.handle_assign(
            _event("DELETE", body={"vehicles": ["VIN-A"]}),
            deps, "my-tpl",
        )
        body = deps.body(resp)
        assert "strategy" not in body


# ════════════════════════════════════════════════════════════════════════════
# Zero-write guarantees for each refusal (control + refusal pairs)
# ════════════════════════════════════════════════════════════════════════════

class TestZeroWritesOnRefusal:
    """Each refusal case asserts zero writes occurred."""

    def _write_count(self, deps: _FakeDeps) -> int:
        """Count assignment rows in the templates table."""
        return sum(
            1 for k in deps.templates_table._store
            if isinstance(k, tuple) and k[1].startswith(ASSIGN_SK_PREFIX)
        )

    def test_no_write_on_bad_method(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        sta.handle_assign(_event("GET"), deps, "my-tpl")
        assert self._write_count(deps) == 0

    def test_no_write_on_bad_json(self):
        deps = _FakeDeps()
        deps.seed_template("my-tpl")
        event = {"httpMethod": "POST", "path": "/assign", "body": "{bad}"}
        sta.handle_assign(event, deps, "my-tpl")
        assert self._write_count(deps) == 0

    def test_no_write_on_missing_template(self):
        deps = _FakeDeps()
        sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps, "ghost",
        )
        assert self._write_count(deps) == 0

    def test_no_write_on_builtin(self):
        deps = _FakeDeps()
        deps.seed_template("builtin-tpl", built_in=True, auto_deploy=True)
        sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps, "builtin-tpl",
        )
        assert self._write_count(deps) == 0

    def test_no_write_on_forbidden_vin(self):
        deps = _FakeDeps(fleet_ids=frozenset({"fleet-a"}))
        deps.seed_template("my-tpl")
        sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-B"],  # fleet-b
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert self._write_count(deps) == 0

    def test_no_write_on_per_car_limit(self):
        settings = dict(_SETTINGS, maxTemplatesPerCar=1)
        deps = _FakeDeps(settings=settings)
        deps.seed_template("other-tpl")
        deps.seed_template("my-tpl")
        deps.seed_assignment("other-tpl", "VEH-A", "VIN-A")
        before = self._write_count(deps)
        sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        # No new assignment rows.
        assert self._write_count(deps) == before


# ════════════════════════════════════════════════════════════════════════════
# Error handling
# ════════════════════════════════════════════════════════════════════════════

class TestErrorHandling:

    def test_unauthorized_returns_403_not_exception(self):
        """An Unauthorized exception from require_access must return 403."""
        deps = _FakeDeps(raise_unauth=True)
        deps.seed_template("my-tpl")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert resp["statusCode"] == 403

    def test_response_never_leaks_exception_text(self):
        """An unexpected exception must not expose internal details."""
        deps = _FakeDeps()
        deps.seed_template("my-tpl")

        def _boom(_vin):
            raise RuntimeError("secret internal detail")

        deps.lookup_vin_vehicle_id = _boom
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps, "my-tpl",
        )
        assert "secret internal detail" not in resp["body"]


# ════════════════════════════════════════════════════════════════════════════
# W1 — fleet-owned template cross-fleet restriction (A-W1)
# ════════════════════════════════════════════════════════════════════════════

class TestFleetOwnedTemplateCrossFleetRestriction:
    """W1: a fleet:<X> template may only be POST-assigned to cars in fleet X.

    Applies to ALL callers — admin (fleet_ids=None) included.
    DELETE is unchanged (the check is POST-only).

    Mutant caught: remove the W1 owner_fleet check in _dispatch_assign.
    With the mutant applied, test_fleet_owned_refused_on_other_fleet_vin
    receives 200 instead of 403 → FAIL.
    """

    def test_fleet_owned_refused_on_other_fleet_vin(self):
        """Admin assigning fleet-a's template to a fleet-b car → 403, zero writes."""
        deps = _FakeDeps(fleet_ids=None)  # unrestricted / admin
        deps.seed_template("fleet-a-tpl", owner="fleet:fleet-a")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-B"],  # VIN-B ∈ fleet-b
                                 "strategy": {"onChange": {}}}),
            deps, "fleet-a-tpl",
        )
        assert deps.status(resp) == 403, (
            "W1: fleet-a template must not be assigned to fleet-b car even by admin"
        )
        assert not deps.assignment_exists("fleet-a-tpl", "VEH-B"), (
            "W1: zero writes — no assignment row for fleet-b car"
        )

    def test_fleet_owned_allowed_on_same_fleet_vin(self):
        """Control: same fleet-a template to a fleet-a car → 200, row written."""
        deps = _FakeDeps(fleet_ids=None)
        deps.seed_template("fleet-a-tpl", owner="fleet:fleet-a")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],  # VIN-A ∈ fleet-a
                                 "strategy": {"onChange": {}}}),
            deps, "fleet-a-tpl",
        )
        assert deps.status(resp) == 200, (
            "W1 control: fleet-a template to fleet-a car must succeed"
        )
        assert deps.assignment_exists("fleet-a-tpl", "VEH-A")

    def test_fleet_owned_zero_writes_on_refusal(self):
        """Zero writes: first VIN passes, second fails → 403, first VIN not written."""
        deps = _FakeDeps(fleet_ids=None)
        deps.seed_template("fleet-a-tpl", owner="fleet:fleet-a")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A", "VIN-B"],
                                 "strategy": {"onChange": {}}}),
            deps, "fleet-a-tpl",
        )
        assert deps.status(resp) == 403
        # Even the passing VIN (VIN-A) must not be written.
        assert not deps.assignment_exists("fleet-a-tpl", "VEH-A"), (
            "W1: all-or-nothing — VIN-A must not be written before VIN-B fails"
        )

    def test_oem_owned_template_allowed_to_any_fleet(self):
        """OEM-owned templates are not restricted to a specific fleet."""
        deps = _FakeDeps(fleet_ids=None)
        deps.seed_template("oem-tpl", owner="oem")
        for vin, vid, expected in (
            ("VIN-A", "VEH-A", 200),
            ("VIN-B", "VEH-B", 200),
        ):
            d2 = _FakeDeps(fleet_ids=None)
            d2.seed_template("oem-tpl", owner="oem")
            resp = sta.handle_assign(
                _event("POST", body={"vehicles": [vin],
                                     "strategy": {"onChange": {}}}),
                d2, "oem-tpl",
            )
            assert d2.status(resp) == expected, (
                f"OEM template must be assignable to {vin} in any fleet"
            )

    def test_fleet_owned_delete_unchanged(self):
        """DELETE of a fleet-owned template does NOT apply the W1 fleet check."""
        # Admin deletes a fleet-a template from a fleet-b car (unusual but allowed
        # per spec: DELETE is unchanged).
        deps = _FakeDeps(fleet_ids=None)
        deps.seed_template("fleet-a-tpl", owner="fleet:fleet-a")
        deps.seed_assignment("fleet-a-tpl", "VEH-B", "VIN-B", fleet_id="fleet-b")
        resp = sta.handle_assign(
            _event("DELETE", body={"vehicles": ["VIN-B"]}),
            deps, "fleet-a-tpl",
        )
        # DELETE does not apply the owner-fleet restriction → succeeds.
        assert deps.status(resp) == 200, (
            "DELETE must not apply the W1 owner-fleet check"
        )
        assert not deps.assignment_exists("fleet-a-tpl", "VEH-B")


# ════════════════════════════════════════════════════════════════════════════
# W5 M3 — empty frozenset refuses with 403 (not skipped as falsy)
# ════════════════════════════════════════════════════════════════════════════

class TestEmptyFleetSetRefused:
    """W5 M3: an empty frozenset from caller_fleet_ids must refuse with 403.

    The check ``fleet_ids is not None and fleet_id not in fleet_ids`` is the
    correct form; the mutant replaces it with ``fleet_ids and ...``, making an
    empty frozenset falsy and skipping the check.

    Mutant caught: fleet_ids is not None and → fleet_ids and
    With the mutant, the VIN check is skipped for empty frozenset → 200.
    Both tests below fail (200 instead of 403) → mutant caught.
    """

    def test_empty_fleet_set_post_refused(self):
        """POST with empty frozenset → 403, zero writes.

        Uses an OEM template so _is_visible returns True (not 404).
        """
        deps = _FakeDeps(fleet_ids=frozenset())  # empty, not None
        deps.seed_template("oem-tpl", owner="oem")
        resp = sta.handle_assign(
            _event("POST", body={"vehicles": ["VIN-A"],
                                 "strategy": {"onChange": {}}}),
            deps, "oem-tpl",
        )
        assert deps.status(resp) == 403, (
            "M3: empty frozenset must refuse with 403 "
            "(is not None → check runs; fleet_id not in frozenset() → True)"
        )
        assert not deps.assignment_exists("oem-tpl", "VEH-A"), (
            "M3: zero writes on empty-frozenset refusal"
        )

    def test_empty_fleet_set_delete_refused(self):
        """DELETE with empty frozenset → 403, zero writes (assignment intact)."""
        deps = _FakeDeps(fleet_ids=frozenset())
        deps.seed_template("oem-tpl", owner="oem")
        deps.seed_assignment("oem-tpl", "VEH-A", "VIN-A", fleet_id="fleet-a")
        resp = sta.handle_assign(
            _event("DELETE", body={"vehicles": ["VIN-A"]}),
            deps, "oem-tpl",
        )
        assert deps.status(resp) == 403, (
            "M3: empty frozenset must refuse DELETE with 403"
        )
        assert deps.assignment_exists("oem-tpl", "VEH-A"), (
            "M3: zero writes — assignment row must be intact after refusal"
        )
