# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""OTA audit trail, signer-set detection rules, alarm topic and HaltPropagationMs alarm (SDV OTA v1a, T5.2d).

Spec 2026-12-10-sdv-ota-v1a: D26 W1 (detection), W6 (per-car audit trail, 1-year retention), D27 W4 (rule set,
Lambda prefix match, IAM rules in us-east-1), D30 S9 (HaltPropagationMs alarm at 10 s).

Run:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_ota_detection.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
for _dir in (str(_DEPLOYMENT), str(_HERE)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from stacks import ota_detection as det  # noqa: E402
from stacks import ota_stack as ota  # noqa: E402

_ACCOUNT = "123456789012"  # AWS documentation placeholder
_REGION = "us-west-2"
_STAGE = "staging"
_LONGEST_REGION = "ap-northeast-1"


def _app(context=None):
    from aws_cdk import App
    return App(context=context or {})


def _synth_main(context=None):
    from aws_cdk import Environment
    from aws_cdk.assertions import Template

    stack = ota.OtaStack(_app(context), ota.stack_name(_STAGE), stage=_STAGE,
                         env=Environment(account=_ACCOUNT, region=_REGION))
    return stack, Template.from_stack(stack).to_json(), Template.from_stack(stack.audit_trail).to_json()


def _synth_global():
    from aws_cdk import Environment
    from aws_cdk.assertions import Template

    stack = det.OtaGlobalDetectionStack(
        _app(), det.global_detection_stack_name(_STAGE), stage=_STAGE,
        api_role_name=ota.api_role_name(_STAGE, _REGION),
        env=Environment(account=_ACCOUNT, region=det.GLOBAL_REGION))
    return Template.from_stack(stack).to_json()


@pytest.fixture(scope="module")
def main():
    return _synth_main()


@pytest.fixture(scope="module")
def glob():
    return _synth_global()


def _of_type(tpl, rtype):
    return {k: v for k, v in tpl["Resources"].items() if v["Type"] == rtype}


def _ref(logical):
    return {"Ref": logical}


def _logical(tpl, rtype, pred=lambda v: True):
    hits = [k for k, v in _of_type(tpl, rtype).items() if pred(v)]
    assert len(hits) == 1, f"expected one {rtype}, found {hits}"
    return hits[0]


def _topic(tpl):
    return _logical(tpl, "AWS::SNS::Topic")


def _rules(tpl):
    return {v["Properties"]["Name"]: v["Properties"] for v in _of_type(tpl, "AWS::Events::Rule").values()}


def _detail(rule):
    p = rule["EventPattern"]
    assert p["detail-type"] == ["AWS API Call via CloudTrail"]
    return p["detail"]


def _targets_topic(tpl, rule):
    return [t["Arn"] for t in rule["Targets"]] == [_ref(_topic(tpl))]


# ---------------------------------------------------------------- alarm topic

@pytest.mark.parametrize("which", ["main", "glob"])
def test_topic_has_one_email_subscription_from_ssm(which, request):
    tpl = request.getfixturevalue(which)
    tpl = tpl[1] if isinstance(tpl, tuple) else tpl
    topic = _topic(tpl)
    assert _of_type(tpl, "AWS::SNS::Topic")[topic]["Properties"]["TopicName"] == det.alarm_topic_name(_STAGE)
    assert _of_type(tpl, "AWS::SNS::Topic")[topic]["Properties"]["KmsMasterKeyId"]
    (sub,) = _of_type(tpl, "AWS::SNS::Subscription").values()
    assert sub["Properties"]["Protocol"] == "email"
    assert sub["Properties"]["TopicArn"] == _ref(topic)
    param = sub["Properties"]["Endpoint"]["Ref"]
    assert tpl["Parameters"][param]["Default"] == det.alarm_email_parameter(_STAGE)
    assert tpl["Parameters"][param]["Type"] == "AWS::SSM::Parameter::Value<String>"


def test_topic_key_is_not_the_signing_key(main):
    _, tpl, _ = main
    (props,) = [v["Properties"] for v in _of_type(tpl, "AWS::SNS::Topic").values()]
    key = props["KmsMasterKeyId"]["Fn::GetAtt"][0]
    assert tpl["Resources"][key]["Properties"].get("KeyUsage", "ENCRYPT_DECRYPT") == "ENCRYPT_DECRYPT"


def test_topic_policy_scopes_events_publish_to_the_rules(main):
    _, tpl, _ = main
    (pol,) = _of_type(tpl, "AWS::SNS::TopicPolicy").values()
    stmts = pol["Properties"]["PolicyDocument"]["Statement"]
    (ev,) = [s for s in stmts if s.get("Principal") == {"Service": "events.amazonaws.com"}]
    arns = ev["Condition"]["ArnEquals"]["aws:SourceArn"]
    rule_ids = set(_of_type(tpl, "AWS::Events::Rule"))
    assert {a["Fn::GetAtt"][0] for a in arns} == rule_ids


# ---------------------------------------------------------------- main-region rules

def test_kms_rule(main):
    stack, tpl, _ = main
    rule = _rules(tpl)[f"cms-{_STAGE}-ota-detect-signing-key"]
    d = _detail(rule)
    assert rule["EventPattern"]["source"] == ["aws.kms"]
    assert sorted(d["eventName"]) == sorted(["PutKeyPolicy", "CreateGrant", "DisableKey", "ScheduleKeyDeletion"])
    keys = sorted(k for k, v in _of_type(tpl, "AWS::KMS::Key").items()
                  if v["Properties"].get("KeyUsage") == "SIGN_VERIFY")
    assert len(keys) == 2, "C1.2: the release key and the wave-authorization key"
    assert set(d) == {"eventSource", "eventName", "$or"}, "eventName binds both branches"
    allowed, denied = d["$or"]
    assert sorted(a["Fn::GetAtt"][0] for a in allowed["resources"]["ARN"]) == keys
    assert all(a["Fn::GetAtt"][1] == "Arn" for a in allowed["resources"]["ARN"])
    # A denied KMS call logs no resources: only errorMessage names the key (SDV issue
    # 2026-12-17-ota-key-and-function-rules-miss-denied-probes).
    key_arns = [{"Fn::GetAtt": [k, "Arn"]} for k in
                [a["Fn::GetAtt"][0] for a in allowed["resources"]["ARN"]]]
    assert denied == {"errorCode": [{"exists": True}], "errorMessage": [
        m for k in key_arns for m in (_wild(k, "*on resource: ", " *"), {"suffix": _str(k, "on resource: ")})]}
    assert _targets_topic(tpl, rule)


def test_lambda_function_rule_matches_by_prefix_on_the_api_function(main):
    _, tpl, _ = main
    rule = _rules(tpl)[f"cms-{_STAGE}-ota-detect-api-function"]
    d = _detail(rule)
    assert d["eventName"] == [{"prefix": n} for n in
                              ("UpdateFunctionCode", "UpdateFunctionConfiguration", "UpdateAlias", "PublishVersion")]
    fn = _logical(tpl, "AWS::Lambda::Function",
                  lambda v: v["Properties"].get("FunctionName") == ota.api_function_name(_STAGE))
    assert set(d) == {"eventSource", "eventName", "$or"}, "eventName binds both branches"
    allowed, denied = d["$or"]
    names = allowed["requestParameters"]["functionName"]
    assert names[0] == ota.api_function_name(_STAGE)
    assert names[1] == {"Fn::GetAtt": [fn, "Arn"]}
    assert names[2:] == _function_forms(fn)
    assert denied == _function_resource(fn)
    assert _targets_topic(tpl, rule)


def test_lambda_invoke_path_rule_matches_new_invoke_paths_to_the_api_function(main):
    # Security cycle 1 W3: a new permission, function URL or event source mapping lets a direct caller forge
    # the API Gateway authorizer claims.
    _, tpl, _ = main
    rule = _rules(tpl)[f"cms-{_STAGE}-ota-detect-api-invoke-path"]
    d = _detail(rule)
    assert rule["EventPattern"]["source"] == ["aws.lambda"]
    assert d["eventSource"] == ["lambda.amazonaws.com"]
    assert d["eventName"] == [{"prefix": n} for n in
                              ("AddPermission", "CreateFunctionUrlConfig", "UpdateFunctionUrlConfig",
                               "CreateEventSourceMapping")]
    fn = _logical(tpl, "AWS::Lambda::Function",
                  lambda v: v["Properties"].get("FunctionName") == ota.api_function_name(_STAGE))
    arn = {"Fn::GetAtt": [fn, "Arn"]}
    assert set(d) == {"eventSource", "eventName", "$or"}, "eventName binds both branches"
    allowed, denied = d["$or"]
    assert allowed == {"requestParameters": {"functionName": [ota.api_function_name(_STAGE), arn,
                                                              *_function_forms(fn)]}}
    assert denied == _function_resource(fn)
    assert _targets_topic(tpl, rule)


def test_api_gateway_rule_matches_claim_changing_calls_on_the_ota_rest_api(main):
    # Security cycle 2 W-B: API Gateway configuration sets the authorizer claims the OTA API trusts.
    _, tpl, _ = main
    rule = _rules(tpl)[f"cms-{_STAGE}-ota-detect-api-gateway"]
    d = _detail(rule)
    assert rule["EventPattern"]["source"] == ["aws.apigateway"]
    assert d["eventSource"] == ["apigateway.amazonaws.com"]
    assert sorted(d["eventName"]) == sorted([
        "PutIntegration", "UpdateIntegration", "DeleteIntegration", "PutMethod", "UpdateMethod", "DeleteMethod",
        "CreateAuthorizer", "UpdateAuthorizer", "DeleteAuthorizer", "CreateDeployment", "UpdateStage",
        "PutRestApi", "UpdateRestApi", "CreateResource", "UpdateResource"])
    assert set(d) == {"eventSource", "eventName", "$or"}, "eventName binds both branches"
    allowed, denied = d["$or"]
    api_ids = allowed.get("requestParameters", {}).get("restApiId", [])
    assert len(api_ids) == 1, "the rule must match the OTA REST API id only, not any API"
    api_id = api_ids[0]
    assert allowed == {"requestParameters": {"restApiId": [api_id]}}
    # Denied: "on resource: arn:aws:apigateway:<region>::/restapis/<id>" then "/...", a space or the end.
    path = _str(api_id, "::/restapis/")
    assert denied == {"errorCode": [{"exists": True}], "errorMessage": [
        _wild(path, "*on resource: arn:*", "/*"), _wild(path, "*on resource: arn:*", " *"), {"suffix": path}]}
    (api_lid,) = [k for k, v in tpl["Resources"].items() if v["Type"] == "AWS::ApiGateway::RestApi"]
    assert tpl["Resources"][api_lid]["Properties"]["Name"] == ota.rest_api_name(_STAGE)
    assert api_id == {"Ref": api_lid}, "D32: the rule names OtaStack's own REST API"
    assert "operator acknowledges each deploy" in rule["Description"]
    assert _targets_topic(tpl, rule)


def test_api_gateway_rule_requires_the_api_id():
    from aws_cdk import Stack
    stack = Stack(_app(), "x")
    topic = det.OtaAlarmTopic(stack, "T", stage=_STAGE)
    with pytest.raises(ValueError, match="rest_api_id"):
        det.add_main_region_rules(stack, stage=_STAGE, topic=topic, signing_key_arn="k",
                                  authorization_key_arn="a", api_function_name="f",
                                  api_function_arn="arn:f", api_role_arn="arn:r", rest_api_id="")


def test_lambda_role_rule_matches_the_api_role(main):
    _, tpl, _ = main
    rule = _rules(tpl)[f"cms-{_STAGE}-ota-detect-api-role-passed"]
    d = _detail(rule)
    assert d["eventName"] == [{"prefix": "CreateFunction"}, {"prefix": "UpdateFunctionConfiguration"}]
    role = _logical(tpl, "AWS::IAM::Role",
                    lambda v: v["Properties"].get("RoleName") == ota.api_role_name(_STAGE, _REGION))
    assert set(d) == {"eventSource", "eventName", "$or"}, "eventName binds both branches"
    arn = {"Fn::GetAtt": [role, "Arn"]}
    allowed, denied = d["$or"]
    # Security review p422 W2: IAM resolves the role name ignoring case.
    assert allowed == {"requestParameters": {"role": [{"equals-ignore-case": arn}]}}
    # A denied iam:PassRole names the role ARN in errorMessage (record 2026-12-18T00:33:40Z).
    assert denied == {"errorCode": [{"exists": True}], "errorMessage": [
        _wild(arn, "*on resource: ", " *"), {"suffix": _str(arn, "on resource: ")}]}
    assert _targets_topic(tpl, rule)


def _str(role_arn, before, after=""):
    """The template form of ``before + role_arn + after`` (role_arn may be a token)."""
    if isinstance(role_arn, str):
        return f"{before}{role_arn}{after}"
    parts = [before, *(role_arn["Fn::Join"][1] if "Fn::Join" in role_arn else [role_arn])]
    if after:
        parts.append(after)
    merged = []
    for p in parts:
        if isinstance(p, str) and merged and isinstance(merged[-1], str):
            merged[-1] += p
        else:
            merged.append(p)
    return {"Fn::Join": ["", merged]}


def _wild(value, before, after=""):
    return {"wildcard": _str(value, before, after)}


def _function_resource(fn_logical):
    """Lambda logs resources[].ARN on allowed and denied calls (records 2026-12-18T00:30:55Z..00:31:30Z), so the
    arm has no error condition (security review p422 cycle 2)."""
    arn = {"Fn::GetAtt": [fn_logical, "Arn"]}
    return {"resources": {"ARN": [arn, {"prefix": {"Fn::Join": ["", [arn, ":"]]}}]}}


def _function_forms(fn_logical):
    """FunctionName forms after the name and the ARN: qualified ARN, partial and `function:` forms, qualified
    name, qualified partial (security review p422 W3, cycle 2)."""
    arn = {"Fn::GetAtt": [fn_logical, "Arn"]}
    name = ota.api_function_name(_STAGE)
    return [{"prefix": {"Fn::Join": ["", [arn, ":"]]}}, {"suffix": f"function:{name}"}, {"prefix": f"{name}:"},
            {"wildcard": f"*function:{name}:*"}]


def _check_sts(tpl, name, role_arn):
    rule = _rules(tpl)[name]
    d = _detail(rule)
    assert rule["EventPattern"]["source"] == ["aws.sts"]
    assert d["eventName"] == ["AssumeRole"]
    assert "requestParameters" not in d, "a denied AssumeRole logs requestParameters: null"
    allowed = {"requestParameters": {"roleArn": [{"equals-ignore-case": role_arn}]}}
    assert d["$or"] == [
        {**allowed, "userIdentity": {"invokedBy": [{"anything-but": "lambda.amazonaws.com"}]}},
        {**allowed, "userIdentity": {"invokedBy": [{"exists": False}]}},
        {"errorCode": [{"exists": True}],
         "errorMessage": [{"wildcard": _str(role_arn, "*on resource: ", ".*")},
                          {"wildcard": _str(role_arn, "*on resource: ", " *")},
                          {"suffix": {"equals-ignore-case": _str(role_arn, "on resource: ")}}]},
    ]
    assert _targets_topic(tpl, rule)


def test_sts_rule_excludes_only_lambda(main):
    _, tpl, _ = main
    role = _logical(tpl, "AWS::IAM::Role",
                    lambda v: v["Properties"].get("RoleName") == ota.api_role_name(_STAGE, _REGION))
    _check_sts(tpl, f"cms-{_STAGE}-ota-detect-api-role-assumed", {"Fn::GetAtt": [role, "Arn"]})


def test_no_iam_rule_in_the_main_region(main):
    _, tpl, _ = main
    sources = {r["EventPattern"]["source"][0] for r in _rules(tpl).values()}
    assert sources == {"aws.kms", "aws.lambda", "aws.sts", "aws.apigateway"}


# ---------------------------------------------------------------- us-east-1 rules

def test_iam_rule_in_us_east_1(glob):
    rule = _rules(glob)[f"cms-{_STAGE}-ota-detect-api-role-policy"]
    d = _detail(rule)
    assert rule["EventPattern"]["source"] == ["aws.iam"]
    assert sorted(d["eventName"]) == sorted(["UpdateAssumeRolePolicy", "PutRolePolicy", "DeleteRolePolicy",
                                             "AttachRolePolicy", "DetachRolePolicy"])
    name = ota.api_role_name(_STAGE, _REGION)
    assert set(d) == {"eventSource", "eventName", "$or"}, "eventName binds both branches"
    assert d["$or"] == [
        # Security review p422 W1: IAM resolves the role name ignoring case.
        {"requestParameters": {"roleName": [{"equals-ignore-case": name}]}},
        # A denied IAM call names the role as "role <name>" (record 2026-12-18T00:31:35Z, us-east-1).
        {"errorCode": [{"exists": True}], "errorMessage": [
            {"wildcard": f"*on resource: role {name} *"}, {"suffix": f"on resource: role {name}"}]},
    ]
    assert _targets_topic(glob, rule)


def test_global_stack_sts_rule(glob):
    _check_sts(glob, f"cms-{_STAGE}-ota-detect-api-role-assumed", {"Fn::Join": ["", [
        "arn:", {"Ref": "AWS::Partition"}, f":iam::{_ACCOUNT}:role/{ota.api_role_name(_STAGE, _REGION)}"]]})


def test_global_stack_refuses_another_region():
    from aws_cdk import Environment
    with pytest.raises(ValueError, match="us-east-1"):
        det.OtaGlobalDetectionStack(_app(), "x", stage=_STAGE, api_role_name="r",
                                    env=Environment(account=_ACCOUNT, region=_REGION))


# ---------------------------------------------------------------- trail

def _render(value):
    """A string or ``Fn::Join``; the partition parameter or pseudo renders as ``aws``."""
    if isinstance(value, str):
        return value
    return "".join(p if isinstance(p, str) else "aws" for p in value["Fn::Join"][1])


def _trail(nested):
    (t,) = _of_type(nested, "AWS::CloudTrail::Trail").values()
    return t["Properties"]


def test_trail_is_multi_region_with_validation(main):
    _, _, nested = main
    t = _trail(nested)
    assert t["TrailName"] == det.audit_trail_name(_STAGE)
    assert t["IsMultiRegionTrail"] is True
    assert t["EnableLogFileValidation"] is True
    assert t["IsLogging"] is True


def test_trail_data_selector_is_exactly_the_artifacts_prefix(main):
    _, _, nested = main
    sels = {s["Name"]: s["FieldSelectors"] for s in _trail(nested)["AdvancedEventSelectors"]}
    data = {f["Field"]: f for f in sels["OtaArtifactReads"]}
    assert data["eventCategory"]["Equals"] == ["Data"]
    assert data["resources.type"]["Equals"] == ["AWS::S3::Object"]
    assert data["eventName"]["Equals"] == ["GetObject"]
    bucket = ota.artifact_bucket_name(_STAGE, _REGION, _ACCOUNT)
    (arn,) = data["resources.ARN"]["StartsWith"]
    assert _render(arn) == f"arn:aws:s3:::{bucket}/ota/artifacts/"
    assert "readOnly" not in data  # failures and all GetObject reads kept


def test_trail_includes_management_events_by_default(main):
    _, tpl, nested = main
    sels = {s["Name"] for s in _trail(nested)["AdvancedEventSelectors"]}
    assert "ManagementEvents" in sels
    assert tpl["Outputs"]["OtaAuditManagementEvents"]["Value"] == "included"


def test_existing_management_trail_makes_the_trail_data_only():
    existing = f"arn:aws:cloudtrail:us-east-1:{_ACCOUNT}:trail/org-trail"
    _, tpl, nested = _synth_main({det.EXISTING_MANAGEMENT_TRAIL_CONTEXT: existing})
    assert {s["Name"] for s in _trail(nested)["AdvancedEventSelectors"]} == {"OtaArtifactReads"}
    assert existing in tpl["Outputs"]["OtaAuditManagementEvents"]["Value"]


def test_trail_bucket_retain_bpa_tls_lifecycle(main):
    _, _, nested = main
    (b,) = _of_type(nested, "AWS::S3::Bucket").values()
    assert b["DeletionPolicy"] == "Retain"
    p = b["Properties"]
    assert p["BucketName"] == det.audit_bucket_name(_STAGE, _REGION, _ACCOUNT)
    assert p["PublicAccessBlockConfiguration"] == {
        "BlockPublicAcls": True, "BlockPublicPolicy": True, "IgnorePublicAcls": True, "RestrictPublicBuckets": True}
    (rule,) = p["LifecycleConfiguration"]["Rules"]
    assert rule["ExpirationInDays"] == 365 == det.AUDIT_RETENTION_DAYS
    (pol,) = _of_type(nested, "AWS::S3::BucketPolicy").values()
    stmts = pol["Properties"]["PolicyDocument"]["Statement"]
    assert any(s["Effect"] == "Deny" and s.get("Condition") == {"Bool": {"aws:SecureTransport": "false"}}
               for s in stmts)
    ct = [s for s in stmts if s.get("Principal") == {"Service": "cloudtrail.amazonaws.com"}]
    trail_arn = f"arn:aws:cloudtrail:{_REGION}:{_ACCOUNT}:trail/{det.audit_trail_name(_STAGE)}"
    assert ct and all(_render(s["Condition"]["StringEquals"]["aws:SourceArn"]) == trail_arn for s in ct)


@pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
def test_audit_bucket_name_fits_in_the_longest_region(stage):
    assert len(det.audit_bucket_name(stage, _LONGEST_REGION, _ACCOUNT)) <= 63


# ---------------------------------------------------------------- HaltPropagationMs

def test_halt_propagation_alarm(main):
    _, tpl, _ = main
    (a,) = [v["Properties"] for v in _of_type(tpl, "AWS::CloudWatch::Alarm").values()
            if v["Properties"].get("MetricName") == "HaltPropagationMs"]
    assert a["Namespace"] == "AWS/KinesisAnalytics"
    assert a["Dimensions"] == [{"Name": "Application", "Value": det.ota_sync_app_name(_STAGE)}]
    assert a["Statistic"] == "Maximum" and a["Period"] == 60
    assert a["Threshold"] == 10000
    assert a["ComparisonOperator"] == "GreaterThanThreshold"
    assert a["TreatMissingData"] == "notBreaching"
    assert a.get("AlarmActions") == [_ref(_topic(tpl))]


# ---------------------------------------------------------------- app health alarms (review G5 cycle 1)

_CLUSTER_ARN = f"arn:aws:kafka:{_REGION}:{_ACCOUNT}:cluster/cms-staging-msk/abcd-1234"
_MSK_NETWORK = {"msk_vpc_id": "vpc-0example0000000a", "msk_security_group_id": "sg-0example0000000a",
                "msk_subnet_ids": ["subnet-0example000000a", "subnet-0example000000b"]}


@pytest.fixture(scope="module")
def full():
    from aws_cdk import Environment
    from aws_cdk.assertions import Template

    stack = ota.OtaStack(_app(), ota.stack_name(_STAGE), stage=_STAGE,
                         env=Environment(account=_ACCOUNT, region=_REGION),
                         msk_cluster_arn=_CLUSTER_ARN, critical_events_enabled=True, **_MSK_NETWORK)
    return Template.from_stack(stack).to_json()


def _alarm_named(tpl, name):
    (a,) = [v["Properties"] for v in _of_type(tpl, "AWS::CloudWatch::Alarm").values()
            if v["Properties"].get("AlarmName") == name]
    return a


def _metric_stat(a):
    """(namespace, metric name, dimensions, stat, period) of a plain alarm, or of the one input of a math alarm."""
    if "MetricName" in a:
        return a["Namespace"], a["MetricName"], a["Dimensions"], a["Statistic"], a["Period"]
    (m,) = [q["MetricStat"] for q in a["Metrics"] if "MetricStat" in q]
    return (m["Metric"]["Namespace"], m["Metric"]["MetricName"], m["Metric"]["Dimensions"], m["Stat"],
            m["Period"])


def _expression(a):
    (e,) = [q for q in a["Metrics"] if "Expression" in q]
    assert e.get("ReturnData", True) is True
    return e["Expression"]


def _assert_on_topic(tpl, a):
    assert a.get("AlarmActions") == [_ref(_topic(tpl))]
    assert a.get("ActionsEnabled", True) is True


_APPS = [det.ota_sync_app_name(_STAGE), ota.status_app_name(_STAGE)]


@pytest.mark.parametrize("app", _APPS)
def test_flink_app_full_restarts_alarm(full, app):
    a = _alarm_named(full, f"{app}-full-restarts")
    assert _metric_stat(a) == ("AWS/KinesisAnalytics", "fullRestarts", [{"Name": "Application", "Value": app}],
                               "Maximum", 300)
    assert _expression(a) == "DIFF(m)"
    assert a["Threshold"] == 0 and a["ComparisonOperator"] == "GreaterThanThreshold"
    assert a["EvaluationPeriods"] == 1
    _assert_on_topic(full, a)


@pytest.mark.parametrize("app", _APPS)
def test_flink_app_downtime_alarm_breaches_on_missing_data(full, app):
    a = _alarm_named(full, f"{app}-downtime")
    assert _metric_stat(a) == ("AWS/KinesisAnalytics", "downtime", [{"Name": "Application", "Value": app}],
                               "Maximum", 60)
    assert a["Threshold"] == 0 and a["ComparisonOperator"] == "GreaterThanThreshold"
    assert a["TreatMissingData"] == "breaching"
    _assert_on_topic(full, a)


def test_status_thresholds_malformed_alarm(full):
    app = ota.status_app_name(_STAGE)
    a = _alarm_named(full, f"{app}-thresholds-malformed")
    assert _metric_stat(a) == ("AWS/KinesisAnalytics", "ThresholdsMalformed",
                               [{"Name": "Application", "Value": app}], "Maximum", 60)
    # The counter is cumulative since job start: alarm on growth so the alarm clears once the row is fixed.
    assert "MetricName" not in a and "Metrics" in a, "ThresholdsMalformed alarms on the raw counter, not its growth"
    assert _expression(a) == "IF(DIFF(FILL(m, 0)) < 0, FILL(m, 0), DIFF(FILL(m, 0)))"  # lazy counter: first failure counts (p302)
    assert a["Threshold"] == 0 and a["ComparisonOperator"] == "GreaterThanThreshold"
    assert a["EvaluationPeriods"] == 1
    _assert_on_topic(full, a)


def test_status_campaign_read_failed_alarm_is_sustained(full):
    app = ota.status_app_name(_STAGE)
    a = _alarm_named(full, f"{app}-campaign-read-failed")
    assert _metric_stat(a) == ("AWS/KinesisAnalytics", "CampaignReadFailed",
                               [{"Name": "Application", "Value": app}], "Maximum", 300)
    assert _expression(a) == "IF(DIFF(FILL(m, 0)) < 0, FILL(m, 0), DIFF(FILL(m, 0)))"  # lazy counter: first failure counts (p302)
    assert a["Threshold"] == 0 and a["ComparisonOperator"] == "GreaterThanThreshold"
    assert a["EvaluationPeriods"] == 3 and a["DatapointsToAlarm"] == 3
    _assert_on_topic(full, a)


@pytest.mark.parametrize("metric,suffix", [("CampaignTableUnavailable", "campaign-table-unavailable"),
                                           ("StatusWriteRejected", "status-write-rejected")])
def test_status_write_failure_alarms(full, metric, suffix):
    # Security cycle 2 (flink-status Suggestion): a halt write that keeps failing is only counted.
    app = ota.status_app_name(_STAGE)
    a = _alarm_named(full, f"{app}-{suffix}")
    assert _metric_stat(a) == ("AWS/KinesisAnalytics", metric, [{"Name": "Application", "Value": app}],
                               "Maximum", 300)
    assert _expression(a) == "IF(DIFF(FILL(m, 0)) < 0, FILL(m, 0), DIFF(FILL(m, 0)))"  # lazy counter: first failure counts (p302)
    assert a["Threshold"] == 0 and a["ComparisonOperator"] == "GreaterThanThreshold"
    assert a["EvaluationPeriods"] == 1
    assert a["TreatMissingData"] == "notBreaching"
    _assert_on_topic(full, a)


@pytest.mark.parametrize("metric,suffix", [("CarReadFailed", "car-read-failed"),
                                           ("LksReadFailed", "lks-read-failed")])
def test_sync_read_failed_alarms(full, metric, suffix):
    # Prompt 294 (backlog `OTA sync alarms`, from p287). The counters exist only after a failure, so the alarm
    # counts the first one of a job run (plain DIFF(m) has no earlier point there) and treats a drop as a restart.
    # Missing data is not breaching. Each alarm must notify the OTA alarm topic.
    app = det.ota_sync_app_name(_STAGE)
    a = _alarm_named(full, f"{app}-{suffix}")
    assert _metric_stat(a) == ("AWS/KinesisAnalytics", metric, [{"Name": "Application", "Value": app}],
                               "Maximum", 300)
    # Literal, not det.FIRST_OR_INCREASE_EXPRESSION: a mutation of the constant must fail here.
    assert _expression(a) == "IF(DIFF(FILL(m, 0)) < 0, FILL(m, 0), DIFF(FILL(m, 0)))"
    assert a["Threshold"] == 0 and a["ComparisonOperator"] == "GreaterThanThreshold"
    assert a["EvaluationPeriods"] == 1 and a["DatapointsToAlarm"] == 1
    assert a["TreatMissingData"] == "notBreaching"
    assert a.get("AlarmActions"), f"{app}-{suffix} has no alarm action"
    _assert_on_topic(full, a)


def test_only_full_restarts_alarms_on_bare_diff(full):
    # Prompt 302 (from p294): the OTA apps' own counters register on their first inc, so a bare DIFF(m) misses the
    # first failure of a job run. Only Flink's always-emitted fullRestarts may keep DIFF(m).
    bare = sorted(v["Properties"]["AlarmName"] for v in _of_type(full, "AWS::CloudWatch::Alarm").values()
                  if any(q.get("Expression") == "DIFF(m)" for q in v["Properties"].get("Metrics", [])))
    assert bare == sorted(f"{app}-full-restarts" for app in _APPS)


def test_sync_read_failed_metric_names_match_the_flink_constants():
    # The alarms watch names the Java code emits; a rename on either side would leave an alarm on a dead metric.
    src = (_DEPLOYMENT.parent / "modules/flink/src/main/java/com/cms/telemetry/ota/OtaSyncMetrics.java").read_text()
    for const, value in (("CAR_READ_FAILED", det.CAR_READ_FAILED_METRIC),
                         ("LKS_READ_FAILED", det.LKS_READ_FAILED_METRIC)):
        assert f'public static final String {const} = "{value}";' in src
    assert [m for m, _, _ in det.SYNC_READ_FAILED_METRICS] == [det.CAR_READ_FAILED_METRIC, det.LKS_READ_FAILED_METRIC]


def test_sync_no_wave_open_alarm(full):
    # Prompt 421 (SDV issue 2026-12-17-ota-sync-cold-start-loses-wave-open): a running campaign whose cars check in
    # while no wave authorization is known stalls silently. Alarm when CheckinNoWaveOpen grew in each of 3
    # consecutive 5-minute periods (N = 15 min), on the OTA alarm topic.
    app = det.ota_sync_app_name(_STAGE)
    a = _alarm_named(full, f"{app}-no-wave-open")
    assert _metric_stat(a) == ("AWS/KinesisAnalytics", "CheckinNoWaveOpen",
                               [{"Name": "Application", "Value": app}], "Maximum", 300)
    assert _expression(a) == "IF(DIFF(FILL(m, 0)) < 0, FILL(m, 0), DIFF(FILL(m, 0)))"
    assert a["Threshold"] == 0 and a["ComparisonOperator"] == "GreaterThanThreshold"
    assert a["EvaluationPeriods"] == 3 and a["DatapointsToAlarm"] == 3
    assert a["TreatMissingData"] == "notBreaching"
    _assert_on_topic(full, a)
    src = (_DEPLOYMENT.parent / "modules/flink/src/main/java/com/cms/telemetry/ota/OtaSyncMetrics.java").read_text()
    assert 'public static final String CHECKIN_NO_WAVE_OPEN = "CheckinNoWaveOpen";' in src


def test_sync_backstop_field_refused_alarm(full):
    # Prompt 421 review c1 S2: a campaigns-table field the backstop cannot derive leaves that safety record (halt or
    # cancel) covered by ota-control alone. Any growth in one 5-minute period alarms.
    app = det.ota_sync_app_name(_STAGE)
    a = _alarm_named(full, f"{app}-backstop-field-refused")
    assert _metric_stat(a) == ("AWS/KinesisAnalytics", "BackstopFieldRefused",
                               [{"Name": "Application", "Value": app}], "Maximum", 300)
    assert _expression(a) == "IF(DIFF(FILL(m, 0)) < 0, FILL(m, 0), DIFF(FILL(m, 0)))"
    assert a["Threshold"] == 0 and a["ComparisonOperator"] == "GreaterThanThreshold"
    assert a["EvaluationPeriods"] == 1 and a["DatapointsToAlarm"] == 1
    assert a["TreatMissingData"] == "notBreaching"
    _assert_on_topic(full, a)
    src = (_DEPLOYMENT.parent / "modules/flink/src/main/java/com/cms/telemetry/ota/OtaSyncMetrics.java").read_text()
    assert 'public static final String BACKSTOP_FIELD_REFUSED = "BackstopFieldRefused";' in src


def test_ce_forwarder_iterator_age_alarm(full):
    fn = ota.ce_forwarder_function_name(_STAGE)
    a = _alarm_named(full, f"{fn}-iterator-age")
    assert _metric_stat(a) == ("AWS/Lambda", "IteratorAge", [{"Name": "FunctionName", "Value": fn}],
                               "Maximum", 300)
    assert a["Threshold"] == 600000 and a["ComparisonOperator"] == "GreaterThanThreshold"
    _assert_on_topic(full, a)


def test_every_alarm_publishes_through_one_scoped_topic_statement(full):
    alarms = _of_type(full, "AWS::CloudWatch::Alarm")
    # halt propagation + 2x2 per app + 2 status counters + forwarder iterator age + ControlRefused (F1d)
    # + LateJoinerRefused (G4) + CampaignTableUnavailable and StatusWriteRejected (security cycle 2)
    # + SelfApproved (prompt 255, security g7a c3 S3) + sync CarReadFailed and LksReadFailed (prompt 294)
    # + sync CheckinNoWaveOpen and BackstopFieldRefused (prompt 421)
    assert len(alarms) == 17
    for a in alarms.values():
        _assert_on_topic(full, a["Properties"])
    (pol,) = [v["Properties"] for v in _of_type(full, "AWS::SNS::TopicPolicy").values()]
    (st,) = [s for s in pol["PolicyDocument"]["Statement"] if s.get("Sid") == "OtaAlarmsPublish"]
    got = {json_key(x) for x in st["Condition"]["ArnEquals"]["aws:SourceArn"]}
    assert got == {json_key({"Fn::GetAtt": [k, "Arn"]}) for k in alarms}


def json_key(x):
    import json
    return json.dumps(x, sort_keys=True)


def test_no_app_alarms_without_msk(main):
    _, tpl, _ = main
    names = {v["Properties"]["AlarmName"] for v in _of_type(tpl, "AWS::CloudWatch::Alarm").values()}
    # SelfApproved is not an app alarm: it is built on every path (prompt 255).
    assert names == {det.halt_propagation_alarm_name(_STAGE),
                     ota.self_approved_alarm_name(ota.api_function_name(_STAGE))}
