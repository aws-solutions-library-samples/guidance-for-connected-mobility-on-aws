// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// The vehicle page's Details-tab Location section: the vehicle's assigned location and,
// for a rental fleet only, its rebalancing move history (spec 2026-10-06-fi-rebalancing-
// stage-e D6/D9; moved off the space above the tabs by issue
// 2026-10-21-vehicle-page-location-block). Rebalancing moves only rental cars, so other
// fleets show just the assigned location (user, 2026-10-21). "Rental fleet" is the
// /locations route's `rebalancing` flag, the FI Lambda's own decision from the fleet's type.
// The page reads /locations?fleetId once (useFleetLocations) for this section and the
// header's compact "Location" value; this section reads /moves?fleetId&vin itself, and only
// for a rental fleet.
//
// Unavailable states are shown as a status message, never as 0 or an empty list.

import React, { useCallback, useEffect, useRef, useState } from "react";
import { Box, Button, ColumnLayout, Container, Header, SpaceBetween, StatusIndicator } from "@cloudscape-design/components";
import {
  fetchMoves,
  type LocationItem,
  type LocationsRead,
  type MoveRow,
  type MovesRead,
} from "./rebalanceSource";

interface Props {
  /** Fleet the vehicle belongs to. */
  fleetId: string;
  /** Vehicle VIN — passed as the `vin` query parameter to /moves. */
  vin: string;
  /** The vehicle's current assigned locationId, from the vehicle record (may be absent). */
  locationId?: string | null;
  /** The page's one /locations read for this fleet (useFleetLocations); null while loading. */
  locations: LocationsRead | null;
  /**
   * When false, move history is never shown and /moves is never fetched.
   * Absent (default) = today's behaviour: the /locations `rebalancing` flag decides.
   * Pass `capabilities.showMoveHistory` from the Details tab.
   */
  showMoveHistory?: boolean;
}

/** Move history is shown (and read) only when the route says rebalancing applies to the fleet. */
export function showsMoveHistory(read: LocationsRead | null): boolean {
  return read !== null && read.state === "data" && read.rebalancing === true;
}

/** The assigned location's row in the fleet's locations, if the read has it. */
function findLocation(read: LocationsRead | null, locationId?: string | null): LocationItem | undefined {
  if (!read || read.state !== "data" || !locationId) return undefined;
  return read.locations.find((l) => l.locationId === locationId);
}

/**
 * How the page names a vehicle's assigned location: the location's name, plus its metro
 * when the name doesn't already contain it (staging names do: "Atlanta Depot", metro
 * "Atlanta"). Never the stored type word. Null when there is nothing to name: no
 * locationId, the read is loading or unavailable, or the fleet has no such location.
 */
export function assignedLocationLabel(read: LocationsRead | null, locationId?: string | null): string | null {
  const loc = findLocation(read, locationId);
  if (!loc || !loc.name) return null;
  if (loc.metro && !loc.name.toLowerCase().includes(loc.metro.toLowerCase())) return `${loc.name}, ${loc.metro}`;
  return loc.name;
}

// ── Location section ──────────────────────────────────────────────────────────

function LocationValue({ read, locationId }: { read: LocationsRead; locationId?: string | null }) {
  if (read.state === "unavailable") {
    return (
      <Box data-testid="vehicle-location-value">
        <StatusIndicator type="info">{read.reason}</StatusIndicator>
      </Box>
    );
  }
  const label = assignedLocationLabel(read, locationId);
  if (!label) {
    return (
      <Box color="text-body-secondary" data-testid="vehicle-location-value">
        {locationId ? `Location ${locationId} not found in this fleet's locations.` : "No location assigned."}
      </Box>
    );
  }
  return <Box data-testid="vehicle-location-value">{label}</Box>;
}

// ── Moves section ─────────────────────────────────────────────────────────────

function moveLabel(m: MoveRow): string {
  const from = m.fromLocationId ?? "?";
  const to = m.toLocationId ?? "?";
  const date = m.effectiveDate ?? m.createdAt ?? "";
  const count = m.vehiclesApproved != null ? ` · ${m.vehiclesApproved} vehicles` : "";
  return `${date ? `${date} — ` : ""}${from} → ${to}${count}`;
}

function MovesSection({
  read,
  extraRows,
  nextToken,
  onLoadMore,
  loadingMore,
  loadMoreError,
}: {
  read: MovesRead;
  extraRows: MoveRow[];
  nextToken: string | null;
  onLoadMore: () => void;
  loadingMore: boolean;
  loadMoreError: string | null;
}) {
  if (read.state === "unavailable") {
    return (
      <Box>
        <StatusIndicator type="info">{read.reason}</StatusIndicator>
      </Box>
    );
  }
  const allRows = [...read.rows, ...extraRows];
  return (
    <SpaceBetween size="xxs">
      {allRows.length === 0 && (
        <Box color="text-body-secondary">No moves on record.</Box>
      )}
      {allRows.map((m, i) => (
        <Box key={m.moveId ?? String(i)}>{moveLabel(m)}</Box>
      ))}
      {nextToken && (
        <SpaceBetween size="xs" direction="horizontal">
          <Box color="text-body-secondary" fontSize="body-s" data-testid="moves-load-more-note">
            Earlier moves not shown.
          </Box>
          <Button variant="link" loading={loadingMore} onClick={onLoadMore} data-testid="moves-load-more-btn">
            Load more
          </Button>
        </SpaceBetween>
      )}
      {loadMoreError && (
        <Box color="text-status-error" fontSize="body-s" data-testid="moves-load-more-error">
          {loadMoreError}
        </Box>
      )}
    </SpaceBetween>
  );
}

// ── Component ─────────────────────────────────────────────────────────────────

const VehicleLocationAndMoves: React.FC<Props> = ({ fleetId, vin, locationId, locations, showMoveHistory: showMoveHistoryProp }) => {
  const showMoves = showMoveHistoryProp === true && showsMoveHistory(locations);
  const [movesRead, setMovesRead] = useState<MovesRead | null>(null);
  const [extraMoveRows, setExtraMoveRows] = useState<MoveRow[]>([]);
  const [movesNextToken, setMovesNextToken] = useState<string | null>(null);
  const [loadingMore, setLoadingMore] = useState(false);
  /** Reason text when a Load-more page returned unavailable; null when none. */
  const [loadMoreError, setLoadMoreError] = useState<string | null>(null);
  /** Cancel function for any in-flight Load-more; cleared on vin/fleet change. */
  const loadMoreCancelRef = useRef<(() => void) | null>(null);

  useEffect(() => {
    let cancelled = false;
    // Cancel any in-flight Load-more from the previous vin/fleet so its response
    // cannot append rows to the new vin's state.
    if (loadMoreCancelRef.current) {
      loadMoreCancelRef.current();
      loadMoreCancelRef.current = null;
    }
    setExtraMoveRows([]);
    setMovesNextToken(null);
    setLoadMoreError(null);
    setMovesRead(null);
    if (!showMoves) return () => { cancelled = true; };
    void (async () => {
      // vin is required — the move history is per-vehicle (spec D6: "vin filter in the query")
      const m = await fetchMoves({ fleetId, vin });
      if (!cancelled) {
        setMovesRead(m);
        if (m.state === "data") setMovesNextToken(m.nextToken);
      }
    })();
    return () => { cancelled = true; };
  }, [fleetId, vin, showMoves]);

  const handleLoadMore = useCallback(() => {
    if (!movesNextToken) return;
    setLoadingMore(true);
    setLoadMoreError(null);
    let live = true;
    loadMoreCancelRef.current = () => { live = false; };
    void fetchMoves({ fleetId, vin, nextToken: movesNextToken }).then((r) => {
      if (!live) {
        setLoadingMore(false);
        return;
      }
      if (r.state === "data") {
        setExtraMoveRows((prev) => [...prev, ...r.rows]);
        setMovesNextToken(r.nextToken);
      } else {
        setLoadMoreError(r.reason);
      }
      setLoadingMore(false);
    });
  }, [fleetId, vin, movesNextToken]);

  if (!locations || (showMoves && !movesRead)) return null;

  return (
    <div data-testid="vehicle-location-section">
      <Container header={<Header variant="h2">Location</Header>}>
        <ColumnLayout columns={2} variant="text-grid">
          <div>
            <Box variant="awsui-key-label">Assigned location</Box>
            <LocationValue read={locations} locationId={locationId} />
          </div>
          {showMoves && movesRead && (
            <div>
              <Box variant="awsui-key-label">Move history</Box>
              <div data-testid="vehicle-moves">
                <MovesSection
                  read={movesRead}
                  extraRows={extraMoveRows}
                  nextToken={movesNextToken}
                  onLoadMore={handleLoadMore}
                  loadingMore={loadingMore}
                  loadMoreError={loadMoreError}
                />
              </div>
            </div>
          )}
        </ColumnLayout>
      </Container>
    </div>
  );
};

export default VehicleLocationAndMoves;
