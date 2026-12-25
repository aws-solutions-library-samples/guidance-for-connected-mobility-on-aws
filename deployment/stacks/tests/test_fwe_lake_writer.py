# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Synth tests for FweLakeWriter — task T6.2 (spec 2026-12-01-fwe-every-sample-stored).

Tests the FweLakeWriter construct by synthesizing it inside a minimal FweLakeStack.

Mutations applied before commit (each applied, suite re-run, mutant reverted):

  M-APP-NAME: change app name to f"cms-{stage}-flink-lake-writer"
    → test_app_name_does_not_start_with_flink_prefix FAIL ✓ caught

  M-RUNTIME: change runtime_environment to "FLINK-1_18"
    → test_runtime_is_flink_1_20 FAIL ✓ caught

  M-PARALLELISM: change parallelism=2
    → test_parallelism_is_1 FAIL ✓ caught

  M-CHECKPOINT: change checkpointing_enabled=False
    → test_checkpointing_enabled FAIL ✓ caught

  M-SNAPSHOT: change snapshots_enabled=False
    → test_snapshots_enabled FAIL ✓ caught

  M-MSK-TOPIC-WILD (from prompt): change topic resource to Fn.join("", [prefix, "topic/*"])
    → test_msk_topic_resource_exact FAIL ✓ caught

  M-DDB-TABLE-WILD (from prompt): change vehicles resource to
    stack.format_arn(..., resource_name=f"cms-{stage}-*")
    → test_ddb_vehicles_resource_is_exact FAIL ✓ caught

  M-BOOTSTRAP-NO-RAISE: remove the BOOTSTRAP_SERVERS check (always use "")
    → test_missing_bootstrap_servers_raises FAIL ✓ caught (error not raised at synth)

  M-JAR-NO-RAISE: remove the jar path existence check
    → test_missing_jar_raises FAIL ✓ caught

  M-AGENT-NO-RAISE: remove the fwe_agent.yaml existence check
    → test_missing_fwe_agent_yaml_raises FAIL ✓ caught

  M-TOPIC-NO-UUID (F11.1a): Fn.split("cluster/", …) instead of ":cluster/" →
    select(1) loses the UUID → test_msk_topic_resource_exact FAIL ✓ caught

  M-TOPIC-PREFIX-WILD (F11.1a): "/fw-telemetry-raw*" in join →
    test_msk_topic_resource_exact FAIL ✓ caught

  M-S3-ABORT-MISSING (F11.1a): remove s3:AbortMultipartUpload from actions →
    test_s3_statement_actions FAIL ✓ caught

  M-NO-BOOTSTRAP-PROP (F11.1b): drop "bootstrap.servers" from app_props →
    test_property_key_set_matches_java_settings FAIL ✓ caught

  M-MIN-PAUSE-0 (F11.1b): set min_pause_ms=0 instead of from YAML →
    test_min_pause_matches_yaml FAIL ✓ caught

  M-SAME-SUBNET (F11.1b): both subnets select(0) instead of select(0)/select(1) →
    test_distinct_subnet_indices FAIL ✓ caught

  M-LOCIDS-EMPTY (D8 / VSS 6.1): clear fwe_lake.yaml location_signal_ids (empty list) →
    test_location_signal_ids_passed_to_app FAIL ✓ caught
    (location.signal.ids becomes "" in template → assertion on non-empty value fails)

Run from deployment/:

    ~/connected-mobility-guidance-on-aws/deployment/.venv/bin/python \\
        -m pytest stacks/tests/test_fwe_lake_writer.py -v
"""
from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

import pytest
import yaml

# ── Path bootstrap ────────────────────────────────────────────────────────────
_HERE = Path(__file__).resolve().parent    # deployment/stacks/tests/
_STACKS = _HERE.parent                     # deployment/stacks/
_DEPLOYMENT = _STACKS.parent               # deployment/

for _p in (str(_DEPLOYMENT), str(_STACKS), str(_HERE)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

_STAGE = "staging"
_ACCOUNT = "123456789012"
_REGION = "us-west-2"
_FAKE_BOOTSTRAP = "b-1.cms-staging.kafka.us-west-2.amazonaws.com:9098"
_FAKE_MAX_TTL = 604800  # 7 days in seconds

_HASH = re.compile(r"[0-9A-F]{8}$")

# ── MSK intrinsic evaluator (small copy, see test_fwe_lake_iam_whole.py) ─────
# Evaluates Fn::ImportValue / Fn::Split / Fn::Select / Fn::Join to concrete
# strings; leaves other intrinsics (Ref, Fn::GetAtt) for the caller to handle.
_TEST_CLUSTER_ARN = (
    "arn:aws:kafka:us-west-2:123456789012:cluster"
    "/cms-staging-msk-cluster"
    "/4c526a5b-da08-4f1f-b64c-6d49471fc066-2"
)
_MSK_IMPORT_VALUES = {f"cms-{_STAGE}-msk-cluster-arn": _TEST_CLUSTER_ARN}


def _eval_cfn(node, import_values: dict):
    """Evaluate Fn::ImportValue/Split/Select/Join; leave other intrinsics as-is."""
    if isinstance(node, str):
        return node
    if isinstance(node, list):
        return [_eval_cfn(x, import_values) for x in node]
    if isinstance(node, dict):
        if "Fn::ImportValue" in node and len(node) == 1:
            k = node["Fn::ImportValue"]
            return import_values.get(k, f"${{ImportValue:{k}}}")
        if "Fn::Split" in node and len(node) == 1:
            delim, src = node["Fn::Split"]
            sv = _eval_cfn(src, import_values)
            return sv.split(delim) if isinstance(sv, str) else node
        if "Fn::Select" in node and len(node) == 1:
            idx, src = node["Fn::Select"]
            sl = _eval_cfn(src, import_values)
            return sl[idx] if isinstance(sl, list) and idx < len(sl) else node
        if "Fn::Join" in node and len(node) == 1:
            sep, parts = node["Fn::Join"]
            ep = [_eval_cfn(p, import_values) for p in parts]
            if all(isinstance(p, str) for p in ep):
                return sep.join(ep)
            return {"Fn::Join": [sep, ep]}
        return {k: _eval_cfn(v, import_values) for k, v in node.items()}
    return node


# ── Fixtures ──────────────────────────────────────────────────────────────────

@pytest.fixture(scope="module")
def _writer_tmp(tmp_path_factory):
    """Create temp writer JAR and fwe_agent.yaml for the module's synth fixtures."""
    d = tmp_path_factory.mktemp("writer_deps")

    # Tiny temp file — CDK only needs it to exist for hash computation
    jar = d / "fwe-lake-writer-1.0.0.jar"
    jar.write_bytes(b"PK\x05\x06" + b"\x00" * 18)  # minimal valid ZIP end-of-central-dir

    agent_yaml = d / "fwe_agent.yaml"
    agent_yaml.write_text(
        yaml.dump(
            {
                "store_and_forward": {
                    "max_time_to_live_seconds": _FAKE_MAX_TTL,
                }
            }
        )
    )

    orig_bs = os.environ.get("BOOTSTRAP_SERVERS")
    os.environ["BOOTSTRAP_SERVERS"] = _FAKE_BOOTSTRAP

    yield {"jar": str(jar), "agent_yaml": str(agent_yaml)}

    # Cleanup env
    if orig_bs is None:
        os.environ.pop("BOOTSTRAP_SERVERS", None)
    else:
        os.environ["BOOTSTRAP_SERVERS"] = orig_bs


@pytest.fixture(scope="module")
def template(_writer_tmp) -> dict:
    """Synthesize FweLakeStack with the writer and return the CloudFormation template."""
    try:
        import aws_cdk as cdk
        from aws_cdk import App, Environment
        from stacks.fwe_lake_stack import FweLakeStack
        from aspects.bucket_retain_aspect import BucketRetainAspect
    except ImportError as exc:
        pytest.skip(f"aws_cdk unavailable: {exc}")

    os.environ["DEPLOYMENT_STAGE"] = _STAGE
    app = App(context={"fwe_lake_alarm_email": "ops-test@example.com"})
    stack = FweLakeStack(
        app,
        f"cms-{_STAGE}-fwe-lake",
        stage=_STAGE,
        env=Environment(account=_ACCOUNT, region=_REGION),
        writer_jar_path=_writer_tmp["jar"],
        fwe_agent_yaml_path=_writer_tmp["agent_yaml"],
    )
    cdk.Aspects.of(stack).add(BucketRetainAspect())
    raw = app.synth().get_stack_by_name(f"cms-{_STAGE}-fwe-lake").template
    return json.loads(json.dumps(raw))


# ── Helpers ───────────────────────────────────────────────────────────────────

def _resources(t: dict, kind: str) -> dict:
    return {k: v for k, v in t.get("Resources", {}).items() if v["Type"] == kind}


def _base(lid: str) -> str:
    return _HASH.sub("", lid)


def _find_app(template: dict) -> dict:
    """Return the single KinesisAnalyticsV2 Application resource."""
    apps = _resources(template, "AWS::KinesisAnalyticsV2::Application")
    # Filter to the lake writer (not any other app that might be in the template)
    writer_apps = {
        k: v for k, v in apps.items()
        if "fwe-lake-writer" in v.get("Properties", {}).get("ApplicationName", "")
    }
    assert len(writer_apps) == 1, (
        f"Expected exactly 1 lake-writer Application, found {len(writer_apps)}. "
        f"Apps: {list(writer_apps.keys())}"
    )
    return next(iter(writer_apps.values()))


def _app_config(template: dict) -> dict:
    return _find_app(template)["Properties"]["ApplicationConfiguration"]


def _flink_config(template: dict) -> dict:
    return _app_config(template)["FlinkApplicationConfiguration"]


def _get_all_role_policy_statements(template: dict, role_base_lid: str) -> list[dict]:
    """Collect all IAM policy statements that apply to the writer role."""
    # Find the actual logical ID (with hash suffix)
    roles = {
        _base(k): k
        for k, v in template["Resources"].items()
        if v["Type"] == "AWS::IAM::Role"
    }
    assert role_base_lid in roles, (
        f"Role with base LID {role_base_lid!r} not found. "
        f"Available: {sorted(roles)}"
    )
    role_lid = roles[role_base_lid]

    stmts = []
    for res in template["Resources"].values():
        if res["Type"] != "AWS::IAM::Policy":
            continue
        for role_ref in res.get("Properties", {}).get("Roles", []):
            if isinstance(role_ref, dict) and role_ref.get("Ref") == role_lid:
                stmts.extend(res["Properties"]["PolicyDocument"]["Statement"])
    return stmts


def _stmt_actions(stmt: dict) -> set[str]:
    """Return the sorted action set for a statement."""
    actions = stmt.get("Action", [])
    if isinstance(actions, str):
        actions = [actions]
    return set(actions)


def _serialise(val) -> str:
    """Serialize a CFN token to a stable string for simple substring assertions."""
    if isinstance(val, str):
        return val
    return json.dumps(val, sort_keys=True)


# ── Application basics ────────────────────────────────────────────────────────

class TestAppBasics:
    def test_app_exists(self, template):
        """The lake writer application must be present in the template."""
        _find_app(template)  # asserts exactly one writer app

    def test_app_name(self, template):
        """App name must be cms-{stage}-fwe-lake-writer."""
        app = _find_app(template)
        assert app["Properties"]["ApplicationName"] == f"cms-{_STAGE}-fwe-lake-writer"

    def test_app_name_does_not_start_with_flink_prefix(self, template):
        """App name must NOT start with cms-{stage}-flink- so deploy-flink-fast
        (which acts on that prefix) cannot force-restart it with
        SKIP_RESTORE_FROM_SNAPSHOT (spec D2 snapshot-restore discipline).

        Mutation M-APP-NAME: change name to f"cms-{stage}-flink-lake-writer"
        → this test FAILS ✓ caught.
        """
        app = _find_app(template)
        name = app["Properties"]["ApplicationName"]
        forbidden_prefix = f"cms-{_STAGE}-flink-"
        assert not name.startswith(forbidden_prefix), (
            f"App name {name!r} starts with the forbidden prefix {forbidden_prefix!r}. "
            "deploy-flink-fast acts on this prefix and would restart the writer with "
            "SKIP_RESTORE_FROM_SNAPSHOT, breaking the Iceberg/Kafka offset alignment "
            "(spec D2). The name must be cms-{stage}-fwe-lake-writer."
        )

    def test_runtime_is_flink_1_20(self, template):
        """Runtime must be FLINK-1_20 (spec D2: Iceberg 1.20 compatibility).

        Mutation M-RUNTIME: change to FLINK-1_18 → FAIL ✓ caught.
        """
        app = _find_app(template)
        assert app["Properties"]["RuntimeEnvironment"] == "FLINK-1_20", (
            f"Expected FLINK-1_20, got {app['Properties']['RuntimeEnvironment']!r}"
        )

    def test_role_name_contains_region(self, template):
        """Writer role name must contain the region for cross-region safety."""
        roles = {
            k: v for k, v in template["Resources"].items()
            if v["Type"] == "AWS::IAM::Role"
            and "writer" in v.get("Properties", {}).get("RoleName", "").lower()
        }
        assert roles, "No writer IAM role found in template"
        for role in roles.values():
            rname = role["Properties"]["RoleName"]
            assert _REGION in rname or "${AWS::Region}" in _serialise(rname), (
                f"Writer role name {rname!r} does not contain the region. "
                "cross-region-namespace.md requires region suffix for IAM roles."
            )


# ── Flink application configuration ──────────────────────────────────────────

class TestFlinkConfig:
    def test_parallelism_is_1(self, template):
        """Parallelism must be 1 (spec D2: 1 KPU).

        Mutation M-PARALLELISM: change to 2 → FAIL ✓ caught.
        """
        para = _flink_config(template)["ParallelismConfiguration"]
        assert para["Parallelism"] == 1, (
            f"Expected Parallelism=1, got {para['Parallelism']}"
        )

    def test_parallelism_config_type_custom(self, template):
        """ParallelismConfiguration.ConfigurationType must be CUSTOM."""
        para = _flink_config(template)["ParallelismConfiguration"]
        assert para["ConfigurationType"] == "CUSTOM"

    def test_checkpointing_enabled(self, template):
        """Checkpointing must be enabled (spec D2: Iceberg commit on checkpoint).

        Mutation M-CHECKPOINT: set checkpointing_enabled=False → FAIL ✓ caught.
        """
        chk = _flink_config(template)["CheckpointConfiguration"]
        assert chk.get("CheckpointingEnabled") is True, (
            f"CheckpointingEnabled must be True; got {chk!r}"
        )

    def test_checkpoint_interval_matches_yaml(self, template):
        """Checkpoint interval must come from fwe_lake.yaml checkpoint_interval_ms."""
        from stacks.fwe_lake_stack import _load_settings
        settings = _load_settings()
        expected = settings["checkpoint_interval_ms"]
        chk = _flink_config(template)["CheckpointConfiguration"]
        assert chk["CheckpointInterval"] == expected, (
            f"CheckpointInterval {chk['CheckpointInterval']} != "
            f"fwe_lake.yaml checkpoint_interval_ms {expected}"
        )

    def test_checkpoint_config_type_custom(self, template):
        chk = _flink_config(template)["CheckpointConfiguration"]
        assert chk["ConfigurationType"] == "CUSTOM"

    def test_snapshots_enabled(self, template):
        """Snapshots must be enabled (spec D2: restore from latest snapshot on start).

        Mutation M-SNAPSHOT: set snapshots_enabled=False → FAIL ✓ caught.
        """
        snap = _app_config(template).get("ApplicationSnapshotConfiguration", {})
        assert snap.get("SnapshotsEnabled") is True, (
            f"SnapshotsEnabled must be True; got {snap!r}. "
            "Without snapshots, the writer cannot restore from the latest snapshot "
            "on start, risking Iceberg/Kafka offset misalignment (spec D2)."
        )


# ── VPC configuration ─────────────────────────────────────────────────────────

class TestVpcConfig:
    def test_vpc_configurations_present(self, template):
        """The app must have VPC configurations for MSK connectivity."""
        vpc_cfgs = _app_config(template).get("VpcConfigurations")
        assert vpc_cfgs and len(vpc_cfgs) == 1, (
            f"Expected exactly 1 VPC configuration, got {vpc_cfgs!r}"
        )

    def test_vpc_uses_msk_security_group_import(self, template):
        """The VPC SG must come from the cms-{stage}-msk-security-group-id export."""
        vpc_cfg = _app_config(template)["VpcConfigurations"][0]
        sg_ids = vpc_cfg["SecurityGroupIds"]
        assert len(sg_ids) == 1
        # The SG is imported via Fn::ImportValue
        sg_serialised = _serialise(sg_ids[0])
        assert "msk-security-group-id" in sg_serialised, (
            f"VPC security group ID {sg_serialised!r} does not use the MSK SG import"
        )

    def test_vpc_uses_msk_subnet_imports(self, template):
        """The VPC subnets must come from the cms-{stage}-msk-private-subnet-ids export."""
        vpc_cfg = _app_config(template)["VpcConfigurations"][0]
        subnet_ids = vpc_cfg["SubnetIds"]
        assert len(subnet_ids) == 2
        # Subnets are derived from the split of the MSK private-subnet-ids export
        combined = _serialise(subnet_ids)
        assert "msk-private-subnet-ids" in combined, (
            f"VPC subnet IDs {combined!r} do not use the MSK subnet import"
        )


# ── Application properties ────────────────────────────────────────────────────

class TestAppProperties:
    def _prop_map(self, template: dict) -> dict:
        """Return the FweLakeWriter property group's property_map."""
        groups = _app_config(template)["EnvironmentProperties"]["PropertyGroups"]
        for group in groups:
            if group.get("PropertyGroupId") == "FweLakeWriter":
                return group["PropertyMap"]
        raise AssertionError(
            f"Property group 'FweLakeWriter' not found. "
            f"Groups: {[g.get('PropertyGroupId') for g in groups]}"
        )

    def test_property_group_id_is_fwe_lake_writer(self, template):
        """Property group ID must be 'FweLakeWriter'."""
        self._prop_map(template)  # asserts the group exists

    def test_input_topic(self, template):
        props = self._prop_map(template)
        assert props.get("input.topic") == "fw-telemetry-raw"

    def test_group_id(self, template):
        props = self._prop_map(template)
        assert props.get("group.id") == "fwe-sample-lake-writer"

    def test_iam_sasl_settings_match_flink_stack(self, template):
        """IAM SASL settings must be identical to flink_stack.py ~536-540."""
        props = self._prop_map(template)
        assert props.get("security.protocol") == "SASL_SSL"
        assert props.get("sasl.mechanism") == "AWS_MSK_IAM"
        assert props.get("sasl.jaas.config") == (
            "software.amazon.msk.auth.iam.IAMLoginModule required;"
        )
        assert props.get("sasl.client.callback.handler.class") == (
            "software.amazon.msk.auth.iam.IAMClientCallbackHandler"
        )

    def test_decoder_table_name(self, template):
        props = self._prop_map(template)
        assert props.get("decoder.table") == f"cms-{_STAGE}-decoder-manifest"

    def test_vehicles_table_name(self, template):
        props = self._prop_map(template)
        assert props.get("vehicles.table") == f"cms-{_STAGE}-storage-vehicles"

    def test_location_prefixes_comma_joined(self, template):
        """location.prefixes must be comma-joined from fwe_lake.yaml."""
        from stacks.fwe_lake_stack import _load_settings
        settings = _load_settings()
        expected = ",".join(settings["location_signal_prefixes"])
        props = self._prop_map(template)
        assert props.get("location.prefixes") == expected

    def test_plausibility_max_age_seconds_is_ttl_plus_slack(self, template):
        """plausibility.max.age.seconds = fwe_agent.yaml TTL cap + fwe_lake.yaml slack.

        Uses _FAKE_MAX_TTL (from the fixture fwe_agent.yaml) + the real slack from
        fwe_lake.yaml.
        """
        from stacks.fwe_lake_stack import _load_settings
        settings = _load_settings()
        slack = settings["plausibility"]["max_age_slack_seconds"]
        expected = str(_FAKE_MAX_TTL + slack)
        props = self._prop_map(template)
        assert props.get("plausibility.max.age.seconds") == expected, (
            f"plausibility.max.age.seconds {props.get('plausibility.max.age.seconds')!r} "
            f"!= expected {expected!r} (ttl={_FAKE_MAX_TTL} + slack={slack})"
        )

    def test_plausibility_max_ahead_seconds(self, template):
        from stacks.fwe_lake_stack import _load_settings
        settings = _load_settings()
        expected = str(settings["plausibility"]["max_ahead_seconds"])
        props = self._prop_map(template)
        assert props.get("plausibility.max.ahead.seconds") == expected

    def test_warehouse_starts_with_s3(self, template):
        props = self._prop_map(template)
        warehouse = props.get("warehouse", "")
        # warehouse is Fn::Join(["s3://", bucket_name_ref, "/"]) — a CFN token
        warehouse_str = warehouse if isinstance(warehouse, str) else _serialise(warehouse)
        assert "s3://" in warehouse_str, (
            f"warehouse property must reference an s3:// URL; got {warehouse_str!r}"
        )


# ── IAM statements ────────────────────────────────────────────────────────────

class TestWriterIamStatements:
    """Exact-set assertion for every policy statement on the writer role."""

    def _stmts(self, template: dict) -> list[dict]:
        return _get_all_role_policy_statements(template, "LakeWriterWriterRole")

    def _find_stmt(self, template: dict, action_subset: set[str]) -> dict:
        """Find the statement whose action set is exactly action_subset."""
        for s in self._stmts(template):
            if _stmt_actions(s) == action_subset:
                return s
        raise AssertionError(
            f"No statement with actions {sorted(action_subset)} found. "
            f"Statements: {[sorted(_stmt_actions(s)) for s in self._stmts(template)]}"
        )

    def test_msk_cluster_statement_actions(self, template):
        s = self._find_stmt(template, {"kafka-cluster:Connect", "kafka-cluster:DescribeCluster"})
        assert s["Effect"] == "Allow"

    def test_msk_topic_statement_actions(self, template):
        s = self._find_stmt(template, {"kafka-cluster:DescribeTopic", "kafka-cluster:ReadData"})
        assert s["Effect"] == "Allow"

    def test_msk_topic_resource_exact(self, template):
        """The MSK DescribeTopic/ReadData resource must evaluate to the exact
        expected ARN — name, UUID, and topic name all present, no wildcard suffix.

        Uses _eval_cfn against _TEST_CLUSTER_ARN to evaluate the Fn::Split/Select/Join
        chain; the result must equal the expected string exactly.

        Mutations caught:
          M-TOPIC-NO-UUID: Fn.split("cluster/", …) → select(1)="cms-staging-msk-"
            (loses UUID) → evaluated ARN differs → FAIL ✓
          M-TOPIC-PREFIX-WILD: "/fw-telemetry-raw*" in join → differs → FAIL ✓
        """
        s = self._find_stmt(template, {"kafka-cluster:DescribeTopic", "kafka-cluster:ReadData"})
        resources = s.get("Resource", [])
        if isinstance(resources, dict):
            resources = [resources]
        assert len(resources) == 1, (
            f"MSK topic statement must have exactly 1 resource; got {len(resources)}"
        )
        topic_arn = _eval_cfn(resources[0], _MSK_IMPORT_VALUES)
        expected = (
            "arn:aws:kafka:us-west-2:123456789012"
            ":topic/cms-staging-msk-cluster"
            "/4c526a5b-da08-4f1f-b64c-6d49471fc066-2"
            "/fw-telemetry-raw"
        )
        assert topic_arn == expected, (
            f"MSK topic ARN {topic_arn!r} != {expected!r}.\n"
            "M-TOPIC-NO-UUID: Fn.split(':cluster/') required; plain 'cluster/' loses the UUID.\n"
            "M-TOPIC-PREFIX-WILD: resource must end with 'fw-telemetry-raw', not 'fw-telemetry-raw*'."
        )

    def test_msk_group_statement_actions(self, template):
        s = self._find_stmt(template, {"kafka-cluster:AlterGroup", "kafka-cluster:DescribeGroup"})
        assert s["Effect"] == "Allow"

    def test_msk_group_resource_exact(self, template):
        """The MSK group resource must evaluate to the exact expected ARN.

        Mutation M-MSK-GROUP-UUID: same fix as topic — split on plain 'cluster/'
        would lose the UUID here too → evaluated ARN differs → FAIL ✓.
        """
        s = self._find_stmt(template, {"kafka-cluster:AlterGroup", "kafka-cluster:DescribeGroup"})
        resources = s.get("Resource", [])
        if isinstance(resources, dict):
            resources = [resources]
        assert len(resources) == 1, (
            f"MSK group statement must have exactly 1 resource; got {len(resources)}"
        )
        group_arn = _eval_cfn(resources[0], _MSK_IMPORT_VALUES)
        expected = (
            "arn:aws:kafka:us-west-2:123456789012"
            ":group/cms-staging-msk-cluster"
            "/4c526a5b-da08-4f1f-b64c-6d49471fc066-2"
            "/fwe-sample-lake-writer*"
        )
        assert group_arn == expected, (
            f"MSK group ARN {group_arn!r} != {expected!r}."
        )

    def test_ddb_statement_actions(self, template):
        s = self._find_stmt(template, {"dynamodb:GetItem", "dynamodb:Query"})
        assert s["Effect"] == "Allow"

    def test_ddb_statement_has_three_resources(self, template):
        """DynamoDB must grant access to exactly 3 resources: decoder table,
        vehicles table, and vehicles VIN index."""
        s = self._find_stmt(template, {"dynamodb:GetItem", "dynamodb:Query"})
        resources = s.get("Resource", [])
        if isinstance(resources, dict):
            resources = [resources]
        assert len(resources) == 3, (
            f"DynamoDB statement must have 3 resources; got {len(resources)}: "
            f"{[_serialise(r) for r in resources]}"
        )

    def test_ddb_vehicles_resource_is_exact(self, template):
        """The vehicles DynamoDB resource must name the exact table, not a wildcard.

        Mutation M-DDB-TABLE-WILD: changing to table/cms-* → FAIL ✓ caught.
        """
        s = self._find_stmt(template, {"dynamodb:GetItem", "dynamodb:Query"})
        resources = s.get("Resource", [])
        if isinstance(resources, dict):
            resources = [resources]
        resources_str = " ".join(_serialise(r) for r in resources)
        assert f"cms-{_STAGE}-storage-vehicles" in resources_str, (
            f"DynamoDB resources do not name the exact vehicles table: {resources_str!r}"
        )
        assert "cms-*" not in resources_str and "storage-*" not in resources_str, (
            f"DynamoDB resources contain a wildcard: {resources_str!r}. "
            "Mutation M-DDB-TABLE-WILD would have widened access to all storage tables."
        )

    def test_ddb_includes_vin_index(self, template):
        """DynamoDB resources must include the vin-index."""
        s = self._find_stmt(template, {"dynamodb:GetItem", "dynamodb:Query"})
        resources = s.get("Resource", [])
        if isinstance(resources, dict):
            resources = [resources]
        resources_str = " ".join(_serialise(r) for r in resources)
        assert "vin-index" in resources_str, (
            f"DynamoDB resources do not include vin-index: {resources_str!r}"
        )

    def test_glue_statement_actions(self, template):
        s = self._find_stmt(template, {"glue:GetDatabase", "glue:GetTable", "glue:UpdateTable"})
        assert s["Effect"] == "Allow"

    def test_glue_statement_has_six_resources(self, template):
        """Glue must grant access to 6 resources: 4 tables + database + catalog."""
        s = self._find_stmt(template, {"glue:GetDatabase", "glue:GetTable", "glue:UpdateTable"})
        resources = s.get("Resource", [])
        if isinstance(resources, dict):
            resources = [resources]
        assert len(resources) == 6, (
            f"Glue statement must have 6 resources (4 tables + DB + catalog); "
            f"got {len(resources)}: {[_serialise(r) for r in resources]}"
        )

    def test_glue_includes_all_four_tables(self, template):
        s = self._find_stmt(template, {"glue:GetDatabase", "glue:GetTable", "glue:UpdateTable"})
        resources = s.get("Resource", [])
        if isinstance(resources, dict):
            resources = [resources]
        res_str = " ".join(_serialise(r) for r in resources)
        for table in ("signal_samples", "location_samples", "sample_errors", "active_dtc_snapshots"):
            assert table in res_str, (
                f"Glue resources missing table {table!r}: {res_str!r}"
            )

    def test_s3_statement_actions(self, template):
        """S3 table-prefix statement must include AbortMultipartUpload.

        Mutation M-S3-ABORT-MISSING: remove s3:AbortMultipartUpload →
        no statement with this exact action set found → FAIL ✓ caught.
        """
        for s in self._stmts(template):
            actions = _stmt_actions(s)
            if actions == {
                "s3:AbortMultipartUpload",
                "s3:DeleteObject",
                "s3:GetObject",
                "s3:ListBucket",
                "s3:PutObject",
            }:
                return
        raise AssertionError(
            "No S3 statement with exactly {AbortMultipartUpload, DeleteObject, GetObject, "
            "ListBucket, PutObject} found. "
            f"Statements: {[sorted(_stmt_actions(s)) for s in self._stmts(template)]}"
        )

    def test_s3_includes_four_table_prefixes(self, template):
        """S3 must grant access to signal_samples/, location_samples/, errors/, active_dtc_snapshots/."""
        for s in self._stmts(template):
            if _stmt_actions(s) == {
                "s3:AbortMultipartUpload",
                "s3:DeleteObject",
                "s3:GetObject",
                "s3:ListBucket",
                "s3:PutObject",
            }:
                resources = s.get("Resource", [])
                if isinstance(resources, dict):
                    resources = [resources]
                res_str = " ".join(_serialise(r) for r in resources)
                for prefix in ("signal_samples", "location_samples", "errors", "active_dtc_snapshots"):
                    assert prefix in res_str, (
                        f"S3 resources missing prefix {prefix!r}: {res_str!r}"
                    )
                return
        raise AssertionError("S3 lake bucket statement not found")

    def test_kms_statement_actions(self, template):
        s = self._find_stmt(template, {"kms:Decrypt", "kms:GenerateDataKey"})
        assert s["Effect"] == "Allow"

    def test_cloudwatch_logs_statement_actions(self, template):
        s = self._find_stmt(
            template,
            {
                "logs:CreateLogGroup",
                "logs:CreateLogStream",
                "logs:DescribeLogGroups",
                "logs:DescribeLogStreams",
                "logs:PutLogEvents",
            },
        )
        assert s["Effect"] == "Allow"

    def test_cloudwatch_logs_scoped_to_writer_log_group(self, template):
        """CloudWatch Logs resources must reference the writer's own log group."""
        s = self._find_stmt(
            template,
            {
                "logs:CreateLogGroup",
                "logs:CreateLogStream",
                "logs:DescribeLogGroups",
                "logs:DescribeLogStreams",
                "logs:PutLogEvents",
            },
        )
        resources = s.get("Resource", [])
        if isinstance(resources, dict):
            resources = [resources]
        res_str = " ".join(_serialise(r) for r in resources)
        assert f"cms-{_STAGE}-fwe-lake-writer" in res_str, (
            f"CloudWatch Logs resources do not reference the writer log group: {res_str!r}"
        )

    def test_vpc_eni_statement_actions(self, template):
        expected = {
            "ec2:CreateNetworkInterface",
            "ec2:CreateNetworkInterfacePermission",
            "ec2:DeleteNetworkInterface",
            "ec2:DescribeDhcpOptions",
            "ec2:DescribeNetworkInterfaces",
            "ec2:DescribeSecurityGroups",
            "ec2:DescribeSubnets",
            "ec2:DescribeVpcs",
        }
        s = self._find_stmt(template, expected)
        assert s["Effect"] == "Allow"

    def test_no_star_resource_outside_allowed_statements(self, template):
        """Only ec2:VpcEni actions may have Resource: '*'.

        All other statements must have specific resource ARNs.
        Note: cloudwatch:PutMetricData removed per review G6-8 cycle 1 (dropped stmt).
        """
        allowed_star_actions = {
            # EC2 VPC ENI actions require * (ENI ARNs are not known at deploy time)
            "ec2:CreateNetworkInterface",
            "ec2:CreateNetworkInterfacePermission",
            "ec2:DeleteNetworkInterface",
            "ec2:DescribeDhcpOptions",
            "ec2:DescribeNetworkInterfaces",
            "ec2:DescribeSecurityGroups",
            "ec2:DescribeSubnets",
            "ec2:DescribeVpcs",
        }
        for s in self._stmts(template):
            resources = s.get("Resource", [])
            if resources == "*" or resources == ["*"]:
                actions = _stmt_actions(s)
                unknown = actions - allowed_star_actions
                assert not unknown, (
                    f"Statement with actions {sorted(actions)} has Resource: '*' "
                    f"but {sorted(unknown)} are not in the allowed-star set. "
                    "Add a specific resource ARN."
                )


# ── Error-path tests (no synth needed) ────────────────────────────────────────

class TestFweLakeWriterErrors:
    """Synth raises clear errors for missing dependencies."""

    def _make_stack(self, writer_jar_path, fwe_agent_yaml_path=None):
        """Helper: instantiate a minimal FweLakeStack with the given writer params."""
        from aws_cdk import App, Environment
        from stacks.fwe_lake_stack import FweLakeStack
        app = App(context={"fwe_lake_alarm_email": "ops-test@example.com"})
        stack = FweLakeStack(
            app,
            f"cms-{_STAGE}-fwe-lake-err",
            stage=_STAGE,
            env=Environment(account=_ACCOUNT, region=_REGION),
            writer_jar_path=writer_jar_path,
            fwe_agent_yaml_path=fwe_agent_yaml_path,
        )
        app.synth()

    def test_missing_jar_raises(self, tmp_path, _writer_tmp):
        """Synth must raise FileNotFoundError when the JAR file doesn't exist.

        Mutation M-JAR-NO-RAISE: removing the existence check → no error raised →
        test_missing_jar_raises FAIL ✓ caught.
        """
        try:
            from aws_cdk import App, Environment
            from stacks.fwe_lake_stack import FweLakeStack
        except ImportError:
            pytest.skip("aws_cdk unavailable")

        missing_jar = str(tmp_path / "nonexistent.jar")
        with pytest.raises(FileNotFoundError, match="writer_jar_path"):
            self._make_stack(
                writer_jar_path=missing_jar,
                fwe_agent_yaml_path=_writer_tmp["agent_yaml"],
            )

    def test_missing_fwe_agent_yaml_raises(self, tmp_path, _writer_tmp):
        """Synth must raise FileNotFoundError when fwe_agent.yaml doesn't exist.

        Mutation M-AGENT-NO-RAISE: removing the existence check → no error raised →
        test_missing_fwe_agent_yaml_raises FAIL ✓ caught.
        """
        try:
            from aws_cdk import App, Environment
            from stacks.fwe_lake_stack import FweLakeStack
        except ImportError:
            pytest.skip("aws_cdk unavailable")

        missing_yaml = str(tmp_path / "nonexistent_fwe_agent.yaml")
        with pytest.raises(FileNotFoundError, match="fwe_agent_yaml_path"):
            self._make_stack(
                writer_jar_path=_writer_tmp["jar"],
                fwe_agent_yaml_path=missing_yaml,
            )

    def test_missing_ttl_key_in_fwe_agent_yaml_raises(self, tmp_path, _writer_tmp):
        """Synth must raise KeyError when store_and_forward.max_time_to_live_seconds
        is missing from fwe_agent.yaml.

        Mutation M-AGENT-NO-RAISE: also covers the key-check removal path.
        """
        try:
            from aws_cdk import App, Environment
            from stacks.fwe_lake_stack import FweLakeStack
        except ImportError:
            pytest.skip("aws_cdk unavailable")

        bad_yaml = tmp_path / "bad_fwe_agent.yaml"
        bad_yaml.write_text(yaml.dump({"store_and_forward": {}}))

        with pytest.raises(KeyError, match="max_time_to_live_seconds"):
            self._make_stack(
                writer_jar_path=_writer_tmp["jar"],
                fwe_agent_yaml_path=str(bad_yaml),
            )

    def test_missing_bootstrap_servers_raises(self, tmp_path, _writer_tmp, monkeypatch):
        """Synth must raise ValueError when BOOTSTRAP_SERVERS is unset.

        Mutation M-BOOTSTRAP-NO-RAISE: removing the BOOTSTRAP_SERVERS check →
        no error raised → test_missing_bootstrap_servers_raises FAIL ✓ caught.
        """
        try:
            from aws_cdk import App, Environment
            from stacks.fwe_lake_stack import FweLakeStack
        except ImportError:
            pytest.skip("aws_cdk unavailable")

        monkeypatch.delenv("BOOTSTRAP_SERVERS", raising=False)
        with pytest.raises(ValueError, match="BOOTSTRAP_SERVERS"):
            self._make_stack(
                writer_jar_path=_writer_tmp["jar"],
                fwe_agent_yaml_path=_writer_tmp["agent_yaml"],
            )

    def test_blank_bootstrap_servers_raises(self, tmp_path, _writer_tmp, monkeypatch):
        """Only separators/blanks (e.g. " , ") is as unset as no value."""
        try:
            from aws_cdk import App, Environment  # noqa: F401
        except ImportError:
            pytest.skip("aws_cdk unavailable")
        monkeypatch.setenv("BOOTSTRAP_SERVERS", " , ")
        with pytest.raises(ValueError, match="BOOTSTRAP_SERVERS"):
            self._make_stack(
                writer_jar_path=_writer_tmp["jar"],
                fwe_agent_yaml_path=_writer_tmp["agent_yaml"],
            )


class TestBootstrapServersDeterministic:
    """`aws kafka get-bootstrap-brokers` returns the brokers in no fixed order; on 2026-12-06 the
    step 3 lake diff showed the running writer's `bootstrap.servers` going from "b-1,b-2" to
    "b-2,b-1" with nothing else changed, which would update and restart the writer on every lake
    deploy. Synth sorts the list, so both orders give the same property.
    Mutation M-BS-UNSORTED (drop the sort) → test_both_orders_same_property FAIL.
    """

    _B1 = "b-1.cmsstagingmskcluster.example.c2.kafka.us-west-2.amazonaws.com:9098"
    _B2 = "b-2.cmsstagingmskcluster.example.c2.kafka.us-west-2.amazonaws.com:9098"

    def _bootstrap_prop(self, _writer_tmp, monkeypatch, value: str) -> str:
        try:
            from aws_cdk import App, Environment
            from stacks.fwe_lake_stack import FweLakeStack
        except ImportError:
            pytest.skip("aws_cdk unavailable")
        monkeypatch.setenv("BOOTSTRAP_SERVERS", value)
        app = App(context={"fwe_lake_alarm_email": "ops-test@example.com"})
        FweLakeStack(app, f"cms-{_STAGE}-fwe-lake", stage=_STAGE,
                     env=Environment(account=_ACCOUNT, region=_REGION),
                     writer_jar_path=_writer_tmp["jar"],
                     fwe_agent_yaml_path=_writer_tmp["agent_yaml"])
        t = json.loads(json.dumps(app.synth().get_stack_by_name(f"cms-{_STAGE}-fwe-lake").template))
        groups = _app_config(t)["EnvironmentProperties"]["PropertyGroups"]
        return next(g["PropertyMap"]["bootstrap.servers"] for g in groups
                    if "bootstrap.servers" in g["PropertyMap"])

    def test_both_orders_same_property(self, _writer_tmp, monkeypatch):
        a = self._bootstrap_prop(_writer_tmp, monkeypatch, f"{self._B1},{self._B2}")
        b = self._bootstrap_prop(_writer_tmp, monkeypatch, f"{self._B2},{self._B1}")
        assert a == b == f"{self._B1},{self._B2}"

    def test_whitespace_trimmed(self, _writer_tmp, monkeypatch):
        assert (self._bootstrap_prop(_writer_tmp, monkeypatch, f" {self._B2} , {self._B1} ")
                == f"{self._B1},{self._B2}")


class TestWriterTemplateIsAscii:
    """Every string in the template with the writer is ASCII (IAM rejects a role Description
    outside Latin-1 printable, cfn-lint E3031). test_fwe_lake_stack.py's check synthesizes
    without the writer, so it can't see the writer role's description.
    Mutation: an em-dash back in the writer role description → caught.
    """

    def test_no_non_ascii_strings(self, template):
        bad = []

        def walk(node, path):
            if isinstance(node, dict):
                for k, v in node.items():
                    walk(v, f"{path}.{k}")
            elif isinstance(node, list):
                for i, v in enumerate(node):
                    walk(v, f"{path}[{i}]")
            elif isinstance(node, str) and any(ord(c) > 127 for c in node):
                bad.append((path, node[:80]))

        walk(template, "")
        assert not bad, f"non-ASCII strings in the template: {bad}"


# ── F11.1b: Logging, run_configuration, min pause, distinct subnets ───────────

class TestCloudWatchLogging:
    """The writer must have a LogGroup, LogStream, and ApplicationCloudWatchLoggingOption
    so Managed Flink can deliver application logs (review G6-8 cycle 1 Warning 1).

    Without these, fail-fast messages from Settings, TableCheck, and DecodeFunction
    are invisible after a failed start.
    """

    def test_log_group_exists(self, template):
        """An AWS::Logs::LogGroup must exist for the writer's log group name."""
        log_groups = _resources(template, "AWS::Logs::LogGroup")
        writer_groups = {
            k: v for k, v in log_groups.items()
            if "fwe-lake-writer" in _serialise(v.get("Properties", {}).get("LogGroupName", ""))
        }
        assert writer_groups, (
            f"No AWS::Logs::LogGroup with 'fwe-lake-writer' in LogGroupName. "
            f"All log groups: {[v.get('Properties', {}).get('LogGroupName') for v in log_groups.values()]}"
        )

    def test_log_group_name(self, template):
        """The log group name must be /aws/kinesis-analytics/cms-{stage}-fwe-lake-writer."""
        log_groups = _resources(template, "AWS::Logs::LogGroup")
        expected_name = f"/aws/kinesis-analytics/cms-{_STAGE}-fwe-lake-writer"
        found = any(
            v.get("Properties", {}).get("LogGroupName") == expected_name
            for v in log_groups.values()
        )
        assert found, (
            f"Expected log group with name {expected_name!r}. "
            f"Found: {[v.get('Properties', {}).get('LogGroupName') for v in log_groups.values()]}"
        )

    def test_log_group_has_retention(self, template):
        """The writer log group must have a retention policy."""
        log_groups = _resources(template, "AWS::Logs::LogGroup")
        expected_name = f"/aws/kinesis-analytics/cms-{_STAGE}-fwe-lake-writer"
        for v in log_groups.values():
            if v.get("Properties", {}).get("LogGroupName") == expected_name:
                retention = v.get("Properties", {}).get("RetentionInDays")
                assert retention is not None and retention > 0, (
                    f"Writer log group {expected_name!r} must have a positive RetentionInDays. "
                    f"Got: {retention!r}"
                )
                return
        pytest.fail(f"Writer log group {expected_name!r} not found")

    def test_log_stream_exists(self, template):
        """An AWS::Logs::LogStream named kinesis-analytics-log-stream must exist."""
        log_streams = _resources(template, "AWS::Logs::LogStream")
        stream_names = [
            v.get("Properties", {}).get("LogStreamName")
            for v in log_streams.values()
        ]
        assert "kinesis-analytics-log-stream" in stream_names, (
            f"No log stream named 'kinesis-analytics-log-stream'. Found: {stream_names}"
        )

    def test_log_group_and_stream_have_delete_policy(self, template):
        """The writer log group and stream must have DeletionPolicy: Delete.

        RemovalPolicy.RETAIN leaves the named log group behind when the writer is
        disabled (DEPLOY_FWE_LAKE_WRITER=false) or on rollback, causing the next
        deploy to fail with 'log group already exists' (review G6-8 cycle 2 Warning 1,
        same defect as issues/2026-09-13-phase1-blocked-orphaned-provisioning-log-group/).
        RetainExceptOnCreate would only cover the rollback path; DESTROY covers all three.

        Mutation M-LOG-RETAIN (RemovalPolicy.DESTROY → RETAIN): DeletionPolicy becomes
        'Retain' in the template; this test FAIL ✓ caught.
        """
        log_groups = _resources(template, "AWS::Logs::LogGroup")
        writer_groups = {
            k: v for k, v in log_groups.items()
            if "fwe-lake-writer" in _serialise(v.get("Properties", {}).get("LogGroupName", ""))
        }
        assert writer_groups, "No writer log group found"
        for lid, v in writer_groups.items():
            policy = v.get("DeletionPolicy")
            assert policy == "Delete", (
                f"Writer log group {lid!r} must have DeletionPolicy: Delete to avoid "
                f"orphaned log groups on rollback, got {policy!r}."
            )

        log_streams = _resources(template, "AWS::Logs::LogStream")
        writer_streams = {
            k: v for k, v in log_streams.items()
            if v.get("Properties", {}).get("LogStreamName") == "kinesis-analytics-log-stream"
        }
        assert writer_streams, "No kinesis-analytics-log-stream found"
        for lid, v in writer_streams.items():
            policy = v.get("DeletionPolicy")
            assert policy == "Delete", (
                f"Writer log stream {lid!r} must have DeletionPolicy: Delete to avoid "
                f"orphaned log streams on rollback, got {policy!r}."
            )

    def test_logging_option_exists(self, template):
        """An AWS::KinesisAnalyticsV2::ApplicationCloudWatchLoggingOption must exist
        for the writer application."""
        opts = _resources(template, "AWS::KinesisAnalyticsV2::ApplicationCloudWatchLoggingOption")
        # The option must reference the writer app by name
        writer_opts = {
            k: v for k, v in opts.items()
            if "fwe-lake-writer" in _serialise(v)
        }
        assert writer_opts, (
            f"No ApplicationCloudWatchLoggingOption for the lake writer. "
            f"All options: {list(opts.keys())}"
        )

    def test_logging_option_stream_arn_inside_logs_resources(self, template):
        """The logging option's LogStreamARN must equal the ARN for the writer's log
        stream, and the IAM grant must include the log group and its ':*' sub-ARN.

        M-LOG-OPTION-OTHER-GROUP: changing the ARN to reference a different log group
        (e.g. '…fwe-lake-writer-app:log-stream:…') is caught here because the ARN
        no longer equals the expected ARN built from the writer's log group name
        (review G6-8 cycle 2 Suggestion).
        """
        # Find the logging option
        opts = _resources(template, "AWS::KinesisAnalyticsV2::ApplicationCloudWatchLoggingOption")
        writer_opts = {k: v for k, v in opts.items() if "fwe-lake-writer" in _serialise(v)}
        assert writer_opts, "No writer ApplicationCloudWatchLoggingOption found"
        opt = next(iter(writer_opts.values()))
        stream_arn = opt["Properties"]["CloudWatchLoggingOption"]["LogStreamARN"]

        # Build the expected ARN structure directly (matches CDK format_arn with COLON_RESOURCE_NAME).
        log_group_name = f"/aws/kinesis-analytics/cms-{_STAGE}-fwe-lake-writer"
        expected_arn = {
            "Fn::Join": [
                "",
                [
                    "arn:",
                    {"Ref": "AWS::Partition"},
                    f":logs:{_REGION}:{_ACCOUNT}:log-group:{log_group_name}"
                    ":log-stream:kinesis-analytics-log-stream",
                ],
            ]
        }
        assert stream_arn == expected_arn, (
            f"Logging option LogStreamARN {stream_arn!r} does not equal "
            f"the expected ARN {expected_arn!r}. "
            "M-LOG-OPTION-OTHER-GROUP: ARN must name the writer's log group exactly."
        )

        # Also assert the writer log stream's LogGroupName refers to the same group
        # the IAM statement names (stream connects to the right group).
        log_streams = _resources(template, "AWS::Logs::LogStream")
        writer_stream = None
        for v in log_streams.values():
            if v.get("Properties", {}).get("LogStreamName") == "kinesis-analytics-log-stream":
                writer_stream = v
                break
        assert writer_stream is not None, "kinesis-analytics-log-stream not found"
        # The stream's LogGroupName must reference the writer's log group resource
        # (via a Ref, since CDK creates it inline). Verify the Ref points to the
        # same resource that holds the writer log group name.
        stream_lg_ref = writer_stream["Properties"]["LogGroupName"]
        # Find the writer log group resource logical ID
        log_groups = _resources(template, "AWS::Logs::LogGroup")
        writer_lg_lid = None
        for lid, v in log_groups.items():
            if "fwe-lake-writer" in _serialise(v.get("Properties", {}).get("LogGroupName", "")):
                writer_lg_lid = lid
                break
        assert writer_lg_lid is not None, "Writer log group resource not found in template"
        expected_ref = {"Ref": writer_lg_lid}
        assert stream_lg_ref == expected_ref, (
            f"kinesis-analytics-log-stream LogGroupName {stream_lg_ref!r} "
            f"does not reference the writer log group resource ({expected_ref!r})."
        )

        # The IAM statement resources must include the writer's log group
        logs_stmt = None
        for s in _get_all_role_policy_statements(template, "LakeWriterWriterRole"):
            if _stmt_actions(s) >= {"logs:PutLogEvents"}:
                logs_stmt = s
                break
        assert logs_stmt is not None, "No CloudWatch Logs statement on writer role"

        resources = logs_stmt.get("Resource", [])
        if isinstance(resources, dict):
            resources = [resources]
        resources_str = " ".join(_serialise(r) for r in resources)

        # The log group path must appear in the IAM resources
        assert log_group_name in resources_str, (
            f"CloudWatch Logs IAM resources {resources_str!r} do not cover the "
            f"log group {log_group_name!r}."
        )
        # The ":*" variant must be present to cover log-stream sub-ARNs
        star_resource = any(
            (log_group_name + ":*") in _serialise(r)
            for r in resources
        )
        assert star_resource, (
            f"CloudWatch Logs IAM resources {resources_str!r} do not include a "
            f"':*' wildcard variant for log group {log_group_name!r}."
        )


class TestRunConfiguration:
    """The writer application must pin run_configuration to restore from the latest
    snapshot with allow_non_restored_state=False (review G6-8 cycle 1 Suggestion).

    Without this, a JAR update through CloudFormation would start the app from
    scratch and risk Iceberg/Kafka offset misalignment (spec D2).
    """

    def _run_config(self, template: dict) -> dict:
        app = _find_app(template)
        rc = app["Properties"].get("RunConfiguration")
        assert rc is not None, (
            "CfnApplication must have a RunConfiguration property pinning "
            "RESTORE_FROM_LATEST_SNAPSHOT (spec D2, review G6-8 cycle 1 Suggestion)."
        )
        return rc

    def test_run_configuration_exists(self, template):
        """The application must have a RunConfiguration."""
        self._run_config(template)  # asserts it exists

    def test_application_restore_type_is_latest_snapshot(self, template):
        """ApplicationRestoreType must be RESTORE_FROM_LATEST_SNAPSHOT.

        Mutation M-RESTORE-TYPE: change to SKIP_RESTORE_FROM_SNAPSHOT → FAIL ✓.
        """
        rc = self._run_config(template)
        arc = rc.get("ApplicationRestoreConfiguration", {})
        restore_type = arc.get("ApplicationRestoreType")
        assert restore_type == "RESTORE_FROM_LATEST_SNAPSHOT", (
            f"ApplicationRestoreType must be 'RESTORE_FROM_LATEST_SNAPSHOT' "
            f"(spec D2: every start must resume from the last snapshot). "
            f"Got: {restore_type!r}"
        )

    def test_allow_non_restored_state_is_false(self, template):
        """AllowNonRestoredState must be False so the app fails rather than starting
        from scratch when the snapshot is incompatible.

        Mutation M-ALLOW-NON-RESTORED: set to True → FAIL ✓.
        """
        rc = self._run_config(template)
        frc = rc.get("FlinkRunConfiguration", {})
        allow = frc.get("AllowNonRestoredState")
        assert allow is False, (
            f"AllowNonRestoredState must be False (review G6-8 cycle 1 Suggestion). "
            f"Got: {allow!r}. "
            "Setting this to True would allow the app to start from scratch on a "
            "snapshot-incompatible upgrade, risking data duplication."
        )


class TestCheckpointMinPause:
    """The minimum pause between checkpoints must come from fwe_lake.yaml, not be
    hard-coded, and must be ≥ 60000 ms (review G6-8 cycle 1 Suggestion).

    Mutation M-MIN-PAUSE-0: set min_pause_ms=0 hard-coded → test_min_pause_matches_yaml FAIL ✓.
    """

    # Minimum acceptable pause (spec D2: at least 1 minute)
    _MIN_PAUSE_FLOOR_MS = 60_000

    def test_min_pause_matches_yaml(self, template):
        """MinPauseBetweenCheckpoints must equal fwe_lake.yaml min_pause_between_checkpoints_ms.

        Mutation M-MIN-PAUSE-0: hard-code 0 → value 0 ≠ YAML value → FAIL ✓.
        """
        from stacks.fwe_lake_stack import _load_settings
        settings = _load_settings()
        expected_ms = settings["min_pause_between_checkpoints_ms"]
        chk = _flink_config(template)["CheckpointConfiguration"]
        actual = chk.get("MinPauseBetweenCheckpoints")
        assert actual == expected_ms, (
            f"MinPauseBetweenCheckpoints {actual!r} != "
            f"fwe_lake.yaml min_pause_between_checkpoints_ms {expected_ms!r}. "
            "The value must come from YAML, not be hard-coded."
        )

    def test_min_pause_yaml_value_at_least_floor(self, template):
        """The YAML value for min_pause_between_checkpoints_ms must be ≥ 60000 ms (1 min,
        spec D2).

        This catches a misconfiguration in fwe_lake.yaml before it reaches a deploy.
        Mutation M-MIN-PAUSE-YAML-LOW: set fwe_lake.yaml min_pause_between_checkpoints_ms=0
        → YAML value 0 < 60000 → FAIL ✓.
        """
        from stacks.fwe_lake_stack import _load_settings
        settings = _load_settings()
        pause_ms = settings["min_pause_between_checkpoints_ms"]
        assert pause_ms >= self._MIN_PAUSE_FLOOR_MS, (
            f"fwe_lake.yaml min_pause_between_checkpoints_ms {pause_ms!r} < "
            f"{self._MIN_PAUSE_FLOOR_MS} ms (spec D2 minimum 1 minute between checkpoints)."
        )


class TestDistinctSubnets:
    """The VPC configuration must use two distinct subnet slots (Fn::Select 0 and 1),
    not the same subnet twice.

    Mutation M-SAME-SUBNET: both subnets select(0) → assertion on distinct indices FAIL ✓.
    """

    def test_distinct_subnet_indices(self, template):
        """SubnetIds must have two entries selected at different indices from the MSK
        private-subnet-ids export.

        Mutation M-SAME-SUBNET: both Fn::Select(0, ...) → both entries identical →
        FAIL ✓ caught.
        """
        vpc_cfg = _app_config(template)["VpcConfigurations"][0]
        subnet_ids = vpc_cfg["SubnetIds"]
        assert len(subnet_ids) == 2, (
            f"Expected 2 SubnetIds, got {len(subnet_ids)}: {subnet_ids}"
        )
        # Each subnet must be a Fn::Select at a different index
        indices = []
        for s in subnet_ids:
            if isinstance(s, dict) and "Fn::Select" in s:
                idx, _src = s["Fn::Select"]
                indices.append(idx)
        assert len(indices) == 2, (
            f"Both subnets must use Fn::Select; got {subnet_ids}"
        )
        assert indices[0] != indices[1], (
            f"Both subnets use the same Fn::Select index {indices[0]}. "
            "Mutation M-SAME-SUBNET: both subnets select(0) would put the app in "
            "a single AZ, losing MSK replication benefit (spec D2 VPC config)."
        )
        assert sorted(indices) == [0, 1], (
            f"Subnet indices must be [0, 1]; got {indices}"
        )


class TestPropertyKeySet:
    """The property map's key set must exactly match the keys that FweSampleLakeWriter.Settings
    requires via req(props, "...") and reqLong(props, "...") calls.

    A key added to Java Settings but missing in CDK → app start fails with a clear error.
    A key in CDK but absent from Settings → silent dead property (never read).

    Mutation M-NO-BOOTSTRAP-PROP: drop "bootstrap.servers" from app_props →
      Java-parsed keys ≠ CDK keys → FAIL ✓ caught.

    spec: review G6-8 cycle 1 Warning 2 (property key contract unpinned).
    """

    # Required and optional keys as parsed from FweSampleLakeWriter.java's
    # req/reqLong/optCsvIntSet calls.
    # Keep this literal beside the Java source; update if Settings changes.
    _JAVA_REQUIRED_KEYS = frozenset({
        "bootstrap.servers",
        "sasl.client.callback.handler.class",
        "sasl.jaas.config",
        "sasl.mechanism",
        "security.protocol",
        "group.id",
        "input.topic",
        "glue.database",
        "warehouse",
        "decoder.table",
        "vehicles.table",
        "plausibility.max.age.seconds",
        "plausibility.max.ahead.seconds",
        "location.prefixes",
        # optional (spec D8 fail-safe): read via optCsvIntSet, default empty Set
        "location.signal.ids",
        # optional (VSS 6.1 D10, review g3d2 W1): read via optBool, default false
        "retired.ids.remap",
    })

    def _prop_map(self, template: dict) -> dict:
        """Return the FweLakeWriter property group's property_map."""
        groups = _app_config(template)["EnvironmentProperties"]["PropertyGroups"]
        for group in groups:
            if group.get("PropertyGroupId") == "FweLakeWriter":
                return group["PropertyMap"]
        raise AssertionError(
            f"Property group 'FweLakeWriter' not found. "
            f"Groups: {[g.get('PropertyGroupId') for g in groups]}"
        )

    def test_property_key_set_matches_java_settings(self, template):
        """The CDK property map keys must exactly equal the keys required by
        FweSampleLakeWriter.Settings (parsed from the Java source).

        Mutation M-NO-BOOTSTRAP-PROP: drop 'bootstrap.servers' →
          CDK keys ⊂ Java keys (missing 'bootstrap.servers') → FAIL ✓ caught.
        """
        prop_map = self._prop_map(template)
        cdk_keys = frozenset(prop_map.keys())
        assert cdk_keys == self._JAVA_REQUIRED_KEYS, (
            f"CDK property keys do not match Java Settings.req keys.\n"
            f"  CDK only: {sorted(cdk_keys - self._JAVA_REQUIRED_KEYS)}\n"
            f"  Java only: {sorted(self._JAVA_REQUIRED_KEYS - cdk_keys)}\n"
            "Update app_props in fwe_lake_writer.py or _JAVA_REQUIRED_KEYS to match."
        )

    def test_java_required_keys_match_source(self):
        """Parse FweSampleLakeWriter.java's req(props, '...') / reqLong(props, '...') calls
        and assert the literal _JAVA_REQUIRED_KEYS matches them exactly.

        This test fails if a req() call is added to or removed from Settings
        without updating _JAVA_REQUIRED_KEYS and app_props.
        """
        import re
        java_src = (
            Path(_DEPLOYMENT).parent
            / "modules"
            / "fwe-lake-writer"
            / "src"
            / "main"
            / "java"
            / "com"
            / "cms"
            / "fwelakewriter"
            / "FweSampleLakeWriter.java"
        )
        assert java_src.is_file(), (
            f"FweSampleLakeWriter.java not found at {java_src}. "
            "Cannot verify property key contract."
        )
        source = java_src.read_text()
        # Match req(props, "key"), reqLong(props, "key", min, max),
        # optCsvIntSet(props, "key") and optBool(props, "key") — required AND optional property reads.
        pattern = re.compile(r'\b(?:req(?:Long)?|optCsvIntSet|optBool)\s*\(\s*props\s*,\s*"([^"]+)"')
        parsed_keys = frozenset(pattern.findall(source))
        assert parsed_keys, f"No req()/optCsvIntSet(props, ...) calls found in {java_src}"
        assert parsed_keys == self._JAVA_REQUIRED_KEYS, (
            f"_JAVA_REQUIRED_KEYS literal does not match actual req()/optCsvIntSet() calls in "
            f"FweSampleLakeWriter.java.\n"
            f"  Literal only: {sorted(self._JAVA_REQUIRED_KEYS - parsed_keys)}\n"
            f"  Source only: {sorted(parsed_keys - self._JAVA_REQUIRED_KEYS)}\n"
            "Update _JAVA_REQUIRED_KEYS to match."
        )

    def test_retired_ids_remap_passed_from_yaml_on_after_step3(self, template):
        """retired.ids.remap carries fwe_lake.yaml retired_ids_remap, false until the restart after VSS 6.1 D7 step 3
        (review g3d2 W1) and true from then (T3.5, tasks.md D2.6)."""
        from stacks.fwe_lake_stack import _load_settings
        settings = _load_settings()
        assert settings["retired_ids_remap"] is True, "fwe_lake.yaml retired_ids_remap is on after D7 step 3"
        assert self._prop_map(template)["retired.ids.remap"] == "true"

    def test_location_signal_ids_passed_to_app(self, template):
        """location.signal.ids must be present and non-empty in the FweLakeWriter property group.

        Verifies that IDs 233 and 234 (the geofence rename signals from VSS 6.1) are present;
        these are the critical entries — after migration their new paths won't match the
        'Vehicle.Fleet.Geofence.Center.' prefix, so only the ID guard keeps them in
        location_samples (spec D8).

        Mutation M-LOCIDS-EMPTY: clearing fwe_lake.yaml location_signal_ids →
          location.signal.ids="" in template → assertion on non-empty value FAIL ✓ caught.
        """
        prop_map = self._prop_map(template)
        ids_prop = prop_map.get("location.signal.ids", "")
        assert ids_prop, (
            "location.signal.ids must not be empty in the FweLakeWriter property group. "
            "Mutation M-LOCIDS-EMPTY: clearing fwe_lake.yaml location_signal_ids → "
            "empty value → renamed geofence signals (233/234) fall through to signal_samples."
        )
        # Must be numeric CSV
        parts = [p.strip() for p in ids_prop.split(",") if p.strip()]
        assert all(p.isdigit() for p in parts), (
            f"location.signal.ids must be a comma-separated list of integers; got {ids_prop!r}"
        )
        int_ids = {int(p) for p in parts}
        # 233 and 234 are the critical geofence rename signals — they MUST be present
        for required_id in (233, 234):
            assert required_id in int_ids, (
                f"location.signal.ids is missing ID {required_id} (VSS 6.1 geofence rename signal). "
                f"Got: {ids_prop!r}. "
                "Without this ID, Vehicle.CMS.Fleet.Geofence.Center.* will fall into signal_samples "
                "after migration (spec D8)."
            )


# ── F11.1b: Synth error-path tests for new validation ─────────────────────────

class TestSynthValidation:
    """Synth must refuse invalid configurations (review G6-8 cycle 1 Warning 2):
    - TTL cap not an int
    - TTL cap ≤ 0
    - max_ttl + slack > 63,072,000
    - Empty location_signal_prefixes
    """

    def _make_stack_with_agent(self, agent_yaml_content: str, settings_override=None):
        """Helper: synth FweLakeStack with custom fwe_agent.yaml content."""
        from aws_cdk import App, Environment
        from stacks.fwe_lake_stack import FweLakeStack, _load_settings
        import tempfile

        tmp = tempfile.mkdtemp()
        jar = Path(tmp) / "fwe-lake-writer-1.0.0.jar"
        jar.write_bytes(b"PK\x05\x06" + b"\x00" * 18)
        agent = Path(tmp) / "fwe_agent.yaml"
        agent.write_text(agent_yaml_content)

        orig_bs = os.environ.get("BOOTSTRAP_SERVERS")
        os.environ["BOOTSTRAP_SERVERS"] = _FAKE_BOOTSTRAP
        try:
            app = App(context={"fwe_lake_alarm_email": "ops-test@example.com"})
            FweLakeStack(
                app,
                f"cms-{_STAGE}-fwe-lake-err",
                stage=_STAGE,
                env=Environment(account=_ACCOUNT, region=_REGION),
                writer_jar_path=str(jar),
                fwe_agent_yaml_path=str(agent),
            )
            app.synth()
        finally:
            if orig_bs is None:
                os.environ.pop("BOOTSTRAP_SERVERS", None)
            else:
                os.environ["BOOTSTRAP_SERVERS"] = orig_bs
            import shutil
            shutil.rmtree(tmp, ignore_errors=True)

    def test_synth_refuses_non_int_ttl(self):
        """Synth must raise TypeError when max_time_to_live_seconds is not an int
        (e.g. a float from YAML: ``604800.0``)."""
        try:
            from aws_cdk import App
        except ImportError:
            pytest.skip("aws_cdk unavailable")
        with pytest.raises(TypeError, match="max_time_to_live_seconds"):
            self._make_stack_with_agent(
                yaml.dump({"store_and_forward": {"max_time_to_live_seconds": 604800.0}})
            )

    def test_synth_refuses_zero_ttl(self):
        """Synth must raise ValueError when max_time_to_live_seconds is 0."""
        try:
            from aws_cdk import App
        except ImportError:
            pytest.skip("aws_cdk unavailable")
        with pytest.raises(ValueError, match="max_time_to_live_seconds"):
            self._make_stack_with_agent(
                yaml.dump({"store_and_forward": {"max_time_to_live_seconds": 0}})
            )

    def test_synth_refuses_negative_ttl(self):
        """Synth must raise ValueError when max_time_to_live_seconds is negative."""
        try:
            from aws_cdk import App
        except ImportError:
            pytest.skip("aws_cdk unavailable")
        with pytest.raises(ValueError, match="max_time_to_live_seconds"):
            self._make_stack_with_agent(
                yaml.dump({"store_and_forward": {"max_time_to_live_seconds": -1}})
            )

    def test_synth_refuses_ttl_plus_slack_exceeds_limit(self):
        """Synth must raise ValueError when max_ttl + slack > 63,072,000.

        Plausibility.MAX_AGE_SECONDS_LIMIT = 63,072,000 (730 days).  A value above
        this causes reqLong to throw at app start, which is a deploy-time failure.
        """
        try:
            from aws_cdk import App
        except ImportError:
            pytest.skip("aws_cdk unavailable")
        # Slack from fwe_lake.yaml is 86400; limit is 63_072_000; so TTL > 62_985_600 fails.
        from stacks.fwe_lake_stack import _load_settings
        settings = _load_settings()
        slack = settings["plausibility"]["max_age_slack_seconds"]
        over_limit_ttl = 63_072_000 - slack + 1  # sum = 63_072_001
        with pytest.raises(ValueError, match="63_072_000|63,072,000|MAX_AGE_SECONDS_LIMIT"):
            self._make_stack_with_agent(
                yaml.dump({"store_and_forward": {"max_time_to_live_seconds": over_limit_ttl}})
            )
    def test_synth_refuses_empty_location_signal_prefixes(self):
        """Synth must raise ValueError when location_signal_prefixes is empty.

        M-PREFIX-EMPTY-NOCHECK: changing ``if not location_signal_prefixes:`` to
        ``if False:`` lets an empty prefix list through → this test FAIL ✓ caught.
        """
        try:
            from aws_cdk import App
        except ImportError:
            pytest.skip("aws_cdk unavailable")
        import unittest.mock as mock
        from stacks.fwe_lake_stack import _load_settings
        base_settings = _load_settings()
        import copy
        patched = copy.deepcopy(base_settings)
        patched["location_signal_prefixes"] = []
        with mock.patch("stacks.fwe_lake_stack._load_settings", return_value=patched):
            with pytest.raises(ValueError, match="location_signal_prefixes"):
                self._make_stack_with_agent(
                    yaml.dump({"store_and_forward": {"max_time_to_live_seconds": _FAKE_MAX_TTL}})
                )

    def _synth_with_plausibility(self, **plaus):
        """Synthesize with fwe_lake.yaml's plausibility values overridden."""
        import copy
        import unittest.mock as mock
        from stacks.fwe_lake_stack import _load_settings
        patched = copy.deepcopy(_load_settings())
        patched["plausibility"].update(plaus)
        with mock.patch("stacks.fwe_lake_stack._load_settings", return_value=patched):
            self._make_stack_with_agent(
                yaml.dump({"store_and_forward": {"max_time_to_live_seconds": _FAKE_MAX_TTL}})
            )

    @pytest.mark.parametrize("ahead", [0, -1, 3601])
    def test_synth_refuses_ahead_outside_java_range(self, ahead):
        """max_ahead_seconds must be in [1, 3600], as Java Settings requires.

        Review G6-8 CDK cycle 3 Warning. Mutants M-AHEAD-CHECK-DROP (range check → ``if False:``),
        M-AHEAD-LIMIT-GE (upper ``<=`` → ``<``) and M-AHEAD-ZERO (no lower bound) → caught.
        """
        with pytest.raises(ValueError, match="max_ahead_seconds"):
            self._synth_with_plausibility(max_ahead_seconds=ahead)

    def test_synth_accepts_ahead_at_java_limit(self):
        """max_ahead_seconds == 3600 synthesizes (Java accepts it). M-AHEAD-LIMIT-GE → caught."""
        self._synth_with_plausibility(max_ahead_seconds=3600)

    @pytest.mark.parametrize("ahead", [300.0, True])
    def test_synth_refuses_non_int_ahead(self, ahead):
        """A float or bool max_ahead_seconds raises TypeError. M-AHEAD-FLOAT → caught."""
        with pytest.raises(TypeError, match="max_ahead_seconds"):
            self._synth_with_plausibility(max_ahead_seconds=ahead)

    @pytest.mark.parametrize("slack", [86400.0, True])
    def test_synth_refuses_non_int_slack(self, slack):
        """A float or bool max_age_slack_seconds raises TypeError.

        Mutants M-SLACK-TYPE-DROP (type check → ``if False:``) and M-SLACK-BOOL (bool guard
        dropped) → caught.
        """
        with pytest.raises(TypeError, match="max_age_slack_seconds"):
            self._synth_with_plausibility(max_age_slack_seconds=slack)

    def test_synth_refuses_bool_ttl(self):
        """Synth must raise TypeError when max_time_to_live_seconds is a bool (True/False).

        Python's bool is a subclass of int; without an explicit isinstance(..., bool) check,
        ``True`` would pass the ``isinstance(x, int)`` guard.

        M-TTL-BOOL: dropping ``or isinstance(max_ttl_seconds, bool)`` lets ``True`` through
        → this test FAIL ✓ caught (bool passes int check without the bool guard).
        """
        try:
            from aws_cdk import App
        except ImportError:
            pytest.skip("aws_cdk unavailable")
        with pytest.raises(TypeError, match="max_time_to_live_seconds"):
            self._make_stack_with_agent(
                yaml.dump({"store_and_forward": {"max_time_to_live_seconds": True}})
            )

    def test_synth_accepts_ttl_plus_slack_at_limit(self):
        """Synth must succeed when max_ttl + slack == 63,072,000 (the boundary is inclusive).

        Java's check is ``if (maxAgeSec > MAX_AGE_SECONDS_LIMIT)`` (strict greater-than),
        so a sum exactly equal to the limit is valid.

        M-TTL-LIMIT-GE: changing ``>`` to ``>=`` rejects the boundary value → this test
        FAIL ✓ caught (the boundary TTL raises ValueError unexpectedly).
        """
        try:
            from aws_cdk import App
        except ImportError:
            pytest.skip("aws_cdk unavailable")
        from stacks.fwe_lake_stack import _load_settings
        settings = _load_settings()
        slack = settings["plausibility"]["max_age_slack_seconds"]
        boundary_ttl = 63_072_000 - slack  # sum == 63_072_000: must synthesize
        # Must not raise
        self._make_stack_with_agent(
            yaml.dump({"store_and_forward": {"max_time_to_live_seconds": boundary_ttl}})
        )


class TestPlausibilityConstantParity:
    """The Python constant _PLAUSIBILITY_MAX_AGE_LIMIT must equal the Java constant
    Plausibility.MAX_AGE_SECONDS_LIMIT, and _PLAUSIBILITY_MAX_AHEAD_LIMIT must equal
    Plausibility.MAX_AHEAD_SECONDS_LIMIT.

    M-JAVA-LIMIT: changing Java's MAX_AGE_SECONDS_LIMIT to 31,536,000 (365 days)
    while the Python constant stays 63,072,000 → this test FAIL ✓ caught.
    """

    _PLAUSIBILITY_JAVA = (
        Path(_DEPLOYMENT).parent
        / "modules"
        / "fwe-lake-writer"
        / "src"
        / "main"
        / "java"
        / "com"
        / "cms"
        / "fwelakewriter"
        / "Plausibility.java"
    )

    @classmethod
    def _parse_java_constant(cls, constant_name: str) -> int:
        """Parse ``public static final long CONSTANT_NAME = ...L;`` from Plausibility.java."""
        import re
        source = cls._PLAUSIBILITY_JAVA.read_text()
        pattern = re.compile(
            rf"public\s+static\s+final\s+long\s+{re.escape(constant_name)}\s*=\s*([\d_]+)L?;"
        )
        m = pattern.search(source)
        assert m, (
            f"Could not find 'public static final long {constant_name} = ...;' "
            f"in {cls._PLAUSIBILITY_JAVA}"
        )
        return int(m.group(1).replace("_", ""))

    def test_max_age_limit_matches_java(self):
        """_PLAUSIBILITY_MAX_AGE_LIMIT must equal Plausibility.MAX_AGE_SECONDS_LIMIT."""
        from stacks.fwe_lake_writer import _PLAUSIBILITY_MAX_AGE_LIMIT
        java_val = self._parse_java_constant("MAX_AGE_SECONDS_LIMIT")
        assert _PLAUSIBILITY_MAX_AGE_LIMIT == java_val, (
            f"Python _PLAUSIBILITY_MAX_AGE_LIMIT ({_PLAUSIBILITY_MAX_AGE_LIMIT}) "
            f"!= Java Plausibility.MAX_AGE_SECONDS_LIMIT ({java_val}). "
            "Update _PLAUSIBILITY_MAX_AGE_LIMIT in fwe_lake_writer.py."
        )

    def test_max_ahead_limit_matches_java(self):
        """_PLAUSIBILITY_MAX_AHEAD_LIMIT must equal Plausibility.MAX_AHEAD_SECONDS_LIMIT."""
        from stacks.fwe_lake_writer import _PLAUSIBILITY_MAX_AHEAD_LIMIT
        java_val = self._parse_java_constant("MAX_AHEAD_SECONDS_LIMIT")
        assert _PLAUSIBILITY_MAX_AHEAD_LIMIT == java_val, (
            f"Python _PLAUSIBILITY_MAX_AHEAD_LIMIT ({_PLAUSIBILITY_MAX_AHEAD_LIMIT}) "
            f"!= Java Plausibility.MAX_AHEAD_SECONDS_LIMIT ({java_val}). "
            "Update _PLAUSIBILITY_MAX_AHEAD_LIMIT in fwe_lake_writer.py."
        )


class TestPropertyGroupId:
    """The CDK property group ID 'FweLakeWriter' must match main()'s getOrDefault key.

    M-JAVA-GROUP-RENAME: renaming getOrDefault("FweLakeWriter", …) in main() without
    updating the CDK breaks the Kinesis Analytics application properties routing →
    this test FAIL ✓ caught.
    """

    _WRITER_JAVA = (
        Path(_DEPLOYMENT).parent
        / "modules"
        / "fwe-lake-writer"
        / "src"
        / "main"
        / "java"
        / "com"
        / "cms"
        / "fwelakewriter"
        / "FweSampleLakeWriter.java"
    )
    _EXPECTED_GROUP_ID = "FweLakeWriter"

    def test_property_group_id_matches_java_main(self):
        """Parse getOrDefault("…", …) from main() and assert the group ID matches."""
        import re
        source = self._WRITER_JAVA.read_text()
        # Match allProps.getOrDefault("GroupId", ...) — the first argument is the group ID.
        pattern = re.compile(r'getOrDefault\s*\(\s*"([^"]+)"')
        matches = pattern.findall(source)
        assert matches, (
            f"No getOrDefault(\"...\") call found in {self._WRITER_JAVA}. "
            "Cannot verify property group ID."
        )
        # main() should have exactly one getOrDefault call for the app properties group.
        group_ids = [m for m in matches if m]
        assert self._EXPECTED_GROUP_ID in group_ids, (
            f"Property group ID '{self._EXPECTED_GROUP_ID}' not found in "
            f"getOrDefault() calls in FweSampleLakeWriter.java. "
            f"Found: {group_ids}. "
            "M-JAVA-GROUP-RENAME: update app_props in fwe_lake_writer.py if the "
            "Java group ID changed."
        )

    def test_cdk_property_group_id_in_app_config(self, template):
        """The CDK ApplicationConfiguration must include a property group
        with PropertyGroupId == 'FweLakeWriter'."""
        props = _app_config(template).get("EnvironmentProperties", {})
        groups = props.get("PropertyGroups", [])
        group_ids = [g.get("PropertyGroupId") for g in groups]
        assert self._EXPECTED_GROUP_ID in group_ids, (
            f"No PropertyGroup with PropertyGroupId '{self._EXPECTED_GROUP_ID}' "
            f"in the CloudFormation template. Found groups: {group_ids}."
        )


class TestAppDependsOnRolePolicy:
    """The writer application must DependsOn both the role and its default policy.

    Without DependsOn the role's default policy, CloudFormation may start
    CreateApplication before the ENI + asset-read policies are attached,
    causing a transient IAM permission error on the first start.

    M-DEPENDSON-DROP: removing app.node.add_dependency(self.role) drops the
    DependsOn from the CloudFormation resource → this test FAIL ✓ caught.
    """

    def test_app_depends_on_role_default_policy(self, template):
        """The writer app resource must DependsOn the writer role's default policy."""
        app_resource = _find_app(template)
        depends_on = app_resource.get("DependsOn", [])
        assert depends_on, (
            "CfnApplication has no DependsOn. "
            "app.node.add_dependency(self.role) must produce at least one DependsOn entry."
        )
        # The default policy logical ID contains 'DefaultPolicy'.
        default_policy_entries = [d for d in depends_on if "DefaultPolicy" in d]
        assert default_policy_entries, (
            f"CfnApplication DependsOn {depends_on!r} does not include the writer "
            "role's default policy (expected an entry containing 'DefaultPolicy'). "
            "M-DEPENDSON-DROP: add_dependency(self.role) must pull in the default "
            "policy so IAM grants are in place before CreateApplication."
        )


class TestRealFweAgentYaml:
    """T6.1 closure (2a on main): synth with NO fwe_agent_yaml_path reads 2a's real
    ``deployment/config/fwe_agent.yaml`` and sets the age bound from it.

    Every other test passes a fixture file (``_FAKE_MAX_TTL``), so none of them shows
    that the default path is the file 2a ships or that 2a's key and value reach the
    writer. Mutants (architect, 2026-12-04):
      M-DEFAULT-PATH: ``_DEFAULT_FWE_AGENT_YAML`` → ``_CONFIG / "fwe_agent.yml"``
        → FileNotFoundError at synth → test FAIL ✓ caught
      M-TTL-CONST: ``max_ttl_seconds = 604800`` instead of the YAML value
        → property 691200 != 2678400 → test FAIL ✓ caught
    """

    @pytest.fixture(scope="class")
    def real_template(self, _writer_tmp) -> dict:
        try:
            import aws_cdk as cdk
            from aws_cdk import App, Environment
            from stacks.fwe_lake_stack import FweLakeStack
            from aspects.bucket_retain_aspect import BucketRetainAspect
        except ImportError as exc:
            pytest.skip(f"aws_cdk unavailable: {exc}")
        os.environ["DEPLOYMENT_STAGE"] = _STAGE
        app = App(context={"fwe_lake_alarm_email": "ops-test@example.com"})
        stack = FweLakeStack(
            app,
            f"cms-{_STAGE}-fwe-lake",
            stage=_STAGE,
            env=Environment(account=_ACCOUNT, region=_REGION),
            writer_jar_path=_writer_tmp["jar"],
            # fwe_agent_yaml_path omitted on purpose: the default is 2a's real file.
        )
        cdk.Aspects.of(stack).add(BucketRetainAspect())
        raw = app.synth().get_stack_by_name(f"cms-{_STAGE}-fwe-lake").template
        return json.loads(json.dumps(raw))

    def test_default_path_is_2a_config_file(self):
        from stacks import fwe_lake_writer
        expected = Path(__file__).resolve().parents[2] / "config" / "fwe_agent.yaml"  # deployment/config
        assert Path(fwe_lake_writer._DEFAULT_FWE_AGENT_YAML).resolve() == expected

    def test_age_bound_is_2a_ttl_cap_plus_slack(self, real_template):
        from stacks.fwe_lake_stack import _load_settings
        agent_path = Path(__file__).resolve().parents[2] / "config" / "fwe_agent.yaml"
        ttl = yaml.safe_load(agent_path.read_text())["store_and_forward"]["max_time_to_live_seconds"]
        slack = _load_settings()["plausibility"]["max_age_slack_seconds"]
        # 2a ships 30 days; 2b's slack is 1 day. A change to either file moves the bound with it.
        assert isinstance(ttl, int) and not isinstance(ttl, bool) and ttl > 0
        groups = _app_config(real_template)["EnvironmentProperties"]["PropertyGroups"]
        props = next(g["PropertyMap"] for g in groups if g.get("PropertyGroupId") == "FweLakeWriter")
        assert props["plausibility.max.age.seconds"] == str(ttl + slack)
        assert ttl + slack != _FAKE_MAX_TTL + slack, "fixture TTL equals the real one: the test proves nothing"


class TestAppDependsOnTableCreator:
    """The writer Flink application must DependsOn the Custom::FweLakeTables resource.

    Without this, a new JAR can start (via CreateApplication) before the
    table-creator custom resource has run.  checkTable('active_dtc_snapshots')
    in FweSampleLakeWriter.java stops all four sinks when the table is absent.

    Mutant M-CR-DEP-DROP: remove the add_dependency call in FweLakeStack →
    app DependsOn no longer contains the custom resource logical ID → FAIL ✓.
    """

    def test_writer_app_depends_on_table_creator_cr(self, template):
        """The writer Flink app must DependsOn the Custom::FweLakeTables resource."""
        # Find the Custom::FweLakeTables logical ID.
        cr_keys = [
            k for k, v in template.get("Resources", {}).items()
            if v.get("Type") == "Custom::FweLakeTables"
        ]
        assert cr_keys, (
            "Custom::FweLakeTables not found in the synthesized template. "
            "FweLakeStack must create FweLakeTables before FweLakeWriter."
        )
        cr_key = cr_keys[0]

        app_resource = _find_app(template)
        depends_on = app_resource.get("DependsOn", [])
        assert cr_key in depends_on, (
            f"CfnApplication DependsOn {depends_on!r} does not include the "
            f"Custom::FweLakeTables resource logical ID ({cr_key!r}). "
            "Add self._writer.app.node.add_dependency(self._tables.table_creator_cr) "
            "in FweLakeStack after the writer is created. "
            "Mutant M-CR-DEP-DROP: removing that line fails here ✓."
        )
