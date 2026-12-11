// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// What a Cost or Rebalancing screen panel shows when its source failed or returned no data:
// "Unavailable" and a short reason, never a 0 or an empty chart that reads as
// a finding (user, 2026-10-02). Same grey indicator as the FI overview's tiles.

import React from "react";
import { Box, SpaceBetween, StatusIndicator } from "@cloudscape-design/components";

/** Reason shown when a source answered but carried no records. */
export const NO_DATA_REASON = "This source returned no cost records.";

/**
 * Note: The FI API panels on the Cost screen are fleet-scoped; these notes
 * are kept for the Rebalancing screen's panels until those are similarly
 * migrated (G6-D7 follow-on).
 */
export const ALL_FLEETS_NOTE = "All fleets: not filtered by fleet";

/**
 * See ALL_FLEETS_NOTE.
 */
export const YOUR_FLEETS_NOTE = "Your fleets: not filtered by the selected fleet";

/** The note for a /tco body: its `scope` field, read the safe way. */
export const scopeNote = (scope: unknown): string =>
  scope === "fleets" ? YOUR_FLEETS_NOTE : ALL_FLEETS_NOTE;

export const PanelUnavailable: React.FC<{ reason: string }> = ({ reason }) => (
  <div data-panel-unavailable="">
    <SpaceBetween size="xxs">
      <StatusIndicator type="stopped">Unavailable</StatusIndicator>
      <Box color="text-body-secondary" fontSize="body-s">
        {reason}
      </Box>
    </SpaceBetween>
  </div>
);
