// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Spec 2026-12-23-campaign-schedule D5: pure start/expiry helpers.
// Mutants: "scheduleError always null" and "expiry <= now check uses <" each fail a test here.

import { describe, it, expect } from 'vitest';
import { toIsoUtc, scheduleError, missingDateError, scheduleLabel, scheduleStatusType, scheduleStateText, formatUtc } from './campaign-schedule';

const NOW = Date.parse('2027-01-10T12:00:00Z');

describe('toIsoUtc', () => {
  it('joins date and time into an ISO UTC string', () => {
    expect(toIsoUtc('2027-01-15', '08:00')).toBe('2027-01-15T08:00:00Z');
  });
  it('empty date → null', () => {
    expect(toIsoUtc('', '08:00')).toBeNull();
    expect(toIsoUtc('', '')).toBeNull();
  });
  it('empty time with a date → 00:00', () => {
    expect(toIsoUtc('2027-01-15', '')).toBe('2027-01-15T00:00:00Z');
  });
});

describe('scheduleError', () => {
  it('nothing set → null', () => {
    expect(scheduleError(null, null, NOW)).toBeNull();
  });
  it('start only → null, even in the past', () => {
    expect(scheduleError('2027-01-01T00:00:00Z', null, NOW)).toBeNull();
  });
  it('future expiry after start → null', () => {
    expect(scheduleError('2027-01-15T08:00:00Z', '2027-01-20T08:00:00Z', NOW)).toBeNull();
  });
  it('future expiry, no start → null', () => {
    expect(scheduleError(null, '2027-01-20T08:00:00Z', NOW)).toBeNull();
  });
  it('expiry before start → must be after the start time', () => {
    expect(scheduleError('2027-01-20T08:00:00Z', '2027-01-15T08:00:00Z', NOW))
      .toBe('Expiry time must be after the start time');
  });
  it('expiry equal to start → must be after the start time', () => {
    expect(scheduleError('2027-01-20T08:00:00Z', '2027-01-20T08:00:00Z', NOW))
      .toBe('Expiry time must be after the start time');
  });
  it('expiry in the past → must be in the future', () => {
    expect(scheduleError(null, '2027-01-01T00:00:00Z', NOW)).toBe('Expiry time must be in the future');
  });
  it('expiry exactly now → must be in the future', () => {
    expect(scheduleError(null, new Date(NOW).toISOString(), NOW)).toBe('Expiry time must be in the future');
  });
  it('past start and past expiry after it → must be in the future', () => {
    expect(scheduleError('2026-12-01T00:00:00Z', '2026-12-02T00:00:00Z', NOW))
      .toBe('Expiry time must be in the future');
  });
});

describe('scheduleLabel', () => {
  const start = Date.parse('2027-01-15T08:00:00Z') / 1000;
  const expiry = Date.parse('2027-01-20T17:30:00Z') / 1000;

  it('formats epoch seconds as YYYY-MM-DD HH:mm UTC', () => {
    expect(formatUtc(start)).toBe('2027-01-15 08:00 UTC');
  });
  it('scheduled with both times', () => {
    const l = scheduleLabel({ startTime: start, expiryTime: expiry, scheduleState: 'SCHEDULED' });
    expect(l.state).toBe('SCHEDULED');
    expect(l.text).toContain('Starts 2027-01-15 08:00 UTC');
    expect(l.text).toContain('Expires 2027-01-20 17:30 UTC');
  });
  it('start only shows Starts and no Expires', () => {
    const l = scheduleLabel({ startTime: start, scheduleState: 'SCHEDULED' });
    expect(l.text).toBe('Starts 2027-01-15 08:00 UTC');
  });
  it('expiry only shows Expires', () => {
    const l = scheduleLabel({ expiryTime: expiry, scheduleState: 'RUNNING' });
    expect(l.text).toBe('Expires 2027-01-20 17:30 UTC');
  });
  it('expired state is kept', () => {
    expect(scheduleLabel({ expiryTime: expiry, scheduleState: 'EXPIRED' }).state).toBe('EXPIRED');
  });
  it('no times, no state → RUNNING / No schedule', () => {
    expect(scheduleLabel({})).toEqual({ text: 'No schedule', state: 'RUNNING' });
  });
  it('state maps to indicator type and text', () => {
    expect([scheduleStatusType('SCHEDULED'), scheduleStateText('SCHEDULED')]).toEqual(['pending', 'Scheduled']);
    expect([scheduleStatusType('RUNNING'), scheduleStateText('RUNNING')]).toEqual(['success', 'Running']);
    expect([scheduleStatusType('EXPIRED'), scheduleStateText('EXPIRED')]).toEqual(['stopped', 'Expired']);
  });
});

describe('missingDateError (review c1 S5)', () => {
  it('flags a time without a date', () => {
    expect(missingDateError('Start', '', '08:00')).toBe('Start time needs a date');
    expect(missingDateError('Expiry', ' ', '09:30')).toBe('Expiry time needs a date');
  });
  it('is null with a date, or with neither', () => {
    expect(missingDateError('Start', '2027-01-15', '08:00')).toBeNull();
    expect(missingDateError('Start', '', '')).toBeNull();
  });
});

describe('INVALID schedule state (review c2 S2)', () => {
  it('shows "Invalid schedule" with an error indicator', () => {
    expect(scheduleLabel({ scheduleState: 'INVALID' }).state).toBe('INVALID');
    expect(scheduleStateText('INVALID')).toBe('Invalid schedule');
    expect(scheduleStatusType('INVALID')).toBe('error');
  });
});
