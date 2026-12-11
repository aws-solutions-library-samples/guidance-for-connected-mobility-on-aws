"""Live tests for scan_runtime_launch_params.

Skipped unless ``LIVE_TESTS=1`` is set.  Requires AWS credentials with read
access to ECS and DynamoDB in us-west-2.

Exit behaviour:
- Fails (not skips) if no running ``cms-staging-fwe-agent`` task is found, unless
  ``LIVE_TESTS_ALLOW_NO_AGENTS=1`` is also set.
- Fails if any runtime-override or task-definition findings are present (zero
  findings expected; today the table plaintext check will FAIL — that is by
  design and expected until T4.4 runs).
- Prints counts of tasks, task-def revisions and table rows read (never values).
"""
from __future__ import annotations

import os
import pathlib
import sys

import pytest

# Allow importing from scripts/lib without installation.
_LIB = pathlib.Path(__file__).parent
sys.path.insert(0, str(_LIB))

LIVE = os.environ.get("LIVE_TESTS") == "1"
ALLOW_NO_AGENTS = os.environ.get("LIVE_TESTS_ALLOW_NO_AGENTS") == "1"

pytestmark = pytest.mark.skipif(not LIVE, reason="set LIVE_TESTS=1 to run")

_REGION = "us-west-2"
_STAGE_FILTER = "staging"
_AGENT_FAMILY = "cms-staging-fwe-agent"
_CERT_TABLE = "cms-staging-storage-vehicle-certificates"


@pytest.fixture(scope="module")
def ecs_client():
    boto3 = pytest.importorskip("boto3")
    return boto3.client("ecs", region_name=_REGION)


@pytest.fixture(scope="module")
def ddb_client():
    boto3 = pytest.importorskip("boto3")
    return boto3.client("dynamodb", region_name=_REGION)


def _count_running_agent_tasks(ecs) -> int:
    """Return count of running tasks from the cms-staging-fwe-agent family."""
    total = 0
    for cluster_resp in ecs.get_paginator("list_clusters").paginate():
        for cluster_arn in cluster_resp.get("clusterArns", []):
            if _STAGE_FILTER not in cluster_arn:
                continue
            paginator = ecs.get_paginator("list_tasks")
            for page in paginator.paginate(cluster=cluster_arn, family=_AGENT_FAMILY):
                total += len(page.get("taskArns", []))
    return total


def test_runtime_zero_findings_on_running_tasks(ecs_client):
    """Running cms-staging-fwe-agent tasks must carry no secret material in overrides."""
    from scan_runtime_launch_params import ScanConfig, scan_running_tasks

    cfg = ScanConfig(
        include_running_tasks=True,
        include_task_defs=False,
        stage_filter=_STAGE_FILTER,
        region=_REGION,
    )
    findings = scan_running_tasks(ecs_client, cfg)

    # Count running agent tasks for reporting.
    running_count = _count_running_agent_tasks(ecs_client)
    print(f"\ntasks_read: {running_count}")

    if not ALLOW_NO_AGENTS:
        assert running_count > 0, (
            f"No running {_AGENT_FAMILY} tasks found; "
            "if this is expected set LIVE_TESTS_ALLOW_NO_AGENTS=1"
        )

    assert findings == [], (
        f"Runtime override findings present ({len(findings)}) — "
        "key material is being passed through ECS task overrides:\n"
        + "\n".join(f.render() for f in findings)
    )


def test_zero_findings_on_active_task_definitions(ecs_client):
    """ACTIVE cms-staging-fwe-agent task-def revisions must carry no baked-in secrets."""
    from scan_runtime_launch_params import ScanConfig, scan_task_definitions

    cfg = ScanConfig(
        include_inactive=False,
        include_task_defs=True,
        include_running_tasks=False,
        stage_filter=_STAGE_FILTER,
        region=_REGION,
    )
    findings = scan_task_definitions(ecs_client, cfg)

    # Count unique revisions examined.
    revisions_seen: set[str] = set()
    paginator = ecs_client.get_paginator("list_task_definitions")
    for page in paginator.paginate(status="ACTIVE"):
        for arn in page.get("taskDefinitionArns", []):
            if _STAGE_FILTER in arn:
                revisions_seen.add(arn)
    print(f"revisions_read: {len(revisions_seen)}")

    assert findings == [], (
        f"Task-definition findings present ({len(findings)}) — "
        "secret env vars are baked into a task definition:\n"
        + "\n".join(f.render() for f in findings)
    )


def test_zero_plaintext_rows_in_certificate_table(ddb_client):
    """Certificate table must contain no rows with plaintext key material.

    This test is EXPECTED TO FAIL today (before T4.4 runs scrub). It goes
    green only after the migration is complete.  Record the failing counts here
    when they are first observed.
    """
    from scan_runtime_launch_params import scan_certificate_table

    # Unfiltered total row count — guards against a vacuous pass on an empty
    # table.  A single-page COUNT is sufficient here; we only need to confirm
    # the table is non-empty, not an exact row tally.
    total_resp = ddb_client.scan(TableName=_CERT_TABLE, Select="COUNT")
    total_rows = total_resp.get("Count", 0)
    print(f"\ntable_total_rows_approx: {total_rows}")
    assert total_rows > 0, (
        f"Table {_CERT_TABLE!r} returned COUNT=0 from an unfiltered scan — "
        "the table appears empty and the plaintext check would be vacuous"
    )

    counts = scan_certificate_table(ddb_client, _CERT_TABLE)
    print(f"certificate_table_plaintext_counts: {counts}")

    for field, count in counts.items():
        assert count == 0, (
            f"Table {_CERT_TABLE!r} has {count} rows with {field!r}; "
            "run migrate_vehicle_cert_secrets.py --phase scrub --apply to remediate"
        )
