// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Readable names for the diagnostic routines in the routine catalog.
 *
 * Keyed by the catalog's `routine_id` in `services/_shared/routine_catalog.py`
 * (every `_r("<id>", ...)` entry). The server sends only the id, and the
 * Diagnostics tab showed it as-is ("Run lamp_self_check"); this table is what
 * the tab shows instead. Issue 2026-11-10-cms-diagnostics-routine-raw-ids.
 *
 * `routine_names.test.ts` reads the Python catalog and fails if an id is added
 * there without a name here, or a name here has no catalog entry. Same pattern as
 * `ecu_names.ts`: a frontend label table kept aligned with a Python source.
 *
 * Ids stay the keys for everything else (test ids, the POST body, renderers).
 * Only on-screen copy uses the name.
 */
export const ROUTINE_NAMES: Readonly<Record<string, string>> = {
  abs_pump_cycle: 'ABS pump cycle',
  brake_bleed_sequence: 'Brake bleed sequence',
  cell_balance_check: 'Cell balance check',
  charge_port_lock_test: 'Charge port lock test',
  dpf_regeneration: 'DPF regeneration',
  evap_leak_test: 'EVAP leak test',
  evap_purge: 'EVAP purge',
  generator_output_test: 'Generator output test',
  glow_plug_test: 'Glow plug test',
  injector_balance_test: 'Injector balance test',
  lamp_self_check: 'Lamp self-check',
  mode_transition_test: 'Hybrid mode transition test',
  o2_heater_check: 'O2 sensor heater check',
  pack_isolation_test: 'Battery pack isolation test',
  reductant_dosing_cycle: 'Reductant dosing cycle',
  steering_angle_calibration: 'Steering angle calibration',
  thermal_prime: 'Battery thermal priming',
  throttle_body_adaptation: 'Throttle body adaptation',
};

const ABBREVIATIONS: Readonly<Record<string, string>> = {
  abs: 'ABS',
  dpf: 'DPF',
  ecu: 'ECU',
  evap: 'EVAP',
  hv: 'HV',
  o2: 'O2',
};

/**
 * The name to show for a routine id.
 *
 * A catalog id gets its name from `ROUTINE_NAMES`. An id the table doesn't know
 * (a catalog entry added on the server before the UI catches up) is turned into
 * words rather than shown raw: underscores become spaces, the first letter is
 * capitalised and known abbreviations are upper-cased (`foo_ecu_test` →
 * "Foo ECU test"). An empty or missing id returns `fallback`.
 */
export function routineDisplayName(routineId: string | null | undefined, fallback = 'Routine'): string {
  if (!routineId) return fallback;
  const known = ROUTINE_NAMES[routineId];
  if (known) return known;
  const words = routineId
    .split(/[_\s]+/)
    .filter(Boolean)
    .map(w => ABBREVIATIONS[w.toLowerCase()] ?? w.toLowerCase());
  if (words.length === 0) return fallback;
  const [first, ...rest] = words;
  const head = first === first.toUpperCase() ? first : first.charAt(0).toUpperCase() + first.slice(1);
  return [head, ...rest].join(' ');
}
