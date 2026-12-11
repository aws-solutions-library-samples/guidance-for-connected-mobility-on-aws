"""No CDK role in the Flink, UI or simulation stacks can write the event catalog, and the shared
Flink role has no Secrets Manager access.

`cms-{stage}-event-catalog` decides which readings raise alerts and how severe they are
(severity 4 = stop driving). Only the seed scripts, run with operator credentials, write it.
Before this change the shared Flink role, main_api and three simulator roles could write it, and
the Flink role carried the AWS managed `SecretsManagerReadWrite`.
Issue: issues/2026-12-08-catalog-write-and-flink-role-grants/.

The check is on the property, per role: an Allow whose action and resource patterns match a
catalog write (IAM wildcard rules), not cancelled by a Deny on the same role, fails. Each reader
keeps the read it needs (positive controls), so a fix that strips the read too is caught.
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parent.parent
for _d in (str(_DEPLOYMENT), str(_HERE.parent)):
    if _d not in sys.path:
        sys.path.insert(0, _d)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_CATALOG_ARN = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-{_STAGE}-event-catalog"
# Literal, not imported from stacks._catalog_grants: the test pins the list independently.
_WRITE_ACTIONS = [
    "dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem", "dynamodb:BatchWriteItem",
    "dynamodb:PartiQLInsert", "dynamodb:PartiQLUpdate", "dynamodb:PartiQLDelete",
    "dynamodb:DeleteTable", "dynamodb:UpdateTable",
]

# ── W1(a): known-safe AWS managed policy ARNs across all three templates ────────
# Any AWS managed policy (string or Fn::Join form) NOT in this set fails.
# Built from what the templates hold today; add here and in the stack when a new one is needed.
_KNOWN_SAFE_AWS_MANAGED_POLICIES = {
    # Flink: shared execution role
    "arn:aws:iam::aws:policy/AmazonKinesisAnalyticsFullAccess",
    "arn:aws:iam::aws:policy/AmazonVPCFullAccess",
    "arn:aws:iam::aws:policy/CloudWatchAgentServerPolicy",
    # Lambda execution (Flink CDK custom-deployment Lambda, Flink starter, UI roles, Sim Lambdas)
    "arn:aws:iam::aws:policy/service-role/AWSLambdaBasicExecutionRole",
    # UI main Lambda (VPC-attached)
    "arn:aws:iam::aws:policy/service-role/AWSLambdaVPCAccessExecutionRole",
    # UI API Gateway CloudWatch logging roles
    "arn:aws:iam::aws:policy/service-role/AmazonAPIGatewayPushToCloudWatchLogs",
    # Sim ECS exec role
    "arn:aws:iam::aws:policy/service-role/AmazonECSTaskExecutionRolePolicy",
    # Sim FWE instance role
    "arn:aws:iam::aws:policy/service-role/AmazonEC2ContainerServiceforEC2Role",
}

# ── W1(b): known-safe Fn::ImportValue export names in Allow statements ──────────
# Flink template cross-stack references to storage tables (not the catalog) and MSK cluster.
# Any other Fn::ImportValue in an Allow is treated as a possible catalog match (fail closed).
_KNOWN_SAFE_IMPORT_EXPORTS = {
    "cms-staging-msk-cluster-arn",                                                    # MSK cluster ARN
    "cms-staging-storage:ExportsOutputFnGetAttvehicles9004C116Arn41023DAD",           # vehicles table
    "cms-staging-storage:ExportsOutputFnGetAttfleetenrollment9F4A53D9ArnCE9A8D1A",   # fleet_enrollment table
    "cms-staging-storage:ExportsOutputFnGetAttmaintenanceevents779E8F3AArnA9832582",  # maintenance_events table
    "cms-staging-storage:ExportsOutputFnGetAttsafetyevents8C4354F5Arn679F729D",       # safety_events table
    "cms-staging-storage:ExportsOutputFnGetAtttelemetry41745FEBArn445B8436",          # telemetry table
    "cms-staging-storage:ExportsOutputFnGetAtttrips4A120948Arn4CBA5847",              # trips table
}

# ── sentinel ────────────────────────────────────────────────────────────────────
_UNRESOLVED = object()  # opaque token: cannot be resolved to a usable ARN string


# ── template helpers ────────────────────────────────────────────────────────────

def _resolve(node, template=None):
    """Resolve a CloudFormation node to a string, or return _UNRESOLVED.

    - Fn::Join: resolves recursively; returns _UNRESOLVED if any part is unresolved.
    - Fn::GetAtt [lid, Arn] on a DynamoDB table: resolved via its TableName (W1(b)).
    - Fn::ImportValue: if the export name is in _KNOWN_SAFE_IMPORT_EXPORTS, returns the
      name (which won't match the catalog ARN); otherwise returns _UNRESOLVED (W1(b)).
    - Ref to pseudo-parameters (AWS::Partition, AWS::Region, AWS::AccountId): resolved.
    - Fn::Sub string naming only those pseudo-parameters: resolved (A1b's settings-table grant).
    - Anything else: _UNRESOLVED.
    """
    if isinstance(node, str):
        return node
    if isinstance(node, dict) and "Fn::Join" in node:
        sep, parts = node["Fn::Join"]
        resolved_parts = [_resolve(p, template) for p in parts]
        if any(r is _UNRESOLVED for r in resolved_parts):
            return _UNRESOLVED
        return sep.join(resolved_parts)
    if node == {"Ref": "AWS::Partition"}:
        return "aws"
    if node == {"Ref": "AWS::Region"}:
        return _REGION
    if node == {"Ref": "AWS::AccountId"}:
        return _ACCOUNT
    # Fn::GetAtt [<logical id>, Arn] of a DynamoDB table: resolve via TableName (W1(b))
    if (isinstance(node, dict) and "Fn::GetAtt" in node and template is not None
            and isinstance(node["Fn::GetAtt"], list) and len(node["Fn::GetAtt"]) == 2
            and node["Fn::GetAtt"][1] == "Arn"):
        lid = node["Fn::GetAtt"][0]
        res_obj = template.get("Resources", {}).get(lid, {})
        if res_obj.get("Type") == "AWS::DynamoDB::Table":
            table_name = res_obj.get("Properties", {}).get("TableName")
            if isinstance(table_name, str):
                return f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{table_name}"
    # Fn::Sub with a plain string naming only the three pseudo-parameters: resolved. Any other
    # ${...} variable, or the [string, vars] list form, stays _UNRESOLVED (fail closed).
    if isinstance(node, dict) and set(node) == {"Fn::Sub"} and isinstance(node["Fn::Sub"], str):
        s = (node["Fn::Sub"].replace("${AWS::Partition}", "aws")
             .replace("${AWS::Region}", _REGION).replace("${AWS::AccountId}", _ACCOUNT))
        if "${" not in s:
            return s
    # Fn::ImportValue: safe exports pass through; unknown exports are _UNRESOLVED (W1(b))
    if isinstance(node, dict) and "Fn::ImportValue" in node:
        export_name = _resolve(node["Fn::ImportValue"], template)
        if isinstance(export_name, str) and export_name in _KNOWN_SAFE_IMPORT_EXPORTS:
            return export_name  # known non-catalog ARN; won't match the catalog
    return _UNRESOLVED


def _as_list(v):
    return v if isinstance(v, list) else [v]


def _iam_match(pattern: str, value: str) -> bool:
    """IAM wildcard match: `*` any run of characters, `?` one character, case-sensitive."""
    rx = "".join(".*" if c == "*" else "." if c == "?" else re.escape(c) for c in pattern)
    return re.fullmatch(rx, value) is not None


def _action_match(pattern: str, action: str) -> bool:
    # IAM action names are case-insensitive.
    return _iam_match(pattern.lower(), action.lower())


def _action_matches_secretsmanager(pattern: str) -> bool:
    """True if the action pattern could match any secretsmanager: action (W2).

    Covers: `*`, `secretsmanager:*`, `secretsmanager:SpecificAction`, and any pattern
    whose service part wildcard-matches 'secretsmanager' (e.g. `secret*:*`).
    """
    p = pattern.lower()
    if p == "*":
        return True
    if ":" not in p:
        return False
    service_part, _ = p.split(":", 1)
    return _iam_match(service_part, "secretsmanager")


def _role_statements(template: dict) -> dict:
    """role logical id -> every statement attached to it (inline, AWS::IAM::Policy, managed)."""
    res = template["Resources"]
    out = {rid: [] for rid, r in res.items() if r["Type"] == "AWS::IAM::Role"}
    for rid in out:
        props = res[rid].get("Properties", {})
        for p in props.get("Policies") or []:
            out[rid] += p["PolicyDocument"]["Statement"]
        for m in props.get("ManagedPolicyArns") or []:
            if isinstance(m, dict) and "Ref" in m and res.get(m["Ref"], {}).get("Type") == "AWS::IAM::ManagedPolicy":
                out[rid] += res[m["Ref"]]["Properties"]["PolicyDocument"]["Statement"]
    for pid, r in res.items():
        if r["Type"] not in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
            continue
        for ref in r["Properties"].get("Roles") or []:
            if isinstance(ref, dict) and ref.get("Ref") in out:
                out[ref["Ref"]] += r["Properties"]["PolicyDocument"]["Statement"]
    return out


def _stmt_covers(stmt: dict, action: str, arn: str) -> bool:
    """Check if a statement covers (action, arn). Used for Deny assertions.
    Unresolved resources are treated as non-matching (fail open — safe for Deny checks
    because we're asserting the Deny IS present and targets a known, resolvable ARN)."""
    assert "NotAction" not in stmt and "NotResource" not in stmt, stmt
    if not any(_action_match(a, action) for a in _as_list(stmt["Action"])):
        return False
    for r in _as_list(stmt["Resource"]):
        resolved = _resolve(r)
        if resolved is not _UNRESOLVED and _iam_match(resolved, arn):
            return True
    return False


def _stmt_covers_allow(stmt: dict, action: str, arn: str, template=None) -> bool:
    """In an Allow context: fail closed — unresolved resource counts as a possible match (W1(b))."""
    assert "NotAction" not in stmt and "NotResource" not in stmt, stmt
    if not any(_action_match(a, action) for a in _as_list(stmt["Action"])):
        return False
    for r in _as_list(stmt["Resource"]):
        resolved = _resolve(r, template)
        if resolved is _UNRESOLVED:
            return True   # unknown resource in Allow: could be anything
        if _iam_match(resolved, arn):
            return True
    return False


def _stmt_covers_deny(stmt: dict, action: str, arn: str, template=None) -> bool:
    """In a Deny context: fail open — unresolved resource does NOT cancel an Allow (W1(b))."""
    assert "NotAction" not in stmt and "NotResource" not in stmt, stmt
    if not any(_action_match(a, action) for a in _as_list(stmt["Action"])):
        return False
    for r in _as_list(stmt["Resource"]):
        resolved = _resolve(r, template)
        if resolved is not _UNRESOLVED and _iam_match(resolved, arn):
            return True
    return False


def _allowed(statements: list, action: str, arn: str, template=None) -> bool:
    """True iff (action, arn) is effectively allowed: at least one Allow covers it and no
    unconditional Deny cancels it. Denies carrying a Condition are ignored (W1(c))."""
    allow = any(
        s.get("Effect") == "Allow" and _stmt_covers_allow(s, action, arn, template)
        for s in statements
    )
    deny = any(
        s.get("Effect") == "Deny" and not s.get("Condition")
        and _stmt_covers_deny(s, action, arn, template)
        for s in statements
    )
    return allow and not deny


def _roles_with(template: dict, logical_prefix: str) -> list:
    roles = [rid for rid, r in template["Resources"].items()
             if r["Type"] == "AWS::IAM::Role" and rid.startswith(logical_prefix)]
    assert roles, f"no role {logical_prefix}* in the template"
    return roles


def _is_in_template_managed_policy(node, template) -> bool:
    return (isinstance(node, dict) and set(node) == {"Ref"}
            and template["Resources"].get(node["Ref"], {}).get("Type") == "AWS::IAM::ManagedPolicy")


def _assert_no_catalog_write(template: dict) -> None:
    # W1(a): all AWS managed policy ARNs (string or Fn::Join form) on every role must be
    # in the known-safe set. Ref entries point to in-template customer-managed policies: skip.
    for rid, r in template["Resources"].items():
        if r["Type"] != "AWS::IAM::Role":
            continue
        for m in r.get("Properties", {}).get("ManagedPolicyArns") or []:
            if isinstance(m, str):
                assert m in _KNOWN_SAFE_AWS_MANAGED_POLICIES, (
                    f"{rid}: unsafe AWS managed policy (string form) {m!r}")
            elif isinstance(m, dict) and "Fn::Join" in m:
                resolved = _resolve(m)   # pseudo-params only; no template needed
                assert resolved is not _UNRESOLVED, f"{rid}: unresolvable ManagedPolicyArn {m!r}"
                assert resolved in _KNOWN_SAFE_AWS_MANAGED_POLICIES, (
                    f"{rid}: unsafe AWS managed policy (join form) {resolved!r}")
            else:
                # Only a Ref to an in-template customer-managed policy may remain; its statements
                # are read by _role_statements. Anything else (an import, a parameter) fails.
                assert _is_in_template_managed_policy(m, template), f"{rid}: unreadable ManagedPolicyArn {m!r}"

    # No role can write the catalog
    by_role = _role_statements(template)
    assert by_role, "no IAM roles found: the template or the helper is wrong"
    leaks = [
        (rid, a) for rid, st in by_role.items()
        for a in _WRITE_ACTIONS if _allowed(st, a, _CATALOG_ARN, template)
    ]
    assert not leaks, f"roles that can write {_CATALOG_ARN}: {leaks}"

# ── synth fixtures ──────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def flink_template() -> dict:
    from aws_cdk import App, Environment, Stack
    from aws_cdk import aws_dynamodb as dynamodb
    from aws_cdk import aws_ec2 as ec2
    from stacks.flink_stack import FlinkStack

    env = Environment(account=_ACCOUNT, region=_REGION)
    app = App()
    net = Stack(app, f"cms-{_STAGE}-msk", env=env)
    vpc = ec2.Vpc(net, "Vpc", max_azs=2)
    sg = ec2.SecurityGroup(net, "MskSg", vpc=vpc)
    storage = Stack(app, f"cms-{_STAGE}-storage", env=env)
    pk = dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING)
    tables = {k: dynamodb.Table(storage, k, table_name=f"cms-{_STAGE}-storage-{k}", partition_key=pk)
              for k in ("vehicles", "fleet_enrollment", "maintenance_events", "safety_events", "telemetry", "trips")}
    FlinkStack(app, f"cms-{_STAGE}-flink", storage_tables=tables,
               msk_stack=SimpleNamespace(vpc=vpc, msk_security_group=sg, redis_endpoint="redis.test:6379"),
               env=env)
    return json.loads(json.dumps(app.synth().get_stack_by_name(f"cms-{_STAGE}-flink").template))


@pytest.fixture(scope="module")
def ui_template() -> dict:
    if not (_DEPLOYMENT.parent / "modules/cms_ui/source/frontend/build").is_dir():
        pytest.skip("synth needs modules/cms_ui/source/frontend/build (yarn build)")
    from aws_cdk import App, Environment
    from stacks.ui_stack import UIStack

    overrides = {"DEPLOYMENT_STAGE": _STAGE, "DRIVER_SELF_GUARD_ENABLED": "true"}
    saved = {k: os.environ.get(k) for k in overrides}
    os.environ.update(overrides)
    try:
        app = App()
        UIStack(app, f"cms-{_STAGE}-ui", env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(app.synth().get_stack_by_name(f"cms-{_STAGE}-ui").template))
    finally:
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


@pytest.fixture(scope="module")
def sim_template(tmp_path_factory) -> dict:
    from aws_cdk import App, Environment
    from stacks.simulation_stack import SimulationStack
    import stacks._stage_config as stage_config

    overrides = {"DEPLOYMENT_STAGE": _STAGE, "SIM_IMAGE_MODE_CMS_SIM_SERVICE": "asset",
                 "SIM_IMAGE_ALLOW_STALE": "1", "DEPLOY_SIMULATION": "true"}
    saved = {k: os.environ.get(k) for k in overrides}
    os.environ.update(overrides)
    saved_dir = stage_config.CONFIG_DIR
    stage_config.CONFIG_DIR = tmp_path_factory.mktemp("no-stage-config")
    try:
        app = App()
        SimulationStack(app, f"cms-{_STAGE}-simulation", env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(app.synth().get_stack_by_name(f"cms-{_STAGE}-simulation").template))
    finally:
        stage_config.CONFIG_DIR = saved_dir
        for k, v in saved.items():
            os.environ.pop(k, None) if v is None else os.environ.__setitem__(k, v)


# ── the helper itself ───────────────────────────────────────────────────────────

def test_matcher_sees_wildcards_and_denies():
    st = [{"Effect": "Allow", "Action": ["dynamodb:Put*"], "Resource": f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-staging-*"}]
    assert _allowed(st, "dynamodb:PutItem", _CATALOG_ARN)
    assert _allowed([{"Effect": "Allow", "Action": "*", "Resource": "*"}], "dynamodb:UpdateItem", _CATALOG_ARN)
    assert not _allowed(st + [{"Effect": "Deny", "Action": "dynamodb:PutItem", "Resource": _CATALOG_ARN}],
                        "dynamodb:PutItem", _CATALOG_ARN)
    assert not _allowed([{"Effect": "Allow", "Action": "dynamodb:PutItem",
                          "Resource": f"{_CATALOG_ARN}-other"}], "dynamodb:PutItem", _CATALOG_ARN)
    # W1(b): an Fn::ImportValue not in the allowlist in an Allow counts as a possible match
    assert _allowed([{"Effect": "Allow", "Action": "dynamodb:PutItem",
                      "Resource": {"Fn::ImportValue": "unknown-catalog-export"}}],
                    "dynamodb:PutItem", _CATALOG_ARN)
    # W1(c): a Deny carrying a Condition does not cancel the Allow
    assert _allowed(
        st + [{"Effect": "Deny", "Action": "dynamodb:PutItem", "Resource": _CATALOG_ARN,
               "Condition": {"StringEquals": {"aws:RequestedRegion": "eu-north-1"}}}],
        "dynamodb:PutItem", _CATALOG_ARN,
    )
    # W1(b): Fn::GetAtt on a DynamoDB table resolves via TableName (storage table != catalog)
    _mock_tpl = {"Resources": {"StorageVehiclesXXX": {
        "Type": "AWS::DynamoDB::Table",
        "Properties": {"TableName": "cms-staging-storage-vehicles"},
    }}}
    assert not _allowed(
        [{"Effect": "Allow", "Action": "dynamodb:PutItem",
          "Resource": {"Fn::GetAtt": ["StorageVehiclesXXX", "Arn"]}}],
        "dynamodb:PutItem", _CATALOG_ARN, template=_mock_tpl,
    )


# ── Flink ───────────────────────────────────────────────────────────────────────

def test_flink_no_role_can_write_the_event_catalog(flink_template):
    _assert_no_catalog_write(flink_template)


def test_flink_role_still_reads_the_event_catalog(flink_template):
    for rid in _roles_with(flink_template, "FlinkExecutionRole"):
        st = _role_statements(flink_template)[rid]
        for a in ("dynamodb:Scan", "dynamodb:GetItem"):
            assert _allowed(st, a, _CATALOG_ARN, flink_template), (rid, a)


def test_flink_role_denies_catalog_writes_explicitly(flink_template):
    # The shared role has a history of wildcard grants; the Deny keeps a later one from reopening writes.
    for rid in _roles_with(flink_template, "FlinkExecutionRole"):
        denies = [s for s in _role_statements(flink_template)[rid] if s.get("Effect") == "Deny"]
        for a in _WRITE_ACTIONS:
            assert any(_stmt_covers(s, a, _CATALOG_ARN) for s in denies), a


def test_flink_role_has_no_secrets_manager_access(flink_template):
    """W2: pin the full resolved ManagedPolicyArns list (string + Fn::Join; Ref entries are
    CDK in-stack overflow policies and are excluded from this pin). Fail on any Allow whose
    action pattern could match any secretsmanager: action."""
    res = flink_template["Resources"]
    for rid in _roles_with(flink_template, "FlinkExecutionRole"):
        props = res[rid]["Properties"]
        resolved_arns = []
        for m in props.get("ManagedPolicyArns") or []:
            if isinstance(m, str):
                resolved_arns.append(m)
            elif isinstance(m, dict) and "Fn::Join" in m:
                r = _resolve(m, flink_template)
                assert r is not _UNRESOLVED, f"{rid}: unresolvable ManagedPolicyArn {m!r}"
                resolved_arns.append(r)
            else:
                # A Ref to an in-stack CDK overflow policy (its statements are checked below);
                # any other form fails.
                assert _is_in_template_managed_policy(m, flink_template), f"{rid}: unreadable ManagedPolicyArn {m!r}"
        assert sorted(resolved_arns) == sorted([
            "arn:aws:iam::aws:policy/AmazonKinesisAnalyticsFullAccess",
            "arn:aws:iam::aws:policy/AmazonVPCFullAccess",
            "arn:aws:iam::aws:policy/CloudWatchAgentServerPolicy",
        ]), f"{rid}: {sorted(resolved_arns)}"
        for s in _role_statements(flink_template)[rid]:
            if s.get("Effect") != "Allow":
                continue
            for a in _as_list(s["Action"]):
                assert not _action_matches_secretsmanager(a), (rid, a, s)


# ── UI (main_api) ───────────────────────────────────────────────────────────────

def test_ui_no_role_can_write_the_event_catalog(ui_template):
    _assert_no_catalog_write(ui_template)


def test_main_api_still_scans_the_event_catalog(ui_template):
    fns = [r["Properties"] for r in ui_template["Resources"].values()
           if r["Type"] == "AWS::Lambda::Function" and r["Properties"].get("Handler") == "index.handler"
           and "FLEET_ENROLLMENT_TABLE_NAME" in ((r["Properties"].get("Environment") or {}).get("Variables") or {})]
    assert len(fns) == 1, len(fns)
    rid = fns[0]["Role"]["Fn::GetAtt"][0]
    st = _role_statements(ui_template)[rid]
    assert _allowed(st, "dynamodb:Scan", _CATALOG_ARN, ui_template)


# ── simulation ──────────────────────────────────────────────────────────────────

def test_simulation_no_role_can_write_the_event_catalog(sim_template):
    _assert_no_catalog_write(sim_template)


def test_simulation_readers_still_read_the_event_catalog(sim_template):
    # simulation_lambda.py _dtc_map_for_scenarios: GetItem (the sim API and the dispatcher's
    # start paths); the sim API also Scans in _get_faults (simulation_lambda.py:5575).
    # event_catalog_driver.py:45,48 Scans; event_catalog_loader.py:82 Scans.
    by_role = _role_statements(sim_template)
    for prefix in ("SimulationApiServiceRole", "LiveTierDispatcherRole", "WorkerTaskRole"):
        for rid in _roles_with(sim_template, prefix):
            assert _allowed(by_role[rid], "dynamodb:GetItem", _CATALOG_ARN, sim_template), rid
    for rid in _roles_with(sim_template, "SimulationApiServiceRole"):
        assert _allowed(by_role[rid], "dynamodb:Scan", _CATALOG_ARN, sim_template), rid
    for rid in _roles_with(sim_template, "WorkerTaskRole"):
        assert _allowed(by_role[rid], "dynamodb:Scan", _CATALOG_ARN, sim_template), rid


def test_simulation_worker_denies_catalog_writes_explicitly(sim_template):
    # Its `{prefix}-*` wildcard Allow covers the catalog; only the Deny keeps it read-only.
    for rid in _roles_with(sim_template, "WorkerTaskRole"):
        denies = [s for s in _role_statements(sim_template)[rid] if s.get("Effect") == "Deny"]
        for a in _WRITE_ACTIONS:
            assert any(_stmt_covers(s, a, _CATALOG_ARN) for s in denies), a


def test_resolve_fn_sub_pseudo_params_only():
    """Fn::Sub resolves only when every variable is a pseudo-parameter; otherwise fail closed."""
    ok = {"Fn::Sub": "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/cms-staging-simulation-settings"}
    assert _resolve(ok) == f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/cms-staging-simulation-settings"
    assert _resolve({"Fn::Sub": "arn:aws:dynamodb:${AWS::Region}:${AWS::AccountId}:table/${TableName}"}) is _UNRESOLVED
    assert _resolve({"Fn::Sub": ["arn:aws:dynamodb:${AWS::Region}:${AWS::AccountId}:table/${T}", {"T": "x"}]}) is _UNRESOLVED
    wide = {"Fn::Sub": "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/cms-staging-*"}
    assert _stmt_covers_allow({"Effect": "Allow", "Action": "dynamodb:PutItem", "Resource": wide},
                              "dynamodb:PutItem", _CATALOG_ARN)
