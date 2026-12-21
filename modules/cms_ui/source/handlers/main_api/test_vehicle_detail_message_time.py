# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""A sending MQTT-direct car stays connected on GET /api/v1/vehicles/{id}.

Issue: issues/2026-10-30-charging-live-state/

On 2026-10-30 `MRDAZ01S0SR033W3G` published a frame every 15 s during a charge stop
while its page read "Live, off duty". Flink writes the message time to the Redis meta
hash (`lastSeenAt`, every message); `_build_live_vehicle_state` returns it
as `metaLastSeenAt`, and the route then re-derived connectedness on the merged record,
whose only stamps were the vehicles row's `lastSeenAt` (the MQTT connect time) and a
None `lastConnectedAt`. So 180 s after connect the car was demoted.

The fix passes the meta message time into the one rule (`resolve_connection_status`,
keyword `message_ts`), and only while the vehicles row itself says connected (the
overlay's status is Redis's, which Flink never clears for MQTT cars). It still never
promotes and still fails closed.

Run from repo root::
    python3 -m pytest modules/cms_ui/source/handlers/main_api/test_vehicle_detail_message_time.py -v
"""
from __future__ import annotations

import logging
import os
import sys
import time
import unittest
from datetime import datetime, timedelta, timezone
from unittest.mock import patch

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
if SCRIPT_DIR not in sys.path:
    sys.path.insert(0, SCRIPT_DIR)

# The snapshot tests' module sets the env and stubs boto3 before importing index;
# reuse its harness rather than a second copy of that setup.
from test_vehicle_detail_snapshot import (  # noqa: E402
    _SnapshotSetupMixin,
    _VID,
    _vehicle_row,
    index,
)
from connection_status import (  # noqa: E402
    CONNECTED,
    DISCONNECTED,
    STALENESS_WINDOW_S,
    resolve_connection_status,
)

NOW = 1_787_000_000_000  # fixed epoch ms for the unit cases


def _iso(now_ms: int, offset_s: float) -> str:
    dt = datetime.fromtimestamp(now_ms / 1000, tz=timezone.utc) + timedelta(seconds=offset_s)
    return dt.isoformat()


# ---------------------------------------------------------------------------
# Unit: resolve_connection_status(..., message_ts=...)
# ---------------------------------------------------------------------------

class TestMessageTimeInTheRule(unittest.TestCase):
    """The rule takes the Flink message time as one more freshness stamp."""

    # The merged record during the 2026-10-30 charge stop: Redis said connected,
    # the row's stamp was the connect time 17 minutes earlier, lastConnectedAt None.
    _MERGED = {
        "vehicleId": "MRDAZ01S0SR033W3G",
        "connectionStatus": "connected",
        "lastSeenAt": _iso(NOW, -17 * 60),
        "lastConnectedAt": None,
    }

    def test_without_message_time_the_stale_row_stamp_demotes(self):
        """Baseline: the old call (no message time) demotes the sending car."""
        self.assertEqual(resolve_connection_status(self._MERGED, now_ms=NOW), DISCONNECTED)

    def test_fresh_message_time_keeps_a_sending_car_connected(self):
        """THE defect: a frame 3 s ago means the car is sending now."""
        self.assertEqual(
            resolve_connection_status(self._MERGED, now_ms=NOW, message_ts=str(NOW - 3_000)),
            CONNECTED,
        )

    def test_message_time_at_the_window_edge(self):
        """Same window as every other stamp: 180 s is fresh, 181 s is stale."""
        edge = STALENESS_WINDOW_S * 1000
        self.assertEqual(
            resolve_connection_status(self._MERGED, now_ms=NOW, message_ts=NOW - edge),
            CONNECTED,
        )
        self.assertEqual(
            resolve_connection_status(self._MERGED, now_ms=NOW, message_ts=NOW - edge - 1_000),
            DISCONNECTED,
        )

    def test_message_time_never_promotes(self):
        """A stored 'disconnected' (e.g. CampaignSync's) stays disconnected."""
        merged = {**self._MERGED, "connectionStatus": "disconnected"}
        self.assertEqual(
            resolve_connection_status(merged, now_ms=NOW, message_ts=NOW - 1_000),
            DISCONNECTED,
        )

    def test_message_time_does_not_promote_an_absent_status(self):
        merged = {k: v for k, v in self._MERGED.items() if k != "connectionStatus"}
        self.assertEqual(
            resolve_connection_status(merged, now_ms=NOW, message_ts=NOW - 1_000),
            DISCONNECTED,
        )

    def test_older_message_time_does_not_hide_a_fresher_row_stamp(self):
        """Newest stamp wins in both directions."""
        merged = {**self._MERGED, "lastSeenAt": _iso(NOW, -30)}
        self.assertEqual(
            resolve_connection_status(merged, now_ms=NOW, message_ts=NOW - 3_600_000),
            CONNECTED,
        )

    def test_message_time_alone_is_enough(self):
        """A merged record with no row stamp at all, but a fresh message."""
        merged = {"vehicleId": "V", "connectionStatus": "connected"}
        self.assertEqual(
            resolve_connection_status(merged, now_ms=NOW, message_ts=str(NOW - 5_000)),
            CONNECTED,
        )

    def test_unparseable_message_time_fails_closed_and_logs(self):
        with self.assertLogs("connection_status", level=logging.WARNING) as logs:
            status = resolve_connection_status(self._MERGED, now_ms=NOW, message_ts="garbage")
        self.assertEqual(status, DISCONNECTED)
        self.assertTrue(any("message_ts" in m for m in logs.output), logs.output)

    def test_none_message_time_is_the_old_behaviour(self):
        self.assertEqual(
            resolve_connection_status(self._MERGED, now_ms=NOW, message_ts=None),
            DISCONNECTED,
        )

    def test_message_time_does_not_override_the_oem1_rule(self):
        """OEM1 cars never report connected, even with a fresh message time."""
        merged = {**self._MERGED, "oem_source": "oem1", "lastSeenAt": _iso(NOW, -10)}
        self.assertEqual(
            resolve_connection_status(merged, now_ms=NOW, message_ts=NOW - 1_000),
            DISCONNECTED,
        )


# ---------------------------------------------------------------------------
# Route: GET /api/v1/vehicles/{id} on the real builder over a fake Redis
# ---------------------------------------------------------------------------

class _FakeRC:
    def __init__(self, h):
        self._h = h

    def hgetall(self, k):
        return dict(self._h.get(k, {}))


class _ChargingCarRoute(unittest.TestCase, _SnapshotSetupMixin):
    """The 2026-10-30 charge-stop shapes: MQTT-direct roster car, row stamp = connect."""

    META_AGE_S = 3          # Flink wrote the meta hash for the last frame
    META_STATUS = "connected"
    META_SOURCE = None      # MQTT-direct frames carry no `source`; Flink writes "simulator"
    META_LAST_CONNECTED_AGE_S = None   # FleetWise check-in time; absent for MQTT cars
    ROW_STATUS = "connected"           # PresenceLoop.notify_connected at SUBACK

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        self._redis_patch.stop()
        self.now_ms = int(time.time() * 1000)
        self.row_last_seen = _iso(self.now_ms, -17 * 60)   # MQTT connect, 17 min ago
        meta_ts = self.now_ms - self.META_AGE_S * 1000
        meta = {
            "connectionStatus": self.META_STATUS,
            "lastSeenAt": str(meta_ts),
            "source": self.META_SOURCE or "simulator",
        }
        if self.META_LAST_CONNECTED_AGE_S is not None:
            meta["lastConnectedAt"] = str(self.now_ms - self.META_LAST_CONNECTED_AGE_S * 1000)
        h = {
            "signal_catalog:reverse": {"7": "ev_soc|Vehicle.Powertrain.TractionBattery.StateOfCharge|%|double"},
            f"vehicle:{_VID}:signals": {"7": "38.84"},
            f"vehicle:{_VID}:timestamps": {"7": str(meta_ts)},
            f"vehicle:{_VID}:meta": meta,
        }
        self._rc_patch = patch.object(index, "_get_redis", return_value=_FakeRC(h))
        self._rc_patch.start()
        index._signal_catalog = None
        self.mock_vehicles.get_item.return_value = {"Item": {
            **_vehicle_row(),
            "connectionStatus": self.ROW_STATUS,
            "lastSeenAt": self.row_last_seen,
        }}
        self.mock_live_plan.get_item.return_value = {"Item": {
            "planDate": "roster", "sk": _VID, "state": "live", "mode": "mqtt_direct",
        }}

    def tearDown(self):
        index._signal_catalog = None
        self._rc_patch.stop()
        _SnapshotSetupMixin.tearDown(self)


class TestSendingCarReadsConnected(_ChargingCarRoute):

    def test_charging_car_sending_now_is_connected(self):
        """THE defect: was 'disconnected', so the page read 'Live, off duty'."""
        v = self._call()["vehicle"]
        self.assertEqual(v.get("liveTier"), {"onRoster": True, "mode": "mqtt_direct"})
        self.assertEqual(v.get("connectionStatus"), "connected", v.get("connectionStatus"))

    def test_row_last_seen_at_still_survives_the_overlay(self):
        """The fix must not overlay the meta time onto the row's own field (S1)."""
        v = self._call()["vehicle"]
        self.assertEqual(v.get("lastSeenAt"), self.row_last_seen)


class TestCarThatStoppedSendingReadsDisconnected(_ChargingCarRoute):
    META_AGE_S = STALENESS_WINDOW_S + 60   # last frame 4 min ago

    def test_stale_meta_time_is_disconnected(self):
        v = self._call()["vehicle"]
        self.assertEqual(v.get("connectionStatus"), "disconnected")


class TestStaleCheckInDoesNotHideTheMessageTime(_ChargingCarRoute):
    """Meta still holds an hour-old lastConnectedAt (e.g. from a FleetWise period).

    The route must pass the message time (metaLastSeenAt), not the builder's
    `lastUpdated`, which is lastConnectedAt first.
    """
    META_LAST_CONNECTED_AGE_S = 3600

    def test_fresh_message_beats_an_old_check_in(self):
        v = self._call()["vehicle"]
        self.assertEqual(v.get("connectionStatus"), "connected")


class TestEndedSessionIsNotReconnectedByRedis(_ChargingCarRoute):
    """The worker exited: notify_disconnected wrote the row 'disconnected'.

    Redis still says connected (Flink never clears it for MQTT cars) and the last
    frame is 3 s old. The message time must not reopen the session.
    """
    ROW_STATUS = "disconnected"

    def test_row_disconnected_stays_disconnected(self):
        v = self._call()["vehicle"]
        self.assertEqual(v.get("connectionStatus"), "disconnected")


class TestRowWithNoStatusIsNotConnectedByRedis(_ChargingCarRoute):
    """A row presence never marked connected (no connectionStatus at all).

    The gate passes the message time only for an explicit 'connected', so a gate of
    `!= 'disconnected'` (which would admit this row) fails here.
    """

    def setUp(self):
        super().setUp()
        row = dict(self.mock_vehicles.get_item.return_value["Item"])
        row.pop("connectionStatus", None)
        self.mock_vehicles.get_item.return_value = {"Item": row}

    def test_row_without_status_stays_disconnected(self):
        v = self._call()["vehicle"]
        self.assertEqual(v.get("connectionStatus"), "disconnected")


class TestMetaDisconnectedIsNeverPromoted(_ChargingCarRoute):
    META_STATUS = "disconnected"   # CampaignSync's write when a FleetWise agent stops
    META_SOURCE = "fleetwise"

    def test_fresh_meta_time_does_not_promote(self):
        v = self._call()["vehicle"]
        self.assertEqual(v.get("connectionStatus"), "disconnected")


class TestNoRedisMetaKeepsTheRowRule(unittest.TestCase, _SnapshotSetupMixin):
    """Empty-Redis path (live_state == {}): only the row's stale stamp, so disconnected."""

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        now_ms = int(time.time() * 1000)
        self.mock_vehicles.get_item.return_value = {"Item": {
            **_vehicle_row(),
            "connectionStatus": "connected",
            "lastSeenAt": _iso(now_ms, -17 * 60),
        }}

    def test_no_meta_stale_row_is_disconnected(self):
        v = self._call()["vehicle"]
        self.assertEqual(v.get("connectionStatus"), "disconnected")


if __name__ == "__main__":
    unittest.main()
