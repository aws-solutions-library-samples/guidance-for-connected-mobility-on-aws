"""
Simulation Stack — Lambda API + ECS Fargate workers for cloud simulation.

Architecture:
  - Lambda function handles /api/simulation/* routes via API Gateway
  - ECS Cluster with Fargate for on-demand sim-worker tasks
  - Lambda calls ecs:RunTask to spawn workers, ecs:StopTask to kill them
  - Simulation state tracked in DDB (not in-memory)
"""

import hashlib
import json
import os
import shutil

import yaml
from aws_cdk import custom_resources as cr
from aws_cdk import (
    Stack, Duration, RemovalPolicy, CfnOutput, CfnTag, Size, Fn, ArnFormat, Annotations,
    aws_cognito as cognito,
    aws_ec2 as ec2,
    aws_ecs as ecs,
    aws_ecr_assets as ecr_assets,
    aws_iam as iam,
    aws_kms as kms,
    aws_logs as logs,
    aws_lambda as lambda_,
    aws_apigateway as apigateway,
    aws_dynamodb as dynamodb,
    aws_cloudwatch as cloudwatch,
    aws_cloudwatch_actions as cw_actions,
    aws_events as events,
    aws_events_targets as events_targets,
    aws_sns as sns,
    aws_scheduler as scheduler,
    aws_ssm as ssm,
)
from constructs import Construct

from stacks import _platform_keys
from stacks import campaign_scripts

from stacks._sim_image_config import (
    FWE_AGENT_IMAGE_NAME,
    SIM_IMAGE_MODE_ASSET,
    SIM_SERVICE_IMAGE_NAME,
    assert_published_image_fresh,
    get_sim_image_mode,
    resolve_meridian_tcu_agent_image_ref,
    resolve_sdv_fwe_agent_image_ref,
    resolve_sim_image_ref,
    sdv_fwe_agent_digest_refusal,
)
from stacks._stage_config import read_stage_bool
from stacks._catalog_grants import EVENT_CATALOG_WRITE_ACTIONS
# OTA pure name helpers and constants only; no OtaStack reference (spec 2026-12-10-sdv-ota-v1a).
from stacks.ota_stack import (DDB_WRITE_ACTIONS, OFFER_TOPIC_RESOURCE, campaigns_table_name,
                              sw_bundles_table_name, sw_catalog_table_name)

# Fleet Intelligence naming — shared constants for Athena workgroup, results
# bucket, and ADP lake bucket used by the live-tier planner's IAM role.
try:
    import stacks._fleet_intelligence_naming as _fi_naming  # noqa: PLC0415
except ImportError:  # stacks/ is directly on sys.path (e.g. in tests)
    import _fleet_intelligence_naming as _fi_naming  # type: ignore[no-redef]  # noqa: PLC0415

# Live-tier role naming — single source of truth for planner/dispatcher role
# names used in both simulation_stack.py (where the roles are created) and
# storage_stack.py (where the LivePlanTable resource policy names them).
try:
    import stacks._live_tier_naming as _lt_naming  # noqa: PLC0415
except ImportError:
    import _live_tier_naming as _lt_naming  # type: ignore[no-redef]  # noqa: PLC0415

# ADP fleet_bookings prefix for booking_requests — matches the topup stack's
# ``_BOOKING_REQUESTS_PREFIX`` constant and the ADP lake's curated layout.
_BOOKING_REQUESTS_PREFIX = "curated/fleet_bookings/booking_requests"

# CloudWatch namespace for the FWE host metrics sampler installed in the FWE launch
# template user data. Spec 2026-09-28-fwe-host-isotp-leak D2 — the instance role's
# PutMetricData grant is conditioned on this exact value, so the sampler, the alarm
# and the grant all read it from here.
_FWE_HOST_METRIC_NAMESPACE = "CMS/FweHost"

# meridian-tcu-agent family (SDV spec 2026-12-10-sdv-ota-v1a T11.2). The operator script
# deployment/scripts/meridian_ota_car.py names the same containers and directory.
MERIDIAN_AGENT_CONTAINER = "meridian-tcu-agent"
MERIDIAN_OTA_CONFIG_DIR = "/run/meridian-ota-config"
# The ota-config init container's program (python3 -c). Never prints the config's content.
MERIDIAN_OTA_CONFIG_INIT_SCRIPT = (
    "import json, os, re, sys\n"
    "try:\n"
    "    cfg = json.loads(os.environ.get('MERIDIAN_OTA_CONFIG_JSON', ''))\n"
    "except ValueError:\n"
    "    sys.exit('ota-config: MERIDIAN_OTA_CONFIG_JSON is missing or not JSON')\n"
    "if not isinstance(cfg, dict):\n"
    "    sys.exit('ota-config: MERIDIAN_OTA_CONFIG_JSON is not a JSON object')\n"
    "model = cfg.get('model')\n"
    "if not isinstance(model, str) or not re.fullmatch(r'MERIDIAN-[A-Z0-9_-]{1,55}', model):\n"
    "    sys.exit('ota-config: model is not MERIDIAN-<MODEL>')\n"
    # Only the keys a car with no flashable controller needs. No install section (seed-key paths, header trust
    # anchors) while /var/lib/meridian is task-scoped: the replay map, halt watermarks and rollback counter reset
    # with the task (SDV decisions 2026-12-16 15:19Z call 2; security review p345-t112 c1 S1).
    "extra = sorted(set(cfg) - {'model', 's3HostAllowlistPattern', 'authorizationPublicKeySpkiDerBase64', 'stateDir'})\n"
    "if extra:\n"
    "    sys.exit('ota-config: keys not allowed on this task family: ' + ', '.join(k[:40] for k in extra))\n"
    "cfg['stateDir'] = '/var/lib/meridian/ota'\n"
    f"tmp = '{MERIDIAN_OTA_CONFIG_DIR}/ota.json.tmp'\n"
    "with open(tmp, 'w') as fh:\n"
    "    json.dump(cfg, fh)\n"
    "os.chmod(tmp, 0o644)\n"
    f"os.replace(tmp, '{MERIDIAN_OTA_CONFIG_DIR}/ota.json')\n"
    "print('ota-config: wrote ota.json for model ' + model)\n"
)


def _resolve_sim_container_image(image_name: str, dockerfile: str) -> ecs.ContainerImage:
    """Resolve a simulation container image per ``SIM_IMAGE_MODE``.

    ``published`` (default): pull the prebuilt AWS Solutions public-ECR image
    via ``ecs.ContainerImage.from_registry`` — no local container builder
    required (fresh-customer / release path).

    ``asset``: build locally from the staged build context (``_stage_sim_service_context``)
    via ``from_asset`` (Option A dev inner-loop escape; requires a builder + ``CDK_DOCKER``).
    The staged context includes the ``_shared/`` overlay so the image ships with
    ``_shared.routine_catalog`` importable.

    ARM64 is preserved on both paths (Graviton task runtime; the published
    images are arm64). Registry/tag resolution + the hard-fail-on-empty guard
    live in ``stacks._sim_image_config.resolve_sim_image_ref``.
    """
    if get_sim_image_mode(os.environ, image_name) == SIM_IMAGE_MODE_ASSET:
        # Use the staged build context so _shared/ is available inside the image.
        # The staged dir is a sibling of the Dockerfile, so file=dockerfile still
        # resolves correctly relative to the build context root.
        return ecs.ContainerImage.from_asset(
            _sim_service_context_path,
            file=dockerfile,
            platform=ecr_assets.Platform.LINUX_ARM64,
        )
    # Guard 2: refuse to reference a pinned image that predates the simulation
    # source in this checkout. Only consulted on the published branch — asset
    # builds are by definition current. See
    # issues/2026-08-19-cms-vehicle-ecu-presence-not-resident/.
    assert_published_image_fresh(image_name, os.environ)
    return ecs.ContainerImage.from_registry(
        resolve_sim_image_ref(image_name, os.environ)
    )


# ── Simulation Lambda asset bundling ──────────────────────────────────────────
# The simulation Lambda lives in `services/simulation/lambda/` but depends on
# `_lib/fleet_membership.py` from the connector package. A naive
# `Code.from_asset("../../services/simulation/lambda")` would miss `_lib/`,
# causing a cold-start `ModuleNotFoundError`.
#
# This helper stages `services/simulation/lambda/` into a clean build dir and
# overlays `services/connectors/oem1/_lib/` at `_lib/`, mirroring the
# `_bundle_oem1_lambda()` pattern in `connector_stack.py:66-101`.
# Source-of-truth for `_lib/` remains the connector location — do NOT copy
# `_lib/` into `services/simulation/lambda/` directly.
_SIM_LAMBDA_SRC_DIR = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "..", "services", "simulation", "lambda",
))
_CONNECTOR_LIB_SRC_DIR = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "..", "services", "connectors", "oem1", "_lib",
))
# Source-of-truth for _shared/ is services/_shared/ — do NOT copy files out of it.
# See services/_shared/__init__.py for the packaging rationale (F28 root cause).
_SHARED_SRC_DIR = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "..", "services", "_shared",
))
# VSS 6.1 renames file (spec 2026-12-07-vss-6-1-signal-alignment D5/D8): one copy in source,
# copied at build time to <staged>/_shared/vss/ next to _shared/vss_aliases.py. Never commit a
# copy under services/ or modules/.
_VSS_RENAMES_SRC = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "config", "vss", "renames-6.1.json",
))
_SIM_LAMBDA_BUILD_DIR = os.path.join(
    os.path.dirname(__file__), ".build", "sim_lambda",
)
_LIVE_TIER_SRC_DIR = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "..", "services", "simulation", "live_tier",
))
_DUTY_CYCLE_SRC = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "config", "duty_cycle.yaml",
))

# ── Simulation service image build context ────────────────────────────────────
# The sidecar image (cms-sim-service) runs realtime_telemetry_simulator.py and
# must import `_shared.routine_catalog` for the F2.3 fail-closed safety_class check.
# `_shared/` lives at `services/_shared/`, outside the Docker build context
# (`services/simulation/`), so it must be copied into a staged build context at
# synth time — the same .build/ mechanism used for Lambda bundles.
#
# In `published` mode (default), the image is pulled from public ECR, so the
# staged context is only used in `asset` mode (local dev / CI). The assertion
# below verifies the staged dir regardless of mode, so the test gates both paths.
_SIM_SERVICE_SRC_DIR = os.path.abspath(os.path.join(
    os.path.dirname(__file__), "..", "..", "services", "simulation",
))
_SIM_SERVICE_BUILD_DIR = os.path.join(
    os.path.dirname(__file__), ".build", "sim_service",
)


def _overlay_vss_renames(staged_dir: str) -> None:
    """Copy the canonical renames file to ``<staged_dir>/_shared/vss/renames-6.1.json``.

    Run after the ``_shared/`` overlay. ``_shared.vss_aliases`` reads this copy in a bundle.
    Raises ``FileNotFoundError`` if the canonical file is missing, like the other overlays.
    """
    if not os.path.isfile(_VSS_RENAMES_SRC):
        raise FileNotFoundError(
            f"VSS renames file not found: {_VSS_RENAMES_SRC}. "
            "deployment/config/vss/renames-6.1.json is the one source copy; do NOT copy it into services/."
        )
    vss_dir = os.path.join(staged_dir, "_shared", "vss")
    os.makedirs(vss_dir, exist_ok=True)
    shutil.copy2(_VSS_RENAMES_SRC, os.path.join(vss_dir, "renames-6.1.json"))


def _stage_sim_service_context() -> str:
    """Stage the sim-service Docker build context with the ``_shared/`` overlay.

    Copies ``services/simulation/`` into the build dir and overlays
    ``services/_shared/`` at ``_shared/``. Re-stages on every synth so source
    edits are picked up. Returns the absolute path to the staged build context.

    This is the Docker equivalent of ``_bundle_commands_lambda()`` for Lambdas.
    In ``published`` mode the staged context is not handed to Docker, but the
    assertion in ``TestSharedModuleBundled`` verifies the dir regardless — an
    import that works locally proves nothing about what ships.

    Raises ``FileNotFoundError`` if the ``_shared/`` source directory is missing,
    matching the Lambda bundler's behaviour.

    Source-of-truth discipline (F28 lesson):
    - ``_shared/`` → services/_shared/ — do NOT copy modules into services/simulation/.
    A duplicated safety table is the drift that caused F27.
    """
    if not os.path.isdir(_SHARED_SRC_DIR):
        raise FileNotFoundError(
            f"Sim service _shared source dir not found: {_SHARED_SRC_DIR}. "
            "services/_shared/ is source-of-truth; do NOT copy modules out of it."
        )
    dst = _SIM_SERVICE_BUILD_DIR
    if os.path.isdir(dst):
        shutil.rmtree(dst)
    shutil.copytree(
        _SIM_SERVICE_SRC_DIR,
        dst,
        ignore=shutil.ignore_patterns(
            "__pycache__", "tests", "*.pyc", ".pytest_cache", ".build",
        ),
    )

    # Overlay _shared/ — source-of-truth for runtime safety modules (F28).
    # The Dockerfile COPYs it into /app/_shared/ so `import _shared.routine_catalog`
    # resolves from /app/ (the WORKDIR).
    shutil.copytree(
        _SHARED_SRC_DIR,
        os.path.join(dst, "_shared"),
        ignore=shutil.ignore_patterns("__pycache__", "tests", "*.pyc", ".pytest_cache"),
    )
    _overlay_vss_renames(dst)   # VSS 6.1 D8: scenario old-path aliases

    return os.path.abspath(dst)


# Stage the sim-service Docker build context at module import time so that:
# 1. The staged context exists when _resolve_sim_container_image is called.
# 2. test_simulation_stack_sovd.py can assert presence of _shared/routine_catalog.py
#    at synth time (the template fixture imports this module, triggering the call).
# This is the same eager-staging pattern as _bundle_commands_lambda() being called
# in CommandsStack.__init__(), but at module scope so _resolve_sim_container_image
# can reference it as a module-level constant rather than repeating the staging.
_sim_service_context_path: str = _stage_sim_service_context()


def _bundle_sim_lambda() -> str:
    """Stage the simulation Lambda asset with the ``_lib/`` and ``_shared/`` overlays.

    Copies ``services/simulation/lambda/`` into the build dir and overlays
    ``services/connectors/oem1/_lib/`` at ``_lib/``, and ``services/_shared/``
    at ``_shared/``. Re-stages on every synth so source edits are picked up.
    Returns the absolute path to the staged asset directory.

    Raises ``FileNotFoundError`` if either overlay source directory is missing.

    Source-of-truth discipline (F28 lesson):
    - ``_lib/``    → services/connectors/oem1/_lib/ — do NOT copy into services/simulation/lambda/
    - ``_shared/`` → services/_shared/              — do NOT copy into services/simulation/lambda/
    A duplicated safety table (e.g. routine_catalog.py) is the drift that caused F27.
    """
    if not os.path.isdir(_CONNECTOR_LIB_SRC_DIR):
        raise FileNotFoundError(
            f"Sim Lambda _lib source dir not found: {_CONNECTOR_LIB_SRC_DIR}. "
            "The connector _lib is source-of-truth; do NOT copy it into services/simulation/lambda/."
        )
    if not os.path.isdir(_SHARED_SRC_DIR):
        raise FileNotFoundError(
            f"Sim Lambda _shared source dir not found: {_SHARED_SRC_DIR}. "
            "services/_shared/ is source-of-truth; do NOT copy modules out of it."
        )
    dst = _SIM_LAMBDA_BUILD_DIR
    if os.path.isdir(dst):
        shutil.rmtree(dst)
    shutil.copytree(
        _SIM_LAMBDA_SRC_DIR,
        dst,
        ignore=shutil.ignore_patterns(
            "__pycache__", "tests", "*.pyc", ".pytest_cache",
        ),
    )
    shutil.copytree(
        _CONNECTOR_LIB_SRC_DIR,
        os.path.join(dst, "_lib"),
        ignore=shutil.ignore_patterns("__pycache__", "tests", "*.pyc", ".pytest_cache"),
    )

    # Overlay _shared/ from services/_shared/ — source-of-truth for runtime modules
    # shared across more than one deployment unit (F28: routine_catalog must ship in
    # the sim Lambda bundle, not only in deployment/scripts/).
    # imported as `_shared.routine_catalog` by sidecar imports that are exercised
    # via the Lambda (F2.2/F2.3).
    shutil.copytree(
        _SHARED_SRC_DIR,
        os.path.join(dst, "_shared"),
        ignore=shutil.ignore_patterns("__pycache__", "tests", "*.pyc", ".pytest_cache"),
    )
    _overlay_vss_renames(dst)   # VSS 6.1 D8: scenario old-path aliases

    # ── live_tier/ package — contains planner and dispatcher handlers ────
    if not os.path.isdir(_LIVE_TIER_SRC_DIR):
        raise FileNotFoundError(
            f"Sim Lambda live_tier source dir not found: {_LIVE_TIER_SRC_DIR}."
        )
    if not os.path.isfile(_DUTY_CYCLE_SRC):
        raise FileNotFoundError(
            f"duty_cycle.yaml not found: {_DUTY_CYCLE_SRC}."
        )
    shutil.copytree(
        _LIVE_TIER_SRC_DIR,
        os.path.join(dst, "live_tier"),
        ignore=shutil.ignore_patterns("tests", "__pycache__", "*.pyc", ".pytest_cache"),
    )
    shutil.copy2(_DUTY_CYCLE_SRC, os.path.join(dst, "live_tier", "duty_cycle.yaml"))

    # B-C4: render duty_cycle.json alongside the YAML copy so the Lambda asset
    # can load the table without requiring PyYAML (which is not in the runtime).
    # Carry the SHA-256 of the YAML bytes so the stack test can detect drift.
    _dc_bytes = open(_DUTY_CYCLE_SRC, "rb").read()
    _dc_sha256 = hashlib.sha256(_dc_bytes).hexdigest()
    _dc_table = yaml.safe_load(_dc_bytes)
    with open(os.path.join(dst, "live_tier", "duty_cycle.json"), "w") as _fj:
        json.dump({"_source_sha256": _dc_sha256, "table": _dc_table}, _fj, indent=2)

    return os.path.abspath(dst)


def _describe_task_definition_statement(region: str, sid: str | None = None) -> iam.PolicyStatement:
    """ecs:DescribeTaskDefinition on `*` (no resource-level scope exists), this region only."""
    return iam.PolicyStatement(
        sid=sid,
        actions=["ecs:DescribeTaskDefinition"],
        resources=["*"],
        conditions={"StringEquals": {"aws:RequestedRegion": region}})


def _add_start_path_policies(
    role: iam.IRole,
    *,
    region: str,
    account: str,
    prefix: str,
    worker_task_def_arn: str,
    worker_task_role_arn: str,
    fwe_car_task_role_arn: str | None,
    exec_role_arn: str,
) -> None:
    """Add the simulation start-path IAM statements to *role*.

    These statements (ECS incl. DescribeTaskDefinition, autoscaling, EC2, iot:DescribeEndpoint, iam:PassRole)
    are needed by any caller that starts or stops simulation tasks — both the sim
    API Lambda and the live-tier dispatcher. Centralising them here means the
    fixture test ``test_sim_api_policy_unchanged`` in
    ``stacks/tests/test_simulation_stack_live_tier.py`` catches any drift in the
    sim API's policy automatically.
    """
    role.add_to_policy(iam.PolicyStatement(
        actions=["ecs:RunTask", "ecs:StopTask", "ecs:DescribeTasks", "ecs:TagResource"],
        resources=[
            worker_task_def_arn,
            f"arn:aws:ecs:{region}:{account}:task-definition/{prefix}-fwe-agent:*",
            f"arn:aws:ecs:{region}:{account}:task-definition/{prefix}-fwe-simulator:*",
            f"arn:aws:ecs:{region}:{account}:task-definition/{prefix}-fwe-vehicle:*",
            f"arn:aws:ecs:{region}:{account}:task/{prefix}-simulation/*",
        ]))
    role.add_to_policy(iam.PolicyStatement(
        actions=["ecs:ListTasks"],
        resources=["*"]))
    # simulation_lambda._launch_revision describes the fwe-agent family before run_task
    # (one cloud connection per car Group 4) and refuses the start (503
    # agent_revision_unreadable) when it can't. ecs:DescribeTaskDefinition takes no
    # resource-level scope, so `*`, capped to this region as the agent counter's grant is
    # (issue 2026-12-13-sim-lambdas-describe-task-definition-denied).
    role.add_to_policy(_describe_task_definition_statement(region))
    role.add_to_policy(iam.PolicyStatement(
        actions=["ecs:ListContainerInstances", "ecs:DescribeContainerInstances", "ecs:DescribeClusters"],
        resources=["*"]))
    role.add_to_policy(iam.PolicyStatement(
        actions=["autoscaling:DescribeAutoScalingGroups", "autoscaling:SetDesiredCapacity"],
        resources=["*"]))
    role.add_to_policy(iam.PolicyStatement(
        actions=["ec2:RebootInstances", "ec2:DescribeInstances"],
        resources=["*"]))
    role.add_to_policy(iam.PolicyStatement(
        actions=["iot:DescribeEndpoint"],
        resources=["*"]))
    # The FWE car task role (spec 2026-12-10-one-cloud-connection-per-car D10): RunTask of
    # the fwe-agent revision fails without PassRole on the role it names.
    role.add_to_policy(iam.PolicyStatement(
        actions=["iam:PassRole"],
        resources=[worker_task_role_arn,
                   *([fwe_car_task_role_arn] if fwe_car_task_role_arn else []),
                   exec_role_arn]))


# Spec 2026-12-10-one-cloud-connection-per-car: CDK context key that builds the FWE car revision
# with one cloud client per car (Group 4 shape). Off by default; see SimulationStack.__init__.
FWE_ONE_CLOUD_REVISION_CONTEXT = "fweOneCloudRevision"

# vcan bootstrap step per shape: CAN FD MTU only for the one-cloud revision (D3/R2).
_VCAN_MTU_STEP = {True: "ip link set vcan$i mtu 72 2>/dev/null || true; ", False: ""}


def fwe_one_cloud_revision_enabled(scope: Construct) -> bool:
    """True only when context ``fweOneCloudRevision`` is true (``true``/``"true"``/``"1"``)."""
    return scope.node.try_get_context(FWE_ONE_CLOUD_REVISION_CONTEXT) in (True, "true", "1")


class SimulationStack(Stack):

    def __init__(self, scope: Construct, construct_id: str, *,
                 msk_stack=None, ui_stack=None, cs_portal_client_override: str | None = None,
                 **kwargs) -> None:
        # cs_portal_client_override: app.py's CS_PORTAL_COGNITO_CLIENT_ID (stacks/cs_portal_sign_in.py); when set,
        # the simulation API's CS_PORTAL_CLIENT_ID is this id instead of the UIStack export.
        super().__init__(scope, construct_id, **kwargs)

        stage = os.environ.get("DEPLOYMENT_STAGE", "dev")
        prefix = f"cms-{stage}"

        # Spec 2026-12-10-one-cloud-connection-per-car (Group 4 shape, D3/D4/D9/D10): the FWE car
        # revision with one cloud client per car is built only when context
        # ``fweOneCloudRevision`` is true. Off (the default), the fwe-agent task definition, the
        # vcan bootstrap and the IAM are today's, so a simulation deploy from main registers no
        # new revision shape and is not refused for the SDV image placeholder. Turn it on only
        # with the SDV-built image pinned (tasks.md T8.1).
        one_cloud = fwe_one_cloud_revision_enabled(self)

        # ── VPC — look up MSK VPC by tag to avoid cross-stack export lock ──
        # Using from_lookup with tags instead of passing msk_stack directly
        # prevents CDK from creating implicit CloudFormation cross-stack exports
        vpc = ec2.Vpc.from_lookup(self, "MskVpc",
            tags={"Name": f"cms-{stage}-msk/DataVpc"})

        # ── Security Group for ECS tasks ─────────────────────────────────
        worker_sg = ec2.SecurityGroup(self, "WorkerSG", vpc=vpc, allow_all_outbound=True,
                                      description="Simulation worker tasks")

        # ── ECS Cluster ──────────────────────────────────────────────────
        cluster = ecs.Cluster(self, "SimCluster", vpc=vpc,
                              cluster_name=f"{prefix}-simulation")

        # ── Container image: published public-ECR by default; asset for dev ──
        image = _resolve_sim_container_image(SIM_SERVICE_IMAGE_NAME, "Dockerfile")

        # ── Log group for workers ────────────────────────────────────────
        worker_log_group = logs.LogGroup(self, "WorkerLogs",
            log_group_name=f"/ecs/{prefix}/sim-worker",
            retention=logs.RetentionDays.TWO_WEEKS,
            removal_policy=RemovalPolicy.DESTROY)

        # ── Worker execution role (ECR pull, CW logs) ────────────────────
        exec_role = iam.Role(self, "ExecRole",
            role_name=f"{prefix}-simulation-exec-role-{self.region}",
            assumed_by=iam.ServicePrincipal("ecs-tasks.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AmazonECSTaskExecutionRolePolicy"),
            ])

        # ── Worker task role (IoT publish, DDB read) ─────────────────────
        worker_task_role = iam.Role(self, "WorkerTaskRole",
            role_name=f"{prefix}-simulation-worker-task-role-{self.region}",
            assumed_by=iam.ServicePrincipal("ecs-tasks.amazonaws.com"))
        worker_task_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan",
                     "dynamodb:BatchGetItem", "dynamodb:PutItem", "dynamodb:UpdateItem",
                     "dynamodb:BatchWriteItem"],
            resources=[f"arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-*"]))
        # The wildcard above covers {prefix}-event-catalog, which decides what alerts drivers
        # get; the simulator only reads it (event_catalog_driver.py, event_catalog_loader.py).
        # issues/2026-12-08-catalog-write-and-flink-role-grants/
        worker_task_role.add_to_policy(iam.PolicyStatement(
            sid="DenyEventCatalogWrite",
            effect=iam.Effect.DENY,
            actions=EVENT_CATALOG_WRITE_ACTIONS,
            resources=[f"arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-event-catalog"]))
        worker_task_role.add_to_policy(iam.PolicyStatement(
            actions=["iot:Publish", "iot:Connect", "iot:DescribeEndpoint"],
            resources=["*"]))
        # OTA (spec 2026-12-10-sdv-ota-v1a, S12, D29): only OtaStack's sync role publishes offers and
        # only its API and status roles write the campaigns table. The simulator publishes car
        # telemetry/command-response topics and never an offer, and never writes OTA campaigns, so
        # unconditioned Denies remove exactly those from the wildcards above (D26 C1.3).
        worker_task_role.add_to_policy(iam.PolicyStatement(
            sid="DenyOtaOfferPublish",
            effect=iam.Effect.DENY,
            actions=["iot:Publish"],
            resources=[f"arn:aws:iot:{self.region}:{self.account}:{OFFER_TOPIC_RESOURCE}"]))
        worker_task_role.add_to_policy(iam.PolicyStatement(
            sid="DenyOtaCampaignsWrite",
            effect=iam.Effect.DENY,
            actions=list(DDB_WRITE_ACTIONS),
            resources=[f"arn:aws:dynamodb:{self.region}:{self.account}:table/{campaigns_table_name(stage)}"]))
        # Security cycle 1 W1: only the OTA API writes the software bundles and catalog tables.
        worker_task_role.add_to_policy(iam.PolicyStatement(
            sid="DenyOtaSoftwareTablesWrite",
            effect=iam.Effect.DENY,
            actions=list(DDB_WRITE_ACTIONS),
            resources=[f"arn:aws:dynamodb:{self.region}:{self.account}:table/{name}"
                       for name in (sw_bundles_table_name(stage), sw_catalog_table_name(stage))]))
        worker_task_role.add_to_policy(iam.PolicyStatement(
            actions=[
                # Used by live simulation (route+search) and the historical
                # data injector (CreateMap/RouteCalculator/PlaceIndex on first
                # run; Describe* for idempotency; Search* for address lookup).
                "geo:CalculateRoute",
                "geo:SearchPlaceIndexForPosition",
                "geo:SearchPlaceIndexForText",
                "geo:GetMap*",
                "geo:DescribeMap",
                "geo:DescribeRouteCalculator",
                "geo:DescribePlaceIndex",
                "geo:CreateMap",
                "geo:CreateRouteCalculator",
                "geo:CreatePlaceIndex",
                "geo:ListMaps",
                "geo:ListRouteCalculators",
                "geo:ListPlaceIndexes",
            ],
            resources=[f"arn:aws:geo:{self.region}:{self.account}:*"]))
        worker_task_role.add_to_policy(iam.PolicyStatement(
            actions=["sts:GetCallerIdentity"], resources=["*"]))

        # ── SOVD S3 write grant (spec 2026-09-01-cms-remote-diagnostics-sovd § Interfaces)
        # The sidecar's _handle_sovd uploads oversized payloads (> 80 KB) to the SOVD
        # responses bucket via task-role credentials. Without this grant, boto3 raises
        # AccessDenied and the sidecar falls back to inline MQTT — which then exceeds the
        # MQTT payload limit for large full-scan responses.
        #
        # ARN is constructed by string pattern (same as commands_stack.py) to avoid a
        # cross-stack reference that would risk a cyclic dependency between SimulationStack
        # and CommandsStack. The bucket may not exist at simulation stack deploy time if
        # CommandsStack hasn't been deployed yet — that's fine; the grant is definitional
        # and s3:PutObject on a non-existent ARN is a no-op until the bucket is created.
        #
        # Path-restriction: the spec prefers ${aws:PrincipalTag/VIN}/* scoping. This stack
        # does NOT tag ECS tasks with a VIN attribute (tasks are shared-pool workers; VIN
        # is only known at request dispatch time, not at task launch). Therefore the grant
        # scopes to the full bucket (prefix/*). The security control remains HARD GATE 1
        # (task role, no long-lived access keys) — the task role is the boundary; without
        # it the sidecar cannot reach S3 at all. VIN-scoped path restriction is recorded
        # as a follow-on improvement; see decisions.md § 2026-09-01 Task 5.2.
        _sovd_responses_bucket_name = (
            f"{prefix}-storage-sovd-responses-{self.region}-{self.account}"
        )
        worker_task_role.add_to_policy(iam.PolicyStatement(
            actions=["s3:PutObject"],
            resources=[
                f"arn:aws:s3:::{_sovd_responses_bucket_name}/*",
            ]))

        # ── Worker Task Definition ───────────────────────────────────────
        worker_task_def = ecs.FargateTaskDefinition(self, "WorkerTaskDef",
            family=f"{prefix}-sim-worker",
            cpu=512, memory_limit_mib=1024,
            task_role=worker_task_role, execution_role=exec_role,
            runtime_platform=ecs.RuntimePlatform(
                cpu_architecture=ecs.CpuArchitecture.ARM64,
                operating_system_family=ecs.OperatingSystemFamily.LINUX,
            ))

        worker_task_def.add_container("worker",
            image=image,
            command=["python3", "realtime_telemetry_simulator.py"],
            logging=ecs.LogDrivers.aws_logs(stream_prefix="worker",
                                            log_group=worker_log_group),
            environment={
                "AWS_REGION": self.region,
                "DEPLOYMENT_STAGE": stage,
                "ROUTE_CALCULATOR_NAME": f"{prefix}-ui-route-calculator",
                # SOVD: bucket name so the sidecar can construct the S3 key at runtime.
                # The sidecar uses task-role credentials for PutObject (no access keys).
                "SOVD_RESPONSES_BUCKET": _sovd_responses_bucket_name,
            })

        # ── Simulations DDB table (state tracking) ───────────────────────

        # ── EC2 Capacity Provider for FWE mode (needs NET_ADMIN for vcan) ──
        from aws_cdk import aws_autoscaling as autoscaling

        # Instance role — the host metrics sampler installed below publishes with
        # this profile's credentials. PutMetricData has no resource-level scoping,
        # so the grant is namespace-conditioned: the FWE task uses HOST networking,
        # which means any container on this host can reach the instance role, and
        # this must not become a general metric-write capability.
        # Spec 2026-09-28-fwe-host-isotp-leak D2.
        fwe_instance_role = iam.Role(self, "FweInstanceRole",
            role_name=f"{prefix}-simulation-fwe-instance-role-{self.region}",
            assumed_by=iam.ServicePrincipal("ec2.amazonaws.com"),
            managed_policies=[
                iam.ManagedPolicy.from_aws_managed_policy_name(
                    "service-role/AmazonEC2ContainerServiceforEC2Role"),
            ])
        fwe_instance_role.add_to_policy(iam.PolicyStatement(
            sid="FweHostMetricsPublish",
            actions=["cloudwatch:PutMetricData"],
            resources=["*"],
            conditions={"StringEquals": {
                "cloudwatch:namespace": _FWE_HOST_METRIC_NAMESPACE}},
        ))

        fwe_user_data = ec2.UserData.for_linux()
        fwe_user_data.add_commands(
            "# Install CAN/vcan kernel modules",
            "dnf install -y kernel-modules-extra 2>/dev/null || yum install -y kernel-modules-extra 2>/dev/null || true",
            "modprobe can 2>/dev/null || true",
            "modprobe can_raw 2>/dev/null || true",
            "modprobe vcan 2>/dev/null || true",
            # mtu 72 = CAN FD (64-byte frames), set before `up` (vcan refuses an MTU change
            # while up). Spec 2026-12-10-one-cloud-connection-per-car D3 / R2; one_cloud only, so
            # the default user data (and launch template) is unchanged.
            "for i in $(seq 0 9); do ip link add dev vcan$i type vcan 2>/dev/null || true; "
            + _VCAN_MTU_STEP[one_cloud] + "ip link set vcan$i up 2>/dev/null || true; done",
            # ── Build + load can-isotp kernel module (CP9 requirement) ──
            # FWE's ISOTPOverCANSenderReceiver calls
            # socket(PF_CAN, SOCK_DGRAM, CAN_ISOTP) which requires the Linux
            # can-isotp kernel module. AL2023 for aarch64 does NOT ship it:
            # - The in-tree /net/can/isotp.c exists in the kernel source
            #   since Linux 5.10, but AL2023 builds with CONFIG_CAN_ISOTP=n
            #   so the module is not compiled into /lib/modules.
            # - The hartkopp out-of-tree driver (upstream of the in-tree
            #   version) has a `#error No need to compile this out-of-tree
            #   driver` guard for kernels ≥5.10 that prevents it from
            #   building, and an API drift on `skb_recv_datagram` that
            #   changed signature between 5.18 and 6.1.
            #
            # Workaround: clone the hartkopp driver, patch out the `#error`
            # guard, fix the `skb_recv_datagram` call to match the 6.1
            # signature (3 args instead of 4), then build + load.
            #
            # Without can-isotp, FWE logs
            #   "Failed to create the ISOTP rx id XXX to IF:vcan0 Error: Protocol not supported"
            # every DTC_QUERY cycle and never dispatches any UDS frames.
            # Our Python responder (uds_dtc_responder.py) doesn't need the
            # module — it uses user-space ISO-TP via python-can + can-isotp
            # pip packages — but FWE does.
            #
            # All failures are non-fatal (`|| true`): the instance still
            # joins the ECS cluster, only UDS-DTC sims break.
            "echo '[can-isotp] Installing build prereqs...'",
            "dnf install -y gcc make git \"kernel-devel-$(uname -r)\" 2>&1 | tail -3 || true",
            "echo '[can-isotp] Cloning hartkopp/can-isotp...'",
            "git clone --depth 1 https://github.com/hartkopp/can-isotp /opt/can-isotp 2>&1 | tail -3 || true",
            # Patch 1: remove the #error guard that refuses to compile on kernels ≥5.10.
            # We WANT to compile it because AL2023 built the kernel without CONFIG_CAN_ISOTP.
            "sed -i 's|^#error No need to compile this out-of-tree driver.*$||' /opt/can-isotp/net/can/isotp.c || true",
            # Patch 2: skb_recv_datagram() lost its `noblock` arg after kernel 5.18.
            # Change the 4-arg call to a 3-arg call.
            "sed -i 's|skb_recv_datagram(sk, flags, noblock, &ret)|skb_recv_datagram(sk, flags, \\&ret)|' /opt/can-isotp/net/can/isotp.c || true",
            # Patch 3: newer AL2023 6.1 kernels (seen on 6.1.186-228.374) dropped `skbcnt`
            # from struct can_skb_priv, so the driver's one assignment to it no longer
            # compiles and the module is never built. Delete that assignment only when this
            # kernel's header lacks the field. Issue
            # 2026-09-26-fwe-host-can-isotp-build-fails-uds-dtc-injection-dead.
            "grep -q skbcnt \"/usr/src/kernels/$(uname -r)/include/linux/can/skb.h\" || "
            "sed -i '/can_skb_prv(skb)->skbcnt = 0;/d' /opt/can-isotp/net/can/isotp.c || true",
            "echo '[can-isotp] Building module...'",
            "(cd /opt/can-isotp && make) 2>&1 | tail -5 || true",
            "echo '[can-isotp] Installing into /lib/modules...'",
            "mkdir -p \"/lib/modules/$(uname -r)/extra\" && "
            "cp /opt/can-isotp/net/can/can-isotp.ko \"/lib/modules/$(uname -r)/extra/\" 2>&1 || true",
            "depmod -a || true",
            "echo '[can-isotp] Loading module...'",
            "modprobe can-isotp 2>&1 || true",
            "# Final sanity check — print whether the module loaded",
            "if lsmod | grep -q can_isotp; then "
            "    echo '[can-isotp] ✓ can-isotp kernel module loaded successfully'; "
            "else "
            "    echo '[can-isotp] ✗ can-isotp load FAILED — FWE UDS-DTC simulations will not work on this instance'; "
            "fi",
            # ── Reboot-persistence (issue 2026-06-19-cms-prod-fwe-host-vcan-missing) ──
            # cloud-init user-data is one-shot (first boot only). Without this, an
            # in-place reboot of the FWE host loses vcan0-9 and FWE hangs at
            # "waiting for vcan0". Install a modules-load.d drop-in (loads the CAN
            # modules on every boot) + a systemd oneshot unit (recreates vcan0-9 on
            # every boot). The can-isotp .ko built above persists in
            # /lib/modules/.../extra, so modules-load.d can reload it after reboot.
            "printf 'can\\ncan_raw\\nvcan\\ncan-isotp\\n' > /etc/modules-load.d/cms-can.conf",
            "printf '%s\\n' "
            "'[Unit]' "
            "'Description=CMS create vcan0-9 virtual CAN interfaces' "
            "'After=systemd-modules-load.service' "
            "'Wants=systemd-modules-load.service' "
            "'[Service]' "
            "'Type=oneshot' "
            "'RemainAfterExit=yes' "
            "'ExecStart=/usr/bin/sh -c \"for i in 0 1 2 3 4 5 6 7 8 9; do ip link add dev vcan$i type vcan 2>/dev/null || true; "
            + _VCAN_MTU_STEP[one_cloud] + "ip link set vcan$i up 2>/dev/null || true; done\"' "
            "'[Install]' "
            "'WantedBy=multi-user.target' "
            "> /etc/systemd/system/cms-vcan.service",
            "systemctl daemon-reload 2>/dev/null || true",
            "systemctl enable --now cms-vcan.service 2>/dev/null || true",
            # ── Host metrics sampler (spec 2026-09-28-fwe-host-isotp-leak D2) ──
            # Nothing watched host memory, which is why the ISO-TP leak
            # (issues/2026-08-04-can-rcvlist-orphaned-filter-leak/) filled the kernel
            # and stopped UDS fault injection in silence while ECS reported the host
            # and its tasks healthy.
            #
            # Why not the CloudWatch agent: its metrics carry an InstanceId dimension,
            # and the daily host refresh changes that value every day, so a static
            # alarm stops matching its own metric. It also cannot read /proc/modules
            # or the CAN receive lists, which are what make the leak visible before
            # the host is already full.
            #
            # Dimension is the cluster name — static across refreshes.
            # CanIsotpSockets is the can_isotp module refcount, which equals the
            # number of bound ISO-TP sockets FWE holds open; CanRcvlistEntries counts
            # kernel CAN receive filters. Both are the acceptance measurement for the
            # Patch 4 fix in Dockerfile.fwe.
            #
            # CpuBusyPercent (spec 2026-12-07-fwe-realistic-bus-switch § F L2): the
            # busy share of all CPUs since the previous run, one minute apart, from
            # /proc/stat's aggregate line (busy = total - idle - iowait). It carries
            # an InstanceId dimension because L2 measures each host separately; no
            # alarm watches it, so the daily refresh changing that value is harmless.
            # The six metrics above keep the static ClusterName-only dimension.
            "cat > /usr/local/bin/cms-fwe-host-metrics <<'CMSEOF'\n"
            "#!/bin/sh\n"
            "# Publish FWE host memory, CAN socket and CPU metrics. Installed by the\n"
            "# FWE launch template user data (deployment/stacks/simulation_stack.py).\n"
            "set -u\n"
            f"NS='{_FWE_HOST_METRIC_NAMESPACE}'\n"
            f"CLUSTER='{prefix}-simulation'\n"
            f"REGION='{self.region}'\n"
            "PROC_STAT=/proc/stat\n"
            "CPU_STATE=/run/cms-fwe-host-metrics.cpu\n"
            "IID_FILE=/var/lib/cloud/data/instance-id\n"
            # CPU counters first, so the interval is the timer's minute. The first
            # run after boot has no previous counters (/run is tmpfs) and publishes
            # no CPU line rather than a since-boot average.
            "cpu_now=$(awk '$1==\"cpu\"{printf \"%.0f %.0f\\n\", "
            "$2+$3+$4+$5+$6+$7+$8+$9, $5+$6; exit}' \"$PROC_STAT\" 2>/dev/null)\n"
            "cpu_prev=$(cat \"$CPU_STATE\" 2>/dev/null)\n"
            "case \"$cpu_prev\" in *[!0-9\\ ]*) cpu_prev='' ;; esac\n"
            "[ -n \"$cpu_now\" ] && printf '%s\\n' \"$cpu_now\" > \"$CPU_STATE\"\n"
            "cpu_pct=''\n"
            "if [ -n \"$cpu_now\" ] && [ -n \"$cpu_prev\" ]; then\n"
            "  cpu_pct=$(printf '%s %s\\n' \"$cpu_prev\" \"$cpu_now\" | awk "
            "'NF==4 {dt=$3-$1; di=$4-$2; "
            "if (dt>0 && di>=0 && di<=dt) printf \"%.2f\", (dt-di)/dt*100}')\n"
            "fi\n"
            # The instance ID goes into the metric JSON, so only i- plus 8-17 hex
            # characters is accepted (no quote or newline can reach the document).
            "iid=$(cat \"$IID_FILE\" 2>/dev/null)\n"
            "case \"$iid\" in i-*) iid_hex=${iid#i-} ;; *) iid_hex='' ;; esac\n"
            "case \"$iid_hex\" in ''|*[!0-9a-f]*) iid='' ;; esac\n"
            "[ ${#iid_hex} -ge 8 ] && [ ${#iid_hex} -le 17 ] || iid=''\n"
            "mem_total=$(awk '/^MemTotal:/{print $2}' /proc/meminfo)\n"
            "mem_avail=$(awk '/^MemAvailable:/{print $2}' /proc/meminfo)\n"
            "sunreclaim=$(awk '/^SUnreclaim:/{print $2}' /proc/meminfo)\n"
            "[ -n \"$mem_total\" ] && [ \"$mem_total\" -gt 0 ] || exit 0\n"
            "mem_pct=$(awk -v a=\"$mem_avail\" -v t=\"$mem_total\" "
            "'BEGIN{printf \"%.2f\", (a/t)*100}')\n"
            "isotp_refs=$(awk '$1==\"can_isotp\"{print $3}' /proc/modules)\n"
            "if [ -z \"$isotp_refs\" ]; then isotp_loaded=0; isotp_refs=0; "
            "else isotp_loaded=1; fi\n"
            "rcv=0\n"
            "for f in sff eff all; do\n"
            "  [ -r \"/proc/net/can/rcvlist_$f\" ] || continue\n"
            "  n=$(awk '$1 ~ /^vcan/ {c++} END{print c+0}' \"/proc/net/can/rcvlist_$f\")\n"
            "  rcv=$((rcv + n))\n"
            "done\n"
            "d=\"[{\\\"Name\\\":\\\"ClusterName\\\",\\\"Value\\\":\\\"$CLUSTER\\\"}]\"\n"
            "cpu_line=''\n"
            "if [ -n \"$cpu_pct\" ] && [ -n \"$iid\" ]; then\n"
            "  dh=\"[{\\\"Name\\\":\\\"ClusterName\\\",\\\"Value\\\":\\\"$CLUSTER\\\"},"
            "{\\\"Name\\\":\\\"InstanceId\\\",\\\"Value\\\":\\\"$iid\\\"}]\"\n"
            "  cpu_line=\",{\\\"MetricName\\\":\\\"CpuBusyPercent\\\",\\\"Dimensions\\\":$dh,"
            "\\\"Unit\\\":\\\"Percent\\\",\\\"Value\\\":$cpu_pct}\"\n"
            "fi\n"
            "tmp=$(mktemp)\n"
            "cat > \"$tmp\" <<JSONEOF\n"
            "[\n"
            " {\"MetricName\":\"MemAvailablePercent\",\"Dimensions\":$d,"
            "\"Unit\":\"Percent\",\"Value\":$mem_pct},\n"
            " {\"MetricName\":\"MemAvailable\",\"Dimensions\":$d,"
            "\"Unit\":\"Kilobytes\",\"Value\":$mem_avail},\n"
            " {\"MetricName\":\"SUnreclaim\",\"Dimensions\":$d,"
            "\"Unit\":\"Kilobytes\",\"Value\":$sunreclaim},\n"
            " {\"MetricName\":\"CanIsotpLoaded\",\"Dimensions\":$d,"
            "\"Unit\":\"None\",\"Value\":$isotp_loaded},\n"
            " {\"MetricName\":\"CanIsotpSockets\",\"Dimensions\":$d,"
            "\"Unit\":\"Count\",\"Value\":$isotp_refs},\n"
            " {\"MetricName\":\"CanRcvlistEntries\",\"Dimensions\":$d,"
            "\"Unit\":\"Count\",\"Value\":$rcv}$cpu_line\n"
            "]\n"
            "JSONEOF\n"
            # Keep the publish error: a missing aws binary, an IAM denial and a
            # malformed metric body all otherwise present identically to a
            # genuinely low-memory host, because all three produce absent
            # datapoints. Written POSIX-safely — no PIPESTATUS, this is /bin/sh.
            "err=$(mktemp)\n"
            "aws cloudwatch put-metric-data --region \"$REGION\" --namespace \"$NS\" "
            "--metric-data \"file://$tmp\" >/dev/null 2>\"$err\"\n"
            "rc=$?\n"
            "if [ \"$rc\" -ne 0 ] || [ -s \"$err\" ]; then\n"
            "  logger -t cms-fwe-host-metrics -p daemon.err "
            "\"put-metric-data rc=$rc: $(tr '\\n' ' ' < \"$err\" | cut -c1-400)\"\n"
            "fi\n"
            "rm -f \"$tmp\" \"$err\"\n"
            "exit $rc\n"
            "CMSEOF",
            "chmod 0755 /usr/local/bin/cms-fwe-host-metrics",
            "printf '%s\\n' "
            "'[Unit]' "
            "'Description=CMS publish FWE host memory, CAN socket and CPU metrics' "
            "'[Service]' "
            "'Type=oneshot' "
            "'ExecStart=/usr/local/bin/cms-fwe-host-metrics' "
            "> /etc/systemd/system/cms-fwe-host-metrics.service",
            # Every minute on the minute (was every 5 minutes): CpuBusyPercent is the
            # busy share since the previous run, and L2 needs one-minute datapoints.
            "printf '%s\\n' "
            "'[Unit]' "
            "'Description=CMS FWE host metrics every minute' "
            "'[Timer]' "
            "'OnCalendar=*-*-* *:*:00' "
            "'AccuracySec=1s' "
            "'[Install]' "
            "'WantedBy=timers.target' "
            "> /etc/systemd/system/cms-fwe-host-metrics.timer",
            "systemctl daemon-reload 2>/dev/null || true",
            "systemctl enable --now cms-fwe-host-metrics.timer 2>/dev/null || true",
        )

        # Instance sizing — issue 2026-08-04-fwe-remote-commands-not-actuating § D5 +
        # spec 2026-08-04-cms-vehicle-trip-lifecycle-split § Capacity:
        #
        # The t4g.small (1846 MB) wedged with ~1.2 GB unreclaimable kernel slab (CAN/vcan
        # caches from 47 days of accumulated leaked interfaces), leaving only 89 MB
        # available. Container RSS was trivial (~200 MB total for 3 agents + ecs-agent).
        #
        # This spec adds a vehicle-ecu sidecar per agent, so the target headcount is
        # N agents + N sidecars.  Observed RSS: fwe-agent 27–145 MB; sidecar (Python
        # presence loop, unmeasured) estimated ~128 MB conservatively.  Per-vehicle pair
        # soft reservation = 256 MB; hard limit = 512 MB.
        #
        # t4g.medium: 2 vCPU, ~3686 MB OS-reported (EC2 reserves ~410 MB from the
        #   4096 MB nominal for EFI, ACPI tables, and DMA; t4g.small reports 1846 MB
        #   out of 2048 nominal — same ~90% ratio extrapolated to medium)
        #   3 vehicle pairs × 256 MB reservation   =   768 MB
        #   ecs-agent                               ≈    22 MB
        #   kernel baseline (non-slab)              ≈   300 MB
        #   headroom for slab accumulation          ≈  2596 MB  (> 2× the observed 1.2 GB)
        #
        # t4g.small (1846 MB) is too small even before sidecars once slab starts growing;
        # t4g.large (8 GB) over-provisions for 3 staging vehicles — medium is the fit.
        fwe_launch_template = ec2.LaunchTemplate(self, "FweLaunchTemplate",
            instance_type=ec2.InstanceType("t4g.medium"),
            machine_image=ecs.EcsOptimizedImage.amazon_linux2023(hardware_type=ecs.AmiHardwareType.ARM),
            security_group=worker_sg,
            user_data=fwe_user_data,
            role=fwe_instance_role,
        )

        fwe_asg = autoscaling.AutoScalingGroup(self, "FweASG",
            vpc=vpc,
            launch_template=fwe_launch_template,
            min_capacity=1,
            max_capacity=3,
            # desired_capacity is intentionally omitted: setting it causes CloudFormation
            # to reset the ASG to 1 on every `cdk deploy cms-staging-simulation`, bouncing
            # any running FWE agent tasks and silently killing telemetry. Managed scaling
            # (AsgCapacityProvider) owns the live desired count; min_capacity=1 keeps a
            # warm instance without resetting it. See spec
            # 2026-06-18-cms-fwe-decoder-manifest-bucket-resolution WS3.
            #
            # Host recycling — issue 2026-08-04-fwe-remote-commands-not-actuating § D5:
            # The staging host accumulated ~1.2 GB of unreclaimable kernel slab over 47 days
            # (CAN/vcan slab caches, not container memory) and wedged with only 89 MB
            # available. No code in this stack recycles the host autonomously, so it can
            # drift indefinitely. MaxInstanceLifetime forces a drain-and-replace cycle so
            # the kernel footprint cannot accumulate past this bound. 7 days is short enough
            # to self-heal weekly while being long enough that the AsgCapacityProvider can
            # drain and replace without disrupting active agent tasks.
            max_instance_lifetime=Duration.days(7),
        )

        capacity_provider = ecs.AsgCapacityProvider(self, "FweCapacityProvider",
            auto_scaling_group=fwe_asg,
            enable_managed_scaling=True,
            enable_managed_termination_protection=False,
        )
        cluster.add_asg_capacity_provider(capacity_provider)

        # FWE log groups
        fwe_log_group = logs.LogGroup(self, "FweLogs",
            log_group_name=f"/ecs/{prefix}/fwe-agent",
            retention=logs.RetentionDays.TWO_WEEKS,
            removal_policy=RemovalPolicy.DESTROY)
        fwe_sim_log_group = logs.LogGroup(self, "FweSimLogs",
            log_group_name=f"/ecs/{prefix}/fwe-simulator",
            retention=logs.RetentionDays.TWO_WEEKS,
            removal_policy=RemovalPolicy.DESTROY)

        # ── FWE car task role (spec 2026-12-10-one-cloud-connection-per-car D10) ──
        # The FWE task's own role, not the MQTT Direct worker's. Every container on an
        # EC2/HOST task shares it (cert-init, fwe-agent, vehicle-ecu), so it carries only
        # what those three call: cert-init's secret read, the vehicle-ecu harness's
        # DynamoDB/Location calls, and the ECS reads for vcan ownership. No iot:* (FWE
        # and the sidecar never use IAM-signed IoT), no s3:* (large SOVD responses go
        # inline, D6), no Scan on vehicles/drivers, no table/<prefix>-* wildcard.
        # Logs go through the awslogs driver (execution role); sts:GetCallerIdentity needs
        # no grant; nothing in these containers calls PutMetricData.
        # Built only with one_cloud; off, the fwe-agent task keeps the MQTT Direct worker role.
        # The same statements also make the meridian-tcu-agent family's own role (below), whose
        # sidecar runs the same --presence-local loop; that role is built in both shapes.
        def _add_car_task_statements(role: iam.Role) -> None:
            _ddb_table_arn = f"arn:aws:dynamodb:{self.region}:{self.account}:table"
            _vehicles_table_arn = f"{_ddb_table_arn}/{prefix}-storage-vehicles"
            # Only the harness attributes, D10. One statement per action: Select (GetItem)
            # and ReturnValues (UpdateItem) always have a value on the action that takes them
            # and none on the other, so StringEquals on both in one statement denies both
            # (docs/tech.md § "One cloud connection per car" § 10).
            _harness_attributes = ["vehicleId", "tripIntent", "faultState"]
            role.add_to_policy(iam.PolicyStatement(
                sid="FweCarVehiclesGetHarnessAttributes",
                actions=["dynamodb:GetItem"],
                resources=[_vehicles_table_arn],
                conditions={
                    "ForAllValues:StringEquals": {"dynamodb:Attributes": _harness_attributes},
                    "StringEquals": {"dynamodb:Select": "SPECIFIC_ATTRIBUTES"},
                }))
            role.add_to_policy(iam.PolicyStatement(
                sid="FweCarVehiclesUpdateHarnessAttributes",
                actions=["dynamodb:UpdateItem"],
                resources=[_vehicles_table_arn],
                conditions={
                    "ForAllValues:StringEquals": {"dynamodb:Attributes": _harness_attributes},
                    "StringEquals": {"dynamodb:ReturnValues": "NONE"},
                }))
            role.add_to_policy(iam.PolicyStatement(
                sid="FweCarSimulationsUpdate",
                actions=["dynamodb:UpdateItem"],
                resources=[f"{_ddb_table_arn}/{prefix}-simulations"]))
            role.add_to_policy(iam.PolicyStatement(
                sid="FweCarCatalogScan",
                actions=["dynamodb:Scan"],
                resources=[f"{_ddb_table_arn}/{prefix}-event-catalog",
                           f"{_ddb_table_arn}/{prefix}-signal-catalog"]))
            role.add_to_policy(iam.PolicyStatement(
                sid="FweCarChargingSessions",
                actions=["dynamodb:PutItem", "dynamodb:GetItem"],
                resources=[f"{_ddb_table_arn}/{prefix}-storage-charging-sessions"]))
            role.add_to_policy(iam.PolicyStatement(
                sid="FweCarCalculateRoute",
                actions=["geo:CalculateRoute"],
                resources=[f"arn:aws:geo:{self.region}:{self.account}"
                           f":route-calculator/{prefix}-ui-route-calculator"]))
            # cert-init (D9; residual risk accepted, decisions.md answer G): resource pinned exactly.
            role.add_to_policy(iam.PolicyStatement(
                sid="FweAgentCertInitSecretRead",
                actions=["secretsmanager:GetSecretValue"],
                resources=[
                    f"arn:aws:secretsmanager:{self.region}:{self.account}"
                    f":secret:cms/{stage}/vehicle-cert/*"
                ]))
            # vcan ownership introspection; ListTasks/DescribeTasks take no resource ARN, so
            # "*" with the cluster condition (same grant as on the worker role below).
            role.add_to_policy(iam.PolicyStatement(
                sid="FweAgentEcsReadForVcanOwnership",
                actions=["ecs:ListTasks", "ecs:DescribeTasks"],
                resources=["*"],
                conditions={"ArnEquals": {"ecs:cluster": cluster.cluster_arn}}))

        fwe_car_task_role = None
        if one_cloud:
            fwe_car_task_role = iam.Role(self, "FweCarTaskRole",
                role_name=f"{prefix}-fwe-car-task-role-{self.region}",
                assumed_by=iam.ServicePrincipal("ecs-tasks.amazonaws.com"))
            _add_car_task_statements(fwe_car_task_role)

        # ── FWE Agent Task Definition (long-lived, EC2, HOST network) ─────
        # Campaign Python scripts (spec 2026-12-23-fwe-python-custom-functions D6): configure-fwe.sh reads these
        # from the environment and writes credentialsProvider, scriptEngine and micropython into the agent config.
        # An agent built without MicroPython ignores all three. Names come from stacks/campaign_scripts.py; the
        # resources live in the fleetwise stack. Set whatever features.python_custom_functions says: that flag gates
        # the cloud side (API and Flink refuse python campaigns when it is off), not the agent config.
        creds_endpoint_cr = cr.AwsCustomResource(
            self, "IoTCredentialsEndpointCR",
            on_create=cr.AwsSdkCall(
                service="IoT", action="describeEndpoint",
                parameters={"endpointType": "iot:CredentialProvider"},
                physical_resource_id=cr.PhysicalResourceId.of("IoTCredentialsEndpoint"),
            ),
            policy=cr.AwsCustomResourcePolicy.from_sdk_calls(
                resources=cr.AwsCustomResourcePolicy.ANY_RESOURCE,
            ),
        )
        fwe_script_engine_env = {
            "CREDS_ENDPOINT_URL": creds_endpoint_cr.get_response_field("endpointAddress"),
            "CREDS_ROLE_ALIAS": campaign_scripts.role_alias_name(stage),
            "SCRIPT_ENGINE_BUCKET_NAME": campaign_scripts.bucket_name(stage, self.region, self.account),
            "SCRIPT_ENGINE_BUCKET_REGION": self.region,
            "SCRIPT_ENGINE_BUCKET_OWNER": self.account,
            "ENABLE_MICROPYTHON": "true",
        }

        fwe_agent_task_def = ecs.Ec2TaskDefinition(self, "FweAgentTaskDef",
            family=f"{prefix}-fwe-agent",
            network_mode=ecs.NetworkMode.HOST,
            task_role=fwe_car_task_role if one_cloud else worker_task_role,
            execution_role=exec_role,
        )

        # FWE agent image. DEFAULT (SIM_IMAGE_MODE=published): pulled from the
        # AWS Solutions public ECR registry (cms-fwe-agent) — no local builder.
        # SIM_IMAGE_MODE=asset: built from services/simulation/Dockerfile.fwe as a
        # CDK container asset so Dockerfile.fwe changes (e.g. --with-uds-dtc-example)
        # propagate to the task def atomically on cdk deploy. ARM64 on both paths
        # (FweASG uses t4g.medium / Graviton). See docs/FWE_UDS_DTC_BUILD.md.
        #
        # Spec 2026-12-10-one-cloud-connection-per-car D21/T4.4: the published path names the
        # SDV-built agent image (FWE + cms-vehicle-services) by digest, from
        # _sim_image_config.SDV_FWE_AGENT_IMAGE_DIGEST. While that is the placeholder, an error
        # annotation makes `cdk synth`/`cdk deploy` fail (SIM_IMAGE_ALLOW_STALE does not bypass
        # it). The asset path still builds CMS's Dockerfile.fwe (dev only: no extension in it).
        # Off (default): today's cms-fwe-agent image, published or asset, unchanged.
        if not one_cloud or get_sim_image_mode(os.environ, FWE_AGENT_IMAGE_NAME) == SIM_IMAGE_MODE_ASSET:
            fwe_agent_image = _resolve_sim_container_image(
                FWE_AGENT_IMAGE_NAME, "Dockerfile.fwe"
            )
            _sdv_refusal = None
        else:
            fwe_agent_image = ecs.ContainerImage.from_registry(
                resolve_sdv_fwe_agent_image_ref(os.environ)
            )
            _sdv_refusal = sdv_fwe_agent_digest_refusal()
        if _sdv_refusal is not None:
            Annotations.of(fwe_agent_task_def).add_error(_sdv_refusal)

        fwe_agent = fwe_agent_task_def.add_container("fwe-agent",
            image=fwe_agent_image,
            memory_limit_mib=512,
            memory_reservation_mib=256,
            essential=True,
            stop_timeout=Duration.seconds(30),
            logging=ecs.LogDrivers.aws_logs(stream_prefix="fwe", log_group=fwe_log_group),
            entry_point=["sh", "-c"],
            command=[
                "echo 'precedence ::ffff:0:0/96 100' > /etc/gai.conf && "
                "if [ -w /proc/sys/net/ipv6/conf/all/disable_ipv6 ]; then echo 1 > /proc/sys/net/ipv6/conf/all/disable_ipv6; fi && "
                "mkdir -p /etc/aws-iot-fleetwise /var/aws-iot-fleetwise && "
                "rm -rf /var/aws-iot-fleetwise/FWE_Persistency && "
                # cert-init (D2) writes certificate.pem and private-key.key to
                # the tmpfs volume at /run/cms-vehicle-cert before this container
                # starts (DependsOn cert-init SUCCESS).  No echo of credentials here.
                "/usr/bin/configure-fwe.sh "
                "--input-config-file /usr/share/aws-iot-fleetwise/static-config.json "
                "--output-config-file /etc/aws-iot-fleetwise/config-0.json "
                "--vehicle-name \"$VEHICLE_NAME\" "
                "--endpoint-url \"$ENDPOINT_URL\" "
                "--can-bus0 $CAN_BUS0 "
                "--certificate-file /run/cms-vehicle-cert/certificate.pem "
                "--private-key-file /run/cms-vehicle-cert/private-key.key "
                "--persistency-path /var/aws-iot-fleetwise/ "
                "--log-level Trace && "
                # Set custom topic prefix for FleetWise topics (CampaignSyncProcessor uses this)
                "jq '.staticConfig.mqttConnection.iotFleetWiseTopicPrefix=\"cms/fleetwise/\"' "
                "/etc/aws-iot-fleetwise/config-0.json > /tmp/config.json && "
                "mv /tmp/config.json /etc/aws-iot-fleetwise/config-0.json && "
                # Set custom commands topic prefix (not using IoT Core commands feature)
                "jq '.staticConfig.mqttConnection.commandsTopicPrefix=\"cms/commands/\"' "
                "/etc/aws-iot-fleetwise/config-0.json > /tmp/config.json && "
                "mv /tmp/config.json /etc/aws-iot-fleetwise/config-0.json && "
                # Redirect jobs/shadow prefixes away from $aws/things (not used, prevents errors)
                "jq '.staticConfig.mqttConnection.jobsTopicPrefix=\"cms/jobs/\" | "
                ".staticConfig.mqttConnection.deviceShadowTopicPrefix=\"cms/shadow/\"' "
                "/etc/aws-iot-fleetwise/config-0.json > /tmp/config.json && "
                "mv /tmp/config.json /etc/aws-iot-fleetwise/config-0.json && "
                # Clean sessions (no persistent session)
                "jq '.staticConfig.mqttConnection.sessionExpiryIntervalSeconds=0' "
                "/etc/aws-iot-fleetwise/config-0.json > /tmp/config.json && "
                "mv /tmp/config.json /etc/aws-iot-fleetwise/config-0.json && "
                # Inject exampleUDSInterface with 9 ECUs (CP6). configure-fwe.sh has
                # a --uds-dtc-example-interface flag that produces only 2 ECUs
                # (ECM + TCM); we need 9 for the demo (one per DTC-carrying ECU
                # grouping in the handoff: BRAKE / ENGINE / POWERTRAIN / PCM /
                # COMM / BATTERY_HV / BATTERY_12V / EVAP / BODY).
                #
                # targetAddress values (0x01..0x09) are integers parseable via
                # std::stoi (FWE's ExampleUDSInterface.cpp uses int matching,
                # not string matching). The `custom_decoding_id` on each CP3
                # CustomDecodingSignal is "ECU1".."ECU9" but that's just a
                # label; DTC_QUERY params[0] carries the integer ECU address
                # emitted by CP8's Lambda.
                #
                # physicalRequestID / physicalResponseID match CP2's
                # uds_dtc_responder.py short-form mapping: OBD-II physical-
                # addressing block 0x7E0..0x7E7 (req) paired with 0x7E8..0x7EF
                # (resp). functionalAddress=0x7DF is the standard OBD-II
                # broadcast ID (not used by our CP4 per-ECU DTC_QUERY but
                # FWE expects the field).
                #
                # CAN_IF is read from the first canInterface config block
                # (same interface our simulator writes to — vcan0 by default).
                "CAN_IF=$(jq -r .networkInterfaces[0].canInterface.interfaceName /etc/aws-iot-fleetwise/config-0.json) && "
                "UDS_CFG=$(jq -n --arg canif \"$CAN_IF\" '"
                "{interfaceId:\"UDS_DTC\",type:\"exampleUDSInterface\","
                "exampleUDSInterface:{configs:["
                "{targetAddress:\"0x01\",name:\"ECU1\",can:{interfaceName:$canif,functionalAddress:\"0x7DF\",physicalRequestID:\"0x7E0\",physicalResponseID:\"0x7E8\"}},"
                "{targetAddress:\"0x02\",name:\"ECU2\",can:{interfaceName:$canif,functionalAddress:\"0x7DF\",physicalRequestID:\"0x7E1\",physicalResponseID:\"0x7E9\"}},"
                "{targetAddress:\"0x03\",name:\"ECU3\",can:{interfaceName:$canif,functionalAddress:\"0x7DF\",physicalRequestID:\"0x7E2\",physicalResponseID:\"0x7EA\"}},"
                "{targetAddress:\"0x04\",name:\"ECU4\",can:{interfaceName:$canif,functionalAddress:\"0x7DF\",physicalRequestID:\"0x7E3\",physicalResponseID:\"0x7EB\"}},"
                "{targetAddress:\"0x05\",name:\"ECU5\",can:{interfaceName:$canif,functionalAddress:\"0x7DF\",physicalRequestID:\"0x7E4\",physicalResponseID:\"0x7EC\"}},"
                "{targetAddress:\"0x06\",name:\"ECU6\",can:{interfaceName:$canif,functionalAddress:\"0x7DF\",physicalRequestID:\"0x7E5\",physicalResponseID:\"0x7ED\"}},"
                "{targetAddress:\"0x07\",name:\"ECU7\",can:{interfaceName:$canif,functionalAddress:\"0x7DF\",physicalRequestID:\"0x7E6\",physicalResponseID:\"0x7EE\"}},"
                "{targetAddress:\"0x08\",name:\"ECU8\",can:{interfaceName:$canif,functionalAddress:\"0x7DF\",physicalRequestID:\"0x7E7\",physicalResponseID:\"0x7EF\"}},"
                "{targetAddress:\"0x09\",name:\"ECU9\",can:{interfaceName:$canif,functionalAddress:\"0x7DF\",physicalRequestID:\"0x18DA09F1\",physicalResponseID:\"0x18DAF109\"}}"
                "]}}') && "
                "jq --argjson uds \"$UDS_CFG\" '.networkInterfaces += [$uds]' "
                "/etc/aws-iot-fleetwise/config-0.json > /tmp/config.json && "
                "mv /tmp/config.json /etc/aws-iot-fleetwise/config-0.json && "
                "if [ \"$CAN_IF\" != \"null\" ]; then "
                "while ! ip link show \"$CAN_IF\" up 2>/dev/null | grep -q UP; do echo \"Waiting for $CAN_IF\"; sleep 3; done; fi && "
                "exec /usr/bin/aws-iot-fleetwise-edge /etc/aws-iot-fleetwise/config-0.json"
            ],
            environment={
                "CAN_BUS0": "vcan0",
                **fwe_script_engine_env,
                # Per-car routing marker (spec 2026-12-10-one-cloud-connection-per-car § "Per-car
                # routing"): the sim Lambda reads it from THIS container of the revision it starts
                # and records edgePath on the vehicle row. Non-secret. one_cloud only: without it
                # the sim Lambda removes edgePath and the car keeps today's dual publish.
                **({"CMS_EDGE_PATH": "fwe-only"} if one_cloud else {}),
            },
            # PID 1 is the end of the exec chain in a private PID namespace; pgrep -f matches
            # the v0.5.2 launcher's background subshell, so only PID 1 is reliable.  Substring
            # (not an exact path) keeps v0.5.1 rollback revisions HEALTHY under the same check.
            health_check=ecs.HealthCheck(
                command=["CMD-SHELL", "readlink /proc/1/exe | grep -q 'aws-iot-fleetwise-edge'"],
                interval=Duration.seconds(30),
                timeout=Duration.seconds(5),
                retries=3,
                start_period=Duration.seconds(30),
            ),
        )

        # ── cert-init: fetch key material from Secrets Manager into tmpfs ──
        #
        # Spec: 2026-10-03-cms-iot-key-delivery § D2.
        # Runs before fwe-agent and vehicle-ecu (DependsOn condition SUCCESS).
        # Reads CERT_SECRET_ARN and EXPECTED_CERTIFICATE_ID from container
        # overrides (injected at run_task time), fetches the secret via the
        # shared worker_task_role (Item 4 of tech.md ADDENDUM 2026-10-03 — all
        # containers on a HOST-network EC2 task share the same task role), and
        # writes certificate.pem + private-key.key (mode 0600) to the tmpfs
        # volume at /run/cms-vehicle-cert, then exits 0.
        #
        # If it exits non-zero (missing secret, certificate ID mismatch, etc.),
        # ECS does not start fwe-agent or vehicle-ecu and the task stops.  This
        # is the fail-closed property the spec requires.
        #
        # essential=False: the SUCCESS condition requires non-essential (Item 1
        # of tech.md ADDENDUM 2026-10-03).
        cert_init_image = _resolve_sim_container_image(
            SIM_SERVICE_IMAGE_NAME, "Dockerfile"
        )
        cert_init = fwe_agent_task_def.add_container("cert-init",
            image=cert_init_image,
            essential=False,
            memory_reservation_mib=64,
            memory_limit_mib=128,
            logging=ecs.LogDrivers.aws_logs(
                stream_prefix="cert-init",
                log_group=fwe_log_group,
            ),
            environment={
                # main() (vehicle_cert_fetch.main) requires CERT_OUT_DIR; exits 1
                # with "missing environment variable" without it, disabling all
                # FWE agent tasks (they DependsOn cert-init SUCCESS).
                # Must match the tmpfs mount path below.
                "CERT_OUT_DIR": "/run/cms-vehicle-cert",
                # main() defaults to us-east-1 when AWS_REGION is absent, but the
                # secret ARN is in the stack region (self.region).  Set it explicitly
                # so boto3 resolves the correct regional endpoint.
                "AWS_REGION": self.region,
            },
            # CERT_SECRET_ARN and EXPECTED_CERTIFICATE_ID are injected at
            # run_task time as container overrides (not here — they are
            # per-vehicle and must not be baked into the task definition).
            command=["python3", "-m", "_shared.vehicle_cert_fetch"],
        )

        # ── task-scoped volume: vehicle-cert ──────────────────────────────
        # Scope=task: created when the task starts, destroyed when it stops.
        # NOT tmpfs: Docker's local driver mounts a tmpfs-typed volume only while some
        # container uses it, and cert-init exits before fwe-agent and vehicle-ecu
        # start (SUCCESS dependency), so a tmpfs volume came back empty and FWE failed
        # with "Invalid certificate. File must contain PEM encoded data" (staging,
        # 2026-10-04 22:17Z). This is the fallback in spec § Risks: the key sits on
        # the container instance's disk for the task's life only; root on the host
        # could already read it from the container environment before this spec.
        fwe_agent_task_def.add_volume(
            name="vehicle-cert",
            docker_volume_configuration=ecs.DockerVolumeConfiguration(
                scope=ecs.Scope.TASK,
                driver="local",
            ),
        )

        # cert-init writes rw; fwe-agent reads ro.
        cert_init.add_mount_points(ecs.MountPoint(
            container_path="/run/cms-vehicle-cert",
            read_only=False,
            source_volume="vehicle-cert",
        ))
        fwe_agent.add_mount_points(ecs.MountPoint(
            container_path="/run/cms-vehicle-cert",
            read_only=True,
            source_volume="vehicle-cert",
        ))

        # fwe-agent and vehicle-ecu must not start until cert-init exits 0.
        fwe_agent.add_container_dependencies(ecs.ContainerDependency(
            container=cert_init,
            condition=ecs.ContainerDependencyCondition.SUCCESS,
        ))

        # ── vehicle-ecu sidecar — presence loop on the fwe-agent task ──────
        #
        # Spec: 2026-08-04-cms-vehicle-trip-lifecycle-split § Decision alternative E.
        # Goal: "if the agent is running, the vehicle is commandable" — 1:1
        # lifecycle by construction.  The sidecar runs the PresenceLoop
        # (realtime_telemetry_simulator.py --mode can --skip-mqtt --body-cmd-responder
        # --trips 0) on the same task, sharing HOST networking and the same
        # $CAN_BUS0 vcan interface allocated to the agent.
        #
        # ── essential= choice: False ──────────────────────────────────────
        # A presence crash must NOT take down real telemetry decode.  A crash
        # that kills the fwe-agent binary would be worse than a missed command
        # subscription — the agent's FleetWise telemetry pipeline is the
        # primary reason the task exists.  Setting essential=False prevents
        # ECS from propagating an ECU container exit to a task stop.
        #
        # 1:1 lifecycle is preserved from the other direction: fwe-agent is
        # essential=True, so when the agent exits (graceful or not), the task
        # stops and the sidecar exits with it.  The invariant is asymmetric
        # by design: agent failure is always terminal; ECU failure is
        # recoverable via the restart policy below.
        #
        # The sidecar being non-essential is NOT invisible: enable_restart_policy=True
        # causes ECS to restart the sidecar on crash.  Repeated restart failures
        # are surfaced by the AgentCounterErrorsAlarm (the agent-counter Lambda
        # tracks task-definition health).  For persistent sidecar death without
        # agent impact, add a dedicated CloudWatch alarm on the vehicle-ecu
        # container's exit count in a follow-on spec (P3).
        #
        # ── Credentials — HARD GATE 1 ────────────────────────────────────
        # With one_cloud, superseded by spec 2026-12-10-one-cloud-connection-per-car D9: vehicle-ecu
        # no longer mounts ``vehicle-cert`` and gets no CERT_DIR; only fwe-agent reads
        # the key material that ``cert-init`` writes (spec 2026-10-03-cms-iot-key-delivery
        # § D2). No PRIVATE_KEY or CERTIFICATE is passed to this container, and without
        # --commands-mqtt it opens no MQTT session.
        #
        # ── IAM — HARD GATE 3 ────────────────────────────────────────────
        # ECS reads for vcan_teardown.get_claimed_tasks() follow the
        # agent_counter_lambda:657-660 pattern: ecs:ListTasks + ecs:DescribeTasks
        # on "*" with an ecs:cluster ArnEquals condition.
        #
        # IMPORTANT: ECS EC2 tasks do NOT support per-container IAM roles
        # (that is a Fargate-only feature via the task metadata credential
        # endpoint per container).  All containers in this task share
        # worker_task_role.  The narrower per-container role noted in the task
        # constraints is architecturally unachievable on EC2/HOST.  The existing
        # {prefix}-* DynamoDB wildcard on worker_task_role covers ~15 tables;
        # the tighter ecs:cluster condition on the ECS read grant below is the
        # best achievable scope reduction here.  A follow-on spec can migrate
        # to Fargate (which supports per-container roles) if the blast radius
        # is deemed unacceptable in a security review.
        #
        # ── vcan teardown — HARD GATE 2 ──────────────────────────────────
        # The sidecar does NOT call teardown_vcan from its own stop hook.
        # get_claimed_tasks refuses while the calling task is still RUNNING,
        # so teardown must be driven by an external caller on task-STOPPED.
        # That caller (drain_stale_fwe_agents.sh or an EventBridge rule on
        # ECS task state-change) must pass _metadata_cluster="cms-{stage}-simulation"
        # (non-empty) to preserve the cluster cross-check introduced by Fix
        # Group 3.  Never pass '' — that disables the guard and reinstates the
        # wrong-cluster fail-open.
        #
        # ── Restart policy ───────────────────────────────────────────────
        # restart_ignored_exit_codes=[0]: a graceful shutdown (SIGTERM from ECS
        # on task-STOPPED) exits 0 and must not trigger a restart loop.
        # restart_attempt_period=5min: ECS counts exits within this window to
        # detect a crash loop and back off automatically.
        #
        # ── Startup dependency ────────────────────────────────────────────
        # No add_container_dependencies call: both containers can start
        # concurrently.  The presence loop waits for the vcan interface to be
        # UP (same pattern as the fwe-agent command in the startup script),
        # so it is naturally self-synchronising on CAN_BUS0 availability.

        # Log group for the vehicle-ecu sidecar
        vehicle_ecu_log_group = logs.LogGroup(self, "VehicleEcuLogs",
            log_group_name=f"/ecs/{prefix}/vehicle-ecu",
            retention=logs.RetentionDays.TWO_WEEKS,
            removal_policy=RemovalPolicy.DESTROY)

        # vehicle-ecu sidecar image — same sim-service image as the fwe-simulator
        # container (cms-sim-service).  The presence loop lives in
        # realtime_telemetry_simulator.py which ships in that image; the
        # fwe-agent image (cms-fwe-agent) carries only the FWE binary.
        vehicle_ecu_image = _resolve_sim_container_image(
            SIM_SERVICE_IMAGE_NAME, "Dockerfile"
        )

        vehicle_ecu = fwe_agent_task_def.add_container("vehicle-ecu",
            image=vehicle_ecu_image,
            # essential=False: ECU crash must not kill fwe-agent telemetry
            # decode.  See the reasoning block above.
            essential=False,
            memory_reservation_mib=128,
            memory_limit_mib=256,
            # Restart the sidecar on crash without cycling the task.
            # Clean exit (exitCode 0, e.g. SIGTERM) is not retried.
            enable_restart_policy=True,
            restart_ignored_exit_codes=[0],
            restart_attempt_period=Duration.minutes(5),
            stop_timeout=Duration.seconds(30),
            logging=ecs.LogDrivers.aws_logs(
                stream_prefix="vehicle-ecu",
                log_group=vehicle_ecu_log_group,
            ),
            # --mode can: presence loop emits CAN frames onto $CAN_BUS0 and
            #   handles command subscriptions; CAN/vcan is shared with the
            #   fwe-agent container via HOST networking.
            # --skip-mqtt: no telemetry MQTT publishes; FWE agent handles
            #   telemetry ingest via the FleetWise pipeline.
            # No --commands-mqtt (spec 2026-12-10-one-cloud-connection-per-car D9): the
            #   sidecar holds no credential and opens no cloud session. Commands reach it as
            #   CAN FD frames from FWE (--body-cmd-responder, D3); SOVD requests arrive over
            #   the car-local UNIX socket from FWE's extension (--sovd-socket, D4).
            # --trips 0: run only the presence/idle loop; do not start any
            #   bounded trip phase.  Trips are driven by the fwe-simulator
            #   task via the DDB control channel.
            # --vehicles 1: single-vehicle mode; VEHICLE_NAME is set via
            #   container override at run_task time (injected by
            #   simulation_lambda._start alongside the fwe-agent override).
            # Off (default, today's revision): --commands-mqtt, the sidecar's own MQTT session
            #   (applies_command -> mutates VehicleState -> idle_emit on the next CAN tick).
            command=[
                "python3", "realtime_telemetry_simulator.py",
                "--mode", "can",
                "--skip-mqtt",
                *(["--presence-local",
                   "--body-cmd-responder",
                   "--sovd-socket", "/run/cms-car-local/sovd.sock"]
                  if one_cloud else ["--commands-mqtt"]),
                "--trips", "0",
                "--vehicles", "1",
            ],
            environment={
                "AWS_REGION": self.region,
                "DEPLOYMENT_STAGE": stage,
                # ECS_CLUSTER is consumed by vcan_teardown.get_claimed_tasks
                # (called from external teardown callers, not from within this
                # sidecar — HARD GATE 2 forbids in-sidecar teardown).  Wired
                # here so it is available if the sidecar ever needs it for
                # ownership introspection, and as a reference for operators.
                "ECS_CLUSTER": f"{prefix}-simulation",
                # CAN_BUS0 and VEHICLE_NAME are per-vehicle and are injected
                # as container overrides at run_task time (alongside the
                # fwe-agent overrides in simulation_lambda._start).
                # The static default below is overridden at launch time;
                # it exists only to satisfy CDK's type requirement for
                # the environment dict (an empty string is explicitly
                # forbidden by the image's startup logic).
                "ROUTE_CALCULATOR_NAME": f"{prefix}-ui-route-calculator",
                # SOVD: bucket name for oversized payload upload (> 80 KB).
                # _handle_sovd() reads this env var to construct the S3 key at
                # runtime and uploads via the shared worker_task_role PutObject
                # grant.  Without this, large SOVD responses silently fall back
                # to inline MQTT, which exceeds the 128 KB MQTT limit.
                # This must be on the vehicle-ecu container — it is the ONLY
                # container that runs --commands-mqtt and calls _handle_sovd.
                # Fix Group 4 / Cycle 8 Critical finding (FG4.1).
                "SOVD_RESPONSES_BUCKET": _sovd_responses_bucket_name,
                **({
                    # The safety-event catalog loader reads this table by name; without it
                    # it calls dynamodb:ListTables, which FweCarTaskRole doesn't grant
                    # (Group 4 review cycle 1, Suggestion 3).
                    "EVENT_CATALOG_TABLE_NAME": f"{prefix}-event-catalog",
                    # No CERT_DIR: vehicle-ecu mounts no vehicle-cert volume (D9).
                    # Same marker as fwe-agent; the revision is FWE-only for both containers.
                    "CMS_EDGE_PATH": "fwe-only",
                } if one_cloud else {
                    # CERT_DIR: vehicle-ecu reads certificate.pem and private-key.key
                    # from the tmpfs volume written by cert-init (D2, T2.4).
                    "CERT_DIR": "/run/cms-vehicle-cert",
                }),
            },
        )

        if one_cloud:
            # ── task-scoped volume: car-local (D4) ────────────────────────────
            # Holds the SOVD UNIX socket /run/cms-car-local/sovd.sock between fwe-agent's
            # extension (client) and vehicle-ecu's diagnostic service (server). Only these two
            # containers mount it; cert-init does not. No credential lives here.
            fwe_agent_task_def.add_volume(
                name="car-local",
                docker_volume_configuration=ecs.DockerVolumeConfiguration(
                    scope=ecs.Scope.TASK,
                    driver="local",
                ),
            )
            for _car_local_container in (fwe_agent, vehicle_ecu):
                _car_local_container.add_mount_points(ecs.MountPoint(
                    container_path="/run/cms-car-local",
                    read_only=False,
                    source_volume="car-local",
                ))
        else:
            # Today's revision: vehicle-ecu reads the car cert for its own MQTT session.
            vehicle_ecu.add_mount_points(ecs.MountPoint(
                container_path="/run/cms-vehicle-cert",
                read_only=True,
                source_volume="vehicle-cert",
            ))

        # vehicle-ecu DependsOn cert-init SUCCESS (both shapes), so the sidecar never starts on
        # a task whose agent cannot. With one_cloud it mounts no vehicle-cert (D9).
        vehicle_ecu.add_container_dependencies(ecs.ContainerDependency(
            container=cert_init,
            condition=ecs.ContainerDependencyCondition.SUCCESS,
        ))

        # ── Secrets Manager read grant for cert-init (D2, T2.4) ─────────
        # Kept on the MQTT Direct worker role unchanged (spec 2026-12-10 D10 leaves that
        # role as it is). The FWE task's cert-init now reads through fwe_car_task_role.
        # Resource is the per-vehicle secret prefix, never *.
        worker_task_role.add_to_policy(iam.PolicyStatement(
            sid="FweAgentCertInitSecretRead",
            actions=["secretsmanager:GetSecretValue"],
            resources=[
                f"arn:aws:secretsmanager:{self.region}:{self.account}"
                f":secret:cms/{stage}/vehicle-cert/*"
            ],
        ))

        # ── IAM: ECS read grant for vcan_teardown / ownership introspection ──
        # Pattern: agent_counter_lambda:657-660 (ecs:ListTasks + ecs:DescribeTasks
        # on * with an ecs:cluster ArnEquals condition).
        # worker_task_role is the shared task role for all containers in the
        # fwe-agent task, so this grant is available to both fwe-agent and
        # vehicle-ecu without widening the role unconditionally.
        # Scope rationale: ecs:ListTasks and ecs:DescribeTasks do not support
        # resource-level ARN scoping (the IAM service-auth reference lists their
        # resource type column as empty), so "*" is mandatory; the ArnEquals
        # condition restricts evaluation to this cluster only.
        worker_task_role.add_to_policy(iam.PolicyStatement(
            sid="FweAgentEcsReadForVcanOwnership",
            actions=["ecs:ListTasks", "ecs:DescribeTasks"],
            resources=["*"],
            conditions={"ArnEquals": {"ecs:cluster": cluster.cluster_arn}},
        ))

        # ── meridian-tcu-agent Task Definition (OTA-enrolled cars only) ───────
        # SDV spec 2026-12-10-sdv-ota-v1a T11.2 (PO answer 2026-12-16 13:50Z): a separate family
        # for cars whose thing has a MERIDIAN-<MODEL> thing type, on the SDV-built OTA agent
        # image pinned by digest. Every other car stays on {prefix}-fwe-agent, which this block
        # does not touch. Nothing in the simulation API starts this family: the operator script
        # deployment/scripts/meridian_ota_car.py does, for one car at a time.
        #
        # Agent container rules (SDV t5.6-deploy-plan.md "Agent container requirements"):
        #   - the image's own entrypoint (meridian-launch.sh) as PID 1: no entryPoint/command
        #     override, no initProcessEnabled, no pidMode (the launcher exits 1 otherwise);
        #   - restart on failure: the container restart policy (supervisor exits 3 and 4, and a
        #     trial slot's rollback after a crash, rely on it). ECS restarts only a container
        #     that ran for restartAttemptPeriod; 60 s is the minimum ECS allows, so a crash in
        #     the first minute stops the task instead (no service replaces it);
        #   - /var/lib/meridian on a volume (slots, OTA journal), /run/meridian a tmpfs (the
        #     launcher's credential copies stay off the host disk).
        # The volume is task-scoped: it survives container restarts, not a task replacement
        # (host refresh, a stop and start), after which the car starts from the image agent
        # with an empty journal. Per-car persistent storage is not in v1a.
        meridian_task_role = iam.Role(self, "MeridianCarTaskRole",
            role_name=f"{prefix}-meridian-car-task-role-{self.region}",
            assumed_by=iam.ServicePrincipal("ecs-tasks.amazonaws.com"))
        _add_car_task_statements(meridian_task_role)

        meridian_log_group = logs.LogGroup(self, "MeridianTcuAgentLogs",
            log_group_name=f"/ecs/{prefix}/meridian-tcu-agent",
            retention=logs.RetentionDays.TWO_WEEKS,
            removal_policy=RemovalPolicy.DESTROY)

        meridian_task_def = ecs.Ec2TaskDefinition(self, "MeridianTcuAgentTaskDef",
            family=f"{prefix}-meridian-tcu-agent",
            network_mode=ecs.NetworkMode.HOST,
            task_role=meridian_task_role,
            execution_role=exec_role,
        )
        for _vol in ("vehicle-cert", "meridian-state", "meridian-ota-config"):
            meridian_task_def.add_volume(
                name=_vol,
                docker_volume_configuration=ecs.DockerVolumeConfiguration(
                    scope=ecs.Scope.TASK, driver="local"),
            )

        _meridian_init_image = _resolve_sim_container_image(SIM_SERVICE_IMAGE_NAME, "Dockerfile")
        meridian_cert_init = meridian_task_def.add_container("cert-init",
            image=_meridian_init_image,
            essential=False,
            memory_reservation_mib=64,
            memory_limit_mib=128,
            logging=ecs.LogDrivers.aws_logs(stream_prefix="cert-init", log_group=meridian_log_group),
            environment={"CERT_OUT_DIR": "/run/cms-vehicle-cert", "AWS_REGION": self.region},
            # CERT_SECRET_ARN and EXPECTED_CERTIFICATE_ID come as run_task overrides, as on
            # fwe-agent.
            command=["python3", "-m", "_shared.vehicle_cert_fetch"],
        )
        meridian_cert_init.add_mount_points(ecs.MountPoint(
            container_path="/run/cms-vehicle-cert", read_only=False, source_volume="vehicle-cert"))

        # ota-config: writes the car's OTA section (MERIDIAN_OTA_CONFIG_JSON, a run_task override
        # with public keys and names only, no secret) to the file the launcher reads. Refuses
        # (exit 1, so the agent never starts) anything but a JSON object whose model is
        # MERIDIAN-<MODEL>; stateDir is always the volume's /var/lib/meridian/ota.
        meridian_ota_config = meridian_task_def.add_container("ota-config",
            image=_meridian_init_image,
            essential=False,
            memory_reservation_mib=32,
            memory_limit_mib=64,
            logging=ecs.LogDrivers.aws_logs(stream_prefix="ota-config", log_group=meridian_log_group),
            command=["python3", "-c", MERIDIAN_OTA_CONFIG_INIT_SCRIPT],
        )
        meridian_ota_config.add_mount_points(ecs.MountPoint(
            container_path=MERIDIAN_OTA_CONFIG_DIR, read_only=False,
            source_volume="meridian-ota-config"))

        meridian_agent = meridian_task_def.add_container(MERIDIAN_AGENT_CONTAINER,
            image=ecs.ContainerImage.from_registry(
                resolve_meridian_tcu_agent_image_ref(os.environ)),
            memory_limit_mib=512,
            memory_reservation_mib=256,
            essential=True,
            stop_timeout=Duration.seconds(30),
            logging=ecs.LogDrivers.aws_logs(stream_prefix="agent", log_group=meridian_log_group),
            # No entry_point, no command: meridian-launch.sh with no arguments; configure-fwe.sh
            # takes everything from the environment.
            enable_restart_policy=True,
            restart_ignored_exit_codes=[0],
            restart_attempt_period=Duration.seconds(60),
            linux_parameters=ecs.LinuxParameters(self, "MeridianTcuAgentLinuxParameters",
                                                 init_process_enabled=False),
            environment={
                # Per car (run_task overrides): VEHICLE_NAME, ENDPOINT_URL, CAN_BUS0, TZ.
                "CERTIFICATE_FILE": "/run/cms-vehicle-cert/certificate.pem",
                "PRIVATE_KEY_FILE": "/run/cms-vehicle-cert/private-key.key",
                "PERSISTENCY_PATH": "/var/lib/meridian/fwe",
                "MERIDIAN_OTA_CONFIG_FILE": f"{MERIDIAN_OTA_CONFIG_DIR}/ota.json",
                # CMS's topic prefixes (SDV decisions 2026-12-14 call 6): without them FWE's
                # default $aws/... subscriptions are refused and the car sends no inventory.
                "IOT_FLEETWISE_TOPIC_PREFIX": "cms/fleetwise/",
                "COMMANDS_TOPIC_PREFIX": "cms/commands/",
            },
        )
        # The launcher sets /run/meridian root 0755 itself (dir_as), so no mode option.
        meridian_agent.linux_parameters.add_tmpfs(ecs.Tmpfs(
            container_path="/run/meridian", size=64,
            mount_options=[ecs.TmpfsMountOption.NOEXEC, ecs.TmpfsMountOption.NOSUID,
                           ecs.TmpfsMountOption.NODEV]))
        meridian_agent.add_mount_points(
            ecs.MountPoint(container_path="/run/cms-vehicle-cert", read_only=True,
                           source_volume="vehicle-cert"),
            ecs.MountPoint(container_path="/var/lib/meridian", read_only=False,
                           source_volume="meridian-state"),
            ecs.MountPoint(container_path=MERIDIAN_OTA_CONFIG_DIR, read_only=True,
                           source_volume="meridian-ota-config"),
        )

        # The presence loop only (CAN frames for the agent's telemetry): no cloud session, no
        # credential, no command responder, no SOVD socket.
        meridian_vehicle_ecu = meridian_task_def.add_container("vehicle-ecu",
            image=_meridian_init_image,
            essential=False,
            memory_reservation_mib=128,
            memory_limit_mib=256,
            enable_restart_policy=True,
            restart_ignored_exit_codes=[0],
            restart_attempt_period=Duration.minutes(5),
            stop_timeout=Duration.seconds(30),
            logging=ecs.LogDrivers.aws_logs(stream_prefix="vehicle-ecu",
                                            log_group=meridian_log_group),
            command=["python3", "realtime_telemetry_simulator.py", "--mode", "can", "--skip-mqtt",
                     "--presence-local", "--trips", "0", "--vehicles", "1"],
            environment={
                "AWS_REGION": self.region,
                "DEPLOYMENT_STAGE": stage,
                "ECS_CLUSTER": f"{prefix}-simulation",
                "ROUTE_CALCULATOR_NAME": f"{prefix}-ui-route-calculator",
                "EVENT_CATALOG_TABLE_NAME": f"{prefix}-event-catalog",
            },
        )
        for _container in (meridian_agent, meridian_vehicle_ecu):
            for _init in (meridian_cert_init, meridian_ota_config):
                _container.add_container_dependencies(ecs.ContainerDependency(
                    container=_init, condition=ecs.ContainerDependencyCondition.SUCCESS))

        # ── FWE Simulator Task Definition (per-trip, EC2, HOST network) ──
        fwe_sim_task_def = ecs.Ec2TaskDefinition(self, "FweSimTaskDef",
            family=f"{prefix}-fwe-simulator",
            network_mode=ecs.NetworkMode.HOST,
            task_role=worker_task_role,
            execution_role=exec_role,
        )

        sim_container = fwe_sim_task_def.add_container("fwe-simulator",
            image=image,
            memory_limit_mib=512,
            memory_reservation_mib=256,
            essential=True,
            logging=ecs.LogDrivers.aws_logs(stream_prefix="sim", log_group=fwe_sim_log_group),
            command=["python3", "realtime_telemetry_simulator.py", "--mode", "can"],
            environment={
                "AWS_REGION": self.region,
                "DEPLOYMENT_STAGE": stage,
                "ROUTE_CALCULATOR_NAME": f"{prefix}-ui-route-calculator",
            },
            linux_parameters=ecs.LinuxParameters(self, "FweSimLinuxParams"),
        )

        # NET_ADMIN for vcan0 creation
        cfn_sim_task = fwe_sim_task_def.node.default_child
        cfn_sim_task.add_property_override(
            "ContainerDefinitions.0.LinuxParameters.Capabilities.Add", ["NET_ADMIN"]
        )

        # Keep old combined task def reference for backward compat (Lambda env var)
        fwe_task_def = fwe_agent_task_def

        # ── Simulations DDB table (state tracking) ───────────────────────
        sim_table = dynamodb.Table(self, "SimulationsTable",
            table_name=f"{prefix}-simulations",
            partition_key=dynamodb.Attribute(name="simulationId", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
            time_to_live_attribute="ttl")

        # ── Fleet Enrollment table (from storage stack, same name the connector uses) ──
        fleet_enrollment_table = dynamodb.Table.from_table_name(
            self, "FleetEnrollmentTable",
            f"{prefix}-storage-fleet-enrollment",
        )

        # ── Lambda function ──────────────────────────────────────────────
        sim_lambda = lambda_.Function(self, "SimulationApi",
            function_name=f"{prefix}-simulation-api",
            runtime=lambda_.Runtime.PYTHON_3_13,
            handler="simulation_lambda.handler",
            code=lambda_.Code.from_asset(_bundle_sim_lambda()),
            timeout=Duration.seconds(30),
            memory_size=256,
            environment={
                "ECS_CLUSTER": cluster.cluster_name,
                "WORKER_TASK_DEF": worker_task_def.task_definition_arn,
                "FWE_TASK_DEF": fwe_agent_task_def.task_definition_arn,
                "FWE_SIM_TASK_DEF": fwe_sim_task_def.task_definition_arn,
                "FWE_CAPACITY_PROVIDER": capacity_provider.capacity_provider_name,
                "WORKER_SUBNETS": ",".join([s.subnet_id for s in vpc.private_subnets]),
                "WORKER_SECURITY_GROUP": worker_sg.security_group_id,
                "SIMULATIONS_TABLE": sim_table.table_name,
                "FLEET_ENROLLMENT_TABLE_NAME": fleet_enrollment_table.table_name,
                "DEPLOYMENT_STAGE": stage,
                "AWS_REGION_NAME": self.region,
                # Prompt 302: connected-services grants need an ID token for the CS portal's app client
                # (issues/2026-12-15-cs-portal-backends-aud-pin). Platform contract key; never read from the token.
                "CS_PORTAL_CLIENT_ID": (cs_portal_client_override
                                        or ssm.StringParameter.value_for_string_parameter(
                                            self, f"/platform/{stage}/auth/clients/cs-portal")),
            })

        # Lambda permissions
        sim_table.grant_read_write_data(sim_lambda)
        # Fleet enrollment GSI — needed by _lib/fleet_membership.resolve_vins_to_fleets()
        sim_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=["dynamodb:Query"],
            resources=[
                f"arn:aws:dynamodb:{self.region}:{self.account}:table/{fleet_enrollment_table.table_name}/index/vehicleId-index",
            ]))
        # Start-path: ECS, autoscaling, EC2, iot, iam:PassRole — shared with the
        # live-tier dispatcher via _add_start_path_policies().
        _add_start_path_policies(
            sim_lambda.role,
            region=self.region,
            account=self.account,
            prefix=prefix,
            worker_task_def_arn=worker_task_def.task_definition_arn,
            worker_task_role_arn=worker_task_role.role_arn,
            fwe_car_task_role_arn=fwe_car_task_role.role_arn if fwe_car_task_role else None,
            exec_role_arn=exec_role.role_arn,
        )
        sim_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan", "dynamodb:UpdateItem", "dynamodb:PutItem"],
            resources=[
                f"arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-*",
                f"arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-campaigns",
                f"arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-campaigns/index/*",
            ]))
        # CP8: read event_catalog to look up dtc_code per maintenance scenario. Read only:
        # a catalog row decides what alerts drivers get, and only the seed scripts write it
        # (issues/2026-12-08-catalog-write-and-flink-role-grants/).
        sim_lambda.add_to_role_policy(iam.PolicyStatement(
            sid="SimEventCatalogRead",
            actions=["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"],
            resources=[f"arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-event-catalog"]))
        sim_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=["logs:GetLogEvents", "logs:FilterLogEvents"],
            resources=[
                worker_log_group.log_group_arn + ":*",
                fwe_log_group.log_group_arn + ":*",
                fwe_sim_log_group.log_group_arn + ":*",
                # vehicle-ecu holds ALL simulator output on the intent/presence
                # path — the PresenceLoop runs the trip inside this sidecar and no
                # separate fwe-simulator task is spawned. Omitting it meant
                # _get_worker_logs got AccessDenied, swallowed it (that except
                # block is now logged), returned an empty sim_logs, and the UI's
                # SimulationLogViewer sat on "Waiting for simulator output..."
                # forever while the trip ran normally. See
                # issues/2026-09-01-simulator-output-invisible-vehicle-ecu-logs-ungranted/.
                vehicle_ecu_log_group.log_group_arn + ":*",
            ]))

        # ── API Gateway ──────────────────────────────────────────────────
        sim_api = apigateway.RestApi(self, "SimulationAPI",
            rest_api_name=f"{prefix}-simulation-api",
            description="CMS Simulation Service API",
            default_cors_preflight_options=apigateway.CorsOptions(
                allow_origins=apigateway.Cors.ALL_ORIGINS,
                allow_methods=apigateway.Cors.ALL_METHODS,
                allow_headers=["Content-Type", "Authorization"],
            ))

        # Cognito authorizer — User Pool ARN from the platform contract (/platform/<stage>/auth/user-pool-arn)
        # rebuilt in this stack's own account/Region so a planted foreign-account ARN can't become an issuer.
        user_pool_arn = _platform_keys.user_pool_arn_for(self, stage)
        user_pool = cognito.UserPool.from_user_pool_arn(self, 'ImportedUserPool', user_pool_arn)
        cognito_authorizer = apigateway.CognitoUserPoolsAuthorizer(
            self, 'SimulationCognitoAuthorizer',
            cognito_user_pools=[user_pool],
            authorizer_name=f'{construct_id}-cognito-auth'
        )
        auth_kwargs = dict(authorizer=cognito_authorizer,
                           authorization_type=apigateway.AuthorizationType.COGNITO)

        integration = apigateway.LambdaIntegration(sim_lambda)

        # /api/simulation/*
        api_res = sim_api.root.add_resource("api")
        sim_res = api_res.add_resource("simulation")
        sim_res.add_method("GET", integration, **auth_kwargs)  # list / health

        start = sim_res.add_resource("start")
        start.add_method("POST", integration, **auth_kwargs)

        status = sim_res.add_resource("status")
        status_id = status.add_resource("{simulationId}")
        status_id.add_method("GET", integration, **auth_kwargs)

        stop = sim_res.add_resource("stop")
        stop_id = stop.add_resource("{simulationId}")
        stop_id.add_method("POST", integration, **auth_kwargs)

        list_res = sim_res.add_resource("list")
        list_res.add_method("GET", integration, **auth_kwargs)

        health = sim_res.add_resource("health")
        health.add_method("GET", integration, **auth_kwargs)

        drivers = sim_res.add_resource("drivers")
        drivers.add_method("GET", integration, **auth_kwargs)

        presets = sim_res.add_resource("presets")
        presets.add_method("GET", integration, **auth_kwargs)

        campaigns = sim_res.add_resource("campaigns")
        campaigns.add_method("GET", integration, **auth_kwargs)

        discover = sim_res.add_resource("discover-iot-endpoint")
        discover.add_method("GET", integration, **auth_kwargs)

        # /api/simulation/agent/*
        agent_res = sim_res.add_resource("agent")
        agent_start = agent_res.add_resource("start")
        agent_start.add_method("POST", integration, **auth_kwargs)
        agent_stop = agent_res.add_resource("stop")
        agent_stop.add_method("POST", integration, **auth_kwargs)
        agent_status = agent_res.add_resource("status")
        agent_status.add_method("GET", integration, **auth_kwargs)
        agent_logs = agent_res.add_resource("logs")
        agent_logs_vin = agent_logs.add_resource("{vin}")
        agent_logs_vin.add_method("GET", integration, **auth_kwargs)

        # /api/simulation/vehicle/{vehicleId}/faults
        vehicle_res = sim_res.add_resource("vehicle")
        vehicle_id_res = vehicle_res.add_resource("{vehicleId}")
        faults_res = vehicle_id_res.add_resource("faults")
        faults_res.add_method("PUT", integration, **auth_kwargs)
        faults_res.add_method("GET", integration, **auth_kwargs)

        # /api/simulation/realistic-bus (platform-admin, GET state + PUT change)
        realistic_bus_res = sim_res.add_resource("realistic-bus")
        realistic_bus_res.add_method("GET", integration, **auth_kwargs)
        realistic_bus_res.add_method("PUT", integration, **auth_kwargs)

        # ── Simulation-settings table (realistic-bus switch) ─────────────
        # Spec: .kiro/specs/2026-12-07-fwe-realistic-bus-switch/spec.md D2
        # Must be built after sim_lambda so the resource policy can reference
        # the role ARN by GetAtt. The resource policy uses Fn.sub (like the
        # live-plan table in storage_stack.py) because a resource policy
        # cannot self-reference via Ref.
        _settings_table_name = f"{prefix}-simulation-settings"
        _settings_exception_arns = [
            sim_lambda.role.role_arn,
            Fn.sub("arn:${AWS::Partition}:iam::${AWS::AccountId}:user/*"),
            Fn.sub(
                "arn:${AWS::Partition}:iam::${AWS::AccountId}"
                ":role/aws-reserved/sso.amazonaws.com/*"
            ),
        ]
        settings_table = dynamodb.Table(self, "SimulationSettingsTable",
            table_name=_settings_table_name,
            partition_key=dynamodb.Attribute(
                name="settingId", type=dynamodb.AttributeType.STRING),
            sort_key=dynamodb.Attribute(
                name="sk", type=dynamodb.AttributeType.STRING),
            billing_mode=dynamodb.BillingMode.PAY_PER_REQUEST,
            removal_policy=RemovalPolicy.DESTROY,
            point_in_time_recovery_specification=dynamodb.PointInTimeRecoverySpecification(
                point_in_time_recovery_enabled=True
            ),
            resource_policy=iam.PolicyDocument(statements=[
                # Deny every data-plane action to every principal whose ARN
                # is not the simulation-api role, an IAM user, or an SSO role.
                iam.PolicyStatement(
                    effect=iam.Effect.DENY,
                    principals=[iam.AnyPrincipal()],
                    actions=[
                        "dynamodb:GetItem",
                        "dynamodb:BatchGetItem",
                        "dynamodb:Query",
                        "dynamodb:Scan",
                        "dynamodb:PutItem",
                        "dynamodb:UpdateItem",
                        "dynamodb:DeleteItem",
                        "dynamodb:BatchWriteItem",
                        "dynamodb:ConditionCheckItem",
                        "dynamodb:PartiQL*",
                    ],
                    resources=[Fn.sub(
                        "arn:${AWS::Partition}:dynamodb:${AWS::Region}"
                        ":${AWS::AccountId}:table/" + _settings_table_name
                    )],
                    conditions={"ArnNotLike": {"aws:PrincipalArn": _settings_exception_arns}},
                ),
                # Deny mutations for every principal — changes are always
                # PutItem transactions; direct UpdateItem/DeleteItem is disallowed.
                iam.PolicyStatement(
                    effect=iam.Effect.DENY,
                    principals=[iam.AnyPrincipal()],
                    actions=[
                        "dynamodb:UpdateItem",
                        "dynamodb:DeleteItem",
                        "dynamodb:PartiQLUpdate",
                        "dynamodb:PartiQLDelete",
                    ],
                    resources=[Fn.sub(
                        "arn:${AWS::Partition}:dynamodb:${AWS::Region}"
                        ":${AWS::AccountId}:table/" + _settings_table_name
                    )],
                ),
            ]),
        )

        # simulation-api only: env var and read/write grant (spec D2, D12)
        sim_lambda.add_environment("SIM_SETTINGS_TABLE", settings_table.table_name)
        sim_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem", "dynamodb:Query", "dynamodb:PutItem"],
            resources=[Fn.sub(
                "arn:${AWS::Partition}:dynamodb:${AWS::Region}"
                ":${AWS::AccountId}:table/" + _settings_table_name
            )],
        ))

        # ── Agent-counter Lambda + alarms (lifecycle hardening Phase 2) ──
        # Spec: .kiro/specs/2026-05-30-cms-sim-lifecycle-hardening/
        # Component 2: scheduled Lambda publishing FWE/Cluster metrics.
        # Component 3: SNS topic + 3 alarms.

        # SNS topic — new dedicated topic per decisions.md Decision 4
        # (no reusable platform-alarms topic exists in the account).
        #
        # Encryption: a CUSTOMER-MANAGED key, not `alias/aws/sns`.
        # The AWS-managed SNS key's policy cannot be edited, and it does not allow
        # CloudWatch to call kms:Decrypt / kms:GenerateDataKey, so every alarm action
        # on an alias/aws/sns topic fails with "CloudWatch Alarms does not have
        # authorization to access the SNS topic encryption key". That is not a
        # theoretical risk: all three alarms below had been failing that way since
        # they shipped — observed in `describe-alarm-history cms-staging-fwe-orphan-agent`
        # on 2026-09-28. AWS's documented remedy is exactly this:
        # https://repost.aws/knowledge-center/cloudwatch-configure-alarm-sns
        #
        # The EventBridge grant covers the hand-made
        # cms-staging-simulation-ecs-agent-disconnected rule that targets this topic
        # (created 2026-08-04 by the rcvlist-leak investigation), which needs the same
        # key access for the same reason.
        #
        # Both service grants are account-conditioned (confused-deputy prevention).
        # Spec 2026-09-28-fwe-host-isotp-leak D3.
        sim_alarms_key = kms.Key(self, "SimulationAlarmsKey",
            alias=f"alias/{prefix}-simulation-alarms",
            description=(f"CMS {stage} simulation alarms topic encryption. Grants "
                         "CloudWatch and EventBridge the key use they need to publish."),
            enable_key_rotation=True,
            removal_policy=RemovalPolicy.DESTROY)
        for _sid, _service in (("AllowCloudWatchAlarms", "cloudwatch.amazonaws.com"),
                               ("AllowEventBridge", "events.amazonaws.com")):
            sim_alarms_key.add_to_resource_policy(iam.PolicyStatement(
                sid=_sid,
                principals=[iam.ServicePrincipal(_service)],
                actions=["kms:Decrypt", "kms:GenerateDataKey*"],
                resources=["*"],  # key policies scope to their own key
                conditions={"StringEquals": {"aws:SourceAccount": self.account}},
            ))

        sim_alarms_topic = sns.Topic(self, "SimulationAlarmsTopic",
            topic_name=f"{prefix}-simulation-alarms",
            display_name=f"CMS {stage} simulation alarms",
            master_key=sim_alarms_key)

        # Lambda — module bundled from services/simulation/agent_counter/
        agent_counter_lambda = lambda_.Function(self, "AgentCounterLambda",
            function_name=f"{prefix}-fwe-agent-counter",
            runtime=lambda_.Runtime.PYTHON_3_12,
            handler="agent_counter.handler",
            code=lambda_.Code.from_asset(
                os.path.join(os.path.dirname(__file__), "../../services/simulation/agent_counter")),
            timeout=Duration.seconds(30),
            memory_size=128,
            log_retention=logs.RetentionDays.TWO_WEEKS,
            environment={
                "ECS_CLUSTER": cluster.cluster_name,
                "FWE_AGENT_FAMILY": f"{prefix}-fwe-agent",
                # Decisions.md Decision 1: corrected name (no `-storage`)
                "SIMULATIONS_TABLE": sim_table.table_name,
                "STAGE": stage,
            })

        # IAM — least privilege per spec Component 2.
        # ECS list/describe — cluster-scoped via resource ARNs.
        # ecs:DescribeTasks is authorised against the TASK ARN, so the
        # task/{prefix}-simulation/* pattern is required; without it every run failed
        # with AccessDenied from ~2026-09-28 and the FWE/Cluster metrics went silent
        # (ADP .kiro/specs/2026-10-04-cms-adp-convergence-stage2/research.md § 2;
        # pinned by stacks/tests/test_simulation_stack_agent_counter_iam.py).
        agent_counter_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=["ecs:ListTasks", "ecs:DescribeTasks"],
            resources=[
                cluster.cluster_arn,
                f"arn:aws:ecs:{self.region}:{self.account}:container-instance/{prefix}-simulation/*",
                f"arn:aws:ecs:{self.region}:{self.account}:task/{prefix}-simulation/*",
            ]))
        # ecs:DescribeTaskDefinition does NOT support resource-level
        # permissions per the AWS service-authorization reference
        # (the action's "Resource types (*required)" column is empty,
        # which means: "you must specify all resources ('*')"). A
        # family-level ARN here never matches at evaluation time and
        # the API call fails with AccessDeniedException at runtime
        # (`...not authorized to perform: ecs:DescribeTaskDefinition
        # on resource: *`). The condition keys column is also empty,
        # so we cannot scope via Condition either.
        # Verified 2026-06-16 against
        # https://docs.aws.amazon.com/service-authorization/latest/reference/list_amazonelasticcontainerservice.html
        # The blast radius of this grant is bounded by the read-only
        # access level of the action and the Lambda role's narrow
        # invoker (EventBridge schedule, no public ingress).
        # Cycle 2 fix-pass (security-review.md 2026-06-22 Warning):
        # cap blast radius to the stack's region via the
        # `aws:RequestedRegion` global-condition key. The Lambda only
        # ever calls describe_task_definition for a family in its own
        # region, so this constraint is functionally a no-op for the
        # legitimate code path while cutting cross-region read potential
        # in a supply-chain-compromise scenario.
        agent_counter_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=["ecs:DescribeTaskDefinition"],
            resources=["*"],
            conditions={"StringEquals": {
                "aws:RequestedRegion": Stack.of(self).region}}))
        # DDB scan on the simulations table only.
        sim_table.grant(agent_counter_lambda, "dynamodb:Scan")
        # CloudWatch put-metric scoped to FWE/Cluster namespace.
        agent_counter_lambda.add_to_role_policy(iam.PolicyStatement(
            actions=["cloudwatch:PutMetricData"],
            resources=["*"],
            conditions={"StringEquals": {"cloudwatch:namespace": "FWE/Cluster"}}))

        # EventBridge — invoke every 5 minutes
        events.Rule(self, "AgentCounterSchedule",
            rule_name=f"{prefix}-fwe-agent-counter",
            description=f"Invoke {prefix}-fwe-agent-counter every 5 minutes",
            schedule=events.Schedule.rate(Duration.minutes(5)),
            targets=[events_targets.LambdaFunction(agent_counter_lambda)])

        # Alarms — three per spec Component 3.
        # Helper: build a metric on FWE/Cluster with the Stage dimension.
        def _fwe_metric(metric_name: str) -> cloudwatch.Metric:
            return cloudwatch.Metric(
                namespace="FWE/Cluster",
                metric_name=metric_name,
                dimensions_map={"Stage": stage},
                period=Duration.minutes(5),
                statistic="Maximum")

        # 1. OrphanAgentCount > 0 for 2 of 2 datapoints (~10 min sustained)
        orphan_alarm = cloudwatch.Alarm(self, "OrphanAgentAlarm",
            alarm_name=f"{prefix}-fwe-orphan-agent",
            alarm_description=("FWE agents running with no matching active "
                               "simulation row — see runbook in DEPLOYMENT.md"),
            metric=_fwe_metric("OrphanAgentCount"),
            threshold=0,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            evaluation_periods=2,
            datapoints_to_alarm=2,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING)
        orphan_alarm.add_alarm_action(cw_actions.SnsAction(sim_alarms_topic))
        orphan_alarm.add_ok_action(cw_actions.SnsAction(sim_alarms_topic))

        # 2. StaleRevisionAgentCount > 0 for 1 of 1 datapoint (5 min)
        stale_alarm = cloudwatch.Alarm(self, "StaleRevisionAgentAlarm",
            alarm_name=f"{prefix}-fwe-stale-revision-agent",
            alarm_description=("FWE agent running on a task-definition revision "
                               "below the latest active — drain script may have "
                               "skipped a deploy. See DEPLOYMENT.md runbook."),
            metric=_fwe_metric("StaleRevisionAgentCount"),
            threshold=0,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            evaluation_periods=1,
            datapoints_to_alarm=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING)
        stale_alarm.add_alarm_action(cw_actions.SnsAction(sim_alarms_topic))
        stale_alarm.add_ok_action(cw_actions.SnsAction(sim_alarms_topic))

        # 3. Errors > 0 on the AgentCounterLambda for 2 of 2 datapoints
        errors_alarm = cloudwatch.Alarm(self, "AgentCounterErrorsAlarm",
            alarm_name=f"{prefix}-fwe-agent-counter-errors",
            alarm_description=("Agent-counter Lambda failed on 2 consecutive "
                               "scheduled invocations. Check Lambda logs."),
            metric=agent_counter_lambda.metric_errors(
                period=Duration.minutes(5), statistic="Sum"),
            threshold=0,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            evaluation_periods=2,
            datapoints_to_alarm=2,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING)
        errors_alarm.add_alarm_action(cw_actions.SnsAction(sim_alarms_topic))
        errors_alarm.add_ok_action(cw_actions.SnsAction(sim_alarms_topic))

        # 4. HostRebootSkipped > 0 for 1 of 1 datapoint
        # Emitted by simulation_lambda._agent_start (EMF) when a reboot is skipped
        # because the target instance has running/pending tasks.  Fires immediately
        # on the first skip so operators know the ECS agent disconnected without the
        # dispatcher stopping active agents as a side-effect.
        # (F25.3, issue 2026-10-30-dispatcher-host-reboot-stops-all-day-agents)
        reboot_skipped_alarm = cloudwatch.Alarm(self, "HostRebootSkippedAlarm",
            alarm_name=f"{prefix}-fwe-host-reboot-skipped",
            alarm_description=(
                "sim API, dispatcher, or host refresh skipped rebooting a disconnected "
                "ECS host because it had running tasks — a manual reboot is needed. "
                "Also fires when the ECS task-read fails (fail-closed). "
                "See DEPLOYMENT.md runbook (Group 9)."
            ),
            metric=_fwe_metric("HostRebootSkipped"),
            threshold=0,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_THRESHOLD,
            evaluation_periods=1,
            datapoints_to_alarm=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING)
        reboot_skipped_alarm.add_alarm_action(cw_actions.SnsAction(sim_alarms_topic))
        reboot_skipped_alarm.add_ok_action(cw_actions.SnsAction(sim_alarms_topic))

        # ── Daily FWE host refresh (spec 2026-09-28-fwe-host-isotp-leak D1) ──────
        #
        # A running fwe-agent leaks one bound ISO-TP socket per unanswered UDS
        # request (FWE v1.3.2 ExampleUDSInterface::executeRequest() returns without
        # disconnect(); the destructor is `= default`). Each socket pins ~256 KB of
        # unreclaimable kernel memory, so a t4g.medium reaches ENOMEM in ~2.5 days
        # and UDS fault injection stops while ECS still reports everything healthy.
        # Patch 4 in Dockerfile.fwe fixes the leak in our image; this is the stopgap
        # that bounds host age either way, and it is also the only thing that clears
        # a host whose ECS agent has lost the control plane (agentConnected=false),
        # which no code fix can do.
        #
        # Agents are started by hand through the simulation API, so a bare host
        # replacement leaves fault injection dead until someone restarts them. This
        # function snapshots the running agents first and restarts them afterwards
        # through the same _agent_start the API uses — that is the whole reason it
        # exists rather than an ASG max_instance_lifetime of one day.
        fwe_host_refresh_lambda = lambda_.Function(self, "FweHostRefreshLambda",
            function_name=f"{prefix}-fwe-host-refresh",
            runtime=lambda_.Runtime.PYTHON_3_13,
            handler="fwe_host_refresh.handler",
            code=lambda_.Code.from_asset(_bundle_sim_lambda()),
            # Terminate + wait for a replacement (~100 s observed, 10 min ceiling)
            # + restart N agents.
            timeout=Duration.minutes(15),
            memory_size=256,
            log_retention=logs.RetentionDays.TWO_WEEKS,
            # No retries. A retry runs after the host is already gone, snapshots an
            # empty cluster, and terminates the fresh replacement — turning one
            # failed refresh into a loop that also loses the agent list.
            retry_attempts=0,
            # Serial for the same reason retries are off, and it is the same bug:
            # a second concurrent invocation snapshots the cluster while the first
            # is still mid-refresh, then terminates the replacement the first one
            # just launched. Observed live 2026-09-29 — three invocations inside
            # seven minutes churned four hosts, one of which lived 49 seconds
            # (i-01cc68beff6e0727d, 12:05:06Z -> 12:05:55Z), and each churn drops
            # the FWE agent because the ISO-TP interface is attached by hand.
            # retry_attempts=0 alone does not prevent this: it bounds ONE
            # invocation's retries, not two concurrent invocations.
            reserved_concurrent_executions=1,
            environment={
                "ECS_CLUSTER": cluster.cluster_name,
                "FWE_ASG_NAME": fwe_asg.auto_scaling_group_name,
                "FWE_TASK_DEF": fwe_agent_task_def.task_definition_arn,
                # _agent_start (imported from simulation_lambda) reads these.
                "WORKER_TASK_DEF": worker_task_def.task_definition_arn,
                "FWE_SIM_TASK_DEF": fwe_sim_task_def.task_definition_arn,
                "FWE_CAPACITY_PROVIDER": capacity_provider.capacity_provider_name,
                "WORKER_SUBNETS": ",".join([s.subnet_id for s in vpc.private_subnets]),
                "WORKER_SECURITY_GROUP": worker_sg.security_group_id,
                "SIMULATIONS_TABLE": sim_table.table_name,
                "FLEET_ENROLLMENT_TABLE_NAME": fleet_enrollment_table.table_name,
                "DEPLOYMENT_STAGE": stage,
                "AWS_REGION_NAME": self.region,
            })

        # IAM — its own role, deliberately narrower than the API function's.
        #
        # Two statements, not one, because the condition key differs by action.
        # ecs:ListTasks/DescribeTasks take no resource-level scoping, so `*` plus the
        # ecs:cluster condition is the boundary (the proven pattern used by the
        # agent-counter Lambda above). ecs:ListContainerInstances and
        # DescribeContainerInstances are resource-scoped instead — the cluster and the
        # container instances themselves — and `ecs:cluster` is NOT populated for
        # them, so a condition on it evaluates false and the grant silently does not
        # apply. Lumping all four into one conditioned statement is what broke the
        # first live invoke on 2026-09-28 with AccessDenied on ListContainerInstances
        # while all 31 tests passed. See
        # issues/2026-09-28-fwe-refresh-container-instance-reads-denied-by-cluster-condition/.
        fwe_host_refresh_lambda.add_to_role_policy(iam.PolicyStatement(
            sid="FweRefreshTaskRead",
            actions=["ecs:ListTasks", "ecs:DescribeTasks"],
            resources=["*"],
            conditions={"ArnEquals": {"ecs:cluster": cluster.cluster_arn}}))
        fwe_host_refresh_lambda.add_to_role_policy(iam.PolicyStatement(
            sid="FweRefreshContainerInstanceRead",
            actions=["ecs:ListContainerInstances", "ecs:DescribeContainerInstances"],
            resources=[
                cluster.cluster_arn,
                f"arn:aws:ecs:{self.region}:{self.account}:container-instance/{prefix}-simulation/*",
            ]))
        # Restart is RunTask on the fwe-agent family only — never the simulator or
        # worker families, which this function has no reason to launch.
        fwe_host_refresh_lambda.add_to_role_policy(iam.PolicyStatement(
            sid="FweRefreshRunAgentTask",
            actions=["ecs:RunTask"],
            resources=[
                f"arn:aws:ecs:{self.region}:{self.account}:task-definition/{prefix}-fwe-agent:*",
            ],
            conditions={"ArnEquals": {"ecs:cluster": cluster.cluster_arn}}))
        # The restart goes through _agent_start, whose _launch_revision describes the
        # fwe-agent family before run_task (see _add_start_path_policies).
        fwe_host_refresh_lambda.add_to_role_policy(
            _describe_task_definition_statement(self.region, sid="FweRefreshDescribeAgentTaskDef"))
        # _agent_start stops an existing task for the same VIN before relaunching.
        fwe_host_refresh_lambda.add_to_role_policy(iam.PolicyStatement(
            sid="FweRefreshStopTask",
            actions=["ecs:StopTask"],
            resources=[f"arn:aws:ecs:{self.region}:{self.account}:task/{prefix}-simulation/*"]))
        # RunTask requires PassRole on the roles the task definition names. Scoped to
        # those two roles and conditioned on the ECS tasks service so the grant
        # cannot be used to hand either role anywhere else.
        fwe_host_refresh_lambda.add_to_role_policy(iam.PolicyStatement(
            sid="FweRefreshPassTaskRoles",
            actions=["iam:PassRole"],
            resources=[worker_task_role.role_arn,
                       *([fwe_car_task_role.role_arn] if fwe_car_task_role else []),
                       exec_role.role_arn],
            conditions={"StringEquals": {"iam:PassedToService": "ecs-tasks.amazonaws.com"}}))
        # Replacement goes through the Auto Scaling group, which launches a new
        # instance. Scoped to this ASG; notably NOT ec2:TerminateInstances (which
        # cannot be ASG-scoped) and NOT autoscaling:SetDesiredCapacity.
        fwe_host_refresh_lambda.add_to_role_policy(iam.PolicyStatement(
            sid="FweRefreshTerminateInGroup",
            actions=["autoscaling:TerminateInstanceInAutoScalingGroup"],
            resources=[fwe_asg.auto_scaling_group_arn]))
        # DescribeAutoScalingGroups takes no resource-level scoping.
        fwe_host_refresh_lambda.add_to_role_policy(iam.PolicyStatement(
            sid="FweRefreshDescribeAsg",
            actions=["autoscaling:DescribeAutoScalingGroups"],
            resources=["*"]))
        # _agent_start reads the device cert for the VIN and resolves vehicleId.
        # Two tables by name — not the {prefix}-storage-* wildcard the API function
        # carries, which spans ~15 tables.
        fwe_host_refresh_lambda.add_to_role_policy(iam.PolicyStatement(
            sid="FweRefreshVehicleReads",
            actions=["dynamodb:GetItem", "dynamodb:Scan"],
            resources=[
                f"arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-vehicle-certificates",
                f"arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-vehicles",
            ]))
        # _agent_start reads the vehicle's assigned location (one GetItem by key) so a
        # relaunched agent idles where the car belongs rather than at the sidecar's New
        # York default; without it every restart is refused (fail closed).
        # issues/2026-11-04-hand-started-agent-idles-in-new-york/
        fwe_host_refresh_lambda.add_to_role_policy(iam.PolicyStatement(
            sid="FweRefreshVehicleLocationRead",
            actions=["dynamodb:GetItem"],
            resources=[
                f"arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-storage-fleet-locations",
            ]))
        fwe_host_refresh_lambda.add_to_role_policy(iam.PolicyStatement(
            sid="FweRefreshIotEndpoint",
            actions=["iot:DescribeEndpoint"],
            resources=["*"]))

        # 08:00 UTC — 01:00 PT / 04:00 ET, outside any demo window.
        # `day="*"` with no `week_day`: EventBridge cron requires EXACTLY ONE of
        # day-of-month / day-of-week to be `?`, never both. Specifying week_day="?"
        # and letting day default also to `?` renders `cron(0 8 ? * ? *)`, which
        # CloudFormation rejects at create time with "Parameter ScheduleExpression is
        # not valid" — it failed this stack's deploy on 2026-09-28 and rolled it back.
        events.Rule(self, "FweHostRefreshSchedule",
            rule_name=f"{prefix}-fwe-host-refresh",
            description=(f"Replace the {prefix}-simulation FWE host daily and restart the "
                         "agents it was running (ISO-TP kernel-memory leak stopgap — "
                         "issues/2026-08-04-can-rcvlist-orphaned-filter-leak/)"),
            schedule=events.Schedule.cron(minute="0", hour="8", day="*", month="*",
                                          year="*"),
            targets=[events_targets.LambdaFunction(
                fwe_host_refresh_lambda,
                # Same reasoning as retry_attempts=0 on the function.
                retry_attempts=0)])

        # 4. Host memory low — the alarm whose absence let the leak wedge two hosts
        #    silently. `breaching` on missing data is deliberate: a sampler that
        #    stops publishing hides exactly what this watches, and it is the same
        #    blind spot as a full host. A daily refresh gap is ~2 min, well inside
        #    the 15-minute window.
        host_memory_alarm = cloudwatch.Alarm(self, "FweHostMemoryLowAlarm",
            alarm_name=f"{prefix}-fwe-host-memory-low",
            alarm_description=(
                "FWE simulation host is running out of memory, or its metrics "
                "sampler has stopped reporting. The ISO-TP socket leak fills "
                "unreclaimable kernel memory and stops UDS fault injection while "
                "ECS still reports the host healthy. Check CanIsotpSockets in "
                f"{_FWE_HOST_METRIC_NAMESPACE} and see "
                "issues/2026-08-04-can-rcvlist-orphaned-filter-leak/."),
            metric=cloudwatch.Metric(
                namespace=_FWE_HOST_METRIC_NAMESPACE,
                metric_name="MemAvailablePercent",
                dimensions_map={"ClusterName": cluster.cluster_name},
                period=Duration.minutes(5),
                statistic="Minimum"),
            threshold=25,
            comparison_operator=cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD,
            evaluation_periods=3,
            datapoints_to_alarm=3,
            treat_missing_data=cloudwatch.TreatMissingData.BREACHING)
        host_memory_alarm.add_alarm_action(cw_actions.SnsAction(sim_alarms_topic))
        host_memory_alarm.add_ok_action(cw_actions.SnsAction(sim_alarms_topic))

        # 5. Refresh failed — a refresh that terminates the host and then fails to
        #    restart the agents is the outcome this stopgap exists to prevent, so it
        #    must not be silent. The handler raises on a failed replacement or any
        #    failed restart.
        refresh_failed_alarm = cloudwatch.Alarm(self, "FweHostRefreshFailedAlarm",
            alarm_name=f"{prefix}-fwe-host-refresh-failed",
            alarm_description=(
                "The daily FWE host refresh failed. The host may have been replaced "
                "with no agents restarted, which leaves UDS fault injection dead. "
                "Check the Lambda logs, then restart agents via "
                "POST /api/simulation/agent/start."),
            metric=fwe_host_refresh_lambda.metric_errors(
                period=Duration.hours(1), statistic="Sum"),
            threshold=1,
            comparison_operator=cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD,
            evaluation_periods=1,
            datapoints_to_alarm=1,
            treat_missing_data=cloudwatch.TreatMissingData.NOT_BREACHING)
        refresh_failed_alarm.add_alarm_action(cw_actions.SnsAction(sim_alarms_topic))
        refresh_failed_alarm.add_ok_action(cw_actions.SnsAction(sim_alarms_topic))

        # ── Live-tier Lambdas (adp-cs2-live spec task 6.3) ──────────────
        # Both run from the same sim Lambda asset (same code=_bundle_sim_lambda()).
        # Neither is wired to API Gateway — no lambda:Permission is added.
        _lt_adp_region  = _fi_naming.ADP_REGION
        _lt_adp_db      = f"adp_{stage}_fleet_rebalance"
        _lt_workgroup   = _fi_naming.workgroup_name(stage)
        _lt_results_bkt = _fi_naming.results_bucket_name(stage, self.account)
        _lt_results_pfx = _fi_naming.RESULTS_PREFIX
        _lt_lake_bkt    = _fi_naming.adp_lake_bucket_name(stage, self.account)

        def _ddb_arn(suffix: str) -> str:
            return (f"arn:aws:dynamodb:{self.region}:{self.account}:"
                    f"table/{prefix}-storage-{suffix}")

        # ── LiveTierPlanner role ─────────────────────────────────────────
        # Explicit region-suffixed name (Fix B2): the LivePlanTable resource
        # policy in storage_stack.py lists this role's ARN as an exception.
        # Both stacks import _live_tier_naming so they cannot drift.
        planner_role = iam.Role(self, "LiveTierPlannerRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            role_name=_lt_naming.planner_role_name(stage, self.region),
            managed_policies=[iam.ManagedPolicy.from_aws_managed_policy_name(
                "service-role/AWSLambdaBasicExecutionRole")])
        planner_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:Query", "dynamodb:GetItem", "dynamodb:PutItem"],
            resources=[_ddb_arn("live-plan")]))
        planner_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:Query"],
            resources=[_ddb_arn("record-coverage")]))
        planner_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem"],
            resources=[_ddb_arn("vehicles"), _ddb_arn("fleet-locations")]))
        # Athena/S3/Glue/LF — mirrors managed_history_topup_stack.py role grants
        planner_role.add_to_policy(iam.PolicyStatement(
            sid="LTAthenaQueryExecution",
            actions=["athena:StartQueryExecution", "athena:GetQueryExecution",
                     "athena:GetQueryResults", "athena:StopQueryExecution"],
            resources=[self.format_arn(service="athena", region=_lt_adp_region,
                                       resource="workgroup", resource_name=_lt_workgroup)]))
        planner_role.add_to_policy(iam.PolicyStatement(
            sid="LTAthenaResultsS3Access",
            actions=["s3:PutObject", "s3:GetObject"],
            resources=[f"arn:aws:s3:::{_lt_results_bkt}/{_lt_results_pfx}*"]))
        planner_role.add_to_policy(iam.PolicyStatement(
            sid="LTAthenaResultsBucketLocation",
            actions=["s3:GetBucketLocation"],
            resources=[f"arn:aws:s3:::{_lt_results_bkt}"]))
        planner_role.add_to_policy(iam.PolicyStatement(
            sid="LTAthenaResultsBucketList",
            actions=["s3:ListBucket"],
            resources=[f"arn:aws:s3:::{_lt_results_bkt}"],
            conditions={"StringLike": {"s3:prefix": [
                _lt_results_pfx, f"{_lt_results_pfx}*"]}}))
        planner_role.add_to_policy(iam.PolicyStatement(
            sid="LTBookingRequestsS3Read",
            actions=["s3:GetObject"],
            resources=[f"arn:aws:s3:::{_lt_lake_bkt}/{_BOOKING_REQUESTS_PREFIX}/*"]))
        planner_role.add_to_policy(iam.PolicyStatement(
            sid="LTBookingRequestsS3List",
            actions=["s3:ListBucket"],
            resources=[f"arn:aws:s3:::{_lt_lake_bkt}"],
            conditions={"StringLike": {"s3:prefix": [
                _BOOKING_REQUESTS_PREFIX, f"{_BOOKING_REQUESTS_PREFIX}/*"]}}))
        planner_role.add_to_policy(iam.PolicyStatement(
            sid="LTAdpLakeBucketLocation",
            actions=["s3:GetBucketLocation"],
            resources=[f"arn:aws:s3:::{_lt_lake_bkt}"]))
        planner_role.add_to_policy(iam.PolicyStatement(
            sid="LTAdpLakeKmsDecrypt",
            actions=["kms:Decrypt", "kms:DescribeKey"],
            resources=[f"arn:aws:kms:{_lt_adp_region}:{self.account}:key/*"],
            conditions={"StringEquals": {
                "kms:ViaService": f"s3.{_lt_adp_region}.amazonaws.com"}}))
        planner_role.add_to_policy(iam.PolicyStatement(
            sid="LTGlueFleetRebalanceRead",
            actions=["glue:GetDatabase", "glue:GetTable", "glue:GetPartitions"],
            resources=[
                self.format_arn(service="glue", region=_lt_adp_region,
                                resource="catalog",
                                arn_format=ArnFormat.NO_RESOURCE_NAME),
                self.format_arn(service="glue", region=_lt_adp_region,
                                resource="database", resource_name=_lt_adp_db),
                self.format_arn(service="glue", region=_lt_adp_region,
                                resource="table",
                                resource_name=f"{_lt_adp_db}/booking_requests"),
            ]))
        planner_role.add_to_policy(iam.PolicyStatement(
            sid="LTLakeFormationGetDataAccess",
            actions=["lakeformation:GetDataAccess"],
            resources=["*"]))
        # ── Task 5.3 additions to planner role ──────────────────────────
        # Snapshot GetItem: planner_run._make_snapshot_fn reads the vehicle-
        # snapshot table to populate startOdometer/startSoc/startTread on
        # live-tier drive items.
        planner_role.add_to_policy(iam.PolicyStatement(
            sid="LTPlannerSnapshotRead",
            actions=["dynamodb:GetItem"],
            resources=[_ddb_arn("vehicle-snapshot")]))
        # ECS read for n_non_live_tier: planner_handler calls make_count_fwe_tasks()
        # to count RUNNING fwe-agent tasks (Marcus's all-day agent etc.) so the
        # stagger cap is computed from live ECS state, not a hard-coded constant.
        # ecs:ListTasks and ecs:DescribeTasks do not support resource-level
        # restrictions (per AWS docs); cluster condition limits the scope.
        planner_role.add_to_policy(iam.PolicyStatement(
            sid="LTPlannerEcsCount",
            actions=["ecs:ListTasks", "ecs:DescribeTasks"],
            resources=["*"],
            conditions={"ArnEquals": {"ecs:cluster": cluster.cluster_arn}}))

        # ── LiveTierPlanner function ──────────────────────────────────────
        planner_fn = lambda_.Function(self, "LiveTierPlanner",
            function_name=f"{prefix}-live-tier-planner",
            runtime=lambda_.Runtime.PYTHON_3_13,
            handler="live_tier_handlers.planner_handler",
            code=lambda_.Code.from_asset(_bundle_sim_lambda()),
            timeout=Duration.seconds(300),
            reserved_concurrent_executions=1,
            role=planner_role,
            environment={
                "LIVE_PLAN_TABLE":        f"{prefix}-storage-live-plan",
                "RECORD_COVERAGE_TABLE":  f"{prefix}-storage-record-coverage",
                "VEHICLES_TABLE":         f"{prefix}-storage-vehicles",
                "FLEET_LOCATIONS_TABLE":  f"{prefix}-storage-fleet-locations",
                "DEPLOYMENT_STAGE":       stage,
                "ADP_REGION":             _lt_adp_region,
                "ADP_BOOKINGS_DATABASE":  _lt_adp_db,
                "ADP_ATHENA_WORKGROUP":   _lt_workgroup,
            })

        # ── LiveTierDispatcher role ──────────────────────────────────────
        # ── LiveTierDispatcher role ──────────────────────────────────────
        # Explicit region-suffixed name (Fix B2): the LivePlanTable resource
        # policy in storage_stack.py lists this role's ARN as an exception.
        dispatcher_role = iam.Role(self, "LiveTierDispatcherRole",
            assumed_by=iam.ServicePrincipal("lambda.amazonaws.com"),
            role_name=_lt_naming.dispatcher_role_name(stage, self.region),
            managed_policies=[iam.ManagedPolicy.from_aws_managed_policy_name(
                "service-role/AWSLambdaBasicExecutionRole")])
        _add_start_path_policies(
            dispatcher_role,
            region=self.region,
            account=self.account,
            prefix=prefix,
            worker_task_def_arn=worker_task_def.task_definition_arn,
            worker_task_role_arn=worker_task_role.role_arn,
            fwe_car_task_role_arn=fwe_car_task_role.role_arn if fwe_car_task_role else None,
            exec_role_arn=exec_role.role_arn,
        )
        sim_table.grant_read_write_data(dispatcher_role)
        # The start paths (_start, _agent_start, _resolve_assigned_driver, the
        # campaign and event-catalog lookups) read and write the same tables the
        # sim API does; without these, every planned start fails AccessDenied at
        # 6.6 while every stubbed test passes. Named tables, not the sim API's
        # {prefix}-storage-* wildcard (security review c1 W1): storage reads on
        # the tables simulation_lambda.py names, storage writes on vehicles only.
        dispatcher_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:Query"],
            resources=[
                f"arn:aws:dynamodb:{self.region}:{self.account}:table/{fleet_enrollment_table.table_name}/index/vehicleId-index",
            ]))
        _disp_reads = ("vehicles", "drivers", "vehicle-certificates", "trips")
        dispatcher_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"],
            resources=[_ddb_arn(t) for t in _disp_reads]
                      + [f"{_ddb_arn(t)}/index/*" for t in ("vehicles", "trips")]))
        dispatcher_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:UpdateItem"],
            resources=[_ddb_arn("vehicles")]))
        # _agent_start reads the vehicle's assigned location when a plan item carries no
        # coordinates (the FWE_LIVE_DRIVES_ENABLED=False agent-only items); one GetItem.
        # issues/2026-11-04-hand-started-agent-idles-in-new-york/
        dispatcher_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem"],
            resources=[_ddb_arn("fleet-locations")]))
        dispatcher_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan", "dynamodb:UpdateItem", "dynamodb:PutItem"],
            resources=[
                f"arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-campaigns",
                f"arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-campaigns/index/*",
            ]))
        # The start paths' dtc_code lookup reads the event catalog; read only (see the sim
        # API's SimEventCatalogRead above).
        dispatcher_role.add_to_policy(iam.PolicyStatement(
            sid="DispatcherEventCatalogRead",
            actions=["dynamodb:GetItem", "dynamodb:Query", "dynamodb:Scan"],
            resources=[f"arn:aws:dynamodb:{self.region}:{self.account}:table/{prefix}-event-catalog"]))
        dispatcher_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:Query", "dynamodb:GetItem",
                     "dynamodb:UpdateItem", "dynamodb:PutItem"],
            resources=[_ddb_arn("live-plan")]))
        dispatcher_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:Query"],
            resources=[_ddb_arn("record-coverage")]))
        # Depot sessions (write_depot_session -> charging_session_writer.write_session:
        # a conditional PutItem, then GetItem on a conflict). Named here since the
        # wildcard went (security review c2 W1-REG).
        dispatcher_role.add_to_policy(iam.PolicyStatement(
            actions=["dynamodb:PutItem", "dynamodb:GetItem"],
            resources=[_ddb_arn("charging-sessions")]))
        # Groundings (live_tier.groundings_reader.open_grounding_ids: a consistent Query on
        # the table's own key, all pages): a grounded vehicle's drive is not started. Read
        # only, the table itself, no index; the table's resource policy denies writes to all
        # but the FI role anyway.
        dispatcher_role.add_to_policy(iam.PolicyStatement(
            sid="LTDispatcherGroundingsRead",
            actions=["dynamodb:Query"],
            resources=[_ddb_arn("vehicle-groundings")]))

        # ── LiveTierDispatcher function ──────────────────────────────────
        dispatcher_fn = lambda_.Function(self, "LiveTierDispatcher",
            function_name=f"{prefix}-live-tier-dispatcher",
            runtime=lambda_.Runtime.PYTHON_3_13,
            handler="live_tier_handlers.dispatcher_handler",
            code=lambda_.Code.from_asset(_bundle_sim_lambda()),
            timeout=Duration.seconds(180),
            reserved_concurrent_executions=1,
            role=dispatcher_role,
            environment={
                # Sim API env (dispatcher calls simulation_lambda helpers directly)
                "ECS_CLUSTER":              cluster.cluster_name,
                "WORKER_TASK_DEF":          worker_task_def.task_definition_arn,
                "FWE_TASK_DEF":             fwe_agent_task_def.task_definition_arn,
                "FWE_SIM_TASK_DEF":         fwe_sim_task_def.task_definition_arn,
                "FWE_CAPACITY_PROVIDER":    capacity_provider.capacity_provider_name,
                "WORKER_SUBNETS":           ",".join([s.subnet_id for s in vpc.private_subnets]),
                "WORKER_SECURITY_GROUP":    worker_sg.security_group_id,
                "SIMULATIONS_TABLE":        sim_table.table_name,
                "FLEET_ENROLLMENT_TABLE_NAME": fleet_enrollment_table.table_name,
                "DEPLOYMENT_STAGE":         stage,
                "AWS_REGION_NAME":          self.region,
                # Live-tier additions
                "LIVE_PLAN_TABLE":          f"{prefix}-storage-live-plan",
                "RECORD_COVERAGE_TABLE":    f"{prefix}-storage-record-coverage",
                "CHARGING_SESSIONS_TABLE":  f"{prefix}-storage-charging-sessions",
                "GROUNDINGS_TABLE":         f"{prefix}-storage-vehicle-groundings",
            })

        # worker_task_role charging-sessions grant: the existing
        # "{prefix}-*" DynamoDB statement on worker_task_role already grants
        # PutItem and GetItem on {prefix}-storage-charging-sessions.
        # No additional statement is needed.

        # ── LiveTier EventBridge Scheduler ────────────────────────────────
        # Schedule state. An explicit context flag (-c live_tier_schedules_enabled=...)
        # decides for that one deploy. Without it, the stored value in
        # deployment/config/<stage>.env (LIVE_TIER_SCHEDULES_ENABLED) decides, so a
        # `make` target or a bare `cdk deploy` that omits the flag keeps the stored
        # state instead of reverting to DISABLED. No stored value: DISABLED.
        _sched_ctx = self.node.try_get_context("live_tier_schedules_enabled")
        if _sched_ctx is not None:
            _schedules_on = str(_sched_ctx).lower() in ("true", "1", "yes")
        else:
            _schedules_on = read_stage_bool(stage, "LIVE_TIER_SCHEDULES_ENABLED") is True
        _sched_state = "ENABLED" if _schedules_on else "DISABLED"

        # Schedule group
        _sched_group_name = f"{prefix}-live-tier"
        schedule_group = scheduler.CfnScheduleGroup(self, "LiveTierScheduleGroup",
            name=_sched_group_name,
            tags=[CfnTag(key="cms:tier", value="live")])

        # Scheduler execution role — invokes only the two live-tier Lambdas, and only
        # schedules in this group may assume it (security review c1 W2; AWS's
        # confused-deputy guidance: aws:SourceArn is the schedule group's ARN).
        sched_exec_role = iam.Role(self, "LiveTierSchedulerExecRole",
            assumed_by=iam.ServicePrincipal(
                "scheduler.amazonaws.com",
                conditions={"StringEquals": {
                    "aws:SourceAccount": self.account,
                    "aws:SourceArn": (f"arn:aws:scheduler:{self.region}:{self.account}:"
                                      f"schedule-group/{_sched_group_name}")}}))
        sched_exec_role.add_to_policy(iam.PolicyStatement(
            actions=["lambda:InvokeFunction"],
            resources=[planner_fn.function_arn, dispatcher_fn.function_arn]))

        # Common target template pieces
        def _sched_target(fn: lambda_.Function, action: str, max_retries: int) -> scheduler.CfnSchedule.TargetProperty:
            return scheduler.CfnSchedule.TargetProperty(
                arn=fn.function_arn,
                role_arn=sched_exec_role.role_arn,
                input=json.dumps({
                    "source":        "cms.live-tier.scheduler",
                    "action":        action,
                    "scheduledTime": "<aws.scheduler.scheduled-time>",
                }),
                retry_policy=scheduler.CfnSchedule.RetryPolicyProperty(
                    maximum_retry_attempts=max_retries))

        _flex_off = scheduler.CfnSchedule.FlexibleTimeWindowProperty(mode="OFF")

        # Plan schedule — daily 05:30 UTC
        plan_schedule = scheduler.CfnSchedule(self, "LiveTierPlanSchedule",
            name=f"{prefix}-live-tier-plan",
            group_name=schedule_group.name,
            schedule_expression="cron(30 5 * * ? *)",
            schedule_expression_timezone="UTC",
            flexible_time_window=_flex_off,
            target=_sched_target(planner_fn, "plan", 2),
            state=_sched_state)
        # B-W3: explicit DependsOn so CloudFormation creates the group first.
        plan_schedule.add_dependency(schedule_group)

        # Dispatch schedule — every 5 minutes
        dispatch_schedule = scheduler.CfnSchedule(self, "LiveTierDispatchSchedule",
            name=f"{prefix}-live-tier-dispatch",
            group_name=schedule_group.name,
            schedule_expression="rate(5 minutes)",
            schedule_expression_timezone="UTC",
            flexible_time_window=_flex_off,
            target=_sched_target(dispatcher_fn, "dispatch", 0),
            state=_sched_state)
        # B-W3: same dependency on the group.
        dispatch_schedule.add_dependency(schedule_group)

        # ── LiveTier alarms ───────────────────────────────────────────────
        # Helper: scheduler namespace metric scoped to this group
        def _sched_metric(metric_name: str) -> cloudwatch.Metric:
            return cloudwatch.Metric(
                namespace="AWS/Scheduler",
                metric_name=metric_name,
                dimensions_map={"ScheduleGroup": _sched_group_name},
                period=Duration.minutes(5),
                statistic="Sum")

        def _lt_metric(metric_name: str, period_min: int) -> cloudwatch.Metric:
            return cloudwatch.Metric(
                namespace="CMS/LiveTier",
                metric_name=metric_name,
                dimensions_map={"Stage": stage},
                period=Duration.minutes(period_min),
                statistic="Sum")

        def _make_alarm(construct_id: str, alarm_name: str, desc: str,
                        metric: cloudwatch.Metric, threshold: int,
                        op: cloudwatch.ComparisonOperator,
                        eval_periods: int,
                        missing: cloudwatch.TreatMissingData) -> cloudwatch.Alarm:
            a = cloudwatch.Alarm(self, construct_id,
                alarm_name=alarm_name,
                alarm_description=desc,
                metric=metric,
                threshold=threshold,
                comparison_operator=op,
                evaluation_periods=eval_periods,
                datapoints_to_alarm=eval_periods,
                treat_missing_data=missing)
            a.add_alarm_action(cw_actions.SnsAction(sim_alarms_topic))
            a.add_ok_action(cw_actions.SnsAction(sim_alarms_topic))
            return a

        _GT = cloudwatch.ComparisonOperator.GREATER_THAN_OR_EQUAL_TO_THRESHOLD
        _LT = cloudwatch.ComparisonOperator.LESS_THAN_THRESHOLD
        _NB = cloudwatch.TreatMissingData.NOT_BREACHING
        _BR = cloudwatch.TreatMissingData.BREACHING

        # AWS/Scheduler errors on this group
        _make_alarm("LTSchedulerTargetErrorAlarm",
            f"{prefix}-lt-scheduler-target-error",
            "EventBridge Scheduler target-error on live-tier group",
            _sched_metric("TargetErrorCount"), 1, _GT, 1, _NB)

        _make_alarm("LTSchedulerDroppedInvocationAlarm",
            f"{prefix}-lt-scheduler-dropped-invocation",
            "EventBridge Scheduler dropped invocation on live-tier group",
            _sched_metric("InvocationDroppedCount"), 1, _GT, 1, _NB)

        # Lambda Errors for each live-tier function
        _make_alarm("LTPlannerErrorsAlarm",
            f"{prefix}-lt-planner-errors",
            "LiveTierPlanner Lambda errors",
            planner_fn.metric_errors(period=Duration.minutes(5), statistic="Sum"),
            1, _GT, 1, _NB)

        _make_alarm("LTDispatcherErrorsAlarm",
            f"{prefix}-lt-dispatcher-errors",
            "LiveTierDispatcher Lambda errors",
            dispatcher_fn.metric_errors(period=Duration.minutes(5), statistic="Sum"),
            1, _GT, 1, _NB)

        # CMS/LiveTier PlannedNotStarted
        _make_alarm("LTPlannedNotStartedAlarm",
            f"{prefix}-lt-planned-not-started",
            "Live-tier plans with no dispatch start in 30 min",
            _lt_metric("PlannedNotStarted", 15), 1, _GT, 1, _NB)

        # B-W1 / A-W8: alarms on per-run planner and dispatcher metrics that
        # were previously unalarmed — a fleet-wide failure would raise nothing.
        _make_alarm("LTFailedAlarm",
            f"{prefix}-lt-failed",
            "Live-tier dispatcher reported >=1 Failed item in a 15-min window",
            _lt_metric("Failed", 15), 1, _GT, 1, _NB)

        _make_alarm("LTPlanErrorsAlarm",
            f"{prefix}-lt-plan-errors",
            "LiveTierPlanner reported >=1 PlanErrors in a planner run (1-day period)",
            _lt_metric("PlanErrors", 1440), 1, _GT, 1, _NB)

        _make_alarm("LTBookingsReadErrorsAlarm",
            f"{prefix}-lt-bookings-read-errors",
            "LiveTierPlanner reported >=1 BookingsReadErrors in a planner run (1-day period)",
            _lt_metric("BookingsReadErrors", 1440), 1, _GT, 1, _NB)

        _make_alarm("LTDriftAlarm",
            f"{prefix}-lt-drift",
            "LiveTierPlanner reported >=1 Drift in a planner run (1-day period)",
            _lt_metric("Drift", 1440), 1, _GT, 1, _NB)

        # Heartbeat alarms — only when schedules are enabled
        if _schedules_on:
            _make_alarm("LTDispatcherHeartbeatAlarm",
                f"{prefix}-lt-dispatcher-heartbeat",
                "LiveTierDispatcher did not record a run in the last 15 min",
                _lt_metric("Runs", 15), 1, _LT, 1, _BR)

            _make_alarm("LTPlannerHeartbeatAlarm",
                f"{prefix}-lt-planner-heartbeat",
                "LiveTierPlanner did not record a run in the last day",
                _lt_metric("PlannerRuns", 1440), 1, _LT, 1, _BR)

        # ── Outputs ──────────────────────────────────────────────────────
        CfnOutput(self, "SimulationApiUrl", value=sim_api.url,
                  description="Simulation API endpoint - add to runtimeConfig.json as simulationApiEndpoint")
        CfnOutput(self, "ClusterName", value=cluster.cluster_name)
        CfnOutput(self, "WorkerTaskDefArn", value=worker_task_def.task_definition_arn)
        CfnOutput(self, "FweTaskDefArn", value=fwe_task_def.task_definition_arn)
        CfnOutput(self, "SimulationsTableName", value=sim_table.table_name)
        CfnOutput(self, "SimulationAlarmsTopicArn",
                  value=sim_alarms_topic.topic_arn,
                  description="SNS topic for FWE cluster alarms — operators subscribe out-of-band")
        CfnOutput(self, "AgentCounterFunctionName",
                  value=agent_counter_lambda.function_name,
                  description="Scheduled Lambda publishing FWE/Cluster metrics")
        CfnOutput(self, "FweHostRefreshFunctionName",
                  value=fwe_host_refresh_lambda.function_name,
                  description=("Daily FWE host refresh + agent restart. Invoke with "
                               '{"dryRun": true} to preview, {"force": true} to skip '
                               "the host-age floor."))

        # Platform contract keys (spec 2026-12-17-platform-core-modules, Design § 1).
        _platform_keys.write_platform_keys(self, stage, "simulation", {"simulation/api-url": sim_api.url})
