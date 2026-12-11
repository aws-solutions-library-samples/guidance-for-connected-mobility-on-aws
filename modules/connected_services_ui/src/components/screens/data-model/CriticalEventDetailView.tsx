// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * CriticalEventDetailView — read-only detail page for one critical-event rule.
 *
 * Spec: `.kiro/specs/2026-12-08-critical-events-engine/spec.md` D11, S3
 *
 * Shows:
 *   - Rule text with signal IDs resolved to catalog names (from inputs[].signal_name)
 *   - Inputs with units
 *   - Clear rule (hold time, resolved signal names)
 *   - Spoken instruction sentence from src/data/p0FirstSentences.json (spec S3),
 *     labelled with the AVX commit it was copied from
 *   - Per-car coverage panel (formInUse, form states, observed reasons)
 *
 * Read-only: no write buttons anywhere.
 */

import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import ColumnLayout from "@cloudscape-design/components/column-layout";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import Table from "@cloudscape-design/components/table";
import React, { useEffect, useMemo, useState } from "react";
import { useParams } from "react-router-dom";

import {
  fetchCriticalEventRules,
  fetchCriticalEventsCoverage,
  type CriticalEventCoverageItem,
  type CriticalEventInput,
  type CriticalEventRule,
  type CriticalEventRulesResponse,
  type CriticalEventsCoverageResponse,
} from "../../../api/dataModelClient";

import P0_FIRST_SENTENCES from "../../../data/p0FirstSentences.json";
import { AVX_COMMIT } from "../../../data/p0FirstSentencesAvxCommit";

type LoadStatus = "loading" | "error" | "ready";

// ── Signal-name resolution ────────────────────────────────────────────────────

/**
 * Build a map of signalId (number) → signal_name from a flat inputs array.
 * Works for both top-level `inputs[]` and per-form `inputs[]`.
 */
function buildSignalNameMap(
  inputs: ReadonlyArray<CriticalEventInput>,
): Map<number, string> {
  const m = new Map<number, string>();
  for (const inp of inputs) {
    m.set(inp.signal_id, inp.signal_name);
  }
  return m;
}

/**
 * Collect all inputs from a rule — top-level or per-form.
 * Deduplicates by signal_id (first occurrence wins).
 */
function allInputs(rule: CriticalEventRule): ReadonlyArray<CriticalEventInput> {
  const seen = new Set<number>();
  const out: CriticalEventInput[] = [];

  const addInputs = (inputs: ReadonlyArray<CriticalEventInput> | undefined) => {
    if (!inputs) return;
    for (const inp of inputs) {
      if (!seen.has(inp.signal_id)) {
        seen.add(inp.signal_id);
        out.push(inp);
      }
    }
  };

  if (rule.forms && rule.forms.length > 0) {
    for (const form of rule.forms) {
      addInputs(form.inputs);
    }
  } else {
    addInputs(rule.inputs);
  }
  return out;
}

/**
 * Replace every `signal(<id>)` token in a condition string with the catalog name.
 * Leaves tokens without a known name untouched.
 */
function resolveSignalIds(text: string, nameMap: Map<number, string>): string {
  return text.replace(/signal\((\d+)\)/g, (_match, idStr: string) => {
    const name = nameMap.get(Number(idStr));
    // FW2: empty string means unresolved (route sends "" for unknown ids) — keep the token.
    return name !== undefined && name !== "" ? name : `signal(${idStr})`;
  });
}

/** Format hold_ms as "N s" (integer seconds). */
function formatHoldMs(ms: number): string {
  return `${String(Math.round(ms / 1000))} s`;
}

// ── Rule text panel ───────────────────────────────────────────────────────────

function RuleTextPanel({
  rule,
  nameMap,
}: {
  readonly rule: CriticalEventRule;
  readonly nameMap: Map<number, string>;
}): React.JSX.Element {
  const renderConditionLines = (
    condition: string | undefined,
    anyOf: ReadonlyArray<{ label: string; condition: string }> | undefined,
    label?: string,
  ): React.JSX.Element => {
    if (anyOf && anyOf.length > 0) {
      return (
        <Box>
          {label !== undefined && <Box variant="strong">{label}</Box>}
          {anyOf.map((term) => (
            <Box key={term.label} padding={{ left: "s" }}>
              <Box variant="code" display="inline">[{term.label}]</Box>{" "}
              {resolveSignalIds(term.condition, nameMap)}
            </Box>
          ))}
        </Box>
      );
    }
    if (condition) {
      return (
        <Box>
          {label !== undefined && <Box variant="strong">{label}</Box>}
          <Box padding={{ left: "s" }}>{resolveSignalIds(condition, nameMap)}</Box>
        </Box>
      );
    }
    return <Box>—</Box>;
  };

  if (rule.forms && rule.forms.length > 0) {
    return (
      <SpaceBetween size="s">
        {rule.forms.map((form) => (
          <Box key={form.name}>
            <Box variant="strong">Form: {form.name}</Box>
            {renderConditionLines(form.condition, form.any_of)}
          </Box>
        ))}
      </SpaceBetween>
    );
  }

  return renderConditionLines(rule.condition, rule.any_of);
}

// ── Clear rule panel ──────────────────────────────────────────────────────────

function ClearRulePanel({
  rule,
  nameMap,
}: {
  readonly rule: CriticalEventRule;
  readonly nameMap: Map<number, string>;
}): React.JSX.Element {
  // Collect all clear rules from forms or top-level
  const clears: Array<{ label?: string; condition: string; hold_ms: number }> = [];

  if (rule.forms && rule.forms.length > 0) {
    for (const form of rule.forms) {
      if (form.clear) {
        clears.push({ label: form.name, condition: form.clear.condition, hold_ms: form.clear.hold_ms });
      }
    }
  } else if (rule.clear) {
    clears.push({ condition: rule.clear.condition, hold_ms: rule.clear.hold_ms });
  }

  if (clears.length === 0) return <Box>—</Box>;

  return (
    <SpaceBetween size="s">
      {clears.map((c, i) => (
        <Box key={i}>
          {c.label !== undefined && <Box variant="strong">Form: {c.label}</Box>}
          <Box>{resolveSignalIds(c.condition, nameMap)}</Box>
          <Box>Hold: {formatHoldMs(c.hold_ms)}</Box>
        </Box>
      ))}
    </SpaceBetween>
  );
}

// ── Inputs panel ──────────────────────────────────────────────────────────────

function InputsPanel({
  inputs,
}: {
  readonly inputs: ReadonlyArray<CriticalEventInput>;
}): React.JSX.Element {
  return (
    <Table
      columnDefinitions={[
        {
          id: "signal_name",
          header: "Signal",
          cell: (inp: CriticalEventInput) => inp.signal_name,
        },
        {
          id: "signal_id",
          header: "ID",
          cell: (inp: CriticalEventInput) => inp.signal_id,
        },
        {
          id: "unit",
          header: "Unit",
          cell: (inp: CriticalEventInput) => inp.unit || "—",
        },
        {
          id: "valid_range",
          header: "Valid range",
          cell: (inp: CriticalEventInput) =>
            `[${String(inp.valid_min)}, ${String(inp.valid_max)}] ${inp.unit}`,
        },
        {
          id: "max_interval_ms",
          header: "Max interval",
          cell: (inp: CriticalEventInput) => `${String(inp.max_interval_ms)} ms`,
        },
      ]}
      items={inputs as CriticalEventInput[]}
      empty={<Box textAlign="center">No inputs declared.</Box>}
    />
  );
}

// ── Coverage panel ────────────────────────────────────────────────────────────

function CoveragePanel({
  coverage,
  truncated,
}: {
  readonly coverage: ReadonlyArray<CriticalEventCoverageItem>;
  readonly truncated?: boolean;
}): React.JSX.Element {
  return (
    <Container
      header={
        <Header variant="h2" counter={`(${String(coverage.length)})`}>
          Per-car coverage
        </Header>
      }
      data-testid="critical-event-coverage"
    >
      <SpaceBetween size="s">
        {truncated === true && (
          <Alert type="info">
            Coverage is incomplete: the list stopped after the first 10 pages.
          </Alert>
        )}
        {coverage.map((item) => {
          const formStates = Object.entries(item.forms);
          return (
            <Box
              key={item.vehicleId}
              data-testid={`critical-event-coverage-row-${item.vehicleId}`}
            >
              <ColumnLayout columns={2} borders="vertical">
                <Box>
                  <Box variant="strong">{item.vehicleId}</Box>
                  <Box>
                    Form in use:{" "}
                    <Box variant="code" display="inline">
                      {item.formInUse ?? "—"}
                    </Box>
                  </Box>
                </Box>
                <SpaceBetween size="xxs">
                  {formStates.map(([formName, formCov]) => (
                    <Box key={formName}>
                      <Box variant="code" display="inline">{formName}</Box>
                      {": "}
                      <Box variant="code" display="inline">{formCov.state}</Box>
                      {formCov.reason !== null && formCov.reason !== undefined && (
                        <Box color="text-status-warning" display="inline">
                          {" "}— {formCov.reason}
                        </Box>
                      )}
                    </Box>
                  ))}
                </SpaceBetween>
              </ColumnLayout>
            </Box>
          );
        })}
        {coverage.length === 0 && (
          <Box textAlign="center" color="text-status-inactive">
            No coverage data available.
          </Box>
        )}
      </SpaceBetween>
    </Container>
  );
}

// ── Main view ─────────────────────────────────────────────────────────────────

const CriticalEventDetailView: React.FC = () => {
  const { eventId } = useParams<{ eventId: string }>();
  const decodedEventId = eventId ? decodeURIComponent(eventId) : "";

  const [status, setStatus] = useState<LoadStatus>("loading");
  const [errorMsg, setErrorMsg] = useState<string | null>(null);
  const [rules, setRules] = useState<ReadonlyArray<CriticalEventRule>>([]);
  const [coverage, setCoverage] = useState<ReadonlyArray<CriticalEventCoverageItem>>([]);
  const [coverageTruncated, setCoverageTruncated] = useState(false);

  useEffect(() => {
    let cancelled = false;
    setStatus("loading");
    setErrorMsg(null);

    const rulesPromise = fetchCriticalEventRules().then(
      (r: CriticalEventRulesResponse | null) => r?.rules ?? [],
    );
    const coveragePromise = fetchCriticalEventsCoverage().then(
      (r: CriticalEventsCoverageResponse | null) => r ?? { coverage: [], count: 0 },
    );

    Promise.all([rulesPromise, coveragePromise])
      .then(([allRules, covResp]) => {
        if (cancelled) return;
        setRules(allRules);
        setCoverage(covResp.coverage);
        setCoverageTruncated(covResp.truncated === true);
        setStatus("ready");
      })
      .catch((err: unknown) => {
        if (cancelled) return;
        setErrorMsg(err instanceof Error ? err.message : String(err));
        setStatus("error");
      });

    return () => {
      cancelled = true;
    };
  }, [decodedEventId]);

  const rule = useMemo(
    () => rules.find((r) => r.event_id === decodedEventId) ?? null,
    [rules, decodedEventId],
  );

  const nameMap = useMemo(
    () => (rule !== null ? buildSignalNameMap(allInputs(rule)) : new Map<number, string>()),
    [rule],
  );

  // Coverage rows for this specific event
  const eventCoverage = useMemo(
    () => coverage.filter((c) => c.eventId === decodedEventId),
    [coverage, decodedEventId],
  );

  // Instruction sentence from p0FirstSentences.json
  const instructionSentence = useMemo(() => {
    if (!rule) return null;
    const sentences = P0_FIRST_SENTENCES as Record<string, string>;
    return sentences[rule.template_name] ?? null;
  }, [rule]);

  if (status === "loading") {
    return (
      <Box data-testid="critical-event-detail-loading" padding="l" textAlign="center">
        <Spinner size="large" />
      </Box>
    );
  }

  if (status === "error") {
    return (
      <Box data-testid="critical-event-detail-error" padding="l">
        <Alert type="error" header="Failed to load critical-event details">
          {errorMsg}
        </Alert>
      </Box>
    );
  }

  if (rule === null) {
    return (
      <Box data-testid="critical-event-detail-not-found" padding="l">
        <Alert type="warning" header="Event not found">
          No rule found for event ID: {decodedEventId}
        </Alert>
      </Box>
    );
  }

  const inputs = allInputs(rule);

  return (
    <SpaceBetween size="l" data-testid="critical-event-detail-ready">
      <Header variant="h1">
        {rule.event_id}
      </Header>

      {/* Rule text */}
      <Container
        header={<Header variant="h2">Rule condition</Header>}
        data-testid="critical-event-rule-text"
      >
        <RuleTextPanel rule={rule} nameMap={nameMap} />
      </Container>

      {/* Inputs */}
      <Container
        header={<Header variant="h2">Inputs</Header>}
        data-testid="critical-event-inputs"
      >
        <InputsPanel inputs={inputs} />
      </Container>

      {/* Clear rule */}
      <Container
        header={<Header variant="h2">Clear rule</Header>}
        data-testid="critical-event-clear-rule"
      >
        <ClearRulePanel rule={rule} nameMap={nameMap} />
      </Container>

      {/* Instruction sentence (spec S3) */}
      <Container
        header={
          <Header
            variant="h2"
            description={`instruction text from AVX ${AVX_COMMIT}`}
          >
            Spoken instruction
          </Header>
        }
        data-testid="critical-event-instruction"
      >
        {instructionSentence !== null ? (
          <Box>
            <Box variant="code">{rule.template_name}</Box>
            <Box>{instructionSentence.charAt(0).toUpperCase() + instructionSentence.slice(1)}</Box>
          </Box>
        ) : (
          <Alert type="warning">
            Template{" "}
            <Box variant="code" display="inline">
              {rule.template_name}
            </Box>{" "}
            not found in p0FirstSentences.json (AVX {AVX_COMMIT}).
          </Alert>
        )}
      </Container>

      {/* Per-car coverage */}
      <CoveragePanel coverage={eventCoverage} truncated={coverageTruncated} />
    </SpaceBetween>
  );
};

export default CriticalEventDetailView;
