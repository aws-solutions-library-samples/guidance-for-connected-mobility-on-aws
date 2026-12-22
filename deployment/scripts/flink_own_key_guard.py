# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Flink own-key guard: refuse configure-flink / deploy-flink-fast while any
cms-<stage>-flink-* app runs outside jars/.

Spec: .kiro/specs/2026-12-07-vss-6-1-signal-alignment spec D7 "Guards on the bans",
task T3.2a.

CLI::

    flink_own_key_guard.py --stage <s> --region <r> [--profile <p>] [--allow-app <name> ...]

--allow-app (repeatable) is passed only by fw-processor-own-key and fw-processor-shared-key (security review g3d4a
cycle 3 W1): those targets move the processor between jars/ and its own key, so it is on its own key whenever they
run. The value must be cms-<stage>-flink-<suffix> with <stage> equal to --stage and <suffix> a key of
OWN_KEY_PREFIXES. An allowed app passes when its FileKey starts with jars/ or with its own prefix from that table;
any other key, or a missing key, is still a finding. Every other app is checked as before.

Exit codes:
  0  every app uses a jars/ key, or an allowed app is on jars/ or its own prefix (or no matching apps)
  1  one or more apps run outside jars/ (own-key detected), not counting an allowed app on its own prefix
  2  any error: AWS/botocore, ReadOnlyViolation, a bad profile, an --allow-app value not in the table or for
     another stage (fail closed)

IAM (read-only, nothing else): kinesisanalyticsv2:ListApplications, which lists every app in the account (grant
it on "*" unless the Service Authorization Reference gives it a resource type; not verified 2026-12-09, the page
didn't load), and kinesisanalyticsv2:DescribeApplication on
arn:aws:kinesisanalyticsv2:<region>:<account>:application/cms-<stage>-flink*. The process-wide read-only guard
refuses any other call (security review g3a cycle 1).
"""
from __future__ import annotations

import argparse
import os
import sys

# readonly_guard lives beside this script (deployment/scripts/).
_SCRIPTS_DIR = os.path.dirname(os.path.abspath(__file__))
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import boto3  # noqa: E402
import botocore.exceptions  # noqa: E402
import readonly_guard  # noqa: E402

# App suffix -> the only own-key prefix that app may run from. Fixed in code: --allow-app can name only these.
# Every prefix ends in "/" and none is a prefix of another, so an app on another app's prefix is still a finding.
# trip-processor: TripProcessor runs the same shared JAR and moves to its own key at D7 step 4 (review g3d4b
# cycle 3 W2, user option b).
OWN_KEY_PREFIXES: dict[str, str] = {
    "fw-telemetry-processor": "fw-processor/",
    "oem-telemetry-processor": "oem-processor/",
    "trip-processor": "trip-processor/",
}


def resolve_allowed(stage: str, names: list[str]) -> dict[str, str]:
    """Map each --allow-app name to its own-key prefix; raise ValueError on a name not in the table."""
    allowed: dict[str, str] = {}
    head = f"cms-{stage}-flink-"
    for name in names:
        suffix = name[len(head):] if name.startswith(head) else None
        if suffix is None or suffix not in OWN_KEY_PREFIXES:
            raise ValueError(
                f"--allow-app {name!r} is not allowed: expected one of "
                + ", ".join(head + s for s in sorted(OWN_KEY_PREFIXES))
            )
        allowed[name] = OWN_KEY_PREFIXES[suffix]
    return allowed


def evaluate(
    client: object, stage: str, allowed: dict[str, str] | None = None
) -> tuple[list[str], list[str]]:
    """Inspect every cms-<stage>-flink-* application.

    *allowed* maps an app name to the own-key prefix it may also run from (see resolve_allowed).

    Returns
    -------
    findings : list[str]
        Application names whose FileKey does not start with ``jars/``.
    output_lines : list[str]
        Human-readable per-app lines plus a summary line.
    """
    # The same selector configure-flink rotates (`contains(ApplicationName, 'cms-<stage>-flink')`), a superset of
    # deploy-flink-fast's `starts_with(..., 'cms-<stage>-flink-')`, so the guard covers every app either target
    # updates (review g3a cycle 1). cms-<stage>-fwe-lake-writer doesn't match, by design.
    prefix = f"cms-{stage}-flink"
    apps: list[str] = []

    # Paginate list_applications until NextToken is absent.
    kwargs: dict = {}
    while True:
        resp = client.list_applications(**kwargs)
        for summary in resp.get("ApplicationSummaries", []):
            name = summary["ApplicationName"]
            if prefix in name:
                apps.append(name)
        next_token = resp.get("NextToken")
        if not next_token:
            break
        kwargs = {"NextToken": next_token}

    if not apps:
        return [], [f"No apps matching '{prefix}' found."]

    findings: list[str] = []
    output_lines: list[str] = []

    for name in apps:
        detail = client.describe_application(ApplicationName=name)
        try:
            file_key: str | None = (
                detail["ApplicationDetail"]
                ["ApplicationConfigurationDescription"]
                ["ApplicationCodeConfigurationDescription"]
                ["CodeContentDescription"]
                ["S3ApplicationCodeLocationDescription"]
                ["FileKey"]
            )
        except (KeyError, TypeError):
            file_key = None

        own_prefix = (allowed or {}).get(name)
        if file_key is not None and file_key.startswith("jars/"):
            status = "ok"
        elif own_prefix is not None and file_key is not None and file_key.startswith(own_prefix):
            status = "ALLOWED-OWN-KEY"
        else:
            status = "OWN-KEY"
            findings.append(name)

        key_display = file_key if file_key is not None else "(missing)"
        output_lines.append(f"{name} FileKey={key_display} {status}")

    if findings:
        output_lines.append(
            f"BLOCKED: {len(findings)} app(s) running outside jars/: "
            + ", ".join(findings)
            + ". The Flink bulk targets (configure-flink, deploy-flink-fast) are banned "
            "until the VSS migration's step 6 puts the processor back on the shared key "
            "(make fw-processor-shared-key)."
        )
    else:
        output_lines.append(f"All {len(apps)} app(s) use jars/ keys — ok to proceed.")

    return findings, output_lines


def main(argv: list[str] | None = None, client: object | None = None) -> int:
    """Entry point.  *client* is injected by tests; None → build from args."""
    parser = argparse.ArgumentParser(
        description="Guard Flink bulk targets while any app runs its own JAR key."
    )
    parser.add_argument("--stage", required=True, help="Deployment stage, e.g. staging")
    parser.add_argument("--region", required=True, help="AWS region, e.g. us-west-2")
    parser.add_argument("--profile", default="", help="AWS profile (empty string = no profile)")
    parser.add_argument(
        "--allow-app", action="append", default=[], metavar="NAME",
        help="cms-<stage>-flink-<suffix> allowed on its own prefix (OWN_KEY_PREFIXES); fw-processor-* targets only",
    )
    args = parser.parse_args(argv)

    try:
        # First statement after argparse: install the process-level read-only guard.
        readonly_guard.install_process_guard()
        if client is None:
            profile_name = args.profile if args.profile else None
            session = boto3.Session(region_name=args.region, profile_name=profile_name)
            client = session.client("kinesisanalyticsv2", region_name=args.region)
    except Exception as exc:  # noqa: BLE001  fail closed (e.g. ProfileNotFound)
        print(f"ERROR building client: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    try:
        allowed = resolve_allowed(args.stage, args.allow_app)
    except ValueError as exc:
        print(f"ERROR: {exc}", file=sys.stderr)
        return 2

    try:
        findings, lines = evaluate(client, args.stage, allowed)
    except readonly_guard.ReadOnlyViolation as exc:
        print(f"ERROR ReadOnlyViolation: {exc}", file=sys.stderr)
        return 2
    except botocore.exceptions.ClientError as exc:
        print(f"ERROR AWS ClientError: {exc}", file=sys.stderr)
        return 2
    except Exception as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2

    for line in lines:
        print(line)

    return 1 if findings else 0


if __name__ == "__main__":
    sys.exit(main())
