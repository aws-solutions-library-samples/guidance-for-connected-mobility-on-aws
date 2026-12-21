// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * The console's name for an ECU key in a vehicle's `faultState.ecus` (and the injectable
 * list's numeric `ecu`): "ECU2".
 *
 * The keys are labels, not numbers: both `"2"` and `"ECU2"` exist on live vehicle rows, so
 * prefixing every key with "ECU" printed "ECUECU2" on the injected-faults panel
 * (issue 2026-11-12-console-api-identity-fields).
 */
export function faultEcuLabel(key: string | number): string {
  const s = String(key).trim();
  const m = /^ecu[\s_-]*(.+)$/i.exec(s);
  return `ECU${m ? m[1] : s}`;
}
