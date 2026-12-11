"""Synth tests for the IoT key delivery via cert-init in SimulationStack.

Spec: .kiro/specs/2026-10-03-cms-iot-key-delivery/ § D2 (init container, volume,
dependencies, IAM) and T1.5 (simulation half).

Assertions:
  - ``cert-init`` container exists in ``{prefix}-fwe-agent`` task def; non-essential;
    uses the sim-service image; runs ``python3 -m _shared.vehicle_cert_fetch``.
  - Volume ``vehicle-cert``: scope=task, driver=local, tmpfs driverOpts.
  - ``fwe-agent`` and ``vehicle-ecu`` both DependsOn ``cert-init`` with condition
    ``SUCCESS``.
  - Mount at ``/run/cms-vehicle-cert``: read-write on cert-init, ReadOnly on the
    other two.
  - No ``CERTIFICATE`` or ``PRIVATE_KEY`` in any container's static Environment.
  - ``fwe-agent`` command contains no ``$CERTIFICATE`` or ``$PRIVATE_KEY``.
  - ``worker_task_role`` has exactly one ``secretsmanager:GetSecretValue`` statement,
    scoped to ``arn:aws:secretsmanager:{region}:{account}:secret:cms/staging/vehicle-cert/*``.
  - No ``secretsmanager:*`` wildcard anywhere on the worker task role.

Run (red before T2.4, green after):
    cd deployment && .venv/bin/python -m pytest -q \\
        stacks/tests/test_simulation_stack_cert_delivery.py
"""
from __future__ import annotations

import json
import os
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
_CERT_MOUNT_PATH = "/run/cms-vehicle-cert"
_EXPECTED_SECRET_RESOURCE = (
    f"arn:aws:secretsmanager:{_REGION}:{_ACCOUNT}:secret:cms/{_STAGE}/vehicle-cert/*"
)


# ─── fixture ───────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def template() -> dict:
    try:
        from aws_cdk import App, Environment
        from stacks.simulation_stack import SimulationStack
    except ImportError as exc:  # pragma: no cover
        pytest.skip(f"aws_cdk unavailable: {exc}")

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ["SIM_IMAGE_MODE_CMS_SIM_SERVICE"] = "asset"
    os.environ["SIM_IMAGE_ALLOW_STALE"] = "1"
    os.environ.setdefault("DEPLOY_SIMULATION", "true")

    app = App()
    SimulationStack(app, f"cms-{_STAGE}-simulation",
                    env=Environment(account=_ACCOUNT, region=_REGION))
    raw = app.synth().get_stack_by_name(f"cms-{_STAGE}-simulation").template
    return json.loads(json.dumps(raw))


@pytest.fixture(scope="module")
def task_props(template) -> dict:
    return _fwe_agent_task_def(template)


# ─── helpers ───────────────────────────────────────────────────────────────────

def _of_type(t: dict, typ: str) -> dict:
    return {k: v for k, v in t["Resources"].items() if v["Type"] == typ}


def _props(resource: dict) -> dict:
    return resource.get("Properties") or {}


def _text(obj) -> str:
    return json.dumps(obj)


def _fwe_agent_task_def(t: dict) -> dict:
    for v in _of_type(t, "AWS::ECS::TaskDefinition").values():
        if _text(_props(v).get("Family", "")).endswith('fwe-agent"'):
            return _props(v)
    pytest.fail(f"no AWS::ECS::TaskDefinition with family ending in 'fwe-agent' found")


def _containers(task_props: dict) -> dict[str, dict]:
    return {c["Name"]: c for c in task_props.get("ContainerDefinitions", [])}


def _worker_task_role_id(t: dict) -> str:
    for k, v in _of_type(t, "AWS::IAM::Role").items():
        if "simulation-worker-task-role" in _text(_props(v).get("RoleName", "")):
            return k
    pytest.fail("WorkerTaskRole (simulation-worker-task-role) not found in template")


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


def _cert_volume(task_props: dict) -> dict | None:
    for vol in task_props.get("Volumes", []):
        if vol.get("Name") == "vehicle-cert":
            return vol
    return None


def _mount_for_volume(container: dict, volume_name: str) -> dict | None:
    for mp in container.get("MountPoints", []) or []:
        if mp.get("SourceVolume") == volume_name:
            return mp
    return None


# ─── cert-init container ───────────────────────────────────────────────────────

class TestCertInitContainer:
    def test_cert_init_exists_in_fwe_agent_task_def(self, task_props):
        assert "cert-init" in _containers(task_props), (
            "cert-init container missing from fwe-agent task def; add it in T2.4")

    def test_cert_init_is_non_essential(self, task_props):
        containers = _containers(task_props)
        assert "cert-init" in containers, "cert-init missing"
        assert containers["cert-init"].get("Essential") is False, (
            "cert-init must be non-essential — SUCCESS condition cannot be set on an "
            "essential container (ECS API reference, Item 1 in tech.md ADDENDUM)")

    def test_cert_init_uses_sim_service_image_not_fwe_agent_image(self, task_props):
        containers = _containers(task_props)
        assert "cert-init" in containers, "cert-init missing"
        assert "vehicle-ecu" in containers, "vehicle-ecu missing"
        cert_init_img = _text(containers["cert-init"].get("Image"))
        vehicle_ecu_img = _text(containers["vehicle-ecu"].get("Image"))
        assert cert_init_img == vehicle_ecu_img, (
            f"cert-init must share the sim-service image with vehicle-ecu; "
            f"cert-init: {cert_init_img[:80]}, vehicle-ecu: {vehicle_ecu_img[:80]}")
        assert "fwe-agent" not in cert_init_img, (
            "cert-init must NOT use the fwe-agent image")

    def test_cert_init_command_is_the_fetch_module(self, task_props):
        containers = _containers(task_props)
        assert "cert-init" in containers, "cert-init missing"
        cmd = containers["cert-init"].get("Command", [])
        assert cmd == ["python3", "-m", "_shared.vehicle_cert_fetch"], (
            f"cert-init must run 'python3 -m _shared.vehicle_cert_fetch', got: {cmd}")


# ─── task volume: vehicle-cert ─────────────────────────────────────────────────

class TestVehicleCertVolume:
    def test_volume_exists(self, task_props):
        assert _cert_volume(task_props) is not None, (
            "volume 'vehicle-cert' missing from fwe-agent task def Volumes")

    def test_volume_scope_is_task(self, task_props):
        vol = _cert_volume(task_props)
        assert vol is not None, "volume missing"
        dvc = vol.get("DockerVolumeConfiguration", {})
        assert dvc.get("Scope") == "task", (
            f"Scope must be 'task' (per-task tmpfs, destroyed at task stop), got: {dvc.get('Scope')}")

    def test_volume_driver_is_local(self, task_props):
        vol = _cert_volume(task_props)
        assert vol is not None, "volume missing"
        dvc = vol.get("DockerVolumeConfiguration", {})
        assert dvc.get("Driver") == "local", (
            f"Driver must be 'local' for tmpfs, got: {dvc.get('Driver')}")

    def test_volume_is_not_tmpfs(self, task_props):
        """A tmpfs-typed local volume is unmounted (and emptied) when no container uses
        it. cert-init exits before its dependents start, so tmpfs loses the key: staging
        2026-10-04 22:17Z, FWE "Invalid certificate. File must contain PEM encoded data".
        Mutation: put type=tmpfs back -> this fails."""
        vol = _cert_volume(task_props)
        assert vol is not None, "volume missing"
        opts = vol.get("DockerVolumeConfiguration", {}).get("DriverOpts") or {}
        assert opts.get("type") != "tmpfs" and "tmpfs" not in str(opts), (
            f"the vehicle-cert volume must not be tmpfs-backed, got DriverOpts={opts}")


# ─── container dependencies: SUCCESS ──────────────────────────────────────────

class TestContainerDependencies:
    def _get_dep(self, container: dict, dep_name: str) -> dict | None:
        for dep in container.get("DependsOn", []) or []:
            if dep.get("ContainerName") == dep_name:
                return dep
        return None

    def test_fwe_agent_depends_on_cert_init_success(self, task_props):
        containers = _containers(task_props)
        assert "fwe-agent" in containers, "fwe-agent missing"
        dep = self._get_dep(containers["fwe-agent"], "cert-init")
        assert dep is not None, (
            "fwe-agent has no DependsOn cert-init; add add_container_dependencies() in T2.4")
        assert dep.get("Condition") == "SUCCESS", (
            f"fwe-agent's dependency on cert-init must have Condition=SUCCESS, got: {dep.get('Condition')}")

    def test_vehicle_ecu_depends_on_cert_init_success(self, task_props):
        containers = _containers(task_props)
        assert "vehicle-ecu" in containers, "vehicle-ecu missing"
        dep = self._get_dep(containers["vehicle-ecu"], "cert-init")
        assert dep is not None, (
            "vehicle-ecu has no DependsOn cert-init; add add_container_dependencies() in T2.4")
        assert dep.get("Condition") == "SUCCESS", (
            f"vehicle-ecu's dependency on cert-init must have Condition=SUCCESS, got: {dep.get('Condition')}")


# ─── mount points ──────────────────────────────────────────────────────────────

class TestMountPoints:
    def test_cert_init_mounts_volume_read_write(self, task_props):
        containers = _containers(task_props)
        assert "cert-init" in containers, "cert-init missing"
        mp = _mount_for_volume(containers["cert-init"], "vehicle-cert")
        assert mp is not None, "cert-init has no mount point for 'vehicle-cert'"
        assert mp.get("ContainerPath") == _CERT_MOUNT_PATH, (
            f"cert-init mount path must be {_CERT_MOUNT_PATH!r}, got: {mp.get('ContainerPath')!r}")
        assert mp.get("ReadOnly") is False or mp.get("ReadOnly") is None, (
            "cert-init must mount vehicle-cert read-write (it writes the files)")

    def test_fwe_agent_mounts_volume_read_only(self, task_props):
        containers = _containers(task_props)
        assert "fwe-agent" in containers, "fwe-agent missing"
        mp = _mount_for_volume(containers["fwe-agent"], "vehicle-cert")
        assert mp is not None, "fwe-agent has no mount point for 'vehicle-cert'"
        assert mp.get("ContainerPath") == _CERT_MOUNT_PATH, (
            f"fwe-agent mount path must be {_CERT_MOUNT_PATH!r}, got: {mp.get('ContainerPath')!r}")
        assert mp.get("ReadOnly") is True, (
            "fwe-agent must mount vehicle-cert read-only (it only reads the cert files)")

    def test_vehicle_ecu_mounts_volume_read_only(self, task_props):
        containers = _containers(task_props)
        assert "vehicle-ecu" in containers, "vehicle-ecu missing"
        mp = _mount_for_volume(containers["vehicle-ecu"], "vehicle-cert")
        assert mp is not None, "vehicle-ecu has no mount point for 'vehicle-cert'"
        assert mp.get("ContainerPath") == _CERT_MOUNT_PATH, (
            f"vehicle-ecu mount path must be {_CERT_MOUNT_PATH!r}, got: {mp.get('ContainerPath')!r}")
        assert mp.get("ReadOnly") is True, (
            "vehicle-ecu must mount vehicle-cert read-only")


# ─── no plain-text credentials in task definition ─────────────────────────────

class TestNoPlainTextCredentialsInTaskDef:
    def test_no_container_has_certificate_environment_entry(self, task_props):
        for c in task_props.get("ContainerDefinitions", []):
            for env in c.get("Environment", []) or []:
                assert env.get("Name") != "CERTIFICATE", (
                    f"container {c['Name']!r} has Environment entry CERTIFICATE — "
                    "credentials must not be baked into the task definition")
            for env in c.get("Environment", []) or []:
                assert env.get("Name") != "PRIVATE_KEY", (
                    f"container {c['Name']!r} has Environment entry PRIVATE_KEY — "
                    "credentials must not be baked into the task definition")

    def test_fwe_agent_command_has_no_certificate_echo(self, task_props):
        containers = _containers(task_props)
        assert "fwe-agent" in containers, "fwe-agent missing"
        cmd_text = _text(containers["fwe-agent"].get("Command", []))
        assert "$CERTIFICATE" not in cmd_text, (
            "fwe-agent command must not echo $CERTIFICATE into a file; "
            "cert-init writes certificate.pem to the tmpfs volume instead (T2.4)")

    def test_fwe_agent_command_has_no_private_key_echo(self, task_props):
        containers = _containers(task_props)
        assert "fwe-agent" in containers, "fwe-agent missing"
        cmd_text = _text(containers["fwe-agent"].get("Command", []))
        assert "$PRIVATE_KEY" not in cmd_text, (
            "fwe-agent command must not echo $PRIVATE_KEY into a file; "
            "cert-init writes private-key.key to the tmpfs volume instead (T2.4)")


# ─── worker task role IAM ──────────────────────────────────────────────────────

class TestWorkerTaskRoleIam:
    @pytest.fixture(scope="class")
    def statements(self, template):
        role_id = _worker_task_role_id(template)
        return _role_statements(template, role_id)

    def test_exactly_one_get_secret_value_statement(self, statements):
        sm_stmts = [s for s in statements
                    if "secretsmanager:GetSecretValue" in _actions(s)]
        assert len(sm_stmts) == 1, (
            f"worker_task_role must have exactly one secretsmanager:GetSecretValue "
            f"statement, found {len(sm_stmts)}")

    def test_get_secret_value_resource_is_exact_vehicle_cert_path(self, statements):
        sm_stmts = [s for s in statements
                    if "secretsmanager:GetSecretValue" in _actions(s)]
        assert len(sm_stmts) == 1, "no GetSecretValue statement found"
        res = sm_stmts[0].get("Resource")
        # Resource may be a string or a list; normalise
        resources = res if isinstance(res, list) else [res]
        assert len(resources) == 1, (
            f"GetSecretValue statement must have exactly one Resource, got: {resources}")
        assert resources[0] == _EXPECTED_SECRET_RESOURCE, (
            f"GetSecretValue resource must be exactly:\n  {_EXPECTED_SECRET_RESOURCE}\n"
            f"got:\n  {resources[0]}")

    def test_no_secretsmanager_wildcard_on_worker_task_role(self, statements):
        for s in statements:
            for a in _actions(s):
                assert a != "secretsmanager:*", (
                    "worker_task_role must not have secretsmanager:* — "
                    "grant only GetSecretValue on the vehicle-cert prefix")
                # Also reject the bare service wildcard
                if a.startswith("secretsmanager:"):
                    assert a == "secretsmanager:GetSecretValue", (
                        f"unexpected secretsmanager action on worker_task_role: {a!r}")


# ─── C1: cert-init static environment ─────────────────────────────────────────

class TestCertInitEnv:
    """C1: cert-init must carry CERT_OUT_DIR and AWS_REGION in its static env.

    main() (vehicle_cert_fetch.main) reads both from os.environ and exits 1 if
    either is absent.  Without CERT_OUT_DIR every launch fails, disabling all
    FWE agent tasks.  Without AWS_REGION main() defaults to us-east-1, causing
    GetSecretValue to fail when the secret ARN is in the stack region (us-west-2).

    Failing mutation from review: fwe-agent --certificate-file back to
    /etc/... passes all 19 existing tests — this class adds the missing contract
    pin for the static env side of that contract.
    """

    def _env_map(self, task_props: dict, container_name: str) -> dict:
        containers = _containers(task_props)
        assert container_name in containers, f"{container_name!r} container missing"
        entries = containers[container_name].get("Environment", []) or []
        return {e["Name"]: e["Value"] for e in entries}

    def test_cert_init_env_has_cert_out_dir(self, task_props):
        env = self._env_map(task_props, "cert-init")
        assert "CERT_OUT_DIR" in env, (
            "cert-init must have CERT_OUT_DIR in its static Environment; "
            "vehicle_cert_fetch.main() exits 1 with 'missing environment variable' "
            "without it, disabling every FWE agent task — add it in simulation_stack.py"
        )
        assert env["CERT_OUT_DIR"] == "/run/cms-vehicle-cert", (
            f"CERT_OUT_DIR must be '/run/cms-vehicle-cert' (the tmpfs mount path), "
            f"got: {env['CERT_OUT_DIR']!r}"
        )

    def test_cert_init_env_has_aws_region(self, task_props):
        env = self._env_map(task_props, "cert-init")
        assert "AWS_REGION" in env, (
            "cert-init must have AWS_REGION in its static Environment; "
            "without it main() calls boto3.client('secretsmanager', region_name='us-east-1') "
            "but the secret ARN is in the stack region — add it in simulation_stack.py"
        )
        # Value must resolve to a non-empty string (exact region comes from CDK token)
        assert env["AWS_REGION"], (
            f"AWS_REGION must be a non-empty string, got: {env['AWS_REGION']!r}"
        )



    def test_cert_init_aws_region_equals_stack_region(self, task_props):
        """W4.1c: AWS_REGION must equal the stack region, not just be non-empty.

        Surviving mutation: AWS_REGION hardcoded to 'us-east-1' — the old test
        only checked non-empty.  GetSecretValue would fail when the secret ARN
        is in us-west-2.
        """
        env = self._env_map(task_props, "cert-init")
        assert "AWS_REGION" in env, "AWS_REGION missing from cert-init env"
        # The CDK token resolves to the stack region in the synthesised template.
        assert env["AWS_REGION"] == _REGION, (
            f"AWS_REGION must equal the stack region {_REGION!r}; "
            f"a hardcoded value like 'us-east-1' causes GetSecretValue to fail "
            f"when the secret is in {_REGION!r}. Got: {env['AWS_REGION']!r}"
        )

    def test_fwe_agent_cert_file_matches_cert_out_dir(self, task_props):
        """W4.1a: fwe-agent --certificate-file must point to CERT_OUT_DIR/certificate.pem.

        Surviving mutation: changing --certificate-file to
        /etc/aws-iot-fleetwise/certificate.pem — that file doesn't exist (cert-init
        writes to the tmpfs volume, not to /etc/).
        """
        containers = _containers(task_props)
        assert "fwe-agent" in containers, "fwe-agent missing"
        assert "cert-init" in containers, "cert-init missing"

        cert_init_env = {
            e["Name"]: e["Value"]
            for e in containers["cert-init"].get("Environment", []) or []
        }
        cert_out_dir = cert_init_env.get("CERT_OUT_DIR")
        assert cert_out_dir, "cert-init CERT_OUT_DIR missing"

        cmd_text = _text(containers["fwe-agent"].get("Command", []))
        expected_cert = f"{cert_out_dir}/certificate.pem"
        assert expected_cert in cmd_text, (
            f"fwe-agent command must contain --certificate-file {expected_cert!r} "
            f"(CERT_OUT_DIR/certificate.pem, the file write_material_files creates). "
            f"Command: {cmd_text[:200]}"
        )

    def test_fwe_agent_private_key_file_matches_cert_out_dir(self, task_props):
        """W4.1a: fwe-agent --private-key-file must point to CERT_OUT_DIR/private-key.key.

        Surviving mutation: changing --private-key-file to
        /etc/aws-iot-fleetwise/private-key.key.
        """
        containers = _containers(task_props)
        assert "fwe-agent" in containers, "fwe-agent missing"
        assert "cert-init" in containers, "cert-init missing"

        cert_init_env = {
            e["Name"]: e["Value"]
            for e in containers["cert-init"].get("Environment", []) or []
        }
        cert_out_dir = cert_init_env.get("CERT_OUT_DIR")
        assert cert_out_dir, "cert-init CERT_OUT_DIR missing"

        cmd_text = _text(containers["fwe-agent"].get("Command", []))
        expected_key = f"{cert_out_dir}/private-key.key"
        assert expected_key in cmd_text, (
            f"fwe-agent command must contain --private-key-file {expected_key!r} "
            f"(CERT_OUT_DIR/private-key.key, the file write_material_files creates). "
            f"Command: {cmd_text[:200]}"
        )

    def test_vehicle_ecu_cert_dir_equals_cert_init_cert_out_dir(self, task_props):
        """W4.1b: vehicle-ecu CERT_DIR must equal cert-init CERT_OUT_DIR.

        Surviving mutation: changing vehicle-ecu CERT_DIR to a different path —
        vehicle-ecu would look for certificate files where cert-init didn't write them.
        """
        containers = _containers(task_props)
        assert "vehicle-ecu" in containers, "vehicle-ecu missing"
        assert "cert-init" in containers, "cert-init missing"

        def _env_map(c):
            return {e["Name"]: e["Value"] for e in (c.get("Environment", []) or [])}

        cert_init_env = _env_map(containers["cert-init"])
        vehicle_ecu_env = _env_map(containers["vehicle-ecu"])

        cert_out_dir = cert_init_env.get("CERT_OUT_DIR")
        cert_dir = vehicle_ecu_env.get("CERT_DIR")

        assert cert_out_dir, "cert-init CERT_OUT_DIR missing"
        assert cert_dir, "vehicle-ecu CERT_DIR missing"
        assert cert_dir == cert_out_dir, (
            f"vehicle-ecu CERT_DIR {cert_dir!r} must equal cert-init "
            f"CERT_OUT_DIR {cert_out_dir!r}; a mismatch means vehicle-ecu "
            "reads from a different path than cert-init wrote to"
        )
