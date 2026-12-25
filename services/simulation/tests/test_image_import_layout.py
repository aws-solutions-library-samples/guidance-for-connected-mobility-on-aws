"""C2: image-layout import test for get_vehicle_certificate.

In the sim-service container the WORKDIR is /app and _shared/ is at /app/_shared/.
realtime_telemetry_simulator.py must use the dual-context import pattern — try
  from _shared.vehicle_cert_fetch import ...
and fall back to the services._shared path for the test/repo environment.

The broken pattern (sys.path.insert + 'from vehicle_cert_fetch import') resolves
'../_shared' relative to the module file.  From /app that becomes /_shared, which
does not exist, so cert-init's CERT_DIR path (vehicle-ecu) and every non-CERT_DIR
path (other sim modes) both fail with ModuleNotFoundError before the fix.

Run (red before C2 fix, green after):
    cd deployment && .venv/bin/python -m pytest -q \\
        ../services/simulation/tests/test_image_import_layout.py
"""
from __future__ import annotations

import os
import shutil
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

_HERE = Path(__file__).resolve().parent
_SIM_SRC = _HERE.parent                        # services/simulation
_SHARED_SRC = _SIM_SRC.parent / "_shared"      # services/_shared


def _stage_image_layout(tmp_path: Path) -> Path:
    """Mirror the Dockerfile COPY layout:
        <tmp>/realtime_telemetry_simulator.py
        <tmp>/_shared/vehicle_cert_fetch.py  (+ other _shared modules)
        <tmp>/scenarios/conversions-6.1.json  (loaded at import: VSS 6.1 MQTT units)
    Returns tmp_path (= simulated /app WORKDIR).
    """
    shutil.copy(_SIM_SRC / "realtime_telemetry_simulator.py", tmp_path)
    (tmp_path / "scenarios").mkdir()
    shutil.copy(_SIM_SRC / "scenarios" / "conversions-6.1.json", tmp_path / "scenarios")
    shutil.copytree(
        _SHARED_SRC,
        tmp_path / "_shared",
        ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests"),
    )
    return tmp_path


def test_get_vehicle_certificate_importable_from_image_layout(tmp_path):
    """C2: calling get_vehicle_certificate from an image-shaped /app must not raise
    ModuleNotFoundError.

    Before fix: sys.path.insert(0, '<tmp>/../_shared') adds a non-existent path;
    'from vehicle_cert_fetch import ...' raises ModuleNotFoundError.
    After fix: 'from _shared.vehicle_cert_fetch import ...' resolves from <tmp>/_shared/.
    """
    app_dir = _stage_image_layout(tmp_path)

    # Write fake cert files cert-init would have produced.
    cert_dir = tmp_path / "run" / "cms-vehicle-cert"
    cert_dir.mkdir(parents=True)
    (cert_dir / "certificate.pem").write_text(
        "-----BEGIN CERTIFICATE-----\nFAKE\n-----END CERTIFICATE-----\n"
    )
    (cert_dir / "private-key.key").write_text(
        "-----BEGIN RSA PRIV" "ATE KEY-----\nFAKE\n-----END RSA PRIV" "ATE KEY-----\n"
    )

    # Build the subprocess script as a single string (no textwrap.dedent nesting issue).
    script_lines = [
        "import sys, os",
        f"os.environ['CERT_DIR'] = {str(cert_dir)!r}",
        # Insert app_dir first; remove repo services/ paths so fallback can't rescue.
        f"sys.path.insert(0, {str(app_dir)!r})",
        "sys.path = [p for p in sys.path",
        "            if 'services' not in p.replace(os.sep, '/')",
        f"            or p == {str(app_dir)!r}]",
        "import realtime_telemetry_simulator as rts",
        "sim = rts.RealtimeTelemetrySimulator.__new__(rts.RealtimeTelemetrySimulator)",
        "sim.region = 'us-west-2'",
        "sim.certificates_table_name = 'test-table'",
        "sim.dynamodb = None",
        "result = sim.get_vehicle_certificate('VEH-TEST-001')",
        "assert result is not None, f'Expected dict, got None: {result!r}'",
        "assert 'certificatePem' in result, f'Missing certificatePem: {result!r}'",
        "assert 'privateKey' in result, f'Missing privateKey: {result!r}'",
        "print('OK')",
    ]
    script = "\n".join(script_lines)

    proc = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        env={**os.environ, "PYTHONDONTWRITEBYTECODE": "1"},
    )
    assert proc.returncode == 0, (
        "C2: get_vehicle_certificate failed in image layout "
        "(sys.path had app_dir first and no repo services/ entries).\n"
        f"stdout: {proc.stdout}\nstderr: {proc.stderr}\n\n"
        "Fix: replace sys.path.insert+'from vehicle_cert_fetch import' with "
        "'from _shared.vehicle_cert_fetch import ...' (dual-context pattern) in "
        "realtime_telemetry_simulator.py"
    )


def _stage_from_dockerfile(tmp_path: Path) -> Path:
    """Stage exactly what the sim-service Dockerfile COPYs into /app (plus _shared/).

    Parses the Dockerfile's COPY lines, so a module left out of its explicit file list
    fails here rather than as a ModuleNotFoundError in the running sidecar.
    """
    import re
    text = (_SIM_SRC / "Dockerfile").read_text()
    joined = re.sub(r"\\\n\s*", " ", text)
    for line in joined.splitlines():
        parts = line.split()
        if not parts or parts[0] != "COPY":
            continue
        *srcs, dest = parts[1:]
        for src in srcs:
            if src.rstrip("/") == "_shared":
                shutil.copytree(_SHARED_SRC, tmp_path / "_shared",
                                ignore=shutil.ignore_patterns("__pycache__", "*.pyc", "tests"))
            elif (_SIM_SRC / src).is_dir():
                shutil.copytree(_SIM_SRC / src, tmp_path / src.rstrip("/"),
                                ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            elif (_SIM_SRC / src).is_file():
                shutil.copy(_SIM_SRC / src, tmp_path / Path(src).name)
    return tmp_path


def test_scenario_modules_importable_from_image_layout(tmp_path):
    """Spec 2026-12-04-fwe-sim-scenarios T5.2: the sidecar can load the scenario library,
    the CAN binding and a session from the image's /app layout alone."""
    app_dir = _stage_from_dockerfile(tmp_path)
    script = "\n".join([
        "import sys, os",
        f"sys.path.insert(0, {str(app_dir)!r})",
        "sys.path = [p for p in sys.path",
        "            if 'services' not in p.replace(os.sep, '/')",
        f"            or p == {str(app_dir)!r}]",
        f"os.chdir({str(app_dir)!r})",
        "import realtime_telemetry_simulator as rts",
        "import can_cyclic, can_cycle_times",
        "from scenarios.session import ScenarioSession",
        "from _shared.sim_scenarios import load_library",
        "doc = rts._scenario_doc('collision_avoidance')",
        "assert doc is not None and doc['name'] == 'collision_avoidance', doc",
        "assert rts._scenario_doc('no_such_scenario') is None",
        "print('OK')",
    ])
    result = subprocess.run([sys.executable, "-c", script], capture_output=True, text=True,
                            env={**os.environ, "AWS_DEFAULT_REGION": "us-west-2"})
    assert result.returncode == 0 and "OK" in result.stdout, result.stderr[-2000:]
