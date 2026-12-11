"""GET /campaigns carSync scoping for fleet-operator callers (D7 / T4.0).

An ``all`` row's ``carSync`` map names every car that has checked in; a
fleet-operator should only see VINs that belong to its own fleets.

Three cases:
- operator sees only own VINs
- admin (platform-admin) sees all VINs unchanged
- unknown VIN is dropped from operator's view
"""

import json
import os
import sys
import unittest
from unittest.mock import MagicMock, patch

LAMBDA_DIR = os.path.abspath(os.path.join(os.path.dirname(__file__), '..', 'lambda'))
if LAMBDA_DIR not in sys.path:
    sys.path.insert(0, LAMBDA_DIR)

with patch.dict(os.environ, {
    'SIGNAL_CATALOG_TABLE': 'test-signal-catalog',
    'DATA_SOURCE_CONFIGS_TABLE': 'test-data-sources',
    'MANIFESTS_BUCKET': 'test-manifests',
    'CAMPAIGNS_TABLE': 'test-campaigns',
    'DEPLOYMENT_STAGE': 'test',
}):
    import data_processing_api as api  # noqa: E402

VIN_A = 'MRDN0000000000001'  # belongs to FLEET-A
VIN_B = 'MRDN0000000000002'  # belongs to FLEET-B
VIN_X = 'MRDN0000000000009'  # unknown / no fleet record

# VIN_X resolves to None (not in this dict)
VIN_FLEET = {VIN_A: 'FLEET-A', VIN_B: 'FLEET-B'}

# carSync map carried by the `all` row: one entry per car
CAR_SYNC_MAP = {
    VIN_A: {'syncStatus': 'HEALTHY', 'carSyncSince': 1700000001000},
    VIN_B: {'syncStatus': 'PENDING', 'carSyncSince': 1700000002000},
    VIN_X: {'syncStatus': 'MISSING', 'carSyncSince': 1700000003000},
}

ROWS = [
    {
        'campaignId': 'all-1',
        'campaignName': 'gps',
        'targetArn': 'all',
        'status': 'ACTIVE',
        'carSync': dict(CAR_SYNC_MAP),
    },
    {
        # template row: no carSync; should pass through untouched
        'campaignId': 'tpl-1',
        'campaignName': 'gps',
        'targetArn': 'template',
        'status': 'ACTIVE',
    },
]


def _make_table(rows):
    table = MagicMock()
    table.scan.return_value = {'Items': [dict(r) for r in rows]}
    return table


def _event(groups, fleet_ids=None):
    claims = {'cognito:groups': ','.join(groups), 'sub': 'test-sub'}
    if fleet_ids is not None:
        claims['custom:fleetIds'] = fleet_ids
    return {
        'httpMethod': 'GET',
        'path': '/campaigns',
        'queryStringParameters': {},
        'body': None,
        'requestContext': {'authorizer': {'claims': claims}},
    }


def _call(event, rows=ROWS):
    table = _make_table(rows)
    with patch.object(api, 'campaigns_table', table), \
            patch.object(api, '_lookup_vin_fleet_id', side_effect=VIN_FLEET.get):
        resp = api.handler(event, None)
    return resp['statusCode'], json.loads(resp['body'])


def _all_row(body):
    return next(c for c in body['campaigns'] if c['campaignId'] == 'all-1')


class TestCarSyncScoping(unittest.TestCase):

    def test_operator_sees_only_own_vins(self):
        """Fleet-A operator: carSync contains VIN_A only; VIN_B and VIN_X dropped."""
        status, body = _call(_event(['fleet-operator'], fleet_ids='FLEET-A'))
        self.assertEqual(status, 200, body)
        car_sync = _all_row(body).get('carSync', {})
        self.assertIn(VIN_A, car_sync, 'own VIN must be present')
        self.assertNotIn(VIN_B, car_sync, 'other-fleet VIN must be absent')
        self.assertNotIn(VIN_X, car_sync, 'unknown VIN must be absent')

    def test_admin_sees_all_vins(self):
        """Platform-admin: carSync map returned as-is with every VIN."""
        status, body = _call(_event(['platform-admin']))
        self.assertEqual(status, 200, body)
        car_sync = _all_row(body).get('carSync', {})
        self.assertIn(VIN_A, car_sync)
        self.assertIn(VIN_B, car_sync)
        self.assertIn(VIN_X, car_sync)

    def test_unknown_vin_dropped_for_operator(self):
        """VIN_X has no fleet record; it must not appear in a fleet-operator's carSync."""
        status, body = _call(_event(['fleet-operator'], fleet_ids='FLEET-A'))
        self.assertEqual(status, 200, body)
        self.assertNotIn(VIN_X, _all_row(body).get('carSync', {}))

    def test_row_without_carsync_unchanged(self):
        """An all row with no carSync key is returned intact."""
        rows = [{'campaignId': 'all-2', 'campaignName': 'gps', 'targetArn': 'all', 'status': 'ACTIVE'}]
        status, body = _call(_event(['fleet-operator'], fleet_ids='FLEET-A'), rows=rows)
        self.assertEqual(status, 200, body)
        self.assertNotIn('carSync', body['campaigns'][0])

    def test_non_all_row_carsync_untouched(self):
        """Non-all rows are not modified regardless of whether they carry carSync."""
        # A vehicle: row for VIN_A (in FLEET-A — visible to the FLEET-A caller).
        # Its carSync carries VIN_B (FLEET-B) which the caller cannot see.
        # Mutant T3 (filter carSync on every row type) would strip VIN_B from this
        # row's carSync because VIN_B is not in FLEET-A, exposing the mutant.
        # The correct implementation leaves non-all rows' carSync untouched.
        rows = [
            {
                'campaignId': 'va',
                'campaignName': 'gps',
                'targetArn': f'vehicle:{VIN_A}',   # VIN_A is in FLEET-A → visible
                'status': 'ACTIVE',
                'carSync': {
                    VIN_A: {'syncStatus': 'HEALTHY'},
                    VIN_B: {'syncStatus': 'PENDING'},  # VIN_B is in FLEET-B
                },
            }
        ]
        status, body = _call(_event(['fleet-operator'], fleet_ids='FLEET-A'), rows=rows)
        self.assertEqual(status, 200, body)
        row = body['campaigns'][0]
        # Both VINs must survive: non-all carSync is never filtered
        self.assertIn(VIN_A, row.get('carSync', {}), 'own VIN must be present')
        self.assertIn(VIN_B, row.get('carSync', {}),
                      'other-fleet VIN must NOT be filtered from a non-all row')


if __name__ == '__main__':
    unittest.main()
