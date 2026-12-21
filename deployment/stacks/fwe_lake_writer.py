# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""FWE sample lake: Managed Flink writer app construct — task T6.2.

Creates, inside the FWE lake stack:
  - IAM role ``cms-{stage}-fwe-lake-writer-{region}`` scoped to exactly the
    resources the writer needs (spec § C, review-tested as exact sets).
    The role deliberately avoids the broad shared Flink role
    (``table/cms-*-storage-*``) from flink_stack.py.
  - ``AWS::KinesisAnalyticsV2::Application`` ``cms-{stage}-fwe-lake-writer``
    (FLINK-1_20, parallelism 1, checkpointing and snapshots on, VPC from MSK
    exports).

Naming discipline (cross-region-namespace.md):
  IAM role ``cms-{stage}-fwe-lake-writer-{region}``:
    At the longest AWS commercial region name (``ap-northeast-1``, 14 chars):
    ``cms-staging-fwe-lake-writer-ap-northeast-1`` = 42 chars  (≤ 64 ✓)
  App name ``cms-{stage}-fwe-lake-writer``: not global-namespaced (account-region).
    Does NOT start with ``cms-{stage}-flink-`` so ``deploy-flink-fast``
    (which acts on ``cms-{stage}-flink-*``) never touches it (spec D2).

MSK IAM ARN formats (derived from the imported cluster ARN):
  Cluster:  arn:aws:kafka:{region}:{account}:cluster/{name}/{uuid}
  Topic:    arn:aws:kafka:{region}:{account}:topic/{name}/{uuid}/{topic}
  Group:    arn:aws:kafka:{region}:{account}:group/{name}/{uuid}/{group}
  Reference: https://docs.aws.amazon.com/msk/latest/developerguide/security_iam_id-based-policy-examples.html
  Derivation: split the cluster ARN on ":cluster/" → [prefix, "{name}/{uuid}"],
    then reassemble with "topic/" or "group/" and the specific resource suffix.

VPC config: imported from MSK CloudFormation exports
  ``cms-{stage}-msk-vpc-id``, ``cms-{stage}-msk-security-group-id``,
  ``cms-{stage}-msk-private-subnet-ids`` — same exports as flink_stack.py lines ~69-71.

Application properties group: ``FweLakeWriter``
  Properties include bootstrap servers (from env BOOTSTRAP_SERVERS; raises at synth
  when unset), IAM SASL settings identical to flink_stack.py ~536-540, topic/group IDs,
  Glue database + warehouse, decoder + vehicles table names, location prefixes,
  and plausibility bounds (older-than bound = fwe_agent.yaml TTL cap + slack from
  fwe_lake.yaml; raises at synth if fwe_agent.yaml or its key is missing).

Constructor parameters:
  ``writer_jar_path``:    path to the built JAR (raises FileNotFoundError if missing).
  ``fwe_agent_yaml_path``: optional path to fwe_agent.yaml (default: real config path).
                           Raises FileNotFoundError if missing; KeyError if the key
                           ``store_and_forward.max_time_to_live_seconds`` is absent.

Mutation log (each applied and re-run against test_fwe_lake_writer.py;
reversed before commit — GREP FOR 'MUTANT' TO CONFIRM NONE REMAIN):

  M-APP-NAME: change app name to f"cms-{stage}-flink-lake-writer"
    → test_app_name_does_not_start_with_flink_prefix FAIL ✓ caught

  M-RUNTIME: change runtime to "FLINK-1_18"
    → test_runtime_is_flink_1_20 FAIL ✓ caught

  M-PARALLELISM: change parallelism to 2
    → test_parallelism_is_1 FAIL ✓ caught

  M-CHECKPOINT: disable checkpointing (checkpointing_enabled=False)
    → test_checkpointing_enabled FAIL ✓ caught

  M-SNAPSHOT: change snapshots_enabled=False
    → test_snapshots_enabled FAIL ✓ caught

  M-MSK-TOPIC-WILD (from prompt): change topic resource to "topic/*" wildcard
    → test_msk_topic_resource_exact FAIL ✓ caught

  M-DDB-TABLE-WILD (from prompt): change vehicles table to "table/cms-*"
    → test_ddb_vehicles_resource_is_exact FAIL ✓ caught

  M-NO-BOOTSTRAP-PROP (F11.1b): drop "bootstrap.servers" from app_props
    → test_property_key_set_matches_java_settings FAIL ✓ caught

  M-MIN-PAUSE-0 (F11.1b): set min_pause_ms=0 (instead of from YAML)
    → test_min_pause_matches_yaml FAIL ✓ caught

  M-SAME-SUBNET (F11.1b): both subnets select(0) instead of select(0)/select(1)
    → test_distinct_subnet_indices FAIL ✓ caught
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml
from aws_cdk import (
    ArnFormat,
    Fn,
    RemovalPolicy,
    Stack,
    aws_iam as iam,
    aws_kinesisanalyticsv2 as kinesisanalytics,
    aws_logs as logs,
    aws_s3_assets as s3_assets,
    aws_s3 as s3,
    aws_kms as kms,
)
from constructs import Construct

# Upper bound for plausibility.max.age.seconds (Plausibility.MAX_AGE_SECONDS_LIMIT in Java).
# 730 days in seconds: used to gate synth when max_ttl + slack would exceed the Java limit.
_PLAUSIBILITY_MAX_AGE_LIMIT = 63_072_000
# 1 hour in seconds: upper bound for max_ahead_seconds (Plausibility.MAX_AHEAD_SECONDS_LIMIT).
_PLAUSIBILITY_MAX_AHEAD_LIMIT = 3_600

# Real config paths (may not exist on this branch; tests inject temp paths)
_THIS = Path(__file__).resolve()
_DEPLOYMENT = _THIS.parent.parent             # deployment/
_CONFIG = _DEPLOYMENT / "config"
_DEFAULT_FWE_AGENT_YAML = _CONFIG / "fwe_agent.yaml"


class FweLakeWriter(Construct):
    """Managed Flink lake-writer application and its IAM role.

    Parameters
    ----------
    scope, id:
        Standard CDK construct params.
    stage:
        Deployment stage string (e.g. ``"staging"``).
    bucket:
        The FWE lake S3 bucket (from FweLakeStack).
    key:
        The FWE lake KMS key (from FweLakeStack).
    database_name:
        Glue database name (e.g. ``"cms_staging_fwe_lake"``).
    settings:
        Parsed ``fwe_lake.yaml`` dict (from FweLakeStack.settings).
    writer_jar_path:
        Absolute path to the built lake-writer JAR
        ``modules/fwe-lake-writer/target/fwe-lake-writer-1.0.0.jar``.
        Synth raises ``FileNotFoundError`` when this file is missing.
    fwe_agent_yaml_path:
        Optional path to ``deployment/config/fwe_agent.yaml`` (stage 2a ships this).
        Defaults to the real path in ``deployment/config/``.  Synth raises
        ``FileNotFoundError`` when the file is absent and ``KeyError`` when the
        required key ``store_and_forward.max_time_to_live_seconds`` is missing.
    """

    def __init__(
        self,
        scope: Construct,
        id: str,
        *,
        stage: str,
        bucket: s3.Bucket,
        key: kms.Key,
        database_name: str,
        settings: dict[str, Any],
        writer_jar_path: str,
        fwe_agent_yaml_path: str | None = None,
    ) -> None:
        super().__init__(scope, id)

        stack = Stack.of(self)

        # ── Validate writer JAR ───────────────────────────────────────────────
        jar_path = Path(writer_jar_path)
        if not jar_path.is_file():
            raise FileNotFoundError(
                f"FweLakeWriter: writer_jar_path {str(jar_path)!r} not found. "
                "Build the lake writer JAR first (docs/DEPLOYMENT.md, writer app step): "
                "(cd modules/fwe-decode && mvn -q install) && (cd modules/fwe-lake-writer && mvn -q package)"
            )

        # ── Load fwe_agent.yaml for the plausibility TTL cap ─────────────────
        if fwe_agent_yaml_path is None:
            fwe_agent_yaml_path = str(_DEFAULT_FWE_AGENT_YAML)

        agent_path = Path(fwe_agent_yaml_path)
        if not agent_path.is_file():
            raise FileNotFoundError(
                f"FweLakeWriter: fwe_agent_yaml_path {str(agent_path)!r} not found. "
                "This file is shipped by stage 2a "
                "(deployment/config/fwe_agent.yaml). "
                "Create a fixture file for tests or deploy 2a first."
            )

        with open(agent_path) as fh:
            fwe_agent_cfg = yaml.safe_load(fh)

        store_and_forward = fwe_agent_cfg.get("store_and_forward") if fwe_agent_cfg else None
        if not store_and_forward or "max_time_to_live_seconds" not in store_and_forward:
            raise KeyError(
                "FweLakeWriter: fwe_agent.yaml missing "
                "store_and_forward.max_time_to_live_seconds. "
                "This key is required to compute the plausibility age bound (spec D4). "
                f"Path: {str(agent_path)!r}"
            )

        max_ttl_seconds: int = store_and_forward["max_time_to_live_seconds"]

        # Validate TTL cap: must be a positive int within the Java Plausibility limit.
        # Settings.reqLong guards this at app start, but synth-time validation catches
        # config mistakes before a deploy (review G6-8 cycle 1 Warning 2).
        if not isinstance(max_ttl_seconds, int) or isinstance(max_ttl_seconds, bool):
            raise TypeError(
                f"FweLakeWriter: store_and_forward.max_time_to_live_seconds must be an int, "
                f"got {type(max_ttl_seconds).__name__} {max_ttl_seconds!r}. "
                f"Path: {str(agent_path)!r}"
            )
        if max_ttl_seconds <= 0:
            raise ValueError(
                f"FweLakeWriter: store_and_forward.max_time_to_live_seconds must be > 0, "
                f"got {max_ttl_seconds!r}. "
                f"Path: {str(agent_path)!r}"
            )
        slack_seconds: int = settings["plausibility"]["max_age_slack_seconds"]
        if not isinstance(slack_seconds, int) or isinstance(slack_seconds, bool):
            raise TypeError(
                f"FweLakeWriter: plausibility.max_age_slack_seconds must be an int, "
                f"got {type(slack_seconds).__name__} {slack_seconds!r}."
            )
        plausibility_max_age_seconds = max_ttl_seconds + slack_seconds
        if plausibility_max_age_seconds > _PLAUSIBILITY_MAX_AGE_LIMIT:
            raise ValueError(
                f"FweLakeWriter: store_and_forward.max_time_to_live_seconds ({max_ttl_seconds}) "
                f"+ plausibility.max_age_slack_seconds ({slack_seconds}) "
                f"= {plausibility_max_age_seconds} "
                f"exceeds Plausibility.MAX_AGE_SECONDS_LIMIT ({_PLAUSIBILITY_MAX_AGE_LIMIT}). "
                "Reduce the TTL cap or the slack."
            )
        plausibility_max_ahead_seconds: int = settings["plausibility"]["max_ahead_seconds"]
        # Same range as the Java Settings check: an int (not a bool) in [1, limit].
        if (not isinstance(plausibility_max_ahead_seconds, int)
                or isinstance(plausibility_max_ahead_seconds, bool)):
            raise TypeError(
                f"FweLakeWriter: plausibility.max_ahead_seconds must be an int, "
                f"got {type(plausibility_max_ahead_seconds).__name__} "
                f"{plausibility_max_ahead_seconds!r}."
            )
        if not 1 <= plausibility_max_ahead_seconds <= _PLAUSIBILITY_MAX_AHEAD_LIMIT:
            raise ValueError(
                f"FweLakeWriter: plausibility.max_ahead_seconds ({plausibility_max_ahead_seconds}) "
                f"must be in [1, {_PLAUSIBILITY_MAX_AHEAD_LIMIT}] "
                "(Plausibility.MAX_AHEAD_SECONDS_LIMIT). Fix max_ahead_seconds in fwe_lake.yaml."
            )

        # ── Bootstrap servers (required; raises if unset) ─────────────────────
        # AWS::MSK::Cluster does not expose broker endpoints as a CFN attribute.
        # They are resolved at deploy time via:
        #   aws kafka get-bootstrap-brokers --cluster-arn $MSK_CLUSTER_ARN \
        #     --query BootstrapBrokerStringSaslIam --output text
        # Set BOOTSTRAP_SERVERS in the environment before `cdk synth` / `cdk deploy`.
        # See deployment/Makefile deploy-flink target for the resolution.
        # (The same pattern is used by flink_stack.py for the existing Flink apps.)
        bootstrap_servers = os.environ.get("BOOTSTRAP_SERVERS", "")
        # get-bootstrap-brokers returns the brokers in no fixed order, so the same cluster gave
        # "b-1,b-2" at one synth and "b-2,b-1" at the next; the property change would update (and
        # restart) the running writer on every lake deploy. Sort so synth is deterministic
        # (2b step 3 diff, 2026-12-06; decisions.md).
        bootstrap_servers = ",".join(
            sorted(b.strip() for b in bootstrap_servers.split(",") if b.strip())
        )
        if not bootstrap_servers:
            raise ValueError(
                "FweLakeWriter: BOOTSTRAP_SERVERS environment variable is not set. "
                "Export it before running cdk synth. "
                "Example: export BOOTSTRAP_SERVERS=$(aws kafka get-bootstrap-brokers "
                "--cluster-arn $MSK_CLUSTER_ARN "
                "--query BootstrapBrokerStringSaslIam --output text)"
            )

        # ── MSK CloudFormation imports (same export names as flink_stack.py ~69-71) ──
        # Imported from the MSK stack that all CMS Flink apps share.
        msk_sg_id = Fn.import_value(f"cms-{stage}-msk-security-group-id")
        msk_subnet_ids = Fn.split(
            ",", Fn.import_value(f"cms-{stage}-msk-private-subnet-ids")
        )

        # MSK cluster ARN — used to derive the topic and group ARNs.
        # MSK IAM ARN format:
        #   cluster: arn:aws:kafka:{region}:{account}:cluster/{name}/{uuid}
        #   topic:   arn:aws:kafka:{region}:{account}:topic/{name}/{uuid}/{topic}
        #   group:   arn:aws:kafka:{region}:{account}:group/{name}/{uuid}/{group}
        # Reference: https://docs.aws.amazon.com/msk/latest/developerguide/security_iam_id-based-policy-examples.html
        #
        # Derivation: split the cluster ARN on ":cluster/" (MSK cluster names cannot
        # contain ":" so this delimiter is unique) → [prefix_no_colon, "{name}/{uuid}"],
        # then rejoin with ":topic/" or ":group/" and the specific resource suffix.
        # Splitting on plain "cluster/" would match BOTH occurrences in
        # "…:cluster/cms-staging-msk-cluster/uuid" and yield wrong ARNs (review
        # G6-8 cycle 1, Critical 1).
        msk_cluster_arn = Fn.import_value(f"cms-{stage}-msk-cluster-arn")
        _arn_parts = Fn.split(":cluster/", msk_cluster_arn)
        _arn_prefix = Fn.select(0, _arn_parts)   # e.g. "arn:aws:kafka:us-west-2:123456789012"
        _arn_name_uuid = Fn.select(1, _arn_parts)  # e.g. "cms-staging-msk-cluster/uuid"

        # arn:aws:kafka:{region}:{account}:topic/{name}/{uuid}/fw-telemetry-raw
        msk_topic_arn = Fn.join(
            "", [_arn_prefix, ":topic/", _arn_name_uuid, "/fw-telemetry-raw"]
        )
        # arn:aws:kafka:{region}:{account}:group/{name}/{uuid}/fwe-sample-lake-writer*
        msk_group_arn = Fn.join(
            "", [_arn_prefix, ":group/", _arn_name_uuid, "/fwe-sample-lake-writer*"]
        )

        # ── IAM role ──────────────────────────────────────────────────────────
        # Region-suffixed per cross-region-namespace.md.
        # At the longest AWS commercial region name (ap-northeast-1, 14 chars):
        # "cms-staging-fwe-lake-writer-ap-northeast-1" = 42 chars ≤ 64 ✓
        role_name = f"cms-{stage}-fwe-lake-writer-{stack.region}"
        self.role = iam.Role(
            self,
            "WriterRole",
            role_name=role_name,
            description=(
                f"CMS {stage} FWE sample lake writer - Managed Flink execution role "
                "(spec 2026-12-01-fwe-every-sample-stored, section C)"
            ),
            assumed_by=iam.ServicePrincipal("kinesisanalytics.amazonaws.com"),
        )

        # ── MSK statements ────────────────────────────────────────────────────
        # 1. Connect + DescribeCluster on the cluster ARN
        self.role.add_to_policy(
            iam.PolicyStatement(
                sid="MskCluster",
                effect=iam.Effect.ALLOW,
                actions=[
                    "kafka-cluster:Connect",
                    "kafka-cluster:DescribeCluster",
                ],
                resources=[msk_cluster_arn],
            )
        )

        # 2. DescribeTopic + ReadData on the fw-telemetry-raw topic only
        # MUTANT M-MSK-TOPIC-WILD: changing resources to [f"...topic/*"] widens this.
        # test_msk_topic_resource_exact catches it by asserting the resource
        # JSON does not contain "topic/*" and does contain "fw-telemetry-raw".
        self.role.add_to_policy(
            iam.PolicyStatement(
                sid="MskTopic",
                effect=iam.Effect.ALLOW,
                actions=[
                    "kafka-cluster:DescribeTopic",
                    "kafka-cluster:ReadData",
                ],
                resources=[msk_topic_arn],
            )
        )

        # 3. DescribeGroup + AlterGroup on the fwe-sample-lake-writer consumer group
        self.role.add_to_policy(
            iam.PolicyStatement(
                sid="MskGroup",
                effect=iam.Effect.ALLOW,
                actions=[
                    "kafka-cluster:AlterGroup",
                    "kafka-cluster:DescribeGroup",
                ],
                resources=[msk_group_arn],
            )
        )

        # ── DynamoDB statements ───────────────────────────────────────────────
        # Query + GetItem on the two named tables and the vehicles VIN index only.
        # The shared Flink role's broad "table/cms-*-storage-*" is intentionally
        # NOT replicated here (spec § C: "No access to any other storage table").
        # MUTANT M-DDB-TABLE-WILD: changing to "table/cms-*" widens this.
        # test_ddb_vehicles_resource_is_exact catches it.
        decoder_table_arn = stack.format_arn(
            service="dynamodb",
            resource="table",
            resource_name=f"cms-{stage}-decoder-manifest",
        )
        vehicles_table_arn = stack.format_arn(
            service="dynamodb",
            resource="table",
            resource_name=f"cms-{stage}-storage-vehicles",
        )
        vehicles_index_arn = stack.format_arn(
            service="dynamodb",
            resource="table",
            resource_name=f"cms-{stage}-storage-vehicles/index/vin-index",
        )
        self.role.add_to_policy(
            iam.PolicyStatement(
                sid="DynamoDbRead",
                effect=iam.Effect.ALLOW,
                actions=["dynamodb:GetItem", "dynamodb:Query"],
                resources=[decoder_table_arn, vehicles_table_arn, vehicles_index_arn],
            )
        )

        # ── Glue statements ───────────────────────────────────────────────────
        # GetTable/UpdateTable/GetDatabase on the three sample tables, the database
        # and the catalog. Glue IAM authorises table actions at all three levels
        # (table, its database, and the catalog), so all three ARNs are required.
        db = database_name
        glue_catalog_arn = stack.format_arn(
            service="glue",
            resource="catalog",
            arn_format=ArnFormat.NO_RESOURCE_NAME,
        )
        glue_database_arn = stack.format_arn(
            service="glue",
            resource="database",
            resource_name=db,
        )
        self.role.add_to_policy(
            iam.PolicyStatement(
                sid="GlueTableAccess",
                effect=iam.Effect.ALLOW,
                actions=["glue:GetDatabase", "glue:GetTable", "glue:UpdateTable"],
                resources=[
                    glue_catalog_arn,
                    glue_database_arn,
                    stack.format_arn(
                        service="glue",
                        resource="table",
                        resource_name=f"{db}/active_dtc_snapshots",
                    ),
                    stack.format_arn(
                        service="glue",
                        resource="table",
                        resource_name=f"{db}/signal_samples",
                    ),
                    stack.format_arn(
                        service="glue",
                        resource="table",
                        resource_name=f"{db}/location_samples",
                    ),
                    stack.format_arn(
                        service="glue",
                        resource="table",
                        resource_name=f"{db}/sample_errors",
                    ),
                ],
            )
        )

        # ── S3 statements ─────────────────────────────────────────────────────
        # Read/write/list on the four table prefixes only.
        # The writer never reads or writes athena-results/ (Athena's own grant covers
        # that), and location_samples/ is accessible to the writer (it writes there).
        self.role.add_to_policy(
            iam.PolicyStatement(
                sid="S3TablePrefixes",
                effect=iam.Effect.ALLOW,
                actions=[
                    "s3:AbortMultipartUpload",
                    "s3:DeleteObject",
                    "s3:GetObject",
                    "s3:ListBucket",
                    "s3:PutObject",
                ],
                resources=[
                    bucket.bucket_arn,
                    bucket.arn_for_objects("active_dtc_snapshots/*"),
                    bucket.arn_for_objects("errors/*"),
                    bucket.arn_for_objects("location_samples/*"),
                    bucket.arn_for_objects("signal_samples/*"),
                ],
            )
        )

        # ── KMS statement ─────────────────────────────────────────────────────
        # Decrypt and GenerateDataKey on the lake key for SSE-KMS read/write.
        self.role.add_to_policy(
            iam.PolicyStatement(
                sid="LakeKms",
                effect=iam.Effect.ALLOW,
                actions=["kms:Decrypt", "kms:GenerateDataKey"],
                resources=[key.key_arn],
            )
        )

        # ── CloudWatch Logs ───────────────────────────────────────────────────
        # Logs scoped to the writer's own log group.
        log_group_name = f"/aws/kinesis-analytics/cms-{stage}-fwe-lake-writer"
        log_group_arn = stack.format_arn(
            service="logs",
            resource="log-group",
            resource_name=log_group_name,
            arn_format=ArnFormat.COLON_RESOURCE_NAME,
        )
        self.role.add_to_policy(
            iam.PolicyStatement(
                sid="CloudWatchLogs",
                effect=iam.Effect.ALLOW,
                actions=[
                    "logs:CreateLogGroup",
                    "logs:CreateLogStream",
                    "logs:DescribeLogGroups",
                    "logs:DescribeLogStreams",
                    "logs:PutLogEvents",
                ],
                resources=[log_group_arn, f"{log_group_arn}:*"],
            )
        )

        # ── VPC ENI actions ───────────────────────────────────────────────────
        # Managed Flink creates and manages ENIs in the VPC; these permissions
        # are required at resource "*" (ENI ARNs are not known at deploy time).
        # Reference: https://docs.aws.amazon.com/managed-flink/latest/java/vpc.html
        self.role.add_to_policy(
            iam.PolicyStatement(
                sid="VpcEni",
                effect=iam.Effect.ALLOW,
                actions=[
                    "ec2:CreateNetworkInterface",
                    "ec2:CreateNetworkInterfacePermission",
                    "ec2:DeleteNetworkInterface",
                    "ec2:DescribeDhcpOptions",
                    "ec2:DescribeNetworkInterfaces",
                    "ec2:DescribeSecurityGroups",
                    "ec2:DescribeSubnets",
                    "ec2:DescribeVpcs",
                ],
                resources=["*"],
            )
        )

        # ── JAR S3 asset ──────────────────────────────────────────────────────
        # CDK asset: uploaded to the CDK bootstrap bucket at deploy time.
        # grant_read ensures the writer role can read the JAR when the app starts.
        jar_asset = s3_assets.Asset(self, "WriterJar", path=str(jar_path))
        jar_asset.grant_read(self.role)

        # ── Application properties ────────────────────────────────────────────
        # Group: FweLakeWriter (per T6.2 requirement).
        # IAM SASL settings are identical to flink_stack.py ~536-540.
        location_signal_prefixes: list = settings["location_signal_prefixes"]
        if not location_signal_prefixes:
            raise ValueError(
                "FweLakeWriter: fwe_lake.yaml location_signal_prefixes must be non-empty. "
                "Settings.locationPrefixes rejects an empty list at app start."
            )
        location_prefixes_csv = ",".join(location_signal_prefixes)

        # location.signal.ids: optional fail-safe (spec D8).  IDs 233/234 are the
        # critical entries: after VSS 6.1 migration their new paths no longer match
        # the prefix list; the ID guard in SampleRouter catches them first.
        # Empty list → empty CSV → Settings.optCsvIntSet returns empty Set (no ID routing).
        location_signal_ids: list = settings.get("location_signal_ids", [])
        if not location_signal_ids:
            import logging as _logging
            _logging.getLogger(__name__).warning(
                "FweLakeWriter: fwe_lake.yaml location_signal_ids is missing or empty. "
                "The ID-based fail-safe for renamed location signals (spec D8) is OFF. "
                "Renamed signals (e.g. VSS 6.1 geofence) will fall through to signal_samples."
            )
        location_signal_ids_csv = ",".join(str(i) for i in location_signal_ids)

        # retired.ids.remap (VSS 6.1 spec D10, review g3d2 W1): the writer doesn't read the signal catalog, so
        # its retired-ID remap is a flag, off until the restart after D7 step 3. Must be a YAML bool.
        retired_ids_remap = settings.get("retired_ids_remap", False)
        if not isinstance(retired_ids_remap, bool):
            raise ValueError(
                f"FweLakeWriter: fwe_lake.yaml retired_ids_remap must be true or false, "
                f"got {type(retired_ids_remap).__name__} {retired_ids_remap!r}."
            )

        checkpoint_interval_ms: int = settings["checkpoint_interval_ms"]
        min_pause_ms: int = settings["min_pause_between_checkpoints_ms"]

        app_props = {
            # MSK connectivity (IAM auth, same as flink_stack.py ~536-540)
            "bootstrap.servers": bootstrap_servers,
            "sasl.client.callback.handler.class": (
                "software.amazon.msk.auth.iam.IAMClientCallbackHandler"
            ),
            "sasl.jaas.config": (
                "software.amazon.msk.auth.iam.IAMLoginModule required;"
            ),
            "sasl.mechanism": "AWS_MSK_IAM",
            "security.protocol": "SASL_SSL",
            # Topic and consumer group
            "group.id": "fwe-sample-lake-writer",
            "input.topic": "fw-telemetry-raw",
            # Lake catalog and table config
            "decoder.table": f"cms-{stage}-decoder-manifest",
            "glue.database": database_name,
            "vehicles.table": f"cms-{stage}-storage-vehicles",
            "warehouse": f"s3://{bucket.bucket_name}/",
            # Signal routing
            "location.prefixes": location_prefixes_csv,
            # Signal ID fail-safe for renamed location signals (spec D8)
            "location.signal.ids": location_signal_ids_csv,
            # Plausibility bounds (spec D4)
            "plausibility.max.age.seconds": str(plausibility_max_age_seconds),
            "plausibility.max.ahead.seconds": str(plausibility_max_ahead_seconds),
            # Retired-ID remap (spec D10), "true"/"false"
            "retired.ids.remap": "true" if retired_ids_remap else "false",
        }

        # ── CloudWatch log group and stream ───────────────────────────────────────
        # Required for Managed Flink to deliver application logs (review G6-8 cycle 1 Warning 1).
        # Without a CloudWatchLoggingOption, fail-fast messages from Settings,
        # TableCheck and DecodeFunction are invisible at start/deploy time.
        # Retention: 1 month (consistent with similar Flink apps).
        # The IAM statement above scopes logs access to this log group and its streams.
        self._log_group = logs.LogGroup(
            self,
            "WriterLogGroup",
            log_group_name=log_group_name,
            retention=logs.RetentionDays.ONE_MONTH,
            removal_policy=RemovalPolicy.DESTROY,
        )
        self._log_stream = logs.LogStream(
            self,
            "WriterLogStream",
            log_group=self._log_group,
            log_stream_name="kinesis-analytics-log-stream",
            removal_policy=RemovalPolicy.DESTROY,
        )

        # ── Flink application ─────────────────────────────────────────────────
        # Name deliberately avoids "cms-{stage}-flink-" prefix so deploy-flink-fast
        # (which acts on that prefix pattern) never force-stops this app or restarts
        # it with SKIP_RESTORE_FROM_SNAPSHOT (spec D2 snapshot-restore discipline).
        # A test pins this invariant (M-APP-NAME mutant).
        app_name = f"cms-{stage}-fwe-lake-writer"

        self.app = kinesisanalytics.CfnApplication(
            self,
            "WriterApp",
            application_name=app_name,
            runtime_environment="FLINK-1_20",
            service_execution_role=self.role.role_arn,
            # Restore from latest snapshot on every start (spec D2).
            # This keeps the Iceberg commit and Kafka offset commit in sync.
            # deploy-flink-fast is excluded by name so it cannot override this with
            # SKIP_RESTORE_FROM_SNAPSHOT. AllowNonRestoredState=False ensures the app
            # fails rather than starting from scratch if the snapshot is incompatible
            # (review G6-8 cycle 1 Suggestion).
            run_configuration=kinesisanalytics.CfnApplication.RunConfigurationProperty(
                application_restore_configuration=kinesisanalytics.CfnApplication.ApplicationRestoreConfigurationProperty(
                    application_restore_type="RESTORE_FROM_LATEST_SNAPSHOT",
                ),
                flink_run_configuration=kinesisanalytics.CfnApplication.FlinkRunConfigurationProperty(
                    allow_non_restored_state=False,
                ),
            ),
            application_configuration=kinesisanalytics.CfnApplication.ApplicationConfigurationProperty(
                application_code_configuration=kinesisanalytics.CfnApplication.ApplicationCodeConfigurationProperty(
                    code_content=kinesisanalytics.CfnApplication.CodeContentProperty(
                        s3_content_location=kinesisanalytics.CfnApplication.S3ContentLocationProperty(
                            bucket_arn=jar_asset.bucket.bucket_arn,
                            file_key=jar_asset.s3_object_key,
                        ),
                    ),
                    code_content_type="ZIPFILE",
                ),
                # Snapshots enabled: every start restores from the latest snapshot,
                # keeping the Iceberg commit and Kafka offset commit in sync (spec D2).
                # deploy-flink-fast is excluded by name; the runbook enforces
                # RESTORE_FROM_LATEST_SNAPSHOT for manual starts.
                application_snapshot_configuration=kinesisanalytics.CfnApplication.ApplicationSnapshotConfigurationProperty(
                    snapshots_enabled=True,
                ),
                flink_application_configuration=kinesisanalytics.CfnApplication.FlinkApplicationConfigurationProperty(
                    checkpoint_configuration=kinesisanalytics.CfnApplication.CheckpointConfigurationProperty(
                        configuration_type="CUSTOM",
                        checkpointing_enabled=True,
                        # Checkpoint interval and min pause from fwe_lake.yaml (spec D2).
                        checkpoint_interval=checkpoint_interval_ms,
                        min_pause_between_checkpoints=min_pause_ms,
                    ),
                    monitoring_configuration=kinesisanalytics.CfnApplication.MonitoringConfigurationProperty(
                        configuration_type="CUSTOM",
                        metrics_level="APPLICATION",
                        log_level="INFO",
                    ),
                    parallelism_configuration=kinesisanalytics.CfnApplication.ParallelismConfigurationProperty(
                        # CUSTOM required for explicit parallelism (DEFAULT causes
                        # KDA to reject updates — same lesson as flink_stack.py).
                        configuration_type="CUSTOM",
                        parallelism=1,
                        parallelism_per_kpu=1,
                        auto_scaling_enabled=False,
                    ),
                ),
                environment_properties=kinesisanalytics.CfnApplication.EnvironmentPropertiesProperty(
                    property_groups=[
                        kinesisanalytics.CfnApplication.PropertyGroupProperty(
                            property_group_id="FweLakeWriter",
                            property_map=app_props,
                        )
                    ],
                ),
                vpc_configurations=[
                    kinesisanalytics.CfnApplication.VpcConfigurationProperty(
                        subnet_ids=[
                            Fn.select(0, msk_subnet_ids),
                            Fn.select(1, msk_subnet_ids),
                        ],
                        security_group_ids=[msk_sg_id],
                    )
                ],
            ),
        )

        # Ensure the role's default policy (ENI + asset-read statements) exists
        # before CreateApplication (DependsOn guard per review G6-8 cycle 1 Suggestion).
        self.app.node.add_dependency(self.role)

        # ── CloudWatch logging option ─────────────────────────────────────────
        # Links the writer application to the log stream so Managed Flink delivers
        # application logs.  The stream ARN is covered by the CloudWatchLogs IAM
        # statement's "{log_group_arn}:*" resource (review G6-8 cycle 1 Warning 1).
        self.logging_option = kinesisanalytics.CfnApplicationCloudWatchLoggingOption(
            self,
            "WriterLogging",
            application_name=self.app.ref,
            cloud_watch_logging_option=kinesisanalytics.CfnApplicationCloudWatchLoggingOption.CloudWatchLoggingOptionProperty(
                log_stream_arn=stack.format_arn(
                    service="logs",
                    resource="log-group",
                    resource_name=f"{log_group_name}:log-stream:kinesis-analytics-log-stream",
                    arn_format=ArnFormat.COLON_RESOURCE_NAME,
                )
            ),
        )
        # Logging option depends on the app and the log stream existing first.
        self.logging_option.node.add_dependency(self.app)
        self.logging_option.node.add_dependency(self._log_stream)
