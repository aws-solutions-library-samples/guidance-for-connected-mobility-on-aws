#!/usr/bin/env python3
"""Guard: the main API role's IoT grants, read from the synthesised UI stack.

Spec ``2026-10-01-cms-iot-device-policy-vin-binding`` T2.1b, review Group 2 C5.

``_issue_vehicle_certificate`` (``main_api/index.py``) needs ``iot:CreateThing``,
``iot:CreateKeysAndCertificate`` and ``iot:AttachThingPrincipal`` on ``"*"``, plus:

  iot:CreatePolicy      the scoped and sim policies only (T3.3; was ``"*"``; sim since
                        issue 2026-12-17-device-policy-sim-client-ids-any-cert).
  iot:AttachPrincipalPolicy
                        ``cert/*`` in this account and Region (T3.3; was ``"*"``).
                        The service reference lists the certificate as this
                        action's only resource, so IAM cannot pin the policy.

  iot:ListThings        vehicleId uniqueness checks. No resource-level permissions
                        exist for this action, so its resource is ``"*"``.
  iot:UpdateThing       set or clear the vehicleId attribute; ``thing/*`` in this
                        account and Region.
  iot:GetPolicy, iot:ListPolicyVersions, iot:CreatePolicyVersion,
  iot:DeletePolicyVersion
                        drift detection and republish of the two CMS device policies
                        only; ``policy/CMS-Vehicle-IoT-Policy-Scoped`` and
                        ``policy/CMS-Vehicle-IoT-Policy-Sim``.

The first version of this test grepped ``ui_stack.py``'s source text and let five
of six widening mutants through. This version synthesises the stack and reads the
policy CloudFormation would actually create, for the main API role only. The
main API Lambda is found by its handler plus the main_api-only
``FLEET_ENROLLMENT_TABLE_NAME`` variable, the same selector as
``tests/test_ui_stack_device_farm_iam.py``.

Properties pinned, for that one role:
  * every IoT action the role is granted maps to exactly the expected resources;
    nothing extra, nothing missing;
  * no statement grants ``iot:*`` or any ``iot:`` action on ``*`` other than the
    three provisioning actions above, ``iot:ListThings`` and
    ``iot:ListAttachedPolicies`` (no resource-level permissions for either);
  * no statement grants any action on the legacy ``policy/CMS-Vehicle-IoT-Policy``.
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

_STACKS = Path(__file__).resolve().parent
_DEPLOYMENT = _STACKS.parent
_REPO_ROOT = _DEPLOYMENT.parent
for _dir in (str(_DEPLOYMENT),):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)
_MAIN_API = _REPO_ROOT / "modules" / "cms_ui" / "source" / "handlers" / "main_api"
if str(_MAIN_API) not in sys.path:
    sys.path.insert(0, str(_MAIN_API))

pytest.importorskip("aws_cdk")

_STAGE = "staging"
_ACCOUNT = "123456789012"  # AWS documentation placeholder
_REGION = "us-west-2"
_UI_STACK = f"cms-{_STAGE}-ui"

_ORIGINAL_STAR_ACTIONS = {
    "iot:CreateThing",
    "iot:CreateKeysAndCertificate",
    "iot:AttachThingPrincipal",
}
_THING_ARN = f"arn:aws:iot:{_REGION}:{_ACCOUNT}:thing/*"
_CERT_ARN = f"arn:aws:iot:{_REGION}:{_ACCOUNT}:cert/*"
_SCOPED_POLICY_ARN = f"arn:aws:iot:{_REGION}:{_ACCOUNT}:policy/CMS-Vehicle-IoT-Policy-Scoped"
_SIM_POLICY_ARN = f"arn:aws:iot:{_REGION}:{_ACCOUNT}:policy/CMS-Vehicle-IoT-Policy-Sim"
_DEVICE_POLICY_ARNS = {_SCOPED_POLICY_ARN, _SIM_POLICY_ARN}
_LEGACY_POLICY_SUFFIX = ":policy/CMS-Vehicle-IoT-Policy"

#: The complete, exact IoT grant set for the main API role: action -> resources.
_EXPECTED = {
    **{a: {"*"} for a in _ORIGINAL_STAR_ACTIONS},
    "iot:ListThings": {"*"},
    "iot:UpdateThing": {_THING_ARN},
    # T3.3: narrowed from "*". AttachPrincipalPolicy's only resource type is the
    # certificate (IoT service reference), so cert/* is the narrowest it can be.
    "iot:CreatePolicy": _DEVICE_POLICY_ARNS,
    "iot:AttachPrincipalPolicy": {_CERT_ARN},
    "iot:GetPolicy": _DEVICE_POLICY_ARNS,
    "iot:ListPolicyVersions": _DEVICE_POLICY_ARNS,
    "iot:CreatePolicyVersion": _DEVICE_POLICY_ARNS,
    "iot:DeletePolicyVersion": _DEVICE_POLICY_ARNS,
    # Vehicle DELETE credential teardown (issues/2026-10-05-vehicle-delete-
    # leaves-iot-keys). The 2026-10-04 W5 ruling had dropped UpdateCertificate
    # / DeleteCertificate because the create path no longer needed them; the
    # delete route does. cert/* and thing/* are the narrowest resources these
    # actions take; ListAttachedPolicies has no resource type.
    "iot:UpdateCertificate": {_CERT_ARN},
    "iot:DeleteCertificate": {_CERT_ARN},
    "iot:DetachPolicy": {_CERT_ARN},
    "iot:DetachThingPrincipal": {_CERT_ARN},
    "iot:ListPrincipalThings": {_CERT_ARN},
    "iot:DescribeThing": {_THING_ARN},
    "iot:ListThingPrincipals": {_THING_ARN},
    "iot:DeleteThing": {_THING_ARN},
    "iot:ListAttachedPolicies": {"*"},
    # SDV OTA D4 ensure_thing_type (issue 2026-12-12-main-api-thing-type-grant-missing;
    # pinned here since issue 2026-12-17-device-policy-sim-client-ids-any-cert found it missing).
    "iot:CreateThingType": {f"arn:aws:iot:{_REGION}:{_ACCOUNT}:thingtype/*"},
    "iot:DescribeThingType": {f"arn:aws:iot:{_REGION}:{_ACCOUNT}:thingtype/*"},
}


def _resolve(node):
    """Collapse a synthesised ARN node to a plain string where possible."""
    if isinstance(node, str):
        return node
    if isinstance(node, dict):
        if set(node) == {"Ref"} and node["Ref"] == "AWS::Partition":
            return "aws"
        if set(node) == {"Ref"} and node["Ref"] == "AWS::Region":
            return _REGION
        if set(node) == {"Ref"} and node["Ref"] == "AWS::AccountId":
            return _ACCOUNT
        if "Fn::Join" in node:
            sep, parts = node["Fn::Join"]
            return sep.join(str(_resolve(p)) for p in parts)
        return json.dumps(node, sort_keys=True)
    return node


def _as_list(node) -> list:
    return node if isinstance(node, list) else [node]


def _synth() -> dict:
    from aws_cdk import App, Environment

    from stacks.ui_stack import UIStack  # noqa: PLC0415

    overrides = {"DEPLOYMENT_STAGE": _STAGE, "DRIVER_SELF_GUARD_ENABLED": "true"}
    saved = {k: os.environ.get(k) for k in overrides}
    os.environ.update(overrides)
    try:
        app = App(context={})
        UIStack(app, _UI_STACK, env=Environment(account=_ACCOUNT, region=_REGION))
        raw = app.synth().get_stack_by_name(_UI_STACK).template
        return json.loads(json.dumps(raw))
    finally:
        for k, v in saved.items():
            if v is None:
                os.environ.pop(k, None)
            else:
                os.environ[k] = v


@pytest.fixture(scope="module")
def template() -> dict:
    return _synth()


def _main_api_role_id(template: dict) -> str:
    candidates = []
    for logical_id, res in template["Resources"].items():
        if res.get("Type") != "AWS::Lambda::Function":
            continue
        props = res.get("Properties", {})
        env = (props.get("Environment") or {}).get("Variables") or {}
        if props.get("Handler") == "index.handler" and "FLEET_ENROLLMENT_TABLE_NAME" in env:
            candidates.append(props["Role"])
    assert len(candidates) == 1, f"expected one main_api Lambda, found {len(candidates)}"
    role = candidates[0]
    assert "Fn::GetAtt" in role, f"main_api Role is not a GetAtt on a role in this stack: {role!r}"
    return role["Fn::GetAtt"][0]


def _role_statements(template: dict, role_id: str) -> list[dict]:
    """Every statement that reaches the role from this template: inline policies,
    attached ``AWS::IAM::Policy`` resources, and customer-managed
    ``AWS::IAM::ManagedPolicy`` resources that list the role (review Group 2 W21)."""
    out: list[dict] = []
    role = template["Resources"][role_id]
    for pol in role.get("Properties", {}).get("Policies", []) or []:
        out.extend(pol["PolicyDocument"]["Statement"])
    for logical_id, res in template["Resources"].items():
        if res.get("Type") not in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
            continue
        roles = res["Properties"].get("Roles", [])
        if {"Ref": role_id} in roles:
            out.extend(res["Properties"]["PolicyDocument"]["Statement"])
    return out


#: The only managed policies the main API role may carry. An AWS-managed policy
#: such as AWSIoTFullAccess would grant iot:* without any statement in this
#: template, so the set is pinned exactly.
_EXPECTED_MANAGED_POLICY_SUFFIXES = {
    ":iam::aws:policy/service-role/AWSLambdaBasicExecutionRole",
    ":iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole",
}


def _managed_policy_arns(template: dict, role_id: str) -> set[str]:
    arns = template["Resources"][role_id].get("Properties", {}).get("ManagedPolicyArns", []) or []
    return {str(_resolve(a)) for a in arns}


def _iot_grants(statements: list[dict]) -> dict[str, set[str]]:
    grants: dict[str, set[str]] = {}
    for st in statements:
        if st.get("Effect") != "Allow":
            continue
        actions = [a for a in _as_list(st.get("Action", [])) if str(a).startswith("iot:") or a == "*"]
        if not actions:
            continue
        resources = {str(_resolve(r)) for r in _as_list(st.get("Resource", []))}
        for a in actions:
            grants.setdefault(a, set()).update(resources)
    return grants


def test_premise_role_found_and_has_iot_grants(template):
    statements = _role_statements(template, _main_api_role_id(template))
    assert statements, "no statements found for the main_api role"
    assert _iot_grants(statements), "the main_api role has no iot: grants; the selector is wrong"


def test_iot_grants_are_exactly_the_expected_set(template):
    grants = _iot_grants(_role_statements(template, _main_api_role_id(template)))
    assert grants == _EXPECTED, (
        "main_api role IoT grants differ from the expected set.\n"
        f"extra or changed: { {a: r for a, r in grants.items() if _EXPECTED.get(a) != r} }\n"
        f"missing: {sorted(set(_EXPECTED) - set(grants))}"
    )


def test_no_wildcard_iot_action(template):
    grants = _iot_grants(_role_statements(template, _main_api_role_id(template)))
    assert "iot:*" not in grants and "*" not in grants


def test_no_grant_touches_the_legacy_broad_policy(template):
    for st in _role_statements(template, _main_api_role_id(template)):
        for r in _as_list(st.get("Resource", [])):
            assert not str(_resolve(r)).endswith(_LEGACY_POLICY_SUFFIX), (
                f"statement {st.get('Sid') or st.get('Action')} grants on the legacy broad "
                "policy, which the spec says must never be written"
            )


def test_role_managed_policies_are_exactly_the_lambda_basics(template):
    """W21: a managed policy (AWS-managed or a customer-managed one referenced by ARN)
    would grant access no statement in this template shows.

    The one exception is `MainApiTablePolicy`, a customer-managed policy DEFINED in this
    template (issue 2026-10-05-main-api-table-grant), so its statements are shown; it
    must carry no IoT action.
    """
    role = template["Resources"][_main_api_role_id(template)]["Properties"]
    refs = [a for a in role.get("ManagedPolicyArns", []) or [] if isinstance(a, dict) and set(a) == {"Ref"}]
    assert [r["Ref"] for r in refs if r["Ref"].startswith("MainApiTablePolicy")] == [r["Ref"] for r in refs], refs
    assert len(refs) == 1, refs
    table_policy = template["Resources"][refs[0]["Ref"]]
    assert table_policy["Type"] == "AWS::IAM::ManagedPolicy"
    assert _iot_grants(table_policy["Properties"]["PolicyDocument"]["Statement"]) == {}
    arns = {str(_resolve(a)) for a in role.get("ManagedPolicyArns", []) or [] if a not in refs}
    assert len(arns) == len(_EXPECTED_MANAGED_POLICY_SUFFIXES), arns
    for suffix in _EXPECTED_MANAGED_POLICY_SUFFIXES:
        assert any(a.endswith(suffix) for a in arns), (suffix, arns)


@pytest.mark.parametrize("action", [
    "iot:CreatePolicy", "iot:GetPolicy", "iot:ListPolicyVersions",
    "iot:CreatePolicyVersion", "iot:DeletePolicyVersion",
])
def test_policy_management_names_the_exact_sim_policy_arn(template, action):
    """Issue 2026-12-17-device-policy-sim-client-ids-any-cert: main_api keeps
    CMS-Vehicle-IoT-Policy-Sim current, so it is named exactly (no policy/* or
    CMS-Vehicle-IoT-Policy-*)."""
    grants = _iot_grants(_role_statements(template, _main_api_role_id(template)))
    assert _SIM_POLICY_ARN in grants[action], grants[action]
    assert grants[action] == _DEVICE_POLICY_ARNS, grants[action]
    assert not any("*" in r for r in grants[action]), grants[action]
