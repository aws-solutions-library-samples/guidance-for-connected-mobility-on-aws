# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""OtaStack: cloud side of over-the-air software updates (SDV OTA v1a).

T3.5c pinned the constructor signature and the resource names below (the contract the tests in
``stacks/tests/test_ota_*.py`` read); T5.2a fills the core resources; T5.2b adds the OTA API and
critical-event forwarder Lambdas, the ``ota/status`` / ``ota/inventory`` IoT rules and the OTA MSK
topics. T5.2d adds the audit trail, the signer-set EventBridge rules, the alarm topic and the
``HaltPropagationMs`` alarm (``stacks/ota_detection.py``; the IAM rules are in us-east-1,
``OtaGlobalDetectionStack``).

What the stack holds (spec 2026-12-10-sdv-ota-v1a, D4, D9, D25 R-C1/R-C5/R-C13, D26, D29,
§ Security controls S1-S3, S10, S12, S18):

* the OEM signing key (KMS ``ECC_NIST_P256``, ``SIGN_VERIFY``) whose key policy denies
  ``kms:Sign`` to every principal except the OTA API role (S1);
* the car role assumed through the IoT credential provider role alias, reading only
  ``ota/artifacts/${credentials-iot:ThingTypeName}/*`` (S2, S3);
* the OTA sync, OTA status and OTA API roles; only the sync role may publish offers (S10, S12);
* the ``cms-<stage>-ota-campaigns`` table with a resource-policy write Deny for every
  principal except the OTA API and OtaStatusProcessor roles (D29, S18);
* the ``cms-<stage>-sw-bundles`` and ``cms-<stage>-sw-catalog`` tables with the same Deny for every
  principal except the OTA API role (security cycle 1 W1).

IAM role names are account-wide, so every role name carries the region and a second-region
deploy of the same stage does not collide.

Deploy order: UIStack (``cms-<stage>-ui``) first, then OtaStack. UIStack owns the CMS user pool and its
Hosted UI domain (``client_credentials`` needs one); OtaStack imports the pool ARN from UIStack's export
``cms-<stage>-ui-user-pool-arn`` and owns everything OTA on it (D32): its own REST API
``cms-<stage>-ota-rest-api`` with the ``/api/v1/ota`` routes and a Cognito authorizer on that pool only, the
``ota-api`` resource server, the SiL runner app client and its secret. Nothing in UIStack references OtaStack.
"""
from __future__ import annotations

import json
import os
import re
import shutil

from aws_cdk import (Annotations, Aspects, ArnFormat, Aws, CfnOutput, CustomResource, Duration, Fn, NestedStack, RemovalPolicy,
                     Stack, Token)
from aws_cdk import aws_apigateway as apigateway
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_cognito as cognito
from aws_cdk import aws_dynamodb as dynamodb
from aws_cdk import aws_ec2 as ec2
from aws_cdk import aws_events as events
from aws_cdk import aws_events_targets as events_targets
from aws_cdk import aws_iam as iam
from aws_cdk import aws_iot as iot
from aws_cdk import aws_kinesisanalyticsv2 as kinesisanalytics
from aws_cdk import aws_kms as kms
from aws_cdk import aws_lambda as lambda_
from aws_cdk import aws_logs as logs
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_secretsmanager as secretsmanager
from aws_cdk import aws_sns as sns
from aws_cdk import aws_ssm as ssm
from aws_cdk import custom_resources as cr
from constructs import Construct

from aspects.bucket_retain_aspect import BucketRetainAspect
from stacks import flink_code_pins
from stacks import _fleet_intelligence_naming as fi_naming
from stacks import _stage_owner
from stacks import ota_detection
from stacks._ota_deps_layer import bundle_ota_deps_layer
from stacks.ota_detection import alarm_email_parameter  # noqa: F401  (part of this module's naming surface)


def stack_name(stage: str) -> str:
    """CloudFormation stack name, as ``app.py`` will register it."""
    return f"cms-{stage}-ota"


def role_alias_name(stage: str) -> str:
    """IoT credential provider role alias (D25 R-C13)."""
    return f"cms-{stage}-ota-artifacts-reader"


def campaigns_table_name(stage: str) -> str:
    """OTA campaigns table (D5, D29)."""
    return f"cms-{stage}-ota-campaigns"


def vehicle_status_table_name(stage: str) -> str:
    """Per-car OTA record (D25 R-C5)."""
    return f"cms-{stage}-storage-ota-vehicle-status"


def car_role_name(stage: str, region: str) -> str:
    """Role the car assumes through the role alias (S2, S3)."""
    return f"cms-{stage}-ota-artifacts-reader-{region}"


def sync_role_name(stage: str, region: str) -> str:
    """OtaSyncProcessor's dedicated Flink role (D25 R-C1, S10, S12)."""
    return f"cms-{stage}-ota-sync-{region}"


def status_role_name(stage: str, region: str) -> str:
    """OtaStatusProcessor's dedicated Flink role (D29, S18)."""
    return f"cms-{stage}-ota-status-{region}"


def api_role_name(stage: str, region: str) -> str:
    """OTA API Lambda role, the only signer (S1, S18)."""
    return f"cms-{stage}-ota-api-{region}"


def artifact_bucket_name(stage: str, region: str, account: str) -> str:
    """OTA artifact bucket (global S3 namespace: region- and account-suffixed)."""
    return f"cms-{stage}-ota-artifacts-{region}-{account}"


def sw_catalog_table_name(stage: str) -> str:
    """Software package catalog (pk ``packageId``, sk ``version``)."""
    return f"cms-{stage}-sw-catalog"


def sw_bundles_table_name(stage: str) -> str:
    """Software bundles (pk ``bundleId``, sk ``version``)."""
    return f"cms-{stage}-sw-bundles"


def lks_vehicle_state_table_name(stage: str) -> str:
    """LKS per-car state table the sync processor reads (owned by the commands stack)."""
    return f"cms-{stage}-lks-vehicle-state"


def vehicles_table_name(stage: str) -> str:
    """Vehicle registry (pk ``vehicleId`` = VIN, owned by the storage stack); the sync app reads ``timeZone``."""
    return f"cms-{stage}-storage-vehicles"


def lks_state_templates_table_name(stage: str) -> str:
    """LKS state-template DEFs (owned by the LKS stack); ``/sil/bench-car`` reads the ``vehicle-status`` DEF."""
    return f"cms-{stage}-state-templates"


def commands_table_name(stage: str) -> str:
    """Remote-command history (owned by the storage stack); ``/sil/bench-car`` writes its activation row."""
    return f"cms-{stage}-storage-commands"


SIL_BENCH_VIN_PATTERN = "MRBS*"
"""SiL bench VINs: the only partition keys the OTA API may write in the registry and LKS tables."""

SIL_BENCH_COMMAND_TOPIC_RESOURCE = f"topic/cms/commands/things/{SIL_BENCH_VIN_PATTERN}/executions/*/request/protobuf"
"""The only command topic the OTA API may publish to (a bench car's state-template activation)."""

_LKS_CONFIG_PATH = os.path.join(os.path.dirname(__file__), "..", "config", "lks.json")


def _lks_settings_json() -> str:
    """``lks.json`` ``settings`` as commands_stack passes them (``LKS_SETTINGS_JSON``)."""
    with open(_LKS_CONFIG_PATH) as f:
        return json.dumps(json.load(f)["settings"])


def status_app_name(stage: str) -> str:
    """OtaStatusProcessor's Managed Flink application name."""
    return f"cms-{stage}-ota-status"


def sync_group_id(stage: str) -> str:
    """OtaSyncProcessor's ``group.id``; each Kafka source uses ``<group.id>-<source>``."""
    return f"cms-{stage}-ota-sync"


def status_group_id(stage: str) -> str:
    """OtaStatusProcessor's ``group.id``; each Kafka source uses ``<group.id>-<source>``."""
    return f"cms-{stage}-ota-status"


def api_control_group_id(stage: str) -> str:
    """Consumer group of the OTA API function's ``ota-control`` mapping (``WaveReady`` wake-ups, D27 W1)."""
    return f"cms-{stage}-ota-api-control"


def late_joiner_rule_name(stage: str) -> str:
    """15-minute late-joiner schedule (Design "Cohort membership")."""
    return f"cms-{stage}-ota-late-joiners"


def reconcile_function_name(stage: str) -> str:
    """The ``kms:Sign`` reconciliation job (T5.3, F4e)."""
    return f"cms-{stage}-ota-sign-reconcile"


def reconcile_role_name(stage: str, region: str) -> str:
    return f"cms-{stage}-ota-sign-reconcile-{region}"


def reconcile_rule_name(stage: str) -> str:
    return f"cms-{stage}-ota-sign-reconcile"


def reconcile_alarm_names(stage: str) -> tuple[str, str]:
    """``(UnmatchedSign alarm, ReconcileFailed alarm)``."""
    fn = reconcile_function_name(stage)
    return f"{fn}-unmatched-sign", f"{fn}-failed"


# Top-level attributes the reconciliation Scan projects (services/ota/reconcile.py); IAM allows only these.
RECONCILE_CAMPAIGN_ATTRIBUTES = ("campaignId", "startApproval", "extensionApprovals", "resumeApprovals",
                                 "includeLateJoiners", "signLog", "WAVE_READY#*")
RECONCILE_BUNDLE_ATTRIBUTES = ("bundleId", "version", "promotionApproval", "signLog")
RECONCILE_METRIC_NAMESPACE = "CMS/Ota"
RECONCILE_UNMATCHED_METRIC = "UnmatchedSign"
RECONCILE_FAILED_METRIC = "ReconcileFailed"


CAMPAIGN_STATUS_INDEX = "status-index"
"""Campaigns GSI (pk ``status``) the late-joiner job queries for RUNNING campaigns (``services/ota/control.py``)."""
LATE_JOINER_JOB_INPUT = {"otaJob": "late-joiners"}
"""The scheduled event the API function's dispatcher recognises (``services/ota/control.py``)."""
LATE_JOINER_REFUSED_METRIC = "LateJoinerRefused"
"""EMF metric (namespace ``ota_detection.CONTROL_REFUSED_NAMESPACE``, no dimensions) the late-joiner job emits for a
refused campaign (``services/ota/control.py`` ``LATE_JOINER_REFUSED_METRIC``; a test keeps them equal)."""


def late_joiner_refused_alarm_name(function_name: str) -> str:
    return f"{function_name}-late-joiner-refused"


def add_late_joiner_refused_alarm(scope: Construct, *, function_name: str,
                                  topic: ota_detection.OtaAlarmTopic) -> cloudwatch.Alarm:
    """``LateJoinerRefused`` (sum over 5 minutes) > 0: the late-joiner job refused a campaign
    (``REMAINDER_MISMATCH``: its start-time remainder failed the root check, nothing added or signed, so its late
    joiners wait for an operator) or dropped invalid registry VINs (``INVALID_VIN``: the valid VINs still joined).
    The ``ota_late_joiners_refused`` log line's ``code`` says which. Same shape as
    ``ota_detection.add_control_refused_alarm``."""
    alarm = cloudwatch.Alarm(
        scope, "OtaLateJoinerRefusedAlarm", alarm_name=late_joiner_refused_alarm_name(function_name),
        alarm_description=("OTA late-joiner job refused a campaign (REMAINDER_MISMATCH: nothing added or signed) "
                           "or dropped invalid registry VINs (INVALID_VIN: valid VINs still joined); see the "
                           "ota_late_joiners_refused log line's code"),
        metric=cloudwatch.Metric(namespace=ota_detection.CONTROL_REFUSED_NAMESPACE,
                                 metric_name=LATE_JOINER_REFUSED_METRIC, statistic="Sum", period=Duration.minutes(5)),
        threshold=0, evaluation_periods=1, datapoints_to_alarm=1,
        comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
        treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING)
    alarm.add_alarm_action(cw_actions.SnsAction(topic.topic))
    return alarm


SELF_APPROVED_METRIC = "SelfApproved"
"""EMF metric (namespace ``ota_detection.CONTROL_REFUSED_NAMESPACE``, no dimensions) the OTA API prints when a platform
admin approves their own request (``services/ota/api.py`` ``SELF_APPROVED_METRIC``; a test keeps them equal)."""


def self_approved_alarm_name(function_name: str) -> str:
    return f"{function_name}-self-approved"


def add_self_approved_alarm(scope: Construct, *, function_name: str,
                            topic: ota_detection.OtaAlarmTopic) -> cloudwatch.Alarm:
    """``SelfApproved`` (sum over 5 minutes) > 0: an OTA platform admin approved their own request (D34). Not a fault:
    it is the second look D34's single-operator flow lacks (security g7a c1 S1 / c3 S3), and the only signal a
    takeover of the OTA admin would leave. The subscriber confirms the approval with the admin; the
    ``ota_self_approved`` / ``ota_mutation`` log lines name the route and ``actor_sub``."""
    alarm = cloudwatch.Alarm(
        scope, "OtaSelfApprovedAlarm", alarm_name=self_approved_alarm_name(function_name),
        alarm_description=("An OTA platform admin approved their own request (D34 self-approval). Confirm it with the "
                           "admin; the ota_self_approved log lines name the route and actor_sub. One email per "
                           "ALARM period: there may be more than one, and a retried start counts again"),
        metric=cloudwatch.Metric(namespace=ota_detection.CONTROL_REFUSED_NAMESPACE,
                                 metric_name=SELF_APPROVED_METRIC, statistic="Sum", period=Duration.minutes(5)),
        threshold=0, evaluation_periods=1, datapoints_to_alarm=1,
        comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
        treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING)
    alarm.add_alarm_action(cw_actions.SnsAction(topic.topic))
    return alarm


FLINK_RUNTIME = "FLINK-1_18"
"""Same runtime as the CampaignSyncProcessor app (``fwe_telemetry_stack.py``)."""

FLINK_PROPERTY_GROUP = "consumer.config.0"
"""Property group UniversalProcessor and the processors' ``loadParams`` read."""

FLINK_LOG_STREAM = "kinesis-analytics-log-stream"
"""Log stream each OTA Flink app writes to (same name as the FlinkStack apps)."""

FLINK_LOG_RETENTION = logs.RetentionDays.ONE_MONTH
"""Retention of the OTA Flink app log groups (prompt 451). Diagnosis only; the OTA audit trail is CloudTrail."""


def flink_log_group_name(app_name: str) -> str:
    """CloudWatch log group of one OTA Managed Flink app (prompt 451; the FlinkStack apps' naming)."""
    return f"/aws/kinesis-analytics/{app_name}"


CHECKIN_TOPIC = "fw-checkin"


S3_BUCKET_NAME_MAX = 63
LONGEST_REGION_LEN = 14  # e.g. ap-northeast-1, ap-southeast-7

DDB_WRITE_ACTIONS = (
    "dynamodb:PutItem",
    "dynamodb:UpdateItem",
    "dynamodb:DeleteItem",
    "dynamodb:BatchWriteItem",
    "dynamodb:PartiQLInsert",
    "dynamodb:PartiQLUpdate",
    "dynamodb:PartiQLDelete",
)
"""Every DynamoDB data-plane write action (D29); the table write Denies list all seven."""

STATUS_PROCESSOR_ATTRIBUTES = ("campaignId", "status", "haltHistory", "WAVE_READY#*")
"""The only campaign-row attributes OtaStatusProcessor may write (D29), plus the table key ``campaignId``.

``dynamodb:Attributes`` must name every key attribute or DynamoDB refuses the request (AWS DynamoDB developer
guide, "specifying-conditions"). ``dynamodb:ReturnValues`` is pinned to ``NONE``: the processor reads nothing back
from its writes (a HOLD's ``issuedAtMs`` comes from its clock after the write, D29/D30), so no returned image can
disclose attributes outside this list."""


API_COHORT_SCAN_ATTRIBUTES = ("vehicleId", "vin", "modelManifestName")
"""The only vehicle-registry attributes the OTA API's cohort Scan may touch (``services/ota/cohort.py``
``DynamoCohortSource``: projects ``vin``, filters on ``modelManifestName``), plus the table key ``vehicleId``.
Region is a later phase (v1a): a cohort naming ``region`` is refused before the Scan, so the grant omits it.
The grant also requires ``dynamodb:Attributes`` to be present, so a Scan without a projection
(every attribute of every row) is refused, and refuses any ``Select`` other than ``SPECIFIC_ATTRIBUTES``."""


ARTIFACT_BUCKET_DENIED_WRITES = ("s3:PutObject*", "s3:DeleteObject*", "s3:RestoreObject", "s3:ReplicateObject")
"""Object writes the artifact bucket denies to every principal but the OTA API role: uploads and their ACL, tag
and retention variants, deletes of any version, restores, and replication writes (review G5 cycle 1)."""


OFFER_TOPIC_RESOURCE = "topic/cms/fleetwise/vehicles/*/ota/offer"
"""The only ``iot:Publish`` resource suffix the sync role holds (S10)."""

CONTROL_TOPIC = "ota-control"
"""Compacted MSK topic for halts and operator actions (D7, D25 R-C3)."""

STATUS_TOPIC = "ota-status"
INVENTORY_TOPIC = "ota-inventory"
CRITICAL_EVENTS_TOPIC = "ota-critical-events"

OTA_TOPICS: tuple[tuple[str, dict], ...] = (
    (CONTROL_TOPIC, {"cleanup.policy": "compact"}),
    (STATUS_TOPIC, {}),
    (INVENTORY_TOPIC, {}),
    (CRITICAL_EVENTS_TOPIC, {}),
)
"""MSK topics OtaStack provisions (D24): name and topic configs. Partitions and replication follow
``deployment/scripts/create_msk_topics.py`` (3, 2)."""

TOPIC_PARTITIONS = 3
TOPIC_REPLICATION = 2

CAR_TOPIC_PREFIX = "cms/fleetwise/vehicles"
"""Car topics are ``cms/fleetwise/vehicles/<thing>/ota/<kind>``; ``topic(4)`` is the thing name (the VIN)."""

IOT_RULE_TOPICS = {"status": STATUS_TOPIC, "inventory": INVENTORY_TOPIC}
"""IoT rule ``ota/<kind>`` -> MSK topic (spec § MQTT topics and IoT rules)."""

KAFKA_KEY = "${topic(4)}"

BENCH_THING_GROUP = "meridian-bench"
"""Thing group the SiL runner creates for bench cars (D26 W4)."""

SYNC_SOURCES = {"checkin": CHECKIN_TOPIC, "inventory": INVENTORY_TOPIC, "control": CONTROL_TOPIC}
"""OtaSyncProcessor Kafka sources: consumer-group suffix -> topic (OtaSyncProcessor.java ``buildJob``)."""

STATUS_SOURCES = {"status": STATUS_TOPIC, "critical": CRITICAL_EVENTS_TOPIC, "control": CONTROL_TOPIC}
"""OtaStatusProcessor Kafka sources: consumer-group suffix -> topic (OtaStatusProcessor.java ``buildJob``)."""

MSK_IAM_CLIENT = {
    "security.protocol": "SASL_SSL",
    "sasl.mechanism": "AWS_MSK_IAM",
    "sasl.jaas.config": "software.amazon.msk.auth.iam.IAMLoginModule required;",
    "sasl.client.callback.handler.class": "software.amazon.msk.auth.iam.IAMClientCallbackHandler",
}

SYNC_TUNING = {
    "ota.campaigns.refresh.ms": "30000",
    "ota.signals.cache.ms": "5000",
    "ota.signal.freshness.ms": "600000",
    "ota.global.admissions.per.second": "20",  # D6: below the credential provider's default quota of 50
    "ota.admission.burst": "20",
}
"""OtaSyncProcessor tuning, the Java defaults stated explicitly."""

STATUS_TUNING = {
    "ota.status.max.wave": "32",
    "ota.status.failure.rate": "0.2",
    "ota.status.critical.event.rate": "0.05",
    "ota.status.window.ms": "900000",
    "ota.status.slide.ms": "60000",
    "ota.status.stall.ms": "1800000",
    "ota.status.max.critical.events": "-1",
    "ota.status.min.terminal": "1",
    "ota.status.watch.window.ms": "3600000",
}
"""OtaStatusProcessor fallback thresholds, the Java defaults stated explicitly (a campaign row's own
``thresholds`` / ``watchWindowMs`` win)."""

FLINK_VPC_ACTIONS = (
    "ec2:CreateNetworkInterface",
    "ec2:CreateNetworkInterfacePermission",
    "ec2:DeleteNetworkInterface",
    "ec2:DescribeNetworkInterfaces",
    "ec2:DescribeVpcs",
    "ec2:DescribeSubnets",
    "ec2:DescribeSecurityGroups",
    "ec2:DescribeDhcpOptions",
)
"""ENI actions Managed Flink needs on its service execution role for a VPC application."""

MSK_MAPPING_DESCRIBE_ACTIONS = ("ec2:DescribeVpcs", "ec2:DescribeSecurityGroups")
"""What an MSK event source mapping needs on the function role beyond ``AWSLambdaVPCAccessExecutionRole``
(Lambda's MSK permissions page). Read-only; no resource-level scope."""


def api_function_name(stage: str) -> str:
    return f"cms-{stage}-ota-api"


def ota_event_bus_name(stage: str) -> str:
    """The OTA API's own EventBridge bus (spec 2026-12-15-ota-rc-published-event). It carries
    ``ReleaseCandidatePublished`` (``services/ota/rc_events.py``), which starts an SDV SiL bench run; its resource
    policy refuses ``PutEvents`` from every principal but the OTA API role (SDV security p309 c1, 13c)."""
    return f"cms-{stage}-ota-events"


def ce_forwarder_function_name(stage: str) -> str:
    return f"cms-{stage}-ota-ce-forwarder"


def ce_forwarder_role_name(stage: str, region: str) -> str:
    return f"cms-{stage}-ota-ce-forwarder-{region}"


def iot_rule_role_name(stage: str, region: str) -> str:
    return f"cms-{stage}-ota-iot-rule-{region}"


def critical_events_stream_parameter(stage: str) -> str:
    """SSM parameter holding the critical-events DynamoDB stream ARN (written by the critical-events stack)."""
    return f"/cms/{stage}/critical-events/stream-arn"


def gate_config_parameter(stage: str) -> str:
    return f"/cms/{stage}/ota/gate-config"


def rest_api_name(stage: str) -> str:
    """OtaStack's own REST API (D32). Not ``api_function_name``: that is the Lambda."""
    return f"cms-{stage}-ota-rest-api"


def rest_api_stage_name(stage: str) -> str:
    """The REST API's one deployed stage, named after the CMS stage (D32)."""
    return stage


def user_pool_arn_export(stage: str) -> str:
    """The UI stack's export of the CMS user pool ARN (``ui_stack.py`` ``UserPoolArnExport``)."""
    return f"cms-{stage}-ui-user-pool-arn"


def user_pool_client_id_export(stage: str) -> str:
    """The UI stack's export of the app client the CS portal signs in with (``ui_stack.py`` ``CsPortalClientId``,
    ``cs_portal_client_id_export``): the portal's Federate-only client where the stage has one, else
    CMSUserPoolClient. ``make deploy-connected-services`` reads the same export, so the OTA user routes accept only
    the portal's ID tokens (security g7a c3 S1; spec 2026-12-14-cs-portal-federate-client)."""
    return f"cms-{stage}-ui-cs-portal-client-id"


def runner_client_name(stage: str) -> str:
    return f"cms-{stage}-ota-sil-runner"


def runner_secret_name(stage: str) -> str:
    return f"cms-{stage}-ota-sil-runner-client"


OTA_API_PATH = "/api/v1/ota"
OTA_API_SOURCE_ARN_PATH = "/*/api/v1/ota/*"
"""execute-api source ARN after ``<api-id>/<stage>``: any method, OTA paths only (D32 pins API id and stage)."""

OTA_RUNNER_RESOURCE_SERVER = "ota-api"
OTA_RUNNER_SCOPE_NAME = "sil.runner"
OTA_RUNNER_SCOPE = f"{OTA_RUNNER_RESOURCE_SERVER}/{OTA_RUNNER_SCOPE_NAME}"

# Mirrors services/ota/api.py MUTATING_ROUTES + READ_ROUTES (path relative to /api/v1/ota);
# stacks/tests/test_ota_routes_runner.py fails on any drift. Declared explicitly (no proxy) so a
# route the handler does not serve is a 403 from API Gateway, not a Lambda invocation.
OTA_API_ROUTES: tuple[tuple[str, str], ...] = (
    ("GET", "catalog/packages"),
    ("GET", "bundles"),
    ("GET", "campaigns"),
    ("GET", "campaigns/{campaignId}"),
    ("POST", "catalog/packages/{packageId}/versions"),
    ("POST", "catalog/packages/{packageId}/versions/{version}/finalize"),
    ("POST", "bundles"),
    ("POST", "bundles/{bundleId}/versions/{version}/publish"),
    ("POST", "bundles/{bundleId}/versions/{version}/promotion-request"),
    ("POST", "bundles/{bundleId}/versions/{version}/promotion-approval"),
    ("POST", "sil/results"),
    ("POST", "sil/campaigns"),
    ("POST", "sil/campaign-status"),
    ("POST", "sil/bench-car"),
    ("POST", "campaigns"),
    ("PATCH", "campaigns/{campaignId}"),
    ("POST", "campaigns/{campaignId}/start-request"),
    ("POST", "campaigns/{campaignId}/start-approval"),
    ("POST", "campaigns/{campaignId}/halt"),
    ("POST", "campaigns/{campaignId}/resume"),
    ("POST", "campaigns/{campaignId}/resume-request"),
    ("POST", "campaigns/{campaignId}/resume-approval"),
    ("POST", "campaigns/{campaignId}/waves/{wave}/extension-request"),
    ("POST", "campaigns/{campaignId}/waves/{wave}/extension-approval"),
    ("POST", "campaigns/{campaignId}/cancel"),
    ("GET", "campaigns/{campaignId}/rollout"),
    ("GET", "campaigns/{campaignId}/waves/{wave}/rollout"),
    ("GET", "campaigns/{campaignId}/vehicles/{vin}"),
    ("GET", "vehicles/{vin}/software-history"),
)

# API Gateway applies stage throttling per method: each method has its own token bucket ("Per-API, per-stage throttling
# limits are applied at the API method level for a stage", API Gateway developer guide, "Throttle requests to your REST
# APIs"), and every bucket draws on the account's per-Region quota (10,000 rps, 5,000 burst) shared by every CMS API.
# Default per method: far above what release managers, campaign operators and the SiL runner send, and small enough that
# all 23 methods together stay a small share of the account quota. The safety actions get larger buckets of their own, so
# a flood aimed at them needs more than a trivial rate to make an operator's halt return 429 (security review T5.2h
# cycles 1 and 4). test_ota_routes_runner pins the totals.
OTA_API_THROTTLE_RATE = 10
OTA_API_THROTTLE_BURST = 20
OTA_SAFETY_THROTTLE_RATE = 100
OTA_SAFETY_THROTTLE_BURST = 200
ACCOUNT_API_GATEWAY_RATE = 10_000
ACCOUNT_API_GATEWAY_BURST = 5_000
# CORS preflight (D19 portal screens, T7.2-T7.5): an OPTIONS method on every leaf the portal calls (not ``/sil/``),
# only when the portal origin is configured. Browsers cache a preflight for ``OTA_PREFLIGHT_MAX_AGE_S``, so each
# OPTIONS method gets a small bucket of its own and the total stays inside the account-quota shares above.
OTA_PREFLIGHT_THROTTLE_RATE = 2
OTA_PREFLIGHT_THROTTLE_BURST = 4
OTA_PREFLIGHT_MAX_AGE_S = 600
OTA_CORS_ALLOWED_HEADERS = ("Authorization", "Content-Type")

LIST_CATALOG_ATTRIBUTES = ("packageId", "version", "status", "model", "bankLayout", "sha256", "size", "blockId",
                           "rollbackCounter", "hardwareIds", "registeredBy", "registeredAtMs", "finalizedBy",
                           "finalizedAtMs")
LIST_BUNDLE_ATTRIBUTES = ("bundleId", "version", "status", "channel", "model", "targets", "installOrder",
                          "rollbackPolicy", "silResults", "rcManifestSha256", "prodManifestSha256",
                          "promotionRequest", "promotionApproval", "createdBy", "createdAtMs")
LIST_CAMPAIGN_ATTRIBUTES = ("campaignId", "status", "channel", "bundleId", "bundleVersion", "model",
                            "softwareCampaignId", "recallCampaignId", "createdBy", "createdAtMs", "silRun")
"""The only attributes the OTA API's list Scans may name (``services/ota/listing.py`` ``*_LIST_ATTRIBUTES``;
test_ota_api_cors.py pins equality). A Scan without a projection, or naming the signed releases, headers, sign logs
or wave authorizations, is refused by IAM. This limits the Scan path only: the role's GetItem/Query on these tables
read whole rows, and the campaign detail response is filtered in ``listing.py``."""


def preflight_paths() -> tuple[str, ...]:
    """Leaf paths (relative to ``/api/v1/ota``) that get an OPTIONS method when the portal origin is set."""
    return tuple(sorted({p for _, p in OTA_API_ROUTES if not p.startswith("sil/")}))


def preflight_methods(path: str) -> list[str]:
    return sorted({m for m, p in OTA_API_ROUTES if p == path})


OTA_SAFETY_ROUTES: tuple[tuple[str, str], ...] = (
    ("POST", "campaigns/{campaignId}/halt"),
    ("POST", "campaigns/{campaignId}/cancel"),
    ("POST", "campaigns/{campaignId}/resume"),
)


_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
_LAMBDA_BUILD_ROOT = os.path.join(os.path.dirname(__file__), ".build", "ota_lambdas")


API_ASSET_ROOT_FILES: tuple[tuple[str, str], ...] = (
    ("state_template_command.py", "commands/state_template_command.py"),
    ("command_request_pb2.py", "commands/command_request_pb2.py"),
    ("_shared/__init__.py", "_shared/__init__.py"),
    ("_shared/lks_items.py", "_shared/lks_items.py"),
    ("_shared/state_template_ids.py", "_shared/state_template_ids.py"),
)
"""Files the OTA API asset carries at its root, beside ``services/`` (``<asset path>``, ``services/<source>``):
``POST /sil/bench-car`` runs the commands Lambda's own ``state_template_command.prepare()``, which imports
``command_request_pb2`` and ``_shared`` as top-level modules (issue 2026-12-16-ota-sil-bench-car-d8). Exactly
these files, no tests; test_ota_stack_sil_bench_car pins the staged set."""


def _stage_lambda_asset(name: str, packages: tuple[str, ...],
                        root_files: tuple[tuple[str, str], ...] = ()) -> str:
    """Stage ``services/<pkg>`` for each package under ``.build/ota_lambdas/<name>/services/`` so the asset
    root sits above ``services/`` and ``services.ota`` stays importable (``services`` is a namespace package).
    ``root_files`` (``(asset path, services-relative source)``) are copied to the asset root as-is.
    Re-staged on every synth; tests and caches are left out. Every source is checked before anything is written."""
    for pkg in packages:
        if not os.path.isfile(os.path.join(_REPO_ROOT, "services", pkg, "__init__.py")):
            raise FileNotFoundError(f"OtaStack: Lambda package not found: services/{pkg}")
    for _, rel in root_files:
        if not os.path.isfile(os.path.join(_REPO_ROOT, "services", rel)):
            raise FileNotFoundError(f"OtaStack: Lambda asset file not found: services/{rel}")
    dst = os.path.join(_LAMBDA_BUILD_ROOT, name)
    if os.path.isdir(dst):
        shutil.rmtree(dst)
    for pkg in packages:
        shutil.copytree(os.path.join(_REPO_ROOT, "services", pkg), os.path.join(dst, "services", pkg),
                        ignore=shutil.ignore_patterns("__pycache__", "tests", "*.pyc", ".pytest_cache"))
    for asset_path, rel in root_files:
        target = os.path.join(dst, asset_path)
        os.makedirs(os.path.dirname(target), exist_ok=True)
        shutil.copyfile(os.path.join(_REPO_ROOT, "services", rel), target)
    return dst


# Deploy-time topic provisioner (the create_msk_topics.py pattern: MSK control-plane CreateTopic, an
# existing topic is skipped). After creating, it DescribeTopics every topic that declares configs and fails
# the deploy unless each declared config is in force: an auto-created ota-control would not be compacted.
_TOPIC_PROVISIONER_CODE = '''
import base64, json, time
import boto3

kafka = boto3.client("kafka")


def _configs(raw):
    if not raw:
        return {}
    text = base64.b64decode(raw).decode("utf-8")
    try:
        return json.loads(text)
    except ValueError:
        return dict(line.split("=", 1) for line in text.splitlines() if "=" in line)


def handler(event, context):
    pid = event.get("PhysicalResourceId") or "ota-topics"
    if event["RequestType"] == "Delete":
        return {"PhysicalResourceId": pid}
    props = event["ResourceProperties"]
    arn = props["ClusterArn"]
    topics = json.loads(props["Topics"])
    for t in topics:
        kw = {"ClusterArn": arn, "TopicName": t["name"], "PartitionCount": int(t["partitions"]),
              "ReplicationFactor": int(t["replication"])}
        if t["configs"]:
            kw["Configs"] = base64.b64encode(json.dumps(t["configs"]).encode("utf-8")).decode("ascii")
        try:
            kafka.create_topic(**kw)
        except kafka.exceptions.TopicExistsException:
            pass
    deadline = time.monotonic() + 240
    for t in (t for t in topics if t["configs"]):
        while True:
            try:
                got = _configs(kafka.describe_topic(ClusterArn=arn, TopicName=t["name"]).get("Configs"))
            except (kafka.exceptions.NotFoundException, kafka.exceptions.UnknownTopicOrPartitionException):
                got = None
            if got is not None and all(str(got.get(k)) == str(v) for k, v in t["configs"].items()):
                break
            if time.monotonic() > deadline:
                raise RuntimeError(f"topic {t['name']} configs {got} do not hold {t['configs']}")
            time.sleep(10)
    return {"PhysicalResourceId": pid}
'''


def parse_admin_self_approval(value) -> bool:
    """D34 context ``otaAdminSelfApproval``: absent, ``True`` or ``"true"`` is on; ``False`` or ``"false"`` is off.

    Anything else raises at synth, so a mistyped off switch (``off``, ``no``, ``FALSE``) can't leave self-approval on.
    """
    if value is None or value is True or value == "true":
        return True
    if value is False or value == "false":
        return False
    raise ValueError(f"otaAdminSelfApproval must be true or false, not {value!r}")


DEFAULT_OTA_ADMIN_GROUP = "platform-admin"
_OTA_ADMIN_GROUP_RE = re.compile(r"[A-Za-z0-9_.@+=-]{1,128}")   # same as services/ota/approvals.py
_OTA_PERSONA_GROUPS = ("sw-release-manager", "ota-campaign-operator")
# Review g7a c4 S1: the roles main_api's admin user routes may assign (main_api/index.py `_cms_assignable_groups`;
# test_ota_routes_runner pins the two lists equal). Any main_api admin can grant these, so none of them except the
# default `platform-admin` (which every main_api admin already holds) may be the OTA admin group.
CMS_ASSIGNABLE_GROUPS = frozenset({"platform-admin", "fleet-operator", "fleet-viewer", "fleet-guest", "connect-agent",
                                   "product-engineer"})


def parse_admin_group(value) -> str:
    """Security g7a c1 W1: context ``otaAdminGroup``, the Cognito group that holds the OTA platform-admin role (D34).

    Absent or empty is ``platform-admin``. Anything that isn't one valid group name (a comma list, spaces), or that
    names an OTA persona group or a CMS role other than ``platform-admin`` (main_api admins can assign those), raises
    at synth."""
    if value is None or value == "":
        return DEFAULT_OTA_ADMIN_GROUP
    if (not isinstance(value, str) or not _OTA_ADMIN_GROUP_RE.fullmatch(value) or value in _OTA_PERSONA_GROUPS
            or (value in CMS_ASSIGNABLE_GROUPS and value != DEFAULT_OTA_ADMIN_GROUP)):
        raise ValueError(f"otaAdminGroup must be one Cognito group name other than an OTA persona group or a CMS "
                         f"role main_api can assign, not {value!r}")
    return value


def resolve_admin_group(*, context_value, environ, stage_file_value) -> str:
    """The OTA admin group for app.py: context ``otaAdminGroup``, else env ``OTA_ADMIN_GROUP``, else
    ``OTA_ADMIN_GROUP`` from ``config/<stage>.env``, else ``platform-admin``; the first non-empty one wins and is
    checked by ``parse_admin_group`` (a bad value raises, it never falls through to the next source)."""
    for value in (context_value, environ.get("OTA_ADMIN_GROUP"), stage_file_value):
        if value is not None and value != "":
            return parse_admin_group(value)
    return DEFAULT_OTA_ADMIN_GROUP


class OtaStack(Stack):
    """OTA signing key, artifact bucket, car role, OTA roles and OTA tables.

    Parameters
    ----------
    scope, construct_id:
        As for any CDK stack.
    stage:
        Deployment stage (``dev``, ``staging``, ``prod``); every resource name derives from it.
    msk_cluster_arn:
        Optional MSK cluster ARN. When given, the OTA API and status roles get
        ``kafka-cluster:WriteData`` on the ``ota-control`` topic only (S18), and the stack adds the
        ``ota/status`` / ``ota/inventory`` IoT rules and the four OTA MSK topics; when omitted, none of
        these is created.
    vpc, vpc_subnets, msk_security_group:
        VPC placement for the OTA Lambdas and Flink apps (they reach MSK over IAM auth); required with
        ``msk_cluster_arn``.
    msk_vpc_id, msk_security_group_id, msk_subnet_ids:
        The same placement by ID (app.py's ``MSK_VPC_ID`` / ``MSK_SECURITY_GROUP_ID`` / ``MSK_SUBNET_IDS``, as
        FlinkStack takes them), imported into this stack; all three or none, and not with ``vpc``.
    msk_bootstrap:
        IAM-auth (port 9098) broker list for the Lambdas; defaults to the telemetry-integration
        stack's SCRAM export with 9096 replaced by 9098, as ``fwe_telemetry_stack.py`` does.
    critical_events_enabled:
        Builds the critical-event forwarder, fed by the stream ARN in SSM
        ``/cms/<stage>/critical-events/stream-arn``. Requires ``msk_cluster_arn``.
    gate_config, bench_thing_group:
        OTA API configuration (D26 W4). ``gate_config`` defaults to SSM parameter
        ``/cms/<stage>/ota/gate-config`` resolved at deploy (a missing parameter fails the deploy).
    user_pool_arn:
        The CMS user pool the OTA REST API's authorizer trusts and the runner client is created on (D32);
        defaults to UIStack's export ``cms-<stage>-ui-user-pool-arn``.
    user_client_id:
        The CS portal's app client id, the only client whose ID tokens the OTA user routes accept (env
        ``OTA_USER_CLIENT_ID``; security g7a c3 S1). Defaults to UIStack's export ``cms-<stage>-ui-cs-portal-client-id``;
        app.py passes ``CS_PORTAL_COGNITO_CLIENT_ID`` here when it is set (``stacks/cs_portal_sign_in.py``), the same
        override every other pinned backend reads.
    flink_jar_bucket, flink_jar_key, iot_endpoint:
        The two OTA Managed Flink apps (T5.2c4, built only with ``msk_cluster_arn``) run the shared CMS
        Flink JAR; bucket and key default to FlinkStack's exports ``cms-<stage>-flink-jar-bucket`` /
        ``-jar-s3-key``, as for CampaignSyncProcessor. ``iot_endpoint`` (the sync app's offer publisher)
        defaults to FweTelemetryStack's export ``cms-<stage>-fleetwise-iot-ats-endpoint``.
    admin_self_approval, admin_group:
        D34: whether a federated platform admin may approve their own request, and which Cognito group holds that
        role (``platform-admin`` by default; security g7a c1 W1). app.py refuses an admin group that internal
        auto-provisioning assigns (``provisioning_guards._require_ota_admin_group_not_auto_assigned``).
    **kwargs:
        Passed to ``Stack``; ``env=Environment(account=..., region=...)`` supplies the
        account and region, as for the other CMS stacks.
    """

    def __init__(self, scope: Construct, construct_id: str, *, stage: str,
                 msk_cluster_arn: str | None = None,
                 vpc: ec2.IVpc | None = None,
                 vpc_subnets: ec2.SubnetSelection | None = None,
                 msk_security_group: ec2.ISecurityGroup | None = None,
                 msk_vpc_id: str | None = None,
                 msk_security_group_id: str | None = None,
                 msk_subnet_ids: list[str] | None = None,
                 msk_bootstrap: str | None = None,
                 critical_events_enabled: bool = False,
                 gate_config: dict | None = None,
                 bench_thing_group: str = BENCH_THING_GROUP,
                 user_pool_arn: str | None = None,
                 user_client_id: str | None = None,
                 flink_jar_bucket: str | None = None,
                 flink_jar_key: str | None = None,
                 iot_endpoint: str | None = None,
                 cors_allowed_origin: str = "",
                 admin_self_approval: bool = True,
                 admin_group: str = DEFAULT_OTA_ADMIN_GROUP,
                 code_pins: "dict[str, flink_code_pins.Pin] | None" = None,
                 **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        if not stage:
            raise ValueError("OtaStack: stage is required")
        # Per-app JAR key + object version for the two OTA Flink apps (spec 2026-12-21-flink-code-pins).
        # A stage that never deployed this opt-in stack has no entries for its apps: unpinned as a whole
        # (issue 2026-12-22-flink-pins-file-breaks-synth-without-ota).
        self._code_pins = flink_code_pins.for_stack(
            code_pins, (ota_detection.ota_sync_app_name(stage), status_app_name(stage)))
        cors_allowed_origin = (cors_allowed_origin or "").strip()
        admin_group = parse_admin_group(admin_group)
        if cors_allowed_origin and (not cors_allowed_origin.startswith("https://") or "*" in cors_allowed_origin
                                    or cors_allowed_origin.rstrip("/") != cors_allowed_origin
                                    or any(c in cors_allowed_origin for c in " ,'\"")):
            raise ValueError("OtaStack: cors_allowed_origin must be one https:// origin, no wildcard or path")
        self.cors_allowed_origin = cors_allowed_origin
        if not cors_allowed_origin:
            # Without it the CS portal Software screens cannot call this API from a browser (T7.2-T7.5).
            Annotations.of(self).add_warning(
                "OtaStack: no cors_allowed_origin (context connectedServicesUiCallbackOrigin); "
                "the CS portal cannot call the OTA API")
        if critical_events_enabled and not msk_cluster_arn:
            raise ValueError("OtaStack: critical_events_enabled needs msk_cluster_arn")
        if msk_vpc_id or msk_security_group_id or msk_subnet_ids:
            if vpc is not None or msk_security_group is not None or vpc_subnets is not None:
                raise ValueError("OtaStack: pass either vpc/vpc_subnets/msk_security_group or the msk_*_id values")
            if not (msk_vpc_id and msk_security_group_id and msk_subnet_ids):
                raise ValueError("OtaStack: msk_vpc_id, msk_security_group_id and msk_subnet_ids go together")
            # Placement is exactly msk_subnet_ids; their AZs are deploy-time tokens (one per subnet), so synth
            # does no context lookup.
            vpc = ec2.Vpc.from_vpc_attributes(
                self, "MskVpc", vpc_id=msk_vpc_id, private_subnet_ids=list(msk_subnet_ids),
                availability_zones=[Fn.select(i, Fn.get_azs()) for i in range(len(msk_subnet_ids))])
            vpc_subnets = ec2.SubnetSelection(subnets=vpc.private_subnets)
            msk_security_group = ec2.SecurityGroup.from_security_group_id(
                self, "MskSecurityGroup", msk_security_group_id, mutable=False)
        if msk_cluster_arn and vpc is None:
            # The OTA Lambdas and Flink apps reach MSK only from inside its VPC (review G5 cycle 1).
            raise ValueError("OtaStack: msk_cluster_arn needs the MSK VPC (vpc or msk_vpc_id)")
        if msk_cluster_arn and vpc is not None and msk_security_group is None:
            raise ValueError("OtaStack: the OTA Flink apps in a VPC need msk_security_group")
        self.stage = stage
        region, account = self.region, self.account

        bucket_name = artifact_bucket_name(stage, region, account)
        if not Token.is_unresolved(bucket_name) and len(bucket_name) > S3_BUCKET_NAME_MAX:
            raise ValueError(f"OtaStack: bucket name {bucket_name!r} exceeds {S3_BUCKET_NAME_MAX} chars")

        # ------------------------------------------------------------ roles
        flink = iam.ServicePrincipal("kinesisanalytics.amazonaws.com")
        self.api_role = iam.Role(
            self, "OtaApiRole", role_name=api_role_name(stage, region),
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            description="OTA API Lambda: the only kms:Sign principal on the OTA key (S1)",
        )
        self.sync_role = iam.Role(
            self, "OtaSyncRole", role_name=sync_role_name(stage, region), assumed_by=flink,
            description="OtaSyncProcessor Flink app: the only offer publisher (S10, S12)",
        )
        self.status_role = iam.Role(
            self, "OtaStatusRole", role_name=status_role_name(stage, region), assumed_by=flink,
            description="OtaStatusProcessor Flink app (D29, S18)",
        )

        alias_name = role_alias_name(stage)
        # Built by name, not GetAtt: the alias references the car role, so a GetAtt here would cycle.
        role_alias_arn = self.format_arn(service="iot", resource="rolealias", resource_name=alias_name)
        self.car_role = iam.Role(
            self, "OtaCarRole", role_name=car_role_name(stage, region),
            assumed_by=iam.ServicePrincipal("credentials.iot.amazonaws.com").with_conditions({
                "ArnEquals": {"aws:SourceArn": role_alias_arn},
                "StringEquals": {"aws:SourceAccount": account},
            }),
            description="Assumed by cars through the IoT credential provider role alias (S2, S3)",
        )
        self.role_alias = iot.CfnRoleAlias(
            self, "OtaRoleAlias", role_alias=alias_name, role_arn=self.car_role.role_arn,
            credential_duration_seconds=3600,
        )

        # ------------------------------------------------------------ signing keys (S1, C1.2)
        # Two keys, one per kind of signature (issue 2026-12-14-ota-one-key-manifests-and-authorizations): the
        # release key signs bundle manifests and software headers (the car's and every bootloader's trust anchor,
        # D9); the authorization key signs wave authorizations only (C1.2). The car refuses a configuration where
        # they are equal (SDV R8 check), because an authorization-key holder could otherwise author installable
        # manifests. Both keys get the same policy: the default account-root Allow, the kms:Sign Deny for
        # every principal but the OTA API role, and the direct kms:CreateGrant Deny. "OtaSigningKey" keeps its
        # logical ID (RETAIN; a rename replaces).
        def _ota_signing_key(cid: str, purpose: str) -> kms.Key:
            key = kms.Key(
                self, cid,
                description=f"cms-{stage} OTA {purpose} signing key",
                key_spec=kms.KeySpec.ECC_NIST_P256,
                key_usage=kms.KeyUsage.SIGN_VERIFY,
                removal_policy=RemovalPolicy.RETAIN,
            )
            # An explicit Deny beats the default account-root kms:* Allow.
            key.add_to_resource_policy(iam.PolicyStatement(
                sid="OnlyOtaApiRoleMaySign",
                effect=iam.Effect.DENY,
                principals=[iam.AnyPrincipal()],
                actions=["kms:Sign"],
                resources=["*"],
                conditions={"ArnNotEquals": {"aws:PrincipalArn": self.api_role.role_arn}},
            ))
            # No direct grants (PO call 50a, security review p420 S1): a grant would let its grantee use or manage
            # the key outside this policy, and the long-lived operator IAM user was authorized for CreateGrant
            # through the root Allow. Nothing creates grants on these keys (list-grants empty 2026-12-18); only a
            # KMS-integrated service acting for a caller sets kms:GrantIsForAWSResource (forward access sessions),
            # and a direct call doesn't carry the key, hence IfExists: absent counts as false and is denied.
            key.add_to_resource_policy(iam.PolicyStatement(
                sid="NoDirectGrants",
                effect=iam.Effect.DENY,
                principals=[iam.AnyPrincipal()],
                actions=["kms:CreateGrant"],
                resources=["*"],
                conditions={"BoolIfExists": {"kms:GrantIsForAWSResource": "false"}},
            ))
            return key

        self.signing_key = _ota_signing_key("OtaSigningKey", "manifest and header")
        self.authorization_key = _ota_signing_key("OtaAuthorizationKey", "wave authorization")
        self.api_role.add_to_policy(iam.PolicyStatement(
            actions=["kms:Sign", "kms:GetPublicKey", "kms:DescribeKey"],
            resources=[self.signing_key.key_arn, self.authorization_key.key_arn],
        ))
        # The car's provisioning reads these (deployment/scripts/ota_car_trust_config.py): the release key's public
        # key goes into install.manifestTrustAnchorsSpkiDerBase64, the authorization key's into
        # authorizationPublicKeySpkiDerBase64.
        CfnOutput(self, "OtaSigningKeyArn", value=self.signing_key.key_arn,
                  description="OTA release key (manifests, software headers): the car's manifest trust anchor")
        CfnOutput(self, "OtaAuthorizationKeyArn", value=self.authorization_key.key_arn,
                  description="OTA wave-authorization key: the car's authorizationPublicKeySpkiDerBase64")

        # ------------------------------------------------------------ artifact bucket
        self.artifact_bucket = s3.Bucket(
            self, "OtaArtifactBucket",
            bucket_name=bucket_name,
            removal_policy=RemovalPolicy.RETAIN,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            versioned=True,
        )
        artifacts = self.artifact_bucket.arn_for_objects("ota/artifacts/*")
        assignments = self.artifact_bucket.arn_for_objects("ota/assignments/*")
        self.artifact_bucket.add_to_resource_policy(iam.PolicyStatement(
            sid="OnlyOtaApiRoleMayWrite",
            effect=iam.Effect.DENY,
            principals=[iam.AnyPrincipal()],
            actions=list(ARTIFACT_BUCKET_DENIED_WRITES),
            resources=[self.artifact_bucket.arn_for_objects("*")],
            conditions={"ArnNotEquals": {"aws:PrincipalArn": self.api_role.role_arn}},
        ))
        self.api_role.add_to_policy(iam.PolicyStatement(
            actions=["s3:PutObject", "s3:GetObject"], resources=[artifacts, assignments],
        ))
        # Without s3:ListBucket, GetObject on a missing key is 403 AccessDenied, not 404 NoSuchKey, so
        # S3Assignments._read can't tell "no wave file yet" from a denied read: the first append for a campaign
        # (the SiL bench campaign, SDV T8.5 live, 2026-12-16) failed 500. ListBucket can't be limited to a prefix
        # for this purpose (GetObject carries no s3:prefix), so it is the bucket ARN only: key names, no contents.
        self.api_role.add_to_policy(iam.PolicyStatement(
            actions=["s3:ListBucket"], resources=[self.artifact_bucket.bucket_arn],
        ))
        # D-223b: create_campaign checks a recall link against the FI recall campaign index (D-223a), one object
        # in FI's Athena results bucket (us-east-1, fleet_intelligence_analytics_stack). GetObject on that one
        # key only; the bucket also holds every FI view and Athena result.
        self.recall_index_bucket = fi_naming.results_bucket_name(stage, account)
        # Spec 2026-12-15-us-east-1-stage-owner D4: the owner Region reads the stage-root key (unchanged); another
        # Region reads the index its own FI recall refresh writes under fleet-intelligence/regions/<region>/.
        _ota_region, _ota_owner = _stage_owner.deploying_region_and_owner(self)
        self.recall_index_key = fi_naming.recall_campaign_index_key(_ota_owner, _ota_region)
        self.api_role.add_to_policy(iam.PolicyStatement(
            sid="FiRecallCampaignIndexRead",
            actions=["s3:GetObject"],
            resources=[f"arn:{Aws.PARTITION}:s3:::{self.recall_index_bucket}/{self.recall_index_key}"],
        ))
        # S2: a car reads only its own model's artifacts, nothing else.
        self.car_role.add_to_policy(iam.PolicyStatement(
            actions=["s3:GetObject"],
            resources=[self.artifact_bucket.arn_for_objects(
                "ota/artifacts/${credentials-iot:ThingTypeName}/*")],
        ))
        self.sync_role.add_to_policy(iam.PolicyStatement(actions=["s3:GetObject"], resources=[assignments]))
        # The status job reads wave assignments to decide wave membership; nothing else in the bucket.
        self.status_role.add_to_policy(iam.PolicyStatement(actions=["s3:GetObject"], resources=[assignments]))
        # Both Flink jobs treat a missing wave file as "no members" (NoSuchKeyException). Without ListBucket the
        # read is a 403 instead, and the sync job's campaign refresh aborted its whole pass at the first campaign
        # without an assignment, so no later campaign was ever offered (issue
        # 2026-12-16-ota-sync-refresh-stalls-on-missing-assignment). Bucket ARN only, as for the API role.
        for flink_role in (self.sync_role, self.status_role):
            flink_role.add_to_policy(iam.PolicyStatement(
                actions=["s3:ListBucket"], resources=[self.artifact_bucket.bucket_arn],
            ))

        # ------------------------------------------------------------ tables
        def table(cid: str, name: str, pk: str, sk: str | None = None, **extra) -> dynamodb.Table:
            return dynamodb.Table(
                self, cid, table_name=name,
                partition_key=dynamodb.Attribute(name=pk, type=dynamodb.AttributeType.STRING),
                sort_key=dynamodb.Attribute(name=sk, type=dynamodb.AttributeType.STRING) if sk else None,
                billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
                removal_policy=RemovalPolicy.RETAIN,
                point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                    point_in_time_recovery_enabled=True),
                encryption=dynamodb.TableEncryption.AWS_MANAGED,
                **extra,
            )

        def own_arn(name: str) -> str:
            # A resource policy cannot reference the table it is attached to.
            return self.format_arn(service="dynamodb", resource="table", resource_name=name)

        def write_deny(sid: str, name: str, writers: list[str]) -> iam.PolicyDocument:
            return iam.PolicyDocument(statements=[iam.PolicyStatement(
                sid=sid,
                effect=iam.Effect.DENY,
                principals=[iam.AnyPrincipal()],
                actions=list(DDB_WRITE_ACTIONS),
                resources=[own_arn(name)],
                conditions={"ArnNotEquals": {"aws:PrincipalArn": writers}},
            )])

        # Security cycle 1 W1: bundle rows carry the promotion request and targets PROD signing trusts, and
        # catalog rows the artifacts a bundle may target, so only the OTA API writes either (as D29 closes
        # the campaigns table). The reconcile Lambda only Scans them.
        catalog_name = sw_catalog_table_name(stage)
        self.sw_catalog_table = table(
            "SwCatalogTable", catalog_name, "packageId", "version",
            resource_policy=write_deny("OnlyOtaApiRoleWritesSwCatalog", catalog_name, [self.api_role.role_arn]),
        )
        bundles_name = sw_bundles_table_name(stage)
        self.sw_bundles_table = table(
            "SwBundlesTable", bundles_name, "bundleId", "version",
            resource_policy=write_deny("OnlyOtaApiRoleWritesSwBundles", bundles_name, [self.api_role.role_arn]),
        )
        campaigns_name = campaigns_table_name(stage)
        self.campaigns_table = table(
            "OtaCampaignsTable", campaigns_name, "campaignId",
            resource_policy=write_deny("OnlyOtaApiAndStatusRolesWriteCampaigns", campaigns_name,
                                       [self.api_role.role_arn, self.status_role.role_arn]),
        )
        # The late-joiner job lists RUNNING campaigns through this index instead of scanning the table.
        self.campaigns_table.add_global_secondary_index(
            index_name=CAMPAIGN_STATUS_INDEX,
            partition_key=dynamodb.Attribute(name="status", type=dynamodb.AttributeType.STRING),
            projection_type=dynamodb.ProjectionType.KEYS_ONLY,
        )
        status_name = vehicle_status_table_name(stage)
        self.vehicle_status_table = table(
            "OtaVehicleStatusTable", status_name, "vin", "campaignId",
            stream=dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,  # D20; ADP's enable_streams audit needs both images
            resource_policy=write_deny("OnlyOtaStatusRoleWritesVehicleStatus", status_name,
                                       [self.status_role.role_arn]),
        )
        self.vehicle_status_table.add_global_secondary_index(
            index_name="campaignId-index",
            partition_key=dynamodb.Attribute(name="campaignId", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="vin", type=dynamodb.AttributeType.STRING),
        )

        reads = ["dynamodb:GetItem", "dynamodb:Query", "dynamodb:BatchGetItem"]
        status_arn = self.vehicle_status_table.table_arn

        # OTA API: catalog, bundles and campaigns owner; reads per-car status.
        self.api_role.add_to_policy(iam.PolicyStatement(
            actions=reads + ["dynamodb:PutItem", "dynamodb:UpdateItem"],
            resources=[self.sw_catalog_table.table_arn, self.sw_bundles_table.table_arn,
                       self.campaigns_table.table_arn],
        ))
        self.api_role.add_to_policy(iam.PolicyStatement(
            actions=reads, resources=[status_arn, f"{status_arn}/index/*"],
        ))
        self.api_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:Query"],
            resources=[f"{self.campaigns_table.table_arn}/index/{CAMPAIGN_STATUS_INDEX}"],
        ))
        # Cohort resolution (F4a): Scan the vehicle registry (storage stack, referenced by name like the sync
        # app's GetItem) for the cohort's VINs; only the attributes the Scan names, no other action.
        self.api_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:Scan"],
            resources=[own_arn(vehicles_table_name(stage))],
            conditions={
                "ForAllValues:StringEquals": {"dynamodb:Attributes": list(API_COHORT_SCAN_ATTRIBUTES)},
                "Null": {"dynamodb:Attributes": "false"},
                "StringEqualsIfExists": {"dynamodb:Select": "SPECIFIC_ATTRIBUTES"},
            },
        ))

        # POST /sil/bench-car and the SiL campaign's registry row (issue 2026-12-16-ota-sil-bench-car-d8): SiL
        # bench VINs only (dynamodb:LeadingKeys MRBS*), exact table ARNs, no index or table wildcard. The tables
        # are AWS-managed-key encrypted, so no kms grant is needed.
        bench_keys = {"ForAllValues:StringLike": {"dynamodb:LeadingKeys": [SIL_BENCH_VIN_PATTERN]}}
        self.api_role.add_to_policy(iam.PolicyStatement(
            sid="SilBenchVehicleRegistryWrite",
            actions=["dynamodb:PutItem", "dynamodb:DeleteItem"],
            resources=[own_arn(vehicles_table_name(stage))],
            conditions=bench_keys,
        ))
        self.api_role.add_to_policy(iam.PolicyStatement(
            sid="SilBenchStateTemplatesRead",
            actions=["dynamodb:GetItem"],
            resources=[own_arn(lks_state_templates_table_name(stage))],
        ))
        self.api_role.add_to_policy(iam.PolicyStatement(
            sid="SilBenchLksVehicleState",
            actions=["dynamodb:GetItem", "dynamodb:UpdateItem"],
            resources=[own_arn(lks_vehicle_state_table_name(stage))],
            conditions=bench_keys,
        ))
        # The command row's key is a random commandId, so this statement can't be key-scoped; the MRBS* scope of this
        # path comes from the publish topic below and bench_car.require_bench_vin (review c1 S4).
        self.api_role.add_to_policy(iam.PolicyStatement(
            sid="SilBenchCommandRowWrite",
            actions=["dynamodb:PutItem"],
            resources=[own_arn(commands_table_name(stage))],
        ))
        self.api_role.add_to_policy(iam.PolicyStatement(
            sid="SilBenchCommandPublish",
            actions=["iot:Publish"],
            resources=[self.format_arn(service="iot", resource=SIL_BENCH_COMMAND_TOPIC_RESOURCE)],
        ))

        # CS portal lists (T7.2-T7.5): projected Scans of the three API-owned tables, the listed attributes only.
        for table_, attrs in ((self.sw_catalog_table, LIST_CATALOG_ATTRIBUTES),
                              (self.sw_bundles_table, LIST_BUNDLE_ATTRIBUTES),
                              (self.campaigns_table, LIST_CAMPAIGN_ATTRIBUTES)):
            self.api_role.add_to_policy(iam.PolicyStatement(
                actions=["dynamodb:Scan"],
                resources=[table_.table_arn],
                conditions={
                    "ForAllValues:StringEquals": {"dynamodb:Attributes": list(attrs)},
                    "Null": {"dynamodb:Attributes": "false"},
                    "StringEqualsIfExists": {"dynamodb:Select": "SPECIFIC_ATTRIBUTES"},
                },
            ))

        # Sync: publishes offers only (S10); reads campaigns and LKS state.
        self.sync_role.add_to_policy(iam.PolicyStatement(
            actions=["iot:Publish"],
            resources=[self.format_arn(service="iot", resource=OFFER_TOPIC_RESOURCE)],
        ))
        lks_arn = own_arn(lks_vehicle_state_table_name(stage))
        self.sync_role.add_to_policy(iam.PolicyStatement(
            actions=reads, resources=[self.campaigns_table.table_arn, lks_arn],
        ))

        # Status: UpdateItem on the campaigns row, limited to the D29 attributes.
        self.status_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:UpdateItem"],
            resources=[self.campaigns_table.table_arn],
            conditions={
                "ForAllValues:StringLike": {"dynamodb:Attributes": list(STATUS_PROCESSOR_ATTRIBUTES)},
                "Null": {"dynamodb:Attributes": "false"},
                "StringEqualsIfExists": {"dynamodb:ReturnValues": "NONE"},
            },
        ))
        self.status_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem"], resources=[self.campaigns_table.table_arn],
        ))
        self.status_role.add_to_policy(iam.PolicyStatement(
            actions=reads + ["dynamodb:PutItem", "dynamodb:UpdateItem"],
            resources=[status_arn, f"{status_arn}/index/*"],
        ))

        # ------------------------------------------------------------ ota-control (S18)
        if msk_cluster_arn:
            topic_arn = _control_topic_arn(msk_cluster_arn)
            for role in (self.api_role, self.status_role):
                role.add_to_policy(iam.PolicyStatement(
                    actions=["kafka-cluster:Connect"], resources=[msk_cluster_arn]))
                role.add_to_policy(iam.PolicyStatement(
                    actions=["kafka-cluster:WriteData", "kafka-cluster:DescribeTopic"],
                    resources=[topic_arn]))
            # The status processor's Kafka producer is idempotent (enable.idempotence, the Kafka 3.x default),
            # which MSK IAM authorizes on the cluster ARN, not the topic.
            self.status_role.add_to_policy(iam.PolicyStatement(
                actions=["kafka-cluster:WriteDataIdempotently"], resources=[msk_cluster_arn]))

        # ------------------------------------------------------------ runner identity (D31, D32)
        # The CMS user pool is UIStack's; everything OTA on it is here, so UIStack carries no OTA resource.
        # Option 2 of issue 2026-12-22-m1-importer-switch-forces-replacement (PO, 2026-12-23): the pool stays the UI
        # stack's export until M2 moves Cognito to platform-auth. The resource server's and runner client's
        # UserPoolId is create-only, and CloudFormation replaces both on any change to its expression, even to the
        # same resolved value. While imported, the export can't change under this stack.
        self.user_pool = cognito.UserPool.from_user_pool_arn(
            self, "CmsUserPool", user_pool_arn or Fn.import_value(user_pool_arn_export(stage)))
        runner_scope = cognito.ResourceServerScope(
            scope_name=OTA_RUNNER_SCOPE_NAME,
            scope_description="SDV SiL runner: /api/v1/ota/sil/* only (D26 W4)",
        )
        self.runner_resource_server = self.user_pool.add_resource_server(
            "OtaApiResourceServer", identifier=OTA_RUNNER_RESOURCE_SERVER, scopes=[runner_scope])
        self.runner_client = self.user_pool.add_client(
            "OtaSilRunnerClient",
            user_pool_client_name=runner_client_name(stage),
            generate_secret=True,
            o_auth=cognito.OAuthSettings(
                flows=cognito.OAuthFlows(client_credentials=True),
                scopes=[cognito.OAuthScope.resource_server(self.runner_resource_server, runner_scope)],
            ),
            supported_identity_providers=[cognito.UserPoolClientIdentityProvider.COGNITO],
            prevent_user_existence_errors=True,
        )
        # No user-auth flows: Cognito's default (SRP, custom, refresh) applies when the list is absent,
        # so name the one flow Cognito requires and nothing that authenticates a user.
        self.runner_client.node.default_child.explicit_auth_flows = ["ALLOW_REFRESH_TOKEN_AUTH"]
        # No grants here: the runner's role arrives with the SDV SiL runner and is granted read on this secret
        # there, never through environment variables (D26 W4).
        self.runner_secret = secretsmanager.Secret(
            self, "OtaSilRunnerClientSecret",
            secret_name=runner_secret_name(stage),
            description="SDV SiL runner client secret (client-credentials). No grants here: the runner role "
                        "arrives with the SDV runner (D26 W4).",
            secret_string_value=self.runner_client.user_pool_client_secret,
        )
        runner_client_id = self.runner_client.user_pool_client_id

        # ------------------------------------------------------------ OTA API Lambda
        telemetry_stack = f"cms-{stage}-telemetry-integration"
        if msk_bootstrap is None:
            scram = Fn.import_value(f"{telemetry_stack}-bootstrap-servers")
            msk_bootstrap = Fn.join(":9098", Fn.split(":9096", scram))
        gate_config_value = (json.dumps(gate_config, sort_keys=True) if gate_config is not None
                             else ssm.StringParameter.value_for_string_parameter(self, gate_config_parameter(stage)))

        def lambda_role_basics(role: iam.Role) -> None:
            role.add_managed_policy(iam.ManagedPolicy.from_aws_managed_policy_name(
                "service-role/AWSLambdaVPCAccessExecutionRole" if vpc is not None
                else "service-role/AWSLambdaBasicExecutionRole"))

        vpc_kwargs = {}
        if vpc is not None:
            vpc_kwargs = {"vpc": vpc, "vpc_subnets": vpc_subnets,
                          "security_groups": [msk_security_group] if msk_security_group else None}

        lambda_role_basics(self.api_role)
        # ------------------------------------------------------------ OTA event bus (ReleaseCandidatePublished)
        # Only the API role may put events here: a forged event would start an SDV SiL bench run (13c). The Deny
        # names the role by ARN (``aws:PrincipalArn`` is the role ARN for its sessions), so even an admin with
        # ``events:PutEvents`` on ``*`` is refused on this bus.
        self.event_bus = events.EventBus(self, "OtaEventBus", event_bus_name=ota_event_bus_name(stage),
                                         description="OTA API events (ReleaseCandidatePublished for the SDV SiL runner)")
        self.event_bus.add_to_resource_policy(iam.PolicyStatement(
            sid="OnlyTheOtaApiRolePuts", effect=iam.Effect.DENY, principals=[iam.AnyPrincipal()],
            actions=["events:PutEvents"], resources=[self.event_bus.event_bus_arn],
            conditions={"ArnNotEquals": {"aws:PrincipalArn": self.api_role.role_arn}}))
        self.event_bus.grant_put_events_to(self.api_role)
        self.api_role.add_to_policy(iam.PolicyStatement(
            actions=["iot:ListThingsInThingGroup"],
            resources=[self.format_arn(service="iot", resource="thinggroup", resource_name=bench_thing_group)],
        ))
        # protobuf, kafka-python-ng and the MSK IAM signer, built for the 3.12 x86-64 runtime (_ota_deps_layer).
        self.deps_layer = lambda_.LayerVersion(
            self, "OtaDepsLayer",
            code=lambda_.Code.from_asset(bundle_ota_deps_layer()),
            compatible_runtimes=[lambda_.Runtime.PYTHON_3_12],
            compatible_architectures=[lambda_.Architecture.X86_64],
            description="OTA Lambda dependencies (services/ota/requirements.txt)",
        )
        self.api_function = lambda_.Function(
            self, "OtaApiFunction",
            function_name=api_function_name(stage),
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="services.ota.api.handler",
            architecture=lambda_.Architecture.X86_64,
            layers=[self.deps_layer],
            code=lambda_.Code.from_asset(_stage_lambda_asset("api", ("ota",), API_ASSET_ROOT_FILES)),
            role=self.api_role,
            timeout=Duration.seconds(29),  # API Gateway's integration limit
            memory_size=1024,  # finalize hashes the whole artifact
            environment={
                "OTA_CATALOG_TABLE": self.sw_catalog_table.table_name,
                "OTA_BUNDLES_TABLE": self.sw_bundles_table.table_name,
                "OTA_CAMPAIGNS_TABLE": self.campaigns_table.table_name,
                "OTA_VEHICLE_STATUS_TABLE": self.vehicle_status_table.table_name,
                "OTA_VEHICLES_TABLE": vehicles_table_name(stage),
                # POST /sil/bench-car (issue 2026-12-16-ota-sil-bench-car-d8): the commands Lambda's LKS
                # state-template activation, on the same tables and lks.json settings as commands_stack.
                "OTA_LKS_STATE_TEMPLATES_TABLE": lks_state_templates_table_name(stage),
                "OTA_LKS_VEHICLE_STATE_TABLE": lks_vehicle_state_table_name(stage),
                "OTA_COMMANDS_TABLE": commands_table_name(stage),
                "OTA_LKS_SETTINGS_JSON": _lks_settings_json(),
                "OTA_SIGNING_KEY_ID": self.signing_key.key_arn,
                "OTA_AUTHORIZATION_KEY_ID": self.authorization_key.key_arn,
                "OTA_ARTIFACT_BUCKET": self.artifact_bucket.bucket_name,
                "OTA_ASSIGNMENTS_BUCKET": self.artifact_bucket.bucket_name,
                "OTA_RUNNER_CLIENT_ID": runner_client_id,
                # Security g7a c3 S1: user routes accept only the CS portal app client's ID tokens (aud).
                "OTA_USER_CLIENT_ID": user_client_id or ssm.StringParameter.value_for_string_parameter(
                    self, f"/platform/{stage}/auth/clients/cs-portal"),
                "OTA_BENCH_THING_GROUP": bench_thing_group,
                "OTA_GATE_CONFIG": gate_config_value,
                "OTA_EVENT_BUS_NAME": self.event_bus.event_bus_name,
                "OTA_CONTROL_TOPIC": CONTROL_TOPIC,
                "OTA_MSK_BOOTSTRAP": msk_bootstrap,
                "OTA_RECALL_INDEX_BUCKET": self.recall_index_bucket,
                "OTA_RECALL_INDEX_KEY": self.recall_index_key,
                "OTA_RECALL_INDEX_REGION": fi_naming.ADP_REGION,
                **({"OTA_CORS_ALLOWED_ORIGIN": cors_allowed_origin} if cors_allowed_origin else {}),
                # D34: a federated platform admin may approve their own request (False = strict two-person rule).
                "OTA_ADMIN_SELF_APPROVAL": "true" if admin_self_approval is True else "false",
                # Security g7a c1 W1: the group that holds that role (staging: a hand-managed group, not auto-assigned).
                "OTA_ADMIN_GROUP": admin_group,
            },
            **vpc_kwargs,
        )
        # ------------------------------------------------------------ OTA REST API (D32)
        self.rest_api, self.api_invoke_permission = self._add_rest_api(stage, region, account)
        api_id = self.rest_api.rest_api_id

        # ------------------------------------------------------------ critical-event forwarder
        self.ce_forwarder_function = None
        if critical_events_enabled:
            stream_arn = ssm.StringParameter.value_for_string_parameter(
                self, critical_events_stream_parameter(stage))
            fwd_role = iam.Role(
                self, "OtaCeForwarderRole", role_name=ce_forwarder_role_name(stage, region),
                assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
                description="Critical-event forwarder: critical-events stream -> MSK ota-critical-events",
            )
            lambda_role_basics(fwd_role)
            fwd_role.add_to_policy(iam.PolicyStatement(
                actions=["dynamodb:DescribeStream", "dynamodb:GetRecords", "dynamodb:GetShardIterator"],
                resources=[stream_arn]))
            fwd_role.add_to_policy(iam.PolicyStatement(
                actions=["dynamodb:ListStreams"], resources=["*"]))
            fwd_role.add_to_policy(iam.PolicyStatement(
                actions=["kafka-cluster:Connect"], resources=[msk_cluster_arn]))
            fwd_role.add_to_policy(iam.PolicyStatement(
                actions=["kafka-cluster:WriteData", "kafka-cluster:DescribeTopic"],
                resources=[_topic_arn(msk_cluster_arn, CRITICAL_EVENTS_TOPIC)]))
            self.ce_forwarder_function = lambda_.Function(
                self, "OtaCeForwarderFunction",
                function_name=ce_forwarder_function_name(stage),
                runtime=lambda_.Runtime.PYTHON_3_12,
                handler="services.ota_ce_forwarder.handler.handler",
                architecture=lambda_.Architecture.X86_64,
                layers=[self.deps_layer],
                code=lambda_.Code.from_asset(_stage_lambda_asset("ce_forwarder", ("ota", "ota_ce_forwarder"))),
                role=fwd_role,
                timeout=Duration.seconds(60),
                memory_size=256,
                environment={"OTA_CE_TOPIC": CRITICAL_EVENTS_TOPIC, "OTA_MSK_BOOTSTRAP": msk_bootstrap},
                **vpc_kwargs,
            )
            # No retry limit, bisect or on-failure destination, by design: a record that cannot be forwarded
            # blocks its shard rather than being dropped (fail closed: a critical event is never skipped). The
            # IteratorAge alarm below makes the blocked shard visible.
            self.ce_forwarder_mapping = lambda_.EventSourceMapping(
                self, "OtaCeForwarderStream",
                target=self.ce_forwarder_function,
                event_source_arn=stream_arn,
                starting_position=lambda_.StartingPosition.LATEST,
                batch_size=100,
                report_batch_item_failures=True,
            )

        # ------------------------------------------------------------ IoT rules and MSK topics
        self.sync_app = self.status_app = None
        self.control_mapping = self.late_joiner_rule = None
        self.kafka_acl_resource = None
        if msk_cluster_arn:
            self._add_control_consumer(stage, msk_cluster_arn)
            self._add_iot_rules(stage, region, msk_cluster_arn, telemetry_stack)
            self._add_topics(msk_cluster_arn)
            # The mapping polls ota-control as soon as it exists; with topic auto-create on, a poll before the
            # provisioner would leave an uncompacted ota-control (review ota-first-deploy cycle 1 W1).
            self.control_mapping.node.add_dependency(self.topics_resource)
            self._add_control_scram_deny(msk_cluster_arn, msk_bootstrap, vpc_kwargs)
            self._add_flink_apps(
                stage, msk_cluster_arn, msk_bootstrap,
                jar_bucket=flink_jar_bucket or Fn.import_value(f"cms-{stage}-flink-jar-bucket"),
                jar_key=flink_jar_key or Fn.import_value(f"cms-{stage}-flink-jar-s3-key"),
                iot_endpoint=iot_endpoint or Fn.import_value(f"cms-{stage}-fleetwise-iot-ats-endpoint"),
                vpc=vpc, vpc_subnets=vpc_subnets, msk_security_group=msk_security_group,
            )

        # ------------------------------------------------------------ audit trail and detection (T5.2d)
        self.alarm_topic = ota_detection.OtaAlarmTopic(self, "OtaAlarms", stage=stage)
        existing_trail = self.node.try_get_context(ota_detection.EXISTING_MANAGEMENT_TRAIL_CONTEXT) or None
        self.audit_trail = ota_detection.OtaAuditTrail(
            self, "OtaAuditTrail", stage=stage, region=region, account=account,
            artifact_bucket_name=bucket_name, existing_management_trail=existing_trail,
        )
        CfnOutput(self, "OtaAuditManagementEvents",
                  description="Whether cms-<stage>-ota-audit logs management events (W4)",
                  value=("included" if self.audit_trail.management_events
                         else f"data events only; management events from {existing_trail}"))
        self.detection_rules = ota_detection.add_main_region_rules(
            self, stage=stage, topic=self.alarm_topic, signing_key_arn=self.signing_key.key_arn,
            authorization_key_arn=self.authorization_key.key_arn,
            api_function_name=api_function_name(stage), api_function_arn=self.api_function.function_arn,
            api_role_arn=self.api_role.role_arn, rest_api_id=api_id,
        )
        self.halt_propagation_alarm = ota_detection.add_halt_propagation_alarm(
            self, stage=stage, topic=self.alarm_topic)
        self.health_alarms = [self.halt_propagation_alarm]
        if self.sync_app is not None:
            self.health_alarms += ota_detection.add_flink_app_alarms(
                self, cid="OtaSyncApp", app_name=ota_detection.ota_sync_app_name(stage), topic=self.alarm_topic)
            self.health_alarms += ota_detection.add_sync_app_read_alarms(
                self, app_name=ota_detection.ota_sync_app_name(stage), topic=self.alarm_topic)
            self.health_alarms.append(ota_detection.add_sync_app_stall_alarm(
                self, app_name=ota_detection.ota_sync_app_name(stage), topic=self.alarm_topic))
            self.health_alarms.append(ota_detection.add_sync_app_backstop_refused_alarm(
                self, app_name=ota_detection.ota_sync_app_name(stage), topic=self.alarm_topic))
        if self.status_app is not None:
            self.health_alarms += ota_detection.add_flink_app_alarms(
                self, cid="OtaStatusApp", app_name=status_app_name(stage), topic=self.alarm_topic)
            self.health_alarms += ota_detection.add_status_app_alarms(
                self, app_name=status_app_name(stage), topic=self.alarm_topic)
        if self.ce_forwarder_function is not None:
            self.health_alarms.append(ota_detection.add_ce_forwarder_iterator_age_alarm(
                self, function_name=ce_forwarder_function_name(stage), topic=self.alarm_topic))
        self.control_refused_alarm = None
        self.late_joiner_refused_alarm = None
        if self.control_mapping is not None:  # the MSK path: only the ota-control mapping emits ControlRefused
            self.control_refused_alarm = ota_detection.add_control_refused_alarm(
                self, function_name=api_function_name(stage), topic=self.alarm_topic)
            self.health_alarms.append(self.control_refused_alarm)
            # The late-joiner schedule is on the same path. LateJoinerRefused counts a refused campaign
            # (REMAINDER_MISMATCH: nothing added or signed) or dropped invalid registry VINs (INVALID_VIN: valid
            # VINs still joined); the ota_late_joiners_refused log line's code says which. It alarms like
            # ControlRefused (review G5 cycles 2-3).
            self.late_joiner_refused_alarm = add_late_joiner_refused_alarm(
                self, function_name=api_function_name(stage), topic=self.alarm_topic)
            self.health_alarms.append(self.late_joiner_refused_alarm)
        # Not a health alarm: a self-approval is legitimate under D34, but someone other than the approver hears of it.
        self.self_approved_alarm = add_self_approved_alarm(
            self, function_name=api_function_name(stage), topic=self.alarm_topic)
        self.alarm_topic.allow_alarms([a.alarm_arn for a in [*self.health_alarms, self.self_approved_alarm]])

        # ------------------------------------------------------------ kms:Sign reconciliation (T5.3, F4e)
        self.reconcile = OtaSignReconcile(
            self, "OtaSignReconcile", stage=stage, region=region, account=account,
            signing_key_arn=self.signing_key.key_arn, authorization_key_arn=self.authorization_key.key_arn,
            api_role_name=api_role_name(stage, region),
            api_function_name=api_function_name(stage), campaigns_table_name=campaigns_name,
            bundles_table_name=sw_bundles_table_name(stage), deps_layer_arn=self.deps_layer.layer_version_arn,
            alarm_topic_arn=self.alarm_topic.topic.topic_arn)
        self.alarm_topic.topic.add_to_resource_policy(iam.PolicyStatement(
            sid="OtaReconcileAlarmsPublish",
            principals=[iam.ServicePrincipal("cloudwatch.amazonaws.com")],
            actions=["sns:Publish"],
            resources=[self.alarm_topic.topic.topic_arn],
            conditions={"ArnEquals": {"aws:SourceArn": [
                self.format_arn(service="cloudwatch", resource="alarm", resource_name=n,
                                arn_format=ArnFormat.COLON_RESOURCE_NAME)
                for n in reconcile_alarm_names(stage)]},
                "StringEquals": {"aws:SourceAccount": account}},
        ))

        Aspects.of(self).add(BucketRetainAspect())

    def _add_rest_api(self, stage: str, region: str, account: str):
        """``cms-<stage>-ota-rest-api``: the ``/api/v1/ota`` routes, one Cognito authorizer, one invoke grant (D32).

        * User routes: the authorizer with no scopes, so API Gateway takes ID tokens only.
        * ``/sil/...`` routes: the same authorizer with ``ota-api/sil.runner``, so only an access token carrying
          that scope passes; the handler then checks ``client_id`` (``approvals.is_runner``).
        * CORS (D19 portal screens): only when ``cors_allowed_origin`` is set, an unauthenticated mock ``OPTIONS`` on
          every non-``/sil/`` leaf answering that one origin, ``DEFAULT_4XX``/``DEFAULT_5XX`` gateway responses
          carrying it (so a 401/403/429 is readable), and the handler adds it to every response. No default CORS
          on the API, so nothing else gets a preflight.
        """
        origin = self.cors_allowed_origin
        preflight_options = {
            f"{OTA_API_PATH}/{path}/OPTIONS": apigateway.MethodDeploymentOptions(
                throttling_rate_limit=OTA_PREFLIGHT_THROTTLE_RATE,
                throttling_burst_limit=OTA_PREFLIGHT_THROTTLE_BURST,
            )
            for path in (preflight_paths() if origin else ())
        }
        stage_name = rest_api_stage_name(stage)
        api = apigateway.RestApi(
            self, "OtaRestApi",
            rest_api_name=rest_api_name(stage),
            description="CMS OTA API (SDV OTA v1a): catalog, bundles, campaigns, SiL results",
            endpoint_types=[apigateway.EndpointType.REGIONAL],
            cloud_watch_role=False,  # the account's API Gateway CloudWatch role is not this stack's to set
            deploy_options=apigateway.StageOptions(
                stage_name=stage_name,
                throttling_rate_limit=OTA_API_THROTTLE_RATE,
                throttling_burst_limit=OTA_API_THROTTLE_BURST,
                method_options={
                    f"{OTA_API_PATH}/{path}/{method}": apigateway.MethodDeploymentOptions(
                        throttling_rate_limit=OTA_SAFETY_THROTTLE_RATE,
                        throttling_burst_limit=OTA_SAFETY_THROTTLE_BURST,
                    )
                    for method, path in OTA_SAFETY_ROUTES
                } | preflight_options,
            ),
        )
        authorizer = apigateway.CognitoUserPoolsAuthorizer(
            self, "OtaCognitoAuthorizer",
            cognito_user_pools=[self.user_pool],
            authorizer_name=f"cms-{stage}-ota-cognito-auth",
        )
        # same_environment=False: with a real Function, LambdaIntegration adds one lambda:InvokeFunction per
        # method (23), each scoped to the whole API. The import grants nothing, so the one permission below is the
        # only invoke path from API Gateway.
        fn = lambda_.Function.from_function_attributes(
            self, "OtaApiFunctionRef", function_arn=self.api_function.function_arn,
            same_environment=False, skip_permissions=True,
        )
        integration = apigateway.LambdaIntegration(fn, scope_permission_to_method=False, allow_test_invoke=False)
        nodes = {"": api.root.add_resource("api").add_resource("v1").add_resource("ota")}

        def node_for(path: str):
            if path not in nodes:
                parent, _, part = path.rpartition("/")
                nodes[path] = node_for(parent).add_resource(part)
            return nodes[path]

        for method, path in OTA_API_ROUTES:
            options = {}
            if path.startswith("sil/"):
                options["authorization_scopes"] = [OTA_RUNNER_SCOPE]
            node_for(path).add_method(
                method, integration,
                authorizer=authorizer,
                authorization_type=apigateway.AuthorizationType.COGNITO,
                **options,
            )
        if origin:
            for path in preflight_paths():
                node_for(path).add_cors_preflight(
                    allow_origins=[origin],
                    allow_headers=list(OTA_CORS_ALLOWED_HEADERS),
                    allow_methods=preflight_methods(path),
                    max_age=Duration.seconds(OTA_PREFLIGHT_MAX_AGE_S),
                )
            for rtype, lid in ((apigateway.ResponseType.DEFAULT_4_XX, "OtaGateway4xx"),
                               (apigateway.ResponseType.DEFAULT_5_XX, "OtaGateway5xx")):
                api.add_gateway_response(lid, type=rtype, response_headers={
                    "Access-Control-Allow-Origin": f"'{origin}'", "Vary": "'Origin'"})
        # This API, its deployed stage, OTA paths: no other API, stage or the console's test-invoke stage.
        permission = lambda_.CfnPermission(
            self, "OtaApiGatewayInvoke",
            action="lambda:InvokeFunction",
            function_name=self.api_function.function_arn,
            principal="apigateway.amazonaws.com",
            source_account=account,
            source_arn=Fn.join("", ["arn:", Aws.PARTITION, ":execute-api:", region, ":", account, ":",
                                    api.rest_api_id, f"/{stage_name}", OTA_API_SOURCE_ARN_PATH]),
        )
        CfnOutput(self, "OtaApiUrl", value=api.url_for_path(OTA_API_PATH),
                  description="OTA API base URL (D32); the SiL runner and the D19 portal screens call it")
        return api, permission

    def _add_control_consumer(self, stage: str, cluster_arn: str) -> None:
        """The OTA API function's two non-HTTP triggers, under the API role (D27: the signer set does not grow).

        * An MSK mapping on ``ota-control`` (``<campaignId>#<wave>#READY`` opens the wave, D27 W1). Starting
          position TRIM_HORIZON: on a compacted topic it replays the latest record per key, and a duplicate wake-up
          signs nothing, while LATEST would lose every READY written before the group first commits. No retry
          limit or on-failure destination: a record that cannot be processed blocks its partition (fail closed).
        * An EventBridge rule every 15 minutes with the late-joiner marker input (a rule, not a Scheduler
          schedule, so no new role: the rule invokes through a resource-based permission).
        """
        group = api_control_group_id(stage)
        self.api_role.add_to_policy(iam.PolicyStatement(
            actions=["kafka:DescribeClusterV2", "kafka:GetBootstrapBrokers"], resources=[cluster_arn]))
        # The MSK event source mapping also needs these on the function role: Lambda checks the cluster's VPC and
        # security groups when it creates the mapping. AWSLambdaVPCAccessExecutionRole has neither, and the first
        # staging create failed without them (issue 2026-12-12-ota-stack-first-deploy-rollback). Describe* has no
        # resource-level scope ("*"). https://docs.aws.amazon.com/lambda/latest/dg/with-msk-permissions.html
        self.api_role.add_to_policy(iam.PolicyStatement(
            actions=list(MSK_MAPPING_DESCRIBE_ACTIONS), resources=["*"]))
        self.api_role.add_to_policy(iam.PolicyStatement(
            actions=["kafka-cluster:ReadData", "kafka-cluster:DescribeTopic"],
            resources=[_control_topic_arn(cluster_arn)]))
        self.api_role.add_to_policy(iam.PolicyStatement(
            actions=["kafka-cluster:DescribeGroup", "kafka-cluster:AlterGroup"],
            resources=[_group_arn(cluster_arn, group)]))
        self.control_mapping = lambda_.EventSourceMapping(
            self, "OtaApiControlMapping",
            target=self.api_function,
            event_source_arn=cluster_arn,
            kafka_topic=CONTROL_TOPIC,
            kafka_consumer_group_id=group,
            starting_position=lambda_.StartingPosition.TRIM_HORIZON,
            batch_size=10,
        )
        self.control_mapping.node.add_dependency(self.api_role)
        self.late_joiner_rule = events.Rule(
            self, "OtaLateJoinerSchedule",
            rule_name=late_joiner_rule_name(stage),
            description="OTA late joiners: re-resolve RUNNING includeLateJoiners campaigns every 15 minutes",
            schedule=events.Schedule.rate(Duration.minutes(15)),
            targets=[events_targets.LambdaFunction(
                self.api_function, event=events.RuleTargetInput.from_object(LATE_JOINER_JOB_INPUT),
                retry_attempts=0)],
        )

    def _add_iot_rules(self, stage: str, region: str, cluster_arn: str, telemetry_stack: str) -> None:
        """``ota/status`` and ``ota/inventory`` -> MSK, keyed by thing name, following the FWE telemetry rule
        (VPC destination, SASL_SSL with SCRAM credentials read through ``get_secret``). IoT's Kafka action has
        no IAM SASL mechanism, so the rule role's ``WriteData`` scope is declared for the record (and for a
        later IAM-auth path) while MSK authorises these writes through the SCRAM user."""
        vpc_destination_arn = Fn.import_value(f"{telemetry_stack}-vpc-destination-arn")
        scram_bootstrap = Fn.import_value(f"{telemetry_stack}-bootstrap-servers")
        secret_arn = Fn.import_value(f"cms-{stage}-msk-iot-user-secret-arn")
        self.iot_rule_role = iam.Role(
            self, "OtaIotRuleRole", role_name=iot_rule_role_name(stage, region),
            assumed_by=iam.ServicePrincipal("iot.amazonaws.com"),
            description="OTA IoT rules: MSK SCRAM secret read and WriteData on ota-status / ota-inventory",
        )
        self.iot_rule_role.add_to_policy(iam.PolicyStatement(
            actions=["secretsmanager:GetSecretValue"], resources=[secret_arn]))
        self.iot_rule_role.add_to_policy(iam.PolicyStatement(
            actions=["kms:Decrypt"], resources=["*"],
            conditions={"StringEquals": {"kms:ViaService": f"secretsmanager.{region}.amazonaws.com"}}))
        self.iot_rule_role.add_to_policy(iam.PolicyStatement(
            actions=["kafka-cluster:Connect"], resources=[cluster_arn]))
        self.iot_rule_role.add_to_policy(iam.PolicyStatement(
            actions=["kafka-cluster:WriteData", "kafka-cluster:DescribeTopic"],
            resources=[_topic_arn(cluster_arn, t) for t in IOT_RULE_TOPICS.values()]))
        role_arn = self.iot_rule_role.role_arn
        rule_stage = stage.replace("-", "_")
        self.iot_rules = {}
        for kind, topic in IOT_RULE_TOPICS.items():
            self.iot_rules[kind] = iot.CfnTopicRule(
                self, f"Ota{kind.capitalize()}Rule",
                rule_name=f"ota_{rule_stage}_{kind}_msk_rule",
                topic_rule_payload=iot.CfnTopicRule.TopicRulePayloadProperty(
                    aws_iot_sql_version="2016-03-23",
                    # Binary protobuf payload passes through unchanged.
                    sql=f"SELECT * FROM '{CAR_TOPIC_PREFIX}/+/ota/{kind}'",
                    description=f"Route car OTA {kind} (protobuf) to MSK {topic}",
                    actions=[iot.CfnTopicRule.ActionProperty(kafka=iot.CfnTopicRule.KafkaActionProperty(
                        destination_arn=vpc_destination_arn,
                        topic=topic,
                        key=KAFKA_KEY,
                        client_properties={
                            "bootstrap.servers": scram_bootstrap,
                            "sasl.mechanism": "SCRAM-SHA-512",
                            "security.protocol": "SASL_SSL",
                            "sasl.scram.username": Fn.join("", [
                                '${get_secret("', secret_arn, '", "SecretString", "username", "', role_arn, '")}']),
                            "sasl.scram.password": Fn.join("", [
                                '${get_secret("', secret_arn, '", "SecretString", "password", "', role_arn, '")}']),
                        },
                    ))],
                ),
            )

    def _add_topics(self, cluster_arn: str) -> None:
        """Provision the OTA MSK topics at deploy and check ``ota-control`` is compacted (DescribeTopic)."""
        topic_arns = [_topic_arn(cluster_arn, name) for name, _ in OTA_TOPICS]
        fn_role = iam.Role(self, "OtaTopicProvisionerRole",
                           assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"))
        fn_role.add_managed_policy(iam.ManagedPolicy.from_aws_managed_policy_name(
            "service-role/AWSLambdaBasicExecutionRole"))
        fn_role.add_to_policy(iam.PolicyStatement(actions=["kafka-cluster:Connect"], resources=[cluster_arn]))
        fn_role.add_to_policy(iam.PolicyStatement(
            actions=["kafka-cluster:CreateTopic", "kafka-cluster:DescribeTopic",
                     "kafka-cluster:DescribeTopicDynamicConfiguration"],
            resources=topic_arns))
        fn = lambda_.Function(
            self, "OtaTopicProvisionerFunction",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="index.handler",
            code=lambda_.Code.from_inline(_TOPIC_PROVISIONER_CODE),
            role=fn_role,
            timeout=Duration.minutes(5),
        )
        provider = cr.Provider(self, "OtaTopicProvider", on_event_handler=fn)
        self.topics_resource = CustomResource(
            self, "OtaTopics", service_token=provider.service_token,
            properties={
                "ClusterArn": cluster_arn,
                "Topics": json.dumps([{"name": n, "partitions": TOPIC_PARTITIONS,
                                       "replication": TOPIC_REPLICATION, "configs": c}
                                      for n, c in OTA_TOPICS]),
            },
        )

    def _add_control_scram_deny(self, cluster_arn: str, bootstrap: str, vpc_kwargs: dict) -> None:
        """Kafka DENY ACL for the shared SCRAM user on ``ota-control`` (security cycle 1 W2): IAM Denies do not
        govern SCRAM clients. A deploy-time custom resource in the MSK VPC creates ``User:iot-user`` / ``*`` /
        ALL / DENY on TOPIC ``ota-control`` LITERAL over IAM SASL, reads it back, and removes exactly that
        binding on Delete (``services/ota_kafka_acl``). Built whenever the topics are; never without the VPC."""
        if not vpc_kwargs.get("vpc") or not vpc_kwargs.get("security_groups"):
            raise ValueError("OtaStack: the ota-control SCRAM DENY ACL needs the MSK VPC and security group")
        role = iam.Role(self, "OtaKafkaAclRole", assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
                        description="ota-control SCRAM DENY ACL provisioner (CreateAcls/DescribeAcls/DeleteAcls)")
        role.add_managed_policy(iam.ManagedPolicy.from_aws_managed_policy_name(
            "service-role/AWSLambdaVPCAccessExecutionRole"))
        role.add_to_policy(iam.PolicyStatement(
            actions=["kafka-cluster:Connect", "kafka-cluster:DescribeCluster", "kafka-cluster:AlterCluster"],
            resources=[cluster_arn]))
        fn = lambda_.Function(
            self, "OtaKafkaAclFunction",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="services.ota_kafka_acl.handler.handler",
            architecture=lambda_.Architecture.X86_64,
            layers=[self.deps_layer],
            code=lambda_.Code.from_asset(_stage_lambda_asset("kafka_acl", ("ota_kafka_acl",))),
            role=role,
            timeout=Duration.minutes(2),
            **vpc_kwargs,
        )
        provider = cr.Provider(self, "OtaKafkaAclProvider", on_event_handler=fn)
        self.kafka_acl_resource = CustomResource(
            self, "OtaControlScramDenyAcl", service_token=provider.service_token,
            resource_type="Custom::OtaKafkaAcl",
            properties={"BootstrapServers": bootstrap, "Topic": CONTROL_TOPIC},
        )
        self.kafka_acl_resource.node.add_dependency(self.topics_resource)
        # The role's policy must exist before the function runs (Connect is checked at the first request).
        self.kafka_acl_resource.node.add_dependency(role)

    def _add_flink_apps(self, stage: str, cluster_arn: str, bootstrap: str, *, jar_bucket: str, jar_key: str,
                        iot_endpoint: str, vpc: ec2.IVpc | None, vpc_subnets: ec2.SubnetSelection | None,
                        msk_security_group: ec2.ISecurityGroup | None) -> None:
        """``cms-<stage>-ota-sync`` on the sync role and ``cms-<stage>-ota-status`` on the status role (T5.2c4,
        cms-integration.md row 8a): CampaignSyncProcessor's runtime and shape, own consumer groups, checkpoints
        and snapshots on, restored from the latest snapshot. Each role gains only what its job reads."""
        jar_object = Fn.join("", ["arn:aws:s3:::", jar_bucket, "/", jar_key])
        common = {"bootstrap.servers": bootstrap, **MSK_IAM_CLIENT, "aws.region": self.region,
                  "control.topic": CONTROL_TOPIC,
                  "ota.campaigns.table": self.campaigns_table.table_name,
                  "ota.vehicle.status.table": self.vehicle_status_table.table_name}
        sync_props = {
            "PROCESSOR_TYPE": "OtaSyncProcessor",
            **common,
            "group.id": sync_group_id(stage),
            "checkin.topic": CHECKIN_TOPIC,
            "inventory.topic": INVENTORY_TOPIC,
            "ota.assignments.bucket": self.artifact_bucket.bucket_name,
            # No artifact-host parameter: each campaign row carries the manifestUrlHost its release named, and a row
            # without one admits nothing (no fallback host).
            "lks.vehicle.state.table": lks_vehicle_state_table_name(stage),
            "vehicles.table": vehicles_table_name(stage),
            "iot.endpoint": iot_endpoint,
            **SYNC_TUNING,
        }
        status_props = {
            "PROCESSOR_TYPE": "OtaStatusProcessor",
            **common,
            "group.id": status_group_id(stage),
            "status.topic": STATUS_TOPIC,
            "critical.events.topic": CRITICAL_EVENTS_TOPIC,
            "ota.assignments.bucket": self.artifact_bucket.bucket_name,
            **STATUS_TUNING,
        }

        # Sync role (OtaSyncProcessor.java): Kafka sources :100/:106/:110, campaign refresh Scan
        # OtaSyncCampaignSource.java:85, registry GetItem and per-car status Query OtaSyncVinFunction.java:277/:289.
        self.sync_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:Scan"], resources=[self.campaigns_table.table_arn]))
        self.sync_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem"],
            resources=[self.format_arn(service="dynamodb", resource="table",
                                       resource_name=vehicles_table_name(stage))]))
        status_arn = self.vehicle_status_table.table_arn
        self.sync_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:Query"], resources=[status_arn, f"{status_arn}/index/campaignId-index"]))

        self.sync_app = self._flink_app(
            "OtaSyncApp", ota_detection.ota_sync_app_name(stage), self.sync_role, sync_props,
            "OTA sync: admits cars to RUNNING campaign waves and publishes OtaOffer (S10, S12)",
            cluster_arn, SYNC_SOURCES, sync_group_id(stage), jar_bucket, jar_key, jar_object,
            vpc, vpc_subnets, msk_security_group)
        self.status_app = self._flink_app(
            "OtaStatusApp", status_app_name(stage), self.status_role, status_props,
            "OTA status: per-car OTA records, wave health and halts on ota-control (D29, S18)",
            cluster_arn, STATUS_SOURCES, status_group_id(stage), jar_bucket, jar_key, jar_object,
            vpc, vpc_subnets, msk_security_group)

    @property
    def code_pins_applied(self) -> bool:
        """Whether this stack's Flink apps are pinned (False when the stage's pins file has no OTA entry)."""
        return self._code_pins is not None

    def _flink_app(self, cid: str, name: str, role: iam.Role, props: dict, description: str, cluster_arn: str,
                   sources: dict[str, str], group_id: str, jar_bucket: str, jar_key: str, jar_object: str,
                   vpc: ec2.IVpc | None, vpc_subnets: ec2.SubnetSelection | None,
                   msk_security_group: ec2.ISecurityGroup | None) -> kinesisanalytics.CfnApplication:
        """One OTA Managed Flink app plus the read grants its Kafka sources, JAR and VPC need on ``role``."""
        role.add_to_policy(iam.PolicyStatement(actions=["kafka-cluster:Connect"], resources=[cluster_arn]))
        role.add_to_policy(iam.PolicyStatement(
            actions=["kafka-cluster:ReadData", "kafka-cluster:DescribeTopic"],
            resources=[_topic_arn(cluster_arn, t) for t in sources.values()]))
        # Offsets are committed on checkpoint (AlterGroup) and a stateless start resumes from them.
        role.add_to_policy(iam.PolicyStatement(
            actions=["kafka-cluster:DescribeGroup", "kafka-cluster:AlterGroup"],
            resources=[_group_arn(cluster_arn, f"{group_id}-{suffix}") for suffix in sources]))
        # Pinned (spec 2026-12-21-flink-code-pins): the app reads one object version of its pinned key, so the role
        # gets s3:GetObjectVersion on that key only (Managed Flink refuses a pinned version without it). Unpinned (no
        # pins file for the stage): the imported key's newest, s3:GetObject only, as before.
        code_key, code_version = flink_code_pins.location(self._code_pins, name, jar_key)
        if code_version is None:
            role.add_to_policy(iam.PolicyStatement(actions=["s3:GetObject"], resources=[jar_object]))
        else:
            role.add_to_policy(iam.PolicyStatement(
                actions=["s3:GetObject", "s3:GetObjectVersion"],
                resources=[Fn.join("", ["arn:aws:s3:::", jar_bucket, "/", code_key])]))

        vpc_configurations = None
        if vpc is not None:
            role.add_to_policy(iam.PolicyStatement(actions=list(FLINK_VPC_ACTIONS), resources=["*"]))
            vpc_configurations = [kinesisanalytics.CfnApplication.VpcConfigurationProperty(
                subnet_ids=vpc.select_subnets(**_subnet_kwargs(vpc_subnets)).subnet_ids,
                security_group_ids=[msk_security_group.security_group_id],
            )]

        app = kinesisanalytics.CfnApplication(
            self, cid,
            application_name=name,
            runtime_environment=FLINK_RUNTIME,
            service_execution_role=role.role_arn,
            application_description=description,
            # Restore from the latest snapshot on every start (row 8a finding 2); a snapshot that no longer
            # maps onto the job graph fails the start rather than dropping state.
            run_configuration=kinesisanalytics.CfnApplication.RunConfigurationProperty(
                application_restore_configuration=kinesisanalytics.CfnApplication.ApplicationRestoreConfigurationProperty(
                    application_restore_type="RESTORE_FROM_LATEST_SNAPSHOT",
                ),
                flink_run_configuration=kinesisanalytics.CfnApplication.FlinkRunConfigurationProperty(
                    allow_non_restored_state=False,
                ),
            ),
            # Typed properties: CDK's jsii layer silently drops PascalCase dict keys here (fwe_telemetry_stack.py).
            application_configuration=kinesisanalytics.CfnApplication.ApplicationConfigurationProperty(
                application_code_configuration=kinesisanalytics.CfnApplication.ApplicationCodeConfigurationProperty(
                    code_content=kinesisanalytics.CfnApplication.CodeContentProperty(
                        s3_content_location=kinesisanalytics.CfnApplication.S3ContentLocationProperty(
                            bucket_arn=Fn.join("", ["arn:aws:s3:::", jar_bucket]),
                            file_key=code_key,
                            object_version=code_version,
                        ),
                    ),
                    code_content_type="ZIPFILE",
                ),
                application_snapshot_configuration=kinesisanalytics.CfnApplication.ApplicationSnapshotConfigurationProperty(
                    snapshots_enabled=True,
                ),
                flink_application_configuration=kinesisanalytics.CfnApplication.FlinkApplicationConfigurationProperty(
                    checkpoint_configuration=kinesisanalytics.CfnApplication.CheckpointConfigurationProperty(
                        configuration_type="CUSTOM",
                        checkpointing_enabled=True,
                        checkpoint_interval=60000,
                        min_pause_between_checkpoints=5000,
                    ),
                    parallelism_configuration=kinesisanalytics.CfnApplication.ParallelismConfigurationProperty(
                        configuration_type="CUSTOM",
                        parallelism=1,
                        parallelism_per_kpu=1,
                        auto_scaling_enabled=False,
                    ),
                ),
                environment_properties=kinesisanalytics.CfnApplication.EnvironmentPropertiesProperty(
                    property_groups=[kinesisanalytics.CfnApplication.PropertyGroupProperty(
                        property_group_id=FLINK_PROPERTY_GROUP,
                        property_map=dict(props),
                    )],
                ),
                vpc_configurations=vpc_configurations,
            ),
        )
        # The role's policy must exist before Managed Flink validates the role at create.
        app.node.add_dependency(role)

        # CloudWatch logging (prompt 451): before, the OTA apps had no logging option, so job errors were only
        # visible as metrics. The role may write to this app's group only, without Create actions (CDK creates
        # the group and stream); the CE engine's CeLogs shape, which logs on staging.
        log_group = logs.LogGroup(
            self, f"{cid}LogGroup", log_group_name=flink_log_group_name(name),
            retention=FLINK_LOG_RETENTION, removal_policy=RemovalPolicy.DESTROY)
        log_stream = logs.LogStream(
            self, f"{cid}LogStream", log_group=log_group, log_stream_name=FLINK_LOG_STREAM,
            removal_policy=RemovalPolicy.DESTROY)
        role.add_to_policy(iam.PolicyStatement(
            actions=["logs:PutLogEvents", "logs:DescribeLogStreams", "logs:DescribeLogGroups"],
            resources=[log_group.log_group_arn]))
        logging_option = kinesisanalytics.CfnApplicationCloudWatchLoggingOption(
            self, f"{cid}Logging",
            application_name=app.ref,
            cloud_watch_logging_option=kinesisanalytics.CfnApplicationCloudWatchLoggingOption.CloudWatchLoggingOptionProperty(
                log_stream_arn=self.format_arn(
                    service="logs", resource="log-group",
                    resource_name=f"{flink_log_group_name(name)}:log-stream:{FLINK_LOG_STREAM}",
                    arn_format=ArnFormat.COLON_RESOURCE_NAME)))
        # The option names the stream, and the app writes to it as soon as it is added: wait for both the
        # stream and the role's log statement.
        logging_option.node.add_dependency(log_stream)
        logging_option.node.add_dependency(role)
        return app


def _subnet_kwargs(selection: ec2.SubnetSelection | None) -> dict:
    """``IVpc.select_subnets`` keyword arguments from an optional ``SubnetSelection``."""
    if selection is None:
        return {}
    return {k: v for k, v in {
        "availability_zones": selection.availability_zones, "one_per_az": selection.one_per_az,
        "subnet_filters": selection.subnet_filters, "subnet_group_name": selection.subnet_group_name,
        "subnets": selection.subnets, "subnet_type": selection.subnet_type,
    }.items() if v is not None}


def _group_arn(cluster_arn: str, group: str) -> str:
    """MSK consumer-group ARN from a cluster ARN (``...:cluster/<name>/<uuid>`` -> ``...:group/<name>/<uuid>/<g>``)."""
    if Token.is_unresolved(cluster_arn):
        return Fn.join("", [Fn.join(":group/", Fn.split(":cluster/", cluster_arn)), f"/{group}"])
    if ":cluster/" not in cluster_arn:
        raise ValueError(f"OtaStack: not an MSK cluster ARN: {cluster_arn!r}")
    return cluster_arn.replace(":cluster/", ":group/", 1) + f"/{group}"


def _topic_arn(cluster_arn: str, topic: str) -> str:
    """MSK topic ARN from a cluster ARN (``...:cluster/<name>/<uuid>`` -> ``...:topic/<name>/<uuid>/<topic>``)."""
    if Token.is_unresolved(cluster_arn):
        return Fn.join("", [Fn.join(":topic/", Fn.split(":cluster/", cluster_arn)), f"/{topic}"])
    if ":cluster/" not in cluster_arn:
        raise ValueError(f"OtaStack: not an MSK cluster ARN: {cluster_arn!r}")
    return cluster_arn.replace(":cluster/", ":topic/", 1) + f"/{topic}"


def _control_topic_arn(cluster_arn: str) -> str:
    """``ota-control`` topic ARN from an MSK cluster ARN (``...:cluster/<name>/<uuid>``)."""
    return _topic_arn(cluster_arn, CONTROL_TOPIC)


class OtaSignReconcile(NestedStack):
    """The ``kms:Sign`` reconciliation job (T5.3; D26 W1, D27 W4, D28), as a nested stack of OtaStack.

    Its own function and role, not the OTA API's: the API role gains no CloudTrail read, and this role holds no
    ``kms:Sign``, no MSK write and no table write. It may only ``cloudtrail:LookupEvents`` (the action has no
    resource type), ``dynamodb:Scan`` the campaigns and bundles tables projected to the match-list attributes, and
    ``logs:FilterLogEvents`` on the OTA API's log group. An EventBridge rule runs it every 15 minutes; alarms on
    ``CMS/Ota UnmatchedSign`` (missing data breaches: a job that stopped running alarms) and ``ReconcileFailed``
    go to the OTA alarm topic. Nested so OtaStack's own template keeps one scheduled rule and its alarm set."""

    def __init__(self, scope: Construct, cid: str, *, stage: str, region: str, account: str,
                 signing_key_arn: str, authorization_key_arn: str, api_role_name: str, api_function_name: str,
                 campaigns_table_name: str, bundles_table_name: str, deps_layer_arn: str,
                 alarm_topic_arn: str) -> None:
        super().__init__(scope, cid, description=f"cms-{stage} OTA kms:Sign reconciliation")
        fn_name = reconcile_function_name(stage)
        self.role = iam.Role(
            self, "Role", role_name=reconcile_role_name(stage, region),
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            description="OTA kms:Sign reconciliation: CloudTrail, projected Scan and API log reads only",
            managed_policies=[iam.ManagedPolicy.from_aws_managed_policy_name(
                "service-role/AWSLambdaBasicExecutionRole")],
        )
        self.role.add_to_policy(iam.PolicyStatement(actions=["cloudtrail:LookupEvents"], resources=["*"]))

        def table_arn(name: str) -> str:
            return self.format_arn(service="dynamodb", resource="table", resource_name=name)

        for name, attrs in ((campaigns_table_name, RECONCILE_CAMPAIGN_ATTRIBUTES),
                            (bundles_table_name, RECONCILE_BUNDLE_ATTRIBUTES)):
            self.role.add_to_policy(iam.PolicyStatement(
                actions=["dynamodb:Scan"], resources=[table_arn(name)],
                conditions={"ForAllValues:StringLike": {"dynamodb:Attributes": list(attrs)},
                            "Null": {"dynamodb:Attributes": "false"},
                            "StringEqualsIfExists": {"dynamodb:Select": "SPECIFIC_ATTRIBUTES"}},
            ))
        api_log_group = f"/aws/lambda/{api_function_name}"
        self.role.add_to_policy(iam.PolicyStatement(
            actions=["logs:FilterLogEvents"],
            resources=[self.format_arn(service="logs", resource="log-group", resource_name=f"{api_log_group}:*",
                                       arn_format=ArnFormat.COLON_RESOURCE_NAME)],
        ))
        self.function = lambda_.Function(
            self, "Function",
            function_name=fn_name,
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="services.ota.reconcile.handler",
            architecture=lambda_.Architecture.X86_64,
            layers=[lambda_.LayerVersion.from_layer_version_arn(self, "DepsLayer", deps_layer_arn)],
            code=lambda_.Code.from_asset(_stage_lambda_asset("reconcile", ("ota",))),
            role=self.role,
            timeout=Duration.minutes(5),
            memory_size=512,
            reserved_concurrent_executions=1,
            environment={
                "OTA_SIGNING_KEY_ARN": signing_key_arn,
                "OTA_AUTHORIZATION_KEY_ARN": authorization_key_arn,
                "OTA_API_ROLE_NAME": api_role_name,
                "OTA_API_FUNCTION_NAME": api_function_name,
                "OTA_API_LOG_GROUP": api_log_group,
                "OTA_CAMPAIGNS_TABLE": campaigns_table_name,
                "OTA_BUNDLES_TABLE": bundles_table_name,
            },
        )
        self.rule = events.Rule(
            self, "Schedule", rule_name=reconcile_rule_name(stage),
            description="OTA kms:Sign reconciliation of the lagged 15-minute CloudTrail bucket (T5.3)",
            schedule=events.Schedule.rate(Duration.minutes(15)),
            targets=[events_targets.LambdaFunction(self.function, retry_attempts=2)],
        )
        topic = sns.Topic.from_topic_arn(self, "AlarmTopic", alarm_topic_arn)
        unmatched_name, failed_name = reconcile_alarm_names(stage)
        self.alarms = []
        for alarm_cid, name, metric, missing, desc in (
                ("UnmatchedSignAlarm", unmatched_name, RECONCILE_UNMATCHED_METRIC,
                 cloudwatch.TreatMissingData.BREACHING,
                 "A kms:Sign on an OTA signing key matched no match-list row or was not the OTA API session (or the "
                 "reconciliation job stopped reporting)"),
                ("ReconcileFailedAlarm", failed_name, RECONCILE_FAILED_METRIC,
                 cloudwatch.TreatMissingData.NOT_BREACHING,
                 "The OTA kms:Sign reconciliation job could not read CloudTrail, a table or the API log group")):
            alarm = cloudwatch.Alarm(
                self, alarm_cid, alarm_name=name, alarm_description=desc,
                metric=cloudwatch.Metric(namespace=RECONCILE_METRIC_NAMESPACE, metric_name=metric,
                                         statistic="Sum", period=Duration.minutes(30)),
                threshold=0, evaluation_periods=1, datapoints_to_alarm=1,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD, treat_missing_data=missing)
            alarm.add_alarm_action(cw_actions.SnsAction(topic))
            self.alarms.append(alarm)
