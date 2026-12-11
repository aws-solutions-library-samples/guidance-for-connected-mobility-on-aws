// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * VehicleAwareContentHeader and VehicleAwareBreadcrumbs — Stage 2 page-header
 * components that read vehicle/driver context from VehicleContext.
 *
 * Extracted from App.tsx so they can be rendered and tested independently.
 * Both components are rendered inside VehicleProvider (via ContentLayout /
 * AppLayout in App.tsx), so the context is always available at runtime.
 *
 * See issues/2026-10-26-cms-high-contrast-header/ and App.tsx.
 */

import React from "react";
import { BreadcrumbGroup, Button, Link, SpaceBetween } from "@cloudscape-design/components";
import { useNavigate } from "react-router-dom";
import { PageHeader } from "./PageHeader";
import { useVehicle } from "../../contexts/VehicleContext";
import { UI_ROUTES } from "../../utils/constants";

// ---------------------------------------------------------------------------
// renderHeaderButtons — maps a page-config buttons array to rendered Cloudscape
// Buttons.  Exported so it can be render-tested directly (Critical fix: button
// onClick wiring must be verified by a test that catches M9 — dropping
// onClick={btn.onClick}).
// ---------------------------------------------------------------------------
export type PageConfigButton = {
  text: string;
  variant?: string;
  iconName?: string;
  onClick: () => void;
};

export function renderHeaderButtons(buttons: PageConfigButton[]): React.ReactNode {
  if (!buttons.length) return null;
  return (
    <SpaceBetween direction="horizontal" size="xs">
      {buttons.map((btn, i) => (
        <Button
          key={i}
          variant={btn.variant as any}
          iconName={btn.iconName as any}
          onClick={btn.onClick}
        >
          {btn.text}
        </Button>
      ))}
    </SpaceBetween>
  );
}

// ---------------------------------------------------------------------------
// VehicleAwareContentHeader — dynamic page title using vehicle context.
// Renders inside VehicleProvider (ContentLayout header), so useVehicle() works.
// No page-level action buttons for vehicle/driver detail: VehicleDetailHeader
// owns those and gates them per role (spec D4).
// ---------------------------------------------------------------------------
export const VehicleAwareContentHeader: React.FC<{
  vehicleIdFromPath: string | null;
  tripIdFromPath: string | null;
  driverIdFromPath: string | null;
  /** Pre-computed page title for non-context routes; null for vehicle/driver detail. */
  staticTitle: string | null;
  /** Pre-computed page description for non-context routes; null for vehicle/driver detail. */
  staticDescription: string | null;
  /** Pre-rendered action bar (from the page config action list); null for vehicle/driver detail. */
  headerActions: React.ReactNode;
  /**
   * Optional help-panel callback. When provided, renders a `Link variant="info"`
   * in the header's info slot on every branch. The base (pre-Stage-2) had a help
   * icon on every getPageConfig route; this restores it through the Cloudscape
   * Header info prop. Passed from App.tsx via onHelpClick={...}.
   */
  onHelpClick?: () => void;
}> = ({ vehicleIdFromPath, tripIdFromPath, driverIdFromPath, staticTitle, staticDescription, headerActions, onHelpClick }) => {
  const { vehicleVin, driverName } = useVehicle();
  const navigate = useNavigate();

  // Info link shown on every branch when a help handler is provided.
  const infoLink = onHelpClick ? (
    <Link variant="info" onFollow={(e) => { e.preventDefault(); onHelpClick(); }}>Info</Link>
  ) : undefined;

  // Trip detail — VIN shown in description, not title. "Back to Vehicle" action
  // restores the navigation that base ReactivePageHeader provided.
  if (vehicleIdFromPath && tripIdFromPath) {
    const vehicleDisplay = vehicleVin ?? vehicleIdFromPath;
    return (
      <PageHeader
        title="Trip Details"
        description={`Trip ${tripIdFromPath} · ${vehicleDisplay}`}
        actions={
          <Button iconName="arrow-left" onClick={() => navigate(`/vehicles/management/${vehicleIdFromPath}`)}>
            Back to Vehicle
          </Button>
        }
        info={infoLink}
      />
    );
  }

  // Vehicle detail — VIN as title; no page-level write buttons (VehicleDetailHeader
  // owns Edit/Schedule/Commands and gates them per role, spec D4).
  if (vehicleIdFromPath) {
    const displayName = vehicleVin ?? vehicleIdFromPath;
    return (
      <PageHeader
        title={displayName}
        description="View detailed information about this vehicle including status, trips, and telemetry data."
        info={infoLink}
      />
    );
  }

  // Driver detail — driver name as title
  if (driverIdFromPath) {
    const displayName = driverName ?? driverIdFromPath;
    return (
      <PageHeader
        title={displayName}
        description="View detailed information, trip history, and safety events for this driver."
        info={infoLink}
      />
    );
  }

  // Regular pages — use the pre-computed page config
  if (!staticTitle) return null;
  return (
    <PageHeader
      title={staticTitle}
      description={staticDescription ?? undefined}
      actions={headerActions ?? undefined}
      info={infoLink}
    />
  );
};

// ---------------------------------------------------------------------------
// VehicleAwareBreadcrumbs — dynamic breadcrumbs using vehicle context.
// Renders inside VehicleProvider (AppLayout breadcrumbs slot).
// ---------------------------------------------------------------------------
export const VehicleAwareBreadcrumbs: React.FC<{
  vehicleIdFromPath: string | null;
  tripIdFromPath: string | null;
  driverIdFromPath: string | null;
  staticBreadcrumbs: Array<{ text: string; href?: string }>;
}> = ({ vehicleIdFromPath, tripIdFromPath, driverIdFromPath, staticBreadcrumbs }) => {
  const { vehicleVin, driverName } = useVehicle();
  const navigate = useNavigate();

  let items: Array<{ text: string; href?: string }>;

  if (vehicleIdFromPath && tripIdFromPath) {
    const vehicleDisplay = vehicleVin ?? vehicleIdFromPath;
    items = [
      { text: 'Home', href: '/' },
      { text: 'Vehicle Management', href: UI_ROUTES.VEHICLE_MANAGEMENT },
      { text: vehicleDisplay, href: `/vehicles/management/${vehicleIdFromPath}` },
      { text: 'Trip Details' },
    ];
  } else if (vehicleIdFromPath) {
    const displayName = vehicleVin ?? vehicleIdFromPath;
    items = [
      { text: 'Home', href: '/' },
      { text: 'Vehicle Management', href: UI_ROUTES.VEHICLE_MANAGEMENT },
      { text: displayName },
    ];
  } else if (driverIdFromPath) {
    const displayName = driverName ?? driverIdFromPath;
    items = [
      { text: 'Home', href: '/' },
      { text: 'Driver Management', href: '/drivers' },
      { text: displayName },
    ];
  } else {
    items = staticBreadcrumbs;
  }

  if (items.length <= 1) return null;

  return (
    <BreadcrumbGroup
      items={items as any}
      ariaLabel="Breadcrumbs"
      onFollow={(e) => { e.preventDefault(); navigate(e.detail.href); }}
    />
  );
};
