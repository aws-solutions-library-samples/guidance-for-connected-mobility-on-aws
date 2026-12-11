# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""CMS owner-visit-history writer stack.

Spec `.kiro/specs/2026-11-13-owner-after-visit/` § C.

One EventBridge rule on the DMS bus fires when a repair order reaches
Delivered, Invoiced, or Closed.  The Lambda writer verifies eligibility
(retail, non-fleet-booking, owner car) and writes one CMS service-history
row per RO (idempotent via a ledger table).

## Gated on the DMS bus being configured

No ``dmsEventBusName`` context and no ``DMS_EVENT_BUS_NAME`` env var → empty
stack, matching the posture ``DmsServiceEventsStack`` takes.  A stage without
a DMS bus synthesises an empty stack rather than a rule that fires never.

## Why a new stack rather than adding to DmsServiceEventsStack

``DmsServiceEventsStack`` was written for a different purpose (cache
invalidation) and carries its own unreviewed work in this spec cycle.  A
separate stack keeps the diff clean and avoids cross-spec coupling.

## KMS notes

``dms-{stage}-repair-orders`` and ``dms-{stage}-rooftops`` are encrypted with
the DMS stack's CMK (alias/dms-{stage}-storage).  DynamoDB calls KMS on the
caller's behalf; without the grant every GetItem returns AccessDeniedException.
Pattern: ``vehicle_snapshot_stack.py:321``.

CMS tables (vehicles, service-history) use AWS_MANAGED encryption — no explicit
KMS grant is required; the DynamoDB service manages the key transparently.
"""
from __future__ import annotations

import os

from aws_cdk import (
    Duration,
    RemovalPolicy,
    Stack,
    aws_cloudwatch as cloudwatch,
    aws_cloudwatch_actions as cw_actions,
    aws_dynamodb as dynamodb,
    aws_events as events,
    aws_events_targets as targets,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_logs as logs,
    aws_sns as sns,
    aws_sqs as sqs,
)
from constructs import Construct

#: EventBridge event selectors — matches what DMS publishes.
DMS_EVENT_SOURCE = "dms.service-lane"
DMS_RO_STATUS_DETAIL_TYPE = "dms.ro.status_changed"

#: ``to_status`` values that indicate a finished visit (spec § Decision 2).
#: The Lambda further discriminates ``Closed`` by ``from_status``; the rule
#: fires for all three so the Lambda can apply that check itself.
FINISHED_STATUSES: list[str] = ["Delivered", "Invoiced", "Closed"]

#: GSI name for VIN → vehicleId resolution (storage_stack.py:512).
VIN_INDEX_NAME = "vin-index"


class OwnerVisitHistoryStack(Stack):
    """EventBridge rule + writer Lambda + ledger table for completed-visit history."""

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        stage: str,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        self.fn = None
        self.ledger_table = None
        self.dlq = None
        self.rule = None

        dms_bus_name = (
            self.node.try_get_context("dmsEventBusName")
            or os.environ.get("DMS_EVENT_BUS_NAME", "")
        ).strip()

        if not dms_bus_name:
            # Deliberately silent.  ``app.py`` only instantiates this stack when
            # the operator opts in; a stage without a DMS bus should synthesise an
            # empty stack rather than fail.
            return

        # ── Ledger table ──────────────────────────────────────────────────────
        # Records "this RO's history row has been claimed / written" to prevent
        # duplicate writes on EventBridge retries and replayed events.
        # PK = ro_id.  RETAIN because losing the ledger could allow duplicate
        # history rows; PITR for point-in-time recovery.
        # AWS-managed encryption (no CMK) matches the other CMS storage tables.
        self.ledger_table = dynamodb.Table(
            self, "OwnerVisitLedger",
            table_name=f"cms-{stage}-owner-visit-ledger",
            partition_key=dynamodb.Attribute(
                name="ro_id", type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
        )

        # ── DLQ ───────────────────────────────────────────────────────────────
        # Two writers, one message shape (the raw event as the body): the rule target's DLQ
        # (EventBridge could not deliver) and the function's own DLQ (the handler failed after
        # Lambda's two async retries). Review cycle 2 W1: an on-failure destination would nest the
        # event under ``requestPayload`` and a re-drive of that body is dropped as a bad event.
        # 14-day retention keeps events long enough for manual investigation.
        self.dlq = sqs.Queue(
            self, "OwnerVisitHistoryDlq",
            queue_name=f"cms-{stage}-owner-visit-history-dlq",
            retention_period=Duration.days(14),
        )

        # ── Writer Lambda ──────────────────────────────────────────────────────
        self.fn = lambda_.Function(
            self, "OwnerVisitHistoryFunction",
            function_name=f"cms-{stage}-owner-visit-history",
            runtime=lambda_.Runtime.PYTHON_3_13,
            handler="handler.handler",
            code=lambda_.Code.from_asset(
                "../services/owner_visit_history",
                exclude=["tests", "tests/**", "__pycache__", "**/__pycache__"],
            ),
            timeout=Duration.seconds(30),
            log_retention=logs.RetentionDays.ONE_MONTH,
            dead_letter_queue=self.dlq,
            retry_attempts=2,
            logging_format=lambda_.LoggingFormat.JSON,
            application_log_level_v2=lambda_.ApplicationLogLevel.INFO,
            description=(
                f"{construct_id}: write one CMS service-history row per finished "
                "DMS repair order (spec 2026-11-13-owner-after-visit § B)"
            ),
            environment={
                "DMS_REPAIR_ORDERS_TABLE": f"dms-{stage}-repair-orders",
                "DMS_ROOFTOPS_TABLE": f"dms-{stage}-rooftops",
                "VEHICLES_TABLE": f"cms-{stage}-storage-vehicles",
                "SERVICE_HISTORY_TABLE": f"cms-{stage}-storage-service-history",
                "LEDGER_TABLE": self.ledger_table.table_name,
            },
        )


        # ── IAM grants (exact ARNs, no wildcard on DynamoDB resources) ────────
        #
        # Identity-side grants rather than resource-side (table.grant_*) avoid
        # cross-stack dependency cycles — these tables belong to other stacks.
        # Same rationale as DmsServiceEventsStack (search F6.1 in storage_stack.py).

        # DMS repair-orders: GetItem only (read the full RO for eligibility + content).
        self.fn.add_to_role_policy(iam.PolicyStatement(
            sid="DmsRepairOrdersGetItem",
            effect=iam.Effect.ALLOW,
            actions=["dynamodb:GetItem"],
            resources=[
                f"arn:aws:dynamodb:{self.region}:{self.account}"
                f":table/dms-{stage}-repair-orders"
            ],
        ))

        # DMS rooftops: GetItem (resolve dealer name for the history row).
        self.fn.add_to_role_policy(iam.PolicyStatement(
            sid="DmsRooftopsGetItem",
            effect=iam.Effect.ALLOW,
            actions=["dynamodb:GetItem"],
            resources=[
                f"arn:aws:dynamodb:{self.region}:{self.account}"
                f":table/dms-{stage}-rooftops"
            ],
        ))

        # CMS vehicles: GetItem on the table (fetch the vehicle row after VIN lookup).
        # Separated from the Query grant to avoid implicitly allowing Query on the table.
        self.fn.add_to_role_policy(iam.PolicyStatement(
            sid="CmsVehiclesGetItem",
            effect=iam.Effect.ALLOW,
            actions=["dynamodb:GetItem"],
            resources=[
                f"arn:aws:dynamodb:{self.region}:{self.account}"
                f":table/cms-{stage}-storage-vehicles"
            ],
        ))

        # CMS vehicles: Query on the VIN index only — same rationale as
        # DmsServiceEventsStack (scoped to the INDEX ARN so a revert to scanning
        # fails on permissions rather than degrading quietly).
        self.fn.add_to_role_policy(iam.PolicyStatement(
            sid="CmsVehiclesQueryVinIndex",
            effect=iam.Effect.ALLOW,
            actions=["dynamodb:Query"],
            resources=[
                f"arn:aws:dynamodb:{self.region}:{self.account}"
                f":table/cms-{stage}-storage-vehicles"
                f"/index/{VIN_INDEX_NAME}"
            ],
        ))

        # CMS service-history: PutItem (write the history row) + GetItem (resume check).
        self.fn.add_to_role_policy(iam.PolicyStatement(
            sid="CmsServiceHistoryPutGet",
            effect=iam.Effect.ALLOW,
            actions=["dynamodb:PutItem", "dynamodb:GetItem"],
            resources=[
                f"arn:aws:dynamodb:{self.region}:{self.account}"
                f":table/cms-{stage}-storage-service-history"
            ],
        ))

        # Ledger: full idempotency lifecycle — claim (PutItem), resume read (GetItem),
        # mark written (UpdateItem).
        self.fn.add_to_role_policy(iam.PolicyStatement(
            sid="LedgerReadWrite",
            effect=iam.Effect.ALLOW,
            actions=["dynamodb:PutItem", "dynamodb:GetItem", "dynamodb:UpdateItem"],
            resources=[self.ledger_table.table_arn],
        ))

        # KMS — DMS table CMK via DynamoDB ViaService.
        # dms-{stage}-repair-orders and dms-{stage}-rooftops are both encrypted
        # with alias/dms-{stage}-storage.  DynamoDB calls KMS on the caller's behalf
        # for every GetItem; without this statement every call returns
        # AccessDeniedException: kms:Decrypt.
        # ResourceAliases narrows to the DMS CMK; ViaService limits use to DynamoDB
        # calls in this region.
        # Pattern: vehicle_snapshot_stack.py:321.
        # CMS tables use AWS_MANAGED — no KMS grant required for them.
        self.fn.add_to_role_policy(iam.PolicyStatement(
            sid="DmsTableKmsDecrypt",
            effect=iam.Effect.ALLOW,
            actions=["kms:Decrypt", "kms:DescribeKey"],
            resources=[f"arn:aws:kms:{self.region}:{self.account}:key/*"],
            conditions={
                "StringEquals": {
                    "kms:ViaService": f"dynamodb.{self.region}.amazonaws.com",
                },
                "ForAnyValue:StringEquals": {
                    "kms:ResourceAliases": [f"alias/dms-{stage}-storage"],
                },
            },
        ))

        # ── EventBridge rule ───────────────────────────────────────────────────
        # ``from_event_bus_name`` rather than creating the bus: the DMS bus is
        # owned by the DMS account/stack.
        dms_bus = events.EventBus.from_event_bus_name(
            self, "DmsEventBus", dms_bus_name
        )

        self.rule = events.Rule(
            self, "DmsRoFinishedRule",
            rule_name=f"cms-{stage}-dms-ro-finished",
            description=(
                "Trigger CMS owner-visit-history writer when a DMS repair order "
                "reaches Delivered, Invoiced, or Closed "
                "(spec 2026-11-13-owner-after-visit § C)"
            ),
            event_bus=dms_bus,
            event_pattern=events.EventPattern(
                # Same-account events only (security review cycle 1 S1; the AVX rule on this bus
                # does the same), so a later bus-policy change can't open the writer to other accounts.
                account=[self.account],
                source=[DMS_EVENT_SOURCE],
                detail_type=[DMS_RO_STATUS_DETAIL_TYPE],
                detail={"to_status": FINISHED_STATUSES},
            ),
        )
        self.rule.add_target(
            targets.LambdaFunction(
                self.fn,
                retry_attempts=2,
                dead_letter_queue=self.dlq,
            )
        )

        # ── Alarms ─────────────────────────────────────────────────────────────
        operator_topic = sns.Topic.from_topic_arn(
            self, "OperatorAlarmsTopic",
            f"arn:aws:sns:{self.region}:{self.account}:cms-{stage}-simulation-alarms",
        )

        errors_alarm = cloudwatch.Alarm(
            self, "WriterErrorsAlarm",
            alarm_name=f"cms-{stage}-owner-visit-history-errors",
            alarm_description=(
                "The owner-visit-history Lambda raised an exception. "
                "Lambda retries it twice; if the retries also fail, the raw event lands in "
                f"cms-{stage}-owner-visit-history-dlq (see the DLQ-depth alarm). "
                "Check the Lambda logs for the ro_id and error."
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

        dlq_alarm = cloudwatch.Alarm(
            self, "DlqDepthAlarm",
            alarm_name=f"cms-{stage}-owner-visit-history-dlq-depth",
            alarm_description=(
                "The owner-visit-history DLQ has at least one unprocessed event. "
                "Each message body is the raw DMS event (from the function's DLQ after Lambda's "
                "retries, or the rule target's DLQ after a delivery failure). After fixing the "
                "cause, re-send the body to the function; the writer is idempotent on ro_id."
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

        # If Lambda can't write to its DLQ it drops the event and emits DeadLetterErrors
        # (security review cycle 1 S2): page on it, because the errors alarm's text assumes the DLQ.
        dle_alarm = cloudwatch.Alarm(
            self, "DeadLetterErrorsAlarm",
            alarm_name=f"cms-{stage}-owner-visit-history-dead-letter-errors",
            alarm_description=(
                "Lambda could not send a failed owner-visit event to its DLQ, so the event is lost. "
                "Check the function's DLQ permission and the queue, then rebuild the row from the "
                "repair order (the writer is idempotent on ro_id)."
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
