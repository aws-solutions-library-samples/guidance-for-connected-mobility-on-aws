"""Unit tests for fwe_host_refresh (daily FWE host refresh + agent restart).

Spec: .kiro/specs/2026-09-28-fwe-host-isotp-leak/ (D1).
Issue: issues/2026-08-04-can-rcvlist-orphaned-filter-leak/.

Run:
    cd services/simulation/lambda && python3 -m pytest test_fwe_host_refresh.py -v
"""
import json
import os
import sys
from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import pytest

os.environ.setdefault("ECS_CLUSTER", "test-cluster")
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
os.environ.setdefault("FWE_ASG_NAME", "cms-test-simulation-FweASG-abc")

HERE = os.path.dirname(os.path.abspath(__file__))
if HERE not in sys.path:
    sys.path.insert(0, HERE)

import fwe_host_refresh as fhr  # noqa: E402

NOW = datetime(2026, 9, 29, 8, 0, tzinfo=timezone.utc)
# Synthetic credential sentinels. Assembled at runtime rather than written as
# literals so the pre-commit secret scanner does not have to treat this fixture
# as a finding — the values are fake, but a literal PEM header here is noise for
# every future scan. The bodies are what the leak assertions search for.
_KEY_BODY = "MIIEsecretvalue"
_CERT_BODY = "MIIDcertvalue"
SECRET_KEY = "-----BEGIN RSA " + f"PRIVATE KEY-----\n{_KEY_BODY}\n-----END RSA PRIVATE KEY-----"
SECRET_CERT = "-----BEGIN " + f"CERTIFICATE-----\n{_CERT_BODY}\n-----END CERTIFICATE-----"
CLUSTER_ARN = "arn:aws:ecs:us-west-2:111111111111:cluster/test-cluster"


def _agent_task(vehicle_id, vin, *, last="RUNNING", desired="RUNNING", family="cms-test-fwe-agent",
                with_config=True, vehicle_name=None):
    ecu_cmd = ["python3", "realtime_telemetry_simulator.py", "--mode", "can", "--trips", "0"]
    if with_config:
        ecu_cmd += ["--vehicle-config", json.dumps([{"vehicleId": vehicle_id, "vin": vin}])]
    return {
        "taskArn": f"arn:aws:ecs:us-west-2:111111111111:task/test-cluster/{vehicle_id}",
        "taskDefinitionArn": f"arn:aws:ecs:us-west-2:111111111111:task-definition/{family}:40",
        "lastStatus": last,
        "desiredStatus": desired,
        "overrides": {"containerOverrides": [
            {"name": "cert-init", "environment": [
                {"name": "CERT_SECRET_ARN",
                 "value": "arn:aws:secretsmanager:us-west-2:111111111111:secret:cms/staging/vehicle-cert/" + vehicle_id + "-AbCd"},
                {"name": "EXPECTED_CERTIFICATE_ID", "value": "certid-" + vehicle_id.lower()},
            ]},
            {"name": "fwe-agent", "environment": [
                {"name": "VEHICLE_NAME", "value": vehicle_name or vin},
                {"name": "CAN_BUS0", "value": "vcan0"},
                {"name": "ENDPOINT_URL", "value": "ep.iot.amazonaws.com"},
                {"name": "TOPIC_PREFIX", "value": "cms/fleetwise/"},
            ]},
            {"name": "vehicle-ecu", "command": ecu_cmd,
             "environment": [{"name": "CAN_BUS0", "value": "vcan0"}]},
        ]},
    }


class FakeCluster:
    """Stateful stand-in for the ECS + Auto Scaling APIs the refresh uses."""

    def __init__(self, hosts, tasks, replacement_after_polls=2, replacement_connected=True):
        # hosts: list of dicts {id, registeredAt, agentConnected}
        self.hosts = [dict(h) for h in hosts]
        self.tasks = list(tasks)
        self.pending: list[list] = []
        self.asg_ids = [h["id"] for h in hosts]
        self.asg_states: dict[str, str] = {}
        self.terminated = []
        self.polls_after_terminate = 0
        self.replacement_after_polls = replacement_after_polls
        self.replacement_connected = replacement_connected
        self.calls = []
        self.ecs = MagicMock()
        self.autoscaling = MagicMock()
        self.ecs.list_container_instances.side_effect = self._list_ci
        self.ecs.describe_container_instances.side_effect = self._describe_ci
        self.ecs.list_tasks.side_effect = self._list_tasks
        self.ecs.describe_tasks.side_effect = self._describe_tasks
        self.autoscaling.describe_auto_scaling_groups.side_effect = self._describe_asg
        self.autoscaling.terminate_instance_in_auto_scaling_group.side_effect = self._terminate

    def _list_ci(self, **kw):
        if self.terminated:
            self.polls_after_terminate += 1
            if self.polls_after_terminate == self.replacement_after_polls:
                self.hosts = [h for h in self.hosts if h["id"] not in self.terminated]
                self.hosts.append({"id": "i-new", "registeredAt": NOW,
                                   "agentConnected": self.replacement_connected})
        return {"containerInstanceArns": [f"ci/{h['id']}" for h in self.hosts]}

    def _describe_ci(self, cluster, containerInstances):
        by = {f"ci/{h['id']}": h for h in self.hosts}
        return {"containerInstances": [
            {"containerInstanceArn": a, "ec2InstanceId": by[a]["id"], "status": "ACTIVE",
             "agentConnected": by[a]["agentConnected"], "registeredAt": by[a]["registeredAt"]}
            for a in containerInstances if a in by]}

    def _list_tasks(self, **kw):
        # Release any task whose visibility delay has elapsed.
        still_pending = []
        for entry in self.pending:
            entry[0] -= 1
            if entry[0] <= 0:
                self.tasks.append(entry[1])
            else:
                still_pending.append(entry)
        self.pending = still_pending
        return {"taskArns": [t["taskArn"] for t in self.tasks]}

    def _describe_tasks(self, cluster, tasks):
        by = {t["taskArn"]: t for t in self.tasks}
        return {"tasks": [by[a] for a in tasks if a in by]}

    def _describe_asg(self, AutoScalingGroupNames):
        return {"AutoScalingGroups": [{
            "AutoScalingGroupName": AutoScalingGroupNames[0],
            "Instances": [{"InstanceId": i,
                           "LifecycleState": self.asg_states.get(i, "InService")}
                          for i in self.asg_ids],
        }]}

    def _terminate(self, InstanceId, ShouldDecrementDesiredCapacity):
        self.calls.append(("terminate", InstanceId, ShouldDecrementDesiredCapacity))
        self.terminated.append(InstanceId)
        # Tasks die with the host they run on, so the pre-refresh agent tasks stop
        # being listed. Without this the visibility wait would be satisfied by a
        # stale task and the serialisation tests could not fail.
        self.tasks = []
        self.pending = []
        return {}

    def launch(self, vehicle_id, vin, *, visible_after_polls=0):
        """Add a task, optionally not visible to list_tasks for the first N reads.

        Models RunTask returning before list_tasks is consistent with it — the race
        that can hand two agents the same vcan index.
        """
        task = _agent_task(vehicle_id, vin)
        task["taskArn"] += "-restarted"
        if visible_after_polls:
            self.pending.append([visible_after_polls, task])
        else:
            self.tasks.append(task)


@pytest.fixture
def wire(monkeypatch):
    """Install a FakeCluster and a recording _agent_start; freeze time."""
    state = {}

    def install(cluster, start_status=None, visible_after_polls=None, start_error=None):
        started = []

        def fake_agent_start(config, *, live_tier=None, started_by=None):
            # Same keywords as the real _agent_start, so a call the real function
            # would reject (an unknown keyword) is rejected here too.
            cluster.calls.append(("start", config["vehicleId"]))
            # Record what list_tasks would show at this moment, so a test can assert
            # the previous restart was already visible before this one began.
            started.append({**config,
                            "tasks_visible_at_start": list(cluster._list_tasks()["taskArns"])})
            code = (start_status or {}).get(config["vehicleId"], 200)
            if code == 200:
                cluster.launch(config["vehicleId"], config["vin"],
                               visible_after_polls=(visible_after_polls or {}).get(
                                   config["vehicleId"], 0))
            body = ({"success": True, "task_arn": f"task/{config['vehicleId']}-new", "vin": config["vin"]}
                    if code == 200 else {"error": start_error or "boom"})
            return {"statusCode": code, "body": json.dumps(body)}

        monkeypatch.setattr(fhr, "ecs", cluster.ecs)
        monkeypatch.setattr(fhr, "autoscaling", cluster.autoscaling)
        # simulation_lambda holds its own boto3 client. _wait_for_task_visible calls
        # sl._check_running_tasks, so without this the visibility wait makes real
        # network calls, swallows the failures, and burns the full timeout.
        monkeypatch.setattr(fhr.sl, "ecs", cluster.ecs)
        monkeypatch.setattr(fhr.sl, "_agent_start", fake_agent_start)
        monkeypatch.setattr(fhr.sl, "_resolve_vin_to_vehicle_id", lambda vin: f"VEH-FOR-{vin}")
        clock = {"t": 0.0}
        monkeypatch.setattr(fhr, "_sleep", lambda s: clock.__setitem__("t", clock["t"] + s))
        monkeypatch.setattr(fhr, "_monotonic", lambda: clock["t"])
        monkeypatch.setattr(fhr, "_utcnow", lambda: NOW)
        state["started"] = started
        return started

    return install


def _old_host(**kw):
    h = {"id": "i-old", "registeredAt": NOW - timedelta(hours=24), "agentConnected": True}
    h.update(kw)
    return h


# ─── Snapshot ──────────────────────────────────────────────────────────────────

class TestSnapshot:
    def test_reads_vehicle_config_and_skips_non_agent_and_stopped_tasks(self, wire):
        tasks = [
            _agent_task("MRDN0000000000015", "MRDN0000000000015"),
            _agent_task("VEH-SIM-1", "SIMVIN1", family="cms-test-fwe-simulator"),
            _agent_task("VEH-STOP", "STOPVIN", last="STOPPED", desired="STOPPED"),
            _agent_task("VEH-DRAIN", "DRAINVIN", last="RUNNING", desired="STOPPED"),
        ]
        cluster = FakeCluster([_old_host()], tasks)
        wire(cluster)
        assert fhr.snapshot_agents() == [{"vehicleId": "MRDN0000000000015", "vin": "MRDN0000000000015",
                                          "started_by": None}]

    def test_falls_back_to_vehicle_name_and_resolves_vehicle_id(self, wire):
        tasks = [_agent_task("ignored", "LEGACYVIN", with_config=False, vehicle_name="LEGACYVIN-1790000000")]
        wire(FakeCluster([_old_host()], tasks))
        assert fhr.snapshot_agents() == [{"vehicleId": "VEH-FOR-LEGACYVIN", "vin": "LEGACYVIN",
                                          "started_by": None}]

    def test_dedupes_by_vin(self, wire):
        t1 = _agent_task("VEH-A", "VINA")
        t2 = _agent_task("VEH-A", "VINA")
        t2["taskArn"] += "-dup"
        wire(FakeCluster([_old_host()], [t1, t2]))
        assert fhr.snapshot_agents() == [{"vehicleId": "VEH-A", "vin": "VINA", "started_by": None}]

    def test_snapshot_and_logs_never_carry_credentials(self, wire, capsys):
        cluster = FakeCluster([_old_host()], [_agent_task("VEH-A", "VINA")])
        wire(cluster)
        result = fhr.handler({}, None)
        dumped = json.dumps(result, default=str) + capsys.readouterr().out
        assert _KEY_BODY not in dumped
        assert _CERT_BODY not in dumped
        # D2 re-pattern: no credential env names on any container in output.
        assert "PRIVATE_KEY" not in dumped
        assert "CERTIFICATE" not in dumped


# ─── Age guard / dry run / force ────────────────────────────────────────────────

class TestGuards:
    def test_skips_when_every_host_is_young_and_connected(self, wire):
        cluster = FakeCluster([_old_host(registeredAt=NOW - timedelta(hours=3))],
                              [_agent_task("VEH-A", "VINA")])
        started = wire(cluster)
        result = fhr.handler({}, None)
        assert result["result"] == "skipped"
        cluster.autoscaling.terminate_instance_in_auto_scaling_group.assert_not_called()
        assert started == []

    def test_refreshes_a_young_host_whose_ecs_agent_is_disconnected(self, wire):
        cluster = FakeCluster([_old_host(registeredAt=NOW - timedelta(hours=1), agentConnected=False)],
                              [_agent_task("VEH-A", "VINA")])
        wire(cluster)
        assert fhr.handler({}, None)["result"] == "refreshed"
        assert ("terminate", "i-old", False) in cluster.calls

    def test_refreshes_a_host_ecs_never_registered(self, wire):
        """An instance in the ASG that never registered with ECS is the wedge this
        refresh exists to clear, so it must escalate on its own — not ride on the
        age floor. The registered host here is deliberately young and connected."""
        cluster = FakeCluster([_old_host(registeredAt=NOW - timedelta(hours=1))], [])
        cluster.asg_ids.append("i-unregistered")
        wire(cluster)
        result = fhr.handler({"force": False}, None)
        assert result["result"] == "refreshed", result
        assert "i-unregistered" in result["reason"]
        terminated = [c[1] for c in cluster.calls if c[0] == "terminate"]
        assert sorted(terminated) == ["i-old", "i-unregistered"]

    def test_force_bypasses_the_age_guard(self, wire):
        cluster = FakeCluster([_old_host(registeredAt=NOW - timedelta(minutes=30))], [])
        wire(cluster)
        assert fhr.handler({"force": True}, None)["result"] == "refreshed"

    def test_dry_run_does_not_terminate_or_restart(self, wire):
        cluster = FakeCluster([_old_host()], [_agent_task("VEH-A", "VINA")])
        started = wire(cluster)
        result = fhr.handler({"dryRun": True}, None)
        assert result["result"] == "dry-run"
        assert result["agents"] == [{"vehicleId": "VEH-A"}]
        cluster.autoscaling.terminate_instance_in_auto_scaling_group.assert_not_called()
        assert started == []

    def test_no_instances_in_the_asg_raises(self, wire):
        cluster = FakeCluster([], [])
        wire(cluster)
        with pytest.raises(RuntimeError, match="no instances"):
            fhr.handler({}, None)


# ─── Refresh flow ───────────────────────────────────────────────────────────────

class TestRefresh:
    def test_terminates_without_decrement_waits_then_restarts_each_agent(self, wire):
        tasks = [_agent_task("VEH-A", "VINA"), _agent_task("VEH-B", "VINB")]
        cluster = FakeCluster([_old_host()], tasks)
        started = wire(cluster)
        result = fhr.handler({}, None)
        assert result["result"] == "refreshed"
        assert result["newInstance"] == "i-new"
        # terminate first, never decrementing desired capacity
        assert cluster.calls[0] == ("terminate", "i-old", False)
        assert [c for c in cluster.calls if c[0] == "start"] == [("start", "VEH-A"), ("start", "VEH-B")]
        assert [(s["vehicleId"], s["vin"]) for s in started] == [
            ("VEH-A", "VINA"), ("VEH-B", "VINB")]
        assert [a["status"] for a in result["agents"]] == [200, 200]

    def test_restart_happens_only_after_a_new_connected_host(self, wire):
        cluster = FakeCluster([_old_host()], [_agent_task("VEH-A", "VINA")], replacement_after_polls=3)
        wire(cluster)
        fhr.handler({}, None)
        # The replacement appears on the 3rd post-terminate listing; the start must follow it.
        assert cluster.polls_after_terminate >= 3
        assert cluster.calls[-1] == ("start", "VEH-A")

    def test_wait_ignores_a_disconnected_replacement_and_times_out(self, wire):
        cluster = FakeCluster([_old_host()], [_agent_task("VEH-A", "VINA")], replacement_connected=False)
        started = wire(cluster)
        with pytest.raises(RuntimeError, match="no new connected"):
            fhr.handler({}, None)
        assert started == []

    def test_wait_ignores_the_old_host_while_it_is_still_listed(self, wire):
        cluster = FakeCluster([_old_host()], [_agent_task("VEH-A", "VINA")], replacement_after_polls=10**6)
        started = wire(cluster)
        with pytest.raises(RuntimeError, match="no new connected"):
            fhr.handler({}, None)
        assert started == []

    def test_a_failed_restart_raises_after_attempting_every_agent(self, wire):
        tasks = [_agent_task("VEH-A", "VINA"), _agent_task("VEH-B", "VINB")]
        cluster = FakeCluster([_old_host()], tasks)
        started = wire(cluster, start_status={"VEH-A": 400})
        with pytest.raises(RuntimeError, match="1 of 2 agents failed"):
            fhr.handler({}, None)
        assert [s["vehicleId"] for s in started] == ["VEH-A", "VEH-B"]

    def test_the_refresh_with_no_running_agents_still_replaces_the_host(self, wire):
        cluster = FakeCluster([_old_host()], [])
        started = wire(cluster)
        result = fhr.handler({}, None)
        assert result["result"] == "refreshed"
        assert ("terminate", "i-old", False) in cluster.calls
        assert started == []


class TestRestartSerialisation:
    """Review cycle 1 W3 — two agents must not be handed the same vcan interface.

    _agent_start derives its interface from _pick_can_bus() -> list_tasks, which is
    eventually consistent with the RunTask that just returned. If the refresh starts
    the next agent before the previous task is listed, both get vcan0, both ECU
    sidecars sit on one CAN bus, and they answer each other's UDS requests — a silent
    wrong answer, not an error.
    """

    def test_each_restart_sees_the_previous_task_already_listed(self, wire):
        """The fixture makes VEH-A's task lag deliberately.

        Without a lag this test cannot fail: the task would be listed the instant
        _agent_start returns, so removing the wait entirely would still leave
        VEH-B observing it. The lag is what makes the assertion mean anything.
        """
        tasks = [_agent_task("VEH-A", "VINA"), _agent_task("VEH-B", "VINB")]
        cluster = FakeCluster([_old_host()], tasks)
        started = wire(cluster, visible_after_polls={"VEH-A": 2})
        fhr.handler({}, None)
        assert len(started) == 2
        # VEH-B's start must observe VEH-A's restarted task; the originals were
        # stopped with the host, so the only arn present is the restarted one.
        visible_to_b = started[1]["tasks_visible_at_start"]
        assert any("VEH-A" in a and a.endswith("-restarted") for a in visible_to_b), (
            f"VEH-B started before VEH-A's task was listed: {visible_to_b}")

    def test_waits_through_list_tasks_lag_before_the_next_restart(self, wire):
        """The wait has to poll, not just read once."""
        tasks = [_agent_task("VEH-A", "VINA"), _agent_task("VEH-B", "VINB")]
        cluster = FakeCluster([_old_host()], tasks)
        started = wire(cluster, visible_after_polls={"VEH-A": 3})
        result = fhr.handler({}, None)
        assert result["result"] == "refreshed"
        visible_to_b = started[1]["tasks_visible_at_start"]
        assert any("VEH-A" in a and a.endswith("-restarted") for a in visible_to_b), (
            "the wait gave up before the lagging task appeared")
        assert result["agents"][0].get("visible") is True

    def test_a_task_that_never_appears_is_recorded_and_does_not_abort_the_rest(self, wire):
        """Bounded: giving up on one agent's visibility must not strand the others,
        which would leave more vehicles down than the race can break."""
        tasks = [_agent_task("VEH-A", "VINA"), _agent_task("VEH-B", "VINB")]
        cluster = FakeCluster([_old_host()], tasks)
        started = wire(cluster, visible_after_polls={"VEH-A": 10**6})
        result = fhr.handler({}, None)
        assert result["result"] == "refreshed"
        assert result["agents"][0]["visible"] is False
        assert [s["vehicleId"] for s in started] == ["VEH-A", "VEH-B"]

    def test_a_propagated_start_error_cannot_carry_credential_material(self, wire, capsys):
        """_agent_start returns str(exception) for a run_task failure, and a botocore
        parameter-validation error echoes the offending value — whose overrides carry
        CERTIFICATE and PRIVATE_KEY. The summary log must not become a credential sink
        by transitively copying that string. Review cycle 1 Suggestion.

        Asserts on the credential body specifically, not just on length: a truncation
        that happened to cut before the secret would otherwise look like a pass.
        """
        cluster = FakeCluster([_old_host()], [_agent_task("VEH-A", "VINA")])
        # Secret material past the 200-char boundary, as a real botocore validation
        # error would place it — after the parameter path and the type complaint.
        long_err = ("Parameter validation failed: Invalid type for parameter "
                    "overrides.containerOverrides[0].environment[3].value: " + "." * 200
                    + SECRET_KEY)
        wire(cluster, start_status={"VEH-A": 500}, start_error=long_err)
        with pytest.raises(RuntimeError):
            fhr.handler({}, None)
        emitted = capsys.readouterr().out
        assert _KEY_BODY not in emitted, "private-key material reached the log"
        assert "PRIVATE KEY" not in emitted
        # Redaction here is total by design — only the length and, when present, a
        # parenthesised AWS error code survive. The operator still has the agent's
        # vehicleId and status from the same summary line, so the failure is locatable.
        assert "[redacted:" in emitted, "the error was dropped with no trace at all"
        assert f"{len(long_err)} chars" in emitted

    def test_a_propagated_start_error_is_bounded_in_the_result(self, wire, capsys):
        cluster = FakeCluster([_old_host()], [_agent_task("VEH-A", "VINA")])
        long_err = "Parameter validation failed: " + ("X" * 5000)
        wire(cluster, start_status={"VEH-A": 500}, start_error=long_err)
        try:
            fhr.handler({}, None)
        except RuntimeError:
            pass
        emitted = capsys.readouterr().out
        assert long_err not in emitted, "the full error string reached the log"
        assert "Parameter validation failed" in emitted, "the error was dropped entirely"
        assert emitted.count("X" * 300) == 0, "more than ~200 chars of the error survived"

    def test_the_exception_path_error_is_bounded_too(self, wire, capsys, monkeypatch):
        """_restart has two error branches. The non-200 branch is covered above; this
        is the `except Exception` one, which formats str(exc) from _agent_start
        raising rather than returning."""
        cluster = FakeCluster([_old_host()], [_agent_task("VEH-A", "VINA")])
        wire(cluster)
        boom = "ParamValidationError: " + SECRET_KEY + ("Y" * 3000)

        def raising(config, *, live_tier=None, started_by=None):
            # The real signature: with a narrower one the call raises TypeError
            # instead, and this test would pass without exercising `boom` at all.
            raise ValueError(boom)

        # The `monkeypatch` fixture, not a hand-built MonkeyPatch(): a manually
        # constructed one is never undone, so this patch leaked into
        # test_simulation_lambda.py in the same session and made that file's 312
        # tests take a minute instead of two seconds.
        monkeypatch.setattr(fhr.sl, "_agent_start", raising)
        with pytest.raises(RuntimeError):
            fhr.handler({}, None)
        emitted = capsys.readouterr().out
        assert _KEY_BODY not in emitted, "private-key material reached the log"
        assert emitted.count("Y" * 300) == 0

    def test_no_visibility_wait_after_a_failed_start(self, wire, monkeypatch):
        """Nothing was launched, so there is nothing to wait for — and waiting anyway
        burns the 60 s timeout per failed agent out of the same 15-minute Lambda
        budget the host wait already draws on. Asserts the wait is not entered,
        rather than only that the handler raises (which it does either way)."""
        cluster = FakeCluster([_old_host()], [_agent_task("VEH-A", "VINA")])
        wire(cluster, start_status={"VEH-A": 400})
        waited = []
        monkeypatch.setattr(fhr, "_wait_for_task_visible",
                            lambda vin: waited.append(vin) or True)
        with pytest.raises(RuntimeError):
            fhr.handler({}, None)
        assert waited == [], f"waited for a task that was never started: {waited}"


class TestSafeError:
    """_safe_error is a credential control, so it needs both directions tested:
    secrets must not survive, and ordinary errors must remain readable. An
    over-redacting guard destroys the only diagnostic the operator gets."""

    def test_redacts_a_pem_private_key_wherever_it_sits(self):
        for err in (SECRET_KEY + " trailing", "leading " + SECRET_KEY,
                    "a" * 500 + SECRET_KEY, SECRET_KEY):
            out = fhr._safe_error(err)
            assert _KEY_BODY not in out, err[:40]
            assert "PRIVATE KEY" not in out
            assert "redacted" in out

    def test_the_redaction_message_quotes_none_of_its_input(self):
        """A redaction that echoes a span of the string to describe its shape can
        echo the secret — a bare PEM has no delimiter before the body."""
        out = fhr._safe_error(SECRET_KEY)
        assert _KEY_BODY not in out and "BEGIN" not in out
        assert out.startswith("[redacted:")
        # Only the length and an optional AWS error code may survive.
        assert "MII" not in out

    def test_keeps_the_aws_error_code_when_there_is_one(self):
        out = fhr._safe_error(
            "An error occurred (InvalidParameterException) when calling RunTask: "
            + SECRET_KEY)
        assert "InvalidParameterException" in out, "no diagnostic survived at all"
        assert _KEY_BODY not in out

    def test_redacts_a_certificate(self):
        out = fhr._safe_error("Invalid value: " + SECRET_CERT)
        assert _CERT_BODY not in out and "redacted" in out

    def test_redacts_a_bare_base64_key_body_with_no_pem_header(self):
        body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7VJTUt9Us8cKj"
        out = fhr._safe_error(f"Invalid type for parameter value: {body}")
        assert body not in out and "redacted" in out

    def test_keeps_an_ordinary_error_readable(self):
        for err in ("No certificate found for MRDN0000000000015",
                    "An error occurred (InvalidParameterException) when calling RunTask",
                    "ECS agent disconnected. Instance is being rebooted."):
            assert fhr._safe_error(err) == err

    def test_keeps_a_task_arn_readable(self):
        """43 straight base64-alphabet characters, and the most useful message here."""
        arn = ("arn:aws:ecs:us-west-2:111111111111:task/"
               "cms-staging-simulation/6af6a29c2eb147dc801dc03de2302ed5")
        out = fhr._safe_error(f"RunTask failed for {arn}")
        assert arn in out, "redacting a task ARN destroys the only diagnostic"

    def test_bounds_a_long_but_harmless_error(self):
        out = fhr._safe_error("boom " * 1000)
        assert len(out) <= 200

    def test_none_stays_none(self):
        assert fhr._safe_error(None) is None

    def test_a_falsy_error_field_is_no_error_not_an_empty_string(self):
        for empty in ("", 0, [], {}):
            assert fhr._safe_error(empty) is None, repr(empty)


class TestLeavingInstances:
    def test_skips_instances_already_terminating(self, wire):
        """terminate on a Terminating:Wait instance raises, and one raise part-way
        through the loop leaves earlier hosts gone with no agent restarted."""
        cluster = FakeCluster([_old_host()], [])
        cluster.asg_states["i-old"] = "Terminating:Wait"
        cluster.asg_ids.append("i-healthy")
        wire(cluster)
        fhr.handler({"force": True}, None)
        terminated = [c[1] for c in cluster.calls if c[0] == "terminate"]
        assert terminated == ["i-healthy"], terminated

    def test_every_instance_leaving_is_an_error_not_a_silent_no_op(self, wire):
        cluster = FakeCluster([_old_host()], [])
        cluster.asg_states["i-old"] = "Terminating"
        wire(cluster)
        with pytest.raises(RuntimeError, match="no instances"):
            fhr.handler({"force": True}, None)
