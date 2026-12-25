"""The simulator picks a run's driver from the car's own fleet only.

Issue 2026-12-12-sim-driver-selection-all-fleets: with no pinned driver, every selection mode chose from an
unfiltered scan of the drivers table, so a fleet operator's run could put its car's trips and safety events on
another fleet's driver. The car's fleet comes from its stored vehicles row, never from --vehicle-config.

Run from the repo root::

    python3 -m pytest services/simulation/tests/test_sim_driver_selection_fleet.py -v
"""
import os
import sys
from unittest.mock import MagicMock

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.abspath(os.path.join(_SIM_DIR, '..', '..'))
for _p in (_SIM_DIR, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault('AWS_DEFAULT_REGION', 'us-west-2')

import realtime_telemetry_simulator as rts  # noqa: E402

FLEET_A, FLEET_B = 'fleet-a', 'fleet-b'
CAR_A = 'VEH-A-001'


def _driver(did, fleet, assigned=None, hire='2025-01-01'):
    d = {'driverId': did, 'fleetId': fleet, 'status': 'active', 'hireDate': hire}
    if assigned:
        d['assignedVehicleId'] = assigned
    return d


class _Tables:
    """drivers (paged scan) and vehicles (get_item) tables."""

    def __init__(self, drivers, vehicles, page=2):
        self.drivers = drivers
        self.vehicles = vehicles
        self.page = page
        self.scans = []
        self.gets = []

    def Table(self, name):  # noqa: N802 -- boto3 shape
        t = MagicMock()
        if name.endswith('-drivers'):
            def scan(**kw):
                self.scans.append(dict(kw))
                start = kw.get('ExclusiveStartKey', {}).get('i', 0)
                items = self.drivers[start:start + self.page]
                resp = {'Items': [d for d in items if d['status'] == 'active']}
                if start + self.page < len(self.drivers):
                    resp['LastEvaluatedKey'] = {'i': start + self.page}
                return resp
            t.scan.side_effect = scan
        else:
            def get_item(Key, **kw):
                self.gets.append(Key['vehicleId'])
                row = self.vehicles.get(Key['vehicleId'])
                return {'Item': dict(row)} if row is not None else {}
            t.get_item.side_effect = get_item
        return t


def _sim(tables, monkeypatch, mode='random', specific=None):
    sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
    sim.region = 'us-west-2'
    sim.dynamodb = tables
    sim.table_names = {'vehicles': 'cms-test-storage-vehicles'}
    sim.real_drivers = []
    sim.drivers_loaded = False
    sim.driver_selection_mode = mode
    sim.specific_driver_id = specific
    monkeypatch.setenv('DEPLOYMENT_STAGE', 'test')
    monkeypatch.setattr(rts.boto3, 'resource', lambda *a, **k: tables)
    return sim


# Fleet B drivers first, so a one-page or unfiltered read would see only them.
# DRV-B1 is assigned to the car and hired last: an unfiltered 'assigned' pick takes it.
DRIVERS = [_driver('DRV-B1', FLEET_B, assigned=CAR_A, hire='2027-01-01'), _driver('DRV-B2', FLEET_B),
           _driver('DRV-B3', FLEET_B), _driver('DRV-A1', FLEET_A),
           _driver('DRV-A2', FLEET_A, assigned=CAR_A, hire='2026-01-01')]


@pytest.mark.parametrize('mode', ['assigned', 'random', 'consistent', 'specific'])
def test_every_mode_picks_only_the_cars_fleet(mode, monkeypatch):
    tables = _Tables(DRIVERS, {CAR_A: {'vehicleId': CAR_A, 'fleetId': FLEET_A}})
    sim = _sim(tables, monkeypatch, mode=mode, specific='DRV-B2' if mode == 'specific' else None)
    picks = {sim._pick_driver_for_vehicle({'vehicleId': CAR_A}) for _ in range(40)}
    assert picks <= {'DRV-A1', 'DRV-A2'}, picks
    assert len(tables.scans) == 3  # every page of the drivers table was read
    if mode == 'assigned':
        assert picks == {'DRV-A2'}  # the fleet's assigned driver, not fleet B's DRV-B1


def test_fleet_with_no_driver_drives_with_none(monkeypatch):
    tables = _Tables(DRIVERS[:3], {CAR_A: {'vehicleId': CAR_A, 'fleetId': FLEET_A}})
    sim = _sim(tables, monkeypatch, mode='random')
    assert sim._pick_driver_for_vehicle({'vehicleId': CAR_A}) is None


@pytest.mark.parametrize('row', [None, {'vehicleId': CAR_A}, {'vehicleId': CAR_A, 'fleetId': ''}])
def test_car_with_no_fleet_drives_with_none(row, monkeypatch):
    # A fleet-less active driver must not match a fleet-less car (security review p386 c1).
    fleetless = {'driverId': 'DRV-NOFLEET', 'status': 'active', 'hireDate': '2025-01-01'}
    tables = _Tables(DRIVERS + [fleetless, dict(fleetless, driverId='DRV-EMPTY', fleetId='')],
                     {CAR_A: row} if row is not None else {})
    sim = _sim(tables, monkeypatch, mode='random')
    assert sim._pick_driver_for_vehicle({'vehicleId': CAR_A}) is None


def test_fleet_in_vehicle_config_is_not_trusted(monkeypatch):
    tables = _Tables(DRIVERS, {CAR_A: {'vehicleId': CAR_A, 'fleetId': FLEET_A}})
    sim = _sim(tables, monkeypatch, mode='random')
    picks = {sim._pick_driver_for_vehicle({'vehicleId': CAR_A, 'fleetId': FLEET_B}) for _ in range(30)}
    assert picks <= {'DRV-A1', 'DRV-A2'}, picks
    assert tables.gets == [CAR_A]  # one row read, then cached


def test_specific_driver_in_fleet_is_used(monkeypatch):
    tables = _Tables(DRIVERS, {CAR_A: {'vehicleId': CAR_A, 'fleetId': FLEET_A}})
    sim = _sim(tables, monkeypatch, mode='specific', specific='DRV-A1')
    assert sim._pick_driver_for_vehicle({'vehicleId': CAR_A}) == 'DRV-A1'


def test_fleet_lookup_failure_drives_with_none(monkeypatch):
    tables = _Tables(DRIVERS, {})
    real_table = tables.Table

    def table(name):
        t = real_table(name)
        if not name.endswith('-drivers'):
            t.get_item.side_effect = RuntimeError('AccessDenied')
        return t
    tables.Table = table
    sim = _sim(tables, monkeypatch, mode='random')
    assert sim._pick_driver_for_vehicle({'vehicleId': CAR_A}) is None
    # A failed read is not cached: once the read works, the car gets a fleet driver.
    tables.Table = real_table
    tables.vehicles[CAR_A] = {'vehicleId': CAR_A, 'fleetId': FLEET_A}
    assert sim._pick_driver_for_vehicle({'vehicleId': CAR_A}) in {'DRV-A1', 'DRV-A2'}


def test_consistent_mode_is_stable_across_processes(monkeypatch):
    import zlib
    tables = _Tables(DRIVERS, {CAR_A: {'vehicleId': CAR_A, 'fleetId': FLEET_A}})
    sim = _sim(tables, monkeypatch, mode='consistent')
    fleet = ['DRV-A1', 'DRV-A2']
    assert sim._pick_driver_for_vehicle({'vehicleId': CAR_A}) == fleet[zlib.crc32(CAR_A.encode()) % 2]
