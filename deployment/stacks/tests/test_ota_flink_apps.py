# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""OtaStack's two OTA Managed Flink applications and their grants (SDV OTA v1a, T5.2c4).

Run:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_ota_flink_apps.py -v
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
for _dir in (str(_DEPLOYMENT), str(_HERE)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from stacks import ota_detection  # noqa: E402
from stacks import ota_stack as ota  # noqa: E402
from test_ota_policy_helpers import TemplateCtx, expand_actions, role_statements  # noqa: E402

_ACCOUNT = "123456789012"  # AWS documentation placeholder
_REGION = "us-west-2"
_STAGE = "staging"
_CLUSTER_ARN = f"arn:aws:kafka:{_REGION}:{_ACCOUNT}:cluster/cms-staging-msk/abcd-1234"
_JAVA_DIR = _DEPLOYMENT.parent / "modules" / "flink" / "src" / "main" / "java" / "com" / "cms" / "telemetry"
_PARAM_RE = re.compile(r'params\.get(?:Required|Long|Int|Double|Boolean|Float)?\(\s*"([^"]+)"')

_SYNC_ROLE = ota.sync_role_name(_STAGE, _REGION)
_STATUS_ROLE = ota.status_role_name(_STAGE, _REGION)

# Write actions across the services the OTA Flink roles touch.
_WRITE_UNIVERSE = (
    *ota.DDB_WRITE_ACTIONS,
    "kafka-cluster:WriteData", "kafka-cluster:WriteDataIdempotently", "kafka-cluster:CreateTopic",
    "kafka-cluster:AlterTopic", "kafka-cluster:DeleteTopic", "kafka-cluster:AlterTopicDynamicConfiguration",
    "kafka-cluster:AlterCluster", "kafka-cluster:DeleteGroup",
    "s3:PutObject", "s3:DeleteObject", "s3:PutObjectAcl",
    "iot:Publish", "iot:UpdateThingShadow",
    "kms:Sign", "kms:Encrypt",
    "cloudwatch:PutMetricData",
)


def _java_keys(cls: str) -> set[str]:
    keys = set(_PARAM_RE.findall((_JAVA_DIR / "ota" / f"{cls}.java").read_text()))
    assert len(keys) >= 15, f"could not parse {cls} parameter keys: {keys}"
    return keys


def _dispatcher_key() -> str:
    """UniversalProcessor picks the job from PROCESSOR_TYPE; it is the one key the OTA job files do not read."""
    src = (_JAVA_DIR / "UniversalProcessor.java").read_text()
    assert 'getProperty("PROCESSOR_TYPE"' in src
    return "PROCESSOR_TYPE"


def _build(with_vpc: bool = True, **kw):
    from aws_cdk import App, Environment, Stack
    from aws_cdk import aws_ec2 as ec2

    app = App()
    env = Environment(account=_ACCOUNT, region=_REGION)
    if with_vpc:
        net = Stack(app, "net", env=env)
        vpc = ec2.Vpc(net, "Vpc", max_azs=2)
        sg = ec2.SecurityGroup(net, "MskSg", vpc=vpc)
        kw.setdefault("vpc", vpc)
        kw.setdefault("vpc_subnets", ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS))
        kw.setdefault("msk_security_group", sg)
    return ota.OtaStack(app, ota.stack_name(_STAGE), stage=_STAGE, env=env, **kw)


@pytest.fixture(scope="module")
def tpl() -> dict:
    from aws_cdk.assertions import Template
    return Template.from_stack(_build(msk_cluster_arn=_CLUSTER_ARN)).to_json()


@pytest.fixture(scope="module")
def roles(tpl) -> dict[str, list[dict]]:
    return role_statements({ota.stack_name(_STAGE): tpl})


def _apps(tpl: dict) -> dict[str, dict]:
    return {v["Properties"]["ApplicationName"]: v["Properties"] for v in tpl["Resources"].values()
            if v["Type"] == "AWS::KinesisAnalyticsV2::Application"}


def _props(app: dict) -> dict:
    (group,) = app["ApplicationConfiguration"]["EnvironmentProperties"]["PropertyGroups"]
    assert group["PropertyGroupId"] == "consumer.config.0"
    return group["PropertyMap"]


def _res(st: dict) -> list:
    r = st.get("Resource", [])
    return r if isinstance(r, list) else [r]


def _allow(roles, role: str) -> list[dict]:
    return [st for st in roles[role] if st["Effect"] == "Allow"]


# ---------------------------------------------------------------- apps

def test_two_apps_with_names_and_roles(tpl):
    ctx = TemplateCtx(ota.stack_name(_STAGE), tpl)
    apps = _apps(tpl)
    sync, status = ota_detection.ota_sync_app_name(_STAGE), ota.status_app_name(_STAGE)
    assert sync == "cms-staging-ota-sync" and status == "cms-staging-ota-status"
    assert set(apps) == {sync, status}
    assert ctx.render(apps[sync]["ServiceExecutionRole"]).endswith(":role/" + _SYNC_ROLE)
    assert ctx.render(apps[status]["ServiceExecutionRole"]).endswith(":role/" + _STATUS_ROLE)


@pytest.mark.parametrize("name", ["cms-staging-ota-sync", "cms-staging-ota-status"])
def test_app_runtime_parallelism_checkpoints_snapshots_restore(tpl, name):
    app = _apps(tpl)[name]
    assert app["RuntimeEnvironment"] == "FLINK-1_18"
    assert app["RunConfiguration"]["ApplicationRestoreConfiguration"] == {
        "ApplicationRestoreType": "RESTORE_FROM_LATEST_SNAPSHOT"}
    assert app["RunConfiguration"]["FlinkRunConfiguration"]["AllowNonRestoredState"] is False
    cfg = app["ApplicationConfiguration"]
    assert cfg["ApplicationSnapshotConfiguration"] == {"SnapshotsEnabled": True}
    assert cfg["FlinkApplicationConfiguration"]["CheckpointConfiguration"]["CheckpointingEnabled"] is True
    par = cfg["FlinkApplicationConfiguration"]["ParallelismConfiguration"]
    assert par["Parallelism"] == 1 and par["ConfigurationType"] == "CUSTOM"
    assert cfg["ApplicationCodeConfiguration"]["CodeContentType"] == "ZIPFILE"
    (vpc_cfg,) = cfg["VpcConfigurations"]
    assert vpc_cfg["SubnetIds"] and len(vpc_cfg["SecurityGroupIds"]) == 1


@pytest.mark.parametrize("name,cls,group", [
    ("cms-staging-ota-sync", "OtaSyncProcessor", "cms-staging-ota-sync"),
    ("cms-staging-ota-status", "OtaStatusProcessor", "cms-staging-ota-status"),
])
def test_parameter_keys_equal_the_java_set(tpl, name, cls, group):
    props = _props(_apps(tpl)[name])
    want = _java_keys(cls) | {_dispatcher_key()}
    assert set(props) == want, f"missing {sorted(want - set(props))}, extra {sorted(set(props) - want)}"
    assert props["PROCESSOR_TYPE"] == cls
    assert props["group.id"] == group
    assert all(v not in ("", None) for v in props.values()), {k: v for k, v in props.items() if v in ("", None)}


def test_sync_parameters_name_the_ota_tables_topics_and_readers(tpl):
    p = _props(_apps(tpl)["cms-staging-ota-sync"])
    assert p["vehicles.table"] == "cms-staging-storage-vehicles"
    assert p["lks.vehicle.state.table"] == "cms-staging-lks-vehicle-state"
    assert p["checkin.topic"] == "fw-checkin" and p["inventory.topic"] == "ota-inventory"
    assert p["control.topic"] == "ota-control"
    assert p["ota.global.admissions.per.second"] == "20"
    for key in ("ota.campaigns.table", "ota.vehicle.status.table", "ota.assignments.bucket"):
        assert isinstance(p[key], dict), f"{key} should reference the stack's own resource, got {p[key]!r}"


def test_status_parameters_name_topics_and_stall(tpl):
    p = _props(_apps(tpl)["cms-staging-ota-status"])
    assert p["status.topic"] == "ota-status" and p["critical.events.topic"] == "ota-critical-events"
    assert p["ota.status.stall.ms"] == "1800000"


def test_no_apps_without_cluster_arn():
    from aws_cdk.assertions import Template
    assert not _apps(Template.from_stack(_build(with_vpc=False)).to_json())


def test_vpc_without_security_group_is_refused():
    from aws_cdk import App, Environment, Stack
    from aws_cdk import aws_ec2 as ec2
    app = App()
    net = Stack(app, "net", env=Environment(account=_ACCOUNT, region=_REGION))
    with pytest.raises(ValueError, match="msk_security_group"):
        ota.OtaStack(app, "ota", stage=_STAGE, env=Environment(account=_ACCOUNT, region=_REGION),
                     msk_cluster_arn=_CLUSTER_ARN, vpc=ec2.Vpc(net, "Vpc"))


# ---------------------------------------------------------------- grants

def test_sync_role_reads_vehicles_table_with_get_item_only(roles):
    vehicles = re.compile(r"^arn:[^:]+:dynamodb:[^:]+:[^:]+:table/cms-staging-storage-vehicles(/.*)?$")
    on_vehicles = [st for st in _allow(roles, _SYNC_ROLE) if any(vehicles.match(r) for r in _res(st))]
    assert on_vehicles, "sync role cannot read the vehicle registry"
    for st in on_vehicles:
        assert st["Action"] in ("dynamodb:GetItem", ["dynamodb:GetItem"]), st
        assert len(_res(st)) == 1 and not _res(st)[0].endswith(("/index/*", "-vehicles/*")), st
    # No statement reaches the registry through a wildcard either.
    for st in _allow(roles, _SYNC_ROLE):
        for r in _res(st):
            assert not re.search(r":table/[^/]*\*", r), f"wildcard table grant {r}"


def test_sync_role_queries_per_car_status_and_its_campaign_index(roles):
    table = ota.vehicle_status_table_name(_STAGE)
    got = {r.split(":table/", 1)[1] for st in _allow(roles, _SYNC_ROLE) if "dynamodb:Query" in st["Action"]
           for r in _res(st) if ":table/" in r}
    assert {table, f"{table}/index/campaignId-index"} <= got, got


@pytest.mark.parametrize("role,groups,topics", [
    (_SYNC_ROLE, ["cms-staging-ota-sync-checkin", "cms-staging-ota-sync-inventory", "cms-staging-ota-sync-control"],
     ["fw-checkin", "ota-inventory", "ota-control"]),
    (_STATUS_ROLE, ["cms-staging-ota-status-status", "cms-staging-ota-status-critical",
                    "cms-staging-ota-status-control"], ["ota-status", "ota-critical-events", "ota-control"]),
])
def test_roles_read_their_topics_and_own_groups_only(roles, role, groups, topics):
    base = f"arn:aws:kafka:{_REGION}:{_ACCOUNT}"
    reads = {r for st in _allow(roles, role) if "kafka-cluster:ReadData" in st["Action"] for r in _res(st)}
    assert reads == {f"{base}:topic/cms-staging-msk/abcd-1234/{t}" for t in topics}
    grp = {r for st in _allow(roles, role) if "kafka-cluster:DescribeGroup" in st["Action"] for r in _res(st)}
    assert grp == {f"{base}:group/cms-staging-msk/abcd-1234/{g}" for g in groups}


def test_no_new_write_action_on_the_flink_roles(roles):
    """Writes the OTA Flink roles hold: sync publishes offers (S10); status writes the campaigns row (D29),
    its per-car table and ota-control (S18). Nothing else."""
    got = {}
    for role in (_SYNC_ROLE, _STATUS_ROLE):
        for st in _allow(roles, role):
            acts = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
            for a in expand_actions(acts, _WRITE_UNIVERSE):
                got.setdefault(role, set()).add(a)
    assert got == {
        _SYNC_ROLE: {"iot:Publish"},
        # WriteDataIdempotently on the cluster ARN: the idempotent producer (review G5 cycle 1).
        _STATUS_ROLE: {"dynamodb:UpdateItem", "dynamodb:PutItem", "kafka-cluster:WriteData",
                       "kafka-cluster:WriteDataIdempotently"},
    }, got


def test_both_roles_read_the_jar_and_have_eni_actions(roles):
    for role in (_SYNC_ROLE, _STATUS_ROLE):
        stmts = _allow(roles, role)
        assert any(st["Action"] == ["s3:GetObject"] and all(":s3:::cms-" not in r for r in _res(st))
                   for st in stmts), f"{role} cannot read the Flink JAR"
        assert any("ec2:CreateNetworkInterface" in st["Action"] for st in stmts), role
