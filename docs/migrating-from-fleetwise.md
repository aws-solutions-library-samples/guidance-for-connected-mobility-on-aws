# Migrating from AWS IoT FleetWise

AWS has announced that
[**AWS IoT FleetWise** is no longer open to new customers](https://docs.aws.amazon.com/iot-fleetwise/latest/developerguide/iotfleetwise-availability-change.html)
as of April 30, 2026, and AWS's own guidance names this repository as the path forward.
From the official [AWS IoT FleetWise availability change][availability-change] page:

> The [Guidance for Connected Mobility on AWS][guidance-page] provides guidance on how
> to develop and deploy modular services for connected mobility solutions that can be
> used to achieve equivalent capabilities as AWS IoT FleetWise.

The same statement appears on the AWS IoT FleetWise
[product page][guidance-page] and the
[Region-availability page][fleetwise-regions].

This document is a starting point for teams evaluating Guidance for Connected Mobility
on AWS (CMS) as the equivalent-capability path. It is deliberately honest about where
capabilities are native, where they are architecturally different, and where they are
missing.

## What this repository does NOT require

CMS does **not** call the AWS IoT FleetWise managed service:

- No stack imports `aws_cdk.aws_iotfleetwise`.
- No template creates `AWS::IoTFleetWise::*` resources.
- No handler or script calls `boto3.client("iotfleetwise")`.

CMS **does** use the
[AWS IoT FleetWise Edge Agent](https://github.com/aws/aws-iot-fleetwise-edge)
(FWE) — the **open-source reference edge agent**, built from source in
`services/simulation/Dockerfile.fwe`. The edge agent is a separate artifact from
the managed service, and its availability is unaffected by the service's status.
Throughout CMS documentation, "FleetWise Edge" or "FWE" always refers to that open-
source agent.

## Concept map

The table below maps AWS IoT FleetWise concepts to their equivalent in CMS. Two
categories are called out and *not* claimed as parity: **data destinations**
(architecturally different) and **vision system data** (not covered by CMS).

| AWS IoT FleetWise concept | Equivalent in CMS | Where it lives |
|---|---|---|
| Signal history & sample-level storage | Native. Optional and off by default (`DEPLOY_FWE_LAKE=true`); deployed and live-verified on staging (2026-12-06); a follow-up check, not a release gate, re-reads the Iceberg table optimizers' runs on 2026-12-09. Every FWE sample is stored with the time the car measured it and the time it arrived, in Iceberg tables queryable with Athena, for 730 days. Location signals go to a separate table with its own access. Store-and-forward resends can be stored twice, so readers that need exact counts deduplicate on `(vehicle_id, campaign_sync_id, collection_event_id, signal_id, sample_time)`, as ADP's hourly rollup does. Separately from the lake, current values (map, vehicle page, agents) move forward only in car time, and uploads collected more than 900 s before they arrive stay off the live path. | Stack `deployment/stacks/fwe_lake_stack.py` (`cms-{stage}-fwe-lake`); writer `modules/fwe-lake-writer/` (app `cms-{stage}-fwe-lake-writer`); Athena workgroup `cms-{stage}-fwe-lake`; settings `deployment/config/fwe_lake.yaml`; deploy steps in `docs/DEPLOYMENT.md` § FWE sample lake. |
| Signal catalog | Native. A CMS-managed signal catalog seeded from `deployment/scripts/signal_catalog_seed.json` plus the event-contract signals in `deployment/scripts/seed_signal_catalog.py`; CAN signals are defined in `services/simulation/can/cms-fleet.dbc`. | DynamoDB (`cms-{stage}-signal-catalog`); seeded via `deployment/scripts/seed_signal_catalog.py`. |
| Decoder manifest | Native. Maps CAN signal IDs to human-readable signal names; delivered to the FWE agent as protobuf, and used inside CMS by the `FWTelemetryProcessor` Flink app to decode uploaded telemetry. Manifest changes reach running agents without restart. | DynamoDB (`cms-{stage}-decoder-manifest`); seeded via `deployment/scripts/seed_decoder_and_campaign.py`. Generator: `deployment/scripts/generate_decoder_manifest.py`. |
| Model manifest | Native. Vehicle-model definitions with ECU inventory + signal counts. | DynamoDB (`cms-{stage}-model-manifest`); seeded via `deployment/scripts/seed_model_manifests.py`. |
| Campaigns (collection schemes) | Native. Condition-based campaigns (compound conditions with AND, OR, NOT, arithmetic, comparisons, window functions, math functions, `multi_rising_edge_trigger`), trigger mode rising edge or always, minimum interval, and time-based campaigns drive FWE data collection; both take sample buffer, minimum sampling interval, compression and store while offline; post-trigger duration is condition-based only. Store-and-forward partitions are accepted on this deployment (`features.store_and_forward` is `true` since 2026-12-08 <!-- verify: git grep -n "store_and_forward: true\|store_and_forward: false" -- deployment/config/fwe_agent.yaml -->). The `CampaignSyncProcessor` Flink app pushes collection schemes + decoder manifests to the agent over IoT Core MQTT on each agent checkin. Campaigns can be edited in real time and reach running agents without restart. | Campaign records: DynamoDB (`cms-{stage}-campaigns`). Runtime: `modules/flink/src/main/java/com/cms/telemetry/CampaignSyncProcessor.java`. |
| OBD-II PIDs (stage 4) | Native. Standard mode 01 signals via a simulated ECU (`0x18DAF110`, 29-bit CAN), polled every 5 seconds. Ten standardized signals collected via any campaign: engine load, coolant temperature, engine speed, vehicle speed, intake air temperature, throttle position, fuel level, control module voltage, ambient air temperature and hybrid battery remaining (`Vehicle.OBD.*`) <!-- verify: git grep -c 'Vehicle.OBD\.' -- deployment/scripts/seed_edge_interface_signals.py -->. Engine load (PID 04) is included in the catalog and manifests for real-car compatibility, though the simulator does not produce it. | Signal catalog seeded from `deployment/scripts/seed_edge_interface_signals.py` (IDs 1004–1091). Responder: `services/simulation/obd_responder.py`. |
| Include active DTCs (stage 4) | Native. OBD mode 03 codes (P-codes, engine ECU only) reported by the simulated OBD ECU and optionally stored in a sample lake table (`active_dtc_snapshots`; columns `vehicle_id`, `vin`, `snapshot_time`, `received_time`, `active_dtc_codes`, `campaign_sync_id`, `campaign_name`, `decoder_sync_id`, `writer_version`). Uploaded with samples on campaigns that set `diagnosticsMode: SEND_ACTIVE_DTCS`. When a car's codes clear, the writer adds one row with an empty `active_dtc_codes`, inferred from the next upload of the same campaign that carries no codes. Body and chassis codes stay on UDS (Service 0x19). | Signal catalog seeded from `seed_edge_interface_signals.py`. Lake table with `DEPLOY_FWE_LAKE_WRITER=true`. |
| DTC collection via signal fetch (stage 4) | Native. Time- or condition-based fetches (at most 2 per campaign) with the native `DTC_QUERY` function. Params: target ECU, UDS service and sub-function, status mask, optional DTC code, optional record number. Fetched values attached to `DTC_INFO` STRING signals collected by the same campaign. Minimum 5-second interval between fetches (configurable via `deployment/config/fwe_agent.yaml` `fetch.min_trigger_interval_ms`). | Campaign API validates `signalsToFetch` and refuses what the agent can't run. Spec `2026-12-02-fwe-edge-interfaces` § D. |
| SOME/IP collection and commands (stage 4) | Native. FWE's example SOME/IP interface with 31 signal subscriptions (IDs 1300–1330) and seven typed-value command actuators (IDs 1331–1337) via custom-decoders and CommonAPI/vsomeip. Signals pushed on change and every `cyclicUpdatePeriodMs`. Commands receive protobuf `CommandRequest` messages on MQTT with response status (SUCCEEDED, IN_PROGRESS, TIMEOUT, FAILED) and reason. Additional FIDL services require rebuilding the agent image. Device Shadow over SOME/IP not used. | Signal catalog seeded from `seed_edge_interface_signals.py`. Commands: `services/commands/someip_commands.py`. Feature flag `features.someip_collection: true` and `features.someip_commands: true` in `deployment/config/fwe_agent.yaml`. |
| On-request store-and-forward upload (stage 4) | Native. Upload conditions can be triggered by a request signal the vehicle reports (`Vehicle.Cms.StoredDataUploadRequest`, CAN frame 458, signal ID 1350). A remote command sets the signal; the agent uploads buffered data while it's true. Separate from automatic upload conditions. | Signal seeded from `seed_edge_interface_signals.py`. Upload condition evaluated on the car. |
| Fleets | Native. Fleets are a first-class domain object with per-fleet campaigns, per-fleet access control, and bulk enrollment workflows. | See `services/connectors/oem1/README.md` for bulk fleet operations and `README.md` § "OEM1 Fleet Lifecycle Management". |
| Remote commands | Native. Commands are delivered to the FWE agent as protobuf `CommandRequest` messages on IoT Core MQTT, and responses are decoded by a Command Response Handler Lambda. | `services/commands/`; IoT Core topics under `cms/commands/things/{VIN}/executions/`. |
| Vehicle "last known state" | Native. Opt-in per stage (`DEPLOY_LKS=true`, the built-in seed, `LKS_SYNC_ENABLED=true`); not in the default deployment. FWE agents publish Last Known State data on IoT Core MQTT; CMS decodes and stores state values in DynamoDB with configurable retention, publishes decoded data, and surfaces the state through the vehicle detail Remote Commands interface and the REST API. | IoT rule → Lambda ingest (`cms-{stage}-lks-ingest`); DynamoDB (`cms-{stage}-lks-vehicle-state`); republished on `cms/lks/vehicles/{vin}/last_known_state/{templateName}/data`. See `docs/DEPLOYMENT.md` § Last Known State for deployment configuration. |
| Simulated edge agent (cansim) | Native. The simulator plays CAN messages at the DBC's cycle times from scripted scenarios on runs that name a scenario (as FWE's `cansim` does); other drives send one frame set per 15 s tick. Live on staging since 2026-12-07. | `services/simulation/scenarios/`, `services/_shared/sim_scenarios/`; sim README § Scenarios. |
| **Data destinations** | **Architecturally different.** AWS IoT FleetWise supports Amazon S3, Timestream, and MQTT topics as first-class data destinations. CMS routes telemetry through **IoT Core → Amazon MSK (Kafka) → Apache Flink → Amazon DynamoDB**, with real-time state in Redis. This is a different pipeline, not a missing one, and choosing between them is an architectural decision — evaluate against your latency, retention, query, and cost targets. | Pipeline: `deployment/stacks/{msk_stack,flink_stack,telemetry_integration_stack}.py`; storage: DynamoDB tables listed in `deployment/stacks/storage_stack.py`. |
| **Vision system data (camera/lidar)** | **Not covered.** AWS IoT FleetWise supports vision-system data collection (camera and lidar streams). CMS does not implement this pathway. Teams migrating a vision-system workload need to design that integration themselves. | — |

## What "equivalent capability" means in practice

<!-- verify: awk '/^## Concept map/,/^## What "equivalent/' docs/migrating-from-fleetwise.md | grep -c '^| ' (minus 1: header) -->
<!-- verify: awk '/^## Concept map/,/^## What "equivalent/' docs/migrating-from-fleetwise.md | grep -c '^| [^|]* | Native\.' -->
<!-- verify: awk '/^## Concept map/,/^## What "equivalent/' docs/migrating-from-fleetwise.md | grep -cE '^\| [^|]* \| Native\. (Opt-in|Optional)' (Native rows minus this = default-deployment count) -->
Fourteen of the sixteen concept categories above are native in CMS. Twelve are in the default deployment and are
seeded, tested, and exercised end-to-end by it. Two are opt-in per stage: Last Known State, live-verified on one
staging car, and the sample lake, live-verified on staging. Data destinations are architecturally different, and
vision system data isn't covered. Evaluate those two against your own workload.

If your FleetWise use case is signal collection + campaign-driven data upload +
downstream processing that lands in your own store, plus onboard state templates with
cloud-side decoding and storage, CMS's native services cover the same ground and are
what AWS's availability-change notice points at.

If your FleetWise use case depends on **vision-system data** or on **the S3 /
Timestream / MQTT destination integrations** the managed service ships, evaluate those
specifically before treating this as a drop-in path.

For **store-and-forward** (offline data buffering and sync): the agent is built with store and forward, and the deployment setting `features.store_and_forward` in `deployment/config/fwe_agent.yaml` is `true` on this deployment (on since 2026-12-08). To turn it off: first delete every campaign row that has `collectionScheme.dataPartitions`, templates and suspended rows included (don't suspend them: a status-only resume isn't feature-checked, so a suspended row could be resumed while the feature is off). Then set it to `false`, run `sync_fwe_agent_config.py`, and redeploy the API before the processor, then the commands stack (see Feature configuration for custom FWE builds). New campaigns with partitions are then refused with `FEATURE_STORE_AND_FORWARD`. A store-and-forward row left in place is marked `INVALID` by the processor and no longer sent, and cars delete the data it stored and hadn't uploaded. Verified on a staging car on 2026-12-08 with simulated drives and a park: nothing uploaded live while the car drove; stored records arrived after it stopped, once the upload condition was true, carrying the times they were collected; after an edit, only records collected under the new version arrived; and a partition whose upload condition was a door unlock sent nothing until the door was unlocked, then sent its stored records.
  <!-- verify: git grep -n 'store_and_forward: true' -- deployment/config/fwe_agent.yaml -->

## Per-model decoder manifests and cross-model campaigns

Each vehicle model in CMS can have its own decoder manifest, so one campaign can run across a fleet of mixed models. This matches FleetWise: a campaign names catalog signals, and each vehicle decodes them with its own model's manifest.

### Models, manifests and content

- **Vehicle → model → manifest.** A vehicle row names its model (`modelManifestName`); the model's highest ACTIVE row in `cms-{stage}-model-manifest` names a decoder manifest (`decoderManifestRef`, for example `meridian-azimuth-v1`). Models are seeded by `deployment/scripts/seed_model_manifests.py`.
- **Content.** A model's manifest is the baseline manifest's rows filtered by the model's powertrain profile (`deployment/scripts/powertrain_profiles.py`), with per-model overrides in `deployment/config/fwe_model_manifests.yaml` (`powertrain`, `keepSignals`, `dropSignals`, `decoderManifestRef`). Signal IDs 300-324 are always kept, and the generator adds the DTC signals 901-909. An EV model drops the engine, fuel and transmission rows; an ICE model drops the high-voltage battery, motor and charging rows. <!-- verify: DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 python3 deployment/scripts/seed_meridian_decoder_manifests.py --with-signal-rows (dry run prints kept/dropped per model) -->
- **Builds.** Each build is stored once, content-addressed, at `fwe-manifests/<base>/<hash12>.bin` in the Flink JAR bucket (never overwritten), with a snapshot item `DECODER#<base>@<hash12>#1` / `MANIFEST`. The model's `CURRENT_BUILD` pointer names the build its cars use. A pointer move reaches running agents at their next check-in (about 90 seconds on staging). Live-verified on staging with cars of two models on different manifests: 2026-12-08, Azimuth (`meridian-azimuth-v1`) and Windrose (`meridian-windrose-v1`).

### Baseline fallback

A car whose model is unknown, has no ACTIVE model row, or whose manifest has no published pointer uses the baseline manifest (`cms-fleet-v3`) and collects what the baseline decodes. A published pointer whose object is missing or doesn't parse to the expected build is not silently replaced: the car gets no sync for that check-in.

### Campaigns

1. **Create** a campaign by naming catalog signals. It reaches every model by default; no manifest field is needed. The legacy `decoderManifestId: cms-fleet-v3` is accepted and means the same; any other value is refused (`MANIFEST_ID_UNSUPPORTED`): use `restrictToDecoderManifest` instead.
2. **Validate**: the API reports coverage per model (`coverageByModel`: each model's manifest and which collected signals it can't decode). A condition signal that no in-use manifest decodes is refused (`CONDITION_SIGNAL_UNDECODABLE`).
3. **Assign**: cars whose model can't take the campaign are skipped and listed with a reason (`RESTRICTED` for a pinned campaign on another manifest, `NO_DECODABLE_SIGNALS`); the others get a row.
4. **Sync**: the CampaignSyncProcessor resolves each car's manifest at check-in and builds the collection scheme against it, so the same campaign has a different scheme ID per manifest. Each car's state per campaign (`HEALTHY`, `OUTDATED`, `PENDING`, `MISSING`, `NOT_SENT`) is written to `cms-{stage}-vehicle-campaign-status` (key `vehicleId` + `CAMPAIGN#<campaignId>`, index `campaignId-index`); per-model counts are read from that index.

### Restricting a campaign to one manifest

Set `restrictToDecoderManifest: <base>` (for example `meridian-azimuth-v1`). Cars whose model uses another manifest are skipped (`RESTRICTED`). A pin to a manifest with no published pointer is refused (`PIN_NOT_PUBLISHED`). On a template stored before per-model manifests, a pin supersedes its legacy `decoderManifestId` when cars are assigned.

### Building, publishing and rolling back a manifest

`deployment/scripts/generate_decoder_manifest.py --manifest <base>` with exactly one mode (a run with no mode is refused):

| Mode | What it does |
|---|---|
| `--snapshot-only` | Builds the manifest from DynamoDB, uploads the content-addressed object, writes the snapshot item; no pointer change |
| `--publish-pointer` | Runs the move guard, then moves `CURRENT_BUILD` to the new build (refused on a guard STOP) |
| `--rollback SYNC_ID` | Points `CURRENT_BUILD` back at an earlier build of the same manifest (guarded) |
| `--unpublish` | Removes a model's pointer so its cars return to the baseline (guarded; refused for the baseline) |
| `--check FILE` | Read-only: compares a built manifest with a binary file, ignoring the sync ID |
| `--check-sync-id SYNC_ID` | Read-only: rebuilds from DynamoDB and compares with the stored object for that build |
| `--dry-run` | Builds and prints the `sync_id` without writing |

The **move guard** (`deployment/scripts/fwe_manifest_move_guard.py --model <MODEL> (--target-local | --target <syncId>)`) lists, per car of the model, the signals it would lose or gain and the live readers (stream processors, API live state, downstream consumers) that read each signal, and returns STOP if a moving car would lose a signal a live reader needs. Its report is written to `--out-dir`.

## Supported campaign features

### Time-based campaigns
<!-- verify: grep -n "_PERIOD_MIN\|_PERIOD_MAX" services/data_processing/lambda/campaign_validation.py -->
- Collect signals at a fixed period of 1,000 ms to 86,400,000 ms.
- Target one vehicle (`vehicle:<VIN>`) or every FWE vehicle (`all`).
- One sample per signal per upload by default. `collectionScheme.signalOptions."<id>".maxSampleCount` sets 1 to 3,000 per signal. A value above 1 is refused with `MULTI_SAMPLE_NEEDS_LAKE` ("this deployment does not store multi-sample uploads") unless the sample lake is on (`FWE_LAKE_ENABLED` exactly `'true'`).

### Condition-based campaigns

The condition expression language supports compound conditions using AND (`&&` or `AND`), OR (`||` or `OR`), and NOT (`!` or `NOT`) (keywords are upper case only); arithmetic operators `+`, `-`, `*`, `/`; comparisons `>`, `<`, `>=`, `<=`, `==`, `!=` (floating-point equality uses an absolute tolerance of 0.001); window functions `last_window_min`, `last_window_max`, `last_window_avg`, `prev_last_window_min`, `prev_last_window_max`, `prev_last_window_avg` (period 100 to 3,600,000 ms <!-- verify: git grep -n "_WINDOW_PERIOD_M" -- services/data_processing/lambda/condition_grammar.py -->); and custom functions `abs`, `min`, `max`, `pow`, `log`, `ceil`, `floor`, and `multi_rising_edge_trigger`.

- Expression at most 2,048 characters and at most 32 nested parentheses or calls (`CONDITION_NESTING`). The built tree at most 10 levels deep, root included: runs of AND/OR are built as a balanced tree; a function call is one level.
  <!-- verify: git grep -n "_MAX_DEPTH: int = 10" -- services/data_processing/lambda/condition_grammar.py -->
  <!-- verify: git grep -n "_MAX_EXPR_LEN: int = 2048" -- services/data_processing/lambda/condition_grammar.py -->
  <!-- verify: git grep -n "_MAX_NESTING: int = 32" -- services/data_processing/lambda/condition_grammar.py -->
- Grammar: no unary minus (write `0 - signal(3)` instead); no chained comparisons.
- Trigger mode `RISING_EDGE` (fires when the condition goes from false to true) or `ALWAYS` (fires on every evaluation while it is true), with a minimum interval between triggers of 0 to 4,294,967,295 ms (default 1000 ms). For `multi_rising_edge_trigger` the wizard defaults to `ALWAYS` and minimum interval 0. **After a campaign change**: when the agent applies new collection schemes (an assignment or an edit; it logs `New inspection matrix handed over`), every condition re-arms from its default value. A `RISING_EDGE` condition that is already true then doesn't fire until it has been false once and turns true again, so the first drive after a change can miss a rising-edge fetch if the condition was already true (for example, park and drive again).
- Each signal in the condition must be decodable by the manifest as numeric (not STRING).
- A signal may appear in multiple window functions only with one period per scheme; a conflict is refused.
- Same targets as time-based campaigns.

<!-- verify: git grep -n "_RE_STRING = " -- services/data_processing/lambda/condition_grammar.py -->
**Multi-rising-edge triggers** (stage 2a):
- `multi_rising_edge_trigger('NAME1', condition1, 'NAME2', condition2, …)` triggers when any named condition goes from false to true.
- Names are captured in `Vehicle.MultiRisingEdgeTrigger` (a custom decoded STRING) if the signal is in the manifest and in the collected signals; they are a JSON array string (for example `["ALARM1","ALARM3"]`). They reach the sample lake (`value_string`) and the raw S3 backup, not the live record.
- Each name is a string from 1 to 64 characters, using letters, digits, underscore, period, and hyphen. Names are unique within the call.
- At least one (name, condition) pair. The first call returns false and records each condition (undefined counts as true).

**Event capture options** (stage 2a):
- Sample buffer size per signal: 1 to 3,000 samples (default 1). Field `signalOptions."<id>".maxSampleCount`, both campaign types. Above 1 refused where the lake is off (`MULTI_SAMPLE_NEEDS_LAKE`).
  <!-- verify: git grep -n "cms_sample_buffer_cap: 3000" -- deployment/config/fwe_collection_profiles.yaml -->
  <!-- verify: git grep -n "ptcd_int <= 600_000" -- services/data_processing/lambda/campaign_validation.py -->
- Minimum sampling interval: 0 to 4,294,967,295 ms (default 0; no samples skipped). Field `signalOptions."<id>".minimumSamplingIntervalMs`; faster samples are dropped on the car.
- Post-trigger collection duration: 0 to 600,000 ms (default 0; condition-based only). Field `collectionScheme.postTriggerCollectionDuration`.
- Compression: off (default) or Snappy. Field `collectionScheme.compression` (`OFF`/`SNAPPY`). CMS defaults to off; FleetWise defaults to Snappy.
- Store while offline: off (default) or on disk. Field `collectionScheme.spoolingMode` (`OFF`/`TO_DISK`, accepted today). An upload that fails to send is kept in the persistency partition (stock 512 KiB) and retried every 10 s. On CMS's simulated agents the persistence ends with the task. This is separate from store-and-forward partitions.
- Priority: 0 to 2,147,483,647 (sent in metadata; no effect in FWE v1.3.5). Field `collectionScheme.priority`; not shown in the UI.
- Include active DTCs: stage 4 (opt-in; `features.include_active_dtcs: true` in `deployment/config/fwe_agent.yaml` <!-- verify: git grep -n "include_active_dtcs: true\|include_active_dtcs: false" -- deployment/config/fwe_agent.yaml -->). Field `collectionScheme.diagnosticsMode`: `OFF` (default) or `SEND_ACTIVE_DTCS`. Requires `features.obd_pids: true` and the sample lake enabled (`DEPLOY_FWE_LAKE_WRITER=true`); active DTC codes are written to `active_dtc_snapshots` lake table, not to CMS's DTC history.

**Store-and-forward partitions** (stage 2a; on this deployment since 2026-12-08; `features.store_and_forward: false` turns them off): <!-- verify: git grep -n 'store_and_forward: true' -- deployment/config/fwe_agent.yaml -->
- Each partition has a name, storage location, maximum size (in MB or GB), and minimum TTL (in HOURS, DAYS, or WEEKS). Field `collectionScheme.dataPartitions`, 1 to 20 entries, each `{id, storageOptions: {storageLocation, maximumSize: {unit: MB|GB, value}, minimumTimeToLive: {unit: HOURS|DAYS|WEEKS, value}}, uploadOptions: {expression}}`. `id` and `storageLocation` match `[A-Za-z0-9_-]{1,64}` and are unique. The name of a store-and-forward campaign must match `[A-Za-z0-9][A-Za-z0-9_.:-]*` (`PARTITION_NAME_INVALID`). `uploadOptions.expression` is **required** (`PARTITION_UPLOAD_MISSING`): a partition with no upload condition is forwarded only through IoT Jobs, and CMS's agent is built without IoT Jobs, so its data would never reach CMS. Signals pick a partition with `signalOptions."<id>".dataPartitionId` (default: the first).
  <!-- verify: git grep -n "len(partitions_raw) > 20" -- services/data_processing/lambda/campaign_validation.py -->
- Minimum TTL at most 30 days (`PARTITION_TTL`). CMS's simulated agents forward stored records in an allowance of 10 per refill, refilled at most once a second (FWE's default is 100). The allowance is one per car, shared by every store-and-forward campaign on it, and records arrive in bursts: any 1-second window can hold up to 20 sends, and any k-second window at most 10 × (k + 1).
  Maximum partition size below 2^32 bytes (about 4.3 GB); at most the CMS cap per partition (default 100 MB) and all partitions of all S&F campaigns on one car together at most the per-car cap (default 500 MB). The per-car cap is checked for each target car on create, edit and assign. Codes: `PARTITION_SIZE`, `PARTITION_CAR_SIZE`.
  <!-- verify: git grep -n 'forwardMaxTokens' -- services/simulation/Dockerfile.fwe -->
  <!-- the refill rule is FWE v1.3.5 (d5933ee25f09) src/snf/RateLimiter.cpp:41-51; one limiter per agent: IoTFleetWiseEngine.cpp:731-737 -->
  <!-- verify: git grep -n "max_partition_bytes: 104857600\|max_car_bytes: 524288000\|max_time_to_live_seconds: 2592000" -- deployment/config/fwe_agent.yaml -->
  <!-- verify: git grep -n 'forwardTokenRefillsPerSecond": 10' -- services/simulation/Dockerfile.fwe -->
- In a store-and-forward campaign nothing uploads live: every collection goes to its partition and is sent only while the upload condition is true.
- On CMS's simulated agents, stored data ends with the task: a restart, including the daily 08:00 UTC host refresh, deletes it.

**Per-model manifests and cross-model campaigns** (stage 2c):
- Restrict a campaign to one decoder manifest with `restrictToDecoderManifest: <manifest-name>` (for example `meridian-azimuth-v1`).
- Each vehicle's model names its own decoder manifest, so one campaign can run across mixed models using different manifests.
- Campaign coverage per model is reported in the API response (`coverageByModel`). A condition signal that no in-use manifest decodes is refused (`CONDITION_SIGNAL_UNDECODABLE`). Collected signals that a model can't decode are listed (`undecodableSignals`, `coverageByModel`) and sent.

### Edits, decoder manifest and sync status
- Edits to a running campaign reach running agents without a restart. Each collection scheme and the decoder
  manifest carry a version ID derived from their content (`<name>@<hash>`). CMS refreshes campaigns every 60 seconds
  and sends the new version on the car's next check-in, so an agent activates it within about a minute or two.
  <!-- verify: grep -n "CAMPAIGNS_CACHE_TTL_MS =" modules/flink/src/main/java/com/cms/telemetry/CampaignSyncProcessor.java -->
- After any change to the car's campaign set, every buffer is emptied and nothing fires in its first `minimumIntervalMs`.
- Editing, suspending or removing a campaign or changing the decoder manifest deletes a store-and-forward campaign's stored data that has not been uploaded.
- A campaign assigned from a template follows the template: edit the template, and the change reaches every
  assignment. A direct content edit of such an assignment is refused (409).
- Each car decodes with its own model's manifest (see "Per-model decoder manifests and cross-model campaigns" above).
  Collected signals a model can't decode are listed per model on the campaign (`coverageByModel`); CMS sends them, and
  that model's cars can't collect them until its manifest decodes them. A car whose manifest decodes none of the
  collected signals is skipped (`NO_DECODABLE_SIGNALS`).
- Per-car sync status, from the agent's check-ins: `HEALTHY` (the car holds the current version), `OUTDATED`
  (it holds an earlier version), `PENDING` (sent and not yet in a check-in, or held while its manifest isn't active
  yet), `MISSING` (the car checked in 3 or more times without it
  <!-- verify: grep -n "checkInsSinceLastPublish < 3" modules/flink/src/main/java/com/cms/telemetry/CheckinReconciler.java -->), `NOT_SENT` (CMS didn't send it, with the reason).


## Actuator commands and decoder manifest versions

FWE refuses a command that names a decoder manifest other than the one it runs. CMS commands name the build that
the car's own model pointer (`CURRENT_BUILD` of its model's manifest, or the baseline's when it falls back) names, and
cars load only the build their pointer names. After a pointer move there are two short windows in which a command to
that model's cars can be refused as out of sync: up to 60 seconds in which the commands Lambda still holds the previous
pointer, and the time until a car has activated the new build (its next check-ins). A command retried after the
rollout succeeds.
<!-- verify: grep -n "60" services/commands/commands_lambda.py | grep -i "cache\|ttl" -->

## Campaign creation refusals

CMS refuses campaigns with specific error messages when features aren't available or requirements aren't met. When migrating from FleetWise, expect these refusals on this deployment:

- `dataPartitions` → `FEATURE_STORE_AND_FORWARD` ("collectionScheme.dataPartitions: this deployment's FWE agent isn't built with store and forward (feature store_and_forward)"), only where `features.store_and_forward` is `false`. This deployment has it on.
- A store-and-forward template on fleet assign (`POST /api/v1/fleet-campaigns/assign`), on vehicle creation from a template (`POST /api/v1/vehicles` with `campaignTemplateRef`), or a RUNNING `POST /api/v1/fleet-campaigns/status` when any of the fleet's campaigns has partitions → 400 ("store-and-forward campaigns are assigned through /api/v1/campaigns/assign, which checks each car's stored-data cap"), whatever the feature setting. Assign store-and-forward campaigns per car through `/api/v1/campaigns/assign`.
  <!-- verify: git grep -n 'store-and-forward campaigns are assigned through' -- modules/cms_ui/source/handlers/main_api/index.py -->
- `diagnosticsMode: SEND_ACTIVE_DTCS` while `include_active_dtcs` is `false` → `FEATURE_INCLUDE_ACTIVE_DTCS`; while the lake writer is not deployed → `ACTIVE_DTCS_NEEDS_LAKE`; any other value → `OPTION_VALUE` ("must be OFF or SEND_ACTIVE_DTCS").
- An OBD-II signal (1000-1255) collected or in a condition while `obd_pids` is `false` → `FEATURE_OBD_PIDS`; a SOME/IP signal (1300-1346) while `someip_collection` is `false` → `FEATURE_SOMEIP_COLLECTION`.
- A `signalsToFetch` entry while `uds_dtc_fetch` is `false` → `FEATURE_UDS_DTC_FETCH`; a `conditionBased` entry while `condition_based_fetch` is `false` → `FEATURE_CONDITION_BASED_FETCH` ("signalsToFetch[<n>]: condition-based fetch is not enabled in this deployment's FWE agent (feature condition_based_fetch is off)").
- `request_stored_data_upload` while `store_and_forward` or `upload_on_request` is `false` → HTTP 400 ("request_stored_data_upload is not enabled in this deployment's FWE agent (feature upload_on_request)", or `store_and_forward` in place of `upload_on_request`).
- `signalOptions."<id>".maxSampleCount` above 1 without the sample lake → `MULTI_SAMPLE_NEEDS_LAKE` ("this deployment does not store multi-sample uploads").
- FleetWise field names (`dataDestinationConfigs`, `s3UploadMetadata`, `conditionLanguageVersion`, `fixedWindowPeriodMs`, `dataExtraDimensions`) → `FWE_OPTION_UNSUPPORTED` ("`<key>: this option is not supported`" at the top level, "`collectionScheme.<key>: not supported`" inside the scheme).
- FWE proto field names (`sampleBufferSize`, `minimumSamplePeriodMs`, `afterDurationMs`, `includeActiveDtcs`, `persistAllCollectedData`, `compressCollectedData`, `storeAndForwardConfiguration`) → `OPTION_RENAMED` ("use the FleetWise field name instead (see docs)"). `custom_function('abs', x)` is accepted; an unknown alias such as `custom_function('asin', x)` → `CONDITION_FUNCTION_UNSUPPORTED` ("custom_function('asin') is not a known function").
- Top-level placement of collectionScheme options → `OPTION_PLACEMENT` ("`<key>: this option belongs inside collectionScheme, not at the top level`").
<!-- verify: grep -n '"FEATURE_[A-Z_]*"\|ACTIVE_DTCS_NEEDS_LAKE' services/data_processing/lambda/campaign_validation.py services/data_processing/lambda/data_processing_api.py; grep -n "is not enabled in this deployment" services/commands/commands_lambda.py -->

## Feature configuration for custom FWE builds

If you are running your own FWE agent build, the feature flags under `features:` (`custom_function_examples`, `named_signal_interface`, `store_and_forward`, `obd_pids`, `include_active_dtcs`, `uds_dtc_fetch`, `condition_based_fetch`, `upload_on_request`, `someip_collection`, `someip_commands`) must match the agent's build and what your cars provide. `named_signal_interface` follows the agent config's `namedSignalInterface` (interface `NAMED_SIGNAL`). Set each flag in `deployment/config/fwe_agent.yaml` to `true` or `false` as your build was compiled. After editing the YAML file, run `python3 deployment/scripts/sync_fwe_agent_config.py` to regenerate the two JSON copies, read by the data-processing API and by the commands Lambda. The Flink processor also reads these flags at stack synthesis; a flag change requires the processor and the API to be redeployed, and the commands stack too for `store_and_forward`, `upload_on_request` and `someip_commands`. See `docs/DEPLOYMENT.md` § "FWE Agent feature switches (deployment/config/fwe_agent.yaml)" for the sync and verification workflow.
<!-- verify: python3 -c "import yaml;print(list(yaml.safe_load(open('deployment/config/fwe_agent.yaml'))['features']))"; grep -n 'fwe_agent.json' deployment/scripts/sync_fwe_agent_config.py -->

## Last Known State (state templates)

CMS implements FleetWise Last Known State against the FWE agent's own protocol (spec
`2026-12-01-fwe-last-known-state`). Live-verified on staging on 2026-12-04; see "What was verified" below.

### What a FleetWise consumer gets
- **State templates**: named lists of catalog signals, created and edited through the data-processing API
  (`/state-templates`) and assigned per vehicle (`POST` / `DELETE /state-templates/{name}/assign`), with an update
  strategy per assignment: on change, or periodic from 1 s to 24 h. Limits: 20 templates per car (the FleetWise quota)
  and 500 signals per template. <!-- verify: grep -n "maxTemplatesPerCar\|maxSignalsPerTemplate\|minPeriodMs\|maxPeriodMs" deployment/config/lks.json -->
- **Two built-in templates** go to every FWE car without an assignment: `vehicle-status` (15 signals) and
  `vehicle-location` (3 signals), both periodic every 5 s. They are defined in `deployment/config/lks.json` and
  written by `deployment/scripts/seed_lks_builtin_templates.py`.
  <!-- verify: python3 -c "import json;[print(t['name'],len(t['signalIds'])) for t in json.load(open('deployment/config/lks.json'))['builtInTemplates']]" -->
- **Commands**: Get once (`fetch_snapshot`), Watch (`activate` with an auto-stop of 1 to 3,600 s) and Stop
  (`deactivate`) through `POST /api/commands/{vin}` with `command_type: state_template`. A command for a template that
  isn't `HEALTHY` on the car is refused with 409.
- **Decoded republish**: every message the ingest accepts is decoded and republished on
  `cms/lks/vehicles/{vin}/last_known_state/{templateName}/data` in FleetWise's `LastKnownState` format (signal names, car
  time), with the MQTT 5 user properties `vehicleName` and `stateTemplateName`. FWE's `tools/cloud/lks-subscribe.py
  --iotfleetwise-topic-prefix cms/lks/` reads it unchanged. The prefix is `republishTopicPrefix` in `lks.json`.
- **Stored values**: the latest value per signal, kept for `valueRetentionDays` (365) and never overwritten by an older
  car time. `GET /api/v1/vehicles/{vehicleId}/last-known-state` returns the templates and their status on the car, the
  sessions and the values; the vehicle detail route merges these values with campaign values (newer wins). The vehicle
  page shows them in a Last known state section on the Remote Commands tab.
- **Per-car status** for each template, from the car's check-ins, as for campaigns (`HEALTHY`, `OUTDATED`, `PENDING`,
  `MISSING`, `NOT_SENT` with the reason).
  The API lists the signals the baseline manifest (`manifestName` in `deployment/config/lks.json`) can't decode.
  Each car decodes with its own model's manifest (see "Per-model decoder manifests and cross-model campaigns") and
  skips the signals that manifest lacks; a template with no signal in that manifest is `NOT_SENT` ("no signal in this car's decoder
  manifest").

### For a FleetWise consumer: what changes
- **Topic prefix**: `cms/lks/` instead of FleetWise's `$aws/iotfleetwise/`; the rest of the topic, the `LastKnownState`
  message and the two user properties are FleetWise's, except that the deprecated `signal` field (2) is not filled:
  read `signals`.
- **One time per message**, as in FleetWise: the time is when the FWE agent built the message, so a value the bus
  stopped sending goes out with a fresh time.
- **No extra dimensions** in v1.
- **Commands**: CMS's REST API replaces AWS IoT commands with `$stateTemplate.*` parameters. FleetWise's
  `$stateTemplate.name`, `$stateTemplate.operation` and `$stateTemplate.deactivateAfterSeconds` become the body fields
  `stateTemplate`, `operation` and `deactivateAfterSeconds` of `POST /api/commands/{vin}`, with
  `command_type: state_template`. Operation values: `activate`, `deactivate`, and `fetch_snapshot` (FleetWise's
  `fetchSnapshot`). Unlike FleetWise, `deactivateAfterSeconds` is required for `activate` and must be 1 to
  `watchMaxSeconds` (3,600): there is no open-ended Watch (FleetWise's absent or 0), so send a new Watch before the
  last one ends. FleetWise's parameters: [Activate and deactivate state data collection](https://docs.aws.amazon.com/iot-fleetwise/latest/developerguide/start-stop-data-ingestion.html). <!-- verify: grep -n '"watchMaxSeconds"' deployment/config/lks.json; grep -n "requires deactivateAfterSeconds\|watch_max" services/commands/state_template_command.py -->
- **Built-in templates** that CMS adds to every FWE car (above).
- **A Watch stops when the car's agent restarts**; start it again after the restart.
- **Consumer app policy** (example; narrow the `*` to a VIN or a template):

```json
{
  "Version": "2012-10-17",
  "Statement": [
    {"Effect": "Allow", "Action": "iot:Connect", "Resource": "arn:aws:iot:<region>:<account>:client/<client-id>"},
    {"Effect": "Allow", "Action": "iot:Subscribe",
     "Resource": "arn:aws:iot:<region>:<account>:topicfilter/cms/lks/vehicles/*/last_known_state/*/data"},
    {"Effect": "Allow", "Action": "iot:Receive",
     "Resource": "arn:aws:iot:<region>:<account>:topic/cms/lks/vehicles/*/last_known_state/*/data"}
  ]
}
```

### How it runs
- The FWE agent publishes on `cms/fleetwise/vehicles/{vin}/last_known_states/data`; an IoT rule invokes the ingest Lambda
  (`cms-{stage}-lks-ingest`), which writes `cms-{stage}-lks-vehicle-state` and republishes.
- `CampaignSyncProcessor` (the same Flink app that syncs campaigns) sends `StateTemplates` to the car on its check-ins
  when the car's templates differ from what it should hold, and re-sends them all after a decoder-manifest change.
- Turning it on for a stage: the `cms-{stage}-lks` stack (synthesized only with `DEPLOY_LKS=true`), the built-in seed,
  and `LKS_SYNC_ENABLED=true` in `deployment/config/{stage}.env`. Steps: `docs/DEPLOYMENT.md` § Last Known State.

### What was verified, and what wasn't
- Verified on staging (2026-12-04, one car): both built-ins on the car 19 s after the agent started; 20 Get once
  commands with data latency p50 0.4 s and p95 0.9 s; a 1-minute Watch that stopped on time; the decoded republish with
  both user properties; an older message refused without changing the stored value; templates back on the car 20 s
  after an agent restart; an edit reaching the car within about a minute; the refusals (403, 409, 400).
- Not verified live: the re-send after a decoder-manifest change (unit-tested only).
- Follow-up check, not a release gate: a soak of zero unexpected messages (`LksUnexpectedData`) started 2026-12-09 (a watch every 4 hours); the read is due on or after 2026-12-16.
- A car sends only signals it has values for: a parked staging car reported 2 of `vehicle-status`'s 15 signals.
- `vehicle-location` sent no values on that parked car, and the Watch check ran on a parked car, not during a drive.
- A deleted template stays listed on the car's section, with its last status, until its 30-day expiry.
- An agent restart ends a Watch; the section then says the car's agent restarted.

## Related documentation
- **AWS IoT FleetWise availability change** —
  <https://docs.aws.amazon.com/iot-fleetwise/latest/developerguide/iotfleetwise-availability-change.html>
- **Guidance for Connected Mobility on AWS (product page)** —
  <https://aws.amazon.com/solutions/guidance/connected-mobility-on-aws/>
- **AWS IoT FleetWise Region and feature availability** —
  <https://docs.aws.amazon.com/iot-fleetwise/latest/developerguide/fleetwise-regions.html>
- **AWS IoT FleetWise Edge Agent (open source)** —
  <https://github.com/aws/aws-iot-fleetwise-edge>
- **CMS README** — [`../README.md`](../README.md)
- **CMS Implementation Guide** — published as part of *Guidance for Connected Mobility
  on AWS* on the AWS Solutions Library.

[availability-change]: https://docs.aws.amazon.com/iot-fleetwise/latest/developerguide/iotfleetwise-availability-change.html
[guidance-page]: https://aws.amazon.com/solutions/guidance/connected-mobility-on-aws/
[fleetwise-regions]: https://docs.aws.amazon.com/iot-fleetwise/latest/developerguide/fleetwise-regions.html
