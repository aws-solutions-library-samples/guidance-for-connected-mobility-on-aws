# Vehicle Detail Page Architecture

## Overview

The vehicle detail page (`/vehicles/{vehicleId}`) is the primary interface for fleet operators to view and manage individual vehicle information and operations. This page underwent a comprehensive information-architecture reorganization in 2026-09 (spec `2026-09-30-cms-vehicle-detail-ia`) to consolidate related surfaces and repair honesty issues where data was unavailable but presented as available.

## Tab Structure

The vehicle detail page is organized into **7 main tabs** plus a persistent header and action bar:

| Tab ID | Tab Name | Purpose | Data Source |
|--------|----------|---------|-------------|
| `overview` | Overview | Snapshot of vehicle status, active findings, recent trips, and maintenance alerts | Vehicle state, AVX findings, trip summaries, maintenance table; tires per § Tire Data Precedence |
| `trips-safety` | Trips & Safety | Historical trips and safety events (hard braking, speeding, collision detection) | Safety events table from `main_api`, sorted by timestamp, paginated |
| `diagnostics` | Diagnostics | On-demand and passive diagnostic trouble codes (DTCs) with freeze-frame data | DTC table, SOVD routine results; owned by `2026-09-29-dtc-clear-and-injection-truth-model` spec |
| `service-recalls` | Service, Recalls & Warranty | Service history, open recalls, maintenance recommendations, and warranty coverage | DMS repair orders, Fleet Intelligence recall and coverage routes (ADP recall views, DMS warranty terms), maintenance alerts, open groundings |
| `commands` | Remote Commands | On-demand vehicle commands (schedule service, send test message) and live polling of vehicle state | Vehicle state from cache, Remote Commands panel, polling at 5s cadence |
| `details` | Vehicle Details | Enrollment status, OEM-specific data, Connection type, Connected Services card, campaign collection details | Vehicle record, enrollment state, data-source field, CS telemetry metadata |
| `simulation` | Simulation | Vehicle simulator controls (Start/Stop Agent), trip simulator, and log viewers | Simulation API, FWE logs, simulator logs; disabled for offboard vehicles and read-only personas |

<!-- verify: ls modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/tabs/*.tsx | wc -l -->

## Header & Action Bar

The page header is persistent across all tabs and contains:

- **Identity block**: Make/model/year, VIN, plate, fleet name, driver (linked to `/drivers/:id`), and the source line (§ Source Line Derivation below; it replaced the data-source badge)
- **Status line**: the connection badge (`deriveLiveState`). A Live or "Live, off duty" car adds one unified "Last seen" timestamp, the most recent of `vehicleData.lastSeenAt`, `vehicleData.lastConnectedAt`, or telemetry `refreshedAt`; a history-only car shows an info popover (`HISTORY_ONLY_INFO`) instead, and "Last trip ended <date>" when its newest trip's end time is known (`VehicleStatusLine` in `VehicleDetailHeader.tsx`)
- **Attention row**: Horizontal band showing up to four status pills in order:
  - Critical and high fault counts (if either is above 0; `computeAttentionItems`)
  - Open recalls count (from the Fleet Intelligence recall route for the VIN)
  - Telemetry collection status: "Telemetry not being collected" or "Couldn't verify telemetry campaign", only for a car on the FleetWise path (§ Campaign pill logic below)
  - Maintenance due within N days (from preventive maintenance schedule)
- **Action bar**: Primary action "Schedule Service", secondary "Send Command" (opens Remote Commands tab), overflow menu with "Edit vehicle", "Move fleet", "Unenroll"

Write affordances (Schedule Service, Send Command, overflow actions) render only for:
- `platform-admin` (any fleet), OR
- `fleet-operator` whose `custom:fleetIds` includes the vehicle's fleet

Read-only personas (`fleet-viewer`, `dispatcher`, `guest`, drivers) see zero write affordances anywhere on the page.

<!-- verify: grep -n "canMutateEnrollment\|platform-admin\|fleet-operator" modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/VehicleDetailView.tsx | head -3 -->

## Legacy Tab Deep Links

The page supports deep links via `?tab=<legacy_value>` query parameter for backward compatibility. These are redirected to the new tab IDs:

| Legacy `?tab=` value | Redirects to | Status |
|-----|-----|--------|
| `overview` | `overview` | Unchanged |
| `trips` | `trips-safety` | Consolidated |
| `diagnostics` | `diagnostics` | Unchanged |
| `maintenance` | `service-recalls` | Consolidated into new tab |
| `recalls` | `service-recalls` | Consolidated into new tab |
| `warranty` | `service-recalls` | Consolidated into new tab (fixed: honesty update in Phase A) |
| `commands` | `commands` | Unchanged |
| `campaigns` | `details` | Renamed |
| `logs` | `simulation` | Renamed |
| `dtcs` | `diagnostics` | Added (maps to unchanged tab) |

The redirect mapping is implemented in `VehicleDetailView.tsx` via a `LEGACY_TAB_REDIRECTS` table that the `URLSearchParams` reader on mount consults to rewrite the URL via `history.replaceState`.

<!-- verify: grep -n "LEGACY_TAB_REDIRECTS\|?tab=" modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/VehicleDetailView.tsx | head -5 -->

## Data Sources & Backend Routes

The vehicle detail page consumes data from multiple backend services; the routes are listed under § Backend routes.

### Source Line Derivation

The source line in the page header (spec `2026-10-22-vehicle-data-consistency` § D5) shows which data path the vehicle is actively using. It is derived from `vehicleStatus.ts` `deriveSourceLine()` and displayed in `VehicleDetailHeader.tsx`.

**Derivation logic** (priority order; all times checked against "now"):

1. **FleetWise message < 15 min old**: "Onboard device, live · FleetWise Edge agent"
2. **On-roster MQTT-Direct with message < 15 min old**: "Onboard device, live · Live simulator"
3. **Carmaker cloud feed**: "Carmaker cloud feed, last received <date>" (if messages exist) or "Carmaker cloud feed, nothing received yet" (if no messages)
4. **Any other onboard message** (older than 15 minutes, or an MQTT message from a car not on the roster, such as a manual MQTT Direct run): "Onboard device, last received <date> · [FleetWise Edge agent|Live simulator]"
5. **History-only** (no onboard message and not a cloud car): no source line shown. A failed roster read (`liveTier` null) also shows none, for any car

The 15-minute threshold is defined in `vehicleStatus.ts` as `FWE_THRESHOLD_MS = 15 * 60 * 1000` (constant `FWE_THRESHOLD_MS`). A missing or malformed roster answer (when `liveTier` is null) suppresses the source line entirely.

<!-- verify: grep -n "FWE_THRESHOLD_MS" modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/vehicleStatus.ts -->

**Campaign pill logic** (spec § D5 decision 7): "Telemetry not being collected" pill shows when ALL three conditions hold:

1. Vehicle has an active certificate (`hasCertificate === true`)
2. Vehicle is on FleetWise path: on-roster in `fwe` mode, OR off-roster with last onboard message tagged `'fleetwise'`
3. No RUNNING campaign covers the vehicle (its VIN, its fleet, or `all`), by the shared rule in `_lib/campaign_coverage.py` that the simulator's start check also uses

A failed coverage read shows "Couldn't verify telemetry campaign" instead, and only when conditions 1 and 2 hold.

<!-- verify: grep -n "showTelemetryPill" modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/vehicleStatus.ts -->

**For history-only vehicles**, the header's "History only" badge opens an info popover with `HISTORY_ONLY_INFO = "This vehicle isn't sending live data. Its values come from its recorded trips, service and health history, each shown with the date it was recorded. Live values and live actions need a vehicle that is sending live data."`

<!-- verify: grep -n "HISTORY_ONLY_INFO" modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/vehicleCapabilities.ts -->

### Connection Type

The "Connection type" field in the Details tab (spec `2026-10-22-vehicle-data-consistency` D5) classifies the vehicle's expected data source:

- **"Onboard device"**: `dataSource` is one of `ONBOARD_DATA_SOURCES` (the fleet expects an onboard device)
- **"Carmaker cloud feed"**: `dataSource` is one of `CLOUD_DATA_SOURCES` (including the legacy `cloud-oem1`)
- **"Connected Services"**: `dataSource` is `cs-meridian`
- Any other value is shown as it is; no value shows "—"

It is the car's expected type, not what has arrived; the source line says what arrived.

<!-- verify: grep -n "ONBOARD_DATA_SOURCES\|CLOUD_DATA_SOURCES" modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/tabs/DetailsTab.tsx -->

### Tire Data Precedence

The Overview tab's tire panel (`TirePanel` in `OverviewTab.tsx`) picks one source (spec `2026-10-22-vehicle-data-consistency` D3, Fix Groups 24 and 25):

1. **Latest telemetry** pressure (`tire_pressure_*` or the FleetWise names `tires*Pressure`) always wins; a wheel with no telemetry pressure takes the record's. Tread (`tires*TreadDepth`) shows only while the car shows live values (`liveState` is `live`). A "Live, off duty" car whose last telemetry is still there shows that pressure, the caption "Last known reading · <date>" and no tread.
2. With no telemetry pressure, for a car that isn't showing live values (history only, or "Live, off duty"), a **dated snapshot** (`vehicle.values.tires.positions` from `cms-{stage}-storage-vehicle-snapshot`) beats the record's undated pressure. The snapshot gives pressure and, where it has them, tread depths, with the caption "as of <date>".
3. Otherwise the **vehicle record's pressure** (`vehicle.tire_pressure_*`; the record carries no tread).

<!-- verify: grep -n -B2 -A6 'const preferSnapshot' modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/tabs/OverviewTab.tsx; grep -n 'hasTelemetryReading ||\|tiresFLTreadDepth\|snapshotTreadLine(snapshotTires' modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/tabs/OverviewTab.tsx -->

### Daily Vehicle Snapshot Row

The daily vehicle snapshot is written to `cms-{stage}-storage-vehicle-snapshot` (DynamoDB, on-demand, PITR, RETAIN) by the Lambda `cms-{stage}-vehicle-snapshot` (spec `2026-10-22-vehicle-data-consistency` § D2). It contains:

| Field | Type | Purpose |
|-------|------|---------|
| `vehicleId` | PK | Partition key |
| `vin` | string | Vehicle VIN |
| `schemaVersion` | number | Always 1 |
| `runDate` | ISO8601 | Date the snapshot job ran |
| `dataThrough` | ISO8601 | Last data date included (UTC) |
| `computedAt` | ISO8601 | Timestamp the snapshot was written |
| `dataSource` | string | The car record's `dataSource` (its expected type) |
| `odometer` | object | `{value, asOf, basis}` — startOdometerMi + Σ daily_usage miles |
| `batteryAge` | object | `{value, asOf, basis}`: days from `inServiceDate` to the newest ADP `energy_usage` row's date |
| `batteryHealth` | object | `{value, asOf, basis}`: state of health from the newest ADP `energy_usage` row (the row AVX's battery check reads) |
| `batteryCharge` | object | `{value, asOf, basis}`: end-of-day charge from the same row |
| `tires` | object | `{asOf, basis, positions.{FL,FR,RL,RR}.{treadDepthMm, pressurePsi, wearCategory, needsReplacement, asOf}}` |
| `service` | object | Open items (PM tasks overdue or due, plus open Fleet Intelligence service items) and completed work (ADP `service_records`, DMS repair orders, CMS service history) |
| `faults` | object | Fault summary from ADP `vehicle_fault_status_daily` |

All `{value, asOf, basis}` triplets use null value to indicate no data; null value always pairs with null `asOf`.

**Readers**: main_api `GET /api/v1/vehicles/{id}` (GetItem) and `GET /api/v1/vehicles` (BatchGetItem, for Avg. Mileage and Needs Service), the FI Lambda for the CS vehicle record, and the live planner (`planner_run.py` `_make_snapshot_fn`).

**Precedence on the page** (`main_api/vehicle_values.py`): for odometer, battery charge, health and age, a live or feed reading newer than the snapshot value's `asOf` (a date, read as the end of that UTC day) wins; otherwise the snapshot value, even when null; only a car with no snapshot item falls back to the vehicle record's undated `odometer`, `fuelLevel` and `batterySoh`. A failed snapshot read gives null values and `snapshotStatus: 'error'`.

**Screens**: Snapshot values appear only when there IS a reading; no placeholder values (0%, 0 mi, 100%). When no reading exists, the screen shows "No reading yet".

<!-- verify: grep -n "No reading yet" modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/tabs/OverviewTab.tsx; grep -n 'job.handler\|SnapshotScheduleRule' deployment/stacks/vehicle_snapshot_stack.py -->

### Backend routes

All routes use the existing fleet-scope authorization guard (deny with 403 if the caller's `custom:fleetIds` does not contain the vehicle's `fleetId`).

| Data | Route | Source | Notes |
|------|-------|--------|-------|
| Vehicle metadata | `GET /api/v1/vehicles/{vehicleId}` | DynamoDB `cms-{stage}-storage-vehicles`, the Redis live state, and `cms-{stage}-storage-vehicle-snapshot` | Core vehicle record (`lastSeenAt`, `lastConnectedAt`, `dataSource`), the source-line inputs (`liveTier`, `onboardLastMsgAt`, `onboardLastMsgSource`, `feedLastMsgAt`), and the values (see **Precedence on the page** above) |
| Safety events | `GET /api/v1/vehicles/{vehicleId}/safety-events?page=&limit=` | DynamoDB `cms-storage-safety-events` | Paginated by `page`/`limit` (no cursor); 50 items per page; ordered by timestamp descending; fleet-scope guard added Group 3 (Task 3.2b) |
| Recalls | `GET /api/v1/fleet-intelligence/vehicles/{vin}/recalls` | Fleet Intelligence Lambda's recall cache, built hourly from ADP's `adp_{stage}_fleet_recall` views (AVX spec `2026-10-05-fi-recall-warranty-stage-c`) | Every campaign that matches the vehicle, with match basis (CONFIRMED or POPULATION), `remedied`, the safety text verbatim, and the vehicle's open groundings; the page counts `remedied: false` rows as open. Only `available: true` may show "no open recalls"; a stale cache (over 26 hours), a VIN outside the managed cohort or a 503 leaves the count unknown. Replaced `GET /api/v1/vehicles/{vehicleId}/recalls` and `meridian_recalls.json` |
| Service history (ROs) | `GET /api/v1/service-history?vehicleId={vehicleId}` | DMS API (via `main_api` proxy when `DMS_API_ENDPOINT` is set) | Read-only; links each RO to DMS console via `dmsConsoleHost` |
| Warranty coverage | `GET /api/v1/fleet-intelligence/vehicles/{vin}/coverage` | Fleet Intelligence Lambda's warranty cache, from ADP's `warranty_coverage` view over DMS's warranty terms | One row per coverage group: end date, miles limit, miles to date and left, and whether it expires within 30 days. Replaced the earlier static "Warranty coverage available in DMS" fallback (stage C, D15) |
| AVX findings | `GET /api/v1/vehicles/{vehicleId}/findings` (CMS route) | DynamoDB table `vsa-{stage}-avx-findings`, index `by_vin` — read directly, NOT via AVX's own API | Tier 2 artifact (`computed_at`, `evidence[]`, confidence). AVX's `GET /findings/vehicle/{vin}` answers a CMS fleet operator 403/503, so `main_api` reads the table directly under CMS's own fleet-scope guard instead (spec D11/Task 5.3.alt; see `avx_findings.py` docstring and `docs/tech.md` "Findings on the CMS vehicle page") |

### Empty and Unavailable States

Every data surface that may be unavailable renders one of three honest states:

1. **Available & empty**: "No [items] for this vehicle. Checked: [source] at HH:MM" (e.g., "No safety events for this vehicle. Checked: `/api/v1/vehicles/{vin}/safety-events` at 14:22.")
2. **Available & populated**: Standard table or card rendering
3. **Unavailable**: "[Source] temporarily unavailable. Last check HH:MM" or "Unavailable" (never collapsed into "empty")

Honesty fixes in Phase A (spec `2026-09-30-cms-vehicle-detail-ia` § "Phase A decisions"):
- Recalls: "Recall data isn't available for this vehicle yet. Checked: no per-VIN recall source is wired." (removed hardcoded recall match)
- Warranty: surface deleted (hardcoded warranty vehicle list removed)

## Navigation & Component Structure

The page is split into seven tab components co-located in `vehicle-detail/tabs/`:

```
vehicle-detail/
├── VehicleDetailView.tsx                    # Container (identity, header, action bar, tab routing)
├── tabs/
│   ├── OverviewTab.tsx                      # Findings, status summary
│   ├── TripsSafetyTab.tsx                   # Safety events table
│   ├── DiagnosticsTab.tsx                   # Wrapper; mounts ./diagnostics/* (owned by separate spec)
│   ├── ServiceRecallsTab.tsx                # Service history, recalls, warranty
│   ├── CommandsTab.tsx                      # Remote commands + vehicle state polling
│   ├── DetailsTab.tsx                       # Vehicle details, enrollment, OEM panel, CS card, campaigns
│   └── SimulationTab.tsx                    # Simulator, log viewers (disabled for offboard & read-only)
├── ... [other components and utilities]
└── __tests__/                               # Tab and integration tests
```

Each tab component owns its data fetches, error handling, and empty-state rendering. The container manages `activeTab` state and legacy-tab redirection.

## Per-Persona Visibility

The vehicle detail page enforces role-based access and affordance visibility. All personas can read vehicle summary data, but write affordances and advanced features are role-gated:

| Persona | Read Access | Write Affordances | Simulation Tab |
|---------|-------------|-------------------|----------------|
| `platform-admin` | Full | Full (any fleet) | Enabled |
| `fleet-operator` (own fleet) | Full | Full | Enabled |
| `fleet-operator` (other fleet) | None (403) | N/A | N/A |
| `fleet-viewer` | Full | None | Disabled |
| `dispatcher` | Full | None | Disabled |
| `guest` | Full | None | Disabled |
| Driver | Own vehicle only | None | Disabled |

<!-- verify: grep -rln "canWrite\|canMutateEnrollment" modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/__tests__/ | wc -l -->

## Deployment & Configuration

No new environment variables are required for the vehicle detail page. Recalls and coverage come from the Fleet Intelligence routes above; their cache, refresh and failure states are in `services/fleet_intelligence/README.md` § "Recall and warranty views and groundings". (`main_api/meridian_recalls.py` and its bundled JSON were retired by AVX spec `2026-10-05-fi-recall-warranty-stage-c`.)

### Feature Flags

None. The page structure is always active.

### Staging Deploy

Phase A honesty fixes (2026-09-30) were deployed via `make ui-quick-deploy DEPLOYMENT_STAGE=staging`. Phase B backend routes were deployed via standard CDK stack updates (`make staging-deploy` or equivalent `cdk deploy`). No additional steps beyond standard deployment are required.

## Testing & Verification

- Unit tests cover tab rendering, persona-based affordance gating, and legacy-tab redirect logic
- Integration tests exercise each tab's data-fetch and empty-state rendering
- A live-verification test (gated behind `LIVE_TESTS=1`, `test_findings_proxy_live.py`) exercises AVX findings Tier 2 artifact consumption against real staging infrastructure
- Mutation tests confirm that every honesty-copy empty-state assertion fails when the property is broken
