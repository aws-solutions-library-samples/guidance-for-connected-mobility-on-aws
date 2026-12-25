# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Every simulator process on a vehicle connects to AWS IoT with its own client ID.

Issue: issues/2026-10-08-sim-mqtt-duplicate-client-id/. AWS IoT drops the older
session whenever a client connects with an ID already in use, and paho
reconnects at once. An FWE run's ``fwe-simulator`` task and the ``vehicle-ecu``
sidecar in its ``fwe-agent`` task both used ``<VIN>-sim`` (2,090 and 2,088
CONNECTs in ~65 min on sim 19892c3b); a second sim on the vehicle added a third.

The rule (``realtime_telemetry_simulator.mqtt_client_id``): a process started for
a simulation run has ``SIM_ID`` and connects as ``<VIN>-sim-<SIM_ID>``; the
sidecar has no ``SIM_ID`` and keeps ``<VIN>-sim``. These tests pin the rule, the
call site that uses it, and the launch contract it depends on (which containers
the simulation Lambda gives a ``SIM_ID``). The synthesized task definitions are
pinned in ``deployment/stacks/tests/test_simulation_stack_mqtt_client_identity.py``.
"""
import os
import sys
from unittest.mock import MagicMock, patch

import pytest

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
_LAMBDA_DIR = os.path.join(_SIM_DIR, "lambda")
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)

import realtime_telemetry_simulator as rts  # noqa: E402

VIN = "MRDN0000000000009"


# ── The rule ─────────────────────────────────────────────────────────────────

class TestMqttClientId:
    def test_a_process_without_a_run_id_keeps_the_sidecar_id(self):
        assert rts.mqtt_client_id(VIN, None) == f"{VIN}-sim"
        assert rts.mqtt_client_id(VIN, "") == f"{VIN}-sim"

    def test_a_run_process_gets_vin_sim_and_its_run_id(self):
        assert rts.mqtt_client_id(VIN, "2a6459f0") == f"{VIN}-sim-2a6459f0"

    def test_two_runs_and_the_sidecar_never_share_an_id(self):
        ids = {rts.mqtt_client_id(VIN, None),
               rts.mqtt_client_id(VIN, "2a6459f0"),
               rts.mqtt_client_id(VIN, "19892c3b")}
        assert len(ids) == 3

    def test_only_letters_and_digits_of_the_run_id_are_kept(self):
        # '/', '#', '+' and '*' mean something to IoT topic/policy matching; a
        # client ID made only of the VIN, '-sim-' and alphanumerics never does.
        assert rts.mqtt_client_id(VIN, "ab/c#+d*e-f é") == f"{VIN}-sim-abcdef"

    def test_the_run_id_is_capped_so_the_client_id_stays_within_iot_limits(self):
        cid = rts.mqtt_client_id(VIN, "a" * 500)
        assert cid == f"{VIN}-sim-" + "a" * rts._RUN_ID_MAX_LEN
        assert len(cid.encode()) <= 128

    def test_a_run_id_with_no_letters_or_digits_falls_back_to_the_sidecar_form(self):
        assert rts.mqtt_client_id(VIN, "--/--") == f"{VIN}-sim"

    def test_every_run_id_matches_the_iot_policy_run_resource(self):
        # The policy grants client/<thing>-sim-* (main_api/iot_device_policy.py).
        cid = rts.mqtt_client_id(VIN, "2a6459f0")
        assert cid.startswith(f"{VIN}{rts.RUN_CLIENT_INFIX}")
        assert rts.RUN_CLIENT_INFIX == "-sim-"
        assert rts.PRESENCE_CLIENT_SUFFIX == "-sim"


# ── The call site ────────────────────────────────────────────────────────────

def _bare_simulator():
    os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")
    sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
    sim.logger = MagicMock()
    sim.get_vehicle_certificate = lambda vehicle_id: {
        "certificatePem": "test-cert", "privateKey": "test-key"}
    return sim


def _client_id_used(monkeypatch, sim_id):
    """Run create_mqtt_connection and return the client_id paho was given."""
    if sim_id is None:
        monkeypatch.delenv("SIM_ID", raising=False)
    else:
        monkeypatch.setenv("SIM_ID", sim_id)
    made = {}

    def fake_client(**kwargs):
        made.update(kwargs)
        return MagicMock()

    monkeypatch.setattr(rts, "MQTT_AVAILABLE", True)
    # paho may not be installed where the tests run; stand in only what the
    # constructor call reads.
    fake_mqtt = MagicMock()
    fake_mqtt.Client = fake_client
    monkeypatch.setattr(rts, "mqtt", fake_mqtt, raising=False)
    with patch("ssl.create_default_context", return_value=MagicMock()), \
            patch("urllib.request.urlretrieve", lambda *a, **k: None):
        client = _bare_simulator().create_mqtt_connection("VEH-TEST-MQTT-009", VIN)  # vehicle_id DISTINCT from vin
    assert client is not None
    # The persistent session (queued QoS 1 commands across a brief disconnect) is
    # why the ID must be used by one process only; pin it on the real constructor
    # call (review cycle 1 W3: the older source-text guard read a comment).
    assert made["clean_session"] is False
    return made["client_id"]


class TestCreateMqttConnection:
    def test_a_run_process_connects_with_its_run_id(self, monkeypatch):
        assert _client_id_used(monkeypatch, "2a6459f0") == f"{VIN}-sim-2a6459f0"

    def test_the_sidecar_connects_as_vin_sim(self, monkeypatch):
        assert _client_id_used(monkeypatch, None) == f"{VIN}-sim"



# ── The launch contract: which simulator containers get a SIM_ID ─────────────
#
# mqtt_client_id tells the sidecar from a run process by SIM_ID alone, because
# the simulation Lambda launches the fwe-simulator with the same flags as the
# sidecar (--mode can --skip-mqtt --commands-mqtt). These tests drive the real
# launch code with stubbed AWS clients (wiring from lambda/test_cert_delivery.py).

def _lambda():
    # The same sys.path additions lambda/conftest.py makes (the CDK bundle
    # overlays services/connectors/oem1/_lib at _lib/ and services/_shared).
    connector_root = os.path.normpath(os.path.join(_SIM_DIR, "..", "connectors", "oem1"))
    services_root = os.path.normpath(os.path.join(_SIM_DIR, ".."))
    for p in (_LAMBDA_DIR, connector_root, services_root):
        if p not in sys.path:
            sys.path.insert(0, p)
    import test_cert_delivery as tcd  # noqa: E402  (sets env, imports the Lambda)
    return tcd


def _sim_containers(mock_ecs):
    """{container name: env dict} for every simulator container run_task launched."""
    out = {}
    for c in mock_ecs.run_task.call_args_list:
        for co in c.kwargs.get("overrides", {}).get("containerOverrides", []):
            if "realtime_telemetry_simulator.py" in " ".join(co.get("command", [])):
                out[co["name"]] = {e["name"]: e["value"] for e in co.get("environment", [])}
    return out


def _start_fwe_fresh(monkeypatch, **extra):
    tcd = _lambda()
    mock_ecs = MagicMock()
    tcd._wire_start_fwe(monkeypatch, mock_ecs, tcd._MIGRATED_ROW)
    # Fix F4.1 (one cloud connection per car): launches describe their revision first;
    # answer as the old revision so the launch contract below is today's.
    mock_ecs.describe_task_definition.side_effect = lambda **kw: {"taskDefinition": {
        "taskDefinitionArn": kw["taskDefinition"], "containerDefinitions": []}}
    resp = tcd.sl._start(dict({"mode": "fwe", "trips": 1,
                               "vehicles": [{"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"}]},
                              **extra))
    assert resp["statusCode"] == 200, resp
    import json as _json
    return _json.loads(resp["body"])["simulation_id"], _sim_containers(mock_ecs)


def _start_mqtt_direct(monkeypatch):
    tcd = _lambda()
    mock_ecs = MagicMock()
    tcd._wire_start_fwe(monkeypatch, mock_ecs, tcd._MIGRATED_ROW)
    # Fix F4.1 (one cloud connection per car): launches describe their revision first;
    # answer as the old revision so the launch contract below is today's.
    mock_ecs.describe_task_definition.side_effect = lambda **kw: {"taskDefinition": {
        "taskDefinitionArn": kw["taskDefinition"], "containerDefinitions": []}}
    resp = tcd.sl._start({"mode": "mqtt_direct", "trips": 1,
                          "vehicles": [{"vin": "VINTEST0001", "vehicleId": "MRDN0000000000014"}]})
    assert resp["statusCode"] == 200, resp
    import json as _json
    return _json.loads(resp["body"])["simulation_id"], _sim_containers(mock_ecs)


class TestLaunchContract:
    def test_the_sidecar_override_carries_no_sim_id(self):
        sl = _lambda().sl
        _, ecu = sl._build_fwe_container_overrides("MRDN0000000000014", "VINTEST0001", "vcan3",
                                                   idle_coords=(45.49, -122.66))
        assert ecu["name"] == "vehicle-ecu"
        assert "realtime_telemetry_simulator.py" in ecu["command"]
        assert "SIM_ID" not in {e["name"] for e in ecu["environment"]}

    def test_a_fresh_fwe_run_starts_only_the_sidecar_with_no_sim_id(self, monkeypatch):
        """A single-car fresh run's trip is the new sidecar's (one MQTT session per car;
        issues/2026-11-11-trip-end-two-position-writers/)."""
        _, containers = _start_fwe_fresh(monkeypatch)
        assert set(containers) == {"vehicle-ecu"}, containers
        assert "SIM_ID" not in containers["vehicle-ecu"]

    def test_a_fresh_fwe_trip_task_run_gives_only_the_trip_task_its_sim_id(self, monkeypatch):
        """A run that still starts a separate trip task (a force option)."""
        sim_id, containers = _start_fwe_fresh(monkeypatch, force_brake_failure=True)
        assert set(containers) == {"vehicle-ecu", "fwe-simulator"}, containers
        assert containers["fwe-simulator"].get("SIM_ID") == sim_id
        assert "SIM_ID" not in containers["vehicle-ecu"]

    def test_an_mqtt_direct_run_gives_its_worker_its_sim_id(self, monkeypatch):
        sim_id, containers = _start_mqtt_direct(monkeypatch)
        assert set(containers) == {"worker"}, containers
        assert containers["worker"].get("SIM_ID") == sim_id

    def test_fwe_run_plus_a_second_sim_on_the_vehicle_use_three_ids(self, monkeypatch):
        _, fwe = _start_fwe_fresh(monkeypatch, force_brake_failure=True)
        _, direct = _start_mqtt_direct(monkeypatch)
        envs = [fwe["vehicle-ecu"], fwe["fwe-simulator"], direct["worker"]]
        ids = [rts.mqtt_client_id("VINTEST0001", e.get("SIM_ID")) for e in envs]
        assert len(set(ids)) == 3, ids
        assert ids[0] == "VINTEST0001-sim"
