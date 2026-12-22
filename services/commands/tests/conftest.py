"""
conftest.py — extend sys.path so tests can import commands_lambda directly.

The commands_lambda module co-locates command_request_pb2 (protobuf) in the
same directory, and the `package/` subdir ships the vendored `google.protobuf`
runtime that Lambda uses.  Add both so the tests import the same shape the
Lambda executes.

Also mirrors the OEM1 connector overlay so that `from _lib.fleet_membership import ...`
resolves during local test runs — the same overlay that the CDK bundle helper applies
at deploy time.  Mirrors services/simulation/lambda/conftest.py.

Also adds the `services/` root so `from _shared.routine_catalog import ...`
(which the deploy bundle stages via `deployment/stacks/commands_stack.py` and
`_stage_commands_asset`) resolves during local test runs.
"""
import os
import sys

_COMMANDS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), ".."))
_PACKAGE_DIR = os.path.join(_COMMANDS_DIR, "package")

for p in (_PACKAGE_DIR, _COMMANDS_DIR):
    if p not in sys.path:
        sys.path.insert(0, p)

# OEM1 connector overlay — mirrors services/simulation/lambda/conftest.py.
# The connector package root contains `_lib/` as a direct child.
# Adding it to sys.path makes `import _lib.fleet_membership` resolve to
# services/connectors/oem1/_lib/fleet_membership.py — exactly what the
# CDK bundle overlays into the Lambda asset.
_CONNECTOR_ROOT = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..", "connectors", "oem1")
)
if _CONNECTOR_ROOT not in sys.path:
    sys.path.insert(0, _CONNECTOR_ROOT)

# services/ root — makes `from _shared.routine_catalog import ...` resolve
# by finding services/_shared/routine_catalog.py. The deploy bundle
# (`_stage_commands_asset` in deployment/stacks/commands_stack.py) copies
# services/_shared/ into the Lambda asset root at `_shared/`, so this
# mirrors the same shape locally.
_SERVICES_ROOT = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..")
)
if _SERVICES_ROOT not in sys.path:
    sys.path.insert(0, _SERVICES_ROOT)

# ── Rate-limit bypass for existing tests ─────────────────────────────────────
#
# The rate-limiter is wired into handler() and each send path.  Existing tests
# set no COMMAND_RATE_LIMIT_TABLE env var, so the limiter would return 503 on
# every request.  The autouse fixture below patches the two consume points so
# every request is always allowed, keeping the existing test suite green without
# modification.
#
# Tests in test_command_rate_limit.py opt out by using the ``real_limiter``
# fixture, which removes the patch so the real code (backed by a moto table)
# runs.

import pytest
from unittest.mock import patch


@pytest.fixture(autouse=True)
def _bypass_rate_limiter(request, monkeypatch):
    """Make the rate limiter always allow for every test that does not opt out.

    Tests that need the real limiter should use the ``real_limiter`` fixture
    (defined in test_command_rate_limit.py); requesting it disables this bypass.

    Strategy:
    - Set COMMAND_RATE_LIMIT_TABLE to a non-empty sentinel so _get_rate_limit_table()
      returns a non-None Table object (preventing the 503 "unavailable" branch).
    - Patch command_rate_limit.consume to always return (True, 0).
      command_rate_limit is never reloaded by test fixtures (only commands_lambda
      is reloaded), so this patch survives any module reload.  commands_lambda holds
      a reference to command_rate_limit as `_rl`, so `_rl.consume(...)` calls go
      through the patched function.
    """
    if "real_limiter" in request.fixturenames:
        yield
        return

    import command_rate_limit as _rl_mod

    # Set env so _get_rate_limit_table() returns a non-None object.
    # Read at call time (not import time) so it works even after a module reload.
    monkeypatch.setenv("COMMAND_RATE_LIMIT_TABLE", "bypass-rl-table")

    def _always_allow(table, key, limit, window_s, now_s):
        return (True, 0)

    with patch.object(_rl_mod, "consume", side_effect=_always_allow):
        yield


# ── Resolving manifest store (spec 2026-12-07-retire-cms-fleet-model D3) ─────
#
# Since D3 an actuator command for a car whose decoder manifest doesn't resolve is refused 409
# MANIFEST_UNRESOLVED; there is no fleet-wide fallback. Suites that test other behaviour (topics,
# payloads, hold settings, SOME/IP encoding) request ``resolving_manifest_store`` and assign it to
# ``mod._manifest_store`` after their reload, so every test car resolves to an ACTIVE model with a
# published pointer. Refusal behaviour itself is tested in test_command_manifest_sync_id.py.

RESOLVING_MODEL = "MERIDIAN-AZIMUTH"
RESOLVING_DECODER_REF = "meridian-azimuth-v1"
RESOLVING_SYNC_ID = "meridian-azimuth-v1@3f1c2a9b7e04"


class _ResolvingManifestStore:
    """In-memory manifest store: every VIN names RESOLVING_MODEL, whose pointer is published."""

    def vehicle(self, vin: str) -> dict:
        return {"vehicleId": vin, "modelManifestName": RESOLVING_MODEL}

    def model_rows(self) -> list:
        return [{
            "modelManifestName": RESOLVING_MODEL,
            "modelManifestVersion": "1",
            "status": "ACTIVE",
            "decoderManifestRef": RESOLVING_DECODER_REF,
        }]

    def pointer(self, base: str) -> dict | None:
        return {"syncId": RESOLVING_SYNC_ID} if base == RESOLVING_DECODER_REF else None


@pytest.fixture
def resolving_manifest_store():
    """A manifest store that resolves every test car to ``RESOLVING_SYNC_ID``."""
    return _ResolvingManifestStore()
