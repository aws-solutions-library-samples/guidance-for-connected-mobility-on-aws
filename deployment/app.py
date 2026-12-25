#!/usr/bin/env python3
"""
Connected Mobility Solution - Modular CDK Application

This application provides a modular approach to deploying the CMS infrastructure
with separate stacks for each major component.
"""

import os
import sys
from pathlib import Path

# First: refuse to synth when shared/ (the aws-vehicle-platform-shared submodule) isn't the pinned checkout
# (spec 2026-12-17-platform-core-modules D3). The message names the fix: `make init`.
import shared_guard
shared_guard.enforce()

# Before any stack import: the stacks stage Lambda assets in fixed directories under stacks/.build/, so two synths
# in one checkout must not overlap (synth_lock.py, issues/2026-09-16-concurrent-cdk-synth-collides-on-shared-build-dir/).
import synth_lock
synth_lock.acquire()

from aws_cdk import App, Environment, Aspects
from stacks.data_processing_stack import DataProcessingStack
from stacks.iot_stack import IoTStack
from stacks.msk_stack import MSKStack
from stacks.flink_stack import FlinkStack
from stacks.storage_stack import StorageStack
from stacks.ui_stack import UIStack
from stacks.waf_stack import WafStack
from stacks.fleet_intelligence_analytics_stack import FleetIntelligenceAnalyticsStack
from stacks.telemetry_integration_stack import TelemetryIntegrationStack
from stacks.fwe_telemetry_stack import FweTelemetryStack
from stacks.campaign_status_stack import CampaignStatusStack
from stacks.simulation_stack import SimulationStack
from stacks.commands_stack import CommandsStack
from stacks.eval_user_stack import EvalUserStack
from aspects.bucket_retain_aspect import BucketRetainAspect
from aspects.domain_alias_guard import enforce_ui_domain_alias

# Committed source-of-truth for the CMS UI custom domains, by stage.
# enforce_ui_domain_alias (called after the UI stack is built) aborts synth if a
# home-region deploy for one of these stages would drop the alias — i.e. the
# uiCustomDomain/uiCustomDomainCertArn context was not supplied. The matching
# domain/cert live in config/<stage>.env so the canonical deploy supplies them.
# Replace these placeholder values with your own custom domains, or leave the
# map empty to skip the alias-guard check entirely (default *.cloudfront.net).
UI_CUSTOM_DOMAIN_BY_STAGE = {
    # stage: (expected_alias, home_region)
    "staging": ("staging.fleet.example.com", "us-west-2"),
    "prod": ("fleet.example.com", "us-east-1"),
}

# Configuration
AWS_ACCOUNT = os.environ.get('CDK_DEFAULT_ACCOUNT')
# Region precedence: explicit AWS_REGION (set by harness/CI/operator for THIS
# deploy) wins over CDK_DEFAULT_REGION (auto-derived by `aws configure` from
# operator's primary region — often a stale leak across cross-region work).
# Fallback chain: AWS_REGION → CDK_DEFAULT_REGION → 'us-west-2'.
# Issue: 2026-06-04-cms-app-py-region-precedence-inversion (fixed 2026-06-08).
AWS_REGION = os.environ.get('AWS_REGION') or os.environ.get('CDK_DEFAULT_REGION') or 'us-west-2'
DEPLOYMENT_STAGE = os.environ.get('DEPLOYMENT_STAGE', 'dev')
MSK_CLUSTER_ARN = os.environ.get('MSK_CLUSTER_ARN')
MSK_VPC_ID = os.environ.get('MSK_VPC_ID')
MSK_SECURITY_GROUP_ID = os.environ.get('MSK_SECURITY_GROUP_ID')
MSK_SUBNET_IDS = os.environ.get('MSK_SUBNET_IDS', '').split(',') if os.environ.get('MSK_SUBNET_IDS') else None
FLINK_ALARM_EMAIL = os.environ.get('FLINK_ALARM_EMAIL')

app = App()

# ── Stage owner Region (spec 2026-12-15-us-east-1-stage-owner) ────────────────
# cms-<stage>-ui-waf, cms-<stage>-ui-analytics and cms-<stage>-ota-detection-global live in us-east-1 and hold
# stage-wide things, so one Region per stage owns them: CMS_STAGE_OWNER_REGION (or -c stageOwnerRegion), default the
# deploying Region. Another Region deploying the same stage is a consumer: the app leaves those three stacks out
# (so its deploy/destroy cannot reach them) and its Fleet Intelligence caches go under
# fleet-intelligence/regions/<region>/. Set in context before any stack is built; stacks/_stage_owner.py reads it.
from stacks import _stage_owner
STAGE_OWNER_REGION = _stage_owner.resolve_owner_region(AWS_REGION, app.node.try_get_context(_stage_owner.CONTEXT_KEY))
app.node.set_context(_stage_owner.CONTEXT_KEY, STAGE_OWNER_REGION)
IS_STAGE_OWNER = STAGE_OWNER_REGION == AWS_REGION
print(f"Stage {DEPLOYMENT_STAGE}: owner Region {STAGE_OWNER_REGION}; this deploy ({AWS_REGION}) is "
      + ("the owner" if IS_STAGE_OWNER else "a consumer: the three us-east-1 stage stacks are not in this app"),
      file=sys.stderr)
# The three us-east-1 stage stacks, locked to the owner at the end of this file.
_stage_owner_stacks = []

# Add CDK-nag security checks (optional - comment out if cdk-nag not installed)
try:
    from cdk_nag import AwsSolutionsChecks
    Aspects.of(app).add(AwsSolutionsChecks(verbose=True))
    print("✅ CDK-nag security checks enabled")
except ImportError:
    print("⚠️  CDK-nag not installed - skipping security checks")

# Environment configuration
env = Environment(account=AWS_ACCOUNT, region=AWS_REGION)

# Stack naming convention
stack_prefix = f"cms-{DEPLOYMENT_STAGE}"

# CS portal sign-in settings (issues/2026-12-15-cs-portal-signin-runbook-override), resolved once and passed to
# every stack whose Lambdas pin the portal's app client: UI (main_api, FI, Command Center), data processing,
# simulation, subscriptions and OTA. Context, else env, else config/<stage>.env (read from the file, so a bare `cdk`
# run that didn't source it resolves the same values). Unset, every backend reads the portal's client and the
# templates are unchanged; set, every backend gets the literal id and none imports cms-<stage>-ui-cs-portal-client-id.
from stacks import cs_portal_sign_in
from aspects.provisioning_guards import _stage_env_values as _stage_env_values_cs
_cs_stage_file = _stage_env_values_cs(DEPLOYMENT_STAGE, (cs_portal_sign_in.CLIENT_ENV_KEY, cs_portal_sign_in.IDP_ENV_KEY))
_cs_portal_client_override, _cs_override_source = cs_portal_sign_in.resolve_client_override(
    context_get=app.node.try_get_context, environ=os.environ,
    stage_file_value=_cs_stage_file.get(cs_portal_sign_in.CLIENT_ENV_KEY))
if _cs_portal_client_override:
    print(f"⚠️  CS portal client override in effect ({_cs_override_source}): every pinned backend accepts "
          f"{_cs_portal_client_override}, not /platform/{DEPLOYMENT_STAGE}/auth/clients/cs-portal")
_cs_portal_identity_provider = cs_portal_sign_in.resolve_identity_provider(
    context_get=app.node.try_get_context, environ=os.environ,
    stage_file_value=_cs_stage_file.get(cs_portal_sign_in.IDP_ENV_KEY))

# The CMS UI's own sign-in button (prompt 366): label and provider, from env, then config/<stage>.env (no context
# key: make regenerate-runtime-config writes the same two values after phase1's deploy and reads no context).
from stacks import cms_ui_sign_in
_ui_sign_in_label, _ui_identity_provider = cms_ui_sign_in.resolve(
    environ=os.environ, stage_file=_stage_env_values_cs(DEPLOYMENT_STAGE, cms_ui_sign_in.ENV_KEYS))

# 0. Data Processing Stack (Signal Catalog, Transform Manifests)
data_processing_stack = DataProcessingStack(
    app,
    f"{stack_prefix}-data-processing",
    cs_portal_client_override=_cs_portal_client_override,
    env=env,
    description="Guidance for Connected Mobility (SO9618) - Data Processing Foundation",
)
Aspects.of(data_processing_stack).add(BucketRetainAspect())

# 1. Storage Stack (DynamoDB tables) - needed by Flink and UI
storage_stack = StorageStack(
    app, 
    f"{stack_prefix}-storage",
    env=env,
    description="Guidance for Connected Mobility (SO9618) - Storage Layer"
)
Aspects.of(storage_stack).add(BucketRetainAspect())

# 2. MSK Stack (VPC + Kafka + Redis) - single VPC for all data services
msk_stack = None
if not MSK_CLUSTER_ARN:
    msk_stack = MSKStack(
        app, 
        f"{stack_prefix}-msk",
        env=env,
        description="Guidance for Connected Mobility (SO9618) - VPC, Messaging & Cache Layer"
    )

# 3. IoT Stack (Fleet Management Interface)
iot_stack = IoTStack(
    app, 
    f"{stack_prefix}-iot",
    env=env,
    description="Guidance for Connected Mobility (SO9618) - Fleet Management Interface"
)

# 4. Telemetry Integration Stack (MSK-IoT connectivity)
if os.environ.get('DEPLOY_TELEMETRY_INTEGRATION') == 'true':
    telemetry_integration_stack = TelemetryIntegrationStack(
        app,
        f"{stack_prefix}-telemetry-integration",
        env=env,
        description="Guidance for Connected Mobility (SO9618) - Telemetry Integration"
    )

# Per-app Flink code pins (spec 2026-12-21-flink-code-pins): config/flink_code_pins/<stage>-<region>.json names the JAR
# key and object version each Managed Flink app on the Flink JAR bucket runs. No file = unpinned (a new deployment).
from stacks import flink_code_pins
FLINK_CODE_PINS = flink_code_pins.load(DEPLOYMENT_STAGE, AWS_REGION)
print(f"Flink code pins: {flink_code_pins.pins_path(DEPLOYMENT_STAGE, AWS_REGION)} "
      + (f"({len(FLINK_CODE_PINS)} apps)" if FLINK_CODE_PINS else "absent: apps unpinned"), file=sys.stderr)

# 5. Flink Stack (With MSK VPC configuration)
flink_stack = FlinkStack(
    app, 
    f"{stack_prefix}-flink",
    storage_tables=storage_stack.tables,
    msk_stack=msk_stack,
    # Propagate MSK env-var config so the standalone `make deploy-flink` path
    # (where MSK_CLUSTER_ARN is set so app.py skips msk_stack creation)
    # routes through FlinkStack's `elif msk_cluster_arn:` branch and sets
    # msk_available=True. Without this, FlinkStack falls through to the
    # `else: msk_available=False` branch and the IAM auth block is skipped
    # entirely — exactly the latent regression class that caused the
    # 2026-06-11 staging Flink outage. See
    # issues/2026-06-11-flink-stack-deploy-blockers.
    msk_cluster_arn=MSK_CLUSTER_ARN,
    msk_vpc_id=MSK_VPC_ID,
    msk_security_group_id=MSK_SECURITY_GROUP_ID,
    msk_subnet_ids=MSK_SUBNET_IDS,
    flink_alarm_email=FLINK_ALARM_EMAIL,
    code_pins=FLINK_CODE_PINS,
    env=env,
    description="Guidance for Connected Mobility (SO9618) - Flink Deployment"
)
Aspects.of(flink_stack).add(BucketRetainAspect())

# 5b. FWE Telemetry Stack (CMS-native FleetWise Edge agent processing — 
#     does NOT depend on the AWS IoT FleetWise managed service, which is
#     closed to new customers Apr 2026; CMS replaces it natively.)
# Unconditional per spec 2026-09-25-cms-fleetwise-consolidation § Decision (Option B):
# FleetWise is mainline infrastructure, not an optional feature. The prior
# 'if DEPLOY_FLEETWISE == true' guard was dead in practice — config/staging.env
# always set the flag to true.
fwe_telemetry_stack = FweTelemetryStack(
    app,
    f"{stack_prefix}-fleetwise",
    code_pins=FLINK_CODE_PINS,
    env=env,
    description="Guidance for Connected Mobility (SO9618) - FleetWise Integration"
)

# 5c. Campaign Status Stack (per-car campaign sync state — spec D6)
campaign_status_stack = CampaignStatusStack(
    app,
    f"{stack_prefix}-campaign-status",
    stage=DEPLOYMENT_STAGE,
    env=env,
    description="Guidance for Connected Mobility (SO9618) - Per-Car Campaign Status"
)

# 5d. Device Policy Check Stack (spec 2026-12-21-v061-s5-s7 T4): a daily read-only
# `sim_device_policy.py --check --expect-narrow` with an alarm. Built only in the stage's owner (primary)
# Region; `make deploy-device-policy-check` refuses elsewhere. Optional context device_policy_alarm_email.
if IS_STAGE_OWNER:
    from stacks.device_policy_check_stack import DevicePolicyCheckStack
    device_policy_check_stack = DevicePolicyCheckStack(
        app,
        f"{stack_prefix}-device-policy-check",
        stage=DEPLOYMENT_STAGE,
        env=env,
        description="Guidance for Connected Mobility (SO9618) - Daily Device Policy Check",
    )

# 6. UI Stack (Frontend and API) — uses MSK stack VPC for Redis access
# ── CloudFront WAF (Phase B blocker #2) ───────────────────────────────────────
# CLOUDFRONT-scoped WAFv2 lives in us-east-1 regardless of the primary region — the
# WafStack pins that itself. Deployed for ALL stages so staging and prod do not have
# materially different security postures (staging runs the managed groups in COUNT).
#
# The WebACL ARN reaches the CloudFront distribution in ui_stack via CDK context
# (-c wafWebAclArn=...), NOT via a cross-region CFN export, which CloudFormation does
# not support. This is the same idiom the repo already uses for uiCustomDomainCertArn,
# a us-east-1 ACM ARN consumed by that same distribution. The WafStack also publishes
# the ARN to SSM at /cms/<stage>/ui-waf/web-acl-arn for operator discoverability.
#
# Two-phase on first deploy: deploy cms-<stage>-ui-waf, read the ARN, then deploy
# cms-<stage>-ui with the context flag. Documented in docs/DEPLOYMENT.md.
if IS_STAGE_OWNER:
    waf_stack = WafStack(
        app,
        f"cms-{DEPLOYMENT_STAGE}-ui-waf",
        stage=DEPLOYMENT_STAGE,
        env=env,
        termination_protection=True,
    )
    _stage_owner_stacks.append(waf_stack)

ui_stack = UIStack(
    app, 
    f"{stack_prefix}-ui",
    storage_tables=storage_stack.tables,
    msk_stack=msk_stack,
    cs_portal_client_override=_cs_portal_client_override,
    cs_portal_identity_provider=_cs_portal_identity_provider,
    ui_sign_in_label=_ui_sign_in_label,
    ui_identity_provider=_ui_identity_provider,
    env=env,
    description="Guidance for Connected Mobility (SO9618) - Presentation Layer"
)
Aspects.of(ui_stack).add(BucketRetainAspect())

# ── Fleet Intelligence analytics (Athena workgroup + results bucket) ──────────
# Spec 2026-09-10-cms-fleet-intelligence-adp-consumer § D4. Pinned to us-east-1
# by the stack itself: Athena can only read the Glue Data Catalog in its own
# Region, ADP's catalog and lake are us-east-1, and an Athena results bucket must
# be in the query's Region. On staging (us-west-2 primary) that makes this a
# cross-Region stack; on prod (us-east-1 primary) it is same-Region and still a
# separate stack, so both stages exercise one code path.
#
# ui_stack authorizes the workgroup and bucket BY NAME via
# stacks/_fleet_intelligence_naming.py — no CFN export, which CloudFormation
# cannot do across Regions anyway. Same idiom as cms-<stage>-ui-waf above.
#
# Deploy ordering: this stack must be deployed before the first live Fleet
# Intelligence cost query, because the workgroup and bucket must exist. It does
# not need to precede the cms-<stage>-ui deploy — the IAM policy is built from
# strings and synthesizes either way. See docs/DEPLOYMENT.md.
if IS_STAGE_OWNER:
    fleet_intelligence_analytics_stack = FleetIntelligenceAnalyticsStack(
        app,
        f"{stack_prefix}-ui-analytics",
        stage=DEPLOYMENT_STAGE,
        owner_region=STAGE_OWNER_REGION,
        env=env,
        termination_protection=True,
        description="Guidance for Connected Mobility (SO9618) - Fleet Intelligence Analytics (Athena, us-east-1)",
    )
    Aspects.of(fleet_intelligence_analytics_stack).add(BucketRetainAspect())
    _stage_owner_stacks.append(fleet_intelligence_analytics_stack)
# Synth-time guard: abort if a domain-bearing UI stage would synthesize WITHOUT
# its custom-domain alias in its home region (issue
# 2026-06-18-cms-ui-domain-alias-context-conditional-deploy-risk).
_ui_domain_guard = UI_CUSTOM_DOMAIN_BY_STAGE.get(DEPLOYMENT_STAGE)
if _ui_domain_guard:
    _expected_alias, _home_region = _ui_domain_guard
    enforce_ui_domain_alias(
        region=AWS_REGION,
        ui_custom_domain_attached=getattr(ui_stack, "ui_custom_domain_attached", False),
        expected_alias=_expected_alias,
        home_region=_home_region,
    )

# 6b. Eval User Stack (staging only) — dedicated Cognito user for Tier 3 eval pipeline
if DEPLOYMENT_STAGE == "staging":
    eval_user_stack = EvalUserStack(
        app,
        f"{stack_prefix}-eval-user",
        env=env,
        description="Guidance for Connected Mobility (SO9618) - Eval Pipeline User (staging only)"
    )
    eval_user_stack.add_dependency(ui_stack)

# data_processing_stack consumes Fn.import_value for ui user-pool-arn — enforce ordering
data_processing_stack.add_dependency(ui_stack)

# 7b. (Removed 2026-09-06) Bedrock Agents Stack — Virtual Fleet Operator + 4
# specialist agents were retired per spec `2026-09-05-cms-vfo-teardown`. The
# Tier 1 replacement `services/fleet_intelligence/` fills the fleet-view surface
# deterministically. See `~/.kiro/steering/agentic-tiers.md`.

# 8. Simulation Stack (Optional - ECS Fargate simulation service)
if os.environ.get('DEPLOY_SIMULATION') == 'true':
    simulation_stack = SimulationStack(
        app,
        f"{stack_prefix}-simulation",
        ui_stack=ui_stack,
        cs_portal_client_override=_cs_portal_client_override,
        env=env,
        description="Guidance for Connected Mobility (SO9618) - Simulation Service"
    )
    simulation_stack.add_dependency(ui_stack)

# 9. Commands Stack (Remote vehicle commands via IoT Core)
commands_stack = CommandsStack(
    app,
    f"{stack_prefix}-commands",
    env=env,
    description="Guidance for Connected Mobility (SO9618) - Remote Commands"
)
commands_stack.add_dependency(ui_stack)

# 9b. WebSocket Fanout Stack (ECS Fargate: Kafka -> API Gateway WebSocket)
if os.environ.get('DEPLOY_WS_FANOUT', 'true') == 'true':
    from stacks.ws_fanout_stack import WsFanoutStack
    ws_fanout_stack = WsFanoutStack(
        app,
        f"{stack_prefix}-ws-fanout",
        env=env,
        description="Guidance for Connected Mobility (SO9618) - WebSocket Telemetry Fanout"
    )


# OEM Connector Stack (conditional — only when CONNECTOR_NAME env var is set)
if os.environ.get('CONNECTOR_NAME'):
    from stacks.connector_stack import ConnectorStack
    connector_stack = ConnectorStack(
        app,
        "ConnectorStack",
        env=env,
        description="Guidance for Connected Mobility (SO9618) - OEM Connector Service"
    )

# Security g7a c1 W1: the Cognito group holding the OTA platform-admin role (SDV D34), resolved once here and passed
# to both OtaStack (Lambda env OTA_ADMIN_GROUP) and the CS portal (runtime config otaAdminGroup), so they can't
# diverge (review g7a c3 W1). Context otaAdminGroup, else env OTA_ADMIN_GROUP, else OTA_ADMIN_GROUP in
# config/<stage>.env (read from the file, so a bare `cdk` run that didn't source it resolves the same group), else
# platform-admin. Synth refuses a group internal auto-provisioning assigns.
from stacks import ota_stack as ota_stack_mod
from aspects.provisioning_guards import _require_ota_admin_group_not_auto_assigned, _stage_env_values
_ota_admin_group = ota_stack_mod.resolve_admin_group(
    context_value=app.node.try_get_context("otaAdminGroup"), environ=os.environ,
    stage_file_value=_stage_env_values(DEPLOYMENT_STAGE, ("OTA_ADMIN_GROUP",)).get("OTA_ADMIN_GROUP"))
_require_ota_admin_group_not_auto_assigned(
    stage_name=DEPLOYMENT_STAGE, ota_admin_group=_ota_admin_group, environ=dict(os.environ),
    context_enabled=app.node.try_get_context("cms.enable_internal_auto_provisioning"))
# Platform split R1 (security review p464 R1 W1): no sign-in trigger may assign a module-owned group.
from aspects.provisioning_guards import _require_module_groups_not_auto_assigned, module_group_names
_require_module_groups_not_auto_assigned(
    stage_name=DEPLOYMENT_STAGE, environ=dict(os.environ), module_groups=module_group_names())

# Connected Services UI Stack (Optional — second frontend for the Connected Services portal)
# Spec: .kiro/specs/2026-09-03-cms-connected-services-portal/ (T2.1)
# Opt-in via DEPLOY_CONNECTED_SERVICES_UI=true so a bare `make deploy-all` is unaffected
# until the portal is ready for production. The synth-connected-services Makefile target
# sets this env var directly so the stack can be synthesized in isolation.
if os.environ.get('DEPLOY_CONNECTED_SERVICES_UI') == 'true':
    from stacks.connected_services_ui_stack import ConnectedServicesUiStack
    connected_services_ui_stack = ConnectedServicesUiStack(
        app,
        f"{stack_prefix}-connected-services-ui",
        stage=DEPLOYMENT_STAGE,
        ota_admin_group=_ota_admin_group,
        env=env,
        description="Guidance for Connected Mobility (SO9618) - Connected Services Portal UI"
    )
    Aspects.of(connected_services_ui_stack).add(BucketRetainAspect())

# Connected Services Subscription Plane Stack (Optional — subscription data model)
# Spec: .kiro/specs/2026-09-10-cms-connected-services-subscriptions/ (T1.2)
#
# Opt-in via DEPLOY_SUBSCRIPTIONS=true so a bare `make deploy-all` does not
# create tables for a capability that has no wired routes yet — the same posture
# DEPLOY_CONNECTED_SERVICES_UI and DEPLOY_DMS_SERVICE_EVENTS take above. Group 1
# is table-only; the Lambdas that read it are wired in a later group.
if os.environ.get('DEPLOY_SUBSCRIPTIONS') == 'true':
    from stacks.subscriptions_stack import SubscriptionsStack
    subscriptions_stack = SubscriptionsStack(
        app,
        f"{stack_prefix}-subscriptions",
        stage=DEPLOYMENT_STAGE,
        env=env,
        cors_allowed_origin=app.node.try_get_context('connectedServicesUiCallbackOrigin') or os.environ.get('CONNECTED_SERVICES_UI_CALLBACK_ORIGIN', ''),
        cs_portal_client_override=_cs_portal_client_override,
        description="Guidance for Connected Mobility (SO9618) - Connected Services Subscription Plane"
    )

# Connected Services Consumer Stack (Optional — CMS-side feed cache table)
# Spec: .kiro/specs/2026-09-10-cms-connected-services-consumer/ (T1.5)
#
# Opt-in via DEPLOY_CONNECTED_SERVICES_CONSUMER=true. Group 1 is cache-table-only;
# the main_api proxy routes that read/write this cache are wired in Group 2 (T2.3)
# and remain gated on the producer's Group 3 gate passing on staging. Deploying
# this table alone is a no-op — no Lambda reads or writes it until Group 2 lands.
if os.environ.get('DEPLOY_CONNECTED_SERVICES_CONSUMER') == 'true':
    from stacks.connected_services_consumer_stack import ConnectedServicesConsumerStack
    connected_services_consumer_stack = ConnectedServicesConsumerStack(
        app,
        f"{stack_prefix}-connected-services-consumer",
        stage=DEPLOYMENT_STAGE,
        env=env,
        description="Guidance for Connected Mobility (SO9618) - Connected Services Consumer Cache"
    )

# DMS Service Events Stack (Optional — CMS subscribes to DMS repair-order status)
# Spec: 2026-09-02-cms-dms-service-convergence T4.4
#
# Opt-in via DEPLOY_DMS_SERVICE_EVENTS=true so a bare `make deploy-all` is
# unaffected until Group 5's read path consumes the markers this writes. The
# stack ALSO gates internally on `dmsEventBusName`: opting in on a stage with no
# DMS bus synthesizes an empty stack rather than a rule that matches nothing.
# Two gates because they answer different questions — "do we want this yet" and
# "is there a bus to subscribe to".
if os.environ.get('DEPLOY_DMS_SERVICE_EVENTS') == 'true':
    from stacks.dms_service_events_stack import DmsServiceEventsStack
    dms_service_events_stack = DmsServiceEventsStack(
        app,
        f"{stack_prefix}-dms-service-events",
        stage=DEPLOYMENT_STAGE,
        vehicles_table_name=storage_stack.tables['vehicles'].table_name,
        env=env,
        description="Guidance for Connected Mobility (SO9618) - DMS Service Event Subscriber"
    )
    dms_service_events_stack.add_dependency(storage_stack)

# Meridian Ingestion Stack — REMOVED 2026-09-19.
# Was: spec .kiro/specs/2026-09-11-cms-cs-meridian-ingestion/'s Pattern-2
# side-loading telemetry pipe (generator -> HTTP ingest -> cs-source-telemetry
# DynamoDB -> puller -> direct put_item into cms-storage-telemetry, bypassing
# cms-telemetry-preprocessed entirely). Removed per
# docs/data-products-design.md §6.3's explicit "No side-loading" rule: a
# direct row write produces no trips, no safety events, no maintenance
# alerts, and no geofence hits — silently. The correct, Kafka-native Meridian
# pipeline (MSK topic cs-product-meridian-ev -> generic OEMTelemetryProcessor,
# live-verified 2026-09-13/14) is a different, unrelated stack (no
# MeridianIngestionStack involved) and is untouched by this removal.
# See issues/2026-09-19-remove-meridian-side-loading-pipeline/.

# Managed History Top-up Stack (Optional — daily Lambda topping up managed
# fleet trip history, task 5.6, ADP convergence stage 2).
# Opt-in via CDK context -c managed_history_topup=true.
# The EventBridge rule is additionally gated by
# -c managed_history_topup_schedule_enabled=true (default: rule created DISABLED).
# Requires context keys managed_history_topup_library_bucket and
# managed_history_topup_library_key (S3 location of the route library artefact).
if app.node.try_get_context("managed_history_topup") in (True, "true", "1"):
    from stacks.managed_history_topup_stack import ManagedHistoryTopupStack
    managed_history_topup_stack = ManagedHistoryTopupStack(
        app,
        f"{stack_prefix}-managed-history-topup",
        stage=DEPLOYMENT_STAGE,
        env=env,
        description="Guidance for Connected Mobility (SO9618) - Managed Fleet History Top-up",
    )

# Vehicle Snapshot Stack (Optional — once-daily Lambda writing the managed-car
# snapshot to cms-{stage}-storage-vehicle-snapshot, task 4.1).
# Opt-in via CDK context -c vehicle_snapshot=true.
# The EventBridge rule is additionally gated by
# -c vehicle_snapshot_schedule_enabled=true (default: rule created DISABLED).
from stacks.vehicle_snapshot_stack import add_vehicle_snapshot_stack
vehicle_snapshot_stack = add_vehicle_snapshot_stack(app, stack_prefix, DEPLOYMENT_STAGE, env)

# Owner Visit History Stack (Optional — event-driven writer for completed DMS repair orders)
# Spec: .kiro/specs/2026-11-13-owner-after-visit/ (§ C)
#
# Opt-in via DEPLOY_OWNER_VISIT_HISTORY=true so a bare `make deploy-all` is
# unaffected until Group 4 deploys it. The stack ALSO gates internally on
# dmsEventBusName context or DMS_EVENT_BUS_NAME env — a stage without a DMS bus
# synthesises an empty stack rather than a rule that fires never. Two gates answer
# different questions: "do we want this yet" and "is there a bus to subscribe to".
if os.environ.get('DEPLOY_OWNER_VISIT_HISTORY') == 'true':
    from stacks.owner_visit_history_stack import OwnerVisitHistoryStack
    owner_visit_history_stack = OwnerVisitHistoryStack(
        app,
        f"{stack_prefix}-owner-visit-history",
        stage=DEPLOYMENT_STAGE,
        env=env,
        description="Guidance for Connected Mobility (SO9618) - Owner Visit History Writer"
    )

# FWE sample lake (optional, default off; spec 2026-12-01-fwe-every-sample-stored D9).
# Same switch pattern as the other optional stacks: DEPLOY_FWE_LAKE=true on the cdk command line
# (staging opts in; the public guidance does not, because the writer costs ~$165/month fixed).
# Settings live in deployment/config/fwe_lake.yaml.
if os.environ.get('DEPLOY_FWE_LAKE') == 'true':
    from stacks.fwe_lake_stack import FweLakeStack
    # The lake writer app is its own switch: DEPLOY_FWE_LAKE_WRITER=true (spec § E step 2 and
    # every deploy after it). With the switch on, a missing JAR or a missing fwe_agent.yaml
    # fails synth. Not keyed on whether the JAR happens to be built: a stack update from a
    # checkout without the JAR would otherwise delete the running writer.
    _WRITER_JAR = Path(__file__).parent.parent / "modules" / "fwe-lake-writer" / "target" / "fwe-lake-writer-1.0.0.jar"
    _FWE_AGENT_YAML = Path(__file__).parent / "config" / "fwe_agent.yaml"
    _deploy_fwe_lake_writer = os.environ.get('DEPLOY_FWE_LAKE_WRITER') == 'true'
    fwe_lake_stack = FweLakeStack(
        app,
        f"{stack_prefix}-fwe-lake",
        stage=DEPLOYMENT_STAGE,
        env=env,
        writer_jar_path=str(_WRITER_JAR) if _deploy_fwe_lake_writer else None,
        fwe_agent_yaml_path=str(_FWE_AGENT_YAML) if _deploy_fwe_lake_writer else None,
        description="Guidance for Connected Mobility (SO9618) - FWE Sample Lake"
    )
    Aspects.of(fwe_lake_stack).add(BucketRetainAspect())

# Last Known State Stack (Optional — IoT Rule + ingest Lambda + DynamoDB tables)
# Spec: .kiro/specs/2026-12-01-fwe-last-known-state/ (§ D1, D8, D10, Design B)
#
# Opt-in via DEPLOY_LKS=true so a bare `make deploy-all` is unaffected until
# this stack is ready for rollout.
if os.environ.get('DEPLOY_LKS') == 'true':
    from stacks.lks_stack import LastKnownStateStack
    lks_stack = LastKnownStateStack(
        app,
        f"{stack_prefix}-lks",
        stage=DEPLOYMENT_STAGE,
        env=env,
        description="Guidance for Connected Mobility (SO9618) - Last Known State Ingest"
    )

# OTA Stack (SDV OTA v1a: signing key, artifacts, OTA tables, OTA API, IoT rules, MSK topics).
# Always on in this branch. Deploy after the UI stack: OtaStack imports the CMS user pool ARN from
# UIStack's export cms-<stage>-ui-user-pool-arn and owns its own REST API, authorizer, runner client
# and secret on that pool (SDV spec D32); UIStack references nothing in OtaStack. MSK wiring follows FlinkStack: the in-app MSK
# stack when present, otherwise MSK_CLUSTER_ARN with MSK_VPC_ID / MSK_SECURITY_GROUP_ID /
# MSK_SUBNET_IDS (OtaStack fails synth without them: its Lambdas and Flink apps need the MSK VPC).
from aws_cdk import aws_ec2 as ec2

_ota_msk_kwargs = {}
if msk_stack is not None:
    _ota_msk_kwargs = {
        "msk_cluster_arn": msk_stack.cluster_arn,
        "vpc": msk_stack.vpc,
        "vpc_subnets": ec2.SubnetSelection(subnet_type=ec2.SubnetType.PRIVATE_WITH_EGRESS),
        "msk_security_group": msk_stack.msk_security_group,
    }
elif MSK_CLUSTER_ARN:
    # OtaStack refuses a cluster ARN without these: its Lambdas and Flink apps reach MSK only in its VPC.
    _ota_msk_kwargs = {
        "msk_cluster_arn": MSK_CLUSTER_ARN,
        "msk_vpc_id": MSK_VPC_ID,
        "msk_security_group_id": MSK_SECURITY_GROUP_ID,
        "msk_subnet_ids": MSK_SUBNET_IDS,
    }
ota_stack = ota_stack_mod.OtaStack(
    app,
    ota_stack_mod.stack_name(DEPLOYMENT_STAGE),
    stage=DEPLOYMENT_STAGE,
    critical_events_enabled=app.node.try_get_context("otaCriticalEvents") in (True, "true", "1"),
    # The CS portal origin its Software screens call from (T7.2-T7.5); empty = no CORS, as the subscriptions stack.
    cors_allowed_origin=app.node.try_get_context("connectedServicesUiCallbackOrigin")
    or os.environ.get("CONNECTED_SERVICES_UI_CALLBACK_ORIGIN", ""),
    # D34: a platform admin may approve their own OTA request unless context otaAdminSelfApproval is false.
    admin_self_approval=ota_stack_mod.parse_admin_self_approval(app.node.try_get_context("otaAdminSelfApproval")),
    admin_group=_ota_admin_group,
    # The client whose ID tokens the OTA user routes accept. Default: UIStack's export cms-<stage>-ui-cs-portal-client-id
    # (the portal's client). CS_PORTAL_COGNITO_CLIENT_ID (resolved above) overrides it, for OTA and every other
    # pinned backend at once (issues/2026-12-15-cs-portal-signin-runbook-override).
    user_client_id=_cs_portal_client_override,
    code_pins=FLINK_CODE_PINS,
    env=env,
    description="Guidance for Connected Mobility (SO9618) - Over-the-Air Software Updates",
    **_ota_msk_kwargs,
)
if FLINK_CODE_PINS is not None and not ota_stack.code_pins_applied:
    print("Flink code pins: the OTA stack is unpinned (the pins file has no OTA entry); after `make deploy-ota`, "
          f"re-run `make flink-code-pins-record DEPLOYMENT_STAGE={DEPLOYMENT_STAGE} WRITE=1`", file=sys.stderr)
ota_stack.add_dependency(ui_stack)

# OTA signer-set IAM detection (T5.2d). IAM's CloudTrail events arrive in us-east-1 only, so these
# rules deploy there; SSM /cms/<stage>/ota/alarm-email must exist in us-east-1 too.
from aws_cdk import Environment as _OtaEnvironment
from stacks import ota_detection as ota_detection_mod

if IS_STAGE_OWNER:
    # The owner's OTA API role. A consumer Region's OTA API role is not watched by these rules (spec Risks).
    ota_detection_global_stack = ota_detection_mod.OtaGlobalDetectionStack(
        app,
        ota_detection_mod.global_detection_stack_name(DEPLOYMENT_STAGE),
        stage=DEPLOYMENT_STAGE,
        api_role_name=ota_stack_mod.api_role_name(DEPLOYMENT_STAGE, STAGE_OWNER_REGION),
        env=_OtaEnvironment(account=AWS_ACCOUNT, region=ota_detection_mod.GLOBAL_REGION),
        termination_protection=True,
        description="Guidance for Connected Mobility (SO9618) - OTA signer-set detection (us-east-1)",
    )
    _stage_owner_stacks.append(ota_detection_global_stack)

# Owner lock last, so every resource in each of the three stacks depends on it.
for _locked_stack in _stage_owner_stacks:
    _stage_owner.add_owner_lock(_locked_stack, STAGE_OWNER_REGION)

# Owner attributes (inServiceDate, the attributes map) reach only a role built for a reviewed reader in the shared
# contract's vehicleAttributes.ownerAttributeReaders, including statements written by hand (spec 2026-12-17-platform-
# core-modules D12, G3 T4). The list ships empty, so any such statement fails synth, except on the storage stack's
# coverage job role (by exact construct path), which counts owner-attribute coverage by design.
sys.path.insert(0, str(Path(__file__).resolve().parent.parent / "shared" / "python"))
from cms_platform import load_contract as _load_platform_contract  # noqa: E402
from cms_platform.aspects import OwnerAttributeGrantAspect  # noqa: E402
Aspects.of(app).add(OwnerAttributeGrantAspect(
    _load_platform_contract(), core_role_paths=storage_stack.owner_attribute_core_role_paths))

app.synth()
