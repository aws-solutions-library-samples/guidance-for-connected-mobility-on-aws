# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth tests for ``cms-<stage>-device-policy-check`` (spec 2026-12-21-v061-s5-s7 T4).

Pins:
  * The role makes no write except ``cloudwatch:PutMetricData`` (namespace condition exactly
    ``CMS/DevicePolicy``) and ``logs:CreateLogStream``/``PutLogEvents`` on the function's own log
    group. Every other action is a read (Get/List/Describe/Scan), on the exact resources the
    check needs. No managed policies, no wildcard action.
  * Alarm: actions non-empty (the stack's own topic), TreatMissingData breaching, covers both
    ``DevicePolicyCheckFailed`` and the function's ``Errors``.
  * Second alarm ``-not-run``: ``AWS/Lambda`` ``Invocations`` Sum < 1 over 26 h, missing data breaching,
    same topic (a reserved namespace, so posting ``DevicePolicyCheckFailed=0`` can't hold it at OK).
  * Topic encrypted with the stack's own key; email subscription only when the context is set.
  * Topic policy and KMS key policy (security review c1 Warning): the only Allow to anyone but the
    account root is ``{"Service": "cloudwatch.amazonaws.com"}``, with ``aws:SourceAccount`` = this
    account and ``aws:SourceArn`` = exactly this stack's two alarm ARNs; the topic keeps
    ``DenyNonTlsPublish``.
  * Daily rule targets the function; Python 3.12; account-region names; region-suffixed role.
  * The staged asset holds byte copies of the three modules and imports from them alone.

Mutants run at write time (each made a named test fail, then reverted):
  S1 add "iot:AttachPrincipalPolicy" to ReadDevicePolicies        -> test_role_has_no_write_action
  S2 drop the PutMetricData namespace condition                    -> test_put_metric_data_is_namespace_scoped
  S3 PutLogEvents on "*"                                           -> test_log_writes_only_on_own_log_group
  S4 treat_missing_data NOT_BREACHING                              -> test_alarm_missing_data_breaching
  S5 drop add_alarm_action                                         -> test_alarm_actions_non_empty
  S6 alarm metric = failed only (no errors)                        -> test_alarm_covers_failed_and_errors
  S7 DescribeSecret on secret:*                                    -> test_read_resources_are_exact
  S8 add "dynamodb:PutItem" beside Scan                           -> test_role_has_no_write_action
  S9 add "secretsmanager:GetSecretValue" (a Get, not granted)      -> test_role_has_no_write_action
  Security review c1 (each in the stack, test run, reverted):
  P1 combined: drop SourceArn+SourceAccount from the KMS and topic statements, topic principal
     AnyPrincipal()                                                -> test_topic_policy_..., test_key_policy_...
  P2 drop both conditions from the KMS statement only              -> test_key_policy_allows_only_root_and_the_alarms
  P3 drop both conditions from the topic statement only            -> test_topic_policy_allows_only_the_alarms_over_tls
  P4 topic publish principal AnyPrincipal() only                   -> test_topic_policy_allows_only_the_alarms_over_tls
  P5 not-run alarm treat_missing_data NOT_BREACHING                 -> test_not_run_alarm_on_invocations
  P6 drop the DenyNonTlsPublish statement                          -> test_topic_policy_..., test_topic_encrypted_...
  P7 SourceArn list back to the failed alarm only                  -> test_topic_policy_..., test_key_policy_...

Run with (from deployment/):
    .venv/bin/python -m pytest -q stacks/tests/test_device_policy_check_stack.py
"""
from __future__ import annotations

import filecmp
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
for _d in (str(_DEPLOYMENT), str(_STACKS)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_NS = "CMS/DevicePolicy"
_FN = f"cms-{_STAGE}-device-policy-check"
_ALARM_ARNS = sorted(f"arn:aws:cloudwatch:{_REGION}:{_ACCOUNT}:alarm:cms-{_STAGE}-device-policy-check-{s}"
                     for s in ("failed", "not-run"))
_CW_PRINCIPAL = {"Service": "cloudwatch.amazonaws.com"}
_TABLE = f"cms-{_STAGE}-storage-vehicle-certificates"

#: Independent restatement of what the role may hold.
_READS = {
    "iot:GetPolicy": [f"arn:aws:iot:{_REGION}:{_ACCOUNT}:policy/CMS-Vehicle-IoT-Policy-Scoped",
                      f"arn:aws:iot:{_REGION}:{_ACCOUNT}:policy/CMS-Vehicle-IoT-Policy-Sim"],
    "iot:DescribeCertificate": [f"arn:aws:iot:{_REGION}:{_ACCOUNT}:cert/*"],
    "iot:ListAttachedPolicies": ["*"],
    "dynamodb:Scan": [f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_TABLE}"],
    "secretsmanager:DescribeSecret": [
        f"arn:aws:secretsmanager:{_REGION}:{_ACCOUNT}:secret:cms/{_STAGE}/vehicle-cert/*"],
}
_READ_VERBS = ("Get", "List", "Describe", "Scan")
_WRITES = {"cloudwatch:PutMetricData", "logs:CreateLogStream", "logs:PutLogEvents"}


def _synth(context: dict | None = None):
    from aws_cdk import App, Environment
    from aws_cdk.assertions import Template

    from stacks.device_policy_check_stack import DevicePolicyCheckStack

    app = App(context=context or {})
    stack = DevicePolicyCheckStack(app, f"cms-{_STAGE}-device-policy-check", stage=_STAGE,
                                   env=Environment(account=_ACCOUNT, region=_REGION))
    return stack, Template.from_stack(stack)


@pytest.fixture(scope="module")
def synth():
    stack, template = _synth()
    return stack, template.to_json()


def _resolve(value, tpl):
    """Flatten the Fn::Join / Ref / pseudo-parameter shapes used here to strings."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        if "Fn::Join" in value:
            sep, parts = value["Fn::Join"]
            return sep.join(_resolve(p, tpl) for p in parts)
        if "Ref" in value:
            return {"AWS::Partition": "aws", "AWS::Region": _REGION,
                    "AWS::AccountId": _ACCOUNT}.get(value["Ref"], f"<Ref {value['Ref']}>")
        if "Fn::GetAtt" in value:
            return f"<GetAtt {'.'.join(value['Fn::GetAtt'])}>"
    return json.dumps(value)


def _of_type(tpl, typ):
    return {k: v for k, v in tpl["Resources"].items() if v["Type"] == typ}


def _role(tpl):
    (lid, role), = _of_type(tpl, "AWS::IAM::Role").items()
    return lid, role


def _role_statements(tpl):
    lid, role = _role(tpl)
    stmts = []
    for p in role["Properties"].get("Policies", []):
        stmts += p["PolicyDocument"]["Statement"]
    for pol in _of_type(tpl, "AWS::IAM::Policy").values():
        if {"Ref": lid} in pol["Properties"]["Roles"]:
            stmts += pol["Properties"]["PolicyDocument"]["Statement"]
    return stmts


def _actions(st):
    a = st.get("Action", [])
    return a if isinstance(a, list) else [a]


def _resources(st, tpl):
    r = st.get("Resource", [])
    return sorted(_resolve(x, tpl) for x in (r if isinstance(r, list) else [r]))


def _log_group_arn(tpl):
    (lid, _lg), = _of_type(tpl, "AWS::Logs::LogGroup").items()
    return f"<GetAtt {lid}.Arn>"


# ── IAM ────────────────────────────────────────────────────────────────────

def test_role_has_no_write_action(synth):
    _stack, tpl = synth
    stmts = _role_statements(tpl)
    assert stmts
    for st in stmts:
        assert st["Effect"] == "Allow"
        assert "NotAction" not in st and "NotResource" not in st
        for action in _actions(st):
            assert "*" not in action, f"wildcard action {action}"
            verb = action.split(":", 1)[1]
            assert verb.startswith(_READ_VERBS) or action in _WRITES, f"write action in role: {action}"
    acts = {a for st in stmts for a in _actions(st)}
    assert acts == set(_READS) | _WRITES


def test_role_has_no_managed_policy_and_region_suffixed_name(synth):
    _stack, tpl = synth
    _lid, role = _role(tpl)
    assert "ManagedPolicyArns" not in role["Properties"]
    assert role["Properties"]["RoleName"] == f"cms-{_STAGE}-device-policy-check-{_REGION}"


def test_read_resources_are_exact(synth):
    _stack, tpl = synth
    for st in _role_statements(tpl):
        for action in _actions(st):
            if action in _READS:
                assert _resources(st, tpl) == sorted(_READS[action]), action
                assert "Condition" not in st


def test_put_metric_data_is_namespace_scoped(synth):
    _stack, tpl = synth
    (st,) = [s for s in _role_statements(tpl) if "cloudwatch:PutMetricData" in _actions(s)]
    assert _actions(st) == ["cloudwatch:PutMetricData"]
    assert st["Condition"] == {"StringEquals": {"cloudwatch:namespace": _NS}}


def test_log_writes_only_on_own_log_group(synth):
    _stack, tpl = synth
    (st,) = [s for s in _role_statements(tpl) if any(a.startswith("logs:") for a in _actions(s))]
    assert sorted(_actions(st)) == ["logs:CreateLogStream", "logs:PutLogEvents"]
    assert _resources(st, tpl) == [_log_group_arn(tpl)]
    (lg,) = _of_type(tpl, "AWS::Logs::LogGroup").values()
    assert lg["Properties"]["LogGroupName"] == f"/aws/lambda/{_FN}"


# ── Alarm and topic ────────────────────────────────────────────────────────

def _alarm(tpl, suffix="failed"):
    (alarm,) = [a for a in _of_type(tpl, "AWS::CloudWatch::Alarm").values()
                if a["Properties"]["AlarmName"] == f"cms-{_STAGE}-device-policy-check-{suffix}"]
    return alarm["Properties"]


def test_exactly_two_alarms(synth):
    _stack, tpl = synth
    names = sorted(a["Properties"]["AlarmName"] for a in _of_type(tpl, "AWS::CloudWatch::Alarm").values())
    assert names == [f"cms-{_STAGE}-device-policy-check-{s}" for s in ("failed", "not-run")]


def _topic_lid(tpl):
    (lid,) = _of_type(tpl, "AWS::SNS::Topic").keys()
    return lid


def test_alarm_actions_non_empty(synth):
    _stack, tpl = synth
    props = _alarm(tpl)
    assert props["AlarmActions"] == [{"Ref": _topic_lid(tpl)}]
    assert props["OKActions"] == [{"Ref": _topic_lid(tpl)}]
    assert props.get("ActionsEnabled", True) is True


def test_alarm_missing_data_breaching(synth):
    _stack, tpl = synth
    props = _alarm(tpl)
    assert props["TreatMissingData"] == "breaching"
    assert props["Threshold"] == 1
    assert props["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
    assert props["AlarmName"] == f"cms-{_STAGE}-device-policy-check-failed"


def test_alarm_covers_failed_and_errors(synth):
    _stack, tpl = synth
    metrics = _alarm(tpl)["Metrics"]
    (expr,) = [m for m in metrics if "Expression" in m]
    assert expr["Expression"] == "MAX([failed, errors])" and expr.get("ReturnData", True)
    by_id = {m["Id"]: m["MetricStat"] for m in metrics if "MetricStat" in m}
    assert by_id["failed"]["Metric"]["Namespace"] == _NS
    assert by_id["failed"]["Metric"]["MetricName"] == "DevicePolicyCheckFailed"
    assert by_id["failed"]["Metric"]["Dimensions"] == [{"Name": "Stage", "Value": _STAGE}]
    assert by_id["errors"]["Metric"]["Namespace"] == "AWS/Lambda"
    assert by_id["errors"]["Metric"]["MetricName"] == "Errors"
    assert by_id["errors"]["Stat"] == "Sum"
    # A daily run always lands in one 26 h period; within CloudWatch's 7-day evaluation limit.
    assert {by_id["failed"]["Period"], by_id["errors"]["Period"]} == {26 * 3600}


def test_alarm_description_fits_and_explains_clearing(synth):
    """PutMetricAlarm caps AlarmDescription at 1024 chars; the region appears once, so allow the longest (14)."""
    _stack, tpl = synth
    desc = _resolve(_alarm(tpl)["AlarmDescription"], tpl)
    assert len(desc) - len(_REGION) + 14 <= 1024, len(desc)
    assert "up to 26 h after a fix" in desc
    assert "Redeploy this stack with any iot_device_policy.py change" in desc


def test_topic_encrypted_with_own_key_and_tls_only(synth):
    _stack, tpl = synth
    (topic,) = _of_type(tpl, "AWS::SNS::Topic").values()
    (key_lid,) = _of_type(tpl, "AWS::KMS::Key").keys()
    assert topic["Properties"]["KmsMasterKeyId"] == {"Fn::GetAtt": [key_lid, "Arn"]}
    assert topic["Properties"]["TopicName"] == f"cms-{_STAGE}-device-policy-check-alarms"
    (pol,) = _of_type(tpl, "AWS::SNS::TopicPolicy").values()
    sids = {s.get("Sid") for s in pol["Properties"]["PolicyDocument"]["Statement"]}
    assert {"DenyNonTlsPublish", "AllowCheckAlarmToPublish"} <= sids


def test_not_run_alarm_on_invocations(synth):
    _stack, tpl = synth
    props = _alarm(tpl, "not-run")
    assert props["Namespace"] == "AWS/Lambda" and props["MetricName"] == "Invocations"
    (fn_lid,) = _of_type(tpl, "AWS::Lambda::Function").keys()
    assert props["Dimensions"] == [{"Name": "FunctionName", "Value": {"Ref": fn_lid}}]
    assert props["Statistic"] == "Sum" and props["Period"] == 26 * 3600
    assert props["Threshold"] == 1 and props["ComparisonOperator"] == "LessThanThreshold"
    assert props["EvaluationPeriods"] == 1
    assert props["TreatMissingData"] == "breaching"
    assert props["AlarmActions"] == [{"Ref": _topic_lid(tpl)}]
    assert props["OKActions"] == [{"Ref": _topic_lid(tpl)}]
    assert props.get("ActionsEnabled", True) is True
    desc = _resolve(props["AlarmDescription"], tpl)
    assert len(desc) <= 1024, len(desc)


def _source_arns(cond, tpl):
    v = cond["ArnLike"]["aws:SourceArn"]
    return sorted(_resolve(x, tpl) for x in (v if isinstance(v, list) else [v]))


def _assert_alarm_conditions(st, tpl):
    cond = st.get("Condition", {})
    assert set(cond) == {"ArnLike", "StringEquals"}, cond
    assert cond["StringEquals"] == {"aws:SourceAccount": _ACCOUNT}
    assert set(cond["ArnLike"]) == {"aws:SourceArn"}
    assert _source_arns(cond, tpl) == _ALARM_ARNS


def test_topic_policy_allows_only_the_alarms_over_tls(synth):
    _stack, tpl = synth
    (pol,) = _of_type(tpl, "AWS::SNS::TopicPolicy").values()
    topic_ref = {"Ref": _topic_lid(tpl)}
    assert pol["Properties"]["Topics"] == [topic_ref]
    stmts = pol["Properties"]["PolicyDocument"]["Statement"]
    deny = [s for s in stmts if s["Effect"] == "Deny"]
    allow = [s for s in stmts if s["Effect"] == "Allow"]
    assert len(stmts) == len(deny) + len(allow) == 2
    (d,) = deny
    assert d.get("Sid") == "DenyNonTlsPublish"
    assert d["Principal"] == {"AWS": "*"} and d["Action"] == "sns:Publish"
    assert d["Resource"] == topic_ref
    assert d["Condition"] == {"Bool": {"aws:SecureTransport": "false"}}
    (a,) = allow
    assert a["Principal"] == _CW_PRINCIPAL
    assert a["Action"] == "sns:Publish" and a["Resource"] == topic_ref
    assert "NotPrincipal" not in a and "NotAction" not in a
    _assert_alarm_conditions(a, tpl)


def test_key_policy_allows_only_root_and_the_alarms(synth):
    _stack, tpl = synth
    (key,) = _of_type(tpl, "AWS::KMS::Key").values()
    stmts = key["Properties"]["KeyPolicy"]["Statement"]
    assert all(s["Effect"] == "Allow" for s in stmts)
    root = [s for s in stmts if s["Principal"] != _CW_PRINCIPAL]
    cw_ = [s for s in stmts if s["Principal"] == _CW_PRINCIPAL]
    assert len(root) == 1 and len(cw_) == 1 and len(stmts) == 2, stmts
    (r,) = root
    assert _resolve(r["Principal"]["AWS"], tpl) == f"arn:aws:iam::{_ACCOUNT}:root"
    assert "Condition" not in r
    (c,) = cw_
    assert sorted(_actions(c)) == ["kms:Decrypt", "kms:GenerateDataKey*"]
    assert c["Resource"] == "*"
    _assert_alarm_conditions(c, tpl)
    assert key["Properties"]["EnableKeyRotation"] is True


def test_email_subscription_only_with_context():
    _stack, tpl = _synth()
    assert _of_type(tpl.to_json(), "AWS::SNS::Subscription") == {}
    _stack, tpl = _synth({"device_policy_alarm_email": "ops@example.com"})
    (sub,) = _of_type(tpl.to_json(), "AWS::SNS::Subscription").values()
    assert sub["Properties"]["Protocol"] == "email"
    assert sub["Properties"]["Endpoint"] == "ops@example.com"


# ── Function and schedule ──────────────────────────────────────────────────

def test_function_and_daily_rule(synth):
    _stack, tpl = synth
    (fn_lid, fn), = _of_type(tpl, "AWS::Lambda::Function").items()
    p = fn["Properties"]
    assert p["FunctionName"] == _FN
    assert p["Runtime"] == "python3.12"
    assert p["Handler"] == "handler.handler"
    assert p["Environment"]["Variables"] == {"STAGE": _STAGE, "CERT_TABLE": _TABLE, "METRIC_NAMESPACE": _NS}
    (rule,) = _of_type(tpl, "AWS::Events::Rule").values()
    assert rule["Properties"]["Name"] == f"cms-{_STAGE}-device-policy-check-daily"
    assert rule["Properties"]["ScheduleExpression"] == "cron(17 6 * * ? *)"
    (target,) = rule["Properties"]["Targets"]
    assert target["Arn"] == {"Fn::GetAtt": [fn_lid, "Arn"]}


# ── Asset ──────────────────────────────────────────────────────────────────

def test_staged_asset_is_byte_copies_and_imports_from_itself(synth):
    from stacks import device_policy_check_stack as mod

    build = Path(mod.stage_asset())
    assert sorted(p.name for p in build.iterdir()) == sorted(
        ["handler.py", "sim_device_policy.py", "readonly_guard.py", "iot_device_policy.py"])
    for src in (mod.HANDLER_SRC, *mod.BUNDLED_MODULES):
        assert filecmp.cmp(src, build / src.name, shallow=False), src.name

    # As the Lambda runtime loads it: /var/task (the asset root) on sys.path, nothing from the repo.
    probe = (
        "import sys; sys.path.insert(0, sys.argv[1]); import handler, readonly_guard, sim_device_policy, "
        "iot_device_policy; import os; "
        "print(all(os.path.dirname(os.path.abspath(m.__file__)) == sys.argv[1] for m in "
        "(handler, readonly_guard, sim_device_policy, iot_device_policy)))"
    )
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    res = subprocess.run([sys.executable, "-I", "-c", probe, str(build)], cwd="/",
                         capture_output=True, text=True, env=env, timeout=60)
    assert res.returncode == 0, res.stderr
    assert res.stdout.strip() == "True"
