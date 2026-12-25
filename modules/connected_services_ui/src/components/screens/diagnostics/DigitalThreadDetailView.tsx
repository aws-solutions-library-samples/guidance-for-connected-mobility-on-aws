// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * DigitalThreadDetailView — digital thread detail (stage D task 8.3e).
 *
 * Route: /diagnostics/digital-thread/:threadId
 * Data: populationClient.getThreadDetail(threadId)
 * Four states: loading · unavailable · error · ok
 *
 * OK layout:
 *   1. Anomaly: codeFamily, cause dimension/value, rateRatio, pValue, detectionMethod
 *   2. Evidence: evidenceRefs (as names), diagnosisSource
 *   3. Decision: decisionOutcome, notes, and who decided and when from the deciding version
 *      (`decision`; an issued version's own decidedAt is the approval time)
 *   3b. History: one row per version (step, role, time, campaign), e.g. "1 · Decision recorded ·
 *      Software update · Draft" then "2 · Campaign approved · Software update · Approved"
 *   4. Affected VINs: count, integrity check (sha256 shortened; full value on hover),
 *      "Stored in the data lake" (the S3 key itself is not shown)
 *   5. Links: pattern (named by code family and cause), software campaign, recall
 *   6. Issue button (canDecide + campaignStatus === "draft")
 *
 * No internal ids or keys on screen (issue 2026-11-12-cs-digital-thread-ids-and-keys): the
 * pattern id stays in the link's href only, and the investigation finding id isn't shown.
 */

import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import Link from "@cloudscape-design/components/link";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import Table from "@cloudscape-design/components/table";
import React, { useEffect, useState } from "react";
import { useParams } from "react-router-dom";

import { getThreadDetail, issueDraft, type ThreadDetail, type ThreadStep } from "../../../api/populationClient";
import { canDecide, getSession } from "../../../auth";
import {
  campaignText,
  decidedByLabel,
  decisionOutcomeLabel,
  detectionMethodLabel,
  diagnosisSourceLabel,
  evidenceRefsText,
  formatCohort,
  formatRatio,
  issueRefusalText,
  patternName,
  threadStepLabel,
} from "../../commons/qualityFormat";

// ── Helpers ───────────────────────────────────────────────────────────────────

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

/** A step's time: "Nov 12, 2026, 14:13 UTC" (a decision and its approval are often on one day). */
function formatDateTime(iso: string | null): string {
  if (!iso) return "—";
  const d = new Date(iso);
  if (isNaN(d.getTime())) return iso;
  const time = d.toLocaleTimeString("en-US", {
    hour: "2-digit",
    minute: "2-digit",
    hourCycle: "h23",
    timeZone: "UTC",
  });
  return `${formatDate(iso)}, ${time} UTC`;
}

/**
 * Who decided and when. A decided version is its own decision. An issued version's own
 * `decidedAt` / `decidedByKind` are the approval's, so its decision comes from `detail.decision`
 * (the deciding version, found by the Fleet Intelligence route).
 */
function decisionOf(detail: ThreadDetail): { decidedAt: string | null; decidedByKind: string | null } | null {
  if (detail.status === "decided") return { decidedAt: detail.decidedAt, decidedByKind: detail.decidedByKind };
  return detail.decision ?? null;
}

/** Characters of the affected-VIN list's SHA-256 shown; the full value is the hover title. */
const INTEGRITY_CHARS = 6;

function integrityCheck(sha256: string | null): React.ReactNode {
  if (!sha256) return "—";
  return (
    <span title={sha256} data-testid="dt-detail-integrity">
      {sha256.slice(0, INTEGRITY_CHARS)}…
    </span>
  );
}

// ── IssueSection ──────────────────────────────────────────────────────────────

interface IssueSectionProps {
  detail: ThreadDetail;
  decidable: boolean;
}

const IssueSection: React.FC<IssueSectionProps> = ({ detail, decidable }) => {
  const [busy, setBusy] = useState(false);
  const [flash, setFlash] = useState<{ type: "success" | "error"; text: string } | null>(null);

  const handleIssue = async (): Promise<void> => {
    if (!detail.threadId) return;
    setBusy(true);
    setFlash(null);
    const result = await issueDraft(detail.threadId);
    setBusy(false);
    if (result.kind === "ok") {
      setFlash({ type: "success", text: "Draft issued successfully." });
    } else if (result.kind === "error") {
      // A two-person-rule 409 code gets words; any other error shows the server sentence as sent.
      setFlash({ type: "error", text: issueRefusalText(result.status, result.message) });
    } else {
      setFlash({ type: "error", text: "Could not issue draft." });
    }
  };

  if (!decidable || detail.campaignStatus !== "draft") return null;

  return (
    <Container header={<Header>Issue Draft</Header>}>
      <SpaceBetween size="m">
        {flash && (
          <Alert
            type={flash.type}
            data-testid="dt-detail-issue-flash"
          >
            {flash.text}
          </Alert>
        )}
        <Button
          data-testid="dt-detail-issue-btn"
          variant="primary"
          onClick={() => { void handleIssue(); }}
          disabled={busy}
          loading={busy}
          formAction="none"
        >
          Issue
        </Button>
      </SpaceBetween>
    </Container>
  );
};

// ── Component ─────────────────────────────────────────────────────────────────

type FetchStatus = "loading" | "unavailable" | "error" | "ok";

const DigitalThreadDetailView: React.FC = () => {
  const { threadId } = useParams<{ threadId: string }>();
  const [detail, setDetail] = useState<ThreadDetail | null>(null);
  const [fetchStatus, setFetchStatus] = useState<FetchStatus>("loading");
  const [error, setError] = useState<string | null>(null);

  const session = getSession();
  const decidable = canDecide(session);

  useEffect(() => {
    if (!threadId) {
      setFetchStatus("error");
      setError("No thread ID provided.");
      return;
    }
    let cancelled = false;
    void (async () => {
      const result = await getThreadDetail(threadId);
      if (cancelled) return;
      if (result.kind === "not_configured") {
        setFetchStatus("unavailable");
      } else if (result.kind === "unavailable") {
        setFetchStatus("unavailable");
      } else if (result.kind === "error") {
        setError(result.message);
        setFetchStatus("error");
      } else {
        setDetail(result.body);
        setFetchStatus("ok");
      }
    })();
    return () => { cancelled = true; };
  }, [threadId]);

  if (fetchStatus === "loading") {
    return (
      <Box data-testid="dt-detail-loading">
        <Spinner /> Loading digital thread…
      </Box>
    );
  }

  if (fetchStatus === "unavailable") {
    return (
      <Alert type="info" data-testid="dt-detail-unavailable">
        Digital Thread is unavailable right now.
      </Alert>
    );
  }

  if (fetchStatus === "error" || !detail) {
    return (
      <Alert type="error" data-testid="dt-detail-error">
        {error ?? "Could not load digital thread."}
      </Alert>
    );
  }

  // ── OK ───────────────────────────────────────────────────────────────────

  const causeDisplay = formatCohort(detail.causeDimension, detail.causeValue);
  const decision = decisionOf(detail);
  const history = detail.history ?? [];

  return (
    <SpaceBetween size="l" data-testid="dt-detail-content">
      {/* 1. Anomaly */}
      <Container header={<Header>Anomaly</Header>} data-testid="dt-detail-anomaly">
        <KeyValuePairs
          columns={4}
          items={[
            { label: "Code family", value: detail.codeFamily ?? "—" },
            { label: "Cause", value: causeDisplay },
            { label: "Rate ratio", value: formatRatio(detail.rateRatio) },
            { label: "Detection method", value: detectionMethodLabel(detail.detectionMethod) },
          ]}
        />
      </Container>

      {/* 2. Evidence */}
      <Container header={<Header>Evidence</Header>} data-testid="dt-detail-evidence">
        <KeyValuePairs
          columns={2}
          items={[
            {
              label: "Diagnosis source",
              value: diagnosisSourceLabel(detail.diagnosisSource),
            },
            {
              label: "Evidence references",
              value: evidenceRefsText(detail.evidenceRefs),
            },
          ]}
        />
      </Container>

      {/* 3. Decision (the deciding version's time and role: issue 2026-11-12-cs-digital-thread-approval) */}
      <Container header={<Header>Decision</Header>} data-testid="dt-detail-decision">
        <KeyValuePairs
          columns={4}
          items={[
            { label: "Outcome", value: decisionOutcomeLabel(detail.decisionOutcome) },
            { label: "Decided by", value: decidedByLabel(decision?.decidedByKind) },
            { label: "Decided at", value: formatDate(decision?.decidedAt ?? null) },
            { label: "Notes", value: detail.notes ?? "—" },
          ]}
        />
      </Container>

      {/* 3b. History: one step per version, so an approval is its own step */}
      {history.length > 0 && (
        <Table
          data-testid="dt-detail-history"
          variant="container"
          header={<Header>History</Header>}
          items={[...history]}
          columnDefinitions={[
            { id: "version", header: "Version", cell: (s: ThreadStep) => s.version ?? "—" },
            { id: "step", header: "Step", cell: (s: ThreadStep) => threadStepLabel(s.status, s.campaignStatus) },
            { id: "by", header: "By", cell: (s: ThreadStep) => decidedByLabel(s.decidedByKind) },
            { id: "at", header: "When", cell: (s: ThreadStep) => formatDateTime(s.decidedAt) },
            {
              id: "campaign",
              header: "Campaign",
              cell: (s: ThreadStep) => campaignText(s.campaignType, s.campaignStatus),
            },
          ]}
        />
      )}

      {/* 4. Affected VINs */}
      <Container header={<Header>Affected VINs</Header>} data-testid="dt-detail-vins">
        <KeyValuePairs
          columns={3}
          items={[
            {
              label: "Count",
              value: detail.affectedVinsCount != null
                ? detail.affectedVinsCount.toLocaleString("en-US")
                : "—",
            },
            { label: "Integrity check", value: integrityCheck(detail.affectedVinsSha256) },
            { label: "Full list", value: detail.affectedVinsS3Key ? "Stored in the data lake" : "—" },
          ]}
        />
      </Container>

      {/* 5. Links */}
      <Container header={<Header>Links</Header>} data-testid="dt-detail-links">
        <KeyValuePairs
          columns={3}
          items={[
            {
              label: "Fault pattern",
              value: detail.patternId
                ? (
                    <Link
                      href={`/diagnostics/fault-patterns/${encodeURIComponent(detail.patternId)}`}
                      data-testid="dt-detail-pattern-link"
                    >
                      {patternName(detail.codeFamily, detail.causeDimension, detail.causeValue) ?? "View pattern"}
                    </Link>
                  )
                : "—",
            },
            {
              label: "Software campaign",
              value: detail.softwareCampaignId
                ? (
                    <Link
                      href={`/software/campaigns?campaignId=${encodeURIComponent(detail.softwareCampaignId)}`}
                      data-testid="dt-detail-campaign-link"
                    >
                      {detail.softwareCampaignId}
                    </Link>
                  )
                : "—",
            },
            {
              label: "Recall ID",
              value: detail.recallCampaignId
                ? <span data-testid="dt-detail-recall-id">{detail.recallCampaignId}</span>
                : "—",
            },
          ]}
        />
      </Container>

      {/* 6. Issue button (canDecide + campaignStatus === "draft") */}
      <IssueSection detail={detail} decidable={decidable} />
    </SpaceBetween>
  );
};

export default DigitalThreadDetailView;
