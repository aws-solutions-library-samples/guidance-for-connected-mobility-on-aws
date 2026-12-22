# SPDX-License-Identifier: Apache-2.0
"""
ECU name → stringified ECU number reverse lookup.

WHY THIS EXISTS
---------------
The commands Lambda deploy bundle (services/commands/) needs to resolve SOVD
response ECU names ("ECU_ENGINE") to the stringified ECU numbers used as keys
in faultState.ecus ("2").  The authoritative source for the name↔number
relationship is simulation_lambda._ECU_BY_NUMBER
(services/simulation/lambda/simulation_lambda.py:1064), but that file is NOT
in the commands Lambda deploy bundle — its import dependencies (protobuf, ECS
env vars) are not available there.

The commands Lambda bundle DOES include services/_shared/ (overlaid by
_bundle_commands_lambda() in deployment/stacks/commands_stack.py), so this
module is importable as `_shared.ecu_by_number` from command_response_handler.

SOURCE-OF-TRUTH NOTE
--------------------
simulation_lambda._ECU_BY_NUMBER is the AUTHORITATIVE definition (int → name/req/resp).
This module encodes the reverse index (name → str(int)) DERIVED from it.

Derivation (reproduce to verify, do not hand-edit the mapping):
    {v["name"]: str(k) for k, v in _ECU_BY_NUMBER.items()}

This is a THIRD encoding of the ECU vocabulary (after _ECU_BY_NUMBER and
_SIDECAR_ECU_MAP).  It is accepted by the spec (FG2.2 Accept: "through the
authoritative _ECU_BY_NUMBER mapping … or a shared import of it") because:
  - It does NOT copy req/resp/target — only the name↔number relationship
  - It is in _shared/ so it is co-deployed with every Lambda that needs it
  - Consolidation path: simulation_lambda.py should eventually import from
    here, eliminating that copy and leaving exactly one source of truth

MAINTENANCE RULE
----------------
Any addition to simulation_lambda._ECU_BY_NUMBER MUST be reflected here.
A new ECU omitted from ECU_NAME_TO_NUM_STR causes the clear-revocation path to
silently no-op for that ECU — the exact defect class this spec was written to
close (spec 2026-09-29-dtc-clear-and-injection-truth-model § Context).

DX20 (deployment/scripts/tests/test_ecu_vocabulary_map.py) already enforces
agreement between _ECU_BY_NUMBER and _SIDECAR_ECU_MAP; extend that test if a
new ECU is added, or add a companion test in services/_shared/tests/ that
asserts ECU_NAME_TO_NUM_STR.keys() == {v["name"] for v in _ECU_BY_NUMBER.values()}.
"""

from __future__ import annotations

# ECU name (SOVD response component key) → stringified ECU number (faultState.ecus key).
#
# simulation_lambda._set_faults writes:  ecus[str(ecu_num)] = {...}  (simulation_lambda.py:3209)
# SOVD response carries the ECU name:    components: {"ECU_ENGINE": {"status": "CLEARED"}}
# faultState stores the number string:   faultState.ecus["2"]  = {"req": ..., "dtcs": [...]}
#
# Derived from simulation_lambda._ECU_BY_NUMBER (the authoritative mapping at :1064):
#   _ECU_BY_NUMBER[1] = {"name": "ECU_BRAKE",      ...}   →  "ECU_BRAKE":       "1"
#   _ECU_BY_NUMBER[2] = {"name": "ECU_ENGINE",     ...}   →  "ECU_ENGINE":      "2"
#   _ECU_BY_NUMBER[3] = {"name": "ECU_POWERTRAIN", ...}   →  "ECU_POWERTRAIN":  "3"
#   _ECU_BY_NUMBER[4] = {"name": "ECU_PCM",        ...}   →  "ECU_PCM":         "4"
#   _ECU_BY_NUMBER[5] = {"name": "ECU_COMM",       ...}   →  "ECU_COMM":        "5"
#   _ECU_BY_NUMBER[6] = {"name": "ECU_BATTERY_HV", ...}   →  "ECU_BATTERY_HV":  "6"
#   _ECU_BY_NUMBER[7] = {"name": "ECU_BATTERY_12V",...}   →  "ECU_BATTERY_12V": "7"
#   _ECU_BY_NUMBER[8] = {"name": "ECU_EVAP",       ...}   →  "ECU_EVAP":        "8"
#   _ECU_BY_NUMBER[9] = {"name": "ECU_BODY",       ...}   →  "ECU_BODY":        "9"
ECU_NAME_TO_NUM_STR: dict[str, str] = {
    "ECU_BRAKE":       "1",
    "ECU_ENGINE":      "2",
    "ECU_POWERTRAIN":  "3",
    "ECU_PCM":         "4",
    "ECU_COMM":        "5",
    "ECU_BATTERY_HV":  "6",
    "ECU_BATTERY_12V": "7",
    "ECU_EVAP":        "8",
    "ECU_BODY":        "9",
}
