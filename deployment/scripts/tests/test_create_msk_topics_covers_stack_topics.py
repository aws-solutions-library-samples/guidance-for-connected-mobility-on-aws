# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Every MSK topic a stack names or a Flink app reads or writes by name is provisioned at deploy time.

Issue ``issues/2026-12-17-fw-checkin-topic-not-provisioned``: ``fw-checkin`` was produced by the
FWE checkin IoT rule and read by campaign-sync (``"input.topic": "fw-checkin"``), but no deploy step
created it, so on a fresh stage campaign-sync restart-looped until the first FWE check-in let the
IoT rule auto-create the topic.

Two provisioners exist: ``deployment/scripts/create_msk_topics.py`` (``CANONICAL_TOPICS``) and the
OTA stack's topic provisioner (``ota_stack.OTA_TOPICS``). This test collects topic names from:

- ``deployment/stacks/*.py``: IoT rule Kafka actions (``topic="<name>"``), Flink/Lambda properties whose
  key ends in ``topic`` in any case (``"input.topic"``, ``"KAFKA_TOPIC"``), and module-level ``*_TOPIC``
  string constants (``ota_stack.CHECKIN_TOPIC``);
- ``modules/flink/src/main/java``: ``setTopics("<name>")`` / ``setTopic("<name>")``,
  ``createKafkaSink(..., "<name>")``, ``params.get("<x>.topic", "<name>")`` defaults, and ``String <x>topic = "<name>"``
  variables and constants (any case);

and asserts each name is in one of the two provisioners. Either quote style matches in Python.

Out of scope: topics named at runtime (EventDrivenTelemetryProcessor's per-fleet
``cms-fleet-<fleetId>-telemetry`` and its ``cms-telemetry-unassigned`` fallback, chosen in a topic
selector). Deploy time can't know per-fleet names; only that processor produces to them, and a
producer auto-creates its topic (``msk_stack.py`` ``auto.create.topics.enable``), unlike a consumer.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[3]
STACKS_DIR = REPO_ROOT / "deployment" / "stacks"
TOPICS_SCRIPT = REPO_ROOT / "deployment" / "scripts" / "create_msk_topics.py"
OTA_STACK = STACKS_DIR / "ota_stack.py"

JAVA_DIR = REPO_ROOT / "modules" / "flink" / "src" / "main" / "java"

_NAME = r"([A-Za-z0-9][A-Za-z0-9._-]*)"  # Kafka topic name characters
_Q = r"[\"']"
_PY_SHAPES = (
    re.compile(rf"\btopic\s*=\s*{_Q}{_NAME}{_Q}"),                              # IoT rule Kafka action
    re.compile(rf"{_Q}[A-Za-z0-9_.]*topic{_Q}\s*:\s*{_Q}{_NAME}{_Q}", re.I),     # "input.topic" / "KAFKA_TOPIC"
    re.compile(rf"^\s*[A-Z0-9_]*_TOPIC\s*(?::\s*str\s*)?=\s*{_Q}{_NAME}{_Q}"),  # module constant
)
_JAVA_SHAPES = (
    re.compile(rf'\.setTopics?\(\s*"{_NAME}"'),
    re.compile(rf'createKafkaSink\([^;]*?"{_NAME}"\s*\)'),
    re.compile(rf'\.get\(\s*"[A-Za-z0-9_.]*topic"\s*,\s*"{_NAME}"\s*\)', re.I),
    re.compile(rf'\bString\s+\w*topic\s*=\s*"{_NAME}"', re.I),
)


def _list_literal(path: Path, name: str) -> list:
    tree = ast.parse(path.read_text(encoding="utf-8"))
    for node in tree.body:
        targets = []
        if isinstance(node, ast.Assign):
            targets = node.targets
        elif isinstance(node, ast.AnnAssign):
            targets = [node.target]
        if any(isinstance(t, ast.Name) and t.id == name for t in targets):
            return node.value
    raise AssertionError(f"{name} not found in {path}")


def _canonical_topics() -> set[str]:
    value = _list_literal(TOPICS_SCRIPT, "CANONICAL_TOPICS")
    assert isinstance(value, ast.List), "CANONICAL_TOPICS is no longer a list literal"
    return {ast.literal_eval(elt)[0] for elt in value.elts}


def _ota_topics() -> set[str]:
    """``OTA_TOPICS`` names, read by AST (importing ``ota_stack`` needs aws-cdk-lib, which this suite lacks)."""
    tree = ast.parse(OTA_STACK.read_text(encoding="utf-8"))
    consts: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, ast.Assign) and isinstance(node.value, ast.Constant) and isinstance(node.value.value, str):
            for t in node.targets:
                if isinstance(t, ast.Name):
                    consts[t.id] = node.value.value
    value = _list_literal(OTA_STACK, "OTA_TOPICS")
    assert isinstance(value, ast.Tuple), "OTA_TOPICS is no longer a tuple literal"
    names: set[str] = set()
    for elt in value.elts:
        first = elt.elts[0]
        if isinstance(first, ast.Name):
            assert first.id in consts, f"OTA_TOPICS names {first.id}, not a module-level string constant"
            names.add(consts[first.id])
        else:
            names.add(ast.literal_eval(first))
    assert names, "OTA_TOPICS read as empty"
    return names


def _scan(paths, shapes, found: dict[str, list[str]]) -> None:
    for path in paths:
        for lineno, line in enumerate(path.read_text(encoding="utf-8").splitlines(), start=1):
            for rx in shapes:
                for name in rx.findall(line):
                    found.setdefault(name, []).append(f"{path.relative_to(REPO_ROOT)}:{lineno}")


def _stack_topics() -> dict[str, list[str]]:
    found: dict[str, list[str]] = {}
    _scan(sorted(STACKS_DIR.glob("*.py")), _PY_SHAPES, found)
    _scan(sorted(JAVA_DIR.rglob("*.java")), _JAVA_SHAPES, found)
    return found


def test_scan_finds_the_known_topics():
    """Anchor: the scan is not vacuous (a regex that matches nothing would pass the next test)."""
    found = _stack_topics()
    expect = {
        "fw-telemetry-raw": "fwe_telemetry_stack.py",          # IoT rule topic="..."
        "fw-checkin": "ota_stack.py",                          # CHECKIN_TOPIC constant
        "cms-telemetry-oem": "flink_stack.py",                 # "KAFKA_TOPIC": "..."
        "cms-telemetry-raw": "telemetry_integration_stack.py",
        "cms-telemetry-trips": "TripProcessor.java",           # setTopics("...")
        "cms-telemetry-maintenance": "EventDrivenTelemetryProcessor.java",  # createKafkaSink(..., "...")
        "ota-inventory": "ota_stack.py",
    }
    for name, where in expect.items():
        sites = found.get(name, [])
        assert any(where in site for site in sites), f"scan no longer finds {name!r} in {where}: {sites}"


def test_fw_checkin_is_canonical():
    assert "fw-checkin" in _canonical_topics()


def test_every_stack_topic_is_provisioned():
    provisioned = _canonical_topics() | _ota_topics()
    missing = {name: sites for name, sites in _stack_topics().items() if name not in provisioned}
    assert not missing, (
        "MSK topics named in deployment/stacks/*.py or the Flink Java sources with no deploy-time provisioner "
        "(add each to CANONICAL_TOPICS in deployment/scripts/create_msk_topics.py, or to "
        f"ota_stack.OTA_TOPICS if the OTA stack owns it): {missing}"
    )
