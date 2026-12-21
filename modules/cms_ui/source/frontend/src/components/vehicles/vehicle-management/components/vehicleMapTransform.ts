// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * Pure transform for a single vehicle-locations API entry.
 * Extracted here so tests can import without pulling in maplibre-gl.
 */
export interface MapVehicle {
  vehicleId: string;
  vin: string;
  fleet_id: string;
  /** Server-supplied name; falls back to fleet id, never an invented label. */
  fleet_name: string;
  location: { lat: number; lon: number };
  status: "CONNECTED" | "OFFLINE" | "MAINTENANCE";
  make: string;
  model: string;
  /** Whether the vehicle is currently on a trip, as reported by the server. */
  in_trip: boolean;
}

/**
 * Transform a raw vehicles/locations API entry into the internal MapVehicle
 * shape. Returns null when coordinates are invalid.
 */
export function transformMapVehicle(v: Record<string, unknown>): MapVehicle | null {
  const lat = parseFloat(String(v.lat));
  const lng = parseFloat(String(v.lng));
  if (
    !isFinite(lat) || !isFinite(lng) ||
    lat < -90 || lat > 90 || lng < -180 || lng > 180
  ) {
    return null;
  }
  return {
    vehicleId: String(v.vehicleId ?? ""),
    vin: String(v.vin ?? v.vehicleId ?? ""),
    fleet_id: String(v.fleetId ?? "unknown"),
    fleet_name: String(v.fleetName ?? v.fleetId ?? "unknown"),
    location: { lat, lon: lng },
    status: v.connectionStatus === "connected" ? "CONNECTED" : "OFFLINE",
    make: String(v.make || "Fleet Vehicle"),
    model: String(v.model || "Fleet Unit"),
    in_trip: v.inTrip === true,
  };
}
