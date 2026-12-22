# CMS UI — Navigation & Data Architecture

**Date:** March 2026 | **Status:** Active
**Last updated:** 2026-07-17 — added dispatcher persona nav branch
(spec `.kiro/specs/2026-07-17-cms-dispatcher-persona-nav-scope/`)

---

## Persona-based nav branches (App.tsx SideNavigation)

The sidebar is persona-gated via booleans from `useUserRole()`. Three
mutually-exclusive branches, evaluated top-down:

| Order | Branch | Predicate | Items rendered |
|---|---|---|---|
| 1 | **Pure dispatcher** | `isDispatcher && !isAdmin && !isOperator && !isEngineer && !isConnectAgent` | Vehicles, Fleet Map, Fleets, Drivers, Service, Safety (6 items, no dividers, no Settings) |
| 2 | **Pure engineer** | `isEngineer && !isOperator && !isAdmin` | Fleets, Vehicles, Fleet Map, Drivers → Engineering Insights, Digital Thread → Data Processing → Settings |
| 3 | **Fallback (everyone else)** | else | Full nav with sub-block gates on `!isConnectAgent \|\| isAdmin \|\| canWrite`, `canWrite`, `isAdmin`, `isConnectAgent \|\| isAdmin`, `isEngineer \|\| isAdmin` |

The dispatcher branch is a POSITIVE assertion of what a dispatcher-only
user sees — an intentional deviation from the fallback branch's more
permissive "everyone except Connect agents" gate. It targets the prod
demo persona `kevin.dispatch@example.com` (in the `dispatcher` Cognito
group ONLY) without weakening any other persona's access.

Dispatcher backend behaviour (`main_api/index.py`):
- `is_admin` = false (dispatcher not in `platform-admin`)
- `is_viewer` = false (dispatcher not in `fleet-viewer`)
- `user_fleet_ids` = empty (no `custom:fleetIds` claim on the demo account)
- `get_allowed_vehicle_ids()` returns `None` (no filter) via the
  `is_admin or not user_fleet_ids` gate — dispatcher gets cross-fleet
  READ access.
- Admin-only mutations (`/api/v1/users`, driver-users, OEM1 admin
  handlers) 403 dispatcher — expected.

Websocket handler (`services/websocket/lambda/websocket_handler.py`):
- Dispatcher is NOT admin → cannot request `fleetId=*` all-fleet stream.
- Must supply a specific `fleetId`. With empty `custom:fleetIds` the
  membership check skips and the connection succeeds for any requested
  fleet.

---

## 1. Navigation Hierarchy

Current shape, as shipped by spec `2026-09-02-cms-fleet-intelligence-v1` § D5 (T5.4): four
labelled sections, and **fleet is no longer a nav item** — it is an ambient filter in the nav
header (`components/fleet-filter/`), because fleet is already CMS's authorization scope
(`custom:fleetIds`) and a nav item duplicated it. Fleet management remains reachable via the
filter's Manage affordance.

Route paths did **not** change with the relabelling: `/fleet-costs`, `/fleet-rebalancing` and
`/charging` are still the paths behind CPM, Rebalancing and Charging. The Cost section's link to
`/charging` reads "Charging" (it read "Energy" until spec `2026-10-27-fi-energy-tab`); Fleet
Intelligence energy is the Energy tab on `/fleet-costs` (`?tab=energy`), with no nav entry of its
own. (The Rebalancing link was
labelled "Deadhead" until 2026-10-02; it now matches the page title, issue
`2026-10-02-fi-dead-controls-and-overclaiming-copy`.)

```
┌─────────────────────────────────────────────────┐
│  Fleet Intelligence                              │
├─────────────────────────────────────────────────┤
│  [Fleet filter: ambient selector + Manage]       │
├─────────────────────────────────────────────────┤
│  Operations                                      │
│    Vehicles          → Vehicle inventory, detail, telemetry, trips
│    Fleet Map         → Live map: vehicles, geofences, heatmaps
│    Drivers           → Driver profiles, assignments, behavior scoring
│    Service           → Maintenance, recalls, telemetry-driven alerts
│    Rebalancing       → utilization, demand forecast, move recommendations (rental fleets)
│  Cost                                            │
│    CPM               → (was Costs) cost per mile, incl. per-model breakdown
│    Charging          → CMS charging-session records (`/charging`)
│    Subscriptions     → Data source subscriptions (write access)
│  Compliance                                      │
│    Safety            → Safety events, driver incidents, geofences
│    Recalls & Coverage→ Recalls, warranty claims, coverage
│    PM Compliance     → Preventive-maintenance schedules and compliance
│  Assets                                          │
│    Lifecycle         → Sell-timing / replacement analysis
│    Data Collection Campaigns → FleetWise data-collection campaigns
│  ─────────────────
│  User Management     → Admin: users, roles, fleet access
│  Simulation          → Admin: telemetry simulation
│  Data Processing     → Admin: Flink apps, signal catalog
│  System Monitoring   → Admin: system health
│  Settings            → Admin: configuration
└─────────────────────────────────────────────────┘
```

**System Monitoring** (`/system-monitoring`, admin) has six tabs: Status Overview, Connected Devices,
Message Analytics, Rules & Processing, Diagnostics & Logging and OTA Updates.
<!-- verify: grep -n "label: '" modules/cms_ui/source/frontend/src/components/system-monitoring/SystemMonitoringView.tsx -->
Five IoT list screens are hidden (no nav entry, route or tab; their old URLs show Page not found):
topics, subscriptions, alarms, users and policies. No backend serves them: the IoT API function isn't behind API Gateway. Their components stay in
`components/iot/`; an endpoint for any of them would have to sit behind the Cognito authorizer before the screen comes back.
<!-- verify: grep -n -A16 'const HIDDEN_PATHS = \[' modules/cms_ui/source/frontend/src/__tests__/systemMonitoringHidden.test.tsx; grep -rn 'iot_api_function' deployment/stacks/ -->

---

## 2. Page Definitions & Data Sources

### Fleets (`/fleets`)
**Purpose:** Create, manage, and monitor vehicle fleets
**Data sources:**
- DynamoDB: `cms-<stage>-storage-fleets`, `cms-<stage>-storage-fleet-enrollment`
- Redis: fleet-level aggregated state
**Status:** ✅ Live with real data

### Vehicles (`/vehicles`, `/vehicles/:vehicleId`)
**Purpose:** Vehicle inventory, individual vehicle detail with telemetry, trips, recalls
**Data sources:**
- DynamoDB: `cms-<stage>-storage-vehicles`
- Redis: real-time vehicle state (telemetry signals)
- Telemetry: `cms-telemetry-preprocessed` → Redis via Flink
**Tabs:** Overview | Trips | Safety | Maintenance | Campaigns | Recalls | Commands | Logs
**Status:** ✅ Live with real telemetry data

### Drivers (`/drivers`)
**Purpose:** Driver profiles, fleet assignments, behavior scoring
**Data sources:**
- DynamoDB: `cms-<stage>-storage-drivers`
- Telemetry-derived: hard braking, acceleration, speeding events
**Status:** 🟡 Stubbed — needs telemetry-driven behavior scoring

### Energy (tab on `/fleet-costs`, `?tab=energy`) and Charging (`/charging`)
**As built (spec `2026-10-27-fi-energy-tab`):** the Energy tab on Cost per mile reads
`GET /api/v1/fleet-intelligence/energy`: kWh, energy cost, cost per kWh and the depot vs public
split for the scope, each fleet and each vehicle, for the Cost Breakdown's month, with ADP's
energy outlier flag. Source: ADP `fleet_cost.vehicle_energy_monthly` over `fleet_cost_events`,
never CMS's charging-sessions table. The Charging page (`/charging`, `ChargingView.tsx`) lists
CMS's own charging sessions. The plan below predates both and is kept for history.

**Purpose (original plan):** Fuel and EV charging operations, efficiency monitoring
**Data sources:**
- Telemetry-derived (automatic):
  - ICE: `fuelLevel` signal deltas + `odometer` → fuel consumption (gallons), fuel efficiency (MPG)
  - EV: `batterySoC` deltas → energy consumption (kWh), charging sessions, charge rate
  - Both: cost per mile (fuel or energy)
- External (CSV upload / future API):
  - Fuel card transactions (WEX, Comdata, FleetCor)
  - EV charging sessions (ChargePoint, EVgo)
  - Grid pricing data for charge schedule optimization
**Views:**
- Fleet energy overview: total fuel spend, total charging spend, avg MPG, avg kWh/mile
- Vehicle energy detail: per-vehicle fuel/charging history, efficiency trends
- ICE vs EV comparison: cost per mile by fuel type, by route
- Charge scheduling (EV): current schedule, grid pricing overlay, optimization recommendations
- Fuel efficiency alerts: vehicles with declining MPG, excessive idle
**Feeds into:** Costs (fuel spend, charging spend, energy cost per mile)
**Status:** 🟢 Energy tab wired to ADP (above); the plan's ICE, charge-scheduling and efficiency-alert views are not built.

### Service (`/service`)
**Purpose:** Maintenance operations, recall management, telemetry-driven alerts
**Data sources:**
- Telemetry-derived (automatic):
  - Brake wear: derived from hard braking frequency + mileage
  - Tire health: from tire pressure signals + predictive maintenance model
  - Oil life: estimated from engine hours + mileage
  - Battery health (EV): from SoH degradation curves
  - DTC codes: from telemetry diagnostic signals
- Maintenance history: DynamoDB (service records, work orders)
- Predictive maintenance: alerts from `guidance-for-predictive-maintenance` pipeline
**Views:**
- Service dashboard: KPI tiles (in service, expenses, PM compliance, active recalls)
- Scheduled maintenance: upcoming appointments, overdue items
- Recall management: on Recalls & Coverage (`/warranty`) since AVX spec `2026-10-05-fi-recall-warranty-stage-c`; recalls come from ADP's `fleet_recall` views (the Meridian catalog, VIN matching, CONFIRMED from fault codes, remedy from service records)
- Telemetry alerts: real-time maintenance alerts from vehicle signals
- Service history: past work orders per vehicle
**Feeds into:** Costs (maintenance spend, recall service costs), Warranty (completed repairs → eligibility check)
**Status:** 🟡 Partially stubbed — has UI but all mock data.

### Safety (`/safety`)
**Purpose:** Safety events, driver incidents, geofence violations
**Data sources:**
- Telemetry-derived: hard braking, rapid acceleration, speeding, lane departure
- Flink SafetyProcessor: `cms-telemetry-safety` topic → DynamoDB
- Geofence events: the critical-event engine (Flink) evaluates positions against the fences in
  `cms-{stage}-storage-geofences` and writes enter, exit, dwell, speeding and missed-arrival episodes,
  plus vehicle-moved episodes (no fence needed), to `cms-{stage}-critical-events`. The
  `/geofence-events` page reads them through `GET /api/v1/geofence-events?window=24h|7d&status=open|all`,
  scoped to the caller's fleets. The older `GeofenceProcessor` Flink app is removed; the
  `geofence_*` rows it wrote to the safety-events table are reached from the page's "Earlier events"
  link (`/alerts/safety?eventType=geofence_*`). See
  [architecture/critical-events-engine.md](architecture/critical-events-engine.md#geofence-rules).
**Status:** 🟡 Stubbed — SafetyProcessor exists but events not flowing to UI consistently

### Recalls & Coverage (`/warranty`)
**Purpose:** Recalls, warranty claims and coverage for the fleet
**Data sources:**
- Recalls: ADP's `fleet_recall` views, read hourly into the Fleet Intelligence recall cache
- Warranty terms and eligibility: DMS (`warranty_terms` and the nightly candidates job's `warranty_candidates`), read from the DMS lake
- Claims: DMS (`Draft → Validated → Submitted → Paid | Rejected`); DMS files and pays them
**Views:**
- Recalls tab: per campaign, CONFIRMED and POPULATION vehicles, remedied, grounded, awaiting decision, and the safety text
- Warranty tab: DMS's claims and open candidates on the fleet's vehicles
- Recommendations tab: the Action Queue's recall, warranty and vehicle-health items
- Overview tiles: recall completion; warranty recovered year to date and by month, and vehicles whose coverage expires within 30 days
**Feeds into:** Costs (warranty recoveries as negative cost line item)
**Status:** 🟢 Wired to live routes. Since AVX spec `2026-10-05-fi-recall-warranty-stage-c` the page is
**Recalls & Coverage** (`/warranty`): its Recalls and Warranty tabs read the Fleet Intelligence API
(`/recalls` and `/warranty/claims`), with claims and candidates from DMS, and its
Recommendations tab is the Action Queue's recall, warranty and vehicle-health items.
`/api/v1/warranty-claims` and `cms-{stage}-storage-warranty-claims` were retired (2026-10-14):
eligibility *detection* is DMS's nightly candidates job, AVX's recall and warranty agent drafts a
claim recommendation from each candidate, the operator approves it in CMS, and DMS files and pays it. Corrected 2026-09-03: this line read "UI
built with mock data", which was stale. **T6.1 named two stale status claims (Costs,
Rebalancing); this was a third of the same class** — recorded so the count is not trusted over
the check. Values carry a `<ProvenanceBadge>`, which renders nothing for `simulated` because all CMS data is simulated.

### Costs (`/fleet-costs`)
**Purpose:** Total cost of ownership — the financial intelligence layer
**Data sources — aggregated from all other domains:**

| Cost Category | Source Page | Data Flow |
|---|---|---|
| Fuel spend | Energy | Telemetry-derived fuel consumption × $/gallon |
| EV charging | Energy | Telemetry-derived kWh × $/kWh or charging session data |
| Maintenance | Service | Work order costs, parts, labor |
| Recall costs | Service | Recall service costs + revenue loss from grounded vehicles |
| Warranty recovery | Warranty | Claim payments (negative cost) |
| Insurance | External | CSV upload or manual entry |
| Depreciation | External | Age/mileage curves or market-based (Manheim/KBB) |
| Transfer costs | Rebalancing | Vehicle move costs (distance × $/mile + driver time) |
| Idle costs | Energy | Telemetry-derived idle time × fuel burn rate |
| Toll costs | External | CSV upload (PrePass, Bestpass) |

**Views:**
- TCO dashboard: KPI tiles, cost trend, cost breakdown by category
- Cost outliers: vehicles/routes/drivers above fleet average
- Lifecycle: buy/sell/hold recommendations, residual value tracking
- Action queue (`/fleet-costs/actions`, "Cost Recommendations"): the AVX cost agent's
  recommendations through `/api/v1/fleet-intelligence/actions` (feature `cost`), with approve,
  override and decline. Cost actions are operator-only: no auto-approval rule can approve one
  (updated 2026-10-08; see the root README's Action Queue entry).
- Agent feed: no source yet; the panel says it isn't connected.
**Status:** 🟢 Wired to live routes: cost figures over ADP's cost views, recorded cost actions over the `cost-actions` table. CPM reads
`/api/v1/fleet-intelligence/cpm` (per-model / per-OEM / per-fleet / per-vehicle). **Updated 2026-10-08 (AVX spec
`2026-10-02-fi-cost-stage-b`):** the other panels read `/api/v1/fleet-intelligence/cost`,
`/cpm/outliers` (built from ADP's `fleet_cost` views) and `/cost-actions` (the recorded cost
actions), all scoped to the caller's fleets; `/api/v1/tco/*` and the `vehicle_costs` table are gone, so the rest of this
paragraph describes the earlier state. Those routes followed the account, not the
top-nav fleet: every fleet for an account that sees all fleets ("All fleets: not filtered by
fleet"), the account's own fleets otherwise ("Your fleets: not filtered by the selected fleet"),
read by key rather than by scan (issue `2026-10-05-tco-rebalancing-routes-unscoped`). Corrected 2026-09-03: this line read
"UI built with mock data", which was stale — the mock-data era ended when those routes landed.
Values carry a `<ProvenanceBadge>`, which renders nothing for `simulated` because all CMS data
is simulated (issues/2026-10-01-cms-ig-capture-defects/).

### Rebalancing (`/fleet-rebalancing`)
**Purpose:** put a rental fleet's cars where next week's demand is (AVX spec
`2026-10-06-fi-rebalancing-stage-e`)
**Data sources:**
- ADP `adp_{stage}_fleet_rebalance` views (utilization, the demand forecast 7 or 30 days ahead <!-- verify: grep -n '_DEMAND_DAYS = ' services/fleet_intelligence/rebalance_source.py -->, surplus and
  deficit locations, move outcomes), read once a day at 06:40 UTC by the Fleet Intelligence Lambda
  into a cache (`refresh-rebalance-cache`)
  <!-- verify: grep -n 'Schedule.cron(minute="40", hour="6")' deployment/stacks/ui_stack.py -->
- CMS `cms-{stage}-storage-fleet-locations` (the fleet's locations) and
  `cms-{stage}-storage-vehicle-moves` (move records), read directly
- AVX's rebalancing agent (06:00 UTC): move recommendations in the Action Queue
  <!-- verify: grep -n "component: 'rebalance'" infrastructure/lib/vsa-tier2-stack.ts  (AVX repo) -->
**Views:** KPI tiles, a utilization chart and a location table, then the tabs Supply-Demand Map,
Demand Forecast, Rebalance Actions, Vehicle Availability, Agent Activity and Rebalance History.
The Action Queue for moves is `/fleet-rebalancing/actions`; the vehicle page shows each car's
location and its moves.
**Fleet kinds:** the fleet record's `fleetType` decides. `rental` gets every view. Depot fleets
(`delivery`, `field`, `public`) get trip-based utilization, with "Demand
forecasts and moves apply to rental and car-share fleets." in place of the forecast and move tabs.
**Feeds into:** the overview's utilization tile, and the Action Queue
**Status:** ✅ The KPI tiles, chart, table, map and the Demand Forecast, Vehicle Availability and
Rebalance History tabs read the fleet-scoped routes `/api/v1/fleet-intelligence/locations`,
`/utilization`, `/demand`, `/gaps` and `/moves`
(`services/fleet_intelligence/docs/fi-rebalancing-api.md`); the Rebalance Actions and Agent
Activity tabs read the Action Queue (`/api/v1/fleet-intelligence/actions`, main_api). A missing or stale figure (cache older
than 26 hours <!-- verify: grep -n 'REBALANCE_MAX_AGE_SECONDS =' services/fleet_intelligence/rebalance_source.py -->) reads
"Unavailable" with its reason, never 0. The old `/api/v1/rebalancing/locations`
route is retired (task 7.4), and the `location-snapshots` table it read was removed from the storage
stack on 2026-10-26 (task 7.6).

---

### Display units

Storage is metric: trips store km and km/h (the Flink TripProcessor's units, and every trip seed
script since 2026-10-01), live speed is km/h, geofence radii are km. Screens show miles and mph.
All distance and speed text comes from `src/utils/units.ts`; each formatter is named for its
input unit (`formatDistanceKm`, `formatSpeedKmh`, and `formatMiles` for values stored in miles:
vehicle odometer and mileage, warranty miles, PM mileage intervals). Stored trip values that are
impossible (an average above the max, or a distance faster than 250 km/h over the trip) show as
"—" (`src/utils/tripSpeed.ts`). `src/utils/__tests__/units-guard.test.ts` fails if a screen
appends a unit to a number itself. See `issues/2026-10-01-cms-ig-capture-defects/`.

## 3. Data Flow Architecture

```
TELEMETRY PIPELINE (existing, real data flowing)
cms-telemetry-preprocessed
    │
    ├── EventDrivenTelemetryProcessor (Flink) → existing routing
    │   ├── cms-telemetry-trips        → Trips tab on vehicle detail
    │   ├── cms-telemetry-safety       → Safety page
    │   ├── cms-telemetry-maintenance  → Service page alerts
    │   └── Redis vehicle state        → All pages (real-time)
    │
    ├── CostProcessor (Flink) → NEW
    │   ├── Derives: fuel consumption, EV energy, idle cost, cost/mile
    │   ├── Writes: S3 Iceberg + Redis + DynamoDB
    │   └── Feeds: Costs page + Energy page
    │
    ├── UtilizationProcessor (Flink) → NEW
    │   ├── Derives: per-vehicle, per-location utilization
    │   ├── Writes: S3 Iceberg + Redis + DynamoDB
    │   └── Feeds: Rebalancing page
    │
    └── Energy signals → NEW extraction
        ├── fuelLevel deltas → fuel consumption → Energy page
        ├── batterySoC deltas → charging sessions → Energy page
        └── ignitionOn + speed=0 → idle time → Energy page + Costs page

EXTERNAL DATA (new integrations)
├── Recall catalog + DMS warranty terms → ADP `fleet_recall` views + DMS lake → Recalls & Coverage page
├── CSV uploads → S3 → Glue ETL → Costs page (insurance, depreciation, tolls)
└── Demand signals → S3 → Rebalancing page

AGENT PIPELINE (planned March 2026; retired September 2026, see the note below)
```

> The agent pipeline above was built and then retired in September 2026 (the Bedrock Agents stack was removed). Fleet
> recommendations now come from Fleet Intelligence
> ([`services/fleet_intelligence/README.md`](../services/fleet_intelligence/README.md)).

---

## 4. Implementation Priority

### Phase 1: Wire real telemetry to existing pages
1. **Energy page rebuild** — extract fuel/charging signals from Redis vehicle state, show real consumption data
2. **Service page rebuild** — show telemetry-driven maintenance alerts from Redis
3. **Safety page** — ensure SafetyProcessor events flow to UI

### Phase 2: Build new processors
4. **CostProcessor (Flink)** — derive cost metrics from telemetry, write to Redis + Iceberg
5. **UtilizationProcessor (Flink)** — derive utilization from telemetry, write to Redis + Iceberg
6. **Wire Costs page** to real CostProcessor output
7. **Wire Rebalancing page** to real UtilizationProcessor output

### Phase 3: Agent integration (retired September 2026)
The Bedrock Agents and their action queues were retired; Fleet Intelligence replaced them (see § 3).

---

## 5. Redis Vehicle State — Signal Mapping

The telemetry normalization pipeline writes canonical signals to Redis. Here's what each page reads:

| Redis Key | Signals Used | Pages |
|---|---|---|
| `vehicle:{id}:state` | speed, lat, lng, heading, ignitionOn | Vehicles, Fleets (map) |
| `vehicle:{id}:state` | fuelLevel, odometer | Energy (fuel consumption) |
| `vehicle:{id}:state` | batterySoC, batteryVoltage | Energy (EV charging) |
| `vehicle:{id}:state` | engineRPM, engineTemp | Service (engine health) |
| `vehicle:{id}:state` | tire_fl, tire_fr, tire_rl, tire_rr | Service (tire alerts), Vehicles (tire widget) |
| `vehicle:{id}:cost` | cost_per_mile, fuel_cost_mtd, maintenance_mtd | Costs |
| `vehicle:{id}:utilization` | status, idle_since, active_hours | Rebalancing |
| `location:{id}:utilization` | vehicle_count, active_count, utilization_pct | Rebalancing |
