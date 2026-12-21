# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Kafka DENY ACL for the shared SCRAM user on ``ota-control`` (security cycle 1 cdk W2).

IAM Denies do not govern SASL/SCRAM clients, so ``OtaStack`` provisions, at deploy, the binding
``User:iot-user`` / host ``*`` / ALL / DENY on TOPIC ``ota-control`` LITERAL. The handler is tested with a fake
``KafkaAdminClient``; the stack with its template.

Mutations these tests catch: permission ALLOW; principal ``User:*``; pattern PREFIXED or topic ``ota-*``; the
``describe_acls`` check removed; the role's resource widened to ``*``.

Run:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_ota_kafka_acl.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
for _dir in (str(_DEPLOYMENT), str(_HERE), str(_DEPLOYMENT.parent)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from kafka.admin import (ACL, ACLFilter, ACLOperation, ACLPermissionType,  # noqa: E402
                         ACLResourcePatternType, ResourceType)
from kafka.errors import NoError, SecurityDisabledError  # noqa: E402

from services.ota_kafka_acl import handler as acl  # noqa: E402
from stacks import ota_stack as ota  # noqa: E402
from test_ota_policy_helpers import role_statements  # noqa: E402
from test_ota_stack_resources import _CLUSTER_ARN, _of_type, _synth  # noqa: E402

_BOOTSTRAP = "b-1.example:9098,b-2.example:9098"


# ---------------------------------------------------------------- handler (fake admin client)

class FakeAdmin:
    def __init__(self, *, describe=None, create=None, create_error=None, delete=None):
        self.calls: list[tuple[str, object]] = []
        self._describe, self._create, self._create_error, self._delete = describe, create, create_error, delete
        self.closed = False

    def create_acls(self, acls):
        self.calls.append(("create_acls", acls))
        if self._create_error:
            raise self._create_error
        return self._create if self._create is not None else {"succeeded": list(acls), "failed": []}

    def describe_acls(self, acl_filter):
        self.calls.append(("describe_acls", acl_filter))
        return (self._describe if self._describe is not None else [acl.deny_binding()]), NoError

    def delete_acls(self, acl_filters):
        self.calls.append(("delete_acls", acl_filters))
        if self._delete is not None:
            return self._delete
        return [(f, [(acl.deny_binding(), NoError)], NoError) for f in acl_filters]

    def close(self):
        self.closed = True


def _run(request_type: str, admin: FakeAdmin, monkeypatch) -> dict:
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    seen = {}

    def factory(bootstrap, region):
        seen.update(bootstrap=bootstrap, region=region)
        return admin

    event = {"RequestType": request_type, "ResourceProperties": {"BootstrapServers": _BOOTSTRAP}}
    if request_type != "Create":
        event["PhysicalResourceId"] = acl.PHYSICAL_ID
    out = acl.handler(event, None, admin_factory=factory)
    assert seen == {"bootstrap": _BOOTSTRAP, "region": "us-west-2"}
    return out


def _assert_exact_binding(b) -> None:
    """Field by field against literals, not against the module's own constructor."""
    assert b.principal == "User:iot-user"
    assert b.host == "*"
    assert b.operation == ACLOperation.ALL
    assert b.permission_type == ACLPermissionType.DENY
    assert b.resource_pattern.resource_type == ResourceType.TOPIC
    assert b.resource_pattern.resource_name == "ota-control"
    assert b.resource_pattern.pattern_type == ACLResourcePatternType.LITERAL


def test_scram_username_matches_msk_stack_secret_template():
    src = (_DEPLOYMENT / "stacks" / "msk_stack.py").read_text()
    assert "secret_string_template='{\"username\": \"iot-user\"}'" in src
    assert acl.SCRAM_USERNAME == "iot-user"
    assert acl.CONTROL_TOPIC == ota.CONTROL_TOPIC


@pytest.mark.parametrize("request_type", ["Create", "Update"])
def test_create_and_update_create_exactly_the_deny_binding_then_describe_it(request_type, monkeypatch):
    admin = FakeAdmin()
    out = _run(request_type, admin, monkeypatch)
    assert out == {"PhysicalResourceId": acl.PHYSICAL_ID}
    assert [c[0] for c in admin.calls] == ["create_acls", "describe_acls"]
    (binding,) = admin.calls[0][1]
    assert isinstance(binding, ACL)
    _assert_exact_binding(binding)
    flt = admin.calls[1][1]
    assert isinstance(flt, ACLFilter)
    _assert_exact_binding(flt)
    assert admin.closed


@pytest.mark.parametrize("describe", [
    [],
    # Same binding but ALLOW, or PREFIXED: not the DENY binding.
    [ACL("User:iot-user", "*", ACLOperation.ALL, ACLPermissionType.ALLOW,
         acl.deny_binding().resource_pattern)],
], ids=["empty", "allow-only"])
def test_describe_missing_the_binding_fails_the_deploy(describe, monkeypatch):
    admin = FakeAdmin(describe=describe)
    with pytest.raises(RuntimeError, match="describe_acls does not show"):
        _run("Create", admin, monkeypatch)
    assert admin.closed


def test_create_acls_error_fails_the_deploy(monkeypatch):
    admin = FakeAdmin(create_error=SecurityDisabledError("no authorizer"))
    with pytest.raises(SecurityDisabledError):
        _run("Create", admin, monkeypatch)
    assert [c[0] for c in admin.calls] == ["create_acls"]
    assert admin.closed


def test_create_acls_reported_failure_fails_the_deploy(monkeypatch):
    admin = FakeAdmin(create={"succeeded": [], "failed": [(acl.deny_binding(), SecurityDisabledError)]})
    with pytest.raises(RuntimeError, match="create_acls did not create"):
        _run("Create", admin, monkeypatch)


def test_delete_removes_exactly_that_binding(monkeypatch):
    admin = FakeAdmin()
    _run("Delete", admin, monkeypatch)
    assert [c[0] for c in admin.calls] == ["delete_acls"]
    (flt,) = admin.calls[0][1]
    assert isinstance(flt, ACLFilter)
    _assert_exact_binding(flt)
    assert admin.closed


def test_delete_error_fails_the_resource(monkeypatch):
    admin = FakeAdmin(delete=[(acl.deny_filter(), [], SecurityDisabledError)])
    with pytest.raises(RuntimeError, match="delete_acls failed"):
        _run("Delete", admin, monkeypatch)


@pytest.mark.parametrize("request_type", ["Delete", "Update"])
def test_delete_and_update_answer_with_the_id_cloudformation_holds(request_type, monkeypatch):
    """A Create cancelled by a rollback leaves a CloudFormation-generated id; answering Delete with the constant
    failed the staging rollback (issue 2026-12-12-ota-stack-first-deploy-rollback)."""
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    generated = "cms-staging-ota-OtaControlScramDenyAcl-1VKZL0TW4C4RU"
    event = {"RequestType": request_type, "PhysicalResourceId": generated,
             "ResourceProperties": {"BootstrapServers": _BOOTSTRAP}}
    out = acl.handler(event, None, admin_factory=lambda b, r: FakeAdmin())
    assert out == {"PhysicalResourceId": generated}


def test_create_answers_with_the_constant_id(monkeypatch):
    monkeypatch.setenv("AWS_REGION", "us-west-2")
    event = {"RequestType": "Create", "ResourceProperties": {"BootstrapServers": _BOOTSTRAP}}
    assert acl.handler(event, None, admin_factory=lambda b, r: FakeAdmin()) == {
        "PhysicalResourceId": "ota-control-scram-deny"}


# ---------------------------------------------------------------- stack

_NETWORK_IDS = {"msk_vpc_id": "vpc-0example0000000a", "msk_security_group_id": "sg-0example0000000a",
                "msk_subnet_ids": ["subnet-0example000000a", "subnet-0example000000b"]}


def _synth_with_vpc_constructs() -> dict:
    from aws_cdk import App, Environment, Stack
    from aws_cdk import aws_ec2 as ec2
    from aws_cdk.assertions import Template

    app = App()
    env = Environment(account="123456789012", region="us-west-2")
    net = Stack(app, "Net", env=env)
    vpc = ec2.Vpc(net, "Vpc")
    sg = ec2.SecurityGroup(net, "MskSg", vpc=vpc)
    stack = ota.OtaStack(app, ota.stack_name("staging"), stage="staging", env=env, msk_cluster_arn=_CLUSTER_ARN,
                         vpc=vpc, msk_security_group=sg)
    return Template.from_stack(stack).to_json()


@pytest.fixture(scope="module")
def tpl() -> dict:
    return _synth(msk_cluster_arn=_CLUSTER_ARN, critical_events_enabled=True)


def _acl_resource(tpl: dict) -> tuple[str, dict]:
    ((lid, res),) = _of_type(tpl, "Custom::OtaKafkaAcl").items()
    return lid, res


def _acl_function(tpl: dict) -> tuple[str, dict]:
    ((lid, res),) = [(k, v) for k, v in _of_type(tpl, "AWS::Lambda::Function").items()
                     if v["Properties"].get("Handler") == "services.ota_kafka_acl.handler.handler"]
    return lid, res


def test_acl_resource_depends_on_the_topic_provisioner(tpl):
    _, res = _acl_resource(tpl)
    (topics_lid,) = _of_type(tpl, "AWS::CloudFormation::CustomResource")
    assert topics_lid in res["DependsOn"]


def test_acl_function_runs_in_the_msk_vpc_with_the_deps_layer(tpl):
    _, fn = _acl_function(tpl)
    p = fn["Properties"]
    assert p["VpcConfig"]["SecurityGroupIds"] == ["sg-0example0000000a"]
    assert sorted(p["VpcConfig"]["SubnetIds"]) == sorted(_NETWORK_IDS["msk_subnet_ids"])
    (layer_lid,) = _of_type(tpl, "AWS::Lambda::LayerVersion")
    assert p["Layers"] == [{"Ref": layer_lid}]
    assert p["Runtime"] == "python3.12"


def _acl_role_statements(tpl: dict) -> list[dict]:
    _, fn = _acl_function(tpl)
    role_lid = fn["Properties"]["Role"]["Fn::GetAtt"][0]
    roles = role_statements({ota.stack_name("staging"): tpl})
    (key,) = [k for k in roles if k.endswith("/" + role_lid + ">")]
    return roles[key]


_ENI_STAR_ACTIONS = {
    "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents",
    "ec2:CreateNetworkInterface", "ec2:DescribeNetworkInterfaces", "ec2:DescribeSubnets",
    "ec2:DeleteNetworkInterface", "ec2:AssignPrivateIpAddresses", "ec2:UnassignPrivateIpAddresses",
    "ec2:DescribeSecurityGroups", "ec2:DescribeVpcs"}


def test_acl_role_holds_only_cluster_admin_on_the_cluster_and_vpc_basics(tpl):
    stmts = [st for st in _acl_role_statements(tpl) if st["Effect"] == "Allow"]
    kafka = [st for st in stmts if any(a.startswith("kafka") for a in st["Action"])]
    assert len(kafka) == 1
    assert sorted(kafka[0]["Action"]) == ["kafka-cluster:AlterCluster", "kafka-cluster:Connect",
                                          "kafka-cluster:DescribeCluster"]
    assert kafka[0]["Resource"] == [_CLUSTER_ARN]
    for st in stmts:
        if st is kafka[0]:
            continue
        # Only the AWSLambdaVPCAccessExecutionRole basics, which require Resource "*".
        assert set(st["Action"]) <= _ENI_STAR_ACTIONS, st
    star = [st for st in stmts if "*" in st.get("Resource", [])]
    assert star and all(set(st["Action"]) <= _ENI_STAR_ACTIONS for st in star)
    flat = {a for st in stmts for a in st["Action"]}
    assert not any(a.startswith(("secretsmanager:", "kms:")) for a in flat)
    assert not flat & {"kafka-cluster:WriteData", "kafka-cluster:CreateTopic", "kafka-cluster:DeleteTopic",
                       "kafka-cluster:AlterTopic", "kafka-cluster:*"}


def test_acl_resource_exists_on_every_synth_path_with_a_cluster():
    # msk_*_id imports (what _synth adds) and VPC/SG constructs passed in.
    for t in (_synth(msk_cluster_arn=_CLUSTER_ARN), _synth_with_vpc_constructs()):
        assert _of_type(t, "AWS::CloudFormation::CustomResource"), "topic provisioner"
        _acl_resource(t)
        _acl_function(t)
    assert not _of_type(_synth(), "Custom::OtaKafkaAcl")


def test_cluster_without_msk_vpc_refuses_synth_rather_than_dropping_the_acl():
    with pytest.raises(ValueError, match="MSK VPC"):
        _synth(msk_cluster_arn=_CLUSTER_ARN, vpc=None)


def test_construct_refuses_without_vpc_kwargs():
    stack = ota.OtaStack.__new__(ota.OtaStack)
    with pytest.raises(ValueError, match="SCRAM DENY ACL needs the MSK VPC"):
        ota.OtaStack._add_control_scram_deny(stack, _CLUSTER_ARN, _BOOTSTRAP, {})
