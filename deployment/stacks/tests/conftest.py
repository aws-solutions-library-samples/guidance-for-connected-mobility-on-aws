# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Delete each test module's CDK synth output folders when the module finishes.

An ``App`` built without ``outdir`` synthesizes into a new ``cdk.out<random>`` folder in
the node temp dir (on macOS, the user temp dir), and aws-cdk-lib deletes those folders only
when its jsii kernel process exits. So a full ``stacks/tests`` run keeps every synth's
folder until it ends, and a run that is killed, or whose exit cleanup outlasts jsii's
5-second shutdown wait, leaves them all behind. Several windows running suites have filled
the disk this way.

After the last test of each module, and once more at the end of the session, this calls
aws-cdk-lib's own ``CloudAssembly.cleanup_temporary_directories()``. That deletes only the
folders this process's kernel created, never another run's. It runs per module, not per
test, because a later test in the same module can still read a module-scoped ``App``'s
folder: ``Template.from_stack`` reads a stack's template file the first time that stack is
asked for. It also runs once when collection finishes (see the first rule below). The
cleanup is best effort: if it fails (for example the kernel was killed), it warns instead
of turning a passing test into an error.

Two rules follow for tests in this directory:

- Don't build an ``App`` at import time and synthesize it later. ``App()`` creates its
  folder when it is constructed, and the cleanup at the end of collection deletes it, so
  the later synth fails with ENOENT. (Without that cleanup it would fail only when another
  module happened to finish first, which is harder to trace.) Building and synthesizing at
  import, as ``deployment/stacks/test_waf_string_constraints.py`` does, is fine.
- Don't hold a synthesized ``App`` in one module and read it from another.

This file must not change ``sys.path`` or what any import resolves to. A conftest here
that did (it put ``deployment/scripts`` first, so ``_lib`` resolved to
``deployment/scripts/_lib`` for every stack test) was removed in b7a6be654. At module
level it imports only ``sys``, ``warnings`` and ``pytest``; the only other import is
``aws_cdk.cx_api``, inside the cleanup and only once something has loaded ``aws_cdk``.
``test_cdk_outdir_cleanup.py`` pins all of this.
"""
import sys
import warnings

import pytest


def remove_cdk_synth_outdirs() -> None:
    """Delete every temporary cloud assembly folder this process has created so far."""
    if "aws_cdk" not in sys.modules:
        return  # aws-cdk-lib was never loaded, so nothing has been synthesized
    try:
        from aws_cdk import cx_api

        cx_api.CloudAssembly.cleanup_temporary_directories()
    except Exception as exc:  # noqa: BLE001 - hygiene must not fail a test
        warnings.warn(f"could not delete this run's CDK synth folders: {exc!r}", stacklevel=2)


@pytest.fixture(autouse=True, scope="module")
def _remove_module_cdk_synth_outdirs():
    """Remove the module's synth folders after its last test (and its fixtures) finish."""
    yield
    remove_cdk_synth_outdirs()


def pytest_collection_finish(session):
    """Remove folders of Apps built during collection, before any test can use them."""
    remove_cdk_synth_outdirs()


def pytest_sessionfinish(session, exitstatus):
    """Remove what is left before jsii's timed shutdown, not during it: folders from
    modules outside this directory (``deployment/stacks/test_*.py``) that ran after the
    last module here, e.g. when listed after ``stacks/tests`` on the command line."""
    remove_cdk_synth_outdirs()
