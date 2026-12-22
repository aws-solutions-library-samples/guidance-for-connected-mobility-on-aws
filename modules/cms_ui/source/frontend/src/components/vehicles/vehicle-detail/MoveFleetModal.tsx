// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Move-fleet modal (spec 2026-09-30-cms-vehicle-detail-ia, Task 6.4).
//
// Offers the caller the fleets they may move this vehicle into: every fleet but the
// current one for platform-admin, and only the fleets in an operator's
// `custom:fleetIds` otherwise (`allowedTargetFleetIds`). The backend checks the
// current and the target fleet independently (`PUT /vehicles/{id}`, a4608944);
// this list stops the page offering a move the server would refuse.
// A failed fleet list is its own state, never an empty list.
//
// On submit: PUT /api/v1/vehicles/{vehicleId} with { "entry": { "fleetId": "<target>" } }.
// On success: calls onSuccess so the parent can refetch the vehicle record.
// On error: renders the server's refusal message; NEVER renders a success message
// on a non-2xx response.

import React, { useEffect, useState } from 'react';
import {
  Button,
  FormField,
  Modal,
  Select,
  SpaceBetween,
  Alert,
} from '@cloudscape-design/components';
import { authFetch } from '@/utils/authFetch';
import { getRuntimeConfig } from '@/config/api';

interface FleetOption {
  value: string;
  label: string;
}

export interface MoveFleetModalProps {
  visible: boolean;
  vehicleId: string;
  /** The fleet the vehicle is currently in — excluded from the target list. */
  currentFleetId: string | null | undefined;
  /** Fleets the caller may move into; null means any (platform-admin). */
  allowedTargetFleetIds: string[] | null;
  onDismiss: () => void;
  /** Called only when the server returns 2xx. */
  onSuccess: () => void;
}

export const MOVE_FLEET_SUBMIT_LABEL = 'Move to fleet';

const MoveFleetModal: React.FC<MoveFleetModalProps> = ({
  visible,
  vehicleId,
  currentFleetId,
  allowedTargetFleetIds,
  onDismiss,
  onSuccess,
}) => {
  const [fleetsError, setFleetsError] = useState(false);
  const [fleets, setFleets] = useState<FleetOption[]>([]);
  const [loadingFleets, setLoadingFleets] = useState(false);
  const [selectedFleetId, setSelectedFleetId] = useState<string | null>(null);
  const [submitting, setSubmitting] = useState(false);
  const [errorMessage, setErrorMessage] = useState<string | null>(null);

  // Fetch accessible fleets when the modal opens.
  useEffect(() => {
    if (!visible) return;
    setSelectedFleetId(null);
    setErrorMessage(null);
    setFleetsError(false);

    let cancelled = false;
    setLoadingFleets(true);
    authFetch(`${getRuntimeConfig().apiEndpoint}api/v1/fleets`)
      .then((res) => {
        if (!res.ok) throw new Error(`fleets ${res.status}`);
        return res.json();
      })
      .then((data: unknown) => {
        if (cancelled) return;
        const items: Array<{ fleetId?: string; id?: string; fleetName?: string; name?: string }> =
          Array.isArray((data as any)?.fleets)
            ? (data as any).fleets
            : Array.isArray(data)
            ? (data as any[])
            : [];
        const options: FleetOption[] = items
          .map((f) => ({
            value: (f.fleetId ?? f.id ?? '') as string,
            label: (f.fleetName ?? f.name ?? f.fleetId ?? f.id ?? '') as string,
          }))
          .filter((o) => o.value && o.value !== currentFleetId)
          .filter((o) => allowedTargetFleetIds == null || allowedTargetFleetIds.includes(o.value));
        setFleets(options);
      })
      .catch(() => {
        if (!cancelled) {
          setFleets([]);
          setFleetsError(true);
        }
      })
      .finally(() => {
        if (!cancelled) setLoadingFleets(false);
      });

    return () => { cancelled = true; };
    // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [visible, currentFleetId, (allowedTargetFleetIds ?? []).join(',')]);

  const handleSubmit = async () => {
    if (!selectedFleetId) return;
    setSubmitting(true);
    setErrorMessage(null);
    try {
      const res = await authFetch(
        `${getRuntimeConfig().apiEndpoint}api/v1/vehicles/${encodeURIComponent(vehicleId)}`,
        {
          method: 'PUT',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ entry: { fleetId: selectedFleetId } }),
        },
      );
      if (res.ok) {
        onSuccess();
      } else {
        // Parse the server's refusal message; fall back to the HTTP status.
        let msg = `Request failed (${res.status})`;
        try {
          const body = await res.json();
          if (typeof body?.error === 'string') msg = body.error;
          else if (typeof body?.message === 'string') msg = body.message;
        } catch {
          // response body not JSON — keep the status-based message
        }
        setErrorMessage(msg);
      }
    } catch (err) {
      setErrorMessage('Network error — could not reach the API.');
    } finally {
      setSubmitting(false);
    }
  };

  const selectedOption = fleets.find((f) => f.value === selectedFleetId) ?? null;

  return (
    <Modal
      visible={visible}
      onDismiss={onDismiss}
      header="Move vehicle to another fleet"
      footer={
        <SpaceBetween direction="horizontal" size="xs">
          <Button variant="link" onClick={onDismiss} disabled={submitting}>
            Cancel
          </Button>
          <Button
            variant="primary"
            loading={submitting}
            disabled={!selectedFleetId || submitting}
            onClick={handleSubmit}
            data-testid="move-fleet-submit"
          >
            {MOVE_FLEET_SUBMIT_LABEL}
          </Button>
        </SpaceBetween>
      }
    >
      <SpaceBetween size="m">
        {fleetsError && (
          <Alert type="warning" data-testid="move-fleet-fleets-error">
            Fleets could not be loaded, so no target can be offered.
          </Alert>
        )}
        {!fleetsError && !loadingFleets && fleets.length === 0 && (
          <Alert type="info" data-testid="move-fleet-none">
            There is no other fleet you can move this vehicle into.
          </Alert>
        )}
        {errorMessage && (
          <Alert type="error" data-testid="move-fleet-error">
            {errorMessage}
          </Alert>
        )}
        <FormField label="Target fleet" description="Select the fleet to move this vehicle into.">
          <Select
            data-testid="move-fleet-select"
            selectedOption={selectedOption ? { value: selectedOption.value, label: selectedOption.label } : null}
            onChange={({ detail }) => {
              setSelectedFleetId(detail.selectedOption.value ?? null);
            }}
            options={fleets.map((f) => ({ value: f.value, label: f.label }))}
            statusType={loadingFleets ? 'loading' : 'finished'}
            loadingText="Loading fleets…"
            placeholder="Select a target fleet"
            ariaLabel="Target fleet"
          />
        </FormField>
      </SpaceBetween>
    </Modal>
  );
};

export default MoveFleetModal;
