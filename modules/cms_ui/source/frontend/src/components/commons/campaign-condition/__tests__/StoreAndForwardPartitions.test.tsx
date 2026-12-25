// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * StoreAndForwardPartitions.test.tsx — component tests for StoreAndForwardPartitions
 * (spec 2026-12-02 §D11, T7.2a-2).
 *
 * Tests:
 *   - section is disabled (inputs not editable) when store_and_forward feature is off
 *   - reason text shown when feature is off
 *   - "Loading agent features…" shown when features is null
 *   - section is enabled when feature is on
 *   - adding a partition calls onChange with two partitions
 */

import React, { useState } from 'react';
import { act, render, screen, waitFor, fireEvent } from '@testing-library/react';
import createWrapper from '@cloudscape-design/components/test-utils/dom';
import { describe, it, expect, vi } from 'vitest';

import StoreAndForwardPartitions from '../StoreAndForwardPartitions';
import { defaultSnf, newPartition, snfSchemeFields, type SnfValue } from '../snfFields';
import type { AgentFeatures } from '../eventCaptureFields';

// ---------------------------------------------------------------------------
// Test fixtures
// ---------------------------------------------------------------------------

const featuresOff: AgentFeatures = {
  features: { store_and_forward: false },
  bufferAboveOne: false,
  storeAndForward: {},
  reasons: { store_and_forward: 'Store and forward requires firmware 2.1+' },
};

const featuresOn: AgentFeatures = {
  features: { store_and_forward: true },
  bufferAboveOne: true,
  storeAndForward: { maxPartitionBytes: 100 * 2 ** 20 },
  reasons: {},
};

function Wrapper({
  value = defaultSnf(),
  onChange = vi.fn(),
  signals = [] as { value: string; label: string }[],
  allSignals = [] as { value: string; label: string }[],
  features = featuresOff as AgentFeatures | null,
  featuresLoadFailed = false,
  campaignName = 'test-campaign',
  restrictToDecoderManifest = 'dm1',
  disabled = false,
}: Partial<{
  value: SnfValue;
  onChange: (v: SnfValue) => void;
  signals: { value: string; label: string }[];
  allSignals: { value: string; label: string }[];
  features: AgentFeatures | null;
  featuresLoadFailed: boolean;
  campaignName: string;
  restrictToDecoderManifest: string;
  disabled: boolean;
}>) {
  return (
    <StoreAndForwardPartitions
      value={value}
      onChange={onChange}
      signals={signals}
      allSignals={allSignals}
      features={features}
      featuresLoadFailed={featuresLoadFailed}
      campaignName={campaignName}
      restrictToDecoderManifest={restrictToDecoderManifest}
      disabled={disabled}
    />
  );
}

// ---------------------------------------------------------------------------
// Tests: disabled state when feature is off
// ---------------------------------------------------------------------------

describe('StoreAndForwardPartitions — feature off', () => {
  it('the master toggle is disabled when store_and_forward is false', () => {
    render(<Wrapper features={featuresOff} />);
    const toggles = createWrapper(document.body).findAllToggles();
    const masterToggle = toggles.find((t) =>
      t.getElement().textContent?.includes('Store on the car'),
    );
    expect(masterToggle, 'master toggle not found').toBeTruthy();
    expect(masterToggle!.findNativeInput().getElement().disabled).toBe(true);
  });

  it('reason text is shown when feature is off', () => {
    render(<Wrapper features={featuresOff} />);
    expect(
      screen.getByText(/Store and forward requires firmware 2\.1\+/),
    ).toBeInTheDocument();
  });

  it('shows "Loading agent features…" when features is null', () => {
    render(<Wrapper features={null} />);
    expect(screen.getByText(/Loading agent features/)).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// Tests: enabled state when feature is on
// ---------------------------------------------------------------------------

describe('StoreAndForwardPartitions — feature on', () => {
  it('the master toggle is NOT disabled when store_and_forward is true', () => {
    render(<Wrapper features={featuresOn} />);
    const toggles = createWrapper(document.body).findAllToggles();
    const masterToggle = toggles.find((t) =>
      t.getElement().textContent?.includes('Store on the car'),
    );
    expect(masterToggle, 'master toggle not found').toBeTruthy();
    expect(masterToggle!.findNativeInput().getElement().disabled).toBe(false);
  });

  it('no reason text when feature is on', () => {
    render(<Wrapper features={featuresOn} />);
    expect(screen.queryByText(/requires firmware/)).toBeNull();
  });
});

// ---------------------------------------------------------------------------
// Tests: adding a partition calls onChange with two partitions
// ---------------------------------------------------------------------------

describe('StoreAndForwardPartitions — add partition', () => {
  it('adding a partition while enabled calls onChange with two partitions', async () => {
    const onChange = vi.fn();
    // Start with one partition and S&F enabled
    const value: SnfValue = {
      enabled: true,
      partitions: [newPartition(0)],
      signalPartition: {},
    };
    render(<Wrapper features={featuresOn} value={value} onChange={onChange} />);

    // Find the "Add partition" button
    const wrapper = createWrapper(document.body);
    const buttons = wrapper.findAllButtons();
    const addButton = buttons.find(
      (b) => b.getElement().textContent?.trim() === 'Add partition',
    );
    expect(addButton, '"Add partition" button not found').toBeTruthy();

    await act(async () => {
      addButton!.click();
    });

    expect(onChange).toHaveBeenCalledOnce();
    const newValue: SnfValue = onChange.mock.calls[0][0];
    expect(newValue.partitions).toHaveLength(2);
  });
});

// ---------------------------------------------------------------------------
// W4: features body without expected keys — gate stays closed, reason shown
// Mutant U6: `features !== null && features.features?.store_and_forward !== false`
//   With {} features, `features !== null` and `store_and_forward === undefined !== false`
//   so featureOn = true → toggle enabled.
//   The test expects disabled → FAILS. ✓
// ---------------------------------------------------------------------------

describe('StoreAndForwardPartitions — W4: error/empty features body stays closed', () => {
  it('master toggle is disabled and shows reason when features is {} (no keys)', () => {
    render(<Wrapper features={{} as any} />);
    const toggles = createWrapper(document.body).findAllToggles();
    const masterToggle = toggles.find((t) =>
      t.getElement().textContent?.includes('Store on the car'),
    );
    expect(masterToggle, 'master toggle not found').toBeTruthy();
    expect(masterToggle!.findNativeInput().getElement().disabled).toBe(true);
    expect(screen.getByText(/Couldn't read this deployment's agent features/)).toBeInTheDocument();
  });

  it('master toggle is disabled and shows reason when features is {error: "x"} (error body)', () => {
    render(<Wrapper features={{ error: 'x' } as any} />);
    const toggles = createWrapper(document.body).findAllToggles();
    const masterToggle = toggles.find((t) =>
      t.getElement().textContent?.includes('Store on the car'),
    );
    expect(masterToggle, 'master toggle not found').toBeTruthy();
    expect(masterToggle!.findNativeInput().getElement().disabled).toBe(true);
    expect(screen.getByText(/Couldn't read this deployment's agent features/)).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// W6 (adapted to keys): renaming a partition keeps signalPartition entries stable
// Mutant "no stable key": handlePartitionChange re-keys by ID on every keystroke →
//   after rename, signal 5's key is 'critical' (the new ID), not p2.key →
//   the assertion `signalPartition['5'] === p2.key` fails. ✓
// ---------------------------------------------------------------------------

describe('StoreAndForwardPartitions — W6 (adapted to keys): rename keeps stable key', () => {
  it('renaming partition_2 to critical: signalPartition[5] stays on p2.key, partition id changes', async () => {
    const onChange = vi.fn();
    const p1 = newPartition(0); // partition_1
    const p2 = newPartition(1); // partition_2
    const value: SnfValue = {
      enabled: true,
      partitions: [p1, p2],
      signalPartition: { '5': p2.key }, // signal 5 assigned to partition_2's stable key
    };
    render(
      <Wrapper
        features={featuresOn}
        value={value}
        onChange={onChange}
        signals={[{ value: '5', label: 'Signal 5' }]}
        allSignals={[{ value: '5', label: 'Signal 5' }]}
      />,
    );

    // Expand the partition_2 expandable section
    const wrapper = createWrapper(document.body);
    const expSections = wrapper.findAllExpandableSections();
    const p2Section = expSections.find((s) =>
      s.findHeader()?.getElement()?.textContent?.includes('partition_2'),
    );
    expect(p2Section, 'partition_2 section not found').toBeTruthy();
    await act(async () => { p2Section!.findHeader()!.click(); });

    // Find the Partition ID input that shows 'partition_2'
    const inputs = wrapper.findAllInputs();
    const partitionIdInput = inputs.find(
      (i) => i.findNativeInput().getElement().value === 'partition_2',
    );
    expect(partitionIdInput, 'partition_2 ID input not found').toBeTruthy();

    await act(async () => { partitionIdInput!.setInputValue('critical'); });

    expect(onChange).toHaveBeenCalled();
    const lastCall: SnfValue = onChange.mock.calls[onChange.mock.calls.length - 1][0];
    // The partition id changed
    const renamedPartition = lastCall.partitions.find((p) => p.key === p2.key);
    expect(renamedPartition, 'renamed partition not found by key').toBeTruthy();
    expect(renamedPartition!.id).toBe('critical');
    // The signal assignment is still keyed by p2.key (stable — not the new id)
    expect(lastCall.signalPartition['5']).toBe(p2.key);
  });
});

// ---------------------------------------------------------------------------
// W8: stable key means renaming through a colliding ID does NOT merge signals
// Mutant "re-key by editable ID": handlePartitionChange re-keys signalPartition on
//   every id change. When partition_3 passes through 'partition_2' (a colliding id),
//   re-keying merges signal 5 (from partition_2) with signal 6 (from partition_3).
//   snfSchemeFields then writes both on 'partition_20' → assertion fails. ✓
// ---------------------------------------------------------------------------

describe('StoreAndForwardPartitions — W8: rename through colliding ID does not merge signals', () => {
  it('partitions 1..3, signal 5 on p2, signal 6 on p3; rename p3 partition_→partition_2→partition_20', async () => {
    const p1 = newPartition(0); // partition_1
    const p2 = newPartition(1); // partition_2
    const p3 = newPartition(2); // partition_3
    // Set valid upload expressions so snfSchemeFields works
    for (const p of [p1, p2, p3]) {
      p.uploadMode = 'expression';
      p.uploadExpression = `signal(${p1 === p ? 1 : p2 === p ? 2 : 3}) > 0`;
    }

    const initial: SnfValue = {
      enabled: true,
      partitions: [p1, p2, p3],
      // signal 5 on partition_2 (p2.key), signal 6 on partition_3 (p3.key)
      signalPartition: { '5': p2.key, '6': p3.key },
    };

    let currentSnf: SnfValue = initial;

    function StatefulWrapper() {
      const [snf, setSnf] = useState<SnfValue>(initial);
      return (
        <StoreAndForwardPartitions
          value={snf}
          onChange={(v) => { setSnf(v); currentSnf = v; }}
          signals={[
            { value: '5', label: 'Signal 5' },
            { value: '6', label: 'Signal 6' },
          ]}
          allSignals={[]}
          features={featuresOn}
          campaignName="test-campaign"
          restrictToDecoderManifest="dm1"
        />
      );
    }

    render(<StatefulWrapper />);

    // Expand partition_3 section
    const wrapper = createWrapper(document.body);
    const expSections = wrapper.findAllExpandableSections();
    const p3Section = expSections.find((s) =>
      s.findHeader()?.getElement()?.textContent?.includes('partition_3'),
    );
    expect(p3Section, 'partition_3 expandable section not found').toBeTruthy();
    await act(async () => { p3Section!.findHeader()!.click(); });

    // Find the Partition ID input showing 'partition_3'
    const inputs = wrapper.findAllInputs();
    const partitionIdInput = inputs.find(
      (i) => i.findNativeInput().getElement().value === 'partition_3',
    );
    expect(partitionIdInput, 'partition_3 ID input not found').toBeTruthy();

    // Rename partition_3 → partition_20, passing through the colliding value 'partition_2'
    await act(async () => { partitionIdInput!.setInputValue('partition_'); });
    await act(async () => { partitionIdInput!.setInputValue('partition_2'); }); // collides with p2!
    await act(async () => { partitionIdInput!.setInputValue('partition_20'); });

    // Build the POST body using the final state
    const result = snfSchemeFields(currentSnf, [5, 6]);
    const signalOptions = result.signalOptions as Record<string, { dataPartitionId: string }> | undefined;

    // Both signals must be present (p2: 5, p3: 6)
    expect(signalOptions, 'signalOptions must be defined').toBeDefined();
    // Signal 5 stays on partition_2 (p2 was NOT renamed)
    expect(signalOptions!['5'].dataPartitionId).toBe('partition_2');
    // Signal 6 follows partition_3 → now partition_20
    expect(signalOptions!['6'].dataPartitionId).toBe('partition_20');
    // Mutation guard: re-keying would merge both onto 'partition_20'
    expect(signalOptions!['5'].dataPartitionId).not.toBe('partition_20');
  });
});

// ---------------------------------------------------------------------------
// Suggestion 1: load-failed state shows "Couldn't read" instead of "Loading"
// Mutant: drop `featuresLoadFailed` from disabledReason logic →
//   features=null still shows "Loading agent features…" → assertion fails. ✓
// ---------------------------------------------------------------------------

describe('StoreAndForwardPartitions — Suggestion 1: load-failed reason', () => {
  it('shows "Couldn\'t read" when features is null and featuresLoadFailed=true (403 case)', () => {
    render(<Wrapper features={null} featuresLoadFailed={true} />);
    expect(
      screen.getByText(/Couldn't read this deployment's agent features/),
    ).toBeInTheDocument();
    // Toggle disabled
    const toggles = createWrapper(document.body).findAllToggles();
    const masterToggle = toggles.find((t) =>
      t.getElement().textContent?.includes('Store on the car'),
    )!;
    expect(masterToggle.findNativeInput().getElement().disabled).toBe(true);
  });

  it('shows "Couldn\'t read" when features is null and body had no features key (featuresLoadFailed=true)', () => {
    render(<Wrapper features={null} featuresLoadFailed={true} />);
    expect(
      screen.getByText(/Couldn't read this deployment's agent features/),
    ).toBeInTheDocument();
  });

  it('shows "Loading" when features is null and featuresLoadFailed=false (still loading)', () => {
    render(<Wrapper features={null} featuresLoadFailed={false} />);
    expect(screen.getByText(/Loading agent features/)).toBeInTheDocument();
    expect(screen.queryByText(/Couldn't read/)).toBeNull();
  });
});


// ---------------------------------------------------------------------------
// W10: signal assignment select and partition removal are covered by this test.
//
// Three partitions; assign signal 5 to partition_2 and signal 6 to partition_3
// through the table's selects; assert the POST shape; click "Remove partition"
// on partition_2; assert the resulting partitions and signal assignments.
//
// Mutants caught:
//   K4 removal clears every assignment → signal 6 drops from signalOptions → FAILS ✓
//   K5 removal keeps only removed partition's entries (inverted condition) →
//      signal 6 drops from signalOptions → FAILS ✓
//   K7 removal always drops index 0 (partition_1 removed instead of partition_2) →
//      partition list wrong, signal 5 still present → FAILS ✓
//   K8 select stores option label (partition ID) instead of key →
//      snfSchemeFields can't resolve the ID as a valid key →
//      signalOptions is empty → FAILS ✓
// ---------------------------------------------------------------------------

describe('StoreAndForwardPartitions — W10: select assigns and removal clears correctly', () => {
  it('assign signals through selects, remove partition_2, assert state and POST shape', async () => {
    // Three partitions with expression upload conditions so snfSchemeFields works
    const p1 = newPartition(0); // partition_1
    const p2 = newPartition(1); // partition_2
    const p3 = newPartition(2); // partition_3
    for (const p of [p1, p2, p3]) {
      p.uploadMode = 'expression';
      p.uploadExpression = `signal(1) > 0`;
    }

    const initial: SnfValue = {
      enabled: true,
      partitions: [p1, p2, p3],
      signalPartition: {},
    };

    let currentSnf: SnfValue = initial;

    function StatefulW() {
      const [snf, setSnf] = useState<SnfValue>(initial);
      return (
        <StoreAndForwardPartitions
          value={snf}
          onChange={(v) => { setSnf(v); currentSnf = v; }}
          signals={[
            { value: '5', label: 'Signal 5' },
            { value: '6', label: 'Signal 6' },
          ]}
          allSignals={[]}
          features={featuresOn}
          campaignName="test-campaign"
          restrictToDecoderManifest="dm1"
        />
      );
    }

    render(<StatefulW />);

    // Expand the outer S&F section (defaultExpanded=false)
    const wrapper = createWrapper(document.body);
    const outerSection = wrapper.findAllExpandableSections()[0];
    expect(outerSection, 'outer S&F section not found').toBeTruthy();
    await act(async () => { outerSection.findHeader()!.click(); });

    // Wait for the signal assignment table heading to appear
    await waitFor(() => {
      expect(screen.getByText('Signal partition assignment')).toBeInTheDocument();
    });

    // Find the two assignment selects — they are the only selects whose trigger text
    // matches a partition name ('partition_1', 'partition_2', or 'partition_3').
    const findAssignmentSelects = () =>
      wrapper.findAllSelects().filter((sel) => {
        try {
          const text = sel.findTrigger()?.getElement()?.textContent?.trim();
          return text === 'partition_1' || text === 'partition_2' || text === 'partition_3';
        } catch { return false; }
      });

    await waitFor(() => {
      expect(findAssignmentSelects()).toHaveLength(2);
    });

    const [signal5Select, signal6Select] = findAssignmentSelects();

    // Assign signal 5 → partition_2 (option 2, 1-indexed: partition_1=1, partition_2=2, partition_3=3)
    act(() => { signal5Select.openDropdown(); });
    act(() => { signal5Select.selectOption(2); });

    // Assign signal 6 → partition_3 (option 3)
    act(() => { signal6Select.openDropdown(); });
    act(() => { signal6Select.selectOption(3); });

    // K8 guard: signalPartition stores stable keys, not partition ID strings
    expect(currentSnf.signalPartition['5']).toBe(p2.key);
    expect(currentSnf.signalPartition['6']).toBe(p3.key);

    // Assert POST shape: signalOptions has partition_2 for signal 5, partition_3 for signal 6
    {
      const result = snfSchemeFields(currentSnf, [5, 6]);
      const opts = result.signalOptions as Record<string, { dataPartitionId: string }> | undefined;
      expect(opts, 'signalOptions must be defined after assignment').toBeDefined();
      expect(opts!['5']?.dataPartitionId).toBe('partition_2');
      expect(opts!['6']?.dataPartitionId).toBe('partition_3');
    }

    // Expand partition_2 section and click "Remove partition" on it
    const expSections = wrapper.findAllExpandableSections();
    const p2Section = expSections.find((s) =>
      s.findHeader()?.getElement()?.textContent?.includes('partition_2'),
    );
    expect(p2Section, 'partition_2 expandable section not found').toBeTruthy();
    await act(async () => { p2Section!.findHeader()!.click(); });

    // Find "Remove partition" buttons. With partition_1 (expanded by default) and partition_2
    // (just expanded), two Remove buttons are visible. The one for partition_2 is second in DOM.
    await waitFor(() => {
      const removeButtons = wrapper.findAllButtons().filter((b) =>
        b.getElement().textContent?.trim() === 'Remove partition',
      );
      expect(removeButtons.length).toBeGreaterThanOrEqual(2);
    });

    const removeButtons = wrapper.findAllButtons().filter((b) =>
      b.getElement().textContent?.trim() === 'Remove partition',
    );
    // partition_1 is index 0 in DOM, partition_2 is index 1
    await act(async () => { removeButtons[1].click(); });

    // Assert: partitions are [partition_1, partition_3]
    expect(currentSnf.partitions).toHaveLength(2);
    expect(currentSnf.partitions.map((p) => p.id)).toEqual(['partition_1', 'partition_3']);

    // Assert: signal 5 has no signalOptions entry (removed partition → drops to default)
    // Assert: signal 6 stays on partition_3
    {
      const result = snfSchemeFields(currentSnf, [5, 6]);
      const opts = result.signalOptions as Record<string, { dataPartitionId: string }> | undefined;
      expect(opts?.['5']).toBeUndefined();
      expect(opts!['6']?.dataPartitionId).toBe('partition_3');
    }
  });
});

// ---------------------------------------------------------------------------
// T7.3 — CMS upload-on-request preset visibility
//
// MUST4: shown only when upload_on_request feature is on; hidden otherwise.
//
// Mutant-FeatureOff: remove the `upload_on_request` guard so the toggle always
//   renders → "MUST4-Mutant: toggle NOT visible when feature absent" asserts
//   queryByText('When requested from CMS') is null → test FAILS ✓
// ---------------------------------------------------------------------------

describe('StoreAndForwardPartitions — T7.3: CMS upload-on-request preset visibility', () => {
  const featuresOnWithUploadRequest: AgentFeatures = {
    features: { store_and_forward: true, upload_on_request: true },
    bufferAboveOne: true,
    storeAndForward: { maxPartitionBytes: 100 * 2 ** 20 },
    reasons: {},
  };

  // A value with S&F enabled and one partition so the partition UI renders.
  const enabledOnePartition: SnfValue = (() => {
    const p = newPartition(0);
    p.uploadMode = 'expression';
    p.uploadExpression = '';
    return { enabled: true, partitions: [p], signalPartition: {} };
  })();

  /** Render, expand the outer "Store and forward" section, return the wrapper. */
  async function renderAndExpand(
    features: AgentFeatures | null,
    value: SnfValue = enabledOnePartition,
  ) {
    render(<Wrapper features={features} value={value} />);
    const wrapper = createWrapper(document.body);
    const outerSection = wrapper.findAllExpandableSections()[0];
    expect(outerSection, 'outer S&F section not found').toBeTruthy();
    await act(async () => {
      outerSection.findHeader()!.click();
    });
    return wrapper;
  }

  it('MUST4: preset toggle is visible when upload_on_request is on', async () => {
    await renderAndExpand(featuresOnWithUploadRequest);
    expect(screen.getByText('When requested from CMS')).toBeInTheDocument();
  });

  // Mutant-FeatureOff catches this: remove the `uploadOnRequestOn &&` guard →
  // toggle renders even without the feature → queryByText is not null → FAILS ✓
  it('MUST4-Mutant: preset toggle is NOT visible when upload_on_request is absent', async () => {
    // featuresOn has store_and_forward=true but no upload_on_request key
    await renderAndExpand(featuresOn);
    expect(screen.queryByText('When requested from CMS')).toBeNull();
  });

  it('MUST4-Mutant: preset toggle is NOT visible when features is null', async () => {
    // S&F not functional but we still check the DOM
    render(<Wrapper features={null} value={enabledOnePartition} />);
    expect(screen.queryByText('When requested from CMS')).toBeNull();
  });

  it('MUST4-Mutant: preset toggle is NOT visible when upload_on_request is explicitly false', async () => {
    const featuresNoUpload: AgentFeatures = {
      features: { store_and_forward: true, upload_on_request: false },
      bufferAboveOne: true,
      storeAndForward: {},
      reasons: {},
    };
    await renderAndExpand(featuresNoUpload);
    expect(screen.queryByText('When requested from CMS')).toBeNull();
  });

  it('help text is shown alongside the preset toggle when feature is on', async () => {
    await renderAndExpand(featuresOnWithUploadRequest);
    expect(screen.getByText(/Request stored data upload/)).toBeInTheDocument();
  });
});

// ---------------------------------------------------------------------------
// W4: toggle handler uses uploadExpressionOf(p) in both modes
//
// Mutant "old-base": `base = p.uploadMode === 'expression' ? p.uploadExpression : ''`
//   For a builder partition with signal(99)==0, old code gives base='', so
//   the resulting expression is 'signal(1350) == 1' (drops existing condition).
//   The test expects 'signal(1350) == 1 && (signal(99) == 0)' → FAILS ✓
// ---------------------------------------------------------------------------

describe('StoreAndForwardPartitions — W4: toggle on/off combines with existing condition', () => {
  const featuresOnWithUploadRequest: AgentFeatures = {
    features: { store_and_forward: true, upload_on_request: true },
    bufferAboveOne: true,
    storeAndForward: { maxPartitionBytes: 100 * 2 ** 20 },
    reasons: {},
  };

  /** Expand the outer S&F section and return the wrapper. */
  async function renderAndExpand(
    value: SnfValue,
    onChange: (v: SnfValue) => void,
  ) {
    render(
      <Wrapper
        features={featuresOnWithUploadRequest}
        value={value}
        onChange={onChange}
      />,
    );
    const wrapper = createWrapper(document.body);
    const outerSection = wrapper.findAllExpandableSections()[0];
    expect(outerSection, 'outer S&F section not found').toBeTruthy();
    await act(async () => { outerSection.findHeader()!.click(); });
    return wrapper;
  }

  it('builder partition with signal(99)==0 → toggle on → combines as signal(1350)==1 && (signal(99)==0)', async () => {
    const onChange = vi.fn();
    const p = newPartition(0);
    // builder mode: single row signal(99) == 0
    p.uploadMode = 'builder';
    p.uploadBuilder = { mode: 'match_all', rows: [{ kind: 'comparison', signalId: 99, op: '==', threshold: 0 }] };
    const value: SnfValue = { enabled: true, partitions: [p], signalPartition: {} };

    const wrapper = await renderAndExpand(value, onChange);

    const toggles = wrapper.findAllToggles();
    const presetsToggle = toggles.find((t) =>
      t.getElement().textContent?.includes('When requested from CMS'),
    );
    expect(presetsToggle, 'preset toggle not found').toBeTruthy();

    await act(async () => { presetsToggle!.findNativeInput().click(); });

    expect(onChange).toHaveBeenCalled();
    const updatedSnf: SnfValue = onChange.mock.calls[onChange.mock.calls.length - 1][0];
    const updatedPartition = updatedSnf.partitions[0];
    expect(updatedPartition.uploadMode).toBe('expression');
    expect(updatedPartition.uploadExpression).toBe('signal(1350) == 1 && (signal(99) == 0)');
  });

  it('builder partition with signal(99)==0 → toggle on → off → back to signal(99)==0', async () => {
    const onChange = vi.fn();
    const p = newPartition(0);
    p.uploadMode = 'builder';
    p.uploadBuilder = { mode: 'match_all', rows: [{ kind: 'comparison', signalId: 99, op: '==', threshold: 0 }] };
    const value: SnfValue = { enabled: true, partitions: [p], signalPartition: {} };

    // After toggle on the partition becomes expression mode; simulate that for toggle off
    const pOn = {
      ...p,
      uploadMode: 'expression' as const,
      uploadExpression: 'signal(1350) == 1 && (signal(99) == 0)',
    };
    const valueOn: SnfValue = { enabled: true, partitions: [pOn], signalPartition: {} };
    const onChange2 = vi.fn();

    const wrapper = await renderAndExpand(valueOn, onChange2);

    const toggles = wrapper.findAllToggles();
    const presetsToggle = toggles.find((t) =>
      t.getElement().textContent?.includes('When requested from CMS'),
    );
    expect(presetsToggle, 'preset toggle not found').toBeTruthy();

    // The toggle should be checked (preset is leading)
    expect(presetsToggle!.findNativeInput().getElement().checked).toBe(true);

    await act(async () => { presetsToggle!.findNativeInput().click(); });

    expect(onChange2).toHaveBeenCalled();
    const updatedSnf: SnfValue = onChange2.mock.calls[onChange2.mock.calls.length - 1][0];
    expect(updatedSnf.partitions[0].uploadExpression).toBe('signal(99) == 0');
  });

  it('expression partition with signal(99)==0 → toggle on → combines correctly', async () => {
    const onChange = vi.fn();
    const p = newPartition(0);
    p.uploadMode = 'expression';
    p.uploadExpression = 'signal(99) == 0';
    const value: SnfValue = { enabled: true, partitions: [p], signalPartition: {} };

    const wrapper = await renderAndExpand(value, onChange);

    const toggles = wrapper.findAllToggles();
    const presetsToggle = toggles.find((t) =>
      t.getElement().textContent?.includes('When requested from CMS'),
    );
    expect(presetsToggle, 'preset toggle not found').toBeTruthy();

    await act(async () => { presetsToggle!.findNativeInput().click(); });

    expect(onChange).toHaveBeenCalled();
    const updatedSnf: SnfValue = onChange.mock.calls[onChange.mock.calls.length - 1][0];
    expect(updatedSnf.partitions[0].uploadExpression).toBe('signal(1350) == 1 && (signal(99) == 0)');
    expect(updatedSnf.partitions[0].uploadMode).toBe('expression');
  });

  it('empty condition → toggle on → exactly signal(1350)==1', async () => {
    const onChange = vi.fn();
    const p = newPartition(0);
    p.uploadMode = 'expression';
    p.uploadExpression = '';
    const value: SnfValue = { enabled: true, partitions: [p], signalPartition: {} };

    const wrapper = await renderAndExpand(value, onChange);

    const toggles = wrapper.findAllToggles();
    const presetsToggle = toggles.find((t) =>
      t.getElement().textContent?.includes('When requested from CMS'),
    );
    expect(presetsToggle, 'preset toggle not found').toBeTruthy();

    await act(async () => { presetsToggle!.findNativeInput().click(); });

    expect(onChange).toHaveBeenCalled();
    const snfOn: SnfValue = onChange.mock.calls[onChange.mock.calls.length - 1][0];
    expect(snfOn.partitions[0].uploadExpression).toBe('signal(1350) == 1');
    expect(snfOn.partitions[0].uploadMode).toBe('expression');
  });

  it('preset-only expression → toggle off → back to empty string', async () => {
    const onChange = vi.fn();
    const p = newPartition(0);
    p.uploadMode = 'expression';
    p.uploadExpression = 'signal(1350) == 1';
    const value: SnfValue = { enabled: true, partitions: [p], signalPartition: {} };

    const wrapper = await renderAndExpand(value, onChange);

    const toggles = wrapper.findAllToggles();
    const presetsToggle = toggles.find((t) =>
      t.getElement().textContent?.includes('When requested from CMS'),
    );
    expect(presetsToggle, 'preset toggle not found').toBeTruthy();
    expect(presetsToggle!.findNativeInput().getElement().checked).toBe(true);

    await act(async () => { presetsToggle!.findNativeInput().click(); });

    expect(onChange).toHaveBeenCalled();
    const snfOff: SnfValue = onChange.mock.calls[onChange.mock.calls.length - 1][0];
    expect(snfOff.partitions[0].uploadExpression).toBe('');
  });
});

// ---------------------------------------------------------------------------
// T10A.1: disabled prop — in-flight save protection for the master Toggle
//
// Mutants (scratch copies under /private/tmp/t10a1-mut/ only):
//   M-SNF-MASTER: drop `|| disabled` from the master toggle's disabled condition →
//     with features=featuresOn (featureOn=true), the master toggle is NOT disabled →
//     first assertion (`disabled === true`) fails. ✓
//   M-SNF-CV: drop `disabled={editSubmitting}` from CampaignViewer →
//     master toggle NOT disabled in the CampaignViewer-level test → fails. ✓
// ---------------------------------------------------------------------------

describe('StoreAndForwardPartitions — T10A.1 disabled prop: in-flight save protection', () => {
  it('disabled=true: master toggle native input is disabled even when featureOn=true (M-SNF-MASTER caught)', () => {
    render(<Wrapper features={featuresOn} disabled={true} />);
    const toggles = createWrapper(document.body).findAllToggles();
    const masterToggle = toggles.find((t) =>
      t.getElement().textContent?.includes('Store on the car'),
    )!;
    expect(masterToggle, 'master toggle not found').toBeTruthy();
    expect(masterToggle.findNativeInput().getElement().disabled).toBe(true);
  });

  it('disabled=true: clicking master toggle label text fires no onChange (M-SNF-MASTER caught)', () => {
    const onChange = vi.fn();
    render(<Wrapper features={featuresOn} onChange={onChange} disabled={true} />);
    const labelEl = screen.getByText('Store on the car and upload on a condition');
    act(() => { fireEvent.click(labelEl); });
    expect(onChange).not.toHaveBeenCalled();
  });

  it('disabled omitted (default false): master toggle label click calls onChange when featureOn=true (existing behaviour holds)', () => {
    const onChange = vi.fn();
    render(<Wrapper features={featuresOn} onChange={onChange} />);
    const toggles = createWrapper(document.body).findAllToggles();
    const masterToggle = toggles.find((t) =>
      t.getElement().textContent?.includes('Store on the car'),
    )!;
    expect(masterToggle, 'master toggle not found').toBeTruthy();
    act(() => { masterToggle.findNativeInput().click(); });
    expect(onChange).toHaveBeenCalledOnce();
    expect(onChange.mock.calls[0][0].enabled).toBe(true);
  });
});
