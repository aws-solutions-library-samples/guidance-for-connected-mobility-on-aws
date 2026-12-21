# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""T5.3 Accept: the ``kms:Sign`` reconciliation job's CDK (F4e; D26 W1, D27 W4, D28).

Its own function and role in a nested stack of OtaStack: ``cloudtrail:LookupEvents``, a projected ``dynamodb:Scan``
of the campaigns and bundles tables and ``logs:FilterLogEvents`` on the OTA API log group, nothing else; a
15-minute schedule; ``UnmatchedSign`` and ``ReconcileFailed`` alarms on the OTA alarm topic.

Run:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_ota_sign_reconcile.py -v
"""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
for _dir in (str(_DEPLOYMENT), str(_HERE), str(_DEPLOYMENT.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from services.ota import reconcile  # noqa: E402
from stacks import ota_stack as ota  # noqa: E402
from test_ota_stack_resources import _ACCOUNT, _CLUSTER_ARN, _MSK_NETWORK, _of_type  # noqa: E402

_STAGE, _REGION = "staging", "us-west-2"


@pytest.fixture(scope="module")
def synth():
    from aws_cdk import App, Environment
    from aws_cdk.assertions import Template

    stack = ota.OtaStack(App(), ota.stack_name(_STAGE), stage=_STAGE,
                         env=Environment(account=_ACCOUNT, region=_REGION),
                         msk_cluster_arn=_CLUSTER_ARN, **_MSK_NETWORK)
    return Template.from_stack(stack).to_json(), Template.from_stack(stack.reconcile).to_json()


def _render(x) -> str:
    """CloudFormation value -> string; pseudo parameters resolve, other references render as ``*``."""
    if isinstance(x, str):
        return x
    if isinstance(x, dict) and "Fn::Join" in x:
        sep, parts = x["Fn::Join"]
        return sep.join(_render(p) for p in parts)
    if isinstance(x, dict) and "Ref" in x:
        return {"AWS::Partition": "aws", "AWS::Region": _REGION, "AWS::AccountId": _ACCOUNT}.get(x["Ref"], "*")
    return "*"


def _role(nested) -> dict:
    (role,) = [v["Properties"] for v in _of_type(nested, "AWS::IAM::Role").values()
               if v["Properties"].get("RoleName") == ota.reconcile_role_name(_STAGE, _REGION)]
    return role


def _statements(nested) -> list[dict]:
    lid = next(k for k, v in _of_type(nested, "AWS::IAM::Role").items()
               if v["Properties"].get("RoleName") == ota.reconcile_role_name(_STAGE, _REGION))
    out = []
    for v in _of_type(nested, "AWS::IAM::Policy").values():
        if {"Ref": lid} in v["Properties"]["Roles"]:
            out += v["Properties"]["PolicyDocument"]["Statement"]
    for p in _role(nested).get("Policies") or []:
        out += p["PolicyDocument"]["Statement"]
    return out


def _listify(x) -> list:
    return x if isinstance(x, list) else [x]


def _by_action(nested) -> dict[str, list[dict]]:
    out: dict[str, list[dict]] = {}
    for st in _statements(nested):
        assert st["Effect"] == "Allow", st
        for a in _listify(st["Action"]):
            out.setdefault(a, []).append(st)
    return out


# ── IAM ────────────────────────────────────────────────────────────────────

def test_role_holds_only_the_three_read_actions(synth):
    _, nested = synth
    assert set(_by_action(nested)) == {"cloudtrail:LookupEvents", "dynamodb:Scan", "logs:FilterLogEvents"}


def test_role_is_lambda_only_with_basic_execution(synth):
    _, nested = synth
    role = _role(nested)
    trust = role["AssumeRolePolicyDocument"]["Statement"]
    assert [s["Principal"] for s in trust] == [{"Service": "lambda.amazonaws.com"}]
    managed = [_render(m) for m in role["ManagedPolicyArns"]]
    assert managed == ["arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole"]


def test_lookup_events_is_on_star(synth):
    _, nested = synth
    (st,) = _by_action(nested)["cloudtrail:LookupEvents"]
    assert _listify(st["Resource"]) == ["*"] and "Condition" not in st


def test_scan_is_on_the_two_tables_only_and_projected(synth):
    _, nested = synth
    sts = _by_action(nested)["dynamodb:Scan"]
    got = {}
    for st in sts:
        (res,) = [_render(r) for r in _listify(st["Resource"])]
        cond = st["Condition"]
        assert cond["Null"] == {"dynamodb:Attributes": "false"}
        assert cond["StringEqualsIfExists"] == {"dynamodb:Select": "SPECIFIC_ATTRIBUTES"}
        got[res] = set(cond["ForAllValues:StringLike"]["dynamodb:Attributes"])
    base = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/"
    # Literal sets (review cycle 2): widening the stack constant (for example adding "*") must fail here.
    assert got == {base + ota.campaigns_table_name(_STAGE): _ALLOWED_CAMPAIGN_ATTRIBUTES,
                   base + ota.sw_bundles_table_name(_STAGE): _ALLOWED_BUNDLE_ATTRIBUTES}


_ALLOWED_CAMPAIGN_ATTRIBUTES = {"campaignId", "startApproval", "extensionApprovals", "resumeApprovals",
                                "includeLateJoiners", "signLog", "WAVE_READY#*"}
_ALLOWED_BUNDLE_ATTRIBUTES = {"bundleId", "version", "promotionApproval", "signLog"}


def test_iam_projection_is_exactly_what_the_job_projects():
    assert set(reconcile.CAMPAIGN_ATTRIBUTES) | {"WAVE_READY#*"} == set(ota.RECONCILE_CAMPAIGN_ATTRIBUTES)
    assert set(ota.RECONCILE_CAMPAIGN_ATTRIBUTES) == _ALLOWED_CAMPAIGN_ATTRIBUTES
    assert set(reconcile.BUNDLE_ATTRIBUTES) == set(ota.RECONCILE_BUNDLE_ATTRIBUTES) == _ALLOWED_BUNDLE_ATTRIBUTES


def test_filter_log_events_is_on_the_api_log_group_only(synth):
    _, nested = synth
    (st,) = _by_action(nested)["logs:FilterLogEvents"]
    assert [_render(r) for r in _listify(st["Resource"])] == [
        f"arn:aws:logs:{_REGION}:{_ACCOUNT}:log-group:/aws/lambda/{ota.api_function_name(_STAGE)}:*"]


# ── function, schedule, alarms ─────────────────────────────────────────────

def _function(nested) -> tuple[str, dict]:
    ((lid, fn),) = [(k, v["Properties"]) for k, v in _of_type(nested, "AWS::Lambda::Function").items()
                    if v["Properties"].get("FunctionName") == ota.reconcile_function_name(_STAGE)]
    return lid, fn


def test_function_runs_the_reconcile_handler_with_its_config(synth):
    _, nested = synth
    _, fn = _function(nested)
    assert fn["Handler"] == "services.ota.reconcile.handler"
    env = fn["Environment"]["Variables"]
    assert env["OTA_API_ROLE_NAME"] == ota.api_role_name(_STAGE, _REGION)
    assert env["OTA_API_FUNCTION_NAME"] == ota.api_function_name(_STAGE)
    assert env["OTA_API_LOG_GROUP"] == f"/aws/lambda/{ota.api_function_name(_STAGE)}"
    assert env["OTA_CAMPAIGNS_TABLE"] == ota.campaigns_table_name(_STAGE)
    assert env["OTA_BUNDLES_TABLE"] == ota.sw_bundles_table_name(_STAGE)
    assert "OTA_SIGNING_KEY_ARN" in env and "OTA_AUTHORIZATION_KEY_ARN" in env
    assert env["OTA_SIGNING_KEY_ARN"] != env["OTA_AUTHORIZATION_KEY_ARN"]


def test_parent_passes_each_key_to_its_reconcile_setting(synth):
    """C1.2: the nested stack's two key settings are the release key's and the wave-authorization key's ARNs."""
    main, nested = synth
    _, fn = _function(nested)
    env = fn["Environment"]["Variables"]
    refs = {env[s]["Ref"] for s in ("OTA_SIGNING_KEY_ARN", "OTA_AUTHORIZATION_KEY_ARN")}
    (params,) = [v["Properties"]["Parameters"] for v in _of_type(main, "AWS::CloudFormation::Stack").values()
                 if refs <= set((v["Properties"].get("Parameters") or {}))]
    keys = {k for k, v in _of_type(main, "AWS::KMS::Key").items() if v["Properties"].get("KeyUsage") == "SIGN_VERIFY"}

    def key_of(setting: str) -> str:
        ref = env[setting]["Ref"]
        (lid, attr) = params[ref]["Fn::GetAtt"]
        assert attr == "Arn" and lid in keys, (setting, lid)
        return lid
    assert key_of("OTA_SIGNING_KEY_ARN").startswith("OtaSigningKey")
    assert key_of("OTA_AUTHORIZATION_KEY_ARN").startswith("OtaAuthorizationKey")


def test_function_is_not_the_api_function_or_role(synth):
    main, nested = synth
    _, fn = _function(nested)
    api_role_lid = next(k for k, v in _of_type(main, "AWS::IAM::Role").items()
                        if v["Properties"].get("RoleName") == ota.api_role_name(_STAGE, _REGION))
    assert api_role_lid not in json.dumps(fn["Role"])
    assert fn["FunctionName"] != ota.api_function_name(_STAGE)


def test_schedule_every_15_minutes_targets_the_reconcile_function(synth):
    _, nested = synth
    lid, _ = _function(nested)
    (rule,) = [v["Properties"] for v in _of_type(nested, "AWS::Events::Rule").values()]
    assert rule["Name"] == ota.reconcile_rule_name(_STAGE)
    assert rule["ScheduleExpression"] == "rate(15 minutes)"
    (target,) = rule["Targets"]
    assert target["Arn"] == {"Fn::GetAtt": [lid, "Arn"]}
    assert "Input" not in target, "the job reads the scheduled event's time"


def test_two_alarms_on_cms_ota_metrics_to_the_alarm_topic(synth):
    main, nested = synth
    alarms = {v["Properties"]["AlarmName"]: v["Properties"] for v in _of_type(nested, "AWS::CloudWatch::Alarm").values()}
    unmatched, failed = ota.reconcile_alarm_names(_STAGE)
    assert set(alarms) == {unmatched, failed}
    for name, metric, missing in ((unmatched, "UnmatchedSign", "breaching"), (failed, "ReconcileFailed", "notBreaching")):
        a = alarms[name]
        assert (a["Namespace"], a["MetricName"], a["Statistic"]) == ("CMS/Ota", metric, "Sum")
        assert "Dimensions" not in a
        assert a["Threshold"] == 0 and a["ComparisonOperator"] == "GreaterThanThreshold"
        assert a["TreatMissingData"] == missing
        assert len(a["AlarmActions"]) == 1
    (pol,) = [v["Properties"] for v in _of_type(main, "AWS::SNS::TopicPolicy").values()]
    (st,) = [s for s in pol["PolicyDocument"]["Statement"] if s.get("Sid") == "OtaReconcileAlarmsPublish"]
    arns = {_render(x) for x in st["Condition"]["ArnEquals"]["aws:SourceArn"]}
    assert arns == {f"arn:aws:cloudwatch:{_REGION}:{_ACCOUNT}:alarm:{n}" for n in (unmatched, failed)}


def test_no_kms_sign_grant_on_the_reconcile_role(synth):
    _, nested = synth
    for st in _statements(nested):
        assert not any(a.startswith(("kms:", "kafka", "dynamodb:Put", "dynamodb:Update", "dynamodb:Delete",
                                     "dynamodb:Batch", "iot:")) or a == "*" for a in _listify(st["Action"])), st
