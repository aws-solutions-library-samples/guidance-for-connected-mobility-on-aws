# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Path shim so `handler` and `_lib.*` resolve as they do in the Lambda bundle.

Mirrors `services/connectors/oem1/admin_enroll_quota/tests/conftest.py`.
"""
import os
import sys

_SUBSCRIPTIONS_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
if _SUBSCRIPTIONS_DIR not in sys.path:
    sys.path.insert(0, _SUBSCRIPTIONS_DIR)

# Handler modules are imported package-qualified by the test files (every
# Lambda dir has a `handler.py`, so a bare import would collide), so the
# per-handler directory is deliberately not on sys.path here.

import pytest  # noqa: E402

from _lib.entitlement import REASON_FORMAT, Decision  # noqa: E402


class _AllowAllButFormat:
    """Stand-in entitlement for the tests written before the data-products gate.

    Those tests pin quota, `since`, scope, VIN resolution, source dispatch and the
    record-format withholding. They keep doing so with this stub, which delivers
    every conforming row. The gate itself is exercised against real (moto) tables
    in `test_entitlement_gate.py`, marked `real_gate`, which opts out of the stub.
    """

    def decide(self, collected_at, *, conforms=True):
        return Decision(deliver=True, reason=None) if conforms else Decision(False, REASON_FORMAT)


@pytest.fixture(autouse=True)
def _stub_gate_for_legacy_tests(request, monkeypatch):
    if request.node.get_closest_marker("real_gate"):
        yield
        return
    from subscription_records import handler  # noqa: PLC0415

    monkeypatch.setenv("DATA_GRANTS_TABLE_NAME", "test-grants")
    monkeypatch.setenv("CONSENT_TABLE_NAME", "test-consent")
    monkeypatch.setenv("DELIVERY_STATS_TABLE_NAME", "test-stats")
    monkeypatch.setattr(
        handler._gate, "entitlements_for",
        lambda **kw: {vin: _AllowAllButFormat() for vin in kw["resolved"]},
    )
    monkeypatch.setattr(handler, "_record_stats", lambda *a, **kw: None)
    yield


def pytest_configure(config):
    config.addinivalue_line("markers", "real_gate: run the pull route against the real entitlement gate")
