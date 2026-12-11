"""Red-phase tests for the return-to-service stand-in (spec D5, task 1.3).

Assumed interface (Group 2 implementer: match these to make tests pass):

  sim_operator.run(
      now:             datetime.datetime,       # UTC wall clock
      deadline_fn:     Callable[[], float],     # seconds remaining (monotonic)
      *,
      table_fn:        Callable,                # (name: str) -> boto3 Table
      groundings_table: str,
      fleets_table:    str,
      fleet_ids:       list[str],               # GetItem per id — avoids a Scan
      recall_cache_fn: Callable,                # (vin: str) -> dict | None
      health_view_fn:  Callable,                # (vin: str) -> dict; raises ViewUnavailable
  ) -> dict   # keys: returned, skipped_not_fi_fault, refused (dict), errors, deadline_cut
              # and at least one key to distinguish fleets with setting off

  return_to_service_core(
      row:          dict,        # open grounding row (vehicleId, vin, faultCodes, …)
      returner_sub: str,         # "simulated-fleet-operator"
      returner_kind: str,        # "simulated_fleet_operator"
      *,
      table_fn, groundings_table,
      recall_cache_fn,           # (vin: str) -> dict | None
      health_view_fn,            # (vin: str) -> dict; raises ViewUnavailable
      clock_fn=None,
  ) -> dict  # {statusCode, body} — same shape as groundings.return_to_service

  groundings.return_to_service new kwargs:
    returner_kind: str = "operator"         → written to returnedByKind
    return_evidence: dict | None = None     → written to returnEvidence when given

  returnEvidence shape:
    {"codes": {code: {"repairRef": str, "repairedOn": str, "lastSeen": str}},
     "dataAsOf": str}

  AVX Action id regex (moves._ACTION_ID_RE):
    r"^AVX-ACT-[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$"

These tests fail on the base because:
  (A) services/fleet_intelligence/sim_operator.py does not exist → ImportError.
  (B) index.return_to_service_core does not exist → AttributeError.
  (C) groundings.return_to_service lacks returner_kind/return_evidence → TypeError.
Imports for (A)/(B) are inside test methods so pytest collection succeeds.
"""
from __future__ import annotations

import datetime
from decimal import Decimal
from typing import Any
from unittest.mock import MagicMock, call, patch

import pytest

from services.fleet_intelligence.tests.test_groundings import (
    _FLEET_ID,
    _VEHICLE_ID,
    _VIN,
    _FINDING_ID,
    _APPROVER_SUB,
    _COMPUTED_AT,
    _NOW,
    _fake_groundings_table,
    _make_table_side_effect,
    _fake_recall_cache,
    _clock_ctx,
)
from services.fleet_intelligence.tests.test_groundings_fault_form import (
    _FAULT_CODE_A,
    _FAULT_CODE_B,
    _FAULT_CODES,
    _fresh_health_view,
)
import services.fleet_intelligence.groundings as groundings
import services.fleet_intelligence.health_source as health_source
import services.fleet_intelligence.lifecycle_cache as lifecycle_cache

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_FLEET_A = "demo-lastmile-delivery"
_GT = "cms-staging-storage-vehicle-groundings"
_FT = "cms-staging-storage-fleet-registry"

# Valid AVX Action id (moves.py _ACTION_ID_RE).
_AVX_ACT_1 = "AVX-ACT-0000000a-0000-4000-8000-aaaaaaaaaaa1"
_AVX_ACT_2 = "AVX-ACT-0000000a-0000-4000-8000-aaaaaaaaaaa2"
_NON_AVX_ACT = "ACTION-0001"  # not AVX-shaped → eligibility fails

# run()'s `now` is the same instant every module clock is patched to (`_clocks`), and the
# fixtures' dates (`_COMPUTED_AT`, `dataAsOf`) are relative to it, so a build may read the time
# from `now` or from the module clocks and the gate sees the same day either way.
_NOW_DT = _NOW
_ALWAYS_ENOUGH_TIME: Any = lambda: 9999.0  # noqa: E731

_OPEN_FAULT_ROW: dict = {
    "vehicleId": _VEHICLE_ID,
    "actionId": _AVX_ACT_1,
    "vin": _VIN,
    "fleetId": _FLEET_A,
    "openFleetId": _FLEET_A,
    "reason": "fault",
    "faultCodes": sorted([_FAULT_CODE_A, _FAULT_CODE_B]),
    "findingId": _FINDING_ID,
    "approverSub": _APPROVER_SUB,
    "groundedAt": "2026-11-01T10:00:00+00:00",
}


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

def _fake_fleets_table(fleet_rows: list[dict]) -> MagicMock:
    """GetItem by fleetId — returns the row or empty."""
    store = {str(r.get("fleetId", "")): r for r in fleet_rows}
    table = MagicMock()

    def _get_item(*, Key, **kwargs):
        item = store.get(str(Key.get("fleetId", "")))
        return {"Item": dict(item)} if item else {}

    table.get_item.side_effect = _get_item
    return table


def _extended_groundings_table(rows: list[dict] | None = None) -> MagicMock:
    """Groundings fake that also tracks returnedByKind / returnEvidence writes."""
    from botocore.exceptions import ClientError as _CE

    class _CCF(_CE):
        pass

    store: dict[tuple, dict] = {}
    for row in (rows or []):
        k = (str(row.get("vehicleId", "")), str(row.get("actionId", "")))
        store[k] = dict(row)

    table = MagicMock()
    table._store = store
    table.meta.client.exceptions.ConditionalCheckFailedException = _CCF
    table._call_count = [0]

    def _get_item(*, Key, **kwargs):
        k = (str(Key.get("vehicleId", "")), str(Key.get("actionId", "")))
        item = store.get(k)
        return {"Item": dict(item)} if item else {}

    def _query(*, KeyConditionExpression=None, IndexName=None,
               ExclusiveStartKey=None, **kwargs):
        """Answers the key the code asked for: `Key(attr).eq(value)` on the base table
        (vehicleId) or the open index (openFleetId, which a return REMOVEs). One page."""
        table._call_count[0] += 1
        if table._call_count[0] > 100:
            raise RuntimeError("fake exceeded 100 calls — unbounded paging?")
        expr = KeyConditionExpression.get_expression()
        if expr.get("operator") != "=":
            raise AssertionError(f"fake models only Key(...).eq(...), got {expr!r}")
        key_obj, value = expr["values"]
        attr = key_obj.name
        expected = groundings.OPEN_INDEX if attr == "openFleetId" else None
        if IndexName != expected:
            raise AssertionError(f"query on {attr} must use index {expected!r}, got {IndexName!r}")
        return {"Items": [dict(v) for v in store.values() if v.get(attr) == value]}

    def _update_item(*, Key, UpdateExpression=None, ConditionExpression=None,
                     ExpressionAttributeValues=None, ExpressionAttributeNames=None, **kwargs):
        """Applies the UpdateExpression the code sent (SET a = :v, ... REMOVE b, ...).

        Placeholders and #names are resolved from the request, so the store holds what the
        code wrote, whatever placeholder names it chose.
        """
        k = (str(Key.get("vehicleId", "")), str(Key.get("actionId", "")))
        if ConditionExpression is None:
            raise AssertionError("every groundings update must be conditional")
        if k not in store or store[k].get("returnedAt"):
            raise _CCF({"Error": {"Code": "ConditionalCheckFailedException",
                                   "Message": "condition failed"}}, "UpdateItem")
        names = ExpressionAttributeNames or {}
        values = ExpressionAttributeValues or {}
        item = store[k]
        import re as _re  # noqa: PLC0415
        for clause in _re.split(r"\s+(?=SET\s|REMOVE\s)", (UpdateExpression or "").strip()):
            verb, _, body = clause.partition(" ")
            for part in [p.strip() for p in body.split(",") if p.strip()]:
                if verb == "SET":
                    attr, _, ph = (s.strip() for s in part.partition("="))
                    item[names.get(attr, attr)] = values[ph]
                elif verb == "REMOVE":
                    item.pop(names.get(part, part), None)
                else:
                    raise AssertionError(f"fake does not model {verb!r}")
        return {}

    table.get_item.side_effect = _get_item
    table.query.side_effect = _query
    table.update_item.side_effect = _update_item
    return table


def _3table_router(gfake: MagicMock, ffake: MagicMock,
                   vfake: MagicMock | None = None):
    """Route by table-name fragment: grounding → gfake; fleet-only → ffake."""
    def _router(name: str) -> MagicMock:
        n = str(name).lower()
        if not n or "grounding" in n:
            return gfake
        if "fleet" in n:
            return ffake
        return vfake or gfake
    return _router


def _clocks(monkeypatch) -> None:
    """Every module clock the gate may read (index, recall_source, health_source) → _NOW."""
    _clock_ctx(monkeypatch)
    monkeypatch.setattr(health_source, "_utcnow", lambda: _NOW)


def _sim_run(monkeypatch, gfake, ffake, fleet_ids, *,
             recall_cache_fn=None, health_view_fn=None, deadline_fn=None):
    """Import sim_operator inside helper — ImportError is the expected red failure.

    Defaults are an ACCEPTING setup (clean recall cache, both grounded codes repaired), so a
    refusal test changes exactly one input.
    """
    from services.fleet_intelligence import sim_operator  # noqa: PLC0415 (A)
    if recall_cache_fn is None:
        recall_cache_fn = lambda vin: _fake_recall_cache()  # noqa: E731
    if health_view_fn is None:
        health_view_fn = lambda vin: _FRESH_REPAIRED_VIEW  # noqa: E731
    _clocks(monkeypatch)
    return sim_operator.run(
        _NOW_DT, deadline_fn or _ALWAYS_ENOUGH_TIME,
        table_fn=_3table_router(gfake, ffake),
        groundings_table=_GT,
        fleets_table=_FT,
        fleet_ids=fleet_ids,
        recall_cache_fn=recall_cache_fn,
        health_view_fn=health_view_fn,
    )


_ON = {"fleetId": _FLEET_A, "simOperatorReturnToService": True}


def _assert_control_returns(monkeypatch, rows=None) -> None:
    """Must-succeed leg: the eligible row alone, accepting inputs → returned and written."""
    gfake = _extended_groundings_table(rows or [_OPEN_FAULT_ROW])
    result = _sim_run(monkeypatch, gfake, _fake_fleets_table([_ON]), [_FLEET_A])
    assert result.get("returned") == 1, result
    assert gfake._store[(_VEHICLE_ID, _AVX_ACT_1)].get("returnedAt"), "control leg must write"


# ---------------------------------------------------------------------------
# TestFleetFilter
# ---------------------------------------------------------------------------

class TestFleetFilter:
    """Only fleets whose simOperatorReturnToService is the boolean True are processed."""

    def test_boolean_true_processes_fleet(self, monkeypatch):
        """Control: boolean True → the open-groundings index is read and the car returned."""
        _assert_control_returns(monkeypatch)

    @pytest.mark.parametrize("setting", ["true", "True", 1, Decimal("1"), False, None, "absent"])
    def test_non_boolean_true_is_off(self, monkeypatch, setting):
        """Anything but the boolean True (a DynamoDB number arrives as Decimal) is off:
        the fleet's groundings are never read and nothing is written."""
        _assert_control_returns(monkeypatch)
        row = {"fleetId": _FLEET_A}
        if setting != "absent":
            row["simOperatorReturnToService"] = setting
        gfake = _extended_groundings_table([_OPEN_FAULT_ROW])
        _sim_run(monkeypatch, gfake, _fake_fleets_table([row]), [_FLEET_A])
        assert not gfake.query.called, f"setting {setting!r} must not read the fleet's groundings"
        assert not gfake.update_item.called

    def test_missing_fleet_row_is_off(self, monkeypatch):
        """Fleet id with no fleets-table row → off."""
        _assert_control_returns(monkeypatch)
        gfake = _extended_groundings_table([_OPEN_FAULT_ROW])
        _sim_run(monkeypatch, gfake, _fake_fleets_table([]), [_FLEET_A])
        assert not gfake.query.called
        assert not gfake.update_item.called


# ---------------------------------------------------------------------------
# TestVehicleEligibility
# ---------------------------------------------------------------------------

class TestVehicleEligibility:
    """A vehicle is acted on only when EVERY open row is an FI fault grounding."""

    @pytest.mark.parametrize("extra_or_bad", [
        "recall_row", "no_finding_id", "non_avx_action_id", "no_approver_sub",
        "no_action_id", "reason_other",
    ])
    def test_vehicle_skipped_unless_every_open_row_is_fi_fault(self, monkeypatch, extra_or_bad):
        """Control first (the FI fault row alone is returned); then one bad or extra row →
        skipped_not_fi_fault == 1, nothing written (not even the good row)."""
        _assert_control_returns(monkeypatch)
        if extra_or_bad == "recall_row":
            # A stage C recall grounding row (groundings.create_grounding): campaignId, no
            # reason, no faultCodes.
            recall = {k: v for k, v in _OPEN_FAULT_ROW.items() if k not in ("reason", "faultCodes")}
            recall.update(actionId=_AVX_ACT_2, campaignId="24V-001")
            rows = [_OPEN_FAULT_ROW, recall]
        else:
            bad = dict(_OPEN_FAULT_ROW)
            if extra_or_bad == "no_finding_id":
                bad.pop("findingId")
            elif extra_or_bad == "non_avx_action_id":
                bad["actionId"] = _NON_AVX_ACT
            elif extra_or_bad == "no_approver_sub":
                bad.pop("approverSub")
            elif extra_or_bad == "no_action_id":
                bad["actionId"] = ""
            elif extra_or_bad == "reason_other":
                bad["reason"] = "manual"
            rows = [bad]
        gfake = _extended_groundings_table(rows)
        result = _sim_run(monkeypatch, gfake, _fake_fleets_table([_ON]), [_FLEET_A])
        assert result.get("skipped_not_fi_fault") == 1, result
        assert result.get("returned", 0) == 0
        assert not gfake.update_item.called


# ---------------------------------------------------------------------------
# TestRefusingGate
# ---------------------------------------------------------------------------

class TestRefusingGate:
    """Each refusal: the control (accepting inputs) returns the car; the one changed input
    leaves the row open. Recall refusals can only come from the gate (the pre-filter reads
    health only), so their reason is pinned."""

    def _run(self, monkeypatch, **kw):
        gfake = _extended_groundings_table([_OPEN_FAULT_ROW])
        result = _sim_run(monkeypatch, gfake, _fake_fleets_table([_ON]), [_FLEET_A], **kw)
        return gfake, result

    def test_open_recall_prevents_write(self, monkeypatch):
        _assert_control_returns(monkeypatch)
        gfake, result = self._run(
            monkeypatch, recall_cache_fn=lambda vin: _fake_recall_cache(has_open_do_not_drive=True))
        assert not gfake.update_item.called, "open recall must prevent update_item"
        assert result.get("refused") == {"open_safety_recall": 1}, result

    def test_recall_cache_unavailable_prevents_write(self, monkeypatch):
        _assert_control_returns(monkeypatch)
        gfake, result = self._run(monkeypatch, recall_cache_fn=lambda vin: None)
        assert not gfake.update_item.called, "unavailable recall cache must prevent update_item"
        assert result.get("refused") == {"recall_status_unavailable": 1}, result

    def test_unrepaired_code_prevents_write(self, monkeypatch):
        """Code B has no repair (only A is in the view) → no write (pre-filter or gate)."""
        _assert_control_returns(monkeypatch)
        only_a = {**_FRESH_REPAIRED_VIEW, "items": _FRESH_REPAIRED_VIEW["items"][:1]}
        gfake, result = self._run(monkeypatch, health_view_fn=lambda vin: only_a)
        assert not gfake.update_item.called, "unrepaired code must prevent update_item"
        assert result.get("returned", 0) == 0

    def test_repair_before_last_sighting_prevents_write(self, monkeypatch):
        """repairRef set but repairedOn < lastSeen (re-sighted after the repair) → no write."""
        _assert_control_returns(monkeypatch)
        items = [dict(i) for i in _FRESH_REPAIRED_VIEW["items"]]
        items[1]["repairedOn"] = "2026-09-28"
        view = {**_FRESH_REPAIRED_VIEW, "items": items}
        gfake, result = self._run(monkeypatch, health_view_fn=lambda vin: view)
        assert not gfake.update_item.called
        assert result.get("returned", 0) == 0

    def test_stale_health_view_prevents_write(self, monkeypatch):
        """View computed days before now, rows otherwise repaired → no write."""
        _assert_control_returns(monkeypatch)
        stale = {**_FRESH_REPAIRED_VIEW, "computed_at": "2026-10-01T10:00:00+00:00"}
        gfake, result = self._run(monkeypatch, health_view_fn=lambda vin: stale)
        assert not gfake.update_item.called, "stale health view must prevent update_item"
        assert result.get("returned", 0) == 0

    def test_stale_row_data_as_of_prevents_write(self, monkeypatch):
        """Fresh view, repaired rows, but one row's dataAsOf is 3 days old. A pre-filter that
        reads only repairRef/repairedOn lets it through, so only the gate can refuse it."""
        _assert_control_returns(monkeypatch)
        items = [dict(i) for i in _FRESH_REPAIRED_VIEW["items"]]
        items[0]["dataAsOf"] = "2026-10-02"
        view = {**_FRESH_REPAIRED_VIEW, "items": items}
        gfake, result = self._run(monkeypatch, health_view_fn=lambda vin: view)
        assert not gfake.update_item.called
        assert result.get("returned", 0) == 0

    def test_health_view_raising_is_counted_and_run_continues(self, monkeypatch):
        """The view loader raising for one car → that car not written, counted, no raise."""
        _assert_control_returns(monkeypatch)

        def _boom(vin):
            raise lifecycle_cache.ViewUnavailable("stale")

        gfake, result = self._run(monkeypatch, health_view_fn=_boom)
        assert not gfake.update_item.called
        assert result.get("returned", 0) == 0


class TestCoreGate:
    """return_to_service_core refuses on its own, whatever the caller filtered first."""

    def _core(self, monkeypatch, gfake, view, recall=None):
        import services.fleet_intelligence.index as idx  # noqa: PLC0415
        _clocks(monkeypatch)
        return idx.return_to_service_core(  # (B) AttributeError on base
            dict(_OPEN_FAULT_ROW), "simulated-fleet-operator", "simulated_fleet_operator",
            table_fn=lambda name: gfake, groundings_table=_GT,
            recall_cache_fn=lambda vin: recall if recall is not None else _fake_recall_cache(),
            health_view_fn=lambda vin: view,
        )

    def test_core_accepts_then_refuses_unrepaired(self, monkeypatch):
        import json  # noqa: PLC0415
        ok = _extended_groundings_table([_OPEN_FAULT_ROW])
        resp = self._core(monkeypatch, ok, _FRESH_REPAIRED_VIEW)
        assert resp["statusCode"] == 200, resp
        assert ok._store[(_VEHICLE_ID, _AVX_ACT_1)]["returnedByKind"] == "simulated_fleet_operator"

        only_a = {**_FRESH_REPAIRED_VIEW, "items": _FRESH_REPAIRED_VIEW["items"][:1]}
        gfake = _extended_groundings_table([_OPEN_FAULT_ROW])
        resp = self._core(monkeypatch, gfake, only_a)
        assert resp["statusCode"] == 409, resp
        assert json.loads(resp["body"])["reason"] == "fault_not_repaired"
        assert not gfake.update_item.called


# ---------------------------------------------------------------------------
# TestAcceptingGate  (tests (C) — groundings.return_to_service new kwargs)
# ---------------------------------------------------------------------------

_FRESH_REPAIRED_VIEW: dict = {
    "computed_at": _COMPUTED_AT,   # 2 h before _NOW — fresh against the health_source check
    "generation": "g7",
    "items": [
        {
            "vin": _VIN,
            "code": _FAULT_CODE_A,
            "lastSeen": "2026-10-01",
            "dataAsOf": "2026-10-05",
            "repairRef": "WO-12345",
            "repairedOn": "2026-10-05",
        },
        {
            "vin": _VIN,
            "code": _FAULT_CODE_B,
            "lastSeen": "2026-10-01",
            "dataAsOf": "2026-10-05",
            "repairRef": "WO-12346",
            "repairedOn": "2026-10-05",
        },
    ],
}


class TestAcceptingGate:
    """Accepting gate writes returnedByKind and returnEvidence to the stored row."""

    def test_returner_kind_written_to_row(self):
        """groundings.return_to_service with returner_kind='simulated_fleet_operator'
        must store returnedByKind='simulated_fleet_operator'. Fails (C) on base."""
        gfake = _extended_groundings_table([_OPEN_FAULT_ROW])

        def _fault_check(c):
            return health_source.fault_repair_blockers(
                _VIN, c, _FRESH_REPAIRED_VIEW, now_utc=_NOW)

        groundings.return_to_service(  # TypeError on base: unexpected keyword argument
            lambda name: gfake,
            _GT, _VEHICLE_ID, _VIN, _FLEET_A,
            "simulated-fleet-operator",
            _fake_recall_cache(),
            lambda vin, cache: [],   # blocking_fn returns empty → no recalls
            clock_fn=lambda: _NOW.isoformat(),
            fault_check_fn=_fault_check,
            returner_kind="simulated_fleet_operator",   # NEW PARAM (C)
        )
        stored = gfake._store.get((_VEHICLE_ID, _AVX_ACT_1))
        assert stored is not None
        assert stored.get("returnedByKind") == "simulated_fleet_operator"

    def test_return_evidence_written_to_row(self):
        """groundings.return_to_service with return_evidence must store returnEvidence.
        Fails (C) on base."""
        gfake = _extended_groundings_table([_OPEN_FAULT_ROW])
        evidence = {
            "codes": {
                _FAULT_CODE_A: {"repairRef": "WO-12345", "repairedOn": "2026-10-05",
                                 "lastSeen": "2026-10-01"},
                _FAULT_CODE_B: {"repairRef": "WO-12346", "repairedOn": "2026-10-05",
                                 "lastSeen": "2026-10-01"},
            },
            "dataAsOf": "2026-10-05",
        }

        def _fault_check(c):
            return None, []  # all clear

        groundings.return_to_service(
            lambda name: gfake,
            _GT, _VEHICLE_ID, _VIN, _FLEET_A,
            "simulated-fleet-operator",
            _fake_recall_cache(),
            lambda vin, cache: [],
            clock_fn=lambda: _NOW.isoformat(),
            fault_check_fn=_fault_check,
            returner_kind="simulated_fleet_operator",   # NEW PARAM (C)
            return_evidence=evidence,                    # NEW PARAM (C)
        )
        stored = gfake._store.get((_VEHICLE_ID, _AVX_ACT_1))
        assert stored is not None
        assert stored.get("returnedByKind") == "simulated_fleet_operator"
        assert stored.get("returnEvidence") == evidence


# ---------------------------------------------------------------------------
# TestPersonReturn (test returnedByKind default == "operator")
# ---------------------------------------------------------------------------

class TestPersonReturn:
    """Existing person-triggered return writes returnedByKind='operator' by default."""

    def test_default_returner_kind_is_operator(self):
        """groundings.return_to_service with no returner_kind kwarg stores
        returnedByKind='operator'. Fails (C) on base (no returnedByKind written yet)."""
        gfake = _extended_groundings_table([_OPEN_FAULT_ROW])

        def _fault_check(c):
            return None, []

        groundings.return_to_service(
            lambda name: gfake,
            _GT, _VEHICLE_ID, _VIN, _FLEET_A,
            "person-sub-001",
            _fake_recall_cache(),
            lambda vin, cache: [],
            clock_fn=lambda: _NOW.isoformat(),
            fault_check_fn=_fault_check,
            # No returner_kind → default "operator"
        )
        stored = gfake._store.get((_VEHICLE_ID, _AVX_ACT_1))
        assert stored is not None
        assert stored.get("returnedByKind") == "operator", (
            "person return must write returnedByKind='operator'"
        )


# ---------------------------------------------------------------------------
# TestCallRecording
# ---------------------------------------------------------------------------

class TestCallRecording:
    """Every DynamoDB UpdateItem the job issues must come from groundings.return_to_service.

    Records calls via the fake's update_item wrapper (not botocore, which is never reached
    when fakes are in use).  Requires a stack frame whose filename ends 'groundings.py' and
    whose function is exactly 'return_to_service' (not 'return_to_service_core').
    Also asserts no destructive methods other than update_item are called, and that no real
    botocore call is made.
    """

    _FLEET_ROW = {"fleetId": _FLEET_A, "simOperatorReturnToService": True}

    def test_all_update_items_originate_in_return_to_service(self, monkeypatch):
        """Every update_item call must have groundings.return_to_service in its call stack.
        Fails (A) because sim_operator doesn't exist yet."""
        import traceback  # noqa: PLC0415
        from services.fleet_intelligence import sim_operator  # (A) ImportError on base
        from botocore.client import BaseClient  # noqa: PLC0415

        gfake = _extended_groundings_table([_OPEN_FAULT_ROW])
        ffake = _fake_fleets_table([self._FLEET_ROW])
        _clocks(monkeypatch)

        recorded_stacks: list[list] = []
        _orig_update = gfake.update_item.side_effect

        def _recording_update(**kwargs):
            recorded_stacks.append(traceback.extract_stack())
            return _orig_update(**kwargs)

        gfake.update_item.side_effect = _recording_update

        botocore_calls: list[str] = []

        def _no_botocore(self_inner, operation, api_params):
            botocore_calls.append(operation)
            raise AssertionError(f"unexpected real botocore call: {operation}")

        with patch.object(BaseClient, "_make_api_call", _no_botocore):
            sim_operator.run(
                _NOW_DT, _ALWAYS_ENOUGH_TIME,
                table_fn=_3table_router(gfake, ffake),
                groundings_table=_GT,
                fleets_table=_FT,
                fleet_ids=[_FLEET_A],
                recall_cache_fn=lambda vin: _fake_recall_cache(),
                health_view_fn=lambda vin: _FRESH_REPAIRED_VIEW,
            )

        assert recorded_stacks, "expected at least one update_item call"
        for stack in recorded_stacks:
            has_rts_frame = any(
                f.filename.endswith("groundings.py") and f.name == "return_to_service"
                for f in stack
            )
            # The gate's own caller: a stand-in that calls groundings.return_to_service
            # itself (with a fault check of its own) skips the route's gate.
            has_core_frame = any(
                f.filename.endswith("index.py") and f.name == "return_to_service_core"
                for f in stack
            )
            assert has_rts_frame and has_core_frame, (
                "every update_item must come from groundings.return_to_service called by "
                f"index.return_to_service_core\nstack functions: {[f.name for f in stack]}"
            )

        # No destructive methods other than update_item must be called on any fake
        for fake in (gfake, ffake):
            assert not fake.put_item.called, "put_item must not be called on any fake"
            assert not fake.delete_item.called, "delete_item must not be called on any fake"
            assert not fake.batch_write_item.called, "batch_write_item must not be called"
            assert not fake.batch_writer.called, "batch_writer must not be called"
            assert not fake.transact_write_items.called, "transact_write_items must not be called"

        assert not botocore_calls, f"unexpected botocore calls: {botocore_calls}"


# ---------------------------------------------------------------------------
# TestDeadlineGuard
# ---------------------------------------------------------------------------

class TestDeadlineGuard:
    """The job stops starting new vehicles when under 30 s remain."""

    def test_no_vehicle_started_when_under_30s_remain(self, monkeypatch):
        """Control (plenty of time) returns the car; 25 s left → nothing written."""
        _assert_control_returns(monkeypatch)
        gfake = _extended_groundings_table([_OPEN_FAULT_ROW])
        result = _sim_run(monkeypatch, gfake, _fake_fleets_table([_ON]), [_FLEET_A],
                          deadline_fn=lambda: 25.0)
        assert not gfake.update_item.called, "no write expected under deadline"
        assert result.get("deadline_cut") is True

    def test_stops_before_the_second_vehicle(self, monkeypatch):
        """Time runs out after the first vehicle: exactly one car returned, the other row
        stays open for the next hourly run."""
        gfake = _extended_groundings_table([_OPEN_FAULT_ROW, _OPEN_FAULT_ROW_B])
        # Plenty of time until the first car is returned, then 25 s (however often it asks).
        result = _sim_run(monkeypatch, gfake, _fake_fleets_table([_ON]), [_FLEET_A],
                          deadline_fn=lambda: 25.0 if any(
                              v.get("returnedAt") for v in gfake._store.values()) else 9999.0,
                          health_view_fn=_vin_repaired_view)
        returned = sorted(k[0] for k, v in gfake._store.items() if v.get("returnedAt"))
        assert len(returned) == 1, returned
        assert result.get("returned") == 1 and result.get("deadline_cut") is True, result


# ---------------------------------------------------------------------------
# TestIdempotent
# ---------------------------------------------------------------------------

class TestIdempotent:
    """A re-run writes nothing for a car the first run returned."""

    def test_second_run_writes_nothing(self, monkeypatch):
        gfake = _extended_groundings_table([_OPEN_FAULT_ROW])
        ffake = _fake_fleets_table([_ON])
        first = _sim_run(monkeypatch, gfake, ffake, [_FLEET_A])
        assert first.get("returned") == 1, first
        writes_after_first = gfake.update_item.call_count
        assert writes_after_first == 1
        stored_first = dict(gfake._store[(_VEHICLE_ID, _AVX_ACT_1)])

        second = _sim_run(monkeypatch, gfake, ffake, [_FLEET_A])
        assert second.get("returned", 0) == 0, second
        assert gfake.update_item.call_count == writes_after_first, "second run must not write"
        assert gfake._store[(_VEHICLE_ID, _AVX_ACT_1)] == stored_first


def _vin_repaired_view(vin: str) -> dict:
    """Fresh view with both codes repaired for whichever VIN is asked about."""
    return {**_FRESH_REPAIRED_VIEW,
            "items": [{**i, "vin": vin} for i in _FRESH_REPAIRED_VIEW["items"]]}


# ---------------------------------------------------------------------------
# TestPaging
# ---------------------------------------------------------------------------

_VIN_B = "MRDNAZ2024000002"
_VEHICLE_ID_B = "MRDN0000000000002"

_OPEN_FAULT_ROW_B: dict = {
    "vehicleId": _VEHICLE_ID_B,
    "actionId": _AVX_ACT_2,
    "vin": _VIN_B,
    "fleetId": _FLEET_A,
    "openFleetId": _FLEET_A,
    "reason": "fault",
    "faultCodes": [_FAULT_CODE_A],
    "findingId": "FINDING-0002",
    "approverSub": _APPROVER_SUB,
    "groundedAt": "2026-11-01T11:00:00+00:00",
}


class TestPaging:
    """open_groundings_for_fleet pages correctly — fake raises if > 100 calls made."""

    _FLEET_ROW = {"fleetId": _FLEET_A, "simOperatorReturnToService": True}

    def test_two_pages_of_groundings_processed(self, monkeypatch):
        """Two pages of open groundings (one vehicle per page) → both vehicles returned.
        Fake raises after 100 queries → fails (A) if paging loops unboundedly,
        and fails (A) because sim_operator doesn't exist yet."""
        from services.fleet_intelligence import sim_operator  # (A)

        paged_calls = [0]
        gfake = _extended_groundings_table([_OPEN_FAULT_ROW, _OPEN_FAULT_ROW_B])
        _base_query = gfake.query.side_effect  # per-vehicle reads keep the keyed fake

        def _paged_query(*, KeyConditionExpression=None, IndexName=None,
                         ExclusiveStartKey=None, **kwargs):
            """The open index answers in two pages (one row each); every other query (the
            gate's per-vehicle read) goes to the keyed fake, so a return of car A can't
            close car B's row and make page 2 look read."""
            if IndexName != groundings.OPEN_INDEX:
                return _base_query(KeyConditionExpression=KeyConditionExpression,
                                   IndexName=IndexName, ExclusiveStartKey=ExclusiveStartKey,
                                   **kwargs)
            paged_calls[0] += 1
            if paged_calls[0] > 100:
                raise RuntimeError("too many queries — unbounded paging?")
            open_rows = [dict(v) for v in gfake._store.values() if v.get("openFleetId") == _FLEET_A]
            open_rows.sort(key=lambda r: r["vehicleId"])
            if ExclusiveStartKey:
                after = ExclusiveStartKey["vehicleId"]
                return {"Items": [r for r in open_rows if r["vehicleId"] > after]}
            return {"Items": open_rows[:1],
                    "LastEvaluatedKey": {"openFleetId": _FLEET_A,
                                         "vehicleId": open_rows[0]["vehicleId"],
                                         "actionId": open_rows[0]["actionId"]}}

        def _vin_repaired_view(vin: str) -> dict:
            """Repaired health view with items keyed to the requested VIN."""
            return {
                "computed_at": _COMPUTED_AT,
                "generation": "g7",
                "items": [
                    {"vin": vin, "code": _FAULT_CODE_A, "lastSeen": "2026-10-01",
                     "dataAsOf": "2026-10-05", "repairRef": "WO-12345",
                     "repairedOn": "2026-10-05"},
                    {"vin": vin, "code": _FAULT_CODE_B, "lastSeen": "2026-10-01",
                     "dataAsOf": "2026-10-05", "repairRef": "WO-12346",
                     "repairedOn": "2026-10-05"},
                ],
            }

        gfake.query.side_effect = _paged_query
        ffake = _fake_fleets_table([self._FLEET_ROW])
        _clocks(monkeypatch)

        sim_operator.run(
            _NOW_DT, _ALWAYS_ENOUGH_TIME,
            table_fn=_3table_router(gfake, ffake),
            groundings_table=_GT,
            fleets_table=_FT,
            fleet_ids=[_FLEET_A],
            # Architect, Group 2: a real recall cache lists every enrolled VIN in its cohort;
            # the shared fixture lists only _VIN, so car B's recall status read as unknown and
            # the gate (correctly) refused it. The 2.2b stage made this pass by adding the VIN
            # to the cohort inside sim_operator, which weakened the gate; fixed here instead.
            recall_cache_fn=lambda vin: {**_fake_recall_cache(),
                                         "cohort": [{"vin": _VIN}, {"vin": _VIN_B}]},
            health_view_fn=_vin_repaired_view,
        )
        assert paged_calls[0] == 2, "the open index must be read to its last page, once"
        # Both vehicles from the two pages must have been returned (exact vehicle ids)
        updated_keys = {c.kwargs["Key"]["vehicleId"]
                        for c in gfake.update_item.call_args_list}
        assert updated_keys == {_VEHICLE_ID, _VEHICLE_ID_B}, updated_keys


# ---------------------------------------------------------------------------
# TestRunAccepting  (item 4 from architect-check-g1.md)
# ---------------------------------------------------------------------------

class TestRunAccepting:
    """run()-level accepting test: full field assertions on a returned row."""

    _FLEET_ROW = {"fleetId": _FLEET_A, "simOperatorReturnToService": True}

    def test_run_accepting_writes_all_fields(self, monkeypatch):
        """run() with repaired health view must write returnedAt, returnedBySub, returnedByKind,
        and returnEvidence built from the health-view fixture's own values.
        Fails (A) on base: sim_operator doesn't exist."""
        from services.fleet_intelligence import sim_operator  # (A) ImportError on base

        gfake = _extended_groundings_table([_OPEN_FAULT_ROW])
        ffake = _fake_fleets_table([self._FLEET_ROW])
        _clocks(monkeypatch)

        result = sim_operator.run(
            _NOW_DT, _ALWAYS_ENOUGH_TIME,
            table_fn=_3table_router(gfake, ffake),
            groundings_table=_GT,
            fleets_table=_FT,
            fleet_ids=[_FLEET_A],
            recall_cache_fn=lambda vin: _fake_recall_cache(),
            health_view_fn=lambda vin: _FRESH_REPAIRED_VIEW,
        )

        assert result.get("returned") == 1, result

        stored = gfake._store.get((_VEHICLE_ID, _AVX_ACT_1))
        assert stored is not None, "grounding row must be updated in the store"
        assert stored.get("returnedAt") is not None, "returnedAt must be set"
        assert stored.get("returnedBySub") == "simulated-fleet-operator", (
            "returnedBySub must be 'simulated-fleet-operator'"
        )
        assert stored.get("returnedByKind") == "simulated_fleet_operator", (
            "returnedByKind must be 'simulated_fleet_operator'"
        )

        evidence = stored.get("returnEvidence")
        assert evidence is not None, "returnEvidence must be set"
        # Shape: {"codes": {code: {"repairRef", "repairedOn", "lastSeen"}}, "dataAsOf": str}
        # Values must match _FRESH_REPAIRED_VIEW items exactly.
        expected_evidence = {
            "codes": {
                _FAULT_CODE_A: {
                    "repairRef": "WO-12345",
                    "repairedOn": "2026-10-05",
                    "lastSeen": "2026-10-01",
                },
                _FAULT_CODE_B: {
                    "repairRef": "WO-12346",
                    "repairedOn": "2026-10-05",
                    "lastSeen": "2026-10-01",
                },
            },
            "dataAsOf": "2026-10-05",
        }
        assert evidence == expected_evidence, (
            f"returnEvidence must equal health-view fixture values;\n"
            f"  expected: {expected_evidence}\n"
            f"  actual:   {evidence}"
        )
