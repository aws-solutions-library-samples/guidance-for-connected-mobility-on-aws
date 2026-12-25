// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * How the Fleet Map draws vehicles (prompt 291, one map). Pure so tests can import it without maplibre-gl.
 *
 * Up to PIN_LIMIT vehicles draw as the shared VehicleMarkerIcon pins at any zoom, so a small fleet always shows
 * its cars (the former Vehicle Map's behaviour). Above it the map draws GPU clusters and dots for scale.
 */
export const PIN_LIMIT = 100;

export type MapVehicleStatus = 'CONNECTED' | 'OFFLINE' | 'MAINTENANCE';

/** Pins for a fleet of `count` visible vehicles; clusters and dots above PIN_LIMIT. */
export function drawsPins(count: number): boolean {
  return count <= PIN_LIMIT;
}

/** A pin is green unless the car is offline: a car in maintenance is still connected. */
export function pinConnected(status: MapVehicleStatus): boolean {
  return status !== 'OFFLINE';
}

/** Dot colour in cluster mode: green connected, grey offline. Red is kept for alerts, not for offline cars. */
export const DOT_CONNECTED = '#037f0c';
export const DOT_OFFLINE = '#8d99a8';
