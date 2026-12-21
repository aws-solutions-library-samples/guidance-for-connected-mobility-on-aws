"""The sidecar's FWE configs poll OBD at the default OBD block's intervals.

Spec: .kiro/specs/2026-12-07-vss-6-1-signal-alignment/spec.md § D9 (task D1.4). FWE starts its OBD
thread only when ``pidRequestIntervalSeconds`` / ``dtcRequestIntervalSeconds`` are above 0, so both
FWE configs the simulator writes (fwe_config/static-config.json and setup_fwe.py's input config) must
carry the block's ``networkInterface.obdInterface`` values.

    python3 -m pytest services/simulation/tests/test_fwe_obd_polling_intervals.py -q
"""
from __future__ import annotations

import ast
import json
from pathlib import Path

import pytest

_SIM = Path(__file__).resolve().parents[1]
_REPO = _SIM.parents[1]
_BLOCK = _REPO / "deployment" / "config" / "obd" / "obd_default_block.json"
_KEYS = ("pidRequestIntervalSeconds", "dtcRequestIntervalSeconds")


def _block_intervals() -> dict:
    obd_if = json.loads(_BLOCK.read_text())["networkInterface"]["obdInterface"]
    return {k: obd_if[k] for k in _KEYS}


def _obd_interfaces(config: dict) -> list[dict]:
    return [ni["obdInterface"] for ni in config["networkInterfaces"] if "obdInterface" in ni]


def _static_config_intervals() -> list[dict]:
    path = _SIM / "fwe_config" / "static-config.json"
    if not path.exists():
        # Publish-excluded (.publish-exclude: per-developer config with dev paths), so the public
        # mirror's Lint run has no copy; the internal repo always has it.
        pytest.skip("fwe_config/static-config.json is not shipped to the public mirror")
    cfg = json.loads(path.read_text())
    return [{k: o[k] for k in _KEYS} for o in _obd_interfaces(cfg)]


def _literal_obd_intervals(name: str) -> list[dict]:
    """The obdInterface dicts in a sim module's literal FWE input config (read with ast, not imported)."""
    tree = ast.parse((_SIM / name).read_text())
    found = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Dict):
            keys = [k.value for k in node.keys if isinstance(k, ast.Constant)]
            if "obdInterface" in keys:
                o = node.values[keys.index("obdInterface")]
                vals = {k.value: v for k, v in zip(o.keys, o.values) if isinstance(k, ast.Constant)}
                found.append({k: ast.literal_eval(vals[k]) for k in _KEYS})
    return found


def test_block_intervals_are_above_zero():
    for k, v in _block_intervals().items():
        assert isinstance(v, (int, float)) and v > 0, k


def _setup_fwe_intervals() -> list[dict]:
    return _literal_obd_intervals("setup_fwe.py")


def _simulation_api_intervals() -> list[dict]:
    """simulation_api.py's per-vehicle FWE input config (the docker-run launch path)."""
    return _literal_obd_intervals("simulation_api.py")


@pytest.mark.parametrize("reader", [_static_config_intervals, _setup_fwe_intervals, _simulation_api_intervals],
                         ids=["static-config.json", "setup_fwe.py", "simulation_api.py"])
def test_fwe_config_polls_at_the_block_intervals(reader):
    found = reader()
    assert found, "no obdInterface found"
    expected = _block_intervals()
    for intervals in found:
        assert intervals == expected
        assert all(v > 0 for v in intervals.values()), "at 0 FWE never starts its OBD thread"
