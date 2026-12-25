// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Resolve which diagnostic ECU a DTC belongs to, for `clear_dtcs` / `read_dtcs`.
 *
 * Why this exists
 * ---------------
 * `POST /api/commands/{vehicleId}` takes `components: [<ecu>]`, and the vehicle
 * validates that name against its diagnostic address table. A `dtc-history` row
 * with no `ecu` attribute used to become the literal string `'UNKNOWN'`, which no
 * vehicle has — so every clear failed with
 * `FAILED — Unknown components: ['UNKNOWN']`.
 *
 * Measured on staging 2026-09-29: **179 of 179 ACTIVE rows carry no `ecu`**, across
 * every producer (legacy/seeded 105, `oem1-uds-dtc` 41,
 * `flink-maintenance-processor` 30, `fwe-uds-dtc` 2, a CVX live-check 1). So the
 * absent case is not an edge case, it is all of them — refusing to act without an
 * `ecu` would block every clear in the platform. Deriving the ECU is what makes
 * Clear DTC work at all.
 * See `issues/2026-09-29-dtc-clear-fails-for-ecu-less-dtc-and-ui-reports-success/`.
 *
 * Why the code prefix is a sound source
 * -------------------------------------
 * It is the platform's own convention, not a guess invented here:
 *   - `realtime_telemetry_simulator.py` (~line 1518) dispatches on
 *     `dtc_code[0]` — "P / U codes → engine/powertrain domain, C codes → chassis,
 *     B codes → body".
 *   - `force_event._infer_system()` derives the row's `system` field from the same
 *     prefix.
 * The `system` field present on most rows is therefore *already* this derivation;
 * this maps one step further, to the address that answers a UDS clear.
 *
 * Preferring a wildcard (`'*'`, which the vehicle does accept for `clear_dtcs`) was
 * rejected: it clears every DTC on all nine ECUs, so an operator clearing one code
 * would silently clear unrelated faults.
 *
 * Duplication note
 * ----------------
 * `deployment/scripts/dtc_ecu.py` holds the same prefix table for the Python
 * writers. Two copies in two languages is a drift risk, tracked in the issue as a
 * follow-up to serve the mapping from the backend instead. `ECU_NAMES_FOR_TEST` is
 * exported so a test can pin this side; the Python side is pinned against
 * `ecu_vocabulary_map.ALL_SIDECAR_ECU_NAMES`.
 */

/** The nine diagnostic ECU addresses. Mirrors `ALL_SIDECAR_ECU_NAMES`. */
export const ECU_NAMES_FOR_TEST = [
  'ECU_BRAKE',
  'ECU_ENGINE',
  'ECU_POWERTRAIN',
  'ECU_PCM',
  'ECU_COMM',
  'ECU_BATTERY_HV',
  'ECU_BATTERY_12V',
  'ECU_EVAP',
  'ECU_BODY',
] as const;

/**
 * OBD-II code prefix → owning diagnostic ECU.
 *
 * Mirrors `simulation_lambda._ECU_PREFIX_DEFAULT` (services/simulation/lambda/simulation_lambda.py:1092).
 * That table is the AUTHORITY — it is what `_set_faults` writes into `faultState.ecus`, so the
 * vehicle only holds entries keyed by numbers derived from this table. A mismatch means the clear
 * modal targets an ECU holding nothing and the vehicle reports CLEARED while revoking nothing.
 *
 * P → ECU_ENGINE (ECU number 2), not ECU_POWERTRAIN (3).  ECU_POWERTRAIN only appears for codes
 * in CODE_OVERRIDE whose real subsystem is the transmission/powertrain control, not the base
 * P-prefix default.
 */
const PREFIX_TO_ECU: Record<string, string> = {
  P: 'ECU_ENGINE',    // was ECU_POWERTRAIN — wrong; simulation_lambda._ECU_PREFIX_DEFAULT['P'] = 2 = ECU_ENGINE
  C: 'ECU_BRAKE',
  B: 'ECU_BODY',
  U: 'ECU_COMM',
};

/**
 * Code-level overrides — mirrors `simulation_lambda._ECU_CODE_OVERRIDE` (simulation_lambda.py:1101).
 * Exactly 8 entries. These take precedence over PREFIX_TO_ECU.
 *
 * MAINTENANCE: any change to `_ECU_CODE_OVERRIDE` in simulation_lambda MUST be reflected here
 * AND in `deployment/scripts/dtc_ecu.py._CODE_OVERRIDE`.  The drift test
 * `services/_shared/tests/test_ecu_prefix_drift.py` enforces this.
 */
const CODE_OVERRIDE: Record<string, string> = {
  P0700: 'ECU_POWERTRAIN',   // transmission, distinct from engine → ECU_POWERTRAIN (ECU 3)
  P0606: 'ECU_PCM',          // PCM processor fault → ECU_PCM (ECU 4)
  P0607: 'ECU_PCM',          // pairs P0606 — both control-module faults → ECU_PCM
  P0A80: 'ECU_BATTERY_HV',   // HV battery thermal → ECU_BATTERY_HV (ECU 6)
  P0562: 'ECU_BATTERY_12V',  // 12V battery low → ECU_BATTERY_12V (ECU 7)
  P0620: 'ECU_BATTERY_12V',  // pairs P0562 — generator/charge circuit → ECU_BATTERY_12V
  P0442: 'ECU_EVAP',         // EVAP small leak → ECU_EVAP (ECU 8)
  P205B: 'ECU_EVAP',         // pairs P0442 — DEF/SCR emissions aftertreatment → ECU_EVAP
};

/**
 * Unrecognised prefix. `ECU_PCM` is a real, resolvable address — chosen over
 * `'UNKNOWN'` precisely because an unresolvable placeholder is what guaranteed
 * failure before.
 */
const FALLBACK_ECU = 'ECU_PCM';

/**
 * The component to send for a DTC.
 *
 * Prefers the row's own `ecu` when it has one, so a producer that records the real
 * address always wins over the derivation. Never returns `'UNKNOWN'` or an empty
 * string — the caller can always send the result.
 */
export function resolveClearComponent(dtc: { code?: string; ecu?: string }): string {
  const explicit = typeof dtc.ecu === 'string' ? dtc.ecu.trim() : '';
  // 'UNKNOWN' is excluded explicitly: rows written by the old fallback may carry it
  // persisted, and echoing it back would reproduce the original failure.
  if (explicit && explicit !== 'UNKNOWN') return explicit;

  const code = (dtc.code ?? '').trim().toUpperCase();
  // Check code-level overrides first — explicit mapping wins over the prefix default,
  // mirroring simulation_lambda._ECU_CODE_OVERRIDE → _ECU_PREFIX_DEFAULT precedence.
  if (code && Object.prototype.hasOwnProperty.call(CODE_OVERRIDE, code)) return CODE_OVERRIDE[code]!;
  const prefix = code.charAt(0);
  return PREFIX_TO_ECU[prefix] ?? FALLBACK_ECU;
}
