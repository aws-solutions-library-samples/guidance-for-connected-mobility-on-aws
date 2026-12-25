"""Synth tests: one cloud connection per car, the FWE car task revision.

Spec: .kiro/specs/2026-12-10-one-cloud-connection-per-car/ § D9, D10 (grants list),
§ Tests rows 4 and 6; decisions.md answer G.

After T4.4 the ``FweAgentTaskDef`` must:
  - give ``vehicle-ecu`` no mount of the ``vehicle-cert`` volume (only ``car-local``);
  - run ``vehicle-ecu`` without ``--commands-mqtt``, with ``--body-cmd-responder`` and
    ``--sovd-socket``, and env ``CMS_EDGE_PATH=fwe-only``;
  - use its own ``fwe-car-task-role`` (not the MQTT Direct worker role) carrying no
    ``iot:`` or ``s3:`` actions and no ``table/<prefix>-*`` DynamoDB wildcard.

The cert secret pin (passing today) holds the GetSecretValue scope at the exact
``cms/<stage>/vehicle-cert/*`` ARN across the role change.

Fixture and helpers are copied from test_simulation_stack_cert_delivery.py (not
imported, so the two modules stay independent).

Run:
    cd deployment && .venv/bin/python -m pytest -q \\
        stacks/tests/test_simulation_stack_one_cloud_connection.py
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
for _dir in (str(_DEPLOYMENT), str(_STACKS)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_PREFIX = f"cms-{_STAGE}"
_EXPECTED_SECRET_RESOURCE = (
    f"arn:aws:secretsmanager:{_REGION}:{_ACCOUNT}:secret:cms/{_STAGE}/vehicle-cert/*"
)
_TABLE_WILDCARD = f"table/{_PREFIX}-*"


# ─── fixture ───────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def synthed():
    """(stack, template): the stack is kept for annotation checks."""
    try:
        from aws_cdk import App, Environment
        from stacks.simulation_stack import SimulationStack
    except ImportError as exc:  # pragma: no cover
        pytest.skip(f"aws_cdk unavailable: {exc}")

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    os.environ["SIM_IMAGE_MODE_CMS_SIM_SERVICE"] = "asset"
    os.environ["SIM_IMAGE_ALLOW_STALE"] = "1"
    os.environ.setdefault("DEPLOY_SIMULATION", "true")

    # The Group 4 revision is built only with this context (off by default; see
    # test_simulation_stack_one_cloud_default_off.py for the default shape).
    from stacks.simulation_stack import FWE_ONE_CLOUD_REVISION_CONTEXT
    app = App(context={FWE_ONE_CLOUD_REVISION_CONTEXT: "true"})
    stack = SimulationStack(app, f"cms-{_STAGE}-simulation",
                            env=Environment(account=_ACCOUNT, region=_REGION))
    raw = app.synth().get_stack_by_name(f"cms-{_STAGE}-simulation").template
    return stack, json.loads(json.dumps(raw))


@pytest.fixture(scope="module")
def template(synthed) -> dict:
    return synthed[1]


@pytest.fixture(scope="module")
def task_props(template) -> dict:
    return _fwe_agent_task_def(template)


@pytest.fixture(scope="module")
def vehicle_ecu(task_props) -> dict:
    containers = _containers(task_props)
    assert "vehicle-ecu" in containers, "vehicle-ecu container missing"
    return containers["vehicle-ecu"]


@pytest.fixture(scope="module")
def task_role_id(task_props) -> str:
    arn = task_props.get("TaskRoleArn")
    assert isinstance(arn, dict) and "Fn::GetAtt" in arn, (
        f"FweAgentTaskDef TaskRoleArn must be a GetAtt of a role in this stack, got: {arn}")
    return arn["Fn::GetAtt"][0]


@pytest.fixture(scope="module")
def task_role_statements(template, task_role_id) -> list[dict]:
    return _role_statements(template, task_role_id)


# ─── helpers (copied from test_simulation_stack_cert_delivery.py) ──────────────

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
    pytest.fail("no AWS::ECS::TaskDefinition with family ending in 'fwe-agent' found")


def _containers(task_props: dict) -> dict[str, dict]:
    return {c["Name"]: c for c in task_props.get("ContainerDefinitions", [])}


def _worker_task_role_id(t: dict) -> str:
    for k, v in _of_type(t, "AWS::IAM::Role").items():
        if "simulation-worker-task-role" in _text(_props(v).get("RoleName", "")):
            return k
    pytest.fail("WorkerTaskRole (simulation-worker-task-role) not found in template")


def _role_statements(t: dict, role_logical_id: str) -> list[dict]:
    """Every statement on the role: in-stack policies naming it, its inline ``Policies``, and any
    in-stack ``AWS::IAM::ManagedPolicy`` its ``ManagedPolicyArns`` references by ``Ref``."""
    out: list[dict] = []
    role = t["Resources"].get(role_logical_id, {})
    managed_refs = {a["Ref"] for a in _props(role).get("ManagedPolicyArns", []) or []
                    if isinstance(a, dict) and "Ref" in a}
    for k, v in t["Resources"].items():
        if v["Type"] not in ("AWS::IAM::Policy", "AWS::IAM::ManagedPolicy"):
            continue
        if role_logical_id in _text(_props(v).get("Roles", [])) or k in managed_refs:
            out += _props(v)["PolicyDocument"]["Statement"]
    for p in _props(role).get("Policies", []) or []:
        out += p["PolicyDocument"]["Statement"]
    return out


def _external_managed_policy_arns(t: dict, role_logical_id: str) -> set[str]:
    """``ManagedPolicyArns`` entries whose statements this template cannot show (AWS-managed or
    out-of-stack). Each is unreadable here, so a role with any of them cannot be proven scoped."""
    role = t["Resources"].get(role_logical_id, {})
    in_stack = {k for k, v in t["Resources"].items() if v["Type"] == "AWS::IAM::ManagedPolicy"}
    return {_text(a) if not isinstance(a, str) else a
            for a in _props(role).get("ManagedPolicyArns", []) or []
            if not (isinstance(a, dict) and a.get("Ref") in in_stack)}


def _allows(stmts: list[dict]) -> list[dict]:
    return [s for s in stmts if s.get("Effect", "Allow") == "Allow"]


def _actions(stmt: dict) -> list[str]:
    a = stmt.get("Action", [])
    return [a] if isinstance(a, str) else list(a)


def _resources(stmt: dict) -> list:
    r = stmt.get("Resource", [])
    return r if isinstance(r, list) else [r]


def _action_covers(granted: str, wanted: str) -> bool:
    """IAM action names are case-insensitive and may hold wildcards on either side."""
    g, w = granted.lower(), wanted.lower()
    return fnmatch.fnmatch(w, g) or fnmatch.fnmatch(g, w)


def _covered_actions(stmts: list[dict], wanted: set[str]) -> set[str]:
    """The ``wanted`` actions some Allow statement grants."""
    return {w for w in wanted for s in _allows(stmts) for a in _actions(s) if _action_covers(a, w)}


def _stmts_covering(stmts: list[dict], wanted: str) -> list[dict]:
    return [s for s in _allows(stmts) if any(_action_covers(a, wanted) for a in _actions(s))]


def _resource_strings(stmt: dict) -> set[str]:
    return {r if isinstance(r, str) else _text(r) for r in _resources(stmt)}


# A table no stack creates: a resource glob that matches it grants every table under the prefix.
_PROBE_TABLE = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table/{_PREFIX}-zz-probe-not-a-table"


def _dynamodb_table_wildcards(stmts: list[dict]) -> set[str]:
    """Resources of DynamoDB-granting statements that name ``table/<prefix>-*``, ``table/*`` or ``*``."""
    out = set()
    for s in _stmts_covering(stmts, "dynamodb:*"):
        for r in _resource_strings(s):
            if (fnmatch.fnmatch(_PROBE_TABLE, r) or r.rstrip('"').endswith(_TABLE_WILDCARD)
                    or r.rstrip('"').endswith("table/*")):
                out.add(r)
    return out


def _get_secret_value_resources(stmts: list[dict]) -> set[str]:
    return {r for s in _stmts_covering(stmts, "secretsmanager:GetSecretValue") for r in _resource_strings(s)}


_IOT_ACTIONS = {"iot:Connect", "iot:Publish", "iot:DescribeEndpoint"}
_S3_ACTIONS = {"s3:PutObject"}


# ─── vehicle-ecu container (D9) ────────────────────────────────────────────────

class TestVehicleEcuContainer:
    def test_mount_source_volumes_are_car_local_only(self, vehicle_ecu):
        mounts = {mp.get("SourceVolume") for mp in vehicle_ecu.get("MountPoints", []) or []}
        assert mounts == {"car-local"}, (
            f"vehicle-ecu must mount only car-local (no car credential), got: {mounts}")

    def test_command_flags(self, vehicle_ecu):
        cmd = vehicle_ecu.get("Command", []) or []
        flags = {"--commands-mqtt", "--body-cmd-responder", "--sovd-socket"}
        assert set(cmd) & flags == {"--body-cmd-responder", "--sovd-socket"}, (
            f"vehicle-ecu Command must carry --body-cmd-responder and --sovd-socket and "
            f"not --commands-mqtt, got: {cmd}")

    def test_no_commands_flag_prefix(self, vehicle_ecu):
        # argparse allow_abbrev: any --commands* prefix (e.g. --commands-m) still enables MQTT.
        cmd = vehicle_ecu.get("Command", []) or []
        assert {a for a in cmd if a.startswith("--commands")} == set(), (
            f"vehicle-ecu Command must carry no --commands* flag, got: {cmd}")

    def test_env_edge_path_is_fwe_only(self, vehicle_ecu):
        env = {e["Name"]: e["Value"] for e in vehicle_ecu.get("Environment", []) or []}
        assert env.get("CMS_EDGE_PATH") == "fwe-only", (
            f"vehicle-ecu must carry CMS_EDGE_PATH=fwe-only, got: {env.get('CMS_EDGE_PATH')!r}")

    def test_sovd_socket_path(self, vehicle_ecu):
        cmd = vehicle_ecu.get("Command", []) or []
        values = {cmd[i + 1] for i, a in enumerate(cmd[:-1]) if a == "--sovd-socket"}
        assert values == {"/run/cms-car-local/sovd.sock"}, f"--sovd-socket value, got: {cmd}"

    def test_no_cert_dir_env(self, vehicle_ecu):
        env = {e["Name"] for e in vehicle_ecu.get("Environment", []) or []}
        assert env & {"CERT_DIR"} == set(), f"vehicle-ecu must carry no CERT_DIR, got: {env}"

    def test_event_catalog_table_name_env(self, vehicle_ecu):
        # Fix F4.1 (Group 4 review cycle 1, Suggestion 3): without it the safety-event
        # catalog loader calls dynamodb:ListTables, which FweCarTaskRole doesn't grant.
        env = {e["Name"]: e["Value"] for e in vehicle_ecu.get("Environment", []) or []}
        assert {k: v for k, v in env.items() if k == "EVENT_CATALOG_TABLE_NAME"} == {
            "EVENT_CATALOG_TABLE_NAME": f"{_PREFIX}-event-catalog"}, env


# ─── the rest of the car task revision (T4.4a: D4, D9, D21, R2) ───────────────

def _mounts(container: dict) -> set[tuple]:
    return {(mp.get("SourceVolume"), mp.get("ContainerPath"), bool(mp.get("ReadOnly", False)))
            for mp in container.get("MountPoints", []) or []}


def _mounters(task_props: dict, volume: str) -> set[str]:
    return {name for name, c in _containers(task_props).items()
            if volume in {m[0] for m in _mounts(c)}}


class TestCarTaskRevision:
    def test_car_local_volume_is_task_scoped(self, task_props):
        vols = {v["Name"]: v for v in task_props.get("Volumes", [])}
        assert vols.get("car-local", {}).get("DockerVolumeConfiguration") == {
            "Scope": "task", "Driver": "local"}, f"car-local volume, got: {vols.get('car-local')}"

    def test_car_local_mounted_by_fwe_agent_and_vehicle_ecu_only(self, task_props):
        assert _mounters(task_props, "car-local") == {"fwe-agent", "vehicle-ecu"}

    def test_car_local_mount_path_rw(self, task_props):
        containers = _containers(task_props)
        got = {name: {m for m in _mounts(containers[name]) if m[0] == "car-local"}
               for name in ("fwe-agent", "vehicle-ecu")}
        want = {("car-local", "/run/cms-car-local", False)}
        assert got == {"fwe-agent": want, "vehicle-ecu": want}

    def test_vehicle_cert_mounted_by_cert_init_and_fwe_agent_only(self, task_props):
        assert _mounters(task_props, "vehicle-cert") == {"cert-init", "fwe-agent"}

    def test_fwe_agent_mounts_vehicle_cert_read_only(self, task_props):
        mounts = {m for m in _mounts(_containers(task_props)["fwe-agent"]) if m[0] == "vehicle-cert"}
        assert mounts == {("vehicle-cert", "/run/cms-vehicle-cert", True)}

    def test_cert_init_unchanged(self, task_props):
        c = _containers(task_props)["cert-init"]
        env = {e["Name"]: e["Value"] for e in c.get("Environment", []) or []}
        assert _mounts(c) == {("vehicle-cert", "/run/cms-vehicle-cert", False)}
        assert c.get("Command") == ["python3", "-m", "_shared.vehicle_cert_fetch"]
        assert c.get("Essential") is False
        assert env.get("CERT_OUT_DIR") == "/run/cms-vehicle-cert"

    def test_fwe_agent_env_edge_path_is_fwe_only(self, task_props):
        # The sim Lambda (T3.4a) reads the marker from the fwe-agent container.
        env = {e["Name"]: e["Value"] for e in _containers(task_props)["fwe-agent"].get("Environment", [])}
        assert env.get("CMS_EDGE_PATH") == "fwe-only", f"fwe-agent CMS_EDGE_PATH, got: {env}"

    def test_host_bootstrap_vcan_loops_set_mtu_72(self, template):
        import re
        texts = [_text(_props(v).get("LaunchTemplateData", {}).get("UserData", ""))
                 for v in _of_type(template, "AWS::EC2::LaunchTemplate").values()]
        loops = [m for t in texts for m in re.findall(r"for i in .*?done", t) if "type vcan" in m]
        assert len(loops) == 2, f"expected the first-boot loop and the systemd unit loop, got: {loops}"
        assert {bool(re.search(r"ip link set vcan\$i mtu 72 .*ip link set vcan\$i up", m))
                for m in loops} == {True}, f"every vcan loop must set mtu 72 before up: {loops}"

    def test_agent_image_is_sdv_image_by_digest(self, task_props):
        from stacks._sim_image_config import (
            SDV_FWE_AGENT_IMAGE_DIGEST, resolve_sdv_fwe_agent_image_ref)
        image = _containers(task_props)["fwe-agent"].get("Image")
        assert image == resolve_sdv_fwe_agent_image_ref({}), f"fwe-agent image, got: {image}"
        assert image.endswith(f"@{SDV_FWE_AGENT_IMAGE_DIGEST}")

    def test_placeholder_digest_makes_synth_fail(self, synthed):
        # The CDK CLI refuses to synth/deploy an app with error annotations.
        from aws_cdk.assertions import Annotations, Match
        errors = Annotations.from_stack(synthed[0]).find_error(
            "*", Match.string_like_regexp("SDV_FWE_AGENT_IMAGE_DIGEST is the placeholder"))
        assert len(errors) == 1, f"expected one placeholder error annotation, got: {errors}"


class TestSdvImageConfig:
    _REAL = "sha256:" + "ab" * 32

    def test_placeholder_is_refused(self):
        from stacks._sim_image_config import (
            SDV_FWE_AGENT_IMAGE_DIGEST_PLACEHOLDER, sdv_fwe_agent_digest_refusal)
        assert sdv_fwe_agent_digest_refusal(SDV_FWE_AGENT_IMAGE_DIGEST_PLACEHOLDER) is not None

    def test_real_digest_is_accepted(self):
        from stacks._sim_image_config import (
            DEFAULT_PUBLIC_ECR_REGISTRY, resolve_sdv_fwe_agent_image_ref, sdv_fwe_agent_digest_refusal)
        assert sdv_fwe_agent_digest_refusal(self._REAL) is None
        assert resolve_sdv_fwe_agent_image_ref({}, self._REAL) == (
            f"{DEFAULT_PUBLIC_ECR_REGISTRY}/cms-fwe-agent@{self._REAL}")

    @pytest.mark.parametrize("digest", ["", "v0.5.0", "sha256:abc", "sha256:" + "G" * 64])
    def test_malformed_digest_raises(self, digest):
        from stacks._sim_image_config import resolve_sdv_fwe_agent_image_ref
        with pytest.raises(ValueError):
            resolve_sdv_fwe_agent_image_ref({}, digest)

    def test_empty_registry_raises(self):
        from stacks._sim_image_config import resolve_sdv_fwe_agent_image_ref
        with pytest.raises(ValueError):
            resolve_sdv_fwe_agent_image_ref({"PUBLIC_ECR_REGISTRY": " "}, self._REAL)


# ─── FWE car task role (D10) ───────────────────────────────────────────────────

class TestFweCarTaskRole:
    def test_task_role_is_not_worker_role(self, template, task_role_id):
        assert task_role_id != _worker_task_role_id(template), (
            "FweAgentTaskDef must not share the MQTT Direct worker task role")

    def test_task_role_name(self, template, task_role_id):
        name = _text(_props(template["Resources"][task_role_id]).get("RoleName", ""))
        assert "fwe-car-task-role" in name, (
            f"FWE car task role name must contain 'fwe-car-task-role', got: {name}")

    def test_no_external_managed_policies(self, template, task_role_id):
        # Today's template has no ManagedPolicyArns on the task role; this pins that.
        arns = _external_managed_policy_arns(template, task_role_id)
        assert arns == set(), (
            f"FWE car task role must carry no AWS-managed or out-of-stack ManagedPolicyArns, got: {arns}")

    def test_no_iot_actions(self, task_role_statements):
        iot = _covered_actions(task_role_statements, _IOT_ACTIONS)
        assert iot == set(), f"FWE car task role must grant none of {_IOT_ACTIONS}, got: {iot}"

    def test_no_s3_actions(self, task_role_statements):
        s3 = _covered_actions(task_role_statements, _S3_ACTIONS)
        assert s3 == set(), f"FWE car task role must grant none of {_S3_ACTIONS}, got: {s3}"

    def test_no_dynamodb_table_wildcard(self, task_role_statements):
        wild = _dynamodb_table_wildcards(task_role_statements)
        assert wild == set(), (
            f"FWE car task role DynamoDB statements must not cover {_TABLE_WILDCARD} or table/*, got: {wild}")

    def test_get_secret_value_resource_pin(self, task_role_statements):
        resources = _get_secret_value_resources(task_role_statements)
        assert resources == {_EXPECTED_SECRET_RESOURCE}, (
            f"Resources of every statement granting secretsmanager:GetSecretValue must be exactly "
            f"{{{_EXPECTED_SECRET_RESOURCE}}}, got: {resources}")

    # ── T4.4b: the grants are exactly D10's list ──────────────────────────────

    def test_role_name_and_length_for_longest_region(self, template, task_role_id):
        name = _props(template["Resources"][task_role_id]).get("RoleName")
        assert name == f"{_PREFIX}-fwe-car-task-role-{_REGION}", f"role name, got: {name!r}"
        longest = name.replace(_REGION, "a" * _LONGEST_REGION_LEN)
        assert len(longest) <= 64, f"{longest!r} is {len(longest)} chars (IAM limit 64)"

    def test_allow_statements_are_exactly_d10(self, task_role_statements):
        got = {_stmt_key(s) for s in _allows(task_role_statements)}
        assert got == _EXPECTED_GRANTS, (
            f"FWE car task role grants differ from D10.\n extra: {got - _EXPECTED_GRANTS}\n"
            f" missing: {_EXPECTED_GRANTS - got}")

    def test_no_deny_statements_needed(self, task_role_statements):
        assert [s for s in task_role_statements if s.get("Effect") == "Deny"] == []

    def test_vehicles_get_item_conditions(self, task_role_statements):
        s = _by_sid(task_role_statements, "FweCarVehiclesGetHarnessAttributes")
        cond = s.get("Condition", {})
        assert set(cond) == {"ForAllValues:StringEquals", "StringEquals"}, f"got: {cond}"
        assert set(cond["ForAllValues:StringEquals"]) == {"dynamodb:Attributes"}
        assert set(cond["ForAllValues:StringEquals"]["dynamodb:Attributes"]) == _HARNESS_ATTRS
        assert cond["StringEquals"] == {"dynamodb:Select": "SPECIFIC_ATTRIBUTES"}

    def test_vehicles_update_item_conditions(self, task_role_statements):
        s = _by_sid(task_role_statements, "FweCarVehiclesUpdateHarnessAttributes")
        cond = s.get("Condition", {})
        assert set(cond) == {"ForAllValues:StringEquals", "StringEquals"}, f"got: {cond}"
        assert set(cond["ForAllValues:StringEquals"]) == {"dynamodb:Attributes"}
        assert set(cond["ForAllValues:StringEquals"]["dynamodb:Attributes"]) == _HARNESS_ATTRS
        assert cond["StringEquals"] == {"dynamodb:ReturnValues": "NONE"}

    def test_every_vehicles_statement_is_attribute_scoped_and_single_action(self, task_role_statements):
        # Select and ReturnValues each exist on only one of GetItem/UpdateItem, so a shared
        # StringEquals statement would deny both (docs/tech.md § 10): one action per statement.
        vstmts = [s for s in _allows(task_role_statements)
                  if any(_VEHICLES_ARN in r for r in _resource_strings(s))]
        assert {tuple(sorted(_actions(s))) for s in vstmts} == {
            ("dynamodb:GetItem",), ("dynamodb:UpdateItem",)}
        assert {bool(s.get("Condition", {}).get("ForAllValues:StringEquals", {})
                     .get("dynamodb:Attributes")) for s in vstmts} == {True}

    def test_no_vehicles_or_drivers_scan(self, task_role_statements):
        scans = {r for s in _stmts_covering(task_role_statements, "dynamodb:Scan")
                 for r in _resource_strings(s)}
        assert scans == {f"{_TABLE_ARN}/{_PREFIX}-event-catalog",
                         f"{_TABLE_ARN}/{_PREFIX}-signal-catalog"}, f"Scan resources, got: {scans}"


# ─── T4.4b: helpers and expectations for the exact-grant pin ─────────────────

_LONGEST_REGION_LEN = 14  # e.g. ap-northeast-1, ap-southeast-7 (cross-region-namespace.md)
_TABLE_ARN = f"arn:aws:dynamodb:{_REGION}:{_ACCOUNT}:table"
_VEHICLES_ARN = f"{_TABLE_ARN}/{_PREFIX}-storage-vehicles"
_HARNESS_ATTRS = {"vehicleId", "tripIntent", "faultState"}


def _norm_resource(r) -> str:
    return r if isinstance(r, str) else _text(r)


def _stmt_key(s: dict) -> tuple:
    """(Sid, actions, resources): conditions are pinned by the per-statement tests."""
    return (s.get("Sid"), tuple(sorted(_actions(s))),
            tuple(sorted(_norm_resource(r) for r in _resources(s))))


def _by_sid(stmts: list[dict], sid: str) -> dict:
    found = [s for s in stmts if s.get("Sid") == sid]
    assert len(found) == 1, f"expected one statement {sid!r}, got {len(found)}"
    return found[0]


_EXPECTED_GRANTS = {
    ("FweCarVehiclesGetHarnessAttributes", ("dynamodb:GetItem",), (_VEHICLES_ARN,)),
    ("FweCarVehiclesUpdateHarnessAttributes", ("dynamodb:UpdateItem",), (_VEHICLES_ARN,)),
    ("FweCarSimulationsUpdate", ("dynamodb:UpdateItem",), (f"{_TABLE_ARN}/{_PREFIX}-simulations",)),
    ("FweCarCatalogScan", ("dynamodb:Scan",),
     (f"{_TABLE_ARN}/{_PREFIX}-event-catalog", f"{_TABLE_ARN}/{_PREFIX}-signal-catalog")),
    ("FweCarChargingSessions", ("dynamodb:GetItem", "dynamodb:PutItem"),
     (f"{_TABLE_ARN}/{_PREFIX}-storage-charging-sessions",)),
    ("FweCarCalculateRoute", ("geo:CalculateRoute",),
     (f"arn:aws:geo:{_REGION}:{_ACCOUNT}:route-calculator/{_PREFIX}-ui-route-calculator",)),
    ("FweAgentCertInitSecretRead", ("secretsmanager:GetSecretValue",), (_EXPECTED_SECRET_RESOURCE,)),
    ("FweAgentEcsReadForVcanOwnership", ("ecs:DescribeTasks", "ecs:ListTasks"), ("*",)),
}


def test_ecs_read_is_cluster_conditioned(template, task_role_statements):
    s = _by_sid(task_role_statements, "FweAgentEcsReadForVcanOwnership")
    cond = s.get("Condition", {})
    assert set(cond) == {"ArnEquals"} and set(cond["ArnEquals"]) == {"ecs:cluster"}, f"got: {cond}"
    cluster = [k for k, v in _of_type(template, "AWS::ECS::Cluster").items()]
    assert cond["ArnEquals"]["ecs:cluster"] == {"Fn::GetAtt": [cluster[0], "Arn"]}


@pytest.mark.parametrize("fn_fragment", [
    f"{_PREFIX}-simulation-api", f"{_PREFIX}-live-tier-dispatcher", f"{_PREFIX}-fwe-host-refresh"])
def test_task_starters_can_pass_the_fwe_car_role(template, task_role_id, fn_fragment):
    fns = [v for v in _of_type(template, "AWS::Lambda::Function").values()
           if _props(v).get("FunctionName") == fn_fragment]
    assert len(fns) == 1, f"Lambda {fn_fragment} not found"
    role_id = _props(fns[0])["Role"]["Fn::GetAtt"][0]
    passable = {_norm_resource(r) for s in _stmts_covering(_role_statements(template, role_id), "iam:PassRole")
                for r in _resources(s)}
    want = _text({"Fn::GetAtt": [task_role_id, "Arn"]})
    assert want in passable, f"{fn_fragment} cannot PassRole the FWE car task role; passable: {passable}"


def test_vehicle_ecu_runs_presence_local(vehicle_ecu):
    cmd = vehicle_ecu.get("Command", []) or []
    assert {a for a in cmd if a.startswith("--presence")} == {"--presence-local"}, f"got: {cmd}"


def test_worker_role_keeps_mqtt_direct_grants(template):
    stmts = _role_statements(template, _worker_task_role_id(template))
    assert _covered_actions(stmts, _IOT_ACTIONS) == _IOT_ACTIONS
    assert _covered_actions(stmts, _S3_ACTIONS) == _S3_ACTIONS


# ─── the helpers catch what they claim to (review cycle 1, Warning 1) ──────────

def _synthetic_template(statements: list[dict], managed_arns: list | None = None) -> dict:
    role_props: dict = {"AssumeRolePolicyDocument": {}}
    if managed_arns is not None:
        role_props["ManagedPolicyArns"] = managed_arns
    return {"Resources": {
        "SynthRole": {"Type": "AWS::IAM::Role", "Properties": role_props},
        "SynthPolicy": {"Type": "AWS::IAM::Policy", "Properties": {
            "Roles": [{"Ref": "SynthRole"}],
            "PolicyDocument": {"Statement": statements}}},
    }}


def _exact_secret_stmt() -> dict:
    return {"Effect": "Allow", "Action": "secretsmanager:GetSecretValue",
            "Resource": _EXPECTED_SECRET_RESOURCE}


@pytest.mark.parametrize("statement, iot, s3", [
    ({"Effect": "Allow", "Action": "*", "Resource": "*"}, _IOT_ACTIONS, _S3_ACTIONS),
    ({"Effect": "Allow", "Action": "IoT:Publish", "Resource": "*"}, {"iot:Publish"}, set()),
    ({"Effect": "Allow", "Action": ["iot:*"], "Resource": "*"}, _IOT_ACTIONS, set()),
    ({"Effect": "Allow", "Action": "S3:Put*", "Resource": "*"}, set(), _S3_ACTIONS),
    ({"Effect": "Deny", "Action": "*", "Resource": "*"}, set(), set()),
], ids=["star", "mixed-case", "service-star", "s3-prefix", "deny-ignored"])
def test_helpers_report_wildcard_and_case_actions(statement, iot, s3):
    stmts = _role_statements(_synthetic_template([statement]), "SynthRole")
    assert _covered_actions(stmts, _IOT_ACTIONS) == iot
    assert _covered_actions(stmts, _S3_ACTIONS) == s3


def test_helpers_report_managed_policy_arn():
    arn = "arn:aws:iam::aws:policy/AWSIoTDataAccess"
    t = _synthetic_template([_exact_secret_stmt()], managed_arns=[arn])
    assert _external_managed_policy_arns(t, "SynthRole") == {arn}


def test_helpers_read_in_stack_managed_policy():
    t = _synthetic_template([_exact_secret_stmt()], managed_arns=[{"Ref": "SynthManaged"}])
    t["Resources"]["SynthManaged"] = {"Type": "AWS::IAM::ManagedPolicy", "Properties": {
        "PolicyDocument": {"Statement": [{"Effect": "Allow", "Action": "iot:Connect", "Resource": "*"}]}}}
    assert _external_managed_policy_arns(t, "SynthRole") == set()
    assert _covered_actions(_role_statements(t, "SynthRole"), _IOT_ACTIONS) == {"iot:Connect"}


@pytest.mark.parametrize("resource", [
    "arn:aws:dynamodb:us-west-2:123456789012:table/*",
    f"arn:aws:dynamodb:us-west-2:123456789012:table/{_PREFIX}-*",
    "*",
])
def test_helpers_report_dynamodb_table_wildcard(resource):
    stmts = [{"Effect": "Allow", "Action": "dynamodb:*", "Resource": resource}]
    assert _dynamodb_table_wildcards(stmts) == {resource}


def test_helpers_allow_exact_dynamodb_table():
    table = f"arn:aws:dynamodb:us-west-2:123456789012:table/{_PREFIX}-vehicles"
    stmts = [{"Effect": "Allow", "Action": "dynamodb:GetItem", "Resource": table}]
    assert _dynamodb_table_wildcards(stmts) == set()


@pytest.mark.parametrize("extra", [
    {"Effect": "Allow", "Action": "secretsmanager:*", "Resource": "*"},
    {"Effect": "Allow", "Action": "*", "Resource": "*"},
    {"Effect": "Allow", "Action": "SecretsManager:GetSecretValue", "Resource": "*"},
], ids=["service-star", "star", "mixed-case"])
def test_helpers_secret_pin_catches_widened_statement(extra):
    stmts = [_exact_secret_stmt(), extra]
    assert _get_secret_value_resources(stmts) == {_EXPECTED_SECRET_RESOURCE, "*"}


def test_helpers_secret_pin_exact():
    assert _get_secret_value_resources([_exact_secret_stmt()]) == {_EXPECTED_SECRET_RESOURCE}


def test_helpers_report_the_review_synthetic_role():
    """The role from review cycle 1 (M6), which the old helpers passed: every check reports it."""
    arn = "arn:aws:iam::aws:policy/AWSIoTDataAccess"
    t = _synthetic_template([
        {"Effect": "Allow", "Action": "*", "Resource": "*"},
        {"Effect": "Allow", "Action": "IoT:Publish", "Resource": "*"},
        {"Effect": "Allow", "Action": "dynamodb:*", "Resource": "arn:aws:dynamodb:us-west-2:123456789012:table/*"},
        _exact_secret_stmt(),
    ], managed_arns=[arn])
    stmts = _role_statements(t, "SynthRole")
    assert _external_managed_policy_arns(t, "SynthRole") == {arn}
    assert _covered_actions(stmts, _IOT_ACTIONS) == _IOT_ACTIONS
    assert _covered_actions(stmts, _S3_ACTIONS) == _S3_ACTIONS
    assert _dynamodb_table_wildcards(stmts) == {"*", "arn:aws:dynamodb:us-west-2:123456789012:table/*"}
    assert _get_secret_value_resources(stmts) == {_EXPECTED_SECRET_RESOURCE, "*"}
