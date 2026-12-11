"""PATCH /api/v1/vehicles/{vehicleId}/dtcs/{dtcId} clears every active row of the code.

issues/2026-10-05-remote-clear-misses-legacy-active-rows (option 1)

  * Every row of the dtcId row's code that a reader still counts as active is marked
    CLEARED, not only the row named in the URL. An older active row (legacy, no
    `activeCode`) used to survive and keep the code active in every reader.
  * Rows already cleared keep their record: "Mark cleared" on a CLEARED_REMOTE row no
    longer overwrites the remote clear's clearedBy and attestation.
  * Each write is conditioned on the row's status being what was read; a lost race is
    skipped, not an error.

The DTC table is a small stateful fake (query by partition with the two filters the
route uses, paging, conditional update), so the assertions are on resulting rows.
"""
from __future__ import annotations

import json
import os
import re
import unittest
from unittest.mock import MagicMock, patch

import test_dtc_patch_attestation as tda  # env, stubs and the event helper

index = tda.index

VID = 'VEH-CLR-1'


class _CondFailed(Exception):
    response = {'Error': {'Code': 'ConditionalCheckFailedException'}}


class _FakeDtcTable:
    def __init__(self, rows, page_size=1000):
        self.rows = [dict(r) for r in rows]
        self.page_size = page_size
        self.queries, self.updates = [], []
        self.before_update = None

    def query(self, **kw):
        self.queries.append(kw)
        vals, names = kw['ExpressionAttributeValues'], kw.get('ExpressionAttributeNames', {})
        assert kw['KeyConditionExpression'] == 'vehicleId = :v'
        rows = sorted((r for r in self.rows if r['vehicleId'] == vals[':v']),
                      key=lambda r: r['timestamp'], reverse=not kw.get('ScanIndexForward', True))
        start = (kw.get('ExclusiveStartKey') or {}).get('__i', 0)
        page = rows[start:start + self.page_size]
        filt = kw.get('FilterExpression')
        if filt == 'dtcId = :d':
            page = [r for r in page if r.get('dtcId') == vals[':d']]
        elif filt == '#c = :c':
            assert names == {'#c': 'code'}
            page = [r for r in page if r.get('code') == vals[':c']]
        else:
            raise AssertionError(f'unexpected filter {filt!r}')
        out = {'Items': [dict(r) for r in page]}
        if start + self.page_size < len(rows):
            out['LastEvaluatedKey'] = {'__i': start + self.page_size}
        return out

    def update_item(self, **kw):
        if self.before_update:
            hook, self.before_update = self.before_update, None
            hook(self)
        self.updates.append(kw)
        key = kw['Key']
        row = next(r for r in self.rows if r['vehicleId'] == key['vehicleId'] and r['timestamp'] == key['timestamp'])
        vals, names = kw['ExpressionAttributeValues'], kw['ExpressionAttributeNames']
        cond = kw.get('ConditionExpression')
        if cond == '#s = :prev':
            if row.get(names['#s']) != vals[':prev']:
                raise _CondFailed()
        elif cond == 'attribute_not_exists(#s)':
            if names['#s'] in row:
                raise _CondFailed()
        else:
            raise AssertionError(f'unconditional write: {cond!r}')
        expr = kw['UpdateExpression']
        m = re.fullmatch(r'SET (.*) REMOVE activeCode', expr)
        assert m, expr
        for part in m.group(1).split(', '):
            attr, ph = part.split(' = ')
            row[names.get(attr, attr)] = vals[ph]
        row.pop('activeCode', None)
        return {}

    def row(self, ts):
        return next(r for r in self.rows if r['timestamp'] == ts)


def _r(ts, code='P0420', status='ACTIVE', dtc_id=None, **extra):
    row = {'vehicleId': VID, 'timestamp': ts, 'code': code, 'status': status, 'dtcId': dtc_id or f'd{ts}'}
    if status == 'ACTIVE' and extra.pop('active_code', True):
        row['activeCode'] = code
    row.update(extra)
    return row


def _patch(table, dtc_id, body=None, vehicles=None, alerts_table=None):
    vehicles_table = MagicMock()
    vehicles_table.get_item.return_value = {'Item': {'vehicleId': VID, 'fleetId': 'FLEET-X'}}
    _default_alerts = MagicMock()
    _default_alerts.query.return_value = {'Items': []}
    stage = os.environ.get('DEPLOYMENT_STAGE', 'prod')
    alerts_name = os.environ.get(
        'MAINTENANCE_ALERTS_TABLE_NAME', f'cms-{stage}-storage-maintenance-alerts'
    )

    def _table_factory(name):
        if name == os.environ['VEHICLES_TABLE_NAME']:
            return vehicles_table
        if name == alerts_name:
            return alerts_table if alerts_table is not None else _default_alerts
        return table

    dyn = MagicMock()
    dyn.Table.side_effect = _table_factory
    with patch.object(index, 'dynamodb', dyn):
        resp = index.handler(tda._patch_event(VID, dtc_id, body or {}), {})
    return resp['statusCode'], json.loads(resp['body'])


class TestEveryActiveRowOfTheCode(unittest.TestCase):
    def test_an_older_active_row_of_the_code_is_cleared_too(self):
        t = _FakeDtcTable([_r(100, active_code=False), _r(200), _r(300, code='P0171')])
        status, body = _patch(t, 'd200', {'clearedAttestation': {'text': 'fixed'}})
        self.assertEqual(status, 200, body)
        self.assertEqual((body['status'], body['rowsCleared']), ('CLEARED', 2))
        for ts in (100, 200):
            row = t.row(ts)
            self.assertEqual(row['status'], 'CLEARED')
            self.assertEqual(row['clearedBy'], 'operator@example.com')
            self.assertEqual(row['clearedAttestation']['user_email'], 'operator@example.com')
            self.assertNotIn('activeCode', row)
        self.assertEqual((t.row(300)['status'], t.row(300)['activeCode']), ('ACTIVE', 'P0171'))

    def test_mark_cleared_keeps_a_remote_clear_record(self):
        remote = {'clearedBy': 'issuer@example.com', 'clearedAt': 1790000000000,
                  'clearedAttestation': {'user_email': 'issuer@example.com', 'text': 'remote'}}
        t = _FakeDtcTable([_r(100, active_code=False), _r(200, status='CLEARED_REMOTE', **remote)])
        status, body = _patch(t, 'd200')
        self.assertEqual(status, 200, body)
        self.assertEqual((body['status'], body['rowsCleared']), ('CLEARED_REMOTE', 1))
        kept = t.row(200)
        self.assertEqual(kept['status'], 'CLEARED_REMOTE')
        for k, v in remote.items():
            self.assertEqual(kept[k], v, k)
        self.assertNotIn('clearedDate', kept)
        self.assertEqual(t.row(100)['status'], 'CLEARED')

    def test_nothing_active_left_is_idempotent_and_writes_nothing(self):
        for status_name in ('CLEARED_REMOTE', 'CLEARED', 'RESOLVED'):
            t = _FakeDtcTable([_r(100, status='CLEARED', clearedDate='x'), _r(200, status=status_name)])
            status, body = _patch(t, 'd200')
            self.assertEqual(status, 200, body)
            # alertsCompleted: the idempotent path also completes the code's open
            # alerts (none here); spec 2026-11-12-dtc-clear-completes-alert.
            self.assertEqual(body, {'dtcId': 'd200', 'vehicleId': VID, 'status': status_name,
                                    'idempotent': True, 'alertsCompleted': 0})
            self.assertEqual(t.updates, [])

    def test_a_row_the_readers_count_cleared_is_not_rewritten(self):
        t = _FakeDtcTable([_r(100, active_code=False, resetAt='2026-01-01'), _r(200)])
        _patch(t, 'd200')
        self.assertEqual(t.row(100)['status'], 'ACTIVE')  # resetAt: already cleared to every reader
        self.assertNotIn('clearedDate', t.row(100))

    def test_every_page_of_the_partition_is_read(self):
        rows = [_r(i, code='B0001', status='CLEARED') for i in range(1, 30)]
        rows += [_r(5000, active_code=False), _r(9000)]
        t = _FakeDtcTable(rows, page_size=2)
        _, body = _patch(t, 'd9000')
        self.assertEqual(body['rowsCleared'], 2)
        self.assertEqual(t.row(5000)['status'], 'CLEARED')
        code_queries = [q for q in t.queries if q.get('FilterExpression') == '#c = :c']
        self.assertGreater(len(code_queries), 10)
        self.assertTrue(all(q.get('ConsistentRead') for q in code_queries))

    def test_a_row_that_changed_since_the_read_is_left_alone(self):
        t = _FakeDtcTable([_r(100, active_code=False), _r(200)])

        def concurrent_remote_clear(table):
            r = table.row(100)
            r.update(status='CLEARED_REMOTE', clearedBy='issuer@example.com')

        t.before_update = concurrent_remote_clear
        status, body = _patch(t, 'd200')
        self.assertEqual(status, 200, body)
        self.assertEqual(body['rowsCleared'], 1)
        self.assertEqual((t.row(100)['status'], t.row(100)['clearedBy']), ('CLEARED_REMOTE', 'issuer@example.com'))
        self.assertEqual(t.row(200)['status'], 'CLEARED')

    def test_other_write_errors_are_500(self):
        t = _FakeDtcTable([_r(200)])
        t.update_item = MagicMock(side_effect=RuntimeError('boom'))
        status, _ = _patch(t, 'd200')
        self.assertEqual(status, 500)

    def test_a_row_with_no_status_is_cleared(self):
        """W3 (review cycle 1): no `status` reads as active to every reader; the write is
        conditioned on the status still being absent."""
        legacy = _r(100, active_code=False)
        legacy.pop('status')
        t = _FakeDtcTable([legacy, _r(200)])
        _, body = _patch(t, 'd200')
        self.assertEqual(body['rowsCleared'], 2)
        self.assertEqual(t.row(100)['status'], 'CLEARED')
        cond = [u['ConditionExpression'] for u in t.updates if u['Key']['timestamp'] == 100]
        self.assertEqual(cond, ['attribute_not_exists(#s)'])

    def test_a_row_without_a_code_clears_only_itself(self):
        row = _r(200)
        row.pop('code')
        t = _FakeDtcTable([row, _r(100, active_code=False)])
        _, body = _patch(t, 'd200')
        self.assertEqual(body['rowsCleared'], 1)
        self.assertEqual(t.row(100)['status'], 'ACTIVE')
        self.assertEqual(t.row(200)['status'], 'CLEARED')


if __name__ == '__main__':
    unittest.main()
