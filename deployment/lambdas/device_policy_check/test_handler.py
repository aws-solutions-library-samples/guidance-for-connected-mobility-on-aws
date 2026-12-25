# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for the daily device policy check Lambda (spec 2026-12-21-v061-s5-s7 T4).

No AWS: the check runs against T2's fakes (``deployment/scripts/tests/test_sim_device_policy.py``)
and the guard tests use botocore Stubbers. The import-layout test for the staged asset lives in
``deployment/stacks/tests/test_device_policy_check_stack.py``.

Mutants run at write time (each made a named test fail, then reverted):
  H1 ALLOWED_WRITES = frozenset()           -> test_guard_admits_put_metric_data_only
  H2 install_process_guard() instead         -> test_guard_admits_put_metric_data_only (PutMetricData refused)
  H3 metric value inverted                   -> test_passing_check_publishes_0, test_failed_check_publishes_1
  H4 except: swallow instead of raise        -> test_check_error_raises_and_writes_no_metric
  H5 expect_narrow=False                     -> test_failed_check_publishes_1, test_check_called_with_narrow_and_not_empty
  H5b allow_empty=True                       -> test_zero_stored_key_certs_fails, test_check_called_with_narrow_and_not_empty
  H6 _clients() before _install_guard()      -> test_guard_installed_before_any_client
  H7 allowlist also admits AttachPrincipalPolicy -> test_guard_admits_put_metric_data_only

Run with (from deployment/):
    .venv/bin/python -m pytest -q lambdas/device_policy_check/test_handler.py
"""
from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path

import boto3
import pytest
from botocore.stub import Stubber

_HERE = Path(__file__).resolve().parent
_SCRIPTS = _HERE.parent.parent / "scripts"
sys.path.insert(0, str(_SCRIPTS))

import readonly_guard  # noqa: E402


def _load(name: str, path: Path):
    spec = importlib.util.spec_from_file_location(name, path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod


handler_mod = _load("_device_policy_check_handler", _HERE / "handler.py")
fakes = _load("_device_policy_check_t2_fakes", _SCRIPTS / "tests" / "test_sim_device_policy.py")

_STAGE = fakes._STAGE
_NS = "CMS/DevicePolicy"


class FakeCW:
    def __init__(self):
        self.calls = []

    def put_metric_data(self, **kw):
        self.calls.append(kw)


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("STAGE", _STAGE)
    monkeypatch.setenv("CERT_TABLE", fakes._TABLE)
    monkeypatch.setenv("METRIC_NAMESPACE", _NS)
    yield
    readonly_guard._uninstall_process_guard_for_tests()


def _wire(monkeypatch, iot, ddb, sm):
    cw = FakeCW()
    order = []
    real_install = handler_mod._install_guard

    def install():
        order.append("guard")
        real_install()

    def clients():
        order.append("clients")
        return iot, ddb, sm, cw

    monkeypatch.setattr(handler_mod, "_install_guard", install)
    monkeypatch.setattr(handler_mod, "_clients", clients)
    return cw, order


def _passing_fleet():
    return fakes._fleet_clients(
        policies={fakes.SCOPED_POLICY_NAME: fakes.render_device_policy(_STAGE),
                  fakes.SIM_POLICY_NAME: fakes.render_sim_policy(_STAGE)},
        attached=fakes._all_holding())


def _metric(cw):
    assert len(cw.calls) == 1
    call = cw.calls[0]
    assert call["Namespace"] == _NS
    (datum,) = call["MetricData"]
    assert datum["MetricName"] == "DevicePolicyCheckFailed"
    assert datum["Dimensions"] == [{"Name": "Stage", "Value": _STAGE}]
    return datum["Value"]


def test_passing_check_publishes_0(monkeypatch):
    iot, ddb, sm = _passing_fleet()
    cw, _ = _wire(monkeypatch, iot, ddb, sm)
    resp = handler_mod.handler({}, None)
    assert _metric(cw) == 0
    assert resp == {"stage": _STAGE, "DevicePolicyCheckFailed": 0}
    assert iot.writes == []


def test_failed_check_publishes_1(monkeypatch):
    """A scoped document that still grants -sim client IDs (the pre-narrowing state) fails (a)."""
    iot, ddb, sm = fakes._fleet_clients(
        policies={fakes.SCOPED_POLICY_NAME: fakes._wide_scoped(_STAGE),
                  fakes.SIM_POLICY_NAME: fakes.render_sim_policy(_STAGE)},
        attached=fakes._all_holding())
    cw, _ = _wire(monkeypatch, iot, ddb, sm)
    assert handler_mod.handler({}, None)["DevicePolicyCheckFailed"] == 1
    assert _metric(cw) == 1


def test_zero_stored_key_certs_fails(monkeypatch):
    """allow_empty is False: an empty stored-key set (e.g. a lost permission) is a failure, not a pass."""
    iot = fakes.FakeIoT(policies={fakes.SCOPED_POLICY_NAME: fakes.render_device_policy(_STAGE),
                                  fakes.SIM_POLICY_NAME: fakes.render_sim_policy(_STAGE)})
    cw, _ = _wire(monkeypatch, iot, fakes.FakeDDB([]), fakes.FakeSM())
    handler_mod.handler({}, None)
    assert _metric(cw) == 1


def test_check_error_raises_and_writes_no_metric(monkeypatch):
    iot, ddb, sm = _passing_fleet()

    def denied(SecretId):
        raise fakes._err("AccessDeniedException", "DescribeSecret")
    sm.describe_secret = denied
    cw, _ = _wire(monkeypatch, iot, ddb, sm)
    with pytest.raises(Exception) as exc:
        handler_mod.handler({}, None)
    assert "AccessDenied" in str(exc.value)
    assert cw.calls == []


def test_check_called_with_narrow_and_not_empty(monkeypatch):
    seen = {}

    def fake_check(iot, ddb, sm, **kw):
        seen.update(kw)
        return 0
    monkeypatch.setattr(handler_mod.sim_device_policy, "check", fake_check)
    cw, _ = _wire(monkeypatch, object(), object(), object())
    handler_mod.handler({}, None)
    assert seen["expect_narrow"] is True
    assert seen["allow_empty"] is False
    assert seen["stage"] == _STAGE and seen["table"] == fakes._TABLE
    assert "sim_client_log_days" not in seen  # (a)+(b) only
    assert callable(seen["out"])


def test_guard_installed_before_any_client(monkeypatch):
    iot, ddb, sm = _passing_fleet()
    _cw, order = _wire(monkeypatch, iot, ddb, sm)
    handler_mod.handler({}, None)
    assert order == ["guard", "clients"]


def test_guard_admits_put_metric_data_only():
    """The real guard, real botocore clients, Stubbers behind it: PutMetricData passes, writes do not."""
    handler_mod._install_guard()
    session = boto3.Session(region_name="us-west-2", aws_access_key_id="x", aws_secret_access_key="x")

    cw = session.client("cloudwatch")
    with Stubber(cw) as st:
        st.add_response("put_metric_data", {})
        cw.put_metric_data(Namespace=_NS, MetricData=[{"MetricName": "DevicePolicyCheckFailed", "Value": 0}])
        st.assert_no_pending_responses()

    iot = session.client("iot")
    with Stubber(iot) as st:
        st.add_response("get_policy", {"policyName": "p", "policyDocument": json.dumps({})},
                        {"policyName": "p"})
        iot.get_policy(policyName="p")  # a read still passes
    for call, kw in [
        (iot.attach_principal_policy, {"policyName": "p", "principal": "arn:x"}),
        (iot.create_policy_version, {"policyName": "p", "policyDocument": "{}", "setAsDefault": True}),
        (session.client("dynamodb").put_item, {"TableName": "t", "Item": {}}),
        (session.client("secretsmanager").put_secret_value, {"SecretId": "s", "SecretString": "x"}),
        (cw.put_metric_alarm, {"AlarmName": "a"}),
    ]:
        with pytest.raises(readonly_guard.ReadOnlyViolation):
            call(**kw)


def test_handler_module_has_only_put_metric_data_as_write():
    assert handler_mod.ALLOWED_WRITES == frozenset({"PutMetricData"})
