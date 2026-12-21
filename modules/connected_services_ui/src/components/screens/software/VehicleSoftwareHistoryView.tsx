// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * VehicleSoftwareHistoryView — every OTA campaign that reached one car (SDV OTA v1a T7.4). Read-only.
 *
 * Routes: `/software/history` (VIN lookup only) and `/software/history/:vin`.
 * Data: `getSoftwareHistory(vin)` → the car's rows in `cms-<stage>-storage-ota-vehicle-status`,
 * shown newest `updatedAtMs` first.
 * VIN input: trimmed, uppercased, 1-64 printable ASCII; "Look up" navigates to the encoded VIN.
 */

import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import Link from "@cloudscape-design/components/link";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Table, { type TableProps } from "@cloudscape-design/components/table";
import React, { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";

import { canReadOta, getSession, OTA_CAMPAIGN_OPERATOR_GROUP, SW_RELEASE_MANAGER_GROUP } from "../../../auth";
import { describeOtaError, getSoftwareHistory, type VehicleStatusRow } from "../../../api/otaClient";

const SETTLE_MARKER = "cs-settle-vehicle-software-history";
const VIN_RE = /^[\x21-\x7E]{1,64}$/;

/**
 * The VIN trimmed (and uppercased when typed), or null when it is not 1-64 printable ASCII. A VIN from the route
 * keeps its case: the status table's key is case-sensitive (review G7 cycle 1).
 */
export function normalizeVin(raw: string, upper = true): string | null {
  const vin = upper ? raw.trim().toUpperCase() : raw.trim();
  return VIN_RE.test(vin) ? vin : null;
}

/** Newest `updatedAtMs` first; rows without one go last. Does not mutate the input. */
export function sortNewestFirst(rows: readonly VehicleStatusRow[]): VehicleStatusRow[] {
  const ts = (r: VehicleStatusRow) => (typeof r.updatedAtMs === "number" ? r.updatedAtMs : -Infinity);
  return [...rows].sort((a, b) => ts(b) - ts(a));
}

function isoOrDash(ms: unknown): string {
  return typeof ms === "number" && Number.isFinite(ms) ? new Date(ms).toISOString() : "—";
}

function textOrDash(v: unknown): string {
  return v === undefined || v === null || v === "" ? "—" : String(v);
}

function TargetVersions({ row }: { row: VehicleStatusRow }) {
  const targets = Array.isArray(row.perTarget) ? (row.perTarget as Record<string, unknown>[]) : [];
  if (targets.length === 0) return <>—</>;
  return (
    <SpaceBetween size="xxxs">
      {targets.map((t, i) => (
        <span key={`${textOrDash(t.targetId)}-${i}`}>
          {`${textOrDash(t.targetId)} ${textOrDash(t.fromVersion)}→${textOrDash(t.toVersion)} (${textOrDash(t.state)})`}
        </span>
      ))}
    </SpaceBetween>
  );
}

const COLUMNS: TableProps.ColumnDefinition<VehicleStatusRow>[] = [
  {
    id: "campaign",
    header: "Campaign",
    cell: (r) => (
      <Link href={`/software/ota-campaigns/${encodeURIComponent(r.campaignId)}`} data-testid="sw-history-campaign-link">
        {r.campaignId}
      </Link>
    ),
  },
  { id: "wave", header: "Wave", cell: (r) => textOrDash(r.wave) },
  { id: "state", header: "State", cell: (r) => textOrDash(r.state) },
  { id: "versions", header: "Versions per target", cell: (r) => <TargetVersions row={r} /> },
  { id: "reason", header: "Reason", cell: (r) => textOrDash(r.reasonCode) },
  {
    id: "updated",
    header: "Updated",
    cell: (r) => <span data-testid="sw-history-updated">{isoOrDash(r.updatedAtMs)}</span>,
  },
];

type LoadState =
  | { kind: "idle" }
  | { kind: "no-group" }
  | { kind: "bad-vin" }
  | { kind: "loading" }
  | { kind: "unavailable" }
  | { kind: "error"; message: string }
  | { kind: "ok"; items: readonly VehicleStatusRow[] };

export default function VehicleSoftwareHistoryView() {
  const params = useParams<{ vin?: string }>();
  const navigate = useNavigate();
  const routeVin = params.vin ?? "";
  const vin = routeVin ? normalizeVin(routeVin, false) : null;

  const [input, setInput] = useState(routeVin);
  const [inputError, setInputError] = useState<string | null>(null);
  const [state, setState] = useState<LoadState>({ kind: "idle" });

  useEffect(() => {
    setInput(routeVin);
    setInputError(null);
  }, [routeVin]);

  const load = useCallback(async () => {
    if (!routeVin) {
      setState({ kind: "idle" });
      return;
    }
    if (vin === null) {
      setState({ kind: "bad-vin" });
      return;
    }
    if (!canReadOta(getSession())) {
      setState({ kind: "no-group" });
      return;
    }
    setState({ kind: "loading" });
    try {
      const resp = await getSoftwareHistory(vin);
      if (resp === null) setState({ kind: "unavailable" });
      else setState({ kind: "ok", items: resp.items ?? [] });
    } catch (err) {
      setState({ kind: "error", message: describeOtaError(err) });
    }
  }, [routeVin, vin]);

  useEffect(() => {
    void load();
  }, [load]);

  const lookUp = () => {
    const next = normalizeVin(input);
    if (next === null) {
      setInputError("Enter a VIN of 1 to 64 printable ASCII characters, no spaces.");
      return;
    }
    setInputError(null);
    navigate(`/software/history/${encodeURIComponent(next)}`);
  };

  const rows = useMemo(() => (state.kind === "ok" ? sortNewestFirst(state.items) : []), [state]);

  let empty: React.ReactNode;
  switch (state.kind) {
    case "idle":
      empty = <Box textAlign="center" color="inherit">Look up a VIN to see its OTA history.</Box>;
      break;
    case "bad-vin":
      empty = (
        <Alert type="error" data-testid="sw-history-bad-vin">
          The VIN in the address is not 1 to 64 printable ASCII characters.
        </Alert>
      );
      break;
    case "no-group":
      empty = (
        <Alert type="info" data-testid="sw-history-no-ota-group">
          Vehicle software history needs membership in the {SW_RELEASE_MANAGER_GROUP} or{" "}
          {OTA_CAMPAIGN_OPERATOR_GROUP} group.
        </Alert>
      );
      break;
    case "unavailable":
      empty = (
        <Alert type="info" data-testid="sw-history-unavailable">
          OTA API not configured
        </Alert>
      );
      break;
    case "error":
      empty = (
        <Alert
          type="error"
          data-testid="sw-history-error"
          action={
            <Button data-testid="sw-history-retry" onClick={() => void load()}>
              Retry
            </Button>
          }
        >
          {state.message}
        </Alert>
      );
      break;
    default:
      empty = (
        <Box textAlign="center" color="inherit" data-testid="sw-history-empty">
          No OTA campaign has reached this vehicle.
        </Box>
      );
  }

  return (
    <SpaceBetween size="l">
      <span
        data-settle-marker={SETTLE_MARKER}
        data-testid="sw-history-settle-marker"
        style={{ display: "none" }}
        aria-hidden="true"
      >
        {SETTLE_MARKER}
      </span>

      <Container
        data-testid="sw-history-lookup"
        header={
          <Header variant="h2" description="Every OTA campaign that reached one vehicle. Read-only.">
            Vehicle software history
          </Header>
        }
      >
        <form
          onSubmit={(e) => {
            e.preventDefault();
            lookUp();
          }}
        >
          <SpaceBetween size="xs" direction="horizontal" alignItems="end">
            <FormField label="VIN" errorText={inputError ?? undefined}>
              <Input
                data-testid="sw-history-vin-input"
                value={input}
                onChange={({ detail }) => setInput(detail.value)}
                placeholder="e.g. 1MERI00001TRW00001"
              />
            </FormField>
            <Button data-testid="sw-history-lookup-button" variant="primary">
              Look up
            </Button>
          </SpaceBetween>
        </form>
      </Container>

      {routeVin && (
        <Table
          data-testid="sw-history-table"
          wrapLines
          columnDefinitions={COLUMNS}
          items={rows}
          trackBy={(r) => r.campaignId}
          loading={state.kind === "loading"}
          loadingText="Loading software history"
          empty={empty}
          header={
            <Header variant="h2" counter={state.kind === "ok" ? `(${rows.length})` : undefined}>
              {vin ?? routeVin}
            </Header>
          }
        />
      )}
    </SpaceBetween>
  );
}
