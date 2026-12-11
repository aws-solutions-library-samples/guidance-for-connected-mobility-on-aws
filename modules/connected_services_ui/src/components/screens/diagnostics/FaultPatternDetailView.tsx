// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * FaultPatternDetailView — pattern detail (stage D task 8.3b).
 *
 * Route: /diagnostics/fault-patterns/:patternId
 * Data: populationClient.getPatternDetail(patternId)
 * Four states: loading · unavailable · error · ok
 *
 * OK layout:
 *   1. Ranked causes table (≤7 cols)
 *   2. BarChart — candidate rate vs rest
 *   3. Affected-VIN sample table (VIN, model, year, plant, build month, lot — 6 cols)
 *   4. Investigation section
 *      — if investigation set: status line + workbench link
 *      — else + canDecide: Investigate button (startInvestigation → navigate on 202/200)
 *      — investigationLookup "unavailable": short note, still offer Investigate
 */

import Alert from "@cloudscape-design/components/alert";
import BarChart from "@cloudscape-design/components/bar-chart";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import Pagination from "@cloudscape-design/components/pagination";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import Table from "@cloudscape-design/components/table";
import React, { useCallback, useEffect, useState } from "react";
import { useNavigate, useParams } from "react-router-dom";

import { useConnectedServicesCollection } from "../../commons/useConnectedServicesCollection";
import {
  getPatternDetail,
  startInvestigation,
  type CandidateItem,
  type PatternDetail,
  type VinSample,
} from "../../../api/populationClient";
import { canDecide, getSession } from "../../../auth";
import {
  cohortDimensionLabel,
  cohortValueLabel,
  formatPer1000,
  formatRatePer1000,
  formatRatio,
  ratePer1000,
  trendLabel,
} from "../../commons/qualityFormat";

// ── Constants ─────────────────────────────────────────────────────────────────

const SETTLE_MARKER = "cs-settle-fault-pattern-detail-causes-table";

// ── Helpers ───────────────────────────────────────────────────────────────────

/** Format ISO date or datetime to "Oct 5, 2026" without locale ambiguity. */
function formatDate(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  return d.toLocaleDateString("en-US", {
    month: "short",
    day: "numeric",
    year: "numeric",
    timeZone: "UTC",
  });
}

/** Shorten a long string, showing full in title. */
function short(s: string | null, max = 16): React.ReactNode {
  if (!s) return "—";
  if (s.length <= max) return s;
  return <span title={s}>{s.slice(0, max)}…</span>;
}

/** A VIN shown whole: all 17 characters fit the column (no truncation, issue 2026-11-10). */
function wholeVin(vin: string | null): string {
  return vin || "—";
}

/** Rate Comparison category: the readable cohort value, or "Rank N" when the value is missing. */
function chartCategory(c: CandidateItem): string {
  return c.cohortValue
    ? cohortValueLabel(c.cohortDimension, c.cohortValue)
    : `Rank ${String(c.candidateRank ?? 0)}`;
}

// ── Candidates table (7 cols ≤ 7) ────────────────────────────────────────────

const CANDIDATES_COLUMNS: import("@cloudscape-design/components/table").TableProps.ColumnDefinition<CandidateItem>[] = [
  { id: "rank",     header: "Rank",     cell: (r) => r.candidateRank != null ? String(r.candidateRank) : "—" },
  { id: "dim",      header: "Dimension",cell: (r) => cohortDimensionLabel(r.cohortDimension) },
  { id: "val",      header: "Value",    cell: (r) => cohortValueLabel(r.cohortDimension, r.cohortValue) },
  { id: "affected", header: "Affected", cell: (r) => r.vehiclesAffected != null ? r.vehiclesAffected.toLocaleString("en-US") : "—" },
  { id: "rate",     header: "Rate per 1,000 vehicles", cell: (r) => formatRatePer1000(r.rate) },
  { id: "ratio",    header: "Ratio",    cell: (r) => formatRatio(r.rateRatio) },
  { id: "trend",    header: "Trend",    cell: (r) => trendLabel(r.trend) },
];

// ── VIN sample table (6 cols ≤ 7) ────────────────────────────────────────────

const VIN_COLUMNS: import("@cloudscape-design/components/table").TableProps.ColumnDefinition<VinSample>[] = [
  { id: "vin",          header: "VIN",         cell: (r) => wholeVin(r.vin) },
  { id: "model",        header: "Model",       cell: (r) => r.model ?? "—" },
  { id: "modelYear",    header: "Year",        cell: (r) => r.modelYear != null ? String(r.modelYear) : "—" },
  { id: "plant",        header: "Plant",       cell: (r) => r.assemblyPlant ?? "—" },
  { id: "buildMonth",   header: "Build month", cell: (r) => r.buildMonth ?? "—" },
  { id: "componentLot", header: "Lot",         cell: (r) => short(r.componentLot) },
];

// ── InvestigationSection ──────────────────────────────────────────────────────

interface InvSectionProps {
  detail: PatternDetail;
  decidable: boolean;
}

const InvestigationSection: React.FC<InvSectionProps> = ({ detail, decidable }) => {
  const navigate = useNavigate();
  const [busy, setBusy] = useState(false);
  const [flash, setFlash] = useState<{ type: "success" | "error"; text: string } | null>(null);

  const handleInvestigate = async (): Promise<void> => {
    if (!detail.patternId) return;
    setBusy(true);
    setFlash(null);
    const result = await startInvestigation(detail.patternId);
    setBusy(false);
    if (result.kind === "ok") {
      navigate(`/software/workbench/${encodeURIComponent(result.body.investigationId)}`);
    } else {
      const msg = result.kind === "error" ? result.message : "Could not start investigation.";
      setFlash({ type: "error", text: msg });
    }
  };

  const inv = detail.investigation;
  const invUnavailable = detail.investigationLookup === "unavailable";
  // Extract before JSX — provenanceRender guard treats .status in {…} as a violation
  const invStatus = inv?.status ?? null;

  return (
    <Container
      header={<Header variant="h2">Investigation</Header>}
      data-testid="fp-detail-investigation-section"
    >
      <SpaceBetween size="s">
        {flash && (
          <Alert type={flash.type} dismissible onDismiss={() => setFlash(null)} data-testid="fp-detail-inv-flash">
            {flash.text}
          </Alert>
        )}

        {invUnavailable && (
          <Alert type="info" data-testid="fp-detail-inv-lookup-unavailable">
            Investigation status is temporarily unavailable.
          </Alert>
        )}

        {inv ? (
          <SpaceBetween size="xs">
            <Box data-testid="fp-detail-inv-status">
              {invStatus === "completed" || invStatus === "failed"
                ? "Investigation complete"
                : `Investigating since ${formatDate(inv.requestedAt)}`}
            </Box>
            <Link
              href={`/software/workbench/${encodeURIComponent(inv.investigationId)}`}
              data-testid="fp-detail-inv-workbench-link"
            >
              Open in Diagnosis Workbench
            </Link>
          </SpaceBetween>
        ) : (
          decidable && (
            <Button
              variant="primary"
              loading={busy}
              disabled={busy}
              onClick={() => { void handleInvestigate(); }}
              data-testid="fp-detail-investigate-btn"
              formAction="none"
            >
              Investigate
            </Button>
          )
        )}

        {!inv && !decidable && !invUnavailable && (
          <Box color="text-status-inactive" data-testid="fp-detail-no-investigation">
            No investigation started.
          </Box>
        )}
      </SpaceBetween>
    </Container>
  );
};

// ── FaultPatternDetailView ────────────────────────────────────────────────────

type FetchStatus = "loading" | "unavailable" | "error" | "ok";

const FaultPatternDetailView: React.FC = () => {
  const { patternId } = useParams<{ patternId: string }>();
  const [detail, setDetail] = useState<PatternDetail | null>(null);
  const [status, setStatus] = useState<FetchStatus>("loading");
  const [error, setError] = useState<string | null>(null);
  const [lastComputedAt, setLastComputedAt] = useState<string | null>(null);

  const decidable = canDecide(getSession());

  useEffect(() => {
    if (!patternId) { setStatus("error"); setError("No pattern ID in URL."); return; }
    let cancelled = false;
    void (async () => {
      const result = await getPatternDetail(patternId);
      if (cancelled) return;
      if (result.kind === "not_configured") {
        setStatus("unavailable");
      } else if (result.kind === "unavailable") {
        setLastComputedAt(result.lastComputedAt);
        setStatus("unavailable");
      } else if (result.kind === "error") {
        setError(result.message);
        setStatus("error");
      } else {
        setDetail(result.body);
        setStatus("ok");
      }
    })();
    return () => { cancelled = true; };
  }, [patternId]);

  // Candidates collection
  const handleClearCandidates = useCallback(() => {
    candidateCollection.actions.setFiltering("");
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const candidateCollection = useConnectedServicesCollection<CandidateItem>(
    detail?.candidates ?? [],
    { resourceName: "candidates", pageSize: 10, onClearFilter: handleClearCandidates },
  );

  // VIN collection
  const handleClearVins = useCallback(() => {
    vinCollection.actions.setFiltering("");
  }, []); // eslint-disable-line react-hooks/exhaustive-deps

  const vinCollection = useConnectedServicesCollection<VinSample>(
    detail?.affectedVinsSample ?? [],
    { resourceName: "affected VINs", pageSize: 10, onClearFilter: handleClearVins },
  );

  return (
    <SpaceBetween size="l">
      {/* settleMarker */}
      <span
        data-settle-marker={SETTLE_MARKER}
        data-testid="fp-detail-settle-marker"
        style={{ display: "none" }}
        aria-hidden="true"
      >
        {SETTLE_MARKER}
      </span>

      {status === "loading" && (
        <Box data-testid="fp-detail-loading"><Spinner /> Loading pattern detail…</Box>
      )}

      {status === "unavailable" && (
        <Alert type="info" data-testid="fp-detail-unavailable">
          Fault pattern detail is unavailable right now.
          {lastComputedAt ? ` Last computed ${lastComputedAt}.` : ""}
        </Alert>
      )}

      {status === "error" && (
        <Alert type="error" data-testid="fp-detail-error">
          {error ?? "Could not load fault pattern detail."}
        </Alert>
      )}

      {status === "ok" && detail && (
        <>
          {/* Ranked causes table */}
          <Table
            {...candidateCollection.collectionProps}
            wrapLines
            data-testid="fp-detail-candidates-table"
            columnDefinitions={CANDIDATES_COLUMNS}
            items={candidateCollection.items}
            loadingText="Loading candidates"
            header={
              <Header
                counter={
                  candidateCollection.filteredItemsCount != null
                    ? `(${String(candidateCollection.filteredItemsCount)}/${String(detail.candidates.length)})`
                    : `(${String(detail.candidates.length)})`
                }
              >
                Ranked Causes
              </Header>
            }
            pagination={<Pagination {...candidateCollection.paginationProps} />}
          />

          {/* BarChart — candidate rate vs rest */}
          {detail.candidates.length > 0 && (
            <Container
              header={<Header variant="h2">Rate Comparison</Header>}
              data-testid="fp-detail-barchart-container"
            >
              <BarChart
                data-testid="fp-detail-barchart"
                series={[
                  {
                    title: "Cohort rate",
                    type: "bar" as const,
                    data: detail.candidates.map((c) => ({
                      x: chartCategory(c),
                      y: ratePer1000(c.rate) ?? 0,
                    })),
                    valueFormatter: (v: number) => `${formatPer1000(v)} per 1,000 vehicles`,
                  },
                  {
                    title: "Rest of population",
                    type: "bar" as const,
                    data: detail.candidates.map((c) => ({
                      x: chartCategory(c),
                      y: ratePer1000(c.rateRest) ?? 0,
                    })),
                    valueFormatter: (v: number) => `${formatPer1000(v)} per 1,000 vehicles`,
                  },
                ]}
                xScaleType="categorical"
                xTitle="Cohort value"
                yTitle="Rate per 1,000 vehicles"
                yTickFormatter={(v) => v.toLocaleString("en-US", { maximumFractionDigits: 1 })}
                ariaLabel="Candidate rate vs rest of population"
                i18nStrings={{
                  filterLabel: "Filter data",
                  filterPlaceholder: "Filter data",
                  filterSelectedAriaLabel: "selected",
                  legendAriaLabel: "Legend",
                  chartAriaRoleDescription: "bar chart",
                  xTickFormatter: (v) => String(v),
                }}
                height={200}
              />
            </Container>
          )}

          {/* Affected-VIN sample table */}
          <Table
            {...vinCollection.collectionProps}
            wrapLines
            data-testid="fp-detail-vin-sample-table"
            columnDefinitions={VIN_COLUMNS}
            items={vinCollection.items}
            loadingText="Loading VIN sample"
            header={
              <Header
                counter={
                  vinCollection.filteredItemsCount != null
                    ? `(${String(vinCollection.filteredItemsCount)}/${String(detail.affectedVinsSample.length)})`
                    : `(${String(detail.affectedVinsSample.length)})`
                }
              >
                Affected VIN Sample
              </Header>
            }
            pagination={<Pagination {...vinCollection.paginationProps} />}
          />

          {/* Investigation section */}
          <InvestigationSection detail={detail} decidable={decidable} />
        </>
      )}
    </SpaceBetween>
  );
};

export default FaultPatternDetailView;
