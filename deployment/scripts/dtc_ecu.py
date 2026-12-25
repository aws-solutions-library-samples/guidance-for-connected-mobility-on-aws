#!/usr/bin/env python3
"""ECU resolution for legacy dtc-history rows and remaining direct writers.

Why this module exists
----------------------
A ``cms-{stage}-storage-dtc-history`` row with no ``ecu`` attribute **cannot be
cleared from the UI**. The Clear DTC modal sends ``components: [<ecu>]`` to
``POST /api/commands/{vehicleId}``, the sidecar validates that name against its
diagnostic address table, and an absent ECU used to become the literal string
``'UNKNOWN'`` — which no vehicle has, so the clear failed every time with
``FAILED — Unknown components: ['UNKNOWN']``.

Every synthetic writer in this repo previously omitted ``ecu``
(``force_event.py``, ``seed_vsa_demo_events.py``, ``seed_meridian_owner_data.py``),
so every synthetic DTC was unclearable. See
``issues/2026-09-29-dtc-clear-fails-for-ecu-less-dtc-and-ui-reports-success/``.

Role after spec 2026-09-29-dtc-clear-and-injection-truth-model (§ D-2)
-----------------------------------------------------------------------
``force_event.py`` now injects via ``PUT /api/simulation/vehicle/{id}/faults``,
which enforces ECU resolution server-side. This module is no longer involved in
the default injection path.

It is still needed for:
  * **Legacy-row read-time fallback** (spec § D-3, "Explicitly NOT backfilling"):
    the 946 existing rows carry no ``ecu``, so the frontend and any query that
    derives an ECU for display or for the old PATCH clear derives it here.
    ``_PREFIX_TO_ECU`` and ``_CODE_OVERRIDE`` are the derivation — they are a
    **read-time computation**, not persisted data. Do NOT persist the result onto
    rows; that would launder a guess into data.
  * **Remaining direct writers** (backfill / migration scripts, ``seed_meridian_owner_data.py``,
    ``seed_vsa_demo_events.py``) that write rows outside the ``/faults`` endpoint.
  * ``force_event._fire_direct_ddb`` — the documented escape hatch for backfills.

Paired copies
-------------
``_PREFIX_TO_ECU`` and ``_CODE_OVERRIDE`` are copied in two other places:

1. **``simulation_lambda._ECU_PREFIX_DEFAULT`` / ``_ECU_CODE_OVERRIDE``**
   (``services/simulation/lambda/simulation_lambda.py:1092, :1101``) —
   the **authority**: what ``_set_faults`` writes into ``faultState.ecus``.

2. **``modules/cms_ui/source/frontend/src/utils/dtcEcu.ts``** — the frontend
   copy that drives the Clear DTC modal's ECU derivation.

The drift guard at ``services/_shared/tests/test_ecu_prefix_drift.py`` asserts all
three copies agree in both directions on every prefix and every override code.
Any change here MUST keep both copies in sync; the guard is the enforcement
mechanism (it does NOT skip on import failure — see its module docstring).

Source of truth
---------------
The 9 valid diagnostic ECU names come from
``services/simulation/ecu_vocabulary_map.ALL_SIDECAR_ECU_NAMES``, which already
carries a parity guard against ``realtime_telemetry_simulator._SIDECAR_ECU_MAP``
(``deployment/scripts/tests/test_ecu_vocabulary_map.py``, DX20). This module
**imports** that set rather than restating it — a fourth hardcoded copy is exactly
how the vocabularies drift, and C11 of the diagnostics spec forbids renaming
either one.
"""
from __future__ import annotations

import os
import sys
from typing import FrozenSet

_HERE = os.path.dirname(os.path.abspath(__file__))
_REPO_ROOT = os.path.abspath(os.path.join(_HERE, "..", ".."))
_SIM_DIR = os.path.join(_REPO_ROOT, "services", "simulation")

if _SIM_DIR not in sys.path:
    sys.path.insert(0, _SIM_DIR)

from ecu_vocabulary_map import ALL_SIDECAR_ECU_NAMES  # noqa: E402

VALID_ECU_NAMES: FrozenSet[str] = ALL_SIDECAR_ECU_NAMES

# OBD-II code prefix → diagnostic ECU. Deliberately mirrors the prefix→system
# mapping that `force_event._infer_system` already applies (P/C/B/U), so a row's
# `system` and `ecu` cannot disagree about which domain the fault belongs to.
#
# AUTHORITY: `simulation_lambda._ECU_PREFIX_DEFAULT` (simulation_lambda.py:1092).
# That is what `_set_faults` writes into `faultState.ecus`, keyed by ECU number.
# A mismatch means a clear targets an ECU holding nothing and the vehicle reports
# CLEARED while revoking nothing.
#
#   P powertrain  → ECU_ENGINE   (ECU 2; NOT ECU_POWERTRAIN — that is ECU 3 only for
#                                 codes in _CODE_OVERRIDE whose subsystem is the
#                                 transmission/powertrain control module itself)
#   C chassis     → ECU_BRAKE    (chassis faults are brake/ABS on this platform)
#   B body        → ECU_BODY
#   U network     → ECU_COMM
_PREFIX_TO_ECU = {
    "P": "ECU_ENGINE",    # was ECU_POWERTRAIN (wrong); simulation_lambda._ECU_PREFIX_DEFAULT['P'] = 2 = ECU_ENGINE
    "C": "ECU_BRAKE",
    "B": "ECU_BODY",
    "U": "ECU_COMM",
}

# Code-level overrides — mirrors simulation_lambda._ECU_CODE_OVERRIDE (simulation_lambda.py:1101).
# Exactly 8 entries.  These take precedence over _PREFIX_TO_ECU.
#
# MAINTENANCE: any change here MUST be reflected in simulation_lambda._ECU_CODE_OVERRIDE
# AND in modules/cms_ui/source/frontend/src/utils/dtcEcu.ts CODE_OVERRIDE.
# The drift guard at services/_shared/tests/test_ecu_prefix_drift.py enforces this.
_CODE_OVERRIDE = {
    "P0700": "ECU_POWERTRAIN",   # transmission, distinct from engine → ECU_POWERTRAIN (ECU 3)
    "P0606": "ECU_PCM",          # PCM processor fault → ECU_PCM (ECU 4)
    "P0607": "ECU_PCM",          # pairs P0606 — both control-module faults → ECU_PCM
    "P0A80": "ECU_BATTERY_HV",   # HV battery thermal → ECU_BATTERY_HV (ECU 6)
    "P0562": "ECU_BATTERY_12V",  # 12V battery low → ECU_BATTERY_12V (ECU 7)
    "P0620": "ECU_BATTERY_12V",  # pairs P0562 — generator/charge circuit → ECU_BATTERY_12V
    "P0442": "ECU_EVAP",         # EVAP small leak → ECU_EVAP (ECU 8)
    "P205B": "ECU_EVAP",         # pairs P0442 — DEF/SCR emissions aftertreatment → ECU_EVAP
}

# Where an unrecognised prefix lands. ECU_PCM is the general-purpose powertrain
# control module and is a real, resolvable address — chosen over raising so a
# seeding run is never blocked, and over 'UNKNOWN' because an unresolvable
# placeholder is what made these rows unclearable in the first place.
_FALLBACK_ECU = "ECU_PCM"


class EcuRequired(ValueError):
    """A dtc-history row was built without a resolvable ``ecu``."""


def infer_ecu(dtc_code: str) -> str:
    """Map an OBD-II code to the diagnostic ECU that owns it.

    Always returns a name in :data:`VALID_ECU_NAMES` — never ``'UNKNOWN'``, never
    an empty string. A caller can write the result straight onto a dtc-history row
    and the Clear DTC path will resolve it.

    Mirrors the derivation in ``simulation_lambda._resolve_ecu_from_code``:
    1. Check ``_CODE_OVERRIDE`` — explicit code mapping wins.
    2. Look up the SAE prefix (first character) in ``_PREFIX_TO_ECU``.
    3. Fall back to ``_FALLBACK_ECU`` for an unrecognised prefix.
    """
    normalized = (dtc_code or "").strip().upper()
    if normalized and normalized in _CODE_OVERRIDE:
        return _CODE_OVERRIDE[normalized]
    prefix = normalized[:1]
    ecu = _PREFIX_TO_ECU.get(prefix, _FALLBACK_ECU)
    # Defensive: the mapping's values are asserted against the canonical set by
    # test_dtc_ecu_required.py, so this only fires if someone edits the table
    # above without running the tests.
    if ecu not in VALID_ECU_NAMES:  # pragma: no cover
        raise EcuRequired(
            f"_PREFIX_TO_ECU maps {prefix!r} to {ecu!r}, which is not in "
            f"ALL_SIDECAR_ECU_NAMES. The vocabularies have drifted."
        )
    return ecu


def require_ecu(item: dict) -> dict:
    """Assert a dtc-history item carries a resolvable ``ecu``; return it unchanged.

    Call this immediately before ``put_item`` in any synthetic writer. Raises
    rather than silently repairing, because a writer that forgot the field should
    be fixed at the call site — a silent default is how the original defect spread
    across three scripts without anyone noticing.
    """
    ecu = item.get("ecu")
    if not isinstance(ecu, str) or not ecu.strip():
        raise EcuRequired(
            f"dtc-history row for code={item.get('code')!r} has no 'ecu'. "
            f"A row without one cannot be cleared from the UI. "
            f"Use infer_ecu(code) or pass an explicit name from {sorted(VALID_ECU_NAMES)}."
        )
    if ecu not in VALID_ECU_NAMES:
        raise EcuRequired(
            f"dtc-history row for code={item.get('code')!r} has ecu={ecu!r}, which is "
            f"not a diagnostic ECU. The vehicle will reject a clear against it. "
            f"Valid: {sorted(VALID_ECU_NAMES)}."
        )
    return item
