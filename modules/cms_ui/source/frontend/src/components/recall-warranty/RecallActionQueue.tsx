// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Recall and warranty items, on the Recalls & Coverage page.
// Reads from the FI action-queue API (features: recall, warranty) and shows
// auto-approval rules in a collapsed section. Agent 2's informational health items
// moved to the Service page (AVX spec 2026-10-05-fi-fleet-health-stage-d, D17).

import React from "react";
import ActionQueuePanel from "../fleet-intelligence/action-queue/ActionQueuePanel";

export const RECALL_FEATURES = ["recall", "warranty"] as const;

const RecallActionQueue: React.FC = () => <ActionQueuePanel features={[...RECALL_FEATURES]} />;

export default RecallActionQueue;
