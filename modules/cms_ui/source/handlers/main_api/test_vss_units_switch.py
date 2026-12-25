# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""VSS 6.1 switch time (spec 2026-12-07-vss-6-1-signal-alignment D11, 3D.4b W4).

A stored value of a converted signal written before ``VSS_UNITS_SWITCH_MS`` is old units
(miles, PSI, ...) and main_api converts it to VSS 6.1 units at read, before any other
logic. Written at or after the switch: untouched. Env absent: every value is VSS (the
behaviour before this rule). Env set but not a positive integer: every value is old.

Stores and the time compared (vehicle_values.py § "VSS 6.1 switch time"):
  Redis signal  -> ``vehicle:{id}:timestamps`` (Flink write time; FWE path: car sample time)
  LKS item      -> no time: the ``vssUnits`` = ``"6.1"`` marker the release's ingest sets on every
                   item it stores (review g3d4b cycle 2 W1: the LKS stack deploys before the
                   switch is recorded). Marked: VSS. Unmarked: old units when a switch is set.
  telemetry row -> ``timestamp`` (IoT arrival, the range key)

Mutants (coder, 2026-12-11), each run and caught, then edited back:
  M1 ``ts < switch_ms`` -> ``ts <= switch_ms``       -> test_sample_at_switch_is_vss FAILS
  M2 LKS rule removed (the _to_vss call in the D9 merge) -> TestLksMerge pre-switch tests FAIL
  M4 (3D.4b-3 B) LKS merge back to ``receivedAt`` (marker ignored, ``_to_vss(.., _lks_rcv_ms, ..)``)
     -> test_marked_pre_switch_* and test_unmarked_post_switch_converted FAIL
  M5 (3D.4b-3 B) marker any-truthy (``bool(marker)``) -> test_other_marker_values_are_unmarked FAILS
  M6 (3D.4b-3 B) marker compared as ``str(marker).strip()`` -> test_other_marker_values_are_unmarked FAILS
  M3 env absent treated as old (``return None`` -> ``return SWITCH_UNPARSEABLE``)
                                                     -> TestSwitchEnv.test_absent / TestRedis env-absent FAIL
"""
from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import redirect_stdout
from decimal import Decimal
from unittest.mock import MagicMock, patch

import index  # first, as test_vehicle_detail_latest_fallback does: the row path imports boto3.dynamodb
import vehicle_values as vv
from test_vehicle_detail_snapshot import _SnapshotSetupMixin

_HERE = os.path.dirname(os.path.abspath(__file__))
_VSS_DIR = os.path.join(_HERE, '..', '..', '..', '..', '..', 'deployment', 'config', 'vss')

_SWITCH = 1_800_000_000_000
_BEFORE = _SWITCH - 60_000
_AFTER = _SWITCH + 60_000
_ENV = vv.VSS_UNITS_SWITCH_ENV

_ODO_MI = 25100.0
_PSI = 32.0


def _json(name):
    with open(os.path.join(_VSS_DIR, name)) as fh:
        return json.load(fh)


def _kpa(psi):
    return psi * _json('conversions-6.1.json')['196']['factor']


# ---------------------------------------------------------------------------
# Tables pinned to the config files
# ---------------------------------------------------------------------------

class TestTablesMatchConfig(unittest.TestCase):

    def test_linear_table_is_conversions_json(self):
        conv = _json('conversions-6.1.json')
        self.assertEqual(set(vv._VSS_LINEAR), {int(k) for k in conv})
        for sid, row in conv.items():
            self.assertEqual(vv._VSS_LINEAR[int(sid)], (row['factor'], row['offset']), sid)

    def test_value_maps_are_value_maps_json(self):
        maps = {k: v for k, v in _json('value-maps-6.1.json').items() if k != 'about'}
        self.assertEqual(set(vv._VSS_VALUE_MAPS), {int(k) for k in maps})
        for sid, row in maps.items():
            self.assertEqual(row['kind'], 'map')
            self.assertEqual(vv._VSS_VALUE_MAPS[int(sid)], row['map'], sid)

    def test_retired_ids_are_every_retired_id_of_a_table_canonical(self):
        retired = _json('retired-ids-6.1.json')['retired']
        tables = set(vv._VSS_LINEAR) | set(vv._VSS_VALUE_MAPS)
        want = {int(r): int(c) for r, c in retired.items() if int(c) in tables}
        self.assertEqual(vv._RETIRED_TO_CANONICAL, want)

    def test_row_fields_name_their_ids(self):
        seed_path = os.path.join(_HERE, '..', '..', '..', '..', '..', 'deployment', 'scripts',
                                 'signal_catalog_seed.json')
        with open(seed_path) as fh:
            seed = json.load(fh)
        known: dict[str, set] = {}
        for row in seed:
            sid = vv._RETIRED_TO_CANONICAL.get(int(row['signal_id']), int(row['signal_id']))
            known.setdefault(row.get('json_field'), set()).add(sid)
        for fx in ('live_signals_fwe_MRDAZ01S0RC01ACSX.json', 'live_signals_mqtt_MRDAZ01S0RC0170H0.json'):
            with open(os.path.join(_HERE, 'tests', fx)) as fh:
                for s in json.load(fh)['liveSignals']:
                    sid = vv._RETIRED_TO_CANONICAL.get(s['signalId'], s['signalId'])
                    known.setdefault(s['name'], set()).add(sid)
        known.setdefault('odo', set()).add(243)  # the odometer alias vehicle_values reads
        for field, sid in vv._ROW_FIELD_TO_ID.items():
            self.assertEqual(known.get(field), {sid}, field)
        # every catalog name of a table ID is covered
        tables = set(vv._VSS_LINEAR) | set(vv._VSS_VALUE_MAPS)
        missing = {n for n, ids in known.items() if n and ids & tables and n not in vv._ROW_FIELD_TO_ID}
        self.assertEqual(missing, set())


# ---------------------------------------------------------------------------
# VSS_UNITS_SWITCH_MS parsing
# ---------------------------------------------------------------------------

class TestSwitchEnv(unittest.TestCase):

    def setUp(self):
        vv._switch_env_error_logged = False

    def test_absent_is_none(self):
        self.assertIsNone(vv.units_switch_ms({}))
        self.assertIsNone(vv.units_switch_ms({_ENV: '  '}))

    def test_positive_integer(self):
        self.assertEqual(vv.units_switch_ms({_ENV: f' {_SWITCH} '}), _SWITCH)

    def test_bad_values_are_old_units_and_log_once(self):
        buf = io.StringIO()
        with redirect_stdout(buf):
            for bad in ('abc', '0', '-5', '1.8e12', f'{_SWITCH}.0', '+12'):
                self.assertEqual(vv.units_switch_ms({_ENV: bad}), vv.SWITCH_UNPARSEABLE, bad)
        self.assertEqual(buf.getvalue().count('ERROR'), 1, buf.getvalue())

    def test_reads_os_environ(self):
        with patch.dict(os.environ, {_ENV: str(_SWITCH)}):
            self.assertEqual(vv.units_switch_ms(), _SWITCH)


# ---------------------------------------------------------------------------
# to_vss_units
# ---------------------------------------------------------------------------

class TestToVssUnits(unittest.TestCase):

    def test_pre_switch_odometer_miles_to_metres(self):
        out = vv.to_vss_units(243, str(_ODO_MI), _BEFORE, _SWITCH)
        self.assertIsInstance(out, str)
        self.assertAlmostEqual(vv.live_odometer_miles(out), _ODO_MI, places=6)

    def test_pre_switch_tire_psi_to_kpa(self):
        self.assertAlmostEqual(vv.to_vss_units(196, _PSI, _BEFORE, _SWITCH), _kpa(_PSI), places=9)
        self.assertAlmostEqual(_kpa(_PSI) / _PSI, 6.894757, places=6)

    def test_post_switch_untouched(self):
        self.assertEqual(vv.to_vss_units(196, '220.6', _AFTER, _SWITCH), '220.6')

    def test_sample_at_switch_is_vss(self):
        self.assertEqual(vv.to_vss_units(196, '220.6', _SWITCH, _SWITCH), '220.6')
        self.assertNotEqual(vv.to_vss_units(196, '32.0', _SWITCH - 1, _SWITCH), '32.0')

    def test_no_time_is_old_when_switch_set(self):
        for t in (None, 0, '0', '', 'garbage'):
            self.assertAlmostEqual(float(vv.to_vss_units(196, '32.0', t, _SWITCH)), _kpa(_PSI), places=9)

    def test_no_switch_untouched(self):
        self.assertEqual(vv.to_vss_units(196, '32.0', _BEFORE, None), '32.0')
        self.assertEqual(vv.to_vss_units(196, '32.0', None, None), '32.0')

    def test_unparseable_switch_converts_every_time(self):
        self.assertAlmostEqual(float(vv.to_vss_units(196, '32.0', _AFTER, vv.SWITCH_UNPARSEABLE)),
                               _kpa(_PSI), places=9)

    def test_fahrenheit_offset(self):
        self.assertAlmostEqual(vv.to_vss_units(257, 212.0, _BEFORE, _SWITCH), 100.0, places=9)

    def test_retired_id_uses_canonical(self):
        self.assertAlmostEqual(float(vv.to_vss_units('67', '32.0', _BEFORE, _SWITCH)), _kpa(_PSI), places=9)

    def test_value_maps(self):
        self.assertEqual(vv.to_vss_units(189, '2', _BEFORE, _SWITCH), '67')
        self.assertEqual(vv.to_vss_units(189, 2.0, _BEFORE, _SWITCH), 67)
        self.assertEqual(vv.to_vss_units(140, '1', _BEFORE, _SWITCH), 'AUTO')
        self.assertEqual(vv.to_vss_units(25, '3', _BEFORE, _SWITCH), '100')  # retired -> 189
        self.assertEqual(vv.to_vss_units(189, '9', _BEFORE, _SWITCH), '9')   # not in map
        self.assertEqual(vv.to_vss_units(189, '2', _AFTER, _SWITCH), '2')

    def test_other_values_unchanged(self):
        self.assertEqual(vv.to_vss_units(57, '192.3', _BEFORE, _SWITCH), '192.3')   # no table entry
        self.assertEqual(vv.to_vss_units(196, 'n/a', _BEFORE, _SWITCH), 'n/a')
        self.assertEqual(vv.to_vss_units(196, 'nan', _BEFORE, _SWITCH), 'nan')
        self.assertIsNone(vv.to_vss_units(196, None, _BEFORE, _SWITCH))
        self.assertIs(vv.to_vss_units(196, True, _BEFORE, _SWITCH), True)
        self.assertEqual(vv.to_vss_units('x', '1', _BEFORE, _SWITCH), '1')


# ---------------------------------------------------------------------------
# Redis signals and LKS items through _build_live_vehicle_state
# ---------------------------------------------------------------------------

_CATALOG = {
    '196': {'name': 'tire_pressure_fl', 'vssPath': '', 'unit': 'kPa', 'dataType': 'float'},
    '243': {'name': 'odometer', 'vssPath': '', 'unit': 'm', 'dataType': 'float'},
}


def _lks(sid, value, received_at, car_time=None, marker=None):
    item = {'name': str(sid), 'value': Decimal(str(value)),
            'carTimeMs': Decimal(str(car_time if car_time is not None else received_at - 500)),
            'receivedAt': Decimal(str(received_at))}
    if marker is not None:
        item['vssUnits'] = marker
    return item


class _LiveBase(unittest.TestCase):

    def _state(self, redis_signals, redis_ts, lks=None, env=None):
        rc = MagicMock()
        meta = {'lastConnectedAt': str(_AFTER + 1000), 'lastSeenAt': str(_AFTER + 1000),
                'connectionStatus': 'connected'}
        rc.hgetall.side_effect = lambda key: (
            redis_signals if ':signals' in key else redis_ts if ':timestamps' in key
            else meta if ':meta' in key else {})
        environ = {'LKS_VEHICLE_STATE_TABLE_NAME': 'lks-t'}
        environ.update(env or {})
        clear = _ENV not in environ
        with patch.dict(os.environ, environ):
            if clear:
                os.environ.pop(_ENV, None)
            with patch.object(index, 'dynamodb', MagicMock()), \
                    patch.object(index, '_get_signal_catalog', return_value=_CATALOG), \
                    patch.object(index.last_known_state, 'query_lks_signal_items',
                                 return_value=lks or {}):
                return index._build_live_vehicle_state('VEH-X', rc, vin='VIN-X')

    @staticmethod
    def _sigs(state):
        return {s['signalId']: s for s in state['liveSignals']}


class TestRedisSignals(_LiveBase):

    def test_pre_switch_values_converted(self):
        st = self._state({'196': str(_PSI), '243': str(_ODO_MI)},
                         {'196': str(_BEFORE), '243': str(_BEFORE)}, env={_ENV: str(_SWITCH)})
        self.assertAlmostEqual(float(self._sigs(st)[196]['value']), _kpa(_PSI), places=9)
        self.assertAlmostEqual(st['odometer'], _ODO_MI, places=6)   # metres-derived miles, unchanged
        lt = vv.build_latest_telemetry(st)
        self.assertAlmostEqual(lt['tire_pressure_fl'], _kpa(_PSI), places=9)

    def test_post_switch_values_untouched(self):
        kpa, metres = str(_kpa(_PSI)), str(_ODO_MI * vv.METRES_PER_MILE)
        st = self._state({'196': kpa, '243': metres}, {'196': str(_AFTER), '243': str(_AFTER)},
                         env={_ENV: str(_SWITCH)})
        self.assertEqual(self._sigs(st)[196]['value'], kpa)
        self.assertAlmostEqual(st['odometer'], _ODO_MI, places=6)

    def test_sample_at_switch_is_vss(self):
        st = self._state({'196': '220.6'}, {'196': str(_SWITCH)}, env={_ENV: str(_SWITCH)})
        self.assertEqual(self._sigs(st)[196]['value'], '220.6')

    def test_missing_timestamp_is_old(self):
        st = self._state({'196': str(_PSI)}, {}, env={_ENV: str(_SWITCH)})
        self.assertAlmostEqual(float(self._sigs(st)[196]['value']), _kpa(_PSI), places=9)

    def test_env_absent_is_todays_behaviour(self):
        st = self._state({'196': str(_PSI), '243': str(_ODO_MI)},
                         {'196': str(_BEFORE), '243': str(_BEFORE)})
        self.assertEqual(self._sigs(st)[196]['value'], str(_PSI))
        self.assertAlmostEqual(st['odometer'], _ODO_MI / vv.METRES_PER_MILE, places=9)

    def test_bad_env_is_old_units(self):
        vv._switch_env_error_logged = False
        with redirect_stdout(io.StringIO()):
            st = self._state({'196': '220.6'}, {'196': str(_AFTER)}, env={_ENV: 'soon'})
        self.assertAlmostEqual(float(self._sigs(st)[196]['value']), 220.6 * _kpa(1.0), places=9)


class TestLksMerge(_LiveBase):
    """LKS items are judged by the ``vssUnits`` marker, not by time (review g3d4b cycle 2 W1)."""

    _SW = {_ENV: str(_SWITCH)}

    # -- unmarked: stored by an old ingest, old units --------------------------------------
    def test_unmarked_pre_switch_extra_converted(self):
        st = self._state({}, {}, lks={196: _lks(196, _PSI, _BEFORE)}, env=self._SW)
        self.assertAlmostEqual(float(self._sigs(st)[196]['value']), _kpa(_PSI), places=9)

    def test_unmarked_pre_switch_winning_over_redis_converted(self):
        # Redis 243 (VSS) older by car time than an LKS item stored before the switch
        st = self._state({'243': str(1.0)}, {'243': str(_BEFORE - 10_000)},
                         lks={243: _lks(243, _ODO_MI, _BEFORE, car_time=_BEFORE - 1000)},
                         env=self._SW)
        self.assertEqual(self._sigs(st)[243]['source'], 'last-known-state')
        self.assertAlmostEqual(st['odometer'], _ODO_MI, places=6)

    def test_unmarked_post_switch_converted(self):
        # Stored after the switch by an LKS ingest still on the old release: old units.
        st = self._state({}, {}, lks={196: _lks(196, _PSI, _AFTER), 243: _lks(243, _ODO_MI, _AFTER)},
                         env=self._SW)
        self.assertAlmostEqual(float(self._sigs(st)[196]['value']), _kpa(_PSI), places=9)
        self.assertAlmostEqual(st['odometer'], _ODO_MI, places=6)

    # -- marked: stored by the release's ingest, VSS ---------------------------------------
    def test_marked_pre_switch_extra_untouched(self):
        # The cycle 2 case: stored by the release between the LKS deploy and the recorded switch.
        kpa, metres = _kpa(_PSI), _ODO_MI * vv.METRES_PER_MILE
        st = self._state({}, {}, lks={196: _lks(196, kpa, _BEFORE, marker='6.1'),
                                      243: _lks(243, metres, _BEFORE, marker='6.1')}, env=self._SW)
        self.assertAlmostEqual(float(self._sigs(st)[196]['value']), kpa, places=6)
        self.assertAlmostEqual(st['odometer'], _ODO_MI, places=6)   # not x1609
        lt = vv.build_latest_telemetry(st)
        self.assertAlmostEqual(lt['tire_pressure_fl'], kpa, places=6)   # not x6.9

    def test_marked_pre_switch_winning_over_redis_untouched(self):
        metres = _ODO_MI * vv.METRES_PER_MILE
        st = self._state({'243': str(1.0)}, {'243': str(_SWITCH + 1)},
                         lks={243: _lks(243, metres, _BEFORE, car_time=_SWITCH + 5000, marker='6.1')},
                         env=self._SW)
        self.assertEqual(self._sigs(st)[243]['source'], 'last-known-state')
        self.assertAlmostEqual(st['odometer'], _ODO_MI, places=6)

    def test_marked_post_switch_untouched(self):
        st = self._state({}, {}, lks={196: _lks(196, 220.6, _AFTER, car_time=_BEFORE, marker='6.1')},
                         env=self._SW)
        self.assertAlmostEqual(float(self._sigs(st)[196]['value']), 220.6, places=9)

    # -- env absent / unparseable -----------------------------------------------------------
    def test_env_absent_untouched_marked_or_not(self):
        st = self._state({}, {}, lks={196: _lks(196, _PSI, _BEFORE),
                                      243: _lks(243, 1234.0, _BEFORE, marker='6.1')})
        self.assertAlmostEqual(float(self._sigs(st)[196]['value']), _PSI, places=9)
        self.assertAlmostEqual(float(self._sigs(st)[243]['value']), 1234.0, places=9)

    def test_unparseable_env_old_unless_marked(self):
        vv._switch_env_error_logged = False
        with redirect_stdout(io.StringIO()):
            st = self._state({}, {}, lks={196: _lks(196, _PSI, _AFTER),
                                          199: _lks(199, 220.6, _AFTER, marker='6.1')},
                             env={_ENV: 'soon'})
        self.assertAlmostEqual(float(self._sigs(st)[196]['value']), _kpa(_PSI), places=9)
        self.assertAlmostEqual(float(self._sigs(st)[199]['value']), 220.6, places=9)

    # -- the marker must equal the String "6.1" ---------------------------------------------
    def test_other_marker_values_are_unmarked(self):
        for marker in ('6.0', '6.1 ', ' 6.1', '6.10', '', 'true', True, 1, Decimal('6.1')):
            with self.subTest(marker=marker):
                st = self._state({}, {}, lks={196: _lks(196, _PSI, _BEFORE, marker=marker)}, env=self._SW)
                self.assertAlmostEqual(float(self._sigs(st)[196]['value']), _kpa(_PSI), places=9)

    def test_lks_item_is_vss(self):
        from last_known_state import lks_item_is_vss
        self.assertTrue(lks_item_is_vss({'vssUnits': '6.1'}))
        for item in ({}, {'vssUnits': None}, {'vssUnits': Decimal('6.1')}, {'vssUnits': '6.1 '}, None, 'x'):
            with self.subTest(item=item):
                self.assertFalse(lks_item_is_vss(item))


# ---------------------------------------------------------------------------
# GET /vehicles/{id}/last-known-state (review g3d4b cycle 3 S1)
# ---------------------------------------------------------------------------

class TestLksRoute(unittest.TestCase):
    """The route's signals carry the catalog's 6.1 unit, so unmarked (old-unit) values are converted.

    Mutants (coder, 3D.4b-4 B), each run and caught, then edited back:
      M7 marker check dropped (always convert) -> test_marked_untouched FAILS
      M8 conversion dropped (value raw)         -> test_unmarked_converted / test_retired_* FAIL
    """

    _ODO_M = _ODO_MI * 1609.344  # conversions-6.1.json 243: miles -> m, factor 1609.344

    def _route_value(self, sid, value, env, marker=None, received_at=_BEFORE):
        import last_known_state
        item = _lks(sid, value, received_at, marker=marker)
        item['sk'] = f'SIGNAL#{sid}'
        with patch.dict(os.environ, env, clear=False):
            if not env:
                os.environ.pop(_ENV, None)
            out = last_known_state._parse_items([item], signal_catalog=_CATALOG)
        (sig,) = out['signals']
        self.assertEqual(sig['signalId'], sid)
        return sig['value']

    def test_unmarked_converted(self):
        v = self._route_value(243, _ODO_MI, {_ENV: str(_SWITCH)})
        self.assertIsInstance(v, float)
        self.assertAlmostEqual(v, 40394534.4, places=6)
        self.assertAlmostEqual(v, self._ODO_M, places=6)

    def test_marked_untouched(self):
        v = self._route_value(243, _ODO_MI, {_ENV: str(_SWITCH)}, marker='6.1')
        self.assertEqual(v, 25100)

    def test_unmarked_no_switch_untouched(self):
        v = self._route_value(243, _ODO_MI, {})
        self.assertEqual(v, 25100)

    def test_unmarked_no_conversion_untouched(self):
        v = self._route_value(57, 192.3, {_ENV: str(_SWITCH)})
        self.assertEqual(v, 192.3)

    def test_unmarked_received_after_switch_converted(self):
        # Review g3d4b cycle 4 S2: the marker decides, not time. An unmarked item written after the switch (a retired
        # wire ID under an old snapshot with remap off) is old units. Mutant B3 (receivedAt passed as written_ms)
        # leaves it raw -> caught here.
        v = self._route_value(243, _ODO_MI, {_ENV: str(_SWITCH)}, received_at=_AFTER)
        self.assertAlmostEqual(v, self._ODO_M, places=6)

    def test_retired_wire_id_converted_by_canonical(self):
        # retired-ids-6.1.json: 61 -> 243 (odometer)
        self.assertEqual(vv._RETIRED_TO_CANONICAL[61], 243)
        v = self._route_value(61, _ODO_MI, {_ENV: str(_SWITCH)})
        self.assertAlmostEqual(v, self._ODO_M, places=6)


# ---------------------------------------------------------------------------
# Telemetry-table row fallback (vehicle detail route, no Redis)
# ---------------------------------------------------------------------------

class _RowBase(unittest.TestCase, _SnapshotSetupMixin):
    row: dict = {}
    env: dict = {_ENV: str(_SWITCH)}

    def setUp(self):
        _SnapshotSetupMixin.setUp(self)
        self.mock_tele = MagicMock()
        self.mock_tele.query.return_value = {'Items': [dict(self.row)]}
        inner = self.mock_dynamodb.Table.side_effect
        self.mock_dynamodb.Table.side_effect = (
            lambda n: self.mock_tele if n and 'telemetry' in n.lower() else inner(n))
        self._sw = patch.dict(os.environ, self.env)
        self._sw.start()

    def tearDown(self):
        self._sw.stop()
        _SnapshotSetupMixin.tearDown(self)

    def _body(self):
        return self._call()


class TestRowPreSwitch(_RowBase):
    row = {'vehicleId': 'x', 'timestamp': Decimal(str(_BEFORE)),
           'odometer': Decimal(str(_ODO_MI)), 'tire_pressure_fl': Decimal(str(_PSI))}

    def test_row_converted(self):
        body = self._body()
        lt = body['latestTelemetry']
        self.assertAlmostEqual(lt['tire_pressure_fl'], _kpa(_PSI), places=9)
        self.assertAlmostEqual(lt['odometer'], _ODO_MI * vv.METRES_PER_MILE, places=4)
        self.assertAlmostEqual(body['vehicle']['values']['odometer']['value'], _ODO_MI, places=6)


class TestRowPostSwitch(_RowBase):
    row = {'vehicleId': 'x', 'timestamp': Decimal(str(_AFTER)),
           'odometer': Decimal(str(_ODO_MI * vv.METRES_PER_MILE)), 'tire_pressure_fl': Decimal('220.6')}

    def test_row_untouched(self):
        body = self._body()
        self.assertAlmostEqual(body['latestTelemetry']['tire_pressure_fl'], 220.6, places=9)
        self.assertAlmostEqual(body['vehicle']['values']['odometer']['value'], _ODO_MI, places=6)


class TestRowHelper(unittest.TestCase):

    def test_no_switch_returns_row_as_is(self):
        row = {'timestamp': _BEFORE, 'tire_pressure_fl': _PSI}
        self.assertIs(vv.row_to_vss_units(row, None), row)

    def test_does_not_mutate_input(self):
        row = {'timestamp': _BEFORE, 'tire_pressure_fl': _PSI, 'engineTemp': 190.0}
        out = vv.row_to_vss_units(row, _SWITCH)
        self.assertEqual(row['tire_pressure_fl'], _PSI)
        self.assertAlmostEqual(out['tire_pressure_fl'], _kpa(_PSI), places=9)
        self.assertEqual(out['engineTemp'], 190.0)


if __name__ == '__main__':
    unittest.main()
