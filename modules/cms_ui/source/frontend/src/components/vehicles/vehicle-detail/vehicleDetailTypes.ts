// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: Apache-2.0

// Shapes the vehicle detail page reads from `GET /api/v1/vehicles/{id}`, shared
// by the container and its tab components (spec 2026-09-30-cms-vehicle-detail-ia
// D3). Fields the API sends but the old inline interface did not declare are
// optional here, so the tab files type-check without `as any`.

export interface VehicleMetadata {
  vehicleId?: string;
  vin: string;
  licensePlate: string;
  make: string;
  model: string;
  year: number;
  color: string;
  vehicleType: string;
  fleetId: string;
  fleetName: string;
  /** The fleet record's `fleetType` (rental, delivery, field, public); absent when not set. */
  fleetType?: string | null;
  /**
   * Whether the car is on the live-tier roster (`cms-{stage}-storage-live-plan`,
   * planDate = roster, state = live). Null when the server couldn't read the roster.
   */
  liveTier?: { onRoster: boolean; mode?: 'fwe' | 'mqtt_direct' | null } | null;
  /** Epoch ms of the most recent onboard message (FleetWise or MQTT); null if none. */
  onboardLastMsgAt?: number | null;
  /** Source tag on that message: 'fleetwise' | 'mqtt_direct' | other */
  onboardLastMsgSource?: string | null;
  /** Epoch ms of the most recent carmaker cloud-feed message; null if none. */
  feedLastMsgAt?: number | null;
  fuelType: string;
  status: string;
  vehicleStatus?: string;
  enrollmentStatus?: string;
  enrolledAt?: string;
  activatedAt?: string;
  lastSeenAt?: string | number;
  lastConnectedAt?: string | number;
  lastUpdated?: string | number;
  connectionStatus: string;
  activityStatus: string;
  lastConnected: string | null;
  lastDisconnected: string | null;
  odometer: number;
  mileage?: number;
  fuelLevel: number;
  batteryLevel: number;
  lastMaintenance: string;
  nextMaintenanceDue: string;
  insuranceExpiry: string;
  registrationExpiry: string;
  driverAssigned: string;
  autoRegistered: boolean;
  hasCertificate?: boolean;
  // Absent on a vehicle created without one; POST /certificate then needs a name
  // (spec 2026-10-09-provision-vehicle-certificate D5).
  modelManifestName?: string;
  updatedAt: string;
  createdAt?: string;
  dataSource?: string;
  tenantType?: string;
  defaultVehicleModelId?: string;
  oem_source?: string;
  tire_pressure_fl?: number;
  tire_pressure_fr?: number;
  tire_pressure_rl?: number;
  tire_pressure_rr?: number;
  // spec 2026-08-29-cms-vehicle-classification § D7:
  // Classification is authoritative on the backend — never re-derived here.
  classification?: 'onboard' | 'offboard' | 'unknown';
  classificationWarnings?: Array<{
    code: string;
    message: string;
    vehicleDataSource?: string;
    fleetDataSource?: string;
  }>;
  // spec 2026-09-01-cms-campaign-follows-enrollment § D3: three states.
  //   true  → campaign confirmed present
  //   false → confirmed absent (onboard only: "not being collected")
  //   null  → backend could not determine ("couldn't verify", never a warning)
  hasCampaign?: boolean | null;
  lastKnownLocation?: { lat: number; lng: number };
  currentLocation?: {
    latitude: number;
    longitude: number;
    address: string;
    lastUpdated: number;
  };
  calculatedOdometer?: number;
  calculatedOdometerKm?: number;
  /** Per-field snapshot from GET /vehicles/{id} (spec § D3, decisions 2026-10-24 ~15:40Z). */
  values?: VehicleSnapshotValues;
  /** 'ok' | 'none' | 'error'; absent on legacy vehicles without the snapshot route. */
  snapshotStatus?: 'ok' | 'none' | 'error' | null;
  // Lambda-attached driver context (main_api/index.py, assigned-driver lookup)
  currentDriverName?: string | null;
  currentDriverId?: string | null;
  currentDriver?: { fullName?: string; driverId?: string } | null;
  /** Fleet rebalancing: the location this vehicle is currently assigned to (spec 2026-10-06-fi-rebalancing-stage-e D9). */
  locationId?: string | null;
}

/** Latest telemetry signals keyed by signal name, plus a `timestamp`. */
export type LatestTelemetry = Record<string, any> | null;

export interface Trip {
  tripId: string;
  vehicleId: string;
  startTime: number;
  endTime?: number;
  duration: number;
  distance: number;
  totalDistance?: number;
  driverName: string;
  driverScore: number;
  safetyEventsCount?: number;
  route?: Array<{ lat: number | string; lng: number | string; timestamp?: number }>;
}

export interface SafetyEvent {
  eventId: string;
  tripId: string;
  vehicleId: string;
  timestamp: number;
  eventType: string;
  message: string;
  severity: string;
  speed?: number;
  lat?: number;
  lng?: number;
}

export interface MaintenanceAlert {
  alertId: string;
  vehicleId: string;
  alertType: string;
  severity: string;
  description: string;
  /** DynamoDB Number (epoch ms) from Flink and the seeds; ISO string from older rows. */
  dueDate?: string | number;
  status?: string;
  [k: string]: unknown;
}

export interface DtcSeverityCounts {
  critical: number;
  high: number;
  medium: number;
  low: number;
  unknown: number;
  total: number;
}

/** One recall from the Meridian feed, as `GET /vehicles/{id}/recalls` returns it (D8). */
export interface RecallRecord {
  campaignId?: string;
  manufacturer?: string;
  models?: unknown;
  component?: string;
  summary?: string;
  consequence?: string;
  remedy?: string;
  receivedDate?: string;
}

/**
 * What the page learned from `GET /api/v1/vehicles/{id}/recalls` (Group 3, D8).
 * `known` is true only when the Meridian feed was read (`feedStatus: "ok"`); in
 * every other case the count is unknown and no surface may show a number.
 * `pending` means the request has not answered yet, so the page says it is
 * checking instead of saying the feed could not be read.
 */
export type RecallLookup =
  | { known: true; openCount: number; checkedAt: string | null; recalls?: RecallRecord[];
      campaigns?: FiRecallCampaign[]; grounding?: VehicleGrounding }
  | { known: false; pending?: boolean; grounding?: VehicleGrounding };

/** Per-vehicle recall campaign from the FI route (G6-5). */
export interface FiRecallCampaign {
  campaign_id: string;
  recall_class: string;
  component: string;
  do_not_drive: boolean;
  park_outside: boolean | null;
  safety_text: string;
  remedy_available_from: string | null;
  received_date: string;
  confirmed: number;
  population: number;
  match_basis?: 'CONFIRMED' | 'POPULATION';
  remedied: boolean;
}

/** One closed grounding row from the vehicle recalls route (spec D8 "Shown where"). */
export interface GroundingHistoryEntry {
  action_id: string;
  reason: 'fault' | 'recall';
  fault_codes?: string[];
  campaign_id?: string | null;
  /** ISO 8601 timestamp when the vehicle was grounded; null when the attribute is absent. */
  grounded_at: string | null;
  /** ISO 8601 timestamp when the vehicle was returned to service; null when absent. */
  returned_at: string | null;
  /** Who returned the vehicle (e.g. 'operator', 'operator_override'); null when absent. */
  returned_by_kind: string | null;
  /** Who grounded the vehicle ('simulated_fleet_operator', etc.); null when absent (spec D10f). */
  grounded_by_kind?: string | null;
  /** Present only on operator_override rows. */
  override_reason?: string;
  /**
   * D9b: booking cancellation result for override rows.
   * `{status, cancelled: int (count), kept: [{status, kept_because}]}`
   * Only present on override rows that have had overrideBookings written.
   */
  bookings?: {
    status: 'done' | 'partial' | 'failed';
    cancelled: number;
    kept: Array<{ status: string; kept_because: string | null }>;
  };
}

/** Open groundings for this vehicle from the FI recalls route (G6-5, G6-9). */
export interface VehicleGrounding {
  grounded: boolean;
  /**
   * One entry per open grounding. FI Stage D (spec D17) adds `reason` and `fault_codes`: a
   * fault grounding has `reason: 'fault'`, the stop-driving codes, and no campaign. Older
   * responses carry neither, and read as recall groundings.
   */
  open: Array<{
    action_id: string; campaign_id: string | null; finding_id: string; grounded_at: string;
    reason?: 'recall' | 'fault'; fault_codes?: string[];
  }>;
  /**
   * Returned groundings, newest first, at most 20 (spec D8 "Shown where").
   * Absent when the route didn't include history (older deploys).
   */
  history?: GroundingHistoryEntry[];
}

export interface CoverageGroup {
  group: string;
  ends_on: string | null;
  miles_left: number | null;
}

export type CoverageLookup =
  | { available: true; groups: CoverageGroup[]; computed_at?: string }
  | { available: false; pending?: boolean };

export function isOnboard(vehicle: Pick<VehicleMetadata, 'classification'> | null | undefined): boolean {
  return vehicle?.classification === 'onboard';
}

/** True for pure-electric fuel types (BEV / Electric / EV). Shared by tab components. */
export function isEv(fuelType: string | undefined): boolean {
  const ft = (fuelType || '').toLowerCase();
  return ft === 'bev' || ft === 'electric' || ft === 'ev';
}

// ── Snapshot value helpers (spec § D3, decisions 2026-10-24 ~15:40Z) ─────────

/** One field from the vehicle snapshot (GET /vehicles/{id}).  */
export interface SnapshotValue {
  value: number | null;
  asOf: string | null;
  basis: string | null;
}

/** One open item from the snapshot's maintenance_plan or fi_queue. */
export interface SnapshotOpenItem {
  source: 'maintenance_plan' | 'fi_queue';
  task: string;
  status: string;
  dueDate: string | null;
  dueMiles: number | null;
  lastDone: string | null;
}

/** One recent completed service record from the snapshot. */
export interface SnapshotRecentItem {
  source: 'service_record' | 'dealer_repair_order' | 'cms_service';
  date: string;
  type: string | null;
  outcome: string | null;
  parts: string[] | null;
  codes: string[] | null;
  id: string | null;
}

/**
 * Per-position tire data from the ADP tire_health snapshot
 * (spec 2026-10-22-vehicle-data-consistency, decisions.md 2026-10-26 ~19:55Z).
 */
export interface SnapshotTirePosition {
  /** Field names as the snapshot and main_api send them (live answer checked 2026-10-26). */
  pressurePsi: number | null;
  treadDepthMm: number | null;
  wearCategory?: string | null;
  needsReplacement?: boolean | null;
  asOf?: string | null;
}

/** Snapshot tire block; positions keyed by "FL" | "FR" | "RL" | "RR". */
export interface SnapshotTires {
  asOf: string | null;
  basis: string | null;
  positions: Record<string, SnapshotTirePosition>;
}

/** All snapshot fields on a VehicleMetadata (see `values`). */
export interface VehicleSnapshotValues {
  odometer: SnapshotValue;
  batteryCharge: SnapshotValue;
  batteryHealth: SnapshotValue;
  batteryAge: SnapshotValue;
  faults?: unknown;
  /** Service counts plus the item lists added in Fix Group 24. */
  service?: {
    open: number | null;
    completed: number | null;
    openAsOf: string | null;
    completedAsOf?: string | null;
    basis?: string | null;
    /** Up to 10 open items (plan + queue), null exactly when open is null. */
    openItems?: SnapshotOpenItem[] | null;
    /** open count, for "showing N of M" when cut to 10. */
    openItemsTotal?: number | null;
    /** Up to 10 latest completed records, null exactly when completed is null. */
    recent?: SnapshotRecentItem[] | null;
  };
  tires?: SnapshotTires | null;
}

/** Format a snapshot `asOf` date for display in UTC (YYYY-MM-DD or ISO 8601). Returns "—" for null/undefined. */
export function formatSnapshotDate(asOf: string | null | undefined): string {
  if (!asOf) return '—';
  const d = new Date(asOf.includes('T') ? asOf : `${asOf}T00:00:00Z`);
  return d.toLocaleDateString('en-US', { timeZone: 'UTC' });
}

/** Result of resolving a snapshot value for rendering. */
export type SnapshotDisplay =
  | { kind: 'error' }
  | { kind: 'no-reading' }
  | { kind: 'value'; num: number; asOf: string | null };

/**
 * Resolve a snapshot value + status into a display decision (§ D3, decisions ~15:40Z):
 *   error   → "Couldn't load"   no-reading → "No reading yet"
 *   value   → number + optional asOf date ("as of …" / "date not recorded")
 * Falls back to `fallback` when `sv` is absent (legacy hand-built vehicles in tests).
 */
export function snapshotValueDisplay(
  snapshotStatus: string | null | undefined,
  sv: SnapshotValue | null | undefined,
  fallback: number | null | undefined,
): SnapshotDisplay {
  if (snapshotStatus === 'error') return { kind: 'error' };
  if (sv != null) {
    if (sv.value === null) return { kind: 'no-reading' };
    return { kind: 'value', num: sv.value, asOf: sv.asOf };
  }
  if (fallback == null) return { kind: 'no-reading' };
  return { kind: 'value', num: fallback, asOf: null };
}
