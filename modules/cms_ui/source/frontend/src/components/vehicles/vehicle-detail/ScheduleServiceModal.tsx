// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

import React, { useState } from "react";
import {
  Alert,
  Box,
  Button,
  ColumnLayout,
  Container,
  DatePicker,
  FormField,
  Header,
  Modal,
  RadioGroup,
  Select,
  SpaceBetween,
  StatusIndicator,
  Textarea,
} from "@cloudscape-design/components";
import { getApiEndpoint } from "../../../config/api";
import { useAuth } from "../../../auth/useAuth";
import { dealerPlaceholder, useDealerOptions } from "../../../hooks/useDealerOptions";

type ScheduleAlert = { alertId?: string; alertType: string; severity: string; description?: string; message?: string; estimatedCost?: number };

interface ScheduleServiceModalProps {
  visible: boolean;
  onDismiss: () => void;
  vehicleId: string;
  vin?: string;
  selectedAlerts: ScheduleAlert[];
  /** Called once the booking exists (also when an alert PATCH then failed), so the page can refresh. */
  onScheduled?: () => void;
}

/**
 * The repair order's description, at most 500 characters: "flat tire: Tire pressure critically low; ...",
 * then the operator's notes (main_api forwards only this text to DMS, so the notes must ride in it).
 */
export function bookingDescription(alerts: ReadonlyArray<ScheduleAlert>, notes: string): string {
  const parts = alerts.map(a => {
    const type = String(a.alertType || "").replace(/^[^.]+\./, "").replace(/_/g, " ").trim();
    const text = String(a.description || a.message || "").split(/\s+—\s+|\s+--\s+/)[0].trim();
    return type && text ? `${type}: ${text}` : type || text;
  }).filter(Boolean);
  const items = parts.join("; ");
  const text = items && notes ? `${items}. Notes: ${notes}` : items || notes || "Scheduled service";
  return text.slice(0, 500);
}

/** One alert whose status PATCH did not succeed. */
export interface AlertUpdateFailure {
  alertId: string;
  /** HTTP status, or null when the request itself failed. */
  status: number | null;
  detail: string;
}

/**
 * PATCH each alert to SCHEDULED and return the ones that didn't succeed (non-2xx or a
 * network error). The id is URL-encoded: alert ids carry `|`
 * (`vehicleId|<ts>|code|severity`), which main_api decodes from the path.
 * issues/2026-12-09-alert-patch-pipe-id-not-decoded
 */
export async function markAlertsScheduled(
  apiEndpoint: string,
  alerts: ReadonlyArray<{ alertId?: string }>,
  authHeaders: Record<string, string>,
): Promise<AlertUpdateFailure[]> {
  const failures: AlertUpdateFailure[] = [];
  for (const alert of alerts) {
    const alertId = alert.alertId;
    if (!alertId) continue;  // ad-hoc scheduling has no alertId
    try {
      const res = await fetch(`${apiEndpoint}api/v1/maintenance-alerts/${encodeURIComponent(alertId)}`, {
        method: "PATCH",
        headers: { "Content-Type": "application/json", ...authHeaders },
        body: JSON.stringify({ status: "SCHEDULED" }),
      });
      if (!res.ok) {
        const body = await res.text().catch(() => "");
        failures.push({ alertId, status: res.status, detail: body.slice(0, 200) });
      }
    } catch (e: any) {
      failures.push({ alertId, status: null, detail: e?.message || "request failed" });
    }
  }
  return failures;
}

// Providers are DMS's authorised rooftops, read through CMS `GET /api/v1/dealers`
// by `useDealerOptions` (spec 2026-09-02-cms-dms-service-convergence T4.2), the
// same list `POST /api/dms/fleet/repair-orders` accepts. There is no fallback
// list: when the directory can't be read the picker says so and offers a retry.
// (The made-up service centres were removed in spec
// 2026-09-02-cms-fleet-intelligence-v1 T5.3, which left this list empty until
// issues/2026-12-09-schedule-service-empty-providers.)

const RADIO_GROUP_ITEMS: Array<{ value: string; label: string; description: string }> = [{ value: "service-center", label: "Service Center", description: "Drop off at a nearby service center" },
  { value: "mobile", label: "Mobile Service", description: "Technician comes to the vehicle location" },
  { value: "dealer", label: "Dealer / OEM", description: "Schedule at an authorized dealer" },
];

const ScheduleServiceModal: React.FC<ScheduleServiceModalProps> = ({
  visible, onDismiss, vehicleId, vin, selectedAlerts, onScheduled
}) => {
  const [serviceType, setServiceType] = useState("service-center");
  const [selectedProvider, setSelectedProvider] = useState<{ label?: string; value?: string } | null>(null);
  const [selectedDate, setSelectedDate] = useState("");
  const [notes, setNotes] = useState("");
  const [submitted, setSubmitted] = useState(false);
  const [submitting, setSubmitting] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const [alertUpdateFailures, setAlertUpdateFailures] = useState<AlertUpdateFailure[]>([]);

  const { getAuthHeaders } = useAuth();
  const apiEndpoint = getApiEndpoint();
  // Fetch only while the modal is open (the hook's `enabled` note).
  const {
    options: dealerOptions,
    status: dealerStatus,
    errorMessage: dealerError,
    reload: reloadDealers,
  } = useDealerOptions(visible);

  // After a failed alert update the modal stays open on the failure; closing it
  // resets the form so the next open starts clean.
  const handleDismiss = () => {
    if (alertUpdateFailures.length > 0) {
      setAlertUpdateFailures([]);
      setSubmitted(false);
      setSelectedProvider(null);
      setSelectedDate("");
      setNotes("");
    }
    onDismiss();
  };

  const totalEstCost = selectedAlerts.reduce((s, a) => s + (a.estimatedCost || 0), 0);

  const handleSubmit = async () => {
    if (!selectedProvider?.value || !selectedDate || !vehicleId) return;
    setSubmitting(true);
    setError(null);
    try {
      // ONE booking for everything selected: one visit, at one rooftop, on one
      // date. It used to POST once per alert, which booked a DMS repair order per
      // alert while the CMS row (key vehicleId + serviceDate) kept only the last.
      // issues/2026-12-09-schedule-service-empty-providers
      const serviceDate = selectedDate;  // YYYY-MM-DD from DatePicker
      const record = {
        vehicleId,
        serviceDate,
        serviceType: "MAINTENANCE_SERVICE",
        dealerId: selectedProvider.value,
        provider: selectedProvider.label || selectedProvider.value,
        // Lowercase, as the other writers (ServiceDashboard, the voice agent's
        // book()) send it; the vehicle page upper-cases statuses on read.
        status: "scheduled",
        category: selectedAlerts.length > 0 ? "MAINTENANCE_ALERT" : "SCHEDULED_SERVICE",
        description: bookingDescription(selectedAlerts, notes),
        notes: notes || "",
        serviceDetails: {
          alertIds: selectedAlerts.map(a => a.alertId).filter(Boolean),
          alertTypes: selectedAlerts.map(a => a.alertType),
          serviceMode: serviceType,
          triggerSource: "operator-ui-schedule",
        },
        cost: { estimatedAmount: totalEstCost },
      };
      const res = await fetch(`${apiEndpoint}api/v1/service-history`, {
        method: "POST",
        headers: {
          "Content-Type": "application/json",
          ...getAuthHeaders(),
        },
        body: JSON.stringify(record),
      });
      if (!res.ok) {
        const errBody = await res.text();
        throw new Error(`POST service-history: HTTP ${res.status}: ${errBody.slice(0, 200)}`);
      }

      // Flip the maintenance-alert status to SCHEDULED so the Service tab
      // shows these as "in progress" rather than "open". The booking already
      // exists at this point; a failed PATCH used to be swallowed
      // (fetch doesn't throw on a 404), so the modal said "scheduled" while the
      // alert stayed OPEN. issues/2026-12-09-alert-patch-pipe-id-not-decoded
      const failures = await markAlertsScheduled(apiEndpoint, selectedAlerts, getAuthHeaders());
      onScheduled?.();
      if (failures.length > 0) {
        // The records exist, so no resubmit (it would duplicate them): show the
        // failure and leave the modal open until the user closes it.
        setAlertUpdateFailures(failures);
        setSubmitted(true);
        return;
      }

      setSubmitted(true);
      setTimeout(() => {
        setSubmitted(false);
        setSelectedProvider(null);
        setSelectedDate("");
        setNotes("");
        onDismiss();
      }, 2000);
    } catch (e: any) {
      setError(e?.message || "Failed to schedule service");
    } finally {
      setSubmitting(false);
    }
  };

  return (
    <Modal
      visible={visible}
      onDismiss={handleDismiss}
      header={<Header variant="h2">Schedule Service</Header>}
      size="large"
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button variant="link" onClick={handleDismiss} disabled={submitting}>{alertUpdateFailures.length > 0 ? "Close" : "Cancel"}</Button>
            <Button variant="primary" onClick={handleSubmit}
                    disabled={!selectedProvider || !selectedDate || dealerStatus !== "ready" || submitted || submitting}
                    loading={submitting}>
              {submitted ? (alertUpdateFailures.length > 0 ? "Service record created" : "Scheduled ✓") : (submitting ? "Scheduling..." : "Schedule Service")}
            </Button>
          </SpaceBetween>
        </Box>
      }
    >
      {submitted && alertUpdateFailures.length > 0 ? (
        <Alert type="error" header="Alert status not updated">
          The service record was created, but {alertUpdateFailures.length === 1 ? "1 alert" : `${alertUpdateFailures.length} alerts`} could
          not be marked scheduled and still show as open:
          <ul>
            {alertUpdateFailures.map(f => (
              <li key={f.alertId}>
                {f.alertId}: {f.status !== null ? `HTTP ${f.status}` : "request failed"}{f.detail ? ` (${f.detail})` : ""}
              </li>
            ))}
          </ul>
          Don't schedule these alerts again: that would create a second service record.
        </Alert>
      ) : submitted ? (
        <Box textAlign="center" padding="xl">
          <StatusIndicator type="success">
            Service scheduled successfully for {vehicleId} ({vin})
          </StatusIndicator>
          <Box variant="p" color="text-body-secondary" margin={{ top: "s" }}>
            Repair order created at {selectedProvider?.label || selectedProvider?.value}.
          </Box>
        </Box>
      ) : (
        <SpaceBetween size="l">
          {error && <Alert type="error" dismissible onDismiss={() => setError(null)}>{error}</Alert>}
          {/* Vehicle & Alert Summary */}
          <Container header={<Header variant="h3">Service Items ({selectedAlerts.length})</Header>}>
            <SpaceBetween size="xs">
              <Box variant="small" color="text-body-secondary">
                Vehicle: {vehicleId} — {vin}
              </Box>
              {selectedAlerts.map((alert, i) => (
                <Box key={i}>
                  <StatusIndicator type={alert.severity === 'CRITICAL' || alert.severity === 'HIGH' ? 'error' : 'warning'}>
                    {(alert.alertType || '').replace(/_/g, ' ')} — {alert.description || alert.message}
                    {alert.estimatedCost ? ` (Est. $${alert.estimatedCost})` : ''}
                  </StatusIndicator>
                </Box>
              ))}
              {totalEstCost > 0 && (
                <Box variant="strong" margin={{ top: "xs" }}>Total estimated cost: ${totalEstCost.toLocaleString()}</Box>
              )}
            </SpaceBetween>
          </Container>

          {/* Service Type: how the work is done; recorded on the booking. The
              rooftop list below doesn't depend on it (the roster has no type). */}
          <FormField label="Service Type">
            <RadioGroup
              value={serviceType}
              onChange={({ detail }) => setServiceType(detail.value)}
              items={RADIO_GROUP_ITEMS}
            />
          </FormField>

          {/* Provider Selection: DMS's authorised rooftops. Retry, not
              fallback: the picker never invents a roster (spec D5). */}
          <FormField
            label="Service Provider"
            description="Authorised service centres from the dealer directory."
            errorText={dealerStatus === "error" ? dealerError : undefined}
          >
            <SpaceBetween size="xs">
              <Select
                selectedOption={selectedProvider}
                onChange={({ detail }) => setSelectedProvider(detail.selectedOption)}
                placeholder={dealerPlaceholder(dealerStatus)}
                options={dealerOptions}
                loadingText="Loading service centres…"
                statusType={dealerStatus === "loading" ? "loading" : "finished"}
                disabled={dealerStatus !== "ready"}
                empty="No authorised service centres available"
                triggerVariant="option"
              />
              {dealerStatus === "error" && (
                <Button onClick={reloadDealers} disabled={submitting}>
                  Retry loading service centres
                </Button>
              )}
              {dealerStatus === "empty" && (
                <Box color="text-status-inactive" fontSize="body-s">
                  The dealer directory returned no authorised rooftops.
                </Box>
              )}
            </SpaceBetween>
          </FormField>

          {/* Date */}
          <FormField label="Preferred Date">
            <DatePicker
              value={selectedDate}
              onChange={({ detail }) => setSelectedDate(detail.value)}
              placeholder="YYYY/MM/DD"
            />
          </FormField>

          {/* Notes */}
          <FormField label="Notes (optional)">
            <Textarea
              value={notes}
              onChange={({ detail }) => setNotes(detail.value)}
              placeholder="Additional instructions for the service provider..."
              rows={3}
            />
          </FormField>
        </SpaceBetween>
      )}
    </Modal>
  );
};

export default ScheduleServiceModal;
