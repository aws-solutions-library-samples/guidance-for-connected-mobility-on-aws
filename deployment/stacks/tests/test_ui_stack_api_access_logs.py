# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""cms-<stage>-ui API stage access log (issue 2026-12-14-command-center-latency-client).

``-c apiAccessLogs=true`` (API_ACCESS_LOGS in config/<stage>.env, threaded by GUARD_CTX_FLAGS) gives the API's stage
an access log: one JSON line per request with the authorizer, integration and response latency and the Lambda
request id, and no caller identity. Unset or false: no log group and no AccessLogSetting. A typo fails synth.

MUTANTS (each caught here):
- the parser returning True for any text -> test_bad_values_refused;
- the parser ignoring the value (always off) -> test_on_adds_access_log;
- ``deploy_options=api_deploy_options`` dropped from RestApi -> test_on_adds_access_log;
- ``$context.integrationLatency`` dropped from the format -> test_format_fields;
- ``$context.authorizer.latency`` dropped from the format -> test_format_fields;
- the log group's retention changed from 7 days -> test_on_adds_access_log;
- ``$context.identity.sourceIp`` added to the format -> test_format_logs_no_identity;
- the ``apiAccessLogs`` addition removed from GUARD_CTX_FLAGS -> test_guard_ctx_threads_the_flag.

Run (from deployment/):
    .venv/bin/python -m pytest stacks/tests/test_ui_stack_api_access_logs.py -v
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parent.parent
for _dir in (str(_DEPLOYMENT), str(_HERE.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from stacks.ui_stack import API_ACCESS_LOG_FORMAT, _api_access_logs_enabled  # noqa: E402

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_UI_STACK = f"cms-{_STAGE}-ui"
_MAKEFILE = _DEPLOYMENT / "Makefile"
_HAS_BUILD = (_DEPLOYMENT.parent / "modules/cms_ui/source/frontend/build").is_dir()


@pytest.mark.parametrize("value", [None, "", "  ", "false", "False", " FALSE\n", False])
def test_unset_or_false_is_off(value):
    assert _api_access_logs_enabled(value) is False


@pytest.mark.parametrize("value", ["true", "TRUE", " true\n", True])
def test_true_is_on(value):
    assert _api_access_logs_enabled(value) is True


@pytest.mark.parametrize("value", ["yes", "1", "on", "tru", "true false", 1, 0])
def test_bad_values_refused(value):
    with pytest.raises(ValueError, match="apiAccessLogs must be true or false"):
        _api_access_logs_enabled(value)


def test_format_fields():
    """The fields that split one request's time, and the id that joins it to the Lambda REPORT line."""
    fmt = json.loads(API_ACCESS_LOG_FORMAT)
    for key, var in {
        "requestId": "$context.requestId",
        "resourcePath": "$context.resourcePath",
        "status": "$context.status",
        "responseLatency": "$context.responseLatency",
        "integrationLatency": "$context.integrationLatency",
        "integrationRequestId": "$context.integration.requestId",
        "authorizerLatency": "$context.authorizer.latency",
    }.items():
        assert fmt.get(key) == var, key


def test_format_logs_no_identity():
    """No caller IP, user agent, principal, claims or token reach the log."""
    assert set(re.findall(r"\$context\.[A-Za-z.]+", API_ACCESS_LOG_FORMAT)) == {
        "$context.requestId", "$context.requestTimeEpoch", "$context.httpMethod", "$context.resourcePath",
        "$context.status", "$context.responseLength", "$context.responseLatency", "$context.integrationLatency",
        "$context.integration.status", "$context.integration.requestId", "$context.authorizer.latency",
        "$context.authorize.latency", "$context.authenticate.latency",
    }


def _synth_ui(context: dict) -> dict:
    from aws_cdk import App, Environment  # noqa: PLC0415
    from aws_cdk.assertions import Template  # noqa: PLC0415
    from stacks.ui_stack import UIStack  # noqa: PLC0415

    overrides = {"DEPLOYMENT_STAGE": _STAGE, "DRIVER_SELF_GUARD_ENABLED": "true"}
    saved = {k: os.environ.get(k) for k in overrides}
    os.environ.update(overrides)
    try:
        app = App(context=context)
        stack = UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        return Template.from_stack(stack).to_json()
    finally:
        for key, val in saved.items():
            if val is None:
                os.environ.pop(key, None)
            else:
                os.environ[key] = val


def _of_type(template: dict, cfn_type: str) -> dict:
    return {k: v for k, v in template["Resources"].items() if v["Type"] == cfn_type}


def _api_stage(template: dict) -> dict:
    apis = {k for k, v in _of_type(template, "AWS::ApiGateway::RestApi").items()
            if v["Properties"].get("Name") == f"{_UI_STACK}-api"}
    assert len(apis) == 1
    api = apis.pop()
    stages = [v for v in _of_type(template, "AWS::ApiGateway::Stage").values()
              if v["Properties"].get("RestApiId") == {"Ref": api}]
    assert len(stages) == 1
    return stages[0]


@pytest.fixture(scope="module")
def template_on() -> dict:
    if not _HAS_BUILD:
        pytest.skip("synth needs modules/cms_ui/source/frontend/build (yarn build)")
    return _synth_ui({"apiAccessLogs": "true"})


@pytest.fixture(scope="module")
def template_off() -> dict:
    if not _HAS_BUILD:
        pytest.skip("synth needs modules/cms_ui/source/frontend/build (yarn build)")
    return _synth_ui({})


def _access_log_groups(template: dict) -> dict:
    return {k: v for k, v in _of_type(template, "AWS::Logs::LogGroup").items()
            if v["Properties"].get("LogGroupName") == f"/aws/apigateway/{_UI_STACK}-api-access"}


def test_on_adds_access_log(template_on):
    groups = _access_log_groups(template_on)
    assert len(groups) == 1
    (lg_id, lg), = groups.items()
    assert lg["Properties"]["RetentionInDays"] == 7
    setting = _api_stage(template_on)["Properties"]["AccessLogSetting"]
    assert setting["DestinationArn"] == {"Fn::GetAtt": [lg_id, "Arn"]}
    assert setting["Format"] == API_ACCESS_LOG_FORMAT


def test_on_changes_no_other_stage_setting(template_on, template_off):
    """Only AccessLogSetting differs: no method settings, tracing or throttling ride along."""
    on = dict(_api_stage(template_on)["Properties"])
    off = dict(_api_stage(template_off)["Properties"])
    on.pop("AccessLogSetting")
    on.pop("DeploymentId", None)
    off.pop("DeploymentId", None)
    assert on == off


def test_off_has_no_access_log(template_off):
    assert not _access_log_groups(template_off)
    assert "AccessLogSetting" not in _api_stage(template_off)["Properties"]


@pytest.mark.skipif(not _HAS_BUILD, reason="synth needs modules/cms_ui/source/frontend/build (yarn build)")
def test_synth_refuses_a_bad_value():
    with pytest.raises(ValueError, match="apiAccessLogs must be true or false"):
        _synth_ui({"apiAccessLogs": "yes"})


def _render(tmp_path: Path, target: str, env_lines: list[str]) -> str:
    (tmp_path / "config").mkdir()
    (tmp_path / "config" / "aaltest.env").write_text("\n".join(env_lines) + "\n")
    fakebin = tmp_path / "bin"
    fakebin.mkdir()
    (fakebin / "aws").write_text("#!/bin/sh\necho x\n")
    (fakebin / "aws").chmod(0o755)
    (tmp_path / "Makefile").symlink_to(_MAKEFILE)
    env = {"PATH": f"{fakebin}:/usr/bin:/bin", "HOME": str(tmp_path)}
    res = subprocess.run(
        [shutil.which("make"), "-n", "-C", str(tmp_path), target,
         "DEPLOYMENT_STAGE=aaltest", "AWS_REGION=us-west-2", "AWS_PROFILE=x"],
        capture_output=True, text=True, env=env, timeout=60,
    )
    assert res.returncode == 0, res.stdout[-1500:] + res.stderr[-500:]
    return next(ln for ln in res.stdout.splitlines() if "cdk deploy" in ln and "cms-aaltest-data-processing" in ln)


def test_guard_ctx_threads_the_flag(tmp_path):
    assert "-c apiAccessLogs=true" in _render(tmp_path, "data-processing", ["API_ACCESS_LOGS=true"])


def test_guard_ctx_absent_adds_no_flag(tmp_path):
    line = _render(tmp_path, "data-processing", ["DMS_EVENT_BUS_NAME=bus-x"])
    assert "apiAccessLogs" not in line
    assert "-c dmsEventBusName=bus-x" in line, "the temp env file was not read"


def test_keys_match_on_both_sides():
    src = (_DEPLOYMENT / "stacks" / "ui_stack.py").read_text()
    assert "try_get_context('apiAccessLogs')" in src
    guard = next(ln for ln in _MAKEFILE.read_text().splitlines() if ln.startswith("GUARD_CTX_FLAGS :="))
    assert "s/^API_ACCESS_LOGS=//p" in guard and "-c apiAccessLogs=$$aal" in guard
