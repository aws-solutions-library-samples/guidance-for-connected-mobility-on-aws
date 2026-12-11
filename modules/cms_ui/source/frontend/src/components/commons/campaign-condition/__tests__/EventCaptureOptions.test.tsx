// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * EventCaptureOptions.test.tsx — component tests for EventCaptureOptions
 * (spec 2026-12-02 §D4, T7.2a-1).
 *
 * Tests:
 *   - helper disabled and reason shown when bufferAboveOne is false
 *   - helper enabled when bufferAboveOne is true
 *   - helper disabled (no reason) when features is null
 *   - storeWhileOffline toggle calls onChange
 *   - compress toggle calls onChange
 */

import React from 'react';
import { act, render, screen, fireEvent } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { describe, it, expect, vi } from 'vitest';

import EventCaptureOptions from '../EventCaptureOptions';
import { defaultEventCapture } from '../eventCaptureFields';
import type { AgentFeatures, EventCaptureValue } from '../eventCaptureFields';

const featuresDisabled: AgentFeatures = {
  features: {},
  bufferAboveOne: false,
  storeAndForward: {},
  reasons: { bufferAboveOne: 'Buffers above 1 require the store-and-forward feature (2b)' },
};

const featuresEnabled: AgentFeatures = {
  features: {},
  bufferAboveOne: true,
  storeAndForward: {},
  reasons: {},
};

function Wrapper({
  value = defaultEventCapture(),
  onChange = vi.fn(),
  schemeType = 'CONDITION_BASED',
  features = featuresDisabled as AgentFeatures | null,
  featuresLoadFailed = false,
  disabled = false,
}: Partial<{
  value: EventCaptureValue;
  onChange: (v: EventCaptureValue) => void;
  schemeType: string;
  features: AgentFeatures | null;
  featuresLoadFailed: boolean;
  disabled: boolean;
}>) {
  return (
    <EventCaptureOptions
      value={value}
      onChange={onChange}
      schemeType={schemeType}
      features={features}
      featuresLoadFailed={featuresLoadFailed}
      disabled={disabled}
    />
  );
}

describe('EventCaptureOptions — pre-trigger helper gate', () => {
  it('helper toggle is disabled when bufferAboveOne is false', () => {
    render(<Wrapper features={featuresDisabled} />);
    // Find the toggle for pre-trigger
    const toggles = createWrapper(document.body).findAllToggles();
    const preTriggerToggle = toggles.find(
      (t) => t.getElement().textContent?.includes('Enable pre-trigger history'),
    )!;
    expect(preTriggerToggle, 'pre-trigger toggle not found').toBeTruthy();
    expect(preTriggerToggle.findNativeInput().getElement().disabled).toBe(true);
  });

  it('reason text is shown as toggle description when bufferAboveOne is false', () => {
    render(<Wrapper features={featuresDisabled} />);
    expect(
      screen.getByText(/Buffers above 1 require the store-and-forward feature/),
    ).toBeInTheDocument();
  });

  it('helper toggle is NOT disabled when bufferAboveOne is true', () => {
    render(<Wrapper features={featuresEnabled} />);
    const toggles = createWrapper(document.body).findAllToggles();
    const preTriggerToggle = toggles.find(
      (t) => t.getElement().textContent?.includes('Enable pre-trigger history'),
    )!;
    expect(preTriggerToggle, 'pre-trigger toggle not found').toBeTruthy();
    expect(preTriggerToggle.findNativeInput().getElement().disabled).toBe(false);
  });

  it('helper toggle is disabled when features is null', () => {
    render(<Wrapper features={null} />);
    const toggles = createWrapper(document.body).findAllToggles();
    const preTriggerToggle = toggles.find(
      (t) => t.getElement().textContent?.includes('Enable pre-trigger history'),
    )!;
    expect(preTriggerToggle, 'pre-trigger toggle not found').toBeTruthy();
    expect(preTriggerToggle.findNativeInput().getElement().disabled).toBe(true);
  });
});

describe('EventCaptureOptions — toggles call onChange', () => {
  it('storeWhileOffline toggle calls onChange with storeWhileOffline:true', () => {
    const onChange = vi.fn();
    render(<Wrapper onChange={onChange} />);
    const toggles = createWrapper(document.body).findAllToggles();
    const storeToggle = toggles.find(
      (t) => t.getElement().textContent?.includes('Store while offline'),
    )!;
    expect(storeToggle, 'store-while-offline toggle not found').toBeTruthy();
    act(() => { storeToggle.findNativeInput().click(); });
    expect(onChange).toHaveBeenCalledOnce();
    expect(onChange.mock.calls[0][0].storeWhileOffline).toBe(true);
  });

  it('compress toggle calls onChange with compress:true', () => {
    const onChange = vi.fn();
    render(<Wrapper onChange={onChange} />);
    const toggles = createWrapper(document.body).findAllToggles();
    const compressToggle = toggles.find(
      (t) => t.getElement().textContent?.includes('Compress uploads (Snappy)'),
    )!;
    expect(compressToggle, 'compress toggle not found').toBeTruthy();
    act(() => { compressToggle.findNativeInput().click(); });
    expect(onChange).toHaveBeenCalledOnce();
    expect(onChange.mock.calls[0][0].compress).toBe(true);
  });

  it('post-trigger input (CONDITION_BASED) calls onChange with new value', () => {
    const onChange = vi.fn();
    render(<Wrapper onChange={onChange} schemeType="CONDITION_BASED" />);
    const wrapper = createWrapper(document.body);
    const postTriggerInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === '0–600',
    )!;
    expect(postTriggerInput, 'post-trigger input not found').toBeTruthy();
    act(() => { postTriggerInput.setInputValue('30'); });
    expect(onChange).toHaveBeenCalledOnce();
    expect(onChange.mock.calls[0][0].postTriggerSeconds).toBe('30');
  });

  it('post-trigger input is hidden for TIME_BASED', () => {
    render(<Wrapper schemeType="TIME_BASED" />);
    const wrapper = createWrapper(document.body);
    const postTriggerInput = wrapper.findAllInputs().find(
      (i) => i.findNativeInput().getElement().placeholder === '0–600',
    );
    expect(postTriggerInput).toBeUndefined();
  });
});

describe('EventCaptureOptions — pre-trigger helper fields', () => {
  it('helper sub-fields are hidden when toggle is off', () => {
    render(<Wrapper features={featuresEnabled} />);
    expect(screen.queryByText('Before trigger (seconds)')).not.toBeInTheDocument();
  });

  it('helper sub-fields appear when toggle is switched on', async () => {
    const onChange = vi.fn();
    let currentValue = defaultEventCapture();
    const ControlledWrapper = () => {
      const [val, setVal] = React.useState(currentValue);
      return (
        <EventCaptureOptions
          value={val}
          onChange={(v) => { setVal(v); onChange(v); }}
          schemeType="CONDITION_BASED"
          features={featuresEnabled}
        />
      );
    };
    render(<ControlledWrapper />);
    const toggles = createWrapper(document.body).findAllToggles();
    const preTriggerToggle = toggles.find(
      (t) => t.getElement().textContent?.includes('Enable pre-trigger history'),
    )!;
    act(() => { preTriggerToggle.findNativeInput().click(); });
    expect(screen.getByText('Before trigger (seconds)')).toBeInTheDocument();
    expect(screen.getByText('After trigger (seconds)')).toBeInTheDocument();
    expect(screen.getByText('Sample every (ms)')).toBeInTheDocument();
  });

  it('sample count preview appears when all three fields are valid', async () => {
    const enabledValue: EventCaptureValue = {
      ...defaultEventCapture(),
      preTrigger: { enabled: true, beforeSeconds: '10', afterSeconds: '5', sampleEveryMs: '100' },
    };
    render(<Wrapper features={featuresEnabled} value={enabledValue} />);
    expect(screen.getByText(/keeps about 150 samples per signal/)).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// W4: features body without expected keys — gate stays closed, reason shown
// Mutant U8: `features === null || features.bufferAboveOne === false`
//   With {} features, `features !== null` and `features.bufferAboveOne === undefined !== false`
//   so the whole expression is false → preTriggerDisabled = false → toggle enabled.
//   The test expects disabled → FAILS. ✓
// ---------------------------------------------------------------------------

describe('EventCaptureOptions — W4: error/empty features body stays closed', () => {
  it('pre-trigger toggle is disabled and shows reason when features is {} (no keys)', () => {
    render(<Wrapper features={{} as any} />);
    const toggles = createWrapper(document.body).findAllToggles();
    const preTriggerToggle = toggles.find(
      (t) => t.getElement().textContent?.includes('Enable pre-trigger history'),
    )!;
    expect(preTriggerToggle, 'pre-trigger toggle not found').toBeTruthy();
    expect(preTriggerToggle.findNativeInput().getElement().disabled).toBe(true);
    expect(screen.getByText(/Couldn't read this deployment's agent features/)).toBeInTheDocument();
  });

  it('pre-trigger toggle is disabled and shows reason when features is {error: "x"} (error body)', () => {
    render(<Wrapper features={{ error: 'x' } as any} />);
    const toggles = createWrapper(document.body).findAllToggles();
    const preTriggerToggle = toggles.find(
      (t) => t.getElement().textContent?.includes('Enable pre-trigger history'),
    )!;
    expect(preTriggerToggle, 'pre-trigger toggle not found').toBeTruthy();
    expect(preTriggerToggle.findNativeInput().getElement().disabled).toBe(true);
    expect(screen.getByText(/Couldn't read this deployment's agent features/)).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// Suggestion 1: load-failed state shows "Couldn't read" instead of blank reason
// Mutant: drop `featuresLoadFailed` flag from the reason computation →
//   reason is undefined → no text shown → assertion fails. ✓
// ---------------------------------------------------------------------------

describe('EventCaptureOptions — Suggestion 1: load-failed reason', () => {
  it('shows "Couldn\'t read" reason when features is null and featuresLoadFailed=true (403 case)', () => {
    render(<Wrapper features={null} featuresLoadFailed={true} />);
    expect(
      screen.getByText(/Couldn't read this deployment's agent features/),
    ).toBeInTheDocument();
    // Toggle still disabled
    const toggles = createWrapper(document.body).findAllToggles();
    const preTriggerToggle = toggles.find(
      (t) => t.getElement().textContent?.includes('Enable pre-trigger history'),
    )!;
    expect(preTriggerToggle.findNativeInput().getElement().disabled).toBe(true);
  });

  it('shows "Couldn\'t read" reason when features is null and body had no features key', () => {
    // body-without-features: featuresLoadFailed=true set by the wizard on that branch
    render(<Wrapper features={null} featuresLoadFailed={true} />);
    expect(
      screen.getByText(/Couldn't read this deployment's agent features/),
    ).toBeInTheDocument();
  });

  it('shows no reason when features is null and featuresLoadFailed=false (still loading)', () => {
    render(<Wrapper features={null} featuresLoadFailed={false} />);
    // Toggle disabled (features=null → bufferAboveOne !== true)
    const toggles = createWrapper(document.body).findAllToggles();
    const preTriggerToggle = toggles.find(
      (t) => t.getElement().textContent?.includes('Enable pre-trigger history'),
    )!;
    expect(preTriggerToggle.findNativeInput().getElement().disabled).toBe(true);
    // No reason text
    expect(screen.queryByText(/Couldn't read/)).toBeNull();
    expect(screen.queryByText(/Loading/)).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// T10A.1: disabled prop — in-flight save protection
//
// Mutants (scratch copies under /private/tmp/t10a1-mut/ only):
//   M-ECO-PRETRIG: drop `|| disabled` from pre-trigger toggle →
//     with features=featuresEnabled (bufferAboveOne=true), preTriggerDisabled=false,
//     so pre-trigger input is now NOT disabled → first assertion fails. ✓
//   M-ECO-STORE: drop `disabled={disabled}` from storeWhileOffline toggle →
//     store input is NOT disabled → second assertion fails. ✓
//   M-ECO-COMPRESS: drop `disabled={disabled}` from compress toggle →
//     compress input is NOT disabled → third assertion fails. ✓
//   M-ECO-CV: drop `disabled={editSubmitting}` from CampaignViewer →
//     all three toggles are NOT disabled in the CampaignViewer-level test → fails. ✓
// ---------------------------------------------------------------------------

describe('EventCaptureOptions — T10A.1 disabled prop: in-flight save protection', () => {
  it('disabled=true: all three toggle native inputs are disabled (M-ECO-PRETRIG, M-ECO-STORE, M-ECO-COMPRESS caught)', () => {
    render(<Wrapper features={featuresEnabled} disabled={true} />);
    const toggles = createWrapper(document.body).findAllToggles();

    const preTrigger = toggles.find(
      (t) => t.getElement().textContent?.includes('Enable pre-trigger history'),
    )!;
    expect(preTrigger, 'pre-trigger toggle not found').toBeTruthy();
    expect(preTrigger.findNativeInput().getElement().disabled).toBe(true);

    const storeOffline = toggles.find(
      (t) => t.getElement().textContent?.includes('Store while offline'),
    )!;
    expect(storeOffline, 'store-while-offline toggle not found').toBeTruthy();
    expect(storeOffline.findNativeInput().getElement().disabled).toBe(true);

    const compress = toggles.find(
      (t) => t.getElement().textContent?.includes('Compress uploads'),
    )!;
    expect(compress, 'compress toggle not found').toBeTruthy();
    expect(compress.findNativeInput().getElement().disabled).toBe(true);
  });

  it('disabled=true: clicking storeWhileOffline label text fires no onChange (M-ECO-STORE caught)', () => {
    const onChange = vi.fn();
    render(<Wrapper onChange={onChange} features={featuresEnabled} disabled={true} />);
    const toggles = createWrapper(document.body).findAllToggles();
    const storeToggle = toggles.find(
      (t) => t.getElement().textContent?.includes('Store while offline'),
    )!;
    expect(storeToggle, 'store-while-offline toggle not found').toBeTruthy();
    // Click the label text span — in production this is what a user mouse-click hits.
    const labelEl = screen.getByText('Store while offline');
    act(() => { fireEvent.click(labelEl); });
    expect(onChange).not.toHaveBeenCalled();
  });

  it('disabled=true: clicking compress label text fires no onChange (M-ECO-COMPRESS caught)', () => {
    const onChange = vi.fn();
    render(<Wrapper onChange={onChange} features={featuresEnabled} disabled={true} />);
    const toggles = createWrapper(document.body).findAllToggles();
    const compressToggle = toggles.find(
      (t) => t.getElement().textContent?.includes('Compress uploads'),
    )!;
    expect(compressToggle, 'compress toggle not found').toBeTruthy();
    const labelEl = screen.getByText('Compress uploads (Snappy)');
    act(() => { fireEvent.click(labelEl); });
    expect(onChange).not.toHaveBeenCalled();
  });

  it('disabled=true: clicking pre-trigger label text fires no onChange (M-ECO-PRETRIG caught)', () => {
    const onChange = vi.fn();
    render(<Wrapper onChange={onChange} features={featuresEnabled} disabled={true} />);
    const toggles = createWrapper(document.body).findAllToggles();
    const preTriggerToggle = toggles.find(
      (t) => t.getElement().textContent?.includes('Enable pre-trigger history'),
    )!;
    expect(preTriggerToggle, 'pre-trigger toggle not found').toBeTruthy();
    const labelEl = screen.getByText('Enable pre-trigger history');
    act(() => { fireEvent.click(labelEl); });
    expect(onChange).not.toHaveBeenCalled();
  });

  it('disabled omitted (default false): storeWhileOffline toggle label click calls onChange (existing behaviour holds)', () => {
    const onChange = vi.fn();
    render(<Wrapper onChange={onChange} features={featuresEnabled} />);
    const toggles = createWrapper(document.body).findAllToggles();
    const storeToggle = toggles.find(
      (t) => t.getElement().textContent?.includes('Store while offline'),
    )!;
    expect(storeToggle, 'store-while-offline toggle not found').toBeTruthy();
    act(() => { storeToggle.findNativeInput().click(); });
    expect(onChange).toHaveBeenCalledOnce();
    expect(onChange.mock.calls[0][0].storeWhileOffline).toBe(true);
  });
});
