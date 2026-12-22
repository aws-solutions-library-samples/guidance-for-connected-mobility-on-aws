"""Managed-fleet history top-up stack — task 5.6 (CMS ↔ ADP convergence stage 2).

Deploys a once-daily scheduled Lambda (05:00 UTC) that runs
``backfill_managed_fleet_history.py --mode topup`` for all four demo fleets.

The schedule rule is created DISABLED by default; set CDK context
``managed_history_topup_schedule_enabled=true`` to enable it. An alarm on the
function's ``Errors`` (one in an hour) sends to the CMS operator topic
``cms-{stage}-simulation-alarms`` whatever the schedule's state, and so does
an alarm on its ``Invocations`` (fewer than one run per fleet in 25 hours), for
runs that never start.

The stack is only instantiated when app.py receives context
``managed_history_topup=true``.

Spec: ``.kiro/specs/2026-10-04-cms-adp-convergence-stage2/`` task 5.6.
Handler: ``deployment/scripts/managed_history_topup_handler.py`` (synth fails if
         it is missing; no stub is ever bundled).
"""
from __future__ import annotations

import shutil
import subprocess
import sys
from pathlib import Path

import aws_cdk as cdk
from aws_cdk import (
    ArnFormat,
    Duration,
    Stack,
    aws_cloudwatch as cloudwatch,
    aws_cloudwatch_actions as cw_actions,
    aws_events as events,
    aws_events_targets as events_targets,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_sns as sns,
)
from constructs import Construct

# ---------------------------------------------------------------------------
# Path constants (resolved relative to this file so the stack can be imported
# from any working directory).
# ---------------------------------------------------------------------------

_THIS = Path(__file__).resolve()
_DEPLOYMENT = _THIS.parent.parent                # deployment/
_SCRIPTS = _DEPLOYMENT / "scripts"               # deployment/scripts/
_CONFIG = _DEPLOYMENT / "config"                 # deployment/config/
_SIM = _DEPLOYMENT.parent / "services" / "simulation"  # services/simulation/
_BUILD = _THIS.parent / ".build" / "managed_history_topup"  # deployment/stacks/.build/…

# Exact-pinned PyYAML — needed to load duty_cycle.yaml inside the Lambda.
_PYYAML_PIN = "PyYAML==6.0.3"
# Exact-pinned tzdata (pure Python): zoneinfo falls back to it when the runtime
# has no system tz database, so the location zones resolve in Lambda and the
# backfill's fail-closed zone check (review cycle 1 W7) does not trip there.
_TZDATA_PIN = "tzdata==2026.4"

# Four demo fleet slugs (duty-cycle keys); rental last, so a manual all-fleets
# run cannot let the largest fleet starve the others (review cycle 1 W1).
_DEMO_FLEETS = (
    "demo-lastmile-delivery",
    "demo-field-service",
    "demo-city-public",
    "demo-rental-carshare",
)

# Memory for the top-up Lambda (review cycle 1 W1): 128 MB is about 1/14 of a
# vCPU; 1,024 MB gives the planner and the DynamoDB client CPU to finish a
# fleet well inside the 15-minute limit.
_MEMORY_MB = 1024

# Where ADP's fleet_bookings product keeps booking_requests in its lake bucket
# (stage E handler_bookings.py: curated/fleet_bookings/<table>/). Only this
# table's prefix is readable: never the product's other tables, and never
# restricted/fleet_bookings/ (the demand model's answer key).
_BOOKING_REQUESTS_PREFIX = "curated/fleet_bookings/booking_requests"

# Days a top-up run looks back from its run date. Must equal
# backfill_managed_fleet_history.TOPUP_MAX_CATCHUP_DAYS (pinned by a test); the
# Errors alarm's description quotes it, and the operator acts on that text.
_CATCHUP_DAYS = 7

# Window of the invocations alarm: one day plus the 15-minute run, rounded up to
# an hour. A window of exactly 24 h ends at 05:00 the moment the next batch is
# due, so yesterday's runs could leave it a minute before today's arrive (a daily
# ALARM/OK pair). Over one day, CloudWatch evaluates it hourly on data up to the
# top of the hour, at a minute of its own, so a missed 05:00 run alarms 2 to 3 hours
# later (between 07:00 and 08:00).
_INVOCATIONS_WINDOW = Duration.hours(25)


# ---------------------------------------------------------------------------
# Synth-time Lambda bundler (mirrors commands_stack._bundle_commands_lambda)
# ---------------------------------------------------------------------------

def _bundle_lambda() -> str:
    """Stage the top-up Lambda asset into .build/ and return its path.

    The asset mirrors the repo layout (``deployment/scripts``,
    ``deployment/config/duty_cycle.yaml``, ``deployment/stacks/_fleet_intelligence_naming.py``,
    ``services/simulation/``), because the backfill script finds the duty-cycle
    table, the naming module and the injector by paths relative to itself.
    PyYAML is installed for the Lambda's platform (Linux, CPython 3.12), never
    this machine's. The handler must exist: no stub is ever shipped.
    """
    dst = _BUILD
    if dst.exists():
        shutil.rmtree(dst)
    dst.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        [sys.executable, "-m", "pip", "install", _PYYAML_PIN, _TZDATA_PIN, "-t", str(dst), "-q",
         "--platform", "manylinux2014_x86_64", "--python-version", "3.12",
         "--implementation", "cp", "--only-binary=:all:", "--no-deps", "--no-compile"],
        check=True,
    )
    handler_src = _SCRIPTS / "managed_history_topup_handler.py"
    if not handler_src.is_file():
        raise FileNotFoundError(f"top-up handler missing: {handler_src}")
    scripts = dst / "deployment" / "scripts"
    scripts.mkdir(parents=True)
    for name in ("managed_history_topup_handler.py", "backfill_managed_fleet_history.py",
                 "trip_units.py"):
        shutil.copy2(_SCRIPTS / name, scripts / name)
    shutil.copytree(_SCRIPTS / "_lib", scripts / "_lib",
                    ignore=shutil.ignore_patterns("__pycache__", "*.pyc", ".pytest_cache"))
    (dst / "deployment" / "config").mkdir()
    shutil.copy2(_CONFIG / "duty_cycle.yaml", dst / "deployment" / "config" / "duty_cycle.yaml")
    (dst / "deployment" / "stacks").mkdir()
    shutil.copy2(_THIS.parent / "_fleet_intelligence_naming.py",
                 dst / "deployment" / "stacks" / "_fleet_intelligence_naming.py")
    sim = dst / "services" / "simulation"
    sim.mkdir(parents=True)
    for fname in ("enhanced_historical_data_injector.py", "event_catalog_loader.py"):
        shutil.copy2(_SIM / fname, sim / fname)
    # The injector reads its VSS 6.1 unit factors from scenarios/ next to itself at import
    # (issue 2026-12-17-history-topup-writes-pre-vss-units); without it every run fails.
    (sim / "scenarios").mkdir()
    shutil.copy2(_SIM / "scenarios" / "conversions-6.1.json", sim / "scenarios" / "conversions-6.1.json")
    return str(dst)


# ---------------------------------------------------------------------------
# Stack
# ---------------------------------------------------------------------------

# Import naming helpers (available on sys.path when the stack is imported from
# deployment/ or from tests via the sys.path manipulation in the test file).
try:
    import stacks._fleet_intelligence_naming as _fi_naming  # noqa: PLC0415
except ImportError:  # fallback when stacks/ is directly on sys.path
    import _fleet_intelligence_naming as _fi_naming  # type: ignore[no-redef]


class ManagedHistoryTopupStack(Stack):
    """Daily Lambda that tops up managed-fleet trip history (task 5.6).

    Context keys consumed:
      ``managed_history_topup_library_bucket`` (required) — S3 bucket holding
          the route library artefact.
      ``managed_history_topup_library_key``    (required) — S3 key of the
          ``route_library.json.gz`` object.
      ``managed_history_topup_library_digest`` (optional) — sha256 hex digest
          passed to ``load()``.
      ``managed_history_topup_schedule_enabled`` (optional, default false) —
          set to ``"true"`` to enable the EventBridge cron rule.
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
        library_bucket: str = self.node.try_get_context(
            "managed_history_topup_library_bucket"
        )
        library_key: str = self.node.try_get_context(
            "managed_history_topup_library_key"
        )
        if not library_bucket or not library_key:
            raise ValueError(
                "CDK context keys 'managed_history_topup_library_bucket' and "
                "'managed_history_topup_library_key' are required when "
                "managed_history_topup=true."
            )
        library_digest: str = (
            self.node.try_get_context("managed_history_topup_library_digest") or ""
        )
        schedule_enabled: bool = self.node.try_get_context(
            "managed_history_topup_schedule_enabled"
        ) in (True, "true", "1")

        # ── Resource-name helpers ─────────────────────────────────────────────
        storage_prefix = f"cms-{stage}-storage"
        adp_region = _fi_naming.ADP_REGION            # "us-east-1"
        adp_db = f"adp_{stage}_fleet_rebalance"
        workgroup = _fi_naming.workgroup_name(stage)
        results_bucket = _fi_naming.results_bucket_name(stage, self.account)
        results_prefix = _fi_naming.RESULTS_PREFIX

        def _ddb(table_suffix: str, index: str | None = None) -> str:
            """DynamoDB table (or GSI) ARN in the stack's primary region."""
            name = f"{storage_prefix}-{table_suffix}"
            if index:
                name = f"{name}/index/{index}"
            return self.format_arn(service="dynamodb", resource="table", resource_name=name)

        # ── IAM role ─────────────────────────────────────────────────────────
        role = iam.Role(
            self, "TopupLambdaRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AWSLambdaBasicExecutionRole"
                )
            ],
        )

        # DynamoDB — Query: fleet-enrollment, fleet-locations, record-coverage,
        # trips vehicleId-startTime-index (plan reads per vehicle).
        role.add_to_policy(iam.PolicyStatement(
            sid="DDBQueryFleetData",
            actions=["dynamodb:Query"],
            resources=[
                _ddb("fleet-enrollment"),
                _ddb("fleet-locations"),
                _ddb("record-coverage"),
                _ddb("trips", "vehicleId-startTime-index"),
                # Review cycle 4: the vehicle's existing events (skip, heal, orphans).
                _ddb("safety-events", "vehicleId-timestamp-index"),
            ],
        ))

        # DynamoDB — BatchGetItem: vehicles (hydrate vehicle rows from enrollment).
        role.add_to_policy(iam.PolicyStatement(
            sid="DDBBatchGetVehicles",
            actions=["dynamodb:BatchGetItem"],
            resources=[_ddb("vehicles")],
        ))

        # DynamoDB — BatchGetItem: trips base table, the strongly consistent
        # count-back by tripId (review cycle 1 W1; the index is eventually consistent).
        role.add_to_policy(iam.PolicyStatement(
            sid="DDBCountBackTrips",
            actions=["dynamodb:BatchGetItem"],
            resources=[_ddb("trips")],
        ))

        # DynamoDB — Scan: drivers (one projected scan per run for assignedVehicleId).
        role.add_to_policy(iam.PolicyStatement(
            sid="DDBScanDrivers",
            actions=["dynamodb:Scan"],
            resources=[_ddb("drivers")],
        ))

        # DynamoDB — BatchWriteItem: trips and safety-events.
        role.add_to_policy(iam.PolicyStatement(
            sid="DDBBatchWriteTripsEvents",
            actions=["dynamodb:BatchWriteItem"],
            resources=[_ddb("trips"), _ddb("safety-events")],
        ))

        # DynamoDB — PutItem/UpdateItem/DeleteItem: record-coverage
        # (coverage puts, extend-interval updates, rollback deletes).
        role.add_to_policy(iam.PolicyStatement(
            sid="DDBWriteCoverage",
            actions=["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:DeleteItem"],
            resources=[_ddb("record-coverage")],
        ))

        # DynamoDB — UpdateItem: vehicles restricted to position attributes only.
        # The ConditionExpression checks attribute_exists(vehicleId) AND
        # (attribute_not_exists(lastSeenAt) OR lastSeenAt < :ts) — the ForAllValues
        # condition here limits which attributes the caller may write.
        role.add_to_policy(iam.PolicyStatement(
            sid="DDBUpdateVehiclePosition",
            actions=["dynamodb:UpdateItem"],
            resources=[_ddb("vehicles")],
            conditions={
                "ForAllValues:StringEquals": {
                    "dynamodb:Attributes": [
                        "vehicleId",
                        "lastLatitude",
                        "lastLongitude",
                        "lastSeenAt",
                        "lastTripId",
                    ]
                }
            },
        ))

        # Athena — execute queries on the Fleet Intelligence workgroup (us-east-1).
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

        # S3 — Athena results: put and get under the FI results prefix only.
        role.add_to_policy(iam.PolicyStatement(
            sid="AthenaResultsS3Access",
            actions=["s3:PutObject", "s3:GetObject"],
            resources=[f"arn:aws:s3:::{results_bucket}/{results_prefix}*"],
        ))
        # Review cycle 1 W2: the live-proven FleetIntelligenceRole (ui_stack.py)
        # needed the bucket-level calls Athena makes on its results location too.
        # Listing is limited to this job's results prefix.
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

        # S3 + KMS — read booking_requests' files in ADP's lake (review cycle 1 W2).
        # Athena reads the table's objects with the caller's credentials unless
        # Lake Formation vends them; the FI role needed all four of these for the
        # same lake ("KMS AccessDenied after every unit test has passed"). Only
        # booking_requests' prefix: not fleet_bookings' other tables, not
        # restricted/ (the demand model's answer key), not the rest of the lake.
        lake_bucket = _fi_naming.adp_lake_bucket_name(stage, self.account)
        role.add_to_policy(iam.PolicyStatement(
            sid="BookingRequestsS3Read",
            actions=["s3:GetObject"],
            resources=[f"arn:aws:s3:::{lake_bucket}/{_BOOKING_REQUESTS_PREFIX}/*"],
        ))
        role.add_to_policy(iam.PolicyStatement(
            sid="BookingRequestsS3List",
            actions=["s3:ListBucket"],
            resources=[f"arn:aws:s3:::{lake_bucket}"],
            conditions={"StringLike": {"s3:prefix": [
                _BOOKING_REQUESTS_PREFIX, f"{_BOOKING_REQUESTS_PREFIX}/*"]}},
        ))
        # Unconditioned on purpose: s3:prefix is set only on List calls, so a
        # conditioned GetBucketLocation never matches (as in ui_stack.py).
        role.add_to_policy(iam.PolicyStatement(
            sid="AdpLakeBucketLocation",
            actions=["s3:GetBucketLocation"],
            resources=[f"arn:aws:s3:::{lake_bucket}"],
        ))
        # ADP's lake is SSE-KMS: decrypt only through S3 in ADP's Region.
        role.add_to_policy(iam.PolicyStatement(
            sid="AdpLakeKmsDecrypt",
            actions=["kms:Decrypt", "kms:DescribeKey"],
            resources=[f"arn:aws:kms:{adp_region}:{self.account}:key/*"],
            conditions={"StringEquals": {"kms:ViaService": f"s3.{adp_region}.amazonaws.com"}},
        ))

        # S3 — Route library: get the single library object.
        role.add_to_policy(iam.PolicyStatement(
            sid="LibraryS3GetObject",
            actions=["s3:GetObject"],
            resources=[f"arn:aws:s3:::{library_bucket}/{library_key}"],
        ))

        # Glue — metadata for ADP fleet_rebalance / booking_requests only.
        # Scoped to catalog + the one database + the one table: nothing wider.
        role.add_to_policy(iam.PolicyStatement(
            sid="GlueFleetRebalanceRead",
            actions=["glue:GetDatabase", "glue:GetTable", "glue:GetPartitions"],
            resources=[
                self.format_arn(
                    service="glue",
                    region=adp_region,
                    resource="catalog",
                    arn_format=ArnFormat.NO_RESOURCE_NAME,
                ),
                self.format_arn(
                    service="glue",
                    region=adp_region,
                    resource="database",
                    resource_name=adp_db,
                ),
                self.format_arn(
                    service="glue",
                    region=adp_region,
                    resource="table",
                    resource_name=f"{adp_db}/booking_requests",
                ),
            ],
        ))

        # LakeFormation — GetDataAccess must be * (AWS requirement for LF-governed
        # Athena queries; not a DynamoDB/Glue/S3 statement so the no-wildcard rule
        # from the spec's test requirements does not apply).
        role.add_to_policy(iam.PolicyStatement(
            sid="LakeFormationGetDataAccess",
            actions=["lakeformation:GetDataAccess"],
            resources=["*"],
        ))

        # ── Lambda function ───────────────────────────────────────────────────
        fn = lambda_.Function(
            self, "TopupFunction",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="deployment/scripts/managed_history_topup_handler.handler",
            role=role,
            code=lambda_.Code.from_asset(_bundle_lambda()),
            timeout=Duration.minutes(15),
            memory_size=_MEMORY_MB,
            description=(
                f"Tops up managed-fleet trip history for stage={stage} "
                f"(task 5.6, ADP convergence stage 2)"
            ),
            environment={
                "STAGE": stage,
                "ACCOUNT_ID": self.account,
                "FLEETS": ",".join(_DEMO_FLEETS),
                "ROUTE_LIBRARY_BUCKET": library_bucket,
                "ROUTE_LIBRARY_KEY": library_key,
                "ROUTE_LIBRARY_DIGEST": library_digest,
                "REGION": self.region,
            },
        )
        # No async retries: a failed run is retried by tomorrow's scheduled event.
        fn.configure_async_invoke(retry_attempts=0)

        # ── Errors alarm (prompt 56) ─────────────────────────────────────────
        # Nobody waits on the 05:00 run, so a failure must reach a person. The
        # handler raises TopupFailed on a refused fleet, a failed vehicle or a
        # time stop, and a 15-minute timeout is an error too, so Errors counts
        # every failed run. One error in an hour alarms (as the FWE host
        # refresh's alarm, simulation_stack.py). Not gated on the schedule flag:
        # hand invocations are watched too. Sent by name to the CMS operator
        # topic, which has a confirmed email subscriber and delivers CloudWatch
        # alarms (storage_stack.py explains why that topic).
        # Errors stays 0 for a run that never starts; the invocations alarm
        # below covers that. Still not covered: a run that returns normally
        # having written nothing.
        errors_alarm = cloudwatch.Alarm(
            self, "TopupErrorsAlarm",
            alarm_name=f"cms-{stage}-managed-history-topup-errors",
            alarm_description=(
                "The daily managed-fleet history top-up failed for at least one fleet "
                "(refused fleet, failed vehicle, time stop, timeout or error). Read the "
                "managedHistoryTopup report line in the function's logs, or the traceback "
                "or 'Task timed out' line if there is none. Each run retries the "
                f"{_CATCHUP_DAYS} days before its run date, so the scheduled runs heal a "
                f"missed day for {_CATCHUP_DAYS - 1} more days. After that, or to heal it "
                "sooner, invoke asynchronously with "
                '{"fleet": "<slug>", "runDate": "YYYY-MM-DD"}, where runDate is 1 to '
                f"{_CATCHUP_DAYS} days after the missed day (the failed run's date works). "
                "OK only means an hour passed with no new error, not that the day was written."
            ),
            metric=fn.metric_errors(period=Duration.hours(1), statistic="Sum"),
            threshold=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            evaluation_periods=1,
            datapoints_to_alarm=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        operator_topic = sns.Topic.from_topic_arn(
            self, "OperatorAlarmsTopic",
            f"arn:aws:sns:{self.region}:{self.account}:cms-{stage}-simulation-alarms",
        )
        errors_alarm.add_alarm_action(cw_actions.SnsAction(operator_topic))
        errors_alarm.add_ok_action(cw_actions.SnsAction(operator_topic))

        # ── EventBridge rule: cron(0 5 * * ? *) — 05:00 UTC daily ────────────
        # Created DISABLED by default; enable via context
        # managed_history_topup_schedule_enabled=true once the route library
        # artefact has been built (task 5.1) and the ADP LF grant is live (5.6
        # ADP hand-off).
        rule = events.Rule(
            self, "TopupScheduleRule",
            description=(
                "Daily managed-fleet history top-up at 05:00 UTC (task 5.6)"
            ),
            schedule=events.Schedule.cron(minute="0", hour="5"),
            enabled=schedule_enabled,
        )
        # One target per fleet, each invocation with {"fleet": <slug>} (review
        # cycle 1 W1): each fleet runs in its own invocation with its own
        # 15-minute budget, so the rental fleet cannot starve the depot fleets.
        for fleet in _DEMO_FLEETS:
            rule.add_target(events_targets.LambdaFunction(
                fn, retry_attempts=0,
                event=events.RuleTargetInput.from_object({"fleet": fleet})))

        # ── Invocations alarm (backlog row "Top-up alarm follow-ons") ────────
        # A run that never starts writes no error: the rule left DISABLED by a
        # deploy without the schedule flag, EventBridge failing to invoke a
        # target, or an async event dropped after throttling. The rule starts one
        # run per fleet a day, so fewer than that in the window alarms. FILL(m, 0)
        # with missing data breaching: a plain metric ignores the gap once the
        # last run's datapoint is in the evaluated range. Not gated on the
        # schedule flag: a schedule left off is what this reports.
        invocations_alarm = cloudwatch.Alarm(
            self, "TopupInvocationsAlarm",
            alarm_name=f"cms-{stage}-managed-history-topup-invocations",
            alarm_description=cdk.Fn.join("", [
                f"Fewer than {len(_DEMO_FLEETS)} daily managed-fleet history top-up runs "
                "started in the last 25 hours (the 05:00 UTC rule starts one per demo "
                "fleet). Runs that never start raise no error, so "
                f"cms-{stage}-managed-history-topup-errors stays OK. Likely causes: the "
                "schedule rule ",
                rule.rule_name,
                " is DISABLED (a deploy without -c "
                "managed_history_topup_schedule_enabled=true), EventBridge failed to "
                "invoke a target (the rule's FailedInvocations metric), or the function "
                "was throttled. Check: aws events describe-rule --name ",
                rule.rule_name,
                f" --region {self.region}. It fires 2 to 3 hours after a missed 05:00 run and "
                "stays in ALARM while the schedule is off. Hand invocations count too: fix the "
                "rule first, then heal missed days as the errors alarm's description says.",
            ]),
            metric=cloudwatch.MathExpression(
                expression="FILL(m, 0)",
                using_metrics={
                    # CDK writes the expression's period onto this metric.
                    "m": fn.metric_invocations(period=_INVOCATIONS_WINDOW, statistic="Sum"),
                },
                period=_INVOCATIONS_WINDOW,
                label="Top-up runs started (missing = 0)",
            ),
            threshold=len(_DEMO_FLEETS),
            comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
            evaluation_periods=1,
            datapoints_to_alarm=1,
            treat_missing_data=cloudwatch.TreatMissingData.BREACHING,
        )
        invocations_alarm.add_alarm_action(cw_actions.SnsAction(operator_topic))
        invocations_alarm.add_ok_action(cw_actions.SnsAction(operator_topic))
