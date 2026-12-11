# Guidance for Connected Mobility on AWS

A comprehensive reference accelerator with CDK modules to help customers build fleet management, telematics, and connected vehicle applications on AWS using modern streaming analytics and IoT platforms.

**Multi-OEM telemetry normalization** is a named capability of this accelerator: telemetry
arriving in different vendor shapes is normalized into one canonical model, so a mixed-OEM fleet
presents a single operational view. The design is documented in
[docs/oem-telemetry-normalization-design.md](docs/oem-telemetry-normalization-design.md).

Stated plainly, because the distinction matters when evaluating this repo: **one vendor source is
implemented** end-to-end, and the second-source path is **open and unpopulated** — the manifest
and transform seams exist and are exercised by one vendor, but no second vendor source ships
here. Adding one is integration work against those seams, not new architecture.

> **Migrating from AWS IoT FleetWise?** AWS's IoT FleetWise
> [availability-change notice](https://docs.aws.amazon.com/iot-fleetwise/latest/developerguide/iotfleetwise-availability-change.html)
> states: *"The Guidance for Connected Mobility on AWS provides guidance on how to
> develop and deploy modular services for connected mobility solutions that can be
> used to achieve equivalent capabilities as AWS IoT FleetWise."* See
> [`docs/migrating-from-fleetwise.md`](./docs/migrating-from-fleetwise.md) for a
> concept map, an honest disclosure of two gaps (data destinations and vision-system
> data), and pointers into the code.
>
> **Note on terminology.** Throughout this repository, **"FleetWise Edge" / "FWE"**
> refers to the open-source
> [AWS IoT FleetWise Edge Agent](https://github.com/aws/aws-iot-fleetwise-edge)
> (built from source in `services/simulation/Dockerfile.fwe`) — not the AWS IoT
> FleetWise managed service. CMS does not depend on the managed service.

## Table of Contents

1. [Overview](#overview)
    - [Cost](#cost)
2. [Prerequisites](#prerequisites)
    - [Operating System](#operating-system)
3. [Deployment Steps](#deployment-steps)
4. [Deployment Validation](#deployment-validation)
5. [Running the Guidance](#running-the-guidance)
6. [Next Steps](#next-steps)
7. [Cleanup](#cleanup)
8. [FAQ, known issues, additional considerations, and limitations](#faq-known-issues-additional-considerations-and-limitations)
9. [Notices](#notices)
10. [Authors](#authors)

## Overview

This Guidance provides a modern, scalable telemetry architecture designed to handle high-volume, real-time data streams from connected vehicle fleets. It addresses the challenge of building enterprise-grade connected mobility platforms by providing pre-built, production-ready components that follow AWS Well-Architected principles.

**Why did we build this Guidance?**
Connected mobility applications require complex integration of IoT devices, real-time analytics, fleet management, and safety compliance systems. This Guidance accelerates development by providing tested, scalable components that customers can customize for their specific requirements.

**What problem does this Guidance solve?**
- Eliminates months of development time for core connected mobility infrastructure
- Provides secure, scalable telemetry ingestion and processing
- Implements industry best practices for fleet management and safety compliance
- Offers realistic simulation capabilities for testing without physical vehicle fleets
- Remote diagnostics — on-demand DTC read + clear + freeze-frame retrieval, ASAM SOVD-aligned JSON, over the existing MQTT commands transport

**Note on dealer-side surfaces:** Dealer-facing operations (service lane, warranty, certification, inventory, parts) have been separated into a companion accelerator, Guidance for Dealer Management System on AWS, a standalone application with its own React frontend and API. CMS focuses on fleet-operator and vehicle-owner journeys; DMS handles the dealer-network side of the business logic. <!-- verify: the DMS accelerator has no public mirror yet — do NOT add a repository link until one exists; both aws-samples and aws-solutions-library-samples returned 404 on 2026-09-02. -->

### Telemetry Source Modes

The solution supports four telemetry ingestion modes that can operate independently or side-by-side:

| Mode | Description | Data Path |
|------|-------------|-----------|
| **MQTT Direct** | Simulator publishes JSON telemetry directly to IoT Core via MQTT | IoT Core → MSK `cms-telemetry` → Flink processors → DynamoDB |
| **FleetWise Edge (FWE)** | [AWS IoT FleetWise Edge Agent](https://github.com/aws/aws-iot-fleetwise-edge) (v1.3.5, built with custom functions and store and forward, no IoT Jobs; see [`services/simulation/README.md`](./services/simulation/README.md#fleetwise-edge-fwe)) collects CAN bus signals based on campaign collection schemes, encodes as protobuf, and uploads to the cloud | FWE Agent → IoT Core → MSK `fw-telemetry-raw` → FWTelemetryProcessor (protobuf decode + signal mapping) → MSK `cms-telemetry-preprocessed` → Flink processors → DynamoDB |
| **OEM Cloud Connectors** | Real OEM cloud-to-cloud feeds (e.g., OEM1 gRPC streaming, REST polling). See [`services/connectors/`](./services/connectors/README.md#grpc-streaming-oem1-reference-implementation) | OEM gRPC/REST → MSK `cms-telemetry-oem` → OEMTelemetryProcessor (manifest-driven transform) → MSK `cms-telemetry-preprocessed` → Flink processors → DynamoDB |
| **Connected Services (CS) Bridge** | Third-party external producers post telemetry via HTTP to the CS ingest endpoint; a scheduled puller normalizes and writes to canonical storage | HTTP POST → API Gateway → `cs-source-telemetry` DDB table → puller Lambda (1-min cron) → canonical `cms-storage-telemetry` DynamoDB <!-- verify: grep -c "cs-source-telemetry" deployment/stacks/meridian_ingestion_stack.py | xargs -I {} test {} -gt 0 && echo "table exists" --> |
| **CS portal-triggered simulation (Path B)** | The Connected Services portal can trigger a vehicle simulation via the subscriptions plane (`POST /simulate/start`), which gates the call on `connected-services` Cognito group membership, derives the transport from the vehicle's `dataSource` (never accepted as a parameter), and dispatches to the simulation Lambda with optional trip parameters (city, trips, route_length, safety_scenarios, maintenance_scenarios). See [`docs/cs-portal-data-model-surfaces.md`](docs/cs-portal-data-model-surfaces.md) § Simulation and the simulation topology note below. | HTTP POST `/simulate/start` (subscriptions plane) → `_require_operator` guard → dataSource resolution → simulation Lambda → IoT Core basic ingest → product rule → MSK `cs-product-*` → OEMTelemetryProcessor → MSK `cms-telemetry-preprocessed` → Flink processors → DynamoDB <!-- verify: grep -n "def handler\|def _SIMULATION_DISPATCH" services/connectors/subscriptions/simulate_vehicle/handler.py --> |

### Dynamic Data Collection with FleetWise Edge

In FWE mode, data collection is fully dynamic and campaign-driven — no code changes are needed to adjust what signals are collected, how often, or under what conditions:

**Signal Catalog & Decoder Manifest**: The system maintains a signal catalog of VSS-aligned signals (engine, ADAS, body, cabin, chassis, EV/charging, environment, fleet management, GPS, and more). CAN signals map to message/signal definitions in the DBC file (`services/simulation/can/cms-fleet.dbc`; it defines 287, and a car decodes the ones its manifest build lists <!-- verify: python3 -c "import cantools; print(sum(len(m.signals) for m in cantools.database.load_file('services/simulation/can/cms-fleet.dbc').messages))" -->). 

**Per-model decoder manifests**: each vehicle model has its own decoder manifest (on staging since 2026-12-06: the baseline `cms-fleet-v3` plus seven Meridian model manifests `meridian-{azimuth,windrose,trailwind,crestwind,zephyr,sirocco,mistral}-v1`, each with a published `CURRENT_BUILD` pointer <!-- verify: aws dynamodb scan --region us-west-2 --table-name cms-staging-decoder-manifest --filter-expression 'sk = :s' --expression-attribute-values '{":s":{"S":"CURRENT_BUILD"}}' --query 'Items[].pk.S' -->), so campaigns can be cross-model. The baseline tells the FWE agent how to decode raw CAN frames into named signals for the universal model; a model's manifest keeps the baseline signals its powertrain profile allows (`powertrain`, `keepSignals`, `dropSignals`, `alwaysKeep` in `deployment/config/fwe_model_manifests.yaml`). Each build carries a version ID derived from its content (e.g., `meridian-azimuth-v1@<hash>` or `cms-fleet-v3@<hash>`), and a new build reaches running agents without a restart. A vehicle's model determines which manifest it uses; the processor resolves each car's manifest per check-in.

**Campaign-Driven Collection**: Campaigns define what to collect and when. Time-based campaigns (e.g., `cms-fleet-telemetry-30s`) collect all signals every 30 seconds. Condition-based campaigns (e.g., `cms-safety-harsh-braking`) use compound conditions (AND, OR, NOT, arithmetic, comparisons, window functions, math functions) and trigger collection only when specific signal conditions are met. Event-capture options let you set sample buffer size (1 to 3,000), minimum sampling interval, post-trigger duration, compression (off or Snappy), and store-and-forward (on since 2026-12-08) <!-- verify: git grep -n "store_and_forward: true\|store_and_forward: false" -- deployment/config/fwe_agent.yaml -->. Campaigns are cross-model by default and reach every model's cars; a campaign can be pinned to one model's manifest to restrict coverage. Campaigns can target individual vehicles or the entire fleet. Trigger mode defaults to `RISING_EDGE`; `ALWAYS` fires on every evaluation while the condition is true. See [`docs/migrating-from-fleetwise.md`](docs/migrating-from-fleetwise.md) § Supported campaign features for the condition grammar, limits (expression 2,048 chars, tree 10 levels deep), and event-capture bounds. <!-- verify: git grep -n "_MAX_EXPR_LEN: int = 2048\|_MAX_DEPTH: int = 10" -- services/data_processing/lambda/condition_grammar.py --> <!-- verify: git grep -n "cms_sample_buffer_cap: 3000" -- deployment/config/fwe_collection_profiles.yaml -->

**CampaignSyncProcessor**: A Flink application that listens for FWE agent checkins on the `fw-checkin` Kafka topic. On each checkin, it queries DynamoDB for active campaigns assigned to the vehicle, resolves the car's model's decoder manifest, builds CollectionSchemes protobuf dynamically with that manifest's sync ID, and publishes the decoder manifest + collection schemes to the agent via IoT Core MQTT. This means campaigns can be created, modified, or suspended in real-time without restarting the agent. From each check-in it also records every car's sync status per campaign in a new status table (`cms-{stage}-vehicle-campaign-status`; `HEALTHY`, `OUTDATED`, `PENDING`, `MISSING`, `NOT_SENT`), which the console shows on the vehicle page (per car) and in the campaign viewer (cars per model).


**Sample lake (optional)**: With `DEPLOY_FWE_LAKE=true`, CMS adds the stack `cms-{stage}-fwe-lake`: Iceberg tables `signal_samples`, `location_samples`, `sample_errors` and `active_dtc_snapshots` in AWS Glue, an Athena workgroup and a daily retention job. With `DEPLOY_FWE_LAKE_WRITER=true` as well, a separate Managed Flink app, `cms-{stage}-fwe-lake-writer`, reads `fw-telemetry-raw` on its own consumer group and stores every FWE sample with the time the car measured it, for 730 days (`retention_days` in `deployment/config/fwe_lake.yaml`). Separately from the lake switch, the live path now moves current values forward only in car time and keeps uploads older than `late_upload_threshold_seconds` (900 s) off trips, safety, maintenance and live state. Off by default; deployed and live-verified on staging (2026-12-06). Deploy steps, settings and the reader's dedup rule: [docs/DEPLOYMENT.md § FWE sample lake](./docs/DEPLOYMENT.md#fwe-sample-lake-optional). <!-- verify: grep -n "DEPLOY_FWE_LAKE" deployment/app.py; grep -n "retention_days\|late_upload_threshold_seconds" deployment/config/fwe_lake.yaml -->

**Connection Lifecycle**: The CampaignSyncProcessor also manages vehicle connection status in Redis. On checkin, it sets `connectionStatus: "connected"`. A periodic staleness check (configurable via `FWE_DISCONNECT_TIMEOUT_MS`, default 2 minutes) marks vehicles as `"disconnected"` if no checkin is received.

**Architecture (FWE mode)**:
1. Simulator generates telemetry → encodes as CAN frames via DBC → writes to `vcanN`
2. FWE agent reads CAN frames from `vcanN`, decodes using decoder manifest, filters per campaign rules
3. FWE agent uploads collected signals as protobuf to IoT Core → MSK `fw-telemetry-raw`
4. FWTelemetryProcessor decodes protobuf, maps signal IDs to names via signal catalog → MSK `cms-telemetry-preprocessed`
5. Standard Flink pipeline (trips, safety, maintenance, telemetry) processes the data → DynamoDB + Redis

**Multi-Vehicle Simulation**: Each vehicle gets its own isolated virtual CAN bus (`vcan0`, `vcan1`, etc.) with a dedicated FWE agent task and simulator task. The Lambda automatically allocates the next available vcan interface when starting a new vehicle simulation.

**OBD-II and diagnostics**: OBD-II native support via a simulated ECU on `0x18DAF110` (29-bit ID), answering mode 01 (live data) and mode 03 (active DTCs). Ten standardized signals (`Vehicle.OBD.*`) collected via any campaign and decoded with FWE's `obd-decoders.json`. <!-- verify: grep -n "Vehicle.OBD\\." deployment/config/fwe_live_reader_signals.json | wc -l; expect 10 --> Active DTCs optionally uploaded to a sample lake table (`active_dtc_snapshots`). Time- or condition-based `DTC_QUERY` fetches read UDS DTCs, snapshot (freeze-frame) records and extended data records. **Remote Commands**: FWE v1.3.5 native support via the `commandsTopicPrefix` configuration. Commands are delivered as protobuf `CommandRequest` messages on `cms/commands/things/{VIN}/executions/{id}/request/protobuf`. CMS's agent has no IoT Jobs and no Device Shadow. **SOME/IP**: Custom SOME/IP interfaces are supported on the agent via the [FWE SOME/IP data source and command dispatcher](https://github.com/aws/aws-iot-fleetwise-edge/tree/v1.3.5/src/datamanagement/datainspection/src/SomeipDataSource.cpp), configured with per-service FIDL, CommonAPI, and vsomeip settings. The example agent includes a simulated SOME/IP service with 31 signal subscriptions (IDs 1300-1330) and seven typed-value command actuators (`Vehicle.actuator1`, `2`, `3`, `4`, `5`, `9`, `20`; IDs 1331-1337) with `someip_set_*` commands. <!-- verify: grep -c "someip_set_" services/commands/someip_commands.py  # expect 7 --> **On-request store-and-forward upload**: campaigns with the `upload_on_request` condition can be triggered to sync stored data to the cloud via a vehicle signal (e.g., a button press in the UI). Each interface has a switch in `deployment/config/fwe_agent.yaml`. Live on staging since 2026-12-08; SOME/IP commands since 2026-12-09. See [`docs/migrating-from-fleetwise.md`](docs/migrating-from-fleetwise.md) § Concept map (stage 4 rows) and § Campaign creation refusals.

![Architecture Diagram](/documentation/architecture-overview.png)

### Architecture Flow

1. **Vehicle Connectivity**: Vehicles connect securely to AWS IoT Core using X.509 certificates and MQTT protocol. Each vehicle's certificate is attached exclusively to its own IoT thing, which carries the vehicle's `vehicleId` as an attribute, and the certificate's only policy, `CMS-Vehicle-IoT-Policy-Scoped`, limits it to that vehicle's client IDs and topics. The same certificate serves the FleetWise Edge agent (client ID `<VIN>`) and the simulator (client ID `<VIN>-sim`). In FleetWise Edge mode, the FWE agent handles connectivity, authentication, and campaign-driven signal collection.
2. **Data Ingestion**: Telemetry data flows through Amazon MSK (Kafka) for high-throughput processing. MQTT Direct telemetry lands on `cms-telemetry`; FleetWise protobuf telemetry lands on `fw-telemetry-raw` and is decoded by the FWTelemetryProcessor before joining the standard pipeline.
3. **Campaign Management**: In FWE mode, the CampaignSyncProcessor monitors agent checkins, resolves active campaigns from DynamoDB, and pushes decoder manifests and collection schemes to the edge agent via IoT Core MQTT.
4. **Real-time Processing**: Apache Flink on Amazon Kinesis Data Analytics processes streams to generate trips, safety events, and maintenance alerts
4. **Data Storage**: Processed data is stored in DynamoDB with automatic scaling and backup
5. **Real-time State Management**: Amazon ElastiCache for Redis holds the latest value of every signal — the Flink telemetry processor writes every signal value to Redis hashes on each message, providing sub-millisecond vehicle state lookups. Redis geospatial indexing (GEOADD/GEOSEARCH) powers the map view, and Redis streams provide capped time-series for sparkline charts. Vehicle state expires automatically when telemetry stops. Separately, FleetWise-style Last Known State (state templates the FWE agent reports on, decoded and stored in DynamoDB) is opt-in per stage: [`docs/migrating-from-fleetwise.md`](docs/migrating-from-fleetwise.md) § Last Known State.
6. **Location Services**: Amazon Location Service provides maps, geocoding, and route calculation for vehicle tracking and trip planning
7. **Fleet Management**: Web application provides comprehensive fleet management, driver tracking, and analytics dashboards with real-time map visualization
8. **Simulation**: Integrated fleet simulator generates realistic telemetry for testing and development. Supports both MQTT Direct mode (JSON over MQTT) and FleetWise Edge mode (CAN signal generation → FWE agent → protobuf upload). In FWE mode, a persistent ECS task per vehicle runs the FWE agent alongside a `vehicle-ecu` sidecar that manages command subscriptions and vehicle presence state. Per-trip simulator tasks signal the vehicle-ecu and write CAN frames to isolated virtual CAN buses per vehicle, enabling multi-vehicle parallel simulation.
9. **CVX Chat Integration**: The web UI ChatAgent routes conversational fleet-operations requests to `/assistant/chat` on the CVX API, which invokes the AgentCore text runtime (`vsa_supervisor_text_staging`). The AgentCore runtime runs a Sonnet 4.6 supervisor agent that grounds responses via cross-account Retrieve against the Automotive Data Platform (ADP) Knowledge Base. This enables in-UI assistant surfaces for fleet-driver, service-advisor, and vehicle-owner personas without changes to the core CMS infrastructure stacks.

### Connected Services Portal — Data Model Surfaces

The Connected Services portal surfaces CMS's existing data-model backend as a read-only catalog for producers and external systems. **CS owns no data-model storage** — all data is read directly from CMS's deployed API.

**Six surfaces (four read-only, two read-write)**:
1. **Signal Catalog** — 302 signals in a VSS-style tree, grouped by `signal_group` (24 functional domains: adas, body, cabin_climate, chassis, powertrain, tpms, …). Sparse fields render distinctly from zero — `can_id` is present on 65 of 302 and `cycle_ms` on 204 <!-- verify: curl -s -H "Authorization: Bearer $TOKEN" https://enn83ljo91.execute-api.us-west-2.amazonaws.com/prod/signals | jq '.count' -->
2. **Vehicle Models** — 8 model manifests: 7 Meridian lines (`MERIDIAN-AZIMUTH`, `-CRESTWIND`, `-MISTRAL`, `-SIROCCO`, `-TRAILWIND`, `-WINDROSE`, `-ZEPHYR`) plus `CMS-FLEET-MODEL`, the CMS Universal baseline model. `vehicleCount` is deliberately **not** displayed — it is a stale stored count <!-- verify: curl -s -H "Authorization: Bearer $TOKEN" https://enn83ljo91.execute-api.us-west-2.amazonaws.com/prod/model-manifests | jq '.count' -->
3. **ECUs** — **9 distinct ECUs** (TCU, BMS, VCU, BCM, ADAS, IVI, GW, CCU, ECM), de-duplicated by `ecu` code from 65 raw entries across the 8 manifests. Sourced from `ecus[]` **on the model manifest, not by grouping signals** — `/signals` carries no ECU field. `signalCount` and `baselineVersion` are manifest-declared and present on only 8 of the 65 raw entries, so they render absent rather than zero <!-- verify: curl -s -H "Authorization: Bearer $TOKEN" https://enn83ljo91.execute-api.us-west-2.amazonaws.com/prod/model-manifests | jq '[.modelManifests[].ecus[].ecu] | unique | length' -->
4. **Decoder Manifests** — 9 manifests on staging (2026-12-06): `cms-fleet-v3` (the baseline every car falls back to), `cms-fleet-v4`, and the seven Meridian model manifests `meridian-{azimuth,windrose,trailwind,crestwind,zephyr,sirocco,mistral}-v1` <!-- verify: aws dynamodb scan --region us-west-2 --table-name cms-staging-decoder-manifest --filter-expression 'begins_with(sk, :p)' --expression-attribute-values '{":p":{"S":"DECODER#"}}' --select COUNT -->. The API returns name, version, description, `modelName`, status, and created-at. It carries **no CAN signal mapping and no firmware baseline**, so those tabs were removed rather than populated from fixtures <!-- verify: curl -s -H "Authorization: Bearer $TOKEN" https://enn83ljo91.execute-api.us-west-2.amazonaws.com/prod/decoder-manifests | jq '[.decoderManifests[] | keys] | flatten | unique' -->
5. **Data-Collection Campaigns** — list, grouped by campaign name (not by row type) with drill-in detail view per campaign. The list shows **11 campaigns** <!-- verify: aws dynamodb scan --table-name cms-staging-campaigns --region us-west-2 --output json --filter-expression "owner = :o" --expression-attribute-values '{":o":{"S":"oem"}}' | python3 -c "import json,sys; print(len({x['campaignName']['S'] for x in json.load(sys.stdin)['Items']}))" --> on staging (as of 2026-09-20), one row per campaign definition plus a rollup of its assignments. Only OEM-owned campaigns (`owner == "oem"`) are shown. Click a campaign name to open the detail view, which displays:
   - **Definition**: decoder manifest, collection scheme (`time_based` / `condition_based`), category, description, owner, created date
   - **Signals**: the campaign's `signalsToCollect` ids resolved against the signal catalog and grouped by `signal_group`, collapsed by default. Entry and distinct counts are both shown when they differ, because ids repeat — `cms-fleet-gps-10s` declares 293 entries resolving to 286 distinct signals <!-- verify: aws dynamodb get-item --table-name cms-staging-campaigns --region us-west-2 --key '{"campaignId":{"S":"cms-fleet-gps-10s"}}' --output json | python3 -c "import json,sys; s=json.load(sys.stdin)['Item']['signalsToCollect']['L']; print(len(s),'entries;',len({x['N'] for x in s}),'distinct')" -->
   - **Coverage**: for a UDS campaign, the ECUs polled by that campaign, read from `signalsToFetch` — real per-campaign attribution (`uds-dtc-polling` polls 9) <!-- verify: aws dynamodb get-item --table-name cms-staging-campaigns --region us-west-2 --key '{"campaignId":{"S":"uds-dtc-polling"}}' --output json | python3 -c "import json,sys; print(len(json.load(sys.stdin)['Item']['signalsToFetch']['L']))" -->. For a telemetry campaign, the ECU roster of vehicles running its decoder manifest, captioned to state explicitly that this is the **vehicle's** available ECUs and **not** an attribution of the campaign's signals to those ECUs — no signal→ECU mapping exists in any reachable surface
   - **Assigned Vehicles**: assignment rows with per-vehicle **Assign** and **Unassign** actions. Assignment sends the **VIN**, never a `vehicleId`, and refuses when no VIN is on record. Unassign is a destructive DELETE operation, labelled as such.

For the data contract, signals-to-collect resolution, ECU limitations, and assignment-row ownership model, see [`docs/cs-portal-data-model-surfaces.md`](docs/cs-portal-data-model-surfaces.md) § 5.
6. **Simulation** (NEW) — trigger telemetry simulation for any vehicle in the catalog. Transport is **derived** from the vehicle's `dataSource` and is never accepted as a parameter; a vehicle with no `dataSource` is rejected rather than defaulted <!-- verify: grep -n "def resolve_simulation_path" services/connectors/subscriptions/simulate_vehicle/handler.py -->

**Key Architectural Point**: CS reads these surfaces from CMS; it does not duplicate or reshape data. No new tables, no seeded JSON catalogs. This preserves a single source of truth shared across CMS, CS, and DMS.

**Entitlement**: Visibility is scoped by the `producer` attribute on each vehicle:
- CS inventory filters on `producer == meridian` 
- Simulation picker is unfiltered (a data product may legitimately cover another OEM's vehicles)
- Subscription eligibility depends on `sold_to` (DMS customer identifier on the vehicle) matching one of the caller's `custom:customerIds` claim values

For detailed architecture and API contracts, see [`docs/cs-portal-data-model-surfaces.md`](docs/cs-portal-data-model-surfaces.md).

### OEM1 Fleet Lifecycle Management

For fleets sourced from OEM1 cloud feeds, the platform provides bulk fleet management capabilities including enrollment, unenrollment, and real-time status synchronization. Key features:

- **Bulk Enrollment**: Fleet managers can enroll up to 500 vehicles at once with SKU (product) selection, driver assignment, and pre-flight capability validation. Enrollment requests are asynchronous and can take up to 7 days to complete per OEM1 provisioning timelines. The system enforces a **4 enroll requests/hour quota** per customer account.
- **Status Synchronization**: An automated status poller (runs every minute) drives enrollments to terminal states by polling OEM1's status API. Background status sync (every 15 minutes) maintains vehicle status freshness independent of manual requests.
- **Unenrollment**: Soft-remove (default) marks vehicles as inactive and removes fleet membership; hard-delete also removes the vehicle record entirely (trips/events preserved per compliance).
- **Admin Lambdas**: Seven serverless functions handle bulk operations, quota tracking, pre-flight checks, and background synchronization — see [`services/connectors/oem1/README.md`](./services/connectors/oem1/README.md) for architecture details and Consumer Action policy mappings.
- **Real-time UI**: Enrollment progress dashboard, per-vehicle status column with readiness indicators, and manual refresh capability with 60-second rate-limiting.

For detailed operational guidance and troubleshooting, see `docs/runbooks/oem1-fleet-lifecycle.md`.

### Vehicle Diagnostic Triage

The vehicle-detail diagnostic triage surface unifies DTC catalog verdicts, a full UDS/SOVD
scan, ECU identity/version-drift comparison, and a Stage 3 safety-classified routines
disclosure. After the 2026-09-25 redesign and its first browser UAT, the tab reads top to
bottom as: a health strip with the vehicle's status and the single **Run diagnostic scan**
button, then the self-test routines, then the diagnostic sessions table, then DTC history,
then technician detail. Opening a session shows its detail in a **modal** over the page. The
poll lives on the panel, so a scan keeps running while the modal is closed. Four
presentational components carry the layout: `DiagnosticsHealthStrip`,
`DiagnosticSessionsTable`, `SessionDetailView`, and `RoutineOffering`, which owns the
INERT / STATIONARY / SERVICE_ONLY gate.
<!-- verify: ls modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/diagnostics/*.tsx | grep -v __tests__ | wc -l   # expect 4 components -->

A fleet operator reads the vehicle's diagnostic state from the health strip and sessions
table, opens a session to see its detail, or dispatches the vehicle to a dealer service
center with the **Dispatch to service** button on the health strip. See [`docs/SOVD_ON_MQTT_DESIGN_PATTERN.md`](docs/SOVD_ON_MQTT_DESIGN_PATTERN.md)
for the transport-binding design pattern (SOVD data model over an MQTT binding on AWS
IoT Core, with a REST-to-MQTT gateway for ecosystem clients) and its
`Mapping to the reference implementation` appendix for the code correspondence.

- **SOVD command set**: the commands Lambda dispatches **six** SOVD command types
  onto the vehicle over the MQTT SOVD topic (`cms/commands/things/{vin}/executions/{execId}/sovd/request`):
  `read_dtcs`, `clear_dtcs`, `read_identity`, `read_freeze_frames`, `read_data`,
  `run_routine`. Note the reference-impl vocabulary (`read_dtcs` / `clear_dtcs` /
  `read_freeze_frames`) departs from the design pattern paper's standard-aligned
  names (`read_faults` / `clear_faults` / `read_freeze_frame`); the appendix on the
  paper documents the mapping.
  <!-- verify: python3 -c "import re,sys; src=open('services/commands/commands_lambda.py').read(); m=re.search(r\"if command_type in \\(([^)]+)\\)\", src); print(len([t.strip().strip(\"'\\\"\") for t in m.group(1).split(',') if t.strip()]))"   # expect 6 -->
- **DTC catalog verdicts**: every DTC code renders against a live event-catalog lookup
  (`GET /api/v1/event-catalog`) — an uncatalogued code shows no fabricated severity,
  never a default.
- **Powertrain-correct ECU scans**: the simulator resolves a per-vehicle powertrain
  profile (gasoline / diesel / hybrid / electric) before querying ECUs, so a
  battery-electric vehicle is never asked for engine or EVAP-system DTCs. <!-- verify: grep -c "^_PROFILES" deployment/scripts/powertrain_profiles.py -->
- **Diagnostic routines disclosure**: the routine catalog exposes **18 distinct
  routines** across the four powertrain profiles (ICE_GASOLINE, ICE_DIESEL, EV,
  HYBRID); a caller only ever sees the subset applicable to the vehicle's fuel
  type, resolved server-side.
  <!-- verify: python3 -c "import sys; sys.path.insert(0,'services'); from _shared.routine_catalog import _CATALOG; print(len({r['routine_id'] for e in _CATALOG.values() for r in e}))"   # expect 18 -->
  Routines are grouped by a server-derived **safety class**. The catalog defines
  **three classes**: `INERT` (read-only self-tests, remotely invocable),
  `STATIONARY` (vehicle-state preconditions the platform can verify — speed = 0,
  ignition on, park/neutral — remotely invocable from an authorised bay-side
  operator), and `SERVICE_ONLY` (preconditions the platform cannot observe —
  vehicle-on-lift, technician-on-site — refused remotely, listed with a reason
  string per D17). The fleet-operator-facing CMS surface stops at triage
  (observing the vehicle state); a technician at a dealership's service center
  performs actual repairs using the dealer-side DMS portal, which renders the
  same diagnostic panel and routine results as a continuation of the CMS
  session. `SERVICE_ONLY` routines render **no invocation control at all** (not
  a disabled button); refusal reasons render verbatim, with no client-side
  summarization or fabricated placeholder text. For the cross-platform
  diagnostic session details, see
  [Cross-platform diagnostic sessions (v1.5)](#cross-platform-diagnostic-sessions-v15) below.
  <!-- verify: grep -E "^(INERT|STATIONARY|SERVICE_ONLY) = " services/_shared/routine_catalog.py | wc -l   # expect 3 -->

**Demo fleet composition (staging, 2026-10-06).** Every staging vehicle is `Meridian`
(the platform's fully-modeled make, with ECU inventories, model manifests, and DID
profiles): 4,250 vehicles in four demo fleets, `demo-rental-carshare` 3,000,
`demo-lastmile-delivery` 800, `demo-field-service` 300 and `demo-city-public` 150.
<!-- verify: aws dynamodb scan --table-name cms-staging-storage-vehicles --region us-west-2 --projection-expression "make, fleetId" --output json | jq -r '.Items[] | "\(.make.S) \(.fleetId.S)"' | sort | uniq -c -->
The earlier mix of makes is gone: the OEM1 partner vehicles with Ford VINs were removed
(`issues/2026-10-02-oem1-partner-data-removal/`), and the Tesla and `DemoMotors`
reference rows were re-VIN'd to Meridian VINs by ADP spec
`2026-09-30-cms-adp-convergence-stage1` (Group 3). The OEM1 cloud-telemetry
integration path stays in the code as a reference; it has no staging vehicles now.
Group 6 of that spec enrolled the four fleets; see
[docs/DEPLOYMENT.md § Stage-1 demo fleets](./docs/DEPLOYMENT.md#stage-1-demo-fleets-cmsadp-convergence).

**Vehicle ids.** Every vehicle's `vehicleId` equals its VIN, since the vehicleId = VIN migration (spec
`2026-10-28-vehicleid-equals-vin`, run 2026-11-05 to 11-07). The read-only scanner below exits 0 only when
every vehicles row has `vehicleId == vin`.
<!-- verify: deployment/.venv/bin/python deployment/scripts/vehicle_identity_scan.py --stage staging --invariant -->
`POST /api/v1/vehicles` uses the VIN as the id: `vin` is required, trimmed and upper-cased, and must be 17
characters, digits and upper-case letters except I, O and Q. The new row's `vehicleId` is that VIN (a
`vehicleId` in the body is ignored), and the route answers 409 when a vehicle already holds the VIN or the id.
<!-- verify: grep -n "A-HJ-NPR-Z0-9\|'vehicleId': _vin_norm\|IndexName='vin-index'" modules/cms_ui/source/handlers/main_api/index.py -->

### CMS → ADP history (stage 2)

When the paired Automotive Data Platform (ADP) guidance runs its optional CMS ingest module, six
more CMS tables flow to ADP beside vehicles, fleets and fleet enrollments (and the tables other
specs add, such as `pm-plans`): `trips`,
`safety-events`, `dtc-history`, `service-history`, `charging-sessions` and `drivers`
(assignments only). Names, contact details and money fields stay in CMS. With them flows
`record-coverage`: for each vehicle, from which day CMS records its driving (feed `backfill` or
`live`) and its charging and faults (`live` only). ADP's `fleet_ops` views take CMS's rows inside
coverage and ADP's generated history outside it, so no day is counted twice. Maintenance alerts and
warranty claims do not flow. ADP spec `2026-10-04-cms-adp-convergence-stage2`.
<!-- verify: grep -n -A4 '^KINDS_BY_SOURCE' deployment/scripts/_lib/record_coverage.py; the tables: grep -n -A9 '^STAGE2_STREAM_CONTEXT' platform-foundation/stacks/optional/cms_ingest_source_stack.py (ADP repo) -->

What a customer copies is the flow plus the coverage records; in a real fleet a coverage record is
the vehicle's onboarding date per data feed. For the four demo fleets, CMS's history comes from three
demo stand-ins for a fleet's real feeds: a 90-day backfill of trips and safety events
([runbook](./docs/runbooks/managed-fleet-history-backfill.md)), a daily top-up that keeps it
current ([docs/DEPLOYMENT.md § Managed-fleet history top-up](./docs/DEPLOYMENT.md#managed-fleet-history-top-up-cms-stage-managed-history-topup)),
and the live tier.

**Live tier (staging).** 18 simulated vehicles drive live on their fleets' duty days (delivery
Monday to Saturday, field service and city Monday to Friday): `demo-lastmile-delivery` 7,
`demo-field-service` 6 and `demo-city-public` 5, no rental. Since 2026-11-02 every one runs the
FleetWise Edge agent, and no live-tier MQTT-direct workers run; manual simulation runs still offer
MQTT Direct. Each car's agent runs only around its drives (started 5 minutes before, stopped about 5
to 10 minutes after the drive ends), and the planner staggers the day's drives so at most 8 live-tier agents run at once:
the cluster has 10 FleetWise slots, 1 is kept free, and 1 holds an all-day agent that the live tier
didn't start. Between drives a car reads "Live, off duty". On 2026-10-22 the user decided to keep the
tier at this size; anything larger is a new decision. Its measured run rate is $66.07 per 30 days
(2026-11-03 to 11-08, the first all-FleetWise days) against a $200 ceiling. Runbook:
[docs/runbooks/live-tier-roster.md](./docs/runbooks/live-tier-roster.md); schedules and slots:
[docs/DEPLOYMENT.md § Live tier](./docs/DEPLOYMENT.md#live-tier-cms-stage-live-tier-schedules).
<!-- verify: aws dynamodb query --region us-west-2 --table-name cms-staging-storage-live-plan --key-condition-expression 'planDate = :r' --expression-attribute-values '{":r":{"S":"roster"}}' --output json | jq -r '.Items[] | "\(.fleetId.S) \(.mode.S)"' | sort | uniq -c  (ROSTER_PARTITION in services/simulation/live_tier/plan_store.py); duty days: grep -n 'weekdays:' deployment/config/duty_cycle.yaml; slots: grep -n '^CLUSTER_FWE_SLOTS\|^LIVE_TIER_RESERVE_SLOTS\|^AGENT_LEAD_S\|^AGENT_TAIL_S' services/simulation/live_tier/planner.py; cost: .kiro/specs/2026-10-22-vehicle-data-consistency/g9/cost-meter-1103-1109.log.txt, re-derivable with PYTHONPATH=services:deployment/scripts deployment/.venv/bin/python deployment/scripts/live_tier_cost_meter.py --stage staging --period-start <start> --period-end <end> --step 25 only while the period starts within 13 days (plan items expire after 14) -->

### Cross-platform diagnostic sessions (v1.5)

Fleet-operator diagnostic triage can be handed off to a dealer's service technician
without breaking the diagnostic-session thread. A CMS fleet-operator reading the vehicle
state from the Diagnostic Triage panel clicks **Dispatch to service**,
picks a dealer, and the same `sessionId` propagates to DMS: a repair order is
opened in `Draft`, evidence carries `sessionId + routinesRun[]`, and DMS's
service view auto-opens on the Diagnostics tab when both `initiated_by` names
CMS origin (`cms_booking` or `cms:` prefix) and `evidence.sessionId` exists.
The technician's subsequent invokes append to the same session log; the
fleet-operator sees the technician's work in-line on the CMS side. Full
staging playbook: `docs/DEPLOYMENT.md` § *v1.5 SOVD Diagnostic Sessions*.

Two seams stay deterministic:

- **`POST /api/dispatch`** (CMS) — resolves VIN → vehicleId via the existing
  centralized resolver (`main_api/index.py:1365`), re-derives VIN server-side
  before the outbound DMS call to close a client-supplied-VIN spoof, and reuses
  the module-level `_RefuseRedirects` opener so a redirect can never carry the
  operator token to an attacker-controlled host. Fleet-scope authorized before
  forwarding as defence-in-depth; DMS's `authorize_fleet_scope` is the
  authoritative control. <!-- verify: grep -c "'/api/dispatch' and method" modules/cms_ui/source/handlers/main_api/index.py -->
- **SERVICE_ONLY invoke gating** — a `dms-technician` may invoke `SERVICE_ONLY`
  routines **only** when an active repair order exists for the VIN at one of
  the technician's `custom:dealerIds`, with RO status in `{InProgress,
  AwaitingParts}` (the `_RO_PRESENCE_STATUSES` set — narrower than the general
  active set, because physical presence is the whole justification for the
  lift). `platform-admin` composite-holders are explicitly excluded: presence
  cannot be assumed for a bypass role. `fleet-viewer` is excluded regardless.
  <!-- verify: grep -c "^_RO_PRESENCE_STATUSES = " services/commands/commands_lambda.py -->

The `dms-technician` Cognito group is provisioned by the CMS `ui_stack.py`;
the DMS handler layer recognises it via `source/handlers/auth.py`. Deploying
the group is a v1.5 prerequisite operator step — see
`docs/DEPLOYMENT.md` § *v1.5 SOVD Diagnostic Sessions* for the exact commands.

### Routine Result Contracts & Verdict-Driven Diagnostics

The v1 routine-result pilot ships **6 pilot routines** with deterministic sim producers, schema-defined result shapes, and custom UI renderers, out of the **18** routines the catalog defines across four powertrain profiles. Every SUCCEEDED diagnostic response now carries a `verdict` field (`in_spec` / `marginal` / `out_of_spec`) that drives UI severity colouring — replacing generic "check completed" with actionable fault signals.

**Schemas & Sim**: `services/_shared/routine_result_schemas.py` <!-- verify: python3 -c "import sys; sys.path.insert(0, 'services'); from _shared.routine_result_schemas import ROUTINE_RESULT_SCHEMAS; print(len(ROUTINE_RESULT_SCHEMAS))" --> defines the 6 pilot schemas. `services/simulation/routine_sims.py` produces deterministic per-(vehicle, routine) results via `hashlib.sha256` seeding. Demo vehicles (`MRDN0000000000001`, `MRDN0000000000015`) carry hardcoded storytelling overrides for specific routines to exercise all three verdict bands.

**UI Renderers** (<!-- verify: find modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/routine-renderers -name '*Renderer.tsx' | wc -l --> 6 pilot + 1 fallback):
- `LampSelfCheckRenderer` — 4×2 grid with per-lamp icons + ambient lux
- `O2HeaterCheckRenderer` — 2-column kv grid (bank 1 response time vs. threshold)
- `EvapLeakTestRenderer` — pressure + leak rate kv grid
- `AbsPumpCycleRenderer` — observed vs. expected cycle count
- `PackIsolationRenderer` — resistance vs. threshold with degradation note
- `CellBalanceCheckRenderer` — per-cell voltage bar chart + max delta
- `RawDrawer` (fallback) — expandable raw-JSON for **12 non-pilot routines**
  the catalog defines but the pilot has not yet typed
  <!-- verify: python3 -c "import sys; sys.path.insert(0,'services'); from _shared.routine_catalog import _CATALOG; from _shared.routine_result_schemas import ROUTINE_RESULT_SCHEMAS as S; catalog={r['routine_id'] for e in _CATALOG.values() for r in e}; print(len(catalog - set(S)))"   # expect 12 -->

Every renderer reads `response.verdict` (no client-side recomputation per spec R5). Session log displays 🟢 / 🟡 / 🔴 verdict banners with routine-specific copy ("all lamps OK" / "N lamps marginal" / "N lamps failed").

**Cross-repo parity**: DMS's Diagnostics tab (v1.5 D9) renders the same payloads using byte-identical copies of the 6 renderers. `scripts/verify_renderer_parity.py` drift-guards both repos via CI.

See `docs/tech.md` § SOVD Routine Result Contracts for verified schema module, sim producer, and wire-shape details. See [`docs/SOVD_ON_MQTT_DESIGN_PATTERN.md`](docs/SOVD_ON_MQTT_DESIGN_PATTERN.md) for the transport-binding design pattern that carries these payloads.

### SOVD staging smoke

The end-to-end staging smoke lives at [`docs/SOVD-SMOKE-PLAYBOOK.md`](docs/SOVD-SMOKE-PLAYBOOK.md). It exercises the platform's SOVD surface from a single `fleet-operator` persona — the only persona that can invoke INERT routines from CMS — and, on the DMS side, the automated observation of the repair-order row that a `Dispatch to service` click creates. The latest run record is at [`docs/SOVD-SMOKE-RUN-2026-09-25.md`](docs/SOVD-SMOKE-RUN-2026-09-25.md), recorded after the Diagnostics tab redesign and the first end-to-end dispatch to DMS.

The playbook has 7 steps (Step 0 conditional prereq + Steps 1–6). The 2026-09-24 run ([`docs/SOVD-SMOKE-RUN-2026-09-24.md`](docs/SOVD-SMOKE-RUN-2026-09-24.md)) passed 6 of 7 steps, with Step 6 (Dispatch to DMS from the UI) blocked on a routing defect. The 2026-09-25 run ([`docs/SOVD-SMOKE-RUN-2026-09-25.md`](docs/SOVD-SMOKE-RUN-2026-09-25.md)), which supersedes it for the Diagnostics tab and Step 6, passed, and the dispatch reached DMS.
<!-- verify: grep -F "6 of 7 steps PASS. Step 6 BLOCKED" docs/SOVD-SMOKE-RUN-2026-09-24.md; grep -F "**PASS.**" docs/SOVD-SMOKE-RUN-2026-09-25.md -->

### Vehicle Detail Page — 7 Tabs for Fleet Operations

Each vehicle in the fleet has a detail page (`/vehicles/{vehicleId}`) that consolidates vehicle information and operations across **7 main tabs**:

1. **Overview** — Snapshot of vehicle status, recent activity, findings (safety events or diagnostics), maintenance due, and available actions
2. **Trips & Safety** — Historical trips and safety events (hard braking, speeding, collision detection) with timestamp, event severity, and geolocation drill-in
3. **Diagnostics** — On-demand and passive diagnostic trouble codes (DTCs) with freeze-frame data and severity levels, SOVD-aligned routine results
4. **Service, Recalls & Warranty** — Consolidated repair order history (from DMS when linked), open recalls and warranty coverage from the Fleet Intelligence API (`/vehicles/{vin}/recalls` and `/vehicles/{vin}/coverage`, built from ADP's recall views and DMS's warranty terms), and preventive maintenance schedule status. "No open recalls" shows only when the recall source was read; otherwise the tab says recall status is unavailable. A grounded vehicle shows a banner with **Return to service**, which is refused while the vehicle has an unremedied do-not-drive or confirmed safety recall, or when its recall status can't be read (including a vehicle no longer in the managed cohort)
5. **Remote Commands** — On-demand vehicle commands (lock/unlock, remote start, find vehicle, pre-condition cabin) and live vehicle state polling
6. **Vehicle Details** — Enrollment status, OEM-specific data, Connection type (the fleet's expected data source for the car), Connected Services card, and FleetWise campaign collection status
7. **Simulation** — Vehicle simulator controls (Start/Stop Agent), trip simulator, and FWE + simulator log viewers (disabled for offboard vehicles and read-only personas)

The page header is persistent and shows:
- **Identity**: Make/model/year, VIN, plate, fleet name, driver name (linked to driver detail page), and the source line (below)
- **Status line**: the connection badge. A Live or "Live, off duty" car adds its last-seen time, the most recent of `lastSeenAt`, `lastConnectedAt`, or telemetry `refreshedAt`; a history-only car shows an info popover instead, and "Last trip ended <date>" when its newest trip's end time is known
- **Attention pills**: Faults (critical and high DTC counts, for example "2 critical, 1 high faults"), Open recalls (from the Fleet Intelligence recall route for the VIN), "Telemetry not being collected" or "Couldn't verify telemetry campaign" (only for a car with a certificate on the FleetWise path; the first when no running campaign covers it, the second when coverage couldn't be read), Maintenance due within N days
- **Action bar**: Schedule Service (primary), Send Command (secondary), Edit/Move/Unenroll (overflow menu)

Write affordances are gated to `platform-admin` and `fleet-operator` with matching fleet scope; read-only personas (`fleet-viewer`, `dispatcher`, `guest`, drivers) see zero write affordances.

The page supports legacy deep links via `?tab=<legacy_value>` (e.g., `?tab=recalls` redirects to the consolidated Recalls tab, `?tab=warranty` → Service/Recalls tab) for backward compatibility with existing bookmarks.

See [`docs/architecture/vehicle-detail.md`](docs/architecture/vehicle-detail.md) for the full tab structure, data sources, backend routes, and persona matrix.

<!-- verify: ls modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/tabs/*.tsx | wc -l | xargs -I {} test {} -eq 7 && echo "7 tabs present" -->

### Vehicle values: starting facts, the daily snapshot and the source line

The vehicle page, the Vehicles list, the CS portal's vehicle record and the live tier read a car's
odometer, battery, tires, service and faults from one place, so the screens agree
(spec `.kiro/specs/2026-10-22-vehicle-data-consistency/`). They share the same history values; the CMS
vehicle page also overlays a newer live reading, which the CS record doesn't.

- **Starting facts.** Each managed car record carries a write-once `startingFacts` map: in-service
  date, starting odometer, battery size and starting health, tire fit date, make, model, model year,
  body type and powertrain. Only enrollment, the seeds when they create a car, and
  `deployment/scripts/vehicle_starting_facts.py` write it; seeds never overwrite an existing car.
  ADP reads it through its CMS ingest for every managed car's generated history.
- **Daily snapshot.** At 07:30 UTC the `cms-<stage>-vehicle-snapshot` Lambda derives each managed car's
  values from its history in ADP (odometer = starting odometer plus its daily miles; battery age,
  health and charge; tires; open and completed service; faults) and writes one row per car to
  `cms-<stage>-storage-vehicle-snapshot`, each value with the date it is "as of". A live or feed
  reading newer than that date wins on screen. A value with no reading shows "No reading yet",
  never 0, 0% or 100%.
- **Source line.** The page header names the data that is actually arriving: "Onboard device, live ·
  FleetWise Edge agent" (or "· Live simulator"), "Onboard device, last received <date>", "Carmaker
  cloud feed, last received <date>" or "…, nothing received yet". A history-only car shows no source
  line. The fleet's expected type shows only as "Connection type" in the Details tab.
- **Retired scripts.** `deployment/scripts/backfill_vehicle_models.py` and
  `deployment/scripts/reshape_demo_fleets.py` rewrote model and type fields on existing cars; both
  now exit 2 and write nothing.

Deploy and run details: [docs/DEPLOYMENT.md § Vehicle snapshot](./docs/DEPLOYMENT.md#vehicle-snapshot-cms-stage-vehicle-snapshot)
and [§ Starting facts](./docs/DEPLOYMENT.md#starting-facts-vehicle_starting_factspy).
<!-- verify: grep -n 'cron(minute="30", hour="7")\|table_name=f"cms-{stage}-storage-vehicle-snapshot"' deployment/stacks/vehicle_snapshot_stack.py; grep -n 'deriveSourceLine' modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/vehicleStatus.ts; grep -n 'is retired' deployment/scripts/backfill_vehicle_models.py deployment/scripts/reshape_demo_fleets.py -->

### Fleet-Operator Remote Commands

The Vehicle Detail **Remote Commands** tab offers a fleet operator four commands
across five palette buttons — `lock_all_doors` appears twice, as Lock and Unlock:
<!-- verify: grep -o "cmd: '[a-z_]*'" modules/cms_ui/source/frontend/src/components/vehicles/vehicle-detail/RemoteCommandsPanel.tsx | tee /dev/stderr | sort -u | wc -l   # buttons = total lines, commands = unique lines -->

- **Lock / Unlock All Doors** — asset security and driver lockout recovery
- **Remote Start** — engine start for duty-cycle prep
- **Find My Vehicle** — locate the vehicle
- **Pre-Condition Cabin** — climate prep before the driver arrives

The palette is scoped to the **fleet-operator and platform-admin** personas. Any
other persona (fleet-viewer, dispatcher, fleet-guest) sees an informational card
in place of the tab's contents and no command affordances.

Driver-idiom commands — panic mode, honk horn, flash hazards — are **not offered
in this palette**. They belong to the driver's own phone (the MeridianMotorsCompanion
iOS app), not to a fleet operator's console: an operator remotely activating panic
mode on a driver's van reads as alarming rather than as a feature.

Two scope notes, so the sentence above is not over-read:

- This is a **UI-affordance change, not an authorization change.** The commands
  Lambda (`services/commands/commands_lambda.py`) is unmodified and its endpoint
  remains reachable; server-side authorization is the real control. The persona
  gate governs what is rendered, not what is permitted.
- The **All Commands** section of the same tab renders whatever actuators the
  deployed decoder-manifest catalog serves, so it is the catalog — not this
  palette — that determines the full set of commands reachable from CMS.

For the full rationale see spec `2026-09-14-cms-frontend-fleet-persona-alignment`.

### Buy Tab: Discover & Configure Vehicle Journey

The platform provides an end-to-end retail ordering experience in the MeridianMotorsCompanion iOS app, accessed via a dedicated **Buy tab**. The journey comprises three phases:

**Phase 1 — Discover (Voice-First Catalog Exploration)**
- Anonymous or signed-in entry point launches DiscoverFlow with voice-first interface powered by Nova 2 Sonic
- Agent grounds responses in `vehicle_shopping_guide` KB source category (10 docs covering segment education, powertrain tradeoffs, financing primers, etc.)
- Agent tools: `catalog_query` (natural-language vehicle search), `catalog_compare` (side-by-side model comparison), `offers_lookup` (current promotional offers with required disclosure text), `lead_capture` (email + phone + consent → `vsa-acquire-leads` table)
- Cards render dynamically as agent narration surfaces catalog results; convergence CTA launches phase 2 with optional lead capture

**Phase 2 — Configure & Order (9-Step Configurator)**
- Linear wizard driven by `ConfiguratorFlow`: category → model → variant → color → accessories → review → finance → confirm → success
- Review step streams persona-tuned narration from AgentCore against selected configuration
- Finance step surfaces mock qualification tier + required disclosure text verbatim
- Reservation writes to `vsa-acquire-orders` table with optional `discoverLeadId` back-reference; receipt displays order ID
- Optional `variant_compare` tool lets the agent help compare variants of a selected model

**Phase 3 — Track Manufacturing & Delivery (10-Stage Pipeline)**
- OrderTrackerView displays order progression through: Order Placed → Payment Received → Assigned to Plant → Sub-Assembly → Paint → Final Assembly → Quality Control → Shipped → At Dealer → Ready for Delivery
- Per-stage narration via `manufacturing_explain` tool grounds stage-specific commentary in `vehicle_manufacturing` KB (12 docs on manufacturing process)
- 30-second polling reads current stage from `vsa-acquire-orders`; graceful degradation if Order API is unavailable
- Time-simulated backend advances orders through stages based per-tenant delivery cadence configuration

**Catalog & Configuration Schema**
- `vsa-acquire-catalog` DDB table (shared with Acquire phase): category, model, variant, color, accessory, offer, and optional IVE-package items
- `AcquireConfig` tenant extension: currency, symbols, plant network, delivery cadence, finance-partner names, Discover greeting/primed prompts (configurable per-tenant), guardrails ID
- Multi-tenant skinnable by design: all OEM-specific values flow from runtime config; no brand names in code

**Entry Paths**
- **Path A (Cold)**: Buy tab tap → DiscoverFlow opens anonymous (no LTM) or signed-in (LTM if available)
- **Path B (Warm, Demo-Only)**: PresenterControls mock trigger → DiscoverFlow pre-hydrated with returning-owner persona snapshot + path-B greeting swap
- Both paths converge at Order handoff via the same `ConfiguratorFlow`

For detailed deployment and schema documentation, see `docs/DEPLOYMENT.md § Discover Phase` and `docs/{acquire-catalog-schema.md, acquire-leads-schema.md}`.

**iOS client**: the Meridian Motors iOS app (Buy tab, Alerts tab, Controls, voice assistant) is in [`clients/ios/`](clients/ios/). See [`clients/ios/README.md`](clients/ios/README.md) for configuration against your deployed stacks and for building and running it on the iOS Simulator.

### Cost

_You are responsible for the cost of the AWS services used while running this Guidance. The sample table below covers the full **v0.2.x deployment** — OEM cloud connectors, multi-vehicle simulation, always-on Fargate services, and all 11 Managed Apache Flink applications are included in the totals rather than listed as separate variables. Re-verify against current AWS pricing pages before committing to a deployment, especially for Fargate task-hours (continuous on staging).<!-- verify: grep -n "Bedrock" README.md — after 2026-09-06 VFO teardown, CMS deploys no Bedrock Agents; sibling CVX still uses Bedrock but is a separate accelerator (see ~/.kiro/steering/active-projects.md CVX entry). -->_

### Fleet Intelligence — Cost & Lifecycle Analysis

Fleet Intelligence surfaces cost-per-mile (CPM) and lifecycle analysis for vehicle fleets by reading curated cost data from the Automotive Data Platform (ADP) via cross-account Athena queries. Accessible at `/fleet-intelligence/*` routes on the CMS UI.

**Key surfaces:**
- **Overview** — `/fleet-intelligence/overview`, the landing page (`/` redirects to it; Overview in the nav). Dispatchers and connect agents without write access land on Vehicles instead, and product engineers on Fleets: the first item of their own nav. Four headline KPIs with charts across the top (cost per mile, utilization, recall completion, warranty recovered), then, top to bottom: the Action Queue summary (recommendations waiting on the operator or an approval rule, including the ones no rule may approve), safety recalls, cost, utilization, warranty recovery, lifecycle, and agent activity. Each tile links to its full screen and shows its source's own "as of" time, or "Unavailable" with a reason when its source is not connected. The Cost tile and Cost per mile card read the Fleet Intelligence API's `/cpm` and `/cpm/outliers` (last 12 months), and the Lifecycle tile reads `/lifecycle`; fields those routes don't return read "Unavailable". The Action Queue tile counts what is waiting and names any Fleet Intelligence agent that has not run yet, rather than showing zero, and lets operators approve fleet-health rows from it (see Action Queue below); the Agent activity tile shows the newest 10 events (recommendations, decisions, and status changes across all agents) with a header link to the full `/fleet-intelligence/activity` paged screen showing the newest 50 per page. <!-- verify: grep -n "view: \"activity\", limit:" modules/cms_ui/source/frontend/src/components/fleet-intelligence/overview/fiApiSources.ts; grep -nE "^const PAGE_SIZE =" modules/cms_ui/source/frontend/src/components/fleet-intelligence/activity/AgentActivityPage.tsx --> Both read the Action Queue below. The safety recalls tile reads `/recalls` and the warranty recovery tile reads `/warranty/summary`, each with the recall or warranty items waiting in the Action Queue. The utilization tile and its card read `/utilization`, `/gaps` and `/actions` for each rental or car-share fleet, using the fleet types the top-nav fleet picker loaded: on "All my fleets" they show the rental fleet's figure under its name (one line per fleet when there are several), and for other fleets they say that fleet utilization applies to rental and car-share fleets. For local screenshots, a dev server started with `VITE_FI_OVERVIEW_SAMPLE_DATA=true` fills the tiles with sample data; production builds ignore the flag.
- **Action Queue** — Fleet Intelligence recommendations, each with its evidence, waiting on an operator decision or an auto-approval rule. Four screens: cost at `/fleet-costs/actions`, rebalancing at `/fleet-rebalancing/actions`, recall and warranty items on the Recommendations tab of Recalls & Coverage (`/warranty?tab=recommendations`), and fleet-health items (Book fleet service, Ground the vehicle) on the Recommendations tab of the Service page (`/alerts/maintenance?tab=recommendations`). Fleet operators and platform admins can approve, override or decline an item that carries a recommended action; fleet viewers and guests read only. Each screen shows when each agent last ran, or that it has not run yet, and a collapsed **Auto-approval rules** section for the fleet; a rule is always created disabled, and some action kinds can never be auto-approved. The cost, recall-warranty and rebalancing agents run daily in AVX; an approved cost action is recorded on the vehicle in CMS (`POST /api/v1/fleet-intelligence/cost-actions`, called by AVX with the operator's token) and then shows as carried out. Until an agent has run, its queue says it has not run yet. The items, decisions and rules live in AVX (the paired Agentic Vehicle Experience guidance): CMS's API reads AVX's tables directly within the caller's fleet scope and forwards each decision or rule change to AVX with the caller's own token, and AVX checks the fleet again and applies its guardrails. Routes and response fields: [`modules/cms_ui/source/handlers/main_api/docs/fi-action-queue-api.md`](./modules/cms_ui/source/handlers/main_api/docs/fi-action-queue-api.md); configuration: [docs/DEPLOYMENT.md § Fleet Intelligence Action Queue](./docs/DEPLOYMENT.md#fleet-intelligence-action-queue-avx). Status and VIN filters (added earlier, `f8f99e58b` on 2026-10-09, issue `2026-10-09-fi-cost-queue-defects`) apply to all four screens. Each screen filters by status (Waiting / Carried out / Declined / All statuses) and by VIN; a VIN of three or more characters that matches none of the rows under the current status filter says "No recommendations found for VIN …", with a **Clear fleet filter** button when one fleet is selected (the API has no VIN parameter, so the match runs in the browser, and neither filter applies to group cards). <!-- verify: grep -nE 'label: "(All statuses|Waiting|Carried out|Declined)"|vinQuery.trim\(\).length >= 3|Clear fleet filter' modules/cms_ui/source/frontend/src/components/fleet-intelligence/action-queue/ActionQueuePanel.tsx --> On the Service page, two or more waiting fleet-health items with the same fault code, location and action show as one group card; it lists the vehicles in a collapsible section, shows the shared disclosure once, calls approve or decline per vehicle, and has no "Approve with changes" (fleet viewers see no buttons). <!-- verify: grep -nE '<ExpandableSection|fh-group-disclosure|await (approveItem|declineItem)|\{canWrite &&' modules/cms_ui/source/frontend/src/components/fleet-intelligence/action-queue/FleetHealthGroupCard.tsx; grep -c 'Approve with changes' modules/cms_ui/source/frontend/src/components/fleet-intelligence/action-queue/FleetHealthGroupCard.tsx   # expect 0; grouping: grep -nE 'item.queueStatus !== "pending" \|\| item.feature !== "fleet-health"|arr.length < 2' modules/cms_ui/source/frontend/src/components/fleet-intelligence/action-queue/ActionQueuePanel.tsx --> Each decided vehicle in a group card shows the outcome the API returned, in the Status column's words (a decline reads "Declined"). A queue read that fails or answers unavailable shows its sentence inside the Recommendations table with a **Retry** button: the header, filters and page control stay, and Retry asks for the same page again. <!-- verify: grep -n "DecidedStatus queueStatus" modules/cms_ui/source/frontend/src/components/fleet-intelligence/action-queue/FleetHealthGroupCard.tsx; grep -n 'data-testid="queue-retry"' modules/cms_ui/source/frontend/src/components/fleet-intelligence/action-queue/ActionQueuePanel.tsx --> A decided item says who decided: you, the decider's display name, or an auto-approval rule. CMS looks the name up in its own user pool while it reads the queue, only for the items in that response, and falls back to the generic wording when the lookup fails; see `decidedByName` in the API doc above. On the overview's Action Queue tile, fleet operators and platform admins can approve waiting fleet-health items without opening the Service page. A checkbox is enabled only on **Book fleet service** rows that name a dealer and on **Ground the vehicle** rows; every other row keeps its link and a disabled checkbox, and fleet viewers and guests see no checkboxes. <!-- verify: grep -nE "TILE_APPROVABLE_KINDS.*=|\"book_fleet_service\",|\"ground_vehicle\"," modules/cms_ui/source/frontend/src/components/fleet-intelligence/overview/tileApprove.ts; grep -n "canDecideQueue(useUserRole())" modules/cms_ui/source/frontend/src/components/fleet-intelligence/overview/FleetIntelligenceOverview.tsx --> **Approve selected (n)** only opens a confirm dialog: it lists each selected vehicle (VIN, fleet, recommendation) and shows each distinct disclosure once, word for word, and nothing is approved until its **Approve** button. The approvals then go through the same per-item approve route with no parameters, 4 at a time, and each row shows its own result as it lands: "Approved", or the status and reason when AVX blocked, refused or failed it, or the request's error. Failed rows stay selected for **Retry failed**, and the tile re-reads after a run that changed anything. <!-- verify: grep -n "export const TILE_CONCURRENCY" modules/cms_ui/source/frontend/src/components/fleet-intelligence/overview/tileApprove.ts --> The tile's rows also show the VIN and the fleet (the API's `fleetId`, named from the top-nav fleet picker's list), and each Recommendation link opens its screen with `?vin=`, which starts that screen's VIN filter. <!-- verify: grep -n "withVin(FEATURE_ROUTE" modules/cms_ui/source/frontend/src/components/fleet-intelligence/overview/FleetIntelligenceOverview.tsx; grep -n "function initialVinParam" modules/cms_ui/source/frontend/src/components/fleet-intelligence/action-queue/ActionQueuePanel.tsx --> The tile groups repeated recommendations with the same server rule as the screens' group cards (fleet health by fault, location and action; recall bookings by campaign and dealer; moves by route), so one fault across many cars is one row reading "N vehicles" (moves: "N recommendations") and the other recommendations still reach the tile; the 25 rows are cut after grouping. A group row's link opens its screen with `?group=`, which shows only that group card until **Show all recommendations**. A fleet-health group row is selectable when every vehicle in it is (a dealer on each booking); approving it approves every vehicle through the same dialog and per-item route, and the dialog shows "Approved n of N" with each failed vehicle's VIN and reason. <!-- verify: grep -n "_top_rows(listed, _compute_page_groups(deduped), deduped)" modules/cms_ui/source/handlers/main_api/fi_action_queue.py; grep -n "function isTileGroupApprovable\|function tileMemberIds" modules/cms_ui/source/frontend/src/components/fleet-intelligence/overview/tileApprove.ts; grep -n "function initialGroupParam" modules/cms_ui/source/frontend/src/components/fleet-intelligence/action-queue/ActionQueuePanel.tsx --> No Agent activity screen shows the decider's name yet: the overview tile, the full Agent activity screen (`/fleet-intelligence/activity`) and the Rebalancing Agent Activity all say "Fleet operator" or "User", although the API fills `decidedByName` on the decided events it returns. <!-- verify: grep -n 'activityAgent(' modules/cms_ui/source/frontend/src/components/fleet-intelligence/activity/AgentActivityPage.tsx modules/cms_ui/source/frontend/src/components/rebalancing/FleetRebalancingDashboard.tsx; grep -c decidedByName modules/cms_ui/source/frontend/src/components/fleet-intelligence/overview/fiApiSources.ts   # expect 0 -->
- **Cost per mile** — aggregated by fleet, OEM, or vehicle, with outliers flagged by ADP's `vehicle_cost_baseline` view against the vehicle's own recent months and its fleet-model cohort (a total-cost rule and an energy-cost rule; thresholds in ADP's `fleet_cost/cost_parameters.sql`). Every cost figure comes from ADP's `vehicle_cost_monthly` view (energy, lease and insurance from `fleet_cost_events`, maintenance from `service_records`, miles from `fleet_ops.daily_usage`), read once a day. The Costs screen leads with the same 12-month figure as the overview; its other panels (the latest data month's summary and breakdown, the monthly trend, the outliers and the recorded cost actions) read `/api/v1/fleet-intelligence/cost`, `/cpm/outliers` and `/cost-actions`, cover the fleets the caller holds, and say "Unavailable" rather than zero when there is no data. Details: [services/fleet_intelligence/README.md](./services/fleet_intelligence/README.md#cost-views-and-cost-actions-avx-spec-2026-10-02-fi-cost-stage-b). Its **Energy** tab (`/fleet-costs?tab=energy`) shows, for the same month, kWh, energy cost, cost per kWh and the depot vs public split for the scope, each fleet and each vehicle, with ADP's energy outlier flag; it reads `/api/v1/fleet-intelligence/energy`, built from ADP's `vehicle_energy_monthly` view over `fleet_cost_events`. The Cost section's **Charging** link opens `/charging`, which lists CMS's own charging sessions.
- **Lifecycle view** — sell-timing analysis via month-by-month maintenance-cost vs. depreciation breakeven. One page with two sections from one `GET /lifecycle` request: **Your fleets** (the caller's fleets; the fleet filter applies) and **All Meridian vehicles (ADP)** (totals and averages across every Meridian vehicle in ADP, read from a rollup precomputed hourly; never a per-vehicle list, the same for every role). The population section uses a 60,000 USD straight-line depreciation assumption and shows it; if the rollup is missing, 26 hours old or more, unreadable or malformed, that section reads "Unavailable" with the reason and the fleet section still loads. The fleet section's **Vehicles** table pages 25 rows at a time, can be sorted by vehicle, and can be filtered in the browser; a vehicle shows its VIN as well only when the VIN differs from its id. Its provenance badges, and the one on the Costs screen's CPM by OEM panel, appear once their data has loaded. <!-- verify: grep -nE 'pageSize: 25|sortingField|propertyFiltering|row.vehicleId !== row.vin|!loading && <ProvenanceBadge' modules/cms_ui/source/frontend/src/components/fleet-intelligence/LifecycleView.tsx; grep -n '!loading && <ProvenanceBadge' modules/cms_ui/source/frontend/src/components/tco/CpmOemView.tsx -->
- **Preventive Maintenance** — `/pm-compliance` (Compliance → PM Compliance): each vehicle's status per task (Overdue, Due, Current, No service history) from ADP's `pm_vehicle_status`, and the fleet's PM plans (six task codes, calendar or mileage interval), created, edited and marked done there. <!-- verify: grep -n -A2 '^TASK_CODES = (' services/fleet_intelligence/pm_plans.py -->
- **Recalls & Coverage** — `/warranty`, three tabs. **Recalls**: each campaign with its CONFIRMED and POPULATION vehicles as two separate numbers, remedied, grounded and awaiting decision, and the campaign's full safety text. **Warranty**: DMS's claims for the fleet's vehicles (claim number, VIN, status, DMS's verdict and reason verbatim, the claimed amount, and the amount paid once the claim is `Paid`) and DMS's open warranty candidates (repair order and line, VIN, repair date, labor op, fault code, coverage group, verdict and reason; DMS carries no amount for a candidate, so none is shown). **Recommendations** (Fleet Intelligence): recall and warranty items of the Action Queue, with a rooftop picker on recall bookings and **Approve selected** for several items of one campaign, each still its own decision with its own fleet checks. Recalls come from ADP's `fleet_recall` views and warranty from DMS, both read hourly by the Fleet Intelligence Lambda into a cache (AVX spec `2026-10-05-fi-recall-warranty-stage-c`; [docs/DEPLOYMENT.md § Fleet Intelligence recall and warranty](./docs/DEPLOYMENT.md#fleet-intelligence-recall-and-warranty-avx-spec-2026-10-05-fi-recall-warranty-stage-c)). A recall approved for grounding is recorded by AVX through `POST /api/v1/fleet-intelligence/groundings` with the operator's token. On the Warranty tab the VIN column shows the vehicle id when DMS sends no VIN (new in this spec); each cell links to the vehicle. <!-- verify: grep -n 'c.vin || c.vehicle_id' modules/cms_ui/source/frontend/src/components/recall-warranty/WarrantyTab.tsx -->
- **Rebalancing** — `/fleet-rebalancing`, for fleets whose record has `fleetType` `rental`: utilization by location (on-rent hours inside each location's operating hours), ADP's demand forecast 7 or 30 days ahead (`/demand?days=`) <!-- verify: grep -n '_DEMAND_DAYS = ' services/fleet_intelligence/rebalance_source.py -->, the locations with too many or too few cars, a map, and the tabs Rebalance Actions, Vehicle Availability, Agent Activity and Rebalance History. Depot fleets (`delivery`, `field`, `public`) get trip-based utilization only, and the page says "Demand forecasts and moves apply to rental and car-share fleets." The figures come from ADP's `adp_{stage}_fleet_rebalance` views, read once a day at 06:40 UTC by the Fleet Intelligence Lambda into a cache. AVX's rebalancing agent (06:00 UTC <!-- verify: grep -n "component: 'rebalance'" infrastructure/lib/vsa-tier2-stack.ts  (AVX repo) -->) puts move recommendations in the Action Queue; an approved move is recorded in `cms-{stage}-storage-vehicle-moves` and sets each car's `locationId` (operator approvals through `POST /api/v1/fleet-intelligence/moves`, rule approvals through the IAM-only internal API). AVX spec `2026-10-06-fi-rebalancing-stage-e`; routes in [`services/fleet_intelligence/docs/fi-rebalancing-api.md`](./services/fleet_intelligence/docs/fi-rebalancing-api.md), deployment in [docs/DEPLOYMENT.md § Fleet Intelligence rebalancing](./docs/DEPLOYMENT.md#fleet-intelligence-rebalancing-avx-spec-2026-10-06-fi-rebalancing-stage-e). <!-- verify: grep -n 'Schedule.cron(minute="40", hour="6")' deployment/stacks/ui_stack.py -->
- **Fleet vehicle list** — on a fleet's detail page (`/fleets/management/<fleetId>`), typing in the vehicle list searches on the server (`GET /api/v1/vehicles?fleetId=…&search=…`): it matches the text inside the VIN, make or model, within the caller's fleet scope. The count shown is the number of matches in the fleet, and the first 100 load. <!-- verify: grep -nE 'search=|limit=100&page=1' modules/cms_ui/source/frontend/src/components/fleets/fleet-management/components/FleetDetailsPage.tsx; grep -n 'contains(vin, :search) OR contains(make, :search) OR contains(model, :search)' modules/cms_ui/source/handlers/main_api/index.py -->
- **Fleet Health** — `/alerts/maintenance` (Service page, Alerts / Faults / Health findings / Recommendations tabs) and `/pm-compliance` (PM compliance and plans). Faults come from ADP's `vehicle_fault_status` and `fault_fleet_summary` views in `adp_{stage}_fleet_health`, read once per hour <!-- verify: grep -n 'Schedule.cron(minute="47")' deployment/stacks/ui_stack.py --> by the Fleet Intelligence Lambda into a cache. Health findings come from the AVX findings table. The Alerts tab names each vehicle by its VIN (where known; else the vehicle id), keeps the newest row when the same vehicle has the same alert type twice; picking a fleet asks the API for that fleet's alerts only (`GET /api/v1/maintenance-alerts?fleetId=`), which refuses a fleet outside the caller's scope. The service history request on the same tab still asks for all the caller's records. <!-- verify: grep -nE 'id: "alerts"|header: "VIN"|row.createdDate > prev.createdDate|&fleetId=' modules/cms_ui/source/frontend/src/components/alerts/maintenance/ServiceDashboard.tsx; grep -n 'service-history?limit=500' modules/cms_ui/source/frontend/src/components/alerts/maintenance/ServiceDashboard.tsx; grep -n 'denied = _deny_requested_fleet_out_of_scope' modules/cms_ui/source/handlers/main_api/index.py --> Return to service after a fault grounding (`faultCodes`) is refused until every code on the grounding has a DMS repair order (Ready, Delivered or Invoiced, mapped labor op) dated on or after its last sighting, read from ADP's `vehicle_fault_status` through the hourly cache. The maker screens in the Connected Services portal (Fault Patterns `/diagnostics/fault-patterns`, Quality Signals `/diagnostics/quality-signals`, Digital Thread `/diagnostics/digital-thread`, Campaigns `/software/campaigns`, Diagnosis Workbench `/software/workbench`) are open to `connected-services`, `product-engineer` and `platform-admin`; only `product-engineer` can start an investigation, accept or decline one, or issue a campaign. AVX spec `2026-10-05-fi-fleet-health-stage-d`; routes in [`services/fleet_intelligence/README.md`](./services/fleet_intelligence/README.md#fleet-health-pm-plans-and-fault-groundings-avx-spec-2026-10-05-fi-fleet-health-stage-d), deployment in [docs/DEPLOYMENT.md § Fleet Intelligence fleet health](./docs/DEPLOYMENT.md#fleet-intelligence-fleet-health-avx-spec-2026-10-05-fi-fleet-health-stage-d).

**Population data:** the `population` object in `GET /api/v1/fleet-intelligence/lifecycle` is built field by field from the rollup the `refresh-adp-rollup` EventBridge task writes; see [`services/fleet_intelligence/README.md`](./services/fleet_intelligence/README.md#population-block-the-adp-rollup-next-to-the-fleet) for the shape and the `populationUnavailable` reasons.

For architecture, Athena SQL contracts, environment variables, and testing patterns, see [`services/fleet_intelligence/README.md`](./services/fleet_intelligence/README.md).

### Cost (Pricing Model)

_We recommend creating a [Budget](https://docs.aws.amazon.com/cost-management/latest/userguide/budgets-managing-costs.html) through [AWS Cost Explorer](https://aws.amazon.com/aws-cost-management/aws-cost-explorer/) to help manage costs. Prices are subject to change. For full details, refer to the pricing webpage for each AWS service used in this Guidance._

### Sample Cost Table

_This cost table reflects the_ ***v0.2.x full-stack deployment*** _including OEM cloud connectors, multi-vehicle simulation, and all 11 Flink stream processing applications. Costs are shown at us-east-1 (N. Virginia) pricing as of September 2026. Regional pricing varies — multiply by ~1.25× for sa-east-1 (São Paulo). Re-verify against current_ [_AWS pricing pages_](https://aws.amazon.com/pricing/) _before committing. **Amazon Bedrock is no longer a CMS cost line** — the VFO Bedrock Agents stack was retired 2026-09-06 (spec `2026-09-05-cms-vfo-teardown`); the fleet-view surface is now served deterministically by `services/fleet_intelligence/`._

| AWS Service | Dimensions (v0.2.x) | Baseline (1K veh) | At Scale (5K veh) |
| ----------- | ------------------- | :---------------: | :---------------: |
| Amazon MSK | 3× kafka.m5.large, 100 GB storage ea | $490 | $490 |
| Managed Apache Flink | 11 apps, 24 KPU total (13 running + 11 orchestration; trip-processor at parallelism 3, all others parallelism 1) running 24/7 + storage <!-- verify: grep -c 'kinesisanalytics.CfnApplication(' deployment/stacks/flink_stack.py deployment/stacks/fwe_telemetry_stack.py; deployment/scripts/tests/test_flink_app_count_rollup.py re-derives apps + KPU from those two source files --> | $1,706 | $1,706 |
| Amazon DynamoDB | On-demand (scales with fleet) | $150 | $750 |
| ElastiCache for Redis | cache.t3.medium (→ r6g.large at scale) | $50 | $150 |
| AWS IoT Core | MQTT messages + connectivity + rules | $120 | $550 |
| Amazon Location Service | Map tiles + geocoding | $15 | $35 |
| Amazon API Gateway | REST API calls | $4 | $10 |
| Amazon Cognito | Fleet operator users | $0 | $0 |
| Amazon CloudFront + S3 | UI hosting, data transfer | $15 | $15 |
| AWS Lambda | Serverless compute | $25 | $40 |
| Amazon VPC | NAT Gateway + data transfer | $55 | $100 |
| Amazon ECS Fargate | OEM1 connector + WS fanout (2 always-on tasks) + ephemeral simulation workers via `ecs:RunTask` | $130 | $170 |
| AWS Secrets Manager | One secret per simulated vehicle's IoT certificate and key ($0.40 per secret-month; 41 simulated vehicles, 18 of them minted for the live tier). Real vehicles keep their key on the device, so this does not grow with the fleet | $16 | $16 |<!-- verify: aws secretsmanager list-secrets --region us-west-2 --filters Key=name,Values=cms/staging/vehicle-cert/ --output json | jq '.SecretList | length'; live tier: the same with jq '[.SecretList[] | select(any(.Tags[]?; .Key=="cms:tier" and .Value=="live"))] | length' -->
| **Total** | | **~$2,776** | **~$4,032** |<!-- verify: sum the rows above; row values changed 2026-09-06 when Amazon Bedrock line ($50/$150) was removed after the VFO teardown (spec 2026-09-05-cms-vfo-teardown), 2026-10-05 when the Secrets Manager line ($9/$9) was added (spec 2026-10-03-cms-iot-key-delivery), and 2026-10-22 when the live tier's certificates took it to $16 (ADP spec 2026-10-04-cms-adp-convergence-stage2). -->
| FWE sample lake (optional, `DEPLOY_FWE_LAKE=true` and `DEPLOY_FWE_LAKE_WRITER=true`; not in the total) | Writer app at 1 KPU + 1 orchestration KPU running 24/7 plus running storage; S3, Glue optimizers, Athena and the daily retention job are small and grow with retained samples | +$165 | +$165 |<!-- verify: grep -n 'Writer, 1 KPU' .kiro/specs/2026-12-01-fwe-every-sample-stored/spec.md (spec § G, us-west-2 list prices) -->


### Cost Scaling Guidance

- **Fixed costs (~$2,200/mo)**: MSK brokers, Flink KPUs, and always-on Fargate tasks run continuously regardless of fleet size. These represent ~75% of cost at small scale.
- **Not itemised above — simulation observability, ~$3/mo**: 6 custom `CMS/FweHost` metrics, 5 CloudWatch alarms, one customer-managed KMS key for the alarms topic, and the daily `cms-{stage}-fwe-host-refresh` Lambda (about 30 invocations a month). Too small to move the rounded total or justify its own row, recorded so the next person re-deriving this table knows it is absent by choice rather than by omission. <!-- verify: grep -c 'cloudwatch.Alarm(' deployment/stacks/simulation_stack.py and grep -n 'MetricName' deployment/stacks/simulation_stack.py -->
- **Not itemised above — the stage 2 history feeds**: the live tier's own run rate (the FWE hosts, its certificates, DynamoDB, IoT; no Fargate since all 18 cars run FleetWise) is measured by `deployment/scripts/live_tier_cost_meter.py` and stated in [§ CMS → ADP history](#cms--adp-history-stage-2) (its 18 certificates are also in the Secrets Manager row above); the daily top-up is estimated under $5 a month (ADP spec `2026-10-04-cms-adp-convergence-stage2` § D14). Both are demo stand-ins for a fleet's real feeds, so a customer deployment carries neither; the Secrets Manager row counts this staging demo's simulated vehicles, the live tier's included. <!-- verify: grep -n 'Daily top-up (U1(a))' .kiro/specs/2026-10-04-cms-adp-convergence-stage2/spec.md (ADP repo); fargate line in .kiro/specs/2026-10-22-vehicle-data-consistency/g9/cost-meter-1103-1109.log.txt -->
- **Not itemised above — the daily vehicle snapshot, about $0.70/mo** (where it is deployed, `-c vehicle_snapshot=true`): one 07:30 UTC run of `cms-<stage>-vehicle-snapshot` (66 to 72 s at 1 GB on staging, 2026-11-01 to 11-08, under $0.05 a month) rewriting one row per managed car (4,250 rows of about 2.5 KB a day on staging, about $0.25 a month in on-demand writes). Its 7 Athena queries scanned 2.6 GB on 2026-11-08, about $0.40 a month at $5 per TB. <!-- verify: deployment/.venv/bin/python .kiro/specs/2026-10-22-vehicle-data-consistency/g9/athena_snapshot_scan.py cms-staging-analytics (the snapshot's own queries by their SQL prefix, paging back 3 days; staging only); rows and size: aws dynamodb describe-table --table-name cms-staging-storage-vehicle-snapshot --region us-west-2 --query 'Table.[ItemCount,TableSizeBytes]'; run time: aws cloudwatch get-metric-statistics --namespace AWS/Lambda --metric-name Duration --dimensions Name=FunctionName,Value=cms-staging-vehicle-snapshot --statistics Maximum --period 86400 --start-time <date> --end-time <date> --region us-west-2 -->
- **Variable costs (scale linearly with fleet)**: IoT Core (~$1 per million messages at us-east-1), DynamoDB (on-demand WRU/RRU), and data transfer. (Bedrock invocation costs — formerly listed here — are zero after the 2026-09-06 VFO teardown removed the CMS-side Bedrock Agents stack.)
- **Scaling thresholds**:
  - MSK: additional brokers needed at ~5K concurrent vehicles.
  - Redis: upgrade from `cache.t3.medium` to `cache.r6g.large`.
  - Flink: may need 25+ KPU for >6K vehicles.
- **Per-vehicle cost**:
  - 1K vehicles ≈ **$2.81/veh/mo**
  - 5K vehicles ≈ **$0.83/veh/mo**
  - 10K vehicles ≈ **$0.65/veh/mo** (economies of scale on fixed infra)
- **Regional multiplier**: `sa-east-1` (São Paulo) is ~25% more expensive than `us-east-1` for most services. Multiply the baseline by 1.25× for LatAm deployments.

<!--
COST TABLE MAINTENANCE — READ BEFORE EDITING

Two figures in this section are derived from `deployment/stacks/flink_stack.py`
and drift silently as Flink apps are added/removed or `parallelism=` overrides
change. Re-verify both from source before editing the table or the disclaimer:

  1. Flink app count (currently 11: 10 in flink_stack.py plus the FleetWise
     campaign-sync processor in fwe_telemetry_stack.py). Verify with:
       grep -c 'kinesisanalytics\.CfnApplication(' deployment/stacks/flink_stack.py deployment/stacks/fwe_telemetry_stack.py
     The optional FWE sample lake writer is defined in deployment/stacks/fwe_lake_writer.py
     and costed on its own line ("FWE sample lake"), not in the Flink row.

  2. KPU sum (currently 24 KPU total) <!-- verify: grep -n 'parallelism=' deployment/stacks/flink_stack.py -->. Compute as:
       (sum of `parallelism` values across all apps) + (1 orchestration KPU per app)
     Non-default `parallelism=` values:
       - trip-processor: parallelism=3 (spec `2026-06-17-oem1-event-driven-pipeline-scale`)
       - all other 10 apps: parallelism=1 (default in `create_flink_app_config`)
     Grep every explicit override with:
       grep -n 'parallelism=' deployment/stacks/flink_stack.py

If either number changes, update BOTH the Flink Dimensions cell AND the
"all 11 Flink stream processing applications" phrase in the two prose blocks
above in the same edit. Prior drift context: issues/2026-09-01-readme-cost-table-v0.2.x/.
-->


## Prerequisites

### Operating System

These deployment instructions are optimized to best work on **Amazon Linux 2023 AMI** or recent macOS. Deployment on another OS may require additional steps.

**Required packages:**
- Node.js 18.x or later (Node.js 20+ recommended for Vite 5)
- Python 3.9 or later
- Java 11 (for the Flink stream processor JAR build) — `OpenJDK 11` or Amazon Corretto 11
- Maven 3.6+ (for Flink build)
- AWS CLI v2
- AWS CDK v2.100.0 or later
- Yarn 4 — managed automatically by Corepack (see step below)
- Docker (optional; required only for custom simulation image builds via `SIM_IMAGE_MODE=asset` or `make publish-public-ecr`)

**Installation commands for Amazon Linux 2023:**
```bash
# Install Node.js
sudo dnf install -y nodejs npm

# Install Python and pip
sudo dnf install -y python3 python3-pip

# Install Java 11 (for Flink build)
sudo dnf install -y java-11-amazon-corretto-devel maven

# Install AWS CLI v2
curl "https://awscli.amazonaws.com/awscli-exe-linux-x86_64.zip" -o "awscliv2.zip"
unzip awscliv2.zip
sudo ./aws/install

# Install AWS CDK
npm install -g aws-cdk

# Enable Corepack (manages the project's pinned Yarn 4)
corepack enable
corepack prepare yarn@4.6.0 --activate
```

For macOS:
```bash
brew install node python@3.11 openjdk@11 maven awscli
npm install -g aws-cdk
corepack enable && corepack prepare yarn@4.6.0 --activate
```

### Third-party tools
- **Git** - For cloning the repository
- **Make** - For running deployment scripts (optional)

### AWS account requirements
- **AWS Account** with appropriate permissions for creating IAM roles, VPCs, and AWS services
- **AWS CLI configured** with credentials that have administrative permissions
- **Sufficient service quotas** for the services used (see Service limits section)

### AWS CDK

This Guidance uses AWS CDK. If you are using AWS CDK for the first time, please perform the following bootstrapping:

```bash
cdk bootstrap aws://ACCOUNT-NUMBER/REGION
```

Replace `ACCOUNT-NUMBER` with your AWS account ID and `REGION` with your preferred deployment region.

### Service limits

This Guidance may require increases to the following service limits:
- **Amazon MSK**: Default limit of 3 clusters per region
- **Amazon Kinesis Data Analytics**: Default limit of 8 applications per region — request increase to ≥11 via the Service Quotas console before deploy (this Guidance deploys 11 Flink applications: 10 in `cms-{stage}-flink`, including the critical-event engine, and the FleetWise stack's campaign-sync processor), or ≥12 with the optional FWE sample lake writer <!-- verify: cat deployment/stacks/*.py | grep -c 'kinesisanalytics\.CfnApplication('   # 12 = 11 + the lake writer -->
- **AWS IoT Core**: Default limit of 500,000 things per region

To request limit increases, visit the [AWS Service Quotas console](https://console.aws.amazon.com/servicequotas/).

### Supported Regions

This Guidance supports deployment in the following AWS Regions:
- US East (N. Virginia) - us-east-1
- US West (Oregon) - us-west-2
- Europe (Ireland) - eu-west-1
- Asia Pacific (Tokyo) - ap-northeast-1

Cross-region namespace discipline (region-suffix on all globally-scoped S3 bucket names, CloudFront aliases, and IAM role names) has been validated across all 34 commercial AWS regions. Tokyo (`ap-northeast-1`) serves as the reference validated secondary region — it has been exercised end-to-end with the clean-deploy test harness. Other commercial regions follow the same naming patterns and are deployable with standard CDK bootstrapping. See [`docs/DEPLOYMENT.md`](./docs/DEPLOYMENT.md) for the cross-region deployment runbook.

## Deployment Steps

> **Modern deployment:** Use `make -C deployment staging-deploy` or `make -C deployment prod-deploy` for environment-aware deployments with built-in safety checks. The legacy phased deploy targets (`phase1`, `phase2`, etc.) remain available for advanced use cases and direct control.

### Build Prerequisites (Read First)

Before any deploy command, two build artifacts must exist:

1. **Flink JAR** — universal stream processor. Build with:
   ```bash
   cd modules/flink
   JAVA_HOME=/path/to/jdk-11 ./build.sh
   ```
   Produces `modules/flink/target/cms-telemetry-processor-1.0.0.jar` (~35 MB).
   Requires Java 11 + Maven.

2. **UI build** — React + Vite frontend. The Makefile target `build-ui` handles this:
   ```bash
   cd deployment
   make build-ui DEPLOYMENT_STAGE=staging
   ```
   Produces `modules/cms_ui/source/frontend/build/`. Requires Node.js 18+ and Yarn 4.

   **Yarn 4 setup** (Corepack, no manual install): the project pins Yarn 4.6.0
   via `.yarnrc.yml`. Enable Corepack once on your machine:
   ```bash
   corepack enable
   corepack prepare yarn@4.6.0 --activate
   ```

3. **Optional environment variable** — `CMS_DEMO_DEFAULT_PASSWORD`:
   ```bash
   export CMS_DEMO_DEFAULT_PASSWORD='<a-strong-password>'
   ```
   Deploys don't need it: the stack generates the demo password in AWS Secrets Manager
   (`cms-<stage>-demo-user-password`). Set it only to enable the one-click demo-login buttons on a
   staging deploy.

The phased deploy targets (`make phase4`) and the `make deploy-all` target both call into Flink build / UI build automatically. The build prerequisites above are most important when running individual `cdk deploy <stack>` commands directly.

## Security defaults

The CMS template ships with secure-by-default Cognito + API Gateway
configuration:

- **Cognito self-signup**: disabled. Users are admin-created via
  `seed_driver_users.py` or the AdminCreateUser API. Demo deployments
  that need open self-signup opt in via
  `cdk synth --context cms.allow_self_signup=true`.
- **Identity Pool guest credentials**: disabled. Anonymous callers do
  not receive AWS IAM credentials. Demo deployments needing anonymous
  map UI opt in via `cdk synth --context cms.allow_unauth_map_auth=true`.
- **API Gateway authorization**: every `/api/*` route across all
  stacks (UI, simulation, commands, predictive-agent, data-processing)
  requires a valid Cognito User Pool JWT. CORS preflight (OPTIONS)
  remains unauthenticated per the browser CORS protocol.
- **WebSocket API authorization**: the WebSocket API `$connect` requires a
  Cognito JWT passed as `?token=<jwt>` on the upgrade URL (validated by a
  Lambda authorizer against the User Pool JWKS). Anonymous upgrades get
  HTTP 401. Demo deployments may opt in to anonymous WebSocket via
  `cdk synth --context cms.allow_unauth_websocket=true`.

See `docs/DEPLOYMENT.md` § 'Security context flags' for details on
opting in and verifying enforcement.

### Account provisioning

CMS includes integrated account provisioning for Amazon internal users and optional external self-service registration. The internal provisioning (Federate auto-provisioning, Phase A) is opt-in and ships with zero-touch group assignment for authorized Amazon employees. External self-signup (Phase B) is gated on security preconditions.

For setup, enablement, and prerequisites:
- **Phase A (internal Federate auto-provisioning)**: See `docs/DEPLOYMENT.md` § "Account provisioning" § "Phase A: Federate auto-provisioning"
- **Phase B (external self-signup, not yet available)**: See `docs/DEPLOYMENT.md` § "Account provisioning" § "Phase B: External self-signup"
- **Custom attributes and audit**: See `docs/DEPLOYMENT.md` § "Account provisioning" § "Audit: custom:provisionedVia attribute"

### Option 1: Interactive Deployment with Makefile (Recommended)

The interactive deployment guides you through profile selection, environment configuration, and phased deployment.

1. Clone the repository:
   ```bash
   git clone https://github.com/aws-solutions-library-samples/guidance-for-connected-mobility-on-aws.git
   cd guidance-for-connected-mobility-on-aws/deployment
   ```

2. Install dependencies (creates a Python venv + installs CDK + dependencies):
   ```bash
   make install
   ```

3. Optional: set `CMS_DEMO_DEFAULT_PASSWORD` to enable the staging demo-login buttons (see Build
   Prerequisites):
   ```bash
   export CMS_DEMO_DEFAULT_PASSWORD='<a-strong-password>'
   ```

4. Bootstrap CDK (one time per AWS account / region):
   ```bash
   make bootstrap AWS_REGION=us-west-2  # or your target region
   ```

5. Start interactive deployment:
   ```bash
   make deploy
   ```

6. Follow the prompts to:
   - Select your AWS profile
   - Choose deployment stage (`staging` or `prod`)
   - Select deployment phase or deploy all phases

Note: We recommend deploying one phase at a time to ensure no issues in the deployment.

7. When the deployment is complete, all necessary data will be available on the screen, URL, username/password.

![Architecture Diagram](/documentation/deployment_options1.png)

### Option 2: Automated Deployment with Makefile

The Makefile automates environment setup, dependency installation, and phased deployment.

1. Clone the repository:
   ```bash
   git clone https://github.com/aws-solutions-library-samples/guidance-for-connected-mobility-on-aws.git
   cd guidance-for-connected-mobility-on-aws/deployment
   ```

2. Install dependencies + bootstrap CDK:
   ```bash
   make install
   make bootstrap AWS_REGION=us-west-2  # one-time per account/region
   ```

3. View available deployment options:
   ```bash
   make help
   ```

4. Deploy everything (recommended single-command path):
   ```bash
   make deploy-all DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2
   ```

   `deploy-all` runs the following phase groups in order:
   - **phase-foundation** — msk, storage, iot, ui, campaign-status, data-processing, ui-analytics, telemetry-integration
   - **phase-streaming** — flink + fleetwise (order matters)
   - **phase-seeds** — signal/event catalog + fleet enrollment + fleetwise decoder
   - **phase-services** — simulation, commands, ws-fanout
   - Plus eval-user setup + runtime-config regeneration + demo-persona seeding

   Or deploy individual phases:
   ```bash
   make data-processing  # Signal catalog + transform manifests
   make phase1           # IoT, Storage, UI, Lambda, Cognito, S3
   make phase3           # VPC + MSK + Redis (deploys before phase1 in phase-foundation)
   make phase3b          # Telemetry integration (IoT → MSK rule + VPC destination)
   make phase4           # Flink stream processing (builds Flink JAR + deploys flink stack)
   make phase5           # Flink JAR rotation only (property maps now sourced from CDK)
   make deploy-flink-fast # ⚡ Fast Flink redeploy (~5 min vs ~45 min, skips snapshot restore)
   make deploy-fleetwise # FleetWise integration (FWE rules + VPC endpoints)
   make deploy-campaign-status # Per-car campaign status table (before data-processing and fleetwise)
   make deploy-simulation # Simulation service (Docker)
   make deploy-commands  # Remote commands (Lambda + API GW + IoT Rule)
   make deploy-ws-fanout # WebSocket fanout (Docker, Kafka → WS bridge)
   ```

5. **Seed demo data with one command:**
   ```bash
   make bootstrap-demo AWS_PROFILE=default AWS_REGION=us-west-2 DEPLOYMENT_STAGE=staging
   ```
   This runs preflight checks, seeds all catalogs, generates 2 years of
   realistic fleet telemetry, and verifies the result. ETA 60-90 min with
   real Location Services routes, 5-10 min with synthetic routes
   (`USE_LOCATION_SERVICES=false`). See
   [docs/DEPLOYMENT.md § Demo fleet seeding](./docs/DEPLOYMENT.md#demo-fleet-seeding-generic-vs-customer-tenant) for details
   and tuning options.

7. Capture the CloudFront distribution URL:
   ```bash
   aws cloudformation describe-stacks --stack-name cms-staging-ui --query 'Stacks[0].Outputs[?OutputKey==`CloudFrontURL`].OutputValue' --output text --region us-west-2
   ```

### Option 3: Clean-deploy validation (advanced, secondary region)

To validate the entire pipeline end-to-end on a fresh region (e.g. ap-northeast-1 / Tokyo) — useful for confirming a release works on a clean account or for cross-region disaster-recovery rehearsal — use the clean-deploy harness:

```bash
cd deployment
make clean-deploy-test REGION=ap-northeast-1
```

The harness orchestrates: preflight → bootstrap → all phases → e2e tests → audit, and writes per-run logs to `~/.cms/clean-deploy/<run-id>/`. Default region is `ap-northeast-1`; override with `--region` or the `REGION` env var. ETA ~45-60 min for a full clean run.

### Option 4: Manual per-stack deployment (advanced)

For per-stack control — deploying individual stacks, redeploying after a targeted change, or integrating CMS into a larger CDK app — see the per-stack `make` targets listed in Option 2 step 4 (`make data-processing`, `make phase1`, `make phase4`, `make deploy-fleetwise`, `make deploy-simulation`, `make deploy-commands`, `make deploy-ws-fanout`). The full per-stack deploy chain, ordering constraints, and operator runbook are in [`docs/DEPLOYMENT.md`](./docs/DEPLOYMENT.md). Most users should use Option 2 instead.

## Deployment Validation

1. **Verify CloudFormation stacks**: Open the AWS CloudFormation console and verify that all stacks with names starting with `cms-{deployment-stage}` show `CREATE_COMPLETE` status.

2. **Check DynamoDB tables**: In the DynamoDB console, verify that the following tables are created:
   - `cms-{deployment-stage}-storage-vehicles`
   - `cms-{deployment-stage}-storage-drivers`
   - `cms-{deployment-stage}-storage-trips`
   - `cms-{deployment-stage}-storage-safety-events`
   - `cms-{deployment-stage}-storage-maintenance-alerts`

3. **Validate ElastiCache for Redis**: Verify the Redis cluster is running:
   ```bash
   aws elasticache describe-cache-clusters --cache-cluster-id cms-staging-redis --show-cache-node-info
   ```

4. **Verify Amazon Location Service resources**: Check that map and place index are created:
   ```bash
   aws location list-maps
   aws location list-place-indexes
   ```

5. **Validate MSK cluster**: Run the following command to check MSK cluster status:
   ```bash
   aws kafka describe-cluster --cluster-arn $(aws kafka list-clusters --query 'ClusterInfoList[0].ClusterArn' --output text)
   ```

6. **Test API Gateway**: Verify the API is accessible:
   ```bash
   curl -X GET $(aws cloudformation describe-stacks --stack-name cms-staging-ui --query 'Stacks[0].Outputs[?OutputKey==`ApiEndpoint`].OutputValue' --output text)/api/v1/health
   ```

## Running the Guidance

### Accessing the Web Application

1. **Get the CloudFront URL** from the deployment output or run:
   ```bash
   aws cloudformation describe-stacks --stack-name cms-staging-ui --query 'Stacks[0].Outputs[?OutputKey==`CloudFrontURL`].OutputValue' --output text
   ```

2. **Open the URL** in your web browser to access the Connected Mobility dashboard.

3. **Default login credentials**:
   - Username: `FleetManager@example.com`
   - Password: generated at deploy time and stored in AWS Secrets Manager (`cms-<stage>-demo-user-password`). Retrieve it on any machine after deployment:
     ```bash
     aws secretsmanager get-secret-value --secret-id cms-staging-demo-user-password \
       --query SecretString --output text --region us-west-2
     ```
   - For password rotation procedures, see `docs/DEPLOYMENT.md` § Demo credential rotation.

4. **Connected Services portal** (its own CloudFront distribution):
   - URL: the `DistributionDomainName` output of the `cms-<stage>-connected-services-ui` stack.
     The `CallbackOrigin` output shows the origin it signs in from, including a custom domain if you configured one.
     ```bash
     aws cloudformation describe-stacks --stack-name cms-staging-connected-services-ui \
       --query 'Stacks[0].Outputs[?OutputKey==`DistributionDomainName`].OutputValue' --output text --region us-west-2
     ```
   - Sign-in uses the same Cognito user pool as the CMS console. The portal admits only users in the
     `connected-services` group; anyone else sees an Unauthorized page. To grant access:
     `aws cognito-idp admin-add-user-to-group --user-pool-id <pool-id> --username <email> --group-name connected-services`.
   - Subscribers are separate accounts. An operator creates them through the portal's subscriber
     administration (`POST /admin/subscribers`), which puts them in the `subscriber` group that the
     subscription API routes require. `scripts/provision-cms-subscriber.py` does this for CMS's own
     telemetry subscription.

![img](/documentation/login1.png)

### Container image customization

By default, `make deploy-simulation` pulls pre-built simulation images from public ECR (`public.ecr.aws/o0q5e8r2/cms-sim-service:<version>` and `cms-fwe-agent:<version>`). This requires **no local container builder** and works across all regions.

To use custom simulation images (your own registry or private builds):

```bash
# Override the default public-registry image with your custom image
PUBLIC_ECR_REGISTRY=<your-registry> PUBLIC_ECR_TAG=<your-tag> \
  make -C deployment deploy-simulation DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2
```

For **active development** (editing `services/simulation/Dockerfile` or `Dockerfile.fwe`), use local container builds:

```bash
# Requires a local container builder (docker, finch, or podman)
SIM_IMAGE_MODE=asset CDK_DOCKER=finch make -C deployment deploy-simulation \
  DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2
```

See `docs/DEPLOYMENT.md` for additional customization patterns and the container builder setup guide.

### Running the Fleet Simulator

The solution includes two simulator deployment modes:

#### Cloud Simulator (Recommended)

The cloud simulator runs on ECS Fargate/EC2 and is managed entirely through the UI. No local setup required.

1. **Deploy the simulation stack** (included in `make deploy` or manually):
   ```bash
   cd deployment
   DEPLOYMENT_STAGE=prod DEPLOY_SIMULATION=true cdk deploy cms-prod-simulation --require-approval never
   ```

2. **Start simulations from the UI**:
   - Navigate to the **Fleet Simulation** panel to start multi-vehicle simulations
   - Or use the **Trip Simulator** on a vehicle's detail page for single-vehicle trips
   - In MQTT Direct mode, the simulator runs as a Fargate task publishing JSON telemetry
   - In FWE mode, a persistent ECS task per vehicle runs the FWE agent with a `vehicle-ecu` sidecar managing command subscriptions and presence state. Per-trip simulator tasks signal the vehicle-ecu and write to isolated virtual CAN buses per vehicle.

3. **Monitor in real-time**: The simulation panel shows merged `[SIM]` and `[FWE]` logs. The vehicle detail page has separate Sim Logs and FWE Logs tabs.

**FleetWise campaign required for vehicle-telemetry vehicles.** Per spec `2026-09-01-cms-campaign-follows-enrollment`, a vehicle-telemetry vehicle without a `RUNNING` FleetWise campaign is refused by `POST /api/simulation/start` with an actionable 400 explaining the recovery paths. To avoid this at enrollment time, `POST /api/v1/vehicles` accepts an optional `campaignTemplateRef` field on the request body (surfaced in the Create Vehicle wizard as a "FleetWise campaign" dropdown) — supplying it inline-provisions the per-vehicle campaign row in the same 201 response. For retroactive attachment to legacy vehicles, use the operator override `deployment/scripts/deploy_vehicle_campaign.py`. Cloud-telemetry vehicles do not use FleetWise campaigns and skip the gate entirely.

#### Local Simulator

The local simulator runs on your development machine using Docker for the FWE agent and a Python process for telemetry generation. Useful for development and debugging.

1. **Start the simulator service**:
   ```bash
   cd services/simulation
   ./manage_simulation.sh start
   ```

2. **Access the local API** at `http://localhost:5001` — the UI auto-detects local vs cloud mode.

3. **For FWE mode locally**, Docker is required. The simulator uses the legacy FWE image (`public.ecr.aws/aws-iot-fleetwise-edge/aws-iot-fleetwise-edge:v1.3.2`, local mode only; the deployed agent is v1.3.5) and creates virtual CAN interfaces on the host.

4. **Create a vehicle and run the simulator** from the UI to generate data.

### Expected Output

- **Fleet Dashboard**: Real-time metrics showing active vehicles, total trips, and safety events
- **Vehicle Management**: List of registered vehicles with status and location information
- **Driver Management**: Driver profiles with trip history and safety scores
- **Trips**: each vehicle's Trips & Safety tab lists its trips, and each trip has its own detail page
- **Safety Events**: Real-time safety alerts and incident tracking

### Vehicle Identity and Entitlement

The vehicle record carries three producer/identity fields working together to control visibility, routing, and subscription eligibility:

| Field | Values | Purpose | Authority | Writable |
|-------|--------|---------|-----------|----------|
| **`producer`** | `meridian`, `oem1`, `cms-native` | Producer identity (who built the vehicle); controls CS visibility filter | Producer | At creation only |
| **`dataSource`** | `vehicle-telemetry`, `cloud-telemetry` | **Delivery mode** (how telemetry arrives), not producer identity | Consumer (CMS) | Per subscriber |
| **`sold_to`** (NEW) | DMS customer id (e.g., `CUST-0040014E`) | Entitlement anchor — who may subscribe to this VIN | DMS | Never (read-only) |

**Important Distinction**: `dataSource` is how CMS obtains data (delivery fact owned by the consumer); `producer` is who built the vehicle (producer fact). CS filters its inventory on **`producer`**, never on `dataSource`. This prevents a consumer's delivery choice from punching holes in the producer's registry.

**Subscription Eligibility**: Determined by `sold_to` matching the caller's `custom:customerIds` claim. An operator cannot self-grant by editing its fleet — entitlement reads only immutable, token-based identity.

#### Vehicle Data Sources (CMS → CS visibility)

CMS supports vehicles from several producer/data-path combinations. The four
categories present on staging as of 2026-09-28: <!-- verify: aws dynamodb scan --table-name cms-staging-storage-vehicles --region us-west-2 --projection-expression '#p,#d' --expression-attribute-names '{"#p":"producer","#d":"dataSource"}' --output json | python3 -c "import json,sys,collections; d=json.load(sys.stdin); c=collections.Counter(); [c.update([(i.get('producer',{}).get('S','<absent>'), i.get('dataSource',{}).get('S','<absent>'))]) for i in d['Items']]; [print(k,v) for k,v in sorted(c.items())]" -->

1. **Meridian** (`producer: meridian`)
   - `dataSource: vehicle-telemetry` (FWE-instrumented, onboard signal collection)
   - `dataSource: cloud-telemetry` (cloud-only models like MERIDIAN-MISTRAL)
   - **Visible in CS portal** via `producer == meridian` filter

2. **OEM1** (`producer: oem1`) — Ford vehicles via external OEM cloud-to-cloud feed
   - All `dataSource: cloud-telemetry`
   - Enrollment, status sync, and real-time dashboards managed by admin Lambdas
   - **Not visible in CS portal** (OEM1-operated fleet, different entitlement model)

3. **Tesla** (`producer: tesla`) — reference cloud-telemetry integration
   - All `dataSource: cloud-telemetry`
   - **Not visible in CS portal** (different-tenant demo)

4. **Legacy demo rows** — a small number of seeded rows carry no `producer`
   attribute (`MRDCW01H8PC00V7RD` and `MRDN0000002000013`, both Meridian and
   `dataSource: vehicle-telemetry`). These predate the `producer` column and
   are kept for continuity with older seed scripts; they are effectively
   CMS-native and are not surfaced in CS. Backlog row `MRDCW01H8PC00V7RD identity scrub`
   tracks their eventual normalisation.

**UI Rendering**: The vehicle list in CMS displays a **Source** column distinguishing OEM1 (amber badge) from CMS-native (blue badge). OEM1 vehicles show enrollment status, built-in diagnostics, trip history, and signal-coverage tabs; CMS-native vehicles show FleetWise logs, DTC codes, simulation controls, and remote commands. The remote-commands palette carries four operator commands (lock/unlock, remote start, find my vehicle, pre-condition cabin) and renders only for the platform-admin and fleet-operator personas — see [Fleet-Operator Remote Commands](#fleet-operator-remote-commands). For enrollment workflows, see [Enrolling OEM1 Vehicles](./docs/architecture/oem1-add-vehicle.md) and the [OEM1 troubleshooting guide](./docs/runbooks/oem1-add-vehicle.md).

**CS Simulation Routing** (NEW): When an operator triggers simulation from the CS portal, the transport (MQTT/onboard vs. HTTP/cloud) is **derived** from the vehicle's `dataSource`, never chosen as a parameter. This ensures the simulation path matches reality and the vehicle record stays consistent with the data flowing through it.

## Next Steps

### Customization Options

1. **Add Custom Telemetry Fields**: Modify the Flink processors in `modules/flink/` to process additional vehicle data points.

2. **Integrate External APIs**: Extend the Lambda functions to integrate with third-party fleet management or mapping services.

3. **Custom Safety Rules**: Implement custom safety event detection logic in the Flink applications.

4. **Multi-Region Deployment**: Deploy the solution across multiple AWS regions for global fleet management.

5. **Advanced Analytics**: Integrate with Amazon SageMaker for predictive maintenance and driver behavior analysis.

### Production Considerations

- **Security**: Implement proper IAM roles and policies for production use
- **Monitoring**: Set up CloudWatch alarms and dashboards for operational monitoring
- **Backup**: Configure automated backups for DynamoDB tables
- **Scaling**: Adjust MSK cluster size and Flink parallelism based on fleet size

## Cleanup

**Warning**: This will permanently delete all resources and data created by this Guidance.

1. **Tear down all stacks** using the Makefile wrapper (recommended):
   ```bash
   cd deployment
   make tear-down-staging   # for staging  (DEPLOYMENT_STAGE=staging, us-west-2)
   # or
   make tear-down-prod      # ARCHIVED — no prod target exists; see note below
   ```

   > **`make tear-down-prod` has nothing to tear down.** CMS became a single
   > environment on 2026-09-04; the `us-east-1` prod deployment was removed by spec
   > `.kiro/specs/2026-09-04-cms-prod-teardown/`. The target is retained only for
   > operators re-creating a prod environment from scratch.
   The tear-down target destroys stacks in reverse-dependency order and waits for each deletion to complete before proceeding. See [`docs/DEPLOYMENT.md` § Tear-down](docs/DEPLOYMENT.md#tear-down) for the full runbook, including the manual cleanup steps required for resources protected by the Bucket RETAIN aspect (S3 buckets with explicit names are retained by design and must be emptied and deleted manually).

2. **Manually clean up retained resources** after stack deletion:
   - **S3 buckets**: globally-named buckets (e.g., `cms-{stage}-storage-*`, `cms-{stage}-ui-*`) are retained by the Bucket RETAIN aspect. Empty each bucket, then delete it from the S3 console or via `aws s3 rb s3://<bucket-name> --force`.
   - **CloudWatch log groups**: log groups are not deleted by CDK by default. Remove with: `aws logs describe-log-groups --log-group-name-prefix "/aws/lambda/cms-{stage}" --query 'logGroups[].logGroupName' --output text | xargs -I {} aws logs delete-log-group --log-group-name {}`
   - **ECS clusters**: simulation, ws-fanout, commands, and OEM1 connector clusters may need manual deletion if ECS task termination does not complete automatically.
   - **Bedrock agents**: (Retired 2026-09-06) The VFO Bedrock Agents stack was removed per spec `2026-09-05-cms-vfo-teardown`. No CMS-side Bedrock resources remain to delete. Sibling accelerator CVX still uses Bedrock AgentCore Runtime; if you deployed a CVX runtime alongside CMS, it is CVX-side and should be torn down per that accelerator's runbook, not this one.

## FAQ, known issues, additional considerations, and limitations

### Known Issues

1. **~~The FWE simulation host runs out of kernel memory within days~~ — fixed in v0.4.1.** A running fwe-agent leaked one bound ISO-TP socket per UDS request that no ECU answered, at roughly 256 KB of unreclaimable kernel memory each, filling the host in about 2.5 days while ECS still reported it healthy. Fixed by Patch 4 in `services/simulation/Dockerfile.fwe` and **carried by the published `cms-fwe-agent:v0.4.1` image**, so the default `SIM_IMAGE_MODE=published` path gets the fix with no local builder. Verified on staging 2026-09-28: socket connect and disconnect counts balance exactly and the `can_isotp` refcount stays at 0. Two controls also ship — `cms-{stage}-fwe-host-refresh` replaces the host daily and restarts the agents it was running, and `cms-{stage}-fwe-host-memory-low` alarms on the new `CMS/FweHost` host metrics. See `docs/DEPLOYMENT.md` § *FWE host refresh, host metrics, and the ISO-TP socket leak*. Issue: `issues/2026-08-04-can-rcvlist-orphaned-filter-leak/`.

2. **Store-and-forward coverage bug**: The coverage checks (`_ensure_telemetry_campaign` and `covers_vin`) count a RUNNING store-and-forward campaign row as live coverage. Store-and-forward is on since 2026-12-08, so this applies now: a vehicle whose only RUNNING collection row is store-and-forward will start trips with no live telemetry. Workaround: give every vehicle at least one RUNNING time-based, non-store-and-forward campaign targeting the car (`vehicle:<VIN>` or `all`).

3. **Store-and-forward template refusal**: The fleet page lists every template, store-and-forward ones included. main_api refuses a store-and-forward template on fleet assign and on a RUNNING `/api/v1/fleet-campaigns/status` (400, "store-and-forward campaigns are assigned through /api/v1/campaigns/assign, which checks each car's stored-data cap"), whatever `features.store_and_forward` says, and the page shows no error. `/fleet-campaigns/status` sets the status of every campaign of the fleet, not only the selected one: suspending one suspends all, and if any carries partitions, resuming any is refused. Assign store-and-forward campaigns through `/api/v1/campaigns/assign`.

4. **MSK Cluster Creation Time**: MSK cluster creation can take 15-20 minutes. This is normal AWS behavior.

5. **Flink Application Startup**: Flink applications may take 5-10 minutes to start processing data after deployment.

### Additional Considerations

- **Data Retention**: DynamoDB tables use on-demand billing. Telemetry rows expire 90 days after they are written (`TELEMETRY_TTL_DAYS`, [docs/DEPLOYMENT.md § Telemetry row retention](./docs/DEPLOYMENT.md#telemetry-row-retention-ttl)); consider TTL on other high-volume tables for production. <!-- verify: grep -n "DEFAULT_TTL_DAYS = " modules/flink/src/main/java/com/cms/telemetry/sink/DynamoDBTelemetrySink.java -->
- **Security**: This Guidance creates public API endpoints for demonstration purposes. Implement proper authentication for production use.
- **Scaling**: The default configuration supports up to 1,000 vehicles. For larger fleets, adjust MSK cluster size and Flink parallelism.

### Limitations

- **Real-time Processing**: Current implementation processes data with 1-2 second latency. Sub-second processing requires additional optimization.
- **Geographic Scope**: Map services are optimized for North American and European regions.
- **Device Types**: Currently optimized for passenger vehicles. Commercial vehicle support requires additional configuration.

For any feedback, questions, or suggestions, please use the [issues tab](https://github.com/aws-solutions-library-samples/guidance-for-connected-mobility-on-aws/issues) under this repository.

## Deployment & Operations

CMS deploys to a single AWS account with two-region environment isolation:

| Environment | Region | Default behavior |
|-------------|--------|------------------|
| **staging** | us-west-2 | Auto-deployed on every push to `main` (with GitHub environment approval) |
| **prod** | *(none — archived)* | **CMS is single-environment as of 2026-09-04.** The `us-east-1` prod deployment was torn down per `.kiro/specs/2026-09-04-cms-prod-teardown/`; `staging` in `us-west-2` is the sole live environment and serves the domain configured via `UI_CUSTOM_DOMAIN` in `deployment/config/staging.env`. |
<!-- verify: aws cloudformation list-stacks --query 'StackSummaries[?starts_with(StackName,`cms-prod-`) && StackStatus!=`DELETE_COMPLETE`].StackName' --region us-east-1 --output text -->

### Quick Start (Laptop)

```bash
# Pre-flight checks (read-only, ~30s)
bash deployment/scripts/preflight-staging.sh

# Deploy to staging (~45 min, real AWS resources)
make -C deployment staging-deploy

# Tear down staging when done
make -C deployment tear-down-staging
```

**Note on deploy commands:** `make -C deployment staging-deploy` is the modern wrapper that sources environment-specific config and adds safety checks. The legacy `make deploy-all` path is preserved for direct phased deploys and remains fully functional for advanced use cases.

**Operator-triggered clean-deploy integration test:** before promoting
CMS to a new region or publishing a new release tag, run the
operator-triggered first-time-deployment harness:

```bash
make -C deployment clean-deploy-test                  # default REGION=ap-northeast-1
make -C deployment clean-deploy-test REGION=eu-west-2 # any supported region
```

The harness performs CDK bootstrap, full `deploy-all`, demo-data
seeding, 14 setup-layer assertions + 1 telemetry assertion, then
trap-driven teardown and audit. The harness automatically isolates from
your operator-persisted CDK context to prevent cross-region resource
collisions. **Not a CI gate** — fresh-region cost is operator-controlled.
See
[`docs/DEPLOYMENT.md` § Clean-deploy integration test](docs/DEPLOYMENT.md#clean-deploy-integration-test)
for the full runbook.

**Note on staging access (internal contributors):** the staging
environment sits behind an external SSO gate enforced at the
CloudFront edge, so unauthenticated visitors cannot enumerate the
staging app surface. Internal contributors authorized in the
appropriate access group reach the existing Cognito login page
exactly as before. Operator setup for the gate is documented in an
internal staging-gate runbook kept under `docs/` and excluded from
the public mirror via `.publish-exclude` (the runbook itself is
intentionally not present in the public mirror).

See [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) for the complete operations runbook including CI/CD setup, troubleshooting, baseline regeneration, and tear-down procedures.

## Notices

*Customers are responsible for making their own independent assessment of the information in this Guidance. This Guidance: (a) is for informational purposes only, (b) represents AWS current product offerings and practices, which are subject to change without notice, and (c) does not create any commitments or assurances from AWS and its affiliates, suppliers or licensors. AWS products or services are provided "as is" without warranties, representations, or conditions of any kind, whether express or implied. AWS responsibilities and liabilities to its customers are controlled by AWS agreements, and this Guidance is not part of, nor does it modify, any agreement between AWS and its customers.*

## Authors

- AWS Solutions Architecture Team
- AWS Connected Mobility Specialists
