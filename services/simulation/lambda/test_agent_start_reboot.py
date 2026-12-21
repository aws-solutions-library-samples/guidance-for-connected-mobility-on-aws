"""Test: _agent_start reboot guard (F25.3).

When no ACTIVE ECS instance has agentConnected=True, _agent_start must check
whether each disconnected instance has running/pending ECS tasks before rebooting:

  - instance has RUNNING/PENDING tasks  → skip reboot, emit HostRebootSkipped EMF
  - instance has no running tasks        → reboot (existing behaviour)
  - listing tasks raises an exception    → skip reboot (fail closed), emit metric

Issue: 2026-10-30-dispatcher-host-reboot-stops-all-day-agents
Fix spec: .kiro/specs/2026-10-22-vehicle-data-consistency/ F25.3

Mutations caught
----------------
(Reviewer cycle-1 mutants — each applied, tests run, file restored)

Lambda mutants (simulation_lambda._has_running_tasks / _agent_start):
  L1   reads only the first page of list_tasks
       → test_pagination_stops_reboot_when_task_on_page2 (caught)
  L2   counts only lastStatus == RUNNING (PENDING not counted)
       → caught by TestRebootRefusedWhenInstanceHasRunningTasks (mock returns task arn)
  L3   desiredStatus="STOPPED"
       → test_list_tasks_uses_desired_status_running (caught)
  L3b  desiredStatus="PENDING" (ECS never matches this per the ListTasks API)
       → test_list_tasks_uses_desired_status_running (caught)
  L4   fail open on task-read error (reboot anyway)
       → TestRebootRefusedWhenTaskReadFails.test_no_reboot_on_task_read_exception
  L5   guard ignored (always reboot)
       → TestRebootRefusedWhenInstanceHasRunningTasks.test_no_reboot_when_task_present
  L6   containerInstance filter dropped from list_tasks kwargs
       → TestRebootRefusedWhenInstanceHasRunningTasks.test_list_tasks_called_with_container_instance_filter
  L7   no EMF metric on fail-closed path
       → TestRebootRefusedWhenTaskReadFails.test_emf_metric_emitted_on_task_read_failure
  L8   EMF Dimensions set to [["Stage", "InstanceId"]]
       → test_emf_directive_full_structure (caught)
  L9   EMF directive metric Name changed (e.g. "HostRebooted")
       → test_emf_directive_full_structure (caught)
  L10  EMF "Stage" value hardcoded (e.g. "prod")
       → test_emf_directive_full_structure (caught)
  L11  only the first instance examined (misses the empty one)
       → test_one_busy_one_empty_only_empty_rebooted (caught)
  L12  one busy host blocks reboot of every host
       → test_one_busy_one_empty_only_empty_rebooted (caught)

Coder mutants (verified before the first commit):
  M-R1  reboot_instances not called when no tasks
        → TestRebootAllowedWhenNoTasksRunning.test_reboot_called_when_no_tasks
  M-R2  reboot_instances called when tasks present
        → TestRebootRefusedWhenInstanceHasRunningTasks.test_no_reboot_when_task_present
  M-R3  503 returned even with connected instance (always)
        → caught by the pre-existing happy-path test in test_agent_start_order.py
  M-P1  start-path deferral check keeps reserve 2
        → test_dispatcher_one_slot_reserve in test_fwe_stagger.py
  M-P2  live_tier_cap keeps reserve 2
        → test_dispatcher_one_slot_reserve in test_fwe_stagger.py
"""
from __future__ import annotations

import json
import os
import sys
from unittest.mock import MagicMock, call, patch

import pytest

os.environ.setdefault("ECS_CLUSTER", "cms-test-simulation")
os.environ.setdefault(
    "WORKER_TASK_DEF",
    "arn:aws:ecs:us-west-2:111111111111:task-definition/cms-test-worker:1",
)
os.environ.setdefault("WORKER_SUBNETS", "subnet-aaa,subnet-bbb")
os.environ.setdefault("WORKER_SECURITY_GROUP", "sg-zzz")
os.environ.setdefault("SIMULATIONS_TABLE", "cms-test-simulations")
os.environ.setdefault("DEPLOYMENT_STAGE", "test")
os.environ.setdefault("AWS_REGION", "us-west-2")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
os.environ.setdefault("FWE_TASK_DEF", "cms-test-fwe-agent")
os.environ.setdefault("FWE_SIM_TASK_DEF", "cms-test-fwe-simulator")

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import simulation_lambda as sl  # noqa: E402

_CI_ARN  = "arn:aws:ecs:us-west-2:111:container-instance/cl/inst-abc"
_EC2_ID  = "i-0b7b3f84bf3f3c017"
_TASK_ARN = "arn:aws:ecs:us-west-2:111:task/cl/fwe-abc"
_VIN = "MRDTEST00000001"


def _base_ecs_mock() -> MagicMock:
    """ECS client pre-wired to show one disconnected instance."""
    m = MagicMock()
    m.list_container_instances.return_value = {"containerInstanceArns": [_CI_ARN]}
    m.describe_container_instances.return_value = {
        "containerInstances": [
            {
                "containerInstanceArn": _CI_ARN,
                "ec2InstanceId": _EC2_ID,
                "agentConnected": False,  # disconnected — triggers the guard
            }
        ]
    }
    return m


def _call_agent_start(monkeypatch, ecs_mock) -> dict:
    """Invoke _agent_start with the minimal wiring needed to reach the reboot guard."""
    monkeypatch.setattr(sl, "ecs", ecs_mock)
    return sl._agent_start({"vin": _VIN, "vehicleId": "VEH-TEST-001"})


# ─────────────────────────────────────────────────────────────────────────────
# Test 1: reboot REFUSED when the instance has a running/pending ECS task
# ─────────────────────────────────────────────────────────────────────────────

class TestRebootRefusedWhenInstanceHasRunningTasks:
    """When list_tasks returns a task on the instance, reboot must be skipped."""

    def test_no_reboot_when_task_present(self, monkeypatch):
        ecs_mock = _base_ecs_mock()
        # list_tasks returns one RUNNING task on this container instance
        ecs_mock.list_tasks.return_value = {"taskArns": [_TASK_ARN]}

        ec2_mock = MagicMock()
        monkeypatch.setattr(sl.boto3, "client", lambda *a, **kw: ec2_mock)

        resp = _call_agent_start(monkeypatch, ecs_mock)

        assert resp["statusCode"] == 503, (
            "_agent_start must return 503 when agentConnected=False, "
            f"got {resp['statusCode']}"
        )
        ec2_mock.reboot_instances.assert_not_called()

    def test_list_tasks_called_with_container_instance_filter(self, monkeypatch):
        """The guard queries tasks per container instance, not cluster-wide."""
        ecs_mock = _base_ecs_mock()
        ecs_mock.list_tasks.return_value = {"taskArns": [_TASK_ARN]}

        ec2_mock = MagicMock()
        monkeypatch.setattr(sl.boto3, "client", lambda *a, **kw: ec2_mock)

        _call_agent_start(monkeypatch, ecs_mock)

        calls = ecs_mock.list_tasks.call_args_list
        assert any(
            c.kwargs.get("containerInstance") == _CI_ARN
            or (c.args and _CI_ARN in str(c))
            for c in calls
        ), (
            "list_tasks must be called with containerInstance=<ci_arn> to scope "
            "the task check to the specific instance. "
            f"Actual calls: {calls}"
        )

    def test_emf_metric_emitted_when_reboot_skipped(self, monkeypatch, capsys):
        """HostRebootSkipped EMF metric is printed when a reboot is skipped."""
        ecs_mock = _base_ecs_mock()
        ecs_mock.list_tasks.return_value = {"taskArns": [_TASK_ARN]}

        ec2_mock = MagicMock()
        monkeypatch.setattr(sl.boto3, "client", lambda *a, **kw: ec2_mock)

        _call_agent_start(monkeypatch, ecs_mock)

        captured = capsys.readouterr()
        lines = [l for l in captured.out.splitlines() if "HostRebootSkipped" in l]
        assert lines, (
            "Expected an EMF JSON line with 'HostRebootSkipped' to be printed. "
            "Got stdout: " + repr(captured.out)
        )
        emf = json.loads(lines[0])
        assert emf.get("HostRebootSkipped", 0) > 0, (
            f"HostRebootSkipped must be > 0; got {emf}"
        )
        assert emf.get("_aws", {}).get("CloudWatchMetrics", [{}])[0].get("Namespace") == "FWE/Cluster", (
            "HostRebootSkipped metric must be in the FWE/Cluster namespace"
        )


# ─────────────────────────────────────────────────────────────────────────────
# Test 2: reboot ALLOWED when the instance has no running/pending tasks
# ─────────────────────────────────────────────────────────────────────────────

class TestRebootAllowedWhenNoTasksRunning:
    """When list_tasks returns empty, the disconnected instance may be rebooted."""

    def test_reboot_called_when_no_tasks(self, monkeypatch):
        ecs_mock = _base_ecs_mock()
        # No running tasks on this instance
        ecs_mock.list_tasks.return_value = {"taskArns": []}

        ec2_mock = MagicMock()
        monkeypatch.setattr(sl.boto3, "client", lambda *a, **kw: ec2_mock)

        resp = _call_agent_start(monkeypatch, ecs_mock)

        assert resp["statusCode"] == 503, resp  # still a retryable 503
        ec2_mock.reboot_instances.assert_called_once_with(InstanceIds=[_EC2_ID])

    def test_no_emf_when_reboot_executed(self, monkeypatch, capsys):
        """No HostRebootSkipped metric when the instance is legitimately rebooted."""
        ecs_mock = _base_ecs_mock()
        ecs_mock.list_tasks.return_value = {"taskArns": []}

        ec2_mock = MagicMock()
        monkeypatch.setattr(sl.boto3, "client", lambda *a, **kw: ec2_mock)

        _call_agent_start(monkeypatch, ecs_mock)

        captured = capsys.readouterr()
        skipped_lines = [l for l in captured.out.splitlines() if "HostRebootSkipped" in l]
        assert not skipped_lines, (
            "HostRebootSkipped must NOT be emitted when the reboot proceeds. "
            "Got: " + repr(skipped_lines)
        )


# ─────────────────────────────────────────────────────────────────────────────
# Test 3: reboot REFUSED when listing tasks raises (fail closed)
# ─────────────────────────────────────────────────────────────────────────────

class TestRebootRefusedWhenTaskReadFails:
    """If list_tasks raises, the guard falls closed: no reboot, metric emitted."""

    def test_no_reboot_on_task_read_exception(self, monkeypatch):
        ecs_mock = _base_ecs_mock()
        ecs_mock.list_tasks.side_effect = Exception("ECS throttling / timeout")

        ec2_mock = MagicMock()
        monkeypatch.setattr(sl.boto3, "client", lambda *a, **kw: ec2_mock)

        resp = _call_agent_start(monkeypatch, ecs_mock)

        assert resp["statusCode"] == 503, resp
        ec2_mock.reboot_instances.assert_not_called()

    def test_emf_metric_emitted_on_task_read_failure(self, monkeypatch, capsys):
        """HostRebootSkipped is still emitted when the task read fails."""
        ecs_mock = _base_ecs_mock()
        ecs_mock.list_tasks.side_effect = Exception("ECS timeout")

        ec2_mock = MagicMock()
        monkeypatch.setattr(sl.boto3, "client", lambda *a, **kw: ec2_mock)

        _call_agent_start(monkeypatch, ecs_mock)

        captured = capsys.readouterr()
        lines = [l for l in captured.out.splitlines() if "HostRebootSkipped" in l]
        assert lines, (
            "HostRebootSkipped EMF metric must be emitted on task-read failure "
            "(fail closed). stdout: " + repr(captured.out)
        )


# ─────────────────────────────────────────────────────────────────────────────
# Warning 1: 503 message must NOT claim reboot when skip occurred
# ─────────────────────────────────────────────────────────────────────────────

class TestSkipPathErrorMessage:
    """Warning 1: skip-path 503 error must not say 'being rebooted'."""

    def test_skip_path_error_does_not_say_being_rebooted(self, monkeypatch):
        """When the reboot is skipped (running tasks), error must not mention 'being rebooted'.

        The old message always said 'Instance is being rebooted' even when no
        reboot happened — misleading users who retried expecting a fresh host.
        """
        ecs_mock = _base_ecs_mock()
        ecs_mock.list_tasks.return_value = {"taskArns": [_TASK_ARN]}

        ec2_mock = MagicMock()
        monkeypatch.setattr(sl.boto3, "client", lambda *a, **kw: ec2_mock)

        resp = _call_agent_start(monkeypatch, ecs_mock)

        assert resp["statusCode"] == 503
        body = json.loads(resp["body"])
        error = body.get("error", "")
        assert "being rebooted" not in error, (
            "skip-path 503 error must NOT say 'being rebooted' (nothing was rebooted). "
            f"Got error: {error!r}"
        )
        assert body.get("retryable") is True

    def test_reboot_path_error_says_being_rebooted(self, monkeypatch):
        """When the reboot IS issued, error should mention 'being rebooted'."""
        ecs_mock = _base_ecs_mock()
        ecs_mock.list_tasks.return_value = {"taskArns": []}  # no tasks → reboot

        ec2_mock = MagicMock()
        monkeypatch.setattr(sl.boto3, "client", lambda *a, **kw: ec2_mock)

        resp = _call_agent_start(monkeypatch, ecs_mock)

        assert resp["statusCode"] == 503
        body = json.loads(resp["body"])
        error = body.get("error", "")
        assert "being rebooted" in error, (
            "reboot-path 503 error must say 'being rebooted' (a reboot was issued). "
            f"Got error: {error!r}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# Warning 2 (L1): pagination — must follow nextToken
# ─────────────────────────────────────────────────────────────────────────────

class TestPagination:
    """L1: _has_running_tasks must follow nextToken pages.

    Mutant L1: reads only the first page → misses a task on page 2 → reboots
    the busy host (stops active all-day agents). This is the original defect.
    """

    def test_pagination_stops_reboot_when_task_on_page2(self, monkeypatch):
        """Page 1 returns empty taskArns but nextToken; page 2 has a task.

        The guard must fetch both pages, find the task, and refuse the reboot.
        L1 mutant (reads only first page): sees [] → reboots → assertion fails.
        """
        ecs_mock = _base_ecs_mock()

        page_calls: list[dict] = []

        def _paged_list_tasks(**kwargs):
            page_calls.append(dict(kwargs))
            if "nextToken" not in kwargs:
                # Page 1: no tasks yet, but more pages exist
                return {"taskArns": [], "nextToken": "tok-page2"}
            # Page 2: the task is here
            return {"taskArns": [_TASK_ARN]}

        ecs_mock.list_tasks.side_effect = _paged_list_tasks

        ec2_mock = MagicMock()
        monkeypatch.setattr(sl.boto3, "client", lambda *a, **kw: ec2_mock)

        resp = _call_agent_start(monkeypatch, ecs_mock)

        assert resp["statusCode"] == 503
        ec2_mock.reboot_instances.assert_not_called(), (
            "Reboot must be refused when a task appears on page 2 of list_tasks. "
            "L1 mutant (reads only first page): page 1 is empty → reboot proceeds → fails."
        )
        assert len(page_calls) == 2, (
            f"list_tasks must be called twice (page 1 then page 2 via nextToken); "
            f"got {len(page_calls)} call(s): {page_calls}. "
            "L1 mutant: only 1 call → nextToken not followed → fails."
        )


# ─────────────────────────────────────────────────────────────────────────────
# Warning 3 (L3/L3b): desiredStatus must be "RUNNING"
# ─────────────────────────────────────────────────────────────────────────────

class TestDesiredStatusPinned:
    """L3/L3b: list_tasks must use desiredStatus='RUNNING', not 'STOPPED' or 'PENDING'.

    ECS ListTasks with desiredStatus='RUNNING' matches both RUNNING and PENDING
    tasks (per the AWS API reference).  Using 'STOPPED' or 'PENDING' misses
    active tasks, making the guard treat a busy host as empty.
    """

    def test_list_tasks_uses_desired_status_running(self, monkeypatch):
        """desiredStatus must be 'RUNNING'; any other value misses tasks and triggers a reboot.

        Test mechanism: the mock returns tasks ONLY when desiredStatus='RUNNING'.
        L3 (desiredStatus='STOPPED'): returns [] → no tasks → reboot proceeds → fails.
        L3b (desiredStatus='PENDING'): returns [] → no tasks → reboot proceeds → fails.
        """
        ecs_mock = _base_ecs_mock()

        def _strict_list_tasks(**kwargs):
            """Return tasks only when called with the correct desiredStatus."""
            if kwargs.get("desiredStatus") != "RUNNING":
                # Wrong status → ECS would return no matching tasks → guard fails
                return {"taskArns": []}
            return {"taskArns": [_TASK_ARN]}

        ecs_mock.list_tasks.side_effect = _strict_list_tasks

        ec2_mock = MagicMock()
        monkeypatch.setattr(sl.boto3, "client", lambda *a, **kw: ec2_mock)

        resp = _call_agent_start(monkeypatch, ecs_mock)

        assert resp["statusCode"] == 503
        ec2_mock.reboot_instances.assert_not_called(), (
            "list_tasks must use desiredStatus='RUNNING'. "
            "L3 (desiredStatus='STOPPED'): list_tasks returns [] → guard thinks no tasks → "
            "reboot_instances called → assertion fails. "
            "L3b (desiredStatus='PENDING'): same outcome."
        )
        # Confirm the mock saw desiredStatus='RUNNING'
        calls = ecs_mock.list_tasks.call_args_list
        assert any(
            c.kwargs.get("desiredStatus") == "RUNNING"
            for c in calls
        ), (
            f"list_tasks must be called with desiredStatus='RUNNING'. "
            f"Actual calls: {calls}"
        )


# ─────────────────────────────────────────────────────────────────────────────
# Warning 4 (L8-L10): full EMF directive structure
# Warning 4 (S1-S2 are covered in test_simulation_stack_fwe_host_leak.py)
# ─────────────────────────────────────────────────────────────────────────────

class TestEmfDirectiveFullStructure:
    """L8-L10: EMF directive must have the exact Namespace/Dimensions/Metrics/Stage.

    Three mutants survive the coarser assertions in TestRebootRefusedWhenInstanceHasRunningTasks:
      L8  Dimensions [["Stage", "InstanceId"]] → metric identity changes, alarm misses it
      L9  Metrics[0].Name changed              → alarm's MetricName no longer matches
      L10 Stage value hardcoded (not STAGE)    → dimension value mismatches the alarm
    All are caught here by asserting the exact directive structure.
    """

    def _get_emf_line(self, capsys) -> dict:
        captured = capsys.readouterr()
        lines = [l for l in captured.out.splitlines() if "HostRebootSkipped" in l]
        assert lines, (
            "Expected an EMF JSON line with 'HostRebootSkipped'. "
            "stdout: " + repr(captured.out)
        )
        return json.loads(lines[0])

    def test_emf_namespace_is_fwe_cluster(self, monkeypatch, capsys):
        """Namespace must be 'FWE/Cluster' (consistent with orphan/stale alarm namespace)."""
        ecs_mock = _base_ecs_mock()
        ecs_mock.list_tasks.return_value = {"taskArns": [_TASK_ARN]}
        monkeypatch.setattr(sl.boto3, "client", lambda *a, **kw: MagicMock())
        _call_agent_start(monkeypatch, ecs_mock)
        emf = self._get_emf_line(capsys)
        ns = emf.get("_aws", {}).get("CloudWatchMetrics", [{}])[0].get("Namespace")
        assert ns == "FWE/Cluster", f"Namespace must be 'FWE/Cluster'; got {ns!r}"

    def test_emf_dimensions_is_stage_only(self, monkeypatch, capsys):
        """Dimensions must be exactly [['Stage']], not [['Stage', 'InstanceId']] etc.

        L8 mutant adds InstanceId to the dimension set → CloudWatch publishes under
        a different metric identity → the alarm (which watches only Stage) never fires.
        """
        ecs_mock = _base_ecs_mock()
        ecs_mock.list_tasks.return_value = {"taskArns": [_TASK_ARN]}
        monkeypatch.setattr(sl.boto3, "client", lambda *a, **kw: MagicMock())
        _call_agent_start(monkeypatch, ecs_mock)
        emf = self._get_emf_line(capsys)
        dims = emf.get("_aws", {}).get("CloudWatchMetrics", [{}])[0].get("Dimensions")
        assert dims == [["Stage"]], (
            f"Dimensions must be [['Stage']]; got {dims!r}. "
            "L8 mutant: [['Stage', 'InstanceId']] → alarm never fires."
        )

    def test_emf_metric_name_is_host_reboot_skipped(self, monkeypatch, capsys):
        """Metrics[0].Name must be 'HostRebootSkipped' to match the alarm's MetricName.

        L9 mutant: renames the metric (e.g. 'HostRebooted') → the alarm watches
        'HostRebootSkipped' which never gets a datapoint → alarm never fires.
        """
        ecs_mock = _base_ecs_mock()
        ecs_mock.list_tasks.return_value = {"taskArns": [_TASK_ARN]}
        monkeypatch.setattr(sl.boto3, "client", lambda *a, **kw: MagicMock())
        _call_agent_start(monkeypatch, ecs_mock)
        emf = self._get_emf_line(capsys)
        metric_name = (
            emf.get("_aws", {})
               .get("CloudWatchMetrics", [{}])[0]
               .get("Metrics", [{}])[0]
               .get("Name")
        )
        assert metric_name == "HostRebootSkipped", (
            f"Metrics[0].Name must be 'HostRebootSkipped'; got {metric_name!r}. "
            "L9 mutant: name changed → alarm never fires."
        )

    def test_emf_stage_value_matches_deployment_stage(self, monkeypatch, capsys):
        """'Stage' field value must equal sl.STAGE (DEPLOYMENT_STAGE env var).

        L10 mutant: hardcodes 'prod' → dimension value mismatches the alarm
        (which was synthesized with the actual stage) → alarm never fires.
        """
        ecs_mock = _base_ecs_mock()
        ecs_mock.list_tasks.return_value = {"taskArns": [_TASK_ARN]}
        monkeypatch.setattr(sl.boto3, "client", lambda *a, **kw: MagicMock())
        _call_agent_start(monkeypatch, ecs_mock)
        emf = self._get_emf_line(capsys)
        stage_val = emf.get("Stage")
        assert stage_val == sl.STAGE, (
            f"EMF 'Stage' must equal sl.STAGE={sl.STAGE!r}; got {stage_val!r}. "
            "L10 mutant: hardcoded value → dimension mismatch → alarm never fires."
        )


# ─────────────────────────────────────────────────────────────────────────────
# Warning 5 (L11/L12): two-instance test — per-instance guard
# ─────────────────────────────────────────────────────────────────────────────

_CI_ARN_2 = "arn:aws:ecs:us-west-2:111:container-instance/cl/inst-def"
_EC2_ID_2 = "i-0deadbeef00000def"
_TASK_ARN_2 = "arn:aws:ecs:us-west-2:111:task/cl/fwe-def"


class TestMultipleInstances:
    """L11/L12: each container instance is checked independently.

    The FWE ASG max_capacity=3 (simulation_stack.py:714), so two hosts can be
    ACTIVE together during the host refresh cycle.
    """

    def _two_instance_ecs_mock(self) -> MagicMock:
        m = MagicMock()
        m.list_container_instances.return_value = {
            "containerInstanceArns": [_CI_ARN, _CI_ARN_2],
        }
        m.describe_container_instances.return_value = {
            "containerInstances": [
                {
                    "containerInstanceArn": _CI_ARN,
                    "ec2InstanceId": _EC2_ID,
                    "agentConnected": False,
                },
                {
                    "containerInstanceArn": _CI_ARN_2,
                    "ec2InstanceId": _EC2_ID_2,
                    "agentConnected": False,
                },
            ]
        }
        return m

    def test_one_busy_one_empty_only_empty_rebooted(self, monkeypatch, capsys):
        """One busy instance (has tasks) and one empty: only the empty instance is rebooted.

        L11 mutant (only first instance examined): if first is busy, no instance
            is checked further → reboot_instances never called → assertion fails.
        L12 mutant (one busy blocks all): one busy → neither rebooted →
            reboot_instances never called → assertion fails.
        Also verifies HostRebootSkipped == 1 (one skip, one reboot) — pins
        the 'counted per skipped host' requirement.
        """
        ecs_mock = self._two_instance_ecs_mock()

        def _per_instance_tasks(**kwargs):
            ci = kwargs.get("containerInstance", "")
            if ci == _CI_ARN:
                return {"taskArns": [_TASK_ARN]}   # busy: has running task
            return {"taskArns": []}                  # empty: safe to reboot

        ecs_mock.list_tasks.side_effect = _per_instance_tasks

        ec2_mock = MagicMock()
        monkeypatch.setattr(sl.boto3, "client", lambda *a, **kw: ec2_mock)

        _call_agent_start(monkeypatch, ecs_mock)

        ec2_mock.reboot_instances.assert_called_once_with(InstanceIds=[_EC2_ID_2]), (
            "Only the empty instance (_EC2_ID_2) must be rebooted. "
            "L11 (only first instance examined): stops after busy first → never reboot → fails. "
            f"L12 (one busy blocks all): blocks reboot of _EC2_ID_2 too → never reboot → fails. "
            f"Actual calls: {ec2_mock.reboot_instances.call_args_list}"
        )

        # HostRebootSkipped == 1 (the busy instance was skipped)
        captured = capsys.readouterr()
        skipped_lines = [l for l in captured.out.splitlines() if "HostRebootSkipped" in l]
        assert skipped_lines, (
            "HostRebootSkipped EMF must be emitted when at least one instance is skipped."
        )
        emf = json.loads(skipped_lines[0])
        assert emf.get("HostRebootSkipped") == 1, (
            f"HostRebootSkipped must be 1 (one skipped, one rebooted); "
            f"got {emf.get('HostRebootSkipped')}. "
            "Pins 'counted per skipped host': the value is the count of skips, not a flag."
        )

    def test_both_instances_busy_both_skipped(self, monkeypatch, capsys):
        """Both busy: reboot_instances never called, HostRebootSkipped == 2."""
        ecs_mock = self._two_instance_ecs_mock()
        ecs_mock.list_tasks.return_value = {"taskArns": [_TASK_ARN]}  # both have tasks

        ec2_mock = MagicMock()
        monkeypatch.setattr(sl.boto3, "client", lambda *a, **kw: ec2_mock)

        _call_agent_start(monkeypatch, ecs_mock)

        ec2_mock.reboot_instances.assert_not_called()

        captured = capsys.readouterr()
        lines = [l for l in captured.out.splitlines() if "HostRebootSkipped" in l]
        assert lines
        emf = json.loads(lines[0])
        assert emf.get("HostRebootSkipped") == 2, (
            f"HostRebootSkipped must be 2 when both instances are skipped; "
            f"got {emf.get('HostRebootSkipped')}"
        )
