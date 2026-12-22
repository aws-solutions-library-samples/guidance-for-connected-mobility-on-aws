# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Closed writer and publisher sets across every CMS stack (SDV OTA v1a; RED until T5.2).

Spec 2026-12-10-sdv-ota-v1a, D26 C1.3 (S12), D28 (S18), D29. Synthesizes the whole CMS app
(``app.py``) once per session, in a child interpreter, into a temporary outdir that is
deleted when the session ends, then scans the identity policies of every role in every
template:

* S12: only the OTA sync role may ``iot:Publish`` on ``.../cms/fleetwise/vehicles/<thing>/ota/offer``;
* S18: only the OTA API and OtaStatusProcessor roles may ``kafka-cluster:WriteData`` on ``ota-control``,
  and no role may create, alter (including dynamic configuration) or delete it (D30);
* S1: no role but the OTA API role may ``kms:Sign`` with the OTA signing key (D30);
* D29: only those two roles may write ``cms-<stage>-ota-campaigns`` (seven data-plane actions);
* W1 (security cycle 1): only the OTA API role may write ``cms-<stage>-sw-bundles`` and ``-sw-catalog``;
* W-A (security cycle 2): only OtaStack's Kafka ACL provisioner role may ``kafka-cluster:AlterCluster`` on the MSK
  cluster (AlterCluster authorizes CreateAcls/DeleteAcls, so a holder could delete the ota-control SCRAM DENY ACL);
* W3 (security cycle 1): no principal may ``lambda:InvokeFunction``/``InvokeAsync`` the OTA API function
  (unqualified or qualified ARN). The allowed set is empty: API Gateway, EventBridge and the MSK mapping invoke
  through the function's resource policy, and a direct caller could forge ``requestContext.authorizer.claims``.

Matching is by a concrete sample ARN against every grant, with action and resource globs
expanded (``*``, ``topic/*``, ``table/*``, ``dynamodb:*``, ``dynamodb:Put*``), so a wildcard
grant cannot hide. Unresolvable CloudFormation tokens render as ``*`` (fail closed). An
unconditional Deny in the same role removes a grant (D26 C1.3 allows narrowing that way).
Helpers and their tests: ``test_ota_policy_helpers.py``.

Optional stacks are switched on so their roles are scanned too: simulation, LKS, FWE lake,
telemetry integration, DMS service events, owner visit history. The Connected Services UI,
subscriptions and consumer stacks need deploy-time context and are not synthesized here.
Roles, users and groups are scanned. ``ManagedPolicyArns`` entries are resolved across templates;
an AWS-managed ARN counts as ``*`` on ``*`` unless allowlisted in ``AWS_MANAGED_ALLOWLIST`` (D31).

Select these (about two minutes): ``-k cross_stack``.

Run:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_ota_app_scan.py -v -k cross_stack
"""
from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import tempfile
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
for _dir in (str(_DEPLOYMENT), str(_HERE)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from stacks import ota_stack as ota  # noqa: E402
from test_ota_policy_helpers import (  # noqa: E402
    DDB_WRITE_ACTIONS,
    IOT_PUBLISH_ACTIONS,
    KAFKA_ACL_ADMIN_ACTIONS,
    KAFKA_TOPIC_ADMIN_ACTIONS,
    KAFKA_WRITE_ACTIONS,
    KMS_SIGN_ACTIONS,
    LAMBDA_INVOKE_ACTIONS,
    kms_key_sample_arn,
    role_statements,
    roles_allowed,
    roles_with_action_on_key,
)

_ACCOUNT = "123456789012"  # AWS documentation placeholder
_REGION = "us-west-2"
_STAGE = "dev"  # a development stage: the driver-self guard does not demand config/<stage>.env

_SYNTH_ENV = {
    "CDK_DEFAULT_ACCOUNT": _ACCOUNT,
    "CDK_DEFAULT_REGION": _REGION,
    "AWS_REGION": _REGION,
    "DEPLOYMENT_STAGE": _STAGE,
    "SIM_IMAGE_ALLOW_STALE": "1",  # synth only; nothing is deployed
    "DEPLOY_SIMULATION": "true",
    "DEPLOY_LKS": "true",
    "DEPLOY_FWE_LAKE": "true",
    "DEPLOY_TELEMETRY_INTEGRATION": "true",
    "DEPLOY_DMS_SERVICE_EVENTS": "true",
    "DEPLOY_OWNER_VISIT_HISTORY": "true",
    "CDK_CONTEXT_JSON": json.dumps({"fwe_lake_alarm_email": "ops@example.com"}),
}
_CLEARED = ("MSK_CLUSTER_ARN", "CONNECTOR_NAME", "DEPLOY_CONNECTED_SERVICES_UI", "DEPLOY_SUBSCRIPTIONS",
            "DEPLOY_CONNECTED_SERVICES_CONSUMER")

_OFFER = f"arn:aws:iot:{_REGION}:{_ACCOUNT}:topic/cms/fleetwise/vehicles/VINSAMPLE00000001/ota/offer"
_CONTROL = (f"arn:aws:kafka:{_REGION}:{_ACCOUNT}:topic/cms-{_STAGE}-msk-cluster/"
            f"00000000-0000-0000-0000-000000000000-1/{ota.CONTROL_TOPIC}")
_TABLE = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{ota.campaigns_table_name(_STAGE)}"
_SW_TABLES = {name: f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{name}"
              for name in (ota.sw_bundles_table_name(_STAGE), ota.sw_catalog_table_name(_STAGE))}

_API_FN = f"arn:aws:lambda:{_REGION}:{_ACCOUNT}:function:{ota.api_function_name(_STAGE)}"
_API_FN_SAMPLES = (_API_FN, f"{_API_FN}:live")  # unqualified, and a version/alias qualifier

_SYNC = ota.sync_role_name(_STAGE, _REGION)
_API = ota.api_role_name(_STAGE, _REGION)
_STATUS = ota.status_role_name(_STAGE, _REGION)


@pytest.fixture(scope="session")
def app_templates() -> dict[str, dict]:
    """Stack name -> template, for the whole CMS app, synthesized once per session."""
    with tempfile.TemporaryDirectory(prefix="cms-ota-app-scan-") as outdir:
        env = {k: v for k, v in os.environ.items() if k not in _CLEARED}
        env.update(_SYNTH_ENV, CDK_OUTDIR=outdir)
        proc = subprocess.run([sys.executable, "app.py"], cwd=_DEPLOYMENT, env=env,
                              capture_output=True, text=True, timeout=900)
        assert proc.returncode == 0, f"app.py synth failed:\n{proc.stderr[-4000:]}"
        manifest = json.loads((Path(outdir) / "manifest.json").read_text())
        templates = {}
        for art_id, art in manifest["artifacts"].items():
            if art.get("type") == "aws:cloudformation:stack":
                name = art["properties"].get("stackName") or art_id
                templates[name] = json.loads((Path(outdir) / art["properties"]["templateFile"]).read_text())
        assert len(templates) >= 10, f"synth produced only {sorted(templates)}"
        return templates


@pytest.fixture(scope="session")
def statements(app_templates) -> dict[str, list[dict]]:
    return role_statements(app_templates)


def _ota_roles(app_templates) -> set[str]:
    """Role names defined in the OTA stack (the only place the allowed roles may live)."""
    tpl = app_templates.get(ota.stack_name(_STAGE), {})
    # Keyed by the real stack name so a generated-name role (``<generated:<stack>/<logical>>``) matches the scan's key.
    return set(role_statements({ota.stack_name(_STAGE): tpl})) if tpl else set()


def _check_closed_set(app_templates, statements, actions, resource, allowed: set[str], what: str,
                      found: dict[str, set[str]] | None = None):
    found = roles_allowed(statements, actions, resource) if found is None else found
    others = {r: sorted(a) for r, a in found.items() if r not in allowed}
    ota_roles = _ota_roles(app_templates)
    missing = sorted(r for r in allowed if r not in found or r not in ota_roles)
    problems = []
    if others:
        problems.append(f"roles outside the allowed set can {what}: " +
                        "; ".join(f"{r} {a}" for r, a in sorted(others.items())))
    if missing:
        problems.append(f"allowed roles missing from {ota.stack_name(_STAGE)} or lacking the grant: {missing}")
    assert not problems, "\n".join(problems)


def test_cross_stack_app_includes_ota_stack(app_templates):
    assert ota.stack_name(_STAGE) in app_templates, (
        f"{ota.stack_name(_STAGE)} is not in the synthesized app (app.py must register OtaStack); "
        f"stacks: {sorted(app_templates)}")


def test_cross_stack_s12_only_ota_sync_role_publishes_ota_offer(app_templates, statements):
    _check_closed_set(app_templates, statements, IOT_PUBLISH_ACTIONS, _OFFER, {_SYNC},
                      "iot:Publish on */ota/offer")


def test_cross_stack_s18_only_ota_api_and_status_roles_write_ota_control(app_templates, statements):
    _check_closed_set(app_templates, statements, KAFKA_WRITE_ACTIONS, _CONTROL, {_API, _STATUS},
                      f"kafka-cluster:WriteData on {ota.CONTROL_TOPIC}")


def test_cross_stack_d29_only_ota_api_and_status_roles_write_campaigns_table(app_templates, statements):
    _check_closed_set(app_templates, statements, DDB_WRITE_ACTIONS, _TABLE, {_API, _STATUS},
                      f"write {ota.campaigns_table_name(_STAGE)}")


@pytest.mark.parametrize("table", sorted(_SW_TABLES))
def test_cross_stack_w1_only_ota_api_role_writes_software_tables(app_templates, statements, table):
    # Security cycle 1 W1: bundles and catalog rows feed PROD signing, so only the OTA API writes them.
    _check_closed_set(app_templates, statements, DDB_WRITE_ACTIONS, _SW_TABLES[table], {_API}, f"write {table}")


_PROVISIONER_ALLOWED = frozenset({"kafka-cluster:CreateTopic"})


def _without_topic_provisioner(found: dict[str, set[str]]) -> dict[str, set[str]]:
    """*found* minus OtaStack's topic provisioner role (keyed on its logical id), which may hold
    ``CreateTopic`` on ota-control and no other admin action (``test_ota_stack_security.py``)."""
    provisioner = re.compile(rf"^<generated:{re.escape(ota.stack_name(_STAGE))}/OtaTopicProvisionerRole[0-9A-F]{{8}}>$")
    out = dict(found)
    for role in [r for r in out if provisioner.match(r)]:
        extra = sorted(out[role] - _PROVISIONER_ALLOWED)
        assert not extra, f"the OTA topic provisioner role {role} may only CreateTopic {ota.CONTROL_TOPIC}: {extra}"
        del out[role]
    return out


def test_cross_stack_s18_provisioner_exception_is_create_topic_only():
    """The exception is the provisioner's CreateTopic only, and only for that logical id."""
    prov = f"<generated:{ota.stack_name(_STAGE)}/OtaTopicProvisionerRoleFA6B758F>"
    assert _without_topic_provisioner({prov: {"kafka-cluster:CreateTopic"}}) == {}
    for action in ("kafka-cluster:AlterTopic", "kafka-cluster:AlterTopicDynamicConfiguration",
                   "kafka-cluster:DeleteTopic"):
        with pytest.raises(AssertionError, match="may only CreateTopic"):
            _without_topic_provisioner({prov: {"kafka-cluster:CreateTopic", action}})
    other = {f"<generated:{ota.stack_name(_STAGE)}/OtaApiRole12345678>": {"kafka-cluster:CreateTopic"},
             f"<generated:cms-{_STAGE}-flink/OtaTopicProvisionerRoleFA6B758F>": {"kafka-cluster:CreateTopic"},
             "cms-dev-ota-topic-provisioner": {"kafka-cluster:CreateTopic"}}
    assert _without_topic_provisioner(other) == other


def test_cross_stack_s18_no_role_administers_ota_control(app_templates, statements):
    """D30: CreateTopic/AlterTopic/AlterTopicDynamicConfiguration/DeleteTopic on ota-control, by any role.

    One exception: OtaStack's topic provisioner role (keyed on its logical id) may hold ``CreateTopic``
    and nothing else of the four, the reading in ``test_ota_stack_security.py``."""
    found = _without_topic_provisioner(roles_allowed(statements, KAFKA_TOPIC_ADMIN_ACTIONS, _CONTROL))
    _check_closed_set(app_templates, statements, KAFKA_TOPIC_ADMIN_ACTIONS, _CONTROL, set(),
                      f"administer topic {ota.CONTROL_TOPIC}", found=found)


def test_cross_stack_s1_only_ota_api_role_signs_with_ota_key(app_templates, statements):
    tpl = app_templates.get(ota.stack_name(_STAGE), {})
    keys = [k for k, v in (tpl.get("Resources") or {}).items() if v.get("Type") == "AWS::KMS::Key"
            and (v.get("Properties") or {}).get("KeyUsage") == "SIGN_VERIFY"]
    # C1.2: the release key and the wave-authorization key; the closed signer set holds for each.
    assert len(keys) == 2, f"expected two SIGN_VERIFY keys in {ota.stack_name(_STAGE)}, found {keys}"
    for key in keys:
        sample = kms_key_sample_arn(ota.stack_name(_STAGE), key, _REGION, _ACCOUNT)
        _check_closed_set(app_templates, statements, KMS_SIGN_ACTIONS, sample, {_API},
                          f"kms:Sign with the OTA key {key}",
                          found=roles_with_action_on_key(statements, KMS_SIGN_ACTIONS, sample))


def _api_invokers(statements) -> dict[str, set[str]]:
    """Principal key -> the invoke actions it holds on the OTA API function (either ARN form)."""
    found: dict[str, set[str]] = {}
    for sample in _API_FN_SAMPLES:
        for role, actions in roles_allowed(statements, LAMBDA_INVOKE_ACTIONS, sample).items():
            found.setdefault(role, set()).update(actions)
    return found


def _assert_no_api_invokers(found: dict[str, set[str]]) -> None:
    assert not found, ("principals can invoke the OTA API function directly (W3: forged approvers): " +
                       "; ".join(f"{r} {sorted(a)}" for r, a in sorted(found.items())))


def test_cross_stack_w3_no_principal_invokes_the_ota_api_function(app_templates, statements):
    # Security cycle 1 W3: identity-policy invoke grants on the OTA API function, from any stack.
    _assert_no_api_invokers(_api_invokers(statements))


def _third_role(*sts) -> dict[str, list[dict]]:
    tpl = {"Resources": {
        "Role": {"Type": "AWS::IAM::Role", "Properties": {"RoleName": "cms-dev-third-role-us-west-2"}},
        "Pol": {"Type": "AWS::IAM::Policy", "Properties": {
            "Roles": [{"Ref": "Role"}], "PolicyDocument": {"Version": "2012-10-17", "Statement": list(sts)}}},
    }}
    return role_statements({"third": tpl})


_INVOKE_GRANTS = {
    "function_arn": ("lambda:InvokeFunction", _API_FN),
    "function_star": ("lambda:InvokeFunction", f"arn:aws:lambda:{_REGION}:{_ACCOUNT}:function:*"),
    "prefix_wildcard": ("lambda:InvokeFunction", f"arn:aws:lambda:*:*:function:cms-{_STAGE}-*"),
    "qualified_star": ("lambda:InvokeFunction", f"{_API_FN}:*"),
    "star": ("lambda:InvokeFunction", "*"),
    "invoke_async": ("lambda:InvokeAsync", _API_FN),
    "lambda_star": ("lambda:*", "*"),
}


@pytest.mark.parametrize("grant", sorted(_INVOKE_GRANTS))
def test_cross_stack_w3_scan_fails_for_a_third_role_that_can_invoke(grant):
    action, resource = _INVOKE_GRANTS[grant]
    found = _api_invokers(_third_role({"Effect": "Allow", "Action": action, "Resource": resource}))
    assert "cms-dev-third-role-us-west-2" in found
    with pytest.raises(AssertionError, match="invoke the OTA API function directly"):
        _assert_no_api_invokers(found)


@pytest.mark.parametrize("grant", sorted(_INVOKE_GRANTS))
def test_cross_stack_w3_scan_passes_for_a_deny_of_the_same(grant):
    action, resource = _INVOKE_GRANTS[grant]
    _assert_no_api_invokers(_api_invokers(_third_role({"Effect": "Deny", "Action": action, "Resource": resource})))


def test_cross_stack_w3_scan_passes_for_another_function():
    other = f"arn:aws:lambda:{_REGION}:{_ACCOUNT}:function:cms-{_STAGE}-ota-sign-reconcile"
    _assert_no_api_invokers(_api_invokers(_third_role(
        {"Effect": "Allow", "Action": "lambda:InvokeFunction", "Resource": other})))


# --- Security cycle 2 W-A: AlterCluster (CreateAcls/DeleteAcls) on the MSK cluster -----------------------------------

_CLUSTER = (f"arn:aws:kafka:{_REGION}:{_ACCOUNT}:cluster/cms-{_STAGE}-msk-cluster/"
            f"00000000-0000-0000-0000-000000000000-1")
_CLUSTER_PATTERN = f"arn:aws:kafka:{_REGION}:{_ACCOUNT}:cluster/*/*"


def _acl_role_keys(app_templates) -> set[str]:
    """Principal keys of OtaStack's Kafka ACL provisioner role (generated name, keyed on its logical id)."""
    stack = ota.stack_name(_STAGE)
    res = (app_templates.get(stack, {}).get("Resources") or {})
    keys = {f"<generated:{stack}/{k}>" for k, v in res.items()
            if v.get("Type") == "AWS::IAM::Role" and re.fullmatch(r"OtaKafkaAclRole[0-9A-F]{8}", k)}
    assert len(keys) == 1, f"expected one OtaKafkaAclRole in {stack}, found {sorted(keys)}"
    return keys


def _check_alter_cluster(app_templates, statements):
    _check_closed_set(app_templates, statements, KAFKA_ACL_ADMIN_ACTIONS, _CLUSTER, _acl_role_keys(app_templates),
                      "kafka-cluster:AlterCluster on the MSK cluster (CreateAcls/DeleteAcls)")


def test_cross_stack_wa_only_ota_kafka_acl_role_alters_the_msk_cluster(app_templates, statements):
    _check_alter_cluster(app_templates, statements)


_ALTER_CLUSTER_GRANTS = {
    "cluster_arn": ("kafka-cluster:AlterCluster", _CLUSTER),
    "cluster_pattern": ("kafka-cluster:AlterCluster", _CLUSTER_PATTERN),
    "star": ("kafka-cluster:AlterCluster", "*"),
    "service_star": ("kafka-cluster:*", "*"),
}


@pytest.mark.parametrize("grant", sorted(_ALTER_CLUSTER_GRANTS))
def test_cross_stack_wa_scan_fails_for_a_third_role_that_can_alter_cluster(app_templates, statements, grant):
    action, resource = _ALTER_CLUSTER_GRANTS[grant]
    merged = {**statements, **_third_role({"Effect": "Allow", "Action": action, "Resource": resource})}
    with pytest.raises(AssertionError, match="cms-dev-third-role-us-west-2"):
        _check_alter_cluster(app_templates, merged)


@pytest.mark.parametrize("grant", sorted(_ALTER_CLUSTER_GRANTS))
def test_cross_stack_wa_scan_passes_for_a_deny_of_the_same(app_templates, statements, grant):
    action, resource = _ALTER_CLUSTER_GRANTS[grant]
    merged = {**statements, **_third_role({"Effect": "Deny", "Action": action, "Resource": resource})}
    _check_alter_cluster(app_templates, merged)


_ACL_DENY_ROLES = {
    "flink_execution_role": (f"cms-{_STAGE}-flink", "FlinkExecutionRole"),
    "telemetry_vpc_eni_role": (f"cms-{_STAGE}-telemetry-integration", "IoTCreateVpcENIRole"),
}


@pytest.mark.parametrize("which", sorted(_ACL_DENY_ROLES))
def test_cross_stack_wa_deny_kafka_acl_admin_is_pinned(app_templates, statements, which):
    stack, logical = _ACL_DENY_ROLES[which]
    keys = [k for k in statements if re.fullmatch(rf"<generated:{re.escape(stack)}/{logical}[0-9A-F]{{8}}>", k)]
    assert len(keys) == 1, f"expected one {logical} in {stack}, found {keys}"
    denies = [s for s in statements[keys[0]] if s.get("Sid") == "DenyKafkaAclAdmin"]
    assert len(denies) == 1, f"{keys[0]} lacks exactly one DenyKafkaAclAdmin statement: {denies}"
    (st,) = denies
    assert st["Effect"] == "Deny"
    assert not st.get("Condition")
    actions = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
    assert actions == ["kafka-cluster:AlterCluster"]
    resources = st["Resource"] if isinstance(st["Resource"], list) else [st["Resource"]]
    assert sorted(resources) == sorted([_CLUSTER_PATTERN, "*"])
