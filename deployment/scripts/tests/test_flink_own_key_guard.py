# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for flink_own_key_guard.py.

Spec: .kiro/specs/2026-12-07-vss-6-1-signal-alignment spec D7 "Guards on the bans",
task T3.2a.

All tests inject a fake client; no AWS calls are made.
"""
from __future__ import annotations

import os
import subprocess
import sys

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import flink_own_key_guard  # noqa: E402
import readonly_guard  # noqa: E402

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

_HERE = os.path.dirname(os.path.abspath(__file__))
_DEPLOYMENT_DIR = os.path.abspath(os.path.join(_HERE, "../.."))
_MAKE_FLAGS = [
    "DEPLOYMENT_STAGE=staging",
    "AWS_REGION=us-west-2",
    "AWS_PROFILE=x",
]


@pytest.fixture(autouse=True)
def _reset_process_guard():
    """Ensure the process guard is torn down after each test."""
    yield
    readonly_guard._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None


def _make_app_detail(app_name: str, file_key: str | None) -> dict:
    """Build a minimal describe_application response."""
    if file_key is not None:
        code_desc = {
            "ApplicationCodeConfigurationDescription": {
                "CodeContentTypeDescription": "ZIPFILE",
                "CodeContentDescription": {
                    "S3ApplicationCodeLocationDescription": {
                        "BucketARN": "arn:aws:s3:::bucket",
                        "FileKey": file_key,
                    }
                },
            }
        }
    else:
        # Missing key path entirely
        code_desc = {}

    return {
        "ApplicationDetail": {
            "ApplicationName": app_name,
            "ApplicationStatus": "RUNNING",
            "ApplicationVersionId": 1,
            "ApplicationConfigurationDescription": code_desc,
        }
    }


class _FakeClient:
    """Minimal fake kinesisanalyticsv2 client for single-page tests."""

    def __init__(self, apps: list[tuple[str, str | None]]):
        """apps: list of (app_name, file_key_or_None)."""
        self._apps = apps

    def list_applications(self, **kwargs):
        return {
            "ApplicationSummaries": [
                {"ApplicationName": name} for name, _ in self._apps
            ]
        }

    def describe_application(self, ApplicationName: str):
        for name, key in self._apps:
            if name == ApplicationName:
                return _make_app_detail(name, key)
        raise ClientError(
            {"Error": {"Code": "ResourceNotFoundException", "Message": "not found"}},
            "DescribeApplication",
        )


class _FakeClientTwoPages:
    """Fake client that simulates NextToken pagination."""

    def __init__(
        self,
        page1: list[tuple[str, str | None]],
        page2: list[tuple[str, str | None]],
    ):
        self._page1 = page1
        self._page2 = page2
        self._all = {name: key for name, key in page1 + page2}

    def list_applications(self, **kwargs):
        if "NextToken" in kwargs:
            return {
                "ApplicationSummaries": [
                    {"ApplicationName": name} for name, _ in self._page2
                ]
            }
        return {
            "ApplicationSummaries": [
                {"ApplicationName": name} for name, _ in self._page1
            ],
            "NextToken": "token-page-2",
        }

    def describe_application(self, ApplicationName: str):
        key = self._all.get(ApplicationName)
        return _make_app_detail(ApplicationName, key)


class _FakeClientDescribeError:
    """Fake client whose describe_application raises ClientError."""

    def __init__(self, apps: list[str]):
        self._apps = apps

    def list_applications(self, **kwargs):
        return {
            "ApplicationSummaries": [{"ApplicationName": n} for n in self._apps]
        }

    def describe_application(self, ApplicationName: str):
        raise ClientError(
            {"Error": {"Code": "AccessDeniedException", "Message": "denied"}},
            "DescribeApplication",
        )


# ---------------------------------------------------------------------------
# Tests 1-6: guard logic via evaluate() and main()
# ---------------------------------------------------------------------------

def test_all_apps_on_jars_key_exits_0():
    """Test 1: all apps using jars/ keys → exit 0."""
    client = _FakeClient([
        ("cms-staging-flink-fw-telemetry", "jars/cms-telemetry-processor-1.0.0.zip"),
        ("cms-staging-flink-campaign-sync", "jars/cms-telemetry-processor-1.0.0.zip"),
    ])
    rc = flink_own_key_guard.main(["--stage", "staging", "--region", "us-west-2"], client=client)
    assert rc == 0


def test_own_key_app_exits_1_and_names_app():
    """Test 2: one app on fw-processor/... own key → exit 1, app named."""
    own_key = "fw-processor/abc123/cms-telemetry-processor-1.0.0.zip"
    client = _FakeClient([
        ("cms-staging-flink-fw-telemetry-processor", own_key),
        ("cms-staging-flink-campaign-sync", "jars/cms-telemetry-processor-1.0.0.zip"),
    ])
    findings, lines = flink_own_key_guard.evaluate(client, "staging")
    assert findings == ["cms-staging-flink-fw-telemetry-processor"]
    assert any("cms-staging-flink-fw-telemetry-processor" in ln for ln in lines)
    assert any("OWN-KEY" in ln for ln in lines)

    rc = flink_own_key_guard.main(["--stage", "staging", "--region", "us-west-2"], client=client)
    assert rc == 1


def test_pagination_own_key_on_page2_exits_1():
    """Test 3: own-key app on page 2 of list_applications → exit 1."""
    page1 = [("cms-staging-flink-campaign-sync", "jars/cms-telemetry-processor-1.0.0.zip")]
    page2 = [
        ("cms-staging-flink-fw-telemetry-processor",
         "fw-processor/abc123/cms-telemetry-processor-1.0.0.zip"),
    ]
    client = _FakeClientTwoPages(page1, page2)
    rc = flink_own_key_guard.main(["--stage", "staging", "--region", "us-west-2"], client=client)
    assert rc == 1


def test_describe_client_error_exits_2():
    """Test 4: describe_application raises ClientError → exit 2 (fail closed)."""
    client = _FakeClientDescribeError(["cms-staging-flink-fw-telemetry-processor"])
    rc = flink_own_key_guard.main(["--stage", "staging", "--region", "us-west-2"], client=client)
    assert rc == 2


def test_other_stage_and_non_flink_apps_ignored():
    """Test 5: apps of another stage and non-Flink apps are silently ignored."""
    client = _FakeClient([
        ("cms-prod-flink-campaign-sync", "jars/cms-telemetry-processor-1.0.0.zip"),
        ("cms-staging-other-service", "some/other/key.zip"),
        ("some-unrelated-app", "jars/x.zip"),
    ])
    # None of the above match cms-staging-flink-*, so findings empty and exit 0
    findings, lines = flink_own_key_guard.evaluate(client, "staging")
    assert findings == []
    assert any("No apps matching" in ln for ln in lines)

    rc = flink_own_key_guard.main(["--stage", "staging", "--region", "us-west-2"], client=client)
    assert rc == 0


def test_missing_file_key_is_a_finding():
    """Test 6: missing FileKey in describe_application response → OWN-KEY finding."""
    client = _FakeClient([
        ("cms-staging-flink-fw-telemetry-processor", None),  # key absent
    ])
    findings, lines = flink_own_key_guard.evaluate(client, "staging")
    assert "cms-staging-flink-fw-telemetry-processor" in findings
    assert any("(missing)" in ln for ln in lines)

    rc = flink_own_key_guard.main(["--stage", "staging", "--region", "us-west-2"], client=client)
    assert rc == 1


# ---------------------------------------------------------------------------
# Test 7: Makefile dry-run — guard appears and before the first `aws ` line
# ---------------------------------------------------------------------------

def _dry_run(target: str, makefile: str | None = None) -> str:
    env = dict(os.environ)
    for k in ("AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_SESSION_TOKEN",
              "AWS_PROFILE", "AWS_DEFAULT_PROFILE"):
        env.pop(k, None)
    cmd = ["make", "-n", "--no-print-directory", "-C", _DEPLOYMENT_DIR, target] + _MAKE_FLAGS
    if makefile:
        cmd += ["-f", makefile]
    result = subprocess.run(cmd, capture_output=True, text=True, env=env)
    assert result.returncode == 0, (
        f"make -n {target} exited {result.returncode}:\n"
        f"stdout: {result.stdout[-1500:]}\nstderr: {result.stderr[-500:]}"
    )
    return result.stdout


def _guard_line_index(lines: list[str]) -> int:
    for i, ln in enumerate(lines):
        if "flink_own_key_guard.py" in ln:
            return i
    return -1


def _first_aws_line_index(lines: list[str]) -> int:
    for i, ln in enumerate(lines):
        if "aws " in ln:
            return i
    return -1


@pytest.mark.parametrize("target", ["configure-flink", "deploy-flink-fast"])
def test_guard_appears_before_first_aws_line(target):
    """Test 7: guard command appears in make -n output and before the first `aws ` line."""
    out = _dry_run(target)
    lines = out.splitlines()

    guard_idx = _guard_line_index(lines)
    assert guard_idx != -1, f"flink_own_key_guard.py not found in `make -n {target}` output"

    aws_idx = _first_aws_line_index(lines)
    assert aws_idx != -1, f"No `aws ` line found in `make -n {target}` output"

    # The guard is the target's first recipe line (Accept), not just before the first aws call (review g3a cycle 1).
    assert guard_idx == 0, f"guard is line {guard_idx} of `make -n {target}`, not the first"
    assert guard_idx < aws_idx, (
        f"guard line ({guard_idx}) is not before first aws line ({aws_idx}) "
        f"in `make -n {target}`"
    )


# ---------------------------------------------------------------------------
# Test 7 / G4: scratch Makefile with guard after the first `aws ` line
# (used for the G4 mutant check — this test asserts the mutant is caught)
# ---------------------------------------------------------------------------

def test_guard_after_aws_line_is_caught_as_mutant(tmp_path):
    """G4 mutant: guard moved to after the first aws line — the ordering test must fail."""
    import shutil

    src = os.path.join(_DEPLOYMENT_DIR, "Makefile")
    scratch = str(tmp_path / "Makefile")
    shutil.copy(src, scratch)

    # Read the scratch file, find the guard line in configure-flink, move it after the
    # first aws line in that target.
    with open(scratch) as f:
        content = f.read()

    guard_line = "\t@.venv/bin/python scripts/flink_own_key_guard.py --stage $(DEPLOYMENT_STAGE) --region $(AWS_REGION) --profile \"$(AWS_PROFILE)\"\n"
    # Remove the guard line from its current position
    assert content.count(guard_line) >= 1, "Guard line not found in Makefile"
    mutant = content.replace(guard_line, "", 1)  # remove first occurrence
    # Find the first aws line after configure-flink: header
    idx = mutant.find("configure-flink:")
    aws_pos = mutant.find("\t@aws ", idx)
    assert aws_pos != -1, "No aws line in configure-flink block"
    # Insert guard line after the aws line's newline
    nl = mutant.index("\n", aws_pos)
    mutant = mutant[: nl + 1] + guard_line + mutant[nl + 1 :]
    with open(scratch, "w") as f:
        f.write(mutant)

    out = _dry_run("configure-flink", makefile=scratch)
    lines = out.splitlines()
    guard_idx = _guard_line_index(lines)
    aws_idx = _first_aws_line_index(lines)
    # The mutant breaks the ordering invariant
    assert guard_idx > aws_idx, (
        "G4 mutant did not move guard after aws line — test is not catching the mutation"
    )


# ---------------------------------------------------------------------------
# Test 8: process guard is installed; a mutating call after main() raises ReadOnlyViolation
# ---------------------------------------------------------------------------

def test_readonly_guard_is_installed_by_main():
    """Test 8: main() installs the process guard; a mutating call after main() raises ReadOnlyViolation."""
    # Use a client that returns empty pages so main() exits cleanly.
    client = _FakeClient([])
    rc = flink_own_key_guard.main(["--stage", "staging", "--region", "us-west-2"], client=client)
    assert rc == 0

    # After main(), the process guard is active for the whole process.
    # Use DynamoDB put_item as a simple mutating probe (the guard fires before the stub
    # or the network, so the response shape doesn't matter).
    ddb = boto3.Session(region_name="us-west-2").client("dynamodb")
    with Stubber(ddb) as st:
        st.add_response("put_item", {}, {"TableName": "t", "Item": {"k": {"S": "v"}}})
        with pytest.raises(readonly_guard.ReadOnlyViolation):
            ddb.put_item(TableName="t", Item={"k": {"S": "v"}})



# ---------------------------------------------------------------------------
# Review g3a cycle 1: AWS errors that aren't ClientError, from either call, exit 2; an own-key app other than the
# processor is found
# ---------------------------------------------------------------------------

import botocore.exceptions as _bce  # noqa: E402


class _RaisingClient:
    def __init__(self, where, exc):
        self._where, self._exc = where, exc

    def list_applications(self, **kwargs):
        if self._where == "list":
            raise self._exc
        return {"ApplicationSummaries": [{"ApplicationName": "cms-staging-flink-trip-processor"}]}

    def describe_application(self, ApplicationName):
        if self._where == "describe":
            raise self._exc
        return _make_app_detail(ApplicationName, "jars/cms-telemetry-processor-1.0.0.zip")


@pytest.mark.parametrize("where", ["list", "describe"])
@pytest.mark.parametrize("exc", [
    _bce.NoCredentialsError(),
    _bce.EndpointConnectionError(endpoint_url="https://kinesisanalytics.us-west-2.amazonaws.com"),
    ClientError({"Error": {"Code": "AccessDeniedException", "Message": "no"}}, "ListApplications"),
])
def test_any_aws_error_exits_2(where, exc):
    rc = flink_own_key_guard.main(["--stage", "staging", "--region", "us-west-2"], client=_RaisingClient(where, exc))
    assert rc == 2


def test_own_key_on_another_app_is_found(capsys):
    client = _FakeClient([
        ("cms-staging-flink-fw-telemetry-processor", "jars/cms-telemetry-processor-1.0.0.zip"),
        ("cms-staging-flink-campaign-sync-processor", "campaign-sync/abc/cms-telemetry-processor-1.0.0.zip"),
        ("cms-staging-fwe-lake-writer", "fwe-lake-writer/x.zip"),
    ])
    rc = flink_own_key_guard.main(["--stage", "staging", "--region", "us-west-2"], client=client)
    out = capsys.readouterr().out
    assert rc == 1
    assert "cms-staging-flink-campaign-sync-processor" in out.split("BLOCKED")[1]
    assert "fwe-lake-writer" not in out


# ---------------------------------------------------------------------------
# --allow-app (security review g3d4a cycle 3 W1)
# ---------------------------------------------------------------------------

_PROC = "cms-staging-flink-fw-telemetry-processor"
_ARGS = ["--stage", "staging", "--region", "us-west-2", "--allow-app", _PROC]


def test_allowed_app_on_own_prefix_exits_0(capsys):
    client = _FakeClient([
        (_PROC, "fw-processor/abc/cms-telemetry-processor-1.0.0.zip"),
        ("cms-staging-flink-trip", "jars/x.zip"),
    ])
    assert flink_own_key_guard.main(_ARGS, client=client) == 0
    out = capsys.readouterr().out
    assert f"{_PROC} FileKey=fw-processor/abc/cms-telemetry-processor-1.0.0.zip ALLOWED-OWN-KEY" in out


def test_allowed_app_on_jars_exits_0(capsys):
    client = _FakeClient([(_PROC, "jars/x.zip")])
    assert flink_own_key_guard.main(_ARGS, client=client) == 0
    assert f"{_PROC} FileKey=jars/x.zip ok" in capsys.readouterr().out


@pytest.mark.parametrize("key", ["other/abc/x.zip", "fw-processorX/x.zip", "xfw-processor/x.zip", None])
def test_allowed_app_outside_its_prefix_exits_1(capsys, key):
    """MUTANT: prefix check removed (any key allowed) -> 0, caught."""
    client = _FakeClient([(_PROC, key)])
    assert flink_own_key_guard.main(_ARGS, client=client) == 1
    out = capsys.readouterr().out
    assert f"{_PROC} FileKey=" in out and "OWN-KEY" in out and "BLOCKED" in out


@pytest.mark.parametrize("name", [
    "cms-prod-flink-fw-telemetry-processor",       # another stage (MUTANT: stage check removed -> caught)
    "cms-staging-flink-trip-detection",            # suffix not in the table
    "cms-staging-flink-",                          # empty suffix
    "fw-telemetry-processor",                      # bare suffix
    "cms-staging-flink-fw-telemetry-processor-x",  # near miss
])
def test_allow_app_outside_table_exits_2(capsys, name):
    client = _FakeClient([(_PROC, "jars/x.zip")])
    argv = ["--stage", "staging", "--region", "us-west-2", "--allow-app", name]
    assert flink_own_key_guard.main(argv, client=client) == 2
    assert "--allow-app" in capsys.readouterr().err


def test_allow_app_other_stage_is_refused_even_when_app_is_listed(capsys):
    """Stage check: with --stage prod, a staging name is refused (and vice versa) before any app is read."""
    client = _FakeClient([("cms-prod-flink-fw-telemetry-processor", "fw-processor/a/x.zip")])
    argv = ["--stage", "prod", "--region", "us-west-2", "--allow-app", _PROC]
    assert flink_own_key_guard.main(argv, client=client) == 2


def test_allow_app_does_not_exempt_other_apps(capsys):
    client = _FakeClient([
        (_PROC, "fw-processor/abc/x.zip"),
        ("cms-staging-flink-trip", "fw-processor/abc/x.zip"),
    ])
    assert flink_own_key_guard.main(_ARGS, client=client) == 1
    out = capsys.readouterr().out
    assert "BLOCKED: 1 app(s) running outside jars/: cms-staging-flink-trip." in out
    assert f"{_PROC} FileKey=fw-processor/abc/x.zip ALLOWED-OWN-KEY" in out


def test_without_allow_app_processor_on_own_key_exits_1(capsys):
    client = _FakeClient([(_PROC, "fw-processor/abc/x.zip")])
    assert flink_own_key_guard.main(_ARGS[:4], client=client) == 1


# ---------------------------------------------------------------------------
# OEM app own key (review g3d4b cycle 1 W1): oem-telemetry-processor -> oem-processor/. Prefixes don't cross.
# ---------------------------------------------------------------------------

_OEM = "cms-staging-flink-oem-telemetry-processor"
_BOTH = _ARGS + ["--allow-app", _OEM]


def test_oem_entry_in_table():
    assert flink_own_key_guard.OWN_KEY_PREFIXES == {
        "fw-telemetry-processor": "fw-processor/",
        "oem-telemetry-processor": "oem-processor/",
        "trip-processor": "trip-processor/",
    }


def test_both_apps_on_own_prefixes_exit_0(capsys):
    client = _FakeClient([
        (_PROC, "fw-processor/abc/x.zip"),
        (_OEM, "oem-processor/abc/x.zip"),
        ("cms-staging-flink-trip", "jars/x.zip"),
    ])
    assert flink_own_key_guard.main(_BOTH, client=client) == 0
    out = capsys.readouterr().out
    assert f"{_OEM} FileKey=oem-processor/abc/x.zip ALLOWED-OWN-KEY" in out


@pytest.mark.parametrize("state,blocked", [
    ([(_PROC, "jars/x.zip"), (_OEM, "fw-processor/abc/x.zip")], _OEM),    # OEM on the processor's prefix
    ([(_PROC, "oem-processor/abc/x.zip"), (_OEM, "jars/x.zip")], _PROC),  # processor on the OEM prefix
    ([(_PROC, "jars/x.zip"), (_OEM, "oem-processorX/x.zip")], _OEM),      # near miss
])
def test_prefixes_do_not_cross(capsys, state, blocked):
    """MUTANT: allowed check uses any table prefix instead of the app's own -> 0, caught."""
    assert flink_own_key_guard.main(_BOTH, client=_FakeClient(state)) == 1
    assert f"BLOCKED: 1 app(s) running outside jars/: {blocked}." in capsys.readouterr().out


def test_oem_on_own_prefix_without_its_allow_app_exits_1(capsys):
    """Only the processor allowed: the OEM app on oem-processor/ is still a finding."""
    client = _FakeClient([(_PROC, "fw-processor/abc/x.zip"), (_OEM, "oem-processor/abc/x.zip")])
    assert flink_own_key_guard.main(_ARGS, client=client) == 1
    assert f"BLOCKED: 1 app(s) running outside jars/: {_OEM}." in capsys.readouterr().out


def test_oem_allow_app_other_stage_exits_2(capsys):
    argv = ["--stage", "staging", "--region", "us-west-2", "--allow-app", "cms-prod-flink-oem-telemetry-processor"]
    assert flink_own_key_guard.main(argv, client=_FakeClient([(_OEM, "jars/x.zip")])) == 2


# ---------------------------------------------------------------------------
# Trip app own key (review g3d4b cycle 3 W2, user option b): trip-processor -> trip-processor/. TripProcessor runs
# the same shared JAR. Prefixes don't cross with fw-processor/ or oem-processor/.
# MUTANT: trip prefix -> "fw-processor/" in OWN_KEY_PREFIXES -> test_trip_prefixes_do_not_cross and
# test_all_three_on_own_prefixes_exit_0 fail.
# ---------------------------------------------------------------------------

_TRIP = "cms-staging-flink-trip-processor"
_ALL3 = _BOTH + ["--allow-app", _TRIP]


def test_trip_prefixes_are_disjoint():
    """No table prefix is a prefix of another (exact-prefix match with the slash)."""
    prefixes = list(flink_own_key_guard.OWN_KEY_PREFIXES.values())
    assert all(p.endswith("/") for p in prefixes)
    for a in prefixes:
        for b in prefixes:
            if a != b:
                assert not b.startswith(a), (a, b)


def test_all_three_on_own_prefixes_exit_0(capsys):
    client = _FakeClient([
        (_PROC, "fw-processor/abc/x.zip"),
        (_OEM, "oem-processor/abc/x.zip"),
        (_TRIP, "trip-processor/abc/x.zip"),
        ("cms-staging-flink-trip-detection", "jars/x.zip"),
    ])
    assert flink_own_key_guard.main(_ALL3, client=client) == 0
    out = capsys.readouterr().out
    assert f"{_TRIP} FileKey=trip-processor/abc/x.zip ALLOWED-OWN-KEY" in out
    assert out.count("ALLOWED-OWN-KEY") == 3


@pytest.mark.parametrize("state,blocked", [
    ([(_PROC, "jars/x.zip"), (_TRIP, "fw-processor/abc/x.zip")], _TRIP),     # trip on the processor's prefix
    ([(_PROC, "jars/x.zip"), (_TRIP, "oem-processor/abc/x.zip")], _TRIP),    # trip on the OEM prefix
    ([(_PROC, "trip-processor/abc/x.zip"), (_TRIP, "jars/x.zip")], _PROC),   # processor on the trip prefix
    ([(_OEM, "trip-processor/abc/x.zip"), (_TRIP, "jars/x.zip")], _OEM),     # OEM on the trip prefix
    ([(_PROC, "jars/x.zip"), (_TRIP, "trip-processorX/x.zip")], _TRIP),      # near miss
    ([(_PROC, "jars/x.zip"), (_TRIP, "xtrip-processor/x.zip")], _TRIP),      # near miss
])
def test_trip_prefixes_do_not_cross(capsys, state, blocked):
    assert flink_own_key_guard.main(_ALL3, client=_FakeClient(state)) == 1
    assert f"BLOCKED: 1 app(s) running outside jars/: {blocked}." in capsys.readouterr().out


def test_trip_on_own_prefix_without_its_allow_app_exits_1(capsys):
    """Only the processor and OEM allowed: the trip app on trip-processor/ is still a finding."""
    client = _FakeClient([(_PROC, "fw-processor/abc/x.zip"), (_TRIP, "trip-processor/abc/x.zip")])
    assert flink_own_key_guard.main(_BOTH, client=client) == 1
    assert f"BLOCKED: 1 app(s) running outside jars/: {_TRIP}." in capsys.readouterr().out


def test_trip_allow_app_other_stage_exits_2(capsys):
    argv = ["--stage", "staging", "--region", "us-west-2", "--allow-app", "cms-prod-flink-trip-processor"]
    assert flink_own_key_guard.main(argv, client=_FakeClient([(_TRIP, "jars/x.zip")])) == 2
