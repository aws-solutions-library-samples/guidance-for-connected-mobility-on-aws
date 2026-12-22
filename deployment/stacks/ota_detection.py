# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""OTA audit trail and signer-set detection (SDV OTA v1a, T5.2d; spec D26 W1, W6, D27 W4, D30 S9).

The effective signer set is wider than the one OTA API role: anyone who can change the signing key's policy, the
OTA API Lambda's code or configuration, a function running as the OTA API role, the role's policies, or who can
assume the role outside Lambda, can sign. v1a does not narrow that set; it detects every change to it:

* ``OtaAlarmTopic``: ``cms-<stage>-ota-alarms``, encrypted with its own KMS key (EventBridge and CloudWatch cannot
  use the AWS-managed ``alias/aws/sns`` key, whose policy cannot grant them), one email subscription whose address
  is SSM ``/cms/<stage>/ota/alarm-email`` resolved at deploy (a missing parameter fails the deploy).
* ``OtaAuditTrail``: CloudTrail trail ``cms-<stage>-ota-audit``, multi-Region, log-file validation on, into a
  region-suffixed RETAIN bucket kept 365 days (the stated retention, D27). It logs S3 data events ``GetObject``
  under ``ota/artifacts/`` of the artifact bucket (the per-car audit trail, W6; failed reads are logged too), and
  management events unless context ``otaExistingManagementTrail`` names an existing multi-Region trail. EventBridge
  only sees CloudTrail API calls while some trail logs them (W4).
* ``add_main_region_rules``: KMS key events, OTA API Lambda changes, new invoke paths to the OTA API Lambda
  (resource-policy permission, function URL, event source mapping; security cycle 1 W3), integration, method,
  authorizer, deployment and stage changes on the UI REST API (API Gateway sets the claims the OTA API trusts;
  security cycle 2 W-B), functions created or reconfigured with the OTA API role, and ``sts:AssumeRole`` of the
  OTA API role by anything other than Lambda, allowed or denied.
* ``OtaGlobalDetectionStack`` (us-east-1): the IAM role-policy rules. IAM is global and its CloudTrail events
  arrive in us-east-1 only.
* ``add_halt_propagation_alarm``: ``HaltPropagationMs`` > 10 s (S9 restated, D30).
* ``add_flink_app_alarms``, ``add_status_app_alarms``, ``add_ce_forwarder_iterator_age_alarm``: restarts and
  downtime per OTA Flink app, ``ThresholdsMalformed``, sustained ``CampaignReadFailed``,
  ``CampaignTableUnavailable`` and ``StatusWriteRejected`` on the status app (a wave the status app cannot evaluate
  is admitted with no health check; a halt write that keeps failing never lands), and the forwarder's
  ``IteratorAge``.
  The stack grants the topic to every alarm in one ``allow_alarms`` call.

CloudTrail event names carry an API-version suffix for Lambda (``UpdateFunctionCode20150331v2``), so Lambda event
names are matched by prefix (W4).
"""
from __future__ import annotations

from aws_cdk import Aspects, Duration, NestedStack, RemovalPolicy, Stack, Token
from aws_cdk import aws_cloudtrail as cloudtrail
from aws_cdk import aws_cloudwatch as cloudwatch
from aws_cdk import aws_cloudwatch_actions as cw_actions
from aws_cdk import aws_events as events
from aws_cdk import aws_iam as iam
from aws_cdk import aws_kms as kms
from aws_cdk import aws_s3 as s3
from aws_cdk import aws_sns as sns
from aws_cdk import aws_ssm as ssm
from constructs import Construct

from aspects.bucket_retain_aspect import BucketRetainAspect

S3_BUCKET_NAME_MAX = 63
AUDIT_RETENTION_DAYS = 365
"""CloudTrail data events are kept 1 year (spec D27)."""

ARTIFACTS_PREFIX = "ota/artifacts/"
EXISTING_MANAGEMENT_TRAIL_CONTEXT = "otaExistingManagementTrail"
GLOBAL_REGION = "us-east-1"
HALT_PROPAGATION_METRIC = "HaltPropagationMs"
HALT_PROPAGATION_THRESHOLD_MS = 10_000
FLINK_NAMESPACE = "AWS/KinesisAnalytics"
THRESHOLDS_MALFORMED_METRIC = "ThresholdsMalformed"  # OtaStatusProcessor.METRIC_THRESHOLDS_MALFORMED (a counter)
CAMPAIGN_READ_FAILED_METRIC = "CampaignReadFailed"  # OtaStatusProcessor.METRIC_CAMPAIGN_READ_FAILED (a counter)
CAMPAIGN_TABLE_UNAVAILABLE_METRIC = "CampaignTableUnavailable"  # OtaStatusRecords.CAMPAIGN_TABLE_UNAVAILABLE
STATUS_WRITE_REJECTED_METRIC = "StatusWriteRejected"  # OtaStatusRecords.STATUS_WRITE_REJECTED (a counter)
CAR_READ_FAILED_METRIC = "CarReadFailed"  # OtaSyncMetrics.CAR_READ_FAILED (a counter)
LKS_READ_FAILED_METRIC = "LksReadFailed"  # OtaSyncMetrics.LKS_READ_FAILED (a counter)
SYNC_READ_FAILED_METRICS = ((CAR_READ_FAILED_METRIC, "car-read-failed",
                             "OTA sync app failed to read a car's registry timeZone or ota-vehicle-status rows "
                             "(install-window and terminal-campaign checks use the last value)"),
                            (LKS_READ_FAILED_METRIC, "lks-read-failed",
                             "OTA sync app failed to read a car's LKS signals (that checkin is evaluated with "
                             "unknown signals and fails closed)"))
"""(metric, alarm-name suffix, description) of the sync app's read-failure counters (prompt 294)."""
CHECKIN_NO_WAVE_OPEN_METRIC = "CheckinNoWaveOpen"  # OtaSyncMetrics.CHECKIN_NO_WAVE_OPEN (a counter)
NO_WAVE_OPEN_PERIODS = 3
"""``CheckinNoWaveOpen`` grew in each of 3 consecutive 5-minute periods: a RUNNING campaign's cars kept checking in
for 15 minutes while the sync app knew no wave authorization for it, so nothing could be offered (prompt 421)."""
BACKSTOP_FIELD_REFUSED_METRIC = "BackstopFieldRefused"  # OtaSyncMetrics.BACKSTOP_FIELD_REFUSED (a counter)
CAMPAIGN_READ_FAILED_PERIODS = 3
"""``CampaignReadFailed`` grew in each of 3 consecutive 5-minute periods: sustained, not one throttled read."""
CE_FORWARDER_ITERATOR_AGE_THRESHOLD_MS = 600_000
"""The forwarder's stream position is more than 10 minutes behind (a blocked shard; the stream keeps 24 h)."""

KMS_EVENTS = ("PutKeyPolicy", "CreateGrant", "DisableKey", "ScheduleKeyDeletion")
LAMBDA_FUNCTION_EVENT_PREFIXES = ("UpdateFunctionCode", "UpdateFunctionConfiguration", "UpdateAlias",
                                  "PublishVersion")
LAMBDA_INVOKE_PATH_EVENT_PREFIXES = ("AddPermission", "CreateFunctionUrlConfig", "UpdateFunctionUrlConfig",
                                     "CreateEventSourceMapping")
"""Calls that let a new caller invoke the OTA API function (security cycle 1 W3): a direct caller can forge the
API Gateway authorizer claims. CloudTrail names: ``AddPermission20150331v2``, ``CreateEventSourceMapping20150331``,
``CreateFunctionUrlConfig``, ``UpdateFunctionUrlConfig`` (Lambda developer guide, "Logging AWS Lambda API calls
using AWS CloudTrail"). Each carries the API's ``FunctionName`` request parameter as
``requestParameters.functionName`` (CloudTrail records request parameters in lowerCamelCase, as the existing
``UpdateFunctionCode`` rule relies on): a URI parameter for AddPermission and the two URL calls, a body field for
CreateEventSourceMapping (Lambda API reference, each action's request syntax). The rules also match
``resources[].ARN``, which Lambda fills with the function it resolved whatever form was sent (prompt 422)."""
LAMBDA_ROLE_EVENT_PREFIXES = ("CreateFunction", "UpdateFunctionConfiguration")
APIGATEWAY_EVENTS = ("PutIntegration", "UpdateIntegration", "DeleteIntegration", "PutMethod", "UpdateMethod",
                     "DeleteMethod", "CreateAuthorizer", "UpdateAuthorizer", "DeleteAuthorizer", "CreateDeployment",
                     "UpdateStage", "PutRestApi", "UpdateRestApi", "CreateResource", "UpdateResource")
"""OTA REST API (``cms-<stage>-ota-rest-api``, D32) changes that can change the claims the OTA API Lambda receives
(security cycle 2 W-B): a non-proxy
integration's mapping template, a method set to ``authorizationType NONE`` or an authorizer pointed at another user
pool emits any ``sub`` and ``cognito:groups``; a deployment or stage update publishes it. API Gateway logs every
control-plane call as a management event with ``eventSource`` ``apigateway.amazonaws.com`` and the API id as
``requestParameters.restApiId`` (API Gateway developer guide, "Logging Amazon API Gateway API calls using AWS
CloudTrail", event example). Event names carry no version suffix, so they are matched exactly. ``CreateStage`` and
``DeleteStage`` are not listed: the Lambda's invoke permission names the one deployed stage (D32), so a new stage
cannot reach the function, and a deleted stage only stops the API."""
IAM_ROLE_EVENTS = ("UpdateAssumeRolePolicy", "PutRolePolicy", "DeleteRolePolicy", "AttachRolePolicy",
                   "DetachRolePolicy")
_API_CALL = "AWS API Call via CloudTrail"


def alarm_topic_name(stage: str) -> str:
    return f"cms-{stage}-ota-alarms"


def alarm_email_parameter(stage: str) -> str:
    """SSM parameter holding the alarm subscriber's email address (needed in the main region and in us-east-1)."""
    return f"/cms/{stage}/ota/alarm-email"


def audit_trail_name(stage: str) -> str:
    return f"cms-{stage}-ota-audit"


def audit_bucket_name(stage: str, region: str, account: str) -> str:
    """Audit trail bucket (global S3 namespace: region- and account-suffixed)."""
    return f"cms-{stage}-ota-audit-{region}-{account}"


def global_detection_stack_name(stage: str) -> str:
    return f"cms-{stage}-ota-detection-global"


def ota_sync_app_name(stage: str) -> str:
    """OtaSyncProcessor's Managed Flink application name (OtaStack builds the app under it; the
    HaltPropagationMs alarm is keyed on it)."""
    return f"cms-{stage}-ota-sync"


def halt_propagation_alarm_name(stage: str) -> str:
    return f"cms-{stage}-ota-sync-halt-propagation"


def _prefixes(names) -> list[dict]:
    return [{"prefix": n} for n in names]


# ---------------------------------------------------------------- alarm topic

class OtaAlarmTopic(Construct):
    """The OTA alarm topic, its key and its one email subscription. Publishers are added with ``allow_rules`` and
    ``allow_alarms`` (each scoped by ``aws:SourceArn``)."""

    def __init__(self, scope: Construct, cid: str, *, stage: str) -> None:
        super().__init__(scope, cid)
        stack = Stack.of(self)
        self.key = kms.Key(
            self, "Key", description=f"cms-{stage} OTA alarm topic encryption", enable_key_rotation=True,
            removal_policy=RemovalPolicy.RETAIN,
        )
        self.key.add_to_resource_policy(iam.PolicyStatement(
            sid="AlarmPublishersUseTheKey",
            principals=[iam.ServicePrincipal("events.amazonaws.com"),
                        iam.ServicePrincipal("cloudwatch.amazonaws.com")],
            actions=["kms:GenerateDataKey*", "kms:Decrypt"],
            resources=["*"],
            conditions={"StringEquals": {"aws:SourceAccount": stack.account}},
        ))
        self.topic = sns.Topic(self, "Topic", topic_name=alarm_topic_name(stage), master_key=self.key,
                               enforce_ssl=True)
        self.email = ssm.StringParameter.value_for_string_parameter(self, alarm_email_parameter(stage))
        self.subscription = sns.Subscription(self, "Email", topic=self.topic, protocol=sns.SubscriptionProtocol.EMAIL,
                                             endpoint=self.email)

    @property
    def topic_arn(self) -> str:
        return self.topic.topic_arn

    def allow_rules(self, rule_arns: list[str]) -> None:
        self.topic.add_to_resource_policy(iam.PolicyStatement(
            sid="DetectionRulesPublish",
            principals=[iam.ServicePrincipal("events.amazonaws.com")],
            actions=["sns:Publish"],
            resources=[self.topic.topic_arn],
            conditions={"ArnEquals": {"aws:SourceArn": rule_arns}},
        ))

    def allow_alarms(self, alarm_arns: list[str]) -> None:
        self.topic.add_to_resource_policy(iam.PolicyStatement(
            sid="OtaAlarmsPublish",
            principals=[iam.ServicePrincipal("cloudwatch.amazonaws.com")],
            actions=["sns:Publish"],
            resources=[self.topic.topic_arn],
            conditions={"ArnEquals": {"aws:SourceArn": alarm_arns},
                        "StringEquals": {"aws:SourceAccount": Stack.of(self).account}},
        ))


def _rule(scope: Construct, cid: str, name: str, description: str, pattern: dict,
          topic: OtaAlarmTopic) -> events.CfnRule:
    return events.CfnRule(
        scope, cid, name=name, description=description, state="ENABLED", event_pattern=pattern,
        targets=[events.CfnRule.TargetProperty(id="OtaAlarmTopic", arn=topic.topic_arn)],
    )


def _api_call(source: str, event_source: str, detail: dict) -> dict:
    return {"source": [source], "detail-type": [_API_CALL],
            "detail": {"eventSource": [event_source], **detail}}


def _assume_role_pattern(api_role_arn: str) -> dict:
    """``sts:AssumeRole`` of the OTA API role by anything but Lambda, allowed or denied.

    An allowed call names the role in ``requestParameters.roleArn`` (matched ignoring case: IAM role names are unique
    regardless of case). anything-but does not match an absent field, and a person's AssumeRole has no invokedBy:
    match both.

    A denied call logs ``requestParameters: null`` and ``resources: null``; only ``errorMessage`` names the role
    ("... not authorized to perform: sts:AssumeRole on resource: <role ARN>", then ". Go to ...", " because ...", or
    nothing: STS ended the message at the ARN for a case-varied ARN, 2026-12-16), so a probe of the role matched
    nothing (SDV issue 2026-12-14-ota-role-assumed-rule-misses-denied-probes). The denied branch matches any error code
    whose message names the role ARN followed by "." or a space (wildcards, case-sensitive), or ends with it (suffix,
    ignoring case), so a role whose name only starts with this one's does not match. Known limit: a case-varied ARN
    followed by a clause matches neither wildcard (EventBridge has no case-insensitive wildcard); STS logged a
    case-varied ARN with nothing after it. It does not exclude Lambda: a
    denied service assume (a broken trust policy) alerts too, on purpose. A third wildcard value makes EventBridge
    reject the rule as "too complex", hence the suffix (stacks/tests/test_ota_detection_live_pattern.py asks
    EventBridge's TestEventPattern).
    """
    allowed = {"requestParameters": {"roleArn": [{"equals-ignore-case": api_role_arn}]}}
    on_resource = f"on resource: {api_role_arn}"
    return _api_call("aws.sts", "sts.amazonaws.com", {
        "eventName": ["AssumeRole"],
        "$or": [
            {**allowed, "userIdentity": {"invokedBy": [{"anything-but": "lambda.amazonaws.com"}]}},
            {**allowed, "userIdentity": {"invokedBy": [{"exists": False}]}},
            {"errorCode": [{"exists": True}],
             "errorMessage": [{"wildcard": f"*{on_resource}.*"}, {"wildcard": f"*{on_resource} *"},
                              {"suffix": {"equals-ignore-case": on_resource}}]},
        ],
    })


def _allowed_or_denied(allowed: dict, denied: dict) -> dict:
    """``$or`` of the allowed-call match and a denied-call match (any error code).

    A call that fails authorization is logged with ``requestParameters: null`` (SDV issue
    2026-12-17-ota-key-and-function-rules-miss-denied-probes, records 2026-12-18 in CMS spec
    ``2026-12-18-ota-detection-denied-probes`` ``live/``), so a rule matching request parameters alone never sees a
    denied probe. What a denied record still carries differs by service: KMS, API Gateway and IAM log no ``resources`` and
    name the resource only in ``errorMessage`` (the two Lambda function rules match ``resources[].ARN``, which Lambda
    logs on every call, without this helper). The caller keeps the rule's ``eventName`` list beside this ``$or``, so a denied call of another
    action does not match."""
    return {"$or": [allowed, {"errorCode": [{"exists": True}], **denied}]}


def _message_names(resource: str) -> dict:
    """``errorMessage`` naming ``resource`` after "on resource: ", then a space (" with an explicit deny ...",
    " because no identity-based policy allows ...") or nothing (the message ends there). A resource whose name only
    starts with this one's does not match (the next character is "-", "/" or a letter, not a space)."""
    on_resource = f"on resource: {resource}"
    return {"errorMessage": [{"wildcard": f"*{on_resource} *"}, {"suffix": on_resource}]}


def add_main_region_rules(scope: Construct, *, stage: str, topic: OtaAlarmTopic, signing_key_arn: str,
                          authorization_key_arn: str, api_function_name: str, api_function_arn: str, api_role_arn: str,
                          rest_api_id: str) -> dict:
    """Signer-set rules evaluated in the stack's (main) region; returns ``{key: CfnRule}``."""
    if not rest_api_id:
        raise ValueError("add_main_region_rules: rest_api_id is required (the API Gateway rule, W-B)")
    # The complete match is resources[].ARN below: Lambda logs the function it resolved there on every call (185 of
    # 185 records, security review p422 cycle 3), whatever FunctionName form was sent. The functionName list is a
    # second layer for the common forms, logged as sent: name, ARN, qualified ARN, `function:<name>` and partial
    # ARNs (suffix), qualified name or partial ARN (prefix `<name>:`, wildcard `*function:<name>:*`); some forms
    # Lambda also resolves (`<acct>:<name>`, `<region>:<name>`) only the resources arm matches. The suffix and
    # wildcard also match a function named `...function` called with an alias named like the OTA API function:
    # an extra alert, not an evasion. Lambda names are case-sensitive.
    api_function = [api_function_name, api_function_arn, {"prefix": f"{api_function_arn}:"},
                    {"suffix": f"function:{api_function_name}"}, {"prefix": f"{api_function_name}:"},
                    {"wildcard": f"*function:{api_function_name}:*"}]
    # Lambda also logs resources[].ARN, the full ARN it resolved, on allowed and denied calls alike (records
    # 2026-12-18): matched on its own, it covers any name form, and the denied calls (requestParameters: null).
    api_function_resource = {"resources": {"ARN": [api_function_arn, {"prefix": f"{api_function_arn}:"}]}}
    key_denied = {"errorMessage": [m for k in (signing_key_arn, authorization_key_arn)
                                   for m in _message_names(k)["errorMessage"]]}
    # API Gateway authorizes the HTTP method on the path: "on resource: arn:aws:apigateway:<region>::/restapis/<id>"
    # then "/<sub-path>", a space, or nothing.
    api_path = f"::/restapis/{rest_api_id}"
    api_gateway_denied = {"errorMessage": [{"wildcard": f"*on resource: arn:*{api_path}/*"},
                                           {"wildcard": f"*on resource: arn:*{api_path} *"},
                                           {"suffix": api_path}]}
    rules = {
        "kms": _rule(scope, "OtaDetectKeyChange", f"cms-{stage}-ota-detect-signing-key",
                     "OTA signing key (release or wave authorization) policy, grant, disable or deletion (W1)",
                     _api_call("aws.kms", "kms.amazonaws.com", {
                         "eventName": list(KMS_EVENTS),
                         **_allowed_or_denied({"resources": {"ARN": [signing_key_arn, authorization_key_arn]}},
                                              key_denied),
                     }), topic),
        "lambda_function": _rule(scope, "OtaDetectApiFunctionChange", f"cms-{stage}-ota-detect-api-function",
                                 "OTA API Lambda code, configuration, alias or version change (W1, W4)",
                                 _api_call("aws.lambda", "lambda.amazonaws.com", {
                                     "eventName": _prefixes(LAMBDA_FUNCTION_EVENT_PREFIXES),
                                     "$or": [{"requestParameters": {"functionName": list(api_function)}},
                                             api_function_resource],
                                 }), topic),
        "lambda_invoke_path": _rule(scope, "OtaDetectApiInvokePath", f"cms-{stage}-ota-detect-api-invoke-path",
                                    "New invoke path to the OTA API Lambda: permission, function URL or event "
                                    "source mapping (security cycle 1 W3)",
                                    _api_call("aws.lambda", "lambda.amazonaws.com", {
                                        "eventName": _prefixes(LAMBDA_INVOKE_PATH_EVENT_PREFIXES),
                                        "$or": [{"requestParameters": {"functionName": list(api_function)}},
                                                api_function_resource],
                                    }), topic),
        "api_gateway": _rule(scope, "OtaDetectApiGatewayChange", f"cms-{stage}-ota-detect-api-gateway",
                             "OTA REST API integration, method, authorizer, deployment or stage change: it can "
                             "forge the claims the OTA API trusts (security cycle 2 W-B, D32). Every OtaStack deploy "
                             "alarms too; an operator acknowledges each deploy",
                             _api_call("aws.apigateway", "apigateway.amazonaws.com", {
                                 "eventName": list(APIGATEWAY_EVENTS),
                                 **_allowed_or_denied({"requestParameters": {"restApiId": [rest_api_id]}},
                                                      api_gateway_denied),
                             }), topic),
        "lambda_role": _rule(scope, "OtaDetectApiRolePassed", f"cms-{stage}-ota-detect-api-role-passed",
                             "A Lambda function created or reconfigured with the OTA API role (W4)",
                             _api_call("aws.lambda", "lambda.amazonaws.com", {
                                 "eventName": _prefixes(LAMBDA_ROLE_EVENT_PREFIXES),
                                 # IAM resolves a role name ignoring case, so the passed ARN is matched ignoring
                                 # case (security review p422 W2). Denied iam:PassRole names the role in
                                 # errorMessage; a call denied at lambda:CreateFunction itself logs nothing of the
                                 # role (nothing to match).
                                 **_allowed_or_denied(
                                     {"requestParameters": {"role": [{"equals-ignore-case": api_role_arn}]}},
                                     _message_names(api_role_arn)),
                             }), topic),
        "sts": _rule(scope, "OtaDetectApiRoleAssumed", f"cms-{stage}-ota-detect-api-role-assumed",
                     "OTA API role assumed by a principal other than Lambda (W4)",
                     _assume_role_pattern(api_role_arn), topic),
    }
    topic.allow_rules([r.attr_arn for r in rules.values()])
    return rules


def add_halt_propagation_alarm(scope: Construct, *, stage: str, topic: OtaAlarmTopic) -> cloudwatch.Alarm:
    """``HaltPropagationMs`` (OtaSyncProcessor, OtaMetrics.HALT_PROPAGATION_MS) max over 1 minute > 10 s. Managed
    Flink publishes app metrics under ``AWS/KinesisAnalytics`` with dimension ``Application``."""
    alarm = cloudwatch.Alarm(
        scope, "OtaHaltPropagationAlarm",
        alarm_name=halt_propagation_alarm_name(stage),
        alarm_description="OTA halt reached the sync app more than 10 s after decidedAt (S9, D30)",
        metric=cloudwatch.Metric(
            namespace="AWS/KinesisAnalytics", metric_name=HALT_PROPAGATION_METRIC,
            dimensions_map={"Application": ota_sync_app_name(stage)},
            statistic="Maximum", period=Duration.minutes(1),
        ),
        threshold=HALT_PROPAGATION_THRESHOLD_MS,
        evaluation_periods=1,
        comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
        treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
    )
    alarm.add_alarm_action(cw_actions.SnsAction(topic.topic))
    return alarm


def _alarm(scope: Construct, cid: str, *, name: str, description: str, metric: cloudwatch.IMetric,
           threshold: float, evaluation_periods: int, missing: cloudwatch.TreatMissingData,
           topic: OtaAlarmTopic) -> cloudwatch.Alarm:
    alarm = cloudwatch.Alarm(
        scope, cid, alarm_name=name, alarm_description=description, metric=metric, threshold=threshold,
        evaluation_periods=evaluation_periods, datapoints_to_alarm=evaluation_periods,
        comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD, treat_missing_data=missing,
    )
    alarm.add_alarm_action(cw_actions.SnsAction(topic.topic))
    return alarm


def _flink_metric(app_name: str, metric_name: str, period: Duration) -> cloudwatch.Metric:
    return cloudwatch.Metric(namespace=FLINK_NAMESPACE, metric_name=metric_name,
                             dimensions_map={"Application": app_name}, statistic="Maximum", period=period)


def _increase(metric: cloudwatch.Metric, label: str) -> cloudwatch.MathExpression:
    """A Flink counter is cumulative since the job started: alarm on its growth, not its value."""
    return cloudwatch.MathExpression(expression="DIFF(m)", using_metrics={"m": metric}, label=label,
                                     period=metric.period)


def add_flink_app_alarms(scope: Construct, *, cid: str, app_name: str,
                         topic: OtaAlarmTopic) -> list[cloudwatch.Alarm]:
    """``fullRestarts`` increased in a 5-minute period, and ``downtime`` > 0 over 1 minute. Missing downtime data
    breaches: a deployed OTA app that publishes nothing is not running."""
    restarts = _alarm(
        scope, f"{cid}FullRestartsAlarm", name=f"{app_name}-full-restarts",
        description=f"{app_name} restarted (fullRestarts increased)",
        metric=_increase(_flink_metric(app_name, "fullRestarts", Duration.minutes(5)), "fullRestarts increase"),
        threshold=0, evaluation_periods=1, missing=cloudwatch.TreatMissingData.NOT_BREACHING, topic=topic)
    downtime = _alarm(
        scope, f"{cid}DowntimeAlarm", name=f"{app_name}-downtime",
        description=f"{app_name} is down (downtime > 0, or no metrics)",
        metric=_flink_metric(app_name, "downtime", Duration.minutes(1)),
        threshold=0, evaluation_periods=1, missing=cloudwatch.TreatMissingData.BREACHING, topic=topic)
    return [restarts, downtime]


def add_status_app_alarms(scope: Construct, *, app_name: str, topic: OtaAlarmTopic) -> list[cloudwatch.Alarm]:
    """The status app's "wave not evaluated" counters (review: the halt side fails open while they grow) and its
    two write-failure counters.
    ``ThresholdsMalformed`` grew in a 1-minute period (the counter is cumulative since job start, so the alarm
    alarms on growth and clears once the malformed row is fixed); ``CampaignReadFailed`` grew in each of 3
    consecutive 5-minute periods; ``CampaignTableUnavailable`` and ``StatusWriteRejected`` grew in one 5-minute
    period. The status app's counters are ``OtaSyncMetrics.Flink`` counters that register on their first ``inc``,
    so growth is :func:`_first_or_increase` (counts the first failure of a job run), not ``DIFF(m)`` (prompt 302,
    from p294)."""
    malformed = _alarm(
        scope, "OtaStatusThresholdsMalformedAlarm", name=f"{app_name}-thresholds-malformed",
        description="OTA status app read malformed wave thresholds: that wave has no health check",
        metric=_first_or_increase(_flink_metric(app_name, THRESHOLDS_MALFORMED_METRIC, Duration.minutes(1)),
                         "ThresholdsMalformed increase"),
        threshold=0, evaluation_periods=1, missing=cloudwatch.TreatMissingData.NOT_BREACHING, topic=topic)
    read_failed = _alarm(
        scope, "OtaStatusCampaignReadFailedAlarm", name=f"{app_name}-campaign-read-failed",
        description="OTA status app keeps failing to read campaign rows: those waves have no health check",
        metric=_first_or_increase(_flink_metric(app_name, CAMPAIGN_READ_FAILED_METRIC, Duration.minutes(5)),
                         "CampaignReadFailed increase"),
        threshold=0, evaluation_periods=CAMPAIGN_READ_FAILED_PERIODS,
        missing=cloudwatch.TreatMissingData.NOT_BREACHING, topic=topic)
    # A halt or WAVE_READY write that keeps failing while reads succeed is only counted, then slides out of the
    # window: alarm on any growth in one 5-minute period (security cycle 2, flink-status Suggestion).
    table_unavailable = _alarm(
        scope, "OtaStatusCampaignTableUnavailableAlarm", name=f"{app_name}-campaign-table-unavailable",
        description="OTA status app campaign-table call failed after its retries: a halt may not have landed",
        metric=_first_or_increase(_flink_metric(app_name, CAMPAIGN_TABLE_UNAVAILABLE_METRIC, Duration.minutes(5)),
                         "CampaignTableUnavailable increase"),
        threshold=0, evaluation_periods=1, missing=cloudwatch.TreatMissingData.NOT_BREACHING, topic=topic)
    write_rejected = _alarm(
        scope, "OtaStatusWriteRejectedAlarm", name=f"{app_name}-status-write-rejected",
        description="OTA status app had a DynamoDB write refused as invalid (a status row, halt or WAVE_READY)",
        metric=_first_or_increase(_flink_metric(app_name, STATUS_WRITE_REJECTED_METRIC, Duration.minutes(5)),
                         "StatusWriteRejected increase"),
        threshold=0, evaluation_periods=1, missing=cloudwatch.TreatMissingData.NOT_BREACHING, topic=topic)
    return [malformed, read_failed, table_unavailable, write_rejected]


FIRST_OR_INCREASE_EXPRESSION = "IF(DIFF(FILL(m, 0)) < 0, FILL(m, 0), DIFF(FILL(m, 0)))"


def _first_or_increase(metric: cloudwatch.Metric, label: str) -> cloudwatch.MathExpression:
    """Growth of a counter that exists only after its first ``inc``: ``OtaSyncMetrics.Flink`` registers a counter
    on its first increment, so before a failure the metric has no data, and the first datapoint of a job run is
    already 1. ``DIFF(m)`` has no earlier point to subtract there and returns nothing, so it misses the first failure
    (checked on the sync app's ``RefusedRulesUnknown`` with GetMetricData, prompt 294). ``FILL(m, 0)`` gives the
    periods before it a 0 inside the alarm's evaluation range (a sliding window retrieves more points than
    Evaluation Periods), so the first failure reads as an increase of 1. A drop can only be a job restart (the
    counter is monotonic within a run), so a negative DIFF reads as the new run's value: a restart's first failure
    that lands in the period right after the old run's last point still alarms (security p294 c1 S1). Checked with
    GetMetricData on ``RefusedRulesUnknown``: ``21`` at its first point, ``0`` at the 17:13Z restart where DIFF was -47.

    Limits: a reporter gap of a whole period while the job keeps running reads the next point as the full running
    total (one spurious alarm; noisy, not silent). ``Maximum`` over the Application dimension is exact only at
    parallelism 1 (the OTA apps today); at parallelism > 1 a failing subtask whose counter is not the largest is
    missed, so a scale-out must revisit the statistic. A restart whose first value equals the old run's last value
    in the next period reads as no growth (DIFF 0); the run's next failure alarms (review p294 c2 S1)."""
    return cloudwatch.MathExpression(expression=FIRST_OR_INCREASE_EXPRESSION, using_metrics={"m": metric},
                                     label=label, period=metric.period)


def add_sync_app_read_alarms(scope: Construct, *, app_name: str, topic: OtaAlarmTopic) -> list[cloudwatch.Alarm]:
    """``CarReadFailed`` and ``LksReadFailed`` grew in a 5-minute period, counting the first failure of a job run.
    The sync app emits them only after a failure, so missing data is not breaching."""
    return [
        _alarm(scope, f"OtaSync{metric}Alarm", name=f"{app_name}-{suffix}", description=description,
               metric=_first_or_increase(_flink_metric(app_name, metric, Duration.minutes(5)), f"{metric} increase"),
               threshold=0, evaluation_periods=1, missing=cloudwatch.TreatMissingData.NOT_BREACHING, topic=topic)
        for metric, suffix, description in SYNC_READ_FAILED_METRICS
    ]


def sync_no_wave_open_alarm_name(app_name: str) -> str:
    return f"{app_name}-no-wave-open"


def add_sync_app_stall_alarm(scope: Construct, *, app_name: str, topic: OtaAlarmTopic) -> cloudwatch.Alarm:
    """``CheckinNoWaveOpen`` grew in each of :data:`NO_WAVE_OPEN_PERIODS` consecutive 5-minute periods: a running
    campaign stalled (its cars check in, nothing is offered or refused at the wave stage), as after a stateless start
    that lost the wave authorizations (prompt 421). The counter exists only after its first increment, so growth is
    :func:`_first_or_increase`, and missing data is not breaching."""
    return _alarm(
        scope, "OtaSyncNoWaveOpenAlarm", name=sync_no_wave_open_alarm_name(app_name),
        description=("OTA sync app: a RUNNING campaign's cars check in but no wave authorization is known for it, so "
                     "nothing is offered (check ota-control and the campaign's stored authorizations)"),
        metric=_first_or_increase(_flink_metric(app_name, CHECKIN_NO_WAVE_OPEN_METRIC, Duration.minutes(5)),
                                  "CheckinNoWaveOpen increase"),
        threshold=0, evaluation_periods=NO_WAVE_OPEN_PERIODS, missing=cloudwatch.TreatMissingData.NOT_BREACHING,
        topic=topic)


def sync_backstop_refused_alarm_name(app_name: str) -> str:
    return f"{app_name}-backstop-field-refused"


def add_sync_app_backstop_refused_alarm(scope: Construct, *, app_name: str, topic: OtaAlarmTopic) -> cloudwatch.Alarm:
    """``BackstopFieldRefused`` grew in a 5-minute period: an ``ota-campaigns`` authorization, open halt or cancel
    did not parse, so the campaigns-table backstop no longer covers that record if its ``ota-control`` record is lost
    (prompt 421, review c1 S2). Zero in steady state; every 30 s refresh repeats a refusal, so one period is enough."""
    return _alarm(
        scope, "OtaSyncBackstopFieldRefusedAlarm", name=sync_backstop_refused_alarm_name(app_name),
        description=("OTA sync app could not derive a wave open, halt or cancel from an ota-campaigns row: the "
                     "campaigns-table backstop does not cover that record"),
        metric=_first_or_increase(_flink_metric(app_name, BACKSTOP_FIELD_REFUSED_METRIC, Duration.minutes(5)),
                                  "BackstopFieldRefused increase"),
        threshold=0, evaluation_periods=1, missing=cloudwatch.TreatMissingData.NOT_BREACHING, topic=topic)


def add_ce_forwarder_iterator_age_alarm(scope: Construct, *, function_name: str,
                                        topic: OtaAlarmTopic) -> cloudwatch.Alarm:
    """``IteratorAge`` (AWS/Lambda, maximum over 5 minutes) > 10 minutes on the critical-events forwarder."""
    return _alarm(
        scope, "OtaCeForwarderIteratorAgeAlarm", name=f"{function_name}-iterator-age",
        description="Critical-event forwarder is behind its stream (a blocked shard stops critical-event counting)",
        metric=cloudwatch.Metric(namespace="AWS/Lambda", metric_name="IteratorAge",
                                 dimensions_map={"FunctionName": function_name}, statistic="Maximum",
                                 period=Duration.minutes(5)),
        threshold=CE_FORWARDER_ITERATOR_AGE_THRESHOLD_MS, evaluation_periods=1,
        missing=cloudwatch.TreatMissingData.NOT_BREACHING, topic=topic)


CONTROL_REFUSED_NAMESPACE = "CMS/Ota"
CONTROL_REFUSED_METRIC = "ControlRefused"
"""EMF metric the OTA API emits (no dimensions) for an acknowledged terminal ``ota-control`` refusal
(``services/ota/control.py`` ``METRIC_NAMESPACE`` / ``CONTROL_REFUSED_METRIC``; a test keeps them equal)."""


def control_refused_alarm_name(function_name: str) -> str:
    return f"{function_name}-control-refused"


def add_control_refused_alarm(scope: Construct, *, function_name: str, topic: OtaAlarmTopic) -> cloudwatch.Alarm:
    """``ControlRefused`` (sum over 5 minutes) > 0: a wave wake-up was refused for good and acknowledged, so the
    wave stays closed until an operator acts."""
    return _alarm(
        scope, "OtaControlRefusedAlarm", name=control_refused_alarm_name(function_name),
        description="OTA API acknowledged an ota-control record it refused for good (the wave did not open)",
        metric=cloudwatch.Metric(namespace=CONTROL_REFUSED_NAMESPACE, metric_name=CONTROL_REFUSED_METRIC,
                                 statistic="Sum", period=Duration.minutes(5)),
        threshold=0, evaluation_periods=1, missing=cloudwatch.TreatMissingData.NOT_BREACHING, topic=topic)


# ---------------------------------------------------------------- audit trail

class OtaAuditTrail(NestedStack):
    """The OTA CloudTrail trail and its bucket, as a nested stack of OtaStack (OtaStack's own template keeps exactly
    one bucket, the artifact bucket)."""

    def __init__(self, scope: Construct, cid: str, *, stage: str, region: str, account: str,
                 artifact_bucket_name: str, existing_management_trail: str | None) -> None:
        super().__init__(scope, cid, description=f"cms-{stage} OTA audit trail")
        bucket_name = audit_bucket_name(stage, region, account)
        if not Token.is_unresolved(bucket_name) and len(bucket_name) > S3_BUCKET_NAME_MAX:
            raise ValueError(f"OtaAuditTrail: bucket name {bucket_name!r} exceeds {S3_BUCKET_NAME_MAX} chars")
        trail_name = audit_trail_name(stage)
        trail_arn = f"arn:{self.partition}:cloudtrail:{region}:{account}:trail/{trail_name}"

        self.bucket = s3.Bucket(
            self, "AuditBucket", bucket_name=bucket_name,
            removal_policy=RemovalPolicy.RETAIN,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            encryption=s3.BucketEncryption.S3_MANAGED,
            enforce_ssl=True,
            lifecycle_rules=[s3.LifecycleRule(id="AuditRetention", enabled=True,
                                              expiration=Duration.days(AUDIT_RETENTION_DAYS))],
        )
        cloudtrail_sp = iam.ServicePrincipal("cloudtrail.amazonaws.com")
        source = {"StringEquals": {"aws:SourceArn": trail_arn}}
        self.bucket.add_to_resource_policy(iam.PolicyStatement(
            sid="CloudTrailAclCheck", principals=[cloudtrail_sp], actions=["s3:GetBucketAcl"],
            resources=[self.bucket.bucket_arn], conditions=source,
        ))
        self.bucket.add_to_resource_policy(iam.PolicyStatement(
            sid="CloudTrailWrite", principals=[cloudtrail_sp], actions=["s3:PutObject"],
            resources=[self.bucket.arn_for_objects(f"AWSLogs/{account}/*")],
            conditions={"StringEquals": {"aws:SourceArn": trail_arn,
                                         "s3:x-amz-acl": "bucket-owner-full-control"}},
        ))

        selectors = [cloudtrail.CfnTrail.AdvancedEventSelectorProperty(
            name="OtaArtifactReads",
            field_selectors=[
                cloudtrail.CfnTrail.AdvancedFieldSelectorProperty(field="eventCategory", equal_to=["Data"]),
                cloudtrail.CfnTrail.AdvancedFieldSelectorProperty(field="resources.type",
                                                                  equal_to=["AWS::S3::Object"]),
                cloudtrail.CfnTrail.AdvancedFieldSelectorProperty(field="eventName", equal_to=["GetObject"]),
                cloudtrail.CfnTrail.AdvancedFieldSelectorProperty(
                    field="resources.ARN",
                    starts_with=[f"arn:{self.partition}:s3:::{artifact_bucket_name}/{ARTIFACTS_PREFIX}"]),
            ],
        )]
        self.management_events = not existing_management_trail
        if self.management_events:
            selectors.append(cloudtrail.CfnTrail.AdvancedEventSelectorProperty(
                name="ManagementEvents",
                field_selectors=[cloudtrail.CfnTrail.AdvancedFieldSelectorProperty(
                    field="eventCategory", equal_to=["Management"])],
            ))
        self.trail = cloudtrail.CfnTrail(
            self, "Trail", trail_name=trail_name, is_logging=True, is_multi_region_trail=True,
            include_global_service_events=True, enable_log_file_validation=True,
            s3_bucket_name=self.bucket.bucket_name, advanced_event_selectors=selectors,
        )
        self.trail.node.add_dependency(self.bucket.policy)
        Aspects.of(self).add(BucketRetainAspect())


# ---------------------------------------------------------------- us-east-1 stack

class OtaGlobalDetectionStack(Stack):
    """IAM rules on the OTA API role, in us-east-1 (``cms-<stage>-ota-detection-global``).

    IAM is a global service and its CloudTrail events arrive in us-east-1 only, so these rules cannot live in the main
    region. The stack has its own ``cms-<stage>-ota-alarms`` topic and email subscription, resolved from SSM
    ``/cms/<stage>/ota/alarm-email`` **in us-east-1**: that parameter must exist in us-east-1 as well as in the main
    region, or the deploy fails. The role name is built from ``api_role_name(stage, main_region)`` (a string, no
    cross-stack reference). An ``sts:AssumeRole`` rule is repeated here because calls to the global STS endpoint are
    logged in us-east-1, not the main region.
    """

    def __init__(self, scope: Construct, construct_id: str, *, stage: str, api_role_name: str,
                 **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        if not stage or not api_role_name:
            raise ValueError("OtaGlobalDetectionStack: stage and api_role_name are required")
        if not Token.is_unresolved(self.region) and self.region != GLOBAL_REGION:
            raise ValueError(f"OtaGlobalDetectionStack: must deploy to {GLOBAL_REGION}, not {self.region}")
        self.alarm_topic = OtaAlarmTopic(self, "OtaAlarms", stage=stage)
        api_role_arn = f"arn:{self.partition}:iam::{self.account}:role/{api_role_name}"
        self.rules = {
            "iam": _rule(self, "OtaDetectApiRolePolicyChange", f"cms-{stage}-ota-detect-api-role-policy",
                         "OTA API role trust or permission policy change (W4)",
                         _api_call("aws.iam", "iam.amazonaws.com", {
                             "eventName": list(IAM_ROLE_EVENTS),
                             # IAM resolves role names ignoring case (security review p422 W1). A denied IAM
                             # call names the role as "on resource: role <name>" (record
                             # 2026-12-18T00:31:35Z), not by ARN.
                             **_allowed_or_denied(
                                 {"requestParameters": {"roleName": [{"equals-ignore-case": api_role_name}]}},
                                 _message_names(f"role {api_role_name}")),
                         }), self.alarm_topic),
            "sts": _rule(self, "OtaDetectApiRoleAssumedGlobal", f"cms-{stage}-ota-detect-api-role-assumed",
                         "OTA API role assumed through the global STS endpoint by a principal other than Lambda (W4)",
                         _assume_role_pattern(api_role_arn), self.alarm_topic),
        }
        self.alarm_topic.allow_rules([r.attr_arn for r in self.rules.values()])
