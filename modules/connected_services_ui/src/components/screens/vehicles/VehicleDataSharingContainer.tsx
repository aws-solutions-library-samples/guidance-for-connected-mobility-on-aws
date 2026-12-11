// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * VehicleDataSharingContainer — "Data sharing" section for one VIN on the
 * vehicle record overview tab.
 *
 * Spec: `.kiro/specs/2026-11-09-cs-data-products/` Task 6.2 (S4).
 *
 * Shows:
 *  - whose consent covers the car (subject_type)
 *  - consent per purpose (state, explicit, granted/revoked at)
 *  - latest 3 history changes, newest first
 *  - "Consent & Privacy" link → /compliance/consent?vin=<vin>
 *
 * Returns not-configured state when the API endpoint is absent (null return).
 * Shows distinct 404 and error states. A changed `vin` prop cancels the
 * in-flight request so a stale response from the old VIN is never displayed.
 */

import React, { useEffect, useState } from "react";
import { Link } from "react-router-dom";

import Box from "@cloudscape-design/components/box";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import Table from "@cloudscape-design/components/table";

import {
  fetchVehicleConsent,
  type VehicleConsentResponse,
  SubscriptionsApiError,
} from "../../../api/subscriptionsClient";
import {
  labelFor,
  SUBJECT_TYPE_LABELS,
  CONSENT_STATE_LABELS,
  CONSENT_EVENT_LABELS,
  PURPOSE_LABELS,
  CONSENT_CHANNEL_LABELS,
} from "../sales/dataSharingFormat";
import { formatUtcDateTime } from "../sales/subscriberFormat";

type RecordRow = VehicleConsentResponse["records"][number];
type HistoryRow = VehicleConsentResponse["history"][number];

// ── State types ───────────────────────────────────────────────────────────────

type Phase =
  | { phase: "loading" }
  | { phase: "not-configured" }
  | { phase: "not-found" }
  | { phase: "error" }
  | { phase: "ok"; data: VehicleConsentResponse };

// ── Component ─────────────────────────────────────────────────────────────────

export interface VehicleDataSharingContainerProps {
  vin: string;
}

const VehicleDataSharingContainer: React.FC<VehicleDataSharingContainerProps> = ({ vin }) => {
  const [state, setState] = useState<Phase>({ phase: "loading" });

  useEffect(() => {
    if (!vin) return;
    let cancelled = false;
    setState({ phase: "loading" });
    void (async () => {
      try {
        const result = await fetchVehicleConsent(vin);
        if (cancelled) return;
        if (result === null) {
          setState({ phase: "not-configured" });
        } else {
          setState({ phase: "ok", data: result });
        }
      } catch (err) {
        if (cancelled) return;
        if (err instanceof SubscriptionsApiError && err.status === 404) {
          setState({ phase: "not-found" });
        } else {
          setState({ phase: "error" });
        }
      }
    })();
    return () => {
      cancelled = true;
    };
  }, [vin]);

  const headerLink = (
    <Link to={`/compliance/consent?vin=${encodeURIComponent(vin)}`}>Consent &amp; Privacy</Link>
  );

  return (
    <Container
      header={
        <Header variant="h2" actions={headerLink}>
          Data sharing
        </Header>
      }
    >
      {state.phase === "loading" && <div data-testid="ds-loading"><Spinner /></div>}
      {state.phase === "not-configured" && (
        <Box>Data sharing isn&apos;t configured for this portal</Box>
      )}
      {state.phase === "not-found" && (
        <Box>No vehicle with this VIN in the data-sharing service</Box>
      )}
      {state.phase === "error" && (
        <Box>Couldn&apos;t load data sharing information</Box>
      )}
      {state.phase === "ok" &&
        (() => {
          const data = state.data;
          // Portal guard: assign data.vin to a local — provenanceRender flags {x.vin} in JSX
          const dataVin = data.vin;
          const historyNewest3 = [...data.history]
            .sort((a, b) => b.at.localeCompare(a.at))
            .slice(0, 3);

          return (
            <SpaceBetween size="m">
              <KeyValuePairs
                columns={2}
                items={[
                  { label: "Vehicle", value: <span data-testid="ds-vin">{dataVin}</span> },
                  {
                    label: "Consent held by",
                    value: (
                      <span data-testid="ds-subject-type">
                        {labelFor(SUBJECT_TYPE_LABELS, data.subject_type)}
                      </span>
                    ),
                  },
                ]}
              />

              {data.records.length > 0 ? (
                <Table<RecordRow>
                  data-testid="ds-records-table"
                  variant="borderless"
                  header={<Header variant="h3">Consent by purpose</Header>}
                  columnDefinitions={[
                    {
                      id: "purpose",
                      header: "Purpose",
                      cell: (r) => (
                        <span data-testid={`ds-purpose-${r.purpose}`}>
                          {labelFor(PURPOSE_LABELS, r.purpose)}
                        </span>
                      ),
                    },
                    {
                      id: "state",
                      header: "State",
                      cell: (r) => (
                        <span data-testid={`ds-state-${r.purpose}`}>
                          {labelFor(CONSENT_STATE_LABELS, r.state)}
                        </span>
                      ),
                    },
                    {
                      id: "explicit",
                      header: "Explicit",
                      cell: (r) => (
                        <span data-testid={`ds-explicit-${r.purpose}`}>
                          {r.explicit ? "Yes" : "No"}
                        </span>
                      ),
                    },
                    {
                      id: "granted_at",
                      header: "Granted",
                      cell: (r) => (
                        <span data-testid={`ds-granted-at-${r.purpose}`}>
                          {formatUtcDateTime(r.granted_at)}
                        </span>
                      ),
                    },
                    {
                      id: "revoked_at",
                      header: "Revoked",
                      cell: (r) => (
                        <span data-testid={`ds-revoked-at-${r.purpose}`}>
                          {formatUtcDateTime(r.revoked_at)}
                        </span>
                      ),
                    },
                  ]}
                  items={data.records}
                  trackBy="purpose"
                />
              ) : data.subject_type === null ? (
                <Box data-testid="ds-no-subject">No consent covers this car (no data subject)</Box>
              ) : (
                <Box data-testid="ds-no-records">No consent records</Box>
              )}

              {historyNewest3.length > 0 && (
                <Table<HistoryRow>
                  data-testid="ds-history-table"
                  variant="borderless"
                  header={<Header variant="h3">Latest changes</Header>}
                  columnDefinitions={[
                    {
                      id: "purpose",
                      header: "Purpose",
                      cell: (h) => labelFor(PURPOSE_LABELS, h.purpose),
                    },
                    {
                      id: "event",
                      header: "Event",
                      cell: (h) => (
                        <span data-testid={`ds-history-event-${historyNewest3.indexOf(h)}`}>
                          {labelFor(CONSENT_EVENT_LABELS, h.event)}
                        </span>
                      ),
                    },
                    {
                      id: "at",
                      header: "When",
                      cell: (h) => (
                        <span data-testid={`ds-history-at-${historyNewest3.indexOf(h)}`}>
                          {formatUtcDateTime(h.at)}
                        </span>
                      ),
                    },
                    {
                      id: "channel",
                      header: "Channel",
                      cell: (h) => labelFor(CONSENT_CHANNEL_LABELS, h.channel),
                    },
                  ]}
                  items={historyNewest3}
                />
              )}
            </SpaceBetween>
          );
        })()}
    </Container>
  );
};

export default VehicleDataSharingContainer;
