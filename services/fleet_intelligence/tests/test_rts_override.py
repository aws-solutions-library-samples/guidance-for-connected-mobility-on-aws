"""Tests for POST /groundings/{vehicleId}/return-to-service-override (spec D8, task 9.1).

Red phase: every test here fails on the base because the route does not exist yet —
the handler returns 404, never the expected status codes or bodies.

Coverage (each refusal has a must-succeed control leg first):
  - Body format: extra key (including 'sub') → 400 before any read
  - Reason validation: missing, too short (<10), too long (>500), control chars → 400
  - Gate 1  not_grounded              → 409 not_grounded
  - Gate 2  no_fault_grounding        → 409 no_fault_grounding
  - Gate 3a recall_status_unavailable → 409 recall_status_unavailable
  - Gate 3b open_safety_recall        → 409 open_safety_recall
  - Gate 4  health_cache_unavailable  → 409 (stale / empty shard / old dataAsOf)
  - Gate 5  current_stop_driving_fault→ 409 (p0 code, same VIN different code, unknown band/status)
  - 200 path: fault row closed, returnedByKind=operator_override, evidence written
  - 200 path with fault + recall rows: only fault row closed, stillGrounded=True
  - Recalls route grounding.history shape
"""
from __future__ import annotations

import datetime
import json
from unittest.mock import MagicMock, call, patch

import pytest

from services.fleet_intelligence.tests.test_groundings import (
    _COMPUTED_AT,
    _FINDING_ID,
    _FLEET_ID,
    _NOW,
    _OPERATOR_CLAIMS,
    _VEHICLE_ID,
    _VIN,
    _APPROVER_SUB,
    _clock_ctx,
    _event,
    _fake_groundings_table,
    _fake_vehicles_table,
    _import_handler,
    _make_table_side_effect,
)
from services.fleet_intelligence.tests.test_groundings_fault_form import (
    _FAULT_CODE_A,
    _GT,
    _VT,
    _fake_vehicles_and_groundings,
    _table_se,
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------
_OVERRIDE_PATH = (
    "/api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service-override"
)
_RECALLS_PATH = "/api/v1/fleet-intelligence/vehicles/{vin}/recalls"

_VALID_REASON = "fault data regenerated 2026-11-03; no current fault in health view"
_FAULT_CODE_B = "C0035"

# IDs with hex-letter tails (no 12-digit digit run) so commit guard passes.
_FAULT_ACTION_ID = "FAULT-ACT-abc1ef"
_RECALL_ACTION_ID = "RECALL-ACT-def2ab"

_OPEN_FAULT_GROUNDING = {
    "vehicleId": _VEHICLE_ID,
    "actionId": _FAULT_ACTION_ID,
    "vin": _VIN,
    "fleetId": _FLEET_ID,
    "openFleetId": _FLEET_ID,
    "reason": "fault",
    "faultCodes": [_FAULT_CODE_A],
    "findingId": _FINDING_ID,
    "approverSub": _APPROVER_SUB,
    "groundedAt": "2026-10-05T09:00:00+00:00",
}

# A recall (campaign) grounding — has no reason field, only campaignId.
_OPEN_RECALL_GROUNDING = {
    "vehicleId": _VEHICLE_ID,
    "actionId": _RECALL_ACTION_ID,
    "vin": _VIN,
    "fleetId": _FLEET_ID,
    "openFleetId": _FLEET_ID,
    "campaignId": "MRD-2024-001",
    "findingId": "fnd-recall-def2ab",
    "approverSub": _APPROVER_SUB,
    "groundedAt": "2026-10-05T08:00:00+00:00",
}


# ---------------------------------------------------------------------------
# Event builder
# ---------------------------------------------------------------------------

def _override_event(body=None, claims=None, path_params=None):
    if body is None:
        body = {"reason": _VALID_REASON}
    return _event(
        "POST",
        _OVERRIDE_PATH,
        claims=claims or _OPERATOR_CLAIMS,
        body=body,
        path_params=path_params or {"vehicleId": _VEHICLE_ID},
    )


# ---------------------------------------------------------------------------
# Health view fixtures
#
# Use a dynamic computed_at so the 26-h staleness gate is never hit by the
# passage of time, regardless of when the test suite runs.
# ---------------------------------------------------------------------------

def _fresh_now():
    return datetime.datetime.now(datetime.timezone.utc)


def _fresh_view(vin_items=None, shard_items=None):
    """Health view with a computed_at 1 hour ago — always fresh.

    ``shard_items``: items placed in the view regardless of VIN.  Defaults to a
    single non-_VIN row so the view is not empty.
    ``vin_items``: items for _VIN, appended to shard_items.
    ``faultSourceNewest`` is set to today so D9c's liveness gate passes.
    """
    ct = (_fresh_now() - datetime.timedelta(hours=1)).isoformat()
    today = datetime.date.today().isoformat()
    base = shard_items if shard_items is not None else [
        {
            "vin": "OTHER-VIN-NOTVIN1", "code": "P0AA6",
            "severityBand": "attention", "status": "open",
            "dataAsOf": today,
        }
    ]
    items = list(base) + (list(vin_items) if vin_items else [])
    return {"computed_at": ct, "generation": "g7", "items": items,
            "faultSourceNewest": today}


def _fresh_view_no_p0_for_vin():
    """Fresh view; no rows at all for _VIN — gate 5 passes vacuously."""
    return _fresh_view()


def _fresh_view_with_p0(code=_FAULT_CODE_A):
    """Fresh view with an active p0 row for _VIN on ``code`` — gate 5 refuses."""
    return _fresh_view(
        vin_items=[{
            "vin": _VIN, "code": code,
            "severityBand": "p0", "status": "open",
            "dataAsOf": datetime.date.today().isoformat(),
        }]
    )


def _fresh_view_with_unknown_band():
    """Fresh view; a row for _VIN with an unknown severityBand — gate 5 refuses."""
    return _fresh_view(
        vin_items=[{
            "vin": _VIN, "code": _FAULT_CODE_A,
            "severityBand": "critical",   # not one of SEVERITIES
            "status": "open",
            "dataAsOf": datetime.date.today().isoformat(),
        }]
    )


def _fresh_view_with_unknown_status():
    """Fresh view; a row for _VIN with p0 band but an unknown status — gate 5 refuses
    because status is not exactly 'cleared'."""
    return _fresh_view(
        vin_items=[{
            "vin": _VIN, "code": _FAULT_CODE_A,
            "severityBand": "p0",
            "status": "suspect",     # not exactly 'cleared'
            "dataAsOf": datetime.date.today().isoformat(),
        }]
    )


def _stale_view():
    """View whose computed_at is 27 h ago — classify_cache returns stale."""
    ct = (_fresh_now() - datetime.timedelta(hours=27)).isoformat()
    today = datetime.date.today().isoformat()
    return {
        "computed_at": ct,
        "generation": "g7",
        "items": [{"vin": _VIN, "code": _FAULT_CODE_A, "severityBand": "p0",
                   "status": "open", "dataAsOf": today}],
    }


def _empty_shard_view():
    """Fresh view with no items at all — gate 4 refuses."""
    ct = (_fresh_now() - datetime.timedelta(hours=1)).isoformat()
    return {"computed_at": ct, "generation": "g7", "items": []}


def _old_data_as_of_view():
    """Fresh view; _VIN row has a dataAsOf 3 days ago — gate 4 refuses."""
    ct = (_fresh_now() - datetime.timedelta(hours=1)).isoformat()
    old = (datetime.date.today() - datetime.timedelta(days=3)).isoformat()
    return {
        "computed_at": ct,
        "generation": "g7",
        "items": [
            {"vin": "OTHER-VIN-NOTVIN1", "code": "P0AA6",
             "severityBand": "attention", "status": "open",
             "dataAsOf": datetime.date.today().isoformat()},
            {
                "vin": _VIN, "code": _FAULT_CODE_A,
                "severityBand": "p0", "status": "cleared",
                "dataAsOf": old,   # > 1 day old
            },
        ],
    }


# ---------------------------------------------------------------------------
# Groundings table helpers
# ---------------------------------------------------------------------------

def _gfake_fault_only():
    return _fake_groundings_table(existing_item=_OPEN_FAULT_GROUNDING)


def _gfake_fault_and_recall():
    """Table with both a fault grounding and a recall grounding for _VEHICLE_ID."""
    gfake = _fake_groundings_table(existing_item=_OPEN_FAULT_GROUNDING)
    gfake._store[(_VEHICLE_ID, _RECALL_ACTION_ID)] = dict(_OPEN_RECALL_GROUNDING)
    return gfake


def _gfake_recall_only():
    """Table with only a recall grounding (no fault grounding)."""
    return _fake_groundings_table(existing_item=_OPEN_RECALL_GROUNDING)


# ---------------------------------------------------------------------------
# Shared recall source patch helper
# ---------------------------------------------------------------------------

def _recall_patch_no_block():
    """blocking_recalls always returns [] (no blocking recalls)."""
    return patch(
        "services.fleet_intelligence.recall_source.blocking_recalls",
        return_value=[],
        create=True,
    )


def _recall_patch_blocked():
    """blocking_recalls returns a campaign list (open safety recall)."""
    return patch(
        "services.fleet_intelligence.recall_source.blocking_recalls",
        return_value=["MRD-2024-999"],
        create=True,
    )


def _recall_patch_unavailable():
    """blocking_recalls returns None (recall status unavailable)."""
    return patch(
        "services.fleet_intelligence.recall_source.blocking_recalls",
        return_value=None,
        create=True,
    )


# ---------------------------------------------------------------------------
# Helper: run the override through the handler
# ---------------------------------------------------------------------------

def _run(
    monkeypatch,
    gfake,
    vfake,
    health_view,
    *,
    recall_patch=None,
    body=None,
    claims=None,
):
    handler = _import_handler()
    monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
    monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
    if recall_patch is None:
        recall_patch = _recall_patch_no_block()
    event = _override_event(body=body, claims=claims)
    with patch.object(handler, "_table", side_effect=_make_table_side_effect(gfake, vfake)), \
         patch.object(handler, "_load_recall_cache", return_value={}, create=True), \
         patch("services.fleet_intelligence.index._load_recall_cache",
               return_value={}, create=True), \
         patch("services.fleet_intelligence.index._health_views",
               return_value=(health_view, None), create=True), \
         recall_patch:
        return handler.handler(event, None), gfake


# ---------------------------------------------------------------------------
# 1. Body format checks — extra key → 400 before any read
# ---------------------------------------------------------------------------


def _close_call(gfake):
    """The override's close write: the last update_item whose expression sets returnedByKind.
    D9b adds a later overrideBookings write on the same rows, so "the last call" is no longer
    the close (prompt 272)."""
    calls = [c for c in gfake.update_item.call_args_list
             if "returnedByKind" in c[1].get("UpdateExpression", "")]
    assert calls, "no close write (returnedByKind) was made"
    return calls[-1]

class TestBodyFormatChecks:
    """D8: any key other than 'reason' → 400 before any registry read."""

    def _run_body(self, monkeypatch, body, gfake=None, vfake=None):
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        gfake = gfake or _gfake_fault_only()
        vfake = vfake or _fake_vehicles_table()
        event = _override_event(body=body)
        with patch.object(handler, "_table", side_effect=_make_table_side_effect(gfake, vfake)), \
             patch.object(handler, "_load_recall_cache", return_value={}, create=True), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value={}, create=True), \
             patch("services.fleet_intelligence.index._health_views",
                   return_value=(_fresh_view_no_p0_for_vin(), None), create=True), \
             _recall_patch_no_block():
            return handler.handler(event, None), gfake

    def test_valid_body_succeeds(self, monkeypatch):
        """Control: body with only 'reason' and a valid reason string → 200."""
        resp, gfake = self._run_body(monkeypatch, {"reason": _VALID_REASON})
        assert resp["statusCode"] == 200, (
            f"Valid body must succeed; got {resp['statusCode']} {resp.get('body')}"
        )

    def test_extra_key_sub_is_400(self, monkeypatch):
        """Body with 'sub' in addition to 'reason' → 400, nothing written.

        Also pins that the actor is taken from claims, not from the body.
        Mutation 'actor from body': reads sub from body → would write a
        different sub in the row → cannot be caught by a 400 check alone.
        The must-succeed control above uses the claims sub, so a body-sub
        implementation writes the body sub there — tested in
        TestSuccessPath.test_actor_is_claims_sub.
        """
        resp, gfake = self._run_body(
            monkeypatch,
            {"reason": _VALID_REASON, "sub": "attacker-sub"},
        )
        assert resp["statusCode"] == 400, (
            f"Extra key 'sub' must give 400; got {resp['statusCode']} {resp.get('body')}"
        )
        assert not gfake.update_item.called, "update_item must not be called on format error"

    def test_extra_key_actor_is_400(self, monkeypatch):
        """Any key other than 'reason' → 400."""
        resp, gfake = self._run_body(
            monkeypatch,
            {"reason": _VALID_REASON, "actor": "someone"},
        )
        assert resp["statusCode"] == 400, (
            f"Extra key 'actor' must give 400; got {resp['statusCode']}"
        )
        assert not gfake.update_item.called

    def test_missing_reason_is_400(self, monkeypatch):
        """Empty body or no 'reason' key → 400."""
        resp, gfake = self._run_body(monkeypatch, {})
        assert resp["statusCode"] == 400, (
            f"Missing reason must give 400; got {resp['statusCode']}"
        )
        assert not gfake.update_item.called


# ---------------------------------------------------------------------------
# 2. Reason validation
# ---------------------------------------------------------------------------

class TestReasonValidation:
    """D8: reason must be 10-500 chars, no control chars except \\n."""

    def _run_body(self, monkeypatch, body):
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        gfake = _gfake_fault_only()
        vfake = _fake_vehicles_table()
        event = _override_event(body=body)
        with patch.object(handler, "_table", side_effect=_make_table_side_effect(gfake, vfake)), \
             patch.object(handler, "_load_recall_cache", return_value={}, create=True), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value={}, create=True), \
             patch("services.fleet_intelligence.index._health_views",
                   return_value=(_fresh_view_no_p0_for_vin(), None), create=True), \
             _recall_patch_no_block():
            return handler.handler(event, None)

    def test_valid_reason_10_chars_succeeds(self, monkeypatch):
        """Control: exactly 10 characters → 200."""
        resp = self._run_body(monkeypatch, {"reason": "1234567890"})
        assert resp["statusCode"] == 200, f"10-char reason must succeed; got {resp}"

    def test_valid_reason_500_chars_succeeds(self, monkeypatch):
        """Control: exactly 500 characters → 200."""
        resp = self._run_body(monkeypatch, {"reason": "x" * 500})
        assert resp["statusCode"] == 200, f"500-char reason must succeed; got {resp}"

    def test_newline_in_reason_is_allowed(self, monkeypatch):
        """\\n is explicitly permitted; a reason with \\n succeeds."""
        resp = self._run_body(monkeypatch, {"reason": "line one\nline two valid"})
        assert resp["statusCode"] == 200, f"\\n in reason must succeed; got {resp}"

    def test_reason_too_short_is_400(self, monkeypatch):
        """9 characters → 400 (< 10 minimum)."""
        resp = self._run_body(monkeypatch, {"reason": "123456789"})
        assert resp["statusCode"] == 400, f"9-char reason must give 400; got {resp}"

    def test_reason_too_long_is_400(self, monkeypatch):
        """501 characters → 400 (> 500 maximum)."""
        resp = self._run_body(monkeypatch, {"reason": "x" * 501})
        assert resp["statusCode"] == 400, f"501-char reason must give 400; got {resp}"

    def test_control_char_in_reason_is_400(self, monkeypatch):
        """A control character (\\x07 BEL) → 400."""
        resp = self._run_body(monkeypatch, {"reason": "bell char\x07in reason"})
        assert resp["statusCode"] == 400, f"Control char in reason must give 400; got {resp}"

    def test_null_byte_in_reason_is_400(self, monkeypatch):
        """A null byte (\\x00) → 400."""
        resp = self._run_body(monkeypatch, {"reason": "null byte\x00here"})
        assert resp["statusCode"] == 400, f"Null byte in reason must give 400; got {resp}"


# ---------------------------------------------------------------------------
# 3. Gate 1: not_grounded
# ---------------------------------------------------------------------------

class TestGate1NotGrounded:
    """D8 gate 1: no open grounding → 409 not_grounded."""

    def test_open_grounding_present_succeeds(self, monkeypatch):
        """Control: open fault grounding → 200."""
        gfake = _gfake_fault_only()
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(),
                       _fresh_view_no_p0_for_vin())
        assert resp["statusCode"] == 200, (
            f"Control: open grounding must succeed; got {resp['statusCode']} {resp.get('body')}"
        )

    def test_no_open_grounding_is_409(self, monkeypatch):
        """Empty groundings table → 409 not_grounded, nothing written."""
        gfake = _fake_groundings_table()   # empty
        resp, gfake = _run(monkeypatch, gfake, _fake_vehicles_table(),
                           _fresh_view_no_p0_for_vin())
        assert resp["statusCode"] == 409, (
            f"No open grounding must give 409; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "not_grounded", f"reason must be not_grounded; got {body}"
        assert not gfake.update_item.called, "update_item must not be called"


# ---------------------------------------------------------------------------
# 4. Gate 2: no_fault_grounding
# ---------------------------------------------------------------------------

class TestGate2NoFaultGrounding:
    """D8 gate 2: open rows but none are FI fault groundings → 409 no_fault_grounding."""

    def test_fi_fault_grounding_present_succeeds(self, monkeypatch):
        """Control: an FI fault grounding → 200."""
        gfake = _gfake_fault_only()
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(),
                       _fresh_view_no_p0_for_vin())
        assert resp["statusCode"] == 200, (
            f"Control: FI fault grounding must succeed; got {resp['statusCode']} {resp.get('body')}"
        )

    def test_recall_only_grounding_is_409(self, monkeypatch):
        """Open recall grounding (no reason=fault) → 409 no_fault_grounding."""
        gfake = _gfake_recall_only()
        resp, gfake = _run(monkeypatch, gfake, _fake_vehicles_table(),
                           _fresh_view_no_p0_for_vin())
        assert resp["statusCode"] == 409, (
            f"Recall-only grounding must give 409; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "no_fault_grounding", (
            f"reason must be no_fault_grounding; got {body}"
        )
        assert not gfake.update_item.called, "update_item must not be called"

    def test_fault_grounding_wrong_fleet_is_409(self, monkeypatch):
        """Fault grounding whose fleetId differs from registry fleet → 409 no_fault_grounding.

        D8: row fleetId must equal the registry fleet; a row under another fleet
        is never closed.  Mutation 'close every open row' would close it → catches this.
        """
        wrong_fleet_row = {
            **_OPEN_FAULT_GROUNDING,
            "fleetId": "flt-other-fleet-999",
            "openFleetId": "flt-other-fleet-999",
        }
        gfake = _fake_groundings_table(existing_item=wrong_fleet_row)
        resp, gfake = _run(monkeypatch, gfake, _fake_vehicles_table(),
                           _fresh_view_no_p0_for_vin())
        assert resp["statusCode"] == 409, (
            f"Fault grounding from another fleet must give 409; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "no_fault_grounding", (
            f"reason must be no_fault_grounding; got {body}"
        )
        assert not gfake.update_item.called


# ---------------------------------------------------------------------------
# 5. Gate 3: recall checks
# ---------------------------------------------------------------------------

class TestGate3RecallChecks:
    """D8 gate 3: same recall check as return-to-service."""

    def test_no_blocking_recall_succeeds(self, monkeypatch):
        """Control: no blocking recall → 200."""
        gfake = _gfake_fault_only()
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(),
                       _fresh_view_no_p0_for_vin(),
                       recall_patch=_recall_patch_no_block())
        assert resp["statusCode"] == 200, (
            f"Control: no blocking recall must succeed; got {resp['statusCode']} {resp.get('body')}"
        )

    def test_recall_status_unavailable_is_409(self, monkeypatch):
        """blocking_recalls returns None → 409 recall_status_unavailable."""
        gfake = _gfake_fault_only()
        resp, gfake = _run(monkeypatch, gfake, _fake_vehicles_table(),
                           _fresh_view_no_p0_for_vin(),
                           recall_patch=_recall_patch_unavailable())
        assert resp["statusCode"] == 409, (
            f"Unavailable recall status must give 409; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "recall_status_unavailable", (
            f"reason must be recall_status_unavailable; got {body}"
        )
        assert not gfake.update_item.called

    def test_open_safety_recall_is_409(self, monkeypatch):
        """blocking_recalls returns campaign list → 409 open_safety_recall."""
        gfake = _gfake_fault_only()
        resp, gfake = _run(monkeypatch, gfake, _fake_vehicles_table(),
                           _fresh_view_no_p0_for_vin(),
                           recall_patch=_recall_patch_blocked())
        assert resp["statusCode"] == 409, (
            f"Open safety recall must give 409; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "open_safety_recall", (
            f"reason must be open_safety_recall; got {body}"
        )
        assert not gfake.update_item.called


# ---------------------------------------------------------------------------
# 6. Gate 4: health_cache_unavailable
# ---------------------------------------------------------------------------

class TestGate4HealthCacheUnavailable:
    """D8 gate 4: stale view / empty shard / old dataAsOf → 409 health_cache_unavailable."""

    def test_fresh_view_passes_gate4(self, monkeypatch):
        """Control: fresh view with items → gate 4 passes → 200."""
        gfake = _gfake_fault_only()
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(),
                       _fresh_view_no_p0_for_vin())
        assert resp["statusCode"] == 200, (
            f"Control: fresh view must succeed; got {resp['statusCode']} {resp.get('body')}"
        )

    def test_stale_view_is_409(self, monkeypatch):
        """classify_cache returns stale → 409 health_cache_unavailable."""
        gfake = _gfake_fault_only()
        resp, gfake = _run(monkeypatch, gfake, _fake_vehicles_table(),
                           _stale_view())
        assert resp["statusCode"] == 409, (
            f"Stale view must give 409; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "health_cache_unavailable", (
            f"reason must be health_cache_unavailable; got {body}"
        )
        assert not gfake.update_item.called

    def test_empty_shard_is_409(self, monkeypatch):
        """View with no items → 409 health_cache_unavailable (fails closed)."""
        gfake = _gfake_fault_only()
        resp, gfake = _run(monkeypatch, gfake, _fake_vehicles_table(),
                           _empty_shard_view())
        assert resp["statusCode"] == 409, (
            f"Empty shard must give 409; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "health_cache_unavailable", (
            f"reason must be health_cache_unavailable; got {body}"
        )
        assert not gfake.update_item.called

    def test_old_data_as_of_for_vin_is_409(self, monkeypatch):
        """VIN row with dataAsOf > 1 day old → 409 health_cache_unavailable."""
        gfake = _gfake_fault_only()
        resp, gfake = _run(monkeypatch, gfake, _fake_vehicles_table(),
                           _old_data_as_of_view())
        assert resp["statusCode"] == 409, (
            f"Old dataAsOf for VIN must give 409; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "health_cache_unavailable", (
            f"reason must be health_cache_unavailable; got {body}"
        )
        assert not gfake.update_item.called


# ---------------------------------------------------------------------------
# 7. Gate 5: current_stop_driving_fault
# ---------------------------------------------------------------------------

class TestGate5CurrentStopDrivingFault:
    """D8 gate 5: any row for this VIN with p0 (or unknown band) and status != cleared."""

    def test_no_p0_for_vin_succeeds(self, monkeypatch):
        """Control: fresh view with no rows for this VIN → 200."""
        gfake = _gfake_fault_only()
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(),
                       _fresh_view_no_p0_for_vin())
        assert resp["statusCode"] == 200, (
            f"Control: no p0 for VIN must succeed; got {resp['statusCode']} {resp.get('body')}"
        )

    def test_p0_row_for_same_vin_same_code_is_409(self, monkeypatch):
        """Active p0 row for _VIN (same code as grounding) → 409 current_stop_driving_fault."""
        gfake = _gfake_fault_only()
        resp, gfake = _run(monkeypatch, gfake, _fake_vehicles_table(),
                           _fresh_view_with_p0(code=_FAULT_CODE_A))
        assert resp["statusCode"] == 409, (
            f"Active p0 must give 409; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "current_stop_driving_fault", (
            f"reason must be current_stop_driving_fault; got {body}"
        )
        assert _FAULT_CODE_A in body.get("fault_codes", []), (
            f"fault_codes must name the p0 code; got {body}"
        )
        assert not gfake.update_item.called

    def test_p0_row_for_vin_different_code_is_409(self, monkeypatch):
        """Active p0 on a DIFFERENT code for the same VIN → 409.

        The override refuses any current stop-driving fault for the VIN, not
        only the grounded codes.  Mutation 'only check grounded codes' would
        pass this through → caught here.
        """
        gfake = _gfake_fault_only()      # grounded on _FAULT_CODE_A
        resp, gfake = _run(monkeypatch, gfake, _fake_vehicles_table(),
                           _fresh_view_with_p0(code=_FAULT_CODE_B))  # different code
        assert resp["statusCode"] == 409, (
            f"p0 on a different code must give 409; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "current_stop_driving_fault", (
            f"reason must be current_stop_driving_fault; got {body}"
        )
        assert not gfake.update_item.called

    def test_p0_cleared_for_vin_succeeds(self, monkeypatch):
        """A p0 row with status='cleared' for the VIN → 200 (status cleared means no active fault)."""
        view = _fresh_view(
            vin_items=[{
                "vin": _VIN, "code": _FAULT_CODE_A,
                "severityBand": "p0", "status": "cleared",
                "dataAsOf": datetime.date.today().isoformat(),
            }]
        )
        gfake = _gfake_fault_only()
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(), view)
        assert resp["statusCode"] == 200, (
            f"Cleared p0 must succeed; got {resp['statusCode']} {resp.get('body')}"
        )

    def test_unknown_severity_band_for_vin_is_409(self, monkeypatch):
        """Unknown severityBand (not in SEVERITIES) → 409 current_stop_driving_fault.

        D8: 'severityBand is p0 or not one of SEVERITIES' → stop-driving.
        Unknown bands count as stop-driving because we can't know they're safe.
        """
        gfake = _gfake_fault_only()
        resp, gfake = _run(monkeypatch, gfake, _fake_vehicles_table(),
                           _fresh_view_with_unknown_band())
        assert resp["statusCode"] == 409, (
            f"Unknown band must give 409; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "current_stop_driving_fault", (
            f"reason must be current_stop_driving_fault; got {body}"
        )
        assert not gfake.update_item.called

    def test_unknown_status_for_vin_is_409(self, monkeypatch):
        """p0 row with status not exactly 'cleared' (e.g. 'suspect') → 409.

        'status != exactly cleared' means any non-cleared string counts as active.
        """
        gfake = _gfake_fault_only()
        resp, gfake = _run(monkeypatch, gfake, _fake_vehicles_table(),
                           _fresh_view_with_unknown_status())
        assert resp["statusCode"] == 409, (
            f"Unknown status must give 409; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "current_stop_driving_fault", (
            f"reason must be current_stop_driving_fault; got {body}"
        )
        assert not gfake.update_item.called


# ---------------------------------------------------------------------------
# 8. 200 path: fault row closed with correct attributes
# ---------------------------------------------------------------------------

class TestSuccessPath:
    """D8: 200 response and correct attributes written."""

    def test_returns_200_with_returned_at_and_action_ids(self, monkeypatch):
        """200 with returnedAt, returnedActionIds, stillGrounded=False."""
        gfake = _gfake_fault_only()
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(),
                       _fresh_view_no_p0_for_vin())
        assert resp["statusCode"] == 200, (
            f"Success path must return 200; got {resp['statusCode']} {resp.get('body')}"
        )
        body = json.loads(resp["body"])
        assert "returnedAt" in body, f"returnedAt missing; got {body}"
        assert isinstance(body.get("returnedActionIds"), list), (
            f"returnedActionIds must be a list; got {body}"
        )
        assert _FAULT_ACTION_ID in body["returnedActionIds"], (
            f"fault actionId must be in returnedActionIds; got {body}"
        )
        assert body.get("stillGrounded") is False, (
            f"stillGrounded must be False when only fault row; got {body}"
        )

    def test_update_item_called_for_fault_row(self, monkeypatch):
        """update_item must be called exactly once, on the fault grounding key."""
        gfake = _gfake_fault_only()
        resp, gfake = _run(monkeypatch, gfake, _fake_vehicles_table(),
                           _fresh_view_no_p0_for_vin())
        assert resp["statusCode"] == 200, resp
        assert gfake.update_item.called, "update_item must be called"
        call_kwargs = _close_call(gfake)[1]
        key = call_kwargs.get("Key") or {}
        assert key.get("vehicleId") == _VEHICLE_ID
        assert key.get("actionId") == _FAULT_ACTION_ID

    def test_returned_by_kind_is_operator_override(self, monkeypatch):
        """update_item must write returnedByKind = 'operator_override'."""
        gfake = _gfake_fault_only()
        resp, gfake = _run(monkeypatch, gfake, _fake_vehicles_table(),
                           _fresh_view_no_p0_for_vin())
        assert resp["statusCode"] == 200, resp
        call_kwargs = _close_call(gfake)[1]
        attr_vals = call_kwargs.get("ExpressionAttributeValues") or {}
        assert ":kind" in attr_vals, f"':kind' not in ExpressionAttributeValues; got {attr_vals}"
        assert attr_vals[":kind"] == "operator_override", (
            f"returnedByKind must be 'operator_override'; got {attr_vals[':kind']!r}. "
            "Mutation 'kind=operator': writes 'operator' instead → caught here."
        )

    def test_override_reason_written(self, monkeypatch):
        """update_item must write the operator's reason text."""
        gfake = _gfake_fault_only()
        resp, gfake = _run(monkeypatch, gfake, _fake_vehicles_table(),
                           _fresh_view_no_p0_for_vin())
        assert resp["statusCode"] == 200, resp
        call_kwargs = _close_call(gfake)[1]
        attr_vals = call_kwargs.get("ExpressionAttributeValues") or {}
        reason_val = attr_vals.get(":ovr") or attr_vals.get(":override_reason")
        assert reason_val == _VALID_REASON, (
            f"override reason must be written to the row; got attr_vals={attr_vals}"
        )

    def test_return_evidence_written(self, monkeypatch):
        """update_item must write returnEvidence from the health check."""
        gfake = _gfake_fault_only()
        resp, gfake = _run(monkeypatch, gfake, _fake_vehicles_table(),
                           _fresh_view_no_p0_for_vin())
        assert resp["statusCode"] == 200, resp
        call_kwargs = _close_call(gfake)[1]
        attr_vals = call_kwargs.get("ExpressionAttributeValues") or {}
        assert ":evid" in attr_vals, (
            f"returnEvidence (':evid') must be written; attr_vals={attr_vals}"
        )
        evid = attr_vals[":evid"]
        assert isinstance(evid, dict), f"returnEvidence must be a dict; got {evid!r}"

    def test_actor_is_claims_sub(self, monkeypatch):
        """returnedBySub must be the claims sub, not anything from the body.

        Mutation 'actor from body': takes sub from body → writes a different sub.
        The must-succeed control sends body={"reason": _VALID_REASON} so no 'sub'
        in the body; the row must carry the claims sub.
        """
        gfake = _gfake_fault_only()
        resp, gfake = _run(monkeypatch, gfake, _fake_vehicles_table(),
                           _fresh_view_no_p0_for_vin())
        assert resp["statusCode"] == 200, resp
        call_kwargs = _close_call(gfake)[1]
        attr_vals = call_kwargs.get("ExpressionAttributeValues") or {}
        assert attr_vals.get(":sub") == _APPROVER_SUB, (
            f"returnedBySub must equal claims sub {_APPROVER_SUB!r}; got {attr_vals}"
        )

    def test_condition_carries_reason_fault(self, monkeypatch):
        """The update condition must require reason = 'fault' in the row.

        D8: 'condition carries reason = "fault" (so the table itself refuses a
        recall row)'.  Mutation 'no reason condition': drops the condition →
        could close recall rows.
        """
        gfake = _gfake_fault_only()
        resp, gfake = _run(monkeypatch, gfake, _fake_vehicles_table(),
                           _fresh_view_no_p0_for_vin())
        assert resp["statusCode"] == 200, resp
        call_kwargs = _close_call(gfake)[1]
        cond_expr = call_kwargs.get("ConditionExpression")
        assert cond_expr is not None, "ConditionExpression must be present on update_item"
        # Render the boto3 condition the way the client does, then read it back.
        from boto3.dynamodb.conditions import ConditionExpressionBuilder  # noqa: PLC0415
        built = ConditionExpressionBuilder().build_expression(cond_expr)
        names = built.attribute_name_placeholders
        values = built.attribute_value_placeholders
        rendered = built.condition_expression
        for ph, name in names.items():
            rendered = rendered.replace(ph, name)
        for ph, val in values.items():
            rendered = rendered.replace(ph, repr(val))
        assert "reason = 'fault'" in rendered, (
            f"ConditionExpression must require reason = 'fault'; got {rendered!r}. "
            "Mutation 'no reason condition' drops it."
        )
        assert "attribute_not_exists(returnedAt)" in rendered, rendered
        assert "attribute_exists(actionId)" in rendered, rendered
        # security review g9 c1 S4: the open index's fleet is the caller's registry fleet too.
        assert f"openFleetId = {_FLEET_ID!r}" in rendered, rendered


# ---------------------------------------------------------------------------
# 9. Mixed fault + recall row: only fault row closed
# ---------------------------------------------------------------------------

class TestFaultAndRecallMixed:
    """D8: a vehicle with both a fault and a recall grounding.

    The override closes only the fault row; the recall row must not be touched.
    stillGrounded=True because the recall grounding remains.
    """

    def test_only_fault_row_closed(self, monkeypatch):
        """Control leg for the recall-still-open case: both rows present.

        After the override: update_item called for the fault row only, not for
        the recall row.  stillGrounded=True.

        Mutation 'close every open row': calls update_item for both rows →
        update_item.call_count > 1 → caught here.
        """
        gfake = _gfake_fault_and_recall()
        resp, gfake = _run(monkeypatch, gfake, _fake_vehicles_table(),
                           _fresh_view_no_p0_for_vin())
        assert resp["statusCode"] == 200, (
            f"Fault+recall must return 200; got {resp['statusCode']} {resp.get('body')}"
        )
        body = json.loads(resp["body"])
        assert body.get("stillGrounded") is True, (
            f"stillGrounded must be True when recall row remains; got {body}. "
            "Mutation 'close every open row': re-queries and finds nothing → "
            "stillGrounded=False → caught here."
        )
        assert _FAULT_ACTION_ID in body.get("returnedActionIds", []), (
            f"fault actionId must be in returnedActionIds; got {body}"
        )
        assert _RECALL_ACTION_ID not in body.get("returnedActionIds", []), (
            f"recall actionId must NOT be in returnedActionIds; got {body}"
        )
        # update_item called exactly once (for the fault row)
        # Exactly one close write, and no write of any kind (close or the D9b bookings
        # record) touches the recall row's key.
        closes = [c for c in gfake.update_item.call_args_list
                  if "returnedByKind" in c[1].get("UpdateExpression", "")]
        assert len(closes) == 1, (
            f"exactly one close write expected; got {len(closes)}.  Mutation 'close every "
            "open row' makes two → caught here."
        )
        assert all((c[1].get("Key") or {}).get("actionId") == _FAULT_ACTION_ID
                   for c in gfake.update_item.call_args_list), (
            "no write may touch the recall row's key"
        )
        call_kwargs = _close_call(gfake)[1]
        key = call_kwargs.get("Key") or {}
        assert key.get("actionId") == _FAULT_ACTION_ID, (
            f"update_item must target the fault row; got key={key}"
        )

    def test_recall_row_not_in_returned_action_ids(self, monkeypatch):
        """The recall actionId must not appear in returnedActionIds."""
        gfake = _gfake_fault_and_recall()
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(),
                       _fresh_view_no_p0_for_vin())
        assert resp["statusCode"] == 200, resp
        body = json.loads(resp["body"])
        assert _RECALL_ACTION_ID not in body.get("returnedActionIds", [])


# ---------------------------------------------------------------------------
# 10. Recalls route grounding.history
# ---------------------------------------------------------------------------

def _view_unavailable_exc():
    from services.fleet_intelligence import lifecycle_cache  # noqa: PLC0415
    return lifecycle_cache.ViewUnavailable(lifecycle_cache.REASON_NOT_COMPUTED, None)


class TestRecallsGroundingHistory:
    """D8: GET /vehicles/{vin}/recalls grounding field gains a 'history' key.

    Spec: 'the vehicle recalls route's grounding gains history: the vehicle's
    returned groundings, newest first, at most 20, each {action_id, reason,
    fault_codes, campaign_id, grounded_at, returned_at, returned_by_kind,
    override_reason} (override_reason only on override rows; no sub, no name).'
    """

    def _recalls_event(self, vin=_VIN):
        return _event(
            "GET",
            _RECALLS_PATH,
            claims=_OPERATOR_CLAIMS,
            path_params={"vin": vin},
        )

    def _returned_fault_row(self):
        return {
            **_OPEN_FAULT_GROUNDING,
            "returnedAt": "2026-10-06T11:00:00+00:00",
            "returnedBySub": _APPROVER_SUB,
            "returnedByKind": "operator_override",
            "overrideReason": _VALID_REASON,
        }

    def test_grounding_history_present_when_returned_row_exists(self, monkeypatch):
        """GET /recalls must include grounding.history when returned rows exist."""
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        # A table with one returned fault grounding (returnedAt set, no openFleetId).
        returned_row = self._returned_fault_row()
        gfake = _fake_groundings_table(existing_item=returned_row)
        vfake = _fake_vehicles_table()

        from services.fleet_intelligence import groundings as _gnd
        _fake_row = {"vehicleId": _VEHICLE_ID, "fleetId": _FLEET_ID, "vin": _VIN}
        event = self._recalls_event()
        with patch.object(handler, "_table", side_effect=_make_table_side_effect(gfake, vfake)), \
             patch.object(_gnd, "resolve_vehicle", return_value=(_fake_row, None)), \
             patch.object(handler, "_load_recall_cache", return_value={}, create=True), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value=None, create=True), \
             patch("services.fleet_intelligence.index._recall_slice",
                   side_effect=_view_unavailable_exc(), create=True):
            resp = handler.handler(event, None)

        # Even on error, grounding is always attached (existing G6-16 rule).
        # We care that the grounding body carries 'history'.
        body = json.loads(resp.get("body", "{}"))
        grounding = body.get("grounding")
        assert grounding is not None, f"grounding key missing; body={body}"
        assert "history" in grounding, (
            f"grounding.history must be present; grounding={grounding}"
        )

    def test_grounding_history_shape(self, monkeypatch):
        """history items carry the required fields; override_reason present for override rows."""
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        returned_row = self._returned_fault_row()
        gfake = _fake_groundings_table(existing_item=returned_row)
        vfake = _fake_vehicles_table()

        from services.fleet_intelligence import groundings as _gnd, recall_source as _rs
        _fake_row = {"vehicleId": _VEHICLE_ID, "fleetId": _FLEET_ID, "vin": _VIN}
        event = self._recalls_event()
        recall_cache = {
            "computed_at": _COMPUTED_AT,
            "cohort": [{"vin": _VIN}],
            "vehicle_status": [],
            "fleet_summary": [],
            "campaigns": [],
        }
        with patch.object(handler, "_table", side_effect=_make_table_side_effect(gfake, vfake)), \
             patch.object(_gnd, "resolve_vehicle", return_value=(_fake_row, None)), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value=recall_cache, create=True), \
             patch("services.fleet_intelligence.index._recall_slice",
                   return_value=recall_cache, create=True), \
             patch.object(_rs, "get_vehicle_recalls",
                          return_value={"available": True, "recalls": []}):
            resp = handler.handler(event, None)

        assert resp["statusCode"] == 200, f"GET /recalls must return 200; got {resp}"
        body = json.loads(resp["body"])
        grounding = body.get("grounding", {})
        history = grounding.get("history")
        assert isinstance(history, list), f"history must be a list; got {history!r}"
        assert len(history) == 1, f"history must have 1 item; got {history}"
        item = history[0]
        for field in ("action_id", "reason", "fault_codes", "grounded_at", "returned_at",
                      "returned_by_kind"):
            assert field in item, f"history item missing '{field}'; got {item}"
        assert "returned_by_sub" not in item, (
            f"history item must NOT carry returned_by_sub; got {item}"
        )
        assert item.get("override_reason") == _VALID_REASON, (
            f"override_reason must be present on operator_override row; got {item}"
        )
        assert item.get("returned_by_kind") == "operator_override"
        assert item.get("reason") == "fault"
        assert _FAULT_CODE_A in item.get("fault_codes", [])

    def test_grounding_history_absent_no_returned_rows(self, monkeypatch):
        """history is an empty list (or absent) when no returned groundings exist."""
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        # Table has one open grounding (returnedAt absent) — should NOT be in history.
        gfake = _gfake_fault_only()
        vfake = _fake_vehicles_table()

        from services.fleet_intelligence import groundings as _gnd, recall_source as _rs
        _fake_row = {"vehicleId": _VEHICLE_ID, "fleetId": _FLEET_ID, "vin": _VIN}
        event = self._recalls_event()
        recall_cache = {
            "computed_at": _COMPUTED_AT,
            "cohort": [{"vin": _VIN}],
            "vehicle_status": [],
            "fleet_summary": [],
            "campaigns": [],
        }
        with patch.object(handler, "_table", side_effect=_make_table_side_effect(gfake, vfake)), \
             patch.object(_gnd, "resolve_vehicle", return_value=(_fake_row, None)), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value=recall_cache, create=True), \
             patch("services.fleet_intelligence.index._recall_slice",
                   return_value=recall_cache, create=True), \
             patch.object(_rs, "get_vehicle_recalls",
                          return_value={"available": True, "recalls": []}):
            resp = handler.handler(event, None)

        assert resp["statusCode"] == 200, resp
        body = json.loads(resp["body"])
        grounding = body.get("grounding", {})
        history = grounding.get("history", [])
        # Open rows must not appear in history.
        for item in history:
            assert item.get("action_id") != _FAULT_ACTION_ID, (
                f"Open grounding must not appear in history; found {item}"
            )


# ---------------------------------------------------------------------------
# 11. Gaps added by the architect (task 9.1 review of the red file)
# ---------------------------------------------------------------------------

def _vin_rows_view(vin_items, *, shard_data_as_of=None):
    """Fresh view whose other rows carry ``shard_data_as_of`` (default today).

    ``faultSourceNewest`` is always today so D9c's liveness gate passes.
    """
    ct = (_fresh_now() - datetime.timedelta(hours=1)).isoformat()
    day = shard_data_as_of or datetime.date.today().isoformat()
    other = [{"vin": "OTHER-VIN-NOTVIN1", "code": "P0AA6", "severityBand": "soon",
              "status": "open", "dataAsOf": day}]
    return {"computed_at": ct, "generation": "g7", "items": other + list(vin_items),
            "faultSourceNewest": datetime.date.today().isoformat()}


class TestArchitectGaps:

    def test_no_sub_is_403_and_reads_nothing(self, monkeypatch):
        gfake, vfake = _gfake_fault_only(), _fake_vehicles_table()
        claims = {k: v for k, v in _OPERATOR_CLAIMS.items() if k != "sub"}
        resp, _ = _run(monkeypatch, gfake, vfake, _fresh_view_no_p0_for_vin(), claims=claims)
        assert resp["statusCode"] == 403, resp
        assert not gfake.update_item.called and not gfake.query.called

    def test_operator_of_another_fleet_is_403(self, monkeypatch):
        gfake, vfake = _gfake_fault_only(), _fake_vehicles_table()
        claims = {**_OPERATOR_CLAIMS, "cognito:groups": "fleet-operator",
                  "custom:fleetIds": "some-other-fleet"}
        resp, _ = _run(monkeypatch, gfake, vfake, _fresh_view_no_p0_for_vin(), claims=claims)
        assert resp["statusCode"] == 403, resp
        assert not gfake.update_item.called

    def test_fleet_viewer_is_403(self, monkeypatch):
        gfake, vfake = _gfake_fault_only(), _fake_vehicles_table()
        claims = {**_OPERATOR_CLAIMS, "cognito:groups": "fleet-viewer"}
        resp, _ = _run(monkeypatch, gfake, vfake, _fresh_view_no_p0_for_vin(), claims=claims)
        assert resp["statusCode"] == 403, resp
        assert not gfake.update_item.called

    @pytest.mark.parametrize("body", [
        {"reason": _VALID_REASON, "returnedBySub": "attacker-sub"},
        {"reason": "short"},
        ["not", "a", "dict"],
    ])
    def test_format_errors_read_no_table(self, monkeypatch, body):
        gfake, vfake = _gfake_fault_only(), _fake_vehicles_table()
        resp, _ = _run(monkeypatch, gfake, vfake, _fresh_view_no_p0_for_vin(), body=body)
        assert resp["statusCode"] == 400, resp
        assert not vfake.get_item.called and not vfake.query.called
        assert not gfake.query.called and not gfake.update_item.called

    @pytest.mark.parametrize("missing", ["approverSub", "findingId"])
    def test_fault_row_missing_a_field_is_not_closable(self, monkeypatch, missing):
        row = {k: v for k, v in _OPEN_FAULT_GROUNDING.items() if k != missing}
        gfake = _fake_groundings_table(existing_item=row)
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0_for_vin())
        assert resp["statusCode"] == 409, resp
        assert json.loads(resp["body"])["reason"] == "no_fault_grounding"
        assert not gfake.update_item.called

    def test_recall_checked_before_health(self, monkeypatch):
        """Gate order: an open recall answers open_safety_recall even when health would refuse."""
        gfake = _gfake_fault_only()
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_with_p0(),
                       recall_patch=_recall_patch_blocked())
        assert json.loads(resp["body"])["reason"] == "open_safety_recall", resp
        assert not gfake.update_item.called

    def test_old_shard_data_with_no_vin_rows_is_409(self, monkeypatch):
        """No row for the VIN proves nothing when ADP's data is old (the 155 cars' case)."""
        old = (datetime.date.today() - datetime.timedelta(days=3)).isoformat()
        gfake = _gfake_fault_only()
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(),
                       _vin_rows_view([], shard_data_as_of=old))
        assert resp["statusCode"] == 409, resp
        assert json.loads(resp["body"])["reason"] == "health_cache_unavailable"
        assert not gfake.update_item.called
        # control: the same view with today's data returns the car
        gfake2 = _gfake_fault_only()
        resp2, _ = _run(monkeypatch, gfake2, _fake_vehicles_table(), _vin_rows_view([]))
        assert resp2["statusCode"] == 200, resp2

    def test_view_unavailable_is_409(self, monkeypatch):
        from services.fleet_intelligence import lifecycle_cache  # noqa: PLC0415
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        gfake, vfake = _gfake_fault_only(), _fake_vehicles_table()
        with patch.object(handler, "_table", side_effect=_make_table_side_effect(gfake, vfake)), \
             patch.object(handler, "_load_recall_cache", return_value={}), \
             patch.object(handler, "_health_views",
                          side_effect=lifecycle_cache.ViewUnavailable("stale", None)), \
             _recall_patch_no_block():
            resp = handler.handler(_override_event(), None)
        assert resp["statusCode"] == 409, resp
        assert json.loads(resp["body"])["reason"] == "health_cache_unavailable"
        assert not gfake.update_item.called

    def test_open_p0_row_with_a_repair_still_refuses(self, monkeypatch):
        """status open means a live fault: a repairRef doesn't make the override safe."""
        today = datetime.date.today().isoformat()
        view = _vin_rows_view([{"vin": _VIN, "code": "P0B24", "severityBand": "p0", "status": "open",
                                "repairRef": "RO-1", "repairedOn": today, "lastSeen": today,
                                "dataAsOf": today}])
        gfake = _gfake_fault_only()
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(), view)
        body = json.loads(resp["body"])
        assert body["reason"] == "current_stop_driving_fault" and body["fault_codes"] == ["P0B24"]
        assert not gfake.update_item.called

    def test_missing_band_with_open_status_refuses(self, monkeypatch):
        today = datetime.date.today().isoformat()
        view = _vin_rows_view([{"vin": _VIN, "code": "P0C11", "status": "open", "dataAsOf": today}])
        gfake = _gfake_fault_only()
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(), view)
        assert json.loads(resp["body"])["reason"] == "current_stop_driving_fault", resp

    def test_non_p0_open_rows_do_not_refuse(self, monkeypatch):
        """Control: attention/soon/routine open rows are not stop-driving faults."""
        today = datetime.date.today().isoformat()
        view = _vin_rows_view([
            {"vin": _VIN, "code": c, "severityBand": b, "status": "open", "dataAsOf": today}
            for c, b in (("P0A7F", "attention"), ("P1B0F", "soon"), ("U0100", "routine"))])
        resp, _ = _run(monkeypatch, _gfake_fault_only(), _fake_vehicles_table(), view)
        assert resp["statusCode"] == 200, resp

    def test_evidence_is_the_gate_read(self, monkeypatch):
        today = datetime.date.today().isoformat()
        view = _vin_rows_view([{"vin": _VIN, "code": "P0A7F", "severityBand": "attention",
                                "status": "cleared", "dataAsOf": today}])
        gfake = _gfake_fault_only()
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(), view)
        assert resp["statusCode"] == 200, resp
        evid = _close_call(gfake)[1]["ExpressionAttributeValues"][":evid"]
        assert evid["kind"] == "operator_override"
        assert evid["healthComputedAt"] == view["computed_at"]
        assert evid["dataAsOf"] == today
        assert evid["faultCodes"] == [_FAULT_CODE_A]
        assert evid["codeRows"] == {_FAULT_CODE_A: None}

    def test_concurrent_close_is_idempotent(self, monkeypatch):
        from botocore.exceptions import ClientError  # noqa: PLC0415
        gfake = _gfake_fault_only()
        closed = {**_OPEN_FAULT_GROUNDING, "returnedAt": "2026-11-04T12:00:00+00:00"}

        def _ccf(**kwargs):
            gfake._store[(_VEHICLE_ID, _FAULT_ACTION_ID)] = dict(closed)
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        gfake.update_item.side_effect = _ccf
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0_for_vin())
        assert resp["statusCode"] == 200, resp
        assert json.loads(resp["body"])["returnedActionIds"] == []

    def test_return_to_service_route_unchanged_for_a_missing_row(self, monkeypatch):
        """Control: the ordinary route still refuses the same car (missing row = not repaired)."""
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        gfake, vfake = _gfake_fault_only(), _fake_vehicles_table()
        event = _event("POST", "/api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service",
                       claims=_OPERATOR_CLAIMS, body={}, path_params={"vehicleId": _VEHICLE_ID})
        with patch.object(handler, "_table", side_effect=_make_table_side_effect(gfake, vfake)), \
             patch.object(handler, "_load_recall_cache", return_value={}), \
             patch.object(handler, "_health_views", return_value=(_fresh_view_no_p0_for_vin(), None)), \
             _recall_patch_no_block():
            resp = handler.handler(event, None)
        assert json.loads(resp["body"])["reason"] == "fault_not_repaired", resp
        assert not gfake.update_item.called


# ---------------------------------------------------------------------------
# 12. Review cycle 1 (review-g9.md): C2, W1, W2, S1, S2
# ---------------------------------------------------------------------------

_OTHER_SUB = "cognito-sub-returner-9f3e"


class TestReviewCycle1:

    def test_actor_is_the_claims_sub_not_the_approver(self, monkeypatch):
        """C2: the claims sub differs from every fixture approverSub; the row must carry the claims one."""
        assert _OTHER_SUB != _APPROVER_SUB
        gfake = _gfake_fault_only()
        claims = {**_OPERATOR_CLAIMS, "sub": _OTHER_SUB}
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0_for_vin(), claims=claims)
        assert resp["statusCode"] == 200, resp
        assert _close_call(gfake)[1]["ExpressionAttributeValues"][":sub"] == _OTHER_SUB

    def test_recall_only_with_a_blocking_recall_is_no_fault_grounding(self, monkeypatch):
        """W2 gate order: the row filter runs before the recall check."""
        gfake = _gfake_recall_only()
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0_for_vin(),
                       recall_patch=_recall_patch_blocked())
        assert json.loads(resp["body"])["reason"] == "no_fault_grounding", resp
        assert not gfake.update_item.called

    @pytest.mark.parametrize("bad", ["11/03/2026", None, "", "2026-11-3", 20261103])
    def test_unparseable_vin_data_as_of_is_unavailable(self, monkeypatch, bad):
        """W2 freshness: a VIN row whose dataAsOf doesn't parse fails closed."""
        row = {"vin": _VIN, "code": "P0A7F", "severityBand": "attention", "status": "cleared"}
        if bad is not None:
            row["dataAsOf"] = bad
        gfake = _gfake_fault_only()
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(), _vin_rows_view([row]))
        assert json.loads(resp["body"])["reason"] == "health_cache_unavailable", resp
        assert not gfake.update_item.called

    def test_still_grounded_false_after_a_concurrent_close_of_the_only_row(self, monkeypatch):
        """S1: stillGrounded counts only rows the override could not close."""
        from botocore.exceptions import ClientError  # noqa: PLC0415
        gfake = _gfake_fault_only()

        def _ccf(**kwargs):
            gfake._store[(_VEHICLE_ID, _FAULT_ACTION_ID)]["returnedAt"] = "2026-11-04T12:00:00+00:00"
            raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "UpdateItem")
        gfake.update_item.side_effect = _ccf
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0_for_vin())
        assert json.loads(resp["body"])["stillGrounded"] is False, resp

    @pytest.mark.parametrize("reason", [
        "has a\ttab in it", "unit sep\x1f inside", "next line\x85 inside", "   nine ch  ",
        "bidi \u202e override text", "zero\u200bwidth inside", "isolate \u2067 inside", "bom \ufeff inside",
    ])
    def test_reason_edges_are_400(self, monkeypatch, reason):
        """S2: tab, \\x1f, \\x85 are control characters; length is checked after the strip."""
        gfake = _gfake_fault_only()
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0_for_vin(),
                       body={"reason": reason})
        assert resp["statusCode"] == 400, (reason, resp)
        assert not gfake.update_item.called

    def test_padded_reason_is_stored_stripped(self, monkeypatch):
        gfake = _gfake_fault_only()
        resp, _ = _run(monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0_for_vin(),
                       body={"reason": "  " + _VALID_REASON + "\n "})
        assert resp["statusCode"] == 200, resp
        assert _close_call(gfake)[1]["ExpressionAttributeValues"][":ovr"] == _VALID_REASON


def _history_rows():
    rows = []
    for i in range(23):
        rows.append({
            "vehicleId": _VEHICLE_ID, "actionId": f"ACT-H-{i:02d}x", "vin": _VIN, "fleetId": _FLEET_ID,
            "reason": "fault", "faultCodes": [_FAULT_CODE_A], "findingId": f"fnd-h-{i:02d}x",
            "approverSub": _APPROVER_SUB, "groundedAt": f"2026-10-{1 + i:02d}T08:00:00+00:00",
            "returnedAt": f"2026-10-{1 + i:02d}T10:00:00+00:00", "returnedBySub": _OTHER_SUB,
            "returnedByKind": "operator", "overrideReason": "should not be shown on a plain return",
            "returnEvidence": {"kind": "x"},
        })
    rows[22]["returnedByKind"] = "operator_override"
    rows[22]["overrideReason"] = _VALID_REASON
    rows[21] = {"vehicleId": _VEHICLE_ID, "actionId": "ACT-H-RECALLx", "vin": _VIN, "fleetId": _FLEET_ID,
                "campaignId": "MRD-2024-001", "findingId": "fnd-h-recall", "approverSub": _APPROVER_SUB,
                "groundedAt": "2026-10-22T08:00:00+00:00", "returnedAt": "2026-10-22T10:00:00+00:00",
                "returnedBySub": _OTHER_SUB}
    rows.append({**_OPEN_FAULT_GROUNDING})  # open: never in history
    import random  # noqa: PLC0415
    random.Random(7).shuffle(rows)
    return rows


class TestHistoryShape:
    """W1: exact key sets, newest first, at most 20, override_reason only on override rows."""

    def _history(self):
        from services.fleet_intelligence import groundings as _gnd  # noqa: PLC0415
        table = MagicMock()
        table.query.return_value = {"Items": _history_rows()}
        return _gnd.returned_groundings_for_vehicle(lambda _n: table, _GT, _VEHICLE_ID)

    def test_newest_first_and_capped_at_20(self):
        h = self._history()
        assert len(h) == 20
        returned = [e["returned_at"] for e in h]
        assert returned == sorted(returned, reverse=True)
        assert returned[0] == "2026-10-23T10:00:00+00:00"
        assert _FAULT_ACTION_ID not in {e["action_id"] for e in h}

    def test_exact_key_sets(self):
        # Lane 11.6a (fdecf94be): services/fleet_intelligence/groundings.py:620 projects
        # `grounded_by_kind` (nullable) onto every returned-grounding row so the
        # history reader exposes whether a sim-operator or an operator grounded the
        # row (D10f, decider labels).  Every history entry carries the key.
        base = {"action_id", "reason", "fault_codes", "campaign_id", "grounded_at", "returned_at",
                "returned_by_kind", "grounded_by_kind"}
        for e in self._history():
            want = base | ({"override_reason"} if e["returned_by_kind"] == "operator_override" else set())
            assert set(e) == want, e

    def test_override_reason_only_on_override_rows(self):
        h = self._history()
        override = [e for e in h if e["returned_by_kind"] == "operator_override"]
        assert len(override) == 1 and override[0]["override_reason"] == _VALID_REASON
        assert all("override_reason" not in e for e in h if e["returned_by_kind"] != "operator_override")

    def test_recall_row_shape(self):
        recall = [e for e in self._history() if e["action_id"] == "ACT-H-RECALLx"]
        # Lane 11.6a (fdecf94be): grounded_by_kind added to every history row (nullable),
        # so the recall row's shape is pinned explicitly here with grounded_by_kind=None.
        assert recall == [{
            "action_id": "ACT-H-RECALLx", "reason": "recall", "fault_codes": [],
            "campaign_id": "MRD-2024-001", "grounded_at": "2026-10-22T08:00:00+00:00",
            "returned_at": "2026-10-22T10:00:00+00:00", "returned_by_kind": None,
            "grounded_by_kind": None,
        }]

    def test_paging_follows_last_evaluated_key(self):
        from services.fleet_intelligence import groundings as _gnd  # noqa: PLC0415
        rows = _history_rows()
        table = MagicMock()
        table.query.side_effect = [{"Items": rows[:10], "LastEvaluatedKey": {"k": 1}}, {"Items": rows[10:]}]
        h = _gnd.returned_groundings_for_vehicle(lambda _n: table, _GT, _VEHICLE_ID)
        assert len(h) == 20 and table.query.call_count == 2
