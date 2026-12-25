"""
Commands Stack - Remote vehicle commands via IoT Core MQTT.

Architecture:
  UI -> API Gateway -> commands_lambda -> IoT Core publish -> vehicle
  Vehicle -> IoT Core response topic -> IoT Rule -> command_response_handler -> DDB update

SOVD extension (spec 2026-09-01-cms-remote-diagnostics-sovd):
  - commands_lambda gains _send_sovd_command() for read_dtcs / clear_dtcs
  - New IoT rule routes cms/commands/things/+/executions/+/sovd/response to
    the existing command_response_handler Lambda
  - New S3 bucket for oversized SOVD payloads (> 80 KB inline threshold)
  - _lib.fleet_membership overlaid at bundle-time (same pattern as SimulationStack)
"""
import json
import os
import shutil
from aws_cdk import (
    Aspects, Annotations, Fn, Stack, Duration, RemovalPolicy, CfnOutput,
    aws_cloudwatch as cloudwatch,
    aws_cloudwatch_actions as cw_actions,
    aws_cognito as cognito,
    aws_dynamodb as dynamodb,
    aws_iam as iam,
    aws_lambda as lambda_,
    aws_apigateway as apigateway,
    aws_iot as iot,
    aws_kms as kms,
    aws_logs as logs,
    aws_s3 as s3,
    aws_sns as sns,
    aws_ssm as ssm,
)
from constructs import Construct

# Import the retain aspect — wired at stack level so synth fails if the new
# SOVD bucket is misconfigured (same pattern as storage_stack and ui_stack in app.py).
import sys
_ASPECTS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
if _ASPECTS_DIR not in sys.path:
    sys.path.insert(0, _ASPECTS_DIR)
from aspects.bucket_retain_aspect import BucketRetainAspect
# OTA pure constant only; no OtaStack reference (spec 2026-12-10-sdv-ota-v1a).
from stacks.ota_stack import OFFER_TOPIC_RESOURCE
from stacks import _platform_keys

# ── Commands Lambda asset bundling ────────────────────────────────────────────
# The commands Lambda lives in `services/commands/` but depends on
# `_lib/fleet_membership.py` from the connector package (spec § Design § 6).
# A naive `Code.from_asset("../../services/commands")` would miss `_lib/`,
# causing a cold-start `ModuleNotFoundError`.
#
# This mirrors `_bundle_sim_lambda()` in simulation_stack.py (commit 6bd5b1ef).
# Source-of-truth for `_lib/` remains the connector location — do NOT copy
# `_lib/` into `services/commands/` directly.
_COMMANDS_LAMBDA_SRC_DIR = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "..", "services", "commands",
))
_CONNECTOR_LIB_SRC_DIR = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "..", "services", "connectors", "oem1", "_lib",
))
# Source-of-truth for _shared/ is services/_shared/ — do NOT copy files out of it.
# See services/_shared/__init__.py for the packaging rationale (F28 root cause).
_SHARED_SRC_DIR = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "..", "services", "_shared",
))
_COMMANDS_LAMBDA_BUILD_DIR = os.path.join(
    os.path.dirname(__file__), ".build", "commands_lambda",
)


def _bundle_commands_lambda() -> str:
    """Stage the commands Lambda asset with the shared ``_lib/`` and ``_shared/`` overlays.

    Copies ``services/commands/`` into the build dir, installs dependencies
    from ``requirements.txt``, overlays ``services/connectors/oem1/_lib/``
    at ``_lib/``, and overlays ``services/_shared/`` at ``_shared/``.
    Re-stages on every synth so source edits are picked up.
    Returns the absolute path to the staged asset directory.

    Raises ``FileNotFoundError`` if either overlay source directory is missing.

    Source-of-truth discipline (F28 lesson):
    - ``_lib/``    → services/connectors/oem1/_lib/ — do NOT copy into services/commands/
    - ``_shared/`` → services/_shared/              — do NOT copy into services/commands/
    A duplicated safety table (e.g. routine_catalog.py) is the drift that caused F27.
    An import that works locally proves nothing about what ships; assert presence at synth.
    """
    if not os.path.isdir(_CONNECTOR_LIB_SRC_DIR):
        raise FileNotFoundError(
            f"Commands Lambda _lib source dir not found: {_CONNECTOR_LIB_SRC_DIR}. "
            "The connector _lib is source-of-truth; do NOT copy it into services/commands/."
        )
    if not os.path.isdir(_SHARED_SRC_DIR):
        raise FileNotFoundError(
            f"Commands Lambda _shared source dir not found: {_SHARED_SRC_DIR}. "
            "services/_shared/ is source-of-truth; do NOT copy modules out of it."
        )
    dst = _COMMANDS_LAMBDA_BUILD_DIR
    if os.path.isdir(dst):
        shutil.rmtree(dst)
    os.makedirs(dst, exist_ok=True)

    # Copy .py files from services/commands/ into the build dir
    for f in os.listdir(_COMMANDS_LAMBDA_SRC_DIR):
        if f.endswith('.py'):
            shutil.copy2(os.path.join(_COMMANDS_LAMBDA_SRC_DIR, f), dst)

    # Copy fwe_agent.json — runtime feature-flag settings read by commands_lambda
    # (upload_on_request / store_and_forward gates). The bundle copies only .py files
    # above; JSON files must be listed explicitly. Fail-closed: the Lambda refuses
    # request_stored_data_upload when the file is absent.
    _fwe_agent_src = os.path.join(_COMMANDS_LAMBDA_SRC_DIR, 'fwe_agent.json')
    if not os.path.isfile(_fwe_agent_src):
        raise FileNotFoundError(
            f"fwe_agent.json not found at {_fwe_agent_src}. "
            "The commands Lambda needs this file to gate upload_on_request."
        )
    shutil.copy2(_fwe_agent_src, dst)

    # Install Python dependencies into the build dir
    import subprocess
    requirements_path = os.path.join(_COMMANDS_LAMBDA_SRC_DIR, 'requirements.txt')
    if os.path.isfile(requirements_path):
        subprocess.run(
            [sys.executable, '-m', 'pip', 'install', '-r', requirements_path,
             '-t', dst, '-q', '--upgrade', '--no-compile'],
            check=True,
        )

    # Overlay _lib/ from the connector package (idempotent — dirs_exist_ok=True)
    shutil.copytree(
        _CONNECTOR_LIB_SRC_DIR,
        os.path.join(dst, "_lib"),
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "tests", "*.pyc", ".pytest_cache"),
    )

    # Overlay _shared/ from services/_shared/ — source-of-truth for runtime modules
    # shared across more than one deployment unit (F28: routine_catalog must ship in
    # the Lambda bundle, not only in deployment/scripts/).
    # imported as `_shared.routine_catalog` in commands_lambda.py (F2.2).
    shutil.copytree(
        _SHARED_SRC_DIR,
        os.path.join(dst, "_shared"),
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns("__pycache__", "tests", "*.pyc", ".pytest_cache"),
    )

    return os.path.abspath(dst)


class CommandsStack(Stack):

    def __init__(self, scope: Construct, construct_id: str, **kwargs) -> None:
        super().__init__(scope, construct_id, **kwargs)

        stage = os.environ.get('DEPLOYMENT_STAGE', 'dev')
        prefix = f'cms-{stage}'

        # Load LKS settings for the commands Lambda (T3.3b).
        # Keeps the env var value and the lks.json source in sync at synth time.
        _lks_config_path = os.path.join(
            os.path.dirname(__file__), "..", "config", "lks.json"
        )
        with open(_lks_config_path) as _f:
            _lks_settings_json = json.dumps(json.load(_f)["settings"])

        # Stage the Lambda asset with the _lib overlay
        commands_asset_path = _bundle_commands_lambda()

        # ── Commands API Lambda ──────────────────────────────────────
        commands_lambda = lambda_.Function(self, 'CommandsApi',
            function_name=f'{prefix}-commands-api',
            # The LogRetention custom resource creates /aws/lambda/<name> when it is missing
            # (fresh deploy) and adopts it when it exists, so the rate-limiter MetricFilter
            # below has a group to attach to on a first deploy. INFINITE keeps today's
            # never-expire retention: no existing log is deleted.
            log_retention=logs.RetentionDays.INFINITE,
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler='commands_lambda.handler',
            code=lambda_.Code.from_asset(commands_asset_path),
            timeout=Duration.seconds(15),
            memory_size=256,
            environment={
                'DEPLOYMENT_STAGE': stage,
                'COMMANDS_TABLE': f'{prefix}-storage-commands',
                'SIGNAL_CATALOG_TABLE': f'{prefix}-signal-catalog',
                'GEOFENCES_TABLE': f'{prefix}-storage-geofences',
                # Geofence schema 2 writes read the rule catalog row per rule type
                # (spec 2026-12-12-geofencing D3/D11, _fence_rule_bounds).
                'CRITICAL_EVENT_RULES_TABLE': f'{prefix}-critical-event-rules',
                # SOVD env vars (spec § Design § 6 + § Interfaces)
                'SOVD_RESPONSES_BUCKET': f'{prefix}-storage-sovd-responses-{self.region}-{self.account}',
                'FLEET_ENROLLMENT_TABLE_NAME': f'{prefix}-storage-fleet-enrollment',
                'FLEETS_TABLE_NAME': f'{prefix}-storage-fleets',
                'DTC_HISTORY_TABLE': f'{prefix}-storage-dtc-history',
                # DMS technician authz (T2.2 / spec 2026-09-10-cms-dms-sovd-diagnostic-sessions-v1.5):
                # _check_technician_ro_access queries vin-index on this table to establish
                # physical presence for dms-technician callers.  The table is owned by
                # DMS (dms-{stage}-repair-orders) but lives in the same AWS account.
                'DMS_REPAIR_ORDERS_TABLE': f'dms-{stage}-repair-orders',
                # Driver-self remote commands: the assigned-vehicle lookup reads this
                # table per request (issue 2026-09-26-ios-controls-403-driver-self-commands-api).
                'DRIVERS_TABLE': f'{prefix}-storage-drivers',
                # T3.5: decoder manifest build pointer (D6, spec § D6)
                'DECODER_MANIFEST_TABLE': f'{prefix}-decoder-manifest',
                # T3.4: model-manifest table name (commands Lambda reads model entries
                # via VehicleModelLoader-compatible Scan to resolve decoder manifest
                # for MODEL_MANIFEST_TABLE_NAME lookup).
                'MODEL_MANIFEST_TABLE_NAME': f'{prefix}-model-manifest',
                # T3.3b: LKS state-template commands (spec 2026-12-01-fwe-last-known-state § D7).
                # Both tables must be named so the Lambda can look up template DEFs and
                # the car's sync/status items without synthesising a name at runtime.
                'STATE_TEMPLATES_TABLE': f'{prefix}-state-templates',
                'LKS_VEHICLE_STATE_TABLE': f'{prefix}-lks-vehicle-state',
                # Settings from lks.json: watchMaxSeconds, checkinStaleSeconds,
                # commandTimeoutMs.  Passed as a JSON blob so a config change is a
                # deploy rather than a code change.
                'LKS_SETTINGS_JSON': _lks_settings_json,
                # Rate-limit table (per-caller and per-vehicle fixed-window counters).
                'COMMAND_RATE_LIMIT_TABLE': f'{prefix}-command-rate-limit',
            })

        # ── CommandRateLimit DynamoDB table ──────────────────────────────────
        # Fixed-window per-caller and per-car counters.  RemovalPolicy.DESTROY is
        # intentional: counters are ephemeral (60-s windows); no data must be
        # preserved on stack destroy.  TTL attribute 'expiresAt' lets DDB clean up
        # expired counter rows automatically.
        rate_limit_table = dynamodb.Table(
            self, 'CommandRateLimit',
            table_name=f'{prefix}-command-rate-limit',
            partition_key=dynamodb.Attribute(
                name='pk', type=dynamodb.AttributeType.STRING
            ),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            time_to_live_attribute='expiresAt',
            removal_policy=RemovalPolicy.DESTROY,
        )
        # The grant and the env var name the table by a literal string, so nothing orders the
        # table before the function; without this, the first deploy could run the new code
        # before the table exists, and every POST would 503 (fail closed) until it does.
        commands_lambda.node.add_dependency(rate_limit_table)
        # Grant the commands Lambda ONLY UpdateItem — counters are updated with ADD.
        # No wildcard: exact table ARN, no index.  Literal ARN so the IAM guard test
        # can assert the resource as a string (not a Fn::GetAtt token).
        commands_lambda.add_to_role_policy(iam.PolicyStatement(
            sid='CommandRateLimitUpdateItem',
            actions=['dynamodb:UpdateItem'],
            resources=[f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-command-rate-limit'],
        ))

        # IoT publish + DDB access
        commands_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=['iot:Publish'], resources=['*']))
        # OTA (spec 2026-12-10-sdv-ota-v1a, S12): only OtaStack's sync role publishes offers. This
        # Lambda publishes command topics, never .../ota/offer, so an unconditioned Deny removes
        # exactly the offer topic from the wildcard above (D26 C1.3).
        commands_lambda.add_to_role_policy(iam.PolicyStatement(
            sid='DenyOtaOfferPublish',
            effect=iam.Effect.DENY,
            actions=['iot:Publish'],
            resources=[f'arn:aws:iot:{self.region}:{self.account}:{OFFER_TOPIC_RESOURCE}']))
        # FG7.2 (security-review Cycle 1 Warning 2): the previous single statement listed
        # actions=['PutItem','GetItem','Query','Scan'] × all six tables, which silently
        # granted PutItem on storage-vehicles via the cross-product.  The vehicles table
        # is used only for GetItem VIN and fuelType lookups; it must not be writable by
        # the API Lambda.  Split into two separate statements:
        #   (a) PutItem + read actions on tables that actually need writes
        #   (b) GetItem-only on storage-vehicles
        #
        # This is mutation-tested by TestCommandsApiLambdaVehiclesReadOnly:
        # re-adding storage-vehicles to this statement fails the no-PutItem-on-vehicles
        # assertion.  The positive check (GetItem on vehicles exists) is in the separate
        # statement below.
        commands_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:PutItem', 'dynamodb:GetItem', 'dynamodb:Query', 'dynamodb:Scan'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-commands',
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-commands/index/*',
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-signal-catalog',
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-geofences',
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-geofences/index/*',
                # storage-vehicles is intentionally absent from this PutItem statement.
                # See the read-only statement below (FG7.2).
            ]))
        # Geofence soft delete (`_delete_geofence`: SET active = false) needs UpdateItem
        # (issues/2026-09-26-commands-api-delete-geofence-missing-updateitem/). Its own
        # statement on the geofences base table only: adding UpdateItem to the statement
        # above would also grant it on storage-commands and signal-catalog via the
        # cross-product, and UpdateItem needs no index ARN.
        # Mutation-tested by test_commands_stack_geofence_update_grant.py.
        commands_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:UpdateItem'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-geofences',
            ]))
        # Geofence schema 2 POST/PUT reads the critical-event rule catalog row for each rule
        # type (param_bounds, spec 2026-12-12-geofencing D3/D11). GetItem only, exact base
        # table ARN, no index, no glob: its own statement so the cross-product above cannot
        # widen it. Mutation-tested by test_commands_stack_critical_event_rules_grant.py.
        commands_lambda.add_to_role_policy(iam.PolicyStatement(
            sid='CriticalEventRulesGetItem',
            actions=['dynamodb:GetItem'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-critical-event-rules',
            ]))
        # FG7.2: vehicles table — GetItem only.
        # The API Lambda needs vehicleId→VIN and vehicleId→fuelType lookups
        # (_get_vin_for_vehicle, _get_fuel_type_for_vehicle).  Both are GetItem calls.
        # No write path exists; PutItem/UpdateItem would allow overwriting faultState,
        # ownerId, vin, or decoderManifestUri, side-stepping the audit controls added
        # by spec 2026-09-29-dtc-clear-and-injection-truth-model.
        # See issues/2026-08-04-fwe-remote-commands-not-actuating/ § D1 for why the
        # GetItem grant is required.
        commands_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:GetItem'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-vehicles',
            ]))

        # SOVD IAM: commands Lambda role
        # s3:PutObject + s3:GetObject on the SOVD responses bucket (spec § Interfaces)
        commands_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=['s3:PutObject', 's3:GetObject'],
            resources=[
                f'arn:aws:s3:::{prefix}-storage-sovd-responses-{self.region}-{self.account}',
                f'arn:aws:s3:::{prefix}-storage-sovd-responses-{self.region}-{self.account}/*',
            ]))
        # dynamodb:Query on vehicleId-index (needed by fleet_membership.resolve_vins_to_fleets)
        commands_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:Query'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-fleet-enrollment/index/vehicleId-index',
            ]))
        # GET /api/geofences?fleetId= (spec 2026-12-12-geofencing D13 item 2): the fleet
        # map lists a fleet's fences, so the Lambda reads the fleet's enrolled cars
        # (Query on PK FLEET#<id>, base table) and checks an admin-named fleet exists
        # (GetItem on fleets). Read-only, exact table ARNs, no index wildcard.
        commands_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:Query'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-fleet-enrollment',
            ]))
        commands_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:GetItem'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-fleets',
            ]))
        # Driver-self remote commands: read ONE driver row (assignedVehicleId + status)
        # to decide which vehicle a driver may command. GetItem only, on the table
        # only: this role must not be able to write or scan driver records.
        commands_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:GetItem'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-drivers',
            ]))
        # T3.5: decoder manifest CURRENT_BUILD pointer — GetItem only on the table
        # (D6, spec § D6).  No index, no wildcard.  The commands Lambda reads
        # pk DECODER#{name}#1 sk CURRENT_BUILD once per 60 s to name the car's
        # current manifest in actuator_command.decoder_manifest_sync_id.
        commands_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:GetItem'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-decoder-manifest',
            ]))
        # T3.4: model-manifest table — Scan only (commands Lambda reads all model
        # entries to resolve MODEL_MANIFEST_TABLE_NAME; full Scan required, no GSI).
        # Scoped to the exact table ARN; no index, no wildcard.
        commands_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:Scan'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-model-manifest',
            ]))
        # dynamodb:PutItem + dynamodb:UpdateItem on dtc-history (spec § Design § 7)
        commands_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:PutItem', 'dynamodb:UpdateItem'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-dtc-history',
            ]))

        # DMS repair-orders: dynamodb:Query on the table AND its vin-index (T2.2).
        # A grant on the table alone does NOT authorize a GSI query — IAM requires a
        # separate resource entry for the index ARN.  Without the index grant,
        # _check_technician_ro_access raises AccessDenied on every technician invoke.
        # Table is DMS-owned (dms-{stage}-repair-orders) but in the same AWS account.
        commands_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:Query'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/dms-{stage}-repair-orders',
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/dms-{stage}-repair-orders/index/vin-index',
            ]))
        # DMS repair-orders: kms:Decrypt on the table's customer-managed key.
        # The table is encrypted with the DMS storage CMK (alias/dms-{stage}-storage),
        # so the Query above fails with a KMS AccessDeniedException without this,
        # and _check_technician_ro_access reports that as "no repair order exists"
        # to every dms-technician (DMS issue 2026-11-11-technician-sovd-cms-kms-denied).
        # Same conditions as vehicle_snapshot_stack.py's DmsTableKmsDecrypt, but on
        # the one key (resolved from its alias at synth, not key/*), Decrypt only
        # (a read needs nothing else), and only for this table's encryption context.
        # Pinned by stacks/tests/test_commands_stack_dms_kms_grant.py.
        # The lookup is a synth-time context query (kms:ListAliases through the CDK
        # lookup role), so synthesizing this app now needs AWS credentials, and its
        # answer is cached in the gitignored deployment/cdk.context.json. If the alias
        # moves to a new key, or this stage was synthesized before DMS existed (the
        # cached answer is then the dummy key and the grant is left out), clear it with
        # `cdk context --reset "key-provider:account=<acct>:aliasName=alias/dms-<stage>-storage:region=<region>"`.
        # Either way the grant fails closed: technicians are refused, nothing widens.
        dms_ro_key = kms.Key.from_lookup(
            self, 'DmsRepairOrdersTableKey',
            alias_name=f'alias/dms-{stage}-storage',
            # A stage without DMS has no such alias: synth still succeeds and the
            # grant is left out (there is no table to read either).
            return_dummy_key_on_missing=True,
        )
        if kms.Key.is_lookup_dummy(dms_ro_key):
            Annotations.of(self).add_warning_v2(
                'cms:commands:dmsKmsGrantOmitted',
                f'DmsRepairOrdersKmsDecrypt left out: no key carries alias/dms-{stage}-storage '
                f'(or the cached lookup is the dummy), so dms-technician calls will be refused. '
                f'If DMS is deployed here, reset that key-provider entry in cdk.context.json.')
        else:
            commands_lambda.add_to_role_policy(iam.PolicyStatement(
                sid='DmsRepairOrdersKmsDecrypt',
                actions=['kms:Decrypt'],
                resources=[dms_ro_key.key_arn],
                conditions={
                    'StringEquals': {
                        'kms:ViaService': f'dynamodb.{self.region}.amazonaws.com',
                        'kms:EncryptionContext:aws:dynamodb:tableName': f'dms-{stage}-repair-orders',
                    },
                    'ForAnyValue:StringEquals': {
                        'kms:ResourceAliases': [f'alias/dms-{stage}-storage'],
                    },
                },
            ))

        # ── LKS state-template commands (T3.3b, spec 2026-12-01-fwe-last-known-state § D7) ──
        # commands Lambda reads template DEFs (GetItem) and car sync/status items
        # (GetItem) and writes the session item (UpdateItem) in lks-vehicle-state.
        # Exact ARNs: no index wildcard, no table wildcard, no glob.
        commands_lambda.add_to_role_policy(iam.PolicyStatement(
            sid='LksStateTemplatesGetItem',
            actions=['dynamodb:GetItem'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-state-templates',
            ]))
        # lks-vehicle-state: GetItem (car's SYNC and TEMPLATE# items for prepare()) and
        # UpdateItem (SESSION# item written after publish succeeds).
        # No table/index glob — the commands Lambda has no business reading or writing
        # any other LKS table.
        commands_lambda.add_to_role_policy(iam.PolicyStatement(
            sid='LksVehicleStateReadWrite',
            actions=['dynamodb:GetItem', 'dynamodb:UpdateItem'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-lks-vehicle-state',
            ]))

        # ── Response Handler Lambda ──────────────────────────────────
        response_handler = lambda_.Function(self, 'CommandResponseHandler',
            function_name=f'{prefix}-command-response-handler',
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler='command_response_handler.handler',
            # Must be the SAME `.build` asset the commands API uses, not the raw
            # source directory. `command_response_handler._parse_protobuf` imports
            # `command_response_pb2`, which imports `google.protobuf` — a dependency
            # that only exists in `.build` (populated by the `pip install -t` above).
            # Bundling from `services/commands/` shipped the handler without it, so
            # every protobuf response died with `ModuleNotFoundError: No module named
            # 'google'` and the DDB row stayed at SENT. The JSON branch (MQTT-direct
            # simulators) was unaffected, which is why this went unnoticed.
            # See issues/2026-08-04-fwe-remote-commands-not-actuating/ § D2.
            code=lambda_.Code.from_asset(commands_asset_path),
            timeout=Duration.seconds(10),
            memory_size=128,
            environment={
                'DEPLOYMENT_STAGE': stage,
                'COMMANDS_TABLE': f'{prefix}-storage-commands',
                # SOVD env vars (spec § Design § 7)
                'SOVD_RESPONSES_BUCKET': f'{prefix}-storage-sovd-responses-{self.region}-{self.account}',
                'DTC_HISTORY_TABLE': f'{prefix}-storage-dtc-history',
                # Required by clear_dtcs to revoke faultState.ecus on the vehicle item.
                # FG1.2 (spec 2026-09-29-dtc-clear-and-injection-truth-model) owns the
                # revocation here — the response handler is the only Lambda that observes
                # the terminal ECU outcome.
                # See decisions.md § "Group 3 FAILED architect verification".
                'VEHICLES_TABLE': f'{prefix}-storage-vehicles',
                # spec 2026-11-12-dtc-clear-completes-alert: complete the code's open
                # alerts when the remote clear marks its dtc-history rows without error.
                'MAINTENANCE_ALERTS_TABLE': f'{prefix}-storage-maintenance-alerts',
            })

        response_handler.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:UpdateItem', 'dynamodb:GetItem'],
            resources=[f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-commands']))

        # FG1.3 — vehicles table: GetItem + UpdateItem for the read-modify-write on
        # faultState.ecus.  The response handler reads the current faultState on a
        # terminal sovd_clear_dtcs response, removes the cleared code(s), and writes
        # the result back.  Both actions are required because DynamoDB UpdateItem cannot
        # read-then-write atomically without a conditional update, and the handler needs
        # the full map to compute the new value.
        #
        # This grant is intentionally on the response handler role ONLY (FG1.3).
        # The API Lambda publishes the clear command to MQTT and returns before the
        # vehicle answers — revoking faultState on "sent" reintroduces D2.
        # See decisions.md § "Group 3 FAILED architect verification".
        #
        # No wildcard, no table/cms-* glob: scoped to the specific table ARN so this
        # statement is mutation-testable in isolation by TestCommandsLambdaVehiclesUpdateItem.
        response_handler.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:GetItem', 'dynamodb:UpdateItem'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-vehicles',
            ]))

        # SOVD IAM: response handler Lambda role
        # s3:GetObject on the SOVD responses bucket (needed for generate_presigned_url
        # on the history read route). s3:PutObject is NOT granted here — the response
        # handler does not upload to S3 (sidecar uploads; handler only extracts the key).
        # FG2.5 (SR Cycle 2 Suggestion #1): removed s3:PutObject to tighten least-privilege.
        response_handler.add_to_role_policy(iam.PolicyStatement(
            actions=['s3:GetObject'],
            resources=[
                f'arn:aws:s3:::{prefix}-storage-sovd-responses-{self.region}-{self.account}',
                f'arn:aws:s3:::{prefix}-storage-sovd-responses-{self.region}-{self.account}/*',
            ]))
        # dynamodb:PutItem + dynamodb:UpdateItem on dtc-history
        response_handler.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:PutItem', 'dynamodb:UpdateItem'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-dtc-history',
            ]))
        # dynamodb:Query on dtc-history: the table and its active-code-index GSI.
        # Required by TWO paths that both run inside the response handler:
        #  (a) _write_dtc_history_rows: dedup window query — finds an existing ACTIVE row
        #      for the same (vehicleId, activeCode) before deciding PutItem vs UpdateItem
        #      (the GSI).
        #  (b) The clear path: marks every active row of the cleared code, read from the
        #      vehicle's partition filtered on `code` (the TABLE). It used the sparse GSI
        #      only, which misses rows written before `activeCode` existed
        #      (issues/2026-10-05-remote-clear-misses-legacy-active-rows).
        # IAM grants on the TABLE ARN do not extend to a GSI — the index ARN must be
        # listed separately.  Without this grant both paths raise AccessDenied, producing
        # silent dedup failures or missing CLEARED_REMOTE transitions.
        response_handler.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:Query'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-dtc-history',
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-dtc-history/index/active-code-index',
            ]))

        # spec 2026-11-12-dtc-clear-completes-alert: response handler completes
        # the code's open maintenance alerts after a successful remote clear.
        # Query ONLY on the vehicleId-timestamp-index GSI (not the table — no Scan).
        response_handler.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:Query'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-maintenance-alerts/index/vehicleId-timestamp-index',
            ]))
        # UpdateItem ONLY on the table (not on any index).
        response_handler.add_to_role_policy(iam.PolicyStatement(
            actions=['dynamodb:UpdateItem'],
            resources=[
                f'arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-maintenance-alerts',
            ]))

        # ── IoT Rule - route FWE protobuf command responses to Lambda ──
        fwe_response_rule = iot.CfnTopicRule(self, 'FweCommandResponseRule',
            rule_name=f'{prefix.replace("-", "_")}_fwe_command_response_rule',
            topic_rule_payload=iot.CfnTopicRule.TopicRulePayloadProperty(
                aws_iot_sql_version='2016-03-23',
                # topic(n) is 1-indexed, so for
                #   cms/commands/things/<VIN>/executions/<id>/response/protobuf
                # the VIN is topic(4). topic(3) is the literal "things", which is
                # what this logged for every FWE response until 2026-08-04.
                sql="SELECT encode(*, 'base64') AS b64_payload, topic(4) AS vehicleId FROM 'cms/commands/things/+/executions/+/response/protobuf'",
                actions=[
                    iot.CfnTopicRule.ActionProperty(
                        lambda_=iot.CfnTopicRule.LambdaActionProperty(
                            function_arn=response_handler.function_arn,
                        )
                    )
                ],
                rule_disabled=False,
            ))

        # ── IoT Rule - route legacy JSON command responses to Lambda ──
        response_rule = iot.CfnTopicRule(self, 'CommandResponseRule',
            rule_name=f'{prefix.replace("-", "_")}_command_response_rule',
            topic_rule_payload=iot.CfnTopicRule.TopicRulePayloadProperty(
                # Pinned 2016-03-23 for the same reason as SovdResponseRule below
                # (issues/2026-09-23-iot-rule-destroys-arrays-in-sovd-responses/).
                # Behaviour-identical for this path's current payload, which is
                # flat scalars — commandId / commandName / vehicleId / status /
                # reason / resultValue / respondedAt, published by
                # realtime_telemetry_simulator.py:2203 and :5677. The latent trap
                # this closes is `resultValue`: it echoes the inbound command's
                # `value`, so the moment any command carries a nested object or
                # array there, 2015-10-08 would silently flatten or drop it.
                aws_iot_sql_version='2016-03-23',
                sql="SELECT * FROM 'cms/commands/+/response'",
                actions=[
                    iot.CfnTopicRule.ActionProperty(
                        lambda_=iot.CfnTopicRule.LambdaActionProperty(
                            function_arn=response_handler.function_arn,
                        )
                    )
                ],
                rule_disabled=False,
            ))

        # ── IoT Rule - route SOVD responses to Lambda (spec § Design § 7) ──
        # Topic: cms/commands/things/{VIN}/executions/{execId}/sovd/response
        # Cordoned from FWE by the trailing /sovd/response sub-path (FWE subscribes
        # on .../executions/+/request/protobuf with a literal /protobuf suffix —
        # it cannot receive SOVD publishes). See spec § D2 rationale point 3.
        sovd_response_rule = iot.CfnTopicRule(self, 'SovdResponseRule',
            rule_name=f'{prefix.replace("-", "_")}_sovd_response_rule',
            topic_rule_payload=iot.CfnTopicRule.TopicRulePayloadProperty(
                # MUST be 2016-03-23. Omitting this property defaults the rule to
                # the original 2015-10-08 SQL version, which does NOT support nested
                # JSON objects or arrays: with `SELECT *` it silently empties
                # top-level arrays to [], DROPS arrays nested inside an object, and
                # FLATTENS nested objects into their parent. Scalars survive, so the
                # row looks healthy while the payload has been mangled.
                #
                # That shipped and destroyed every array in every SOVD response:
                # `lamp_self_check` lost `lamps` and `cell_balance_check` lost
                # `cell_voltages`, leaving rows whose stored verdict contradicted
                # their own payload, and `sovd_read_dtcs` lost its per-ECU DTC arrays
                # (0 rows ever reached dtc-history with source='sovd').
                # See issues/2026-09-23-iot-rule-destroys-arrays-in-sovd-responses/.
                #
                # The FWE rule above is immune for a different reason — it wraps the
                # payload in encode(*, 'base64') — and already sets this explicitly.
                # Guarded by deployment/stacks/tests/test_iot_rule_sql_version.py.
                aws_iot_sql_version='2016-03-23',
                sql="SELECT *, topic() AS topic FROM 'cms/commands/things/+/executions/+/sovd/response'",
                actions=[
                    iot.CfnTopicRule.ActionProperty(
                        lambda_=iot.CfnTopicRule.LambdaActionProperty(
                            function_arn=response_handler.function_arn,
                        )
                    )
                ],
                rule_disabled=False,
            ))

        # Allow IoT to invoke the response handler
        response_handler.add_permission('IoTInvoke',
            principal=iam.ServicePrincipal('iot.amazonaws.com'),
            source_arn=f'arn:aws:iot:{self.region}:{self.account}:rule/{prefix.replace("-", "_")}_command_response_rule')
        response_handler.add_permission('IoTInvokeFwe',
            principal=iam.ServicePrincipal('iot.amazonaws.com'),
            source_arn=f'arn:aws:iot:{self.region}:{self.account}:rule/{prefix.replace("-", "_")}_fwe_command_response_rule')
        # Allow IoT to invoke the response handler for the SOVD rule
        response_handler.add_permission('IoTInvokeSovd',
            principal=iam.ServicePrincipal('iot.amazonaws.com'),
            source_arn=f'arn:aws:iot:{self.region}:{self.account}:rule/{prefix.replace("-", "_")}_sovd_response_rule')

        # ── SOVD Responses S3 Bucket ─────────────────────────────────
        # Cross-region namespace discipline (spec § Constraints + cross-region-namespace.md):
        # bucket name includes BOTH region and account suffixes to prevent collisions
        # across regions and accounts. RemovalPolicy.RETAIN is explicit (never rely on
        # CDK defaults for globally-named buckets). Versioning off (single-write per
        # correlationId — retries use new correlationId). 30-day lifecycle expiry.
        # FG2.4 (SR Cycle 2 Warning #4): enforce_ssl=True synthesizes a bucket policy
        # denying non-TLS access; block_public_access=BLOCK_ALL is defense-in-depth
        # against future account-default changes.
        sovd_bucket = s3.Bucket(self, 'SovdResponsesBucket',
            bucket_name=f'{prefix}-storage-sovd-responses-{self.region}-{self.account}',
            removal_policy=RemovalPolicy.RETAIN,
            versioned=False,
            enforce_ssl=True,
            block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
            lifecycle_rules=[
                s3.LifecycleRule(
                    id='expire-sovd-responses-30d',
                    expiration=Duration.days(30),
                    enabled=True,
                )
            ],
        )

        # ── BucketRetainAspect ─────────────────────────────────────────
        # Wire the aspect at stack level so synth fails if any globally-named
        # bucket in this stack lacks RemovalPolicy.RETAIN. This is the same
        # pattern as storage_stack and ui_stack in app.py. The app.py does NOT
        # yet wire BucketRetainAspect for CommandsStack — the aspect is wired
        # here at self (the stack) to cover the new SOVD bucket.
        Aspects.of(self).add(BucketRetainAspect())

        # ── API Gateway ──────────────────────────────────────────────
        api = apigateway.RestApi(self, 'CommandsAPI',
            rest_api_name=f'{prefix}-commands-api',
            description='CMS Remote Commands API',
            default_cors_preflight_options=apigateway.CorsOptions(
                allow_origins=apigateway.Cors.ALL_ORIGINS,
                allow_methods=apigateway.Cors.ALL_METHODS,
                allow_headers=['Content-Type', 'Authorization'],
            ))

        # Cognito authorizer — User Pool ARN from the platform contract (/platform/<stage>/auth/user-pool-arn)
        # rebuilt in this stack's own account/Region so a planted foreign-account ARN can't become an issuer.
        user_pool_arn = _platform_keys.user_pool_arn_for(self, stage)
        user_pool = cognito.UserPool.from_user_pool_arn(self, 'ImportedUserPool', user_pool_arn)
        cognito_authorizer = apigateway.CognitoUserPoolsAuthorizer(
            self, 'CommandsCognitoAuthorizer',
            cognito_user_pools=[user_pool],
            authorizer_name=f'{construct_id}-cognito-auth'
        )
        auth_kwargs = dict(authorizer=cognito_authorizer,
                           authorization_type=apigateway.AuthorizationType.COGNITO)

        integration = apigateway.LambdaIntegration(commands_lambda)

        # /api/commands/catalog
        api_res = api.root.add_resource('api')
        cmd_res = api_res.add_resource('commands')
        catalog = cmd_res.add_resource('catalog')
        catalog.add_method('GET', integration, **auth_kwargs)

        # /api/commands/{vehicleId}
        vehicle_cmd = cmd_res.add_resource('{vehicleId}')
        vehicle_cmd.add_method('POST', integration, **auth_kwargs)  # send command / sovd
        vehicle_cmd.add_method('GET', integration, **auth_kwargs)    # get history

        # /api/commands/{vehicleId}/routines — the Stage 3 routines catalog surface.
        # F32 (Fix Group 4, spec 2026-09-02-cms-diagnostics-platform): this resource
        # was authored in the Lambda handler (`commands_lambda.py:302, _get_routines`)
        # during Wave 3 but never wired into API Gateway, so the deployed endpoint
        # returned 403 "Missing Authentication Token" on every request. The panel's
        # useEffect fired, browser blocked the response as a CORS error (missing route
        # → API GW skips CORS headers), and the routines section rendered nothing.
        # Instance 8 of this spec's shape-vs-function pattern: the Lambda side was
        # tested, the frontend transport was tested, but the API Gateway routing
        # between them was not — and no deployed-endpoint smoke test would have
        # exercised it either.
        vehicle_routines = vehicle_cmd.add_resource('routines')
        vehicle_routines.add_method('GET', integration, **auth_kwargs)  # list routines for this vehicle's powertrain

        # /api/geofences
        gf_res = api_res.add_resource('geofences')
        gf_res.add_method('POST', integration, **auth_kwargs)  # create geofence
        gf_res.add_method('GET', integration, **auth_kwargs)   # list fences for the caller's fleet(s) (?fleetId=)
        gf_vehicle = gf_res.add_resource('{vehicleId}')
        gf_vehicle.add_method('GET', integration, **auth_kwargs)     # list geofences for vehicle
        gf_vehicle.add_method('DELETE', integration, **auth_kwargs)   # delete geofence
        # PUT /api/geofences/{geofenceId}: edit a fence (spec 2026-12-12-geofencing D11). The
        # resource's path parameter is named vehicleId, but DELETE and PUT carry a geofenceId;
        # the Lambda reads the raw path. Missing until prompt 376, so the Fence editor's
        # "Edit fence" got API Gateway's 403 (issues/2026-12-16-geofence-put-not-routed/).
        # stacks/tests/test_commands_stack_geofence_routes.py pins every method the Lambda's
        # geofence block handles to a route here.
        gf_vehicle.add_method('PUT', integration, **auth_kwargs)      # update geofence

        # ── DTC Clear Alert Completion Failed Alarm ───────────────────────────
        # spec 2026-11-12-alert-completion-followons Decision 3: alarm on the EMF
        # metric emitted by main_api and command_response_handler when alert
        # completion had errors after a DTC clear (DTC_CLEAR_ALERT_COMPLETION_FAILED).
        # Namespace/metric constants live in main_api/dtc_clear.py:
        #   ALERT_COMPLETION_METRIC_NAMESPACE = 'CMS/DtcClear'
        #   ALERT_COMPLETION_METRIC_NAME      = 'AlertCompletionFailed'
        # Topic: same cms-{stage}-simulation-alarms used by vehicle_snapshot_stack
        # (spec § D3; staging has one confirmed email subscription, 2026-11-13).
        operator_topic = sns.Topic.from_topic_arn(
            self, "OperatorAlarmsTopic",
            f"arn:aws:sns:{self.region}:{self.account}:cms-{stage}-simulation-alarms",
        )
        dtc_clear_alert_completion_alarm = cloudwatch.Alarm(
            self, "DtcClearAlertCompletionFailedAlarm",
            alarm_name=f"cms-{stage}-dtc-clear-alert-completion-failed",
            alarm_description=(
                "A DTC clear marked its dtc-history rows cleared but failed to complete "
                "one or more maintenance alerts of the cleared code, so DMS owner "
                "bookings may still show the code. "
                "Search DTC_CLEAR_ALERT_COMPLETION_FAILED in the main_api "
                f"FleetAPIFunction and cms-{stage}-command-response-handler logs. "
                "A second 'Mark cleared' (PATCH /api/v1/vehicles/{vehicleId}/dtcs/{dtcId}) "
                "retries the alert completion; or PATCH the alert COMPLETED "
                "(PATCH /api/v1/maintenance-alerts/{alertId})."
            ),
            metric=cloudwatch.Metric(
                namespace="CMS/DtcClear",
                metric_name="AlertCompletionFailed",
                dimensions_map={"Stage": stage},
                statistic="Sum",
                period=Duration.minutes(5),
            ),
            threshold=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            evaluation_periods=1,
            datapoints_to_alarm=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )

        dtc_clear_alert_completion_alarm.add_alarm_action(cw_actions.SnsAction(operator_topic))
        dtc_clear_alert_completion_alarm.add_ok_action(cw_actions.SnsAction(operator_topic))

        # ── Command Rate Limiter Unavailable Alarm ────────────────────────────
        # commands_lambda fails closed (HTTP 503) when the rate-limit table is
        # unset or unreachable, printing a line that starts with
        # COMMAND_RATE_LIMIT_UNAVAILABLE. Count those lines and alarm on any.
        # The log group comes from the function's log_retention (a LogRetention custom
        # resource), so the filter depends on a group that exists even on a first deploy;
        # a group imported by name would not exist until the first invocation.
        # A plain-text filter pattern cannot carry dimensions, so the stage goes
        # in the metric name to keep stages in one account apart.
        commands_log_group = commands_lambda.log_group
        rate_limit_unavailable_filter = logs.MetricFilter(
            self, "CommandRateLimitUnavailableFilter",
            log_group=commands_log_group,
            filter_pattern=logs.FilterPattern.literal('"COMMAND_RATE_LIMIT_UNAVAILABLE"'),
            metric_namespace="CMS/Commands",
            metric_name=f"RateLimitUnavailable-{stage}",
            metric_value="1",
            default_value=0,
        )
        rate_limit_unavailable_alarm = cloudwatch.Alarm(
            self, "CommandRateLimitUnavailableAlarm",
            alarm_name=f"cms-{stage}-command-rate-limit-unavailable",
            alarm_description=(
                "The commands API rate limiter failed closed and returned 503 to remote "
                "commands. Search COMMAND_RATE_LIMIT_UNAVAILABLE in the "
                f"/aws/lambda/{prefix}-commands-api logs; the line names the scope "
                f"(vehicle or caller) and the cause. Check the {prefix}-command-rate-limit "
                "table and the Lambda's COMMAND_RATE_LIMIT_TABLE env var."
            ),
            metric=rate_limit_unavailable_filter.metric(
                statistic="Sum",
                period=Duration.minutes(5),
            ),
            threshold=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            evaluation_periods=1,
            datapoints_to_alarm=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING,
        )
        rate_limit_unavailable_alarm.add_alarm_action(cw_actions.SnsAction(operator_topic))

        # ── Outputs ──────────────────────────────────────────────────
        CfnOutput(self, 'CommandsApiUrl', value=api.url,
                  description='Commands API endpoint - add to runtimeConfig as commandsApiEndpoint')

        # Platform contract keys (spec 2026-12-17-platform-core-modules, Design § 1).
        _platform_keys.write_platform_keys(self, stage, "commands", {"commands/api-url": api.url})
        CfnOutput(self, 'CommandResponseRuleName',
                  value=f'{prefix.replace("-", "_")}_command_response_rule')
        CfnOutput(self, 'SovdResponseRuleName',
                  value=f'{prefix.replace("-", "_")}_sovd_response_rule',
                  description='IoT rule routing SOVD responses to the command response handler')
        CfnOutput(self, 'SovdResponsesBucketName',
                  value=sovd_bucket.bucket_name,
                  description='S3 bucket for oversized SOVD payloads (> 80 KB inline threshold)')
