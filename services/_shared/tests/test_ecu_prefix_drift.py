"""Drift guard for the DTC-prefix → ECU tables across three copies.

WHY THIS TEST EXISTS
--------------------
Three copies of the OBD-II code prefix → ECU derivation exist across two languages:

1. ``simulation_lambda._ECU_PREFIX_DEFAULT`` + ``_ECU_CODE_OVERRIDE``
   (services/simulation/lambda/simulation_lambda.py:1092, :1101)
   **AUTHORITY** — what ``_set_faults`` writes into ``faultState.ecus``, so the
   vehicle only holds entries derived from this table.

2. ``deployment/scripts/dtc_ecu._PREFIX_TO_ECU`` + ``_CODE_OVERRIDE``
   Used by synthetic dtc-history row writers (force_event, seed scripts).

3. ``modules/cms_ui/source/frontend/src/utils/dtcEcu.ts``  PREFIX_TO_ECU + CODE_OVERRIDE
   Used by the Clear DTC modal's ECU derivation.

A disagreement means the UI (or a script) derives the wrong ECU, sends
``components: ["ECU_POWERTRAIN"]`` for a P-prefix code, the vehicle clears an ECU
holding nothing, and honestly reports ``CLEARED`` while revoking nothing.

This is precisely what happened: copies 2 and 3 both mapped ``P → ECU_POWERTRAIN``
while copy 1 maps ``P → 2 → ECU_ENGINE``.  The fix is in place.  This test makes
sure it never drifts back — or drifts in any direction across the three copies.

WHAT DRIFT COSTS
----------------
For every P-prefix DTC that has no code-level override (P0420, P0171, P0300, C0035 …
the bulk of the catalog), a mismatch sends a clear to the wrong ECU.  The vehicle
reports ``CLEARED`` (it cleared an ECU that held nothing), the ``faultState`` entry
survives, and ``PresenceLoop.reconcile_fault_state()`` re-asserts the fault on the
next idle tick.  The operator sees a transient clear that silently reverts.

WHY THIS DOES NOT ``pytest.skip`` ON IMPORT FAILURE
-------------------------------------------------
See ``test_ecu_by_number.py`` docstring — same reasoning applies here.  A skip
silently removes the guard in exactly the environment that most needs it (CI, fresh
clone).  Import failure is itself a finding and is asserted, not skipped.
"""
from __future__ import annotations

import importlib
import os
import re
import sys

# --------------------------------------------------------------------------
# sys.path setup — mirrors test_ecu_by_number.py's established pattern
# --------------------------------------------------------------------------
_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", "..", ".."))
_SIM_LAMBDA_DIR = os.path.join(_REPO_ROOT, "services", "simulation", "lambda")
_OEM1_ROOT = os.path.join(_REPO_ROOT, "services", "connectors", "oem1")
_SERVICES_ROOT = os.path.join(_REPO_ROOT, "services")
_SCRIPTS_DIR = os.path.join(_REPO_ROOT, "deployment", "scripts")
_SIM_DIR = os.path.join(_REPO_ROOT, "services", "simulation")

for _p in (_REPO_ROOT, _SERVICES_ROOT, _SIM_LAMBDA_DIR, _OEM1_ROOT, _SCRIPTS_DIR, _SIM_DIR):
    if _p not in sys.path:
        sys.path.insert(0, _p)

_TS_FILE = os.path.join(
    _REPO_ROOT,
    "modules", "cms_ui", "source", "frontend", "src", "utils", "dtcEcu.ts",
)


# --------------------------------------------------------------------------
# Helpers to load each source map
# --------------------------------------------------------------------------

def _load_simulation_lambda_tables():
    """Import simulation_lambda's prefix default and code override with env stubs."""
    for key, value in (
        ("ECS_CLUSTER", "test-cluster"),
        ("WORKER_TASK_DEF",
         "arn:aws:ecs:us-west-2:111111111111:task-definition/cms-test-worker:1"),
        ("WORKER_SUBNETS", "subnet-aaa,subnet-bbb"),
        ("WORKER_SECURITY_GROUP", "sg-zzz"),
        ("SIMULATIONS_TABLE", "cms-test-simulations"),
        ("DEPLOYMENT_STAGE", "test"),
        ("AWS_REGION", "us-west-2"),
        ("AWS_DEFAULT_REGION", "us-west-2"),
        ("FWE_TASK_DEF", "cms-test-fwe-agent"),
        ("FWE_SIM_TASK_DEF", "cms-test-fwe-simulator"),
    ):
        os.environ.setdefault(key, value)

    sl = importlib.import_module("simulation_lambda")
    # Return (prefix_default as prefix→name dict, code_override as code→name dict)
    by_num = sl._ECU_BY_NUMBER  # type: ignore[attr-defined]
    prefix_raw = sl._ECU_PREFIX_DEFAULT  # type: ignore[attr-defined]   prefix → int
    override_raw = sl._ECU_CODE_OVERRIDE  # type: ignore[attr-defined]  code  → int

    prefix_to_name = {pfx: by_num[num]["name"] for pfx, num in prefix_raw.items()}
    override_to_name = {code: by_num[num]["name"] for code, num in override_raw.items()}
    return prefix_to_name, override_to_name


def _load_dtc_ecu_py():
    """Import deployment/scripts/dtc_ecu._PREFIX_TO_ECU and _CODE_OVERRIDE."""
    import dtc_ecu  # type: ignore[import]

    return dict(dtc_ecu._PREFIX_TO_ECU), dict(dtc_ecu._CODE_OVERRIDE)  # type: ignore[attr-defined]


def _parse_ts_file():
    """Parse PREFIX_TO_ECU and CODE_OVERRIDE out of dtcEcu.ts.

    The TypeScript file uses a predictable dictionary literal format:
        const PREFIX_TO_ECU: Record<string, string> = {
          P: 'ECU_ENGINE',
          ...
        };
    We extract entries using a small regex rather than a full TS parser.
    """
    assert os.path.exists(_TS_FILE), (
        f"dtcEcu.ts not found at {_TS_FILE}. "
        "This guard compares the TS copy against simulation_lambda; "
        "without the file the comparison is vacuous, so this is a failure."
    )
    text = open(_TS_FILE).read()

    def _extract_block(var_name: str) -> dict[str, str]:
        # Match  `const VAR_NAME: Record<...> = {\n  ...\n};`
        # \b after var_name is a word-boundary anchor: it ensures we match
        # PREFIX_TO_ECU exactly and NOT a prefixed variant such as
        # PREFIX_TO_ECU_LEGACY (_LEGACY starts with _, a word character, so there
        # is no word boundary between ECU and _LEGACY).  Without \b, re.search
        # finds the first const whose name *starts with* var_name, so a decoy
        # constant added before the real one would be parsed instead of the real
        # one — real drift passes invisibly.
        pattern = rf"const {var_name}\b[^=]*=\s*\{{([^}}]+)\}}"
        m = re.search(pattern, text, re.DOTALL)
        assert m, (
            f"Could not find `const {var_name}` block in {_TS_FILE}. "
            "The file structure must have changed — update the parser."
        )
        block = m.group(1)
        # Each entry looks like:  KEY: 'VALUE',  (possibly with trailing comment)
        entries = {}
        for entry_m in re.finditer(r"(\w+)\s*:\s*'([^']+)'", block):
            entries[entry_m.group(1).upper()] = entry_m.group(2)
        return entries

    prefix_map = _extract_block("PREFIX_TO_ECU")
    override_map = _extract_block("CODE_OVERRIDE")
    return prefix_map, override_map


# --------------------------------------------------------------------------
# Tests
# --------------------------------------------------------------------------

def test_simulation_lambda_tables_are_importable() -> None:
    """Asserted rather than skipped — see module docstring."""
    prefix_to_name, override_to_name = _load_simulation_lambda_tables()
    assert prefix_to_name, (
        "simulation_lambda._ECU_PREFIX_DEFAULT could not be imported or is empty. "
        "This guard compares the other copies against it; "
        "without it the comparisons below are vacuous."
    )
    assert len(override_to_name) == 8, (
        f"simulation_lambda._ECU_CODE_OVERRIDE must have exactly 8 entries; "
        f"got {len(override_to_name)}: {sorted(override_to_name)}"
    )


def test_prefix_maps_are_not_vacuous() -> None:
    """Positive control: all three prefix maps are non-empty and agree on size.

    Without this, an emptied map would make the agreement assertions below pass
    vacuously (empty set is a subset of everything).
    """
    sim_prefix, _ = _load_simulation_lambda_tables()
    py_prefix, _ = _load_dtc_ecu_py()
    ts_prefix, _ = _parse_ts_file()

    assert len(sim_prefix) == 4, (
        f"simulation_lambda prefix map expected 4 entries (P/C/B/U); "
        f"got {len(sim_prefix)}: {sorted(sim_prefix)}"
    )
    assert len(py_prefix) == 4, (
        f"dtc_ecu.py prefix map expected 4 entries; got {len(py_prefix)}: {sorted(py_prefix)}"
    )
    assert len(ts_prefix) == 4, (
        f"dtcEcu.ts PREFIX_TO_ECU expected 4 entries; got {len(ts_prefix)}: {sorted(ts_prefix)}"
    )


def test_override_maps_are_not_vacuous() -> None:
    """Positive control: all three override maps have exactly 8 entries."""
    _, sim_override = _load_simulation_lambda_tables()
    _, py_override = _load_dtc_ecu_py()
    _, ts_override = _parse_ts_file()

    for name, actual in [
        ("simulation_lambda._ECU_CODE_OVERRIDE", sim_override),
        ("dtc_ecu.py._CODE_OVERRIDE", py_override),
        ("dtcEcu.ts CODE_OVERRIDE", ts_override),
    ]:
        assert len(actual) == 8, (
            f"{name} must have exactly 8 entries; got {len(actual)}: {sorted(actual)}"
        )


def test_py_script_prefix_map_agrees_with_simulation_lambda() -> None:
    """dtc_ecu.py._PREFIX_TO_ECU matches simulation_lambda._ECU_PREFIX_DEFAULT (by name)."""
    sim_prefix, _ = _load_simulation_lambda_tables()
    py_prefix, _ = _load_dtc_ecu_py()

    sim_keys = set(sim_prefix)
    py_keys = set(py_prefix)

    assert py_keys == sim_keys, (
        f"Prefix key sets differ — dtc_ecu.py has {sorted(py_keys - sim_keys)} "
        f"that simulation_lambda lacks, and simulation_lambda has "
        f"{sorted(sim_keys - py_keys)} that dtc_ecu.py lacks."
    )
    mismatches = {
        pfx: (py_prefix[pfx], sim_prefix[pfx])
        for pfx in sim_keys & py_keys
        if py_prefix[pfx] != sim_prefix[pfx]
    }
    assert not mismatches, (
        f"dtc_ecu.py prefix→ECU disagrees with simulation_lambda "
        f"(prefix: py_value vs sim_value): {mismatches}. "
        "A mismatch means the scripts write rows targeting the wrong ECU, "
        "so clears find empty faultState and the vehicle reports CLEARED while "
        "revoking nothing."
    )


def test_ts_prefix_map_agrees_with_simulation_lambda() -> None:
    """dtcEcu.ts PREFIX_TO_ECU matches simulation_lambda._ECU_PREFIX_DEFAULT (by name)."""
    sim_prefix, _ = _load_simulation_lambda_tables()
    ts_prefix, _ = _parse_ts_file()

    sim_keys = set(sim_prefix)
    ts_keys = set(ts_prefix)

    assert ts_keys == sim_keys, (
        f"Prefix key sets differ — dtcEcu.ts has {sorted(ts_keys - sim_keys)} "
        f"that simulation_lambda lacks, and simulation_lambda has "
        f"{sorted(sim_keys - ts_keys)} that dtcEcu.ts lacks."
    )
    mismatches = {
        pfx: (ts_prefix[pfx], sim_prefix[pfx])
        for pfx in sim_keys & ts_keys
        if ts_prefix[pfx] != sim_prefix[pfx]
    }
    assert not mismatches, (
        f"dtcEcu.ts PREFIX_TO_ECU disagrees with simulation_lambda "
        f"(prefix: ts_value vs sim_value): {mismatches}. "
        "A mismatch means the Clear DTC modal targets the wrong ECU for every "
        "code with that prefix — including P0420, the code in the operator report."
    )


def test_py_script_override_map_agrees_with_simulation_lambda() -> None:
    """dtc_ecu.py._CODE_OVERRIDE matches simulation_lambda._ECU_CODE_OVERRIDE (by name)."""
    _, sim_override = _load_simulation_lambda_tables()
    _, py_override = _load_dtc_ecu_py()

    sim_keys = set(sim_override)
    py_keys = set(py_override)

    missing = sim_keys - py_keys
    extra = py_keys - sim_keys
    assert not missing and not extra, (
        f"Override key sets differ — in simulation_lambda but NOT in dtc_ecu.py: "
        f"{sorted(missing)}; in dtc_ecu.py but NOT in simulation_lambda: {sorted(extra)}."
    )
    mismatches = {
        code: (py_override[code], sim_override[code])
        for code in sim_keys & py_keys
        if py_override[code] != sim_override[code]
    }
    assert not mismatches, (
        f"dtc_ecu.py code override disagrees with simulation_lambda "
        f"(code: py_value vs sim_value): {mismatches}."
    )


def test_ts_override_map_agrees_with_simulation_lambda() -> None:
    """dtcEcu.ts CODE_OVERRIDE matches simulation_lambda._ECU_CODE_OVERRIDE (by name)."""
    _, sim_override = _load_simulation_lambda_tables()
    _, ts_override = _parse_ts_file()

    sim_keys = set(sim_override)
    ts_keys = set(ts_override)

    missing = sim_keys - ts_keys
    extra = ts_keys - sim_keys
    assert not missing and not extra, (
        f"Override key sets differ — in simulation_lambda but NOT in dtcEcu.ts: "
        f"{sorted(missing)}; in dtcEcu.ts but NOT in simulation_lambda: {sorted(extra)}."
    )
    mismatches = {
        code: (ts_override[code], sim_override[code])
        for code in sim_keys & ts_keys
        if ts_override[code] != sim_override[code]
    }
    assert not mismatches, (
        f"dtcEcu.ts CODE_OVERRIDE disagrees with simulation_lambda "
        f"(code: ts_value vs sim_value): {mismatches}."
    )
