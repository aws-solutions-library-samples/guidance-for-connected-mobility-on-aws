# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for vss_seed_guard.py.

Spec: .kiro/specs/2026-12-07-vss-6-1-signal-alignment spec D5 / D7 step 3; review g3c1 cycle 1 Warning 3.

The DynamoDB client is a real botocore client wrapped in ``botocore.stub.Stubber``; no AWS call leaves the
process. Old paths come from ``load_renames()``, never literals.
"""
from __future__ import annotations

import os
import subprocess
import sys

import boto3
import pytest
from botocore.stub import Stubber

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), "..")))

import readonly_guard  # noqa: E402
import vss_seed_guard  # noqa: E402
from _lib import vss_paths  # noqa: E402

_HERE = os.path.dirname(os.path.abspath(__file__))
_DEPLOYMENT_DIR = os.path.abspath(os.path.join(_HERE, "../.."))
_TABLE = "cms-staging-signal-catalog"
_ARGS = ["--stage", "staging", "--region", "us-west-2"]

_RENAMES = vss_paths.load_renames()
_OLD = sorted(_RENAMES)[0]
_NEW = _RENAMES[_OLD]


@pytest.fixture(autouse=True)
def _reset_process_guard():
    yield
    readonly_guard._uninstall_process_guard_for_tests()
    boto3.DEFAULT_SESSION = None


def _real_client():
    return boto3.Session(
        region_name="us-west-2", aws_access_key_id="x", aws_secret_access_key="x"
    ).client("dynamodb")


class _Session:
    """Hands main() a pre-built client; records whether the read-only guard was on at client creation."""

    def __init__(self, client):
        self._client = client
        self.guard_on_at_client = None

    def client(self, service, **_kwargs):
        assert service == "dynamodb"
        self.guard_on_at_client = readonly_guard.process_guard_installed()
        return self._client


def _page(paths, last_key=None):
    resp = {"Items": [{"vss_path": {"S": p}} for p in paths]}
    if last_key:
        resp["LastEvaluatedKey"] = last_key
    return resp


def _run(pages=None, error=None):
    """Run main() against a stubbed scan. *pages*: list of (paths, last_key); *error*: a ClientError code."""
    client = _real_client()
    stub = Stubber(client)
    if error:
        stub.add_client_error("scan", service_error_code=error, http_status_code=400)
    else:
        start = None
        for paths, last_key in pages:
            expected = {"TableName": _TABLE, "ProjectionExpression": "vss_path"}
            if start:
                expected["ExclusiveStartKey"] = start
            stub.add_response("scan", _page(paths, last_key), expected)
            start = last_key
    with stub:
        rc = vss_seed_guard.main(_ARGS, session=_Session(client))
        stub.assert_no_pending_responses()
    return rc


_KEY = {"signal_id": {"S": "sig-1"}}


def test_old_path_present_exits_1(capsys):
    assert _run([([_NEW, _OLD], None)]) == 1
    out = capsys.readouterr().out
    assert _OLD in out and "vss_rename.py --apply" in out


def test_old_path_only_on_second_page_exits_1():
    assert _run([([_NEW], _KEY), ([_OLD], None)]) == 1


def test_empty_table_exits_0():
    assert _run([([], None)]) == 0


def test_new_paths_only_exits_0():
    assert _run([(sorted(_RENAMES.values())[:10], None)]) == 0


def test_resource_not_found_exits_0(capsys):
    assert _run(error="ResourceNotFoundException") == 0
    assert "does not exist" in capsys.readouterr().out


def test_access_denied_exits_2():
    assert _run(error="AccessDeniedException") == 2


def test_examples_capped_at_five(capsys):
    olds = sorted(_RENAMES)[:8]
    assert _run([(olds, None)]) == 1
    out = capsys.readouterr().out
    assert "8 row(s)" in out
    assert sum(1 for p in olds if f"  {p}\n" in out) == 5


def test_guard_installed_before_client():
    """The guard is on before main() asks for a client, and a write through that client raises."""
    client = _real_client()

    class _WritingSession(_Session):
        def client(self, service, **kwargs):
            c = super().client(service, **kwargs)
            c.put_item(TableName=_TABLE, Item={"vss_path": {"S": _NEW}})  # must be refused
            return c

    session = _WritingSession(client)
    with Stubber(client):  # no responses queued: an unguarded put_item would fail differently
        rc = vss_seed_guard.main(_ARGS, session=session)
    assert session.guard_on_at_client is True
    assert rc == 2
    with pytest.raises(readonly_guard.ReadOnlyViolation):
        client.put_item(TableName=_TABLE, Item={"vss_path": {"S": _NEW}})


# ---------------------------------------------------------------------------
# Makefile wiring
# ---------------------------------------------------------------------------

_TARGETS = {
    "data-processing": "seed_signal_catalog.py",
    "seed-signal-catalog": "seed_signal_catalog.py",
    "seed-fleetwise-templates": "seed_decoder_and_campaign.py",
    "seed-decoder-rows": "seed_meridian_decoder_manifests.py",
}
_EXTRA_SEEDS = {"seed-fleetwise-templates": ["seed_diag_fault_signals.py", "seed_edge_interface_signals.py"]}


def _dry_run(target):
    result = subprocess.run(
        ["make", "-n", "--no-print-directory", "-C", _DEPLOYMENT_DIR, target,
         "DEPLOYMENT_STAGE=staging", "AWS_REGION=us-west-2", "AWS_PROFILE=x"],
        capture_output=True, text=True, timeout=60,
    )
    assert result.returncode == 0, f"make -n {target} exited {result.returncode}:\n{result.stderr}"
    return result.stdout.splitlines()


@pytest.mark.parametrize("target", sorted(_TARGETS))
def test_guard_is_first_and_precedes_every_seed(target):
    lines = _dry_run(target)
    assert "vss_seed_guard.py --stage staging --region us-west-2" in lines[0], (
        f"guard is not the first line of `make -n {target}`: {lines[0]!r}"
    )
    for seed in [_TARGETS[target]] + _EXTRA_SEEDS.get(target, []):
        seed_idx = next((i for i, ln in enumerate(lines) if seed in ln and "vss_seed_guard" not in ln), -1)
        assert seed_idx > 0, f"{seed} not found after the guard in `make -n {target}`"


def test_guard_install_failure_exits_2_not_1(monkeypatch):
    """An error before the scan (here: installing the read-only guard) is exit 2, never 1 ("old paths found")."""
    import vss_seed_guard as g

    def boom():
        raise RuntimeError("profile not found")

    monkeypatch.setattr(g.readonly_guard, "install_process_guard", boom)
    assert g.main(["--stage", "staging", "--region", "us-west-2"]) == 2


def test_every_guarded_seed_gets_the_guards_region():
    """Security review g3c1 W1: the guard and each seed it guards scan/write one region. Run `make -n` with
    AWS_REGION only in the environment and NOT exported to recipes by the command line, so a seed line that relies on
    the script's own region default (us-east-1 in seed_signal_catalog.py) is caught."""
    env = {k: v for k, v in os.environ.items() if k != "AWS_REGION"}
    for target in sorted(_TARGETS):
        result = subprocess.run(
            ["make", "-n", "--no-print-directory", "-C", _DEPLOYMENT_DIR, target, "DEPLOYMENT_STAGE=staging", "AWS_PROFILE=x"],
            capture_output=True, text=True, timeout=60, env=env,
        )
        assert result.returncode == 0, result.stderr
        # One shell command per entry: join backslash-continued recipe lines (env assignments often sit on the line
        # before the script).
        lines = result.stdout.replace("\\\n", " ").splitlines()
        guard = next(ln for ln in lines if "vss_seed_guard.py" in ln)
        region = guard.split("--region", 1)[1].split()[0]
        for seed in [_TARGETS[target]] + _EXTRA_SEEDS.get(target, []):
            for ln in (x for x in lines if seed in x and "vss_seed_guard" not in x):
                assert f"AWS_REGION={region}" in ln or f"--region {region}" in ln, (
                    f"`make -n {target}`: {seed} runs without the guard's region {region}: {ln!r}")
