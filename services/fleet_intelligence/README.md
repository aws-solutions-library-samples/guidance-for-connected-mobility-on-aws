# Fleet Intelligence

Fleet Intelligence provides cost-per-mile (CPM) and lifecycle analysis for vehicle fleets by reading curated cost data from the Automotive Data Platform (ADP) via cross-account Athena queries.

Spec: `.kiro/specs/2026-09-10-cms-fleet-intelligence-adp-consumer/spec.md`

## Architecture

The Fleet Intelligence service is a Tier 1 rendering surface — deterministic arithmetic only, no LLM SDK in any path. The reasoning lives in `cpm.py` / `lifecycle.py` and, for recalls and warranty, `recall_source.py`; `index.py` reads DynamoDB and S3, writes cost actions and groundings (`groundings.py`), dispatches, and shapes the HTTP response.

### Data Flow

1. **ADP read** (`adp_source.fetch_cost_rows`, the Lifecycle routes; the Cost screen and cost-per-mile routes read the `fleet_cost` views instead, see "Cost views and cost actions"):
   - Reads ADP staging or prod database via cross-account Athena
   - Single paginated DynamoDB Scan of the CMS `storage-vehicles` table to build `{vin: (vehicleId, fleetId)}` map
   - Returns per-vehicle cost rows with exact 8-key shape: `{vehicleId, yearMonth, maintenanceCost, fuelCost, totalMiles, provenance, make, fleetId}`

2. **Provenance attachment** (`provenance.py`):
   - Every row carries a `provenance` field drawn from: `"simulated"`, `"measured"`, `"derived"`, or `"reference"`
   - Weakest-input inheritance: simulated data poisons everything (simulated cost figures yield simulated CPM)
   - No default; fail-closed validation raises if unset

3. **CPM & lifecycle calculation** (`cpm.py` / `lifecycle.py`):
   - Deterministic grouping and aggregation (portal-wide, by fleet, by vehicle)
   - Sell-timing analysis via month-by-month breakeven computation
   - All arithmetic is deterministic; no LLM involved

4. **Preventive Maintenance** (`pm_plans.py`):
   - Reads PM plans from the `cms-{stage}-storage-pm-plans` DynamoDB table
   - Plans flow to ADP via the `cms_ingest` pipeline; ADP's `pm_vehicle_status` view computes per-vehicle due status
   - Supports calendar and mileage-based intervals with six fixed task codes

## Athena Integration

### SQL Query Fixture

The query is parameterised via `ExecutionParameters` (positional `?` binds). The fixture lives in `adp_cost_rows.sql`.

**Critical contract**: every parameter value MUST be pre-quoted as a SQL literal (e.g., `"'2025-09-10'"` not `"2025-09-10"`), because Athena evaluates substituted values as SQL expressions, not opaque bindings. An unquoted date is substituted as arithmetic and causes `TYPE_MISMATCH`.

**ExecutionParameters order** (`3 * (1 + N)` binds where N = number of vins):
```
[window_start] + [vin_1, vin_2, ..., vin_N]  (maint CTE)
+ [window_start] + [vin_1, vin_2, ..., vin_N]  (energy CTE)
+ [window_start] + [vin_1, vin_2, ..., vin_N]  (charge CTE)
```

Validation is the injection boundary — vincharset and date format are validated by `_validate_vin()` and `_validate_date()` before substitution.

**Bind count guard**: `_MAX_BIND_COUNT = 3000` prevents runaway large fleets. Total binds = `3 * (1 + len(allowed_vins))`. Athena supports up to 3003; this guard at 3000 is conservative.

### DynamoDB Vehicle Map

A single paginated `Scan` of `cms-{stage}-storage-vehicles` returns every row with all three attributes (`vehicleId`, `vin`, `fleetId`). This one read provides:
- The vin allowlist for the SQL query
- The vin → vehicleId translation (for Athena join)
- The vin → fleetId association

This one read replaces the previous vin-index GSI Query + base-table BatchGetItem two-step (decisions.md D2 redesign).

### Fleet Scoping

When `fleet_id` is provided (Group 6 addition):
- It is a **fleetId** (e.g., `flt-meridian-range-001`), NOT a vin and NOT a vehicleId
- Membership is taken from the vehicles table `fleetId` attribute
- An unknown `fleet_id` narrows to zero vins and returns `[]` without calling Athena (correct answer, not a fallback)
- Fleet scoping does NOT reduce Athena cost because ADP's curated tables are unpartitioned; `vin IN (...)` is a row filter, not a partition prune

Measured (back-to-back): with and without fleet scoping on demo data:
- Binds: 213 → 36 (83% reduction)
- Bytes scanned: 33,530,104 → 32,901,875 (1.9% reduction)
<!-- verify: rerun the spec's T6.3 mutation test against live staging -->

## Environment Variables

The FI Lambda's environment is the **23 keys** of `_EXPECTED_FI_ENV_KEYS` in `deployment/stacks/tests/test_ui_stack_fleet_intelligence_adp_grants.py`, which the synthesized template must match exactly. <!-- verify: python3 -c "import ast;t=ast.parse(open('deployment/stacks/tests/test_ui_stack_fleet_intelligence_adp_grants.py').read());print(next(len(n.value.elts) for n in t.body if isinstance(n,ast.Assign) and getattr(n.targets[0],'id','')=='_EXPECTED_FI_ENV_KEYS'))" -->

| Variable | Purpose | Example |
|---|---|---|
| `ADP_STAGE` | ADP database suffix (`staging` or `prod`); validated fail-closed | `staging` |
| `ADP_REGION` | AWS region for Athena client (usually `us-east-1` where ADP lakes live) | `us-east-1` |
| `ATHENA_WORKGROUP` | Athena workgroup name for query execution | `cms-staging-analytics` |
| `ATHENA_OUTPUT_LOC` | S3 URI for query results (`s3://bucket/prefix/`) | `s3://cms-staging-athena-results/fleet-intelligence/` |
| `ADP_DATA_PROVENANCE` | Flip signal between `simulated` (demo) and `measured` (real data); no default | `simulated` |
| `FI_WINDOW_MONTHS` | Rolling window in months for the cost-per-mile routes (`/cpm`, `/cpm/outliers`) | `12` |
| `FI_LIFECYCLE_WINDOW_MONTHS` | Rolling window for lifecycle analysis, for both the fleet block and the ADP population rollup; independent from `FI_WINDOW_MONTHS` (cost-per-mile) | `36` |
| `VEHICLES_TABLE_NAME` | DynamoDB vehicles table name (for the vin → vehicleId/fleetId map) | `cms-staging-storage-vehicles` |
| `PM_PLANS_TABLE_NAME` | DynamoDB preventive maintenance plans table (Stage D replaced `PM_SCHEDULES_TABLE_NAME`) | `cms-staging-storage-pm-plans` |
| `COST_ACTIONS_TABLE_NAME` | DynamoDB table `POST /cost-actions` writes and `GET /cost-actions` reads (AVX spec `2026-10-02-fi-cost-stage-b` G6-D6) | `cms-staging-storage-cost-actions` |
| `GROUNDINGS_TABLE_NAME` | DynamoDB table the grounding routes write and the recall routes read for open groundings (AVX spec `2026-10-05-fi-recall-warranty-stage-c` G6-8) | `cms-staging-storage-vehicle-groundings` |
| `FLEET_LOCATIONS_TABLE_NAME` | DynamoDB fleet-locations table: `GET /locations` and the move routes' destination check (AVX spec `2026-10-06-fi-rebalancing-stage-e`) | `cms-staging-storage-fleet-locations` |
| `VEHICLE_MOVES_TABLE_NAME` | DynamoDB vehicle-moves table: `GET /moves`, and the move record each approved move writes (Stage E) | `cms-staging-storage-vehicle-moves` |
| `AVX_ACTIONS_TABLE_NAME` | AVX's actions table, read by `GetItem` when a move is approved (Stage E) | `vsa-staging-avx-actions` |
| `AVX_APPROVAL_RULES_TABLE_NAME` | AVX's approval-rules table: the internal move route re-reads the approving rule (Stage E Group 8) | `vsa-staging-avx-approval-rules` |
| `AVX_AUTO_APPROVER_ROLE_ARN` | The only role the internal move route admits; unset or malformed admits nobody (Stage E Group 8) | `arn:aws:iam::<account>:role/vsa-staging-avx-auto-approver-us-west-2` |
| `AVX_AUTO_APPROVAL_BOUNDS_PARAM` | SSM parameter holding the auto-approval bounds the internal route enforces (Stage E Group 8) | `/vsa/staging/avx/fi-rebalancing/auto-approval-bounds` |
| `FLEETS_TABLE_NAME` | CMS fleets table: one `GetItem` of the fleet's `fleetType` decides rental, depot or neither; unset answers `read_failed` (Stage E) | `cms-staging-storage-fleets` |

<!-- verify: cd deployment && pytest stacks/tests/test_ui_stack_fleet_intelligence_adp_grants.py -k test_env_keys_are_exactly_the_ten_the_code_reads  (the test's name predates the 11th key; its expected set lists 23) -->

All of them are threaded by `deployment/stacks/ui_stack.py` into the FI Lambda at synth time. For the first 11: none is checked at cold start, the four `*_TABLE_NAME` keys are read at import and default to empty, `FI_LIFECYCLE_WINDOW_MONTHS` defaults to 36, and the other keys fail the request or refresh that reads them when missing.

## API Routes

All routes live under `/api/v1/fleet-intelligence` and require Cognito authorization. The exceptions are the four IAM-only methods on the separate `FiInternalApi`: `POST /internal/moves` for rule-approved moves (`docs/fi-rebalancing-api.md` § 7), `POST /internal/groundings` for the AVX simulated fleet operator (§ Internal groundings route below), and `POST /internal/diagnostic-reads` and `POST /internal/diagnostic-reads/results` for the AVX quality agent (§ Internal diagnostic-reads routes below). <!-- verify: git grep -n -E 'INTERNAL_[A-Z_]*RESOURCE = ' -- services/fleet_intelligence/ -->

| Method | Route | Purpose | Scope |
|---|---|---|---|
| GET | `/cpm` | CPM table grouped by `model`/`oem`/`fleet`/`vehicle` (query param). `model` is the vehicle model from ADP's `vehicle_cost_monthly` (`Unknown` when ADP has none) and is what the Cost per mile page charts; `oem` (the make) stays for other callers. 503 `not_computed` for `model` until the first snapshot whose rows carry it | CMS fleets |
| GET | `/cpm/outliers` | Vehicles ADP's `vehicle_cost_baseline` view flags for the data month (`is_outlier` or `is_energy_outlier`); each row carries a `flag` of `total`, `energy` or `both` | CMS fleets |
| GET | `/cost` | The scope's cost summary and category breakdown for its latest data month, and the monthly trend, from ADP's `vehicle_cost_monthly` view. `summary`/`breakdown` are null for a scope with no data (never zero) | CMS fleets |
| GET | `/energy` | The scope's energy for its latest data month (the `/cost` month rule): kWh, energy cost, cost per kWh and the depot vs public split for the scope, each fleet and each vehicle, with ADP's energy outlier flag per vehicle, from ADP's `vehicle_energy_monthly` view. `summary` is null for a scope with no data (never zero); a ratio is null when its kWh is 0. 503 `not_computed` before the first snapshot with energy rows, `read_failed` when that snapshot's energy read failed | CMS fleets |
| GET | `/cost-actions` | Recorded cost actions for `fleetId` or `vehicleId`, newest 200 first (`truncated: true` when there are more). <!-- verify: grep -n "_CAP = 200" services/fleet_intelligence/index.py --> Never returns the VIN or the approver; `decidedByYou` says whether the caller approved it | CMS fleets |
| POST | `/cost-actions` | Records an approved cost action. Called by AVX's CMS executor with the approving operator's own token; needs write standing on the vehicle's fleet; idempotent on `finding_id` | CMS fleets (write) |
| GET | `/lifecycle` | Fleet lifecycle summary + ADP population context (respects `fleetId` query param and ambient FleetFilter) | CMS fleets (fleet block) + ADP all-vehicles rollup (population block) |
| GET | `/lifecycle/{vehicleId}` | Sell-timing analysis for a single vehicle | CMS fleets |
| GET | `/recalls` | Each campaign that matches at least one of the fleet's vehicles, with CONFIRMED and POPULATION counts, remedied, grounded, and the safety text verbatim | CMS fleets |
| GET | `/recalls/{campaignId}/vehicles` | The fleet's vehicles a campaign matches, with match basis and remedy status | CMS fleets |
| GET | `/vehicles/{vin}/recalls` | Every campaign that matches the vehicle, each with `remedied` (open means `remedied` is false), and its open groundings | the vehicle's fleet (from the CMS registry) |
| GET | `/vehicles/{vin}/coverage` | One vehicle's warranty coverage per coverage group | the vehicle's fleet (from the CMS registry) |
| GET | `/warranty/summary` | Recovered year to date and by month (DMS paid claims), vehicles whose coverage expires within 30 days | CMS fleets |
| GET | `/warranty/claims` | DMS's claims and open warranty candidates on the fleet's vehicles | CMS fleets |
| POST | `/groundings` | Records a grounding. Called by AVX's CMS executor with the approving operator's token; idempotent on the action id | the vehicle's fleet (write) |
| POST | `/groundings/{vehicleId}/return-to-service` | Closes a vehicle's open groundings, or refuses (409) | the vehicle's fleet (write) |
| GET | `/locations` | The fleet's locations, read from `cms-{stage}-storage-fleet-locations` directly (rebalancing, AVX spec `2026-10-06-fi-rebalancing-stage-e`; [`docs/fi-rebalancing-api.md`](./docs/fi-rebalancing-api.md) § 1) | CMS fleets |
| GET | `/utilization` | Utilization per vehicle, location, metro or district from the daily rebalancing cache; `basis` `on_rent` for rental fleets, `trips` for depot fleets (§ 2) | CMS fleets |
| GET | `/demand` | ADP's demand forecast per location, 7 (default) or 30 days ahead; rental fleets only (§ 3) | CMS fleets |
| GET | `/gaps` | Locations with too many or too few cars for the forecast; rental fleets only (§ 4) | CMS fleets |
| GET | `/moves` | Move history and outcomes: the daily cache plus recent records from `cms-{stage}-storage-vehicle-moves` (§ 5) | CMS fleets |
| POST | `/moves` | Records an operator-approved move. Called by AVX's executor with the approving operator's token; checks groundings, origin and destination capacity (§ 6) | the move's fleet (write): platform-admin, or fleet-operator of the fleet |
| GET | `/faults` | Open and cleared fault rows per vehicle and code, paged, from the hourly health cache ([`docs/fleet-health-api.md`](./docs/fleet-health-api.md) § 1.1) | CMS fleets |
| GET | `/faults/summary` | Per-fleet, per-code, per-severity aggregate with grounded-vehicle counts (§ 1.2) | CMS fleets |
| GET | `/vehicles/{vin}/faults` | Per-vehicle fault history from the hourly health cache (§ 1.3) | the vehicle's fleet |
| GET | `/health-findings` | AVX health findings per fleet from the hourly health cache (§ 3.1) | CMS fleets |
| GET | `/pm/compliance` | Per-vehicle PM compliance from ADP's `pm_vehicle_status` through the hourly health cache (§ 2.1) | CMS fleets |
| GET, POST | `/pm/plans` | PM plans for a fleet: list (GET) or create (POST) (§ 2.2, § 2.3) | CMS fleets; write: the plan's fleet |
| PUT | `/pm/plans/{planId}` | Edit a plan's interval, scope or start date (§ 2.4) | the plan's fleet (write) |
| POST | `/pm/plans/{planId}/complete` | Record an operator completion (§ 2.5) | the plan's fleet (write) |
| GET | `/pm/schedules` | Retired: returns the same rows as `/pm/compliance` | CMS fleets |
| POST | `/pm/schedules`, `/pm/schedules/{id}/complete` | Retired: 410 `Replaced by /api/v1/fleet-intelligence/pm/plans` | — |
| GET, POST | `/population/*` (12 routes) | Maker/model cohort metrics; see [`modules/connected_services_ui/docs/population-api.md`](../../modules/connected_services_ui/docs/population-api.md) | Connected Services portal |

The cost-per-mile, cost and lifecycle read responses carry a `provenance` field computed via weakest-input inheritance. The fleet-health reads (`/faults`, `/faults/summary`, `/vehicles/{vin}/faults`, `/health-findings`, `/pm/compliance`, `GET /pm/schedules`) carry the constant `"provenance": "generated"`, unavailable answers included. `/cost-actions`, `/pm/plans`, the grounding routes and the recall and warranty read routes carry none; the recall and warranty reads carry `computed_at` instead.

### Cost views and cost actions (AVX spec `2026-10-02-fi-cost-stage-b`)

The Cost screen and the cost-per-mile routes take every figure from ADP's `fleet_cost` views; `/api/v1/tco/*` and the `cms-{stage}-storage-vehicle-costs` table are gone (spec D1, U6). The Lifecycle routes still read their maintenance series through `adp_cost_rows.sql` (`fetch_cost_rows`, "Athena Integration" above), which now feeds only the lifecycle window.

- **Source:** two Athena views in `adp_{stage}_fleet_cost`, defined in ADP's `platform-foundation/source/data-products/fleet_cost/`. `vehicle_cost_monthly` has one row per managed vehicle and month: energy, lease and insurance from `fleet_cost_events`, maintenance from `service_records` (warranty-covered work excluded), miles from `fleet_ops.daily_usage`, and `cost_per_mile` (null under the minimum miles). `vehicle_cost_baseline` compares each month with the vehicle's own recent months and its same-month fleet-model cohort and sets `is_outlier` and `is_energy_outlier`. The thresholds are ADP configuration (`cost_parameters.sql`): total cost when both ratios are at least 1.30 (6-month own window, at least 300 miles, a cohort of at least 20); energy cost per mile when both energy ratios are at least 1.10 and the extra energy spend is at least $20 a month. <!-- verify: grep -n "AS threshold\|AS own_window_months\|AS min_miles\|AS min_cohort\|AS energy_threshold\|AS energy_min_excess_usd" platform-foundation/source/data-products/fleet_cost/cost_parameters.sql  (ADP repo) -->
- **Read once a day:** the data is monthly, so the scheduled refresh (`FleetLifecycleCacheRefreshRule`) reads both views, plus `vehicle_energy_monthly`, into a snapshot only when the last one is 24 hours old (`_REFRESH_AGE_SECONDS`), with a retry once the last attempt's marker is at least 45 minutes old (`_ATTEMPT_COOL_DOWN_SECONDS`, 2,700 s: the hourly interval minus the Lambda's 900 s timeout, so every hourly run retries a failed read). The snapshot (`{ATHENA_OUTPUT_LOC}_cache/fi-cost-snapshot-v1/w{window}/`) feeds the `cpm` views under `_cache/fi-cost-views-v1/w{window}/`, which `/cpm`, `/cpm/outliers`, `/cost` and `/energy` read. A route never reads Athena. The energy read is isolated: if it fails, the snapshot is still written with `energy: null`, the cost routes keep refreshing, `/energy` answers 503 `read_failed` until the next daily snapshot, and each refresh counts `energy:snapshot` in `LifecycleScopesNotComputed` (the `FiLifecycleScopesNotComputedAlarm` input). A snapshot written before the energy rows existed is refreshed once, and so is one whose monthly rows predate the `model` field (`cost_views.monthly_rows_carry_model`); until then the views carry no `model` grouping and `/cpm?groupBy=model` answers 503 `not_computed` while the other groupings answer as before. If a refresh asked for only by such a format change produces no snapshot, the refresh keeps publishing from the snapshot it read (and when the refresh raised, the run still fails and alarms), so the cost routes don't go stale while the new format waits; a refresh due by age (24 hours) that fails publishes nothing, as before. <!-- verify: grep -n "^_REFRESH_AGE_SECONDS\|^_ATTEMPT_COOL_DOWN_SECONDS" services/fleet_intelligence/cost_views.py -->
- **Fleet scope:** a vehicle belongs to the fleet on its CMS vehicles-table row (the scan at refresh time), not ADP's `fleet_id`.
- **Cost actions** (spec D9): when an operator approves a cost recommendation in the queue, AVX's executor calls `POST /cost-actions` with the operator's token, and the action counts as executed once CMS records it. The record goes to `cms-{stage}-storage-cost-actions`:

  | Attribute | Meaning |
  |---|---|
  | `record_id` (partition key) | `ca-` + SHA-256 of `finding_id`, so a repeated call writes nothing new |
  | `finding_id` | the AVX Finding approved |
  | `vin`, `vehicle_id`, `fleet_id` | the VIN from the request, resolved through the vehicles table to the vehicle and its fleet at that moment |
  | `action` | `shift_to_depot_off_peak`, `schedule_inspection`, `reassign_or_remarket` or `driver_coaching` |
  | `cause` | the agent's diagnosis: `charging_rate`, `charging_mix`, `repeat_repair`, `low_utilisation`, `efficiency` or `unclear` |
  | `month` | the cost data month (`YYYY-MM`) |
  | `approver_sub` | the verified token's `sub`; any approver field in the body is ignored |
  | `created_at`, `record_kind` | ISO time; `cost_action` on every row |

  Three indexes, each projecting all attributes: `fleet_id-created_at-index` (per fleet), `vehicle_id-created_at-index` (per vehicle) and `record_kind-created_at-index` (all fleets). The table is on demand, RETAIN, with point-in-time recovery and the AWS-managed key. <!-- verify: grep -n "cost-actions\|created_at-index" deployment/stacks/storage_stack.py -->

### Recall and warranty views and groundings (AVX spec `2026-10-05-fi-recall-warranty-stage-c`)

The Recalls & Coverage page, the vehicle page's Service, Recalls & Warranty tab and the overview's
safety recalls and warranty tiles read the routes above. ADP decides which vehicles a recall covers
and whether it is remedied; DMS decides warranty eligibility and pays claims. CMS reads both and
records groundings.

- **Refresh:** EventBridge rule `FleetRecallCacheRefreshRule`, every hour, invokes the Lambda with
  `{"fleetIntelligenceTask": "refresh-recall-cache"}`. It reads ADP's `adp_{stage}_fleet_recall`
  views (`recall_campaigns_received`, `recall_fleet_summary`, `recall_vehicle_status`,
  `warranty_coverage`) and `managed_vehicles`, and DMS's `warranty_claims` and
  `warranty_candidates` from the DMS lake for the managed vehicles. It publishes the recall views
  under `{ATHENA_OUTPUT_LOC}_cache/fi-recall-views-v1/` and the warranty views under
  `_cache/fi-warranty-views-v1/` separately, so a failed DMS read leaves the recall views current,
  and returns `status: partial` when one of the two failed; when both fail the refresh raises.
  <!-- verify: grep -n "FleetRecallCacheRefreshRule\|Duration.hours(1)" deployment/stacks/ui_stack.py -->
- **Unavailable, never empty:** a cache older than 26 hours (`RECALL_MAX_AGE_SECONDS`), missing or
  malformed answers as unavailable. A VIN outside the managed cohort answers `available: false`
  with `reason: not_in_cohort`. Screens show "no open recalls" only when `available` is true.
  <!-- verify: grep -n "^RECALL_MAX_AGE_SECONDS" services/fleet_intelligence/recall_source.py -->
- **Groundings:** `cms-{stage}-storage-vehicle-groundings`, key `vehicleId` + `actionId`, so a
  replayed grounding is a conditional-put no-op (a replay with a different body answers 409); the
  sparse index `open-groundings-index` (`openFleetId`, `groundedAt`) lists a fleet's open
  groundings. The vehicle's fleet comes from the CMS registry, never the request body, and the
  approver is the token's `sub`.
- **Return to service** answers 409 with a `reason`: `not_grounded`, `fault_not_repaired` (no repair is recorded yet for a flagged fault code), `health_cache_unavailable` (the health cache can't be read, or is malformed), `open_safety_recall` (an unremedied do-not-drive recall, or a safety recall the vehicle is CONFIRMED for, with the `campaign_ids`), or `recall_status_unavailable` (the recall cache can't be read, or the vehicle is no longer in the managed cohort: refused, fail closed, so a grounded vehicle that leaves CMS management can't be returned here).
- **Alarms:** `cms-{stage}-ui-fi-recall-refresh-failing` and `…-fi-warranty-refresh-failing` fire on
  2 or more failures in 3 hours, counted from the refresh's own `RecallRefreshFailed` and
  `WarrantyRefreshFailed` metrics (namespace `CMS/FleetIntelligence`, dimension `Stage`). Their
  missing data is not breaching, so a refresh that times out or never starts writes no record and
  raises neither; `…-fi-recall-cache-stale` and `…-fi-warranty-cache-stale` cover that: no
  successful refresh of that cache in 2 h 30 min, two hourly runs in a row (they read
  `FILL(m, 0)` over `RecallRefreshSucceeded` / `WarrantyRefreshSucceeded`, so a run that writes no
  record counts as a failure). That is about 23 hours before the pages answer 503
  (`RECALL_MAX_AGE_SECONDS`, 26 hours). All four go to the same SNS topic as the lifecycle alarms,
  `cms-{stage}-ui-security-operators`. The handler's record they read is pinned in
  `tests/test_recall_refresh_metrics.py`.
  <!-- verify: cd deployment && .venv/bin/python -m pytest stacks/tests/test_ui_stack_fi_refresh_alarms.py -q -k expected_refresh_alarms -->
  <!-- verify: grep -n "^RECALL_MAX_AGE_SECONDS" services/fleet_intelligence/recall_source.py -->
- **Manual refresh:**
  ```bash
  aws lambda invoke --region us-west-2 --function-name <FleetIntelligenceFunction> \
    --cli-binary-format raw-in-base64-out \
    --payload '{"fleetIntelligenceTask":"refresh-recall-cache"}' \
    --cli-read-timeout 900 /tmp/out.json
  ```

### Fleet health, PM plans and fault groundings (AVX spec `2026-10-05-fi-fleet-health-stage-d`)

The Service page (`/alerts/maintenance`: Faults, Health findings and Recommendations tabs), the PM Compliance page (`/pm-compliance`) and the vehicle page's grounding banner read these routes; the Connected Services portal's maker screens read the population routes. PM plans track preventive maintenance due and complete; health shows open faults and their repair status; groundings record when vehicles are barred from service for safety recalls or unrepaired faults, and when they return to service.

**PM plans** (read `fleet-health-api.md` § 2 for request/response shapes):
- `GET /api/v1/fleet-intelligence/pm/plans` — all PM plans for the fleet
- `POST /api/v1/fleet-intelligence/pm/plans` — create a new plan (task code, base, interval, scope)
- `PUT /api/v1/fleet-intelligence/pm/plans/{planId}` — update interval, scope or start date
- `POST /api/v1/fleet-intelligence/pm/plans/{planId}/complete` — record a completion when the work is done

Six task codes (`TIRE_ROTATION`, `BRAKE_INSPECTION`, `SCHEDULED_MAINTENANCE`, `HV_BATTERY_CHECK`, `CABIN_FILTER`, `OIL_CHANGE`) <!-- verify: grep -n -A2 '^TASK_CODES = (' services/fleet_intelligence/pm_plans.py -->, a `calendar` (days) or `mileage` (miles) interval, and a scope (powertrains, models, model years, or one vehicle). Compliance reads ADP's `pm_vehicle_status` view through the health cache. The `cms-{stage}-storage-pm-schedules` table was deleted on staging on 2026-10-26; `GET /pm/schedules` returns the `/pm/compliance` rows and its two `POST`s answer 410.

**Health** (shapes: `fleet-health-api.md` § 1 faults, § 2.1 compliance, § 3 findings, § 4 groundings):
- `GET /api/v1/fleet-intelligence/faults` — one row per vehicle and code, open or cleared, most severe first, paged, from the hourly health cache
- `GET /api/v1/fleet-intelligence/faults/summary` — per fleet, code and severity band, with grounded-vehicle counts
- `GET /api/v1/fleet-intelligence/vehicles/{vin}/faults` — faults for a single vehicle
- `GET /api/v1/fleet-intelligence/health-findings` — AVX health findings for the fleet
- `GET /api/v1/fleet-intelligence/pm/compliance` — PM compliance per vehicle, from ADP `pm_vehicle_status`
- `POST /api/v1/fleet-intelligence/groundings` — record a grounding (fault or recall makes vehicle unserviceable)
- `POST /api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service` — end a grounding, or refuse with the reason it can't (409)

**Population** (maker/model cohort metrics):
The 12 maker routes under `/population/` (8 `GET`, 4 `POST`) are documented in [`modules/connected_services_ui/docs/population-api.md`](../../modules/connected_services_ui/docs/population-api.md).

**Refresh and alarms:**
`FleetHealthCacheRefreshRule` (hourly, minute 47) reads ADP's `adp_{stage}_fleet_health` views and AVX's findings table and writes `_cache/fi-health-faults-v1/`, `_cache/fi-health-pm-v1/` and `_cache/fi-health-findings-v1/` under `{ATHENA_OUTPUT_LOC}`. `PopulationCacheRefreshRule` (hourly, minute 52) reads ADP's engineering, OTA and `cms_ingest` tables and writes five objects under `_cache/` (`fault-patterns-v1.json`, `quality-signals-v1.json`, `health-rollup-v1.json`, `digital-thread-list-v1.json`, `software-campaigns-v1.json`). <!-- verify: grep -n 'minute="47"\|minute="52"' deployment/stacks/ui_stack.py --> Both are stale at 26 hours <!-- verify: grep -n '^HEALTH_MAX_AGE_SECONDS\|^MAX_AGE_SECONDS' services/fleet_intelligence/health_source.py services/fleet_intelligence/maker.py -->. Alarms fire on 2+ failures in 3 hours <!-- verify: grep -n 'Duration.hours(3)' deployment/stacks/ui_stack.py -->: `cms-{stage}-ui-fi-health-refresh-failing` and `…-fi-population-refresh-failing` (refresh metrics); `…-fi-health-views-stale` and `…-fi-population-views-stale` (no successful refresh in 3 hours, missing data counts as breaching). All go to the `cms-{stage}-ui-security-operators` SNS topic <!-- verify: grep -n -A1 'for fi_alarm in fi_health_alarms\|for fi_alarm in fi_population_alarms' deployment/stacks/ui_stack.py -->.

**Six more environment variables** (the table above lists 18 of the Lambda's 28; the vehicle-record reads `VEHICLE_SNAPSHOT_TABLE_NAME`, `LIVE_PLAN_TABLE_NAME`, `TELEMETRY_TABLE_NAME` and `CAMPAIGNS_TABLE_NAME` are not described here): <!-- verify: awk '/^## Environment Variables/,/^## API Routes/' services/fleet_intelligence/README.md | grep -c '^| \`[A-Z_]*\` |' -->

| Variable | Purpose |
|---|---|
| `AVX_FINDINGS_TABLE_NAME` | AVX's findings table in this region (`vsa-{stage}-avx-findings`), read through `by_fleet` by both refreshes |
| `AVX_INVESTIGATIONS_TABLE_NAME` | AVX's investigations table in this region (`vsa-{stage}-avx-investigations`): `GetItem` for an investigation's detail |
| `AVX_API_ENDPOINT` | AVX API that the four population writes are forwarded to; empty makes them answer 503 |
| `DIGITAL_THREAD_TABLE_NAME` | ADP digital thread table (cross-region read, ADP `us-east-1`) |
| `OTA_CAMPAIGNS_ISSUED_TABLE_NAME` | ADP OTA issued campaigns table (cross-region read, ADP `us-east-1`) |
| `SIM_OPERATOR_FLEET_IDS` | Comma-separated fleet ids the hourly simulated return-to-service job reads (the four staging demo fleets); empty does nothing (§ Simulated return to service) |
<!-- verify: python3 -c "import ast;t=ast.parse(open('deployment/stacks/tests/test_ui_stack_fleet_intelligence_adp_grants.py').read());print(next(len(n.value.elts) for n in t.body if isinstance(n,ast.Assign) and getattr(n.targets[0],'id','')=='_EXPECTED_FI_ENV_KEYS'))" -->



### Simulated return to service (AVX spec `2026-11-02-fi-ground-book-return`)

A scheduled stand-in for the fleet operator who presses "Return to service" once a grounded car is repaired.
`SimOperatorReturnRule` (`cron(55 * * * ? *)`, after the :47 health refresh) invokes this Lambda with
`{"fleetIntelligenceTask": "sim-operator-return"}` <!-- verify: grep -n 'SimOperatorReturnRule' deployment/stacks/ui_stack.py -->;
`sim_operator.run` does the work.

- **Which fleets:** each id in `SIM_OPERATOR_FLEET_IDS`, read with one `GetItem`; a fleet acts only when its row's
  `simOperatorReturnToService` is the boolean `true` (`deployment/scripts/set_sim_operator_fleets.py`).
- **Which cars:** a car whose every open grounding is an FI grounding under that fleet: a fault row (`reason`
  `fault`, a `findingId`, an AVX `actionId`, an `approverSub`) or, since D10g (2026-11-07), a recall row (`reason`
  absent or `recall`, a `campaignId`, `findingId`, `actionId` and `approverSub`). A car with any other row is left for
  a person. A recall-grounded car returns only when `return_to_service_core`'s recall check finds the campaign
  remedied (ADP marks it so from an ADP service record for the campaign, or when a DMS recall RO for it reaches
  Ready, Delivered or Invoiced).
- **The gate:** every return goes through `return_to_service_core`, the same function as
  `POST /groundings/{vehicleId}/return-to-service` after authentication: no open safety recall, each grounded code
  repaired in ADP's health view (`repairRef` set, `repairedOn >= lastSeen`, data under a day old). The job also passes
  a row check, so a base-table row that isn't an FI fault row of the run's fleet refuses the car (409 `not_fi_fault`).
  The route's answers are unchanged.
- **Record:** returned rows get `returnedBySub` `simulated-fleet-operator`, `returnedByKind`
  `simulated_fleet_operator` and `returnEvidence` (the repair refs the gate accepted); the UI shows "Simulated fleet
  operator", never a name. One log line per return; per-car errors log the exception type only.
- **Runs:** the recall and health views are cached per VIN shard for one run; a run stops starting cars with under
  30 s left. Each run emits `SimOperatorReturned`, `SimOperatorErrors` and `SimOperatorDeadlineCut`, and a completed
  run `SimOperatorRunCompleted`; alarm `cms-{stage}-ui-sim-operator-errors` fires on any error in an hour, and
  `cms-{stage}-ui-sim-operator-stale` when no run completed in 3 hours (a timeout writes no metric, so missing data
  counts as breaching) <!-- verify: grep -n 'sim-operator-stale\|sim-operator-errors' deployment/stacks/ui_stack.py -->.
- **Measuring before switching on:** `deployment/scripts/measure_sim_operator_dry_run.py` (read-only;
  `docs/DEPLOYMENT.md` § Fleet Intelligence ground and book).

### Internal groundings route: the AVX simulated fleet operator (AVX spec `2026-11-02-fi-ground-book-return` D10)

On the four staging demo fleets, AVX's scheduled simulated fleet operator approves `ground_vehicle` items in the
operator's place (AVX `docs/fi-action-queue-contract.md` v2.9). It has no person's token, so it calls
`POST /api/v1/fleet-intelligence/internal/groundings` on the IAM-only `FiInternalApi` (output `FiInternalApiEndpoint`)
with SigV4, as the auto-approval evaluator does for moves (`docs/fi-rebalancing-api.md` § 7).
`internal_groundings.create_internal_grounding` runs every check before any write:

- **Caller:** the request's assumed-role ARN is exactly `AVX_SIM_OPERATOR_ROLE_ARN` (`moves.is_internal_caller`), else
  403; the API's resource policy (`DenyEveryoneButTheAvxInternalCallers` in `deployment/stacks/ui_stack.py`) denies every principal except the three AVX internal roles (each gets in through its own
  `execute-api` grant).
- **Action:** body `{"actionId": "AVX-ACT-<uuid>", ...}`; the Action is re-read from `vsa-{stage}-avx-actions`
  (consistent read; 503 on a read error, 404 if missing) and must be `ground_vehicle`, `pending_execution`,
  `decision` `approved`, `decided_by` exactly `{kind: "simulated_fleet_operator", id: "simulated-fleet-operator"}`,
  and on a fleet in `DEMO_FLEET_IDS`. The rest of the body must equal what the Action's parameters give, and the
  VIN's registry fleet must be the Action's.
- **Write:** the existing fault or recall grounding write, with `approverSub` `simulated-fleet-operator` and
  `groundedByKind` `simulated_fleet_operator`. Returning the car stays with the hourly job above.
- **Shown:** queue items say "Approved by the simulated fleet operator", Agent activity "Simulated fleet operator",
  and the vehicle's grounding history (Service & recalls tab, "Grounded by") "Simulated fleet operator"; never a
  name (`labels.ts` `groundedByKindLabel`, from `grounded_by_kind`).

### Operator override: return a car whose fault is gone (AVX spec `2026-11-02-fi-ground-book-return` D8)

`POST /api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service-override` with body exactly
`{"reason": "<10-500 characters>"}` returns a car to service **without a repair record**, for a fault that has left
ADP's health data (a code with no row in the view can never pass the ordinary route). Contract:
`docs/fleet-health-api.md` § 4.3.

- **Who:** platform-admin or the vehicle's fleet operator; the returner recorded is the verified token's `sub`, never a
  body field (any other key is 400).
- **Refused (409, nothing written):** no open grounding; no open FI fault grounding (a recall grounding is never
  ended); an open safety recall or unreadable recall status; health data not current (shard not fresh, empty, or a
  `dataAsOf` over a day old, missing or unparseable); or any row for the VIN, any code, that is `p0` (or of unknown
  band) and not `cleared` (`current_stop_driving_fault`); or the fault feed behind the view isn't live
  (`fault_feed_not_live`, D9c: the view's `faultSourceNewest`, the newest `lastSeen` over every fault row of the :47
  refresh, is missing, unparseable or more than 2 days before its newest `dataAsOf`; the absence of a stop-driving row
  only means something on a live feed).
- **Record:** each closed FI fault row gets `returnedByKind` `operator_override`, `overrideReason` and `returnEvidence`
  (the view's `computed_at`, `dataAsOf`, `faultSourceNewest` and each grounded code's row or null); one
  `fi_rts_override: returned …` log line (never the reason text). The update condition also requires `reason = fault`
  and `openFleetId` = the fleet.
- **The booking that came with the grounding (D9b):** after the rows are closed, the Lambda calls DMS
  `POST /api/dms/fleet/repair-orders/cancel-fault-bookings` (`override_bookings.cancel_unused`, env
  `DMS_API_ENDPOINT`, the same value as main_api's, https only, no redirects, 8 s) with the operator's own ID token, the
  closed rows' codes and the override reason. DMS cancels a `Draft` FI fault booking whose every line is one of those
  codes and keeps a started, finished or mixed one (`work_started`, `work_finished`, `other_work`, `already_closed`).
  The result is written on each closed row as `overrideBookings` (`status` `done` / `partial` / `failed`, `cancelled`,
  `kept`, `checkedAt`, `cancelledBySub`). The return never waits on or is undone by this step.
- **Retry and backfill:** `POST /api/v1/fleet-intelligence/groundings/{vehicleId}/override-bookings` with body `{}`
  re-runs the cancel for a car whose override rows have no `done` booking record. Refused (409, no DMS call): `grounded`
  (an open grounding), `nothing_to_cancel`, then the override's health gate (`fault_feed_not_live`,
  `current_stop_driving_fault`: a car with a current stop-driving fault keeps its booking, `health_cache_unavailable`).
  Contract: `docs/fleet-health-api.md` § 4.5.
- **Shown:** the vehicle page offers "Return without a repair record…" after return to service is refused with
  `fault_not_repaired`; the Service & recalls tab's "Grounding history" lists returned groundings (from the recalls
  route's `grounding.history`), with "Fleet operator (override)" and the reason, "Simulated fleet operator" or
  "Fleet operator", and a "Service booking" column (cancelled count and each kept booking's status and why; no subs or
  ids). FI Agent activity doesn't show returns (it is built from AVX Findings and Actions).
- **Typed count (D9d):** where one approve grounds or books more than 10 cars (fleet-health group card, paged and
  `view=full`; recall group approve; the overview tile's approve dialog), the confirm button stays disabled until the
  operator types the car count ("Type N to confirm"). It is a browser confirmation, not a server limit: the server takes
  one approve per finding and never sees a count.

### Internal diagnostic-reads routes: the AVX quality agent (AVX spec `2026-11-10-quality-agent-sovd-reads` D1–D5)

The quality agent's investigation job runs read-only SOVD requests to a sample of the fleet's vehicles to understand a vehicle fault pattern. It dispatches reads through an IAM-only API endpoint because the Tier 2 job holds no user token (the CMS commands API accepts only Cognito callers). Two routes live on the separate `FiInternalApi`:

- `POST /api/v1/fleet-intelligence/internal/diagnostic-reads` — dispatch a phase of reads
- `POST /api/v1/fleet-intelligence/internal/diagnostic-reads/results` — read their results

**Caller and authorization:**
- Two layers. `FiInternalApi`'s resource policy (`DenyEveryoneButTheAvxInternalCallers` in `deployment/stacks/ui_stack.py`) admits three AVX roles on every method: the auto-approver, the simulated fleet operator and the Tier 2 scheduler role (`vsa-{stage}-tier2-scheduler-{region}`). The handler then answers 403 to any caller on these two routes but the Tier 2 role (`moves.is_internal_caller` against `AVX_TIER2_ROLE_ARN`).
- Request validation before any VIN lookup, vehicle publish or DynamoDB write: `phase` must be `dtcs` or `identity`, which the route maps to the only two commands it sends, `read_dtcs` and `read_identity` (spec D2). Any other phase (a clear, a routine) answers 400.
- A candidate with no vehicles row, or outside the demo fleets (`DEMO_FLEET_IDS`), is not asked; the response counts it in `ineligible`. Like `offline`, it counts only the candidates the route looked at before it had enough cars.

**Request shape** (`internal_diagnostic_reads.dispatch_reads`):
```json
{
  "investigation_id": "<uuid>",
  "pattern_group_id": "<16-hex>",
  "phase": "dtcs" | "identity",
  "attempt": 0 | 1,
  "affected": ["vin1", "vin2", ... ],
  "controls": ["vin3", "vin4", ... ],
  "want": {"affected": 10, "controls": 5}
}
```

For the `identity` phase (and retries), `vins: [...]` replaces the candidate lists: only cars the `dtcs` phase chose, at most 15. Those responses report `role: "provided"` and `daily.used: 0`. A redelivered `dtcs` dispatch replays the first dispatch's published cars and roles with `daily.used: 0`. A pick that finds no car also reports `daily.used: 0`.

**Response shape on success** (200):
```json
{
  "chosen": [
    {"vin": "...", "role": "affected" | "control", "command_id": "qr-<40-hex>"},
    ...
  ],
  "offline": {"affected": <count>, "controls": <count>},
  "ineligible": {"affected": <count>, "controls": <count>},
  "daily": {"used": <cars_this_utc_day>, "cap": 60}
}
```

On failure: 400 (bad body or VIN list), 403 (any caller but the Tier 2 role), 429 (this dispatch's cars would take the day past 60), 503 (`COMMANDS_TABLE_NAME` unset), 500 (a publish or DynamoDB error; the handler's catch-all answers `Internal error: <type>`. A car whose publish failed loses its row, and if no car was published the marker is dropped too, so a redelivery picks again).

**Sampling logic** (spec D3):
- **Order:** AVX ranks the candidates (`sha256(pattern_group_id:vin)`, ascending) and sends at most 200 per role in that order. The route keeps the order, drops a VIN sent in both lists from the controls, and picks the first cars that qualify, so while the same cars are online and eligible the same cars are chosen.
- **Online only:** only vehicles with `connectionStatus == connected` and `lastSeenAt` within 10 minutes are chosen. Offline candidates are not asked; the response counts the ones it passed over in `offline`.
- **Caps:** `want` asks for N affected and M control cars, each from 0 to 15, and at most 200 candidates per role; the route never sends more than 15 cars per investigation. AVX sets N and M (its Tier 2 settings `QUALITY_READS_AFFECTED`, default 10, and `QUALITY_READS_CONTROLS`, default 5). 60 cars per UTC day across all investigations; at the cap the route answers 429. <!-- verify: git grep -n -E '^_(CEILING|MAX_CANDIDATES|DAILY_CAP) ' -- services/fleet_intelligence/internal_diagnostic_reads.py -->
- **Idempotency:** a redelivered dispatch (same `investigation_id`, `phase`, `attempt`) replays the same chosen VINs and roles without re-picking or republishing.

**Results request:** `{"command_ids": [...]}`, at most 60 ids, each matching `^qr-[0-9a-f]{40}$`; anything else answers 400. Like the dispatch, it answers 403 to any caller but the Tier 2 role, 503 when `COMMANDS_TABLE_NAME` is unset and 500 on a DynamoDB error.

**Result shape** (`internal_diagnostic_reads.read_results`):
```json
{
  "results": [
    {
      "command_id": "qr-<40-hex>",
      "vin": "...",
      "command_type": "read_dtcs" | "read_identity",
      "status": "SENT" | "SUCCEEDED" | "PARTIAL" | "FAILED" | "RATE_LIMITED" | ...,
      "issued_at": "<ISO 8601>",
      "responded_at": "<ISO 8601 or null>",
      "answer": { ... }
    },
    {"command_id": "qr-<40-hex>", "status": "not_found"}
  ]
}
```

- `status` is `SENT` until the car answers, then the sidecar's own status as the response handler stored it (`SUCCEEDED`, `PARTIAL`, `FAILED`, `RATE_LIMITED` with `retry_after_ms`, or any other status the sidecar sends).
- Only maker-read rows (`purpose == quality_investigation` in the commands table) come back in full. A non-maker or unknown id comes back as `{"command_id", "status": "not_found"}` with no other field.
- `answer` is the allowlisted projection the response handler stored (`project_maker_answer`): `components.<ecu>.dtcs[]` with `code`, `status` and `freeze_frame` (empty for pattern codes in the simulation) for `read_dtcs`; `components.<ecu>.actual` and `.expected`, each `{sw_version, hw_version}`, for `read_identity`.
- Each result names its `vin`; the `answer` itself holds no VIN, driver data, location, trip or attestation field.
- The vehicle's command history (`GET /api/commands/{vehicleId}`) shows these maker reads to the fleet's operators; the row carries no investigation id.

**Row metadata:**
- Rows written with `type: "sovd"`, `purpose: "quality_investigation"`, `issuedBy: "avx-quality-agent"`, 7-day TTL.
- The response handler (`command_response_handler.py`) skips DTC history writes for `purpose == quality_investigation` rows; the row itself still records the answer.

**Configuration:**
- `AVX_TIER2_ROLE_ARN` — the Tier 2 role's IAM role ARN (`arn:aws:iam::<account>:role/vsa-<stage>-tier2-scheduler-<region>`); the check accepts that role's `assumed-role` sessions. Unset or malformed admits nobody.
- `COMMANDS_TABLE_NAME` — the DynamoDB commands table name; unset answers 503.
- `VEHICLES_TABLE_NAME` — the vehicles table read for each candidate's fleet and connection; the stack sets it.

**Verify:** Smoke test — an unsigned POST to `<FiInternalApiEndpoint>api/v1/fleet-intelligence/internal/diagnostic-reads` answers 403.

### Population block: the ADP rollup next to the fleet

`GET /api/v1/fleet-intelligence/lifecycle` returns the fleet lifecycle at the top level (unchanged) and a `population` object next to it: totals and averages across every Meridian vehicle in ADP (about 4.7M VINs in staging). Every authorized caller gets the same population shape, whatever their role or `fleetId`. The route reads no `scope` query parameter.

The population is never a per-vehicle list. `_build_population_block` (`index.py`) copies each field by name from the precomputed rollup and requires its type (integer counts, finite numbers no larger than a browser holds exactly, strings; null only for `avgMonthsToCrossover`, `modelYear` and `avgCostPerMile`); the rollup's per-VIN `topCrossovers`, its `evidence` and its `scope` field never reach the response. Strings are capped at 128 characters. A final check refuses the block if a key that identifies a vehicle, fleet, owner, driver, person or device appears at any depth (`vin`, `vehicleId`, `fleetId`, anything containing `owner`, `driver`, `email`, `phone`, `thing`, `device`, `customer`, `address` and similar; case, underscores and hyphens ignored), or if any string contains a VIN.

A population problem never fails the fleet half. `_load_population` reads the rollup once per request; when it can't be used, `population` is `null` and `populationUnavailable` says why:

| `populationUnavailable.reason` | Meaning | `lastComputedAt` |
|---|---|---|
| `not_computed` | No rollup exists yet (object missing, or `ATHENA_OUTPUT_LOC` unset). | `null` |
| `stale` | The rollup is 26 hours old or more (`ADP_ROLLUP_MAX_AGE_SECONDS`, the same rule `adp_rollup.load_adp_rollup` uses). | its `computedAt` |
| `read_failed` | The S3 read failed for another reason (access denied, throttling, timeout). The error type is logged. | `null` |
| `unexpected_shape` | The object isn't a JSON object; its `computedAt` is missing, has no UTC offset or is in the future; or a field is missing, has the wrong type (counts must be integers, averages finite numbers) or a per-vehicle key or VIN-shaped value appeared. | its `computedAt` if a string, else `null` |

**Computation:**

- The rollup is precomputed on an hourly schedule (EventBridge rule `FleetAdpRollupRefreshRule`) to avoid API Gateway's 29-second timeout. Athena queue delay alone has reached 354s (`issues/2026-09-25-fleet-lifecycle-athena-queue-delay-504/`).
- Fresh rollups are written to `{ATHENA_OUTPUT_LOC}_cache/adp-lifecycle-rollup-v1.json` with a `computedAt` timestamp. The route never computes the population live.

**Response shape (200 OK):**

```text
{
  "summary": {...}, "fleetMonthlyTrend": [...], "rows": [...],   fleet block, unchanged
  "provenance": "simulated", "computedAt": "2026-10-02T21:00:00+00:00",
  "population": {                                                null when unavailable
    "computedAt": "2026-10-02T21:28:48+00:00",
    "windowMonths": 36,
    "horizonMonths": 36,
    "assumptions": {"purchasePriceUsd": 60000, "straightLineLifeMonths": 120},
    "summary": {"totalVehicles": 4670890, "sellRecommendedCount": 14312, "sellSoonCount": 7447,
                "healthyCount": 3686838, "insufficientDataCount": 962293, "avgMonthsToCrossover": 16.0},
    "monthlyTrend": [{"yearMonth": "2023-10", "avgMaintenance": 21.4, "vehicleCount": 4200000}],
    "cohorts": [{"model": "Azimuth", "modelYear": 2022, "vehicles": 106247, "sellRecommendedCount": 3114,
                 "sellSoonCount": 1506, "healthyCount": 82124, "insufficientDataCount": 19503,
                 "avgMonthlyMaintenance": 21.6, "avgCostPerMile": 1.03}],
    "provenance": "simulated"
  },
  "populationUnavailable": {"reason": "stale", "lastComputedAt": "..."}   only when population is null
}
```

**Window:** The rollup uses `FI_LIFECYCLE_WINDOW_MONTHS` (default 36), independent of the `FI_WINDOW_MONTHS` (default 12) used by cost-per-mile routes. The population always carries its own `horizonMonths` (36); a caller's `horizonMonths` applies to the fleet block only.

**Purchase price assumption:** The rollup prices every population vehicle at 60,000 USD, depreciated straight-line over 120 months ($500/month). This is returned in `population.assumptions` and shown in the UI next to the population figures.

**UI presentation:** `LifecycleView` makes one `/lifecycle` request per page load and shows two sections on one page for every FI user: "Your fleets" (the fleet block; the fleet filter applies) and "All Meridian vehicles (ADP)" (from `population`, with its own "as of" and a note that it is not filtered by fleet). When the population can't be shown, that section reads "Unavailable" with a reason; it never shows zeros. There is no scope toggle.

### Precomputed views (Lifecycle and cost-per-mile)

`GET /lifecycle` is the CMS landing page, and Athena on-demand queue time is unbounded (up to 354s observed) while API Gateway stops waiting at 29s. So no request reads Athena: the scheduled refresh reads every row and publishes one small view per scope, and each route reads one view (`lifecycle_cache.py`; issues `2026-09-25-fleet-lifecycle-athena-queue-delay-504` and `2026-10-06-fi-lifecycle-cache-fleet-scale`).

- **Refresh:** EventBridge rule `FleetLifecycleCacheRefreshRule`, hourly at minute 50 (`cron(50 * * * ? *)`; every 10 minutes until 2026-10-08, see `issues/2026-10-08-fi-lifecycle-refresh-athena-load/`), invokes the Lambda with `{"fleetIntelligenceTask": "refresh-lifecycle-cache"}`. It reads the lifecycle-window cost rows, the tire-health rows and the cost-window cost rows from Athena (polling every 4s; each query polls until the refresh's 840s deadline, the Lambda timeout less 60s), reads the vehicles' metadata once with BatchGetItem, and builds the views. <!-- verify: grep -n 'FleetLifecycleCacheRefreshRule\|Schedule.cron(minute="50")' deployment/stacks/ui_stack.py -->
- **Memory:** the Lambda has 1024 MB, raised from 512 MB after the refresh that re-reads the daily cost snapshot peaked at 510 MB on 2026-10-28 (`issues/2026-10-28-fi-snapshot-refresh-memory-near-limit/`). Read the peak from the `Max Memory Used` field of the refresh runs' REPORT lines. <!-- verify: grep -n -A1 'test_ui_stack_fi_memory.py' deployment/stacks/ui_stack.py | grep memory_size; grep -n '^_FI_MEMORY_MB' deployment/stacks/tests/test_ui_stack_fi_memory.py -->
- **Views:** under `{ATHENA_OUTPUT_LOC}_cache/fi-views-v2/w{window}/`, gzipped JSON, one per scope (`all`, and `fleet-<sha256 of the fleetId>` per fleet):
  - `lifecycle` (lifecycle window): per-vehicle lifecycle facts, with the crossover computed at the 600-month maximum horizon so any `horizonMonths` is answered without re-analysis, plus the fleet's monthly trend.
  - `series` (lifecycle window): per-vehicle cost series for `/lifecycle/{vehicleId}`, in 16 shards by a hash of the vehicleId, each with `vehicleMeta` (purchase price and provenance) for its own vehicles. <!-- verify: grep -n "^SERIES_SHARDS" services/fleet_intelligence/lifecycle_cache.py -->
  - `cpm` (cost window): the `/cpm` results for `groupBy=vehicle|oem|model|fleet`, `/cpm/outliers` and `/cost`, built from the daily cost snapshot and published under `_cache/fi-cost-views-v1/w{window}/` with its own manifest (see "Cost views and cost actions").
- **Generations:** each refresh writes its views under a new generation id, then `manifest.json` last. Readers take the generation from the manifest, so they never mix two refreshes. A refresh does not write the manifest when the published one was computed later (two refreshes can overlap), so a slow run never puts older views back. After a successful refresh, `lifecycle_cache.prune` deletes superseded generations of each published window: it re-reads the current manifest, keeps its generation, every newer one (a refresh still writing) and the two before it, and deletes the rest, at most 50 per run; a missing or malformed manifest deletes nothing, and a failing prune is logged, never raised. The role's `s3:DeleteObject` reaches only `fi-views-v2/w*/2*Z-*/*` and `fi-cost-views-v1/w*/2*Z-*/*` (no manifest, snapshot, rollup artifact or Athena result). The results prefix's 7-day expiry is the backstop. <!-- verify: grep -n "^PRUNE_KEEP_OLDER\|^PRUNE_MAX_GENERATIONS" services/fleet_intelligence/lifecycle_cache.py -->
- **Failures stay narrow:** with the deployed windows (36 and 12 months, so two manifests), each window builds and publishes on its own: a failed lifecycle build, such as unreadable vehicle metadata, still publishes the cost-per-mile views, and the refresh then raises. With equal windows there is one manifest, published only when everything was built. A scope whose rows the analysis refuses is published as not computed and only requests for that scope answer 500, as they did when the analysis ran per request; a cost-per-mile grouping works the same way. The refresh's log line and result count them (`notComputed`), and an ERROR line names each one.
- **Vehicle metadata:** `/lifecycle` shows make, model, year and purchase price, and `/lifecycle/{vehicleId}` the purchase price and provenance, all as of the published views (one metadata read per refresh feeds both), so they agree, and neither reads DynamoDB. After an edit both change at the next successful refresh (up to 6 hours while refreshes fail); `computedAt` says when. A vehicle with no vehicles-table row is priced 60,000 with provenance `simulated`, as before.
- **Scope:** a fleet's views are built from the rows whose stamped `fleetId` equals that fleet exactly; a row without one belongs only to the all-fleets view. A fleet the manifest doesn't list has no rows (an empty 200, not portal-wide). A view whose scope, generation, kind or window differs from the request, or a fleet view holding a fact stamped with another fleet, is refused.
- **ADP rollup refresh:** EventBridge rule `FleetAdpRollupRefreshRule`, every 1 hour, invokes the Lambda with `{"fleetIntelligenceTask": "refresh-adp-rollup"}`. The refresh runs 4 concurrent Athena queries (summary, monthly trend, cohorts, top-N crossovers; `adp_lifecycle_rollup.sql`) and polls them every 4s; the Lambda timeout is 900s. `/lifecycle` reads this artifact for its population block (totals only). <!-- verify: grep -n "FleetAdpRollupRefreshRule\|rate(1 hour)" deployment/stacks/ui_stack.py | head -1 -->
- **Unavailable:** a missing, malformed, future-dated or older-than-6h manifest, or a missing or malformed view, answers **503** at once with `reason` (`not_computed`, `stale`, `unexpected_shape`, `read_failed`), `lastComputedAt` and `Retry-After`. After a deploy that changes the view format, routes answer 503 `not_computed` until the next scheduled refresh (at most an hour) or a manual one, so invoke one by hand straight after such a deploy; `/lifecycle/{vehicleId}` does so for a series shard published before shards carried `vehicleMeta`.
- **Staleness:** every response carries `computedAt` (when the Athena rows were read).
- **Alarms** (issue `2026-10-06-fi-refresh-has-no-alarm`): every refresh run prints one CloudWatch embedded-metric record to stdout (namespace `CMS/FleetIntelligence`, dimension `Stage`): `LifecycleRefreshSucceeded` and `LifecycleRefreshFailed` (1/0), `LifecycleScopesNotComputed`, `LifecycleRefreshSeconds`. Three alarms read them: `cms-{stage}-ui-fi-lifecycle-refresh-failing` (2 or more failed runs in 3 hours), `…-fi-lifecycle-scopes-not-computed` (any in 2 hours) and `…-fi-lifecycle-views-stale` (no success in 2 h 30 min, two runs in a row; it reads `FILL(m, 0)`, so a timed-out or unscheduled refresh that writes no record at all alarms too). The hourly ADP rollup refresh (`refresh-adp-rollup`) prints its own record, `AdpRollupRefreshSucceeded` / `AdpRollupRefreshFailed`, read by `…-fi-adp-rollup-refresh-failing` (2 or more failed runs in 3 hours) and `…-fi-adp-rollup-views-stale` (no success in 3 hours, `FILL(m, 0)`), on the same operator topic. `POST /moves` prints a `MoveFleetMismatch` record when its post-write fleet check finds a moved vehicle outside the move's fleet (no alarm on it yet; `docs/fi-rebalancing-api.md` § 6). <!-- verify: grep -n "_METRIC_ADP_ROLLUP_\|_METRIC_MOVE_FLEET_MISMATCH =" services/fleet_intelligence/index.py services/fleet_intelligence/moves.py --> The periods follow the hourly schedule (issue `2026-10-08-fi-lifecycle-refresh-athena-load`). ALARM and OK go to `cms-{stage}-ui-security-operators`. Query the metrics with the `Stage` dimension, or they return nothing. <!-- verify: grep -n "fi-lifecycle-refresh-failing\|fi-lifecycle-scopes-not-computed\|fi-lifecycle-views-stale" deployment/stacks/ui_stack.py -->
- **Measured at 4,250 vehicles** (2026-10-06, temporary copy of the 512 MB Lambda): Lifecycle 0.3–0.7 s warm and 1.6–2.0 s cold, cost-per-mile 0.2–0.4 s warm and 1.4–1.6 s cold, a 503 for a missing view 0.1 s warm and 1.2 s cold. Building the views takes ~16 s of the refresh (peak 251 MB). Details in `issues/2026-10-06-fi-lifecycle-cache-fleet-scale/`.
- **Manual refresh:**
  ```bash
  # Lifecycle and cost-per-mile views
  aws lambda invoke --region us-west-2 --function-name <FleetIntelligenceFunction> \
    --cli-binary-format raw-in-base64-out \
    --payload '{"fleetIntelligenceTask":"refresh-lifecycle-cache"}' \
    --cli-read-timeout 900 /tmp/out.json

  # ADP rollup cache
  aws lambda invoke --region us-west-2 --function-name <FleetIntelligenceFunction> \
    --cli-binary-format raw-in-base64-out \
    --payload '{"fleetIntelligenceTask":"refresh-adp-rollup"}' \
    --cli-read-timeout 900 /tmp/out.json
  ```

## Testing

The module uses dependency injection for both `athena_client` and `ddb_client` to enable unit testing without AWS credentials. Tests pass `botocore.stub.Stubber`-backed clients directly.

```python
from botocore.stub import Stubber

athena_stub = Stubber(boto3.client("athena", region_name="us-east-1"))
ddb_stub = Stubber(boto3.client("dynamodb"))

# Stub responses for run_query and _scan_vehicles_table
# ...

rows = adp_source.fetch_cost_rows(
    vehicle_ids=None,
    window_months=12,
    athena_client=athena_stub,
    ddb_client=ddb_stub,
)
```

The live tests (`LIVE_TESTS=1`, for example `tests/test_adp_rollup_live.py`) run as your own principal, which is usually a Lake Formation admin. They check the SQL against real data, not the role's grants. To check the grants, invoke the deployed Lambda. `deployment/stacks/tests/test_ui_stack_fleet_intelligence_adp_grants.py::test_every_adp_table_the_code_reads_is_granted` checks that every `adp_{stage}_<db>.<table>` the code reads has a Glue and S3 grant. The ADP-side Lake Formation grant is pinned in ADP's `platform-foundation/tests/test_governance_cms_share.py`.

## Maker reads: investigation and diagnostics

The quality agent dispatches read-only SOVD requests (diagnostic trouble code reads, vehicle identity reads) through CMS to investigate fault patterns. Rows written through the internal API carry `purpose: "quality_investigation"` and `issuedBy: "avx-quality-agent"` as metadata.

**No fleet DTC history for maker reads:** The response handler (`services/commands/command_response_handler.py`) checks the commands row's `purpose` field when processing a SOVD response. For `purpose == "quality_investigation"` rows it skips `_write_dtc_history_rows`, so the fleet's DTC history does not include investigation reads, and it stores an allowlisted projection of the sidecar's answer on the row rather than the raw response. The row shows in the vehicle's `GET /api/commands/{vehicleId}` history like any other command, with no investigation id (spec: a fleet sees that the maker read its car).

**CS projection:** The Connected Services portal's Diagnosis workbench shows the reads in its "Cars asked" table, from the `vehicleReads` field that `services/fleet_intelligence/maker.py` `project_investigation_result` adds to the investigation result. For each car asked it carries:
- Role (affected or control)
- Whether the car answered ("No answer" on screen when it didn't)
- Codes with their status, and freeze-frame values when present
- Software and hardware versions per ECU, actual and expected
- When it answered (`readAt`); the investigation carries one `askedAt` for all cars, which is what the workbench shows

Each VIN passes the same format check `_vin_list` uses, free text is capped with `safe_text`, and attestation, driver data, location and trip fields are dropped.

## Known Limitations

- **No partition pruning**: ADP's curated tables are unpartitioned, so fleet-scoped queries do not
  reduce bytes scanned significantly. Measured 2026-09-13: scoping cut vin binds 83% (213 → 36) but
  bytes scanned only 1.9% (33,530,104 → 32,901,875). `vin IN (...)` is a row filter, not a partition
  prune, so scoping buys correctness of the returned set — **not** cost savings.
  <!-- verify: grep -n "ADP curated partitioning" .kiro/specs/2026-09-10-cms-fleet-intelligence-adp-consumer/decisions.md -->
- **`fleet_id` is NOT an access control.** It selects which rows are returned; it does not decide
  who may ask. These routes carry a Cognito authorizer (authentication) but the handler reads no
  identity at all — no `cognito:groups`, no `custom:fleetIds` — so any authenticated caller may pass
  any `fleetId`. Do **not** treat this as a tenant boundary, and do not copy the pattern into a new
  endpoint expecting it to isolate anything. Tracked as follow-on
  `Fleet Intelligence scope is not authz` P2; a fix must gate `groupBy=fleet` as well, since that
  already returns every fleet broken out.
  <!-- verify: grep -cE "claims|requestContext|cognito:groups|custom:fleetIds" services/fleet_intelligence/index.py -->
- **Maintenance records**: read-only. PM schedules are written to DynamoDB, not sourced from ADP.
- **Provenance is module-level**: set at Lambda cold start via `ADP_DATA_PROVENANCE` env var. Cannot flip per-request.
- **`tire_health` is now read by `GET /lifecycle`** (v1 spec `2026-09-14-cms-fleet-lifecycle-view`; supersedes `2026-09-10-adp-consumer` § D11 deferral). Two Athena scans per cache refresh (cost rows + `tire_health`), not per request; see "Precomputed views (Lifecycle and cost-per-mile)".

## Cross-Account Access

FI requires Lake Formation grants from the ADP account. See [Fleet Intelligence prerequisites](../../docs/DEPLOYMENT.md#fleet-intelligence-prerequisites) in the deployment guide.
