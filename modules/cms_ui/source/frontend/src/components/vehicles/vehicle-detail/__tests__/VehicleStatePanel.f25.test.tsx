// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// F25.2 red tests: "All doors" fallback to four door locks when allDoorsLocked absent.
//
// Issue: after switching to FleetWise, the FWE campaign doesn't collect `allDoorsLocked`
// (the old MQTT-only composite signal). Instead it collects the four individual door-lock
// signals. The panel must derive the "All doors" state from the four door locks when
// `allDoorsLocked` is absent.
//
// These tests FAIL before the F25.2 changes because VehicleStatePanel reads only
// `allDoorsLocked` (via pickTelemetry) and shows "—" when it is absent.

import React from 'react';
import { render, screen, within } from '@testing-library/react';
import { describe, it, expect } from 'vitest';

import VehicleStatePanel from '../VehicleStatePanel';

// Fixture: four door locks present, all locked, allDoorsLocked absent
const FOUR_LOCKS_ALL_LOCKED = {
  doorLFLocked: '1.0',
  doorRFLocked: '1.0',
  doorLRLocked: '1.0',
  doorRRLocked: '1.0',
};

// Fixture: four door locks present, one unlocked
const FOUR_LOCKS_ONE_UNLOCKED = {
  doorLFLocked: '1.0',
  doorRFLocked: '0.0',
  doorLRLocked: '1.0',
  doorRRLocked: '1.0',
};

/** Find the nearest ancestor div that wraps both a label and a state value. */
function getRowByLabel(label: string): HTMLElement {
  const el = screen.getByText(label);
  // StateRow renders <div><Box>(label)</Box><StatusIndicator>...</StatusIndicator></div>
  // Walk up to find the div that directly contains the label element.
  let node: HTMLElement | null = el;
  while (node && node.tagName !== 'DIV') {
    node = node.parentElement;
  }
  // One more up — the StateRow's outer div
  if (node?.parentElement?.tagName === 'DIV') {
    return node.parentElement;
  }
  return node!;
}

describe('VehicleStatePanel: allDoorsLocked derived from four door locks', () => {
  it('All doors row shows "Locked" when four door locks all locked and allDoorsLocked absent', () => {
    // FAILS before fix: with allDoorsLocked absent, StateRow shows "—" not "Locked"
    render(<VehicleStatePanel latestTelemetry={FOUR_LOCKS_ALL_LOCKED} />);
    const row = getRowByLabel('All doors');
    // After fix: "Locked" appears in the All doors row
    expect(within(row).getByText('Locked')).toBeInTheDocument();
    // And "—" does NOT appear in this row (no pending state)
    expect(within(row).queryByText('—')).toBeNull();
  });

  it('All doors row shows "Unlocked" when one door lock is unlocked and allDoorsLocked absent', () => {
    // When any door lock is unlocked, "All doors" derived state is Unlocked
    render(<VehicleStatePanel latestTelemetry={FOUR_LOCKS_ONE_UNLOCKED} />);
    const row = getRowByLabel('All doors');
    expect(within(row).getByText('Unlocked')).toBeInTheDocument();
    expect(within(row).queryByText('—')).toBeNull();
  });

  it('allDoorsLocked present takes precedence over derived (no regression)', () => {
    // When allDoorsLocked is present, existing behaviour unchanged
    render(
      <VehicleStatePanel
        latestTelemetry={{
          allDoorsLocked: 1,
          doorLFLocked: '1.0',
          doorRFLocked: '1.0',
          doorLRLocked: '1.0',
          doorRRLocked: '1.0',
        }}
      />,
    );
    const row = getRowByLabel('All doors');
    expect(within(row).getByText('Locked')).toBeInTheDocument();
  });

  it('All doors row shows "—" when neither allDoorsLocked nor four door locks present', () => {
    render(<VehicleStatePanel latestTelemetry={{ ignitionOn: true }} />);
    const row = getRowByLabel('All doors');
    expect(within(row).getByText('—')).toBeInTheDocument();
  });

  it('All doors row shows "—" when only three of the four door locks present', () => {
    // Partial set: cannot derive — need all four present
    render(
      <VehicleStatePanel
        latestTelemetry={{
          doorLFLocked: '1.0',
          doorRFLocked: '1.0',
          doorLRLocked: '1.0',
          // doorRRLocked absent
        }}
      />,
    );
    const row = getRowByLabel('All doors');
    expect(within(row).getByText('—')).toBeInTheDocument();
  });
});
