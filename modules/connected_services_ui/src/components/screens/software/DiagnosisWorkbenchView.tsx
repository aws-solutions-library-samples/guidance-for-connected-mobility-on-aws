// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * DiagnosisWorkbenchView — investigation viewer (stage D task 8.3d).
 *
 * Route /software/workbench/:investigationId — fetches via getInvestigation,
 * polls every 15 s while status is queued/running.
 * Bare /software/workbench → landing: "Open a fault pattern…".
 *
 * Never shows requestedBy or any sub (user identifier).
 */

import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import Link from "@cloudscape-design/components/link";
import Pagination from "@cloudscape-design/components/pagination";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import Table from "@cloudscape-design/components/table";
import Textarea from "@cloudscape-design/components/textarea";
import React, { useCallback, useEffect, useRef, useState } from "react";
import { useParams } from "react-router-dom";

import { useConnectedServicesCollection } from "../../commons/useConnectedServicesCollection";
import {
  decideInvestigation,
  declineInvestigation,
  getInvestigation,
  type CandidateItem,
  type InvestigationBody,
  type RemedyOption,
  type VehicleReads,
  type VehicleReadsCar,
  type VinSample,
} from "../../../api/populationClient";
import { canDecide, getSession } from "../../../auth";
import {
  cohortDimensionLabel,
  cohortValueLabel,
  confidenceLabel,
  diagnosisSourceLabel,
  failureModeTextLabel,
  formatPValue,
  formatRatio,
  decisionOutcomeLabel,
  remedyTypeLabel,
  severityLabel,
} from "../../commons/qualityFormat";

// ── Settle markers (keep both for seam1 compat) ───────────────────────────────

const SETTLE_MARKER = "cs-settle-diagnosis-workbench-stepper";

/** Legacy seam-1 compat export — approval-step concept retired in stage D. */
export const APPROVAL_STEP_SETTLE_MARKER = "cs-settle-workbench-approval-step";

// ── Helpers ───────────────────────────────────────────────────────────────────

function formatDate(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  return d.toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
}

/** "Nov 11, 2026, 14:24 UTC": a read is time-sensitive (spec D4's 90 s window). */
function formatDateTimeUtc(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  const day = d.toLocaleDateString("en-US", { month: "short", day: "numeric", year: "numeric", timeZone: "UTC" });
  const time = d.toLocaleTimeString("en-GB", { hour: "2-digit", minute: "2-digit", hour12: false, timeZone: "UTC" });
  return `${day}, ${time} UTC`;
}

function isExpired(expiresAt: string | null): boolean {
  if (!expiresAt) return false;
  return new Date(expiresAt).getTime() < Date.now();
}

/** A VIN shown whole: all 17 characters fit the column (no truncation, issue 2026-11-10). */
function wholeVin(vin: string | null): string {
  return vin || "—";
}

function shortId(s: string | null, max = 14): React.ReactNode {
  if (!s) return "—";
  if (s.length <= max) return s;
  return <span title={s}>{s.slice(0, max)}…</span>;
}

// ── Columns ───────────────────────────────────────────────────────────────────

const CANDIDATE_COLS: import("@cloudscape-design/components/table").TableProps.ColumnDefinition<CandidateItem>[] = [
  { id: "rank",   header: "Rank",      cell: (r) => r.candidateRank != null ? String(r.candidateRank) : "—" },
  { id: "dim",    header: "Dimension", cell: (r) => cohortDimensionLabel(r.cohortDimension) },
  { id: "val",    header: "Value",     cell: (r) => cohortValueLabel(r.cohortDimension, r.cohortValue) },
  { id: "ratio",  header: "Ratio",     cell: (r) => formatRatio(r.rateRatio) },
  { id: "pValue", header: "p-value",   cell: (r) => formatPValue(r.pValue) },
];

const OPTIONS_COLS: import("@cloudscape-design/components/table").TableProps.ColumnDefinition<RemedyOption>[] = [
  {
    id: "remedy",
    header: "Remedy",
    cell: (r) => (
      <SpaceBetween size="xxxs">
        <span>{remedyTypeLabel(r.remedyType)}</span>
        {r.recommended && (
          <Box color="text-status-success" fontSize="body-s" data-testid="wb-option-recommended-badge">
            ★ recommended
          </Box>
        )}
      </SpaceBetween>
    ),
  },
  { id: "parts",     header: "Parts cost/veh",  cell: (r) => r.partsCostPerVehicleUsd != null ? `$${r.partsCostPerVehicleUsd.toLocaleString("en-US")}` : "—" },
  { id: "labor",     header: "Labor hrs",       cell: (r) => r.laborHoursPerVehicle != null ? String(r.laborHoursPerVehicle) : "—" },
  { id: "vehicles",  header: "Total vehicles",  cell: (r) => r.totalVehicles != null ? r.totalVehicles.toLocaleString("en-US") : "—" },
  { id: "cost",      header: "Total cost",      cell: (r) => r.totalRemedyCostUsd != null ? `$${r.totalRemedyCostUsd.toLocaleString("en-US")}` : "—" },
  { id: "tradeoffs", header: "Trade-offs",      cell: (r) => r.tradeoffs ?? "—" },
  {
    id: "delivery",
    header: "Delivery",
    cell: (r) => {
      if (r.overTheAir == null) return "—";
      const mode = r.overTheAir ? "OTA" : "Shop";
      return r.leadTimeWeeks != null ? `${mode} · ${r.leadTimeWeeks} wks` : mode;
    },
  },
];

const VIN_COLS: import("@cloudscape-design/components/table").TableProps.ColumnDefinition<VinSample>[] = [
  { id: "vin",     header: "VIN",         cell: (r) => wholeVin(r.vin) },
  { id: "model",   header: "Model",       cell: (r) => r.model ?? "—" },
  { id: "year",    header: "Year",        cell: (r) => r.modelYear != null ? String(r.modelYear) : "—" },
  { id: "plant",   header: "Plant",       cell: (r) => r.assemblyPlant ?? "—" },
  { id: "build",   header: "Build month", cell: (r) => r.buildMonth ?? "—" },
  { id: "lot",     header: "Lot",         cell: (r) => shortId(r.componentLot) },
];

// ── Cars asked columns (spec D8) ──────────────────────────────────────────────

const CARS_ASKED_COLS: import("@cloudscape-design/components/table").TableProps.ColumnDefinition<VehicleReadsCar>[] = [
  {
    id: "role",
    header: "Role",
    cell: (car) => {
      const roleVal = car.role;
      if (roleVal === "affected") return "Affected";
      if (roleVal === "control") return "Matched";
      return "—";
    },
  },
  {
    id: "vin",
    header: "VIN",
    cell: (car) => {
      const vinVal = car.vin;
      return vinVal ?? "—";
    },
  },
  {
    id: "answer",
    header: "Answer",
    cell: (car) => {
      const answered = car.answered;
      return answered === true ? "Answered" : "No answer";
    },
  },
  {
    id: "codes",
    header: "Codes",
    cell: (car) => {
      const answered = car.answered;
      const codes = car.codes;
      if (answered !== true) return "—";
      if (codes.length === 0) return "None";
      const formatted = codes
        .filter((c) => c.code != null)
        .map((c) => {
          const codeVal = c.code;
          const codeStatus = c.status;
          if (codeStatus != null) return `${codeVal} (${codeStatus})`;
          return codeVal ?? "";
        })
        .filter(Boolean)
        .join(", ");
      return formatted || "None";
    },
  },
  {
    id: "freezeFrame",
    header: "Freeze frame",
    cell: (car) => {
      const codes = car.codes;
      const parts: string[] = [];
      for (const c of codes) {
        const ff = c.freezeFrame;
        if (ff == null) continue;
        const codeLabel = c.code ?? "—";
        const signals: string[] = [];
        for (const [signalName, sig] of Object.entries(ff)) {
          const sigValue = sig.value;
          const sigUnit = sig.unit;
          if (sigValue == null) continue;
          signals.push(sigUnit != null
            ? `${signalName}: ${sigValue} ${sigUnit}`
            : `${signalName}: ${sigValue}`);
        }
        if (signals.length > 0) parts.push(`${codeLabel}: ${signals.join(", ")}`);
      }
      return parts.length > 0 ? parts.join("; ") : "—";
    },
  },
  {
    id: "versions",
    header: "Versions",
    cell: (car) => {
      const identity = car.identity;
      const ecuEntries = Object.entries(identity);
      if (ecuEntries.length === 0) return "—";
      const parts = ecuEntries.map(([ecuName, ecuData]) => {
        const sw = ecuData.sw;
        const hw = ecuData.hw;
        const expectedSw = ecuData.expectedSw;
        const expectedHw = ecuData.expectedHw;
        return `${ecuName}: software ${sw ?? "—"}, hardware ${hw ?? "—"} (expected software ${expectedSw ?? "—"}, hardware ${expectedHw ?? "—"})`;
      });
      return parts.join("; ");
    },
  },
];

// ── DecidePanel ───────────────────────────────────────────────────────────────

interface DecidePanelProps {
  investigationId: string;
  options: readonly RemedyOption[];
  recommendedOptionId: string | null;
}

const DecidePanel: React.FC<DecidePanelProps> = ({
  investigationId, options, recommendedOptionId,
}) => {
  const defaultOpt = recommendedOptionId ?? options[0]?.remedyOptionId ?? null;
  const [selectedOptionId, setSelectedOptionId] = useState<string | null>(defaultOpt);
  const [notes, setNotes] = useState("");
  const [declineReason, setDeclineReason] = useState("");
  const [busy, setBusy] = useState(false);
  const [flash, setFlash] = useState<{ type: "success" | "error" | "info"; text: string } | null>(null);

  const selectOptions = options.map((o) => ({
    value: o.remedyOptionId ?? "",
    label: `${remedyTypeLabel(o.remedyType)} ${o.recommended ? "★ recommended" : ""}`.trim(),
  }));

  const handleAccept = async (): Promise<void> => {
    setBusy(true); setFlash(null);
    const res = await decideInvestigation(investigationId, {
      optionId: selectedOptionId ?? undefined,
      notes: notes || undefined,
    });
    setBusy(false);
    if (res.kind === "ok") {
      setFlash({
        type: "success",
        text: `Decision recorded: ${res.body.decision ? decisionOutcomeLabel(res.body.decision) : "accepted"}.`,
      });
    } else if (res.kind === "error" && res.status === 409) {
      setFlash({ type: "info", text: "This investigation has already been decided." });
    } else {
      const msg = res.kind === "error" ? res.message : "Could not record decision.";
      setFlash({ type: "error", text: msg });
    }
  };

  const handleDecline = async (): Promise<void> => {
    setBusy(true); setFlash(null);
    const res = await declineInvestigation(investigationId, {
      reason: declineReason || undefined,
    });
    setBusy(false);
    if (res.kind === "ok") {
      setFlash({ type: "success", text: `Decision recorded: ${res.body.decision ?? "declined"}.` });
    } else if (res.kind === "error" && res.status === 409) {
      setFlash({ type: "info", text: "This investigation has already been decided." });
    } else {
      const msg = res.kind === "error" ? res.message : "Could not record decision.";
      setFlash({ type: "error", text: msg });
    }
  };

  return (
    <Container
      header={<Header variant="h2">Decision</Header>}
      data-testid="wb-decide-panel"
    >
      <SpaceBetween size="m">
        {flash && (
          <Alert
            type={flash.type}
            dismissible
            onDismiss={() => setFlash(null)}
            data-testid="wb-decide-flash"
          >
            {flash.text}
          </Alert>
        )}

        {selectOptions.length > 0 && (
          <Box>
            <Box variant="awsui-key-label">Remedy option</Box>
            <Select
              options={selectOptions}
              selectedOption={selectOptions.find((o) => o.value === (selectedOptionId ?? "")) ?? null}
              onChange={({ detail }) => setSelectedOptionId(detail.selectedOption.value ?? null)}
              data-testid="wb-decide-option-select"
            />
          </Box>
        )}

        <Box>
          <Box variant="awsui-key-label">
            Notes (optional, {notes.length}/1000)
          </Box>
          <Textarea
            value={notes}
            onChange={({ detail }) => {
              if (detail.value.length <= 1000) setNotes(detail.value);
            }}
            placeholder="Optional engineering notes…"
            rows={3}
            data-testid="wb-decide-notes"
          />
        </Box>

        <Box>
          <Box variant="awsui-key-label">
            Decline reason (optional, {declineReason.length}/500)
          </Box>
          <Textarea
            value={declineReason}
            onChange={({ detail }) => {
              if (detail.value.length <= 500) setDeclineReason(detail.value);
            }}
            placeholder="Optional reason for declining…"
            rows={2}
            data-testid="wb-decide-decline-reason"
          />
        </Box>

        <SpaceBetween size="s" direction="horizontal">
          <Button
            variant="primary"
            loading={busy}
            disabled={busy}
            onClick={() => { void handleAccept(); }}
            formAction="none"
            data-testid="wb-accept-btn"
          >
            Accept
          </Button>
          <Button
            variant="normal"
            loading={busy}
            disabled={busy}
            onClick={() => { void handleDecline(); }}
            formAction="none"
            data-testid="wb-decline-btn"
          >
            Decline
          </Button>
        </SpaceBetween>
      </SpaceBetween>
    </Container>
  );
};

// ── ResultView ────────────────────────────────────────────────────────────────

interface ResultViewProps {
  inv: InvestigationBody;
  decidable: boolean;
}

const ResultView: React.FC<ResultViewProps> = ({ inv, decidable }) => {
  const result = inv.result;

  // resultLookup unavailable
  if (inv.resultLookup === "unavailable" || (inv.status === "completed" && result == null)) {
    return (
      <Alert type="info" data-testid="wb-result-unavailable">
        The result couldn't be loaded.
      </Alert>
    );
  }

  if (!result) return null;

  const expired = isExpired(result.expiresAt);
  const showDecide = decidable && !expired;

  return (
    <SpaceBetween size="l">
      {/* Headline */}
      <Container
        header={<Header variant="h2">Result</Header>}
        data-testid="wb-result-headline-container"
      >
        <SpaceBetween size="s">
          <Box data-testid="wb-result-headline">{result.headline ?? "—"}</Box>
          <Box>
            <Box variant="awsui-key-label">Severity</Box>
            <Box data-testid="wb-result-severity">{severityLabel(result.severity)}</Box>
          </Box>
          <Box>
            <Box variant="awsui-key-label">Confidence</Box>
            <Box data-testid="wb-result-confidence">{confidenceLabel(result.confidence)}</Box>
          </Box>
          <Box>
            <Box variant="awsui-key-label">Computed</Box>
            <Box data-testid="wb-result-computed-at">{formatDate(result.computedAt)}</Box>
          </Box>
          <Box>
            <Box variant="awsui-key-label">Expires</Box>
            <Box data-testid="wb-result-expires-at">{formatDate(result.expiresAt)}</Box>
          </Box>
          <Box>
            <Box variant="awsui-key-label">Diagnosis source</Box>
            <Box data-testid="wb-result-diagnosis-source">{diagnosisSourceLabel(result.diagnosisSource)}</Box>
          </Box>
          {expired && (
            <Alert type="warning" data-testid="wb-result-expired-banner">
              This result has expired. No decision controls are shown.
            </Alert>
          )}
        </SpaceBetween>
      </Container>

      {/* Root cause */}
      <Container
        header={<Header variant="h2">Root Cause</Header>}
        data-testid="wb-root-cause-container"
      >
        <SpaceBetween size="s">
          <Box>
            <Box variant="awsui-key-label">Reasoning</Box>
            <Box data-testid="wb-root-cause-reasoning">{result.rootCause.reasoning ?? "—"}</Box>
          </Box>
          <Box>
            <Box variant="awsui-key-label">Confidence</Box>
            <Box data-testid="wb-root-cause-confidence">{confidenceLabel(result.rootCause.confidence)}</Box>
          </Box>
        </SpaceBetween>
      </Container>

      {/* Failure mode */}
      <Container
        header={<Header variant="h2">Failure Mode</Header>}
        data-testid="wb-failure-mode-container"
      >
        <SpaceBetween size="s">
          <Box>
            <Box variant="awsui-key-label">Component</Box>
            <Box data-testid="wb-failure-mode-component">{failureModeTextLabel(result.failureMode.component)}</Box>
          </Box>
          <Box>
            <Box variant="awsui-key-label">Mechanism</Box>
            <Box data-testid="wb-failure-mode-mechanism">{failureModeTextLabel(result.failureMode.mechanism)}</Box>
          </Box>
        </SpaceBetween>
      </Container>

      {/* Candidates */}
      <CandidatesTable candidates={result.candidates} />

      {/* Options */}
      <OptionsTable options={result.options} />

      {/* Affected VINs */}
      <VinListTable label="Affected VINs" sample={result.affectedVins.sample} count={result.affectedVins.count} testPrefix="wb-affected" />

      {/* Control sample */}
      <VinListTable label="Control Sample" sample={result.controls.sample} count={result.controls.count} testPrefix="wb-controls" />

      {/* Cars asked */}
      {result.vehicleReads != null && (
        <CarsAskedContainer reads={result.vehicleReads} />
      )}

      {/* Decide panel */}
      {showDecide && (
        <DecidePanel
          investigationId={inv.investigationId}
          options={result.options}
          recommendedOptionId={result.recommendedOptionId}
        />
      )}
    </SpaceBetween>
  );
};

// ── Sub-tables ────────────────────────────────────────────────────────────────

// ── CarsAskedContainer (spec D8) ──────────────────────────────────────────────

interface CarsAskedContainerProps {
  reads: VehicleReads;
}

const CarsAskedContainer: React.FC<CarsAskedContainerProps> = ({ reads }) => {
  const rows = reads.cars.filter((car) => car.vin !== null);
  const askedAt = reads.askedAt;
  const sentence = reads.sentence;

  return (
    <Container
      header={<Header variant="h2">Cars asked</Header>}
      data-testid="wb-cars-asked"
    >
      <SpaceBetween size="s">
        <Box>
          <Box variant="awsui-key-label">Asked</Box>
          <Box data-testid="wb-cars-asked-at">{formatDateTimeUtc(askedAt)}</Box>
        </Box>
        {sentence != null && (
          <Box data-testid="wb-cars-asked-sentence">{sentence}</Box>
        )}
        {rows.length > 0 && (
          <Table
            wrapLines
            data-testid="wb-cars-asked-table"
            columnDefinitions={CARS_ASKED_COLS}
            items={rows}
            header={
              <Header counter={`(${String(rows.length)})`}>Cars</Header>
            }
          />
        )}
      </SpaceBetween>
    </Container>
  );
};

const CandidatesTable: React.FC<{ candidates: readonly CandidateItem[] }> = ({ candidates }) => {
  const handleClear = useCallback(() => { col.actions.setFiltering(""); }, []); // eslint-disable-line react-hooks/exhaustive-deps
  const col = useConnectedServicesCollection<CandidateItem>(
    candidates as CandidateItem[],
    { resourceName: "candidates", pageSize: 10, onClearFilter: handleClear },
  );
  return (
    <Table
      {...col.collectionProps}
      wrapLines
      data-testid="wb-candidates-table"
      columnDefinitions={CANDIDATE_COLS}
      items={col.items}
      header={<Header counter={`(${String(col.items.length)})`}>Ranked Candidates</Header>}
      pagination={<Pagination {...col.paginationProps} />}
    />
  );
};

const OptionsTable: React.FC<{ options: readonly RemedyOption[] }> = ({ options }) => {
  const handleClear = useCallback(() => { col.actions.setFiltering(""); }, []); // eslint-disable-line react-hooks/exhaustive-deps
  const col = useConnectedServicesCollection<RemedyOption>(
    options as RemedyOption[],
    { resourceName: "options", pageSize: 10, onClearFilter: handleClear },
  );
  return (
    <Table
      {...col.collectionProps}
      wrapLines
      data-testid="wb-options-table"
      columnDefinitions={OPTIONS_COLS}
      items={col.items}
      header={<Header counter={`(${String(col.items.length)})`}>Remedy Options</Header>}
      pagination={<Pagination {...col.paginationProps} />}
    />
  );
};

const VinListTable: React.FC<{
  label: string;
  sample: readonly VinSample[];
  count: number | null;
  testPrefix: string;
}> = ({ label, sample, count, testPrefix }) => {
  const handleClear = useCallback(() => { col.actions.setFiltering(""); }, []); // eslint-disable-line react-hooks/exhaustive-deps
  const col = useConnectedServicesCollection<VinSample>(
    sample as VinSample[],
    { resourceName: "VINs", pageSize: 10, onClearFilter: handleClear },
  );
  return (
    <Table
      {...col.collectionProps}
      wrapLines
      data-testid={`${testPrefix}-vin-table`}
      columnDefinitions={VIN_COLS}
      items={col.items}
      header={
        <Header counter={count != null ? String(count) : `(${String(sample.length)})`}>
          {label}
        </Header>
      }
      pagination={<Pagination {...col.paginationProps} />}
    />
  );
};

// ── InvestigationView ─────────────────────────────────────────────────────────

interface InvViewProps {
  inv: InvestigationBody;
  decidable: boolean;
}

const InvestigationView: React.FC<InvViewProps> = ({ inv, decidable }) => {
  const s = inv.status;
  const inFlight = s === "queued" || s === "running";

  return (
    <SpaceBetween size="l">
      <Container
        header={<Header variant="h2">Investigation</Header>}
        data-testid="wb-investigation-header"
      >
        <SpaceBetween size="s">
          <Box>
            <Box variant="awsui-key-label">Status</Box>
            <Box data-testid="wb-status">{s ?? "—"}</Box>
          </Box>
          {inFlight && (
            <Box data-testid="wb-in-flight">
              <Spinner /> Investigating since {formatDate(inv.requestedAt)}
            </Box>
          )}
          {s === "failed" && inv.failureReason != null && (
            <Alert type="error" data-testid="wb-failure-reason">
              {inv.failureReason}
            </Alert>
          )}
        </SpaceBetween>
      </Container>

      {s === "completed" && (
        <ResultView inv={inv} decidable={decidable} />
      )}
    </SpaceBetween>
  );
};

// ── DiagnosisWorkbenchView ────────────────────────────────────────────────────

const POLL_INTERVAL_MS = 15_000;

type FetchStatus = "loading" | "error" | "unavailable" | "ok";

const DiagnosisWorkbenchView: React.FC = () => {
  const { investigationId } = useParams<{ investigationId?: string }>();
  const decidable = canDecide(getSession());

  const [fetchStatus, setFetchStatus] = useState<FetchStatus>("loading");
  const [inv, setInv] = useState<InvestigationBody | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const timerRef = useRef<ReturnType<typeof setTimeout> | null>(null);

  useEffect(() => {
    if (!investigationId) return;
    let cancelled = false;

    const load = async (): Promise<void> => {
      const res = await getInvestigation(investigationId);
      if (cancelled) return;
      if (res.kind === "not_configured" || res.kind === "unavailable") {
        setFetchStatus("unavailable"); return;
      }
      if (res.kind === "error") {
        setErrorMsg(res.message); setFetchStatus("error"); return;
      }
      setInv(res.body);
      setFetchStatus("ok");
      const s = res.body.status;
      if (s === "queued" || s === "running") {
        timerRef.current = setTimeout(() => { void load(); }, POLL_INTERVAL_MS);
      }
    };

    void load();
    return () => {
      cancelled = true;
      if (timerRef.current) clearTimeout(timerRef.current);
    };
  }, [investigationId]);

  return (
    <SpaceBetween size="l">
      {/* settle marker */}
      <span
        data-settle-marker={SETTLE_MARKER}
        data-testid="wb-settle-marker"
        style={{ display: "none" }}
        aria-hidden="true"
      >
        {SETTLE_MARKER}
      </span>

      {/* Landing — no investigationId */}
      {!investigationId && (
        <Container
          header={<Header variant="h2">Diagnosis Workbench</Header>}
          data-testid="wb-landing"
        >
          <SpaceBetween size="s">
            <Box variant="p">
              Open a fault pattern and press <strong>Investigate</strong> to start one.
            </Box>
            <Link href="/diagnostics/fault-patterns" data-testid="wb-landing-link">
              Go to Fault Patterns
            </Link>
          </SpaceBetween>
        </Container>
      )}

      {/* Loading */}
      {investigationId && fetchStatus === "loading" && (
        <Box data-testid="wb-loading"><Spinner /> Loading investigation…</Box>
      )}

      {/* Unavailable */}
      {investigationId && fetchStatus === "unavailable" && (
        <Alert type="info" data-testid="wb-unavailable">
          Investigation is unavailable right now.
        </Alert>
      )}

      {/* Error */}
      {investigationId && fetchStatus === "error" && (
        <Alert type="error" data-testid="wb-error">
          {errorMsg ?? "Could not load investigation."}
        </Alert>
      )}

      {/* OK */}
      {investigationId && fetchStatus === "ok" && inv && (
        <InvestigationView inv={inv} decidable={decidable} />
      )}
    </SpaceBetween>
  );
};

export default DiagnosisWorkbenchView;
