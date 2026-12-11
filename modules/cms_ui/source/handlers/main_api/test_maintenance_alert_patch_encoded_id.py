"""PATCH /api/v1/maintenance-alerts/{alertId} with the id percent-encoded, as browsers send it.

issues/2026-12-09-alert-patch-pipe-id-not-decoded

Alert ids of the form ``vehicleId|<ts>|code|severity`` (UDS path since 2026-10-06, catalog
rules since 2026-12-09) reach main_api as ``...%7C...%7C...``: Chrome encodes ``|`` and API
Gateway passes ``event.path`` undecoded. The route used the raw segment as the DynamoDB key,
so the conditional update matched nothing and Schedule Service answered 404 on every such
alert (live, 2026-12-09 14:38Z). The route now decodes the segment once before the scope read
and the write; a raw ``|`` (scripts, direct invokes) and UUID ids are unchanged.

Harness: ``test_fleet_scope_second_pass``'s tables and claims (imported as a module).
"""

from __future__ import annotations

import json
import os
import unittest
from unittest.mock import patch

import test_fleet_scope_second_pass as fs2

index = fs2.index

OWN = 'VEH-A-1|1796826709757|C2206|CRITICAL'
OTHER = 'VEH-B-1|1796826709757|C2206|CRITICAL'
UUID = '8ff70503-bbf4-4cd2-a8c8-2757e7d3e9d5'


def _enc(alert_id):
    return alert_id.replace('|', '%7C')


def _call(raw_path_id, claims, status_value='SCHEDULED', conditional_miss=False):
    tables = fs2._Tables()
    tables.maint.items = fs2.MAINT + [
        {'alertId': OWN, 'vehicleId': 'VEH-A-1', 'severity': 'CRITICAL', 'status': 'OPEN', 'timestamp': 2_000},
        {'alertId': OTHER, 'vehicleId': 'VEH-B-1', 'severity': 'CRITICAL', 'status': 'OPEN', 'timestamp': 2_001},
        {'alertId': UUID, 'vehicleId': 'VEH-A-1', 'severity': 'LOW', 'status': 'OPEN', 'timestamp': 2_002},
    ]
    if conditional_miss:
        from botocore.exceptions import ClientError
        tables.maint.update_item.side_effect = ClientError(
            {'Error': {'Code': 'ConditionalCheckFailedException', 'Message': 'x'}}, 'UpdateItem')
    event = {
        'httpMethod': 'PATCH', 'path': f'/api/v1/maintenance-alerts/{raw_path_id}',
        'body': json.dumps({'status': status_value}),
        'requestContext': {'authorizer': {'claims': claims}},
        'queryStringParameters': {}, 'pathParameters': None, 'headers': {},
    }
    with patch.dict(os.environ, fs2.ENV), patch.object(index, 'dynamodb', tables.dynamo()), \
            patch.object(index, '_get_redis', return_value=None):
        resp = index.handler(event, {})
    return resp['statusCode'], json.loads(resp['body']), tables


def _written_key(tables):
    return tables.maint.update_item.call_args.kwargs['Key']['alertId']


class TestEncodedAlertIdPatch(unittest.TestCase):
    def test_admin_encoded_pipe_id_updates_the_decoded_alert(self):
        status, body, t = _call(_enc(OWN), fs2.ADMIN)
        self.assertEqual(status, 200, body)
        self.assertEqual(_written_key(t), OWN)
        self.assertEqual(body, {'alertId': OWN, 'status': 'SCHEDULED'})

    def test_raw_pipe_id_still_works(self):
        # Scripts and direct Lambda invokes put the raw `|` in the path.
        status, body, t = _call(OWN, fs2.ADMIN)
        self.assertEqual(status, 200, body)
        self.assertEqual(_written_key(t), OWN)

    def test_uuid_id_unchanged(self):
        status, body, t = _call(UUID, fs2.ADMIN)
        self.assertEqual(status, 200, body)
        self.assertEqual(_written_key(t), UUID)

    def test_scoped_operator_encoded_id_on_own_fleet_alert(self):
        # The scope read must use the decoded id too: with the raw segment it finds no
        # alert and a scoped caller is refused 403 on their own fleet's alert.
        status, body, t = _call(_enc(OWN), fs2.OPERATOR_A)
        self.assertEqual(status, 200, body)
        read_keys = [c.kwargs['Key']['alertId'] for c in t.maint.get_item.call_args_list]
        self.assertEqual(read_keys, [OWN])
        self.assertEqual(_written_key(t), OWN)

    def test_scoped_operator_encoded_id_on_other_fleet_alert_refused(self):
        status, body, t = _call(_enc(OTHER), fs2.OPERATOR_A)
        self.assertEqual(status, 403, body)
        t.maint.update_item.assert_not_called()

    def test_unknown_encoded_id_is_404_naming_the_decoded_id(self):
        status, body, t = _call(_enc('VEH-A-1|1|NOPE|LOW'), fs2.ADMIN, conditional_miss=True)
        self.assertEqual(status, 404, body)
        self.assertEqual(body['error'], 'Maintenance alert VEH-A-1|1|NOPE|LOW not found')
        self.assertEqual(t.maint.update_item.call_args.kwargs['ConditionExpression'], 'attribute_exists(alertId)')

    def test_decoded_once_only(self):
        # `%257C` is an id containing a literal `%7C`; one decode gives that, not `|`.
        status, _, t = _call('VEH-A-1%257C1', fs2.ADMIN)
        self.assertEqual(status, 200)
        self.assertEqual(_written_key(t), 'VEH-A-1%7C1')

    def test_plus_is_a_literal_in_a_path(self):
        # Path decoding, not form decoding: `+` stays `+` (unquote_plus would make it a space).
        status, _, t = _call('VEH-A-1%7C1+2', fs2.ADMIN)
        self.assertEqual(status, 200)
        self.assertEqual(_written_key(t), 'VEH-A-1|1+2')

    def test_status_allowlist_still_applies_to_encoded_ids(self):
        status, body, t = _call(_enc(OWN), fs2.ADMIN, status_value='RESOLVED')
        self.assertEqual(status, 400, body)
        t.maint.update_item.assert_not_called()


if __name__ == '__main__':
    unittest.main()
