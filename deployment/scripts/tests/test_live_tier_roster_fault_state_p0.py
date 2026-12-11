# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Roster A2a also counts a P0 code stored in the vehicle's ``faultState``.

Why: a FleetWise car only gets an ACTIVE dtc-history row ~1-2 min after its agent
task starts (the vehicle-ecu sidecar reads ``faultState`` and answers the agent's
UDS 0x19 poll). Between drives, or while an agent is down, a stored P0 fault is
invisible in dtc-history, so a dtc-history-only check admits the car. CMS issue
``issues/2026-10-30-uds-dtc-path/`` (fix F2).

The ``faultState`` shape below is the one ``PUT /api/simulation/vehicle/{id}/faults``
writes (``services/simulation/lambda/simulation_lambda.py`` ``_set_faults``), as read
back from staging on 2026-10-29 for MRDN0000000000015. ECU keys are labels: both ``"2"``
and ``"ECU2"`` exist live.

Mutants these tests must catch (recorded in the issue folder):
  M1 the faultState read dropped;
  M2 the wrong field read (``eventIds`` instead of each ECU's ``dtcs``);
  M3 a non-P0 code counted;
  M4 a vehicles-table read error swallowed (admits the car unverified);
  M5 the read made eventually consistent;
  M6 the reason given a soft-refusal prefix, so ``run()`` keeps the car (caught by
     ``test_live_tier_roster_resume.py`` ``...[fault_state]``);
  M7 codes compared case-sensitively.

Run from ``deployment/`` with AWS creds unset::

    env -u AWS_PROFILE -u AWS_SESSION_TOKEN \\
        AWS_ACCESS_KEY_ID=testing AWS_SECRET_ACCESS_KEY=testing \\
        ../.venv/bin/python -m pytest scripts/tests/test_live_tier_roster_fault_state_p0.py -q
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
from simulation.live_tier import planner as _pl  # noqa: E402  (path set by the roster)

STAGE = 'staging'


@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    for key in list(os.environ):
        if key.startswith('AWS_'):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'testing')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'testing')
    monkeypatch.setenv('AWS_DEFAULT_REGION', 'us-west-2')
    monkeypatch.setattr(_pl, 'FWE_LIVE_DRIVES_ENABLED', False)


def _create(ddb, name, hash_key, range_key=None, range_type='S'):
    keys = [{'AttributeName': hash_key, 'KeyType': 'HASH'}]
    attrs = [{'AttributeName': hash_key, 'AttributeType': 'S'}]
    if range_key:
        keys.append({'AttributeName': range_key, 'KeyType': 'RANGE'})
        attrs.append({'AttributeName': range_key, 'AttributeType': range_type})
    return ddb.create_table(TableName=f'cms-{STAGE}-{name}', KeySchema=keys,
                            AttributeDefinitions=attrs, BillingMode='PAY_PER_REQUEST')


@pytest.fixture
def world():
    """(session, vehicles_tbl, dtc_tbl) on real moto tables; groundings empty."""
    with mock_aws():
        ddb = boto3.resource('dynamodb', region_name='us-west-2')
        dtc = _create(ddb, 'storage-dtc-history', 'vehicleId', 'timestamp', 'N')
        _create(ddb, 'storage-vehicle-groundings', 'vehicleId', 'actionId')
        vehicles = _create(ddb, 'storage-vehicles', 'vehicleId')
        yield boto3.Session(region_name='us-west-2'), vehicles, dtc


def _fault_state(ecus, event_ids):
    """The shape _set_faults writes."""
    return {
        'ecus': ecus,
        'eventIds': event_ids,
        'setAt': '2026-10-29T21:48:17.000000+00:00',
        'setBy': 'operator+linkedin-demo-stage2-seed@script.cms.internal',
        'requestId': '5f1c2a9e',
    }


def _vehicle(vid):
    return {'vehicleId': vid, 'vin': f'VIN-{vid}', 'fweProvisioned': False}


def _check(session, vid):
    return _mod._check_eligibility(session, STAGE, _vehicle(vid), dnd_recalls={})


def test_codes_used_here_have_the_assumed_grades():
    assert {'C1234', 'P0700'} <= _pl.P0_EXCLUDED_CODES
    assert not {'C0460', 'P0420'} & _pl.P0_EXCLUDED_CODES


def test_stored_p0_fault_makes_car_ineligible_with_no_dtc_row(world):
    """M1, M2: C1234 sits only in faultState (no agent has polled it yet)."""
    session, vehicles, dtc = world
    vid = 'VEH-FS-P0-001'
    vehicles.put_item(Item={
        'vehicleId': vid, 'vin': f'VIN-{vid}', 'dataSource': 'vehicle-telemetry',
        'faultState': _fault_state(
            {'1': {'req': '0x7E0', 'resp': '0x7E8', 'dtcs': ['C1234']}},
            ['maintenance.brake_system_fault']),
    })
    assert dtc.scan()['Items'] == []
    reason = _check(session, vid)
    assert reason is not None, 'a stored P0 fault must make the car ineligible'
    assert 'C1234' in reason, f'reason must name the code; got {reason!r}'
    assert 'faultState' in reason, f'reason must say where the code was found; got {reason!r}'


def test_stored_non_p0_faults_leave_car_eligible(world):
    """M3: C0460 (P1) and P0420 (P2) in faultState must not skip the car."""
    session, vehicles, _ = world
    vid = 'VEH-FS-NONP0-001'
    vehicles.put_item(Item={
        'vehicleId': vid, 'vin': f'VIN-{vid}',
        'faultState': _fault_state(
            {'1': {'req': '0x7E0', 'resp': '0x7E8', 'dtcs': ['C0460']},
             '2': {'req': '0x7E1', 'resp': '0x7E9', 'dtcs': ['P0420']}},
            ['safety.service_steering', 'maintenance.catalyst_efficiency_low']),
    })
    assert _check(session, vid) is None


def test_p0_found_under_label_key_among_non_p0_codes(world):
    """M2, M3: P0700 under an "ECU3" label, next to P0420; only P0700 is named."""
    session, vehicles, _ = world
    vid = 'VEH-FS-MIX-001'
    vehicles.put_item(Item={
        'vehicleId': vid, 'vin': f'VIN-{vid}',
        'faultState': _fault_state(
            {'2': {'req': '0x7E1', 'resp': '0x7E9', 'dtcs': ['P0420']},
             'ECU3': {'req': '0x7E2', 'resp': '0x7EA', 'dtcs': ['P0420', 'P0700']}},
            ['maintenance.catalyst_efficiency_low', 'maintenance.transmission_failure']),
    })
    reason = _check(session, vid)
    assert reason is not None and 'P0700' in reason, f'got {reason!r}'
    assert 'P0420' not in reason, f'a non-P0 code must not be named; got {reason!r}'


def test_no_fault_state_leaves_car_eligible(world):
    session, vehicles, _ = world
    vid = 'VEH-FS-NONE-001'
    vehicles.put_item(Item={'vehicleId': vid, 'vin': f'VIN-{vid}'})
    assert _check(session, vid) is None


def test_vehicles_read_error_raises_not_admits():
    """M4: the vehicles table can't be read, so the check can't be verified: raise
    (callers keep an existing car with exit 1 and refuse a new one, A4). The message
    names the table so an operator can tell it from the dtc-history/groundings reads."""
    with mock_aws():
        ddb = boto3.resource('dynamodb', region_name='us-west-2')
        _create(ddb, 'storage-dtc-history', 'vehicleId', 'timestamp', 'N')
        _create(ddb, 'storage-vehicle-groundings', 'vehicleId', 'actionId')
        # no vehicles table
        session = boto3.Session(region_name='us-west-2')
        with pytest.raises(RuntimeError) as ei:
            _check(session, 'VEH-FS-ERR-001')
        msg = str(ei.value)
        assert 'vehicles table unreadable for VEH-FS-ERR-001' in msg, msg
        assert 'ResourceNotFound' in msg, msg


def test_fault_state_read_is_consistent_and_projected(world):
    """M5: a stale read could miss a fault an operator just stored with PUT /faults.
    moto can't tell, so pin the request parameters."""
    session, vehicles, _ = world
    vid = 'VEH-FS-READ-001'
    vehicles.put_item(Item={'vehicleId': vid, 'vin': f'VIN-{vid}'})
    seen = []

    def _hook(params, **_kw):
        if params.get('TableName') == f'cms-{STAGE}-storage-vehicles':
            seen.append(dict(params))

    session.events.register('before-parameter-build.dynamodb.GetItem', _hook)
    assert _check(session, vid) is None
    assert len(seen) == 1, seen
    assert seen[0].get('ConsistentRead') is True, seen[0]
    assert seen[0].get('ProjectionExpression') == 'faultState', seen[0]
    assert seen[0].get('Key') == {'vehicleId': {'S': vid}}, seen[0]


@pytest.mark.parametrize('fault_state, expected', [
    (None, []),
    ({}, []),
    ('not-a-map', []),
    ({'ecus': ['C1234']}, []),                                   # ecus not a map
    ({'ecus': {'1': 'C1234'}}, []),                              # entry not a map
    ({'ecus': {'1': {'dtcs': 'C1234'}}}, []),                    # dtcs not a list
    ({'eventIds': ['C1234'], 'ecus': {}}, []),                   # codes live under ecus
    ({'ecus': {'1': {'dtcs': ['C1234', 7, None]}}}, ['C1234']),  # non-strings skipped
    ({'ecus': {'1': {'dtcs': [' c1234 ', 'p0420']}}}, ['C1234']),  # the bus upper-cases
    ({'ecus': {'1': {'dtcs': ['C1234']}}}, ['C1234']),           # no req/resp: still counted
    ({'ecus': {'1': {'dtcs': ['P0700']}, 'ECU1': {'dtcs': ['C1234', 'P0700']}}},
     ['C1234', 'P0700']),                                        # sorted, de-duplicated
])
def test_p0_codes_in_fault_state_shapes(fault_state, expected):
    """The pure helper (a STOP-P0 check can reuse it). Shapes the sidecar drops raise
    no fault on the bus, so they yield no codes."""
    assert _mod.p0_codes_in_fault_state(fault_state) == expected
