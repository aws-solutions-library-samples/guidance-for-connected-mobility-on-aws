"""Tests for the Stage D fault-grounding form and its RTS integration.

Cases covered (spec D9, group7-notes G7-D7, G7-D8):
 1  fault form 201 — stored row correct (reason fault, sorted codes, no campaignId,
    approverSub = token sub)
 2  both campaignId and faultCodes → 400, no write
 3  bad faultCodes validation (lowercase, 11 codes, duplicate, empty, non-list) → 400
 4  same body replay → 200; different codes → 409
 5  open fault grounding on same vehicle: overlapping code → 409 already_grounded;
    non-overlapping → 201
 6  other fleet's operator → 403, no write
 7  RTS: repair dated after lastSeen → 200, update_item called
 8  RTS: repairRef null → 409 fault_not_repaired, exact message for P0AA6
 9  RTS: repairedOn before lastSeen → 409
10  RTS: stale health view → 409 health_cache_unavailable
11  RTS: code not in health view → 409
12  RTS: recall-only grounding with stale health view → 200, _health_views never called
13  RTS: recall + fault grounding; fault rule still refuses
14  RTS: return_to_service(..., fault_check_fn=None) on fault row → 409
15  GET /vehicles/{vin}/recalls: fault grounding lists reason fault + fault_codes
"""
from __future__ import annotations

import datetime
import json
from unittest.mock import MagicMock, patch, call

import pytest

from services.fleet_intelligence.tests.test_groundings_routes import (
    _fake_vehicles_vin_query,
)
from services.fleet_intelligence.tests.test_groundings import (
    _FLEET_ID,
    _OTHER_FLEET_ID,
    _VEHICLE_ID,
    _VIN,
    _FINDING_ID,
    _ACTION_ID,
    _APPROVER_SUB,
    _OPERATOR_CLAIMS,
    _OPERATOR_OTHER_FLEET_CLAIMS,
    _COMPUTED_AT,
    _NOW,
    _fake_groundings_table,
    _fake_vehicles_table,
    _make_table_side_effect,
    _event,
    _rts_event,
    _fake_recall_cache,
    _clock_ctx,
    _OPEN_GROUNDING,
    _import_handler,
)

# ---------------------------------------------------------------------------
# Constants specific to fault-form tests
# ---------------------------------------------------------------------------
_FAULT_CODE_A = "P0AA6"
_FAULT_CODE_B = "C0035"
_FAULT_CODES = [_FAULT_CODE_A, _FAULT_CODE_B]
_FAULT_ACTION_ID = "FAULT-ACTION-001"
_GROUNDINGS_PATH = "/api/v1/fleet-intelligence/groundings"
_RECALLS_VIN_PATH = "/api/v1/fleet-intelligence/vehicles/{vin}/recalls"
_GT = "cms-staging-storage-vehicle-groundings"
_VT = "cms-staging-storage-vehicles"

# Health view that classifies P0AA6 as repaired (repairedOn after lastSeen)
_REPAIR_DATE = "2026-10-05"
_LAST_SEEN_OLD = "2026-10-01"

def _fresh_health_view(repaired: bool = True, repaired_before_seen: bool = False) -> dict:
    """Minimal faults view that fault_repair_blockers will treat as FRESH."""
    repair_ref = "WO-12345" if repaired else None
    if repaired_before_seen:
        repaired_on = "2026-09-28"  # strictly before _LAST_SEEN_OLD
    elif repaired:
        repaired_on = _REPAIR_DATE
    else:
        repaired_on = None
    return {
        "computed_at": _COMPUTED_AT,
        "generation": "g7",
        "items": [
            {
                "vin": _VIN,
                "code": _FAULT_CODE_A,
                "lastSeen": _LAST_SEEN_OLD,
                "dataAsOf": _REPAIR_DATE,
                "repairRef": repair_ref,
                "repairedOn": repaired_on,
            }
        ],
    }



# ---------------------------------------------------------------------------
# Fault event builders
# ---------------------------------------------------------------------------

def _fault_event(fault_codes=None, extra_body=None, claims=None):
    """POST /groundings with faultCodes form.

    Includes vehicleId so resolve_vehicle takes the get_item path
    (avoids vin-index infinite pagination with the plain vehicles fake).
    """
    body = {
        "vehicleId": _VEHICLE_ID,
        "vin": _VIN,
        "faultCodes": fault_codes if fault_codes is not None else _FAULT_CODES,
        "findingId": _FINDING_ID,
        "actionId": _FAULT_ACTION_ID,
    }
    if extra_body:
        body.update(extra_body)
    return _event("POST", _GROUNDINGS_PATH, claims=claims or _OPERATOR_CLAIMS, body=body)


def _fault_rts_event(claims=None):
    return _event(
        "POST",
        "/api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service",
        claims=claims or _OPERATOR_CLAIMS,
        body={"vehicleId": _VEHICLE_ID},
        path_params={"vehicleId": _VEHICLE_ID},
    )


def _fake_vehicles_and_groundings(existing_item=None):
    gfake = _fake_groundings_table(existing_item=existing_item)
    vfake = _fake_vehicles_table()
    return gfake, vfake


def _table_se(gfake, vfake):
    return _make_table_side_effect(gfake, vfake)


# ---------------------------------------------------------------------------
# 1 — fault form 201: stored row shape
# ---------------------------------------------------------------------------

class TestFaultForm201:

    def test_fault_form_creates_row_with_correct_shape(self, monkeypatch):
        """201; row has reason=fault, sorted codes, no campaignId, approverSub=sub."""
        handler = _import_handler()
        gfake, vfake = _fake_vehicles_and_groundings()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "cms-staging-storage-vehicle-groundings")
        monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-staging-storage-vehicles")
        event = _fault_event(fault_codes=["C0035", "P0AA6"])  # unsorted input

        with patch.object(handler, "_table", side_effect=_table_se(gfake, vfake)):
            resp = handler.handler(event, None)

        assert resp["statusCode"] == 201, f"Expected 201; got {resp['statusCode']} {resp.get('body')}"
        body = json.loads(resp["body"])
        assert body.get("reason") == "fault", "Stored row must have reason=fault"
        assert "campaignId" not in body, "Fault row must not carry campaignId"
        assert body.get("faultCodes") == ["C0035", "P0AA6"], "Codes must be sorted"
        assert body.get("approverSub") == _APPROVER_SUB, "approverSub must equal token sub"
        stored = gfake._store.get((_VEHICLE_ID, _FAULT_ACTION_ID))
        assert stored is not None
        assert stored.get("reason") == "fault"
        assert stored.get("faultCodes") == ["C0035", "P0AA6"]
        assert "campaignId" not in stored



# ---------------------------------------------------------------------------
# 2 — both campaignId and faultCodes → 400, no write
# ---------------------------------------------------------------------------

class TestMutualExclusion:

    def test_fault_only_succeeds(self, monkeypatch):
        """Control: faultCodes without campaignId → 201."""
        handler = _import_handler()
        gfake, vfake = _fake_vehicles_and_groundings()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        with patch.object(handler, "_table", side_effect=_table_se(gfake, vfake)):
            resp = handler.handler(_fault_event(), None)
        assert resp["statusCode"] == 201

    def test_both_campaign_and_fault_codes_is_400(self, monkeypatch):
        """campaignId and faultCodes together must be 400 with no write."""
        handler = _import_handler()
        gfake, vfake = _fake_vehicles_and_groundings()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        event = _fault_event(extra_body={"campaignId": "MRD-2026-002"})
        with patch.object(handler, "_table", side_effect=_table_se(gfake, vfake)):
            resp = handler.handler(event, None)
        assert resp["statusCode"] == 400
        assert not gfake.put_item.called, "put_item must not be called"


# ---------------------------------------------------------------------------
# 3 — bad faultCodes validation
# ---------------------------------------------------------------------------

class TestFaultCodesValidation:

    def _check_400(self, monkeypatch, fault_codes):
        handler = _import_handler()
        gfake, vfake = _fake_vehicles_and_groundings()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        event = _fault_event(fault_codes=fault_codes)
        with patch.object(handler, "_table", side_effect=_table_se(gfake, vfake)):
            resp = handler.handler(event, None)
        assert resp["statusCode"] == 400, (
            f"Expected 400 for faultCodes={fault_codes!r}; got {resp['statusCode']}"
        )
        assert not gfake.put_item.called

    def test_control_valid_code(self, monkeypatch):
        """Control: one valid code → 201."""
        handler = _import_handler()
        gfake, vfake = _fake_vehicles_and_groundings()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        with patch.object(handler, "_table", side_effect=_table_se(gfake, vfake)):
            resp = handler.handler(_fault_event(fault_codes=["P0AA6"]), None)
        assert resp["statusCode"] == 201

    def test_lowercase_code_rejected(self, monkeypatch):
        self._check_400(monkeypatch, ["p0aa6"])

    def test_eleven_codes_rejected(self, monkeypatch):
        self._check_400(monkeypatch, [f"P{i:04d}" for i in range(11)])

    def test_duplicate_codes_rejected(self, monkeypatch):
        self._check_400(monkeypatch, ["P0AA6", "P0AA6"])

    def test_empty_list_rejected(self, monkeypatch):
        self._check_400(monkeypatch, [])

    def test_non_list_rejected(self, monkeypatch):
        self._check_400(monkeypatch, "P0AA6")



# ---------------------------------------------------------------------------
# 4 — replay same body → 200; different codes → 409
# ---------------------------------------------------------------------------

_EXISTING_FAULT_ROW = {
    "vehicleId": _VEHICLE_ID,
    "actionId": _FAULT_ACTION_ID,
    "vin": _VIN,
    "fleetId": _FLEET_ID,
    "reason": "fault",
    "faultCodes": sorted(_FAULT_CODES),
    "findingId": _FINDING_ID,
    "approverSub": _APPROVER_SUB,
    "groundedAt": "2026-10-05T09:00:00+00:00",
    "openFleetId": _FLEET_ID,
}


class TestFaultReplay:

    def test_same_body_replay_200(self, monkeypatch):
        """Replay of identical fault body on same actionId → 200."""
        handler = _import_handler()
        gfake, vfake = _fake_vehicles_and_groundings(existing_item=_EXISTING_FAULT_ROW)
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        with patch.object(handler, "_table", side_effect=_table_se(gfake, vfake)):
            resp = handler.handler(_fault_event(fault_codes=_FAULT_CODES), None)
        assert resp["statusCode"] == 200, f"Replay must be 200; got {resp['statusCode']} {resp.get('body')}"

    def test_different_codes_same_action_id_409(self, monkeypatch):
        """Same actionId but different faultCodes → 409."""
        handler = _import_handler()
        gfake, vfake = _fake_vehicles_and_groundings(existing_item=_EXISTING_FAULT_ROW)
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        with patch.object(handler, "_table", side_effect=_table_se(gfake, vfake)):
            resp = handler.handler(_fault_event(fault_codes=["U0100"]), None)
        assert resp["statusCode"] == 409, f"Different codes must be 409; got {resp['statusCode']}"


# ---------------------------------------------------------------------------
# 5 — overlapping open fault grounding on same vehicle
# ---------------------------------------------------------------------------

class TestAlreadyGrounded:

    def _other_open_fault(self, codes):
        return {
            "vehicleId": _VEHICLE_ID,
            "actionId": "OTHER-ACTION-999",
            "vin": _VIN,
            "fleetId": _FLEET_ID,
            "reason": "fault",
            "faultCodes": sorted(codes),
            "findingId": "OTHER-FINDING",
            "approverSub": _APPROVER_SUB,
            "groundedAt": "2026-10-05T08:00:00+00:00",
            "openFleetId": _FLEET_ID,
        }

    def test_overlapping_code_409_already_grounded(self, monkeypatch):
        """Another open fault grounding with an overlapping code → 409 already_grounded."""
        handler = _import_handler()
        gfake, vfake = _fake_vehicles_and_groundings(existing_item=self._other_open_fault([_FAULT_CODE_A]))
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        with patch.object(handler, "_table", side_effect=_table_se(gfake, vfake)):
            resp = handler.handler(_fault_event(fault_codes=[_FAULT_CODE_A]), None)
        assert resp["statusCode"] == 409
        body = json.loads(resp["body"])
        assert body.get("reason") == "already_grounded"

    def test_non_overlapping_code_201(self, monkeypatch):
        """Another open fault grounding with NON-overlapping codes → 201."""
        handler = _import_handler()
        gfake, vfake = _fake_vehicles_and_groundings(existing_item=self._other_open_fault(["U0100"]))
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        with patch.object(handler, "_table", side_effect=_table_se(gfake, vfake)):
            resp = handler.handler(_fault_event(fault_codes=[_FAULT_CODE_A]), None)
        assert resp["statusCode"] == 201, f"Non-overlapping codes must succeed; got {resp['statusCode']} {resp.get('body')}"



# ---------------------------------------------------------------------------
# 6 — other fleet's operator → 403, no write
# ---------------------------------------------------------------------------

class TestFaultFormFleetAuth:

    def test_own_fleet_operator_succeeds(self, monkeypatch):
        """Control: operator in the vehicle's fleet → 201."""
        handler = _import_handler()
        gfake, vfake = _fake_vehicles_and_groundings()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        with patch.object(handler, "_table", side_effect=_table_se(gfake, vfake)):
            resp = handler.handler(_fault_event(), None)
        assert resp["statusCode"] == 201

    def test_other_fleet_operator_403_no_write(self, monkeypatch):
        """Operator from a different fleet → 403; put_item must not be called."""
        handler = _import_handler()
        gfake, vfake = _fake_vehicles_and_groundings()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        event = _event("POST", _GROUNDINGS_PATH, claims=_OPERATOR_OTHER_FLEET_CLAIMS,
                       body={
                           "vehicleId": _VEHICLE_ID,
                           "vin": _VIN,
                           "faultCodes": [_FAULT_CODE_A],
                           "findingId": _FINDING_ID,
                           "actionId": _FAULT_ACTION_ID,
                       })
        with patch.object(handler, "_table", side_effect=_table_se(gfake, vfake)):
            resp = handler.handler(event, None)
        assert resp["statusCode"] == 403
        assert not gfake.put_item.called


# ---------------------------------------------------------------------------
# 7-11 — RTS with fault groundings: health view interaction
# ---------------------------------------------------------------------------

_OPEN_FAULT_GROUNDING = {
    **_OPEN_GROUNDING,
    "actionId": _FAULT_ACTION_ID,
    "reason": "fault",
    "faultCodes": [_FAULT_CODE_A],
    "openFleetId": _FLEET_ID,
}
# Remove campaignId so it's purely a fault grounding
_OPEN_FAULT_GROUNDING = {k: v for k, v in _OPEN_FAULT_GROUNDING.items() if k != "campaignId"}


class TestRtsFaultGrounding:
    """Cases 7-11: RTS with fault groundings and various health-view states."""

    def _rts(self, monkeypatch, gfake, vfake, health_view_result=None, health_view_raises=None):
        """Drive RTS via handler with patched deps. Returns resp."""
        import services.fleet_intelligence.health_source as hs
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        _clock_ctx(monkeypatch)
        # Also pin health_source clock so classify_cache sees the view as FRESH
        monkeypatch.setattr(hs, "_utcnow", lambda: _NOW, raising=False)

        def _fake_health_views(*args, **kwargs):
            if health_view_raises is not None:
                raise health_view_raises
            return health_view_result, None

        event = _fault_rts_event()
        with patch.object(handler, "_table", side_effect=_table_se(gfake, vfake)), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value=_fake_recall_cache(), create=True), \
             patch("services.fleet_intelligence.recall_source.blocking_recalls",
                   return_value=[], create=True), \
             patch("services.fleet_intelligence.index._health_views",
                   side_effect=_fake_health_views, create=True):
            resp = handler.handler(event, None)
        return resp, gfake

    def test_case7_repair_after_last_seen_200(self, monkeypatch):
        """Case 7: repairedOn >= lastSeen → 200, update_item called."""
        gfake, vfake = _fake_vehicles_and_groundings(existing_item=_OPEN_FAULT_GROUNDING)
        view = _fresh_health_view(repaired=True)
        resp, gfake = self._rts(monkeypatch, gfake, vfake, health_view_result=view)
        assert resp["statusCode"] == 200, f"Repaired fault must allow RTS; got {resp['statusCode']} {resp.get('body')}"
        assert gfake.update_item.called, "update_item must be called on successful RTS"


    def test_case8_cleared_null_repair_ref_409(self, monkeypatch):
        """Case 8: repairRef null → 409 fault_not_repaired, exact message."""
        gfake, vfake = _fake_vehicles_and_groundings(existing_item=_OPEN_FAULT_GROUNDING)
        view = _fresh_health_view(repaired=False)
        resp, gfake = self._rts(monkeypatch, gfake, vfake, health_view_result=view)
        assert resp["statusCode"] == 409
        body = json.loads(resp["body"])
        assert body.get("reason") == "fault_not_repaired"
        assert body.get("message") == f"No repair is recorded for {_FAULT_CODE_A} yet.", (
            f"Exact message mismatch: {body.get('message')!r}"
        )
        assert not gfake.update_item.called

    def test_case9_repaired_before_last_seen_409(self, monkeypatch):
        """Case 9: repairedOn < lastSeen → 409 fault_not_repaired."""
        gfake, vfake = _fake_vehicles_and_groundings(existing_item=_OPEN_FAULT_GROUNDING)
        view = _fresh_health_view(repaired=True, repaired_before_seen=True)
        resp, gfake = self._rts(monkeypatch, gfake, vfake, health_view_result=view)
        assert resp["statusCode"] == 409
        body = json.loads(resp["body"])
        assert body.get("reason") == "fault_not_repaired"
        assert not gfake.update_item.called

    def test_case10_stale_health_view_409(self, monkeypatch):
        """Case 10: _health_views raises ViewUnavailable → 409 health_cache_unavailable."""
        from services.fleet_intelligence import lifecycle_cache
        gfake, vfake = _fake_vehicles_and_groundings(existing_item=_OPEN_FAULT_GROUNDING)
        exc = lifecycle_cache.ViewUnavailable(lifecycle_cache.REASON_STALE)
        resp, gfake = self._rts(monkeypatch, gfake, vfake, health_view_raises=exc)
        assert resp["statusCode"] == 409
        body = json.loads(resp["body"])
        assert body.get("reason") == "health_cache_unavailable"
        assert not gfake.update_item.called

    def test_case11_code_not_in_view_409(self, monkeypatch):
        """Case 11: code not present in view items → 409 fault_not_repaired."""
        gfake, vfake = _fake_vehicles_and_groundings(existing_item=_OPEN_FAULT_GROUNDING)
        # View has items but no row for _FAULT_CODE_A
        view = {
            "computed_at": _COMPUTED_AT,
            "generation": "g7",
            "items": [
                {"vin": _VIN, "code": "U0100", "lastSeen": _LAST_SEEN_OLD,
                 "dataAsOf": _REPAIR_DATE, "repairRef": "WO-x", "repairedOn": _REPAIR_DATE},
            ],
        }
        resp, gfake = self._rts(monkeypatch, gfake, vfake, health_view_result=view)
        assert resp["statusCode"] == 409
        body = json.loads(resp["body"])
        assert body.get("reason") == "fault_not_repaired"

    def test_rts_reads_vin_own_shard(self, monkeypatch):
        """W6: _health_views called with shard=vin_shard(vin), not hardcoded 0.
        _VIN is shard 6; MA1 mutant hardcodes shard=0 and would make this fail."""
        from services.fleet_intelligence import health_refresh
        import services.fleet_intelligence.health_source as hs
        expected_shard = health_refresh.vin_shard(_VIN)
        assert expected_shard != 0, f"{_VIN!r} must be outside shard 0 for this test to prove MA1"
        view = _fresh_health_view(repaired=True)
        hv_spy = MagicMock(return_value=(view, None))
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        _clock_ctx(monkeypatch)
        monkeypatch.setattr(hs, "_utcnow", lambda: _NOW, raising=False)
        gfake, vfake = _fake_vehicles_and_groundings(existing_item=_OPEN_FAULT_GROUNDING)
        with patch.object(handler, "_table", side_effect=_table_se(gfake, vfake)), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value=_fake_recall_cache(), create=True), \
             patch("services.fleet_intelligence.recall_source.blocking_recalls",
                   return_value=[], create=True), \
             patch("services.fleet_intelligence.index._health_views",
                   hv_spy, create=True):
            resp = handler.handler(_fault_rts_event(), None)
        assert resp["statusCode"] == 200
        _, kw = hv_spy.call_args
        assert kw.get("shard") == expected_shard, (
            f"_health_views must be called with shard={expected_shard} "
            f"(vin_shard({_VIN!r})); got shard={kw.get('shard')!r}"
        )



# ---------------------------------------------------------------------------
# 12 — recall-only grounding: stale view still returns 200, _health_views never called
# ---------------------------------------------------------------------------

class TestRecallOnlyGrounding:

    def test_case12_recall_only_stale_view_200(self, monkeypatch):
        """Case 12: recall-only grounding; _health_views must not be called even if stale."""
        handler = _import_handler()
        recall_grounding = {
            **_OPEN_GROUNDING,
            "actionId": "RECALL-ACTION-001",
            "campaignId": "MRD-2026-002",
            "openFleetId": _FLEET_ID,
        }
        gfake, vfake = _fake_vehicles_and_groundings(existing_item=recall_grounding)
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        _clock_ctx(monkeypatch)

        health_views_mock = MagicMock(side_effect=AssertionError("_health_views must not be called"))
        event = _fault_rts_event()
        with patch.object(handler, "_table", side_effect=_table_se(gfake, vfake)), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value=_fake_recall_cache(), create=True), \
             patch("services.fleet_intelligence.recall_source.blocking_recalls",
                   return_value=[], create=True), \
             patch("services.fleet_intelligence.index._health_views",
                   side_effect=health_views_mock, create=True):
            resp = handler.handler(event, None)

        assert resp["statusCode"] == 200, (
            f"Recall-only grounding with no blocking recalls must allow RTS; "
            f"got {resp['statusCode']} {resp.get('body')}"
        )
        health_views_mock.assert_not_called()

    def test_case13_recall_plus_fault_fault_rule_refuses(self, monkeypatch):
        """Case 13: vehicle has both recall and fault grounding; fault rule still refuses."""
        from services.fleet_intelligence import lifecycle_cache
        handler = _import_handler()
        recall_grounding = {
            **_OPEN_GROUNDING,
            "actionId": "RECALL-ACTION-001",
            "campaignId": "MRD-2026-002",
            "openFleetId": _FLEET_ID,
        }
        gfake = _fake_groundings_table(existing_item=recall_grounding)
        # Add a fault grounding alongside
        gfake._store[(_VEHICLE_ID, _FAULT_ACTION_ID)] = dict(_OPEN_FAULT_GROUNDING)
        vfake = _fake_vehicles_table()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        _clock_ctx(monkeypatch)

        exc = lifecycle_cache.ViewUnavailable(lifecycle_cache.REASON_STALE)
        event = _fault_rts_event()
        with patch.object(handler, "_table", side_effect=_table_se(gfake, vfake)), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value=_fake_recall_cache(), create=True), \
             patch("services.fleet_intelligence.recall_source.blocking_recalls",
                   return_value=[], create=True), \
             patch("services.fleet_intelligence.index._health_views",
                   side_effect=exc, create=True):
            resp = handler.handler(event, None)

        assert resp["statusCode"] == 409
        body = json.loads(resp["body"])
        assert body.get("reason") == "health_cache_unavailable"



# ---------------------------------------------------------------------------
# 14 — groundings.return_to_service(..., fault_check_fn=None) → 409
# ---------------------------------------------------------------------------

class TestReturnToServiceNoFaultFn:

    def test_case14_fault_check_fn_none_refuses(self, monkeypatch):
        """Case 14: fault_check_fn=None on a fault row → 409 health_cache_unavailable."""
        import services.fleet_intelligence.groundings as g
        import services.fleet_intelligence.recall_source as rs

        gfake, vfake = _fake_vehicles_and_groundings(existing_item=_OPEN_FAULT_GROUNDING)
        _clock_ctx(monkeypatch)

        resp = g.return_to_service(
            table_fn=_make_table_side_effect(gfake, vfake),
            groundings_table=_GT,
            vehicle_id=_VEHICLE_ID,
            vin=_VIN,
            fleet_id=_FLEET_ID,
            returner_sub=_APPROVER_SUB,
            recall_cache=_fake_recall_cache(),
            blocking_fn=rs.blocking_recalls,
            fault_check_fn=None,
        )
        assert resp["statusCode"] == 409
        body = json.loads(resp["body"])
        assert body.get("reason") == "health_cache_unavailable", (
            f"fault_check_fn=None must refuse with health_cache_unavailable; got {body.get('reason')!r}"
        )
        assert not gfake.update_item.called

    def test_case14_control_with_check_fn_200(self, monkeypatch):
        """Control: fault_check_fn returning (None, []) allows RTS."""
        import services.fleet_intelligence.groundings as g
        import services.fleet_intelligence.recall_source as rs

        gfake, vfake = _fake_vehicles_and_groundings(existing_item=_OPEN_FAULT_GROUNDING)
        _clock_ctx(monkeypatch)

        resp = g.return_to_service(
            table_fn=_make_table_side_effect(gfake, vfake),
            groundings_table=_GT,
            vehicle_id=_VEHICLE_ID,
            vin=_VIN,
            fleet_id=_FLEET_ID,
            returner_sub=_APPROVER_SUB,
            recall_cache=_fake_recall_cache(),
            blocking_fn=rs.blocking_recalls,
            fault_check_fn=lambda codes: (None, []),
        )
        assert resp["statusCode"] == 200
        assert gfake.update_item.called



# ---------------------------------------------------------------------------
# 15 — GET /vehicles/{vin}/recalls: fault grounding lists reason fault + fault_codes
# ---------------------------------------------------------------------------

class TestRecallsVinFaultGrounding:

    def _recalls_event(self):
        return _event(
            "GET",
            _RECALLS_VIN_PATH,
            claims=_OPERATOR_CLAIMS,
            path_params={"vin": _VIN},
        )

    def _recalls_resp(self, monkeypatch, gfake, vfake=None):
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        _clock_ctx(monkeypatch)
        cache = _fake_recall_cache()
        event = self._recalls_event()
        # The recalls route calls resolve_vehicle with vin-only, so use vin-index fake
        vin_vfake = vfake if vfake is not None else _fake_vehicles_vin_query()
        with patch.object(handler, "_table", side_effect=_table_se(gfake, vin_vfake)), \
             patch("services.fleet_intelligence.index._recall_slice",
                   return_value=cache, create=True), \
             patch("services.fleet_intelligence.recall_source.get_vehicle_recalls",
                   return_value={"available": True, "campaigns": []}, create=True):
            return handler.handler(event, None)

    def test_case15_fault_grounding_appears_with_reason_and_codes(self, monkeypatch):
        """Case 15: fault grounding row on GET /recalls has reason=fault and fault_codes."""
        gfake, _vfake = _fake_vehicles_and_groundings(existing_item=_OPEN_FAULT_GROUNDING)
        resp = self._recalls_resp(monkeypatch, gfake)
        assert resp["statusCode"] == 200, f"Recalls route must succeed; got {resp['statusCode']} {resp.get('body')}"
        body = json.loads(resp["body"])
        grounding = body.get("grounding", {})
        assert grounding.get("grounded") is True
        open_list = grounding.get("open", [])
        assert len(open_list) == 1
        row = open_list[0]
        assert row.get("reason") == "fault", f"reason must be 'fault'; got {row.get('reason')!r}"
        assert row.get("fault_codes") == [_FAULT_CODE_A], (
            f"fault_codes must be [{_FAULT_CODE_A!r}]; got {row.get('fault_codes')!r}"
        )

    def test_case15_recall_grounding_shows_reason_recall(self, monkeypatch):
        """Control: a recall grounding on the same route has reason=recall, fault_codes=[]."""
        recall_row = {
            **_OPEN_GROUNDING,
            "actionId": "RECALL-ACT-001",
            "campaignId": "MRD-2026-002",
            "openFleetId": _FLEET_ID,
        }
        gfake, _vfake = _fake_vehicles_and_groundings(existing_item=recall_row)
        resp = self._recalls_resp(monkeypatch, gfake)
        assert resp["statusCode"] == 200
        body = json.loads(resp["body"])
        grounding = body.get("grounding", {})
        open_list = grounding.get("open", [])
        assert len(open_list) == 1
        row = open_list[0]
        assert row.get("reason") == "recall"
        assert row.get("fault_codes") == []



class TestRtsMalformedFaultGrounding:
    """G7F1.2 (review cycle 1 area A C2): a fault grounding row whose ``faultCodes`` don't
    validate refuses return to service (``health_cache_unavailable``), even with a fresh view in
    which every listed code is repaired, so a corrupt or hand-written row can't lift a grounding."""

    _MALFORMED = {
        "missing": {k: v for k, v in _OPEN_FAULT_GROUNDING.items() if k != "faultCodes"},
        "empty": {**_OPEN_FAULT_GROUNDING, "faultCodes": []},
        "not_a_list": {**_OPEN_FAULT_GROUNDING, "faultCodes": _FAULT_CODE_A},
        "non_string": {**_OPEN_FAULT_GROUNDING, "faultCodes": [123]},
        "lowercase": {**_OPEN_FAULT_GROUNDING, "faultCodes": [_FAULT_CODE_A.lower()]},
    }

    _rts = TestRtsFaultGrounding._rts  # the same handler drive, without re-running its tests

    @pytest.mark.parametrize("shape", sorted(_MALFORMED))
    def test_malformed_fault_codes_refuse(self, monkeypatch, shape):
        gfake, vfake = _fake_vehicles_and_groundings(existing_item=self._MALFORMED[shape])
        resp, gfake = self._rts(monkeypatch, gfake, vfake, health_view_result=_fresh_health_view(repaired=True))
        assert resp["statusCode"] == 409, f"{shape}: got {resp['statusCode']} {resp.get('body')}"
        assert json.loads(resp["body"]).get("reason") == "health_cache_unavailable", shape
        assert not gfake.update_item.called, f"{shape}: a malformed fault grounding must not be closed"

    def test_control_well_formed_repaired_row_returns(self, monkeypatch):
        gfake, vfake = _fake_vehicles_and_groundings(existing_item=_OPEN_FAULT_GROUNDING)
        resp, gfake = self._rts(monkeypatch, gfake, vfake, health_view_result=_fresh_health_view(repaired=True))
        assert resp["statusCode"] == 200, resp.get("body")
        assert gfake.update_item.called


def test_return_to_service_refuses_fault_rows_with_no_codes_even_if_the_check_passes():
    """G7F1.2: the no-codes refusal doesn't rely on ``fault_check_fn`` refusing an empty list."""
    from services.fleet_intelligence import groundings as g

    row = {**_OPEN_FAULT_GROUNDING, "faultCodes": [123]}
    tables = MagicMock()
    with patch.object(g, "open_groundings_for_vehicle", return_value=[row]):
        resp = g.return_to_service(
            lambda _name: tables, _GT, "VEH-001", "VIN-1", "FLT-1", "sub-1", {},
            lambda _vin, _cache: [], fault_check_fn=lambda codes: (None, []),
        )
    assert resp["statusCode"] == 409
    assert json.loads(resp["body"])["reason"] == "health_cache_unavailable"
    tables.update_item.assert_not_called()
