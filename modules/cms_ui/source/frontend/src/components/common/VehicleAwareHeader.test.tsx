// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * VehicleAwareHeader.test.tsx — render tests for VehicleAwareContentHeader,
 * VehicleAwareBreadcrumbs and renderHeaderButtons (review cycle 1 Critical +
 * Warning; cycle 2 remaining Warnings).
 *
 * Critical finding: the only prior tests for button wiring were source-text
 * scans that stayed green when `actions={headerActions ?? undefined}` was
 * deleted from the JSX — i.e. they checked presence, not behaviour.
 * These render tests exercise the actual wiring:
 *   - a config with buttons renders those buttons and clicking one fires onClick
 *   - the vehicle-detail branch renders no buttons
 *   - PageHeader receives the actions prop
 *   - the VIN appears in the h1 title for vehicle detail
 *   - the driver name appears in the h1 title for driver detail
 *   - breadcrumb items have the correct href
 *   - navigate is called on BreadcrumbGroup follow
 *
 * Mutations recorded (all confirmed to fail the respective test):
 *   R1: delete `actions={headerActions ?? undefined}` from the regular-page
 *       branch → "buttons render for regular pages" fails ✓
 *   R2: return early before rendering actions in vehicle-detail branch → "vehicle
 *       detail renders no buttons" stays green (correct: no actions expected)
 *   R3: hardcode `title="Vehicle Details"` → "VIN in title for vehicle detail" fails ✓
 *   R4 (M2): omit `navigate(e.detail.href)` from onFollow → "clicking a breadcrumb
 *       crumb calls navigate with its href" fails ✓  (corrected from prior false claim)
 *   R5: change `'Vehicle Management'` to `'Vehicles'` in vehicle-detail crumb
 *       → "vehicle-detail breadcrumbs include Vehicle Management" fails ✓
 */

import React from 'react';
import { render, screen, fireEvent } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { vi, describe, it, expect, beforeEach } from 'vitest';
import { VehicleAwareContentHeader, VehicleAwareBreadcrumbs, renderHeaderButtons } from './VehicleAwareHeader';
import { UI_ROUTES } from '../../utils/constants';

// ── Mock VehicleContext ───────────────────────────────────────────────────────
const mockUseVehicle = vi.fn();

vi.mock('../../contexts/VehicleContext', () => ({
  useVehicle: () => mockUseVehicle(),
}));

// ── Mock useNavigate ──────────────────────────────────────────────────────────
// Allows asserting navigate() calls without needing a real router.
const mockNavigate = vi.fn();
vi.mock('react-router-dom', async () => {
  const real = await vi.importActual<typeof import('react-router-dom')>('react-router-dom');
  return { ...real, useNavigate: () => mockNavigate };
});

function defaultVehicleContext(overrides: Partial<{ vehicleVin: string | null; driverName: string | null }> = {}) {
  return {
    vehicleVin: null,
    driverName: null,
    healthScore: null,
    healthScoreBreakdown: null,
    healthActiveDtcs: null,
    healthConnectionStatus: null,
    healthLastSeenAt: null,
    healthVehicleId: null,
    healthLoading: false,
    healthError: null,
    setVehicleVin: vi.fn(),
    setDriverName: vi.fn(),
    loadVehicleHealth: vi.fn(),
    ...overrides,
  };
}

function renderInRouter(ui: React.ReactElement) {
  return render(<MemoryRouter>{ui}</MemoryRouter>);
}

// ── renderHeaderButtons — onClick wiring (Critical fix, catches M9) ──────────

describe('renderHeaderButtons — onClick wiring', () => {
  it('renders a button with the given text', () => {
    const onClick = vi.fn();
    renderInRouter(
      renderHeaderButtons([{ text: 'Create Fleet', variant: 'primary', onClick }]) as React.ReactElement,
    );
    expect(screen.getByRole('button', { name: /create fleet/i })).toBeInTheDocument();
  });

  it('clicking a button calls its onClick handler (M9: dropped onClick is caught)', () => {
    const onClick = vi.fn();
    renderInRouter(
      renderHeaderButtons([{ text: 'Manage Fleets', onClick }]) as React.ReactElement,
    );
    fireEvent.click(screen.getByRole('button', { name: /manage fleets/i }));
    expect(onClick).toHaveBeenCalledTimes(1);
  });

  it('returns null for an empty buttons array', () => {
    const result = renderHeaderButtons([]);
    expect(result).toBeNull();
  });
});

// ── VehicleAwareContentHeader — button wiring (Critical fix) ─────────────────

describe('VehicleAwareContentHeader — button wiring', () => {
  beforeEach(() => {
    mockUseVehicle.mockReturnValue(defaultVehicleContext());
  });

  it('buttons render for regular pages and onClick fires', () => {
    const onClick = vi.fn();
    const actions = (
      <button data-testid="action-btn" onClick={onClick}>
        Create Fleet
      </button>
    );
    renderInRouter(
      <VehicleAwareContentHeader
        vehicleIdFromPath={null}
        tripIdFromPath={null}
        driverIdFromPath={null}
        staticTitle="Fleet Management"
        staticDescription="Manage fleets"
        headerActions={actions}
      />,
    );
    expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent('Fleet Management');
    const btn = screen.getByTestId('action-btn');
    expect(btn).toBeInTheDocument();
    fireEvent.click(btn);
    expect(onClick).toHaveBeenCalledTimes(1);
  });

  it('vehicle-detail branch renders no page-level buttons', () => {
    mockUseVehicle.mockReturnValue(defaultVehicleContext({ vehicleVin: 'VIN-001' }));
    const onClick = vi.fn();
    const actions = (
      <button data-testid="would-be-action" onClick={onClick}>
        Create Vehicle
      </button>
    );
    renderInRouter(
      <VehicleAwareContentHeader
        vehicleIdFromPath="veh-001"
        tripIdFromPath={null}
        driverIdFromPath={null}
        staticTitle={null}
        staticDescription={null}
        headerActions={actions}
      />,
    );
    expect(screen.queryByTestId('would-be-action')).not.toBeInTheDocument();
  });

  it('PageHeader renders actions when passed via headerActions', () => {
    const actions = <button data-testid="page-action">Manage Fleets</button>;
    renderInRouter(
      <VehicleAwareContentHeader
        vehicleIdFromPath={null}
        tripIdFromPath={null}
        driverIdFromPath={null}
        staticTitle="Dashboard"
        staticDescription="Overview"
        headerActions={actions}
      />,
    );
    expect(screen.getByTestId('page-action')).toBeInTheDocument();
  });

  it('trip detail restores "Back to Vehicle" action', () => {
    mockUseVehicle.mockReturnValue(defaultVehicleContext({ vehicleVin: 'VIN-TRIP-001' }));
    renderInRouter(
      <VehicleAwareContentHeader
        vehicleIdFromPath="path-id-trip-001"
        tripIdFromPath="TRIP-42"
        driverIdFromPath={null}
        staticTitle={null}
        staticDescription={null}
        headerActions={null}
      />,
    );
    expect(screen.getByRole('button', { name: /back to vehicle/i })).toBeInTheDocument();
  });
});

// ── VehicleAwareContentHeader — dynamic titles (Warning fix, catches M1, M3 via VIN) ──

describe('VehicleAwareContentHeader — dynamic titles', () => {
  it('VIN appears in h1 title for vehicle detail, not the path ID (M1 caught)', () => {
    // vehicleIdFromPath differs from vehicleVin so VIN fallback is distinguishable
    mockUseVehicle.mockReturnValue(defaultVehicleContext({ vehicleVin: '1HGCM82633A004352' }));
    renderInRouter(
      <VehicleAwareContentHeader
        vehicleIdFromPath="veh-path-123"
        tripIdFromPath={null}
        driverIdFromPath={null}
        staticTitle={null}
        staticDescription={null}
        headerActions={null}
      />,
    );
    expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent('1HGCM82633A004352');
    // Path ID must not appear instead of VIN
    expect(screen.getByRole('heading', { level: 1 })).not.toHaveTextContent('veh-path-123');
  });

  it('vehicleId fallback used when vehicleVin is null', () => {
    mockUseVehicle.mockReturnValue(defaultVehicleContext({ vehicleVin: null }));
    renderInRouter(
      <VehicleAwareContentHeader
        vehicleIdFromPath="path-id-fallback"
        tripIdFromPath={null}
        driverIdFromPath={null}
        staticTitle={null}
        staticDescription={null}
        headerActions={null}
      />,
    );
    expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent('path-id-fallback');
  });

  it('trip description shows VIN, not path ID (X7 caught)', () => {
    mockUseVehicle.mockReturnValue(defaultVehicleContext({ vehicleVin: 'VIN-TRIP-007' }));
    renderInRouter(
      <VehicleAwareContentHeader
        vehicleIdFromPath="path-id-trip-007"
        tripIdFromPath="TRIP-99"
        driverIdFromPath={null}
        staticTitle={null}
        staticDescription={null}
        headerActions={null}
      />,
    );
    const descEl = screen.getByText(/Trip TRIP-99/);
    expect(descEl.textContent).toContain('VIN-TRIP-007');
    expect(descEl.textContent).not.toContain('path-id-trip-007');
  });

  it('driver name appears in h1 title for driver detail (not static "Driver Details")', () => {    mockUseVehicle.mockReturnValue(defaultVehicleContext({ driverName: 'Alice Driver' }));
    renderInRouter(
      <VehicleAwareContentHeader
        vehicleIdFromPath={null}
        tripIdFromPath={null}
        driverIdFromPath="driver-42"
        staticTitle={null}
        staticDescription={null}
        headerActions={null}
      />,
    );
    expect(screen.getByRole('heading', { level: 1 })).toHaveTextContent('Alice Driver');
  });
});

// ── VehicleAwareContentHeader — Back to Vehicle click (Warning fix, catches M4) ──

describe('VehicleAwareContentHeader — Back to Vehicle click', () => {
  it('Back to Vehicle button navigates to /vehicles/management/{vehicleId} when clicked (M4 caught)', () => {
    mockNavigate.mockReset();
    mockUseVehicle.mockReturnValue(defaultVehicleContext({ vehicleVin: 'VIN-TRIP-001' }));
    renderInRouter(
      <VehicleAwareContentHeader
        vehicleIdFromPath="path-id-trip-001"
        tripIdFromPath="TRIP-42"
        driverIdFromPath={null}
        staticTitle={null}
        staticDescription={null}
        headerActions={null}
      />,
    );
    fireEvent.click(screen.getByRole('button', { name: /back to vehicle/i }));
    expect(mockNavigate).toHaveBeenCalledWith('/vehicles/management/path-id-trip-001');
  });
});

// ── VehicleAwareContentHeader — Help Info link (Warning fix, catches M5, M22) ──

describe('VehicleAwareContentHeader — Help Info link', () => {
  beforeEach(() => mockUseVehicle.mockReturnValue(defaultVehicleContext()));

  it('Info link renders on regular page when onHelpClick is provided (M5 caught)', () => {
    const onHelpClick = vi.fn();
    renderInRouter(
      <VehicleAwareContentHeader
        vehicleIdFromPath={null}
        tripIdFromPath={null}
        driverIdFromPath={null}
        staticTitle="Test Page"
        staticDescription="Desc"
        headerActions={null}
        onHelpClick={onHelpClick}
      />,
    );
    expect(screen.getByText('Info')).toBeInTheDocument();
  });

  it('clicking the Info link calls onHelpClick (M22 caught)', () => {
    const onHelpClick = vi.fn();
    renderInRouter(
      <VehicleAwareContentHeader
        vehicleIdFromPath={null}
        tripIdFromPath={null}
        driverIdFromPath={null}
        staticTitle="Test Page"
        staticDescription="Desc"
        headerActions={null}
        onHelpClick={onHelpClick}
      />,
    );
    fireEvent.click(screen.getByText('Info'));
    expect(onHelpClick).toHaveBeenCalledTimes(1);
  });

  it('Info link also renders on vehicle-detail branch when onHelpClick is provided', () => {
    mockUseVehicle.mockReturnValue(defaultVehicleContext({ vehicleVin: 'VIN-HELP' }));
    const onHelpClick = vi.fn();
    renderInRouter(
      <VehicleAwareContentHeader
        vehicleIdFromPath="veh-1"
        tripIdFromPath={null}
        driverIdFromPath={null}
        staticTitle={null}
        staticDescription={null}
        headerActions={null}
        onHelpClick={onHelpClick}
      />,
    );
    expect(screen.getByText('Info')).toBeInTheDocument();
  });

  it('Info link does not render when onHelpClick is absent', () => {
    renderInRouter(
      <VehicleAwareContentHeader
        vehicleIdFromPath={null}
        tripIdFromPath={null}
        driverIdFromPath={null}
        staticTitle="Test Page"
        staticDescription="Desc"
        headerActions={null}
      />,
    );
    expect(screen.queryByText('Info')).not.toBeInTheDocument();
  });

  it('Info link renders on trip branch when onHelpClick is provided', () => {
    mockUseVehicle.mockReturnValue(defaultVehicleContext({ vehicleVin: 'VIN-TRIP-HELP' }));
    const onHelpClick = vi.fn();
    renderInRouter(
      <VehicleAwareContentHeader
        vehicleIdFromPath="path-trip-help"
        tripIdFromPath="TRIP-HELP"
        driverIdFromPath={null}
        staticTitle={null}
        staticDescription={null}
        headerActions={null}
        onHelpClick={onHelpClick}
      />,
    );
    expect(screen.getByText('Info')).toBeInTheDocument();
  });

  it('Info link renders on driver branch when onHelpClick is provided (X10 caught)', () => {
    mockUseVehicle.mockReturnValue(defaultVehicleContext({ driverName: 'Driver X10' }));
    const onHelpClick = vi.fn();
    renderInRouter(
      <VehicleAwareContentHeader
        vehicleIdFromPath={null}
        tripIdFromPath={null}
        driverIdFromPath="driver-x10"
        staticTitle={null}
        staticDescription={null}
        headerActions={null}
        onHelpClick={onHelpClick}
      />,
    );
    expect(screen.getByText('Info')).toBeInTheDocument();
  });
});

// ── VehicleAwareBreadcrumbs — crumb hrefs and navigate on follow ──────────────

describe('VehicleAwareBreadcrumbs — crumb hrefs and navigate', () => {
  beforeEach(() => {
    mockUseVehicle.mockReturnValue(defaultVehicleContext({ vehicleVin: 'CRUMB-VIN-001' }));
    mockNavigate.mockReset();
  });

  it('vehicle-detail breadcrumbs show VIN (not path ID) as leaf crumb (M3 caught)', () => {
    // vehicleIdFromPath differs from vehicleVin — leaf crumb must show the VIN
    renderInRouter(
      <VehicleAwareBreadcrumbs
        vehicleIdFromPath="crumb-path-id"
        tripIdFromPath={null}
        driverIdFromPath={null}
        staticBreadcrumbs={[]}
      />,
    );
    // VIN must appear as leaf crumb text
    expect(screen.getAllByText('CRUMB-VIN-001').length).toBeGreaterThan(0);
    // Path ID must NOT appear
    expect(screen.queryByText('crumb-path-id')).not.toBeInTheDocument();
  });

  it('vehicle-detail breadcrumbs include "Vehicle Management" with correct href (M19 caught)', () => {
    renderInRouter(
      <VehicleAwareBreadcrumbs
        vehicleIdFromPath="crumb-path-id"
        tripIdFromPath={null}
        driverIdFromPath={null}
        staticBreadcrumbs={[]}
      />,
    );
    // Cloudscape renders each crumb item twice (accessible ghost + visible)
    const vmCrumbs = screen.getAllByText('Vehicle Management');
    expect(vmCrumbs.length).toBeGreaterThan(0);
    // The Vehicle Management link must point at VEHICLE_MANAGEMENT, not '/'
    const links = screen.getAllByRole('link');
    const vmLink = links.find((l) => l.textContent === 'Vehicle Management');
    expect(vmLink).toBeDefined();
    expect(vmLink).toHaveAttribute('href', UI_ROUTES.VEHICLE_MANAGEMENT);
  });

  it('clicking a breadcrumb crumb calls navigate with its href (M2 caught)', () => {
    renderInRouter(
      <VehicleAwareBreadcrumbs
        vehicleIdFromPath="crumb-path-id"
        tripIdFromPath={null}
        driverIdFromPath={null}
        staticBreadcrumbs={[]}
      />,
    );
    // Click the Home crumb link
    const homeLinks = screen.getAllByRole('link', { name: /home/i });
    fireEvent.click(homeLinks[0]);
    expect(mockNavigate).toHaveBeenCalledWith('/');
  });

  it('driver-detail breadcrumbs include "Driver Management" and the driver name', () => {
    mockUseVehicle.mockReturnValue(defaultVehicleContext({ driverName: 'Bob Driver' }));
    renderInRouter(
      <VehicleAwareBreadcrumbs
        vehicleIdFromPath={null}
        tripIdFromPath={null}
        driverIdFromPath="driver-99"
        staticBreadcrumbs={[]}
      />,
    );
    expect(screen.getAllByText('Driver Management').length).toBeGreaterThan(0);
    expect(screen.getAllByText('Bob Driver').length).toBeGreaterThan(0);
  });

  it('static breadcrumbs render for non-context routes', () => {
    mockUseVehicle.mockReturnValue(defaultVehicleContext());
    renderInRouter(
      <VehicleAwareBreadcrumbs
        vehicleIdFromPath={null}
        tripIdFromPath={null}
        driverIdFromPath={null}
        staticBreadcrumbs={[
          { text: 'Home', href: '/' },
          { text: 'Fleet Management', href: '/fleets' },
        ]}
      />,
    );
    expect(screen.getAllByText('Fleet Management').length).toBeGreaterThan(0);
  });

  it('trip breadcrumbs show VIN as vehicle crumb text, not path ID (X6 caught)', () => {
    mockUseVehicle.mockReturnValue(defaultVehicleContext({ vehicleVin: 'TRIP-VIN-006' }));
    renderInRouter(
      <VehicleAwareBreadcrumbs
        vehicleIdFromPath="path-trip-006"
        tripIdFromPath="TRIP-006"
        driverIdFromPath={null}
        staticBreadcrumbs={[]}
      />,
    );
    expect(screen.queryAllByText('TRIP-VIN-006').length).toBeGreaterThan(0);
    expect(screen.queryByText('path-trip-006')).not.toBeInTheDocument();
  });

  it('trip breadcrumbs vehicle crumb href points to /vehicles/management/<pathId> (X12 caught)', () => {
    mockUseVehicle.mockReturnValue(defaultVehicleContext({ vehicleVin: 'TRIP-VIN-006' }));
    renderInRouter(
      <VehicleAwareBreadcrumbs
        vehicleIdFromPath="path-trip-006"
        tripIdFromPath="TRIP-006"
        driverIdFromPath={null}
        staticBreadcrumbs={[]}
      />,
    );
    const links = screen.getAllByRole('link');
    const vinLink = links.find((l) => l.textContent === 'TRIP-VIN-006');
    expect(vinLink).toBeDefined();
    expect(vinLink).toHaveAttribute('href', '/vehicles/management/path-trip-006');
  });

  it('clicking Vehicle Management crumb calls navigate with VEHICLE_MANAGEMENT route (X11 caught)', () => {
    mockNavigate.mockReset();
    mockUseVehicle.mockReturnValue(defaultVehicleContext({ vehicleVin: 'CRUMB-VIN-001' }));
    renderInRouter(
      <VehicleAwareBreadcrumbs
        vehicleIdFromPath="crumb-path-id"
        tripIdFromPath={null}
        driverIdFromPath={null}
        staticBreadcrumbs={[]}
      />,
    );
    const vmLinks = screen.getAllByRole('link', { name: /vehicle management/i });
    fireEvent.click(vmLinks[0]);
    expect(mockNavigate).toHaveBeenCalledWith(UI_ROUTES.VEHICLE_MANAGEMENT);
  });
});
