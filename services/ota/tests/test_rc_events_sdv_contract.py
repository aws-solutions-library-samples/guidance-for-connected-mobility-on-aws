# SPDX-License-Identifier: Apache-2.0
"""The ``ReleaseCandidatePublished`` detail against the SDV SiL runner's own input check (review p338 c1 W2).

Runs a detail built by ``rc_events.build_detail`` through the runner's real ``handlers.prepare`` (SDV
``sil/runner/runner/handlers.py``) with its AWS reads faked. Skipped unless the SDV repo is a sibling checkout with
the runner, or ``SDV_REPO_PATH`` names one.

CMS publishes to QA only ``rc_events.SIL_RC_VERSION`` (``X.Y.Z-rc``) and the runner takes exactly that form (SDV
prompt 345 item 7, which dropped this file's strict xfail); the version case checks both sides on one list.
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest

from services.ota import rc_events
from services.ota.tests.fakes import MANIFEST_RC, bundle_row

_WORKTREE = Path(__file__).resolve().parents[3]
_SDV = Path(os.environ.get("SDV_REPO_PATH") or _WORKTREE.parent / "guidance-for-software-defined-vehicles-on-aws")
_RUNNER = _SDV / "sil" / "runner"
pytestmark = pytest.mark.skipif(not (_RUNNER / "runner" / "handlers.py").is_file(),
                                reason=f"SDV SiL runner not found at {_RUNNER}")

GATE = {"requiredSuites": ["happy-path", "power-loss", "bad-signature"], "allowedSuiteCommits": ["c0ffee1"]}
EXECUTION_ARN = "arn:aws:states:us-west-2:123456789012:execution:sdv-staging-sil-runner:run-1"


@pytest.fixture
def handlers(monkeypatch):
    saved = {k: v for k, v in sys.modules.items() if k == "runner" or k.startswith("runner.")}
    for k in saved:
        del sys.modules[k]
    monkeypatch.syspath_prepend(str(_RUNNER))
    import runner.handlers as h  # noqa: PLC0415

    class Ssm:
        def get_parameter(self, Name):  # noqa: N803
            return {"Parameter": {"Value": "ami-0123456789abcdef0"}}

    class Ec2:
        def describe_images(self, ImageIds, Owners):  # noqa: N803
            # SDV p466 (9339fb9 line): the runner reads only this account's bench AMI tagged purpose=sdv-bench.
            assert Owners == ["self"]
            return {"Images": [{"Tags": [{"Key": "sdv:bench:product-version", "Value": "1.0.0"},
                                         {"Key": "purpose", "Value": "sdv-bench"}]}]}

    class Clients:
        ssm, ec2 = Ssm(), Ec2()

    monkeypatch.setattr(h, "CLIENTS", Clients())
    monkeypatch.setenv("BENCH_AMI_PARAM", "/sdv/staging/bench/ami")
    yield h
    for k in [k for k in sys.modules if k == "runner" or k.startswith("runner.")]:
        del sys.modules[k]
    sys.modules.update(saved)


def _detail(version: str = "5.0.0-rc", **row_over) -> dict:
    row = bundle_row("QA", model="MERIDIAN-AZIMUTH", **row_over)
    detail, reason = rc_events.build_detail(row, version, MANIFEST_RC, GATE)
    assert reason is None
    return detail


def test_detail_carries_every_field_the_runner_reads(handlers):
    """Every field of a CMS detail, the version included, passes the runner's patterns."""
    run = handlers.prepare({"input": _detail(), "executionArn": EXECUTION_ARN})
    assert (run["bundleVersion"], run["bundleId"], run["manifestSha256"], run["thingTypeName"], run["suiteCommit"],
            run["suites"]) == (
        "5.0.0-rc", "meridian-m1", MANIFEST_RC, "MERIDIAN-AZIMUTH", "c0ffee1", GATE["requiredSuites"])


def test_detail_has_no_field_the_runner_ignores(handlers):
    import inspect  # noqa: PLC0415
    src = inspect.getsource(handlers.prepare)
    for field in rc_events.DETAIL_FIELDS:
        assert f'"{field}"' in src, f"runner prepare does not read {field}"


@pytest.mark.parametrize("version", ["0.0.0-rc", "5.0.0-rc", "999.999.999-rc", "01.2.3-rc", "5.0.0-rc.1", "5.0.0",
                                     "1000.0.0-rc", "2026.12.0-rc", "5.0.0-hotfix-rc", "5.0-rc", "5.0.0-rc\n",
                                     "5.0.0-RC", " 5.0.0-rc"])
def test_cms_qa_versions_are_exactly_the_runner_versions(handlers, version):
    """A version CMS publishes to QA is one the runner runs, and the other way round."""
    cms = bool(rc_events.SIL_RC_VERSION.fullmatch(version)) and version.endswith("-rc")
    try:
        handlers.prepare({"input": dict(_detail(), bundleVersion=version), "executionArn": EXECUTION_ARN})
        runner = True
    except handlers.RunInputError:
        runner = False
    assert cms == runner, (version, cms, runner)
