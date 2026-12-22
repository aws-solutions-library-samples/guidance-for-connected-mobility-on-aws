# Vehicle detail page

The vehicle detail page shows one vehicle: its status, where its data comes from, its trips and safety
events, faults, service and recalls, costs, remote commands and setup. Fleet operators use it to check
on a car and act on it. Every panel says when its data is missing or couldn't be read, rather than
showing an empty or made-up value.

The page lives at `/vehicles/management/:vehicleId` in the fleet console.

## Tabs

| Tab (`?tab=` id) | Shows |
|---|---|
| Overview (`overview`) | Status summary, health findings, recent trips, maintenance alerts, tire panel, odometer and battery values |
| Trips & Safety (`trips-safety`) | Trips and safety events (hard braking, speeding, collisions), newest first, by page |
| Diagnostics (`diagnostics`) | Fault codes (DTCs) with freeze-frame data, diagnostic routines, and critical events |
| Service & Recalls (`service-recalls`) | Service history and repair orders, open recalls, warranty coverage, maintenance recommendations, groundings |
| Cost (`cost`) | Monthly maintenance cost and recorded cost actions |
| Remote Commands (`commands`) | Remote commands, the vehicle's last known state, and live vehicle state refreshed every 5 seconds |
| Details (`details`) | Connection type, connectivity, OEM1 enrollment panel, Connected Services card, campaigns |
| Simulation (`simulation`) | Start or stop the simulated FleetWise Edge agent, trip simulator, log viewers |

The Simulation tab appears only for an onboard vehicle and only to someone who can make changes to it.

<!-- verify: grep -n "VEHICLE_DETAIL_TAB_IDS" -A14 modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/tabRedirects.ts -->

## Header

The header stays in place on every tab. It has:

- **Identity:** make, model and year, VIN, plate, fleet, driver (linking to `/drivers/:id`), and the
  [source line](#source-line-derivation).
- **Status line:** a connection badge. A car that is Live or "Live, off duty" also shows "Last seen" (the
  latest of `lastSeenAt`, `lastConnectedAt` and the newest telemetry time). A history-only car shows an
  info popover instead, plus "Last trip ended <date>" when its newest trip's end time is known.
- **Attention row:** up to four pills, in this order:
  1. Critical and high fault counts.
  2. Open recalls, from the Fleet Intelligence recall route.
  3. "Telemetry not being collected" or "Couldn't verify telemetry campaign", for a car on the FleetWise
     path only ([how it's decided](#campaign-pill)).
  4. Maintenance items due within 14 days (overdue items count).
- **Actions menu:** Schedule service, Send remote command (opens Remote Commands), Move fleet, Unenroll,
  Start or Stop agent (onboard cars only), Edit vehicle. Items that don't apply are greyed out with the
  reason. Remote commands need a live car, and Unenroll is offered only for OEM1 vehicles.

## Who can change things

One rule decides who is offered changes anywhere on the page: a `platform-admin` (any vehicle) or a
`fleet-operator` whose `custom:fleetIds` includes the vehicle's fleet. Everyone else, including
`fleet-viewer`, `fleet-guest`, `dispatcher`, `product-engineer` alone and drivers, sees no Actions menu,
no Simulation tab and no other write controls.

| Persona | Can open the page | Can make changes | Simulation tab |
|---|---|---|---|
| `platform-admin` | Yes | Yes, any fleet | Yes, for onboard cars |
| `fleet-operator`, own fleet | Yes | Yes | Yes, for onboard cars |
| `fleet-operator`, other fleet | No (403) | — | — |
| `fleet-viewer` | Yes, any fleet | No | No |
| `fleet-guest` | Own fleets only | No | No |
| `dispatcher` | Yes | No | No |

Hiding a button isn't the security boundary: `main_api` refuses writes from read-only callers and for
vehicles outside the caller's fleets on its own.

<!-- verify: grep -n "export function canMutateEnrollment" -A4 modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/vehicleWriteGate.ts -->

## Where the data comes from

### Source line derivation

The source line in the header says which data path the vehicle is actually using. `deriveSourceLine()`
in `vehicleStatus.ts` picks the first rule that fits ("recent" means within the last 15 minutes):

1. A recent FleetWise message: "Onboard device, live · FleetWise Edge agent".
2. A recent message from an MQTT Direct car on the live roster: "Onboard device, live · Live simulator".
3. A carmaker cloud feed car: "Carmaker cloud feed, last received <date>", or "Carmaker cloud feed,
   nothing received yet".
4. Any older onboard message, or an MQTT message from a car not on the roster (such as a manual MQTT
   Direct run): "Onboard device, last received <date> · FleetWise Edge agent" or "· Live simulator".
5. No onboard message and not a cloud car (history only): no source line.

If the roster can't be read (`liveTier` is null), no source line is shown for any car. The 15 minutes is
`FWE_THRESHOLD_MS = 15 * 60 * 1000`.

<!-- verify: grep -n "FWE_THRESHOLD_MS" modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/vehicleStatus.ts -->

### Campaign pill

"Telemetry not being collected" shows when all three hold:

1. The vehicle has an active certificate (`hasCertificate === true`).
2. It is on the FleetWise path: on the roster in `fwe` mode, or off the roster with its last onboard
   message tagged `fleetwise`.
3. No running campaign covers it (its VIN, its fleet, or `all`). This is the same coverage rule the
   simulator's start check uses.

If the coverage check fails, "Couldn't verify telemetry campaign" shows instead, when 1 and 2 hold.

<!-- verify: grep -n "showTelemetryPill" modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/vehicleStatus.ts -->

### History-only vehicles

A car that isn't sending live data gets a "History only" badge. Its popover says: "This vehicle isn't
sending live data. Its values come from its recorded trips, service and health history, each shown with
the date it was recorded. Live values and live actions need a vehicle that is sending live data."

<!-- verify: grep -n "HISTORY_ONLY_INFO" modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/vehicleCapabilities.ts -->

### Connection type

The Details tab's "Connection type" is what kind of data source the vehicle is expected to have, from
its `dataSource`. The source line says what has actually arrived.

- **Onboard device:** `dataSource` is in `ONBOARD_DATA_SOURCES`.
- **Carmaker cloud feed:** `dataSource` is in `CLOUD_DATA_SOURCES` (including the older `cloud-oem1`).
- **Connected Services:** `dataSource` is `cs-meridian`.
- Any other value is shown as is; no value shows "—".

<!-- verify: grep -n "ONBOARD_DATA_SOURCES\|CLOUD_DATA_SOURCES" modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/tabs/DetailsTab.tsx -->

### Tires

The Overview tire panel uses one source per wheel, in this order:

1. **Latest telemetry pressure** (`tire_pressure_*`, or the FleetWise names `tires*Pressure`) always
   wins. Tread depth (`tires*TreadDepth`) shows only while the car is live. A "Live, off duty" car with
   telemetry still on hand shows that pressure, captioned "Last known reading · <date>", with no tread.
2. With no telemetry pressure, for a car that isn't live, the **daily snapshot** beats the vehicle
   record. It gives pressure and, where known, tread depth, captioned "as of <date>".
3. Otherwise the **vehicle record's pressure** (`tire_pressure_*`; the record has no tread).

<!-- verify: grep -n -B2 -A6 'const preferSnapshot' modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/tabs/OverviewTab.tsx -->

### Odometer and battery

Odometer, battery charge, battery health and battery age come from the newer of two places: a live or
feed reading, or the [daily snapshot](#daily-vehicle-snapshot-row). A live reading wins only if it is
newer than the end of the snapshot value's date (UTC). A car with no snapshot falls back to the vehicle
record's undated `odometer`, `fuelLevel` and `batterySoh`. The rule is in `main_api/vehicle_values.py`.

The page never shows a placeholder such as 0%, 0 mi or 100%. With no reading it shows "No reading yet".

<!-- verify: grep -n "No reading yet" modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/tabs/OverviewTab.tsx -->

## Empty and unavailable

Every panel that can fail shows one of three states, and never mixes them up:

1. **Checked, nothing there:** "No <items> for this vehicle. Checked <source> at <time>." For example,
   "No safety events for this vehicle. Checked … at 14:22."
2. **Checked, data found:** the table or card.
3. **Couldn't check:** "Unavailable", with the reason or the time of the last check. Never shown as
   empty.

Recalls follow the same rule: the page says "no open recalls" only when the recall route answers
`available: true`.

## Reference

### Backend routes

Every route checks the caller's fleet scope and answers 403 when the vehicle's `fleetId` isn't in the
caller's `custom:fleetIds`. `platform-admin` and `fleet-viewer` aren't limited by fleet.

| Data | Route | Source | Notes |
|---|---|---|---|
| Vehicle | `GET /api/v1/vehicles/{vehicleId}` | `cms-<stage>-storage-vehicles`, Redis live state, `cms-<stage>-storage-vehicle-snapshot` | The record (`lastSeenAt`, `lastConnectedAt`, `dataSource`), the source-line inputs (`liveTier`, `onboardLastMsgAt`, `onboardLastMsgSource`, `feedLastMsgAt`) and the values described above. A failed snapshot read gives null values and `snapshotStatus: 'error'`. |
| Safety events | `GET /api/v1/vehicles/{vehicleId}/safety-events?page=&limit=` | safety events table (`SAFETY_EVENTS_TABLE_NAME`) | Pages by `page` and `limit` (default 20, max 100); newest first |
| Recalls | `GET /api/v1/fleet-intelligence/vehicles/{vin}/recalls` | Fleet Intelligence recall cache, refreshed hourly from ADP's `adp_<stage>_fleet_recall` views | Each matching campaign with its match basis (`CONFIRMED` or `POPULATION`), `remedied`, the safety text word for word, and the vehicle's open groundings. Rows with `remedied: false` count as open. A cache over 26 hours old, a VIN outside the managed cohort, or a 503 leaves the count unknown. |
| Warranty coverage | `GET /api/v1/fleet-intelligence/vehicles/{vin}/coverage` | Fleet Intelligence warranty cache, from ADP's `warranty_coverage` view over DMS warranty terms | One row per coverage group: end date, mileage limit, miles used and left, and whether it ends within 30 days |
| Service history | `GET /api/v1/service-history?vehicleId={vehicleId}` | DMS repair orders through `main_api` when `DMS_API_ENDPOINT` is set; otherwise CMS service history | Read-only; repair orders link to the DMS console |
| Health findings | `GET /api/v1/vehicles/{vehicleId}/findings` | DynamoDB `vsa-<stage>-avx-findings`, index `by_vin` | Written by the AVX scheduled health agent, with `computed_at`, `evidence[]` and confidence. `main_api` reads the table itself under CMS's fleet-scope check, because AVX's own findings API refuses CMS fleet operators (see the `avx_findings.py` docstring). |

The recall and coverage caches, refresh schedule and alarms are described in
[`services/fleet_intelligence/README.md`](../../services/fleet_intelligence/README.md) (section "Recall
and warranty views and groundings"). The page needs no extra environment variables or feature flags.

### Daily vehicle snapshot row

Lambda `cms-<stage>-vehicle-snapshot` writes one row per managed vehicle each day at 07:30 UTC to
`cms-<stage>-storage-vehicle-snapshot` (DynamoDB, on demand, point-in-time recovery, retained on stack
delete). The schedule rule is created disabled; deploy with
`-c vehicle_snapshot_schedule_enabled=true` to turn it on. It is on in staging.

| Field | Type | Contents |
|---|---|---|
| `vehicleId` | key | Partition key |
| `vin` | string | VIN |
| `schemaVersion` | number | Always 1 |
| `runDate` | date | When the job ran |
| `dataThrough` | date | Last day of data included (UTC) |
| `computedAt` | timestamp | When the row was written |
| `dataSource` | string | The vehicle record's `dataSource` (its expected type) |
| `odometer` | `{value, asOf, basis}` | Starting odometer plus the sum of ADP `daily_usage` miles |
| `batteryAge` | `{value, asOf, basis}` | Days from `inServiceDate` to the newest ADP `energy_usage` row |
| `batteryHealth` | `{value, asOf, basis}` | State of health from the newest `energy_usage` row (the row AVX's battery check reads) |
| `batteryCharge` | `{value, asOf, basis}` | End-of-day charge from the same row |
| `tires` | object | `{asOf, basis, positions.{FL,FR,RL,RR}.{treadDepthMm, pressurePsi, wearCategory, needsReplacement, asOf}}` |
| `service` | object | Open items (preventive maintenance overdue or due, open Fleet Intelligence service items) and completed work (ADP `service_records`, DMS repair orders, CMS service history) |
| `faults` | object | Fault summary from ADP `vehicle_fault_status_daily` |

In every `{value, asOf, basis}`, a null `value` means no data and always comes with a null `asOf`.

Readers: `main_api` `GET /api/v1/vehicles/{id}` (GetItem) and `GET /api/v1/vehicles` (BatchGetItem, for
Avg. Mileage and Needs Service), the Fleet Intelligence Lambda for the Connected Services vehicle record,
and the live-tier planner (`planner_run.py` `_make_snapshot_fn`).

<!-- verify: grep -n 'job.handler\|SnapshotScheduleRule\|vehicle_snapshot_schedule_enabled' deployment/stacks/vehicle_snapshot_stack.py -->

### Old `?tab=` links

Links with an old `?tab=` value still open the right tab. `resolveTabParam()` in `tabRedirects.ts` maps
them through `LEGACY_TAB_REDIRECTS`, and `rewriteTabParam()` updates the address bar with
`history.replaceState`. An unknown value, or a tab this caller can't see, opens Overview.

| Old value | Opens |
|---|---|
| `overview`, `diagnostics`, `commands` | same tab |
| `trips` | `trips-safety` |
| `dtcs` | `diagnostics` |
| `maintenance`, `recalls`, `warranty` | `service-recalls` |
| `cost`, `costs` | `cost` |
| `campaigns` | `details` |
| `logs` | `simulation` |

<!-- verify: grep -n "LEGACY_TAB_REDIRECTS" -A14 modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/tabRedirects.ts -->

### Code layout

```
vehicle-detail/
├── VehicleDetailView.tsx      # page: header, actions, tab routing, the write rule
├── VehicleDetailHeader.tsx    # identity, status line, attention row, Actions menu
├── vehicleStatus.ts           # live state, source line, campaign pill
├── vehicleCapabilities.ts     # what the page offers, from fleet type, live state and role
├── vehicleWriteGate.ts        # canMutateEnrollment
├── tabRedirects.ts            # tab ids and old ?tab= values
├── tabs/                      # one component per tab; each fetches its own data and shows its own empty states
└── __tests__/
```

The Cost tab's component is also served at `/vehicles/:vehicleId/costs`.

### Tests

- Unit tests cover each tab, the persona rules for write controls, and the `?tab=` redirects.
- Each tab has tests for its data fetch and its empty and unavailable states. Each empty-state assertion
  was checked by breaking the property it guards and confirming the test fails.
- `main_api/test_findings_proxy_live.py` reads health findings from real staging infrastructure. It runs
  only with `LIVE_TESTS=1`.

### Known gap

The page's write rule and `main_api` don't treat every group the same way. `main_api` treats only
`fleet-viewer` and `fleet-guest` as read-only, so `dispatcher`, `product-engineer` and `connect-agent`
users are refused writes today only because the staging accounts in those groups also hold
`fleet-viewer`.
