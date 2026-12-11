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


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "integration: marks tests that require a live AWS resource (DynamoDB, S3, …). "
        "Skip with -m 'not integration'.",
    )
