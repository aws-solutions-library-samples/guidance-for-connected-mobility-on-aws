"""Tests for GET/PUT /api/simulation/realistic-bus (T5.1).

Covers:
- Authorization: platform-admin 200; every other group 403, zero table calls.
- PUT body validation, version conflict, transaction structure.
- GET state projection (recentChanges, updatedBy, running, resolved, car-set).
- Mutants: M17a/M17b (auth), M18a/M18b (transaction), M19 (write-time rules),
  M27a/M27b (field projection), M28a (500 body).

Run from repo root::

    services/simulation/.venv/bin/python -m pytest -q \\
        services/simulation/lambda/test_realistic_bus_admin.py
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone
from decimal import Decimal

import pytest

# ---------------------------------------------------------------------------
# Lambda import setup
# ---------------------------------------------------------------------------
os.environ.setdefault("ECS_CLUSTER", "test-cluster")
os.environ.setdefault(
    "WORKER_TASK_DEF",
    "arn:aws:ecs:us-west-2:111111111111:task-definition/cms-test-worker:1",
)
os.environ.setdefault("WORKER_SUBNETS", "subnet-aaa,subnet-bbb")
os.environ.setdefault("WORKER_SECURITY_GROUP", "sg-zzz")
os.environ.setdefault("SIMULATIONS_TABLE", "cms-test-simulations")
os.environ.setdefault("DEPLOYMENT_STAGE", "test")
os.environ.setdefault("AWS_REGION", "us-west-2")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("FWE_TASK_DEF", "cms-test-fwe-agent")
os.environ.setdefault("FWE_SIM_TASK_DEF", "cms-test-fwe-simulator")

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import simulation_lambda as sl  # noqa: E402

# Shared module on sys.path
_SVC_ROOT = os.path.join(HERE, "..", "..", "..")
_SHARED_PATH = os.path.join(_SVC_ROOT, "services", "_shared")
if _SHARED_PATH not in sys.path:
    sys.path.insert(0, _SHARED_PATH)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_PATH = "/api/simulation/realistic-bus"
_TABLE = "cms-test-simulation-settings"
_NOW = datetime(2024, 6, 15, 12, 0, 0, tzinfo=timezone.utc)
_SETTING_ID = "realistic-bus"

_ADMIN_CLAIMS = {
    "sub": "sub-admin-001",
    "cognito:groups": "platform-admin",
    "email": "admin@example.com",
}
_OPERATOR_CLAIMS = {"cognito:groups": "fleet-operator", "email": "op@example.com"}
_VIEWER_CLAIMS = {"cognito:groups": "fleet-viewer", "email": "viewer@example.com"}
_GUEST_CLAIMS = {"cognito:groups": "fleet-guest", "email": "guest@example.com"}
_GROUPLESS_CLAIMS = {"email": "nobody@example.com"}
_DRIVER_CLAIMS = {"custom:driverId": "DRV-001", "email": "driver@example.com"}
_CS_CLAIMS = {"cognito:groups": "connected-services", "email": "cs@example.com"}


# ---------------------------------------------------------------------------
# Fake DDB helpers
# ---------------------------------------------------------------------------
class FakeClient:
    """Fake low-level DynamoDB client."""

    def __init__(self):
        self.transact_write_calls: list = []
        self._side_effect = None

    def transact_write_items(self, **kwargs):
        if self._side_effect is not None:
            raise self._side_effect
        self.transact_write_calls.append(kwargs)


class FakeTable:
    """Fake DDB high-level Table."""

    def __init__(self, current_item=None, audit_items=None):
        self._current = current_item
        self._audits = audit_items or []
        self.calls: list = []
        # For sequential get_item responses (transaction conflict test)
        self._get_sequence: list | None = None
        self._get_seq_idx = 0

    def set_get_sequence(self, items):
        self._get_sequence = list(items)
        self._get_seq_idx = 0

    def get_item(self, **kwargs):
        self.calls.append(("get_item", kwargs))
        if self._get_sequence is not None:
            if self._get_seq_idx < len(self._get_sequence):
                item = self._get_sequence[self._get_seq_idx]
                self._get_seq_idx += 1
            else:
                item = self._get_sequence[-1] if self._get_sequence else None
            return {"Item": item} if item is not None else {}
        item = self._current
        return {"Item": item} if item is not None else {}

    def query(self, **kwargs):
        self.calls.append(("query", kwargs))
        return {"Items": self._audits}

    @property
    def call_count(self):
        return len(self.calls)


class FakeDdb:
    """Fake DDB resource with meta.client."""

    def __init__(self, table: FakeTable):
        self._table = table
        self.meta = type(
            "_Meta", (), {"client": FakeClient()}
        )()

    def Table(self, name):
        return self._table


# ---------------------------------------------------------------------------
# Event / caller helpers
# ---------------------------------------------------------------------------

def _make_event(method: str, claims: dict, body=None) -> dict:
    return {
        "httpMethod": method,
        "path": _PATH,
        "requestContext": {"authorizer": {"claims": claims}},
        "body": json.dumps(body) if body is not None else None,
        "queryStringParameters": None,
        "headers": {},
    }


def _admin_event(method="GET", body=None):
    return _make_event(method, _ADMIN_CLAIMS, body)


def _load_real_mod():
    if _SHARED_PATH not in sys.path:
        sys.path.insert(0, _SHARED_PATH)
    import sim_realistic_bus as m
    return m


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(autouse=True)
def _reset_module_cache():
    old_mod = sl._REALISTIC_BUS_MODULE
    old_err = sl._REALISTIC_BUS_MODULE_LOAD_ERROR
    yield
    sl._REALISTIC_BUS_MODULE = old_mod
    sl._REALISTIC_BUS_MODULE_LOAD_ERROR = old_err


def _setup_ddb(monkeypatch, current_item=None, audit_items=None):
    """Return (fake_table, fake_ddb) with both monkeypatched.

    Also patches ``sl._ddb_ll`` to the fake resource's ``.meta.client`` so the
    transact write recorder (``fddb.meta.client.transact_write_calls``) keeps
    working after simulation_lambda's PUT path was moved off the resource
    layer's typed client (issue 2026-12-10-a1b-sim-put-resource-client-double-wrap).
    """
    table = FakeTable(current_item=current_item, audit_items=audit_items)
    fddb = FakeDdb(table)
    monkeypatch.setattr(sl, "ddb", fddb)
    monkeypatch.setattr(sl, "_ddb_ll", fddb.meta.client)
    monkeypatch.setenv("SIM_SETTINGS_TABLE", _TABLE)
    return table, fddb


def _setup_mod(monkeypatch):
    mod = _load_real_mod()
    sl._REALISTIC_BUS_MODULE = mod
    sl._REALISTIC_BUS_MODULE_LOAD_ERROR = False
    monkeypatch.setattr(sl, "_active_realistic_runs", lambda now: [], raising=False)
    monkeypatch.setattr(sl, "_realistic_bus_car_set", lambda doc: {}, raising=False)
    return mod


def _minimal_settings():
    return {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": "2024-12-31T23:59:59Z"}}


def _current_item(version=0, settings_doc=None):
    item = {
        "settingId": _SETTING_ID,
        "sk": "CURRENT",
        "version": Decimal(str(version)),
        "updatedAt": "2024-06-01T00:00:00Z",
        "updatedBy": {"name": "admin@example.com", "source": "api"},
    }
    import sim_realistic_bus as m
    if settings_doc is not None:
        item["settings"] = m.canonical(settings_doc)
    return item


# ===========================================================================
# TestAuthz — both methods, all caller groups
# ===========================================================================

class TestAuthz:
    """M17a: GET admits fleet-operator  (must 403).
    M17b: PUT reads before authorizing (zero table calls on 403).
    """

    def test_admin_get_200(self, monkeypatch):
        mod = _setup_mod(monkeypatch)
        _, _ = _setup_ddb(monkeypatch)
        resp = sl._handle(_admin_event("GET"))
        assert resp["statusCode"] == 200

    def test_admin_put_200(self, monkeypatch):
        mod = _setup_mod(monkeypatch)
        _, fddb = _setup_ddb(monkeypatch)
        resp = sl._handle(_admin_event("PUT", body={"expectedVersion": 0, "settings": None}))
        assert resp["statusCode"] == 200

    @pytest.mark.parametrize("method", ["GET", "PUT"])
    @pytest.mark.parametrize(
        "claims",
        [
            _OPERATOR_CLAIMS,
            _VIEWER_CLAIMS,
            _GUEST_CLAIMS,
            _GROUPLESS_CLAIMS,
            _DRIVER_CLAIMS,
            _CS_CLAIMS,
        ],
        ids=["fleet-operator", "fleet-viewer", "fleet-guest", "groupless", "driver-self", "connected-services"],
    )
    def test_non_admin_403_zero_table_calls(self, monkeypatch, method, claims):
        """Non-admin callers get 403 and the table is never touched (M17a/M17b)."""
        mod = _setup_mod(monkeypatch)
        table, _ = _setup_ddb(monkeypatch)
        body = {"expectedVersion": 0, "settings": None} if method == "PUT" else None
        resp = sl._handle(_make_event(method, claims, body))
        assert resp["statusCode"] == 403
        assert table.call_count == 0, (
            f"Expected zero table calls for 403, got {table.call_count}"
        )

    # F2 (issue 2026-12-10-a1b-l1-followons):
    # the 403 body MUST carry a stable `reason` key.  L1 step 7 asserts the key
    # exists for both GET and PUT; without it, the L1 run fails the step-7
    # assertions even though the 403 itself is correct.
    @pytest.mark.parametrize("method", ["GET", "PUT"])
    @pytest.mark.parametrize(
        "claims,want_reason",
        [
            (_OPERATOR_CLAIMS, "requires_platform_admin"),
            (_VIEWER_CLAIMS, "requires_platform_admin"),
            (_GUEST_CLAIMS, "requires_platform_admin"),
            (_GROUPLESS_CLAIMS, "requires_platform_admin"),
            (_CS_CLAIMS, "requires_platform_admin"),
            (_DRIVER_CLAIMS, "driver_self_denied"),
        ],
        ids=["fleet-operator", "fleet-viewer", "fleet-guest", "groupless",
             "connected-services", "driver-self"],
    )
    def test_non_admin_403_body_has_stable_reason(self, monkeypatch, method, claims, want_reason):
        """Non-admin 403 carries `reason` with the right stable key (F2).

        Named mutants caught by this test:
          M-F2a: drop `reason` from _authorize_admin_only's driver-self branch.
          M-F2b: drop `reason` from _authorize_admin_only's non-admin branch.
          M-F2c: swap reason keys between the two branches.
          M-F2d: rename reason value to a typo
                 (requires_platform_admin -> requires_platform-admin).
        """
        _setup_mod(monkeypatch)
        _setup_ddb(monkeypatch)
        body = {"expectedVersion": 0, "settings": None} if method == "PUT" else None
        resp = sl._handle(_make_event(method, claims, body))
        assert resp["statusCode"] == 403
        parsed = json.loads(resp["body"])
        assert parsed.get("reason") == want_reason, (
            f"403 body reason: want {want_reason!r}, got {parsed!r}"
        )
        # `error` message must still be present (additive change, not a swap).
        assert "error" in parsed and parsed["error"], (
            f"403 body must keep its `error` message: {parsed!r}"
        )


# ===========================================================================
# TestPutBody — body validation
# ===========================================================================

class TestPutBody:
    def test_bad_json_400(self, monkeypatch):
        _setup_mod(monkeypatch)
        _setup_ddb(monkeypatch)
        event = _make_event("PUT", _ADMIN_CLAIMS)
        event["body"] = "not json{"
        resp = sl._handle(event)
        assert resp["statusCode"] == 400
        assert json.loads(resp["body"])["reason"] == "body_invalid"

    def test_non_object_body_400(self, monkeypatch):
        _setup_mod(monkeypatch)
        _setup_ddb(monkeypatch)
        event = _make_event("PUT", _ADMIN_CLAIMS, body=[1, 2, 3])
        resp = sl._handle(event)
        assert resp["statusCode"] == 400
        assert json.loads(resp["body"])["reason"] == "body_invalid"

    def test_unknown_key_400(self, monkeypatch):
        _setup_mod(monkeypatch)
        _setup_ddb(monkeypatch)
        event = _make_event("PUT", _ADMIN_CLAIMS, body={"expectedVersion": 0, "unknown": "x"})
        resp = sl._handle(event)
        assert resp["statusCode"] == 400
        assert json.loads(resp["body"])["reason"] == "body_invalid"

    @pytest.mark.parametrize(
        "ev",
        [True, -1, "1", None, 1.5],
        ids=["bool-true", "negative", "string", "null", "float"],
    )
    def test_expected_version_invalid(self, monkeypatch, ev):
        """M18b: expectedVersion True, -1, '1' → 400 expected_version_invalid."""
        _setup_mod(monkeypatch)
        _setup_ddb(monkeypatch)
        body = {"expectedVersion": ev, "settings": None}
        resp = sl._handle(_make_event("PUT", _ADMIN_CLAIMS, body))
        assert resp["statusCode"] == 400
        assert json.loads(resp["body"])["reason"] == "expected_version_invalid"

    def test_expected_version_zero_valid(self, monkeypatch):
        _setup_mod(monkeypatch)
        _, fddb = _setup_ddb(monkeypatch)
        resp = sl._handle(_admin_event("PUT", body={"expectedVersion": 0, "settings": None}))
        assert resp["statusCode"] == 200

    def test_note_zero_width_char_400(self, monkeypatch):
        """M19: note with zero-width joiner (Cf category) → 400 note_invalid_chars."""
        _setup_mod(monkeypatch)
        _setup_ddb(monkeypatch)
        body = {"expectedVersion": 0, "settings": None, "note": "ok\u200d"}
        resp = sl._handle(_admin_event("PUT", body))
        assert resp["statusCode"] == 400
        assert json.loads(resp["body"])["reason"] == "note_invalid_chars"

    def test_expires_too_far_refused_server_side(self, monkeypatch):
        """M19: write-time rules applied server-side even when body passes client checks."""
        _setup_mod(monkeypatch)
        _setup_ddb(monkeypatch)
        settings = {
            "schemaVersion": 1,
            "fleetWide": {"enabled": True, "expiresAt": "2099-01-01T00:00:00Z"},
        }
        resp = sl._handle(_admin_event("PUT", body={"expectedVersion": 0, "settings": settings}))
        assert resp["statusCode"] == 400
        assert json.loads(resp["body"])["reason"] == "expires_too_far"


# ===========================================================================
# TestPutTransaction — transaction structure and version conflict
# ===========================================================================

class TestPutTransaction:
    def test_first_write_uses_attribute_not_exists(self, monkeypatch):
        """First write (no existing item): CURRENT Put uses attribute_not_exists condition."""
        _setup_mod(monkeypatch)
        _, fddb = _setup_ddb(monkeypatch, current_item=None)
        resp = sl._handle(_admin_event("PUT", body={"expectedVersion": 0, "settings": None}))
        assert resp["statusCode"] == 200
        assert fddb.meta.client.transact_write_calls
        items = fddb.meta.client.transact_write_calls[0]["TransactItems"]
        assert len(items) >= 1
        cur_put = items[0]["Put"]
        assert "attribute_not_exists" in cur_put.get("ConditionExpression", "")

    def test_later_write_uses_version_condition(self, monkeypatch):
        """Subsequent write: CURRENT Put uses version = :expected condition."""
        _setup_mod(monkeypatch)
        _, fddb = _setup_ddb(monkeypatch, current_item=_current_item(version=1))
        body = {"expectedVersion": 1, "settings": None}
        resp = sl._handle(_admin_event("PUT", body))
        assert resp["statusCode"] == 200
        items = fddb.meta.client.transact_write_calls[0]["TransactItems"]
        cur_put = items[0]["Put"]
        assert "#v = :expected" in cur_put.get("ConditionExpression", "")
        assert cur_put["ExpressionAttributeValues"][":expected"] == {"N": "1"}

    def test_both_items_in_one_transaction(self, monkeypatch):
        """M18a: exactly two Put items in the single transact_write_items call."""
        _setup_mod(monkeypatch)
        _, fddb = _setup_ddb(monkeypatch)
        resp = sl._handle(_admin_event("PUT", body={"expectedVersion": 0, "settings": None}))
        assert resp["statusCode"] == 200
        assert len(fddb.meta.client.transact_write_calls) == 1
        items = fddb.meta.client.transact_write_calls[0]["TransactItems"]
        assert len(items) == 2, f"Expected 2 items in transaction, got {len(items)}"

    def test_audit_item_has_expected_fields(self, monkeypatch):
        """Audit item contains version, when, who, oldVersion, expiries."""
        _setup_mod(monkeypatch)
        _, fddb = _setup_ddb(monkeypatch)
        resp = sl._handle(_admin_event("PUT", body={"expectedVersion": 0, "settings": None}))
        assert resp["statusCode"] == 200
        items = fddb.meta.client.transact_write_calls[0]["TransactItems"]
        audit = items[1]["Put"]["Item"]
        for field in ("version", "when", "who", "oldVersion", "expiries"):
            assert field in audit, f"Missing field '{field}' in audit item"

    def test_stale_expected_version_409_no_write(self, monkeypatch):
        """M18b: expectedVersion != current → 409, no write."""
        _setup_mod(monkeypatch)
        table, fddb = _setup_ddb(monkeypatch, current_item=_current_item(version=2))
        body = {"expectedVersion": 1, "settings": None}
        resp = sl._handle(_admin_event("PUT", body))
        assert resp["statusCode"] == 409
        body_resp = json.loads(resp["body"])
        assert body_resp["reason"] == "settings_version_conflict"
        assert body_resp["version"] == 2
        assert not fddb.meta.client.transact_write_calls

    def test_transaction_conflict_409_with_reread_version(self, monkeypatch):
        """TransactionCanceledException + ConditionalCheckFailed → 409 with re-read version."""
        import botocore.exceptions

        _setup_mod(monkeypatch)
        # First get: version 1 matches expectedVersion=1
        # Second get (re-read after conflict): version 2
        item_v1 = _current_item(version=1)
        item_v2 = _current_item(version=2)
        table, fddb = _setup_ddb(monkeypatch, current_item=item_v1)
        table.set_get_sequence([item_v1, item_v2])

        err = botocore.exceptions.ClientError(
            {
                "Error": {
                    "Code": "TransactionCanceledException",
                    "Message": "Transaction cancelled",
                },
                "CancellationReasons": [
                    {"Code": "ConditionalCheckFailed", "Message": "Condition not satisfied"},
                    {"Code": "None"},
                ],
            },
            "TransactWriteItems",
        )
        fddb.meta.client._side_effect = err

        resp = sl._handle(_admin_event("PUT", body={"expectedVersion": 1, "settings": None}))
        assert resp["statusCode"] == 409
        body_resp = json.loads(resp["body"])
        assert body_resp["reason"] == "settings_version_conflict"
        assert body_resp["version"] == 2

    def test_other_client_error_500_body_internal(self, monkeypatch):
        """M28a: any other ClientError → 500 with exactly {"reason": "internal"} (no exc text)."""
        import botocore.exceptions

        _setup_mod(monkeypatch)
        _, fddb = _setup_ddb(monkeypatch)

        err = botocore.exceptions.ClientError(
            {"Error": {"Code": "ResourceNotFoundException", "Message": "Table not found oops"}},
            "TransactWriteItems",
        )
        fddb.meta.client._side_effect = err

        resp = sl._handle(_admin_event("PUT", body={"expectedVersion": 0, "settings": None}))
        assert resp["statusCode"] == 500
        body_resp = json.loads(resp["body"])
        assert body_resp == {"reason": "internal"}, (
            f"Expected exactly {{reason: internal}}, got {body_resp}"
        )
        assert "Table not found" not in resp["body"]

    def test_client_hint_panel_source_ui(self, monkeypatch):
        """clientHint='panel' → audit source stored as 'ui'."""
        _setup_mod(monkeypatch)
        _, fddb = _setup_ddb(monkeypatch)
        body = {"expectedVersion": 0, "settings": None, "clientHint": "panel"}
        resp = sl._handle(_admin_event("PUT", body))
        assert resp["statusCode"] == 200
        items = fddb.meta.client.transact_write_calls[0]["TransactItems"]
        who_m = items[1]["Put"]["Item"]["who"]["M"]
        assert who_m["source"]["S"] == "ui"

    def test_client_hint_absent_source_api(self, monkeypatch):
        """No clientHint → audit source stored as 'api'."""
        _setup_mod(monkeypatch)
        _, fddb = _setup_ddb(monkeypatch)
        body = {"expectedVersion": 0, "settings": None}
        resp = sl._handle(_admin_event("PUT", body))
        assert resp["statusCode"] == 200
        items = fddb.meta.client.transact_write_calls[0]["TransactItems"]
        who_m = items[1]["Put"]["Item"]["who"]["M"]
        assert who_m["source"]["S"] == "api"

    def test_note_stored_in_audit(self, monkeypatch):
        _setup_mod(monkeypatch)
        _, fddb = _setup_ddb(monkeypatch)
        body = {"expectedVersion": 0, "settings": None, "note": "testing notes"}
        resp = sl._handle(_admin_event("PUT", body))
        assert resp["statusCode"] == 200
        items = fddb.meta.client.transact_write_calls[0]["TransactItems"]
        audit = items[1]["Put"]["Item"]
        assert audit.get("note", {}).get("S") == "testing notes"


# ===========================================================================
# TestGetState — GET response structure
# ===========================================================================

class TestGetState:
    def _make_audit_item(self):
        """An audit item carrying every possible field (sub, groups, principal, old, new)."""
        return {
            "settingId": _SETTING_ID,
            "sk": "AUDIT#0000000001",
            "version": Decimal("1"),
            "when": "2024-06-01T00:00:00Z",
            "who": {
                "name": "admin@example.com",
                "source": "ui",
                # Fields that must NOT appear in the projected recentChanges[0].who:
                "sub": "sub-should-be-stripped",
                "groups": ["platform-admin"],
                "principal": "arn:aws:iam::123456789012:user/admin",
            },
            "oldVersion": Decimal("0"),
            "expiries": {"fleetWide": "2024-12-31T23:59:59Z"},
            "note": "migration",
            # Fields that must NOT appear in the projected recentChanges entry:
            "old": None,
            "new": '{"schemaVersion":1}',
        }

    def _make_current(self):
        return {
            "settingId": _SETTING_ID,
            "sk": "CURRENT",
            "version": Decimal("1"),
            "updatedAt": "2024-06-01T00:00:00Z",
            "updatedBy": {
                "name": "admin@example.com",
                "source": "api",
                # Extra fields that must NOT appear in updatedBy response:
                "sub": "sub-extra",
            },
        }

    def test_audit_item_projected_to_seven_keys(self, monkeypatch):
        """M27b: recentChanges[0] has exactly the 7 projected keys (not old/new/sub etc)."""
        _setup_mod(monkeypatch)
        audit_item = self._make_audit_item()
        _setup_ddb(monkeypatch, current_item=self._make_current(), audit_items=[audit_item])

        resp = sl._handle(_admin_event("GET"))
        assert resp["statusCode"] == 200
        state = json.loads(resp["body"])
        assert state["recentChanges"], "recentChanges should not be empty"
        entry = state["recentChanges"][0]
        assert set(entry.keys()) == {"version", "when", "who", "oldVersion", "summary", "expiries", "note"}, (
            f"Unexpected keys in recentChanges[0]: {set(entry.keys())}"
        )

    def test_who_projected_to_name_source_only(self, monkeypatch):
        """M27a: recentChanges[0].who has exactly {name, source} (not sub/groups/principal)."""
        _setup_mod(monkeypatch)
        audit_item = self._make_audit_item()
        _setup_ddb(monkeypatch, current_item=self._make_current(), audit_items=[audit_item])

        resp = sl._handle(_admin_event("GET"))
        state = json.loads(resp["body"])
        who = state["recentChanges"][0]["who"]
        assert set(who.keys()) == {"name", "source"}, (
            f"who should have exactly {{name, source}}, got {set(who.keys())}"
        )
        assert who["name"] == "admin@example.com"
        assert who["source"] == "ui"

    def test_updated_by_name_source_only(self, monkeypatch):
        """M27a: updatedBy has exactly {name, source} from the CURRENT item."""
        _setup_mod(monkeypatch)
        _setup_ddb(monkeypatch, current_item=self._make_current(), audit_items=[])

        resp = sl._handle(_admin_event("GET"))
        state = json.loads(resp["body"])
        ub = state["updatedBy"]
        assert ub is not None
        assert set(ub.keys()) == {"name", "source"}, (
            f"updatedBy should have exactly {{name, source}}, got {set(ub.keys())}"
        )

    def test_running_from_faked_runs(self, monkeypatch):
        """running.count and running.runs come from _active_realistic_runs."""
        _setup_mod(monkeypatch)
        fake_runs = [
            {
                "vin": "MRDN0000000000001",
                "simulationId": "sim-001",
                "kind": "realistic",
                "requestedAt": "2024-06-15T11:00:00Z",
                "untilMs": 1718445600000,
            }
        ]
        monkeypatch.setattr(sl, "_active_realistic_runs", lambda now: fake_runs, raising=False)
        _setup_ddb(monkeypatch)

        resp = sl._handle(_admin_event("GET"))
        state = json.loads(resp["body"])
        assert state["running"]["count"] == 1
        assert state["running"]["runs"][0]["vin"] == "MRDN0000000000001"

    def test_resolved_uses_car_set(self, monkeypatch):
        """resolved.cars uses the car map from _realistic_bus_car_set."""
        mod = _setup_mod(monkeypatch)
        fake_cars = {
            "MRDN0000000000001": False,  # on_roster=False
            "MRDN0000000000002": True,   # on_roster=True → live_tier_roster when fleet-wide on
        }
        monkeypatch.setattr(sl, "_realistic_bus_car_set", lambda doc: fake_cars, raising=False)
        # Use a current item with fleet-wide enabled so live_tier_roster fires
        settings_doc = _minimal_settings()
        _setup_ddb(monkeypatch, current_item=_current_item(version=1, settings_doc=settings_doc))

        resp = sl._handle(_admin_event("GET"))
        state = json.loads(resp["body"])
        assert "MRDN0000000000001" in state["resolved"]["cars"]
        assert "MRDN0000000000002" in state["resolved"]["cars"]
        # live_tier_roster car (on_roster=True, fleet-wide on) → reason "live_tier_roster"
        assert state["resolved"]["cars"]["MRDN0000000000002"]["reason"] == "live_tier_roster"

    def test_module_none_500_nothing_read(self, monkeypatch):
        """If the shared module can't load → 500, no table reads."""
        sl._REALISTIC_BUS_MODULE = None
        sl._REALISTIC_BUS_MODULE_LOAD_ERROR = True
        table, _ = _setup_ddb(monkeypatch)

        resp = sl._handle(_admin_event("GET"))
        assert resp["statusCode"] == 500
        assert json.loads(resp["body"]) == {"reason": "internal"}
        assert table.call_count == 0

    def test_put_module_none_500_nothing_read(self, monkeypatch):
        """PUT: shared module unavailable → 500, no table reads."""
        sl._REALISTIC_BUS_MODULE = None
        sl._REALISTIC_BUS_MODULE_LOAD_ERROR = True
        table, _ = _setup_ddb(monkeypatch)

        resp = sl._handle(_admin_event("PUT", body={"expectedVersion": 0, "settings": None}))
        assert resp["statusCode"] == 500
        assert json.loads(resp["body"]) == {"reason": "internal"}
        assert table.call_count == 0

    def test_summary_all_off_for_null_new(self, monkeypatch):
        """summary = 'all off' when new is null (settings turned off)."""
        _setup_mod(monkeypatch)
        audit_item = {
            "settingId": _SETTING_ID,
            "sk": "AUDIT#0000000001",
            "version": Decimal("1"),
            "when": "2024-06-01T00:00:00Z",
            "who": {"name": "admin@example.com", "source": "api"},
            "oldVersion": Decimal("0"),
            "expiries": {},
            # new is absent (null settings)
        }
        _setup_ddb(monkeypatch, current_item=_current_item(version=1), audit_items=[audit_item])
        resp = sl._handle(_admin_event("GET"))
        state = json.loads(resp["body"])
        assert state["recentChanges"][0]["summary"] == "all off"

    def test_note_null_when_absent(self, monkeypatch):
        """note is None/null in recentChanges entry when not stored."""
        _setup_mod(monkeypatch)
        audit_item = {
            "settingId": _SETTING_ID,
            "sk": "AUDIT#0000000001",
            "version": Decimal("1"),
            "when": "2024-06-01T00:00:00Z",
            "who": {"name": "admin@example.com", "source": "api"},
            "oldVersion": Decimal("0"),
            "expiries": {},
        }
        _setup_ddb(monkeypatch, current_item=_current_item(version=1), audit_items=[audit_item])
        resp = sl._handle(_admin_event("GET"))
        state = json.loads(resp["body"])
        entry = state["recentChanges"][0]
        assert "note" in entry
        assert entry["note"] is None

    def test_get_hardmax_in_running(self, monkeypatch):
        """running.hardMax matches HARD_MAX_CONCURRENT_CARS from the shared module."""
        mod = _setup_mod(monkeypatch)
        _setup_ddb(monkeypatch)
        resp = sl._handle(_admin_event("GET"))
        state = json.loads(resp["body"])
        assert state["running"]["hardMax"] == mod.HARD_MAX_CONCURRENT_CARS


# ===========================================================================
# FG6.1a — W4: _build_rb_summary completeness
# ===========================================================================

import sim_realistic_bus as _srb  # already on sys.path via _setup_mod


def _canon(doc):
    """Return the canonical JSON string for a settings doc."""
    return _srb.canonical(doc)


def _fw_doc(enabled=True, expires="2024-12-31T23:59:59Z", windows=None, note=None):
    d = {"schemaVersion": 1, "fleetWide": {"enabled": enabled, "expiresAt": expires}}
    if windows is not None:
        d["fleetWide"]["windows"] = windows
    if note is not None:
        d["note"] = note
    return d


def _car_doc(vin, enabled=True, expires="2025-06-30T23:59:59Z", windows=None):
    scope = {"enabled": enabled, "expiresAt": expires}
    if windows is not None:
        scope["windows"] = windows
    return {"schemaVersion": 1, "cars": {vin: scope}}


class TestBuildRbSummary:
    """W4: _build_rb_summary covers all change dimensions."""

    def test_all_off_for_null_new(self):
        assert sl._build_rb_summary('{"schemaVersion":1}', None) == "all off"

    def test_no_change_equal_strings(self):
        s = '{"schemaVersion":1}'
        assert sl._build_rb_summary(s, s) == "no change"

    def test_fleet_wide_enabled_on_to_off(self):
        old = _canon(_fw_doc(enabled=True))
        new = _canon(_fw_doc(enabled=False, expires="2024-12-31T23:59:59Z"))
        # fleet-wide disabled → "fleet-wide on → off"
        summary = sl._build_rb_summary(old, new)
        assert "fleet-wide on" in summary or "fleet-wide" in summary

    def test_fleet_wide_expiry_changed(self):
        old = _canon(_fw_doc(expires="2024-12-31T23:59:59Z"))
        new = _canon(_fw_doc(expires="2025-06-30T23:59:59Z"))
        summary = sl._build_rb_summary(old, new)
        assert "fleet-wide expiry" in summary, (
            f"fleet-wide expiry change must appear in summary: {summary!r}"
        )

    def test_fleet_wide_windows_changed(self):
        old = _canon(_fw_doc())  # no windows
        doc_with_w = _fw_doc(windows=[{"days": [1, 2], "startHour": 8, "endHour": 18}])
        new = _canon(doc_with_w)
        summary = sl._build_rb_summary(old, new)
        assert "fleet-wide windows" in summary, (
            f"fleet-wide windows change must appear in summary: {summary!r}"
        )

    def test_car_added(self):
        old = _canon({"schemaVersion": 1})
        new = _canon(_car_doc("VIN001"))
        summary = sl._build_rb_summary(old, new)
        assert "added" in summary

    def test_car_removed(self):
        old = _canon(_car_doc("VIN001"))
        new = _canon({"schemaVersion": 1})
        summary = sl._build_rb_summary(old, new)
        assert "removed" in summary

    def test_car_enabled_changed_on_to_excluded(self):
        """W4 mutant check: car enabled→excluded must appear in summary (not 'no change')."""
        old = _canon(_car_doc("VIN003", enabled=True))
        new = _canon(_car_doc("VIN003", enabled=False))
        summary = sl._build_rb_summary(old, new)
        assert summary != "no change", (
            f"car enabled→excluded must not be 'no change': {summary!r}"
        )
        assert "VIN003" in summary

    def test_car_expiry_changed(self):
        old = _canon(_car_doc("VIN004", expires="2025-01-01T00:00:00Z"))
        new = _canon(_car_doc("VIN004", expires="2025-12-31T00:00:00Z"))
        summary = sl._build_rb_summary(old, new)
        assert "VIN004" in summary and "expiry" in summary, (
            f"car expiry change must appear in summary: {summary!r}"
        )

    def test_car_windows_changed(self):
        old = _canon(_car_doc("VIN005"))
        doc_with_w = {"schemaVersion": 1, "cars": {
            "VIN005": {"enabled": True, "expiresAt": "2025-06-30T23:59:59Z",
                       "windows": [{"days": [1], "startHour": 9, "endHour": 17}]}
        }}
        new = _canon(doc_with_w)
        summary = sl._build_rb_summary(old, new)
        assert "VIN005" in summary and "windows" in summary, (
            f"car windows change must appear in summary: {summary!r}"
        )

    def test_cap_changed(self):
        old = _canon({"schemaVersion": 1, "maxConcurrentCars": 3})
        new = _canon({"schemaVersion": 1, "maxConcurrentCars": 5})
        summary = sl._build_rb_summary(old, new)
        assert "cap" in summary

    def test_settings_note_changed(self):
        old = _canon({"schemaVersion": 1})
        new = _canon({"schemaVersion": 1, "note": "new note"})
        summary = sl._build_rb_summary(old, new)
        assert "note" in summary

    def test_no_change_only_when_canonical_strings_equal(self):
        """'no change' only returned when old == new string exactly."""
        d = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": "2024-12-31T23:59:59Z"}}
        s = json.dumps(d)
        # Same string → "no change"
        assert sl._build_rb_summary(s, s) == "no change"
        # Different expiry → not "no change"
        d2 = {"schemaVersion": 1, "fleetWide": {"enabled": True, "expiresAt": "2025-01-01T00:00:00Z"}}
        assert sl._build_rb_summary(s, json.dumps(d2)) != "no change"


# ===========================================================================
# FG6.1a — S6: _caller_display_name helper
# ===========================================================================

class TestCallerDisplayName:
    """S6: helper returns email, then cognito:username, then username."""

    def test_returns_email_when_present(self):
        caller = {
            "user_email": "user@example.com",
            "claims": {"cognito:username": "coguser", "username": "rawuser"},
        }
        assert sl._caller_display_name(caller) == "user@example.com"

    def test_falls_back_to_cognito_username(self):
        caller = {
            "user_email": "",
            "claims": {"cognito:username": "coguser", "username": "rawuser"},
        }
        assert sl._caller_display_name(caller) == "coguser"

    def test_falls_back_to_username(self):
        caller = {
            "user_email": "",
            "claims": {"username": "rawuser"},
        }
        assert sl._caller_display_name(caller) == "rawuser"

    def test_none_caller_returns_empty(self):
        assert sl._caller_display_name(None) == ""


# ===========================================================================
# FG6.1a — S7: GET surfaces car_set read failure as problem
# ===========================================================================

class TestGetCarSetProblem:
    """S7: when _realistic_bus_car_set raises, GET returns 200 with problem=car_set_unreadable."""

    def test_car_set_failure_sets_problem_field(self, monkeypatch):
        """S7: a car_set read failure → 200 with carSetProblem='car_set_unreadable', cars={}."""
        _setup_mod(monkeypatch)

        def _raise_car_set(doc):
            raise RuntimeError("simulated vehicle scan failure")

        monkeypatch.setattr(sl, "_realistic_bus_car_set", _raise_car_set, raising=False)
        _setup_ddb(monkeypatch, current_item=_current_item(version=1,
                                                           settings_doc=_minimal_settings()))

        resp = sl._handle(_admin_event("GET"))
        assert resp["statusCode"] == 200
        state = json.loads(resp["body"])
        assert state.get("carSetProblem") == "car_set_unreadable", (
            f"carSetProblem must be 'car_set_unreadable', got {state.get('carSetProblem')!r}"
        )
        assert state.get("problem") is None, (
            f"problem must not be set when only car_set fails, got {state.get('problem')!r}"
        )
        assert state["resolved"]["cars"] == {}, (
            "cars must be empty dict when car_set raises"
        )


# ===========================================================================
# FG6.1a — S11: warning on parse failure + post-write stateUnavailable
# ===========================================================================

class TestS11:
    """S11: warning on parse failure; post-write 500 → 200 stateUnavailable."""

    def test_read_settings_logs_warning_on_invalid(self, monkeypatch, capsys):
        """S11: _read_realistic_bus_settings logs a warning when settings parse fails."""
        tbl = _FakeSettingsTable(item={"version": Decimal("1"), "settings": "not-valid-json"})
        monkeypatch.setenv("SIM_SETTINGS_TABLE", _TABLE)
        orig_table = sl.ddb.Table

        def _mock(name):
            if name == _TABLE:
                return tbl
            return orig_table(name)

        monkeypatch.setattr(sl.ddb, "Table", _mock)
        # We already import simulation_lambda as sl, which defines _read_realistic_bus_settings
        doc, version, problem = sl._read_realistic_bus_settings()
        assert problem == "invalid"
        captured = capsys.readouterr()
        assert "parse" in captured.out.lower() or "warning" in captured.out.lower(), (
            f"Expected warning in stdout for parse failure, got: {captured.out!r}"
        )

    def test_put_post_write_state_unavailable_on_get_failure(self, monkeypatch):
        """S11: if the transaction committed but the follow-up GET returns 500,
        PUT must return 200 with stateUnavailable=True, not 500.
        (A retry would 409 since the write succeeded.)
        """
        mod = _setup_mod(monkeypatch)
        table, fddb = _setup_ddb(monkeypatch, current_item=_current_item(version=0))

        # The transaction must succeed
        # After transact_write_items, _get_realistic_bus_admin will be called.
        # We simulate it returning 500.
        monkeypatch.setattr(sl, "_get_realistic_bus_admin",
                            lambda now_dt=None: sl._resp(500, {"reason": "internal"}),
                            raising=False)

        resp = sl._handle(_admin_event("PUT", body={
            "expectedVersion": 0,
            "settings": None,
        }))
        assert resp["statusCode"] == 200, (
            f"post-write GET failure must return 200 stateUnavailable, got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert body.get("stateUnavailable") is True, (
            f"body must have stateUnavailable=True: {body}"
        )
        assert "version" in body, "body must carry the new version"
        assert body["version"] == 1  # current_version + 1 = 0 + 1


# Allow direct import for FakeSettingsTable used in start tests
class _FakeSettingsTable:
    def __init__(self, *, item=None, error=None):
        self.item = item
        self.error = error
        self.calls = []

    def get_item(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        if self.item is not None:
            return {"Item": dict(self.item)}
        return {}


# ===========================================================================
# FG6.2b — Critical: fleet-wide write-time rules with existing CURRENT
# ===========================================================================

def _fw_current_item(version=1, expires="2024-07-10T00:00:00Z"):
    """A CURRENT item (version ≥ 1) with fleet-wide enabled."""
    doc = {
        "schemaVersion": 1,
        "fleetWide": {"enabled": True, "expiresAt": expires},
    }
    return _current_item(version=version, settings_doc=doc)


class TestFleetWideWithCurrent:
    """Fleet-wide write-time rules must fire even when a CURRENT item exists (previous != None).

    Catches mutant: eff_wt = None if previous is not None else write_time on the fleet-wide line.
    """

    def test_fleet_wide_expires_too_far_refused_with_current(self, monkeypatch):
        """PUT with version 1 (CURRENT holds fleet-wide): expiry > 14 days → 400 expires_too_far.

        Without the fix, the mutant makes eff_wt=None so the ceiling is skipped → 200.
        """
        _setup_mod(monkeypatch)
        _, fddb = _setup_ddb(monkeypatch, current_item=_fw_current_item(version=1))
        settings = {
            "schemaVersion": 1,
            "fleetWide": {"enabled": True, "expiresAt": "2099-01-01T00:00:00Z"},
        }
        resp = sl._handle(_admin_event("PUT", body={"expectedVersion": 1, "settings": settings}))
        assert resp["statusCode"] == 400, (
            f"fleet-wide expiry > 14 days with CURRENT must be 400, got {resp['statusCode']}"
        )
        assert json.loads(resp["body"])["reason"] == "expires_too_far", (
            f"reason must be 'expires_too_far': {json.loads(resp['body'])}"
        )
        assert not fddb.meta.client.transact_write_calls, (
            "nothing must be written on expires_too_far"
        )

    def test_fleet_wide_expires_in_past_refused_with_current(self, monkeypatch):
        """PUT with version 1 (CURRENT holds fleet-wide): expiry in the past → 400 expires_in_past."""
        _setup_mod(monkeypatch)
        _, fddb = _setup_ddb(monkeypatch, current_item=_fw_current_item(version=1))
        settings = {
            "schemaVersion": 1,
            "fleetWide": {"enabled": True, "expiresAt": "2020-01-01T00:00:00Z"},
        }
        resp = sl._handle(_admin_event("PUT", body={"expectedVersion": 1, "settings": settings}))
        assert resp["statusCode"] == 400, (
            f"fleet-wide past expiry with CURRENT must be 400, got {resp['statusCode']}"
        )
        assert json.loads(resp["body"])["reason"] == "expires_in_past", (
            f"reason must be 'expires_in_past': {json.loads(resp['body'])}"
        )
        assert not fddb.meta.client.transact_write_calls, (
            "nothing must be written on expires_in_past"
        )


# ===========================================================================
# FG6.2b — Suggestion: _caller_display_name fallback for requestedBy and PUT who.name
# ===========================================================================

def _no_email_caller(username="coguser"):
    """Caller with no email, only cognito:username."""
    return {
        "is_admin": True,
        "is_operator": False,
        "is_driver_self": False,
        "user_email": "",
        "user_groups": ["platform-admin"],
        "claims": {"cognito:username": username},
    }


class TestCallerDisplayNameViaAPI:
    """_caller_display_name fallback tested through the actual API callers."""

    def test_requestedby_uses_cognito_username_when_no_email(self):
        """requestedBy falls back to cognito:username when email is absent (mutant: email-only)."""
        caller = _no_email_caller("coguser42")
        name = sl._caller_display_name(caller)
        assert name == "coguser42", (
            f"expected cognito:username fallback 'coguser42', got {name!r}"
        )

    def test_put_who_name_uses_cognito_username_when_no_email(self, monkeypatch):
        """PUT who.name uses cognito:username fallback when email is absent."""
        _setup_mod(monkeypatch)
        _, fddb = _setup_ddb(monkeypatch, current_item=None)

        claims = {
            "sub": "sub-cog-001",
            "cognito:groups": "platform-admin",
            "cognito:username": "cogwho",
            # no email key
        }
        event = _make_event("PUT", claims, body={"expectedVersion": 0, "settings": None})
        resp = sl._handle(event)
        assert resp["statusCode"] == 200, f"PUT must succeed: {resp}"
        assert fddb.meta.client.transact_write_calls, "transaction must have been called"
        audit_item = fddb.meta.client.transact_write_calls[0]["TransactItems"][1]["Put"]["Item"]
        who = audit_item.get("who", {})
        # Audit items are stored in DDB wire format: {"M": {"name": {"S": "..."}}}
        who_name = who.get("M", who).get("name", {})
        if isinstance(who_name, dict):
            who_name = who_name.get("S", "")
        assert who_name == "cogwho", (
            f"PUT who.name must fall back to cognito:username, got {who_name!r}"
        )


# ===========================================================================
# FG6.2b — Suggestion: windows [] vs absent equal in summary
# ===========================================================================

class TestBuildRbSummaryWindowsNorm:
    """windows: [] and absent must be treated as equal in _build_rb_summary."""

    def _canon(self, doc):
        import sim_realistic_bus as m
        return m.canonical(doc)

    def test_fleet_wide_windows_empty_vs_absent_no_change(self):
        """fleet-wide: windows: [] in old vs absent in new → no change in summary."""
        old = self._canon({"schemaVersion": 1, "fleetWide": {
            "enabled": True, "expiresAt": "2025-01-01T00:00:00Z", "windows": []
        }})
        new = self._canon({"schemaVersion": 1, "fleetWide": {
            "enabled": True, "expiresAt": "2025-01-01T00:00:00Z",
        }})
        summary = sl._build_rb_summary(old, new)
        assert "windows" not in summary, (
            f"windows [] vs absent must not appear as a change; summary: {summary!r}"
        )

    def test_car_windows_empty_vs_absent_no_change(self):
        """per-car: windows: [] in old vs absent in new → no change in summary."""
        old = self._canon({"schemaVersion": 1, "cars": {"VIN999": {
            "enabled": True, "expiresAt": "2025-01-01T00:00:00Z", "windows": []
        }}})
        new = self._canon({"schemaVersion": 1, "cars": {"VIN999": {
            "enabled": True, "expiresAt": "2025-01-01T00:00:00Z",
        }}})
        summary = sl._build_rb_summary(old, new)
        assert "windows" not in summary, (
            f"car windows [] vs absent must not appear as a change; summary: {summary!r}"
        )


# ===========================================================================
# FG6.2b — Suggestion: settings problem kept alongside carSetProblem
# ===========================================================================

class TestCarSetProblemWithSettingsProblem:
    """car_set failure must not overwrite a settings problem like 'invalid'."""

    def test_car_set_problem_does_not_overwrite_settings_problem(self, monkeypatch):
        """When settings problem='invalid' and car_set fails, both must be in the response."""
        mod = _load_real_mod()
        sl._REALISTIC_BUS_MODULE = mod
        sl._REALISTIC_BUS_MODULE_LOAD_ERROR = False
        monkeypatch.setattr(sl, "_active_realistic_runs", lambda now: [], raising=False)

        def _raise_car_set(doc):
            raise RuntimeError("simulated car_set failure")

        monkeypatch.setattr(sl, "_realistic_bus_car_set", _raise_car_set, raising=False)

        # CURRENT item with invalid settings JSON (parse will set problem='invalid')
        from decimal import Decimal as _D
        invalid_item = {
            "settingId": _SETTING_ID,
            "sk": "CURRENT",
            "version": _D("1"),
            "settings": "not-valid-json",
            "updatedAt": "2024-06-01T00:00:00Z",
            "updatedBy": {"name": "admin@example.com", "source": "api"},
        }
        _, _ = _setup_ddb(monkeypatch, current_item=invalid_item)

        resp = sl._handle(_admin_event("GET"))
        assert resp["statusCode"] == 200
        state = json.loads(resp["body"])
        assert state.get("problem") == "invalid", (
            f"settings problem 'invalid' must be preserved; got problem={state.get('problem')!r}"
        )
        assert state.get("carSetProblem") == "car_set_unreadable", (
            f"car_set failure must set carSetProblem; got carSetProblem={state.get('carSetProblem')!r}"
        )
