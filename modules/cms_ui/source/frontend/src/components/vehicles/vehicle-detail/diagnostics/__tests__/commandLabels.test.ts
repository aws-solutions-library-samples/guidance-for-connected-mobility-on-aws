// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Words for a session detail's routine-result row
// (issue 2026-11-12-fleet-console-raw-labels).

import { describe, it, expect } from 'vitest';
import {
  commandDisplayName,
  commandStatusWord,
  commandTimeLabel,
  isScanCommand,
} from '../commandLabels';

describe('commandDisplayName', () => {
  it('names a scan "Fault scan", from commandType or type', () => {
    expect(commandDisplayName({ commandType: 'read_dtcs' })).toBe('Fault scan');
    expect(commandDisplayName({ type: 'read_dtcs' })).toBe('Fault scan');
    expect(commandDisplayName({ commandType: 'sovd_read_dtcs' })).toBe('Fault scan');
  });

  it('uses the routine name when the row has a routine id', () => {
    expect(commandDisplayName({ routineId: 'lamp_self_check', commandType: 'run_routine' })).toBe('Lamp self-check');
  });

  it('names the other command types in words', () => {
    expect(commandDisplayName({ commandType: 'clear_dtcs' })).toBe('Fault clear');
    expect(commandDisplayName({ commandType: 'read_identity' })).toBe('Identity read');
    expect(commandDisplayName({ commandType: 'run_routine' })).toBe('Routine');
  });

  it('turns an unknown command type into words, never the raw id', () => {
    expect(commandDisplayName({ commandType: 'some_new_ecu_cmd' })).toBe('Some new ECU cmd');
    expect(commandDisplayName({})).toBe('Command');
  });
});

describe('isScanCommand', () => {
  it('is true for a scan row and false for a routine or a clear', () => {
    expect(isScanCommand({ commandType: 'read_dtcs' })).toBe(true);
    expect(isScanCommand({ type: 'read_dtcs' })).toBe(true);
    expect(isScanCommand({ commandType: 'read_dtcs', routineId: 'lamp_self_check' })).toBe(false);
    expect(isScanCommand({ commandType: 'clear_dtcs' })).toBe(false);
    expect(isScanCommand({})).toBe(false);
  });
});

describe('commandStatusWord', () => {
  it('gives each known status in lower-case words', () => {
    expect(commandStatusWord('SUCCEEDED')).toBe('succeeded');
    expect(commandStatusWord('FAILED')).toBe('failed');
    expect(commandStatusWord('TIMEOUT')).toBe('timed out');
    expect(commandStatusWord('RATE_LIMITED')).toBe('not run');
    expect(commandStatusWord('PRECONDITION_FAILED_MOVING')).toBe('refused, the vehicle was moving');
  });

  it('turns an unknown enum into words and a missing one into "status unknown"', () => {
    expect(commandStatusWord('NEW_STATUS_X')).toBe('new status x');
    expect(commandStatusWord(undefined)).toBe('status unknown');
    expect(commandStatusWord('')).toBe('status unknown');
  });
});

describe('commandTimeLabel', () => {
  const now = new Date(2026, 10, 12, 15, 0, 0); // 12 Nov 2026, 15:00 local

  it("shows the time alone on the viewer's today", () => {
    const d = new Date(2026, 10, 12, 9, 11, 34);
    const label = commandTimeLabel(d.toISOString(), now);
    expect(label).toBe(d.toLocaleTimeString());
    expect(label).not.toContain('2026');
    expect(label).not.toContain('11/12');
  });

  it('adds the date on another day, and the year in another year', () => {
    const yesterday = new Date(2026, 10, 11, 9, 11, 34);
    const label = commandTimeLabel(yesterday.toISOString(), now);
    expect(label).not.toBe(yesterday.toLocaleTimeString());
    expect(label).toContain('11');
    expect(label).not.toContain('2026');

    const lastYear = new Date(2025, 10, 12, 9, 11, 34);
    expect(commandTimeLabel(lastYear.toISOString(), now)).toContain('2025');
  });

  it('returns an unparseable value as is and nothing for an empty one', () => {
    expect(commandTimeLabel('not-a-time', now)).toBe('not-a-time');
    expect(commandTimeLabel('', now)).toBe('');
    expect(commandTimeLabel(undefined, now)).toBe('');
  });
});
