"""Live checks for the FI Action Queue reads against AVX's real staging tables.

AVX spec 2026-10-02-fi-action-queue-stage-a, Group 5. Skipped unless LIVE_TESTS=1.

    LIVE_TESTS=1 python3 -m pytest test_fi_action_queue_live.py -v

Every AWS call here is a read. What these reach that the stubbed tests cannot:

1. The real tables' key schemas and GSIs match the names `fi_action_queue` reads
   (contract § 7). A stub accepts any index name; DynamoDB does not.
2. `read_queue` against the real tables, for a real CMS fleet that holds Agent 2
   health Findings, returns them as informational items with their stored
   `computed_at`, and the read for a different fleet does not.
3. The run-records table answers for the health and evaluator components.

The deployed route, under the Lambda's own role and through API Gateway with real
tokens, is checked by `deployment/scripts/live_verify_fi_action_queue.py` after a
deploy.
"""
from __future__ import annotations

import json
import os
import sys
from datetime import datetime, timezone

import pytest

pytestmark = pytest.mark.skipif(os.environ.get('LIVE_TESTS') != '1', reason='LIVE_TESTS=1 not set')

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

REGION = os.environ.get('LIVE_AWS_REGION', 'us-west-2')
STAGE = os.environ.get('LIVE_STAGE', 'staging')


@pytest.fixture(scope='module')
def q():
    import fi_action_queue
    return fi_action_queue


@pytest.fixture(scope='module')
def ddb():
    import boto3
    return boto3.resource('dynamodb', region_name=REGION)


@pytest.fixture(scope='module')
def names(q):
    return q.table_names({'DEPLOYMENT_STAGE': STAGE})


def _describe(ddb, name):
    return ddb.meta.client.describe_table(TableName=name)['Table']


def _keys(schema):
    return tuple(next((k['AttributeName'] for k in schema if k['KeyType'] == t), None) for t in ('HASH', 'RANGE'))


def _gsi(table, index):
    for g in table.get('GlobalSecondaryIndexes') or []:
        if g['IndexName'] == index:
            assert g['Projection']['ProjectionType'] == 'ALL', index
            return _keys(g['KeySchema'])
    pytest.fail(f"{table['TableName']} has no GSI {index}")


def test_real_key_schemas_match_what_cms_reads(q, ddb, names):
    assert _gsi(_describe(ddb, names['findings']), q.FINDINGS_BY_FLEET_INDEX) == (q.FINDINGS_BY_FLEET_PK, None)
    assert _gsi(_describe(ddb, names['actions']), q.ACTIONS_BY_FLEET_INDEX) == \
        (q.ACTIONS_BY_FLEET_PK, q.ACTIONS_BY_FLEET_SK)
    assert _keys(_describe(ddb, names['runs'])['KeySchema']) == (q.RUNS_PK, q.RUNS_SK)
    assert _keys(_describe(ddb, names['rules'])['KeySchema']) == (q.RULES_PK, q.RULES_SK)
    assert _keys(_describe(ddb, names['findings'])['KeySchema']) == ('finding_id', None)


@pytest.fixture(scope='module')
def tables(ddb, names):
    return {'findings_table': ddb.Table(names['findings']), 'actions_table': ddb.Table(names['actions']),
            'runs_table': ddb.Table(names['runs']), 'rules_table': ddb.Table(names['rules'])}


@pytest.fixture(scope='module')
def fleets_with_health(ddb, names):
    """CMS fleets, split into ones with Agent 2 fleet Findings and ones without."""
    def every_page(call, **kwargs):
        out = []
        while True:
            page = call(**kwargs)
            out.extend(page.get('Items', []))
            if 'LastEvaluatedKey' not in page:
                return out
            kwargs['ExclusiveStartKey'] = page['LastEvaluatedKey']

    fleets = [i['fleetId'] for i in every_page(ddb.Table(f'cms-{STAGE}-storage-fleets').scan,
                                                ProjectionExpression='fleetId')]
    table = ddb.Table(names['findings'])
    with_health, without = [], []
    for fleet in sorted(fleets):
        rows = every_page(table.query, IndexName='by_fleet', KeyConditionExpression='fleet_id = :f',
                          ExpressionAttributeValues={':f': fleet})
        (with_health if any(r.get('agent_id') == 'agent-2-vehicle-health' for r in rows) else without).append(fleet)
    if not with_health or not without:
        pytest.fail(f'need a fleet with and one without Agent 2 Findings: {with_health} / {without}')
    return with_health, without


def test_owned_fleet_returns_agent_2_findings(q, tables, fleets_with_health):
    fleet = fleets_with_health[0][0]
    caller = q.Caller(groups=frozenset({'fleet-operator'}), fleet_ids=(fleet,), unscoped=False,
                      read_only=False, sub='live-verify')
    resp = q.read_queue(caller, {'feature': 'health'}, tables, None, datetime.now(timezone.utc))
    body = json.loads(resp['body'])
    assert resp['statusCode'] == 200
    assert body['queueState'] == 'data', body.get('reason')
    assert body['items'], 'an owned fleet with Agent 2 Findings returned none'
    for item in body['items']:
        assert item['agentId'] == 'agent-2-vehicle-health'
        assert item['informational'] is True and item['recommendedAction'] is None
        assert item['queueStatus'] in ('pending', 'expired')
        assert item['computedAt']
    health = next(a for a in body['agents'] if a['agentId'] == 'agent-2-vehicle-health')
    diag = next(c for c in health['components'] if c['component'] == 'diagnostics')
    assert diag['state'] == 'ran', diag
    text = json.dumps(body)
    for forbidden in ('owner_id', 'fleet_id', 'finding_key', 'inputs_hash', 'artifacts_written'):
        assert forbidden not in text, forbidden


def test_other_fleet_does_not_see_them(q, tables, fleets_with_health):
    owned, other = fleets_with_health[0][0], fleets_with_health[1][0]
    caller = q.Caller(groups=frozenset({'fleet-operator'}), fleet_ids=(other,), unscoped=False,
                      read_only=False, sub='live-verify')
    mine = json.loads(q.read_queue(
        q.Caller(groups=frozenset({'fleet-operator'}), fleet_ids=(owned,), unscoped=False, read_only=False),
        {}, tables, None)['body'])
    theirs = json.loads(q.read_queue(caller, {}, tables, None)['body'])
    assert {i['findingId'] for i in mine['items']}.isdisjoint({i['findingId'] for i in theirs['items']})
    denied = q.read_queue(caller, {'fleetId': owned}, tables, None)
    assert denied['statusCode'] == 403


def test_evaluator_run_record_reads(q, tables):
    out = q.agent_runs(tables['runs_table'], ['agent-fi-evaluator'], datetime.now(timezone.utc))
    assert out[0]['state'] in ('ran', 'never_ran')
    assert out[0]['components'][0]['stale'] is False


# ── Spec 2026-10-27-fi-sweep-sm T4.4 ─────────────────────────────────────────
# Same opt-in. These two build their own boto3 resource with the read-only guard
# installed on its client, so a write raises before it is sent.

@pytest.fixture(scope='module')
def guarded_ddb():
    import boto3
    sys.path.insert(0, os.path.join(os.path.dirname(os.path.abspath(__file__)),
                                    '../../../../../deployment/scripts'))
    import readonly_guard
    resource = boto3.resource('dynamodb', region_name=REGION)
    readonly_guard.install_on_client(resource.meta.client)
    return resource


def test_fi_agents_report_their_daily_runs(q, guarded_ddb, names):
    """T1.1 live: cost, recall, warranty and rebalance run records exist, so none reads 'has not run yet'."""
    runs = guarded_ddb.Table(names['runs'])
    out = q.agent_runs(runs, ['agent-fi-cost', 'agent-fi-recall-warranty', 'agent-fi-rebalancing'],
                       datetime.now(timezone.utc))
    print(json.dumps(out, indent=1, default=str))
    for agent in out:
        assert agent['state'] == 'ran', agent
        for comp in agent['components']:
            assert comp['state'] == 'ran', (agent['agentId'], comp)
            assert comp['finishedAt'] or comp['startedAt']


def test_parallel_read_matches_a_sequential_read(q, guarded_ddb, names):
    """T3.1 live: the pooled read over every real fleet answers the same as a one-worker read.

    Uses `view=top` (the overview's read). On 2026-10-27 the full view was `queue_incomplete`
    either way: 18.6 MB over the response limit pooled, the 18 s budget spent with one worker
    (findings partitions are large; AVX's table has no TTL)."""
    from unittest.mock import patch
    tables = {'findings_table': guarded_ddb.Table(names['findings']),
              'actions_table': guarded_ddb.Table(names['actions']),
              'runs_table': guarded_ddb.Table(names['runs']),
              'rules_table': guarded_ddb.Table(names['rules'])}
    fleets_table = guarded_ddb.Table(f'cms-{STAGE}-storage-fleets')
    admin = q.Caller(groups=frozenset({'platform-admin'}), fleet_ids=(), unscoped=True, read_only=False,
                     sub='live-verify')
    now = datetime.now(timezone.utc)

    def read():
        factory = q._resource_table_factory(guarded_ddb, names['findings'], names['actions'])
        return json.loads(q.read_queue(admin, {'view': 'top'}, tables, fleets_table, now,
                                       make_fleet_tables=factory)['body'])

    # The question is whether both reads give the same answer, not this laptop's latency to
    # us-west-2 (the Lambda's 18 s budget is spent from here under load), so the budget is lifted.
    with patch.object(q, 'READ_BUDGET_SECONDS', 180.0):
        pooled = read()
        with patch.object(q, '_PARALLEL_POOL_SIZE', 1):
            single = read()
    print(json.dumps({k: pooled.get(k) for k in ('queueState', 'reason', 'fleetsChecked', 'itemsTotal')}))
    assert pooled['queueState'] == single['queueState'] == 'data', (pooled.get('reason'), single.get('reason'))
    assert pooled['fleetsChecked'] == single['fleetsChecked'] > 1
    assert [i['findingId'] for i in pooled['items']] == [i['findingId'] for i in single['items']]
    assert pooled['itemsTotal'] == single['itemsTotal']
