/**
 * ECU name constants for the SOVD Read-DTCs selector.
 *
 * Aligned with `_SIDECAR_ECU_MAP` in
 * `services/simulation/realtime_telemetry_simulator.py` (lines 391-399),
 * which is a READ-ONLY copy of `_ECU_BY_NUMBER` in
 * `services/simulation/lambda/simulation_lambda.py` (line 715).
 *
 * Do NOT add, remove, or rename entries without updating those Python
 * constants; the SOVD sidecar routes requests by these exact string keys.
 */

export interface EcuOption {
  /** String key used in `components[]` of the SOVD read_dtcs payload. */
  value: string;
  /**
   * Name shown on screen (ECU select, scan progress, freeze-frame cards). The name
   * only: "Brake", not "Brake (ECU_BRAKE)" (issue 2026-11-12-fleet-console-raw-labels).
   */
  label: string;
}

/** Ordered list of the 9 ECUs the sidecar supports, in CAN-ID order. */
export const ECU_OPTIONS: EcuOption[] = [
  { value: 'ECU_BRAKE',       label: 'Brake' },
  { value: 'ECU_ENGINE',      label: 'Engine' },
  { value: 'ECU_POWERTRAIN',  label: 'Powertrain' },
  { value: 'ECU_PCM',         label: 'PCM' },
  { value: 'ECU_COMM',        label: 'Communications' },
  { value: 'ECU_BATTERY_HV',  label: 'HV Battery' },
  { value: 'ECU_BATTERY_12V', label: '12V Battery' },
  { value: 'ECU_EVAP',        label: 'EVAP' },
  { value: 'ECU_BODY',        label: 'Body' },
];

/** Set of valid ECU string values, for O(1) membership tests. */
export const ECU_VALUE_SET: ReadonlySet<string> = new Set(ECU_OPTIONS.map(e => e.value));

/**
 * Manifest-vocabulary ECU label table.
 *
 * Aligned with the model manifests' `ecus[]` in
 * `deployment/scripts/seed_model_manifests.py`, which name the 9 ECUs
 * by their manifest key (TCU, BMS, VCU, BCM, ADAS, IVI, GW, CCU, ECM); each
 * car's identity check reads its own model's ECUs (`_IDENTITY_ECU_HW` in
 * `services/simulation/realtime_telemetry_simulator.py` holds hardware versions).
 * Also cross-referenced against `ecu_vocabulary_map.py`
 * (`MODEL_ECU_TO_SIDECAR` and `NOT_REMOTELY_DIAGNOSABLE_REASON`), which
 * maps these manifest keys to their sidecar counterparts for reachability
 * resolution. The frontend renders labels received from the server; it
 * never re-derives reachability (F22 Decision 2).
 *
 * Do NOT add entries here without updating the Python source files above;
 * do NOT add a second module for this vocabulary (C11 / F18 precedent).
 */
export const MANIFEST_ECU_LABELS: Readonly<Record<string, string>> = {
  'TCU':  'Telematics Control Unit',
  'BMS':  'Battery Management System',
  'VCU':  'Vehicle Control Unit',
  'BCM':  'Body Control Module',
  'ADAS': 'Advanced Driver Assistance System',
  'IVI':  'In-Vehicle Infotainment',
  'GW':   'Gateway',
  'CCU':  'Charging Control Unit',
  'ECM':  'Engine Control Module',
} as const;
