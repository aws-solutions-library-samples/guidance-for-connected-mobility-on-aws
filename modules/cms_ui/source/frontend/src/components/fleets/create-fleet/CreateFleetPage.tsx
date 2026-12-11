// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useState, SetStateAction } from "react";
import { Container, SpaceBetween } from "@cloudscape-design/components";
import { FormFull, FormHeader } from "./components/form";
import { HelpPanel } from "@cloudscape-design/components";
import { ExternalLinkGroup, HelpPanelProvider } from "../../commons";

export function CreateFleetInfoPanel() {
  return (
    <HelpPanel
      header={<h2>Fleet</h2>}
      footer={
        <ExternalLinkGroup
          items={[{ href: "#", text: "User Guide for CMS" }]}
        />
      }
    >
      <p>Create fleet help...TODO</p>
    </HelpPanel>
  );
}

export function CreateFleetPage() {
  const [toolsIndex, setToolsIndex] = useState(0);

  const loadHelpPanelContent: any = (content: SetStateAction<number>): any => {
    setToolsIndex(content);
  };

  return (
    <HelpPanelProvider value={loadHelpPanelContent}>
      <Container>
        <SpaceBetween size="l">
          {/* No help callback: there is no help panel on this page, so the Tags panel shows no
              Info link that would open nothing (issue 2026-10-02-placeholder-pages-and-edit-fleet-load). */}
          <FormFull header={<FormHeader />} />
        </SpaceBetween>
      </Container>
    </HelpPanelProvider>
  );
}
