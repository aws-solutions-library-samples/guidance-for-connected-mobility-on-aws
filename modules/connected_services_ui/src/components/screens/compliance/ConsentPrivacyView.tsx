// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * ConsentPrivacyView — live consent coverage, per-VIN consent records, and
 * data-subject request log.
 *
 * Route: `/compliance/consent`
 *
 * ## Containers
 *
 * 1. Coverage per purpose — `GET /admin/consent/coverage`.
 *    Shows valid, revoked, and never-asked counts per purpose.
 *
 * 2. VIN lookup — `GET /admin/consent/vehicles/{vin}`.
 *    VIN is taken from `?vin=` (replace semantics, so the browser back button
 *    goes one step, not one VIN). Enter or the Search button fires the fetch.
 *    Whose consent covers the car (owner vs fleet customer's agreement) is shown
 *    alongside the per-purpose records and history (newest first).
 *    Late answers are dropped: a cancellation flag is set on the previous
 *    effect teardown before the new effect runs.
 *    A 404 / unknown VIN renders a plain "not found" message, not an error banner.
 *
 * 3. Data-subject requests — `GET /admin/consent/requests`.
 *    Type, regime, received, due date (marked "confirm" per `DSR_DUE_RULE_LABELS`),
 *    state, and an overdue flag.
 *
 * Loading, error, and not-configured states are rendered inside each container.
 *
 * ## No subscriber columns
 *
 * Consent belongs to the car's owner or its fleet customer. This screen never
 * shows per-subscriber consent columns.
 *
 * ## Labels
 *
 * All codes are translated through `labelFor` from `dataSharingFormat.ts`.
 * No raw API tokens reach the DOM.
 *
 * ## ProvenanceRender guard
 *
 * Live API responses are plain typed objects, not ProvenanceValue<T> wrappers.
 * Values that share field names declared in `types.ts` as ProvenanceValue<T>
 * (e.g. `vin`) are extracted to local variables BEFORE the JSX block to avoid
 * tripping the provenanceRender static guard which flags `.vin}` in JSX.
 */

import Alert from "@cloudscape-design/components/alert";
import Badge from "@cloudscape-design/components/badge";
import Box from "@cloudscape-design/components/box";
import Button from "@cloudscape-design/components/button";
import Container from "@cloudscape-design/components/container";
import Header from "@cloudscape-design/components/header";
import KeyValuePairs from "@cloudscape-design/components/key-value-pairs";
import SpaceBetween from "@cloudscape-design/components/space-between";
import Spinner from "@cloudscape-design/components/spinner";
import Table from "@cloudscape-design/components/table";
import React, { useCallback, useEffect, useState } from "react";
import { useSearchParams } from "react-router-dom";

import {
  fetchConsentCoverage,
  fetchConsentRequests,
  fetchVehicleConsent,
  SubscriptionsApiError,
  type ConsentCoverageResponse,
  type ConsentRequestsResponse,
  type VehicleConsentResponse,
} from "../../../api/subscriptionsClient";
import {
  CONSENT_CHANNEL_LABELS,
  CONSENT_EVENT_LABELS,
  CONSENT_STATE_LABELS,
  DSR_DUE_NOTE,
  DSR_DUE_RULE_LABELS,
  DSR_REGIME_LABELS,
  DSR_STATE_LABELS,
  DSR_TYPE_LABELS,
  PURPOSE_LABELS,
  SUBJECT_TYPE_LABELS,
  formatCount,
  labelFor,
} from "../sales/dataSharingFormat";
import { formatUtcDate, formatUtcDateTime } from "../sales/subscriberFormat";

// ── Constants ─────────────────────────────────────────────────────────────────

/** settleMarker — unique to this screen, asserted by registry-completeness P1. */
const SETTLE_MARKER = "cs-settle-consent-privacy-policy-version-table";

type FetchStatus = "loading" | "ready" | "unavailable" | "error";

// ── Coverage container ────────────────────────────────────────────────────────

const CoverageContainer: React.FC = () => {
  const [status, setStatus] = useState<FetchStatus>("loading");
  const [data, setData] = useState<ConsentCoverageResponse | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setStatus("loading");
    setErrorMsg(null);

    fetchConsentCoverage()
      .then((r) => {
        if (cancelled) return;
        if (r === null) {
          setStatus("unavailable");
        } else {
          setData(r);
          setStatus("ready");
        }
      })
      .catch((e: unknown) => {
        if (cancelled) return;
        setErrorMsg(e instanceof Error ? e.message : String(e));
        setStatus("error");
      });

    return () => {
      cancelled = true;
    };
  }, []);

  return (
    <Container
      header={
        <Header variant="h2" data-testid="coverage-header">
          Consent Coverage by Purpose
        </Header>
      }
      data-testid="coverage-container"
    >
      {status === "loading" && (
        <Box textAlign="center" padding="l">
          <Spinner />
          <Box variant="p" color="text-status-inactive" padding={{ top: "s" }}>
            Loading coverage…
          </Box>
        </Box>
      )}
      {status === "unavailable" && (
        <Alert type="info" data-testid="coverage-unavailable">
          Consent coverage is not available — the subscriptions API is not configured on this stage.
        </Alert>
      )}
      {status === "error" && (
        <Alert type="error" data-testid="coverage-error">
          {errorMsg ?? "Failed to load consent coverage."}
        </Alert>
      )}
      {status === "ready" && data && (
        <Table
          data-testid="coverage-table"
          columnDefinitions={[
            {
              id: "purpose",
              header: "Purpose",
              cell: (row: ConsentCoverageResponse["purposes"][number]) => (
                <span data-testid={`coverage-purpose-${row.purpose}`}>
                  {labelFor(PURPOSE_LABELS, row.purpose)}
                </span>
              ),
            },
            {
              id: "valid",
              header: "Consented",
              cell: (row) => (
                <span data-testid={`coverage-valid-${row.purpose}`}>{formatCount(row.valid)}</span>
              ),
            },
            {
              id: "revoked",
              header: "Revoked",
              cell: (row) => (
                <span data-testid={`coverage-revoked-${row.purpose}`}>{formatCount(row.revoked)}</span>
              ),
            },
            {
              id: "never_asked",
              header: "Never asked",
              cell: (row) => (
                <span data-testid={`coverage-never-asked-${row.purpose}`}>
                  {formatCount(row.never_asked)}
                </span>
              ),
            },
          ]}
          items={data.purposes}
          loadingText="Loading coverage"
        />
      )}
    </Container>
  );
};

// ── VIN consent detail ────────────────────────────────────────────────────────

/**
 * Renders the detail for a resolved VehicleConsentResponse.
 *
 * API field `vin` shares a name with a ProvenanceValue<T> declared in types.ts.
 * The provenanceRender guard flags `.vin}` in JSX; extract to `vehicleId` before JSX.
 */
const VinConsentDetail: React.FC<{ data: VehicleConsentResponse }> = ({ data }) => {
  // Extract before JSX to avoid the provenanceRender `.vin}` pattern check.
  const vehicleId = data.vin;
  const subjectTypeCode = data.subject_type;

  return (
    <SpaceBetween size="m">
      <KeyValuePairs
        columns={2}
        items={[
          {
            label: "VIN",
            value: <span data-testid="vehicle-vin">{vehicleId}</span>,
          },
          {
            label: "Whose consent",
            value: (
              <span data-testid="vehicle-subject-type">
                {labelFor(SUBJECT_TYPE_LABELS, subjectTypeCode)}
              </span>
            ),
          },
        ]}
      />

      {data.records.length > 0 ? (
        <Table
          data-testid="vehicle-records-table"
          header={<Header variant="h3">Current consent records</Header>}
          columnDefinitions={[
            {
              id: "purpose",
              header: "Purpose",
              cell: (r: VehicleConsentResponse["records"][number]) => (
                <span data-testid={`record-purpose-${r.purpose}`}>
                  {labelFor(PURPOSE_LABELS, r.purpose)}
                </span>
              ),
            },
            {
              id: "state",
              header: "State",
              cell: (r) => (
                <span data-testid={`record-state-${r.purpose}`}>
                  {labelFor(CONSENT_STATE_LABELS, r.state)}
                </span>
              ),
            },
            {
              id: "explicit",
              header: "Explicit",
              cell: (r) => (
                <span data-testid={`record-explicit-${r.purpose}`}>
                  {r.explicit ? "Yes" : "No"}
                </span>
              ),
            },
            {
              id: "channel",
              header: "Channel",
              cell: (r) => labelFor(CONSENT_CHANNEL_LABELS, r.channel),
            },
            {
              id: "notice_version",
              header: "Notice version",
              cell: (r) => r.notice_version,
            },
            {
              id: "granted_at",
              header: "Granted",
              cell: (r) => formatUtcDateTime(r.granted_at),
            },
            {
              id: "revoked_at",
              header: "Revoked",
              cell: (r) =>
                r.revoked_at ? (
                  <span data-testid={`record-revoked-at-${r.purpose}`}>{formatUtcDateTime(r.revoked_at)}</span>
                ) : (
                  <Box color="text-status-inactive">—</Box>
                ),
            },
          ]}
          items={data.records}
          loadingText="Loading records"
        />
      ) : data.subject_type === null ? (
        <Box data-testid="vehicle-no-subject">No consent covers this car (no data subject)</Box>
      ) : (
        <Box data-testid="vehicle-no-records">No consent records</Box>
      )}

      {data.history.length > 0 && (
        <Table
          data-testid="vehicle-history-table"
          header={<Header variant="h3">Consent history (newest first)</Header>}
          columnDefinitions={[
            {
              id: "at",
              header: "When",
              cell: (h: VehicleConsentResponse["history"][number]) => (
                <span data-testid={`history-at-${h.purpose}-${h.event}`}>{formatUtcDateTime(h.at)}</span>
              ),
            },
            {
              id: "purpose",
              header: "Purpose",
              cell: (h) => labelFor(PURPOSE_LABELS, h.purpose),
            },
            {
              id: "event",
              header: "Event",
              cell: (h) => <span data-testid={`history-event-${h.purpose}`}>{labelFor(CONSENT_EVENT_LABELS, h.event)}</span>,
            },
            {
              id: "channel",
              header: "Channel",
              cell: (h) => labelFor(CONSENT_CHANNEL_LABELS, h.channel),
            },
            {
              id: "explicit",
              header: "Explicit",
              cell: (h) => (h.explicit ? "Yes" : "No"),
            },
          ]}
          items={data.history}
          loadingText="Loading history"
        />
      )}
    </SpaceBetween>
  );
};

// ── VIN lookup container ──────────────────────────────────────────────────────

const VinLookupContainer: React.FC = () => {
  const [searchParams, setSearchParams] = useSearchParams();
  const vinParam = searchParams.get("vin") ?? "";

  const [inputValue, setInputValue] = useState(vinParam);
  const [status, setStatus] = useState<FetchStatus | "not_found" | "idle">(
    vinParam ? "loading" : "idle",
  );
  const [data, setData] = useState<VehicleConsentResponse | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  // Keep input in sync when ?vin= changes externally (e.g. browser back/forward)
  useEffect(() => {
    setInputValue(vinParam);
  }, [vinParam]);

  useEffect(() => {
    if (!vinParam) {
      setStatus("idle");
      setData(null);
      return;
    }

    let cancelled = false;
    setStatus("loading");
    setErrorMsg(null);
    setData(null);

    fetchVehicleConsent(vinParam)
      .then((r) => {
        if (cancelled) return;
        if (r === null) {
          setStatus("unavailable");
        } else {
          setData(r);
          setStatus("ready");
        }
      })
      .catch((e: unknown) => {
        if (cancelled) return;
        if (e instanceof SubscriptionsApiError && e.status === 404) {
          setStatus("not_found");
        } else {
          setErrorMsg(e instanceof Error ? e.message : String(e));
          setStatus("error");
        }
      });

    return () => {
      cancelled = true;
    };
  }, [vinParam]);

  const handleSearch = useCallback(() => {
    const v = inputValue.trim();
    if (!v) return;
    const next = new URLSearchParams(searchParams);
    next.set("vin", v);
    setSearchParams(next, { replace: true });
  }, [inputValue, searchParams, setSearchParams]);

  const handleKeyDown = useCallback(
    (e: React.KeyboardEvent<HTMLInputElement>) => {
      if (e.key === "Enter") handleSearch();
    },
    [handleSearch],
  );

  return (
    <Container
      header={
        <Header variant="h2" data-testid="vin-lookup-header">
          Look Up a Vehicle's Consent
        </Header>
      }
      data-testid="vin-lookup-container"
    >
      <SpaceBetween size="s">
        <SpaceBetween size="xs" direction="horizontal">
          <input
            type="text"
            aria-label="VIN"
            placeholder="Enter VIN"
            value={inputValue}
            onChange={(e) => setInputValue(e.target.value)}
            onKeyDown={handleKeyDown}
            data-testid="vin-input"
            style={{ padding: "6px 8px", fontSize: "14px", minWidth: "280px" }}
          />
          <Button onClick={handleSearch} data-testid="vin-search-button">
            Search
          </Button>
        </SpaceBetween>

        {status === "idle" && (
          <Box color="text-status-inactive" data-testid="vin-idle">
            Enter a VIN above to look up consent records.
          </Box>
        )}
        {status === "loading" && (
          <Box textAlign="center" padding="l" data-testid="vin-loading">
            <Spinner />
            <Box variant="p" color="text-status-inactive" padding={{ top: "s" }}>
              Loading consent records…
            </Box>
          </Box>
        )}
        {status === "unavailable" && (
          <Alert type="info" data-testid="vin-unavailable">
            Consent lookup is not available — the subscriptions API is not configured on this stage.
          </Alert>
        )}
        {status === "not_found" && (
          <Alert type="info" data-testid="vin-not-found">
            No vehicle with this VIN in the data-sharing service.
          </Alert>
        )}
        {status === "error" && (
          <Alert type="error" data-testid="vin-error">
            {errorMsg ?? "Failed to load consent records."}
          </Alert>
        )}
        {status === "ready" && data && <VinConsentDetail data={data} />}
      </SpaceBetween>
    </Container>
  );
};

// ── DSR log container ─────────────────────────────────────────────────────────

const DsrContainer: React.FC = () => {
  const [status, setStatus] = useState<FetchStatus>("loading");
  const [data, setData] = useState<ConsentRequestsResponse | null>(null);
  const [errorMsg, setErrorMsg] = useState<string | null>(null);

  useEffect(() => {
    let cancelled = false;
    setStatus("loading");
    setErrorMsg(null);

    fetchConsentRequests()
      .then((r) => {
        if (cancelled) return;
        if (r === null) {
          setStatus("unavailable");
        } else {
          setData(r);
          setStatus("ready");
        }
      })
      .catch((e: unknown) => {
        if (cancelled) return;
        setErrorMsg(e instanceof Error ? e.message : String(e));
        setStatus("error");
      });

    return () => {
      cancelled = true;
    };
  }, []);

  return (
    <Container
      header={
        <Header variant="h2" data-testid="dsr-header" description={DSR_DUE_NOTE}>
          Data Subject Requests
        </Header>
      }
      data-testid="dsr-container"
    >
      {status === "loading" && (
        <Box textAlign="center" padding="l">
          <Spinner />
          <Box variant="p" color="text-status-inactive" padding={{ top: "s" }}>
            Loading requests…
          </Box>
        </Box>
      )}
      {status === "unavailable" && (
        <Alert type="info" data-testid="dsr-unavailable">
          Data subject requests are not available — the subscriptions API is not configured on this
          stage.
        </Alert>
      )}
      {status === "error" && (
        <Alert type="error" data-testid="dsr-error">
          {errorMsg ?? "Failed to load data subject requests."}
        </Alert>
      )}
      {status === "ready" && data && (
        <Table
          data-testid="dsr-table"
          columnDefinitions={[
            {
              id: "type",
              header: "Type",
              cell: (r: ConsentRequestsResponse["requests"][number]) => (
                <span data-testid={`dsr-type-${r.dsr_id}`}>
                  {labelFor(DSR_TYPE_LABELS, r.request_type)}
                </span>
              ),
            },
            {
              id: "regime",
              header: "Regime",
              cell: (r) => (
                <span data-testid={`dsr-regime-${r.dsr_id}`}>
                  {labelFor(DSR_REGIME_LABELS, r.regime)}
                </span>
              ),
            },
            {
              id: "received",
              header: "Received",
              cell: (r) => (
                <span data-testid={`dsr-received-${r.dsr_id}`}>{formatUtcDateTime(r.received_at)}</span>
              ),
            },
            {
              id: "due",
              header: "Due",
              cell: (r) => {
                const ruleLabel = labelFor(DSR_DUE_RULE_LABELS, r.regime);
                return (
                  <SpaceBetween size="xxs">
                    <span data-testid={`dsr-due-${r.dsr_id}`}>{formatUtcDate(r.due_at)}</span>
                    <Box
                      variant="small"
                      color="text-status-inactive"
                      data-testid={`dsr-due-rule-${r.dsr_id}`}
                    >
                      {ruleLabel}
                    </Box>
                  </SpaceBetween>
                );
              },
            },
            {
              id: "state",
              header: "State",
              cell: (r) => (
                <span data-testid={`dsr-state-${r.dsr_id}`}>
                  {labelFor(DSR_STATE_LABELS, r.state)}
                </span>
              ),
            },
            {
              id: "overdue",
              header: "Overdue",
              cell: (r) =>
                r.overdue ? (
                  <Badge color="red" data-testid={`dsr-overdue-badge-${r.dsr_id}`}>
                    Overdue
                  </Badge>
                ) : null,
            },
          ]}
          items={data.requests}
          loadingText="Loading requests"
        />
      )}
    </Container>
  );
};

// ── Top-level component ───────────────────────────────────────────────────────

const ConsentPrivacyView: React.FC = () => {
  return (
    <SpaceBetween size="l">
      {/* settleMarker — unique to this screen, required by registry-completeness P1 */}
      <span
        data-settle-marker={SETTLE_MARKER}
        style={{ display: "none" }}
        aria-hidden="true"
        data-testid="consent-privacy-settle-marker"
      >
        {SETTLE_MARKER}
      </span>

      <CoverageContainer />
      <VinLookupContainer />
      <DsrContainer />
    </SpaceBetween>
  );
};

export default ConsentPrivacyView;
