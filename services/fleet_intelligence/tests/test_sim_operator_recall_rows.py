"""Tests for recall-row support in the sim-operator stand-in (spec D5, task 11.6d).

Covers:
  - Vehicle with only an FI recall row: returned when recall is remedied, refused when blocking.
  - Vehicle with one fault row + one recall row: both rows must pass; gate's answer decides.
  - Predicate refusals: malformed campaignId, missing findingId, missing approverSub,
    non-AVX actionId, reason with another value, another fleet's fleetId → skipped.
  - EMF: SimOperatorRunCompleted is 1 on normal path, 0 on exception path; listed in Metrics
    with same namespace and Stage dimension as SimOperatorErrors; Timestamp is epoch ms near now.

Mutants exercised (R1-R5):
  R1 campaignId check dropped → test_recall_row_malformed_campaign_id_not_touched catches it.
  R2 fleet check dropped      → test_recall_row_wrong_fleet_not_touched catches it.
  R3 accepts any reason       → test_recall_row_reason_other_not_touched catches it.
  R4 SimOperatorRunCompleted always 1 → test_run_completed_0_on_exception catches it.
  R5 new predicate not used in run's eligibility check (recall-only vehicle not returned)
     → test_recall_only_vehicle_returned_when_recall_remedied catches it.
"""
from __future__ import annotations

import json
import time as _time

import pytest

from services.fleet_intelligence.tests.test_groundings import (
    _fake_recall_cache,
    _VEHICLE_ID,
    _VIN,
    _FINDING_ID,
    _APPROVER_SUB,
)
from services.fleet_intelligence.tests.test_sim_operator import (
    _ALWAYS_ENOUGH_TIME,
    _FLEET_A,
    _FRESH_REPAIRED_VIEW,
    _FT,
    _GT,
    _NOW_DT,
    _OPEN_FAULT_ROW,
    _3table_router,
    _clocks,
    _extended_groundings_table,
    _fake_fleets_table,
    _sim_run,
    _AVX_ACT_1,
    _AVX_ACT_2,
)

_ON = {"fleetId": _FLEET_A, "simOperatorReturnToService": True}

# A campaign ID that matches groundings._CAMPAIGN_ID_RE = r"^MRD-\d{4}-\d{3}$"
_CAMPAIGN_ID = "MRD-2024-001"

# A valid FI recall row (no reason, campaignId matching _CAMPAIGN_ID_RE, findingId, approverSub, AVX actionId)
_OPEN_RECALL_ROW: dict = {
    "vehicleId": _VEHICLE_ID,
    "actionId": _AVX_ACT_1,
    "vin": _VIN,
    "fleetId": _FLEET_A,
    "openFleetId": _FLEET_A,
    "campaignId": _CAMPAIGN_ID,
    "findingId": _FINDING_ID,
    "approverSub": _APPROVER_SUB,
    "groundedAt": "2026-11-01T10:00:00+00:00",
}


def _recall_remedied_cache() -> dict:
    """Recall cache with the recall resolved: blocking_recalls returns []."""
    return _fake_recall_cache()  # base fixture has no open recalls


def _recall_blocking_cache() -> dict:
    """Recall cache with an open do-not-drive recall."""
    return _fake_recall_cache(has_open_do_not_drive=True)


def _assert_control_returns_recall(monkeypatch) -> None:
    """Must-succeed leg: recall row alone, recall remedied → returned and row written."""
    gfake = _extended_groundings_table([_OPEN_RECALL_ROW])
    result = _sim_run(
        monkeypatch, gfake, _fake_fleets_table([_ON]), [_FLEET_A],
        recall_cache_fn=lambda vin: _recall_remedied_cache(),
    )
    assert result.get("returned") == 1, result
    assert gfake._store[(_VEHICLE_ID, _AVX_ACT_1)].get("returnedAt"), "control recall leg must write"


# ---------------------------------------------------------------------------
# Basic recall-row scenarios (R5 targeted by test 1)
# ---------------------------------------------------------------------------

class TestRecallRows:
    """Vehicle with an FI recall row: returned when recall is remedied, refused when blocking."""

    def test_recall_only_vehicle_returned_when_recall_remedied(self, monkeypatch):
        """R5 catcher: if the eligibility check still uses _is_fi_fault_row, the recall row
        fails the predicate and skipped_not_fi_fault==1 instead of returned==1.

        recall remedied in cache → core called → row closed with returnedByKind=='simulated_fleet_operator'.
        """
        gfake = _extended_groundings_table([_OPEN_RECALL_ROW])
        result = _sim_run(
            monkeypatch, gfake, _fake_fleets_table([_ON]), [_FLEET_A],
            recall_cache_fn=lambda vin: _recall_remedied_cache(),
        )
        assert result.get("returned") == 1, result
        assert result.get("skipped_not_fi_fault", 0) == 0, result
        stored = gfake._store.get((_VEHICLE_ID, _AVX_ACT_1))
        assert stored is not None
        assert stored.get("returnedAt") is not None, "row must be closed"
        assert stored.get("returnedByKind") == "simulated_fleet_operator", stored

    def test_recall_still_blocking_not_returned_is_refused(self, monkeypatch):
        """Recall still open → gate returns 409 open_safety_recall; counted as refused, not error.

        Control first: recall remedied → returned.
        """
        _assert_control_returns_recall(monkeypatch)
        gfake = _extended_groundings_table([_OPEN_RECALL_ROW])
        result = _sim_run(
            monkeypatch, gfake, _fake_fleets_table([_ON]), [_FLEET_A],
            recall_cache_fn=lambda vin: _recall_blocking_cache(),
        )
        assert result.get("returned", 0) == 0, result
        assert result.get("errors", 0) == 0, result
        assert result.get("skipped_not_fi_fault", 0) == 0, result
        assert sum(result.get("refused", {}).values()) == 1, result
        assert not gfake.update_item.called, "row must not be closed when recall is blocking"

    def test_fault_row_and_recall_row_both_required(self, monkeypatch):
        """Vehicle with one FI fault row (AVX-ACT-1) and one FI recall row (AVX-ACT-2):
        both must pass the predicate; gate's answer (recall remedied) decides → returned.

        Control: fault row alone → returned (existing behaviour still passes).
        """
        _assert_control_returns_recall(monkeypatch)

        recall_row = {**_OPEN_RECALL_ROW, "actionId": _AVX_ACT_2}
        gfake = _extended_groundings_table([_OPEN_FAULT_ROW, recall_row])
        result = _sim_run(
            monkeypatch, gfake, _fake_fleets_table([_ON]), [_FLEET_A],
            recall_cache_fn=lambda vin: _recall_remedied_cache(),
        )
        # Both rows eligible, recall remedied → returned; both rows closed
        assert result.get("returned") == 1, result
        stored_fault = gfake._store.get((_VEHICLE_ID, _AVX_ACT_1))
        stored_recall = gfake._store.get((_VEHICLE_ID, _AVX_ACT_2))
        assert stored_fault is not None and stored_fault.get("returnedAt"), "fault row must be closed"
        assert stored_recall is not None and stored_recall.get("returnedAt"), "recall row must be closed"


# ---------------------------------------------------------------------------
# Predicate refusals (R1, R2, R3 targeted)
# ---------------------------------------------------------------------------

class TestRecallRowPredicateRefusals:
    """Each malformed variant of a recall row leaves the vehicle untouched (skipped_not_fi_fault)."""

    def _run_with_row(self, monkeypatch, row: dict):
        gfake = _extended_groundings_table([row])
        result = _sim_run(
            monkeypatch, gfake, _fake_fleets_table([_ON]), [_FLEET_A],
            recall_cache_fn=lambda vin: _recall_remedied_cache(),
        )
        return gfake, result

    def test_recall_row_malformed_campaign_id_not_touched(self, monkeypatch):
        """R1 catcher: if campaignId check is dropped, this row passes and vehicle is returned.

        campaignId not matching _CAMPAIGN_ID_RE → skipped_not_fi_fault.
        """
        _assert_control_returns_recall(monkeypatch)
        bad = {**_OPEN_RECALL_ROW, "campaignId": "24V-INVALID"}
        gfake, result = self._run_with_row(monkeypatch, bad)
        assert result.get("skipped_not_fi_fault") == 1, result
        assert result.get("returned", 0) == 0, result
        assert not gfake.update_item.called

    def test_recall_row_wrong_fleet_not_touched(self, monkeypatch):
        """R2 catcher: if fleet check is dropped, this row passes and vehicle is returned.

        fleetId != run's fleet → skipped_not_fi_fault (rows_ok_fn rejects it at the gate).
        """
        _assert_control_returns_recall(monkeypatch)
        bad = {**_OPEN_RECALL_ROW, "fleetId": "another-fleet-entirely",
               "openFleetId": _FLEET_A}  # GSI still in our fleet, base-table row is not
        gfake, result = self._run_with_row(monkeypatch, bad)
        # The eligibility pre-check passes (fleetId mismatch is in rows_ok_fn, not the pre-check);
        # rows_ok_fn refuses → 409 not_fi_fault or skipped_not_fi_fault.
        # Either way: no write, returned==0.
        assert result.get("returned", 0) == 0, result
        assert not gfake.update_item.called

    def test_recall_row_reason_other_not_touched(self, monkeypatch):
        """R3 catcher: if reason check accepts any value, 'manual' would pass.

        reason='manual' (not 'fault', not None, not 'recall') → skipped_not_fi_fault.
        """
        _assert_control_returns_recall(monkeypatch)
        bad = {**_OPEN_RECALL_ROW, "reason": "manual"}
        gfake, result = self._run_with_row(monkeypatch, bad)
        assert result.get("skipped_not_fi_fault") == 1, result
        assert result.get("returned", 0) == 0, result
        assert not gfake.update_item.called

    def test_recall_row_missing_finding_id_not_touched(self, monkeypatch):
        """Missing findingId → skipped_not_fi_fault."""
        _assert_control_returns_recall(monkeypatch)
        bad = {k: v for k, v in _OPEN_RECALL_ROW.items() if k != "findingId"}
        gfake, result = self._run_with_row(monkeypatch, bad)
        assert result.get("skipped_not_fi_fault") == 1, result
        assert not gfake.update_item.called

    def test_recall_row_missing_approver_sub_not_touched(self, monkeypatch):
        """Missing approverSub → skipped_not_fi_fault."""
        _assert_control_returns_recall(monkeypatch)
        bad = {k: v for k, v in _OPEN_RECALL_ROW.items() if k != "approverSub"}
        gfake, result = self._run_with_row(monkeypatch, bad)
        assert result.get("skipped_not_fi_fault") == 1, result
        assert not gfake.update_item.called

    def test_recall_row_non_avx_action_id_not_touched(self, monkeypatch):
        """Non-AVX actionId → skipped_not_fi_fault."""
        _assert_control_returns_recall(monkeypatch)
        bad = {**_OPEN_RECALL_ROW, "actionId": "ACTION-LEGACY-001"}
        gfake, result = self._run_with_row(monkeypatch, bad)
        assert result.get("skipped_not_fi_fault") == 1, result
        assert not gfake.update_item.called


# ---------------------------------------------------------------------------
# EMF: SimOperatorRunCompleted (R4 targeted)
# ---------------------------------------------------------------------------

class TestEmfRunCompleted:
    """SimOperatorRunCompleted is in the EMF record: 1 after a normal run, 0 on exception path."""

    def test_run_completed_1_after_normal_run(self, monkeypatch, capsys):
        """R5 double-check and EMF check: after a successful run the EMF record carries
        SimOperatorRunCompleted=1 in both the metric value and the Metrics list."""
        import services.fleet_intelligence.index as idx

        monkeypatch.setenv("ADP_STAGE", "staging")
        idx._emit_sim_operator_metrics({"returned": 1, "errors": 0, "deadline_cut": False}, 1)
        lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
        assert len(lines) == 1, lines
        rec = lines[0]
        assert rec["SimOperatorRunCompleted"] == 1, rec
        # Listed in Metrics with same namespace and Stage dimension as SimOperatorErrors
        cw_metrics = rec["_aws"]["CloudWatchMetrics"][0]
        assert cw_metrics["Namespace"] == "CMS/FleetIntelligence", cw_metrics
        assert cw_metrics["Dimensions"] == [["Stage"]], cw_metrics
        metric_names = [m["Name"] for m in cw_metrics["Metrics"]]
        assert "SimOperatorRunCompleted" in metric_names, metric_names
        assert "SimOperatorErrors" in metric_names, metric_names
        assert rec["Stage"] == "staging"

    def test_run_completed_0_on_exception_path(self, monkeypatch, capsys):
        """R4 catcher: if SimOperatorRunCompleted is always 1, this assertion fails.

        Exception path passes run_completed=0 → SimOperatorRunCompleted must be 0.
        """
        import services.fleet_intelligence.index as idx

        monkeypatch.setenv("ADP_STAGE", "staging")
        # Mimics the except branch: _emit_sim_operator_metrics({...}, 0)
        idx._emit_sim_operator_metrics({"returned": 0, "errors": 1, "deadline_cut": False}, 0)
        lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
        assert len(lines) == 1, lines
        rec = lines[0]
        assert rec["SimOperatorRunCompleted"] == 0, (
            f"exception path must emit SimOperatorRunCompleted=0; got {rec['SimOperatorRunCompleted']}"
        )

    def test_emf_timestamp_is_epoch_ms_near_now(self, monkeypatch, capsys):
        """Timestamp field is epoch milliseconds within 5 s of real time."""
        import services.fleet_intelligence.index as idx

        idx._emit_sim_operator_metrics({"returned": 0, "errors": 0}, 0)
        lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
        assert len(lines) == 1
        ts = lines[0]["_aws"]["Timestamp"]
        now_ms = int(_time.time() * 1000)
        assert abs(ts - now_ms) < 5000, f"Timestamp {ts} is not near now ({now_ms})"


# ---------------------------------------------------------------------------
# Remedied-control suggestion: cache has the grounded campaign's own row with
# remedied=True — proves the path D10g describes, not just "nothing blocks".
# ---------------------------------------------------------------------------

class TestRecallRemiedControl:
    """Recall row returned when the cache carries the campaign row with remedied=True.

    Spec D10g: ADP marks the row remedied after the recall is serviced; the stand-in
    must close the grounding in that case. The existing _recall_remedied_cache() has NO
    row for the campaign at all — it proves "nothing blocks", not "this campaign is remedied".
    """

    def _remedied_cache(self) -> dict:
        """Cache with the grounded campaign's own row present and remedied=True."""
        from services.fleet_intelligence.tests.test_groundings import _COMPUTED_AT
        return {
            "computed_at": _COMPUTED_AT,
            "cohort": [{"vin": _VIN}],
            "vehicle_status": [{
                "campaign_id": _CAMPAIGN_ID,
                "vin": _VIN,
                "match_basis": "POPULATION",
                "remedied": True,   # ← explicitly remedied, not absent
            }],
            "campaigns": [{
                "campaign_id": _CAMPAIGN_ID,
                "recall_class": "safety",
                "do_not_drive": True,
                "park_outside": False,
                "safety_text": "Do not drive until the recall is remedied.",
            }],
            "fleet_summary": [],  # required by load_recall_cache validation
        }

    def test_recall_remedied_in_cache_row_returned(self, monkeypatch):
        """Cache has the campaign row with remedied=True → blocking_recalls returns [] → returned.

        This is distinct from the default _recall_remedied_cache() which has no vehicle_status
        row at all. Here the row exists but is marked remedied, matching the ADP D10g path.
        """
        _assert_control_returns_recall(monkeypatch)

        gfake = _extended_groundings_table([_OPEN_RECALL_ROW])
        result = _sim_run(
            monkeypatch, gfake, _fake_fleets_table([_ON]), [_FLEET_A],
            recall_cache_fn=lambda vin: self._remedied_cache(),
        )
        assert result.get("returned") == 1, result
        assert result.get("refused", {}) == {}, result
        stored = gfake._store.get((_VEHICLE_ID, _AVX_ACT_1))
        assert stored is not None and stored.get("returnedAt"), (
            "row must be closed when the campaign is remedied in the cache"
        )
        assert stored.get("returnedByKind") == "simulated_fleet_operator", stored


# ---------------------------------------------------------------------------
# W2 — drive _handle_sim_operator_return; assert SimOperatorRunCompleted is 0 and 1
# ---------------------------------------------------------------------------

class TestHandleSimOperatorReturnEmf:
    """Drive index._handle_sim_operator_return with sim_operator.run raising and returning.
    Assert the printed EMF record's SimOperatorRunCompleted is 0 on exception and 1 on success.

    Mutation 2 guard: if the except branch emits run_completed=1, test_exception_run_completed_0 fails.
    """

    def _setup(self, monkeypatch, run_fn):
        """Set env vars and patch _table + sim_operator.run."""
        import services.fleet_intelligence.index as _idx
        import services.fleet_intelligence.sim_operator as _sim_mod

        monkeypatch.setenv("SIM_OPERATOR_FLEET_IDS", "demo-lastmile-delivery")
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "fake-gt")
        monkeypatch.setenv("FLEETS_TABLE_NAME", "fake-ft")
        monkeypatch.setenv("ADP_STAGE", "staging")

        from unittest.mock import MagicMock
        monkeypatch.setattr(_idx, "_table", MagicMock())
        monkeypatch.setattr(_sim_mod, "run", run_fn)
        return _idx

    def test_exception_run_completed_0(self, monkeypatch, capsys):
        """Mutation 2 catch: except branch must emit SimOperatorRunCompleted=0.
        Mutation: emit 1 → this assertion fails.
        """
        import pytest
        import json as _json

        def _boom(*a, **kw):
            raise RuntimeError("synthetic failure")

        idx = self._setup(monkeypatch, _boom)

        with pytest.raises(RuntimeError, match="synthetic failure"):
            idx._handle_sim_operator_return(None)

        lines = [_json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
        emf = [l for l in lines if "SimOperatorRunCompleted" in l]
        assert emf, f"exception path must emit an EMF record with SimOperatorRunCompleted; got {lines}"
        assert emf[0]["SimOperatorRunCompleted"] == 0, (
            f"except branch must emit SimOperatorRunCompleted=0; got {emf[0]['SimOperatorRunCompleted']}"
        )

    def test_success_run_completed_1(self, monkeypatch, capsys):
        """Normal return emits SimOperatorRunCompleted=1."""
        import json as _json

        def _ok(*a, **kw):
            return {
                "returned": 1, "errors": 0, "refused": {}, "deadline_cut": False,
                "fleet_setting_off": 0, "skipped_not_fi_fault": 0,
            }

        idx = self._setup(monkeypatch, _ok)
        result = idx._handle_sim_operator_return(None)
        assert result.get("status") == "ok", result

        lines = [_json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
        emf = [l for l in lines if "SimOperatorRunCompleted" in l]
        assert emf, f"success path must emit an EMF record with SimOperatorRunCompleted; got {lines}"
        assert emf[0]["SimOperatorRunCompleted"] == 1, (
            f"success path must emit SimOperatorRunCompleted=1; got {emf[0]['SimOperatorRunCompleted']}"
        )
