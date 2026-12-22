#!/usr/bin/env python3
"""
Force-delete all CMS resources in an AWS region.

Handles every failure mode we've actually hit in a real teardown:

1. Bedrock agents named cms-<stage>-* with registered collaborators
   (disassociate first). CMS creates none since 2026-09-06.
2. Agent aliases that are collaborators on a supervisor (delete agent
   with skipResourceInUseCheck=True, which cascades to all aliases
   including the system-protected TSTALIASID).
3. Stacks with orphaned custom resources — the backing Lambda is
   already gone, so CloudFormation hangs waiting for a response. We
   retry delete-stack with --retain-resources to skip those resources.
4. IoT policies of the iot stack attached to certificates — detach all
   principals before the stack delete.
5. S3 buckets with objects or versions — empty them first.
6. DynamoDB tables with deletion protection — disable it first.
7. Log groups with RETAIN policy — clean up after stack gone.
8. Legacy unscoped `cms-<stage>-bedrock-agent-role` IAM role — delete
   after all stacks gone and role has no active sessions.

Usage:
    python3 teardown_region_force.py --region ap-northeast-1 --stage test --dry-run
    python3 teardown_region_force.py --region ap-northeast-1 --stage test

--stage is required; prod is refused. A stack whose exports another stack
still imports is skipped before anything is deleted from it.

A real run in the stage's owner Region (its live home: CMS_STAGE_OWNER_REGION,
config/<stage>.env, or the us-east-1 owner locks; e.g. staging in us-west-2)
is refused unless --allow-owner-region is passed. A dry run reports it and
continues. Every step deletes only the stage's own resources (the tier
stacks' resources, or names starting cms-<stage>-).

Safe to re-run — resources already deleted are skipped.

Requires: boto3, a profile/env with admin on the target account.
"""

from __future__ import annotations

import argparse
import os
import re
import sys
import time
from typing import Iterable

import boto3
from botocore.exceptions import ClientError

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import teardown_residue as residue  # noqa: E402


# ------------------------------------------------------------------
# Stack deletion order (leaf → root). Within a tier, stacks are deleted
# one after another in list order (each delete is waited out).
# Tailored to the CMS solution's cross-stack export graph. A stack whose
# exports another stack still imports is skipped (stack_importers below).
# ------------------------------------------------------------------
TIERS: list[list[str]] = [
    # tier 1 — leaf applications (no cross-stack dependencies)
    # campaign-status: deployed by make deploy-all since issue 2026-12-06-campaign-status-stack-not-in-deploy-all;
    # no stack imports from it (grants name its table by ARN).
    # eval-user (staging only): imports cms-<stage>-ui-user-pool-id/-client-id (stacks/eval_user_stack.py:40-41), so
    # it must go before ui (tier 5). ui-analytics is NOT here: it is pinned to us-east-1
    # (fleet_intelligence_analytics_stack.py:76-92) and shared by every region's deploy of the stage, while this
    # teardown deletes in one region; see _TEARDOWN_KNOWN_MISSING in stacks/tests/test_campaign_status_in_deploy_all.py.
    # ota: deployed by `make deploy-ota`, not deploy-all. Imports from fleetwise, flink, telemetry-integration, ui and
    # msk (stacks/ota_stack.py Fn.import_value; app.py ota_stack.add_dependency(ui_stack)); nothing imports it. Its
    # us-east-1 sibling ota-detection-global stays out, like ui-analytics (owner-Region stack, termination protection).
    ["tco", "ws-fanout", "commands", "simulation", "campaign-status", "eval-user", "ota"],
    # tier 2 — fleetwise exports to flink; must go first
    ["fleetwise"],
    # tier 3 — flink (depends on signal catalog from data-processing)
    ["flink"],
    # tier 4 — telemetry-integration depends on iot rules
    ["telemetry-integration"],
    # tier 5 — can be parallel once upstream is gone
    ["iot", "data-processing"],
    # tier 5b — ui after data-processing, which imports cms-<stage>-ui-user-pool-arn
    # (stacks/data_processing_stack.py:487) and cms-<stage>-ui-cs-portal-client-id (:395) and is
    # ordered after ui (app.py add_dependency). Deleting ui first cancels its delete
    # (issue 2026-12-16-teardown-deletes-ui-with-its-importer).
    ["ui"],
    # tier 6 — storage tables (many lambdas reference them via ImportValue)
    ["storage"],
    # tier 7 — VPC/MSK cleanup is slowest (~10-15 min)
    ["msk"],
]

STACK_POLL_SECS = 20
# After delete_stack, a stack whose status is neither DELETE_IN_PROGRESS nor gone/DELETE_FAILED had its delete
# canceled (CloudFormation's export-in-use check puts it back to its previous *_COMPLETE status). Once
# DELETE_IN_PROGRESS has been seen that is immediate; if it was never seen, wait this long before calling it.
STACK_CANCEL_GRACE_SECS = 60

# ListImports answers "no importers" with this ValidationError text; anything else fails closed.
_NOT_IMPORTED_TEXT = "is not imported by any stack"

# A stage becomes a name prefix (cms-<stage>-) for every sweep, so it must not contain a hyphen ("cms-staging-x-"
# would be inside "cms-staging-"'s sweep the other way round) and must be short. prod is never torn down here.
_STAGE_RE = r"^[a-z][a-z0-9]{0,15}$"
REFUSED_STAGES = frozenset({"prod"})
# Per-stack delete timeouts. MSK + VPC cleanup can legitimately take an
# hour, and CFN sometimes sits in DELETE_IN_PROGRESS for very long with
# no progress events. We err generous — better to wait than to issue a
# new delete-stack call while one is still in progress (which fails with
# ValidationError "delete already in progress").
STACK_TIMEOUT_DEFAULT_SECS = 60 * 60          # 1 hour
STACK_TIMEOUT_OVERRIDES = {
    "msk": 90 * 60,    # MSK + VPC cleanup
    "storage": 60 * 60,
}

# CFN error patterns we should automatically add to --retain-resources
# on retry. Cross-region S3 bucket collisions are the canonical case:
# bucket names are global, two stacks in different regions can both
# claim the same name, and CFN's delete in one region fails on the
# bucket because it physically lives in the other region.
AUTO_RETAIN_PATTERNS = (
    "must be addressed using the specified endpoint",  # S3 region redirect
    "did not receive a response from your Custom Resource",  # orphaned Lambda
)


# ------------------------------------------------------------------
# Categories this script is responsible for cleaning up.
#
# This is the authoritative declaration of what teardown deletes (or
# attempts to delete) — used by the parity regression test to verify
# that `audit_region_orphans.py`'s category set is a strict SUPERSET
# of this set. If you add a new category to teardown, you MUST add it
# to the audit script too, or the parity test will fail.
#
# Vocabulary is shared with `audit_region_orphans.py.AUDIT_CATEGORIES`.
# History: this constant was introduced 2026-06-03 after run-4 of the
# clean-deploy harness against ap-northeast-1 surfaced a two-component
# false-PASS: teardown skipped 6 RETAIN-policy DDB tables outside the
# `cms-{stage}-storage-` prefix it swept, and audit did not enumerate
# DDB at all. See:
#   issues/2026-06-03-clean-deploy-teardown-audit-coverage-gap/
# ------------------------------------------------------------------
TEARDOWN_CATEGORIES = (
    "cfn-stack",            # tiered stack delete
    "s3-bucket",            # per-stack pre-flight force-delete
    "dynamodb-table",       # post-stack sweep (cms-{stage}-* prefix)
    "cw-log-group",         # post-stack sweep by prefix
    "msk-cluster",          # via msk tier delete
    "kinesis-analytics-app", # stop_flink_apps (each stack's own apps) before its stack delete
    "iot-policy",           # detach principals from the iot stack's own policies before its delete
    "ec2-eni",              # orphan ENI sweep on the msk stack's own SGs
    "elasticache-cluster",  # msk_prep cleanup
    "bedrock-agent",        # delete_bedrock_agents, cms-<stage>-* only (cascades aliases + collaborators)
    "iam-role",             # legacy cms-{stage}-bedrock-agent-role only
    # issue 2026-12-16-teardown-leaves-vehicle-identities-and-retained-resources (teardown_residue.py):
    "iot-thing",            # the stage's vehicle things (certificate-table rows / cms/<stage>/vehicle-cert/* secrets)
    "iot-certificate",      # the stage's recorded vehicle certificates
    "secrets-manager-secret",  # cms/<stage>/vehicle-cert/* (and the demo/eval passwords, teardown_region.py)
    "cognito-user-pool",    # retained pools named cms-<stage>-* (post-stack sweep)
)


# ==================================================================
#                            helpers
# ==================================================================
def log(msg: str, emoji: str = "") -> None:
    ts = time.strftime("%H:%M:%S")
    prefix = f"{emoji} " if emoji else ""
    print(f"[{ts}] {prefix}{msg}", flush=True)


def stack_exists(cf, name: str) -> str | None:
    """Return status string if stack exists, else None."""
    try:
        resp = cf.describe_stacks(StackName=name)
        return resp["Stacks"][0]["StackStatus"]
    except ClientError as e:
        if "does not exist" in str(e):
            return None
        raise


def validate_stage(stage: str | None) -> str | None:
    """Return an error message when `stage` must not be torn down by these scripts, else None.

    No default stage: the caller passes one. `prod` is refused outright, and the stage must be a short
    hyphen-free name, because every sweep matches `cms-<stage>-` as a prefix."""
    import re

    if not stage:
        return "--stage is required (no default)"
    if stage in REFUSED_STAGES:
        return f"refusing stage {stage!r}: these scripts never tear down prod"
    if not re.fullmatch(_STAGE_RE, stage):
        return f"refusing stage {stage!r}: must match {_STAGE_RE}"
    return None


# ------------------------------------------------------------------
# Owner Region (spec 2026-12-16-teardown-owner-region-and-stage-scope, part A). A stage's owner Region is its live
# home (staging: us-west-2, the demo). A real teardown there is refused unless --allow-owner-region is passed.
# The lock constants copy stacks/_stage_owner.py (this script must not import aws_cdk); a test pins them.
# ------------------------------------------------------------------
OWNER_ENV_VAR = "CMS_STAGE_OWNER_REGION"
OWNER_LOCK_REGION = "us-east-1"
OWNER_LOCK_STACK_SUFFIXES = ("ui-waf", "ui-analytics", "ota-detection-global")
OWNER_LOCK_ID = "StageOwnerRegionLock"
OWNER_LOCK_PATH_ROOT = "/cms-stage-owner/"
EXIT_OWNER_REFUSED = 2
_CONFIG_DIR = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "config")
# Any assignment of the key; its value must be a plain Region literal, else it counts as unparsed and refuses
# (security c1 S2: `AWS_REGION=${AWS_REGION:-us-west-2}` must not silently drop the source).
_ENV_LINE = r"^\s*(?:export\s+)?{key}\s*=(.*)$"
_REGION_RE = r"^[a-z]{2,4}(-[a-z]+)+-[0-9]+$"
UNPARSED = "?unparsed:"


def _region_value(raw: str) -> str | None:
    """The Region in an assignment's value (quotes, a trailing comment and case ignored); None for an empty value;
    UNPARSED + the raw text for anything else."""
    import re

    value = raw.split("#", 1)[0].strip().strip("\"'").strip().lower()
    if not value:
        return None
    return value if re.fullmatch(_REGION_RE, value) else UNPARSED + raw.strip()[:60]


def declared_owner_regions(stage: str, env: dict | None = None, config_dir: str | None = None) -> dict[str, str]:
    """Owner Regions the operator declared for `stage`, by source; no AWS call.

    `CMS_STAGE_OWNER_REGION` in the environment, and `config/<stage>.env`'s `CMS_STAGE_OWNER_REGION` and
    `AWS_REGION` (the stage's home deploy Region). Every source counts: they only add refusals."""
    import re

    env = os.environ if env is None else env
    found: dict[str, str] = {}
    if env.get(OWNER_ENV_VAR) and _region_value(env[OWNER_ENV_VAR]):
        found[f"env {OWNER_ENV_VAR}"] = _region_value(env[OWNER_ENV_VAR])
    path = os.path.join(config_dir or _CONFIG_DIR, f"{stage}.env")
    try:
        with open(path, encoding="utf-8") as fh:
            text = fh.read()
    except FileNotFoundError:
        return found
    for key in (OWNER_ENV_VAR, "AWS_REGION"):
        # Every assignment counts (sourcing keeps the last one; counting all only adds refusals; review c1 S2).
        values = [v for v in (_region_value(raw) for raw in re.findall(_ENV_LINE.format(key=key), text, re.MULTILINE)) if v]
        for i, value in enumerate(values):
            found[f"config/{stage}.env {key}" + (f" #{i + 1}" if i else "")] = value
    return found


def locked_owner_regions(cf_lock, stage: str) -> tuple[dict[str, str], str | None]:
    """(owner Region by lock stack, error) from the stage's us-east-1 owner locks; read-only.

    A missing stack or a stack without the lock resource is no owner. Any other failure is returned as `error`,
    and the caller refuses (fail closed)."""
    found: dict[str, str] = {}
    marker = ":policy" + OWNER_LOCK_PATH_ROOT
    for suffix in OWNER_LOCK_STACK_SUFFIXES:
        name = f"cms-{stage}-{suffix}"
        try:
            resp = cf_lock.describe_stack_resource(StackName=name, LogicalResourceId=OWNER_LOCK_ID)
        except ClientError as e:
            # Only CloudFormation's ValidationError "... does not exist" means no stack / no lock (security c1 S1).
            if e.response.get("Error", {}).get("Code") == "ValidationError" and "does not exist" in str(e):
                continue
            return found, f"describe_stack_resource {name}: {e}"
        except Exception as e:  # noqa: BLE001 — no credentials, endpoint errors: fail closed
            return found, f"describe_stack_resource {name}: {e}"
        arn = (resp.get("StackResourceDetail") or {}).get("PhysicalResourceId", "")
        if marker not in arn:
            return found, f"{name}: unexpected lock physical id {arn!r}"
        found[name] = arn.split(marker, 1)[1].split("/", 1)[0]
    return found, None


def owner_region_check(region: str, stage: str, cf_lock, env: dict | None = None,
                       config_dir: str | None = None) -> tuple[str | None, bool]:
    """(refusal, owner): why a real teardown of `stage` in `region` must be refused, else None, and whether a source
    positively names `region` as the owner. Refused when a source names the Region, a declared value can't be
    parsed, or the locks can't be read (the last two are not `owner`)."""
    declared = declared_owner_regions(stage, env, config_dir)
    hits = [f"{src}={r}" for src, r in declared.items() if r == region]
    locks, error = locked_owner_regions(cf_lock, stage)
    hits += [f"{name} owner lock={r}" for name, r in locks.items() if r == region]
    if hits:
        return f"{region} is stage {stage}'s owner Region ({'; '.join(hits)})", True
    unparsed = [f"{src}: {r[len(UNPARSED):]}" for src, r in declared.items() if r.startswith(UNPARSED)]
    if unparsed:
        return f"cannot tell stage {stage}'s owner Region, a declared value is not a Region literal (fail closed): " \
               + "; ".join(unparsed), False
    if error:
        return f"cannot read stage {stage}'s owner locks in {OWNER_LOCK_REGION} (fail closed): {error}", False
    return None, False


def owner_region_refusal(region: str, stage: str, cf_lock, env: dict | None = None,
                         config_dir: str | None = None) -> str | None:
    """The refusal part of owner_region_check."""
    return owner_region_check(region, stage, cf_lock, env, config_dir)[0]


def stack_importers(cf, stack_name: str) -> tuple[list[str], str | None]:
    """Return (importing stacks, error) for every export of `stack_name`.

    CloudFormation refuses to delete a stack whose export is imported, but only after this script's destructive
    pre-flight (bucket force-delete, DDB deletion protection off) has run. Checking first keeps that data.
    ListImports answers "no importers" with a ValidationError ("... is not imported by any stack"); any other
    error is returned in `error`, and the caller treats it as blocked (fail closed)."""
    try:
        stacks = cf.describe_stacks(StackName=stack_name)["Stacks"]
    except ClientError as e:
        if "does not exist" in str(e):
            return [], None
        return [], f"describe_stacks: {e}"
    exports = [o["ExportName"] for o in stacks[0].get("Outputs", []) or [] if o.get("ExportName")]
    importers: list[str] = []
    for export in exports:
        token = None
        while True:
            kwargs = {"ExportName": export}
            if token:
                kwargs["NextToken"] = token
            try:
                resp = cf.list_imports(**kwargs)
            except ClientError as e:
                if _NOT_IMPORTED_TEXT in str(e):
                    break
                return importers, f"list_imports {export}: {e}"
            for name in resp.get("Imports", []) or []:
                if name not in importers and name != stack_name:
                    importers.append(name)
            token = resp.get("NextToken")
            if not token:
                break
    return importers, None


def unlisted_stacks_checked(cf, stage: str, tiers: list[list[str]] | None = None) -> tuple[list[str], str | None]:
    """Return (live `cms-<stage>-*` stacks no tier covers, error). Nested stacks are excluded.

    This gates the prefix sweeps, so a failed listing is an error, never an empty list (review c2 C1): the
    caller skips the sweeps when `error` is set."""
    covered = {f"cms-{stage}-{s}" for tier in (tiers if tiers is not None else TIERS) for s in tier}
    prefix = f"cms-{stage}-"
    found: list[str] = []
    try:
        for page in cf.get_paginator("list_stacks").paginate():
            for s in page.get("StackSummaries", []):
                name = s.get("StackName", "")
                if (
                    name.startswith(prefix)
                    and s.get("StackStatus") != "DELETE_COMPLETE"
                    and not s.get("ParentId")
                    and name not in covered
                    and name not in found
                ):
                    found.append(name)
    except Exception as e:  # noqa: BLE001 — any failure must close the gate, not open it
        return [], f"list_stacks: {e}"
    return sorted(found), None


def unlisted_stacks(cf, stage: str, tiers: list[list[str]] | None = None) -> list[str]:
    """`unlisted_stacks_checked` for the start-of-run log line only (a listing error is logged, not raised).
    Never use this to gate a destructive step."""
    found, error = unlisted_stacks_checked(cf, stage, tiers)
    if error:
        log(f"{error} (cannot name the stacks no tier covers)", "⚠️ ")
    return found


# ==================================================================
#                        Bedrock agents
# ==================================================================
def stage_bedrock_agents(bedrock, stage: str) -> list[dict]:
    """The stage's own Bedrock agents (name `cms-<stage>-*`), across every list_agents page. CMS creates none since
    the VFO retirement (2026-09-06); any other agent in the Region is someone else's."""
    prefix = f"cms-{stage}-"
    agents: list[dict] = []
    token = None
    while True:
        resp = bedrock.list_agents(**({"nextToken": token} if token else {}))
        agents += [a for a in resp.get("agentSummaries", []) or [] if a.get("agentName", "").startswith(prefix)]
        token = resp.get("nextToken")
        if not token:
            return agents


def delete_bedrock_agents(region: str, stage: str, dry_run: bool) -> None:
    """Delete the stage's Bedrock agents (`cms-<stage>-*`; issue 2026-12-16-teardown-region-wide-steps-not-stage-
    scoped), disassociating collaborators first, then using skipResourceInUseCheck to cascade
    alias deletion (which handles the system-protected TSTALIASID)."""
    bedrock = boto3.client("bedrock-agent", region_name=region)
    try:
        agents = stage_bedrock_agents(bedrock, stage)
    except ClientError as e:
        log(f"list_agents failed: {e}", "⚠️ ")
        return

    if not agents:
        log(f"No cms-{stage}-* Bedrock agents in region — skipping", "ℹ️ ")
        return

    log(f"Found {len(agents)} Bedrock agent(s): {[a['agentName'] for a in agents]}", "🤖")

    # Step 1: disassociate all collaborators from every agent.
    # A supervisor agent with registered collaborators can't have its
    # collaborator aliases deleted until they're disassociated.
    for agent in agents:
        aid = agent["agentId"]
        try:
            collabs = bedrock.list_agent_collaborators(
                agentId=aid, agentVersion="DRAFT"
            )["agentCollaboratorSummaries"]
        except ClientError:
            collabs = []
        for c in collabs:
            cid = c["collaboratorId"]
            name = c.get("collaboratorName", "?")
            log(f"  Disassociating {name} ({cid}) from {agent['agentName']}", "  ↪")
            if not dry_run:
                try:
                    bedrock.disassociate_agent_collaborator(
                        agentId=aid, agentVersion="DRAFT", collaboratorId=cid
                    )
                except ClientError as e:
                    log(f"  disassociate failed: {e}", "  ⚠️ ")

    # Step 2: delete each agent with skipResourceInUseCheck=True.
    # This cascades alias deletion and handles TSTALIASID (which the
    # regex validator blocks from explicit deletion).
    for agent in agents:
        aid = agent["agentId"]
        log(f"Deleting agent {agent['agentName']} ({aid})", "🗑️ ")
        if dry_run:
            continue
        try:
            bedrock.delete_agent(agentId=aid, skipResourceInUseCheck=True)
        except ClientError as e:
            log(f"  delete_agent failed: {e}", "  ⚠️ ")

    # Step 3: wait for agent deletions to finish (so role deletion at the
    # end isn't blocked by a still-active assumed-role session).
    if dry_run:
        return
    deadline = time.time() + 5 * 60
    ours = {a["agentId"] for a in agents}
    while time.time() < deadline:
        try:
            remaining = [a for a in stage_bedrock_agents(bedrock, stage) if a["agentId"] in ours]
        except ClientError as e:
            log(f"  list_agents failed while waiting: {e}", "  ⚠️ ")
            remaining = list(ours)
        if not remaining:
            log(f"All cms-{stage}-* Bedrock agents gone", "✅")
            return
        log(f"  {len(remaining)} agent(s) still deleting...", "  ⏳")
        time.sleep(15)
    log("Timed out waiting for agent deletion — continuing anyway", "⚠️ ")


# ==================================================================
#                Flink (stop before stack delete)
# ==================================================================
def stack_flink_app_names(cf, stack_name: str) -> set[str]:
    """Names of the Managed Flink apps the stack itself owns (its AWS::KinesisAnalyticsV2::Application resources):
    flink's nine, fleetwise's campaign-sync processor, ota's sync and status apps (review c2 S1: by ownership,
    not by name prefix)."""
    names: set[str] = set()
    try:
        for page in cf.get_paginator("list_stack_resources").paginate(StackName=stack_name):
            for r in page.get("StackResourceSummaries", []):
                if r.get("ResourceType") == "AWS::KinesisAnalyticsV2::Application" and r.get("PhysicalResourceId"):
                    names.add(r["PhysicalResourceId"])
    except ClientError as e:
        log(f"  list_stack_resources {stack_name}: {e}", "  ⚠️ ")
    return names


def stop_flink_apps(region: str, names: set[str], dry_run: bool) -> None:
    """Force-stop the running Managed Flink apps in `names` (one stack's apps, from stack_flink_app_names).
    delete_stack_with_retry calls it only after that stack passed its export check, so a skipped stack keeps its
    apps running (review c1 S2)."""
    if not names:
        return
    ka = boto3.client("kinesisanalyticsv2", region_name=region)
    try:
        apps = ka.list_applications()["ApplicationSummaries"]
    except ClientError as e:
        log(f"list_applications failed: {e}", "⚠️ ")
        return

    running = [
        a for a in apps
        if a["ApplicationName"] in names and a["ApplicationStatus"] in ("RUNNING", "STARTING")
    ]
    if not running:
        return

    log(f"Force-stopping {len(running)} Flink app(s)", "🛑")
    for app in running:
        name = app["ApplicationName"]
        log(f"  stopping {name}", "  ⏸ ")
        if not dry_run:
            try:
                ka.stop_application(ApplicationName=name, Force=True)
            except ClientError as e:
                log(f"  stop failed: {e}", "  ⚠️ ")
    if not dry_run:
        log("Waiting 60s for Flink apps to quiesce", "  ⏳")
        time.sleep(60)


def _stack_ecs_clusters(cf, stack_name: str) -> dict[str, str] | None:
    """{logical ID: cluster name} for the stack's AWS::ECS::Cluster resources; None if the listing failed."""
    out: dict[str, str] = {}
    try:
        for page in cf.get_paginator("list_stack_resources").paginate(StackName=stack_name):
            for r in page.get("StackResourceSummaries", []):
                if r.get("ResourceType") == "AWS::ECS::Cluster" and r.get("PhysicalResourceId"):
                    out[r.get("LogicalResourceId") or r["PhysicalResourceId"]] = r["PhysicalResourceId"]
    except ClientError as e:
        log(f"  list_stack_resources {stack_name}: {e}", "  ⚠️ ")
        return None
    return out


def stack_ecs_cluster_names(cf, stack_name: str) -> set[str] | None:
    """Names of the ECS clusters the stack owns (its AWS::ECS::Cluster resources), e.g. cms-<stage>-simulation.
    None when the stack's resources can't be listed: the caller treats that as a failure (fail closed)."""
    clusters = _stack_ecs_clusters(cf, stack_name)
    return None if clusters is None else set(clusters.values())


ECS_STOP_WAIT_SECS = 600


def stop_ecs_tasks(region: str, clusters: set[str] | None, dry_run: bool) -> bool:
    """Stop every task in `clusters` (one stack's clusters, from stack_ecs_cluster_names) and wait until all of
    them, and any already stopping, have stopped. The simulation cluster's sim-worker and fwe-agent tasks come from
    one-shot run_task calls that no ECS service owns, so CloudFormation can't drain them: a delete with any of them
    running fails (ClusterContainsTasksException) (issue 2026-12-16-teardown-leaves-sim-cluster-with-running-tasks).
    Service tasks are stopped too; their services may start replacements, which the stack delete then removes.
    Returns False if `clusters` is None (the stack's resources couldn't be listed) or a list, stop or wait failed."""
    if clusters is None:
        log("  ECS clusters unknown (resource listing failed)", "  ⚠️ ")
        return False
    if not clusters:
        return True
    ecs = boto3.client("ecs", region_name=region)
    ok = True
    for cluster in sorted(clusters):
        try:
            running = [a for page in ecs.get_paginator("list_tasks").paginate(cluster=cluster, desiredStatus="RUNNING")
                       for a in page.get("taskArns", [])]
            # Desired STOPPED: still stopping (or already stopped, which the waiter passes on its first poll).
            stopping = [a for page in ecs.get_paginator("list_tasks").paginate(cluster=cluster, desiredStatus="STOPPED")
                        for a in page.get("taskArns", [])]
        except ClientError as e:
            log(f"  list_tasks {cluster}: {e}", "  ⚠️ ")
            ok = False
            continue
        if not running and not stopping:
            continue
        log(f"Stopping {len(running)} ECS task(s) in {cluster} ({len(stopping)} already stopping or stopped)", "🛑")
        if dry_run:
            continue
        stopped_all = True
        for arn in running:
            try:
                ecs.stop_task(cluster=cluster, task=arn, reason="teardown_region_force: stack delete")
            except ClientError as e:
                log(f"  stop_task {arn}: {e}", "  ⚠️ ")
                stopped_all = False
        if not stopped_all:  # a task that wasn't stopped won't stop: don't wait 600 s for it
            ok = False
            continue
        arns = running + [a for a in stopping if a not in running]
        for i in range(0, len(arns), 100):  # describe_tasks (the waiter) takes at most 100 tasks
            try:
                ecs.get_waiter("tasks_stopped").wait(
                    cluster=cluster, tasks=arns[i:i + 100],
                    WaiterConfig={"Delay": 10, "MaxAttempts": ECS_STOP_WAIT_SECS // 10})
            except Exception as e:  # botocore WaiterError or ClientError
                log(f"  waiting for tasks in {cluster} to stop: {e}", "  ⚠️ ")
                ok = False
    return ok


# ==================================================================
#                Pre-flight cleanup per stack
# ==================================================================
def empty_buckets_in_stack(cf, region: str, stack_name: str, dry_run: bool, delete_ota_audit: bool = False) -> bool:
    """Empty AND delete every S3 bucket owned by the stack so the
    stack delete doesn't trip over them. We delete the buckets here
    rather than relying on CFN because:

      - Buckets with versioning + DeletionPolicy:Retain leak otherwise.
      - Cross-region bucket-name collisions (bucket physically in a
        different region than the stack) cause CFN's delete to hit a
        301 redirect that --retain-resources can't reliably mask.
      - 'Internal Failure' on stack delete often traces to a stuck
        bucket — removing the bucket up-front sidesteps it entirely.

    We tag the bucket as already-deleted so CFN skips the resource on
    its delete pass (or retries with --retain-resources if not).

    A bucket located outside `region` is never touched: a stack can't create a bucket in another Region, so such a
    physical id is another Region's deploy (possibly the stage's owner Region; issue
    2026-12-16-teardown-leaves-vehicle-identities-and-retained-resources, security c1 W1). Returns False (do not
    delete the stack) when such a bucket, a location read error or a delete error is found.

    The stage's OTA audit-trail bucket (``teardown_residue.is_ota_audit_bucket``; RETAIN, so the stack delete leaves
    it) is reported and kept unless `delete_ota_audit` (``--delete-ota-audit-trail``; PO 2026-12-16). It sits in the
    ``OtaAuditTrail`` nested stack, which this parent-only listing doesn't reach, so today the post-stack sweep
    (``teardown_residue.sweep_stage_pools_and_buckets``) is what keeps it; this check guards a future flat layout."""
    s3_global = boto3.client("s3")  # for cross-region bucket lookup
    resources: list[dict] = []
    try:
        for page in cf.get_paginator("list_stack_resources").paginate(StackName=stack_name):   # every page
            resources += page.get("StackResourceSummaries", []) or []
    except ClientError as e:
        log(f"  list_stack_resources {stack_name}: {e}; buckets not checked, {stack_name} not deleted", "  ❌")
        return False

    # Pass 1: every bucket's Region, before anything is removed (security c2 S1: a stack with one in-Region and one
    # foreign bucket used to lose the in-Region one and then be refused).
    names: list[str] = []
    for r in resources:
        name = r.get("PhysicalResourceId")
        if r.get("ResourceType") != "AWS::S3::Bucket" or not name or name in names:
            continue
        try:
            loc = s3_global.get_bucket_location(Bucket=name).get("LocationConstraint")
        except ClientError as e:
            if "NoSuchBucket" in str(e):
                log(f"  bucket {name} doesn't exist — skipping", "  ✓")
                continue
            log(f"  bucket {name}: location unreadable ({e}); not deleting {stack_name}", "  ❌")
            return False
        actual_region = loc or "us-east-1"
        if actual_region != region:
            log(f"  bucket {name} is in {actual_region}, not {region}: another Region's deploy; left alone, "
                f"{stack_name} not deleted (delete it with --retain-resources for that bucket)", "  ❌")
            return False
        if residue.keep_ota_audit_bucket(name, None, delete_ota_audit):  # the stack's own: any stage
            continue
        names.append(name)

    # Pass 2: all in this Region; empty and delete them.
    ok = True
    for name in names:
        log(f"  force-deleting bucket {name} (region: {region})", "  🪣")
        if dry_run:
            continue
        s3 = boto3.client("s3", region_name=region)
        try:
            _empty_bucket_versions(s3, name)
            s3.delete_bucket(Bucket=name)
        except ClientError as e:
            # Already gone is fine — that's the goal
            if "NoSuchBucket" in str(e):
                log(f"  bucket {name} already gone — good", "  ✓")
            else:
                log(f"  bucket {name} delete failed: {e}", "  ⚠️ ")
                ok = False
    return ok


def _empty_bucket_versions(s3, bucket: str) -> None:
    """Empty a bucket including all object versions and delete markers.
    Required when versioning is enabled — `bucket.objects.delete()`
    only handles current versions."""
    paginator = s3.get_paginator("list_object_versions")
    for page in paginator.paginate(Bucket=bucket):
        objects = []
        for v in page.get("Versions", []) or []:
            objects.append({"Key": v["Key"], "VersionId": v["VersionId"]})
        for d in page.get("DeleteMarkers", []) or []:
            objects.append({"Key": d["Key"], "VersionId": d["VersionId"]})
        if objects:
            # delete-objects accepts up to 1000 at a time
            for i in range(0, len(objects), 1000):
                s3.delete_objects(Bucket=bucket, Delete={"Objects": objects[i:i+1000]})


def stack_resources(cf, stack_name: str) -> list[dict]:
    """The stack's own resource summaries (every ListStackResources page). A listing error returns what was read so
    far and is logged: callers use this to pick what to delete, so a short list only means less is cleaned."""
    out: list[dict] = []
    try:
        for page in cf.get_paginator("list_stack_resources").paginate(StackName=stack_name):
            out += page.get("StackResourceSummaries", []) or []
    except ClientError as e:
        log(f"  list_stack_resources {stack_name}: {e}", "  ⚠️ ")
    return out


def stack_resource_ids(cf, stack_name: str, resource_type: str) -> list[str]:
    """Physical ids of the stack's own resources of `resource_type` that still exist."""
    ids: list[str] = []
    for r in stack_resources(cf, stack_name):
        pid = r.get("PhysicalResourceId")
        if r.get("ResourceType") == resource_type and pid and pid not in ids and r.get("ResourceStatus") != "DELETE_COMPLETE":
            ids.append(pid)
    return ids


def delete_custom_resource_lambdas(stack_name: str, region: str, stage: str, dry_run: bool) -> None:
    """Delete Lambda functions backing custom resources in the stack
    so a hung custom resource fails-fast instead of waiting for CFN's
    full 60-min response timeout. Only call this AFTER the first
    DELETE_FAILED — calling it earlier could break in-flight delete
    handlers that would have succeeded.

    Only the stack's own AWS::Lambda::Function resources whose name starts `cms-<stage>-` (issue
    2026-12-16-teardown-region-wide-steps-not-stage-scoped: a name match reached other stacks' provider Lambdas)."""
    cf = boto3.client("cloudformation", region_name=region)
    lam = boto3.client("lambda", region_name=region)
    resources = stack_resources(cf, stack_name)

    # Only when the stack has a custom resource (a hung one is what this step un-hangs)
    if not any(r.get("ResourceType", "").startswith("Custom::") or "CustomResource" in r.get("ResourceType", "")
               for r in resources):
        return

    prefix = f"cms-{stage}-"
    fns = []
    for r in resources:
        fn = r.get("PhysicalResourceId") or ""
        if (r.get("ResourceType") == "AWS::Lambda::Function" and fn.startswith(prefix) and fn not in fns
                and r.get("ResourceStatus") != "DELETE_COMPLETE"):
            fns.append(fn)

    if not fns:
        return

    log(f"  deleting {len(fns)} custom-resource Lambda(s) of {stack_name} to fail-fast: {fns}", "  💣")
    for fn in fns:
        if dry_run:
            continue
        try:
            lam.delete_function(FunctionName=fn)
        except ClientError as e:
            if "ResourceNotFoundException" not in str(e):
                log(f"  delete_function {fn}: {e}", "  ⚠️ ")


def cleanup_orphaned_enis(region: str, sg_id: str, dry_run: bool) -> int:
    """Delete every 'available' (orphaned) ENI on a security group.
    Critical for MSK SGs which accumulate stale ENIs from deleted
    Flink/Lambda apps that block the SG from being deleted.
    Returns count deleted."""
    ec2 = boto3.client("ec2", region_name=region)
    try:
        resp = ec2.describe_network_interfaces(
            Filters=[
                {"Name": "group-id", "Values": [sg_id]},
                {"Name": "status", "Values": ["available"]},
            ]
        )
    except ClientError:
        return 0
    enis = [e["NetworkInterfaceId"] for e in resp.get("NetworkInterfaces", [])]
    if not enis:
        return 0

    log(f"  cleaning {len(enis)} orphaned ENI(s) on {sg_id}", "  🧹")
    deleted = 0
    for eni in enis:
        if dry_run:
            deleted += 1
            continue
        try:
            ec2.delete_network_interface(NetworkInterfaceId=eni)
            deleted += 1
        except ClientError as e:
            log(f"  ENI {eni} delete failed: {e}", "  ⚠️ ")
    return deleted


def msk_prep(cf, region: str, stage: str, stack_name: str, dry_run: bool) -> None:
    """Pre-flight cleanup for the MSK stack:
      - Delete orphaned ENIs on the msk stack's own security groups
      - Delete orphaned Redis (ElastiCache) clusters named cms-<stage>-*
    These are the two most common things that block MSK delete. Both are stage-scoped (issue
    2026-12-16-teardown-region-wide-steps-not-stage-scoped: the old `*MSK*` SG name filter and `cms-<stage>` /
    `cms-ve-` cache prefixes reached other stages and projects)."""
    for sg_id in stack_resource_ids(cf, stack_name, "AWS::EC2::SecurityGroup"):
        cleanup_orphaned_enis(region, sg_id, dry_run)

    # Orphaned ElastiCache clusters block the MSK stack's
    # ElastiCache::SubnetGroup resource from deleting
    elasticache = boto3.client("elasticache", region_name=region)
    try:
        clusters = [c for page in elasticache.get_paginator("describe_cache_clusters").paginate()
                    for c in page.get("CacheClusters", []) or []]
    except ClientError:
        clusters = []
    for c in clusters:
        cid = c["CacheClusterId"]
        if not cid.startswith(f"cms-{stage}-"):
            continue
        log(f"  deleting orphaned cache cluster {cid}", "  🧊")
        if dry_run:
            continue
        try:
            elasticache.delete_cache_cluster(CacheClusterId=cid)
        except ClientError as e:
            if "ReplicationGroupNotFoundFault" not in str(e):
                # Try as replication group
                try:
                    elasticache.delete_replication_group(
                        ReplicationGroupId=cid, RetainPrimaryCluster=False
                    )
                except ClientError as e2:
                    log(f"  cluster delete failed: {e2}", "  ⚠️ ")


def disable_ddb_deletion_protection(cf, region: str, stack_name: str, dry_run: bool) -> None:
    """Disable deletion protection on every DDB table in the stack."""
    ddb = boto3.client("dynamodb", region_name=region)
    try:
        resources = cf.list_stack_resources(StackName=stack_name)["StackResourceSummaries"]
    except ClientError:
        return

    for r in resources:
        if r["ResourceType"] != "AWS::DynamoDB::Table":
            continue
        name = r.get("PhysicalResourceId")
        if not name:
            continue
        try:
            desc = ddb.describe_table(TableName=name)["Table"]
        except ClientError:
            continue
        if not desc.get("DeletionProtectionEnabled"):
            continue
        log(f"  disabling DDB deletion protection on {name}", "  🔓")
        if not dry_run:
            try:
                ddb.update_table(TableName=name, DeletionProtectionEnabled=False)
            except ClientError as e:
                log(f"  update_table failed: {e}", "  ⚠️ ")


def detach_iot_policy_principals(region: str, policy_name: str, dry_run: bool) -> int:
    """Detach every principal (cert/federated identity) from the IoT policy.
    Returns the count detached, or 0 if the policy doesn't exist."""
    iot = boto3.client("iot", region_name=region)
    detached = 0
    while True:
        try:
            resp = iot.list_targets_for_policy(policyName=policy_name, pageSize=250)
        except ClientError as e:
            if "ResourceNotFoundException" in str(e):
                return detached
            raise
        targets = resp.get("targets", [])
        if not targets:
            return detached
        for t in targets:
            if dry_run:
                detached += 1
                continue
            try:
                iot.detach_policy(policyName=policy_name, target=t)
                detached += 1
            except ClientError as e:
                log(f"  detach failed for {t}: {e}", "  ⚠️ ")


def iot_prep(cf, region: str, stack_name: str, dry_run: bool) -> None:
    """IoT has two known pain points that block stack delete:
      - device policy attached to many certificates
      - custom resources with deleted backing lambdas
    Detach the iot stack's own IoT policies from all certs before attempting delete. Not `cms-device-policy` by name:
    it has no stage in it (every stage's certificates in the Region), and the stack stopped creating it 2026-10-01
    (issue 2026-12-16-teardown-region-wide-steps-not-stage-scoped)."""
    for policy in stack_resource_ids(cf, stack_name, "AWS::IoT::Policy"):
        log(f"  checking IoT policy {policy}", "  🔍")
        n = detach_iot_policy_principals(region, policy, dry_run)
        if n:
            log(f"  detached policy from {n} principal(s)", "  🔓")


# ==================================================================
#                      Stack deletion core
# ==================================================================
def delete_stack_with_retry(cf, region: str, stage: str, stack_name: str, dry_run: bool,
                            planned_before: frozenset[str] = frozenset(), delete_ota_audit: bool = False) -> bool:
    """Delete a stack, handling the known failure modes:
      - a stack whose exports are still imported → skipped before any destructive step
      - orphaned custom resources → retry with --retain-resources
      - cross-region S3 bucket collisions → auto-retain
      - "delete already in progress" on retry → just wait, don't re-issue
      - a delete CloudFormation cancels → fail at once, no retry
      - pre-flight cleanups (S3, DDB, IoT policy)
    `planned_before`: stacks this run deletes earlier (dry run only: they still exist, so their imports don't block).
    Returns True on success, False otherwise."""
    status = stack_exists(cf, stack_name)
    if status is None:
        log(f"{stack_name}: already gone — skipping", "✅")
        return True

    short = stack_name.replace(f"cms-{stage}-", "")
    timeout = STACK_TIMEOUT_OVERRIDES.get(short, STACK_TIMEOUT_DEFAULT_SECS)

    # Export check BEFORE anything destructive: CloudFormation would cancel the delete of a stack whose export is
    # still imported, but only after the pre-flight below had already force-deleted its buckets and turned off its
    # DDB deletion protection (issue 2026-12-16-teardown-deletes-ui-with-its-importer, security c1).
    importers, check_error = stack_importers(cf, stack_name)
    if check_error:
        log(f"{stack_name}: export check failed, not deleting (fail closed): {check_error}", "❌")
        return False
    if importers and dry_run:
        # Earlier tiers aren't really deleted in a dry run; importers they would delete don't block here.
        later = [i for i in importers if i not in planned_before]
        if len(later) < len(importers):
            log(f"{stack_name}: imported by {sorted(set(importers) - set(later))} (deleted earlier in this run)", "ℹ️ ")
        importers = later
    if importers:
        log(f"{stack_name}: still imported by {importers} — not deleting; delete those first", "❌")
        return False

    # Pre-flight cleanups that avoid common failure modes
    log(f"{stack_name}: pre-flight cleanup ({status}, timeout {timeout}s)", "🧹")
    stop_flink_apps(region, stack_flink_app_names(cf, stack_name), dry_run)
    # Before the buckets and DDB protection: a cluster whose tasks won't stop would fail the delete anyway, so stop
    # here and keep the stack's data (issue 2026-12-16-teardown-leaves-sim-cluster-with-running-tasks).
    if not stop_ecs_tasks(region, stack_ecs_cluster_names(cf, stack_name), dry_run):
        log(f"{stack_name}: ECS tasks did not all stop — not deleting (the cluster would be retained)", "❌")
        return False
    if not empty_buckets_in_stack(cf, region, stack_name, dry_run, delete_ota_audit=delete_ota_audit):
        log(f"{stack_name}: a bucket could not be cleared safely — not deleting", "❌")
        return False
    disable_ddb_deletion_protection(cf, region, stack_name, dry_run)
    if short == "iot":
        iot_prep(cf, region, stack_name, dry_run)
    if short == "msk":
        msk_prep(cf, region, stage, stack_name, dry_run)

    # Fire delete-stack — but tolerate "already in progress" since that
    # means CFN already accepted a previous delete and is processing it.
    log(f"{stack_name}: delete-stack", "🗑️ ")
    if dry_run:
        return True
    try:
        cf.delete_stack(StackName=stack_name)
    except ClientError as e:
        msg = str(e)
        if "delete stack operation is already in progress" in msg:
            log("  (already in progress — joining the existing delete)", "  ℹ️ ")
        else:
            log(f"  delete_stack call failed: {e}", "⚠️ ")
            return False

    # Wait for terminal state
    outcome = _wait_for_stack_delete(cf, stack_name, timeout)
    if outcome == "deleted":
        return True
    if outcome in ("canceled", "timeout"):
        # canceled: CloudFormation put the stack back (e.g. an export still in use); --retain-resources is only
        # valid from DELETE_FAILED, so there is nothing to retry. Log why from the latest stack event.
        if outcome == "canceled":
            log(f"  {stack_name}: delete canceled — {_latest_stack_reason(cf, stack_name)}", "❌")
        return False

    # Terminal failure — gather every resource we should retain on retry.
    # Includes both orphaned-custom-resource cases and cross-region S3
    # collisions (which the AUTO_RETAIN_PATTERNS catch).
    failed = _failed_resource_logical_ids(cf, stack_name)
    if not failed:
        log(f"  {stack_name}: DELETE_FAILED, no retainable resources found", "❌")
        return False

    # Short-circuit hung custom resources by deleting their backing
    # Lambdas — CFN will then fail-fast on its next poll instead of
    # waiting for its full 60-min response timeout.
    delete_custom_resource_lambdas(stack_name, region, stage, dry_run)

    # Never retain an ECS cluster: that leaves it ACTIVE outside any stack. A task started after the pre-flight
    # stop (a schedule or a simulation start still in flight) is what fails it: stop the tasks again and retry
    # with the cluster in the delete (issue 2026-12-16-teardown-leaves-sim-cluster-with-running-tasks, review c1 W1).
    clusters = _stack_ecs_clusters(cf, stack_name)
    if clusters is None:
        log(f"  {stack_name}: can't list its ECS clusters — not retrying", "❌")
        return False
    failed_clusters = [lid for lid in failed if lid in clusters]
    if failed_clusters:
        log(f"  {stack_name}: ECS cluster(s) {failed_clusters} failed to delete; stopping their tasks again", "  🔁")
        if not stop_ecs_tasks(region, {clusters[lid] for lid in failed_clusters}, dry_run):
            log(f"  {stack_name}: ECS tasks did not all stop — not retrying (the cluster would be retained)", "❌")
            return False
        failed = [lid for lid in failed if lid not in clusters]

    log(f"  {stack_name}: retrying, retaining {len(failed)} stuck resource(s): {failed}", "  🔁")
    try:
        cf.delete_stack(StackName=stack_name, **({"RetainResources": failed} if failed else {}))
    except ClientError as e:
        msg = str(e)
        if "delete stack operation is already in progress" in msg:
            log("  (already in progress — waiting it out)", "  ℹ️ ")
        else:
            log(f"  retry delete_stack failed: {e}", "❌")
            return False

    return _wait_for_stack_delete(cf, stack_name, timeout) == "deleted"


def _latest_stack_reason(cf, stack_name: str) -> str:
    """The newest stack-level event reason (e.g. CloudFormation's "Delete canceled. Cannot delete export ...")."""
    try:
        events = cf.describe_stack_events(StackName=stack_name)["StackEvents"]
    except ClientError as e:
        return f"(describe_stack_events failed: {e})"
    for e in events:
        if e.get("ResourceType") == "AWS::CloudFormation::Stack" and e.get("ResourceStatusReason"):
            return e["ResourceStatusReason"]
    return "(no reason recorded)"


def _wait_for_stack_delete(cf, stack_name: str, timeout: int) -> str:
    """Poll until the stack's delete ends. Returns "deleted", "failed" (DELETE_FAILED), "canceled" or "timeout".

    CFN sometimes sits in DELETE_IN_PROGRESS for a very long time with no event progress (especially MSK + VPC
    cleanup); we wait that out. A canceled delete is different: CloudFormation puts the stack back to its previous
    status (UPDATE_COMPLETE, CREATE_COMPLETE, ...), which used to be polled for the full timeout (3,600 s in
    issue 2026-12-16-teardown-deletes-ui-with-its-importer). Any status other than DELETE_IN_PROGRESS is "canceled"
    once DELETE_IN_PROGRESS has been seen, or after STACK_CANCEL_GRACE_SECS if it never was."""
    start = time.time()
    last_status_log = 0.0
    seen_in_progress = False
    while time.time() - start < timeout:
        try:
            status = stack_exists(cf, stack_name)
        except ClientError as e:  # throttling etc.: keep polling until the timeout (review c1 S4)
            log(f"  {stack_name}: describe_stacks failed ({e}); retrying", "  ⚠️ ")
            time.sleep(STACK_POLL_SECS)
            continue
        if status is None or status == "DELETE_COMPLETE":
            log(f"  {stack_name}: DELETE_COMPLETE", "  ✅")
            return "deleted"
        settled = seen_in_progress or time.time() - start >= STACK_CANCEL_GRACE_SECS
        if status == "DELETE_FAILED":
            # Right after a RetainResources retry the first poll can still read the old DELETE_FAILED (review c1 S3).
            if settled:
                return "failed"
        elif status == "DELETE_IN_PROGRESS":
            seen_in_progress = True
        elif settled:
            log(f"  {stack_name}: {status} after delete-stack — delete canceled", "  ❌")
            return "canceled"
        # Log every 2 min so the operator can see we're still alive
        if time.time() - last_status_log > 120:
            elapsed = int(time.time() - start)
            log(f"  {stack_name}: {status} ({elapsed}s elapsed)", "  ⏳")
            last_status_log = time.time()
        time.sleep(STACK_POLL_SECS)
    log(f"  {stack_name}: timed out after {timeout}s — leaving in place", "  ⏱️ ")
    return "timeout"


def _failed_resource_logical_ids(cf, stack_name: str) -> list[str]:
    """Return logical IDs of resources CloudFormation couldn't delete,
    so we can retry delete-stack with --retain-resources. Includes both
    the standard DELETE_FAILED case and resources matching known
    error patterns that we should auto-retain."""
    try:
        events = cf.describe_stack_events(StackName=stack_name)["StackEvents"]
    except ClientError:
        return []
    ids = []
    for e in events:
        if (
            e.get("ResourceStatus") == "DELETE_FAILED"
            and e.get("ResourceType") != "AWS::CloudFormation::Stack"
            and e.get("LogicalResourceId")
        ):
            if e["LogicalResourceId"] not in ids:
                ids.append(e["LogicalResourceId"])
                continue
        # Catch resources that match known auto-retain patterns even
        # if their event status isn't DELETE_FAILED (some redirect
        # errors surface as DELETE_IN_PROGRESS with a reason string)
        reason = e.get("ResourceStatusReason") or ""
        if any(p in reason for p in AUTO_RETAIN_PATTERNS):
            lid = e.get("LogicalResourceId")
            if lid and lid not in ids and e.get("ResourceType") != "AWS::CloudFormation::Stack":
                ids.append(lid)
    return ids


def delete_tier(cf, region: str, stage: str, short_names: Iterable[str], dry_run: bool,
                deleted: set[str] | None = None, delete_ota_audit: bool = False) -> bool:
    """Delete the tier's stacks one after another, waiting for each.

    `deleted` (updated in place) collects the stacks this run has deleted, or in a dry run would delete, so far."""
    stacks = [f"cms-{stage}-{s}" for s in short_names]
    log(f"TIER: {stacks}", "━━━━━━━━━━━━━━━━━━")

    existing = [s for s in stacks if stack_exists(cf, s) is not None]
    if not existing:
        log("All tier stacks already gone — skipping", "  ✅")
        return True

    done = deleted if deleted is not None else set()
    ok = True
    for s in existing:
        result = delete_stack_with_retry(cf, region, stage, s, dry_run, frozenset(done),
                                         delete_ota_audit=delete_ota_audit)
        if result:
            done.add(s)
        ok = ok and result
    return ok


# ==================================================================
#                       Post-stack cleanup
# ==================================================================
def delete_orphaned_log_groups(region: str, stage: str, dry_run: bool) -> None:
    logs = boto3.client("logs", region_name=region)
    prefixes = (
        f"/aws/kinesis-analytics/cms-{stage}-flink-",
        f"/aws/lambda/cms-{stage}-",
        f"/ecs/cms-{stage}/",
        f"cms-{stage}-",  # CDK auto-named ECS container log groups (cms-<stage>-ws-fanout-FanoutTask…)
    )
    for pfx in prefixes:
        try:
            resp = logs.describe_log_groups(logGroupNamePrefix=pfx)
        except ClientError:
            continue
        for lg in resp.get("logGroups", []):
            name = lg["logGroupName"]
            log(f"  deleting log group {name}", "  🗒️ ")
            if not dry_run:
                try:
                    logs.delete_log_group(logGroupName=name)
                except ClientError as e:
                    log(f"  log_group delete failed: {e}", "  ⚠️ ")


def delete_orphaned_ddb_tables(region: str, stage: str, dry_run: bool, keep: tuple[str, ...] = ()) -> None:
    """Delete RETAIN-policy DDB tables left behind after stack delete.

    Scope: every table whose name starts with `cms-{stage}-`. This is
    intentionally broad — the harness aims to clean a region back to
    zero, and CDK stacks across the harness create RETAIN tables under
    multiple prefixes (storage, data-processing, flink). Pre-2026-06-03
    this was scoped to `cms-{stage}-storage-` only, which silently
    leaked the 6 data-processing RETAIN tables; see
    `issues/2026-06-03-clean-deploy-teardown-audit-coverage-gap/`.

    Disables deletion-protection if enabled before issuing delete.
    Skips tables already in DELETING state.

    SYNC-COMPLETION: `dynamodb.delete_table` is asynchronous — the API
    returns immediately with `TableStatus=DELETING`, but actual table
    removal takes 30-60s. Pre-2026-06-03-coverage-step-back, this
    function returned the moment all delete calls were issued, which
    caused the post-teardown `audit_region_orphans.py` (run within
    seconds by the clean-deploy harness orchestrator) to list the
    still-DELETING tables and report them as orphans (false-PASS in
    teardown, false-FAIL in audit). After this fix, the function does
    NOT return until every initiated delete has actually completed
    (table is gone per `describe_table → ResourceNotFoundException`)
    or per-table timeout elapses. See
    `issues/2026-06-03-clean-deploy-coverage-step-back/`.
    """
    ddb = boto3.client("dynamodb", region_name=region)
    prefix = f"cms-{stage}-"
    try:
        # list_tables paginates at 100 results — paginate explicitly so
        # large account regions don't silently truncate.
        paginator = ddb.get_paginator("list_tables")
        tables: list[str] = []
        for page in paginator.paginate():
            tables.extend(page.get("TableNames", []))
    except ClientError as e:
        log(f"  list_tables failed: {e}", "  ⚠️ ")
        return
    matched = [t for t in tables if t.startswith(prefix) and t not in keep]
    for t in keep:
        if t in tables:
            log(f"  keeping {t}: the vehicle-identity step didn't finish (re-run to retry)", "  ⚠️ ")
    if not matched:
        return
    log(f"  found {len(matched)} orphaned DDB table(s) under prefix {prefix!r}", "  🗂️ ")

    # Phase 1: issue delete (and remember which tables we initiated
    # delete on, including tables we found already in DELETING state —
    # we still need to wait those out so the audit downstream sees
    # them gone).
    pending: list[str] = []
    for t in matched:
        log(f"  deleting orphaned DDB table {t}", "  🗂️ ")
        if dry_run:
            continue
        try:
            desc = ddb.describe_table(TableName=t)["Table"]
            if desc.get("TableStatus") == "DELETING":
                log(f"  {t} already DELETING — will wait for completion", "  ⏳")
                pending.append(t)
                continue
            if desc.get("DeletionProtectionEnabled"):
                ddb.update_table(TableName=t, DeletionProtectionEnabled=False)
                time.sleep(3)
        except ClientError as e:
            if "ResourceNotFoundException" in str(e):
                continue
            log(f"  describe_table {t}: {e}", "  ⚠️ ")
            continue
        try:
            ddb.delete_table(TableName=t)
            pending.append(t)
        except ClientError as e:
            if "ResourceNotFoundException" in str(e):
                continue
            log(f"  delete_table failed: {e}", "  ⚠️ ")

    # Phase 2: wait for every initiated delete to complete. We poll
    # describe_table per still-pending table; a table is "gone" when
    # the API raises ResourceNotFoundException. Per-table timeout is
    # generous (DDB delete can stall under load); we do not block
    # the entire teardown on one stuck table — log + move on.
    if dry_run or not pending:
        return

    DDB_DELETE_POLL_SECS = 5
    DDB_DELETE_PER_TABLE_TIMEOUT_SECS = 180  # 3 min — well above empirical 30-60s
    waiting_started = time.time()
    log(f"  waiting for {len(pending)} table delete(s) to finish...", "  ⏳")
    for t in list(pending):
        deadline = time.time() + DDB_DELETE_PER_TABLE_TIMEOUT_SECS
        while time.time() < deadline:
            try:
                ddb.describe_table(TableName=t)
                # still exists → keep waiting
                time.sleep(DDB_DELETE_POLL_SECS)
                continue
            except ClientError as e:
                if "ResourceNotFoundException" in str(e):
                    pending.remove(t)
                    break
                # transient error — log + continue waiting
                log(f"  describe_table {t} during wait: {e}", "  ⚠️ ")
                time.sleep(DDB_DELETE_POLL_SECS)
                continue
        else:
            # while-else: deadline elapsed without break
            log(f"  {t}: timed out waiting for delete (>180s) — leaving in flight",
                "  ⏱️ ")
    elapsed = int(time.time() - waiting_started)
    if pending:
        log(f"  {len(pending)} DDB table(s) still in flight after {elapsed}s — "
            f"audit may flag them", "  ⚠️ ")
    else:
        log(f"  all DDB table deletes confirmed complete ({elapsed}s)", "  ✅")


def delete_legacy_bedrock_role(stage: str, dry_run: bool) -> None:
    """Delete cms-<stage>-bedrock-agent-role (account-global IAM resource).
    Only safe once all agents using it are gone."""
    role_name = f"cms-{stage}-bedrock-agent-role"
    iam = boto3.client("iam")  # IAM is global
    try:
        role = iam.get_role(RoleName=role_name)
    except ClientError as e:
        if "NoSuchEntity" in str(e):
            log(f"IAM role {role_name}: already gone — skipping", "✅")
        else:
            log(f"IAM role {role_name}: lookup failed: {e}", "⚠️ ")
        return

    last_used = role["Role"].get("RoleLastUsed", {})
    if last_used:
        log(
            f"IAM role {role_name}: last used {last_used.get('LastUsedDate')} "
            f"in {last_used.get('Region')}",
            "ℹ️ ",
        )

    log(f"Deleting IAM role {role_name}", "🗑️ ")
    if dry_run:
        return

    # Detach managed policies, delete inline policies, then the role.
    try:
        for p in iam.list_attached_role_policies(RoleName=role_name)["AttachedPolicies"]:
            iam.detach_role_policy(RoleName=role_name, PolicyArn=p["PolicyArn"])
        for n in iam.list_role_policies(RoleName=role_name)["PolicyNames"]:
            iam.delete_role_policy(RoleName=role_name, PolicyName=n)
        iam.delete_role(RoleName=role_name)
        log(f"IAM role {role_name} deleted", "✅")
    except ClientError as e:
        log(f"role deletion failed: {e}", "❌")


# ==================================================================
#                             main
# ==================================================================
def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter,
                                 allow_abbrev=False)  # destructive flags need their full name (sec c3 S2)
    ap.add_argument("--region", help="AWS region to tear down, e.g. us-east-2 (required unless --list-categories)")
    ap.add_argument("--stage", help="Deployment stage (required; prod is refused)")
    ap.add_argument("--dry-run", action="store_true", help="Print actions without executing")
    ap.add_argument(
        "--skip-bedrock",
        action="store_true",
        help="Skip Bedrock agent deletion (if you know there are none)",
    )
    ap.add_argument(
        "--skip-iam-role",
        action="store_true",
        help="Don't delete the legacy cms-<stage>-bedrock-agent-role at the end",
    )
    ap.add_argument(
        "--allow-owner-region",
        action="store_true",
        help="Tear down even though --region is the stage's owner Region (its live home, e.g. staging in "
             "us-west-2). Refused without it.",
    )
    ap.add_argument(
        residue.OTA_AUDIT_FLAG,
        action="store_true",
        help="Also delete the stage's OTA audit-trail bucket cms-<stage>-ota-audit-<region>-<account> (the OTA "
             "release record). Kept and reported without it.",
    )
    ap.add_argument(
        "--declared-owner-check",
        action="store_true",
        help="No AWS call: exit 2 if --region is the stage's declared owner Region (CMS_STAGE_OWNER_REGION, "
             "config/<stage>.env), else 0. The clean-deploy harness runs it at entry.",
    )
    ap.add_argument(
        "--list-categories",
        action="store_true",
        help="Print the canonical resource categories this script handles "
             "(one per line) and exit. Used by the parity regression test.",
    )
    args = ap.parse_args()

    # --list-categories is a metadata query that needs no AWS access.
    # Print categories one per line on stdout, sorted for stable diffs,
    # exit 0. The bash parity test in test_run_clean_deploy_test.sh
    # uses this to verify audit ⊇ teardown.
    if args.list_categories:
        for category in sorted(TEARDOWN_CATEGORIES):
            print(category)
        return 0

    if not args.region:
        ap.error("--region is required (unless --list-categories)")
    if not re.fullmatch(_REGION_RE, args.region):  # lower-case Region name; owner checks compare it (sec c2 S1)
        ap.error(f"--region {args.region!r} is not a Region name such as us-west-2")
    stage_error = validate_stage(args.stage)
    if stage_error:
        ap.error(stage_error)

    if args.declared_owner_check:
        hits = [f"{src}={r}" for src, r in declared_owner_regions(args.stage).items()
                if r == args.region or r.startswith(UNPARSED)]
        if hits:
            print(f"refusing: {args.region} is stage {args.stage}'s declared owner Region ({'; '.join(hits)})",
                  file=sys.stderr)
            return EXIT_OWNER_REFUSED
        return 0

    log(f"Teardown: region={args.region} stage={args.stage} dry_run={args.dry_run}", "🔥")
    log("=" * 72)

    refusal, is_owner = owner_region_check(args.region, args.stage,
                                           boto3.client("cloudformation", region_name=OWNER_LOCK_REGION))
    if refusal and args.allow_owner_region:
        log(f"{refusal}; --allow-owner-region passed, continuing", "⚠️ ")
    elif refusal and args.dry_run:
        log(f"{refusal}. A real run is refused without --allow-owner-region; dry run continues", "⚠️ ")
    elif refusal:
        log(f"Refusing: {refusal}. Pass --allow-owner-region to tear down the stage's home.", "❌")
        return EXIT_OWNER_REFUSED

    cf = boto3.client("cloudformation", region_name=args.region)

    leftover = unlisted_stacks(cf, args.stage)
    if leftover:
        log(f"Not deleted by this script (no tier): {leftover}; a stack they import from is skipped", "⚠️ ")

    # The stage's vehicle identities, read while the certificate table still exists (teardown_residue).
    identities, identities_error = residue.collect_identities(args.region, args.stage)

    # 1) Bedrock agents (if any)
    if not args.skip_bedrock:
        delete_bedrock_agents(args.region, args.stage, args.dry_run)

    # 2) Each stack's own Flink apps are stopped just before its delete, after its export check.

    # 3) Tiered stack deletion
    all_ok = True
    deleted: set[str] = set()
    for tier in TIERS:
        ok = delete_tier(cf, args.region, args.stage, tier, args.dry_run, deleted,
                         delete_ota_audit=args.delete_ota_audit_trail)
        if not ok:
            log("Tier did not fully succeed — continuing; re-run this script to retry", "⚠️ ")
            all_ok = False

    # 4) Orphans that CFN leaves behind
    log("Post-stack cleanup", "🧽")
    # The cms-<stage>-* log-group and table sweeps match by prefix, so they would also delete resources of stacks
    # still standing: a stack the export check skipped, a canceled or failed delete, or a stack no tier covers
    # (lks, owner-visit-history, vehicle-snapshot own cms-<stage>-* tables). Sweep only when every tier stack was
    # deleted and no cms-<stage>-* stack is left (review c1 W1).
    remaining, list_error = unlisted_stacks_checked(cf, args.stage)
    if list_error:
        log(f"Skipping the log-group and DDB table sweeps: cannot list the stage's stacks ({list_error})", "⚠️ ")
        all_ok = False
    elif all_ok and not remaining:
        # Vehicle identities first: they are attributed through the certificate table, which the table sweep would
        # remove, so a failed identity step keeps that table for a re-run (issue
        # 2026-12-16-teardown-leaves-vehicle-identities-and-retained-resources, review c1 W1).
        keep_tables: tuple[str, ...] = ()
        if identities_error:
            log(f"Skipping the vehicle IoT things, certificates and secrets: {identities_error}", "⚠️ ")
            all_ok, keep_tables = False, (residue.certificate_table(args.stage),)
        elif not residue.delete_vehicle_identities(args.region, args.stage, identities, args.dry_run):
            all_ok, keep_tables = False, (residue.certificate_table(args.stage),)
        if not residue.sweep_stage_pools_and_buckets(args.region, args.stage, args.dry_run,
                                                     delete_ota_audit=args.delete_ota_audit_trail):
            all_ok = False
        delete_orphaned_log_groups(args.region, args.stage, args.dry_run)
        delete_orphaned_ddb_tables(args.region, args.stage, args.dry_run, keep=keep_tables)
    elif not all_ok:
        log("Skipping the log-group, DDB table and vehicle-identity sweeps since some stacks didn't fully delete", "⚠️ ")
    else:
        log(f"Skipping the log-group and DDB table sweeps: stacks no tier covers are still up: {remaining}", "⚠️ ")

    # 5) Legacy IAM role (global)
    # Account-global: only the stage's owner Region removes it (security c1 S4), never a consumer Region's teardown.
    if not args.skip_iam_role and all_ok and not is_owner:
        log(f"Skipping cms-{args.stage}-bedrock-agent-role (account-global): {args.region} is not positively the "
            "stage's owner Region", "ℹ️ ")
    elif not args.skip_iam_role and all_ok:
        delete_legacy_bedrock_role(args.stage, args.dry_run)
    elif not all_ok:
        log("Skipping IAM role delete since some stacks didn't fully delete", "⚠️ ")

    log("Teardown complete" if all_ok else "Teardown finished with warnings — re-run to retry", "🎯")
    return 0 if all_ok else 1


if __name__ == "__main__":
    sys.exit(main())
