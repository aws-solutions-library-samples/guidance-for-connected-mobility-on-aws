"""Every vehicle's temp certificate/key directory is removed by cleanup().

Backlog "Sim worker leaks key directories" (prompt 160): create_mqtt_connection() stored each
vehicle's temp cert paths in one scalar ``self.cert_files``, overwritten per vehicle, so cleanup()
deleted only the last vehicle's directory and the other N-1 private keys stayed on the task's disk.

Mutants caught:
  M1 ``_register_cert_files`` keeps only the latest vehicle (``by_vin.clear()`` before the set)
     -> test_cleanup_removes_every_vehicles_directory
  M2 ``_cleanup_cert_files`` removes only one entry -> test_cleanup_removes_every_vehicles_directory
  M3 a reconnect for the same VIN keeps the old files -> test_reconnect_for_same_vin_removes_the_old_directory
"""
from __future__ import annotations

import os
import sys
import tempfile

_HERE = os.path.dirname(os.path.abspath(__file__))
_SIM_DIR = os.path.dirname(_HERE)
if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)
os.environ.setdefault("AWS_DEFAULT_REGION", "us-west-2")

import realtime_telemetry_simulator as rts  # noqa: E402


def _sim():
    sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)
    sim.can_writer = None
    sim.mqtt_connection = None
    return sim


def _fake_cert_dir(vin):
    d = tempfile.mkdtemp()
    cert, key = os.path.join(d, f"{vin}-cert.pem"), os.path.join(d, f"{vin}-key.pem")
    for p in (cert, key, os.path.join(d, "AmazonRootCA1.pem")):
        with open(p, "w") as f:
            f.write("x")
    return [cert, key, d]


def test_cleanup_removes_every_vehicles_directory():
    sim = _sim()
    dirs = []
    for vin in ("VIN00000000000001", "VIN00000000000002", "VIN00000000000003"):
        paths = _fake_cert_dir(vin)
        sim._register_cert_files(vin, paths)
        dirs.append(paths[2])

    sim.cleanup()

    assert [d for d in dirs if os.path.exists(d)] == []


def test_reconnect_for_same_vin_removes_the_old_directory():
    sim = _sim()
    first = _fake_cert_dir("VIN00000000000001")
    sim._register_cert_files("VIN00000000000001", first)
    second = _fake_cert_dir("VIN00000000000001")
    sim._register_cert_files("VIN00000000000001", second)

    assert not os.path.exists(first[2])
    assert os.path.exists(second[2])
    sim.cleanup()
    assert not os.path.exists(second[2])


def test_no_scalar_cert_files_assignment_remains():
    """Both connection paths register per vehicle; no code writes the old scalar."""
    src = open(rts.__file__).read()
    assert "self.cert_files =" not in src
    assert src.count("self._register_cert_files(vin, [cert_file, key_file, cert_dir])") == 2


def test_cleanup_removes_keys_even_when_closing_the_can_writer_raises():
    """Review cycle 1 suggestion: the cert cleanup runs in a finally.

    Mutant caught: cleanup back inside the try (the close() error skips it).
    """
    class _Boom:
        def close(self):
            raise OSError("bus gone")

    sim = _sim()
    sim.can_writer = _Boom()
    paths = _fake_cert_dir("VIN00000000000009")
    sim._register_cert_files("VIN00000000000009", paths)

    sim.cleanup()

    assert not os.path.exists(paths[2])


def test_both_connection_paths_register_before_writing_the_key():
    """Security review S4: a connect that fails after mkdtemp() still leaves its dir registered."""
    src = open(rts.__file__).read()
    for block in src.split("cert_dir = tempfile.mkdtemp()")[1:]:
        head = block[: block.index("tls_set_context")]
        reg = head.find("self._register_cert_files(vin, [cert_file, key_file, cert_dir])")
        write = head.find("open(key_file")
        assert reg != -1 and (write == -1 or reg < write), head[:400]
