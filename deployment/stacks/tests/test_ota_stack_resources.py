# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""OtaStack core resources (SDV OTA v1a, T5.2a): bucket naming, bucket and table posture, S18 MSK scope.

Run:
  cd deployment && .venv/bin/python -m pytest stacks/tests/test_ota_stack_resources.py -v
"""
from __future__ import annotations

import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_DEPLOYMENT = _HERE.parents[1]
for _dir in (str(_DEPLOYMENT), str(_HERE)):
    if _dir not in sys.path:
        sys.path.insert(0, _dir)

from stacks import ota_stack as ota  # noqa: E402
from test_ota_policy_helpers import TemplateCtx, role_statements  # noqa: E402

_ACCOUNT = "123456789012"  # AWS documentation placeholder
_LONGEST_REGION = "ap-northeast-1"  # 14 chars, the longest commercial region name length
_CLUSTER_ARN = f"arn:aws:kafka:us-west-2:{_ACCOUNT}:cluster/cms-staging-msk/abcd-1234"
_MSK_NETWORK = {"msk_vpc_id": "vpc-0example0000000a", "msk_security_group_id": "sg-0example0000000a",
                "msk_subnet_ids": ["subnet-0example000000a", "subnet-0example000000b"]}


def _synth(stage="staging", region="us-west-2", **kw) -> dict:
    from aws_cdk import App, Environment
    from aws_cdk.assertions import Template

    if kw.get("msk_cluster_arn") and "vpc" not in kw and not set(kw) & set(_MSK_NETWORK):
        kw.update(_MSK_NETWORK)  # OtaStack refuses a cluster ARN without the MSK VPC
    stack = ota.OtaStack(App(), ota.stack_name(stage), stage=stage,
                         env=Environment(account=_ACCOUNT, region=region), **kw)
    return Template.from_stack(stack).to_json()


def _of_type(tpl: dict, rtype: str) -> dict:
    return {k: v for k, v in tpl["Resources"].items() if v["Type"] == rtype}


def _kafka_statements(tpl: dict) -> dict[str, list[dict]]:
    out = {}
    for role, stmts in role_statements({ota.stack_name("staging"): tpl}).items():
        hits = [st for st in stmts if any(a.startswith("kafka-cluster:") for a in st.get("Action", []))]
        if hits:
            out[role] = hits
    return out


# ---------------------------------------------------------------- bucket name

@pytest.mark.parametrize("stage", ["dev", "staging", "prod"])
def test_bucket_name_fits_63_chars_in_the_longest_region(stage):
    assert len(_LONGEST_REGION) == ota.LONGEST_REGION_LEN
    name = ota.artifact_bucket_name(stage, _LONGEST_REGION, _ACCOUNT)
    assert len(name) <= ota.S3_BUCKET_NAME_MAX, f"{name} is {len(name)} chars"


def test_bucket_name_is_region_and_account_suffixed():
    tpl = _synth()
    buckets = list(_of_type(tpl, "AWS::S3::Bucket").values())
    assert len(buckets) == 1
    assert buckets[0]["Properties"]["BucketName"] == f"cms-staging-ota-artifacts-us-west-2-{_ACCOUNT}"


def test_overlong_bucket_name_is_refused():
    with pytest.raises(ValueError, match="exceeds"):
        _synth(stage="x" * 20, region=_LONGEST_REGION)


def test_bucket_posture_retain_versioned_private_encrypted_tls_only():
    tpl = _synth()
    (b,) = _of_type(tpl, "AWS::S3::Bucket").values()
    assert b["DeletionPolicy"] == "Retain"
    p = b["Properties"]
    assert p["VersioningConfiguration"] == {"Status": "Enabled"}
    assert p["PublicAccessBlockConfiguration"] == {
        "BlockPublicAcls": True, "BlockPublicPolicy": True, "IgnorePublicAcls": True, "RestrictPublicBuckets": True}
    assert p["BucketEncryption"]["ServerSideEncryptionConfiguration"]
    (pol,) = _of_type(tpl, "AWS::S3::BucketPolicy").values()
    stmts = pol["Properties"]["PolicyDocument"]["Statement"]
    assert any(st["Effect"] == "Deny" and st.get("Condition") == {"Bool": {"aws:SecureTransport": "false"}}
               for st in stmts), "bucket has no TLS-only Deny"


def test_bucket_write_deny_exempts_only_the_api_role():
    tpl = _synth()
    ctx = TemplateCtx(ota.stack_name("staging"), tpl)
    (pol,) = _of_type(tpl, "AWS::S3::BucketPolicy").values()
    denies = [st for st in pol["Properties"]["PolicyDocument"]["Statement"]
              if st["Effect"] == "Deny" and st.get("Sid") == "OnlyOtaApiRoleMayWrite"]
    assert len(denies) == 1
    # Review G5 cycle 1: overwrite, delete (any version), restore and replication writes are all denied.
    actions = denies[0]["Action"] if isinstance(denies[0]["Action"], list) else [denies[0]["Action"]]
    assert set(actions) == {"s3:PutObject*", "s3:DeleteObject*", "s3:RestoreObject", "s3:ReplicateObject"}, actions
    assert denies[0]["Principal"] == {"AWS": "*"}
    arn = ctx.render(denies[0]["Condition"]["ArnNotEquals"]["aws:PrincipalArn"])
    assert arn.endswith(":role/" + ota.api_role_name("staging", "us-west-2"))
    # Security cycle 1 S1: the Deny covers every object, so ota/assignments/* (which the sync app trusts) too.
    res = denies[0]["Resource"] if isinstance(denies[0]["Resource"], list) else [denies[0]["Resource"]]
    bucket = ota.artifact_bucket_name("staging", "us-west-2", _ACCOUNT)
    assert [ctx.render(r) for r in res] == [f"arn:*:s3:::{bucket}/*"], res


def test_status_role_reads_only_wave_assignments_from_the_bucket():
    tpl = _synth()
    ctx = TemplateCtx(ota.stack_name("staging"), tpl)
    bucket = ota.artifact_bucket_name("staging", "us-west-2", _ACCOUNT)
    stmts = role_statements({ota.stack_name("staging"): tpl})[ota.status_role_name("staging", "us-west-2")]
    s3 = [st for st in stmts if any(str(a).startswith("s3:") or a == "*" for a in
                                    (st["Action"] if isinstance(st["Action"], list) else [st["Action"]]))]
    # GetObject on the assignments, plus ListBucket on the bucket (test below), nothing else.
    gets = [st for st in s3 if "s3:ListBucket" not in (st["Action"] if isinstance(st["Action"], list)
                                                        else [st["Action"]])]
    assert len(s3) == 2 and len(gets) == 1, f"status role S3 statements: {s3}"
    actions = gets[0]["Action"] if isinstance(gets[0]["Action"], list) else [gets[0]["Action"]]
    assert gets[0]["Effect"] == "Allow" and actions == ["s3:GetObject"], gets[0]
    res = gets[0]["Resource"] if isinstance(gets[0]["Resource"], list) else [gets[0]["Resource"]]
    assert [ctx.render(r) for r in res] == [f"arn:*:s3:::{bucket}/ota/assignments/*"], res


def test_sync_role_reads_only_wave_assignments_from_the_bucket():
    """Review c1 S1 (issue 2026-12-16-ota-sync-refresh-stalls-on-missing-assignment): the sync role's GetObject is
    exactly ota/assignments/*; its only other S3 statement is the ListBucket pinned below."""
    tpl = _synth()
    ctx = TemplateCtx(ota.stack_name("staging"), tpl)
    bucket = ota.artifact_bucket_name("staging", "us-west-2", _ACCOUNT)
    stmts = role_statements({ota.stack_name("staging"): tpl})[ota.sync_role_name("staging", "us-west-2")]
    s3 = [st for st in stmts if any(str(a).startswith("s3:") or a == "*" for a in
                                    (st["Action"] if isinstance(st["Action"], list) else [st["Action"]]))]
    gets = [st for st in s3 if "s3:ListBucket" not in (st["Action"] if isinstance(st["Action"], list)
                                                        else [st["Action"]])]
    assert len(s3) == 2 and len(gets) == 1, f"sync role S3 statements: {s3}"
    actions = gets[0]["Action"] if isinstance(gets[0]["Action"], list) else [gets[0]["Action"]]
    assert gets[0]["Effect"] == "Allow" and actions == ["s3:GetObject"], gets[0]
    res = gets[0]["Resource"] if isinstance(gets[0]["Resource"], list) else [gets[0]["Resource"]]
    assert [ctx.render(r) for r in res] == [f"arn:*:s3:::{bucket}/ota/assignments/*"], res


@pytest.mark.parametrize("role", ["api", "sync", "status"])
def test_role_lists_the_artifact_bucket_so_a_missing_assignment_is_404(role):
    """Without ListBucket a missing wave file reads as AccessDenied, not NoSuchKey. API role (SDV T8.5 live): the
    first append failed 500. Sync and status roles (issue 2026-12-16-ota-sync-refresh-stalls-on-missing-assignment):
    the sync job's refresh pass aborted at the first campaign without a wave file, so later campaigns never offered.
    Exactly ListBucket, on the bucket ARN only (no object ARN, no other bucket), no condition."""
    tpl = _synth()
    ctx = TemplateCtx(ota.stack_name("staging"), tpl)
    bucket = ota.artifact_bucket_name("staging", "us-west-2", _ACCOUNT)
    name = {"api": ota.api_role_name, "sync": ota.sync_role_name, "status": ota.status_role_name}[role]
    stmts = role_statements({ota.stack_name("staging"): tpl})[name("staging", "us-west-2")]
    lists = [st for st in stmts if "s3:ListBucket" in (st["Action"] if isinstance(st["Action"], list)
                                                        else [st["Action"]])]
    assert len(lists) == 1, lists
    st = lists[0]
    actions = st["Action"] if isinstance(st["Action"], list) else [st["Action"]]
    assert st["Effect"] == "Allow" and actions == ["s3:ListBucket"] and not st.get("Condition"), st
    res = st["Resource"] if isinstance(st["Resource"], list) else [st["Resource"]]
    assert [ctx.render(r) for r in res] == [f"arn:*:s3:::{bucket}"], res


# ---------------------------------------------------------------- tables

def test_tables_are_on_demand_pitr_retain_with_expected_keys():
    tpl = _synth()
    tables = {v["Properties"]["TableName"]: v for v in _of_type(tpl, "AWS::DynamoDB::Table").values()}
    want = {
        "cms-staging-sw-catalog": ["packageId", "version"],
        "cms-staging-sw-bundles": ["bundleId", "version"],
        ota.campaigns_table_name("staging"): ["campaignId"],
        ota.vehicle_status_table_name("staging"): ["vin", "campaignId"],
    }
    assert set(tables) == set(want)
    for name, keys in want.items():
        t = tables[name]
        assert t["DeletionPolicy"] == "Retain", name
        p = t["Properties"]
        assert p["BillingMode"] == "PAY_PER_REQUEST", name
        assert p["PointInTimeRecoverySpecification"]["PointInTimeRecoveryEnabled"] is True, name
        assert [k["AttributeName"] for k in p["KeySchema"]] == keys, name


def test_vehicle_status_table_has_gsi_stream_and_status_only_write_deny():
    tpl = _synth()
    ctx = TemplateCtx(ota.stack_name("staging"), tpl)
    (t,) = [v for v in _of_type(tpl, "AWS::DynamoDB::Table").values()
            if v["Properties"]["TableName"] == ota.vehicle_status_table_name("staging")]
    p = t["Properties"]
    assert [g["IndexName"] for g in p["GlobalSecondaryIndexes"]] == ["campaignId-index"]
    # D20 / prompt 223: ADP's cms_ingest enable_streams audit fails closed on NEW_IMAGE.
    assert p["StreamSpecification"] == {"StreamViewType": "NEW_AND_OLD_IMAGES"}
    (st,) = p["ResourcePolicy"]["PolicyDocument"]["Statement"]
    assert st["Effect"] == "Deny" and set(st["Action"]) == set(ota.DDB_WRITE_ACTIONS)
    writers = st["Condition"]["ArnNotEquals"]["aws:PrincipalArn"]
    writers = [ctx.render(w) for w in (writers if isinstance(writers, list) else [writers])]
    assert len(writers) == 1 and writers[0].endswith(":role/" + ota.status_role_name("staging", "us-west-2"))


# ---------------------------------------------------------------- S18 ota-control

def test_no_cluster_arn_means_no_kafka_statement():
    assert _kafka_statements(_synth()) == {}


def test_cluster_arn_grants_write_data_on_ota_control_only_to_api_and_status_roles():
    """S18: WriteData on ota-control is held by the API and status roles only, and each of them writes nothing
    else. Other OTA roles (IoT rule, topic provisioner, forwarder) may hold kafka-cluster actions on their own
    topics, never on ota-control and never a wildcard."""
    got = _kafka_statements(_synth(msk_cluster_arn=_CLUSTER_ARN, critical_events_enabled=True))
    api, status = ota.api_role_name("staging", "us-west-2"), ota.status_role_name("staging", "us-west-2")
    sync = ota.sync_role_name("staging", "us-west-2")
    topic = f"arn:aws:kafka:us-west-2:{_ACCOUNT}:topic/cms-staging-msk/abcd-1234/{ota.CONTROL_TOPIC}"

    def resources(st) -> list[str]:
        r = st["Resource"]
        return r if isinstance(r, list) else [r]

    control_writers = {role for role, stmts in got.items()
                       for st in stmts if "kafka-cluster:WriteData" in st["Action"] and topic in resources(st)}
    assert control_writers == {api, status}
    for role in (api, status):
        writes = [st for st in got[role] if "kafka-cluster:WriteData" in st["Action"]]
        assert writes and all(resources(st) == [topic] for st in writes), f"{role} WriteData {writes}"
    for role, stmts in got.items():
        for st in stmts:
            assert not any(a.endswith(("*", "AlterTopic", "DeleteTopic")) for a in st["Action"]), role
            assert not any(isinstance(r, str) and r.endswith("*") for r in resources(st)), role
            if role == sync and topic in resources(st):
                # The sync job consumes ota-control (D7: WaveOpened, WaveHalted, ...); it never writes it.
                assert set(st["Action"]) <= {"kafka-cluster:ReadData", "kafka-cluster:DescribeTopic"}, role
            elif role not in (api, status) and topic in resources(st):
                # Only the topic provisioner touches ota-control, to create and describe it.
                assert set(st["Action"]) <= {"kafka-cluster:CreateTopic", "kafka-cluster:DescribeTopic",
                                             "kafka-cluster:DescribeTopicDynamicConfiguration"}, role
    creators = {role for role, stmts in got.items() for st in stmts if "kafka-cluster:CreateTopic" in st["Action"]}
    assert len(creators) == 1 and not creators & {api, status}, f"CreateTopic holders {creators}"


# ---------------------------------------------------------------- T5.2b Lambdas, IoT rules, MSK topics

import ast  # noqa: E402
import json  # noqa: E402

_API_SRC = _DEPLOYMENT.parent / "services" / "ota" / "api.py"


def _production_deps_env_names() -> set[str]:
    """The env names ``_production_deps`` reads, parsed from the source (the tuple inside its env dict)."""
    tree = ast.parse(_API_SRC.read_text())
    (fn,) = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef) and n.name == "_production_deps"]
    names = set()
    for node in ast.walk(fn):
        if isinstance(node, ast.DictComp):
            for gen in node.generators:
                if isinstance(gen.iter, ast.Tuple):
                    names |= {e.value for e in gen.iter.elts if isinstance(e, ast.Constant)}
    assert len(names) >= 10, f"could not parse _production_deps env names: {names}"
    return names


def _function(tpl: dict, name: str) -> dict | None:
    hits = [v for v in _of_type(tpl, "AWS::Lambda::Function").values()
            if v["Properties"].get("FunctionName") == name]
    assert len(hits) <= 1
    return hits[0] if hits else None


def _rules(tpl: dict) -> dict[str, dict]:
    return {v["Properties"]["RuleName"]: v["Properties"]["TopicRulePayload"]
            for v in _of_type(tpl, "AWS::IoT::TopicRule").values()}


def test_api_lambda_uses_api_role_and_carries_every_production_deps_env_name():
    tpl = _synth()
    ctx = TemplateCtx(ota.stack_name("staging"), tpl)
    fn = _function(tpl, ota.api_function_name("staging"))
    assert fn is not None, "OTA API Lambda missing"
    p = fn["Properties"]
    assert ctx.render(p["Role"]).endswith(":role/" + ota.api_role_name("staging", "us-west-2"))
    assert p["Handler"] == "services.ota.api.handler" and p["Runtime"] == "python3.12"
    assert p["Timeout"] == 29 and p["MemorySize"] == 1024
    env = p["Environment"]["Variables"]
    missing = _production_deps_env_names() - set(env)
    assert not missing, f"API Lambda env lacks {sorted(missing)}"
    assert all(v not in ("", None) for v in env.values())


def test_api_lambda_vehicles_table_env_names_the_storage_registry():
    tpl = _synth()
    env = _function(tpl, ota.api_function_name("staging"))["Properties"]["Environment"]["Variables"]
    assert env.get("OTA_VEHICLES_TABLE") == "cms-staging-storage-vehicles" == ota.vehicles_table_name("staging")


def test_api_role_scans_vehicle_registry_only_with_projected_cohort_attributes():
    """F4a cohort Scan: the API role holds exactly ``dynamodb:Scan`` on the registry table ARN (no index, no
    wildcard), only for the four cohort attributes, with the attribute list required and Select pinned."""
    import re
    api = ota.api_role_name("staging", "us-west-2")
    stmts = [st for st in role_statements({ota.stack_name("staging"): _synth()})[api] if st["Effect"] == "Allow"]
    registry = f"arn:*:dynamodb:us-west-2:{_ACCOUNT}:table/cms-staging-storage-vehicles"  # partition renders "*"

    def ddb(st) -> bool:
        return any(a.startswith("dynamodb:") or a == "*" for a in st.get("Action", []))

    on_registry = [st for st in stmts if ddb(st) and any(
        r == "*" or ":table/cms-staging-storage-vehicles" in r or re.search(r":table/[^/]*\*", r)
        for r in st.get("Resource", []))]
    # The SiL bench car's PutItem/DeleteItem (bench VINs only, LeadingKeys MRBS*) is pinned exactly in
    # test_ota_stack_sil_bench_car.py (issue 2026-12-16-ota-sil-bench-car-d8); every other statement is counted here.
    bench = [st for st in on_registry if st.get("Sid") == "SilBenchVehicleRegistryWrite"]
    assert len(bench) == 1 and bench[0]["Condition"] == {
        "ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["MRBS*"]}}, bench
    on_registry = [st for st in on_registry if st is not bench[0]]
    assert len(on_registry) == 1, f"API role statements reaching the vehicle registry: {on_registry}"
    (st,) = on_registry
    assert st["Action"] == ["dynamodb:Scan"] and st["Resource"] == [registry], st
    assert st["Condition"] == {
        "ForAllValues:StringEquals": {"dynamodb:Attributes": ["vehicleId", "vin", "modelManifestName"]},
        "Null": {"dynamodb:Attributes": "false"},
        "StringEqualsIfExists": {"dynamodb:Select": "SPECIFIC_ATTRIBUTES"},
    }, st["Condition"]
    scans = [s for s in stmts if any(a in ("dynamodb:Scan", "dynamodb:*", "*") for a in s.get("Action", []))]
    # Besides the registry: the three CS portal list Scans (T7.2-T7.5), each one table, Scan only, its listed
    # attributes only (test_ota_api_cors.py pins them against services/ota/listing.py).
    lists = {f":table/cms-staging-{t}": attrs for t, attrs in (
        ("sw-catalog", ota.LIST_CATALOG_ATTRIBUTES), ("sw-bundles", ota.LIST_BUNDLE_ATTRIBUTES),
        ("ota-campaigns", ota.LIST_CAMPAIGN_ATTRIBUTES))}
    others = [s for s in scans if s is not st]
    assert len(others) == len(lists), f"API role Scan grants beyond the registry and the lists: {others}"
    for s in others:
        assert s["Action"] == ["dynamodb:Scan"] and len(s["Resource"]) == 1, s
        (suffix,) = [k for k in lists if s["Resource"][0].endswith(k)]
        assert s["Condition"] == {
            "ForAllValues:StringEquals": {"dynamodb:Attributes": list(lists.pop(suffix))},
            "Null": {"dynamodb:Attributes": "false"},
            "StringEqualsIfExists": {"dynamodb:Select": "SPECIFIC_ATTRIBUTES"},
        }, s["Condition"]
    assert not lists


def test_cohort_scan_names_only_granted_attributes():
    """The Scan in ``services/ota/cohort.py`` must reference only attributes the grant above allows."""
    import re
    src = (_DEPLOYMENT.parent / "services" / "ota" / "cohort.py").read_text()
    body = src.split("class DynamoCohortSource", 1)[1]
    names = set(re.findall(r'"#\w+"\s*:\s*"(\w+)"', body)) | set(re.findall(r'names\["#\w+"\][^=]*=\s*"(\w+)"',
                                                                            body))
    assert {"vin", "modelManifestName"} <= names, names  # region: later phase (F1d)
    assert names <= set(ota.API_COHORT_SCAN_ATTRIBUTES), names


def test_api_lambda_asset_keeps_services_ota_importable():
    from stacks.ota_stack import _stage_lambda_asset
    root = Path(_stage_lambda_asset("api", ("ota",)))
    assert (root / "services" / "ota" / "api.py").is_file()
    assert not (root / "services" / "ota" / "tests").exists()


def test_forwarder_absent_without_flag_and_no_ssm_lookup():
    tpl = _synth(msk_cluster_arn=_CLUSTER_ARN)
    assert _function(tpl, ota.ce_forwarder_function_name("staging")) is None
    # The ota-control mapping (MSK, has Topics) is F4d's; only a stream mapping would be the forwarder's.
    assert not [e for e in _of_type(tpl, "AWS::Lambda::EventSourceMapping").values()
                if "Topics" not in e["Properties"]]
    assert ota.critical_events_stream_parameter("staging") not in json.dumps(tpl)


def test_forwarder_with_flag_reads_stream_arn_from_ssm_with_partial_batch_response():
    tpl = _synth(msk_cluster_arn=_CLUSTER_ARN, critical_events_enabled=True)
    fn = _function(tpl, ota.ce_forwarder_function_name("staging"))
    assert fn is not None
    assert fn["Properties"]["Handler"] == "services.ota_ce_forwarder.handler.handler"
    assert set(fn["Properties"]["Environment"]["Variables"]) >= {"OTA_CE_TOPIC", "OTA_MSK_BOOTSTRAP"}
    assert fn["Properties"]["Environment"]["Variables"]["OTA_CE_TOPIC"] == ota.CRITICAL_EVENTS_TOPIC
    (esm,) = [e for e in _of_type(tpl, "AWS::Lambda::EventSourceMapping").values()
              if "Topics" not in e["Properties"]]
    assert esm["Properties"]["FunctionResponseTypes"] == ["ReportBatchItemFailures"]
    params = [v for v in tpl.get("Parameters", {}).values()
              if v.get("Default") == ota.critical_events_stream_parameter("staging")]
    assert len(params) == 1, "stream ARN must come from the SSM parameter"


def test_forwarder_flag_without_cluster_is_refused():
    with pytest.raises(ValueError, match="msk_cluster_arn"):
        _synth(critical_events_enabled=True)


def test_no_cluster_arn_means_no_rules_and_no_topics():
    tpl = _synth()
    assert not _of_type(tpl, "AWS::IoT::TopicRule")
    assert not _of_type(tpl, "AWS::CloudFormation::CustomResource")
    # D32: the runner client's secret is read by CDK's DescribeCognitoUserPoolClient custom resource, MSK or not.
    assert [v["Type"] for v in tpl["Resources"].values() if v["Type"].startswith("Custom::")] == [
        "Custom::DescribeCognitoUserPoolClient"]


def test_iot_rules_select_car_ota_topics_and_key_by_vin():
    rules = _rules(_synth(msk_cluster_arn=_CLUSTER_ARN))
    assert len(rules) == 2
    want = {"status": "ota-status", "inventory": "ota-inventory"}
    for kind, msk_topic in want.items():
        (payload,) = [p for name, p in rules.items() if f"_{kind}_" in name]
        assert payload["Sql"] == f"SELECT * FROM 'cms/fleetwise/vehicles/+/ota/{kind}'"
        (action,) = payload["Actions"]
        assert action["Kafka"]["Topic"] == msk_topic
        assert action["Kafka"]["Key"] == "${topic(4)}"


def test_iot_rule_role_write_data_is_exactly_the_two_topics():
    got = _kafka_statements(_synth(msk_cluster_arn=_CLUSTER_ARN))
    stmts = got[ota.iot_rule_role_name("staging", "us-west-2")]
    base = f"arn:aws:kafka:us-west-2:{_ACCOUNT}:topic/cms-staging-msk/abcd-1234/"
    writes = [st for st in stmts if "kafka-cluster:WriteData" in st["Action"]]
    assert len(writes) == 1
    assert sorted(writes[0]["Resource"]) == [base + "ota-inventory", base + "ota-status"]


def test_ota_control_topic_is_provisioned_compacted():
    tpl = _synth(msk_cluster_arn=_CLUSTER_ARN)
    (cr_res,) = [v for v in tpl["Resources"].values() if v["Type"] == "AWS::CloudFormation::CustomResource"]
    topics = {t["name"]: t for t in json.loads(cr_res["Properties"]["Topics"])}
    assert set(topics) == {"ota-control", "ota-status", "ota-inventory", "ota-critical-events"}
    assert topics["ota-control"]["configs"] == {"cleanup.policy": "compact"}
    assert all(not topics[n]["configs"] for n in topics if n != "ota-control")
    # The deploy-time handler checks compaction with DescribeTopic.
    assert "describe_topic" in ota._TOPIC_PROVISIONER_CODE


# ---------------------------------------------------------------- MSK VPC placement (review G5 cycle 1)

def test_cluster_arn_without_vpc_is_refused():
    with pytest.raises(ValueError, match="MSK VPC"):
        _synth(msk_cluster_arn=_CLUSTER_ARN, vpc=None)


def test_partial_msk_network_ids_are_refused():
    with pytest.raises(ValueError, match="go together"):
        _synth(msk_cluster_arn=_CLUSTER_ARN, msk_vpc_id="vpc-0example0000000a",
               msk_subnet_ids=["subnet-0example000000a"])


def test_msk_network_ids_place_lambdas_and_flink_apps_in_the_msk_vpc():
    tpl = _synth(msk_cluster_arn=_CLUSTER_ARN, critical_events_enabled=True)
    want_subnets, want_sg = _MSK_NETWORK["msk_subnet_ids"], [_MSK_NETWORK["msk_security_group_id"]]
    fns = _of_type(tpl, "AWS::Lambda::Function")
    ota_fns = {k: v for k, v in fns.items() if str(v["Properties"].get("FunctionName", "")).startswith("cms-staging-ota")}
    assert ota_fns, sorted(fns)
    for k, v in ota_fns.items():
        cfg = v["Properties"].get("VpcConfig")
        assert cfg and cfg["SubnetIds"] == want_subnets and cfg["SecurityGroupIds"] == want_sg, (k, cfg)
    apps = _of_type(tpl, "AWS::KinesisAnalyticsV2::Application")
    assert apps
    for k, v in apps.items():
        (vpc_cfg,) = v["Properties"]["ApplicationConfiguration"]["VpcConfigurations"]
        assert vpc_cfg["SubnetIds"] == want_subnets and vpc_cfg["SecurityGroupIds"] == want_sg, (k, vpc_cfg)


def test_status_role_writes_idempotently_on_the_cluster_arn_only():
    """The status processor's producer is idempotent; MSK IAM checks WriteDataIdempotently on the cluster."""
    tpl = _synth(msk_cluster_arn=_CLUSTER_ARN, critical_events_enabled=True)

    def acts(st) -> list[str]:
        a = st.get("Action", [])
        return a if isinstance(a, list) else [a]
    holders = {role: [st for st in stmts if "kafka-cluster:WriteDataIdempotently" in acts(st)]
               for role, stmts in role_statements({ota.stack_name("staging"): tpl}).items()}
    holders = {r: s for r, s in holders.items() if s}
    status = ota.status_role_name("staging", "us-west-2")
    assert set(holders) == {status}, sorted(holders)
    (st,) = holders[status]
    assert st["Action"] in ("kafka-cluster:WriteDataIdempotently", ["kafka-cluster:WriteDataIdempotently"])
    assert st["Resource"] in (_CLUSTER_ARN, [_CLUSTER_ARN]), st
