// SPDX-License-Identifier: Apache-2.0
//
// freezeFrameLabels — human-readable names for OBD/SOVD freeze-frame signal keys.
//
// Used by SessionDetailView (ECU & freeze frames section) and VehicleDTCsTable
// (freeze-frame panel).  An unknown signal key falls back to the raw key name.

import { formatWithUnit } from '@/utils/units';

/** Map of SOVD/OBD signal key → display label. */
export const FREEZE_FRAME_LABELS: Readonly<Record<string, string>> = {
  engineRpm: 'Engine speed',
  coolantTemp: 'Coolant temperature',
  vehicleSpeed: 'Vehicle speed',
  engineLoad: 'Engine load',
  throttlePosition: 'Throttle position',
  fuelTrim: 'Fuel trim',
  wheelSpeedFrontLeft: 'Wheel speed, left front',
  wheelSpeedFrontRight: 'Wheel speed, right front',
  wheelSpeedRearLeft: 'Wheel speed, left rear',
  wheelSpeedRearRight: 'Wheel speed, right rear',
  brakePressure: 'Brake pressure',
  motorSpeed: 'Motor speed',
  hvBatteryVoltage: 'High-voltage battery voltage',
  lvBatteryVoltage: '12 V battery voltage',
  stateOfCharge: 'State of charge',
};

/**
 * Signals in a stable order: the label map's order, then unlabelled names alphabetically.
 * A stored freeze frame is a DynamoDB map, whose key order isn't guaranteed.
 */
export function sortFreezeFrameSignals<T>(entries: Array<[string, T]>): Array<[string, T]> {
  const order = Object.keys(FREEZE_FRAME_LABELS);
  const rank = (k: string) => { const i = order.indexOf(k); return i === -1 ? order.length : i; };
  return [...entries].sort(([a], [b]) => rank(a) - rank(b) || a.localeCompare(b));
}

/**
 * Map a unit string to its display form.
 * `degC` renders as `°C`; all other units render as-is.
 */
export function formatFreezeFrameUnit(unit: string): string {
  return unit === 'degC' ? '°C' : unit;
}

/**
 * One freeze-frame value as screen text. Speeds go through utils/units.ts like every other
 * CMS screen (stored km/h, shown in mph: user decision 2026-10-01); `degC` reads `°C`.
 */
export function formatFreezeFrameValue(value: unknown, unit: string | null | undefined): string {
  return formatWithUnit(value, formatFreezeFrameUnit(unit ?? ''));
}
