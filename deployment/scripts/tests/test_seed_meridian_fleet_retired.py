# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""`seed_meridian_fleet.py` is retired: it must refuse without touching a table.

issues/2026-10-21-staging-empty-fleets/: `flt-meridian-range-001` was emptied on
2026-10-06 (its ten `VEH-MRDN-000x` vehicles moved into demo-city-public) and retired on
2026-10-21. The seed's conditional puts would recreate the fleet row and write ten
fleet-enrollment rows for vehicles that live in another fleet. Those rows stream to ADP
and, through FleetMembershipPublisher, to DMS, so the vehicles would read as enrolled
twice. The `make seed-meridian-fleet` target is gone; this pins the script itself.
"""
from __future__ import annotations

import os
import re
import sys
from pathlib import Path

import pytest

_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

import seed_meridian_fleet  # noqa: E402

_MAKEFILE = Path(_SCRIPTS).parent / 'Makefile'


class _ExplodingTable:
    """Any table call is a failure: the retired seed must not read or write."""

    def __init__(self, name):
        self.name = name
        self.calls = []

    def __getattr__(self, attr):
        def _call(*args, **kwargs):
            self.calls.append(attr)
            raise AssertionError(f'{self.name}.{attr} called by a retired seed')
        return _call


@pytest.fixture
def tables(monkeypatch):
    fakes = {n: _ExplodingTable(n) for n in ('fleets_table', 'vehicles_table', 'enrollment_table')}
    for name, fake in fakes.items():
        monkeypatch.setattr(seed_meridian_fleet, name, fake)
    return fakes


@pytest.mark.parametrize('argv', [[], ['--force'], ['--dry-run']])
def test_main_refuses_with_nonzero_and_touches_no_table(monkeypatch, capsys, tables, argv):
    monkeypatch.setattr(sys, 'argv', ['seed_meridian_fleet.py', *argv])
    assert seed_meridian_fleet.main() != 0
    assert all(not t.calls for t in tables.values()), {n: t.calls for n, t in tables.items()}
    assert 'retired' in capsys.readouterr().err


def test_no_make_target_runs_the_retired_seed():
    text = _MAKEFILE.read_text()
    assert 'seed_meridian_fleet.py' not in text
    assert not re.search(r'^seed-meridian-fleet:', text, re.M)
