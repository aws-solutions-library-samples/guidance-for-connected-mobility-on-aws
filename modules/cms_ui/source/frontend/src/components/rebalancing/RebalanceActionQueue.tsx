// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Rebalancing recommendations: the /fleet-rebalancing/actions page and the
// Rebalancing screen's "Rebalance Actions" tab.  Reads from the FI action-queue
// API (features: rebalancing) and shows auto-approval rules in a collapsed
// section.

import React from "react";
import ActionQueuePanel from "../fleet-intelligence/action-queue/ActionQueuePanel";

const REBALANCING_FEATURES = ["rebalancing"] as const;

const RebalanceActionQueue: React.FC = () => (
  <ActionQueuePanel features={[...REBALANCING_FEATURES]} />
);

export default RebalanceActionQueue;
