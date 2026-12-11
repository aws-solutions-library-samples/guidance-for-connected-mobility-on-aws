// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * AlarmTriggerBuilder.test.tsx — unit tests for AlarmTriggerBuilder (spec 2026-12-02 §D5, T7.1c).
 */

import React from 'react';
import { act, render, screen } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { describe, it, expect, vi } from 'vitest';

import AlarmTriggerBuilder from '../AlarmTriggerBuilder';
import type { AlarmRow } from '../conditionTree';

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

const signals = [
  { value: '1', label: 'Speed' },
  { value: '2', label: 'RPM' },
  { value: '7', label: 'Temp' },
];

function makeAlarmRow(name: string, signalId = 1): AlarmRow {
  return {
    kind: 'alarm',
    name,
    condition: { cmp: '>', left: { signal: signalId }, right: { const: 10 } },
  };
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe('AlarmTriggerBuilder', () => {
  it('renders without crashing with one row', () => {
    render(
      <AlarmTriggerBuilder
        rows={[makeAlarmRow('a1')]}
        onChange={() => {}}
        signals={signals}
      />,
    );
    expect(screen.getByText('Add alarm')).toBeInTheDocument();
  });

  // Suggestion: trigger-name sanitiser must strip backslashes (grammar's _RE_STRING refuses them).
  // Mutant "original regex with \\": /[^A-Za-z0-9_.\\-]/g keeps backslashes, so 'a\\b' stays 'a\\b'
  // and this assertion fails.
  it('name input strips backslashes', async () => {
    const onChange = vi.fn();
    render(
      <AlarmTriggerBuilder
        rows={[makeAlarmRow('a1')]}
        onChange={onChange}
        signals={signals}
      />,
    );

    const wrapper = createWrapper(document.body);
    const nameInput = wrapper.findAllInputs()[0];

    act(() => {
      // 'a\\b' is a 3-char string: 'a', backslash, 'b'
      nameInput.setInputValue('a\\b');
    });

    expect(onChange).toHaveBeenCalled();
    const lastRows = onChange.mock.calls[onChange.mock.calls.length - 1][0] as AlarmRow[];
    expect(lastRows[0].name).toBe('ab');
  });

  it('name input strips single-quotes and spaces', async () => {
    const onChange = vi.fn();
    render(
      <AlarmTriggerBuilder
        rows={[makeAlarmRow('a1')]}
        onChange={onChange}
        signals={signals}
      />,
    );

    const wrapper = createWrapper(document.body);
    // First Input is the alarm name input
    const nameInput = wrapper.findAllInputs()[0];

    act(() => {
      nameInput.setInputValue("my alarm's name");
    });

    expect(onChange).toHaveBeenCalled();
    const lastRows = onChange.mock.calls[onChange.mock.calls.length - 1][0] as AlarmRow[];
    // single quotes and spaces stripped: "my alarm's name" → "myalarms_name" (spaces stripped, ' → stripped)
    // Actually per regex [^A-Za-z0-9_.\\-] is stripped:
    // "my alarm's name" → "myalarms_name" with space and apostrophe removed
    expect(lastRows[0].name).not.toContain("'");
    expect(lastRows[0].name).not.toContain(' ');
  });

  it('duplicate names show an error', async () => {
    render(
      <AlarmTriggerBuilder
        rows={[makeAlarmRow('dup'), makeAlarmRow('dup')]}
        onChange={() => {}}
        signals={signals}
      />,
    );

    // Should show duplicate error message
    const errors = screen.getAllByText(/Duplicate alarm name/i);
    expect(errors.length).toBeGreaterThan(0);
  });

  it('unique names show no duplicate error', () => {
    render(
      <AlarmTriggerBuilder
        rows={[makeAlarmRow('a1'), makeAlarmRow('a2')]}
        onChange={() => {}}
        signals={signals}
      />,
    );

    expect(screen.queryByText(/Duplicate/i)).not.toBeInTheDocument();
  });

  it('row condition tree equals {cmp, left: {signal}, right: {const}} after adding a row', async () => {
    const onChange = vi.fn();
    render(
      <AlarmTriggerBuilder
        rows={[makeAlarmRow('a1')]}
        onChange={onChange}
        signals={signals}
      />,
    );

    act(() => {
      screen.getByText('Add alarm').click();
    });

    expect(onChange).toHaveBeenCalled();
    const lastRows = onChange.mock.calls[onChange.mock.calls.length - 1][0] as AlarmRow[];
    const newRow = lastRows[lastRows.length - 1];
    // The condition must be a cmp tree node with left={signal} and right={const}
    const cond = newRow.condition as any;
    expect(cond).toHaveProperty('cmp');
    expect(cond.left).toHaveProperty('signal');
    expect(cond.right).toHaveProperty('const');
  });

  it('changing condition signal updates row condition tree', async () => {
    const onChange = vi.fn();
    render(
      <AlarmTriggerBuilder
        rows={[makeAlarmRow('a1', 1)]}
        onChange={onChange}
        signals={signals}
      />,
    );

    const wrapper = createWrapper(document.body);
    const selects = wrapper.findAllSelects();
    // The second Select in the row is the signal selector (first is operand selector)
    const signalSelect = selects[1];

    act(() => {
      signalSelect.openDropdown();
    });
    act(() => {
      signalSelect.selectOption(2); // second signal (RPM, id=2)
    });

    expect(onChange).toHaveBeenCalled();
    const lastRows = onChange.mock.calls[onChange.mock.calls.length - 1][0] as AlarmRow[];
    const cond = lastRows[0].condition as any;
    expect(cond.left.signal).toBe(2);
  });

  it('remove button is disabled with only one row', () => {
    render(
      <AlarmTriggerBuilder
        rows={[makeAlarmRow('a1')]}
        onChange={() => {}}
        signals={signals}
      />,
    );

    const removeButton = screen
      .getAllByRole('button')
      .find((b) => b.getAttribute('aria-label')?.startsWith('Remove alarm row'));

    expect(removeButton).toBeDisabled();
  });

  it('remove button removes a row when two rows exist', async () => {
    const onChange = vi.fn();
    render(
      <AlarmTriggerBuilder
        rows={[makeAlarmRow('a1'), makeAlarmRow('a2')]}
        onChange={onChange}
        signals={signals}
      />,
    );

    const removeButtons = screen
      .getAllByRole('button')
      .filter((b) => b.getAttribute('aria-label')?.startsWith('Remove alarm row'));

    act(() => {
      removeButtons[0].click();
    });

    expect(onChange).toHaveBeenCalled();
    const lastRows = onChange.mock.calls[onChange.mock.calls.length - 1][0] as AlarmRow[];
    expect(lastRows).toHaveLength(1);
  });
});
