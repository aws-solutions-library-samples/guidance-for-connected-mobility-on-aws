"""Synth tests for the meridian-tcu-agent task family (OTA-enrolled cars only).

SDV spec ``2026-12-10-sdv-ota-v1a`` T11.2 (PO answer 2026-12-16 13:50Z). The family runs the SDV-built
OTA agent image, pinned by digest, with the image's own entrypoint as PID 1, a container restart policy,
a ``/var/lib/meridian`` volume, a ``/run/meridian`` tmpfs and CMS's topic prefixes. ``fwe-agent`` is
unchanged.

Run:
    cd deployment && .venv/bin/python -m pytest -q stacks/tests/test_simulation_stack_meridian_tcu_agent.py
"""
from __future__ import annotations

import copy
import json
import os
import subprocess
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
_DIGEST = "sha256:25aeb3c0e12a4dbb70afd890ce11f86d516df86bd4127fb7fb81406349b5bda3"
_IMAGE = f"public.ecr.aws/o0q5e8r2/meridian-tcu-agent@{_DIGEST}"


def _synth(context: dict | None = None) -> dict:
    from aws_cdk import App, Environment
    from stacks.simulation_stack import SimulationStack

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ["SIM_IMAGE_MODE_CMS_SIM_SERVICE"] = "asset"
    os.environ["SIM_IMAGE_ALLOW_STALE"] = "1"
    os.environ.setdefault("DEPLOY_SIMULATION", "true")
    app = App(context=context or {})
    SimulationStack(app, f"{_PREFIX}-simulation", env=Environment(account=_ACCOUNT, region=_REGION))
    raw = app.synth().get_stack_by_name(f"{_PREFIX}-simulation").template
    return json.loads(json.dumps(raw))


@pytest.fixture(scope="module")
def template() -> dict:
    try:
        import aws_cdk  # noqa: F401
    except ImportError as exc:  # pragma: no cover
        pytest.skip(f"aws_cdk unavailable: {exc}")
    return _synth()


def _task_defs(t: dict) -> dict[str, dict]:
    return {r["Properties"]["Family"]: r["Properties"] for r in t["Resources"].values()
            if r["Type"] == "AWS::ECS::TaskDefinition" and isinstance(r["Properties"].get("Family"), str)}


def _family(t: dict) -> dict:
    return _task_defs(t)[f"{_PREFIX}-meridian-tcu-agent"]


def _container(props: dict, name: str) -> dict:
    found = [c for c in props["ContainerDefinitions"] if c["Name"] == name]
    assert len(found) == 1, f"expected one {name!r} container"
    return found[0]


def _env(c: dict) -> dict:
    return {e["Name"]: e["Value"] for e in c.get("Environment", [])}


# ── image ────────────────────────────────────────────────────────────────────

def test_agent_image_is_the_t11_1_digest(template):
    agent = _container(_family(template), "meridian-tcu-agent")
    assert agent["Image"] == _IMAGE


def test_image_ref_refuses_anything_but_a_digest():
    from stacks._sim_image_config import resolve_meridian_tcu_agent_image_ref as ref

    assert ref({}) == _IMAGE
    for bad in ("sdv-be1256a", "latest", "", "sha256:" + "0" * 63, "sha256:" + "A" * 64,
                _DIGEST + "\n", "sha256:" + "0" * 64 + ":latest"):
        with pytest.raises(ValueError):
            ref({}, digest=bad)
    with pytest.raises(ValueError):
        ref({"PUBLIC_ECR_REGISTRY": " "})


def test_pinned_constant_is_a_digest():
    from stacks import _sim_image_config as cfg

    assert cfg.MERIDIAN_TCU_AGENT_IMAGE_DIGEST == _DIGEST


# ── PID 1 and restart ────────────────────────────────────────────────────────

def test_agent_uses_the_image_entrypoint_as_pid_1(template):
    props = _family(template)
    agent = _container(props, "meridian-tcu-agent")
    assert "EntryPoint" not in agent
    assert "Command" not in agent
    assert agent.get("LinuxParameters", {}).get("InitProcessEnabled") is not True
    assert "PidMode" not in props
    assert agent["Essential"] is True


def test_agent_restarts_on_failure(template):
    agent = _container(_family(template), "meridian-tcu-agent")
    policy = agent.get("RestartPolicy")
    assert policy == {"Enabled": True, "IgnoredExitCodes": [0], "RestartAttemptPeriod": 60}


# ── volumes, tmpfs, prefixes ────────────────────────────────────────────────

def test_agent_state_volume_and_tmpfs(template):
    props = _family(template)
    agent = _container(props, "meridian-tcu-agent")
    mounts = {m["ContainerPath"]: m for m in agent["MountPoints"]}
    assert mounts["/var/lib/meridian"]["ReadOnly"] is False
    vol = mounts["/var/lib/meridian"]["SourceVolume"]
    volumes = {v["Name"]: v for v in props["Volumes"]}
    assert volumes[vol]["DockerVolumeConfiguration"]["Scope"] == "task"
    assert mounts["/run/cms-vehicle-cert"]["ReadOnly"] is True
    assert mounts["/run/meridian-ota-config"]["ReadOnly"] is True
    tmpfs = agent["LinuxParameters"]["Tmpfs"]
    assert tmpfs == [{"ContainerPath": "/run/meridian", "Size": 64,
                      "MountOptions": ["noexec", "nosuid", "nodev"]}]


def test_agent_environment(template):
    env = _env(_container(_family(template), "meridian-tcu-agent"))
    assert env["IOT_FLEETWISE_TOPIC_PREFIX"] == "cms/fleetwise/"
    assert env["COMMANDS_TOPIC_PREFIX"] == "cms/commands/"
    assert env["MERIDIAN_OTA_CONFIG_FILE"] == "/run/meridian-ota-config/ota.json"
    assert env["PERSISTENCY_PATH"].startswith("/var/lib/meridian/")
    assert env["CERTIFICATE_FILE"] == "/run/cms-vehicle-cert/certificate.pem"
    assert env["PRIVATE_KEY_FILE"] == "/run/cms-vehicle-cert/private-key.key"
    # No credential, no SOVD bridge marker, no ephemeral-journal escape.
    for absent in ("CERTIFICATE", "PRIVATE_KEY", "CMS_EDGE_PATH", "MERIDIAN_EPHEMERAL_OTA_STATE"):
        assert absent not in env


def test_agent_and_sidecar_wait_for_both_init_containers(template):
    props = _family(template)
    for name in ("meridian-tcu-agent", "vehicle-ecu"):
        deps = {(d["ContainerName"], d["Condition"]) for d in _container(props, name)["DependsOn"]}
        assert deps == {("cert-init", "SUCCESS"), ("ota-config", "SUCCESS")}
    for name in ("cert-init", "ota-config", "vehicle-ecu"):
        assert _container(props, name)["Essential"] is False


def test_sidecar_is_presence_only(template):
    cmd = _container(_family(template), "vehicle-ecu")["Command"]
    assert "--presence-local" in cmd
    for absent in ("--commands-mqtt", "--body-cmd-responder", "--sovd-socket"):
        assert absent not in cmd


def test_family_role_is_its_own_and_narrow(template):
    props = _family(template)
    role_ref = props["TaskRoleArn"]["Fn::GetAtt"][0]
    role = template["Resources"][role_ref]
    assert role["Properties"]["RoleName"] == f"{_PREFIX}-meridian-car-task-role-{_REGION}"
    policies = [r for r in template["Resources"].values() if r["Type"] == "AWS::IAM::Policy"
                and {"Ref": role_ref} in r["Properties"]["Roles"]]
    actions = set()
    for p in policies:
        for s in p["Properties"]["PolicyDocument"]["Statement"]:
            a = s["Action"]
            actions.update([a] if isinstance(a, str) else a)
    assert not any(a.startswith(("iot:", "s3:", "kms:")) or a.endswith(":*") or a == "*" for a in actions)
    assert actions == {"dynamodb:GetItem", "dynamodb:UpdateItem", "dynamodb:Scan", "dynamodb:PutItem",
                       "geo:CalculateRoute", "secretsmanager:GetSecretValue", "ecs:ListTasks",
                       "ecs:DescribeTasks"}


# ── ota-config init program ──────────────────────────────────────────────────

def _run_init(tmp_path: Path, value: str | None) -> subprocess.CompletedProcess:
    from stacks.simulation_stack import MERIDIAN_OTA_CONFIG_DIR, MERIDIAN_OTA_CONFIG_INIT_SCRIPT

    script = MERIDIAN_OTA_CONFIG_INIT_SCRIPT.replace(MERIDIAN_OTA_CONFIG_DIR, str(tmp_path))
    env = {k: v for k, v in os.environ.items() if k != "MERIDIAN_OTA_CONFIG_JSON"}
    if value is not None:
        env["MERIDIAN_OTA_CONFIG_JSON"] = value
    return subprocess.run([sys.executable, "-c", script], env=env, capture_output=True, text=True)


def test_init_program_writes_the_config_with_the_fixed_state_dir(tmp_path):
    r = _run_init(tmp_path, json.dumps({"model": "MERIDIAN-AZIMUTH", "stateDir": "/tmp/x",
                                        "authorizationPublicKeySpkiDerBase64": "AAAA"}))
    assert r.returncode == 0, r.stderr
    out = json.loads((tmp_path / "ota.json").read_text())
    assert out == {"model": "MERIDIAN-AZIMUTH", "stateDir": "/var/lib/meridian/ota",
                   "authorizationPublicKeySpkiDerBase64": "AAAA"}
    assert oct((tmp_path / "ota.json").stat().st_mode & 0o777) == "0o644"


@pytest.mark.parametrize("value", [None, "", "not json", "[]", '"MERIDIAN-AZIMUTH"', "{}",
                                   '{"model": "AZIMUTH"}', '{"model": "MERIDIAN-"}',
                                   '{"model": "MERIDIAN-AZ/../x"}', '{"model": 7}',
                                   '{"model": "MERIDIAN-AZIMUTH", "install": {"targets": []}}',
                                   '{"model": "MERIDIAN-AZIMUTH", "extensions": {}}'])
def test_init_program_refuses(tmp_path, value):
    r = _run_init(tmp_path, value)
    assert r.returncode != 0
    assert not (tmp_path / "ota.json").exists()


def test_init_program_never_prints_the_config(tmp_path):
    canary = "CANARY-4f1d2e"
    for value in ('{"model": "x", "k": "%s"}' % canary, '{"model": "%s"' % canary):
        r = _run_init(tmp_path, value)
        assert r.returncode != 0
        assert canary not in r.stdout + r.stderr


def test_init_container_runs_the_program(template):
    from stacks.simulation_stack import MERIDIAN_OTA_CONFIG_INIT_SCRIPT

    c = _container(_family(template), "ota-config")
    assert c["Command"] == ["python3", "-c", MERIDIAN_OTA_CONFIG_INIT_SCRIPT]
    assert {m["ContainerPath"]: m["ReadOnly"] for m in c["MountPoints"]} == {"/run/meridian-ota-config": False}


# ── fwe-agent unchanged ──────────────────────────────────────────────────────

def _without_meridian(t: dict) -> dict:
    """The template minus the family's own resources (task def, role, its policy, log group)."""
    t = copy.deepcopy(t)
    drop = [k for k in t["Resources"] if k.startswith(("MeridianTcuAgent", "MeridianCarTaskRole"))]
    for k in drop:
        del t["Resources"][k]
    return t


def test_fwe_agent_family_unchanged(template):
    fwe = _task_defs(template)[f"{_PREFIX}-fwe-agent"]
    assert [c["Name"] for c in fwe["ContainerDefinitions"]] == ["fwe-agent", "cert-init", "vehicle-ecu"]
    agent = _container(fwe, "fwe-agent")
    assert agent["Image"] == "public.ecr.aws/o0q5e8r2/cms-fwe-agent:v0.5.0"
    assert agent["EntryPoint"] == ["sh", "-c"]


# The car-task statements, sid by sid, as they were before T11.2 moved them into _add_car_task_statements
# (FweCarTaskRole on the one-cloud shape; review p345-t112 c1 S1). Resources/conditions as synthesized.
_CAR_TASK_SIDS = [
    ("FweCarVehiclesGetHarnessAttributes", "dynamodb:GetItem"),
    ("FweCarVehiclesUpdateHarnessAttributes", "dynamodb:UpdateItem"),
    ("FweCarSimulationsUpdate", "dynamodb:UpdateItem"),
    ("FweCarCatalogScan", "dynamodb:Scan"),
    ("FweCarChargingSessions", ["dynamodb:PutItem", "dynamodb:GetItem"]),
    ("FweCarCalculateRoute", "geo:CalculateRoute"),
    ("FweAgentCertInitSecretRead", "secretsmanager:GetSecretValue"),
    ("FweAgentEcsReadForVcanOwnership", ["ecs:ListTasks", "ecs:DescribeTasks"]),
]


def _role_statements(t: dict, role_logical_id: str) -> list[dict]:
    out = []
    for r in t["Resources"].values():
        if r["Type"] == "AWS::IAM::Policy" and {"Ref": role_logical_id} in r["Properties"]["Roles"]:
            out.extend(r["Properties"]["PolicyDocument"]["Statement"])
    return out


def _role_id(t: dict, role_name: str) -> str:
    return next(k for k, r in t["Resources"].items() if r["Type"] == "AWS::IAM::Role"
                and r["Properties"].get("RoleName") == role_name)


def _expected_car_task_statements(t: dict) -> list[dict]:
    """Every car-task statement, literal (review p345-t112 c2 C1: pin scope, not presence)."""
    table = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_PREFIX}"
    harness = {"ForAllValues:StringEquals": {"dynamodb:Attributes": ["vehicleId", "tripIntent", "faultState"]}}
    clusters = [k for k, r in t["Resources"].items()
                if r["Type"] == "AWS::ECS::Cluster" and k.startswith("SimCluster")]
    assert len(clusters) == 1
    cluster = clusters[0]
    return [
        {"Sid": "FweCarVehiclesGetHarnessAttributes", "Action": "dynamodb:GetItem", "Effect": "Allow",
         "Resource": f"{table}-storage-vehicles",
         "Condition": {**harness, "StringEquals": {"dynamodb:Select": "SPECIFIC_ATTRIBUTES"}}},
        {"Sid": "FweCarVehiclesUpdateHarnessAttributes", "Action": "dynamodb:UpdateItem", "Effect": "Allow",
         "Resource": f"{table}-storage-vehicles",
         "Condition": {**harness, "StringEquals": {"dynamodb:ReturnValues": "NONE"}}},
        {"Sid": "FweCarSimulationsUpdate", "Action": "dynamodb:UpdateItem", "Effect": "Allow",
         "Resource": f"{table}-simulations"},
        {"Sid": "FweCarCatalogScan", "Action": "dynamodb:Scan", "Effect": "Allow",
         "Resource": [f"{table}-event-catalog", f"{table}-signal-catalog"]},
        {"Sid": "FweCarChargingSessions", "Action": ["dynamodb:PutItem", "dynamodb:GetItem"], "Effect": "Allow",
         "Resource": f"{table}-storage-charging-sessions"},
        {"Sid": "FweCarCalculateRoute", "Action": "geo:CalculateRoute", "Effect": "Allow",
         "Resource": f"arn:aws:geo:{_REGION}:{_ACCOUNT}:route-calculator/{_PREFIX}-ui-route-calculator"},
        {"Sid": "FweAgentCertInitSecretRead", "Action": "secretsmanager:GetSecretValue", "Effect": "Allow",
         "Resource": f"arn:aws:secretsmanager:{_REGION}:{_ACCOUNT}:secret:cms/{_STAGE}/vehicle-cert/*"},
        {"Sid": "FweAgentEcsReadForVcanOwnership", "Action": ["ecs:ListTasks", "ecs:DescribeTasks"],
         "Effect": "Allow", "Resource": "*",
         "Condition": {"ArnEquals": {"ecs:cluster": {"Fn::GetAtt": [cluster, "Arn"]}}}},
    ]


def test_car_task_statements_pinned_on_both_roles():
    try:
        from stacks.simulation_stack import FWE_ONE_CLOUD_REVISION_CONTEXT
    except ImportError as exc:  # pragma: no cover
        pytest.skip(f"aws_cdk unavailable: {exc}")
    on = _synth({FWE_ONE_CLOUD_REVISION_CONTEXT: "true"})
    off = _synth()
    assert [(s["Sid"], s["Action"]) for s in _expected_car_task_statements(on)] == _CAR_TASK_SIDS
    for t, role in ((on, "fwe-car-task-role"), (on, "meridian-car-task-role"), (off, "meridian-car-task-role")):
        rid = _role_id(t, f"{_PREFIX}-{role}-{_REGION}")
        got = _role_statements(t, rid)
        assert got == _expected_car_task_statements(t), role
        # The whole role scope, not only its default policy (review p345-t112 c3 W1): no managed or inline
        # policies, no other policy resource naming it, assumed only by ECS tasks.
        props = t["Resources"][rid]["Properties"]
        assert "ManagedPolicyArns" not in props and "Policies" not in props, role
        assert "PermissionsBoundary" not in props, role
        assert props["AssumeRolePolicyDocument"]["Statement"] == [{
            "Action": "sts:AssumeRole", "Effect": "Allow",
            "Principal": {"Service": "ecs-tasks.amazonaws.com"}}], role
        naming = [r["Type"] for r in t["Resources"].values()
                  if r["Type"] in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy", "AWS::IAM::RolePolicy")
                  and ({"Ref": rid} in (r["Properties"].get("Roles") or [])
                       or r["Properties"].get("RoleName") == {"Ref": rid})]
        assert naming == ["AWS::IAM::Policy"], role


def test_only_the_family_resources_are_new(template):
    """Every resource outside the family's own is identical to a synth with the family's ids removed."""
    kinds = {}
    for k, r in template["Resources"].items():
        if k.startswith(("MeridianTcuAgent", "MeridianCarTaskRole")):
            kinds[k] = r["Type"]
    assert sorted(kinds.values()) == sorted([
        "AWS::ECS::TaskDefinition", "AWS::IAM::Role", "AWS::IAM::Policy", "AWS::Logs::LogGroup"])
    others = _without_meridian(template)["Resources"]
    mentions = {k for k, r in others.items() if "meridian" in json.dumps(r).lower()}
    # The shared execution role gains log-stream rights on the family's log group, nothing else.
    assert len(mentions) == 1 and next(iter(mentions)).startswith("ExecRoleDefaultPolicy")
    stmts = others[next(iter(mentions))]["Properties"]["PolicyDocument"]["Statement"]
    new = [s for s in stmts if "meridian" in json.dumps(s).lower()]
    assert new == [{"Action": ["logs:CreateLogStream", "logs:PutLogEvents"], "Effect": "Allow",
                    "Resource": {"Fn::GetAtt": [new[0]["Resource"]["Fn::GetAtt"][0], "Arn"]}}]
    assert new[0]["Resource"]["Fn::GetAtt"][0].startswith("MeridianTcuAgentLogs")
