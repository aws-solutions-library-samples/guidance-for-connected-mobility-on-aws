// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * OtaCampaignsView — OTA Campaigns screen (SDV OTA v1a T7.3).
 *
 * Routes: `/software/ota-campaigns` (list) and `/software/ota-campaigns/:campaignId`
 * (list + detail below it).
 *
 * The OTA API enforces groups, state transitions and the two-person rule. This
 * screen only shows or hides buttons; any refusal comes back as an OtaApiError
 * and is shown next to the actions via `describeOtaError`.
 */

import Alert from "@cloudscape-design/components/alert";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import FormField from "@cloudscape-design/components/form-field";
import Header from "@cloudscape-design/components/header";
import Input from "@cloudscape-design/components/input";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import Link from "@cloudscape-design/components/link";
import Select from "@cloudscape-design/components/select";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Table from "@cloudscape-design/components/table";
import Toggle from "@cloudscape-design/components/toggle";
import React, { useCallback, useEffect, useMemo, useState } from "react";
import { useNavigate, useParams, useSearchParams } from "react-router-dom";

import {
  approveResume,
  approveStart,
  cancelCampaign,
  describeOtaError,
  getCampaign,
  haltCampaign,
  listCampaigns,
  requestResume,
  requestStart,
  resumeCampaign,
  type OtaCampaignDetail,
  type CampaignListItem,
  type HaltEntry,
  type OtaApprovalRecord,
  type OtaRequestRecord,
} from "../../../api/otaClient";
import {
  canApproveOtaRequest,
  canOperateCampaigns,
  canReadOta,
  getSession,
  isOtaAdmin,
  OTA_CAMPAIGN_OPERATOR_GROUP,
  selfApprovalLabel,
  SW_RELEASE_MANAGER_GROUP,
} from "../../../auth";
import OtaCampaignCreateForm from "./OtaCampaignCreateForm";

const SETTLE_MARKER = "cs-settle-ota-campaigns-table";
const PREFIX = "ota-campaigns";
const DASH = "—";
const REASON_RE = /^[\x20-\x7E]{1,256}$/;

type Load<T> =
  | { kind: "loading" }
  | { kind: "unavailable" }
  | { kind: "error"; message: string }
  | { kind: "ok"; data: T };

const iso = (ms: number | undefined | null) => (ms == null ? DASH : new Date(ms).toISOString());

function Digest({ value }: { value: string | undefined }) {
  if (!value) return <>{DASH}</>;
  return <span title={value}>{value.slice(0, 12)}</span>;
}

function softwareCampaignLink(id: string | undefined) {
  if (!id) return DASH;
  return (
    <Link href={`/software/campaigns?campaignId=${encodeURIComponent(id)}`}
      data-testid={`${PREFIX}-software-campaign-link`}>
      {id}
    </Link>
  );
}

function bundleText(c: { bundleId?: string; bundleVersion?: string }) {
  if (!c.bundleId) return DASH;
  return `${c.bundleId}@${c.bundleVersion ?? DASH}`;
}

function requestText(r: OtaRequestRecord | OtaApprovalRecord | null | undefined) {
  if (!r) return DASH;
  const at = "approvedAtMs" in r && r.approvedAtMs != null ? r.approvedAtMs : r.requestedAtMs;
  const self = "approvedAtMs" in r ? selfApprovalLabel(r) : null;   // D34
  return self ? `${r.sub} at ${iso(at)}. ${self}` : `${r.sub} at ${iso(at)}`;
}

function recordLines(rec: Record<string, unknown> | undefined) {
  if (!rec || Object.keys(rec).length === 0) return DASH;
  return (
    <SpaceBetween size="xxxs">
      {Object.entries(rec).map(([k, v]) => (
        <span key={k}>{`${k}: ${JSON.stringify(v)}`}</span>
      ))}
    </SpaceBetween>
  );
}

const LIST_COLUMNS = [
  {
    id: "campaignId",
    header: "Campaign id",
    cell: (c: CampaignListItem) => (
      <Link href={`/software/ota-campaigns/${encodeURIComponent(c.campaignId)}`}
        data-testid={`${PREFIX}-detail-link`}>
        {c.campaignId}
      </Link>
    ),
  },
  { id: "status", header: "Status", cell: (c: CampaignListItem) => String(c.status) },
  { id: "channel", header: "Channel", cell: (c: CampaignListItem) => c.channel ?? DASH },
  { id: "bundle", header: "Bundle", cell: (c: CampaignListItem) => bundleText(c) },
  { id: "model", header: "Model", cell: (c: CampaignListItem) => c.model ?? DASH },
  {
    id: "softwareCampaign",
    header: "Software campaign",
    cell: (c: CampaignListItem) => softwareCampaignLink(c.softwareCampaignId),
  },
  { id: "recall", header: "Recall", cell: (c: CampaignListItem) => c.recallCampaignId ?? DASH },
  { id: "created", header: "Created", cell: (c: CampaignListItem) => iso(c.createdAtMs) },
];

/** Halts not yet resumed. */
export function openHalts(detail: OtaCampaignDetail): HaltEntry[] {
  return (detail.haltHistory ?? []).filter((h) => h.clearedAtMs == null);
}

/** True when the halted campaign may be resumed by one operator: every open halt is an OPERATOR halt. */
export function operatorOnlyHalt(detail: OtaCampaignDetail): boolean {
  const open = openHalts(detail);
  return open.length > 0 && open.every((h) => h.kind === "OPERATOR");
}

const CANCELLABLE = new Set(["CREATED", "START_REQUESTED", "RUNNING", "HALTED"]);

export default function OtaCampaignsView() {
  const { campaignId } = useParams<{ campaignId?: string }>();
  const navigate = useNavigate();
  // T7.5: the Software Campaigns screen links here with ?softwareCampaignId= (the OTA rollouts of one ADP campaign).
  const [searchParams] = useSearchParams();
  const softwareCampaignFilter = (searchParams.get("softwareCampaignId") ?? "").trim() || undefined;
  const session = useMemo(() => getSession(), []);
  const mayRead = canReadOta(session);
  const isOperator = canOperateCampaigns(session);

  const [list, setList] = useState<Load<readonly CampaignListItem[]>>({ kind: "loading" });
  const [detail, setDetail] = useState<Load<OtaCampaignDetail> | null>(null);
  const [showSil, setShowSil] = useState(false);
  const [creating, setCreating] = useState(false);
  const [busy, setBusy] = useState(false);
  const [actionError, setActionError] = useState<string | null>(null);
  const [actionInfo, setActionInfo] = useState<string | null>(null);
  const [confirmCancel, setConfirmCancel] = useState(false);
  const [haltWave, setHaltWave] = useState<{ label: string; value: string } | null>(null);
  const [haltReason, setHaltReason] = useState("");

  const loadList = useCallback(async () => {
    setList({ kind: "loading" });
    try {
      const resp = await listCampaigns(softwareCampaignFilter);
      setList(resp === null ? { kind: "unavailable" } : { kind: "ok", data: resp.items });
    } catch (err) {
      setList({ kind: "error", message: describeOtaError(err) });
    }
  }, [softwareCampaignFilter]);

  const loadDetail = useCallback(async (id: string) => {
    setDetail({ kind: "loading" });
    try {
      const resp = await getCampaign(id);
      setDetail(resp === null ? { kind: "unavailable" } : { kind: "ok", data: resp });
    } catch (err) {
      setDetail({ kind: "error", message: describeOtaError(err) });
    }
  }, []);

  useEffect(() => {
    if (!mayRead) return;
    void loadList();
  }, [mayRead, loadList]);

  useEffect(() => {
    setActionError(null);
    setActionInfo(null);
    setConfirmCancel(false);
    setHaltWave(null);
    setHaltReason("");
    if (!mayRead || !campaignId) {
      setDetail(null);
      return;
    }
    void loadDetail(campaignId);
  }, [mayRead, campaignId, loadDetail]);

  async function runAction(label: string, fn: () => Promise<unknown>) {
    if (busy || !campaignId) return;
    setBusy(true);
    setActionError(null);
    setActionInfo(null);
    try {
      const r = await fn();
      if (r === null) {
        setActionError("OTA API not configured");
      } else {
        setActionInfo(label);
        setConfirmCancel(false);
        setHaltReason("");
        setHaltWave(null);
      }
    } catch (err) {
      setActionError(describeOtaError(err));
    } finally {
      setBusy(false);
    }
    await Promise.all([loadDetail(campaignId), loadList()]);
  }

  const marker = (
    <span
      data-settle-marker={SETTLE_MARKER}
      data-testid={`${PREFIX}-settle-marker`}
      style={{ display: "none" }}
      aria-hidden="true"
    >
      {SETTLE_MARKER}
    </span>
  );

  if (!mayRead) {
    return (
      <SpaceBetween size="l">
        {marker}
        <Container header={<Header variant="h2">OTA campaigns</Header>}>
          <Alert type="info" data-testid={`${PREFIX}-no-ota-group`}>
            Your account is not in an OTA group. Ask for <code>{SW_RELEASE_MANAGER_GROUP}</code> or{" "}
            <code>{OTA_CAMPAIGN_OPERATOR_GROUP}</code> to see OTA campaigns.
          </Alert>
        </Container>
      </SpaceBetween>
    );
  }

  const allRows = list.kind === "ok" ? list.data : [];
  const rows = showSil ? allRows : allRows.filter((c) => !c.silRun);
  const hiddenSil = allRows.length - rows.length;

  let empty: React.ReactNode;
  if (list.kind === "unavailable") {
    empty = (
      <Alert type="info" data-testid={`${PREFIX}-unavailable`}>
        OTA API not configured
      </Alert>
    );
  } else if (list.kind === "error") {
    empty = (
      <Alert
        type="error"
        data-testid={`${PREFIX}-error`}
        action={<Button data-testid={`${PREFIX}-retry`} onClick={() => void loadList()}>Retry</Button>}
      >
        {list.message}
      </Alert>
    );
  } else {
    empty = (
      <Box textAlign="center" data-testid={`${PREFIX}-empty`}>
        {hiddenSil > 0 ? `No campaigns besides ${hiddenSil} hidden SiL bench run(s).` : "No OTA campaigns."}
      </Box>
    );
  }

  return (
    <SpaceBetween size="l">
      {marker}

      <Table
        data-testid={`${PREFIX}-table`}
        wrapLines
        columnDefinitions={LIST_COLUMNS}
        items={list.kind === "ok" ? rows : []}
        loading={list.kind === "loading"}
        loadingText="Loading OTA campaigns"
        empty={empty}
        header={
          <Header
            variant="h2"
            counter={list.kind === "ok" ? `(${rows.length})` : undefined}
            description={
              softwareCampaignFilter ? (
                <span data-testid={`${PREFIX}-sw-filter`}>
                  Rolling out software campaign {softwareCampaignFilter}.{" "}
                  <Link href="/software/ota-campaigns" onFollow={(e) => { e.preventDefault(); navigate("/software/ota-campaigns"); }}>
                    Show all OTA campaigns
                  </Link>
                </span>
              ) : undefined
            }
            actions={
              isOperator ? (
                <Button data-testid={`${PREFIX}-create`} onClick={() => setCreating(true)} disabled={creating}>
                  Create campaign
                </Button>
              ) : undefined
            }
          >
            OTA campaigns
          </Header>
        }
        filter={
          <Toggle data-testid={`${PREFIX}-show-sil`} checked={showSil}
            onChange={({ detail: d }) => setShowSil(d.checked)}>
            Show SiL bench runs
          </Toggle>
        }
      />

      {creating && isOperator && (
        <Container data-testid={`${PREFIX}-create-container`}>
          <OtaCampaignCreateForm
            onCancel={() => setCreating(false)}
            onCreated={(id) => {
              setCreating(false);
              void loadList();
              navigate(`/software/ota-campaigns/${encodeURIComponent(id)}`);
            }}
          />
        </Container>
      )}

      {campaignId && detail && (
        <Container
          data-testid={`${PREFIX}-detail`}
          header={
            <Header
              variant="h2"
              actions={
                <Link href={`/software/rollout?campaign=${encodeURIComponent(campaignId)}`}
                  data-testid={`${PREFIX}-rollout-link`}>
                  Open in Rollout Monitor
                </Link>
              }
            >
              {campaignId}
            </Header>
          }
        >
          {detail.kind === "loading" && <Box data-testid={`${PREFIX}-detail-loading`}>Loading campaign</Box>}
          {detail.kind === "unavailable" && (
            <Alert type="info" data-testid={`${PREFIX}-unavailable`}>OTA API not configured</Alert>
          )}
          {detail.kind === "error" && (
            <Alert
              type="error"
              data-testid={`${PREFIX}-detail-error`}
              action={<Button onClick={() => void loadDetail(campaignId)}>Retry</Button>}
            >
              {detail.message}
            </Alert>
          )}
          {detail.kind === "ok" && (
            <CampaignDetailBody
              d={detail.data}
              session={session}
              isOperator={isOperator}
              busy={busy}
              actionError={actionError}
              actionInfo={actionInfo}
              confirmCancel={confirmCancel}
              setConfirmCancel={setConfirmCancel}
              haltWave={haltWave}
              setHaltWave={setHaltWave}
              haltReason={haltReason}
              setHaltReason={setHaltReason}
              run={runAction}
            />
          )}
        </Container>
      )}
    </SpaceBetween>
  );
}

interface DetailBodyProps {
  d: OtaCampaignDetail;
  session: ReturnType<typeof getSession>;
  isOperator: boolean;
  busy: boolean;
  actionError: string | null;
  actionInfo: string | null;
  confirmCancel: boolean;
  setConfirmCancel(v: boolean): void;
  haltWave: { label: string; value: string } | null;
  setHaltWave(v: { label: string; value: string } | null): void;
  haltReason: string;
  setHaltReason(v: string): void;
  run(label: string, fn: () => Promise<unknown>): Promise<void>;
}

function CampaignDetailBody(p: DetailBodyProps) {
  const { d, session } = p;
  const id = d.campaignId;
  const cohort = d.cohort;
  const versions = cohort?.currentVersions ?? {};
  const reasonValid = REASON_RE.test(p.haltReason);
  const haltReady = p.haltWave !== null && reasonValid;
  const mySub = session?.sub;
  const admin = isOtaAdmin(session);   // D34: a platform admin may approve their own request

  const actions: React.ReactNode[] = [];
  if (d.status === "CREATED" && p.isOperator) {
    actions.push(
      <Button key="rs" data-testid={`${PREFIX}-request-start`} disabled={p.busy}
        onClick={() => void p.run("Start requested.", () => requestStart(id))}>
        Request start
      </Button>,
    );
  }
  if (d.status === "START_REQUESTED") {
    if (d.startRequest && mySub !== undefined && mySub === d.startRequest.sub && !admin) {
      actions.push(
        <Box key="rs-self" data-testid={`${PREFIX}-start-self`}>
          You requested this start; another person must approve it.
        </Box>,
      );
    } else if (canApproveOtaRequest(session, d.startRequest)) {
      actions.push(
        <Button key="as" data-testid={`${PREFIX}-approve-start`} disabled={p.busy}
          onClick={() => void p.run("Start approved.", () => approveStart(id))}>
          Approve start
        </Button>,
      );
      // D-223f: the approver sees what the start links to; a recall link means installs count as remedies.
      if (d.recallCampaignId || d.softwareCampaignId) {
        actions.push(
          <Box key="as-links" data-testid={`${PREFIX}-start-links`}>
            {d.recallCampaignId && (
              <Box data-testid={`${PREFIX}-start-recall`}>
                Recall: {d.recallCampaignId}. Cars that install every target of this campaign count as
                remedied for recall {d.recallCampaignId}.
              </Box>
            )}
            {d.softwareCampaignId && (
              <Box data-testid={`${PREFIX}-start-software-campaign`}>
                Software campaign: {d.softwareCampaignId}
              </Box>
            )}
          </Box>,
        );
      }
    }
  }
  if (d.status === "HALTED") {
    if (operatorOnlyHalt(d)) {
      if (p.isOperator) {
        actions.push(
          <Button key="re" data-testid={`${PREFIX}-resume`} disabled={p.busy}
            onClick={() => void p.run("Resumed.", () => resumeCampaign(id))}>
            Resume
          </Button>,
        );
      }
    } else if (d.resumeRequest) {
      if (mySub !== undefined && mySub === d.resumeRequest.sub && !admin) {
        actions.push(
          <Box key="rr-self" data-testid={`${PREFIX}-resume-self`}>
            You requested this resume; another person must approve it.
          </Box>,
        );
      } else if (canApproveOtaRequest(session, d.resumeRequest)) {
        actions.push(
          <Button key="ar" data-testid={`${PREFIX}-approve-resume`} disabled={p.busy}
            onClick={() => void p.run("Resume approved.", () => approveResume(id))}>
            Approve resume
          </Button>,
        );
      }
      // A stored request can go stale (CONTENT_CHANGED); the API accepts a new one, which replaces it.
      if (p.isOperator) {
        actions.push(
          <Button key="rr2" data-testid={`${PREFIX}-request-resume-again`} disabled={p.busy}
            onClick={() => void p.run("Resume requested again.", () => requestResume(id))}>
            Request resume again
          </Button>,
        );
      }
    } else if (p.isOperator) {
      actions.push(
        <Button key="rr" data-testid={`${PREFIX}-request-resume`} disabled={p.busy}
          onClick={() => void p.run("Resume requested.", () => requestResume(id))}>
          Request resume
        </Button>,
      );
    }
  }
  if (CANCELLABLE.has(d.status) && p.isOperator) {
    actions.push(
      p.confirmCancel ? (
        <SpaceBetween key="cc" size="xs" direction="horizontal">
          <Button data-testid={`${PREFIX}-confirm-cancel`} disabled={p.busy}
            onClick={() => void p.run("Campaign cancelled.", () => cancelCampaign(id))}>
            Confirm cancel
          </Button>
          <Button data-testid={`${PREFIX}-keep`} variant="link" onClick={() => p.setConfirmCancel(false)}>
            Keep campaign
          </Button>
        </SpaceBetween>
      ) : (
        <Button key="c" data-testid={`${PREFIX}-cancel`} disabled={p.busy}
          onClick={() => p.setConfirmCancel(true)}>
          Cancel campaign
        </Button>
      ),
    );
  }

  // The API numbers waves by position (cohort.py); `wave` is optional on a row created outside this form.
  const waveOptions = (d.waves ?? []).map((w, i) => {
    const n = typeof w.wave === "number" ? w.wave : i + 1;
    return { label: `Wave ${n}`, value: String(n) };
  });
  const isRunning = d.status === "RUNNING";

  return (
    <SpaceBetween size="l">
      <KeyValuePairs
        columns={3}
        items={[
          { label: "Status", value: String(d.status) },
          { label: "Channel", value: d.channel ?? DASH },
          { label: "Bundle", value: bundleText(d) },
          { label: "Manifest digest", value: <Digest value={d.manifestSha256} /> },
          { label: "Model", value: d.model ?? DASH },
          { label: "Cohort model", value: cohort?.model ?? DASH },
          {
            label: "Cohort current versions",
            value: Object.keys(versions).length === 0 ? DASH : (
              <SpaceBetween size="xxxs">
                {Object.entries(versions).map(([t, v]) => <span key={t}>{`${t}=${v}`}</span>)}
              </SpaceBetween>
            ),
          },
          { label: "Cohort VINs", value: cohort?.vins ? String(cohort.vins.length) : DASH },
          { label: "Rules", value: recordLines(d.rules) },
          { label: "Thresholds", value: recordLines(d.thresholds) },
          {
            label: "Watch window minutes",
            value: d.watchWindowMs == null ? DASH : String(d.watchWindowMs / 60_000),
          },
          {
            label: "Late joiners",
            value: d.includeLateJoiners == null ? DASH : d.includeLateJoiners ? "yes" : "no",
          },
          { label: "Software campaign", value: softwareCampaignLink(d.softwareCampaignId) },
          { label: "Recall", value: d.recallCampaignId ?? DASH },
          { label: "Expires", value: iso(d.expiresAtMs) },
          { label: "Start request", value: requestText(d.startRequest) },
          { label: "Start approval", value: requestText(d.startApproval) },
          { label: "Resume request", value: requestText(d.resumeRequest) },
          {
            label: "Resume approvals",
            value: !d.resumeApprovals || d.resumeApprovals.length === 0 ? DASH : (
              <SpaceBetween size="xxxs">
                {d.resumeApprovals.map((a, i) => <span key={i}>{requestText(a)}</span>)}
              </SpaceBetween>
            ),
          },
          {
            label: "Cancellation",
            value: d.cancellation
              ? `${d.cancellation.sub ?? DASH} at ${iso(d.cancellation.cancelledAtMs)}`
              : DASH,
          },
        ]}
      />

      <SpaceBetween size="s">
        {actions.length > 0 && (
          <SpaceBetween size="xs" direction="horizontal" data-testid={`${PREFIX}-actions`}>
            {actions}
          </SpaceBetween>
        )}
        {isRunning && p.isOperator && (
          <SpaceBetween size="xs" direction="horizontal">
            <FormField label="Wave to halt">
              <Select
                data-testid={`${PREFIX}-halt-wave`}
                selectedOption={p.haltWave}
                options={waveOptions}
                placeholder="Choose a wave"
                onChange={({ detail: e }) => p.setHaltWave(e.selectedOption as { label: string; value: string })}
              />
            </FormField>
            <FormField
              label="Reason"
              constraintText="Required, up to 256 printable ASCII characters."
              errorText={p.haltReason && !reasonValid ? "Use up to 256 printable ASCII characters." : undefined}
            >
              <Input data-testid={`${PREFIX}-halt-reason`} value={p.haltReason}
                onChange={({ detail: e }) => p.setHaltReason(e.value)} />
            </FormField>
            <FormField label=" ">
              <Button data-testid={`${PREFIX}-halt`} disabled={!haltReady || p.busy}
                onClick={() => {
                  if (!haltReady || !p.haltWave) return;
                  const wave = Number(p.haltWave.value);
                  const reason = p.haltReason;
                  void p.run("Campaign halted.", () => haltCampaign(id, wave, reason));
                }}>
                Halt
              </Button>
            </FormField>
          </SpaceBetween>
        )}
        {p.actionError && (
          <Alert type="error" data-testid={`${PREFIX}-action-error`}>{p.actionError}</Alert>
        )}
        {p.actionInfo && (
          <Alert type="success" data-testid={`${PREFIX}-action-info`}>{p.actionInfo}</Alert>
        )}
      </SpaceBetween>

      <Table
        data-testid={`${PREFIX}-waves`}
        header={<Header variant="h3">Waves</Header>}
        columnDefinitions={[
          { id: "wave", header: "Wave", cell: (w) => String(w.wave) },
          { id: "size", header: "Size", cell: (w) => String(w.size) },
          { id: "rate", header: "Rate per second", cell: (w) => (w.ratePerSecond == null ? DASH : String(w.ratePerSecond)) },
        ]}
        items={[...(d.waves ?? [])]}
        empty={<Box textAlign="center">No waves.</Box>}
      />

      <Table
        data-testid={`${PREFIX}-halts`}
        header={<Header variant="h3">Halt history</Header>}
        columnDefinitions={[
          { id: "wave", header: "Wave", cell: (h: HaltEntry) => String(h.wave) },
          { id: "kind", header: "Kind", cell: (h: HaltEntry) => h.kind },
          { id: "reason", header: "Reason", cell: (h: HaltEntry) => h.reason ?? DASH },
          { id: "decided", header: "Decided", cell: (h: HaltEntry) => iso(h.decidedAtMs) },
          { id: "resumed", header: "Resumed", cell: (h: HaltEntry) => iso(h.clearedAtMs) },
        ]}
        items={[...(d.haltHistory ?? [])]}
        empty={<Box textAlign="center">No halts.</Box>}
      />
    </SpaceBetween>
  );
}
