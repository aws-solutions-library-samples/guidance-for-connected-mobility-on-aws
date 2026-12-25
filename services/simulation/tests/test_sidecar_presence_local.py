# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""The sidecar's presence loop with no cloud session: ``--presence-local`` (spec D7, D9, T4.3).

Spec: .kiro/specs/2026-12-10-one-cloud-connection-per-car/.

``botocore.client.BaseClient._make_api_call`` is replaced with a recorder that keeps
``(service, operation, params)`` and answers the few calls a harness car makes with canned
responses; any other call raises. In --presence-local mode the set of calls is the harness
set (vehicles ``GetItem``, ``UpdateItem`` on ``tripIntent``), plus STS ``GetCallerIdentity``
from ``__init__`` (``account_id``; no permission needed, no session), and never ``iot``.

Run: python -m pytest -q services/simulation/tests/test_sidecar_presence_local.py
"""
import os
import struct
import sys
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
_REPO_ROOT = os.path.abspath(os.path.join(_SIM_DIR, '..', '..'))
for _p in (_SIM_DIR, _REPO_ROOT):
    if _p not in sys.path:
        sys.path.insert(0, _p)

os.environ.setdefault('AWS_DEFAULT_REGION', 'us-west-2')

import botocore.client  # noqa: E402
import can  # noqa: E402

import body_ecu_responder as ber  # noqa: E402
import realtime_telemetry_simulator as rts  # noqa: E402
from services._shared import body_command_map  # noqa: E402

VID = 'VEH-PL'
VEHICLES_TABLE = 'cms-test-storage-vehicles'
SESSION_ATTRS = {'connectionStatus', 'lastSeenAt', 'presenceOwner'}


@pytest.fixture
def recorded(monkeypatch):
    calls = []

    def _record(self, operation_name, api_params):
        service = self.meta.service_model.service_name
        calls.append((service, operation_name, api_params))
        if (service, operation_name) == ('sts', 'GetCallerIdentity'):
            return {'Account': '123456789012'}
        if (service, operation_name) == ('iot', 'DescribeEndpoint'):
            return {'endpointAddress': 'example-ats.iot.us-west-2.amazonaws.com'}
        if service == 'dynamodb' and operation_name == 'GetItem':
            return {'Item': {'vehicleId': VID}}
        if service == 'dynamodb' and operation_name == 'UpdateItem':
            return {}
        raise RuntimeError(f"unexpected AWS call {service}:{operation_name}")

    monkeypatch.setattr(botocore.client.BaseClient, '_make_api_call', _record)
    monkeypatch.delenv('SIM_ID', raising=False)
    monkeypatch.setenv('DEPLOYMENT_STAGE', 'test')
    return calls


def _ops(calls):
    return {(s, o) for s, o, _ in calls}


def _written_attrs(calls):
    """Attribute names named in every vehicles UpdateItem expression."""
    import re
    names = set()
    for s, o, p in calls:
        if (s, o) == ('dynamodb', 'UpdateItem'):
            expr = p.get('UpdateExpression', '')
            names |= set(re.findall(r'(?:SET|REMOVE|,)\s*([A-Za-z]+)', expr))
    return names


def _new_sim(presence_local=True):
    with patch.object(rts.logging, 'basicConfig'):
        return rts.RealtimeTelemetrySimulator(
            profile_name='default', region='us-west-2', mode='mqtt_direct',
            presence_local=presence_local)


# -- MUST 1: no DescribeEndpoint in __init__ ---------------------------------

def test_init_presence_local_makes_no_iot_call(recorded):
    sim = _new_sim(presence_local=True)
    assert _ops(recorded) == {('sts', 'GetCallerIdentity')}
    assert sim.iot_endpoint is None


def test_init_without_presence_local_still_looks_up_the_endpoint(recorded):
    sim = _new_sim(presence_local=False)
    assert _ops(recorded) == {('sts', 'GetCallerIdentity'), ('iot', 'DescribeEndpoint')}
    assert sim.iot_endpoint == 'example-ats.iot.us-west-2.amazonaws.com'


# -- MUST 1/2/5: the per-vehicle run in --presence-local mode -----------------

@pytest.fixture
def running_sidecar(recorded):
    """simulate_vehicle_telemetry for one car, --mode can --skip-mqtt --presence-local."""
    sim = _new_sim(presence_local=True)
    sim.mode = 'can'
    sim.skip_mqtt = True
    sim.commands_mqtt = False
    sim.can_encoder = MagicMock()
    sim.can_encoder.encode.return_value = [MagicMock()]
    sim.can_writer = MagicMock(channel='vcan0')
    sim.can_writers = {}
    sim.table_names = {'vehicles': VEHICLES_TABLE}
    sim.running = True
    del recorded[:]
    fake_obd = MagicMock()
    with patch.object(rts, 'ensure_uds_responder'), \
            patch.object(rts, '_spawn_uds_responder', create=True), \
            patch.object(sim, 'create_mqtt_connection') as create_mqtt, \
            patch.dict(sys.modules, {'obd_responder': fake_obd}):
        t = threading.Thread(target=sim.simulate_vehicle_telemetry,
                             args=({'vehicleId': VID, 'vin': 'VIN-PL'}, 0), daemon=True)
        t.start()
        deadline = time.time() + 10
        while time.time() < deadline and sum(
                1 for s, o, _ in recorded if (s, o) == ('dynamodb', 'GetItem')) < 2:
            time.sleep(0.05)

        def stop():
            sim.running = False
            t.join(timeout=10)
            return t.is_alive()

        try:
            yield sim, recorded, create_mqtt, stop
        finally:
            stop()


def test_presence_local_registers_a_loop_with_no_mqtt_client(running_sidecar):
    sim, _, create_mqtt, _ = running_sidecar
    assert set(sim.presence_loops) == {VID}
    pl = sim.presence_loops[VID]
    assert (pl._mqtt_client, pl.mqtt_connected) == (None, False)
    assert create_mqtt.call_count == 0
    # The idle tick put frames on the car's CAN bus.
    assert sim.can_writer.send.call_count >= 1


def test_presence_local_makes_only_the_harness_calls(running_sidecar):
    sim, recorded, _, stop = running_sidecar
    pl = sim.presence_loops[VID]
    assert pl.consume_trip_intent({'simulationId': 'sim-1'}) is True
    assert stop() is False  # thread exited; shutdown() ran in the loop's finally
    assert _ops(recorded) == {('dynamodb', 'GetItem'), ('dynamodb', 'UpdateItem')}
    assert {p['TableName'] for _, _, p in recorded} == {VEHICLES_TABLE}
    assert _written_attrs(recorded) == {'tripIntent'}
    assert _written_attrs(recorded) & SESSION_ATTRS == set()


def test_body_responder_upload_succeeds_with_presence_local(running_sidecar):
    sim, _, _, _ = running_sidecar
    row = {r.name: r for r in body_command_map.load()}['request_stored_data_upload']
    sent = []
    bus = MagicMock()
    bus.send.side_effect = sent.append
    now_ms = 1_765_000_000_000
    r = ber.BodyEcuResponder('vcan0', ber.simulator_apply(sim, VID),
                             clock_ms=lambda: now_ms, bus_factory=lambda **kw: bus)
    data = b'abcdef123456\x00' + struct.pack('>QQ', now_ms - 100, 10_000) + struct.pack('>i', 300)
    r.handle(can.Message(arbitration_id=row.can_request_id, data=data, is_fd=True, is_extended_id=False))
    resp = bytes(sent[0].data)
    nul = resp.index(b'\x00')
    assert struct.unpack_from('>BI', resp, nul + 1) == (ber.STATUS_SUCCEEDED, 0)


# -- MUST 1: every MQTT use in PresenceLoop is safe with None -----------------

def _bare_sim():
    sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
    sim.mode = 'can'
    sim.vehicle_states = {}
    sim.presence_loops = {}
    sim.table_names = {'vehicles': VEHICLES_TABLE}
    sim.dynamodb = MagicMock()
    sim.command_request_topic = MagicMock(return_value='cms/commands/VEH-PL/request')
    return sim


def test_presence_loop_with_none_client_writes_no_session_state():
    sim = _bare_sim()
    pl = rts.PresenceLoop(sim, VID, None)
    pl.notify_connected()
    pl.heartbeat()
    pl.run_trips(2)
    pl.shutdown()
    assert sim.dynamodb.Table.return_value.update_item.call_count == 0
    assert pl.mqtt_connected is False
    assert sim.command_request_topic.call_count == 0


# -- MUST 3: refused with --commands-mqtt -------------------------------------

def _run_main(argv):
    fake_catalog = MagicMock()
    fake_catalog.EventCatalogDriver.return_value.get_safe_ranges.return_value = {}
    with patch.object(sys, 'argv', ['realtime_telemetry_simulator.py'] + argv), \
            patch.dict(sys.modules, {'event_catalog_driver': fake_catalog}), \
            patch.dict(os.environ, {'DEPLOYMENT_STAGE': 'test'}), \
            patch.object(rts, 'RealtimeTelemetrySimulator') as sim_cls, \
            patch.object(rts.signal, 'signal'):
        sim_cls.return_value.start_failed = False
        rts.main()
    return sim_cls


@pytest.mark.parametrize('argv', [
    ['--mode', 'can', '--skip-mqtt', '--presence-local', '--commands-mqtt'],
    ['--mode', 'can', '--presence-local'],
    ['--skip-mqtt', '--presence-local'],
], ids=['with-commands-mqtt', 'without-skip-mqtt', 'without-can-mode'])
def test_presence_local_refuses_a_session_command_line(argv, capsys):
    with patch.object(rts, 'RealtimeTelemetrySimulator') as sim_cls:
        with pytest.raises(SystemExit) as exc:
            with patch.object(sys, 'argv', ['realtime_telemetry_simulator.py'] + argv):
                rts.main()
    assert exc.value.code == 2
    assert sim_cls.call_count == 0
    assert '--presence-local' in capsys.readouterr().err


def test_presence_local_command_line_reaches_the_simulator():
    sim_cls = _run_main(['--mode', 'can', '--skip-mqtt', '--presence-local',
                         '--vehicle-config', '["VEH-PL"]', '--no-cleanup'])
    assert sim_cls.call_args.kwargs['presence_local'] is True


def test_old_command_line_is_not_presence_local():
    sim_cls = _run_main(['--mode', 'can', '--skip-mqtt', '--commands-mqtt',
                         '--vehicle-config', '["VEH-PL"]', '--no-cleanup'])
    assert sim_cls.call_args.kwargs['presence_local'] is False


# -- Group 4 review cycle 1, Critical 2 (spec D10): no drivers Scan -----------
# FweCarTaskRole grants no drivers Scan, so the recorder above RAISES on any
# drivers call (it raises on every unexpected call). A trip must still drive.

def _ticks(sim):
    """Wrap generate_telemetry_data; return the list its outputs are appended to."""
    ticks = []
    real = sim.generate_telemetry_data

    def _wrapped(*a, **kw):
        out = real(*a, **kw)
        ticks.append(out)
        return out

    sim.generate_telemetry_data = _wrapped
    return ticks


def _wait_for_tick(ticks, timeout=15):
    deadline = time.time() + timeout
    while time.time() < deadline and not ticks:
        time.sleep(0.05)


def _trip_ticks(running_sidecar, intent):
    """Hand the running car `intent` on its next idle poll; wait for a trip tick."""
    sim, recorded, _, stop = running_sidecar
    ticks = _ticks(sim)
    pl = sim.presence_loops[VID]
    pending = [intent]
    pl.poll_trip_intent = lambda: pending.pop() if pending else None
    _wait_for_tick(ticks, timeout=30)
    stop()
    return ticks, recorded


def test_presence_local_trip_drives_with_the_intents_driver_and_no_drivers_scan(running_sidecar):
    ticks, recorded = _trip_ticks(
        running_sidecar, {'simulationId': 'sim-drv', 'tripsCount': 1, 'driverId': 'DRV-7'})
    assert len(ticks) >= 1
    assert ticks[0]['driverId'] == 'DRV-7'
    assert {o for s, o, _ in recorded if s == 'dynamodb'} <= {'GetItem', 'UpdateItem'}


def test_presence_local_trip_without_a_driver_drives_with_none(running_sidecar):
    ticks, recorded = _trip_ticks(
        running_sidecar, {'simulationId': 'sim-nodrv', 'tripsCount': 1})
    assert len(ticks) >= 1
    assert ticks[0]['driverId'] is None
    assert {o for s, o, _ in recorded if s == 'dynamodb'} <= {'GetItem', 'UpdateItem'}


def _gen_sim(presence_local):
    sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
    sim.presence_local = presence_local
    sim.driver_selection_mode = 'assigned'
    sim.specific_driver_id = None
    sim.route_length = 20
    return sim


def _routed_state():
    vs = rts.VehicleState()
    vs.route = [{'lat': 47.60, 'lng': -122.33}, {'lat': 47.61, 'lng': -122.34},
                {'lat': 47.62, 'lng': -122.35}]
    return vs


def test_vehicle_config_driver_seeds_the_presence_local_trip():
    sim = _gen_sim(True)
    vs = _routed_state()
    with patch.object(sim, '_load_real_drivers', side_effect=AssertionError('Scan')) as load:
        try:
            sim.generate_telemetry_data({'vehicleId': VID, 'driverId': 'DRV-CFG'}, vs)
        except Exception:  # noqa: BLE001
            pass  # a Scan shows in load.call_count; later steps of the tick need more simulator state; the seed ran first
    assert (vs.current_driver_id, load.call_count) == ('DRV-CFG', 0)


def test_old_revision_still_loads_drivers_when_none_is_given():
    sim = _gen_sim(False)
    vs = _routed_state()
    with patch.object(sim, '_load_real_drivers', side_effect=RuntimeError('scan')) as load:
        with pytest.raises(RuntimeError, match='scan'):
            sim.generate_telemetry_data({'vehicleId': VID, 'driverId': 'DRV-CFG'}, vs)
    assert load.call_count == 1


def test_sovd_bind_failure_leaves_the_car_running(recorded, monkeypatch, capsys):
    """Suggestion 1: a bind_server error is logged; the vehicle thread carries on."""
    fake_cls = MagicMock()
    fake_cls.bind_server.side_effect = OSError('address in use')
    monkeypatch.setattr(rts, '_import_car_local_socket', lambda: fake_cls)
    sim = _new_sim(presence_local=True)
    sim.mode = 'can'
    sim.skip_mqtt = True
    sim.commands_mqtt = False
    sim.sovd_socket = '/tmp/does-not-matter.sock'
    sim.can_encoder = MagicMock()
    sim.can_encoder.encode.return_value = [MagicMock()]
    sim.can_writer = MagicMock(channel='vcan0')
    sim.can_writers = {}
    sim.table_names = {'vehicles': VEHICLES_TABLE}
    sim.running = True
    with patch.object(rts, 'ensure_uds_responder'), \
            patch.object(rts, '_spawn_uds_responder', create=True), \
            patch.object(sim, 'create_mqtt_connection'), \
            patch.dict(sys.modules, {'obd_responder': MagicMock()}):
        t = threading.Thread(target=sim.simulate_vehicle_telemetry,
                             args=({'vehicleId': VID, 'vin': 'VIN-PL'}, 0), daemon=True)
        t.start()
        deadline = time.time() + 10
        while time.time() < deadline and sim.can_writer.send.call_count < 1:
            time.sleep(0.05)
        alive = t.is_alive()
        sim.running = False
        t.join(timeout=10)
    assert fake_cls.bind_server.call_count == 1
    assert (alive, sim.can_writer.send.call_count >= 1) == (True, True)
    assert 'SOVD car-local socket bind failed' in capsys.readouterr().out
