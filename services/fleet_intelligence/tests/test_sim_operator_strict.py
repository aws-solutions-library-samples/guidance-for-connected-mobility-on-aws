"""Stand-in properties the red file did not pin (architect, Group 2 read of 2.2b).

Spec `2026-11-02-fi-ground-book-return` D5. The 2.2b stage made the paging test pass by adding a
VIN missing from the recall cache's cohort to the cohort inside `sim_operator`, which turns
"recall status unknown" into "no recall" for the stand-in only. These tests pin that the
stand-in passes the recall cache through untouched, that one fleet's read failure is counted
and the rest still run, and the run's EMF record.
"""
from __future__ import annotations

import json

from services.fleet_intelligence.tests.test_groundings import _fake_recall_cache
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
)

_ON = {"fleetId": _FLEET_A, "simOperatorReturnToService": True}


def _run(monkeypatch, recall, fleets=None, fleet_ids=(_FLEET_A,)):
    from services.fleet_intelligence import sim_operator

    gfake = _extended_groundings_table([_OPEN_FAULT_ROW])
    ffake = _fake_fleets_table(fleets if fleets is not None else [_ON])
    _clocks(monkeypatch)
    result = sim_operator.run(
        _NOW_DT, _ALWAYS_ENOUGH_TIME,
        table_fn=_3table_router(gfake, ffake), groundings_table=_GT, fleets_table=_FT,
        fleet_ids=list(fleet_ids), recall_cache_fn=lambda vin: recall,
        health_view_fn=lambda vin: _FRESH_REPAIRED_VIEW,
    )
    return gfake, ffake, result


def test_vin_missing_from_the_recall_cohort_is_refused(monkeypatch):
    gfake, _, result = _run(monkeypatch, _fake_recall_cache())
    assert result["returned"] == 1                                        # control
    gfake, _, result = _run(monkeypatch, {**_fake_recall_cache(), "cohort": []})
    assert result["returned"] == 0
    assert not gfake.update_item.called
    assert sum(result["refused"].values()) == 1, result


def test_one_fleets_read_failure_is_counted_and_the_rest_run(monkeypatch):
    from services.fleet_intelligence import sim_operator

    gfake = _extended_groundings_table([_OPEN_FAULT_ROW])
    ffake = _fake_fleets_table([_ON])
    real_get = ffake.get_item.side_effect

    def get_item(*, Key, **kw):
        if Key["fleetId"] == "FLEET-BROKEN":
            raise RuntimeError("throttled")
        return real_get(Key=Key, **kw)

    ffake.get_item.side_effect = get_item
    _clocks(monkeypatch)
    result = sim_operator.run(
        _NOW_DT, _ALWAYS_ENOUGH_TIME,
        table_fn=_3table_router(gfake, ffake), groundings_table=_GT, fleets_table=_FT,
        fleet_ids=["FLEET-BROKEN", _FLEET_A], recall_cache_fn=lambda vin: _fake_recall_cache(),
        health_view_fn=lambda vin: _FRESH_REPAIRED_VIEW,
    )
    assert result["errors"] == 1 and result["returned"] == 1, result


def test_run_emits_one_emf_record_with_errors(monkeypatch, capsys):
    import services.fleet_intelligence.index as idx

    monkeypatch.setenv("ADP_STAGE", "staging")
    idx._emit_sim_operator_metrics({"returned": 3, "errors": 2})
    lines = [json.loads(x) for x in capsys.readouterr().out.splitlines() if x.startswith("{")]
    assert len(lines) == 1
    rec = lines[0]
    assert rec["SimOperatorErrors"] == 2 and rec["SimOperatorReturned"] == 3
    assert rec["_aws"]["CloudWatchMetrics"][0]["Namespace"] == "CMS/FleetIntelligence"
    assert rec["Stage"] == "staging"
