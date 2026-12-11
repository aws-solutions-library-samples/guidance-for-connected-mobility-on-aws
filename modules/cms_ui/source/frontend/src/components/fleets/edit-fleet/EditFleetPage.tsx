// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Edit Fleet (/fleets/edit). Rendered inside the app shell, which supplies the page title, description and
// breadcrumbs (App.tsx getPageConfig), so this renders only the form, like CreateFleetPage. It used
// to render a second copy of the app's chrome inside the content area: a top navigation with a
// Settings button and a User menu that did nothing, its own breadcrumbs, a second "Edit fleet" heading,
// and a help panel reading "...TODO" (issue 2026-10-02-fi-dead-controls-and-overclaiming-copy).

import React from "react";
import { Container } from "@cloudscape-design/components";
import { FormFull } from "./components/form";

export function EditFleetPage() {
  return (
    <div data-testid="edit-fleet-page">
      <Container>
        <FormFull />
      </Container>
    </div>
  );
}
