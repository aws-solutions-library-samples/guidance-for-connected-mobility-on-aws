// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Geofence Events (/geofence-events): a stub that reads no source. The Flink GeofenceProcessor writes
// geofence_enter / geofence_exit rows to the safety-events table the Safety page reads; this page
// isn't wired to them. It used to show hard-coded figures as if they were real (28 active
// geofences, 156 events today, 7 violations), a "will be displayed here" placeholder, and Refresh
// and Export Events buttons that did nothing (issue 2026-10-02-placeholder-pages-and-edit-fleet-load).
// The page header comes from App.tsx's getPageConfig.

import React from "react";
import { Container } from "@cloudscape-design/components";
import { PanelUnavailable } from "../tco/PanelUnavailable";
import { NOT_CONNECTED_REASON } from "../fleet-intelligence/overview/overviewSources";

export default function GeofenceEventsView() {
  return (
    <div data-testid="geofence-events">
      <Container>
        <PanelUnavailable reason={NOT_CONNECTED_REASON} />
      </Container>
    </div>
  );
}
