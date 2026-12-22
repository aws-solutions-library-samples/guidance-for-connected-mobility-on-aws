// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React from "react";
import { Alert, Box, ColumnLayout, Container, Header, SpaceBetween, StatusIndicator } from "@cloudscape-design/components";
import type { RecallCampaign } from "./recallApi";

interface RecallsData {
  available: boolean;
  campaigns: RecallCampaign[];
  managed_as_of?: string;
  computed_at?: string;
}

interface Props { data: RecallsData; fleetId: string; }

const RecallsTab: React.FC<Props> = ({ data }) => {
  if (!data.available)
    return <Box><StatusIndicator type="error">Unavailable</StatusIndicator></Box>;

  return (
    <SpaceBetween size="l">
      {data.managed_as_of && (
        <Box color="text-body-secondary" variant="small">As of {data.managed_as_of}</Box>
      )}
      {data.campaigns.map(c => (
        <Container key={c.campaign_id}
          header={<Header variant="h3">{c.campaign_id} — {c.component}</Header>}>
          <SpaceBetween size="s">
            {c.do_not_drive && <Alert type="error">Do not drive</Alert>}
            {c.park_outside && <Alert type="warning">Park outside and away from structures</Alert>}
            <ColumnLayout columns={4} variant="text-grid">
              <div><Box variant="awsui-key-label">Confirmed</Box><Box>{c.confirmed}</Box></div>
              <div><Box variant="awsui-key-label">Population</Box><Box>{c.population}</Box></div>
              <div><Box variant="awsui-key-label">Remedied</Box><Box>{c.remedied}</Box></div>
              <div><Box variant="awsui-key-label">Grounded</Box><Box>{c.grounded}</Box></div>
              {c.awaiting_decision !== undefined && (
                <div><Box variant="awsui-key-label">Awaiting decision</Box><Box>{c.awaiting_decision === null ? "Unavailable" : c.awaiting_decision}</Box></div>
              )}
            </ColumnLayout>
            {c.safety_text && <p>{c.safety_text}</p>}
          </SpaceBetween>
        </Container>
      ))}
    </SpaceBetween>
  );
};

export default RecallsTab;
