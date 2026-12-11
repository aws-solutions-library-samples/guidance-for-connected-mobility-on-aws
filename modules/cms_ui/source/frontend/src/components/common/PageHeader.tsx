// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * PageHeader — the page title block for the CMS console.
 *
 * Rendered by App.tsx inside `ContentLayout headerVariant="high-contrast"`, which
 * draws the dark band and overlaps the screen's first container into it. This
 * component is only the h1, description and optional actions; breadcrumbs live in
 * AppLayout's `breadcrumbs` slot (also `headerVariant="high-contrast"`).
 *
 * History: until 2026-10-26 this rendered its own `.cms-header` band styled by
 * Header.css, which positioned itself with viewport arithmetic
 * (width: 100vw; left: 50%; margin-left: -50vw) and ran into the side nav on wide
 * monitors. The replacement — Cloudscape's ContentLayout / AppLayout headerVariant
 * "high-contrast" — draws the band at any viewport width.
 * See issues/2026-10-26-cms-high-contrast-header/.
 */

import Header from "@cloudscape-design/components/header";
import React from "react";

// ── Prop types ─────────────────────────────────────────────────────────────────

export interface PageHeaderProps {
  /** Page title rendered as an h1. */
  title: string;
  /** Optional description rendered below the title. */
  description?: string;
  /** Optional page-level action slot rendered beside the title. */
  actions?: React.ReactNode;
  /**
   * Optional info slot (e.g. a Link variant="info" that opens the help panel).
   * Passed through to Cloudscape Header's `info` prop.
   */
  info?: React.ReactNode;
}

// ── Component ──────────────────────────────────────────────────────────────────

export const PageHeader: React.FC<PageHeaderProps> = ({ title, description, actions, info }) => (
  <Header variant="h1" description={description} actions={actions} info={info}>
    {title}
  </Header>
);
