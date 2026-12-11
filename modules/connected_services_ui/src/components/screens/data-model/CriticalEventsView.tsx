// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * CriticalEventsView — read-only list of critical-event rules.
 *
 * Spec: `.kiro/specs/2026-12-08-critical-events-engine/spec.md` D11
 *
 * Columns: event_id, alert_code, template_name, rule_version, enabled.
 * Read-only in stage 1; no write buttons. Clicking a row navigates to the
 * detail page. Registered in screenRegistry under section "data-model",
 * next to Data Collection Campaigns.
 *
 * settleMarker: cs-settle-critical-events-table
 */

import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table from "@cloudscape-design/components/table";
import React, { useEffect, useState } from "react";
import { useNavigate } from "react-router-dom";

import {
  fetchCriticalEventRules,
  type CriticalEventRule,
  type CriticalEventRulesResponse,
} from "../../../api/dataModelClient";

/** Unique settle marker — asserted by registryCompleteness.test.tsx P1. */
export const SETTLE_MARKER = "cs-settle-critical-events-table";

type LoadStatus = "loading" | "error" | "empty" | "ready";

const CriticalEventsView: React.FC = () => {
  const navigate = useNavigate();
  const [status, setStatus] = useState<LoadStatus>("loading");
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [rules, setRules] = useState<ReadonlyArray<CriticalEventRule>>([]);

  useEffect(() => {
    let cancelled = false;
    setStatus("loading");
    setErrorMsg(null);

    fetchCriticalEventRules()
      .then((resp: CriticalEventRulesResponse | null) => {
        if (cancelled) return;
        const rows = resp?.rules ?? [];
        setRules(rows);
        setStatus(rows.length === 0 ? "empty" : "ready");
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setErrorMsg(err instanceof Error ? err.message : String(err));
        setStatus("error");
      });

    return () => {
      cancelled = true;
    };
  }, []);

  if (status === "loading") {
    return (
      <Box data-testid="critical-events-loading" padding="l" textAlign="center">
        <Spinner size="large" />
      </Box>
    );
  }

  if (status === "error") {
    return (
      <Box data-testid="critical-events-error" padding="l">
        <Alert type="error" header="Failed to load critical-event rules">
          {errorMsg}
        </Alert>
      </Box>
    );
  }

  if (status === "empty") {
    return (
      <Box data-testid="critical-events-empty" padding="l" textAlign="center">
        No critical-event rules found.
      </Box>
    );
  }

  return (
    <SpaceBetween size="l" data-testid="critical-events-ready">
      {/* settleMarker — required by registryCompleteness.test.tsx P1 */}
      <span style={{ display: "none" }}>{SETTLE_MARKER}</span>

      <Table
        header={
          <Header variant="h1" counter={`(${String(rules.length)})`}>
            Critical Events
          </Header>
        }
        columnDefinitions={[
          {
            id: "event_id",
            header: "Event",
            cell: (rule: CriticalEventRule) => (
              <Link
                data-testid={`critical-event-id-${rule.event_id}`}
                onFollow={(e) => {
                  e.preventDefault();
                  void navigate(
                    `/data-model/critical-events/${encodeURIComponent(rule.event_id)}`,
                  );
                }}
                href={`/data-model/critical-events/${encodeURIComponent(rule.event_id)}`}
              >
                {rule.event_id}
              </Link>
            ),
          },
          {
            id: "alert_code",
            header: "Alert code",
            cell: (rule: CriticalEventRule) => rule.alert_code,
          },
          {
            id: "template_name",
            header: "Instruction template",
            cell: (rule: CriticalEventRule) => rule.template_name,
          },
          {
            id: "rule_version",
            header: "Version",
            cell: (rule: CriticalEventRule) => rule.rule_version,
          },
          {
            id: "enabled",
            header: "Enabled",
            cell: (rule: CriticalEventRule) =>
              rule.enabled ? (
                <StatusIndicator type="success">Yes</StatusIndicator>
              ) : (
                <StatusIndicator type="stopped">No</StatusIndicator>
              ),
          },
        ]}
        items={rules as CriticalEventRule[]}
        onRowClick={({ detail }) => {
          void navigate(
            `/data-model/critical-events/${encodeURIComponent(detail.item.event_id)}`,
          );
        }}
        empty={<Box textAlign="center">No critical-event rules.</Box>}
      />
    </SpaceBetween>
  );
};

export default CriticalEventsView;
