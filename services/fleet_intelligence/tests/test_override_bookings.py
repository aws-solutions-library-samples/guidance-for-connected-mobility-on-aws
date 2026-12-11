"""
Red-phase tests for spec 2026-11-02-fi-ground-book-return D9b.

Coverage (each refusal has a must-succeed control first):
  - cancel_unused: DMS 200 all-notified → done; some not-notified → partial;
      DMS failure → failed
  - Override route 200 gains ``bookings`` and writes ``overrideBookings`` to each
      closed row, with ``cancelledBySub`` from claims (never body)
  - DMS failure keeps the car returned (200, bookings.status=failed)
  - Retry route POST .../override-bookings:
      - 409 grounded when any open row (control: no open → proceeds)
      - 409 nothing_to_cancel when no pending override row (control: pending row → proceeds)
      - 409 current_stop_driving_fault, no DMS call (control: no p0 → DMS called)
  - History bookings shape: {status, cancelled: int, kept: [{status, kept_because}]};
      no subs, no ids; absent when overrideBookings absent

These tests MUST FAIL until the D9b implementation (cancel_unused, route wiring,
overrideBookings write, groundings history field) is complete.
"""
from __future__ import annotations

import datetime
import json
from unittest.mock import MagicMock, patch

import pytest

from services.fleet_intelligence import override_bookings
from services.fleet_intelligence.tests.test_groundings import (
    _FLEET_ID,
    _VEHICLE_ID,
    _VIN,
    _APPROVER_SUB,
    _OPERATOR_CLAIMS,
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
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_OVERRIDE_PATH = (
    "/api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service-override"
)
_RETRY_PATH = (
    "/api/v1/fleet-intelligence/groundings/{vehicleId}/override-bookings"
)

_VALID_REASON = "fault data regenerated; no current fault in health view"
_FAULT_CODE_B = "C0035"

_FAULT_ACTION_ID = "FAULT-ACT-abc1ef"
_DMS_ENDPOINT = "https://dms.example.invalid"
_TOKEN = "eyJhbGciOiJSUzI1NiJ9.test"

_OPEN_FAULT_GROUNDING = {
    "vehicleId": _VEHICLE_ID,
    "actionId": _FAULT_ACTION_ID,
    "vin": _VIN,
    "fleetId": _FLEET_ID,
    "openFleetId": _FLEET_ID,
    "reason": "fault",
    "faultCodes": [_FAULT_CODE_A],
    "findingId": "FINDING-ob-001",
    "actionId": _FAULT_ACTION_ID,
    "approverSub": _APPROVER_SUB,
    "groundedAt": "2026-11-04T09:00:00+00:00",
}

_RETURNED_OVERRIDE_ROW = {
    "vehicleId": _VEHICLE_ID,
    "actionId": "FAULT-ACT-ret1ef",
    "vin": _VIN,
    "fleetId": _FLEET_ID,
    "reason": "fault",
    "faultCodes": [_FAULT_CODE_A],
    "findingId": "FINDING-ob-002",
    "approverSub": _APPROVER_SUB,
    "groundedAt": "2026-11-04T09:00:00+00:00",
    "returnedAt": "2026-11-05T10:00:00+00:00",
    "returnedBySub": _APPROVER_SUB,
    "returnedByKind": "operator_override",
    "overrideReason": _VALID_REASON,
}

_DMS_DONE_RESPONSE = {
    "vehicle_vin": _VIN,
    "cancelled": [{"ro_id": "RO-001", "dealer_id": "DLR-1", "avx_action_id": "act-1", "notified": True}],
    "kept": [],
}

_DMS_PARTIAL_RESPONSE = {
    "vehicle_vin": _VIN,
    "cancelled": [
        {"ro_id": "RO-001", "dealer_id": "DLR-1", "avx_action_id": "act-1", "notified": True},
        {"ro_id": "RO-002", "dealer_id": "DLR-1", "avx_action_id": "act-2", "notified": False},
    ],
    "kept": [{"ro_id": "RO-003", "dealer_id": "DLR-1", "avx_action_id": "act-3",
              "status": "InProgress", "kept_because": "work_started"}],
}


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _fresh_view_no_p0():
    ct = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)).isoformat()
    today = datetime.date.today().isoformat()
    return {
        "computed_at": ct,
        "generation": "g7",
        "items": [{"vin": "OTHER-VIN", "code": "P0AA6",
                   "severityBand": "attention", "status": "open", "dataAsOf": today}],
        "faultSourceNewest": today,
    }


def _fresh_view_with_p0(code=_FAULT_CODE_A):
    ct = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)).isoformat()
    today = datetime.date.today().isoformat()
    return {
        "computed_at": ct, "generation": "g7",
        "items": [
            {"vin": "OTHER-VIN", "code": "P0AA6", "severityBand": "attention",
             "status": "open", "dataAsOf": today},
            {"vin": _VIN, "code": code, "severityBand": "p0", "status": "open",
             "dataAsOf": today},
        ],
        "faultSourceNewest": today,
    }


def _fake_opener_success(body: dict):
    import io, urllib.request  # noqa: PLC0415
    raw = json.dumps(body).encode()
    class _Resp:
        status = 200
        def read(self, n): return raw
        def __enter__(self): return self
        def __exit__(self, *a): pass
    def opener(req, timeout=None):
        return _Resp()
    return opener


def _fake_opener_error(status=500):
    import urllib.error  # noqa: PLC0415
    def opener(req, timeout=None):
        raise urllib.error.HTTPError(url="", code=status, msg="err", hdrs=None, fp=None)
    return opener


def _fake_opener_unreachable():
    def opener(req, timeout=None):
        raise OSError("connection refused")
    return opener


def _run_override(
    monkeypatch,
    gfake,
    vfake,
    health_view,
    *,
    body=None,
    claims=None,
    recall_patch=None,
    cancel_result=None,
):
    """Run the override route through the full handler, with DMS mocked."""
    handler = _import_handler()
    monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
    monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
    monkeypatch.setenv("DMS_API_ENDPOINT", _DMS_ENDPOINT)

    if body is None:
        body = {"reason": _VALID_REASON}
    if recall_patch is None:
        recall_patch = patch(
            "services.fleet_intelligence.recall_source.blocking_recalls",
            return_value=[], create=True,
        )
    if cancel_result is None:
        cancel_result = {"status": "done", "cancelled": [], "kept": []}

    ev = _event("POST", _OVERRIDE_PATH,
                claims=claims or _OPERATOR_CLAIMS,
                body=body,
                path_params={"vehicleId": _VEHICLE_ID})
    # Add Authorization header so _bearer_token can extract the token
    ev["headers"] = {"Authorization": _TOKEN}

    with patch.object(handler, "_table", side_effect=_make_table_side_effect(gfake, vfake)), \
         patch.object(handler, "_load_recall_cache", return_value={}, create=True), \
         patch("services.fleet_intelligence.index._load_recall_cache",
               return_value={}, create=True), \
         patch("services.fleet_intelligence.index._health_views",
               return_value=(health_view, None), create=True), \
         patch("services.fleet_intelligence.override_bookings.cancel_unused",
               return_value=cancel_result), \
         recall_patch:
        return handler.handler(ev, None), gfake


def _run_retry(
    monkeypatch,
    gfake,
    vfake,
    health_view,
    *,
    cancel_result=None,
):
    """Run the retry route through the full handler."""
    handler = _import_handler()
    monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
    monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
    monkeypatch.setenv("DMS_API_ENDPOINT", _DMS_ENDPOINT)

    if cancel_result is None:
        cancel_result = {"status": "done", "cancelled": [], "kept": []}

    ev = _event("POST", _RETRY_PATH,
                claims=_OPERATOR_CLAIMS,
                body={},
                path_params={"vehicleId": _VEHICLE_ID})
    ev["headers"] = {"Authorization": _TOKEN}

    dms_calls = []

    def _cancel(*args, **kwargs):
        dms_calls.append((args, kwargs))
        return cancel_result

    with patch.object(handler, "_table", side_effect=_make_table_side_effect(gfake, vfake)), \
         patch.object(handler, "_load_recall_cache", return_value={}, create=True), \
         patch("services.fleet_intelligence.index._load_recall_cache",
               return_value={}, create=True), \
         patch("services.fleet_intelligence.index._health_views",
               return_value=(health_view, None), create=True), \
         patch("services.fleet_intelligence.recall_source.blocking_recalls",
               return_value=[], create=True), \
         patch("services.fleet_intelligence.override_bookings.cancel_unused",
               side_effect=_cancel):
        resp = handler.handler(ev, None)
    return resp, gfake, dms_calls


# ---------------------------------------------------------------------------
# 1. cancel_unused unit tests
# ---------------------------------------------------------------------------

class TestCancelUnused:
    """Unit tests for override_bookings.cancel_unused."""

    def test_dms_200_all_notified_returns_done(self):
        """All cancelled entries notified → status=done."""
        result = override_bookings.cancel_unused(
            _VIN, [_FAULT_CODE_A], _VALID_REASON, _TOKEN, _DMS_ENDPOINT, 8.0,
            opener=_fake_opener_success(_DMS_DONE_RESPONSE),
        )
        assert result["status"] == "done", f"expected done; got {result}"
        assert isinstance(result.get("cancelled"), list)
        assert isinstance(result.get("kept"), list)

    def test_dms_200_some_not_notified_returns_partial(self):
        """Some cancelled entries not notified → status=partial."""
        result = override_bookings.cancel_unused(
            _VIN, [_FAULT_CODE_A], _VALID_REASON, _TOKEN, _DMS_ENDPOINT, 8.0,
            opener=_fake_opener_success(_DMS_PARTIAL_RESPONSE),
        )
        assert result["status"] == "partial", f"expected partial; got {result}"
        assert isinstance(result.get("cancelled"), list)

    def test_dms_http_error_returns_failed(self):
        """DMS returns 500 → status=failed, error=dms_refused, never raises."""
        result = override_bookings.cancel_unused(
            _VIN, [_FAULT_CODE_A], _VALID_REASON, _TOKEN, _DMS_ENDPOINT, 8.0,
            opener=_fake_opener_error(500),
        )
        assert result["status"] == "failed", f"expected failed; got {result}"
        assert "error" in result

    def test_dms_unreachable_returns_failed(self):
        """Network failure → status=failed, error=dms_unreachable, never raises."""
        result = override_bookings.cancel_unused(
            _VIN, [_FAULT_CODE_A], _VALID_REASON, _TOKEN, _DMS_ENDPOINT, 8.0,
            opener=_fake_opener_unreachable(),
        )
        assert result["status"] == "failed", f"expected failed; got {result}"
        assert result.get("error") == "dms_unreachable", result

    def test_not_configured_endpoint_returns_failed(self):
        """Empty or non-https endpoint → status=failed, error=not_configured."""
        result = override_bookings.cancel_unused(
            _VIN, [_FAULT_CODE_A], _VALID_REASON, _TOKEN, "", 8.0,
        )
        assert result["status"] == "failed", f"expected failed; got {result}"
        assert result.get("error") == "not_configured", result

    def test_no_redirect_on_3xx(self):
        """A 3xx response is treated as an error (no redirect followed)."""
        import urllib.error  # noqa: PLC0415
        def _opener(req, timeout=None):
            raise urllib.error.HTTPError(url="", code=301, msg="moved", hdrs=None, fp=None)
        result = override_bookings.cancel_unused(
            _VIN, [_FAULT_CODE_A], _VALID_REASON, _TOKEN, _DMS_ENDPOINT, 8.0,
            opener=_opener,
        )
        assert result["status"] == "failed", f"3xx must not be followed; got {result}"

    def test_bad_dms_response_returns_failed(self):
        """DMS 200 but body is missing 'cancelled' key → dms_bad_answer."""
        result = override_bookings.cancel_unused(
            _VIN, [_FAULT_CODE_A], _VALID_REASON, _TOKEN, _DMS_ENDPOINT, 8.0,
            opener=_fake_opener_success({"vehicle_vin": _VIN}),  # missing cancelled/kept
        )
        assert result["status"] == "failed", f"expected failed; got {result}"
        assert result.get("error") == "dms_bad_answer", result


# ---------------------------------------------------------------------------
# 2. Override route gains bookings (D9b main path)
# ---------------------------------------------------------------------------

class TestOverrideRouteBookings:
    """D9b: override 200 includes bookings; DMS failure keeps the car returned."""

    def test_override_200_includes_bookings_done(self, monkeypatch):
        """Control: successful DMS → 200 with bookings.status=done."""
        gfake = _fake_groundings_table(existing_item=_OPEN_FAULT_GROUNDING)
        resp, _ = _run_override(
            monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0(),
            cancel_result={"status": "done", "cancelled": [], "kept": []},
        )
        assert resp["statusCode"] == 200, (
            f"Override with DMS success must be 200; got {resp['statusCode']} {resp.get('body')}"
        )
        body = json.loads(resp["body"])
        assert "bookings" in body, (
            f"Response must carry 'bookings' after D9b; got keys: {list(body)}"
        )
        assert body["bookings"]["status"] == "done", body["bookings"]

    def test_dms_failure_still_returns_car_200(self, monkeypatch):
        """DMS unreachable → car still returned (200), bookings.status=failed."""
        gfake = _fake_groundings_table(existing_item=_OPEN_FAULT_GROUNDING)
        resp, _ = _run_override(
            monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0(),
            cancel_result={"status": "failed", "error": "dms_unreachable"},
        )
        assert resp["statusCode"] == 200, (
            f"DMS failure must not un-return the car; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert "bookings" in body, "bookings must be in response even on DMS failure"
        assert body["bookings"]["status"] == "failed", body["bookings"]

    def test_override_bookings_written_to_closed_row(self, monkeypatch):
        """After 200, overrideBookings is written to the closed row via update_item."""
        gfake = _fake_groundings_table(existing_item=_OPEN_FAULT_GROUNDING)
        resp, gfake = _run_override(
            monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0(),
            cancel_result={"status": "done", "cancelled": [], "kept": []},
        )
        assert resp["statusCode"] == 200, resp
        # update_item called ≥ 2 times: once for the close (in groundings.override_return_to_service),
        # once (or more) for the overrideBookings write
        update_calls = gfake.update_item.call_args_list
        ob_writes = [
            c for c in update_calls
            if "overrideBookings" in c.kwargs.get("UpdateExpression", "")
            or "overrideBookings" in str(c.kwargs.get("ExpressionAttributeValues", ""))
        ]
        assert len(ob_writes) >= 1, (
            f"overrideBookings must be written after the override; update_item calls: {update_calls}"
        )

    def test_cancelledBySub_from_claims_not_body(self, monkeypatch):
        """overrideBookings.cancelledBySub is the claims sub, never a body field.

        Mutation: reading sub from body would silently write a different sub.
        The body here has no 'sub' — it can only have 'reason'. But if the
        handler wrote a default '' sub or a different claim, this would fail.
        """
        sub = "operator-sub-xyz123"
        claims = {**_OPERATOR_CLAIMS, "sub": sub}
        gfake = _fake_groundings_table(existing_item=_OPEN_FAULT_GROUNDING)
        resp, gfake = _run_override(
            monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0(),
            claims=claims,
            cancel_result={"status": "done", "cancelled": [], "kept": []},
        )
        assert resp["statusCode"] == 200, resp
        update_calls = gfake.update_item.call_args_list
        ob_writes = [
            c for c in update_calls
            if "overrideBookings" in c.kwargs.get("UpdateExpression", "")
            or "overrideBookings" in str(c.kwargs.get("ExpressionAttributeValues", ""))
        ]
        assert ob_writes, "overrideBookings update_item call expected"
        stored = ob_writes[0].kwargs["ExpressionAttributeValues"][":bk"]
        assert stored.get("cancelledBySub") == sub, (
            f"cancelledBySub must equal the claims sub '{sub}'; got '{stored.get('cancelledBySub')}'"
        )


# ---------------------------------------------------------------------------
# 3. Retry route refusals
# ---------------------------------------------------------------------------

class TestRetryRouteRefusals:
    """D9b retry route POST .../override-bookings: grounded, nothing_to_cancel, health gate."""

    def _gfake_pending_no_open(self):
        """Table with a returned override row (no overrideBookings) but no open row."""
        gfake = _fake_groundings_table()
        # Store a returned override row without overrideBookings
        row = dict(_RETURNED_OVERRIDE_ROW)
        gfake._store[(_VEHICLE_ID, row["actionId"])] = row
        return gfake

    def _gfake_pending_with_open(self):
        """Table with both a returned override row AND an open grounding."""
        gfake = self._gfake_pending_no_open()
        gfake._store[(_VEHICLE_ID, _FAULT_ACTION_ID)] = dict(_OPEN_FAULT_GROUNDING)
        return gfake

    def _gfake_no_pending_rows(self):
        """Table with no returned rows (empty)."""
        return _fake_groundings_table()

    # -- 3a. Control: pending row with no open grounding → reaches DMS -----

    def test_control_pending_row_no_open_calls_dms(self, monkeypatch):
        """Control: pending override row, no open grounding → DMS is called."""
        gfake = self._gfake_pending_no_open()
        resp, _, dms_calls = _run_retry(
            monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0(),
        )
        assert resp["statusCode"] == 200, (
            f"Control: pending row must reach DMS and return 200; got {resp['statusCode']} {resp.get('body')}"
        )
        assert len(dms_calls) >= 1, "DMS must be called when there are pending rows"

    # -- 3b. 409 grounded ------------------------------------------------

    def test_grounded_409_if_open_grounding_exists(self, monkeypatch):
        """Any open grounding → 409 grounded; DMS must not be called."""
        gfake = self._gfake_pending_with_open()
        resp, _, dms_calls = _run_retry(
            monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0(),
        )
        assert resp["statusCode"] == 409, (
            f"Open grounding must give 409 grounded; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "grounded", f"reason must be grounded; got {body}"
        assert len(dms_calls) == 0, f"DMS must not be called on grounded refusal; got {dms_calls}"

    # -- 3c. 409 nothing_to_cancel ----------------------------------------

    def test_nothing_to_cancel_409_when_no_pending_rows(self, monkeypatch):
        """No returned override rows → 409 nothing_to_cancel; DMS must not be called."""
        gfake = self._gfake_no_pending_rows()
        resp, _, dms_calls = _run_retry(
            monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0(),
        )
        assert resp["statusCode"] == 409, (
            f"No pending rows must give 409 nothing_to_cancel; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "nothing_to_cancel", (
            f"reason must be nothing_to_cancel; got {body}"
        )
        assert len(dms_calls) == 0, f"DMS must not be called; got {dms_calls}"

    def test_nothing_to_cancel_when_all_bookings_done(self, monkeypatch):
        """All returned override rows have overrideBookings.status=done → 409 nothing_to_cancel."""
        gfake = _fake_groundings_table()
        done_row = dict(_RETURNED_OVERRIDE_ROW)
        done_row["overrideBookings"] = {
            "status": "done", "cancelled": [], "kept": [],
            "checkedAt": "2026-11-05T11:00:00+00:00", "cancelledBySub": _APPROVER_SUB,
        }
        gfake._store[(_VEHICLE_ID, done_row["actionId"])] = done_row
        resp, _, dms_calls = _run_retry(
            monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0(),
        )
        assert resp["statusCode"] == 409, (
            f"All bookings done must give 409 nothing_to_cancel; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "nothing_to_cancel", body
        assert len(dms_calls) == 0

    # -- 3d. Health gate: stop-driving fault keeps the booking -------------

    def test_control_no_p0_dms_called(self, monkeypatch):
        """Control: pending row, no p0 → DMS is called."""
        gfake = self._gfake_pending_no_open()
        resp, _, dms_calls = _run_retry(
            monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0(),
        )
        assert resp["statusCode"] == 200, (
            f"Control (no p0) must be 200; got {resp['statusCode']} {resp.get('body')}"
        )
        assert len(dms_calls) >= 1, "DMS must be called when no p0"

    def test_stop_driving_fault_keeps_booking_409(self, monkeypatch):
        """Current stop-driving fault → 409, DMS must not be called."""
        gfake = self._gfake_pending_no_open()
        resp, _, dms_calls = _run_retry(
            monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_with_p0(),
        )
        assert resp["statusCode"] == 409, (
            f"Stop-driving fault must keep the booking (409); got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "current_stop_driving_fault", body
        assert len(dms_calls) == 0, f"DMS must not be called on health-gate refusal; got {dms_calls}"

    def test_retry_returns_bookings_and_action_ids(self, monkeypatch):
        """Successful retry → 200 with bookings and actionIds."""
        gfake = self._gfake_pending_no_open()
        cancel_result = {"status": "done", "cancelled": [], "kept": []}
        resp, _, _ = _run_retry(
            monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0(),
            cancel_result=cancel_result,
        )
        assert resp["statusCode"] == 200, (
            f"Successful retry must be 200; got {resp['statusCode']} {resp.get('body')}"
        )
        body = json.loads(resp["body"])
        assert "bookings" in body, f"bookings must be in retry response; got {list(body)}"
        assert "actionIds" in body, f"actionIds must be in retry response; got {list(body)}"


# ---------------------------------------------------------------------------
# 4. History bookings shape
# ---------------------------------------------------------------------------

class TestHistoryBookingsShape:
    """D9b: returned_groundings_for_vehicle adds bookings to override entries."""

    def _rows(self):
        from services.fleet_intelligence import groundings as _gnd  # noqa: PLC0415

        # Override row with overrideBookings present
        ob_row = dict(_RETURNED_OVERRIDE_ROW)
        ob_row["overrideBookings"] = {
            "status": "done",
            "cancelled": [
                {"ro_id": "RO-001", "dealer_id": "DLR-1", "avx_action_id": "act-1",
                 "notified": True, "cancelledBySub": _APPROVER_SUB},
                {"ro_id": "RO-002", "dealer_id": "DLR-1", "avx_action_id": "act-2",
                 "notified": True, "cancelledBySub": _APPROVER_SUB},
            ],
            "kept": [
                {"ro_id": "RO-003", "dealer_id": "DLR-1", "avx_action_id": "act-3",
                 "status": "InProgress", "kept_because": "work_started"},
            ],
            "checkedAt": "2026-11-05T11:00:00+00:00",
            "cancelledBySub": _APPROVER_SUB,
        }
        # Override row without overrideBookings (not yet processed)
        plain_row = dict(_RETURNED_OVERRIDE_ROW)
        plain_row["actionId"] = "FAULT-ACT-plain1"
        plain_row["returnedAt"] = "2026-11-04T10:00:00+00:00"

        table = MagicMock()
        table.query.return_value = {"Items": [ob_row, plain_row]}

        return _gnd.returned_groundings_for_vehicle(
            lambda _n: table, _GT, _VEHICLE_ID
        )

    def test_bookings_present_when_overrideBookings_exists(self):
        """Override entry with overrideBookings → 'bookings' field in history entry."""
        rows = self._rows()
        override_with_ob = [
            e for e in rows
            if e["returned_by_kind"] == "operator_override"
            and e["action_id"] == _RETURNED_OVERRIDE_ROW["actionId"]
        ]
        assert override_with_ob, "Expected at least one override entry with overrideBookings"
        entry = override_with_ob[0]
        assert "bookings" in entry, (
            f"History entry must have 'bookings' when overrideBookings present; got keys: {list(entry)}"
        )

    def test_bookings_status_and_cancelled_int_kept_list(self):
        """bookings has status, cancelled as int (count), kept as list of {status, kept_because}."""
        rows = self._rows()
        entry = next(
            e for e in rows
            if e["returned_by_kind"] == "operator_override"
            and e["action_id"] == _RETURNED_OVERRIDE_ROW["actionId"]
        )
        b = entry["bookings"]
        assert isinstance(b.get("status"), str), f"status must be a string; got {b.get('status')!r}"
        assert isinstance(b.get("cancelled"), int), (
            f"cancelled must be an int (count); got {b.get('cancelled')!r}"
        )
        assert isinstance(b.get("kept"), list), (
            f"kept must be a list; got {b.get('kept')!r}"
        )

    def test_no_subs_no_ids_in_bookings(self):
        """No subs or RO ids in the bookings public shape."""
        rows = self._rows()
        entry = next(
            e for e in rows
            if e["returned_by_kind"] == "operator_override"
            and e["action_id"] == _RETURNED_OVERRIDE_ROW["actionId"]
        )
        b = entry["bookings"]
        b_str = json.dumps(b)
        # No sub fields
        assert "cancelledBySub" not in b_str, f"cancelledBySub must be stripped from history bookings; got {b}"
        assert "Sub" not in b_str, f"sub must not appear in history bookings"
        # No ro_id or avx_action_id in kept entries
        for k in b.get("kept", []):
            assert "ro_id" not in k, f"ro_id must not appear in kept; got {k}"
            assert "avx_action_id" not in k, f"avx_action_id must not appear in kept; got {k}"
            assert "dealer_id" not in k, f"dealer_id must not appear in kept; got {k}"
        assert b["cancelled"] == 2, f"cancelled count must be 2; got {b['cancelled']}"
        assert b["kept"][0] == {"status": "InProgress", "kept_because": "work_started"}, b["kept"]

    def test_bookings_absent_when_no_overrideBookings(self):
        """Override entry without overrideBookings → 'bookings' absent from history entry."""
        rows = self._rows()
        plain = [
            e for e in rows
            if e["returned_by_kind"] == "operator_override"
            and e["action_id"] == "FAULT-ACT-plain1"
        ]
        assert plain, "Expected plain override entry without overrideBookings"
        assert "bookings" not in plain[0], (
            f"History entry without overrideBookings must not have 'bookings'; got {list(plain[0])}"
        )



# ---------------------------------------------------------------------------
# Architect additions (prompt 272): survivors M7, M10, M11 of records/10/mutants.md
# ---------------------------------------------------------------------------

class TestArchitectSurvivors:

    def test_retry_ignores_override_rows_of_another_fleet(self, monkeypatch):
        """M7: a returned override row under another fleet is never acted on."""
        gfake = _fake_groundings_table()
        other = dict(_RETURNED_OVERRIDE_ROW)
        other["fleetId"] = "flt-someone-else-000"
        gfake._store[(_VEHICLE_ID, other["actionId"])] = other
        resp, _, dms_calls = _run_retry(
            monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0(),
        )
        assert resp["statusCode"] == 409
        assert json.loads(resp["body"]).get("reason") == "nothing_to_cancel"
        assert dms_calls == []
        # control: the same row under the registry fleet is acted on
        gfake2 = _fake_groundings_table()
        own = dict(_RETURNED_OVERRIDE_ROW)
        gfake2._store[(_VEHICLE_ID, own["actionId"])] = own
        resp2, _, dms_calls2 = _run_retry(
            monkeypatch, gfake2, _fake_vehicles_table(), _fresh_view_no_p0(),
        )
        assert resp2["statusCode"] == 200 and len(dms_calls2) == 1

    def test_redirect_handler_refuses(self):
        """M10: the opener never follows a redirect (the token would go to another host)."""
        from services.fleet_intelligence import override_bookings as ob
        handler = ob._NoRedirect()
        assert handler.redirect_request(None, None, 302, "Found", {}, "https://evil.example/") is None
        assert any(isinstance(h, ob._NoRedirect) for h in ob._OPENER.handlers)

    def test_http_endpoint_is_not_configured_and_sends_nothing(self):
        """M11: an http:// endpoint never receives the token."""
        from services.fleet_intelligence import override_bookings as ob
        calls = []

        def _opener(req, timeout):
            calls.append(req)
            raise AssertionError("must not be called")

        out = ob.cancel_unused("MRDAZ01S0NC0048AJ", ["P0A0D"], _VALID_REASON, _TOKEN,
                               "http://dms.example.invalid", 8.0, opener=_opener)
        assert out == {"status": "failed", "error": "not_configured"}
        assert calls == []


# ---------------------------------------------------------------------------
# Helper: override route that captures cancel_unused call args
# ---------------------------------------------------------------------------

def _run_override_capture(monkeypatch, gfake, vfake, health_view):
    """Like _run_override but captures cancel_unused positional/keyword args.

    Uses ``Authorization: Bearer <token>`` so bearer-stripping is also exercised.
    """
    handler = _import_handler()
    monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
    monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
    monkeypatch.setenv("DMS_API_ENDPOINT", _DMS_ENDPOINT)

    ev = _event("POST", _OVERRIDE_PATH, claims=_OPERATOR_CLAIMS,
                body={"reason": _VALID_REASON}, path_params={"vehicleId": _VEHICLE_ID})
    ev["headers"] = {"Authorization": f"Bearer {_TOKEN}"}

    cu_calls: list = []

    def _cancel(*args, **kwargs):
        cu_calls.append((args, kwargs))
        return {"status": "done", "cancelled": [], "kept": []}

    with patch.object(handler, "_table", side_effect=_make_table_side_effect(gfake, vfake)), \
         patch.object(handler, "_load_recall_cache", return_value={}, create=True), \
         patch("services.fleet_intelligence.index._load_recall_cache",
               return_value={}, create=True), \
         patch("services.fleet_intelligence.index._health_views",
               return_value=(health_view, None), create=True), \
         patch("services.fleet_intelligence.override_bookings.cancel_unused",
               side_effect=_cancel), \
         patch("services.fleet_intelligence.recall_source.blocking_recalls",
               return_value=[], create=True):
        resp = handler.handler(ev, None)
    return resp, gfake, cu_calls


# ---------------------------------------------------------------------------
# Warning 1 (R1 / R2 / R5) — DMS request contract
# ---------------------------------------------------------------------------

class TestDMSRequestContract:
    """DMS request contract: URL, method, body JSON, Authorization header, timeout."""

    def test_cancel_unused_request_contract(self):
        """cancel_unused sends the correct URL, method, body, Authorization header, and timeout."""
        captured: dict = {}
        raw = json.dumps(_DMS_DONE_RESPONSE).encode()

        class _Resp:
            status = 200
            def read(self, n): return raw
            def __enter__(self): return self
            def __exit__(self, *a): pass

        def _recording_opener(req, timeout=None):
            captured["req"] = req
            captured["timeout"] = timeout
            return _Resp()

        result = override_bookings.cancel_unused(
            _VIN, [_FAULT_CODE_A], _VALID_REASON, _TOKEN, _DMS_ENDPOINT, 8.0,
            opener=_recording_opener,
        )
        assert result["status"] == "done", f"expected done; got {result}"
        req = captured["req"]
        # URL
        expected_url = _DMS_ENDPOINT + "/api/dms/fleet/repair-orders/cancel-fault-bookings"
        assert req.full_url == expected_url, (
            f"URL must include the cancel path; got {req.full_url!r}"
        )
        # Method
        assert req.method == "POST", f"method must be POST; got {req.method!r}"
        # Body: exact JSON
        body = json.loads(req.data)
        assert body == {
            "vehicle_vin": _VIN,
            "fault_codes": [_FAULT_CODE_A],
            "reason": _VALID_REASON,
        }, f"body must be exact JSON; got {body!r}"
        # Authorization header (R1/R2)
        auth_header = req.get_header("Authorization")
        assert auth_header == _TOKEN, (
            f"Authorization must equal the token '{_TOKEN}'; got '{auth_header}' — "
            "R1: override route forwards '' instead of the header token; "
            "R2: cancel_unused sends no Authorization header"
        )
        # Timeout (R5)
        assert captured.get("timeout") is not None, (
            "opener must be called with a timeout — R5: a hung DMS would hold the request forever"
        )
        assert captured["timeout"] <= 8, (
            f"timeout must be ≤ 8 s; got {captured['timeout']}"
        )

    def test_override_route_cancel_unused_args(self, monkeypatch):
        """Override route calls cancel_unused with vin, codes, reason, bearer-stripped token, endpoint, timeout_s."""
        gfake = _fake_groundings_table(existing_item=_OPEN_FAULT_GROUNDING)
        resp, _, cu_calls = _run_override_capture(
            monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0(),
        )
        assert resp["statusCode"] == 200, (
            f"Override must be 200 for this test; got {resp['statusCode']} {resp.get('body')}"
        )
        assert len(cu_calls) == 1, f"cancel_unused must be called once; got {len(cu_calls)}"
        args, kwargs = cu_calls[0]
        assert args[0] == _VIN, f"arg[0] must be vin '{_VIN}'; got {args[0]!r}"
        assert sorted(args[1]) == sorted([_FAULT_CODE_A]), (
            f"arg[1] must be the closed-row fault codes; got {args[1]!r}"
        )
        assert args[2] == _VALID_REASON, f"arg[2] must be the override reason; got {args[2]!r}"
        assert args[3] == _TOKEN, (
            f"arg[3] must be the bearer-stripped token '{_TOKEN}'; got '{args[3]!r}' — "
            "R1: override route may forward '' instead of the header token"
        )
        assert args[4] == _DMS_ENDPOINT, (
            f"arg[4] must be DMS_API_ENDPOINT; got {args[4]!r}"
        )
        timeout_s = kwargs.get("timeout_s", args[5] if len(args) > 5 else None)
        assert timeout_s is not None and timeout_s <= 8, (
            f"timeout_s must be ≤ 8; got {timeout_s} — R5"
        )

    def test_retry_route_cancel_unused_args(self, monkeypatch):
        """Retry route calls cancel_unused with vin, codes, override_reason, bearer-stripped token, endpoint, timeout_s."""
        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        monkeypatch.setenv("DMS_API_ENDPOINT", _DMS_ENDPOINT)

        gfake = _fake_groundings_table()
        row = dict(_RETURNED_OVERRIDE_ROW)
        gfake._store[(_VEHICLE_ID, row["actionId"])] = row

        ev = _event("POST", _RETRY_PATH, claims=_OPERATOR_CLAIMS,
                    body={}, path_params={"vehicleId": _VEHICLE_ID})
        ev["headers"] = {"Authorization": f"Bearer {_TOKEN}"}

        cu_calls: list = []

        def _cancel(*args, **kwargs):
            cu_calls.append((args, kwargs))
            return {"status": "done", "cancelled": [], "kept": []}

        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(gfake, _fake_vehicles_table())), \
             patch.object(handler, "_load_recall_cache", return_value={}, create=True), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value={}, create=True), \
             patch("services.fleet_intelligence.index._health_views",
                   return_value=(_fresh_view_no_p0(), None), create=True), \
             patch("services.fleet_intelligence.recall_source.blocking_recalls",
                   return_value=[], create=True), \
             patch("services.fleet_intelligence.override_bookings.cancel_unused",
                   side_effect=_cancel):
            resp = handler.handler(ev, None)

        assert resp["statusCode"] == 200, (
            f"Retry route must be 200; got {resp['statusCode']} {resp.get('body')}"
        )
        assert len(cu_calls) == 1, f"cancel_unused must be called once; got {len(cu_calls)}"
        args, kwargs = cu_calls[0]
        assert args[0] == _VIN, f"arg[0] must be vin; got {args[0]!r}"
        assert sorted(args[1]) == sorted([_FAULT_CODE_A]), (
            f"arg[1] must be the pending rows' codes; got {args[1]!r}"
        )
        assert args[2] == _VALID_REASON, (
            f"arg[2] must be the row's overrideReason; got {args[2]!r}"
        )
        assert args[3] == _TOKEN, (
            f"arg[3] must be the bearer-stripped token '{_TOKEN}'; got '{args[3]!r}' — R1"
        )
        assert args[4] == _DMS_ENDPOINT, f"arg[4] must be DMS_API_ENDPOINT; got {args[4]!r}"
        timeout_s = kwargs.get("timeout_s", args[5] if len(args) > 5 else None)
        assert timeout_s is not None and timeout_s <= 8, (
            f"timeout_s must be ≤ 8; got {timeout_s} — R5"
        )


# ---------------------------------------------------------------------------
# Critical (R3) — retry route fail-closed liveness branches
# ---------------------------------------------------------------------------

def _fresh_view_no_fsn():
    """Fresh view with no faultSourceNewest key — triggers fault_feed_not_live."""
    ct = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)).isoformat()
    today = datetime.date.today().isoformat()
    return {
        "computed_at": ct,
        "generation": "g7",
        "items": [{"vin": "OTHER-VIN", "code": "P0AA6",
                   "severityBand": "attention", "status": "open", "dataAsOf": today}],
        # No faultSourceNewest
    }


def _fresh_view_stale_fsn(days_ago: int = 3):
    """Fresh view where faultSourceNewest is ``days_ago`` days before today's newest dataAsOf."""
    ct = (datetime.datetime.now(datetime.timezone.utc) - datetime.timedelta(hours=1)).isoformat()
    today = datetime.date.today()
    stale = (today - datetime.timedelta(days=days_ago)).isoformat()
    return {
        "computed_at": ct,
        "generation": "g7",
        "items": [{"vin": "OTHER-VIN", "code": "P0AA6",
                   "severityBand": "attention", "status": "open", "dataAsOf": today.isoformat()}],
        "faultSourceNewest": stale,
    }


class TestRetryRouteLiveness:
    """Critical (R3): retry route's liveness checks fail-closed on a stalled feed."""

    def _gfake(self):
        gfake = _fake_groundings_table()
        row = dict(_RETURNED_OVERRIDE_ROW)
        gfake._store[(_VEHICLE_ID, row["actionId"])] = row
        return gfake

    # -- control: fresh view → DMS called ---------------------------------

    def test_control_fresh_view_proceeds_to_dms(self, monkeypatch):
        """Control: fresh view with faultSourceNewest set → DMS is called."""
        resp, _, dms_calls = _run_retry(
            monkeypatch, self._gfake(), _fake_vehicles_table(), _fresh_view_no_p0(),
        )
        assert resp["statusCode"] == 200, (
            f"Control (fresh view) must be 200; got {resp['statusCode']} {resp.get('body')}"
        )
        assert len(dms_calls) == 1, "DMS must be called on a healthy view"

    # -- (a) missing faultSourceNewest ------------------------------------

    def test_missing_faultSourceNewest_is_409_fault_feed_not_live(self, monkeypatch):
        """(a) View has no faultSourceNewest → 409 fault_feed_not_live; DMS not called."""
        resp, _, dms_calls = _run_retry(
            monkeypatch, self._gfake(), _fake_vehicles_table(), _fresh_view_no_fsn(),
        )
        assert resp["statusCode"] == 409, (
            f"Missing faultSourceNewest must give 409; got {resp['statusCode']} — "
            "R3: retry route may let fault_feed_not_live through as a pass"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "fault_feed_not_live", (
            f"reason must be fault_feed_not_live; got {body}"
        )
        assert dms_calls == [], "DMS must not be called when fault feed liveness fails"

    # -- (b) stale faultSourceNewest (gap > 2 days) -----------------------

    def test_stale_faultSourceNewest_3days_is_409_with_date(self, monkeypatch):
        """(b) faultSourceNewest 3 days before newest dataAsOf → 409; message names the date."""
        view = _fresh_view_stale_fsn(days_ago=3)
        fsn_date = view["faultSourceNewest"]
        resp, _, dms_calls = _run_retry(
            monkeypatch, self._gfake(), _fake_vehicles_table(), view,
        )
        assert resp["statusCode"] == 409, (
            f"3-day-stale faultSourceNewest must give 409; got {resp['statusCode']} — R3"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "fault_feed_not_live", (
            f"reason must be fault_feed_not_live; got {body}"
        )
        assert fsn_date in body.get("message", ""), (
            f"message must name the faultSourceNewest date '{fsn_date}'; got {body.get('message')!r}"
        )
        assert dms_calls == [], "DMS must not be called on a stale feed"

    # -- (c) ViewUnavailable → health_cache_unavailable ------------------

    def test_view_unavailable_is_409_health_cache_unavailable(self, monkeypatch):
        """(c) _health_views raises ViewUnavailable → 409 health_cache_unavailable; DMS not called."""
        from services.fleet_intelligence import lifecycle_cache as _lc  # noqa: PLC0415

        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        monkeypatch.setenv("DMS_API_ENDPOINT", _DMS_ENDPOINT)

        gfake = self._gfake()
        ev = _event("POST", _RETRY_PATH, claims=_OPERATOR_CLAIMS,
                    body={}, path_params={"vehicleId": _VEHICLE_ID})
        ev["headers"] = {"Authorization": _TOKEN}

        dms_calls: list = []

        def _cancel(*args, **kwargs):
            dms_calls.append((args, kwargs))
            return {"status": "done", "cancelled": [], "kept": []}

        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(gfake, _fake_vehicles_table())), \
             patch.object(handler, "_load_recall_cache", return_value={}, create=True), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value={}, create=True), \
             patch("services.fleet_intelligence.index._health_views",
                   side_effect=_lc.ViewUnavailable("stale", None)), \
             patch("services.fleet_intelligence.recall_source.blocking_recalls",
                   return_value=[], create=True), \
             patch("services.fleet_intelligence.override_bookings.cancel_unused",
                   side_effect=_cancel):
            resp = handler.handler(ev, None)

        assert resp["statusCode"] == 409, (
            f"ViewUnavailable must give 409; got {resp['statusCode']} — R3"
        )
        body = json.loads(resp["body"])
        assert body.get("reason") == "health_cache_unavailable", (
            f"reason must be health_cache_unavailable; got {body}"
        )
        assert dms_calls == [], "DMS must not be called when the health view is unavailable"


# ---------------------------------------------------------------------------
# D9b-aware fake groundings table (Warning 2 / R6)
# ---------------------------------------------------------------------------

def _fake_groundings_table_d9b(existing_item=None):
    """Fake that evaluates the D9b bookings-write condition correctly.

    Close write (UpdateExpression sets ``returnedByKind``): treated as
    ``attribute_not_exists(returnedAt)`` — fails CCF if ``returnedAt`` is set.

    Bookings write (ExpressionAttributeValues contains ``:bk``): succeeds when
    ``returnedByKind == "operator_override"``; fails CCF otherwise.  Stores the
    written value as ``overrideBookings`` and updates ``returnedByKind`` from
    ``:kind`` so the bookings check works after a close write in the same test.

    Do NOT import this fake from test_groundings.py; that module's fake is kept
    unchanged for the other test suites.
    """
    from botocore.exceptions import ClientError as _CE  # noqa: PLC0415

    class _CCF(_CE):
        pass

    store: dict = {}
    if existing_item:
        vid = str(existing_item.get("vehicleId", ""))
        aid = str(existing_item.get("actionId", ""))
        store[(vid, aid)] = dict(existing_item)

    table = MagicMock()
    table._store = store
    table.meta.client.exceptions.ConditionalCheckFailedException = _CCF

    def _get_item(*, Key, **kwargs):
        vid = str(Key.get("vehicleId", ""))
        aid = str(Key.get("actionId", ""))
        item = store.get((vid, aid))
        return {"Item": dict(item)} if item else {}

    def _put_item(*, Item, ConditionExpression=None, **kwargs):
        vid = str(Item.get("vehicleId", ""))
        aid = str(Item.get("actionId", ""))
        key = (vid, aid)
        if ConditionExpression is not None and key in store:
            raise _CCF({"Error": {"Code": "ConditionalCheckFailedException", "Message": ""}}, "PutItem")
        store[key] = dict(Item)
        return {}

    def _query(*, KeyConditionExpression=None, ExpressionAttributeValues=None, **kwargs):
        return {"Items": [dict(v) for v in store.values()]}

    def _update_item(*, Key, UpdateExpression=None, ConditionExpression=None,
                     ExpressionAttributeValues=None, **kwargs):
        vid = str(Key.get("vehicleId", ""))
        aid = str(Key.get("actionId", ""))
        key_t = (vid, aid)
        eav = ExpressionAttributeValues or {}
        if ConditionExpression is not None and key_t in store:
            item = store[key_t]
            if ":bk" in eav:
                # D9b bookings write: returnedByKind==OVERRIDE_KIND AND returnedAt==:at
                if item.get("returnedByKind") != "operator_override":
                    raise _CCF(
                        {"Error": {"Code": "ConditionalCheckFailedException",
                                   "Message": "D9b bookings write: returnedByKind mismatch"}},
                        "UpdateItem",
                    )
            else:
                # Close write: attribute_not_exists(returnedAt)
                if item.get("returnedAt"):
                    raise _CCF(
                        {"Error": {"Code": "ConditionalCheckFailedException",
                                   "Message": "attribute_not_exists(returnedAt) failed"}},
                        "UpdateItem",
                    )
        if key_t in store:
            item = store[key_t]
            for ph, val in eav.items():
                if ph in (":at", ":returnedAt"):
                    item["returnedAt"] = val
                elif ph in (":sub", ":returnedBySub"):
                    item["returnedBySub"] = val
                elif ph in (":kind",):
                    item["returnedByKind"] = val
                elif ph == ":bk":
                    item["overrideBookings"] = val
        return {}

    table.get_item.side_effect = _get_item
    table.put_item.side_effect = _put_item
    table.query.side_effect = _query
    table.update_item.side_effect = _update_item
    return table


# ---------------------------------------------------------------------------
# Warning 2 (R6) — bookings write condition + row stores overrideBookings
# ---------------------------------------------------------------------------

class TestBookingsWriteCondition:
    """Warning 2: the overrideBookings write must be conditioned and must actually store the value."""

    def test_bookings_condition_is_pinned(self, monkeypatch):
        """The overrideBookings write has returnedByKind and returnedAt in ConditionExpression (R6)."""
        from boto3.dynamodb.conditions import ConditionExpressionBuilder  # noqa: PLC0415

        gfake = _fake_groundings_table(existing_item=_OPEN_FAULT_GROUNDING)
        resp, gfake = _run_override(
            monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0(),
            cancel_result={"status": "done", "cancelled": [], "kept": []},
        )
        assert resp["statusCode"] == 200, resp
        # find the bookings write by looking for :bk in ExpressionAttributeValues
        ob_calls = [
            c for c in gfake.update_item.call_args_list
            if ":bk" in (c.kwargs.get("ExpressionAttributeValues") or {})
        ]
        assert ob_calls, (
            "update_item with :bk (overrideBookings write) must be attempted"
        )
        call_kwargs = ob_calls[0].kwargs
        cond = call_kwargs.get("ConditionExpression")
        assert cond is not None, (
            "ConditionExpression must be present on the overrideBookings write — R6: "
            "removing it lets a concurrent returner overwrite a different returner's bookings"
        )
        built = ConditionExpressionBuilder().build_expression(cond)
        names = built.attribute_name_placeholders
        rendered = built.condition_expression
        for ph, name in names.items():
            rendered = rendered.replace(ph, name)
        assert "returnedByKind" in rendered, (
            f"ConditionExpression must pin returnedByKind; got {rendered!r}"
        )
        assert "returnedAt" in rendered, (
            f"ConditionExpression must pin returnedAt; got {rendered!r}"
        )

    def test_override_bookings_row_holds_overrideBookings(self, monkeypatch):
        """After override, the DDB row stores overrideBookings when the condition matches (D9b-aware fake)."""
        gfake = _fake_groundings_table_d9b(existing_item=_OPEN_FAULT_GROUNDING)
        resp, _ = _run_override(
            monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0(),
            cancel_result={"status": "done", "cancelled": [], "kept": []},
        )
        assert resp["statusCode"] == 200, resp
        stored_row = gfake._store.get((_VEHICLE_ID, _FAULT_ACTION_ID))
        assert stored_row is not None, (
            f"Row must exist in store after override; store keys: {list(gfake._store)}"
        )
        assert "overrideBookings" in stored_row, (
            f"overrideBookings must be stored on the row after the override; "
            f"row keys: {list(stored_row)}"
        )

    def test_bookings_write_failure_does_not_undo_return(self, monkeypatch):
        """bookings write CCF never un-returns the car; route returns 200 with bookings field."""
        # Standard fake raises CCF on the bookings write (returnedAt is set) — deliberate.
        gfake = _fake_groundings_table(existing_item=_OPEN_FAULT_GROUNDING)
        resp, _ = _run_override(
            monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0(),
            cancel_result={"status": "done", "cancelled": [], "kept": []},
        )
        assert resp["statusCode"] == 200, (
            f"bookings write failure must not un-return the car; got {resp['statusCode']}"
        )
        body = json.loads(resp["body"])
        assert "bookings" in body, (
            f"'bookings' must be in response even when the write fails; got {list(body)}"
        )


# ---------------------------------------------------------------------------
# Suggestion 1 — skip DMS when no rows were closed by this request
# ---------------------------------------------------------------------------

class TestSkipDmsWhenNothingClosed:
    """S1: DMS must not be called when returnedActionIds is empty (concurrent close)."""

    def test_dms_not_called_when_no_rows_closed(self, monkeypatch):
        """override_return_to_service returns empty returnedActionIds → DMS call skipped."""
        from unittest.mock import patch as _patch  # noqa: PLC0415

        handler = _import_handler()
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
        monkeypatch.setenv("VEHICLES_TABLE_NAME", _VT)
        monkeypatch.setenv("DMS_API_ENDPOINT", _DMS_ENDPOINT)

        ev = _event("POST", _OVERRIDE_PATH, claims=_OPERATOR_CLAIMS,
                    body={"reason": _VALID_REASON}, path_params={"vehicleId": _VEHICLE_ID})
        ev["headers"] = {"Authorization": _TOKEN}

        cu_calls: list = []

        def _cancel(*args, **kwargs):
            cu_calls.append((args, kwargs))
            return {"status": "done", "cancelled": [], "kept": []}

        gfake = _fake_groundings_table(existing_item=_OPEN_FAULT_GROUNDING)
        # Simulate a concurrent close: returnedActionIds is empty even though the
        # route returned 200 (another request closed the rows first).
        rts_body = json.dumps({
            "returnedAt": "2026-11-05T10:00:00+00:00",
            "returnedActionIds": [],
            "stillGrounded": False,
            "faultCodes": [_FAULT_CODE_A],
        })
        with patch.object(handler, "_table",
                          side_effect=_make_table_side_effect(gfake, _fake_vehicles_table())), \
             patch.object(handler, "_load_recall_cache", return_value={}, create=True), \
             patch("services.fleet_intelligence.index._load_recall_cache",
                   return_value={}, create=True), \
             patch("services.fleet_intelligence.index._health_views",
                   return_value=(_fresh_view_no_p0(), None), create=True), \
             patch("services.fleet_intelligence.recall_source.blocking_recalls",
                   return_value=[], create=True), \
             _patch("services.fleet_intelligence.groundings.override_return_to_service",
                    return_value={"statusCode": 200, "body": rts_body}), \
             _patch("services.fleet_intelligence.override_bookings.cancel_unused",
                    side_effect=_cancel):
            resp = handler.handler(ev, None)

        assert resp["statusCode"] == 200, (
            f"must be 200; got {resp['statusCode']} {resp.get('body')}"
        )
        assert cu_calls == [], (
            f"DMS must not be called when no rows were closed by this request "
            f"(returnedActionIds=[]) — S1; got {len(cu_calls)} call(s)"
        )
        assert json.loads(resp["body"])["bookings"]["status"] == "skipped", (
            "an override that closed nothing made no DMS call and claims no outcome (review c2 S3)"
        )


# ---------------------------------------------------------------------------
# Suggestion 4 — RecursionError and Request construction inside try
# ---------------------------------------------------------------------------

class TestNeverRaises:
    """S4: cancel_unused never raises; RecursionError in json.loads is caught."""

    def test_recursion_error_in_json_loads_returns_bad_answer(self):
        """Deeply nested response body raises RecursionError — must be caught, not propagated."""
        from unittest.mock import patch as _patch  # noqa: PLC0415

        raw = b'{"ok": 1}'

        class _Resp:
            status = 200
            def read(self, n): return raw
            def __enter__(self): return self
            def __exit__(self, *a): pass

        def _opener(req, timeout=None):
            return _Resp()

        with _patch("services.fleet_intelligence.override_bookings.json.loads",
                    side_effect=RecursionError("maximum recursion depth exceeded")):
            result = override_bookings.cancel_unused(
                _VIN, [_FAULT_CODE_A], _VALID_REASON, _TOKEN, _DMS_ENDPOINT, 8.0,
                opener=_opener,
            )

        assert result["status"] == "failed", (
            f"RecursionError must give status=failed; got {result}"
        )
        assert result.get("error") == "dms_bad_answer", (
            f"error must be dms_bad_answer; got {result.get('error')!r} — S4"
        )


# ---------------------------------------------------------------------------
# Review cycle 2 W1 (architect): the retry route's bookings write is seen to succeed,
# its condition is pinned with values, and a second retry has nothing to do (N3).
# ---------------------------------------------------------------------------

def _rendered(cond):
    from boto3.dynamodb.conditions import ConditionExpressionBuilder  # noqa: PLC0415
    built = ConditionExpressionBuilder().build_expression(cond)
    text = built.condition_expression
    for ph, name in built.attribute_name_placeholders.items():
        text = text.replace(ph, name)
    for ph, val in built.attribute_value_placeholders.items():
        text = text.replace(ph, repr(val))
    return text


class TestRetryBookingsWrite:

    def test_retry_write_stored_condition_pinned_and_second_retry_is_nothing(self, monkeypatch):
        result = {"status": "done", "cancelled": [{"ro_id": "ro-1", "dealer_id": "d",
                                                    "avx_action_id": "a", "notified": True}],
                  "kept": []}
        gfake = _fake_groundings_table_d9b(existing_item=_RETURNED_OVERRIDE_ROW)
        resp, gfake, dms_calls = _run_retry(
            monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0(),
            cancel_result=result,
        )
        assert resp["statusCode"] == 200, resp
        assert len(dms_calls) == 1
        stored = gfake._store[(_VEHICLE_ID, _RETURNED_OVERRIDE_ROW["actionId"])]["overrideBookings"]
        assert {k: stored[k] for k in ("status", "cancelled", "kept")} == result
        assert stored["cancelledBySub"] == _OPERATOR_CLAIMS["sub"]
        assert isinstance(stored["checkedAt"], str) and stored["checkedAt"]
        bk_calls = [c for c in gfake.update_item.call_args_list
                    if ":bk" in (c.kwargs.get("ExpressionAttributeValues") or {})]
        assert len(bk_calls) == 1
        assert _rendered(bk_calls[0].kwargs["ConditionExpression"]) == (
            "(returnedByKind = 'operator_override' AND returnedAt = "
            f"{_RETURNED_OVERRIDE_ROW['returnedAt']!r})"
        )
        # a second retry on the same store has nothing to do and calls DMS no more
        resp2, _, dms_calls2 = _run_retry(
            monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0(),
            cancel_result=result,
        )
        assert resp2["statusCode"] == 409
        assert json.loads(resp2["body"])["reason"] == "nothing_to_cancel"
        assert dms_calls2 == []

    def test_override_condition_pins_the_closed_rows_returned_at(self, monkeypatch):
        gfake = _fake_groundings_table_d9b(existing_item=_OPEN_FAULT_GROUNDING)
        resp, _ = _run_override(
            monkeypatch, gfake, _fake_vehicles_table(), _fresh_view_no_p0(),
            cancel_result={"status": "done", "cancelled": [], "kept": []},
        )
        assert resp["statusCode"] == 200, resp
        returned_at = json.loads(resp["body"])["returnedAt"]
        bk = [c for c in gfake.update_item.call_args_list
              if ":bk" in (c.kwargs.get("ExpressionAttributeValues") or {})]
        assert _rendered(bk[0].kwargs["ConditionExpression"]) == (
            f"(returnedByKind = 'operator_override' AND returnedAt = {returned_at!r})"
        )
