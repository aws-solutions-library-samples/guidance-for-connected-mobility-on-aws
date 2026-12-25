"""Per-app Flink code pins (spec 2026-12-21-flink-code-pins, v0.6.1 S4).

MUSTs, each with a mutation recorded in the spec's decisions.md:
1. With a pins file, every Managed Flink app in the flink, fleetwise and OTA stacks carries the FileKey and
   ObjectVersion its entry names (mutation: drop the apply() call → apps unpinned → test fails).
2. A pins file without one app's entry fails synth (mutation: drop one app's pin → PinsError).
3. No pins file → no ObjectVersion anywhere (a new deployment takes the uploaded JAR).
4. FlinkJarDeployment never prunes (mutation: prune=True → fails).
5. A pinned OTA app's role may read that key's object versions and nothing wider.
6. The committed staging pins file parses and names exactly the apps the three stacks create for staging.
"""
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..")))

from aws_cdk import App, Environment, Stack  # noqa: E402
from aws_cdk import aws_dynamodb as dynamodb  # noqa: E402
from aws_cdk import aws_ec2 as ec2  # noqa: E402
from aws_cdk.assertions import Template  # noqa: E402

from stacks import flink_code_pins  # noqa: E402
from stacks import ota_stack as ota  # noqa: E402
from stacks.flink_stack import FlinkStack  # noqa: E402
from stacks.fwe_telemetry_stack import FweTelemetryStack  # noqa: E402

_ACCOUNT = "123456789012"
_REGION = "us-west-2"
ENV = Environment(account=_ACCOUNT, region=_REGION)
APP_TYPE = "AWS::KinesisAnalyticsV2::Application"
_CLUSTER_ARN = f"arn:aws:kafka:{_REGION}:{_ACCOUNT}:cluster/cms-staging-msk/abcd-1234"
_FLINK_SUFFIXES = ("event-driven-telemetry-processor", "oem-telemetry-processor", "fw-telemetry-processor",
                   "simulator-preprocessor", "telemetry-enhanced-final", "trip-processor", "safety-processor",
                   "maintenance-processor", "critical-event-engine")


def _pin(i: int, key: str = flink_code_pins.SHARED_JAR_KEY) -> flink_code_pins.Pin:
    return flink_code_pins.Pin(key, f"ver{i:02d}.abc_DEF-x", f"{i:032x}")


def _flink_names(stage):
    return [f"cms-{stage}-flink-{s}" for s in _FLINK_SUFFIXES]


def _all_names(stage):
    return _flink_names(stage) + [f"cms-{stage}-flink-campaign-sync-processor",
                                  f"cms-{stage}-ota-sync", f"cms-{stage}-ota-status"]


def _pins_for(names):
    pins = {n: _pin(i) for i, n in enumerate(names)}
    # One app on its own key, as maintenance runs on staging.
    pins[names[-1]] = _pin(99, "jars/cms-telemetry-processor-p386-maint.zip")
    return pins


def _flink(stage="test", pins=None):
    app = App()
    net = Stack(app, f"cms-{stage}-msk", env=ENV)
    vpc = ec2.Vpc(net, "Vpc", max_azs=2)
    sg = ec2.SecurityGroup(net, "MskSg", vpc=vpc)
    storage = Stack(app, f"cms-{stage}-storage", env=ENV)
    pk = dynamodb.Attribute(name="id", type=dynamodb.AttributeType.STRING)
    tables = {k: dynamodb.Table(storage, k, table_name=f"cms-{stage}-storage-{k}", partition_key=pk)
              for k in ("vehicles", "fleet_enrollment", "maintenance_events", "safety_events", "telemetry", "trips")}
    return FlinkStack(app, f"cms-{stage}-flink", storage_tables=tables,
                      msk_stack=SimpleNamespace(vpc=vpc, msk_security_group=sg, redis_endpoint="redis.test:6379"),
                      code_pins=pins, env=ENV)


def _ota(stage="test", pins=None):
    app = App()
    net = Stack(app, "net", env=ENV)
    vpc = ec2.Vpc(net, "Vpc", max_azs=2)
    sg = ec2.SecurityGroup(net, "MskSg", vpc=vpc)
    return ota.OtaStack(app, ota.stack_name(stage), stage=stage, env=ENV, msk_cluster_arn=_CLUSTER_ARN, vpc=vpc,
                        vpc_subnets=ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
                        msk_security_group=sg, code_pins=pins)


def _fleetwise(stage="test", pins=None):
    return FweTelemetryStack(App(), f"cms-{stage}-fleetwise", code_pins=pins, env=ENV)


def _apps(stack) -> dict:
    return {r["Properties"]["ApplicationName"]: r["Properties"]
            for r in Template.from_stack(stack).find_resources(APP_TYPE).values()}


def _loc(props) -> dict:
    return props["ApplicationConfiguration"]["ApplicationCodeConfiguration"]["CodeContent"]["S3ContentLocation"]


# ── 1. pinned ──────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def pins():
    return _pins_for(_all_names("test"))


@pytest.mark.parametrize("build,count", [(_flink, 9), (_fleetwise, 1), (_ota, 2)])
def test_every_app_carries_its_pin(pins, build, count):
    apps = _apps(build(pins=pins))
    assert len(apps) == count
    for name, props in apps.items():
        loc = _loc(props)
        assert loc["FileKey"] == pins[name].key, name
        assert loc["ObjectVersion"] == pins[name].version, name


def test_per_app_key_is_used(pins):
    name = _all_names("test")[-1]  # ota-status, on its own key in the fixture
    assert _loc(_apps(_ota(pins=pins))[name])["FileKey"] == "jars/cms-telemetry-processor-p386-maint.zip"


# ── 2. a missing entry fails synth ─────────────────────────────────────────

@pytest.mark.parametrize("build,victim", [
    (_flink, "cms-test-flink-telemetry-enhanced-final"),
    (_flink, "cms-test-flink-critical-event-engine"),
    (_fleetwise, "cms-test-flink-campaign-sync-processor"),
    (_ota, "cms-test-ota-sync"),
])
def test_dropping_one_pin_fails_synth(pins, build, victim):
    partial = {k: v for k, v in pins.items() if k != victim}
    with pytest.raises(flink_code_pins.PinsError, match=victim):
        build(pins=partial)


# ── 3. no pins file: unpinned ──────────────────────────────────────────────

@pytest.mark.parametrize("build", [_flink, _fleetwise, _ota])
def test_no_pins_means_unpinned(build):
    for name, props in _apps(build(pins=None)).items():
        assert "ObjectVersion" not in _loc(props), name


# ── 3b. a pins file without an opt-in stack's apps (issue 2026-12-22-flink-pins-file-breaks-synth-without-ota) ──

def test_ota_unpinned_when_the_file_has_no_ota_entry(pins):
    """A default stage never deploys OTA, so its recorded file has only the flink and fleetwise apps. The OTA stack
    must synth unpinned (no ObjectVersion, s3:GetObject only), not fail."""
    no_ota = {k: v for k, v in pins.items() if "-ota-" not in k}
    stack = _ota(pins=no_ota)
    assert stack.code_pins_applied is False and _ota(pins=pins).code_pins_applied is True
    apps = _apps(stack)
    assert len(apps) == 2
    for name, props in apps.items():
        assert "ObjectVersion" not in _loc(props), name
    tpl = Template.from_stack(stack).to_json()
    want = {"Fn::Join": ["", ["arn:aws:s3:::", {"Fn::ImportValue": "cms-test-flink-jar-bucket"}, "/",
                              {"Fn::ImportValue": "cms-test-flink-jar-s3-key"}]]}
    for fn in (ota.sync_role_name, ota.status_role_name):
        jar = []
        for st in _statements(tpl, fn("test", _REGION)):
            actions = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
            assert "s3:GetObjectVersion" not in actions
            if "cms-test-flink-jar-bucket" in json.dumps(st["Resource"]):
                jar.append(st)
        # Security review c2 W1: the unpinned grant is exactly GetObject on the one imported key, nothing wider.
        assert len(jar) == 1, jar
        actions = jar[0]["Action"] if isinstance(jar[0]["Action"], list) else [jar[0]["Action"]]
        assert actions == ["s3:GetObject"] and jar[0]["Resource"] == want, jar[0]


def test_the_other_stacks_stay_pinned_when_ota_has_no_entry(pins):
    no_ota = {k: v for k, v in pins.items() if "-ota-" not in k}
    for build in (_flink, _fleetwise):
        for name, props in _apps(build(pins=no_ota)).items():
            assert _loc(props)["ObjectVersion"] == pins[name].version, name


@pytest.mark.parametrize("victim", ["cms-test-ota-sync", "cms-test-ota-status"])
def test_one_ota_entry_without_the_other_still_fails_synth(pins, victim):
    partial = {k: v for k, v in pins.items() if k != victim}
    with pytest.raises(flink_code_pins.PinsError, match=victim):
        _ota(pins=partial)


def test_for_stack():
    p = {"a": _pin(1), "x": _pin(2)}
    assert flink_code_pins.for_stack(None, ["a"]) is None
    assert flink_code_pins.for_stack(p, ["b", "c"]) is None
    assert flink_code_pins.for_stack(p, ["a", "b"]) is p


# ── 4. prune ───────────────────────────────────────────────────────────────

def test_jar_deployment_never_prunes():
    deps = Template.from_stack(_flink()).find_resources("Custom::CDKBucketDeployment")
    assert len(deps) == 1
    (dep,) = deps.values()
    assert dep["Properties"].get("Prune") is False


# ── 5. OTA role reads the pinned key's versions only ───────────────────────

def _statements(tpl: dict, role_name: str) -> list[dict]:
    role_ids = [k for k, r in tpl["Resources"].items() if r["Type"] == "AWS::IAM::Role"
                and r["Properties"].get("RoleName") == role_name]
    assert len(role_ids) == 1
    out = []
    for r in tpl["Resources"].values():
        if r["Type"] == "AWS::IAM::Policy" and any(x.get("Ref") == role_ids[0] for x in r["Properties"]["Roles"]):
            out += r["Properties"]["PolicyDocument"]["Statement"]
    return out


@pytest.mark.parametrize("role_fn,app", [(ota.sync_role_name, "cms-test-ota-sync"),
                                         (ota.status_role_name, "cms-test-ota-status")])
def test_pinned_ota_role_gets_object_version_on_its_key_only(pins, role_fn, app):
    tpl = Template.from_stack(_ota(pins=pins)).to_json()
    s3 = [s for s in _statements(tpl, role_fn("test", _REGION))
          if any(str(a).startswith("s3:GetObjectVersion") for a in
                 (s["Action"] if isinstance(s["Action"], list) else [s["Action"]]))]
    assert len(s3) == 1
    assert sorted(s3[0]["Action"]) == ["s3:GetObject", "s3:GetObjectVersion"]
    # Security review c3 S1: no other statement on this role touches the JAR bucket, whatever its actions.
    on_bucket = [st for st in _statements(tpl, role_fn("test", _REGION))
                 if "cms-test-flink-jar-bucket" in json.dumps(st["Resource"])]
    assert on_bucket == s3, on_bucket
    assert s3[0]["Resource"] == {"Fn::Join": ["", ["arn:aws:s3:::", {"Fn::ImportValue": "cms-test-flink-jar-bucket"},
                                                   f"/{pins[app].key}"]]}


def test_unpinned_ota_role_has_no_object_version():
    tpl = Template.from_stack(_ota(pins=None)).to_json()
    for fn in (ota.sync_role_name, ota.status_role_name):
        for s in _statements(tpl, fn("test", _REGION)):
            actions = s["Action"] if isinstance(s["Action"], list) else [s["Action"]]
            assert "s3:GetObjectVersion" not in actions


# ── pins file parsing ──────────────────────────────────────────────────────

@pytest.mark.parametrize("entry,msg", [
    ({"key": "fwe-manifests/x.zip", "version": "v", "md5": "0" * 32}, "under jars/"),
    ({"key": "jars/../secret.zip", "version": "v", "md5": "0" * 32}, "under jars/"),
    ({"key": "jars/a.jar", "version": "v", "md5": "0" * 32}, "under jars/"),
    # a pin key becomes an IAM resource (OTA roles, CeJarRead): no wildcard may pass (security review c1 W1)
    ({"key": "jars/*.zip", "version": "v", "md5": "0" * 32}, "under jars/"),
    ({"key": "jars/a?.zip", "version": "v", "md5": "0" * 32}, "under jars/"),
    ({"key": "jars/*", "version": "v", "md5": "0" * 32}, "under jars/"),
    ({"key": "jars/a.zip\n", "version": "v", "md5": "0" * 32}, "under jars/"),
    ({"key": "jars/a.zip", "version": "v\n", "md5": "0" * 32}, "object version"),
    ({"key": "jars/a.zip", "version": "v", "md5": "0" * 32 + "\n"}, "md5"),
    ({"key": "jars/a.zip", "version": "", "md5": "0" * 32}, "object version"),
    ({"key": "jars/a.zip", "version": "a b", "md5": "0" * 32}, "object version"),
    ({"key": "jars/a.zip", "version": "v", "md5": "XYZ"}, "md5"),
    ({"key": "jars/a.zip", "version": "v"}, "md5"),
])
def test_parse_refuses_bad_entries(entry, msg):
    with pytest.raises(flink_code_pins.PinsError, match=msg):
        flink_code_pins.parse({"apps": {"a": entry}})


def test_parse_refuses_empty():
    with pytest.raises(flink_code_pins.PinsError):
        flink_code_pins.parse({"apps": {}})


def test_load_absent_and_present(tmp_path, monkeypatch):
    monkeypatch.setenv(flink_code_pins.PINS_DIR_ENV, str(tmp_path))
    assert flink_code_pins.load("x", _REGION) is None
    (tmp_path / f"x-{_REGION}.json").write_text(json.dumps(
        {"apps": {"a": {"key": "jars/a.zip", "version": "v1", "md5": "0" * 32}}}))
    assert flink_code_pins.load("x", _REGION) == {"a": flink_code_pins.Pin("jars/a.zip", "v1", "0" * 32)}


# ── 6. the committed staging file matches the stacks ───────────────────────

def test_staging_pins_file_covers_exactly_the_staging_apps(monkeypatch):
    monkeypatch.delenv(flink_code_pins.PINS_DIR_ENV, raising=False)
    # The stacks synth with the placeholder account; staging.env's uploader ARNs name the real one, which
    # CampaignScripts rightly refuses (p481 security c1 W1). Uploaders don't affect which apps are built.
    import stacks.campaign_scripts as campaign_scripts  # noqa: PLC0415
    monkeypatch.setattr(campaign_scripts, "uploader_arns", lambda stage, account=None: [])
    path = flink_code_pins.pins_path("staging", "us-west-2")
    if not path.is_file():
        pytest.skip("no staging pins file in this tree (publish-excluded)")
    staging = flink_code_pins.load("staging", "us-west-2")
    built = set(_apps(_flink("staging", staging))) | set(_apps(_fleetwise("staging", staging))) \
        | set(_apps(_ota("staging", staging)))
    assert built == set(staging)


# ── 7. the engine role reads its pinned key only (review c2 W1) ─────────────

def _ce_jar_read(stack) -> dict:
    tpl = Template.from_stack(stack).to_json()
    stmts = [st for r in tpl["Resources"].values() if r["Type"] == "AWS::IAM::Policy"
             for st in r["Properties"]["PolicyDocument"]["Statement"] if st.get("Sid") == "CeJarRead"]
    assert len(stmts) == 1
    return stmts[0]


@pytest.mark.parametrize("pinned_key", [None, "jars/ce-own.zip"])
def test_engine_jar_grant_is_its_pinned_key(pins, pinned_key):
    engine = "cms-test-flink-critical-event-engine"
    p = dict(pins)
    if pinned_key:
        p[engine] = flink_code_pins.Pin(pinned_key, "verCE", "e" * 32)
    stack = _flink(pins=p if pinned_key else None)
    bucket_id = next(k for k, r in Template.from_stack(stack).to_json()["Resources"].items()
                     if r["Type"] == "AWS::S3::Bucket" and k.startswith("FlinkJarBucket"))
    st = _ce_jar_read(stack)
    assert sorted(st["Action"]) == ["s3:GetObject", "s3:GetObjectVersion"]
    key = pinned_key or flink_code_pins.SHARED_JAR_KEY
    assert st["Resource"] == {"Fn::Join": ["", [{"Fn::GetAtt": [bucket_id, "Arn"]}, f"/{key}"]]}


@pytest.mark.parametrize("variant", ["full", "no_ota", "none"])
def test_no_wildcard_reaches_a_jar_grant(pins, variant):
    """Every s3 Get statement on the JAR bucket names one key with no wildcard (security review c1 W1), pinned,
    with no OTA entry, and with no pins file (security review c2 W1)."""
    p = {"full": pins, "no_ota": {k: v for k, v in pins.items() if "-ota-" not in k}, "none": None}[variant]
    # OTA: any Get on the JAR bucket (its roles are the two app roles). Flink: grants naming jars/ (the stack's
    # BucketDeployment role legitimately reads and writes the whole bucket it owns).
    for stack, broad in ((_ota(pins=p), True), (_flink(pins=p), False)):
        tpl = Template.from_stack(stack).to_json()
        for r in tpl["Resources"].values():
            if r["Type"] != "AWS::IAM::Policy":
                continue
            for st in r["Properties"]["PolicyDocument"]["Statement"]:
                actions = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
                res = json.dumps(st["Resource"])
                if any(str(a).startswith("s3:Get") for a in actions) and (
                        "jars/" in res or (broad and "flink-jar-bucket" in res)):
                    text = json.dumps(st["Resource"])
                    assert "*" not in text and "?" not in text, st
