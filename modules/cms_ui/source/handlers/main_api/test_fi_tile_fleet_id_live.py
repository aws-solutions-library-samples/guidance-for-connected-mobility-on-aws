"""Live check T3.1 of spec 2026-10-30-fi-queue-tile-approve: each Action Queue item's
``fleetId`` against real staging DynamoDB. Skipped unless LIVE_TESTS=1.

Every AWS call here is a read: DynamoDB Query/GetItem/Scan (read-only guard installed on the
client), Lambda ListFunctions/GetFunction, and Lambda Invoke of the GET route with synthetic
claims (same pattern as test_fi_activity_page_live.py; reads only, never approve or decline).

    LIVE_TESTS=1 python3 -m pytest test_fi_tile_fleet_id_live.py -k "not Deployed" -v -s
    LIVE_TESTS=1 python3 -m pytest test_fi_tile_fleet_id_live.py -v -s   # after the deploy

Two callers: the car-share fleet operator, and a platform admin on "All fleets" (no fleet
requested, so the request cannot supply the answer).

Oracle: the Finding row itself, read by its key (``GetItem`` on finding_id, projecting
``fleet_id``) — the attribute that is the ``by_fleet`` partition key the route reads by. Every
``view=top`` item's ``fleetId`` must equal it; the car-share operator must see only its fleet;
every admin item's fleet must be a CMS fleet.

* ``TestTileFleetIdOnRealDynamoDB`` runs this checkout's read_queue (read budget raised).
* ``TestDeployedRoute`` invokes the deployed FleetAPIFunction and skips until the deployed
  code carries the field (checked by downloading the function's code zip).

The real approve is not exercised by any script: it writes (books or grounds a vehicle). The
user runs one at the browser check (spec T5.4).
"""
from __future__ import annotations

import base64
import contextlib
import io
import json
import os
import sys
import urllib.request
import zipfile
from datetime import datetime, timezone
from unittest import mock

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get('LIVE_TESTS') != '1', reason='LIVE_TESTS=1 not set'
)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import fi_action_queue as q  # noqa: E402  (stdlib only at import)
from test_fi_action_queue_carshare_live import (  # noqa: E402  (plain helpers, no fixtures)
    FUNCTION_PREFIX, REGION, STAGE,
)

CARSHARE = os.environ.get('LIVE_CARSHARE_FLEET', 'demo-rental-carshare')
SUB = 'fi-tile-fleet-id-live'
CALLERS = {
    'carshare': {'cognito:groups': 'fleet-operator', 'custom:fleetIds': CARSHARE},
    'admin-all-fleets': {'cognito:groups': 'platform-admin'},
}
DEPLOYED_NEEDLE = b'"fleetId": _str(finding.get(FINDINGS_BY_FLEET_PK))'


def _caller(who: str) -> q.Caller:
    if who == 'carshare':
        return q.Caller(groups=frozenset({'fleet-operator'}), fleet_ids=(CARSHARE,),
                        unscoped=False, read_only=False, sub=SUB)
    return q.Caller(groups=frozenset({'platform-admin'}), fleet_ids=(),
                    unscoped=True, read_only=False, sub=SUB)


def _row_fleets(ddb, names: dict, finding_ids: list) -> dict:
    """finding_id -> the row's fleet_id (the by_fleet partition key), read by key."""
    table = ddb.Table(names['findings'])
    out = {}
    for fid in finding_ids:
        item = table.get_item(Key={'finding_id': fid}, ProjectionExpression='fleet_id').get('Item')
        out[fid] = (item or {}).get('fleet_id', '<no row>')
    return out


def _cms_fleet_ids(fleets_table) -> set:
    ids, kw = set(), {'ProjectionExpression': 'fleetId'}
    while True:
        page = fleets_table.scan(**kw)
        ids.update(i['fleetId'] for i in page.get('Items', []) if 'fleetId' in i)
        if 'LastEvaluatedKey' not in page:
            return ids
        kw['ExclusiveStartKey'] = page['LastEvaluatedKey']


def _check(who: str, items: list, ddb, names: dict, fleets_table) -> dict:
    assert items, (who, 'the view returned no items; nothing to check')
    missing = [i['findingId'] for i in items if 'fleetId' not in i]
    assert not missing, (who, 'items without fleetId', missing[:5])
    oracle = _row_fleets(ddb, names, [i['findingId'] for i in items])
    wrong = {i['findingId']: (i['fleetId'], oracle[i['findingId']])
             for i in items if i['fleetId'] != oracle[i['findingId']]}
    assert not wrong, (who, 'fleetId != the row\'s partition (item, row)', dict(list(wrong.items())[:5]))
    fleets = {i['fleetId'] for i in items}
    if who == 'carshare':
        assert fleets == {CARSHARE}, (who, fleets)
    else:
        unknown = fleets - _cms_fleet_ids(fleets_table)
        assert not unknown, (who, 'fleetId names no CMS fleet', unknown)
    return {'items': len(items), 'fleets': sorted(fleets)}


@pytest.fixture(scope='module')
def aws():
    import boto3
    return boto3.session.Session(region_name=REGION)


@pytest.fixture(scope='module')
def ddb():
    """DynamoDB resource with the read-only guard installed."""
    import boto3
    resource = boto3.resource('dynamodb', region_name=REGION)
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    '../../../../../deployment/scripts'))
    import readonly_guard
    readonly_guard.install_on_client(resource.meta.client)
    return resource


@pytest.fixture(scope='module')
def names():
    return q.table_names({'DEPLOYMENT_STAGE': STAGE})


@pytest.fixture(scope='module')
def fleets_table(ddb):
    return ddb.Table(f'cms-{STAGE}-storage-fleets')


def _fleet_api(aws) -> str:
    lam = aws.client('lambda')
    found = [f['FunctionName'] for page in lam.get_paginator('list_functions').paginate()
             for f in page['Functions'] if f['FunctionName'].startswith(FUNCTION_PREFIX)]
    assert len(found) == 1, found
    return found[0]


@pytest.fixture(scope='module')
def field_deployed(aws) -> bool:
    """True when the deployed FleetAPIFunction's code zip carries the fleetId line, False when the zip
    was read and lacks it. Any error reading the zip FAILS (review cycle 2): a skip must mean "not
    deployed yet", never "couldn't look"."""
    fn = aws.client('lambda').get_function(FunctionName=_fleet_api(aws))
    data = urllib.request.urlopen(fn['Code']['Location'], timeout=30).read()  # pre-signed URL
    zf = zipfile.ZipFile(io.BytesIO(data))
    sources = [n for n in zf.namelist() if n.endswith('fi_action_queue.py')]
    assert sources, 'deployed zip has no fi_action_queue.py'
    return any(DEPLOYED_NEEDLE in zf.read(n) for n in sources)


def _local(ddb, names, fleets_table, who: str, query: dict) -> dict:
    tables = {
            'findings_table': ddb.Table(names['findings']),
            'actions_table': ddb.Table(names['actions']),
            'runs_table': ddb.Table(names['runs']),
            'rules_table': ddb.Table(names['rules']),
        }
    factory = q._resource_table_factory(ddb, names['findings'], names['actions'])
    with contextlib.ExitStack() as stack:
        stack.enter_context(mock.patch.object(q, 'READ_BUDGET_SECONDS', 600.0))
        resp = q.read_queue(_caller(who), query, tables, fleets_table,
                            datetime.now(timezone.utc), make_fleet_tables=factory)
    assert resp['statusCode'] == 200, resp['body'][:300]
    body = json.loads(resp['body'])
    assert body['queueState'] == 'data', (who, body.get('queueState'), body.get('reason'))
    return body


class TestTileFleetIdOnRealDynamoDB:
    @pytest.mark.parametrize('who', list(CALLERS))
    def test_view_top_items_name_their_partition(self, who, ddb, names, fleets_table):
        body = _local(ddb, names, fleets_table, who, {'view': 'top'})
        print(f'\n[local {who}]', json.dumps(_check(who, body['items'], ddb, names, fleets_table)))

    def test_admin_page_spans_fleets_each_named(self, ddb, names, fleets_table):
        """Review cycle 2: the top 25 can all come from one fleet, which cannot tell a per-row value from
        one fleet stamped on every item. A 100-item page on all fleets must name two or more fleets."""
        body = _local(ddb, names, fleets_table, 'admin-all-fleets', {'view': 'page', 'limit': '100'})
        result = _check('admin-all-fleets', body['items'], ddb, names, fleets_table)
        print('\n[local admin page]', json.dumps(result))
        assert len(result['fleets']) >= 2, result


class TestDeployedRoute:
    @pytest.mark.parametrize('who', list(CALLERS))
    def test_deployed_view_top_items_name_their_partition(self, who, aws, field_deployed, ddb, names, fleets_table):
        if not field_deployed:
            pytest.skip('deployed FleetAPIFunction does not carry fleetId yet')
        event = {
            'httpMethod': 'GET', 'path': '/api/v1/fleet-intelligence/actions',
            'headers': {}, 'queryStringParameters': {'view': 'top'},
            'pathParameters': None, 'body': None,
            'requestContext': {'authorizer': {'claims': {
                'sub': SUB, 'email': f'{SUB}@example.invalid', **CALLERS[who],
            }}},
        }
        lam = aws.client('lambda')
        resp = lam.invoke(FunctionName=_fleet_api(aws), Payload=json.dumps(event).encode(), LogType='Tail')
        raw = resp['Payload'].read()
        log = base64.b64decode(resp.get('LogResult', '')).decode(errors='replace')
        assert not resp.get('FunctionError'), (resp.get('FunctionError'), raw[:500], log[-1500:])
        out = json.loads(raw)
        assert out['statusCode'] == 200, out['body'][:300]
        body = json.loads(out['body'])
        assert body['queueState'] == 'data', (who, body.get('queueState'), body.get('reason'))
        print(f'\n[deployed {who}]', json.dumps(_check(who, body['items'], ddb, names, fleets_table)))
