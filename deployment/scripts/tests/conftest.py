# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Pytest configuration for deployment/scripts/tests/.

Registers custom marks used across this test directory.  Scoped here
(not in a root pytest.ini or pyproject.toml) so other suites are unaffected.

Also puts ``services/`` on ``sys.path``.  ``test_command_response_handler_progress.py``
imports ``services.commands.command_response_handler``, which since FG9 does
``from _shared.ecu_by_number import ECU_NAME_TO_NUM_STR`` — resolvable only with
``services/`` on the path, the way ``services/commands/tests/conftest.py`` and the CDK
bundle helper (`_stage_commands_asset`, which overlays ``services/_shared/`` at
``_shared/``) both arrange it.

Without this the module fails to IMPORT, which pytest reports as a collection error
that aborts the whole directory — so one broken import hid every other test here. That
is how it went unnoticed: the FG9 commit ran
``deployment/scripts/tests/test_dtc_ecu_required.py`` by name and never the directory.
"""

import os
import sys

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))
_SERVICES_ROOT = os.path.join(_REPO_ROOT, "services")

for _p in (_REPO_ROOT, _SERVICES_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

# Two top-level packages are named ``_lib``: deployment/scripts/_lib and services/connectors/oem1/_lib (which
# commands_lambda imports as ``_lib.fleet_membership``). Whichever a test module imports first owns
# sys.modules['_lib'], so after test_agent_fault_coverage.py (deployment's) test_run_routine.py could not import
# commands_lambda and DX15 failed only in a full-directory run (prompt 350). Merge both before collection, the
# same helper and order services/simulation/tests/conftest.py uses (it raises on a real submodule clash).
import importlib.util as _ilu  # noqa: E402

_spec = _ilu.spec_from_file_location(
    "_lib_package", os.path.join(_SERVICES_ROOT, "simulation", "tests", "_lib_package.py"))
_lib_package = _ilu.module_from_spec(_spec)
_spec.loader.exec_module(_lib_package)
_lib_package.use_lib_package(os.path.join(_REPO_ROOT, "deployment", "scripts"))
_lib_package.use_lib_package(os.path.join(_SERVICES_ROOT, "connectors", "oem1"))


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "integration: marks tests that require a live AWS resource (DynamoDB, S3, …). "
        "Skip with -m 'not integration'.",
    )
