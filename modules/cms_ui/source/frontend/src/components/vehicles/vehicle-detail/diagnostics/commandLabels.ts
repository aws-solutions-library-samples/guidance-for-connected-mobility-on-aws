// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Words for a diagnostic command row in the session detail's "Routine results".
 *
 * The commands API sends a command type (`read_dtcs`), an enum status
 * (`SUCCEEDED`) and an ISO time. The card showed them as sent:
 * "read_dtcs → SUCCEEDED (11/12/2026, 9:11:34 AM)". These helpers give
 * "Fault scan: succeeded, 9:11:34 AM" instead.
 * Issue 2026-11-12-fleet-console-raw-labels.
 */

import { routineDisplayName } from '../routine_names';

/**
 * Command types that are a fault scan. Only `read_dtcs`: it is the one type whose
 * stored results `sovdRow.summarizeScanRow` reads (review cycle 1 W1).
 */
export const SCAN_COMMAND_TYPES: ReadonlySet<string> = new Set(['read_dtcs']);

/**
 * Statuses of a command the vehicle hasn't answered yet. The "no explanation"
 * warning would claim an answer, so it is not shown for these (review cycle 1).
 */
export const IN_FLIGHT_STATUSES: ReadonlySet<string> = new Set(['SENT', 'PROGRESS', 'IN_PROGRESS', 'PENDING']);

const COMMAND_NAMES: Readonly<Record<string, string>> = {
  read_dtcs: 'Fault scan',
  sovd_read_dtcs: 'Fault scan',
  clear_dtcs: 'Fault clear',
  sovd_clear_dtcs: 'Fault clear',
  read_freeze_frames: 'Freeze frame read',
  read_data: 'Live data read',
  read_identity: 'Identity read',
  run_routine: 'Routine',
};

const STATUS_WORDS: Readonly<Record<string, string>> = {
  SUCCEEDED: 'succeeded',
  PARTIAL: 'partly answered',
  FAILED: 'failed',
  TIMEOUT: 'timed out',
  TIMED_OUT: 'timed out',
  RATE_LIMITED: 'not run',
  SENT: 'sent, waiting for the vehicle',
  PROGRESS: 'in progress',
  IN_PROGRESS: 'in progress',
  REFUSED_NO_VEHICLE_STATE: 'refused, no vehicle state',
  PRECONDITION_FAILED_MOVING: 'refused, the vehicle was moving',
  UNKNOWN: 'status unknown',
};

export interface CommandLabelInput {
  routineId?: string;
  commandType?: string;
  type?: string;
}

/** The name of what ran: a routine's name, else the command type's ("Fault scan"). */
export function commandDisplayName(cmd: CommandLabelInput): string {
  if (cmd.routineId) return routineDisplayName(cmd.routineId);
  const commandType = cmd.commandType ?? cmd.type;
  if (!commandType) return 'Command';
  return COMMAND_NAMES[commandType] ?? routineDisplayName(commandType, 'Command');
}

/** True when the row is a fault scan (no routine id, a scan command type). */
export function isScanCommand(cmd: CommandLabelInput): boolean {
  if (cmd.routineId) return false;
  const commandType = cmd.commandType ?? cmd.type;
  return commandType !== undefined && SCAN_COMMAND_TYPES.has(commandType);
}

/** A status in words, lower case ("succeeded"). An unknown enum becomes its words. */
export function commandStatusWord(status: string | null | undefined): string {
  if (!status) return STATUS_WORDS.UNKNOWN;
  const known = STATUS_WORDS[status];
  if (known) return known;
  const words = status.split(/[_\s]+/).filter(Boolean).join(' ').toLowerCase();
  return words || STATUS_WORDS.UNKNOWN;
}

/**
 * Local time of a row: the time alone on the viewer's today ("9:11:34 AM"), with the
 * date otherwise ("Nov 11, 9:11:34 AM"; the year too when it isn't this year).
 * An unparseable value is returned as is; an empty one gives ''.
 */
export function commandTimeLabel(iso: string | null | undefined, now: Date = new Date()): string {
  if (!iso) return '';
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  const sameDay =
    d.getFullYear() === now.getFullYear() &&
    d.getMonth() === now.getMonth() &&
    d.getDate() === now.getDate();
  if (sameDay) return d.toLocaleTimeString();
  return d.toLocaleString(undefined, {
    ...(d.getFullYear() === now.getFullYear() ? {} : { year: 'numeric' }),
    month: 'short',
    day: 'numeric',
    hour: 'numeric',
    minute: '2-digit',
    second: '2-digit',
  });
}
