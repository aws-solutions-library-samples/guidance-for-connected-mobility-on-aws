// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Rebalancing agent activity. No agent writes activity yet, so the panel says it isn't connected
// rather than rendering an empty list (issue 2026-10-02-rebalancing-no-data-shown-as-findings).

import React from "react";
import { Container, Header } from "@cloudscape-design/components";
import { PanelUnavailable } from "../tco/PanelUnavailable";
import { NOT_CONNECTED_REASON } from "../fleet-intelligence/overview/overviewSources";

const RebalanceAgentFeed: React.FC = () => (
  <div data-testid="rebalance-panel-agent-activity">
    <Container header={<Header variant="h2">Agent Activity</Header>}>
      <PanelUnavailable reason={NOT_CONNECTED_REASON} />
    </Container>
  </div>
);

export default RebalanceAgentFeed;
