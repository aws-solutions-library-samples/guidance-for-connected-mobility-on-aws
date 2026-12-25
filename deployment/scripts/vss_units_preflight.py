# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""VSS units-switch preflight: refuse the aligner's ``--apply`` (VSS 6.1 D7 step 4) until every producer and
processor that converts runs the release.

Spec: .kiro/specs/2026-12-07-vss-6-1-signal-alignment spec D7 step 4, D11; review g3d4b cycle 2 C1 and W4, cycle 3
W1 and W2 (user answers decisions.md 2026-12-11 19:47Z).

CLI::

    vss_units_preflight.py --stage <s> --region <r> [--profile <p>]
        --expect-own-key fw-telemetry-processor=<FileKey>
        --expect-own-key trip-processor=<FileKey>
        [--expect-own-key oem-telemetry-processor=<FileKey>]

Checks (all must pass):

(a) W4. Each named app ``cms-<stage>-flink-<app>`` has ``ApplicationStatus == RUNNING`` and exactly the expected
    ``FileKey``. The app must be a key of ``flink_own_key_guard.OWN_KEY_PREFIXES``. A READY/STARTING app, a different
    key or a missing key is a finding. ``fw-telemetry-processor`` and ``trip-processor`` are required. TripProcessor
    runs the same shared JAR and moves to its own ``trip-processor/`` key at D7 step 4 (cycle 3 W2, user option b);
    if that move is ever skipped, the operator passes the shared key ``jars/cms-telemetry-processor-1.0.0.zip``.
(a') Cycle 3 W1. The OEM app ``cms-<stage>-flink-oem-telemetry-processor`` is always described:
    - with ``--expect-own-key oem-telemetry-processor=<FileKey>`` (OEM1 option b, OEM app on its own key): check (a);
    - without it (OEM1 option a, OEM app stopped just before ``--apply``): it must be ``READY`` (stopped). Any other
      status (``RUNNING``, ``STARTING``, ``UPDATING``, ``STOPPING``, ...) is a finding naming the app and its status,
      because a running OEM app is on the old JAR and the old manifest and sends old units.
(b) C1. No task with desired status RUNNING in the simulation cluster ``cms-<stage>-simulation`` runs a revision of
    the simulator family ``cms-<stage>-sim-worker`` older than the family's latest ACTIVE revision. Those are the
    names ``deployment/stacks/simulation_stack.py`` gives the cluster (``cluster_name``) and the worker task
    definition (``family``). ``services/simulation/lambda/simulation_lambda.py`` starts every legacy and CS-portal
    simulation with ``run_task(cluster=ECS_CLUSTER, taskDefinition=<family of WORKER_TASK_DEF>)``, i.e. the latest
    ACTIVE revision at start time, and a running task keeps that revision's image. Every offending task ARN is
    listed. The FWE families (``-fwe-agent``, ``-fwe-simulator``) are not checked: FWE values are converted by the
    processor (``FWTelemetryProcessor.toVssUnits``), which check (a) covers.

The latest ACTIVE revision is ``DescribeTaskDefinition`` on the bare family name, which returns the latest ACTIVE
revision. Every list call is paginated (``ListTasks`` by ``nextToken``); ``DescribeTasks`` runs in batches of 100.

Exit codes:
  0  both checks pass
  1  refused: an app not RUNNING on its expected key, the OEM app not stopped without an OEM expectation, or an
     old-revision simulator task (each one named)
  2  any error (fail closed): AWS/botocore, ReadOnlyViolation, a bad profile, a bad --expect-own-key value, a
     DescribeTasks failure, an unresolvable family

IAM (read-only, nothing else):
  kinesisanalyticsv2:DescribeApplication  on arn:aws:kinesisanalyticsv2:<region>:<account>:application/cms-<stage>-flink-*
  ecs:DescribeTaskDefinition              on "*" (the action supports no resource-level permissions)
  ecs:ListTasks                           on arn:aws:ecs:<region>:<account>:container-instance/cms-<stage>-simulation/*
                                          (or "*" with condition ecs:cluster = the cluster ARN)
  ecs:DescribeTasks                       on arn:aws:ecs:<region>:<account>:task/cms-<stage>-simulation/*
The process-wide read-only guard refuses any other call. The resource forms are from the ECS and Managed Flink
Service Authorization Reference as understood on 2026-12-11, not re-verified against the live page.
"""
from __future__ import annotations

import argparse
import os
import sys

# readonly_guard and flink_own_key_guard live beside this script (deployment/scripts/).
_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import boto3  # noqa: E402
import botocore.exceptions  # noqa: E402
import readonly_guard  # noqa: E402
from flink_own_key_guard import OWN_KEY_PREFIXES  # noqa: E402

_DESCRIBE_TASKS_BATCH = 100
_REQUIRED_APPS = ("fw-telemetry-processor", "trip-processor")
_OEM_APP = "oem-telemetry-processor"
_STOPPED = "READY"


class PreflightError(RuntimeError):
    """A condition the preflight can't decide on; exits 2."""


def parse_expectations(stage: str, values: list[str]) -> dict[str, str]:
    """Map ``cms-<stage>-flink-<app>`` -> expected FileKey from ``<app>=<FileKey>`` values.

    Raises ValueError on a malformed value, an app not in OWN_KEY_PREFIXES, an empty key or a repeated app.
    """
    if not values:
        raise ValueError(
            "--expect-own-key fw-telemetry-processor=<FileKey> and --expect-own-key trip-processor=<FileKey> "
            "are required"
        )
    expected: dict[str, str] = {}
    for value in values:
        app, sep, key = value.partition("=")
        if not sep or not key.strip():
            raise ValueError(f"--expect-own-key {value!r}: expected <app>=<FileKey>")
        if app not in OWN_KEY_PREFIXES:
            raise ValueError(
                f"--expect-own-key {value!r}: app must be one of " + ", ".join(sorted(OWN_KEY_PREFIXES))
            )
        name = f"cms-{stage}-flink-{app}"
        if name in expected:
            raise ValueError(f"--expect-own-key {app} given twice")
        expected[name] = key
    for app in _REQUIRED_APPS:
        if f"cms-{stage}-flink-{app}" not in expected:
            raise ValueError(f"--expect-own-key {app}=<FileKey> is required")
    return expected


def _file_key(detail: dict) -> str | None:
    try:
        return (
            detail["ApplicationConfigurationDescription"]
            ["ApplicationCodeConfigurationDescription"]
            ["CodeContentDescription"]
            ["S3ApplicationCodeLocationDescription"]
            ["FileKey"]
        )
    except (KeyError, TypeError):
        return None


def check_apps(kda: object, expected: dict[str, str]) -> tuple[list[str], list[str]]:
    """Check (a). Returns (findings, output lines)."""
    findings: list[str] = []
    lines: list[str] = []
    for name, want_key in expected.items():
        detail = kda.describe_application(ApplicationName=name)["ApplicationDetail"]
        status = detail.get("ApplicationStatus")
        file_key = _file_key(detail)
        ok = status == "RUNNING" and file_key == want_key
        if not ok:
            findings.append(name)
        lines.append(
            f"{name} status={status} FileKey={file_key if file_key is not None else '(missing)'} "
            f"expected=RUNNING FileKey={want_key} {'ok' if ok else 'REFUSED'}"
        )
    return findings, lines


def check_oem_stopped(kda: object, stage: str, expected: dict[str, str]) -> tuple[list[str], list[str]]:
    """Check (a'). Without an OEM expectation the OEM app must be stopped (READY). Returns (findings, lines)."""
    name = f"cms-{stage}-flink-{_OEM_APP}"
    if name in expected:
        return [], []  # option (b): check (a) covers it
    detail = kda.describe_application(ApplicationName=name)["ApplicationDetail"]
    status = detail.get("ApplicationStatus")
    ok = status == _STOPPED
    line = (f"{name} status={status} expected={_STOPPED} (stopped; no --expect-own-key {_OEM_APP}) "
            f"{'ok' if ok else 'REFUSED'}")
    return ([] if ok else [f"{name} (status={status})"]), [line]


def _parse_task_def_arn(arn: str) -> tuple[str, int]:
    """``arn:...:task-definition/<family>:<rev>`` -> (family, rev). Raises ValueError."""
    tail = arn.rsplit("/", 1)[-1]
    family, sep, rev = tail.rpartition(":")
    if not sep or not family:
        raise ValueError(arn)
    return family, int(rev)


def check_sim_tasks(ecs: object, stage: str) -> tuple[list[str], list[str]]:
    """Check (b). Returns (offending task ARNs, output lines)."""
    cluster = f"cms-{stage}-simulation"
    family = f"cms-{stage}-sim-worker"

    td = ecs.describe_task_definition(taskDefinition=family)["taskDefinition"]
    if td.get("family") != family or not isinstance(td.get("revision"), int):
        raise PreflightError(f"could not resolve the latest ACTIVE revision of {family}: {td.get('taskDefinitionArn')}")
    latest = td["revision"]

    arns: list[str] = []
    kwargs: dict = {"cluster": cluster, "family": family, "desiredStatus": "RUNNING"}
    while True:
        resp = ecs.list_tasks(**kwargs)
        arns.extend(resp.get("taskArns", []))
        token = resp.get("nextToken")
        if not token:
            break
        kwargs = {**kwargs, "nextToken": token}

    offending: list[str] = []
    lines: list[str] = [f"{family}: latest ACTIVE revision {latest}; {len(arns)} running task(s) in {cluster}"]
    for i in range(0, len(arns), _DESCRIBE_TASKS_BATCH):
        batch = arns[i:i + _DESCRIBE_TASKS_BATCH]
        resp = ecs.describe_tasks(cluster=cluster, tasks=batch)
        if resp.get("failures"):
            raise PreflightError(f"DescribeTasks failures: {resp['failures']}")
        seen = set()
        for task in resp.get("tasks", []):
            arn = task.get("taskArn", "?")
            seen.add(arn)
            td_arn = task.get("taskDefinitionArn", "")
            try:
                t_family, t_rev = _parse_task_def_arn(td_arn)
            except ValueError:
                t_family, t_rev = None, None
            if t_family != family or t_rev is None or t_rev < latest:
                offending.append(arn)
                lines.append(f"  OLD-REVISION {arn} taskDefinition={td_arn or '(missing)'} "
                             f"lastStatus={task.get('lastStatus')}")
        missing = set(batch) - seen
        if missing:
            raise PreflightError(f"DescribeTasks returned no detail for {sorted(missing)}")
    return offending, lines


def evaluate(kda: object, ecs: object, stage: str, expected: dict[str, str]) -> tuple[bool, list[str]]:
    """Run both checks. Returns (refused, output lines)."""
    app_findings, lines = check_apps(kda, expected)
    oem_findings, oem_lines = check_oem_stopped(kda, stage, expected)
    lines += oem_lines
    offending, sim_lines = check_sim_tasks(ecs, stage)
    lines += sim_lines
    if app_findings:
        lines.append("REFUSED (a): not RUNNING on the expected FileKey: " + ", ".join(app_findings))
    if oem_findings:
        lines.append(
            "REFUSED (a'): OEM app not stopped and no --expect-own-key oem-telemetry-processor given "
            "(option a: stop it before --apply; option b: pass its own key): " + ", ".join(oem_findings)
        )
    if offending:
        lines.append(
            f"REFUSED (b): {len(offending)} simulator task(s) on an old revision (old units). Stop them before "
            "--apply: " + ", ".join(offending)
        )
    refused = bool(app_findings or oem_findings or offending)
    if not refused:
        lines.append(
            "Preflight passed: apps on the expected keys, OEM app on its key or stopped, and no old-revision "
            "simulator task."
        )
    return refused, lines


def main(argv: list[str] | None = None, kda_client: object | None = None, ecs_client: object | None = None) -> int:
    """Entry point. Clients are injected by tests; None -> build from args."""
    parser = argparse.ArgumentParser(description="VSS units-switch preflight (D7 step 4, before --apply).")
    parser.add_argument("--stage", required=True)
    parser.add_argument("--region", required=True)
    parser.add_argument("--profile", default="", help="AWS profile (empty string = no profile)")
    parser.add_argument("--expect-own-key", action="append", default=[], metavar="APP=FILEKEY")
    args = parser.parse_args(argv)

    try:
        # First statement after argparse: install the process-level read-only guard.
        readonly_guard.install_process_guard()
        if kda_client is None or ecs_client is None:
            session = boto3.Session(region_name=args.region, profile_name=args.profile or None)
            kda_client = kda_client or session.client("kinesisanalyticsv2", region_name=args.region)
            ecs_client = ecs_client or session.client("ecs", region_name=args.region)
    except Exception as exc:  # noqa: BLE001  fail closed (e.g. ProfileNotFound)
        print(f"ERROR building clients: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    try:
        expected = parse_expectations(args.stage, args.expect_own_key)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    try:
        refused, lines = evaluate(kda_client, ecs_client, args.stage, expected)
    except readonly_guard.ReadOnlyViolation as exc:
        print(f"ERROR ReadOnlyViolation: {exc}", file=sys.stderr)
        return 2
    except botocore.exceptions.ClientError as exc:
        print(f"ERROR AWS ClientError: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:  # noqa: BLE001  fail closed
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    for line in lines:
        print(line)
    return 1 if refused else 0


if __name__ == "__main__":
    sys.exit(main())
