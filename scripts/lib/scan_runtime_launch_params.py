#!/usr/bin/env python3
"""Runtime launch-parameter scanner.

Scans ECS task definitions AND currently-running tasks for secret material
carried through `containerDefinitions[].environment` (baked into the task-def
revision) or `overrides.containerOverrides[].environment` (RunTask-time env
values captured on the task record and returned by `ecs:DescribeTasks`).

The publish-time secret-scanner (`scripts/lib/secret-scan.py`) covers only
repository content; runtime launch parameters are a category it does not
cover at all. This scanner exists to close that gap — see
`issues/2026-08-04-iot-private-keys-in-ecs-task-overrides/`.

Detects:
  - PEM key blocks (BEGIN [RSA|EC|OPENSSH] PRIVATE KEY, ENCRYPTED PRIVATE KEY,
    BEGIN CERTIFICATE)
  - env-value shapes that look like AWS access keys (AKIA*, ASIA*)
  - env NAMES that are almost always vehicles for secrets (PRIVATE_KEY,
    CERTIFICATE, API_KEY, PASSWORD, SECRET, TOKEN) even when the value is empty
    (which flags a NEW task definition that inherited the risky shape) —
    tunable via --allowed-secret-names for legitimate cases.

Exit codes:
  0  clean, no findings
  1  usage / configuration error
  2  findings present (critical)

Handling rule (see report.md's HANDLING section):
  NEVER print the matched value. Print only container/env-name references.
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from dataclasses import dataclass, field
from typing import Iterable

try:
    import boto3
except ImportError:  # pragma: no cover
    print("error: boto3 required for live-account scans", file=sys.stderr)
    sys.exit(1)


# ── Detection rules ─────────────────────────────────────────────────────────
# Values are matched case-sensitively for PEM markers (those are always
# upper-case per RFC 7468) but case-insensitively for env NAMES.
_PEM_VALUE_RE = re.compile(
    r"-----BEGIN (?:RSA |EC |DSA |OPENSSH |ENCRYPTED )?PRIVATE KEY-----"
)
_CERTIFICATE_VALUE_RE = re.compile(r"-----BEGIN CERTIFICATE-----")
_AKIA_VALUE_RE = re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b")

_SECRET_NAME_RE = re.compile(
    r"^(?:private[_-]?key|certificate|cert[_-]?pem|priv[_-]?key|api[_-]?key|"
    r"password|secret|token|access[_-]?key|client[_-]?secret)$",
    re.IGNORECASE,
)


@dataclass
class Finding:
    where: str  # "taskdef" or "runtime-override"
    task_arn: str
    revision: int | None
    container: str
    env_name: str
    reason: str
    severity: str = "critical"

    def render(self) -> str:
        loc = f"{self.task_arn}" + (f":r{self.revision}" if self.revision else "")
        return (
            f"[{self.severity.upper():>8}] {self.where}  "
            f"{loc}  container={self.container}  env={self.env_name}  reason={self.reason}"
        )


@dataclass
class ScanConfig:
    include_inactive: bool = False
    include_task_defs: bool = True
    include_running_tasks: bool = True
    allowed_secret_names: set[str] = field(default_factory=set)
    stage_filter: str | None = None
    region: str = "us-west-2"


def classify_env(container: str, name: str, value: str) -> str | None:
    """Return a reason string if this env pair is a finding, else None."""
    if value and _PEM_VALUE_RE.search(value):
        return "PEM private-key block in env value"
    if value and _CERTIFICATE_VALUE_RE.search(value):
        return "PEM certificate block in env value"
    if value and _AKIA_VALUE_RE.search(value):
        return "AWS access-key ID shape in env value"
    if _SECRET_NAME_RE.match(name):
        return f"secret-shaped env NAME (‘{name}’) — even empty, this is the wrong delivery"
    return None


def _scan_env_list(
    envs: list[dict],
    container_name: str,
    allowed_secret_names: set[str],
) -> Iterable[tuple[str, str]]:
    """Yield (env_name, reason) for each finding."""
    for e in envs or []:
        name = e.get("name", "")
        value = e.get("value", "")
        if name in allowed_secret_names:
            continue
        reason = classify_env(container_name, name, value)
        if reason:
            yield name, reason


def scan_task_definitions(
    ecs, cfg: ScanConfig
) -> list[Finding]:
    findings: list[Finding] = []
    statuses = ["ACTIVE"] + (["INACTIVE"] if cfg.include_inactive else [])
    for status in statuses:
        paginator = ecs.get_paginator("list_task_definitions")
        for page in paginator.paginate(status=status):
            for arn in page.get("taskDefinitionArns", []):
                if cfg.stage_filter and cfg.stage_filter not in arn:
                    continue
                td = ecs.describe_task_definition(taskDefinition=arn)[
                    "taskDefinition"
                ]
                rev = td.get("revision")
                for c in td.get("containerDefinitions", []):
                    cname = c.get("name", "?")
                    for env_name, reason in _scan_env_list(
                        c.get("environment", []),
                        cname,
                        cfg.allowed_secret_names,
                    ):
                        findings.append(
                            Finding(
                                where="taskdef",
                                task_arn=arn,
                                revision=rev,
                                container=cname,
                                env_name=env_name,
                                reason=reason,
                            )
                        )
    return findings


def scan_running_tasks(ecs, cfg: ScanConfig) -> list[Finding]:
    findings: list[Finding] = []
    for cluster_arn in _iter_clusters(ecs):
        if cfg.stage_filter and cfg.stage_filter not in cluster_arn:
            continue
        for task_arns in _iter_task_arn_batches(ecs, cluster_arn):
            if not task_arns:
                continue
            resp = ecs.describe_tasks(cluster=cluster_arn, tasks=task_arns)
            for t in resp.get("tasks", []):
                task_arn = t.get("taskArn", "?")
                overrides = t.get("overrides", {}).get("containerOverrides", [])
                for co in overrides:
                    cname = co.get("name", "?")
                    for env_name, reason in _scan_env_list(
                        co.get("environment", []),
                        cname,
                        cfg.allowed_secret_names,
                    ):
                        findings.append(
                            Finding(
                                where="runtime-override",
                                task_arn=task_arn,
                                revision=None,
                                container=cname,
                                env_name=env_name,
                                reason=reason,
                            )
                        )
    return findings


def _iter_clusters(ecs) -> Iterable[str]:
    paginator = ecs.get_paginator("list_clusters")
    for page in paginator.paginate():
        yield from page.get("clusterArns", [])


def _iter_task_arn_batches(ecs, cluster_arn: str) -> Iterable[list[str]]:
    paginator = ecs.get_paginator("list_tasks")
    for page in paginator.paginate(cluster=cluster_arn):
        arns = page.get("taskArns", [])
        # describe_tasks accepts up to 100 per call
        for i in range(0, len(arns), 100):
            yield arns[i : i + 100]


def format_report(findings: list[Finding]) -> str:
    if not findings:
        return "OK — no runtime-launch secret findings\n"
    lines = [f"FAIL — {len(findings)} finding(s):"]
    for f in findings:
        lines.append(f"  {f.render()}")
    lines.append("")
    lines.append("Remediation for env-in-task-overrides:")
    lines.append("  - Move to Secrets Manager or SSM SecureString")
    lines.append("  - Reference from taskDefinition.containerDefinitions[].secrets[]")
    lines.append("  - Never re-inject via containerOverrides.environment")
    return "\n".join(lines) + "\n"


_CERT_TABLE_FIELDS = (
    "certificatePem",
    "privateKey",
    "pendingCertificatePem",
    "pendingPrivateKey",
)


def scan_certificate_table(ddb_client, table_name: str) -> dict:
    """Count rows in *table_name* that carry each plaintext certificate field.

    Uses ``Select=COUNT`` with ``FilterExpression=attribute_exists(#f)`` for
    each field in ``_CERT_TABLE_FIELDS`` so that values are never read — only
    counts are returned.

    Returns:
        dict mapping each field name to the integer count of rows that carry it.
        For example: ``{"certificatePem": 22, "privateKey": 22, ...}``.

    Raises:
        botocore.exceptions.ClientError: propagated on any DynamoDB error so
        the caller can decide whether to treat it as "no plaintext" (it must
        not — fail closed).
    """
    counts: dict = {}
    for field_name in _CERT_TABLE_FIELDS:
        total = 0
        kwargs: dict = {
            "TableName": table_name,
            "Select": "COUNT",
            "FilterExpression": "attribute_exists(#f)",
            "ExpressionAttributeNames": {"#f": field_name},
        }
        while True:
            resp = ddb_client.scan(**kwargs)
            total += resp.get("Count", 0)
            last_key = resp.get("LastEvaluatedKey")
            if not last_key:
                break
            kwargs["ExclusiveStartKey"] = last_key
        counts[field_name] = total
    return counts


def main(argv: list[str] | None = None) -> int:
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("--region", default=os.environ.get("AWS_REGION", "us-west-2"))
    p.add_argument("--stage-filter", default=None,
                   help="Only scan resources with this substring in their ARN (e.g. 'staging')")
    p.add_argument("--include-inactive", action="store_true",
                   help="Also scan INACTIVE task-def revisions")
    p.add_argument("--task-defs-only", action="store_true",
                   help="Skip running-tasks scan")
    p.add_argument("--running-tasks-only", action="store_true",
                   help="Skip task-definitions scan")
    p.add_argument("--allowed-secret-names", nargs="*", default=[],
                   help="Env names that are ALLOWED to be secret-shaped (e.g. legacy compatibility)")
    p.add_argument("--json", action="store_true", help="Emit findings as JSON")
    args = p.parse_args(argv)

    cfg = ScanConfig(
        include_inactive=args.include_inactive,
        include_task_defs=not args.running_tasks_only,
        include_running_tasks=not args.task_defs_only,
        allowed_secret_names=set(args.allowed_secret_names),
        stage_filter=args.stage_filter,
        region=args.region,
    )

    ecs = boto3.client("ecs", region_name=args.region)

    findings: list[Finding] = []
    if cfg.include_task_defs:
        findings.extend(scan_task_definitions(ecs, cfg))
    if cfg.include_running_tasks:
        findings.extend(scan_running_tasks(ecs, cfg))

    if args.json:
        print(json.dumps([f.__dict__ for f in findings], indent=2))
    else:
        print(format_report(findings))

    return 0 if not findings else 2


if __name__ == "__main__":  # pragma: no cover
    sys.exit(main())
