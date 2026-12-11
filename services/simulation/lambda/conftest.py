"""
conftest.py for services/simulation/lambda tests.

Adds the OEM1 connector directory to sys.path so that
`_lib.fleet_membership` (overlaid by the CDK bundle helper at deploy time)
is importable during local test runs without duplicating the source.

Source-of-truth for _lib/ is services/connectors/oem1/_lib/.
This conftest merely reflects the same overlay that _bundle_sim_lambda()
applies to the Lambda asset at synth time.
"""
import os
import sys

# The connector package root contains `_lib/` as a direct child.
# Adding it to sys.path makes `import _lib.fleet_membership` resolve to
# services/connectors/oem1/_lib/fleet_membership.py — exactly what the
# CDK bundle overlays into the Lambda asset.
_CONNECTOR_ROOT = os.path.normpath(
    os.path.join(os.path.dirname(__file__), "..", "..", "connectors", "oem1")
)
if _CONNECTOR_ROOT not in sys.path:
    sys.path.insert(0, _CONNECTOR_ROOT)


# ---------------------------------------------------------------------------
# Shared campaign-query fake used across test files in this directory.
#
# covers_vin (modules/cms_ui/source/handlers/main_api/_lib/campaign_coverage.py,
# mirrored at services/connectors/oem1/_lib/campaign_coverage.py) now filters
# client-side: items must have status=="RUNNING" AND a truthy signalsToCollect.
# Tests that mock the campaigns table must return items with this shape.
# ---------------------------------------------------------------------------
def _running_camp_resp(vin: str = "STUB-VIN") -> dict:
    """Return a DynamoDB campaigns-table query response that satisfies covers_vin.

    Pass the VIN under test for ``vin`` so targetArn matches the query key.
    """
    return {
        "Items": [
            {
                "status": "RUNNING",
                "targetArn": f"vehicle:{vin}",
                "signalsToCollect": [1],
            }
        ]
    }


# ---------------------------------------------------------------------------
# simulation_lambda remembers the CAN buses it handed out in the last two minutes
# (_RECENT_BUS_STARTS, issue 2026-11-11-fwe-agent-cap-not-enforced). Within one test
# process that memory would carry one test's started agents into the next test's bus
# pick, so every test starts and ends with it empty. Only this directory has the
# fixture: a test elsewhere (services/simulation/tests) that asserts a bus after
# another test started an agent must clear sl._RECENT_BUS_STARTS itself.
# ---------------------------------------------------------------------------
import pytest  # noqa: E402


@pytest.fixture(autouse=True)
def _clear_recent_can_bus_starts():
    def _clear():
        mod = sys.modules.get("simulation_lambda")
        recent = getattr(mod, "_RECENT_BUS_STARTS", None)
        if isinstance(recent, dict):
            recent.clear()
    _clear()
    yield
    _clear()
