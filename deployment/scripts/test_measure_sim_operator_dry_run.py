# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""measure_sim_operator_dry_run.py (AVX spec 2026-11-02-fi-ground-book-return D6, task 7.2).

The measurement must write nothing and must count, as "would return", exactly the vehicles the real
stand-in's gate would return. The end-to-end cases run the real FI handler, `sim_operator.run` and
`return_to_service_core` on the stand-in tests' accepting fixtures (fleet row WITHOUT the setting).
"""
from __future__ import annotations

import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

_REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(_REPO))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import measure_sim_operator_dry_run as m  # noqa: E402
import readonly_guard  # noqa: E402
import services.fleet_intelligence.index as _idx  # noqa: E402
from services.fleet_intelligence.tests.test_groundings import _fake_recall_cache  # noqa: E402
from services.fleet_intelligence.tests.test_sim_operator import (  # noqa: E402
    _FLEET_A, _FRESH_REPAIRED_VIEW, _FT, _GT, _OPEN_FAULT_ROW, _VEHICLE_ID, _3table_router, _clocks,
    _extended_groundings_table, _fake_fleets_table,
)

_SETTING_OFF = {"fleetId": _FLEET_A}  # the fleet row as it is before --apply


def _world(monkeypatch, recall=None):
    monkeypatch.setenv("SIM_OPERATOR_FLEET_IDS", _FLEET_A)
    monkeypatch.setenv("GROUNDINGS_TABLE_NAME", _GT)
    monkeypatch.setenv("FLEETS_TABLE_NAME", _FT)
    _clocks(monkeypatch)
    monkeypatch.setattr(_idx, "_load_recall_cache", lambda *, vin=None, **kw: recall or _fake_recall_cache())
    monkeypatch.setattr(_idx, "_health_views", lambda *a, shard=None, **kw: (_FRESH_REPAIRED_VIEW, None))
    gfake = _extended_groundings_table([_OPEN_FAULT_ROW])
    ffake = _fake_fleets_table([_SETTING_OFF])
    return gfake, ffake, _3table_router(gfake, ffake)


class TestEndToEnd:
    def test_counts_the_vehicle_the_gate_would_return_and_writes_nothing(self, monkeypatch):
        gfake, ffake, router = _world(monkeypatch)
        # Control: the real handler on the same world, unwrapped, does nothing (setting off).
        monkeypatch.setattr(_idx, "_table", router)
        assert _idx._handle_sim_operator_return(None)["fleet_setting_off"] == 1
        out = m.measure(_idx, router, _GT, _FT)
        assert out["wouldReturn"] == 1, out
        assert out["errorsByType"] == {"WouldReturn": 1}, out
        assert out["errors"] == 0, "a would-return isn't an error in the result"
        assert out["returned"] == 0 and out["fleet_setting_off"] == 0, out
        assert not gfake._store[(_VEHICLE_ID, _OPEN_FAULT_ROW["actionId"])].get("returnedAt"), "wrote a row"
        assert not ffake.update_item.called and not ffake.put_item.called
        assert _idx._table is router, "measure must restore index._table"

    def test_a_vehicle_the_gate_refuses_is_not_counted(self, monkeypatch):
        _, _, router = _world(monkeypatch, recall=_fake_recall_cache(has_open_do_not_drive=True))
        out = m.measure(_idx, router, _GT, _FT)
        assert out["wouldReturn"] == 0 and out["errorsByType"] == {}, out
        assert sum(out["refused"].values()) == 1, out


class TestWrappers:
    def test_fleets_reads_on_and_refuses_writes(self):
        t = MagicMock()
        t.get_item.return_value = {"Item": {"fleetId": "f"}}
        assert m._FleetsOn(t).get_item(Key={"fleetId": "f"})["Item"][m.SETTING_KEY] is True
        t.get_item.return_value = {}
        assert "Item" not in m._FleetsOn(t).get_item(Key={"fleetId": "x"})
        for op in ("put_item", "update_item", "delete_item", "batch_writer"):
            with pytest.raises(readonly_guard.ReadOnlyViolation):
                getattr(m._FleetsOn(t), op)
        assert not t.update_item.called

    def test_groundings_refuses_writes_before_the_table(self):
        t, would = MagicMock(), set()
        g = m._GroundingsNoWrite(t, would)
        with pytest.raises(m.WouldReturn):
            g.update_item(Key={"vehicleId": "V1", "actionId": "A"})
        for op in ("put_item", "delete_item", "batch_writer"):
            with pytest.raises(readonly_guard.ReadOnlyViolation):
                getattr(g, op)
        assert would == {"V1"} and not t.update_item.called
        g.query(IndexName="x")
        assert t.query.called  # reads pass through


class TestMainGuardsFirst:
    def test_guard_installed_before_any_client(self, monkeypatch):
        order: list = []
        monkeypatch.setattr(readonly_guard, "install_process_guard", lambda: order.append("guard"))
        import boto3

        def _client(*a, **kw):
            order.append("client")
            raise SystemExit("stop")
        monkeypatch.setattr(boto3, "client", _client)
        with pytest.raises(SystemExit):
            m.main(["--stage", "staging", "--region", "us-west-2"])
        assert order == ["guard", "client"], order


_FI_NAME = "cms-staging-ui-FleetIntelligenceFunction6D9D975D-AbCdEf"
_CANARY = "CANARY-ENV-VALUE"


class _FakeLambda:
    """Lambda client: ListFunctions pages and GetFunctionConfiguration with a canary-bearing env."""

    def __init__(self, names: list, env: dict) -> None:
        self._names, self._env = names, env

    def get_paginator(self, op: str) -> "_FakeLambda":
        assert op == "list_functions", op
        return self

    def paginate(self):
        return [{"Functions": [{"FunctionName": n} for n in self._names]}]

    def get_function_configuration(self, *, FunctionName: str) -> dict:
        assert FunctionName == _FI_NAME, FunctionName
        return {"Environment": {"Variables": dict(self._env)}, "Timeout": 900}


def _lambda_env(**extra) -> dict:
    return {"GROUNDINGS_TABLE_NAME": _GT, "FLEETS_TABLE_NAME": _FT, "ADP_STAGE": _CANARY,
            "SOME_SECRET": _CANARY + "-2", **extra}


def _run_main(monkeypatch, capsys, env: dict, names: list | None = None):
    """main() end to end: fake Lambda client, the stand-in world's tables, no real guard or AWS."""
    import os

    import boto3
    _, _, router = _world(monkeypatch)
    monkeypatch.setattr(os, "environ", dict(os.environ))  # main writes the Lambda env into os.environ
    for k in ("SIM_OPERATOR_FLEET_IDS", "GROUNDINGS_TABLE_NAME", "FLEETS_TABLE_NAME"):
        os.environ.pop(k, None)  # main must take these from the Lambda env (or its fallback)
    monkeypatch.setattr(_idx, "_table", router)
    monkeypatch.setattr(readonly_guard, "install_process_guard", lambda: None)
    monkeypatch.setattr(boto3, "client", lambda *a, **kw: _FakeLambda(names or [_FI_NAME, "other-fn"], env))
    m.main(["--stage", "staging", "--region", "us-west-2"])
    return capsys.readouterr(), os.environ


class TestMainEndToEnd:
    def test_one_result_line_no_env_values_tables_wired(self, monkeypatch, capsys):
        captured, _ = _run_main(monkeypatch, capsys, _lambda_env(SIM_OPERATOR_FLEET_IDS=_FLEET_A))
        lines = [ln for ln in captured.out.splitlines() if ln.strip()]
        assert len(lines) == 1, lines  # the handler's EMF record is captured, not printed
        out = __import__("json").loads(lines[0])
        assert (out["wouldReturn"], out["errors"], out["lambdaTimeoutS"]) == (1, 0, 900), out
        assert _CANARY not in captured.out + captured.err

    def test_fleet_ids_fall_back_to_the_template_value(self, monkeypatch, capsys):
        from set_sim_operator_fleets import DEMO_FLEET_IDS
        captured, env = _run_main(monkeypatch, capsys, _lambda_env())  # pre-deploy Lambda: no fleet ids
        assert env["SIM_OPERATOR_FLEET_IDS"] == ",".join(DEMO_FLEET_IDS)
        assert __import__("json").loads(captured.out)["wouldReturn"] == 1, captured.out

    @pytest.mark.parametrize("names", [["other-fn"], [_FI_NAME, _FI_NAME + "2"]])
    def test_exactly_one_fi_function_or_stop(self, monkeypatch, capsys, names):
        with pytest.raises(SystemExit):
            _run_main(monkeypatch, capsys, _lambda_env(), names=names)
