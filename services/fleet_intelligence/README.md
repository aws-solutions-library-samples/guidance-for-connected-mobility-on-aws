# Fleet Intelligence

Fleet Intelligence (FI) answers the money and upkeep questions a fleet operator has about their cars: what each
car costs per mile, when it is worth selling, which cars have open recalls or unrepaired faults, which
preventive maintenance is due, and (for rental fleets) where cars should be moved. It also gives the carmaker's
Connected Services portal its fault-pattern and quality screens.

FI needs the paired Automotive Data Platform (ADP) guidance, which holds the cost, recall, fault and maintenance
data. Warranty claims come from the companion Dealer Management System (DMS) guidance.

## What it does

- **Cost per mile and energy**: cost per mile by fleet, model, maker or vehicle, the monthly trend, the cars whose
  cost or energy spend is out of line, and the depot vs public charging split. See
  [Cost views and cost actions](#cost-views-and-cost-actions).
- **Lifecycle**: for each car, the month its upkeep overtakes its remaining value, so you know when to sell; next
  to it, the same figures for every Meridian vehicle in ADP. See
  [Population block](#population-block-the-adp-rollup-next-to-the-fleet).
- **Recalls and warranty**: which recalls cover your cars and whether each is fixed, warranty coverage per car, and
  money recovered from paid claims. See [Recall and warranty views and groundings](#recall-and-warranty-views-and-groundings).
- **Fleet health and preventive maintenance**: open and cleared fault codes, health findings, and PM plans with
  their due and overdue cars. See [Fleet health, PM plans and fault groundings](#fleet-health-pm-plans-and-fault-groundings).
- **Groundings**: keep a car off the road for a safety recall or an unrepaired fault, and return it once it is
  fixed. See [Returning cars to service](#returning-cars-to-service).
- **Rebalancing (rental and depot fleets)**: utilization, demand forecast, too many or too few cars per location,
  and recorded moves. See [`docs/fi-rebalancing-api.md`](./docs/fi-rebalancing-api.md).
- **Action Queue**: the paired Agentic Vehicle Experience (AVX) guidance turns findings into recommendations; when
  an operator approves one, AVX calls FI to record the cost action, grounding or move.
- **Carmaker screens**: fault patterns, quality signals, digital thread, software campaigns and the diagnosis
  workbench in the Connected Services portal. See
  [`population-api.md`](../../modules/connected_services_ui/docs/population-api.md).

## How it works

FI is one AWS Lambda function behind the `/api/v1/fleet-intelligence` API routes. Its figures are plain arithmetic
in code (`cpm.py`, `lifecycle.py`, `recall_source.py`); no language model is involved anywhere.

**Routes never query Athena.** ADP's data is read through Amazon Athena, across accounts, and an Athena query can
wait in a queue for minutes (354 s has been seen) while API Gateway gives up after 29 s. So scheduled refreshes
read the data and write small, ready-made views to Amazon S3, and each route reads one view. Every answer carries
`computedAt` (or `computed_at`), so a screen can say how old its figures are.

**Unavailable is never zero.** A missing, old or malformed view answers 503 with a `reason`, and screens show
"Unavailable" rather than empty tables or zeros.

**Every figure says where it came from.** Cost, cost-per-mile and lifecycle answers carry `provenance`:
`simulated`, `measured`, `derived` or `reference`. A figure built from simulated inputs is simulated
(`provenance.py`). The value comes from the `ADP_DATA_PROVENANCE` setting, one per deployment. Fleet-health reads
carry `"provenance": "generated"`. Recall and warranty reads carry `computed_at` instead; cost actions, PM plans
and groundings carry neither.

**What each refresh reads:**

| Refresh | Runs | Reads | Feeds |
|---|---|---|---|
| Lifecycle and cost | hourly at minute 50 | ADP cost rows, ADP `tire_health`, and once a day ADP's `fleet_cost` views | `/lifecycle`, `/cpm`, `/cost`, `/energy` |
| ADP rollup | hourly | ADP lifecycle totals for every vehicle | the `population` block of `/lifecycle` |
| Recall and warranty | hourly | ADP `fleet_recall` views, DMS warranty claims | `/recalls`, `/vehicles/{vin}/recalls`, `/coverage`, `/warranty/*` |
| Fleet health | hourly at minute 47 | ADP `fleet_health` views, AVX findings | `/faults`, `/health-findings`, `/pm/compliance` |
| Population | hourly at minute 52 | ADP engineering, OTA and ingest tables | `/population/*` |
| Rebalancing | daily at 06:40 UTC | ADP `fleet_rebalance` views (utilization, bookings forecast, gaps, move outcomes), CMS fleet locations | `/utilization`, `/demand`, `/gaps`, `/moves` |
| Simulated return to service | hourly at minute 55 | groundings, health and recall views | returns repaired demo cars to service |

Rule names, cache paths and alarms: [Refresh schedule and alarms](#refresh-schedule-and-alarms).
<!-- verify: grep -n 'Schedule.cron\|Schedule.rate(Duration.hours(1))' deployment/stacks/ui_stack.py -->

## Who can see what

- **Fleet routes** need a Cognito sign-in. A cross-fleet group (`platform-admin`, `fleet-viewer`) may ask for any
  fleet or all fleets. A scoped group (`fleet-operator`, `fleet-guest`, `dispatcher`) must name a `fleetId` from its
  own `custom:fleetIds`. A refused request gets a plain 403 that names neither the fleet nor the reason
  (`_auth.authorize_fleet_scope`, `index._authorize_or_403`).
- **Writes** (cost actions, groundings, PM plans, moves) also need write standing: only `platform-admin` and
  `fleet-operator` write, and `fleet-viewer` without `fleet-operator` stays read-only (`_auth.has_write_standing`). Routes keyed by a vehicle take the fleet from CMS's vehicle
  registry, never from the request.
- **Carmaker routes** (`/population/*`) are open to `connected-services`, `product-engineer` and `platform-admin`;
  only `product-engineer` can start, decide or decline an investigation or issue a campaign. A maker grant counts
  only for a token issued to the Connected Services portal's own sign-in client (`CS_PORTAL_CLIENT_ID`); a fleet
  group gets 403.
- **Internal routes** for AVX jobs that act with no person's token are on a separate, IAM-only API
  (`FiInternalApi`). Its resource policy admits three AVX roles: the auto-approver, the simulated fleet operator
  and the Tier 2 scheduler. Each route then checks for its one role. See
  [Internal routes for AVX](#internal-routes-for-avx).

## Cost views and cost actions

The Cost screen and the cost-per-mile routes take every figure from two ADP views in `adp_{stage}_fleet_cost`:

- `vehicle_cost_monthly`: one row per managed vehicle and month. Energy, lease and insurance come from
  `fleet_cost_events`, maintenance from `service_records` (warranty work left out), miles from
  `fleet_ops.daily_usage`. `cost_per_mile` is null below the minimum miles.
- `vehicle_cost_baseline`: compares each month with the car's own recent months and with same-model cars in the
  same month, and flags `is_outlier` (total cost) and `is_energy_outlier`. The thresholds are ADP settings in
  `cost_parameters.sql`: total cost when both ratios are at least 1.30 (6-month own window, at least 300 miles, a
  cohort of at least 20); energy cost per mile when both energy ratios are at least 1.10 and the extra energy spend
  is at least $20 a month.
  <!-- verify: grep -n "AS threshold\|AS own_window_months\|AS min_miles\|AS min_cohort\|AS energy_threshold\|AS energy_min_excess_usd" platform-foundation/source/data-products/fleet_cost/cost_parameters.sql  (ADP repo) -->

The `/energy` route also reads ADP's `vehicle_energy_monthly`. The data is monthly, so FI reads all three views
into a snapshot once a day (timing: [Daily cost snapshot](#daily-cost-snapshot)). A car belongs to the fleet on its
CMS vehicle row at refresh time, not ADP's `fleet_id`.

What the routes return:

- `/cpm` groups cost per mile by `model`, `oem` (the maker), `fleet` or `vehicle`. `model` is what the Cost per mile
  page charts (`Unknown` when ADP has none).
- `/cpm/outliers` lists the flagged cars for the data month, each with `flag` `total`, `energy` or `both`.
- `/cost` gives the latest data month's summary and breakdown and the monthly trend; `summary` and `breakdown` are
  null for a scope with no data.
- `/energy` gives, for the same month, kWh, energy cost, cost per kWh and the depot vs public split for the scope,
  each fleet and each car, with ADP's energy outlier flag. A ratio is null when its kWh is 0. It answers 503
  `not_computed` before the first snapshot with energy rows and `read_failed` when that snapshot's energy read
  failed.

The old `/api/v1/tco/*` routes and the `cms-{stage}-storage-vehicle-costs` table are gone. The Lifecycle routes
still read their own maintenance series through `adp_cost_rows.sql` ([Lifecycle cost rows](#lifecycle-cost-rows)).

**Cost actions.** When an operator approves a cost recommendation in the Action Queue, AVX calls
`POST /cost-actions` with that operator's own token, and the action counts as done once CMS records it. The caller
needs write standing on the car's fleet; a repeated call for the same `finding_id` writes nothing new.
`GET /cost-actions` lists the newest 200 for a `fleetId` or `vehicleId` (`truncated: true` when there are more),
never shows the VIN or the approver, and says in `decidedByYou` whether the caller approved it. Table layout:
[Cost-actions table](#cost-actions-table).

## Lifecycle

`GET /lifecycle` is the CMS landing page. It returns your fleets' lifecycle and, next to it, the same figures for
every Meridian vehicle in ADP. `GET /lifecycle/{vehicleId}` gives one car's sell-timing analysis, month by month.

The Lifecycle page makes one request per load and shows two sections: "Your fleets" (the fleet filter applies) and
"All Meridian vehicles (ADP)" (not filtered by fleet, with its own "as of"). There is no scope toggle.

### Population block: the ADP rollup next to the fleet

The `population` object holds totals and averages across every Meridian vehicle in ADP (about 4.7 million VINs in
staging). Every caller gets the same shape, whatever their role or `fleetId`; the route reads no `scope`
parameter. An hourly refresh computes it ahead of time; the route never computes it live.

- **Never a per-car list.** `_build_population_block` (`index.py`) copies each field by name and checks its type.
  The rollup's per-VIN `topCrossovers`, its `evidence` and its `scope` never reach the response. Strings are capped
  at 128 characters. The block is refused if a key that identifies a vehicle, fleet, owner, driver, person or device
  appears at any depth (`vin`, `vehicleId`, `fleetId`, anything containing `owner`, `driver`, `email`, `phone`,
  `thing`, `device`, `customer`, `address` and similar), or if any string contains a VIN.
- **Never fails the fleet half.** When the rollup can't be used, `population` is `null` and `populationUnavailable`
  says why (`not_computed`, `stale`, `read_failed`, `unexpected_shape`; see
  [Population reasons and shape](#population-reasons-and-shape)). The page then says "Unavailable" with the reason.
- **Window.** The rollup uses `FI_LIFECYCLE_WINDOW_MONTHS` (36), separate from the 12-month `FI_WINDOW_MONTHS`
  that cost per mile uses. It always reports its own `horizonMonths` (36); a caller's `horizonMonths` applies to the
  fleet block only.
- **Purchase price.** Every population car is priced at 60,000 USD, written off straight-line over 120 months
  ($500 a month). This is in `population.assumptions` and shown next to the figures.

## Recall and warranty views and groundings

The Recalls & Coverage page, the vehicle page's Service, Recalls & Warranty tab and the overview's recall and
warranty tiles read these routes. ADP decides which cars a recall covers and whether it is fixed; DMS decides
warranty eligibility and pays claims. CMS reads both and records groundings.

- `/recalls` lists each campaign that matches at least one of the fleet's cars, with CONFIRMED and POPULATION
  counts, how many are fixed and grounded, and the safety text word for word. `/recalls/{campaignId}/vehicles`
  lists the matching cars with match basis and fix status.
- `/vehicles/{vin}/recalls` lists every campaign for one car with `remedied`, and its groundings.
  `/vehicles/{vin}/coverage` gives its warranty coverage per coverage group.
- `/warranty/summary` gives money recovered this year and by month (DMS paid claims) and cars whose coverage ends
  within 30 days. `/warranty/claims` lists DMS's claims and open warranty candidates.

The recall and warranty views are published separately, so a failed DMS read leaves recalls current. A view older
than 26 hours (`RECALL_MAX_AGE_SECONDS`), missing or malformed answers as unavailable. A VIN outside the managed
cars answers `available: false` with `reason: not_in_cohort`. Screens show "no open recalls" only when `available`
is true.
<!-- verify: grep -n "^RECALL_MAX_AGE_SECONDS" services/fleet_intelligence/recall_source.py -->

**Groundings** are stored in `cms-{stage}-storage-vehicle-groundings`, keyed by `vehicleId` and `actionId`, so a
replayed grounding writes nothing (a replay with a different body answers 409). The `open-groundings-index`
(`openFleetId`, `groundedAt`) lists a fleet's open groundings. `POST /groundings` is called by AVX with the
approving operator's token; the approver recorded is the token's `sub`.

## Fleet health, PM plans and fault groundings

The Service page (`/alerts/maintenance`: Faults, Health findings and Recommendations tabs), the PM Compliance page
(`/pm-compliance`) and the vehicle page's grounding banner read these routes. Request and response shapes:
[`docs/fleet-health-api.md`](./docs/fleet-health-api.md).

- **Faults:** `/faults` (one row per car and code, open or cleared, most severe first, paged), `/faults/summary`
  (per fleet, code and severity, with grounded-car counts) and `/vehicles/{vin}/faults`.
- **Health findings:** `/health-findings` lists AVX's health findings for the fleet.
- **PM plans:** `GET`/`POST /pm/plans` (list, create), `PUT /pm/plans/{planId}` (change interval, scope or start
  date) and `POST /pm/plans/{planId}/complete` (record the work done). A plan has one of six task codes
  (`TIRE_ROTATION`, `BRAKE_INSPECTION`, `SCHEDULED_MAINTENANCE`, `HV_BATTERY_CHECK`, `CABIN_FILTER`, `OIL_CHANGE`),
  an interval in days or miles, and a scope (powertrains, models, model years or one car). Plans live in
  `cms-{stage}-storage-pm-plans` and flow to ADP, whose `pm_vehicle_status` view works out each car's due status.
  `/pm/compliance` reads that status. <!-- verify: grep -n -A2 '^TASK_CODES = (' services/fleet_intelligence/pm_plans.py -->
- **Retired:** the old PM schedules table has been removed. `GET /pm/schedules` returns the `/pm/compliance` rows;
  its two `POST`s answer 410.

## Returning cars to service

`POST /groundings/{vehicleId}/return-to-service` ends a car's open groundings, or answers 409 with a `reason`:

- `not_grounded`
- `fault_not_repaired`: a grounded fault code has no repair recorded yet. A repair counts when ADP's health view
  has a `repairRef` and `repairedOn` is on or after the code's `lastSeen`, with data under a day old.
- `health_cache_unavailable`: the health view can't be read or is malformed.
- `open_safety_recall`: an unfixed do-not-drive recall, or a safety recall the car is CONFIRMED for (with
  `campaign_ids`).
- `recall_status_unavailable`: the recall view can't be read, or the car has left CMS management. This fails
  closed, so a grounded car that leaves CMS can't be returned here.

### Operator override: return a car whose fault is gone

If a fault code has dropped out of ADP's health data, the normal route can never pass. The vehicle page then
offers "Return without a repair record…", which calls
`POST /groundings/{vehicleId}/return-to-service-override` with exactly `{"reason": "<10-500 characters>"}`
(contract: [`fleet-health-api.md` § 4.3](./docs/fleet-health-api.md)).

- **Who:** `platform-admin` or the car's fleet operator. The returner recorded is the token's `sub`; any other body
  key is 400.
- **Refused (409, nothing written):** no open grounding or no open FI fault grounding (a recall grounding is never
  ended this way); an open safety recall or unreadable recall status; health data not current; any fault row for
  the car that is stop-driving (`p0`, or of unknown band) and not cleared (`current_stop_driving_fault`); or the
  fault feed isn't live (`fault_feed_not_live`: the newest fault sighting is missing, unreadable or more than 2
  days older than the data date). A missing stop-driving row only means something on a live feed.
- **Record:** each closed row gets `returnedByKind` `operator_override`, `overrideReason` and `returnEvidence`.
  The log line never includes the reason text.
- **The service booking:** afterwards FI asks DMS to cancel the unused fault booking
  (`POST /api/dms/fleet/repair-orders/cancel-fault-bookings`, with the operator's token, `DMS_API_ENDPOINT`,
  https only, 8 s). DMS cancels a `Draft` booking whose every line is one of the closed codes and keeps one that
  has started, finished, has other work or is already closed. The result is stored on each row as
  `overrideBookings`. The return never waits on this step, and a failure doesn't undo it.
- **Retry:** `POST /groundings/{vehicleId}/override-bookings` with `{}` re-runs the cancel for a car whose override
  has no `done` booking record (contract: § 4.5). It refuses (409, no DMS call) with `grounded`,
  `nothing_to_cancel`, or the override's health checks; a car with a current stop-driving fault keeps its booking.
- **Shown:** the Service & recalls tab's "Grounding history" lists returned groundings with who returned them
  ("Fleet operator (override)" and the reason, "Simulated fleet operator" or "Fleet operator") and a "Service
  booking" column (cancelled count and why each kept booking was kept; no ids). FI Agent activity doesn't show
  returns.

**Typed count.** Where one approval grounds or books more than 10 cars (the fleet-health group card, the recall
group approve, the overview tile's approve dialog), the confirm button stays disabled until the operator types the
car count ("Type N to confirm"). This is a browser check only; the server never sees a count.

### Simulated return to service

On the demo fleets, a scheduled job stands in for the operator who presses "Return to service" once a grounded
car is repaired. `SimOperatorReturnRule` runs it hourly at minute 55, after the minute-47 health refresh
(`sim_operator.run`).

- **Which fleets:** each id in `SIM_OPERATOR_FLEET_IDS` whose fleet row has `simOperatorReturnToService` set to
  `true` (`deployment/scripts/set_sim_operator_fleets.py`).
- **Which cars:** a car whose every open grounding is an FI grounding of that fleet: a fault grounding or a recall
  grounding that AVX approved. A car with any other grounding is left for a person. A recall-grounded car returns
  only once ADP marks the campaign fixed (from an ADP service record, or a DMS recall repair order that reaches
  Ready, Delivered or Invoiced).
- **Same checks as a person:** every return goes through `return_to_service_core`, the same function the route uses.
  A grounding that isn't an FI fault row of the run's fleet refuses the car (409 `not_fi_fault`).
- **Record:** returned rows get `returnedBySub` `simulated-fleet-operator`, `returnedByKind`
  `simulated_fleet_operator` and `returnEvidence`. Screens show "Simulated fleet operator", never a name.
- **Alarms:** `cms-{stage}-ui-sim-operator-errors` (any error in an hour) and `cms-{stage}-ui-sim-operator-stale`
  (no completed run in 3 hours).
- **Before switching it on:** `deployment/scripts/measure_sim_operator_dry_run.py` measures what it would do,
  read-only ([`docs/DEPLOYMENT.md`](../../docs/DEPLOYMENT.md)).

## Internal routes for AVX

These routes are on `FiInternalApi` (stack output `FiInternalApiEndpoint`), signed with SigV4. An unsigned POST
answers 403. The rule-approved move route, `POST /internal/moves`, is described in
[`fi-rebalancing-api.md` § 7](./docs/fi-rebalancing-api.md).

### Internal groundings route

On the four demo fleets, AVX's simulated fleet operator approves `ground_vehicle` items in the operator's place. It
has no person's token, so it calls `POST /api/v1/fleet-intelligence/internal/groundings`.
`internal_groundings.create_internal_grounding` runs every check before writing:

- **Caller:** the signed role must be exactly `AVX_SIM_OPERATOR_ROLE_ARN`, else 403.
- **Action:** the body names `actionId` (`AVX-ACT-<uuid>`). FI re-reads that Action from AVX's actions table (503 on
  a read error, 404 if missing). It must be a `ground_vehicle` Action, pending execution, approved by the
  simulated fleet operator, on a demo fleet (`DEMO_FLEET_IDS`). The rest of the body must match the Action, and
  the car's registry fleet must be the Action's.
- **Write:** the normal fault or recall grounding, with `approverSub` `simulated-fleet-operator` and
  `groundedByKind` `simulated_fleet_operator`. The hourly job above returns the car later.
- **Shown:** queue items say "Approved by the simulated fleet operator"; Agent activity and the vehicle's
  "Grounded by" column say "Simulated fleet operator".

### Internal diagnostic-reads routes

AVX's quality agent investigates a fault pattern by reading fault codes and ECU versions from a sample of cars. Its
scheduled job has no person's token, so it uses two routes:

- `POST /api/v1/fleet-intelligence/internal/diagnostic-reads` sends a phase of reads.
- `POST /api/v1/fleet-intelligence/internal/diagnostic-reads/results` fetches their answers.

How it behaves:

- **Caller:** only the Tier 2 scheduler role (`AVX_TIER2_ROLE_ARN`); any other caller gets 403.
- **Read-only:** `phase` must be `dtcs` or `identity`, sent as `read_dtcs` or `read_identity`. Anything else (a
  clear, a routine) answers 400, before any lookup or send.
- **Which cars:** AVX ranks the candidates and sends up to 200 per role (affected, control). FI keeps that order
  and picks the first cars that are connected and seen in the last 10 minutes, in a demo fleet, with a vehicle
  row. The same cars online give the same pick.
- **Limits:** at most 15 cars per investigation, and 60 per UTC day across all investigations (429 past that). AVX
  asks for 10 affected and 5 control cars by default.
  <!-- verify: git grep -n -E '^_(CEILING|MAX_CANDIDATES|DAILY_CAP) ' -- services/fleet_intelligence/internal_diagnostic_reads.py -->
- **Repeats:** a redelivered request (same `investigation_id`, `phase`, `attempt`) replays the first pick without
  sending again.
- **Results:** up to 60 command ids per request. Only investigation reads come back in full; any other id comes back
  as `not_found`. Answers carry fault codes (with status and freeze frame) or software and hardware versions per
  ECU, and no driver, location, trip or attestation data.
- **Fleet's view:** these reads appear in the car's command history (`GET /api/commands/{vehicleId}`), with no
  investigation id, so a fleet sees that the maker read its car. They are not added to the fleet's fault-code
  history.

Request and response shapes: [Diagnostic-reads shapes](#diagnostic-reads-shapes). To get cars ready for an
investigation, see [`docs/runbooks/quality-agent-pattern-sample-online.md`](../../docs/runbooks/quality-agent-pattern-sample-online.md).

**In the portal:** the Diagnosis workbench's "Cars asked" table shows each car's role, whether it answered ("No
answer" when not), its codes and freeze-frame values, its software and hardware versions (actual and expected),
and when it answered. This comes from the `vehicleReads` field that `maker.py` `project_investigation_result`
adds. VINs are format-checked, free text is capped, and attestation, driver, location and trip fields are dropped.

## Refreshing the views by hand

After a deploy that changes a view's format, routes answer 503 `not_computed` until the next scheduled refresh
(at most an hour). Run one by hand straight away:

```bash
aws lambda invoke --region us-west-2 --function-name <FleetIntelligenceFunction> \
  --cli-binary-format raw-in-base64-out \
  --payload '{"fleetIntelligenceTask":"refresh-lifecycle-cache"}' \
  --cli-read-timeout 900 /tmp/out.json
```

Other task names: `refresh-adp-rollup`, `refresh-recall-cache`, `refresh-health-cache`,
`refresh-population-cache`, `refresh-rebalance-cache` and `sim-operator-return`.

## Testing

Unit tests pass stubbed AWS clients (`botocore.stub.Stubber`) into the code, so they need no AWS credentials. For
example, `adp_source.fetch_cost_rows(vehicle_ids=None, window_months=12, athena_client=..., ddb_client=...)` takes
an Athena and a DynamoDB client wrapped in a `Stubber` (see `tests/test_adp_source.py`).

Live tests (`LIVE_TESTS=1`, for example `tests/test_adp_rollup_live.py`) run as you, and you are usually a Lake
Formation admin, so they check the SQL against real data but not the Lambda role's grants. To check the grants,
invoke the deployed Lambda. `deployment/stacks/tests/test_ui_stack_fleet_intelligence_adp_grants.py` checks that
every ADP table the code reads has a Glue and S3 grant (`test_every_adp_table_the_code_reads_is_granted`). The
ADP side's Lake Formation grant is pinned in ADP's `platform-foundation/tests/test_governance_cms_share.py`.

## Known limitations

- **Fleet filtering doesn't cut Athena cost.** ADP's tables aren't partitioned, so `vin IN (...)` filters rows but
  scans the same bytes. Measured 2026-09-13: fleet scoping cut the VINs sent by 83% (213 to 36) but bytes scanned
  by only 1.9% (33,530,104 to 32,901,875).
- **Maintenance records are read-only.** FI reads them from ADP and never writes them. PM plans are the
  exception: CMS stores them and sends them to ADP.
- **Provenance is per deployment**, from `ADP_DATA_PROVENANCE`. It can't change per request.
- **Lifecycle details lag edits.** Make, model, year and purchase price change at the next successful refresh (up
  to 6 hours while refreshes fail). A car with no vehicle row is priced at 60,000 with provenance `simulated`.

## Cross-account access

FI needs Lake Formation grants from the ADP account. See
[Fleet Intelligence prerequisites](../../docs/deployment-reference.md#fleet-intelligence-prerequisites) in the deployment
guide.

## Reference

### Environment variables

The FI Lambda's environment is exactly the 33 keys of `_EXPECTED_FI_ENV_KEYS` in
`deployment/stacks/tests/test_ui_stack_fleet_intelligence_adp_grants.py`, which the synthesized template must
match. `deployment/stacks/ui_stack.py` sets them at synth time. None is checked at cold start. The table-name keys
default to empty, so only the route or refresh that needs one fails when it is missing; other effects of a missing
key are in the table.
<!-- verify: python3 -c "import ast;t=ast.parse(open('deployment/stacks/tests/test_ui_stack_fleet_intelligence_adp_grants.py').read());print(next(len(n.value.elts) for n in t.body if isinstance(n,ast.Assign) and getattr(n.targets[0],'id','')=='_EXPECTED_FI_ENV_KEYS'))" -->
<!-- verify: awk '/^### Environment variables/,/^### Routes/' services/fleet_intelligence/README.md | grep -c '^| `[A-Z_0-9]*` |' -->

| Variable | Purpose | Example or effect when missing |
|---|---|---|
| `ADP_STAGE` | ADP database suffix, `staging` or `prod`; checked on use | `staging` |
| `ADP_REGION` | Region for Athena, where ADP's lake is | `us-east-1` |
| `ATHENA_WORKGROUP` | Athena workgroup | `cms-staging-analytics` |
| `ATHENA_OUTPUT_LOC` | S3 location for query results and every FI view | `s3://cms-staging-athena-results-<account>-us-east-1/fleet-intelligence/` |
| `ADP_DATA_PROVENANCE` | `simulated` (demo) or `measured` (real data) | the cost-row read fails; the ADP rollup falls back to `simulated` |
| `FI_WINDOW_MONTHS` | Months of cost data for cost per mile | `12`; no default, the request fails |
| `FI_LIFECYCLE_WINDOW_MONTHS` | Months for lifecycle, fleet and population | `36` (also the default) |
| `VEHICLES_TABLE_NAME` | CMS vehicles table: VIN to vehicle and fleet | `cms-staging-storage-vehicles` |
| `PM_PLANS_TABLE_NAME` | PM plans table | `cms-staging-storage-pm-plans` |
| `COST_ACTIONS_TABLE_NAME` | Cost-actions table | `cms-staging-storage-cost-actions` |
| `GROUNDINGS_TABLE_NAME` | Groundings table | `cms-staging-storage-vehicle-groundings` |
| `FLEET_LOCATIONS_TABLE_NAME` | Fleet locations: `/locations` and move destinations | `cms-staging-storage-fleet-locations` |
| `VEHICLE_MOVES_TABLE_NAME` | Vehicle moves: `/moves` and each approved move | `cms-staging-storage-vehicle-moves` |
| `FLEETS_TABLE_NAME` | CMS fleets table: `fleetType` decides rental, depot or neither | `cms-staging-storage-fleets`; unset answers `read_failed` |
| `AVX_ACTIONS_TABLE_NAME` | AVX actions, re-read when a move or internal grounding is approved | `vsa-staging-avx-actions` |
| `AVX_APPROVAL_RULES_TABLE_NAME` | AVX approval rules, re-read by the internal move route | `vsa-staging-avx-approval-rules` |
| `AVX_AUTO_APPROVER_ROLE_ARN` | The one role the internal move route admits | unset or malformed admits nobody |
| `AVX_AUTO_APPROVAL_BOUNDS_PARAM` | SSM parameter with the auto-approval bounds | `/vsa/staging/avx/fi-rebalancing/auto-approval-bounds` |
| `AVX_SIM_OPERATOR_ROLE_ARN` | The one role the internal groundings route admits | unset admits nobody |
| `AVX_TIER2_ROLE_ARN` | The one role the diagnostic-reads routes admit (`vsa-<stage>-tier2-scheduler-<region>`) | unset or malformed admits nobody |
| `AVX_FINDINGS_TABLE_NAME` | AVX findings (`vsa-{stage}-avx-findings`), read by the health and population refreshes | |
| `AVX_INVESTIGATIONS_TABLE_NAME` | AVX investigations (`vsa-{stage}-avx-investigations`), one investigation's detail | |
| `AVX_API_ENDPOINT` | AVX API the four population writes are forwarded to | empty answers 503 |
| `DIGITAL_THREAD_TABLE_NAME` | ADP digital thread table (`adp-{stage}-digital-thread`, read in `us-east-1`) | |
| `OTA_CAMPAIGNS_ISSUED_TABLE_NAME` | ADP issued OTA campaigns (`adp-{stage}-ota-campaigns-issued`, read in `us-east-1`) | |
| `COMMANDS_TABLE_NAME` | CMS commands table, written by diagnostic reads | empty answers 503 |
| `DMS_API_ENDPOINT` | DMS API for cancelling override bookings (same value as main_api's) | not https: the cancel records `failed` |
| `CS_PORTAL_CLIENT_ID` | Connected Services portal sign-in client; maker grants count only for its tokens | empty refuses every maker grant |
| `SIM_OPERATOR_FLEET_IDS` | Comma-separated fleets for the simulated return to service (the four demo fleets) | empty does nothing |
| `VEHICLE_SNAPSHOT_TABLE_NAME` | Vehicle snapshot table, for the portal's vehicle record | |
| `LIVE_PLAN_TABLE_NAME` | Live-plan roster, for the portal's vehicle record | |
| `TELEMETRY_TABLE_NAME` | Telemetry table: latest message, for the portal's vehicle record | |
| `CAMPAIGNS_TABLE_NAME` | Campaigns table: data collection, for the portal's vehicle record | |

### Routes

All are under `/api/v1/fleet-intelligence`. Scope "CMS fleets" means the fleet rules in
[Who can see what](#who-can-see-what).

| Method | Route | What it returns | Scope |
|---|---|---|---|
| GET | `/cpm` | Cost per mile by `groupBy` `model`, `oem`, `fleet` or `vehicle`; 503 `not_computed` for `model` until a snapshot carries it | CMS fleets |
| GET | `/cpm/outliers` | Flagged cars with `flag` `total`, `energy` or `both` | CMS fleets |
| GET | `/cost` | Latest data month's summary and breakdown, and the monthly trend | CMS fleets |
| GET | `/energy` | Latest data month's energy for the scope, each fleet and each car | CMS fleets |
| GET | `/cost-actions` | Recorded cost actions for a `fleetId` or `vehicleId`, newest 200 | CMS fleets |
| POST | `/cost-actions` | Record an approved cost action; idempotent on `finding_id` | the car's fleet (write) |
| GET | `/lifecycle` | Fleet lifecycle (respects `fleetId`) and the ADP population block | CMS fleets; population is the same for all |
| GET | `/lifecycle/{vehicleId}` | One car's sell-timing analysis | CMS fleets |
| GET | `/recalls` | Campaigns matching the fleet's cars | CMS fleets |
| GET | `/recalls/{campaignId}/vehicles` | Cars a campaign matches | CMS fleets |
| GET | `/vehicles/{vin}/recalls` | Campaigns for one car, and its groundings | the car's fleet |
| GET | `/vehicles/{vin}/coverage` | One car's warranty coverage | the car's fleet |
| GET | `/warranty/summary` | Money recovered, coverage ending in 30 days | CMS fleets |
| GET | `/warranty/claims` | DMS claims and open candidates | CMS fleets |
| POST | `/groundings` | Record a grounding; idempotent on the action id | the car's fleet (write) |
| POST | `/groundings/{vehicleId}/return-to-service` | End a car's groundings, or 409 | the car's fleet (write) |
| POST | `/groundings/{vehicleId}/return-to-service-override` | Return without a repair record | the car's fleet (write) |
| POST | `/groundings/{vehicleId}/override-bookings` | Retry the booking cancel | the car's fleet (write) |
| GET | `/locations` | The fleet's locations ([rebalancing](./docs/fi-rebalancing-api.md) § 1) | CMS fleets |
| GET | `/utilization` | Use per car, location, metro or district; `basis` `on_rent` (rental) or `trips` (depot) (§ 2) | CMS fleets |
| GET | `/demand` | ADP demand forecast per location, 7 (default) or 30 days; rental only (§ 3) | CMS fleets |
| GET | `/gaps` | Locations with too many or too few cars; rental only (§ 4) | CMS fleets |
| GET | `/moves` | Move history and outcomes (§ 5) | CMS fleets |
| POST | `/moves` | Record an operator-approved move; checks groundings and capacity (§ 6) | `platform-admin`, or the fleet's operator |
| GET | `/faults` | Fault rows per car and code, paged ([fleet health](./docs/fleet-health-api.md) § 1.1) | CMS fleets |
| GET | `/faults/summary` | Per fleet, code and severity (§ 1.2) | CMS fleets |
| GET | `/vehicles/{vin}/faults` | One car's fault history (§ 1.3) | the car's fleet |
| GET | `/health-findings` | AVX health findings (§ 3.1) | CMS fleets |
| GET | `/pm/compliance` | PM status per car (§ 2.1) | CMS fleets |
| GET, POST | `/pm/plans` | List or create PM plans (§ 2.2, § 2.3) | CMS fleets; write: the plan's fleet |
| PUT | `/pm/plans/{planId}` | Change a plan (§ 2.4) | the plan's fleet (write) |
| POST | `/pm/plans/{planId}/complete` | Record a completion (§ 2.5) | the plan's fleet (write) |
| GET | `/pm/schedules` | Retired: the `/pm/compliance` rows | CMS fleets |
| POST | `/pm/schedules`, `/pm/schedules/{id}/complete` | Retired: 410 `Replaced by /api/v1/fleet-intelligence/pm/plans` | none |
| GET, POST | `/population/*` (14 routes: 10 `GET`, 4 `POST`) | Carmaker screens ([`population-api.md`](../../modules/connected_services_ui/docs/population-api.md)) | carmaker groups |
| POST | `/internal/moves`, `/internal/groundings`, `/internal/diagnostic-reads`, `/internal/diagnostic-reads/results` | IAM-only, on `FiInternalApi` | one AVX role each |

<!-- verify: grep -n -A12 '^_READ_ROUTES = {' services/fleet_intelligence/maker.py -->
<!-- verify: git grep -n -E 'INTERNAL_[A-Z_]*RESOURCE = ' -- services/fleet_intelligence/ -->

### Refresh schedule and alarms

Each refresh is an EventBridge rule that invokes the FI Lambda with `{"fleetIntelligenceTask": "<task>"}`. Views
are written under `ATHENA_OUTPUT_LOC`. Refreshes print one CloudWatch metric record per run (namespace
`CMS/FleetIntelligence`, dimension `Stage`; query with the `Stage` dimension or you get nothing). Every alarm
below sends ALARM and OK to the `cms-{stage}-ui-security-operators` SNS topic; alarm names start
`cms-{stage}-ui-`.

| Rule | Task | Schedule | Writes | Alarms |
|---|---|---|---|---|
| `FleetLifecycleCacheRefreshRule` | `refresh-lifecycle-cache` | minute 50 hourly | `_cache/fi-views-v2/w{window}/`, `_cache/fi-cost-snapshot-v1/w{window}/`, `_cache/fi-cost-views-v1/w{window}/` | `fi-lifecycle-refresh-failing` (2+ failed runs in 3 h), `fi-lifecycle-scopes-not-computed` (any in 2 h), `fi-lifecycle-views-stale` (no success in 2 h 30 min) |
| `FleetAdpRollupRefreshRule` | `refresh-adp-rollup` | every hour | `_cache/adp-lifecycle-rollup-v1.json` | `fi-adp-rollup-refresh-failing` (2+ in 3 h), `fi-adp-rollup-views-stale` (no success in 3 h) |
| `FleetRecallCacheRefreshRule` | `refresh-recall-cache` | every hour | `_cache/fi-recall-views-v1/`, `_cache/fi-warranty-views-v1/` | `fi-recall-refresh-failing`, `fi-warranty-refresh-failing`, `fi-recall-index-failing` (each 2+ in 3 h), `fi-recall-cache-stale`, `fi-warranty-cache-stale` (no success in 2 h 30 min) |
| `FleetHealthCacheRefreshRule` | `refresh-health-cache` | minute 47 hourly | `_cache/fi-health-faults-v1/`, `_cache/fi-health-pm-v1/`, `_cache/fi-health-findings-v1/` | `fi-health-refresh-failing` (2+ in 3 h), `fi-health-views-stale` (no success in 3 h) |
| `PopulationCacheRefreshRule` | `refresh-population-cache` | minute 52 hourly | `_cache/` `fault-patterns-v1.json`, `quality-signals-v1.json`, `health-rollup-v1.json`, `digital-thread-list-v1.json`, `software-campaigns-v1.json` | `fi-population-refresh-failing` (2+ in 3 h), `fi-population-views-stale` (no success in 3 h) |
| `FleetRebalanceCacheRefreshRule` | `refresh-rebalance-cache` | 06:40 UTC daily | see [`fi-rebalancing-api.md` § 9](./docs/fi-rebalancing-api.md) | `fi-rebalance-refresh-failing`, `fi-rebalance-views-stale` |
| `SimOperatorReturnRule` | `sim-operator-return` | minute 55 hourly | groundings | `sim-operator-errors` (any in 1 h), `sim-operator-stale` (no completed run in 3 h) |

<!-- verify: grep -n 'alarm_name=f"{construct_id}-\(fi\|sim\)-' deployment/stacks/ui_stack.py -->

- The "failing" alarms count failures and treat missing data as fine, so a run that times out or never starts
  raises none of them. The "stale" alarms cover that: they read `FILL(m, 0)` over the success metric, so a run that
  writes no record counts as a failure.
- The recall and warranty stale alarms fire about 23 hours before those pages answer 503 (26 hours). The recall
  index alarm watches the recall campaign index that OTA campaign creates check; a create that links a recall is
  refused once that index is 26 hours old. The recall refresh returns `status: partial` when one of the two reads
  failed and raises when both did. The record the recall alarms read is pinned in
  `tests/test_recall_refresh_metrics.py`.
- The health and population views are stale at 26 hours (`HEALTH_MAX_AGE_SECONDS`, `maker.MAX_AGE_SECONDS`).
- Lifecycle metrics: `LifecycleRefreshSucceeded`, `LifecycleRefreshFailed`, `LifecycleScopesNotComputed`,
  `LifecycleRefreshSeconds`. ADP rollup: `AdpRollupRefreshSucceeded`, `AdpRollupRefreshFailed`. Simulated return:
  `SimOperatorReturned`, `SimOperatorErrors`, `SimOperatorDeadlineCut`, `SimOperatorRunCompleted`. `POST /moves`
  prints `MoveFleetMismatch` when its after-write check finds a moved car outside the move's fleet (no alarm on it
  yet; [`fi-rebalancing-api.md` § 6](./docs/fi-rebalancing-api.md)).
- Alarm checks: `deployment/stacks/tests/test_ui_stack_fi_refresh_alarms.py`.

### Precomputed views

The lifecycle refresh reads the lifecycle-window cost rows, ADP's `tire_health` rows and the daily cost snapshot,
reads the cars' metadata once with BatchGetItem, and builds one gzipped JSON view per scope (`all`, and
`fleet-<sha256 of the fleetId>` per fleet) (`lifecycle_cache.py`).

- **Kinds:** `lifecycle` (per-car lifecycle facts, computed at the 600-month maximum horizon so any `horizonMonths`
  is answered without re-analysis, plus the fleet's monthly trend); `series` (per-car cost series for
  `/lifecycle/{vehicleId}`, in 16 shards by a hash of the vehicleId, each with purchase price and provenance for its
  cars); `cpm` (the `/cpm` groupings, `/cpm/outliers`, `/cost` and `/energy`, under `fi-cost-views-v1` with its own
  manifest). <!-- verify: grep -n "^SERIES_SHARDS" services/fleet_intelligence/lifecycle_cache.py -->
- **Generations:** each refresh writes its views under a new generation id, then `manifest.json` last; readers take
  the generation from the manifest, so they never mix two refreshes. A refresh doesn't overwrite a manifest
  computed later than its own, so a slow run never puts older views back.
- **Clean-up:** after a successful refresh, `lifecycle_cache.prune` keeps the current generation, any newer one and
  the two before it, and deletes the rest, at most 50 per run. A missing or malformed manifest deletes nothing, and a
  failing prune is logged, never raised. The role may delete only under `fi-views-v2/w*/2*Z-*/*` and
  `fi-cost-views-v1/w*/2*Z-*/*`. The results location's 7-day expiry is the backstop.
  <!-- verify: grep -n "^PRUNE_KEEP_OLDER\|^PRUNE_MAX_GENERATIONS" services/fleet_intelligence/lifecycle_cache.py -->
- **Failures stay narrow:** with the deployed windows (36 and 12 months, two manifests), each window publishes on
  its own; a failed lifecycle build still publishes the cost-per-mile views, and the refresh then raises. With equal
  windows there is one manifest, published only when everything built. A scope the analysis refuses is published as
  not computed, and only requests for that scope answer 500; the refresh counts them (`notComputed`) and logs an
  ERROR line for each.
- **Scope:** a fleet's views hold only rows stamped with that exact `fleetId`; a row without one is only in the
  all-fleets view. A fleet the manifest doesn't list gets an empty 200, not the whole portal. A view whose scope,
  generation, kind or window differs from the request, or a fleet view holding another fleet's row, is refused.
- **Unavailable:** a missing, malformed, future-dated or more than 6-hour-old manifest, or a missing or malformed
  view, answers 503 at once with `reason` (`not_computed`, `stale`, `unexpected_shape`, `read_failed`),
  `lastComputedAt` and `Retry-After`. `/lifecycle/{vehicleId}` also answers `not_computed` for a series shard
  written before shards carried purchase price and provenance.
- **Timing:** queries poll every 4 s until the refresh's 840 s deadline (the 900 s Lambda timeout less 60 s).
- **Memory:** the Lambda has 1024 MB, raised from 512 MB after a refresh that re-reads the daily cost snapshot
  peaked at 510 MB on 2026-10-28. Read the peak from `Max Memory Used` in the refresh runs' REPORT log lines.
  <!-- verify: grep -n '^_FI_MEMORY_MB' deployment/stacks/tests/test_ui_stack_fi_memory.py -->
- **Measured at 4,250 cars** (2026-10-06, a copy of the Lambda at 512 MB): Lifecycle 0.3–0.7 s warm and
  1.6–2.0 s cold; cost per mile 0.2–0.4 s warm and 1.4–1.6 s cold; a 503 for a missing view 0.1 s warm and 1.2 s
  cold. Building the views took about 16 s of the refresh, peaking at 251 MB.
- **ADP rollup:** runs 4 Athena queries at once (summary, monthly trend, cohorts, top crossovers;
  `adp_lifecycle_rollup.sql`), polling every 4 s.

### Daily cost snapshot

The lifecycle refresh runs hourly but reads the `fleet_cost` views only when a new snapshot is due
(`cost_views.py`):

- when the last snapshot was read before the day's 07:30 UTC boundary (`_DAILY_REFRESH_BOUNDARY_UTC`, after ADP's
  06:55 UTC `energy_daily` job, so the read lands on the 07:50 UTC run), or is 24 hours old
  (`_REFRESH_AGE_SECONDS`);
- with a retry once the last attempt is at least 45 minutes old (`_ATTEMPT_COOL_DOWN_SECONDS`, 2,700 s: the hour
  less the 900 s Lambda timeout, so every hourly run retries a failed read).
  <!-- verify: grep -n "^_REFRESH_AGE_SECONDS\|^_DAILY_REFRESH_BOUNDARY_UTC\|^_ATTEMPT_COOL_DOWN_SECONDS" services/fleet_intelligence/cost_views.py -->

The energy read is kept apart: if it fails, the snapshot is still written with `energy: null`, the cost routes keep
refreshing, `/energy` answers 503 `read_failed` until the next daily snapshot, and each refresh counts
`energy:snapshot` in `LifecycleScopesNotComputed` (the input to `fi-lifecycle-scopes-not-computed`).

A snapshot written before the energy rows existed, or whose monthly rows predate the `model` field
(`cost_views.monthly_rows_carry_model`), is refreshed once. Until then `/cpm?groupBy=model` answers 503
`not_computed` and the other groupings work as before. If a refresh triggered only by such a format change produces
no snapshot, the refresh keeps publishing from the snapshot it has (and if it raised, the run still fails and
alarms), so the cost routes don't go stale. A refresh due by age that fails publishes nothing.

### Lifecycle cost rows

`adp_source.fetch_cost_rows` reads the lifecycle window's maintenance, energy and charging rows with
`adp_cost_rows.sql` and returns rows of exactly eight keys: `vehicleId`, `yearMonth`, `maintenanceCost`,
`fuelCost`, `totalMiles`, `provenance`, `make`, `fleetId`.

- **Vehicle map:** one paginated Scan of `cms-{stage}-storage-vehicles` gives the VIN allowlist for the query and
  each VIN's vehicle and fleet.
- **Parameters:** the query uses Athena `ExecutionParameters` (positional `?`). Athena treats each value as a SQL
  expression, so every value must already be a quoted SQL literal (`"'2025-09-10'"`, not `"2025-09-10"`); an
  unquoted date becomes arithmetic and fails with `TYPE_MISMATCH`. `_validate_vin()` and `_validate_date()` check
  every value first; that check is the injection guard.
- **Order:** `[window_start] + [vin_1 … vin_N]`, three times (maintenance, energy, charging), so `3 * (1 + N)`
  values. `_MAX_BIND_COUNT = 3000` stops a runaway fleet; Athena allows up to 3,003.
- **Fleet scope:** `fleet_id` is a fleetId (for example `flt-meridian-range-001`), not a VIN or vehicleId. Members
  come from the vehicles table's `fleetId`. An unknown fleet narrows to no VINs and returns `[]` without calling
  Athena.

### Cost-actions table

`cms-{stage}-storage-cost-actions`: on demand, kept on stack delete, point-in-time recovery, AWS-managed key.

| Attribute | Meaning |
|---|---|
| `record_id` (partition key) | `ca-` + SHA-256 of `finding_id`, so a repeated call writes nothing new |
| `finding_id` | the AVX finding approved |
| `vin`, `vehicle_id`, `fleet_id` | the VIN from the request, resolved through the vehicles table to the car and its fleet at that moment |
| `action` | `shift_to_depot_off_peak`, `schedule_inspection`, `reassign_or_remarket` or `driver_coaching` |
| `cause` | the agent's diagnosis: `charging_rate`, `charging_mix`, `repeat_repair`, `low_utilisation`, `efficiency` or `unclear` |
| `month` | the cost data month (`YYYY-MM`) |
| `approver_sub` | the verified token's `sub`; any approver field in the body is ignored |
| `created_at`, `record_kind` | ISO time; `cost_action` on every row |

Three indexes, each with all attributes: `fleet_id-created_at-index` (per fleet), `vehicle_id-created_at-index`
(per car) and `record_kind-created_at-index` (all fleets).
<!-- verify: grep -n "cost-actions\|created_at-index" deployment/stacks/storage_stack.py -->

### Population reasons and shape

| `populationUnavailable.reason` | Meaning | `lastComputedAt` |
|---|---|---|
| `not_computed` | No rollup yet (object missing, or `ATHENA_OUTPUT_LOC` unset) | `null` |
| `stale` | The rollup is 26 hours old or more (`ADP_ROLLUP_MAX_AGE_SECONDS`) | its `computedAt` |
| `read_failed` | The S3 read failed for another reason (access denied, throttling, timeout); the error type is logged | `null` |
| `unexpected_shape` | Not a JSON object; `computedAt` missing, without a UTC offset or in the future; a field missing or of the wrong type; or a per-car key or VIN appeared | its `computedAt` if a string, else `null` |

Field types: counts are integers, averages are finite numbers no larger than a browser holds exactly, and only
`avgMonthsToCrossover`, `modelYear` and `avgCostPerMile` may be null. `_load_population` reads the rollup once per
request.

```text
{
  "summary": {...}, "fleetMonthlyTrend": [...], "rows": [...],   fleet block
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

### Diagnostic-reads shapes

Dispatch request (`internal_diagnostic_reads.dispatch_reads`):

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

- `want` asks for 0 to 15 of each role; at most 200 candidates per role. AVX sets the numbers with its
  `QUALITY_READS_AFFECTED` (default 10) and `QUALITY_READS_CONTROLS` (default 5) settings and ranks candidates by
  `sha256(pattern_group_id:vin)`, ascending. A VIN in both lists is dropped from the controls.
- For the `identity` phase and retries, `vins: [...]` replaces the candidate lists: only cars the `dtcs` phase
  chose, at most 15. Those answers report `role: "provided"` and `daily.used: 0`, as does a replayed `dtcs`
  dispatch and a pick that finds no car.

Dispatch response (200):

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

`offline` and `ineligible` (no vehicle row, or not a demo fleet) count only the candidates looked at before enough
cars were found. Errors: 400 (bad body or VIN list), 403 (wrong caller), 429 (past 60 cars today), 503
(`COMMANDS_TABLE_NAME` unset), 500 (a send or DynamoDB error, answered as `Internal error: <type>`). A car whose
send failed loses its row; if no car was sent, the marker is dropped too, so a redelivery picks again.

Results request: `{"command_ids": [...]}`, at most 60, each matching `^qr-[0-9a-f]{40}$`; anything else is 400.
Same 403, 503 and 500 answers as the dispatch.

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

- `status` is `SENT` until the car answers, then the status the car's diagnostic service sent (`SUCCEEDED`,
  `PARTIAL`, `FAILED`, `RATE_LIMITED` with `retry_after_ms`, or any other).
- Only rows with `purpose == quality_investigation` come back in full; any other id is `{"command_id", "status":
  "not_found"}` and nothing else.
- `answer` is the allowlisted copy the response handler stored (`project_maker_answer`): for `read_dtcs`,
  `components.<ecu>.dtcs[]` with `code`, `status` and `freeze_frame` (empty for pattern codes in the simulation);
  for `read_identity`, `components.<ecu>.actual` and `.expected`, each `{sw_version, hw_version}`. It holds no VIN.
- Rows are written with `type: "sovd"`, `purpose: "quality_investigation"`, `issuedBy: "avx-quality-agent"` and a
  7-day expiry. `services/commands/command_response_handler.py` skips `_write_dtc_history_rows` for these rows;
  the row still records the answer.
