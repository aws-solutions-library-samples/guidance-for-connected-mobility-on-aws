# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for vss_units_preflight.py (VSS 6.1 D7 step 4; review g3d4b cycle 2 C1, W4; cycle 3 W1, W2, S4).

Real botocore clients with a Stubber; no AWS calls are made.

Mutants (all caught, see the hand-backs for 3D.4b-3 A and 3D.4b-4 A):
  - revision compare dropped (``t_rev < latest`` -> ``False``): test_old_revision_task_is_refused_and_named fails.
  - FileKey compare dropped (``file_key == want_key`` -> ``True``): test_wrong_file_key_is_refused fails.
  - OEM no-expectation check dropped (check_oem_stopped returns no finding): test_oem_running_without_expectation...
  - trip key compare dropped (trip app ok on any key): test_trip_app_wrong_key_is_refused fails.
  - DescribeTasks ``failures`` check removed (M3): test_describe_tasks_partial_with_failures_exits_2 fails.
  - missing-detail check removed (M5): test_describe_tasks_task_missing_without_failures_exits_2 fails.
  - family-mismatch / unparseable branch removed (M6): test_task_of_other_family_or_unparseable_is_refused fails.
"""
from __future__ import annotations

import os
import sys

import boto3
import pytest
from botocore.exceptions import ClientError
from botocore.stub import Stubber

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import readonly_guard  # noqa: E402
import vss_units_preflight  # noqa: E402

_STAGE = "vsstest"
_FW = f"cms-{_STAGE}-flink-fw-telemetry-processor"
_OEM = f"cms-{_STAGE}-flink-oem-telemetry-processor"
_FW_KEY = "fw-processor/abc1234/cms-telemetry-processor-1.0.0.zip"
_OEM_KEY = "oem-processor/abc1234/cms-telemetry-processor-1.0.0.zip"
_TRIP = f"cms-{_STAGE}-flink-trip-processor"
_TRIP_KEY = "trip-processor/abc1234/cms-telemetry-processor-1.0.0.zip"
_SHARED_KEY = "jars/cms-telemetry-processor-1.0.0.zip"
_CLUSTER = f"cms-{_STAGE}-simulation"
_FAMILY = f"cms-{_STAGE}-sim-worker"
_TD_BASE = f"arn:aws:ecs:us-west-2:acct:task-definition/{_FAMILY}"
_TASK_BASE = f"arn:aws:ecs:us-west-2:acct:task/{_CLUSTER}/"
_ARGV = ["--stage", _STAGE, "--region", "us-west-2", "--expect-own-key", f"fw-telemetry-processor={_FW_KEY}",
         "--expect-own-key", f"trip-processor={_TRIP_KEY}"]
_ARGV_BOTH = _ARGV + ["--expect-own-key", f"oem-telemetry-processor={_OEM_KEY}"]
# Option (a), the usual no-OEM-expectation state: fw and trip RUNNING on their keys, the OEM app stopped (READY).
_TRIP_OK = (_TRIP, "RUNNING", _TRIP_KEY)
_OEM_STOPPED = (_OEM, "READY", _SHARED_KEY)
_OK_A = [(_FW, "RUNNING", _FW_KEY), _TRIP_OK, _OEM_STOPPED]


@pytest.fixture(autouse=True)
def _reset_process_guard():
    yield
    readonly_guard._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None


def _client(service: str):
    return boto3.client(
        service, region_name="us-west-2",
        aws_access_key_id="testing", aws_secret_access_key="testing", aws_session_token="testing",
    )


def _app(name: str, status: str, key: str | None) -> dict:
    code = {"CodeContentType": "ZIPFILE"}
    if key is not None:
        code["CodeContentDescription"] = {
            "S3ApplicationCodeLocationDescription": {"BucketARN": "arn:aws:s3:::bucket", "FileKey": key}
        }
    return {"ApplicationDetail": {
        "ApplicationARN": f"arn:aws:kinesisanalytics:us-west-2:acct:application/{name}",
        "ApplicationName": name,
        "RuntimeEnvironment": "FLINK-1_18",
        "ApplicationStatus": status,
        "ApplicationVersionId": 3,
        "ApplicationConfigurationDescription": {"ApplicationCodeConfigurationDescription": code},
    }}


def _stub_kda(apps: list[tuple[str, str, str | None]]):
    client = _client("kinesisanalyticsv2")
    stub = Stubber(client)
    for name, status, key in apps:
        stub.add_response("describe_application", _app(name, status, key), {"ApplicationName": name})
    stub.activate()
    return client, stub


def _stub_ecs(latest: int, pages: list[list[tuple[str, int]]]):
    """*pages*: ListTasks pages of (task id, revision). DescribeTasks once per page (pages are < 100)."""
    client = _client("ecs")
    stub = Stubber(client)
    stub.add_response(
        "describe_task_definition",
        {"taskDefinition": {"taskDefinitionArn": f"{_TD_BASE}:{latest}", "family": _FAMILY, "revision": latest}},
        {"taskDefinition": _FAMILY},
    )
    base = {"cluster": _CLUSTER, "family": _FAMILY, "desiredStatus": "RUNNING"}
    for i, page in enumerate(pages):
        resp = {"taskArns": [_TASK_BASE + t for t, _ in page]}
        if i < len(pages) - 1:
            resp["nextToken"] = f"tok{i + 1}"
        params = dict(base) if i == 0 else {**base, "nextToken": f"tok{i}"}
        stub.add_response("list_tasks", resp, params)
    all_tasks = [t for page in pages for t in page]
    if all_tasks:
        stub.add_response(
            "describe_tasks",
            {"tasks": [{"taskArn": _TASK_BASE + t, "taskDefinitionArn": f"{_TD_BASE}:{rev}", "lastStatus": "RUNNING"}
                       for t, rev in all_tasks], "failures": []},
            {"cluster": _CLUSTER, "tasks": [_TASK_BASE + t for t, _ in all_tasks]},
        )
    stub.activate()
    return client, stub


def _run(argv, kda, ecs, capsys):
    rc = vss_units_preflight.main(argv, kda_client=kda, ecs_client=ecs)
    cap = capsys.readouterr()
    return rc, cap.out + cap.err


def test_pass_both_apps_running_on_expected_keys_and_tasks_current(capsys):
    kda, ks = _stub_kda([(_FW, "RUNNING", _FW_KEY), _TRIP_OK, (_OEM, "RUNNING", _OEM_KEY)])
    ecs, es = _stub_ecs(7, [[("t1", 7)], [("t2", 7)]])
    rc, out = _run(_ARGV_BOTH, kda, ecs, capsys)
    assert rc == 0, out
    assert "Preflight passed" in out
    ks.assert_no_pending_responses()
    es.assert_no_pending_responses()


def test_list_tasks_pagination_finds_old_task_on_second_page(capsys):
    """The old task is only on page 2: without following nextToken it would pass."""
    kda, _ = _stub_kda(_OK_A)
    ecs, es = _stub_ecs(7, [[("t1", 7)], [("t2", 7), ("old9", 6)]])
    rc, out = _run(_ARGV, kda, ecs, capsys)
    assert rc == 1, out
    assert _TASK_BASE + "old9" in out
    es.assert_no_pending_responses()


def test_old_revision_task_is_refused_and_named(capsys):
    kda, _ = _stub_kda(_OK_A)
    ecs, _ = _stub_ecs(7, [[("cur1", 7), ("oldA", 5), ("oldB", 6)]])
    rc, out = _run(_ARGV, kda, ecs, capsys)
    assert rc == 1, out
    assert "REFUSED (b): 2 simulator task(s)" in out
    assert _TASK_BASE + "oldA" in out and _TASK_BASE + "oldB" in out
    assert _TASK_BASE + "cur1" not in out.split("REFUSED (b)")[1]


def test_no_running_tasks_passes(capsys):
    kda, _ = _stub_kda(_OK_A)
    ecs, _ = _stub_ecs(7, [[]])
    rc, out = _run(_ARGV, kda, ecs, capsys)
    assert rc == 0, out


@pytest.mark.parametrize("status", ["READY", "STARTING", "UPDATING"])
def test_app_not_running_is_refused(capsys, status):
    kda, _ = _stub_kda([(_FW, status, _FW_KEY), _TRIP_OK, _OEM_STOPPED])
    ecs, _ = _stub_ecs(7, [[]])
    rc, out = _run(_ARGV, kda, ecs, capsys)
    assert rc == 1, out
    assert f"REFUSED (a): not RUNNING on the expected FileKey: {_FW}" in out


@pytest.mark.parametrize("key", [
    "jars/cms-telemetry-processor-1.0.0.zip",
    "fw-processor/other99/cms-telemetry-processor-1.0.0.zip",
    None,
])
def test_wrong_file_key_is_refused(capsys, key):
    kda, _ = _stub_kda([(_FW, "RUNNING", key), _TRIP_OK, _OEM_STOPPED])
    ecs, _ = _stub_ecs(7, [[]])
    rc, out = _run(_ARGV, kda, ecs, capsys)
    assert rc == 1, out
    assert "REFUSED (a)" in out and _FW in out


def test_oem_app_wrong_key_refused_when_named(capsys):
    """W4: OEM1 under option (b) — the OEM app still on jars/ refuses."""
    kda, _ = _stub_kda([(_FW, "RUNNING", _FW_KEY), _TRIP_OK, (_OEM, "RUNNING", _SHARED_KEY)])
    ecs, _ = _stub_ecs(7, [[]])
    rc, out = _run(_ARGV_BOTH, kda, ecs, capsys)
    assert rc == 1, out
    assert f"REFUSED (a): not RUNNING on the expected FileKey: {_OEM}" in out


def test_aws_error_exits_2(capsys):
    kda = _client("kinesisanalyticsv2")
    ks = Stubber(kda)
    ks.add_client_error("describe_application", "ResourceNotFoundException", "no such app")
    ks.activate()
    ecs, _ = _stub_ecs(7, [[]])
    rc, out = _run(_ARGV, kda, ecs, capsys)
    assert rc == 2, out
    assert "ClientError" in out


def test_ecs_error_exits_2(capsys):
    kda, _ = _stub_kda(_OK_A)
    ecs = _client("ecs")
    es = Stubber(ecs)
    es.add_client_error("describe_task_definition", "ClientException", "Unable to describe task definition.")
    es.activate()
    rc, out = _run(_ARGV, kda, ecs, capsys)
    assert rc == 2, out


def test_describe_tasks_failure_exits_2(capsys):
    kda, _ = _stub_kda(_OK_A)
    ecs = _client("ecs")
    es = Stubber(ecs)
    es.add_response("describe_task_definition",
                    {"taskDefinition": {"taskDefinitionArn": f"{_TD_BASE}:7", "family": _FAMILY, "revision": 7}})
    es.add_response("list_tasks", {"taskArns": [_TASK_BASE + "t1"]})
    es.add_response("describe_tasks", {"tasks": [], "failures": [{"arn": _TASK_BASE + "t1", "reason": "MISSING"}]})
    es.activate()
    rc, out = _run(_ARGV, kda, ecs, capsys)
    assert rc == 2, out


def test_write_call_is_refused_by_readonly_guard(capsys):
    """A mutating call made during the checks is refused before it is sent, and main exits 2."""
    ecs, _ = _stub_ecs(7, [[]])
    kda = _client("kinesisanalyticsv2")
    Stubber(kda).activate()

    class _WritingKda:
        def describe_application(self, **_kw):
            return kda.stop_application(ApplicationName=_FW)

    rc, out = _run(_ARGV, _WritingKda(), ecs, capsys)
    assert rc == 2, out
    assert "ReadOnlyViolation" in out and "StopApplication" in out
    with pytest.raises(readonly_guard.ReadOnlyViolation):
        ecs.stop_task(cluster=_CLUSTER, task="t1")


@pytest.mark.parametrize("bad", [
    [],
    ["--expect-own-key", f"fw-telemetry-processor={_FW_KEY}"],                      # trip missing
    ["--expect-own-key", f"trip-processor={_TRIP_KEY}"],                            # fw missing
    ["--expect-own-key", f"fw-telemetry-processor={_FW_KEY}", "--expect-own-key", "trip-processor="],
    ["--expect-own-key", f"fw-telemetry-processor={_FW_KEY}", "--expect-own-key", f"trip-detection={_TRIP_KEY}"],
    ["--expect-own-key", "fw-telemetry-processor"],
    ["--expect-own-key", "fw-telemetry-processor="],
    ["--expect-own-key", "maintenance=jars/x.zip"],
    ["--expect-own-key", f"oem-telemetry-processor={_OEM_KEY}"],
    ["--expect-own-key", f"fw-telemetry-processor={_FW_KEY}", "--expect-own-key", f"fw-telemetry-processor={_FW_KEY}"],
])
def test_bad_expectations_exit_2_before_any_call(capsys, bad):
    kda = _client("kinesisanalyticsv2")
    Stubber(kda).activate()  # no responses: any call would raise
    ecs = _client("ecs")
    Stubber(ecs).activate()
    rc, out = _run(["--stage", _STAGE, "--region", "us-west-2"] + bad, kda, ecs, capsys)
    assert rc == 2, out
    assert "ERROR" in out


def test_targets_are_the_names_the_simulation_stack_gives():
    """The cluster and family names match simulation_stack.py (C1: those are what simulation_lambda runs)."""
    src = open(os.path.join(os.path.dirname(__file__), "..", "..", "stacks", "simulation_stack.py")).read()
    assert 'cluster_name=f"{prefix}-simulation"' in src
    assert 'family=f"{prefix}-sim-worker"' in src
    assert 'prefix = f"cms-{stage}"' in src


# ---------------------------------------------------------------------------
# Cycle 3 W1: the OEM app is always described. Without an OEM expectation it must be stopped (READY).
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("status", ["RUNNING", "STARTING", "UPDATING", "STOPPING"])
def test_oem_running_without_expectation_is_refused_and_named(capsys, status):
    """MUTANT: the no-expectation check dropped -> 0 -> caught."""
    kda, ks = _stub_kda([(_FW, "RUNNING", _FW_KEY), _TRIP_OK, (_OEM, status, _SHARED_KEY)])
    ecs, _ = _stub_ecs(7, [[]])
    rc, out = _run(_ARGV, kda, ecs, capsys)
    assert rc == 1, out
    assert "REFUSED (a'): OEM app not stopped" in out
    assert f"{_OEM} (status={status})" in out
    ks.assert_no_pending_responses()


def test_oem_ready_without_expectation_passes(capsys):
    kda, ks = _stub_kda(_OK_A)
    ecs, _ = _stub_ecs(7, [[]])
    rc, out = _run(_ARGV, kda, ecs, capsys)
    assert rc == 0, out
    assert f"{_OEM} status=READY expected=READY" in out and "Preflight passed" in out
    ks.assert_no_pending_responses()  # the OEM app was described


def test_oem_ready_with_expectation_is_refused(capsys):
    """With an OEM expectation (option b) the OEM app must be RUNNING on it; READY is a finding."""
    kda, _ = _stub_kda([(_FW, "RUNNING", _FW_KEY), _TRIP_OK, (_OEM, "READY", _OEM_KEY)])
    ecs, _ = _stub_ecs(7, [[]])
    rc, out = _run(_ARGV_BOTH, kda, ecs, capsys)
    assert rc == 1, out
    assert f"REFUSED (a): not RUNNING on the expected FileKey: {_OEM}" in out
    assert "REFUSED (a')" not in out


def test_oem_missing_app_exits_2(capsys):
    """A missing OEM app is an AWS error: fail closed."""
    kda = _client("kinesisanalyticsv2")
    ks = Stubber(kda)
    ks.add_response("describe_application", _app(_FW, "RUNNING", _FW_KEY), {"ApplicationName": _FW})
    ks.add_response("describe_application", _app(_TRIP, "RUNNING", _TRIP_KEY), {"ApplicationName": _TRIP})
    ks.add_client_error("describe_application", "ResourceNotFoundException", "no such app",
                        expected_params={"ApplicationName": _OEM})
    ks.activate()
    ecs, _ = _stub_ecs(7, [[]])
    rc, out = _run(_ARGV, kda, ecs, capsys)
    assert rc == 2, out


# ---------------------------------------------------------------------------
# Cycle 3 W2 (user option b): TripProcessor on its own key, required.
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key", [
    _SHARED_KEY,
    "trip-processor/other99/cms-telemetry-processor-1.0.0.zip",
    _FW_KEY,
    None,
])
def test_trip_app_wrong_key_is_refused(capsys, key):
    """MUTANT: trip key compare dropped -> 0 -> caught."""
    kda, _ = _stub_kda([(_FW, "RUNNING", _FW_KEY), (_TRIP, "RUNNING", key), _OEM_STOPPED])
    ecs, _ = _stub_ecs(7, [[]])
    rc, out = _run(_ARGV, kda, ecs, capsys)
    assert rc == 1, out
    assert f"REFUSED (a): not RUNNING on the expected FileKey: {_TRIP}" in out


@pytest.mark.parametrize("status", ["READY", "STARTING", "UPDATING"])
def test_trip_app_not_running_is_refused(capsys, status):
    kda, _ = _stub_kda([(_FW, "RUNNING", _FW_KEY), (_TRIP, status, _TRIP_KEY), _OEM_STOPPED])
    ecs, _ = _stub_ecs(7, [[]])
    rc, out = _run(_ARGV, kda, ecs, capsys)
    assert rc == 1, out
    assert f"REFUSED (a): not RUNNING on the expected FileKey: {_TRIP}" in out


def test_trip_on_shared_key_passes_when_expected(capsys):
    """If the trip move is skipped, the operator passes the shared key and the trip app on jars/ passes."""
    argv = _ARGV[:-1] + [f"trip-processor={_SHARED_KEY}"]
    kda, _ = _stub_kda([(_FW, "RUNNING", _FW_KEY), (_TRIP, "RUNNING", _SHARED_KEY), _OEM_STOPPED])
    ecs, _ = _stub_ecs(7, [[]])
    rc, out = _run(argv, kda, ecs, capsys)
    assert rc == 0, out


def test_trip_is_in_own_key_table():
    assert vss_units_preflight.parse_expectations(_STAGE, _ARGV[5::2]) == {_FW: _FW_KEY, _TRIP: _TRIP_KEY}


def test_missing_trip_expectation_exits_2(capsys):
    """Review g3d4b cycle 4 S1: a direct call without the trip expectation fails closed. Mutant A3 (trip dropped from
    _REQUIRED_APPS) -> exit 0 -> caught."""
    argv = _ARGV[:6]  # --stage, --region, the processor's expectation only
    assert not any(a.startswith("trip-processor=") for a in argv)
    kda, _ = _stub_kda([(_FW, "RUNNING", _FW_KEY), _OEM_STOPPED])
    ecs, _ = _stub_ecs(7, [[]])
    rc, out = _run(argv, kda, ecs, capsys)
    assert rc == 2, out
    assert "trip-processor" in out


# ---------------------------------------------------------------------------
# Cycle 3 S4: each DescribeTasks defense is tested on its own.
# ---------------------------------------------------------------------------

def _stub_ecs_raw(task_ids: list[str], describe_resp: dict, latest: int = 7):
    client = _client("ecs")
    stub = Stubber(client)
    stub.add_response(
        "describe_task_definition",
        {"taskDefinition": {"taskDefinitionArn": f"{_TD_BASE}:{latest}", "family": _FAMILY, "revision": latest}},
        {"taskDefinition": _FAMILY},
    )
    stub.add_response("list_tasks", {"taskArns": [_TASK_BASE + t for t in task_ids]},
                      {"cluster": _CLUSTER, "family": _FAMILY, "desiredStatus": "RUNNING"})
    stub.add_response("describe_tasks", describe_resp,
                      {"cluster": _CLUSTER, "tasks": [_TASK_BASE + t for t in task_ids]})
    stub.activate()
    return client, stub


def _task(tid: str, td_arn: str) -> dict:
    return {"taskArn": _TASK_BASE + tid, "taskDefinitionArn": td_arn, "lastStatus": "RUNNING"}


def test_describe_tasks_partial_with_failures_exits_2(capsys):
    """MUTANT M3 (failures check removed): the missing-detail error fires instead, message differs -> caught."""
    kda, _ = _stub_kda(_OK_A)
    ecs, es = _stub_ecs_raw(["t1", "t2"], {
        "tasks": [_task("t1", f"{_TD_BASE}:7")],
        "failures": [{"arn": _TASK_BASE + "t2", "reason": "MISSING"}],
    })
    rc, out = _run(_ARGV, kda, ecs, capsys)
    assert rc == 2, out
    assert "DescribeTasks failures" in out and _TASK_BASE + "t2" in out
    es.assert_no_pending_responses()


def test_describe_tasks_task_missing_without_failures_exits_2(capsys):
    """MUTANT M5 (missing-detail check removed): exit 0 -> caught."""
    kda, _ = _stub_kda(_OK_A)
    ecs, _ = _stub_ecs_raw(["t1", "t2"], {"tasks": [_task("t1", f"{_TD_BASE}:7")], "failures": []})
    rc, out = _run(_ARGV, kda, ecs, capsys)
    assert rc == 2, out
    assert "DescribeTasks returned no detail for" in out and _TASK_BASE + "t2" in out


@pytest.mark.parametrize("td_arn", [
    f"arn:aws:ecs:us-west-2:acct:task-definition/cms-{_STAGE}-fwe-simulator:9",   # another family, newer revision
    f"arn:aws:ecs:us-west-2:acct:task-definition/{_FAMILY}x:9",                  # near-miss family
    f"arn:aws:ecs:us-west-2:acct:task-definition/{_FAMILY}:abc",                 # unparseable revision
    "garbage",                                                                    # unparseable ARN
    "",                                                                           # missing
])
def test_task_of_other_family_or_unparseable_is_refused(capsys, td_arn):
    """MUTANT M6 (family-mismatch / unparseable branch removed): exit 0 or a TypeError (2) -> caught."""
    kda, _ = _stub_kda(_OK_A)
    ecs, _ = _stub_ecs_raw(["cur", "odd"], {
        "tasks": [_task("cur", f"{_TD_BASE}:7"), _task("odd", td_arn)], "failures": [],
    })
    rc, out = _run(_ARGV, kda, ecs, capsys)
    assert rc == 1, out
    assert "REFUSED (b): 1 simulator task(s)" in out
    assert _TASK_BASE + "odd" in out.split("REFUSED (b)")[1]
    assert _TASK_BASE + "cur" not in out.split("REFUSED (b)")[1]
