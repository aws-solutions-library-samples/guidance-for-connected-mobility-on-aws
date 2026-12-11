// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Map for the Fleet Rebalancing screen — Stage E (G7E-D9).
//
// Coordinates come from the /locations route's latitude/longitude fields; there is no
// hardcoded city table. Markers are coloured by gap status (surplus/deficit/balanced).
// Popups are built from text nodes — a location id comes from stored data, never markup.

import React, { useEffect, useRef, useState } from "react";
import { Box, Container, Header, SpaceBetween } from "@cloudscape-design/components";
import maplibregl from "maplibre-gl";
import "maplibre-gl/dist/maplibre-gl.css";
import { withIdentityPoolId } from "@aws/amazon-location-utilities-auth-helper";

// ── Public types ───────────────────────────────────────────────────────────────

/** One map pin — coordinates plus the joined utilization and gap figures. */
export interface HeatmapLocation {
  locationId: string;
  /** Geographic position (always finite — items with null lat/lng are excluded before
   *  this component is called). */
  latitude: number;
  longitude: number;
  /** null when the utilization cache is unavailable (never a synthesised 0). */
  utilizationPct: number | null;
  /** "surplus" | "deficit" | "balanced" | null */
  gapStatus: string | null;
  /** Vehicles this location is short (deficit only). */
  vehiclesShort: number | null;
  /** Vehicles this location has spare (surplus only). */
  vehiclesSpare: number | null;
}

interface Props {
  /** Locations that have valid coordinates (caller filters out null lat/lng). */
  locations: HeatmapLocation[];
}

// ── Colour helpers ─────────────────────────────────────────────────────────────

// Cloudscape-aligned palette, keyed on gap status.
const GAP_COLOR: Record<string, string> = {
  surplus: "#0972d3",   // blue
  balanced: "#037f0c",  // green
  deficit: "#d91515",   // red
};

function gapColor(gapStatus: string | null): string {
  return (gapStatus && GAP_COLOR[gapStatus]) ?? "#8D6605"; // amber = unknown
}

function gapLabel(loc: HeatmapLocation): string {
  if (!loc.gapStatus) return "Unknown";
  if (loc.gapStatus === "deficit" && loc.vehiclesShort !== null)
    return `Deficit — ${loc.vehiclesShort} vehicles short`;
  if (loc.gapStatus === "surplus" && loc.vehiclesSpare !== null)
    return `Surplus — ${loc.vehiclesSpare} vehicles spare`;
  return loc.gapStatus.charAt(0).toUpperCase() + loc.gapStatus.slice(1);
}

// ── Constants ──────────────────────────────────────────────────────────────────

/** Shown when the map fails to load; the error itself goes to the console only. */
export const MAP_LOAD_FAILED = "Couldn't load the map.";

// ── Popup content ──────────────────────────────────────────────────────────────

/** Marker popup built from text nodes — a locationId is data, never markup. */
export function popupContent(loc: HeatmapLocation): HTMLElement {
  const color = gapColor(loc.gapStatus);
  const root = document.createElement("div");
  root.style.padding = "8px";
  root.style.fontFamily = "Amazon Ember,Helvetica,Arial,sans-serif";

  const line = (text: string, style: Partial<CSSStyleDeclaration>) => {
    const d = document.createElement("div");
    d.textContent = text;
    Object.assign(d.style, style);
    root.appendChild(d);
  };

  line(loc.locationId, { fontWeight: "700", fontSize: "14px", marginBottom: "4px" });
  if (loc.utilizationPct !== null) {
    line(`${loc.utilizationPct}% utilization`, {
      fontSize: "13px",
      fontWeight: "700",
      color: gapColor(loc.gapStatus),
    });
  } else {
    line("Utilization unavailable", { fontSize: "12px", color: "#656871" });
  }
  line(gapLabel(loc), { fontSize: "12px", color, marginTop: "4px" });

  return root;
}

// ── Component ──────────────────────────────────────────────────────────────────

const UtilizationHeatmap: React.FC<Props> = ({ locations }) => {
  const mapContainer = useRef<HTMLDivElement>(null);
  const map = useRef<maplibregl.Map | null>(null);
  const [mapError, setMapError] = useState<string | null>(null);

  const markerHint =
    !mapError && locations.length > 0 ? " Select a marker for details." : "";

  useEffect(() => {
    if (!mapContainer.current || map.current) return;

    const initMap = async () => {
      try {
        const runtimeConfig = (window as unknown as Record<string, unknown>).runtimeConfig as
          | Record<string, unknown>
          | undefined;
        const region = (runtimeConfig?.awsRegion as string | undefined) ?? "us-east-1";
        const mapName =
          ((runtimeConfig?.locationServices as Record<string, unknown> | undefined)
            ?.mapName as string | undefined) ?? "cms-vehicle-map";
        const identityPoolId = (
          runtimeConfig?.awsCredentials as Record<string, unknown> | undefined
        )?.identityPoolId as string | undefined;

        if (!identityPoolId) {
          setMapError("No identity pool configured");
          return;
        }

        const authHelper = await withIdentityPoolId(identityPoolId);

        map.current = new maplibregl.Map({
          container: mapContainer.current!,
          style: `https://maps.geo.${region}.amazonaws.com/maps/v0/maps/${mapName}/style-descriptor`,
          center: [-96.5, 38.0],
          zoom: 4.2,
          minZoom: 3,
          maxZoom: 12,
          maxBounds: [[-130, 22], [-65, 52]],
          ...authHelper.getMapAuthenticationOptions(),
        });

        map.current.addControl(new maplibregl.NavigationControl(), "top-right");

        map.current.on("load", () => {
          for (const loc of locations) {
            const color = gapColor(loc.gapStatus);
            const el = document.createElement("div");
            el.style.width = "32px";
            el.style.height = "32px";
            el.style.borderRadius = "50%";
            el.style.backgroundColor = color;
            el.style.border = `3px solid ${color}`;
            el.style.opacity = "0.85";
            el.style.display = "flex";
            el.style.alignItems = "center";
            el.style.justifyContent = "center";
            el.style.color = "#FFFFFF";
            el.style.fontSize = "11px";
            el.style.fontWeight = "700";
            el.style.cursor = "pointer";
            el.textContent =
              loc.utilizationPct !== null ? `${loc.utilizationPct}%` : "—";

            const popup = new maplibregl.Popup({ offset: 15, closeButton: false }).setDOMContent(
              popupContent(loc),
            );

            new maplibregl.Marker({ element: el })
              .setLngLat([loc.longitude, loc.latitude])
              .setPopup(popup)
              .addTo(map.current!);
          }
        });
      } catch (err: unknown) {
        console.error("Map init error:", err);
        setMapError(MAP_LOAD_FAILED);
      }
    };

    void initMap();

    return () => {
      if (map.current) {
        map.current.remove();
        map.current = null;
      }
    };
  }, [locations]);

  return (
    <SpaceBetween size="l">
      <Container
        header={
          <Header
            variant="h2"
            description={`Locations coloured by gap status.${markerHint}`}
          >
            Fleet Supply-Demand Map
          </Header>
        }
      >
        <div
          ref={mapContainer}
          style={{ height: "420px", borderRadius: "8px", overflow: "hidden" }}
        >
          {mapError && (
            <Box textAlign="center" padding="xl" color="text-status-error">
              Map unavailable: {mapError}
            </Box>
          )}
        </div>
        {locations.length === 0 && !mapError && (
          <Box
            color="text-body-secondary"
            fontSize="body-s"
            margin={{ top: "xs" }}
          >
            No location coordinates available for this fleet.
          </Box>
        )}
      </Container>

      {/* Legend */}
      <Container>
        <SpaceBetween direction="horizontal" size="xl">
          <SpaceBetween direction="horizontal" size="xs">
            <div
              style={{
                width: 16,
                height: 16,
                borderRadius: "50%",
                backgroundColor: "#0972d3",
                display: "inline-block",
              }}
            />
            <Box fontSize="body-m">
              <b>Surplus</b> — more vehicles than forecast demand (move vehicles out)
            </Box>
          </SpaceBetween>
          <SpaceBetween direction="horizontal" size="xs">
            <div
              style={{
                width: 16,
                height: 16,
                borderRadius: "50%",
                backgroundColor: "#037f0c",
                display: "inline-block",
              }}
            />
            <Box fontSize="body-m">
              <b>Balanced</b> — supply matches demand
            </Box>
          </SpaceBetween>
          <SpaceBetween direction="horizontal" size="xs">
            <div
              style={{
                width: 16,
                height: 16,
                borderRadius: "50%",
                backgroundColor: "#d91515",
                display: "inline-block",
              }}
            />
            <Box fontSize="body-m">
              <b>Deficit</b> — not enough vehicles (need vehicles)
            </Box>
          </SpaceBetween>
        </SpaceBetween>
      </Container>
    </SpaceBetween>
  );
};

export default UtilizationHeatmap;
