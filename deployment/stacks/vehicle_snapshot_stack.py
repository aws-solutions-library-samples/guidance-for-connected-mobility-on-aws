"""Vehicle snapshot stack — task 4.1 (CMS spec 2026-10-22-vehicle-data-consistency).

Once-daily scheduled Lambda (07:30 UTC) that reads the managed-car snapshot
from DynamoDB + Athena/ADP and writes ``cms-{stage}-storage-vehicle-snapshot``.

The schedule rule is DISABLED by default; set CDK context
``vehicle_snapshot_schedule_enabled=true`` to enable it.  Two alarms send to
``cms-{stage}-simulation-alarms``: one on Errors (≥ 1 in 1 h) and one on
Invocations (FILL(m,0) < 1 in 25 h, missing=BREACHING).

Lane K: this stack, deployment/app.py one block, and the reader entry in
test_vehicle_producer_write_guard.py.
Lane J: services/vehicle_snapshot/** only.
Lane G: ADP cms_vehicle_snapshot_grants_stack.py.

Handler: services/vehicle_snapshot/job.handler (python 3.12).
"""
from __future__ import annotations

import shutil
from pathlib import Path

import aws_cdk as cdk
from aws_cdk import (
    ArnFormat,
    Duration,
    RemovalPolicy,
    Stack,
    aws_cloudwatch as cloudwatch,
    aws_cloudwatch_actions as cw_actions,
    aws_dynamodb as dynamodb,
    aws_events as events,
    aws_events_targets as events_targets,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_sns as sns,
)
from constructs import Construct

# ---------------------------------------------------------------------------
# Path constants
# ---------------------------------------------------------------------------

_THIS = Path(__file__).resolve()
_DEPLOYMENT = _THIS.parent.parent                 # deployment/
_REPO = _DEPLOYMENT.parent                        # repo root
_BUILD = _THIS.parent / ".build" / "vehicle_snapshot"

# ---------------------------------------------------------------------------
# Module-level constants (consumed by tests and the ADP lockstep check)
# ---------------------------------------------------------------------------

# Sorted tuple of the 14 ADP objects the snapshot role reads (F-S8; F17 swapped the
# fleet_ops.faults view and its closure for fleet_health.vehicle_fault_status_daily).
# Two of these (fleet_ops.daily_usage, cms_ingest.vin_cms_fleet) are views; they have
# no lake data location.
ADP_READ_OBJECTS: tuple[str, ...] = tuple(sorted([
    "cms_ingest.fleet_enrollment",
    "cms_ingest.fleets",
    "cms_ingest.record_coverage",
    "cms_ingest.trips",
    "cms_ingest.vehicles",
    "cms_ingest.vin_cms_fleet",
    "dimensions.vins",
    "energy_usage.energy_usage",
    "fleet_health.pm_vehicle_status_daily",
    "fleet_health.snapshot_runs",
    "fleet_health.vehicle_fault_status_daily",
    "fleet_ops.daily_usage",
    "service_records.service_records",
    "tire_health.tire_health",
]))

# The 7 databases those objects span.
ADP_READ_DATABASES: tuple[str, ...] = (
    "cms_ingest",
    "dimensions",
    "energy_usage",
    "fleet_health",
    "fleet_ops",
    "service_records",
    "tire_health",
)

# Lake object prefixes with data (12; views have no location).
# No trailing slash: each is used as "<loc>/*" for GetObject and
# as StringLike conditions "<loc>" / "<loc>/*" for ListBucket.
ADP_DATA_LOCATIONS: tuple[str, ...] = (
    "curated/cms-ingest/fleet_enrollment",
    "curated/cms-ingest/fleets",
    "curated/cms-ingest/record_coverage",
    "curated/cms-ingest/trips",
    "curated/cms-ingest/vehicles",
    "curated/fleet_health/pm_vehicle_status_daily",
    "curated/fleet_health/snapshot_runs",
    "curated/fleet_health/vehicle_fault_status_daily",
    "curated/tire_health/tire_health",
    "dimensions/vins",
    "iceberg/energy_usage/energy_usage",
    "iceberg/service_records/service_records",
)

# ---------------------------------------------------------------------------
# Import naming helpers (same try/except as the other stacks)
# ---------------------------------------------------------------------------
try:
    import stacks._fleet_intelligence_naming as _fi_naming  # noqa: PLC0415
except ImportError:
    import _fleet_intelligence_naming as _fi_naming  # type: ignore[no-redef]

# ---------------------------------------------------------------------------
# Bundler
# ---------------------------------------------------------------------------

def _bundle_lambda() -> str:
    """Stage the vehicle-snapshot Lambda asset into .build/vehicle_snapshot/.

    Copies exactly four files:
      services/vehicle_snapshot/__init__.py
      services/vehicle_snapshot/derive.py
      services/vehicle_snapshot/job.py
      modules/cms_ui/source/handlers/main_api/fi_action_queue.py → fi_action_queue.py

    Raises FileNotFoundError if any is missing.  No pip installs.
    """
    src_job_dir = _REPO / "services" / "vehicle_snapshot"
    src_fi = _REPO / "modules" / "cms_ui" / "source" / "handlers" / "main_api" / "fi_action_queue.py"

    for p in (
        src_job_dir / "__init__.py",
        src_job_dir / "derive.py",
        src_job_dir / "job.py",
        src_fi,
    ):
        if not p.is_file():
            raise FileNotFoundError(f"vehicle-snapshot bundle: source missing: {p}")

    dst = _BUILD
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True, exist_ok=True)

    svc_dst = dst / "services" / "vehicle_snapshot"
    svc_dst.mkdir(parents=True)
    for name in ("__init__.py", "derive.py", "job.py"):
        shutil.copy2(src_job_dir / name, svc_dst / name)
    shutil.copy2(src_fi, dst / "fi_action_queue.py")

    return str(dst)


# ---------------------------------------------------------------------------
# Stack
# ---------------------------------------------------------------------------

class VehicleSnapshotStack(Stack):
    """Snapshot Lambda + DynamoDB table for the managed-car daily snapshot (task 4.1).

    Context keys consumed:
      ``vehicle_snapshot_schedule_enabled`` — set to ``"true"`` to enable the
          EventBridge cron rule (default: rule created DISABLED).
    """

    def __init__(
        self,
        scope: Construct,
        construct_id: str,
        *,
        stage: str,
        **kwargs,
    ) -> None:
        super().__init__(scope, construct_id, **kwargs)

        # ── Context ──────────────────────────────────────────────────────────
        schedule_enabled: bool = self.node.try_get_context(
            "vehicle_snapshot_schedule_enabled"
        ) in (True, "true", "1")

        # ── Resource-name helpers ─────────────────────────────────────────────
        adp_region = _fi_naming.ADP_REGION
        workgroup = _fi_naming.workgroup_name(stage)
        results_bucket = _fi_naming.results_bucket_name(stage, self.account)
        results_prefix = _fi_naming.RESULTS_PREFIX
        lake_bucket = _fi_naming.adp_lake_bucket_name(stage, self.account)

        def _ddb(table_suffix: str, index: str | None = None) -> str:
            name = f"cms-{stage}-storage-{table_suffix}"
            if index:
                name = f"{name}/index/{index}"
            return self.format_arn(service="dynamodb", resource="table", resource_name=name)

        def _ddb_raw(full_name: str, index: str | None = None) -> str:
            name = full_name
            if index:
                name = f"{name}/index/{index}"
            return self.format_arn(service="dynamodb", resource="table", resource_name=name)

        # ── DynamoDB snapshot table ──────────────────────────────────────────
        snapshot_table = dynamodb.Table(
            self, "VehicleSnapshotTable",
            table_name=f"cms-{stage}-storage-vehicle-snapshot",
            partition_key=dynamodb.Attribute(name="vehicleId", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True),
            encryption=dynamodb.TableEncryption.AWS_MANAGED,
            removal_policy=RemovalPolicy.RETAIN,
        )

        # ── IAM role ─────────────────────────────────────────────────────────
        role = iam.Role(
            self, "SnapshotLambdaRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                )
            ],
        )

        # DynamoDB Scan — vehicles, service-history, DMS repair-orders
        role.add_to_policy(iam.PolicyStatement(
            sid="DDBScanSources",
            actions=["dynamodb:Scan"],
            resources=[
                _ddb("vehicles"),
                _ddb("service-history"),
                _ddb_raw(f"dms-{stage}-repair-orders"),
            ],
        ))

        # DynamoDB Query — AVX findings and actions by_fleet GSIs
        role.add_to_policy(iam.PolicyStatement(
            sid="DDBQueryAvxByFleet",
            actions=["dynamodb:Query"],
            resources=[
                _ddb_raw(f"vsa-{stage}-avx-findings", "by_fleet"),
                _ddb_raw(f"vsa-{stage}-avx-actions", "by_fleet"),
            ],
        ))

        # DynamoDB BatchWriteItem — snapshot table only
        role.add_to_policy(iam.PolicyStatement(
            sid="DDBBatchWriteSnapshot",
            actions=["dynamodb:BatchWriteItem"],
            resources=[snapshot_table.table_arn],
        ))

        # Athena — FI workgroup in us-east-1
        role.add_to_policy(iam.PolicyStatement(
            sid="AthenaQueryExecution",
            actions=[
                "athena:StartQueryExecution",
                "athena:GetQueryExecution",
                "athena:GetQueryResults",
                "athena:StopQueryExecution",
            ],
            resources=[
                self.format_arn(
                    service="athena",
                    region=adp_region,
                    resource="workgroup",
                    resource_name=workgroup,
                )
            ],
        ))

        # S3 results bucket — PutObject + GetObject under RESULTS_PREFIX
        role.add_to_policy(iam.PolicyStatement(
            sid="AthenaResultsS3RW",
            actions=["s3:PutObject", "s3:GetObject"],
            resources=[f"arn:aws:s3:::{results_bucket}/{results_prefix}*"],
        ))
        role.add_to_policy(iam.PolicyStatement(
            sid="AthenaResultsBucketLocation",
            actions=["s3:GetBucketLocation"],
            resources=[f"arn:aws:s3:::{results_bucket}"],
        ))
        role.add_to_policy(iam.PolicyStatement(
            sid="AthenaResultsBucketList",
            actions=["s3:ListBucket"],
            resources=[f"arn:aws:s3:::{results_bucket}"],
            conditions={"StringLike": {"s3:prefix": [results_prefix, f"{results_prefix}*"]}},
        ))

        # S3 ADP lake — GetObject on all 12 data-location prefixes
        role.add_to_policy(iam.PolicyStatement(
            sid="AdpLakeGetObject",
            actions=["s3:GetObject"],
            resources=[
                f"arn:aws:s3:::{lake_bucket}/{loc}/*"
                for loc in ADP_DATA_LOCATIONS
            ],
        ))
        # ListBucket conditioned on each location prefix (and its /* form)
        role.add_to_policy(iam.PolicyStatement(
            sid="AdpLakeListBucket",
            actions=["s3:ListBucket"],
            resources=[f"arn:aws:s3:::{lake_bucket}"],
            conditions={"StringLike": {"s3:prefix": [
                p
                for loc in ADP_DATA_LOCATIONS
                for p in (loc, f"{loc}/*")
            ]}},
        ))
        # GetBucketLocation — unconditioned (s3:prefix is only set on List calls)
        role.add_to_policy(iam.PolicyStatement(
            sid="AdpLakeBucketLocation",
            actions=["s3:GetBucketLocation"],
            resources=[f"arn:aws:s3:::{lake_bucket}"],
        ))

        # KMS — ADP lake SSE-KMS via S3 ViaService
        role.add_to_policy(iam.PolicyStatement(
            sid="AdpLakeKmsDecrypt",
            actions=["kms:Decrypt", "kms:DescribeKey"],
            resources=[f"arn:aws:kms:{adp_region}:{self.account}:key/*"],
            conditions={"StringEquals": {"kms:ViaService": f"s3.{adp_region}.amazonaws.com"}},
        ))

        # KMS — DMS table CMK via DynamoDB ViaService (C1)
        # dms-{stage}-repair-orders is encrypted with the DMS stack's CMK
        # (alias/dms-{stage}-storage).  DynamoDB calls KMS on the caller's behalf
        # for every Scan; without this statement every call returns
        # AccessDeniedException: kms:Decrypt.  The ResourceAliases condition
        # narrows to the DMS CMK alias; ViaService limits use to DynamoDB calls in
        # this region.  Pattern: guidance-for-dealer-management-system-on-aws
        # deployment/stacks/lambda_bundle.py:180.
        role.add_to_policy(iam.PolicyStatement(
            sid="DmsTableKmsDecrypt",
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

        # Glue — catalog + 7 databases + 14 tables by name in us-east-1
        glue_resources = [
            self.format_arn(
                service="glue",
                region=adp_region,
                resource="catalog",
                arn_format=ArnFormat.NO_RESOURCE_NAME,
            ),
        ]
        for db in ADP_READ_DATABASES:
            glue_resources.append(self.format_arn(
                service="glue",
                region=adp_region,
                resource="database",
                resource_name=f"adp_{stage}_{db}",
            ))
        for obj in ADP_READ_OBJECTS:
            db, tbl = obj.split(".", 1)
            glue_resources.append(self.format_arn(
                service="glue",
                region=adp_region,
                resource="table",
                resource_name=f"adp_{stage}_{db}/{tbl}",
            ))
        role.add_to_policy(iam.PolicyStatement(
            sid="GlueAdpMetadata",
            actions=["glue:GetDatabase", "glue:GetTable", "glue:GetPartitions"],
            resources=glue_resources,
        ))

        # LakeFormation — GetDataAccess (AWS requirement for LF-governed Athena queries)
        role.add_to_policy(iam.PolicyStatement(
            sid="LakeFormationGetDataAccess",
            actions=["lakeformation:GetDataAccess"],
            resources=["*"],
        ))

        # ── Lambda function ───────────────────────────────────────────────────
        fn = lambda_.Function(
            self, "SnapshotFunction",
            function_name=f"cms-{stage}-vehicle-snapshot",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="services/vehicle_snapshot/job.handler",
            role=role,
            code=lambda_.Code.from_asset(_bundle_lambda()),
            timeout=Duration.minutes(15),
            memory_size=1024,
            environment={
                "STAGE": stage,
                "ADP_STAGE": stage,
                "ADP_REGION": adp_region,
                "VEHICLES_TABLE_NAME": f"cms-{stage}-storage-vehicles",
                "SNAPSHOT_TABLE_NAME": snapshot_table.table_name,
                "SERVICE_HISTORY_TABLE_NAME": f"cms-{stage}-storage-service-history",
                "AVX_FINDINGS_TABLE_NAME": f"vsa-{stage}-avx-findings",
                "AVX_ACTIONS_TABLE_NAME": f"vsa-{stage}-avx-actions",
                "DMS_REPAIR_ORDERS_TABLE_NAME": f"dms-{stage}-repair-orders",
                "ATHENA_WORKGROUP": workgroup,
                "ATHENA_OUTPUT_LOC": _fi_naming.results_output_location(stage, self.account),
            },
        )
        fn.configure_async_invoke(retry_attempts=0)

        # ── Alarms ────────────────────────────────────────────────────────────
        operator_topic = sns.Topic.from_topic_arn(
            self, "OperatorAlarmsTopic",
            f"arn:aws:sns:{self.region}:{self.account}:cms-{stage}-simulation-alarms",
        )

        errors_alarm = cloudwatch.Alarm(
            self, "SnapshotErrorsAlarm",
            alarm_name=f"cms-{stage}-vehicle-snapshot-errors",
            alarm_description=(
                "The daily vehicle-snapshot Lambda raised an exception (a failed read "
                "or an empty managed-car set writes nothing and raises). Every screen "
                "keeps the previous complete snapshot; read the run's log line. "
                "Invoke asynchronously with {} to retry, or {\"dataThrough\": "
                "\"YYYY-MM-DD\"} to re-run for a specific date."
            ),
            metric=fn.metric_errors(period=Duration.hours(1), statistic="Sum"),
            threshold=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            evaluation_periods=1,
            datapoints_to_alarm=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        errors_alarm.add_alarm_action(cw_actions.SnsAction(operator_topic))
        errors_alarm.add_ok_action(cw_actions.SnsAction(operator_topic))

        _invocations_window = Duration.hours(25)
        invocations_alarm = cloudwatch.Alarm(
            self, "SnapshotInvocationsAlarm",
            alarm_name=f"cms-{stage}-vehicle-snapshot-invocations",
            alarm_description=(
                "Fewer than 1 vehicle-snapshot run started in the last 25 hours "
                "(the 07:30 UTC rule starts one run per day). A run that never starts "
                f"raises no error, so cms-{stage}-vehicle-snapshot-errors stays OK. "
                "Likely causes: the schedule rule is DISABLED (deploy without "
                "-c vehicle_snapshot_schedule_enabled=true), EventBridge failed to "
                "invoke the target, or the function was throttled."
            ),
            metric=cloudwatch.MathExpression(
                expression="FILL(m, 0)",
                using_metrics={
                    "m": fn.metric_invocations(period=_invocations_window, statistic="Sum"),
                },
                period=_invocations_window,
                label="Snapshot runs started (missing = 0)",
            ),
            threshold=1,
            comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
            evaluation_periods=1,
            datapoints_to_alarm=1,
            treat_missing_data=cloudwatch.TreatMissingData.BREACHING,
        )
        invocations_alarm.add_alarm_action(cw_actions.SnsAction(operator_topic))
        invocations_alarm.add_ok_action(cw_actions.SnsAction(operator_topic))

        # ── EventBridge schedule: cron(30 7 * * ? *) — 07:30 UTC daily ───────
        rule = events.Rule(
            self, "SnapshotScheduleRule",
            description="Daily vehicle-snapshot at 07:30 UTC (task 4.1)",
            schedule=events.Schedule.cron(minute="30", hour="7"),
            enabled=schedule_enabled,
        )
        rule.add_target(events_targets.LambdaFunction(
            fn, retry_attempts=0,
            event=events.RuleTargetInput.from_object({}),
        ))

        # ── CfnOutput ─────────────────────────────────────────────────────────
        # S4: ADP's cms_vehicle_snapshot_grants_stack reads this as cmsSnapshotRoleArn.
        cdk.CfnOutput(
            self, "SnapshotRoleArn",
            value=role.role_arn,
            description=(
                f"ARN of the cms-{stage}-vehicle-snapshot execution role "
                "(ADP cmsSnapshotRoleArn input)"
            ),
        )


# ---------------------------------------------------------------------------
# Module-level gate helper (W6)
# ---------------------------------------------------------------------------

def add_vehicle_snapshot_stack(
    app: "cdk.App",
    stack_prefix: str,
    stage: str,
    env: "cdk.Environment",
) -> "VehicleSnapshotStack | None":
    """Create and return a VehicleSnapshotStack when context vehicle_snapshot
    is true/\"true\"/\"1\"; return None otherwise.

    Called from deployment/app.py at module level.  Keeping the context check
    here (not in app.py) means mutations that rename or remove the key are
    caught by TestAppContextGateFunction, not by an app.py if-block the test
    would have to replicate.
    """
    if app.node.try_get_context("vehicle_snapshot") not in (True, "true", "1"):
        return None
    return VehicleSnapshotStack(
        app,
        f"{stack_prefix}-vehicle-snapshot",
        stage=stage,
        env=env,
        description="Guidance for Connected Mobility (SO9618) - Vehicle Snapshot",
    )
