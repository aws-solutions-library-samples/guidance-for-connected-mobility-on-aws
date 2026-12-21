# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth-and-bundle guards for the live-tier Lambda additions to SimulationStack.

Spec: .kiro/specs/2026-10-04-cms-adp-convergence-stage2/ (live-tier planner and
dispatcher steps).

Run (from deployment/):
    mkdir -p ../modules/cms_ui/source/frontend/build && \\
    touch ../modules/cms_ui/source/frontend/build/index.html
    env -u AWS_PROFILE ../.venv/bin/python -m pytest \\
        stacks/tests/test_simulation_stack_live_tier.py \\
        stacks/tests/test_simulation_stack_cert_delivery.py \\
        stacks/tests/test_simulation_stack_agent_counter_iam.py \\
        -q -p no:cacheprovider
"""
from __future__ import annotations

import hashlib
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

# ── fixtures ───────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def asset_path() -> str:
    """Return the staged Lambda asset path (calls _bundle_sim_lambda)."""
    from stacks.simulation_stack import _bundle_sim_lambda  # noqa: PLC0415
    return _bundle_sim_lambda()


@pytest.fixture(scope="module")
def template(tmp_path_factory) -> dict:
    """The stack with no context flag and no stored schedule state.

    The committed staging config stores LIVE_TIER_SCHEDULES_ENABLED (task 6.6),
    so this fixture points the stage-config reader at an empty directory to keep
    the "nothing stored, nothing passed" default under test. The stored-value path
    is tested in test_simulation_stack_live_tier_schedule_state.py.
    """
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
    stage_config.CONFIG_DIR = tmp_path_factory.mktemp("no-stage-config")
    try:
        app = App()
        SimulationStack(app, f"cms-{_STAGE}-simulation",
                        env=Environment(account=_ACCOUNT, region=_REGION))
        return json.loads(json.dumps(
            app.synth().get_stack_by_name(f"cms-{_STAGE}-simulation").template
        ))
    finally:
        stage_config.CONFIG_DIR = saved_dir


# ── helpers ────────────────────────────────────────────────────────────────────

def _of_type(t: dict, typ: str) -> dict:
    return {k: v for k, v in t["Resources"].items() if v["Type"] == typ}


def _props(resource: dict) -> dict:
    return resource.get("Properties") or {}


def _text(obj) -> str:
    return json.dumps(obj)


def _lambda_by_name(t: dict, name_fragment: str) -> tuple[str, dict] | tuple[None, None]:
    for k, v in _of_type(t, "AWS::Lambda::Function").items():
        fn_name = _text(_props(v).get("FunctionName", ""))
        if name_fragment in fn_name:
            return k, v
    return None, None


def _role_statements(t: dict, role_logical_id: str) -> list[dict]:
    out: list[dict] = []
    for v in t["Resources"].values():
        if v["Type"] not in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
            continue
        if role_logical_id in _text(_props(v).get("Roles", [])):
            out += _props(v)["PolicyDocument"]["Statement"]
    role = t["Resources"].get(role_logical_id, {})
    for p in _props(role).get("Policies", []) or []:
        out += p["PolicyDocument"]["Statement"]
    return out


def _actions(stmt: dict) -> list[str]:
    a = stmt.get("Action", [])
    return [a] if isinstance(a, str) else list(a)


def _all_actions(stmts: list[dict]) -> list[str]:
    out: list[str] = []
    for s in stmts:
        out.extend(_actions(s))
    return out


def _normalize_actions(stmt: dict) -> list[str]:
    """Return the actions list for a single statement."""
    return _actions(stmt)


def _normalize_resources(stmt: dict) -> list[str]:
    """Return the resources list for a single statement."""
    r = stmt.get("Resource", [])
    if isinstance(r, str):
        return [r]
    if isinstance(r, list):
        return [json.dumps(x) if not isinstance(x, str) else x for x in r]
    return [json.dumps(r)]


# ── Step 1: bundle tests ───────────────────────────────────────────────────────

class TestBundledLiveTier:
    def test_live_tier_planner_py_present(self, asset_path):
        assert os.path.isfile(os.path.join(asset_path, "live_tier", "planner.py")), \
            "live_tier/planner.py missing from staged Lambda asset"

    def test_live_tier_duty_cycle_yaml_present(self, asset_path):
        assert os.path.isfile(os.path.join(asset_path, "live_tier", "duty_cycle.yaml")), \
            "live_tier/duty_cycle.yaml missing from staged Lambda asset"

    def test_live_tier_duty_cycle_yaml_sha256_matches_config(self, asset_path):
        staged = os.path.join(asset_path, "live_tier", "duty_cycle.yaml")
        from stacks.simulation_stack import _DUTY_CYCLE_SRC  # noqa: PLC0415
        def _sha(p):
            with open(p, "rb") as f:
                return hashlib.sha256(f.read()).hexdigest()
        assert _sha(staged) == _sha(_DUTY_CYCLE_SRC), \
            "staged duty_cycle.yaml differs from deployment/config/duty_cycle.yaml"

    def test_live_tier_tests_not_bundled(self, asset_path):
        assert not os.path.isdir(os.path.join(asset_path, "live_tier", "tests")), \
            "live_tier/tests/ must not be included in the Lambda asset"

    # ── B-C4: duty_cycle.json ────────────────────────────────────────────────

    def test_live_tier_duty_cycle_json_present(self, asset_path):
        """B-C4: duty_cycle.json must be present so the Lambda asset can load
        the table without requiring PyYAML."""
        assert os.path.isfile(os.path.join(asset_path, "live_tier", "duty_cycle.json")), \
            "live_tier/duty_cycle.json missing from staged Lambda asset"

    def test_live_tier_duty_cycle_json_table_matches_yaml(self, asset_path):
        """B-C4: JSON table must equal yaml.safe_load of the source YAML."""
        import yaml  # noqa: PLC0415 — test-time only
        from stacks.simulation_stack import _DUTY_CYCLE_SRC  # noqa: PLC0415
        with open(_DUTY_CYCLE_SRC, "rb") as f:
            yaml_table = yaml.safe_load(f.read())
        json_path = os.path.join(asset_path, "live_tier", "duty_cycle.json")
        with open(json_path) as f:
            jdata = json.load(f)
        assert jdata["table"] == yaml_table, (
            "duty_cycle.json['table'] does not match yaml.safe_load(duty_cycle.yaml)"
        )

    def test_live_tier_duty_cycle_json_sha256_matches_yaml(self, asset_path):
        """B-C4: JSON _source_sha256 must equal sha256 of the YAML bytes."""
        from stacks.simulation_stack import _DUTY_CYCLE_SRC  # noqa: PLC0415
        with open(_DUTY_CYCLE_SRC, "rb") as f:
            expected_sha = hashlib.sha256(f.read()).hexdigest()
        json_path = os.path.join(asset_path, "live_tier", "duty_cycle.json")
        with open(json_path) as f:
            jdata = json.load(f)
        assert jdata.get("_source_sha256") == expected_sha, (
            "duty_cycle.json _source_sha256 does not match sha256(duty_cycle.yaml)"
        )

    def test_load_duty_cycle_from_asset_without_yaml(self, asset_path, tmp_path):
        """B-C4: planner.load_duty_cycle() must load via duty_cycle.json when
        yaml is made unimportable — subprocess isolates sys.modules."""
        import subprocess
        import textwrap
        script = textwrap.dedent(f"""
            import sys, os
            sys.modules['yaml'] = None  # block yaml before any import
            sys.path.insert(0, {json.dumps(os.path.join(asset_path, "live_tier"))})
            sys.path.insert(0, {json.dumps(asset_path)})
            # point load_duty_cycle at the staged directory
            import planner
            planner._HERE = {json.dumps(os.path.join(asset_path, "live_tier"))}
            table = planner.load_duty_cycle()
            assert isinstance(table, dict) and table, f"empty or non-dict table: {{table!r}}"
            print("OK")
        """)
        result = subprocess.run(
            [sys.executable, "-c", script],
            capture_output=True, text=True, timeout=30,
        )
        assert result.returncode == 0, (
            f"load_duty_cycle failed without yaml:\n"
            f"stdout: {result.stdout}\nstderr: {result.stderr}"
        )


# ── Step 2: sim API policy unchanged after start-path refactor ────────────────

_FIXTURE_DIR = _HERE / "fixtures"
_SIM_API_POLICY_FIXTURE = _FIXTURE_DIR / "sim_api_policy_before.json"


def _sim_api_role_id(t: dict) -> str | None:
    for v in _of_type(t, "AWS::Lambda::Function").values():
        fn_name = _text(_props(v).get("FunctionName", ""))
        if "simulation-api" in fn_name and "live-tier" not in fn_name and "fwe" not in fn_name:
            role_arn = _props(v).get("Role", {})
            if isinstance(role_arn, dict) and "Fn::GetAtt" in role_arn:
                return role_arn["Fn::GetAtt"][0]
    return None


def _sim_api_policy_doc(t: dict) -> dict:
    role_id = _sim_api_role_id(t)
    assert role_id, "sim API Lambda role not found in template"
    for v in _of_type(t, "AWS::IAM::Policy").values():
        roles = _props(v).get("Roles", [])
        for r in roles:
            if isinstance(r, dict) and r.get("Ref") == role_id:
                return _props(v)["PolicyDocument"]
    pytest.fail(f"no IAM::Policy attached to {role_id}")


class TestSimApiPolicyUnchanged:
    """Verify the sim API's policy is byte-identical to the saved fixture.

    The fixture was captured at HEAD before the start-path refactor (Step 2).
    Any change to the sim API policy will fail this test intentionally.
    """

    def test_fixture_file_exists(self):
        assert _SIM_API_POLICY_FIXTURE.is_file(), (
            f"fixture file missing: {_SIM_API_POLICY_FIXTURE}. "
            "Generate it by running the step-2 fixture script."
        )

    def test_policy_unchanged(self, template):
        with open(_SIM_API_POLICY_FIXTURE) as f:
            fixture = json.load(f)
        actual = _sim_api_policy_doc(template)
        fixture_norm = json.dumps(fixture, sort_keys=True)
        actual_norm = json.dumps(actual, sort_keys=True)
        assert actual_norm == fixture_norm, (
            "sim API policy changed after start-path refactor — "
            "update the fixture if the change is intentional"
        )



# ── Step 3: LiveTierPlanner and LiveTierDispatcher ────────────────────────────

_PLANNER_NAME_FRAGMENT   = "live-tier-planner"
_DISPATCHER_NAME_FRAGMENT = "live-tier-dispatcher"


def _fn_logical_id(t: dict, name_fragment: str) -> str:
    for k, v in _of_type(t, "AWS::Lambda::Function").items():
        if name_fragment in _text(_props(v).get("FunctionName", "")):
            return k
    pytest.fail(f"Lambda with name fragment {name_fragment!r} not found")


def _fn_role_id(t: dict, fn_logical_id: str) -> str:
    role_arn = _props(t["Resources"][fn_logical_id]).get("Role", {})
    if isinstance(role_arn, dict) and "Fn::GetAtt" in role_arn:
        return role_arn["Fn::GetAtt"][0]
    pytest.fail(f"Cannot resolve role for {fn_logical_id}")


def _fn_statements(t: dict, name_fragment: str) -> list[dict]:
    fn_id = _fn_logical_id(t, name_fragment)
    role_id = _fn_role_id(t, fn_id)
    return _role_statements(t, role_id)


class TestLiveTierFunctions:
    """Both live-tier functions exist with correct handlers, timeouts, concurrency."""

    def test_planner_exists(self, template):
        _, fn = _lambda_by_name(template, _PLANNER_NAME_FRAGMENT)
        assert fn is not None, f"Lambda {_PLANNER_NAME_FRAGMENT!r} not found in template"

    def test_planner_handler(self, template):
        _, fn = _lambda_by_name(template, _PLANNER_NAME_FRAGMENT)
        assert _props(fn)["Handler"] == "live_tier_handlers.planner_handler"

    def test_planner_runtime_py313(self, template):
        _, fn = _lambda_by_name(template, _PLANNER_NAME_FRAGMENT)
        assert "python3.13" in _text(_props(fn)["Runtime"])

    def test_planner_timeout_300(self, template):
        _, fn = _lambda_by_name(template, _PLANNER_NAME_FRAGMENT)
        assert _props(fn)["Timeout"] == 300

    def test_planner_reserved_concurrency_1(self, template):
        _, fn = _lambda_by_name(template, _PLANNER_NAME_FRAGMENT)
        assert _props(fn).get("ReservedConcurrentExecutions") == 1

    def test_dispatcher_exists(self, template):
        _, fn = _lambda_by_name(template, _DISPATCHER_NAME_FRAGMENT)
        assert fn is not None, f"Lambda {_DISPATCHER_NAME_FRAGMENT!r} not found in template"

    def test_dispatcher_handler(self, template):
        _, fn = _lambda_by_name(template, _DISPATCHER_NAME_FRAGMENT)
        assert _props(fn)["Handler"] == "live_tier_handlers.dispatcher_handler"

    def test_dispatcher_runtime_py313(self, template):
        _, fn = _lambda_by_name(template, _DISPATCHER_NAME_FRAGMENT)
        assert "python3.13" in _text(_props(fn)["Runtime"])

    def test_dispatcher_timeout_180(self, template):
        _, fn = _lambda_by_name(template, _DISPATCHER_NAME_FRAGMENT)
        assert _props(fn)["Timeout"] == 180

    def test_dispatcher_reserved_concurrency_1(self, template):
        _, fn = _lambda_by_name(template, _DISPATCHER_NAME_FRAGMENT)
        assert _props(fn).get("ReservedConcurrentExecutions") == 1


class TestPlannerIam:
    """Planner policy: no destructive ECS actions; read-only ECS for counting."""

    def test_no_ecs_runtask_or_stoptask(self, template):
        """Planner must never have ecs:RunTask or ecs:StopTask — only the dispatcher
        may start or stop simulation tasks."""
        stmts = _fn_statements(template, _PLANNER_NAME_FRAGMENT)
        forbidden = {"ecs:RunTask", "ecs:StopTask", "ecs:TagResource"}
        found = [a for a in _all_actions(stmts) if a in forbidden]
        assert not found, (
            f"Planner policy must not have {forbidden}; found: {found}. "
            "Mutation M_widened: if 'ecs:RunTask' is added to LTPlannerEcsCount → fails."
        )

    def test_ecs_count_scoped_to_cluster(self, template):
        """Task 5.3: planner has ecs:ListTasks + ecs:DescribeTasks on resource '*' with an
        ArnEquals condition on ecs:cluster (the only resource-level scoping ECS supports
        for ListTasks/DescribeTasks), not a StringLike wildcard.

        Mutant R2-x8 changes conditions={"ArnEquals": {"ecs:cluster": cluster.cluster_arn}}
        to conditions={"StringLike": {"ecs:cluster": "*"}} — the condition key changes from
        "ArnEquals" to "StringLike", which this test catches.
        """
        stmts = _fn_statements(template, _PLANNER_NAME_FRAGMENT)
        ecs_actions = {a for a in _all_actions(stmts) if a.startswith("ecs:")}
        assert "ecs:ListTasks" in ecs_actions, (
            "Planner must have ecs:ListTasks (LTPlannerEcsCount) for n_non_live_tier count. "
            "M_noEcsCount: removing the grant → AccessDenied at plan time → test fails."
        )
        assert "ecs:DescribeTasks" in ecs_actions, (
            "Planner must have ecs:DescribeTasks (LTPlannerEcsCount)."
        )
        # Find the LTPlannerEcsCount statement
        ecs_stmts = [
            s for s in stmts
            if any(
                a in {"ecs:ListTasks", "ecs:DescribeTasks"}
                for a in _normalize_actions(s)
            )
        ]
        assert ecs_stmts, "LTPlannerEcsCount statement not found"
        lt_stmt = next(
            (s for s in ecs_stmts if s.get("Sid") == "LTPlannerEcsCount"),
            ecs_stmts[0],
        )
        # Assert exact actions (no extra ecs: actions in this statement)
        stmt_actions = set(_normalize_actions(lt_stmt))
        assert stmt_actions == {"ecs:ListTasks", "ecs:DescribeTasks"}, (
            f"LTPlannerEcsCount must have exactly ecs:ListTasks and ecs:DescribeTasks, "
            f"got {stmt_actions}."
        )
        # Assert resource is exactly ["*"] (ECS ListTasks/DescribeTasks don't support
        # resource-level restrictions; the cluster condition scopes the grant instead)
        assert _normalize_resources(lt_stmt) == ["*"], (
            f"LTPlannerEcsCount resource must be ['*'], "
            f"got {_normalize_resources(lt_stmt)}."
        )
        # Assert the condition operator is ArnEquals (not StringLike or absent)
        cond = lt_stmt.get("Condition", {})
        cond_keys = list(cond.keys())
        assert cond_keys == ["ArnEquals"], (
            f"LTPlannerEcsCount condition operator must be 'ArnEquals', got {cond_keys}. "
            "Mutant R2-x8 changes this to 'StringLike' with ecs:cluster='*'."
        )
        # Assert the condition key is ecs:cluster
        arn_equals = cond["ArnEquals"]
        assert list(arn_equals.keys()) == ["ecs:cluster"], (
            f"LTPlannerEcsCount ArnEquals key must be 'ecs:cluster', "
            f"got {list(arn_equals.keys())}."
        )
        # Assert the condition value is the cluster ARN (not the literal string "*")
        cluster_val = arn_equals["ecs:cluster"]
        assert cluster_val != "*", (
            "LTPlannerEcsCount ArnEquals ecs:cluster value must be the cluster ARN, not '*'. "
            "Mutant R2-x8 widens the scope to all ECS clusters."
        )

    def test_planner_snapshot_getitem(self, template):
        """Task 5.3: planner must have dynamodb:GetItem on the vehicle-snapshot table
        (LTPlannerSnapshotRead) so _make_snapshot_fn can read start values.  The resource
        list must contain only that table's ARN — no wildcard ('*') beside it.

        Mutant R2-x9 adds '*' alongside the snapshot ARN:
        resources=[_ddb_arn('vehicle-snapshot'), '*'].  The len==1 and no-'*' assertions
        below catch that widening.
        """
        stmts = _fn_statements(template, _PLANNER_NAME_FRAGMENT)
        ddb_actions = [a for a in _all_actions(stmts) if a.startswith("dynamodb:")]
        assert "dynamodb:GetItem" in ddb_actions, (
            "Planner must have dynamodb:GetItem (LTPlannerSnapshotRead). "
            "M_noSnapshot: removing the grant → AccessDenied when reading snapshot table."
        )
        # Resource must reference the snapshot table specifically, not a wildcard
        snap_stmts = [
            s for s in stmts
            if "dynamodb:GetItem" in _normalize_actions(s)
            and any("vehicle-snapshot" in str(r) for r in _normalize_resources(s))
        ]
        assert snap_stmts, (
            "LTPlannerSnapshotRead must target the vehicle-snapshot table. "
            "M_widened: changing resource to 'storage-*' (all tables) → this assertion fails."
        )
        snap_resources = _normalize_resources(snap_stmts[0])
        assert "*" not in snap_resources, (
            "LTPlannerSnapshotRead resource must not include '*'. "
            "Mutant R2-x9 adds '*' alongside the snapshot table ARN — only the snapshot "
            "table ARN is allowed."
        )
        assert len(snap_resources) == 1, (
            f"LTPlannerSnapshotRead must target exactly 1 resource (the snapshot table ARN), "
            f"got {len(snap_resources)}: {snap_resources}. "
            "Mutant R2-x9 adds '*' as a second resource."
        )


class TestDispatcherIam:
    """Dispatcher policy: no athena actions; ecs:StopTask scoped to the cluster."""

    def test_no_athena_action(self, template):
        stmts = _fn_statements(template, _DISPATCHER_NAME_FRAGMENT)
        athena_actions = [a for a in _all_actions(stmts) if a.startswith("athena:")]
        assert not athena_actions, (
            f"Dispatcher policy must not have any athena: actions; found: {athena_actions}"
        )

    def test_stop_task_present(self, template):
        """Task 5.3: dispatcher must have ecs:StopTask for the stop path.

        The dispatcher's stop pass calls stop_agent() which calls sim._agent_stop()
        which calls ecs.stop_task(cluster=..., task=task_arn). Without this grant
        the live-tier stop pass fails AccessDenied.

        Mutation M_noStopTask: removing ecs:StopTask → stop_agent raises AccessDenied
        every tick for every past-window agent → agents run indefinitely past their window.
        """
        stmts = _fn_statements(template, _DISPATCHER_NAME_FRAGMENT)
        ecs_actions = {a for a in _all_actions(stmts) if a.startswith("ecs:")}
        assert "ecs:StopTask" in ecs_actions, (
            "Dispatcher must have ecs:StopTask (stop path). "
            "M_noStopTask: without it, stop_agent raises AccessDenied and agents run forever."
        )

    def test_stop_task_scoped_to_cluster_not_wildcard(self, template):
        """ecs:StopTask must be scoped to the simulation cluster, not *.

        The resource must include a task ARN pattern in the simulation cluster
        (arn:aws:ecs:...:task/{prefix}-simulation/*), not * (all clusters).
        Mutation M_widened: resource changed to * → stops any ECS task in the account.
        """
        stmts = _fn_statements(template, _DISPATCHER_NAME_FRAGMENT)
        stop_stmts = [
            s for s in stmts
            if "ecs:StopTask" in _normalize_actions(s)
        ]
        assert stop_stmts, "No IAM statement containing ecs:StopTask found for dispatcher"

        for stmt in stop_stmts:
            resources = _normalize_resources(stmt)
            # At least one resource must be a task ARN (not just a task-definition ARN or *)
            has_task_scope = any(
                ":task/" in r and r != "*"
                for r in resources
            )
            assert has_task_scope, (
                f"ecs:StopTask must be scoped to the ECS cluster via a task ARN "
                f"(arn:aws:ecs:...:task/{{cluster-name}}/*), not granted on *. "
                f"Mutation M_widened: resource=* allows stopping any task in the account. "
                f"Got resources: {resources}"
            )
            # Must NOT have a bare wildcard on its own (it's acceptable alongside
            # other resources, but should not be the ONLY resource)
            if resources == ["*"]:
                raise AssertionError(
                    "ecs:StopTask resource is bare '*' — grants stop on any task in the account. "
                    "Mutation M_widened: widen the task ARN to '*' → this assertion fails."
                )

    def test_planner_has_describe_tasks_for_count(self, template):
        """Planner must have ecs:DescribeTasks for plan-time FWE slot counting.

        make_count_fwe_tasks() calls list_tasks → describe_tasks on the live ECS cluster
        to determine n_non_live_tier (non-live-tier running FWE agents) so the stagger
        cap is accurate.

        This test cross-verifies with the comprehensive test in TestPlannerIam.
        Mutation M_noDescribeTasks: removing the grant → plan-time count fails AccessDenied
        → stagger uses wrong cap → drives may start more agents than the cluster supports.
        """
        stmts = _fn_statements(template, _PLANNER_NAME_FRAGMENT)
        ecs_actions = {a for a in _all_actions(stmts) if a.startswith("ecs:")}
        assert "ecs:DescribeTasks" in ecs_actions, (
            "Planner must have ecs:DescribeTasks (LTPlannerEcsCount). "
            "M_noDescribeTasks: without it, plan-time FWE count fails → wrong stagger cap."
        )


class TestNoApiGatewayPermission:
    """Neither live-tier function gets an API Gateway invoke permission."""

    def _permission_fn_names(self, template: dict) -> list[str]:
        out: list[str] = []
        for v in _of_type(template, "AWS::Lambda::Permission").values():
            fn_ref = _text(_props(v).get("FunctionName", ""))
            out.append(fn_ref)
        return out

    def test_planner_has_no_lambda_permission(self, template):
        fn_id, _ = _lambda_by_name(template, _PLANNER_NAME_FRAGMENT)
        for v in _of_type(template, "AWS::Lambda::Permission").values():
            fn_ref = _text(_props(v).get("FunctionName", ""))
            assert fn_id not in fn_ref, (
                f"AWS::Lambda::Permission references planner ({fn_id}); "
                "planner must not be wired to API Gateway"
            )

    def test_dispatcher_has_no_lambda_permission(self, template):
        fn_id, _ = _lambda_by_name(template, _DISPATCHER_NAME_FRAGMENT)
        for v in _of_type(template, "AWS::Lambda::Permission").values():
            fn_ref = _text(_props(v).get("FunctionName", ""))
            assert fn_id not in fn_ref, (
                f"AWS::Lambda::Permission references dispatcher ({fn_id}); "
                "dispatcher must not be wired to API Gateway"
            )



# ── architect addition (2026-10-10): the dispatcher reaches every table the start
# paths name. Its first version had only the plan and coverage tables, so every
# planned start would have failed AccessDenied while every stubbed test passed. ──

def _resource_strings(stmt: dict) -> list[str]:
    res = stmt.get("Resource", [])
    res = res if isinstance(res, list) else [res]
    out = []
    for r in res:
        if isinstance(r, str):
            out.append(r)
        elif isinstance(r, dict) and "Fn::Join" in r:
            out.append("".join(p if isinstance(p, str) else "*" for p in r["Fn::Join"][1]))
        else:
            out.append(json.dumps(r))
    return out


def test_dispatcher_role_covers_every_table_the_start_paths_name(template):
    import fnmatch
    import re as _re
    src = (Path(__file__).resolve().parents[3] / "services" / "simulation" / "lambda"
           / "simulation_lambda.py").read_text()
    names = sorted(set(_re.findall(r'ddb\.Table\(f"cms-\{STAGE\}-([a-z0-9-]+)"\)', src)))
    assert len(names) >= 6, f"table-name scan found too few names: {names}"
    stmts = [s for s in _fn_statements(template, "live-tier-dispatcher")
             if any(a.startswith("dynamodb:") for a in _actions(s))]
    tails = [p.split(":table/", 1)[1] for s in stmts for p in _resource_strings(s) if ":table/" in p]
    prefixes = {t.split("-storage-")[0] for t in tails if "-storage-" in t}
    assert len(prefixes) == 1, f"expected one stage prefix in the dispatcher's tables, got {prefixes}"
    prefix = prefixes.pop()
    missing = [n for n in names if not any(fnmatch.fnmatch(f"{prefix}-{n}", t) for t in tails)]
    assert not missing, f"dispatcher role cannot reach tables the start paths use: {missing}"



def test_dispatcher_dynamodb_grants_name_their_tables(template):
    """Security review c1 W1: the dispatcher reaches DynamoDB through named tables, not
    the sim API's {prefix}-storage-* wildcard. Storage tables: reads (GetItem, Query,
    Scan) only on the ones simulation_lambda.py names, plus the live-tier tables; writes
    only UpdateItem on vehicles and the live-plan grant."""
    import re as _re
    stmts = [s for s in _fn_statements(template, "live-tier-dispatcher")
             if any(a.startswith("dynamodb:") for a in _actions(s))]
    assert stmts, "no DynamoDB statements on the dispatcher role"
    table = _re.compile(r":table/(?P<name>[^/]+)(?P<idx>/index/[^/]+)?$")
    reads = {"dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan", "dynamodb:BatchGetItem",
             "dynamodb:ConditionCheckItem", "dynamodb:DescribeTable"}
    allowed_storage_reads = {f"{_PREFIX}-storage-{t}" for t in (
        "vehicles", "drivers", "vehicle-certificates", "trips", "fleet-enrollment",
        "live-plan", "record-coverage", "charging-sessions", "vehicle-groundings",
        "fleet-locations")}
    allowed_storage_writes = {f"{_PREFIX}-storage-vehicles": {"dynamodb:UpdateItem"},
                              f"{_PREFIX}-storage-live-plan": {"dynamodb:UpdateItem", "dynamodb:PutItem"},
                              f"{_PREFIX}-storage-charging-sessions": {"dynamodb:PutItem"}}
    seen = set()
    for st in stmts:
        acts = {a for a in _actions(st) if a.startswith("dynamodb:")}
        for r in _resource_strings(st):
            if ":table/" not in r:
                continue
            m = table.search(r)
            assert m, f"unexpected DynamoDB resource shape: {r}"
            name = m.group("name")
            assert "*" not in name, f"wildcard table name on the dispatcher role: {r}"
            if "-storage-" not in name:
                continue
            seen.add(name)
            assert name in allowed_storage_reads, f"dispatcher can reach {name}"
            writes = acts - reads
            assert writes <= allowed_storage_writes.get(name, set()), (name, sorted(writes))
    assert {f"{_PREFIX}-storage-vehicles", f"{_PREFIX}-storage-drivers",
            f"{_PREFIX}-storage-live-plan"} <= seen, seen



def _dispatcher_grants(template) -> dict:
    """{table-or-index resource: set(actions)} on the dispatcher role."""
    out: dict = {}
    for st in _fn_statements(template, "live-tier-dispatcher"):
        acts = {a for a in _actions(st) if a.startswith("dynamodb:")}
        for r in _resource_strings(st):
            if acts and ":table/" in r:
                out.setdefault(r.split(":table/", 1)[1], set()).update(acts)
    return out


def test_dispatcher_reads_fleet_locations_by_key_only(template):
    """_agent_start reads one location row by key when a plan item has no coordinates
    (issues/2026-11-04-hand-started-agent-idles-in-new-york/): GetItem, nothing else."""
    grants = _dispatcher_grants(template)
    assert grants.get(f"{_PREFIX}-storage-fleet-locations") == {"dynamodb:GetItem"}, grants
    assert not any(k.startswith(f"{_PREFIX}-storage-fleet-locations/") for k in grants), grants


def test_dispatcher_role_reaches_every_table_in_its_own_environment(template):
    """Security review c2 W1-REG: the wildcard's removal dropped charging-sessions, which
    the dispatcher writes through write_depot_session. The source scan of
    simulation_lambda.py could not see it (the table comes from the dispatcher's env).
    Every literal *_TABLE / *_TABLE_NAME the function is given must be granted."""
    fn = next(v for v in _of_type(template, "AWS::Lambda::Function").values()
              if "live-tier-dispatcher" in _text(_props(v).get("FunctionName", "")))
    env = _props(fn)["Environment"]["Variables"]
    tables = {k: v for k, v in env.items()
              if (k.endswith("_TABLE") or k.endswith("_TABLE_NAME")) and isinstance(v, str)}
    assert {"LIVE_PLAN_TABLE", "RECORD_COVERAGE_TABLE", "CHARGING_SESSIONS_TABLE"} <= set(tables), tables
    grants = _dispatcher_grants(template)
    for key, name in tables.items():
        reach = [r for r in grants if r == name or r.startswith(f"{name}/index/")]
        assert reach, f"{key}={name} is in the dispatcher's environment but not granted"
    assert {"dynamodb:PutItem", "dynamodb:GetItem"} <= grants[f"{_PREFIX}-storage-charging-sessions"]
    assert {"dynamodb:Query", "dynamodb:UpdateItem", "dynamodb:PutItem"} <= grants[f"{_PREFIX}-storage-live-plan"]
    assert "dynamodb:Query" in grants[f"{_PREFIX}-storage-record-coverage"]


def test_dispatcher_charging_sessions_grant_is_exactly_put_and_get(template):
    """User check 2026-10-13 (5d82321b accepted on the mutation record): the restored
    charging-sessions grant is exactly PutItem and GetItem on the table itself. An extra
    read action (Scan) or an index wildcard passed every other test."""
    grants = _dispatcher_grants(template)
    charging = {r: a for r, a in grants.items() if "charging" in r}
    assert charging == {
        f"{_PREFIX}-storage-charging-sessions": {"dynamodb:PutItem", "dynamodb:GetItem"}}, charging


def test_dispatcher_groundings_grant_is_exactly_query_on_the_table(template):
    """Live tier honours groundings (2026-10-16): the dispatcher reads a vehicle's open
    groundings before it starts a drive, through one consistent Query on the table's own
    key. The grant is exactly that: Query, on the table itself (no index, no Scan, no
    GetItem, and no write, which the table's resource policy would deny anyway)."""
    grants = _dispatcher_grants(template)
    groundings = {r: a for r, a in grants.items() if "ground" in r}
    assert groundings == {
        f"{_PREFIX}-storage-vehicle-groundings": {"dynamodb:Query"}}, groundings


def test_dispatcher_environment_names_the_groundings_table(template):
    """The handler builds the groundings table from GROUNDINGS_TABLE; without it every
    dispatcher run raises KeyError. The value is the storage stack's table name."""
    fn = next(v for v in _of_type(template, "AWS::Lambda::Function").values()
              if "live-tier-dispatcher" in _text(_props(v).get("FunctionName", "")))
    env = _props(fn)["Environment"]["Variables"]
    assert env.get("GROUNDINGS_TABLE") == f"{_PREFIX}-storage-vehicle-groundings", env



# ── Step 5: LiveTier scheduler, alarms ────────────────────────────────────────

_GROUP_NAME = f"{_PREFIX}-live-tier"
_PLAN_SCHED  = f"{_PREFIX}-live-tier-plan"
_DISP_SCHED  = f"{_PREFIX}-live-tier-dispatch"
_TOPIC_FRAG  = "simulation-alarms"


@pytest.fixture(scope="module")
def template_enabled() -> dict:
    """Synthesize the stack with live_tier_schedules_enabled=true."""
    try:
        from aws_cdk import App, Environment
        from stacks.simulation_stack import SimulationStack
    except ImportError as exc:
        pytest.skip(f"aws_cdk unavailable: {exc}")

    import os
    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ["SIM_IMAGE_MODE_CMS_SIM_SERVICE"] = "asset"
    os.environ["SIM_IMAGE_ALLOW_STALE"] = "1"
    os.environ.setdefault("DEPLOY_SIMULATION", "true")

    app = App(context={"live_tier_schedules_enabled": "true"})
    SimulationStack(app, f"cms-{_STAGE}-simulation",
                    env=Environment(account=_ACCOUNT, region=_REGION))
    return json.loads(json.dumps(
        app.synth().get_stack_by_name(f"cms-{_STAGE}-simulation").template
    ))


def _alarms(t: dict) -> dict[str, dict]:
    return _of_type(t, "AWS::CloudWatch::Alarm")


def _schedules(t: dict) -> dict[str, dict]:
    return _of_type(t, "AWS::Scheduler::Schedule")


def _groups(t: dict) -> dict[str, dict]:
    return _of_type(t, "AWS::Scheduler::ScheduleGroup")


def _sns_topic_logical_id(t: dict) -> str:
    """Return the logical ID of the simulation-alarms SNS topic."""
    for k, v in _of_type(t, "AWS::SNS::Topic").items():
        if _TOPIC_FRAG in _text(_props(v).get("TopicName", "")):
            return k
    pytest.fail("simulation-alarms SNS topic not found")


def _has_sns_action(t: dict, alarm_props: dict) -> bool:
    """Return True if the alarm's AlarmActions/OKActions reference the alarms SNS topic.

    B-W4 note: use _alarm_actions_contain_topic() for tests that must specifically
    verify AlarmActions (not just OKActions).
    """
    topic_id = _sns_topic_logical_id(t)
    actions = alarm_props.get("AlarmActions", []) + alarm_props.get("OKActions", [])
    for a in actions:
        if isinstance(a, dict) and a.get("Ref") == topic_id:
            return True
        if _TOPIC_FRAG in _text(a):
            return True
    return False


def _alarm_actions_contain_topic(t: dict, alarm_props: dict) -> bool:
    """B-W4: True only when AlarmActions (not just OKActions) references the topic."""
    topic_id = _sns_topic_logical_id(t)
    for a in alarm_props.get("AlarmActions", []):
        if isinstance(a, dict) and a.get("Ref") == topic_id:
            return True
        if _TOPIC_FRAG in _text(a):
            return True
    return False


class TestScheduleGroup:
    def test_group_exists(self, template):
        grps = _groups(template)
        names = [_props(v).get("Name") for v in grps.values()]
        assert _GROUP_NAME in names, f"schedule group {_GROUP_NAME!r} not found; got {names}"

    def test_group_has_cms_tier_tag(self, template):
        grps = _groups(template)
        for v in grps.values():
            if _props(v).get("Name") == _GROUP_NAME:
                tags = _props(v).get("Tags", [])
                match = [t for t in tags if t.get("Key") == "cms:tier" and t.get("Value") == "live"]
                assert match, f"cms:tier=live tag missing; tags={tags}"
                return
        pytest.fail(f"group {_GROUP_NAME!r} not found")


class TestSchedules:
    def _find_schedule(self, t: dict, name: str) -> dict:
        for v in _schedules(t).values():
            if _props(v).get("Name") == name:
                return _props(v)
        pytest.fail(f"schedule {name!r} not found")

    def test_plan_schedule_exists(self, template):
        self._find_schedule(template, _PLAN_SCHED)

    def test_dispatch_schedule_exists(self, template):
        self._find_schedule(template, _DISP_SCHED)

    def test_plan_in_group(self, template):
        p = self._find_schedule(template, _PLAN_SCHED)
        assert _GROUP_NAME in _text(p.get("GroupName")), \
            f"plan schedule not in group {_GROUP_NAME!r}"

    def test_dispatch_in_group(self, template):
        p = self._find_schedule(template, _DISP_SCHED)
        assert _GROUP_NAME in _text(p.get("GroupName")), \
            f"dispatch schedule not in group {_GROUP_NAME!r}"

    def test_plan_disabled_by_default(self, template):
        p = self._find_schedule(template, _PLAN_SCHED)
        assert p.get("State") == "DISABLED", \
            f"plan schedule default state should be DISABLED, got {p.get('State')!r}"

    def test_dispatch_disabled_by_default(self, template):
        p = self._find_schedule(template, _DISP_SCHED)
        assert p.get("State") == "DISABLED", \
            f"dispatch schedule default state should be DISABLED, got {p.get('State')!r}"

    def test_plan_enabled_when_context_true(self, template_enabled):
        p = self._find_schedule(template_enabled, _PLAN_SCHED)
        assert p.get("State") == "ENABLED", \
            f"plan schedule should be ENABLED when context=true, got {p.get('State')!r}"

    def test_dispatch_enabled_when_context_true(self, template_enabled):
        p = self._find_schedule(template_enabled, _DISP_SCHED)
        assert p.get("State") == "ENABLED", \
            f"dispatch schedule should be ENABLED when context=true, got {p.get('State')!r}"

    def test_plan_input_action_plan(self, template):
        p = self._find_schedule(template, _PLAN_SCHED)
        raw = p.get("Target", {}).get("Input", "")
        payload = json.loads(raw)
        assert payload.get("source") == "cms.live-tier.scheduler"
        assert payload.get("action") == "plan"

    def test_dispatch_input_action_dispatch(self, template):
        p = self._find_schedule(template, _DISP_SCHED)
        raw = p.get("Target", {}).get("Input", "")
        payload = json.loads(raw)
        assert payload.get("source") == "cms.live-tier.scheduler"
        assert payload.get("action") == "dispatch"

    def test_plan_flexible_window_off(self, template):
        p = self._find_schedule(template, _PLAN_SCHED)
        fw = p.get("FlexibleTimeWindow", {})
        assert fw.get("Mode") == "OFF"

    def test_dispatch_flexible_window_off(self, template):
        p = self._find_schedule(template, _DISP_SCHED)
        fw = p.get("FlexibleTimeWindow", {})
        assert fw.get("Mode") == "OFF"


# ── B-W3: schedules must DependsOn the schedule group ────────────────────────

def _schedule_logical_id(t: dict, name: str) -> str | None:
    for k, v in _of_type(t, "AWS::Scheduler::Schedule").items():
        if _props(v).get("Name") == name:
            return k
    return None


def _group_logical_id(t: dict) -> str | None:
    for k, v in _of_type(t, "AWS::Scheduler::ScheduleGroup").items():
        if _props(v).get("Name") == _GROUP_NAME:
            return k
    return None


class TestSchedulesDependOnGroup:
    """B-W3: each CfnSchedule must carry a DependsOn pointing at the group."""

    def _depends_on_group(self, t: dict, sched_name: str) -> bool:
        sched_id = _schedule_logical_id(t, sched_name)
        group_id = _group_logical_id(t)
        assert sched_id, f"schedule {sched_name!r} not found"
        assert group_id, "schedule group not found"
        raw = t["Resources"].get(sched_id, {})
        depends = raw.get("DependsOn", [])
        if isinstance(depends, str):
            depends = [depends]
        return group_id in depends

    def test_plan_schedule_depends_on_group(self, template):
        assert self._depends_on_group(template, _PLAN_SCHED), (
            f"plan schedule must DependsOn the schedule group "
            f"(group={_group_logical_id(template)!r})"
        )

    def test_dispatch_schedule_depends_on_group(self, template):
        assert self._depends_on_group(template, _DISP_SCHED), (
            f"dispatch schedule must DependsOn the schedule group "
            f"(group={_group_logical_id(template)!r})"
        )


class TestSchedulerExecRole:
    def _exec_role_props(self, t: dict) -> dict:
        """Find the scheduler execution role."""
        for v in _of_type(t, "AWS::IAM::Role").values():
            pb = _props(v).get("AssumedByPrincipal", "")
            trust = _text(_props(v).get("AssumeRolePolicyDocument", {}))
            if "scheduler.amazonaws.com" in trust:
                return _props(v)
        pytest.fail("scheduler execution role not found")

    def test_scheduler_role_trust_has_source_account(self, template):
        props = self._exec_role_props(template)
        trust_doc = json.dumps(props.get("AssumeRolePolicyDocument", {}))
        assert "aws:SourceAccount" in trust_doc, \
            "scheduler trust must include aws:SourceAccount condition"
        assert _ACCOUNT in trust_doc, \
            f"scheduler trust must reference account {_ACCOUNT!r}"

    def test_scheduler_role_trust_is_bound_to_the_live_tier_schedule_group(self, template):
        """Security review c1 W2: only schedules in this group may assume the role
        (aws:SourceArn is the schedule group's ARN, per Scheduler's confused-deputy page)."""
        props = self._exec_role_props(template)
        stmts = props["AssumeRolePolicyDocument"]["Statement"]
        assert len(stmts) == 1, stmts
        cond = stmts[0]["Condition"]
        assert cond == {"StringEquals": {
            "aws:SourceAccount": _ACCOUNT,
            "aws:SourceArn": f"arn:aws:scheduler:{_REGION}:{_ACCOUNT}:schedule-group/{_GROUP_NAME}",
        }}, cond

    def test_scheduler_role_only_lambda_invoke(self, template):
        props = self._exec_role_props(template)
        trust = _text(props.get("AssumeRolePolicyDocument", {}))
        # Find policies attached to this role
        role_id = next(
            k for k, v in _of_type(template, "AWS::IAM::Role").items()
            if "scheduler.amazonaws.com" in _text(_props(v).get("AssumeRolePolicyDocument", {}))
        )
        stmts = _role_statements(template, role_id)
        all_acts = _all_actions(stmts)
        non_lambda = [a for a in all_acts if a != "lambda:InvokeFunction"]
        assert not non_lambda, \
            f"scheduler exec role must only have lambda:InvokeFunction; found extra: {non_lambda}"

    def test_scheduler_role_covers_both_functions(self, template):
        role_id = next(
            k for k, v in _of_type(template, "AWS::IAM::Role").items()
            if "scheduler.amazonaws.com" in _text(_props(v).get("AssumeRolePolicyDocument", {}))
        )
        stmts = _role_statements(template, role_id)
        lambda_stmts = [s for s in stmts if "lambda:InvokeFunction" in _actions(s)]
        resources_text = _text([s.get("Resource", []) for s in lambda_stmts])
        # Resources are CDK Fn::GetAtt tokens; look for the Lambda logical IDs
        planner_id, _ = _lambda_by_name(template, _PLANNER_NAME_FRAGMENT)
        dispatcher_id, _ = _lambda_by_name(template, _DISPATCHER_NAME_FRAGMENT)
        assert planner_id and planner_id in resources_text, \
            f"scheduler role must allow invoke on planner ({planner_id})"
        assert dispatcher_id and dispatcher_id in resources_text, \
            f"scheduler role must allow invoke on dispatcher ({dispatcher_id})"

    def test_scheduler_role_not_wildcard(self, template):
        role_id = next(
            k for k, v in _of_type(template, "AWS::IAM::Role").items()
            if "scheduler.amazonaws.com" in _text(_props(v).get("AssumeRolePolicyDocument", {}))
        )
        stmts = _role_statements(template, role_id)
        lambda_stmts = [s for s in stmts if "lambda:InvokeFunction" in _actions(s)]
        for s in lambda_stmts:
            res = s.get("Resource", [])
            if isinstance(res, str):
                assert res != "*", "scheduler role resource must not be '*'"
            elif isinstance(res, list):
                assert "*" not in res, "scheduler role resource list must not contain '*'"


class TestLiveTierAlarms:
    def _alarm_by_name(self, t: dict, name_frag: str) -> dict:
        for v in _alarms(t).values():
            if name_frag in (_props(v).get("AlarmName") or ""):
                return _props(v)
        pytest.fail(f"alarm matching {name_frag!r} not found; alarms="
                    + str([_props(v).get("AlarmName") for v in _alarms(t).values()]))

    def _has_sns_action(self, t: dict, alarm_props: dict) -> bool:
        return _has_sns_action(t, alarm_props)

    def test_target_error_alarm_exists(self, template):
        a = self._alarm_by_name(template, "lt-scheduler-target-error")
        assert a["Namespace"] == "AWS/Scheduler"
        assert a["MetricName"] == "TargetErrorCount"
        assert self._has_sns_action(template, a)

    def test_dropped_invocation_alarm_exists(self, template):
        a = self._alarm_by_name(template, "lt-scheduler-dropped-invocation")
        assert a["Namespace"] == "AWS/Scheduler"
        assert a["MetricName"] == "InvocationDroppedCount"
        assert self._has_sns_action(template, a)

    def test_planner_errors_alarm_exists(self, template):
        a = self._alarm_by_name(template, "lt-planner-errors")
        assert a["Namespace"] == "AWS/Lambda"
        assert self._has_sns_action(template, a)

    def test_dispatcher_errors_alarm_exists(self, template):
        a = self._alarm_by_name(template, "lt-dispatcher-errors")
        assert a["Namespace"] == "AWS/Lambda"
        assert self._has_sns_action(template, a)

    def test_planned_not_started_alarm_exists(self, template):
        a = self._alarm_by_name(template, "lt-planned-not-started")
        assert a["Namespace"] == "CMS/LiveTier"
        assert a["MetricName"] == "PlannedNotStarted"
        assert a.get("Period") == 900, f"expected 15-min period (900s), got {a.get('Period')}"
        assert self._has_sns_action(template, a)

    def test_heartbeat_alarms_absent_by_default(self, template):
        names = [_props(v).get("AlarmName") or "" for v in _alarms(template).values()]
        assert not any("lt-dispatcher-heartbeat" in n for n in names), \
            "dispatcher heartbeat alarm must not exist when schedules are DISABLED"
        assert not any("lt-planner-heartbeat" in n for n in names), \
            "planner heartbeat alarm must not exist when schedules are DISABLED"

    def test_heartbeat_alarms_present_when_enabled(self, template_enabled):
        disp = self._alarm_by_name(template_enabled, "lt-dispatcher-heartbeat")
        assert disp["Namespace"] == "CMS/LiveTier"
        assert disp["MetricName"] == "Runs"
        assert disp.get("TreatMissingData") == "breaching"
        assert self._has_sns_action(template_enabled, disp)

        plan = self._alarm_by_name(template_enabled, "lt-planner-heartbeat")
        assert plan["Namespace"] == "CMS/LiveTier"
        assert plan["MetricName"] == "PlannerRuns"
        assert plan.get("TreatMissingData") == "breaching"
        assert self._has_sns_action(template_enabled, plan)



# ── B-W4: alarm tests must assert AlarmActions (not only OKActions) ──────────

class TestAlarmActionsNotJustOkActions:
    """B-W4: M1 mutation (drops add_alarm_action, keeps add_ok_action) survived
    the old _has_sns_action because it checked OKActions too.  These tests use
    _alarm_actions_contain_topic which checks AlarmActions only."""

    def _a(self, t, frag):
        for v in _alarms(t).values():
            if frag in (_props(v).get("AlarmName") or ""):
                return _props(v)
        pytest.fail(f"alarm matching {frag!r} not found")

    def test_target_error_alarm_actions(self, template):
        a = self._a(template, "lt-scheduler-target-error")
        assert _alarm_actions_contain_topic(template, a), \
            "lt-scheduler-target-error must have AlarmActions pointing to the topic"

    def test_dropped_invocation_alarm_actions(self, template):
        a = self._a(template, "lt-scheduler-dropped-invocation")
        assert _alarm_actions_contain_topic(template, a), \
            "lt-scheduler-dropped-invocation must have AlarmActions pointing to the topic"

    def test_planner_errors_alarm_actions(self, template):
        a = self._a(template, "lt-planner-errors")
        assert _alarm_actions_contain_topic(template, a), \
            "lt-planner-errors must have AlarmActions pointing to the topic"

    def test_dispatcher_errors_alarm_actions(self, template):
        a = self._a(template, "lt-dispatcher-errors")
        assert _alarm_actions_contain_topic(template, a), \
            "lt-dispatcher-errors must have AlarmActions pointing to the topic"

    def test_planned_not_started_alarm_actions(self, template):
        a = self._a(template, "lt-planned-not-started")
        assert _alarm_actions_contain_topic(template, a), \
            "lt-planned-not-started must have AlarmActions pointing to the topic"


# ── B-W1 + A-W8: new alarms on Failed / PlanErrors / BookingsReadErrors / Drift

class TestNewLiveTierAlarms:
    """B-W1 / A-W8: alarms on previously-unalarmed CMS/LiveTier metrics."""

    def _a(self, t, frag):
        for v in _alarms(t).values():
            if frag in (_props(v).get("AlarmName") or ""):
                return _props(v)
        pytest.fail(f"alarm matching {frag!r} not found")

    def test_failed_alarm_exists(self, template):
        a = self._a(template, "lt-failed")
        assert a["Namespace"] == "CMS/LiveTier"
        assert a["MetricName"] == "Failed"
        assert a["Threshold"] == 1
        assert a["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
        assert a.get("Period") == 900, f"expected 15-min period (900s), got {a.get('Period')}"
        assert _alarm_actions_contain_topic(template, a), \
            "lt-failed alarm must have AlarmActions on the topic"

    def test_plan_errors_alarm_exists(self, template):
        a = self._a(template, "lt-plan-errors")
        assert a["Namespace"] == "CMS/LiveTier"
        assert a["MetricName"] == "PlanErrors"
        assert a["Threshold"] == 1
        assert a["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
        assert a.get("Period") == 86400, f"expected 1-day period (86400s), got {a.get('Period')}"
        assert _alarm_actions_contain_topic(template, a), \
            "lt-plan-errors alarm must have AlarmActions on the topic"

    def test_bookings_read_errors_alarm_exists(self, template):
        a = self._a(template, "lt-bookings-read-errors")
        assert a["Namespace"] == "CMS/LiveTier"
        assert a["MetricName"] == "BookingsReadErrors"
        assert a["Threshold"] == 1
        assert a["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
        assert a.get("Period") == 86400, f"expected 1-day period (86400s), got {a.get('Period')}"
        assert _alarm_actions_contain_topic(template, a), \
            "lt-bookings-read-errors alarm must have AlarmActions on the topic"

    def test_drift_alarm_exists(self, template):
        a = self._a(template, "lt-drift")
        assert a["Namespace"] == "CMS/LiveTier"
        assert a["MetricName"] == "Drift"
        assert a["Threshold"] == 1
        assert a["ComparisonOperator"] == "GreaterThanOrEqualToThreshold"
        assert a.get("Period") == 86400, f"expected 1-day period (86400s), got {a.get('Period')}"
        assert _alarm_actions_contain_topic(template, a), \
            "lt-drift alarm must have AlarmActions on the topic"



# ── B-W4 (lead 3): table-driven full-property check for every live-tier alarm ─

class TestLiveTierAlarmProperties:
    """B-W4 / lead 3: pin Threshold, ComparisonOperator, EvaluationPeriods, Period,
    TreatMissingData (and DatapointsToAlarm where set) for every live-tier alarm.

    Before this test the PlannedNotStarted and heartbeat alarms left comparator and
    threshold unpinned (B-M2: _GT -> _LT survived).  The four B-W1 / A-W8 alarms
    (lt-failed, lt-plan-errors, lt-bookings-read-errors, lt-drift) only asserted
    the fields tested by TestNewLiveTierAlarms; they did not assert EvaluationPeriods
    or DatapointsToAlarm.  This test pins every property for every alarm in one
    table-driven sweep.

    Expected rows are derived directly from simulation_stack.py's _make_alarm calls:
    - All alarms: eval_periods=1, datapoints_to_alarm=1 (always passed together).
    - _GT = GreaterThanOrEqualToThreshold, _LT = LessThanThreshold.
    - _NB = notBreaching, _BR = breaching.
    - Period is in seconds (Duration.minutes(n) * 60).
    """

    # (name_fragment, namespace, metric_name, period_s, threshold, comparator,
    #  eval_periods, datapoints_to_alarm, treat_missing)
    _ROWS = [
        ("lt-scheduler-target-error",      "AWS/Scheduler", "TargetErrorCount",   300,   1, "GreaterThanOrEqualToThreshold", 1, 1, "notBreaching"),
        ("lt-scheduler-dropped-invocation","AWS/Scheduler", "InvocationDroppedCount", 300,1, "GreaterThanOrEqualToThreshold", 1, 1, "notBreaching"),
        ("lt-planner-errors",              "AWS/Lambda",    "Errors",             300,   1, "GreaterThanOrEqualToThreshold", 1, 1, "notBreaching"),
        ("lt-dispatcher-errors",           "AWS/Lambda",    "Errors",             300,   1, "GreaterThanOrEqualToThreshold", 1, 1, "notBreaching"),
        ("lt-planned-not-started",         "CMS/LiveTier",  "PlannedNotStarted",  900,   1, "GreaterThanOrEqualToThreshold", 1, 1, "notBreaching"),
        ("lt-failed",                      "CMS/LiveTier",  "Failed",             900,   1, "GreaterThanOrEqualToThreshold", 1, 1, "notBreaching"),
        ("lt-plan-errors",                 "CMS/LiveTier",  "PlanErrors",         86400, 1, "GreaterThanOrEqualToThreshold", 1, 1, "notBreaching"),
        ("lt-bookings-read-errors",        "CMS/LiveTier",  "BookingsReadErrors", 86400, 1, "GreaterThanOrEqualToThreshold", 1, 1, "notBreaching"),
        ("lt-drift",                       "CMS/LiveTier",  "Drift",              86400, 1, "GreaterThanOrEqualToThreshold", 1, 1, "notBreaching"),
    ]

    _ROWS_ENABLED = [
        ("lt-dispatcher-heartbeat", "CMS/LiveTier", "Runs",       900,   1, "LessThanThreshold", 1, 1, "breaching"),
        ("lt-planner-heartbeat",    "CMS/LiveTier", "PlannerRuns",86400, 1, "LessThanThreshold", 1, 1, "breaching"),
    ]

    def _alarm_by_frag(self, t, frag):
        for v in _alarms(t).values():
            if frag in (_props(v).get("AlarmName") or ""):
                return _props(v)
        pytest.fail(f"alarm containing {frag!r} not found in template")

    @pytest.mark.parametrize("frag,ns,metric,period,threshold,cmp_op,eval_p,dta,missing",
                             _ROWS, ids=[r[0] for r in _ROWS])
    def test_alarm_properties(self, template, frag, ns, metric, period, threshold,
                              cmp_op, eval_p, dta, missing):
        """Every live-tier alarm (schedules disabled) has the expected properties.

        Catches B-M2: _GT -> _LT on PlannedNotStarted (comparator flips to
        LessThanThreshold) → ComparisonOperator assertion fails.
        Catches a threshold change: 1 → 0 → Threshold assertion fails.
        """
        a = self._alarm_by_frag(template, frag)
        assert a.get("Namespace") == ns, \
            f"{frag}: Namespace {a.get('Namespace')!r} != {ns!r}"
        assert a.get("MetricName") == metric, \
            f"{frag}: MetricName {a.get('MetricName')!r} != {metric!r}"
        assert a.get("Period") == period, \
            f"{frag}: Period {a.get('Period')} != {period} (seconds)"
        assert a.get("Threshold") == threshold, \
            f"{frag}: Threshold {a.get('Threshold')} != {threshold}"
        assert a.get("ComparisonOperator") == cmp_op, \
            f"{frag}: ComparisonOperator {a.get('ComparisonOperator')!r} != {cmp_op!r}"
        assert a.get("EvaluationPeriods") == eval_p, \
            f"{frag}: EvaluationPeriods {a.get('EvaluationPeriods')} != {eval_p}"
        assert a.get("DatapointsToAlarm") == dta, \
            f"{frag}: DatapointsToAlarm {a.get('DatapointsToAlarm')} != {dta}"
        assert a.get("TreatMissingData") == missing, \
            f"{frag}: TreatMissingData {a.get('TreatMissingData')!r} != {missing!r}"

    @pytest.mark.parametrize("frag,ns,metric,period,threshold,cmp_op,eval_p,dta,missing",
                             _ROWS_ENABLED, ids=[r[0] for r in _ROWS_ENABLED])
    def test_alarm_properties_enabled(self, template_enabled, frag, ns, metric, period,
                                      threshold, cmp_op, eval_p, dta, missing):
        """Heartbeat alarms (schedules enabled) have the expected properties."""
        a = self._alarm_by_frag(template_enabled, frag)
        assert a.get("Namespace") == ns
        assert a.get("MetricName") == metric
        assert a.get("Period") == period
        assert a.get("Threshold") == threshold
        assert a.get("ComparisonOperator") == cmp_op
        assert a.get("EvaluationPeriods") == eval_p
        assert a.get("DatapointsToAlarm") == dta
        assert a.get("TreatMissingData") == missing

    def test_planned_not_started_description_says_30_min(self, template):
        """B-W4 (cycle-1 Suggestion): PlannedNotStarted description must say 30 min.

        The miss boundary is 30 minutes (dispatcher.py); the description
        previously said '15 min' (the alarm evaluation window), which is
        misleading.  A reviewer reading the description would think the alarm
        fires when a plan has no dispatch start within 15 minutes, not 30.
        """
        a = self._alarm_by_frag(template, "lt-planned-not-started")
        desc = a.get("AlarmDescription", "")
        assert "30" in desc, (
            f"PlannedNotStarted description must mention '30' (min), got: {desc!r}"
        )
        assert "15" not in desc, (
            f"PlannedNotStarted description still says '15 min', update to '30 min': {desc!r}"
        )



# ── B2-W4: every third-party top-level import in simulation_stack.py must
#           be present in deployment/requirements.txt ────────────────────────

class TestSimulationStackImportsInRequirements:
    """B2-W4: the C4 fix added ``import yaml`` at module level, but PyYAML was
    not added to deployment/requirements.txt.  A clean ``pip install -r
    requirements.txt`` would install nothing that provides ``yaml``, so every
    ``cdk synth``/``deploy`` (including CI) would fail with ModuleNotFoundError.

    This test catches the same class of miss for any future top-level import:
    parse the import statements from simulation_stack.py, map import names to
    distribution names, and assert each is named in requirements.txt.
    """

    # Import name → distribution package name (where they differ).
    _IMPORT_TO_DIST: dict[str, str] = {
        "yaml":    "pyyaml",
        "aws_cdk": "aws-cdk-lib",
    }

    def _third_party_top_imports(self) -> list[str]:
        """Return top-level third-party module names imported by simulation_stack.py."""
        import ast  # noqa: PLC0415 — test-time only
        stack_path = _STACKS / "simulation_stack.py"
        tree = ast.parse(stack_path.read_text())
        stdlib_names: frozenset[str] = sys.stdlib_module_names  # type: ignore[attr-defined]
        found: list[str] = []
        for node in tree.body:
            if isinstance(node, ast.Import):
                for alias in node.names:
                    top = alias.name.split(".")[0]
                    if top not in stdlib_names and not top.startswith("stacks"):
                        found.append(top)
            elif isinstance(node, ast.ImportFrom):
                if node.level == 0 and node.module:
                    top = node.module.split(".")[0]
                    if top not in stdlib_names and not top.startswith("stacks"):
                        found.append(top)
        return found

    def test_all_top_level_imports_in_requirements(self):
        """Every third-party top-level import in simulation_stack.py must be
        named in deployment/requirements.txt.

        Catches: adding ``import yaml`` (PyYAML) without pinning it —
        ``requirements.txt`` lists nothing that provides ``yaml``, so a
        clean-venv cdk synth fails with ModuleNotFoundError.
        """
        req_path = _DEPLOYMENT / "requirements.txt"
        req_text = req_path.read_text().lower()

        missing: list[str] = []
        for imp in self._third_party_top_imports():
            dist = self._IMPORT_TO_DIST.get(imp, imp.replace("_", "-"))
            if dist.lower() not in req_text:
                missing.append(f"import {imp!r} (distribution name: {dist!r})")

        assert not missing, (
            "Third-party top-level imports in simulation_stack.py are not "
            f"named in {req_path.name}:\n"
            + "\n".join(f"  {m}" for m in missing)
            + f"\nAdd the missing packages to {req_path}"
        )
