"""The keys D-2's raw producers send unrenamed (spec 2026-12-07-vss-6-1-signal-alignment T3.9, 3D.2c).

Shared by ``test_flat_tire_rule_offline.py`` and ``test_vss_no_retired_json_fields.py``. A retired catalog
name that one of these producers still sends may stay in a reader (D-2); once the producer stops sending
it, the name drops out of this set and the tests start flagging its readers.

Producers:
- the MQTT simulators' payload builders: the dict-literal keys inside
  ``realtime_telemetry_simulator.RealtimeTelemetrySimulator.generate_telemetry_data`` and every
  ``generate_complete_payload`` in ``telemetry_generator.py``. Only those function bodies are read, so a
  command map, a CAN-signal table or a helper's dict elsewhere in the 9k-line file doesn't count;
- every OEM transform manifest's ``cms_field``.
"""
from __future__ import annotations

import ast
import json
import re
from pathlib import Path

_REPO = Path(__file__).resolve().parents[3]
SIM = _REPO / "services" / "simulation" / "realtime_telemetry_simulator.py"
GEN = _REPO / "services" / "simulation" / "telemetry_generator.py"
MANIFEST_DIR = _REPO / "services" / "data_processing" / "manifests"

# file -> names of the functions that build a published payload
PAYLOAD_BUILDERS = {
    SIM: ("generate_telemetry_data",),
    GEN: ("generate_complete_payload",),
}

_KEY = re.compile(r"""['"]([A-Za-z_][A-Za-z0-9_]*)['"]\s*:""")


def _builder_sources(path: Path, names: tuple[str, ...]) -> list[str]:
    """Source of every function in ``path`` named in ``names``; fails if a name has no definition."""
    text = path.read_text()
    found = {n: [] for n in names}
    for node in ast.walk(ast.parse(text)):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name in found:
            found[node.name].append(ast.get_source_segment(text, node) or "")
    missing = [n for n, srcs in found.items() if not srcs]
    assert not missing, f"{path.name}: payload builder(s) {missing} not found (renamed? update PAYLOAD_BUILDERS)"
    return [s for srcs in found.values() for s in srcs]


def raw_producer_keys() -> set[str]:
    """Keys the MQTT simulators' payload builders and the OEM manifests send unrenamed (D-2's producers)."""
    keys: set[str] = set()
    for path, names in PAYLOAD_BUILDERS.items():
        for src in _builder_sources(path, names):
            keys |= set(_KEY.findall(src))
    for manifest in MANIFEST_DIR.glob("*.json"):
        for sig in json.loads(manifest.read_text()).get("signal_mappings", []):
            if sig.get("cms_field"):
                keys.add(sig["cms_field"])
    return keys
