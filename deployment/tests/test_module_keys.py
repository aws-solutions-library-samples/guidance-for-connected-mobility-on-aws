# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Module-owned SSM keys (spec 2026-12-17-platform-core-modules, D7 item 5, interfaces.md).

- Core writes nothing under ``/platform/<stage>/modules/`` except the fleet module's four registration keys.
- ``CmsModule.put_key`` refuses any path outside ``/platform/<stage>/modules/<id>/<area>/<name>``.
- ``grant_put_key`` gives exactly ``ssm:PutParameter`` on the one parameter ARN.
"""
import json
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SHARED = REPO / "shared"
sys.path.insert(0, str(SHARED / "python"))

CONTRACT_PATH = SHARED / "contract" / "platform-contract.json"
STAGE = "test"
ACCOUNT = "123456789012"
REGION = "us-west-2"
# Synth-time core keys a test-built platform must supply (D7: tests never read SSM).
# A StringList key is a JSON list, as in the platform-context file.
TEST_CONTEXT = {"mqtt/topic-schemes": ["cms"], "signal-extension-branch": "CMS"}


def require_shared() -> None:
    if not (SHARED / "python").is_dir() or not CONTRACT_PATH.is_file():
        pytest.fail("shared/ submodule not initialised: run make init")


def load_cms_platform():
    require_shared()
    try:
        import cms_platform as module
    except ImportError as exc:
        pytest.fail(f"shared/python/cms_platform does not import: {exc}")
    return module


def load_contract() -> dict:
    require_shared()
    return json.loads(CONTRACT_PATH.read_text())


def synth_core_templates() -> dict:
    """``{writer short name: synthesized template JSON}`` for every core stack, built with stage ``STAGE``.

    Same helper as ``test_platform_contract.py``: ``deployment/tests/platform_writers`` (G3 T1).
    """
    require_shared()
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from platform_writers import build_all

    return build_all(STAGE)


def _stack():
    from aws_cdk import App, Environment, Stack

    return Stack(App(), "ModuleKeysTest", env=Environment(account=ACCOUNT, region=REGION))


def _platform(cms_platform, stack):
    return cms_platform.CmsPlatform.from_stage(stack, STAGE, region=REGION, extension_context=dict(TEST_CONTEXT))


PSEUDO = {"AWS::Partition": "aws", "AWS::Region": REGION, "AWS::AccountId": ACCOUNT, "AWS::URLSuffix": "amazonaws.com"}


class Unresolved(Exception):
    """A value that isn't a plain string after resolving ``Fn::Join``, ``Fn::Sub`` and the pseudo parameters."""


def _sub(template: str) -> str:
    def one(match):
        name = match.group(1)
        if name.startswith("!"):
            return "${" + name[1:] + "}"
        if name not in PSEUDO:
            raise Unresolved(f"Fn::Sub variable ${{{name}}}")
        return PSEUDO[name]

    return re.sub(r"\$\{([^}]*)\}", one, template)


def _resolve_strict(value) -> str:
    """Flatten ``Fn::Join``, ``Fn::Sub`` (string form) and pseudo-parameter ``Ref``s; raise ``Unresolved`` otherwise."""
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and len(value) == 1:
        if "Ref" in value and value["Ref"] in PSEUDO:
            return PSEUDO[value["Ref"]]
        if "Fn::Join" in value:
            sep, parts = value["Fn::Join"]
            return sep.join(_resolve_strict(p) for p in parts)
        if "Fn::Sub" in value and isinstance(value["Fn::Sub"], str):
            return _sub(value["Fn::Sub"])
    raise Unresolved(json.dumps(value, sort_keys=True))


def _resolve(value):
    """``_resolve_strict``, keeping an unresolvable value visible as JSON (for failure messages and ARN lists)."""
    try:
        return _resolve_strict(value)
    except Unresolved:
        return json.dumps(value, sort_keys=True)


def _as_list(value):
    return value if isinstance(value, list) else [value]


# (a) core writes only the fleet registration keys under modules/


def core_module_key_offenders(core_templates: dict, registration_keys) -> list:
    """SSM parameters core writes under ``/platform/<stage>/modules/`` other than the fleet registration keys.

    A name that isn't a plain string after resolving ``Fn::Join``, ``Fn::Sub`` and the pseudo parameters counts as
    an offender: the test can't show it is outside ``modules/`` (fail closed).
    """
    prefix = f"/platform/{STAGE}/modules/"
    allowed = {f"{prefix}fleet/{name}" for name in registration_keys}
    offending = []
    for writer, template in core_templates.items():
        for resource in template.get("Resources", {}).values():
            if resource.get("Type") != "AWS::SSM::Parameter":
                continue
            raw = resource.get("Properties", {}).get("Name")
            try:
                name = _resolve_strict(raw)
            except Unresolved:
                offending.append(f"{writer}: unresolvable name {json.dumps(raw, sort_keys=True)}")
                continue
            if name.startswith(prefix) and name not in allowed:
                offending.append(f"{writer}: {name}")
    return offending


def _param(name) -> dict:
    return {"Resources": {"P": {"Type": "AWS::SSM::Parameter", "Properties": {"Name": name, "Value": "x"}}}}


REGISTRATION = ("version", "owner-repo", "api-url", "portal-screens")


@pytest.mark.parametrize("name", [
    pytest.param("/platform/test/modules/sdv/segments/ready", id="plain-module-key"),
    pytest.param({"Fn::Sub": "/platform/test/modules/sdv/segments/ready"}, id="sub-module-key"),
    pytest.param({"Fn::Sub": "/platform/${Stage}/core/x"}, id="sub-with-a-parameter"),
    pytest.param({"Fn::Join": ["", ["/platform/", {"Ref": "Stage"}, "/core/x"]]}, id="join-with-a-parameter"),
    pytest.param({"Fn::GetAtt": ["Something", "Name"]}, id="getatt"),
    pytest.param(None, id="no-name"),
])
def test_core_module_key_offenders_counts_module_and_unresolvable_names(name):
    assert core_module_key_offenders({"core": _param(name)}, REGISTRATION), name


@pytest.mark.parametrize("name", [
    pytest.param("/platform/test/modules/fleet/api-url", id="registration-key"),
    pytest.param("/platform/test/core/user-pool-id", id="core-key"),
    pytest.param({"Fn::Sub": "arn:${AWS::Partition}:x/platform/test/core/a"}, id="sub-with-pseudo"),
    pytest.param({"Fn::Join": ["", ["/platform/test/", "core/", {"Ref": "AWS::Region"}]]}, id="join-with-pseudo"),
])
def test_core_module_key_offenders_accepts_core_and_registration_names(name):
    assert core_module_key_offenders({"core": _param(name)}, REGISTRATION) == []


def test_core_writes_only_fleet_registration_keys_under_modules():
    contract = load_contract()
    core_templates = synth_core_templates()
    assert core_templates, "no core templates synthesized"
    assert len(contract["registrationKeys"]) == 4, contract["registrationKeys"]
    offending = core_module_key_offenders(core_templates, contract["registrationKeys"])
    assert not offending, "core writes module keys it does not own:\n" + "\n".join(offending)


# (b) CmsModule.put_key stays inside its own prefix

BAD_PATHS = [
    pytest.param("..", "assignments-table", id="area-dotdot"),
    pytest.param("../fleet", "api-url", id="area-climbs-to-other-module"),
    pytest.param("segments", "../../fleet/api-url", id="name-climbs-to-other-module"),
    pytest.param("fleet/segments", "x", id="area-names-other-module-path"),
    pytest.param("version", "x", id="area-is-registration-key-version"),
    pytest.param("owner-repo", "x", id="area-is-registration-key-owner-repo"),
    pytest.param("api-url", "x", id="area-is-registration-key-api-url"),
    pytest.param("portal-screens", "x", id="area-is-registration-key-portal-screens"),
    pytest.param("Segments", "assignments-table", id="upper-case-area"),
    pytest.param("segments", "Assignments-Table", id="upper-case-name"),
    pytest.param("segments/extra", "assignments-table", id="three-levels-in-area"),
    pytest.param("segments", "assignments/table", id="three-levels-in-name"),
    pytest.param("segments", "", id="empty-name"),
    pytest.param("", "assignments-table", id="empty-area"),
    pytest.param("segments", "assignments_table", id="underscore"),
]


@pytest.mark.parametrize("area,name", BAD_PATHS)
def test_put_key_refuses_path_outside_own_prefix(area, name):
    cms_platform = load_cms_platform()
    stack = _stack()
    module = cms_platform.CmsModule(stack, "Sdv", platform=_platform(cms_platform, stack), module_id="sdv")
    with pytest.raises((cms_platform.PlatformContextError, ValueError)):
        module.put_key(area, name, "value")


def test_put_key_accepts_own_area_key():
    cms_platform = load_cms_platform()
    from aws_cdk.assertions import Template

    stack = _stack()
    module = cms_platform.CmsModule(stack, "Sdv", platform=_platform(cms_platform, stack), module_id="sdv")
    module.put_key("segments", "assignments-table", "cms-test-sdv-assignments")
    params = Template.from_stack(stack).find_resources("AWS::SSM::Parameter")
    names = {_resolve(p["Properties"]["Name"]): p["Properties"].get("Value") for p in params.values()}
    expected = f"/platform/{STAGE}/modules/sdv/segments/assignments-table"
    assert names.get(expected) == "cms-test-sdv-assignments", names


# (c) grant_put_key: ssm:PutParameter on exactly one parameter ARN


def _function(stack, name):
    from aws_cdk import aws_lambda as lambda_

    return lambda_.Function(
        stack, name, runtime=lambda_.Runtime.PYTHON_3_12, handler="index.handler",
        code=lambda_.Code.from_inline("def handler(event, context):\n    return None\n"),
    )


def role_statements(template: dict, role_id: str) -> list:
    """Every IAM statement that applies to the role ``role_id``.

    Collected from ``AWS::IAM::Policy`` and ``AWS::IAM::ManagedPolicy`` resources whose ``Roles`` reference the role,
    and from the role's own inline ``Policies``.
    """
    ref = {"Ref": role_id}
    resources = template["Resources"]
    statements = []
    for resource in resources.values():
        if resource["Type"] in {"AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"}:
            if ref in resource["Properties"].get("Roles", []):
                statements += _as_list(resource["Properties"]["PolicyDocument"]["Statement"])
    for policy in resources[role_id]["Properties"].get("Policies", []):
        statements += _as_list(policy["PolicyDocument"]["Statement"])
    return statements


def test_role_statements_collects_every_policy_bearing_resource():
    stmt = {"Effect": "Allow", "Action": "ssm:*", "Resource": "*"}
    template = {"Resources": {
        "Role": {"Type": "AWS::IAM::Role", "Properties": {"Policies": [{"PolicyDocument": {"Statement": [stmt]}}]}},
        "Inline": {"Type": "AWS::IAM::Policy",
                   "Properties": {"Roles": [{"Ref": "Role"}], "PolicyDocument": {"Statement": [stmt]}}},
        "Managed": {"Type": "AWS::IAM::ManagedPolicy",
                    "Properties": {"Roles": [{"Ref": "Role"}], "PolicyDocument": {"Statement": stmt}}},
        "Other": {"Type": "AWS::IAM::ManagedPolicy",
                  "Properties": {"Roles": [{"Ref": "OtherRole"}], "PolicyDocument": {"Statement": [stmt]}}},
    }}
    assert role_statements(template, "Role") == [stmt, stmt, stmt]


def test_grant_put_key_grants_only_put_parameter_on_one_arn():
    cms_platform = load_cms_platform()
    from aws_cdk.assertions import Template

    stack = _stack()
    platform = _platform(cms_platform, stack)
    fn = _function(stack, "Evaluator")
    baseline = _function(stack, "NoGrant")
    cms_platform.grant_put_key(fn, platform, "sdv", "segments", "ready")

    role_id = stack.get_logical_id(fn.role.node.default_child)
    baseline_role_id = stack.get_logical_id(baseline.role.node.default_child)
    template = Template.from_stack(stack).to_json()
    statements = role_statements(template, role_id)

    expected_arn = f"arn:aws:ssm:{REGION}:{ACCOUNT}:parameter/platform/{STAGE}/modules/sdv/segments/ready"
    flat = [
        {
            "Effect": s.get("Effect"),
            "Action": sorted(_as_list(s.get("Action", []))),
            "Resource": sorted(_resolve(r) for r in _as_list(s.get("Resource", []))),
            "NotAction": s.get("NotAction"),
            "NotResource": s.get("NotResource"),
        }
        for s in statements
    ]
    assert flat == [
        {"Effect": "Allow", "Action": ["ssm:PutParameter"], "Resource": [expected_arn],
         "NotAction": None, "NotResource": None}
    ], json.dumps(flat, indent=2)

    managed = template["Resources"][role_id]["Properties"].get("ManagedPolicyArns")
    baseline_managed = template["Resources"][baseline_role_id]["Properties"].get("ManagedPolicyArns")
    assert managed == baseline_managed, f"grant_put_key changed ManagedPolicyArns: {managed} vs {baseline_managed}"
    assert role_statements(template, baseline_role_id) == [], "the no-grant function's role has statements"
