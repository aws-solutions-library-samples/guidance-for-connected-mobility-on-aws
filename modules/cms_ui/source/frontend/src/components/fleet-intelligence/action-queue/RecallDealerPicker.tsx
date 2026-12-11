// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0
//
// Inline dealer picker for book_recall_service action-queue items.
// Spec 2026-10-05-fi-recall-warranty-stage-c D15.
// Reuses useDealerOptions (same hook as ScheduleRecallServiceModal).
import React, { useState } from "react";
import { Box, Button, Select, SpaceBetween } from "@cloudscape-design/components";
import { dealerPlaceholder, useDealerOptions } from "../../../hooks/useDealerOptions";

interface RecallDealerPickerProps {
  busy: boolean;
  /** The agent's rooftop; preselected only when the roster list contains it. */
  initialDealerId?: string;
  onConfirm: (dealerId: string) => void;
  onCancel: () => void;
}

export const RecallDealerPicker: React.FC<RecallDealerPickerProps> = ({ busy, initialDealerId, onConfirm, onCancel }) => {
  const { options, status, errorMessage, reload } = useDealerOptions();
  const [dealer, setDealer] = useState<{ label: string; value: string } | null>(null);
  const [touched, setTouched] = useState(false);
  const suggested =
    !touched && initialDealerId
      ? (options as { label: string; value: string }[]).find((o) => o.value === initialDealerId) ?? null
      : null;
  const chosen = touched ? dealer : suggested;
  return (
    <SpaceBetween size="xs">
      <Select
        data-testid="recall-dealer-picker-select"
        selectedOption={chosen}
        onChange={({ detail }) => {
          setTouched(true);
          setDealer(detail.selectedOption as { label: string; value: string } | null);
        }}
        options={options}
        placeholder={dealerPlaceholder(status)}
        disabled={status !== "ready" || busy}
        statusType={status === "loading" ? "loading" : undefined}
        loadingText="Loading service centres…"
        empty="No authorised service centres available"
      />
      {/* Show the selected dealer's name for test assertions and screen-reader accessibility. */}
      {chosen && (
        <Box fontSize="body-s" data-testid="recall-dealer-picker-selected">
          {chosen.label}
        </Box>
      )}
      {/* A retry, not a fallback. The operator can re-ask; the picker never
          invents a roster to keep itself usable. */}
      {status === "error" && (
        <SpaceBetween size="xxs">
          {errorMessage && (
            <Box color="text-status-error" fontSize="body-s">
              {errorMessage}
            </Box>
          )}
          <Button onClick={reload} disabled={busy}>
            Retry loading service centres
          </Button>
        </SpaceBetween>
      )}
      <SpaceBetween size="xs" direction="horizontal">
        <Button
          variant="primary"
          loading={busy}
          disabled={!chosen || busy}
          data-testid="recall-dealer-picker-confirm"
          onClick={() => chosen && onConfirm(chosen.value)}
        >
          Schedule service
        </Button>
        <Button disabled={busy} onClick={onCancel}>
          Cancel
        </Button>
      </SpaceBetween>
    </SpaceBetween>
  );
};
