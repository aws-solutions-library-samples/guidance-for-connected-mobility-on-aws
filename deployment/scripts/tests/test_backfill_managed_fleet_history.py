# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Red tests for deployment/scripts/backfill_managed_fleet_history.py — task 5.2.

Spec: ``.kiro/specs/2026-10-04-cms-adp-convergence-stage2/`` D7 and task 5.2.

These tests pin the D7 invariants for the managed-fleet-history backfill script
that will be written in Group 5.  They are marked ``xfail(strict=True)`` because
the module does not yet exist; they become ordinary passing tests when the
implementation lands and the ``xfail`` decorator is removed.

A missing module surfaces as an AssertionError naming the task — not an import
error that aborts collection — so every test in this file fails with a clear
message rather than preventing the rest of the suite from running.

Properties asserted (one test per invariant, per D7 and task 5.2):
  D7-1  tripId is a deterministic hash of (vehicleId, start_time, ordinal,
        writer_version) — not a UUID or timestamp-based id.
  D7-1b eventId is likewise a deterministic hash of the same inputs.
  D7-2  Re-running the script (via plan_backfill) for the same vehicle + window
        produces identical tripIds — not two sets with different ids.
  D7-3  The script calls none of the injector's real forbidden methods, and does
        not trigger iot:CreateKeysAndCertificate, iot-data:Publish, or
        geo:CalculateRoute (boto3-level guard).  Both dry_run=True and
        dry_run=False are exercised; each forbidden call is recorded into a list
        rather than raising so that broad ``except Exception`` wrappers in the
        caller cannot hide it.  _patch_injector_forbidden return value must be
        True (injector importable and every name found on the class).
  D7-4  The coverage record is written before the first trip row for that vehicle;
        the test is self-contained (calls plan_writes_for_vehicle, no module global).
  D7-5a Rental trips carry no driverId.
  D7-5b Non-rental trips carry the vehicle's own assignedDriverId AND the trip's
        fleetId equals the vehicle's fleetId (absent fleetId fails).  Fixture:
        driver whose own fleetId is outside the demo fleets.
  D7-6  Vehicles whose in_service_date is on or after the run date are skipped
        (spec D7; enroll_demo_fleets_stage1.py:567).  The test uses in_service_date
        — not a 'status' string field, which is the wrong key.

Fix Group 2 / F2.3 changes (cycle-2 review C3, D7-5b, injector-import suggestions):
  - _patch_injector_forbidden now takes an optional ``calls`` list; when supplied
    each call is appended as ('injector', name) instead of raising, so a
    try/except in the caller cannot swallow the evidence.  Every name in
    _INJECTOR_FORBIDDEN is asserted present on the class (no silent skip).
  - _patch_boto3_forbidden likewise accepts a ``calls`` list for recording.
  - test_forbidden_methods_are_never_called runs both dry_run=True and
    dry_run=False and asserts calls==[] after each; asserts _patch_injector_
    forbidden returned True.
  - test_non_rental_trips_carry_vehicle_assigned_driver asserts
    t['fleetId'] == vehicle['fleetId'] (absent fleetId now fails).

Run from ``~/connected-mobility-guidance-on-aws/``::

    .venv/bin/python \\
        -m pytest deployment/scripts/tests/test_backfill_managed_fleet_history.py \\
        -q -p no:cacheprovider
    # shows N xfailed

    .venv/bin/python \\
        -m pytest deployment/scripts/tests/test_backfill_managed_fleet_history.py \\
        -q --runxfail -p no:cacheprovider
    # shows each test failing with an AssertionError naming the task
"""

from __future__ import annotations

import datetime
import os
import sys
from unittest.mock import MagicMock

import pytest

_TASK = 'cms-adp-convergence-stage2 task 5.2'

# ── Module guard: a missing module must fail as an AssertionError, not an
#    ImportError that aborts collection. ─────────────────────────────────────
_SCRIPTS = os.path.abspath(os.path.join(os.path.dirname(__file__), '..'))
if _SCRIPTS not in sys.path:
    sys.path.insert(0, _SCRIPTS)

try:
    import backfill_managed_fleet_history as _mod
    _MISSING: str | None = None
except ImportError:
    _mod = None  # type: ignore[assignment]
    _MISSING = (
        "backfill_managed_fleet_history not found — "
        + _TASK
        + "; module will be created in Group 5"
    )

# Path to the injector class — needed for D7-3's class-level method patching.
_SIM_PATH = os.path.abspath(
    os.path.join(os.path.dirname(__file__), '..', '..', '..', 'services', 'simulation')
)


# ── Env isolation ────────────────────────────────────────────────────────────
@pytest.fixture(autouse=True)
def _isolated(monkeypatch):
    """Strip real AWS credentials and set an unreachable dummy endpoint per test."""
    for key in list(os.environ):
        if key.startswith('AWS_'):
            monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv('AWS_ACCESS_KEY_ID', 'testing')
    monkeypatch.setenv('AWS_SECRET_ACCESS_KEY', 'testing')
    monkeypatch.setenv('AWS_ENDPOINT_URL', 'http://127.0.0.1:1')
    monkeypatch.setenv('AWS_SHARED_CREDENTIALS_FILE', '/dev/null')
    monkeypatch.setenv('AWS_CONFIG_FILE', '/dev/null')
    monkeypatch.setenv('AWS_EC2_METADATA_DISABLED', 'true')
    monkeypatch.setenv('DEPLOYMENT_STAGE', 'test')


# ── Helpers ──────────────────────────────────────────────────────────────────

def _require_mod():
    """Assert the module exists; raises AssertionError naming the task if not."""
    assert _mod is not None, _MISSING


def _today() -> str:
    return datetime.date.today().isoformat()


def _day_offset(delta: int) -> str:
    return (datetime.date.today() + datetime.timedelta(days=delta)).isoformat()


# Real forbidden method names on EnhancedHistoricalDataInjector, verified via
# ``git grep`` at CMS HEAD (829e8c1c):
_INJECTOR_FORBIDDEN = (
    '_create_vehicle_certificates',
    'generate_fleet_data',
    'generate_vehicle_data',
    '_publish_to_iot_core',
    'generate_tco_rollups',
    '_calculate_real_route',
    '_generate_location_services_route',
)


def _patch_injector_forbidden(monkeypatch, calls: list | None = None) -> bool:
    """Patch each forbidden method on EnhancedHistoricalDataInjector.

    When *calls* is provided each invocation is appended as
    ``('injector', name)`` into that list instead of raising an exception.
    This means a broad ``except Exception`` in the caller cannot hide the call
    — the evidence is in the list regardless.

    When *calls* is None the old raising behaviour is kept for callers that do
    not need the recording mode.

    Every name in ``_INJECTOR_FORBIDDEN`` is asserted present on the class
    before patching.  A missing name raises ``AssertionError`` naming the task
    rather than silently skipping the guard.

    Returns True if the injector was importable and all names were found and
    patched; False only if the injector module itself cannot be imported.
    """
    if _SIM_PATH not in sys.path:
        sys.path.insert(0, _SIM_PATH)
    try:
        import enhanced_historical_data_injector as _inj
    except ImportError:
        return False

    cls = _inj.EnhancedHistoricalDataInjector
    for m in _INJECTOR_FORBIDDEN:
        # Every name must be present — assert, never skip silently.
        assert hasattr(cls, m), (
            f"forbidden method {m!r} not found on EnhancedHistoricalDataInjector"
            f" — check _INJECTOR_FORBIDDEN against git grep — {_TASK}"
        )
        if calls is not None:
            def _record(*args, _name=m, **kwargs):
                calls.append(('injector', _name))
            monkeypatch.setattr(cls, m, _record)
        else:
            def _raise(*args, _name=m, **kwargs):
                raise AssertionError(
                    f"forbidden injector method called: {_name} — {_TASK}"
                )
            monkeypatch.setattr(cls, m, _raise)
    return True


# ── Shared route-library + locations fixture ─────────────────────────────────
# All plan_writes_for_vehicle / build_trips_for_vehicle tests need a real
# route library and a locations dict.  Vehicles must carry 'locationId'.

_LOC_ID = 'LOC-SHARED-01'          # delivery / Chicago
_RENTAL_LOC_ID = 'LOC-SHARED-R01'  # rental   / Chicago
_LOC_LA_ID = 'LOC-SHARED-LA-01'    # city-public / Los Angeles

_LIBRARY: dict = {
    'version': '1.0',
    'routes': {
        _LOC_ID: {
            'fleet_id': 'demo-lastmile-delivery',
            'metro': 'Chicago',
            'location_id': _LOC_ID,
            'routes': [{
                'points': [[-87.629, 41.878], [-87.619, 41.888], [-87.629, 41.878]],
                'distance_miles': 5.0,
                'duration_seconds': 1000.0,
            }],
        },
        _RENTAL_LOC_ID: {
            'fleet_id': 'demo-rental-carshare',
            'metro': 'Chicago',
            'location_id': _RENTAL_LOC_ID,
            'routes': [{
                'points': [[-87.629, 41.878], [-87.619, 41.888], [-87.629, 41.878]],
                'distance_miles': 5.0,
                'duration_seconds': 600.0,
            }],
        },
        _LOC_LA_ID: {
            'fleet_id': 'demo-city-public',
            'metro': 'Los Angeles',
            'location_id': _LOC_LA_ID,
            'routes': [{
                'points': [[-118.244, 34.052], [-118.234, 34.062], [-118.244, 34.052]],
                'distance_miles': 10.0,
                'duration_seconds': 1800.0,
            }],
        },
    },
}

_LOCATIONS: dict = {
    _LOC_ID: {
        'locationId': _LOC_ID,
        'timeZone': 'America/Chicago',
        'metro': 'Chicago',
        'latitude': 41.878,
        'longitude': -87.629,
        'name': 'Chicago Depot',
    },
    _RENTAL_LOC_ID: {
        'locationId': _RENTAL_LOC_ID,
        'timeZone': 'America/Chicago',
        'metro': 'Chicago',
        'latitude': 41.878,
        'longitude': -87.629,
        'name': 'Chicago Airport',
    },
    _LOC_LA_ID: {
        'locationId': _LOC_LA_ID,
        'timeZone': 'America/Los_Angeles',
        'metro': 'Los Angeles',
        'latitude': 34.052,
        'longitude': -118.244,
        'name': 'Los Angeles Depot',
    },
}

# Forbidden (service_name, operation_name) tuples at the botocore layer.
# service_model.service_name for boto3.client('location') is 'location' in
# this botocore version (loader name, not endpointPrefix 'geo').
_BOTOCORE_FORBIDDEN = frozenset({
    ('iot', 'CreateKeysAndCertificate'),
    ('iot-data', 'Publish'),
    ('location', 'CalculateRoute'),
})


def _patch_botocore_api_calls(monkeypatch, bc_calls: list) -> None:
    """Record every botocore API call at the BaseClient layer without hitting the
    network.

    Monkeypatches ``botocore.client.BaseClient._make_api_call`` so every call —
    regardless of how boto3 was imported (module global, function-local import,
    or a helper module) — is appended as ``(service_name, operation_name)`` to
    *bc_calls* and the network is never reached.  Returns ``{}`` for every call.

    This catches the gap in ``_patch_boto3_forbidden``: that helper patches only
    ``_mod.boto3``; a function-local ``import boto3`` bypasses it entirely.  The
    botocore layer is below every boto3 import path.
    """
    import botocore.client

    def _record(self, operation_name, api_params):
        bc_calls.append((self.meta.service_model.service_name, operation_name))
        if operation_name == 'GetCallerIdentity':
            # Call correction (5.2): the apply guard checks the account against STS.
            return {'Account': _ACCOUNT}
        return {}

    monkeypatch.setattr(botocore.client.BaseClient, '_make_api_call', _record)


def _patch_boto3_forbidden(monkeypatch, calls: list | None = None):
    """Patch boto3.client on the backfill module.

    For each of the three forbidden boto3 operations (iot:CreateKeysAndCertificate,
    iot-data:Publish, geo:CalculateRoute):
    - When *calls* is provided: the call is recorded as ``('boto3', op)`` into
      the list and the mock returns normally.  A ``try/except`` in the caller
      cannot hide the call.
    - When *calls* is None: the mock raises ``AssertionError``.
    """
    def _strict_client(service_name, **kwargs):
        mock = MagicMock()
        if service_name == 'iot':
            if calls is not None:
                def _iot_keys(*a, **k):
                    calls.append(('boto3', 'iot:CreateKeysAndCertificate'))
                mock.create_keys_and_certificate.side_effect = _iot_keys
            else:
                mock.create_keys_and_certificate.side_effect = AssertionError(
                    f"iot:CreateKeysAndCertificate called — forbidden — {_TASK}"
                )
        elif service_name == 'iot-data':
            if calls is not None:
                def _iot_pub(*a, **k):
                    calls.append(('boto3', 'iot-data:Publish'))
                mock.publish.side_effect = _iot_pub
            else:
                mock.publish.side_effect = AssertionError(
                    f"iot-data:Publish called — forbidden — {_TASK}"
                )
        elif service_name == 'location':
            if calls is not None:
                def _geo(*a, **k):
                    calls.append(('boto3', 'geo:CalculateRoute'))
                mock.calculate_route.side_effect = _geo
            else:
                mock.calculate_route.side_effect = AssertionError(
                    f"geo:CalculateRoute called — forbidden — {_TASK}"
                )
        return mock

    boto3_mock = MagicMock()
    boto3_mock.client.side_effect = _strict_client
    boto3_mock.Session.return_value.client.side_effect = _strict_client
    if _mod is not None:
        monkeypatch.setattr(_mod, 'boto3', boto3_mock, raising=False)


# ── D7-1: deterministic trip id ───────────────────────────────────────────────

def test_tripid_is_deterministic_hash():
    """tripId must be a deterministic hash of (vehicleId, start_time, ordinal,
    writer_version); the same inputs must always produce the same id.

    Task 5.2 D7: tripId is a hash of (vehicleId, start_time, ordinal,
    writer_version) — a re-run overwrites.
    """
    _require_mod()
    build = getattr(_mod, 'build_trip_id', None)
    assert build is not None, (
        "backfill_managed_fleet_history must expose build_trip_id() — " + _TASK
    )
    vid = 'MRDN0000000000001'
    t0 = 1_700_000_000
    id_a = build(vehicle_id=vid, start_time=t0, ordinal=0, writer_version='v1')
    id_b = build(vehicle_id=vid, start_time=t0, ordinal=0, writer_version='v1')
    assert id_a == id_b, (
        "build_trip_id must be deterministic for the same inputs — " + _TASK
    )
    id_c = build(vehicle_id=vid, start_time=t0, ordinal=1, writer_version='v1')
    assert id_a != id_c, (
        "build_trip_id must differ when ordinal differs — " + _TASK
    )
    import re
    assert re.fullmatch(r'[0-9a-f]{16,64}', id_a), (
        "build_trip_id must return a hex string — " + _TASK
    )


# ── D7-1b: deterministic event id ────────────────────────────────────────────

def test_event_id_is_deterministic():
    """eventId must be a deterministic hash of the same (vehicleId, event_time,
    ordinal, writer_version) inputs — not uuid4() or a timestamp.

    Task 5.2 D7 / C4: eventId determinism is never tested in the original file.
    """
    _require_mod()
    build = getattr(_mod, 'build_event_id', None)
    assert build is not None, (
        "backfill_managed_fleet_history must expose build_event_id() — " + _TASK
    )
    vid = 'MRDN0000000000003'
    t0 = 1_700_001_000
    id_a = build(vehicle_id=vid, event_time=t0, ordinal=0, writer_version='v1')
    id_b = build(vehicle_id=vid, event_time=t0, ordinal=0, writer_version='v1')
    assert id_a == id_b, (
        "build_event_id must be deterministic for the same inputs — " + _TASK
    )
    id_c = build(vehicle_id=vid, event_time=t0, ordinal=1, writer_version='v1')
    assert id_a != id_c, (
        "build_event_id must differ when ordinal differs — " + _TASK
    )
    import re
    assert re.fullmatch(r'[0-9a-f]{16,64}', id_a), (
        "build_event_id must return a hex string — " + _TASK
    )


# ── D7-2: re-run produces same trip ids (entry-point level) ──────────────────

def test_rerun_produces_same_trip_ids():
    """Running plan_backfill (or equivalent) for the same vehicle + window twice
    produces identical tripIds — the entry point is called, not just build_trip_id.

    Task 5.2 D7 / C4 fix: the original test called build_trip_id twice, which
    cannot catch a caller that bypasses it via uuid4().  This test calls the
    planning function twice.

    Fixture correction (build brief item 2): fleet id changed from
    'demo-delivery' (not a duty-cycle key) to 'demo-lastmile-delivery'.
    """
    _require_mod()
    plan_fn = (
        getattr(_mod, 'plan_backfill', None)
        or getattr(_mod, 'plan_writes_for_vehicle', None)
        or getattr(_mod, 'get_planned_trips', None)
    )
    assert plan_fn is not None, (
        "backfill_managed_fleet_history must expose plan_backfill() or "
        "plan_writes_for_vehicle() for re-run idempotency testing — " + _TASK
    )

    # Fixture correction: 'demo-delivery' is not a duty-cycle key;
    # real slug is 'demo-lastmile-delivery'.
    vehicle = {
        'vehicleId': 'MRDN0000000000002',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': _LOC_ID,
        'in_service_date': '2020-01-01',
        'assignedDriverId': 'DRV-DEMO-001',
    }
    run_date = '2026-10-01'

    run1 = plan_fn(vehicle=vehicle, run_date=run_date, window_days=2,
                   library=_LIBRARY, locations=_LOCATIONS)
    run2 = plan_fn(vehicle=vehicle, run_date=run_date, window_days=2,
                   library=_LIBRARY, locations=_LOCATIONS)

    assert run1, "plan_backfill must return at least one item — " + _TASK

    trips1 = [r for r in run1 if r.get('kind') == 'trip']
    trips2 = [r for r in run2 if r.get('kind') == 'trip']
    assert trips1, "plan_backfill must include at least one trip item — " + _TASK

    ids1 = [t['tripId'] for t in trips1]
    ids2 = [t['tripId'] for t in trips2]
    assert ids1 == ids2, (
        "plan_backfill run twice for the same vehicle+window must produce "
        "identical tripIds — " + _TASK
    )


# ── D7-3: forbidden methods are not called ────────────────────────────────────

_ACCOUNT = '123456789012'


def test_forbidden_methods_are_never_called(monkeypatch):
    """The script must not call any of the injector's real forbidden methods, and
    must not trigger iot:CreateKeysAndCertificate, iot-data:Publish, or
    geo:CalculateRoute — under BOTH dry_run=True and dry_run=False.

    Fix Group 2 / F2.3 — cycle-2 C3 fix:
    - Uses recording (list) rather than raising so that broad
      ``except Exception: pass`` wrappers in the caller cannot hide the call.
    - Runs with dry_run=True, asserts calls list empty, then resets and runs
      with dry_run=False, asserts calls list empty again.
    - Asserts _patch_injector_forbidden returned True (injector importable and
      every name in _INJECTOR_FORBIDDEN found on the class).

    Mutations that must be caught:
    - Mutant 9: call _create_vehicle_certificates only under ``if not dry_run:``
      (passes the old dry_run=True-only test; caught here via dry_run=False run).
    - Same mutant wrapped in ``try/except Exception: pass``: the call is recorded
      before the except runs, so calls is non-empty (caught).
    """
    _require_mod()

    calls: list = []
    bc_calls: list = []

    # _patch_injector_forbidden must return True — injector importable and all
    # forbidden names present on the class.
    patched = _patch_injector_forbidden(monkeypatch, calls)
    assert patched is True, (
        "_patch_injector_forbidden returned False — injector not importable or "
        "a method in _INJECTOR_FORBIDDEN is missing from the class — " + _TASK
    )

    _patch_boto3_forbidden(monkeypatch, calls)
    # botocore-layer guard: catches function-local `import boto3` and helper
    # modules that bypass the module-global patch above.
    _patch_botocore_api_calls(monkeypatch, bc_calls)

    run_fn = getattr(_mod, 'run_backfill', None) or getattr(_mod, 'main', None)
    assert run_fn is not None, (
        "backfill_managed_fleet_history must expose run_backfill() or main() — " + _TASK
    )

    # Fixture/call corrections (5.2): a real demo slug, a location in the shared
    # synthetic library, an in-service date; run_backfill needs the library and
    # locations, and the real run needs the apply guard's stage and account.
    _VEHICLE = {
        'vehicleId': 'MRDN0000000000003',
        'vin': 'MRDN0000000000003',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': _LOC_ID,
        'in_service_date': '2020-01-01',
        'assignedDriverId': 'DRV-DEMO-001',
    }
    monkeypatch.setattr(_mod, '_sleep', lambda s: None)
    # A real session (the module's own boto3 is the strict mock above, so any
    # stray boto3.client() in the module is still caught); its calls reach the
    # botocore recorder.
    import boto3 as _real_boto3
    _kw = dict(vehicles=[_VEHICLE], library=_LIBRARY, locations=_LOCATIONS,
               run_date='2026-10-05', window_days=3, stage='staging',
               session=_real_boto3.Session(region_name='us-west-2'))

    # ── dry_run=True pass ────────────────────────────────────────────────────
    calls.clear()
    bc_calls.clear()
    report = run_fn(dry_run=True, **_kw)
    assert report['totals']['trips'] >= 1, 'anti-vacuity: the dry run planned no trip'
    assert calls == [], (
        "run_backfill(dry_run=True) called a forbidden injector method or boto3 "
        f"operation: {calls!r} — " + _TASK
    )
    _bad = [c for c in bc_calls if c in _BOTOCORE_FORBIDDEN]
    assert not _bad, (
        "run_backfill(dry_run=True) triggered forbidden botocore call(s) "
        f"{_bad!r} — function-local import or helper-module boto3 not guarded — "
        + _TASK
    )

    # ── dry_run=False pass ───────────────────────────────────────────────────
    calls.clear()
    bc_calls.clear()
    run_fn(dry_run=False, account_id=_ACCOUNT, **_kw)
    assert ('dynamodb', 'BatchWriteItem') in bc_calls, (
        'anti-vacuity: the real run wrote no trips batch')
    assert calls == [], (
        "run_backfill(dry_run=False) called a forbidden injector method or boto3 "
        f"operation: {calls!r} — " + _TASK
    )
    _bad = [c for c in bc_calls if c in _BOTOCORE_FORBIDDEN]
    assert not _bad, (
        "run_backfill(dry_run=False) triggered forbidden botocore call(s) "
        f"{_bad!r} — function-local import or helper-module boto3 not guarded — "
        + _TASK
    )


# ── D7-4: coverage record written before first trip ──────────────────────────

def test_coverage_written_before_first_trip():
    """The coverage-interval record for a vehicle must appear before its first
    trip record in the ordered write plan.

    Task 5.2 D7 / C4 fix: the original test read the module global
    ``_last_write_order`` without running the script, making the test
    order-dependent.  This test calls plan_writes_for_vehicle directly.

    Fixture correction (build brief item 2): fleet id changed from
    'demo-delivery' to 'demo-lastmile-delivery'.
    """
    _require_mod()
    plan_fn = (
        getattr(_mod, 'plan_writes_for_vehicle', None)
        or getattr(_mod, 'plan_backfill', None)
    )
    assert plan_fn is not None, (
        "backfill_managed_fleet_history must expose plan_writes_for_vehicle() — " + _TASK
    )

    # Fixture correction: real duty-cycle slug
    vehicle = {
        'vehicleId': 'MRDN0000000000004',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': _LOC_ID,
        'in_service_date': '2020-01-01',
        'assignedDriverId': 'DRV-DEMO-002',
    }
    writes = plan_fn(vehicle=vehicle, run_date='2026-10-01', window_days=1,
                     library=_LIBRARY, locations=_LOCATIONS)
    assert writes, "plan_writes_for_vehicle must return at least one item — " + _TASK

    # Find the first trip write and the first coverage write
    first_coverage = next(
        (i for i, w in enumerate(writes) if w.get('kind') in ('coverage', 'interval')),
        None,
    )
    first_trip = next(
        (i for i, w in enumerate(writes) if w.get('kind') == 'trip'),
        None,
    )
    assert first_coverage is not None, (
        "plan_writes_for_vehicle must include a coverage/interval write — " + _TASK
    )
    assert first_trip is not None, (
        "plan_writes_for_vehicle must include at least one trip write — " + _TASK
    )
    assert first_coverage < first_trip, (
        f"coverage write (position {first_coverage}) must precede the first trip write "
        f"(position {first_trip}) — " + _TASK
    )


# ── D7-5a: rental trips carry no driverId ────────────────────────────────────

def test_rental_trips_have_no_driver():
    """Trips generated for rental-fleet vehicles must not include a driverId.

    Task 5.2 D7: rental trips carry no driver.

    Fixture corrections (build brief item 2):
    - fleet id 'fleet-rental' → real slug 'demo-rental-carshare'.
    - A fulfilled booking covering the day is added (U4: rental trips only
      inside fulfilled bookings); the test still asserts no driverId.
    """
    _require_mod()
    build_trips = getattr(_mod, 'build_trips_for_vehicle', None)
    assert build_trips is not None, (
        "backfill_managed_fleet_history must expose build_trips_for_vehicle() — " + _TASK
    )
    # Fixture correction: real rental slug and a fulfilled booking covering the
    # planning day (run_date='2026-10-01', day_count=1 → Sep 30). The VIN is one the
    # rental drive-day draw admits on Sep 30 (5.5 (a), 2026-10-17; was ...010, a skipped day).
    _vin = 'MRDN0000000000012'
    _booking = {
        'request_id': 'REQ-TEST-001',
        'vin': _vin,
        'location_id': _RENTAL_LOC_ID,   # fixture correction (W3): real rows carry it
        'outcome': 'fulfilled',
        'start_at': '2026-09-30T00:00:00Z',
        'end_at': '2026-09-30T23:59:59Z',
    }
    vehicle = {
        'vehicleId': _vin,
        'fleetId': 'demo-rental-carshare',
        'locationId': _RENTAL_LOC_ID,
        'assignedDriverId': None,
        'in_service_date': '2020-01-01',  # fixture correction: fail-closed skip needs a date
    }
    trips = build_trips(
        vehicle=vehicle,
        fleet_type='rental',
        day_count=1,
        bookings=[_booking],
        run_date='2026-10-01',
        library=_LIBRARY,
        locations=_LOCATIONS,
    )
    assert trips, (
        "build_trips_for_vehicle must return at least one trip for a rental vehicle — "
        + _TASK
    )
    for t in trips:
        assert 'driverId' not in t or t['driverId'] is None, (
            f"rental trip must carry no driverId, got {t!r} — " + _TASK
        )


# ── D7-5b: non-rental trips carry the vehicle's assigned driver ───────────────

def test_non_rental_trips_carry_vehicle_assigned_driver():
    """Trips for depot fleet vehicles must carry the vehicle's assignedDriverId,
    not the driver row's own fleetId, AND each trip's fleetId must equal the
    vehicle's fleetId.

    Fix Group 2 / F2.3 — cycle-2 D7-5b suggestion fix:
    The original guard was ``t.get('fleetId') != driver_row['fleetId']``, which
    passes when a trip carries no fleetId (None != 'external-…' is True).
    The correct assertion is ``t.get('fleetId') == vehicle['fleetId']``: a
    trip whose fleetId is absent or carries the wrong fleet now fails.

    Task 5.2 D7 / C4 fix: fixture now includes a driver whose own fleetId is
    outside the demo fleets (attributing via the driver row's fleetId would
    produce the wrong fleet association).

    Fixture correction (build brief item 2): fleet id 'demo-delivery' → real
    slug 'demo-lastmile-delivery'.
    """
    _require_mod()
    build_trips = getattr(_mod, 'build_trips_for_vehicle', None)
    assert build_trips is not None, (
        "backfill_managed_fleet_history must expose build_trips_for_vehicle() — " + _TASK
    )

    # Driver whose own fleetId is deliberately outside the demo fleets.
    # Attribution must follow the vehicle's assignedDriverId, not this value.
    driver_id = 'DRV-DEMO-001'
    driver_row = {
        'driverId': driver_id,
        # fleetId from a different, non-demo fleet — attribution must NOT use this
        'fleetId': 'external-fleet-not-in-demo',
    }
    # Fixture correction: real delivery slug, locationId, deterministic run_date
    vehicle = {
        'vehicleId': 'MRDN0000000000020',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': _LOC_ID,
        'assignedDriverId': driver_id,
        'in_service_date': '2020-01-01',  # fixture correction: fail-closed skip needs a date
    }
    trips = build_trips(
        vehicle=vehicle,
        fleet_type='depot',
        day_count=1,
        # Pass the driver row so the implementation has no excuse to look it up
        driver_rows={driver_id: driver_row},
        run_date='2026-10-04',
        library=_LIBRARY,
        locations=_LOCATIONS,
    )
    assert trips, (
        "build_trips_for_vehicle must return at least one trip for a depot vehicle — "
        + _TASK
    )
    for t in trips:
        assert t.get('driverId') == driver_id, (
            f"depot trip must carry the vehicle's assignedDriverId '{driver_id}', "
            f"got {t.get('driverId')!r} — " + _TASK
        )
        # fleetId must equal the vehicle's fleetId — an absent fleetId fails here.
        # (t.get('fleetId') != driver_row['fleetId'] is insufficient: None != x
        # is True, so a trip with no fleetId would pass that weaker check.)
        assert t.get('fleetId') == vehicle['fleetId'], (
            f"trip fleetId must equal vehicle['fleetId']={vehicle['fleetId']!r}; "
            f"got {t.get('fleetId')!r} — an absent or driver-sourced fleetId fails "
            f"— {_TASK}"
        )


# ── D7-6: not-in-service vehicles are skipped by in_service_date ─────────────

def test_not_in_service_vehicles_are_skipped():
    """Vehicles with in_service_date on or after the run date are skipped.

    Task 5.2 D7 / C4 fix: spec D7 / enroll_demo_fleets_stage1.py:567 defines
    the rule via in_service_date, not a 'status' string.  A correct
    implementation skipping by in_service_date will fail a stub that skips by
    status — the intended mutation.

    Mutations that must be caught:
    - A stub that checks status ('not_in_service', 'pending', …) instead of
      in_service_date: test passes a vehicle with no 'status' key and a future
      in_service_date, expecting skip=True; the stub returns False → caught.
    """
    _require_mod()
    is_skipped = getattr(_mod, 'should_skip_vehicle', None)
    assert is_skipped is not None, (
        "backfill_managed_fleet_history must expose should_skip_vehicle() — " + _TASK
    )

    today = _today()
    tomorrow = _day_offset(1)
    yesterday = _day_offset(-1)

    # in_service_date strictly after the run date → not yet in service → skipped.
    # No 'status' key — the test is checking in_service_date, not status.
    future_vehicle = {
        'vehicleId': 'MRDN0000000000099',
        'in_service_date': tomorrow,
    }
    assert is_skipped(future_vehicle), (
        f"should_skip_vehicle must return True for in_service_date={tomorrow!r} "
        f"(after run date {today!r}); spec D7 / stage1.py:567 — " + _TASK
    )

    # in_service_date equal to the run date → not yet in service on that day → skipped
    # (the backfill window is [B-90, B); B=run_date; a vehicle entering service on
    # run_date has no days in the window).
    today_vehicle = {
        'vehicleId': 'MRDN0000000000098',
        'in_service_date': today,
    }
    assert is_skipped(today_vehicle), (
        f"should_skip_vehicle must return True for in_service_date={today!r} "
        f"(on the run date — window [B-90, B) contains no in-service days) — "
        + _TASK
    )

    # in_service_date before the run date → in service → NOT skipped
    past_vehicle = {
        'vehicleId': 'MRDN0000000000100',
        'in_service_date': yesterday,
    }
    assert not is_skipped(past_vehicle), (
        f"should_skip_vehicle must return False for in_service_date={yesterday!r} "
        f"(before run date {today!r}) — " + _TASK
    )



# ═══════════════════════════════════════════════════════════════════════════════
# New tests (task 5.2 build brief § "add tests for:")
# ═══════════════════════════════════════════════════════════════════════════════


# ── N1: schedule follows the duty-cycle table ─────────────────────────────────

def test_schedule_follows_duty_cycle_table():
    """plan_writes_for_vehicle generates trips only on the fleet's weekdays.

    demo-lastmile-delivery: weekdays [0,1,2,3,4,5] (Mon–Sat).
    2026-10-04 is Sunday (weekday 6) → not a driving day → no trips.
    2026-10-03 is Saturday (weekday 5) → driving day → trips present.

    Mutant that must be caught: always driving (ignore weekdays).
    """
    _require_mod()
    plan_fn = getattr(_mod, 'plan_writes_for_vehicle', None)
    assert plan_fn is not None, _TASK

    vehicle = {
        'vehicleId': 'MRDN0000000000050',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': _LOC_ID,
        'in_service_date': '2020-01-01',
        'assignedDriverId': 'DRV-DEMO-010',
    }

    # run_date=2026-10-05 (Monday), window_days=1 → only day is 2026-10-04 (Sunday)
    result_sun = plan_fn(vehicle=vehicle, run_date='2026-10-05', window_days=1,
                         library=_LIBRARY, locations=_LOCATIONS)
    trips_sun = [r for r in result_sun if r.get('kind') == 'trip']
    assert trips_sun == [], (
        "Sunday is not in demo-lastmile-delivery weekdays [0-5]; "
        "no trips expected — " + _TASK
    )

    # run_date=2026-10-04 (Sunday), window_days=1 → only day is 2026-10-03 (Saturday = 5)
    result_sat = plan_fn(vehicle=vehicle, run_date='2026-10-04', window_days=1,
                         library=_LIBRARY, locations=_LOCATIONS)
    trips_sat = [r for r in result_sat if r.get('kind') == 'trip']
    assert trips_sat, (
        "Saturday (weekday 5) IS in demo-lastmile-delivery weekdays; "
        "trips expected — " + _TASK
    )


# ── N2: rental trips only inside fulfilled bookings ───────────────────────────

def test_rental_trips_only_inside_fulfilled_bookings():
    """plan_writes_for_vehicle produces no rental trips for a day without a
    fulfilled booking (U4), and does produce trips when one is present.

    Mutant that must be caught: plan trips regardless of bookings.
    """
    _require_mod()
    plan_fn = getattr(_mod, 'plan_writes_for_vehicle', None)
    assert plan_fn is not None, _TASK

    vin = 'MRDN0000000000060'
    vehicle = {
        'vehicleId': vin,
        'fleetId': 'demo-rental-carshare',
        'locationId': _RENTAL_LOC_ID,
        'in_service_date': '2020-01-01',
    }

    # Window: 2026-10-01 → days [Sep 30]. A rental day drives iff it is booked and the
    # drive-day draw admits it (5.5 (a)); the draw admits this VIN on Sep 30.

    # Empty booking source (no fulfilled bookings) → no rental trips
    result_no_src = plan_fn(
        vehicle=vehicle,
        run_date='2026-10-01',
        window_days=1,
        library=_LIBRARY,
        locations=_LOCATIONS,
        booking_source=_mod.StaticBookingSource([]),
    )
    trips_no_src = [r for r in result_no_src if r.get('kind') == 'trip']
    assert trips_no_src == [], (
        "Rental vehicle with no fulfilled bookings must produce no trips — " + _TASK
    )

    # Fulfilled booking covering the day → trips
    booking = {
        'request_id': 'REQ-N2-001',
        'vin': vin,
        'location_id': _RENTAL_LOC_ID,   # fixture correction (W3): real rows carry it
        'outcome': 'fulfilled',
        'start_at': '2026-09-30T00:00:00Z',
        'end_at': '2026-09-30T23:59:59Z',
    }
    if _mod is not None:
        src = _mod.StaticBookingSource([booking])
    result_with = plan_fn(
        vehicle=vehicle,
        run_date='2026-10-01',
        window_days=1,
        booking_source=src,
        library=_LIBRARY,
        locations=_LOCATIONS,
    )
    trips_with = [r for r in result_with if r.get('kind') == 'trip']
    assert trips_with, (
        "Rental vehicle with a fulfilled booking must produce ≥1 trip — " + _TASK
    )


# ── N3: unsettled day neither planned nor covered ─────────────────────────────

def test_unsettled_day_not_planned_or_covered():
    """A day with at least one pending booking is unsettled; plan_writes_for_vehicle
    must skip it entirely — no trips and no coverage for that day.

    Mutant that must be caught: plan trips on unsettled days.
    """
    _require_mod()
    plan_fn = getattr(_mod, 'plan_writes_for_vehicle', None)
    assert plan_fn is not None, _TASK

    vin = 'MRDN0000000000070'
    vehicle = {
        'vehicleId': vin,
        'fleetId': 'demo-rental-carshare',
        'locationId': _RENTAL_LOC_ID,
        'in_service_date': '2020-01-01',
    }

    # One pending booking starting on Sep 30 → unsettled day
    pending_booking = {
        'request_id': 'REQ-N3-001',
        'vin': vin,
        'outcome': 'pending',
        'start_at': '2026-09-30T00:00:00Z',
        'end_at': '2026-09-30T23:59:59Z',
    }
    src = _mod.StaticBookingSource([pending_booking])

    result = plan_fn(
        vehicle=vehicle,
        run_date='2026-10-01',
        window_days=1,
        booking_source=src,
        library=_LIBRARY,
        locations=_LOCATIONS,
    )
    trips = [r for r in result if r.get('kind') == 'trip']
    assert trips == [], (
        "Unsettled day (pending booking) must produce no trips — " + _TASK
    )


# ── N4: per-trip route from the vehicle's own location and metro ──────────────

def test_route_sampled_from_vehicle_location():
    """When a route library and a vehicle locationId are provided,
    plan_writes_for_vehicle samples the route from that location and records the
    metro on each trip.

    Mutant that must be caught: route sampled from another location/metro.
    """
    _require_mod()
    plan_fn = getattr(_mod, 'plan_writes_for_vehicle', None)
    assert plan_fn is not None, _TASK

    loc_id = 'LOC-CHI-01'
    minimal_library = {
        'version': '1.0',
        'routes': {
            loc_id: {
                'fleet_id': 'demo-lastmile-delivery',
                'metro': 'Chicago',
                'location_id': loc_id,
                'routes': [
                    {
                        'points': [[-87.629, 41.878], [-87.619, 41.888], [-87.629, 41.878]],
                        'distance_miles': 5.0,
                    }
                ],
            }
        },
    }

    vehicle = {
        'vehicleId': 'MRDN0000000000080',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': loc_id,
        'in_service_date': '2020-01-01',
        'assignedDriverId': 'DRV-DEMO-020',
    }

    result = plan_fn(
        vehicle=vehicle,
        run_date='2026-10-04',   # Sunday; window_days=1 → Oct 3 (Saturday, driving day)
        window_days=1,
        library=minimal_library,
        locations={loc_id: {'locationId': loc_id, 'timeZone': 'America/Chicago',
                             'metro': 'Chicago', 'latitude': 41.878,
                             'longitude': -87.629, 'name': 'Chicago Test'}},
    )
    trips = [r for r in result if r.get('kind') == 'trip']
    assert trips, "Expected ≥1 trip with library+locationId — " + _TASK

    for t in trips:
        assert t['attributes']['city'] == 'Chicago', (
            f"trip metro must equal the location's metro 'Chicago', got {t.get('metro')!r} — "
            + _TASK
        )


# ── N5: days with another writer's trip are skipped ──────────────────────────

def test_days_with_other_writers_trip_are_skipped():
    """A day that already contains a trip by a different writer must be skipped.

    Mutant that must be caught: plan over an existing other-writer day.
    """
    _require_mod()
    plan_fn = getattr(_mod, 'plan_writes_for_vehicle', None)
    assert plan_fn is not None, _TASK

    vehicle = {
        'vehicleId': 'MRDN0000000000090',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': _LOC_ID,
        'in_service_date': '2020-01-01',
        'assignedDriverId': 'DRV-DEMO-030',
    }

    # Saturday Oct 3 2026 is the driving day for window_days=1 from Oct 4
    import datetime as _dt
    day = _dt.date(2026, 10, 3)
    day_start_ms = int(
        _dt.datetime(day.year, day.month, day.day, 8, 0, 0,
                     tzinfo=_dt.timezone.utc).timestamp() * 1000
    )
    other_trip = {
        'vehicleId': vehicle['vehicleId'],
        'startTime': day_start_ms,
        'writer': 'other-writer',
    }

    result = plan_fn(
        vehicle=vehicle,
        run_date='2026-10-04',
        window_days=1,
        existing_trips=[other_trip],
        library=_LIBRARY,
        locations=_LOCATIONS,
    )
    trips = [r for r in result if r.get('kind') == 'trip']
    assert trips == [], (
        "A day already claimed by another writer must be skipped — " + _TASK
    )

    # Without the other-writer trip, the same day is planned
    result_clean = plan_fn(
        vehicle=vehicle,
        run_date='2026-10-04',
        window_days=1,
        library=_LIBRARY,
        locations=_LOCATIONS,
    )
    trips_clean = [r for r in result_clean if r.get('kind') == 'trip']
    assert trips_clean, (
        "Without an existing trip the day must be planned (anti-vacuity) — " + _TASK
    )


# ── N6: adapter restores globals and calls generate_enhanced_trip_data ────────

def test_adapter_context_restores_globals():
    """The _adapter_context context manager must swap and restore the injector
    module's ``random`` global; the adapter class must call
    ``generate_enhanced_trip_data`` via the planned-route overrides (never the
    real Amazon Location or IoT paths).

    This test verifies three things:
    1. Before context exit: ``random`` global is replaced (seeded Random).
    2. After context exit: ``random`` global is restored to its original.
    3. The _BackfillAdapter subclass is importable from the module.
    """
    _require_mod()

    # The module must expose _BackfillAdapter (or BackfillAdapter)
    adapter_cls = (
        getattr(_mod, '_BackfillAdapter', None)
        or getattr(_mod, 'BackfillAdapter', None)
    )
    assert adapter_cls is not None, (
        "backfill_managed_fleet_history must expose _BackfillAdapter — " + _TASK
    )

    ctx_fn = (
        getattr(_mod, '_adapter_context', None)
        or getattr(_mod, 'adapter_context', None)
    )
    assert ctx_fn is not None, (
        "backfill_managed_fleet_history must expose _adapter_context — " + _TASK
    )

    # Import injector module and save the original random reference
    if _SIM_PATH not in sys.path:
        sys.path.insert(0, _SIM_PATH)
    import enhanced_historical_data_injector as _inj_mod
    original_random = _inj_mod.random

    import datetime as _dt

    planned_route = {
        'points': [[-87.629, 41.878], [-87.619, 41.888], [-87.629, 41.878]],
        'distance_miles': 5.0,
    }
    frozen_now = _dt.datetime(2026, 9, 30, 10, 0, 0, tzinfo=_dt.timezone.utc)

    # During the context: random is replaced with a seeded instance
    with ctx_fn(seed_str='test-seed-n6', frozen_now=frozen_now,
                planned_route=planned_route) as rng:
        swapped_random = _inj_mod.random
        assert swapped_random is rng, (
            "_adapter_context must replace injector random with the yielded rng — "
            + _TASK
        )
        assert swapped_random is not original_random, (
            "random must be swapped inside the context — " + _TASK
        )

    # After the context: original random restored
    assert _inj_mod.random is original_random, (
        "_adapter_context must restore original random in finally — " + _TASK
    )



# ═══════════════════════════════════════════════════════════════════════════════
# Fix-departure tests (task 5.2 build-brief departures, fixed in this commit)
# ═══════════════════════════════════════════════════════════════════════════════


# ── FD-1: build_trips calls real injector generators, never base-class AWS paths

def test_build_trips_calls_real_injector_generators(monkeypatch):
    """build_trips_for_vehicle must:
    - Call the real generate_enhanced_trip_data (base class, once per trip slot).
    - Call the real generate_enhanced_safety_events (base class, once per draw).
    - Never call _calculate_real_route or _generate_realistic_coordinates on
      the BASE class (the adapter subclass overrides both — no AWS call).
    - Leave injector fields on each trip: routeGeometry, route, startLocation,
      endLocation, averageSpeed, attributes.

    Mutations that must be caught (each breaks one assertion):
    - build_trips bypasses generate_enhanced_trip_data → trip_calls == 0 fails.
    - build_trips bypasses generate_enhanced_safety_events → event_calls == 0
      fails when safety_rate == 1.0.
    - build_trips calls the BASE _calculate_real_route → base_route_calls != []
      fails.
    - build_trips calls the BASE _generate_realistic_coordinates → coord_calls
      != [] fails.
    - build_trips strips routeGeometry → field assertion fails.
    """
    _require_mod()

    build_fn = getattr(_mod, 'build_trips_for_vehicle', None)
    assert build_fn is not None, (
        "backfill_managed_fleet_history must expose build_trips_for_vehicle() — "
        + _TASK
    )

    if _SIM_PATH not in sys.path:
        sys.path.insert(0, _SIM_PATH)
    import enhanced_historical_data_injector as _inj

    # ── Spy on base-class generators (called once per trip / event draw) ──────
    trip_calls: list = []
    event_calls: list = []
    base_coord_calls: list = []
    base_route_calls: list = []

    _orig_gen_trip = _inj.EnhancedHistoricalDataInjector.generate_enhanced_trip_data
    _orig_gen_evt = _inj.EnhancedHistoricalDataInjector.generate_enhanced_safety_events

    def _spy_trip(self, *args, **kwargs):
        trip_calls.append(1)
        return _orig_gen_trip(self, *args, **kwargs)

    def _spy_evt(self, *args, **kwargs):
        event_calls.append(1)
        return _orig_gen_evt(self, *args, **kwargs)

    def _spy_base_coord(self, *args, **kwargs):
        base_coord_calls.append(1)
        return ((0.0, 0.0), (0.01, 0.01))  # pragma: no cover

    def _spy_base_route(self, *args, **kwargs):
        base_route_calls.append(1)  # pragma: no cover
        return {
            'distance_miles': 5.0, 'duration_seconds': 720.0,
            'geometry': [], 'start_address': '', 'end_address': '',
            'real_route': False,
        }

    monkeypatch.setattr(
        _inj.EnhancedHistoricalDataInjector,
        'generate_enhanced_trip_data', _spy_trip,
    )
    monkeypatch.setattr(
        _inj.EnhancedHistoricalDataInjector,
        'generate_enhanced_safety_events', _spy_evt,
    )
    monkeypatch.setattr(
        _inj.EnhancedHistoricalDataInjector,
        '_generate_realistic_coordinates', _spy_base_coord,
    )
    monkeypatch.setattr(
        _inj.EnhancedHistoricalDataInjector,
        '_calculate_real_route', _spy_base_route,
    )

    # Patch duty cycle so safety_event_rate == 1.0 → every trip gets an event.
    base_dc = _mod.load_duty_cycle()
    import copy
    dc_high = copy.deepcopy(base_dc)
    dc_high['demo-lastmile-delivery']['safety_event_rate'] = 1.0
    monkeypatch.setattr(_mod, 'load_duty_cycle', lambda path=None: dc_high)

    vehicle = {
        'vehicleId': 'MRDN0000000000300',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': _LOC_ID,
        'in_service_date': '2020-01-01',
        'assignedDriverId': 'DRV-DEMO-SPY',
    }
    # 2026-10-04 is Sunday; window_days=1 → only day = 2026-10-03 (Saturday, driving day)
    items = build_fn(
        vehicle=vehicle,
        fleet_type='depot',
        day_count=1,
        run_date='2026-10-04',
        library=_LIBRARY,
        locations=_LOCATIONS,
    )

    trip_items = [t for t in items if t.get('kind') == 'trip']
    event_items = [t for t in items if t.get('kind') == 'safety_event']

    assert trip_items, (
        "build_trips_for_vehicle must return ≥1 trip — " + _TASK
    )

    # generate_enhanced_trip_data called at least once per planned slot
    n_slots = len(trip_items)
    assert len(trip_calls) >= n_slots, (
        f"generate_enhanced_trip_data must be called at least {n_slots} time(s) "
        f"(once per slot, possibly retried); got {len(trip_calls)} — " + _TASK
    )

    # generate_enhanced_safety_events called at least once (rate==1.0, so every
    # trip should have an event; at minimum one draw attempt per trip)
    assert len(event_calls) >= n_slots, (
        f"generate_enhanced_safety_events must be called at least {n_slots} "
        f"time(s) when safety_event_rate==1.0; got {len(event_calls)} — " + _TASK
    )
    assert event_items, (
        "With safety_event_rate==1.0 every trip must produce a safety_event "
        "item — " + _TASK
    )

    # BASE class _calculate_real_route / _generate_realistic_coordinates NEVER
    # called — the adapter subclass overrides both.
    assert base_coord_calls == [], (
        "_generate_realistic_coordinates on the BASE class must never be called; "
        "the adapter subclass overrides it — " + _TASK
    )
    assert base_route_calls == [], (
        "_calculate_real_route on the BASE class must never be called; "
        "the adapter subclass overrides it — " + _TASK
    )

    # Injector-generated fields must survive on every trip
    _REQUIRED = ('routeGeometry', 'route', 'startLocation', 'endLocation',
                 'averageSpeed', 'attributes')
    for t in trip_items:
        missing = [f for f in _REQUIRED if f not in t]
        assert not missing, (
            f"trip is missing injector fields {missing!r}; "
            f"got keys={sorted(t.keys())!r} — " + _TASK
        )


# ── FD-2: AthenaBookingSource.prefetch issues exactly one Athena query ────────

def test_athena_booking_source_prefetch_one_query(monkeypatch):
    """AthenaBookingSource.prefetch must issue exactly one StartQueryExecution
    for a set of location_ids and a date window; subsequent get_bookings_for_vin
    calls for any VIN/day within that window must answer from memory.

    3 VINs × 5 days = 15 get_bookings_for_vin calls → exactly 1
    start_query_execution.

    Mutant that must be caught: get_bookings_for_vin issues a query per VIN
    rather than reading from the prefetch cache → count > 1 fails.
    """
    _require_mod()

    src_cls = getattr(_mod, 'AthenaBookingSource', None)
    assert src_cls is not None, (
        "backfill_managed_fleet_history must expose AthenaBookingSource — " + _TASK
    )

    import botocore.client

    athena_call_counts: dict[str, int] = {}

    # Mock botocore at the lowest layer so every boto3.client('athena') path
    # goes through the same counter.
    def _mock_make_api_call(self, operation_name, api_params):
        svc = self.meta.service_model.service_name
        key = f"{svc}.{operation_name}"
        athena_call_counts[key] = athena_call_counts.get(key, 0) + 1

        if operation_name == 'StartQueryExecution':
            return {'QueryExecutionId': 'exec-001'}
        if operation_name == 'GetQueryExecution':
            return {
                'QueryExecution': {'Status': {'State': 'SUCCEEDED'}}
            }
        if operation_name == 'GetQueryResults':
            # Simulate 3 booking rows (one per VIN) in a single page
            vins = ['VIN-A', 'VIN-B', 'VIN-C']
            columns = ['vin', 'outcome', 'start_at', 'end_at',
                       'request_id', 'fleet_id', 'location_id',
                       'requested_at', 'booking_type', 'lead_time_days', 'event_id']
            rows_data = [
                {'Data': [{'VarCharValue': col} for col in columns]},  # header
            ]
            for v in vins:
                rows_data.append({
                    'Data': [{'VarCharValue': x} for x in [
                        v, 'fulfilled', '2026-10-01T00:00:00Z',
                        '2026-10-05T23:59:59Z',
                        f'REQ-{v}', 'demo-rental-carshare', 'LOC-TEST-01',
                        '2026-09-25T00:00:00Z', 'daily', '5', 'EVT-0',
                    ]]
                })
            return {
                'ResultSet': {
                    'ResultSetMetadata': {
                        'ColumnInfo': [{'Label': c} for c in columns]
                    },
                    'Rows': rows_data,
                }
                # No NextToken → single page
            }
        return {}

    monkeypatch.setattr(botocore.client.BaseClient, '_make_api_call', _mock_make_api_call)

    src = src_cls(stage='staging', region='us-east-1')
    src.prefetch(          # call correction (review cycle 2 W1): by fleet, not locations
        fleet_id='demo-rental-carshare',
        start_date='2026-10-01',
        end_date='2026-10-05',
    )

    vins = ['VIN-A', 'VIN-B', 'VIN-C']
    days = ['2026-10-01', '2026-10-02', '2026-10-03', '2026-10-04', '2026-10-05']
    for vin in vins:
        for day in days:
            src.get_bookings_for_vin(vin, day, day)  # 15 calls; all from cache

    start_count = athena_call_counts.get('athena.StartQueryExecution', 0)
    assert start_count == 1, (
        f"AthenaBookingSource must issue exactly 1 StartQueryExecution for the "
        f"prefetch window (3 VINs × 5 days of get_bookings_for_vin); "
        f"got {start_count} — " + _TASK
    )



# ═══════════════════════════════════════════════════════════════════════════════
# Architect B2 defect tests (items 1–10)
# Each fails on the old behaviour and passes after the B3 fixes.
# ═══════════════════════════════════════════════════════════════════════════════

# ── Fix-1: plan_writes_for_vehicle trips must carry injector fields ────────────

def test_plan_trips_carry_injector_fields():
    """plan_writes_for_vehicle trips must come from the injector and carry its
    fields (startLocation, endLocation, routeGeometry, route, averageSpeed,
    attributes), not be bare dicts with only the backfill-computed keys.

    Defect: plan_writes_for_vehicle builds bare dicts; it must call the adapter
    instead of constructing trip items by hand.

    Mutant: strip startLocation from every trip → field assertion fails.
    """
    _require_mod()
    plan_fn = getattr(_mod, 'plan_writes_for_vehicle', None)
    assert plan_fn is not None, _TASK

    vehicle = {
        'vehicleId': 'MRDN0000000001001',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': _LOC_ID,
        'in_service_date': '2020-01-01',
        'assignedDriverId': 'DRV-B2-001',
    }
    result = plan_fn(vehicle=vehicle, run_date='2026-10-04', window_days=1,
                     library=_LIBRARY, locations=_LOCATIONS)
    trips = [r for r in result if r.get('kind') == 'trip']
    assert trips, "plan_writes_for_vehicle must return ≥1 trip — " + _TASK

    _INJECTOR_REQUIRED = ('startLocation', 'endLocation', 'routeGeometry',
                          'route', 'averageSpeed', 'attributes')
    for t in trips:
        missing = [f for f in _INJECTOR_REQUIRED if f not in t]
        assert not missing, (
            f"plan_writes_for_vehicle trip missing injector fields {missing!r}; "
            f"got keys={sorted(t.keys())!r} — trips must come from the injector "
            f"adapter, not be bare dicts — {_TASK}"
        )


# ── Fix-2: coverage untilDate must be exclusive (day after last covered day) ──

def test_coverage_until_date_is_exclusive():
    """The coverage item's untilDate must be the day AFTER the last covered day
    (exclusive), not the last covered day itself (inclusive).

    Defect: current code sets untilDate = planned_days[-1].isoformat().
    Fix: untilDate = (planned_days[-1] + timedelta(days=1)).isoformat().

    Mutant: set untilDate = last day (inclusive) → assertion fails because
    2026-10-04 ≠ 2026-10-03.
    """
    _require_mod()
    import datetime as _dt

    plan_fn = getattr(_mod, 'plan_writes_for_vehicle', None)
    assert plan_fn is not None, _TASK

    vehicle = {
        'vehicleId': 'MRDN0000000001002',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': _LOC_ID,
        'in_service_date': '2020-01-01',
        'assignedDriverId': 'DRV-B2-002',
    }
    # window_days=1 from 2026-10-04: only day is 2026-10-03 (Saturday, driving day)
    result = plan_fn(vehicle=vehicle, run_date='2026-10-04', window_days=1,
                     library=_LIBRARY, locations=_LOCATIONS)
    coverage = [r for r in result if r.get('kind') == 'coverage']
    assert coverage, "plan_writes_for_vehicle must include a coverage item — " + _TASK

    cov = coverage[0]
    until = cov.get('untilDate')
    from_date = cov.get('fromDate')
    assert until is not None, "coverage item must have untilDate — " + _TASK
    assert from_date is not None, "coverage item must have fromDate — " + _TASK

    # The only covered day is 2026-10-03 (Saturday); exclusive untilDate = 2026-10-04
    assert until == '2026-10-04', (
        f"coverage untilDate must be exclusive (day after last covered day); "
        f"last covered day is 2026-10-03, so untilDate must be '2026-10-04', "
        f"got {until!r} — {_TASK}"
    )
    assert from_date == '2026-10-03', (
        f"coverage fromDate must be the first covered day '2026-10-03', "
        f"got {from_date!r} — {_TASK}"
    )


# ── Fix-3: same writer + different writerVersion skips the day ─────────────────

def test_same_writer_different_version_skips_day():
    """A day holding a trip from the same writer (WRITER) at a different
    writerVersion must be skipped — deterministic IDs hash the version, so a
    second version would produce different ids that duplicate the existing rows.

    Defect: current code only checks writer != WRITER; it does not check
    writerVersion.

    Mutant: remove the writerVersion check → old-version trip not skipped →
    trips present on that day → assertion fails.
    """
    _require_mod()
    import datetime as _dt

    plan_fn = getattr(_mod, 'plan_writes_for_vehicle', None)
    assert plan_fn is not None, _TASK

    vehicle = {
        'vehicleId': 'MRDN0000000001003',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': _LOC_ID,
        'in_service_date': '2020-01-01',
        'assignedDriverId': 'DRV-B2-003',
    }

    # Oct 3 (Saturday) is the only driving day in window_days=1 from Oct 4
    day = _dt.date(2026, 10, 3)
    day_start_ms = int(
        _dt.datetime(day.year, day.month, day.day, 9, 0, 0,
                     tzinfo=_dt.timezone.utc).timestamp() * 1000
    )
    # Same writer name, but a different version (not WRITER_VERSION)
    old_version_trip = {
        'vehicleId': vehicle['vehicleId'],
        'startTime': day_start_ms,
        'writer': _mod.WRITER,
        'writerVersion': 'v0-old',  # different from WRITER_VERSION
    }

    result = plan_fn(
        vehicle=vehicle,
        run_date='2026-10-04',
        window_days=1,
        existing_trips=[old_version_trip],
        library=_LIBRARY,
        locations=_LOCATIONS,
    )
    trips = [r for r in result if r.get('kind') == 'trip']
    assert trips == [], (
        "A day with a trip from the same writer at a different writerVersion "
        "must be skipped (ids hash the version; a second version would duplicate) "
        f"— {_TASK}"
    )

    # Without the old-version trip the day is planned (anti-vacuity)
    result_clean = plan_fn(vehicle=vehicle, run_date='2026-10-04', window_days=1,
                           library=_LIBRARY, locations=_LOCATIONS)
    trips_clean = [r for r in result_clean if r.get('kind') == 'trip']
    assert trips_clean, "Without old-version trip, day must be planned (anti-vacuity) — " + _TASK


# ── Fix-4: trip startTime must fall within the UTC day it belongs to ──────────

def test_trip_start_within_utc_day():
    """Each trip's startTime (ms since epoch) must correspond to the UTC date
    that is the planned driving day.

    Defect: _slot_start_time places trips in local operating-hours window without
    clipping to UTC day; a late-night local slot can overflow into the next UTC day.

    Mutant: remove UTC-day clipping → a Pacific-timezone late slot produces a
    startTime in the next UTC day → assertion fails.
    """
    _require_mod()
    import datetime as _dt

    plan_fn = getattr(_mod, 'plan_writes_for_vehicle', None)
    assert plan_fn is not None, _TASK

    # demo-lastmile-delivery has operating_hours from duty cycle.
    # Use a window where we can check date correspondence.
    vehicle = {
        'vehicleId': 'MRDN0000000001004',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': _LOC_ID,
        'in_service_date': '2020-01-01',
        'assignedDriverId': 'DRV-B2-004',
    }
    # Oct 3 2026 (Saturday) is the planned day
    result = plan_fn(vehicle=vehicle, run_date='2026-10-04', window_days=1,
                     library=_LIBRARY, locations=_LOCATIONS)
    trips = [r for r in result if r.get('kind') == 'trip']
    assert trips, "Expected ≥1 trip — " + _TASK

    planned_day = _dt.date(2026, 10, 3)
    for t in trips:
        start_utc_date = _dt.datetime.fromtimestamp(
            t['startTime'] / 1000, tz=_dt.timezone.utc
        ).date()
        assert start_utc_date == planned_day, (
            f"trip startTime {t['startTime']} falls on UTC date {start_utc_date}, "
            f"expected planned driving day {planned_day} — trips must be clipped "
            f"to the UTC day they belong to — {_TASK}"
        )


# ── Fix-5: location's timeZone used over duty-cycle timezone ──────────────────

def test_location_timezone_used_over_duty_cycle_timezone():
    """When the locations dict provides a timeZone for the vehicle's locationId,
    plan_writes_for_vehicle must use it for slot placement rather than the
    duty-cycle timezone.

    Defect: plan_writes_for_vehicle reads fleet_duty.get('timezone', ...) and
    ignores the location row's timeZone field.

    Mutant: ignore locations dict entirely → trips are placed using the duty-cycle
    timezone → start times differ → assertion fails.
    """
    _require_mod()
    import datetime as _dt

    plan_fn = getattr(_mod, 'plan_writes_for_vehicle', None)
    assert plan_fn is not None, _TASK

    loc_id = 'LOC-TZ-TEST-01'
    # UTC: timeZone field is 'UTC' (offset 0)
    # America/Chicago (duty-cycle default) is UTC-5/UTC-6
    # If the location timezone is used, trips are at UTC operating hours;
    # if the duty-cycle is used, trips are shifted by the Chicago offset.
    locations_utc = {
        loc_id: {
            'locationId': loc_id,
            'timeZone': 'UTC',
            'metro': 'TestMetro',
            'latitude': 41.878,
            'longitude': -87.629,
        }
    }
    locations_chicago = {
        loc_id: {
            'locationId': loc_id,
            'timeZone': 'America/Chicago',
            'metro': 'TestMetro',
            'latitude': 41.878,
            'longitude': -87.629,
        }
    }
    # Minimal library for this test's custom location id
    tz_library = {
        'version': '1.0',
        'routes': {
            loc_id: {
                'fleet_id': 'demo-lastmile-delivery',
                'metro': 'TestMetro',
                'location_id': loc_id,
                'routes': [{
                    'points': [[-87.629, 41.878], [-87.619, 41.888], [-87.629, 41.878]],
                    'distance_miles': 5.0,
                    'duration_seconds': 1000.0,
                }],
            }
        },
    }

    vehicle = {
        'vehicleId': 'MRDN0000000001005',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': loc_id,
        'in_service_date': '2020-01-01',
        'assignedDriverId': 'DRV-B2-005',
    }

    result_utc = plan_fn(
        vehicle=vehicle, run_date='2026-10-04', window_days=1,
        locations=locations_utc, library=tz_library,
    )
    result_chi = plan_fn(
        vehicle=vehicle, run_date='2026-10-04', window_days=1,
        locations=locations_chicago, library=tz_library,
    )

    trips_utc = [r for r in result_utc if r.get('kind') == 'trip']
    trips_chi = [r for r in result_chi if r.get('kind') == 'trip']

    assert trips_utc, "Expected ≥1 trip with UTC timezone — " + _TASK
    assert trips_chi, "Expected ≥1 trip with Chicago timezone — " + _TASK

    # UTC vs Chicago: UTC trips have startTime smaller by the Chicago offset (~18000000 ms = 5h)
    # They must differ — if they're identical, the timezone was not used.
    start_utc = trips_utc[0]['startTime']
    start_chi = trips_chi[0]['startTime']
    assert start_utc != start_chi, (
        "Trips placed with UTC timezone must start at a different ms than trips "
        "placed with America/Chicago — the location's timeZone must be honoured — "
        + _TASK
    )


# ── Fix-6: route sampled per-trip (key includes ordinal, not per-day) ─────────

def test_route_key_includes_ordinal_per_trip():
    """plan_writes_for_vehicle must include the slot ordinal in the route-library
    sample key so that different trips on the same day get different routes when
    available.

    Defect: sample key is f"{vehicle_id}:{day_str}" (same for all slots).
    Fix: key is f"{vehicle_id}:{day_str}:{slot}".

    Mutant: use per-day key (no ordinal) → all trips on the same day get the same
    route → library.sample called with ordinal-free key → fails the key-format
    assertion below.
    """
    _require_mod()

    plan_fn = getattr(_mod, 'plan_writes_for_vehicle', None)
    assert plan_fn is not None, _TASK

    import sys as _sys
    _scripts_path = _SCRIPTS
    if _scripts_path not in _sys.path:
        _sys.path.insert(0, _scripts_path)
    from _lib import route_library as _rl

    loc_id = 'LOC-KEY-TEST-01'
    # Two routes for the location so ordinal matters
    library = {
        'version': '1.0',
        'routes': {
            loc_id: {
                'fleet_id': 'demo-lastmile-delivery',
                'metro': 'Chicago',
                'location_id': loc_id,
                'routes': [
                    {'points': [[-87.629, 41.878], [-87.619, 41.888], [-87.629, 41.878]],
                     'distance_miles': 5.0},
                    {'points': [[-87.639, 41.888], [-87.609, 41.898], [-87.639, 41.888]],
                     'distance_miles': 7.0},
                ],
            }
        },
    }

    # Capture every key passed to route_library.sample
    sample_keys: list = []
    _orig_sample = _rl.sample

    import unittest.mock as _mock
    with _mock.patch.object(_rl, 'sample', side_effect=lambda lib, loc, key: (
        sample_keys.append(key), _orig_sample(lib, loc, key)
    )[-1]):
        vehicle = {
            'vehicleId': 'MRDN0000000001006',
            'fleetId': 'demo-lastmile-delivery',
            'locationId': loc_id,
            'in_service_date': '2020-01-01',
            'assignedDriverId': 'DRV-B2-006',
        }
        result = plan_fn(
            vehicle=vehicle,
            run_date='2026-10-04',
            window_days=1,
            library=library,
            locations={loc_id: {'locationId': loc_id, 'timeZone': 'America/Chicago',
                                'metro': 'Chicago', 'latitude': 41.878,
                                'longitude': -87.629, 'name': 'Key Test'}},
        )

    trips = [r for r in result if r.get('kind') == 'trip']
    assert trips, "Expected ≥1 trip — " + _TASK
    assert sample_keys, "route_library.sample must be called — " + _TASK

    # Every key must contain a numeric ordinal suffix after the day
    import re as _re
    for key in sample_keys:
        assert _re.search(r':\d+$', key), (
            f"route sample key must end with ':<ordinal>' (per-trip), "
            f"got {key!r} — {_TASK}"
        )


# ── Fix-7: trip duration from route distance_miles, not miles_per_trip ────────

def test_trip_duration_from_route_distance_not_duty_cycle_miles():
    """When a route library is provided, the trip duration must be computed from
    the route's distance_miles, not the duty-cycle's miles_per_trip.

    Defect: duration_s = miles_per_trip / avg_speed_mph; should be
    route['distance_miles'] / avg_speed_mph when a route is available.

    Mutant: use miles_per_trip regardless of route → duration = 5 / 25 × 3600
    = 720 s, but route gives 20.0 / 25 × 3600 = 2880 s → assertion fails.
    """
    _require_mod()

    plan_fn = getattr(_mod, 'plan_writes_for_vehicle', None)
    assert plan_fn is not None, _TASK

    loc_id = 'LOC-DUR-TEST-01'
    # Route with distance_miles=20.0 — very different from the duty-cycle value
    library = {
        'version': '1.0',
        'routes': {
            loc_id: {
                'fleet_id': 'demo-lastmile-delivery',
                'metro': 'Chicago',
                'location_id': loc_id,
                'routes': [
                    {'points': [[-87.629, 41.878], [-87.619, 41.888], [-87.629, 41.878]],
                     'distance_miles': 20.0},
                ],
            }
        },
    }

    vehicle = {
        'vehicleId': 'MRDN0000000001007',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': loc_id,
        'in_service_date': '2020-01-01',
        'assignedDriverId': 'DRV-B2-007',
    }
    result = plan_fn(
        vehicle=vehicle,
        run_date='2026-10-04',
        window_days=1,
        library=library,
        locations={loc_id: {'locationId': loc_id, 'timeZone': 'America/Chicago',
                            'metro': 'Chicago', 'latitude': 41.878,
                            'longitude': -87.629, 'name': 'Dur Test'}},
    )
    trips = [r for r in result if r.get('kind') == 'trip']
    assert trips, "Expected ≥1 trip — " + _TASK

    # Load duty-cycle to get avg_speed_mph and verify miles_per_trip != 20
    duty = _mod.load_duty_cycle()
    fleet_duty = duty.get('demo-lastmile-delivery', {})
    avg_speed = float(fleet_duty.get('avg_speed_mph', 25))
    miles_per_trip = float(fleet_duty.get('miles_per_trip', 10))
    assert miles_per_trip != 20.0, (
        "Test precondition: miles_per_trip must differ from 20.0 "
        "(the route's distance) — " + _TASK
    )

    expected_duration_min = 20.0 / avg_speed * 60  # from route distance
    wrong_duration_min = miles_per_trip / avg_speed * 60  # from duty-cycle

    for t in trips:
        got = float(t.get('duration', 0))
        assert abs(got - expected_duration_min) < 1.0, (
            f"trip duration must be computed from route distance_miles=20.0, "
            f"expected ≈{expected_duration_min:.1f} min, got {got:.1f} min "
            f"(duty-cycle miles_per_trip={miles_per_trip} would give "
            f"{wrong_duration_min:.1f} min) — {_TASK}"
        )


# ── Fix-8: adapter coordinate order (lat, lon) not (lon, lat) ─────────────────

def test_adapter_start_location_latitude_matches_location_lat():
    """The adapter's _generate_realistic_coordinates must return (lat, lon) so
    that trip['startLocation']['latitude'] equals the location's latitude.

    Defect: current code returns (pts[0][0], pts[0][1]) = (lon, lat); library
    points are [lon, lat], so coords[0] is the longitude — but the injector's
    route-assembly sets startLocation.latitude = coords[0].

    Fix: return (pts[0][1], pts[0][0]) = (lat, lon).

    Mutant: restore the (lon, lat) return → startLocation.latitude gets the
    longitude value → assertion fails.
    """
    _require_mod()

    build_fn = getattr(_mod, 'build_trips_for_vehicle', None)
    assert build_fn is not None, _TASK

    # Route with known [lon, lat] point pairs
    # lon = -87.629, lat = 41.878
    lon, lat = -87.629, 41.878
    vehicle = {
        'vehicleId': 'MRDN0000000001008',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': _LOC_ID,
        'in_service_date': '2020-01-01',
        'assignedDriverId': 'DRV-B2-008',
    }

    # Inject a custom planned route via the adapter class
    adapter_cls = (
        getattr(_mod, '_BackfillAdapter', None)
        or getattr(_mod, 'BackfillAdapter', None)
    )
    assert adapter_cls is not None, "Need _BackfillAdapter — " + _TASK

    planned_route = {
        'points': [[lon, lat], [lon + 0.01, lat + 0.01], [lon, lat]],
        'distance_miles': 5.0,
        'duration_seconds': 1000.0,
    }

    # Build one trip using build_trips_for_vehicle with a booking for rental,
    # but use depot to avoid booking complexity
    trips = build_fn(
        vehicle=vehicle,
        fleet_type='depot',
        day_count=1,
        run_date='2026-10-04',
        library=_LIBRARY,
        locations=_LOCATIONS,
    )

    # Instead of going through build_trips, directly test the adapter method
    import sys as _sys
    _sim = _sys.path
    _SIM_PATH2 = _SCRIPTS + '/../../../services/simulation'
    import os as _os
    _sim_abs = _os.path.abspath(
        _os.path.join(_os.path.dirname(__file__), '..', '..', '..', 'services', 'simulation')
    )
    if _sim_abs not in _sys.path:
        _sys.path.insert(0, _sim_abs)
    try:
        import enhanced_historical_data_injector as _inj
    except ImportError:
        pytest.skip("injector not importable — skip coord test")

    adapter = adapter_cls(
        trip_patterns={
            'delivery': {
                'days': ['monday', 'tuesday', 'wednesday', 'thursday', 'friday', 'saturday'],
                'frequency': 4, 'peak_hours': [(7, 19)], 'duration_factor': 1.0,
            }
        },
        real_drivers=[],
        planned_route=planned_route,
    )
    coords_start, coords_end = adapter._generate_realistic_coordinates('Chicago', 'delivery')

    # coords_start must be (lat, lon) so coords_start[0] == lat
    assert abs(coords_start[0] - lat) < 1e-4, (
        f"_generate_realistic_coordinates must return (lat, lon); "
        f"coords_start[0] must equal latitude={lat}, got {coords_start[0]} "
        f"(that is the longitude={lon} — coordinates are swapped) — {_TASK}"
    )
    assert abs(coords_start[1] - lon) < 1e-4, (
        f"_generate_realistic_coordinates must return (lat, lon); "
        f"coords_start[1] must equal longitude={lon}, got {coords_start[1]} — "
        + _TASK
    )


# ── Fix-9: depot vehicle with no assigned driver is skipped ───────────────────

def test_depot_no_driver_skipped():
    """plan_writes_for_vehicle must return [] for a non-rental (depot) vehicle
    that has no assignedDriverId (absent key or None).

    Defect: current code only stores driver_id = None and continues, producing
    trips with no driverId rather than skipping the vehicle.

    Mutant: generate depot trips with no driver instead of skipping →
    non-empty result → assertion fails.
    """
    _require_mod()

    plan_fn = getattr(_mod, 'plan_writes_for_vehicle', None)
    assert plan_fn is not None, _TASK

    # No assignedDriverId key
    vehicle_no_key = {
        'vehicleId': 'MRDN0000000001009a',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': _LOC_ID,
        'in_service_date': '2020-01-01',
    }
    result_no_key = plan_fn(vehicle=vehicle_no_key, run_date='2026-10-04', window_days=1,
                            library=_LIBRARY, locations=_LOCATIONS)
    trips_no_key = [r for r in result_no_key if r.get('kind') == 'trip']
    assert trips_no_key == [], (
        "depot vehicle with no assignedDriverId key must produce no trips — " + _TASK
    )

    # assignedDriverId explicitly None
    vehicle_none = {
        'vehicleId': 'MRDN0000000001009b',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': _LOC_ID,
        'in_service_date': '2020-01-01',
        'assignedDriverId': None,
    }
    result_none = plan_fn(vehicle=vehicle_none, run_date='2026-10-04', window_days=1,
                          library=_LIBRARY, locations=_LOCATIONS)
    trips_none = [r for r in result_none if r.get('kind') == 'trip']
    assert trips_none == [], (
        "depot vehicle with assignedDriverId=None must produce no trips — " + _TASK
    )

    # With a driver, the same vehicle is planned (anti-vacuity)
    vehicle_with_driver = dict(vehicle_no_key, vehicleId='MRDN0000000001009c', assignedDriverId='DRV-B2-009')
    result_with = plan_fn(vehicle=vehicle_with_driver, run_date='2026-10-04', window_days=1,
                          library=_LIBRARY, locations=_LOCATIONS)
    trips_with = [r for r in result_with if r.get('kind') == 'trip']
    assert trips_with, "depot vehicle with a driver must be planned (anti-vacuity) — " + _TASK


# ── Fix-10: settledness is per day across fleet; pending with null vin counts ──

def test_settledness_null_vin_pending_makes_day_unsettled():
    """is_settled must return False when ANY booking on the day is pending,
    even if that booking's vin is None (fleet-wide pending, no VIN assigned yet).

    Defect: BookingSource.is_settled calls get_bookings_for_vin(vin, date, date)
    which filters by vin.  Pending rows have no VIN; a per-VIN check can never
    see them, so a day with only a null-VIN pending row is wrongly reported as
    settled (no bookings → False via the empty check), or as settled if a
    fulfilled row happens to match the VIN.

    Fix: is_settled must check all bookings on the date regardless of VIN.

    Mutant: restore per-VIN check → null-VIN pending invisible → is_settled
    returns True (or False for the wrong reason) → assertion fails.
    """
    _require_mod()

    src_cls = getattr(_mod, 'StaticBookingSource', None)
    assert src_cls is not None, _TASK

    vin = 'MRDN0000000001010'
    date = '2026-10-03'

    # Pending booking with vin=None — fleet-wide pending, no VIN assigned yet
    pending_no_vin = {
        'request_id': 'REQ-FIX10-001',
        'fleet_id': 'demo-rental-carshare',
        'outcome': 'pending',
        'vin': None,
        'start_at': '2026-10-03T10:00:00Z',
        'end_at': '2026-10-04T10:00:00Z',
    }
    # A fulfilled booking for the vehicle — without checking the null-VIN pending,
    # this would make the day look settled.
    fulfilled = {
        'request_id': 'REQ-FIX10-002',
        'fleet_id': 'demo-rental-carshare',
        'outcome': 'fulfilled',
        'vin': vin,
        'start_at': '2026-10-03T08:00:00Z',
        'end_at': '2026-10-04T08:00:00Z',
    }

    src = src_cls([pending_no_vin, fulfilled])

    settled = src.is_settled(vin, date)
    assert not settled, (
        "is_settled must return False because a null-VIN pending booking exists "
        "on the date — a per-VIN check cannot see it — " + _TASK
    )

    # Without the pending booking, the fulfilled booking makes the day settled
    src_ok = src_cls([fulfilled])
    assert src_ok.is_settled(vin, date), (
        "is_settled must return True when only a fulfilled booking exists "
        "(anti-vacuity) — " + _TASK
    )


# ── Fix-10b: AthenaBookingSource uses workgroup and results from naming ────────

def test_athena_booking_source_uses_naming_module_workgroup(monkeypatch):
    """AthenaBookingSource must derive workgroup and results output location from
    _fleet_intelligence_naming (workgroup_name, results_output_location), not
    invent names like 'adp-{stage}-analytics'.

    Defect: constructor defaults to f'adp-{stage}-analytics' (wrong project) and
    f'adp-{stage}-athena-results' (wrong bucket).

    Mutant: hardcode 'adp-{stage}-analytics' → workgroup != expected → assertion
    fails.
    """
    _require_mod()

    src_cls = getattr(_mod, 'AthenaBookingSource', None)
    assert src_cls is not None, _TASK

    import botocore.client
    calls: list = []

    def _mock_api(self, op, params):
        calls.append((self.meta.service_model.service_name, op, params))
        if op == 'StartQueryExecution':
            return {'QueryExecutionId': 'exec-naming-test'}
        if op == 'GetQueryExecution':
            return {'QueryExecution': {'Status': {'State': 'SUCCEEDED'}}}
        if op == 'GetQueryResults':
            return {'ResultSet': {
                'ResultSetMetadata': {'ColumnInfo': [{'Label': 'request_id'}]},
                'Rows': [],
            }}
        return {}

    monkeypatch.setattr(botocore.client.BaseClient, '_make_api_call', _mock_api)

    account = '123456789012'
    src = src_cls(stage='staging', account=account)
    src.prefetch(fleet_id='demo-rental-carshare',   # call correction (cycle 2 W1)
                 start_date='2026-10-01',
                 end_date='2026-10-01')

    # Find the StartQueryExecution call and check WorkGroup and OutputLocation
    start_calls = [(op, p) for _, op, p in calls if op == 'StartQueryExecution']
    assert start_calls, "Expected StartQueryExecution call — " + _TASK

    _, p = start_calls[0]
    wg = p.get('WorkGroup', '')
    out = p.get('ResultConfiguration', {}).get('OutputLocation', '')

    assert wg == 'cms-staging-analytics', (
        f"WorkGroup must be 'cms-staging-analytics' (from workgroup_name('staging')); "
        f"got {wg!r} — {_TASK}"
    )
    assert 'cms-staging-athena-results' in out, (
        f"OutputLocation must reference the CMS Athena results bucket "
        f"(from results_output_location); got {out!r} — {_TASK}"
    )



# ═══════════════════════════════════════════════════════════════════════════════
# New tests (task 5.2 build brief — "add tests for:")
# ═══════════════════════════════════════════════════════════════════════════════

# ── NA1: coverage actions put / extend (own interval ending at range start) /
#         exists (re-run) ──────────────────────────────────────────────────────

def test_coverage_actions_put_extend_exists():
    """_coverage_actions emits 'put' for a new range, 'extend' when one of this
    writer's own intervals ends at the range start, and 'exists' when the range
    falls entirely inside one of this writer's own intervals (re-run).
    """
    _require_mod()
    import datetime as _dt

    fn = getattr(_mod, '_coverage_actions', None)
    assert fn is not None, "_coverage_actions must be accessible — " + _TASK

    # ── 1. PUT: no existing intervals → action is 'put'
    ranges_put = [(_dt.date(2026, 10, 1), _dt.date(2026, 10, 3))]
    actions = fn(ranges_put, [], 'VID-PUT')
    assert len(actions) == 1, f"expected 1 action, got {actions}"
    assert actions[0]['action'] == 'put'
    assert actions[0]['fromDate'] == '2026-10-01'
    assert actions[0]['untilDate'] == '2026-10-04'  # exclusive

    # ── 2. EXTEND: own interval ends exactly where range starts
    own_ends_at_range = {
        'coverageKey': f'backfill#2026-09-29',
        'writer': _mod.WRITER,
        'writerVersion': _mod.WRITER_VERSION,
        'fromDate': '2026-09-29',
        'untilDate': '2026-10-01',  # exclusive end = range start
    }
    ranges_ext = [(_dt.date(2026, 10, 1), _dt.date(2026, 10, 3))]
    actions_ext = fn(ranges_ext, [own_ends_at_range], 'VID-EXT')
    assert len(actions_ext) == 1, f"expected 1 action, got {actions_ext}"
    assert actions_ext[0]['action'] == 'extend', (
        f"expected 'extend' when own interval ends at range start, got {actions_ext[0]['action']!r}"
    )
    assert actions_ext[0]['fromDate'] == '2026-09-29'
    assert actions_ext[0]['untilDate'] == '2026-10-04'  # extended past range end

    # ── 3. EXISTS (re-run): range entirely inside own interval
    own_wide = {
        'coverageKey': f'backfill#2026-09-25',
        'writer': _mod.WRITER,
        'writerVersion': _mod.WRITER_VERSION,
        'fromDate': '2026-09-25',
        'untilDate': '2026-10-10',  # covers the whole range
    }
    ranges_exists = [(_dt.date(2026, 10, 1), _dt.date(2026, 10, 3))]
    actions_ex = fn(ranges_exists, [own_wide], 'VID-EXISTS')
    assert any(a['action'] == 'exists' for a in actions_ex), (
        f"expected at least one 'exists' action when range is inside own interval; "
        f"got {[a['action'] for a in actions_ex]}"
    )


# ── NA2: a day inside a live interval is not covered or planned ───────────────

def test_day_inside_live_interval_not_planned():
    """A day inside a 'live' driving interval (not this writer's own backfill)
    must be excluded from covered days and produce no writes at all.
    """
    _require_mod()

    plan_fn = getattr(_mod, 'plan_writes_for_vehicle', None)
    assert plan_fn is not None, _TASK

    vehicle = {
        'vehicleId': 'MRDN-LIVE-INT-001',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': _LOC_ID,
        'in_service_date': '2020-01-01',
        'assignedDriverId': 'DRV-LIVE-001',
    }

    # 'live' source covers driving; Oct 3 (Saturday, driving day) is inside.
    live_interval = {
        'coverageKey': 'live#2026-10-03',
        'fromDate': '2026-10-03',
        'untilDate': '2026-10-05',
    }

    result = plan_fn(
        vehicle=vehicle,
        run_date='2026-10-04',
        window_days=1,
        library=_LIBRARY,
        locations=_LOCATIONS,
        existing_intervals=[live_interval],
    )
    assert result == [], (
        "All writes must be [] when the only driving day is inside a live interval — "
        + _TASK
    )

    # Anti-vacuity: without the interval, the day is planned
    result_clean = plan_fn(
        vehicle=vehicle, run_date='2026-10-04', window_days=1,
        library=_LIBRARY, locations=_LOCATIONS,
    )
    trips_clean = [r for r in result_clean if r.get('kind') == 'trip']
    assert trips_clean, (
        "Without the live interval, trips must be planned (anti-vacuity) — " + _TASK
    )


# ── NA3: every rental trip lies inside a fulfilled booking segment ─────────────

def test_rental_trips_inside_booking_segment():
    """Every trip generated for a rental vehicle must have its startTime within
    the UTC window of its fulfilled booking segment.
    """
    _require_mod()
    import datetime as _dt

    plan_fn = getattr(_mod, 'plan_writes_for_vehicle', None)
    assert plan_fn is not None, _TASK

    vin = 'MRDN-RENTAL-SEG-001'
    # Booking covers 10:00-18:00 UTC on Sep 30
    booking = {
        'request_id': 'REQ-SEG-001',
        'vin': vin,
        'location_id': _RENTAL_LOC_ID,   # fixture correction (W3): real rows carry it
        'outcome': 'fulfilled',
        'start_at': '2026-09-30T10:00:00Z',
        'end_at': '2026-09-30T18:00:00Z',
    }
    vehicle = {
        'vehicleId': vin,
        'fleetId': 'demo-rental-carshare',
        'locationId': _RENTAL_LOC_ID,
        'in_service_date': '2020-01-01',
    }
    src = _mod.StaticBookingSource([booking])
    result = plan_fn(
        vehicle=vehicle,
        run_date='2026-10-01',
        window_days=1,
        booking_source=src,
        library=_LIBRARY,
        locations=_LOCATIONS,
    )
    trips = [r for r in result if r.get('kind') == 'trip']
    assert trips, "Expected ≥1 rental trip — " + _TASK

    utc = _dt.timezone.utc
    b_start = _dt.datetime(2026, 9, 30, 10, 0, 0, tzinfo=utc)
    b_end = _dt.datetime(2026, 9, 30, 18, 0, 0, tzinfo=utc)
    for t in trips:
        start_dt = _dt.datetime.fromtimestamp(t['startTime'] / 1000, tz=utc)
        assert b_start <= start_dt < b_end, (
            f"rental trip startTime {start_dt.isoformat()} must lie inside "
            f"booking segment [{b_start.isoformat()}, {b_end.isoformat()}) — "
            + _TASK
        )


# ── NA4: RouteMismatch raised when sample() returns another location's route ──

def test_route_mismatch_raises_for_wrong_location():
    """plan_writes_for_vehicle must raise RouteMismatch when route_library.sample
    returns a route whose location_id or metro differs from the vehicle's location.
    """
    _require_mod()
    import sys as _sys

    RouteMismatch = getattr(_mod, 'RouteMismatch', None)
    assert RouteMismatch is not None, "RouteMismatch must be exposed — " + _TASK

    plan_fn = getattr(_mod, 'plan_writes_for_vehicle', None)
    assert plan_fn is not None, _TASK

    _scripts_path = _SCRIPTS
    if _scripts_path not in _sys.path:
        _sys.path.insert(0, _scripts_path)
    from _lib import route_library as _rl

    import unittest.mock as _mock

    vehicle = {
        'vehicleId': 'MRDN-MISMATCH-001',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': _LOC_ID,
        'in_service_date': '2020-01-01',
        'assignedDriverId': 'DRV-MM-001',
    }

    # sample() returns a route from a different location/metro
    wrong_route = {
        'location_id': 'LOC-DIFFERENT',
        'metro': 'Los Angeles',  # differs from Chicago
        'fleet_id': 'demo-lastmile-delivery',
        'points': [[-118.244, 34.052], [-118.234, 34.062], [-118.244, 34.052]],
        'distance_miles': 5.0,
    }

    with _mock.patch.object(_rl, 'sample', return_value=wrong_route):
        with pytest.raises(RouteMismatch):
            plan_fn(
                vehicle=vehicle,
                run_date='2026-10-04',
                window_days=1,
                library=_LIBRARY,
                locations=_LOCATIONS,
            )


# ── NA5: LA city vehicle in January and July — all 5 trips inside UTC day ─────

def test_la_city_vehicle_all_trips_inside_utc_day():
    """A demo-city-public vehicle in Los Angeles must produce exactly 5 trips
    (trips_per_day=5, operating_hours=[6,18]) ALL inside the UTC day in both
    January (UTC-8, so duty window clips to 14:00-24:00 UTC) and July
    (UTC-7, so 13:00-24:00 UTC).
    """
    _require_mod()
    import datetime as _dt

    plan_fn = getattr(_mod, 'plan_writes_for_vehicle', None)
    assert plan_fn is not None, _TASK

    vehicle = {
        'vehicleId': 'MRDN-LA-CITY-001',
        'fleetId': 'demo-city-public',
        'locationId': _LOC_LA_ID,
        'in_service_date': '2020-01-01',
        'assignedDriverId': 'DRV-LA-001',
    }

    utc = _dt.timezone.utc

    # Jan 15 2026 = Thursday (weekday 3) — driving day for city-public [0-4]
    # run_date Jan 16 → window = [Jan 15, Jan 16)
    result_jan = plan_fn(
        vehicle=vehicle,
        run_date='2026-01-16',
        window_days=1,
        library=_LIBRARY,
        locations=_LOCATIONS,
    )
    trips_jan = [r for r in result_jan if r.get('kind') == 'trip']
    assert len(trips_jan) == 5, (
        f"Expected exactly 5 trips for LA city vehicle in January, got {len(trips_jan)} — "
        + _TASK
    )
    day_jan = _dt.date(2026, 1, 15)
    for t in trips_jan:
        utc_date = _dt.datetime.fromtimestamp(t['startTime'] / 1000, tz=utc).date()
        assert utc_date == day_jan, (
            f"LA Jan trip startTime {t['startTime']} falls on {utc_date}, "
            f"expected UTC day {day_jan} — " + _TASK
        )

    # Jul 15 2026 = Wednesday (weekday 2) — driving day
    # run_date Jul 16 → window = [Jul 15, Jul 16)
    result_jul = plan_fn(
        vehicle=vehicle,
        run_date='2026-07-16',
        window_days=1,
        library=_LIBRARY,
        locations=_LOCATIONS,
    )
    trips_jul = [r for r in result_jul if r.get('kind') == 'trip']
    assert len(trips_jul) == 5, (
        f"Expected exactly 5 trips for LA city vehicle in July, got {len(trips_jul)} — "
        + _TASK
    )
    day_jul = _dt.date(2026, 7, 15)
    for t in trips_jul:
        utc_date = _dt.datetime.fromtimestamp(t['startTime'] / 1000, tz=utc).date()
        assert utc_date == day_jul, (
            f"LA Jul trip startTime {t['startTime']} falls on {utc_date}, "
            f"expected UTC day {day_jul} — " + _TASK
        )


# ── NA6: naive Athena timestamps ('2026-10-01 14:00:00.000') parse as UTC ─────

def test_parse_ts_naive_parses_as_utc():
    """_parse_ts must treat a naive (no-timezone) Athena timestamp as UTC.

    Athena returns 'YYYY-MM-DD HH:MM:SS[.fff]' with no zone indicator;
    ADP writes all timestamps in UTC, so the correct interpretation is UTC.
    """
    _require_mod()
    import datetime as _dt

    parse_ts = getattr(_mod, '_parse_ts', None)
    assert parse_ts is not None, "_parse_ts must be accessible — " + _TASK

    result = parse_ts('2026-10-01 14:00:00.000')
    assert result.year == 2026 and result.month == 10 and result.day == 1, (
        f"date part wrong: {result!r} — " + _TASK
    )
    assert result.hour == 14 and result.minute == 0 and result.second == 0, (
        f"time part wrong: {result!r} — " + _TASK
    )
    utc = _dt.timezone.utc
    assert result.tzinfo is not None, "_parse_ts must return an aware datetime — " + _TASK
    assert result.utcoffset() == _dt.timedelta(0), (
        f"naive Athena timestamp must be parsed as UTC (offset 0), "
        f"got offset={result.utcoffset()!r} — " + _TASK
    )


# ── NA7: no trip anywhere near (0, 0) ─────────────────────────────────────────

def test_no_trip_near_origin():
    """No trip generated by plan_writes_for_vehicle should have a start or end
    location anywhere near (0, 0) — the default fallback when the planned
    route's coordinate generation fails or uses the zero-point placeholder.
    """
    _require_mod()

    plan_fn = getattr(_mod, 'plan_writes_for_vehicle', None)
    assert plan_fn is not None, _TASK

    vehicle = {
        'vehicleId': 'MRDN-ORIGIN-CHECK-001',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': _LOC_ID,
        'in_service_date': '2020-01-01',
        'assignedDriverId': 'DRV-ORIGIN-001',
    }
    result = plan_fn(
        vehicle=vehicle,
        run_date='2026-10-04',
        window_days=1,
        library=_LIBRARY,
        locations=_LOCATIONS,
    )
    trips = [r for r in result if r.get('kind') == 'trip']
    assert trips, "Expected ≥1 trip for origin-check — " + _TASK

    for t in trips:
        start_loc = t.get('startLocation', {})
        lat = float(start_loc.get('latitude', 0))
        lon = float(start_loc.get('longitude', 0))
        assert not (abs(lat) < 1.0 and abs(lon) < 1.0), (
            f"trip startLocation is near (0,0): lat={lat}, lon={lon} — "
            "planned route's coordinate is the zero-point placeholder — " + _TASK
        )


# ── NA8: trip items carry Decimal (not float) for duration and distance ────────

def test_trip_items_carry_decimal_not_float():
    """The 'duration' and 'distance' fields on trip items must be
    decimal.Decimal, not float.  _retime_trip uses _dec() for both.
    """
    _require_mod()
    from decimal import Decimal

    plan_fn = getattr(_mod, 'plan_writes_for_vehicle', None)
    assert plan_fn is not None, _TASK

    vehicle = {
        'vehicleId': 'MRDN-DECIMAL-CHECK-001',
        'fleetId': 'demo-lastmile-delivery',
        'locationId': _LOC_ID,
        'in_service_date': '2020-01-01',
        'assignedDriverId': 'DRV-DEC-001',
    }
    result = plan_fn(
        vehicle=vehicle,
        run_date='2026-10-04',
        window_days=1,
        library=_LIBRARY,
        locations=_LOCATIONS,
    )
    trips = [r for r in result if r.get('kind') == 'trip']
    assert trips, "Expected ≥1 trip for Decimal check — " + _TASK

    for t in trips:
        dur = t.get('duration')
        dist = t.get('distance')
        assert isinstance(dur, Decimal), (
            f"trip 'duration' must be Decimal, got {type(dur).__name__}: {dur!r} — "
            + _TASK
        )
        assert isinstance(dist, Decimal), (
            f"trip 'distance' must be Decimal, got {type(dist).__name__}: {dist!r} — "
            + _TASK
        )
