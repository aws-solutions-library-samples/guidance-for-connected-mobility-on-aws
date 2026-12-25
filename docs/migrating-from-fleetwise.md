# Migrating from AWS IoT FleetWise

AWS IoT FleetWise
[is no longer open to new customers](https://docs.aws.amazon.com/iot-fleetwise/latest/developerguide/iotfleetwise-availability-change.html)
as of April 30, 2026. AWS's [availability change][availability-change] page names this Guidance as the way forward:

> The [Guidance for Connected Mobility on AWS][guidance-page] provides guidance on how
> to develop and deploy modular services for connected mobility solutions that can be
> used to achieve equivalent capabilities as AWS IoT FleetWise.

The same statement is on the FleetWise [product page][guidance-page] and the
[Region-availability page][fleetwise-regions].

This page is for teams moving from FleetWise to Guidance for Connected Mobility on AWS (CMS). It says which
FleetWise features CMS has, which it handles differently, and which it doesn't cover yet.

## What CMS supports

CMS supports the edge features of the FleetWise Edge Agent v1.3.5 except vision system data and
features that need AWS IoT Jobs, AWS IoT Device Shadow or AWS IoT Greengrass. 14 of FleetWise's 16
concepts in the [concept map](#concept-map) are native, 2 of them opt-in per deployment. Data
destinations work differently, and vision system data isn't covered. Python custom functions run on
the simulated cars' agent (the published `cms-fwe-agent` images from `v0.6.2`, or one built from this checkout;
earlier published images don't have them), not yet on OTA-enrolled cars, whose published agent image predates patch 8; see
[Python custom functions](#python-custom-functions).
<!-- verify: grep -n 'Not with Greengrass' -A1 services/simulation/Dockerfile.fwe -->

**Not covered:** vision system data (camera, lidar and ROS 2). See the concept map.

**Different by design, not planned.** CMS meets each need another way:

| FleetWise feature | How CMS meets the need |
|---|---|
| Campaign approval step | A new campaign is stored as a template that reaches no car. It reaches cars only when a user in a campaign-write group (`platform-admin`, `fleet-operator`, `connected-services`) assigns it, which creates the per-car rows the sync sends. |
| `dataExtraDimensions` (vehicle attributes attached to uploads) | Every stored sample carries the car's ID (the sample lake stores both `vehicle_id` and `vin`). Attributes such as model and fleet are on the vehicle record (`cms-<stage>-storage-vehicles`), so readers join on the car. The campaign API refuses the field (`FWE_OPTION_UNSUPPORTED`). |
| Per-campaign S3, Timestream or MQTT destinations | All campaigns' data takes one pipeline: IoT Core, Amazon MSK, Apache Flink, then DynamoDB and Redis, plus the optional sample lake (Iceberg tables you query with Athena). The campaign API refuses `dataDestinationConfigs` and `s3UploadMetadata`. |
| Features that need IoT Jobs, Device Shadow or Greengrass | Cars connect straight to AWS IoT Core over MQTT with their own certificates, and the agent runs as a container, not a Greengrass component. Remote commands use MQTT topics (`services/commands/`); on-request upload uses a signal the car reports instead of an IoT Jobs request; vehicle state comes from Last Known State instead of Device Shadow. The agent image is built with patches that remove the IoT Jobs receivers and the Device Shadow part of SOME/IP. |
<!-- verify: grep -n '"dataDestinationConfigs"\|"dataExtraDimensions"' services/data_processing/lambda/campaign_validation.py -->
<!-- verify: grep -n "_CAMPAIGN_WRITE_GROUPS = " services/data_processing/lambda/data_processing_api.py -->
<!-- verify: grep -n "'targetArn': 'template'\|'status': 'RUNNING'" services/data_processing/lambda/data_processing_api.py -->
<!-- verify: grep -n '^# Patch 5\|^# Patch 7' services/simulation/Dockerfile.fwe -->
<!-- verify: grep -n 'ColumnSpec("vin"' modules/fwe-lake-writer/src/main/java/com/cms/fwelakewriter/FweSampleLakeWriter.java -->

## CMS uses the edge agent, not the FleetWise service

Cars connect with the open-source [AWS IoT FleetWise Edge Agent](https://github.com/aws/aws-iot-fleetwise-edge)
("FleetWise Edge" or "FWE" throughout CMS's docs). CMS builds it from source in `services/simulation/Dockerfile.fwe`.
The agent is separate from the managed service, and the service's status doesn't affect it.

CMS never calls the AWS IoT FleetWise managed service: no stack imports `aws_cdk.aws_iotfleetwise`, no template
creates `AWS::IoTFleetWise::*` resources, and no code calls `boto3.client("iotfleetwise")`.

Devices that can't run the agent can publish JSON straight to AWS IoT Core instead ("MQTT Direct",
[`services/simulation/README.md` § MQTT Direct](../services/simulation/README.md#mqtt-direct)). Campaigns, decoder
manifests and everything else on this page apply to FleetWise Edge cars only.

## Concept map

How each FleetWise concept maps to CMS. Two rows are not claimed as parity: **data destinations** work differently,
and **vision system data** isn't covered.

| FleetWise concept | In CMS | Where it lives |
|---|---|---|
| Signal history and sample-level storage | Native. Optional and off by default (`DEPLOY_FWE_LAKE=true`); live-verified on staging. Every FWE sample is kept for 730 days in Iceberg tables you query with Athena, with both the time the car measured it and the time it arrived. Location signals go to a separate table with its own access. Details: [Reference § Sample lake](#sample-lake). | Stack `deployment/stacks/fwe_lake_stack.py` (`cms-{stage}-fwe-lake`); writer `modules/fwe-lake-writer/`; settings `deployment/config/fwe_lake.yaml`; [`docs/deployment-reference.md` § FWE sample lake](deployment-reference.md#fwe-sample-lake-optional). |
| Signal catalog | Native. CMS keeps its own signal catalog, seeded from `deployment/scripts/signal_catalog_seed.json` plus the event-contract signals in `deployment/scripts/seed_signal_catalog.py`. CAN signals are defined in `services/simulation/can/cms-fleet.dbc`. | DynamoDB `cms-{stage}-signal-catalog`, seeded by `deployment/scripts/seed_signal_catalog.py`. |
| Decoder manifest | Native. Tells the agent how to read each signal; sent to the agent as protobuf, and used by the `FWTelemetryProcessor` Flink app to decode uploads. Each vehicle model has its own (see [Per-model decoder manifests](#per-model-decoder-manifests-and-cross-model-campaigns)). Changes reach running agents without a restart. | DynamoDB `cms-{stage}-decoder-manifest`, seeded by `deployment/scripts/seed_decoder_and_campaign.py`; built by `deployment/scripts/generate_decoder_manifest.py`. |
| Model manifest | Native. Vehicle-model definitions with ECU inventory and signal counts. | DynamoDB `cms-{stage}-model-manifest`, seeded by `deployment/scripts/seed_model_manifests.py`. |
| Campaigns (collection schemes) | Native. Time-based and condition-based campaigns, with the same event-capture options and store-and-forward partitions (on in this deployment). Campaigns take optional start and expiry times, as in FleetWise, and the agent starts and stops them itself. Conditions can call [Python scripts](#python-custom-functions) on the simulated cars' agent (published from `v0.6.2`, or built from this checkout), not yet on OTA-enrolled cars. The `CampaignSyncProcessor` Flink app sends each car its collection schemes and decoder manifest over MQTT when the agent checks in. Edits reach running agents without a restart. Details: [Supported campaign features](#supported-campaign-features). | DynamoDB `cms-{stage}-campaigns`; `modules/flink/src/main/java/com/cms/telemetry/CampaignSyncProcessor.java`. |
| OBD-II PIDs | Native. Every model's decoder manifest carries a default OBD-II block: the 238 standard mode 01 signals from FWE's `obd-decoders.json`, kept per powertrain, any of which a campaign can collect. The agent polls every 5 seconds. The simulated OBD ECU (`0x18DAF110`, 29-bit CAN) answers nine of them; see [Reference § OBD-II on simulated cars](#obd-ii-on-simulated-cars). | Block `deployment/config/obd/obd_default_block.json` (IDs 1000–1255 and 2000–6095); catalog rows from `deployment/scripts/seed_edge_interface_signals.py`; responder `services/simulation/obd_responder.py`. |
| Include active DTCs | Native. OBD mode 03 codes (P-codes, engine ECU only) are uploaded with samples on campaigns that set `diagnosticsMode: SEND_ACTIVE_DTCS`, and stored in the sample lake table `active_dtc_snapshots`. When a car's codes clear, the lake gets one row with no codes. Body and chassis codes stay on UDS (service 0x19). | Lake table, with the lake writer deployed (`DEPLOY_FWE_LAKE_WRITER=true`). |
| DTC collection via signal fetch | Native. Time- or condition-based fetches with FWE's `DTC_QUERY` function read UDS DTCs into `DTC_INFO` text signals the same campaign collects, one fetch entry per signal. Parameters: target ECU, UDS service and sub-function, status mask, and optionally a DTC code and record number. At least 5 seconds between fetches (`fetch.min_trigger_interval_ms` in `deployment/config/fwe_agent.yaml`). | The campaign API checks `signalsToFetch` and refuses what the agent can't run. |
| SOME/IP collection and commands | Native. FWE's example SOME/IP interface: 31 signals (IDs 1300–1330), sent on change and on FWE's `cyclicUpdatePeriodMs` timer, and seven typed-value command actuators (IDs 1331–1337), through FWE's custom decoders and CommonAPI/vsomeip. Commands are protobuf `CommandRequest` messages on MQTT and return a status (`SUCCEEDED`, `IN_PROGRESS`, `TIMEOUT`, `FAILED`) with a reason. Other SOME/IP services need a rebuilt agent image. Device Shadow over SOME/IP isn't used. | Commands: `services/commands/someip_commands.py`. Switches `features.someip_collection` and `features.someip_commands` in `deployment/config/fwe_agent.yaml`. |
| On-request store-and-forward upload | Native. An upload condition can use a request signal the car reports (`Vehicle.Cms.StoredDataUploadRequest`, CAN frame 458, signal ID 1350). A remote command sets the signal, and the agent uploads stored data while it's true. Separate from automatic upload conditions. | Signal from `deployment/scripts/seed_edge_interface_signals.py`; the car evaluates the condition. |
| Fleets | Native. Fleets have their own campaigns and access control, and support bulk enrollment. | `services/connectors/oem1/README.md`; [`docs/features.md` § OEM1 Fleet Lifecycle Management](features.md#oem1-fleet-lifecycle-management). |
| Remote commands | Native. Commands go to the agent as protobuf `CommandRequest` messages over MQTT; a Lambda decodes the responses. | `services/commands/`; topics under `cms/commands/things/{VIN}/executions/`. |
| Vehicle "last known state" | Native. Opt-in per stage (`DEPLOY_LKS=true`, the built-in seed, `LKS_SYNC_ENABLED=true`); not in the default deployment. The agent reports state templates over MQTT; CMS decodes and stores the values, republishes them in FleetWise's format, and shows them on the vehicle page and in the REST API. See [Last Known State](#last-known-state-state-templates). | Lambda `cms-{stage}-lks-ingest`; DynamoDB `cms-{stage}-lks-vehicle-state`; [`docs/deployment-reference.md` § Last Known State](deployment-reference.md#last-known-state-lks-deployment). |
| Simulated edge agent (cansim) | Native. On runs that name a scenario, the simulator plays CAN messages at the DBC's cycle times, as FWE's `cansim` does. Other drives send one set of frames per 15-second tick, unless a platform admin turns on the realistic-bus switch (per car or fleet-wide, off by default; on in staging since 2026-12-10), which plays the `cruise` scenario's bus under ordinary drives. Live on staging since 2026-12-07. | `services/simulation/scenarios/`, `services/_shared/sim_scenarios/`, `services/_shared/sim_realistic_bus.py`; [sim README § Scenarios](../services/simulation/README.md#scenarios) and [§ Realistic CAN bus switch](../services/simulation/README.md#realistic-can-bus-switch). |
| **Data destinations** | **Works differently.** FleetWise sends data to Amazon S3, Timestream or MQTT topics. CMS sends it through IoT Core, Amazon MSK (Kafka) and Apache Flink to Amazon DynamoDB, with current values in Redis. It's a different pipeline, not a missing one: check it against your latency, retention, query and cost needs. | `deployment/stacks/{msk_stack,flink_stack,telemetry_integration_stack}.py`; tables in `deployment/stacks/storage_stack.py`. |
| **Vision system data (camera/lidar)** | **Not covered.** FleetWise collects camera and lidar data; CMS doesn't. Teams with a vision workload need to build that part themselves. | — |

## What "equivalent capability" means in practice

<!-- verify: awk '/^## Concept map/,/^## What "equivalent/' docs/migrating-from-fleetwise.md | grep -c '^| ' (minus 1: header) -->
<!-- verify: awk '/^## Concept map/,/^## What "equivalent/' docs/migrating-from-fleetwise.md | grep -c '^| [^|]* | Native\.' -->
<!-- verify: awk '/^## Concept map/,/^## What "equivalent/' docs/migrating-from-fleetwise.md | grep -cE '^\| [^|]* \| Native\. (Opt-in|Optional)' (Native rows minus this = default-deployment count) -->
Fourteen of the sixteen concepts above are native in CMS. Twelve are in the default deployment, which seeds, tests
and runs them end to end. Two are opt-in per stage: Last Known State (opt-in, live-verified on one staging car) and
the sample lake (live-verified on staging). Data destinations work differently, and vision system data isn't
covered; check those two against your own workload.

If you use FleetWise to collect signals with campaigns, process the uploads and land them in your own store, and to
report state templates that the cloud decodes and stores, CMS covers the same ground. That's what AWS's notice
points to. If you depend on vision system data or on FleetWise's S3, Timestream or MQTT destinations, look at those
first before treating CMS as a drop-in replacement.

**Store and forward** (buffering data on the car while offline, then sending it) is built into the agent and on in
this deployment (`features.store_and_forward: true` in `deployment/config/fwe_agent.yaml`, since 2026-12-08). It was
verified on a staging car; see [Reference § Store and forward](#store-and-forward) for the results and for how to
turn it off safely.
<!-- verify: git grep -n 'store_and_forward: true' -- deployment/config/fwe_agent.yaml -->

## Per-model decoder manifests and cross-model campaigns

Each vehicle model has its own decoder manifest, so one campaign can run across a fleet of mixed models. This
matches FleetWise: a campaign names catalog signals, and each car decodes them with its own model's manifest.

- **Vehicle → model → manifest.** A vehicle names its model (`modelManifestName`). The model's highest `ACTIVE`
  row in `cms-{stage}-model-manifest` names a decoder manifest (`decoderManifestRef`, for example
  `meridian-azimuth-v1`). `deployment/scripts/seed_model_manifests.py` seeds the models.
- **What's in a manifest.** The decoder rows that fit the model's powertrain profile
  (`deployment/scripts/powertrain_profiles.py`), changed by the model's settings in
  `deployment/config/fwe_model_manifests.yaml` (`powertrain`, `keepSignals`, `dropSignals`, `decoderManifestRef`).
  An EV model drops the engine, fuel and transmission rows; a combustion model drops the high-voltage battery, motor
  and charging rows. Some ranges are always kept; see [Reference § Manifest content](#manifest-content).
  <!-- verify: DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 python3 deployment/scripts/seed_meridian_decoder_manifests.py --with-signal-rows (dry run prints kept/dropped per model) -->
- **Which build a car uses.** Each build is stored once and never overwritten. The model's `CURRENT_BUILD` pointer
  names the build its cars use. When the pointer moves, running agents pick up the new build at their next
  check-in (about 90 seconds on staging). Live-verified on staging on 2026-12-08 with cars of two models on
  different manifests: Azimuth (`meridian-azimuth-v1`) and Windrose (`meridian-windrose-v1`).

### No fallback manifest

Since v0.6.0, which retired the former default model and its manifest
([upgrading to v0.6.0](upgrading-to-v0.6.0.md)), there is no fallback. A car gets no sync for a check-in when its
model is missing, unknown or has no `ACTIVE` row (the retired former default model included), when the model has no
`decoderManifestRef`, when the manifest has no published pointer, or when the pointer's object is missing or isn't
the expected build. The processor logs `DecoderManifestFetchFailed` with the reason.
<!-- verify: grep -n 'return skip(' modules/flink/src/main/java/com/cms/telemetry/PerCarManifestResolver.java -->

### How a campaign reaches mixed models

1. **Create** the campaign by naming catalog signals. It reaches every model by default; no manifest field is
   needed. A `decoderManifestId` is refused (`MANIFEST_ID_UNSUPPORTED`); use `restrictToDecoderManifest` instead.
2. **Validate.** The API reports coverage per model (`coverageByModel`: each model's manifest and which collected
   signals it can't decode). A condition signal that no manifest in use decodes is refused
   (`CONDITION_SIGNAL_UNDECODABLE`).
3. **Assign.** Cars whose model can't take the campaign are skipped and listed with a reason (`RESTRICTED` for a
   campaign pinned to another manifest, `NO_DECODABLE_SIGNALS` when the car's manifest decodes none of the
   collected signals). The others get a row.
4. **Sync.** At each check-in, `CampaignSyncProcessor` looks up the car's manifest and builds the collection scheme
   against it, so the same campaign has a different scheme ID per manifest. Each car's status per campaign is
   written to `cms-{stage}-vehicle-campaign-status` (see [Edits and sync status](#edits-decoder-manifest-and-sync-status)).

Collected signals a model can't decode are listed (`undecodableSignals`, `coverageByModel`) and still sent; that
model's cars can't collect them until its manifest decodes them.

### Restricting a campaign to one manifest

Set `restrictToDecoderManifest: <manifest-name>` (for example `meridian-azimuth-v1`). Cars whose model uses another
manifest are skipped (`RESTRICTED`). Pinning to a manifest with no published pointer is refused
(`PIN_NOT_PUBLISHED`). On a template stored before per-model manifests, the pin replaces its old
`decoderManifestId` when cars are assigned.

### Building, publishing and rolling back a manifest

Run `deployment/scripts/generate_decoder_manifest.py --manifest <name> --stage <stage> --region <region>` with one
mode. A run with no mode is refused.

| Mode | What it does |
|---|---|
| `--dry-run` | Builds the manifest and prints its `sync_id`; writes nothing to AWS |
| `--snapshot-only` | Builds from DynamoDB and stores the build; doesn't move the pointer |
| `--publish-pointer` | Runs the move guard, then moves `CURRENT_BUILD` to the new build (refused if the guard says STOP) |
| `--rollback SYNC_ID` | Points `CURRENT_BUILD` back at an earlier build of the same manifest (guarded) |
| `--unpublish` | Deletes the manifest's pointer; refused while any `ACTIVE` model row names the manifest |
| `--check FILE` | Read-only: compares a fresh build with a binary file, ignoring the sync ID |
| `--check-sync-id SYNC_ID` | Read-only: rebuilds from DynamoDB and compares with the stored build of that ID |

The **move guard** (`deployment/scripts/fwe_manifest_move_guard.py --model <MODEL> (--target-local | --target <syncId>)`)
lists, for each car of the model, the signals it would lose or gain and the live readers (stream processors, the
API's live state, downstream consumers) that read each one. It says STOP if a car would lose a signal a live reader
needs, and writes its report to `--out-dir`.

## Supported campaign features

### Time-based campaigns
<!-- verify: grep -n "_PERIOD_MIN\|_PERIOD_MAX" services/data_processing/lambda/campaign_validation.py -->
- Collect signals every 1,000 ms to 86,400,000 ms.
- Target one car (`vehicle:<VIN>`) or every FWE car (`all`).
- One sample per signal per upload by default. `collectionScheme.signalOptions."<id>".maxSampleCount` sets 1 to
  3,000 per signal. Above 1 is refused (`MULTI_SAMPLE_NEEDS_LAKE`, "this deployment does not store multi-sample
  uploads") unless the sample lake is on (`FWE_LAKE_ENABLED` exactly `'true'`).

### Condition-based campaigns

Conditions support:
- AND (`&&` or `AND`), OR (`||` or `OR`) and NOT (`!` or `NOT`); keywords are upper case only.
- Arithmetic `+`, `-`, `*`, `/` and comparisons `>`, `<`, `>=`, `<=`, `==`, `!=` (equality of decimals allows a
  difference of 0.001).
- Window functions `last_window_min`, `last_window_max`, `last_window_avg`, `prev_last_window_min`,
  `prev_last_window_max`, `prev_last_window_avg`, with a period of 100 to 3,600,000 ms.
  <!-- verify: git grep -n "_WINDOW_PERIOD_M" -- services/data_processing/lambda/condition_grammar.py -->
- Functions `abs`, `min`, `max`, `pow`, `log`, `ceil`, `floor` and `multi_rising_edge_trigger`, and Python
  scripts through `custom_function('python', ...)` (see [Python custom functions](#python-custom-functions)).

Limits and rules:
- An expression is at most 2,048 characters and at most 32 nested brackets or calls (`CONDITION_NESTING`). The
  parsed tree is at most 10 levels deep, root included; runs of AND or OR are built as a balanced tree, and a
  function call is one level.
  <!-- verify: git grep -n "_MAX_DEPTH: int = 10" -- services/data_processing/lambda/condition_grammar.py -->
  <!-- verify: git grep -n "_MAX_EXPR_LEN: int = 2048" -- services/data_processing/lambda/condition_grammar.py -->
  <!-- verify: git grep -n "_MAX_NESTING: int = 32" -- services/data_processing/lambda/condition_grammar.py -->
- No unary minus (write `0 - signal(3)`) and no chained comparisons.
- Each signal in a condition must decode as a number, not text.
- A signal can appear in several window functions only with one period per scheme; a conflict is refused.
- Same targets as time-based campaigns.
- Trigger mode `RISING_EDGE` (fires when the condition turns true) or `ALWAYS` (fires on every check while it's
  true), with a minimum interval between triggers of 0 to 4,294,967,295 ms (default 1,000 ms). For
  `multi_rising_edge_trigger` the console's campaign wizard defaults to `ALWAYS` and an interval of 0.
- **After a campaign change**, the agent re-arms every condition (it logs `New inspection matrix handed over`). A
  `RISING_EDGE` condition that is already true then waits until it has been false once and turns true again. So the
  first drive after an assignment or edit can miss a rising-edge fetch if the condition was already true; park and
  drive again.

**Multi-rising-edge triggers:**
<!-- verify: git grep -n "_RE_STRING = " -- services/data_processing/lambda/condition_grammar.py -->
- `multi_rising_edge_trigger('NAME1', condition1, 'NAME2', condition2, …)` fires when any named condition turns true.
- The names that fired go into `Vehicle.MultiRisingEdgeTrigger` (a text signal) when that signal is in the manifest
  and collected, as a JSON array string such as `["ALARM1","ALARM3"]`. They reach the sample lake (`value_string`)
  and the raw S3 backup, not the live record.
- Each name is 1 to 64 letters, digits, underscores, periods or hyphens, and unique within the call.
- At least one (name, condition) pair. The first call returns false and records each condition (undefined counts
  as true).

### Python custom functions

A condition can call a Python script that the agent downloads from S3 and runs with MicroPython, as in FleetWise:

```
custom_function('python', 'scripts/<name>/', '<module>', arg1, arg2, ...)
```

The agent loads `scripts/<name>/<module>.py` and calls its top-level `invoke()` with the arguments. The call is a
trigger: true or false.
<!-- verify: grep -n "_RE_PYTHON_PREFIX = \|_RE_PYTHON_MODULE = \|_PYTHON_MAX_ARGS: int = 8" services/data_processing/lambda/condition_grammar.py -->

Rules (the API and the Flink processor both check the grammar rules; only the API checks that the script exists):
- `'scripts/<name>/'` is `scripts/`, a name of 1 to 63 lower-case letters, digits or `-` (starting with a letter or
  digit), and a trailing `/` (`CONDITION_PYTHON_PREFIX`). The slash matters: the agent fetches every key under the
  prefix, so `scripts/a` would also fetch `scripts/ab/...`. Archive (`.tar.gz`) prefixes aren't accepted.
- `'<module>'` is a Python identifier of at most 64 characters (`CONDITION_PYTHON_MODULE`).
- 0 to 8 arguments after the module, each numeric or boolean: a signal, arithmetic, or a comparison such as
  `signal(66) > 90` (the literals `true` and `false` aren't accepted, `CONDITION_SYNTAX`). A string argument is
  `CONDITION_TYPE`. A missing or non-string prefix or module, or more than 8 arguments, is `CONDITION_ARITY`.
- The expression still needs a `signal()` somewhere: `custom_function('python', 'scripts/a/', 'm')` on its own is
  `CONDITION_NO_SIGNAL`. Pass the signal as an argument, or combine the call with a signal comparison (`&&`, `||`).
- The result is boolean: `custom_function('python', ...) > 1` is refused (`CONDITION_TYPE`).
- The API refuses a campaign whose script doesn't exist (`CONDITION_PYTHON_SCRIPT_MISSING`) on create, update and
  per-car assign (`POST /campaigns/assign`). The fleet-wide `POST /api/v1/fleet-campaigns/assign` doesn't check
  again: it assigns a template that passed the check when it was saved, so a script deleted since then isn't
  caught there.

**Turning it on** (staging has it on, live-verified 2026-12-23). Run every command in this list from `deployment/`:
1. Set `CAMPAIGN_SCRIPTS_UPLOADER_ARNS` in `config/<stage>.env`: comma-separated IAM user or role ARNs in the
   deployment's account, no wildcards. Only these principals can upload; unset, nobody can.
2. Deploy the fleetwise stack. `make deploy-fleetwise` doesn't load the stage file or the Federate credentials
   itself, and `cdk deploy` synthesizes the UI stack too, whose sign-in guard fails without them. Load both first,
   in a subshell so the stage's variables (and the loader's `set -euo pipefail`) don't stay in your shell:
   ```bash
   (set -a; . config/<stage>.env; set +a; . scripts/load-federate-creds.sh; \
    make deploy-fleetwise DEPLOYMENT_STAGE=<stage>)
   ```
   This creates the scripts bucket `cms-<stage>-campaign-scripts-<region>-<account>`, a read-only role for the
   cars and its IoT role alias `cms-<stage>-campaign-scripts-reader`.
3. On a deployment with existing cars, add the role alias to the car device policy:
   ```bash
   .venv/bin/python scripts/sim_device_policy.py --stage <stage> --region <region> --publish-scoped
   .venv/bin/python scripts/sim_device_policy.py --stage <stage> --region <region> --publish-scoped --apply --account-id <account>
   .venv/bin/python scripts/sim_device_policy.py --stage <stage> --region <region> --check --expect-narrow
   ```
   The first is a dry run. It prints no diff, only the state of `CMS-Vehicle-IoT-Policy-Scoped` (`absent`,
   `current` or `drift`) and whether it would publish. The second publishes; the third confirms. `--publish-scoped`
   refuses when `CMS-Vehicle-IoT-Policy-Sim` isn't current or some stored-key certificates lack it (run `--sweep
   --apply --account-id <account>` first), and when the stage has no stored-key certificates (add `--allow-empty`
   if the stage has no simulated cars).
   If the stage runs the daily check `cms-<stage>-device-policy-check`, redeploy it too: it compares the live policy
   with the copy of the policy it was built with, so until then it fails every day. Pass the alarm email the stack
   already has, or the redeploy removes that subscription:
   `make deploy-device-policy-check DEPLOYMENT_STAGE=<stage> DEVICE_POLICY_ALARM_EMAIL=<existing subscriber>`.
4. Deploy the simulation stack with an agent image built with MicroPython. The published `cms-fwe-agent` images
   from `v0.6.2` have it (earlier ones don't), and `make deploy-simulation DEPLOYMENT_STAGE=<stage>` pulls the
   pinned tag. On a checkout that changed the simulation images, build both from this checkout instead:
   `SIM_IMAGE_MODE=asset make deploy-simulation DEPLOYMENT_STAGE=<stage>`. Use the global `SIM_IMAGE_MODE`, not
   `SIM_IMAGE_MODE_CMS_FWE_AGENT`: the image-provenance guard compares every simulation image source path with the
   commit the published images were built from, so a published `cms-sim-service` fails synth as stale on any
   checkout that changed `Dockerfile.fwe`. The agent image compiles FWE and the AWS SDK for C++ and needs memory
   headroom: a 6 GB Docker Desktop VM ran out of memory at `make -j12`. A buildx builder limited to six CPUs
   worked (`docker buildx create --name <builder> --driver docker-container --driver-opt cpuset-cpus=0-5`), with
   `CDK_DOCKER` pointing at a wrapper that runs `docker build ...` as `docker buildx build --builder <builder>
   --load ...` and passes other commands to `docker`.
5. The switch: `features.python_custom_functions` ships `true` in `config/fwe_agent.yaml`, one file for every
   stage. If a stage's cars run an agent without MicroPython (for example the published `cms-fwe-agent` up to
   `v0.6.1`), set it `false`, run `python3 scripts/sync_fwe_agent_config.py`, then `make data-processing
   DEPLOYMENT_STAGE=<stage>` and the step 2 fleetwise deploy (the Flink processor reads the switch). While the
   switch is off, any python call is refused with `FEATURE_PYTHON_FUNCTION`; while it's on, an agent without
   MicroPython evaluates accepted python calls as false and says nothing.
<!-- verify: grep -n "python_custom_functions" deployment/config/fwe_agent.yaml services/data_processing/lambda/fwe_agent.json -->
<!-- verify: grep -n "CAMPAIGN_SCRIPTS_UPLOADER_ARNS" deployment/config/staging.env deployment/stacks/campaign_scripts.py -->
<!-- verify: grep -n "rolealias/" modules/cms_ui/source/handlers/main_api/iot_device_policy.py -->
<!-- verify: sed -n '/^deploy-fleetwise:/,/^$/p' deployment/Makefile | grep -c "load-federate-creds"   # expect 0 (step 2 loads it); grep -n "_require_client_idp_config" deployment/aspects/provisioning_guards.py -->
<!-- verify: grep -n "REFUSED: {SIM_POLICY_NAME}\|pass --allow-empty\|would publish the narrowed document" deployment/scripts/sim_device_policy.py; grep -n "expect_narrow=True" deployment/stacks/device_policy_check_stack.py -->
<!-- verify: grep -n "def assert_published_image_fresh\|^SIM_IMAGE_SOURCE_COMMIT\|^SIM_IMAGE_VERSION" deployment/stacks/_sim_image_config.py; grep -n "with-micropython-support" services/simulation/Dockerfile.fwe -->

**Uploading a script.** Write a `<module>.py` with a top-level `invoke()`, then, as one of the uploaders, from the
repository root:

```bash
deployment/.venv/bin/python deployment/scripts/upload_campaign_script.py \
    --stage staging --name over-speed --file over_speed.py [--region us-west-2] [--profile <p>] [--dry-run]
```

It checks the name and module, a 64 KiB limit, UTF-8, Python syntax (CPython's; MicroPython is a subset, so a script
that passes can still fail on the car) and the `invoke()` function, then writes `scripts/<name>/<module>.py` and
prints the expression to use. `--dry-run` checks and prints without writing.
<!-- verify: grep -n "MAX_BYTES = 64 \* 1024\|add_argument" deployment/scripts/upload_campaign_script.py -->

```python
# over_speed.py
def invoke(speed):
    return speed is not None and speed > 90
```

Used as `custom_function('python', 'scripts/over-speed/', 'over_speed', signal(66))`.

**What to know before relying on it:**
- **Scripts can't be overwritten in place.** The bucket refuses an upload to an existing key. To change a script,
  upload it under a new `--name` and edit the campaign to point at it; the agent caches a script per campaign
  version, so the edit is what makes cars fetch the new one.
- **Handle `None` arguments.** The agent passes `None` for a signal that has no value yet. If `invoke()` raises, the
  agent stops calling the function for that campaign version, and the condition stays false until the campaign
  changes.
- **Every car can read every script**, and every campaign author can name any of them. Don't put secrets,
  credentials or confidential logic in a script.
- **A known MicroPython CVE is reachable.** CVE-2026-1998 (memory corruption in `mp_import_all`) affects the
  MicroPython v1.23.0 that FWE builds in: a script that does `from <module> import *` can trigger it, inside the
  agent process that holds the car's key. Only an uploader can put a script in the bucket (the
  `CAMPAIGN_SCRIPTS_UPLOADER_ARNS` allowlist, enforced by the bucket policy), so only an uploader can trigger it.
  Treat the allowlist as trusted with code on every car. The fix status and the re-check on a MicroPython bump are
  in the SDV guidance's `docs/runbooks/fwe-security-release.md` § MicroPython.
- **Older agents evaluate the call as false, silently.** An agent built without MicroPython doesn't know the
  function and logs nothing. CMS reports sim agents still on an older task-definition revision with the
  `StaleRevisionAgentCount` metric (alarm `cms-<stage>-fwe-stale-revision-agent`).
- **OTA-enrolled cars don't run Python yet.** Their agent, `meridian-tcu-agent`, links FWE's library, which FWE
  v1.3.5 can't install with MicroPython without patch 8 (CMake only, `services/simulation/fwe_patches/`). The SDV
  guidance's agent build applies it and builds the library with MicroPython, but the `meridian-tcu-agent` image
  OTA-enrolled cars run was published before it. Python reaches them when a rebuilt image is published and pinned,
  and when their agent config carries the `credentialsProvider`, `scriptEngine` and `micropython` sections and
  their certificate policy allows the `cms-<stage>-campaign-scripts-reader` role alias, as the simulated cars' do. Nothing
  supplies that config to OTA-enrolled cars yet. On those cars scripts would run beside the ECU security-access
  secrets and the OTA installer, so don't turn the script engine on for them until CVE-2026-1998 is fixed
  (MicroPython v1.28.0 or a backport) or the risk is accepted for those cars.
  The simulated cars' agent (`cms-fwe-agent`) has Python in the published images from `v0.6.2` and when built
  from this checkout; the published images up to `v0.6.1` don't.
- **Pulling a script**: retire the campaigns that name it, or delete every version of its key (the bucket is
  versioned, and a car that already holds a version's ID can still read that version).
<!-- verify: grep -n 'alarm_name=f"{prefix}-fwe-stale-revision-agent"' deployment/stacks/simulation_stack.py -->

### Event-capture options

These work on both campaign types unless noted.
<!-- verify: git grep -n "cms_sample_buffer_cap: 3000" -- deployment/config/fwe_collection_profiles.yaml -->
<!-- verify: git grep -n "ptcd_int <= 600_000" -- services/data_processing/lambda/campaign_validation.py -->

| Option | Field | Values |
|---|---|---|
| Sample buffer per signal | `signalOptions."<id>".maxSampleCount` | 1 to 3,000 (default 1); above 1 needs the sample lake (`MULTI_SAMPLE_NEEDS_LAKE`) |
| Minimum sampling interval | `signalOptions."<id>".minimumSamplingIntervalMs` | 0 to 4,294,967,295 ms (default 0, nothing skipped); faster samples are dropped on the car |
| Post-trigger duration | `collectionScheme.postTriggerCollectionDuration` | 0 to 600,000 ms (default 0); condition-based only |
| Compression | `collectionScheme.compression` | `OFF` (CMS default) or `SNAPPY` (FleetWise's default) |
| Store while offline | `collectionScheme.spoolingMode` | `OFF` (default) or `TO_DISK` |
| Priority | `collectionScheme.priority` | 0 to 2,147,483,647; sent in metadata, no effect in FWE v1.3.5, not shown in the UI |
| Include active DTCs | `collectionScheme.diagnosticsMode` | `OFF` (default) or `SEND_ACTIVE_DTCS` |

- **Store while offline** (`TO_DISK`): an upload that fails to send is kept on disk (FWE's persistency area, 512 KiB
  as shipped) and retried every 10 seconds. On CMS's simulated agents it's lost when the task ends. This is separate
  from store-and-forward partitions.
- **Include active DTCs** needs `features.include_active_dtcs: true` and `features.obd_pids: true` in
  `deployment/config/fwe_agent.yaml`, and the sample lake writer (`DEPLOY_FWE_LAKE_WRITER=true`). Codes go to the
  lake table `active_dtc_snapshots`, not to CMS's DTC history.
  <!-- verify: git grep -n "include_active_dtcs: true\|include_active_dtcs: false" -- deployment/config/fwe_agent.yaml -->

### Store-and-forward partitions

On in this deployment since 2026-12-08 (`features.store_and_forward: false` turns them off).
<!-- verify: git grep -n 'store_and_forward: true' -- deployment/config/fwe_agent.yaml -->
<!-- verify: git grep -n "len(partitions_raw) > 20" -- services/data_processing/lambda/campaign_validation.py -->

- A partition is a named store on the car with a maximum size and a minimum time to keep data. Each needs an
  upload condition; data is sent only while it's true.
- In a store-and-forward campaign nothing uploads live: every collection goes to its partition.
- Signals choose a partition with `signalOptions."<id>".dataPartitionId` (default: the first).
- At most 20 partitions per campaign, 100 MB each by default and 500 MB per car across all store-and-forward
  campaigns by default. A partition's minimum time to keep data is at most 30 days.
- On CMS's simulated agents, stored data is lost when the task restarts, including the daily 08:00 UTC host refresh.
- Field format, limits and send rate: [Reference § Store-and-forward partition fields](#store-and-forward-partition-fields).

### Start and expiry times
<!-- verify: grep -n "DEFAULT_EXPIRY = \|EXPIRY_PAST = \|EXPIRY_BEFORE_START = " services/data_processing/lambda/campaign_schedule.py -->
<!-- verify: grep -n "setExpiryTimeMsEpoch(schedule" modules/flink/src/main/java/com/cms/telemetry/CampaignSyncProcessor.java -->
- `startTime` and `expiryTime` are optional on `POST` and `PUT /api/v1/campaigns`, with FleetWise's meaning: seconds
  since the epoch (an ISO 8601 time with a UTC offset, such as `2027-01-15T08:00:00Z`, is also accepted). Left out,
  the campaign starts when it's assigned and doesn't expire (FleetWise's defaults, `0` and 9999-12-31T00:00:00Z).
  Sending either default explicitly is the same as leaving it out.
- Refused: an expiry that isn't after the start (`SCHEDULE_EXPIRY_BEFORE_START`), an expiry the request sets in the
  past (`SCHEDULE_EXPIRY_PAST`), and a value that isn't a time (`SCHEDULE_TIME_INVALID`).
- Unlike FleetWise's `UpdateCampaign`, `PUT` can change both times; `null` clears one. Assignments follow their
  template, as for any edit.
- An expired campaign can't be assigned: `POST /api/v1/campaigns/assign` and `POST /api/v1/fleet-campaigns/assign`
  refuse it with `SCHEDULE_EXPIRY_PAST`, and creating a vehicle with it as `campaignTemplateRef` creates the vehicle
  without the campaign (`campaignSkipped`). A stored time that isn't a number is refused the same way
  (`SCHEDULE_TIME_INVALID`).
- A campaign whose expiry has passed no longer counts as the vehicle's campaign: the vehicle page shows "no active
  data collection campaign", a trip simulation refuses to start (`no_telemetry_campaign`), and the simulator picker
  marks the car not ready. A campaign that hasn't started yet still counts, so a simulation can start before the
  window opens.
- The times go to the car in the collection scheme, and the agent enables the scheme at its start and disables it at
  its expiry, by the car's clock. A car that is off at either time applies it when it next starts.
- `GET /api/v1/campaigns` adds `scheduleState` to each campaign: `SCHEDULED` (before the start), `RUNNING`,
  `EXPIRED`, or `INVALID` (a stored time that isn't a number; the car never gets the campaign). It is separate from
  `status`: a suspended campaign inside its window is `RUNNING` by schedule. The vehicle page's campaign list shows
  the same state.
- After the expiry the car drops the scheme, and its per-car sync status reads `EXPIRED` (see the table below), not
  `MISSING`. A car that still holds the scheme (its clock is behind) stays `HEALTHY`. A car whose clock is ahead drops
  it early, so it can read `MISSING` for that difference before it reads `EXPIRED`.
- Changing a time is a new version of the scheme, so the car's collection for that campaign restarts.

### Edits, decoder manifest and sync status
- Edits to a running campaign reach running agents without a restart. Each collection scheme and decoder manifest
  carries a version ID from its content (`<name>@<hash>`). CMS refreshes campaigns every 60 seconds and sends the
  new version at the car's next check-in, so the agent uses it within a minute or two.
  <!-- verify: grep -n "CAMPAIGNS_CACHE_TTL_MS =" modules/flink/src/main/java/com/cms/telemetry/CampaignSyncProcessor.java -->
- After any change to the car's set of campaigns, every buffer is emptied and nothing fires during the first
  `minimumIntervalMs`.
- Editing, suspending or removing a store-and-forward campaign, or changing the decoder manifest, deletes the data
  it stored and hasn't uploaded.
- A campaign assigned from a template follows the template: edit the template and the change reaches every
  assignment. Editing such an assignment's content directly is refused (409).
- Each car decodes with its own model's manifest (see [Per-model decoder manifests](#per-model-decoder-manifests-and-cross-model-campaigns)).
- Each car's status per campaign, from its check-ins:

| Status | Meaning |
|---|---|
| `HEALTHY` | The car holds the current version |
| `OUTDATED` | It holds an earlier version |
| `PENDING` | Sent but not yet in a check-in, or held while its manifest isn't active yet |
| `MISSING` | The car checked in 3 or more times without it |
| `NOT_SENT` | CMS didn't send it; the reason is given |
| `EXPIRED` | The campaign's `expiryTime` has passed and the car no longer holds it. It stopped the campaign at its expiry, or never had it. Not counted as behind |

<!-- verify: grep -n "checkInsSinceLastPublish < 3" modules/flink/src/main/java/com/cms/telemetry/CheckinReconciler.java -->
Statuses are stored in `cms-{stage}-vehicle-campaign-status` (key `vehicleId` + `CAMPAIGN#<campaignId>`, index
`campaignId-index`); per-model counts are read from that index.

## Actuator commands and decoder manifest versions

FWE refuses a command that names a decoder manifest other than the one it runs. CMS commands name the build that
the car's model pointer (`CURRENT_BUILD`) names, and cars load only that build. After a pointer move, a command to
that model's cars can be refused as out of sync for a short time: up to 60 seconds while the commands Lambda still
holds the old pointer, and until each car has loaded the new build at its next check-ins. A retry after the rollout
succeeds.
<!-- verify: grep -n "60" services/commands/commands_lambda.py | grep -i "cache\|ttl" -->

## Campaign creation refusals

When a feature isn't available or a rule isn't met, CMS refuses the campaign with a code. Expect these when moving
FleetWise campaigns over:

| You send | Refused with |
|---|---|
| FleetWise-only fields `dataDestinationConfigs`, `s3UploadMetadata`, `conditionLanguageVersion`, `fixedWindowPeriodMs`, `dataExtraDimensions` | `FWE_OPTION_UNSUPPORTED` |
| FWE's internal field names `sampleBufferSize`, `minimumSamplePeriodMs`, `afterDurationMs`, `includeActiveDtcs`, `persistAllCollectedData`, `compressCollectedData`, `storeAndForwardConfiguration` | `OPTION_RENAMED` (use the FleetWise name) |
| A `collectionScheme` option at the top level | `OPTION_PLACEMENT` |
| An unknown `custom_function` alias, such as `custom_function('asin', x)` (`custom_function('abs', x)` is accepted) | `CONDITION_FUNCTION_UNSUPPORTED` |
| `custom_function('python', ...)` while `python_custom_functions` is `false`, or with no scripts bucket configured | `FEATURE_PYTHON_FUNCTION` |
| A python call whose prefix isn't `scripts/<name>/`, whose module isn't an identifier, or whose script doesn't exist | `CONDITION_PYTHON_PREFIX`, `CONDITION_PYTHON_MODULE`, `CONDITION_PYTHON_SCRIPT_MISSING` |
| `maxSampleCount` above 1 without the sample lake | `MULTI_SAMPLE_NEEDS_LAKE` |
| `dataPartitions` where `features.store_and_forward` is `false` (it's on here) | `FEATURE_STORE_AND_FORWARD` |
| `diagnosticsMode: SEND_ACTIVE_DTCS` while `include_active_dtcs` is `false`, or without the lake writer; any other value | `FEATURE_INCLUDE_ACTIVE_DTCS`, `ACTIVE_DTCS_NEEDS_LAKE`; `OPTION_VALUE` |
| An OBD-II signal (IDs 1000–1255 or 2000–6095) collected or in a condition while `obd_pids` is `false` | `FEATURE_OBD_PIDS` |
| A SOME/IP signal (IDs 1300–1346) while `someip_collection` is `false` | `FEATURE_SOMEIP_COLLECTION` |
| A `signalsToFetch` entry while `uds_dtc_fetch` is `false`; a `conditionBased` one while `condition_based_fetch` is `false` | `FEATURE_UDS_DTC_FETCH`, `FEATURE_CONDITION_BASED_FETCH` |
| The `request_stored_data_upload` command while `store_and_forward` or `upload_on_request` is `false` | HTTP 400 |
| A store-and-forward campaign assigned to a whole fleet, or as a new vehicle's template, or a fleet set to RUNNING that has one | HTTP 400; assign it per car with `POST /api/v1/campaigns/assign` |
<!-- verify: grep -n '"FEATURE_[A-Z_]*"\|ACTIVE_DTCS_NEEDS_LAKE' services/data_processing/lambda/campaign_validation.py services/data_processing/lambda/data_processing_api.py; grep -n "is not enabled in this deployment" services/commands/commands_lambda.py -->
<!-- verify: git grep -n 'store-and-forward campaigns are assigned through' -- modules/cms_ui/source/handlers/main_api/index.py -->

The last row applies whatever the feature setting: per-car assignment is the path that checks each car's
stored-data cap. The exact messages are listed in [Reference § Refusal messages](#refusal-messages).

## Feature configuration for custom FWE builds

If you run your own FWE build, the switches under `features:` in `deployment/config/fwe_agent.yaml` must match how
the agent was built and what your cars provide: `custom_function_examples`, `named_signal_interface`,
`store_and_forward`, `obd_pids`, `include_active_dtcs`, `uds_dtc_fetch`, `condition_based_fetch`,
`upload_on_request`, `someip_collection`, `someip_commands`, `python_custom_functions`. `named_signal_interface`
follows the agent config's `namedSignalInterface` (interface `NAMED_SIGNAL`). `python_custom_functions` may be left
out (the same as `false`); turning it on needs more than the switch, see
[Python custom functions](#python-custom-functions).

1. Set each switch to `true` or `false` to match your build.
2. Run `python3 deployment/scripts/sync_fwe_agent_config.py` to regenerate the two JSON copies, read by the
   data-processing API and the commands Lambda.
3. Redeploy the API and the Flink processor (it reads the switches when the stack is synthesized). Also redeploy
   the commands stack for `store_and_forward`, `upload_on_request` and `someip_commands`.

Steps and checks: [`docs/deployment-reference.md` § FWE Agent feature switches](deployment-reference.md#fwe-agent-feature-switches-deploymentconfigfwe_agentyaml).
<!-- verify: python3 -c "import yaml;print(list(yaml.safe_load(open('deployment/config/fwe_agent.yaml'))['features']))"; grep -n 'fwe_agent.json' deployment/scripts/sync_fwe_agent_config.py -->

## Last Known State (state templates)

CMS implements FleetWise Last Known State using the agent's own protocol. It's opt-in, live-verified on one staging
car (2026-12-04); see [What was verified](#what-was-verified-and-what-wasnt).

### What you get
- **State templates**: named lists of catalog signals, created and edited through the data-processing API
  (`/state-templates`) and assigned per car (`POST` / `DELETE /state-templates/{name}/assign`). Each assignment
  updates on change or periodically, every 1 second to 24 hours. Up to 20 templates per car (FleetWise's quota) and
  500 signals per template.
  <!-- verify: grep -n "maxTemplatesPerCar\|maxSignalsPerTemplate\|minPeriodMs\|maxPeriodMs" deployment/config/lks.json -->
- **Two built-in templates** go to every FWE car without an assignment: `vehicle-status` (15 signals) and
  `vehicle-location` (3 signals), both every 5 seconds. They're defined in `deployment/config/lks.json` and written
  by `deployment/scripts/seed_lks_builtin_templates.py`.
  <!-- verify: python3 -c "import json;[print(t['name'],len(t['signalIds'])) for t in json.load(open('deployment/config/lks.json'))['builtInTemplates']]" -->
- **Commands** through `POST /api/commands/{vehicleId}` with `command_type: state_template`: Get once
  (`fetch_snapshot`), Watch (`activate`, stopping itself after 1 to 3,600 seconds) and Stop (`deactivate`). A
  command for a template that isn't `HEALTHY` on the car is refused (409).
- **Decoded republish**: every accepted message is decoded and republished on
  `cms/lks/vehicles/{vin}/last_known_state/{templateName}/data` in FleetWise's `LastKnownState` format (signal names,
  car time), with the MQTT 5 user properties `vehicleName` and `stateTemplateName`. FWE's
  `tools/cloud/lks-subscribe.py --iotfleetwise-topic-prefix cms/lks/` reads it unchanged. The prefix is
  `republishTopicPrefix` in `lks.json`.
- **Stored values**: the latest value per signal, kept for `valueRetentionDays` (365) and never overwritten by a
  value with an older car time. `GET /api/v1/vehicles/{vehicleId}/last-known-state` returns the templates and their
  status on the car, the sessions and the values. The vehicle detail route merges these values with campaign values
  (newer wins), and the vehicle page shows them in a Last known state section on the Remote Commands tab.
- **Status per car** for each template, from check-ins, as for campaigns (`HEALTHY`, `OUTDATED`, `PENDING`,
  `MISSING`, `NOT_SENT` with a reason). The API lists the template signals no model's manifest decodes
  (`undecodableSignals`) and, per model, the ones that model can't (`undecodableByModel`). Each car skips the
  signals its manifest lacks; a template with none of its signals in the car's manifest is `NOT_SENT` ("no signal in
  this car's decoder manifest").

### What changes for a FleetWise consumer
- **Topic prefix** `cms/lks/` instead of `$aws/iotfleetwise/`. The rest of the topic, the `LastKnownState` message
  and the two user properties are FleetWise's, except that the deprecated `signal` field (2) is empty: read `signals`.
- **One time per message**, as in FleetWise: when the agent built the message. A value the bus stopped sending goes
  out with a fresh time.
- **No extra dimensions** in this version.
- **Commands** use CMS's REST API instead of AWS IoT commands. FleetWise's `$stateTemplate.name`,
  `$stateTemplate.operation` and `$stateTemplate.deactivateAfterSeconds` become the body fields `stateTemplate`,
  `operation` and `deactivateAfterSeconds` of `POST /api/commands/{vehicleId}` with `command_type: state_template`.
  Operations are `activate`, `deactivate` and `fetch_snapshot` (FleetWise's `fetchSnapshot`). Unlike FleetWise,
  `activate` requires `deactivateAfterSeconds`, from 1 to `watchMaxSeconds` (3,600). There's no open-ended Watch
  (FleetWise's absent or 0 value), so send a new Watch before the last one ends. FleetWise's parameters:
  [Activate and deactivate state data collection](https://docs.aws.amazon.com/iot-fleetwise/latest/developerguide/start-stop-data-ingestion.html).
  <!-- verify: grep -n '"watchMaxSeconds"' deployment/config/lks.json; grep -n "requires deactivateAfterSeconds\|watch_max" services/commands/state_template_command.py -->
- **Built-in templates** that CMS adds to every FWE car (above).
- **A Watch stops when the car's agent restarts**; start it again afterwards.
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
- The agent publishes on `cms/fleetwise/vehicles/{vin}/last_known_states/data`. An IoT rule invokes the ingest
  Lambda (`cms-{stage}-lks-ingest`), which writes `cms-{stage}-lks-vehicle-state` and republishes.
- `CampaignSyncProcessor`, the Flink app that syncs campaigns, sends `StateTemplates` to the car at check-in when
  the car's templates differ from what it should hold, and re-sends them all after a decoder manifest change.
- To turn it on for a stage: deploy the `cms-{stage}-lks` stack (built only with `DEPLOY_LKS=true`), run the
  built-in seed, and set `LKS_SYNC_ENABLED=true` in `deployment/config/{stage}.env`. Steps:
  [`docs/deployment-reference.md` § Last Known State](deployment-reference.md#last-known-state-lks-deployment).

### What was verified, and what wasn't
- Verified on staging on 2026-12-04, one car: both built-ins on the car 19 s after the agent started; 20 Get once
  commands with data latency p50 0.4 s and p95 0.9 s; a 1-minute Watch that stopped on time; the decoded republish
  with both user properties; an older message refused without changing the stored value; templates back on the car
  20 s after an agent restart; an edit reaching the car within about a minute; the refusals (403, 409, 400).
- Not verified live: the re-send after a decoder manifest change (unit-tested only).
- Follow-up check, not a release gate: a soak for zero unexpected messages (`LksUnexpectedData`) started
  2026-12-09, with a Watch every 4 hours; the read is due on or after 2026-12-16.
- A car sends only signals it has values for: a parked staging car reported 2 of `vehicle-status`'s 15 signals.
- `vehicle-location` sent no values on that parked car, and the Watch check ran on a parked car, not during a drive.
- A deleted template stays listed in the car's section, with its last status, until it expires after 30 days.
- An agent restart ends a Watch; the section then says the car's agent restarted.

## Related documentation
- [AWS IoT FleetWise availability change][availability-change]
- [Guidance for Connected Mobility on AWS (product page)][guidance-page]
- [AWS IoT FleetWise Region and feature availability][fleetwise-regions]
- [AWS IoT FleetWise Edge Agent (open source)](https://github.com/aws/aws-iot-fleetwise-edge)
- [CMS README](../README.md)
- CMS Implementation Guide, published with *Guidance for Connected Mobility on AWS* in the AWS Solutions Library.

## Reference

Detail for the sections above.

### Sample lake

<!-- verify: grep -n 'retention_days: 730\|late_upload_threshold_seconds: 900' deployment/config/fwe_lake.yaml -->
- Off by default. Deploy the lake with `DEPLOY_FWE_LAKE=true` and its writer app (`cms-{stage}-fwe-lake-writer`)
  with `DEPLOY_FWE_LAKE_WRITER=true`. Athena workgroup `cms-{stage}-fwe-lake`.
- Deployed and live-verified on staging on 2026-12-06. A follow-up check, not a release gate, re-reads the Iceberg
  table optimizers' runs on 2026-12-09.
- Store-and-forward resends can be stored twice. Readers that need exact counts remove duplicates on
  `(vehicle_id, campaign_sync_id, collection_event_id, signal_id, sample_time)`, as ADP's hourly rollup does.
- Separately from the lake, current values (map, vehicle page, agents) only move forward in car time, and uploads
  collected more than 900 s before they arrive stay off the live path.
- `active_dtc_snapshots` columns: `vehicle_id`, `vin`, `snapshot_time`, `received_time`, `active_dtc_codes`,
  `campaign_sync_id`, `campaign_name`, `decoder_sync_id`, `writer_version`. A cleared-codes row has an empty
  `active_dtc_codes`; the writer infers it from the next upload of the same campaign that carries no codes.

### OBD-II on simulated cars

- The agent finds the simulated OBD ECU at `0x18DAF110` (29-bit CAN) and polls it every 5 seconds.
- It answers mode 01 for nine signals: coolant temperature, engine speed, vehicle speed, intake air temperature,
  throttle position, fuel level, control module voltage, ambient air temperature and hybrid battery remaining
  (`Vehicle.OBD.*`), each only for the powertrains that have it. Engine load (PID 04) is in the catalog and
  manifests for real cars, but the simulator doesn't produce it.
- It answers mode 03 (stored DTCs) for the Include active DTCs option.
  <!-- verify: grep -n 'PidSpec(0x' services/simulation/obd_pids.py | wc -l  # expect 9 -->
  <!-- verify: python3 -c "import json;print(len(json.load(open('deployment/config/obd/obd_default_block.json'))['signals']))"  # expect 238 -->

### Manifest content

- Always kept, whatever the powertrain (`alwaysKeep` in `deployment/config/fwe_model_manifests.yaml`): IDs 300–324
  (fault and status signals and `Vehicle.MultiRisingEdgeTrigger`), 901–909 (the DTC signals the generator adds),
  1300–1350 (SOME/IP and the upload request signal) and 1500–1531 (body-command actuators). A model's
  `dropSignals` still removes them; `keepSignals` keeps a signal its profile would drop.
- OBD rows are kept when the default OBD block lists the model's powertrain for that signal.
- Builds are stored at `fwe-manifests/<name>/<hash12>.bin` in the Flink JAR bucket, with a snapshot item
  `DECODER#<name>@<hash12>#1` / `MANIFEST`.
  <!-- verify: grep -n -A5 '^alwaysKeep:' deployment/config/fwe_model_manifests.yaml -->

### Store and forward

**Verified** on a staging car on 2026-12-08 with simulated drives and a park: nothing uploaded live while the car
drove; stored records arrived after it stopped, once the upload condition was true, with the times they were
collected; after an edit, only records collected under the new version arrived; and a partition whose upload
condition was a door unlock sent nothing until the door was unlocked, then sent its stored records.

**To turn it off:**
1. Delete every campaign row that has `collectionScheme.dataPartitions`, templates and suspended rows included.
   Don't suspend them instead: resuming changes only the status, which isn't feature-checked, so a suspended row
   could be resumed while the feature is off.
2. Set `features.store_and_forward: false` and run `python3 deployment/scripts/sync_fwe_agent_config.py`.
3. Redeploy the API, then the processor, then the commands stack (see
   [Feature configuration for custom FWE builds](#feature-configuration-for-custom-fwe-builds)).

New campaigns with partitions are then refused (`FEATURE_STORE_AND_FORWARD`). A store-and-forward row left in place
is marked `INVALID` by the processor and no longer sent, and cars delete the data it stored and hadn't uploaded.

### Store-and-forward partition fields

- `collectionScheme.dataPartitions`: 1 to 20 entries, each
  `{id, storageOptions: {storageLocation, maximumSize: {unit: MB|GB, value}, minimumTimeToLive: {unit: HOURS|DAYS|WEEKS, value}}, uploadOptions: {expression}}`.
- `id` and `storageLocation` match `[A-Za-z0-9_-]{1,64}` and are unique.
- The campaign's name must match `[A-Za-z0-9][A-Za-z0-9_.:-]*` (`PARTITION_NAME_INVALID`).
- `uploadOptions.expression` is required (`PARTITION_UPLOAD_MISSING`). Without one, FWE forwards a partition only
  through IoT Jobs, which CMS's agent is built without, so its data would never arrive.
- Minimum time to live at most 30 days (`PARTITION_TTL`).
- Maximum size below 2^32 bytes (about 4.3 GB), at most the per-partition cap (default 100 MB), and all partitions
  of all store-and-forward campaigns on one car together at most the per-car cap (default 500 MB). The per-car cap
  is checked for each target car on create, edit and assign (`PARTITION_SIZE`, `PARTITION_CAR_SIZE`).
  <!-- verify: git grep -n "max_partition_bytes: 104857600\|max_car_bytes: 524288000\|max_time_to_live_seconds: 2592000" -- deployment/config/fwe_agent.yaml -->
- **Send rate on simulated agents**: stored records are sent from an allowance of 10, refilled at most once a second
  (FWE's default is 100). There's one allowance per car, shared by every store-and-forward campaign on it, so
  records arrive in bursts: any 1-second window can hold up to 20 sends, and any k-second window at most 10 × (k + 1).
  <!-- verify: git grep -n 'forwardMaxTokens' -- services/simulation/Dockerfile.fwe -->
  <!-- verify: git grep -n 'forwardTokenRefillsPerSecond": 10' -- services/simulation/Dockerfile.fwe -->
  <!-- the refill rule is FWE v1.3.5 (d5933ee25f09) src/snf/RateLimiter.cpp:41-51; one limiter per agent: IoTFleetWiseEngine.cpp:731-737 -->

### Refusal messages

These are the data-processing API's messages. Where the Flink processor checks the same rule, its message can be
worded differently.

- `FWE_OPTION_UNSUPPORTED`: "`<key>: this option is not supported`" at the top level, "`collectionScheme.<key>: not supported`" inside the scheme.
- `OPTION_RENAMED`: "use the FleetWise field name instead (see docs)".
- `OPTION_PLACEMENT`: "`<key>: this option belongs inside collectionScheme, not at the top level`".
- `CONDITION_FUNCTION_UNSUPPORTED`: "custom_function('asin') is not a known function".
- `FEATURE_PYTHON_FUNCTION`: "conditionExpression: python custom functions are not enabled in this deployment's FWE agent (feature python_custom_functions)"; in a partition upload condition it starts with `dataPartitions[<n>] ('<id>') uploadOptions` instead, and in a fetch condition it is "signalsToFetch[<n>]: python custom functions are not enabled in this deployment's FWE agent (feature python_custom_functions is off)". With no scripts bucket configured in the API's environment: "no campaign scripts bucket (or its owner) is configured".
- `CONDITION_PYTHON_PREFIX`: "conditionExpression: python script prefix '<prefix>' must look like 'scripts/<name>/' (lower-case letters, digits and '-')".
- `CONDITION_PYTHON_MODULE`: "conditionExpression: python module '<module>' must be a Python identifier of at most 64 characters".
- `CONDITION_PYTHON_SCRIPT_MISSING`: "python script scripts/<name>/<module>.py does not exist in the campaign scripts bucket".
- `CONDITION_ARITY` for python: "custom_function('python') requires a script prefix" (or "a module name"), "... must be a string", or "takes at most 8 arguments after the module". `CONDITION_TYPE`: "custom_function('python') arguments must be numeric or boolean".
<!-- verify: grep -n '"FEATURE_PYTHON_FUNCTION"\|"CONDITION_PYTHON_' -A3 services/data_processing/lambda/condition_grammar.py services/data_processing/lambda/campaign_validation.py services/data_processing/lambda/campaign_scripts.py -->
- `MULTI_SAMPLE_NEEDS_LAKE`: "this deployment does not store multi-sample uploads".
- `FEATURE_STORE_AND_FORWARD`: "collectionScheme.dataPartitions: this deployment's FWE agent isn't built with store and forward (feature store_and_forward)".
- `OPTION_VALUE` for `diagnosticsMode`: "must be OFF or SEND_ACTIVE_DTCS".
- `FEATURE_CONDITION_BASED_FETCH`: "signalsToFetch[<n>]: condition-based fetch is not enabled in this deployment's FWE agent (feature condition_based_fetch is off)".
- `request_stored_data_upload`: "request_stored_data_upload is not enabled in this deployment's FWE agent (feature upload_on_request)", or `store_and_forward` in place of `upload_on_request`.
- Store-and-forward on a fleet assign (`POST /api/v1/fleet-campaigns/assign`), on vehicle creation from a template
  (`POST /api/v1/vehicles` with `campaignTemplateRef`) or on `POST /api/v1/fleet-campaigns/status` to RUNNING:
  "store-and-forward campaigns are assigned through /api/v1/campaigns/assign, which checks each car's stored-data cap".

[availability-change]: https://docs.aws.amazon.com/iot-fleetwise/latest/developerguide/iotfleetwise-availability-change.html
[guidance-page]: https://aws.amazon.com/solutions/guidance/connected-mobility-on-aws/
[fleetwise-regions]: https://docs.aws.amazon.com/iot-fleetwise/latest/developerguide/fleetwise-regions.html
