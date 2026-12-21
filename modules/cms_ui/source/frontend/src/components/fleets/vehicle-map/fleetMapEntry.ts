// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Pure entry-builder for the Fleet Map view.
 * Extracted here so tests can import without pulling in maplibre-gl.
 */
import { transformMapVehicle } from '../../vehicles/vehicle-management/components/vehicleMapTransform';

export interface FleetMapVehicle {
  vehicleId: string;
  vin: string;
  fleet_id: string;
  /** Server-supplied name via transformMapVehicle; never an invented label. */
  fleet_name: string;
  telemetry_fleet_id: string;
  location: { lat: number; lon: number };
  status: 'CONNECTED' | 'OFFLINE' | 'MAINTENANCE';
  auto_registered: boolean;
  last_update: string;
  make: string;
  model: string;
  /** Whether the vehicle is currently on a trip, as reported by the server. */
  in_trip: boolean;
}

/**
 * Build a Fleet Map vehicle entry from a raw API record.
 * Returns null when coordinates are invalid.
 * fleet_name and in_trip come from transformMapVehicle (V16/W5 fix).
 */
export function buildFleetMapEntry(v: Record<string, unknown>): FleetMapVehicle | null {
  const tv = transformMapVehicle(v);
  if (tv === null) return null;
  return {
    vehicleId: String(v.vehicleId ?? ''),
    vin: String(v.vin ?? v.vehicleId ?? ''),
    fleet_id: String(v.fleetId ?? 'unknown'),
    fleet_name: tv.fleet_name,
    in_trip: tv.in_trip,
    telemetry_fleet_id: String(v.fleetId ?? 'unknown'),
    location: tv.location,
    status: tv.status,
    auto_registered: true,
    last_update: typeof v.lastUpdate === 'number'
      ? new Date(v.lastUpdate * 1000).toISOString()
      : new Date().toISOString(),
    make: String(v.make || 'Fleet Vehicle'),
    model: String(v.model || 'Fleet Unit'),
  };
}
