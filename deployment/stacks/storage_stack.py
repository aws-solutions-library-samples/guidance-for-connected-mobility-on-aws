"""
Storage Stack - DynamoDB tables matching existing target-account schema exactly
"""

from aws_cdk import (
    Stack,
    SymlinkFollowMode,
    aws_events as events,
    aws_events_targets as events_targets,
    aws_cloudwatch as cloudwatch,
    aws_cloudwatch_actions as cw_actions,
    aws_dynamodb as dynamodb,
    aws_s3 as s3,
    aws_sns as sns,
    aws_lambda as lambda_,
    aws_lambda_event_sources as lambda_events,
    aws_iam as iam,
    aws_logs as logs,
    aws_ssm as ssm,
    CfnOutput,
    RemovalPolicy,
    Duration,
    Fn
)
from constructs import Construct
from typing import Dict
import json
import os

from stacks import _platform_keys
from stacks._trips_indexes import TRIPS_TOTALS_ATTRIBUTES, TRIPS_TOTALS_INDEX

try:
    import stacks._live_tier_naming as _lt_naming  # noqa: PLC0415
except ImportError:
    import _live_tier_naming as _lt_naming  # type: ignore[no-redef]  # noqa: PLC0415


class StorageStack(Stack):
    
    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)
        
        # Initialize tables dictionary
        self.tables: Dict[str, dynamodb.Table] = {}
        stage = os.environ.get("DEPLOYMENT_STAGE", "dev")
        
        # Vehicle Telemetry Table - matches cms-0a0e68e9-telemetry
        self.tables['telemetry'] = dynamodb.Table(
            self, "TelemetryTable",
            table_name=f"{construct_id}-telemetry",
            partition_key=dynamodb.Attribute(
                name="vehicleId",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="timestamp",
                type=dynamodb.AttributeType.NUMBER
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            stream=dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,
            time_to_live_attribute="ttl",
            encryption=dynamodb.TableEncryption.AWS_MANAGED
        )
        
        # Add GSI for tripId-timestamp queries
        self.tables['telemetry'].add_global_secondary_index(
            index_name="tripId-timestamp-index",
            partition_key=dynamodb.Attribute(
                name="tripId",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="timestamp",
                type=dynamodb.AttributeType.NUMBER
            )
        )
        
        # Service History Table - Create if the CFN resource doesn't already own one.
        # Note: CDK's from_table_name is lazy (never throws), so a try/except around
        # it was previously a no-op and the branch that creates the table never ran.
        # Now we always create the table via CloudFormation; DDB will return
        # AlreadyExists if a pre-existing table with this name is owned by another
        # stack, which is an explicit error we want the operator to see.
        self.tables['service_history'] = dynamodb.Table(
            self, "ServiceHistoryTable",
            table_name=f"{construct_id}-service-history",
            partition_key=dynamodb.Attribute(
                name="vehicleId",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="serviceDate",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            stream=dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,
            encryption=dynamodb.TableEncryption.AWS_MANAGED
        )

        # GSI for service type queries
        self.tables['service_history'].add_global_secondary_index(
            index_name="ServiceTypeIndex",
            partition_key=dynamodb.Attribute(
                name="serviceType",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="serviceDate",
                type=dynamodb.AttributeType.STRING
            )
        )

        # GSI for dealer queries
        self.tables['service_history'].add_global_secondary_index(
            index_name="DealerIndex",
            partition_key=dynamodb.Attribute(
                name="dealerId",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="serviceDate",
                type=dynamodb.AttributeType.STRING
            )
        )
        
        # S3 bucket for service invoices - see note on service_history above:
        # from_bucket_name is lazy and doesn't throw, so the except branch never ran.
        # Bucket name suffixed with -{region}-{account} per spec
        # `2026-06-03-cms-storage-bucket-region-suffix` — S3 names are
        # global; suffix prevents cross-region collision on deploy.
        #
        # IMPORTANT — 63-char DNS-compliant limit (S3 + boto3 SDK).
        # The data-shape qualifier MUST stay short: dropping the
        # `-service-` infix from the original `service-invoices` was
        # a regression fix for `ap-northeast-1` (issue
        # `2026-06-03-storage-bucket-name-too-long-ap-northeast-1`).
        # Worst case (staging+14-char-region+12-digit-account): 56
        # chars; full math table in
        # `issues/2026-06-03-storage-bucket-name-too-long-ap-northeast-1/report.md`.
        # Regression assertion lives at
        # `deployment/scripts/test_bucket_name_lengths.py`.
        self.invoice_bucket = s3.Bucket(
            self, "ServiceInvoiceBucket",
            bucket_name=f"{construct_id}-invoices-{self.region}-{self.account}",
            encryption=s3.BucketEncryption.S3_MANAGED,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            versioned=True,
            lifecycle_rules=[
                s3.LifecycleRule(
                    id="ArchiveOldInvoices",
                    transitions=[
                        s3.Transition(
                            storage_class=s3.StorageClass.GLACIER,
                            transition_after=Duration.days(365)
                        )
                    ]
                )
            ],
            removal_policy=RemovalPolicy.RETAIN
        )
        
        # Outputs
        # ServiceHistoryTableName output removed - generated automatically in loop below
        
        CfnOutput(self, "ServiceInvoiceBucketName",
            value=self.invoice_bucket.bucket_name,
            export_name=f"{construct_id}-service-invoice-bucket"
        )
        
        # Trips Table
        # OEM1 A2.2 — 5 new application-layer columns forward-compatible with NULL/0:
        #   engine_time_total_seconds  — total engine-on time for the trip (seconds)
        #   engine_time_idle_seconds   — engine idle time within the trip (seconds)
        #   fuel_consumed_liters       — total fuel consumed during the trip (liters)
        #   fuel_consumed_idle_liters  — fuel consumed while idling (liters)
        #   max_speed_mph              — maximum speed observed during the trip (mph)
        # DynamoDB has no schema; these are documented here so ops/tooling know
        # the expected attribute names. Existing rows without these attributes
        # are valid — consumers must treat absence as NULL/0.
        self.tables['trips'] = dynamodb.Table(
            self, "TripsTable",
            table_name=f"{construct_id}-trips",
            partition_key=dynamodb.Attribute(
                name="tripId",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            stream=dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,
            time_to_live_attribute="ttl",
            encryption=dynamodb.TableEncryption.AWS_MANAGED
        )
        
        # Add GSI for vehicleId queries (REQUIRED for Lambda API)
        self.tables['trips'].add_global_secondary_index(
            index_name="vehicleId-index",
            partition_key=dynamodb.Attribute(
                name="vehicleId",
                type=dynamodb.AttributeType.STRING
            )
        )

        # GSI for vehicle trip list sorted by startTime.
        # Used by GET /api/v1/vehicles/{id}/trips?page=N&limit=M so the API can
        # issue a Query with Limit + ScanIndexForward=false instead of fetching
        # every trip for the vehicle and paginating in memory (previously 7s for
        # vehicles with 600+ trips).
        self.tables['trips'].add_global_secondary_index(
            index_name="vehicleId-startTime-index",
            partition_key=dynamodb.Attribute(
                name="vehicleId",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="startTime",
                type=dynamodb.AttributeType.NUMBER
            )
        )

        # GSI for driver trip lookups.
        # Used by GET /api/v1/drivers/{driverId}/trips — before this existed the
        # Lambda issued a Query with IndexName='driverId-index' against a GSI
        # that wasn't defined, silently failing and rendering an empty trips
        # list on the driver detail page. Historical note: an earlier comment
        # claimed this was "added manually — do not add here to avoid drift",
        # but in fact no such GSI existed in prod. Folding it back into CDK.
        self.tables['trips'].add_global_secondary_index(
            index_name="driverId-index",
            partition_key=dynamodb.Attribute(
                name="driverId",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="startTime",
                type=dynamodb.AttributeType.NUMBER
            )
        )

        # GSI for the fleet-wide trip list, newest first (GET /api/v1/trips with no
        # vehicle; ADP spec 2026-10-04-cms-adp-convergence-stage2, S6). Only trips
        # stamped with fleetId are in it: the trip writers stamp it from the vehicle
        # row and a fleet move restamps (restamp_trip_fleet_ids.py for history).
        # ALL, like the table's other three indexes: the route lists 24 non-key
        # attributes and DynamoDB caps an INCLUDE list at 20 (S6.8's first deploy
        # was rejected; CMS issue 2026-10-08-trips-fleet-index-include-over-20-attributes).
        # Pinned by test_storage_stack_trips_fleet_index.py. On an existing table
        # CloudFormation creates one GSI per update: deploy this alone.
        self.tables['trips'].add_global_secondary_index(
            index_name="fleetId-startTime-index",
            partition_key=dynamodb.Attribute(
                name="fleetId",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="startTime",
                type=dynamodb.AttributeType.NUMBER
            ),
            projection_type=dynamodb.ProjectionType.ALL,
        )

        # Thin index for the dashboard aggregates refresher (spec
        # 2026-12-19-cost-defects-f1-f2, F1). The refresher sums trip count and
        # distance per vehicle every 15 minutes. It used to Scan this table, and a
        # Scan bills the whole ~3 KB row however narrow the projection: about
        # 523K read units a run, 350M a week on staging (~$190/month). A Query per
        # vehicle on this INCLUDE index reads ~100 bytes a trip instead.
        # Pinned by tests/test_storage_stack_trips_totals_index.py. On an existing
        # table CloudFormation creates one GSI per update, and the refresher fails
        # until the index is ACTIVE: deploy this stack, wait, then cms-<stage>-ui.
        self.tables['trips'].add_global_secondary_index(
            index_name=TRIPS_TOTALS_INDEX,
            partition_key=dynamodb.Attribute(
                name="vehicleId",
                type=dynamodb.AttributeType.STRING
            ),
            projection_type=dynamodb.ProjectionType.INCLUDE,
            non_key_attributes=list(TRIPS_TOTALS_ATTRIBUTES),
        )

        # Safety Events Table
        self.tables['safety_events'] = dynamodb.Table(
            self, "SafetyEventsTable",
            table_name=f"{construct_id}-safety-events",
            partition_key=dynamodb.Attribute(
                name="eventId",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            stream=dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,
            time_to_live_attribute="ttl",
            encryption=dynamodb.TableEncryption.AWS_MANAGED
        )
        
        # Add GSI for vehicleId queries (REQUIRED for Lambda API)
        self.tables['safety_events'].add_global_secondary_index(
            index_name="vehicleId-index",
            partition_key=dynamodb.Attribute(
                name="vehicleId",
                type=dynamodb.AttributeType.STRING
            )
        )
        
        # Add GSI for tripId queries
        self.tables['safety_events'].add_global_secondary_index(
            index_name="tripId-index",
            partition_key=dynamodb.Attribute(
                name="tripId",
                type=dynamodb.AttributeType.STRING
            )
        )
        
        # Add GSI for vehicleId-timestamp queries (proper design for time range queries)
        self.tables['safety_events'].add_global_secondary_index(
            index_name="vehicleId-timestamp-index",
            partition_key=dynamodb.Attribute(
                name="vehicleId",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="timestamp",
                type=dynamodb.AttributeType.NUMBER
            )
        )

        # GSI for driver safety-event lookups.
        # Before this, GET /api/v1/safety-events?driverId=X was a scan-with-filter
        # capped at Limit=100 — it only "saw" matches in the first 100 scanned
        # items, so drivers whose events were later in the scan order appeared
        # to have no events at all. Query on this GSI returns accurate counts.
        self.tables['safety_events'].add_global_secondary_index(
            index_name="driverId-index",
            partition_key=dynamodb.Attribute(
                name="driverId",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="timestamp",
                type=dynamodb.AttributeType.NUMBER
            )
        )

        # GSI for the fleet-wide safety-events list, newest first
        # (GET /api/v1/safety-events scoped to a fleet operator;
        # ADP spec 2026-10-04-cms-adp-convergence-stage2, Fix Group 7).
        #
        # Before this, _list_scoped scanned the whole safety-events table up to 16
        # pages until it held 50 of the caller's events. The rental operator's
        # fleet carried only 3 of ~2,938 events, so it read every page: 1,539 ms
        # after the field chunk, predicted ~5.4 s after delivery's 6,580 events
        # (decisions.md 2026-10-12). This index lets a scoped read fetch only the
        # caller's events; the fleet-wide trip list solved the same problem the
        # same way in S6.
        #
        # Only events stamped with fleetId are in it: SafetyProcessor and
        # GeofenceProcessor stamp from the vehicle row at write time, and the
        # restamp script fills in history (deployment/scripts/
        # restamp_safety_event_fleet_ids.py). A GSI's HASH-key attribute cannot
        # be empty, so an event with no vehicle row or no fleetId has no entry
        # here — scoped callers do not see it (admin or per-vehicle paths do).
        #
        # ALL, like the table's other four indexes: the fleet-wide route carries
        # back the full event row (safety_events_list.py; no projection cap trap
        # like trips' 24-attribute list, but ALL keeps the route code uniform).
        # Pinned by test_safety_events_fleet_index.py. On the existing table
        # CloudFormation creates one GSI per update: deploy this alone.
        self.tables['safety_events'].add_global_secondary_index(
            index_name="fleetId-timestamp-index",
            partition_key=dynamodb.Attribute(
                name="fleetId",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="timestamp",
                type=dynamodb.AttributeType.NUMBER
            ),
            projection_type=dynamodb.ProjectionType.ALL,
        )

        # Event Catalog GSIs created manually via AWS CLI
        # See: ./create-gsis.sh
        
        # ── Safety events: newest event per vehicle ───────────────────────────
        #
        # A scoped caller's GET /api/v1/safety-alerts reads the caller's vehicles
        # from vehicleId-timestamp-index, newest first, and stops once the page is
        # filled. To know which vehicles can still reach the page it needs each
        # vehicle's newest event time. This table holds it (`latestTs`), raised by
        # the stream updater below on every insert or update; only the backfill
        # script writes the completion marker main_api requires before using it.
        # issues/2026-10-01-safety-alerts-operator-scan, section "Fleet scale".
        #
        # Deliberately NOT in `self.tables`: flink_stack.py grants read/write on
        # every entry there (an unneeded writer, and a new cross-stack import that
        # pins this stack's exports), and the loop near the end of this file
        # exports every entry. main_api derives the name from
        # SAFETY_EVENTS_TABLE_NAME (+ "-latest"); its role's `table/*` grant already
        # covers Scan. stacks/test_safety_events_latest.py pins all of this.
        #
        # The stream on the safety-events table had no consumer before this one
        # (checked 2026-10-04 with list-event-source-mappings), so the updater is
        # its first and only reader. To turn this off, delete the marker row
        # before touching the mapping (see the alarm note below).
        self.safety_events_latest_table = dynamodb.Table(
            self, "SafetyEventsLatestTable",
            table_name=f"{construct_id}-safety-events-latest",
            partition_key=dynamodb.Attribute(
                name="vehicleId",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            encryption=dynamodb.TableEncryption.AWS_MANAGED
        )

        self.safety_event_latest_updater = lambda_.Function(
            self, "SafetyEventLatestUpdater",
            runtime=lambda_.Runtime.PYTHON_3_13,
            handler="handler.handler",
            code=lambda_.Code.from_asset(
                "../services/data_processing/lambda/safety_events_latest",
                exclude=["test_*.py", "__pycache__", "*.pyc"],
            ),
            timeout=Duration.seconds(60),
            memory_size=256,
            log_retention=logs.RetentionDays.ONE_MONTH,
            description=(
                f"{construct_id}: keep each vehicle's newest safety-event time "
                "for the scoped safety-alerts read"
            ),
            environment={
                # Name MUST match the handler's os.environ.get(); the CDK test
                # parses the handler source to check it.
                "SAFETY_EVENTS_LATEST_TABLE_NAME": self.safety_events_latest_table.table_name,
            },
        )

        # Identity-side grant with an explicit ARN, like the DMS publishers: the
        # updater's only write is a conditional UpdateItem on this one table.
        self.safety_event_latest_updater.add_to_role_policy(
            iam.PolicyStatement(
                sid="SafetyEventLatestUpdaterRaiseLatest",
                effect=iam.Effect.ALLOW,
                actions=["dynamodb:UpdateItem"],
                resources=[self.safety_events_latest_table.table_arn],
            )
        )

        # TRIM_HORIZON: the update is raise-only, so replaying the stream's last
        # 24 h is harmless, and it covers events written between this mapping's
        # creation and the backfill's scan. Retries default to "until the record
        # expires" (-1), set explicitly because a dropped record can hide an
        # event; `report_batch_item_failures` retries only what failed.
        self.safety_event_latest_updater.add_event_source(
            lambda_events.DynamoEventSource(
                self.tables['safety_events'],
                starting_position=lambda_.StartingPosition.TRIM_HORIZON,
                batch_size=100,
                retry_attempts=-1,
                report_batch_item_failures=True,
            )
        )

        # The updater falling behind is the one failure that makes the read wrong
        # rather than slow: a vehicle whose newest event never reached `latestTs`
        # can be skipped while the marker still says the table is complete. The
        # handler reports failed records instead of raising, so Lambda `Errors`
        # stays at 0; a stuck shard shows as IteratorAge instead (records retry until
        # they expire at 24 h). Three 5-minute periods over 15 minutes, so the
        # TRIM_HORIZON replay right after a deploy does not trip it.
        #
        # Sent to `cms-{stage}-simulation-alarms` by name (looked up, not a
        # construct reference, to keep the stacks independent). It is the CMS
        # topic that can deliver CloudWatch alarms: it uses a customer-managed key
        # that grants CloudWatch, has a confirmed email subscriber, and its alarm
        # actions succeed (alarm history, 2026-09-28). `cms-{stage}-flink-alarms`
        # could not until 2026-10-05, when it moved off the AWS-managed SNS key
        # (issues/2026-10-04-cms-flink-alarm-topic-cannot-deliver); this alarm stays here.
        #
        # Turning the fast path off: delete the marker row FIRST, then disable or
        # remove the mapping (docs/DEPLOYMENT.md § "Safety alerts latest-event table").
        # app.py names this stack `cms-{stage}-storage`; anything else would route
        # the alarm to a topic that does not exist, so fail synth instead.
        if not (construct_id.startswith("cms-") and construct_id.endswith("-storage")
                and len(construct_id) > len("cms--storage")):
            raise ValueError(f"storage stack id {construct_id!r} is not cms-<stage>-storage")
        _stage_for_alarms = construct_id[len("cms-"):-len("-storage")]
        self.safety_event_latest_lag_alarm = cloudwatch.Alarm(
            self, "SafetyEventLatestUpdaterLagAlarm",
            alarm_name=f"{construct_id}-safety-events-latest-updater-lag",
            alarm_description=(
                "safety-events latest-event updater is more than 15 min behind its stream. "
                "Scoped safety-alerts pages may omit new events: delete the '#backfill' row in "
                f"{construct_id}-safety-events-latest to fall back, fix the updater, then re-run "
                "deployment/scripts/backfill_safety_events_latest.py --apply."
            ),
            metric=self.safety_event_latest_updater.metric(
                "IteratorAge", statistic="Maximum", period=Duration.minutes(5)),
            threshold=15 * 60 * 1000,
            evaluation_periods=3,
            datapoints_to_alarm=3,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        _alarm_topic = sns.Topic.from_topic_arn(
            self, "OperatorAlarmsTopic",
            f"arn:aws:sns:{self.region}:{self.account}:cms-{_stage_for_alarms}-simulation-alarms",
        )
        self.safety_event_latest_lag_alarm.add_alarm_action(cw_actions.SnsAction(_alarm_topic))
        self.safety_event_latest_lag_alarm.add_ok_action(cw_actions.SnsAction(_alarm_topic))

        # Maintenance Events Table - Enhanced Schema with Repair Instructions
        # Core: alertId, vehicleId, timestamp, alertType, severity, message, status
        # Management: createdDate, lastUpdated, daysOpen, dueDate, priority, category
        # Cost/Duration: estimatedCost, estimatedDuration
        # Triggers: currentValue, thresholdValue, triggerField, triggerCondition
        # Repair: repairInstructions, manualReference, requiredTools, safetyWarnings
        # Context: currentMileage, driverId, tripId, lat, lng
        # See maintenance_alert_schema.md for complete field documentation
        self.tables['maintenance_events'] = dynamodb.Table(
            self, "MaintenanceEventsTable",
            table_name=f"{construct_id}-maintenance-alerts",
            partition_key=dynamodb.Attribute(
                name="alertId",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            stream=dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,
            time_to_live_attribute="ttl",
            encryption=dynamodb.TableEncryption.AWS_MANAGED
        )
        
        # Add GSI for vehicleId queries (REQUIRED for Lambda API)
        self.tables['maintenance_events'].add_global_secondary_index(
            index_name="vehicleId-index",
            partition_key=dynamodb.Attribute(
                name="vehicleId",
                type=dynamodb.AttributeType.STRING
            )
        )
        
        # Add GSI for vehicleId-timestamp queries (proper design for time range queries)
        self.tables['maintenance_events'].add_global_secondary_index(
            index_name="vehicleId-timestamp-index",
            partition_key=dynamodb.Attribute(
                name="vehicleId",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="timestamp",
                type=dynamodb.AttributeType.NUMBER
            )
        )

        # Fleet-wide alert lists for unscoped callers read this, one partition per
        # severity (CRITICAL/HIGH/MEDIUM/LOW, which every writer sets), newest first,
        # instead of scanning the table (main_api/maintenance_alerts_read.py;
        # issues/2026-10-05-fleet-alert-routes-scan, Fleet health PRD Must Have 1).
        self.tables['maintenance_events'].add_global_secondary_index(
            index_name="severity-timestamp-index",
            partition_key=dynamodb.Attribute(
                name="severity",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="timestamp",
                type=dynamodb.AttributeType.NUMBER
            )
        )

        # ── Maintenance alerts: per-vehicle summary (fleet scale) ─────────────
        #
        # The alert list's `total`, a scoped caller's list and /maintenance-alerts/stats
        # made one COUNT (and one row query) per vehicle, or scanned the table, on every
        # request: past API Gateway's 29 s at ~1,600-2,000 vehicles in scope. main_api
        # now reads these two tables instead (main_api/maintenance_alerts_read.py;
        # issues/2026-10-05-maintenance-alerts-fleet-scale):
        #   -latest   one row per vehicle: `latestTs` (raise-only, like the
        #             safety-events table above) and one counter per (severity,
        #             status), plus the backfill's `#backfill` marker row;
        #   -counted  one row per alert: which counter it is in. The updater moves it
        #             and the count in one conditional transaction, so a replayed
        #             record can't count an alert twice.
        # Not in `self.tables`, for the same reasons as the safety-events latest table
        # (no Flink grant, no export). main_api derives the -latest name from
        # MAINTENANCE_ALERTS_TABLE_NAME; it never reads -counted.
        # stacks/tests/test_maintenance_alerts_latest.py pins all of this.
        #
        # The alerts stream already feeds the DMS maintenance-alert publisher; this is
        # its second reader (DynamoDB Streams' guidance: at most two per shard).
        # To turn the fast path off, delete the marker row before touching the mapping.
        self.maintenance_alerts_latest_table = dynamodb.Table(
            self, "MaintenanceAlertsLatestTable",
            table_name=f"{construct_id}-maintenance-alerts-latest",
            partition_key=dynamodb.Attribute(name="vehicleId", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            encryption=dynamodb.TableEncryption.AWS_MANAGED
        )
        self.maintenance_alerts_counted_table = dynamodb.Table(
            self, "MaintenanceAlertsCountedTable",
            table_name=f"{construct_id}-maintenance-alerts-counted",
            partition_key=dynamodb.Attribute(name="alertId", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            encryption=dynamodb.TableEncryption.AWS_MANAGED
        )

        self.maintenance_alerts_latest_updater = lambda_.Function(
            self, "MaintenanceAlertsLatestUpdater",
            runtime=lambda_.Runtime.PYTHON_3_13,
            handler="handler.handler",
            code=lambda_.Code.from_asset(
                "../services/data_processing/lambda/maintenance_alerts_latest",
                exclude=["test_*.py", "__pycache__", "*.pyc"],
            ),
            timeout=Duration.seconds(60),
            memory_size=256,
            log_retention=logs.RetentionDays.ONE_MONTH,
            description=(
                f"{construct_id}: keep each vehicle's alert counters and newest alert "
                "time for the alert routes at fleet scale"
            ),
            environment={
                # Names MUST match the handler's os.environ.get(); the CDK test parses
                # the handler source to check it.
                "MAINTENANCE_ALERTS_LATEST_TABLE_NAME": self.maintenance_alerts_latest_table.table_name,
                "MAINTENANCE_ALERTS_COUNTED_TABLE_NAME": self.maintenance_alerts_counted_table.table_name,
            },
        )
        # Identity-side grants with explicit ARNs. A transaction needs the action of
        # each item it writes: Put/Delete on the marker table, Update on the summary.
        self.maintenance_alerts_latest_updater.add_to_role_policy(
            iam.PolicyStatement(
                sid="MaintenanceAlertsLatestSummary",
                effect=iam.Effect.ALLOW,
                actions=["dynamodb:UpdateItem"],
                resources=[self.maintenance_alerts_latest_table.table_arn],
            )
        )
        self.maintenance_alerts_latest_updater.add_to_role_policy(
            iam.PolicyStatement(
                sid="MaintenanceAlertsLatestMarkers",
                effect=iam.Effect.ALLOW,
                actions=["dynamodb:GetItem", "dynamodb:PutItem", "dynamodb:DeleteItem"],
                resources=[self.maintenance_alerts_counted_table.table_arn],
            )
        )
        # TRIM_HORIZON: the marker makes every record idempotent, so replaying the
        # stream's last 24 h is harmless and covers alerts written between this
        # mapping's creation and the backfill's scan. Retries until the record
        # expires; `report_batch_item_failures` retries only what failed.
        self.maintenance_alerts_latest_updater.add_event_source(
            lambda_events.DynamoEventSource(
                self.tables['maintenance_events'],
                starting_position=lambda_.StartingPosition.TRIM_HORIZON,
                batch_size=100,
                retry_attempts=-1,
                report_batch_item_failures=True,
            )
        )
        # Falling behind makes totals and lists stale, not merely slow (a vehicle
        # whose newest alert never reached `latestTs` can be skipped). Same alarm and
        # topic as the safety-events updater above.
        self.maintenance_alerts_latest_lag_alarm = cloudwatch.Alarm(
            self, "MaintenanceAlertsLatestUpdaterLagAlarm",
            alarm_name=f"{construct_id}-maintenance-alerts-latest-updater-lag",
            alarm_description=(
                "maintenance-alerts summary updater is more than 15 min behind its stream. "
                "Alert totals, /stats and scoped alert pages may be stale: delete the "
                f"'#backfill' row in {construct_id}-maintenance-alerts-latest to fall back, fix "
                "the updater, then re-run deployment/scripts/backfill_maintenance_alerts_latest.py --apply."
            ),
            metric=self.maintenance_alerts_latest_updater.metric(
                "IteratorAge", statistic="Maximum", period=Duration.minutes(5)),
            threshold=15 * 60 * 1000,
            evaluation_periods=3,
            datapoints_to_alarm=3,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        self.maintenance_alerts_latest_lag_alarm.add_alarm_action(cw_actions.SnsAction(_alarm_topic))
        self.maintenance_alerts_latest_lag_alarm.add_ok_action(cw_actions.SnsAction(_alarm_topic))

        # Event Catalog GSIs created manually via AWS CLI
        # See: ./create-gsis.sh
        
        # Fleet Management Table
        # Phase 3 OEM1 fleet lifecycle additions (DDB is schemaless — no API calls needed):
        #   data_source         STRING  'vehicle-telemetry' | 'cloud-telemetry'
        #                               Distinguishes FWE-instrumented fleets from OEM1 cloud-fed
        #                               fleets. Existing rows without this attribute are treated as
        #                               'vehicle-telemetry' by all consumers (lazy migration, no backfill).
        #                               Dual-read accepts legacy `onboard-fwe`/`cloud-oem1` until Phase D cleanup (per spec `2026-06-09-cms-data-source-model-refactor`).
        #   transform_manifest_id STRING  FK to Phase 1 manifest registry S3 key
        #                               (e.g., 'transforms/oem1-transform.json').
        #                               Only populated when data_source='cloud-telemetry'. Absent
        #                               for all CMS-native (vehicle-telemetry) fleets.
        self.tables['fleets'] = dynamodb.Table(
            self, "FleetsTable",
            table_name=f"{construct_id}-fleets",
            partition_key=dynamodb.Attribute(
                name="fleetId",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            # NEW_AND_OLD_IMAGES — feeds the CMS→ADP stream transformer
            # (spec ADP `2026-09-30-cms-adp-convergence-stage1` § D11; task 2.1).
            # Enabling a stream on an existing DDB table is in-place, not a
            # table replacement (verified via `aws dynamodb update-table` docs).
            stream=dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,
            encryption=dynamodb.TableEncryption.AWS_MANAGED
        )
        
        # Fleet Enrollment Table — maps vehicles to fleets
        # PK: FLEET#{fleetId}, SK: VEHICLE#{vehicleId}
        # GSI: vehicleId → fleetId lookup (used by Flink for per-fleet routing)
        #
        # Stream: NEW_AND_OLD_IMAGES — feeds the FleetMembershipPublisher below,
        # which republishes membership changes to the DMS bus so DMS can maintain
        # its local fleet-membership projection (spec DMS
        # `2026-09-05-dms-fleet-membership-projection`, T4.2). NEW_AND_OLD_IMAGES
        # is load-bearing: REMOVE records carry OldImage only and MODIFY needs
        # both to detect a fleet swap, and the publisher must see fleet changes
        # (spec D3 — an un-enroll not propagated grants access that should be
        # denied). NEW_IMAGE alone loses removes; NEW_IMAGES ONLY would suppress
        # MODIFY diffs the publisher relies on. Enabling a stream on an existing
        # DDB table is an in-place update, not a table replacement, so this is
        # safe on the deployed prod table (verified with `aws dynamodb
        # update-table` docs).
        self.tables['fleet_enrollment'] = dynamodb.Table(
            self, "FleetEnrollmentTable",
            table_name=f"{construct_id}-fleet-enrollment",
            partition_key=dynamodb.Attribute(
                name="PK",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="SK",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            stream=dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,
        )
        
        # GSI for reverse lookup: vehicleId → fleetId
        self.tables['fleet_enrollment'].add_global_secondary_index(
            index_name="vehicleId-index",
            partition_key=dynamodb.Attribute(
                name="vehicleId",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="fleetId",
                type=dynamodb.AttributeType.STRING
            )
        )
        
        # Subscriptions Table — vehicle telemetry subscription plans
        self.tables['subscriptions'] = dynamodb.Table(
            self, "SubscriptionsTable",
            table_name=f"{construct_id}-subscriptions",
            partition_key=dynamodb.Attribute(
                name="vehicleId",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            encryption=dynamodb.TableEncryption.AWS_MANAGED
        )
        
        # Vehicle Link Codes Table — one-time codes for companion app vehicle linking
        self.tables['vehicle_link_codes'] = dynamodb.Table(
            self, "VehicleLinkCodesTable",
            table_name=f"{construct_id}-vehicle-link-codes",
            partition_key=dynamodb.Attribute(
                name="linkCode",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
            time_to_live_attribute="ttl",
            encryption=dynamodb.TableEncryption.AWS_MANAGED
        )
        
        # WebSocket Connections Table — tracks active WS connections per fleet
        self.tables['ws_connections'] = dynamodb.Table(
            self, "WSConnectionsTable",
            table_name=f"{construct_id}-ws-connections",
            partition_key=dynamodb.Attribute(
                name="connectionId",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
            time_to_live_attribute="ttl",
            encryption=dynamodb.TableEncryption.AWS_MANAGED
        )
        self.tables['ws_connections'].add_global_secondary_index(
            index_name="fleetId-index",
            partition_key=dynamodb.Attribute(
                name="fleetId",
                type=dynamodb.AttributeType.STRING
            )
        )
        
        # Vehicles Table
        # Schema includes:
        # - vehicleId (PK): VIN or unique identifier
        # - enrollmentStatus: NOT_ENROLLED | PENDING_ACTIVATION | ENROLLED | ACTIVE | INACTIVE
        # - enrolledAt: ISO timestamp when certificate issued
        # - activatedAt: ISO timestamp when first telemetry received
        # - lastSeenAt: ISO timestamp of most recent telemetry
        # - vehicleStatus: UNKNOWN | PARKED | DRIVING | IDLE | CHARGING | MAINTENANCE | OFFLINE
        # - make, model, year, vin, etc.
        #
        # Phase 3 OEM1 fleet lifecycle fields (DDB is schemaless — no API calls needed;
        # set by admin_bulk_enroll, admin_enrollment_poller, admin_status_sync,
        # admin_refresh_vehicle_status; absent for CMS-native vehicles):
        #   oem1_active_sku               STRING   OEM1 product SKU currently subscribed (scalar)
        #   oem1_request_id               NUMBER   Last OEM1 request_id for traceability
        #   oem1_enrollment_status        STRING   IN_PROGRESS | COMPLETED | FAILED |
        #                                          UN_ENROLL_IN_PROGRESS | UNENROLLED | UNKNOWN
        #   oem1_fcs_code                 NUMBER   Last status code from OEM1 Consumer Action policy
        #   oem1_status_message           STRING   Human-readable status string from OEM1
        #   oem1_readiness_summary        STRING   READY | CCS_OFF | TRANSPORT_MODE |
        #                                          NOT_RECENTLY_KEYED_ON | UNKNOWN
        #   oem1_status_refreshed_at      STRING   ISO8601 timestamp of last OEM1 status fetch
        #   subscription_service_activation_date  STRING  ISO8601; set when fcs_code=3 (enrolled)
        self.tables['vehicles'] = dynamodb.Table(
            self, "VehiclesTable",
            table_name=f"{construct_id}-vehicles",
            partition_key=dynamodb.Attribute(
                name="vehicleId",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            # Stream: NEW_AND_OLD_IMAGES — required by the Connected Services
            # subscription plane's availability listener (spec
            # `2026-09-10-cms-connected-services-subscriptions` T3.3), which filters
            # MODIFY records where `status` transitions into a connected/active state.
            # Enabled here (rather than in `subscriptions_stack.py`) because a
            # DynamoDB stream flag is a table property, not an event-source-mapping
            # property. Only the mapping lives in the subscription stack. The
            # listener uses `NewImage.status` and `OldImage.status`, so both images
            # are required.
            #
            # This is additive: the vehicles table has no existing stream consumer
            # (verified: `grep -rn "self.tables\\['vehicles'\\]" deployment/` shows
            # only reads and grants, no `add_event_source`), so enabling the stream
            # cannot destabilise an existing consumer. Enabling a stream on a live
            # table is an `UpdateTable` operation at deploy time — supported by
            # CloudFormation and unfelt by consumers of the table's data.
            stream=dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,
        )

        # GSI for VIN -> vehicleId lookup.
        #
        # CVX's triage classifier resolves a VIN to a vehicleId on every call
        # (`lambdas/shared/cms_client_real.py`, querying IndexName="vin-index"). That
        # index had never been defined anywhere in this repo, so the query threw on
        # every invocation and the client silently fell back to a paginated full-table
        # scan. Its own comment estimates that scan at 300-500 ms; measured warm triage
        # was 143 ms against Amazon Nova Sonic's ~1 s bidi tool budget, so the scan was
        # eating most of the headroom on the voice path — and the fallback made a
        # MISSING index look merely like a slow one for months.
        #
        # KEYS_ONLY is sufficient: the caller projects only `vehicleId` and `vin`, and a
        # KEYS_ONLY index already carries the index key plus the table key. Do not widen
        # to INCLUDE without a caller that needs more attributes.
        self.tables['vehicles'].add_global_secondary_index(
            index_name="vin-index",
            partition_key=dynamodb.Attribute(
                name="vin",
                type=dynamodb.AttributeType.STRING
            ),
            projection_type=dynamodb.ProjectionType.KEYS_ONLY
        )

        # ── DMS alert publisher (T13.5 option c1) ─────────────────────────
        #
        # Publishes CMS maintenance alerts to the DMS EventBridge bus so DMS can
        # open a repair order from a real detected fault.
        #
        # WHY A STREAM CONSUMER, and not the three things it is not:
        #  - Not the OEM1 `vha_alerts_writer`: that had no CDK construct and no
        #    live Lambda from 2026-06-02 until it was deleted 2026-08-29, and its
        #    `vehicle-alerts` table is empty. See
        #    issues/2026-08-28-vha-alerts-writer-never-wired/.
        #  - Not the simulator's alert branch: that sets threshold-crossing
        #    telemetry VALUES for a processor to detect, and `dtc_codes_active` is
        #    a count rather than a code, so it cannot fill the DTC contract.
        #  - Not a change to the Flink `maintenance-processor`: that app is RUNNING
        #    and already does the detection. Modifying it would mean Java changes,
        #    a jar rebuild and redeploying a live stream processor to add a
        #    side-effect it does not own.
        #
        # The stream on this table was ALREADY enabled (NEW_AND_OLD_IMAGES) with
        # ZERO consumers, so this is purely additive: the detection path is
        # untouched, and removing the event-source mapping fully reverts it.
        #
        # Gated on the DMS bus being configured. Without it the Lambda and its
        # mapping are not created at all — a stage with no DMS gets no consumer
        # rather than a function that no-ops on every alert.
        _dms_bus_name = (
            self.node.try_get_context("dmsEventBusName")
            or os.environ.get("DMS_EVENT_BUS_NAME", "")
        ).strip()

        if _dms_bus_name:
            self.dms_alert_publisher = lambda_.Function(
                self, "DmsAlertPublisher",
                runtime=lambda_.Runtime.PYTHON_3_13,
                handler="handler.handler",
                code=lambda_.Code.from_asset(
                    "../services/data_processing/lambda/dms_alert_publisher"
                ),
                timeout=Duration.seconds(60),
                memory_size=256,
                log_retention=logs.RetentionDays.ONE_MONTH,
                description=(
                    f"{construct_id}: publish maintenance alerts to the DMS bus "
                    "(T13.5 c1)"
                ),
                environment={
                    "DMS_EVENT_BUS_NAME": _dms_bus_name,
                    # Name MUST match what the handler reads. Review cycle 7 caught
                    # this set as `VEHICLES_TABLE` / `MAINTENANCE_ALERTS_TABLE`
                    # while the handler reads `VEHICLES_TABLE_NAME` — so every VIN
                    # lookup hit a nonexistent default table, every alert was
                    # skipped as "VIN not resolved", and the Lambda reported
                    # success with zero batch failures while DMS received nothing.
                    # 42 tests passed through that, because the handler tests stub
                    # the client and the CDK tests asserted CDK's own names.
                    # `stacks/test_dms_alert_publisher.py` now derives the required
                    # keys from the handler source so the two cannot drift again.
                    # The `_TABLE_NAME` suffix is this repo's convention — see
                    # main_api's `VEHICLES_TABLE_NAME` / `MAINTENANCE_ALERTS_TABLE_NAME`.
                    "VEHICLES_TABLE_NAME": self.tables['vehicles'].table_name,
                    # The `Stage` dimension of the not-published metric; the alarm
                    # below filters on the same value.
                    "STAGE": _stage_for_alarms,
                },
            )

            # Identity-side grant with an explicit ARN rather than
            # `table.grant_read_data()`. Resource-side grants mutate the table's
            # policy and can introduce cross-stack dependency cycles — the same
            # F6.1 lesson the DMS stacks record.
            self.dms_alert_publisher.add_to_role_policy(
                iam.PolicyStatement(
                    sid="DmsAlertPublisherResolveVin",
                    effect=iam.Effect.ALLOW,
                    actions=["dynamodb:GetItem"],
                    resources=[
                        f"arn:aws:dynamodb:{self.region}:{self.account}:table/"
                        f"{self.tables['vehicles'].table_name}"
                    ],
                )
            )

            # PutEvents scoped to the single DMS bus, never "*".
            self.dms_alert_publisher.add_to_role_policy(
                iam.PolicyStatement(
                    sid="DmsAlertPublisherPutEvents",
                    effect=iam.Effect.ALLOW,
                    actions=["events:PutEvents"],
                    resources=[
                        f"arn:aws:events:{self.region}:{self.account}:"
                        f"event-bus/{_dms_bus_name}"
                    ],
                )
            )

            # `report_batch_item_failures=True` is load-bearing, not tuning: the
            # handler returns `batchItemFailures` so one unpublishable alert does
            # not force a retry of the whole batch. Without this flag the field is
            # ignored and a single bad record replays every alert alongside it.
            self.dms_alert_publisher.add_event_source(
                lambda_events.DynamoEventSource(
                    self.tables['maintenance_events'],
                    starting_position=lambda_.StartingPosition.LATEST,
                    batch_size=10,
                    retry_attempts=3,
                    report_batch_item_failures=True,
                )
            )

            CfnOutput(
                self, "DmsAlertPublisherArn",
                value=self.dms_alert_publisher.function_arn,
                description="Lambda publishing maintenance alerts to the DMS bus",
            )

            # Alerts the publisher could not hand to DMS. Lambda `Errors` stays at 0
            # for these (a partial batch failure is a normal return), which is how a
            # TypeError dropped every catalog alert for a day unseen (issue
            # 2026-12-09-dms-alert-publisher-decimal-typeerror). The handler counts
            # every batch item failure and every for-good skip in one EMF metric;
            # any non-zero 5-minute sum alarms. A failing record counts once per
            # attempt (up to 4), so the sum overstates distinct alerts. Whole-
            # invocation failures emit no metric: the Errors alarm below covers them.
            # Metric names: NOT_PUBLISHED_METRIC_* in the handler (parity-tested).
            self.dms_alert_publisher_not_published_alarm = cloudwatch.Alarm(
                self, "DmsAlertPublisherNotPublishedAlarm",
                alarm_name=f"{construct_id}-dms-alert-publisher-not-published",
                alarm_description=(
                    "The DMS alert publisher failed to publish one or more maintenance "
                    "alerts (or alert status changes) to the DMS bus, so DMS's copy of "
                    "those alerts is missing or stale. Search 'Failed to process record', "
                    "'PutEvents rejected', 'VIN not resolved', 'has no NewImage', 'has no "
                    "OldImage' and 'AlertsNotPublished' in "
                    "the DmsAlertPublisher logs. A failing record is retried 3 times, then "
                    "dropped: re-publish from the alerts table (issue "
                    "2026-12-09-dms-alert-publisher-decimal-typeerror, backfill_dms_alerts.py)."
                ),
                metric=cloudwatch.Metric(
                    namespace="CMS/DmsAlertPublisher",
                    metric_name="AlertsNotPublished",
                    dimensions_map={"Stage": _stage_for_alarms},
                    statistic="Sum",
                    period=Duration.minutes(5),
                ),
                threshold=1,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                evaluation_periods=1,
                datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            )
            self.dms_alert_publisher_not_published_alarm.add_alarm_action(
                cw_actions.SnsAction(_alarm_topic))
            self.dms_alert_publisher_not_published_alarm.add_ok_action(
                cw_actions.SnsAction(_alarm_topic))

            # An invocation that fails as a whole (60 s timeout, an init error after a
            # bad deploy, an exception outside the per-record try) emits no metric
            # above, and the mapping retries and then drops its whole batch of up to
            # 10 alerts. That is the case Lambda `Errors` does count.
            self.dms_alert_publisher_errors_alarm = cloudwatch.Alarm(
                self, "DmsAlertPublisherErrorsAlarm",
                alarm_name=f"{construct_id}-dms-alert-publisher-errors",
                alarm_description=(
                    "The DMS alert publisher Lambda failed a whole invocation (timeout, "
                    "init error or unhandled exception). Its batch of up to 10 maintenance "
                    "alerts is retried 3 times, then dropped, so DMS may be missing them. "
                    "Read the DmsAlertPublisher logs; re-publish from the alerts table "
                    "(issue 2026-12-09-dms-alert-publisher-decimal-typeerror, "
                    "backfill_dms_alerts.py)."
                ),
                metric=self.dms_alert_publisher.metric_errors(
                    statistic="Sum", period=Duration.minutes(5)),
                threshold=1,
                comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
                evaluation_periods=1,
                datapoints_to_alarm=1,
                treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
            )
            self.dms_alert_publisher_errors_alarm.add_alarm_action(
                cw_actions.SnsAction(_alarm_topic))
            self.dms_alert_publisher_errors_alarm.add_ok_action(
                cw_actions.SnsAction(_alarm_topic))

            # ── Fleet Membership Publisher ────────────────────────────────
            #
            # Spec: DMS `2026-09-05-dms-fleet-membership-projection`, T4.2.
            # Republishes fleet-enrollment changes to the DMS bus so DMS can
            # maintain its local vin-keyed projection. Same gate as the alert
            # publisher above — no `dmsEventBusName` context, no function and
            # no event-source mapping. A stage with no DMS gets no consumer,
            # rather than a function that no-ops on every membership change.
            #
            # Not merged with the alert publisher because the two consume
            # different streams (maintenance_events vs fleet_enrollment) and
            # emit different DetailTypes on different code paths. Merging
            # would couple the alert path's cadence and error semantics to
            # the fleet-membership path — a MODIFY that changes fleetId
            # already emits two events, which is nothing like the alerts
            # publisher's one-in-one-out shape.
            self.fleet_membership_publisher = lambda_.Function(
                self, "FleetMembershipPublisher",
                runtime=lambda_.Runtime.PYTHON_3_13,
                handler="handler.handler",
                code=lambda_.Code.from_asset(
                    "../services/data_processing/lambda/fleet_membership_publisher"
                ),
                timeout=Duration.seconds(60),
                memory_size=256,
                log_retention=logs.RetentionDays.ONE_MONTH,
                description=(
                    f"{construct_id}: publish fleet-enrollment changes to the "
                    "DMS bus (DMS spec 2026-09-05 T4.2)"
                ),
                environment={
                    "DMS_EVENT_BUS_NAME": _dms_bus_name,
                    # Env-var names MUST match the handler's os.environ.get()
                    # calls. `test_fleet_membership_publisher.py` parses the
                    # handler source and asserts every required key is
                    # supplied — the guard that would have caught the alert
                    # publisher's Cycle-7 Critical had it existed there.
                    "VEHICLES_TABLE_NAME": self.tables['vehicles'].table_name,
                },
            )

            # Identity-side grant with an explicit ARN. Resource-side grants
            # via `table.grant_read_data()` mutate the table policy and can
            # cause cross-stack cycles — same F6.1 lesson the DMS stacks
            # record.
            self.fleet_membership_publisher.add_to_role_policy(
                iam.PolicyStatement(
                    sid="FleetMembershipPublisherResolveVin",
                    effect=iam.Effect.ALLOW,
                    actions=["dynamodb:GetItem"],
                    resources=[
                        f"arn:aws:dynamodb:{self.region}:{self.account}:table/"
                        f"{self.tables['vehicles'].table_name}"
                    ],
                )
            )

            # PutEvents scoped to the single DMS bus, never "*". Same posture
            # as `DmsAlertPublisherPutEvents`.
            self.fleet_membership_publisher.add_to_role_policy(
                iam.PolicyStatement(
                    sid="FleetMembershipPublisherPutEvents",
                    effect=iam.Effect.ALLOW,
                    actions=["events:PutEvents"],
                    resources=[
                        f"arn:aws:events:{self.region}:{self.account}:"
                        f"event-bus/{_dms_bus_name}"
                    ],
                )
            )

            # `report_batch_item_failures=True` is load-bearing: the handler
            # returns `batchItemFailures` per record. Without this flag the
            # field is ignored and one un-publishable membership change
            # forces a retry of the whole batch. Same reasoning as the
            # sibling alert publisher above.
            self.fleet_membership_publisher.add_event_source(
                lambda_events.DynamoEventSource(
                    self.tables['fleet_enrollment'],
                    starting_position=lambda_.StartingPosition.LATEST,
                    batch_size=10,
                    retry_attempts=3,
                    report_batch_item_failures=True,
                )
            )

            CfnOutput(
                self, "FleetMembershipPublisherArn",
                value=self.fleet_membership_publisher.function_arn,
                description="Lambda publishing fleet-enrollment changes to the DMS bus",
            )

        # Vehicle Certificates Table
        self.tables['vehicle_certificates'] = dynamodb.Table(
            self, "VehicleCertificatesTable",
            table_name=f"{construct_id}-vehicle-certificates",
            partition_key=dynamodb.Attribute(
                name="vehicleId",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            encryption=dynamodb.TableEncryption.AWS_MANAGED
        )

        # Connector Checkpoints Table — multi-connector shared.
        # Naming deviates from this stack's f"{construct_id}-X" template
        # because the table is consumed by connector ECS tasks via the IAM
        # grant in deployment/stacks/connector_stack.py:97, which hardcodes
        # arn:aws:dynamodb:*:*:table/cms-{stage}-connector-checkpoints.
        # Schema is pinned by services/connectors/oem1/checkpoint_store.py:
        #   PK = checkpoint_key (STRING, encoded as f"{flow.hex()}#{shard_id.hex()}")
        #   item attribute "reference" (BINARY) — opaque OEM1 AFTER reference
        # Multi-connector isolation is row-prefix-based at the application layer
        # (the connector embeds connector_name in the composite key); the table
        # itself is shared. See spec
        # 2026-06-01-cms-oem1-transform-manifest-staging-e2e Fix Group C1.5.
        self.tables['connector_checkpoints'] = dynamodb.Table(
            self, "ConnectorCheckpointsTable",
            table_name=f"cms-{stage}-connector-checkpoints",
            partition_key=dynamodb.Attribute(
                name="checkpoint_key",
                type=dynamodb.AttributeType.STRING,
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
        )

        # User Preferences Table
        self.tables['user_preferences'] = dynamodb.Table(
            self, "UserPreferencesTable",
            table_name=f"{construct_id}-user-preferences",
            partition_key=dynamodb.Attribute(
                name="userId",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            encryption=dynamodb.TableEncryption.AWS_MANAGED
        )
        
        # Dashboard Metrics Cache Table
        self.tables['dashboard_metrics_cache'] = dynamodb.Table(
            self, "DashboardMetricsCacheTable",
            table_name=f"{construct_id}-dashboard-metrics-cache",
            partition_key=dynamodb.Attribute(
                name="metricKey",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            time_to_live_attribute="ttl",
            encryption=dynamodb.TableEncryption.AWS_MANAGED
        )
        
        # Drivers Table
        self.tables['drivers'] = dynamodb.Table(
            self, "DriversTable",
            table_name=f"{construct_id}-drivers",
            partition_key=dynamodb.Attribute(
                name="driverId",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            # Read by ADP's optional cms_ingest transformer (ADP spec
            # 2026-10-04-cms-adp-convergence-stage2 task 3.4). One reader; the
            # budget is two per stream (stacks/tests/test_stream_reader_budget.py).
            stream=dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,
        )
        # "Who is assigned to this car?" without a scan. Read by the AVX voice
        # runtime at session start: the P0 safety directive names the signed-in
        # driver only when that driver is the car's one assigned driver (AVX issue
        # 2026-12-10-p0-directive-addresses-signed-in-user, option 1). KEYS_ONLY:
        # the reader needs driverId and nothing else from these rows (names,
        # phone numbers, licence data stay out of the index). The AVX runtime
        # role already holds dynamodb:Query on drivers/index/*.
        self.tables['drivers'].add_global_secondary_index(
            index_name="assignedVehicleId-index",
            partition_key=dynamodb.Attribute(
                name="assignedVehicleId",
                type=dynamodb.AttributeType.STRING
            ),
            projection_type=dynamodb.ProjectionType.KEYS_ONLY
        )
        
        # Remote Commands Table — command execution history
        self.tables['commands'] = dynamodb.Table(
            self, "CommandsTable",
            table_name=f"{construct_id}-commands",
            partition_key=dynamodb.Attribute(
                name="commandId",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            time_to_live_attribute="ttl",
            encryption=dynamodb.TableEncryption.AWS_MANAGED
        )
        self.tables['commands'].add_global_secondary_index(
            index_name="vehicleId-index",
            partition_key=dynamodb.Attribute(
                name="vehicleId",
                type=dynamodb.AttributeType.STRING
            )
        )

        # Geofences Table — active geofence definitions
        #
        # S15 (spec 2026-12-12-geofencing): only the commands Lambda's role writes fences. The
        # resource policy is gated on GEOFENCES_WRITE_POLICY in deployment/config/<stage>.env (default OFF;
        # see below) because decision 31 ships it as a second deploy: the fleetId-index GSI first, wait for
        # ACTIVE, then set the file's line to true and deploy storage (CloudFormation advises not combining an index add
        # with other changes on the same table). The policy denies every write action to every
        # principal except:
        #   - the commands Lambda role (commands_stack.py `CommandsApi`, no explicit role_name, so
        #     CloudFormation names it cms-<stage>-commands-CommandsApiServiceRole<hash>-<hash>).
        # The temporary SSO operator exemption for migrate_geofences_v2.py (D10) was removed at T6.3 after
        # the staging migration (2026-12-14, the only stage). Re-running the migration on a new stage means
        # deploying with GEOFENCES_WRITE_POLICY=false first, migrating, then turning the policy on.
        # The engine (FenceSource + KnownPlaceLookup) and the shared Flink role read only; the
        # shared Flink role's storage-* write grant is overridden by this Deny.
        _gf_table_name = f"{construct_id}-geofences"
        _gf_stage = construct_id[len("cms-"):-len("-storage")]
        _gf_writers = [
            Fn.sub(
                "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/"
                f"cms-{_gf_stage}-commands-CommandsApiServiceRole*"
            ),
        ]
        # The stage env file's GEOFENCES_WRITE_POLICY is the source of truth (read on every synth, so a bare
        # `cdk deploy` of any stack that pulls storage in as a dependency keeps the policy). The context key
        # (every make target passes it, from the same line) may only agree with the file: a frozen
        # `-c geofencesWritePolicy=false` from an old `make -n` fails synth instead of removing the policy
        # (security review landing c1 W1). With no value in the file the context decides. Only
        # "true"/"false" (or unset) are accepted: a typo such as "yes" fails synth. Roll back by editing the file.
        from aspects.provisioning_guards import _stage_env_values  # noqa: PLC0415

        def _gf_norm(value, source: str) -> str:
            v = str(value if value is not None else "").strip().lower()
            if v not in ("", "true", "false"):
                raise ValueError(
                    f"geofencesWritePolicy must be 'true' or 'false', got {v!r} from {source} "
                    "(GEOFENCES_WRITE_POLICY in deployment/config/<stage>.env)"
                )
            return v

        _gf_file = _gf_norm(
            _stage_env_values(_gf_stage, ("GEOFENCES_WRITE_POLICY",)).get("GEOFENCES_WRITE_POLICY"),
            f"config/{_gf_stage}.env",
        )
        _gf_ctx = _gf_norm(self.node.try_get_context("geofencesWritePolicy"), "context")
        if _gf_file and _gf_ctx and _gf_file != _gf_ctx:
            raise ValueError(
                f"geofencesWritePolicy context {_gf_ctx!r} disagrees with GEOFENCES_WRITE_POLICY={_gf_file} in "
                f"deployment/config/{_gf_stage}.env; the file decides. Change the file to change the policy."
            )
        _gf_policy_on = (_gf_file or _gf_ctx) == "true"
        _gf_resource_policy = iam.PolicyDocument(statements=[
            iam.PolicyStatement(
                sid="OnlyCommandsWritesGeofences",
                effect=iam.Effect.DENY,
                principals=[iam.AnyPrincipal()],
                actions=[
                    "dynamodb:PutItem",
                    "dynamodb:UpdateItem",
                    "dynamodb:DeleteItem",
                    "dynamodb:BatchWriteItem",
                    "dynamodb:PartiQLInsert",
                    "dynamodb:PartiQLUpdate",
                    "dynamodb:PartiQLDelete",
                ],
                # The table's own ARN by name, not a Ref (a resource policy
                # cannot reference the resource it is attached to).
                resources=[Fn.sub(
                    "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/"
                    + _gf_table_name
                )],
                conditions={"ArnNotLike": {"aws:PrincipalArn": _gf_writers}},
            ),
        ]) if _gf_policy_on else None
        self.tables['geofences'] = dynamodb.Table(
            self, "GeofencesTable",
            table_name=_gf_table_name,
            partition_key=dynamodb.Attribute(
                name="geofenceId",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            time_to_live_attribute="ttl",
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            resource_policy=_gf_resource_policy,
        )
        self.tables['geofences'].add_global_secondary_index(
            index_name="vehicleId-index",
            partition_key=dynamodb.Attribute(
                name="vehicleId",
                type=dynamodb.AttributeType.STRING
            )
        )
        # Schema 2 fleet-scoped fences (D2): the API lists a fleet's fences by fleetId. Additive.
        self.tables['geofences'].add_global_secondary_index(
            index_name="fleetId-index",
            partition_key=dynamodb.Attribute(
                name="fleetId",
                type=dynamodb.AttributeType.STRING
            )
        )

        # cms-{stage}-storage-vehicle-costs was removed from this stack on 2026-10-08
        # (AVX spec 2026-10-02-fi-cost-stage-b, task 7.2, decision U6): nothing reads
        # or writes it since task 6.3 retired /api/v1/tco/* and the injector's write.
        # The table itself was deleted by hand after this stack let go of it (RETAIN).
        #
        # The vehicle-costs shim (the pattern the shims below follow): the stack kept
        # the auto-generated export `ExportsOutputFnGetAttVehicleCostsTable358CF660Arn3A1E8DC9`
        # with the table's ARN as a literal, because cms-{stage}-flink imported it
        # (FlinkExecutionRoleOverflowPolicy: flink_stack.py grants read/write on every
        # storage table in a loop) and CloudFormation refuses to delete an export
        # another stack imports, or to change its value. After the next
        # cms-{stage}-flink deploy from main its import went (`aws cloudformation
        # list-imports --export-name <name>` answered "is not imported by any stack",
        # 2026-10-26), so the shim was removed; tests/test_storage_stack_vehicle_costs_removed.py
        # pins that it stays gone.

        # Charging Sessions Table - per-session data for BEV vehicles
        self.tables['charging_sessions'] = dynamodb.Table(
            self, "ChargingSessionsTable",
            table_name=f"{construct_id}-charging-sessions",
            partition_key=dynamodb.Attribute(
                name="vehicleId",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="sessionStartTime",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(point_in_time_recovery_enabled=True),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            # Read by ADP's optional cms_ingest transformer (ADP stage 2 task 3.4).
            stream=dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,
        )
        self.tables['charging_sessions'].add_global_secondary_index(
            index_name="fleetId-sessionStartTime-index",
            partition_key=dynamodb.Attribute(name="fleetId", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sessionStartTime", type=dynamodb.AttributeType.STRING)
        )

        # cms-{stage}-storage-location-snapshots was removed from this stack on 2026-10-26
        # (AVX spec 2026-10-06-fi-rebalancing-stage-e, task 7.6, decision U2): its writer
        # (the injector's generate_location_snapshots) and its reader
        # (GET /api/v1/rebalancing/locations) were retired in task 7.4; rebalancing reads
        # fleet-locations, vehicle-moves and ADP's fleet_rebalance views. It held 0 items
        # (export in the telemetry backup bucket, table-exports/, 2026-10-26). The table is
        # RETAIN, so this stack lets go of it and it is deleted by hand afterwards.
        #
        # TEMPORARY EXPORT SHIM, same reason and same removal rule as the vehicle-costs
        # shim above: cms-{stage}-flink imports this auto-generated export, so keep it
        # under its exact name and output logical ID with the table's ARN as a literal
        # (CloudFormation refuses to delete an imported export or change its value).
        # REMOVE IT after the next cms-{stage}-flink deploy from main, once
        # `aws cloudformation list-imports --export-name <name>` is empty, together with
        # its pin in tests/test_storage_stack_location_snapshots_removed.py.
        CfnOutput(
            self, "ExportsOutputFnGetAttLocationSnapshotsTable33720068ArnA5373206",
            value=f"arn:aws:dynamodb:{self.region}:{self.account}:table/{construct_id}-location-snapshots",
            export_name=f"{construct_id}:ExportsOutputFnGetAttLocationSnapshotsTable33720068ArnA5373206",
        )
        
        # The S3 "DatalakeBucket" (auto-named, RETAIN) and its two exports
        # ({construct_id}-datalake-bucket-name / -arn) were removed on 2026-12-16
        # (issue 2026-12-01-cms-datalake-bucket-cfn-drift, option (a)): the bucket had
        # already been deleted outside CloudFormation and nothing read or wrote it.
        # cms-{stage}-flink must deploy first (it imported the auto export).

        # cms-{stage}-storage-warranty-claims was removed from this stack on 2026-10-14
        # (AVX spec 2026-10-05-fi-recall-warranty-stage-c, task 6.7, decision U7): its
        # only reader and writer, main_api's /api/v1/warranty-claims, was retired in task
        # 6.5; warranty claims are DMS's (dms-{stage}-warranty-claims). Its 6 items were
        # exported to the telemetry backup bucket first (decisions.md 2026-10-14). The
        # table had DeletionPolicy Delete, so this stack's update deletes it.
        #
        # TEMPORARY EXPORT SHIM, same reason and same removal rule as the vehicle-costs
        # shim above: cms-{stage}-flink imports this auto-generated export, so keep it
        # under its exact name and output logical ID with the table's ARN as a literal
        # (CloudFormation refuses to delete an imported export or change its value).
        # REMOVE IT after the next cms-{stage}-flink deploy from main, once
        # `aws cloudformation list-imports --export-name <name>` is empty, together with
        # its pin in tests/test_storage_stack_warranty_claims_removed.py.
        CfnOutput(
            self, "ExportsOutputFnGetAttWarrantyClaimsTableD12250A7Arn21E06E9B",
            value=f"arn:aws:dynamodb:{self.region}:{self.account}:table/{construct_id}-warranty-claims",
            export_name=f"{construct_id}:ExportsOutputFnGetAttWarrantyClaimsTableD12250A7Arn21E06E9B",
        )


        # DTC History Table
        self.tables['dtc_history'] = dynamodb.Table(
            self, "DTCHistoryTable",
            table_name=f"{construct_id}-dtc-history",
            partition_key=dynamodb.Attribute(name="vehicleId", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="timestamp", type=dynamodb.AttributeType.NUMBER),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
            # Read by ADP's optional cms_ingest transformer (ADP stage 2 task 3.4).
            stream=dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,
        )
        # Sparse GSI for dedup upsert lookup: keyed (vehicleId, activeCode).
        # CLEARED rows omit activeCode and therefore do NOT appear in this index.
        self.tables['dtc_history'].add_global_secondary_index(
            index_name="active-code-index",
            partition_key=dynamodb.Attribute(name="vehicleId", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="activeCode", type=dynamodb.AttributeType.STRING),
            projection_type=dynamodb.ProjectionType.ALL,
        )

        # Record Coverage Table — which source owns a vehicle's records per UTC day.
        # ADP spec 2026-10-04-cms-adp-convergence-stage2 § D4, task 3.1. One row per
        # interval: PK vehicleId, SK coverageKey = "<source>#<fromDate>"; attributes
        # fromDate (inclusive), untilDate (exclusive, absent while open), writer,
        # writerVersion, updatedAt. Written only through
        # deployment/scripts/_lib/record_coverage.py, which refuses overlapping
        # intervals of a shared kind (I4). The stream feeds ADP's optional
        # cms_ingest module (cms_ingest.record_coverage); CMS itself does not read
        # the table, so it works with or without ADP.
        # Held outside `self.tables` (the SafetyEventsLatestTable pattern): every
        # `tables` entry is exported and granted read/write to the Flink role
        # (flink_stack.py), and neither should reach this table. Writers address it
        # by name, cms-{stage}-storage-record-coverage.
        #
        # Resource policy (security-review G10 W1): Deny all write actions to every
        # principal except the authorised coverage writers. This matches the pattern
        # already in place on live_plan_table (Fix B1).
        #
        # Writer inventory
        # -----------------
        # ALLOWED (in ArnNotLike):
        #   managed_history_topup_stack.TopupLambdaRole — backfill_managed_fleet_history.py
        #       run by the daily scheduled Lambda; writes PutItem/UpdateItem/DeleteItem for
        #       backfill coverage intervals. No explicit role_name set; CloudFormation
        #       auto-generates: cms-<stage>-managed-history-TopupLambdaRole<CDKhash>-<CFNhash>.
        #   IAM users — backfill_managed_fleet_history.py manual runs and agent_fault_coverage.py
        #       --open/--close (operator scripts).
        #   SSO roles (aws-reserved/sso.amazonaws.com/*) — same operator scripts via
        #       Identity Center assumed roles.
        #
        # DENIED (read-only callers, not in allowlist):
        #   simulation_stack planner role — dynamodb:Query only; no write grant exists.
        #   simulation_stack dispatcher role — dynamodb:Query only; no write grant exists.
        #   Flink role — blocked at the identity level (table outside self.tables);
        #       the Deny adds a second gate (belt-and-suspenders).
        #   Any future role matching the cms-*-storage-* wildcard used by other stacks.
        _record_coverage_table_name = f"{construct_id}-record-coverage"
        # Stage is embedded in construct_id (cms-<stage>-storage); extract it so the
        # topup-role pattern can be built without importing the topup stack.
        _rc_stage = construct_id[len("cms-"):-len("-storage")]
        _record_coverage_writers = [
            # Managed-fleet history top-up Lambda (managed_history_topup_stack.py).
            # Stack name: cms-<stage>-managed-history-topup, logical id: TopupLambdaRole.
            # No explicit role_name → CloudFormation generates:
            # cms-<stage>-managed-history-TopupLambdaRole<hash>-<hash>.
            Fn.sub(
                "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/"
                f"cms-{_rc_stage}-managed-history-TopupLambdaRole*"
            ),
            # Human operators (IAM users): backfill_managed_fleet_history.py (manual)
            # and agent_fault_coverage.py run with long-term credentials.
            Fn.sub(
                "arn:${AWS::Partition}:iam::${AWS::AccountId}:user/*"
            ),
            # Human operators (Identity Center / SSO): same scripts via SSO-assumed
            # roles in aws-reserved/sso.amazonaws.com/*.
            Fn.sub(
                "arn:${AWS::Partition}:iam::${AWS::AccountId}"
                ":role/aws-reserved/sso.amazonaws.com/*"
            ),
        ]
        self.record_coverage_table = dynamodb.Table(
            self, "RecordCoverageTable",
            table_name=_record_coverage_table_name,
            partition_key=dynamodb.Attribute(name="vehicleId", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="coverageKey", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            stream=dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,
            resource_policy=iam.PolicyDocument(statements=[
                iam.PolicyStatement(
                    sid="OnlyAuthorisedWritersWriteRecordCoverage",
                    effect=iam.Effect.DENY,
                    principals=[iam.AnyPrincipal()],
                    actions=[
                        "dynamodb:PutItem",
                        "dynamodb:UpdateItem",
                        "dynamodb:DeleteItem",
                        "dynamodb:BatchWriteItem",
                        "dynamodb:PartiQLInsert",
                        "dynamodb:PartiQLUpdate",
                        "dynamodb:PartiQLDelete",
                    ],
                    # The table's own ARN by name, not a Ref (a resource policy
                    # cannot reference the resource it is attached to).
                    resources=[Fn.sub(
                        "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/"
                        + _record_coverage_table_name
                    )],
                    conditions={"ArnNotLike": {"aws:PrincipalArn": _record_coverage_writers}},
                ),
            ]),
        )

        # Live Plan Table — adp-cs2-live spec 2026-10-04 § 6.2 (storage half).
        # Holds per-day servicing plan rows written by the live-tier planner and
        # dispatcher Lambdas and the operator-run roster script.
        # PK planDate (S), SK sk (S, values follow vehicleId#seq pattern).
        # TTL attribute 'ttl' — rows self-expire after the plan horizon passes.
        # Deliberately NOT in `self.tables`: every `tables` entry is exported and
        # granted read/write to the Flink role (flink_stack.py); the live-plan
        # table must not be reachable by Flink. Writers address it by name,
        # cms-{stage}-storage-live-plan.
        #
        # Resource policy (Fix B1): Deny all write actions to every principal
        # except the live-tier writers (planner role, dispatcher role) and human
        # operators who run the roster script. Flink's `table/cms-*-storage-*`
        # wildcard, the sim API's Lambda role, and the predictive role all match
        # the table name — the Deny policy wins over any identity Allow and keeps
        # them read-only without removing their identity grants.
        _live_plan_table_name = f"{construct_id}-live-plan"
        # construct_id is cms-<stage>-storage; strip "-storage" to get the prefix.
        _live_plan_writers = [
            # Live-tier planner and dispatcher: both write plan rows.
            Fn.sub(_lt_naming.planner_role_arn_pattern(construct_id)),
            Fn.sub(_lt_naming.dispatcher_role_arn_pattern(construct_id)),
            # Human operators running the roster --apply (planDate='roster' rows).
            Fn.sub(
                "arn:${AWS::Partition}:iam::${AWS::AccountId}:user/*"
            ),
            Fn.sub(
                "arn:${AWS::Partition}:iam::${AWS::AccountId}"
                ":role/aws-reserved/sso.amazonaws.com/*"
            ),
        ]
        self.live_plan_table = dynamodb.Table(
            self, "LivePlanTable",
            table_name=_live_plan_table_name,
            partition_key=dynamodb.Attribute(name="planDate", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="sk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            time_to_live_attribute="ttl",
            resource_policy=iam.PolicyDocument(statements=[
                iam.PolicyStatement(
                    sid="OnlyLiveTierWritesLivePlan",
                    effect=iam.Effect.DENY,
                    principals=[iam.AnyPrincipal()],
                    actions=[
                        "dynamodb:PutItem",
                        "dynamodb:UpdateItem",
                        "dynamodb:DeleteItem",
                        "dynamodb:BatchWriteItem",
                        "dynamodb:PartiQLInsert",
                        "dynamodb:PartiQLUpdate",
                        "dynamodb:PartiQLDelete",
                    ],
                    # The table's own ARN by name, not a Ref (a resource policy
                    # cannot reference the resource it is attached to).
                    resources=[Fn.sub(
                        "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/"
                        + _live_plan_table_name
                    )],
                    conditions={"ArnNotLike": {"aws:PrincipalArn": _live_plan_writers}},
                ),
            ]),
        )

        # Recalls Table — retired writer (spec 2026-10-05-fi-recall-warranty-stage-c U7).
        # Table and GSI stay deployed until the user confirms removal.
        # PK is the campaign number; SK lets us have per-vehicle match rows.
        self.tables['recalls'] = dynamodb.Table(
            self, "RecallsTable",
            table_name=f"{construct_id}-recalls",
            partition_key=dynamodb.Attribute(name="campaignNumber", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="vehicleId", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
        )
        self.tables['recalls'].add_global_secondary_index(
            index_name="vehicleId-index",
            partition_key=dynamodb.Attribute(name="vehicleId", type=dynamodb.AttributeType.STRING),
            projection_type=dynamodb.ProjectionType.ALL,
        )

        # Decision Journal Table (VFO autonomous decisions)
        self.tables['decision_journal'] = dynamodb.Table(
            self, "DecisionJournalTable",
            table_name=f"cms-{os.environ.get('DEPLOYMENT_STAGE', 'prod')}-decision-journal",
            partition_key=dynamodb.Attribute(name="decisionId", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
        )
        self.tables['decision_journal'].add_global_secondary_index(
            index_name="vehicleId-timestamp-index",
            partition_key=dynamodb.Attribute(name="vehicleId", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="timestamp", type=dynamodb.AttributeType.NUMBER),
            projection_type=dynamodb.ProjectionType.ALL,
        )

        # The VFO action-queue table was retired 2026-10-05: no writer or reader remains (CMS
        # issue 2026-10-05-flink-vfo-action-queue-writer-removed); test_storage_stack.py keeps it
        # out.

        # Vehicle Alerts Table — OEM1 B3.1: VHA 4-event lifecycle state machine
        # Per ADR 2026-06-01 "VHA alerts: new table vs reuse cms-{stage}-event-catalog":
        # PK=vehicleId, SK=wellKnownIndicator → one active row per vehicle+indicator pair.
        # No GSI needed for Phase B3: UI queries on PK alone via DDB Query.
        #
        # ⚠️ THIS TABLE HAS NEVER BEEN WRITTEN. It is EMPTY on staging (0 items,
        # verified 2026-08-29) and nothing populates it.
        #
        # This comment previously read "Written by vha_alerts_writer Lambda
        # (source=oem1-vha on every write)". That was never true. Commit 8fec058c
        # ("B3.1 VHA alerts table + DDB writer Lambda + 4-event lifecycle tests")
        # shipped the handler, this table and 7 passing tests, but never added a CDK
        # construct for the Lambda — so the writer existed only as source and ran
        # nowhere, from 2026-06-02 until it was deleted on 2026-08-29.
        #
        # The comment is called out rather than quietly fixed because it did real
        # damage: a `grep -rln vha_alerts_writer deployment/stacks/` matched THIS LINE
        # and returned storage_stack.py, which reads as "this stack deploys it". That
        # misled a later session into believing the writer was live. A grep for a
        # component's name proves a MENTION, not a deployment.
        # See issues/2026-08-28-vha-alerts-writer-never-wired/.
        #
        # WHERE ALERTS ACTUALLY LIVE: `cms-{stage}-storage-maintenance-alerts`, which
        # main_api reads and four UI components render. It is populated by
        # `services/simulation/enhanced_historical_data_injector.py` (hand-run bulk
        # backfill) and by the realtime simulator's per-trip alert branch. If you are
        # looking for the alerts the product shows, that is the table, not this one.
        #
        # This table is RETAINED rather than removed: dropping it from the template
        # would delete a deployed resource as a side effect of a code cleanup. Its
        # removal is a deliberate decision for whoever retires OEM1 B3.1.
        #
        # Attributes the deleted writer would have set (DDB is schemaless; kept for
        # ops archaeology only):
        #   indicator_state      STRING  ACTIVE | CLEARED
        #   fired_at             STRING  ISO-8601 UTC
        #   cleared_at           STRING  ISO-8601 UTC (null until Clear Warning)
        #   dtc_raw              STRING  raw DTC value (null if no DTC)
        #   dtc_system           STRING  ENGINE | BRAKE | SAFETY | ... (null if no DTC)
        #   dtc_cleared          BOOL    false until Clear DTC event
        #   dtc_cleared_at       STRING  ISO-8601 UTC (null until Clear DTC)
        #   severity             STRING  HIGH | CRITICAL
        #   symptom_key          STRING  from OEM1 event tags
        #   customer_action_key  STRING  from OEM1 event tags
        #   source               STRING  always "oem1-vha"
        #   shard_key_format     STRING  "vehicle" | "device"
        #   updated_at           STRING  ISO-8601 UTC (set on every write)
        self.tables['vehicle_alerts'] = dynamodb.Table(
            self, "VehicleAlertsTable",
            table_name=f"{construct_id}-vehicle-alerts",
            partition_key=dynamodb.Attribute(
                name="vehicleId",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="wellKnownIndicator",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            encryption=dynamodb.TableEncryption.AWS_MANAGED
        )

        # OEM1 Enrollment Requests Table (Phase 3 — spec 2026-06-05-cms-oem1-fleet-bulk-management)
        # Stores per-OEM1-request_id history for bulk enroll/unenroll operations.
        # Region-suffixed per cross-region namespace discipline (C6):
        #   cms-staging-storage-oem1-enrollment-requests-ap-northeast-1-123456789012 = 71 chars
        #   DynamoDB table-name limit = 255 chars — fits comfortably.
        #
        # Schema (DDB is schemaless; attributes documented for ops/tooling):
        #   request_id (PK)       NUMBER   OEM1 request_id from enroll/unenroll 202 response
        #   request_type          STRING   'ENROLL' | 'UN_ENROLL'
        #   vins                  SS       Set of VINs in this request
        #   sku                   STRING   OEM1 product SKU
        #   fleet_id              STRING   CMS fleet for this batch (ENROLL only)
        #   submitted_at          STRING   ISO8601
        #   submitted_by          STRING   Cognito sub of the submitter
        #   customer_id           STRING   OEM1 customer/account id (for quota tracking)
        #   driver_assignments    STRING   JSON-serialized {vin: driver_id} map (ENROLL only)
        #   status_summary        STRING   Last poll snapshot (last_polled_at, counts per fcs_code)
        #   last_polled_at        STRING   ISO8601; updated by admin_enrollment_poller
        #   terminal_at           STRING   ISO8601; set when all VINs reach terminal status
        #   hard_delete           BOOL     If true, poller hard-deletes vehicle on terminal UN_ENROLL
        #   client_request_id     STRING   Optional UUID-v4 from caller for idempotency dedup
        #                                  (absent for legacy/CLI callers — GSI is sparse)
        #   oem1_request_id       NUMBER   Alias of request_id for GSI replay convenience
        #   accepted_count        NUMBER   Count of VINs accepted by OEM1
        #   pre_flight_failure_count NUMBER Count of VINs that failed liteCheck
        #   expires_at            NUMBER   TTL epoch seconds (submitted_at + 90 days)
        self.tables['oem1_enrollment_requests'] = dynamodb.Table(
            self, "OEM1EnrollmentRequestsTable",
            table_name=f"{construct_id}-oem1-enrollment-requests-{self.region}-{self.account}",
            partition_key=dynamodb.Attribute(
                name="request_id",
                type=dynamodb.AttributeType.NUMBER
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            time_to_live_attribute="expires_at",
            encryption=dynamodb.TableEncryption.AWS_MANAGED
        )

        # GSI 1: submitted_by + submitted_at — "list my recent submissions" UI view
        self.tables['oem1_enrollment_requests'].add_global_secondary_index(
            index_name="SubmittedByIndex",
            partition_key=dynamodb.Attribute(
                name="submitted_by",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="submitted_at",
                type=dynamodb.AttributeType.STRING
            ),
            projection_type=dynamodb.ProjectionType.ALL
        )

        # GSI 2: customer_id + submitted_at — quota counter for admin_enroll_quota Lambda
        # (reads ENROLL rows in last 60 min keyed by customer_id per AQ2 / decisions.md 002)
        self.tables['oem1_enrollment_requests'].add_global_secondary_index(
            index_name="CustomerIdIndex",
            partition_key=dynamodb.Attribute(
                name="customer_id",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="submitted_at",
                type=dynamodb.AttributeType.STRING
            ),
            projection_type=dynamodb.ProjectionType.ALL
        )

        # GSI 3: fleet_id + submitted_at — fleet-scoped historical submission view
        self.tables['oem1_enrollment_requests'].add_global_secondary_index(
            index_name="FleetIdIndex",
            partition_key=dynamodb.Attribute(
                name="fleet_id",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="submitted_at",
                type=dynamodb.AttributeType.STRING
            ),
            projection_type=dynamodb.ProjectionType.ALL
        )

        # GSI 4: client_request_id — HASH-only sparse GSI for idempotency dedup
        # (rev 3.1 decision 014). SPARSE: rows without client_request_id (legacy callers,
        # CLI seed) are NOT indexed. admin_bulk_enroll / admin_bulk_unenroll query
        # this index when clientRequestId is present to replay a cached response
        # without re-calling OEM1. Projection includes fields needed for replay.
        self.tables['oem1_enrollment_requests'].add_global_secondary_index(
            index_name="ClientRequestIdIndex",
            partition_key=dynamodb.Attribute(
                name="client_request_id",
                type=dynamodb.AttributeType.STRING
            ),
            projection_type=dynamodb.ProjectionType.INCLUDE,
            non_key_attributes=[
                "request_id",
                "status_summary",
                "accepted_count",
                "pre_flight_failure_count",
                "oem1_request_id",
                "submitted_by",
                "submitted_at",
            ]
        )

        # cms-{stage}-storage-pm-schedules was removed from this stack on 2026-10-26
        # (AVX spec 2026-10-05-fi-fleet-health-stage-d, task 7.8): its 37 rows were
        # migrated to pm-plans on 2026-10-23 and nothing reads or writes it since (the
        # FI /pm/schedules routes answer without a table read). The table had
        # DeletionPolicy Retain, so this stack's update only lets go of it; it is
        # deleted by hand AFTER that update has run (7.8), never before.
        #
        # TEMPORARY EXPORT SHIM, same reason and same removal rule as the vehicle-costs
        # shim above: cms-{stage}-flink imports this auto-generated export, so keep it
        # under its exact name and output logical ID with the table's ARN as a literal
        # (CloudFormation refuses to delete an imported export or change its value).
        # REMOVE IT after the next cms-{stage}-flink deploy from main, once
        # `aws cloudformation list-imports --export-name <name>` is empty, together with
        # its pin in tests/test_storage_stack_pm_schedules_removed.py.
        CfnOutput(
            self, "ExportsOutputFnGetAttPmSchedulesTable5C187E32ArnA0C81774",
            value=f"arn:aws:dynamodb:{self.region}:{self.account}:table/{construct_id}-pm-schedules",
            export_name=f"{construct_id}:ExportsOutputFnGetAttPmSchedulesTable5C187E32ArnA0C81774",
        )

        # Fleet Locations Table — one row per (fleet, location).
        # PK fleetId (S), SK locationId (S).
        # Keyed by fleet so a fleet's locations are fleet-scoped by construction
        # (spec 2026-10-06-fi-rebalancing-stage-e § D2).
        # Stream on: ADP cms_ingest transformer reads this stream.
        # No GSI: fleet locations are queried by fleetId only.
        self.tables['fleet_locations'] = dynamodb.Table(
            self, "FleetLocationsTable",
            table_name=f"{construct_id}-fleet-locations",
            partition_key=dynamodb.Attribute(
                name="fleetId",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="locationId",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            stream=dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
        )

        # Vehicle Moves Table — the move log, one row per approved move.
        # PK fleetId (S), SK moveId (S).
        # NO GSI: decisions.md 2026-10-06 "GSI key for vehicle-moves: option (c)".
        # DynamoDB cannot index a list-typed attribute (vins is type L).
        # Per-vehicle history is via ADP (cms_ingest.vehicle_moves, unnested in SQL).
        # The Vehicle page queries with FilterExpression contains(vins, :vin)
        # on the fleetId partition.
        # Stream on: ADP cms_ingest transformer reads this stream.
        self.tables['vehicle_moves'] = dynamodb.Table(
            self, "VehicleMovesTable",
            table_name=f"{construct_id}-vehicle-moves",
            partition_key=dynamodb.Attribute(
                name="fleetId",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="moveId",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            stream=dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
        )

        # Cost Actions Table — one row per cost recommendation action taken by a fleet
        # operator.  PK: record_id (S); GSI fleet_id-created_at-index for list reads.
        # Spec: 2026-10-02-fi-cost-stage-b § G6-D6.
        # NOT in `self.tables`: flink_stack.py iterates self.tables and grants
        # read/write on every one; the cost-actions table must not be writable by
        # Flink.
        self.cost_actions_table = dynamodb.Table(
            self, "CostActionsTable",
            table_name=f"{construct_id}-cost-actions",
            partition_key=dynamodb.Attribute(
                name="record_id",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
        )
        self.cost_actions_table.add_global_secondary_index(
            index_name="fleet_id-created_at-index",
            partition_key=dynamodb.Attribute(
                name="fleet_id",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="created_at",
                type=dynamodb.AttributeType.STRING
            ),
            projection_type=dynamodb.ProjectionType.ALL,
        )
        # W3 (security fix): cross-fleet GET queries this GSI instead of
        # performing a full-table Scan.  Every record carries record_kind =
        # "cost_action"; the GSI key enables a bounded Query newest-first.
        self.cost_actions_table.add_global_secondary_index(
            index_name="record_kind-created_at-index",
            partition_key=dynamodb.Attribute(
                name="record_kind",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="created_at",
                type=dynamodb.AttributeType.STRING
            ),
            projection_type=dynamodb.ProjectionType.ALL,
        )
        # V1 (security review cycle 2 Suggestion fix — Fix G6-V1): GET
        # /cost-actions?vehicleId= queries this GSI instead of reading the
        # fleet's newest 201 records and Python-filtering by vehicle_id.
        # Pre-fix, when a fleet's newest 201 records were all for other
        # vehicles, a target vehicle's older records vanished with
        # ``truncated`` unset.  Table is not yet deployed; the GSI is created
        # with the table in its first deploy (CloudFormation allows multiple
        # GSIs on table creation; the one-GSI-per-update limit applies only
        # to existing tables — same reasoning as the record_kind GSI above).
        self.cost_actions_table.add_global_secondary_index(
            index_name="vehicle_id-created_at-index",
            partition_key=dynamodb.Attribute(
                name="vehicle_id",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="created_at",
                type=dynamodb.AttributeType.STRING
            ),
            projection_type=dynamodb.ProjectionType.ALL,
        )

        # Groundings Table — one row per recall grounding action.
        # PK: vehicleId (S); SK: actionId (S).
        # Sparse GSI open-groundings-index: pk openFleetId, sk groundedAt (ALL).
        # The sparse index is present only while the grounding is open
        # (openFleetId is removed on return-to-service).  Counting open
        # groundings per fleet is a Query on this index; no Scan is granted.
        # Spec: 2026-10-05-fi-recall-warranty-stage-c § G6-8.
        # NOT in `self.tables`: flink_stack.py iterates self.tables and grants
        # read/write on every one. Staying out of that dict is not enough on its
        # own: Flink's `table/cms-*-storage-*` statement and the simulation and
        # predictive roles' wildcard statements match this table's name too
        # (stage C 6.6 security review W1). So the table's resource policy
        # denies every data write from any principal other than the Fleet
        # Intelligence role (`cms-{stage}-ui-FleetIntelligenceRole*`, the only
        # writer: POST /groundings and return to service). An explicit Deny in
        # a resource policy wins over any identity Allow. Reads, the stream and
        # control-plane calls are not affected.
        # Stream (NEW_AND_OLD_IMAGES, as CMS's other ADP-replicated tables):
        # FI stage E (AVX spec 2026-10-06-fi-rebalancing-stage-e) reads groundings
        # through ADP cms_ingest for its "never move a grounded vehicle" rule
        # (stage C task 6.6 carry). ADP reads the stream through
        # `VehicleGroundingsEventSource` in
        # `platform-foundation/stacks/optional/cms_ingest_source_stack.py`
        # (projection `vehicle_groundings`). CMS itself never reads it.
        # construct_id is cms-<stage>-storage (checked above, before the safety
        # alarm), and app.py names the ui stack cms-<stage>-ui.
        groundings_table_name = f"{construct_id}-vehicle-groundings"
        groundings_writer_role_arns = Fn.sub(
            "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/"
            + construct_id[: -len("-storage")]
            + "-ui-FleetIntelligenceRole*"
        )
        self.groundings_table = dynamodb.Table(
            self, "GroundingsTable",
            table_name=groundings_table_name,
            partition_key=dynamodb.Attribute(
                name="vehicleId",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="actionId",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            stream=dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,
            resource_policy=iam.PolicyDocument(statements=[
                iam.PolicyStatement(
                    sid="OnlyFleetIntelligenceWritesGroundings",
                    effect=iam.Effect.DENY,
                    principals=[iam.AnyPrincipal()],
                    actions=[
                        "dynamodb:PutItem",
                        "dynamodb:UpdateItem",
                        "dynamodb:DeleteItem",
                        "dynamodb:BatchWriteItem",
                        "dynamodb:PartiQLInsert",
                        "dynamodb:PartiQLUpdate",
                        "dynamodb:PartiQLDelete",
                    ],
                    # The table's own ARN by name, not a Ref (a resource policy
                    # can't reference the resource it is attached to).
                    resources=[Fn.sub(
                        "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/"
                        + groundings_table_name
                    )],
                    conditions={"ArnNotLike": {"aws:PrincipalArn": groundings_writer_role_arns}},
                ),
            ]),
        )
        self.groundings_table.add_global_secondary_index(
            index_name="open-groundings-index",
            partition_key=dynamodb.Attribute(
                name="openFleetId",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="groundedAt",
                type=dynamodb.AttributeType.STRING
            ),
            projection_type=dynamodb.ProjectionType.ALL,
        )

        # PM Plans Table — preventive-maintenance plans (spec 2026-10-05-fi-fleet-health-
        # stage-d D6, task 7.3). PK fleetId (S), SK planId (S): a fleet's plans are one
        # partition, so every read is a Query and fleet scope holds by construction.
        # Stream on (NEW_AND_OLD_IMAGES): ADP's cms_ingest transformer is its only reader
        # (ADP context key `cms_pm_plans_stream_arn`), so the stream stays within the
        # two-readers-per-shard limit. No GSI. Replaces `pm-schedules` (deleted in 7.8).
        # NOT in `self.tables`: flink_stack.py grants Flink read/write on every entry
        # there; only the Fleet Intelligence Lambda writes plans.
        self.pm_plans_table = dynamodb.Table(
            self, "PmPlansTable",
            table_name=f"{construct_id}-pm-plans",
            partition_key=dynamodb.Attribute(
                name="fleetId",
                type=dynamodb.AttributeType.STRING
            ),
            sort_key=dynamodb.Attribute(
                name="planId",
                type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            stream=dynamodb.StreamViewType.NEW_AND_OLD_IMAGES,
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
        )
        # Not exported: ADP takes the ARN as a deploy-time context value, and an export
        # would block later changes to this table while any stack imports it.
        CfnOutput(
            self, "PmPlansTableStreamArn",
            value=self.pm_plans_table.table_stream_arn or "",
            description=(
                "PM plans table stream ARN (NEW_AND_OLD_IMAGES), for ADP's "
                "cms_pm_plans_stream_arn context key."
            ),
        )

        # Outputs for each table
        for table_name, table in self.tables.items():
            # Skip non-table entries, if any
            if not hasattr(table, 'table_name'):
                continue
            # Replace underscores with hyphens for export names
            export_name = table_name.replace('_', '-')
            CfnOutput(
                self, f"{table_name.title().replace('_', '')}TableName",
                value=table.table_name,
                export_name=f"{construct_id}-{export_name}-table-name"
            )
            
            CfnOutput(
                self, f"{table_name.title().replace('_', '')}TableArn",
                value=table.table_arn,
                export_name=f"{construct_id}-{export_name}-table-arn"
            )

        # Vehicles-table stream ARN — exported explicitly so the Connected Services
        # subscription stack (spec 2026-09-10-cms-connected-services-subscriptions
        # T3.3) can attach a DynamoEventSource without a same-stack table
        # reference. The stream itself is enabled on the table above; this is the
        # cross-stack handle to it. Kept minimal — one extra output rather than a
        # loop-time change that would export streams for every table.
        CfnOutput(
            self, "VehiclesTableStreamArn",
            value=self.tables['vehicles'].table_stream_arn or "",
            description=(
                "Vehicles-table DynamoDB stream ARN (NEW_AND_OLD_IMAGES). "
                "Consumed by the Connected Services subscription plane's "
                "availability listener."
            ),
            export_name=f"{construct_id}-vehicles-stream-arn",
        )
        
        # TODO: Add ElastiCache Redis for real-time vehicle state
        # Will be added to MSK stack for proper VPC co-location

        # ── Critical Events engine: tables, seeder role, SSM (D6, S1, S2) ──────
        # Task T2.3 — spec 2026-12-08-critical-events-engine.
        #
        # Stage extracted from construct_id ("cms-<stage>-storage").
        _ce_stage = construct_id[len("cms-"):-len("-storage")]

        # Data-write actions denied by both resource policies (7 actions). Not
        # TransactWriteItems: it is not an IAM action, and DynamoDB rejects it in a
        # resource policy ("Invalid policy document: The following action names are
        # invalid", the 2026-12-10 staging deploy, issue
        # 2026-12-10-ce-table-resource-policy-invalid-action). Transactional writes are
        # authorised per PutItem/UpdateItem/DeleteItem/ConditionCheckItem
        # (with dynamodb:EnclosingOperation=TransactWriteItems), so the Deny below covers them.
        # T3.3 MUST grant PutItem/UpdateItem/DeleteItem/ConditionCheckItem for the
        # engine role's transactional episode + OPEN-marker atomic write.
        _ce_write_actions = [
            "dynamodb:PutItem",
            "dynamodb:UpdateItem",
            "dynamodb:DeleteItem",
            "dynamodb:BatchWriteItem",
            "dynamodb:PartiQLInsert",
            "dynamodb:PartiQLUpdate",
            "dynamodb:PartiQLDelete",
        ]

        # ── episodes table (D6, S2) ───────────────────────────────────────────
        # Name deliberately omits "storage-": the shared Flink role's
        # cms-*-storage-* write wildcard (flink_stack.py:354-355) would match it;
        # the resource policy is the write guard.
        # PK vehicleId (S), SK episodeKey (S, EP#<event_id>#<openedAtCarMs>).
        # Stream NEW_IMAGE: AVX episode consumer (D8).
        #
        # S2 exception — engine role ARN:
        # IAM roles are account-wide; region suffix avoids collision on
        # multi-region deploy per cross-region-namespace.md.
        # T3.3 MUST create this role with exactly this name.
        _critical_events_table_name = f"cms-{_ce_stage}-critical-events"
        _engine_role_arn = Fn.sub(
            "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/"
            f"cms-{_ce_stage}-critical-event-engine-${{AWS::Region}}"
        )
        self.critical_events_table = dynamodb.Table(
            self, "CriticalEventsTable",
            table_name=_critical_events_table_name,
            partition_key=dynamodb.Attribute(name="vehicleId", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(name="episodeKey", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            deletion_protection=True,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            stream=dynamodb.StreamViewType.NEW_IMAGE,
            resource_policy=iam.PolicyDocument(statements=[
                iam.PolicyStatement(
                    sid="OnlyEngineWritesEpisodes",
                    effect=iam.Effect.DENY,
                    principals=[iam.AnyPrincipal()],
                    actions=_ce_write_actions,
                    resources=[Fn.sub(
                        "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/"
                        + _critical_events_table_name
                    )],
                    conditions={"ArnNotLike": {"aws:PrincipalArn": [_engine_role_arn]}},
                ),
            ]),
        )

        # ── rules table (D3, S1) ──────────────────────────────────────────────
        # PK event_id (S). No SK (one row per event). PITR; RETAIN; no stream.
        #
        # S1 exception — seeder role ARN:
        # Same region-suffix pattern (account-wide IAM namespace).
        _rules_table_name = f"cms-{_ce_stage}-critical-event-rules"
        _seeder_role_arn = Fn.sub(
            "arn:${AWS::Partition}:iam::${AWS::AccountId}:role/"
            f"cms-{_ce_stage}-critical-event-rules-seeder-${{AWS::Region}}"
        )
        self.critical_event_rules_table = dynamodb.Table(
            self, "CriticalEventRulesTable",
            table_name=_rules_table_name,
            partition_key=dynamodb.Attribute(name="event_id", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.RETAIN,
            deletion_protection=True,  # security g2 S2: a rules-table drop would silence every event
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            resource_policy=iam.PolicyDocument(statements=[
                iam.PolicyStatement(
                    sid="OnlySeederWritesRules",
                    effect=iam.Effect.DENY,
                    principals=[iam.AnyPrincipal()],
                    actions=_ce_write_actions,
                    resources=[Fn.sub(
                        "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/"
                        + _rules_table_name
                    )],
                    conditions={"ArnNotLike": {"aws:PrincipalArn": [_seeder_role_arn]}},
                ),
            ]),
        )

        # ── seeder role (S1) ──────────────────────────────────────────────────
        # Only the deploy operator (an SSO-assumed role in this account) can
        # assume this role.  AccountPrincipal scopes the trust to this account;
        # the ArnLike operator condition restricts to
        # role/aws-reserved/sso.amazonaws.com/* only.  IAM users are left out on
        # purpose (user's decision 2026-12-09, prompt 93: the account signs in
        # through SSO only), unlike the older operator policies at ~1383, ~1455.
        #
        # Signal-catalog Scan: seed_critical_event_rules.py must validate that
        # every signal ID referenced by a rule has a catalog row with units
        # configured (D2 refuses rules on signals 67/69/72/74 and 50 until units
        # are set in T2.6).
        _signal_catalog_table_name = f"cms-{_ce_stage}-signal-catalog"
        self.critical_event_rules_seeder_role = iam.Role(
            self, "CriticalEventRulesSeederRole",
            role_name=Fn.sub(
                f"cms-{_ce_stage}-critical-event-rules-seeder-${{AWS::Region}}"
            ),
            assumed_by=iam.AccountPrincipal(self.account).with_conditions({
                "ArnLike": {
                    "aws:PrincipalArn": [
                        Fn.sub(
                            "arn:${AWS::Partition}:iam::${AWS::AccountId}"
                            ":role/aws-reserved/sso.amazonaws.com/*"
                        ),
                    ]
                }
            }),
            description=(
                f"Seeder role for cms-{_ce_stage}-critical-event-rules table (S1); "
                "assumed by deploy operators only."
            ),
        )
        self.critical_event_rules_seeder_role.add_to_policy(iam.PolicyStatement(
            sid="RulesTableWrite",
            actions=[
                "dynamodb:PutItem",
                "dynamodb:UpdateItem",
                "dynamodb:GetItem",
                "dynamodb:Scan",
            ],
            resources=[Fn.sub(
                "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/"
                + _rules_table_name
            )],
        ))
        self.critical_event_rules_seeder_role.add_to_policy(iam.PolicyStatement(
            sid="SignalCatalogScan",
            actions=["dynamodb:Scan"],
            resources=[Fn.sub(
                "arn:${AWS::Partition}:dynamodb:${AWS::Region}:${AWS::AccountId}:table/"
                + _signal_catalog_table_name
            )],
        ))

        # ── SSM parameters (D6) ───────────────────────────────────────────────
        # AVX stack resolves these at deploy time to wire the stream consumer
        # and the DDB client without hard-coding names.
        ssm.StringParameter(
            self, "CriticalEventsTableNameParam",
            parameter_name=f"/cms/{_ce_stage}/critical-events/table-name",
            string_value=_critical_events_table_name,
            description=(
                f"Critical-events table name ({_ce_stage}); consumed by AVX stack."
            ),
        )
        ssm.StringParameter(
            self, "CriticalEventsStreamArnParam",
            parameter_name=f"/cms/{_ce_stage}/critical-events/stream-arn",
            string_value=self.critical_events_table.table_stream_arn or "",
            description=(
                f"Critical-events DynamoDB stream ARN ({_ce_stage}); consumed by AVX stack."
            ),
        )

        # ── Vehicle attribute coverage (spec 2026-12-17-platform-core-modules, D12, Design § 10 "Coverage") ──
        # A core job, so a core-alone install has it. Daily: paged, projected scan of the vehicles table, join on
        # each car's model row (name + version) and fleet row, write one item under the coverage key of
        # dashboard_metrics_cache, which GET /api/v1/vehicle-attributes/catalogue serves.
        self._add_vehicle_attribute_coverage(_stage_for_alarms, _alarm_topic)

        # ── Platform contract keys (spec 2026-12-17-platform-core-modules, Design § 1, D13 item 1) ──
        # /platform/<stage>/*; the /cms/<stage>/critical-events/* params above stay until v0.8.0.
        _contract = _platform_keys.load_contract()
        _vehicles_stream_arn = self.tables['vehicles'].table_stream_arn
        _critical_events_stream_arn = self.critical_events_table.table_stream_arn
        if not _vehicles_stream_arn or not _critical_events_stream_arn:
            raise _platform_keys.PlatformKeyError("vehicles and critical-events tables must have streams enabled")
        _platform_keys.write_platform_keys(self, _ce_stage, "storage", {
            "tables/vehicles": self.tables['vehicles'].table_name,
            "tables/commands": self.tables['commands'].table_name,
            "tables/telemetry": self.tables['telemetry'].table_name,
            "tables/maintenance-alerts": self.tables['maintenance_events'].table_name,
            "tables/charging-sessions": self.tables['charging_sessions'].table_name,
            "tables/fleets": self.tables['fleets'].table_name,
            "tables/safety-events": self.tables['safety_events'].table_name,
            "tables/critical-events": self.critical_events_table.table_name,
            "critical-events/table-name": _critical_events_table_name,
            "critical-events/stream-arn": _critical_events_stream_arn,
            "streams/vehicles": _vehicles_stream_arn,
            "streams/critical-events": _critical_events_stream_arn,
            "vehicle-attributes/catalogue-version": str(_contract["vehicleAttributes"]["catalogueVersion"]),
            "events/vehicle-attributes-changed": json.dumps(
                _contract["vehicleAttributes"]["changeEvent"], separators=(",", ":"), sort_keys=True),
        }, contract=_contract)

    # Projection of the coverage scan: the vehicles-table stored fields of the catalogue (top-level names, since
    # dynamodb:Attributes sees only those) plus the join keys. Must equal the handler's projected_attributes().
    VEHICLE_ATTRIBUTE_COVERAGE_JOIN_KEYS = ("vin", "modelManifestName", "modelManifestVersion", "fleetId")
    VEHICLE_ATTRIBUTE_COVERAGE_KEY = "vehicle-attributes-coverage"

    @classmethod
    def vehicle_attribute_coverage_projection(cls, contract: dict) -> list:
        catalogue = contract["vehicleAttributes"]
        names = set(cls.VEHICLE_ATTRIBUTE_COVERAGE_JOIN_KEYS)
        for spec in list(catalogue["attributes"]) + list(catalogue.get("families", [])):
            if spec["stored"]["table"] == "vehicles":
                names.add(spec["stored"]["field"].split(".", 1)[0])
        return sorted(names)

    def _add_vehicle_attribute_coverage(self, stage: str, alarm_topic) -> None:
        vehicles = self.tables['vehicles']
        fleets = self.tables['fleets']
        cache = self.tables['dashboard_metrics_cache']
        # Owned by cms-<stage>-data-processing (deployed after storage), so named here, not referenced.
        model_table_name = f"cms-{stage}-model-manifest"
        model_table_arn = f"arn:aws:dynamodb:{self.region}:{self.account}:table/{model_table_name}"

        fn = lambda_.Function(
            self, "VehicleAttributeCoverage",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="handler.handler",
            code=lambda_.Code.from_asset(
                # Absolute: the jsii kernel resolves a relative asset path against its own start directory, which
                # is not deployment/ when a test run starts from the repo root.
                os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..",
                                             "services", "vehicle_attribute_coverage")),
                # cms_platform_runtime and platform-contract.json are committed symlinks into shared/.
                follow_symlinks=SymlinkFollowMode.ALWAYS,
                exclude=["tests", "**/__pycache__", "*.pyc", ".pytest_cache", ".ruff_cache", ".mypy_cache"],
            ),
            timeout=Duration.minutes(15),
            memory_size=512,
            log_retention=logs.RetentionDays.ONE_MONTH,
            description=f"cms-{stage}: daily vehicle attribute coverage for the attribute catalogue",
            environment={
                "VEHICLES_TABLE_NAME": vehicles.table_name,
                "FLEETS_TABLE_NAME": fleets.table_name,
                "MODEL_MANIFEST_TABLE_NAME": model_table_name,
                "DASHBOARD_METRICS_CACHE_TABLE": cache.table_name,
                "DEPLOYMENT_STAGE": stage,
            },
        )
        projection = self.vehicle_attribute_coverage_projection(_platform_keys.load_contract())
        # DynamoDB counts the table's key attribute in a projected Scan's dynamodb:Attributes, so the allowed list
        # needs it even though the job doesn't project it (issue 2026-12-22-coverage-job-scan-denied-table-key:
        # without it every Scan is denied on page 1).
        scan_attributes = sorted(set(projection) | {vehicles.schema().partition_key.name})
        fn.add_to_role_policy(iam.PolicyStatement(
            sid="CoverageScanVehiclesProjected",
            actions=["dynamodb:Scan"],
            resources=[vehicles.table_arn],
            conditions={
                "ForAllValues:StringEquals": {"dynamodb:Attributes": scan_attributes},
                "StringEquals": {"dynamodb:Select": "SPECIFIC_ATTRIBUTES"},
                # ForAllValues passes on an empty set: require the projection to be present.
                "Null": {"dynamodb:Attributes": "false"},
            },
        ))
        fn.add_to_role_policy(iam.PolicyStatement(
            sid="CoverageGetModelRows",
            actions=["dynamodb:GetItem"],
            resources=[model_table_arn],
            conditions={"ForAllValues:StringLike": {"dynamodb:LeadingKeys": ["MODEL#*"]}},
        ))
        fn.add_to_role_policy(iam.PolicyStatement(
            sid="CoverageGetFleetRows",
            actions=["dynamodb:GetItem"],
            resources=[fleets.table_arn],
        ))
        fn.add_to_role_policy(iam.PolicyStatement(
            sid="CoveragePutCoverageItem",
            actions=["dynamodb:PutItem"],
            resources=[cache.table_arn],
            conditions={"ForAllValues:StringEquals": {
                "dynamodb:LeadingKeys": [self.VEHICLE_ATTRIBUTE_COVERAGE_KEY]}},
        ))
        events.Rule(
            self, "VehicleAttributeCoverageDaily",
            description=f"cms-{stage}: run the vehicle attribute coverage job once a day",
            schedule=events.Schedule.cron(minute="0", hour="6"),
            targets=[events_targets.LambdaFunction(fn)],
        )
        self.vehicle_attribute_coverage_fn = fn
        # The coverage job counts inServiceDate and ownerType coverage, so its Scan names owner fields; app.py passes
        # this exact role path to OwnerAttributeGrantAspect (spec D12). Any other role naming them fails synth.
        self.owner_attribute_core_role_paths = [fn.role.node.path]

        # D12: any ambiguous owner value (looks like oem-owner, isn't exactly it) pages the stage alarm topic.
        self.owner_type_ambiguous_alarm = cloudwatch.Alarm(
            self, "OwnerTypeAmbiguousAlarm",
            alarm_name=f"cms-{stage}-vehicle-attributes-owner-type-ambiguous",
            alarm_description=(
                "A vehicle's attributes.fleetType equals oem-owner ignoring case and spaces but is not exactly "
                "oem-owner: the critical-events engine routes it to the fleet though it looks like an owner car. "
                "The coverage job's log lists each VIN (OwnerTypeAmbiguous vin=...); fix the row's value."
            ),
            metric=cloudwatch.Metric(
                namespace="Platform/VehicleAttributes",
                metric_name="OwnerTypeAmbiguous",
                dimensions_map={"stage": stage},
                statistic="Sum",
                period=Duration.days(1),
            ),
            threshold=0,
            evaluation_periods=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        self.owner_type_ambiguous_alarm.add_alarm_action(cw_actions.SnsAction(alarm_topic))
