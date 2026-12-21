// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Inline vehicle picker for move_vehicles action-queue items.
// Spec 2026-10-06-fi-rebalancing-stage-e G7E-D9.
// All VINs ticked initially; approve sends the ticked subset (must be non-empty).
// An empty subset is refused: the Confirm button stays disabled.

import React, { useState } from "react";
import { Box, Button, Checkbox, SpaceBetween } from "@cloudscape-design/components";

export interface MoveVehiclesPickerProps {
  /** All VINs from parameters.vehicle_vins — all ticked initially. */
  vins: string[];
  busy: boolean;
  onConfirm: (selectedVins: string[]) => void;
  onCancel: () => void;
}

export const MoveVehiclesPicker: React.FC<MoveVehiclesPickerProps> = ({
  vins, busy, onConfirm, onCancel,
}) => {
  const [ticked, setTicked] = useState<Set<string>>(() => new Set(vins));

  const toggle = (vin: string) =>
    setTicked((prev) => {
      const next = new Set(prev);
      next.has(vin) ? next.delete(vin) : next.add(vin);
      return next;
    });

  // Preserve the recommendation's order (contract §4).
  const selected = vins.filter((v) => ticked.has(v));
  const isFull = selected.length === vins.length;

  return (
    <SpaceBetween size="xs">
      <Box fontSize="body-s" color="text-body-secondary">
        {`Select vehicles to move (${vins.length} recommended):`}
      </Box>
      {vins.map((vin) => (
        <Checkbox
          key={vin}
          data-testid={`move-vin-${vin}`}
          checked={ticked.has(vin)}
          onChange={() => toggle(vin)}
          disabled={busy}
        >
          {vin}
        </Checkbox>
      ))}
      <SpaceBetween direction="horizontal" size="xs">
        <Button
          variant="primary"
          loading={busy}
          disabled={selected.length === 0 || busy}
          data-testid="move-picker-confirm"
          onClick={() => onConfirm(selected)}
        >
          {isFull ? "Approve" : `Approve ${selected.length}`}
        </Button>
        <Button disabled={busy} data-testid="move-picker-cancel" onClick={onCancel}>
          Cancel
        </Button>
      </SpaceBetween>
    </SpaceBetween>
  );
};
