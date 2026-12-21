"""`make start-critical-event-engine` restores the engine's state when it has a snapshot.

Issue 2026-12-13-start-critical-event-engine-snapshot-query: the target read the latest snapshot with
`--query 'SnapshotDetails[0].SnapshotName'`, but ListApplicationSnapshots returns `SnapshotSummaries`, so the query
always printed `None` and every `deploy-flink-fast` started the engine with SKIP_RESTORE_FROM_SNAPSHOT, dropping its
open episodes and signal windows.

These tests run the real recipe with a fake `aws` on PATH. The fake answers `list-application-snapshots` from a
canned response that is first validated against botocore's ListApplicationSnapshots output shape, and applies the
recipe's own `--query` with JMESPath, as the AWS CLI does. So a query against a key the API does not return fails
here the way it failed live.

Run with:
  cd deployment && .venv/bin/python -m pytest scripts/test_start_critical_event_engine.py -v
"""
from __future__ import annotations

import datetime
import json
import os
import stat
import subprocess
import sys
import textwrap

import botocore.session
import pytest
from botocore.validate import ParamValidator

_HERE = os.path.dirname(os.path.abspath(__file__))
_DEPLOYMENT = os.path.dirname(_HERE)
_APP = "cms-test-flink-critical-event-engine"


def _summary(name: str, status: str) -> dict:
    return {"SnapshotName": name, "SnapshotStatus": status, "ApplicationVersionId": 3,
            "SnapshotCreationTimestamp": datetime.datetime(2026, 12, 16, 20, 0, 0)}


def _validated(response: dict) -> dict:
    """Fail the test if `response` is not a valid ListApplicationSnapshots output."""
    model = botocore.session.get_session().get_service_model("kinesisanalyticsv2")
    shape = model.operation_model("ListApplicationSnapshots").output_shape
    report = ParamValidator().validate(response, shape)
    assert not report.has_errors(), report.generate_report()
    return response


_FAKE_AWS = textwrap.dedent('''\
    #!{python}
    """Fake aws CLI for the start-critical-event-engine recipe."""
    import json, os, sys
    import jmespath
    args = sys.argv[1:]
    state = os.environ["FAKE_AWS_STATE"]
    with open(os.path.join(state, "calls.log"), "a") as fh:
        fh.write(json.dumps(args) + "\\n")
    def opt(name):
        return args[args.index(name) + 1] if name in args else None
    def emit(response, pages=None):
        """Like the AWS CLI: json output applies --query to the merged result; text output applies it to each
        page and prints one line per page (None for a missing value)."""
        query = opt("--query")
        def q(r):
            return jmespath.search(query, r) if query else r
        if opt("--output") == "json":
            print(json.dumps(q(response)))
            return
        for page in pages or [response]:
            value = q(page)
            print("None" if value is None else value)
    if not args or args[0] != "kinesisanalyticsv2":
        sys.exit(1)  # aws configure ... at Makefile parse time: nothing configured
    op = args[1]
    if op == "describe-application":
        emit({{"ApplicationDetail": {{"ApplicationStatus": os.environ.get("FAKE_STATUS", "READY")}}}})
    elif op == "list-application-snapshots":
        if "FAKE_LIST_STDOUT" in os.environ:  # a raw answer with exit 0
            sys.stdout.write(os.environ["FAKE_LIST_STDOUT"])
            sys.exit(0)
        if os.environ.get("FAKE_LIST_FAILS"):
            print("An error occurred (AccessDeniedException)", file=sys.stderr)
            sys.exit(254)
        with open(os.path.join(state, "snapshots.json")) as fh:
            response = json.load(fh)
        size = int(os.environ.get("FAKE_PAGE_SIZE", "50"))
        items = response["SnapshotSummaries"]
        pages = [{{"SnapshotSummaries": items[i:i + size]}} for i in range(0, len(items), size)] or [response]
        emit(response, pages)
    elif op == "start-application":
        if os.environ.get("FAKE_START_FAILS"):
            print("An error occurred (InvalidApplicationConfigurationException)", file=sys.stderr)
            sys.exit(254)
        print(json.dumps({{}}))
    else:
        sys.exit(2)
''')


@pytest.fixture
def run(tmp_path):
    bindir = tmp_path / "bin"
    bindir.mkdir()
    aws = bindir / "aws"
    aws.write_text(_FAKE_AWS.format(python=sys.executable))
    aws.chmod(aws.stat().st_mode | stat.S_IEXEC)
    sleep = bindir / "sleep"
    sleep.write_text("#!/bin/sh\nexit 0\n")
    sleep.chmod(sleep.stat().st_mode | stat.S_IEXEC)

    def _run(snapshots: list[dict] | None = None, **env_extra: str):
        response = _validated({"SnapshotSummaries": snapshots or []})
        (tmp_path / "snapshots.json").write_text(json.dumps(response, default=str))
        (tmp_path / "calls.log").write_text("")
        env = {**os.environ, "PATH": f"{bindir}{os.pathsep}{os.environ['PATH']}",
               "FAKE_AWS_STATE": str(tmp_path), **env_extra}
        proc = subprocess.run(
            ["make", "-s", "start-critical-event-engine", "DEPLOYMENT_STAGE=test", "AWS_REGION=us-west-2",
             "AWS_PROFILE=fake"],
            cwd=_DEPLOYMENT, env=env, capture_output=True, text=True, timeout=60)
        calls = [json.loads(line) for line in (tmp_path / "calls.log").read_text().splitlines()]
        starts = [c for c in calls if c[:2] == ["kinesisanalyticsv2", "start-application"]]
        return proc, starts

    return _run


def _restore_type(start: list[str]) -> str:
    config = json.loads(start[start.index("--run-configuration") + 1])
    return config["ApplicationRestoreConfiguration"]["ApplicationRestoreType"]


def test_a_ready_snapshot_is_restored(run):
    proc, starts = run([_summary("STOP-ce-1", "READY"), _summary("STOP-ce-0", "READY")])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert len(starts) == 1
    assert starts[0][starts[0].index("--application-name") + 1] == _APP
    assert _restore_type(starts[0]) == "RESTORE_FROM_LATEST_SNAPSHOT"
    assert "RESTORE_FROM_LATEST_SNAPSHOT" in proc.stdout


def test_no_snapshot_starts_without_restore(run):
    proc, starts = run([])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert [_restore_type(s) for s in starts] == ["SKIP_RESTORE_FROM_SNAPSHOT"]


def test_only_unusable_snapshots_start_without_restore(run):
    """CREATING, DELETING and FAILED snapshots can't be restored from."""
    proc, starts = run([_summary("a", "FAILED"), _summary("b", "CREATING"), _summary("c", "DELETING")])
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert [_restore_type(s) for s in starts] == ["SKIP_RESTORE_FROM_SNAPSHOT"]


def test_a_failed_snapshot_list_does_not_start_the_engine(run):
    """Fail closed: an unreadable list must not start the engine with its state dropped."""
    proc, starts = run([_summary("a", "READY")], FAKE_LIST_FAILS="1")
    assert proc.returncode != 0
    assert starts == []
    assert "not started" in proc.stdout + proc.stderr


def test_an_engine_that_is_not_ready_is_left_alone(run):
    proc, starts = run([_summary("a", "READY")], FAKE_STATUS="RUNNING")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert starts == []


def test_snapshots_over_several_pages_are_counted_once(run):
    """Review c1 Critical: with --output text the CLI prints one count per page ("5\n5\n2" on staging with
    --page-size 5), which read as no snapshot. 120 snapshots is three 50-item pages."""
    snaps = [_summary(f"STOP-ce-{i}", "READY" if i % 2 else "FAILED") for i in range(120)]
    proc, starts = run(snaps, FAKE_PAGE_SIZE="50")
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert [_restore_type(s) for s in starts] == ["RESTORE_FROM_LATEST_SNAPSHOT"]


def test_a_rejected_start_fails_the_target(run):
    proc, starts = run([_summary("a", "READY")], FAKE_START_FAILS="1")
    assert proc.returncode != 0
    assert len(starts) == 1
    assert "start failed" in proc.stdout + proc.stderr


@pytest.mark.parametrize("stdout", ["", "null\n", "None\n", "5\n5\n2\n", "-1\n", "12x\n"])
def test_a_count_that_is_not_one_integer_does_not_start_the_engine(run, stdout):
    """Review c2 W1: the CLI exits 0 but its answer is not a single whole number."""
    proc, starts = run([_summary("a", "READY")], FAKE_LIST_STDOUT=stdout)
    assert proc.returncode != 0, proc.stdout
    assert starts == []
    assert "not started" in proc.stdout + proc.stderr
