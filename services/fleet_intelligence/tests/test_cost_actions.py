"""
Red-phase tests for the Group 6 cost-actions route (task 1.6).
All tests are xfail(strict=True) until Group 6 implements the code; remove
the xfail markers when marking task 6.2 [x].

## Interface Group 6 will implement (task 6.2)

### POST /api/v1/fleet-intelligence/cost-actions
    Added to index.handler(), behind the existing Cognito authorizer.

    Request body (required fields):
        cost_action (str): one of shift_to_depot_off_peak, schedule_inspection,
                           reassign_or_remarket, driver_coaching
        vehicle_vin  (str): the vehicle's ADP VIN (not vehicleId)
        month        (str): "YYYY-MM"
        cause        (str): one of charging_rate, charging_mix, repeat_repair,
                            low_utilisation, efficiency, unclear
        finding_id   (str): the AVX Finding that triggered this action

    Fleet check (spec D9, D14): The vehicle_vin is resolved to a fleetId via
    the vehicles DDB table (same _scan_vehicles_table path as the read routes).
    This is a WRITE, so read scope is not enough: _auth.authorize_fleet_scope
    admits fleet-viewer on every fleet and fleet-guest / dispatcher on theirs.
    Only operator standing may record a cost action: platform-admin, or
    fleet-operator holding the vehicle's fleet in custom:fleetIds (the same
    standing AVX requires for FI decisions, contract § 4). Anything else, a
    vehicle in a fleet the caller does not hold, or a VIN that resolves to no
    fleet → 403 with no DynamoDB write (403, not 404, so the route is not a
    VIN-existence oracle).

    Approver (spec D9): the verified token's claims["sub"] (immutable), stored
    as ``approver_sub``. Not ``email``: the CMS app client may write ``email``
    and the pool does not re-verify it (AVX issue
    2026-09-24-drivers-me-trusts-unverified-client-writable-email). A body
    field named "approver" (or "approver_sub") is discarded. Like AVX
    ``decided_by.id``, the sub stays server-side; the screen shows whether the
    caller made the decision, not who did (contract § 11a).

    Success: 200 {"record_id": <str>} and a DynamoDB PutItem to
    cms-{stage}-storage-cost-actions (RETAIN, PITR) with:
        record_id (str, deterministic from finding_id), vin, fleet_id, action,
        month, cause, approver_sub, finding_id, created_at (ISO-8601 UTC)

    Response body (contract § 7, § 11a): every response body — 200 (first call
    and replay), 409, and lost-race 200 — contains exactly {"record_id": <str>}
    or {"error": <str>}.  The approver_sub, vin, fleet_id, created_at and all
    other item fields are stored server-side and are never returned to the
    browser.

    Idempotency: the write is a conditional put keyed on ``record_id``
    (derived from ``finding_id``) using ``attribute_not_exists(record_id)``.
    On a ConditionalCheckFailedException the handler reads the stored record
    with ConsistentRead=True and compares body fields (cost_action, vehicle_vin,
    month, cause): same body → 200 with the stored record_id; different
    body → 409.  CmsExecutor retries (contract § 10a) make this a correctness
    requirement, not a nicety.

    Errors: 400 on missing required fields, an empty finding_id, a cost_action
            outside (shift_to_depot_off_peak, schedule_inspection,
            reassign_or_remarket, driver_coaching), a cause outside
            (charging_rate, charging_mix, repeat_repair, low_utilisation,
            efficiency, unclear), or a month not matching
            ^\\d{4}-(0[1-9]|1[0-2])$;
            403 on fleet check failure or when the verified token sub is
            missing or empty (a body field named "approver_sub" or "approver"
            is discarded and never used as a fallback);
            409 when finding_id is already recorded with a different body.

### index._handle_cost_actions  (new internal handler, added by task 6.2)
    The xfail guard used throughout this file: if this symbol cannot be
    imported, the route has not been wired yet.

### index._COST_ACTIONS_TABLE  (new module-level constant)
    Like _PM_SCHEDULES_TABLE = os.environ.get("PM_SCHEDULES_TABLE_NAME", ""),
    this will be:
        _COST_ACTIONS_TABLE = os.environ.get("COST_ACTIONS_TABLE_NAME", "")
    It is the DynamoDB table name for the write in _handle_cost_actions.
"""
from __future__ import annotations

import json
import os

import pytest
from botocore.exceptions import ClientError
from unittest.mock import MagicMock, patch


# ── helpers ───────────────────────────────────────────────────────────────────

def _raise_conditional_check_failed() -> None:
    """Raise the real botocore ConditionalCheckFailedException."""
    raise ClientError(
        {
            "Error": {
                "Code": "ConditionalCheckFailedException",
                "Message": "The conditional request failed.",
            }
        },
        "PutItem",
    )


def _cost_action_event(body, *, fleet_ids="flt-A", claims=None):
    """Build a POST /api/v1/fleet-intelligence/cost-actions proxy event.

    ``fleet_ids`` is the CSV value for custom:fleetIds in the operator claims.
    Pass ``claims`` directly to override entirely (e.g. platform-admin callers).
    """
    effective_claims = claims if claims is not None else {
        "cognito:groups": "fleet-operator",
        "custom:fleetIds": fleet_ids,
        "email": "operator@example.com",
        "sub": "usr-operator-001",
    }
    return {
        "httpMethod": "POST",
        "resource": "/api/v1/fleet-intelligence/cost-actions",
        "path": "/api/v1/fleet-intelligence/cost-actions",
        "queryStringParameters": {},
        "pathParameters": {},
        "body": json.dumps(body),
        "requestContext": {"authorizer": {"claims": effective_claims}},
    }


_COST_ACTIONS_ENV = {
    "ADP_STAGE": "staging",
    "COST_ACTIONS_TABLE_NAME": "cms-staging-storage-cost-actions",
    "VEHICLES_TABLE_NAME": "cms-staging-storage-vehicles",
}

_VALID_BODY = {
    "cost_action": "schedule_inspection",
    "vehicle_vin": "MRD0000000010",
    "month": "2026-08",
    "cause": "repeat_repair",
    "finding_id": "fnd-test-001",
}


# ── fleet check — property test ───────────────────────────────────────────────

@pytest.mark.no_default_admin_claims
@pytest.mark.parametrize("caller_fleets,vehicle_fleet", [
    # Three distinct (caller, vehicle) pairs — property: for any disjoint pair,
    # the route must return 403 and write nothing.
    ("flt-A",                    "flt-B"),
    ("flt-meridian-range-001",   "FLEET-DEMO-PUBLIC"),
    ("flt-X,flt-Y",              "flt-Z"),
])
def test_cost_action_fleet_check_rejects_vehicle_in_different_fleet(
    caller_fleets, vehicle_fleet, monkeypatch
):
    """Property: POST /cost-actions returns 403 and writes nothing when the
    vehicle's fleet is not in the caller's authorized fleets.

    Mutation Group 6 must run before marking task 6.2 [x]:
        In _handle_cost_actions, remove or comment out the fleet-check guard
        (the block that returns 403 when the vehicle's resolved fleet_id is
        not in the caller's authorized set).  With this mutation every
        parametrize case below must fail — the response becomes 200 and
        ddb_mock.put_item is called.  Record the attempt in decisions.md.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    ddb_mock = MagicMock()
    monkeypatch.setattr(index, "_table", lambda name: ddb_mock)

    body = {**_VALID_BODY, "vehicle_vin": "MRD0000000099"}
    # The VIN resolves to vehicle_fleet, which the caller does NOT hold.
    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            return_value=("VEH-099", vehicle_fleet),
        ):
            event = _cost_action_event(body, fleet_ids=caller_fleets)
            resp = index.handler(event)

    assert resp["statusCode"] == 403, (
        f"Expected 403 for caller_fleets={caller_fleets!r} "
        f"acting on vehicle in fleet {vehicle_fleet!r}; got {resp['statusCode']}"
    )
    ddb_mock.put_item.assert_not_called()


@pytest.mark.no_default_admin_claims
def test_cost_action_succeeds_when_vehicle_fleet_in_caller_fleets(monkeypatch):
    """Fleet-operator posting for a vehicle in their own fleet gets 200.

    Happy-path baseline: complements the property test above.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    ddb_mock = MagicMock()
    ddb_mock.put_item.return_value = {}
    ddb_mock.get_item.return_value = {}  # no existing record → first-call path
    monkeypatch.setattr(index, "_table", lambda name: ddb_mock)

    body = {**_VALID_BODY, "vehicle_vin": "MRD0000000010"}
    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            return_value=("VEH-010", "flt-A"),
        ):
            # Caller holds flt-A; vehicle is in flt-A → authorized
            event = _cost_action_event(body, fleet_ids="flt-A")
            resp = index.handler(event)

    assert resp["statusCode"] == 200, f"Expected 200 for authorized action; got {resp}"
    ddb_mock.put_item.assert_called_once()


# ── approver from token, never body ──────────────────────────────────────────

def _capture_write(monkeypatch, index):
    written_items: list[dict] = []

    class _CapturingTable:
        """Stateful capturing table mock.

        Supports both put_item and get_item so the idempotent conditional-write
        implementation (decisions item 6: same body → 200 same record, different
        body → 409) can handle ConditionalCheckFailedException without
        AttributeError.  Accepts ``**kwargs`` for both methods.  Keyed on
        ``record_id``.
        """
        def __init__(self):
            self._stored: dict = {}

        def put_item(self, **kwargs):  # noqa: N803
            item = kwargs.get("Item", {})
            condition = kwargs.get("ConditionExpression", "")
            record_id = item.get("record_id")
            if "attribute_not_exists" in str(condition) and record_id in self._stored:
                _raise_conditional_check_failed()
            if record_id is not None:
                self._stored[record_id] = dict(item)
            written_items.append(item)
            return {}

        def get_item(self, **kwargs):  # noqa: N803
            key = kwargs.get("Key", {})
            record_id = key.get("record_id")
            item = self._stored.get(record_id)
            return {"Item": dict(item)} if item else {}

    monkeypatch.setattr(index, "_table", lambda name: _CapturingTable())
    return written_items


@pytest.mark.no_default_admin_claims
def test_approver_is_token_sub_never_body_or_email(monkeypatch):
    """The record's approver is the verified token's ``sub``.

    The body carries spoofed ``approver`` / ``approver_sub`` values and the
    token carries an ``email``: neither the body nor the email may reach the
    record. Spec D9: "approver from the verified token".
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    written_items = _capture_write(monkeypatch, index)
    body = {
        **_VALID_BODY,
        "vehicle_vin": "MRD0000000020",
        "approver": "spoofed-attacker@example.com",
        "approver_sub": "usr-spoofed-999",
    }
    claims = {
        "cognito:groups": "fleet-operator",
        "custom:fleetIds": "flt-A",
        "email": "client-writable@example.com",
        "sub": "usr-real-001",
    }
    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            return_value=("VEH-020", "flt-A"),
        ):
            resp = index.handler(_cost_action_event(body, claims=claims))

    assert resp["statusCode"] == 200, f"Expected 200 after authorised action; got {resp}"
    assert len(written_items) == 1, "Expected exactly one DynamoDB write"
    record = written_items[0]
    assert record.get("approver_sub") == "usr-real-001"
    flat = json.dumps(record, default=str)
    for leaked in ("spoofed-attacker@example.com", "usr-spoofed-999",
                   "client-writable@example.com"):
        assert leaked not in flat, f"{leaked!r} reached the stored record"


@pytest.mark.no_default_admin_claims
def test_missing_sub_claim_is_refused(monkeypatch):
    """No ``sub`` in the verified claims → 403 and no write (fail closed)."""
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    written_items = _capture_write(monkeypatch, index)
    claims = {"cognito:groups": "fleet-operator", "custom:fleetIds": "flt-A",
              "email": "operator@example.com"}
    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            return_value=("VEH-010", "flt-A"),
        ):
            resp = index.handler(_cost_action_event(_VALID_BODY, claims=claims))

    assert resp["statusCode"] == 403
    assert written_items == []


# ── operator standing, not read scope ────────────────────────────────────────

@pytest.mark.no_default_admin_claims
@pytest.mark.parametrize("groups", ["fleet-viewer", "fleet-guest", "dispatcher"])
def test_read_only_roles_cannot_record_a_cost_action(groups, monkeypatch):
    """fleet-viewer reads every fleet and fleet-guest / dispatcher read theirs,
    but none of them may record a cost action, even on a vehicle in scope.

    Mutation Group 6 must run: gate the route on authorize_fleet_scope alone
    (read scope); every case here must then fail.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    written_items = _capture_write(monkeypatch, index)
    claims = {"cognito:groups": groups, "custom:fleetIds": "flt-A",
              "sub": "usr-reader-001"}
    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            return_value=("VEH-010", "flt-A"),
        ):
            resp = index.handler(_cost_action_event(_VALID_BODY, claims=claims))

    assert resp["statusCode"] == 403, f"{groups} recorded a cost action: {resp}"
    assert written_items == []


@pytest.mark.no_default_admin_claims
def test_platform_admin_may_record_on_any_fleet(monkeypatch):
    """platform-admin has operator standing on every fleet (contract § 4)."""
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    written_items = _capture_write(monkeypatch, index)
    claims = {"cognito:groups": "platform-admin", "sub": "usr-admin-001"}
    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            return_value=("VEH-010", "flt-B"),
        ):
            resp = index.handler(_cost_action_event(_VALID_BODY, claims=claims))

    assert resp["statusCode"] == 200
    assert len(written_items) == 1 and written_items[0]["fleet_id"] == "flt-B"


@pytest.mark.no_default_admin_claims
def test_vin_resolving_to_no_fleet_is_refused_for_admin(monkeypatch):
    """A VIN the vehicles table cannot place in a fleet → 403 for platform-admin too.

    Runs as platform-admin (not fleet-operator) to test the explicit
    'no fleet → 403' guard independently of the fleet-membership check.
    A platform-admin caller passes all group checks, so only the unresolved-VIN
    guard can produce the 403.

    Mutation Group 6 must run before marking task 6.2 [x] (W2):
        Delete the explicit 'if not fleet_id: return 403' guard (not the
        fleet-operator membership check). With this mutation, platform-admin
        with an absent VIN or an empty fleetId gets 200 with fleet_id=''.
        Record the attempt in decisions.md.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    written_items = _capture_write(monkeypatch, index)
    claims = {"cognito:groups": "platform-admin", "sub": "usr-admin-001"}
    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            return_value=None,  # VIN absent from vehicles table
        ):
            resp = index.handler(_cost_action_event(_VALID_BODY, claims=claims))

    assert resp["statusCode"] == 403
    assert written_items == []


@pytest.mark.no_default_admin_claims
def test_vin_with_empty_fleet_id_is_refused_for_admin(monkeypatch):
    """A VIN present in the vehicles table but with an empty fleetId → 403.

    _resolve_vehicle_for_cost_action returns (vehicleId, "") for a vehicle whose
    fleetId was never set.  The handler must treat this as unresolved and refuse
    (D8: fail closed, 403 not 404).  Runs as platform-admin to isolate the
    fleet_id guard from the membership check.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    written_items = _capture_write(monkeypatch, index)
    claims = {"cognito:groups": "platform-admin", "sub": "usr-admin-001"}
    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            return_value=("VEH-010", ""),  # empty fleetId
        ):
            resp = index.handler(_cost_action_event(_VALID_BODY, claims=claims))

    assert resp["statusCode"] == 403, (
        "A VIN with empty fleetId must be refused; got %r" % resp["statusCode"]
    )
    assert written_items == []


# ── input validation ──────────────────────────────────────────────────────────

@pytest.mark.parametrize("missing_field", [
    "cost_action", "vehicle_vin", "month", "cause", "finding_id",
])
def test_cost_action_returns_400_on_missing_required_field(missing_field):
    """POST /cost-actions returns 400 when any required field is absent."""
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    body = {k: v for k, v in _VALID_BODY.items() if k != missing_field}
    event = _cost_action_event(body)
    resp = index.handler(event)

    assert resp["statusCode"] == 400, (
        f"Expected 400 when {missing_field!r} is absent; got {resp['statusCode']}"
    )



# ── operator standing: read scope must not stand in ──────────────────────────

@pytest.mark.no_default_admin_claims
def test_operator_plus_viewer_cross_fleet_is_refused(monkeypatch):
    """fleet-operator+fleet-viewer holding flt-A cannot act on a flt-B vehicle.

    M5a mutant uses authorize_fleet_scope as the standing check.
    authorize_fleet_scope returns True for fleet-viewer (cross-fleet READ group),
    so operator+viewer claims pass M5a's combined check even for flt-B.
    The correct implementation uses only the fleet-operator membership check
    (operator group AND vehicle fleet in custom:fleetIds); read scope must not
    stand in.  W1: this case was absent, M5a survived.

    Mutation Group 6 must run: gate the route on authorize_fleet_scope alone
    (read scope): this case (flt-A holder acting on flt-B vehicle) must then
    return 200 and write a record.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    written_items = _capture_write(monkeypatch, index)
    claims = {
        "cognito:groups": "fleet-operator,fleet-viewer",
        "custom:fleetIds": "flt-A",
        "sub": "usr-op-viewer-001",
    }
    body = {**_VALID_BODY, "vehicle_vin": "MRD0000000050"}
    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            return_value=("VEH-050", "flt-B"),  # vehicle in flt-B
        ):
            resp = index.handler(_cost_action_event(body, claims=claims))

    assert resp["statusCode"] == 403, (
        "fleet-operator+fleet-viewer holding flt-A must not act on flt-B vehicle; "
        "got %r" % resp["statusCode"]
    )
    assert written_items == []


# ── idempotent record: one decision per finding ───────────────────────────────
# decisions item 6: record is idempotent on finding_id.
# CmsExecutor retries (contract § 10a) make this a correctness requirement.


class _FakeTable:
    """Stateful fake DynamoDB table for idempotency tests.

    Items are keyed by ``record_id`` (deterministic from ``finding_id``).
    Accepts ``**kwargs`` for both put_item and get_item to support
    ConditionExpression and ConsistentRead arguments.  When
    ``ConditionExpression`` contains ``attribute_not_exists`` and the
    ``record_id`` is already stored, raises a real botocore
    ConditionalCheckFailedException so the handler's catch block is reached.
    """

    def __init__(self):
        self._items: dict = {}
        self.write_count: int = 0

    def put_item(self, **kwargs):  # noqa: N803
        item = kwargs.get("Item", {})
        condition = kwargs.get("ConditionExpression", "")
        record_id = item.get("record_id")
        if "attribute_not_exists" in str(condition) and record_id in self._items:
            _raise_conditional_check_failed()
        if record_id is not None:
            self._items[record_id] = dict(item)
        self.write_count += 1
        return {}

    def get_item(self, **kwargs):  # noqa: N803
        key = kwargs.get("Key", {})
        record_id = key.get("record_id")
        item = self._items.get(record_id)
        return {"Item": dict(item)} if item else {}


@pytest.mark.no_default_admin_claims
def test_idempotent_record_same_body_returns_stored_record(monkeypatch):
    """Same finding_id + same body → 200, same record_id, exactly one write.

    CmsExecutor retries: if CMS processed the POST but the response was lost,
    the retry must get the same record_id back (not a second write).
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    fake_table = _FakeTable()
    monkeypatch.setattr(index, "_table", lambda name: fake_table)

    claims = {"cognito:groups": "platform-admin", "sub": "usr-admin-001"}
    body = {**_VALID_BODY, "vehicle_vin": "MRD0000000060"}

    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            return_value=("VEH-060", "flt-A"),
        ):
            resp1 = index.handler(_cost_action_event(body, claims=claims))
            resp2 = index.handler(_cost_action_event(body, claims=claims))

    assert resp1["statusCode"] == 200, f"First call expected 200; got {resp1}"
    assert resp2["statusCode"] == 200, f"Replay expected 200; got {resp2}"
    record_id_1 = json.loads(resp1["body"])["record_id"]
    record_id_2 = json.loads(resp2["body"])["record_id"]
    assert record_id_1 == record_id_2, (
        "Replay must return the same record_id; "
        f"first={record_id_1!r}, second={record_id_2!r}"
    )
    assert fake_table.write_count == 1, (
        f"Same body must write exactly once; got write_count={fake_table.write_count}"
    )


@pytest.mark.no_default_admin_claims
def test_idempotent_record_different_body_returns_409(monkeypatch):
    """Same finding_id + different body → 409, no second write.

    Once a decision is recorded for a finding_id, a conflicting decision
    (different cost_action for the same finding) must be refused.  One
    decision per Finding, contract § 4.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    fake_table = _FakeTable()
    monkeypatch.setattr(index, "_table", lambda name: fake_table)

    claims = {"cognito:groups": "platform-admin", "sub": "usr-admin-001"}
    body1 = {**_VALID_BODY, "vehicle_vin": "MRD0000000070", "cost_action": "schedule_inspection"}
    body2 = {**body1, "cost_action": "driver_coaching"}  # different action, same finding_id

    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            return_value=("VEH-070", "flt-A"),
        ):
            resp1 = index.handler(_cost_action_event(body1, claims=claims))
            resp2 = index.handler(_cost_action_event(body2, claims=claims))

    assert resp1["statusCode"] == 200, f"First decision expected 200; got {resp1}"
    assert resp2["statusCode"] == 409, (
        f"Conflicting decision for same finding_id must return 409; got {resp2['statusCode']}"
    )
    assert fake_table.write_count == 1, (
        f"Conflicting action must not write a second record; got write_count={fake_table.write_count}"
    )


# ── lost-race idempotency ─────────────────────────────────────────────────────
# Two concurrent CmsExecutor retries both read "no item" (the race window).
# The first retry's conditional put commits; the second's fails with
# ConditionalCheckFailedException.  The second retry then reads back with
# ConsistentRead=True.
#
# _RaceTable models this: get_item returns {} without ConsistentRead (the
# pre-commit view both retries see), and the actual stored item with
# ConsistentRead=True (the post-commit read-back).
# Get-then-put fails these tests (reads empty, writes again, write_count = 2).
# Conditional write passes (exception → ConsistentRead read-back, write_count = 1).


class _RaceTable:
    """Fake table for the lost-race idempotency tests.

    Models the interleaving in a real DynamoDB race:
    - Before a conditional put on a given ``record_id`` raises
      ``ConditionalCheckFailedException``, ``get_item`` returns no item for that
      key, whether or not ``ConsistentRead=True``.  This simulates the race window
      in which both concurrent retries read before either write commits.
    - Once a conditional put has raised ``ConditionalCheckFailedException`` for a
      ``record_id`` (meaning the first retry's write already committed), ``get_item``
      returns the stored item — both consistent and eventually-consistent.  This
      simulates the read-back that the losing retry performs after the exception.

    Why this is needed (W1): an eventually-consistent-only fake allows a
    get-then-put with ``ConsistentRead=True`` to read the stored item on the second
    call and avoid writing again, which makes it pass both race tests despite being
    wrong for real DynamoDB (where two concurrent retries both read before either
    writes, so even a consistent pre-read sees no item, and both proceed to write).

    Any unconditional put (no ``attribute_not_exists``) writes a second time and
    produces ``write_count == 2``, failing both race tests.
    """

    def __init__(self):
        self._items: dict = {}
        self._raised_for: set = set()   # record_ids for which CCF was raised
        self.write_count: int = 0

    def put_item(self, **kwargs):  # noqa: N803
        item = kwargs.get("Item", {})
        condition = kwargs.get("ConditionExpression", "")
        record_id = item.get("record_id")
        if "attribute_not_exists" in str(condition) and record_id in self._items:
            self._raised_for.add(record_id)  # mark so get_item can see the item
            _raise_conditional_check_failed()
        if record_id is not None:
            self._items[record_id] = dict(item)
        self.write_count += 1
        return {}

    def get_item(self, **kwargs):  # noqa: N803
        key = kwargs.get("Key", {})
        record_id = key.get("record_id")
        # Only return the stored item if a ConditionalCheckFailedException was
        # previously raised for this record_id.  Before that happens (the race
        # window), both consistent and eventually-consistent reads return nothing.
        if record_id not in self._raised_for:
            return {}
        item = self._items.get(record_id)
        return {"Item": dict(item)} if item else {}


@pytest.mark.no_default_admin_claims
def test_race_lost_same_body_returns_stored_record(monkeypatch):
    """Second retry loses the race, same body → 200 with stored record, one write.

    Both retries read no item (the race window) and attempt a write.  The first
    retry's conditional put commits (write_count = 1).  The second retry's
    conditional put fails with ConditionalCheckFailedException; it reads back
    with ConsistentRead=True and finds the first retry's record.  Same body →
    200 with the stored record_id.  write_count must remain 1: the second retry
    must not write a second record.

    Get-then-put fails this test: the second retry reads empty (no ConsistentRead)
    and writes again unconditionally → write_count = 2.
    Conditional write passes: the exception leads to a ConsistentRead read-back
    → 200 with the stored record, write_count = 1.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    race_table = _RaceTable()
    monkeypatch.setattr(index, "_table", lambda name: race_table)

    claims = {"cognito:groups": "platform-admin", "sub": "usr-admin-001"}
    body = {**_VALID_BODY, "vehicle_vin": "MRD0000000080"}

    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            return_value=("VEH-080", "flt-A"),
        ):
            resp1 = index.handler(_cost_action_event(body, claims=claims))  # first retry wins
            resp2 = index.handler(_cost_action_event(body, claims=claims))  # second loses race

    assert resp1["statusCode"] == 200, f"First retry expected 200; got {resp1}"
    assert resp2["statusCode"] == 200, (
        f"Lost-race same-body replay expected 200; got {resp2['statusCode']}"
    )
    record_id_1 = json.loads(resp1["body"])["record_id"]
    record_id_2 = json.loads(resp2["body"])["record_id"]
    assert record_id_1 == record_id_2, (
        "Lost-race replay must return the stored record_id; "
        f"first={record_id_1!r}, second={record_id_2!r}"
    )
    assert race_table.write_count == 1, (
        f"Second retry must not write; got write_count={race_table.write_count}"
    )


@pytest.mark.no_default_admin_claims
def test_race_lost_different_body_returns_409(monkeypatch):
    """Second retry loses the race, different body → 409, no second write.

    Same race scenario as above, but the second retry sends a different
    cost_action for the same finding_id.  The ConsistentRead read-back finds a
    body mismatch → 409 and no overwrite.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    race_table = _RaceTable()
    monkeypatch.setattr(index, "_table", lambda name: race_table)

    claims = {"cognito:groups": "platform-admin", "sub": "usr-admin-001"}
    body1 = {**_VALID_BODY, "vehicle_vin": "MRD0000000090", "cost_action": "schedule_inspection"}
    body2 = {**body1, "cost_action": "driver_coaching"}  # same finding_id, different action

    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            return_value=("VEH-090", "flt-A"),
        ):
            resp1 = index.handler(_cost_action_event(body1, claims=claims))  # first retry wins
            resp2 = index.handler(_cost_action_event(body2, claims=claims))  # second loses race

    assert resp1["statusCode"] == 200, f"First retry expected 200; got {resp1}"
    assert resp2["statusCode"] == 409, (
        f"Lost-race different-body retry expected 409; got {resp2['statusCode']}"
    )
    assert race_table.write_count == 1, (
        f"Lost-race different body must not write a second record; "
        f"got write_count={race_table.write_count}"
    )



# ── response body never exposes sub ──────────────────────────────────────────
# Contract § 7 and § 11a: the verified token sub is stored server-side and
# never returned to the browser.  Mutation M7 ("return _ok({"record_id":
# record_id, **item})") would leak approver_sub, vin, fleet_id, created_at
# and finding_id on any 200 path.


@pytest.mark.no_default_admin_claims
def test_success_response_body_is_record_id_only(monkeypatch):
    """200 response body is {"record_id": <str>} only: no approver_sub, sub, created_at.

    Mutation M7 ("return _ok({"record_id": record_id, **item})") would add
    approver_sub, vin, fleet_id, finding_id and created_at to the browser
    response on the first-call 200 path.  A forbidden-key check catches that
    regression here and on the replay / lost-race paths below.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    written_items = _capture_write(monkeypatch, index)
    claims = {"cognito:groups": "platform-admin", "sub": "usr-admin-sec-001"}
    body = {**_VALID_BODY, "vehicle_vin": "MRD0000000011"}

    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            return_value=("VEH-011", "flt-A"),
        ):
            resp = index.handler(_cost_action_event(body, claims=claims))

    assert resp["statusCode"] == 200, f"Expected 200; got {resp}"
    assert len(written_items) == 1, "Expected exactly one DynamoDB write"
    parsed = json.loads(resp["body"])
    assert set(parsed.keys()) == {"record_id"}, (
        f"200 body must contain only 'record_id'; got keys {set(parsed.keys())!r}"
    )
    for forbidden in ("approver_sub", "sub", "email", "created_at", "vin", "fleet_id"):
        assert forbidden not in parsed, (
            f"{forbidden!r} must not appear in the 200 response body"
        )


@pytest.mark.no_default_admin_claims
def test_replay_response_body_is_record_id_only(monkeypatch):
    """200 body on a same-body replay is also {"record_id": <str>} only.

    Mutation M7 affects the ConditionalCheckFailedException branch too: if the
    stored item is returned verbatim on replay the approver_sub from the first
    writer reaches every subsequent caller in the retry loop.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    fake_table = _FakeTable()
    monkeypatch.setattr(index, "_table", lambda name: fake_table)

    claims = {"cognito:groups": "platform-admin", "sub": "usr-admin-sec-002"}
    body = {**_VALID_BODY, "vehicle_vin": "MRD0000000012"}

    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            return_value=("VEH-012", "flt-A"),
        ):
            resp1 = index.handler(_cost_action_event(body, claims=claims))
            resp2 = index.handler(_cost_action_event(body, claims=claims))  # same-body replay

    assert resp1["statusCode"] == 200 and resp2["statusCode"] == 200, (
        f"Both calls must be 200; got {resp1['statusCode']}, {resp2['statusCode']}"
    )
    for label, resp in [("first-call", resp1), ("replay", resp2)]:
        parsed = json.loads(resp["body"])
        assert set(parsed.keys()) == {"record_id"}, (
            f"{label} 200 body must contain only 'record_id'; got {set(parsed.keys())!r}"
        )
        for forbidden in ("approver_sub", "sub", "email", "created_at", "vin", "fleet_id"):
            assert forbidden not in parsed, (
                f"{forbidden!r} must not appear in the {label} 200 response body"
            )


@pytest.mark.no_default_admin_claims
def test_race_lost_same_body_response_body_is_record_id_only(monkeypatch):
    """200 body on a lost-race same-body replay is {"record_id": <str>} only.

    The lost-race path goes through ConditionalCheckFailedException → ConsistentRead
    read-back → same body → 200.  Mutation M7 could return the stored item
    verbatim from this branch, leaking the first writer's approver_sub to the
    losing retry's caller — a cross-operator identity leak on the same fleet.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    race_table = _RaceTable()
    monkeypatch.setattr(index, "_table", lambda name: race_table)

    claims = {"cognito:groups": "platform-admin", "sub": "usr-admin-sec-003"}
    body = {**_VALID_BODY, "vehicle_vin": "MRD0000000083"}

    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            return_value=("VEH-083", "flt-A"),
        ):
            resp1 = index.handler(_cost_action_event(body, claims=claims))
            resp2 = index.handler(_cost_action_event(body, claims=claims))  # loses race

    assert resp1["statusCode"] == 200 and resp2["statusCode"] == 200, (
        f"Both calls must be 200; got {resp1['statusCode']}, {resp2['statusCode']}"
    )
    parsed = json.loads(resp2["body"])  # the losing retry's response
    assert set(parsed.keys()) == {"record_id"}, (
        f"Lost-race 200 body must contain only 'record_id'; got {set(parsed.keys())!r}"
    )
    for forbidden in ("approver_sub", "sub", "email", "created_at", "vin", "fleet_id"):
        assert forbidden not in parsed, (
            f"{forbidden!r} must not appear in the lost-race 200 response body"
        )


@pytest.mark.no_default_admin_claims
def test_409_response_body_never_exposes_approver_sub(monkeypatch):
    """409 response body must not expose approver_sub, vin, or created_at.

    Contract § 7 applies to all response paths including conflict errors.  A
    mutation returning a read-back item verbatim on the 409 branch would leak
    the first writer's approver_sub to the conflicting caller.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    fake_table = _FakeTable()
    monkeypatch.setattr(index, "_table", lambda name: fake_table)

    claims = {"cognito:groups": "platform-admin", "sub": "usr-admin-sec-004"}
    body1 = {**_VALID_BODY, "vehicle_vin": "MRD0000000013",
             "cost_action": "schedule_inspection"}
    body2 = {**body1, "cost_action": "driver_coaching"}  # same finding_id, different action

    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            return_value=("VEH-013", "flt-A"),
        ):
            resp1 = index.handler(_cost_action_event(body1, claims=claims))
            resp2 = index.handler(_cost_action_event(body2, claims=claims))

    assert resp1["statusCode"] == 200
    assert resp2["statusCode"] == 409, (
        f"Expected 409 for conflicting body; got {resp2['statusCode']}"
    )
    parsed = json.loads(resp2["body"])
    for forbidden in ("approver_sub", "sub", "email", "vin", "fleet_id", "created_at",
                      "approver", "action", "cause", "month", "finding_id"):
        assert forbidden not in parsed, (
            f"{forbidden!r} must not appear in the 409 response body; got {parsed}"
        )


# ── missing or empty sub with body approver ───────────────────────────────────
# Mutation M2a: sub = claims.get("sub") or body.get("approver_sub").
# When the token sub is None/empty and the body carries approver_sub, the
# fallback promotes the body-supplied value to the stored record.
# test_missing_sub_claim_is_refused uses _VALID_BODY (no approver_sub), which
# passes the fallback silently (M2a short-circuits because the key is absent).
# These cases extend coverage to the fallback path itself.


@pytest.mark.no_default_admin_claims
@pytest.mark.parametrize("claims_sub,body_extra", [
    # M2a cases: missing/empty sub AND body carries approver_sub
    (None, {"approver_sub": "usr-attacker-001"}),
    ("",   {"approver_sub": "usr-attacker-001"}),
    # Body carries "approver" instead — no fallback should pick it up either
    (None, {"approver": "attacker@example.com"}),
    # Empty sub with no body approver (Suggestion: pins the empty-string shape)
    ("",   {}),
])
def test_missing_or_empty_sub_refuses_even_with_body_approver(
    claims_sub, body_extra, monkeypatch
):
    """Missing or empty token sub → 403 and no write, even when the body carries
    an ``approver_sub`` or ``approver`` field.

    Mutation M2a ("sub = claims.get('sub') or body.get('approver_sub')") silently
    promotes the body-supplied sub when the token sub is absent or empty.  Cases
    (None, approver_sub=attacker) and ("", approver_sub=attacker) expose that
    fallback — the existing ``test_missing_sub_claim_is_refused`` sends
    ``_VALID_BODY`` without an ``approver_sub`` key so M2a's ``or`` branch is
    never reached.

    The ("", {}) case pins the stronger shape from the Suggestion: Cognito never
    emits an empty sub, but ``claims.get("sub") == ""`` (falsy) must be treated
    identically to sub being absent.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    written_items = _capture_write(monkeypatch, index)
    claims: dict = {
        "cognito:groups": "fleet-operator",
        "custom:fleetIds": "flt-A",
        "email": "operator@example.com",
    }
    if claims_sub is not None:
        claims["sub"] = claims_sub
    body = {**_VALID_BODY, **body_extra}

    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            return_value=("VEH-010", "flt-A"),
        ):
            resp = index.handler(_cost_action_event(body, claims=claims))

    assert resp["statusCode"] == 403, (
        f"Expected 403 for claims_sub={claims_sub!r}, body_extra={body_extra!r}; "
        f"got {resp['statusCode']}"
    )
    assert written_items == [], (
        f"Expected no write for claims_sub={claims_sub!r}, body_extra={body_extra!r}"
    )


# ── enum and month format validation ──────────────────────────────────────────
# cost_action enum (D9): shift_to_depot_off_peak, schedule_inspection,
#                        reassign_or_remarket, driver_coaching
# cause enum (D9):       charging_rate, charging_mix, repeat_repair,
#                        low_utilisation, efficiency, unclear
# month regex:           ^\d{4}-(0[1-9]|1[0-2])$


@pytest.mark.no_default_admin_claims
@pytest.mark.parametrize("bad_action", [
    "delete_vehicle",
    "no_action",
])
def test_invalid_cost_action_gives_400(bad_action, monkeypatch):
    """A cost_action value outside the D9 enum gives 400 with no write.

    Mutation: removing the enum check lets arbitrary strings (including
    XSS payloads or SQL-like tokens) pass to DDB and reach the Cost screen.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    written_items = _capture_write(monkeypatch, index)
    claims = {"cognito:groups": "platform-admin", "sub": "usr-admin-001"}
    body = {**_VALID_BODY, "cost_action": bad_action}

    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        resp = index.handler(_cost_action_event(body, claims=claims))

    assert resp["statusCode"] == 400, (
        f"Expected 400 for cost_action={bad_action!r}; got {resp['statusCode']}"
    )
    assert written_items == []


@pytest.mark.no_default_admin_claims
@pytest.mark.parametrize("bad_cause", [
    "anything",
    "bad_cause",
])
def test_invalid_cause_gives_400(bad_cause, monkeypatch):
    """A cause value outside the D9 enum gives 400 with no write.

    Mutation: removing the enum check lets arbitrary strings pass to DDB.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    written_items = _capture_write(monkeypatch, index)
    claims = {"cognito:groups": "platform-admin", "sub": "usr-admin-001"}
    body = {**_VALID_BODY, "cause": bad_cause}

    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        resp = index.handler(_cost_action_event(body, claims=claims))

    assert resp["statusCode"] == 400, (
        f"Expected 400 for cause={bad_cause!r}; got {resp['statusCode']}"
    )
    assert written_items == []


@pytest.mark.no_default_admin_claims
@pytest.mark.parametrize("bad_month", [
    "2026-13",      # month 13 is invalid
    "2026/08",      # wrong separator
    "",             # empty (also caught by required-field check; explicit here)
    "invalid",
    "a" * 65,       # too long
])
def test_invalid_month_gives_400(bad_month, monkeypatch):
    r"""A month not matching ^\d{4}-(0[1-9]|1[0-2])$ gives 400 with no write.

    Mutation: removing the format check lets arbitrary strings (including
    injection candidates) reach DDB and the rendered UI record and (via the
    action queue) back to AVX.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    written_items = _capture_write(monkeypatch, index)
    claims = {"cognito:groups": "platform-admin", "sub": "usr-admin-001"}
    body = {**_VALID_BODY, "month": bad_month}

    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        resp = index.handler(_cost_action_event(body, claims=claims))

    assert resp["statusCode"] == 400, (
        f"Expected 400 for month={bad_month!r}; got {resp['statusCode']}"
    )
    assert written_items == []


@pytest.mark.no_default_admin_claims
def test_empty_finding_id_gives_400(monkeypatch):
    """An empty finding_id gives 400 with no write.

    A handler that allows ``finding_id=""`` derives the same record_id for
    every caller (sha256("") = e3b0c44...), enabling cross-caller record
    collisions on the ConditionalCheckFailedException read-back path.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # ImportError → xfail
    from services.fleet_intelligence import index

    written_items = _capture_write(monkeypatch, index)
    claims = {"cognito:groups": "platform-admin", "sub": "usr-admin-001"}
    body = {**_VALID_BODY, "finding_id": ""}

    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        resp = index.handler(_cost_action_event(body, claims=claims))

    assert resp["statusCode"] == 400, (
        f"Expected 400 for empty finding_id; got {resp['statusCode']}"
    )
    assert written_items == []



# ===========================================================================
# W7: cost-actions edge cases — ConsistentRead, compare fields, 503 on missing
# ===========================================================================

class _ConsistentReadFakeTable(_FakeTable):
    """Like _FakeTable but get_item returns {} unless ConsistentRead=True.

    S12 killer: the handler must pass ConsistentRead=True on the read-back.
    A table that silently returns the stored item without ConsistentRead would
    allow an eventually-consistent read to return the stored item as if it were
    a fresh consistent read — masking the property.
    """

    def get_item(self, **kwargs):  # noqa: N803
        if not kwargs.get("ConsistentRead", False):
            return {}  # return nothing without ConsistentRead
        return super().get_item(**kwargs)


class _ConsistentReadRaceTable(_RaceTable):
    """Like _RaceTable but get_item returns {} unless ConsistentRead=True
    (after the CCF has been raised)."""

    def get_item(self, **kwargs):  # noqa: N803
        if not kwargs.get("ConsistentRead", False):
            return {}
        return super().get_item(**kwargs)


@pytest.mark.no_default_admin_claims
def test_consistent_read_is_required_on_read_back(monkeypatch):
    """S12 killer: the read-back after ConditionalCheckFailed must use ConsistentRead=True.

    If the handler uses ConsistentRead=False (or omits it), _ConsistentReadFakeTable
    returns {} and the handler falls through to 503 (missing stored item path).
    A handler with ConsistentRead=True gets the stored item back and returns 200.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # noqa: F401
    from services.fleet_intelligence import index

    table = _ConsistentReadFakeTable()
    monkeypatch.setattr(index, "_table", lambda name: table)

    claims = {"cognito:groups": "platform-admin", "sub": "usr-admin-001"}
    body = {**_VALID_BODY, "vehicle_vin": "MRD0000000200"}

    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            return_value=("VEH-200", "flt-A"),
        ):
            resp1 = index.handler(_cost_action_event(body, claims=claims))
            resp2 = index.handler(_cost_action_event(body, claims=claims))  # same body replay

    assert resp1["statusCode"] == 200, f"First call must be 200; got {resp1}"
    assert resp2["statusCode"] == 200, (
        f"Replay must be 200 (ConsistentRead=True returned the stored item); "
        f"if 503 the handler is using ConsistentRead=False; got {resp2}"
    )


@pytest.mark.no_default_admin_claims
@pytest.mark.parametrize("changed_field", ["cost_action", "vehicle_vin", "month", "cause"])
def test_409_requires_each_identity_field_to_match(changed_field, monkeypatch):
    """S11/S20 killer: the same-body compare covers ALL four identity fields.

    A 409 must fire when any single field differs. A compare that checks only
    cost_action (S11) or only vehicle_id (S20) would pass when month or cause
    changes.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # noqa: F401
    from services.fleet_intelligence import index

    fake_table = _FakeTable()
    monkeypatch.setattr(index, "_table", lambda name: fake_table)
    claims = {"cognito:groups": "platform-admin", "sub": "usr-admin-001"}
    vin = "MRD0000000300"

    # First call: record with valid body
    body1 = {
        "cost_action": "schedule_inspection",
        "vehicle_vin": vin,
        "month": "2026-08",
        "cause": "repeat_repair",
        "finding_id": "fnd-field-test",
    }

    # Second call: change exactly one field
    alternatives = {
        "cost_action": "driver_coaching",
        "vehicle_vin": "MRD0000000301",  # different VIN
        "month": "2026-09",
        "cause": "efficiency",
    }
    body2 = {**body1, changed_field: alternatives[changed_field]}

    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            side_effect=lambda dc, t, v: ("VEH-300", "flt-A") if v == vin else ("VEH-301", "flt-A"),
        ):
            resp1 = index.handler(_cost_action_event(body1, claims=claims))
            resp2 = index.handler(_cost_action_event(body2, claims=claims))

    assert resp1["statusCode"] == 200, f"First call expected 200; got {resp1}"
    assert resp2["statusCode"] == 409, (
        f"Changing {changed_field!r} must give 409; got {resp2['statusCode']}. "
        f"If 200: the compare does not check {changed_field!r}."
    )


@pytest.mark.no_default_admin_claims
def test_lost_race_missing_stored_item_returns_503(monkeypatch):
    """S11 + missing-stored killer: when read-back after CCF returns no item, 503 not 409.

    The contract: a CCF where the stored item is gone (deleted between the CCF and
    the read-back, or never committed) must return 503 (retryable) NOT 409 (permanent
    decline).  CmsExecutor treats 4xx as permanent; a 409 here would prevent all
    future retries after a race.
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # noqa: F401
    from services.fleet_intelligence import index

    class _VanishingTable:
        """CCF every time; read-back always returns {}."""
        def put_item(self, **kwargs):
            _raise_conditional_check_failed()

        def get_item(self, **kwargs):
            return {}  # item not found

    monkeypatch.setattr(index, "_table", lambda name: _VanishingTable())
    claims = {"cognito:groups": "platform-admin", "sub": "usr-admin-001"}

    with patch.dict(os.environ, _COST_ACTIONS_ENV):
        with patch(
            "services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
            return_value=("VEH-010", "flt-A"),
        ):
            resp = index.handler(_cost_action_event(_VALID_BODY, claims=claims))

    assert resp["statusCode"] == 503, (
        "When CCF read-back finds no stored item, must return 503 (retryable), "
        f"not 409 (permanent decline). Got {resp['statusCode']}"
    )


# ===========================================================================
# W7: GET /cost-actions — vehicleId filter, newest-first order, 200 cap
# ===========================================================================

class _CostActionsGetTable:
    """Fake DDB table for GET cost-actions tests.

    Handles three GSIs:
    - fleet_id-created_at-index (per-fleet GET)
    - record_kind-created_at-index (cross-fleet GET, W3)
    - vehicle_id-created_at-index (vehicle-tab GET, V1 / Fix G6-V1)

    Respects the Limit kwarg so bounded-query tests work.
    """

    def __init__(self, items):
        self._items = list(items)

    def query(self, IndexName, KeyConditionExpression, ExpressionAttributeValues,
              ScanIndexForward=False, ExclusiveStartKey=None, Limit=None):
        val = list(ExpressionAttributeValues.values())[0]
        if IndexName == "fleet_id-created_at-index":
            results = [i for i in self._items if i.get("fleet_id") == val]
        elif IndexName == "record_kind-created_at-index":
            results = [i for i in self._items if i.get("record_kind") == val]
        elif IndexName == "vehicle_id-created_at-index":
            results = [i for i in self._items if i.get("vehicle_id") == val]
        else:
            results = []
        if Limit is not None:
            results = results[:Limit]
        return {"Items": results}

    def scan(self, ExclusiveStartKey=None):
        # Retained for reference; should not be called after W3.
        return {"Items": list(self._items)}


def _ca_item(record_id, vehicle_id, fleet_id, action="schedule_inspection",
             month="2026-09", cause="efficiency", finding_id="fnd-1",
             created_at="2026-10-01T12:00:00+00:00", approver_sub="sub-001"):
    return {
        "record_id": record_id, "vehicle_id": vehicle_id, "fleet_id": fleet_id,
        "record_kind": "cost_action",  # W3: every record carries this for the new GSI
        "action": action, "month": month, "cause": cause,
        "finding_id": finding_id, "created_at": created_at,
        "approver_sub": approver_sub, "vin": f"VIN-{vehicle_id}",
    }


def _get_event(qs, sub="admin-sub"):
    return {
        "httpMethod": "GET",
        "resource": "/api/v1/fleet-intelligence/cost-actions",
        "path": "/api/v1/fleet-intelligence/cost-actions",
        "queryStringParameters": qs,
        "pathParameters": {},
        "body": None,
        "requestContext": {"authorizer": {"claims": {
            "cognito:groups": "platform-admin",
            "sub": sub,
        }}},
    }


@pytest.mark.no_default_admin_claims
def test_get_cost_actions_vehicle_id_filter():
    """S13 killer: GET /cost-actions?vehicleId= filters by vehicleId."""
    from services.fleet_intelligence import index

    items = [
        _ca_item("ca-a", "VEH-A", "flt-x"),
        _ca_item("ca-b", "VEH-B", "flt-x"),
    ]

    env = {
        "COST_ACTIONS_TABLE_NAME": "test-cost-actions",
        "VEHICLES_TABLE_NAME": "test-vehicles",
        "ADP_STAGE": "staging",
        "ADP_DATA_PROVENANCE": "simulated",
    }

    # The vehicleId-only path resolves the fleet from the vehicles table via GetItem.
    with patch.dict(os.environ, env), \
         patch.object(index, "_table",
                      return_value=_CostActionsGetTable(items)), \
         patch(
             "services.fleet_intelligence.index._resolve_vehicle_for_get",
             side_effect=lambda dc, t, vid: {"VEH-A": "flt-x", "VEH-B": "flt-x"}.get(vid),
         ):
        resp = index.handler(_get_event({"vehicleId": "VEH-A"}))

    assert resp["statusCode"] == 200, resp
    body = json.loads(resp["body"])
    vehicle_ids = [r["vehicleId"] for r in body["data"]]
    assert vehicle_ids == ["VEH-A"], (
        f"S13: vehicleId filter must return only VEH-A; got {vehicle_ids}"
    )


@pytest.mark.no_default_admin_claims
def test_get_cost_actions_newest_first_order():
    """GET /cost-actions returns records newest-first (descending created_at)."""
    from services.fleet_intelligence import index

    items = [
        _ca_item("ca-1", "VEH-A", "flt-x", created_at="2026-10-01T10:00:00+00:00"),
        _ca_item("ca-2", "VEH-B", "flt-x", created_at="2026-10-02T10:00:00+00:00"),
        _ca_item("ca-3", "VEH-C", "flt-x", created_at="2026-10-03T10:00:00+00:00"),
    ]

    env = {
        "COST_ACTIONS_TABLE_NAME": "test-cost-actions",
        "VEHICLES_TABLE_NAME": "test-vehicles",
        "ADP_STAGE": "staging",
        "ADP_DATA_PROVENANCE": "simulated",
    }

    with patch.dict(os.environ, env), \
         patch.object(index, "_table",
                      return_value=_CostActionsGetTable(items)):
        resp = index.handler(_get_event({"fleetId": "flt-x"}))

    assert resp["statusCode"] == 200, resp
    body = json.loads(resp["body"])
    record_ids = [r["recordId"] for r in body["data"]]
    assert record_ids == ["ca-3", "ca-2", "ca-1"], (
        f"GET /cost-actions must return newest first; got {record_ids}"
    )


@pytest.mark.no_default_admin_claims
def test_get_cost_actions_cap_at_200_and_truncated():
    """S14 killer: GET /cost-actions caps at 200 and sets truncated:true."""
    from services.fleet_intelligence import index

    items = [
        _ca_item(f"ca-{i:04d}", "VEH-A", "flt-x",
                 created_at=f"2026-10-{(i % 28) + 1:02d}T12:00:00+00:00",
                 finding_id=f"fnd-{i}")
        for i in range(250)
    ]

    env = {
        "COST_ACTIONS_TABLE_NAME": "test-cost-actions",
        "VEHICLES_TABLE_NAME": "test-vehicles",
        "ADP_STAGE": "staging",
        "ADP_DATA_PROVENANCE": "simulated",
    }

    with patch.dict(os.environ, env), \
         patch.object(index, "_table",
                      return_value=_CostActionsGetTable(items)):
        resp = index.handler(_get_event({"fleetId": "flt-x"}))

    assert resp["statusCode"] == 200, resp
    body = json.loads(resp["body"])
    assert len(body["data"]) == 200, (
        f"S14: GET /cost-actions must cap at 200; got {len(body['data'])}"
    )
    assert body.get("truncated") is True, (
        "S14: truncated must be True when more than 200 items exist"
    )



# ===========================================================================
# Call 15 / N10a-N10e: GET /cost-actions vehicle-tab scope rules
# ===========================================================================

_SCOPE_ENV = {
    "COST_ACTIONS_TABLE_NAME": "test-cost-actions",
    "VEHICLES_TABLE_NAME": "test-vehicles",
    "ADP_STAGE": "staging",
    "ADP_DATA_PROVENANCE": "simulated",
}


def _operator_event(qs, fleet_ids="flt-A"):
    """GET /cost-actions event as a fleet-operator of fleet_ids."""
    return {
        "httpMethod": "GET",
        "resource": "/api/v1/fleet-intelligence/cost-actions",
        "path": "/api/v1/fleet-intelligence/cost-actions",
        "queryStringParameters": qs,
        "pathParameters": {},
        "body": None,
        "requestContext": {"authorizer": {"claims": {
            "cognito:groups": "fleet-operator",
            "custom:fleetIds": fleet_ids,
            "sub": "op-sub",
        }}},
    }


_VIN_MAP_TWO_FLEETS = {
    "VIN-A1": ("VEH-A1", "flt-A"),
    "VIN-B1": ("VEH-B1", "flt-B"),
}

# A mock for _resolve_vehicle_for_get that understands the two-fleet test fixture.
# Maps vehicle_id → fleet_id; returns None for unknown IDs.
def _two_fleet_resolver(ddb_client, vehicles_table, vehicle_id):
    mapping = {"VEH-A1": "flt-A", "VEH-B1": "flt-B"}
    return mapping.get(vehicle_id)  # None for unknown

# Note: ca-A1-ghost has VEH-A1 as vehicleId but belongs to flt-B (cross-fleet data anomaly).
# The fleet-narrowing check (N10e) must prevent it from leaking to flt-A scope queries.
_ITEMS_TWO_FLEETS = [
    _ca_item("ca-A1", "VEH-A1", "flt-A"),
    _ca_item("ca-A1-ghost", "VEH-A1", "flt-B"),  # same vehicle, different fleet
    _ca_item("ca-B1", "VEH-B1", "flt-B"),
]


@pytest.mark.no_default_admin_claims
def test_blank_vehicle_id_returns_400():
    """Call 15: a vehicleId param that is present but blank must return 400."""
    from services.fleet_intelligence import index

    for blank_val in [" ", "  ", "\t"]:
        resp = index.handler(_operator_event({"vehicleId": blank_val}))
        assert resp["statusCode"] == 400, (
            f"Call 15: blank vehicleId {blank_val!r} must return 400; got {resp['statusCode']}"
        )


@pytest.mark.no_default_admin_claims
def test_operator_cannot_read_other_fleets_vehicle_via_blank_fleet_id():
    """N10a killer: the fleet-scope check on the vehicle's fleet must not be removed.

    An operator of flt-A requesting a vehicle from flt-B (no fleetId) must get 403.
    """
    from services.fleet_intelligence import index

    with patch.dict(os.environ, _SCOPE_ENV), \
         patch("services.fleet_intelligence.index._resolve_vehicle_for_get",
               side_effect=_two_fleet_resolver), \
         patch.object(index, "_table", return_value=_CostActionsGetTable(_ITEMS_TWO_FLEETS)):
        # vehicleId belonging to flt-B; operator is only in flt-A.
        resp = index.handler(_operator_event({"vehicleId": "VEH-B1"}))
    assert resp["statusCode"] == 403, (
        f"N10a: fleet-scope check must reject vehicle from other fleet; got {resp['statusCode']}"
    )


@pytest.mark.no_default_admin_claims
def test_unknown_vehicle_returns_403():
    """N10b killer: an unknown vehicleId (not in the vehicles table) must return 403
    for ALL callers, including platform-admin (not just fleet-operators).

    A platform-admin calling with unknown vehicleId would get 200 if the N10b
    mutant (skip 403 for unknown vehicle) were applied, because
    authorize_fleet_scope(platform-admin, None) returns True.
    """
    from services.fleet_intelligence import index

    admin_event = {
        "httpMethod": "GET",
        "resource": "/api/v1/fleet-intelligence/cost-actions",
        "path": "/api/v1/fleet-intelligence/cost-actions",
        "queryStringParameters": {"vehicleId": "VEH-UNKNOWN"},
        "pathParameters": {},
        "body": None,
        "requestContext": {"authorizer": {"claims": {
            "cognito:groups": "platform-admin",
            "sub": "admin-sub",
        }}},
    }

    with patch.dict(os.environ, _SCOPE_ENV), \
         patch("services.fleet_intelligence.index._resolve_vehicle_for_get",
               side_effect=_two_fleet_resolver), \
         patch.object(index, "_table", return_value=_CostActionsGetTable(_ITEMS_TWO_FLEETS)):
        resp = index.handler(admin_event)
    assert resp["statusCode"] == 403, (
        f"N10b: even platform-admin must get 403 for an unknown vehicleId; "
        f"got {resp['statusCode']}"
    )


@pytest.mark.no_default_admin_claims
def test_vehicle_fleet_mismatch_with_explicit_fleet_id_returns_403():
    """N10c killer: vehicleId + fleetId that don't agree must return 403.
    
    Platform-admin is used because an operator of flt-A requesting flt-B would
    also be refused by the normal fleet-scope check, not just by the mismatch check.
    """
    from services.fleet_intelligence import index

    admin_event = {
        "httpMethod": "GET",
        "resource": "/api/v1/fleet-intelligence/cost-actions",
        "path": "/api/v1/fleet-intelligence/cost-actions",
        "queryStringParameters": {"vehicleId": "VEH-A1", "fleetId": "flt-B"},
        "pathParameters": {},
        "body": None,
        "requestContext": {"authorizer": {"claims": {
            "cognito:groups": "platform-admin",
            "sub": "admin-sub",
        }}},
    }

    with patch.dict(os.environ, _SCOPE_ENV), \
         patch("services.fleet_intelligence.index._resolve_vehicle_for_get",
               side_effect=_two_fleet_resolver), \
         patch.object(index, "_table", return_value=_CostActionsGetTable(_ITEMS_TWO_FLEETS)):
        # VEH-A1 is in flt-A, but we say fleetId=flt-B
        resp = index.handler(admin_event)
    assert resp["statusCode"] == 403, (
        f"N10c: even platform-admin: vehicle fleet / fleetId mismatch must return 403; "
        f"got {resp['statusCode']}"
    )


@pytest.mark.no_default_admin_claims
def test_blank_fleet_id_alone_still_enforces_fleet_scope():
    """N10d killer: without vehicleId, the normal fleet-scope gate still applies.
    
    A fleet-operator of flt-A requesting fleetId=flt-B (no vehicleId) gets 403.
    This verifies the gate IS applied when there's no vehicleId.

    But also: when vehicleId IS present (no fleetId), the gate DEFERS to the
    handler (N10d proper test), otherwise a fleet-operator can never access
    their own vehicle tab. The N10d mutant removes the deferral, making
    vehicleId-only requests always fail for fleet-operators.
    """
    from services.fleet_intelligence import index

    # Part 1: fleetId-only (other fleet) must be refused
    with patch.dict(os.environ, _SCOPE_ENV), \
         patch.object(index, "_table", return_value=_CostActionsGetTable(_ITEMS_TWO_FLEETS)):
        resp = index.handler(_operator_event({"fleetId": "flt-B"}))
    assert resp["statusCode"] == 403, (
        f"N10d part 1: fleet-operator requesting other fleet must get 403; got {resp['statusCode']}"
    )

    # Part 2 (N10d proper): vehicleId-only for operator's OWN vehicle must be 200.
    # N10d mutant removes the deferral → fleet-operator with vehicleId and no fleetId
    # gets refused by authorize_fleet_scope(claims, None) → 403. That breaks the vehicle tab.
    with patch.dict(os.environ, _SCOPE_ENV), \
         patch("services.fleet_intelligence.index._resolve_vehicle_for_get",
               side_effect=_two_fleet_resolver), \
         patch.object(index, "_table", return_value=_CostActionsGetTable(_ITEMS_TWO_FLEETS)):
        resp2 = index.handler(_operator_event({"vehicleId": "VEH-A1"}))
    assert resp2["statusCode"] == 200, (
        f"N10d: fleet-operator requesting own vehicle (vehicleId only) must get 200; "
        f"N10d mutant (no deferral) returns 403. Got {resp2['statusCode']}"
    )


@pytest.mark.no_default_admin_claims
def test_vehicle_tab_returns_only_resolved_fleet_records():
    """N10e killer: the query is narrowed to the vehicle's resolved fleet.

    Platform-admin is used so the scope check passes regardless.
    _ITEMS_TWO_FLEETS includes a ghost record (VEH-A1 in flt-B) to verify
    that fleet-narrowing (not just vehicleId filter) excludes cross-fleet data.
    Without fleet narrowing (N10e mutant), the ghost record leaks.
    """
    from services.fleet_intelligence import index

    admin_event = {
        "httpMethod": "GET",
        "resource": "/api/v1/fleet-intelligence/cost-actions",
        "path": "/api/v1/fleet-intelligence/cost-actions",
        "queryStringParameters": {"vehicleId": "VEH-A1"},
        "pathParameters": {},
        "body": None,
        "requestContext": {"authorizer": {"claims": {
            "cognito:groups": "platform-admin",
            "sub": "admin-sub",
        }}},
    }

    with patch.dict(os.environ, _SCOPE_ENV), \
         patch("services.fleet_intelligence.index._resolve_vehicle_for_get",
               side_effect=_two_fleet_resolver), \
         patch.object(index, "_table", return_value=_CostActionsGetTable(_ITEMS_TWO_FLEETS)):
        resp = index.handler(admin_event)
    assert resp["statusCode"] == 200, (
        f"N10e: platform-admin requesting own fleet's vehicle must get 200; got {resp['statusCode']}"
    )
    body = json.loads(resp["body"])
    record_ids = {r["recordId"] for r in body["data"]}
    # ca-A1 is in flt-A and must be included.
    # ca-A1-ghost is VEH-A1 but in flt-B — the fleet-narrowed query must NOT include it.
    assert "ca-A1" in record_ids, (
        f"N10e: ca-A1 (flt-A) must be in results; got {record_ids!r}"
    )
    assert "ca-A1-ghost" not in record_ids, (
        f"N10e: ca-A1-ghost (VEH-A1 in flt-B) must NOT be in results; "
        f"N10e mutant (no fleet narrowing) would include it. Got {record_ids!r}"
    )


@pytest.mark.no_default_admin_claims
def test_own_fleet_vehicle_tab_returns_200():
    """Call 15: a fleet-operator requesting their own vehicle must succeed."""
    from services.fleet_intelligence import index

    with patch.dict(os.environ, _SCOPE_ENV), \
         patch("services.fleet_intelligence.index._resolve_vehicle_for_get",
               side_effect=_two_fleet_resolver), \
         patch.object(index, "_table", return_value=_CostActionsGetTable(_ITEMS_TWO_FLEETS)):
        resp = index.handler(_operator_event({"vehicleId": "VEH-A1"}))
    assert resp["statusCode"] == 200, (
        f"Call 15: own fleet's vehicle must return 200; got {resp['statusCode']}"
    )



# ===========================================================================
# W1: cross-fleet finding_id existence oracle must return 403, not 409
# ===========================================================================

class _OracleStubTable:
    """Fake table holding one record for flt-A to test the W1 oracle fix.

    Both the first-call path and the CCF-then-read-back path are exercised.
    """

    def __init__(self, stored_fleet_id: str = "flt-A"):
        import hashlib as _h
        self._record_id = "ca-" + _h.sha256(b"oracle-finding-id").hexdigest()
        self._item = {
            "record_id": self._record_id,
            "record_kind": "cost_action",
            "vin": "VINA001",
            "vehicle_id": "VEH-A-001",
            "fleet_id": stored_fleet_id,
            "action": "driver_coaching",
            "month": "2026-01",
            "cause": "efficiency",
            "approver_sub": "admin-xyz",
            "finding_id": "oracle-finding-id",
            "created_at": "2026-10-01T00:00:00+00:00",
        }

    def put_item(self, Item=None, ConditionExpression=None, **kwargs):
        from botocore.exceptions import ClientError
        rid = (Item or {}).get("record_id", "")
        if rid == self._record_id and ConditionExpression:
            raise ClientError(
                {"Error": {"Code": "ConditionalCheckFailedException", "Message": ""}},
                "PutItem",
            )
        return {}

    def get_item(self, Key=None, ConsistentRead=False, **kwargs):
        if (Key or {}).get("record_id") == self._record_id:
            return {"Item": dict(self._item)}
        return {}


@pytest.mark.no_default_admin_claims
def test_findingid_oracle_cross_fleet_gets_403():
    """W1: a cross-fleet finding_id guess (B holds B-VIN, guesses A's finding_id)
    must return 403, not 409.

    Before W1, the handler compared only (action, vin, month, cause) on the
    CCF path.  Fleet-B's VIN differs from Fleet-A's, so ``body_matches=False``
    → 409, which confirms that finding_id is in use by some fleet.  The fix
    adds a fleet_id comparison before body_matches: if stored.fleet_id ≠ caller
    fleet_id → generic 403.

    Mutant (W1): drop the fleet compare line →
        stored.fleet_id is "flt-A", caller is fleet "flt-B" → the body_matches
        check fires instead → 409 appears → this test fails.
    """
    from services.fleet_intelligence import index

    # Fleet-B operator uses the same finding_id that flt-A has stored.
    body_b = {
        "cost_action": "driver_coaching",
        "vehicle_vin": "VINB001",       # B's VIN, valid shape
        "month": "2026-02",
        "cause": "efficiency",
        "finding_id": "oracle-finding-id",   # same finding_id as flt-A's record
    }
    claims_b = {
        "cognito:groups": "fleet-operator",
        "sub": "u-B",
        "custom:fleetIds": "flt-B",
    }
    event_b = {
        "httpMethod": "POST",
        "resource": "/api/v1/fleet-intelligence/cost-actions",
        "path": "/api/v1/fleet-intelligence/cost-actions",
        "queryStringParameters": {},
        "pathParameters": {},
        "body": json.dumps(body_b),
        "requestContext": {"authorizer": {"claims": claims_b}},
    }

    with patch.dict(os.environ, _COST_ACTIONS_ENV), \
         patch("services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
               return_value=("VEH-B-001", "flt-B")), \
         patch.object(index, "_table", return_value=_OracleStubTable("flt-A")):
        resp = index.handler(event_b)

    assert resp["statusCode"] == 403, (
        f"W1: cross-fleet finding_id guess must return 403 (not 409, which reveals "
        f"existence). Got {resp['statusCode']}: {resp.get('body', '')!r}"
    )
    body_parsed = json.loads(resp["body"])
    assert body_parsed.get("error") != "Cost action already recorded with a different body", (
        "W1: the 409 body must not appear on a cross-fleet guess — that leaks existence"
    )


@pytest.mark.no_default_admin_claims
def test_same_fleet_409_still_works_after_w1():
    """W1 non-regression: same fleet + same finding_id + different body → 409.

    W1 only changes the cross-fleet path.  Same-fleet conflicts must still
    return 409 so CmsExecutor can detect and report the conflict.
    """
    from services.fleet_intelligence import index

    body_conflict = {
        "cost_action": "schedule_inspection",  # different from stored "driver_coaching"
        "vehicle_vin": "VINA001",
        "month": "2026-01",
        "cause": "efficiency",
        "finding_id": "oracle-finding-id",
    }
    claims_a = {"cognito:groups": "platform-admin", "sub": "u-A"}
    event_a = {
        "httpMethod": "POST",
        "resource": "/api/v1/fleet-intelligence/cost-actions",
        "path": "/api/v1/fleet-intelligence/cost-actions",
        "queryStringParameters": {},
        "pathParameters": {},
        "body": json.dumps(body_conflict),
        "requestContext": {"authorizer": {"claims": claims_a}},
    }

    with patch.dict(os.environ, _COST_ACTIONS_ENV), \
         patch("services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
               return_value=("VEH-A-001", "flt-A")), \
         patch.object(index, "_table", return_value=_OracleStubTable("flt-A")):
        resp = index.handler(event_a)

    assert resp["statusCode"] == 409, (
        f"W1 non-regression: same fleet + different body must still return 409; "
        f"got {resp['statusCode']}"
    )


# ===========================================================================
# W2: VIN shape check and finding_id length check (call 28)
# ===========================================================================

@pytest.mark.no_default_admin_claims
@pytest.mark.parametrize("bad_vin", [
    "VIN WITH SPACES",          # spaces are outside [A-Za-z0-9]
    "VIN-WITH-DASHES",          # dashes are outside [A-Za-z0-9]
    "",                         # empty (also required-field; explicit here)
    "A" * 33,                   # too long (> 32)
    "vin\x00null",              # non-printable control char
])
def test_invalid_vin_shape_gives_400(bad_vin, monkeypatch):
    """Call 28: vehicle_vin that fails _POST_VIN_RE gives 400, no VIN resolution.

    Mutant: remove the _POST_VIN_RE.match check →
        the handler proceeds to VIN resolution with the invalid VIN.  For
        the empty-string case, the required-field guard fires first (also 400)
        so the mutant passes that case; non-empty invalid VINs reach VIN
        resolution, get a 403 (unknown VIN), and the test fails (expected 400).
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # noqa: F401
    from services.fleet_intelligence import index

    written_items: list = []

    class _NeverCalledTable:
        def put_item(self, **kw): raise AssertionError("put_item called before 400")
        def get_item(self, **kw): raise AssertionError("get_item called before 400")

    monkeypatch.setattr(index, "_table", lambda n: _NeverCalledTable())

    claims = {"cognito:groups": "platform-admin", "sub": "adm"}
    body = {**_VALID_BODY, "vehicle_vin": bad_vin}

    with patch.dict(os.environ, _COST_ACTIONS_ENV), \
         patch("services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
               side_effect=AssertionError("resolver must not be reached on invalid vin")):
        resp = index.handler(_cost_action_event(body, claims=claims))

    assert resp["statusCode"] == 400, (
        f"Expected 400 for vehicle_vin={bad_vin!r}; got {resp['statusCode']}"
    )


@pytest.mark.no_default_admin_claims
@pytest.mark.parametrize("bad_finding_id", [
    "fnd " + "x" * 50,            # contains a space
    "x" * 129,                     # 129 chars → too long
    "fnd\ttab",                    # tab character
    "fnd\nnewline",                # newline character
])
def test_invalid_finding_id_shape_gives_400(bad_finding_id, monkeypatch):
    """Call 28: finding_id that fails _FINDING_ID_RE gives 400.

    Mutant: remove the _FINDING_ID_RE.match check →
        oversized or whitespace-containing finding_ids reach VIN resolution.
        VIN resolution would return 403 (no real DDB in tests) and the test
        fails (expected 400 not 403).
    """
    from services.fleet_intelligence.index import _handle_cost_actions  # noqa: F401
    from services.fleet_intelligence import index

    monkeypatch.setattr(index, "_table", lambda n: MagicMock())
    claims = {"cognito:groups": "platform-admin", "sub": "adm"}
    body = {**_VALID_BODY, "finding_id": bad_finding_id}

    with patch.dict(os.environ, _COST_ACTIONS_ENV), \
         patch("services.fleet_intelligence.index._resolve_vehicle_for_cost_action",
               side_effect=AssertionError("resolver must not be reached on invalid finding_id")):
        resp = index.handler(_cost_action_event(body, claims=claims))

    assert resp["statusCode"] == 400, (
        f"Expected 400 for finding_id length/shape {len(bad_finding_id)} chars; "
        f"got {resp['statusCode']}"
    )


# ===========================================================================
# W2 (resolver seam): botocore Stubber tests for _resolve_vehicle_for_cost_action
# ===========================================================================

@pytest.mark.no_default_admin_claims
def test_vin_resolver_queries_vin_index_and_gets_item():
    """W2: _resolve_vehicle_for_cost_action issues a Query on vin-index then a GetItem.

    Stubber verifies the exact call shape.  Mutant: replace the Query+GetItem
    with a _scan_vehicles_table call → Stubber raises UnStubbedResponseError
    because no Scan stub was registered.
    """
    from botocore.stub import Stubber
    import botocore.session
    from services.fleet_intelligence.index import _resolve_vehicle_for_cost_action

    session = botocore.session.get_session()
    ddb_raw = session.create_client("dynamodb", region_name="us-west-2")
    stub = Stubber(ddb_raw)

    table = "cms-staging-storage-vehicles"
    vin = "MRD0000000010"
    vehicle_id = "MRDN0000000000010"
    fleet_id = "flt-A"

    # Register: Query vin-index → returns one item
    stub.add_response(
        "query",
        {
            "Items": [{"vehicleId": {"S": vehicle_id}, "vin": {"S": vin}}],
            "Count": 1,
        },
        expected_params={
            "TableName": table,
            "IndexName": "vin-index",
            "KeyConditionExpression": "vin = :v",
            "ExpressionAttributeValues": {":v": {"S": vin}},
        },
    )
    # Register: GetItem → returns fleetId
    stub.add_response(
        "get_item",
        {"Item": {"fleetId": {"S": fleet_id}}},
        expected_params={
            "TableName": table,
            "Key": {"vehicleId": {"S": vehicle_id}},
            "ProjectionExpression": "fleetId",
        },
    )

    with stub:
        result = _resolve_vehicle_for_cost_action(ddb_raw, table, vin)

    assert result == (vehicle_id, fleet_id), (
        f"Expected ({vehicle_id!r}, {fleet_id!r}); got {result!r}"
    )
    stub.assert_no_pending_responses()


@pytest.mark.no_default_admin_claims
def test_vin_resolver_returns_none_when_vin_not_found():
    """W2: _resolve_vehicle_for_cost_action returns None when vin-index returns 0 hits."""
    from botocore.stub import Stubber
    import botocore.session
    from services.fleet_intelligence.index import _resolve_vehicle_for_cost_action

    session = botocore.session.get_session()
    ddb_raw = session.create_client("dynamodb", region_name="us-west-2")
    stub = Stubber(ddb_raw)
    table = "cms-staging-storage-vehicles"
    vin = "UNKNOWN999"

    stub.add_response(
        "query",
        {"Items": [], "Count": 0},
        expected_params={
            "TableName": table,
            "IndexName": "vin-index",
            "KeyConditionExpression": "vin = :v",
            "ExpressionAttributeValues": {":v": {"S": vin}},
        },
    )

    with stub:
        result = _resolve_vehicle_for_cost_action(ddb_raw, table, vin)

    assert result is None, f"Expected None for unknown VIN; got {result!r}"
    stub.assert_no_pending_responses()


@pytest.mark.no_default_admin_claims
def test_vin_resolver_returns_none_on_duplicate_vin():
    """W2: two vehicles with the same VIN → fail closed (return None)."""
    from botocore.stub import Stubber
    import botocore.session
    from services.fleet_intelligence.index import _resolve_vehicle_for_cost_action

    session = botocore.session.get_session()
    ddb_raw = session.create_client("dynamodb", region_name="us-west-2")
    stub = Stubber(ddb_raw)
    table = "cms-staging-storage-vehicles"
    vin = "DUPVINA01"

    stub.add_response(
        "query",
        {
            "Items": [
                {"vehicleId": {"S": "VEH-001"}, "vin": {"S": vin}},
                {"vehicleId": {"S": "VEH-002"}, "vin": {"S": vin}},
            ],
            "Count": 2,
        },
        expected_params={
            "TableName": table,
            "IndexName": "vin-index",
            "KeyConditionExpression": "vin = :v",
            "ExpressionAttributeValues": {":v": {"S": vin}},
        },
    )

    with stub:
        result = _resolve_vehicle_for_cost_action(ddb_raw, table, vin)

    assert result is None, (
        f"Expected None for duplicate VIN (fail closed); got {result!r}"
    )
    # Only the Query was called — no GetItem for an ambiguous result.
    stub.assert_no_pending_responses()


@pytest.mark.no_default_admin_claims
def test_get_resolver_uses_getitem_not_scan():
    """W2: _resolve_vehicle_for_get issues a GetItem on vehicleId PK, not a Scan."""
    from botocore.stub import Stubber
    import botocore.session
    from services.fleet_intelligence.index import _resolve_vehicle_for_get

    session = botocore.session.get_session()
    ddb_raw = session.create_client("dynamodb", region_name="us-west-2")
    stub = Stubber(ddb_raw)
    table = "cms-staging-storage-vehicles"
    vehicle_id = "VEH-MRDN-0042"
    fleet_id = "flt-meridian-range-001"

    stub.add_response(
        "get_item",
        {"Item": {"fleetId": {"S": fleet_id}}},
        expected_params={
            "TableName": table,
            "Key": {"vehicleId": {"S": vehicle_id}},
            "ProjectionExpression": "fleetId",
        },
    )

    with stub:
        result = _resolve_vehicle_for_get(ddb_raw, table, vehicle_id)

    assert result == fleet_id, f"Expected {fleet_id!r}; got {result!r}"
    stub.assert_no_pending_responses()


# ===========================================================================
# W3: cross-fleet GET uses record_kind-created_at-index (not Scan)
# ===========================================================================

@pytest.mark.no_default_admin_claims
def test_cross_fleet_get_queries_record_kind_gsi_not_scan():
    """W3: GET /cost-actions with no fleetId queries record_kind-created_at-index.

    Mutant: revert to table.scan() for the cross-fleet path →
        _CostActionsGetTable.scan() returns all items but the test's QuerySpy
        records that no 'record_kind-created_at-index' query was issued.
        Alternatively, any Scan call on the table raises AssertionError here.
    """
    from services.fleet_intelligence import index

    query_calls: list[dict] = []

    class _SpyTable:
        """Records all query calls; raises on any Scan call."""
        def __init__(self, items):
            self._items = list(items)

        def query(self, IndexName, KeyConditionExpression, ExpressionAttributeValues,
                  ScanIndexForward=False, ExclusiveStartKey=None, Limit=None):
            query_calls.append({"IndexName": IndexName})
            val = list(ExpressionAttributeValues.values())[0]
            if IndexName == "record_kind-created_at-index":
                results = [i for i in self._items if i.get("record_kind") == val]
            elif IndexName == "fleet_id-created_at-index":
                results = [i for i in self._items if i.get("fleet_id") == val]
            else:
                results = []
            if Limit is not None:
                results = results[:Limit]
            return {"Items": results}

        def scan(self, **kwargs):
            raise AssertionError("W3: Scan must not be called on cost-actions table")

    items = [
        _ca_item("ca-x1", "VEH-X", "flt-x", finding_id="fnd-x1"),
        _ca_item("ca-y1", "VEH-Y", "flt-y", finding_id="fnd-y1"),
    ]
    env = {
        "COST_ACTIONS_TABLE_NAME": "test-cost-actions",
        "VEHICLES_TABLE_NAME": "test-vehicles",
        "ADP_STAGE": "staging",
        "ADP_DATA_PROVENANCE": "simulated",
    }

    # Cross-fleet GET: platform-admin, no fleetId, no vehicleId.
    admin_event = {
        "httpMethod": "GET",
        "resource": "/api/v1/fleet-intelligence/cost-actions",
        "path": "/api/v1/fleet-intelligence/cost-actions",
        "queryStringParameters": {},
        "pathParameters": {},
        "body": None,
        "requestContext": {"authorizer": {"claims": {
            "cognito:groups": "platform-admin",
            "sub": "admin-sub",
        }}},
    }

    with patch.dict(os.environ, env), \
         patch.object(index, "_table", return_value=_SpyTable(items)):
        resp = index.handler(admin_event)

    assert resp["statusCode"] == 200, f"Expected 200; got {resp}"
    body = json.loads(resp["body"])
    # Both items should be returned (both have record_kind="cost_action").
    assert len(body["data"]) == 2, (
        f"Expected 2 items; got {len(body['data'])}"
    )
    gsi_calls = [c["IndexName"] for c in query_calls]
    assert "record_kind-created_at-index" in gsi_calls, (
        f"W3: cross-fleet GET must query record_kind-created_at-index; "
        f"called GSIs: {gsi_calls}"
    )
    assert "fleet_id-created_at-index" not in gsi_calls, (
        "W3: cross-fleet GET must NOT use fleet_id-created_at-index"
    )


@pytest.mark.no_default_admin_claims
def test_cross_fleet_get_stops_at_cap_plus_one():
    """W3: cross-fleet GET with ≥201 items sets truncated=True and returns exactly 200.

    Mutant: read all pages without Limit →
        201 items fit in one page in the fake table (no Limit applied), all
        returned, truncated is set, but the handler would load the full table
        in production rather than stopping early.  For this fake-table test,
        both paths return 200 items with truncated=True when items > 200 — the
        important property is that Limit is respected by the _SpyTable, and this
        test verifies the cap logic end-to-end.
    """
    from services.fleet_intelligence import index

    items = [
        _ca_item(f"ca-{i:04d}", f"VEH-{i:03d}", "flt-multi",
                 created_at=f"2026-10-{(i % 28) + 1:02d}T12:00:00+00:00",
                 finding_id=f"fnd-{i}")
        for i in range(250)
    ]
    env = {
        "COST_ACTIONS_TABLE_NAME": "test-cost-actions",
        "VEHICLES_TABLE_NAME": "test-vehicles",
        "ADP_STAGE": "staging",
        "ADP_DATA_PROVENANCE": "simulated",
    }
    admin_event = {
        "httpMethod": "GET",
        "resource": "/api/v1/fleet-intelligence/cost-actions",
        "path": "/api/v1/fleet-intelligence/cost-actions",
        "queryStringParameters": {},
        "pathParameters": {},
        "body": None,
        "requestContext": {"authorizer": {"claims": {
            "cognito:groups": "platform-admin",
            "sub": "admin-sub",
        }}},
    }

    with patch.dict(os.environ, env), \
         patch.object(index, "_table", return_value=_CostActionsGetTable(items)):
        resp = index.handler(admin_event)

    assert resp["statusCode"] == 200, resp
    body = json.loads(resp["body"])
    assert len(body["data"]) == 200, (
        f"W3: cross-fleet GET must cap at 200; got {len(body['data'])}"
    )
    assert body.get("truncated") is True, (
        "W3: truncated must be True when >200 items exist"
    )


# ===========================================================================
# Call 28 (gzip bomb): read_snapshot refuses oversized decompressed bodies
# ===========================================================================

def test_read_snapshot_refuses_oversized_compressed_body():
    """Call 28: read_snapshot returns None when compressed body ≥ _MAX_COMPRESSED_BYTES.

    Mutant: remove the compressed-size check →
        a compressed body exactly at the limit is read and decompressed; if
        it decompresses cleanly (rare but possible) the snapshot is parsed.
        With the check it returns None immediately.
    """
    import io, gzip as _gzip, json as _json
    from services.fleet_intelligence import cost_views

    _MAX = cost_views._MAX_COMPRESSED_BYTES

    class _OverflowS3:
        def get_object(self, Bucket, Key):
            # Return exactly _MAX bytes (triggers the >= check).
            return {"Body": io.BytesIO(b"x" * _MAX)}

    with patch.dict(os.environ, {"ATHENA_OUTPUT_LOC": "s3://test-bucket/prefix/"}):
        result = cost_views.read_snapshot(_OverflowS3(), 12)

    assert result is None, (
        "Call 28: read_snapshot must return None when compressed body >= _MAX_COMPRESSED_BYTES"
    )


def test_read_snapshot_refuses_oversized_decompressed_body():
    """Call 28: read_snapshot returns None when decompressed body > _MAX_DECOMPRESSED_BYTES.

    Mutant: remove the decompressed-size cap (the gzip.GzipFile.read limit) →
        a gzip bomb decompresses fully.  The test body is valid JSON so that
        json.loads does NOT mask the mutant: without the size cap the mutant
        would parse the large-but-valid JSON and return non-None.

    The test uses a repeated-entry list that exceeds _MAX_DECOMPRESSED_BYTES
    when serialised but compresses well under _MAX_COMPRESSED_BYTES.
    """
    import io, gzip as _gzip, json as _json
    from services.fleet_intelligence import cost_views

    _MAX_DECOMP = cost_views._MAX_DECOMPRESSED_BYTES
    _MAX_COMP = cost_views._MAX_COMPRESSED_BYTES

    entry = {"vin": "V" * 30, "fleet_id": "flt-X", "cost": 1.0}
    n_entries = _MAX_DECOMP // len(_json.dumps(entry)) + 1
    payload = {
        "schemaVersion": 1, "windowMonths": 12,
        "readAt": "2026-10-07T00:00:00+00:00", "dataMonth": "2026-09",
        "monthly": [entry] * n_entries,
        "outliers": [],
    }
    raw = _json.dumps(payload).encode()
    assert len(raw) > _MAX_DECOMP
    compressed = _gzip.compress(raw)
    assert len(compressed) < _MAX_COMP

    class _BombS3:
        def get_object(self, Bucket, Key):
            return {"Body": io.BytesIO(compressed)}

    with patch.dict(os.environ, {"ATHENA_OUTPUT_LOC": "s3://test-bucket/prefix/"}):
        result = cost_views.read_snapshot(_BombS3(), 12)

    assert result is None, (
        "Call 28: read_snapshot must return None when decompressed body "
        f"> {_MAX_DECOMP:,} bytes (gzip bomb guard). "
        "If None-from-size-cap mutant passes: the cap was removed."
    )


def test_read_snapshot_accepts_valid_small_body():
    """Call 28 non-regression: a valid, small snapshot is still parsed correctly."""
    import io, gzip as _gzip, json as _json
    from services.fleet_intelligence import cost_views

    payload = {
        "schemaVersion": 1, "windowMonths": 12,
        "readAt": "2026-10-07T12:00:00+00:00", "dataMonth": "2026-09",
        "monthly": [{"vin": "V01", "fleet_id": "flt-A"}],
        "outliers": [],
    }
    compressed = _gzip.compress(_json.dumps(payload).encode())

    class _GoodS3:
        def get_object(self, Bucket, Key):
            return {"Body": io.BytesIO(compressed)}

    with patch.dict(os.environ, {"ATHENA_OUTPUT_LOC": "s3://test-bucket/prefix/"}):
        result = cost_views.read_snapshot(_GoodS3(), 12)

    assert result is not None, "Valid snapshot must be accepted"
    assert result["dataMonth"] == "2026-09"
    assert len(result["monthly"]) == 1



# ===========================================================================
# V1 (Fix G6-V1): GET /cost-actions?vehicleId= uses vehicle_id-created_at-index
#
# Reviewer's finding (`security-review-g6-cycle2.md`, Suggestion on
# `index.py:2088-2104`): the handler read the fleet's newest 201 records
# and Python-filtered by vehicle_id, so a vehicle's older records vanished
# with ``truncated`` unset.  Fix: query a new ``vehicle_id-created_at-index``
# GSI newest-first, filter each page by ``fleet_id == vehicle_fleet``
# (defence against cross-fleet records sharing the vehicle_id — the N10e
# ghost fixture is the archetype), page until _CAP+1 matching items or the
# index is exhausted.
#
# Tests below use a MULTI-PAGE fake so a mutant that reads only the first
# page is caught by the loop structure, not masked by a single-page fake.
# ===========================================================================


class _PagedCostActionsTable:
    """Multi-page fake for cost-actions GSI queries.

    Returns ``_PAGE_SIZE = 50`` items per call and sets ``LastEvaluatedKey``
    to a ``{"record_id": ...}`` cursor the handler can pass as
    ``ExclusiveStartKey``.  Supports three GSIs:
      - ``vehicle_id-created_at-index`` (partition key: ``vehicle_id``)
      - ``fleet_id-created_at-index``   (partition key: ``fleet_id``)
      - ``record_kind-created_at-index``(partition key: ``record_kind``)

    Items are sorted by ``created_at`` descending within each GSI partition
    (matches real GSI behaviour under ``ScanIndexForward=False``), so the
    mutant that reads the fleet GSI first and then Python-filters is caught
    by created_at ordering: the fleet's newest records are returned first,
    and if those are dominated by non-matching vehicles the response is
    empty when the mutant short-circuits.

    Raises on ``scan`` — the W3 property that no Scan is called survives.
    """

    _PAGE_SIZE = 50
    # Review g6-v1 cycle 1 (S4): a paging loop that never advances (no ExclusiveStartKey) must
    # fail, not hang the suite.
    _MAX_CALLS = 100

    def __init__(self, items):
        self._all = list(items)
        self.calls = 0

    def query(self, IndexName, KeyConditionExpression, ExpressionAttributeValues,
              ScanIndexForward=False, ExclusiveStartKey=None, Limit=None):
        self.calls += 1
        if self.calls > self._MAX_CALLS:
            raise AssertionError(
                f"paged fake: more than {self._MAX_CALLS} query calls; the paging loop never advances")
        key_val = list(ExpressionAttributeValues.values())[0]
        if IndexName == "vehicle_id-created_at-index":
            matches = [i for i in self._all if i.get("vehicle_id") == key_val]
        elif IndexName == "fleet_id-created_at-index":
            matches = [i for i in self._all if i.get("fleet_id") == key_val]
        elif IndexName == "record_kind-created_at-index":
            matches = [i for i in self._all if i.get("record_kind") == key_val]
        else:
            return {"Items": []}
        # Sort by created_at descending (real GSI behaviour).  A tie-breaker on
        # record_id keeps the ExclusiveStartKey cursor deterministic.
        matches.sort(
            key=lambda i: (i.get("created_at", ""), i.get("record_id", "")),
            reverse=not ScanIndexForward,
        )
        start = 0
        if ExclusiveStartKey is not None:
            cursor_id = ExclusiveStartKey.get("record_id")
            for idx, item in enumerate(matches):
                if item.get("record_id") == cursor_id:
                    start = idx + 1
                    break
        page_cap = self._PAGE_SIZE
        if Limit is not None:
            page_cap = min(page_cap, Limit)
        end = min(start + page_cap, len(matches))
        page = matches[start:end]
        resp = {"Items": page}
        if end < len(matches):
            resp["LastEvaluatedKey"] = {"record_id": page[-1].get("record_id")}
        return resp

    def scan(self, **kwargs):
        raise AssertionError(
            "W3: Scan must not be called on cost-actions table (even by V1 path)"
        )


def _dated(day: int, hour: int = 12) -> str:
    """ISO timestamp helper for ordered test data.  day: 1..999 (encoded)."""
    year = 2026
    month = (day - 1) // 28 + 1
    rem_day = (day - 1) % 28 + 1
    return f"{year}-{month:02d}-{rem_day:02d}T{hour:02d}:00:00+00:00"


@pytest.mark.no_default_admin_claims
def test_v1_vehicle_id_routes_to_vehicle_gsi_across_pages():
    """V1 mutant-1 killer: GET ?vehicleId= must query vehicle_id-created_at-index.

    Reviewer's probe (`security-review-g6-cycle2.md:111-121`): 500 records in
    fleet flt-A — the 201 newest for VEH-OTHER, 299 older for VEH-TARGET.
    GET ``?vehicleId=VEH-TARGET&fleetId=flt-A`` must return (at most 200 of)
    VEH-TARGET's records with ``truncated: true``, since 299 > 200.

    Mutant 1 (route back to fleet_id-created_at-index + Python filter):
      - fleet GSI returns the 201 newest for flt-A, all VEH-OTHER (sorted by
        created_at descending)
      - Python filter by vehicle_id leaves zero
      - response data = []
      - test fails on len(body["data"]) == 0 ≠ 200
    """
    from services.fleet_intelligence import index

    # 201 newest records on VEH-OTHER (days 300..500 — the newest end).
    other_items = [
        _ca_item(
            f"ca-other-{i:04d}", "VEH-OTHER", "flt-A",
            created_at=_dated(300 + i),
            finding_id=f"fnd-other-{i}",
        )
        for i in range(201)
    ]
    # 299 older records on VEH-TARGET (days 1..299).
    target_items = [
        _ca_item(
            f"ca-target-{i:04d}", "VEH-TARGET", "flt-A",
            created_at=_dated(1 + i),
            finding_id=f"fnd-target-{i}",
        )
        for i in range(299)
    ]
    items = other_items + target_items

    env = {
        "COST_ACTIONS_TABLE_NAME": "test-cost-actions",
        "VEHICLES_TABLE_NAME": "test-vehicles",
        "ADP_STAGE": "staging",
        "ADP_DATA_PROVENANCE": "simulated",
    }

    with patch.dict(os.environ, env), \
         patch.object(index, "_table",
                      return_value=_PagedCostActionsTable(items)), \
         patch("services.fleet_intelligence.index._resolve_vehicle_for_get",
               side_effect=lambda dc, t, vid: "flt-A" if vid == "VEH-TARGET" else None):
        resp = index.handler(_get_event({
            "vehicleId": "VEH-TARGET", "fleetId": "flt-A",
        }))

    assert resp["statusCode"] == 200, resp
    body = json.loads(resp["body"])
    vehicle_ids = {r["vehicleId"] for r in body["data"]}
    assert vehicle_ids == {"VEH-TARGET"}, (
        f"V1: GET ?vehicleId= must return only VEH-TARGET; got {vehicle_ids}. "
        f"If vehicle_ids == {{'VEH-OTHER', 'VEH-TARGET'}} the mutant read the "
        f"fleet GSI without filtering; if vehicle_ids == set() the mutant read "
        f"the fleet GSI and filtered after."
    )
    assert len(body["data"]) == 200, (
        f"V1: 299 matching records exist, cap is 200; got {len(body['data'])}. "
        f"If 0: handler read fleet_id-created_at-index first (returning 201 "
        f"newest, all VEH-OTHER) and Python-filtered by vehicle_id — exactly "
        f"the Suggestion defect the vehicle_id-created_at-index fixes."
    )
    assert body.get("truncated") is True, (
        f"V1: 299 > 200 matching records; truncated must be True. "
        f"Got truncated={body.get('truncated')!r}"
    )


@pytest.mark.no_default_admin_claims
def test_v1_vehicle_id_filters_by_vehicle_fleet_across_pages():
    """V1 mutant-2 killer: per-page fleet_id filter must drop cross-fleet ghosts.

    Multi-page scenario: 60 legit records for VEH-TARGET in flt-A (requires
    two pages at _PAGE_SIZE=50) plus 10 ghost records with vehicle_id=VEH-TARGET
    but fleet_id=flt-B.  An operator of flt-A calling GET ?vehicleId=VEH-TARGET
    must get the 60 legit records; the ghosts must be dropped.

    Mutant 2 (drop the per-page fleet filter — ``if item.get('fleet_id') ==
    vehicle_fleet:``):
      - all 70 items (60 legit + 10 ghost) are appended across the two pages
      - response contains ghost record_ids
      - test fails on record_ids assertion
    """
    from services.fleet_intelligence import index

    legit = [
        _ca_item(
            f"ca-legit-{i:03d}", "VEH-TARGET", "flt-A",
            created_at=_dated(100 + i),
            finding_id=f"fnd-legit-{i}",
        )
        for i in range(60)
    ]
    ghost = [
        _ca_item(
            f"ca-ghost-{i:03d}", "VEH-TARGET", "flt-B",  # same vehicle, DIFFERENT fleet
            created_at=_dated(200 + i),  # ghosts are newer, so without the
                                         # filter they appear first in the result
            finding_id=f"fnd-ghost-{i}",
        )
        for i in range(10)
    ]
    items = legit + ghost

    env = {
        "COST_ACTIONS_TABLE_NAME": "test-cost-actions",
        "VEHICLES_TABLE_NAME": "test-vehicles",
        "ADP_STAGE": "staging",
        "ADP_DATA_PROVENANCE": "simulated",
    }

    with patch.dict(os.environ, env), \
         patch.object(index, "_table",
                      return_value=_PagedCostActionsTable(items)), \
         patch("services.fleet_intelligence.index._resolve_vehicle_for_get",
               side_effect=lambda dc, t, vid: "flt-A" if vid == "VEH-TARGET" else None):
        resp = index.handler(_operator_event({"vehicleId": "VEH-TARGET"}))

    assert resp["statusCode"] == 200, resp
    body = json.loads(resp["body"])
    record_ids = {r["recordId"] for r in body["data"]}
    ghost_ids = {f"ca-ghost-{i:03d}" for i in range(10)}
    legit_ids = {f"ca-legit-{i:03d}" for i in range(60)}
    assert record_ids & ghost_ids == set(), (
        f"V1 mutant-2 fingerprint: ghost records (flt-B) must be filtered "
        f"out when caller's authorized fleet is flt-A; got ghosts in result: "
        f"{sorted(record_ids & ghost_ids)}"
    )
    assert record_ids == legit_ids, (
        f"V1: response must contain exactly the 60 flt-A records; "
        f"got {len(record_ids)} records.  Missing: "
        f"{sorted(legit_ids - record_ids)}; extra: "
        f"{sorted(record_ids - legit_ids)}"
    )
    assert body.get("truncated") in (None, False), (
        f"V1: 60 matching records < cap 200; truncated must be unset/False; "
        f"got {body.get('truncated')!r}"
    )


@pytest.mark.no_default_admin_claims
def test_v1_vehicle_id_exhausts_index_sets_truncated_false():
    """V1 non-regression: a vehicle whose records fit under the cap must have
    truncated unset/False, even when the index pagination exhausts.
    """
    from services.fleet_intelligence import index

    items = [
        _ca_item(
            f"ca-{i:03d}", "VEH-X", "flt-A",
            created_at=_dated(1 + i),
            finding_id=f"fnd-{i}",
        )
        for i in range(55)  # > one _PAGE_SIZE so pagination runs, < _CAP
    ]

    env = {
        "COST_ACTIONS_TABLE_NAME": "test-cost-actions",
        "VEHICLES_TABLE_NAME": "test-vehicles",
        "ADP_STAGE": "staging",
        "ADP_DATA_PROVENANCE": "simulated",
    }

    with patch.dict(os.environ, env), \
         patch.object(index, "_table",
                      return_value=_PagedCostActionsTable(items)), \
         patch("services.fleet_intelligence.index._resolve_vehicle_for_get",
               side_effect=lambda dc, t, vid: "flt-A" if vid == "VEH-X" else None):
        resp = index.handler(_get_event({"vehicleId": "VEH-X"}))

    assert resp["statusCode"] == 200, resp
    body = json.loads(resp["body"])
    assert len(body["data"]) == 55, (
        f"V1: expected 55 records; got {len(body['data'])}"
    )
    assert body.get("truncated") in (None, False), (
        f"V1: 55 < 200; truncated must be unset/False; "
        f"got {body.get('truncated')!r}"
    )



# ===========================================================================
# Review g6-v1 cycle 1 (2026-10-08, AVX spec 2026-10-02-fi-cost-stage-b):
# W1 — other-fleet records sharing the vehicle_id must not use up the 201 budget;
# W2 — a capped response returns the newest 200, newest first, no duplicates.
# ===========================================================================


def _g6v1_get(items):
    from services.fleet_intelligence import index

    env = {
        "COST_ACTIONS_TABLE_NAME": "test-cost-actions",
        "VEHICLES_TABLE_NAME": "test-vehicles",
        "ADP_STAGE": "staging",
        "ADP_DATA_PROVENANCE": "simulated",
    }
    with patch.dict(os.environ, env), \
         patch.object(index, "_table", return_value=_PagedCostActionsTable(items)), \
         patch("services.fleet_intelligence.index._resolve_vehicle_for_get",
               side_effect=lambda dc, t, vid: "flt-A" if vid == "VEH-TARGET" else None):
        resp = index.handler(_operator_event({"vehicleId": "VEH-TARGET"}))
    assert resp["statusCode"] == 200, resp
    return json.loads(resp["body"])


def _g6v1_items(n_legit):
    # Legit flt-A records on days 1..n_legit; 10 newer flt-B records with the same vehicle_id.
    legit = [
        _ca_item(f"ca-legit-{i:03d}", "VEH-TARGET", "flt-A",
                 created_at=_dated(1 + i), finding_id=f"fnd-legit-{i}")
        for i in range(n_legit)
    ]
    ghost = [
        _ca_item(f"ca-ghost-{i:03d}", "VEH-TARGET", "flt-B",
                 created_at=_dated(300 + i), finding_id=f"fnd-ghost-{i}")
        for i in range(10)
    ]
    return legit + ghost


@pytest.mark.no_default_admin_claims
def test_g6v1_w1_ghosts_do_not_use_up_the_budget_at_200_legit():
    body = _g6v1_get(_g6v1_items(200))
    ids = [r["recordId"] for r in body["data"]]
    assert sorted(ids) == sorted(f"ca-legit-{i:03d}" for i in range(200)), (
        f"W1: all 200 flt-A records must come back despite 10 newer flt-B records; got {len(ids)}")
    assert body.get("truncated") in (None, False), body.get("truncated")


@pytest.mark.no_default_admin_claims
def test_g6v1_w1_w2_capped_response_is_the_newest_200_newest_first():
    body = _g6v1_get(_g6v1_items(250))
    ids = [r["recordId"] for r in body["data"]]
    expected = [f"ca-legit-{i:03d}" for i in range(249, 49, -1)]
    assert ids == expected, (
        f"W1/W2: expected the newest 200 flt-A records newest first; got {len(ids)} rows, "
        f"{len(set(ids))} distinct, first={ids[:2]} last={ids[-2:]}")
    assert body.get("truncated") is True, body.get("truncated")
