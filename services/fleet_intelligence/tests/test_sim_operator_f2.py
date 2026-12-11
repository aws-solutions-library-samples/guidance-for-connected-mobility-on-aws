"""F2 tests: rows_ok_fn gate (W2) and per-run caches / metrics (W3).

Spec `2026-11-02-fi-ground-book-return` review cycle 1 — Fix Group 6-1 F2.

Red-phase failure reasons:
  W2: ``rows_ok_fn`` does not exist yet → campaign row on another partition is CLOSED (bug);
      after the fix the vehicle is refused with ``not_fi_fault`` and NEITHER row is closed.
  W3-metric: ``SimOperatorDeadlineCut`` is not in the EMF record yet.
  W3-exception: no try/except wraps ``sim_operator.run`` in
      ``_handle_sim_operator_return``; exception propagates without an EMF record.
  W3-cache: ``_load_recall_cache`` and ``_health_views`` are called once per vehicle, not
      once per shard; calling the lambda twice for the same VIN hits the loader twice.

Each test has a must-succeed control leg first.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock, call, patch

import pytest

from services.fleet_intelligence.tests.test_sim_operator import (
    _OPEN_FAULT_ROW,
    _AVX_ACT_1,
    _AVX_ACT_2,
    _VEHICLE_ID,
    _FLEET_A,
    _GT,
    _FT,
    _ON,
    _NOW_DT,
    _ALWAYS_ENOUGH_TIME,
    _FRESH_REPAIRED_VIEW,
    _extended_groundings_table,
    _fake_fleets_table,
    _sim_run,
    _3table_router,
    _clocks,
)
import services.fleet_intelligence.index as _idx


# ---------------------------------------------------------------------------
# W2 — rows_ok_fn: check the rows return_to_service will close
# ---------------------------------------------------------------------------

class TestRowsOkFn:
    """The stand-in passes _is_fi_fault_row so return_to_service refuses any vehicle
    whose base-table open rows include a non-FI-fault row (e.g. a campaign row on
    another partition that the fleet GSI query never showed).

    The route passes nothing (rows_ok_fn=None), so route answers are unchanged.
    """

    def test_fault_row_alone_returned_control(self, monkeypatch):
        """Control leg: FI fault row only — vehicle returned, row closed."""
        gfake = _extended_groundings_table([_OPEN_FAULT_ROW])
        result = _sim_run(monkeypatch, gfake, _fake_fleets_table([_ON]), [_FLEET_A])
        assert result.get("returned") == 1, result
        assert gfake._store[(_VEHICLE_ID, _AVX_ACT_1)].get("returnedAt"), \
            "fault row must be closed on control"

    def test_campaign_row_on_another_partition_not_closed(self, monkeypatch):
        """Ported reviewer probe (W2): fault row on demo-lastmile-delivery PLUS a
        campaign row for the same vehicle whose openFleetId is demo-field-service.

        The fleet GSI query for demo-lastmile-delivery sees only the fault row, so the
        eligibility pre-check passes.  return_to_service re-reads the base table and sees
        both rows; rows_ok_fn rejects the campaign row → 409 not_fi_fault, NO write.

        Control must come first: the fault row alone → returned=1.
        """
        # Control: fault row alone → returned
        gfake_ctrl = _extended_groundings_table([_OPEN_FAULT_ROW])
        ctrl = _sim_run(monkeypatch, gfake_ctrl, _fake_fleets_table([_ON]), [_FLEET_A])
        assert ctrl.get("returned") == 1, f"control failed: {ctrl}"

        # Campaign row on a DIFFERENT open-partition (simulates vehicle that just changed
        # fleets, or a recall grounding written just after the GSI read).
        campaign_row = {k: v for k, v in _OPEN_FAULT_ROW.items()
                        if k not in ("reason", "faultCodes")}
        campaign_row.update(
            actionId=_AVX_ACT_2,
            campaignId="24V-001",
            openFleetId="demo-field-service",   # different fleet partition
        )
        gfake = _extended_groundings_table([_OPEN_FAULT_ROW, campaign_row])
        result = _sim_run(monkeypatch, gfake, _fake_fleets_table([_ON]), [_FLEET_A])

        closed = {k[1]: bool(v.get("returnedAt")) for k, v in gfake._store.items()}
        # After fix: vehicle refused, neither row closed.
        assert closed.get(_AVX_ACT_2) is False, (
            f"campaign row must NOT be closed; got closed={closed}"
        )
        assert closed.get(_AVX_ACT_1) is False, (
            f"fault row must also NOT be closed when vehicle is refused; got closed={closed}"
        )
        assert result.get("refused", {}).get("not_fi_fault", 0) == 1, (
            f"expected refused={{not_fi_fault: 1}}; got {result}"
        )
        assert result.get("returned", 0) == 0, result

    def test_route_rows_ok_fn_absent_route_unchanged(self, monkeypatch):
        """The HTTP route passes no rows_ok_fn → route answers unchanged (route can still
        close a fault + campaign row for the same vehicle, matching pre-spec behaviour).
        This test drives return_to_service_core directly without rows_ok_fn and confirms
        the campaign row IS closed (the gate doesn't apply to the route)."""
        campaign_row = {k: v for k, v in _OPEN_FAULT_ROW.items()
                        if k not in ("reason", "faultCodes")}
        campaign_row.update(
            actionId=_AVX_ACT_2,
            campaignId="24V-001",
            openFleetId="demo-field-service",
        )
        gfake = _extended_groundings_table([_OPEN_FAULT_ROW, campaign_row])
        from services.fleet_intelligence.tests.test_groundings import _fake_recall_cache
        _clocks(monkeypatch)
        resp = _idx.return_to_service_core(
            dict(_OPEN_FAULT_ROW),
            "person-sub",
            "operator",
            table_fn=lambda name: gfake,
            groundings_table=_GT,
            recall_cache_fn=lambda v: _fake_recall_cache(),
            health_view_fn=lambda v: _FRESH_REPAIRED_VIEW,
            # rows_ok_fn is intentionally absent → no filter on the route
        )
        # Route has no rows_ok_fn → it closes both rows (same as today)
        assert resp["statusCode"] == 200, resp
        closed = {k[1]: bool(v.get("returnedAt")) for k, v in gfake._store.items()}
        assert closed.get(_AVX_ACT_1) is True and closed.get(_AVX_ACT_2) is True, closed


# ---------------------------------------------------------------------------
# W3 — per-run shard caches
# ---------------------------------------------------------------------------

class TestPerRunCache:
    """_handle_sim_operator_return creates per-shard caches for recall and health.
    Each underlying loader is called at most once per unique shard per run.
    """

    def test_recall_loaded_once_for_same_shard(self, monkeypatch):
        """Calling recall_cache_fn twice with the same VIN loads the cache only once.
        Uses monkeypatch so the patch on _load_recall_cache persists when the lambda
        is called after _handle_sim_operator_return returns.
        """
        monkeypatch.setenv("SIM_OPERATOR_FLEET_IDS", "fleet-1")
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "fake-gt")
        monkeypatch.setenv("FLEETS_TABLE_NAME", "fake-ft")

        captured: dict = {}
        recall_calls: list = []

        from services.fleet_intelligence.tests.test_groundings import _fake_recall_cache
        import services.fleet_intelligence.sim_operator as _sim_mod

        def _capture_run(now, deadline_fn, *, recall_cache_fn, health_view_fn, **kw):
            captured["recall_fn"] = recall_cache_fn
            return {
                "returned": 0, "errors": 0, "refused": {}, "deadline_cut": False,
                "fleet_setting_off": 0, "skipped_not_fi_fault": 0,
            }

        def _fake_recall(*, vin=None, fleet_id=None, **kw):
            recall_calls.append(vin)
            return _fake_recall_cache()

        monkeypatch.setattr(_idx, "_table", MagicMock())
        monkeypatch.setattr(_sim_mod, "run", _capture_run)
        monkeypatch.setattr(_idx, "_load_recall_cache", _fake_recall)

        _idx._handle_sim_operator_return(None)
        assert "recall_fn" in captured, "sim_operator.run must have been called"

        vin = _OPEN_FAULT_ROW["vin"]
        # Call the cached lambda twice with the same VIN (same shard).
        captured["recall_fn"](vin)
        captured["recall_fn"](vin)

        assert len(recall_calls) == 1, (
            f"recall cache must be loaded once per shard; underlying called {len(recall_calls)} times"
        )

    def test_health_loaded_once_for_same_shard(self, monkeypatch):
        """Calling health_view_fn twice with the same VIN loads the view only once."""
        monkeypatch.setenv("SIM_OPERATOR_FLEET_IDS", "fleet-1")
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "fake-gt")
        monkeypatch.setenv("FLEETS_TABLE_NAME", "fake-ft")

        captured: dict = {}
        health_calls: list = []

        import services.fleet_intelligence.sim_operator as _sim_mod

        def _capture_run(now, deadline_fn, *, recall_cache_fn, health_view_fn, **kw):
            captured["health_fn"] = health_view_fn
            return {
                "returned": 0, "errors": 0, "refused": {}, "deadline_cut": False,
                "fleet_setting_off": 0, "skipped_not_fi_fault": 0,
            }

        def _fake_health(group, dataset, *, shard=None, fleet_id=None, **kw):
            health_calls.append(shard)
            return _FRESH_REPAIRED_VIEW, None

        monkeypatch.setattr(_idx, "_table", MagicMock())
        monkeypatch.setattr(_sim_mod, "run", _capture_run)
        monkeypatch.setattr(_idx, "_health_views", _fake_health)

        _idx._handle_sim_operator_return(None)
        assert "health_fn" in captured

        vin = _OPEN_FAULT_ROW["vin"]
        captured["health_fn"](vin)
        captured["health_fn"](vin)

        assert len(health_calls) == 1, (
            f"health view must be loaded once per shard; underlying called {len(health_calls)} times"
        )


# ---------------------------------------------------------------------------
# W3 — deadline_cut metric
# ---------------------------------------------------------------------------

class TestDeadlineCutMetric:
    """_emit_sim_operator_metrics includes SimOperatorDeadlineCut."""

    def test_deadline_cut_true_emits_one(self, capsys):
        """deadline_cut=True in result → SimOperatorDeadlineCut=1 in EMF."""
        _idx._emit_sim_operator_metrics(
            {"returned": 0, "errors": 0, "deadline_cut": True}
        )
        lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
        assert len(lines) == 1
        rec = lines[0]
        assert rec.get("SimOperatorDeadlineCut") == 1, (
            f"expected SimOperatorDeadlineCut=1; got {rec}"
        )
        # Metric must be declared in the schema too
        metric_names = {
            m["Name"]
            for m in rec["_aws"]["CloudWatchMetrics"][0]["Metrics"]
        }
        assert "SimOperatorDeadlineCut" in metric_names, metric_names

    def test_deadline_cut_false_emits_zero(self, capsys):
        """deadline_cut=False or absent → SimOperatorDeadlineCut=0."""
        _idx._emit_sim_operator_metrics(
            {"returned": 2, "errors": 0, "deadline_cut": False}
        )
        lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
        assert len(lines) == 1
        assert lines[0].get("SimOperatorDeadlineCut") == 0

    def test_deadline_cut_absent_emits_zero(self, capsys):
        """deadline_cut not in result (e.g. exception path) → SimOperatorDeadlineCut=0."""
        _idx._emit_sim_operator_metrics({"returned": 0, "errors": 1})
        lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
        assert len(lines) == 1
        assert lines[0].get("SimOperatorDeadlineCut") == 0


# ---------------------------------------------------------------------------
# W3 — exception wrapping
# ---------------------------------------------------------------------------

class TestExceptionWrapping:
    """An exception raised by sim_operator.run must be caught, an EMF record with
    SimOperatorErrors=1 emitted, and the exception re-raised.
    """

    def test_exception_in_run_emits_error_and_reraises(self, monkeypatch, capsys):
        """sim_operator.run raising RuntimeError → SimOperatorErrors=1 in stdout, re-raised."""
        monkeypatch.setenv("SIM_OPERATOR_FLEET_IDS", "fleet-1")
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "fake-gt")
        monkeypatch.setenv("FLEETS_TABLE_NAME", "fake-ft")

        import services.fleet_intelligence.sim_operator as _sim_mod

        def _boom(*a, **kw):
            raise RuntimeError("S3 exploded")

        with patch.object(_idx, "_table", MagicMock()), \
             patch.object(_sim_mod, "run", side_effect=_boom):
            with pytest.raises(RuntimeError, match="S3 exploded"):
                _idx._handle_sim_operator_return(None)

        lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
        assert any(line.get("SimOperatorErrors", 0) >= 1 for line in lines), (
            f"expected SimOperatorErrors≥1 in EMF on exception; got lines: {lines}"
        )

    def test_success_path_does_not_double_emit(self, monkeypatch, capsys):
        """Control: a successful run emits exactly one EMF record."""
        monkeypatch.setenv("SIM_OPERATOR_FLEET_IDS", "fleet-1")
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "fake-gt")
        monkeypatch.setenv("FLEETS_TABLE_NAME", "fake-ft")

        import services.fleet_intelligence.sim_operator as _sim_mod

        def _ok(*a, **kw):
            return {
                "returned": 1, "errors": 0, "refused": {}, "deadline_cut": False,
                "fleet_setting_off": 0, "skipped_not_fi_fault": 0,
            }

        with patch.object(_idx, "_table", MagicMock()), \
             patch.object(_sim_mod, "run", side_effect=_ok):
            result = _idx._handle_sim_operator_return(None)

        assert result.get("status") == "ok"
        lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
        assert len(lines) == 1, f"expected exactly 1 EMF record on success; got {len(lines)}"


# ---------------------------------------------------------------------------
# Architect (F2 read): the per-run caches are keyed by the loaders' own shard rule, so a VIN in
# another shard never gets a neighbour's recall or health view (a wrong view would be a gate
# answered from someone else's data).
# ---------------------------------------------------------------------------

def _two_vins_in_different_shards():
    from services.fleet_intelligence import health_refresh
    a = _OPEN_FAULT_ROW["vin"]
    b = next(f"MRDN00000000{i:05X}" for i in range(1, 4096)
             if health_refresh.vin_shard(f"MRDN00000000{i:05X}") != health_refresh.vin_shard(a))
    return a, b


class TestPerRunCacheIsPerShard:

    def _capture(self, monkeypatch):
        monkeypatch.setenv("SIM_OPERATOR_FLEET_IDS", "fleet-1")
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "fake-gt")
        monkeypatch.setenv("FLEETS_TABLE_NAME", "fake-ft")
        import services.fleet_intelligence.sim_operator as _sim_mod
        captured: dict = {}

        def _capture_run(now, deadline_fn, *, recall_cache_fn, health_view_fn, **kw):
            captured.update(recall=recall_cache_fn, health=health_view_fn)
            return {"returned": 0, "errors": 0, "refused": {}, "deadline_cut": False,
                    "fleet_setting_off": 0, "skipped_not_fi_fault": 0}

        monkeypatch.setattr(_idx, "_table", MagicMock())
        monkeypatch.setattr(_sim_mod, "run", _capture_run)
        return captured

    def test_recall_view_per_shard(self, monkeypatch):
        captured = self._capture(monkeypatch)
        monkeypatch.setattr(_idx, "_load_recall_cache", lambda *, vin=None, **kw: {"loadedFor": vin})
        _idx._handle_sim_operator_return(None)
        a, b = _two_vins_in_different_shards()
        assert captured["recall"](a) == {"loadedFor": a}
        assert captured["recall"](b) == {"loadedFor": b}, "another shard must load its own view"
        assert captured["recall"](a) == {"loadedFor": a}

    def test_health_view_per_shard(self, monkeypatch):
        from services.fleet_intelligence import health_refresh
        captured = self._capture(monkeypatch)
        monkeypatch.setattr(_idx, "_health_views",
                            lambda group, dataset, *, shard=None, **kw: ({"shard": shard}, None))
        _idx._handle_sim_operator_return(None)
        a, b = _two_vins_in_different_shards()
        assert captured["health"](a) == {"shard": health_refresh.vin_shard(a)}
        assert captured["health"](b) == {"shard": health_refresh.vin_shard(b)}


# ---------------------------------------------------------------------------
# Fix Group 6-2 G1 (review cycle 2 backend Suggestions taken)
# ---------------------------------------------------------------------------

class TestRowsOkFnIsPerFleet:
    """The per-fleet opt-in holds for every row the stand-in closes: an FI fault row open
    under another fleet's partition refuses the vehicle, and neither row is closed."""

    def test_fault_row_under_another_fleet_not_closed(self, monkeypatch):
        gfake_ctrl = _extended_groundings_table([_OPEN_FAULT_ROW])
        ctrl = _sim_run(monkeypatch, gfake_ctrl, _fake_fleets_table([_ON]), [_FLEET_A])
        assert ctrl.get("returned") == 1, f"control failed: {ctrl}"

        other = dict(_OPEN_FAULT_ROW, actionId=_AVX_ACT_2, findingId="FINDING-OTHER-FLEET",
                     fleetId="demo-field-service", openFleetId="demo-field-service")
        gfake = _extended_groundings_table([_OPEN_FAULT_ROW, other])
        result = _sim_run(monkeypatch, gfake, _fake_fleets_table([_ON]), [_FLEET_A])

        closed = {k[1]: bool(v.get("returnedAt")) for k, v in gfake._store.items()}
        assert closed == {_AVX_ACT_1: False, _AVX_ACT_2: False}, closed
        assert result.get("refused") == {"not_fi_fault": 1}, result
        assert result.get("returned", 0) == 0, result


class TestCachesLastOneRun:
    """The per-shard caches live for one run only: a warm Lambda's next run loads again, so a
    recall published between runs is seen (a module-scope cache would miss it for 26 h)."""

    def test_second_run_reloads(self, monkeypatch):
        monkeypatch.setenv("SIM_OPERATOR_FLEET_IDS", "fleet-1")
        monkeypatch.setenv("GROUNDINGS_TABLE_NAME", "fake-gt")
        monkeypatch.setenv("FLEETS_TABLE_NAME", "fake-ft")
        import services.fleet_intelligence.sim_operator as _sim_mod
        runs: list = []

        def _capture_run(now, deadline_fn, *, recall_cache_fn, health_view_fn, **kw):
            vin = _OPEN_FAULT_ROW["vin"]
            runs.append((recall_cache_fn(vin), health_view_fn(vin), recall_cache_fn(vin)))
            return {"returned": 0, "errors": 0, "refused": {}, "deadline_cut": False,
                    "fleet_setting_off": 0, "skipped_not_fi_fault": 0}

        loads = {"recall": 0, "health": 0}

        def _recall(*, vin=None, **kw):
            loads["recall"] += 1
            return {"recallRun": loads["recall"]}

        def _health(group, dataset, *, shard=None, **kw):
            loads["health"] += 1
            return {"healthRun": loads["health"]}, None

        monkeypatch.setattr(_idx, "_table", MagicMock())
        monkeypatch.setattr(_sim_mod, "run", _capture_run)
        monkeypatch.setattr(_idx, "_load_recall_cache", _recall)
        monkeypatch.setattr(_idx, "_health_views", _health)

        _idx._handle_sim_operator_return(None)
        _idx._handle_sim_operator_return(None)

        assert runs[0] == ({"recallRun": 1}, {"healthRun": 1}, {"recallRun": 1}), runs
        assert runs[1] == ({"recallRun": 2}, {"healthRun": 2}, {"recallRun": 2}), (
            f"the second run must load its own views; got {runs}")
        assert loads == {"recall": 2, "health": 2}, loads


class TestErrorLogNamesTypeOnly:
    """A per-vehicle exception is logged by type only: a dependency's message can carry secrets."""

    def test_message_not_logged(self, monkeypatch, caplog):
        secret = "token=eyJSECRET.part"

        def _boom(*a, **kw):
            raise RuntimeError(secret)

        monkeypatch.setattr(_idx, "return_to_service_core", _boom)
        gfake = _extended_groundings_table([_OPEN_FAULT_ROW])
        with caplog.at_level("ERROR", logger="services.fleet_intelligence.sim_operator"):
            result = _sim_run(monkeypatch, gfake, _fake_fleets_table([_ON]), [_FLEET_A])
        assert result.get("errors") == 1, result
        logged = "\n".join(r.getMessage() for r in caplog.records)
        assert f"unexpected error returning {_VEHICLE_ID} (RuntimeError)" in logged, logged
        assert secret not in logged and "eyJSECRET" not in logged, logged
        # Fix Group 6-3 (review cycle 3 backend Suggestion 1, mutant r5): no traceback either.
        # `_LOG.exception` keeps the message above and writes the exception text through exc_info.
        assert all(r.exc_info is None for r in caplog.records), [r.exc_info for r in caplog.records]
        assert "eyJSECRET" not in caplog.text, caplog.text
