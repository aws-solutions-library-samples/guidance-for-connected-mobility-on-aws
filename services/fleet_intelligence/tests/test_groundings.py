"""
Red-phase tests for the groundings routes — task 1.7.

Spec: .kiro/specs/2026-10-05-fi-recall-warranty-stage-c/spec.md § D15, D19
Binding calls 4 and 9 (decisions.md "Group 1 review cycle 1"):
  Call 4: pk vehicleId, sk actionId, groundedAt an attribute; conditional put
          (attribute_not_exists(actionId)) → replay = 200 with no second row;
          vehicle's fleet from the CMS vehicles registry; body fleetId ignored.
  Call 9: grounding route path /api/v1/fleet-intelligence/groundings.

These tests MUST FAIL until Group 6 (task 6.1) implements:
  - services/fleet_intelligence/groundings.py
  - POST /api/v1/fleet-intelligence/groundings  (wired into index.py)
  - POST /api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service

§ D15 / D19 contract pinned here:
  - POST /groundings: operator standing on the vehicle's fleet from the REGISTRY
    (body fleetId ignored, per call 4); approver stored as the token's `sub`
    (email claim ignored); idempotent on actionId (pk vehicleId, sk actionId).
  - POST /groundings/{vehicleId}/return-to-service: 409 while a do-not-drive OR
    CONFIRMED safety recall is open; do-not-drive independently from CONFIRMED;
    409 when recall status is unavailable (fail-closed per U3).

Cache fixture shape follows ADP interface.md § 3:
  do_not_drive and recall_class live on the campaign row, not on vehicle_status.

Mutation guard (recorded per testing.md):
  - "no actionId lookup" mutant: table key (vehicleId, groundedAt) → duplicate
    rows on replay. Caught by test_second_request_does_not_create_duplicate_record.
  - "do_not_drive CONFIRMED only" mutant: blocks only CONFIRMED matches. Caught by
    test_return_to_service_refused_with_do_not_drive_population_recall.
  - "fleet from body" mutant: operator can claim any fleet in body. Caught by
    test_fleet_check_removal_allows_cross_fleet_write.
  - "clock unpatched" mutant: cache stale at 2026-10-07. Caught by
    test_return_to_service_allowed_when_no_open_recalls when clock is pinned.

All fixtures are explicit literals. DynamoDB clients are stubbed.
"""
from __future__ import annotations

import datetime
import json
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

# All return-to-service tests pin the clock to this time so the 26-hour
# staleness rule applied to computed_at=_COMPUTED_AT gives a fresh (2 h old)
# cache. Without the pin the "allowed" test would fail from 2026-10-06T12:00Z
# onward on correct code (Critical 2 fix).
_NOW = datetime.datetime(2026, 10, 5, 12, 0, 0, tzinfo=datetime.timezone.utc)
_COMPUTED_AT = "2026-10-05T10:00:00+00:00"  # 2 h before _NOW — always fresh

_FLEET_ID = "flt-meridian-range-001"
_OTHER_FLEET_ID = "flt-meridian-other-002"
_VEHICLE_ID = "MRDN0000000000001"
_VIN = "MRDNAZ2024000001"
_CAMPAIGN_ID = "MRD-2026-002"
_FINDING_ID = "FINDING-0001"
_ACTION_ID = "ACTION-0001"
_APPROVER_SUB = "cognito-sub-abc123"
_APPROVER_EMAIL = "operator@meridianmotors.example"

_OPERATOR_CLAIMS = {
    "sub": _APPROVER_SUB,
    "email": _APPROVER_EMAIL,
    "cognito:groups": f"fleet-operator,custom:fleetIds={_FLEET_ID}",
    "custom:fleetIds": _FLEET_ID,
}

_OPERATOR_OTHER_FLEET_CLAIMS = {
    "sub": "cognito-sub-other-999",
    "email": "other@meridianmotors.example",
    "cognito:groups": f"fleet-operator,custom:fleetIds={_OTHER_FLEET_ID}",
    "custom:fleetIds": _OTHER_FLEET_ID,
}


# ---------------------------------------------------------------------------
# Lazy-import helpers
# ---------------------------------------------------------------------------

def _import_handler():
    try:
        from services.fleet_intelligence import index as _mod
        return _mod
    except ModuleNotFoundError as exc:
        pytest.fail(f"services/fleet_intelligence/index.py failed to import: {exc}")


# ---------------------------------------------------------------------------
# Table fake helpers (Critical 4 fix: vehicles table gets its own fake)
# ---------------------------------------------------------------------------

def _fake_groundings_table(existing_item: dict | None = None) -> MagicMock:
    """Stateful fake DynamoDB Table for the groundings table.

    Table key: pk=vehicleId, sk=actionId (call 4).

    Stores items in a dict keyed by (vehicleId, actionId).  Exposes _store for
    test assertions.

    put_item behaviour (W-N1 fix / call 17):
      - With ANY non-None ConditionExpression: treated as put-if-absent — raises
        ConditionalCheckFailedException when the key already exists, regardless of
        how the condition is expressed (string "attribute_not_exists(actionId)",
        Attr("actionId").not_exists(), or any other form). The grounding route has
        exactly one conditional write and its condition is always put-if-absent, so
        treating any ConditionExpression as conditional covers both the string idiom
        and the Attr builder idiom that the CMS repo uses in other modules
        (deployment/scripts/backfill_availability_sold_to.py:156).
      - Without a condition (None): overwrites — so an unconditional-put mutant can
        be caught by checking the stored groundedAt.

    ConditionalCheckFailedException is a proper ClientError subclass set on
    table.meta.client.exceptions, so `except table.meta.client.exceptions.
    ConditionalCheckFailedException` (the idiom used in
    services/commands/command_response_handler.py:952) works alongside the
    standard `except ClientError` form.

    Mutation guards:
      - "replay ignores actionId" (W-N1): a lookup that ignores actionId returns
        any grounding on the vehicle; caught by
        test_different_action_id_creates_new_grounding_row.
      - "no_close" (W-N2): a route that returns 200 but skips update_item is
        caught by the update_item assertion in the "allowed" RTS tests.

    Call 17: idempotency tests use this fake and assert the stored item is
    unchanged after a replay (groundedAt preserved), accepting both get-first
    and conditional-put-first designs.
    """
    from botocore.exceptions import ClientError as _ClientError

    class _ConditionalCheckFailedException(_ClientError):
        """ClientError subclass so both `except ClientError` and
        `except table.meta.client.exceptions.ConditionalCheckFailedException` work."""

    store: dict[tuple, dict] = {}
    if existing_item:
        vid = str(existing_item.get("vehicleId", ""))
        aid = str(existing_item.get("actionId", ""))
        store[(vid, aid)] = dict(existing_item)

    table = MagicMock()
    table._store = store  # expose for test assertions
    # W-N1 fix: set the exception class on the mock's meta.client.exceptions so that
    # `except table.meta.client.exceptions.ConditionalCheckFailedException` works.
    table.meta.client.exceptions.ConditionalCheckFailedException = (
        _ConditionalCheckFailedException
    )

    def _get_item(*, Key, **kwargs):
        vid = str(Key.get("vehicleId", ""))
        aid = str(Key.get("actionId", ""))
        item = store.get((vid, aid))
        return {"Item": dict(item)} if item else {}

    def _put_item(*, Item, ConditionExpression=None, **kwargs):
        vid = str(Item.get("vehicleId", ""))
        aid = str(Item.get("actionId", ""))
        key = (vid, aid)
        # W-N1 fix: treat ANY non-None ConditionExpression as put-if-absent.
        # This accepts both the string idiom ("attribute_not_exists(actionId)")
        # and the Attr builder idiom (Attr("actionId").not_exists()), because
        # the route has only one conditional write and it is always put-if-absent.
        if ConditionExpression is not None:
            if key in store:
                raise _ConditionalCheckFailedException(
                    {
                        "Error": {
                            "Code": "ConditionalCheckFailedException",
                            "Message": "The conditional request failed",
                        }
                    },
                    "PutItem",
                )
        store[key] = dict(Item)
        return {}

    def _query(*, KeyConditionExpression=None, ExpressionAttributeValues=None, **kwargs):
        # Return all stored items (tests use a single vehicleId, so this is safe).
        return {"Items": [dict(v) for v in store.values()]}

    def _update_item(*, Key, UpdateExpression=None, ConditionExpression=None,
                     ExpressionAttributeValues=None, **kwargs):
        # Track-only; update the store so later get_item sees the change.
        # G6 CCF fix: honour attribute_not_exists(returnedAt) condition.
        vid = str(Key.get("vehicleId", ""))
        aid = str(Key.get("actionId", ""))
        key_t = (vid, aid)
        if ConditionExpression is not None and key_t in store:
            item = store[key_t]
            if item.get("returnedAt"):
                raise _ConditionalCheckFailedException(
                    {"Error": {"Code": "ConditionalCheckFailedException",
                               "Message": "attribute_not_exists(returnedAt) failed"}},
                    "UpdateItem",
                )
        if key_t in store and ExpressionAttributeValues:
            item = store[key_t]
            # Minimal SET parser: maps placeholder → attr_name for known attributes.
            for placeholder, val in ExpressionAttributeValues.items():
                # ":at" or ":returnedAt" → "returnedAt"
                if placeholder in (":at", ":returnedAt"):
                    item["returnedAt"] = val
                # ":sub" or ":returnedBySub" → "returnedBySub"
                elif placeholder in (":sub", ":returnedBySub"):
                    item["returnedBySub"] = val
        return {}

    table.get_item.side_effect = _get_item
    table.put_item.side_effect = _put_item
    table.query.side_effect = _query
    table.update_item.side_effect = _update_item
    return table


def _get_item_by_key(row: dict):
    """GetItem side_effect that answers only for ``row``'s own key, as DynamoDB does.

    G3-5 review cycle 3: a fake that returns the row for ANY key let a resolver that
    GetItems by the requested VIN (instead of the vin-index hit's vehicleId) pass every
    test, while against DynamoDB that GetItem finds nothing and every VIN-only call 403s.
    """
    def _get_item(*, Key, **_kwargs):
        return {"Item": dict(row)} if Key == {"vehicleId": row["vehicleId"]} else {}
    return _get_item


def _fake_vehicles_table(fleet_id: str = _FLEET_ID) -> MagicMock:
    """Fake DynamoDB Table for the vehicles table.

    Returns a vehicle record carrying the given fleet_id for every get_item call
    (Critical 4 fix: vehicle's fleet comes from registry, not from body).
    """
    table = MagicMock()
    table.get_item.return_value = {
        "Item": {"vehicleId": _VEHICLE_ID, "vin": _VIN, "fleetId": fleet_id}
    }
    return table


def _make_table_side_effect(
    groundings_table: MagicMock,
    vehicles_table: MagicMock | None = None,
) -> object:
    """Returns a side_effect callable for patch.object(handler, '_table').

    Routes by table name:
      - name contains 'grounding', OR name is empty (module loaded without GROUNDINGS_TABLE_NAME
        env var set, so _GROUNDINGS_TABLE = '') → groundings_table
      - anything else → vehicles_table (or groundings_table if not supplied)

    The empty-string case is important: the module-level _GROUNDINGS_TABLE is resolved at
    import time. If the test only monkeypatches the env var after import, the module-level
    constant stays empty. Routing '' to groundings_table handles this.
    """
    _veh = vehicles_table or groundings_table

    def _router(name: str) -> MagicMock:
        n = str(name).lower()
        if not n or "grounding" in n:
            return groundings_table
        return _veh

    return _router


# ---------------------------------------------------------------------------
# Event builder
# ---------------------------------------------------------------------------

def _event(
    method: str,
    path: str,
    claims: dict | None = None,
    body: dict | None = None,
    path_params: dict | None = None,
) -> dict:
    return {
        "httpMethod": method,
        "resource": path,
        "path": path,
        "pathParameters": path_params or {},
        "queryStringParameters": {},
        "body": json.dumps(body) if body else None,
        "requestContext": {
            "authorizer": {
                "claims": claims or _OPERATOR_CLAIMS,
            }
        },
    }


# ---------------------------------------------------------------------------
# Cache fixture (Critical 2 + 3 fix: ADP contract shape; clock-relative)
# ---------------------------------------------------------------------------

def _fake_recall_cache(
    has_open_do_not_drive: bool = False,
    has_confirmed_safety: bool = False,
    recall_available: bool = True,
) -> dict | None:
    """Return a recall cache in the ADP contract shape.

    ADP interface.md § 3: do_not_drive and recall_class are campaign fields,
    NOT vehicle_status fields. The fixture follows that contract so that an
    implementation joining to the campaign (the correct approach) passes.

    Critical 3 fix: the do-not-drive case uses match_basis="POPULATION" so the
    test is independent of the CONFIRMED check. A mutant that blocks only for
    CONFIRMED fails test_return_to_service_refused_with_do_not_drive_population_recall.

    Critical 2 fix: computed_at is a fixed literal ("2026-10-05T10:00:00+00:00"),
    always 2 hours before _NOW, so the tests do not become calendar-dependent.
    The _clock_ctx fixture patches _utcnow to _NOW so the staleness check
    (2 h < 26 h) always passes.
    """
    if not recall_available:
        return None

    vehicle_rows = []
    campaigns = []

    if has_open_do_not_drive:
        # POPULATION match — do_not_drive is the blocking criterion, not match_basis.
        # Mutation guard: "do_not_drive blocks only when CONFIRMED" → this test fails.
        vehicle_rows.append({
            "campaign_id": _CAMPAIGN_ID,
            "vin": _VIN,
            "match_basis": "POPULATION",
            "remedied": False,
        })
        campaigns.append({
            "campaign_id": _CAMPAIGN_ID,
            "recall_class": "safety",
            "do_not_drive": True,
            "park_outside": False,
            "safety_text": "Do not drive until the recall is remedied.",
        })

    elif has_confirmed_safety:
        # CONFIRMED match with a safety recall — blocked by recall_class=safety
        # AND match_basis=CONFIRMED.
        vehicle_rows.append({
            "campaign_id": _CAMPAIGN_ID,
            "vin": _VIN,
            "match_basis": "CONFIRMED",
            "remedied": False,
        })
        campaigns.append({
            "campaign_id": _CAMPAIGN_ID,
            "recall_class": "safety",
            "do_not_drive": False,
            "park_outside": False,
            "safety_text": "Safety recall: battery may overheat.",
        })

    return {
        "computed_at": _COMPUTED_AT,
        "cohort": [{"vin": _VIN}],
        "vehicle_status": vehicle_rows,
        "fleet_summary": [],
        "campaigns": campaigns,
    }


# ---------------------------------------------------------------------------
# Clock patcher helpers for return-to-service tests
# ---------------------------------------------------------------------------

_CLOCK_PATCHES = (
    # Patch wherever the implementation defines _utcnow (may be index or recall_source).
    ("services.fleet_intelligence.recall_source._utcnow", _NOW),
    ("services.fleet_intelligence.index._utcnow", _NOW),
)


def _clock_ctx(monkeypatch) -> None:
    """Patch _utcnow in both index and recall_source to return _NOW.

    This prevents the return-to-service tests from becoming calendar-dependent
    (Critical 2). Uses monkeypatch so the attribute is created if missing.
    """
    import services.fleet_intelligence.recall_source as rs
    monkeypatch.setattr(rs, "_utcnow", lambda: _NOW, raising=False)
    import services.fleet_intelligence.index as idx
    monkeypatch.setattr(idx, "_utcnow", lambda: _NOW, raising=False)


# ---------------------------------------------------------------------------
# 1 — POST /groundings: fleet scope from REGISTRY (not body)
# ---------------------------------------------------------------------------

class TestGroundingsFleetScope:
    """spec D19: fleet standing is determined from the vehicles registry.

    The body's fleetId is ignored (call 4). A body fleetId that disagrees
    with the registry must be denied.
    """


    def test_grounding_allowed_for_operator_in_fleet(self, monkeypatch):
        """Operator's fleet matches the vehicle's registry fleet → 200/201."""
        handler = _import_handler()
        groundings_fake = _fake_groundings_table()
        # Registry says vehicle is in _FLEET_ID; operator also has _FLEET_ID.
        vehicles_fake = _fake_vehicles_table(fleet_id=_FLEET_ID)

        event = _event(
            "POST",
            "/api/v1/fleet-intelligence/groundings",
            claims=_OPERATOR_CLAIMS,
            body={
                "vehicleId": _VEHICLE_ID,
                "vin": _VIN,
                "campaignId": _CAMPAIGN_ID,
                "findingId": _FINDING_ID,
                "actionId": _ACTION_ID,
            },
        )
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")

        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)):
            resp = handler.handler(event, None)

        assert resp["statusCode"] in (200, 201), (
            f"Expected 200/201 for operator in fleet; got {resp['statusCode']} {resp['body']}"
        )

    def test_grounding_denied_for_operator_outside_fleet(self, monkeypatch):
        """Operator's fleet (OTHER_FLEET) ≠ vehicle's registry fleet (_FLEET_ID) → 403.

        This test documents existing behaviour: the authz gate denies a fleet-scoped
        operator when the vehicle is not in their fleet. It passes without implementation.
        """
        handler = _import_handler()
        groundings_fake = _fake_groundings_table()
        vehicles_fake = _fake_vehicles_table(fleet_id=_FLEET_ID)

        event = _event(
            "POST",
            "/api/v1/fleet-intelligence/groundings",
            claims=_OPERATOR_OTHER_FLEET_CLAIMS,
            body={
                "vehicleId": _VEHICLE_ID,
                "vin": _VIN,
                "campaignId": _CAMPAIGN_ID,
                "findingId": _FINDING_ID,
                "actionId": _ACTION_ID,
            },
        )
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")

        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)):
            resp = handler.handler(event, None)

        assert resp["statusCode"] == 403, (
            f"Operator outside the fleet must get 403; got {resp['statusCode']}"
        )

    def test_fleet_check_removal_allows_cross_fleet_write(self, monkeypatch):
        """Removal mutation guard: operator's JWT says _FLEET_ID, body says _FLEET_ID,
        but the registry says the vehicle is in _OTHER_FLEET_ID.

        With the registry check (correct): 403 — operator is not in the vehicle's fleet.
        Without the registry check (body trusted): operator claims fleet_A == body fleet_A
        → 200 (unauthorized write).

        This test will flip to a failure if the registry check is removed from the
        implementation. Recorded mutation: "fleet from body" → test fails (gets 200, expects 403).
        """
        handler = _import_handler()
        groundings_fake = _fake_groundings_table()
        # Registry says vehicle is in _OTHER_FLEET_ID, but body would say _FLEET_ID.
        vehicles_fake = _fake_vehicles_table(fleet_id=_OTHER_FLEET_ID)

        event = _event(
            "POST",
            "/api/v1/fleet-intelligence/groundings",
            claims=_OPERATOR_CLAIMS,          # operator has _FLEET_ID
            body={
                "vehicleId": _VEHICLE_ID,
                "vin": _VIN,
                # Body deliberately carries fleetId = _FLEET_ID (same as operator) so that
                # a "fleet from body" mutant returns 200 (body fleet matches operator fleet)
                # while the correct implementation uses the registry and returns 403.
                "fleetId": _FLEET_ID,
                "campaignId": _CAMPAIGN_ID,
                "findingId": _FINDING_ID,
                "actionId": _ACTION_ID,
            },
        )
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")

        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)):
            resp = handler.handler(event, None)

        # 403: operator's fleet (_FLEET_ID) ≠ vehicle's registry fleet (_OTHER_FLEET_ID).
        assert resp["statusCode"] == 403, (
            f"Fleet check must use the vehicles registry; "
            f"body fleetId is ignored per call 4. "
            f"Got {resp['statusCode']} — if 200, the body is trusted (wrong)."
        )


# ---------------------------------------------------------------------------
# 2 — Approver stored as `sub`, not `email`
# ---------------------------------------------------------------------------

class TestApproverStoredAsSub:
    """The grounding record stores approverSub = token's `sub`; `email` is ignored."""


    def test_approver_sub_stored_not_email(self, monkeypatch):
        """Token carries both sub and email; grounding records sub only."""
        handler = _import_handler()
        groundings_fake = _fake_groundings_table()
        vehicles_fake = _fake_vehicles_table()

        event = _event(
            "POST",
            "/api/v1/fleet-intelligence/groundings",
            claims={
                **_OPERATOR_CLAIMS,
                "sub": _APPROVER_SUB,
                "email": _APPROVER_EMAIL,
            },
            body={
                "vehicleId": _VEHICLE_ID,
                "vin": _VIN,
                "campaignId": _CAMPAIGN_ID,
                "findingId": _FINDING_ID,
                "actionId": _ACTION_ID,
            },
        )
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")

        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)):
            resp = handler.handler(event, None)

        assert resp["statusCode"] in (200, 201)
        put_calls = groundings_fake.put_item.call_args_list
        assert put_calls, "put_item must have been called to write the grounding record."
        item = (put_calls[0].kwargs.get("Item")
                or (put_calls[0].args[0] if put_calls[0].args else {}))
        assert item.get("approverSub") == _APPROVER_SUB, (
            f"approverSub must equal the token sub {_APPROVER_SUB!r}, "
            f"not {item.get('approverSub')!r}."
        )
        # Email must not appear anywhere in the written record.
        assert _APPROVER_EMAIL not in json.dumps(item), (
            "Email address must not appear anywhere in the grounding record."
        )

    def test_email_only_claims_do_not_become_approver(self, monkeypatch):
        """Token with only email (no sub) is rejected or records sub=None/empty.

        This behaviour already holds (the existing authz gate denies the request).
        Left unmarked.
        """
        handler = _import_handler()
        groundings_fake = _fake_groundings_table()
        vehicles_fake = _fake_vehicles_table()

        no_sub_claims = {
            "email": _APPROVER_EMAIL,
            "cognito:groups": f"fleet-operator,custom:fleetIds={_FLEET_ID}",
            "custom:fleetIds": _FLEET_ID,
        }
        event = _event(
            "POST",
            "/api/v1/fleet-intelligence/groundings",
            claims=no_sub_claims,
            body={
                "vehicleId": _VEHICLE_ID,
                "vin": _VIN,
                "campaignId": _CAMPAIGN_ID,
                "findingId": _FINDING_ID,
                "actionId": _ACTION_ID,
            },
        )
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")

        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)):
            resp = handler.handler(event, None)

        if resp["statusCode"] in (200, 201):
            put_calls = groundings_fake.put_item.call_args_list
            if put_calls:
                item = put_calls[0].kwargs.get("Item") or {}
                assert item.get("approverSub") != _APPROVER_EMAIL, (
                    "Email must never be stored as approverSub."
                )
        else:
            assert resp["statusCode"] >= 400


# ---------------------------------------------------------------------------
# 3 — Idempotent on actionId (Critical 1 fix)
# ---------------------------------------------------------------------------

class TestGroundingsIdempotency:
    """Table key is (vehicleId, actionId). Replay returns the existing record
    without calling put_item.

    Call 4: a conditional put (attribute_not_exists(actionId)) makes a replay
    a 200 with no second row. Test asserts put_item is NOT called on replay.

    Mutation guard: "no_actionId_lookup" (key is vehicleId+groundedAt, always
    put_item) → test fails because put_item.call_count > 0.
    """


    def test_second_request_with_same_action_id_returns_success(self, monkeypatch):
        """Replaying the same actionId must not fail (idempotent)."""
        handler = _import_handler()
        existing_grounding = {
            "vehicleId": _VEHICLE_ID,
            "actionId": _ACTION_ID,      # sk — per call 4, key is (vehicleId, actionId)
            "groundedAt": "2026-10-05T11:00:00+00:00",
            "campaignId": _CAMPAIGN_ID,
            "findingId": _FINDING_ID,
            "approverSub": _APPROVER_SUB,
            "fleetId": _FLEET_ID,
        }
        groundings_fake = _fake_groundings_table(existing_item=existing_grounding)
        vehicles_fake = _fake_vehicles_table()

        event = _event(
            "POST",
            "/api/v1/fleet-intelligence/groundings",
            claims=_OPERATOR_CLAIMS,
            body={
                "vehicleId": _VEHICLE_ID,
                "vin": _VIN,
                "campaignId": _CAMPAIGN_ID,
                "findingId": _FINDING_ID,
                "actionId": _ACTION_ID,
            },
        )
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")

        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)):
            resp = handler.handler(event, None)

        assert resp["statusCode"] in (200, 201), (
            f"Idempotent replay of actionId must succeed; got {resp['statusCode']} {resp['body']}"
        )


    def test_second_request_does_not_create_duplicate_record(self, monkeypatch):
        """Replay must NOT overwrite the existing record — the original item is returned.

        Call 17: idempotency tests use a stateful fake that honours the condition.
        A replay that rewrites the item changes groundedAt (the implementation
        sets it from _utcnow(), which differs from the original).  The assertion
        checks that the stored groundedAt equals the original's, accepting both
        get-first (no put_item) and conditional-put-first (put_item raises, existing
        returned) designs.

        Mutation guard: "no_actionId_lookup" (always unconditional put_item) →
        stored groundedAt changes → assertion fails.
        """
        handler = _import_handler()
        _original_grounded_at = "2026-10-05T11:00:00+00:00"
        existing_grounding = {
            "vehicleId": _VEHICLE_ID,
            "actionId": _ACTION_ID,
            "groundedAt": _original_grounded_at,
            "campaignId": _CAMPAIGN_ID,
            "findingId": _FINDING_ID,
            "approverSub": _APPROVER_SUB,
            "fleetId": _FLEET_ID,
        }
        groundings_fake = _fake_groundings_table(existing_item=existing_grounding)
        vehicles_fake = _fake_vehicles_table()

        event = _event(
            "POST",
            "/api/v1/fleet-intelligence/groundings",
            claims=_OPERATOR_CLAIMS,
            body={
                "vehicleId": _VEHICLE_ID,
                "vin": _VIN,
                "campaignId": _CAMPAIGN_ID,
                "findingId": _FINDING_ID,
                "actionId": _ACTION_ID,
            },
        )
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")

        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)):
            resp = handler.handler(event, None)

        assert resp["statusCode"] in (200, 201), (
            f"Idempotent replay must return 200/201; got {resp['statusCode']}"
        )

        # The stored item must still carry the ORIGINAL groundedAt — not a new timestamp.
        stored = groundings_fake._store.get((_VEHICLE_ID, _ACTION_ID))
        assert stored is not None, (
            "Grounding item must still be in the table after replay."
        )
        assert stored.get("groundedAt") == _original_grounded_at, (
            f"Replay must NOT overwrite the record. "
            f"Original groundedAt={_original_grounded_at!r}, "
            f"stored groundedAt={stored.get('groundedAt')!r}. "
            "Mutation detected: 'no_actionId_lookup' (unconditional put_item) — "
            "the new item carries _utcnow() as groundedAt, not the original."
        )
        # S-4 fix: the response body must reflect the stored record, not a fresh one.
        # Mutation guard 'idem_replay_fresh_body': returns a new item with a fresh
        # groundedAt in the body while leaving the store unchanged — stored check passes
        # but body check fails.
        resp_body = json.loads(resp["body"]) if isinstance(resp.get("body"), str) else (resp.get("body") or {})
        if "groundedAt" in resp_body:
            assert resp_body["groundedAt"] == _original_grounded_at, (
                f"Replay response body must carry the original groundedAt={_original_grounded_at!r}; "
                f"got {resp_body.get('groundedAt')!r}. "
                "Mutation 'idem_replay_fresh_body': response carries a fresh timestamp "
                "(_utcnow()) instead of the stored record → this assertion fails."
            )


    def test_different_action_id_creates_new_grounding_row(self, monkeypatch):
        """A second actionId on an already-grounded vehicle writes a NEW row.

        W-N1 fix / call 4: the table key is (vehicleId, actionId), so two different
        actions on the same vehicle produce two independent rows.

        Mutation guard: "replay ignores actionId" (idem_vehicle_only — any grounding
        on the vehicle is treated as a replay) → second actionId returns the existing
        row without writing → stored item count stays 1 → test fails.
        """
        handler = _import_handler()
        _FIRST_ACTION_ID = _ACTION_ID
        _SECOND_ACTION_ID = "ACTION-0002"
        existing_grounding = {
            "vehicleId": _VEHICLE_ID,
            "actionId": _FIRST_ACTION_ID,
            "groundedAt": "2026-10-05T11:00:00+00:00",
            "campaignId": _CAMPAIGN_ID,
            "findingId": _FINDING_ID,
            "approverSub": _APPROVER_SUB,
        }
        groundings_fake = _fake_groundings_table(existing_item=existing_grounding)
        vehicles_fake = _fake_vehicles_table()

        event = _event(
            "POST",
            "/api/v1/fleet-intelligence/groundings",
            claims=_OPERATOR_CLAIMS,
            body={
                "vehicleId": _VEHICLE_ID,
                "vin": _VIN,
                "campaignId": _CAMPAIGN_ID,
                "findingId": "FINDING-0002",
                "actionId": _SECOND_ACTION_ID,
            },
        )
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")

        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)):
            resp = handler.handler(event, None)

        assert resp["statusCode"] in (200, 201), (
            f"A new actionId must succeed; got {resp['statusCode']} {resp['body']}"
        )
        # Two distinct (vehicleId, actionId) keys must now be in the table.
        assert len(groundings_fake._store) == 2, (
            f"Expected 2 grounding rows (one per actionId), "
            f"got {len(groundings_fake._store)}. "
            "Mutation detected: 'replay ignores actionId' — "
            "an implementation that treats any existing grounding on the vehicle "
            "as a replay skips the second write."
        )


# ---------------------------------------------------------------------------
# 4 — Return-to-service: refused while do-not-drive or CONFIRMED safety recall open
# ---------------------------------------------------------------------------

_RTS_PATH = "/api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service"

_OPEN_GROUNDING = {
    "vehicleId": _VEHICLE_ID,
    "actionId": _ACTION_ID,
    "groundedAt": "2026-10-05T09:00:00+00:00",
    "campaignId": _CAMPAIGN_ID,
    "approverSub": _APPROVER_SUB,
    "returnedAt": None,
}


# A VIN that is NOT in any recall in the fake cache — used as the body VIN so that
# an implementation that trusts the body VIN (instead of reading the registry)
# gets a clean VIN and would incorrectly allow return-to-service for a vehicle
# whose REGISTRY VIN has an open do-not-drive recall.
#
# Critical 1 fix / call 16: the return-to-service route must use the registry's
# VIN for the recall check; the body VIN is ignored.  Mutation guard:
# "body VIN in RTS" (rts_registry_vin absent): route uses "MRDNAZ2024999999",
# finds no matching recall row → returns 200 → test fails.
_RTS_BODY_VIN = "MRDNAZ2024999999"


def _rts_event(claims=None, path_params=None):
    return _event(
        "POST",
        _RTS_PATH,
        claims=claims or _OPERATOR_CLAIMS,
        # Deliberately differ from the registry VIN (_VIN = MRDNAZ2024000001) so
        # that body-trusting vs registry-trusting implementations are distinguishable.
        body={"vehicleId": _VEHICLE_ID, "vin": _RTS_BODY_VIN},
        path_params=path_params or {"vehicleId": _VEHICLE_ID},
    )


class TestReturnToService:
    """spec D15 U3: return-to-service is refused (409) while a do-not-drive OR
    CONFIRMED safety recall is open, and refused when recall status is unavailable.

    Critical 2 fix: every test patches _utcnow to _NOW so the staleness check
    cannot flip from fresh to stale as real time advances.

    Critical 3 fix: do-not-drive blocks independently of match_basis=CONFIRMED.
    Tests use separate fixtures for POPULATION-do-not-drive and CONFIRMED-safety.

    Warning: every test has an open grounding record in the table so an
    implementation that checks grounding existence before recalls (a defensible
    order) does not 404 on tests that should 409.
    """


    def test_return_to_service_refused_with_do_not_drive_recall(self, monkeypatch):
        """409 when the vehicle has an unremedied do-not-drive recall (POPULATION match).

        The do-not-drive flag is on the campaign, not the vehicle_status row
        (ADP contract shape, Critical 3). Mutation guard:
        'do_not_drive blocks only when CONFIRMED' → this test fails.
        """
        handler = _import_handler()
        groundings_fake = _fake_groundings_table(existing_item=_OPEN_GROUNDING)
        vehicles_fake = _fake_vehicles_table()
        recall_cache = _fake_recall_cache(has_open_do_not_drive=True)
        _clock_ctx(monkeypatch)

        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        event = _rts_event()

        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value=recall_cache, create=True):
            resp = handler.handler(event, None)

        assert resp["statusCode"] == 409, (
            f"Return-to-service with open do-not-drive recall must return 409; "
            f"got {resp['statusCode']} {resp['body']}"
        )
        body = json.loads(resp["body"])
        # G6-15: body is {reason, message, campaign_ids} (snake_case)
        reason = body.get("reason") or ""
        assert reason, "409 body must include 'reason' field (G6-15)"
        assert "message" in body, f"409 body must have 'message' key; body={body}"
        assert isinstance(body.get("campaign_ids"), list), (
            f"409 body must have 'campaign_ids' list; body={body}"
        )
        # C-N1 fix / testing.md: fail-closed gate must assert the property (grounding stays
        # open), not just the response code. Mutation guard 'rts_close_before_check' closes
        # the row before the recall check then still answers 409 — same outcome as C-1 by
        # a different path.
        assert groundings_fake.update_item.call_count == 0, (
            "A refused return-to-service must NOT call update_item. "
            "Mutation 'rts_close_before_check': closes the grounding before the 409 → "
            "update_item IS called → this assertion fails."
        )
        stored = groundings_fake._store.get((_VEHICLE_ID, _ACTION_ID))
        assert stored is not None, "Pre-populated open grounding must still be in the store."
        assert stored.get("returnedAt") is None, (
            "A refused return-to-service must NOT set returnedAt on the grounding row. "
            f"stored returnedAt={stored.get('returnedAt')!r}. "
            "Mutation 'rts_close_before_check': sets returnedAt before the 409 → fails."
        )


    def test_return_to_service_refused_with_do_not_drive_population_recall(self, monkeypatch):
        """Regression: do-not-drive on a POPULATION vehicle is still blocked.

        Mutation guard: 'do_not_drive blocks only when CONFIRMED' → this test fails
        because match_basis=POPULATION with do_not_drive=True would be allowed.
        """
        handler = _import_handler()
        groundings_fake = _fake_groundings_table(existing_item=_OPEN_GROUNDING)
        vehicles_fake = _fake_vehicles_table()
        # POPULATION match, do_not_drive=True on the campaign.
        recall_cache = _fake_recall_cache(has_open_do_not_drive=True)
        assert recall_cache["vehicle_status"][0]["match_basis"] == "POPULATION", (
            "Fixture sanity: do_not_drive test must use POPULATION match_basis."
        )
        _clock_ctx(monkeypatch)

        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        event = _rts_event()

        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value=recall_cache, create=True):
            resp = handler.handler(event, None)

        assert resp["statusCode"] == 409, (
            "Return-to-service must refuse POPULATION do-not-drive (not just CONFIRMED); "
            f"got {resp['statusCode']}"
        )
        # C-N1 fix: grounding row must be left unchanged (returnedAt still None).
        assert groundings_fake.update_item.call_count == 0, (
            "Refused RTS must NOT call update_item. "
            "Mutation 'rts_close_before_check': closes before recall check → fails."
        )
        stored = groundings_fake._store.get((_VEHICLE_ID, _ACTION_ID))
        assert stored is not None
        assert stored.get("returnedAt") is None, (
            f"Refused RTS must not set returnedAt; got {stored.get('returnedAt')!r}."
        )


    def test_return_to_service_refused_with_confirmed_safety_recall(self, monkeypatch):
        """409 when the vehicle has an unremedied CONFIRMED safety recall."""
        handler = _import_handler()
        groundings_fake = _fake_groundings_table(existing_item=_OPEN_GROUNDING)
        vehicles_fake = _fake_vehicles_table()
        recall_cache = _fake_recall_cache(has_confirmed_safety=True)
        _clock_ctx(monkeypatch)

        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        event = _rts_event()

        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value=recall_cache, create=True):
            resp = handler.handler(event, None)

        assert resp["statusCode"] == 409, (
            f"Return-to-service with open CONFIRMED safety recall must return 409; "
            f"got {resp['statusCode']} {resp['body']}"
        )
        # C-N1 fix: grounding row must be left unchanged (returnedAt still None).
        assert groundings_fake.update_item.call_count == 0, (
            "Refused RTS must NOT call update_item. "
            "Mutation 'rts_close_before_check': closes before recall check → fails."
        )
        stored = groundings_fake._store.get((_VEHICLE_ID, _ACTION_ID))
        assert stored is not None
        assert stored.get("returnedAt") is None, (
            f"Refused RTS must not set returnedAt; got {stored.get('returnedAt')!r}."
        )


    def test_return_to_service_refused_when_recall_status_unavailable(self, monkeypatch):
        """409 (fail-closed) when the recall cache is absent — spec U3."""
        handler = _import_handler()
        groundings_fake = _fake_groundings_table(existing_item=_OPEN_GROUNDING)
        vehicles_fake = _fake_vehicles_table()
        recall_cache = _fake_recall_cache(recall_available=False)  # None
        _clock_ctx(monkeypatch)

        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        event = _rts_event()

        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value=recall_cache, create=True):
            resp = handler.handler(event, None)

        assert resp["statusCode"] == 409, (
            f"Return-to-service when recall status unavailable must return 409 (fail-closed); "
            f"got {resp['statusCode']} {resp['body']}"
        )
        # C-N1 fix: grounding row must be left unchanged (returnedAt still None).
        assert groundings_fake.update_item.call_count == 0, (
            "Refused RTS (fail-closed) must NOT call update_item. "
            "Mutation 'rts_close_before_check': closes before recall check → fails."
        )
        stored = groundings_fake._store.get((_VEHICLE_ID, _ACTION_ID))
        assert stored is not None
        assert stored.get("returnedAt") is None, (
            f"Refused RTS must not set returnedAt; got {stored.get('returnedAt')!r}."
        )


    def test_return_to_service_allowed_when_no_open_recalls(self, monkeypatch):
        """2xx when no do-not-drive and no CONFIRMED safety recall is open.

        Critical 2 mutation guard: if the clock is not patched, this test fails
        from 2026-10-06T12:00Z because computed_at (_COMPUTED_AT) would be > 26 h
        ago and the cache would be stale → fail-closed 409. The clock patch ensures
        _NOW - _COMPUTED_AT = 2 h < 26 h → always fresh.
        """
        handler = _import_handler()
        groundings_fake = _fake_groundings_table(existing_item=_OPEN_GROUNDING)
        vehicles_fake = _fake_vehicles_table()
        recall_cache = _fake_recall_cache(
            has_open_do_not_drive=False,
            has_confirmed_safety=False,
            recall_available=True,
        )
        _clock_ctx(monkeypatch)

        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        event = _rts_event()

        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value=recall_cache, create=True):
            resp = handler.handler(event, None)

        assert resp["statusCode"] in (200, 204), (
            f"Return-to-service with no blocking recalls must succeed; "
            f"got {resp['statusCode']} {resp['body']}"
        )

        # W-N2 fix / call 17: assert the open grounding row is closed.
        # update_item must have been called with Key=(vehicleId, actionId) and
        # must set returnedAt and returnedBySub.
        update_calls = groundings_fake.update_item.call_args_list
        assert update_calls, (
            "update_item must be called to close the open grounding record. "
            "Mutation guard 'rts_no_close' (return 200, write nothing) → "
            "update_item is never called → assertion fails."
        )
        call_kwargs = update_calls[0].kwargs
        key = call_kwargs.get("Key", {})
        assert key == {"vehicleId": _VEHICLE_ID, "actionId": _ACTION_ID}, (
            f"update_item Key must be (vehicleId={_VEHICLE_ID!r}, actionId={_ACTION_ID!r}); "
            f"got {key!r}. "
            "Call 4 table key is (vehicleId, actionId) — omitting actionId would reject "
            "with ValidationException in real DynamoDB."
        )
        expr_values = call_kwargs.get("ExpressionAttributeValues", {})
        # W-N2 fix / call 17: assert the placeholder bound to returnedAt equals
        # _NOW.isoformat() exactly (clock is pinned by _clock_ctx above).
        # "T" in v would be satisfied by "RETURNED" or any string containing T
        # (mutant rts_no_returned_at sets groundingStatus="RETURNED" with no returnedAt).
        returned_at = None
        for placeholder, val in expr_values.items():
            if placeholder in (":at", ":returnedAt"):
                returned_at = val
                break
        assert returned_at is not None, (
            "update_item must include a returnedAt placeholder (:at or :returnedAt). "
            f"ExpressionAttributeValues: {expr_values!r}. "
            "Mutation guard 'rts_no_returned_at': SET only returnedBySub and a status "
            "word → no :at/:returnedAt placeholder → assertion fails."
        )
        assert returned_at == _NOW.isoformat(), (
            f"returnedAt must equal _NOW.isoformat()={_NOW.isoformat()!r}; "
            f"got {returned_at!r}. "
            "With the clock pinned to _NOW, the correct implementation writes "
            "_utcnow().isoformat() = _NOW.isoformat()."
        )
        returned_by_sub = any(v == _APPROVER_SUB for v in expr_values.values())
        assert returned_by_sub, (
            f"update_item must set returnedBySub to the approver's sub {_APPROVER_SUB!r}. "
            f"ExpressionAttributeValues: {expr_values!r}"
        )

    def test_return_to_service_fleet_scope_check(self, monkeypatch):
        """An operator for a different fleet cannot return-to-service.

        The existing authz gate denies portal-wide fleet-scope requests.
        Marked xfail because _clock_ctx imports recall_source which does not
        exist until task 1.7 lands (steering 2026-10-05).
        """
        handler = _import_handler()
        groundings_fake = _fake_groundings_table(existing_item=_OPEN_GROUNDING)
        vehicles_fake = _fake_vehicles_table()
        recall_cache = _fake_recall_cache(recall_available=True)
        _clock_ctx(monkeypatch)

        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        event = _rts_event(claims=_OPERATOR_OTHER_FLEET_CLAIMS)

        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value=recall_cache, create=True):
            resp = handler.handler(event, None)

        assert resp["statusCode"] == 403, (
            f"Return-to-service cross-fleet must be 403; got {resp['statusCode']}"
        )


    def test_return_to_service_allowed_when_do_not_drive_recall_is_remedied(self, monkeypatch):
        """Over-blocking pin: a remedied do-not-drive recall must NOT block.

        Critical 3 fix: remedied=True in vehicle_status means the recall has
        been addressed and the vehicle can be returned to service. An implementation
        that ignores the remedied flag would return 409 here.

        Over-blocking mutation guard: removing the `remedied` check →
        test fails because it expects 200/204 but gets 409.
        """
        handler = _import_handler()
        groundings_fake = _fake_groundings_table(existing_item=_OPEN_GROUNDING)
        vehicles_fake = _fake_vehicles_table()
        _clock_ctx(monkeypatch)

        # do_not_drive=True but remedied=True — the recall has been fixed.
        recall_cache = {
            "computed_at": _COMPUTED_AT,
            "cohort": [{"vin": _VIN}],
            "vehicle_status": [
                {
                    "campaign_id": _CAMPAIGN_ID,
                    "vin": _VIN,
                    "match_basis": "POPULATION",
                    "remedied": True,  # ← remedied: must not block
                }
            ],
            "campaigns": [
                {
                    "campaign_id": _CAMPAIGN_ID,
                    "recall_class": "safety",
                    "do_not_drive": True,
                    "park_outside": False,
                    "safety_text": "Do not drive until remedied.",
                }
            ],
            "fleet_summary": [],
        }

        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        event = _rts_event()

        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value=recall_cache, create=True):
            resp = handler.handler(event, None)

        assert resp["statusCode"] in (200, 204), (
            f"A remedied do-not-drive recall must allow return-to-service; "
            f"got {resp['statusCode']} — if 409, the remedied flag is not checked (over-blocks)."
        )

    def test_return_to_service_allowed_for_population_non_do_not_drive_safety(self, monkeypatch):
        """A POPULATION vehicle under a safety recall without do_not_drive is NOT blocked.

        Over-blocking pin: the U3 rule is do-not-drive OR CONFIRMED; POPULATION without
        do_not_drive should allow return-to-service. ADP contract shape: do_not_drive
        is on the campaign.
        """
        handler = _import_handler()
        groundings_fake = _fake_groundings_table(existing_item=_OPEN_GROUNDING)
        vehicles_fake = _fake_vehicles_table()
        _clock_ctx(monkeypatch)

        # POPULATION match, do_not_drive=False, recall_class=safety
        recall_cache = {
            "computed_at": _COMPUTED_AT,
            "cohort": [{"vin": _VIN}],
            "vehicle_status": [
                {"campaign_id": _CAMPAIGN_ID, "vin": _VIN,
                 "match_basis": "POPULATION", "remedied": False}
            ],
            "campaigns": [
                {"campaign_id": _CAMPAIGN_ID, "recall_class": "safety",
                 "do_not_drive": False, "park_outside": False, "safety_text": "Safety recall."}
            ],
            "fleet_summary": [],
        }

        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        event = _rts_event()

        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value=recall_cache, create=True):
            resp = handler.handler(event, None)

        assert resp["statusCode"] in (200, 204), (
            f"POPULATION without do_not_drive must allow return-to-service; "
            f"got {resp['statusCode']}"
        )



# ---------------------------------------------------------------------------
# 5 — Input validation and registry row completeness (G6-18)
# ---------------------------------------------------------------------------

class TestInputValidationAndRegistryRows:
    """Non-string vehicleId → 400; registry row without vin or vehicleId → 403."""

    def test_non_string_vehicle_id_is_400(self, monkeypatch):
        """vehicleId as a number (e.g. 123) must return 400, not AttributeError/500."""
        handler = _import_handler()
        groundings_fake = _fake_groundings_table()
        vehicles_fake = _fake_vehicles_table()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        event = _event(
            "POST",
            "/api/v1/fleet-intelligence/groundings",
            claims=_OPERATOR_CLAIMS,
            body={"vehicleId": 123, "vin": _VIN,
                  "campaignId": _CAMPAIGN_ID, "findingId": _FINDING_ID, "actionId": _ACTION_ID},
        )
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, vehicles_fake)):
            resp = handler.handler(event, None)
        assert resp["statusCode"] == 400, (
            f"Non-string vehicleId must return 400 (body validation, G6-22); got {resp['statusCode']}"
        )

    def test_registry_row_without_vin_is_403(self, monkeypatch):
        """Registry row that has vehicleId+fleetId but no vin → 403, not KeyError/500."""
        handler = _import_handler()
        groundings_fake = _fake_groundings_table()
        # Row without vin field
        incomplete_table = MagicMock()
        incomplete_table.get_item.return_value = {
            "Item": {"vehicleId": _VEHICLE_ID, "fleetId": _FLEET_ID}
        }
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        event = _event(
            "POST",
            "/api/v1/fleet-intelligence/groundings",
            claims=_OPERATOR_CLAIMS,
            body={"vehicleId": _VEHICLE_ID, "vin": _VIN,
                  "campaignId": _CAMPAIGN_ID, "findingId": _FINDING_ID, "actionId": _ACTION_ID},
        )
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(groundings_fake, incomplete_table)):
            resp = handler.handler(event, None)
        assert resp["statusCode"] == 403, (
            f"Registry row without vin → 403; got {resp['statusCode']}"
        )



# ---------------------------------------------------------------------------
# 6 — Concurrent return-to-service: CCF → idempotent 200 (G6 review Critical)
# ---------------------------------------------------------------------------

class TestConcurrentReturnToService:
    """Row closed between query and update: CCF → re-read shows returnedAt → 200."""

    def test_concurrent_close_is_idempotent_200(self, monkeypatch):
        """CCF on update_item: re-read shows returnedAt already set → idempotent 200."""
        from services.fleet_intelligence.groundings import return_to_service
        from services.fleet_intelligence import recall_source as rs
        from botocore.exceptions import ClientError

        class _CCF(ClientError):
            pass

        open_row = {"vehicleId": _VEHICLE_ID, "actionId": _ACTION_ID,
                    "groundedAt": "2026-10-05T09:00:00+00:00", "openFleetId": _FLEET_ID}
        closed_row = {**open_row, "returnedAt": "2026-10-05T09:30:00+00:00"}

        gtable = MagicMock()
        # query returns the row as open (state at query time)
        gtable.query.return_value = {"Items": [open_row]}
        gtable.update_item.side_effect = _CCF(
            {"Error": {"Code": "ConditionalCheckFailedException", "Message": "failed"}},
            "UpdateItem",
        )
        # re-read sees it already closed
        gtable.get_item.return_value = {"Item": closed_row}

        cache = {"computed_at": _COMPUTED_AT, "cohort": [{"vin": _VIN}],
                 "vehicle_status": [], "campaigns": [], "fleet_summary": []}

        monkeypatch.setattr(rs, "_utcnow", lambda: _NOW, raising=False)

        result = return_to_service(
            lambda _: gtable, "tbl-name", _VEHICLE_ID, _VIN, _FLEET_ID,
            _APPROVER_SUB, cache, rs.blocking_recalls,
            clock_fn=lambda: "2026-10-05T12:00:00+00:00",
        )
        assert result["statusCode"] == 200, (
            f"Concurrent close must be idempotent 200; got {result['statusCode']} {result.get('body')}"
        )



# ---------------------------------------------------------------------------
# G6-15: 409 body is {reason, message, campaign_ids} (snake_case)
# Mutation M-G6-15a: use 'error' key → campaign_ids absent → fails
# Mutation M-G6-15b: use 'campaignIds' camelCase → campaign_ids absent → fails
# ---------------------------------------------------------------------------

class TestRts409BodyFormat:
    """G6-15: return-to-service 409 body uses snake_case: reason/message/campaign_ids."""

    def test_open_safety_recall_409_carries_campaign_ids_snake_case(self, monkeypatch):
        """open_safety_recall 409 has campaign_ids (list, snake_case), not campaignIds."""
        import services.fleet_intelligence.recall_source as rs
        from services.fleet_intelligence.groundings import return_to_service
        monkeypatch.setattr(rs, "_utcnow", lambda: _NOW, raising=False)

        recall_cache = _fake_recall_cache(has_confirmed_safety=True)
        # Confirm cache has a blocking campaign
        blocking = rs.blocking_recalls(_VIN, recall_cache)
        assert blocking, "Fixture must have a blocking campaign for this test"

        from services.fleet_intelligence.tests.test_groundings import (
            _fake_groundings_table, _OPEN_GROUNDING,
        )
        gtable = _fake_groundings_table(existing_item=_OPEN_GROUNDING)

        result = return_to_service(
            lambda _: gtable, "tbl-name", _VEHICLE_ID, _VIN, _FLEET_ID,
            _APPROVER_SUB, recall_cache, rs.blocking_recalls,
            clock_fn=lambda: "2026-10-05T12:00:00+00:00",
        )
        import json as _json
        assert result["statusCode"] == 409
        body = _json.loads(result["body"])
        # Mutation M-G6-15a: 'error' key → this assertion fails
        assert "reason" in body, f"409 body must have 'reason', not 'error'; body={body}"
        assert body["reason"] == "open_safety_recall", f"reason must be 'open_safety_recall'; body={body}"
        # Mutation M-G6-15b: 'campaignIds' camelCase → this assertion fails
        assert "campaign_ids" in body, (
            f"campaign_ids (snake_case) must be in 409 body, not 'campaignIds'; body={body}"
        )
        assert body["campaign_ids"], "campaign_ids must be non-empty for open_safety_recall"
        assert "message" in body, f"409 body must have 'message'; body={body}"
        # Ensure old camelCase key is absent
        assert "campaignIds" not in body, (
            f"camelCase 'campaignIds' must not appear in 409 body; body={body}"
        )
        assert "error" not in body, (
            f"old 'error' key must not appear in 409 body (G6-15); body={body}"
        )
