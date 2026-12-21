"""GET /campaigns and /campaigns/collection-scheme read scope.

issues/2026-09-20-get-campaigns-returns-all-tenants-rows (user decision 2026-10-05):
platform-admin, connected-services and fleet-viewer read every row; a fleet-operator
reads OEM templates plus assignments that target its own fleets or vehicles, never
another fleet's. Each branch also reads every page (it read one).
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

VIN_A, VIN_B, VIN_X = 'MRDN0000000000001', 'MRDN0000000000002', 'MRDN0000000000009'
VIN_FLEET = {VIN_A: 'FLEET-A', VIN_B: 'FLEET-B'}  # VIN_X resolves to nothing

ROWS = [
    {'campaignId': 'tpl-oem', 'campaignName': 'gps', 'targetArn': 'template', 'owner': 'oem', 'status': 'ACTIVE'},
    {'campaignId': 'tpl-legacy', 'campaignName': 'old', 'targetArn': 'template', 'status': 'ACTIVE'},
    {'campaignId': 'tpl-b', 'campaignName': 'b-own', 'targetArn': 'template', 'owner': 'fleet:FLEET-B', 'status': 'ACTIVE'},
    {'campaignId': 'tpl-a', 'campaignName': 'a-own', 'targetArn': 'template', 'owner': 'fleet:FLEET-A', 'status': 'ACTIVE'},
    {'campaignId': 'all', 'campaignName': 'gps', 'targetArn': 'all', 'owner': 'oem', 'status': 'ACTIVE'},
    {'campaignId': 'fa', 'campaignName': 'gps', 'targetArn': 'fleet:FLEET-A', 'owner': 'platform', 'status': 'ACTIVE'},
    {'campaignId': 'fb', 'campaignName': 'gps', 'targetArn': 'fleet:FLEET-B', 'owner': 'platform', 'status': 'ACTIVE'},
    {'campaignId': 'va', 'campaignName': 'gps', 'targetArn': f'vehicle:{VIN_A}', 'owner': 'oem', 'status': 'ACTIVE'},
    # Owned by fleet A but targeting a vehicle now in fleet B: by target, not owner.
    {'campaignId': 'vb', 'campaignName': 'gps', 'targetArn': f'vehicle:{VIN_B}', 'owner': 'fleet:FLEET-A', 'status': 'ACTIVE'},
    {'campaignId': 'vx', 'campaignName': 'gps', 'targetArn': f'vehicle:{VIN_X}', 'owner': 'oem', 'status': 'ACTIVE'},
    {'campaignId': 'odd', 'campaignName': 'gps', 'targetArn': 'something-else', 'owner': 'oem', 'status': 'ACTIVE'},
]
OPERATOR_SEES = {'tpl-oem', 'tpl-legacy', 'tpl-a', 'all', 'fa', 'va'}


class _Campaigns:
    """Answers scan/query/get_item, two rows per page."""

    def __init__(self, rows):
        self.rows = rows
        self.scan = MagicMock(side_effect=lambda **kw: self._page(self._match(kw), kw))
        self.query = MagicMock(side_effect=lambda **kw: self._page(self._match(kw), kw))
        self.get_item = MagicMock(side_effect=lambda Key: (
            {'Item': dict(r)} if (r := next((r for r in self.rows if r['campaignId'] == Key['campaignId']), None)) else {}))

    def _match(self, kw):
        vals = kw.get('ExpressionAttributeValues') or {}
        if kw.get('IndexName') == 'targetArn-index':
            return [r for r in self.rows if r['targetArn'] == vals[':t']]
        if kw.get('IndexName') == 'status-index':
            return [r for r in self.rows if r['status'] == vals[':s']]
        if 'FilterExpression' in kw:
            return [r for r in self.rows if r['campaignName'] == vals[':n']]
        return list(self.rows)

    @staticmethod
    def _page(rows, kw):
        start = (kw.get('ExclusiveStartKey') or {}).get('i', 0)
        out = {'Items': [dict(r) for r in rows[start:start + 2]]}
        if start + 2 < len(rows):
            out['LastEvaluatedKey'] = {'i': start + 2}
        return out


def _event(groups, query=None, fleet_ids=None, path='/campaigns'):
    claims = {'aud': 'cs-portal-client-test', 'token_use': 'id', 'cognito:groups': ','.join(groups), 'sub': 'test-sub'}
    if fleet_ids is not None:
        claims['custom:fleetIds'] = fleet_ids
    return {'httpMethod': 'GET', 'path': path, 'queryStringParameters': query or {}, 'body': None,
            'requestContext': {'authorizer': {'claims': claims}}}


def _call(event, rows=ROWS):
    table = _Campaigns(rows)
    with patch.object(api, 'campaigns_table', table), \
            patch.object(api, '_status_ddb', None), \
            patch.object(api, '_lookup_vin_fleet_id', side_effect=VIN_FLEET.get) as lookup:
        resp = api.handler(event, None)
    return resp['statusCode'], json.loads(resp['body']), table, lookup


def _ids(body):
    return {c['campaignId'] for c in body['campaigns']}


class TestUnscopedReaders(unittest.TestCase):
    def test_admin_connected_services_and_viewer_read_every_row_on_every_page(self):
        for groups in (['platform-admin'], ['connected-services'], ['fleet-viewer']):
            with self.subTest(groups=groups):
                status, body, table, lookup = _call(_event(groups))
                self.assertEqual(status, 200, body)
                self.assertEqual(_ids(body), {r['campaignId'] for r in ROWS})
                self.assertEqual(table.scan.call_count, 6)  # 11 rows, pages of 2
                lookup.assert_not_called()


class TestFleetOperator(unittest.TestCase):
    def test_sees_oem_templates_and_its_own_fleets_and_vehicles_only(self):
        status, body, _, _ = _call(_event(['fleet-operator'], fleet_ids='FLEET-A'))
        self.assertEqual(status, 200, body)
        self.assertEqual(_ids(body), OPERATOR_SEES)
        self.assertEqual(body['count'], len(OPERATOR_SEES))
        text = json.dumps(body)
        for hidden in ('FLEET-B', VIN_B, VIN_X, 'b-own'):
            self.assertNotIn(hidden, text)

    def test_a_viewer_who_is_also_an_operator_is_scoped(self):
        _, body, _, _ = _call(_event(['fleet-viewer', 'fleet-operator'], fleet_ids='FLEET-A'))
        self.assertEqual(_ids(body), OPERATOR_SEES)

    def test_two_fleets_see_both(self):
        _, body, _, _ = _call(_event(['fleet-operator'], fleet_ids='FLEET-A,FLEET-B'))
        self.assertEqual(_ids(body), OPERATOR_SEES | {'tpl-b', 'fb', 'vb'})

    def test_every_branch_is_scoped(self):
        cases = [
            ({'vehicle': VIN_B}, set()),
            ({'vehicle': VIN_A}, {'va'}),
            ({'status': 'ACTIVE'}, OPERATOR_SEES),
            ({'name': 'gps'}, {'tpl-oem', 'all', 'fa', 'va'}),
        ]
        for query, want in cases:
            with self.subTest(query=query):
                status, body, _, _ = _call(_event(['fleet-operator'], query=query, fleet_ids='FLEET-A'))
                self.assertEqual(status, 200, body)
                self.assertEqual(_ids(body), want)

    def test_the_vehicle_branch_reads_every_page(self):
        rows = [dict(ROWS[7], campaignId=f'va{i}') for i in range(5)]
        _, body, table, _ = _call(_event(['fleet-operator'], query={'vehicle': VIN_A}, fleet_ids='FLEET-A'), rows=rows)
        self.assertEqual(_ids(body), {f'va{i}' for i in range(5)})
        self.assertEqual(table.query.call_count, 3)

    def test_no_fleet_is_refused(self):
        for fleet_ids in (None, '', ' , '):
            with self.subTest(fleet_ids=fleet_ids):
                status, _, table, _ = _call(_event(['fleet-operator'], fleet_ids=fleet_ids))
                self.assertEqual(status, 403)
                table.scan.assert_not_called()

    def test_each_vin_is_resolved_once(self):
        rows = ROWS + [dict(ROWS[7], campaignId='va2')]
        _, body, _, lookup = _call(_event(['fleet-operator'], fleet_ids='FLEET-A'), rows=rows)
        self.assertIn('va2', _ids(body))
        self.assertEqual(sorted(c.args[0] for c in lookup.call_args_list), sorted([VIN_A, VIN_B, VIN_X]))


class TestCollectionScheme(unittest.TestCase):
    def _scheme(self, campaign_id, groups, fleet_ids=None):
        ev = _event(groups, query={'name': campaign_id}, fleet_ids=fleet_ids, path='/campaigns/collection-scheme')
        with patch.object(api, 'signal_catalog_table', MagicMock()):
            return _call(ev)

    def test_operator_gets_404_for_a_row_it_may_not_list(self):
        for cid in ('fb', 'vb', 'tpl-b'):
            with self.subTest(cid=cid):
                status, body, _, _ = self._scheme(cid, ['fleet-operator'], 'FLEET-A')
                self.assertEqual(status, 404, body)

    def test_operator_without_a_fleet_is_refused_before_any_read(self):
        # Review cycle 3: 403 for an existing and a missing id alike.
        for cid in ('fb', 'no-such-id'):
            with self.subTest(cid=cid):
                status, _, table, _ = self._scheme(cid, ['fleet-operator'], '')
                self.assertEqual(status, 403)
                table.get_item.assert_not_called()

    def test_operator_reads_a_visible_row_and_admin_reads_any(self):
        self.assertEqual(self._scheme('va', ['fleet-operator'], 'FLEET-A')[0], 200)
        self.assertEqual(self._scheme('fb', ['platform-admin'])[0], 200)


if __name__ == '__main__':
    unittest.main()


# prompt 302: connected-services grants need a CS-portal ID token; claims above carry its aud.
import os as _p302_os  # noqa: E402
from unittest.mock import patch as _p302_patch  # noqa: E402

_CS_PORTAL_ENV = _p302_patch.dict(_p302_os.environ, {'CS_PORTAL_CLIENT_ID': 'cs-portal-client-test'})


def setUpModule():
    _CS_PORTAL_ENV.start()


def tearDownModule():
    _CS_PORTAL_ENV.stop()
