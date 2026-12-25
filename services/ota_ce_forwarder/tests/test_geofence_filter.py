# SPDX-License-Identifier: Apache-2.0
"""Forwarder drops geofence episodes (spec 2026-12-12-geofencing, decision 27): fences are not
vehicle-health events, so an OTA wave must not halt on one. Task T3.8."""
from __future__ import annotations

from services.ota_ce_forwarder import handler as fwd
from services.ota_ce_forwarder.tests.test_forwarder import FakePublisher, _rec


def test_open_geofence_episode_is_not_forwarded():
    pub = FakePublisher()
    rec = _rec("1", episode_key="EP#critical_event.geofence_exit@gf-0000000000aa#1700000000000",
               alert_code="EVT_GEOFENCE_EXIT", extra={"family": {"S": "geofence"}, "severity": {"S": "info"}})
    out = fwd.handler({"Records": [rec]}, None, publisher=pub)
    assert out == {"batchItemFailures": []}
    assert pub.sent == []


def test_high_geofence_episode_without_fence_is_not_forwarded():
    pub = FakePublisher()
    rec = _rec("1", episode_key="EP#critical_event.vehicle_moved#1700000000000", alert_code="EVT_VEHICLE_MOVED",
               extra={"family": {"S": "geofence"}, "severity": {"S": "high"}})
    fwd.handler({"Records": [rec]}, None, publisher=pub)
    assert pub.sent == []


def test_non_geofence_episode_is_still_forwarded():
    pub = FakePublisher()
    recs = [
        _rec("1", episode_key="EP#critical_event.tire_fast_leak#1700000000000", alert_code="EVT_TIRE_FAST_LEAK"),
        _rec("2", vehicle_id="VIN-T-0002", episode_key="EP#critical_event.oil_pressure_lost#1700000000000",
             alert_code="EVT_OIL_PRESSURE_LOST", extra={"family": {"S": "powertrain"}}),
    ]
    out = fwd.handler({"Records": recs}, None, publisher=pub)
    assert out == {"batchItemFailures": []}
    assert [k for k, _ in pub.sent] == ["VIN-T-0001", "VIN-T-0002"]
    assert pub.sent[0][1]["alertCode"] == "EVT_TIRE_FAST_LEAK"
