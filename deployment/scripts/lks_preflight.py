#!/usr/bin/env python3
# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""
LKS preflight check — spec 2026-12-01-fwe-last-known-state, Design E step 0.

Read-only: validates that the deployment environment is ready for the LKS
(Last Known State) stack deploy.  Prints one PASS/FAIL line per check and a
REPORT line for the LKS stack presence.  Never writes.

Checks (exit 0 only when all pass):
  1. Every RUNNING FWE agent's log shows "FWE Version: 1.3.5, git tag: v1.3.5".
  2. Agent count is 10 or fewer.
  3. For every in-use base (the decoderManifestRef of every ACTIVE model in
     cms-{stage}-model-manifest), the CURRENT_BUILD pointer in the
     decoder-manifest table holds a versioned manifest ID (name@hash),
     confirming stage 1 is live; every RUNNING agent's latest
     'using decoder manifest:<id>' activation line names one of those IDs.
  4. Neither stage 1 (2026-12-01-fwe-campaign-sync-correctness) nor stage 2d
     (2026-12-01-fwe-agent-v1-3-5) is mid-deploy (unless confirmed by
     --allow-open-spec).
  5. Every signal ID in each built-in template in deployment/config/lks.json
     appears in at least one in-use base's manifest snapshot (a signal only
     the HYBRID model decodes passes) and in the signal catalog.
  6. (Report only) Whether the cms-{stage}-lks CloudFormation stack exists.

Usage:
    python3 deployment/scripts/lks_preflight.py \\
        --stage staging --region us-west-2

    # Acknowledge that stage 1 is open but its deploy is done:
    python3 deployment/scripts/lks_preflight.py \\
        --stage staging --region us-west-2 \\
        --allow-open-spec 2026-12-01-fwe-campaign-sync-correctness

Environment:
    DEPLOYMENT_STAGE   alternative to --stage
    AWS_REGION         alternative to --region
    AWS_PROFILE        profile (default: 'default')
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys

from botocore.exceptions import ClientError

# ---------------------------------------------------------------------------
# Constants
# ---------------------------------------------------------------------------

_FWE_VERSION_REQUIRED = "1.3.5"
_FWE_LOG_GROUP_FMT = "/ecs/cms-{stage}/fwe-agent"
_ECS_CLUSTER_FMT = "cms-{stage}-simulation"
_ECS_FAMILY_FMT = "cms-{stage}-fwe-agent"
_MAX_AGENT_COUNT = 10

# Stage-1 and stage-2d spec slugs — if present in currentspec.md, they are mid-deploy.
_STAGE1_SLUG = "2026-12-01-fwe-campaign-sync-correctness"
_STAGE2D_SLUG = "2026-12-01-fwe-agent-v1-3-5"

# Versioned manifest ID pattern: "name@12-hex-chars"
_VERSIONED_ID_RE = re.compile(r".+@[0-9a-f]{12}$")

# Pattern prefix for manifest activation log lines emitted by the FWE agent.
_MANIFEST_ACTIVATION_PREFIX = "FWE activated Decoder Manifest:"

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", ".."))
_LKS_CONFIG_PATH = os.path.join(_REPO_ROOT, "deployment", "config", "lks.json")


# ---------------------------------------------------------------------------
# Config helpers
# ---------------------------------------------------------------------------

def _load_lks_config(config_path: str = _LKS_CONFIG_PATH) -> dict:
    """Return the parsed lks.json."""
    with open(config_path) as f:
        return json.load(f)


# ---------------------------------------------------------------------------
# Version banner check (exact match — prevents 1.3.50)
# ---------------------------------------------------------------------------

def _check_version_msg(msg: str) -> bool:
    """Return True iff msg is the exact FWE version banner.

    Requires both 'FWE Version: 1.3.5' and 'git tag: v1.3.5', and neither
    occurrence may be immediately followed by a digit, so '1.3.50' cannot
    satisfy the check.
    """
    ver = _FWE_VERSION_REQUIRED
    ver_str = f"FWE Version: {ver}"
    tag_str = f"git tag: v{ver}"
    if ver_str not in msg or tag_str not in msg:
        return False
    for substr in (ver_str, tag_str):
        idx = msg.find(substr)
        next_pos = idx + len(substr)
        if next_pos < len(msg) and msg[next_pos].isdigit():
            return False
    return True


# ---------------------------------------------------------------------------
# Check 1 + 2: FWE version in agent logs, agent count
# ---------------------------------------------------------------------------

def _task_id_from_arn(task_arn: str) -> str:
    """Extract the task UUID from an ECS task ARN."""
    return task_arn.rsplit("/", 1)[-1]


def _check_agents(
    ecs_client,
    logs_client,
    stage: str,
    expected_manifest_sync_ids: frozenset = frozenset(),
) -> tuple[bool, bool, bool, int, list[str], list[str]]:
    """Return (version_ok, count_ok, manifest_ok, agent_count, bad_version, bad_manifest).

    For each RUNNING ECS task in the fwe-agent family, reads its CloudWatch log
    stream from the head (no startTime) and checks:
      - The exact version banner 'FWE Version: 1.3.5, git tag: v1.3.5'.
      - If expected_manifest_sync_ids is non-empty: the latest
        'FWE activated Decoder Manifest: <id>' line names one of those IDs
        (each car runs its own model's manifest).

    manifest_ok is True when expected_manifest_sync_ids is empty (skipped).

    Data sources:
      - ecs.list_tasks on cluster cms-{stage}-simulation, family cms-{stage}-fwe-agent
      - ecs.describe_tasks to get lastStatus
      - logs.get_log_events on /ecs/cms-{stage}/fwe-agent, stream fwe/fwe-agent/{task_id}
    """
    cluster = _ECS_CLUSTER_FMT.format(stage=stage)
    family = _ECS_FAMILY_FMT.format(stage=stage)
    log_group = _FWE_LOG_GROUP_FMT.format(stage=stage)

    # Collect all RUNNING task ARNs.
    arns: list[str] = []
    token = None
    while True:
        kw: dict = {
            "cluster": cluster,
            "family": family,
            "desiredStatus": "RUNNING",
        }
        if token:
            kw["nextToken"] = token
        resp = ecs_client.list_tasks(**kw)
        arns.extend(resp.get("taskArns", []))
        token = resp.get("nextToken")
        if not token:
            break

    # Describe tasks in batches of 100; keep only lastStatus == "RUNNING".
    running_ids: list[str] = []
    for i in range(0, len(arns), 100):
        batch = arns[i : i + 100]
        for task in ecs_client.describe_tasks(
            cluster=cluster, tasks=batch
        ).get("tasks", []):
            if task.get("lastStatus") == "RUNNING":
                running_ids.append(_task_id_from_arn(task["taskArn"]))

    agent_count = len(running_ids)
    bad_version: list[str] = []
    bad_manifest: list[str] = []

    for task_id in running_ids:
        stream = f"fwe/fwe-agent/{task_id}"
        found_version = False
        latest_manifest_sync: str | None = None

        # Read from stream head — no startTime so long-running agents (>24 h) are covered.
        kw_log: dict = {
            "logGroupName": log_group,
            "logStreamName": stream,
            "startFromHead": True,
        }
        while True:
            try:
                resp_log = logs_client.get_log_events(**kw_log)
            except ClientError as exc:
                # Break only on a missing stream/group; re-raise throttles and
                # other errors so a mid-stream truncation doesn't silently count
                # a banner from an earlier page as the latest activation.
                if exc.response["Error"]["Code"] == "ResourceNotFoundException":
                    break
                raise
            for event in resp_log.get("events", []):
                msg = event.get("message", "")
                if _check_version_msg(msg):
                    found_version = True
                # Track the latest manifest activation line.
                if _MANIFEST_ACTIVATION_PREFIX in msg:
                    after = msg.split(_MANIFEST_ACTIVATION_PREFIX, 1)[1]
                    m = re.search(r"using decoder manifest:(\S+)", after)
                    if m:
                        latest_manifest_sync = m.group(1)
            next_token = resp_log.get("nextForwardToken")
            if next_token and next_token != kw_log.get("nextToken"):
                kw_log["nextToken"] = next_token
            else:
                break

        if not found_version:
            bad_version.append(task_id)

        if expected_manifest_sync_ids:
            if latest_manifest_sync not in expected_manifest_sync_ids:
                bad_manifest.append(task_id)

    version_ok = len(bad_version) == 0 and agent_count > 0
    count_ok = agent_count <= _MAX_AGENT_COUNT
    manifest_ok = len(bad_manifest) == 0 if expected_manifest_sync_ids else True
    return version_ok, count_ok, manifest_ok, agent_count, bad_version, bad_manifest


# ---------------------------------------------------------------------------
# Check 3: Versioned manifest ID in every in-use base's CURRENT_BUILD pointer
# ---------------------------------------------------------------------------

def _attr(raw):
    """Plain value of a low-level DDB attribute ({'S': ..} / {'N': ..}), or the value itself."""
    if isinstance(raw, dict):
        for k in ("S", "N"):
            if k in raw:
                return raw[k]
        return None
    return raw


def _version_key(raw) -> tuple:
    """Integer versions rank by value; non-integer versions rank below every integer (retire spec D2)."""
    try:
        return (1, int(str(raw)))
    except (TypeError, ValueError):
        return (0, 0)


def _load_active_model_refs(ddb_client, stage: str) -> dict:
    """{model name: decoderManifestRef or None} for the highest ACTIVE row of each model.

    Data source: paginated scan of cms-{stage}-model-manifest.
    """
    best: dict = {}
    kwargs: dict = {"TableName": f"cms-{stage}-model-manifest"}
    while True:
        resp = ddb_client.scan(**kwargs)
        for item in resp.get("Items", []):
            name = _attr(item.get("modelManifestName"))
            if not isinstance(name, str) or not name.strip():
                continue
            if _attr(item.get("status")) != "ACTIVE":
                continue
            version = _version_key(_attr(item.get("modelManifestVersion")))
            if name not in best or version > best[name][0]:
                ref = _attr(item.get("decoderManifestRef"))
                best[name] = (version, ref if isinstance(ref, str) and ref.strip() else None)
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return {name: ref for name, (_, ref) in best.items()}


def _check_versioned_manifest(
    ddb_client,
    stage: str,
    manifest_name: str,
) -> tuple[bool, str]:
    """Return (ok, description).

    Reads the CURRENT_BUILD pointer from cms-{stage}-decoder-manifest using the
    pk derived from manifest_name (not a hardcoded literal), so this function
    and _get_manifest_signal_ids read from one source.

    Data sources:
      - dynamodb.get_item on cms-{stage}-decoder-manifest,
        pk=DECODER#{manifest_name}#1, sk=CURRENT_BUILD
    """
    table_name = f"cms-{stage}-decoder-manifest"
    resp = ddb_client.get_item(
        TableName=table_name,
        Key={
            "pk": {"S": f"DECODER#{manifest_name}#1"},
            "sk": {"S": "CURRENT_BUILD"},
        },
        ProjectionExpression="syncId",
    )
    item = resp.get("Item") or {}
    sync_id_raw = item.get("syncId") or {}
    if isinstance(sync_id_raw, dict):
        sync_id = sync_id_raw.get("S", "")
    else:
        sync_id = str(sync_id_raw)

    if not sync_id:
        return False, "no CURRENT_BUILD pointer in decoder-manifest table"
    if "@" not in sync_id or not _VERSIONED_ID_RE.match(sync_id):
        return False, f"CURRENT_BUILD syncId {sync_id!r} is not versioned (name@hash)"
    return True, sync_id


# ---------------------------------------------------------------------------
# Check 4: Neither stage 1 nor stage 2d is mid-deploy
# ---------------------------------------------------------------------------

def _read_currentspec_slugs(path: str) -> set[str]:
    """Return the set of slug lines from a currentspec.md file, or empty set if absent."""
    try:
        with open(path) as f:
            return {line.strip() for line in f if line.strip()}
    except OSError:
        return set()


def _default_currentspec_paths(repo_root: str) -> list[str]:
    """Return the default list of currentspec.md paths to check.

    Reads only the main checkout's currentspec.md, located via
    'git rev-parse --git-common-dir'.  When run from a linked worktree the
    worktree's own currentspec.md is NOT included; worktree markers reflect the
    worktree's own spec state, not the deployment's live state (see
    active-projects.md § "Worktrees").

    Falls back to repo_root/.kiro/specs/currentspec.md when git is unavailable.
    """
    try:
        result = subprocess.run(
            ["git", "rev-parse", "--git-common-dir"],
            cwd=repo_root,
            capture_output=True,
            text=True,
            timeout=5,
        )
        if result.returncode == 0:
            git_common = result.stdout.strip()
            if not os.path.isabs(git_common):
                git_common = os.path.join(repo_root, git_common)
            # For the main checkout, git-common-dir is .git; its parent is the
            # repo root.  For a linked worktree, it points directly to the main
            # .git directory, so the parent is still the main checkout root.
            main_root = os.path.dirname(os.path.abspath(git_common))
            return [os.path.join(main_root, ".kiro", "specs", "currentspec.md")]
    except Exception:
        pass
    # Git unavailable — fall back to repo_root.
    return [os.path.join(repo_root, ".kiro", "specs", "currentspec.md")]


def _check_mid_deploy(
    repo_root: str = _REPO_ROOT,
    currentspec_paths: list[str] = None,
    allow_open_specs: set[str] = None,
) -> tuple[bool, str]:
    """Return (ok, description).

    Checks currentspec_paths for stage 1 and 2d slugs.  Any slug that also
    appears in allow_open_specs is treated as confirmed-deployed and does not
    cause a FAIL.  Prints each matching line so the caller can verify.

    Data sources:
      - currentspec_paths (defaults to _default_currentspec_paths(repo_root))
    """
    if currentspec_paths is None:
        currentspec_paths = _default_currentspec_paths(repo_root)
    if allow_open_specs is None:
        allow_open_specs = set()

    checked: list[str] = []
    all_slugs: set[str] = set()

    for path in currentspec_paths:
        slugs = _read_currentspec_slugs(path)
        if slugs or os.path.exists(path):
            checked.append(path)
        all_slugs |= slugs

    files_desc = "; ".join(checked) if checked else "(no currentspec.md found)"

    # Print matching lines and classify as blocked or allowed.
    blocked: list[str] = []
    allowed_desc: list[str] = []
    for slug in (all_slugs & {_STAGE1_SLUG, _STAGE2D_SLUG}):
        # Find which file(s) have this slug and print the line.
        for path in currentspec_paths:
            path_slugs = _read_currentspec_slugs(path)
            if slug in path_slugs:
                print(f"  Mid-deploy matching line: {path}: {slug}")
        if slug in allow_open_specs:
            allowed_desc.append(f"{slug} (allowed by --allow-open-spec)")
        else:
            blocked.append(slug)

    if blocked:
        return (
            False,
            f"mid-deploy: {', '.join(blocked)} open and not in --allow-open-spec"
            f" [checked: {files_desc}]",
        )
    if allowed_desc:
        return True, (
            f"open specs confirmed by --allow-open-spec: {', '.join(allowed_desc)}"
            f" [checked: {files_desc}]"
        )
    return True, f"neither stage 1 nor 2d found in currentspec.md [checked: {files_desc}]"


# ---------------------------------------------------------------------------
# Check 5: Built-in signals in manifest snapshot and catalog
# ---------------------------------------------------------------------------

def _get_manifest_signal_ids(ddb_client, stage: str, sync_id: str) -> frozenset:
    """Return the signal IDs in the MANIFEST snapshot for sync_id.

    Data source: cms-{stage}-decoder-manifest, pk=DECODER#{sync_id}#1, sk=MANIFEST,
    attribute signalIds (NS — Number Set).
    """
    resp = ddb_client.get_item(
        TableName=f"cms-{stage}-decoder-manifest",
        Key={
            "pk": {"S": f"DECODER#{sync_id}#1"},
            "sk": {"S": "MANIFEST"},
        },
        ProjectionExpression="signalIds",
    )
    item = resp.get("Item") or {}
    signal_ids_raw = item.get("signalIds") or {}
    if isinstance(signal_ids_raw, dict) and "NS" in signal_ids_raw:
        return frozenset(int(x) for x in signal_ids_raw["NS"])
    return frozenset()


def _get_catalog_signal_ids(ddb_client, stage: str) -> frozenset:
    """Scan cms-{stage}-signal-catalog and return all numeric signal IDs."""
    ids: set[int] = set()
    kwargs: dict = {
        "TableName": f"cms-{stage}-signal-catalog",
        "ProjectionExpression": "signal_id",
    }
    while True:
        resp = ddb_client.scan(**kwargs)
        for item in resp.get("Items", []):
            raw = item.get("signal_id")
            if raw is None:
                continue
            if isinstance(raw, dict) and "N" in raw:
                ids.add(int(raw["N"]))
            else:
                try:
                    ids.add(int(raw))
                except (TypeError, ValueError):
                    pass
        if "LastEvaluatedKey" not in resp:
            break
        kwargs["ExclusiveStartKey"] = resp["LastEvaluatedKey"]
    return frozenset(ids)


def _check_builtin_signals(
    ddb_client,
    stage: str,
    builtins: list[dict],
    sync_ids: list[str],
) -> tuple[bool, list[str]]:
    """Return (ok, findings). A signal passes when any in-use base's snapshot decodes it."""
    manifest_ids: set = set()
    for sync_id in sync_ids:
        manifest_ids |= _get_manifest_signal_ids(ddb_client, stage, sync_id)
    catalog_ids = _get_catalog_signal_ids(ddb_client, stage)

    findings: list[str] = []
    for tpl in builtins:
        name = tpl.get("name", "?")
        signal_ids = tpl.get("signalIds", [])
        missing_manifest = [sid for sid in signal_ids if sid not in manifest_ids]
        missing_catalog = [sid for sid in signal_ids if sid not in catalog_ids]
        if missing_manifest:
            findings.append(
                f"{name}: signal(s) {missing_manifest} not in any in-use manifest snapshot"
            )
        if missing_catalog:
            findings.append(
                f"{name}: signal(s) {missing_catalog} not in signal catalog"
            )

    return (len(findings) == 0), findings


# ---------------------------------------------------------------------------
# Check 6 (report only): LKS stack existence
# ---------------------------------------------------------------------------

def _report_lks_stack(cfn_client, stage: str) -> str:
    """Return a one-line description of whether cms-{stage}-lks exists."""
    stack_name = f"cms-{stage}-lks"
    try:
        resp = cfn_client.describe_stacks(StackName=stack_name)
        stacks = resp.get("Stacks", [])
        if stacks:
            status = stacks[0].get("StackStatus", "UNKNOWN")
            return f"{stack_name} exists (status: {status})"
        return f"{stack_name} does not exist"
    except ClientError as exc:  # noqa: BLE001
        msg = exc.response["Error"]["Message"]
        if "does not exist" in msg or exc.response["Error"]["Code"] == "ValidationError":
            return f"{stack_name} does not exist"
        return f"{stack_name} status unknown: {exc}"


# ---------------------------------------------------------------------------
# Main preflight runner (injectable for tests)
# ---------------------------------------------------------------------------

def run_preflight(
    *,
    stage: str,
    region: str,
    ddb_client,
    ecs_client=None,
    logs_client=None,
    cfn_client=None,
    lks_config: dict = None,
    repo_root: str = _REPO_ROOT,
    currentspec_paths: list[str] = None,
    allow_open_specs: set[str] = None,
) -> int:
    """Core preflight logic; injectable for testing.

    Returns 0 (all checks pass) or 1 (one or more checks fail).

    Pass ``lks_config`` in tests to avoid loading deployment/config/lks.json.
    Pass ``ecs_client`` / ``logs_client`` / ``cfn_client`` as stubs in tests.
    Pass ``currentspec_paths=[]`` in tests to skip real-filesystem paths.
    Pass ``allow_open_specs`` as a set of spec slugs confirmed deployed.
    """
    if lks_config is None:
        lks_config = _load_lks_config()

    builtins = lks_config.get("builtInTemplates", [])

    print(f"LKS preflight: stage={stage} region={region}")
    print(f"  Built-in templates: {[t.get('name') for t in builtins]}")

    failures: list[str] = []

    # ── Check 3 part A: every in-use base's CURRENT_BUILD pointer in DDB ──
    # Must run before check 1 so we have the sync IDs for the agent-log check.
    model_refs = _load_active_model_refs(ddb_client, stage)
    pointer_problems: list[str] = []
    if not model_refs:
        pointer_problems.append("no ACTIVE model in the model-manifest table")
    for model, ref in sorted(model_refs.items()):
        if ref is None:
            pointer_problems.append(f"ACTIVE model {model} has no decoderManifestRef")
    sync_ids: list[str] = []
    for base in sorted({r for r in model_refs.values() if r}):
        ok, desc = _check_versioned_manifest(ddb_client, stage, base)
        if ok:
            sync_ids.append(desc)
        else:
            pointer_problems.append(f"{base}: {desc}")
    manifest_ok_ddb = not pointer_problems
    manifest_desc = (
        ", ".join(sync_ids) if manifest_ok_ddb else "; ".join(pointer_problems)
    )

    # ── Check 1 + 2 + check 3 part B: FWE agents ─────────────────────────
    if ecs_client is not None and logs_client is not None:
        version_ok, count_ok, agent_manifest_ok, agent_count, bad_version, bad_manifest = (
            _check_agents(
                ecs_client,
                logs_client,
                stage,
                expected_manifest_sync_ids=frozenset(sync_ids) if manifest_ok_ddb else frozenset(),
            )
        )

        if version_ok:
            print(
                f"  PASS  FWE Version: all {agent_count} running agent(s) show "
                f"FWE Version: {_FWE_VERSION_REQUIRED}"
            )
        else:
            msg = (
                "no RUNNING agents found"
                if agent_count == 0
                else (
                    f"{len(bad_version)} of {agent_count} agent(s) missing "
                    f"FWE Version: {_FWE_VERSION_REQUIRED}: {bad_version}"
                )
            )
            print(f"  FAIL  FWE Version: {msg}")
            failures.append(f"FWE Version: {msg}")

        if count_ok:
            print(f"  PASS  Agent count: {agent_count} (≤ {_MAX_AGENT_COUNT})")
        else:
            msg = f"{agent_count} running agents (limit {_MAX_AGENT_COUNT})"
            print(f"  FAIL  Agent count: {msg}")
            failures.append(f"Agent count: {msg}")

        # Check 3 outcome now includes agent activation confirmation.
        if manifest_ok_ddb:
            if agent_manifest_ok:
                print(
                    f"  PASS  Versioned manifest ID: {manifest_desc}"
                    f" (all {agent_count} agent(s) confirmed)"
                )
            else:
                msg = (
                    f"CURRENT_BUILD is {manifest_desc!r} but {len(bad_manifest)} agent(s) "
                    f"show wrong or missing activation: {bad_manifest}"
                )
                print(f"  FAIL  Versioned manifest ID: {msg}")
                failures.append(f"Versioned manifest ID: {msg}")
        else:
            print(f"  FAIL  Versioned manifest ID: {manifest_desc}")
            failures.append(f"Versioned manifest ID: {manifest_desc}")
    else:
        # No ECS/logs client: report check 3 on its own.
        print("  SKIP  FWE agent checks (no ecs_client/logs_client)")
        if manifest_ok_ddb:
            print(f"  PASS  Versioned manifest ID: {manifest_desc}")
        else:
            print(f"  FAIL  Versioned manifest ID: {manifest_desc}")
            failures.append(f"Versioned manifest ID: {manifest_desc}")

    # ── Check 4: Mid-deploy ───────────────────────────────────────────────
    mid_ok, mid_desc = _check_mid_deploy(
        repo_root=repo_root,
        currentspec_paths=currentspec_paths,
        allow_open_specs=allow_open_specs,
    )
    if mid_ok:
        print(f"  PASS  Mid-deploy: {mid_desc}")
    else:
        print(f"  FAIL  Mid-deploy: {mid_desc}")
        failures.append(f"Mid-deploy: {mid_desc}")

    # ── Check 5: Built-in signals ─────────────────────────────────────────
    builtin_ok, builtin_findings = _check_builtin_signals(
        ddb_client, stage, builtins, sync_ids
    )
    if builtin_ok:
        total_signals = sum(len(t.get("signalIds", [])) for t in builtins)
        print(
            f"  PASS  Built-in signals: all {total_signals} signal(s) in an in-use "
            f"manifest snapshot and catalog"
        )
    else:
        for finding in builtin_findings:
            print(f"  FAIL  Built-in signals: {finding}")
        failures.append(
            f"Built-in signals: {len(builtin_findings)} issue(s) — "
            + "; ".join(builtin_findings)
        )

    # ── Check 6 (report only): LKS stack ──────────────────────────────────
    if cfn_client is not None:
        stack_desc = _report_lks_stack(cfn_client, stage)
        print(f"  REPORT  LKS stack: {stack_desc}")
    else:
        print("  REPORT  LKS stack: (cfn_client not provided)")

    # ── Summary ───────────────────────────────────────────────────────────
    print()
    if failures:
        print(f"PREFLIGHT FAIL: {len(failures)} check(s) did not pass.")
        for f in failures:
            print(f"  - {f}")
        return 1
    print("PREFLIGHT PASS: all checks passed.")
    return 0


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--profile", default=os.environ.get("AWS_PROFILE", "default"))
    p.add_argument(
        "--stage",
        default=os.environ.get("DEPLOYMENT_STAGE") or None,
        help="Deployment stage (e.g. staging). Required; no silent default.",
    )
    p.add_argument(
        "--region",
        default=os.environ.get("AWS_REGION") or None,
        help="AWS region. Required; no silent default.",
    )
    p.add_argument(
        "--currentspec",
        action="append",
        metavar="PATH",
        dest="currentspec_paths",
        default=None,
        help=(
            "Path to a currentspec.md to check for mid-deploy slugs (repeatable). "
            "Default: main checkout's .kiro/specs/currentspec.md via git rev-parse."
        ),
    )
    p.add_argument(
        "--allow-open-spec",
        action="append",
        metavar="SLUG",
        dest="allow_open_specs",
        default=None,
        help=(
            "Allow this spec slug to appear in currentspec.md without failing "
            "the mid-deploy check (repeatable). Use when a spec is open but its "
            "deploy step is already complete."
        ),
    )
    args = p.parse_args(argv)

    if not args.stage:
        p.error("--stage is required; e.g. --stage staging")
    if not args.region:
        p.error("--region is required; e.g. --region us-west-2")

    # Default currentspec paths: main checkout via git, no hardcoded dev paths.
    if args.currentspec_paths is None:
        args.currentspec_paths = _default_currentspec_paths(_REPO_ROOT)

    import boto3
    session = boto3.Session(profile_name=args.profile)
    ddb_client = session.client("dynamodb", region_name=args.region)
    ecs_client = session.client("ecs", region_name=args.region)
    logs_client = session.client("logs", region_name=args.region)
    cfn_client = session.client("cloudformation", region_name=args.region)

    return run_preflight(
        stage=args.stage,
        region=args.region,
        ddb_client=ddb_client,
        ecs_client=ecs_client,
        logs_client=logs_client,
        cfn_client=cfn_client,
        currentspec_paths=args.currentspec_paths,
        allow_open_specs=set(args.allow_open_specs) if args.allow_open_specs else set(),
    )


if __name__ == "__main__":
    sys.exit(main())
