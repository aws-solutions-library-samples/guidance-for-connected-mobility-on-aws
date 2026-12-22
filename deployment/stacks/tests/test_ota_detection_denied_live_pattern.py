"""Live: EventBridge matches the OTA signer-set rules against denied-call records as CloudTrail logs them.

SDV issue 2026-12-17-ota-key-and-function-rules-miss-denied-probes: a call that fails authorization is logged with
``requestParameters: null``, so the signing-key, API-function, invoke-path, API Gateway, role-passed and
role-policy rules, which matched request parameters (or, for KMS, ``resources``), never fired on a denied probe.
The denied records below are the ones prompt 422 recorded on 2026-12-18 (CMS spec
``.kiro/specs/2026-12-18-ota-detection-denied-probes/live/``), with the account, key ids, API id and caller replaced.
The synth tests in ``test_ota_detection.py`` pin the patterns' shape; these ask EventBridge's ``TestEventPattern``
API (nothing written) whether each synthesized pattern matches each record, and whether EventBridge accepts the
pattern at all (a too-complex pattern is refused here as it would be at deploy).

Opt-in: ``LIVE_TESTS=1`` and AWS credentials. Run with:
  cd deployment && LIVE_TESTS=1 .venv/bin/python -m pytest stacks/tests/test_ota_detection_denied_live_pattern.py -v
"""
from __future__ import annotations

import copy
import json
import os

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("LIVE_TESTS") != "1", reason="live: set LIVE_TESTS=1")

from test_ota_detection import _ACCOUNT, _REGION, _STAGE, _of_type, _rules, _synth_global, _synth_main  # noqa: E402

from stacks import ota_stack as ota  # noqa: E402

_FN = ota.api_function_name(_STAGE)
_FN_ARN = f"arn:aws:lambda:{_REGION}:{_ACCOUNT}:function:{_FN}"
_ROLE_NAME = ota.api_role_name(_STAGE, _REGION)
_ROLE_ARN = f"arn:aws:iam::{_ACCOUNT}:role/{_ROLE_NAME}"
_RELEASE_KEY = f"arn:aws:kms:{_REGION}:{_ACCOUNT}:key/1111aaaa-2222-4333-8444-5555bbbb5555"
_AUTH_KEY = f"arn:aws:kms:{_REGION}:{_ACCOUNT}:key/6666cccc-7777-4888-9999-aaaadddd0000"
_API_ID = "abcde12345"
_CALLER = f"arn:aws:sts::{_ACCOUNT}:federated-user/probe"
_GO_TO = (". Go to https://us-west-2.console.aws.amazon.com/iam/home?region=us-west-2#/authorization-details/x "
          "for complete details, or call the GetRequestAuthorizationDetails API with the following authorization "
          "id: x")
_SESSION_DENY = " with an explicit deny in a session policy"
_NO_IDENTITY = " because no identity-based policy allows the {action} action"


def _values(main_tpl) -> dict:
    """Deployed value of each logical id the rules reference."""
    def one(rtype, pred):
        (lid,) = [k for k, v in _of_type(main_tpl, rtype).items() if pred(v["Properties"])]
        return lid
    keys = {k: v for k, v in _of_type(main_tpl, "AWS::KMS::Key").items()
            if v["Properties"].get("KeyUsage") == "SIGN_VERIFY"}
    release = next(k for k in keys if k.startswith("OtaSigningKey"))
    auth = next(k for k in keys if k.startswith("OtaAuthorizationKey"))
    return {
        one("AWS::Lambda::Function", lambda p: p.get("FunctionName") == _FN): _FN_ARN,
        one("AWS::IAM::Role", lambda p: p.get("RoleName") == _ROLE_NAME): _ROLE_ARN,
        one("AWS::ApiGateway::RestApi", lambda p: p.get("Name") == ota.rest_api_name(_STAGE)): _API_ID,
        release: _RELEASE_KEY, auth: _AUTH_KEY,
    }


def _resolve(node, values):
    if isinstance(node, dict):
        if set(node) == {"Fn::GetAtt"}:
            return values[node["Fn::GetAtt"][0]]
        if set(node) == {"Ref"}:
            return {"AWS::Partition": "aws", "AWS::AccountId": _ACCOUNT}.get(node["Ref"]) or values[node["Ref"]]
        if set(node) == {"Fn::Join"}:
            sep, parts = node["Fn::Join"]
            return sep.join(_resolve(p, values) for p in parts)
        return {k: _resolve(v, values) for k, v in node.items()}
    if isinstance(node, list):
        return [_resolve(v, values) for v in node]
    return node


@pytest.fixture(scope="module")
def patterns():
    _, main_tpl, _ = _synth_main()
    values = _values(main_tpl)
    out = {name: (_REGION, _resolve(r["EventPattern"], values)) for name, r in _rules(main_tpl).items()}
    out.update({name: ("us-east-1", _resolve(r["EventPattern"], values)) for name, r in _rules(_synth_global()).items()
                if name.endswith("-api-role-policy")})
    return out


def _record(source, event_name, message, resources=None, **extra):
    d = {"eventVersion": "1.11", "userIdentity": {"type": "FederatedUser", "arn": _CALLER, "accountId": _ACCOUNT},
         "eventTime": "2026-12-18T00:30:55Z", "eventSource": f"{source}.amazonaws.com", "eventName": event_name,
         "awsRegion": _REGION, "sourceIPAddress": "192.0.2.10", "userAgent": "aws-cli/2.32.20",
         "errorCode": "AccessDenied", "errorMessage": message, "requestParameters": None, "responseElements": None,
         "readOnly": False, "eventType": "AwsApiCall", "managementEvent": True, "recipientAccountId": _ACCOUNT,
         "eventCategory": "Management", **extra}
    if resources is not None:
        d["resources"] = [{"accountId": _ACCOUNT, "type": "AWS::Lambda::Function", "ARN": a} for a in resources]
    return d


def _msg(action, resource, tail=_SESSION_DENY + _GO_TO):
    return f"User: {_CALLER} is not authorized to perform: {action} on resource: {resource}{tail}"


def _fn(event_name, action, resource=_FN_ARN, res=None):
    """A denied Lambda record: resources[] names the function (as logged for all six probes)."""
    return _record("lambda", event_name, _msg(action, resource, _SESSION_DENY), resources=res or [_FN_ARN])


def _allowed(source, event_name, request_parameters, **extra):
    d = _record(source, event_name, None, **extra)
    d.update(errorCode=None, errorMessage=None, requestParameters=request_parameters)
    return d


_KEY = "cms-staging-ota-detect-signing-key"
_FUNC = "cms-staging-ota-detect-api-function"
_PATH = "cms-staging-ota-detect-api-invoke-path"
_APIGW = "cms-staging-ota-detect-api-gateway"
_PASSED = "cms-staging-ota-detect-api-role-passed"
_POLICY = "cms-staging-ota-detect-api-role-policy"

_OTHER_FN = f"arn:aws:lambda:{_REGION}:{_ACCOUNT}:function:{_FN}-copy"
_CASES = {
    # (rule, record, expected)
    "key: denied CreateGrant on the release key, as logged": (
        _KEY, _record("kms", "CreateGrant", _msg("kms:CreateGrant", _RELEASE_KEY)), True),
    "key: denied DisableKey on the authorization key, as logged": (
        _KEY, _record("kms", "DisableKey", _msg("kms:DisableKey", _AUTH_KEY)), True),
    "key: denied by the key policy (resource-based explicit deny)": (
        _KEY, _record("kms", "CreateGrant", _msg("kms:CreateGrant", _RELEASE_KEY,
                                                 " with an explicit deny in a resource-based policy" + _GO_TO)),
        True),
    "key: denied, no identity-based policy": (
        _KEY, _record("kms", "ScheduleKeyDeletion", _msg("kms:ScheduleKeyDeletion", _AUTH_KEY, _NO_IDENTITY.format(
            action="kms:ScheduleKeyDeletion"))), True),
    "key: denied, message ends at the ARN": (
        _KEY, _record("kms", "PutKeyPolicy", _msg("kms:PutKeyPolicy", _RELEASE_KEY, "")), True),
    "key: denied on another key": (
        _KEY, _record("kms", "CreateGrant", _msg("kms:CreateGrant", _RELEASE_KEY[:-1] + "6")), False),
    "key: denied read (DescribeKey) on the release key": (
        _KEY, _record("kms", "DescribeKey", _msg("kms:DescribeKey", _RELEASE_KEY)), False),
    "key: allowed CreateGrant (resources present)": (
        _KEY, {**_record("kms", "CreateGrant", None), "errorCode": None, "errorMessage": None,
               "resources": [{"accountId": _ACCOUNT, "type": "AWS::KMS::Key", "ARN": _RELEASE_KEY}]}, True),
    "function: denied UpdateFunctionConfiguration, as logged": (
        _FUNC, _fn("UpdateFunctionConfiguration20150331v2", "lambda:UpdateFunctionConfiguration"), True),
    "function: denied PublishVersion, as logged": (
        _FUNC, _fn("PublishVersion20150331", "lambda:PublishVersion"), True),
    "function: denied UpdateAlias on a qualified ARN": (
        _FUNC, _fn("UpdateAlias20150331", "lambda:UpdateAlias", res=[_FN_ARN + ":live"]), True),
    "function: denied UpdateFunctionCode on another function": (
        _FUNC, _fn("UpdateFunctionCode20150331v2", "lambda:UpdateFunctionCode", _OTHER_FN, res=[_OTHER_FN]), False),
    "function: denied GetFunction (read) on the function": (
        _FUNC, _fn("GetFunction20150331v2", "lambda:GetFunction"), False),
    "invoke path: denied AddPermission, as logged": (
        _PATH, _fn("AddPermission20150331v2", "lambda:AddPermission"), True),
    "invoke path: denied CreateFunctionUrlConfig, as logged": (
        _PATH, _fn("CreateFunctionUrlConfig", "lambda:CreateFunctionUrlConfig"), True),
    "invoke path: denied CreateEventSourceMapping, as logged (message names event-source-mapping:*)": (
        _PATH, _fn("CreateEventSourceMapping20150331", "lambda:CreateEventSourceMapping",
                   f"arn:aws:lambda:{_REGION}:{_ACCOUNT}:event-source-mapping:*"), True),
    "invoke path: denied AddPermission on another function": (
        _PATH, _fn("AddPermission20150331v2", "lambda:AddPermission", _OTHER_FN, res=[_OTHER_FN]), False),
    "api gateway: denied CreateDeployment, as logged": (
        _APIGW, _record("apigateway", "CreateDeployment", _msg(
            "apigateway:POST", f"arn:aws:apigateway:{_REGION}::/restapis/{_API_ID}/deployments", _SESSION_DENY)),
        True),
    "api gateway: denied UpdateStage, as logged": (
        _APIGW, _record("apigateway", "UpdateStage", _msg(
            "apigateway:PATCH", f"arn:aws:apigateway:{_REGION}::/restapis/{_API_ID}/stages/staging",
            _SESSION_DENY)), True),
    "api gateway: denied UpdateRestApi (path ends at the id)": (
        _APIGW, _record("apigateway", "UpdateRestApi", _msg(
            "apigateway:PATCH", f"arn:aws:apigateway:{_REGION}::/restapis/{_API_ID}", _SESSION_DENY)), True),
    "api gateway: denied CreateDeployment on another API whose id starts with this one's": (
        _APIGW, _record("apigateway", "CreateDeployment", _msg(
            "apigateway:POST", f"arn:aws:apigateway:{_REGION}::/restapis/{_API_ID}x/deployments", _SESSION_DENY)),
        False),
    "api gateway: denied GetRestApi (read)": (
        _APIGW, _record("apigateway", "GetRestApi", _msg(
            "apigateway:GET", f"arn:aws:apigateway:{_REGION}::/restapis/{_API_ID}", _SESSION_DENY)), False),
    "role passed: denied iam:PassRole on CreateFunction, as logged": (
        _PASSED, _fn("CreateFunction20150331", "iam:PassRole", _ROLE_ARN,
                     res=[f"arn:aws:lambda:{_REGION}:{_ACCOUNT}:function:probe-fn"]), True),
    "role passed: denied iam:PassRole of a role whose name starts with this one's": (
        _PASSED, _fn("CreateFunction20150331", "iam:PassRole", _ROLE_ARN + "-copy",
                     res=[f"arn:aws:lambda:{_REGION}:{_ACCOUNT}:function:probe-fn"]), False),
    "role passed: CreateFunction denied at lambda:CreateFunction itself (role not logged; decisions call 3)": (
        _PASSED, _fn("CreateFunction20150331", "lambda:CreateFunction",
                     f"arn:aws:lambda:{_REGION}:{_ACCOUNT}:function:probe-fn",
                     res=[f"arn:aws:lambda:{_REGION}:{_ACCOUNT}:function:probe-fn"]), False),
    "role policy: denied PutRolePolicy, as logged": (
        _POLICY, _record("iam", "PutRolePolicy", _msg("iam:PutRolePolicy", f"role {_ROLE_NAME}", _NO_IDENTITY.format(
            action="iam:PutRolePolicy") + _GO_TO), awsRegion="us-east-1"), True),
    "role policy: denied AttachRolePolicy, explicit deny": (
        _POLICY, _record("iam", "AttachRolePolicy", _msg("iam:AttachRolePolicy", f"role {_ROLE_NAME}",
                                                          _SESSION_DENY + _GO_TO), awsRegion="us-east-1"), True),
    "role policy: denied PutRolePolicy on a role whose name starts with this one's": (
        _POLICY, _record("iam", "PutRolePolicy", _msg("iam:PutRolePolicy", f"role {_ROLE_NAME}-copy",
                                                       _SESSION_DENY + _GO_TO), awsRegion="us-east-1"), False),
    "role policy: denied GetRole (read)": (
        _POLICY, _record("iam", "GetRole", _msg("iam:GetRole", f"role {_ROLE_NAME}", _SESSION_DENY + _GO_TO),
                         awsRegion="us-east-1"), False),
    # Successful (allowed) calls with an input form the service accepts (security review p422 W1-W3).
    "role policy: allowed UpdateAssumeRolePolicy, upper-case role name": (
        _POLICY, _allowed("iam", "UpdateAssumeRolePolicy", {"roleName": _ROLE_NAME.upper(), "policyDocument": "{}"},
                          awsRegion="us-east-1"), True),
    "role policy: allowed PutRolePolicy on another role": (
        _POLICY, _allowed("iam", "PutRolePolicy", {"roleName": _ROLE_NAME + "-copy", "policyName": "p"},
                          awsRegion="us-east-1"), False),
    "role passed: allowed CreateFunction, upper-case role name in the ARN": (
        _PASSED, _allowed("lambda", "CreateFunction20150331", {
            "functionName": "probe-fn", "role": f"arn:aws:iam::{_ACCOUNT}:role/{_ROLE_NAME.upper()}"}), True),
    "function: allowed UpdateFunctionCode by partial ARN": (
        _FUNC, _allowed("lambda", "UpdateFunctionCode20150331v2", {"functionName": f"{_ACCOUNT}:function:{_FN}"}),
        True),
    "function: allowed UpdateFunctionCode by function:<name>": (
        _FUNC, _allowed("lambda", "UpdateFunctionCode20150331v2", {"functionName": f"function:{_FN}"}), True),
    "function: allowed UpdateFunctionConfiguration by <name>:$LATEST": (
        _FUNC, _allowed("lambda", "UpdateFunctionConfiguration20150331v2", {"functionName": f"{_FN}:$LATEST"}), True),
    "function: allowed UpdateFunctionCode by qualified partial ARN": (
        _FUNC, _allowed("lambda", "UpdateFunctionCode20150331v2",
                        {"functionName": f"{_ACCOUNT}:function:{_FN}:$LATEST"}), True),
    "function: allowed, an unknown name form but resources[] names the function": (
        _FUNC, {**_allowed("lambda", "UpdateFunctionCode20150331v2", {"functionName": "?"}),
                "resources": [{"accountId": _ACCOUNT, "type": "AWS::Lambda::Function", "ARN": _FN_ARN}]}, True),
    "function: allowed by <acct>:<name> (no functionName form matches; resources[] does)": (
        _FUNC, {**_allowed("lambda", "UpdateFunctionCode20150331v2", {"functionName": f"{_ACCOUNT}:{_FN}"}),
                "resources": [{"accountId": _ACCOUNT, "type": "AWS::Lambda::Function", "ARN": _FN_ARN}]}, True),
    "function: allowed UpdateFunctionCode by function:<name>-copy": (
        _FUNC, _allowed("lambda", "UpdateFunctionCode20150331v2", {"functionName": f"function:{_FN}-copy"}), False),
    "function: allowed UpdateFunctionCode by <name>-copy:$LATEST": (
        _FUNC, _allowed("lambda", "UpdateFunctionCode20150331v2", {"functionName": f"{_FN}-copy:$LATEST"}), False),
    "invoke path: allowed AddPermission by function:<name>": (
        _PATH, _allowed("lambda", "AddPermission20150331v2", {"functionName": f"function:{_FN}"}), True),
    "invoke path: allowed AddPermission by <name>:<alias>": (
        _PATH, _allowed("lambda", "AddPermission20150331v2", {"functionName": f"{_FN}:live"}), True),
    "invoke path: allowed AddPermission by function:<name>-copy": (
        _PATH, _allowed("lambda", "AddPermission20150331v2", {"functionName": f"function:{_FN}-copy"}), False),
    "function: allowed UpdateFunctionCode by partial ARN of another function": (
        _FUNC, _allowed("lambda", "UpdateFunctionCode20150331v2",
                        {"functionName": f"{_ACCOUNT}:function:{_FN}-copy"}), False),
}


def _event(region, detail):
    source = "aws." + detail["eventSource"].split(".")[0]
    return {"version": "0", "id": "6a7e8feb-b491-4cf7-a9f1-bf3703467718", "detail-type": "AWS API Call via CloudTrail",
            "source": source, "account": _ACCOUNT, "time": "2026-12-18T00:30:55Z", "region": region,
            "resources": [], "detail": {k: v for k, v in detail.items() if v is not None or k == "requestParameters"}}


@pytest.mark.parametrize("case", list(_CASES))
def test_eventbridge_matches_denied_records_as_intended(patterns, case):
    import boto3
    rule, detail, expected = _CASES[case]
    region, pattern = patterns[rule]
    got = boto3.client("events", region_name=region).test_event_pattern(
        EventPattern=json.dumps(pattern), Event=json.dumps(_event(region, copy.deepcopy(detail))))["Result"]
    assert got is expected, (case, json.dumps(pattern)[:800])
