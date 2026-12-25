# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""``cms-<stage>-device-policy-check``: a daily read-only check of the vehicle device policies.

Spec ``.kiro/specs/2026-12-21-v061-s5-s7`` (S5 S4, task T4); issue
``issues/2026-12-17-device-policy-sim-client-ids-any-cert``.

Contents:
  - Lambda ``cms-<stage>-device-policy-check`` (Python 3.12): ``sim_device_policy.check()`` checks
    (a) and (b) with ``expect_narrow=True``, ``allow_empty=False``; publishes
    ``DevicePolicyCheckFailed`` (0/1) to ``CMS/DevicePolicy`` with dimension ``Stage``. Handler
    ``deployment/lambdas/device_policy_check/handler.py``.
  - EventBridge rule ``cms-<stage>-device-policy-check-daily`` (06:17 UTC).
  - Alarm ``cms-<stage>-device-policy-check-failed``: ``MAX([failed, errors]) >= 1`` over one 26-hour
    period, missing data breaching. ``failed`` is the metric above, ``errors`` the function's
    ``Errors``; so a failed check, a check that errored, and a day with no run all alarm.
  - Alarm ``cms-<stage>-device-policy-check-not-run``: the function's ``Invocations`` (Sum) < 1 over the
    same 26 h period, missing data breaching. ``AWS/Lambda`` is a reserved namespace that
    ``PutMetricData`` rejects, so a principal that posts ``DevicePolicyCheckFailed=0`` cannot hold this
    one at OK while the function doesn't run (security review c1).
  - SNS topic ``cms-<stage>-device-policy-check-alarms`` encrypted with its own KMS key; email
    subscription from context ``device_policy_alarm_email`` when set (optional).

IAM (role ``cms-<stage>-device-policy-check-<region>``; IAM is account-wide, so region-suffixed per
cross-region-namespace.md: ``cms-staging-device-policy-check-ap-northeast-1`` = 46 chars, <= 64):
  - reads only: ``iot:GetPolicy`` on the two policy ARNs, ``iot:DescribeCertificate`` on ``cert/*``,
    ``iot:ListAttachedPolicies`` (no resource type: ``*``), ``dynamodb:Scan`` on the certificates
    table, ``secretsmanager:DescribeSecret`` on ``cms/<stage>/vehicle-cert/*``.
  - the only metric write: ``cloudwatch:PutMetricData`` with ``cloudwatch:namespace`` =
    ``CMS/DevicePolicy`` (the action has no resource scope).
  - the function's own log group only: ``logs:CreateLogStream``, ``logs:PutLogEvents`` (no
    ``AWSLambdaBasicExecutionRole``, which grants them on every log group).
  ``stacks/tests/test_device_policy_check_stack.py`` pins that nothing else is in the role.

Asset: staged at synth into ``deployment/stacks/.build/device_policy_check/`` (gitignored) from the
handler and copies of ``deployment/scripts/sim_device_policy.py``, ``deployment/scripts/readonly_guard.py``
and ``modules/cms_ui/source/handlers/main_api/iot_device_policy.py``; no copy is committed. No
third-party packages (boto3 is the runtime's).

Every name except the role is account-region scope (Lambda, log group, rule, alarm, topic, key).
"""
from __future__ import annotations

import importlib.util
import shutil
from pathlib import Path

from aws_cdk import (
    ArnFormat,
    Duration,
    RemovalPolicy,
    Stack,
    Token,
    aws_cloudwatch as cw,
    aws_cloudwatch_actions as cw_actions,
    aws_events as events,
    aws_events_targets as events_targets,
    aws_iam as iam,
    aws_kms as kms,
    aws_lambda as lambda_,
    aws_logs as logs,
    aws_sns as sns,
    aws_sns_subscriptions as subs,
)
from constructs import Construct

_THIS = Path(__file__).resolve()
_DEPLOYMENT = _THIS.parent.parent
_REPO = _DEPLOYMENT.parent
_BUILD = _THIS.parent / ".build" / "device_policy_check"

HANDLER_SRC = _DEPLOYMENT / "lambdas" / "device_policy_check" / "handler.py"
#: Copied next to the handler at the asset root; sim_device_policy imports the other two from there.
BUNDLED_MODULES = (
    _DEPLOYMENT / "scripts" / "sim_device_policy.py",
    _DEPLOYMENT / "scripts" / "readonly_guard.py",
    _REPO / "modules" / "cms_ui" / "source" / "handlers" / "main_api" / "iot_device_policy.py",
)

METRIC_NAMESPACE = "CMS/DevicePolicy"
METRIC_NAME = "DevicePolicyCheckFailed"
CONTEXT_ALARM_EMAIL = "device_policy_alarm_email"
#: 06:17 UTC daily.
_SCHEDULE = events.Schedule.cron(minute="17", hour="6")
#: One period longer than a day, so a daily run always lands in it; no run in 26 h is missing data.
_ALARM_PERIOD = Duration.hours(26)


def function_name(stage: str) -> str:
    return f"cms-{stage}-device-policy-check"


def rule_name(stage: str) -> str:
    return f"cms-{stage}-device-policy-check-daily"


def alarm_name(stage: str) -> str:
    return f"cms-{stage}-device-policy-check-failed"


def not_run_alarm_name(stage: str) -> str:
    return f"cms-{stage}-device-policy-check-not-run"


def topic_name(stage: str) -> str:
    return f"cms-{stage}-device-policy-check-alarms"


def role_name(stage: str, region: str) -> str:
    name = f"cms-{stage}-device-policy-check-{region}"
    if not Token.is_unresolved(region) and len(name) > 64:
        raise ValueError(f"IAM role name {name!r} is {len(name)} chars (limit 64)")
    return name


def cert_table_name(stage: str) -> str:
    return f"cms-{stage}-storage-vehicle-certificates"


def _policy_names() -> tuple[str, str]:
    """``(SCOPED_POLICY_NAME, SIM_POLICY_NAME)`` from the module the Lambda bundles, so they cannot drift."""
    spec = importlib.util.spec_from_file_location("_dpc_iot_device_policy", BUNDLED_MODULES[2])
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)  # type: ignore[union-attr]
    return mod.SCOPED_POLICY_NAME, mod.SIM_POLICY_NAME


def stage_asset() -> str:
    """Stage the Lambda asset into ``.build/device_policy_check/`` (fresh every synth); return its path."""
    for src in (HANDLER_SRC, *BUNDLED_MODULES):
        if not src.is_file():
            raise FileNotFoundError(f"device policy check asset source missing: {src}")
    if _BUILD.exists():
        shutil.rmtree(_BUILD)
    _BUILD.mkdir(parents=True)
    for src in (HANDLER_SRC, *BUNDLED_MODULES):
        shutil.copy2(src, _BUILD / src.name)
    return str(_BUILD)


class DevicePolicyCheckStack(Stack):
    """Daily device-policy check, its metric, alarm and encrypted alarm topic. See the module docstring."""

    def __init__(self, scope: Construct, construct_id: str, *, stage: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        scoped_policy, sim_policy = _policy_names()
        fn_name = function_name(stage)
        table = cert_table_name(stage)

        log_group = logs.LogGroup(
            self, "CheckLogGroup",
            log_group_name=f"/aws/lambda/{fn_name}",
            retention=logs.RetentionDays.ONE_YEAR,
            removal_policy=RemovalPolicy.DESTROY,
        )

        role = iam.Role(
            self, "CheckRole",
            role_name=role_name(stage, self.region),
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            description=f"CMS {stage} daily device policy check (read-only; PutMetricData to {METRIC_NAMESPACE})",
        )
        role.add_to_policy(iam.PolicyStatement(
            sid="ReadDevicePolicies",
            actions=["iot:GetPolicy"],
            resources=[f"arn:{self.partition}:iot:{self.region}:{self.account}:policy/{name}"
                       for name in (scoped_policy, sim_policy)],
        ))
        role.add_to_policy(iam.PolicyStatement(
            sid="DescribeCertificates",
            actions=["iot:DescribeCertificate"],
            resources=[f"arn:{self.partition}:iot:{self.region}:{self.account}:cert/*"],
        ))
        role.add_to_policy(iam.PolicyStatement(
            sid="ListAttachedPolicies",
            actions=["iot:ListAttachedPolicies"],
            resources=["*"],  # the action has no resource type (Service Authorization Reference, AWS IoT)
        ))
        role.add_to_policy(iam.PolicyStatement(
            sid="ScanCertificatesTable",
            actions=["dynamodb:Scan"],
            resources=[f"arn:{self.partition}:dynamodb:{self.region}:{self.account}:table/{table}"],
        ))
        role.add_to_policy(iam.PolicyStatement(
            sid="DescribeVehicleCertSecrets",
            actions=["secretsmanager:DescribeSecret"],
            resources=[f"arn:{self.partition}:secretsmanager:{self.region}:{self.account}"
                       f":secret:cms/{stage}/vehicle-cert/*"],
        ))
        role.add_to_policy(iam.PolicyStatement(
            sid="PutCheckMetric",
            actions=["cloudwatch:PutMetricData"],
            resources=["*"],  # PutMetricData has no resource scope; the namespace condition is the scope
            conditions={"StringEquals": {"cloudwatch:namespace": METRIC_NAMESPACE}},
        ))
        role.add_to_policy(iam.PolicyStatement(
            sid="OwnLogGroup",
            actions=["logs:CreateLogStream", "logs:PutLogEvents"],
            resources=[log_group.log_group_arn],  # arn:...:log-group:/aws/lambda/<fn>:*
        ))

        self.function = lambda_.Function(
            self, "CheckFunction",
            function_name=fn_name,
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="handler.handler",
            code=lambda_.Code.from_asset(stage_asset()),
            role=role,
            timeout=Duration.minutes(5),
            memory_size=256,
            retry_attempts=0,  # one run a day; an error alarms rather than re-running
            log_group=log_group,
            environment={
                "STAGE": stage,
                "CERT_TABLE": table,
                "METRIC_NAMESPACE": METRIC_NAMESPACE,
            },
            description=f"CMS {stage}: sim_device_policy --check --expect-narrow (a)+(b), daily",
        )
        # The role's policy (log statement included) must exist before the first invocation logs.
        self.function.node.add_dependency(role)

        events.Rule(
            self, "DailyRule",
            rule_name=rule_name(stage),
            description=f"Daily device policy check for stage {stage}",
            schedule=_SCHEDULE,
            targets=[events_targets.LambdaFunction(self.function, retry_attempts=0)],
        )

        # ── Alarm topic, own KMS key ──────────────────────────────────────
        # Both alarms publish to the topic; the KMS and topic statements name exactly these two ARNs.
        alarm_arns = [
            self.format_arn(service="cloudwatch", resource="alarm", resource_name=name,
                            arn_format=ArnFormat.COLON_RESOURCE_NAME)
            for name in (alarm_name(stage), not_run_alarm_name(stage))
        ]
        key = kms.Key(
            self, "AlarmKey",
            description=f"CMS {stage} device policy check alarm topic key",
            enable_key_rotation=True,
            removal_policy=RemovalPolicy.RETAIN,
        )
        key.add_to_resource_policy(iam.PolicyStatement(
            sid="AllowCloudWatchAlarmToUseKey",
            principals=[iam.ServicePrincipal("cloudwatch.amazonaws.com")],
            actions=["kms:GenerateDataKey*", "kms:Decrypt"],
            resources=["*"],
            conditions={
                "StringEquals": {"aws:SourceAccount": self.account},
                "ArnLike": {"aws:SourceArn": alarm_arns},
            },
        ))
        self.topic = sns.Topic(
            self, "AlarmTopic",
            topic_name=topic_name(stage),
            display_name=f"CMS {stage} device policy check",
            master_key=key,
        )
        self.topic.add_to_resource_policy(iam.PolicyStatement(
            sid="DenyNonTlsPublish",
            effect=iam.Effect.DENY,
            principals=[iam.AnyPrincipal()],
            actions=["sns:Publish"],
            resources=[self.topic.topic_arn],
            conditions={"Bool": {"aws:SecureTransport": "false"}},
        ))
        self.topic.add_to_resource_policy(iam.PolicyStatement(
            sid="AllowCheckAlarmToPublish",
            principals=[iam.ServicePrincipal("cloudwatch.amazonaws.com")],
            actions=["sns:Publish"],
            resources=[self.topic.topic_arn],
            conditions={
                "ArnLike": {"aws:SourceArn": alarm_arns},
                "StringEquals": {"aws:SourceAccount": self.account},
            },
        ))
        email = self.node.try_get_context(CONTEXT_ALARM_EMAIL)
        if email:
            self.topic.add_subscription(subs.EmailSubscription(str(email)))

        # ── Alarm: failed check, errored check, or no run ─────────────────
        failed = cw.Metric(
            namespace=METRIC_NAMESPACE, metric_name=METRIC_NAME,
            dimensions_map={"Stage": stage}, statistic="Maximum", period=_ALARM_PERIOD,
        )
        errors = self.function.metric_errors(statistic="Sum", period=_ALARM_PERIOD)
        self.alarm = cw.Alarm(
            self, "CheckAlarm",
            alarm_name=alarm_name(stage),
            metric=cw.MathExpression(
                expression="MAX([failed, errors])",
                using_metrics={"failed": failed, "errors": errors},
                period=_ALARM_PERIOD,
                label="device policy check failed or errored",
            ),
            threshold=1,
            evaluation_periods=1,
            datapoints_to_alarm=1,
            comparison_operator=cw.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            treat_missing_data=cw.TreatMissingData.BREACHING,
            alarm_description=(
                f"The daily device policy check for stage {stage} failed, errored, or did not run in "
                f"26 h. A failure means {scoped_policy}'s default version is not this commit's narrow "
                f"document, or {sim_policy} is not current or missing from a stored-key certificate. "
                f"Re-run read-only from deployment/: .venv/bin/python scripts/sim_device_policy.py "
                f"--stage {stage} --region {self.region} --check --expect-narrow. Logs: "
                f"/aws/lambda/{fn_name}. A failed run keeps this alarm in ALARM for up to 26 h after "
                f"a fix, even after a passing re-run; check the latest datapoint, not the state. "
                f"Redeploy this stack with any iot_device_policy.py change."
            ),
        )
        self.alarm.add_alarm_action(cw_actions.SnsAction(self.topic))
        self.alarm.add_ok_action(cw_actions.SnsAction(self.topic))

        # ── Alarm: no invocation in 26 h (can't be held at OK by posting 0s) ──
        invocations = self.function.metric_invocations(statistic="Sum", period=_ALARM_PERIOD)
        self.not_run_alarm = cw.Alarm(
            self, "NotRunAlarm",
            alarm_name=not_run_alarm_name(stage),
            metric=invocations,
            threshold=1,
            evaluation_periods=1,
            datapoints_to_alarm=1,
            comparison_operator=cw.ComparisonOperator.LESS_THAN_THRESHOLD,
            treat_missing_data=cw.TreatMissingData.BREACHING,
            alarm_description=(
                f"The daily device policy check function {fn_name} for stage {stage} was not invoked in "
                f"26 h. Check the EventBridge rule {rule_name(stage)} (enabled, target) and the function. "
                f"This alarm reads AWS/Lambda Invocations, which PutMetricData cannot write, so it fires "
                f"even if someone posts {METRIC_NAME}=0 to hold {alarm_name(stage)} at OK."
            ),
        )
        self.not_run_alarm.add_alarm_action(cw_actions.SnsAction(self.topic))
        self.not_run_alarm.add_ok_action(cw_actions.SnsAction(self.topic))
