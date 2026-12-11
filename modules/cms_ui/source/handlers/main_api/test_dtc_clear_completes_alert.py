"""PATCH /api/v1/vehicles/{vehicleId}/dtcs/{dtcId} completes the code's open alerts.

spec: .kiro/specs/2026-11-12-dtc-clear-completes-alert/spec.md
task: A

Acceptance criteria covered:
  - Only that vehicle's alerts are completed (vehicleId filter)
  - Only that code's alerts are completed (dtcCode filter)
  - Only OPEN/SCHEDULED/IN_PROGRESS alerts are completed (status filter)
  - Every page of the alerts index is read (pagination)
  - Exact update_item kwargs (UpdateExpression, ConditionExpression, attrs/values)
  - Lost race (ConditionalCheckFailedException) is skipped, not an error
  - Alert failure leaves 200 + rows CLEARED + alertCompletionErrors in body
  - Row-write failure -> 500 and no alert write
  - Idempotent path also completes the code's open alerts
"""
from __future__ import annotations

import json
import os
import unittest
from datetime import datetime
from unittest.mock import MagicMock, patch

import test_dtc_patch_attestation as tda
from test_dtc_clear_every_active_row import _FakeDtcTable as _RealFakeDtcTable

index = tda.index

VID = 'VEH-ALERT-1'
CODE = 'P0420'
ALERT_ID = 'ALR-001'


# ── Fake exceptions ───────────────────────────────────────────────────────────

class _CondFailed(Exception):
    response = {'Error': {'Code': 'ConditionalCheckFailedException'}}


# ── Stateful alerts fake ──────────────────────────────────────────────────────

class _FakeAlertsTable:
    """Minimal stateful fake for maintenance-alerts table.

    query() returns all items paged (open_code_alerts does Python filtering).
    update_item() checks the status ConditionExpression only; vehicleId/dtcCode
    are intentionally NOT checked in the fake so that mutants dropping the
    Python vehicle/code filters are caught by observable state changes.
    """

    def __init__(self, items, page_size=1000):
        self._items = [dict(i) for i in items]
        self.page_size = page_size
        self.queries = []
        self.updates = []

    def query(self, **kw):
        self.queries.append(kw)
        assert kw.get('IndexName') == 'vehicleId-timestamp-index', kw.get('IndexName')
        # The key condition's bound (`#ts <= :t`) as DynamoDB applies it. The vehicle half
        # is deliberately not applied, so the Python vehicle filter stays under test.
        assert kw['KeyConditionExpression'] == 'vehicleId = :v AND #ts <= :t', kw
        assert kw['ExpressionAttributeNames']['#ts'] == 'timestamp', kw
        until = kw['ExpressionAttributeValues'][':t']
        all_items = [i for i in self._items if i['timestamp'] <= until]
        start = (kw.get('ExclusiveStartKey') or {}).get('__i', 0)
        page = all_items[start:start + self.page_size]
        out = {'Items': [dict(i) for i in page]}
        if start + self.page_size < len(all_items):
            out['LastEvaluatedKey'] = {'__i': start + self.page_size}
        return out

    def update_item(self, **kw):
        self.updates.append(kw)
        alert_id = kw['Key']['alertId']
        item = next((i for i in self._items if i.get('alertId') == alert_id), None)
        if item is None:
            raise KeyError(f'alertId {alert_id} not found')
        vals = kw['ExpressionAttributeValues']
        # Evaluate only the status condition (`:prev`).
        # vehicleId/dtcCode are NOT checked here so that "drop vehicle filter" /
        # "drop code filter" mutants are caught by the state-change assertion in
        # the test rather than being masked by the condition.
        if item.get('status') != vals.get(':prev'):
            raise _CondFailed()
        item['status'] = vals[':s']
        item['updatedAt'] = vals[':u']
        return {}

    def item(self, alert_id):
        return next(i for i in self._items if i.get('alertId') == alert_id)


# ── Row and alert helpers ─────────────────────────────────────────────────────

def _r(ts, code=CODE, status='ACTIVE', dtc_id=None, **extra):
    """DTC history row for VEH-ALERT-1."""
    row = {'vehicleId': VID, 'timestamp': ts, 'code': code, 'status': status,
           'dtcId': dtc_id or f'd{ts}'}
    if status == 'ACTIVE' and extra.pop('active_code', True):
        row['activeCode'] = code
    row.update(extra)
    return row


def _alert(alert_id, code=CODE, status='OPEN', vehicle_id=VID, ts=1_700_000_000_000):
    return {'alertId': alert_id, 'vehicleId': vehicle_id, 'dtcCode': code, 'status': status,
            'timestamp': ts}


def _patch(dtc_table, dtc_id, alerts_table, body=None):
    """Invoke the PATCH handler; routes vehicles/alerts/dtc tables to their fakes."""
    vehicles_table = MagicMock()
    vehicles_table.get_item.return_value = {'Item': {'vehicleId': VID, 'fleetId': 'FLEET-X'}}
    stage = os.environ.get('DEPLOYMENT_STAGE', 'prod')
    alerts_name = os.environ.get(
        'MAINTENANCE_ALERTS_TABLE_NAME', f'cms-{stage}-storage-maintenance-alerts'
    )
    vehicles_name = os.environ['VEHICLES_TABLE_NAME']

    def _table_factory(name):
        if name == vehicles_name:
            return vehicles_table
        if name == alerts_name:
            return alerts_table
        return dtc_table

    dyn = MagicMock()
    dyn.Table.side_effect = _table_factory
    with patch.object(index, 'dynamodb', dyn):
        resp = index.handler(tda._patch_event(VID, dtc_id, body or {}), {})
    return resp['statusCode'], json.loads(resp['body'])


class _FakeDtc(_RealFakeDtcTable):
    """Thin subclass so isinstance checks can distinguish it from _FakeAlertsTable."""
    pass


# ── Tests ─────────────────────────────────────────────────────────────────────

class TestDtcClearCompletesAlert(unittest.TestCase):

    # ── Happy path ────────────────────────────────────────────────────────────

    def test_open_alert_is_completed_on_clear(self):
        """Active row cleared → open alert for same code becomes COMPLETED."""
        dtc = _FakeDtc([_r(200)])
        alerts = _FakeAlertsTable([_alert(ALERT_ID)])
        status, body = _patch(dtc, 'd200', alerts)
        self.assertEqual(status, 200, body)
        self.assertEqual(alerts.item(ALERT_ID)['status'], 'COMPLETED')
        self.assertIn('alertsCompleted', body)
        self.assertEqual(body['alertsCompleted'], 1)
        self.assertNotIn('alertCompletionErrors', body)

    def test_idempotent_path_also_completes_open_alert(self):
        """When all rows already cleared (idempotent 200), open alerts still completed."""
        dtc = _FakeDtc([_r(200, status='CLEARED', clearedDate='x')])
        alerts = _FakeAlertsTable([_alert(ALERT_ID)])
        status, body = _patch(dtc, 'd200', alerts)
        self.assertEqual(status, 200, body)
        self.assertTrue(body.get('idempotent'), body)
        self.assertEqual(alerts.item(ALERT_ID)['status'], 'COMPLETED')
        self.assertIn('alertsCompleted', body)
        self.assertEqual(body['alertsCompleted'], 1)

    # ── Filter: only that vehicle ─────────────────────────────────────────────

    def test_only_same_vehicle_alerts_are_completed(self):
        """An alert for a different vehicle is NOT completed."""
        dtc = _FakeDtc([_r(200)])
        other_alert = _alert('ALR-OTHER', vehicle_id='VEH-OTHER')
        my_alert = _alert(ALERT_ID)
        alerts = _FakeAlertsTable([other_alert, my_alert])
        _, body = _patch(dtc, 'd200', alerts)
        self.assertEqual(alerts.item(ALERT_ID)['status'], 'COMPLETED')
        self.assertEqual(alerts.item('ALR-OTHER')['status'], 'OPEN')

    # ── Filter: only that code ────────────────────────────────────────────────

    def test_only_same_code_alerts_are_completed(self):
        """An alert for a different DTC code is NOT completed."""
        dtc = _FakeDtc([_r(200)])
        other = _alert('ALR-OTHER-CODE', code='P0171')
        mine = _alert(ALERT_ID)
        alerts = _FakeAlertsTable([other, mine])
        _, body = _patch(dtc, 'd200', alerts)
        self.assertEqual(alerts.item(ALERT_ID)['status'], 'COMPLETED')
        self.assertEqual(alerts.item('ALR-OTHER-CODE')['status'], 'OPEN')

    # ── Filter: only OPEN/SCHEDULED/IN_PROGRESS ───────────────────────────────

    def test_already_completed_alert_is_left_alone(self):
        """An alert already COMPLETED is not rewritten."""
        dtc = _FakeDtc([_r(200)])
        alerts = _FakeAlertsTable([_alert(ALERT_ID, status='COMPLETED')])
        _, body = _patch(dtc, 'd200', alerts)
        self.assertEqual(body.get('alertsCompleted', 0), 0)
        self.assertEqual(alerts.updates, [])

    def test_resolved_alert_is_left_alone(self):
        """A legacy RESOLVED alert is not rewritten."""
        dtc = _FakeDtc([_r(200)])
        alerts = _FakeAlertsTable([_alert(ALERT_ID, status='RESOLVED')])
        _, body = _patch(dtc, 'd200', alerts)
        self.assertEqual(body.get('alertsCompleted', 0), 0)
        self.assertEqual(alerts.updates, [])

    def test_scheduled_and_in_progress_alerts_are_completed(self):
        """SCHEDULED and IN_PROGRESS alerts are in scope (all three active statuses)."""
        for status in ('SCHEDULED', 'IN_PROGRESS'):
            with self.subTest(status=status):
                dtc = _FakeDtc([_r(200)])
                a = _alert(ALERT_ID, status=status)
                alerts = _FakeAlertsTable([a])
                _, body = _patch(dtc, 'd200', alerts)
                self.assertEqual(alerts.item(ALERT_ID)['status'], 'COMPLETED')
                self.assertEqual(body.get('alertsCompleted', 0), 1)

    # ── Pagination ────────────────────────────────────────────────────────────

    def test_every_page_of_alerts_index_is_read(self):
        """When alerts span multiple pages, every page is read."""
        items = [_alert(f'ALR-{i:03d}') for i in range(25)]
        dtc = _FakeDtc([_r(200)])
        alerts = _FakeAlertsTable(items, page_size=3)
        _, body = _patch(dtc, 'd200', alerts)
        self.assertGreater(len(alerts.queries), 7)  # ceil(25/3) = 9 pages
        completed = sum(1 for a in alerts._items if a['status'] == 'COMPLETED')
        self.assertEqual(completed, 25)

    # ── Exact update kwargs ───────────────────────────────────────────────────

    def test_exact_update_expression_condition_and_values(self):
        """update_item is called with the exact UpdateExpression, ConditionExpression,
        ExpressionAttributeNames, and ExpressionAttributeValues from the spec."""
        import dtc_clear
        dtc = _FakeDtc([_r(200)])
        alerts = _FakeAlertsTable([_alert(ALERT_ID)])
        _, _ = _patch(dtc, 'd200', alerts)
        self.assertEqual(len(alerts.updates), 1)
        u = alerts.updates[0]
        self.assertEqual(u['UpdateExpression'], dtc_clear.ALERT_COMPLETE_UPDATE)
        self.assertIn('ConditionExpression', u)
        self.assertEqual(u['ConditionExpression'], dtc_clear.ALERT_COMPLETE_CONDITION)
        self.assertEqual(u['ExpressionAttributeNames'], {'#s': 'status'})
        vals = u['ExpressionAttributeValues']
        self.assertEqual(vals[':s'], 'COMPLETED')
        self.assertEqual(vals[':prev'], 'OPEN')
        self.assertEqual(vals[':v'], VID)
        self.assertEqual(vals[':c'], CODE)
        # updatedAt is the alert PATCH route's form (an ISO string with a UTC offset, which
        # DmsAlertPublisher turns into status_changed_at) and the same instant as clearedDate.
        self.assertIsNotNone(datetime.fromisoformat(vals[':u']).utcoffset())
        self.assertEqual(vals[':u'], dtc.row(200)['clearedDate'])
        self.assertEqual(set(vals), {':s', ':u', ':prev', ':v', ':c'})
        # The read is the vehicle's own partition of the index.
        cleared_ms = int(datetime.fromisoformat(dtc.row(200)['clearedDate']).timestamp() * 1000)
        for q in alerts.queries:
            self.assertEqual((q['KeyConditionExpression'], q['ExpressionAttributeValues']),
                             ('vehicleId = :v AND #ts <= :t', {':v': VID, ':t': cleared_ms}))

    # ── Lost race ─────────────────────────────────────────────────────────────

    def test_lost_race_on_alert_is_skipped_not_an_error(self):
        """ConditionalCheckFailedException on alert update is skipped, not an error."""
        dtc = _FakeDtc([_r(200)])

        class _AlwaysRace(_FakeAlertsTable):
            def update_item(self, **kw):
                raise _CondFailed()

        alerts = _AlwaysRace([_alert(ALERT_ID)])
        status, body = _patch(dtc, 'd200', alerts)
        self.assertEqual(status, 200, body)
        self.assertEqual(body.get('alertsCompleted', 0), 0)
        self.assertEqual(body.get('alertCompletionErrors', 0), 0)

    # ── Alert failure leaves 200 + rowsCleared + alertCompletionErrors ────────

    def test_alert_write_failure_leaves_200_and_rows_cleared(self):
        """Non-ConditionalCheck failure on alert update: rows still cleared,
        response is 200 with alertCompletionErrors."""
        dtc = _FakeDtc([_r(200)])

        class _BrokenUpdate(_FakeAlertsTable):
            def update_item(self, **kw):
                raise RuntimeError('DDB boom')

        alerts = _BrokenUpdate([_alert(ALERT_ID)])
        status, body = _patch(dtc, 'd200', alerts)
        self.assertEqual(status, 200, body)
        self.assertEqual(dtc.row(200)['status'], 'CLEARED')
        self.assertEqual((body['alertsCompleted'], body['alertCompletionErrors']), (0, 1))

    def test_alert_read_failure_leaves_200_and_rows_cleared(self):
        """A failed alerts query never fails the clear (active path)."""
        dtc = _FakeDtc([_r(200)])

        class _BrokenQuery(_FakeAlertsTable):
            def query(self, **kw):
                raise RuntimeError('DDB boom')

        alerts = _BrokenQuery([_alert(ALERT_ID)])
        status, body = _patch(dtc, 'd200', alerts)
        self.assertEqual(status, 200, body)
        self.assertEqual(dtc.row(200)['status'], 'CLEARED')
        self.assertEqual((body['rowsCleared'], body['alertsCompleted'], body['alertCompletionErrors']), (1, 0, 1))
        self.assertEqual(alerts.item(ALERT_ID)['status'], 'OPEN')

    def test_idempotent_alert_failures_still_answer_200(self):
        """On the idempotent answer, a failed alert read or write is counted, not a 500."""
        class _BrokenQuery(_FakeAlertsTable):
            def query(self, **kw):
                raise RuntimeError('DDB boom')

        class _BrokenUpdate(_FakeAlertsTable):
            def update_item(self, **kw):
                raise RuntimeError('DDB boom')

        for fake in (_BrokenQuery, _BrokenUpdate):
            with self.subTest(fake=fake.__name__):
                dtc = _FakeDtc([_r(200, status='CLEARED', clearedDate='x')])
                status, body = _patch(dtc, 'd200', fake([_alert(ALERT_ID)]))
                self.assertEqual(status, 200, body)
                self.assertEqual((body['idempotent'], body['alertsCompleted'], body['alertCompletionErrors']),
                                 (True, 0, 1))
                self.assertEqual(dtc.updates, [])

    def test_idempotent_body_for_a_row_without_a_code(self):
        """A row with no code reads no alerts, and the idempotent body still has alertsCompleted."""
        dtc = _FakeDtc([{'vehicleId': VID, 'timestamp': 200, 'status': 'CLEARED', 'clearedDate': 'x', 'dtcId': 'd200'}])
        alerts = _FakeAlertsTable([_alert(ALERT_ID)])
        status, body = _patch(dtc, 'd200', alerts)
        self.assertEqual(status, 200, body)
        self.assertEqual(body, {'dtcId': 'd200', 'vehicleId': VID, 'status': 'CLEARED',
                                'idempotent': True, 'alertsCompleted': 0})
        self.assertEqual((alerts.queries, alerts.updates), ([], []))

    def test_alert_raised_after_the_clear_stays_open(self):
        """A recurrence's alert (raised after the clear instant) is not completed: its new
        dtc-history row is ACTIVE, and completing it would hide an active fault from DMS."""
        dtc = _FakeDtc([_r(200)])
        alerts = _FakeAlertsTable([_alert(ALERT_ID), _alert('ALR-LATER', ts=9_999_999_999_999)])
        status, body = _patch(dtc, 'd200', alerts)
        self.assertEqual(status, 200, body)
        self.assertEqual(body['alertsCompleted'], 1)
        self.assertEqual(alerts.item(ALERT_ID)['status'], 'COMPLETED')
        self.assertEqual(alerts.item('ALR-LATER')['status'], 'OPEN')

    def test_constants_are_the_specs(self):
        """The spec's literal strings, so an identical edit to both copies (which the commands
        parity test would accept) still fails here."""
        import dtc_clear
        self.assertEqual(
            (dtc_clear.OPEN_ALERT_STATUSES, dtc_clear.ALERTS_INDEX, dtc_clear.ALERT_COMPLETE_UPDATE,
             dtc_clear.ALERT_COMPLETE_CONDITION, dtc_clear.ALERTS_KEY_CONDITION),
            (('OPEN', 'SCHEDULED', 'IN_PROGRESS'), 'vehicleId-timestamp-index', 'SET #s = :s, updatedAt = :u',
             '#s = :prev AND vehicleId = :v AND dtcCode = :c', 'vehicleId = :v AND #ts <= :t'))

    # ── Row-write failure → 500, no alert write ───────────────────────────────

    def test_row_write_failure_gives_500_and_no_alert_write(self):
        """If the DTC row update fails, the response is 500 and no alert is written."""
        dtc = _FakeDtc([_r(200)])
        dtc.update_item = MagicMock(side_effect=RuntimeError('row boom'))
        alerts = _FakeAlertsTable([_alert(ALERT_ID)])
        status, body = _patch(dtc, 'd200', alerts)
        self.assertEqual(status, 500, body)
        self.assertEqual(alerts.updates, [])

    # ── Alerts after rows, not before ─────────────────────────────────────────

    def test_alerts_completed_after_row_writes_not_before(self):
        """Alert writes only happen after the DTC row writes succeed."""
        call_order = []

        class _TrackingDtcTable(_FakeDtc):
            def update_item(self, **kw):
                call_order.append('dtc_row')
                return super().update_item(**kw)

        class _TrackingAlertsTable(_FakeAlertsTable):
            def update_item(self, **kw):
                call_order.append('alert')
                return super().update_item(**kw)

        dtc = _TrackingDtcTable([_r(200)])
        alerts = _TrackingAlertsTable([_alert(ALERT_ID)])
        status, _ = _patch(dtc, 'd200', alerts)
        self.assertEqual(status, 200)
        dtc_idx = next(i for i, v in enumerate(call_order) if v == 'dtc_row')
        alert_idx = next(i for i, v in enumerate(call_order) if v == 'alert')
        self.assertLess(dtc_idx, alert_idx)


if __name__ == '__main__':
    unittest.main()
