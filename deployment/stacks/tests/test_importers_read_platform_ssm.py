# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Importers read the platform runtime contract keys, not the ``cms-<stage>-ui-*`` or storage stream exports.

Spec 2026-12-17-platform-core-modules, Design § 1, Group 3 T2. Each stack is synthesized alone and must:

* carry no ``Fn::ImportValue`` whose export name contains ``-ui-`` or ``vehicles-stream-arn``;
* declare an ``AWS::SSM::Parameter::Value<String>`` template parameter defaulting to ``/platform/<stage>/<key>`` for
  each contract key it reads.

EvalUserStack refuses any stage but ``staging``, so it is synthesized at ``staging``; the others at ``test``.

Run (from ``deployment/``)::

    .venv/bin/python -m pytest stacks/tests/test_importers_read_platform_ssm.py -q -p no:cacheprovider
"""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest import mock

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
_REPO = _DEPLOYMENT.parent
for _dir in (str(_DEPLOYMENT), str(_HERE), str(_REPO)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_ACCOUNT = "123456789012"  # AWS documentation placeholder
_REGION = "us-west-2"
_SSM_TYPE = "AWS::SSM::Parameter::Value<String>"


def _template(stack) -> dict:
    from aws_cdk.assertions import Template

    return json.loads(json.dumps(Template.from_stack(stack).to_json()))


def _env():
    from aws_cdk import Environment

    return Environment(account=_ACCOUNT, region=_REGION)


def _synth_ota() -> dict:
    from aws_cdk import App

    from stacks import ota_stack as ota

    return _template(ota.OtaStack(App(), ota.stack_name("test"), stage="test", env=_env()))


def _synth_subscriptions() -> dict:
    from aws_cdk import App

    from stacks.subscriptions_stack import SubscriptionsStack

    with mock.patch.dict(os.environ, {"DEPLOYMENT_STAGE": "test"}):
        return _template(SubscriptionsStack(App(context={}), "cms-test-subscriptions", stage="test", env=_env()))


def _synth_data_processing() -> dict:
    from aws_cdk import App

    from stacks.data_processing_stack import DataProcessingStack

    with mock.patch.dict(os.environ, {"DEPLOYMENT_STAGE": "test"}):
        return _template(DataProcessingStack(App(context={}), "cms-test-data-processing", env=_env()))


def _synth_eval_user() -> dict:
    from aws_cdk import App

    from stacks.eval_user_stack import EvalUserStack

    with mock.patch.dict(os.environ, {"DEPLOYMENT_STAGE": "staging"}):
        return _template(EvalUserStack(App(), "cms-staging-eval-user", env=_env()))


def _synth_ws_fanout() -> dict:
    from aws_cdk import App

    from stacks.ws_fanout_stack import WsFanoutStack

    with mock.patch.dict(os.environ, {"BOOTSTRAP_SERVERS": "b-1:9098"}):
        return _template(WsFanoutStack(App(), "cms-test-ws-fanout", env=_env()))


#: stack -> (synth function, stage, contract keys it must read)
_CASES = {
    "ota": (_synth_ota, "test", {"auth/clients/cs-portal"}),
    "subscriptions": (_synth_subscriptions, "test", {"auth/user-pool-arn", "auth/clients/cs-portal"}),
    "data-processing": (_synth_data_processing, "test", {"auth/user-pool-arn", "auth/clients/cs-portal"}),
    "eval-user": (_synth_eval_user, "staging", {"auth/clients/fleet-console"}),
    "ws-fanout": (_synth_ws_fanout, "test", {"ws/url"}),
}

_TEMPLATES: dict[str, dict] = {}


def _tpl(name: str) -> dict:
    if name not in _TEMPLATES:
        _TEMPLATES[name] = _CASES[name][0]()
    return _TEMPLATES[name]


def _import_names(node) -> list[str]:
    """Every ``Fn::ImportValue`` export name in ``node`` (a literal string or a ``Fn::Join`` rendered to text)."""
    found: list[str] = []
    if isinstance(node, dict):
        for k, v in node.items():
            if k == "Fn::ImportValue":
                found.append(json.dumps(v) if not isinstance(v, str) else v)
            else:
                found.extend(_import_names(v))
    elif isinstance(node, list):
        for v in node:
            found.extend(_import_names(v))
    return found


#: Imports kept on purpose until M2 (Cognito) / M6 (stream): they feed create-only properties, and CloudFormation
#: replaces the resource on any change to that property's expression, even to the same resolved value (issue
#: 2026-12-22-m1-importer-switch-forces-replacement, option 2, PO 2026-12-23).
_KEPT_IMPORTS = {
    "ota": {"cms-test-ui-user-pool-arn"},                      # resource server + SiL runner client UserPoolId
    "eval-user": {"cms-staging-ui-user-pool-id"},              # EvalUser UserPoolId
    "subscriptions": {"cms-test-storage-vehicles-stream-arn"},  # availability listener EventSourceArn
}


@pytest.mark.parametrize("name", sorted(_CASES))
def test_no_ui_or_vehicles_stream_import(name):
    """Only the kept create-only imports remain. Mutation: put another key back on an import -> fails."""
    bad = {n for n in _import_names(_tpl(name)) if "-ui-" in n or "vehicles-stream-arn" in n}
    assert bad == _KEPT_IMPORTS.get(name, set()), f"{name} imports {sorted(bad)}"


def _pool_id_from_arn_import(export: str) -> dict:
    """The expression CDK's ``UserPool.from_user_pool_arn(Fn.import_value(...))`` renders for ``UserPoolId``,
    copied from the live cms-staging-ota template (2026-12-22)."""
    return {"Fn::Select": [1, {"Fn::Split": ["/", {"Fn::Select": [5, {"Fn::Split": [":", {"Fn::ImportValue": export}]}]}]}]}


#: (stack, resource type, logical-id prefix, property, exact expression the live stack has)
_KEPT_IMPORT_USES = [
    ("ota", "AWS::Cognito::UserPoolResourceServer", "CmsUserPoolOtaApiResou", "UserPoolId",
     _pool_id_from_arn_import("cms-test-ui-user-pool-arn")),
    ("ota", "AWS::Cognito::UserPoolClient", "CmsUserPoolOtaSilRunnerClient", "UserPoolId",
     _pool_id_from_arn_import("cms-test-ui-user-pool-arn")),
    ("eval-user", "AWS::Cognito::UserPoolUser", "EvalUser", "UserPoolId",
     {"Fn::ImportValue": "cms-staging-ui-user-pool-id"}),
    ("subscriptions", "AWS::Lambda::EventSourceMapping", "AvailabilityListener", "EventSourceArn",
     {"Fn::ImportValue": "cms-test-storage-vehicles-stream-arn"}),
]


@pytest.mark.parametrize("name,rtype,prefix,prop,expected", _KEPT_IMPORT_USES)
def test_create_only_property_keeps_its_import(name, rtype, prefix, prop, expected):
    """The four create-only properties keep the exact expression the live stacks have (with this test's stage), so
    a deploy plans no replacement: CloudFormation replaces on any change to the expression. Mutations: read one
    from SSM again, or wrap the import in another function -> fails."""
    hits = [r for lid, r in _tpl(name)["Resources"].items() if r["Type"] == rtype and lid.startswith(prefix)]
    assert hits, f"{name}: no {rtype} {prefix}*"
    for r in hits:
        assert r["Properties"][prop] == expected, f"{name}: {prefix} {prop} = {r['Properties'][prop]}"


@pytest.mark.parametrize("name", sorted(_CASES))
def test_reads_each_contract_key_from_ssm(name):
    _, stage, keys = _CASES[name]
    defaults = {p.get("Default") for p in _tpl(name).get("Parameters", {}).values() if p.get("Type") == _SSM_TYPE}
    missing = sorted(f"/platform/{stage}/{k}" for k in keys if f"/platform/{stage}/{k}" not in defaults)
    assert missing == [], f"{name} lacks SSM parameters {missing}; has {sorted(d for d in defaults if d)}"


# --- where each key is used (review p464 G3 A cycle 1, S1) ----------------------------------------------------------

def _consumer_label(rtype: str, path: list) -> str:
    """A stable name for the property that holds an SSM Ref: the env var name for Lambda and ECS container env,
    else the top-level property name."""
    if rtype == "AWS::Lambda::Function" and path[:2] == ["Environment", "Variables"] and len(path) > 2:
        return f"env:{path[2]}"
    if rtype == "AWS::ECS::TaskDefinition" and len(path) > 3 and path[2] == "Environment":
        return f"container-env:{path[3]}"
    return str(path[0])


def consumers(template: dict) -> dict[tuple[str, str, str], set[str]]:
    """``{(resource type, logical id or output id, property label): {platform keys referenced there}}``.

    Every ``Ref`` to an ``AWS::SSM::Parameter::Value<String>`` template parameter whose Default is a
    ``/platform/...`` key, anywhere in a resource's properties or an output's value."""
    params = {k: v["Default"] for k, v in template.get("Parameters", {}).items()
              if v.get("Type") == _SSM_TYPE and str(v.get("Default", "")).startswith("/platform/")}
    found: dict[tuple[str, str, str], set[str]] = {}

    def walk(node, path, rtype, lid, env_names):
        if isinstance(node, dict):
            if set(node) == {"Ref"} and node["Ref"] in params:
                label = _consumer_label(rtype, path)
                if label.startswith("container-env:"):
                    label = f"container-env:{env_names.get(tuple(path[:4]), path[3])}"
                found.setdefault((rtype, lid, label), set()).add(params[node["Ref"]])
                return
            for k, v in node.items():
                walk(v, [*path, k], rtype, lid, env_names)
        elif isinstance(node, list):
            for i, v in enumerate(node):
                walk(v, [*path, i], rtype, lid, env_names)

    for lid, r in template.get("Resources", {}).items():
        env_names = {}
        if r.get("Type") == "AWS::ECS::TaskDefinition":
            for i, c in enumerate(r["Properties"].get("ContainerDefinitions", [])):
                for j, e in enumerate(c.get("Environment", [])):
                    env_names[("ContainerDefinitions", i, "Environment", j)] = e.get("Name")
        walk(r.get("Properties", {}), [], r.get("Type"), lid, env_names)
    for oid, o in template.get("Outputs", {}).items():
        walk(o.get("Value"), ["Value"], "Output", oid, {})
    return found


#: stack -> [(resource type, logical-id prefix, property label, the one key it must read)]
_CONSUMERS = {
    "ota": [
        ("AWS::Lambda::Function", "OtaApiFunction", "env:OTA_USER_CLIENT_ID", "auth/clients/cs-portal"),
    ],
    "subscriptions": [
        ("AWS::Lambda::Function", "SubscriptionsAdminProv", "env:CS_PORTAL_CLIENT_ID", "auth/clients/cs-portal"),
        ("AWS::Lambda::Function", "SubscriptionsAdminProv", "env:USER_POOL_ID", "auth/user-pool-arn"),
        ("AWS::ApiGateway::Authorizer", "SubscriptionsCognitoAu", "ProviderARNs", "auth/user-pool-arn"),
    ],
    "data-processing": [
        ("AWS::Lambda::Function", "DataProcessingAPI", "env:CS_PORTAL_CLIENT_ID", "auth/clients/cs-portal"),
        ("AWS::ApiGateway::Authorizer", "DataProcessingAuthz", "ProviderARNs", "auth/user-pool-arn"),
    ],
    "eval-user": [
        ("Output", "EvalUserPoolClientId", "Value", "auth/clients/fleet-console"),
    ],
    "ws-fanout": [
        ("AWS::ECS::TaskDefinition", "FanoutTask", "container-env:WS_API_ENDPOINT", "ws/url"),
    ],
}


def assert_consumers(name: str, template: dict, stage: str, expected: list) -> None:
    found = consumers(template)
    for rtype, lid_prefix, label, key in expected:
        hits = {k: v for k, v in found.items() if k[0] == rtype and k[1].startswith(lid_prefix) and k[2] == label}
        assert hits, f"{name}: no {rtype} {lid_prefix}* reads a platform key in {label}; found {sorted(found)}"
        for where, keys in hits.items():
            assert keys == {f"/platform/{stage}/{key}"}, f"{name}: {where} reads {sorted(keys)}, expected {key}"


@pytest.mark.parametrize("name", sorted(_CONSUMERS))
def test_each_consumer_reads_its_key(name):
    assert_consumers(name, _tpl(name), _CASES[name][1], _CONSUMERS[name])


def test_subscriptions_cs_portal_env_on_every_lambda_that_has_it():
    """Every subscriptions Lambda that carries CS_PORTAL_CLIENT_ID reads it from the cs-portal key."""
    tpl = _tpl("subscriptions")
    for lid, r in tpl["Resources"].items():
        if r["Type"] != "AWS::Lambda::Function":
            continue
        if "CS_PORTAL_CLIENT_ID" in r["Properties"].get("Environment", {}).get("Variables", {}):
            assert consumers({"Parameters": tpl["Parameters"], "Resources": {lid: r}}).get(
                ("AWS::Lambda::Function", lid, "env:CS_PORTAL_CLIENT_ID")) == {
                f"/platform/{_CASES['subscriptions'][1]}/auth/clients/cs-portal"}, lid
