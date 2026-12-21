# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""GET /api/v1/geofence-events and the `@`-key episode reader (spec 2026-12-12-geofencing D4, D12, S17).

Task T2.3 (red), T3.8 (green). The cases live in ``geofence_events_route_moto_cases.py`` and run on
moto in ONE child pytest process: other main_api test files put a MagicMock in
``sys.modules['boto3']``, which moto can't use (same pattern as test_provision_vehicle_certificate.py).
Each case is reported here as its own test, read from the child's JUnit XML, so a failure names the
case and carries the child's message.

Run from modules/cms_ui/source/handlers/main_api/::

    python -m pytest tests/test_geofence_events_route.py -q
"""
from __future__ import annotations

import ast
import os
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
HANDLER_DIR = os.path.dirname(HERE)
CASES = os.path.join(HERE, "geofence_events_route_moto_cases.py")


def _case_names() -> list[str]:
    with open(CASES, encoding="utf-8") as fh:
        tree = ast.parse(fh.read())
    return [n.name for n in tree.body if isinstance(n, ast.FunctionDef) and n.name.startswith("test_")]


CASE_NAMES = _case_names()
# Lower bound: a smaller collection means the cases file is broken, not that cases were removed.
MIN_CASES = 15


@pytest.fixture(scope="module")
def child_results():
    env = {k: v for k, v in os.environ.items() if not k.startswith("AWS_")}
    env.update({"AWS_ACCESS_KEY_ID": "testing", "AWS_SECRET_ACCESS_KEY": "testing",
                "AWS_DEFAULT_REGION": "us-west-2", "PYTHONDONTWRITEBYTECODE": "1"})
    with tempfile.TemporaryDirectory() as tmp:
        xml_path = os.path.join(tmp, "junit.xml")
        proc = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider", f"--junitxml={xml_path}", CASES],
            cwd=HANDLER_DIR, env=env, capture_output=True, text=True, timeout=600,
        )
        output = proc.stdout + proc.stderr
        results: dict[str, tuple[str, str]] = {}
        if os.path.exists(xml_path):
            for tc in ET.parse(xml_path).getroot().iter("testcase"):
                base = tc.get("name", "").split("[", 1)[0]
                bad = tc.find("failure")
                if bad is None:
                    bad = tc.find("error")
                outcome = "skipped" if tc.find("skipped") is not None else ("failed" if bad is not None else "passed")
                msg = "" if bad is None else (bad.get("message", "") + "\n" + (bad.text or ""))[:4000]
                prev = results.get(base)
                if prev is None or prev[0] == "passed":   # any failing parametrization fails the case
                    results[base] = (outcome, msg)
    return results, output


def test_child_collected_every_case(child_results):
    results, output = child_results
    assert len(CASE_NAMES) >= MIN_CASES
    missing = [n for n in CASE_NAMES if n not in results]
    assert not missing, f"child did not run {missing}:\n{output[-4000:]}"


@pytest.mark.parametrize("case", CASE_NAMES)
def test_case(child_results, case):
    results, output = child_results
    if case not in results:
        pytest.fail(f"{case} not run by the child:\n{output[-4000:]}")
    outcome, msg = results[case]
    assert outcome == "passed", f"{case} {outcome}:\n{msg}"
