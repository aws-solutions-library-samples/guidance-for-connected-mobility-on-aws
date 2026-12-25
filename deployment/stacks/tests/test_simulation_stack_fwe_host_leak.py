"""Synth tests for the FWE host ISO-TP leak stopgap in SimulationStack.

Spec: .kiro/specs/2026-09-28-fwe-host-isotp-leak/ (D1-D4).
Issue: issues/2026-08-04-can-rcvlist-orphaned-filter-leak/.

Covers the daily host-refresh function and its schedule, its IAM scope, the
customer-managed KMS key that makes alarm delivery possible at all, the host
metrics sampler in the FWE user data, and the two new alarms.

Run:
    deployment/.venv/bin/python -m pytest deployment/stacks/tests/test_simulation_stack_fwe_host_leak.py -v
"""
from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_STACKS = _HERE.parent
_DEPLOYMENT = _STACKS.parent
for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_PREFIX = f"cms-{_STAGE}"
_NAMESPACE = "CMS/FweHost"


@pytest.fixture(scope="module")
def template() -> dict:
    try:
        from aws_cdk import App, Environment
        from stacks.simulation_stack import SimulationStack
    except ImportError as exc:  # pragma: no cover
        pytest.skip(f"aws_cdk unavailable: {exc}")

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ["SIM_IMAGE_ALLOW_STALE"] = "1"

    app = App()
    SimulationStack(app, f"cms-{_STAGE}-simulation",
                    env=Environment(account=_ACCOUNT, region=_REGION))
    raw = app.synth().get_stack_by_name(f"cms-{_STAGE}-simulation").template
    return json.loads(json.dumps(raw))


# ─── helpers ───────────────────────────────────────────────────────────────────

def _of_type(t: dict, typ: str) -> dict:
    return {k: v for k, v in t["Resources"].items() if v["Type"] == typ}


def _props(resource: dict) -> dict:
    """Properties, tolerating resources that synth without any.

    The ASG drain-hook topic is an `AWS::SNS::Topic` with no Properties block at
    all, so a bare `resource["Properties"]` raises while walking topics.
    """
    return resource.get("Properties") or {}


def _text(obj) -> str:
    return json.dumps(obj)


def _refresh_fn(t: dict) -> tuple[str, dict]:
    for k, v in _of_type(t, "AWS::Lambda::Function").items():
        name = _text(_props(v).get("FunctionName", ""))
        if "fwe-host-refresh" in name:
            return k, v
    pytest.fail("no Lambda named cms-<stage>-fwe-host-refresh found")


def _role_statements(t: dict, role_logical_id: str) -> list[dict]:
    out = []
    for v in t["Resources"].values():
        if v["Type"] not in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
            continue
        roles = _text(_props(v).get("Roles", []))
        if role_logical_id in roles:
            out += _props(v)["PolicyDocument"]["Statement"]
    for v in t["Resources"].values():
        if v["Type"] == "AWS::IAM::Role" and v is t["Resources"].get(role_logical_id):
            for p in _props(v).get("Policies", []) or []:
                out += p["PolicyDocument"]["Statement"]
    return out


def _actions(stmt: dict) -> list[str]:
    a = stmt.get("Action", [])
    return [a] if isinstance(a, str) else list(a)


def _alarm(t: dict, suffix: str) -> dict:
    for v in _of_type(t, "AWS::CloudWatch::Alarm").values():
        if _text(_props(v).get("AlarmName", "")).endswith(f'{suffix}"'):
            return _props(v)
    pytest.fail(f"no alarm whose name ends with {suffix!r}")


def _user_data(t: dict) -> str:
    lts = _of_type(t, "AWS::EC2::LaunchTemplate")
    fwe = [v for k, v in lts.items() if k.startswith("FweLaunchTemplate")]
    assert fwe, "FweLaunchTemplate not found"
    return _text(_props(fwe[0])["LaunchTemplateData"]["UserData"])


_SIX_METRICS = ("MemAvailablePercent", "MemAvailable", "SUnreclaim", "CanIsotpLoaded",
                "CanIsotpSockets", "CanRcvlistEntries")


def _user_data_shell(t: dict) -> str:
    """The user data as the host's shell sees it (Fn::Join tokens as <token>)."""
    lts = _of_type(t, "AWS::EC2::LaunchTemplate")
    fwe = [v for k, v in lts.items() if k.startswith("FweLaunchTemplate")]
    assert fwe, "FweLaunchTemplate not found"
    b64 = _props(fwe[0])["LaunchTemplateData"]["UserData"]["Fn::Base64"]
    if isinstance(b64, str):
        return b64
    sep, parts = b64["Fn::Join"]
    return sep.join(p if isinstance(p, str) else "<token>" for p in parts)


def _sampler_script(t: dict) -> str:
    ud = _user_data_shell(t)
    m = re.search(r"cat > /usr/local/bin/cms-fwe-host-metrics <<'CMSEOF'\n(.*?)\nCMSEOF\n",
                  ud, re.S)
    assert m, "sampler script heredoc not found in the FWE user data"
    return m.group(1)


def _timer_unit(t: dict) -> str:
    ud = _user_data_shell(t)
    lines = [ln for ln in ud.splitlines() if "cms-fwe-host-metrics.timer" in ln
             and "[Timer]" in ln]
    assert len(lines) == 1, lines
    return lines[0]


def _alarms_topic_id(t: dict) -> str:
    for k, v in _of_type(t, "AWS::SNS::Topic").items():
        if "simulation-alarms" in _text(_props(v).get("TopicName", "")):
            return k
    pytest.fail("simulation-alarms topic not found")


# ─── D1: the refresh function and its schedule ─────────────────────────────────

class TestRefreshFunction:
    def test_function_exists_with_bounded_timeout(self, template):
        _, fn = _refresh_fn(template)
        assert _props(fn)["Handler"] == "fwe_host_refresh.handler"
        assert 300 <= _props(fn)["Timeout"] <= 900

    def test_function_has_its_own_role_not_the_api_functions(self, template):
        _, refresh = _refresh_fn(template)
        api = [v for v in _of_type(template, "AWS::Lambda::Function").values()
               if "simulation-api" in _text(_props(v).get("FunctionName", ""))]
        assert api, "simulation-api function not found"
        assert _text(_props(refresh)["Role"]) != _text(_props(api[0])["Role"])

    def test_function_knows_the_asg_and_cluster_by_env(self, template):
        _, fn = _refresh_fn(template)
        env = _props(fn)["Environment"]["Variables"]
        assert "FWE_ASG_NAME" in env and "ECS_CLUSTER" in env

    def test_no_automatic_retries_on_the_function(self, template):
        """A retry would snapshot an empty cluster and terminate the new host."""
        cfgs = [v for v in _of_type(template, "AWS::Lambda::EventInvokeConfig").values()
                if "fwe-host-refresh" in _text(_props(v))
                or "FweHostRefresh" in _text(_props(v))]
        assert cfgs, "no EventInvokeConfig for the refresh function"
        assert all(_props(c)["MaximumRetryAttempts"] == 0 for c in cfgs)

    def test_refresh_is_serial_via_reserved_concurrency(self, template):
        """Two concurrent invocations terminate each other's replacement host.

        Observed live 2026-09-29: three invocations in seven minutes churned four
        hosts, one living 49 s, each churn dropping the FWE agent. This was set
        out-of-band by CLI during that incident, which a `cdk deploy` would have
        silently reverted — so it is asserted here, in the template.

        Asserted as `== 1` rather than "is present" or ">= 1": reserved
        concurrency of 2 is unlimited as far as this defect is concerned, and 0
        disables the function entirely.
        """
        _, fn = _refresh_fn(template)
        assert _props(fn).get("ReservedConcurrentExecutions") == 1, (
            "the refresh function must be pinned to exactly one concurrent "
            "execution; retry_attempts=0 bounds one invocation's retries, not "
            "two concurrent invocations")

    def test_scheduled_daily_targeting_the_refresh_function_with_zero_retries(self, template):
        refresh_id, _ = _refresh_fn(template)
        rules = [v for v in _of_type(template, "AWS::Events::Rule").values()
                 if refresh_id in _text(_props(v).get("Targets", []))]
        assert len(rules) == 1, "expected exactly one schedule targeting the refresh function"
        props = _props(rules[0])
        expr = props["ScheduleExpression"]
        m = re.fullmatch(r"cron\((\S+) (\S+) (\S+) (\S+) (\S+) (\S+)\)", expr)
        assert m, f"not a 6-field cron: {expr}"
        minute, hour, dom, month, dow, _year = m.groups()
        assert minute.isdigit() and hour.isdigit(), f"schedule must be at a fixed time: {expr}"
        assert month == "*", f"schedule must fire every month: {expr}"
        # EventBridge requires EXACTLY ONE of day-of-month / day-of-week to be `?`.
        # `cron(0 8 ? * ? *)` looks daily and reads fine, but CloudFormation rejects
        # it at create time — it rolled this stack back on 2026-09-28. An assertion
        # that accepts either field being `*` or `?` independently passes on that
        # expression, so the count is the property, not the individual values.
        assert [dom, dow].count("?") == 1, (
            f"exactly one of day-of-month/day-of-week must be '?': {expr}")
        assert (dom == "*" or dow == "*"), f"schedule must fire every day: {expr}"
        target = props["Targets"][0]
        assert target.get("RetryPolicy", {}).get("MaximumRetryAttempts") == 0


# ─── D1: IAM scope ──────────────────────────────────────────────────────────────

class TestRefreshIamScope:
    @pytest.fixture(scope="class")
    def statements(self, template):
        fn_id, fn = _refresh_fn(template)
        role_id = _props(fn)["Role"]["Fn::GetAtt"][0]
        return _role_statements(template, role_id)

    def test_terminate_is_granted(self, statements):
        assert any("autoscaling:TerminateInstanceInAutoScalingGroup" in _actions(s)
                   for s in statements), "the refresh cannot replace a host without this"

    def test_terminate_is_scoped_to_an_autoscaling_group_arn(self, statements):
        for s in statements:
            if "autoscaling:TerminateInstanceInAutoScalingGroup" not in _actions(s):
                continue
            res = _text(s.get("Resource"))
            assert res != '"*"', "terminate on * can kill any ASG in the account"
            assert "autoScalingGroup" in res or "autoscaling" in res
            return
        pytest.fail("terminate statement not found")

    def test_no_set_desired_capacity_and_no_ec2_mutations(self, statements):
        flat = [a for s in statements for a in _actions(s)]
        assert "autoscaling:SetDesiredCapacity" not in flat
        assert "autoscaling:UpdateAutoScalingGroup" not in flat
        for bad in ("ec2:TerminateInstances", "ec2:RebootInstances", "ec2:StopInstances"):
            assert bad not in flat, f"{bad} is not needed; the ASG performs the replacement"

    def test_run_task_is_granted_and_scoped_to_the_fwe_agent_family(self, statements):
        found = False
        for s in statements:
            if "ecs:RunTask" not in _actions(s):
                continue
            found = True
            res = _text(s.get("Resource"))
            assert res != '"*"'
            assert "fwe-agent" in res, res
        assert found, "the refresh cannot restart an agent without ecs:RunTask"

    def test_pass_role_is_granted_and_scoped_to_ecs_tasks(self, statements):
        found = False
        for s in statements:
            if "iam:PassRole" not in _actions(s):
                continue
            found = True
            res = _text(s.get("Resource"))
            assert res != '"*"', "PassRole on * lets the function assume any role"
            cond = _text(s.get("Condition", {}))
            assert "ecs-tasks.amazonaws.com" in cond, "PassRole must be service-conditioned"
        assert found, "RunTask needs PassRole on the task roles"

    def test_dynamodb_grants_are_exactly_the_tables_agent_start_reads(self, statements):
        """Table -> actions, exactly. Named tables, never the {prefix}-storage-* wildcard the
        API function carries (~15 tables). fleet-locations is one GetItem by key: the
        vehicle's assigned location, so a relaunched agent idles where the car belongs
        (issues/2026-11-04-hand-started-agent-idles-in-new-york/)."""
        grants: dict = {}
        for s in statements:
            acts = {a for a in _actions(s) if a.startswith("dynamodb:")}
            if not acts:
                continue
            res = s.get("Resource")
            for r in (res if isinstance(res, list) else [res]):
                text = r if isinstance(r, str) else _text(r)
                assert ":table/" in text, f"non-table DynamoDB resource: {text}"
                grants.setdefault(text.split(":table/", 1)[1], set()).update(acts)
        assert grants == {
            f"{_PREFIX}-storage-vehicle-certificates": {"dynamodb:GetItem", "dynamodb:Scan"},
            f"{_PREFIX}-storage-vehicles": {"dynamodb:GetItem", "dynamodb:Scan"},
            f"{_PREFIX}-storage-fleet-locations": {"dynamodb:GetItem"},
        }, grants

    def test_container_instance_reads_are_resource_scoped_not_cluster_conditioned(self, statements):
        """`ecs:cluster` is not populated for the container-instance actions, so a
        condition on it makes the grant inapplicable — AccessDenied at runtime while
        every synth test passes. They must be scoped by resource instead.
        Issue 2026-09-28-fwe-refresh-container-instance-reads-denied-by-cluster-condition.
        """
        found = False
        for s in statements:
            acts = _actions(s)
            ci = [a for a in acts if a.endswith("ContainerInstances")]
            if not ci:
                continue
            found = True
            assert "ecs:cluster" not in _text(s.get("Condition", {})), (
                f"{ci} cannot be gated on ecs:cluster — the key is not set for them")
            res = s.get("Resource")
            assert _text(res) != '"*"', f"{ci} should be scoped to the cluster/instances"
            entries = res if isinstance(res, list) else [res]
            # The cluster arrives as a Fn::GetAtt on the cluster resource, not a
            # literal ARN, so match structurally rather than on substring.
            cluster_refs = [e for e in entries if isinstance(e, dict)
                            and "SimCluster" in _text(e)]
            instance_arns = [e for e in entries if isinstance(e, str)
                             and ":container-instance/" in e]
            assert cluster_refs, f"no cluster resource among {entries}"
            assert instance_arns, f"no container-instance ARN among {entries}"
            assert all("-simulation/" in a for a in instance_arns), instance_arns
        assert found, "the refresh cannot find its host without these reads"

    def test_task_reads_stay_cluster_conditioned(self, statements):
        """The converse: ListTasks/DescribeTasks DO take the condition and no
        resource scoping, so they must not be folded into the statement above."""
        found = False
        for s in statements:
            acts = _actions(s)
            if "ecs:DescribeTasks" not in acts:
                continue
            found = True
            assert "ecs:cluster" in _text(s.get("Condition", {})), (
                "DescribeTasks on * with no cluster condition reads every cluster's "
                "task overrides, which carry device private keys")
            assert not any(a.endswith("ContainerInstances") for a in acts), (
                "do not share a statement with the container-instance actions — "
                "their condition requirements differ")
        assert found, "the refresh needs DescribeTasks to snapshot agents"

    def test_no_wildcard_service_actions_anywhere(self, statements):
        assert statements, "no policy statements found for the refresh role"
        for s in statements:
            for a in _actions(s):
                assert not a.endswith(":*"), f"wildcard action {a}"
                assert a != "*", "full-admin statement"

    def test_every_resource_star_statement_is_cluster_conditioned(self, statements):
        """Where the resource cannot be scoped, the condition IS the boundary.

        ecs:ListTasks / ListContainerInstances / DescribeTasks take no resource-level
        scoping, so `Resource: "*"` is mandatory and the ecs:cluster condition is the
        only thing keeping the grant inside this cluster. DescribeTasks is also the
        call that returns container overrides carrying device certificates and
        private keys, so an unconditioned grant reads every cluster's credentials in
        the account. The exceptions are actions with no cluster dimension at all;
        ecs:DescribeTaskDefinition (no resource or condition scope) is capped to the
        region instead, asserted in test_simulation_stack_describe_task_definition.py.
        """
        exempt_prefixes = ("autoscaling:DescribeAutoScalingGroups", "iot:DescribeEndpoint",
                           "ecs:DescribeTaskDefinition")
        checked = 0
        for s in statements:
            if _text(s.get("Resource")) != '"*"':
                continue
            acts = _actions(s)
            if all(a.startswith(exempt_prefixes) for a in acts):
                continue
            checked += 1
            assert "ecs:cluster" in _text(s.get("Condition", {})), (
                f"Resource: \"*\" statement is not cluster-conditioned: {acts}")
        assert checked >= 1, "expected at least one cluster-conditioned wildcard statement"

    def test_stop_task_is_scoped_to_this_clusters_tasks(self, statements):
        """_agent_start stops an existing task for the same VIN before relaunching.
        An unscoped StopTask can stop any task in any cluster in the account."""
        found = False
        for s in statements:
            if "ecs:StopTask" not in _actions(s):
                continue
            found = True
            res = _text(s.get("Resource"))
            assert res != '"*"', "StopTask on * can stop any task in the account"
            assert ":task/" in res and "-simulation/" in res, res
        assert found, "the restart path needs ecs:StopTask"


# ─── D3: the alarm topic's key ─────────────────────────────────────────────────

class TestAlarmDelivery:
    def test_topic_uses_a_customer_managed_key(self, template):
        topic = template["Resources"][_alarms_topic_id(template)]
        key = _text(_props(topic).get("KmsMasterKeyId", ""))
        assert "alias/aws/sns" not in key, (
            "AWS-managed alias/aws/sns cannot be granted to CloudWatch, so every alarm "
            "action fails with 'does not have authorization to access the SNS topic "
            "encryption key' (observed on cms-staging-fwe-orphan-agent 2026-09-28)")
        assert "Fn::GetAtt" in key or "Ref" in key, key

    def test_key_policy_lets_cloudwatch_and_eventbridge_use_the_key(self, template):
        keys = _of_type(template, "AWS::KMS::Key")
        assert keys, "no customer-managed KMS key in the stack"
        for principal in ("cloudwatch.amazonaws.com", "events.amazonaws.com"):
            ok = False
            for k in keys.values():
                for s in _props(k)["KeyPolicy"]["Statement"]:
                    if principal not in _text(s.get("Principal", {})):
                        continue
                    acts = _actions(s)
                    if any(a.startswith("kms:GenerateDataKey") for a in acts) and "kms:Decrypt" in acts:
                        ok = True
            assert ok, f"{principal} needs kms:Decrypt + kms:GenerateDataKey* on the topic key"

    def test_key_grants_are_account_scoped(self, template):
        checked = 0
        for k in _of_type(template, "AWS::KMS::Key").values():
            for s in _props(k)["KeyPolicy"]["Statement"]:
                p = _text(s.get("Principal", {}))
                if "cloudwatch.amazonaws.com" in p or "events.amazonaws.com" in p:
                    checked += 1
                    assert "aws:SourceAccount" in _text(s.get("Condition", {})), (
                        "service-principal key grants must be account-conditioned")
        assert checked >= 2, (
            f"expected CloudWatch + EventBridge grants to inspect, found {checked} — "
            "this assertion is vacuous without them")

    def test_key_rotation_is_enabled(self, template):
        keys = _of_type(template, "AWS::KMS::Key")
        assert keys, "no customer-managed KMS key in the stack"
        for k in keys.values():
            assert _props(k).get("EnableKeyRotation") is True


# ─── D2 / D4: alarms ───────────────────────────────────────────────────────────

class TestAlarms:
    def test_host_memory_alarm_watches_the_sampler_metric(self, template):
        a = _alarm(template, "fwe-host-memory-low")
        assert a["Namespace"] == _NAMESPACE
        assert a["MetricName"] == "MemAvailablePercent"
        assert a["ComparisonOperator"] == "LessThanThreshold"
        assert a["Threshold"] == 25
        assert a["Statistic"] == "Minimum"
        assert a["Period"] == 300
        assert a["EvaluationPeriods"] == 3 and a["DatapointsToAlarm"] == 3

    def test_host_memory_alarm_treats_silence_as_breaching(self, template):
        a = _alarm(template, "fwe-host-memory-low")
        assert a["TreatMissingData"] == "breaching", (
            "a sampler that stops publishing is the same blind spot as a full host")

    def test_host_memory_alarm_notifies_the_simulation_topic(self, template):
        a = _alarm(template, "fwe-host-memory-low")
        assert _alarms_topic_id(template) in _text(a.get("AlarmActions", []))

    def test_refresh_failure_alarm_notifies_the_simulation_topic(self, template):
        a = _alarm(template, "fwe-host-refresh-failed")
        assert a["MetricName"] == "Errors"
        assert a["Namespace"] == "AWS/Lambda"
        assert a["Threshold"] >= 1 and a["ComparisonOperator"].startswith("GreaterThanOrEqual")
        assert _alarms_topic_id(template) in _text(a.get("AlarmActions", []))

    def test_the_pre_existing_agent_counter_alarms_notify_the_topic(self, template):
        topic = _alarms_topic_id(template)
        for suffix in ("fwe-orphan-agent", "fwe-stale-revision-agent", "fwe-agent-counter-errors"):
            assert topic in _text(_alarm(template, suffix).get("AlarmActions", []))

    def test_host_reboot_skipped_alarm_exists(self, template):
        """F25.3: alarm fires when HostRebootSkipped > 0 (skipped reboot due to running tasks).

        The metric is emitted as EMF from _agent_start in simulation_lambda.py
        whenever a reboot is suppressed because the instance has running tasks.
        """
        a = _alarm(template, "fwe-host-reboot-skipped")
        assert a["Namespace"] == "FWE/Cluster", (
            "alarm must watch FWE/Cluster namespace "
            f"(consistent with orphan/stale alarms). Got {a['Namespace']!r}"
        )
        assert a["MetricName"] == "HostRebootSkipped", a
        assert a["Threshold"] == 0 and a["ComparisonOperator"].startswith("GreaterThan"), a
        assert _alarms_topic_id(template) in _text(a.get("AlarmActions", [])), (
            "alarm must notify the simulation-alarms topic"
        )
        # S1/S2: alarm metric must use the Stage dimension with the deployment stage value.
        # S1 (no Stage dim): alarm publishes to a different metric identity → never fires.
        # S2 (wrong stage value): alarm watches a metric no Lambda emits → never fires.
        dims = a.get("Dimensions", [])
        assert dims == [{"Name": "Stage", "Value": _STAGE}], (
            f"alarm metric must have exactly Dimensions=[{{Name: Stage, Value: {_STAGE!r}}}]; "
            f"got {dims}. "
            "S1 (no dim): alarm misses EMF metric → never fires. "
            "S2 (wrong stage): alarm watches cms-dev-* while Lambdas emit cms-staging-* → never fires."
        )


# ─── D2: the sampler ───────────────────────────────────────────────────────────

class TestHostSampler:
    def test_user_data_installs_a_timer_and_a_sampler(self, template):
        ud = _user_data(template)
        assert "cms-fwe-host-metrics" in ud
        assert ".timer" in ud

    def test_timer_fires_every_minute_on_the_minute(self, template):
        """CpuBusyPercent is the busy share since the previous run, and L2 (spec
        2026-12-07-fwe-realistic-bus-switch § F) needs one-minute datapoints."""
        timer = _timer_unit(template)
        assert "OnCalendar=*-*-* *:*:00" in timer, timer
        assert "AccuracySec=1s" in timer, timer
        assert "OnUnitActiveSec" not in timer and "5min" not in timer, timer

    def test_sampler_publishes_the_metrics_the_alarm_and_acceptance_need(self, template):
        ud = _user_data(template)
        for metric in ("MemAvailablePercent", "SUnreclaim", "CanIsotpSockets",
                       "CanRcvlistEntries", "CanIsotpLoaded", "CpuBusyPercent"):
            assert metric in ud, f"{metric} missing from the sampler"
        assert _NAMESPACE in ud

    def test_sampler_dimension_is_static_so_the_alarm_survives_a_host_refresh(self, template):
        """The six alarm/acceptance metrics carry only the static ClusterName.

        An InstanceId dimension changes every daily refresh, so a static alarm would
        stop matching. Only CpuBusyPercent (no alarm; L2 measures per host) carries it.
        Replaces a text check for "instance-id", which the CPU line's instance-ID file
        path now contains (decisions.md 2026-12-07 14:00Z).
        """
        script = _sampler_script(template)
        m = re.search(r'^d="(.*)"$', script, re.M)
        assert m, "the sampler sets no ClusterName dimension variable d"
        assert json.loads(m.group(1).replace('\\"', '"').replace("$CLUSTER", "c")) == [
            {"Name": "ClusterName", "Value": "c"}]
        for metric in _SIX_METRICS:
            line = re.search(rf'"MetricName":"{metric}","Dimensions":\$(\w+)', script)
            assert line and line.group(1) == "d", f"{metric} must use the ClusterName-only $d"
        cpu = re.search(r'\\"MetricName\\":\\"CpuBusyPercent\\",\\"Dimensions\\":\$(\w+)', script)
        assert cpu and cpu.group(1) == "dh", "CpuBusyPercent must use the per-host $dh"

    def test_sampler_publishes_the_exact_dimension_value_the_alarm_watches(self, template):
        """The sampler bakes a literal cluster name into user data; the alarm uses a
        Ref to the cluster. They agree today only because ecs.Cluster was given that
        same name. If either drifts, the alarm never matches its own metric and —
        with TreatMissingData.BREACHING — presents as a permanent memory alarm on a
        healthy host, which reads as a false positive rather than as misconfiguration.
        """
        ud = _user_data(template)
        m = re.search(r"CLUSTER='([^']+)'", ud)
        assert m, "sampler does not set a literal CLUSTER value"
        sampler_value = m.group(1)
        dims = _alarm(template, "fwe-host-memory-low")["Dimensions"]
        by_name = {d["Name"]: d["Value"] for d in dims}
        assert "ClusterName" in by_name, dims
        alarm_value = by_name["ClusterName"]
        if isinstance(alarm_value, dict):
            # Ref to the cluster; resolve through the cluster resource's own name.
            ref = alarm_value.get("Ref")
            assert ref, alarm_value
            cluster_name = _props(template["Resources"][ref]).get("ClusterName")
            assert cluster_name, f"cluster {ref} has no explicit ClusterName to compare"
            alarm_value = cluster_name
        assert sampler_value == alarm_value, (
            f"sampler publishes ClusterName={sampler_value!r} but the alarm watches "
            f"{alarm_value!r}")

    def test_instance_role_can_publish_only_to_this_namespace(self, template):
        roles = {k: v for k, v in _of_type(template, "AWS::IAM::Role").items()
                 if "fwe-instance-role" in _text(_props(v).get("RoleName", ""))}
        assert roles, "FweInstanceRole not found"
        role_id = next(iter(roles))
        stmts = _role_statements(template, role_id)
        found = False
        for s in stmts:
            if "cloudwatch:PutMetricData" not in _actions(s):
                continue
            found = True
            assert _NAMESPACE in _text(s.get("Condition", {})), (
                "PutMetricData must be namespace-conditioned — host-network containers "
                "can reach the instance role")
        assert found, "the sampler cannot publish without cloudwatch:PutMetricData"

    def test_instance_role_gains_no_permissions_beyond_the_metric_publish(self, template):
        """The only statement this spec adds is the namespace-conditioned publish.

        Everything else on this role comes from CDK's own capacity-provider wiring
        (ECS agent register/poll/submit, ECR pull, log writes). Asserting an exact
        action set would break on any CDK upgrade, so instead: no action outside
        those service families, and nothing that could reach credentials or mutate
        infrastructure.
        """
        roles = {k: v for k, v in _of_type(template, "AWS::IAM::Role").items()
                 if "fwe-instance-role" in _text(_props(v).get("RoleName", ""))}
        role_id = next(iter(roles))
        flat = [a for s in _role_statements(template, role_id) for a in _actions(s)]
        assert "cloudwatch:PutMetricData" in flat
        allowed_prefixes = ("ecs:", "ecr:", "logs:", "cloudwatch:PutMetricData")
        unexpected = [a for a in flat if not a.startswith(allowed_prefixes)]
        assert unexpected == [], (
            f"the sampler needs only PutMetricData; these are new and unexplained: {unexpected}")
        for banned in ("dynamodb:", "iam:", "autoscaling:", "ec2:", "sts:AssumeRole", "kms:"):
            assert not any(a.startswith(banned) for a in flat), banned


class TestSamplerScriptRuns:
    """Run the synthesized sampler under /bin/sh against a fake /proc and a stub `aws`.

    The script reads absolute host paths; the test rewrites only those path
    literals (each rewrite asserted to have happened) and captures the metric
    document the stub `aws` is handed. Spec 2026-12-07-fwe-realistic-bus-switch
    (CpuBusyPercent for L2).
    """

    IID = "i-0123456789abcdef0"
    # user nice system idle iowait irq softirq steal guest guest_nice
    STAT_1 = (1000, 10, 400, 50000, 300, 20, 30, 0, 777777, 0)
    # +100 user, +40 system, +800 idle, +50 iowait, +5 irq, +5 softirq: total +1000, busy 150.
    # guest moves by 999999: guest time is already inside user, so it must not count.
    STAT_2 = (1100, 10, 440, 50800, 350, 25, 35, 0, 1777776, 0)

    def _root(self, tmp_path, iid):
        root = tmp_path / "root"
        (root / "proc" / "net" / "can").mkdir(parents=True)
        (root / "run").mkdir()
        (root / "var" / "lib" / "cloud" / "data").mkdir(parents=True)
        (root / "proc" / "meminfo").write_text(
            "MemTotal:        4000000 kB\nMemAvailable:    2000000 kB\nSUnreclaim:       100000 kB\n")
        (root / "proc" / "modules").write_text("can_isotp 49152 3 - Live 0x0000000000000000\n")
        (root / "proc" / "net" / "can" / "rcvlist_sff").write_text(
            "\nreceive list 'rx_sff':\n  device   can_id   can_mask  function\n"
            "  vcan0     7e8      7ff  0000  1\n  vcan1     7e9      7ff  0000  1\n")
        if iid is not None:
            (root / "var" / "lib" / "cloud" / "data" / "instance-id").write_text(iid + "\n")
        bindir = tmp_path / "bin"
        bindir.mkdir()
        aws = bindir / "aws"
        aws.write_text('#!/bin/sh\nfor a in "$@"; do case "$a" in file://*) '
                       'cp "${a#file://}" "$OUT" ;; esac; done\n')
        aws.chmod(0o755)
        return root, bindir

    def _script(self, template, root):
        s = _sampler_script(template)
        for old, new in (("PROC_STAT=/proc/stat", f"PROC_STAT={root}/proc/stat"),
                         ("CPU_STATE=/run/", f"CPU_STATE={root}/run/"),
                         ("IID_FILE=/var/lib/cloud/", f"IID_FILE={root}/var/lib/cloud/"),
                         ("/proc/meminfo", f"{root}/proc/meminfo"),
                         ("/proc/modules", f"{root}/proc/modules"),
                         ("/proc/net/can/", f"{root}/proc/net/can/")):
            assert old in s, f"sampler no longer reads {old!r}; update the test's path rewrite"
            s = s.replace(old, new)
        return s

    def _run(self, script, root, bindir, stat, out):
        import subprocess
        (root / "proc" / "stat").write_text(
            "cpu  " + " ".join(str(v) for v in stat) + "\ncpu0 1 2 3 4 5 6 7 8 9 10\nintr 1\n")
        env = {"PATH": f"{bindir}:/usr/bin:/bin", "OUT": str(out), "HOME": str(root)}
        r = subprocess.run(["/bin/sh", "-c", script], env=env, capture_output=True,
                           text=True, timeout=30)
        assert r.returncode == 0, (r.returncode, r.stderr)
        return json.loads(out.read_text())

    @staticmethod
    def _by_name(doc):
        return {m["MetricName"]: m for m in doc}

    def test_first_run_publishes_no_cpu_then_the_next_minute_does(self, template, tmp_path):
        root, bindir = self._root(tmp_path, self.IID)
        script = self._script(template, root)
        first = self._by_name(self._run(script, root, bindir, self.STAT_1, tmp_path / "o1.json"))
        assert set(first) == set(_SIX_METRICS), "no CPU line on the first run after boot"
        assert first["MemAvailablePercent"]["Value"] == 50.0
        assert first["CanIsotpSockets"]["Value"] == 3
        assert first["CanRcvlistEntries"]["Value"] == 2
        second = self._by_name(self._run(script, root, bindir, self.STAT_2, tmp_path / "o2.json"))
        assert set(second) == set(_SIX_METRICS) | {"CpuBusyPercent"}
        cpu = second["CpuBusyPercent"]
        assert cpu["Value"] == 15.0, cpu
        assert cpu["Unit"] == "Percent"
        assert cpu["Dimensions"] == [{"Name": "ClusterName", "Value": f"{_PREFIX}-simulation"},
                                     {"Name": "InstanceId", "Value": self.IID}]
        for name in _SIX_METRICS:
            assert second[name]["Dimensions"] == [
                {"Name": "ClusterName", "Value": f"{_PREFIX}-simulation"}], name

    @pytest.mark.parametrize("iid", [None, "", "i-0123", "i-0123456789ABCDEF0",
                                     'i-01234567"},{"Name":"x', "i-0123456789abcdef0\nfoo",
                                     "0123456789abcdef0"])
    def test_bad_or_missing_instance_id_publishes_no_cpu_line(self, template, tmp_path, iid):
        root, bindir = self._root(tmp_path, iid)
        script = self._script(template, root)
        self._run(script, root, bindir, self.STAT_1, tmp_path / "o1.json")
        doc = self._by_name(self._run(script, root, bindir, self.STAT_2, tmp_path / "o2.json"))
        assert set(doc) == set(_SIX_METRICS), iid

    def test_counters_going_backwards_publish_no_cpu_line(self, template, tmp_path):
        root, bindir = self._root(tmp_path, self.IID)
        script = self._script(template, root)
        self._run(script, root, bindir, self.STAT_2, tmp_path / "o1.json")
        doc = self._by_name(self._run(script, root, bindir, self.STAT_1, tmp_path / "o2.json"))
        assert set(doc) == set(_SIX_METRICS)

    def test_garbage_state_file_publishes_no_cpu_line(self, template, tmp_path):
        root, bindir = self._root(tmp_path, self.IID)
        script = self._script(template, root)
        (root / "run" / "cms-fwe-host-metrics.cpu").write_text("x 0\n")
        doc = self._by_name(self._run(script, root, bindir, self.STAT_2, tmp_path / "o1.json"))
        assert set(doc) == set(_SIX_METRICS)


# ─── D7: the backstop stays ────────────────────────────────────────────────────

def test_asg_keeps_its_max_instance_lifetime_backstop(template):
    asgs = {k: v for k, v in _of_type(template, "AWS::AutoScaling::AutoScalingGroup").items()
            if k.startswith("FweASG")}
    assert asgs
    props = _props(next(iter(asgs.values())))
    assert int(props["MaxInstanceLifetime"]) == 7 * 24 * 3600
    assert "DesiredCapacity" not in props


@pytest.mark.skipif(os.environ.get("LIVE_TESTS") != "1",
                    reason="calls EventBridge PutRule; set LIVE_TESTS=1")
def test_schedule_expression_is_accepted_by_eventbridge(template):
    """A synth assertion cannot tell a valid cron from an invalid one.

    `cron(0 8 ? * ? *)` parses as six fields, reads as "daily at 08:00", and is
    rejected by EventBridge at create time — it rolled this stack back on
    2026-09-28 after every synth test passed. The only way to know the expression
    is valid is to hand it to the service, so this creates a DISABLED throwaway
    rule and deletes it. The negative control matters as much as the positive one:
    without it, a PutRule that accepted anything would make this vacuous.
    """
    import boto3
    from botocore.exceptions import ClientError

    refresh_id, _ = _refresh_fn(template)
    rules = [v for v in _of_type(template, "AWS::Events::Rule").values()
             if refresh_id in _text(_props(v).get("Targets", []))]
    expr = _props(rules[0])["ScheduleExpression"]

    events = boto3.client("events", region_name=_REGION)
    probe = "cms-fwe-host-leak-cron-probe"

    def put(expression):
        events.put_rule(Name=probe, ScheduleExpression=expression, State="DISABLED",
                        Description="throwaway cron validation probe; safe to delete")

    try:
        put(expr)
    except ClientError as exc:
        pytest.fail(f"EventBridge rejected the shipped schedule {expr!r}: {exc}")
    finally:
        try:
            events.delete_rule(Name=probe, Force=True)
        except ClientError:
            pass

    # Negative control: the expression that actually failed must still be rejected.
    with pytest.raises(ClientError):
        put("cron(0 8 ? * ? *)")
        events.delete_rule(Name=probe, Force=True)
