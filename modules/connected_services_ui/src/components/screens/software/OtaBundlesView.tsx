// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * OtaBundlesView — OTA bundle versions and their release path (SDV OTA v1a T7.2, D19).
 *
 * Data: otaClient.listBundles(). One row per bundle version; single selection opens a
 * detail container with install order, rollback policy, SiL evidence and the promotion
 * request/approval, plus the actions the signed-in user may offer:
 *   - Publish to DEV (from DRAFT) / QA (from DRAFT or DEV): sw-release-manager, `-rc` versions only
 *   - Request PROD promotion (from QA): sw-release-manager
 *   - Approve PROD promotion (PROD_REQUESTED): either OTA group and NOT the requester (two-person rule)
 * The API enforces all of this; the UI only offers buttons and shows the API's refusal text.
 *
 * SiL counts only results recorded against this row's rc manifest digest: evidence for
 * another manifest says nothing about this one.
 */

import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import SpaceBetween from "@cloudscape-design/components/space-between";
import StatusIndicator, { type StatusIndicatorProps } from "@cloudscape-design/components/status-indicator";
import Table, { type TableProps } from "@cloudscape-design/components/table";
import React, { useCallback, useEffect, useMemo, useState } from "react";

import {
  canApproveOtaRequest,
  canManageReleases,
  canReadOta,
  getSession,
  isOtaAdmin,
  OTA_CAMPAIGN_OPERATOR_GROUP,
  selfApprovalLabel,
  SW_RELEASE_MANAGER_GROUP,
} from "../../../auth";
import {
  approvePromotion,
  describeOtaError,
  listBundles,
  publishBundle,
  requestPromotion,
  type BundleItem,
  type SilResult,
} from "../../../api/otaClient";
import { isoOrDash, ShortDigest, textOrDash } from "./OtaCatalogView";

const SETTLE_MARKER = "cs-settle-ota-bundles-table";

type LoadState =
  | { kind: "no-group" }
  | { kind: "loading" }
  | { kind: "unavailable" }
  | { kind: "error"; message: string }
  | { kind: "ok"; items: readonly BundleItem[]; truncated: boolean };

type Flash = { type: "success" | "error"; text: string } | null;

export const TWO_PERSON_SELF_TEXT = "You requested this promotion; another person must approve it.";

const rowKey = (r: BundleItem) => `${r.bundleId}@${r.version}`;

/** SiL results recorded against this row's rc manifest only. */
export function silResultsForRow(row: BundleItem): SilResult[] {
  if (!row.rcManifestSha256) return [];
  return (row.silResults ?? []).filter((r) => r.manifestSha256 === row.rcManifestSha256);
}

export function silSummary(row: BundleItem): string {
  const results = silResultsForRow(row);
  if (results.length === 0) return "Not run";
  const passed = results.filter((r) => r.passed).length;
  return `${passed} passed / ${results.length - passed} failed`;
}

function targetsText(row: BundleItem): string {
  const t = row.targets ?? [];
  if (t.length === 0) return "—";
  return t.map((x) => `${x.targetId} ${x.fromVersion ?? "—"}→${x.toVersion ?? "—"}`).join(", ");
}

const STATUS_TYPE: Record<string, StatusIndicatorProps.Type> = {
  DRAFT: "stopped",
  DEV: "in-progress",
  QA: "in-progress",
  PROD_REQUESTED: "pending",
  PROD: "success",
};

// wrapText={false}: a narrow Status column broke PROD_REQUESTED mid-word (p409 shots, p426).
function statusCell(status: string) {
  return (
    <StatusIndicator type={STATUS_TYPE[status] ?? "info"} wrapText={false}>
      {textOrDash(status)}
    </StatusIndicator>
  );
}

function promotionText(row: BundleItem): string {
  const req = row.promotionRequest?.sub ? `requested by ${row.promotionRequest.sub}` : null;
  const app = row.promotionApproval?.sub
    ? `approved by ${row.promotionApproval.sub}${row.promotionApproval.selfApproved === true ? " (the requester, platform admin)" : ""}`
    : null;
  return [req, app].filter(Boolean).join("; ") || "—";
}

const COLUMNS: TableProps.ColumnDefinition<BundleItem>[] = [
  { id: "bundleId", header: "Bundle", cell: (r) => r.bundleId },
  { id: "version", header: "Version", cell: (r) => r.version },
  { id: "status", header: "Status", cell: (r) => statusCell(r.status) },
  { id: "channel", header: "Channel", cell: (r) => textOrDash(r.channel) },
  { id: "targets", header: "Targets", cell: (r) => targetsText(r) },
  { id: "sil", header: "SiL", cell: (r) => <span data-testid="ota-bundles-sil">{silSummary(r)}</span> },
  { id: "rc", header: "rc manifest", cell: (r) => <ShortDigest value={r.rcManifestSha256} /> },
  { id: "prod", header: "PROD manifest", cell: (r) => <ShortDigest value={r.prodManifestSha256} /> },
  { id: "promotion", header: "Promotion", cell: (r) => promotionText(r) },
];

export default function OtaBundlesView() {
  const session = useMemo(() => getSession(), []);
  const [state, setState] = useState<LoadState>({ kind: "loading" });
  const [selectedKey, setSelectedKey] = useState<string | null>(null);
  const [busy, setBusy] = useState(false);
  const [flash, setFlash] = useState<Flash>(null);

  const load = useCallback(async () => {
    if (!canReadOta(session)) {
      setState({ kind: "no-group" });
      return;
    }
    setState((s) => (s.kind === "ok" ? s : { kind: "loading" }));
    try {
      const resp = await listBundles();
      if (resp === null) setState({ kind: "unavailable" });
      else setState({ kind: "ok", items: resp.items ?? [], truncated: !!resp.truncated });
    } catch (err) {
      setState({ kind: "error", message: describeOtaError(err) });
    }
  }, [session]);

  useEffect(() => {
    void load();
  }, [load]);

  const items = state.kind === "ok" ? state.items : [];
  const selected = items.find((r) => rowKey(r) === selectedKey) ?? null;

  const runAction = useCallback(
    async (label: string, fn: () => Promise<unknown>) => {
      setBusy(true);
      setFlash(null);
      try {
        const result = await fn();
        if (result === null) {
          setFlash({ type: "error", text: "OTA API not configured" });
        } else {
          setFlash({ type: "success", text: `${label}: done.` });
          await load();
        }
      } catch (err) {
        setFlash({ type: "error", text: describeOtaError(err) });
      } finally {
        setBusy(false);
      }
    },
    [load],
  );

  let counter: string | undefined;
  if (state.kind === "ok") counter = state.truncated ? `(≥${items.length})` : `(${items.length})`;

  let empty: React.ReactNode;
  switch (state.kind) {
    case "no-group":
      empty = (
        <Alert type="info" data-testid="ota-bundles-no-ota-group">
          Bundles need membership in the {SW_RELEASE_MANAGER_GROUP} or {OTA_CAMPAIGN_OPERATOR_GROUP} group.
        </Alert>
      );
      break;
    case "unavailable":
      empty = (
        <Alert type="info" data-testid="ota-bundles-unavailable">
          OTA API not configured
        </Alert>
      );
      break;
    case "error":
      empty = (
        <Alert
          type="error"
          data-testid="ota-bundles-error"
          action={
            <Button data-testid="ota-bundles-retry" onClick={() => void load()}>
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
        <Box textAlign="center" color="inherit" data-testid="ota-bundles-empty">
          No bundle versions
        </Box>
      );
  }

  return (
    <SpaceBetween size="l">
      <span
        data-settle-marker={SETTLE_MARKER}
        data-testid="ota-bundles-settle-marker"
        style={{ display: "none" }}
        aria-hidden="true"
      >
        {SETTLE_MARKER}
      </span>

      <Table
        data-testid="ota-bundles-table"
        wrapLines
        columnDefinitions={COLUMNS}
        items={items}
        trackBy={rowKey}
        selectionType="single"
        selectedItems={selected ? [selected] : []}
        onSelectionChange={({ detail }) => {
          const next = detail.selectedItems[0];
          setSelectedKey(next ? rowKey(next) : null);
          setFlash(null);
        }}
        loading={state.kind === "loading"}
        loadingText="Loading bundles"
        empty={empty}
        header={
          <Header variant="h2" counter={counter} description="Bundle versions and their release channel.">
            Bundles
          </Header>
        }
      />

      {state.kind === "ok" && state.truncated && (
        <Alert type="info" data-testid="ota-bundles-truncated">
          Showing the first {items.length} rows
        </Alert>
      )}

      {selected && (
        <BundleDetail
          row={selected}
          session={session}
          busy={busy}
          flash={flash}
          onPublish={(channel) =>
            void runAction(`Publish to ${channel}`, () => publishBundle(selected.bundleId, selected.version, channel))
          }
          onRequest={() =>
            void runAction("Request PROD promotion", () => requestPromotion(selected.bundleId, selected.version))
          }
          onApprove={() =>
            void runAction("Approve PROD promotion", () => approvePromotion(selected.bundleId, selected.version))
          }
        />
      )}
    </SpaceBetween>
  );
}

interface DetailProps {
  row: BundleItem;
  session: ReturnType<typeof getSession>;
  busy: boolean;
  flash: Flash;
  onPublish: (channel: "DEV" | "QA") => void;
  onRequest: () => void;
  onApprove: () => void;
}

function BundleDetail({ row, session, busy, flash, onPublish, onRequest, onApprove }: DetailProps) {
  const manager = canManageReleases(session);
  const isRc = row.version.endsWith("-rc");
  const canDev = isRc && row.status === "DRAFT";
  const canQa = isRc && (row.status === "DRAFT" || row.status === "DEV");
  const prodRequested = row.status === "PROD_REQUESTED";
  const atQa = row.status === "QA";
  // D34: a platform admin may approve their own request, so only a non-admin requester is told to wait.
  const isRequester =
    prodRequested && !!session?.sub && !!row.promotionRequest?.sub && session.sub === row.promotionRequest.sub &&
    !isOtaAdmin(session);
  const showApprove = prodRequested && !isRequester && canApproveOtaRequest(session, row.promotionRequest);

  const actions = (
    <SpaceBetween size="xs" direction="horizontal">
      {manager && (
        <Button data-testid="ota-bundles-publish-dev" disabled={!canDev || busy} onClick={() => onPublish("DEV")}>
          Publish to DEV
        </Button>
      )}
      {manager && (
        <Button data-testid="ota-bundles-publish-qa" disabled={!canQa || busy} onClick={() => onPublish("QA")}>
          Publish to QA
        </Button>
      )}
      {manager && atQa && (
        <Button data-testid="ota-bundles-request-promotion" disabled={busy} onClick={onRequest}>
          Request PROD promotion
        </Button>
      )}
      {showApprove && (
        <Button data-testid="ota-bundles-approve-promotion" variant="primary" disabled={busy} onClick={onApprove}>
          Approve PROD promotion
        </Button>
      )}
    </SpaceBetween>
  );

  const evidence = silResultsForRow(row);

  return (
    <Container
      data-testid="ota-bundles-detail"
      header={
        <Header variant="h2" actions={actions}>
          {row.bundleId} {row.version}
        </Header>
      }
    >
      <SpaceBetween size="l">
        {isRequester && (
          <Box data-testid="ota-bundles-self-requested">{TWO_PERSON_SELF_TEXT}</Box>
        )}
        {flash && (
          <Alert type={flash.type} data-testid="ota-bundles-flash">
            {flash.text}
          </Alert>
        )}
        <KeyValuePairs
          columns={3}
          items={[
            {
              label: "Install order",
              value: row.installOrder && row.installOrder.length > 0 ? row.installOrder.join(" → ") : "—",
            },
            { label: "Rollback policy", value: textOrDash(row.rollbackPolicy) },
            {
              label: "Promotion request",
              value: row.promotionRequest?.sub
                ? `${row.promotionRequest.sub} at ${isoOrDash(row.promotionRequest.requestedAtMs)}`
                : "—",
            },
            {
              label: "Promotion approval",
              value: row.promotionApproval?.sub
                ? [`${row.promotionApproval.sub} at ${isoOrDash(row.promotionApproval.approvedAtMs)}`,
                  selfApprovalLabel(row.promotionApproval)].filter(Boolean).join(". ")
                : "—",
            },
            { label: "rc manifest", value: <ShortDigest value={row.rcManifestSha256} /> },
            { label: "PROD manifest", value: <ShortDigest value={row.prodManifestSha256} /> },
          ]}
        />
        <Box variant="h3">SiL evidence for this rc manifest</Box>
        {evidence.length === 0 ? (
          <Box data-testid="ota-bundles-evidence-empty">Not run</Box>
        ) : (
          <ul data-testid="ota-bundles-evidence">
            {evidence.map((e, i) => (
              <li key={`${e.suite}-${e.suiteCommit}-${i}`}>
                {e.suite} @ {e.suiteCommit}: {e.passed ? "passed" : "failed"}, {isoOrDash(e.recordedAtMs)}
                {", evidence "}
                {textOrDash(e.evidenceKey)}
              </li>
            ))}
          </ul>
        )}
      </SpaceBetween>
    </Container>
  );
}
