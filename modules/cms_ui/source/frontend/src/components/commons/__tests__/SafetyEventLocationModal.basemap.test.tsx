// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// The safety-event location map takes its basemap from the shared map configuration (issue
// 2026-12-24-location-basemap-403). Its old hardcoded Location v2 style needed `geo-maps:GetTile`, which no CMS
// role has, so every tile came back 403 and the map was blank.
import { render, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const mapCtor = vi.fn();
vi.mock('maplibre-gl', () => {
  class FakeMap {
    constructor(opts: unknown) { mapCtor(opts); }
    on() { return this; }
    remove() {}
  }
  class FakeMarker {
    setLngLat() { return this; }
    addTo() { return this; }
  }
  return { default: { Map: FakeMap, Marker: FakeMarker }, Map: FakeMap, Marker: FakeMarker };
});

const V1_STYLE = 'https://maps.geo.us-west-2.amazonaws.com/maps/v0/maps/cms-staging-ui-vehicle-map-here/style-descriptor';
const transformRequest = vi.fn();
const getMapConfiguration = vi.fn();
vi.mock('../../../utils/mapConfig', () => ({
  getMapConfiguration: () => getMapConfiguration(),
  // The modal must not build its own style from the bare auth options any more.
  getMapAuthenticationOptions: () => { throw new Error('modal must use getMapConfiguration'); },
}));

import { SafetyEventLocationModal } from '../SafetyEventLocationModal';

const renderModal = () =>
  render(
    <SafetyEventLocationModal
      visible
      onDismiss={() => {}}
      eventLocation={{ latitude: 45.52, longitude: -122.68 }}
      eventDetails={{ eventType: 'HARD_BRAKING', severity: 'high', vehicleId: 'MRDAZ01S0SC02CZ2B', timestamp: 1798066071 }}
    />,
  );

describe('SafetyEventLocationModal basemap', () => {
  beforeEach(() => {
    mapCtor.mockClear();
    (window as any).runtimeConfig = { locationServices: { enabled: true, region: 'us-west-2' } };
  });
  afterEach(() => { delete (window as any).runtimeConfig; });

  it('uses the shared v1 map style and its request signing', async () => {
    getMapConfiguration.mockResolvedValue({ mapStyle: V1_STYLE, authOptions: { transformRequest } });
    renderModal();
    await waitFor(() => expect(mapCtor).toHaveBeenCalled());
    for (const [opts] of mapCtor.mock.calls) {
      expect(opts.style).toBe(V1_STYLE);
      expect(opts.transformRequest).toBe(transformRequest);
      expect(opts.center).toEqual([-122.68, 45.52]);
    }
  });

  it('never asks for a Location v2 style', async () => {
    getMapConfiguration.mockResolvedValue({ mapStyle: V1_STYLE, authOptions: { transformRequest } });
    renderModal();
    await waitFor(() => expect(mapCtor).toHaveBeenCalled());
    for (const [opts] of mapCtor.mock.calls) {
      expect(JSON.stringify(opts.style)).not.toMatch(/\/v2\/styles\//);
    }
  });

  it('shows the OpenStreetMap fallback when the shared configuration falls back', async () => {
    const osm = { version: 8, sources: {}, layers: [] };
    getMapConfiguration.mockResolvedValue({ mapStyle: osm });
    renderModal();
    await waitFor(() => expect(mapCtor).toHaveBeenCalled());
    expect(mapCtor.mock.calls[0][0].style).toBe(osm);
    expect(mapCtor.mock.calls[0][0].transformRequest).toBeUndefined();
  });
});
