// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

/**
 * auditLog.fixture.ts — simulated data for the Audit Log screen (T6.4).
 *
 * ## Event model
 *
 * ActivityFeedEvent and COMMAND_CENTER_ACTIVITY used to live in
 * commandCenter.fixture.ts, shared with the Command Center activity feed. The
 * Command Center now reads its live route and has no activity feed (spec
 * 2026-12-11-command-center § D10 deleted that fixture), so the events moved here
 * unchanged. The names are kept so the Audit Log tests read the same source.
 *
 * ## Actors
 *
 * Activity events do not carry an actor field in the base ActivityFeedEvent shape.
 * The Audit Log adds actor attribution by augmenting events with a wrapper that
 * pairs each ActivityFeedEvent with an actor ProvenanceValue<string>.
 *
 * ## ProvenanceValue contract
 *
 * Every displayed-value field is a ProvenanceValue<T> with provenance: 'simulated'.
 * Structural identity fields (id) are exempt per spec D4.
 *
 * ## No location fields
 *
 * No trip / GPS / driver-identity / vehicle-location field appears anywhere.
 */

import type { ProvenanceValue } from "../../../types";

// ── Helper ────────────────────────────────────────────────────────────────────

function sim<T>(value: T): ProvenanceValue<T> {
  return { value, provenance: "simulated" };
}

// ── Events ────────────────────────────────────────────────────────────────────

/**
 * One cross-domain event. `targetPath` is a registry path wrapped as a
 * ProvenanceValue<string> (spec D4: every non-structural leaf is a ProvenanceValue).
 */
export interface ActivityFeedEvent {
  /** Structural identity key — exempt from provenance wrapping (spec D4). */
  id: string;
  /** ISO-8601 timestamp. */
  timestamp: ProvenanceValue<string>;
  /** Short description of the event. */
  description: ProvenanceValue<string>;
  /** Domain section label (e.g. "Connectivity", "Software"). */
  domain: ProvenanceValue<string>;
  /**
   * Navigation target for the click-through. A registry path.
   * ProvenanceValue<string> per fixture-guard requirements (spec D4).
   * The component accesses `.value` in a non-JSX click handler only.
   */
  targetPath: ProvenanceValue<string>;
}

export const COMMAND_CENTER_ACTIVITY: ActivityFeedEvent[] = [
  {
    id: "evt-001",
    timestamp: sim("2026-09-04T13:47:00Z"),
    description: sim("97 vehicles in degraded connectivity state — US, Germany, India markets"),
    domain: sim("Connectivity"),
    targetPath: sim("/connectivity/fleet-health?state=degraded"),
  },
  {
    id: "evt-002",
    timestamp: sim("2026-09-04T12:30:00Z"),
    description: sim("Software campaign SC-2026-047 reached 62 % fleet penetration"),
    domain: sim("Software"),
    targetPath: sim("/software/rollout"),
  },
  {
    id: "evt-003",
    timestamp: sim("2026-09-04T11:15:00Z"),
    description: sim("3 OTA campaign proposals awaiting approval in Diagnosis Workbench"),
    domain: sim("Software"),
    targetPath: sim("/software/workbench"),
  },
  {
    id: "evt-004",
    timestamp: sim("2026-09-04T10:02:00Z"),
    description: sim("New fault signature detected — 312 vehicles potentially affected"),
    domain: sim("Population Diagnostics"),
    targetPath: sim("/diagnostics/quality-signals"),
  },
  {
    id: "evt-005",
    timestamp: sim("2026-09-04T09:20:00Z"),
    description: sim("Stop-ship hold placed on 2 production batches pending homologation"),
    domain: sim("Manufacturing"),
    targetPath: sim("/manufacturing/stop-ship"),
  },
  {
    id: "evt-006",
    timestamp: sim("2026-09-04T08:44:00Z"),
    description: sim("47 vehicles pending factory registration across all markets"),
    domain: sim("Manufacturing"),
    targetPath: sim("/manufacturing/factory-registration"),
  },
];

// ── Domain types ──────────────────────────────────────────────────────────────

/**
 * AuditLogEntry wraps ActivityFeedEvent (the shared event model) with actor
 * attribution. The base event shape is preserved unchanged — the Audit Log is
 * a view over the same events, with an extra field added here.
 */
export interface AuditLogEntry {
  /** The base event — same shape as Command Center activity feed. */
  event: ActivityFeedEvent;
  /**
   * Actor who performed or triggered the action.
   * ProvenanceValue<string> per fixture-guard requirements (spec D4).
   */
  actor: ProvenanceValue<string>;
}

// ── Actors for each event ─────────────────────────────────────────────────────

const ACTORS: ProvenanceValue<string>[] = [
  sim("ops-portal / system"),
  sim("campaign-approver@example.internal"),
  sim("campaign-approver@example.internal"),
  sim("diagnostics-engine / system"),
  sim("manufacturing-controller / system"),
  sim("manufacturing-controller / system"),
];

// ── Audit log entries ─────────────────────────────────────────────────────────

/**
 * AUDIT_LOG_ENTRIES pairs each ActivityFeedEvent with an actor.
 * Events are in reverse-chronological order — newest first — matching the order
 * of COMMAND_CENTER_ACTIVITY.
 *
 * The event model is defined once, above.
 */
export const AUDIT_LOG_ENTRIES: AuditLogEntry[] = COMMAND_CENTER_ACTIVITY.map(
  (event, index) => ({
    event,
    actor: ACTORS[index] ?? sim("system"),
  }),
);
