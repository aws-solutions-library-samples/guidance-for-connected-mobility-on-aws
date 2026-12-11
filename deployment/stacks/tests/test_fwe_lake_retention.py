# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth tests for FweLakeRetention — task T3.1 / fix F6.2
(spec 2026-12-01-fwe-every-sample-stored).

Run from deployment/:

    ~/connected-mobility-guidance-on-aws/deployment/.venv/bin/python \\
        -m pytest stacks/tests/test_fwe_lake_retention.py -v

Mutation log (required by spec T3.1 Accept / § D "CDK tests"):

  M-R1: **Alarm actions removed** (failed_runs_alarm.add_alarm_action() deleted):
      → test_alarm_actions_non_empty FAIL ✓ caught

  M-R2: **cloudwatch:PutMetricData without namespace condition**
      (remove ``conditions={"StringEquals": {"cloudwatch:namespace": …}}``):
      → test_role_cloudwatch_namespace_condition FAIL ✓ caught

  M-R3: **Schedule started/enabled without the context flag** (removed; Glue trigger
      was replaced by EventBridge Scheduler — W1 fix).

  M-R4: **Job role S3 access on all prefixes (resource="*" instead of per-prefix)**:
      → test_role_s3_actions_scoped_to_table_prefixes FAIL ✓ caught

  M-R5: **KMS alarm key cloudwatch statement principal widened to AnyPrincipal()**:
      → test_alarm_key_cloudwatch_statement_principal FAIL ✓ caught

  M-R6: **Missing-run alarm treat_missing_data changed to NOT_BREACHING**:
      → test_missing_run_alarm_treat_missing_data_breaching FAIL ✓ caught

  F6.2 mutations (Group 3 review cycle 1):

  ALARM-NS: **Alarm namespace drifts from job --metric-namespace**
      (changed to ``f"cms/{stage}/fwe-lake"`` — missing "/retention" suffix):
      → test_missing_run_alarm_namespace_matches_job_arg FAIL ✓ caught

  ALARM-DIM: **Alarm dimensions include extra DryRun=false dimension**:
      → test_missing_run_alarm_dimensions_exact FAIL ✓ caught

  RULE-STATES: **TIMEOUT dropped from the failed-states list**:
      → test_failed_rule_states_exact FAIL ✓ caught

  CYCLE: **Alarm topic `Ref` restored in alarm key policy** (restoring the CFN cycle):
      → test_no_cloudformation_cycle FAIL ✓ caught

  SCHED-DISABLED: **Schedule state hardcoded to ENABLED regardless of context**:
      → test_schedule_disabled_without_context FAIL ✓ caught

  SCHED-ENABLED: **Schedule state ENABLED with context flag**:
      → test_schedule_enabled_with_context FAIL ✓ caught

  NO-MANAGED-POLICY: **AWSGlueServiceRole re-added** (W4 fix verified):
      → test_role_has_no_glue_service_managed_policy FAIL ✓ caught
"""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path

import pytest

# ── Path bootstrap ────────────────────────────────────────────────────────────
_HERE = Path(__file__).resolve().parent    # deployment/stacks/tests/
_STACKS = _HERE.parent                     # deployment/stacks/
_DEPLOYMENT = _STACKS.parent               # deployment/
_REPO_ROOT = _DEPLOYMENT.parent            # cms-wt-fwe-samples/

for _p in (str(_DEPLOYMENT), str(_STACKS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"

#: Longest current AWS commercial region name (14 chars) for name-length checks.
_LONGEST_REGION = "ap-northeast-1"

#: Test alarm email passed via CDK context.
_ALARM_EMAIL = "ops-test@example.com"


# ── Fixtures ──────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def template_and_retention() -> tuple:
    """Synth a stack that instantiates FweLakeRetention and return (template, construct).

    Uses a minimal helper stack that provides the same bucket/key/database/settings
    interface that FweLakeStack will provide in T3.3.
    """
    try:
        import aws_cdk as cdk
        from aws_cdk import App, Environment
        from stacks.fwe_lake_stack import FweLakeStack
        from aspects.bucket_retain_aspect import BucketRetainAspect
    except ImportError as exc:
        pytest.skip(f"aws_cdk unavailable: {exc}")

    os.environ["DEPLOYMENT_STAGE"] = _STAGE

    app = App(
        context={
            "fwe_lake_alarm_email": _ALARM_EMAIL,
            # retention_enabled is intentionally ABSENT in the default fixture
            # so test_schedule_disabled_without_context passes.
        }
    )
    lake_stack = FweLakeStack(
        app,
        f"cms-{_STAGE}-fwe-lake",
        stage=_STAGE,
        env=Environment(account=_ACCOUNT, region=_REGION),
    )
    cdk.Aspects.of(lake_stack).add(BucketRetainAspect())

    synth_result = app.synth()
    raw = synth_result.get_stack_by_name(f"cms-{_STAGE}-fwe-lake").template
    template = json.loads(json.dumps(raw))
    return template, None


@pytest.fixture(scope="module")
def template(template_and_retention):
    return template_and_retention[0]


@pytest.fixture(scope="module")
def template_with_retention_enabled() -> dict:
    """Second fixture with fwe_lake_retention_enabled=true in context.

    Wraps the synth in a temporary copy of the Lambda build directory so
    _bundle_table_creator_lambda()'s shutil.rmtree does not wipe the cache
    that the first fixture's CDK jsii kernel already fingerprinted.
    """
    import shutil
    import tempfile
    _BUILD_DIR = Path(_DEPLOYMENT) / "stacks" / ".build" / "fwe_lake_table_creator"
    _BACKUP_DIR: Path | None = None
    if _BUILD_DIR.is_dir():
        _BACKUP_DIR = Path(tempfile.mkdtemp(prefix="fwe_lake_table_creator_bak_"))
        shutil.copytree(str(_BUILD_DIR), str(_BACKUP_DIR / "build"), dirs_exist_ok=True)

    try:
        import aws_cdk as cdk
        from aws_cdk import App, Environment
        from stacks.fwe_lake_stack import FweLakeStack
        from aspects.bucket_retain_aspect import BucketRetainAspect
    except ImportError as exc:
        pytest.skip(f"aws_cdk unavailable: {exc}")
    finally:
        pass  # import block

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    try:
        app = App(
            context={
                "fwe_lake_alarm_email": _ALARM_EMAIL,
                "fwe_lake_retention_enabled": "true",
            }
        )
        lake_stack = FweLakeStack(
            app,
            f"cms-{_STAGE}-fwe-lake",
            stage=_STAGE,
            env=Environment(account=_ACCOUNT, region=_REGION),
        )
        cdk.Aspects.of(lake_stack).add(BucketRetainAspect())
        synth_result = app.synth()
        raw = synth_result.get_stack_by_name(f"cms-{_STAGE}-fwe-lake").template
        return json.loads(json.dumps(raw))
    finally:
        # Restore the original build directory so the first fixture's CDK cache is intact
        if _BACKUP_DIR is not None and (_BACKUP_DIR / "build").is_dir():
            if _BUILD_DIR.exists():
                shutil.rmtree(str(_BUILD_DIR))
            shutil.copytree(str(_BACKUP_DIR / "build"), str(_BUILD_DIR))
            shutil.rmtree(str(_BACKUP_DIR))


# ── Helpers ───────────────────────────────────────────────────────────────────


def _resources(t: dict, kind: str) -> dict:
    return {k: v for k, v in t.get("Resources", {}).items() if v["Type"] == kind}


def _find_glue_job(t: dict) -> dict:
    jobs = _resources(t, "AWS::Glue::Job")
    assert len(jobs) >= 1, "Expected at least one Glue job in the template"
    for job in jobs.values():
        name = job.get("Properties", {}).get("Name", "")
        if isinstance(name, str) and "retention" in name:
            return job
    pytest.fail("No Glue retention job found in template")


def _find_scheduler_schedule(t: dict) -> dict:
    """Find the EventBridge Scheduler schedule for the retention job."""
    schedules = _resources(t, "AWS::Scheduler::Schedule")
    for s in schedules.values():
        name = s.get("Properties", {}).get("Name", "")
        if isinstance(name, str) and "retention" in name:
            return s
    pytest.fail("No retention AWS::Scheduler::Schedule found in template")


def _find_iam_role(t: dict, name_fragment: str) -> dict:
    roles = _resources(t, "AWS::IAM::Role")
    for role in roles.values():
        rn = role.get("Properties", {}).get("RoleName", "")
        if isinstance(rn, str) and name_fragment in rn:
            return role
    pytest.fail(f"No IAM role with name fragment {name_fragment!r} found")


def _find_sns_topic(t: dict) -> dict:
    topics = _resources(t, "AWS::SNS::Topic")
    for topic in topics.values():
        name = topic.get("Properties", {}).get("TopicName", "")
        if isinstance(name, str) and "fwe-lake-alarms" in name:
            return topic
    pytest.fail("No fwe-lake-alarms SNS topic found")


def _get_all_role_policy_statements(template: dict, role_logical_id: str) -> list:
    """Collect statements from all AWS::IAM::Policy resources linked to a role."""
    stmts: list = []
    for resource in template.get("Resources", {}).values():
        if resource.get("Type") != "AWS::IAM::Policy":
            continue
        roles = resource.get("Properties", {}).get("Roles", [])
        for role_ref in roles:
            if isinstance(role_ref, dict) and role_ref.get("Ref") == role_logical_id:
                for stmt in resource.get("Properties", {}).get("PolicyDocument", {}).get("Statement", []):
                    stmts.append(stmt)
    return stmts


def _find_role_logical_id(template: dict, name_fragment: str) -> str:
    """Return the logical ID of an IAM role whose RoleName contains name_fragment."""
    roles = _resources(template, "AWS::IAM::Role")
    for logical_id, role in roles.items():
        rn = role.get("Properties", {}).get("RoleName", "")
        if isinstance(rn, str) and name_fragment in rn:
            return logical_id
    pytest.fail(f"No IAM role with name fragment {name_fragment!r} found")


def _stmt_actions(stmt: dict) -> set:
    """Return the action set for a statement (always a set for comparison)."""
    actions = stmt.get("Action", [])
    if isinstance(actions, str):
        actions = [actions]
    return set(actions)


def _stmt_resources(stmt: dict) -> list:
    res = stmt.get("Resource", [])
    if isinstance(res, str):
        res = [res]
    return res


def _find_statement_by_sid(stmts: list, sid: str) -> dict | None:
    for s in stmts:
        if s.get("Sid") == sid:
            return s
    return None


# ── Template cycle detection ──────────────────────────────────────────────────


class TestNoCycle:
    def test_no_cloudformation_cycle(self, template):
        """Walk Ref/GetAtt/DependsOn; fail on any CloudFormation cycle.

        Mutation CYCLE: putting a Ref: AlarmTopic in the alarm key policy
        (instead of the static Fn::Join ARN) → AlarmKey depends on AlarmTopic
        → AlarmTopic depends on AlarmKey → cycle detected.

        This was the root cause of Critical 1 (review-g3-cycle1.md): the data
        key's SNS statement used Ref: AlarmTopic for the topicArn condition.
        """
        resources = template.get("Resources", {})
        deps: dict[str, set] = {k: set() for k in resources}

        def _collect_refs(obj: object, source_id: str) -> None:
            if isinstance(obj, dict):
                if "Ref" in obj and obj["Ref"] in resources:
                    deps[source_id].add(obj["Ref"])
                if "Fn::GetAtt" in obj:
                    ref_part = obj["Fn::GetAtt"]
                    if isinstance(ref_part, list) and ref_part[0] in resources:
                        deps[source_id].add(ref_part[0])
                for v in obj.values():
                    _collect_refs(v, source_id)
            elif isinstance(obj, list):
                for item in obj:
                    _collect_refs(item, source_id)

        for res_id, res_body in resources.items():
            for dep in res_body.get("DependsOn", []):
                if dep in resources:
                    deps[res_id].add(dep)
            _collect_refs(res_body, res_id)

        # Iterative DFS cycle detection
        WHITE, GRAY, BLACK = 0, 1, 2
        color = {k: WHITE for k in resources}
        cycle_nodes: list[str] = []

        def _dfs(node: str) -> bool:
            color[node] = GRAY
            for nbr in sorted(deps.get(node, set())):
                if color[nbr] == GRAY:
                    cycle_nodes.extend([node, nbr])
                    return True
                if color[nbr] == WHITE and _dfs(nbr):
                    return True
            color[node] = BLACK
            return False

        for node in sorted(resources):
            if color[node] == WHITE:
                if _dfs(node):
                    break

        assert not cycle_nodes, (
            f"CloudFormation cycle detected involving: {' → '.join(cycle_nodes[:6])}. "
            "Critical 1 fix: alarm key policy must NOT use Ref/GetAtt to the alarm "
            "topic; use format_arn() (Fn::Join of pseudo-params only) for static ARNs."
        )


# ── Glue job ──────────────────────────────────────────────────────────────────


class TestGlueJob:
    def test_job_exists(self, template):
        """The retention Glue job must exist in the template."""
        _find_glue_job(template)

    def test_job_name(self, template):
        """Job name must be cms-{stage}-fwe-lake-retention."""
        job = _find_glue_job(template)
        assert job["Properties"]["Name"] == f"cms-{_STAGE}-fwe-lake-retention"

    def test_job_glue_version(self, template):
        """Job must use Glue 5.1."""
        job = _find_glue_job(template)
        assert job["Properties"]["GlueVersion"] == "5.1"

    def test_job_worker_type_g1x(self, template):
        """Worker type must be G.1X (spec D5: 2 × G.1X)."""
        job = _find_glue_job(template)
        assert job["Properties"]["WorkerType"] == "G.1X"

    def test_job_number_of_workers_2(self, template):
        """Number of workers must be 2 (spec D5: 2 × G.1X)."""
        job = _find_glue_job(template)
        assert job["Properties"]["NumberOfWorkers"] == 2

    def test_job_datalake_formats_iceberg(self, template):
        """--datalake-formats must be iceberg (Glue Iceberg bootstrap flag)."""
        job = _find_glue_job(template)
        default_args = job["Properties"].get("DefaultArguments", {})
        assert default_args.get("--datalake-formats") == "iceberg"

    def test_job_no_deprecated_cloudwatch_log_arg(self, template):
        """--enable-continuous-cloudwatch-log must NOT be in DefaultArguments.

        Deprecated in Glue 5.0 (migrating-version-50.html).
        Review G3-C1 Suggestion.
        """
        job = _find_glue_job(template)
        default_args = job["Properties"].get("DefaultArguments", {})
        assert "--enable-continuous-cloudwatch-log" not in default_args, (
            "--enable-continuous-cloudwatch-log is deprecated in Glue 5.0; "
            "must be removed from DefaultArguments."
        )

    def test_job_command_name_glueetl(self, template):
        """Job command type must be glueetl (Spark, not Python shell)."""
        job = _find_glue_job(template)
        cmd = job["Properties"]["Command"]
        assert cmd["Name"] == "glueetl"

    def test_job_max_concurrent_runs_1(self, template):
        """max_concurrent_runs must be 1 to prevent overlapping daily runs."""
        job = _find_glue_job(template)
        exec_prop = job["Properties"].get("ExecutionProperty", {})
        assert exec_prop.get("MaxConcurrentRuns") == 1


# ── EventBridge Scheduler schedule ───────────────────────────────────────────


class TestScheduler:
    """EventBridge Scheduler replaced Glue CfnTrigger (Warning 1 fix).

    ``State`` = "ENABLED" / "DISABLED" updates in place on every deploy.
    ``StartOnCreation`` on a Glue trigger only acted at resource creation;
    toggling it in a CDK update was a no-op.
    """

    def test_schedule_exists(self, template):
        """An AWS::Scheduler::Schedule must exist for the retention job."""
        _find_scheduler_schedule(template)

    def test_schedule_name(self, template):
        """Schedule name must be cms-{stage}-fwe-lake-retention-daily."""
        s = _find_scheduler_schedule(template)
        assert s["Properties"]["Name"] == f"cms-{_STAGE}-fwe-lake-retention-daily"

    def test_schedule_expression_daily_cron(self, template):
        """Schedule expression must be a daily cron at 02:00 UTC."""
        s = _find_scheduler_schedule(template)
        expr = s["Properties"]["ScheduleExpression"]
        assert "cron" in expr.lower() and "0 2" in expr, (
            f"Expected daily cron at 02:00; got {expr!r}"
        )

    def test_schedule_timezone_utc(self, template):
        """ScheduleExpressionTimezone must be UTC."""
        s = _find_scheduler_schedule(template)
        assert s["Properties"].get("ScheduleExpressionTimezone") == "UTC"

    def test_schedule_target_arn_glue_sdk(self, template):
        """Target ARN must be the universal glue:startJobRun SDK integration."""
        s = _find_scheduler_schedule(template)
        target = s["Properties"]["Target"]
        assert target["Arn"] == "arn:aws:scheduler:::aws-sdk:glue:startJobRun", (
            f"Unexpected scheduler target ARN: {target['Arn']!r}"
        )

    def test_schedule_target_input_job_name(self, template):
        """Target Input must reference the correct Glue job name."""
        s = _find_scheduler_schedule(template)
        target_input = s["Properties"]["Target"]["Input"]
        payload = json.loads(target_input)
        assert payload.get("JobName") == f"cms-{_STAGE}-fwe-lake-retention", (
            f"Scheduler target input JobName mismatch: {payload!r}"
        )

    def test_schedule_disabled_without_context(self, template):
        """Without fwe_lake_retention_enabled=true, State must be DISABLED.

        Mutation SCHED-DISABLED: hardcoding ENABLED means the job fires immediately
        on first deploy, running DELETEs before the lake tables exist.
        """
        s = _find_scheduler_schedule(template)
        assert s["Properties"].get("State") == "DISABLED", (
            "Schedule State must be DISABLED when fwe_lake_retention_enabled is absent "
            "from CDK context (default-off, deploy step 1 compatibility)."
        )

    def test_schedule_enabled_with_context_flag(self, template_with_retention_enabled):
        """With fwe_lake_retention_enabled=true, State must be ENABLED.

        Mutation SCHED-ENABLED: State remains DISABLED even with the flag set →
        this test fails.
        """
        s = _find_scheduler_schedule(template_with_retention_enabled)
        assert s["Properties"].get("State") == "ENABLED", (
            "Schedule State must be ENABLED when fwe_lake_retention_enabled=true is set."
        )

    def test_no_glue_trigger_in_template(self, template):
        """There must be NO AWS::Glue::Trigger (replaced by EventBridge Scheduler)."""
        triggers = _resources(template, "AWS::Glue::Trigger")
        retention_triggers = [
            t for t in triggers.values()
            if "retention" in json.dumps(t.get("Properties", {}))
        ]
        assert not retention_triggers, (
            f"Found {len(retention_triggers)} Glue trigger(s) for retention — "
            "Warning 1 fix: Glue trigger replaced by EventBridge Scheduler."
        )

    def test_scheduler_role_has_start_job_run(self, template):
        """The EventBridge Scheduler role must allow glue:StartJobRun."""
        # Find the scheduler role (name contains "sched")
        roles = _resources(template, "AWS::IAM::Role")
        sched_role_id = None
        for lid, role in roles.items():
            rn = role.get("Properties", {}).get("RoleName", "")
            if isinstance(rn, str) and "sched" in rn and "fwe-lake-retention" in rn:
                sched_role_id = lid
                break
        assert sched_role_id is not None, (
            "No EventBridge Scheduler role with 'sched' in name found"
        )
        stmts = _get_all_role_policy_statements(template, sched_role_id)
        start_stmts = [s for s in stmts if "glue:StartJobRun" in _stmt_actions(s)]
        assert start_stmts, "Scheduler role must allow glue:StartJobRun"
        # Must be scoped to the specific job, not "*"
        resources_str = json.dumps(_stmt_resources(start_stmts[0]))
        assert "retention" in resources_str, (
            f"glue:StartJobRun must be scoped to the retention job; got {resources_str!r}"
        )


# ── IAM role ──────────────────────────────────────────────────────────────────


class TestJobRole:
    def test_role_exists(self, template):
        """Retention job role must exist with region suffix in its name."""
        _find_iam_role(template, "fwe-lake-retention")

    def test_role_name_region_suffixed(self, template):
        """Role name must include the region for cross-region-namespace safety."""
        role = _find_iam_role(template, "fwe-lake-retention-us")
        rn = role["Properties"]["RoleName"]
        assert _REGION in rn, (
            f"Role name {rn!r} must include region {_REGION!r} "
            "(cross-region-namespace.md: IAM role names are account-scoped)."
        )

    def test_role_name_fits_at_longest_region(self):
        """Role name at the longest region must be ≤ 64 chars (IAM limit)."""
        from stacks.fwe_lake_retention import _role_name
        name = _role_name(_STAGE, _LONGEST_REGION)
        assert len(name) <= 64, (
            f"Role name too long at {_LONGEST_REGION!r}: {name!r} ({len(name)} chars)"
        )

    def test_scheduler_role_name_fits_at_longest_region(self):
        """Scheduler role name at the longest region must be ≤ 64 chars."""
        from stacks.fwe_lake_retention import _scheduler_role_name
        name = _scheduler_role_name(_STAGE, _LONGEST_REGION)
        assert len(name) <= 64, (
            f"Scheduler role name too long at {_LONGEST_REGION!r}: {name!r} ({len(name)} chars)"
        )

    def test_role_assumed_by_glue(self, template):
        """The job role must be assumable by glue.amazonaws.com."""
        role = _find_iam_role(template, "fwe-lake-retention-us")
        trust = json.dumps(role["Properties"]["AssumeRolePolicyDocument"])
        assert "glue.amazonaws.com" in trust

    def test_role_has_no_glue_service_managed_policy(self, template):
        """The retention job role must NOT have AWSGlueServiceRole.

        Mutation NO-MANAGED-POLICY: re-adding AWSGlueServiceRole re-introduces
        glue:*, cloudwatch:PutMetricData on "*", and s3:ListBucket on "*",
        defeating the namespace condition and the prefix-scoped ListBucket.
        Review G3-C1 Warning 4 fix.
        """
        role = _find_iam_role(template, "fwe-lake-retention-us")
        policies = role["Properties"].get("ManagedPolicyArns", [])
        policy_str = json.dumps(policies)
        assert "AWSGlueServiceRole" not in policy_str, (
            "Retention job role must NOT have AWSGlueServiceRole — it grants "
            "glue:* and cloudwatch:PutMetricData on '*', defeating spec § C "
            "and the namespace condition. Review G3-C1 Warning 4."
        )

    def test_role_has_explicit_log_permissions(self, template):
        """The job role must have explicit CloudWatch Logs permissions on /aws-glue/jobs/*.

        Replaces the AWSGlueServiceRole log grant with a scoped statement.
        """
        logical_id = _find_role_logical_id(template, "fwe-lake-retention-us")
        stmts = _get_all_role_policy_statements(template, logical_id)
        log_stmts = [
            s for s in stmts
            if "logs:CreateLogGroup" in _stmt_actions(s)
        ]
        assert log_stmts, "No CloudWatch Logs statement on the job role"
        actions = _stmt_actions(log_stmts[0])
        assert {"logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"}.issubset(actions), (
            f"Logs statement must include CreateLogGroup, CreateLogStream, PutLogEvents; got {actions!r}"
        )
        # Resources must include /aws-glue/jobs/
        resources = json.dumps(_stmt_resources(log_stmts[0]))
        assert "/aws-glue/jobs/" in resources, (
            f"Logs resources must be scoped to /aws-glue/jobs/*; got {resources!r}"
        )

    def _get_policy_stmts(self, template: dict) -> list:
        """Return all IAM policy statements linked to the retention job role."""
        logical_id = _find_role_logical_id(template, "fwe-lake-retention-us")
        return _get_all_role_policy_statements(template, logical_id)

    def test_role_s3_object_actions_set(self, template):
        """S3 object access must include exactly GetObject, PutObject, DeleteObject."""
        stmts = self._get_policy_stmts(template)
        s3_object_stmts = [
            s for s in stmts
            if "s3:GetObject" in _stmt_actions(s)
        ]
        assert s3_object_stmts, "No S3 GetObject statement found in role policies"
        actions = _stmt_actions(s3_object_stmts[0])
        assert actions == {"s3:GetObject", "s3:PutObject", "s3:DeleteObject"}, (
            f"S3 object access actions mismatch: {actions!r}"
        )

    def test_role_s3_actions_scoped_to_table_prefixes(self, template):
        """S3 object access resources must be per-prefix, not bucket-wide.

        Mutation M-R4: using f"{bucket_arn}/*" (all objects) instead of per-prefix
        ARNs lets the retention job read/write any object in the lake bucket.
        """
        stmts = self._get_policy_stmts(template)
        s3_object_stmts = [
            s for s in stmts
            if "s3:GetObject" in _stmt_actions(s)
        ]
        assert s3_object_stmts
        resources = json.dumps(_stmt_resources(s3_object_stmts[0]))
        for prefix in ("signal_samples", "location_samples", "errors", "selftest"):
            assert prefix in resources, (
                f"Expected prefix {prefix!r} in S3 resources; got {resources!r}"
            )

    def test_role_cloudwatch_actions_set(self, template):
        """CloudWatch inline policy must have exactly PutMetricData."""
        stmts = self._get_policy_stmts(template)
        cw_stmts = [
            s for s in stmts
            if "cloudwatch:PutMetricData" in _stmt_actions(s)
        ]
        assert cw_stmts, "No cloudwatch:PutMetricData statement in role policies"
        actions = _stmt_actions(cw_stmts[0])
        assert actions == {"cloudwatch:PutMetricData"}, (
            f"CloudWatch actions mismatch: {actions!r}"
        )

    def test_role_cloudwatch_namespace_condition(self, template):
        """cloudwatch:PutMetricData must have cloudwatch:namespace condition.

        Mutation M-R2: without the condition, the job can emit metrics under
        ANY namespace, spoofing other services' metrics.
        """
        stmts = self._get_policy_stmts(template)
        cw_stmts = [
            s for s in stmts
            if "cloudwatch:PutMetricData" in _stmt_actions(s)
        ]
        assert cw_stmts
        conditions = cw_stmts[0].get("Condition", {})
        assert "StringEquals" in conditions, (
            f"Expected StringEquals condition on CloudWatch statement; got {conditions!r}"
        )
        str_eq = conditions["StringEquals"]
        assert "cloudwatch:namespace" in str_eq, (
            f"Expected cloudwatch:namespace key in StringEquals; got {str_eq!r}"
        )
        ns_val = json.dumps(str_eq["cloudwatch:namespace"])
        assert _STAGE in ns_val, (
            f"cloudwatch:namespace condition value should include the stage {_STAGE!r}"
        )
        # Must include the job namespace AND "Glue" (for --enable-metrics)
        assert "fwe-lake" in ns_val or "fwe_lake" in ns_val, (
            f"cloudwatch:namespace must include the job namespace (fwe-lake); got {ns_val!r}"
        )
        assert "Glue" in ns_val, (
            f"cloudwatch:namespace must include 'Glue' for --enable-metrics; got {ns_val!r}"
        )

    def test_role_glue_actions_set(self, template):
        """Inline Glue data-plane actions must be scoped to the lake database."""
        stmts = self._get_policy_stmts(template)
        glue_stmts = [
            s for s in stmts
            if "glue:GetTable" in _stmt_actions(s)
        ]
        assert glue_stmts, "No glue:GetTable statement in role policies"
        resources = json.dumps(_stmt_resources(glue_stmts[0]))
        assert "fwe_lake" in resources, (
            f"Glue resources must include the lake database (fwe_lake); got {resources!r}"
        )

    def test_role_glue_includes_selftest_table(self, template):
        """The job role must cover selftest_retention (for T3.2 live checks)."""
        stmts = self._get_policy_stmts(template)
        glue_stmts = [
            s for s in stmts
            if "glue:GetTable" in _stmt_actions(s)
        ]
        assert glue_stmts
        resources = json.dumps(_stmt_resources(glue_stmts[0]))
        assert "selftest_retention" in resources, (
            f"selftest_retention table must be in Glue resources (T3.2); got {resources!r}"
        )


# ── Alarms ────────────────────────────────────────────────────────────────────


class TestAlarms:
    def _find_cw_alarms(self, template: dict) -> list[dict]:
        return list(_resources(template, "AWS::CloudWatch::Alarm").values())

    def test_failed_runs_alarm_exists(self, template):
        """A failed-runs CloudWatch alarm must exist."""
        alarms = self._find_cw_alarms(template)
        failed = [
            a for a in alarms
            if "failed-runs" in str(a.get("Properties", {}).get("AlarmName", ""))
        ]
        assert failed, "No failed-runs alarm found in template"

    def test_missing_run_alarm_exists(self, template):
        """A missing-run CloudWatch alarm must exist."""
        alarms = self._find_cw_alarms(template)
        missing = [
            a for a in alarms
            if "missing-run" in str(a.get("Properties", {}).get("AlarmName", ""))
        ]
        assert missing, "No missing-run alarm found in template"

    def test_alarm_actions_non_empty(self, template):
        """Both alarms must have non-empty AlarmActions (pointing to the SNS topic).

        Mutation M-R1: removing add_alarm_action() leaves AlarmActions empty,
        so failures and missed runs produce no notification.
        Note: missing-run alarm actions are gated on retention_enabled; this test
        uses template_with_retention_enabled for the missing-run alarm.
        """
        alarms = self._find_cw_alarms(template)
        # failed-runs alarm always has actions
        for alarm in alarms:
            props = alarm.get("Properties", {})
            alarm_name = str(props.get("AlarmName", "?"))
            if "retention" not in alarm_name:
                continue
            if "failed-runs" in alarm_name:
                actions = props.get("AlarmActions", [])
                assert actions, (
                    f"Alarm {alarm_name!r} has no AlarmActions — notifications will be lost. "
                    "Mutation M-R1: add_alarm_action(SnsAction(topic)) must remain."
                )

    def test_alarm_actions_non_empty_with_enabled_flag(self, template_with_retention_enabled):
        """With retention_enabled=true, the missing-run alarm must also have actions."""
        alarms = list(
            _resources(template_with_retention_enabled, "AWS::CloudWatch::Alarm").values()
        )
        for alarm in alarms:
            props = alarm.get("Properties", {})
            alarm_name = str(props.get("AlarmName", "?"))
            if "retention" not in alarm_name:
                continue
            actions = props.get("AlarmActions", [])
            assert actions, (
                f"Alarm {alarm_name!r} has no AlarmActions with retention_enabled=true."
            )

    def test_missing_run_alarm_actions_gated_on_enabled_flag(self, template):
        """Without retention_enabled=true, missing-run alarm actions must be empty.

        Review G3-C1 Suggestion: when the schedule is DISABLED (deploy step 1),
        the missing-run alarm would fire after 52 h if actions were always present.
        """
        alarms = self._find_cw_alarms(template)
        missing = [
            a for a in alarms
            if "missing-run" in str(a.get("Properties", {}).get("AlarmName", ""))
        ]
        assert missing
        actions = missing[0]["Properties"].get("AlarmActions", [])
        assert not actions, (
            f"missing-run alarm must have no AlarmActions when retention_enabled is absent; "
            f"got {actions!r}."
        )

    def test_missing_run_alarm_treat_missing_data_breaching(self, template):
        """Missing-run alarm treat_missing_data must be BREACHING.

        Mutation M-R6: changing to NOT_BREACHING means a silent job crash (no metric
        emitted) is not flagged, defeating the whole purpose of the alarm.
        """
        alarms = self._find_cw_alarms(template)
        missing = [
            a for a in alarms
            if "missing-run" in str(a.get("Properties", {}).get("AlarmName", ""))
        ]
        assert missing
        treat_missing = missing[0]["Properties"].get("TreatMissingData")
        assert treat_missing == "breaching", (
            f"missing-run alarm TreatMissingData must be 'breaching', got {treat_missing!r}. "
            "Mutation M-R6: BREACHING means absent metric = alarm, detecting a silent crash."
        )

    def test_failed_runs_alarm_treat_missing_data_not_breaching(self, template):
        """Failed-runs alarm treat_missing_data must be NOT_BREACHING (no failure = OK)."""
        alarms = self._find_cw_alarms(template)
        failed = [
            a for a in alarms
            if "failed-runs" in str(a.get("Properties", {}).get("AlarmName", ""))
        ]
        assert failed
        treat_missing = failed[0]["Properties"].get("TreatMissingData")
        assert treat_missing == "notBreaching", (
            f"failed-runs alarm TreatMissingData must be 'notBreaching'; got {treat_missing!r}"
        )

    def test_failed_runs_alarm_namespace_aws_events(self, template):
        """Failed-runs alarm must watch AWS/Events:MatchedEvents (ADP pattern)."""
        alarms = self._find_cw_alarms(template)
        failed = [
            a for a in alarms
            if "failed-runs" in str(a.get("Properties", {}).get("AlarmName", ""))
        ]
        assert failed
        props = failed[0]["Properties"]
        ns = props.get("Namespace")
        metric_name = props.get("MetricName")
        assert ns == "AWS/Events", f"Expected namespace AWS/Events; got {ns!r}"
        assert metric_name == "MatchedEvents", f"Expected MatchedEvents; got {metric_name!r}"

    def test_missing_run_alarm_namespace_fwe_retention(self, template):
        """Missing-run alarm must watch the job's own RunSucceeded metric."""
        alarms = self._find_cw_alarms(template)
        missing = [
            a for a in alarms
            if "missing-run" in str(a.get("Properties", {}).get("AlarmName", ""))
        ]
        assert missing
        props = missing[0]["Properties"]
        ns = props.get("Namespace")
        metric_name = props.get("MetricName")
        assert "fwe-lake" in str(ns) or "fwe_lake" in str(ns), (
            f"Missing-run alarm namespace should reference fwe-lake, got {ns!r}"
        )
        assert metric_name == "RunSucceeded", (
            f"Missing-run metric must be RunSucceeded; got {metric_name!r}"
        )

    def test_missing_run_alarm_namespace_matches_job_arg(self, template):
        """Mutation ALARM-NS: alarm namespace must equal the job's --metric-namespace arg.

        If the namespace drifts (e.g. "cms/staging/fwe-lake" instead of
        "cms/staging/fwe-lake/retention"), the alarm watches a metric that never arrives.
        The retention job emits RunSucceeded under ``--metric-namespace``.
        """
        job = _find_glue_job(template)
        job_namespace = job["Properties"]["DefaultArguments"]["--metric-namespace"]
        alarms = list(_resources(template, "AWS::CloudWatch::Alarm").values())
        missing = [
            a for a in alarms
            if "missing-run" in str(a.get("Properties", {}).get("AlarmName", ""))
        ]
        assert missing
        alarm_namespace = missing[0]["Properties"].get("Namespace")
        assert alarm_namespace == job_namespace, (
            f"Alarm namespace {alarm_namespace!r} != job --metric-namespace {job_namespace!r}. "
            "Mutation ALARM-NS: drift between these two leaves the alarm watching a dead metric."
        )

    def test_missing_run_alarm_dimensions_exact(self, template):
        """Mutation ALARM-DIM: alarm dimensions must be exactly {Stage: stage}.

        The retention job emits RunSucceeded with dimension {Stage: stage} only.
        Adding extra dimensions (e.g. DryRun=false) means the alarm watches a
        metric that never arrives under those exact dimensions.
        """
        alarms = list(_resources(template, "AWS::CloudWatch::Alarm").values())
        missing = [
            a for a in alarms
            if "missing-run" in str(a.get("Properties", {}).get("AlarmName", ""))
        ]
        assert missing
        dimensions = missing[0]["Properties"].get("Dimensions", [])
        assert len(dimensions) == 1, (
            f"Expected exactly 1 dimension {{Stage: {_STAGE!r}}}; got {dimensions!r}. "
            "Mutation ALARM-DIM: extra dimensions (e.g. DryRun=false) mean the alarm "
            "watches a metric the job never emits."
        )
        assert dimensions[0]["Name"] == "Stage", (
            f"Dimension name must be 'Stage'; got {dimensions[0]['Name']!r}"
        )
        assert dimensions[0]["Value"] == _STAGE, (
            f"Dimension value must be {_STAGE!r}; got {dimensions[0]['Value']!r}"
        )

    def test_failed_rule_states_exact(self, template):
        """Mutation RULE-STATES: EventBridge rule must match exactly FAILED, TIMEOUT, ERROR.

        Dropping TIMEOUT means a job that times out is never alarmed.
        """
        rules = _resources(template, "AWS::Events::Rule")
        for rule in rules.values():
            ep = rule.get("Properties", {}).get("EventPattern", {})
            if isinstance(ep, str):
                ep = json.loads(ep)
            if ep.get("source") == ["aws.glue"] and "Glue Job State Change" in str(ep):
                states = ep.get("detail", {}).get("state", [])
                assert sorted(states) == sorted(["FAILED", "TIMEOUT", "ERROR"]), (
                    f"Expected states {{FAILED, TIMEOUT, ERROR}} exactly; got {states!r}. "
                    "Mutation RULE-STATES: missing TIMEOUT means a timed-out job is never alarmed."
                )
                return
        pytest.fail("No Glue Job State Change rule found for RULE-STATES check")


# ── SNS topic ─────────────────────────────────────────────────────────────────


class TestSnsTopic:
    def test_topic_exists(self, template):
        _find_sns_topic(template)

    def test_topic_name(self, template):
        topic = _find_sns_topic(template)
        name = topic["Properties"].get("TopicName", "")
        assert name == f"cms-{_STAGE}-fwe-lake-alarms", (
            f"SNS topic name mismatch: {name!r}"
        )

    def test_topic_has_kms_master_key(self, template):
        """The alarm topic must be encrypted with a CMK (not alias/aws/sns)."""
        topic = _find_sns_topic(template)
        km_key = topic["Properties"].get("KmsMasterKeyId")
        assert km_key is not None, (
            "SNS topic must have a KmsMasterKeyId set (CMK, not alias/aws/sns)"
        )

    def test_topic_uses_alarm_key_not_data_key(self, template):
        """The alarm topic must use the alarm key, not the lake data key.

        Critical 1 fix: sharing the data key caused a CloudFormation cycle.
        There must be exactly 2 KMS keys (data key + alarm key).
        """
        keys = _resources(template, "AWS::KMS::Key")
        assert len(keys) == 2, (
            f"Expected exactly 2 KMS keys (data key + alarm key); found {len(keys)}."
        )

    def test_topic_has_email_subscription(self, template):
        """An email subscription resource must exist for the alarm topic."""
        subs = _resources(template, "AWS::SNS::Subscription")
        email_subs = [
            s for s in subs.values()
            if s.get("Properties", {}).get("Protocol") == "email"
        ]
        assert email_subs, "No email subscription found for the alarm topic"
        endpoint = email_subs[0]["Properties"].get("Endpoint", "")
        assert endpoint == _ALARM_EMAIL, (
            f"Email subscription endpoint mismatch: {endpoint!r} != {_ALARM_EMAIL!r}"
        )

    def test_synth_fails_without_email_context(self):
        """Synth must raise ValueError when fwe_lake_alarm_email context is absent."""
        try:
            import aws_cdk as cdk
            from aws_cdk import App, Environment
            from stacks.fwe_lake_stack import FweLakeStack
            from aspects.bucket_retain_aspect import BucketRetainAspect
        except ImportError as exc:
            pytest.skip(f"aws_cdk unavailable: {exc}")

        app = App()
        with pytest.raises(ValueError, match="fwe_lake_alarm_email"):
            FweLakeStack(
                app,
                "cms-staging-fwe-lake",
                stage="staging",
                env=Environment(account=_ACCOUNT, region=_REGION),
            )

    def test_synth_fails_if_retention_days_below_floor(self):
        """Synth must raise ValueError when fwe_lake.yaml retention_days < 30.

        F22.1-W1 synth check: a low config value must not be baked into
        DefaultArguments (where it would override the job's own floor guard).
        Mutation: remove the ``if retention_days < 30: raise`` block → no ValueError
        → test fails.
        """
        try:
            from aws_cdk import App, Environment, Stack, aws_kms as kms, aws_s3 as s3
            from stacks.fwe_lake_retention import FweLakeRetention
        except ImportError as exc:
            pytest.skip(f"aws_cdk unavailable: {exc}")

        app = App(context={"fwe_lake_alarm_email": _ALARM_EMAIL})

        class _MinStack(Stack):
            def __init__(self_, scope_, id_, **kwargs):
                super().__init__(scope_, id_, **kwargs)
                lake_key = kms.Key(self_, "LakeKey", enable_key_rotation=True)
                lake_bucket = s3.Bucket(self_, "LakeBucket")
                # retention_days=29 is below the 30-day floor.
                FweLakeRetention(
                    self_,
                    "LakeRetention",
                    stage=_STAGE,
                    bucket=lake_bucket,
                    key=lake_key,
                    database_name=f"cms_{_STAGE}_fwe_lake",
                    settings={"retention_days": 29},
                )

        with pytest.raises(ValueError, match="30"):
            _MinStack(
                app,
                f"cms-{_STAGE}-fwe-lake-floor-test",
                env=Environment(account=_ACCOUNT, region=_REGION),
            )

    def test_synth_succeeds_at_retention_floor(self):
        """Synth must NOT raise when fwe_lake.yaml retention_days == 30 (the floor).

        Mutation MS2: ``<`` changed to ``<=`` in the floor guard refuses 30 →
        this test fails (ValueError raised when it should not be).
        """
        try:
            from aws_cdk import App, Environment, Stack, aws_kms as kms, aws_s3 as s3
            from stacks.fwe_lake_retention import FweLakeRetention
        except ImportError as exc:
            pytest.skip(f"aws_cdk unavailable: {exc}")

        app = App(context={"fwe_lake_alarm_email": _ALARM_EMAIL})

        class _MinStack(Stack):
            def __init__(self_, scope_, id_, **kwargs):
                super().__init__(scope_, id_, **kwargs)
                lake_key = kms.Key(self_, "LakeKey", enable_key_rotation=True)
                lake_bucket = s3.Bucket(self_, "LakeBucket")
                # retention_days=30 is exactly at the floor — must succeed.
                FweLakeRetention(
                    self_,
                    "LakeRetention",
                    stage=_STAGE,
                    bucket=lake_bucket,
                    key=lake_key,
                    database_name=f"cms_{_STAGE}_fwe_lake",
                    settings={"retention_days": 30},
                )

        # Must NOT raise — retention_days=30 is the floor, not below it.
        _MinStack(
            app,
            f"cms-{_STAGE}-fwe-lake-floor-exact-test",
            env=Environment(account=_ACCOUNT, region=_REGION),
        )

    def test_stack_floor_equals_job_floor(self):
        """_RETENTION_FLOOR in the stack must equal _LIVE_TABLE_MIN_RETENTION_DAYS in retention_job.

        Prevents the two guards from drifting silently: the CDK synth check and the
        runtime job check would refuse different values, breaking the invariant that
        "a value accepted by the stack will also be accepted by the job".
        """
        # Both values are read from source with ast: importing ``services...`` from the
        # deployment test run collides with other ``services`` packages on sys.path.
        import ast as _ast
        import pathlib as _pathlib
        _job_src = (_pathlib.Path(_REPO_ROOT) / "services" / "fwe_lake" / "retention"
                    / "retention_job.py").read_text()
        _job_vals = [
            node.value.value for node in _ast.walk(_ast.parse(_job_src))
            if isinstance(node, (_ast.Assign, _ast.AnnAssign))
            and isinstance(getattr(node, "targets", [getattr(node, "target", None)])[0], _ast.Name)
            and getattr(node, "targets", [getattr(node, "target", None)])[0].id == "_LIVE_TABLE_MIN_RETENTION_DAYS"
            and isinstance(node.value, _ast.Constant)
        ]
        assert len(_job_vals) == 1, _job_vals
        _LIVE_TABLE_MIN_RETENTION_DAYS = _job_vals[0]
        _stack_src = (_pathlib.Path(_STACKS) / "fwe_lake_retention.py").read_text()
        _tree = _ast.parse(_stack_src)
        _floor_values = []
        for node in _ast.walk(_tree):
            if (
                isinstance(node, _ast.Assign)
                and len(node.targets) == 1
                and isinstance(node.targets[0], _ast.Name)
                and node.targets[0].id == "_RETENTION_FLOOR"
                and isinstance(node.value, _ast.Constant)
            ):
                _floor_values.append(node.value.value)
        assert _floor_values, (
            "_RETENTION_FLOOR constant not found in stacks/fwe_lake_retention.py. "
            "Check that the constant name matches."
        )
        stack_floor = _floor_values[0]
        assert stack_floor == _LIVE_TABLE_MIN_RETENTION_DAYS, (
            f"Stack _RETENTION_FLOOR ({stack_floor}) != "
            f"retention_job._LIVE_TABLE_MIN_RETENTION_DAYS "
            f"({_LIVE_TABLE_MIN_RETENTION_DAYS}). "
            "These two floors must be kept in sync: a value accepted by the CDK synth "
            "must also be accepted by the runtime job."
        )


# ── Alarm KMS key ─────────────────────────────────────────────────────────────


class TestAlarmKey:
    """The alarm key is separate from the data key (Critical 1 and Critical 3 fix).

    Critical 1: sharing the data key caused a CloudFormation cycle
    (key policy ↔ topic ARN).
    Critical 3: cloudwatch.amazonaws.com (not sns.amazonaws.com) is the
    KMS caller when CloudWatch publishes to an encrypted SNS topic.
    """

    def _find_alarm_key(self, template: dict) -> dict:
        """Find the alarm KMS key by identifying which key the alarm topic references."""
        keys = _resources(template, "AWS::KMS::Key")
        # The alarm key is the one AlarmTopic's KmsMasterKeyId points at
        topic = _find_sns_topic(template)
        km_key_ref = topic["Properties"].get("KmsMasterKeyId", {})
        # km_key_ref is {"Fn::GetAtt": ["AlarmKeyXXX", "Arn"]}
        if isinstance(km_key_ref, dict) and "Fn::GetAtt" in km_key_ref:
            alarm_key_id = km_key_ref["Fn::GetAtt"][0]
            if alarm_key_id in keys:
                return keys[alarm_key_id]
        # Fallback: search by description containing "alarm"
        # (Both keys may contain "alarm" in description; prefer the one the topic uses)
        alarm_keys = [
            k for k in keys.values()
            if "alarm topic" in k.get("Properties", {}).get("Description", "").lower()
        ]
        if alarm_keys:
            return alarm_keys[0]
        pytest.fail("No alarm KMS key found in template (topic does not reference a known key)")

    def _find_data_key(self, template: dict) -> dict:
        """Find the lake data key (not the alarm key)."""
        keys = _resources(template, "AWS::KMS::Key")
        # The alarm key is the one the topic references; the data key is the other one
        topic = _find_sns_topic(template)
        km_key_ref = topic["Properties"].get("KmsMasterKeyId", {})
        alarm_key_id = None
        if isinstance(km_key_ref, dict) and "Fn::GetAtt" in km_key_ref:
            alarm_key_id = km_key_ref["Fn::GetAtt"][0]
        for lid, k in keys.items():
            if lid != alarm_key_id:
                return k
        pytest.fail("Could not find data key (only one key found?)")

    def test_alarm_key_exists(self, template):
        """A separate alarm key must exist for the SNS topic."""
        self._find_alarm_key(template)

    def test_alarm_key_has_cloudwatch_statement(self, template):
        """The alarm key must have a cloudwatch.amazonaws.com KMS grant.

        Critical 3 fix: CloudWatch is the KMS caller (not sns.amazonaws.com)
        when it publishes to an encrypted SNS topic.
        Reference: https://docs.aws.amazon.com/sns/latest/dg/sns-key-management.html
        """
        alarm_key = self._find_alarm_key(template)
        stmts = alarm_key["Properties"]["KeyPolicy"].get("Statement", [])
        cw_stmts = [
            s for s in stmts
            if "cloudwatch.amazonaws.com" in json.dumps(s.get("Principal", {}))
        ]
        assert cw_stmts, (
            "Alarm key policy must have a cloudwatch.amazonaws.com statement. "
            "Critical 3 fix: CloudWatch is the KMS caller for encrypted SNS topics."
        )

    def test_alarm_key_cloudwatch_statement_principal(self, template):
        """The alarm key's CloudWatch statement must have exactly cloudwatch.amazonaws.com.

        Mutation M-R5: widening to AnyPrincipal() lets any entity use the alarm key,
        breaking the blast-radius envelope.
        """
        alarm_key = self._find_alarm_key(template)
        stmts = alarm_key["Properties"]["KeyPolicy"].get("Statement", [])
        cw_stmts = [
            s for s in stmts
            if "cloudwatch.amazonaws.com" in json.dumps(s.get("Principal", {}))
        ]
        assert cw_stmts
        principal_str = json.dumps(cw_stmts[0].get("Principal", {}))
        assert "cloudwatch.amazonaws.com" in principal_str
        assert '"AWS": "*"' not in principal_str, (
            "Alarm key CloudWatch statement must NOT use AnyPrincipal (wildcard)."
        )

    def test_alarm_key_cloudwatch_statement_actions(self, template):
        """Alarm key CloudWatch statement must have GenerateDataKey* and Decrypt."""
        alarm_key = self._find_alarm_key(template)
        stmts = alarm_key["Properties"]["KeyPolicy"].get("Statement", [])
        cw_stmts = [
            s for s in stmts
            if "cloudwatch.amazonaws.com" in json.dumps(s.get("Principal", {}))
        ]
        assert cw_stmts
        actions = _stmt_actions(cw_stmts[0])
        assert "kms:Decrypt" in actions or any("Decrypt" in a for a in actions), (
            "Alarm key CloudWatch statement must include kms:Decrypt"
        )
        assert any("GenerateDataKey" in a for a in actions), (
            "Alarm key CloudWatch statement must include kms:GenerateDataKey*"
        )
        assert "kms:*" not in actions, (
            "Alarm key CloudWatch statement must NOT use kms:* (over-privileged)"
        )

    def test_alarm_key_cloudwatch_statement_has_source_account_condition(self, template):
        """Alarm key CloudWatch statement must have aws:SourceAccount condition."""
        alarm_key = self._find_alarm_key(template)
        stmts = alarm_key["Properties"]["KeyPolicy"].get("Statement", [])
        cw_stmts = [
            s for s in stmts
            if "cloudwatch.amazonaws.com" in json.dumps(s.get("Principal", {}))
        ]
        assert cw_stmts
        conditions = cw_stmts[0].get("Condition", {})
        str_eq = conditions.get("StringEquals", {})
        assert any("aws:SourceAccount" in k for k in str_eq), (
            f"Expected aws:SourceAccount in StringEquals condition; got {str_eq!r}"
        )

    def test_data_key_has_no_sns_statement(self, template):
        """The lake data key must NOT have an sns.amazonaws.com statement.

        Critical 1 fix: the previous SNS statement on the data key caused a
        CloudFormation cycle (key policy ↔ topic ARN).
        The alarm key now handles topic encryption; the data key serves only
        the job role and account root.
        """
        data_key = self._find_data_key(template)
        stmts = data_key["Properties"]["KeyPolicy"].get("Statement", [])
        sns_stmts = [
            s for s in stmts
            if "sns.amazonaws.com" in json.dumps(s.get("Principal", {}))
        ]
        assert not sns_stmts, (
            "The lake data key must NOT have an sns.amazonaws.com statement. "
            "The alarm topic now uses its own alarm key."
        )


# ── EventBridge rule ──────────────────────────────────────────────────────────


class TestEventBridgeRule:
    def test_failed_rule_exists(self, template):
        rules = _resources(template, "AWS::Events::Rule")
        retention_rules = [
            r for r in rules.values()
            if "retention" in json.dumps(r.get("Properties", {}))
        ]
        assert retention_rules, "No retention EventBridge rule found"

    def test_failed_rule_matches_glue_state_change(self, template):
        """The rule must match aws.glue Glue Job State Change events."""
        rules = _resources(template, "AWS::Events::Rule")
        for rule in rules.values():
            ep = rule.get("Properties", {}).get("EventPattern", {})
            if isinstance(ep, str):
                ep = json.loads(ep)
            if ep.get("source") == ["aws.glue"] and "Glue Job State Change" in str(ep):
                detail = ep.get("detail", {})
                states = detail.get("state", [])
                assert "FAILED" in states, f"FAILED state missing from rule: {states!r}"
                return
        pytest.fail("No EventBridge rule matching aws.glue Glue Job State Change found")

    def test_failed_rule_has_sns_target(self, template):
        """The EventBridge rule must have the SNS topic as a target.

        Without a target, AWS/Events:MatchedEvents metric is not emitted
        (observed in ADP, 2026-11-12; see cms_ingest_stack.py comment).
        """
        rules = _resources(template, "AWS::Events::Rule")
        for rule in rules.values():
            ep = rule.get("Properties", {}).get("EventPattern", {})
            if isinstance(ep, str):
                ep = json.loads(ep)
            if ep.get("source") == ["aws.glue"] and "Glue Job State Change" in str(ep):
                targets = rule.get("Properties", {}).get("Targets", [])
                assert targets, (
                    "EventBridge rule has no targets; AWS/Events:MatchedEvents "
                    "metric requires at least one target to be emitted."
                )
                return
        pytest.fail("No Glue Job State Change rule found to check targets")


# ── CDK↔job argument agreement ───────────────────────────────────────────────


class TestDefaultArguments:
    """Warning 5 fix: the synthesized DefaultArguments must be accepted by _resolve_args.

    Before the fix, --stage accepted only 'staging' | 'prod' but app.py and the
    Makefile default DEPLOYMENT_STAGE to 'dev'.  The job would fail every dev run
    with "invalid choice: 'dev'".

    After the fix, --stage accepts any ^[a-z][a-z0-9-]*$ value.
    """

    def _get_job_argv(self, template: dict, stage_override: str | None = None) -> list[str]:
        """Build an argv list from the template's Glue DefaultArguments.

        CDK token values (Ref, GetAtt) are replaced with valid placeholder
        strings so _resolve_args can validate arg names and format constraints.
        """
        job = _find_glue_job(template)
        args_dict = job["Properties"]["DefaultArguments"]
        # Glue-system args that _resolve_args ignores (not part of the job's argparse)
        _SYSTEM_ARGS = {"--datalake-formats", "--enable-metrics", "--job-language"}
        # Placeholder values for CDK tokens (bucket/database are tokens at synth time)
        _PLACEHOLDERS = {
            "--lake-bucket": f"cms-{_STAGE}-fwe-lake-us-west-2-123456789012",
            "--database": f"cms_{_STAGE}_fwe_lake",
        }
        argv = []
        for k, v in args_dict.items():
            if k.startswith("--") and k not in _SYSTEM_ARGS:
                # Use placeholder if the value is a CDK token (dict) or non-string
                if isinstance(v, dict) or not isinstance(v, str):
                    val = _PLACEHOLDERS.get(k, str(v))
                else:
                    val = v
                if stage_override and k == "--stage":
                    val = stage_override
                argv.extend([k, val])
        return argv

    def test_synthesized_args_valid_for_staging(self, template):
        """The synthesized DefaultArguments must be accepted by _resolve_args for staging."""
        sys.path.insert(0, str(_REPO_ROOT / "services" / "fwe_lake" / "retention"))
        from retention_job import _resolve_args
        argv = self._get_job_argv(template)
        parsed = _resolve_args(argv)
        assert parsed.stage == _STAGE

    def test_synthesized_args_valid_for_dev(self, template):
        """The synthesized DefaultArguments must be accepted for stage='dev'.

        Warning 5 fix: --stage must accept any ^[a-z][a-z0-9-]*$ value,
        including 'dev' (the DEPLOYMENT_STAGE default in app.py and Makefile).
        """
        sys.path.insert(0, str(_REPO_ROOT / "services" / "fwe_lake" / "retention"))
        from retention_job import _resolve_args
        argv = self._get_job_argv(template, stage_override="dev")
        parsed = _resolve_args(argv)
        assert parsed.stage == "dev"


# ===========================================================================
# F8.1 — Exact-set IAM statement tests (review-g3-cycle2.md Critical)
# ===========================================================================
# For the two roles owned by the retention construct (job and Scheduler) every
# inline policy statement is compared against a literal table of
# (Sid / stable-key, sorted Actions, sorted Resources resolved to strings,
# Condition).  An extra statement, action, or resource fails.
#
# Mutants caught here (review-g3-cycle2.md):
#   JOB-GLUE-EXTRA-ACTION — glue:DeleteTable added to job's GlueCatalogAccess
#   JOB-S3-EXTRA-RES      — <bucket>/* added to job's LakeTableObjectAccess
#   SCHED-ROLE-EXTRA      — glue:DeleteJob added to Scheduler's GlueStartRetentionJob
#
# Token resolution:
#   <BucketArn>           — Fn::GetAtt [lake-bucket-lid, Arn]
#   <KeyArn>              — Fn::GetAtt [lake-key-lid, Arn]
#   ${AWS::Partition}     — Ref: AWS::Partition
#   ${AWS::Xxx}           — any other Ref pseudo-parameter
#
# KMS (§ C): statement LakeKeyAccess allows exactly kms:Decrypt and
#   kms:GenerateDataKey on the lake key (S3 SSE-KMS reads and writes). It replaced
#   key.grant_encrypt_decrypt(), which also granted kms:Encrypt and kms:ReEncrypt*.
# ===========================================================================


# ── Resolver helpers (F8.1) ───────────────────────────────────────────────────

def _f8r_find_lake_bucket_lid(template: dict) -> str:
    """Return the logical ID of the lake S3 bucket (BucketName contains 'fwe-lake')."""
    for lid, res in template["Resources"].items():
        if res["Type"] == "AWS::S3::Bucket":
            bn = res.get("Properties", {}).get("BucketName", "")
            if isinstance(bn, str) and "fwe-lake" in bn:
                return lid
    raise LookupError("Lake S3 bucket not found in template")


def _f8r_find_lake_key_lid(template: dict) -> str:
    """Return the logical ID of the lake KMS data key (via bucket encryption reference)."""
    bucket_lid = _f8r_find_lake_bucket_lid(template)
    enc = template["Resources"][bucket_lid]["Properties"].get("BucketEncryption", {})
    for rule in enc.get("ServerSideEncryptionConfiguration", []):
        km = rule.get("ServerSideEncryptionByDefault", {}).get("KMSMasterKeyID", {})
        if isinstance(km, dict) and "Fn::GetAtt" in km:
            return km["Fn::GetAtt"][0]
    raise LookupError("Lake KMS data key not found via lake-bucket BucketEncryption")


def _f8r_resolve(val, bucket_lid: str, key_lid: str) -> str:
    """Resolve a CloudFormation intrinsic to a stable, human-readable string."""
    if isinstance(val, str):
        return val
    if isinstance(val, dict):
        if "Fn::Join" in val:
            sep, parts = val["Fn::Join"]
            return sep.join(_f8r_resolve(p, bucket_lid, key_lid) for p in parts)
        if "Ref" in val:
            ref = val["Ref"]
            if ref.startswith("AWS::"):
                return "${" + ref + "}"
            return "${Ref:" + ref + "}"
        if "Fn::GetAtt" in val:
            lid, attr = val["Fn::GetAtt"]
            if lid == bucket_lid:
                return "<BucketArn>"
            if lid == key_lid:
                return "<KeyArn>"
            return "${GetAtt:" + lid + "." + attr + "}"
        first_key = next(iter(val))
        return f"<cfn:{first_key}>"
    return str(val)


def _f8r_resource_set(stmt: dict, bucket_lid: str, key_lid: str) -> set:
    r = stmt.get("Resource", [])
    if isinstance(r, (str, dict)):
        r = [r]
    return {_f8r_resolve(x, bucket_lid, key_lid) for x in r}


def _f8r_action_set(stmt: dict) -> set:
    a = stmt.get("Action", [])
    if isinstance(a, str):
        a = [a]
    return set(a)


def _f8r_stmt_key(stmt: dict) -> str:
    """Return the Sid, or '~' + first sorted action for Sid-less statements."""
    sid = stmt.get("Sid")
    if sid:
        return sid
    actions = sorted(_f8r_action_set(stmt))
    return "~" + actions[0] if actions else "~<no-action>"


# ── F8.1: Retention job role exact statements ─────────────────────────────────

class TestJobRoleExactIAMStatements:
    """F8.1: retention job role IAM statements compared as exact sets.

    The job role (name contains 'fwe-lake-retention-us') must have EXACTLY the
    seven statements below.

    Mutation log (review-g3-cycle2.md Critical):

      JOB-GLUE-EXTRA-ACTION: glue:DeleteTable added to GlueCatalogAccess.
        → test_job_exact_GlueCatalogAccess FAIL ✓
          (action set grows from 4 to 5; == assertion fails)

      JOB-S3-EXTRA-RES: <bucket>/* wildcard added to LakeTableObjectAccess.
        → test_job_exact_LakeTableObjectAccess FAIL ✓
          (resource set grows from 4 to 5; == assertion fails)
    """

    def _setup(self, template):
        role_lid = _find_role_logical_id(template, "fwe-lake-retention-us")
        stmts = _get_all_role_policy_statements(template, role_lid)
        bucket_lid = _f8r_find_lake_bucket_lid(template)
        key_lid = _f8r_find_lake_key_lid(template)
        idx = {_f8r_stmt_key(s): s for s in stmts}
        return stmts, bucket_lid, key_lid, idx

    def test_job_exact_statement_count(self, template):
        """Job role must have EXACTLY 7 inline policy statements."""
        stmts, _, _, idx = self._setup(template)
        assert len(stmts) == 7, (
            f"Job role must have exactly 7 statements; got {len(stmts)}. "
            f"Keys: {sorted(idx.keys())}"
        )

    def test_job_exact_statement_keys(self, template):
        """Job role statement keys must match the expected set exactly."""
        _, _, _, idx = self._setup(template)
        expected = {
            "~s3:GetBucket*",   # script asset grant from script_asset.grant_read(job_role)
            "GlueJobLogs",
            "LakeTableObjectAccess",
            "LakeTableListBucket",
            "GlueCatalogAccess",
            "LakeKeyAccess",
            "CloudWatchMetrics",
        }
        assert set(idx.keys()) == expected, (
            f"Job role statement keys mismatch.\n"
            f"  Expected: {sorted(expected)}\n"
            f"  Got:      {sorted(idx.keys())}"
        )

    def test_job_exact_script_asset_grant(self, template):
        """Script asset grant (~s3:GetBucket*): {GetBucket*, GetObject*, List*} on CDK bucket."""
        _, bucket_lid, key_lid, idx = self._setup(template)
        s = idx.get("~s3:GetBucket*")
        assert s is not None, "Script asset grant (~s3:GetBucket*) not found"
        assert _f8r_action_set(s) == {"s3:GetBucket*", "s3:GetObject*", "s3:List*"}, (
            f"Script asset grant actions mismatch: {_f8r_action_set(s)!r}"
        )
        got = _f8r_resource_set(s, bucket_lid, key_lid)
        assert len(got) == 2, (
            f"Script asset grant must have exactly 2 resources (bucket + bucket/*); got {sorted(got)!r}"
        )
        for r in got:
            assert "cdk-hnb659fds-assets" in r, (
                f"Script asset grant must reference CDK bootstrap bucket; got {r!r}"
            )

    def test_job_exact_GlueJobLogs(self, template):
        """GlueJobLogs: {logs:Create*, PutLogEvents} on /aws-glue/jobs/* log group only."""
        _, bucket_lid, key_lid, idx = self._setup(template)
        s = idx.get("GlueJobLogs")
        assert s is not None, "GlueJobLogs statement not found"
        assert _f8r_action_set(s) == {
            "logs:CreateLogGroup", "logs:CreateLogStream", "logs:PutLogEvents"
        }, (
            f"GlueJobLogs actions mismatch: {_f8r_action_set(s)!r}"
        )
        assert _f8r_resource_set(s, bucket_lid, key_lid) == {
            "arn:${AWS::Partition}:logs:us-west-2:123456789012:log-group:/aws-glue/jobs/*"
        }, (
            f"GlueJobLogs resources mismatch: "
            f"{sorted(_f8r_resource_set(s, bucket_lid, key_lid))!r}"
        )

    def test_job_exact_LakeTableObjectAccess(self, template):
        """LakeTableObjectAccess: exactly {Delete/Get/PutObject} on 5 table prefix ARNs.

        JOB-S3-EXTRA-RES caught: <bucket>/* added → resource set grows 5→6 → FAIL ✓.
        """
        _, bucket_lid, key_lid, idx = self._setup(template)
        s = idx.get("LakeTableObjectAccess")
        assert s is not None, "LakeTableObjectAccess statement not found"
        assert _f8r_action_set(s) == {"s3:DeleteObject", "s3:GetObject", "s3:PutObject"}, (
            f"LakeTableObjectAccess actions mismatch: {_f8r_action_set(s)!r}"
        )
        exp_resources = {
            "<BucketArn>/errors/*",
            "<BucketArn>/location_samples/*",
            "<BucketArn>/selftest/*",
            "<BucketArn>/signal_samples/*",
            "<BucketArn>/active_dtc_snapshots/*",
        }
        got = _f8r_resource_set(s, bucket_lid, key_lid)
        assert got == exp_resources, (
            f"LakeTableObjectAccess resources mismatch:\n"
            f"  expected: {sorted(exp_resources)}\n"
            f"  got:      {sorted(got)}\n"
            "JOB-S3-EXTRA-RES: <BucketArn>/* wildcard adds a 5th element → FAIL ✓."
        )

    def test_job_exact_LakeTableListBucket(self, template):
        """LakeTableListBucket: {s3:ListBucket} on <BucketArn> with exact s3:prefix set.

        LIST-PREFIX-STAR caught: '*' added to the prefix list →
        set(prefixes) grows from 10 to 11 elements → == assertion fails ✓.

        The prefix condition must be EXACTLY the 10 values generated from
        _TABLE_PREFIXES: five '<prefix>/*' entries (prefix-and-below access)
        and five '<prefix>' entries (directory listing).  Adding '*' lets the
        job list the entire bucket, defeating the per-table scope.
        """
        _, bucket_lid, key_lid, idx = self._setup(template)
        s = idx.get("LakeTableListBucket")
        assert s is not None, "LakeTableListBucket statement not found"
        assert _f8r_action_set(s) == {"s3:ListBucket"}, (
            f"LakeTableListBucket actions mismatch: {_f8r_action_set(s)!r}"
        )
        assert _f8r_resource_set(s, bucket_lid, key_lid) == {"<BucketArn>"}, (
            f"LakeTableListBucket resources mismatch: "
            f"{_f8r_resource_set(s, bucket_lid, key_lid)!r}"
        )
        cond = s.get("Condition", {})
        assert "StringLike" in cond, (
            f"LakeTableListBucket must have StringLike condition; got {cond!r}"
        )
        prefixes = cond["StringLike"].get("s3:prefix", [])
        # The expected set is exactly: each table prefix with and without trailing /*
        expected_prefixes = {
            "signal_samples/*", "location_samples/*", "errors/*", "selftest/*",
            "signal_samples",   "location_samples",   "errors",   "selftest",
            "active_dtc_snapshots/*", "active_dtc_snapshots",
        }
        assert set(prefixes) == expected_prefixes, (
            f"s3:prefix condition must equal exactly the 8 table-prefix values; "
            f"got {sorted(prefixes)!r}.\n"
            "LIST-PREFIX-STAR: '*' added → 9 elements → == assertion fails ✓."
        )

    def test_job_exact_GlueCatalogAccess(self, template):
        """GlueCatalogAccess: exactly 4 Glue actions on 7 resources (catalog+db+5 tables).

        JOB-GLUE-EXTRA-ACTION caught: glue:DeleteTable added → action set grows 4→5 → FAIL ✓.
        """
        _, bucket_lid, key_lid, idx = self._setup(template)
        s = idx.get("GlueCatalogAccess")
        assert s is not None, "GlueCatalogAccess statement not found"

        exp_actions = {
            "glue:GetDatabase", "glue:GetTable", "glue:GetTables", "glue:UpdateTable"
        }
        got_actions = _f8r_action_set(s)
        assert got_actions == exp_actions, (
            f"GlueCatalogAccess actions mismatch:\n"
            f"  expected: {sorted(exp_actions)}\n"
            f"  got:      {sorted(got_actions)}\n"
            "JOB-GLUE-EXTRA-ACTION: glue:DeleteTable added → got has 5 actions → FAIL ✓."
        )

        exp_resources = {
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:catalog",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:database/cms_staging_fwe_lake",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:table/cms_staging_fwe_lake/location_samples",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:table/cms_staging_fwe_lake/sample_errors",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:table/cms_staging_fwe_lake/selftest_retention",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:table/cms_staging_fwe_lake/signal_samples",
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:table/cms_staging_fwe_lake/active_dtc_snapshots",
        }
        got_resources = _f8r_resource_set(s, bucket_lid, key_lid)
        assert got_resources == exp_resources, (
            f"GlueCatalogAccess resources mismatch:\n"
            f"  expected: {sorted(exp_resources)}\n"
            f"  got:      {sorted(got_resources)}"
        )

    def test_job_exact_kms_grant(self, template):
        """LakeKeyAccess: exactly kms:Decrypt and kms:GenerateDataKey on <KeyArn>.

        Mutation KMS-WIDE: restore key.grant_encrypt_decrypt(job_role) → the statement
        key and the action set both change → this test and the key-set test fail.
        """
        _, bucket_lid, key_lid, idx = self._setup(template)
        s = idx.get("LakeKeyAccess")
        assert s is not None, "KMS statement LakeKeyAccess not found on the job role"
        assert _f8r_action_set(s) == {"kms:Decrypt", "kms:GenerateDataKey"}, (
            f"KMS grant actions mismatch: {_f8r_action_set(s)!r}"
        )
        assert _f8r_resource_set(s, bucket_lid, key_lid) == {"<KeyArn>"}, (
            f"KMS grant resources mismatch: {_f8r_resource_set(s, bucket_lid, key_lid)!r}"
        )

    def test_job_exact_CloudWatchMetrics(self, template):
        """CloudWatchMetrics: {cloudwatch:PutMetricData} on * with 2-value namespace condition."""
        _, bucket_lid, key_lid, idx = self._setup(template)
        s = idx.get("CloudWatchMetrics")
        assert s is not None, "CloudWatchMetrics statement not found"
        assert _f8r_action_set(s) == {"cloudwatch:PutMetricData"}, (
            f"CloudWatchMetrics actions mismatch: {_f8r_action_set(s)!r}"
        )
        assert _f8r_resource_set(s, bucket_lid, key_lid) == {"*"}, (
            f"CloudWatchMetrics resources must be {{*}} (PutMetricData has no resource-level scope)"
        )
        ns_list = s.get("Condition", {}).get("StringEquals", {}).get("cloudwatch:namespace", [])
        assert set(ns_list) == {"cms/staging/fwe-lake/retention", "Glue"}, (
            f"cloudwatch:namespace condition must be exactly {{job-ns, 'Glue'}}; got {ns_list!r}"
        )


# ── F8.1: Scheduler role exact statements ─────────────────────────────────────

class TestSchedulerRoleExactIAMStatements:
    """F8.1: EventBridge Scheduler role IAM statements compared as exact sets.

    The Scheduler role (name contains 'fwe-lake-retention-sched-us') must have
    EXACTLY one statement.

    Mutation log (review-g3-cycle2.md Critical):

      SCHED-ROLE-EXTRA: glue:DeleteJob added to GlueStartRetentionJob.
        → test_scheduler_exact_GlueStartRetentionJob FAIL ✓
          (action set grows from 1 to 2; == assertion fails)
    """

    def _setup(self, template):
        role_lid = _find_role_logical_id(template, "fwe-lake-retention-sched-us")
        stmts = _get_all_role_policy_statements(template, role_lid)
        bucket_lid = _f8r_find_lake_bucket_lid(template)
        key_lid = _f8r_find_lake_key_lid(template)
        idx = {_f8r_stmt_key(s): s for s in stmts}
        return stmts, bucket_lid, key_lid, idx

    def test_scheduler_exact_statement_count(self, template):
        """Scheduler role must have EXACTLY 1 inline policy statement."""
        stmts, _, _, idx = self._setup(template)
        assert len(stmts) == 1, (
            f"Scheduler role must have exactly 1 statement; got {len(stmts)}. "
            f"Keys: {sorted(idx.keys())}"
        )

    def test_scheduler_exact_GlueStartRetentionJob(self, template):
        """GlueStartRetentionJob: exactly {glue:StartJobRun} on the retention job ARN.

        SCHED-ROLE-EXTRA caught: glue:DeleteJob added → action set grows 1→2 → FAIL ✓.
        """
        _, bucket_lid, key_lid, idx = self._setup(template)
        s = idx.get("GlueStartRetentionJob")
        assert s is not None, "GlueStartRetentionJob statement not found"

        exp_actions = {"glue:StartJobRun"}
        got_actions = _f8r_action_set(s)
        assert got_actions == exp_actions, (
            f"GlueStartRetentionJob actions mismatch:\n"
            f"  expected: {sorted(exp_actions)}\n"
            f"  got:      {sorted(got_actions)}\n"
            "SCHED-ROLE-EXTRA: glue:DeleteJob added → got has 2 actions → FAIL ✓ caught."
        )

        exp_resources = {
            "arn:${AWS::Partition}:glue:us-west-2:123456789012:job/cms-staging-fwe-lake-retention",
        }
        got_resources = _f8r_resource_set(s, bucket_lid, key_lid)
        assert got_resources == exp_resources, (
            f"GlueStartRetentionJob resources mismatch:\n"
            f"  expected: {sorted(exp_resources)}\n"
            f"  got:      {sorted(got_resources)}"
        )


# ===========================================================================
# F9.1 — Full role grant channel tests for retention roles
#         (review-g3-cycle3.md Critical)
# ===========================================================================
# _get_all_role_policy_statements only reads AWS::IAM::Policy resources.  The
# helper in _iam_grants.py covers all four channels (AWS::IAM::Policy,
# AWS::IAM::ManagedPolicy, Properties.Policies, ManagedPolicyArns) plus trust.

from _iam_grants import get_role_grants  # noqa: E402


class TestRetentionRoleGrantChannels:
    """F9.1: retention job and scheduler roles must have no extra grant channels.

    Mutants caught:
      INLINE-JOB          → test_job_no_inline_policies FAIL ✓
      MP-JOB-S3FULL       → test_job_no_managed_policy_arns FAIL ✓
      TRUST-WIDE-JOB      → test_job_trust_exactly_glue FAIL ✓
      MP-SCHED            → test_scheduler_no_managed_policy_arns FAIL ✓
      MANAGEDPOLICY-RES-SCHED → test_scheduler_no_managed_policy_resources FAIL ✓
    """

    # ── Job role ─────────────────────────────────────────────────────────────

    def test_job_no_managed_policy_arns(self, template):
        """Retention job role must have no ManagedPolicyArns.

        MP-JOB-S3FULL caught: AmazonS3FullAccess added →
        managed_policy_arns == ['arn:...:AmazonS3FullAccess'] → FAIL ✓.

        The existing test_role_has_no_glue_service_managed_policy only rejects
        AWSGlueServiceRole by name; it does not catch other managed policies.
        """
        role_lid = _find_role_logical_id(template, "fwe-lake-retention-us")
        grants = get_role_grants(template, role_lid)
        assert grants["managed_policy_arns"] == [], (
            "Retention job role must have no ManagedPolicyArns; "
            f"got {grants['managed_policy_arns']!r}.\n"
            "MP-JOB-S3FULL: AmazonS3FullAccess widens job's S3 access beyond the "
            "per-table prefix scope and bypasses the namespace condition check."
        )

    def test_job_no_inline_policies(self, template):
        """Retention job role must have no inline policies (Properties.Policies).

        INLINE-JOB caught: inline_policies={'Extra': PolicyDocument(s3:* on *)} added →
        inline_statements is non-empty → FAIL ✓.

        Inline policies in Properties.Policies on the role resource itself bypass the
        AWS::IAM::Policy-only check in _get_all_role_policy_statements.
        """
        role_lid = _find_role_logical_id(template, "fwe-lake-retention-us")
        grants = get_role_grants(template, role_lid)
        assert grants["inline_statements"] == [], (
            "Retention job role must have no inline policy statements "
            f"(Properties.Policies); got {len(grants['inline_statements'])} stmt(s).\n"
            "INLINE-JOB: s3:* on * via inline_policies={'Extra': ...} survives all "
            "existing tests that only read AWS::IAM::Policy resources."
        )

    def test_job_trust_exactly_glue(self, template):
        """Retention job role trust must be exactly glue.amazonaws.com — no other principal.

        TRUST-WIDE-JOB caught: CompositePrincipal(glue + AccountRoot) adds a second
        principal to the AssumeRolePolicyDocument → trust_statements has 2 statements
        (or 1 statement with a dict principal having both Service and AWS keys) →
        this test fails ✓.

        The existing test_role_assumed_by_glue only checks 'glue.amazonaws.com' in
        json.dumps(trust), so TRUST-WIDE-JOB passes (glue.amazonaws.com is still there).
        """
        role_lid = _find_role_logical_id(template, "fwe-lake-retention-us")
        grants = get_role_grants(template, role_lid)
        trust_stmts = grants["trust_statements"]

        # Exactly one trust statement
        assert len(trust_stmts) == 1, (
            f"Retention job role must have exactly 1 trust statement; "
            f"got {len(trust_stmts)}.\n"
            "TRUST-WIDE-JOB: CompositePrincipal adds a second principal → 2 stmts → FAIL ✓."
        )

        principal = trust_stmts[0].get("Principal", {})
        # Service principal must be exactly glue.amazonaws.com — no extra keys
        assert principal == {"Service": "glue.amazonaws.com"}, (
            f"Retention job role trust Principal must be exactly "
            f"{{'Service': 'glue.amazonaws.com'}}; got {principal!r}.\n"
            "TRUST-WIDE-JOB: CompositePrincipal adds 'AWS' key → "
            "{'Service': ..., 'AWS': ...} != expected → FAIL ✓."
        )

    # ── Scheduler role ────────────────────────────────────────────────────────

    def test_scheduler_no_managed_policy_arns(self, template):
        """Scheduler role must have no ManagedPolicyArns.

        MP-SCHED caught: AmazonS3FullAccess added →
        managed_policy_arns == ['arn:...:AmazonS3FullAccess'] → FAIL ✓.
        """
        role_lid = _find_role_logical_id(template, "fwe-lake-retention-sched-us")
        grants = get_role_grants(template, role_lid)
        assert grants["managed_policy_arns"] == [], (
            "Scheduler role must have no ManagedPolicyArns; "
            f"got {grants['managed_policy_arns']!r}.\n"
            "MP-SCHED: AmazonS3FullAccess on the Scheduler role lets it list and read "
            "the entire lake bucket — far beyond glue:StartJobRun."
        )

    def test_scheduler_no_managed_policy_resources(self, template):
        """No AWS::IAM::ManagedPolicy in the template must name the Scheduler role.

        MANAGEDPOLICY-RES-SCHED caught: iam.ManagedPolicy(roles=[scheduler_role],
        statements=[glue:* on *]) adds an AWS::IAM::ManagedPolicy resource →
        managed_policy_statements is non-empty → FAIL ✓.

        The existing test_scheduler_exact_statement_count only counts statements in
        AWS::IAM::Policy resources; it cannot see AWS::IAM::ManagedPolicy grants.
        """
        role_lid = _find_role_logical_id(template, "fwe-lake-retention-sched-us")
        grants = get_role_grants(template, role_lid)
        assert grants["managed_policy_statements"] == [], (
            "No AWS::IAM::ManagedPolicy must name the Scheduler role; "
            f"found {len(grants['managed_policy_statements'])} stmt(s).\n"
            "MANAGEDPOLICY-RES-SCHED: iam.ManagedPolicy(roles=[scheduler_role], "
            "statements=[glue:* on *]) adds glue:* without touching the "
            "AWS::IAM::Policy-only count test."
        )
