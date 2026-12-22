# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""PATCH route prints one EMF line when alert completion had errors (spec 2026-11-12-alert-completion-followons).

Route harness from test_dtc_clear_completes_alert.py. Every test reads the route's real stdout
(the real emitter, no patch), with DEPLOYMENT_STAGE set to a non-default value so the Stage
dimension is checked against the stage, not the 'prod' fallback.

Pinned, on both the active and the idempotent path:
  - a failed alert write prints exactly one EMF line: the exact CloudWatchMetrics directive,
    Stage = DEPLOYMENT_STAGE, writer 'main_api', value = alertCompletionErrors;
  - a clear that completes an alert without error prints no EMF line;
  - the response is the same with and without the metric, and when json.dumps raises inside
    the emitter.

Review cycle 1 (W1, W2) found the earlier version patched the emitter, ran clean clears with no
alert, and compared Stage with the default; mutants "value = errors + completed" and "Stage
hardcoded 'prod'" passed it.

Run from this directory: python3 -m pytest test_dtc_clear_alert_metric_route.py -q
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import unittest
from unittest.mock import MagicMock, patch

import test_dtc_patch_attestation as tda
from test_dtc_clear_every_active_row import _FakeDtcTable

import dtc_clear

index = tda.index

VID = 'VEH-METRIC-1'
CODE = 'P0420'
STAGE = 'teststage'
_DIRECTIVE = [{
    'Namespace': 'CMS/DtcClear',
    'Dimensions': [['Stage']],
    'Metrics': [{'Name': 'AlertCompletionFailed', 'Unit': 'Count'}],
}]


class _OtherError(Exception):
    response = {'Error': {'Code': 'InternalServerError'}}


class _FakeAlerts:
    """Alerts fake: `n` OPEN alerts of CODE; update_item fails (non-conditional) when `fail`."""

    def __init__(self, n=1, fail=True):
        self.n, self.fail, self.updates = n, fail, []

    def query(self, **kw):
        return {'Items': [{'alertId': f'a{i}', 'vehicleId': VID, 'dtcCode': CODE,
                           'status': 'OPEN', 'timestamp': 1_000 + i} for i in range(self.n)]}

    def update_item(self, **kw):
        if self.fail:
            raise _OtherError('write fail')
        self.updates.append(kw)
        return {}


def _active(ts):
    return {'vehicleId': VID, 'timestamp': ts, 'code': CODE, 'status': 'ACTIVE',
            'dtcId': f'd{ts}', 'activeCode': CODE}


def _cleared(ts):
    return {'vehicleId': VID, 'timestamp': ts, 'code': CODE, 'status': 'CLEARED',
            'dtcId': f'd{ts}', 'clearedDate': '2024-01-01T00:00:00+00:00'}


def _patch(dtc_rows, alerts):
    """Invoke the PATCH route with DEPLOYMENT_STAGE=STAGE; returns (status, body, stdout)."""
    dtc_table = _FakeDtcTable(dtc_rows)
    vehicles_table = MagicMock()
    vehicles_table.get_item.return_value = {'Item': {'vehicleId': VID, 'fleetId': 'FLEET-X'}}
    out = io.StringIO()
    with patch.dict(os.environ, {'DEPLOYMENT_STAGE': STAGE}):
        os.environ.pop('MAINTENANCE_ALERTS_TABLE_NAME', None)
        alerts_name = f'cms-{STAGE}-storage-maintenance-alerts'
        vehicles_name = os.environ['VEHICLES_TABLE_NAME']

        def _table(name):
            if name == vehicles_name:
                return vehicles_table
            if name == alerts_name:
                return alerts
            return dtc_table

        dyn = MagicMock()
        dyn.Table.side_effect = _table
        with patch.object(index, 'dynamodb', dyn), contextlib.redirect_stdout(out):
            resp = index.handler(tda._patch_event(VID, 'd200', {}), {})
    return resp['statusCode'], json.loads(resp['body']), out.getvalue()


def _emf(stdout):
    return [json.loads(ln) for ln in stdout.splitlines() if ln.strip().startswith('{') and '"_aws"' in ln]


def _without_instant(body):
    return {k: v for k, v in body.items() if k != 'clearedDate'}


class _Paths:
    """Shared cases; `rows` selects the path (an ACTIVE row → active; only CLEARED → idempotent)."""

    rows = None
    idempotent = None

    def _call(self, alerts):
        status, body, stdout = _patch(self.rows(), alerts)
        self.assertEqual(status, 200, body)
        self.assertEqual(bool(body.get('idempotent')), self.idempotent, body)
        return body, stdout

    def test_a_failed_alert_write_prints_one_record_for_this_stage(self):
        body, stdout = self._call(_FakeAlerts(n=1, fail=True))
        recs = _emf(stdout)
        self.assertEqual(len(recs), 1, stdout)
        rec = recs[0]
        self.assertEqual(rec['_aws']['CloudWatchMetrics'], _DIRECTIVE)
        self.assertEqual(rec['Stage'], STAGE)
        self.assertEqual(rec['writer'], 'main_api')
        self.assertEqual(rec['AlertCompletionFailed'], 1)
        self.assertEqual(body['alertCompletionErrors'], 1)

    def test_the_value_is_the_number_of_failed_writes(self):
        body, stdout = self._call(_FakeAlerts(n=2, fail=True))
        recs = _emf(stdout)
        self.assertEqual([r['AlertCompletionFailed'] for r in recs], [2])
        self.assertEqual(body['alertCompletionErrors'], 2)

    def test_a_clear_that_completes_an_alert_prints_no_record(self):
        alerts = _FakeAlerts(n=1, fail=False)
        body, stdout = self._call(alerts)
        self.assertEqual(body['alertsCompleted'], 1)
        self.assertEqual(len(alerts.updates), 1)
        self.assertNotIn('alertCompletionErrors', body)
        self.assertEqual(_emf(stdout), [])
        self.assertNotIn('"_aws"', stdout)

    def test_the_response_is_the_same_without_the_metric(self):
        with_metric, _ = self._call(_FakeAlerts(n=1, fail=True))
        with patch.object(dtc_clear, 'emit_alert_completion_failed', lambda *a, **k: None):
            without, stdout = self._call(_FakeAlerts(n=1, fail=True))
        self.assertEqual(_emf(stdout), [])
        self.assertEqual(_without_instant(with_metric), _without_instant(without))

    def test_a_raising_dumps_inside_the_emitter_leaves_the_response(self):
        real_dumps = json.dumps
        expected, _ = self._call(_FakeAlerts(n=1, fail=True))

        def dumps(obj, *a, **k):
            if isinstance(obj, dict) and '_aws' in obj:
                raise TypeError('x')
            return real_dumps(obj, *a, **k)

        with patch.object(dtc_clear.json, 'dumps', side_effect=dumps):
            body, stdout = self._call(_FakeAlerts(n=1, fail=True))
        self.assertEqual(_emf(stdout), [])
        self.assertEqual(_without_instant(body), _without_instant(expected))


class TestActivePath(_Paths, unittest.TestCase):
    idempotent = False

    @staticmethod
    def rows():
        return [_active(200)]


class TestIdempotentPath(_Paths, unittest.TestCase):
    idempotent = True

    @staticmethod
    def rows():
        return [_cleared(200)]
