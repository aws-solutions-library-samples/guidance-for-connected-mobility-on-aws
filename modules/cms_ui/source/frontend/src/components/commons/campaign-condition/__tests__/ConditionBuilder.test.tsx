// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * ConditionBuilder.test.tsx — unit tests for ConditionBuilder (spec 2026-12-02 §D5, T7.1c).
 */

import React, { useState } from 'react';
import { act, render, screen, waitFor } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { describe, it, expect, vi } from 'vitest';

import ConditionBuilder from '../ConditionBuilder';
import type { BuilderShape, ComparisonRow } from '../conditionTree';
import { conditionSubmitError } from '../conditionSection';

// ---------------------------------------------------------------------------
// Helpers
// ---------------------------------------------------------------------------

const signals = [
  { value: '1', label: 'Speed' },
  { value: '2', label: 'RPM' },
  { value: '7', label: 'Temp' },
];

function makeShape(overrides?: Partial<BuilderShape>): BuilderShape {
  return {
    mode: 'match_all',
    rows: [{ kind: 'comparison', signalId: 1, op: '>', threshold: 10 }],
    ...overrides,
  };
}

/** Stateful wrapper so the builder behaves like a real controlled component. */
function ControlledBuilder({
  initial,
  onChangeSpy,
}: {
  initial: BuilderShape;
  onChangeSpy?: (shape: BuilderShape) => void;
}) {
  const [shape, setShape] = useState(initial);
  const handleChange = (s: BuilderShape) => {
    setShape(s);
    onChangeSpy?.(s);
  };
  return <ConditionBuilder shape={shape} onChange={handleChange} signals={signals} />;
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

describe('ConditionBuilder', () => {
  it('renders without crashing — shows match all and match any options', () => {
    render(<ControlledBuilder initial={makeShape()} />);
    // SegmentedControl renders both options (may appear in multiple DOM nodes)
    expect(screen.getAllByText('Match all (AND)').length).toBeGreaterThan(0);
    expect(screen.getAllByText('Match any (OR)').length).toBeGreaterThan(0);
  });

  it('edit a row threshold to -4.5 → shape threshold becomes -4.5', async () => {
    const spy = vi.fn();
    render(<ControlledBuilder initial={makeShape()} onChangeSpy={spy} />);

    const wrapper = createWrapper(document.body);
    const inputs = wrapper.findAllInputs();
    // SingleConditionRow: (optional period), threshold
    // With no window: threshold is the last input
    const thresholdInput = inputs[inputs.length - 1];

    act(() => {
      thresholdInput.setInputValue('-4.5');
    });

    // Find last call to spy with a valid threshold
    expect(spy).toHaveBeenCalled();
    const lastShape = spy.mock.calls[spy.mock.calls.length - 1][0] as BuilderShape;
    const row = lastShape.rows[0] as ComparisonRow;
    expect(row.threshold).toBe(-4.5);
  });

  it('picking a window function → period input appears and shape row gets window', async () => {
    const spy = vi.fn();
    render(<ControlledBuilder initial={makeShape()} onChangeSpy={spy} />);

    const wrapper = createWrapper(document.body);
    const selects = wrapper.findAllSelects();
    // findAllSelects() picks up SegmentedControl as selects[0];
    // the real operand Select is selects[1]
    const operandSelect = selects[1];

    act(() => {
      operandSelect.openDropdown();
    });

    // Options: "Value" (1), "Last Window Min" (2), ...
    act(() => {
      operandSelect.selectOption(2); // second option: last_window_min
    });

    // Period input should now be visible
    expect(screen.queryByText('Period (ms)')).toBeInTheDocument();

    // shape should have window set
    expect(spy).toHaveBeenCalled();
    const lastShape = spy.mock.calls[spy.mock.calls.length - 1][0] as BuilderShape;
    const row = lastShape.rows[0] as ComparisonRow;
    expect(row.window).toBeDefined();
    expect(row.window?.fn).toBe('last_window_min');
  });

  it('toggle to Match any (OR) → shape.mode is match_any', async () => {
    const spy = vi.fn();
    render(<ControlledBuilder initial={makeShape()} onChangeSpy={spy} />);

    // Click "Match any (OR)" in the segmented control — may appear in multiple DOM nodes, click first
    act(() => {
      screen.getAllByText('Match any (OR)')[0].click();
    });

    expect(spy).toHaveBeenCalled();
    const lastShape = spy.mock.calls[spy.mock.calls.length - 1][0] as BuilderShape;
    expect(lastShape.mode).toBe('match_any');
  });

  it('add row → shape has one more row', async () => {
    const spy = vi.fn();
    render(<ControlledBuilder initial={makeShape()} onChangeSpy={spy} />);

    act(() => {
      screen.getByText('Add condition').click();
    });

    expect(spy).toHaveBeenCalled();
    const lastShape = spy.mock.calls[spy.mock.calls.length - 1][0] as BuilderShape;
    expect(lastShape.rows).toHaveLength(2);
  });

  it('remove row → shape has one fewer row', async () => {
    const twoRowShape = makeShape({
      rows: [
        { kind: 'comparison', signalId: 1, op: '>', threshold: 10 },
        { kind: 'comparison', signalId: 2, op: '<', threshold: 5 },
      ],
    });
    const spy = vi.fn();
    render(<ControlledBuilder initial={twoRowShape} onChangeSpy={spy} />);

    const removeButtons = screen
      .getAllByRole('button')
      .filter((b) => b.getAttribute('aria-label')?.startsWith('Remove condition row'));

    act(() => {
      removeButtons[0].click();
    });

    expect(spy).toHaveBeenCalled();
    const lastShape = spy.mock.calls[spy.mock.calls.length - 1][0] as BuilderShape;
    expect(lastShape.rows).toHaveLength(1);
  });

  it('remove button is disabled when only one row remains', () => {
    render(<ControlledBuilder initial={makeShape()} />);

    const removeButton = screen
      .getAllByRole('button')
      .find((b) => b.getAttribute('aria-label')?.startsWith('Remove condition row'));

    expect(removeButton).toBeDisabled();
  });

  // W9: threshold that parses to a number with exponential notation should be flagged.
  // Mutant: use strict text comparison (today's old code) → '1.0' would still fail
  //   ('1.0' !== '1' after String(Number('1.0'))), so threshold is NaN.
  //   The acceptance test below (threshold === 1) FAILS because NaN !== 1. ✓
  it('W9: threshold "1.0" is accepted — no error, threshold becomes 1', async () => {
    const spy = vi.fn();
    render(<ControlledBuilder initial={makeShape()} onChangeSpy={spy} />);

    const wrapper = createWrapper(document.body);
    const inputs = wrapper.findAllInputs();
    const thresholdInput = inputs[inputs.length - 1];

    act(() => {
      thresholdInput.setInputValue('1.0');
    });

    expect(screen.queryByText(/can't be sent exactly/i)).toBeNull();
    expect(spy).toHaveBeenCalled();
    const lastShape = spy.mock.calls[spy.mock.calls.length - 1][0] as BuilderShape;
    expect((lastShape.rows[0] as ComparisonRow).threshold).toBe(1);
  });

  it('W9: threshold "12.50" is accepted — no error, threshold becomes 12.5', async () => {
    const spy = vi.fn();
    render(<ControlledBuilder initial={makeShape()} onChangeSpy={spy} />);

    const wrapper = createWrapper(document.body);
    const inputs = wrapper.findAllInputs();
    const thresholdInput = inputs[inputs.length - 1];

    act(() => {
      thresholdInput.setInputValue('12.50');
    });

    expect(screen.queryByText(/can't be sent exactly/i)).toBeNull();
    expect(spy).toHaveBeenCalled();
    const lastShape = spy.mock.calls[spy.mock.calls.length - 1][0] as BuilderShape;
    expect((lastShape.rows[0] as ComparisonRow).threshold).toBe(12.5);
  });

  // Suggestion: threshold that parses to a number with exponential notation should be flagged.
  // Mutant: remove the exponent/round check → "0.0000001" passes without error,
  // threshold is 1e-7, and this assertion (error message) fails.
  it('threshold with exponential notation shows error and sets NaN', async () => {
    const spy = vi.fn();
    render(<ControlledBuilder initial={makeShape()} onChangeSpy={spy} />);

    const wrapper = createWrapper(document.body);
    const inputs = wrapper.findAllInputs();
    const thresholdInput = inputs[inputs.length - 1];

    act(() => {
      thresholdInput.setInputValue('0.0000001');
    });

    expect(screen.getByText(/can't be sent exactly/i)).toBeInTheDocument();
    expect(spy).toHaveBeenCalled();
    const lastShape = spy.mock.calls[spy.mock.calls.length - 1][0] as BuilderShape;
    expect(Number.isNaN((lastShape.rows[0] as ComparisonRow).threshold)).toBe(true);
  });

  // Suggestion: large integers that round to a different value should also be flagged.
  it('17-digit integer that rounds shows error and sets NaN', async () => {
    const spy = vi.fn();
    render(<ControlledBuilder initial={makeShape()} onChangeSpy={spy} />);

    const wrapper = createWrapper(document.body);
    const inputs = wrapper.findAllInputs();
    const thresholdInput = inputs[inputs.length - 1];

    act(() => {
      thresholdInput.setInputValue('12345678901234567');
    });

    // String(Number('12345678901234567')) !== '12345678901234567' → flag
    expect(screen.getByText(/can't be sent exactly/i)).toBeInTheDocument();
    expect(spy).toHaveBeenCalled();
    const lastShape = spy.mock.calls[spy.mock.calls.length - 1][0] as BuilderShape;
    expect(Number.isNaN((lastShape.rows[0] as ComparisonRow).threshold)).toBe(true);
  });

  it('invalid threshold text shows an error and makes the submit check refuse (no stale number submitted)', async () => {
    // Architect fix on T7.1c: the old behaviour kept the last valid number in the shape while the row showed an
    // error, so the wizard submitted a threshold the user could no longer see. Mutant "keep the last valid number"
    // (handleThresholdChange skips onChange on invalid text) fails this test.
    const spy = vi.fn();
    render(<ControlledBuilder initial={makeShape()} onChangeSpy={spy} />);

    const wrapper = createWrapper(document.body);
    const inputs = wrapper.findAllInputs();
    const thresholdInput = inputs[inputs.length - 1];

    act(() => {
      thresholdInput.setInputValue('abc');
    });

    expect(screen.getByText(/numeric threshold/i)).toBeInTheDocument();
    expect(spy).toHaveBeenCalled();
    const lastShape = spy.mock.calls[spy.mock.calls.length - 1][0] as BuilderShape;
    expect(Number.isNaN((lastShape.rows[0] as ComparisonRow).threshold)).toBe(true);
    const state = { mode: 'builder' as const, builder: { ...lastShape, rows: lastShape.rows.map((r) => ({ ...r, signalId: 7 })) }, alarms: [], expression: '' };
    expect(conditionSubmitError(state)).toMatch(/^Condition: row 1 threshold/);
  });
});

// ---------------------------------------------------------------------------
// Suggestion: window period range check (100..3,600,000 ms)
// Mutant: drop the range check → period 50 or 3,600,001 would put the actual
//   number in the shape (not NaN), so conditionSubmitError would not refuse → FAILS ✓
// ---------------------------------------------------------------------------

describe('ConditionBuilder — window period range (100..3,600,000 ms)', () => {
  /** Helper: render a builder with a window row already set. */
  function ControlledWithWindow({
    initial,
    onChangeSpy,
  }: {
    initial: BuilderShape;
    onChangeSpy?: (shape: BuilderShape) => void;
  }) {
    const [shape, setShape] = useState(initial);
    return (
      <ConditionBuilder
        shape={shape}
        onChange={(s) => { setShape(s); onChangeSpy?.(s); }}
        signals={signals}
      />
    );
  }

  const windowShape: BuilderShape = {
    mode: 'match_all',
    rows: [{ kind: 'comparison', signalId: 1, op: '>', threshold: 10,
              window: { fn: 'last_window_min', periodMs: 1000 } }],
  };

  it('period 50 shows range error and puts NaN in shape', async () => {
    const spy = vi.fn();
    render(<ControlledWithWindow initial={windowShape} onChangeSpy={spy} />);

    const wrapper = createWrapper(document.body);
    // The period input appears only for window rows — find it by label text
    await waitFor(() => expect(screen.queryByText('Period (ms)')).toBeInTheDocument());
    const inputs = wrapper.findAllInputs();
    // Period input is adjacent to the period label (not the threshold)
    const periodInput = inputs.find((i) =>
      i.findNativeInput().getElement().previousElementSibling?.textContent?.includes('Period') ||
      i.findNativeInput().getElement().value === '1000',
    )!;
    expect(periodInput, 'period input not found').toBeTruthy();

    act(() => { periodInput.setInputValue('50'); });

    expect(screen.getByText(/100 to 3,600,000/)).toBeInTheDocument();
    // Shape must have NaN in periodMs so conditionSubmitError refuses
    expect(spy).toHaveBeenCalled();
    const lastShape = spy.mock.calls[spy.mock.calls.length - 1][0] as BuilderShape;
    const row = lastShape.rows[0] as ComparisonRow;
    expect(row.window).toBeDefined();
    expect(Number.isNaN(row.window!.periodMs)).toBe(true);
    // conditionSubmitError must refuse (NaN fails the whole-positive-number check)
    const state = { mode: 'builder' as const, builder: lastShape, alarms: [], expression: '' };
    expect(conditionSubmitError(state)).toMatch(/window period/);
  });

  it('period 3600001 shows range error and puts NaN in shape', async () => {
    const spy = vi.fn();
    render(<ControlledWithWindow initial={windowShape} onChangeSpy={spy} />);

    const wrapper = createWrapper(document.body);
    await waitFor(() => expect(screen.queryByText('Period (ms)')).toBeInTheDocument());
    const inputs = wrapper.findAllInputs();
    const periodInput = inputs.find((i) => i.findNativeInput().getElement().value === '1000')!;
    expect(periodInput, 'period input not found').toBeTruthy();

    act(() => { periodInput.setInputValue('3600001'); });

    expect(screen.getByText(/100 to 3,600,000/)).toBeInTheDocument();
    expect(spy).toHaveBeenCalled();
    const lastShape = spy.mock.calls[spy.mock.calls.length - 1][0] as BuilderShape;
    const row = lastShape.rows[0] as ComparisonRow;
    expect(row.window).toBeDefined();
    expect(Number.isNaN(row.window!.periodMs)).toBe(true);
    const state = { mode: 'builder' as const, builder: lastShape, alarms: [], expression: '' };
    expect(conditionSubmitError(state)).toMatch(/window period/);
  });

  it('period 100 (minimum) is accepted', async () => {
    const spy = vi.fn();
    render(<ControlledWithWindow initial={windowShape} onChangeSpy={spy} />);

    const wrapper = createWrapper(document.body);
    await waitFor(() => expect(screen.queryByText('Period (ms)')).toBeInTheDocument());
    const inputs = wrapper.findAllInputs();
    const periodInput = inputs.find((i) => i.findNativeInput().getElement().value === '1000')!;

    act(() => { periodInput.setInputValue('100'); });

    expect(screen.queryByText(/100 to 3,600,000/)).toBeNull();
    if (spy.mock.calls.length > 0) {
      const lastShape = spy.mock.calls[spy.mock.calls.length - 1][0] as BuilderShape;
      const row = lastShape.rows[0] as ComparisonRow;
      expect(row.window?.periodMs).toBe(100);
    }
  });

  // Suggestion 2: exactly 3,600,000 is the upper boundary and must be accepted.
  // Mutant "upper bound exclusive" (n < 3,600,000 instead of <= 3,600,000):
  //   3,600,000 would be out-of-range → NaN → assertion fails. ✓
  it('period 3,600,000 (maximum) is accepted', async () => {
    const spy = vi.fn();
    render(<ControlledWithWindow initial={windowShape} onChangeSpy={spy} />);

    const wrapper = createWrapper(document.body);
    await waitFor(() => expect(screen.queryByText('Period (ms)')).toBeInTheDocument());
    const inputs = wrapper.findAllInputs();
    const periodInput = inputs.find((i) => i.findNativeInput().getElement().value === '1000')!;
    expect(periodInput, 'period input not found').toBeTruthy();

    act(() => { periodInput.setInputValue('3600000'); });

    expect(screen.queryByText(/100 to 3,600,000/)).toBeNull();
    expect(spy).toHaveBeenCalled();
    const lastShape = spy.mock.calls[spy.mock.calls.length - 1][0] as BuilderShape;
    const row = lastShape.rows[0] as ComparisonRow;
    expect(row.window?.periodMs).toBe(3_600_000);
  });
});
