"""Roster --apply / removal against real table shapes, with a crash at every step.

Review cycle 3 (cms-adp-convergence-stage2 Group 6, F1-F8): every earlier test of the
add path used MagicMock tables shaped by the code's own assumptions, and each review
cycle found a re-run that did not converge. Here the DynamoDB tables are moto tables
with the real key schemas, discover(), record_coverage, plan_store and the charging
writer are the real code, and only the key-delivery writer, the IoT teardown and
Secrets Manager tagging are stubs (they write / delete the real certificate row).

The property every test checks: after any single crash, one clean re-run reaches the
same end state as a run with no crash, and a certificate the roster did not mint is
never retired.
"""
from __future__ import annotations

import datetime
import os
import sys
from unittest.mock import MagicMock

import boto3
import pytest
from boto3.dynamodb.conditions import Key
from moto import mock_aws

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import live_tier_roster as _mod  # noqa: E402

STAGE = 'staging'
ACCT = '111111111111'
D0 = '2026-10-12'
D1 = '2026-10-13'
D2 = '2026-10-14'
FLEET = 'demo-lastmile-delivery'
LOC = 'loc-lm-1'


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    """Dummy credentials, no endpoint override (moto intercepts the real hostnames)."""
    for key in list(os.environ):
        if key.startswith('AWS_'):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'testing')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'testing')
    monkeypatch.setenv('AWS_DEFAULT_REGION', 'us-west-2')
    monkeypatch.setenv('DEPLOYMENT_STAGE', STAGE)


@pytest.fixture(autouse=True)
def _no_dnd_recalls(monkeypatch):
    """run() reads open do-not-drive recalls from ADP Athena once per run (A2c); none here."""
    monkeypatch.setattr(_mod, '_open_dnd_recalls', lambda session, stage: {})


class Crash(RuntimeError):
    pass


class World:
    """moto tables + stubs for the three AWS writers the roster calls through."""

    def __init__(self, monkeypatch):
        self.mp = monkeypatch
        self.ddb = boto3.resource('dynamodb', region_name='us-west-2')
        t = f'cms-{STAGE}-storage-'
        self.plan = self._table(t + 'live-plan', 'planDate', 'sk')
        self.cov = self._table(t + 'record-coverage', 'vehicleId', 'coverageKey')
        self.certs = self._table(t + 'vehicle-certificates', 'vehicleId')
        self.sessions = self._table(t + 'charging-sessions', 'vehicleId', 'sessionStartTime')
        self.locs = self._table(t + 'fleet-locations', 'fleetId', 'locationId')
        self.enroll = self._table(t + 'fleet-enrollment', 'PK', 'SK')
        self.vehicles = self._table(t + 'vehicles', 'vehicleId')
        self.locs.put_item(Item={'fleetId': FLEET, 'locationId': LOC,
                                 'latitude': '41.881', 'longitude': '-87.623'})
        # A1/A2 eligibility tables (empty → all vehicles pass eligibility checks)
        self.dtc_history = self.ddb.create_table(
            TableName=t + 'dtc-history',
            KeySchema=[
                {'AttributeName': 'vehicleId', 'KeyType': 'HASH'},
                {'AttributeName': 'timestamp', 'KeyType': 'RANGE'},
            ],
            AttributeDefinitions=[
                {'AttributeName': 'vehicleId', 'AttributeType': 'S'},
                {'AttributeName': 'timestamp', 'AttributeType': 'N'},
            ],
            BillingMode='PAY_PER_REQUEST',
        )
        self.groundings = self._table(t + 'vehicle-groundings', 'vehicleId', 'actionId')
        # A5 fix: create the vehicle-snapshot table so A5 (no-odometer guard) does not
        # raise for vehicles with snapshot data written by add_vehicle().
        self.snapshots = self.ddb.create_table(
            TableName=f'cms-{STAGE}-storage-vehicle-snapshot',
            KeySchema=[{'AttributeName': 'vehicleId', 'KeyType': 'HASH'}],
            AttributeDefinitions=[{'AttributeName': 'vehicleId', 'AttributeType': 'S'}],
            BillingMode='PAY_PER_REQUEST',
        )
        # A3 (task 5.3): the campaigns table in its real shape (pk campaignId, GSI
        # targetArn-index on targetArn, as main_api and _lib.campaign_coverage read it),
        # with one RUNNING fleet campaign covering every car of FLEET. A3 always reads it
        # now (no probe): without the table every check raises and nothing is added.
        self.campaigns = self.ddb.create_table(
            TableName=f'cms-{STAGE}-campaigns',
            KeySchema=[{'AttributeName': 'campaignId', 'KeyType': 'HASH'}],
            AttributeDefinitions=[{'AttributeName': 'campaignId', 'AttributeType': 'S'},
                                  {'AttributeName': 'targetArn', 'AttributeType': 'S'}],
            GlobalSecondaryIndexes=[{
                'IndexName': 'targetArn-index',
                'KeySchema': [{'AttributeName': 'targetArn', 'KeyType': 'HASH'}],
                'Projection': {'ProjectionType': 'ALL'}}],
            BillingMode='PAY_PER_REQUEST',
        )
        self.campaigns.put_item(Item={'campaignId': 'live-fleet', 'targetArn': f'fleet:{FLEET}',
                                      'status': 'RUNNING', 'signalsToCollect': [269, 278]})
        self.crash: dict = {}
        self.refuse: dict = {}
        self.minted: list = []
        self.retired: list = []
        self.tagged: list = []
        self.preexisting: set = set()
        self.outside: set = set()
        self.race: set = set()
        self._wire()

    def _table(self, name, pk, sk=None):
        keys = [{'AttributeName': pk, 'KeyType': 'HASH'}]
        attrs = [{'AttributeName': pk, 'AttributeType': 'S'}]
        if sk:
            keys.append({'AttributeName': sk, 'KeyType': 'RANGE'})
            attrs.append({'AttributeName': sk, 'AttributeType': 'S'})
        return self.ddb.create_table(TableName=name, KeySchema=keys,
                                     AttributeDefinitions=attrs, BillingMode='PAY_PER_REQUEST')

    def hit(self, point):
        if self.crash.get(point, 0) > 0:
            self.crash[point] -= 1
            raise Crash(f'crash at {point}')

    def add_vehicle(self, vid, *, cert=False, location=LOC, fuel='electric'):
        """Enrollment row (real shape: no vin/location) + vehicles row (+ a pre-existing cert)."""
        self.enroll.put_item(Item={'PK': f'FLEET#{FLEET}', 'SK': f'VEHICLE#{vid}',
                                   'fleetId': FLEET, 'vehicleId': vid,
                                   'enrolledAt': '2026-10-01T00:00:00Z'})
        row = {'vehicleId': vid, 'vin': f'1MRD{vid[-4:]:0>13}', 'fuelType': fuel,
               'fleetId': FLEET}
        if location:
            row['locationId'] = location
        self.vehicles.put_item(Item=row)
        if cert:
            self.certs.put_item(Item={'vehicleId': vid, 'certificateArn': f'arn:cert/{vid}',
                                      'certificateId': f'cid-pre-{vid}',
                                      'createdAt': '2026-09-01T00:00:00'})
            self.preexisting.add(vid)
        # A5: add a snapshot row with a valid odometer so the eligibility check passes.
        from decimal import Decimal as _Decimal  # noqa: PLC0415
        self.snapshots.put_item(Item={
            'vehicleId': vid,
            'odometer':  {'value': _Decimal('37000'), 'asOf': '2026-10-01', 'basis': 'telematics'},
        })

    def outside_mint(self, vid):
        """Another writer (the route, an operator script) mints a certificate for vid:
        a certificate row with an id the roster never saw, created now."""
        self.certs.put_item(Item={
            'vehicleId': vid, 'certificateArn': f'arn:cert/outside/{vid}',
            'certificateId': f'cid-outside-{vid}',
            'createdAt': datetime.datetime.now(datetime.timezone.utc)
            .replace(tzinfo=None).isoformat()})
        self.outside.add(vid)

    def _wire(self):
        import vehicle_cert_provision as vcp
        import vehicle_iot_teardown as td
        import _lib.record_coverage as rc
        world = self

        def provision(session, *, stage, vehicle_id, **kw):
            world.hit('provision.before')
            if vehicle_id in world.refuse:
                raise vcp.ProvisionError(409, world.refuse[vehicle_id], 'refused')
            if vehicle_id in world.race:             # another writer mints first (c4 C1 b)
                world.race.discard(vehicle_id)
                world.outside_mint(vehicle_id)
            if world.certs.get_item(Key={'vehicleId': vehicle_id},
                                    ConsistentRead=True).get('Item'):
                raise vcp.ProvisionError(409, 'already_has_certificate',
                                         'This vehicle already has an IoT certificate.')
            cid = f'cid-new-{vehicle_id}-{len(world.minted)}'
            world.certs.put_item(Item={
                'vehicleId': vehicle_id, 'certificateArn': f'arn:cert/new/{vehicle_id}',
                'certificateId': cid,
                'createdAt': datetime.datetime.now(datetime.timezone.utc)
                .replace(tzinfo=None).isoformat()})
            world.minted.append(vehicle_id)
            world.hit('provision.after')
            # The real writer's success result (vehicle_cert_provision RESULT_FIELDS).
            return {'vehicleId': vehicle_id, 'hasCertificate': True, 'certificateId': cid,
                    'modelManifestAssigned': None}

        def remove_credentials(iot, sm, cert_table, *, stage, vehicle_id, vin, **kw):
            world.hit('retire.before')
            # The real teardown treats an already-removed certificate as done.
            if cert_table.get_item(Key={'vehicleId': vehicle_id}, ConsistentRead=True).get('Item'):
                cert_table.delete_item(Key={'vehicleId': vehicle_id})
                world.retired.append(vehicle_id)
            world.hit('retire.after')
            return {}

        real_put, real_close = rc.put_interval, rc.close_interval

        def put_interval(*a, **kw):
            world.hit('put_interval.before')
            out = real_put(*a, **kw)
            world.hit('put_interval.after')
            return out

        def close_interval(*a, **kw):
            world.hit('close_interval.before')
            out = real_close(*a, **kw)
            world.hit('close_interval.after')
            return out

        sm = MagicMock()

        def tag(**kw):
            world.hit('tag')
            world.tagged.append(kw['SecretId'].rsplit('/', 1)[-1])

        sm.tag_resource.side_effect = tag
        session = MagicMock()
        session.resource.side_effect = lambda name, **kw: world.ddb
        session.client.side_effect = lambda name, **kw: sm if name == 'secretsmanager' else MagicMock()
        sts = MagicMock()
        sts.get_caller_identity.return_value = {'Account': ACCT}
        fake_boto3 = MagicMock()
        fake_boto3.Session.return_value = session
        fake_boto3.client.return_value = sts
        self.mp.setattr(_mod, 'boto3', fake_boto3)
        self.mp.setattr(vcp, 'provision_for_operator', provision)
        self.mp.setattr(td, 'remove_vehicle_credentials', remove_credentials)
        self.mp.setattr(rc, 'put_interval', put_interval)
        self.mp.setattr(rc, 'close_interval', close_interval)
        # Small fleet sizes so a handful of vehicles fills (or overflows) the fleet.
        self.mp.setattr(_mod, 'SIZE_SPLIT', {25: {'demo-rental-carshare': 0, FLEET: 2,
                                                  'demo-field-service': 0,
                                                  'demo-city-public': 0}})

    # ── running and reading ────────────────────────────────────────────────
    def run(self, date, *extra):
        """Run --apply; returns the exit code (0 when run() returns normally)."""
        try:
            _mod.run(['--apply', '--account-id', ACCT, '--date', date, *extra])
        except SystemExit as exc:
            return exc.code
        return 0

    def roster(self):
        items = self.plan.query(KeyConditionExpression=Key(
            'planDate').eq('roster'), ConsistentRead=True)['Items']
        return {i['sk']: i for i in items}

    def intervals(self, vid):
        return self.cov.query(KeyConditionExpression=Key(
            'vehicleId').eq(vid), ConsistentRead=True)['Items']

    def has_cert(self, vid):
        return bool(self.certs.get_item(Key={'vehicleId': vid}, ConsistentRead=True).get('Item'))

    def charging(self, vid):
        return self.sessions.query(KeyConditionExpression=Key(
            'vehicleId').eq(vid), ConsistentRead=True)['Items']


@pytest.fixture
def world(monkeypatch):
    with mock_aws():
        yield World(monkeypatch)



# ── the add path: a crash at each step, then a clean re-run ──────────────────

ADD_CRASH_POINTS = ['provision.before', 'provision.after', 'tag',
                    'put_interval.before', 'put_interval.after']


def _three_vehicles(world, monkeypatch):
    """VEH-A, VEH-C, VEH-F: all have no certificate; roster mints all three as mqtt_direct.

    Changed in lane L cycle 2: previously VEH-C and VEH-F had pre-existing certs (fwe
    mode) and FWE_LIVE_DRIVES_ENABLED was True.  Under the FleetWise-only rule A1 refuses
    fweProvisioned vehicles when the flag is False, so pre-existing cert cars cannot mix
    with minted ones in the minting-tier scenario (rule 1).  Both dropped to cert=False;
    the whole fixture now runs under FWE_LIVE_DRIVES_ENABLED=False (the only tier that
    mints).  VEH-A ranks first, so single-crash tests that target the first-processed
    vehicle still target VEH-A.
    """
    from simulation.live_tier import planner as _planner
    monkeypatch.setattr(_planner, 'FWE_LIVE_DRIVES_ENABLED', False)
    world.mp.setattr(_mod, 'SIZE_SPLIT', {25: {'demo-rental-carshare': 0, FLEET: 3,
                                              'demo-field-service': 0,
                                              'demo-city-public': 0}})
    world.add_vehicle('VEH-A')
    world.add_vehicle('VEH-C')
    world.add_vehicle('VEH-F')


def _assert_all_live(world, added_at=D0, a_proven=True):
    # Lane L cycle 2: FWE=False (minting tier); all three vehicles are roster-minted
    # mqtt_direct.  VEH-A ranks first so single-crash tests target it; a_proven=False
    # when a provision.after crash left A's cert id unrecorded (kept unproven).
    roster = world.roster()
    assert set(roster) == {'VEH-A', 'VEH-C', 'VEH-F'}, roster
    assert {r['state'] for r in roster.values()} == {'live'}, roster
    assert all(r['mode'] == 'mqtt_direct' for r in roster.values()), roster
    for vid, r in roster.items():
        assert r['addedAt'] == added_at, r
        ivs = world.intervals(vid)
        assert [(i['coverageKey'], 'untilDate' in i) for i in ivs] == [(f'live#{added_at}', False)], ivs
    assert roster['VEH-A']['mintedByRoster'] is a_proven
    if a_proven:
        assert roster['VEH-A']['mintedCertificateId'] == world.certs.get_item(
            Key={'vehicleId': 'VEH-A'})['Item']['certificateId']
    # VEH-F and VEH-C are also minted (ranked 2nd and 3rd); no crash fires for them.
    assert roster['VEH-F']['mintedByRoster'] is True
    assert roster['VEH-C']['mintedByRoster'] is True
    assert world.has_cert('VEH-A') and world.has_cert('VEH-C') and world.has_cert('VEH-F')
    assert world.retired == []
    # All three minted exactly once; a_proven=False only suppresses VEH-A's tag.
    assert set(world.minted) == {'VEH-A', 'VEH-F', 'VEH-C'}
    assert set(world.tagged) == ({'VEH-A', 'VEH-F', 'VEH-C'} if a_proven else {'VEH-F', 'VEH-C'})


def test_add_with_no_crash_reaches_the_end_state(world, monkeypatch):
    _three_vehicles(world, monkeypatch)
    assert world.run(D0) == 0
    _assert_all_live(world)


@pytest.mark.parametrize('eligibility_kind', ['dtc', 'grounding', 'fault_state'])
def test_live_vehicle_removed_when_it_gains_stop_driving_event(world, monkeypatch, capsys, eligibility_kind):
    """S4: a live vehicle that gains an ACTIVE B0001 row (dtc), an open grounding
    row (grounding) or a stored P0 code in its faultState (fault_state; CMS issue
    2026-10-30-uds-dtc-path, F2) is removed on the next run.  The interval is closed
    and only a roster-minted certificate is retired; the slot goes to the next-ranked
    vehicle.

    Tests the A2/A3 path end to end with the World harness's real moto tables.
    Changed in lane L cycle 2: FWE_LIVE_DRIVES_ENABLED=False (minting tier); vehicles
    have no pre-existing cert so the roster mints them — retiring a roster-minted cert
    on removal is rule-1 behaviour.
    """
    from simulation.live_tier import planner as _planner
    monkeypatch.setattr(_planner, 'FWE_LIVE_DRIVES_ENABLED', False)
    monkeypatch.setattr(_mod, 'FWE_CAP', 1)
    world.mp.setattr(_mod, 'SIZE_SPLIT', {25: {'demo-rental-carshare': 0, FLEET: 2,
                                              'demo-field-service': 0,
                                              'demo-city-public': 0}})
    # Two live vehicles; victim is whichever runs first in ranking.
    world.add_vehicle('VEH-T1')               # roster-minted certificate
    world.add_vehicle('VEH-T2')               # roster-minted certificate
    world.add_vehicle('VEH-T3')               # the replacement
    order = [v['vehicleId'] for v in _mod.rank_vehicles(
        _mod.discover(_mod.boto3.Session(), STAGE)[FLEET], n=3)]
    assert world.run(D0) == 0
    in_roster = list(world.roster())
    victim = in_roster[0]                     # whichever of T1/T2 is ranked first
    assert len(in_roster) == 2 and world.minted == in_roster

    # Gain the stop-driving event on the victim.
    if eligibility_kind == 'dtc':
        world.dtc_history.put_item(Item={'vehicleId': victim, 'timestamp': 999,
                                         'code': 'B0001', 'status': 'ACTIVE'})
    elif eligibility_kind == 'fault_state':
        # The shape PUT /faults writes; no dtc-history row (no agent has polled it).
        world.vehicles.update_item(
            Key={'vehicleId': victim}, UpdateExpression='SET faultState = :fs',
            ExpressionAttributeValues={':fs': {
                'ecus': {'1': {'req': '0x7E0', 'resp': '0x7E8', 'dtcs': ['C1234']}},
                'eventIds': ['maintenance.brake_system_fault'],
                'setAt': '2026-10-30T18:00:00+00:00', 'setBy': 'test', 'requestId': 'r1'}})
    else:
        world.groundings.put_item(Item={'vehicleId': victim, 'actionId': 'GRD-NEW',
                                        'openFleetId': FLEET})

    assert world.run(D1) == 0
    after = world.roster()
    assert victim not in after, 'victim must be removed after gaining stop-driving event'
    assert len(after) == 2, 'slot must be filled by the next-ranked vehicle'
    # Interval closed.
    victim_ivs = world.intervals(victim)
    assert any(i.get('untilDate') for i in victim_ivs), 'interval must be closed on removal'
    # Roster-minted certificate retired.
    assert not world.has_cert(victim), 'roster-minted certificate must be retired'
    assert victim in world.retired
    if eligibility_kind == 'fault_state':
        out = capsys.readouterr().out
        assert f'[!] {victim} skipped: stored P0 fault(s) C1234 in faultState' in out, out



@pytest.mark.parametrize('point', ADD_CRASH_POINTS)
def test_add_converges_after_a_crash_at_each_step(world, monkeypatch, capsys, point):
    """F1-F3: whatever step dies, the next run finishes it at the first attempt's date,
    mints nothing twice, and never treats a pre-existing certificate as the roster's.
    A crash after the mint but before the roster records the certificate id (the
    'provision.after' point) leaves that certificate unproven: kept, untagged, reported."""
    _three_vehicles(world, monkeypatch)
    world.crash[point] = 1
    rc1 = world.run(D0)
    assert world.crash[point] == 0, f'crash point {point} was never reached'
    assert rc1 == 1, 'a crash on the add path must exit non-zero'
    capsys.readouterr()
    assert world.run(D1) == 0      # the re-run is on a later day: addedAt must not move
    proven = point != 'provision.after'
    reported = '[!] VEH-A: has a certificate the roster cannot prove it minted' in capsys.readouterr().out
    assert reported is (not proven)
    _assert_all_live(world, added_at=D0, a_proven=proven)
    assert world.run(D2) == 0      # and a further run changes nothing
    if proven:
        _assert_all_live(world, added_at=D0, a_proven=proven)
    else:
        # Changed in lane L cycle 2: under FWE=False an unproven cert turns
        # fweProvisioned=True on the next discover() (cert exists, mintedByRoster=False).
        # A1 then refuses VEH-A and the removal loop removes it with cert kept.  The
        # --remove path below also holds.
        assert 'VEH-A' not in world.roster()
        assert world.retired == [] and world.has_cert('VEH-A')
    if not proven:                 # removing it keeps the unproven certificate
        assert world.run('2026-10-15', '--remove', 'VEH-A') == 0
        assert 'VEH-A' not in world.roster() and world.retired == [] and world.has_cert('VEH-A')


def test_preexisting_certificate_is_never_resumed_as_roster_minted(world, monkeypatch):
    """F1: a crash before the interval opens cannot flip mintedByRoster; each vehicle's
    row keeps the flag it was assigned when first written.

    Changed in lane L cycle 2: vehicles with pre-existing certs (fweProvisioned=True)
    dropped from the fixture because A1 refuses them under FWE_LIVE_DRIVES_ENABLED=False.
    All three vehicles are now roster-minted (FWE=False), so every stranded row carries
    mintedByRoster=True throughout, which this test now verifies.
    """
    _three_vehicles(world, monkeypatch)
    world.crash['put_interval.before'] = 2      # the two first-ranked vehicles die before their interval
    assert world.run(D0) == 1
    stranded = {k: v for k, v in world.roster().items() if v['state'] == 'provisioning'}
    assert stranded and all(v['mintedByRoster'] is True for v in stranded.values()), stranded
    assert world.run(D0) == 0
    _assert_all_live(world)



# ── removal: a crash at each step, a re-run on the same day and on a later day ─

REMOVE_CRASH_POINTS = ['close_interval.before', 'close_interval.after',
                       'retire.before', 'retire.after']


def _plan_drive(world, vid, plan_date, start_soc):
    """A planned drive on plan_date: the SoC evidence the closing session reads."""
    world.plan.put_item(Item={'planDate': plan_date, 'sk': f'{vid}#001', 'vehicleId': vid,
                              'kind': 'drive', 'status': 'DONE',
                              'startSocPct': _mod._decimal(start_soc)})


def _assert_a_removed(world, removal_date):
    roster = world.roster()
    assert 'VEH-A' not in roster, roster
    ivs = world.intervals('VEH-A')
    assert [(i['coverageKey'], i.get('untilDate')) for i in ivs] == [(f'live#{D0}', removal_date)], ivs
    assert world.retired == ['VEH-A'], world.retired          # retired once, only A
    assert not world.has_cert('VEH-A')
    # VEH-C and VEH-F are roster-minted but still live (not removed): certs intact.
    assert world.has_cert('VEH-C') and world.has_cert('VEH-F')
    assert roster['VEH-C']['state'] == roster['VEH-F']['state'] == 'live'


@pytest.mark.parametrize('point', REMOVE_CRASH_POINTS)
def test_removal_converges_and_writes_one_closing_session(world, monkeypatch, point):
    """N1 / F5: a removal that dies at any step finishes on the next run, also when that
    run is on a later day, and writes exactly one closing session (for the last live day)."""
    _three_vehicles(world, monkeypatch)
    assert world.run(D0) == 0
    _plan_drive(world, 'VEH-A', D1, 30.0)        # below any day-start draw (40-80 %)
    _plan_drive(world, 'VEH-A', D2, 30.0)
    world.crash[point] = 1
    assert world.run(D2, '--remove', 'VEH-A') == 1
    assert world.crash[point] == 0
    later = '2026-10-15'
    assert world.run(later, '--remove', 'VEH-A') == 0
    # A crash before the interval closed leaves A live until the re-run closes it.
    closed_at = later if point == 'close_interval.before' else D2
    _assert_a_removed(world, closed_at)
    last_live = (datetime.date.fromisoformat(closed_at) - datetime.timedelta(days=1)).isoformat()
    if last_live > D2:
        _plan_drive(world, 'VEH-A', last_live, 30.0)   # not planned in this test: none expected
    sessions = world.charging('VEH-A')
    expected = [D1] if closed_at == D2 else ([D2] if last_live == D2 else [])
    assert [s['sessionStartTime'][:10] for s in sessions] == expected, sessions
    # The id carries the date, so a vehicle removed twice never repeats one (issue
    # 2026-10-17-live-tier-session-ids-repeat-daily; ADP refuses a repeated session id).
    import hashlib
    for s in sessions:
        day = s['sessionStartTime'][:10]
        assert s['sessionId'] == 'live-' + hashlib.sha256(
            f'VEH-A|closing-VEH-A-{day}'.encode()).hexdigest()[:32], s
    assert world.run('2026-10-16', '--remove', 'VEH-A') == 0   # nothing more is written
    assert len(world.charging('VEH-A')) == len(expected)


def test_removal_without_planned_soc_writes_no_closing_session(world, monkeypatch):
    """Review c3 W-A1: with no planned SoC (e.g. an FWE vehicle while its drives are off)
    nothing is known to charge, so no closing session is invented from a placeholder."""
    _three_vehicles(world, monkeypatch)
    assert world.run(D0) == 0
    assert world.run(D2, '--remove', 'VEH-A') == 0
    _assert_a_removed(world, D2)
    assert world.charging('VEH-A') == []


def test_stranded_provisioning_row_with_a_roster_minted_cert_is_retired(world, monkeypatch):
    """F4: a run that minted A's certificate and died leaves A 'provisioning'; when A no
    longer holds a slot (here --remove), the next run retires that certificate."""
    _three_vehicles(world, monkeypatch)
    world.crash['tag'] = 1                       # A minted, then the run dies for A
    assert world.run(D0) == 1
    assert world.roster()['VEH-A']['state'] == 'provisioning'
    assert world.run(D1, '--remove', 'VEH-A') == 0
    assert 'VEH-A' not in world.roster()
    assert world.retired == ['VEH-A'] and not world.has_cert('VEH-A')
    assert world.intervals('VEH-A') == []
    assert world.has_cert('VEH-C') and world.has_cert('VEH-F')


def test_stranded_provisioning_row_with_a_preexisting_cert_is_not_retired(world, monkeypatch):
    """F1 + F4: the same sweep never retires a certificate that predates the roster.

    Changed in lane L cycle 2: uses FWE_LIVE_DRIVES_ENABLED=True with cert=True for all
    three vehicles (pre-existing / fweProvisioned=True), because under FWE=False A1 would
    refuse fweProvisioned vehicles and no provisioning rows would be written.  No minting
    happens; all three get fwe mode.  VEH-C and VEH-F are removed via --remove; their
    pre-existing certs must not be retired (mintedByRoster=False for all).
    """
    from simulation.live_tier import planner as _planner
    monkeypatch.setattr(_planner, 'FWE_LIVE_DRIVES_ENABLED', True)
    world.mp.setattr(_mod, 'SIZE_SPLIT', {25: {'demo-rental-carshare': 0, FLEET: 3,
                                              'demo-field-service': 0,
                                              'demo-city-public': 0}})
    world.add_vehicle('VEH-A', cert=True)
    world.add_vehicle('VEH-C', cert=True)
    world.add_vehicle('VEH-F', cert=True)
    world.crash['put_interval.before'] = 3       # every vehicle dies before its interval
    assert world.run(D0) == 1
    assert world.run(D1, '--remove', 'VEH-C', '--remove', 'VEH-F') == 0
    roster = world.roster()
    assert 'VEH-C' not in roster and 'VEH-F' not in roster
    assert world.retired == []
    assert world.has_cert('VEH-C') and world.has_cert('VEH-F')
    assert roster['VEH-A']['state'] == 'live' and roster['VEH-A']['mintedByRoster'] is False


def test_refused_and_unlocated_vehicles_are_replaced_by_the_next_ranked(world, monkeypatch, capsys):
    """F6 / F8 / L4: a provisioning refusal or a vehicle without a location is skipped,
    leaves nothing behind, and the next ranked vehicle takes the slot; the run exits 0.
    Changed in lane L cycle 2: FWE_LIVE_DRIVES_ENABLED=False (minting tier, rule 1).
    """
    from simulation.live_tier import planner as _planner
    monkeypatch.setattr(_planner, 'FWE_LIVE_DRIVES_ENABLED', False)
    world.mp.setattr(_mod, 'SIZE_SPLIT', {25: {'demo-rental-carshare': 0, FLEET: 2,
                                              'demo-field-service': 0,
                                              'demo-city-public': 0}})
    for vid in ('VEH-P', 'VEH-Q', 'VEH-R', 'VEH-S'):
        world.add_vehicle(vid, location=None if vid == 'VEH-Q' else LOC)
    order = [v['vehicleId'] for v in _mod.rank_vehicles(
        _mod.discover(_mod.boto3.Session(), STAGE)[FLEET], n=4)]
    refused_vid = next(v for v in order if v != 'VEH-Q')
    world.refuse[refused_vid] = 'not_onboard'
    assert world.run(D0) == 0
    out = capsys.readouterr().out
    expected = [v for v in order if v not in ('VEH-Q', refused_vid)][:2]
    roster = world.roster()
    assert sorted(roster) == sorted(expected), (order, roster)
    assert {r['state'] for r in roster.values()} == {'live'}
    for vid in ('VEH-Q', refused_vid):
        assert world.intervals(vid) == [] and not world.has_cert(vid)
    assert f'[!] {refused_vid} refused: not_onboard' in out
    assert '[!] VEH-Q refused: no locationId' in out
    assert f'{FLEET}: 2/2 (added 2, minted 2, removed 0, refused 2)' in out



def test_discover_counts_only_certificates_the_roster_did_not_mint_as_fwe(world):
    """F7: a certificate the roster minted (its row says mintedByRoster) does not make the
    vehicle FWE-provisioned; a certificate with no roster-minted row does."""
    world.add_vehicle('VEH-M')                 # will get a roster-minted certificate
    world.add_vehicle('VEH-E', cert=True)      # certificate from elsewhere (FWE holder)
    world.add_vehicle('VEH-N')                 # no certificate
    world.certs.put_item(Item={'vehicleId': 'VEH-M', 'certificateArn': 'arn:cert/new/VEH-M',
                               'createdAt': '2026-10-12T01:00:00'})
    world.plan.put_item(Item={'planDate': 'roster', 'sk': 'VEH-M', 'vehicleId': 'VEH-M',
                              'fleetId': FLEET, 'mode': 'mqtt_direct', 'state': 'live',
                              'mintedByRoster': True, 'addedAt': D0})
    got = {v['vehicleId']: v['fweProvisioned']
           for v in _mod.discover(_mod.boto3.Session(), STAGE)[FLEET]}
    assert got == {'VEH-M': False, 'VEH-E': True, 'VEH-N': False}, got



def test_roster_minted_needs_the_certificate_id_the_roster_recorded():
    """F1 / c4 C1: the evidence rule. Only the id the writer returned to the roster counts;
    an attempt stamp or a certificate created after it is no evidence."""
    row = {'mintedByRoster': True, 'mintAttemptAt': '2026-10-12T10:00:00.000001',
           'mintedCertificateId': 'cid-1'}
    assert _mod._roster_minted(row, 'cid-1') is True
    assert _mod._roster_minted(row, 'cid-2') is False                  # someone else's certificate
    assert _mod._roster_minted(row, '') is False                       # a row without an id
    assert _mod._roster_minted(row, None) is False                     # no certificate
    no_id = {k: v for k, v in row.items() if k != 'mintedCertificateId'}
    assert _mod._roster_minted(no_id, 'cid-1') is False                # attempt only
    assert _mod._roster_minted(no_id, '') is False
    assert _mod._roster_minted(dict(row, mintedCertificateId=''), '') is False
    assert _mod._roster_minted(dict(row, mintedByRoster=False), 'cid-1') is False


def test_removal_with_no_location_row_still_closes_and_retires(world, monkeypatch, capsys):
    """F8: a missing fleet-locations row skips only the closing session; the interval
    still closes and the roster-minted certificate is still retired."""
    _three_vehicles(world, monkeypatch)
    assert world.run(D0) == 0
    _plan_drive(world, 'VEH-A', D1, 30.0)
    world.locs.delete_item(Key={'fleetId': FLEET, 'locationId': LOC})
    assert world.run(D2, '--remove', 'VEH-A') == 0
    _assert_a_removed(world, D2)
    assert world.charging('VEH-A') == []
    assert '[!] VEH-A: no fleet-locations row' in capsys.readouterr().out


def test_a_vehicle_whose_add_failed_keeps_its_slot(world):
    """F6: a vehicle whose add raised (not a refusal) keeps its slot, so no replacement
    is minted for it; the next run resumes it instead.
    Changed in lane L cycle 2: FWE_LIVE_DRIVES_ENABLED=False (minting tier, rule 1).
    """
    from simulation.live_tier import planner as _planner
    world.mp.setattr(_planner, 'FWE_LIVE_DRIVES_ENABLED', False)
    for vid in ('VEH-K1', 'VEH-K2', 'VEH-K3'):
        world.add_vehicle(vid)
    order = [v['vehicleId'] for v in _mod.rank_vehicles(
        _mod.discover(_mod.boto3.Session(), STAGE)[FLEET], n=3)]
    world.crash['tag'] = 1                       # the first-ranked vehicle dies after its mint
    assert world.run(D0) == 1
    roster = world.roster()
    assert roster[order[0]]['state'] == 'provisioning'
    assert roster[order[1]]['state'] == 'live'
    assert order[2] not in roster and world.minted == order[:2], (order, world.minted)
    assert world.run(D0) == 0
    assert {k: v['state'] for k, v in world.roster().items()} == {order[0]: 'live', order[1]: 'live'}
    assert world.minted == order[:2] and world.retired == []


@pytest.mark.parametrize('crash_point', ['provision.before', 'put_interval.after'])
def test_resumed_provisioning_vehicle_keeps_slot_when_check_fails(world, monkeypatch, crash_point):
    """W1: a resumed 'provisioning' vehicle whose eligibility check raises keeps its slot;

    no replacement is minted and the run exits 1.  Covers two crash points:
    provision.before (vehicle has no interval) and put_interval.after (has an open interval).

    Four no-cert, non-FWE vehicles; fleet size 3.  Run 1 crashes the top-ranked vehicle.
    Run 2 fails the check for the provisioning vehicle.
    """
    from simulation.live_tier import planner as _planner
    monkeypatch.setattr(_planner, 'FWE_LIVE_DRIVES_ENABLED', False)
    world.mp.setattr(_mod, 'SIZE_SPLIT', {25: {'demo-rental-carshare': 0, FLEET: 3,
                                              'demo-field-service': 0,
                                              'demo-city-public': 0}})
    for vid in ('VEH-W1A', 'VEH-W1B', 'VEH-W1C', 'VEH-W1D'):
        world.add_vehicle(vid)              # no cert → fweProvisioned=False
    order = [v['vehicleId'] for v in _mod.rank_vehicles(
        _mod.discover(_mod.boto3.Session(), STAGE)[FLEET], n=4)]
    victim = order[0]
    world.crash[crash_point] = 1
    assert world.run(D0) == 1               # run 1: victim crashes, row left provisioning
    assert world.roster()[victim]['state'] == 'provisioning', (
        f'expected {victim} provisioning after crash; roster={world.roster()}')
    minted_after_run1 = list(world.minted)

    # Run 2: eligibility check raises for the provisioning vehicle.
    orig_check = _mod._check_eligibility
    def _fail_for_victim(session, stage, vehicle, *, _victim=victim, **kw):
        if vehicle['vehicleId'] == _victim:
            raise RuntimeError('simulated throttle')
        return orig_check(session, stage, vehicle, **kw)
    monkeypatch.setattr(_mod, '_check_eligibility', _fail_for_victim)
    assert world.run(D1) == 1               # exits 1 because check failed

    roster = world.roster()
    assert victim in roster, 'resumed provisioning vehicle must keep its slot on check failure'
    assert roster[victim]['state'] == 'provisioning'
    assert world.minted == minted_after_run1, 'no replacement must be minted'


def test_fwe_provisioning_row_resumed_as_mqtt_direct_when_flag_off(world, monkeypatch):
    """S3: a 'provisioning' row with mode='fwe' must be resumed as mqtt_direct when
    FWE_LIVE_DRIVES_ENABLED is False, because the certificate may have disappeared
    since the run crashed.  Vehicle has fweProvisioned=False (no cert now) but a
    prior row that recorded mode='fwe'."""
    from simulation.live_tier import planner as _planner
    monkeypatch.setattr(_planner, 'FWE_LIVE_DRIVES_ENABLED', False)
    world.add_vehicle('VEH-S3')   # no cert → fweProvisioned=False; passes A1 (flag off OK for non-FWE)
    # Inject a 'provisioning' row that says mode='fwe' (a prior run crashed while the cert existed).
    world.plan.put_item(Item={'planDate': 'roster', 'sk': 'VEH-S3', 'vehicleId': 'VEH-S3',
                              'vin': '1MRD', 'fleetId': FLEET, 'mode': 'fwe',
                              'state': 'provisioning', 'mintedByRoster': True,
                              'mintAttemptAt': D0, 'addedAt': D0, 'rank': 1, 'locationId': LOC})
    assert world.run(D1) == 0
    roster = world.roster()
    assert roster['VEH-S3']['mode'] == 'mqtt_direct', (
        'resumed fwe row must use mqtt_direct when FWE flag is off; '
        f'got mode={roster["VEH-S3"]["mode"]!r}')


def test_stranded_row_is_retired_only_on_evidence_not_on_its_flag(world, monkeypatch):
    """F1 / F4 / c4 C1: a 'provisioning' row that says mintedByRoster=True and stamped an
    attempt, but recorded no certificate id, does not own the certificate row, even one
    created after the attempt: the sweep keeps it."""
    world.add_vehicle('VEH-X')
    world.certs.put_item(Item={'vehicleId': 'VEH-X', 'certificateArn': 'arn:cert/other',
                               'certificateId': 'cid-other', 'createdAt': '2026-10-12T10:00:00'})
    world.plan.put_item(Item={'planDate': 'roster', 'sk': 'VEH-X', 'vehicleId': 'VEH-X',
                              'vin': 'X', 'fleetId': FLEET, 'mode': 'mqtt_direct',
                              'state': 'provisioning', 'mintedByRoster': True,
                              'mintAttemptAt': '2026-10-12T09:00:00', 'addedAt': D0})
    assert world.run(D1, '--remove', 'VEH-X') == 0
    assert 'VEH-X' not in world.roster()
    assert world.retired == [] and world.has_cert('VEH-X')


def test_certificate_minted_elsewhere_after_a_crashed_attempt_is_never_the_rosters(world, monkeypatch, capsys):
    """c4 C1 (a): the roster stamps its attempt and dies before minting; another writer
    then mints A. Neither the resume nor a later removal treats that certificate as the
    roster's: it is not tagged, not retired, and the operator is told."""
    _three_vehicles(world, monkeypatch)
    world.crash['provision.before'] = 1
    assert world.run(D0) == 1
    assert world.roster()['VEH-A']['state'] == 'provisioning'
    world.outside_mint('VEH-A')
    capsys.readouterr()
    assert world.run(D1) == 0
    assert '[!] VEH-A: has a certificate the roster cannot prove it minted' in capsys.readouterr().out
    roster = world.roster()
    assert roster['VEH-A']['state'] == 'live' and roster['VEH-A']['mintedByRoster'] is False
    assert world.minted == ['VEH-F', 'VEH-C'] and world.tagged == ['VEH-F', 'VEH-C']
    assert world.run(D2, '--remove', 'VEH-A') == 0
    assert 'VEH-A' not in world.roster()
    assert world.retired == [] and world.has_cert('VEH-A') and world.tagged == ['VEH-F', 'VEH-C']


def test_certificate_minted_elsewhere_is_kept_by_the_stranded_row_sweep(world, monkeypatch):
    """c4 C1 (a), the sweep path: the stranded row is removed without its next resume."""
    _three_vehicles(world, monkeypatch)
    world.crash['provision.before'] = 1
    assert world.run(D0) == 1
    world.outside_mint('VEH-A')
    assert world.run(D1, '--remove', 'VEH-A') == 0
    assert 'VEH-A' not in world.roster()
    assert world.retired == [] and world.has_cert('VEH-A') and 'VEH-A' not in world.tagged


def test_a_mint_race_then_a_later_failure_never_makes_the_certificate_the_rosters(world, monkeypatch):
    """c4 C1 (b): another writer mints A between the roster's read and its call (the
    writer answers already_has_certificate), then the same add dies before going live.
    The row still carries the attempt stamp; the next removal keeps the certificate."""
    _three_vehicles(world, monkeypatch)
    world.race.add('VEH-A')
    # Crash A's own put_interval, once (the other vehicles' intervals open normally).
    calls = {'n': 0}
    import _lib.record_coverage as rc
    put = rc.put_interval

    def put_a(*a, **kw):
        if kw.get('vehicle_id') == 'VEH-A' and calls['n'] == 0:
            calls['n'] += 1
            raise Crash('crash at A put_interval')
        return put(*a, **kw)
    monkeypatch.setattr(rc, 'put_interval', put_a)
    assert world.run(D0) == 1
    row = world.roster()['VEH-A']
    assert row['state'] == 'provisioning' and row.get('mintAttemptAt') and calls['n'] == 1
    assert 'mintedCertificateId' not in row
    assert world.run(D1, '--remove', 'VEH-A') == 0
    assert 'VEH-A' not in world.roster()
    assert world.retired == [] and world.has_cert('VEH-A') and world.tagged == ['VEH-F', 'VEH-C'] and world.minted == ['VEH-F', 'VEH-C']


def test_a_live_vehicles_certificate_reminted_elsewhere_is_not_retired(world, monkeypatch, capsys):
    """c4 C1, live rows too: after A went live with the roster's certificate, someone
    retired it and minted another. Removing A keeps that other certificate."""
    _three_vehicles(world, monkeypatch)
    assert world.run(D0) == 0
    assert world.roster()['VEH-A']['mintedByRoster'] is True
    world.certs.delete_item(Key={'vehicleId': 'VEH-A'})
    world.outside_mint('VEH-A')
    capsys.readouterr()
    assert world.run(D2, '--remove', 'VEH-A') == 0
    assert '[!] VEH-A: certificate kept' in capsys.readouterr().out
    assert 'VEH-A' not in world.roster()
    assert world.retired == [] and world.has_cert('VEH-A')
    assert [(i['coverageKey'], i.get('untilDate')) for i in world.intervals('VEH-A')] == [(f'live#{D0}', D2)]



# ── a removal that stopped after closing the interval (review c4 W1) ─────────

def test_a_removal_stopped_after_closing_the_interval_is_finished_by_a_plain_run(world, monkeypatch, capsys):
    """c4 W1: `--remove A` dies after A's interval closed; the next run has no --remove.
    A must not stay 'live' with a closed interval (it would hold a slot and produce
    nothing): that run finishes the removal, once, and says so."""
    _three_vehicles(world, monkeypatch)
    assert world.run(D0) == 0
    _plan_drive(world, 'VEH-A', D1, 30.0)
    world.crash['retire.before'] = 1
    assert world.run(D2, '--remove', 'VEH-A') == 1
    assert world.roster()['VEH-A']['state'] == 'live'          # half removed
    capsys.readouterr()
    assert world.run('2026-10-15') == 0                        # no --remove
    out = capsys.readouterr().out
    assert f'[!] VEH-A: its live interval closed on {D2}' in out
    _assert_a_removed(world, D2)
    assert [s['sessionStartTime'][:10] for s in world.charging('VEH-A')] == [D1]
    assert f'{FLEET}: 2/3 (added 0, minted 0, removed 1, refused 0)' in out


def test_a_stranded_row_whose_removal_stopped_is_finished_not_resumed(world, monkeypatch, capsys):
    """c4 W1 (related): a 'provisioning' row whose interval was opened, then closed by a
    removal that died, used to raise 'already closed' on every later run that gave it a
    slot. Now any run finishes the removal and retires the roster's certificate once."""
    _three_vehicles(world, monkeypatch)
    calls = {'n': 0}
    import _lib.record_coverage as rc
    put = rc.put_interval

    def put_then_crash(*a, **kw):
        out = put(*a, **kw)
        if kw.get('vehicle_id') == 'VEH-A' and calls['n'] == 0:
            calls['n'] += 1
            raise Crash('crash after A put_interval')
        return out
    monkeypatch.setattr(rc, 'put_interval', put_then_crash)
    assert world.run(D0) == 1
    assert world.roster()['VEH-A']['state'] == 'provisioning'
    world.crash['retire.before'] = 1
    assert world.run(D1, '--remove', 'VEH-A') == 1             # interval closed, then dies
    assert world.roster()['VEH-A']['state'] == 'provisioning'
    assert world.run(D2) == 0                                  # A ranks into a slot again
    assert '[!] VEH-A: its live interval closed on' in capsys.readouterr().out
    roster = world.roster()
    assert 'VEH-A' not in roster
    assert world.retired == ['VEH-A'] and not world.has_cert('VEH-A')
    assert [(i['coverageKey'], i.get('untilDate')) for i in world.intervals('VEH-A')] == [(f'live#{D0}', D1)]
    assert world.has_cert('VEH-C') and world.has_cert('VEH-F')



def test_a_writer_result_without_a_certificate_id_proves_nothing(world, monkeypatch, capsys):
    """c4 C1: the evidence is the id the writer returns. A success result without one
    (outside the writer's contract) fails the add, and the certificate it left is then
    unproven: kept, untagged, reported, never retired."""
    import vehicle_cert_provision as vcp
    _three_vehicles(world, monkeypatch)
    real = vcp.provision_for_operator

    def no_id(session, **kw):
        out = real(session, **kw)
        return {k: v for k, v in out.items() if k != 'certificateId'}
    monkeypatch.setattr(vcp, 'provision_for_operator', no_id)
    assert world.run(D0) == 1
    assert 'no certificateId' in capsys.readouterr().out
    row = world.roster()['VEH-A']
    assert row['state'] == 'provisioning' and 'mintedCertificateId' not in row
    monkeypatch.setattr(vcp, 'provision_for_operator', real)
    assert world.run(D1) == 0
    assert '[!] VEH-A: has a certificate the roster cannot prove it minted' in capsys.readouterr().out
    assert world.roster()['VEH-A']['mintedByRoster'] is False and world.tagged == []
    assert world.run(D2, '--remove', 'VEH-A') == 0
    assert world.retired == [] and world.has_cert('VEH-A') and world.minted == ['VEH-A', 'VEH-F', 'VEH-C']



# ── --remove lasts one run (user decision 2026-10-13) ────────────────────────

def test_help_says_remove_lasts_one_run(capsys):
    """The operator-facing contract: --remove is for one run; keep a vehicle out by
    passing it on every run or lowering --size."""
    with pytest.raises(SystemExit):
        _mod.parse_args(['--help'])
    out = ' '.join(capsys.readouterr().out.split())
    assert '--remove lasts for that one run only' in out
    assert 'To keep a vehicle out, pass --remove VEHICLE_ID on every roster run, or lower --size.' in out
    assert 'pass it on every run to keep the vehicle out' in out


def _dry_run(date, *extra):
    try:
        _mod.run(['--date', date, *extra])
    except SystemExit as exc:
        return exc.code
    return 0


def test_remove_lasts_one_run_and_the_dry_run_previews_it(world, monkeypatch, capsys):
    """A removed vehicle that still ranks inside the size comes back on the next run
    without --remove (new certificate, new interval); the dry run previews --remove the
    same way --apply applies it."""
    _three_vehicles(world, monkeypatch)
    assert world.run(D0) == 0
    capsys.readouterr()
    _dry_run(D1, '--remove', 'VEH-A')
    preview = capsys.readouterr().out
    assert 'VEH-A' not in preview and 'VEH-C' in preview and 'VEH-F' in preview, preview
    _dry_run(D1)
    assert 'VEH-A mode=mqtt_direct' in capsys.readouterr().out
    assert world.run(D1, '--remove', 'VEH-A') == 0
    assert 'VEH-A' not in world.roster() and world.retired == ['VEH-A']
    assert world.run(D2) == 0                      # no --remove: A is back
    row = world.roster()['VEH-A']
    assert row['state'] == 'live' and row['addedAt'] == D2 and row['mintedByRoster'] is True
    assert world.minted == ['VEH-A', 'VEH-F', 'VEH-C', 'VEH-A']
    assert [(i['coverageKey'], i.get('untilDate')) for i in world.intervals('VEH-A')] == [
        (f'live#{D0}', D1), (f'live#{D2}', None)]


# ── the dry-run guard is an operation allowlist (security review c1 W1) ──────

def _guarded_client(monkeypatch, service):
    """A real client on a guarded session, pointed at a dead endpoint (no Stubber:
    an unqueued Stubber would answer before the before-call guard runs)."""
    import botocore.config
    session = boto3.Session(region_name='us-west-2')
    _mod._install_dry_run_guard(session, STAGE)
    return session.client(service, endpoint_url='http://127.0.0.1:1', config=botocore.config.Config(
        retries={'total_max_attempts': 1}, connect_timeout=0.5, read_timeout=0.5))


@pytest.mark.parametrize('service, op, kwargs', [
    ('secretsmanager', 'get_secret_value', {'SecretId': 'cms/staging/vehicle-cert/X'}),
    ('dynamodb', 'put_item', {'TableName': 't', 'Item': {'k': {'S': 'v'}}}),
    ('iot', 'delete_certificate', {'certificateId': 'a' * 64}),
    ('iot', 'get_registration_code', {}),
    # Changed in lane L cycle 2: describe_table → refuses; A3 no longer uses a probe and
    # always reads the campaigns table directly (no describe_table in any path).
    ('dynamodb', 'describe_table', {'TableName': 'cms-staging-storage-live-plan'}),
])
def test_dry_run_guard_refuses_every_operation_it_does_not_list(monkeypatch, service, op, kwargs):
    from readonly_guard import ReadOnlyViolation
    client = _guarded_client(monkeypatch, service)
    with pytest.raises(ReadOnlyViolation, match='dry run refused'):
        getattr(client, op)(**kwargs)


@pytest.mark.parametrize('service, op, kwargs', [
    ('dynamodb', 'query', {'TableName': 't', 'KeyConditionExpression': 'k = :v',
                           'ExpressionAttributeValues': {':v': {'S': 'x'}}}),
    ('dynamodb', 'get_item', {'TableName': 't', 'Key': {'k': {'S': 'v'}}}),
    ('dynamodb', 'batch_get_item', {'RequestItems': {'t': {'Keys': [{'k': {'S': 'v'}}]}}}),
    ('athena', 'get_query_execution', {'QueryExecutionId': 'q'}),
    ('athena', 'get_query_results', {'QueryExecutionId': 'q'}),
])
def test_dry_run_guard_admits_the_reads_the_dry_run_makes(monkeypatch, service, op, kwargs):
    """Direction 2: each listed read reaches the network (the dead endpoint refuses it),
    so the guard did not stop it.
    Changed in lane L cycle 2: describe_table removed from admits; A3 no longer uses a
    probe and always reads the campaigns table directly, so describe_table is never called
    by the dry run and belongs in the refuses list.
    """
    import botocore.exceptions
    from readonly_guard import ReadOnlyViolation
    client = _guarded_client(monkeypatch, service)
    with pytest.raises(botocore.exceptions.EndpointConnectionError):
        try:
            getattr(client, op)(**kwargs)
        except ReadOnlyViolation as exc:  # pragma: no cover - the failure being tested for
            pytest.fail(f'guard refused a listed read: {exc}')



def test_a_real_dry_run_passes_the_guard_and_writes_nothing(world, monkeypatch, capsys):
    """Direction 2 of c1 W1, end to end: a dry run on a real boto3 session (moto behind
    it, the guard installed for real) makes only listed calls, prints the plan, and
    leaves every table as it was."""
    _three_vehicles(world, monkeypatch)
    assert world.run(D0) == 0
    before = {t.name: t.scan()['Items'] for t in (world.plan, world.cov, world.certs, world.sessions)}
    monkeypatch.setattr(_mod, 'boto3', boto3)            # the real module, real Session
    capsys.readouterr()
    assert _dry_run(D1) == 0
    out = capsys.readouterr().out
    assert 'VEH-A mode=mqtt_direct' in out and f'{FLEET}: 3/3' in out, out
    after = {t.name: t.scan()['Items'] for t in (world.plan, world.cov, world.certs, world.sessions)}
    assert after == before
