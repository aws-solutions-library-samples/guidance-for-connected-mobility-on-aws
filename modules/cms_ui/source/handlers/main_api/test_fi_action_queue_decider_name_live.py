"""Live checks for FG7.7: deployed route resolves real staging operators' decisions to names.

Skipped unless LIVE_TESTS=1::

    LIVE_TESTS=1 ~/connected-mobility-guidance-on-aws/.venv/bin/python \\
        -m pytest test_fi_action_queue_decider_name_live.py -v -s

Every AWS call is a read: DynamoDB Scan of vsa-{stage}-avx-actions, Cognito
list-users reading only name/given_name/family_name (pool ID read from the Lambda
environment at test time, not committed here), and GET invokes of the deployed
FleetAPIFunction with synthetic claims under requestContext.authorizer.claims.
No writes, no temp users.

Corpus discovery (module-scoped, runs once):
  Scans the actions table for all operator/user decisions whose decided_by.id is a UUID,
  resolves names from the live Cognito pool, then picks:
    Fleet A — first fleet (preferring demo-lastmile-delivery) with a decision by a NAMED
              decider.
    Fleet B — first fleet (preferring demo-field-service) that has operator/user decisions
              but none by fleet A's named decider sub.
  Tests skip with a clear reason if no such pair exists.

Cases:
  1. Fleet A's fleet-operator, status=executed (queueStatus for decided items; narrows the
     response when the fleet has 500+ findings so decided events are visible in activity):
     status 200; A's decided item and its activity event carry the expected name; B's
     named-decider names absent from body; B's finding ID absent; no Cognito error in log.
     Invoke duration recorded from REPORT line.
  2. Same caller, view=summary: items and activity both empty → no non-null decidedByName.
  3. Same caller, view=top: activity empty, items have no decided names (pending items only).
  4. Fleet-operator scoped to a nonexistent fleet: status 200, no items, no names.
  5. Fleet B's fleet-operator, status=executed: B's decided item present; fleet A's named
     decider name absent (cross-fleet name isolation).
"""
from __future__ import annotations

import base64
import json
import os
import re
import sys
import time

import pytest

pytestmark = pytest.mark.skipif(
    os.environ.get('LIVE_TESTS') != '1', reason='LIVE_TESTS=1 not set'
)

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

REGION = os.environ.get('LIVE_AWS_REGION', 'us-west-2')
STAGE = os.environ.get('LIVE_STAGE', 'staging')
FUNCTION_PREFIX = f'cms-{STAGE}-ui-FleetAPIFunction'
# USER_POOL_ID and AVX_ACTIONS_TABLE_NAME are read from the deployed Lambda's
# environment at test time, so they are never committed as literals here.

# Fleet name constants — stable demo fleet IDs in staging.
# The corpus fixture prefers these candidates when selecting fleet A and fleet B.
FLEET_A = 'demo-lastmile-delivery'   # expected to have a named decider
FLEET_B = 'demo-field-service'       # expected to have decisions, none by fleet A's named decider

_UUID_RE = re.compile(
    r'^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$', re.I
)
_DUR_RE = re.compile(r'\tDuration: ([0-9.]+) ms')


# ── name resolution helper ────────────────────────────────────────────────────


def _resolve_name(cognito_client, pool_id: str, sub: str) -> str | None:
    """Return the display name for a sub from Cognito, or None if not found.

    Mirrors the logic in fi_action_queue._resolve_decider_names: prefers 'name',
    falls back to 'given_name' + 'family_name', never returns email or other attrs.
    """
    resp = cognito_client.list_users(UserPoolId=pool_id, Filter=f'sub = "{sub}"', Limit=1)
    users = resp.get('Users', [])
    if not users:
        return None
    attrs = {a['Name']: a['Value'] for a in users[0].get('Attributes', [])}
    if attrs.get('name'):
        return attrs['name']
    given = attrs.get('given_name', '')
    family = attrs.get('family_name', '')
    full = f'{given} {family}'.strip()
    return full if full else None


# ── module-scope fixtures ─────────────────────────────────────────────────────


@pytest.fixture(scope='module')
def aws():
    import boto3
    return boto3.session.Session(region_name=REGION)


@pytest.fixture(scope='module')
def function_name(aws):
    lam = aws.client('lambda')
    found = [
        f['FunctionName']
        for page in lam.get_paginator('list_functions').paginate()
        for f in page['Functions']
        if f['FunctionName'].startswith(FUNCTION_PREFIX)
    ]
    assert len(found) == 1, f'expected 1 FleetAPIFunction, found: {found}'
    return found[0]


@pytest.fixture(scope='module')
def user_pool_id(aws, function_name):
    """Read USER_POOL_ID from the deployed Lambda's environment — not committed here."""
    lam = aws.client('lambda')
    cfg = lam.get_function_configuration(FunctionName=function_name)
    pool_id = cfg.get('Environment', {}).get('Variables', {}).get('USER_POOL_ID', '').strip()
    assert pool_id, f'USER_POOL_ID not found in Lambda environment for {function_name}'
    return pool_id


@pytest.fixture(scope='module')
def actions_table_name(aws, function_name):
    """Derive the AVX actions DynamoDB table name from the Lambda's environment.

    Reads AVX_ACTIONS_TABLE_NAME if explicitly set, otherwise derives
    ``vsa-{DEPLOYMENT_STAGE}-avx-actions`` from DEPLOYMENT_STAGE.  Neither the
    table name nor any account/stage identifier is committed in this file.
    """
    lam = aws.client('lambda')
    cfg = lam.get_function_configuration(FunctionName=function_name)
    env = cfg.get('Environment', {}).get('Variables', {})
    override = env.get('AVX_ACTIONS_TABLE_NAME', '').strip()
    if override:
        return override
    stage = env.get('DEPLOYMENT_STAGE', '').strip()
    assert stage, (
        f'Neither AVX_ACTIONS_TABLE_NAME nor DEPLOYMENT_STAGE found in Lambda '
        f'environment for {function_name}'
    )
    return f'vsa-{stage}-avx-actions'


@pytest.fixture(scope='module')
def invoke(aws, function_name):
    """GET-only direct Lambda invoke with synthetic authorizer claims."""
    lam = aws.client('lambda')

    def _invoke(claims: dict, qs: dict | None, method: str = 'GET'):
        # Direct invokes with synthetic claims skip the Cognito authorizer and API Gateway
        # access log.  GET-only: writes must go through the real API Gateway with a real token.
        assert method == 'GET', 'live writes must go through API Gateway, not a direct invoke'
        event = {
            'httpMethod': method,
            'path': '/api/v1/fleet-intelligence/actions',
            'headers': {},
            'queryStringParameters': qs or None,
            'pathParameters': None,
            'body': None,
            'requestContext': {
                'authorizer': {
                    'claims': {
                        'sub': 'fg7-decider-name-live',
                        'email': 'fg7-decider-name-live@example.invalid',
                        **claims,
                    }
                }
            },
        }
        resp = lam.invoke(
            FunctionName=function_name,
            Payload=json.dumps(event).encode(),
            LogType='Tail',
        )
        log = base64.b64decode(resp.get('LogResult', '')).decode(errors='replace')
        raw = resp['Payload'].read()
        assert not resp.get('FunctionError'), (
            resp.get('FunctionError'), raw[:500], log[-1500:]
        )
        out = json.loads(raw)
        dur_m = _DUR_RE.search(log)
        return (
            out['statusCode'],
            json.loads(out['body']),
            float(dur_m.group(1)) if dur_m else None,
            log,
        )

    return _invoke


@pytest.fixture(scope='module')
def corpus(aws, actions_table_name, user_pool_id):
    """Discover fleet A (has a named decider) and fleet B (has decisions, none by A's named sub).

    Scans ``vsa-{stage}-avx-actions`` for all operator/user decisions whose
    ``decided_by.id`` is a UUID, resolves names from the live Cognito pool, then:

    Fleet A — first fleet (preferring FLEET_A) that has at least one decision by a
              named decider (i.e. Cognito returns a non-null display name for that sub).
    Fleet B — first fleet (preferring FLEET_B, must differ from fleet A) that has
              operator/user UUID-sub decisions but none by fleet A's named sub.

    Skips with a clear reason if no valid pair is found.

    Returns a dict:
        a_fleet      — fleet ID of fleet A
        a_finding_id — finding_id of a decision by the named decider
        a_sub        — the named decider's Cognito sub (never printed)
        a_name       — the resolved display name for that sub (never printed)
        b_fleet      — fleet ID of fleet B
        b_finding_id — finding_id of any decision in fleet B
        b_names      — frozenset of non-null display names for fleet B's deciders
    """
    ddb = aws.resource('dynamodb')
    cog = aws.client('cognito-idp')
    table = ddb.Table(actions_table_name)

    # Full scan: collect all operator/user decisions with UUID decided_by.id.
    fleet_items: dict[str, list[dict]] = {}
    scan_kwargs: dict = {
        'FilterExpression': 'attribute_exists(decided_by)',
        'ProjectionExpression': 'fleet_id, finding_id, decided_by',
    }
    while True:
        resp = table.scan(**scan_kwargs)
        for item in resp.get('Items', []):
            fleet_id = item.get('fleet_id')
            if not isinstance(fleet_id, str):
                continue
            db = item.get('decided_by')
            if not isinstance(db, dict):
                continue
            if db.get('kind') not in ('operator', 'user'):
                continue
            sub = db.get('id')
            if not isinstance(sub, str) or not _UUID_RE.match(sub):
                continue
            finding_id = item.get('finding_id')
            if not isinstance(finding_id, str):
                continue
            fleet_items.setdefault(fleet_id, []).append(
                {'finding_id': finding_id, 'sub': sub}
            )
        last = resp.get('LastEvaluatedKey')
        if not last:
            break
        scan_kwargs['ExclusiveStartKey'] = last

    if not fleet_items:
        pytest.skip(
            f'No operator/user decisions with UUID decided_by.id found in '
            f'{actions_table_name}; cannot test name resolution'
        )

    # Resolve display names for every unique sub found.
    all_subs: set[str] = {
        it['sub'] for items in fleet_items.values() for it in items
    }
    name_by_sub: dict[str, str | None] = {
        sub: _resolve_name(cog, user_pool_id, sub) for sub in all_subs
    }
    named_subs: set[str] = {sub for sub, name in name_by_sub.items() if name}

    if not named_subs:
        pytest.skip(
            f'No operator/user decider found with a name/given_name/family_name '
            f'attribute set in Cognito pool; cannot test name resolution without '
            f'a named decider'
        )

    # Pick fleet A: prefer FLEET_A, fall back to any fleet with a named decider.
    fleet_a_id: str | None = None
    fleet_a_finding_id: str | None = None
    fleet_a_sub: str | None = None
    for flt in [FLEET_A] + [f for f in fleet_items if f != FLEET_A]:
        for it in fleet_items.get(flt, []):
            if it['sub'] in named_subs:
                fleet_a_id = flt
                fleet_a_finding_id = it['finding_id']
                fleet_a_sub = it['sub']
                break
        if fleet_a_id:
            break

    if fleet_a_id is None:
        pytest.skip('No fleet found with a decision by a named decider')

    fleet_a_name: str = name_by_sub[fleet_a_sub]  # type: ignore[index]

    # Pick fleet B: prefer FLEET_B, fall back to any other fleet that has decisions
    # but none by fleet A's named sub.
    fleet_b_id: str | None = None
    fleet_b_finding_id: str | None = None
    b_candidates = [FLEET_B] + [
        f for f in fleet_items if f not in (FLEET_B, fleet_a_id)
    ]
    for flt in b_candidates:
        items = fleet_items.get(flt, [])
        if items and not any(it['sub'] == fleet_a_sub for it in items):
            fleet_b_id = flt
            fleet_b_finding_id = items[0]['finding_id']
            break

    if fleet_b_id is None:
        pytest.skip(
            f'No fleet found with operator decisions but none by the named decider '
            f'from fleet {fleet_a_id}. Every fleet with decisions shares the same '
            f'named sub — adjust the test corpus.'
        )

    # Resolve names for fleet B's deciders (for the cross-body isolation check).
    b_subs: set[str] = {it['sub'] for it in fleet_items[fleet_b_id]}
    b_names: frozenset[str] = frozenset(
        name_by_sub[sub] for sub in b_subs if name_by_sub.get(sub)
    )

    print(
        f'\n  corpus: '
        f'fleet_a={fleet_a_id} a_finding=...{fleet_a_finding_id[-12:]} a_has_name=True '
        f'fleet_b={fleet_b_id} b_finding=...{fleet_b_finding_id[-12:]} '
        f'b_named_count={len(b_names)}'
    )

    return {
        'a_fleet': fleet_a_id,
        'a_finding_id': fleet_a_finding_id,
        'a_sub': fleet_a_sub,
        'a_name': fleet_a_name,
        'b_fleet': fleet_b_id,
        'b_finding_id': fleet_b_finding_id,
        'b_names': b_names,
    }


# ── test class ────────────────────────────────────────────────────────────────


class TestDeciderNameDeployedRoute:
    """FG7.7: deployed route resolves real staging decisions to names."""

    def test_full_view_fleet_a_operator_gets_expected_name_and_no_fleet_b_data(
        self, invoke, corpus
    ):
        """Fleet A's fleet-operator, view=full status=executed: A's decided item and activity
        event carry the expected name; B's named-decider names absent; B's finding absent;
        no Cognito lookup error in the log."""
        a_fleet = corpus['a_fleet']
        a_finding_id = corpus['a_finding_id']
        a_name = corpus['a_name']
        b_finding_id = corpus['b_finding_id']
        b_names = corpus['b_names']

        # Fleet A may have 500+ findings.  The activity feed is capped at MAX_ACTIVITY
        # (100) and decided events are buried past that cap without a filter.  Narrow to
        # status=executed (the queueStatus for all decided/completed items) so the
        # response contains only the decided items and their activity events.
        status, body, ms, log = invoke(
            {'cognito:groups': 'fleet-operator', 'custom:fleetIds': a_fleet},
            {'status': 'executed'},
        )

        print(
            f'\n  view=full fleet_a '
            f'items={len(body.get("items", []))} '
            f'activity={len(body.get("activity", []))} '
            f'queueState={body.get("queueState")} '
            f'duration={ms} ms'
        )
        assert status == 200, f'expected 200, got {status}: {body}'
        assert ms is not None, 'REPORT line missing; cannot record duration'
        assert ms <= 25_000, f'duration {ms} ms exceeds 25 s budget'

        # ── A's decided item must carry the expected name ──────────────────────
        item_a = next(
            (i for i in body.get('items', []) if i.get('findingId') == a_finding_id),
            None,
        )
        assert item_a is not None, (
            f'{a_finding_id} not found in response items; '
            f'items={[i.get("findingId") for i in body.get("items", [])][:5]}'
        )
        dec_a = item_a.get('decision')
        assert dec_a is not None, (
            f'{a_finding_id} has no "decision" field; item={item_a}'
        )
        # Assert name match without printing the name value itself.
        assert dec_a.get('decidedByName') == a_name, (
            f'{a_finding_id} item.decision.decidedByName does not match '
            f'the name resolved directly from Cognito for the discovered sub'
        )

        # ── Activity event for A's decided finding must also carry the name ────
        decided_evts = [
            e for e in body.get('activity', [])
            if e.get('type') == 'decided' and e.get('findingId') == a_finding_id
        ]
        assert len(decided_evts) >= 1, (
            f'no decided activity event for {a_finding_id}; '
            f'activity types={[e.get("type") for e in body.get("activity", [])]}'
        )
        for evt in decided_evts:
            assert evt.get('decidedByName') == a_name, (
                f'activity event for {a_finding_id} decidedByName mismatch'
            )

        # ── B's named deciders must not appear anywhere in fleet A's body ──────
        body_str = json.dumps(body)
        for b_name in b_names:
            assert b_name not in body_str, (
                f"a fleet B decider's name must not appear in fleet A operator's "
                f'response (scope isolation)'
            )

        # ── B's finding ID must not appear (cross-fleet isolation) ────────────
        assert b_finding_id not in body_str, (
            f'fleet B finding must not appear in fleet A operator response '
            f'(cross-fleet isolation)'
        )

        # ── No Cognito lookup error ────────────────────────────────────────────
        assert 'Cognito ListUsers failed' not in log, (
            f'Cognito lookup error in Lambda log: {log[-800:]}'
        )

    def test_summary_view_fleet_a_operator_has_no_decided_by_names(
        self, invoke, corpus
    ):
        """view=summary: no items, no activity → no non-null decidedByName in response."""
        a_fleet = corpus['a_fleet']
        a_name = corpus['a_name']

        status, body, ms, log = invoke(
            {'cognito:groups': 'fleet-operator', 'custom:fleetIds': a_fleet},
            {'view': 'summary'},
        )
        print(
            f'\n  view=summary fleet_a '
            f'items={len(body.get("items", []))} '
            f'activity={len(body.get("activity", []))} '
            f'duration={ms} ms'
        )
        assert status == 200, f'expected 200, got {status}'
        # summary carries no items and no activity
        assert body.get('items', []) == [], 'summary view must carry no items'
        assert body.get('activity', []) == [], 'summary view must carry no activity'
        # Confirm fleet A's named decider does not appear in the summary body.
        body_str = json.dumps(body)
        assert a_name not in body_str, (
            'fleet A decider name must not appear in summary body '
            '(G7 names are only in items and activity)'
        )

    def test_top_view_fleet_a_operator_has_no_decided_by_names(
        self, invoke, corpus
    ):
        """view=top: lists only pending items, empty activity → no decidedByName populated."""
        a_fleet = corpus['a_fleet']
        a_name = corpus['a_name']

        status, body, ms, log = invoke(
            {'cognito:groups': 'fleet-operator', 'custom:fleetIds': a_fleet},
            {'view': 'top'},
        )
        print(
            f'\n  view=top fleet_a '
            f'items={len(body.get("items", []))} '
            f'activity={len(body.get("activity", []))} '
            f'duration={ms} ms'
        )
        assert status == 200, f'expected 200, got {status}'
        # top view carries no activity
        assert body.get('activity', []) == [], 'top view must carry no activity'
        # top items are pending (no decision object) — check no non-null decidedByName anywhere
        body_str = json.dumps(body)
        assert a_name not in body_str, (
            'fleet A decider name must not appear in top body '
            '(top shows pending items, no decided names)'
        )
        # No item in top view should carry a decided name
        for item in body.get('items', []):
            dec = item.get('decision')
            if dec is not None:
                assert dec.get('decidedByName') is None, (
                    f'top view item has non-null decidedByName: '
                    f'findingId={item.get("findingId")}'
                )

    def test_empty_fleet_operator_has_no_names(self, invoke):
        """Fleet-operator scoped to a nonexistent fleet: 200, no items, no decided names."""
        status, body, ms, log = invoke(
            {'cognito:groups': 'fleet-operator', 'custom:fleetIds': 'no-such-fleet'},
            {},
        )
        print(
            f'\n  empty-fleet '
            f'items={len(body.get("items", []))} '
            f'queueState={body.get("queueState")} '
            f'duration={ms} ms'
        )
        assert status == 200, f'expected 200, got {status}'
        # An operator scoped to a nonexistent fleet sees no items and no decided names.
        assert body.get('items', []) == [], (
            f'expected no items for nonexistent fleet, got {len(body["items"])} items'
        )
        assert body.get('activity', []) == [], (
            'expected no activity for nonexistent fleet'
        )
        # Belt-and-suspenders: confirm no non-null decidedByName leaks into the body.
        for item in body.get('items', []):
            dec = item.get('decision')
            if dec is not None:
                assert dec.get('decidedByName') is None, (
                    f'nonexistent-fleet item has unexpected decidedByName: '
                    f'findingId={item.get("findingId")}'
                )

    def test_isolation_fleet_b_operator_sees_no_fleet_a_decider_name(
        self, invoke, corpus
    ):
        """Fleet B's fleet-operator, status=executed, view=full: B's decided item present;
        fleet A's named decider name absent from the entire response body.

        This is the cross-fleet name-isolation check: a fleet-operator scoped to fleet B
        must never see names that originated from fleet A's decisions, even when both
        callers hit the same endpoint with the same route handler.
        """
        b_fleet = corpus['b_fleet']
        b_finding_id = corpus['b_finding_id']
        a_name = corpus['a_name']

        # status=executed surfaces fleet B's decided/completed items.
        status, body, ms, log = invoke(
            {'cognito:groups': 'fleet-operator', 'custom:fleetIds': b_fleet},
            {'status': 'executed'},
        )

        print(
            f'\n  isolation fleet_b '
            f'items={len(body.get("items", []))} '
            f'activity={len(body.get("activity", []))} '
            f'duration={ms} ms'
        )
        assert status == 200, f'expected 200, got {status}: {body}'
        assert ms is not None, 'REPORT line missing; cannot record duration'

        # Fleet B's decided item must be present in the response.
        body_str = json.dumps(body)
        assert b_finding_id in body_str, (
            f'fleet B finding {b_finding_id} not found in status=executed response; '
            f'items=[{", ".join(i.get("findingId","?") for i in body.get("items",[])[:10])}]'
        )

        # Fleet A's named decider must not appear anywhere in fleet B's response.
        assert a_name not in body_str, (
            "fleet A's named decider must not appear in fleet B operator's response "
            '(cross-fleet name isolation)'
        )

        # No Cognito error in the log.
        assert 'Cognito ListUsers failed' not in log, (
            f'Cognito lookup error in Lambda log: {log[-800:]}'
        )
