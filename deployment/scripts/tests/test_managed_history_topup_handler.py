# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The 5.6 top-up Lambda handler (ADP spec 2026-10-04-cms-adp-convergence-stage2, D8).

run_backfill is patched: these tests pin the handler's own rules (every fleet
in FLEETS runs in topup mode for real, a refused rental fleet does not stop the
depot fleets, any refusal or failure raises after the report is logged, the
library is digest-checked, a missing setting refuses).
"""

from __future__ import annotations

import os
import sys

import pytest

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import backfill_managed_fleet_history as bf  # noqa: E402
import managed_history_topup_handler as h  # noqa: E402


@pytest.fixture(autouse=True)
def _no_real_aws(monkeypatch):
    for key in list(os.environ):
        if key.startswith('AWS_'):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'testing')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'testing')
    monkeypatch.setenv('AWS_DEFAULT_REGION', 'us-west-2')
    monkeypatch.setenv('AWS_ENDPOINT_URL', 'http://127.0.0.1:1')
    monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', '/dev/null')
    monkeypatch.setenv('AWS_CONFIG_FILE', '/dev/null')
    monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')
    for k, v in {'STAGE': 'staging', 'ACCOUNT_ID': '123456789012',
                 'FLEETS': 'demo-city-public,demo-rental-carshare,demo-field-service',
                 'ROUTE_LIBRARY_BUCKET': 'b', 'ROUTE_LIBRARY_KEY': 'k',
                 'ROUTE_LIBRARY_DIGEST': 'd' * 64, 'REGION': 'us-west-2'}.items():
        monkeypatch.setenv(k, v)


class _Session:
    def client(self, name, **_):
        class _S3:
            def download_file(self, bucket, key, path):
                self.args = (bucket, key, path)
        return _S3()


def _patch(monkeypatch, refuse=(), fail=()):
    calls = []
    monkeypatch.setattr(h, '_load_library', lambda s3, b, k, d: {'routes': {}, 'digest': d})

    def _run(**kw):
        calls.append(kw)
        if kw['fleet_id'] in refuse:
            raise bf.Refused('bookings unreadable')
        return {'totals': {'failed': 1 if kw['fleet_id'] in fail else 0, 'trips': 3},
                'stats': {}}
    monkeypatch.setattr(bf, 'run_backfill', _run)
    return calls


def test_every_fleet_runs_topup_for_real(monkeypatch):
    calls = _patch(monkeypatch)
    h.handler({}, None, session=_Session())
    # Review cycle 1 W1: an all-fleets run takes the rental fleet last (test
    # changed with the behaviour; FLEETS lists it second).
    assert [c['fleet_id'] for c in calls] == ['demo-city-public', 'demo-field-service',
                                             'demo-rental-carshare']
    assert all(c['mode'] == 'topup' and c['dry_run'] is False and c['stage'] == 'staging'
               and c['account_id'] == '123456789012' for c in calls)
    rental = [c for c in calls if c['fleet_id'] == 'demo-rental-carshare'][0]
    assert isinstance(rental['booking_source'], bf.AthenaBookingSource)
    assert all(c['booking_source'] is None for c in calls if c['fleet_id'] != 'demo-rental-carshare')


def test_a_refused_fleet_does_not_stop_the_others_but_raises(monkeypatch, capsys):
    # The first fleet is refused (with rental last, refusing rental would leave
    # nothing after it to prove the loop goes on).
    calls = _patch(monkeypatch, refuse={'demo-city-public'})
    with pytest.raises(h.TopupFailed, match='demo-city-public: refused'):
        h.handler({}, None, session=_Session())
    assert [c['fleet_id'] for c in calls] == ['demo-city-public', 'demo-field-service',
                                             'demo-rental-carshare']
    assert 'managedHistoryTopup' in capsys.readouterr().out     # logged before raising


def test_a_failed_vehicle_raises(monkeypatch):
    _patch(monkeypatch, fail={'demo-city-public'})
    with pytest.raises(h.TopupFailed, match='1 vehicle'):
        h.handler({}, None, session=_Session())


def test_a_missing_setting_refuses(monkeypatch):
    _patch(monkeypatch)
    monkeypatch.delenv('ROUTE_LIBRARY_DIGEST')
    with pytest.raises(bf.Refused, match='ROUTE_LIBRARY_DIGEST'):
        h.handler({}, None, session=_Session())


def test_the_library_is_loaded_with_its_digest(monkeypatch, tmp_path):
    seen = {}

    class _RL:
        @staticmethod
        def load(path, *, expected_digest):
            seen['digest'] = expected_digest
            return {}
    monkeypatch.setattr(bf, '_route_library', lambda: _RL)
    monkeypatch.setattr(h, '_LIBRARY_PATH', str(tmp_path / 'lib.json.gz'))
    h._load_library(_Session().client('s3'), 'b', 'k', 'e' * 64)
    assert seen['digest'] == 'e' * 64



# ── Review cycle 1 W1: one invocation per fleet, and a clean stop near the limit ──
# Mutants: W1-h1 the event's fleet ignored; W1-h2 a stop not raised; W1-h3 the
# Lambda's remaining time not passed on.

def test_an_event_fleet_runs_only_that_fleet(monkeypatch):
    calls = _patch(monkeypatch)
    h.handler({'fleet': 'demo-field-service'}, None, session=_Session())
    assert [c['fleet_id'] for c in calls] == ['demo-field-service']


def test_an_event_fleet_outside_fleets_is_refused(monkeypatch):
    calls = _patch(monkeypatch)
    with pytest.raises(bf.Refused, match='not in FLEETS'):
        h.handler({'fleet': 'demo-lastmile-delivery'}, None, session=_Session())
    assert calls == []


class _Context:
    def __init__(self, ms):
        self.ms = ms

    def get_remaining_time_in_millis(self):
        return self.ms


def test_the_remaining_time_reaches_the_run_and_a_stop_raises(monkeypatch):
    seen = []
    monkeypatch.setattr(h, '_load_library', lambda s3, b, k, d: {'routes': {}})

    def _run(**kw):
        seen.append(kw['time_left_s']() if kw.get('time_left_s') else None)
        return {'totals': {'failed': 0, 'stopped': 2, 'trips': 3}, 'stats': {}}
    monkeypatch.setattr(bf, 'run_backfill', _run)
    with pytest.raises(h.TopupFailed, match='2 vehicle\\(s\\) not reached'):
        h.handler({'fleet': 'demo-city-public'}, _Context(90_000), session=_Session())
    assert seen == [90.0]
