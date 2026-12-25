// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * ConnectivityPanelSection — fetches
 * ``GET /api/v1/vehicles/{id}/connectivity`` on mount and renders
 * ``ConnectivityPanel`` with the result.
 *
 * Spec: 2026-10-26-fleet-connectivity-panel D5. The route answers one
 * of five shapes; this wrapper hands each to the pure panel:
 *   - 200 ``{configured:false}``        → panel renders null
 *   - 200 ``{configured:true, enrolled:false}`` → panel renders null
 *   - 200 enrolled body                 → panel renders the panel
 *   - 502                                → panel renders the
 *                                          "unavailable" message
 *   - 403                                → nothing (the vehicle page
 *                                          has already refused the caller
 *                                          for this vehicle; a message
 *                                          here would be noise)
 *
 * Kept as a wrapper so ``ConnectivityPanel`` stays prop-driven and
 * independently testable (``ConnectivityPanel.test.tsx``).
 */

import React, { useEffect, useRef, useState } from 'react';

import { getApiEndpoint } from '../../../config/api';
import { useAuth } from '../../../auth/useAuth';

import ConnectivityPanel, {
  type ConnectivityData,
  type ConnectivityPanelProps,
} from './ConnectivityPanel';
import type { VehicleLiveState } from './vehicleStatus';

type FetchState =
  | { kind: 'idle' }
  | { kind: 'ok'; data: ConnectivityData }
  | { kind: 'error'; error: { error: string } }
  | { kind: 'hidden' };

export interface ConnectivityPanelSectionProps {
  vehicleId: string;
  /** The vehicle page's live state, passed through to the panel, which shows
   *  the platform's session state only for Live / Live, off duty cars. */
  liveState: VehicleLiveState;
}

export default function ConnectivityPanelSection(
  props: ConnectivityPanelSectionProps,
): React.ReactElement | null {
  const { vehicleId, liveState } = props;
  const { getAuthHeaders } = useAuth();
  const [state, setState] = useState<FetchState>({ kind: 'idle' });
  const abortRef = useRef<AbortController | null>(null);

  // `getAuthHeaders` is deliberately not a dependency: useAuth() returns a
  // fresh closure on every render, so depending on it would re-fetch in a
  // loop (same gotcha noted in VehicleDetailView).
  useEffect(() => {
    if (!vehicleId) return undefined;

    const endpoint = getApiEndpoint();
    if (!endpoint) {
      setState({ kind: 'hidden' });
      return undefined;
    }

    const controller = new AbortController();
    abortRef.current?.abort();
    abortRef.current = controller;

    (async () => {
      try {
        const response = await fetch(
          `${endpoint}api/v1/vehicles/${encodeURIComponent(vehicleId)}/connectivity`,
          {
            method: 'GET',
            headers: {
              'Content-Type': 'application/json',
              ...getAuthHeaders(),
            },
            signal: controller.signal,
          },
        );
        if (controller.signal.aborted) return;

        if (response.status === 403 || response.status === 404) {
          setState({ kind: 'hidden' });
          return;
        }
        if (response.status === 502) {
          const body = await response
            .json()
            .catch(() => ({ error: 'connectivity_unavailable' }));
          if (!controller.signal.aborted) {
            setState({
              kind: 'error',
              error: body as { error: string },
            });
          }
          return;
        }
        if (!response.ok) {
          setState({ kind: 'hidden' });
          return;
        }
        const body = (await response.json()) as ConnectivityData;
        if (!controller.signal.aborted) {
          setState({ kind: 'ok', data: body });
        }
      } catch (err) {
        if (!controller.signal.aborted) {
          setState({
            kind: 'error',
            error: { error: 'connectivity_unavailable' },
          });
        }
      }
    })();

    return () => controller.abort();
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [vehicleId]);

  if (state.kind === 'idle' || state.kind === 'hidden') return null;
  const panelProps: ConnectivityPanelProps =
    state.kind === 'ok' ? { data: state.data, liveState } : { error: state.error, liveState };
  return <ConnectivityPanel {...panelProps} />;
}
