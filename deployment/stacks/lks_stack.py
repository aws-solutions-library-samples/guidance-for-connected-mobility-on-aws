# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""CMS Last Known State (LKS) ingest stack.

Spec `.kiro/specs/2026-12-01-fwe-last-known-state/` § D1, D8, D10, Design B.

Subscribes to the FleetWise last-known-state MQTT topic via an IoT Rule, invokes
the lks-ingest Lambda to decode the base64-encoded protobuf payload and write
signal values into ``cms-{stage}-lks-vehicle-state``.  An SQS DLQ captures both
Lambda async-retry failures and IoT Rule error events.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import sys

from aws_cdk import (
    Duration,
    RemovalPolicy,
    Stack,
    aws_cloudwatch as cloudwatch,
    aws_cloudwatch_actions as cw_actions,
    aws_dynamodb as dynamodb,
    aws_iam as iam,
    aws_iot as iot,
    aws_lambda as lambda_,
    aws_logs as logs,
    aws_sns as sns,
    aws_sqs as sqs,
)
from constructs import Construct

from stacks import _platform_keys

# ---------------------------------------------------------------------------
# Asset bundling paths
# ---------------------------------------------------------------------------
#
# Prefix validation
# -----------------
# The IoT Publish resource ARN is built from republishTopicPrefix at synth
# time. _validate_republish_prefix raises ValueError for prefixes that would
# produce a malformed or over-broad topic ARN, refusing them before any
# CloudFormation template is emitted.

# IoT Core quota "Maximum number of slashes in topic and topic filter": 7, not adjustable
# (https://docs.aws.amazon.com/general/latest/gr/iot-core.html, checked 2026-12-02).
_IOT_MAX_TOPIC_SLASHES = 7
# Slashes the ingest appends after the prefix: "vehicles/{vin}/last_known_state/{template}/data"
# (services/lks_ingest/ingest_core.py, build_republish). A stack test checks this against that file.
_REPUBLISH_SUFFIX_SLASHES = 4


def _validate_republish_prefix(prefix: str) -> None:
    """Validate the republish topic prefix at synth time.

    Valid prefixes look like ``"cms/lks/"`` — a non-empty path segment that
    ends with ``/`` and contains no MQTT wildcards or leading special chars.

    Args:
        prefix: The ``republishTopicPrefix`` from ``lks.json`` settings.

    Raises:
        ValueError: If the prefix violates any constraint.
    """
    if not prefix:
        raise ValueError(
            "republishTopicPrefix must not be empty; "
            "expected a non-empty string ending with '/'."
        )
    if not prefix.endswith("/"):
        raise ValueError(
            f"republishTopicPrefix must end with '/'; got {prefix!r}. "
            "The trailing slash separates the prefix from the topic path segments "
            "that follow."
        )
    if prefix.startswith("/"):
        raise ValueError(
            f"republishTopicPrefix must not start with '/'; got {prefix!r}."
        )
    if prefix.startswith("$"):
        raise ValueError(
            f"republishTopicPrefix must not start with '$'; got {prefix!r}. "
            "Topics beginning with '$' are reserved for AWS IoT system topics."
        )
    for _ch in ("+", "#", "*", "?"):
        if _ch in prefix:
            raise ValueError(
                f"republishTopicPrefix must not contain {_ch!r}; got {prefix!r}. "
                "MQTT/IoT Core wildcard characters are not permitted in a resource ARN."
            )
    _max_prefix_slashes = _IOT_MAX_TOPIC_SLASHES - _REPUBLISH_SUFFIX_SLASHES
    if prefix.count("/") > _max_prefix_slashes:
        raise ValueError(
            f"republishTopicPrefix may contain at most {_max_prefix_slashes} '/'; got {prefix!r} "
            f"({prefix.count('/')}). IoT Core allows at most {_IOT_MAX_TOPIC_SLASHES} slashes in a "
            f"publish topic (not adjustable) and the ingest appends "
            f"{_REPUBLISH_SUFFIX_SLASHES} more, so every republish would fail."
        )


_HERE = os.path.dirname(os.path.abspath(__file__))
_DEPLOYMENT_DIR = os.path.dirname(_HERE)          # deployment/
_REPO_ROOT = os.path.dirname(_DEPLOYMENT_DIR)     # repo root
_LKS_INGEST_SRC_DIR = os.path.join(_REPO_ROOT, "services", "lks_ingest")
_SHARED_SRC_DIR = os.path.join(_REPO_ROOT, "services", "_shared")
_LKS_INGEST_BUILD_DIR = os.path.join(_DEPLOYMENT_DIR, "stacks", ".build", "lks_ingest_lambda")


def _bundle_lks_ingest_lambda() -> str:
    """Stage the lks-ingest Lambda asset.

    Copies ``services/lks_ingest/*.py`` (not tests) into the build dir,
    pip-installs ``services/lks_ingest/requirements.txt`` with cross-compile
    flags so this Mac's cpython-3.14 wheels never ship, then overlays
    ``services/_shared/`` as ``_shared/`` (no tests/caches).

    Returns the absolute path to the staged asset directory.
    Raises ``FileNotFoundError`` if either source directory is missing.
    """
    if not os.path.isdir(_LKS_INGEST_SRC_DIR):
        raise FileNotFoundError(
            f"lks_ingest source dir not found: {_LKS_INGEST_SRC_DIR}"
        )
    if not os.path.isdir(_SHARED_SRC_DIR):
        raise FileNotFoundError(
            f"_shared source dir not found: {_SHARED_SRC_DIR}"
        )

    dst = _LKS_INGEST_BUILD_DIR
    if os.path.isdir(dst):
        shutil.rmtree(dst)
    os.makedirs(dst, exist_ok=True)

    # Copy .py files from services/lks_ingest/ (no tests/ subdir)
    for fname in os.listdir(_LKS_INGEST_SRC_DIR):
        if fname.endswith(".py"):
            shutil.copy2(os.path.join(_LKS_INGEST_SRC_DIR, fname), dst)

    # Copy proto/ subdirectory if it exists (generated protobuf files)
    proto_src = os.path.join(_LKS_INGEST_SRC_DIR, "proto")
    if os.path.isdir(proto_src):
        shutil.copytree(
            proto_src,
            os.path.join(dst, "proto"),
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"),
        )

    # Copy vss/ (retired-ids-6.1.json and cleanup-6.1.json's decoder_from, read by retired_ids.py at import;
    # spec 2026-12-07 D10)
    shutil.copytree(
        os.path.join(_LKS_INGEST_SRC_DIR, "vss"),
        os.path.join(dst, "vss"),
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"),
    )

    # Install dependencies with cross-compile flags: target manylinux2014_x86_64
    # Python 3.12, CP implementation only — prevents Mac arm64/cp314 wheels from
    # shipping into a Lambda that runs on Amazon Linux 2.
    requirements_path = os.path.join(_LKS_INGEST_SRC_DIR, "requirements.txt")
    if os.path.isfile(requirements_path):
        subprocess.run(
            [
                sys.executable, "-m", "pip", "install",
                "-r", requirements_path,
                "-t", dst,
                "-q", "--upgrade",
                "--platform", "manylinux2014_x86_64",
                "--only-binary=:all:",
                "--python-version", "3.12",
                "--implementation", "cp",
                "--no-compile",  # skip .pyc generation: Lambda never loads them and
                                 # host-compiled .pyc files make the asset hash
                                 # host-dependent (spec review-g2b-cycle1 Suggestion)
            ],
            check=True,
        )

    # Overlay _shared/ — shared modules; source-of-truth
    shutil.copytree(
        _SHARED_SRC_DIR,
        os.path.join(dst, "_shared"),
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "tests", "*.pyc", ".pytest_cache"),
    )

    return os.path.abspath(dst)


# ---------------------------------------------------------------------------
# Stack
# ---------------------------------------------------------------------------

class LastKnownStateStack(Stack):
    """IoT Rule + ingest Lambda + DynamoDB tables for LKS signal ingestion."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        stage: str,
        settings_override: dict | None = None,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # Load settings from lks.json; allow test-time overrides for specific keys
        _config_path = os.path.join(_DEPLOYMENT_DIR, "config", "lks.json")
        with open(_config_path) as _f:
            _config = json.load(_f)
        settings = {**_config["settings"], **(settings_override or {})}

        republish_prefix = settings["republishTopicPrefix"]  # e.g. "cms/lks/"
        # Refuse bad prefixes at synth time — a misconfigured prefix would make
        # every publish AccessDenied (spec review-g2b-cycle1 B-W3).
        _validate_republish_prefix(republish_prefix)
        value_retention_days = settings["valueRetentionDays"]
        snapshot_window_seconds = settings["snapshotWindowSeconds"]
        watch_grace_seconds = settings["watchGraceSeconds"]

        # ── DynamoDB: state templates table ───────────────────────────────────
        # pk=pk (STRING), sk=sk (STRING); GSI vin-index pk=vin, projection ALL
        # On-demand, PITR, RETAIN.  NOT under cms-{stage}-storage-* namespace.
        self.state_templates_table = dynamodb.Table(
            self, "StateTemplatesTable",
            table_name=f"cms-{stage}-state-templates",
            partition_key=dynamodb.Attribute(
                name="pk", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="sk", type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
        )
        self.state_templates_table.add_global_secondary_index(
            index_name="vin-index",
            partition_key=dynamodb.Attribute(
                name="vin", type=dynamodb.AttributeType.STRING
            ),
            projection_type=dynamodb.ProjectionType.ALL,
        )

        # ── DynamoDB: vehicle state table ─────────────────────────────────────
        # pk=vin (STRING), sk=sk (STRING); TTL attribute=ttl
        # On-demand, PITR, RETAIN.
        self.vehicle_state_table = dynamodb.Table(
            self, "VehicleStateTable",
            table_name=f"cms-{stage}-lks-vehicle-state",
            partition_key=dynamodb.Attribute(
                name="vin", type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="sk", type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            time_to_live_attribute="ttl",
        )

        # ── SQS DLQ ───────────────────────────────────────────────────────────
        # SSE enabled; 14-day retention.  Receives:
        #   - Lambda async retry failures (function's dead_letter_queue)
        #   - IoT Rule error action events
        self.dlq = sqs.Queue(
            self, "LksIngestDlq",
            queue_name=f"cms-{stage}-lks-ingest-dlq",
            retention_period=Duration.days(14),
            encryption=sqs.QueueEncryption.SQS_MANAGED,
        )

        # ── Lambda: lks-ingest ────────────────────────────────────────────────
        asset_path = _bundle_lks_ingest_lambda()

        self.fn = lambda_.Function(
            self, "LksIngestFunction",
            function_name=f"cms-{stage}-lks-ingest",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="handler.handler",
            code=lambda_.Code.from_asset(asset_path),
            timeout=Duration.seconds(30),
            log_retention=logs.RetentionDays.ONE_MONTH,
            dead_letter_queue=self.dlq,
            retry_attempts=2,
            reserved_concurrent_executions=10,
            logging_format=lambda_.LoggingFormat.JSON,
            application_log_level_v2=lambda_.ApplicationLogLevel.INFO,
            description=(
                f"{construct_id}: decode FWE last-known-state protobuf and write "
                "signal values to DynamoDB "
                "(spec 2026-12-01-fwe-last-known-state § D8)"
            ),
            environment={
                "LKS_VEHICLE_STATE_TABLE": f"cms-{stage}-lks-vehicle-state",
                "DECODER_MANIFEST_TABLE": f"cms-{stage}-decoder-manifest",
                "LKS_REPUBLISH_PREFIX": republish_prefix,
                "LKS_VALUE_RETENTION_DAYS": str(value_retention_days),
                "LKS_SNAPSHOT_WINDOW_SECONDS": str(snapshot_window_seconds),
                "LKS_WATCH_GRACE_SECONDS": str(watch_grace_seconds),
                "STAGE": stage,
                # Retired signal ID -> canonical mapping at ingest (spec 2026-12-07 D10, review g3d2 W1); on
                # since VSS 6.1 D7 step 3 (T3.5 on staging, 2026-12-13; tasks.md D2.6).
                "RETIRED_ID_REMAP": "true",
            },
        )

        # ── IAM: ingest Lambda role (no managed FullAccess policies) ──────────

        # vehicle-state: GetItem + UpdateItem (write signal values)
        self.fn.add_to_role_policy(iam.PolicyStatement(
            sid="LksVehicleStateReadWrite",
            effect=iam.Effect.ALLOW,
            actions=["dynamodb:GetItem", "dynamodb:UpdateItem"],
            resources=[
                f"arn:aws:dynamodb:{self.region}:{self.account}"
                f":table/cms-{stage}-lks-vehicle-state"
            ],
        ))

        # decoder-manifest: Query (look up signal definitions)
        self.fn.add_to_role_policy(iam.PolicyStatement(
            sid="DecoderManifestQuery",
            effect=iam.Effect.ALLOW,
            actions=["dynamodb:Query"],
            resources=[
                f"arn:aws:dynamodb:{self.region}:{self.account}"
                f":table/cms-{stage}-decoder-manifest"
            ],
        ))

        # IoT Publish: scoped to exactly the republish topic pattern.
        # The ARN is derived from republishTopicPrefix so that a config-only
        # prefix change (e.g. "cms/lks/" → "acme/lks/") keeps the IAM grant
        # consistent without requiring a code change (spec B-W3, D8 Assumptions).
        self.fn.add_to_role_policy(iam.PolicyStatement(
            sid="LksIotPublish",
            effect=iam.Effect.ALLOW,
            actions=["iot:Publish"],
            resources=[
                f"arn:aws:iot:{self.region}:{self.account}"
                f":topic/{republish_prefix}vehicles/*/last_known_state/*/data"
            ],
        ))

        # Note: CDK automatically adds an unnamed sqs:SendMessage grant to the DLQ
        # when dead_letter_queue= is set on the Function. No explicit grant needed here.

        # ── IoT Rule ───────────────────────────────────────────────────────────
        # IoT Rule error action role: may only sqs:SendMessage on the DLQ
        iot_error_action_role = iam.Role(
            self, "LksIotErrorActionRole",
            assumed_by=iam.ServicePrincipal("iot.amazonaws.com"),
            description=(
                f"{construct_id}: IoT Rule error action role, which "
                "may only sqs:SendMessage on the LKS DLQ"
            ),
        )
        iot_error_action_role.add_to_policy(iam.PolicyStatement(
            sid="IotErrorActionSendMessage",
            effect=iam.Effect.ALLOW,
            actions=["sqs:SendMessage"],
            resources=[self.dlq.queue_arn],
        ))

        self.iot_rule = iot.CfnTopicRule(
            self, "LksDataRule",
            rule_name=f"cms_{stage}_lks_data_rule",
            topic_rule_payload=iot.CfnTopicRule.TopicRulePayloadProperty(
                sql=(
                    "SELECT encode(*, 'base64') AS data, "
                    "topic(4) AS vin, "
                    "timestamp() AS receivedAt "
                    "FROM 'cms/fleetwise/vehicles/+/last_known_states/data'"
                ),
                aws_iot_sql_version="2016-03-23",
                actions=[
                    iot.CfnTopicRule.ActionProperty(
                        lambda_=iot.CfnTopicRule.LambdaActionProperty(
                            function_arn=self.fn.function_arn,
                        )
                    )
                ],
                error_action=iot.CfnTopicRule.ActionProperty(
                    sqs=iot.CfnTopicRule.SqsActionProperty(
                        queue_url=self.dlq.queue_url,
                        role_arn=iot_error_action_role.role_arn,
                        use_base64=False,
                    )
                ),
            ),
        )

        # Allow IoT to invoke the Lambda (scoped to the rule ARN)
        lambda_.CfnPermission(
            self, "LksIotRuleLambdaPermission",
            action="lambda:InvokeFunction",
            function_name=self.fn.function_name,
            principal="iot.amazonaws.com",
            source_arn=self.iot_rule.attr_arn,
        )

        # ── CloudWatch Alarms ──────────────────────────────────────────────────
        operator_topic = sns.Topic.from_topic_arn(
            self, "OperatorAlarmsTopic",
            f"arn:aws:sns:{self.region}:{self.account}:cms-{stage}-simulation-alarms",
        )

        # DLQ depth ≥ 1
        dlq_alarm = cloudwatch.Alarm(
            self, "LksDlqDepthAlarm",
            alarm_name=f"cms-{stage}-lks-ingest-dlq-depth",
            alarm_description=(
                "LKS ingest DLQ has at least one unprocessed message. "
                "Messages may come from Lambda async retry failures or the IoT Rule error action."
            ),
            metric=self.dlq.metric_approximate_number_of_messages_visible(
                period=Duration.minutes(5), statistic="Maximum"
            ),
            threshold=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            evaluation_periods=1,
            datapoints_to_alarm=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        dlq_alarm.add_alarm_action(cw_actions.SnsAction(operator_topic))
        dlq_alarm.add_ok_action(cw_actions.SnsAction(operator_topic))

        # Lambda Errors ≥ 1
        errors_alarm = cloudwatch.Alarm(
            self, "LksIngestErrorsAlarm",
            alarm_name=f"cms-{stage}-lks-ingest-errors",
            alarm_description=(
                "LKS ingest Lambda raised an exception. "
                "Lambda retries twice; unrecoverable events land in the DLQ."
            ),
            metric=self.fn.metric_errors(period=Duration.hours(1), statistic="Sum"),
            threshold=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            evaluation_periods=1,
            datapoints_to_alarm=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        errors_alarm.add_alarm_action(cw_actions.SnsAction(operator_topic))
        errors_alarm.add_ok_action(cw_actions.SnsAction(operator_topic))

        # DeadLetterErrors ≥ 1 (Lambda could not write to its own DLQ)
        dle_alarm = cloudwatch.Alarm(
            self, "LksDeadLetterErrorsAlarm",
            alarm_name=f"cms-{stage}-lks-ingest-dead-letter-errors",
            alarm_description=(
                "LKS ingest Lambda failed to write to its DLQ; event is lost. "
                "Check DLQ permissions."
            ),
            metric=self.fn.metric("DeadLetterErrors", period=Duration.minutes(5), statistic="Sum"),
            threshold=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            evaluation_periods=1,
            datapoints_to_alarm=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        dle_alarm.add_alarm_action(cw_actions.SnsAction(operator_topic))
        dle_alarm.add_ok_action(cw_actions.SnsAction(operator_topic))

        # Platform contract keys (spec 2026-12-17-platform-core-modules, Design § 1).
        _platform_keys.write_platform_keys(self, stage, "lks", {
            "tables/lks-vehicle-state": self.vehicle_state_table.table_name,
            "tables/state-templates": self.state_templates_table.table_name,
        })
