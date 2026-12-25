"""covers_vin honours campaign start/expiry times (spec 2026-12-23-campaign-schedule, review c1 W2, c2 W1).

A RUNNING row whose expiry has passed, or whose times the sync refuses (INVALID), collects nothing, so it doesn't
count as coverage. A SCHEDULED row counts: the car starts it at its start time (a sim can start ahead of the window).
Runs against all four byte-identical copies, loaded by path.

Mutants: covers_vin back to status+signals only -> the expired/invalid cases fail; ``now_s >= expiry`` as ``>`` ->
the exact-expiry case fails; SCHEDULED not counted -> the scheduled case fails.
"""
from __future__ import annotations

import importlib.util
import pathlib
import time
from decimal import Decimal

import pytest

_REPO = pathlib.Path(__file__).resolve().parents[6]
_COPIES = [
    _REPO / 'modules/cms_ui/source/handlers/main_api/_lib/campaign_coverage.py',
    _REPO / 'services/connectors/oem1/_lib/campaign_coverage.py',
    _REPO / 'deployment/scripts/_lib/campaign_coverage.py',
    _REPO / 'services/fleet_intelligence/campaign_coverage.py',
]


def _load(path):
    spec = importlib.util.spec_from_file_location(f'cov_{abs(hash(str(path)))}', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Table:
    def __init__(self, rows):
        self.rows = rows

    def query(self, **kw):
        target = kw['ExpressionAttributeValues'][':t']
        return {'Items': [r for r in self.rows if r['targetArn'] == target]}


def _row(**extra):
    return {'campaignId': 'c', 'targetArn': 'vehicle:VIN1', 'status': 'RUNNING', 'signalsToCollect': [1], **extra}


NOW = time.time()


def test_copies_are_byte_identical():
    texts = {p.read_bytes() for p in _COPIES}
    assert len(texts) == 1


@pytest.mark.parametrize('path', _COPIES, ids=lambda p: '/'.join(p.parts[-3:-1]))
@pytest.mark.parametrize('extra, covered', [
    ({}, True),
    ({'startTime': Decimal(int(NOW) - 60)}, True),
    ({'expiryTime': Decimal(int(NOW) + 3600)}, True),
    ({'startTime': Decimal(int(NOW) + 3600)}, True),
    ({'expiryTime': Decimal(int(NOW) - 60)}, False),
    ({'startTime': '2020-01-01T00:00:00Z'}, False),
    ({'expiryTime': True}, False),
])
def test_covers_vin_schedule(path, extra, covered):
    mod = _load(path)
    assert mod.covers_vin('VIN1', '', _Table([_row(**extra)])) is covered


@pytest.mark.parametrize('path', _COPIES, ids=lambda p: '/'.join(p.parts[-3:-1]))
def test_expired_row_does_not_hide_a_live_one(path):
    mod = _load(path)
    rows = [_row(campaignId='old', expiryTime=Decimal(int(NOW) - 60)), _row(campaignId='new')]
    assert mod.covers_vin('VIN1', '', _Table(rows)) is True


@pytest.mark.parametrize('path', _COPIES, ids=lambda p: '/'.join(p.parts[-3:-1]))
def test_schedule_state_boundaries(path):
    mod = _load(path)
    assert mod.schedule_state({'expiryTime': 1000}, now=1000) == mod.EXPIRED
    assert mod.schedule_state({'expiryTime': 1000}, now=999.9) == mod.RUNNING
    assert mod.schedule_state({'startTime': 1000}, now=1000) == mod.RUNNING
    assert mod.schedule_state({'startTime': 1000}, now=999.9) == mod.SCHEDULED
    assert mod.schedule_state({'startTime': 'x'}, now=0) == mod.INVALID
    assert mod.counts_as_coverage(_row(expiryTime=1000), now=1000) is False
    assert mod.counts_as_coverage(_row(expiryTime=1000), now=999) is True


@pytest.mark.parametrize('path', _COPIES, ids=lambda p: '/'.join(p.parts[-3:-1]))
@pytest.mark.parametrize('extra', [
    {'startTime': Decimal('1.5')}, {'startTime': -1}, {'expiryTime': 253_402_214_401},
    {'startTime': 2000, 'expiryTime': 2000}, {'startTime': 3000, 'expiryTime': 2000},
])
def test_schedule_state_invalid_matches_java_sync(path, extra):
    """Review c3 S2: the same INVALID cases CampaignSchemeValidator.scheduleMs refuses."""
    mod = _load(path)
    assert mod.schedule_state(extra, now=1000) == mod.INVALID
