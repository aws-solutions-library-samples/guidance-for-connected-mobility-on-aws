# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""FWE sample lake: retention Glue job and alarms construct — task T3.1 / fix F6.2.

Creates, inside the FWE lake stack:
  - IAM role ``cms-{stage}-fwe-lake-retention-{region}`` for the Glue job,
    scoped to the three Iceberg tables plus the selftest table (T3.2).
    No ``AWSGlueServiceRole`` managed policy (review G3-C1 W4); explicit
    CloudWatch Logs permissions on /aws-glue/jobs/* instead.
  - Glue 5.1 Spark job ``cms-{stage}-fwe-lake-retention`` (2 × G.1X,
    ``--datalake-formats iceberg``), script uploaded as a CDK S3 asset.
  - EventBridge Scheduler schedule ``cms-{stage}-fwe-lake-retention-daily``
    (review G3-C1 W1: replaces Glue trigger; ``State`` updates in place unlike
    ``StartOnCreation``).  ``ENABLED`` when CDK context key
    ``fwe_lake_retention_enabled`` is ``"true"``; otherwise ``DISABLED``.
  - IAM role for the EventBridge Scheduler, granting ``glue:StartJobRun``
    on the retention job only.
  - EventBridge rule matching FAILED / TIMEOUT / ERROR Glue job state changes.
  - CloudWatch alarm on the EventBridge rule's ``AWS/Events:MatchedEvents``
    metric (fires immediately on the first failed run).
  - CloudWatch alarm on the job's own ``RunSucceeded`` metric with
    ``treat_missing_data=BREACHING`` (fires after two missed daily windows).
    AlarmActions gated on the same ``retention_enabled`` flag so the alarm
    does not fire for the disabled-schedule window (deploy step 1; review
    G3-C1 Suggestion).
  - SNS topic ``cms-{stage}-fwe-lake-alarms`` encrypted with its **own** KMS
    key (the alarm key; review G3-C1 C1 — sharing the lake data key caused a
    CloudFormation cycle).
  - Email subscription (CDK context key ``fwe_lake_alarm_email``); synth fails
    when the email context key is absent.
  - Alarm key grants ``cloudwatch.amazonaws.com`` the
    ``kms:GenerateDataKey*`` and ``kms:Decrypt`` actions needed for SSE-KMS
    on encrypted SNS topics (review G3-C1 C3; the previous ``sns.amazonaws.com``
    principal was wrong — CloudWatch is the KMS caller, not SNS).

No-cycle proof (Critical 1 fix):
  AlarmKey's key-policy statement for CloudWatch uses
  ``stack.format_arn(service="cloudwatch", ...)`` for the two alarm ARNs.
  ``format_arn`` produces an ``Fn::Join`` over pseudo-parameters only
  (``AWS::Partition``, ``AWS::Region``, ``AWS::AccountId``) — no resource
  ``Ref`` / ``GetAtt``, so CloudFormation sees no dependency from AlarmKey
  to the alarm resources.  The dependency chain is:
    AlarmTopic → AlarmKey  (KmsMasterKeyId: GetAtt AlarmKey.Arn)
    Alarms → AlarmTopic    (AlarmActions: GetAtt AlarmTopic.TopicArn)
    AlarmKey → (nothing)   (only Fn::Join of pseudo-params)
  Cycle-detection test: test_no_cloudformation_cycle in test_fwe_lake_retention.py.

Region-namespace discipline (cross-region-namespace.md):
  IAM role ``cms-{stage}-fwe-lake-retention-{region}``:
    At the longest AWS commercial region name (``ap-northeast-1``, 14 chars):
    ``cms-staging-fwe-lake-retention-ap-northeast-1`` = 46 chars  (≤ 64 ✓)
  Scheduler role ``cms-{stage}-fwe-lake-retention-sched-{region}``:
    ``cms-staging-fwe-lake-retention-sched-ap-northeast-1`` = 51 chars  (≤ 64 ✓)

Wiring: instantiated in T3.3 (``fwe_lake_stack.py``) alongside ``FweLakeTables``.
Context keys T3.3 must pass (via ``cdk.context.json`` or ``-c`` flags):
  - ``fwe_lake_retention_enabled``: ``"true"`` → schedule ENABLED, alarm actions live.
  - ``fwe_lake_alarm_email``: email address for the SNS subscription; synth
    fails when absent (the lake stack is only deployed when opted-in, so this
    is always required when the lake is enabled).
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from aws_cdk import (
    ArnFormat,
    Duration,
    RemovalPolicy,
    Stack,
    aws_cloudwatch as cw,
    aws_cloudwatch_actions as cw_actions,
    aws_events as events,
    aws_events_targets as events_targets,
    aws_glue as glue,
    aws_iam as iam,
    aws_kms as kms,
    aws_s3 as s3,
    aws_s3_assets as s3_assets,
    aws_scheduler as scheduler,
    aws_sns as sns,
    aws_sns_subscriptions as subs,
)
from constructs import Construct

# ---------------------------------------------------------------------------
# Paths
# ---------------------------------------------------------------------------

_HERE = Path(__file__).resolve()          # deployment/stacks/fwe_lake_retention.py
_REPO_ROOT = _HERE.parent.parent.parent   # cms-{wt}/
_SCRIPT_PATH = (
    _REPO_ROOT / "services" / "fwe_lake" / "retention" / "retention_job.py"
)

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

#: Glue job state changes treated as failures for the EventBridge alarm.
_FAILED_STATES: list[str] = ["FAILED", "TIMEOUT", "ERROR"]

#: Glue 5.1 version string.
_GLUE_VERSION = "5.1"

#: 2 × G.1X workers (matches spec D5 "2 × G.1X").
_WORKER_TYPE = "G.1X"
_NUM_WORKERS = 2

#: Daily cron schedule for the retention schedule (2:00 AM UTC).
_DAILY_CRON = "cron(0 2 * * ? *)"

#: Evaluation period for the missing-run alarm (26 h gives scheduling jitter).
_MISSING_RUN_PERIOD_H = 26

#: Days to keep the missing-run metric window; 2 periods before breaching.
_MISSING_RUN_EVAL_PERIODS = 2


# ---------------------------------------------------------------------------
# Naming helpers
# ---------------------------------------------------------------------------


def _job_name(stage: str) -> str:
    return f"cms-{stage}-fwe-lake-retention"


def _schedule_name(stage: str) -> str:
    return f"cms-{stage}-fwe-lake-retention-daily"


def _role_name(stage: str, region: str) -> str:
    """IAM role name for the Glue job, region-suffixed per cross-region-namespace doctrine.

    At the longest current AWS commercial region name (``ap-northeast-1``, 14 chars):
    ``cms-staging-fwe-lake-retention-ap-northeast-1`` = 46 chars  (≤ 64 ✓)
    """
    return f"cms-{stage}-fwe-lake-retention-{region}"


def _scheduler_role_name(stage: str, region: str) -> str:
    """IAM role name for the EventBridge Scheduler, region-suffixed.

    At the longest current AWS commercial region name (``ap-northeast-1``, 14 chars):
    ``cms-staging-fwe-lake-retention-sched-ap-northeast-1`` = 51 chars  (≤ 64 ✓)
    """
    return f"cms-{stage}-fwe-lake-retention-sched-{region}"


def _topic_name(stage: str) -> str:
    return f"cms-{stage}-fwe-lake-alarms"


def _failed_runs_alarm_name(stage: str) -> str:
    """Return the CloudWatch alarm name for the failed-runs alarm.

    Built once here and used for both the alarm's AlarmName and the KMS key
    policy's aws:SourceArn so the two never drift (mutant ALARM-ARN-DRIFT).
    """
    return f"cms-{stage}-fwe-lake-retention-failed-runs"


def _missing_run_alarm_name(stage: str) -> str:
    """Return the CloudWatch alarm name for the missing-run alarm.

    Built once here and used for both the alarm's AlarmName and the KMS key
    policy's aws:SourceArn so the two never drift (mutant ALARM-ARN-DRIFT).
    """
    return f"cms-{stage}-fwe-lake-retention-missing-run"


def _metric_namespace(stage: str) -> str:
    return f"cms/{stage}/fwe-lake/retention"


# ---------------------------------------------------------------------------
# Construct
# ---------------------------------------------------------------------------


class FweLakeRetention(Construct):
    """Retention Glue job, daily EventBridge Scheduler schedule, and alarms.

    Parameters
    ----------
    scope:
        Parent construct (the ``FweLakeStack``).
    id:
        CDK construct ID.
    stage:
        Deployment stage string (e.g. ``"staging"``).
    bucket:
        The FWE lake S3 bucket (from ``FweLakeStack``).
    key:
        The FWE lake KMS data key (from ``FweLakeStack``).
    database_name:
        Glue database name, e.g. ``cms_staging_fwe_lake``.
    settings:
        Parsed ``fwe_lake.yaml`` dict (for ``retention_days``).
    """

    def __init__(
        self,
        scope: Construct,
        id: str,
        *,
        stage: str,
        bucket: s3.IBucket,
        key: kms.Key,
        database_name: str,
        settings: dict[str, Any],
        **kwargs,
    ) -> None:
        super().__init__(scope, id, **kwargs)

        stack = Stack.of(self)
        namespace = _metric_namespace(stage)
        job_name = _job_name(stage)
        retention_days: int = int(settings.get("retention_days", 730))
        # Synth-time guard: fwe_lake.yaml retention_days must be >= 30, the same
        # floor the job enforces at run time.  Prevents an accidentally low config
        # value from being baked into DefaultArguments.
        _RETENTION_FLOOR = 30  # Must equal _LIVE_TABLE_MIN_RETENTION_DAYS in retention_job.py
        if retention_days < _RETENTION_FLOOR:
            raise ValueError(
                f"fwe_lake.yaml retention_days must be >= {_RETENTION_FLOOR} "
                f"(got {retention_days}).  This floor matches the job's "
                "--retention-days floor in _validate_table_selection."
            )

        # ── Context keys ──────────────────────────────────────────────────
        alarm_email: str | None = self.node.try_get_context("fwe_lake_alarm_email")
        if not alarm_email:
            raise ValueError(
                "CDK context key 'fwe_lake_alarm_email' is required when the FWE lake "
                "is enabled.  Pass it via -c fwe_lake_alarm_email=ops@example.com or "
                "in deployment/cdk.context.json."
            )

        retention_enabled_ctx = self.node.try_get_context("fwe_lake_retention_enabled")
        retention_enabled: bool = str(retention_enabled_ctx).lower() in ("true", "1", "yes") \
            if retention_enabled_ctx is not None else False

        # ── Script asset ──────────────────────────────────────────────────
        script_asset = s3_assets.Asset(
            self,
            "RetentionScript",
            path=str(_SCRIPT_PATH),
        )

        # ── Glue job role ─────────────────────────────────────────────────
        # No AWSGlueServiceRole (review G3-C1 W4): that managed policy grants
        # glue:*, s3:ListBucket, cloudwatch:PutMetricData on "*", defeating
        # the namespace condition and the prefix-scoped ListBucket.
        # Replaced with explicit CloudWatch Logs on /aws-glue/jobs/* (Glue 5
        # writes to /aws-glue/jobs/error and /aws-glue/jobs/output) and
        # PutMetricData scoped to the job namespace and "Glue" (--enable-metrics).
        job_role = iam.Role(
            self,
            "RetentionJobRole",
            role_name=_role_name(stage, stack.region),
            assumed_by=iam.ServicePrincipal("glue.amazonaws.com"),
            description=(
                f"CMS {stage} FWE lake retention Glue job role "
                "(spec 2026-12-01-fwe-every-sample-stored T3.1)"
            ),
        )

        # Grant the role access to the script asset bucket/key.
        script_asset.grant_read(job_role)

        # CloudWatch Logs: Glue 5 writes to /aws-glue/jobs/error and /output.
        # Explicit grants replace AWSGlueServiceRole's wide log permission.
        job_role.add_to_policy(
            iam.PolicyStatement(
                sid="GlueJobLogs",
                effect=iam.Effect.ALLOW,
                actions=[
                    "logs:CreateLogGroup",
                    "logs:CreateLogStream",
                    "logs:PutLogEvents",
                ],
                resources=[
                    stack.format_arn(
                        service="logs",
                        resource="log-group",
                        resource_name="/aws-glue/jobs/*",
                        arn_format=ArnFormat.COLON_RESOURCE_NAME,
                    )
                ],
            )
        )

        # S3: read/write on the three Iceberg table prefixes plus selftest/
        # (selftest/ is the scratch table used by T3.2 live checks).
        # Spec § C: "Glue and S3 on the three tables… and nothing else."
        _TABLE_PREFIXES = [
            "signal_samples",
            "location_samples",
            "errors",
            "selftest",
            "active_dtc_snapshots",
        ]
        job_role.add_to_policy(
            iam.PolicyStatement(
                sid="LakeTableObjectAccess",
                effect=iam.Effect.ALLOW,
                actions=["s3:GetObject", "s3:PutObject", "s3:DeleteObject"],
                resources=[
                    f"{bucket.bucket_arn}/{prefix}/*"
                    for prefix in _TABLE_PREFIXES
                ],
            )
        )
        job_role.add_to_policy(
            iam.PolicyStatement(
                sid="LakeTableListBucket",
                effect=iam.Effect.ALLOW,
                actions=["s3:ListBucket"],
                resources=[bucket.bucket_arn],
                conditions={
                    "StringLike": {
                        "s3:prefix": [
                            f"{prefix}/*" for prefix in _TABLE_PREFIXES
                        ]
                        + list(_TABLE_PREFIXES),
                    }
                },
            )
        )

        # Glue data-plane: access to the catalog, the lake database, and
        # exactly the four named tables (three live tables + selftest).
        _LIVE_TABLES = ["signal_samples", "location_samples", "sample_errors", "active_dtc_snapshots"]
        _ALL_TABLES = _LIVE_TABLES + ["selftest_retention"]
        job_role.add_to_policy(
            iam.PolicyStatement(
                sid="GlueCatalogAccess",
                effect=iam.Effect.ALLOW,
                actions=[
                    "glue:GetDatabase",
                    "glue:GetTable",
                    "glue:GetTables",
                    "glue:UpdateTable",
                ],
                resources=(
                    [
                        f"arn:{stack.partition}:glue:{stack.region}:{stack.account}:catalog",
                        f"arn:{stack.partition}:glue:{stack.region}:{stack.account}:database/{database_name}",
                    ]
                    + [
                        f"arn:{stack.partition}:glue:{stack.region}:{stack.account}:table/{database_name}/{t}"
                        for t in _ALL_TABLES
                    ]
                ),
            )
        )

        # KMS on the lake data key: S3 SSE-KMS reads (Decrypt) and writes of new
        # metadata and data files (GenerateDataKey). Spec § C: nothing else, so not
        # grant_encrypt_decrypt(), which adds kms:Encrypt and kms:ReEncrypt*.
        job_role.add_to_policy(
            iam.PolicyStatement(
                sid="LakeKeyAccess",
                actions=["kms:Decrypt", "kms:GenerateDataKey"],
                resources=[key.key_arn],
            )
        )

        # CloudWatch: PutMetricData scoped by namespace condition.
        # Two namespaces: the job's own (cms/{stage}/fwe-lake/retention) and
        # "Glue" (emitted by --enable-metrics for Glue-platform metrics).
        job_role.add_to_policy(
            iam.PolicyStatement(
                sid="CloudWatchMetrics",
                effect=iam.Effect.ALLOW,
                actions=["cloudwatch:PutMetricData"],
                resources=["*"],  # PutMetricData has no resource-level scope
                conditions={"StringEquals": {"cloudwatch:namespace": [namespace, "Glue"]}},
            )
        )

        # ── Glue job ──────────────────────────────────────────────────────
        self.job = glue.CfnJob(
            self,
            "RetentionJob",
            name=job_name,
            description=(
                f"Daily partition-aligned retention delete for the CMS {stage} FWE sample lake. "
                f"Removes day(sample_time) and day(received_time) partitions older than "
                f"{retention_days} days.  Engine: Glue {_GLUE_VERSION} Iceberg Spark SQL DELETE. "
                f"spec 2026-12-01-fwe-every-sample-stored T3.1."
            ),
            role=job_role.role_arn,
            glue_version=_GLUE_VERSION,
            worker_type=_WORKER_TYPE,
            number_of_workers=_NUM_WORKERS,
            command=glue.CfnJob.JobCommandProperty(
                name="glueetl",
                python_version="3",
                script_location=script_asset.s3_object_url,
            ),
            default_arguments={
                "--datalake-formats": "iceberg",
                "--enable-metrics": "true",
                # --enable-continuous-cloudwatch-log removed: deprecated in Glue 5.0
                # (review G3-C1 Suggestion; migrating-version-50.html).
                "--job-language": "python",
                "--stage": stage,
                "--lake-bucket": bucket.bucket_name,
                "--database": database_name,
                "--retention-days": str(retention_days),
                "--metric-namespace": namespace,
            },
            # Cap each run to 60 minutes; a daily delete of 2 years of partitions
            # across 3 tables should finish in seconds for a metadata-only delete.
            timeout=60,
            execution_property=glue.CfnJob.ExecutionPropertyProperty(
                max_concurrent_runs=1,  # never overlap the daily schedule
            ),
        )

        # ── Alarm key (separate from the data key) ────────────────────────
        # Review G3-C1 Critical 1: sharing the lake data key caused a CloudFormation
        # cycle (key policy ↔ topic ARN).  Review G3-C1 Critical 3: CloudWatch is
        # the KMS caller (not SNS), so the principal must be cloudwatch.amazonaws.com.
        #
        # Alarm ARNs are computed with format_arn() (Fn::Join of pseudo-params only;
        # no resource Ref/GetAtt → no cycle).  See module docstring for the proof.
        failed_runs_alarm_arn = stack.format_arn(
            service="cloudwatch",
            resource="alarm",
            resource_name=_failed_runs_alarm_name(stage),
            arn_format=ArnFormat.COLON_RESOURCE_NAME,
        )
        missing_run_alarm_arn = stack.format_arn(
            service="cloudwatch",
            resource="alarm",
            resource_name=_missing_run_alarm_name(stage),
            arn_format=ArnFormat.COLON_RESOURCE_NAME,
        )

        self.alarm_key = kms.Key(
            self,
            "AlarmKey",
            description=(
                f"CMS {stage} FWE lake alarm topic encryption key "
                "(spec 2026-12-01-fwe-every-sample-stored F6.2)"
            ),
            enable_key_rotation=True,
            removal_policy=RemovalPolicy.RETAIN,
        )
        # Grant cloudwatch.amazonaws.com the key access it needs to publish to the
        # encrypted alarm topic.  Source ARNs are the two alarm ARNs (static Fn::Join,
        # no CloudFormation dependency).
        # Reference: https://docs.aws.amazon.com/sns/latest/dg/sns-key-management.html
        # "Enable compatibility between event sources from AWS services and encrypted topics"
        self.alarm_key.add_to_resource_policy(
            iam.PolicyStatement(
                sid="AllowCloudWatchAlarmsToUseKey",
                effect=iam.Effect.ALLOW,
                principals=[iam.ServicePrincipal("cloudwatch.amazonaws.com")],
                actions=["kms:GenerateDataKey*", "kms:Decrypt"],
                resources=["*"],  # key-policy resource = the key itself
                conditions={
                    "StringEquals": {
                        "aws:SourceAccount": stack.account,
                    },
                    "ArnLike": {
                        "aws:SourceArn": [failed_runs_alarm_arn, missing_run_alarm_arn],
                    },
                },
            )
        )
        # Note: CDK auto-adds an events.amazonaws.com statement to self.alarm_key's
        # resource policy when self.failed_rule targets self.alarm_topic (below).
        # EventBridge does not support condition keys on this grant.

        # ── SNS alarm topic ───────────────────────────────────────────────
        # Encrypted with the alarm key (not the lake data key).
        self.alarm_topic = sns.Topic(
            self,
            "AlarmTopic",
            topic_name=_topic_name(stage),
            display_name=f"CMS {stage} FWE lake alarms",
            master_key=self.alarm_key,
        )
        self.alarm_topic.add_subscription(subs.EmailSubscription(alarm_email))

        # Topic resource policy: deny non-TLS publishes.
        # EventBridge and CloudWatch sns:Publish grants are added automatically
        # (EventBridge: add_target below; CloudWatch: add_to_resource_policy below).
        self.alarm_topic.add_to_resource_policy(
            iam.PolicyStatement(
                sid="DenyNonTlsPublish",
                effect=iam.Effect.DENY,
                principals=[iam.AnyPrincipal()],
                actions=["sns:Publish"],
                resources=[self.alarm_topic.topic_arn],
                conditions={"Bool": {"aws:SecureTransport": "false"}},
            )
        )

        # ── EventBridge Scheduler schedule ────────────────────────────────
        # Review G3-C1 Warning 1: replaces the Glue CfnTrigger.  StartOnCreation
        # on a Glue trigger only acts at resource creation; flipping it on an
        # existing trigger is a no-op.  EventBridge Scheduler State ("ENABLED" /
        # "DISABLED") updates in place with every CDK deploy.
        scheduler_role = iam.Role(
            self,
            "SchedulerRole",
            role_name=_scheduler_role_name(stage, stack.region),
            assumed_by=iam.ServicePrincipal("scheduler.amazonaws.com"),
            description=(
                f"CMS {stage} FWE lake retention EventBridge Scheduler role - "
                "calls glue:StartJobRun on the daily retention job"
            ),
        )
        scheduler_role.add_to_policy(
            iam.PolicyStatement(
                sid="GlueStartRetentionJob",
                effect=iam.Effect.ALLOW,
                actions=["glue:StartJobRun"],
                resources=[
                    stack.format_arn(
                        service="glue",
                        resource="job",
                        resource_name=job_name,
                        arn_format=ArnFormat.SLASH_RESOURCE_NAME,
                    )
                ],
            )
        )

        self.retention_schedule = scheduler.CfnSchedule(
            self,
            "RetentionSchedule",
            name=_schedule_name(stage),
            description=(
                f"Daily schedule for {job_name} at 02:00 UTC (stage={stage}).  "
                "Enable with CDK context key fwe_lake_retention_enabled=true."
            ),
            schedule_expression=_DAILY_CRON,
            schedule_expression_timezone="UTC",
            flexible_time_window=scheduler.CfnSchedule.FlexibleTimeWindowProperty(
                mode="OFF",
            ),
            target=scheduler.CfnSchedule.TargetProperty(
                arn="arn:aws:scheduler:::aws-sdk:glue:startJobRun",
                role_arn=scheduler_role.role_arn,
                input=json.dumps({"JobName": job_name}),
                retry_policy=scheduler.CfnSchedule.RetryPolicyProperty(
                    maximum_retry_attempts=1,
                    maximum_event_age_in_seconds=86400,
                ),
            ),
            # "ENABLED" or "DISABLED" — updates in place on every deploy
            state="ENABLED" if retention_enabled else "DISABLED",
        )
        self.retention_schedule.add_dependency(self.job)

        # ── EventBridge rule: failed Glue runs ────────────────────────────
        # Publishes to the alarm topic directly (target ensures that
        # AWS/Events:MatchedEvents metric is emitted).
        failed_rule_name = f"cms-{stage}-fwe-lake-retention-failed"
        self.failed_rule = events.Rule(
            self,
            "RetentionFailedRunsRule",
            rule_name=failed_rule_name,
            description=(
                f"Glue job state change for {job_name}: "
                f"{', '.join(_FAILED_STATES)}.  Triggers the failed-runs alarm "
                f"and the alarm topic (stage={stage})."
            ),
            enabled=True,
            event_pattern=events.EventPattern(
                source=["aws.glue"],
                detail_type=["Glue Job State Change"],
                detail={
                    "jobName": [job_name],
                    "state": _FAILED_STATES,
                },
            ),
        )
        # Add the SNS topic as the rule target so MatchedEvents is emitted.
        # CDK auto-adds the events.amazonaws.com KMS statement to alarm_key here.
        self.failed_rule.add_target(events_targets.SnsTopic(self.alarm_topic))

        # ── Alarm: failed runs ────────────────────────────────────────────
        self.failed_runs_alarm = cw.Alarm(
            self,
            "RetentionFailedRunsAlarm",
            alarm_name=_failed_runs_alarm_name(stage),
            metric=cw.Metric(
                namespace="AWS/Events",
                metric_name="MatchedEvents",
                dimensions_map={"RuleName": failed_rule_name},
                statistic="Sum",
                period=Duration.minutes(5),
            ),
            threshold=1,
            evaluation_periods=1,
            datapoints_to_alarm=1,
            comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cw.TreatMissingData.NOT_BREACHING,
            alarm_description=(
                f"A run of the FWE lake retention Glue job {job_name} ended in a "
                f"failed state ({', '.join(_FAILED_STATES)}).  The lake retains data "
                "beyond the configured retention window until a successful run follows. "
                f"Find the failed run with: aws glue get-job-runs --job-name {job_name}."
            ),
        )
        self.failed_runs_alarm.add_alarm_action(cw_actions.SnsAction(self.alarm_topic))

        # Allow CloudWatch alarms to publish to the topic.
        self.alarm_topic.add_to_resource_policy(
            iam.PolicyStatement(
                sid="AllowFailedRunsAlarmToPublish",
                effect=iam.Effect.ALLOW,
                principals=[iam.ServicePrincipal("cloudwatch.amazonaws.com")],
                actions=["sns:Publish"],
                resources=[self.alarm_topic.topic_arn],
                conditions={
                    "ArnLike": {
                        "aws:SourceArn": self.failed_runs_alarm.alarm_arn,
                    },
                    "StringEquals": {"aws:SourceAccount": stack.account},
                },
            )
        )

        # ── Alarm: missing daily run ──────────────────────────────────────
        # Watches RunSucceeded emitted by the job.  treat_missing_data=BREACHING
        # so a silent crash is detected.
        # AlarmActions gated on retention_enabled (review G3-C1 Suggestion):
        # with the schedule disabled between deploy steps 1 and 3, the alarm
        # would fire after 52 h.  Actions are suppressed when the schedule is
        # DISABLED; the runbook notes the alarm state may show ALARM during
        # the disabled window.
        self.missing_run_alarm = cw.Alarm(
            self,
            "RetentionMissingRunAlarm",
            alarm_name=_missing_run_alarm_name(stage),
            metric=cw.Metric(
                namespace=namespace,
                metric_name="RunSucceeded",
                dimensions_map={"Stage": stage},
                statistic="Maximum",
                period=Duration.hours(_MISSING_RUN_PERIOD_H),
            ),
            threshold=0.5,
            evaluation_periods=_MISSING_RUN_EVAL_PERIODS,
            datapoints_to_alarm=_MISSING_RUN_EVAL_PERIODS,
            comparison_operator=cw.ComparisonOperator.LESS_THAN_THRESHOLD,
            treat_missing_data=cw.TreatMissingData.BREACHING,
            alarm_description=(
                f"The FWE lake retention Glue job {job_name} has not emitted "
                f"RunSucceeded for {_MISSING_RUN_EVAL_PERIODS} consecutive "
                f"{_MISSING_RUN_PERIOD_H}-hour windows.  The lake may be retaining "
                "data beyond the configured retention window.  "
                "A scheduled job nobody watches is the failure the Tier 2 doctrine "
                "names (agentic-tiers.md, Prior art section).  "
                f"Check the job run history: aws glue get-job-runs --job-name {job_name}."
            ),
        )
        # Gate actions on retention_enabled: when the schedule is DISABLED
        # (deploy step 1 → step 3 window), no notifications for missing runs.
        if retention_enabled:
            self.missing_run_alarm.add_alarm_action(cw_actions.SnsAction(self.alarm_topic))

        self.alarm_topic.add_to_resource_policy(
            iam.PolicyStatement(
                sid="AllowMissingRunAlarmToPublish",
                effect=iam.Effect.ALLOW,
                principals=[iam.ServicePrincipal("cloudwatch.amazonaws.com")],
                actions=["sns:Publish"],
                resources=[self.alarm_topic.topic_arn],
                conditions={
                    "ArnLike": {
                        "aws:SourceArn": self.missing_run_alarm.alarm_arn,
                    },
                    "StringEquals": {"aws:SourceAccount": stack.account},
                },
            )
        )
