"""A refused agent start leaves the vehicle's running agent alone.

issues/2026-10-05-agent-start-stops-before-cert-check

`_agent_start` stopped the vehicle's running FWE agent before checking its certificate
store, so a start refused with 409 (store out of sync) or 400 (no row) still took the
vehicle offline. The check now runs first; the running agent is stopped only when the
new one is about to start. `fwe_host_refresh` restarts agents through the same function.
"""
from __future__ import annotations

import json
from unittest.mock import MagicMock

import test_cert_delivery as tcd

sl = tcd.sl

RUNNING = "arn:aws:ecs:us-west-2:111:task/cl/agent-running"
START = {"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"}


def _wire(monkeypatch, row):
    mock_ecs = MagicMock()
    tcd._wire_agent_start(monkeypatch, mock_ecs, row)
    monkeypatch.setattr(sl, "_check_running_tasks", lambda vin: RUNNING)
    return mock_ecs


def test_store_out_of_sync_does_not_stop_the_running_agent(monkeypatch):
    row = {k: v for k, v in tcd._MIGRATED_ROW.items() if k not in ("certSecretArn", "certSecretCertificateId")}
    ecs = _wire(monkeypatch, row)
    resp = sl._agent_start(dict(START))
    assert resp["statusCode"] == 409
    assert json.loads(resp["body"]).get("reason") == "certificate_store_out_of_sync"
    ecs.stop_task.assert_not_called()
    ecs.run_task.assert_not_called()


def test_mismatched_certificate_does_not_stop_the_running_agent(monkeypatch):
    ecs = _wire(monkeypatch, {**tcd._MIGRATED_ROW, "certSecretCertificateId": "wrong-cert-id"})
    assert sl._agent_start(dict(START))["statusCode"] == 409
    ecs.stop_task.assert_not_called()


def test_no_certificate_row_does_not_stop_the_running_agent(monkeypatch):
    ecs = _wire(monkeypatch, None)
    assert sl._agent_start(dict(START))["statusCode"] == 400
    ecs.stop_task.assert_not_called()


def test_an_accepted_start_stops_the_old_agent_then_runs_the_new_one(monkeypatch):
    ecs = _wire(monkeypatch, tcd._MIGRATED_ROW)
    resp = sl._agent_start(dict(START))
    assert resp["statusCode"] == 200, resp
    names = [c[0] for c in ecs.mock_calls if c[0] in ("stop_task", "run_task")]
    assert names == ["stop_task", "run_task"]
    assert ecs.stop_task.call_args.kwargs["task"] == RUNNING
