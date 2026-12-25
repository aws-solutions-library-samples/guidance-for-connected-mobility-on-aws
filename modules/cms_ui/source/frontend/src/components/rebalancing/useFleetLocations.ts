// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// One /fleet-intelligence/locations read for a fleet, shared by the vehicle page's
// header (its compact "Location" value) and its Details tab (the Location section).
// The route scans the vehicles table to count each location's vehicles, so the page
// reads it once rather than per consumer (issue 2026-10-21-vehicle-page-location-block).

import { useEffect, useState } from "react";
import { fetchLocations, type LocationsRead } from "./rebalanceSource";

/**
 * The fleet's locations, or null while loading or when there's no fleet to ask about.
 * A read kept from a previous fleet is never returned for a new one.
 */
export function useFleetLocations(fleetId: string | null | undefined): LocationsRead | null {
  const [held, setHeld] = useState<{ fleetId: string; read: LocationsRead } | null>(null);

  useEffect(() => {
    if (!fleetId) return;
    let cancelled = false;
    void fetchLocations(fleetId).then((read) => {
      if (!cancelled) setHeld({ fleetId, read });
    });
    return () => {
      cancelled = true;
    };
  }, [fleetId]);

  return fleetId && held && held.fleetId === fleetId ? held.read : null;
}
