# CMS feature reference

This page explains how the main features work, one section each. The README's
[What you can do](../README.md#what-you-can-do) list is the short version, and the
[Implementation Guide](https://aws.amazon.com/solutions/guidance/connected-mobility-on-aws/) goes deeper.
Where a feature has its own page, the section here is a summary with a link.

## How data reaches CMS

Cars connect with the FleetWise Edge agent. Three other inputs join the same processing pipeline.

| Input | What it is | Data path |
|---|---|---|
| **FleetWise Edge (FWE)** | The [AWS IoT FleetWise Edge Agent](https://github.com/aws/aws-iot-fleetwise-edge) v1.3.5, built by CMS with custom functions (including Python, run with MicroPython, in the published `cms-fwe-agent` images from `v0.6.2` and the image built from this checkout), store-and-forward, and without IoT Jobs ([`services/simulation/README.md` § FleetWise Edge](../services/simulation/README.md#fleetwise-edge-fwe)). It reads the car's CAN bus, collects what the campaigns ask for, and uploads protobuf. | Agent → IoT Core → MSK `fw-telemetry-raw` → `FWTelemetryProcessor` (decode, map signal IDs to names) → MSK `cms-telemetry-preprocessed` → Flink processors → DynamoDB |
| **MQTT Direct** | For devices that can't run the agent: JSON telemetry published straight to IoT Core ([`services/simulation/README.md` § MQTT Direct](../services/simulation/README.md#mqtt-direct)). | IoT Core → MSK `cms-telemetry` → Flink processors → DynamoDB |
| **Carmaker cloud feeds** | A carmaker's cloud-to-cloud feed through a connector, for example the OEM1 gRPC stream ([`services/connectors/`](../services/connectors/README.md#connector-pattern-grpc-streaming-oem1-reference-implementation)). | Feed → MSK `cms-telemetry-oem` → `OEMTelemetryProcessor` (manifest-driven transform) → MSK `cms-telemetry-preprocessed` → Flink processors → DynamoDB |
| **Connected Services products** | Data products that Connected Services (CS) receives, for example a cloud-connected car simulated from the CS portal ([`docs/cs-portal-simulator-path-b.md`](cs-portal-simulator-path-b.md)). | IoT Core → product rule → MSK `cs-product-*` → `OEMTelemetryProcessor` → MSK `cms-telemetry-preprocessed` → Flink processors → DynamoDB |

## Dynamic Data Collection with FleetWise Edge

What a car collects is set by campaigns in the cloud. You change what is collected, how often and under what
conditions without changing code or restarting the agent. The full rules are in
[`docs/migrating-from-fleetwise.md`](migrating-from-fleetwise.md); this section is the overview.

- **Signal catalog.** CMS keeps a catalog of signals named after the Vehicle Signal Specification (VSS): engine,
  ADAS, body, cabin, chassis, EV and charging, GPS and more. The simulator's CAN database
  (`services/simulation/can/cms-fleet.dbc`) defines 288 signals in 60 CAN messages.
  <!-- verify: grep -c '^BO_ ' services/simulation/can/cms-fleet.dbc; grep -c '^ SG_ ' services/simulation/can/cms-fleet.dbc -->
- **One decoder manifest per model.** Each vehicle model has its own decoder manifest, which tells the agent how
  to read that model's CAN frames. A model's manifest keeps the signals its powertrain has (`powertrain`,
  `keepSignals`, `dropSignals` in `deployment/config/fwe_model_manifests.yaml`). Each build has a version ID made
  from its content (`<name>@<hash>`), and a new build reaches running agents without a restart. There is no
  default model: the former default model and its manifests were retired in v0.6.0 ([upgrading to v0.6.0](upgrading-to-v0.6.0.md)).
  Details: [§ Per-model decoder manifests and cross-model campaigns](migrating-from-fleetwise.md#per-model-decoder-manifests-and-cross-model-campaigns).
- **Campaigns.** A time-based campaign collects its signals on a fixed interval. A condition-based campaign
  collects only when an expression over signals is true (AND, OR, NOT, arithmetic, comparisons, window and math
  functions, and [Python scripts](migrating-from-fleetwise.md#python-custom-functions) the agent downloads from
  S3; Python runs on the simulated cars' agent only, not yet on OTA-enrolled cars, whose published agent image predates patch 8). Event-capture options set the sample buffer (1 to 3,000), the minimum sampling interval, the
  post-trigger time, compression (off or Snappy) and store-and-forward, which is on in this deployment. A campaign
  can target one car, a fleet or every car, and reaches every model unless you pin it to one manifest. Grammar,
  limits and options: [§ Supported campaign features](migrating-from-fleetwise.md#supported-campaign-features).
  <!-- verify: git grep -n "_MAX_EXPR_LEN: int = 2048\|_MAX_DEPTH: int = 10" -- services/data_processing/lambda/condition_grammar.py --> <!-- verify: git grep -n "cms_sample_buffer_cap: 3000" -- deployment/config/fwe_collection_profiles.yaml --> <!-- verify: git grep -n "store_and_forward: true" -- deployment/config/fwe_agent.yaml -->
- **Campaign sync.** A Flink application, `CampaignSyncProcessor`, reads agent check-ins from the `fw-checkin` Kafka
  topic. For each check-in it looks up the car's active campaigns, builds their collection schemes against the
  car's model manifest, and sends the manifest and schemes back to the agent over MQTT. It also records each car's
  sync status per campaign (`HEALTHY`, `OUTDATED`, `PENDING`, `MISSING`, `NOT_SENT`, `EXPIRED`) in
  `cms-{stage}-vehicle-campaign-status`. The console shows it on the vehicle page and, per model, in the campaign
  viewer. Details: [§ Edits, decoder manifest and sync status](migrating-from-fleetwise.md#edits-decoder-manifest-and-sync-status).
- **Connection status.** The same processor sets a car's `connectionStatus` in Redis to `connected` on each
  check-in, and to `disconnected` after 2 minutes with none (`FWE_DISCONNECT_TIMEOUT_MS`).
  <!-- verify: grep -n 'FWE_DISCONNECT_TIMEOUT_MS", "120000' modules/flink/src/main/java/com/cms/telemetry/CampaignSyncProcessor.java -->
- **Late uploads.** Current values move forward only in the car's own time. Data the car measured more than 900
  seconds before it arrived (`late_upload_threshold_seconds` in `deployment/config/fwe_lake.yaml`) stays off trips,
  safety, maintenance and live state.
- **Sample lake (optional, off by default).** With `DEPLOY_FWE_LAKE=true`, CMS adds Iceberg tables in AWS Glue
  (`signal_samples`, `location_samples`, `sample_errors`, `active_dtc_snapshots`), an Athena workgroup and a daily
  retention job. With `DEPLOY_FWE_LAKE_WRITER=true` as well, a separate Flink app stores every FWE sample with the
  time the car measured it, for 730 days. Setup: [docs/deployment-reference.md § FWE sample lake](deployment-reference.md#fwe-sample-lake-optional).
  <!-- verify: grep -n "DEPLOY_FWE_LAKE" deployment/app.py; grep -n "retention_days\|late_upload_threshold_seconds" deployment/config/fwe_lake.yaml -->
- **OBD-II and fault codes.** Every model's manifest carries the standard OBD-II mode 01 signals, and the simulated
  OBD ECU (`0x18DAF110`, 29-bit CAN) answers nine of them plus mode 03 (active fault codes). Campaigns can also
  upload active codes to the lake table `active_dtc_snapshots`, and run time- or condition-based `DTC_QUERY` fetches
  that read UDS fault codes, snapshot (freeze-frame) records and extended data records. See
  [§ Concept map](migrating-from-fleetwise.md#concept-map) and [`docs/FWE_UDS_DTC.md`](FWE_UDS_DTC.md).
  <!-- verify: grep -n 'PidSpec(0x' services/simulation/obd_pids.py | wc -l  # expect 9 -->
- **Remote commands.** The agent receives commands natively (`commandsTopicPrefix`), as protobuf `CommandRequest`
  messages on `cms/commands/things/{VIN}/executions/{id}/request/protobuf`. CMS's agent uses no IoT Jobs and no
  Device Shadow.
- **SOME/IP.** The agent includes FWE's example SOME/IP service: 31 signals (IDs 1300–1330) and seven typed-value
  command actuators (IDs 1331–1337), sent with the `someip_set_*` commands. Other SOME/IP services need a rebuilt
  agent image. <!-- verify: grep -c "someip_set_" services/commands/someip_commands.py  # expect 7 -->
- **Upload stored data on request.** A store-and-forward campaign's upload condition can use a request signal the
  car reports (`Vehicle.Cms.StoredDataUploadRequest`). A remote command sets it, for example from a button in the
  console, and the agent uploads its stored data while it is true (switch `features.upload_on_request`).

Each interface (OBD, UDS fetches, SOME/IP, store-and-forward and the rest) has its own switch in
`deployment/config/fwe_agent.yaml`. What CMS refuses at campaign creation, and why:
[§ Campaign creation refusals](migrating-from-fleetwise.md#campaign-creation-refusals).

**The FWE path, step by step:**

1. The simulator turns telemetry into CAN frames with the DBC and writes them to the car's virtual CAN bus (`vcanN`).
2. The agent reads the frames, decodes them with its decoder manifest, and keeps what its campaigns ask for.
3. The agent uploads protobuf to IoT Core, which routes it to MSK `fw-telemetry-raw`.
4. `FWTelemetryProcessor` decodes it, maps signal IDs to names from the signal catalog, and writes MSK
   `cms-telemetry-preprocessed`.
5. The Flink processors (trips, safety, maintenance, telemetry) write DynamoDB and Redis.

Each simulated car gets its own virtual CAN bus (`vcan0`, `vcan1`, …) and its own agent, and the simulation
Lambda picks the next free bus when a car starts. See
[`services/simulation/README.md` § CAN bus allocation](../services/simulation/README.md#can-bus-allocation).

## Architecture Flow

A longer version of the README's [Architecture](../README.md#architecture) list.

1. **Vehicle connection.** Each car connects to AWS IoT Core over MQTT with its own X.509 certificate. The
   certificate is attached only to that car's IoT thing (which carries the car's `vehicleId`). Its policy
   `CMS-Vehicle-IoT-Policy-Scoped` allows just that car's topics and one client ID, `<VIN>` (the FleetWise Edge
   agent). Every certificate CMS mints (CMS stores its key for the simulator) also holds `CMS-Vehicle-IoT-Policy-Sim`,
   which allows the simulator's client IDs `<VIN>-sim` and `<VIN>-sim-<run>` and nothing else; a certificate CMS
   did not mint (an SDV car's, for example) cannot connect as `<VIN>-sim*`
   (`modules/cms_ui/source/handlers/main_api/iot_device_policy.py`). The plan to make the agent the only connection
   is in [§ One cloud connection per car](#one-cloud-connection-per-car).
2. **Campaigns.** `CampaignSyncProcessor` answers each agent check-in with the car's decoder manifest and
   collection schemes ([above](#dynamic-data-collection-with-fleetwise-edge)).
3. **Ingestion.** Uploads flow through Amazon MSK (Kafka). FWE protobuf lands on `fw-telemetry-raw` and is decoded
   by `FWTelemetryProcessor`; MQTT Direct JSON lands on `cms-telemetry`.
4. **Processing.** Amazon Managed Service for Apache Flink turns the streams into trips, safety events, maintenance
   alerts and critical events.
5. **Storage.** Results go to Amazon DynamoDB.
6. **Live state.** Amazon ElastiCache for Redis holds the latest value of every signal. The Flink telemetry
   processor writes each value to a Redis hash per car, so a car's current state is one fast lookup. Redis
   geospatial indexes (`GEOADD`, `GEOSEARCH`) drive the map, and capped Redis streams feed the sparkline charts. A
   car's state expires when its telemetry stops. FleetWise-style Last Known State (state templates the agent
   reports, stored in DynamoDB) is separate and opt-in per stage:
   [`docs/migrating-from-fleetwise.md` § Last Known State](migrating-from-fleetwise.md#last-known-state-state-templates).
7. **Location.** Amazon Location Service provides maps, geocoding and routes.
8. **Web apps.** The fleet console and the Connected Services portal show the fleet, its vehicles and drivers, and
   the analysis screens.
9. **Simulation.** Each simulated FWE car has a long-running ECS task with the agent and a `vehicle-ecu` sidecar,
   which handles commands and keeps the car present while it's parked. Each trip runs as its own simulator task
   that writes CAN frames to that car's virtual CAN bus, so many cars can drive at once. The simulator can also
   send MQTT Direct JSON.
10. **Assistant (optional).** The console's chat panel sends requests to `/assistant/chat` on the paired Agentic
    Vehicle Experience (AVX) guidance. AVX runs a text supervisor agent on Amazon Bedrock AgentCore, which grounds
    its answers in the Automotive Data Platform (ADP) knowledge base. This adds assistants for fleet drivers,
    service advisors and vehicle owners without changing CMS's core stacks.

## Connected Services Portal — Data Model Surfaces

The Connected Services (CS) portal is the carmaker's view of CMS's vehicle data model. It has six screens:
signal catalog, vehicle models, ECUs, decoder manifests, data-collection campaigns (with per-car assign and
unassign) and simulation. CS stores none of this itself. Every screen reads CMS's data-processing API, and writes
go back through that API and its access checks. On staging (2026-12-15) the catalog holds 594 active signals in 28 groups and
there are seven active Meridian models, each with its own decoder manifest. <!-- verify: python3 -c "import yaml;m=yaml.safe_load(open('deployment/config/fwe_model_manifests.yaml'))['models'];print(len(m),len({v['decoderManifestRef'] for v in m.values()}))" -->

Visibility follows two fields on the vehicle. CS lists only cars with `producer == meridian`. A caller may
subscribe to a car only when its `sold_to` (the DMS customer ID) matches one of the caller's `custom:customerIds`.
When CS starts a simulation, the server picks the transport from the car's `dataSource`; the caller can't choose
it.

What each screen shows, the data contracts, campaign ownership and assignment, and the simulation path:
[`docs/cs-portal-data-model-surfaces.md`](cs-portal-data-model-surfaces.md).

## Connected Services Portal — Command Center

The CS portal opens on the Command Center: ten tiles (Safety, OTA, Connectivity, Data collection, Quality, Recall,
Warranty, Service, Build, Order). Each tile has a state, a headline number, up to three supporting figures and a
link to the screen that owns the data, and tiles that need attention sort first. A refresher Lambda reads the live
sources every 5 minutes and stores a snapshot, so the page itself is a fast read. A source that fails shows
"unavailable since <time>", never 0. Thresholds are in `deployment/config/command_center_thresholds.json`.
Service, Build and Order show "not connected": their feeds aren't built yet.
<!-- verify: grep -n -A3 '^TILE_IDS = ' services/command_center/contract.py; grep -n -A2 'self, "CommandCenterRefreshRule"' deployment/stacks/ui_stack.py -->

Tiles, states, who sees what, thresholds and status: [`docs/architecture/command-center.md`](architecture/command-center.md).
Deploy, alarms and checks: [docs/deployment-reference.md § Command Center](deployment-reference.md#command-center-cs-portal).

## OEM1 Fleet Lifecycle Management

For fleets fed from the OEM1 carmaker cloud, the console can enroll and unenroll cars in bulk and keep their
status current.

- **Enroll** up to 500 cars at once, with a product (SKU), drivers and a pre-flight capability check. OEM1 can take
  up to 7 days to finish an enrollment. CMS allows 4 enroll requests an hour per customer.
  <!-- verify: grep -n "_HOURLY_QUOTA = 4" services/connectors/oem1/admin_enroll_quota/handler.py -->
- **Unenroll** up to 500 cars. By default the record is kept and marked inactive; a hard delete removes it.
- **Status** comes from two scheduled Lambdas: a poller every minute drives open enrollments to a final state,
  and a sync every 15 minutes catches changes made outside CMS. An operator can refresh a car's status by hand, at
  most once a minute.

Flows, the status-code policy and data model: [`docs/architecture/oem1-fleet-lifecycle.md`](architecture/oem1-fleet-lifecycle.md).
Lambdas: [`services/connectors/oem1/README.md`](../services/connectors/oem1/README.md). Troubleshooting:
[`docs/runbooks/oem1-fleet-lifecycle.md`](runbooks/oem1-fleet-lifecycle.md).

## Vehicle Diagnostic Triage

The vehicle page's **Diagnostics** tab is where a fleet operator checks a car's faults and runs remote checks.
Top to bottom it shows a health strip (the car's status and one **Run diagnostic scan** button), the self-test
routines, the diagnostic sessions, fault-code history and technician detail. Opening a session shows its detail
in a dialog; a running scan carries on when the dialog is closed. The **Dispatch to service** button on the health
strip hands the car to a dealer ([below](#cross-platform-diagnostic-sessions-v15)).

The commands use the ASAM SOVD data model over MQTT. The design pattern, and how it maps to this code, is in
[`docs/SOVD_ON_MQTT_DESIGN_PATTERN.md`](SOVD_ON_MQTT_DESIGN_PATTERN.md) (see its
[mapping appendix](SOVD_ON_MQTT_DESIGN_PATTERN.md#appendix--mapping-to-the-reference-implementation)).

- **Six commands.** The commands Lambda sends `read_dtcs`, `clear_dtcs`, `read_identity`, `read_freeze_frames`,
  `read_data` and `run_routine` on `cms/commands/things/{vin}/executions/{execId}/sovd/request`. Three names
  differ from the design paper's (`read_faults`, `clear_faults`, `read_freeze_frame`); the appendix lists the
  mapping.
  <!-- verify: grep -n "'read_dtcs', 'clear_dtcs', 'read_identity', 'read_freeze_frames', 'read_data'," services/commands/commands_lambda.py -->
- **Fault-code meanings** come from the event catalog (`GET /api/v1/event-catalog`). A code that isn't in the
  catalog shows no severity rather than a made-up one.
- **Scans match the powertrain.** The simulator knows each car's powertrain (gasoline, diesel, hybrid, electric)
  before it queries ECUs, so an electric car is never asked for engine or fuel-vapour codes.
- **Routines.** The catalog has 18 routines across four powertrain profiles (`ICE_GASOLINE`, `ICE_DIESEL`, `EV`,
  `HYBRID`), and a caller sees only the ones for the car's fuel type. Each routine has a safety class:
  - `INERT`: read-only self-tests, which can run remotely.
  - `STATIONARY`: need conditions the platform can check (speed 0, ignition on, park or neutral); an authorised
    operator at the bay can run them remotely.
  - `SERVICE_ONLY`: need conditions the platform can't see (car on a lift, technician present). They are refused
    remotely, shown with no run button at all, and their refusal reason is shown word for word.
  <!-- verify: python3 -c "import sys; sys.path.insert(0,'services'); from _shared.routine_catalog import _CATALOG; print(len({r['routine_id'] for e in _CATALOG.values() for r in e}))"   # expect 18 --> <!-- verify: grep -E "^(INERT|STATIONARY|SERVICE_ONLY) = " services/_shared/routine_catalog.py | wc -l   # expect 3 -->

The fleet operator's console stops at triage. Repairs happen at the dealer, in the companion Dealer Management
System (DMS) portal, which shows the same diagnostic panel and routine results as a continuation of the session.

## Demo fleets and vehicle ids

Every staging car is a Meridian, the platform's fully modelled make (ECU lists, model manifests and DID profiles).
There are 4,250 cars in four demo fleets: `demo-rental-carshare` 3,000, `demo-lastmile-delivery` 800,
`demo-field-service` 300 and `demo-city-public` 150. The OEM1 cloud-feed integration stays in the code as a
reference but has no staging cars. How the fleets were enrolled:
[docs/deployment-reference.md § Stage-1 demo fleets](deployment-reference.md#stage-1-demo-fleets-cmsadp-convergence).
<!-- verify: aws dynamodb scan --table-name cms-staging-storage-vehicles --region us-west-2 --projection-expression "make, fleetId" --output json | jq -r '.Items[] | "\(.make.S) \(.fleetId.S)"' | sort | uniq -c -->

A car's `vehicleId` is its VIN. The read-only scanner below exits 0 only when every vehicles row has
`vehicleId == vin`. `POST /api/v1/vehicles` requires `vin`, trims and upper-cases it, and accepts 17 characters of
digits and upper-case letters other than I, O and Q. The new car's `vehicleId` is that VIN (a `vehicleId` in the
body is ignored), and the route answers 409 when a car already has the VIN or the id.
<!-- verify: deployment/.venv/bin/python deployment/scripts/vehicle_identity_scan.py --stage staging --invariant -->
<!-- verify: grep -n "A-HJ-NPR-Z0-9\|'vehicleId': _vin_norm\|IndexName='vin-index'" modules/cms_ui/source/handlers/main_api/index.py -->

## CMS → ADP history (stage 2)

When the paired Automotive Data Platform (ADP) guidance runs its optional CMS ingest module, CMS's history flows
to ADP: vehicles, fleets and fleet enrollments, plus `trips`, `safety-events`, `dtc-history`, `service-history`,
`charging-sessions` and `drivers` (assignments only), and tables other features add, such as `pm-plans`. Names,
contact details and money fields stay in CMS. Maintenance alerts and warranty claims don't flow.

With them flows `record-coverage`: for each car, the days from which CMS holds its records, per feed. The
`backfill` feed covers driving; the `live` feed covers driving, charging and faults; the `agent` feed (a car
running an all-day FleetWise agent) covers faults. ADP's `fleet_ops` views use CMS's rows inside coverage and ADP's
generated history outside it, so no day is counted twice. In a real fleet, a coverage record is the car's
onboarding date per data feed.
<!-- verify: grep -n -A4 '^KINDS_BY_SOURCE' deployment/scripts/_lib/record_coverage.py -->

For the four demo fleets, three stand-ins play the part of a fleet's real feeds: a 90-day backfill of trips and
safety events ([runbook](runbooks/managed-fleet-history-backfill.md)), a daily top-up that keeps it current
([docs/deployment-reference.md § Managed-fleet history top-up](deployment-reference.md#managed-fleet-history-top-up-cms-stage-managed-history-topup)),
and the live tier.

**Live tier (staging).** 18 simulated cars drive live on their fleets' duty days: `demo-lastmile-delivery` 7
(Monday to Saturday), `demo-field-service` 6 and `demo-city-public` 5 (Monday to Friday); none from the rental
fleet. Every one runs the FleetWise Edge agent; manual simulation runs can still use MQTT Direct. A car's agent runs
only around its drives: it starts 5 minutes before and stops about 5 to 10 minutes after. The planner staggers the
day's drives so that at most 8 live-tier agents run at once: the cluster has 10 FleetWise slots, 1 is kept free and
1 holds an all-day agent the live tier didn't start. Between drives a car reads "Live, off duty". The tier's
measured run rate is $66.07 per 30 days against a $200 ceiling. Runbook:
[docs/runbooks/live-tier-roster.md](runbooks/live-tier-roster.md); schedules and slots:
[docs/deployment-reference.md § Live tier](deployment-reference.md#live-tier-cms-stage-live-tier-schedules).
<!-- verify: aws dynamodb query --region us-west-2 --table-name cms-staging-storage-live-plan --key-condition-expression 'planDate = :r' --expression-attribute-values '{":r":{"S":"roster"}}' --output json | jq -r '.Items[] | "\(.fleetId.S) \(.mode.S)"' | sort | uniq -c; duty days: grep -n 'weekdays:' deployment/config/duty_cycle.yaml; slots: grep -n '^CLUSTER_FWE_SLOTS\|^LIVE_TIER_RESERVE_SLOTS\|^AGENT_LEAD_S\|^AGENT_TAIL_S' services/simulation/live_tier/planner.py; cost: PYTHONPATH=services:deployment/scripts deployment/.venv/bin/python deployment/scripts/live_tier_cost_meter.py --stage staging --period-start <start> --period-end <end> --step 25, only while the period starts within 13 days (plan items expire after 14) -->

## Cross-platform diagnostic sessions (v1.5)

A fleet operator can hand a diagnostic session to a dealer technician without starting over. On the Diagnostics
tab the operator clicks **Dispatch to service** and picks a dealer. The same `sessionId` goes to DMS, which opens a
repair order in `Draft` with the session and the routines run as evidence. DMS's service view opens on its
Diagnostics tab when the order came from CMS and carries a session. The technician's work is added to the same
session log, and the fleet operator sees it on the CMS side. Staging walk-through:
[docs/deployment-reference.md § v1.5 SOVD Diagnostic Sessions](deployment-reference.md#v15-sovd-diagnostic-sessions--staging-smoke-test).

Two checks stay in code, not in the UI:

- **`POST /api/dispatch`** (CMS) looks up the car on the server and works out its VIN there before calling DMS, so
  a VIN sent by the browser can't be spoofed. It refuses redirects, so the operator's token can't be sent to
  another host. CMS checks the fleet scope before forwarding; DMS's own fleet check is the one that counts.
  <!-- verify: grep -c "'/api/dispatch' and method" modules/cms_ui/source/handlers/main_api/index.py -->
- **`SERVICE_ONLY` routines** can be run by a `dms-technician` only while the car has a repair order in
  `InProgress` or `AwaitingParts` at one of the technician's dealers (`custom:dealerIds`). That is narrower than
  "active", because being physically present is the whole reason the routine is allowed. `platform-admin` and
  `fleet-viewer` can't run them.
  <!-- verify: grep -n "^_RO_PRESENCE_STATUSES = " services/commands/commands_lambda.py -->

CMS's UI stack creates the `dms-technician` Cognito group, and DMS recognises it. Deploying the group is a setup
step; the commands are in the deployment-reference.md section linked above.

## Routine Result Contracts & Verdict-Driven Diagnostics

Six of the 18 routines have typed results: a schema, a deterministic simulated result, and their own display. Every
successful routine result carries a `verdict` (`in_spec`, `marginal` or `out_of_spec`) that sets the colour on
screen, so the operator sees which result needs action instead of a generic "check completed". The browser shows
the verdict it is given and never works it out itself.

- **Schemas:** `services/_shared/routine_result_schemas.py`. **Simulated results:**
  `services/simulation/routine_sims.py`, the same result for the same car and routine every time. Two demo cars
  (`MRDN0000000000001`, `MRDN0000000000015`) have fixed results that show all three verdicts.
  <!-- verify: python3 -c "import sys; sys.path.insert(0, 'services'); from _shared.routine_result_schemas import ROUTINE_RESULT_SCHEMAS; print(len(ROUTINE_RESULT_SCHEMAS))"   # expect 6 -->
- **Displays** (in `routine-renderers/`):
  - `LampSelfCheckRenderer`: a grid of lamps with their state, plus ambient light.
  - `O2HeaterCheckRenderer`: oxygen-sensor heater response time against its threshold.
  - `EvapLeakTestRenderer`: pressure and leak rate.
  - `AbsPumpCycleRenderer`: observed against expected pump cycles.
  - `PackIsolationRenderer`: battery-pack isolation resistance against its threshold.
  - `CellBalanceCheckRenderer`: a bar chart of cell voltages and the largest gap.
  - `RawDrawer`: the raw JSON, for the other 12 routines.
  <!-- verify: find modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/routine-renderers -name '*Renderer.tsx' | wc -l   # expect 6 -->
- The session log shows a green, amber or red banner with routine-specific text ("all lamps OK", "N lamps
  marginal", "N lamps failed").

DMS's Diagnostics tab shows the same results with copies of the six displays, and a check in the DMS repository
keeps the copies identical.

## SOVD staging smoke

The end-to-end staging test is [`docs/SOVD-SMOKE-PLAYBOOK.md`](SOVD-SMOKE-PLAYBOOK.md). It runs the SOVD features as
a `fleet-operator` (the only persona that can run `INERT` routines from CMS) and, on the DMS side, checks the
repair order that **Dispatch to service** creates. It has seven steps. The latest run,
[`docs/archive/SOVD-SMOKE-RUN-2026-09-25.md`](archive/SOVD-SMOKE-RUN-2026-09-25.md), passed, including the dispatch to DMS.
<!-- verify: grep -F "**PASS.**" docs/archive/SOVD-SMOKE-RUN-2026-09-25.md -->

## Vehicle detail page

Each car has a page at `/vehicles/management/:vehicleId` with eight tabs: Overview, Trips & Safety, Diagnostics,
Service & Recalls, Cost, Remote Commands, Details and Simulation. A header on every tab shows who the car is, its
connection, where its data comes from, warning pills (faults, open recalls, missing telemetry campaign, maintenance
due) and an Actions menu. Only a `platform-admin`, or a `fleet-operator` for the car's own fleet, gets the Actions
menu, the Simulation tab or any other way to change things; the API refuses writes from everyone else as well.
Old `?tab=` links still open the right tab.
<!-- verify: grep -n "VEHICLE_DETAIL_TAB_IDS" -A14 modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/tabRedirects.ts -->

Tabs, header, data sources, routes and who sees what: [`docs/architecture/vehicle-detail.md`](architecture/vehicle-detail.md).

## Vehicle values: starting facts, the daily snapshot and the source line

The vehicle page, the Vehicles list, the CS portal's vehicle record and the live tier read a car's odometer,
battery, tires, service and faults from one place, so the screens agree. The CMS vehicle page also shows a newer
live reading on top; the CS record doesn't.

- **Starting facts.** Each managed car has a write-once `startingFacts` map: in-service date, starting odometer,
  battery size and starting health, tire fit date, make, model, model year, body type and powertrain. Only
  enrollment, the seed scripts (when they create a car) and `deployment/scripts/vehicle_starting_facts.py` write
  it, and seeds never overwrite an existing car. ADP reads it to generate each managed car's history.
- **Daily snapshot.** At 07:30 UTC the `cms-<stage>-vehicle-snapshot` Lambda works out each managed car's values
  from its history in ADP (odometer is the starting odometer plus its daily miles; battery age, health and charge;
  tires; open and completed service; faults). It writes one row per car to `cms-<stage>-storage-vehicle-snapshot`,
  each value with the date it is "as of". A live or feed reading newer than that date wins on screen. A value with
  no reading shows "No reading yet", never 0, 0% or 100%.
- **Source line.** The page header names the data that is actually arriving: "Onboard device, live · FleetWise
  Edge agent" (or "· Live simulator"), "Onboard device, last received <date>", "Carmaker cloud feed, last received
  <date>" or "Carmaker cloud feed, nothing received yet". A history-only car has no source line. The fleet's
  expected type shows only as "Connection type" on the Details tab.
- **Retired scripts.** `deployment/scripts/backfill_vehicle_models.py` and `deployment/scripts/reshape_demo_fleets.py`
  used to rewrite model and type fields on existing cars. Both now exit 2 and write nothing.

Deploy and run details: [docs/deployment-reference.md § Vehicle snapshot](deployment-reference.md#vehicle-snapshot-cms-stage-vehicle-snapshot)
and [§ Starting facts](deployment-reference.md#starting-facts-vehicle_starting_factspy).
<!-- verify: grep -n 'cron(minute="30", hour="7")\|table_name=f"cms-{stage}-storage-vehicle-snapshot"' deployment/stacks/vehicle_snapshot_stack.py; grep -n 'deriveSourceLine' modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/vehicleStatus.ts; grep -n 'is retired' deployment/scripts/backfill_vehicle_models.py deployment/scripts/reshape_demo_fleets.py -->

## Geofences

A fence is a drawn area: a circle (center and radius, 0.05 to 100 km, typed in the display unit, miles) or a polygon
(3 to 100 points). Fences are drawn on the **Fleet Map** (`/fleets/vehicles-map`) and checked by the
[critical events engine](architecture/critical-events-engine.md#geofence-rules).

- **Drawing.** `platform-admin` and `fleet-operator` see **New fence**, and clicking a fence opens it for editing
  (with **Delete fence**). The editor asks for a name, what it applies to (the fleet picked in the map's fleet
  filter, or one car), an optional kind (depot, dealer, site or zone), the shape and the rules. Errors show inline,
  and the commands API checks the fence again when it is saved. If someone else saved the fence while you had it open, your save is refused:
  close the editor and open the fence again. `platform-admin` also still sees the older **Set Geofence** control,
  which places a circle that applies to every car.
- **Rules** ("Alert me on"): entering the fence, leaving it, staying inside longer than a number of minutes and
  speeding inside it (a limit in the display's speed unit). Each can be limited to set days and hours, in the
  fence's time zone (the browser's by default).
- **Missed arrival** ("Not arriving by", one car only; `ARRIVAL_RULE_OFFERED = true` in `FenceEditor.tsx`): on a
  one-car fence, pick the days and a window (start and end, at most 12 hours, in the fence's time zone). If the car
  is never inside the fence during the window, the engine opens a missed-arrival event at the window's end. It
  judges a window only if the car reported after the fence was created or last changed and before the window
  started: after you save the fence, windows are skipped until the car next reports. A window that crosses midnight belongs to
  the day it starts. The checkbox can't be ticked on a fleet fence, and the API refuses an arrival rule on a fleet
  or every-car fence. Through the API: `POST /api/geofences` on a fence with `scope: "vehicle"`, a `vehicleId` and a `timezone`, with a rule
  `{"type": "arrival", "days": [...], "start": "HH:MM", "end": "HH:MM"}`.
- **Fence lists.** The map shows the fences of the caller's fleets, narrowed to the fleet the filter has picked
  (`GET /api/geofences?fleetId=<fleetId>`); an admin with no fleet picked sees every fence. Fences don't expire.
- **Events.** **Geofence Events** (`/geofence-events`) lists the fence episodes of the caller's fleets for the last
  24 hours or 7 days, open or all, including vehicle-moved episodes (a car moving with the ignition off, which
  needs no fence). The same episodes show in the vehicle's critical events, the CS portal's critical events list and
  the Command Center Safety tile. Fence events from before v0.6.0 are behind the page's **Earlier events** link.
- **Off until enabled.** Every fence rule is a critical-event rule row seeded turned off. A fence raises nothing
  until its rule's row is enabled ([DEPLOYMENT.md § Critical events](DEPLOYMENT.md#critical-events)).

<!-- verify: grep -n "RULE_TYPES\|FLEET_KINDS\|MAX_ARRIVAL_WINDOW_MIN" modules/cms_ui/source/frontend/src/components/fleets/vehicle-map/fenceValidation.ts; grep -n "From \${formatDistanceKm(0.05\|3 to 100\|ARRIVAL_RULE_OFFERED =\|KM_PER_MILE \* 10000" modules/cms_ui/source/frontend/src/components/fleets/vehicle-map/FenceEditor.tsx; grep -n "arrival rules are allowed on vehicle-scoped fences only\|timezone is required when\|allowed = {.type., .active_hours., .days." services/commands/geofence_validation.py; grep -n "canDrawFleetWideGeofence" -A1 modules/cms_ui/source/frontend/src/components/fleets/vehicle-map/geofenceList.ts; grep -n "Set Geofence" modules/cms_ui/source/frontend/src/components/fleets/vehicle-map/FleetVehicleMapView.tsx; grep -n "export function canEditFences" -A2 modules/cms_ui/source/frontend/src/components/fleets/vehicle-map/geofenceList.ts; grep -n "FLEET_VEHICLES_MAP\|GEOFENCE_EVENTS" modules/cms_ui/source/frontend/src/utils/constants.ts -->

## Fleet-Operator Remote Commands

The **Remote Commands** tab gives a fleet operator four commands on five buttons (`lock_all_doors` is used for both
Lock and Unlock):
<!-- verify: grep -o "cmd: '[a-z_]*'" modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/RemoteCommandsPanel.tsx | tee /dev/stderr | sort -u | wc -l   # buttons = total lines, commands = unique lines -->

- **Lock / Unlock All Doors**: secure the car, or let a locked-out driver in.
- **Remote Start**: start the engine ahead of a shift.
- **Find My Vehicle**: locate the car.
- **Pre-Condition Cabin**: heat or cool the cabin before the driver arrives.

Only `fleet-operator` and `platform-admin` see these buttons. Other personas (`fleet-viewer`, `dispatcher`,
`fleet-guest`) see an information card instead.

Driver commands such as panic mode, honk horn and flash hazards aren't on this palette. They belong on the
driver's own phone (the Meridian Motors iOS app); an operator setting off panic mode on a driver's van would alarm
rather than help.

Two notes so this isn't over-read:

- Hiding the buttons doesn't change what is allowed. The commands Lambda (`services/commands/commands_lambda.py`)
  and its authorization are the real control.
- The tab's **All Commands** section lists every actuator in the deployed decoder-manifest catalog, so the catalog,
  not this palette, decides which commands CMS can send.

## One cloud connection per car

The aim is for the FleetWise Edge agent (client ID `<VIN>`) to be each car's only connection to the cloud. Other
components in the car, such as the body ECU and the diagnostic service, get their commands and diagnostic (SOVD)
requests from the agent inside the car, not through their own MQTT clients.

v0.6.0 ships the cloud half, and it changes nothing for today's cars. A simulated FWE car still runs a
`vehicle-ecu` sidecar that connects with its own client ID (`<VIN>-sim`) and answers commands and SOVD requests, and
`CMS-Vehicle-IoT-Policy-Sim` still allows that client ID. Only certificates CMS mints (it stores their keys for the simulator)
hold that policy, so only they may connect as `<VIN>-sim*`. The car-side half needs an agent image with an in-car extension that
isn't released yet; its task revision is behind CDK context `fweOneCloudRevision` (default off,
`deployment/stacks/simulation_stack.py`).

What the cloud side does now:

- **Commands are routed per car.** The commands Lambda reads the vehicle row's `edgePath`. A car marked `fwe-only`
  gets commands only as FleetWise Edge actuator commands, through the body-command map
  (`services/_shared/body_command_map.json`, interface `CMS_BODY_CMD`, signals 1500-1513); a command the map can't
  express is refused, never sent on the old JSON topic. Every other car, including MQTT Direct cars, gets the same
  commands as before. If the vehicle row can't be read, the request fails with 503 rather than guessing a route
  (`services/commands/commands_lambda.py`). The simulator sets `edgePath` only when it starts an agent on the
  FWE-only task revision, and removes it when the agent stops.
- **SOVD responses can be compressed.** A response may arrive as `encoding: "gzip+base64"`; the response handler
  decodes it (`services/commands/command_response_handler.py`).
- **Connection status follows the agent's own session.** AWS IoT Core lifecycle events for a car's agent (client ID
  = VIN, connecting with its certificate) set the vehicle row's `connectionStatus`, including `disconnected` on a
  keep-alive timeout. The console takes that status as it is. Client IDs containing `-sim` never write it, and rows
  still written by the sidecar keep the old rule: `connected` turns stale after 180 seconds without a refresh
  (`modules/cms_ui/source/handlers/iot_lifecycle_events/lambda_function.py`,
  `modules/cms_ui/source/handlers/main_api/connection_status.py`).

## Buy Tab: Discover & Configure Vehicle Journey

The Meridian Motors iOS app has a **Buy** tab for shopping for, configuring and ordering a new car, shown only to
tenants that turn it on. The agents and data behind it are in the paired Agentic Vehicle Experience (AVX) guidance.

- **Discover.** A voice-first conversation (Amazon Nova 2 Sonic) about which car fits. The assistant uses AVX tools
  to search the catalog (`catalog_query`), compare models (`catalog_compare`), look up current offers with their
  required disclosure text (`offers_lookup`) and, with consent, take the shopper's contact details
  (`lead_capture`). Its answers are grounded in a shopping-guide knowledge base. Cards appear as the assistant talks,
  and the conversation can hand over to the configurator.
- **Configure and order.** A step-by-step configurator: category, model, variant, edition, colour, interior,
  accessories, and dealer pickup or home delivery. It then plans the build and proposes a delivery date, and the
  shopper confirms the reservation and gets an order ID.
- **Track.** The order tracker shows ten stages, from Order Placed through Payment Received, Assigned to Plant,
  Sub-Assembly, Paint, Final Assembly, Quality Control, Shipped and At Dealer to Ready for Delivery. It reads the
  order every 30 seconds, and the assistant explains each stage (`manufacturing_explain`). The backend moves orders
  through the stages on a schedule set per tenant.
  <!-- verify: grep -n "return \"" clients/ios/MeridianMotorsCompanion/Views/Acquire/OrderTrackerView.swift | head -10; grep -n "every 30 s" clients/ios/MeridianMotorsCompanion/Views/Acquire/OrderTrackerView.swift -->

All brand-specific values (currency, plants, delivery cadence, finance-partner names, Discover greeting and
prompts) come from the tenant's settings, not from code. Catalog and lead schemas:
[`docs/acquire-catalog-schema.md`](acquire-catalog-schema.md) and [`docs/acquire-leads-schema.md`](acquire-leads-schema.md).
Deployment: [docs/deployment-reference.md § Discover Phase](deployment-reference.md#discover-phase-retail-lead-capture--shopping-guidance).
Configuring, building and running the app: [`clients/ios/README.md`](../clients/ios/README.md).

## Fleet Intelligence — Cost & Lifecycle Analysis

Fleet Intelligence (FI) gives fleet operators cost per mile, lifecycle, preventive maintenance, recalls and
warranty, fleet health and (for rental fleets) rebalancing. It reads curated data from the paired Automotive Data
Platform (ADP) through cross-account Athena queries, and warranty claims from the companion Dealer Management
System (DMS). The backend (routes, refresh schedules, caches, environment variables, tests) is described in
[`services/fleet_intelligence/README.md`](../services/fleet_intelligence/README.md). This section describes the
screens.

Every screen shows when its data is from, and says "Unavailable" with a reason rather than showing zero when its
source isn't there.

### Overview

`/fleet-intelligence/overview` is where most users land (`/` sends them there). Dispatchers and connect agents
without write access land on Vehicles instead, and product engineers on Fleets: in each case the first item of
their own nav.
<!-- verify: grep -n "export function landingRouteFor" -A6 modules/cms_ui/source/frontend/src/utils/landingRoute.ts -->

Across the top are four headline figures with charts: cost per mile, utilization, recall completion and warranty
recovered. Below them, in order: the Action Queue, safety recalls, cost, utilization, warranty recovery, lifecycle
and agent activity. Each tile links to its full screen.

- **Cost** and the cost-per-mile card read `/cpm` and `/cpm/outliers` (last 12 months); **Lifecycle** reads
  `/lifecycle`. **Safety recalls** reads `/recalls` and **Warranty recovery** reads `/warranty/summary`, each with
  its items waiting in the Action Queue.
- **Utilization** reads `/utilization`, `/gaps` and `/actions` for each rental or car-share fleet. On "All my fleets"
  it shows each rental fleet's figure under its name; for other fleets it says utilization applies to rental and
  car-share fleets.
- **Agent activity** shows the newest 10 events (recommendations, decisions and status changes across all agents)
  and links to `/fleet-intelligence/activity`, which pages them 50 at a time.
  <!-- verify: grep -n "view: \"activity\", limit:" modules/cms_ui/source/frontend/src/components/fleet-intelligence/overview/fiApiSources.ts; grep -nE "^const PAGE_SIZE =" modules/cms_ui/source/frontend/src/components/fleet-intelligence/activity/AgentActivityPage.tsx -->
- **Action Queue** counts what is waiting, names any FI agent that hasn't run yet rather than showing zero, and lets
  operators approve fleet-health items without leaving the page ([below](#approving-from-the-overview)).

For screenshots on a local dev server, `VITE_FI_OVERVIEW_SAMPLE_DATA=true` fills the tiles with sample data;
production builds ignore it.

### Action Queue

AVX's agents turn findings into recommendations, each with its evidence, which wait for an operator's decision or
an auto-approval rule. There are four queue screens:

| Recommendations | Screen |
|---|---|
| Cost | `/fleet-costs/actions` |
| Rebalancing (moves) | `/fleet-rebalancing/actions` |
| Recall and warranty | Recalls & Coverage, Recommendations tab (`/warranty?tab=recommendations`) |
| Fleet health (Book fleet service, Ground the vehicle) | Service, Recommendations tab (`/alerts/maintenance?tab=recommendations`) |

- **Who decides.** Fleet operators and platform admins can approve, change or decline an item that has a
  recommended action; fleet viewers and guests can only read.
- **Agents and rules.** Each screen shows when each agent last ran, or that it hasn't run yet, and a collapsed
  **Auto-approval rules** section for the fleet. A new rule always starts disabled, and some kinds of action can
  never be auto-approved. The cost, recall-warranty and rebalancing agents run daily in AVX.
- **Where the data lives.** The items, decisions and rules are in AVX. CMS's API reads AVX's tables within the
  caller's fleet scope and passes each decision or rule change to AVX with the caller's own token; AVX checks the
  fleet again and applies its guardrails. An approved cost action is recorded on the car in CMS
  (`POST /api/v1/fleet-intelligence/cost-actions`, called by AVX with the operator's token) and then shows as
  carried out. Routes and fields: [`fi-action-queue-api.md`](../modules/cms_ui/source/handlers/main_api/docs/fi-action-queue-api.md);
  configuration: [docs/deployment-reference.md § Fleet Intelligence Action Queue](deployment-reference.md#fleet-intelligence-action-queue-avx).
- **Filters.** Every screen filters by status (Waiting, Carried out, Declined, All statuses) and by VIN. A VIN of
  three or more characters that matches nothing says "No recommendations found for VIN …", with **Clear fleet
  filter** when one fleet is selected. The VIN match runs in the browser (the API has no VIN parameter), and
  neither filter applies to group cards.
  <!-- verify: grep -nE 'label: "(All statuses|Waiting|Carried out|Declined)"|vinQuery.trim\(\).length >= 3|Clear fleet filter' modules/cms_ui/source/frontend/src/components/fleet-intelligence/action-queue/ActionQueuePanel.tsx -->
- **Group cards.** On the Service page, two or more waiting fleet-health items with the same fault code, location
  and action show as one card. It lists the cars in a collapsible section, shows the shared disclosure once, and
  approves or declines each car separately; it has no "Approve with changes", and fleet viewers see no buttons.
  Each car's outcome is shown in the Status column's words (a decline reads "Declined").
  <!-- verify: grep -c 'Approve with changes' modules/cms_ui/source/frontend/src/components/fleet-intelligence/action-queue/FleetHealthGroupCard.tsx   # expect 0; grep -n "DecidedStatus queueStatus" modules/cms_ui/source/frontend/src/components/fleet-intelligence/action-queue/FleetHealthGroupCard.tsx -->
- **Errors.** A queue read that fails shows its message inside the table with a **Retry** button; the header,
  filters and page control stay.
  <!-- verify: grep -n 'data-testid="queue-retry"' modules/cms_ui/source/frontend/src/components/fleet-intelligence/action-queue/ActionQueuePanel.tsx -->
- **Who decided.** A decided item says "you", the decider's display name, or an auto-approval rule. CMS looks the
  name up in its own user pool, only for the items in that response, and falls back to generic wording if the
  lookup fails (`decidedByName` in the API doc). The activity screens (the overview tile, the full Agent activity
  screen and the Rebalancing Agent Activity tab) don't show the name yet: they say "Fleet operator" or "User",
  although the API returns `decidedByName` on decided events.
  <!-- verify: grep -n 'activityAgent(' modules/cms_ui/source/frontend/src/components/fleet-intelligence/activity/AgentActivityPage.tsx modules/cms_ui/source/frontend/src/components/rebalancing/FleetRebalancingDashboard.tsx; grep -c decidedByName modules/cms_ui/source/frontend/src/components/fleet-intelligence/overview/fiApiSources.ts   # expect 0 -->

#### Approving from the overview

- **What can be selected.** Fleet operators and platform admins get a checkbox on **Book fleet service** rows that
  name a dealer and on **Ground the vehicle** rows. Other rows keep their link and a disabled checkbox. Fleet
  viewers and guests see no checkboxes.
  <!-- verify: grep -nE "TILE_APPROVABLE_KINDS.*=|\"book_fleet_service\",|\"ground_vehicle\"," modules/cms_ui/source/frontend/src/components/fleet-intelligence/overview/tileApprove.ts -->
- **Confirm first.** **Approve selected (n)** opens a dialog listing each selected car (VIN, fleet, recommendation)
  and each distinct disclosure once, word for word. Nothing is approved until its **Approve** button.
- **How it runs.** Approvals use the same per-item approve route, four at a time. Each row shows its own result:
  "Approved", the status and reason when AVX blocked, refused or failed it, or the request's error. Failed rows stay
  selected for **Retry failed**, and the tile re-reads after a run that changed anything.
  <!-- verify: grep -n "export const TILE_CONCURRENCY" modules/cms_ui/source/frontend/src/components/fleet-intelligence/overview/tileApprove.ts -->
- **Rows and links.** Rows show the VIN and the fleet. Each link opens its screen with `?vin=`, which starts that
  screen's VIN filter.
- **Grouping.** The tile groups repeated recommendations with the same server rule as the screens' group cards
  (fleet health by fault, location and action; recall bookings by campaign and dealer; moves by route). One fault
  across many cars is one row reading "N vehicles" (moves: "N recommendations"), and the 25 rows are cut after
  grouping. A group row's link opens its screen with `?group=`, which shows only that group until **Show all
  recommendations**. A fleet-health group row can be selected when every car in it can (a dealer on each booking);
  the dialog then shows "Approved n of N" with each failed car's VIN and reason.
  <!-- verify: grep -n "_top_rows(listed, _compute_page_groups(deduped), deduped)" modules/cms_ui/source/handlers/main_api/fi_action_queue.py; grep -n "function isTileGroupApprovable\|function tileMemberIds" modules/cms_ui/source/frontend/src/components/fleet-intelligence/overview/tileApprove.ts; grep -n "function initialGroupParam\|function initialVinParam" modules/cms_ui/source/frontend/src/components/fleet-intelligence/action-queue/ActionQueuePanel.tsx -->

### Cost per mile and energy

Cost per mile is grouped by fleet, carmaker or vehicle. Every cost figure comes from ADP's `vehicle_cost_monthly`
view (energy, lease and insurance from `fleet_cost_events`, maintenance from `service_records`, miles from
`fleet_ops.daily_usage`), read once a day. Outliers are flagged by ADP's `vehicle_cost_baseline` view, which compares
each car with its own recent months and with same-model cars. The Costs screen leads with the same 12-month figure
as the overview; its other panels (the latest month's summary and breakdown, the monthly trend, the outliers and
recorded cost actions) read `/api/v1/fleet-intelligence/cost`, `/cpm/outliers` and `/cost-actions` for the fleets
the caller holds.

The **Energy** tab (`/fleet-costs?tab=energy`) shows, for the same month, kWh, energy cost, cost per kWh and the
depot vs public charging split for the scope, each fleet and each car, with ADP's energy outlier flag. It reads
`/api/v1/fleet-intelligence/energy`, built from ADP's `vehicle_energy_monthly` view. The Cost section's **Charging**
link opens `/charging`, which lists CMS's own charging sessions.

Thresholds and route details: [`services/fleet_intelligence/README.md` § Cost views and cost actions](../services/fleet_intelligence/README.md#cost-views-and-cost-actions).

### Lifecycle

The Lifecycle page shows when a car is worth selling: month by month, when its upkeep overtakes its remaining
value. One `GET /lifecycle` request fills two sections:

- **Your fleets**, the caller's fleets (the fleet filter applies). The Vehicles table shows 25 rows a page, sorts by
  vehicle and filters in the browser, and shows a car's VIN separately only when it differs from its id.
- **All Meridian vehicles (ADP)**: totals and averages across every Meridian car in ADP, from a rollup computed
  hourly. It is never a per-car list and is the same for every role. It assumes a 60,000 USD purchase price written
  off in a straight line, and says so. If the rollup is missing, 26 hours old or more, unreadable or malformed, this
  section says "Unavailable" with the reason and the fleet section still loads.

Provenance badges here, and on the Costs screen's cost-per-mile-by-carmaker panel, appear once their data has
loaded.
<!-- verify: grep -nE 'pageSize: 25|sortingField|propertyFiltering|row.vehicleId !== row.vin|!loading && <ProvenanceBadge' modules/cms_ui/source/frontend/src/components/fleet-intelligence/LifecycleView.tsx; grep -n '!loading && <ProvenanceBadge' modules/cms_ui/source/frontend/src/components/tco/CpmOemView.tsx -->

The `population` object's shape and its unavailable reasons:
[`services/fleet_intelligence/README.md` § Population block](../services/fleet_intelligence/README.md#population-block-the-adp-rollup-next-to-the-fleet).

### Preventive maintenance

`/pm-compliance` (Compliance → PM Compliance) shows each car's status per task (Overdue, Due, Current, No service
history) from ADP's `pm_vehicle_status`, and the fleet's PM plans: six task codes, each on a calendar or mileage
interval, created, edited and marked done on the same screen.
<!-- verify: grep -n -A2 '^TASK_CODES = (' services/fleet_intelligence/pm_plans.py -->

### Recalls and coverage

`/warranty` has three tabs:

- **Recalls**: each campaign with its confirmed and population vehicles as two separate numbers, how many are
  remedied, grounded or awaiting a decision, and the campaign's full safety text.
- **Warranty**: DMS's claims for the fleet's cars (claim number, VIN, status, DMS's verdict and reason word for
  word, the amount claimed, and the amount paid once the claim is `Paid`), and DMS's open warranty candidates
  (repair order and line, VIN, repair date, labour operation, fault code, coverage group, verdict and reason; DMS
  gives no amount for a candidate, so none is shown). When DMS sends no VIN, the VIN column shows the vehicle id;
  each cell links to the car.
  <!-- verify: grep -n 'c.vin || c.vehicle_id' modules/cms_ui/source/frontend/src/components/recall-warranty/WarrantyTab.tsx -->
- **Recommendations**: the recall and warranty items of the Action Queue, with a dealer picker on recall bookings
  and **Approve selected** for several items of one campaign, each still its own decision with its own fleet checks.

Recalls come from ADP's `fleet_recall` views and warranty from DMS, both read hourly into a cache. A recall
approved for grounding is recorded by AVX through `POST /api/v1/fleet-intelligence/groundings` with the operator's
token. Backend: [`services/fleet_intelligence/README.md` § Recall and warranty views and groundings](../services/fleet_intelligence/README.md#recall-and-warranty-views-and-groundings);
deployment: [docs/deployment-reference.md § Fleet Intelligence prerequisites](deployment-reference.md#fleet-intelligence-prerequisites)
(recall and warranty subsection).

### Rebalancing

`/fleet-rebalancing` is for fleets whose `fleetType` is `rental`. It shows utilization by location (on-rent hours
within each location's opening hours), ADP's demand forecast 7 or 30 days ahead (`/demand?days=`), the locations
with too many or too few cars, a map, and the tabs Rebalance Actions, Vehicle Availability, Agent Activity and
Rebalance History. Depot fleets (`delivery`, `field`, `public`) get trip-based utilization only, and the page says
"Demand forecasts and moves apply to rental and car-share fleets."
<!-- verify: grep -n '_DEMAND_DAYS = ' services/fleet_intelligence/rebalance_source.py -->

The figures come from ADP's `adp_{stage}_fleet_rebalance` views, read daily at 06:40 UTC into a cache. AVX's
rebalancing agent runs at 06:00 UTC and puts move recommendations in the Action Queue. An approved move is recorded
in `cms-{stage}-storage-vehicle-moves` and sets each car's `locationId`: operator approvals go through
`POST /api/v1/fleet-intelligence/moves`, rule approvals through FI's IAM-only internal API. Routes:
[`fi-rebalancing-api.md`](../services/fleet_intelligence/docs/fi-rebalancing-api.md); deployment:
[docs/deployment-reference.md § Fleet Intelligence prerequisites](deployment-reference.md#fleet-intelligence-prerequisites) (rebalancing
subsection).
<!-- verify: grep -n 'Schedule.cron(minute="40", hour="6")' deployment/stacks/ui_stack.py; AVX schedule: grep -n "component: 'rebalance'" infrastructure/lib/vsa-tier2-stack.ts (AVX repo) -->

### Fleet health

The Service page (`/alerts/maintenance`) has Alerts, Faults, Health findings and Recommendations tabs; PM is on
`/pm-compliance`.

- **Faults** come from ADP's `vehicle_fault_status` and `fault_fleet_summary` views, read hourly into a cache.
  **Health findings** come from AVX's findings table.
  <!-- verify: grep -n 'Schedule.cron(minute="47")' deployment/stacks/ui_stack.py -->
- **Alerts** names each car by its VIN (or its vehicle id when the VIN isn't known) and keeps only the newest row
  when a car has the same alert type twice. Picking a fleet asks the API for that fleet's alerts only
  (`GET /api/v1/maintenance-alerts?fleetId=`), which refuses a fleet outside the caller's scope. The service
  history on the same tab still loads all the caller's records.
  <!-- verify: grep -nE 'id: "alerts"|header: "VIN"|row.createdDate > prev.createdDate|&fleetId=' modules/cms_ui/source/frontend/src/components/alerts/maintenance/ServiceDashboard.tsx; grep -n 'denied = _deny_requested_fleet_out_of_scope' modules/cms_ui/source/handlers/main_api/index.py -->
- **Return to service** after a fault grounding is refused until every fault code on the grounding has a DMS repair
  order (Ready, Delivered or Invoiced, with a mapped labour operation) dated on or after the code was last seen.
- **Carmaker screens** in the CS portal (Fault Patterns `/diagnostics/fault-patterns`, Quality Signals
  `/diagnostics/quality-signals`, Digital Thread `/diagnostics/digital-thread`, Campaigns `/software/campaigns`,
  Diagnosis Workbench `/software/workbench`) are open to `connected-services`, `product-engineer` and
  `platform-admin`. Only `product-engineer` can start, accept or decline an investigation, or issue a campaign.

Routes: [`services/fleet_intelligence/README.md` § Fleet health, PM plans and fault groundings](../services/fleet_intelligence/README.md#fleet-health-pm-plans-and-fault-groundings);
deployment: [docs/deployment-reference.md § Fleet Intelligence prerequisites](deployment-reference.md#fleet-intelligence-prerequisites)
(fleet health subsection).

### Fleet vehicle list

On a fleet's page (`/fleets/management/<fleetId>`), typing in the vehicle list searches on the server
(`GET /api/v1/vehicles?fleetId=…&search=…`) for the text in the VIN, make or model, within the caller's fleet scope.
The count is the number of matches in the fleet, and the first 100 load.
<!-- verify: grep -nE 'search=|limit=100&page=1' modules/cms_ui/source/frontend/src/components/fleets/fleet-management/components/FleetDetailsPage.tsx; grep -n 'contains(vin, :search) OR contains(make, :search) OR contains(model, :search)' modules/cms_ui/source/handlers/main_api/index.py -->

## Cost items not itemised

These items are left out of the README's [Sample Cost Table](../README.md#sample-cost-table) on purpose.

- **Simulation monitoring, a few dollars a month.** The FWE host's custom CloudWatch metrics (`CMS/FweHost`), the
  simulation stack's alarms, one customer-managed KMS key for the alarms topic, and the daily
  `cms-{stage}-fwe-host-refresh` Lambda (about 30 runs a month). Too small to change the rounded total.
  <!-- verify: grep -c 'cloudwatch.Alarm(' deployment/stacks/simulation_stack.py; grep -n '"MetricName' deployment/stacks/simulation_stack.py; grep -n 'kms.Key(' deployment/stacks/simulation_stack.py -->
- **The history feeds.** The live tier's own run rate (FWE hosts, certificates, DynamoDB and IoT; no Fargate, since
  all 18 cars run FleetWise) is measured by `deployment/scripts/live_tier_cost_meter.py` and given in
  [§ CMS → ADP history](#cms--adp-history-stage-2). Its 18 certificates are also in the table's Secrets Manager row.
  The daily top-up is estimated at under $5 a month. Both are demo stand-ins for a fleet's real feeds, so a customer
  deployment carries neither; the Secrets Manager row counts this demo's simulated cars, the live tier's included.
- **The daily vehicle snapshot, about $0.70 a month** where it is deployed (`-c vehicle_snapshot=true`). One 07:30
  UTC run of `cms-<stage>-vehicle-snapshot` (66 to 72 seconds at 1 GB on staging, under $0.05 a month) rewrites one
  row per managed car (4,250 rows of about 2.5 KB a day, about $0.25 a month in on-demand writes). Its 7 Athena
  queries scanned 2.6 GB in a day, about $0.40 a month at $5 per TB.
  <!-- verify: rows and size: aws dynamodb describe-table --table-name cms-staging-storage-vehicle-snapshot --region us-west-2 --query 'Table.[ItemCount,TableSizeBytes]'; run time: aws cloudwatch get-metric-statistics --namespace AWS/Lambda --metric-name Duration --dimensions Name=FunctionName,Value=cms-staging-vehicle-snapshot --statistics Maximum --period 86400 --start-time <date> --end-time <date> --region us-west-2 -->
- **The Command Center, not measured.** Two Lambdas (the refresher, every 5 minutes or about 8,640 runs a month,
  which scans the vehicles, critical-events, campaigns and campaign-status tables each run; and the route Lambda,
  per portal view), four CloudWatch alarms, and, where `API_ACCESS_LOGS=true`, an API access log group kept for 7
  days. The vehicles scan is the part that grows with the fleet.
  <!-- verify: grep -n -A2 'self, "CommandCenterRefreshRule"' deployment/stacks/ui_stack.py; grep -c 'cloudwatch.Alarm(self, "CommandCenter' deployment/stacks/ui_stack.py; grep -n -A3 'self, "CMSAPIAccessLogs"' deployment/stacks/ui_stack.py -->

## Local Simulator

You can run the simulator on your own machine: a Python API on port 5001 runs the simulations, using Docker for the
FWE agent. The console finds it automatically when no cloud simulation endpoint is configured.

```bash
cd services/simulation
./manage_simulation.sh start
```

Local FWE mode uses an older v1.3.2 agent image and creates virtual CAN interfaces on your machine; the deployed
agent is v1.3.5. Details: [`services/simulation/README.md` § Local Simulator](../services/simulation/README.md#local-simulator-docker--python).

## Vehicle Identity and Entitlement

Three fields on the vehicle record decide who sees a car, how its data arrives and who may subscribe to it:

| Field | Values | Meaning | Set by | Writable |
|---|---|---|---|---|
| **`producer`** | `meridian`, `oem1`, `cms-native` | Who built the car. CS lists only `meridian` cars. | The producer | At creation only |
| **`dataSource`** | `vehicle-telemetry`, `cloud-telemetry` | How the data arrives (onboard agent or cloud feed), not who built the car | CMS | Per subscriber |
| **`sold_to`** | A DMS customer id, for example `CUST-0040014E` | Who may subscribe to the car | DMS | Never in CMS |

CS filters on `producer`, never on `dataSource`, so CMS's choice of how to receive data can't change what the
producer's registry shows. Subscription needs `sold_to` to match one of the caller's `custom:customerIds`. An
operator can't grant itself access by editing its fleet, because entitlement reads only fields the operator can't
write and the caller's token.

The Vehicles list's **Source** column shows whether a car is Onboard, Offboard or Unknown. Every staging car is a
Meridian ([Demo fleets and vehicle ids](#demo-fleets-and-vehicle-ids)). Enrolling OEM1 cars:
[`docs/architecture/oem1-add-vehicle.md`](architecture/oem1-add-vehicle.md) and the
[OEM1 troubleshooting guide](runbooks/oem1-add-vehicle.md). More on these fields:
[`docs/cs-portal-data-model-surfaces.md` § Vehicle attributes](cs-portal-data-model-surfaces.md#vehicle-attributes-producer-and-sold_to).

## Known Issues

1. **A store-and-forward campaign counts as live coverage.** The coverage checks (`_ensure_telemetry_campaign` and
   `covers_vin`) count a RUNNING store-and-forward campaign as live coverage. Store-and-forward is on, so a car whose
   only RUNNING campaign is store-and-forward starts trips with no live telemetry. Workaround: give every car at
   least one RUNNING time-based campaign that isn't store-and-forward, targeting `vehicle:<VIN>` or `all`.
2. **Store-and-forward campaigns can't be assigned from the fleet page.** The fleet page lists every template, but
   the API refuses a store-and-forward one on fleet assign and on a RUNNING `/api/v1/fleet-campaigns/status` (400,
   "store-and-forward campaigns are assigned through /api/v1/campaigns/assign, which checks each car's stored-data
   cap"), and the page shows no error. Assign them through `/api/v1/campaigns/assign`. Also,
   `/fleet-campaigns/status` sets the status of every campaign of the fleet, not only the selected one: suspending
   one suspends all, and if any has partitions, resuming any is refused.
3. **Fixed in v0.4.1: the FWE simulation host ran out of kernel memory.** The agent leaked a socket for each UDS
   request no ECU answered, which filled the host in about 2.5 days while ECS still reported it healthy. Patch 4 in
   `services/simulation/Dockerfile.fwe` fixes it, and the published `cms-fwe-agent` image carries the fix, so the
   default `SIM_IMAGE_MODE=published` path needs no local build. Two safeguards also ship: `cms-{stage}-fwe-host-refresh`
   replaces the host daily and restarts its agents, and `cms-{stage}-fwe-host-memory-low` alarms on the host's
   memory. See [docs/deployment-reference.md § FWE host refresh](deployment-reference.md#fwe-host-refresh-host-metrics-and-the-iso-tp-socket-leak).

## Deployment and operations

CMS runs as a single staging environment in us-west-2. For a laptop deploy:

```bash
bash deployment/scripts/preflight-staging.sh   # read-only checks, about 30 s
make -C deployment staging-deploy              # about 45 min, creates real AWS resources
make -C deployment tear-down-staging           # removes everything; asks for confirmation
```

`staging-deploy` loads the stage's settings and adds safety checks around `deploy-all`, which still works for
phased deploys. Before deploying to a new Region or publishing a release, run the clean-deploy test
(`make -C deployment clean-deploy-test REGION=<region>`, default `ap-northeast-1`): it deploys into a fresh Region,
seeds demo data, runs 15 checks, then tears down and audits. It isn't a CI gate, because a fresh Region costs money.
[docs/deployment-reference.md § Clean-deploy integration test](deployment-reference.md#clean-deploy-integration-test) has the details,
and [docs/DEPLOYMENT.md](DEPLOYMENT.md) is the full runbook.
