// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Test for create-vehicle form campaignSkipped display (FWE parity 2c T6.2b).
//
// MUST 3: a 201 body with campaignSkipped shows its reason after the vehicle is created.
// Mutant "campaignSkipped ignored": setCampaignSkipped(null) always → Alert absent → FAIL

import React from 'react';
import { render, screen, waitFor, act, fireEvent } from '@testing-library/react';
import { describe, it, expect, vi, beforeEach } from 'vitest';
import { MemoryRouter } from 'react-router-dom';
import { ApiContext, ApiContextValue } from '@/api/provider';
import type { FleetItem } from '@/types/fleet-types';

vi.mock('@/components/commons', () => ({
  InfoLink: () => null,
  TagsPanel: React.forwardRef((_props: any, _ref: any) => null),
}));

vi.mock('react-router-dom', async (importOriginal) => {
  const actual = (await importOriginal()) as Record<string, unknown>;
  return { ...actual, useNavigate: () => vi.fn() };
});

vi.mock('../../../../config/api', () => ({
  getRuntimeConfig: () => ({ apiEndpoint: 'http://localhost:5001/' }),
}));

vi.mock('../../../../utils/authFetch', () => ({
  authFetch: vi.fn(),
}));

vi.mock('@/api/vehicleModelRegistry', () => ({
  listModelManifests: vi.fn(),
  ModelManifestRegistryError: class ModelManifestRegistryError extends Error {
    statusCode: number;
    constructor(message: string, statusCode: number) {
      super(message);
      this.name = 'ModelManifestRegistryError';
      this.statusCode = statusCode;
    }
  },
}));

// FleetPicker calls useUserRole → useAuth → useSimpleAuth; mock it.
vi.mock('@/auth/useUserRole', () => ({
  useUserRole: () => ({
    isAdmin: true, isOperator: false, isViewer: false, isGuest: false, isConnectAgent: false,
    fleetIds: [] as string[],
  }),
}));

// Mock FleetPicker to auto-select the fleet so form guard passes.
const CMS_FLEET: FleetItem = {
  id: 'cms-fleet',
  fleetId: 'cms-fleet',
  name: 'CMS Fleet',
  data_source: 'vehicle-telemetry',
};

vi.mock('@/components/fleet-picker/FleetPicker', () => ({
  default: ({ onFleetItemChange, onChange }: any) => {
    // Immediately fire the callbacks to inject a fleet selection
    React.useEffect(() => {
      onChange?.('cms-fleet');
      onFleetItemChange?.(CMS_FLEET);
    }, []); // eslint-disable-line react-hooks/exhaustive-deps
    return <div data-testid="fleet-picker-mock">Fleet: CMS Fleet</div>;
  },
}));

let setInputDataRef: ((update: any) => void) | null = null;

vi.mock('../components/input-panel', () => ({
  CreateVehicleInputPanel: React.forwardRef((props: any, ref: any) => {
    setInputDataRef = props.setInputData;
    React.useImperativeHandle(ref, () => ({ validate: () => true }));
    return <div data-testid="cms-input-panel">CMS Input Panel</div>;
  }),
}));

vi.mock('../oem1', () => ({
  OEM1AddVehicleSubFlow: () => <div data-testid="oem1-sub-flow">OEM1 SubFlow</div>,
}));

import { FormFull } from '../components/form';
import { authFetch } from '../../../../utils/authFetch';
import * as modelRegistry from '@/api/vehicleModelRegistry';

const authFetchMock = vi.mocked(authFetch);

const ACTIVE_MODEL = {
  modelManifestName: 'MERIDIAN-ZEPHYR',
  modelManifestVersion: '1',
  displayName: 'Meridian Zephyr',
  status: 'ACTIVE' as const,
  decoderManifestRef: 'meridian-zephyr-v1',
};

function renderForm() {
  setInputDataRef = null;
  const client = { send: vi.fn().mockResolvedValue({ fleets: [CMS_FLEET] }) };
  const ctx = { client } as unknown as ApiContextValue;
  return render(
    <MemoryRouter>
      <ApiContext.Provider value={ctx}>
        <FormFull header={<div />} />
      </ApiContext.Provider>
    </MemoryRouter>,
  );
}

describe('Create Vehicle form — campaignSkipped shown in success modal', () => {
  beforeEach(() => {
    vi.clearAllMocks();
    setInputDataRef = null;
    localStorage.clear();
    window.history.replaceState({}, '', '/');
    vi.mocked(modelRegistry.listModelManifests).mockResolvedValue({
      modelManifests: [ACTIVE_MODEL],
    });
  });

  it('shows campaignSkipped reason in success modal when 201 body includes it', async () => {
    // Mutant "campaignSkipped ignored": setCampaignSkipped(null) always → Alert absent → this test fails
    const skipReason = 'RESTRICTED: restricted to meridian-azimuth-v1; this car uses meridian-zephyr-v1';
    authFetchMock.mockImplementation((url: URL | RequestInfo, opts?: RequestInit) => {
      if (opts?.method === 'POST' && String(url).includes('/api/v1/vehicles')) {
        return Promise.resolve({
          ok: true,
          status: 201,
          json: async () => ({
            vehicle: { vehicleId: 'TEST-VIN', vin: 'TEST-VIN' },
            campaignSkipped: {
              campaignTemplateRef: 'gps-pinned',
              reason: skipReason,
            },
          }),
          text: async () => JSON.stringify({}),
        } as unknown as Response);
      }
      // All other requests return a minimal ok response
      return Promise.resolve({
        ok: true,
        status: 200,
        json: async () => ({}),
        text: async () => '{}',
      } as unknown as Response);
    });

    renderForm();

    // Wait for the fleet to be selected (FleetPicker mock fires immediately)
    await waitFor(() => {
      expect(screen.getByTestId('fleet-picker-mock')).toBeInTheDocument();
    });

    // Inject modelManifestName so the vehicleSource guard passes
    act(() => {
      if (setInputDataRef) {
        setInputDataRef({ modelManifestName: ACTIVE_MODEL.modelManifestName });
      }
    });

    const submitBtn = screen.getByRole('button', { name: /Create vehicle/i });
    await act(async () => {
      fireEvent.click(submitBtn);
    });

    // Confirm the POST was made
    const vehiclePostCalls = authFetchMock.mock.calls.filter(([u, o]) =>
      (o as RequestInit)?.method === 'POST' && String(u).includes('/api/v1/vehicles'),
    );
    expect(vehiclePostCalls.length).toBeGreaterThan(0);

    // The success modal must show the campaignSkipped reason
    await waitFor(() => {
      expect(screen.getByTestId('campaign-skipped-alert')).toBeInTheDocument();
    });
    expect(screen.getByTestId('campaign-skipped-alert').textContent).toContain('RESTRICTED');
  });
});
