// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Analytics & Reports (/analytics). No reporting source exists yet, so the page says so instead of
// "coming soon" (issue 2026-10-02-fi-dead-controls-and-overclaiming-copy). The page header comes
// from App.tsx's getPageConfig.

import React from "react";
import { Container } from "@cloudscape-design/components";
import { PanelUnavailable } from "../tco/PanelUnavailable";
import { NOT_CONNECTED_REASON } from "../fleet-intelligence/overview/overviewSources";

const AnalyticsView: React.FC = () => (
  <div data-testid="analytics-reports">
    <Container>
      <PanelUnavailable reason={NOT_CONNECTED_REASON} />
    </Container>
  </div>
);

export default AnalyticsView;
