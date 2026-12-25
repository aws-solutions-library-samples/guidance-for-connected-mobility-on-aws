# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The shared platform contract and the core stacks that write it (spec 2026-12-17-platform-core-modules, D7,
Design § 1, interfaces.md).

The contract file lives in the shared repo (submodule at ``shared/``). Each key whose ``milestone`` is in
``REACHED`` must be written by a core stack (``writer``, or ``interimWriter`` when set) as an
``AWS::SSM::Parameter`` named ``/platform/<stage>/<name>`` with the declared ``Type``. Synth-time core keys exist
from M1, so they are checked the same way against their ``writer``.
"""
import json
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
SHARED = REPO / "shared"
sys.path.insert(0, str(SHARED / "python"))

CONTRACT_PATH = SHARED / "contract" / "platform-contract.json"
REACHED = {"M1"}
STAGE = "test"
SSM_TYPES = {"String", "StringList"}
SEMVER = re.compile(r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)$")
# Relative name: one or more lowercase kebab-case segments separated by "/".
KEY_NAME = re.compile(r"^[a-z0-9]+(-[a-z0-9]+)*(/[a-z0-9]+(-[a-z0-9]+)*)*$")
MILESTONE = re.compile(r"^M\d+$")


def require_shared() -> None:
    if not (SHARED / "python").is_dir() or not CONTRACT_PATH.is_file():
        pytest.fail("shared/ submodule not initialised: run make init")


def load_contract() -> dict:
    require_shared()
    return json.loads(CONTRACT_PATH.read_text())


def synth_core_templates() -> dict:
    """``{writer short name: synthesized template JSON}`` for every core stack, built with stage ``STAGE``.

    Building the core stacks (ui, storage, iot, data-processing, ...) needs the app's cross-stack wiring, far more
    than a few lines of setup, so each writer has a builder in ``deployment/tests/platform_writers/`` that
    synthesizes the real stack class alone with fakes for its cross-stack inputs (G3 T1, decisions 2026-12-22).
    """
    require_shared()
    sys.path.insert(0, str(Path(__file__).resolve().parent))
    from platform_writers import build_all

    return build_all(STAGE)


def ssm_parameters(template: dict) -> dict:
    """``{parameter name: SSM type}`` for every ``AWS::SSM::Parameter`` with a literal name in a template."""
    found = {}
    for resource in template.get("Resources", {}).values():
        if resource.get("Type") != "AWS::SSM::Parameter":
            continue
        props = resource.get("Properties", {})
        name = props.get("Name")
        if isinstance(name, str):
            found[name] = props.get("Type")
    return found


def test_contract_version_is_semver():
    contract = load_contract()
    assert SEMVER.match(str(contract.get("contractVersion", ""))), contract.get("contractVersion")


def test_ssm_root():
    contract = load_contract()
    assert contract.get("ssmRoot") == "/platform/{stage}/"


def test_every_key_has_name_type_writer_milestone():
    contract = load_contract()
    keys = contract.get("keys")
    assert isinstance(keys, list) and keys, "contract has no keys"
    problems = []
    for key in keys:
        for field in ("name", "type", "writer", "milestone"):
            if not key.get(field):
                problems.append(f"{key.get('name', key)}: missing {field}")
        if key.get("type") not in SSM_TYPES:
            problems.append(f"{key.get('name')}: type {key.get('type')!r} is not String or StringList")
        if not MILESTONE.match(str(key.get("milestone", ""))):
            problems.append(f"{key.get('name')}: milestone {key.get('milestone')!r} is not M<n>")
    assert not problems, "\n".join(problems)


def test_key_names_are_relative_lowercase_kebab():
    contract = load_contract()
    names = [k.get("name", "") for k in contract.get("keys", [])]
    names += [k.get("name", "") for k in contract.get("synthTimeCoreKeys", [])]
    names += [k.get("name", "") for k in contract.get("extensionKeys", [])]
    bad = [n for n in names if not KEY_NAME.match(n)]
    assert not bad, f"key names must be relative lowercase kebab-case segments: {bad}"


def test_key_names_are_unique():
    contract = load_contract()
    names = [k["name"] for k in contract.get("keys", [])] + [k["name"] for k in contract.get("synthTimeCoreKeys", [])]
    duplicates = sorted({n for n in names if names.count(n) > 1})
    assert not duplicates, duplicates


def test_reached_keys_are_written_by_a_core_stack_with_their_type():
    contract = load_contract()
    core_templates = synth_core_templates()
    expected = []
    for key in contract["keys"]:
        if key["milestone"] in REACHED:
            expected.append((key["name"], key["type"], key.get("interimWriter") or key["writer"]))
    for key in contract.get("synthTimeCoreKeys", []):
        expected.append((key["name"], key["type"], key["writer"]))
    assert expected, "no key has a reached milestone"

    problems = []
    for name, ssm_type, writer in expected:
        template = core_templates.get(writer)
        if template is None:
            problems.append(f"{name}: writer stack {writer!r} was not synthesized")
            continue
        parameter = f"/platform/{STAGE}/{name}"
        written = ssm_parameters(template)
        if parameter not in written:
            problems.append(f"{name}: {writer} does not write {parameter}")
        elif written[parameter] != ssm_type:
            problems.append(f"{name}: {writer} writes type {written[parameter]!r}, contract says {ssm_type!r}")
    assert not problems, "\n".join(problems)
