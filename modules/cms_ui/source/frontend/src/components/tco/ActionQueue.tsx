// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// /fleet-costs/actions — cost action queue.
// G6-D8: queue items show cause, estimated saving with `estimated_value_basis`,
// and the data month (rendered in ActionQueuePanel for feature === "cost").

import React from "react";
import { SpaceBetween } from "@cloudscape-design/components";
import ActionQueuePanel from "../fleet-intelligence/action-queue/ActionQueuePanel";

// Re-export the canonical saving formatter so tests and savings_golden.test.ts
// import from ActionQueue (unchanged import paths) rather than the shared panel file.
export { fmtSavingDisplay } from "../fleet-intelligence/action-queue/ActionQueuePanel";

// ─── Component ────────────────────────────────────────────────────────────────

const COST_FEATURES = ["cost"] as const;

const ActionQueue: React.FC = () => (
  <SpaceBetween size="l">
    {/* Main queue panel: approve / decline / override */}
    <ActionQueuePanel features={[...COST_FEATURES]} />
  </SpaceBetween>
);

export default ActionQueue;
