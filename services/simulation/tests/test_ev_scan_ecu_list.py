# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""An electric car's full DTC scan reports the ECUs an EV has.

Issue: issues/2026-11-11-ev-scan-ecu-list/

An EV has no engine controller and no EVAP system (decision D23, the EV profile in
deployment/scripts/powertrain_profiles.py). Its full ``read_dtcs`` scan reports 7 ECUs.
The simulation Lambda still injects P-codes without an override on the Engine address
(0x7E1) on every car, so the scan still reads Engine and EVAP and reports them when they
hold a code. Every other command, a named-ECU request and every non-EV car scan as before.

The EV telemetry also stops carrying the MQTT ``turboBoost`` key; the CAN frame that
shares the signal with fuel type is unchanged.

Run: PYTHONPATH=services .venv/bin/python -m pytest -q services/simulation/tests/test_ev_scan_ecu_list.py
"""
import json
import os
import random
import sys
import unittest
from unittest.mock import MagicMock, patch

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.abspath(os.path.join(_SIM_DIR, '..', '..'))
for _p in (_SIM_DIR, _REPO_ROOT, os.path.join(_REPO_ROOT, 'deployment', 'scripts')):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault('AWS_DEFAULT_REGION', 'us-west-2')

import realtime_telemetry_simulator as rts  # noqa: E402
import powertrain_profiles as profiles  # noqa: E402

ALL_NINE = set(rts._SIDECAR_ECU_MAP)
EV_SCAN = {
    'ECU_BRAKE', 'ECU_POWERTRAIN', 'ECU_PCM', 'ECU_COMM',
    'ECU_BATTERY_HV', 'ECU_BATTERY_12V', 'ECU_BODY',
}
ENGINE_REQ = rts._SIDECAR_ECU_MAP['ECU_ENGINE']['req_id']
EVAP_REQ = rts._SIDECAR_ECU_MAP['ECU_EVAP']['req_id']
BRAKE_REQ = rts._SIDECAR_ECU_MAP['ECU_BRAKE']['req_id']


def _scan(powertrain, *, components=('*',), command_type='read_dtcs', codes=None,
          timeouts=(), capacity=10.0, events=None):
    """Run _handle_sovd against a fake bus.

    ``codes`` maps a request CAN id to the DTC dicts that ECU answers; ``timeouts`` lists
    request ids that raise EcuTimeoutError. ``events``, when given, receives
    ('read', ecu_name) and ('publish', status) tuples in the order they happen. Returns
    (terminal payload, progress messages, request ids read, token bucket).
    """
    codes = codes or {}
    reads = []
    names_by_req = {cfg['req_id']: name for name, cfg in rts._SIDECAR_ECU_MAP.items()}

    def _fake_read(_bus, ecu_cfg, timeout_s=3.0):
        reads.append(ecu_cfg['req_id'])
        if events is not None:
            events.append(('read', names_by_req[ecu_cfg['req_id']]))
        if ecu_cfg['req_id'] in timeouts:
            raise rts.EcuTimeoutError(f"no answer from 0x{ecu_cfg['req_id']:X}")
        return list(codes.get(ecu_cfg['req_id'], []))

    client = MagicMock()
    if events is not None:
        client.publish.side_effect = lambda _topic, payload, *a, **k: events.append(
            ('publish', json.loads(payload).get('status')))
    tb = rts.TokenBucket(rate=1.0, capacity=capacity, per=10.0)
    fake_can = MagicMock()
    fake_can.Bus.return_value = MagicMock()
    with patch.dict(sys.modules, {'can': fake_can}), \
         patch.object(rts, '_issue_uds_read', side_effect=_fake_read), \
         patch.object(rts, '_issue_uds_clear', return_value=True):
        rts._handle_sovd(
            cmd={'command_type': command_type, 'components': list(components),
                 'include_freeze_frame': False, 'correlation_id': 'corr-ev-scan'},
            msg_topic='cms/commands/things/VIN-EV/executions/corr-ev-scan/sovd/request',
            mqtt_client=client, vehicle_id='VEH-EV', vin='VIN-EV', token_bucket=tb,
            powertrain=powertrain,
        )
    messages = [json.loads(c[0][1]) for c in client.publish.call_args_list]
    progress = [m for m in messages if m.get('status') == 'PROGRESS']
    terminal = [m for m in messages if m.get('status') != 'PROGRESS']
    assert len(terminal) == 1, terminal
    return terminal[0], progress, reads, tb


class EvFullScanReportsTheEvEcus(unittest.TestCase):
    def test_reports_the_seven_ev_ecus(self):
        terminal, _, _, _ = _scan('ev')
        self.assertEqual(terminal['status'], 'SUCCEEDED')
        self.assertEqual(set(terminal['components']), EV_SCAN)
        self.assertEqual(len(terminal['components']), 7)

    def test_still_reads_the_engine_and_evap_addresses(self):
        # A P-code injected on 0x7E1 must still be found: the bus is read, only the
        # empty answer is left out.
        _, _, reads, _ = _scan('ev')
        self.assertIn(ENGINE_REQ, reads)
        self.assertIn(EVAP_REQ, reads)
        self.assertEqual(len(reads), 9)

    def test_costs_a_token_per_address_read(self):
        # Nine addresses go on the bus, so the scan costs nine tokens, as before.
        terminal, _, _, _ = _scan('ev', capacity=8.0)
        self.assertEqual(terminal['status'], 'RATE_LIMITED')
        terminal, _, _, _ = _scan('ev', capacity=9.0)
        self.assertEqual(terminal['status'], 'SUCCEEDED')

    def test_a_code_on_the_engine_address_is_reported(self):
        # o1's EV P-codes (P1B16, P1B0F, P1AB0) are injected on the Engine address.
        terminal, _, _, _ = _scan('ev', codes={ENGINE_REQ: [{'code': 'P1B16', 'status': 'confirmed'}]})
        self.assertEqual(terminal['status'], 'SUCCEEDED')
        self.assertEqual(set(terminal['components']), EV_SCAN | {'ECU_ENGINE'})
        codes = [d['code'] for d in terminal['components']['ECU_ENGINE']['dtcs']]
        self.assertEqual(codes, ['P1B16'])
        self.assertNotIn('ECU_EVAP', terminal['components'])

    def test_a_code_on_the_evap_address_is_reported(self):
        terminal, _, _, _ = _scan('ev', codes={EVAP_REQ: [{'code': 'P0455', 'status': 'confirmed'}]})
        self.assertEqual(set(terminal['components']), EV_SCAN | {'ECU_EVAP'})
        self.assertEqual([d['code'] for d in terminal['components']['ECU_EVAP']['dtcs']], ['P0455'])

    def test_an_engine_address_that_does_not_answer_is_not_a_partial_scan(self):
        terminal, _, _, _ = _scan('ev', timeouts=(ENGINE_REQ, EVAP_REQ))
        self.assertEqual(terminal['status'], 'SUCCEEDED')
        self.assertEqual(set(terminal['components']), EV_SCAN)

    def test_a_reported_ecu_that_does_not_answer_is_still_partial(self):
        terminal, _, _, _ = _scan('ev', timeouts=(BRAKE_REQ,))
        self.assertEqual(terminal['status'], 'PARTIAL')
        self.assertEqual(set(terminal['components']), EV_SCAN - {'ECU_BRAKE'})

    def test_progress_counts_the_seven(self):
        _, progress, _, _ = _scan('ev')
        self.assertEqual(len(progress), 7)
        self.assertEqual({p['progress']['ecu_total'] for p in progress}, {7})
        self.assertEqual([p['progress']['ecu_index'] for p in progress], list(range(7)))
        self.assertEqual({p['progress']['ecu_name'] for p in progress}, EV_SCAN)

    def test_progress_counts_the_seven_when_the_engine_address_holds_a_code(self):
        # The extra card arrives with the terminal response; progress stays 7 of 7.
        terminal, progress, _, _ = _scan('ev', codes={ENGINE_REQ: [{'code': 'P1AB0'}]})
        self.assertEqual(len(progress), 7)
        self.assertEqual({p['progress']['ecu_total'] for p in progress}, {7})
        self.assertIn('ECU_ENGINE', terminal['components'])


class EvScanReadsInBusOrder(unittest.TestCase):
    """Review c1 W1: progress must not reach "7 of 7" while a bus read is still to come.

    An address that holds no code doesn't answer, so each such read waits out its
    3 s timeout. Reading Engine and EVAP after the seventh progress message left the
    panel on "Scanning ECU 7 of 7" for about 6 s.
    """

    BUS_ORDER = list(rts._SIDECAR_ECU_MAP)
    EV_BUS_ORDER = [n for n in BUS_ORDER if n not in ('ECU_ENGINE', 'ECU_EVAP')]

    def _events(self, **kw):
        events = []
        _scan('ev', events=events, **kw)
        return events

    def test_no_bus_read_follows_the_last_progress_message(self):
        for kw in ({}, {'codes': {ENGINE_REQ: [{'code': 'P1B16'}]}},
                   {'timeouts': (ENGINE_REQ, EVAP_REQ)}):
            events = self._events(**kw)
            last_progress = max(i for i, e in enumerate(events) if e == ('publish', 'PROGRESS'))
            after = events[last_progress + 1:]
            self.assertNotIn('read', [kind for kind, _ in after], kw)
            self.assertEqual(len(after), 1, kw)          # only the terminal message
            self.assertNotEqual(after[0][1], 'PROGRESS', kw)

    def test_reads_follow_the_bus_order(self):
        events = self._events()
        self.assertEqual([n for kind, n in events if kind == 'read'], self.BUS_ORDER)

    def test_progress_names_and_indices_follow_the_bus_order(self):
        _, progress, _, _ = _scan('ev', codes={ENGINE_REQ: [{'code': 'P1B16'}]})
        self.assertEqual([p['progress']['ecu_name'] for p in progress], self.EV_BUS_ORDER)
        self.assertEqual([p['progress']['ecu_index'] for p in progress], list(range(7)))

    def test_components_keep_the_bus_order(self):
        terminal, _, _, _ = _scan('ev', codes={ENGINE_REQ: [{'code': 'P1B16'}],
                                               EVAP_REQ: [{'code': 'P0455'}]})
        self.assertEqual(list(terminal['components']), self.BUS_ORDER)
        terminal, _, _, _ = _scan('ev')
        self.assertEqual(list(terminal['components']), self.EV_BUS_ORDER)

    def test_a_reported_ecu_timeout_names_its_counted_slot(self):
        # The timeout line's "slot N/7" counts reported ECUs only; Engine sits between
        # Brake (1) and Powertrain (2) on the bus.
        with patch('builtins.print') as p:
            _scan('ev', timeouts=(rts._SIDECAR_ECU_MAP['ECU_POWERTRAIN']['req_id'],))
        lines = [str(c.args[0]) for c in p.call_args_list if c.args]
        self.assertTrue(any('ECU_POWERTRAIN timed out' in l and 'slot 2/7' in l for l in lines), lines)

    def test_an_absent_address_timeout_is_logged(self):
        with patch('builtins.print') as p:
            terminal, _, _, _ = _scan('ev', timeouts=(ENGINE_REQ,))
        self.assertEqual(terminal['status'], 'SUCCEEDED')
        lines = [str(c.args[0]) for c in p.call_args_list if c.args]
        self.assertTrue(any('ECU_ENGINE (not on this EV) did not answer' in l for l in lines), lines)


class OtherScansAreUnchanged(unittest.TestCase):
    def test_combustion_and_hybrid_report_all_nine(self):
        # on_sovd passes 'ice' for every car vehicle_is_ev rejects, hybrids included.
        for powertrain in ('ice', None):
            terminal, progress, _, _ = _scan(powertrain)
            self.assertEqual(set(terminal['components']), ALL_NINE, powertrain)
            self.assertEqual(len(progress), 9, powertrain)
            self.assertEqual({p['progress']['ecu_total'] for p in progress}, {9}, powertrain)

    def test_an_ev_request_naming_the_engine_reports_it_even_when_empty(self):
        terminal, _, _, _ = _scan('ev', components=('ECU_ENGINE',))
        self.assertEqual(terminal['status'], 'SUCCEEDED')
        self.assertEqual(terminal['components']['ECU_ENGINE']['dtcs'], [])

    def test_an_ev_request_naming_several_ecus_reports_each(self):
        terminal, _, _, _ = _scan('ev', components=('ECU_ENGINE', 'ECU_EVAP', 'ECU_BRAKE'))
        self.assertEqual(set(terminal['components']), {'ECU_ENGINE', 'ECU_EVAP', 'ECU_BRAKE'})

    def test_an_ev_named_engine_timeout_is_still_reported(self):
        terminal, _, _, _ = _scan('ev', components=('ECU_ENGINE', 'ECU_BRAKE'), timeouts=(ENGINE_REQ,))
        self.assertEqual(terminal['status'], 'PARTIAL')

    def test_an_ev_clear_still_clears_every_address(self):
        # Clearing must reach 0x7E1, where the Lambda injects an EV's P-codes.
        terminal, _, _, _ = _scan('ev', command_type='clear_dtcs')
        self.assertEqual(set(terminal['components']), ALL_NINE)

    def test_scan_plan_splits_only_an_ev_full_read_dtcs(self):
        names = list(rts._SIDECAR_ECU_MAP)
        reported, conditional = rts._scan_plan(names, 'read_dtcs', True, 'ev')
        self.assertEqual(set(reported), EV_SCAN)
        self.assertEqual(set(conditional), {'ECU_ENGINE', 'ECU_EVAP'})
        for args in (('read_dtcs', False, 'ev'), ('read_dtcs', True, 'ice'),
                     ('read_dtcs', True, None), ('clear_dtcs', True, 'ev'),
                     ('read_freeze_frames', True, 'ev')):
            self.assertEqual(rts._scan_plan(names, *args), (names, []), args)


class EvScanMatchesThePowertrainProfiles(unittest.TestCase):
    """The absent set is what a hybrid has and an EV doesn't (decision D23)."""

    def test_absent_set_is_hybrid_minus_ev(self):
        ev = set(profiles.get_profile(profiles.EV).ecu_addresses)
        hybrid = set(profiles.get_profile(profiles.HYBRID).ecu_addresses)
        self.assertEqual(set(rts._EV_ABSENT_SCAN_ECUS), hybrid - ev)

    def test_ev_scan_is_the_ev_profile_plus_the_brake_ecu(self):
        # ECU_BRAKE (0x7E0) is in no profile but is on every simulated car.
        ev = set(profiles.get_profile(profiles.EV).ecu_addresses)
        self.assertEqual(EV_SCAN, ev | {'ECU_BRAKE'})
        self.assertEqual(ALL_NINE - set(rts._EV_ABSENT_SCAN_ECUS), EV_SCAN)


def _make_sim(route_length):
    with patch.object(rts, '_spawn_uds_responder'):
        sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
    sim.mode = 'mqtt_direct'
    sim.running = True
    sim.vehicle_states = {}
    sim.logger = MagicMock()
    sim.route_length = route_length
    sim.city_lat, sim.city_lng = 45.5231, -122.6765
    sim.current_city = 'PORTLAND'
    sim.telemetry_interval = 15
    sim.generate_route_points = lambda lat, lon, num_points=20: [
        {'lat': lat + i * 1e-4, 'lng': lon} for i in range(max(2, num_points))
    ]
    return sim


def _vehicle(fuel_type):
    return {'vehicleId': 'VEH-TEST-EV-SCAN', 'make': 'Meridian', 'model': 'Azimuth',
            'mileage': 1000, 'location': {'latitude': 45.5231, 'longitude': -122.6765},
            'fuelType': fuel_type}


def _engine_on_messages(fuel_type, messages=20):
    """Drive the real generate_telemetry_data; return the ignition-on messages."""
    sim = _make_sim(400)
    vs = rts.VehicleState()
    vs.current_driver_id = 'DRV-TEST-1'  # skip the drivers-table read
    vehicle = _vehicle(fuel_type)
    random.seed(20261111)
    out = [t for t in (sim.generate_telemetry_data(vehicle, vs, False) for _ in range(messages))
           if t.get('ignitionOn')]
    assert len(out) >= messages // 2, 'too few ignition-on messages to mean anything'
    return out


def _every_message(fuel_type, *, route_points=6, driving=10, parked=3):
    """Every frame of a short drive (its ENGINE_STOP frame included), then parked frames.

    Review c1 W2: the ignition-off frames carried ``turboBoost: 0`` too, so the absence
    test must see them. Returns (all messages, ignition-on, ignition-off).
    """
    sim = _make_sim(route_points)
    vs = rts.VehicleState()
    vs.current_driver_id = 'DRV-TEST-1'
    vehicle = _vehicle(fuel_type)
    random.seed(20261111)
    out = [sim.generate_telemetry_data(vehicle, vs, False) for _ in range(driving)]
    out += [sim.generate_telemetry_data(vehicle, vs, False, parked=True) for _ in range(parked)]
    on = [t for t in out if t.get('ignitionOn')]
    off = [t for t in out if not t.get('ignitionOn')]
    assert len(on) >= 3 and len(off) >= parked + 1, (len(on), len(off))
    assert any(t.get('engineEvent') == 'ENGINE_STOP' for t in off), 'no trip-end frame'
    return out, on, off


class EvTelemetrySendsNoTurboBoost(unittest.TestCase):
    def _first_engine_on(self, fuel_type):
        return _engine_on_messages(fuel_type)

    def test_ev_messages_carry_neither_turbo_name(self):
        for t in self._first_engine_on('electric'):
            self.assertNotIn('turboBoost', t)
            self.assertNotIn('turbo_boost', t)

    def test_no_ev_message_carries_a_turbo_name_ignition_off_included(self):
        everything, _, off = _every_message('electric')
        for t in everything:
            self.assertNotIn('turboBoost', t, t.get('engineEvent'))
            self.assertNotIn('turbo_boost', t, t.get('engineEvent'))
        self.assertTrue(off)

    def test_combustion_ignition_off_messages_are_unchanged(self):
        # Control: a gasoline car's ignition-off frames still send turboBoost 0.
        _, on, off = _every_message('gasoline')
        self.assertTrue(all('turboBoost' in t for t in on))
        self.assertTrue(all(t.get('turboBoost') == 0 for t in off), [t.get('turboBoost') for t in off])

    def test_combustion_and_hybrid_messages_still_carry_turbo_boost(self):
        for fuel_type in ('gasoline', 'hybrid'):
            for t in self._first_engine_on(fuel_type):
                self.assertIn('turboBoost', t, fuel_type)

    def test_ev_can_frame_with_fuel_type_is_still_sent(self):
        # CombustionEngineTurboBoostPressure shares POWERTRAIN_1 (0x1bc) with fuel type,
        # fuel pressure and remote start. The encoder fills the missing signal with 0,
        # so the frame and its fuel type still go out.
        from can_encoder import CANEncoder
        enc = CANEncoder()
        t = self._first_engine_on('electric')[0]
        frames = [f for f in enc.encode(t) if f.arbitration_id == 0x1BC]
        self.assertEqual(len(frames), 1)
        decoded = enc.decode(frames[0])
        self.assertEqual(decoded['CombustionEngineTurboBoostPressure'], 0)
        self.assertIn('FuelSystemFuelType', decoded)


if __name__ == '__main__':
    unittest.main()
