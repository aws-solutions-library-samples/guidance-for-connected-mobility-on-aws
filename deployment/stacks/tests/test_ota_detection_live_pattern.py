"""Live: EventBridge itself matches the OTA API role-assumed rule's pattern against real event shapes.

SDV issue 2026-12-14-ota-role-assumed-rule-misses-denied-probes: a denied ``sts:AssumeRole`` on the OTA API role logs
``requestParameters: null`` and ``resources: null`` (CloudTrail, us-west-2, 2026-12-13T23:52Z), so the rule, which
matched ``requestParameters.roleArn`` only, never fired on a probe. The synth tests in ``test_ota_detection.py`` pin
the pattern's shape; these ask the EventBridge ``TestEventPattern`` API (no resources, nothing written) whether that
pattern matches each event, so a pattern EventBridge reads differently from what we meant fails here.

Opt-in: ``LIVE_TESTS=1`` and AWS credentials. Run with:
  cd deployment && LIVE_TESTS=1 .venv/bin/python -m pytest stacks/tests/test_ota_detection_live_pattern.py -v
"""
from __future__ import annotations

import copy
import json
import os

import pytest

pytestmark = pytest.mark.skipif(os.environ.get("LIVE_TESTS") != "1", reason="live: set LIVE_TESTS=1")

from test_ota_detection import _ACCOUNT, _REGION, _STAGE, _rules, _synth_global, _synth_main  # noqa: E402

from stacks import ota_stack as ota  # noqa: E402

_ROLE_ARN = f"arn:aws:iam::{_ACCOUNT}:role/{ota.api_role_name(_STAGE, _REGION)}"
_RULE = f"cms-{_STAGE}-ota-detect-api-role-assumed"
_USER = f"arn:aws:iam::{_ACCOUNT}:user/operator"


def _resolve(node, getatt_arn):
    """Render the template's intrinsics as deployed: the role's GetAtt Arn, the partition `aws`."""
    if isinstance(node, dict):
        if set(node) == {"Fn::GetAtt"} and node["Fn::GetAtt"][1] == "Arn":
            return getatt_arn
        if set(node) == {"Ref"} and node["Ref"] == "AWS::Partition":
            return "aws"
        if set(node) == {"Fn::Join"}:
            sep, parts = node["Fn::Join"]
            return sep.join(_resolve(p, getatt_arn) for p in parts)
        return {k: _resolve(v, getatt_arn) for k, v in node.items()}
    if isinstance(node, list):
        return [_resolve(v, getatt_arn) for v in node]
    return node


def _patterns():
    _, main_tpl, _ = _synth_main()
    return {"us-west-2": _resolve(_rules(main_tpl)[_RULE]["EventPattern"], _ROLE_ARN),
            "us-east-1": _resolve(_rules(_synth_global())[_RULE]["EventPattern"], _ROLE_ARN)}


def _event(detail: dict) -> dict:
    return {"version": "0", "id": "6a7e8feb-b491-4cf7-a9f1-bf3703467718",
            "detail-type": "AWS API Call via CloudTrail", "source": "aws.sts", "account": _ACCOUNT,
            "time": "2026-12-13T23:52:14Z", "region": _REGION, "resources": [], "detail": detail}


# The denied probe as CloudTrail logged it (2026-12-13T23:52Z, us-west-2), account and user replaced.
_DENIED = {
    "eventVersion": "1.11", "userIdentity": {"type": "IAMUser", "arn": _USER, "accountId": _ACCOUNT,
                                             "userName": "operator"},
    "eventTime": "2026-12-13T23:52:14Z", "eventSource": "sts.amazonaws.com", "eventName": "AssumeRole",
    "awsRegion": _REGION, "sourceIPAddress": "192.0.2.10", "userAgent": "aws-cli/2.32.20",
    "errorCode": "AccessDenied",
    "errorMessage": (f"User: {_USER} is not authorized to perform: sts:AssumeRole on resource: {_ROLE_ARN}. Go to "
                     "https://us-west-2.console.aws.amazon.com/iam/home?region=us-west-2#/authorization-details/x "
                     "for complete details, or call the GetRequestAuthorizationDetails API with the following "
                     "authorization id: x"),
    "requestParameters": None, "responseElements": None, "readOnly": True, "eventType": "AwsApiCall",
    "managementEvent": True, "recipientAccountId": _ACCOUNT, "eventCategory": "Management",
}
_ALLOWED = {**{k: v for k, v in _DENIED.items() if k not in ("errorCode", "errorMessage")},
            "requestParameters": {"roleArn": _ROLE_ARN, "roleSessionName": "s"},
            "responseElements": {"assumedRoleUser": {"arn": "x"}}, "readOnly": False}


def _with(base, **changes):
    d = copy.deepcopy(base)
    for k, v in changes.items():
        d[k] = v
    return d


_CASES = {
    "denied probe, as logged": (_DENIED, True),
    "denied, because-clause message": (_with(_DENIED, errorMessage=(
        f"User: {_USER} is not authorized to perform: sts:AssumeRole on resource: {_ROLE_ARN} because no "
        "identity-based policy allows the sts:AssumeRole action")), True),
    "denied, explicit-deny message": (_with(_DENIED, errorMessage=(
        f"User: {_USER} is not authorized to perform: sts:AssumeRole on resource: {_ROLE_ARN} with an explicit deny "
        "in an identity-based policy")), True),
    "denied, message ends at the ARN": (_with(_DENIED, errorMessage=(
        f"User: {_USER} is not authorized to perform: sts:AssumeRole on resource: {_ROLE_ARN}")), True),
    "denied, case-varied ARN at the end (as STS logged it, 2026-12-16)": (_with(_DENIED, errorMessage=(
        f"User: {_USER} is not authorized to perform: sts:AssumeRole on resource: "
        f"arn:aws:iam::{_ACCOUNT}:role/CMS-Staging-OTA-API-us-west-2")), True),
    "denied, a role whose name ends with this one's": (_with(_DENIED, errorMessage=(
        f"User: {_USER} is not authorized to perform: sts:AssumeRole on resource: "
        f"arn:aws:iam::{_ACCOUNT}:role/x{ota.api_role_name(_STAGE, _REGION)}")), False),
    "allowed, case-varied ARN": (_with(_ALLOWED, requestParameters={
        "roleArn": f"arn:aws:iam::{_ACCOUNT}:role/CMS-Staging-OTA-API-us-west-2", "roleSessionName": "s"}), True),
    "denied, a role whose name starts with this one's": (_with(_DENIED, errorMessage=(
        f"User: {_USER} is not authorized to perform: sts:AssumeRole on resource: {_ROLE_ARN}-copy. Go to x")), False),
    "denied, another role": (_with(_DENIED, errorMessage=(
        f"User: {_USER} is not authorized to perform: sts:AssumeRole on resource: "
        f"arn:aws:iam::{_ACCOUNT}:role/some-other-role. Go to x")), False),
    "allowed, by a person": (_ALLOWED, True),
    "allowed, by Lambda": (_with(_ALLOWED, userIdentity={"type": "AWSService", "invokedBy": "lambda.amazonaws.com"}),
                           False),
    "allowed, another role": (_with(_ALLOWED, requestParameters={
        "roleArn": f"arn:aws:iam::{_ACCOUNT}:role/some-other-role", "roleSessionName": "s"}), False),
}


@pytest.fixture(scope="module")
def patterns():
    return _patterns()


@pytest.mark.parametrize("region", ["us-west-2", "us-east-1"])
@pytest.mark.parametrize("case", list(_CASES))
def test_eventbridge_matches_the_rule_as_intended(patterns, region, case):
    import boto3
    detail, expected = _CASES[case]
    events = boto3.client("events", region_name=region)
    got = events.test_event_pattern(EventPattern=json.dumps(patterns[region]),
                                    Event=json.dumps(_event(detail)))["Result"]
    assert got is expected, (case, region, json.dumps(patterns[region])[:600])
