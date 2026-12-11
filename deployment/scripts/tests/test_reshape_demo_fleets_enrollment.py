# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""`reshape_demo_fleets.py` must move fleet-enrollment rows along with `vehicles.fleetId`.

Its 2026-09-18 run rewrote 99 vehicles' fleetId and left the enrollment table behind: the new
fleets had no rows, old rows still granted old fleets
(issues/2026-09-30-meridian-fleets-have-no-fleet-enrollment-rows/). The script now ends with
`seed_fleet_enrollment.reconcile`; these tests pin that it runs, in the right mode, AFTER the
vehicle writes.
"""
from __future__ import annotations

import os
import sys
from unittest.mock import MagicMock

import pytest

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import reshape_demo_fleets  # noqa: E402


@pytest.fixture
def harness(monkeypatch):
    """A session whose client records writes and whose scans find one Meridian vehicle."""
    events: list[str] = []
    client = MagicMock(name='ddb-client')
    client.scan.return_value = {'Items': [{
        'vehicleId': {'S': 'MRDN0000000000001'}, 'make': {'S': 'Meridian'},
        'model': {'S': 'Azimuth'}, 'year': {'N': '2025'},
    }]}
    client.update_item.side_effect = lambda **kw: events.append('vehicle-write')
    client.put_item.side_effect = lambda **kw: events.append('vehicle-write')
    # STS client used by _assert_apply_safe (apply-path only): return a
    # placeholder Account so the gate opens for the test's --account-id.
    sts = MagicMock(name='sts-client')
    sts.get_caller_identity.return_value = {'Account': '111111111111'}
    session = MagicMock(name='session')

    def _client(name, *a, **k):
        return sts if name == 'sts' else client

    session.client.side_effect = _client
    session.resource.return_value = MagicMock(name='ddb-resource')
    monkeypatch.setattr(reshape_demo_fleets.boto3, 'Session', lambda **kw: session)

    calls: list[dict] = []

    def fake_reconcile(dynamodb, stage, *, mode, backup_dir):
        events.append(f'reconcile:{mode}')
        calls.append({'dynamodb': dynamodb, 'stage': stage, 'mode': mode,
                      'backup_dir': backup_dir})
        return {'plan': {}, 'drift': False, 'result': None}

    monkeypatch.setattr(reshape_demo_fleets, 'reconcile_fleet_enrollment', fake_reconcile)
    return {'events': events, 'calls': calls, 'session': session}


def _run(dry_run, account_id='111111111111'):
    return reshape_demo_fleets.run(stage='staging', region='us-west-2', profile=None,
                                   dry_run=dry_run, print_plan_only=False,
                                   account_id=account_id)


def test_apply_reconciles_enrollment_after_the_vehicle_writes(harness):
    assert _run(dry_run=False) == 0
    assert [c['mode'] for c in harness['calls']] == ['apply']
    assert harness['calls'][0]['stage'] == 'staging'
    assert harness['calls'][0]['dynamodb'] is harness['session'].resource.return_value
    events = harness['events']
    assert 'vehicle-write' in events
    assert events.index('reconcile:apply') > max(
        i for i, e in enumerate(events) if e == 'vehicle-write'
    )


def test_dry_run_only_previews_enrollment(harness):
    assert _run(dry_run=True) == 0
    assert [c['mode'] for c in harness['calls']] == ['dry-run']
    assert 'vehicle-write' not in harness['events']


def test_print_plan_touches_no_enrollment(harness, tmp_path, monkeypatch):
    # The plan file is written next to the script; point that at tmp_path.
    monkeypatch.setattr(reshape_demo_fleets, '__file__', str(tmp_path / 'reshape_demo_fleets.py'))
    reshape_demo_fleets.run(stage='staging', region='us-west-2', profile=None,
                            dry_run=True, print_plan_only=True, account_id=None)
    assert harness['calls'] == []
