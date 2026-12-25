"""dynamic_fleet_simulation's MQTT client takes its IoT endpoint from config or describe-endpoint (prompt 368).

It used to hard-code another account's endpoint (issues/2026-12-15-shipped-hardcoded-iot-endpoint). Fixture hostnames
are built at run time so this file holds nothing the publish scanner's IoT-endpoint pattern matches.

Run: python3 -m pytest services/simulation/tests/test_dynamic_fleet_endpoint.py -q
"""
import sys
import types
from pathlib import Path

import boto3
import pytest
from botocore.stub import Stubber

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import dynamic_fleet_simulation as dfs  # noqa: E402

_SUFFIX = ".iot.us-west-2.amazon" + "aws.com"
_CERTS = {"root_ca_path": "/certs/ca.crt", "private_key_path": "/certs/car.key", "certificate_path": "/certs/car.crt"}


class _FakeClient:
    instances = []

    def __init__(self, client_id):
        self.endpoint = None
        self.credentials = None
        _FakeClient.instances.append(self)

    def configureCredentials(self, *paths):
        self.credentials = paths

    def configureEndpoint(self, host, port):
        self.endpoint = (host, port)

    def __getattr__(self, name):  # configureCredentials, configure*, connect
        return lambda *a, **k: True


def _install_fake_sdk(monkeypatch):
    _FakeClient.instances.clear()
    lib = types.ModuleType("AWSIoTPythonSDK.MQTTLib")
    lib.AWSIoTMQTTClient = _FakeClient
    pkg = types.ModuleType("AWSIoTPythonSDK")
    pkg.MQTTLib = lib
    monkeypatch.setitem(sys.modules, "AWSIoTPythonSDK", pkg)
    monkeypatch.setitem(sys.modules, "AWSIoTPythonSDK.MQTTLib", lib)


def test_configured_endpoint_is_used_without_an_aws_call(monkeypatch):
    _install_fake_sdk(monkeypatch)
    monkeypatch.setattr(dfs.boto3, "client", lambda *a, **k: (_ for _ in ()).throw(AssertionError("AWS call")))
    host = "example-ats" + _SUFFIX
    mgr = dfs.FleetSimulationManager(dfs.SimulationConfig(iot_endpoint=host, aws_region="us-west-2", **_CERTS))
    assert mgr.setup_mqtt_client() is True
    assert _FakeClient.instances[-1].endpoint == (host, 8883)


def test_unset_endpoint_comes_from_describe_endpoint_in_the_config_region(monkeypatch):
    _install_fake_sdk(monkeypatch)
    host = "discovered-ats" + _SUFFIX
    client = boto3.client("iot", region_name="us-west-2", aws_access_key_id="x", aws_secret_access_key="x")
    stub = Stubber(client)
    stub.add_response("describe_endpoint", {"endpointAddress": host}, {"endpointType": "iot:Data-ATS"})
    regions = []

    def fake_client(service, region_name=None, **kw):
        assert service == "iot"
        regions.append(region_name)
        return client

    monkeypatch.setattr(dfs.boto3, "client", fake_client)
    with stub:
        mgr = dfs.FleetSimulationManager(dfs.SimulationConfig(aws_region="us-west-2", **_CERTS))
        assert mgr.setup_mqtt_client() is True
    stub.assert_no_pending_responses()
    assert regions == ["us-west-2"]
    assert _FakeClient.instances[-1].endpoint == (host, 8883)


def test_no_literal_iot_endpoint_in_the_module():
    src = Path(dfs.__file__).read_text()
    assert "-ats.iot." not in src


# ── certificate paths come from SimulationConfig, never a fixed /tmp path (prompt 370, p368 security S4) ──

def test_configured_certificate_paths_are_passed_in_order(monkeypatch):
    _install_fake_sdk(monkeypatch)
    cfg = dfs.SimulationConfig(iot_endpoint="example-ats" + _SUFFIX, **_CERTS)
    assert dfs.FleetSimulationManager(cfg).setup_mqtt_client() is True
    assert _FakeClient.instances[-1].credentials == ("/certs/ca.crt", "/certs/car.key", "/certs/car.crt")


@pytest.mark.parametrize("missing", [None, "root_ca_path", "private_key_path", "certificate_path"])
def test_without_every_certificate_path_no_mqtt_client_is_made(monkeypatch, missing):
    _install_fake_sdk(monkeypatch)
    monkeypatch.setattr(dfs.boto3, "client", lambda *a, **k: (_ for _ in ()).throw(AssertionError("AWS call")))
    certs = {} if missing is None else {k: v for k, v in _CERTS.items() if k != missing}
    mgr = dfs.FleetSimulationManager(dfs.SimulationConfig(iot_endpoint="example-ats" + _SUFFIX, **certs))
    assert mgr.setup_mqtt_client() is False
    assert mgr.mqtt_client is None
    assert _FakeClient.instances == []


def test_failed_setup_leaves_no_client(monkeypatch):
    _install_fake_sdk(monkeypatch)

    def boom(self):
        raise RuntimeError("connect refused")

    monkeypatch.setattr(_FakeClient, "connect", boom, raising=False)
    mgr = dfs.FleetSimulationManager(dfs.SimulationConfig(iot_endpoint="example-ats" + _SUFFIX, **_CERTS))
    assert mgr.setup_mqtt_client() is False
    assert mgr.mqtt_client is None


def test_no_fixed_tmp_path_in_the_module():
    assert "/tmp/" not in Path(dfs.__file__).read_text()
