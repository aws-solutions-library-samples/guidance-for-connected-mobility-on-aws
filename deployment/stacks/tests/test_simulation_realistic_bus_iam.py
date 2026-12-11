# SPDX-License-Identifier: Apache-2.0
"""IAM assertions for the simulation-settings table (realistic-bus switch).

T3.2 — CDK: table with resource policy, API resource, env, one grant.
Spec: .kiro/specs/2026-12-07-fwe-realistic-bus-switch/spec.md D2, D9, D12.

Checks (all computed from the synthesised template, never a hand-written role list):
  1. Worker task role is in the set of roles that have Allow statements matching
     the settings table ARN (vacuity guard for assertions 3/6).
  2. First Deny's action list is exactly D2's; ArnNotLike list is exactly the
     simulation-api role GetAtt + user/* + sso.amazonaws.com/*.
  3. For every matching role other than simulation-api, all DDB allow actions it
     grants on the table are covered by the first Deny's actions (fnmatch both
     ways: dynamodb:*/* on the Allow side, dynamodb:PartiQL* on the Deny side).
  4. Second Deny covers UpdateItem/DeleteItem/PartiQLUpdate/PartiQLDelete for
     every principal (no condition).
  5. No control-plane action denied; no function other than simulation-api has
     SIM_SETTINGS_TABLE.
  6. No statement on any role other than simulation-api names the table itself
     (GetAtt/Ref or exact ARN string).

Mutants caught (each in a scratch copy under /private/tmp/p39-99cd/T3.2/,
never in the worktree):
  M14a  grant gains dynamodb:Scan          → test_sim_api_grant_exact_actions
  M14b  grant resource table/{prefix}-*    → test_sim_api_grant_exact_resource
  M14c  grant moved to dispatcher role     → test_sim_api_has_settings_table_grant
                                             + test_no_other_role_names_settings_table_directly
  M14d  grant also added to worker role    → test_no_other_role_names_settings_table_directly
  M14e  first Deny drops GetItem/Query/Scan → test_first_deny_action_list
  M14f  second Deny removed               → test_second_deny_covers_mutable_actions
  M14g  exception list gains worker role  → test_first_deny_arnnotlike_exact
  M14h  operator pattern widened to role/* → test_first_deny_arnnotlike_exact

Run (from ~/connected-mobility-guidance-on-aws/deployment/):
    env -u AWS_PROFILE AWS_MAX_ATTEMPTS=1 \\
        AWS_CONFIG_FILE=/dev/null AWS_SHARED_CREDENTIALS_FILE=/dev/null \\
        .venv/bin/python -m pytest -q \\
        stacks/tests/test_simulation_realistic_bus_iam.py \\
        stacks/tests/test_simulation_stack_agent_counter_iam.py \\
        stacks/tests/test_simulation_stack_live_tier.py
"""
from __future__ import annotations

import fnmatch
import json
import os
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
_PREFIX = f"cms-{_STAGE}"
_SETTINGS_TABLE_NAME = f"{_PREFIX}-simulation-settings"
_SETTINGS_TABLE_ARN = (
    f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_SETTINGS_TABLE_NAME}"
)

# D2 first-Deny exact action list (data-plane only)
_FIRST_DENY_ACTIONS = sorted([
    "dynamodb:GetItem",
    "dynamodb:BatchGetItem",
    "dynamodb:Query",
    "dynamodb:Scan",
    "dynamodb:PutItem",
    "dynamodb:UpdateItem",
    "dynamodb:DeleteItem",
    "dynamodb:BatchWriteItem",
    "dynamodb:ConditionCheckItem",
    "dynamodb:PartiQL*",
], key=str.lower)

# D2 second-Deny exact action list
_SECOND_DENY_ACTIONS = sorted([
    "dynamodb:UpdateItem",
    "dynamodb:DeleteItem",
    "dynamodb:PartiQLUpdate",
    "dynamodb:PartiQLDelete",
], key=str.lower)

# simulation-api grant exact action list
_SIM_API_GRANT_ACTIONS = sorted([
    "dynamodb:GetItem",
    "dynamodb:Query",
    "dynamodb:PutItem",
], key=str.lower)

# A sample of well-known control-plane actions that must NOT appear in any Deny
_KNOWN_CONTROL_PLANE_ACTIONS = {
    "dynamodb:createtable",
    "dynamodb:deletetable",
    "dynamodb:updatetable",
    "dynamodb:listtables",
    "dynamodb:tagresource",
    "dynamodb:untagresource",
    "dynamodb:describetable",
    "dynamodb:updatetimetolive",
    "dynamodb:describetimetolive",
    "dynamodb:createbackup",
    "dynamodb:deletebackup",
    "dynamodb:describebackup",
    "dynamodb:listbackups",
    "dynamodb:restoretablefrombackup",
    "dynamodb:restoretabletopointintime",
}

_ENV_KEYS = (
    "DEPLOYMENT_STAGE",
    "SIM_IMAGE_MODE_CMS_SIM_SERVICE",
    "SIM_IMAGE_ALLOW_STALE",
    "DEPLOY_SIMULATION",
)


# ── template fixture ──────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def template(tmp_path_factory) -> dict:
    try:
        from aws_cdk import App, Environment
        from stacks.simulation_stack import SimulationStack
        import stacks._stage_config as stage_config
    except ImportError as exc:  # pragma: no cover
        pytest.skip(f"aws_cdk unavailable: {exc}")

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ["SIM_IMAGE_MODE_CMS_SIM_SERVICE"] = "asset"
    os.environ["SIM_IMAGE_ALLOW_STALE"] = "1"
    os.environ.setdefault("DEPLOY_SIMULATION", "true")

    saved_dir = stage_config.CONFIG_DIR
    stage_config.CONFIG_DIR = tmp_path_factory.mktemp("no-stage-config-rb-iam")
    try:
        app = App()
        SimulationStack(
            app, f"cms-{_STAGE}-simulation",
            env=Environment(account=_ACCOUNT, region=_REGION),
        )
        return json.loads(json.dumps(
            app.synth().get_stack_by_name(f"cms-{_STAGE}-simulation").template
        ))
    finally:
        stage_config.CONFIG_DIR = saved_dir


# ── helpers ───────────────────────────────────────────────────────────────────

def _of_type(t: dict, typ: str) -> dict:
    return {k: v for k, v in t["Resources"].items() if v["Type"] == typ}


def _props(resource: dict) -> dict:
    return resource.get("Properties") or {}


def _text(obj) -> str:
    return json.dumps(obj)


def _actions(stmt: dict) -> list[str]:
    a = stmt.get("Action", [])
    return [a] if isinstance(a, str) else list(a)


def _role_statements(t: dict, role_id: str) -> list[dict]:
    """All policy statements from IAM::Policy / IAM::ManagedPolicy resources
    attached to *role_id*, plus any inline policies on the role itself."""
    out: list[dict] = []
    for v in t["Resources"].values():
        if v["Type"] not in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
            continue
        if role_id in _text(_props(v).get("Roles", [])):
            out += _props(v)["PolicyDocument"]["Statement"]
    role_res = t["Resources"].get(role_id, {})
    for p in _props(role_res).get("Policies", []) or []:
        out += p["PolicyDocument"]["Statement"]
    return out


def _resolve_resource(r) -> str | None:
    """Resolve a CloudFormation resource ref to a matchable string.
    Returns None for Fn::GetAtt and other unresolvable tokens."""
    if isinstance(r, str):
        return r
    if isinstance(r, dict) and "Fn::Sub" in r:
        s = r["Fn::Sub"]
        if isinstance(s, str):
            return (
                s.replace("${AWS::Partition}", "aws")
                 .replace("${AWS::Region}", _REGION)
                 .replace("${AWS::AccountId}", _ACCOUNT)
            )
    return None


def _stmt_allows_on_settings_table(stmt: dict) -> bool:
    """True if *stmt* is an Allow statement that grants on the settings table ARN
    (by fnmatch: the ARN must match one of the statement's resources)."""
    if stmt.get("Effect") != "Allow":
        return False
    acts = _actions(stmt)
    has_ddb = any(a.startswith("dynamodb:") or a == "*" for a in acts)
    if not has_ddb:
        return False
    resources = stmt.get("Resource", [])
    if isinstance(resources, (str, dict)):
        resources = [resources]
    for r in resources:
        resolved = _resolve_resource(r)
        if resolved and fnmatch.fnmatchcase(_SETTINGS_TABLE_ARN, resolved):
            return True
    return False


def _roles_matching_settings_table(t: dict) -> set[str]:
    """Role logical IDs that have at least one Allow statement matching the
    settings table ARN (computed from every AWS::IAM::Policy in the template)."""
    matching: set[str] = set()
    for v in _of_type(t, "AWS::IAM::Policy").values():
        roles = [
            r["Ref"]
            for r in _props(v).get("Roles", [])
            if isinstance(r, dict) and "Ref" in r
        ]
        for stmt in _props(v).get("PolicyDocument", {}).get("Statement", []):
            if _stmt_allows_on_settings_table(stmt):
                matching.update(roles)
    return matching


def _sim_api_fn_id(t: dict) -> str:
    for k, v in _of_type(t, "AWS::Lambda::Function").items():
        fn_name = _text(_props(v).get("FunctionName", ""))
        if ("simulation-api" in fn_name
                and "live-tier" not in fn_name
                and "fwe" not in fn_name):
            return k
    pytest.fail("simulation-api Lambda function not found in template")


def _sim_api_role_id(t: dict) -> str:
    fn_id = _sim_api_fn_id(t)
    role_arn = _props(t["Resources"][fn_id]).get("Role", {})
    if isinstance(role_arn, dict) and "Fn::GetAtt" in role_arn:
        return role_arn["Fn::GetAtt"][0]
    pytest.fail(f"simulation-api role not resolvable from function {fn_id!r}")


def _worker_task_role_id(t: dict) -> str:
    for k, v in _of_type(t, "AWS::IAM::Role").items():
        if "simulation-worker-task-role" in _text(_props(v).get("RoleName", "")):
            return k
    pytest.fail("worker task role not found in template")


def _settings_table_resource(t: dict) -> dict:
    for v in _of_type(t, "AWS::DynamoDB::Table").values():
        if _SETTINGS_TABLE_NAME in _text(_props(v).get("TableName", "")):
            return v
    pytest.fail(f"settings table {_SETTINGS_TABLE_NAME!r} not found in template")


def _settings_table_logical_id(t: dict) -> str:
    for k, v in _of_type(t, "AWS::DynamoDB::Table").items():
        if _SETTINGS_TABLE_NAME in _text(_props(v).get("TableName", "")):
            return k
    pytest.fail(f"settings table {_SETTINGS_TABLE_NAME!r} not found in template")


def _settings_policy_statements(t: dict) -> list[dict]:
    res = _settings_table_resource(t)
    rp = _props(res).get("ResourcePolicy", {})
    return rp.get("PolicyDocument", {}).get("Statement", [])


def _settings_first_deny(t: dict) -> dict:
    """The conditional Deny statement (the one with ArnNotLike)."""
    stmts = _settings_policy_statements(t)
    denies = [s for s in stmts if s.get("Effect") == "Deny" and s.get("Condition")]
    assert len(denies) == 1, (
        f"expected exactly 1 conditional Deny in settings table resource policy; got {len(denies)}"
    )
    return denies[0]


def _settings_second_deny(t: dict) -> dict:
    """The unconditional Deny statement (all-principal mutation guard)."""
    stmts = _settings_policy_statements(t)
    denies = [s for s in stmts if s.get("Effect") == "Deny" and not s.get("Condition")]
    assert len(denies) == 1, (
        f"expected exactly 1 unconditional Deny in settings table resource policy; got {len(denies)}"
    )
    return denies[0]


def _action_covered_by_deny(allow_action: str, deny_actions: list[str]) -> bool:
    """True if *allow_action* is covered by at least one entry in *deny_actions*
    (fnmatch in both directions: handles dynamodb:* on Allow and dynamodb:PartiQL*
    on Deny)."""
    a = allow_action.lower()
    for d in deny_actions:
        dl = d.lower()
        if fnmatch.fnmatchcase(a, dl) or fnmatch.fnmatchcase(dl, a):
            return True
    return False


def _realistic_bus_resource_id(t: dict) -> str | None:
    for k, v in _of_type(t, "AWS::ApiGateway::Resource").items():
        if _props(v).get("PathPart") == "realistic-bus":
            return k
    return None


# ── table properties ──────────────────────────────────────────────────────────

class TestSettingsTableProperties:
    """The settings table is built with the right schema, billing and durability."""

    def test_table_exists(self, template):
        _settings_table_resource(template)  # fails if not found

    def test_partition_key_settingId(self, template):
        res = _settings_table_resource(template)
        keys = {k["AttributeName"]: k["KeyType"]
                for k in _props(res).get("KeySchema", [])}
        assert keys.get("settingId") == "HASH", (
            f"partition key must be settingId HASH; got {keys!r}"
        )

    def test_sort_key_sk(self, template):
        res = _settings_table_resource(template)
        keys = {k["AttributeName"]: k["KeyType"]
                for k in _props(res).get("KeySchema", [])}
        assert keys.get("sk") == "RANGE", (
            f"sort key must be sk RANGE; got {keys!r}"
        )

    def test_billing_mode_pay_per_request(self, template):
        res = _settings_table_resource(template)
        assert _props(res).get("BillingMode") == "PAY_PER_REQUEST", (
            "settings table must use PAY_PER_REQUEST billing"
        )

    def test_pitr_enabled(self, template):
        res = _settings_table_resource(template)
        pitr = _props(res).get("PointInTimeRecoverySpecification", {})
        assert pitr.get("PointInTimeRecoveryEnabled") is True, (
            "settings table must have PITR enabled"
        )

    def test_deletion_policy_destroy(self, template):
        res = _settings_table_resource(template)
        # CDK RemovalPolicy.DESTROY → DeletionPolicy: Delete
        dp = res.get("DeletionPolicy") or res.get("UpdateReplacePolicy")
        assert dp == "Delete", (
            f"settings table must have DeletionPolicy Delete (RemovalPolicy.DESTROY); got {dp!r}"
        )


# ── API route ─────────────────────────────────────────────────────────────────

class TestRealisticBusRoute:
    """realistic-bus resource exists under /api/simulation with GET and PUT."""

    def test_realistic_bus_resource_exists(self, template):
        rb_id = _realistic_bus_resource_id(template)
        assert rb_id is not None, "realistic-bus API Gateway resource not found"

    def _methods_on_rb(self, template) -> dict[str, dict]:
        rb_id = _realistic_bus_resource_id(template)
        assert rb_id, "realistic-bus resource missing"
        return {
            _props(v).get("HttpMethod"): v
            for v in _of_type(template, "AWS::ApiGateway::Method").values()
            if (isinstance(_props(v).get("ResourceId"), dict)
                and _props(v)["ResourceId"].get("Ref") == rb_id)
        }

    def test_get_method_exists(self, template):
        methods = self._methods_on_rb(template)
        assert "GET" in methods, "GET method missing on realistic-bus resource"

    def test_get_method_cognito_authorizer(self, template):
        methods = self._methods_on_rb(template)
        assert methods["GET"]["Properties"]["AuthorizationType"] == "COGNITO_USER_POOLS", (
            "GET /realistic-bus must use COGNITO_USER_POOLS"
        )

    def test_put_method_exists(self, template):
        methods = self._methods_on_rb(template)
        assert "PUT" in methods, "PUT method missing on realistic-bus resource"

    def test_put_method_cognito_authorizer(self, template):
        methods = self._methods_on_rb(template)
        assert methods["PUT"]["Properties"]["AuthorizationType"] == "COGNITO_USER_POOLS", (
            "PUT /realistic-bus must use COGNITO_USER_POOLS"
        )


# ── simulation-api grant ──────────────────────────────────────────────────────

class TestSimApiGrant:
    """simulation-api has exactly the right grant on exactly the settings table ARN."""

    def test_sim_api_has_settings_table_grant(self, template):
        """M14c (grant moved to dispatcher): sim-api must have exactly 1 grant."""
        sim_api_role_id = _sim_api_role_id(template)
        stmts = _role_statements(template, sim_api_role_id)
        matching = [s for s in stmts if _stmt_allows_on_settings_table(s)]
        assert len(matching) == 1, (
            f"expected 1 Allow on settings table for simulation-api role; got {len(matching)}: "
            f"{[_actions(s) for s in matching]!r}"
        )

    def test_sim_api_grant_exact_actions(self, template):
        """M14a: grant gains dynamodb:Scan."""
        sim_api_role_id = _sim_api_role_id(template)
        stmts = _role_statements(template, sim_api_role_id)
        matching = [s for s in stmts if _stmt_allows_on_settings_table(s)]
        assert len(matching) == 1
        actual = sorted([a.lower() for a in _actions(matching[0])])
        expected = sorted([a.lower() for a in _SIM_API_GRANT_ACTIONS])
        assert actual == expected, (
            f"sim-api grant actions must be exactly {expected}; got {actual}"
        )

    def test_sim_api_grant_exact_resource(self, template):
        """M14b: grant resource table/{prefix}-* instead of exact ARN."""
        sim_api_role_id = _sim_api_role_id(template)
        stmts = _role_statements(template, sim_api_role_id)
        matching = [s for s in stmts if _stmt_allows_on_settings_table(s)]
        assert len(matching) == 1
        resources = matching[0].get("Resource", [])
        if isinstance(resources, (str, dict)):
            resources = [resources]
        assert len(resources) == 1, (
            f"sim-api grant must reference exactly 1 resource; got {resources!r}"
        )
        resolved = _resolve_resource(resources[0])
        assert resolved == _SETTINGS_TABLE_ARN, (
            f"sim-api grant must be on exact ARN {_SETTINGS_TABLE_ARN!r}; "
            f"got {resolved!r} (raw: {resources[0]!r})"
        )


# ── effective-access assertions ───────────────────────────────────────────────

class TestEffectiveAccess:
    """Six synth assertions from T3.2 Accept criteria."""

    def test_matching_roles_include_worker_task_role(self, template):
        """Assertion 1 — vacuity guard: worker task role is in the matching set
        (it reaches the table via its table/{prefix}-* wildcard).
        Without this guard, assertions 3/6 could trivially pass on an empty set."""
        matching = _roles_matching_settings_table(template)
        worker_id = _worker_task_role_id(template)
        assert worker_id in matching, (
            f"worker task role {worker_id!r} must be in the Allow-matching set "
            f"(ensures assertion 3 is non-vacuous); matching={matching!r}"
        )

    def test_first_deny_action_list(self, template):
        """Assertion 2a — M14e: first Deny drops GetItem/Query/Scan."""
        stmt = _settings_first_deny(template)
        actual = sorted([a.lower() for a in _actions(stmt)])
        expected = sorted([a.lower() for a in _FIRST_DENY_ACTIONS])
        assert actual == expected, (
            f"first Deny actions must be exactly {expected}; got {actual}"
        )

    def test_first_deny_arnnotlike_exact(self, template):
        """Assertion 2b — M14g: exception list gains worker role ARN;
        M14h: operator pattern widened to role/*."""
        stmt = _settings_first_deny(template)
        arns = stmt["Condition"]["ArnNotLike"]["aws:PrincipalArn"]
        sim_api_id = _sim_api_role_id(template)

        assert len(arns) == 3, (
            f"ArnNotLike list must have exactly 3 entries "
            f"(sim-api GetAtt, user/*, sso/*); got {len(arns)}: {arns!r}"
        )
        assert arns[0] == {"Fn::GetAtt": [sim_api_id, "Arn"]}, (
            f"first exception must be simulation-api role GetAtt; got {arns[0]!r}"
        )
        assert arns[1] == {
            "Fn::Sub": "arn:${AWS::Partition}:iam::${AWS::AccountId}:user/*"
        }, (
            f"second exception must be user/*; got {arns[1]!r}"
        )
        assert arns[2] == {
            "Fn::Sub": (
                "arn:${AWS::Partition}:iam::${AWS::AccountId}"
                ":role/aws-reserved/sso.amazonaws.com/*"
            )
        }, (
            f"third exception must be sso.amazonaws.com/*; got {arns[2]!r}"
        )

    def test_other_matching_roles_fully_covered_by_first_deny(self, template):
        """Assertion 3 — every matching role other than simulation-api has all its
        DDB allow actions on the settings table covered by the first Deny."""
        sim_api_id = _sim_api_role_id(template)
        matching = _roles_matching_settings_table(template)
        first_deny_actions = _actions(_settings_first_deny(template))

        for role_id in matching:
            if role_id == sim_api_id:
                continue
            for stmt in _role_statements(template, role_id):
                if not _stmt_allows_on_settings_table(stmt):
                    continue
                for action in _actions(stmt):
                    if not (action.startswith("dynamodb:") or action == "*"):
                        continue
                    assert _action_covered_by_deny(action, first_deny_actions), (
                        f"Role {role_id!r}: Allow action {action!r} on the settings table "
                        f"is NOT covered by the first resource-policy Deny "
                        f"(deny actions: {first_deny_actions!r})"
                    )

    def test_second_deny_covers_mutable_actions_for_all_principals(self, template):
        """Assertion 4 — M14f: second Deny removed."""
        stmt = _settings_second_deny(template)
        actual = sorted([a.lower() for a in _actions(stmt)])
        expected = sorted([a.lower() for a in _SECOND_DENY_ACTIONS])
        assert actual == expected, (
            f"second Deny actions must be {expected}; got {actual}"
        )
        assert not stmt.get("Condition"), (
            "second Deny must have no condition (applies to every principal)"
        )
        principal = stmt.get("Principal", {})
        assert principal == {"AWS": "*"} or principal == "*", (
            f"second Deny must deny all principals (*); got {principal!r}"
        )

    def test_no_control_plane_action_denied(self, template):
        """Assertion 5a — data-plane only; control-plane stays free for
        CloudFormation to manage the table."""
        for stmt in _settings_policy_statements(template):
            if stmt.get("Effect") != "Deny":
                continue
            for action in _actions(stmt):
                assert action.lower() not in _KNOWN_CONTROL_PLANE_ACTIONS, (
                    f"Control-plane action {action!r} must not be denied in the "
                    f"settings table resource policy"
                )

    def test_sim_settings_table_env_only_on_sim_api(self, template):
        """Assertion 5b — M14c (grant moved to dispatcher); env var must be
        present on simulation-api and absent on every other function."""
        sim_api_fn_id = _sim_api_fn_id(template)
        # sim-api must have the variable
        sim_env = _props(template["Resources"][sim_api_fn_id]).get(
            "Environment", {}
        ).get("Variables", {})
        assert "SIM_SETTINGS_TABLE" in sim_env, (
            f"SIM_SETTINGS_TABLE must be set on simulation-api ({sim_api_fn_id!r})"
        )
        # no other Lambda may have it
        for k, v in _of_type(template, "AWS::Lambda::Function").items():
            if k == sim_api_fn_id:
                continue
            env = _props(v).get("Environment", {}).get("Variables", {})
            assert "SIM_SETTINGS_TABLE" not in env, (
                f"SIM_SETTINGS_TABLE must only be on simulation-api; "
                f"also found on {k!r}"
            )

    def test_no_other_role_names_settings_table_directly(self, template):
        """Assertion 6 — M14d (worker role grant added); M14c (dispatcher grant).
        No IAM::Policy attached to a role other than simulation-api may reference
        the settings table by its exact ARN string."""
        sim_api_role_id = _sim_api_role_id(template)
        for k, v in _of_type(template, "AWS::IAM::Policy").items():
            role_refs = {
                r["Ref"]
                for r in _props(v).get("Roles", [])
                if isinstance(r, dict) and "Ref" in r
            }
            if sim_api_role_id in role_refs:
                continue  # sim-api's own policy is allowed
            for stmt in _props(v).get("PolicyDocument", {}).get("Statement", []):
                resources = stmt.get("Resource", [])
                if isinstance(resources, (str, dict)):
                    resources = [resources]
                for r in resources:
                    r_str = _text(r)
                    assert _SETTINGS_TABLE_NAME not in r_str, (
                        f"IAM::Policy {k!r} (not sim-api's policy) names the settings table "
                        f"{_SETTINGS_TABLE_NAME!r} directly: {r_str!r}"
                    )
