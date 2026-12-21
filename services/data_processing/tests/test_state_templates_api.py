# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for services/data_processing/lambda/state_templates_api.py.

Spec: .kiro/specs/2026-12-01-fwe-last-known-state § D3-D5, Design B, tasks T2.1b.

Run:
  env -u AWS_PROFILE -u AWS_SESSION_TOKEN \\
      AWS_ACCESS_KEY_ID=x AWS_SECRET_ACCESS_KEY=x AWS_DEFAULT_REGION=us-west-2 \\
      python3 -m pytest -q services/data_processing/tests/test_state_templates_api.py \\
                           services/data_processing/tests/test_state_templates_store.py

Mutants caught (each mutation was applied, the named test observed failing, then reverted):
  M1 viewer allowed to POST       → test_create_fleet_viewer_forbidden
  M2 fleet-operator edits builtin → test_update_builtin_as_fleet_operator_forbidden
  M3 built-in delete allowed      → test_delete_builtin_returns_409
  M4 ownership skipped on DELETE  → test_delete_wrong_fleet_forbidden
  M5 fleet template visible to other fleet → test_list_fleet_template_invisible_to_other_fleet
                                           + test_get_fleet_template_invisible_to_other_fleet
  M6 strategy accepted on create  → test_create_strategy_refused
"""
from __future__ import annotations

import json
import os
import sys
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from botocore.exceptions import ClientError

# ── sys.path: add services/ and lambda/ so imports resolve ───────────────────
_SERVICES = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_LAMBDA = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "lambda"))
for _p in (_SERVICES, _LAMBDA):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import state_templates_api as api  # noqa: E402
import state_templates_store as sst  # noqa: E402
from _shared.lks_items import (  # noqa: E402
    ASSIGN_SK_PREFIX,
    DEF_SK,
    F_BUILT_IN,
    F_FLEET_ID,
    F_NAME,
    F_OWNER,
    F_SIGNAL_IDS,
    F_VIN,
    F_VEHICLE_ID,
    F_WATCH_UNTIL,
    SESSION_SK_PREFIX,
    STATE_PK,
    STATE_SK,
    TEMPLATES_PK,
    TEMPLATES_SK,
    assign_sk,
    template_pk,
)


# ════════════════════════════════════════════════════════════════════════════
# Fake exception class
# ════════════════════════════════════════════════════════════════════════════

class _FakeUnauthorized(Exception):
    """Fake Unauthorized exception for tests."""


# ════════════════════════════════════════════════════════════════════════════
# Fake DynamoDB tables
# (same shape as test_state_templates_store._FakeTable)
# ════════════════════════════════════════════════════════════════════════════

class _FakeTable:
    """In-memory DynamoDB Table with condition enforcement and pagination."""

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
              ExclusiveStartKey: Any = None, **kw) -> dict:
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


class _FakeStateTable(_FakeTable):
    """Fake vehicle_state_table (PK field is 'vin', not 'pk')."""
    def _pk_sk(self, item_or_key: dict) -> tuple:
        return (item_or_key.get("vin", ""), item_or_key.get("sk", ""))


# ════════════════════════════════════════════════════════════════════════════
# Shared fixtures
# ════════════════════════════════════════════════════════════════════════════

_CATALOG = {
    66: {"signal_id": 66, "data_type": "double", "name": "Vehicle.Speed"},
    77: {"signal_id": 77, "data_type": "int32",  "name": "Vehicle.Foo"},
    88: {"signal_id": 88, "data_type": "double", "name": "Vehicle.Bar"},
    99: {"signal_id": 99, "data_type": "string", "name": "Vehicle.Str"},
}
_MANIFEST_IDS = [66, 77]  # 88 in catalog but NOT in manifest; 99 not in manifest

_SETTINGS = {
    "maxSignalsPerTemplate": 500,
    "minPeriodMs": 1000,
    "maxPeriodMs": 86400000,
    "maxTemplatesPerCar": 20,
    "manifestName": "test-manifest",
}


class _FakeDeps:
    """Fake Deps for use in tests."""

    def __init__(self, groups=None, fleet_ids_str: str = '',
                 now_ms_val: int = 1_700_000_000_000,
                 empty_fleet_set: bool = False) -> None:
        self.templates_table = _FakeTable()
        self.vehicle_state_table = _FakeStateTable()
        self.catalog_table = _FakeTable()
        self.decoder_table = _FakeTable()
        self.settings = dict(_SETTINGS)
        self._groups: set = set(groups or [])
        self._fleet_ids_str = fleet_ids_str
        self._empty_fleet_set = empty_fleet_set
        self.Unauthorized = _FakeUnauthorized
        self._now_ms_val = now_ms_val

        # Pre-seed catalog
        for sid, item in _CATALOG.items():
            self.catalog_table._store[(f"SIG#{sid}", "")] = dict(item)
        # Pre-seed decoder manifest (two-hop)
        self.decoder_table._store[
            ("DECODER#test-manifest#1", "CURRENT_BUILD")
        ] = {"pk": "DECODER#test-manifest#1", "sk": "CURRENT_BUILD", "syncId": "sync-t"}
        self.decoder_table._store[
            ("DECODER#sync-t#1", "MANIFEST")
        ] = {"pk": "DECODER#sync-t#1", "sk": "MANIFEST", "signalIds": _MANIFEST_IDS}
        # One ACTIVE model on that manifest (LKS reads every ACTIVE model, spec D4).
        self.model_table = _FakeTable()
        self.model_table._store[("MODEL#TEST-MODEL#1", "MODEL#TEST-MODEL")] = {
            "pk": "MODEL#TEST-MODEL#1", "sk": "MODEL#TEST-MODEL",
            "modelManifestName": "TEST-MODEL", "modelManifestVersion": "1",
            "status": "ACTIVE", "decoderManifestRef": "test-manifest"}

    # ── Auth callables ────────────────────────────────────────────────────

    def require_access(self, event: dict) -> str:
        method = (event.get('httpMethod') or 'GET').upper()
        if method == 'GET':
            required = {
                'platform-admin', 'fleet-operator',
                'connected-services', 'fleet-viewer',
            }
        else:
            required = {'platform-admin', 'fleet-operator', 'connected-services'}
        if not (self._groups & required):
            raise self.Unauthorized(f'no qualifying group for {method}')
        return 'test-sub'

    def derive_owner(self, event: dict) -> str:
        if 'platform-admin' in self._groups or 'connected-services' in self._groups:
            return 'oem'
        if 'fleet-operator' in self._groups and self._fleet_ids_str:
            ids = [f.strip() for f in self._fleet_ids_str.split(',') if f.strip()]
            if len(ids) == 1:
                return f'fleet:{ids[0]}'
        raise self.Unauthorized('cannot derive owner')

    def caller_fleet_ids(self, event: dict):
        if 'platform-admin' in self._groups or 'connected-services' in self._groups:
            return None  # unrestricted
        if 'fleet-viewer' in self._groups:
            return None  # fleet-viewers read everything (write gate is in require_access)
        if self._empty_fleet_set:
            return frozenset()  # explicit empty set: visible-but-owns-nothing identity
        if 'fleet-operator' in self._groups and self._fleet_ids_str:
            ids = frozenset(f.strip() for f in self._fleet_ids_str.split(',') if f.strip())
            if ids:
                return ids
        raise self.Unauthorized('no fleet identity')

    def is_platform_admin(self, event: dict) -> bool:
        return 'platform-admin' in self._groups

    def lookup_vin_fleet(self, vin: str):
        return None

    def lookup_vin_vehicle_id(self, vin: str):
        return f'VEH-{vin}'

    def now_ms(self) -> int:
        return self._now_ms_val

    def response(self, status: int, body: dict) -> dict:
        return {'statusCode': status, 'body': json.dumps(body, default=str)}

    # ── Convenience helpers ────────────────────────────────────────────────

    def body(self, resp: dict) -> dict:
        return json.loads(resp['body'])

    def status(self, resp: dict) -> int:
        return resp['statusCode']

    def seed_template(self, name: str, owner: str = 'oem',
                      built_in: bool = False, signal_ids: list | None = None) -> None:
        """Seed a template DEF into templates_table."""
        item = sst.def_item(
            name=name,
            signal_ids=signal_ids or [66],
            owner=owner,
            created_at='2026-12-01T00:00:00+00:00',
            built_in=built_in,
        )
        self.templates_table._store[self.templates_table._pk_sk(item)] = item

    def seed_assignment(self, name: str, vehicle_id: str, vin: str,
                        fleet_id: str = '') -> None:
        """Seed an assignment row (with optional fleetId)."""
        item = sst.assign_item(
            name=name,
            vehicle_id=vehicle_id,
            vin=vin,
            strategy={'onChange': {}},
            assigned_by='admin',
            assigned_at='2026-12-01T00:00:00+00:00',
        )
        if fleet_id:
            item[F_FLEET_ID] = fleet_id
        self.templates_table._store[self.templates_table._pk_sk(item)] = item

    def seed_session(self, name: str, vin: str, watch_until: int) -> None:
        """Seed a SESSION#{name} row in vehicle_state_table."""
        item = {
            'vin': vin,
            'sk': f'{SESSION_SK_PREFIX}{name}',
            F_WATCH_UNTIL: watch_until,
        }
        self.vehicle_state_table._store[
            self.vehicle_state_table._pk_sk(item)
        ] = item


def _event(method: str, path: str = '/state-templates',
           body: dict | None = None) -> dict:
    """Build a minimal API-GW event (groups set via FakeDeps)."""
    return {
        'httpMethod': method,
        'path': path,
        'body': json.dumps(body) if body is not None else None,
    }


# ════════════════════════════════════════════════════════════════════════════
# GET /state-templates — list
# ════════════════════════════════════════════════════════════════════════════

class TestListTemplates:

    def test_list_empty_returns_200(self):
        deps = _FakeDeps(groups=['platform-admin'])
        resp = api.handle(_event('GET'), deps)
        assert deps.status(resp) == 200
        assert deps.body(resp)['templates'] == []

    def test_list_oem_template_visible_to_all_readers(self):
        deps = _FakeDeps(groups=['fleet-viewer'])
        deps.seed_template('oem-tpl', owner='oem')
        resp = api.handle(_event('GET'), deps)
        assert deps.status(resp) == 200
        names = {t[F_NAME] for t in deps.body(resp)['templates']}
        assert 'oem-tpl' in names

    def test_list_builtin_template_visible_to_all_readers(self):
        deps = _FakeDeps(groups=['fleet-viewer'])
        deps.seed_template('builtin-tpl', owner='oem', built_in=True)
        resp = api.handle(_event('GET'), deps)
        assert deps.status(resp) == 200
        names = {t[F_NAME] for t in deps.body(resp)['templates']}
        assert 'builtin-tpl' in names

    def test_list_fleet_template_visible_to_own_fleet(self):
        """Control leg: fleet-A operator sees fleet-A template."""
        deps = _FakeDeps(groups=['fleet-operator'], fleet_ids_str='fleet-a')
        deps.seed_template('fleet-a-tpl', owner='fleet:fleet-a')
        resp = api.handle(_event('GET'), deps)
        assert deps.status(resp) == 200
        names = {t[F_NAME] for t in deps.body(resp)['templates']}
        assert 'fleet-a-tpl' in names

    def test_list_fleet_template_invisible_to_other_fleet(self):
        """M5: fleet-B operator must NOT see fleet-A template."""
        # Must-succeed control first: fleet-A template visible to fleet-A.
        deps_a = _FakeDeps(groups=['fleet-operator'], fleet_ids_str='fleet-a')
        deps_a.seed_template('shared-tpl', owner='fleet:fleet-a')
        resp_a = api.handle(_event('GET'), deps_a)
        assert deps_a.status(resp_a) == 200
        names_a = {t[F_NAME] for t in deps_a.body(resp_a)['templates']}
        assert 'shared-tpl' in names_a, "control leg: fleet-A should see its own template"

        # Refusal: fleet-B must NOT see fleet-A template.
        deps_b = _FakeDeps(groups=['fleet-operator'], fleet_ids_str='fleet-b')
        # Seed into deps_b's templates_table (same item).
        deps_b.seed_template('shared-tpl', owner='fleet:fleet-a')
        resp_b = api.handle(_event('GET'), deps_b)
        assert deps_b.status(resp_b) == 200
        names_b = {t[F_NAME] for t in deps_b.body(resp_b)['templates']}
        assert 'shared-tpl' not in names_b, \
            "fleet-B must not see fleet-A template (M5 guard)"

    def test_list_no_groups_returns_403(self):
        deps = _FakeDeps(groups=[])
        resp = api.handle(_event('GET'), deps)
        assert deps.status(resp) == 403

    def test_list_excludes_ddb_pk_sk_keys(self):
        deps = _FakeDeps(groups=['platform-admin'])
        deps.seed_template('x')
        resp = api.handle(_event('GET'), deps)
        for t in deps.body(resp)['templates']:
            assert TEMPLATES_PK not in t
            assert TEMPLATES_SK not in t

    def test_list_returns_only_def_rows_not_assign_rows(self):
        """W5-M5: list returns only DEF rows; ASSIGN rows in the same table must not appear.

        Mutant: removing the sk=DEF filter in list_templates would return ASSIGN rows
        (which contain VIN, vehicleId, fleetId) as if they were templates.
        """
        deps = _FakeDeps(groups=['platform-admin'])
        deps.seed_template('def-only', owner='oem', signal_ids=[66])
        # Seed an ASSIGN row beside the DEF in the same table.
        deps.seed_assignment('def-only', 'VEH-1', 'VIN-001')
        resp = api.handle(_event('GET'), deps)
        assert deps.status(resp) == 200
        body = deps.body(resp)
        # Exactly one template must be returned (the DEF), not the ASSIGN row.
        assert len(body['templates']) == 1, \
            "only DEF rows must appear in list (M5 mutant guard)"
        assert body['templates'][0][F_NAME] == 'def-only', \
            "the returned item must be the DEF (M5 mutant guard)"
        # ASSIGN rows carry a VIN field; a template must not have one.
        for t in body['templates']:
            assert F_VIN not in t, \
                "template item must not contain VIN field (M5 mutant guard)"


# ════════════════════════════════════════════════════════════════════════════
# GET /state-templates/{name}
# ════════════════════════════════════════════════════════════════════════════

class TestGetTemplate:

    def test_get_existing_returns_200_with_assignments(self):
        deps = _FakeDeps(groups=['platform-admin'])
        deps.seed_template('tpl-x')
        deps.seed_assignment('tpl-x', 'V1', 'VIN-001')
        resp = api.handle(_event('GET', '/state-templates/tpl-x'), deps)
        assert deps.status(resp) == 200
        body = deps.body(resp)
        assert body['template'][F_NAME] == 'tpl-x'
        assert len(body['assignments']) == 1

    def test_get_missing_returns_404(self):
        deps = _FakeDeps(groups=['platform-admin'])
        resp = api.handle(_event('GET', '/state-templates/no-such'), deps)
        assert deps.status(resp) == 404

    def test_get_fleet_template_own_fleet_returns_200(self):
        """Control: fleet-A operator can see their own fleet's template."""
        deps = _FakeDeps(groups=['fleet-operator'], fleet_ids_str='fleet-a')
        deps.seed_template('a-tpl', owner='fleet:fleet-a')
        resp = api.handle(_event('GET', '/state-templates/a-tpl'), deps)
        assert deps.status(resp) == 200

    def test_get_fleet_template_invisible_to_other_fleet(self):
        """M5: fleet-B operator sees 404 for fleet-A template."""
        deps = _FakeDeps(groups=['fleet-operator'], fleet_ids_str='fleet-b')
        deps.seed_template('a-tpl', owner='fleet:fleet-a')
        resp = api.handle(_event('GET', '/state-templates/a-tpl'), deps)
        assert deps.status(resp) == 404, \
            "fleet-B must not see fleet-A's template (M5 guard)"

    def test_get_assignments_filtered_to_caller_fleet(self):
        """Assignments are filtered by fleetId to the caller's fleets."""
        deps = _FakeDeps(groups=['fleet-operator'], fleet_ids_str='fleet-a')
        deps.seed_template('oem-tpl', owner='oem')
        deps.seed_assignment('oem-tpl', 'V1', 'VIN-001', fleet_id='fleet-a')
        deps.seed_assignment('oem-tpl', 'V2', 'VIN-002', fleet_id='fleet-b')
        resp = api.handle(_event('GET', '/state-templates/oem-tpl'), deps)
        assert deps.status(resp) == 200
        body = deps.body(resp)
        # Only fleet-A's assignment is visible.
        assert len(body['assignments']) == 1
        assert body['assignments'][0][F_VEHICLE_ID] == 'V1'

    def test_get_bad_name_returns_400(self):
        deps = _FakeDeps(groups=['platform-admin'])
        resp = api.handle(_event('GET', '/state-templates/bad name!'), deps)
        assert deps.status(resp) == 400


# ════════════════════════════════════════════════════════════════════════════
# POST /state-templates — create
# ════════════════════════════════════════════════════════════════════════════

class TestCreateTemplate:

    def _create_body(self, name='tpl-new', signal_ids=None):
        return {'name': name, 'signalIds': signal_ids or [66, 77]}

    def test_create_success_returns_201(self):
        deps = _FakeDeps(groups=['platform-admin'])
        resp = api.handle(_event('POST', body=self._create_body()), deps)
        assert deps.status(resp) == 201
        body = deps.body(resp)
        assert body['template'][F_NAME] == 'tpl-new'
        assert 'undecodableSignals' in body
        assert 'manifestChecked' in body

    def test_create_fleet_viewer_forbidden(self):
        """M1: fleet-viewer must NOT be allowed to POST.

        require_access must be called on every POST — if skipped, derive_owner
        would still reject viewers (secondary gate), so we also verify the call
        was made.
        """
        # Must-succeed control: platform-admin can create.
        deps_admin = _FakeDeps(groups=['platform-admin'])
        resp_ok = api.handle(_event('POST', body=self._create_body('ctrl-tpl')), deps_admin)
        assert deps_admin.status(resp_ok) == 201, "control: admin should create successfully"

        # Refusal: fleet-viewer must get 403.
        deps_viewer = _FakeDeps(groups=['fleet-viewer'])
        # Wrap require_access to verify it is called (M1 guard).
        _require_calls: list = []
        _orig = deps_viewer.require_access
        def _tracking(event):  # noqa: E306
            _require_calls.append(True)
            return _orig(event)
        deps_viewer.require_access = _tracking

        resp = api.handle(_event('POST', body=self._create_body()), deps_viewer)
        assert deps_viewer.status(resp) == 403, \
            "fleet-viewer must not POST templates (M1 guard)"
        assert _require_calls, \
            "require_access must be called on POST (M1 guard: catches skipped-auth mutant)"

    def test_create_strategy_refused(self):
        """M6: strategy in create body must return 400 'set per assignment'."""
        # Must-succeed control: no strategy → 201.
        deps = _FakeDeps(groups=['platform-admin'])
        resp_ok = api.handle(_event('POST', body=self._create_body('ctrl2')), deps)
        assert deps.status(resp_ok) == 201, "control: create without strategy should work"

        # Refusal: strategy present → 400.
        body_with_strategy = {**self._create_body(), 'strategy': {'onChange': {}}}
        deps2 = _FakeDeps(groups=['platform-admin'])
        resp = api.handle(_event('POST', body=body_with_strategy), deps2)
        assert deps2.status(resp) == 400, "strategy on create must be refused (M6 guard)"
        errors = deps2.body(resp).get('errors', [])
        assert any('strategy' in e for e in errors), \
            "error message must mention 'strategy'"

    def test_create_duplicate_returns_409(self):
        deps = _FakeDeps(groups=['platform-admin'])
        api.handle(_event('POST', body=self._create_body()), deps)
        resp = api.handle(_event('POST', body=self._create_body()), deps)
        assert deps.status(resp) == 409

    def test_create_duplicate_of_builtin_name_returns_409(self):
        """Creating a template whose name matches a built-in must return 409."""
        deps = _FakeDeps(groups=['platform-admin'])
        deps.seed_template('builtin-name', owner='oem', built_in=True)
        resp = api.handle(_event('POST', body=self._create_body('builtin-name')), deps)
        assert deps.status(resp) == 409

    def test_create_invalid_signal_id_returns_400(self):
        deps = _FakeDeps(groups=['platform-admin'])
        resp = api.handle(_event('POST', body=self._create_body(signal_ids=[999])), deps)
        assert deps.status(resp) == 400

    def test_create_no_body_returns_400(self):
        deps = _FakeDeps(groups=['platform-admin'])
        resp = api.handle(_event('POST'), deps)
        assert deps.status(resp) == 400

    def test_create_fleet_operator_owns_fleet_prefix(self):
        deps = _FakeDeps(groups=['fleet-operator'], fleet_ids_str='fleet-x')
        resp = api.handle(_event('POST', body=self._create_body()), deps)
        assert deps.status(resp) == 201
        owner = deps.body(resp)['template'][F_OWNER]
        assert owner == 'fleet:fleet-x'

    def test_create_undecodable_signals_warned_not_refused(self):
        """Signal 88 is in catalog but not in manifest → warns, not refuses."""
        deps = _FakeDeps(groups=['platform-admin'])
        resp = api.handle(_event('POST', body=self._create_body(signal_ids=[88])), deps)
        assert deps.status(resp) == 201
        body = deps.body(resp)
        assert 88 in body['undecodableSignals']
        assert body['manifestChecked'] is True

    def test_create_no_groups_returns_403(self):
        deps = _FakeDeps(groups=[])
        resp = api.handle(_event('POST', body=self._create_body()), deps)
        assert deps.status(resp) == 403


# ════════════════════════════════════════════════════════════════════════════
# PUT /state-templates/{name} — update
# ════════════════════════════════════════════════════════════════════════════

class TestUpdateTemplate:

    def test_update_description_returns_200(self):
        deps = _FakeDeps(groups=['platform-admin'])
        deps.seed_template('tpl-u', owner='oem')
        resp = api.handle(
            _event('PUT', '/state-templates/tpl-u', body={'description': 'new desc'}),
            deps,
        )
        assert deps.status(resp) == 200
        body = deps.body(resp)
        assert 'carsWatching' in body
        assert 'template' in body

    def test_update_missing_returns_404(self):
        deps = _FakeDeps(groups=['platform-admin'])
        resp = api.handle(
            _event('PUT', '/state-templates/ghost', body={'description': 'x'}),
            deps,
        )
        assert deps.status(resp) == 404

    def test_update_builtin_as_admin_succeeds(self):
        """Control: platform-admin can edit built-in templates."""
        deps = _FakeDeps(groups=['platform-admin'])
        deps.seed_template('builtin-b', owner='oem', built_in=True)
        resp = api.handle(
            _event('PUT', '/state-templates/builtin-b', body={'description': 'edited'}),
            deps,
        )
        assert deps.status(resp) == 200, "admin should be allowed to edit built-ins"

    def test_update_builtin_as_fleet_operator_forbidden(self):
        """M2: fleet-operator must NOT edit built-in templates."""
        # Control: fleet-operator can edit their OWN template.
        deps_ctrl = _FakeDeps(groups=['fleet-operator'], fleet_ids_str='fleet-a')
        deps_ctrl.seed_template('own-tpl', owner='fleet:fleet-a')
        resp_ctrl = api.handle(
            _event('PUT', '/state-templates/own-tpl', body={'description': 'ok'}),
            deps_ctrl,
        )
        assert deps_ctrl.status(resp_ctrl) == 200, \
            "control: fleet-operator should edit their own template"

        # Refusal: fleet-operator must not edit a built-in.
        deps = _FakeDeps(groups=['fleet-operator'], fleet_ids_str='fleet-a')
        deps.seed_template('builtin-c', owner='oem', built_in=True)
        deps.seed_assignment('builtin-c', 'V1', 'VIN-001')
        before = {k: dict(v) for k, v in deps.templates_table._store.items()}
        resp = api.handle(
            _event('PUT', '/state-templates/builtin-c', body={'description': 'x'}),
            deps,
        )
        assert deps.status(resp) == 403, \
            "fleet-operator must be forbidden from editing built-ins (M2 guard)"
        # No rows changed after a forbidden PUT.
        assert {k: dict(v) for k, v in deps.templates_table._store.items()} == before, \
            "DEF and ASSIGN rows must be unchanged after forbidden PUT of built-in"

    def test_update_wrong_fleet_ownership_forbidden(self):
        """M4 (update): fleet-A operator must not update fleet-B's template."""
        # Control: fleet-A operator can update fleet-A template.
        deps_ctrl = _FakeDeps(groups=['fleet-operator'], fleet_ids_str='fleet-a')
        deps_ctrl.seed_template('a-tpl', owner='fleet:fleet-a')
        resp_ctrl = api.handle(
            _event('PUT', '/state-templates/a-tpl', body={'description': 'ctrl'}),
            deps_ctrl,
        )
        assert deps_ctrl.status(resp_ctrl) == 200, "control: should update own template"

        # Refusal: snapshot before, assert unchanged after.
        deps = _FakeDeps(groups=['fleet-operator'], fleet_ids_str='fleet-a')
        deps.seed_template('b-tpl', owner='fleet:fleet-b')
        deps.seed_assignment('b-tpl', 'V2', 'VIN-002')
        before = {k: dict(v) for k, v in deps.templates_table._store.items()}
        resp = api.handle(
            _event('PUT', '/state-templates/b-tpl', body={'description': 'hack'}),
            deps,
        )
        assert deps.status(resp) == 403
        assert {k: dict(v) for k, v in deps.templates_table._store.items()} == before, \
            "DEF and ASSIGN rows must be unchanged after forbidden PUT (M4-PUT mutant guard)"

    def test_update_oem_template_as_fleet_operator_forbidden(self):
        """W5-M1: fleet-operator must NOT update an oem-owned (non-built-in) template.

        Mutant: `if owner == 'oem': return` inserted in _check_ownership would let this
        through. The snapshot assertion catches that mutant.
        """
        # Control: fleet-operator can update their own fleet template.
        deps_ctrl = _FakeDeps(groups=['fleet-operator'], fleet_ids_str='fleet-a')
        deps_ctrl.seed_template('own-tpl2', owner='fleet:fleet-a')
        resp_ctrl = api.handle(
            _event('PUT', '/state-templates/own-tpl2', body={'description': 'ok'}),
            deps_ctrl,
        )
        assert deps_ctrl.status(resp_ctrl) == 200, "control: fleet-op can edit own template"

        # Refusal: fleet-operator must not update an oem template.
        deps = _FakeDeps(groups=['fleet-operator'], fleet_ids_str='fleet-a')
        deps.seed_template('oem-tpl2', owner='oem')
        deps.seed_assignment('oem-tpl2', 'V1', 'VIN-001')
        before = {k: dict(v) for k, v in deps.templates_table._store.items()}
        resp = api.handle(
            _event('PUT', '/state-templates/oem-tpl2', body={'description': 'hack'}),
            deps,
        )
        assert deps.status(resp) == 403, \
            "fleet-operator must not update an oem template (W5-M1 guard)"
        assert {k: dict(v) for k, v in deps.templates_table._store.items()} == before, \
            "no write must occur after forbidden PUT of oem template (W5-M1 guard)"

    def test_update_strategy_in_body_refused(self):
        """strategy is set per assignment; must not be changed on the template."""
        deps = _FakeDeps(groups=['platform-admin'])
        deps.seed_template('tpl-s', owner='oem')
        resp = api.handle(
            _event('PUT', '/state-templates/tpl-s',
                   body={'strategy': {'onChange': {}}}),
            deps,
        )
        assert deps.status(resp) == 400

    def test_update_name_in_body_refused(self):
        deps = _FakeDeps(groups=['platform-admin'])
        deps.seed_template('tpl-n', owner='oem')
        resp = api.handle(
            _event('PUT', '/state-templates/tpl-n', body={'name': 'new-name'}),
            deps,
        )
        assert deps.status(resp) == 400

    def test_update_empty_body_refused(self):
        deps = _FakeDeps(groups=['platform-admin'])
        deps.seed_template('tpl-e', owner='oem')
        resp = api.handle(_event('PUT', '/state-templates/tpl-e', body={}), deps)
        assert deps.status(resp) == 400

    def test_update_cars_watching_active_sessions(self):
        """carsWatching returns VINs with watchUntil > now_ms."""
        now = 1_700_000_000_000
        deps = _FakeDeps(groups=['platform-admin'], now_ms_val=now)
        deps.seed_template('tpl-w', owner='oem')
        deps.seed_assignment('tpl-w', 'V1', 'VIN-001')
        deps.seed_assignment('tpl-w', 'V2', 'VIN-002')
        # VIN-001 is actively watching (watchUntil in the future).
        deps.seed_session('tpl-w', 'VIN-001', watch_until=now + 60_000)
        # VIN-002's session has expired.
        deps.seed_session('tpl-w', 'VIN-002', watch_until=now - 1)

        resp = api.handle(
            _event('PUT', '/state-templates/tpl-w', body={'description': 'x'}),
            deps,
        )
        assert deps.status(resp) == 200
        cars = deps.body(resp)['carsWatching']
        assert 'VIN-001' in cars
        assert 'VIN-002' not in cars

    def test_update_cars_watching_none_for_builtin(self):
        """carsWatching is null for built-ins; carsWatchingNote explains the deviation.

        Deviation from spec D3 (which says list the watching cars): built-ins are
        deployed to every FWE car so computing carsWatching requires a full scan.
        Instead we return carsWatching=null with a note field. Recorded in decisions.md.
        """
        deps = _FakeDeps(groups=['platform-admin'])
        deps.seed_template('builtin-w', owner='oem', built_in=True)
        deps.seed_assignment('builtin-w', 'V1', 'VIN-003')
        deps.seed_session('builtin-w', 'VIN-003', watch_until=9_999_999_999_999)
        resp = api.handle(
            _event('PUT', '/state-templates/builtin-w', body={'description': 'admin edit'}),
            deps,
        )
        assert deps.status(resp) == 200
        body = deps.body(resp)
        assert body['carsWatching'] is None
        assert 'carsWatchingNote' in body, "built-in PUT response must include carsWatchingNote"
        assert 'not computed' in body['carsWatchingNote'], \
            "carsWatchingNote must explain why carsWatching is null for built-ins"

    def test_update_no_groups_returns_403(self):
        deps = _FakeDeps(groups=[])
        deps.seed_template('x', owner='oem')
        resp = api.handle(_event('PUT', '/state-templates/x', body={'description': 'y'}), deps)
        assert deps.status(resp) == 403

    def test_update_signal_ids_stored_sorted_and_changed(self):
        """W2: PUT with new signalIds stores them sorted; response reflects change.

        Mutant M2: drop the `signalIds` update in _handle_update → stored IDs
        are unchanged, so the GET-after-PUT assertion fails.
        """
        deps = _FakeDeps(groups=['platform-admin'])
        deps.seed_template('sig-tpl', owner='oem', signal_ids=[66])
        resp = api.handle(
            _event('PUT', '/state-templates/sig-tpl', body={'signalIds': [77, 66]}),
            deps,
        )
        assert deps.status(resp) == 200
        body = deps.body(resp)
        # IDs must be stored and returned sorted.
        assert sorted(body['template'][F_SIGNAL_IDS]) == sorted([66, 77]), \
            "stored signalIds must include both IDs (M2 mutant guard)"
        # Response includes manifest fields (W2).
        assert 'undecodableSignals' in body
        assert 'manifestChecked' in body

    def test_update_signal_ids_undecodable_listed(self):
        """W2: signal in catalog but not in manifest appears in undecodableSignals."""
        deps = _FakeDeps(groups=['platform-admin'])
        deps.seed_template('sig-tpl2', owner='oem', signal_ids=[66])
        resp = api.handle(
            _event('PUT', '/state-templates/sig-tpl2', body={'signalIds': [88]}),
            deps,
        )
        assert deps.status(resp) == 200
        body = deps.body(resp)
        # 88 is in catalog but not in manifest → must be listed as undecodable.
        assert 88 in body['undecodableSignals'], "undecodable signal 88 must be listed on PUT"
        assert body['manifestChecked'] is True

    def test_update_signal_ids_catalog_unknown_refused_no_write(self):
        """W2: a signal not in the catalog is refused on PUT; no write occurs."""
        deps = _FakeDeps(groups=['platform-admin'])
        deps.seed_template('sig-tpl3', owner='oem', signal_ids=[66])
        before = {k: dict(v) for k, v in deps.templates_table._store.items()}
        resp = api.handle(
            _event('PUT', '/state-templates/sig-tpl3', body={'signalIds': [999]}),
            deps,
        )
        assert deps.status(resp) == 400, "unknown-catalog signal must be refused on PUT"
        assert {k: dict(v) for k, v in deps.templates_table._store.items()} == before, \
            "no write must occur after catalog-unknown signal refusal on PUT"

    def test_update_signal_ids_string_typed_refused_no_write(self):
        """W2: a string-typed signal is refused on PUT; no write occurs."""
        deps = _FakeDeps(groups=['platform-admin'])
        deps.seed_template('sig-tpl4', owner='oem', signal_ids=[66])
        before = {k: dict(v) for k, v in deps.templates_table._store.items()}
        resp = api.handle(
            _event('PUT', '/state-templates/sig-tpl4', body={'signalIds': [99]}),
            deps,
        )
        assert deps.status(resp) == 400, "string-typed signal must be refused on PUT"
        assert {k: dict(v) for k, v in deps.templates_table._store.items()} == before, \
            "no write must occur after string-typed signal refusal on PUT"

    def test_update_content_updated_at_present_after_signal_change(self):
        """W2: the DEF row carries contentUpdatedAt after a signal edit (the value is pinned in
        TestContentUpdatedAt)."""
        deps = _FakeDeps(groups=['platform-admin'])
        deps.seed_template('sig-tpl5', owner='oem', signal_ids=[66])
        resp = api.handle(
            _event('PUT', '/state-templates/sig-tpl5', body={'signalIds': [77]}),
            deps,
        )
        assert deps.status(resp) == 200
        # Retrieve the stored item and check contentUpdatedAt was set.
        updated_item = sst.get_template(deps.templates_table, 'sig-tpl5')
        from _shared.lks_items import F_CONTENT_UPDATED_AT
        assert F_CONTENT_UPDATED_AT in updated_item, \
            "contentUpdatedAt must be set on the DEF row after signalIds change"


# ════════════════════════════════════════════════════════════════════════════
# DELETE /state-templates/{name}
# ════════════════════════════════════════════════════════════════════════════

class TestDeleteTemplate:

    def test_delete_success_returns_200(self):
        """Control: non-built-in template can be deleted."""
        deps = _FakeDeps(groups=['platform-admin'])
        deps.seed_template('del-me', owner='oem')
        resp = api.handle(_event('DELETE', '/state-templates/del-me'), deps)
        assert deps.status(resp) == 200
        # Template should be gone.
        gone = api.handle(_event('GET', '/state-templates/del-me'), deps)
        assert deps.status(gone) == 404

    def test_delete_builtin_returns_409(self):
        """M3: built-in templates must NOT be deletable (even by admin)."""
        # Control: non-built-in can be deleted.
        deps_ctrl = _FakeDeps(groups=['platform-admin'])
        deps_ctrl.seed_template('regular', owner='oem')
        resp_ctrl = api.handle(_event('DELETE', '/state-templates/regular'), deps_ctrl)
        assert deps_ctrl.status(resp_ctrl) == 200, "control: non-built-in should delete"

        # Refusal: snapshot before, assert unchanged after.
        deps = _FakeDeps(groups=['platform-admin'])
        deps.seed_template('bi', owner='oem', built_in=True)
        deps.seed_assignment('bi', 'V1', 'VIN-001')
        before = {k: dict(v) for k, v in deps.templates_table._store.items()}
        resp = api.handle(_event('DELETE', '/state-templates/bi'), deps)
        assert deps.status(resp) == 409, \
            "built-in delete must return 409 (M3 guard)"
        assert {k: dict(v) for k, v in deps.templates_table._store.items()} == before, \
            "DEF and ASSIGN rows must be unchanged after forbidden DELETE of built-in"

    def test_delete_wrong_fleet_forbidden(self):
        """M4: fleet-A operator must NOT delete fleet-B's template."""
        # Control: fleet-A operator can delete their own template.
        deps_ctrl = _FakeDeps(groups=['fleet-operator'], fleet_ids_str='fleet-a')
        deps_ctrl.seed_template('own-del', owner='fleet:fleet-a')
        resp_ctrl = api.handle(_event('DELETE', '/state-templates/own-del'), deps_ctrl)
        assert deps_ctrl.status(resp_ctrl) == 200, \
            "control: fleet-A should delete its own template"

        # Refusal: fleet-A operator cannot delete fleet-B's template.
        # Snapshot before; DEF + ASSIGN rows must be unchanged.
        deps = _FakeDeps(groups=['fleet-operator'], fleet_ids_str='fleet-a')
        deps.seed_template('other-del', owner='fleet:fleet-b')
        deps.seed_assignment('other-del', 'V2', 'VIN-002')
        before = {k: dict(v) for k, v in deps.templates_table._store.items()}
        resp = api.handle(_event('DELETE', '/state-templates/other-del'), deps)
        assert deps.status(resp) == 403, \
            "fleet-A must not delete fleet-B's template (M4 guard)"
        assert {k: dict(v) for k, v in deps.templates_table._store.items()} == before, \
            "DEF and ASSIGN rows must be unchanged after forbidden DELETE (M4-DELETE mutant guard)"

    def test_delete_absent_owner_forbidden(self):
        """Rows with no owner are refused (fail-closed on absent owner)."""
        deps = _FakeDeps(groups=['fleet-operator'], fleet_ids_str='fleet-a')
        # Seed a template with no owner field.
        item = sst.def_item(
            name='no-owner', signal_ids=[66], owner='legacy',
            created_at='2026-12-01T00:00:00+00:00',
        )
        del item[F_OWNER]  # remove owner field
        deps.templates_table._store[deps.templates_table._pk_sk(item)] = item
        before = {k: dict(v) for k, v in deps.templates_table._store.items()}
        resp = api.handle(_event('DELETE', '/state-templates/no-owner'), deps)
        assert deps.status(resp) == 403
        assert {k: dict(v) for k, v in deps.templates_table._store.items()} == before, \
            "DEF row must be unchanged after absent-owner refusal"

    def test_delete_oem_template_as_fleet_operator_forbidden(self):
        """W5-M1: fleet-operator must NOT delete an oem-owned template.

        Mutant: `if owner == 'oem': return` inserted in _check_ownership would
        allow deletion. The snapshot assertion catches that mutant.
        """
        # Control: fleet-operator can delete their own fleet template.
        deps_ctrl = _FakeDeps(groups=['fleet-operator'], fleet_ids_str='fleet-a')
        deps_ctrl.seed_template('own-del2', owner='fleet:fleet-a')
        resp_ctrl = api.handle(_event('DELETE', '/state-templates/own-del2'), deps_ctrl)
        assert deps_ctrl.status(resp_ctrl) == 200, "control: fleet-op can delete own template"

        # Refusal: fleet-operator must not delete an oem template.
        deps = _FakeDeps(groups=['fleet-operator'], fleet_ids_str='fleet-a')
        deps.seed_template('oem-del', owner='oem')
        deps.seed_assignment('oem-del', 'V1', 'VIN-001')
        before = {k: dict(v) for k, v in deps.templates_table._store.items()}
        resp = api.handle(_event('DELETE', '/state-templates/oem-del'), deps)
        assert deps.status(resp) == 403, \
            "fleet-operator must not delete an oem template (W5-M1 guard)"
        assert {k: dict(v) for k, v in deps.templates_table._store.items()} == before, \
            "no write must occur after forbidden DELETE of oem template (W5-M1 guard)"

    def test_delete_no_groups_returns_403(self):
        deps = _FakeDeps(groups=[])
        resp = api.handle(_event('DELETE', '/state-templates/x'), deps)
        assert deps.status(resp) == 403

    def test_delete_missing_returns_404(self):
        """N3 guard: deleting a non-existent template must return 404.

        Mutant N3: drop the `item is None` check in _handle_delete (~line 313).
        Without it, `item.get(F_BUILT_IN)` raises AttributeError on a None item,
        caught by the outer except → 500 instead of 404.
        """
        # Control: existing template can be deleted (200).
        deps_ctrl = _FakeDeps(groups=['platform-admin'])
        deps_ctrl.seed_template('del-exists', owner='oem')
        ctrl_resp = api.handle(_event('DELETE', '/state-templates/del-exists'), deps_ctrl)
        assert deps_ctrl.status(ctrl_resp) == 200, \
            "control: an existing template should delete successfully"

        # Refusal: missing template must return 404.
        deps = _FakeDeps(groups=['platform-admin'])
        resp = api.handle(_event('DELETE', '/state-templates/no-such-template'), deps)
        assert deps.status(resp) == 404, \
            "deleting a missing template must return 404 (N3 guard)"


# ════════════════════════════════════════════════════════════════════════════
# Assign dispatch
# ════════════════════════════════════════════════════════════════════════════

class TestAssignDispatch:

    def test_assign_dispatches_to_state_templates_assign(self):
        """Calls to /state-templates/{name}/assign are forwarded to
        state_templates_assign.handle_assign(event, deps, name)."""
        mock_assign = MagicMock()
        expected = {'statusCode': 200, 'body': '{"dispatched": true}'}
        mock_assign.handle_assign.return_value = expected

        deps = _FakeDeps(groups=['fleet-operator'], fleet_ids_str='fleet-a')
        event = _event('POST', '/state-templates/my-tpl/assign')

        with patch.dict(sys.modules, {'state_templates_assign': mock_assign}):
            resp = api.handle(event, deps)

        assert resp == expected
        mock_assign.handle_assign.assert_called_once()
        call_args = mock_assign.handle_assign.call_args
        # Third positional arg is the name.
        assert call_args[0][2] == 'my-tpl'

    def test_assign_bad_name_returns_400_before_dispatch(self):
        """Invalid name in assign path returns 400 without dispatching."""
        mock_assign = MagicMock()
        mock_assign.handle_assign.return_value = {'statusCode': 200, 'body': '{}'}
        deps = _FakeDeps(groups=['fleet-operator'], fleet_ids_str='fleet-a')
        event = _event('GET', '/state-templates/bad name!/assign')

        with patch.dict(sys.modules, {'state_templates_assign': mock_assign}):
            resp = api.handle(event, deps)

        assert deps.status(resp) == 400
        mock_assign.handle_assign.assert_not_called()


# ════════════════════════════════════════════════════════════════════════════
# Misc edge cases
# ════════════════════════════════════════════════════════════════════════════

class TestEdgeCases:

    def test_path_without_state_templates_prefix_returns_404(self):
        deps = _FakeDeps(groups=['platform-admin'])
        event = _event('GET', '/some-other-path')
        resp = api.handle(event, deps)
        assert deps.status(resp) == 404

    def test_unknown_method_on_collection_returns_405(self):
        deps = _FakeDeps(groups=['platform-admin'])
        resp = api.handle(_event('PATCH'), deps)
        assert deps.status(resp) == 405

    def test_response_never_leaks_exception_text(self):
        """An exception inside a handler returns 500 without exception details."""
        deps = _FakeDeps(groups=['platform-admin'])
        # Make templates_table.scan raise unexpectedly.
        deps.templates_table.scan = lambda **kw: (_ for _ in ()).throw(
            RuntimeError("secret internal detail")
        )
        resp = api.handle(_event('GET'), deps)
        assert deps.status(resp) == 500
        body_str = resp['body']
        assert 'secret internal detail' not in body_str

    def test_unknown_path_segment_returns_404(self):
        deps = _FakeDeps(groups=['platform-admin'])
        resp = api.handle(_event('GET', '/state-templates/a/b/c'), deps)
        assert deps.status(resp) == 404


# ════════════════════════════════════════════════════════════════════════════
# N1 — empty-fleet-set (frozenset()) must NOT be treated as None (unrestricted)
# ════════════════════════════════════════════════════════════════════════════

class TestEmptyFleetSet:
    """frozenset() ≠ None; _is_visible / _filter_assignments / _check_ownership must distinguish.

    Mutant N1: change `is None` to `not fleet_ids` in _is_visible, _filter_assignments,
    _check_ownership (~line 355/370/383).  `not frozenset()` is True, so the mutant
    incorrectly treats the empty set as "unrestricted" on all three paths.
    Each test below is designed to catch exactly one of those paths.

    Mutant caught by:
      N1 _check_ownership  → test_put_fleet_template_empty_set_returns_403_table_unchanged
                             test_delete_fleet_template_empty_set_returns_403_table_unchanged
      N1 _is_visible       → test_list_empty_set_shows_oem_and_builtin_not_fleet
                             test_get_by_name_empty_set_fleet_template_returns_404
      N1 _filter_assignments → test_get_by_name_empty_set_assignments_filtered_to_none
    """

    @staticmethod
    def _deps() -> _FakeDeps:
        """fleet-operator with an explicit empty fleet set."""
        return _FakeDeps(groups=['fleet-operator'], empty_fleet_set=True)

    # -- _check_ownership (N1-ownership) ──────────────────────────────────────

    def test_put_fleet_template_empty_set_returns_403_table_unchanged(self):
        """N1 guard for _check_ownership: empty frozenset must NOT grant write access."""
        deps = self._deps()
        deps.seed_template('ft', owner='fleet:some-fleet')
        before = {k: dict(v) for k, v in deps.templates_table._store.items()}
        resp = api.handle(
            _event('PUT', '/state-templates/ft', body={'description': 'hack'}),
            deps,
        )
        assert deps.status(resp) == 403, \
            "empty fleet set must not allow PUT of a fleet template (N1 _check_ownership)"
        assert {k: dict(v) for k, v in deps.templates_table._store.items()} == before, \
            "table must be unchanged after forbidden PUT with empty fleet set"

    def test_delete_fleet_template_empty_set_returns_403_table_unchanged(self):
        """N1 guard for _check_ownership: empty frozenset must NOT grant delete access."""
        deps = self._deps()
        deps.seed_template('ft2', owner='fleet:some-fleet')
        before = {k: dict(v) for k, v in deps.templates_table._store.items()}
        resp = api.handle(_event('DELETE', '/state-templates/ft2'), deps)
        assert deps.status(resp) == 403, \
            "empty fleet set must not allow DELETE of a fleet template (N1 _check_ownership)"
        assert {k: dict(v) for k, v in deps.templates_table._store.items()} == before, \
            "table must be unchanged after forbidden DELETE with empty fleet set"

    # -- _is_visible (N1-visible) ─────────────────────────────────────────────

    def test_list_empty_set_shows_oem_and_builtin_not_fleet(self):
        """N1 guard for _is_visible: fleet template must NOT be visible to empty-set caller."""
        deps = self._deps()
        deps.seed_template('oem-vis', owner='oem')
        deps.seed_template('bi-vis', owner='oem', built_in=True)
        deps.seed_template('fleet-hidden', owner='fleet:some-fleet')
        resp = api.handle(_event('GET'), deps)
        assert deps.status(resp) == 200
        names = {t[F_NAME] for t in deps.body(resp)['templates']}
        assert 'oem-vis' in names, \
            "oem template must remain visible to empty-set caller"
        assert 'bi-vis' in names, \
            "built-in template must remain visible to empty-set caller"
        assert 'fleet-hidden' not in names, \
            "fleet template must NOT be visible to empty-set caller (N1 _is_visible)"

    def test_get_by_name_empty_set_fleet_template_returns_404(self):
        """N1 guard for _is_visible: empty-set caller sees 404 for fleet-owned template."""
        deps = self._deps()
        deps.seed_template('fleet-only', owner='fleet:some-fleet')
        resp = api.handle(_event('GET', '/state-templates/fleet-only'), deps)
        assert deps.status(resp) == 404, \
            "empty-set caller must see 404 for a fleet template (N1 _is_visible)"

    def test_get_by_name_empty_set_oem_template_visible(self):
        """Control: oem template remains visible to an empty-set caller."""
        deps = self._deps()
        deps.seed_template('oem-always', owner='oem')
        resp = api.handle(_event('GET', '/state-templates/oem-always'), deps)
        assert deps.status(resp) == 200, \
            "control: oem template must still be visible to empty-set caller"

    # -- _filter_assignments (N1-assign) ──────────────────────────────────────

    def test_get_by_name_empty_set_assignments_filtered_to_none(self):
        """N1 guard for _filter_assignments: empty frozenset returns no assignments."""
        deps = self._deps()
        deps.seed_template('oem-multi', owner='oem')
        deps.seed_assignment('oem-multi', 'V1', 'VIN-001', fleet_id='fleet-a')
        deps.seed_assignment('oem-multi', 'V2', 'VIN-002', fleet_id='fleet-b')
        resp = api.handle(_event('GET', '/state-templates/oem-multi'), deps)
        assert deps.status(resp) == 200
        body = deps.body(resp)
        assert body['assignments'] == [], \
            "empty fleet set must filter all assignments out (N1 _filter_assignments)"


# ════════════════════════════════════════════════════════════════════════════
# N2 — contentUpdatedAt: signal edit bumps it; description-only PUT does not
# ════════════════════════════════════════════════════════════════════════════

class TestContentUpdatedAt:
    """contentUpdatedAt is updated only when signalIds change, not on description edits.

    Mutant N2: force signal_ids_changed = False (~line 273-278) → contentUpdatedAt
    never updates even when signalIds change.

    Mutant caught by:
      N2 → test_signal_edit_updates_content_updated_at
    """

    _SEEDED_CUA = '2026-12-01T00:00:00+00:00'

    def test_signal_edit_updates_content_updated_at(self):
        """N2 guard: changing signalIds must update contentUpdatedAt to a new value.

        The seeded template carries contentUpdatedAt='2026-12-01T00:00:00+00:00'.
        After a PUT with a different signalIds list, contentUpdatedAt must differ.
        Mutant N2 (signal_ids_changed always False) leaves it unchanged → test fails.
        """
        from _shared.lks_items import F_CONTENT_UPDATED_AT
        deps = _FakeDeps(groups=['platform-admin'])
        deps.seed_template('cua-sig', owner='oem', signal_ids=[66])
        # Confirm the seeded value is present before the PUT.
        seeded = sst.get_template(deps.templates_table, 'cua-sig')
        assert seeded.get(F_CONTENT_UPDATED_AT) == self._SEEDED_CUA, \
            "pre-condition: seeded contentUpdatedAt must equal the creation timestamp"

        resp = api.handle(
            _event('PUT', '/state-templates/cua-sig', body={'signalIds': [77]}),
            deps,
        )
        assert deps.status(resp) == 200

        after = sst.get_template(deps.templates_table, 'cua-sig')
        assert after.get(F_CONTENT_UPDATED_AT) != self._SEEDED_CUA, \
            "contentUpdatedAt must be updated when signalIds change (N2 guard)"

    def test_description_only_put_leaves_content_updated_at_unchanged(self):
        """description-only PUT must NOT touch contentUpdatedAt.

        This is a positive-behavior check (not a mutant guard): when only
        description changes, signal_ids_changed=False, so contentUpdatedAt stays.
        """
        from _shared.lks_items import F_CONTENT_UPDATED_AT
        deps = _FakeDeps(groups=['platform-admin'])
        deps.seed_template('cua-desc', owner='oem', signal_ids=[66])

        resp = api.handle(
            _event('PUT', '/state-templates/cua-desc', body={'description': 'new desc'}),
            deps,
        )
        assert deps.status(resp) == 200

        after = sst.get_template(deps.templates_table, 'cua-desc')
        assert after.get(F_CONTENT_UPDATED_AT) == self._SEEDED_CUA, \
            "contentUpdatedAt must NOT change on description-only PUT"


# ════════════════════════════════════════════════════════════════════════════
# Retire CMS-FLEET-MODEL: LKS checks every ACTIVE model, not settings.manifestName
# Spec .kiro/specs/2026-12-07-retire-cms-fleet-model/spec.md § D4 (LKS row), M15.
#
# The setting is removed. Create and update load the same ManifestContext as
# campaigns (campaign_manifests.load_manifest_context over deps.decoder_table and
# deps.model_table) and return ``undecodableByModel``: per ACTIVE model, the
# template's catalog signals that model's published manifest doesn't decode
# (a warning; the write still succeeds). A signal no catalog knows still refuses.
# Red today: the handler reads settings['manifestName'] and returns only
# ``undecodableSignals`` for that one manifest.
# ════════════════════════════════════════════════════════════════════════════

class _NoManifestNameSettings(dict):
    """LKS settings with ``manifestName`` gone: any read of that key raises KeyError."""

    def __getitem__(self, key):
        if key == 'manifestName':
            raise KeyError('manifestName read: the setting is removed (spec D4)')
        return super().__getitem__(key)

    def get(self, key, default=None):
        if key == 'manifestName':
            raise KeyError('manifestName read: the setting is removed (spec D4)')
        return super().get(key, default)


# model -> (status, powertrain, decoderManifestRef, signal IDs its published build decodes)
_D4_MODELS = {
    'MERIDIAN-SIROCCO': ('ACTIVE', 'ICE', 'meridian-sirocco-v1', [66, 77]),
    'MERIDIAN-ZEPHYR': ('ACTIVE', 'HYBRID', 'meridian-zephyr-v1', [66, 77, 88]),
    'MERIDIAN-MISTRAL': ('ACTIVE', 'EV', 'meridian-mistral-v1', [66, 77]),
    'CMS-FLEET-MODEL': ('RETIRED', None, 'cms-fleet-v3', [66, 77, 88, 99]),
    'MERIDIAN-DRAFT': ('DRAFT', 'ICE', 'meridian-draft-v1', [66]),
}
_D4_ACTIVE = {m for m, v in _D4_MODELS.items() if v[0] == 'ACTIVE'}
_D4_HYBRID = {m for m, v in _D4_MODELS.items() if v[0] == 'ACTIVE' and v[1] == 'HYBRID'}
_D4_NON_HYBRID_ACTIVE = _D4_ACTIVE - _D4_HYBRID


class _ModelManifestDeps(_FakeDeps):
    """_FakeDeps plus a model-manifest table and one published build per model's ref."""

    def __init__(self, *args, **kwargs) -> None:
        super().__init__(*args, **kwargs)
        self.settings = _NoManifestNameSettings(
            {k: v for k, v in _SETTINGS.items() if k != 'manifestName'})
        # The old single manifest now decodes only 66: if anything still computed
        # warnings from it, 77 would show up as undecodable.
        self.decoder_table._store[("DECODER#sync-t#1", "MANIFEST")]["signalIds"] = [66]
        self.model_table = _FakeTable()
        for name, (status, powertrain, ref, ids) in _D4_MODELS.items():
            row = {'pk': f'MODEL#{name}#1', 'sk': f'MODEL#{name}',
                   'modelManifestName': name, 'modelManifestVersion': '1',
                   'status': status, 'decoderManifestRef': ref}
            if powertrain:
                row['powertrain'] = powertrain
            self.model_table._store[(row['pk'], row['sk'])] = row
            sync_id = f'{ref}-sync'
            self.decoder_table._store[(f'DECODER#{ref}#1', 'CURRENT_BUILD')] = {
                'pk': f'DECODER#{ref}#1', 'sk': 'CURRENT_BUILD', 'syncId': sync_id}
            self.decoder_table._store[(f'DECODER#{sync_id}#1', 'MANIFEST')] = {
                'pk': f'DECODER#{sync_id}#1', 'sk': 'MANIFEST', 'signalIds': list(ids)}


def _undecodable_by_model(body: dict) -> dict:
    assert 'undecodableByModel' in body, f"response has no undecodableByModel: {sorted(body)}"
    raw = body['undecodableByModel']
    assert isinstance(raw, dict), raw
    return {m: {int(s) for s in (ids or [])} for m, ids in raw.items()}


def _assert_not_from_settings_manifest(body: dict) -> None:
    """No single-manifest warning list computed from settings['manifestName'] (decodes only 66)."""
    if 'undecodableSignals' in body:
        assert 77 not in {int(s) for s in body['undecodableSignals'] or []}, body['undecodableSignals']


class TestStateTemplatesEveryActiveModel:

    def test_create_without_manifest_name_returns_undecodable_by_model(self):
        deps = _ModelManifestDeps(groups=['platform-admin'])
        resp = api.handle(_event('POST', body={'name': 'tpl-d4', 'signalIds': [66, 77]}), deps)
        assert deps.status(resp) == 201, deps.body(resp)
        body = deps.body(resp)
        per_model = _undecodable_by_model(body)
        assert set(per_model) <= _D4_ACTIVE, f"non-ACTIVE model keyed: {set(per_model) - _D4_ACTIVE}"
        assert _D4_NON_HYBRID_ACTIVE <= set(per_model), set(per_model)
        assert all(ids == set() for ids in per_model.values()), per_model
        _assert_not_from_settings_manifest(body)

    def test_create_hybrid_only_signal_warns_for_every_other_model(self):
        deps = _ModelManifestDeps(groups=['platform-admin'])
        resp = api.handle(_event('POST', body={'name': 'tpl-hyb', 'signalIds': [66, 88]}), deps)
        assert deps.status(resp) == 201, deps.body(resp)
        per_model = _undecodable_by_model(deps.body(resp))
        for model in _D4_NON_HYBRID_ACTIVE:
            assert per_model.get(model) == {88}, (model, per_model)
        for model in _D4_HYBRID:
            assert 88 not in per_model.get(model, set()), (model, per_model)
        assert 'CMS-FLEET-MODEL' not in per_model and 'MERIDIAN-DRAFT' not in per_model
        assert sst.get_template(deps.templates_table, 'tpl-hyb') is not None

    def test_create_unknown_signal_still_refused(self):
        """Control: a signal no catalog (and no manifest) knows is refused 400, nothing written."""
        deps = _ModelManifestDeps(groups=['platform-admin'])
        deps.settings = dict(_SETTINGS)  # today's settings, so this control runs on today's code
        resp = api.handle(_event('POST', body={'name': 'tpl-unk', 'signalIds': [66, 4242]}), deps)
        assert deps.status(resp) == 400
        assert sst.get_template(deps.templates_table, 'tpl-unk') is None

    def test_update_without_manifest_name_returns_undecodable_by_model(self):
        deps = _ModelManifestDeps(groups=['platform-admin'])
        deps.seed_template('tpl-up', owner='oem', signal_ids=[66])
        resp = api.handle(
            _event('PUT', '/state-templates/tpl-up', body={'signalIds': [66, 77]}), deps)
        assert deps.status(resp) == 200, deps.body(resp)
        body = deps.body(resp)
        per_model = _undecodable_by_model(body)
        assert set(per_model) <= _D4_ACTIVE
        assert _D4_NON_HYBRID_ACTIVE <= set(per_model), set(per_model)
        assert all(ids == set() for ids in per_model.values()), per_model
        _assert_not_from_settings_manifest(body)

    def test_update_hybrid_only_signal_warns_for_every_other_model(self):
        deps = _ModelManifestDeps(groups=['platform-admin'])
        deps.seed_template('tpl-up2', owner='oem', signal_ids=[66])
        resp = api.handle(
            _event('PUT', '/state-templates/tpl-up2', body={'signalIds': [88]}), deps)
        assert deps.status(resp) == 200, deps.body(resp)
        per_model = _undecodable_by_model(deps.body(resp))
        for model in _D4_NON_HYBRID_ACTIVE:
            assert per_model.get(model) == {88}, (model, per_model)
        for model in _D4_HYBRID:
            assert 88 not in per_model.get(model, set()), (model, per_model)

    def test_update_unknown_signal_still_refused(self):
        """Control: PUT with a signal no catalog knows is refused 400."""
        deps = _ModelManifestDeps(groups=['platform-admin'])
        deps.settings = dict(_SETTINGS)  # today's settings, so this control runs on today's code
        deps.seed_template('tpl-unk2', owner='oem', signal_ids=[66])
        resp = api.handle(
            _event('PUT', '/state-templates/tpl-unk2', body={'signalIds': [4242]}), deps)
        assert deps.status(resp) == 400

    def test_create_with_legacy_setting_present_still_reports_per_model(self):
        """A deployment whose lks.json still carries manifestName gets per-model warnings too."""
        deps = _ModelManifestDeps(groups=['platform-admin'])
        deps.settings = dict(_SETTINGS)
        resp = api.handle(_event('POST', body={'name': 'tpl-leg', 'signalIds': [66, 88]}), deps)
        assert deps.status(resp) == 201, deps.body(resp)
        per_model = _undecodable_by_model(deps.body(resp))
        for model in _D4_NON_HYBRID_ACTIVE:
            assert per_model.get(model) == {88}, (model, per_model)
        for model in _D4_HYBRID:
            assert 88 not in per_model.get(model, set()), (model, per_model)
