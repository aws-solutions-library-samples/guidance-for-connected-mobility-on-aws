// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * RolloutMonitorView — live OTA rollout state for one campaign (SDV OTA v1a T7.4). Read-only.
 *
 * Campaign from `?campaign=<id>`. Without it, a Select of OTA campaigns (`listCampaigns()`, SIL runs
 * excluded); choosing one replaces the query param.
 *
 * Data: `getRollout(id)` (campaign summary, counts, one row per car from
 * `cms-<stage>-storage-ota-vehicle-status`, written by the Flink OtaStatusProcessor) and
 * `getCampaign(id)` (thresholds, waves, halt history).
 *
 * Per wave: failure rate = (FAILED + ROLLED_BACK) / terminal cars, "—" when no car is terminal.
 * "over threshold" when that rate > the campaign's `thresholds.maxFailureRate` and terminal cars >=
 * `thresholds.minTerminal`. The threshold always comes from the campaign; this screen holds none.
 * Halting and resuming happen on the campaign details screen, not here.
 */

import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import Link from "@cloudscape-design/components/link";
import Select, { type SelectProps } from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator from "@cloudscape-design/components/status-indicator";
import Table, { type TableProps } from "@cloudscape-design/components/table";
import TextFilter from "@cloudscape-design/components/text-filter";
import React, { useCallback, useEffect, useMemo, useState } from "react";
import { useSearchParams } from "react-router-dom";

import { canReadOta, getSession, OTA_CAMPAIGN_OPERATOR_GROUP, SW_RELEASE_MANAGER_GROUP } from "../../../auth";
import {
  describeOtaError,
  getCampaign,
  getRollout,
  listCampaigns,
  type OtaCampaignDetail,
  type CampaignListItem,
  type HaltEntry,
  type RolloutResponse,
  type VehicleStatusRow,
} from "../../../api/otaClient";

const SETTLE_MARKER = "cs-settle-rollout-monitor-progress-table";

/** OTA states after which a car does not move again in this campaign. */
// Same set as services/ota/signing.py TERMINAL_STATES / FAILED_STATES (the wave gate counts these).
export const TERMINAL_STATES: ReadonlySet<string> = new Set(["INSTALLED", "ROLLED_BACK", "FAILED"]);

// ── Formatting helpers ───────────────────────────────────────────────────────

function isoOrDash(ms: unknown): string {
  return typeof ms === "number" && Number.isFinite(ms) ? new Date(ms).toISOString() : "—";
}

function textOrDash(v: unknown): string {
  return v === undefined || v === null || v === "" ? "—" : String(v);
}

/** A decimal as a percent with one decimal place, e.g. 0.25 → "25.0%". */
export function formatPct(rate: number): string {
  return `${(rate * 100).toFixed(1)}%`;
}

// ── Thresholds and per-wave stats ────────────────────────────────────────────

export interface Thresholds {
  readonly maxFailureRate: number | null;
  readonly minTerminal: number | null;
}

/** The campaign's thresholds as numbers; a missing or unparseable value is `null`. */
export function readThresholds(detail: Pick<OtaCampaignDetail, "thresholds"> | null | undefined): Thresholds {
  const th = (detail?.thresholds ?? {}) as Record<string, unknown>;
  const num = (v: unknown): number | null => {
    if (v === undefined || v === null || v === "") return null;
    const n = Number(String(v));
    return Number.isFinite(n) ? n : null;
  };
  return { maxFailureRate: num(th.maxFailureRate), minTerminal: num(th.minTerminal) };
}

export interface WaveStats {
  readonly wave: number;
  readonly size: number | null;
  readonly seen: number;
  readonly installed: number;
  readonly failed: number;
  readonly rolledBack: number;
  readonly inProgress: number;
  readonly terminal: number;
  /** (FAILED + ROLLED_BACK) / terminal, or null when no car is terminal. */
  readonly failureRate: number | null;
}

export function waveStats(
  vehicles: readonly VehicleStatusRow[],
  waves: OtaCampaignDetail["waves"],
): WaveStats[] {
  const numbers = new Set<number>();
  (waves ?? []).forEach((w, i) => numbers.add(typeof w.wave === "number" ? w.wave : i + 1));
  for (const v of vehicles) if (typeof v.wave === "number") numbers.add(v.wave);
  return Array.from(numbers)
    .sort((a, b) => a - b)
    .map((wave) => {
      const cars = vehicles.filter((v) => v.wave === wave);
      const count = (s: string) => cars.filter((v) => v.state === s).length;
      const terminal = cars.filter((v) => typeof v.state === "string" && TERMINAL_STATES.has(v.state)).length;
      const failed = count("FAILED");
      const rolledBack = count("ROLLED_BACK");
      const size = (waves ?? []).find((w, i) => (typeof w.wave === "number" ? w.wave : i + 1) === wave)?.size;
      return {
        wave,
        size: typeof size === "number" ? size : null,
        seen: cars.length,
        installed: count("INSTALLED"),
        failed,
        rolledBack,
        inProgress: cars.length - terminal,
        terminal,
        failureRate: terminal > 0 ? (failed + rolledBack) / terminal : null,
      };
    });
}

/** True when the wave's failure rate exceeds the campaign threshold with enough terminal cars to judge. */
export function isOverThreshold(stats: WaveStats, th: Thresholds): boolean {
  if (stats.failureRate === null || th.maxFailureRate === null) return false;
  // A row without minTerminal: the status job falls back to ota.status.min.terminal (default 1).
  return stats.failureRate > th.maxFailureRate && stats.terminal >= (th.minTerminal ?? 1);
}

function perTargetText(v: VehicleStatusRow): string {
  const targets = Array.isArray(v.perTarget) ? (v.perTarget as Record<string, unknown>[]) : [];
  if (targets.length === 0) return "—";
  return targets.map((t) => `${textOrDash(t.targetId)}: ${textOrDash(t.state)}`).join(", ");
}

// ── Load state ───────────────────────────────────────────────────────────────

type LoadState<T> =
  | { kind: "no-group" }
  | { kind: "loading" }
  | { kind: "unavailable" }
  | { kind: "error"; message: string }
  | { kind: "ok"; data: T };

interface RolloutData {
  readonly rollout: RolloutResponse;
  readonly "campaign": OtaCampaignDetail;
}

function NoGroupAlert() {
  return (
    <Alert type="info" data-testid="rollout-no-ota-group">
      The rollout monitor needs membership in the {SW_RELEASE_MANAGER_GROUP} or {OTA_CAMPAIGN_OPERATOR_GROUP} group.
    </Alert>
  );
}

function UnavailableAlert() {
  return (
    <Alert type="info" data-testid="rollout-unavailable">
      OTA API not configured
    </Alert>
  );
}

function ErrorAlert({ message, onRetry }: { message: string; onRetry: () => void }) {
  return (
    <Alert
      type="error"
      data-testid="rollout-error"
      action={
        <Button data-testid="rollout-retry" onClick={onRetry}>
          Retry
        </Button>
      }
    >
      {message}
    </Alert>
  );
}

function settleMarker() {
  return (
    <span
      data-settle-marker={SETTLE_MARKER}
      data-testid="rollout-settle-marker"
      style={{ display: "none" }}
      aria-hidden="true"
    >
      {SETTLE_MARKER}
    </span>
  );
}

// ── Campaign picker (no ?campaign=) ──────────────────────────────────────────

function CampaignPicker({ onPick }: { onPick: (id: string) => void }) {
  const [state, setState] = useState<LoadState<readonly CampaignListItem[]>>({ kind: "loading" });

  const load = useCallback(async () => {
    if (!canReadOta(getSession())) {
      setState({ kind: "no-group" });
      return;
    }
    setState({ kind: "loading" });
    try {
      const resp = await listCampaigns();
      if (resp === null) setState({ kind: "unavailable" });
      else setState({ kind: "ok", data: (resp.items ?? []).filter((c) => !c.silRun) });
    } catch (err) {
      setState({ kind: "error", message: describeOtaError(err) });
    }
  }, []);

  useEffect(() => {
    void load();
  }, [load]);

  const options: SelectProps.Option[] =
    state.kind === "ok"
      ? state.data.map((c) => ({
          value: c.campaignId,
          label: c.campaignId,
          description: [c.status, c.bundleId && `${c.bundleId}@${textOrDash(c.bundleVersion)}`, c.channel]
            .filter(Boolean)
            .join(" · "),
        }))
      : [];

  return (
    <Container
      data-testid="rollout-picker"
      header={
        <Header variant="h2" description="Live OTA rollout state per wave and per car. Read-only.">
          Rollout monitor
        </Header>
      }
    >
      <SpaceBetween size="m">
        {state.kind === "no-group" && <NoGroupAlert />}
        {state.kind === "unavailable" && <UnavailableAlert />}
        {state.kind === "error" && <ErrorAlert message={state.message} onRetry={() => void load()} />}
        {(state.kind === "ok" || state.kind === "loading") && (
          <FormField label="OTA campaign">
            <Select
              data-testid="rollout-campaign-select"
              selectedOption={null}
              placeholder="Choose an OTA campaign"
              options={options}
              statusType={state.kind === "loading" ? "loading" : "finished"}
              loadingText="Loading OTA campaigns"
              empty="No OTA campaigns"
              onChange={({ detail }) => {
                if (detail.selectedOption.value) onPick(detail.selectedOption.value);
              }}
            />
          </FormField>
        )}
      </SpaceBetween>
    </Container>
  );
}

// ── One campaign ─────────────────────────────────────────────────────────────

function CampaignRollout({ campaignId }: { campaignId: string }) {
  const [state, setState] = useState<LoadState<RolloutData>>({ kind: "loading" });
  const [filterText, setFilterText] = useState("");

  const load = useCallback(async () => {
    if (!canReadOta(getSession())) {
      setState({ kind: "no-group" });
      return;
    }
    setState({ kind: "loading" });
    try {
      const [rollout, campaign] = await Promise.all([getRollout(campaignId), getCampaign(campaignId)]);
      if (rollout === null || campaign === null) setState({ kind: "unavailable" });
      else setState({ kind: "ok", data: { rollout, campaign } });
    } catch (err) {
      setState({ kind: "error", message: describeOtaError(err) });
    }
  }, [campaignId]);

  useEffect(() => {
    void load();
  }, [load]);

  const data = state.kind === "ok" ? state.data : null;
  const vehicles = useMemo(() => data?.rollout.vehicles ?? [], [data]);
  const waves = data ? (data.campaign.waves ?? data.rollout.campaign.waves) : undefined;
  const stats = useMemo(() => waveStats(vehicles, waves), [vehicles, waves]);
  const thresholds = readThresholds(data?.campaign);
  const halts: readonly HaltEntry[] = data ? (data.campaign.haltHistory ?? data.rollout.campaign.haltHistory ?? []) : [];

  const visibleCars = useMemo(() => {
    const q = filterText.trim().toLowerCase();
    if (!q) return vehicles;
    return vehicles.filter((v) => v.vin.toLowerCase().includes(q) || (v.state ?? "").toLowerCase().includes(q));
  }, [vehicles, filterText]);

  const summarySource = data ? { ...data.rollout.campaign, ...data.campaign } : null;

  const thresholdText =
    thresholds.maxFailureRate === null
      ? "This campaign sets no failure-rate threshold; the status job's configured default applies."
      : `Over threshold when the failure rate exceeds ${formatPct(thresholds.maxFailureRate)} ` +
        `with at least ${textOrDash(thresholds.minTerminal ?? 1)} terminal cars (campaign thresholds).`;

  const waveColumns: TableProps.ColumnDefinition<WaveStats>[] = [
    { id: "wave", header: "Wave", cell: (s) => s.wave },
    { id: "size", header: "Size", cell: (s) => textOrDash(s.size) },
    { id: "seen", header: "Cars seen", cell: (s) => s.seen },
    { id: "installed", header: "INSTALLED", cell: (s) => s.installed },
    { id: "failed", header: "FAILED", cell: (s) => s.failed },
    { id: "rolledBack", header: "ROLLED_BACK", cell: (s) => s.rolledBack },
    { id: "inProgress", header: "In progress", cell: (s) => s.inProgress },
    {
      id: "failureRate",
      header: "Failure rate",
      cell: (s) => (
        <SpaceBetween size="xxxs">
          <span data-testid={`rollout-wave-${s.wave}-rate`}>
            {s.failureRate === null ? "—" : formatPct(s.failureRate)}
          </span>
          <span data-testid={`rollout-wave-${s.wave}-threshold`}>
            {isOverThreshold(s, thresholds) ? (
              <StatusIndicator type="error">over threshold</StatusIndicator>
            ) : (
              <StatusIndicator type="success">within threshold</StatusIndicator>
            )}
          </span>
        </SpaceBetween>
      ),
    },
  ];

  const haltColumns: TableProps.ColumnDefinition<HaltEntry>[] = [
    { id: "wave", header: "Wave", cell: (h) => textOrDash(h.wave) },
    { id: "kind", header: "Kind", cell: (h) => textOrDash(h.kind) },
    { id: "reason", header: "Reason", cell: (h) => textOrDash(h.reason) },
    { id: "decided", header: "Decided", cell: (h) => isoOrDash(h.decidedAtMs) },
    {
      id: "resumed",
      header: "Resumed",
      cell: (h) => (typeof h.clearedAtMs === "number" ? isoOrDash(h.clearedAtMs) : "open"),
    },
  ];

  const carColumns: TableProps.ColumnDefinition<VehicleStatusRow>[] = [
    {
      id: "vin",
      header: "VIN",
      cell: (v) => (
        <Link href={`/software/history/${encodeURIComponent(v.vin)}`} data-testid="rollout-vin-link">
          {String(v.vin)}
        </Link>
      ),
    },
    { id: "wave", header: "Wave", cell: (v) => textOrDash(v.wave) },
    { id: "state", header: "State", cell: (v) => textOrDash(v.state) },
    {
      id: "progress",
      header: "Progress %",
      cell: (v) => (typeof v.progressPct === "number" ? `${v.progressPct}%` : "—"),
    },
    { id: "reason", header: "Reason code", cell: (v) => textOrDash(v.reasonCode) },
    { id: "updated", header: "Updated", cell: (v) => isoOrDash(v.updatedAtMs) },
    { id: "targets", header: "Targets", cell: (v) => perTargetText(v) },
  ];

  let summaryBody: React.ReactNode;
  if (state.kind === "no-group") summaryBody = <NoGroupAlert />;
  else if (state.kind === "unavailable") summaryBody = <UnavailableAlert />;
  else if (state.kind === "error") summaryBody = <ErrorAlert message={state.message} onRetry={() => void load()} />;
  else if (state.kind === "loading") summaryBody = <StatusIndicator type="loading">Loading rollout</StatusIndicator>;
  else if (summarySource)
    summaryBody = (
      <SpaceBetween size="m">
        <KeyValuePairs
          columns={4}
          items={[
            { label: "Status", value: <span data-testid="rollout-status">{textOrDash(summarySource.status)}</span> },
            {
              label: "Bundle",
              value: summarySource.bundleId
                ? `${summarySource.bundleId}@${textOrDash(summarySource.bundleVersion)}`
                : "—",
            },
            { label: "Channel", value: textOrDash(summarySource.channel) },
            { label: "Expires", value: isoOrDash(summarySource.expiresAtMs) },
          ]}
        />
        <Box data-testid="rollout-threshold-text">{thresholdText}</Box>
      </SpaceBetween>
    );

  // A fragment, not a wrapper: the screen's root SpaceBetween lays these blocks out (and
  // flattens fragments), so the summary Container is the first visible block.
  return (
    <>
      <Container
        data-testid="rollout-summary"
        header={
          <Header
            variant="h2"
            description="Live OTA rollout state. Halting and resuming are on the campaign details screen."
            actions={
              <SpaceBetween size="xs" direction="horizontal">
                <Link
                  href={`/software/ota-campaigns/${encodeURIComponent(campaignId)}`}
                  data-testid="rollout-campaign-link"
                >
                  Campaign details
                </Link>
                <Button
                  data-testid="rollout-refresh"
                  iconName="refresh"
                  disabled={state.kind === "no-group"}
                  onClick={() => void load()}
                >
                  Refresh
                </Button>
              </SpaceBetween>
            }
          >
            {campaignId}
          </Header>
        }
      >
        {summaryBody}
      </Container>

      {data && (
        <>
          <Table
            data-testid="rollout-waves-table"
            wrapLines
            columnDefinitions={waveColumns}
            items={stats}
            trackBy={(s) => String(s.wave)}
            empty={<Box textAlign="center" color="inherit">No waves</Box>}
            header={<Header variant="h2">Waves</Header>}
          />

          <Table
            data-testid="rollout-halts-table"
            wrapLines
            columnDefinitions={haltColumns}
            items={[...halts]}
            empty={<Box textAlign="center" color="inherit">No halts</Box>}
            header={<Header variant="h2">Halt history</Header>}
          />

          <Table
            data-testid="rollout-cars-table"
            wrapLines
            columnDefinitions={carColumns}
            items={[...visibleCars]}
            trackBy="vin"
            empty={
              <Box textAlign="center" color="inherit" data-testid="rollout-cars-empty">
                {vehicles.length === 0 ? "No car has reported for this campaign" : "No cars match the filter"}
              </Box>
            }
            filter={
              <TextFilter
                data-testid="rollout-cars-filter"
                filteringText={filterText}
                filteringPlaceholder="Find by VIN or state"
                onChange={({ detail }) => setFilterText(detail.filteringText)}
              />
            }
            header={
              <Header
                variant="h2"
                counter={filterText.trim() ? `(${visibleCars.length}/${vehicles.length})` : `(${vehicles.length})`}
              >
                Cars
              </Header>
            }
          />
        </>
      )}
    </>
  );
}

// ── Screen ───────────────────────────────────────────────────────────────────

export default function RolloutMonitorView() {
  const [searchParams, setSearchParams] = useSearchParams();
  const campaignId = (searchParams.get("campaign") ?? "").trim();

  const pick = useCallback(
    (id: string) => {
      const next = new URLSearchParams(searchParams);
      next.set("campaign", id);
      setSearchParams(next, { replace: true });
    },
    [searchParams, setSearchParams],
  );

  return (
    <SpaceBetween size="l">
      {settleMarker()}
      {campaignId ? <CampaignRollout key={campaignId} campaignId={campaignId} /> : <CampaignPicker onPick={pick} />}
    </SpaceBetween>
  );
}
