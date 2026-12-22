"""
Red-phase tests for services/fleet_intelligence/pm_plans — PM plan CRUD
routes (spec D6, fleet-health-api.md § 2.2–2.5).

Task 1.6, item 2.  Spec: `.kiro/specs/2026-10-05-fi-fleet-health-stage-d/`

Written red (xfail strict) in Group 1; the markers came off when
services/fleet_intelligence/pm_plans.py was implemented (Group 7, task 7.1), with the
fixture changes in group7-notes G7-D5 (stored DynamoDB shape, query not scan, a registry
stand-in `_resolve`). No assertion changed.
Imports of the module under test happen inside each test body.
DynamoDB clients are stubbed via unittest.mock; no real AWS calls.

Module under test: services.fleet_intelligence.pm_plans

Expected public surface:

    create_plan(claims, body, ddb_table, *, resolve_vehicle) -> dict
        Returns {"statusCode": int, "body": str} (API GW proxy style) or
        raises.  201 on success; 400 on validation error; 403 on authz
        failure; 409 on duplicate.

    list_plans(claims, fleet_id, ddb_table, *, vehicle_id=None) -> dict
        200 with data list; 403 on authz failure; 400 if fleetId absent.

    update_plan(claims, plan_id, fleet_id, body, ddb_table, *, resolve_vehicle) -> dict
        200 on success; 400 on immutable-field mutation; 403 on authz
        failure; 404 if not found.

    record_completion(claims, plan_id, body, ddb_table, *, resolve_vehicle) -> dict
        200 on success; 400 on missing required fields; 403 on authz
        failure; 404 if plan not found.

Fleet scope rules for PM plans (fleet-health-api.md § 2):
  - **Write** (create, update, complete): fleet-operator and platform-admin
    (contract § 1.2 — platform-admin is treated as an operator on every fleet).
    fleet-viewer, fleet-guest and dispatcher get 403 on writes.
  - **Read** (list): fleet scope enforced per the standard rules.

Valid taskCode values (§ 2.1):
    TIRE_ROTATION, BRAKE_INSPECTION, SCHEDULED_MAINTENANCE,
    HV_BATTERY_CHECK, CABIN_FILTER, OIL_CHANGE

Valid basis values:
    calendar, mileage
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, patch

import pytest

# ---------------------------------------------------------------------------
# Constants and fixtures
# ---------------------------------------------------------------------------

_FLEET_A = "flt-meridian-range-001"
_FLEET_B = "flt-meridian-range-002"
_PLAN_ID = "aaaabbbb-cccc-dddd-eeee-ffffaaaabbbb"
_VEHICLE_ID = "MRDN0000000000001"
_OPERATOR_SUB = "cognito-sub-operator-a"
_BODY_SUPPLIED_SUB = "cognito-sub-body-supplied-should-be-ignored"

_OPERATOR_A_CLAIMS = {
    "sub": _OPERATOR_SUB,
    "cognito:groups": "fleet-operator",
    "custom:fleetIds": _FLEET_A,
}

_OPERATOR_B_CLAIMS = {
    "sub": "cognito-sub-operator-b",
    "cognito:groups": "fleet-operator",
    "custom:fleetIds": _FLEET_B,
}

_ADMIN_CLAIMS = {
    "sub": "cognito-sub-admin",
    "cognito:groups": "platform-admin",
}

_VIEWER_CLAIMS = {
    "sub": "cognito-sub-viewer",
    "cognito:groups": "fleet-viewer",
}

_GUEST_CLAIMS = {
    "sub": "cognito-sub-guest",
    "cognito:groups": "fleet-guest",
    "custom:fleetIds": _FLEET_A,
}

_DISPATCHER_CLAIMS = {
    "sub": "cognito-sub-dispatcher",
    "cognito:groups": "dispatcher",
    "custom:fleetIds": _FLEET_A,
}

# A valid fleet-wide create-plan body.
_VALID_FLEET_WIDE_BODY = {
    "fleetId": _FLEET_A,
    "taskCode": "TIRE_ROTATION",
    "basis": "calendar",
    "intervalValue": 180,
    "appliesTo": {
        "powertrains": ["ev", "hybrid"],
        "models": None,
        "modelYearMin": None,
        "modelYearMax": None,
        "vehicleId": None,
    },
}

# A valid single-vehicle create-plan body.
_VALID_SINGLE_VEH_BODY = {
    "fleetId": _FLEET_A,
    "taskCode": "BRAKE_INSPECTION",
    "basis": "mileage",
    "intervalValue": 20000,
    "appliesTo": {
        "powertrains": None,
        "models": None,
        "modelYearMin": None,
        "modelYearMax": None,
        "vehicleId": _VEHICLE_ID,
    },
}

# A stored plan returned by the mock DDB table.
_STORED_PLAN = {
    "planId": _PLAN_ID,
    "fleetId": _FLEET_A,
    "taskCode": "TIRE_ROTATION",
    "basis": "calendar",
    "interval": 180,
    "appliesTo": {
        "powertrains": ["ev", "hybrid"],
        "models": None,
        "modelYearMin": None,
        "modelYearMax": None,
    },
    "completions": [],
    "createdBySub": _OPERATOR_SUB,
    "updatedAt": "2026-10-01T10:00:00+00:00",
    "startDate": "2026-10-01",
}


def _single_vehicle(plan, vehicle_id, **extra):
    """A stored single-vehicle plan: top-level vehicleId, no appliesTo (G7-D4)."""
    out = {k: v for k, v in plan.items() if k != "appliesTo"}
    out.update(vehicleId=vehicle_id, **extra)
    return out


def _resolve(vehicle_id):
    """CMS registry stand-in: MRDN0000000000001/0002 are fleet A vehicles."""
    if vehicle_id in ("MRDN0000000000001", "MRDN0000000000002"):
        return {"vehicleId": vehicle_id, "vin": "MRD" + vehicle_id[-4:].rjust(14, "0"), "fleetId": _FLEET_A}
    return None


def _make_ddb_table(*, existing_plan=None, put_raises_conditional=False):
    """Return a MagicMock DynamoDB table resource."""
    table = MagicMock()
    if existing_plan is not None:
        table.get_item.return_value = {"Item": existing_plan}
    else:
        table.get_item.return_value = {}
    table.put_item.return_value = {}
    table.update_item.return_value = {"Attributes": {}}
    table.query.return_value = {
        "Items": ([existing_plan] if existing_plan else [])
    }
    if put_raises_conditional:
        from botocore.exceptions import ClientError  # noqa: PLC0415
        table.put_item.side_effect = ClientError(
            {"Error": {"Code": "ConditionalCheckFailedException", "Message": ""}},
            "PutItem",
        )
    return table


def _decode(result):
    """Decode an API GW proxy response to (status_code, body_dict)."""
    status = result.get("statusCode") or result.get("status_code", 200)
    body = result.get("body", result)
    if isinstance(body, str):
        body = json.loads(body)
    return status, body


# ---------------------------------------------------------------------------
# § create_plan — authorization (write = fleet-operator only)
# ---------------------------------------------------------------------------


class TestCreatePlanAuthz:
    """fleet-health-api.md § 2.3: fleet-operator and platform-admin may create
    PM plans (contract § 1.2 — platform-admin is an operator on every fleet);
    fleet-viewer, fleet-guest and dispatcher may not."""

    def test_platform_admin_can_create(self):
        """platform-admin is treated as an operator on every fleet (contract § 1.2)."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table()
        result = pm_plans.create_plan(_ADMIN_CLAIMS, _VALID_FLEET_WIDE_BODY, table, resolve_vehicle=_resolve)
        status, body = _decode(result)
        assert status == 201, (
            f"platform-admin must get 201 on create_plan; got {status} {body!r}"
        )

    def test_fleet_viewer_cannot_create(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table()
        result = pm_plans.create_plan(_VIEWER_CLAIMS, _VALID_FLEET_WIDE_BODY, table, resolve_vehicle=_resolve)
        status, _ = _decode(result)
        assert status == 403

    def test_fleet_guest_cannot_create(self):
        """fleet-guest is read-only for their fleet."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table()
        result = pm_plans.create_plan(_GUEST_CLAIMS, _VALID_FLEET_WIDE_BODY, table, resolve_vehicle=_resolve)
        status, _ = _decode(result)
        assert status == 403

    def test_dispatcher_cannot_create(self):
        """dispatcher is read-only for their fleet."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table()
        result = pm_plans.create_plan(_DISPATCHER_CLAIMS, _VALID_FLEET_WIDE_BODY, table, resolve_vehicle=_resolve)
        status, _ = _decode(result)
        assert status == 403

    def test_fleet_operator_for_other_fleet_gets_403(self):
        """Operator B cannot create a plan for fleet A."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table()
        result = pm_plans.create_plan(_OPERATOR_B_CLAIMS, _VALID_FLEET_WIDE_BODY, table, resolve_vehicle=_resolve)
        status, _ = _decode(result)
        assert status == 403

    def test_fleet_operator_for_own_fleet_gets_201(self):
        """Positive control: operator A can create a plan for fleet A."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table()
        result = pm_plans.create_plan(_OPERATOR_A_CLAIMS, _VALID_FLEET_WIDE_BODY, table, resolve_vehicle=_resolve)
        status, body = _decode(result)
        assert status == 201, f"expected 201 for own fleet; got {status} {body!r}"


# ---------------------------------------------------------------------------
# § create_plan — appliesTo shape validation
# ---------------------------------------------------------------------------


class TestCreatePlanAppliesToValidation:
    """fleet-health-api.md § 2.3: appliesTo mutual-exclusivity rules."""

    def test_vehicle_id_with_scope_fields_is_400(self):
        """vehicleId set alongside other scope fields is invalid."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        bad_body = {
            **_VALID_FLEET_WIDE_BODY,
            "appliesTo": {
                "powertrains": ["ev"],  # set
                "models": None,
                "modelYearMin": None,
                "modelYearMax": None,
                "vehicleId": _VEHICLE_ID,  # also set → invalid
            },
        }
        table = _make_ddb_table()
        result = pm_plans.create_plan(_OPERATOR_A_CLAIMS, bad_body, table, resolve_vehicle=_resolve)
        status, _ = _decode(result)
        assert status == 400

    def test_all_applies_to_null_is_400(self):
        """Neither vehicleId nor any scope field is set — invalid."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        bad_body = {
            **_VALID_FLEET_WIDE_BODY,
            "appliesTo": {
                "powertrains": None,
                "models": None,
                "modelYearMin": None,
                "modelYearMax": None,
                "vehicleId": None,
            },
        }
        table = _make_ddb_table()
        result = pm_plans.create_plan(_OPERATOR_A_CLAIMS, bad_body, table, resolve_vehicle=_resolve)
        status, _ = _decode(result)
        assert status == 400

    def test_single_vehicle_plan_accepted(self):
        """vehicleId non-null, all other scope fields null → valid."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table()
        result = pm_plans.create_plan(_OPERATOR_A_CLAIMS, _VALID_SINGLE_VEH_BODY, table, resolve_vehicle=_resolve)
        status, body = _decode(result)
        assert status == 201, f"single-vehicle plan must be accepted; got {status} {body!r}"
        assert body["appliesTo"]["vehicleId"] == _VEHICLE_ID
        assert body["appliesTo"]["powertrains"] is None

    def test_fleet_wide_plan_accepted(self):
        """vehicleId null, powertrains non-null → valid fleet-wide plan."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table()
        result = pm_plans.create_plan(_OPERATOR_A_CLAIMS, _VALID_FLEET_WIDE_BODY, table, resolve_vehicle=_resolve)
        status, body = _decode(result)
        assert status == 201
        assert body["appliesTo"]["vehicleId"] is None
        assert body["appliesTo"]["powertrains"] == ["ev", "hybrid"]


# ---------------------------------------------------------------------------
# § create_plan — field-level validation
# ---------------------------------------------------------------------------


class TestCreatePlanFieldValidation:
    """field-level 400 paths from fleet-health-api.md § 2.3."""

    def test_invalid_task_code_is_400(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        bad = {**_VALID_FLEET_WIDE_BODY, "taskCode": "NOT_A_REAL_CODE"}
        table = _make_ddb_table()
        result = pm_plans.create_plan(_OPERATOR_A_CLAIMS, bad, table, resolve_vehicle=_resolve)
        status, _ = _decode(result)
        assert status == 400

    def test_invalid_basis_is_400(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        bad = {**_VALID_FLEET_WIDE_BODY, "basis": "fuel_level"}
        table = _make_ddb_table()
        result = pm_plans.create_plan(_OPERATOR_A_CLAIMS, bad, table, resolve_vehicle=_resolve)
        status, _ = _decode(result)
        assert status == 400

    def test_negative_interval_value_is_400(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        bad = {**_VALID_FLEET_WIDE_BODY, "intervalValue": -1}
        table = _make_ddb_table()
        result = pm_plans.create_plan(_OPERATOR_A_CLAIMS, bad, table, resolve_vehicle=_resolve)
        status, _ = _decode(result)
        assert status == 400

    def test_zero_interval_value_is_400(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        bad = {**_VALID_FLEET_WIDE_BODY, "intervalValue": 0}
        table = _make_ddb_table()
        result = pm_plans.create_plan(_OPERATOR_A_CLAIMS, bad, table, resolve_vehicle=_resolve)
        status, _ = _decode(result)
        assert status == 400

    def test_missing_fleet_id_is_400(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        bad = {k: v for k, v in _VALID_FLEET_WIDE_BODY.items() if k != "fleetId"}
        table = _make_ddb_table()
        result = pm_plans.create_plan(_OPERATOR_A_CLAIMS, bad, table, resolve_vehicle=_resolve)
        status, _ = _decode(result)
        assert status == 400

    def test_all_six_valid_task_codes_are_accepted(self):
        """Positive control: every valid taskCode from § 2.1 is accepted."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        valid_codes = [
            "TIRE_ROTATION", "BRAKE_INSPECTION", "SCHEDULED_MAINTENANCE",
            "HV_BATTERY_CHECK", "CABIN_FILTER", "OIL_CHANGE",
        ]
        for code in valid_codes:
            body = {**_VALID_FLEET_WIDE_BODY, "taskCode": code}
            table = _make_ddb_table()
            result = pm_plans.create_plan(_OPERATOR_A_CLAIMS, body, table, resolve_vehicle=_resolve)
            status, _ = _decode(result)
            assert status == 201, (
                f"taskCode={code!r} should be valid; got {status}"
            )

    def test_duplicate_plan_returns_409(self):
        """A plan for the same (fleetId, taskCode) + identical appliesTo is 409."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table(
            existing_plan=_STORED_PLAN, put_raises_conditional=True
        )
        result = pm_plans.create_plan(_OPERATOR_A_CLAIMS, _VALID_FLEET_WIDE_BODY, table, resolve_vehicle=_resolve)
        status, _ = _decode(result)
        assert status == 409


# ---------------------------------------------------------------------------
# § create_plan — response shape
# ---------------------------------------------------------------------------


class TestCreatePlanResponseShape:
    """201 response carries the full plan object (fleet-health-api.md § 2.3)."""

    def test_response_includes_plan_id(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table()
        result = pm_plans.create_plan(_OPERATOR_A_CLAIMS, _VALID_FLEET_WIDE_BODY, table, resolve_vehicle=_resolve)
        _, body = _decode(result)
        assert "planId" in body

    def test_response_includes_created_by_sub_from_token(self):
        """createdBySub is set from the token's sub, not from the body."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        # Body carries a spoofed createdBy field — must be ignored.
        body_with_spoof = {**_VALID_FLEET_WIDE_BODY, "createdBy": "spoofed-sub"}
        table = _make_ddb_table()
        result = pm_plans.create_plan(_OPERATOR_A_CLAIMS, body_with_spoof, table, resolve_vehicle=_resolve)
        _, body = _decode(result)
        assert body.get("createdBySub") == _OPERATOR_SUB, (
            "createdBySub must come from the token sub, not the request body"
        )

    def test_response_applies_to_matches_request(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table()
        result = pm_plans.create_plan(_OPERATOR_A_CLAIMS, _VALID_FLEET_WIDE_BODY, table, resolve_vehicle=_resolve)
        _, body = _decode(result)
        assert body["appliesTo"]["powertrains"] == ["ev", "hybrid"]
        assert body["appliesTo"]["vehicleId"] is None


# ---------------------------------------------------------------------------
# § update_plan — authorization and immutable fields
# ---------------------------------------------------------------------------


class TestUpdatePlanAuthz:
    """fleet-health-api.md § 2.4: fleet-operator and platform-admin may update;
    fleet-viewer, fleet-guest and dispatcher may not."""

    def test_platform_admin_can_update(self):
        """platform-admin is treated as an operator on every fleet (contract § 1.2)."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        table.update_item.return_value = {
            "Attributes": {**_STORED_PLAN, "interval": 365}
        }
        result = pm_plans.update_plan(
            _ADMIN_CLAIMS, _PLAN_ID, _FLEET_A, {"intervalValue": 365}, table, resolve_vehicle=_resolve
        )
        status, _ = _decode(result)
        assert status == 200

    def test_fleet_operator_for_other_fleet_gets_403(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        result = pm_plans.update_plan(
            _OPERATOR_B_CLAIMS, _PLAN_ID, _FLEET_A, {"intervalValue": 365}, table, resolve_vehicle=_resolve
        )
        status, _ = _decode(result)
        assert status == 403

    def test_fleet_operator_for_own_fleet_can_update(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        table.update_item.return_value = {
            "Attributes": {**_STORED_PLAN, "interval": 365}
        }
        result = pm_plans.update_plan(
            _OPERATOR_A_CLAIMS, _PLAN_ID, _FLEET_A, {"intervalValue": 365}, table, resolve_vehicle=_resolve
        )
        status, _ = _decode(result)
        assert status == 200

    def test_nonexistent_plan_returns_404(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table()  # no existing plan
        result = pm_plans.update_plan(
            _OPERATOR_A_CLAIMS, "no-such-plan", _FLEET_A, {"intervalValue": 90}, table, resolve_vehicle=_resolve
        )
        status, _ = _decode(result)
        assert status == 404

    def test_fleet_viewer_cannot_update(self):
        """fleet-viewer is read-only and must get 403 on any write (§ 2.4)."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        result = pm_plans.update_plan(
            _VIEWER_CLAIMS, _PLAN_ID, _FLEET_A, {"intervalValue": 365}, table, resolve_vehicle=_resolve
        )
        status, _ = _decode(result)
        assert status == 403, (
            f"fleet-viewer must get 403 on update_plan; got {status}"
        )

    def test_fleet_guest_cannot_update(self):
        """fleet-guest is read-only and must get 403 on any write (§ 2.4)."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        result = pm_plans.update_plan(
            _GUEST_CLAIMS, _PLAN_ID, _FLEET_A, {"intervalValue": 365}, table, resolve_vehicle=_resolve
        )
        status, _ = _decode(result)
        assert status == 403, (
            f"fleet-guest must get 403 on update_plan; got {status}"
        )

    def test_dispatcher_cannot_update(self):
        """dispatcher is read-only and must get 403 on any write (§ 2.4)."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        result = pm_plans.update_plan(
            _DISPATCHER_CLAIMS, _PLAN_ID, _FLEET_A, {"intervalValue": 365}, table, resolve_vehicle=_resolve
        )
        status, _ = _decode(result)
        assert status == 403, (
            f"dispatcher must get 403 on update_plan; got {status}"
        )


class TestUpdatePlanImmutableFields:
    """fleet-health-api.md § 2.4: taskCode and basis are immutable after
    creation."""

    def test_mutating_task_code_is_400(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        result = pm_plans.update_plan(
            _OPERATOR_A_CLAIMS,
            _PLAN_ID,
            _FLEET_A,
            {"taskCode": "OIL_CHANGE"},  # immutable field
            table, resolve_vehicle=_resolve
        )
        status, _ = _decode(result)
        assert status == 400

    def test_mutating_basis_is_400(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        result = pm_plans.update_plan(
            _OPERATOR_A_CLAIMS,
            _PLAN_ID,
            _FLEET_A,
            {"basis": "mileage"},  # immutable field
            table, resolve_vehicle=_resolve
        )
        status, _ = _decode(result)
        assert status == 400

    def test_updating_interval_value_only_is_200(self):
        """Mutable field: intervalValue may change."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        table.update_item.return_value = {
            "Attributes": {**_STORED_PLAN, "interval": 365}
        }
        result = pm_plans.update_plan(
            _OPERATOR_A_CLAIMS, _PLAN_ID, _FLEET_A, {"intervalValue": 365}, table, resolve_vehicle=_resolve
        )
        status, body = _decode(result)
        assert status == 200
        assert body["intervalValue"] == 365


# ---------------------------------------------------------------------------
# § record_completion — sub from token, not body
# ---------------------------------------------------------------------------


class TestRecordCompletion:
    """fleet-health-api.md § 2.5.

    The operator's Cognito sub is stored from the token; a body
    `completedBySub` field is silently ignored.
    """

    _VALID_COMPLETE_BODY = {
        "fleetId": _FLEET_A,
        "vehicleId": _VEHICLE_ID,
        "completedDate": "2026-10-05",
    }

    def test_platform_admin_can_complete(self):
        """platform-admin is treated as an operator on every fleet (contract § 1.2)."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        result = pm_plans.record_completion(
            _ADMIN_CLAIMS, _PLAN_ID, self._VALID_COMPLETE_BODY, table, resolve_vehicle=_resolve
        )
        status, _ = _decode(result)
        assert status == 200

    def test_fleet_operator_for_other_fleet_gets_403(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        body = {**self._VALID_COMPLETE_BODY, "fleetId": _FLEET_A}
        result = pm_plans.record_completion(_OPERATOR_B_CLAIMS, _PLAN_ID, body, table, resolve_vehicle=_resolve)
        status, _ = _decode(result)
        assert status == 403

    def test_completion_sub_is_from_token_not_body(self):
        """completedBySub in the body must be silently ignored; the token sub
        must be stored in the DynamoDB record (not just echoed in the response).

        A handler that stores the body sub but echoes the token sub in the
        response would pass a response-only check but violates the spec.
        This test asserts on the update_item call to pin the stored value.
        """
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        # Body carries a spoofed completedBySub — must be ignored.
        body_with_spoof = {
            **self._VALID_COMPLETE_BODY,
            "completedBySub": _BODY_SUPPLIED_SUB,
        }
        # Include the vehicle in the plan scope so it's not a 400.
        plan_with_veh = _single_vehicle(_STORED_PLAN, _VEHICLE_ID)
        table = _make_ddb_table(existing_plan=plan_with_veh)
        result = pm_plans.record_completion(
            _OPERATOR_A_CLAIMS, _PLAN_ID, body_with_spoof, table, resolve_vehicle=_resolve
        )
        status, body = _decode(result)
        assert status == 200, f"expected 200; got {status} {body!r}"
        # Check response echo.
        completion = body.get("completion", {})
        assert completion.get("completedBySub") == _OPERATOR_SUB, (
            "completedBySub must come from the token sub "
            f"({_OPERATOR_SUB!r}), not the body field ({_BODY_SUPPLIED_SUB!r})"
        )
        # Check the STORED record — update_item must carry the token sub,
        # not the body-supplied sub.  A handler that stores the body value
        # but echoes the token sub in the response passes the echo check
        # above but fails here.
        assert table.update_item.called, (
            "record_completion must persist the completion via update_item"
        )
        call_str = str(table.update_item.call_args)
        assert _OPERATOR_SUB in call_str, (
            f"update_item must be called with the token sub {_OPERATOR_SUB!r}; "
            f"update_item call was: {call_str!r}"
        )
        assert _BODY_SUPPLIED_SUB not in call_str, (
            f"update_item must NOT use the body-supplied sub {_BODY_SUPPLIED_SUB!r}; "
            f"update_item call was: {call_str!r}"
        )

    def test_completion_source_is_operator(self):
        """source field must be 'operator' for manual completions."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        plan_with_veh = _single_vehicle(_STORED_PLAN, _VEHICLE_ID)
        table = _make_ddb_table(existing_plan=plan_with_veh)
        result = pm_plans.record_completion(
            _OPERATOR_A_CLAIMS, _PLAN_ID, self._VALID_COMPLETE_BODY, table, resolve_vehicle=_resolve
        )
        _, body = _decode(result)
        assert body.get("completion", {}).get("source") == "operator"

    def test_missing_fleet_id_is_400(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        bad = {k: v for k, v in self._VALID_COMPLETE_BODY.items() if k != "fleetId"}
        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        result = pm_plans.record_completion(_OPERATOR_A_CLAIMS, _PLAN_ID, bad, table, resolve_vehicle=_resolve)
        status, _ = _decode(result)
        assert status == 400

    def test_missing_vehicle_id_is_400(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        bad = {k: v for k, v in self._VALID_COMPLETE_BODY.items() if k != "vehicleId"}
        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        result = pm_plans.record_completion(_OPERATOR_A_CLAIMS, _PLAN_ID, bad, table, resolve_vehicle=_resolve)
        status, _ = _decode(result)
        assert status == 400

    def test_missing_completed_date_is_400(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        bad = {k: v for k, v in self._VALID_COMPLETE_BODY.items() if k != "completedDate"}
        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        result = pm_plans.record_completion(_OPERATOR_A_CLAIMS, _PLAN_ID, bad, table, resolve_vehicle=_resolve)
        status, _ = _decode(result)
        assert status == 400

    def test_malformed_date_is_400(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        bad = {**self._VALID_COMPLETE_BODY, "completedDate": "October 5"}
        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        result = pm_plans.record_completion(_OPERATOR_A_CLAIMS, _PLAN_ID, bad, table, resolve_vehicle=_resolve)
        status, _ = _decode(result)
        assert status == 400

    def test_nonexistent_plan_returns_404(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table()  # no existing plan
        result = pm_plans.record_completion(
            _OPERATOR_A_CLAIMS, "no-such-plan", self._VALID_COMPLETE_BODY, table, resolve_vehicle=_resolve
        )
        status, _ = _decode(result)
        assert status == 404

    def test_completion_for_vehicle_not_in_fleet_wide_scope_is_400(self):
        """fleet-health-api.md § 2.5: vehicleId must be in the plan's scope.
        For a fleet-wide plan filtered to powertrains=["ev"], a vehicle not
        matching is rejected.  We model this as a scope mismatch on a
        vehicle-id-scoped plan where the vehicleId differs."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        # Single-vehicle plan scoped to vehicle A; completion for vehicle B.
        single_veh_plan = _single_vehicle(_STORED_PLAN, "MRDN0000000000001")  # plan is for 0001
        table = _make_ddb_table(existing_plan=single_veh_plan)
        body = {
            **self._VALID_COMPLETE_BODY,
            "vehicleId": "MRDN0000000000002",  # different vehicle → out of scope
        }
        result = pm_plans.record_completion(_OPERATOR_A_CLAIMS, _PLAN_ID, body, table, resolve_vehicle=_resolve)
        status, _ = _decode(result)
        assert status == 400

    def test_fleet_viewer_cannot_complete(self):
        """fleet-viewer is read-only and must get 403 on /complete (§ 2.5, § 2).
        This is the defect decisions item 13 found on today's route: the existing
        `/complete` route authorizes with the read-scope rule, which admits
        fleet-viewer (a read-only role) as a cross-fleet group.
        """
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        result = pm_plans.record_completion(
            _VIEWER_CLAIMS, _PLAN_ID, self._VALID_COMPLETE_BODY, table, resolve_vehicle=_resolve
        )
        status, _ = _decode(result)
        assert status == 403, (
            f"fleet-viewer must get 403 on record_completion; got {status}"
        )

    def test_fleet_guest_cannot_complete(self):
        """fleet-guest is read-only and must get 403 on /complete (§ 2.5, § 2)."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        result = pm_plans.record_completion(
            _GUEST_CLAIMS, _PLAN_ID, self._VALID_COMPLETE_BODY, table, resolve_vehicle=_resolve
        )
        status, _ = _decode(result)
        assert status == 403, (
            f"fleet-guest must get 403 on record_completion; got {status}"
        )

    def test_dispatcher_cannot_complete(self):
        """dispatcher is read-only and must get 403 on /complete (§ 2.5, § 2)."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        result = pm_plans.record_completion(
            _DISPATCHER_CLAIMS, _PLAN_ID, self._VALID_COMPLETE_BODY, table, resolve_vehicle=_resolve
        )
        status, _ = _decode(result)
        assert status == 403, (
            f"dispatcher must get 403 on record_completion; got {status}"
        )


# ---------------------------------------------------------------------------
# § list_plans — read access by fleet-operator and cross-fleet groups
# ---------------------------------------------------------------------------


class TestListPlans:
    """fleet-health-api.md § 2.2: fleetId is required for ALL callers,
    including platform-admin."""

    def test_fleet_operator_can_list_own_fleet(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        result = pm_plans.list_plans(_OPERATOR_A_CLAIMS, _FLEET_A, table)
        status, body = _decode(result)
        assert status == 200
        assert isinstance(body.get("data"), list)

    def test_fleet_operator_cannot_list_other_fleet(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        result = pm_plans.list_plans(_OPERATOR_A_CLAIMS, _FLEET_B, table)
        status, _ = _decode(result)
        assert status == 403

    def test_platform_admin_can_list_any_fleet(self):
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table(existing_plan=_STORED_PLAN)
        result = pm_plans.list_plans(_ADMIN_CLAIMS, _FLEET_A, table)
        status, body = _decode(result)
        assert status == 200

    def test_missing_fleet_id_is_400(self):
        """fleetId is required for ALL callers on list_plans (§ 2.2 table)."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        table = _make_ddb_table()
        result = pm_plans.list_plans(_ADMIN_CLAIMS, None, table)
        status, _ = _decode(result)
        assert status == 400

    def test_vehicle_id_filter_returns_only_matching_plans(self):
        """Supplying vehicleId filters to plans applying to that vehicle."""
        from services.fleet_intelligence import pm_plans  # noqa: PLC0415

        single_veh_plan = _single_vehicle(_STORED_PLAN, _VEHICLE_ID, planId="plan-for-veh-001")
        fleet_wide_plan = {
            **_STORED_PLAN,
            "planId": "plan-fleet-wide",
            "taskCode": "BRAKE_INSPECTION",
        }
        table = MagicMock()
        table.query.return_value = {"Items": [single_veh_plan, fleet_wide_plan]}
        table.get_item.return_value = {}

        result = pm_plans.list_plans(
            _OPERATOR_A_CLAIMS, _FLEET_A, table, vehicle_id=_VEHICLE_ID
        )
        status, body = _decode(result)
        assert status == 200
        plan_ids = {p["planId"] for p in body.get("data", [])}
        assert "plan-for-veh-001" in plan_ids, (
            "single-vehicle plan for the requested vehicleId must appear"
        )
