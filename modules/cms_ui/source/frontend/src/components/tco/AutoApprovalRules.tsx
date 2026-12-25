// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Auto-approval rules panel.  Shown in a collapsed ExpandableSection on each
// of the three FI queue screens.  Shows rules for the currently selected fleet;
// when the fleet filter is "All my fleets", prompts the operator to select one.
//
// Write controls (create / enable / delete) are hidden for read-only callers
// (fleet-viewer, fleet-guest). Rules are created switched off; switching one on
// is a second, deliberate action (AVX contract § 6). Imported directly by
// ActionQueuePanel, not exported from tco/index.ts.

import React, { useEffect, useState } from "react";
import {
  Alert,
  Box,
  Button,
  Header,
  Select,
  SpaceBetween,
  StatusIndicator,
  Table,
  TextContent,
  Toggle,
} from "@cloudscape-design/components";
import { useFleetFilter } from "../fleet-filter/FleetFilter";
import { ALL_FLEETS_ID } from "../fleet-picker/useFleetSelection";
import { useUserRole } from "../../auth/useUserRole";
import {
  deleteRule,
  fetchRules,
  putRule,
  QueueApiError,
  type ApprovalRule,
  type RulesResponse,
} from "../fleet-intelligence/action-queue/actionQueueApi";
import {
  actionKindLabel,
  agentRunLine,
  canDecideQueue,
  errorSentence,
  unavailableSentence,
} from "../fleet-intelligence/action-queue/labels";

// ─── Rule-kind metadata ─────────────────────────────────────────────────────
// Kinds that carry a rules-screen-specific label and a one-line description.
// Falls back to actionKindLabel for unrecognised kinds.
const RULE_KIND_METADATA: Record<string, { label: string; description: string }> = {
  book_fleet_service: {
    label: "Rebook service after a dealer cancels (grounded cars only)",
    description:
      "Approves the new booking only when the fleet's previous booking for the same work was cancelled by the dealer and the car is still grounded. A first booking always needs a fleet operator.",
  },
};

const ruleKindLabel = (kind: string | null | undefined): string =>
  (kind && RULE_KIND_METADATA[kind]?.label) || actionKindLabel(kind);

type RulesFetchState =
  | { status: "idle" }
  | { status: "loading" }
  | { status: "error"; message: string }
  | { status: "ok"; data: RulesResponse };

type NewRuleState = { actionKind: string; busy: boolean } | null;

const AutoApprovalRules: React.FC = () => {
  const { selectedFleetId } = useFleetFilter();
  // The server's write gate: platform-admin or fleet-operator, not read-only.
  const canWrite = canDecideQueue(useUserRole());
  const [toggling, setToggling] = useState<string | null>(null);
  const [rulesState, setRulesState] = useState<RulesFetchState>({ status: "idle" });
  const [mutateError, setMutateError] = useState<string | null>(null);
  const [newRule, setNewRule] = useState<NewRuleState>(null);
  const [selectedKind, setSelectedKind] = useState<string>("");

  const fleetId =
    selectedFleetId === "" ? null
    : selectedFleetId === ALL_FLEETS_ID ? null
    : selectedFleetId;

  useEffect(() => {
    if (!fleetId) {
      setRulesState({ status: "idle" });
      return;
    }
    const ctrl = new AbortController();
    setRulesState({ status: "loading" });
    fetchRules(fleetId, ctrl.signal)
      .then((data) => {
        if (!ctrl.signal.aborted) setRulesState({ status: "ok", data });
      })
      .catch((err: unknown) => {
        if (ctrl.signal.aborted) return;
        const msg =
          err instanceof QueueApiError && err.status === 403
            ? errorSentence(err.code, err.status)
            : "The rules couldn't be loaded.";
        setRulesState({ status: "error", message: msg });
      });
    return () => ctrl.abort();
  }, [fleetId]);

  const reload = () => {
    if (!fleetId) return;
    setRulesState({ status: "loading" });
    fetchRules(fleetId)
      .then((data) => setRulesState({ status: "ok", data }))
      .catch((err: unknown) => {
        const msg =
          err instanceof QueueApiError && err.status === 403
            ? errorSentence(err.code, err.status)
            : "The rules couldn't be loaded.";
        setRulesState({ status: "error", message: msg });
      });
  };

  const handleToggle = async (rule: ApprovalRule, enabled: boolean) => {
    if (!fleetId || !rule.ruleId) return;
    setMutateError(null);
    setToggling(rule.ruleId);
    try {
      await putRule(fleetId, rule.ruleId, { enabled });
      reload();
    } catch (err: unknown) {
      setMutateError(
        err instanceof QueueApiError
          ? errorSentence(err.code, err.status)
          : "The rule couldn't be updated.",
      );
    } finally {
      setToggling(null);
    }
  };

  const handleDelete = async (rule: ApprovalRule) => {
    if (!fleetId || !rule.ruleId) return;
    setMutateError(null);
    try {
      await deleteRule(fleetId, rule.ruleId);
      reload();
    } catch (err: unknown) {
      setMutateError(
        err instanceof QueueApiError
          ? errorSentence(err.code, err.status)
          : "The rule couldn't be deleted.",
      );
    }
  };

  const handleCreate = async () => {
    if (!fleetId || !selectedKind) return;
    // Generate a stable ruleId from the kind; the server validates the character set.
    const ruleId = `rule-${selectedKind.replace(/[^a-z0-9._:-]/g, "-")}`;
    setNewRule({ actionKind: selectedKind, busy: true });
    setMutateError(null);
    try {
      // Rules are always created disabled (contract § 6).
      await putRule(fleetId, ruleId, { actionKind: selectedKind });
      setNewRule(null);
      setSelectedKind("");
      reload();
    } catch (err: unknown) {
      setNewRule(null);
      setMutateError(
        err instanceof QueueApiError
          ? errorSentence(err.code, err.status)
          : "The rule couldn't be created.",
      );
    }
  };

  // ─── Render ────────────────────────────────────────────────────────────────

  if (!fleetId) {
    return (
      <Box
        data-testid="rules-select-fleet"
        padding="m"
        color="text-body-secondary"
      >
        Select a specific fleet to manage auto-approval rules.
      </Box>
    );
  }

  if (rulesState.status === "loading" || rulesState.status === "idle") {
    return (
      <Box data-testid="rules-loading" padding="m" color="text-body-secondary">
        Loading rules…
      </Box>
    );
  }

  if (rulesState.status === "error") {
    return (
      <Box data-testid="rules-error" padding="m" color="text-status-error">
        {rulesState.message}
      </Box>
    );
  }

  const { data } = rulesState;
  if (data.rulesState === "unavailable") {
    // A 200 whose rules could not be read: never shown as "no rules".
    return (
      <Box data-testid="rules-unavailable" padding="m" color="text-status-error">
        {unavailableSentence(data.reason)}
      </Box>
    );
  }
  const rules: ApprovalRule[] = data.rules;
  const ruleableKinds: string[] = data.ruleableKinds;
  const existingKinds = new Set(rules.map((r) => r.actionKind ?? ""));
  const availableKinds = ruleableKinds.filter((k) => !existingKinds.has(k));

  return (
    <SpaceBetween size="m">
      {mutateError && (
        <Alert
          type="error"
          dismissible
          onDismiss={() => setMutateError(null)}
        >
          {mutateError}
        </Alert>
      )}

      <Table
        header={<Header>Rules for fleet {data.fleetId}</Header>}
        items={rules}
        columnDefinitions={[
          {
            id: "kind",
            header: "Action kind",
            cell: (r: ApprovalRule) => {
              const meta = r.actionKind ? RULE_KIND_METADATA[r.actionKind] : undefined;
              if (meta) {
                return (
                  <SpaceBetween size="xxs" direction="vertical">
                    <span>{meta.label}</span>
                    <Box fontSize="body-s" color="text-body-secondary">{meta.description}</Box>
                  </SpaceBetween>
                );
              }
              return actionKindLabel(r.actionKind);
            },
          },
          {
            id: "status",
            header: "Status",
            cell: (r: ApprovalRule) => (
              canWrite ? (
                <Toggle
                  checked={r.enabled}
                  disabled={toggling !== null}
                  onChange={({ detail }) => handleToggle(r, detail.checked)}
                >
                  {r.enabled ? "Enabled" : "Disabled"}
                </Toggle>
              ) : (
                <StatusIndicator type={r.enabled ? "success" : "stopped"}>
                  {r.enabled ? "Enabled" : "Disabled"}
                </StatusIndicator>
              )
            ),
          },
          ...(canWrite
            ? [
                {
                  id: "delete" as const,
                  header: "",
                  cell: (r: ApprovalRule) => (
                    <Button
                      variant="icon"
                      iconName="close"
                      ariaLabel="Delete rule"
                      onClick={() => handleDelete(r)}
                    />
                  ),
                },
              ]
            : []),
        ]}
        empty={
          <Box textAlign="center" padding="m" color="text-body-secondary">
            No rules yet. {canWrite ? "Add one below." : ""}
          </Box>
        }
      />

      {canWrite && availableKinds.length > 0 && (
        <SpaceBetween size="s" direction="horizontal">
          <div data-testid="new-rule-kind-select">
          <Select
            selectedOption={selectedKind ? { value: selectedKind, label: ruleKindLabel(selectedKind) } : null}
            onChange={({ detail }) =>
              setSelectedKind(detail.selectedOption?.value ?? "")
            }
            options={availableKinds.map((k) => ({ value: k, label: ruleKindLabel(k) }))}
            placeholder="Choose action kind"
          />
          </div>
          <Button
            loading={newRule?.busy}
            disabled={!selectedKind}
            onClick={handleCreate}
          >
            Add rule (starts disabled)
          </Button>
        </SpaceBetween>
      )}

      <Box fontSize="body-s" color="text-body-secondary" data-testid="rules-evaluator">
        {data.evaluator
          ? `${agentRunLine(data.evaluator)} It runs only when a new recommendation arrives, so an old time is not a fault.`
          : "The auto-approval evaluator's run record couldn't be read."}
      </Box>

      {data.neverAutoApproved.length > 0 && (
        <TextContent>
          <p>
            <strong>Can never be auto-approved:</strong>
          </p>
          <ul>
            {data.neverAutoApproved.map((entry) => (
              <li key={entry.actionKind}>
                <strong>{actionKindLabel(entry.actionKind)}</strong>
                {entry.guardrail ? ` (${entry.guardrail})` : ""} — {entry.reason}
              </li>
            ))}
          </ul>
        </TextContent>
      )}
    </SpaceBetween>
  );
};

export default AutoApprovalRules;
