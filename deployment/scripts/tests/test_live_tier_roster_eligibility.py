# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for Fix A — roster eligibility checks (A1 FWE, A2 safety, A3-A5).

Each test is backed by the real moto table shapes so that ProjectionExpression
and KeyConditionExpression are validated by moto rather than swallowed by
MagicMock.

Suite run (from deployment/ with AWS creds unset)::

    env -u AWS_PROFILE -u AWS_SESSION_TOKEN \\
        AWS_ACCESS_KEY_ID=testing AWS_SECRET_ACCESS_KEY=testing \\
        ../.venv/bin/python -m pytest scripts/tests/test_live_tier_roster_eligibility.py -q
"""
from __future__ import annotations

import os
import sys

import boto3
import pytest
from moto import mock_aws

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import live_tier_roster as _mod  # noqa: E402

STAGE = 'staging'

# ── credential isolation ───────────────────────────────────────────────────────

@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    for key in list(os.environ):
        if key.startswith('AWS_'):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'testing')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'testing')
    monkeypatch.setenv('AWS_DEFAULT_REGION', 'us-west-2')


@pytest.fixture(autouse=True)
def _no_dnd_recalls(monkeypatch):
    """run() reads open do-not-drive recalls from ADP Athena once per run (A2c). Tests
    that are not about recalls get none; the A2c tests below set their own."""
    monkeypatch.setattr(_mod, '_open_dnd_recalls', lambda session, stage: {})


# ── shared moto table helpers ─────────────────────────────────────────────────

def _make_dtc_table(ddb):
    return ddb.create_table(
        TableName=f'cms-{STAGE}-storage-dtc-history',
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


def _make_groundings_table(ddb):
    return ddb.create_table(
        TableName=f'cms-{STAGE}-storage-vehicle-groundings',
        KeySchema=[
            {'AttributeName': 'vehicleId', 'KeyType': 'HASH'},
            {'AttributeName': 'actionId', 'KeyType': 'RANGE'},
        ],
        AttributeDefinitions=[
            {'AttributeName': 'vehicleId', 'AttributeType': 'S'},
            {'AttributeName': 'actionId', 'AttributeType': 'S'},
        ],
        BillingMode='PAY_PER_REQUEST',
    )


@pytest.fixture
def tables():
    """Yield (session, dtc_tbl, groundings_tbl) backed by real moto tables.

    Also creates an empty vehicles table: A2a reads the stored faultState
    (issue 2026-10-30-uds-dtc-path, F2; tested in test_live_tier_roster_fault_state_p0.py).
    """
    with mock_aws():
        ddb = boto3.resource('dynamodb', region_name='us-west-2')
        dtc = _make_dtc_table(ddb)
        groundings = _make_groundings_table(ddb)
        ddb.create_table(
            TableName=f'cms-{STAGE}-storage-vehicles',
            KeySchema=[{'AttributeName': 'vehicleId', 'KeyType': 'HASH'}],
            AttributeDefinitions=[{'AttributeName': 'vehicleId', 'AttributeType': 'S'}],
            BillingMode='PAY_PER_REQUEST',
        )
        session = boto3.Session(region_name='us-west-2')
        yield session, dtc, groundings


# ── A1: FWE eligibility gate ───────────────────────────────────────────────────

def test_a1_fwe_ineligible_when_flag_off(tables, monkeypatch):
    """A1: fweProvisioned vehicle is ineligible when FWE_LIVE_DRIVES_ENABLED is False."""
    from simulation.live_tier import planner as _pl
    monkeypatch.setattr(_pl, 'FWE_LIVE_DRIVES_ENABLED', False)
    session, _, _ = tables
    vehicle = {'vehicleId': 'VEH-FWE-001', 'vin': 'VEH-FWE-001', 'fweProvisioned': True}
    reason = _mod._check_eligibility(session, STAGE, vehicle, dnd_recalls={})
    assert reason is not None, 'FWE vehicle must be ineligible when flag is off'
    assert 'FWE' in reason, f'reason must mention FWE; got {reason!r}'
    assert 'FWE drives are off' in reason, f'reason must explain why; got {reason!r}'


def test_a1_fwe_eligible_when_flag_on(tables, monkeypatch):
    """A1: fweProvisioned vehicle is eligible when FWE_LIVE_DRIVES_ENABLED is True."""
    from simulation.live_tier import planner as _pl
    monkeypatch.setattr(_pl, 'FWE_LIVE_DRIVES_ENABLED', True)
    session, _, _ = tables
    vehicle = {'vehicleId': 'VEH-FWE-002', 'vin': 'VEH-FWE-002', 'fweProvisioned': True}
    reason = _mod._check_eligibility(session, STAGE, vehicle, dnd_recalls={})
    assert reason is None, f'FWE vehicle must be eligible when flag is on; got {reason!r}'


def test_a1_non_fwe_eligible_regardless_of_flag(tables, monkeypatch):
    """A1: non-FWE vehicle is eligible regardless of FWE_LIVE_DRIVES_ENABLED."""
    from simulation.live_tier import planner as _pl
    for flag in (True, False):
        monkeypatch.setattr(_pl, 'FWE_LIVE_DRIVES_ENABLED', flag)
        session, _, _ = tables
        vehicle = {'vehicleId': 'VEH-NON-001', 'vin': 'VEH-NON-001', 'fweProvisioned': False}
        reason = _mod._check_eligibility(session, STAGE, vehicle, dnd_recalls={})
        assert reason is None, (
            f'non-FWE vehicle must be eligible (flag={flag}); got {reason!r}')


# ── A1 behavioural: skip fills slot from next-ranked vehicle ──────────────────

def test_a1_dry_run_fwe_skip_next_vehicle_takes_slot(monkeypatch, capsys):
    """A1 skip: next-ranked vehicle takes the slot; the count is still n.

    Mutant to catch: a skip that merely subtracts from the chosen set instead
    of trying the next vehicle (chosen = ordered[:n] style).
    """
    from simulation.live_tier import planner as _pl
    monkeypatch.setattr(_pl, 'FWE_LIVE_DRIVES_ENABLED', False)

    # 2 FWE (ineligible) then 3 non-FWE; fleet needs 2
    fleet_id = 'demo-field-service'
    fwe_vehicles = [
        {'vehicleId': f'VEH-FWE-{i:03d}', 'vin': f'V{i}', 'locationId': 'loc-0',
         'fuelType': 'BEV', 'fweProvisioned': True}
        for i in range(2)
    ]
    non_fwe_vehicles = [
        {'vehicleId': f'VEH-NON-{i:03d}', 'vin': f'N{i}', 'locationId': 'loc-0',
         'fuelType': 'BEV', 'fweProvisioned': False}
        for i in range(3)
    ]
    all_vehicles = fwe_vehicles + non_fwe_vehicles
    fleet_vehicles = {fid: all_vehicles if fid == fleet_id else all_vehicles
                      for fid in _mod.DEMO_FLEETS}

    from unittest.mock import MagicMock
    plan_tbl = MagicMock()
    plan_tbl.get_item.return_value = {}
    plan_tbl.query.return_value = {'Items': []}
    ddb_res = MagicMock()
    ddb_res.Table.return_value = plan_tbl
    session_mock = MagicMock()
    session_mock.resource.return_value = ddb_res

    boto3_mock = MagicMock()
    boto3_mock.Session.return_value = session_mock
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)
    monkeypatch.setattr(_mod, 'discover', lambda s, st: fleet_vehicles, raising=False)
    monkeypatch.setattr(_mod, 'booked_share', lambda s, st, **kw: {}, raising=False)
    monkeypatch.setattr(_mod, '_install_dry_run_guard', lambda s, st: None, raising=False)
    monkeypatch.setattr(_mod, 'RENTAL_IN_STEP1', True, raising=False)
    # Force SIZE_SPLIT so field-service fleet needs exactly 2
    monkeypatch.setattr(_mod, 'SIZE_SPLIT', {25: {f: 2 for f in _mod.DEMO_FLEETS}})

    with pytest.raises(SystemExit) as ei:
        _mod.run(['--size', '25'])
    assert ei.value.code == 0, f'expected exit 0; got {ei.value.code}'

    out = capsys.readouterr().out
    # Two non-FWE vehicles must appear as chosen (mode=mqtt_direct); which two
    # depends on sha256 ranking — check count rather than specific IDs.
    chosen_non_fwe = [v['vehicleId'] for v in non_fwe_vehicles
                      if f'{v["vehicleId"]} mode=mqtt_direct' in out]
    assert len(chosen_non_fwe) == 2, (
        f'exactly 2 non-FWE vehicles must be chosen (next-rank after FWE skip); '
        f'got {chosen_non_fwe} — output:\n{out}')
    # FWE vehicles must appear as skipped lines
    for v in fwe_vehicles:
        assert f'[!] {v["vehicleId"]} skipped:' in out, (
            f'{v["vehicleId"]} must appear as skipped; output:\n{out}')


# ── A2a: P0 DTC code check ─────────────────────────────────────────────────────

def test_a2a_active_p0_code_ineligible(tables, monkeypatch):
    """A2a: vehicle with an ACTIVE P0 code is ineligible."""
    from simulation.live_tier import planner as _pl
    monkeypatch.setattr(_pl, 'FWE_LIVE_DRIVES_ENABLED', False)
    session, dtc_tbl, _ = tables
    vid = 'VEH-P0-001'
    p0_code = next(iter(_pl.P0_EXCLUDED_CODES))  # any P0 code
    dtc_tbl.put_item(Item={'vehicleId': vid, 'timestamp': 1000, 'code': p0_code,
                           'status': 'ACTIVE'})
    vehicle = {'vehicleId': vid, 'vin': vid, 'fweProvisioned': False}
    reason = _mod._check_eligibility(session, STAGE, vehicle, dnd_recalls={})
    assert reason is not None, 'vehicle with ACTIVE P0 code must be ineligible'
    assert 'P0' in reason.upper() or p0_code in reason, (
        f'reason must mention P0 codes; got {reason!r}')
    assert p0_code in reason, f'reason must name the code; got {reason!r}'


def test_a2a_cleared_p0_code_eligible(tables, monkeypatch):
    """A2a: vehicle with a CLEARED (not ACTIVE) P0 code is eligible."""
    from simulation.live_tier import planner as _pl
    monkeypatch.setattr(_pl, 'FWE_LIVE_DRIVES_ENABLED', False)
    session, dtc_tbl, _ = tables
    vid = 'VEH-P0-002'
    p0_code = next(iter(_pl.P0_EXCLUDED_CODES))
    dtc_tbl.put_item(Item={'vehicleId': vid, 'timestamp': 1000, 'code': p0_code,
                           'status': 'CLEARED'})
    vehicle = {'vehicleId': vid, 'vin': vid, 'fweProvisioned': False}
    reason = _mod._check_eligibility(session, STAGE, vehicle, dnd_recalls={})
    assert reason is None, f'CLEARED P0 code must not block eligibility; got {reason!r}'


def test_a2a_active_non_p0_code_eligible(tables, monkeypatch):
    """A2a: vehicle with an ACTIVE non-P0 code is eligible."""
    from simulation.live_tier import planner as _pl
    monkeypatch.setattr(_pl, 'FWE_LIVE_DRIVES_ENABLED', False)
    session, dtc_tbl, _ = tables
    vid = 'VEH-NON-P0'
    dtc_tbl.put_item(Item={'vehicleId': vid, 'timestamp': 1000, 'code': 'P0420',
                           'status': 'ACTIVE'})  # P0420 is in FAULT_ALLOWLIST, not P0_EXCLUDED_CODES
    vehicle = {'vehicleId': vid, 'vin': vid, 'fweProvisioned': False}
    reason = _mod._check_eligibility(session, STAGE, vehicle, dnd_recalls={})
    assert reason is None, f'active non-P0 code must not block eligibility; got {reason!r}'


def test_a2a_bare_code_matches_p0_family(tables, monkeypatch):
    """A2a: bare code matches P0 entry via first-underscore prefix rule.

    'B0001' matches 'B0001_FIRE' (bare prefix); 'B0001' itself is NOT in
    P0_EXCLUDED_CODES, so only the bare-code path catches it.
    Mutant to catch: bare-code match removed (only exact-match check kept).
    """
    from simulation.live_tier import planner as _pl
    monkeypatch.setattr(_pl, 'FWE_LIVE_DRIVES_ENABLED', False)
    session, dtc_tbl, _ = tables
    # 'B0001_FIRE' is in P0_EXCLUDED_CODES; 'B0001' (bare) is NOT.
    assert 'B0001_FIRE' in _pl.P0_EXCLUDED_CODES, 'test assumes B0001_FIRE in P0_EXCLUDED_CODES'
    assert 'B0001' not in _pl.P0_EXCLUDED_CODES, 'test assumes B0001 NOT directly in P0_EXCLUDED_CODES'
    bare_code = 'B0001'
    vid = 'VEH-BARE-001'
    dtc_tbl.put_item(Item={'vehicleId': vid, 'timestamp': 1000,
                           'code': bare_code, 'status': 'ACTIVE'})
    vehicle = {'vehicleId': vid, 'vin': vid, 'fweProvisioned': False}
    reason = _mod._check_eligibility(session, STAGE, vehicle, dnd_recalls={})
    assert reason is not None, (
        f'bare code {bare_code!r} matching B0001_FIRE must block eligibility; '
        f'bare-code match may be missing')
    assert bare_code in reason, f'reason must name the bare code; got {reason!r}'


# ── A2b: open grounding check ─────────────────────────────────────────────────

def test_a2b_open_grounding_ineligible(tables, monkeypatch):
    """A2b: vehicle with an open grounding (openFleetId present) is ineligible."""
    from simulation.live_tier import planner as _pl
    monkeypatch.setattr(_pl, 'FWE_LIVE_DRIVES_ENABLED', False)
    session, _, groundings_tbl = tables
    vid = 'VEH-GRD-001'
    groundings_tbl.put_item(Item={'vehicleId': vid, 'actionId': 'ACT-001',
                                  'openFleetId': 'demo-fleet-1',
                                  'groundedAt': '2026-10-01T00:00:00Z'})
    vehicle = {'vehicleId': vid, 'vin': vid, 'fweProvisioned': False}
    reason = _mod._check_eligibility(session, STAGE, vehicle, dnd_recalls={})
    assert reason is not None, 'vehicle with open grounding must be ineligible'
    assert 'ACT-001' in reason or 'grounding' in reason.lower(), (
        f'reason must mention grounding; got {reason!r}')


def test_a2b_closed_grounding_eligible(tables, monkeypatch):
    """A2b: vehicle whose grounding was returned to service (openFleetId removed) is eligible."""
    from simulation.live_tier import planner as _pl
    monkeypatch.setattr(_pl, 'FWE_LIVE_DRIVES_ENABLED', False)
    session, _, groundings_tbl = tables
    vid = 'VEH-GRD-002'
    # Closed grounding: no openFleetId attribute
    groundings_tbl.put_item(Item={'vehicleId': vid, 'actionId': 'ACT-002',
                                  'groundedAt': '2026-10-01T00:00:00Z',
                                  'returnedAt': '2026-10-03T00:00:00Z'})
    vehicle = {'vehicleId': vid, 'vin': vid, 'fweProvisioned': False}
    reason = _mod._check_eligibility(session, STAGE, vehicle, dnd_recalls={})
    assert reason is None, f'closed grounding must not block eligibility; got {reason!r}'


def test_a2b_grounding_reason_names_action_id(tables, monkeypatch):
    """A2b: the skip reason for an open grounding names its actionId.

    Mutant to catch: grounding check removed entirely.
    """
    from simulation.live_tier import planner as _pl
    monkeypatch.setattr(_pl, 'FWE_LIVE_DRIVES_ENABLED', False)
    session, _, groundings_tbl = tables
    vid = 'VEH-GRD-003'
    groundings_tbl.put_item(Item={'vehicleId': vid, 'actionId': 'GRD-XYZ-999',
                                  'openFleetId': 'fleet-test'})
    vehicle = {'vehicleId': vid, 'vin': vid, 'fweProvisioned': False}
    reason = _mod._check_eligibility(session, STAGE, vehicle, dnd_recalls={})
    assert reason is not None, 'open grounding must make vehicle ineligible'
    assert 'GRD-XYZ-999' in reason, (
        f'reason must name the actionId; got {reason!r}')


# ── A2 combined: both checks pass for clean vehicle ──────────────────────────

def test_a2_clean_vehicle_eligible(tables, monkeypatch):
    """A2: vehicle with no ACTIVE P0 codes and no open groundings is eligible."""
    from simulation.live_tier import planner as _pl
    monkeypatch.setattr(_pl, 'FWE_LIVE_DRIVES_ENABLED', False)
    session, dtc_tbl, groundings_tbl = tables
    vid = 'VEH-CLEAN-001'
    dtc_tbl.put_item(Item={'vehicleId': vid, 'timestamp': 1000,
                           'code': 'P0420', 'status': 'ACTIVE'})  # non-P0 code
    groundings_tbl.put_item(Item={'vehicleId': vid, 'actionId': 'ACT-OLD',
                                  'returnedAt': '2026-09-01'})      # closed
    vehicle = {'vehicleId': vid, 'vin': vid, 'fweProvisioned': False}
    reason = _mod._check_eligibility(session, STAGE, vehicle, dnd_recalls={})
    assert reason is None, f'clean vehicle must be eligible; got {reason!r}'


# ── A3: existing live vehicle checked on apply ────────────────────────────────

def test_a3_ineligible_live_vehicle_removed(monkeypatch, capsys):
    """A3: a vehicle that is already live but now ineligible is NOT kept;
    it is removed by the removal loop and the next-ranked vehicle takes the slot.

    Mutant to catch: existing-roster vehicle's eligibility check removed
    (vehicle kept unconditionally).
    """
    from simulation.live_tier import planner as _pl
    from unittest.mock import MagicMock
    import vehicle_cert_provision as _vcp
    import _lib.record_coverage as _rc

    monkeypatch.setattr(_pl, 'FWE_LIVE_DRIVES_ENABLED', False)

    vid_fwe = 'VEH-FWE-LIVE'   # currently live, but now ineligible (FWE flag off)
    vid_next = 'VEH-NEXT-001'  # next-ranked, eligible, takes the slot

    # Existing roster: vid_fwe is 'live'
    existing_row = {'planDate': 'roster', 'sk': vid_fwe, 'vehicleId': vid_fwe,
                    'fleetId': 'demo-field-service', 'mode': 'fwe', 'rank': 1,
                    'addedAt': '2026-10-01', 'state': 'live', 'mintedByRoster': True,
                    'mintedCertificateId': 'cid-FWE', 'vin': 'VIN-FWE',
                    'locationId': 'loc-0', 'fuelType': 'BEV'}

    roster_call_count = [0]
    def _plan_query(**kw):
        roster_call_count[0] += 1
        if roster_call_count[0] == 1:
            return {'Items': [existing_row]}
        return {'Items': []}

    plan_tbl = MagicMock()
    plan_tbl.get_item.return_value = {}  # no stored ranking
    plan_tbl.query.side_effect = _plan_query

    ddb_res = MagicMock()
    ddb_res.Table.return_value = plan_tbl
    session_mock = MagicMock()
    session_mock.resource.return_value = ddb_res

    class _FakeSTS:
        def get_caller_identity(self):
            return {'Account': '111111111111'}

    boto3_mock = MagicMock()
    boto3_mock.Session.return_value = session_mock
    boto3_mock.client.return_value = _FakeSTS()
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    # fleet_vehicles: vid_fwe first (FWE, ineligible), vid_next second (non-FWE)
    fleet_id = 'demo-field-service'
    fleet_vehicles = {
        fid: [
            {'vehicleId': vid_fwe, 'vin': 'VIN-FWE', 'locationId': 'loc-0',
             'fuelType': 'BEV', 'fweProvisioned': True},
            {'vehicleId': vid_next, 'vin': 'VIN-NEXT', 'locationId': 'loc-0',
             'fuelType': 'BEV', 'fweProvisioned': False},
        ] if fid == fleet_id else []
        for fid in _mod.DEMO_FLEETS
    }
    monkeypatch.setattr(_mod, 'discover', lambda s, st: fleet_vehicles, raising=False)
    monkeypatch.setattr(_mod, 'booked_share', lambda s, st, **kw: {}, raising=False)
    monkeypatch.setattr(_mod, 'SIZE_SPLIT',
                        {25: {f: (1 if f == fleet_id else 0) for f in _mod.DEMO_FLEETS}})

    provision_calls: list = []
    monkeypatch.setattr(_vcp, 'provision_for_operator',
                        lambda s, **kw: (provision_calls.append(kw['vehicle_id']),
                                         {'vehicleId': kw['vehicle_id'],
                                          'hasCertificate': True,
                                          'certificateId': f'cid-{kw["vehicle_id"]}',
                                          'modelManifestAssigned': None})[1])

    removal_calls: list = []
    _real_exec = _mod._execute_removal

    def _fake_exec(session, stage, vehicle_id, roster_entry, removal_date, plan_tbl, ddb):
        removal_calls.append(vehicle_id)

    monkeypatch.setattr(_mod, '_execute_removal', _fake_exec)
    monkeypatch.setattr(_rc, 'put_interval', lambda *a, **kw: None, raising=False)

    _mod.run(['--apply', '--account-id', '111111111111', '--size', '25'])

    # vid_fwe must have been removed (ineligible live vehicle)
    assert vid_fwe in removal_calls, (
        f'{vid_fwe} (ineligible FWE) must be removed; removal_calls={removal_calls}')
    # vid_next must have been provisioned (took the slot)
    assert vid_next in provision_calls, (
        f'{vid_next} must be provisioned (took the slot); provision_calls={provision_calls}')


# ── A4: read failure handling ─────────────────────────────────────────────────

def test_a4_read_failure_on_new_vehicle_sets_had_error(monkeypatch, capsys):
    """A4: eligibility check failure for a new vehicle sets _had_error; exits 1.

    Mutant to catch: a failing check lets the vehicle in (fail-open).
    """
    from unittest.mock import MagicMock, patch
    import vehicle_cert_provision as _vcp

    provision_calls: list = []
    monkeypatch.setattr(_vcp, 'provision_for_operator',
                        lambda s, **kw: provision_calls.append(kw['vehicle_id']) or {})

    vid = 'VEH-FAIL-001'
    fleet_id = 'demo-field-service'
    fleet_vehicles = {
        fid: [{'vehicleId': vid, 'vin': 'VIN-F', 'locationId': 'loc-0',
               'fuelType': 'BEV', 'fweProvisioned': False}] if fid == fleet_id else []
        for fid in _mod.DEMO_FLEETS
    }
    monkeypatch.setattr(_mod, 'discover', lambda s, st: fleet_vehicles, raising=False)
    monkeypatch.setattr(_mod, 'booked_share', lambda s, st, **kw: {}, raising=False)
    monkeypatch.setattr(_mod, 'SIZE_SPLIT',
                        {25: {f: (1 if f == fleet_id else 0) for f in _mod.DEMO_FLEETS}})

    plan_tbl = MagicMock()
    plan_tbl.get_item.return_value = {}
    plan_tbl.query.return_value = {'Items': []}
    ddb_res = MagicMock()
    ddb_res.Table.return_value = plan_tbl
    session_mock = MagicMock()
    session_mock.resource.return_value = ddb_res

    class _FakeSTS:
        def get_caller_identity(self):
            return {'Account': '111111111111'}

    boto3_mock = MagicMock()
    boto3_mock.Session.return_value = session_mock
    boto3_mock.client.return_value = _FakeSTS()
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    # Make _check_eligibility raise
    def _fail(session, stage, vehicle, **_kw):
        raise RuntimeError('simulated DDB failure')

    monkeypatch.setattr(_mod, '_check_eligibility', _fail, raising=False)

    import _lib.record_coverage as _rc
    monkeypatch.setattr(_rc, 'put_interval', lambda *a, **kw: None, raising=False)

    exit_code = 0
    try:
        _mod.run(['--apply', '--account-id', '111111111111', '--size', '25'])
    except SystemExit as exc:
        exit_code = exc.code

    assert exit_code == 1, (
        f'read failure on new vehicle must cause exit 1; got {exit_code}')
    assert vid not in provision_calls, (
        f'provision must NOT be called when eligibility check failed (fail-closed)')


def test_a4_read_failure_on_live_vehicle_keeps_slot(monkeypatch, capsys):
    """A4: eligibility check failure for an existing live vehicle keeps its slot this run.

    Mutant to catch: a failing check removes the live vehicle (wrong; should keep).
    Exit code changed from 0 to 1 by S-R3-d fix: A4 read failures now exit 1,
    consistent with the do-not-drive-recall read failure.
    """
    from unittest.mock import MagicMock

    vid = 'VEH-LIVE-FAILCHK'
    fleet_id = 'demo-field-service'
    existing_row = {'planDate': 'roster', 'sk': vid, 'vehicleId': vid,
                    'fleetId': fleet_id, 'mode': 'mqtt_direct', 'rank': 1,
                    'addedAt': '2026-10-01', 'state': 'live', 'mintedByRoster': False,
                    'vin': 'VIN-LV', 'locationId': 'loc-0', 'fuelType': 'BEV'}

    roster_call_count = [0]
    def _plan_query(**kw):
        roster_call_count[0] += 1
        if roster_call_count[0] == 1:
            return {'Items': [existing_row]}
        return {'Items': []}

    plan_tbl = MagicMock()
    plan_tbl.get_item.return_value = {}
    plan_tbl.query.side_effect = _plan_query

    ddb_res = MagicMock()
    ddb_res.Table.return_value = plan_tbl
    session_mock = MagicMock()
    session_mock.resource.return_value = ddb_res

    class _FakeSTS:
        def get_caller_identity(self):
            return {'Account': '111111111111'}

    boto3_mock = MagicMock()
    boto3_mock.Session.return_value = session_mock
    boto3_mock.client.return_value = _FakeSTS()
    monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)

    fleet_vehicles = {
        fid: [{'vehicleId': vid, 'vin': 'VIN-LV', 'locationId': 'loc-0',
               'fuelType': 'BEV', 'fweProvisioned': False}] if fid == fleet_id else []
        for fid in _mod.DEMO_FLEETS
    }
    monkeypatch.setattr(_mod, 'discover', lambda s, st: fleet_vehicles, raising=False)
    monkeypatch.setattr(_mod, 'booked_share', lambda s, st, **kw: {}, raising=False)
    monkeypatch.setattr(_mod, 'SIZE_SPLIT',
                        {25: {f: (1 if f == fleet_id else 0) for f in _mod.DEMO_FLEETS}})

    def _fail(session, stage, vehicle, **_kw):
        raise RuntimeError('simulated DDB failure')

    monkeypatch.setattr(_mod, '_check_eligibility', _fail, raising=False)

    removal_calls: list = []
    monkeypatch.setattr(_mod, '_execute_removal',
                        lambda *a, **kw: removal_calls.append(a[2]))

    exit_code = 0
    try:
        _mod.run(['--apply', '--account-id', '111111111111', '--size', '25'])
    except SystemExit as exc:
        exit_code = exc.code

    assert exit_code == 1, (
        f'A4 read failure on live vehicle must exit 1 (S-R3-d); got {exit_code}')
    assert vid not in removal_calls, (
        f'live vehicle must keep its slot when check fails; removal_calls={removal_calls}')


# ── A5: _DRY_RUN_OPS admits the two new DynamoDB reads ───────────────────────

def test_a5_dry_run_ops_admits_dynamodb_query():
    """A5: _DRY_RUN_OPS already includes ('dynamodb', 'Query') for DTC/groundings checks."""
    assert ('dynamodb', 'Query') in _mod._DRY_RUN_OPS, (
        "_DRY_RUN_OPS must include ('dynamodb', 'Query') for eligibility checks")


def test_a5_dry_run_guard_admits_dtc_query(monkeypatch):
    """A5: the dry-run guard allows DynamoDB Query; uses a dead endpoint so the
    guard fires before the network, matching the resume suite's pattern.
    Duplicates test_dry_run_guard_admits_the_reads_the_dry_run_makes[dynamodb-query]."""
    import botocore.config, botocore.exceptions
    import boto3 as _b3
    from readonly_guard import ReadOnlyViolation
    session = _b3.Session(region_name='us-west-2')
    _mod._install_dry_run_guard(session, STAGE)
    cfg = botocore.config.Config(retries={'total_max_attempts': 1},
                                 connect_timeout=0.5, read_timeout=0.5)
    ddb_client = session.client('dynamodb', endpoint_url='http://127.0.0.1:1', config=cfg)
    # Query must reach the dead endpoint (guard did not stop it).
    with pytest.raises(botocore.exceptions.EndpointConnectionError):
        try:
            ddb_client.query(
                TableName=f'cms-{STAGE}-storage-dtc-history',
                KeyConditionExpression='vehicleId = :v',
                ExpressionAttributeValues={':v': {'S': 'VEH-X'}},
            )
        except ReadOnlyViolation:
            pytest.fail('dry-run guard must NOT block DynamoDB Query (A5)')


def test_a5_dry_run_guard_still_refuses_put_item():
    """A5: adding Query does not accidentally open PutItem (guard not loosened)."""
    import boto3 as _b3
    from readonly_guard import ReadOnlyViolation
    session = _b3.Session(region_name='us-west-2')
    _mod._install_dry_run_guard(session, STAGE)
    ddb_client = session.client('dynamodb')
    with pytest.raises(ReadOnlyViolation):
        ddb_client.put_item(TableName='t', Item={'pk': {'S': 'v'}})


# ── A4/M3: dry-run read failure exits 1 ─────────────────────────────────────

def test_a4_dry_run_read_failure_exits_1(monkeypatch, capsys):
    """M3: _dry_error=True must cause exit 1; fleet still fills so short can't mask it.

    Mutant to catch: _dry_error = True → pass at line ~686 (run stays exit 0).
    """
    from simulation.live_tier import planner as _pl
    monkeypatch.setattr(_pl, 'FWE_LIVE_DRIVES_ENABLED', False)
    fleet_id = 'demo-field-service'
    # 3 vehicles, size 2: fleet fills with the 2 healthy ones; the failing
    # check does not make the fleet short (so short-fleet exit cannot mask M3).
    vehicles = [
        {'vehicleId': f'VEH-DR-{i}', 'vin': f'V{i}', 'locationId': 'loc-0',
         'fuelType': 'BEV', 'fweProvisioned': False}
        for i in range(3)
    ]
    fleet_vehicles = {fid: vehicles if fid == fleet_id else [] for fid in _mod.DEMO_FLEETS}
    from unittest.mock import MagicMock
    monkeypatch.setattr(_mod, 'discover', lambda s, st: fleet_vehicles)
    monkeypatch.setattr(_mod, 'booked_share', lambda s, st, **kw: {})
    monkeypatch.setattr(_mod, 'SIZE_SPLIT', {25: {f: (2 if f == fleet_id else 0) for f in _mod.DEMO_FLEETS}})
    monkeypatch.setattr(_mod, '_install_dry_run_guard', lambda s, st: None)
    # The dry run reads the roster rows (lane L cycle 3, W-R3-2): a bare MagicMock
    # table answers every query with a truthy LastEvaluatedKey and the read never ends.
    _b3 = MagicMock()
    _b3.Session.return_value.resource.return_value.Table.return_value.query.return_value = {
        'Items': []}
    monkeypatch.setattr(_mod, 'boto3', _b3)
    fail_vid = vehicles[0]['vehicleId']
    # VEH-DR-0 is last in sha256 ranking; pick the first-ranked to ensure it's in the walk.
    from simulation.live_tier import planner as _pl2
    fail_vid = _mod.rank_vehicles(vehicles, n=3)[0]['vehicleId']
    # Only raise for fail_vid; return None (eligible) for the others.
    def _check_stub(session, stage, vehicle, **_kw):
        if vehicle['vehicleId'] == fail_vid:
            raise RuntimeError('simulated DDB throttle')
        return None
    monkeypatch.setattr(_mod, '_check_eligibility', _check_stub)
    with pytest.raises(SystemExit) as ei:
        _mod.run(['--size', '25'])
    assert ei.value.code == 1, (
        f'dry-run read failure must exit 1 even when fleet is full; got {ei.value.code}')


# ── A2/M4: all pages of DTC and groundings must be read ─────────────────────

class _OnePerPageSession:
    """Wraps a real moto session and forces Limit=1 on DynamoDB table queries
    so the caller must follow LastEvaluatedKey to see every row."""
    def __init__(self, real):
        self._r = real
    def resource(self, name, **kw):
        res = self._r.resource(name, **kw)
        return _OnePerPageDDB(res) if name == 'dynamodb' else res

class _OnePerPageDDB:
    def __init__(self, r): self._r = r
    def Table(self, name): return _OnePerPageTable(self._r.Table(name))
    def __getattr__(self, n): return getattr(self._r, n)

class _OnePerPageTable:
    def __init__(self, t): self._t = t
    def query(self, **kw): kw['Limit'] = 1; return self._t.query(**kw)
    def __getattr__(self, n): return getattr(self._t, n)


def test_a2a_active_p0_on_page2_ineligible(tables, monkeypatch):
    """M4: _check_eligibility must follow ExclusiveStartKey; P0 code on page 2
    must still block the vehicle.

    Mutant to catch: ExclusiveStartKey → break in DTC loop (first page only).
    """
    from simulation.live_tier import planner as _pl
    monkeypatch.setattr(_pl, 'FWE_LIVE_DRIVES_ENABLED', False)
    session, dtc_tbl, _ = tables
    vid = 'VEH-PAGE2-DTC'
    dtc_tbl.put_item(Item={'vehicleId': vid, 'timestamp': 1000,
                           'code': 'U3000_CRASH', 'status': 'ACTIVE_NO_DTC'})  # page 1: not P0/ACTIVE
    dtc_tbl.put_item(Item={'vehicleId': vid, 'timestamp': 2000,
                           'code': 'B0001_FIRE', 'status': 'ACTIVE'})           # page 2: P0 + ACTIVE
    wrapped = _OnePerPageSession(session)
    vehicle = {'vehicleId': vid, 'vin': vid, 'fweProvisioned': False}
    reason = _mod._check_eligibility(wrapped, STAGE, vehicle, dnd_recalls={})
    assert reason is not None, 'P0 code on page 2 must block eligibility (all pages must be read)'


def test_a2b_open_grounding_on_page2_ineligible(tables, monkeypatch):
    """Same pagination guard for the groundings loop.

    Mutant to catch: ExclusiveStartKey → break in groundings loop (first page only).
    """
    from simulation.live_tier import planner as _pl
    monkeypatch.setattr(_pl, 'FWE_LIVE_DRIVES_ENABLED', False)
    session, _, groundings_tbl = tables
    vid = 'VEH-PAGE2-GRD'
    groundings_tbl.put_item(Item={'vehicleId': vid, 'actionId': 'ACT-CLOSED',     # page 1: closed
                                  'returnedAt': '2026-10-02T00:00:00Z'})
    groundings_tbl.put_item(Item={'vehicleId': vid, 'actionId': 'ACT-OPEN',
                                  'openFleetId': 'fleet-x'})                    # page 2: open
    wrapped = _OnePerPageSession(session)
    vehicle = {'vehicleId': vid, 'vin': vid, 'fweProvisioned': False}
    reason = _mod._check_eligibility(wrapped, STAGE, vehicle, dnd_recalls={})
    assert reason is not None, 'open grounding on page 2 must block eligibility (all pages must be read)'


# ── guard cleanup (same as test_live_tier_roster.py) ──────────────────────────

@pytest.fixture(autouse=True)
def _unguard():
    yield
    try:
        import readonly_guard as _rg
        _rg._uninstall_process_guard_for_tests()
    except Exception:
        pass
