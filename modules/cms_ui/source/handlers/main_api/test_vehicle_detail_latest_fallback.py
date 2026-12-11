# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""FWE parity 2b T8.3 (spec 2026-12-01-fwe-every-sample-stored D6): the vehicle-detail DynamoDB fallback.

Used only when Redis holds nothing for the car. The telemetry table's range key is IoT arrival time, and a forwarded
upload can arrive after a newer one, so the route reads the newest 10 items and keeps the one with the largest
``vehicleTime`` (car time), falling back to ``timestamp``.

Mutants (architect, 2026-12-04):
  M-LIMIT-1: ``Limit=10`` → ``Limit=1`` → only the late item is read → test_late_upload_does_not_win FAILS
  M-FIRST-ITEM: ``found_item = found_items[0]`` → test_late_upload_does_not_win FAILS
  M-NO-TIMESTAMP-FALLBACK: rank by ``vehicleTime`` only → test_items_without_vehicle_time_rank_by_timestamp FAILS
"""
import unittest
from unittest.mock import MagicMock

import index
from test_vehicle_detail_snapshot import _SnapshotSetupMixin


def _item(ts, speed, vehicle_time=None):
    it = {'vehicleId': 'x', 'timestamp': ts, 'speed': speed}
    if vehicle_time is not None:
        it['vehicleTime'] = vehicle_time
    return it


class _FallbackBase(unittest.TestCase, _SnapshotSetupMixin):
    items: list = []

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        self.mock_tele = MagicMock()
        self.mock_tele.query.return_value = {'Items': list(self.items)}
        inner = self.mock_dynamodb.Table.side_effect

        def _table(name):
            if name and 'telemetry' in name.lower():
                return self.mock_tele
            return inner(name)

        self.mock_dynamodb.Table.side_effect = _table

    def tearDown(self):
        _SnapshotSetupMixin.tearDown(self)

    def _latest(self) -> dict:
        body = self._call()
        return body.get('latestTelemetry') or body.get('vehicle', {}).get('latestTelemetry') or {}


class TestLateUploadDoesNotWin(_FallbackBase):
    # Newest by arrival first (ScanIndexForward=False): a forwarded upload (car time 1,000) arrived after a live one
    # (car time 1,890).
    items = [_item(2000, 10, vehicle_time=1000), _item(1900, 20, vehicle_time=1890), _item(1800, 30, vehicle_time=1790)]

    def test_late_upload_does_not_win(self):
        self.assertEqual(self._latest().get('speed'), 20)

    def test_query_reads_newest_ten_by_arrival(self):
        self._call()
        kw = self.mock_tele.query.call_args.kwargs
        self.assertEqual(kw.get('Limit'), 10)
        self.assertIs(kw.get('ScanIndexForward'), False)


class TestItemsWithoutVehicleTimeRankByTimestamp(_FallbackBase):
    # Simulator / OEM items carry no vehicleTime: the newest arrival wins, as before 2b.
    items = [_item(2000, 10), _item(1900, 20)]

    def test_items_without_vehicle_time_rank_by_timestamp(self):
        self.assertEqual(self._latest().get('speed'), 10)


class TestNewestByVehicleTimeHelper(unittest.TestCase):
    def test_empty_is_none(self):
        self.assertIsNone(index._newest_by_vehicle_time([]))
        self.assertIsNone(index._newest_by_vehicle_time(None))

    def test_mixed_items(self):
        # An item with vehicleTime is compared on car time; one without it on arrival time.
        items = [_item(5000, 1), _item(4000, 2, vehicle_time=4500), _item(3000, 3, vehicle_time=6000)]
        self.assertEqual(index._newest_by_vehicle_time(items)['speed'], 3)

    def test_tie_keeps_newest_arrival(self):
        items = [_item(2000, 1, vehicle_time=1500), _item(1900, 2, vehicle_time=1500)]
        self.assertEqual(index._newest_by_vehicle_time(items)['speed'], 1)

    def test_unparseable_ranks_lowest(self):
        items = [_item('bad', 1, vehicle_time='bad'), _item(10, 2)]
        self.assertEqual(index._newest_by_vehicle_time(items)['speed'], 2)


if __name__ == '__main__':
    unittest.main()
