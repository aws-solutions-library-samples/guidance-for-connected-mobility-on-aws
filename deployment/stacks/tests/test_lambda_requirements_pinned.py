# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Guard: the IoT lifecycle processor's and WebSocket authorizer's requirements files
carry exact pins only.

Issue ``issues/2026-10-05-cms-lambda-unpinned-requirements``. These two bundlers run
``pip install -r requirements.txt`` on every synth (the ones the issue fixed; other
bundles that pip-install at synth, e.g. ``commands_stack._bundle_commands_lambda`` with
``protobuf>=5.0.0``, are not covered yet; see the issue):

* ``iot_stack._bundle_lifecycle_lambda`` (IoT lifecycle processor), whose file
  said ``boto3>=1.26.0``;
* ``_ws_authorizer_bundle.bundle_ws_authorizer`` (WebSocket ``$connect``
  authorizer), whose file pinned ``PyJWT[crypto]`` but left ``cryptography`` and
  ``cffi`` to resolve to the newest release.

Each ``make phase1`` therefore shipped whatever PyPI had that hour, including
versions inside the 7-day quarantine (``dependency-versions.md``). The files now
list every package of the live package, each with ``==``.

The paths are the bundlers' own constants (``iot_stack._LIFECYCLE_REQUIREMENTS``,
``_ws_authorizer_bundle._REQUIREMENTS``), the files they install from, so a bundler
switched to another file is checked there. CDK is imported, not skipped: without it
these tests would pass vacuously.
"""
from __future__ import annotations

import re
import sys
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent      # deployment/stacks/tests/
_DEPLOYMENT = _HERE.parent.parent            # deployment/
if str(_DEPLOYMENT) not in sys.path:
    sys.path.insert(0, str(_DEPLOYMENT))

# name[extras]==version, nothing else: no ranges, no wildcards, no URLs, no markers.
_EXACT = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*(\[[A-Za-z0-9._,-]+\])?==[A-Za-z0-9][A-Za-z0-9.+!-]*$")


def _bundled_requirements() -> dict[str, Path]:
    import aws_cdk  # noqa: F401,PLC0415  (fail, don't skip, outside the CDK venv)
    from stacks import _ota_deps_layer, _ws_authorizer_bundle, iot_stack, fwe_lake_tables  # noqa: PLC0415

    return {
        "ws_authorizer": Path(_ws_authorizer_bundle._REQUIREMENTS),
        "iot_lifecycle": Path(iot_stack._LIFECYCLE_REQUIREMENTS),
        # F6.1 Suggestion (review-g3-cycle1.md): add table_creator.  All lines
        # already use '==' pins and boto3 matches the iot_lifecycle pin.
        "table_creator": fwe_lake_tables._HANDLER_SRC / "requirements.txt",
        # SDV OTA v1a: the OTA Lambdas' dependency layer (installed with --no-deps).
        "ota_deps_layer": Path(_ota_deps_layer.REQUIREMENTS),
    }


#: Packages that must be pinned in each file: the security-relevant ones the
#: issue names. Exact-version equality to the live set is not asserted here (that
#: needs the live package); presence plus "every line exact" is.
_MUST_PIN = {
    "ws_authorizer": {"pyjwt", "cryptography", "cffi"},
    "iot_lifecycle": {"boto3", "botocore", "aws-lambda-powertools"},
    # table_creator bundles boto3 (pinned) and botocore; both are security-relevant.
    "table_creator": {"boto3", "botocore"},
    "ota_deps_layer": {"protobuf", "kafka-python-ng", "aws-msk-iam-sasl-signer-python"},
}


def _lines(path: Path) -> list[str]:
    out = []
    for raw in path.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if line:
            out.append(line)
    return out


def _name(line: str) -> str:
    return re.split(r"[\[=<>!~ ;]", line, maxsplit=1)[0].lower().replace("_", "-")


@pytest.mark.parametrize("key", sorted(_MUST_PIN))
def test_every_line_is_an_exact_pin(key):
    path = _bundled_requirements()[key]
    lines = _lines(path)
    assert lines, f"{path} has no requirements; the bundler would ship no dependencies"
    loose = [l for l in lines if not _EXACT.match(l)]
    assert not loose, f"{path}: not exact pins (use name==version): {loose}"


@pytest.mark.parametrize("key", sorted(_MUST_PIN))
def test_security_relevant_packages_are_listed(key):
    names = [_name(l) for l in _lines(_bundled_requirements()[key])]
    missing = _MUST_PIN[key] - set(names)
    assert not missing, f"{key}: these resolve unpinned unless listed: {sorted(missing)}"


@pytest.mark.parametrize("key", sorted(_MUST_PIN))
def test_no_package_listed_twice(key):
    names = [_name(l) for l in _lines(_bundled_requirements()[key])]
    assert len(names) == len(set(names)), f"{key}: duplicate entries {names}"


def test_exact_pattern_rejects_loose_forms():
    """The pattern itself: a regex that accepted these would make the tests above vacuous."""
    for loose in ("boto3>=1.26.0", "boto3", "cryptography==49.*", "boto3~=1.43",
                  "boto3==1.43.105; python_version<'3.12'", "boto3 @ https://example.com/x.whl",
                  "boto3===1.43.105", "boto3==", "-e ."):
        assert not _EXACT.match(loose), loose
    for exact in ("boto3==1.43.105", "PyJWT[crypto]==2.13.0", "python-dateutil==2.9.0.post0",
                  "aws-lambda-powertools[all]==2.25.0", "pycparser==3.0"):
        assert _EXACT.match(exact), exact
