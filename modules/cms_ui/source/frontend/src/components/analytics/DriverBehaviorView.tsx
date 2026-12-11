// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Driver Behavior (/driver-behavior). Nothing feeds this page yet. It used to show hard-coded
// figures as if they were real (342 active drivers, safety score 87.5, 12 incidents), a second copy
// of its own heading, and Refresh and Export Report buttons that did nothing. It now says it isn't
// connected (issue 2026-10-02-fi-dead-controls-and-overclaiming-copy). The page header comes from
// App.tsx's getPageConfig.

import React from "react";
import { Container } from "@cloudscape-design/components";
import { PanelUnavailable } from "../tco/PanelUnavailable";
import { NOT_CONNECTED_REASON } from "../fleet-intelligence/overview/overviewSources";

export default function DriverBehaviorView() {
  return (
    <div data-testid="driver-behavior">
      <Container>
        <PanelUnavailable reason={NOT_CONNECTED_REASON} />
      </Container>
    </div>
  );
}
