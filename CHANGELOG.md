# Changelog

All notable changes to this project will be documented in this file.

The format is based on [Keep a Changelog](https://keepachangelog.com/en/1.1.0/),
and this project adheres to [Semantic Versioning](https://semver.org/spec/v2.0.0.html).

## v0.6.2 — 2026-12-24

### Upgrading

- **Run `make init` from the repository root after you pull.** The new `shared/` directory holds the platform
  contract and its tools, and every synth refuses while it's empty. In a git checkout with submodules, `make init`
  checks out `shared/` at its pinned commit. In a copy from GitHub, `shared/` is plain files and `make init` only
  checks that they're there.
- **Deploy `cms-<stage>-ui` before the stacks that now read its SSM keys.** Core stacks write their runtime values
  under `/platform/<stage>/*` in SSM Parameter Store, and some stacks read them there instead of importing a
  CloudFormation export: `cms-<stage>-data-processing`, `-simulation`, `-commands`, `-ws-fanout`,
  `-eval-user`, `-subscriptions` and `cms-<stage>-ota` read the user pool, app client or WebSocket keys that the UI stack writes.
  A reader deployed before the UI stack fails because the parameter doesn't exist. `make deploy-all` (and
  `make deploy` run through all five phases) already deploys the UI stack in the first phase and the readers after
  it. If you deploy stacks one at a time, run `make phase1` first. The exports stay in place, so stacks that still
  import them keep working. To check the keys afterwards (read-only):
  `LIVE_TESTS=1 deployment/.venv/bin/python scripts/platform_contract_live_check.py --stage <stage> --region <region>`.
- **`make deploy-all` and `make deploy` now end by creating a demo fleet** (below) on any stage, including one you
  upgrade. Pass `FIRST_RUN_FLEET=0` to skip it; on a production deployment, skip it and disable
  `FleetManager@example.com`.
- **Move the campaign sync app to this release's Flink JAR.** Campaign start and expiry times, the `EXPIRED` sync
  status and Python conditions need the new code in `cms-<stage>-flink-campaign-sync-processor`, which the
  `cms-<stage>-fleetwise` stack deploys. On a stage with a Flink code pins file, follow "Change an app's code" in
  [`docs/deployment-reference.md`](docs/deployment-reference.md#flink-code-pins): build the JAR, upload it to the
  app's key, set the app's `version` and `md5` in the file, stop the app with a snapshot, then
  `FLINK_ALLOW_CODE_CHANGE=cms-<stage>-flink-campaign-sync-processor make deploy-fleetwise DEPLOYMENT_STAGE=<stage>`
  and start the app from the snapshot. Deploy `make data-processing` too, which validates the new campaign fields,
  and `make phase1` for the console's schedule fields.
- **To use Python custom functions on existing cars**, follow "Turning it on" in
  [`docs/migrating-from-fleetwise.md`](docs/migrating-from-fleetwise.md#python-custom-functions), in its order: set
  `CAMPAIGN_SCRIPTS_UPLOADER_ARNS` in `deployment/config/<stage>.env`, deploy the fleetwise stack (it creates the
  scripts bucket), add the scripts role alias to the car device policy with `sim_device_policy.py --publish-scoped`
  (dry run, `--apply`, then `--check --expect-narrow`), redeploy `cms-<stage>-device-policy-check` if you run it,
  then deploy the simulation stack. `features.python_custom_functions` ships `true`. If a stage's cars run an agent
  without MicroPython, set it `false`, run `python3 deployment/scripts/sync_fwe_agent_config.py`, and deploy data-processing
  and fleetwise again.
- **Update the seatbelt rule on an existing event catalog.** `make seed-event-catalog` never changes an existing
  row, so run `deployment/.venv/bin/python deployment/scripts/align_event_catalog_signals.py --stage <stage>
  --region <region> --event safety.seatbelt_unfastened`, check the dry run, then add `--apply`. Deploy
  `make data-processing` as well: it uploads the Meridian transform manifest, which now carries
  `seatbelt_violation` and the EV rule fields (below). The OEM telemetry processor reads the new manifest within
  5 minutes, without a restart.
  <!-- verify: grep -n '300_000; // 5 min TTL' modules/flink/src/main/java/com/cms/telemetry/OEMTelemetryProcessor.java; grep -n '"manifest_version"' services/data_processing/manifests/meridian-ev-transform.json -->
- **If you deploy the OEM connector, redeploy it** (`make deploy-connector-oem1`): the bulk enroll check below needs
  its new read permission on the vehicles and fleet-enrollment indexes.
- **Optional: fill the new vehicle attributes on existing rows.** `deployment/scripts/backfill_vehicle_attributes.py
  --stage <stage> --region <region>` prints what it would write for the Meridian models and demo cars; add
  `--apply` to write. It sets only fields that are empty.
- **The simulation images are published as `v0.6.2`**, and `make deploy-simulation` pulls that tag. Both images
  are rebuilt: `cms-fwe-agent` now has MicroPython, and `cms-sim-service` sends `seatbelt_violation`. FleetWise
  Edge agents started before the deploy keep the old image until you stop and start them; the
  `StaleRevisionAgentCount` metric counts them.

### Added

- **Campaign start and expiry times.** `POST` and `PUT /api/v1/campaigns` take optional `startTime` and
  `expiryTime`, with FleetWise's meaning (seconds since the epoch, or an ISO 8601 time with a UTC offset). The car
  enables the collection scheme at its start and disables it at its expiry. An expired campaign can't be assigned,
  and `GET /api/v1/campaigns` returns `scheduleState` (`SCHEDULED`, `RUNNING`, `EXPIRED` or `INVALID`). A car that
  dropped an expired campaign reads the new sync status `EXPIRED` instead of `MISSING`; it isn't counted as behind.
  The web console's campaign wizard has start and expiry fields, and the campaign list has a Schedule column
  ([`docs/migrating-from-fleetwise.md`](docs/migrating-from-fleetwise.md#start-and-expiry-times)).
- **Python custom functions in campaign conditions:**
  `custom_function('python', 'scripts/<name>/', '<module>', ...)`, which the agent downloads from S3 and runs with
  MicroPython. Scripts go in a new bucket, `cms-<stage>-campaign-scripts-<region>-<account>`, through
  `deployment/scripts/upload_campaign_script.py`. Only the IAM principals named in `CAMPAIGN_SCRIPTS_UPLOADER_ARNS`
  can upload, and a script can't be overwritten. The API refuses a campaign whose script doesn't exist, and
  `features.python_custom_functions` in `deployment/config/fwe_agent.yaml` turns the function on or off. A call takes
  up to 8 arguments; a script is at most 64 KiB. Python runs on the simulated cars' agent only
  ([`docs/migrating-from-fleetwise.md`](docs/migrating-from-fleetwise.md#python-custom-functions)).
  <!-- verify: grep -n "_PYTHON_MAX_ARGS: int = 8" services/data_processing/lambda/condition_grammar.py; grep -n "MAX_BYTES = 64 \* 1024" deployment/scripts/upload_campaign_script.py -->
- **A first-run fleet.** The deploy's last phase (`make seed-first-run-fleet`) creates `Getting Started Fleet`
  with 3 enrolled Meridian cars (an EV, a gasoline car and a diesel), a fleet location and one driver per car, and
  adds the fleet to `FleetManager@example.com`. Before, the demo user signed in to an empty console. Re-running it
  changes nothing, and `FIRST_RUN_FLEET=0` skips it. The user stays `fleet-operator`.
  <!-- verify: grep -c '^    ("MRDN' deployment/scripts/seed_first_run_fleet.py -->
- **Vehicle attributes.** `GET /api/v1/vehicle-attributes/catalogue` lists the attributes the platform knows
  (identity, model, build and operational facts) and how many cars have each. `GET /api/v1/vehicles/{id}/attributes`
  returns one car's resolved attributes, scoped to the caller's fleets. `platform-admin` can write them with
  `PATCH /api/v1/vehicles/{id}/attributes` and `POST /api/v1/vehicle-attributes/imports`. Changes put a
  `vehicle-attributes-changed` event on the default EventBridge bus. A daily job at 06:00 UTC counts coverage, and
  the alarm `cms-<stage>-vehicle-attributes-owner-type-ambiguous` fires on an owner value that looks like
  `oem-owner` but isn't exactly it. Model rows gain `bodyType`, `batteryCapacityKwh` and trims.
  <!-- verify: grep -n 'Schedule.cron(minute="0", hour="6")' deployment/stacks/storage_stack.py -->
- **Runtime values in SSM.** Core stacks write their runtime values (user pool and app clients, API URLs, table
  names, streams, MSK and Flink values) under `/platform/<stage>/*` in SSM Parameter Store.
- [`docs/getting-started-console.md`](docs/getting-started-console.md): a first session after deploying, from
  sign-in through driving a simulated car to stopping it.

### Changed

- **`make deploy` offers the five `deploy-all` phases** (Foundation, Streaming, Seeds, Services, Finish) one at a
  time and asks before each next one. Run it again and start at a later phase to continue. Before, it offered the
  older phase list.
- **The retired default vehicle model `CMS-FLEET-MODEL` is gone from the code.** The diagnostic-fault and
  edge-interface signal seeders write each model's partition instead of the retired baseline partition, and the
  Java modules, both web frontends and the main API no longer name it. A test fails on any file outside an
  allowlist that names it. The upgrade guide and this changelog still do.
- **The console's mock data uses Meridian names** in place of the old engineering ones: model and ECU-config names
  (mock vehicle models and ECUs), the mock platform (`MERIDIAN-EV1`) and its ECU part families, the R&D fleet's
  name, and the data-products screens' mock model labels (`Meridian Windrose`, `Mistral`, `Sirocco`, `Azimuth`).
- **The README is shorter.** Interactive and clean-deploy options and the quick console checks moved to
  [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md#quick-checks), and the README points to the getting-started guide.
- **The Connected Services portal's sign-in notice** says most screens show live data and names the sections whose
  screens still show sample data. It used to say every screen was sample data.
- **Fleet UI dependencies** updated for runtime advisories and pinned: `maplibre-gl` 5.24.2, `react-map-gl` 8.1.3,
  `react-router-dom` 7.18.7, `lodash` 4.18.1, `uuid` 11.1.1 and the AWS SDK for JavaScript 3.1191.0.

### Fixed

- **`/simulation/list` lists every running simulation**, newest first. It read one 50-row Scan page, so a running
  run could be missing and had no Stop button. It now reads every page and keeps all running runs plus the newest
  50 others; for a non-admin it filters to the caller's fleets before it trims the history.
  <!-- verify: grep -n '^_LIST_HISTORY_LIMIT =' services/simulation/lambda/simulation_lambda.py -->
- **The safety-event location map shows its basemap.** It used a Location Service v2 style whose tiles the
  signed-in role can't read, so the map was blank. It now uses the same map configuration as the fleet and trip
  maps.
- **OEM connector bulk enroll refuses a vehicle already in another fleet** (409, with `conflicting_vins`), before
  it calls the OEM or writes anything, and it fails closed (503) if the check can't run. Bulk unenroll now needs
  the caller's fleet on every vehicle row a VIN has
  ([`docs/runbooks/oem1-fleet-lifecycle.md`](docs/runbooks/oem1-fleet-lifecycle.md)).
- **Fleet lookup for a vehicle in two fleets is deterministic.** `resolve_vins_to_fleets`, used by the simulation,
  commands, subscription records and OEM connector admin functions, read the first item of one query, so an
  authorization check could pass on one call and fail on the next. It now reads every row and returns the lowest
  fleet ID.
- **The seatbelt rule reads violation polarity only.** `safety.seatbelt_unfastened` read `seatbelt`, which is 1
  when fastened on MQTT cars and 1 when unbelted on FleetWise Edge cars. It now reads `seatbelt_violation`
  (1 = unbelted), which the MQTT simulator and the Meridian transform manifest send. FleetWise Edge cars don't send
  it yet, so the rule doesn't fire for them.
- **Six EV catalog rules fire for Meridian cars sent through the OEM path.** The Meridian transform manifest now
  carries the fields brake system fault, low brake fluid, EV battery thermal event, washer fluid low, airbag warning
  and lane departure read, plus `lateralAcceleration`.
- **The OTA wire proto matches the SDV OTA extension's** (`OtaStatus.self_test`, field 9). The Flink copy and
  `services/ota/ota_pb2.py` were one field behind, so `mvn test` failed next to an SDV checkout. The status app
  decodes a status with the field set and ignores it; signed wave authorizations are byte-for-byte unchanged.

### Security

- **The vehicle detail and list routes no longer return owner attributes** (in-service and purchase dates,
  purchase price, insurance premium, and `attributes` keys the console doesn't read) to callers other than
  `platform-admin`, and the list can't be sorted on them.
- **Python isn't available on OTA-enrolled cars:** their agent image doesn't have MicroPython. On those cars
  scripts would run beside the ECU security-access secrets and the OTA installer, so don't turn the script engine on
  for them until CVE-2026-1998 is fixed (MicroPython v1.28.0 or a backport). Every car can read every script, so treat the uploader list as trusted with code on every car ([`docs/migrating-from-fleetwise.md`](docs/migrating-from-fleetwise.md#python-custom-functions)).

## v0.6.1 — 2026-12-22

### Upgrading

- **The trips table's new index needs its own deploy before the web console's.** On a stage with data, deploy
  `cms-<stage>-storage` first, wait until `vehicleId-tripTotals-index` is `ACTIVE`, then deploy `cms-<stage>-ui`.
  A plain `make phase1` deploys both together, and the dashboard refresher fails until the index is ready
  ([`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md), "A new index on an existing table needs two deploys"). A new stage
  needs one deploy.
- **The first deploy of `cms-<stage>-telemetry-integration` permanently deletes raw backup objects older than 90
  days.** The bucket isn't versioned. Copy anything you want to keep from `raw-telemetry/` and `fw-raw-telemetry/`
  first.
- **Each Managed Flink app on the Flink JAR bucket now runs the JAR object its pins entry names**, from
  `deployment/config/flink_code_pins/<stage>-<region>.json` (key and S3 object version per app). Before, every app's
  template named the shared key with no version, so a CloudFormation update of any app moved it to that key's newest
  JAR. An existing deployment records its file once from what its apps run:
  `make flink-code-pins-record DEPLOYMENT_STAGE=<stage> WRITE=1`. The first `cms-<stage>-flink`,
  `cms-<stage>-fleetwise` and `cms-<stage>-ota` deploy after that updates every app in the stack (same code, one
  restart each); stop each app with a snapshot first and start it from that snapshot after. A new deployment has no
  file and runs unpinned until you record one. A stage without the opt-in OTA stack records no OTA apps, and the
  OTA stack stays unpinned. After a later `make deploy-ota`, re-run the full
  `make flink-code-pins-record DEPLOYMENT_STAGE=<stage> WRITE=1`
  (entries for apps already pinned come out the same); the next `deploy-ota` then restarts both OTA apps once with
  the same code. `make phase4`, `deploy-flink`, `deploy-fleetwise` and `deploy-ota`
  now synthesize first and run `scripts/flink_code_check.py`, which refuses a deploy that would change an app's code
  unless `FLINK_ALLOW_CODE_CHANGE=<app>,...` names it ([`docs/deployment-reference.md`](docs/deployment-reference.md),
  "Flink code pins").
  <!-- verify: cd deployment && .venv/bin/python -m pytest stacks/tests/test_flink_code_pins.py scripts/test_flink_code_check.py scripts/test_cdk_deploy_flink_checked.py -q -->
- **Re-attach the critical-event car campaigns** so cars get the shorter P0 trigger interval (below):
  `make critical-campaigns DEPLOYMENT_STAGE=<stage> AWS_REGION=<region> ALL_FWE_CARS=1 APPLY=1`, dry run first. It
  updates the crash, tire blowout, severe vibration and engine-stalled rows; cars load them at their next check-in.
  `ALL_FWE_CARS=1` refuses a fleet of more than 500 FleetWise Edge cars: the dry run prints the count, then add
  `MAX_CARS=<count>` to both runs (or name cars with `VINS="..."` in batches). A re-run writes only what changed.
- **The simulation images are published as `v0.6.1`**, and `make deploy-simulation` pulls that tag. Only
  `cms-sim-service` changed (`--ce-onset-s`, below); `cms-fwe-agent:v0.6.1` is the `v0.6.0` image under a new tag,
  so running FleetWise Edge agents need no restart.

### Fixed

- **P0 car triggers fire in a drive's first seconds.** FleetWise Edge fires no trigger for a campaign's
  `minimumIntervalMs` after it loads the car's campaigns, which happens at every agent start and campaign change. P0
  car campaigns used the rule's history as the interval, so a tire blowout or engine stall early in a drive waited up
  to 9 s and severe vibration up to 30 s. They now compile at 1000 ms, and the compiler refuses more than 2000
  (`P0_TRIGGER_INTERVAL_INVALID`). A campaign still triggers at most once a second and never while its upload is
  collecting. A campaign change while an upload is collecting still drops that upload on the car
  ([`docs/tech.md`](docs/tech.md) F8).
  <!-- verify: grep -n "^P0_MAX_TRIGGER_INTERVAL_MS =\|^MIN_TRIGGER_INTERVAL_MS =" deployment/scripts/compile_critical_campaigns.py -->
- **The simulator's telemetry log line says mph.** It printed the speed in mph with a km/h label. The decoded
  signal (66, km/h) was already right.
- **New simulator option `--ce-onset-s`** (`ce_onset_s` on the simulation API's `/start`, 0-300 s) moves the fault
  onset of the crash and stage 2b presets, which start after 30 s of driving by default. The onset is logged
  (`critical scenario <preset> onset at car time <ms>`).

- **The Flink stack's JAR upload no longer deletes other JARs.** `FlinkJarDeployment` ran with `prune=True`, which put
  delete markers on every other key under `jars/`, including per-app keys live apps ran. It now runs with
  `prune=False`.
  <!-- verify: grep -n "prune=False" deployment/stacks/flink_stack.py -->

- **Every alarm in `cms-<stage>-flink`, `cms-<stage>-ota` and the OEM1 `ConnectorStack` now notifies a topic.** The
  six legacy Flink `-down` and two `-idle` alarms and the three OEM1 connector alarms had no action, so a failing
  `fw-telemetry-processor` or `simulator-preprocessor` emailed nobody. They now notify `cms-<stage>-flink-alarms`. The
  Flink stack exports that topic's ARN as `cms-<stage>-flink-alarms-topic-arn` and the connector stack imports it, so
  deploy `cms-<stage>-flink` before `ConnectorStack`. Four apps also keep their `-down-new` alarm, so a failing one of
  those emails twice.
  <!-- verify: cd deployment && .venv/bin/python -m pytest stacks/tests/test_alarm_actions_everywhere.py -q -->
- **New `cms-<stage>-flink-critical-event-engine-down` alarm.** It fires when the engine's `downtime` is above 0, or
  when it publishes no metrics, for 5 minutes in a row, so it also fires for a stopped engine. A deploy that stops the
  engine for more than 5 minutes emails once.
- **The OTA Flink apps write CloudWatch logs** to `/aws/kinesis-analytics/cms-<stage>-ota-sync` and `-ota-status`
  (kept 30 days, deleted with the stack). Each app's role can write only to its own group. The first deploy that adds
  the logging restarts both OTA apps once; to control the restart, stop each app with a snapshot first and start it
  from that snapshot after the deploy.
  <!-- verify: grep -n 'def flink_log_group_name\|FLINK_LOG_RETENTION =' deployment/stacks/ota_stack.py -->
- **The dashboard figures refresher no longer scans the whole trips table.** It ran every 15 minutes and was billed
  the full item, about 3 KB a trip, so it used about 523K read units a run (about $190 a month on staging). It now
  makes one Query per vehicle on a thin index, `vehicleId-tripTotals-index`, which holds only the 3 fields the totals
  use. Staging dropped to about 25K read units a run, about $8 a month. Its role can't scan trips any more. The
  dashboard's all-fleets trip total no longer counts trips whose vehicle has no vehicle record.
  <!-- verify: grep -n 'TRIPS_TOTALS_INDEX\b\|TRIPS_TOTALS_ATTRIBUTES =' deployment/stacks/_trips_indexes.py -->
- **The telemetry backup bucket stops growing.** `raw-telemetry/` and `fw-raw-telemetry/` objects now expire after 90
  days; `table-exports/` is kept. Objects are about 2 KB, so they expire rather than move to a cheaper storage class,
  which bills a 128 KB minimum per object.
  <!-- verify: grep -n 'TELEMETRY_BACKUP_RETENTION_DAYS =' deployment/stacks/telemetry_integration_stack.py -->
- **MQTT Direct backup objects land under real date folders.** The IoT rule's S3 key used `timestamp("yyyy")`, which
  wrote the epoch milliseconds into every `year=`, `month=`, `day=` and `hour=` folder. It now uses `parse_time`, so
  keys read `raw-telemetry/year=2026/month=12/day=21/hour=15/...`. Older epoch-named folders expire under the 90-day
  rule.
- **`cms-ui-vitest` failed in CI:** the bundle hygiene test's `vite build` ran out of Node's default heap on the
  runner. The test now runs in its own job, `cms-ui-bundle-hygiene`, and gives the build a 4096 MB heap. A stray `}`
  in the fleet UI's `App.css` is gone, and a test in each UI module fails on any esbuild CSS warning.

- **`make flink-code-pins-record` records apps whose JAR was a multipart upload.** The Flink stack uploads the JAR
  that way, so on a new stage, or a stage upgraded from v0.6.0, the version an app runs has a multipart ETag, which
  isn't an MD5, and the script refused those apps. It now downloads and hashes up to 20 of the key's versions (the
  ones another app runs first, then newest first) to find the app's bytes.
  `scripts/flink_code_check.py` compares the same way, so an unpinned app whose bytes are unchanged isn't refused.
- **`make phase3b` loads the stage env file and the Federate credentials** before `cdk deploy`, as `phase4` does.
  Without them the sign-in provisioning check failed synth on a stage with Federate sign-in.

### Added

- **Daily device policy check, `cms-<stage>-device-policy-check`** (`make deploy-device-policy-check`, owner Region
  only, not in `deploy-all`). A Lambda runs `sim_device_policy.py --check --expect-narrow` checks (a) and (b) at
  06:17 UTC. Two alarms send to an encrypted SNS topic: the check failed or errored, or it did not run in 26 h.
  `DEVICE_POLICY_ALARM_EMAIL` subscribes an address. Redeploy it with any `iot_device_policy.py` change.
  [`docs/deployment-reference.md`](docs/deployment-reference.md) § Daily device policy check.

### Security

- **Correction to v0.6.0's "connect only as its own car".** That holds only for a certificate holding only
  `CMS-Vehicle-IoT-Policy-Scoped`, after the narrowing (upgrade sub-step 5.2.7 or the first v0.6.0 mint).
  Certificates v0.4.x minted onto `CMS-Vehicle-IoT-Policy` can still connect with any client ID (`client/*`), and
  `sim_device_policy.py --check` doesn't look at them. [`docs/upgrading-to-v0.6.0.md`](docs/upgrading-to-v0.6.0.md)
  5.2.7 shows how to list them.
- **`attach_critical_campaigns.py --rollback` refuses a run record whose UPDATE before-image has an owner other
  than `oem`** (absent, empty or `fleet:<id>`). Before, a forged record could set a `cms-critical-*` row's owner to a
  fleet, whose operators could then change that OEM trigger, or remove the owner.
- **`attach_critical_campaigns.py` refuses, before any write, a row to write that has no non-empty `owner`,** whatever
  the caller.
- **`sim_device_policy.py --check --expect-narrow` fails on any drift** of the scoped policy's default version from
  this commit's `render_device_policy`, and counts wildcard actions (`iot:Conn*`, `i*`), `NotAction` and a changed
  `Condition` as granting connect. `--check` and `--publish-scoped` now refuse an empty stored-key set, and check (c)
  fails when it sees no `-sim*` client in the window; `--allow-empty` is for a stage with no simulated cars.

### Documentation

- `docs/upgrading-to-v0.6.0.md`: the device-policy undo (5.2.7) now says what it costs: it reopens `-sim*` client
  IDs for every certificate and drops the OTA `iot:AssumeRoleWithCertificate` grant and the `.../ota/offer` publish
  Deny until the next v0.6.0 mint. Prefer `--sweep --apply`. The re-sync (5.2.3) adds the `--phase scrub` run and
  the minimum permissions. The upgrade role table notes that its certificates-table `Scan` can read unscrubbed key
  material.
- `docs/deployment-reference.md`: a compromise rotation must set the old certificate INACTIVE before the next
  `sim_device_policy.py --sweep`, which gives the sim policy to every ACTIVE certificate a stored-key row names.

## v0.6.0 — 2026-12-21

### Upgrading

- **Deployments upgrading from v0.5.x must migrate their data in one ordered sequence:**
  [`docs/upgrading-to-v0.6.0.md`](docs/upgrading-to-v0.6.0.md). It covers the VSS 6.1 signal-name, signal-ID and
  unit changes and the retirement of `CMS-FLEET-MODEL` (cars move to the seven Meridian models' own decoder
  manifests), with a rollback per step. Fresh deploys need none of it.
- **Install the pinned `cdk` CLI and set the stage's owner Region before the first v0.6.0 deploy.** Every CDK
  target refuses a `cdk` CLI other than the one in `deployment/cdk-cli-version.txt` (2.1126.0:
  `npm install -g aws-cdk@2.1126.0`) or a `deployment/.venv` off the pins (`make install`). A v0.5.x stage's
  `cms-<stage>-ui-waf` and `cms-<stage>-ui-analytics` have no owner lock, so `make stage-owner-check` (first in
  `make deploy-all`) refuses until `CMS_STAGE_OWNER_REGION` names the stage's primary Region in `config/<stage>.env`.
  ([`docs/upgrading-to-v0.6.0.md`](docs/upgrading-to-v0.6.0.md) § Before you start.)
- **Deploy `cms-<stage>-flink` before `cms-<stage>-storage` when upgrading a running stage.** The unused S3
  `DatalakeBucket` is gone from the storage stack, with its exports and the Flink role's write grant on it. The
  v0.5.x Flink stack imports one of those exports, so `make phase4` must run before `make phase1` (or `make
  deploy-all`); otherwise the storage update fails on an export in use. The retained bucket stays in the account;
  delete it by hand if you like. That `phase4` restarts `telemetry-enhanced-final` (one environment key gone); the guide
  re-pins it to its pre-upgrade JAR. Fresh deploys are unaffected.
  ([`docs/upgrading-to-v0.6.0.md`](docs/upgrading-to-v0.6.0.md) Step 5.)
- **The web UI's provider sign-in button is now two deploy settings,** `CMS_UI_SIGN_IN_LABEL` and
  `CMS_UI_IDENTITY_PROVIDER` (`docs/DEPLOYMENT.md` § CMS UI sign-in button). Unset, the button reads "Sign in with
  single sign-on" and the Hosted UI shows its own choice of sign-in. A deployment that relied on the button going
  straight to its federated provider sets both in `config/<stage>.env`, then runs
  `make regenerate-runtime-config` before `make ui-quick-deploy` (or `make phase1`, which does both).
- **Existing geofences must be migrated once, and fence checking turned on.** v0.6.0 evaluates fences in the
  critical-event engine and reads only the new fence format. From the `make phase4` that removes the old geofence
  processor, no fence is checked until the migration finishes and the fence rules are on. Run
  `deployment/scripts/migrate_geofences_v2.py` (dry run, table backup, `--apply`) straight after `make phase1`, then
  set `GEOFENCES_WRITE_POLICY=true` in `config/<stage>.env` and run `make phase1` again so only the commands API can
  write fences. The fence rules ship off, like every critical event: turn on `critical_event.geofence_exit` (and any
  other fence rule you use) with `seed_critical_events.py --apply --enable`. Each old fence becomes a circle with one
  exit rule. Fresh deploys are unaffected. ([`docs/upgrading-to-v0.6.0.md`](docs/upgrading-to-v0.6.0.md) Step 5.)
- **Deploy `cms-<stage>-ui` before the Connected Services portal.** On a stage that has the portal and a federated
  identity provider, the UI stack now creates the portal's own app client and exports its id
  (`cms-<stage>-ui-cs-portal-client-id`); `make deploy-connected-services` reads that export, and the data-processing,
  simulation and subscriptions stacks import it, so deploy them after `make phase1`. Settings and rollback:
  [`docs/deployment-reference.md`](docs/deployment-reference.md) § Connected Services portal.
- **`make data-processing` deploys only `cms-<stage>-data-processing`** (`--exclusively`): it no longer redeploys
  `cms-<stage>-ui` and `cms-<stage>-msk` as dependencies with partial context, and it refuses when `cms-<stage>-ui`
  doesn't exist. Run `make phase1` first (the upgrade guide's 5.2.3 then 5.2.4, the clean-region runbook).
- **Every other single-stack `make` target deploys only its own stack** (`--exclusively`). Only `make phase1`
  still deploys a dependency (`cms-<stage>-msk`, which reads no context). Shell scripts that run `cdk deploy`
  themselves, such as `deploy_connector_oem1.sh`, are not covered. See
  [`docs/deployment-reference.md`](docs/deployment-reference.md) § Narrow make targets still synth the whole app.
- **Critical events need a deploy step: seed the rules, turn on the ones you want, then `make critical-campaigns`.**
  No deploy target writes the rule rows. From an SSO session, `seed_critical_events.py --apply --stage <stage>
  --region <region>` writes them turned off and `--enable <event_id>` (or `--enable-all` for the first three)
  turns them on. Then `make critical-campaigns DEPLOYMENT_STAGE=<stage> AWS_REGION=<region> ALL_FWE_CARS=1` (or
  `VINS="<VIN> ..."`) compiles the `cms-critical-*` car campaigns and attaches them to the cars: a dry run unless
  `APPLY=1`, `CONFIRM_PROD=<account-id>` on a prod stage, `ROLLBACK=<run record>` to undo. Run it again after
  adding cars. ([`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) § Critical events; upgrades:
  [`docs/upgrading-to-v0.6.0.md`](docs/upgrading-to-v0.6.0.md) Step 6.)
- **Give vehicle certificates the new sim device policy before the v0.6.0 UI deploy.** The simulator client IDs
  (`<thing>-sim`, `<thing>-sim-*`) move from `CMS-Vehicle-IoT-Policy-Scoped` to a new `CMS-Vehicle-IoT-Policy-Sim`,
  and the first certificate v0.6.0 code mints republishes the scoped policy without them. From `deployment/`, run
  `.venv/bin/python scripts/sim_device_policy.py --stage <stage> --region <region> --sweep --apply --account-id
  <account-id>` and the guide's check before `make phase4` and `make phase1`, or a simulator whose certificate lacks
  the sim policy can no longer connect; after the simulation deploy, `--publish-scoped --apply --account-id
  <account-id>`, then the guide's `--check --expect-narrow --sim-client-log-days 14`. Fresh deploys need none of it.
  ([`docs/upgrading-to-v0.6.0.md`](docs/upgrading-to-v0.6.0.md) Step 5, sub-steps 3 and 7.)

### Added

- **Over-the-air software updates, cloud side (`cms-<stage>-ota`).** A new stack holds the OTA API (its own REST
  API, `/api/v1/ota`, on the CMS user pool), the software catalog, bundle and campaign tables, the IoT rules for car
  status and inventory, and two Managed Flink apps: `cms-<stage>-ota-sync` sends each checking-in car its offer, hold
  or cancel, and `cms-<stage>-ota-status` records per-car and per-target results and decides when a wave may open.
  Releases and wave authorizations are signed with two AWS KMS keys; signed releases are written once by the OTA API
  (a conditional put) to a versioned bucket only that API can
  write.
  Campaigns roll out in waves of a cohort resolved and signed at start, can be halted, resumed or cancelled, carry
  install rules (parked, ignition off, maximum speed, minimum charge), and can link to a recall. Starting a campaign,
  promoting a bundle and resuming after a system halt need a second person (`sw-release-manager`,
  `ota-campaign-operator` or the OTA admin group; a platform admin may approve their own request unless
  `-c otaAdminSelfApproval=false`); an operator's own halt can be resumed by one operator. The stack also adds a
  multi-Region audit trail of artifact downloads and signing-key use, alerts on IAM changes to the OTA API role from
  us-east-1 (`cms-<stage>-ota-detection-global`), and alarms on an OTA alarm topic. It is not part of
  `make deploy-all`: it needs three SSM parameters, then `make diff-ota` and `make deploy-ota`. It adds about $336 a
  month (README Sample Cost Table).<!-- verify: grep -n "OTA stack" README.md (the +$ column) --> Running on staging since 2026-12-13. See
  [`docs/deployment-reference.md`](docs/deployment-reference.md) § OTA stacks.
- **Connected Services portal: Software screens for OTA.** Software Catalog (`/software/catalog`), Bundles
  (`/software/bundles`: channels, bench-test evidence, publish and promotion with the second approval), OTA
  Campaigns (`/software/ota-campaigns`: list, details, create, approve, halt, resume, cancel), the Rollout Monitor
  (`/software/rollout`, now on live rollout state, with each wave's failure rate against the campaign's thresholds)
  and Vehicle Software History (`/software/history`, new). Users in only an OTA group can sign in to the portal and
  see only the Software screens.
- **A release-candidate event for bench testing.** Publishing a bundle version `X.Y.Z-rc` to the QA channel puts one
  `ReleaseCandidatePublished` event on the `cms-<stage>-ota-events` bus, which only the OTA API may write to. A
  software-in-the-loop bench runner subscribes to it; the companion runner is not deployed on staging yet, so the
  bench run doesn't start end to end. See
  [`docs/architecture/ota-release-candidate-event.md`](docs/architecture/ota-release-candidate-event.md).
- **Simulated OTA cars.** The simulation stack has a `cms-<stage>-meridian-tcu-agent` task family for cars enrolled
  in OTA, so a simulated car can take an update offer.
- **Geofencing in the critical events engine.** Fences are circles (0.05 to 100 km) or polygons (3 to 100 points),
  scoped to one car, a fleet or every car, with up to six rules each: enter, exit, dwell (5 to 1,440 minutes) and
  speeding inside the fence (5 to 130 km/h), each optionally limited to days and hours in the fence's time zone. A
  separate rule, `vehicle_moved`, raises an alert when a parked car moves with its ignition off (towing or theft), told
  to the owner for owner cars and to the fleet otherwise. Fence state survives an engine restart, and a GPS jump
  across a fence edge doesn't fire (an enter or exit needs two readings on the new side). The commands API serves
  the new fence format (create, list by fleet, versioned update, delete) to platform admins and to fleet operators
  for their own fleets, and `GET /api/v1/geofence-events` lists fence episodes. `GEOFENCES_WRITE_POLICY=true` in
  `config/<stage>.env` adds a table policy that lets only the commands API write fences (off by default). The rules
  are seeded off, like every critical event. The enter, exit, dwell, speed and fleet/owner `vehicle_moved` rules were
  checked live on staging between 2026-12-14 and 2026-12-17. Missed-arrival rules (one car's fence only, a window of at most 12 hours) are now evaluated: the engine
  raises `EVT_GEOFENCE_MISSED_ARRIVAL` when the car hasn't been inside the fence by the window's end, including
  when the deadline passes while the engine is stopped and restored from its snapshot (opened without a
  notification). The fence editor offers them as "Not arriving by" on a
  one-car fence. `vehicle_moved` also has a car campaign, `cms-critical-vehicle_moved`, which
  `make critical-campaigns` puts on FleetWise Edge cars so a tow is caught sooner than from the 15-second feed;
  its trigger interval is 1 second, because FleetWise Edge holds a condition for its minimum interval after each
  campaign load. Missed arrival and the car campaign were checked live on staging on 2026-12-19 and 2026-12-20. See
  [`docs/architecture/critical-events-engine.md`](docs/architecture/critical-events-engine.md)
  § Geofence rules.
- **Fleet console: Geofence Events page and fence editor.** Geofence Events, which was a stub, now lists fence
  episodes. The Fleet Map draws circles and polygons, and its fence editor creates and edits fences with their rules
  and active hours. The CS portal's Critical events list shows each episode's fence.
- **Critical events: seven more alerts (stage 2a).** Urgent (P0) alerts for oil pressure lost, charging system
  failed, EV battery heating fast and drive overheating (motor or transmission), and roadside notices, without an
  urgent instruction, for stranded (stopped with hazards on away from known places), running dry (fuel or charge at
  3% or less while moving) and a low 12 V battery while parked. They need a new rule type, `hold` (a condition true for
  a set time), and a powertrain gate: an event that doesn't apply to a car's powertrain shows as not applicable in
  coverage, with the reason, instead of as missing data. Related alerts share an alert group so the driver hears one
  instruction per problem. The default telemetry campaign collects six more signals these rules read. Every new rule
  is seeded off and turned on one at a time with `seed_critical_events.py --enable <rule>`; each opened and notified an
  episode on a staging car between 2026-12-14 and 2026-12-15. See
  [`docs/architecture/critical-events-engine.md`](docs/architecture/critical-events-engine.md).
- **Critical events: crash and rules that run in the car (stage 2b).** Four more urgent (P0) alerts: crash (a new
  latched crash signal with the car stopped, or followed by 30 seconds without data; AVX tells the driver to call
  911), tire
  blowout, severe wheel vibration and engine stalled while moving (engine cars, not hybrids). The last three need samples
  faster than the 15-second feed, so a rule row can carry a car-side condition that `make critical-campaigns`
  compiles into a `cms-critical-<event>` FleetWise Edge campaign per vehicle model. The car only uploads; the
  engine re-checks the uploaded samples against the cloud rule and alerts only if they match, and an unconfirmed
  upload is recorded, never notified. New rule type `absence` (no reading for a set time). The coverage route and
  the CS portal's coverage panel show, per car, whether each event runs on the car and why not. The default
  telemetry campaign carries the crash signal and wheel vibration (42 signals). The Fleet API and the portals
  refuse `cms-critical-*` campaign names. Each event was live-checked on a staging car on 2026-12-18. Known
  limits: an engine-stall episode on a FleetWise Edge car closes only at its 12-hour expiry
  (its all-clear reads RPM, which the feed doesn't carry), and a crash that stops and then goes silent can notify
  twice. See [`docs/architecture/critical-events-engine.md`](docs/architecture/critical-events-engine.md) § Rules
  that run in the car.
<!-- verify: python3 -c "import sys;sys.path.insert(0,'deployment/scripts/_lib');import d8_signals as d;print(len(d.D8_LIVE_CAMPAIGN_SIGNALS))" -->
- **Fleet-wide critical-event episodes.** `GET /api/v1/critical-events/episodes?window=24h&status=open|all` lists
  episodes across the caller's fleets.
- **Command Center on live data.** The Connected Services portal's start page, which showed simulated figures, now
  reads `GET /api/v1/command-center`: ten tiles (Safety, OTA, Connectivity, Data collection, Quality, Recall,
  Warranty, Service, Build, Order), each with a state, a headline figure and, for five tiles, a link to the screen
  that owns it. A
  refresher Lambda stores a snapshot every 5 minutes; a source that fails reads "unavailable since <time>", never 0.
  Thresholds are in `deployment/config/command_center_thresholds.json`. Service, Build and Order read "not connected"
  until their feeds exist. Recall and Warranty have no link and no other text. See
  [`docs/architecture/command-center.md`](docs/architecture/command-center.md).
- **Connected Services portal: Fleet Health filters by connection state.** A "Connection state" picker beside the
  search (All, Connected, Degraded, NTN Fallback, Unreachable) sets `?state=` in the address.
- **One cloud connection per car: cloud side, off by default.** The aim is for the FleetWise Edge agent to be each
  car's only cloud client, with commands and diagnostic requests passed to the car's other components inside the car.
  This release ships the backward-compatible cloud half: per-car routing of commands and SOVD requests, compressed
  SOVD responses, and a simulated body ECU that answers FleetWise Edge actuator commands. The car-side task revision
  is behind CDK context `fweOneCloudRevision` (default off) and needs an agent image that isn't released yet, so
  today's cars keep their current task definition.
- **One owner Region per stage.** The stage-wide us-east-1 stacks (`cms-<stage>-ui-waf`, `cms-<stage>-ui-analytics`,
  `cms-<stage>-ota-detection-global`) belong to the Region in `CMS_STAGE_OWNER_REGION` (default: the deploying
  Region). A deploy from another Region leaves them out, keeps its Fleet Intelligence and Command Center caches in its
  own folder, and can't take them over; the three stacks have termination protection. `make stage-owner-check` runs
  first in `make deploy-all` and before the OTA and Fleet Intelligence analytics targets. See
  [`docs/deployment-reference.md`](docs/deployment-reference.md) § Stage owner Region.
- **CDK version pin guard.** Every CDK deploy, diff and synth target refuses to run unless `deployment/.venv` matches
  the `==` pins in `deployment/requirements.txt` (`aws-cdk-lib` 2.272.0), the CDK packages' dependencies in
  `deployment/constraints.txt`, and the `cdk` CLI version in `deployment/cdk-cli-version.txt`. Check with
  `.venv/bin/python scripts/check_cdk_pin.py`. See [`docs/deployment-reference.md`](docs/deployment-reference.md)
  § CDK version pin.
- **Optional API access log.** `API_ACCESS_LOGS=true` in `config/<stage>.env` makes the UI stack log one JSON line per
  API request (latencies, status, path, request id; no identity or token) to
  `/aws/apigateway/cms-<stage>-ui-api-access`, kept 7 days. API Gateway writes it through the account's CloudWatch
  role, which this stack doesn't create:
  set it (`aws apigateway update-account`) before turning this on.

### Changed

- **README Sample Cost Table rebuilt** from a default `make deploy-all` deployment at us-east-1 on-demand list
  prices (read December 2026), with each sized row's derivation in a comment: about $2,726 a month at 1,000 vehicles and
  $3,927 at 10,000, plus the optional FWE lake, OTA stack and OEM1 connector rows outside the total. It now counts
  FleetWise Edge check-ins.<!-- verify: grep -n '\*\*Total\*\*' README.md -->
- **Signal names, units and values follow COVESA VSS 6.1.** Catalog and decoder paths use VSS 6.1 names, 68 duplicate
  signal IDs are retired into a canonical ID each, 24 signals change unit (for example tire pressure PSI to kPa,
  coolant °F to °C, speed mph to km/h) and 6 signals report VSS values. Rule thresholds are restated in the new units;
  screens still show tire pressure in PSI. Old paths are accepted as aliases, with a warning, in decoder-manifest
  `POST` bodies, simulator scenarios and the CS portal's signal URLs. The mappings ship in `deployment/config/vss/`;
  see [`docs/upgrading-to-v0.6.0.md`](docs/upgrading-to-v0.6.0.md). VSS itself is not included: `make -C deployment
  vss-fetch` (and the VSS tests, on first use) download COVESA's v6.1 `vss.csv` to `deployment/.cache/vss/` and check
  its SHA-256 against `deployment/config/vss/vss-6.1.source.json`.
- **Every model's decoder manifest carries a default OBD-II block:** 238 OBD-II signals for combustion and hybrid
  models, 14 for EVs. The simulated agents poll them every 5 seconds, and two default campaign templates
  collect a short set (`cms-fleet-telemetry-obd-heartbeat`, 12 signals, and `cms-fleet-telemetry-obd-heartbeat-ev`, 6).
- **Every car needs a vehicle model with a published decoder manifest.** There is no fallback manifest: a car whose
  model is missing, not `ACTIVE` or unpublished gets no campaign sync (the processor logs
  `DecoderManifestFetchFailed`), and actuator commands to it answer 409 `MANIFEST_UNRESOLVED`. Campaigns reach every
  model by default and refuse a `decoderManifestId` (`MANIFEST_ID_UNSUPPORTED`; use `restrictToDecoderManifest`).
  Certificate provisioning refuses a car whose model isn't `ACTIVE`. `make publish-model-manifests` builds and
  publishes one manifest per Meridian model. See
  [`docs/migrating-from-fleetwise.md`](docs/migrating-from-fleetwise.md) § No fallback manifest.
- **A car's connection status comes from AWS IoT Core lifecycle events.** When a car's agent (client ID = its VIN)
  connects or disconnects, including on a keep-alive timeout, the IoT stack's lifecycle processor writes the vehicle
  row's `connectionStatus`, and the API takes that value as it is, without the 180-second staleness check. Simulator
  client IDs (`<VIN>-sim…`) don't write it, and rows written the old way keep the staleness check.
- **The Fleet Map is the console's only map.** Every "Vehicle Map" link and the Vehicles page's map view open the
  Fleet Map, which now shows type pins for up to 100 vehicles and has a "Vehicle list" button.
- **The Connected Services portal signs in through its own app client.** When the stage has a federated identity
  provider, the portal's client allows only that provider and the authorization-code flow, and its sign-in page shows
  only the provider button. The portal's backends and the OTA user routes accept only that client's tokens. The
  provider and button text are settings (`CS_PORTAL_IDENTITY_PROVIDER`, `CS_PORTAL_SIGN_IN_LABEL`).
- **Deployment docs reorganized.** [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) is now a short guide (prerequisites,
  deploy, optional stacks, validation, cost and tear-down, troubleshooting). The per-stack and per-feature sections
  moved, with their headings, to [`docs/deployment-reference.md`](docs/deployment-reference.md).
  [`docs/features.md`](docs/features.md) explains each feature, the README is shorter, and dated run records moved to
  [`docs/archive/`](docs/archive/README.md).
- **Python 3.10 or later for the deploy venv.** `make install PYTHON=python3.12` picks the interpreter, and
  `make install` refuses an older one before building the venv.
- **The scripted Region tear-down is safer and more complete.** `teardown_region.py` and `teardown_region_force.py`
  refuse to run in the stage's owner Region without `--allow-owner-region`, skip any stack whose exports another stack
  still imports, stop a stack's ECS tasks before deleting it, include the OTA stack, and act only on the stage's own
  resources. After the stacks are gone they delete the stage's vehicle IoT things, certificates and
  `cms/<stage>/vehicle-cert/*` secrets and its retained user pools and buckets. The OTA audit-trail bucket is kept
  unless you pass `--delete-ota-audit-trail`. See [`docs/DEPLOYMENT.md`](docs/DEPLOYMENT.md) § Cost and tear-down.

### Removed

- **`CMS-FLEET-MODEL` and its `cms-fleet-v3` decoder manifest.** With them go the `fwe-config/` manifest upload and
  its committed `.bin` files, the `make generate-and-upload-decoder-manifest` target, and the scripts
  `consolidate_default_model_manifest.py` and `seed_event_model_links.py`. Cars move to the seven Meridian models
  ([`docs/upgrading-to-v0.6.0.md`](docs/upgrading-to-v0.6.0.md)).
- **The geofence processor Flink app** (`cms-<stage>-flink-geofence-processor`). Fences are evaluated by the critical
  events engine; `make deploy-all` now runs 10 Flink apps.
- **The seven `cms-safety-*` campaign templates are no longer seeded** (harsh braking, harsh acceleration, harsh
  cornering, speeding, lane departure, ESC and AEB activation). They were placeholders that ran on no car; the
  `cms-critical-*` car campaigns replace them. `seed_decoder_and_campaign.py` no longer writes them, and a test pins
  that. Existing rows stay until you delete them.
- **The Vehicle Map page.** `/vehicles/management?view=map` redirects to the Fleet Map.
- **Six unused prototype scripts** under `scripts/` (`delete-vehicle-data.py`, `deploy-location-services.sh`,
  `extract-table-names.py`, `find-vehicle-data.py`, `rename-table.py`, `update-flink-tables.py`), and the unused
  `modules/cms_ui/source/requirements.txt`.

### Security

- **A vehicle certificate whose key CMS doesn't store can connect only as its own car.**
  `CMS-Vehicle-IoT-Policy-Scoped` allows `iot:Connect` on `client/<thing>` only. The simulator client IDs
  (`<thing>-sim`, `<thing>-sim-*`) are in `CMS-Vehicle-IoT-Policy-Sim`, which CMS attaches only to the certificates it
  mints, whose key it stores for the simulator. Before, any certificate, including one provisioned outside CMS, could
  open a second session as `<thing>-sim-*` and publish beside the car.
- **certifi 2026.11.20 in every pinned install** (GHSA-6q48-6c7w-9gw2: certifi before 2026.10.18 trusts a root CA
  whose revoked intermediates have compromised keys). The pins change in `deployment/requirements.txt` (the deploy
  venv), the simulation service and OEM1 connector image requirements, and the OEM1 `requests` Lambda layer. What
  you run changes only when it is rebuilt:
  - Deploy venv: run `.venv/bin/pip install -r requirements.txt` in `deployment/`.
  - OEM1 Lambdas and connector: redeploy the OEM1 connector stack (a new layer version, and a new image when the
    connector task is next built).
  - Simulation service: the `cms-sim-service` image published for this release (`SIM_IMAGE_VERSION` in
    `deployment/stacks/_sim_image_config.py`) carries certifi 2026.11.20 and urllib3 2.8.1 (`cms-fwe-agent`
    installs no Python packages). A stage that deploys the simulation stack with `SIM_IMAGE_MODE=asset` gets them
    at its next simulation deploy.
- **urllib3 2.8.1 in the OEM1 `requests` Lambda layer, the OEM1 connector image and the simulation service image**
  (urllib3's latest security release; the simulation image was on 2.7.0, which GHSA-8988-9cw3-xx77,
  GHSA-gh4c-6fx4-qh6g and GHSA-vxq7-64xx-v4gw affect). The OEM1 layer and image also pin `idna==3.21` and
  `charset-normalizer==3.5.3`, so a rebuild resolves the same set.
- **The console's dispatch to a dealer forwards only the repair-order fields DMS uses.** `POST /api/dispatch` sends
  `dealer_id`, `description`, `evidence` and the car's VIN (taken from the car, not the request), checks their types
  first (400 otherwise), and drops every other field.
- **The commands API treats a `platform-admin` token that is also in `fleet-viewer` (and not `fleet-operator`) as
  read-only.** Vehicle commands (actuators, SOME/IP, stored-data upload, every SOVD type, LKS) now answer 403
  "Read-only (fleet-viewer) tokens may not call write routes." for that token, as fence writes already did. Reads
  are unchanged.
- **User management assigns only CMS roles.** `POST /api/v1/users` and `PUT /api/v1/users/{username}` refuse any
  group other than `platform-admin`, `fleet-operator`, `fleet-viewer`, `fleet-guest`, `connect-agent` and
  `product-engineer` (403 `GROUP_NOT_ASSIGNABLE`), so the console can't grant groups other systems in the same user
  pool rely on. Password, enable, disable and delete refuse users who hold any other group.
- **Vehicle model writes need `platform-admin`,** as decoder-manifest writes already did.
- **Remote commands and driver assignment check the caller's fleet.** `POST /admin/oem1/command` needs
  `platform-admin`, or `fleet-operator` in the car's fleet. A driver can assign themselves only a car in their own
  fleet, and a fleet operator can assign drivers only within their fleets. A dealer technician can command a car only
  while its repair order is `InProgress` or `AwaitingParts`, not `Draft`.
- **Simulation start authorizes every car in the request.** A car given only by VIN is checked against the caller's
  fleets, a VIN sent next to a `vehicleId` must be that car's, and a non-admin's `driver_id` must be a driver in the
  requested cars' fleets.
- **The shared Flink execution role is narrower.** It no longer has `AmazonKinesisAnalyticsFullAccess` or
  `AmazonVPCFullAccess`, denies `kinesisanalytics:*` and `iam:PassRole`, and can't delete objects in the JAR bucket.
- **protobuf-java 3.25.9** in the Flink apps, the FleetWise Edge decoder and the sample-lake writer (CVE-2024-7254).
- **iOS sample app: sign-in and logs.** Sign-out deletes the saved sign-in and revokes the refresh token, *Remember
  me* off deletes it too, and the saved password is bound to the device's current biometric enrolment. Logs no longer
  carry email addresses, tokens, VINs, vehicle or driver IDs, coordinates or server response bodies. Ships with the
  next app build.

### Fixed

- **Connected Services portal: Fleet Health search finds VINs.** The search matched no visible field, so a VIN
  returned "No matches". It now matches VIN, market, connection state, bearer, signal, last session and TCU tier.
- **Fresh deploys create the `fw-checkin` MSK topic.** `make configure-msk-topics` (part of `make deploy-all`)
  didn't create it, so the campaign-sync Flink app restart-looped on a new stage until the first FleetWise Edge
  check-in auto-created the topic. A test now checks that every topic named in the CDK stacks or the Flink apps'
  sources (runtime-named per-fleet topics aside) has a deploy-time provisioner.
- **Geofences no longer expire after 90 days.** The commands API wrote a TTL on every fence, so DynamoDB deleted it
  90 days after it was drawn. `deployment/scripts/remove_geofence_ttl.py` removes the TTL from existing fences (dry run
  by default).
- **The Fleet Map lists a fleet's fences.** It asked for a pseudo-vehicle `ALL`, which gave admins duplicates and
  operators a 404. `GET /api/geofences[?fleetId=]` now lists the fences the caller may see.
- **Deleting a geofence works.** The commands Lambda lacked `dynamodb:UpdateItem` on the fences table, so every
  delete failed.
- **A flat-tire alert clears only on readings of the wheel that raised it.** A frame that left out the flat wheel
  read as clear on the other three, and the alert closed itself. A 0 PSI reading now counts only while the car is
  moving.
- **FleetWise Edge drives produce trips again.** The trip processor read field values from the wrong part of
  FleetWise Edge records, so those drives wrote no trips.
- **Safety events: harsh cornering uses the signal's own unit** (yaw rate in deg/s), not the simulator's lateral
  acceleration.
- **Fault codes cleared at the port but with the warning light still on stay active** in the vehicle health score,
  the active-DTC list and a remote clear.
- **`GET /api/v1/vehicles/{id}/dtcs` with a status or source filter** reads further pages up to the limit and says
  when it truncated, so cleared codes can't hide older active ones.
- **Diagnostics: suggested-routine chips appear for a fault code.** The UI and the API used different names for the
  flag.
- **OEM1: indicator clears work and status refresh updates the right car.** The clear query used a DynamoDB reserved
  word and was always rejected; the admin status refresh keyed the vehicles table by VIN and could create a phantom
  row.
- **The OEM telemetry processor picks up new product topics** every 5 minutes; before, it resolved its topic pattern
  once at start. Its unmatched-topic alarm now clears 10 to 15 minutes after the last unmatched record.
- **`make start-critical-event-engine` restores from the latest snapshot.** It read the wrong field and always started
  without one; it now also stops on a failed snapshot list or a rejected start.
- **Fleet Intelligence's cost snapshot refreshes daily.** The age check slipped the daily read by one run each day.
- **Simulator.** A run's driver comes from the car's own fleet, not any fleet; a fresh run that names no city starts
  from the car's location, not Seattle; a run on an already-running agent keeps its `safety_rate`; and the simulator
  no longer sends a random transmission mode that raised P0700 limp-mode alerts.
- **Fresh deploys accept any well-formed stage name.** Three deploy scripts allowed only `staging` and `prod`, so a
  stage such as `dev` stopped at phase 1.
- **`make deploy-all` runs on a public clone.** It skips the demo-persona seed when that script isn't in the copy.
- **The legacy fleet simulator discovers the stage's IoT endpoint** instead of using a fixed one.
- **Region preflight keeps `cms-<stage>-bedrock-agent-role`.** `preflight_region_clean.py --auto-clean` deleted this
  account-wide IAM role from any Region; it now reports it.
- **Region tear-down.** It deletes `cms-<stage>-ui` after the data-processing stack that imports its export, stops ECS
  tasks so the simulation cluster can be deleted, and limits its Region-wide clean-up steps to the stage's own
  resources.
- **iOS sample app: critical alerts stay visible and are spoken once.** An urgent (P0) card stays pinned above the
  conversation, the safety instruction gets its own message, and one alert is spoken once. Ships with the next app
  build.
- **Dispatching a car to a dealer keeps the complaint.** The console sent `complaint` and `priority`, which DMS
  doesn't read, so the repair order arrived without them. It now sends `description` ("Priority: <p>." and the
  complaint) and stops at DMS's 2,000-character limit: the form shows the count and disables Dispatch over it.
- **A malformed detail URL no longer blanks the Connected Services portal.** Each route shows an error panel with
  the navigation still up.
- **The CS portal's Simulate vehicle picker can be filtered** by year, make, model, VIN or vehicle ID.
- **The Vehicle Models card labels each ECU version as the model's declared baseline,** not the firmware running
  in the fleet.
- **The published simulator image carries every file an asset-mode build does.** `make publish-public-ecr` applied
  `.dockerignore`'s `*.json` in every folder, so the published `cms-sim-service` image lacked
  `can/signal_fqn.json` (v0.5.0: scenario drives that bind CAN signals failed) and, from this release,
  `scenarios/conversions-6.1.json`. Patterns now apply at the build context's root, as Docker applies them.

## v0.5.1 — 2026-12-11

Test and release-tooling fixes only. No change to deployed infrastructure, Lambda code, the UI or the
simulator. The simulator container images are unchanged: this release still pulls `cms-sim-service` and
`cms-fwe-agent` at `v0.5.0` (`SIM_IMAGE_VERSION` in `deployment/stacks/_sim_image_config.py`).

### Fixed

- **The repository's Lint workflow is green on a fresh clone.** In v0.5.0 the "Trip intent contract" job
  failed on one test, `services/simulation/tests/test_fwe_someip_files.py::TestPinsScript::test_pins_match_docs_tech_md`.
  It compared the SOME/IP dependency pins with a design-notes file that is not part of the published
  repository. The test now skips when that file is absent. The pins themselves are still checked against
  `services/simulation/fwe_build/check_someip_pins.sh` by the other tests in the same class.
- **`deployment/scripts/tests/test_seed_drivers_unique_email.py` no longer errors on a fresh clone.** One of its
  three tests imports a seeding module that is not published; that test now skips. The other two still run.

### Added

- **A pre-publish check that runs this repository's Lint workflow on the published tree.**
  `scripts/lib/run_mirror_ci.py <tree>` runs every Python step of `.github/workflows/lint.yml` (with each
  step's environment and the job's timeout) on a copy of the tree that will be published, and exits non-zero
  if any step fails. `scripts/lib/verify-publish-safety.sh` runs it as its third step, after the secret scan
  and the publish-safety tests. Not covered: the frontend typecheck job and the YAML and shell lint jobs.

## v0.5.0 — 2026-12-11

### Removed

- **Connected Services portal: five screens removed (spec `2026-10-26-cs-portal-screen-drops`).** Old URLs redirect with query string kept: `/connectivity/available-vehicles` → `/sales/subscribers`, `/software/signals` → `/diagnostics/quality-signals`, `/software/security` → `/`, `/manufacturing/build-order` → `/manufacturing/factory-registration`, `/sales/feature-catalog` → `/sales/connectivity-plans`.

- **The opt-in Amazon Connect stack.** `deployment/stacks/connect_stack.py`, its context-lookup
  Lambda (`lambdas/connect-context-lookup/`), the `DEPLOY_CONNECT` flag and the
  `make deploy-connect` target are gone. The stack was never deployed, no longer synthesized,
  and its lookup had no table to read after the VFO action-queue table was retired. Driver
  escalation to a live agent is handled by AVX, through an Amazon Connect instance set up outside
  CDK; the CMS UI's agent soft-phone (CCP) and the iOS app's Connect chat are unchanged.

### Added

- **Critical events engine: rule-driven P0 detection on the car's own clock (spec
  `2026-12-08-critical-events-engine`).** A new Managed Apache Flink app, `cms-{stage}-critical-event-engine`
  (the 11th Flink app, parallelism 1), evaluates rules from the `cms-{stage}-critical-event-rules` table against
  live telemetry and writes one episode per event to `cms-{stage}-critical-events` (opened, notified, cleared,
  with its evidence readings). Stage 1 ships three rules: rapid tire-pressure loss (`EVT_TIRE_FAST_LEAK`), engine
  overheating fast (`EVT_ENGINE_OVERHEAT_FAST`, combustion and hybrid cars only) and tire overheating
  (`EVT_TIRE_OVERHEAT`, per wheel when the car reports per-wheel temperatures, otherwise car-wide). Each rule has
  a hold time, a clear rule and a per-car rate limit; a car that stops reporting a rule's signals is tracked as a
  coverage gap rather than treated as healthy. Episodes appear in the iOS Alerts tab, the vehicle detail
  Diagnostics tab and the Connected Services portal's Critical events list (`GET /api/v1/vehicles/{id}/critical-events`,
  `GET /api/v1/critical-events/coverage`, `GET /api/v1/critical-event-rules`). The episodes table streams to the
  companion Agentic Vehicle Experience guidance, whose consumer narrates the P0 sentence shared with CMS. Only
  the engine's own role can write episodes (table resource policy). Rules are seeded disabled;
  `deployment/scripts/seed_critical_events.py --enable-all` turns them on (`docs/architecture/critical-events-engine.md`).
  **What was checked live on staging (2026-12-10):** fast tire leak and tire overheating (car-wide) each opened
  and notified an episode on a simulated car, within 24 s and 26 s. Engine overheating and per-wheel tire
  overheating were checked only in replay tests (`modules/flink/src/test/.../CriticalEventReplayTest.java`):
  staging has no combustion cars, and its one tire-temperature car model reports a car-wide maximum, not
  per-wheel temperatures. The owner push and voice path was not checked live (no car with an owner took part).

- **Realistic CAN bus for ordinary drives, off by default (spec `2026-12-07-fwe-realistic-bus-switch`).** The
  simulator's realistic bus (each message at its DBC cycle time, a consistent motion model), which used to play
  only for named scenarios, can now be switched on per car or fleet-wide, with optional time windows and a 14-day
  expiry, from the Fleet Simulation page or `PUT /api/simulation/realistic-bus`. Only a platform admin can
  change it (checked server-side), every change is recorded (who, when, old and new value), and at most 3 cars
  run it at once (hard maximum 5). Live-tier drives always use the 15 s tick. Checked live on two staging cars
  (2026-12-10).

- **FleetWise Edge parity with AWS IoT FleetWise.** What CMS runs on staging, by spec;
  `docs/migrating-from-fleetwise.md` maps each FleetWise feature to CMS.
  - Campaign edits reach running agents, versioned decoder manifests, per-car sync status
    (`2026-12-01-fwe-campaign-sync-correctness`; see Changed below).
  - Compound conditions, custom functions, event-capture options and store and forward in the campaign builder, API
    and wizard (`2026-12-02-fwe-campaign-expressiveness`); store and forward on since 2026-12-08.
  - Every collected sample stored with car time in a CMS-owned Iceberg sample lake, opt-in with `DEPLOY_FWE_LAKE`
    (`2026-12-01-fwe-every-sample-stored`); live since 2026-12-06.
  - Decoder manifests per vehicle model (`2026-12-01-fwe-per-model-manifests`); two models checked live 2026-12-08.
  - Last-known-state templates, opt-in with `DEPLOY_LKS` (`2026-12-01-fwe-last-known-state`); live since 2026-12-04.
  - OBD-II, active DTCs, signal fetch, SOME/IP and upload on request (`2026-12-02-fwe-edge-interfaces`; entry below).
  - The simulator plays CAN at the DBC's cycle times from scripted scenarios (`2026-12-04-fwe-sim-scenarios`); live
    since 2026-12-07.

- **FWE stage 4 — OBD-II, active DTC upload, on-request store-and-forward, and SOME/IP (spec `2026-12-02-fwe-edge-interfaces`).** Native OBD-II ECU (simulated, 29-bit CAN ID `0x18DAF110`) responds to mode 01 (live data) and mode 03 (active DTC) queries; ten standardized `Vehicle.OBD.*` signals and active DTC codes collected via any campaign. Active DTCs optionally uploaded to `active_dtc_snapshots` lake table (opt-in `DEPLOY_FWE_LAKE_WRITER=true`). Time- or condition-based `DTC_QUERY` fetches read UDS DTCs, snapshot (freeze-frame) records and extended data records (sub-functions 2, 4, 6). On-request store-and-forward: campaigns with `upload_on_request` condition upload stored data when triggered by a vehicle signal (e.g., button press). SOME/IP support: custom SOME/IP interfaces defined via per-service FIDL, CommonAPI, and vsomeip configuration; example agent includes simulated service with 31 signal subscriptions (IDs 1300-1330) and seven typed-value command actuators (`Vehicle.actuator1`, `2`, `3`, `4`, `5`, `9`, `20`; IDs 1331-1337) with `someip_set_*` commands. When a car's active DTCs clear, the lake writer adds one row with an empty list. Agent image
  `cms-fwe-agent:v0.5.2` (published 2026-12-08, `sha256:a685f37e…`). Live on staging 2026-12-08 to 2026-12-09.
  <!-- verify: grep -c "someip_set_" services/commands/someip_commands.py  # expect 7 -->
  - **Patches 6–7:** window-function-only conditions now re-evaluated on each update (not just at matrix handover); SOME/IP without AWS IoT Device Shadow (device-shadow-over-someip removed; SOME/IP data sources and commands remain).
  - **Mitigations:** OBD ECU detection verified in live checks (risk: UDS responder on `0x7E8` within 1 s can fake an OBD ECU; workaround: restart the agent). Store-and-forward resends deduplicated on `(vehicle_id, campaign_sync_id, collection_event_id, signal_id, sample_time)` for multi-upload detection. SOME/IP dependency versions pinned with SHA-256 checks. Upload-on-request signal is a documented per-vehicle requirement (not all vehicles carry it).

- **Vehicle detail page reorganized into 7 tabs with honesty fixes (spec `2026-09-30-cms-vehicle-detail-ia`).**
  - **Phase A honesty fixes:** Removed hardcoded NHTSA recall match (now renders "Recall data isn't available for this vehicle yet"); deleted fake warranty widget; removed dead "View off-board signal coverage" link; role-gated Connected Services Enroll button to `platform-admin` and fleet-scoped `fleet-operator`.
  - **Phase B IA reorganization:** Consolidated 9 tabs into 7 (`overview`, `trips-safety`, `diagnostics`, `service-recalls`, `commands`, `details`, `simulation`). Added per-VIN recall lookup via Meridian synthetic feed (`GET /api/v1/vehicles/{vin}/recalls`), fleet-scoped safety events table (`GET /api/v1/vehicles/{vin}/safety-events`), DMS repair-order integration, and AVX findings Tier 2 artifact consumption. Every empty/unavailable state now names its data source and check timestamp to prevent false-clear incidents. Legacy `?tab=` deep links (e.g., `?tab=recalls`, `?tab=warranty`) redirected to new tab IDs.

- **Fleet Intelligence overview at `/fleet-intelligence/overview`, now the landing page.** `/`
  redirects to it and the nav has an Overview link (Lifecycle keeps `/fleet-intelligence/lifecycle`
  and its nav link). Four headline KPIs with charts sit at the top (cost per mile, utilization,
  recall completion, warranty recovered this year), each reading the same source as its tile below.
  The page then shows seven tiles: the Action Queue summary, safety recalls (vehicles confirmed by
  telemetry shown next to VIN-only matches), cost, utilization, warranty recovery, lifecycle and
  agent activity. Each tile reads one source through a single contract (state, `as_of`, data or
  reason) and links to its full screen.
  - **Wired to the Fleet Intelligence API:** the Cost tile and the Cost per mile card
    (`/cpm?groupBy=vehicle` and `/cpm/outliers`; the last 12 months, the API's `FI_WINDOW_MONTHS`)
    and the Lifecycle tile (`/lifecycle`). Each shows its response's `computedAt` as its "as of"
    time and follows the top-nav fleet. Fields the API doesn't provide (TCO this month, the
    baseline, the Action Queue count, an outlier's model and fleet) read "Unavailable", never 0.
  - **Not connected yet:** the Action Queue, safety recalls, utilization, warranty recovery and
    agent activity tiles, and their three KPI cards, read "Unavailable".
  - A dev server started with `VITE_FI_OVERVIEW_SAMPLE_DATA=true` shows sample data on every tile
    for screenshots; production builds drop it.
- **`/` lands each role on the first item of its own nav.** Dispatchers and connect agents without
  write access land on Vehicles, product engineers on Fleets, everyone else on the overview. The nav
  branches and the landing route use the same role checks (`utils/landingRoute.ts`).
- **Cost screen.** Its headline cost per mile is the overview's Fleet Intelligence figure, with "Last
  12 months" and its "as of" time, and follows the top-nav fleet. Every panel whose source fails or
  returns no records reads "Unavailable" with a reason instead of $0.00, an empty chart or an HTTP
  error. Agent Activity and Fleet Comparison, which have no source, say so.
- **Fleet Intelligence page headers.** Lifecycle has its own title, subheading and breadcrumb, and its
  sections are headed "Your fleets" and "All Meridian vehicles (ADP)". The cost queue no longer shows
  counts that weren't real, the Costs subtitle no longer claims agentic optimization, and the
  buttons that did nothing (Configure Auto-Approval, Export Report, Refresh) are gone from the Fleet
  Intelligence headers. PM Compliance, Agent Workspace, Create Fleet, Edit Fleet and Associate
  Vehicles have their own titles.

### Changed

- **FleetWise Edge campaign sync: edits reach running agents, versioned manifests, per-car sync status (spec
  `2026-12-01-fwe-campaign-sync-correctness`, FWE parity stage 1).** Each collection scheme and the decoder manifest
  carry a content-derived version ID (`<name>@<hash>`), so an edit to a running campaign reaches the car on its next
  check-ins without an agent restart; the console shows each car's sync status per campaign (`HEALTHY`, `OUTDATED`,
  `PENDING`, `MISSING`, `NOT_SENT`), and an edit form on a campaign template whose edits reach every assignment. The campaign API refuses what the
  agent can't run (compound conditions, FleetWise options not supported until stage 2, a condition on a signal the
  campaign doesn't collect) with a reason. The decoder manifest is versioned through a `CURRENT_BUILD` pointer that
  actuator commands name (procedure in `docs/DEPLOYMENT.md`). The second versioned manifest build
  (`cms-fleet-v3@b248b3ced138`) adds CAN frame 457 (`DIAG_FAULT_STATUS`) with the 24 fault/status signals 300-323
  <!-- verify: python3 -c "import cantools; print(len(cantools.database.load_file('services/simulation/can/cms-fleet.dbc').get_message_by_frame_id(457).signals))" -->,
  healthy by default, and
  `Vehicle.MultiRisingEdgeTrigger` (324) on the agent's named-signal interface; `cms-sim-service:v0.5.0` was
  republished with the frame. `docs/migrating-from-fleetwise.md` lists what campaigns support and what they don't
  yet.

- **FleetWise Edge agent built with custom functions and store and forward.** The agent image (`Dockerfile.fwe`)
  adds `--with-custom-function-examples` (`abs`, `min`, `max`, `pow`, `log`, `ceil`, `floor`,
  `MULTI_RISING_EDGE_TRIGGER` in conditions) and `--with-store-and-forward-support` (data partitions and upload
  conditions evaluated on the car) to its existing flags. Patch 5 removes FWE's IoT Jobs receivers and handler, so
  stored data uploads only on the car's own upload conditions and the agent subscribes to no IoT Jobs topic. The image
  also turns on the named-signal interface (trigger names for `MULTI_RISING_EDGE_TRIGGER`) and caps forwarding of
  stored data at 10 records per second. Campaigns can't use either feature until the campaign builder supports them
  (stage 2a); existing campaigns behave as before. The store library (`aws/device-storelibrary-cpp` 1.0.0) is pinned
  by tag and commit. Published as `cms-fwe-agent:v0.5.0` (`sha256:df53f38a…`) after the staging live check
  passed on task definition revision `cms-staging-fwe-agent:67`. Spec `2026-12-02-fwe-agent-feature-flags`.
  <!-- verify: grep -n 'build-fwe-native.sh' -A1 services/simulation/Dockerfile.fwe -->
  <!-- verify: grep -n 'forwardTokenRefillsPerSecond' services/simulation/Dockerfile.fwe  # 10 records per second -->

- **FleetWise Edge agent v1.3.5 (`cms-fwe-agent:v0.5.0` republished).** The agent moves from FWE v1.3.2 to v1.3.5,
  pinned by tag and commit (`d5933ee2…`; the build fails if the tag moves). For CMS's build the only behaviour change
  is in Last Known State: a state template re-sent with an ID the car already holds now replaces it. CMS sends no
  state templates yet, so campaigns, decoder manifests, telemetry, remote commands and UDS DTC reads behave as before.
  All four CMS patches apply unchanged, and each now has a build check that counts what it changed (patch 1 had none;
  patches 2 and 3 only checked presence). The new Ubuntu base drops 25 root certificates from `ca-certificates`;
  Amazon Root CA 1-4 remain. `deployment/scripts/fwe_agent_image_rollout.py` registers an image-only task-definition
  revision with guards (see `docs/DEPLOYMENT.md` § *Upgrading the FWE agent image without a stack deploy*). This
  supersedes the "FleetWise Edge agent unchanged" notes in the `v0.5.0` publish entries below, which describe the
  image at those publishes. Spec `2026-12-01-fwe-agent-v1-3-5`.
  <!-- verify: grep -n '^ARG FWE_VERSION\|^ARG FWE_COMMIT' services/simulation/Dockerfile.fwe -->

- **Simulator image `cms-sim-service:v0.5.0` republished (fifth publish).** `SIM_IMAGE_SOURCE_COMMIT`
  moves forward to carry the electric-car scan fix. A full diagnostic scan of a simulated electric car
  now lists the controllers an electric car has (seven, in bus order) and shows the Engine or EVAP
  controller only when that address holds a fault code; progress counts those seven. The simulator
  also stops sending the `turboBoost` telemetry key for electric cars on MQTT (the CAN frame that
  shares the signal with fuel type still carries 0). `cms-fwe-agent:v0.5.0` is unchanged.

- **Simulator images republished as `v0.5.0` (fourth publish).** `SIM_IMAGE_SOURCE_COMMIT` moves forward
  to carry two simulator fixes. A simulated car's freeze frames now fit the fault code and the car's
  powertrain: a wheel-speed code (C0035) records vehicle and wheel speeds and brake pressure, and an
  electric car's frames carry motor and battery values instead of engine RPM, coolant temperature or
  fuel trim (combustion-only codes have no frame on an electric car). A car whose trip has ended now
  reports speed 0, so a park-only routine runs without restarting its agent. The FleetWise Edge
  agent's build inputs are unchanged.

- **Simulator images republished as `v0.5.0` (third publish).** `SIM_IMAGE_SOURCE_COMMIT` moves forward
  again to carry a fix in `services/simulation/realtime_telemetry_simulator.py`: a simulated car's
  diagnostic reads (`read_dtcs`, `clear_dtcs`) now use the car's own virtual CAN bus (`CAN_BUS0`)
  instead of always `vcan0`. On a host running several cars, a read used to reach whichever car was
  on `vcan0`, so a car could answer with another car's fault codes or none. The FleetWise Edge
  agent's build inputs are unchanged.

- **Simulator images republished as `v0.5.0` (second publish).** `SIM_IMAGE_VERSION` stays at
  `v0.5.0`; `SIM_IMAGE_SOURCE_COMMIT` moves forward to carry the simulated car's refusal-text
  fix in `services/simulation/realtime_telemetry_simulator.py` (plain-language reasons on
  `PRECONDITION_FAILED_MOVING`, `REFUSED_SERVICE_ONLY`, `REFUSED_NO_VEHICLE_STATE` and the
  unresolvable-safety-class refusal, with no internal design-note jargon). Refusal status
  constants and control flow are unchanged. The first `v0.5.0` publish (2026-11-10) is
  superseded by this one — the DMS Diagnostics panel renders the reason verbatim, so a
  technician now reads only why a routine was refused and what to do about it. The FleetWise
  Edge agent's build inputs are unchanged, so `cms-fwe-agent:v0.5.0` differs from its first
  push only by refreshed Ubuntu base layers.

- **Simulator images republished as `v0.5.0`.** `SIM_IMAGE_VERSION` is now `v0.5.0` and
  `SIM_IMAGE_SOURCE_COMMIT` is the commit both images were built from
  (`deployment/stacks/_sim_image_config.py`). The default `SIM_IMAGE_MODE=published` deploy pulls
  `cms-sim-service:v0.5.0` and `cms-fwe-agent:v0.5.0`, which carry the current simulator source;
  `v0.4.1` predated 93 changed files under `services/simulation`. The FleetWise Edge agent's
  build inputs are unchanged, so `cms-fwe-agent` differs from `v0.4.1` only by its refreshed
  Ubuntu base layers.

- **Fleet Intelligence Lifecycle is one page: your fleets next to all Meridian vehicles in ADP
  (CMS-to-ADP stage 1, task 2.14).** The "CMS fleets | All ADP vehicles" toggle and the
  `scope` query parameter are gone. `GET /api/v1/fleet-intelligence/lifecycle` keeps its fleet
  fields and adds a `population` object: totals and averages from the hourly ADP rollup, the
  same for every role, never a per-vehicle list. Every FI user now sees the population section,
  with its own "as of" and a note that it isn't filtered by fleet. Admins no longer get the
  "top vehicles closest to crossover" table or its drill-down. When the rollup is missing, more
  than 26 hours old, unreadable or malformed, the population section reads "Unavailable" with
  that reason and the fleet section still loads.

### Fixed

- **First deploy into a new region (issue `2026-12-10-clean-deploy-sources-primary-stage-env`).** A fresh clone
  now deploys `make deploy-all` into an empty region without a per-stage config file: `regenerate-runtime-config`
  derives the Cognito domain from the user pool instead of refusing; `cms-{stage}-ui` no longer rolls back on a
  first deploy because the demo-persona password setter skips when its secret or users don't exist yet; the
  FleetWise decoder-manifest move guard treats a missing simulation cluster as no running agents; seeded driver
  e-mail addresses are unique when two drivers draw the same name, and the driver-user sync uses the stored
  address. The clean-deploy test harness (`deployment/scripts/run_clean_deploy_test.sh`) builds the Flink JAR
  and UI bundle first, keeps `config/<stage>.env` out of the run, exports `DRIVER_SELF_GUARD_ENABLED=true`, and
  gains `CLEAN_DEPLOY_RESUME=1` and `CLEAN_DEPLOY_SKIP_TEARDOWN_ALWAYS=1`; its end-to-end suite matches the
  current product (retired agent checks skipped, signed sim-API calls, a certificate provisioned before the test
  trip). Rehearsed end to end in a second region on 2026-12-10, through a simulated trip reaching DynamoDB.

- **`connected-services`, `subscriber` and `dispatcher` Cognito groups are created by `cms-{stage}-ui`** (issue
  `2026-12-08-cs-groups-not-in-cdk`). The CS portal, the CS admin and subscription routes and Fleet Intelligence's
  dispatcher scope need them; before, only a hand-made group provided them. **Upgrading:** if your pool already has
  any of these groups, import them into the stack before the next UI deploy, or the deploy fails with
  `GroupExistsException`; see `docs/DEPLOYMENT.md` § "Fleet Intelligence fleet health", the Cognito groups bullet.
- **Owner visit history marks maintenance visits `SCHEDULED`** (issue `2026-12-08-maintenance-ops-empty`):
  `MAINTENANCE_OPS` now holds DMS's six maintenance labor operations, so "service due" moves after a maintenance
  visit.
- **No real carmaker names in the Data Products demo or the OTA screen** (issue
  `2026-12-08-carmaker-names-in-ui-copy`): the demo producers are now Meridian, Halcyon and Larkspur, with their own
  models and VIN prefixes; a static scan checks that no JSX text in the UI names a real carmaker.

- **The simulator-image freshness check now covers `services/_shared/`.** The check that stops a
  default `SIM_IMAGE_MODE=published` deploy from running an image older than the checkout compared
  only `services/simulation`, but `cms-sim-service` also ships `services/_shared/`, so a change
  there left the published image stale without warning. The checked paths now come from the
  `COPY`/`ADD` lines of both simulator Dockerfiles (`deployment/stacks/_sim_image_config.py`), and
  files no image copies, such as the simulation Lambda, no longer trip it.

- **A fleet's page has one Edit button, and it works.**
  - The page showed two Edit buttons, and neither did anything. Its header bar also had Associate
    Vehicles and Delete Fleet buttons that did nothing, and the page's own Delete did nothing too.
  - The page now has one Edit, which opens Edit Fleet for that fleet. It shows only to platform
    admins, the only role allowed to change or delete a fleet.
  - Delete a fleet from the Fleets list, whose Delete works.
  - The fleet's name shows once.

- **Edit Fleet works.**
  - Saving always failed. The API rejected every save that didn't include the fleet's status, and
    the form never sent it. The form now sends it back unchanged.
  - The form also loaded the fleet's name and description from the wrong place in the API
    response, so both showed empty. It now reads them from the right place.
  - A fleet that can't be loaded (no access, not found, a failed request, or no fleet in the URL)
    now shows the reason and no form.
  - The Tags panel is gone, because saving never stored tags.
  - A save refused for lack of permission says that only platform admins can edit fleets.
  - The fleet id from the URL is escaped in both requests.
- **Create Fleet:**
  - Cancel no longer also submits the form.
  - The Tags panel is gone, because creating a fleet never stored tags.
  - Pressing Enter in Fleet Name creates the fleet, after the same check as the button.
  - A second submit while one is in progress is ignored, so a held Enter can't create duplicate
    fleets.
- **Placeholder pages removed or stubbed.**
  - Telemetry Dashboard (`/telemetry-dashboard`) and Trip Analytics (`/trip-analytics`) are
    removed. Both showed made-up figures and buttons that did nothing; the real views are each
    vehicle's Overview and Trips & Safety tabs, the Vehicle Map and the Safety page.
  - Geofence Events is a stub that says it isn't connected to a data source.
  - The Signal & Event Catalog header no longer has a Refresh button that did nothing.

- **Pages no longer offer controls or claims with nothing behind them.**
  - **Cost recommendations** (now titled "Cost Recommendations"): the "Pending Approval (0)",
    "Auto-Approved (0)" and "History (0)" tabs are replaced by two panels that say they aren't
    connected to a data source. The subtitle no longer says recommendations are waiting for
    approval or that auto-approval rules exist. The unused auto-approval rules and CSV upload
    components, whose "Create Rule" and "Upload CSV" buttons did nothing, are deleted.
  - **Analytics & Reports and Driver Behavior:** the Refresh, Export Report and Generate Report
    buttons are gone. Driver Behavior no longer shows made-up figures (342 active drivers, a
    safety score of 87.5, 12 incidents) or a second copy of its heading. Both pages say they
    aren't connected to a data source.
  - **CPM by OEM** describes the panel as "Cost per mile for each OEM · Last 12 months" instead of
    "the PRD payoff metric".
  - **Pages show their name once.**
    - PM Compliance's summary panel is headed "Compliance summary".
    - Edit Fleet and Associate Vehicles no longer render a second top navigation, breadcrumb trail,
      heading and placeholder help panel inside the page.
  - **The nav calls the Rebalancing page "Rebalancing"** (it said "Deadhead").

- **Rebalancing screen shows missing data as missing.** With no utilization snapshots, or a failed
  read, it showed a fleet at "0%" flagged "Critical — below 70%". Every panel that reads
  `/api/v1/rebalancing/locations` now says "Unavailable" with the reason (no snapshots, couldn't
  load, or an unexpected shape), and a figure the route doesn't send is not shown as 0. The panels
  carry the latest snapshot's date and "All fleets: not filtered by fleet". Rebalance
  recommendations, vehicle availability and agent activity, which have no source, say so instead of
  showing empty lists with (0) counts. The buttons that did nothing (Refresh, Approve All High+,
  Assign, Move vehicles out, Request vehicles, View details) are gone, and the subtitles no longer
  claim real-time monitoring, demand forecasting or agent-recommended moves. The heatmap now reads
  the route's field names, and its marker popups are built from text rather than HTML.

- **Connected Services portal Sales screens show only what the data carries.**
  - **Subscribers loads for operators.** `/sales/subscribers` read the subscriber-only
    `GET /subscriptions` and was refused (403) for every operator. A new operator-only
    `GET /admin/subscriptions` lists every subscription on the platform; `GET /products` now
    also admits the `connected-services` group.
  - **Data Products:** a refused or failed catalog read reads "Catalog unavailable (HTTP n)"
    with no sample rows. The four KPI cards and the Status column read "—" ("Not reported by
    the product catalog") when the catalog doesn't carry status, vehicle counts or consent,
    never 0. The subtitle and table description no longer promise signal definitions or
    delivery details, and the "Create data product" button, which created nothing, is gone.
  - **Subscribers table** fits the page: one short subscriber ID (full value via copy button
    and detail page), formatted "First subscribed" date, no Organization or duplicate ID
    column. A filter that hides every row says "No matching subscribers".
  - **Subscriber detail** shows the real subscriber from `GET /admin/subscriptions` instead of
    an invented one: its subscriptions, and each VIN in scope once.
  - **Top bar:** "Pending (3)" was a hardcoded number with no data behind it. The button is
    gone; the stop-ship holds screen it opened is still in the nav as "Stop-Ship / Stop-Sale".

- **One vehicle's unreadable telemetry no longer blanks the Connected Services card on
  every vehicle page.** The card reads one feed shared by all vehicles, and CMS rejected
  the whole feed on the first record without a `signals` map. The subscription producer
  now serves only rows in `telemetry-hifi-v1`'s format and lists the rest per VIN in a new
  `withheld` field. The CMS proxy contains any record it cannot read to that record's
  vehicle, and still fails the whole feed when a problem cannot be tied to one vehicle.
  The card shows a warning for a vehicle with withheld records.
- **A vehicle enrolled in Connected Services and later reclassified onboard can be
  unenrolled from its page.** Non-offboard vehicle pages show a compact card only when
  the vehicle is still enrolled, offering Unenroll to the same roles as before and never
  Enroll.

## v0.4.1 — 2026-09-28

### Fixed

- **The FWE simulation agent no longer leaks CAN ISO-TP sockets, and the published image
  carries the fix.** A running fwe-agent leaked one bound ISO-TP socket per UDS request that no
  ECU answered — the normal case for a DTC poll against a fault-free ECU — at roughly 256 KB of
  unreclaimable kernel memory each. After about 2.5 days the host filled, DTC fetches failed with
  `Cannot allocate memory`, injected faults produced no DTC row, and ECS still reported the host
  and its tasks as healthy the whole time.
  Fixed by Patch 4 in `services/simulation/Dockerfile.fwe`, which closes the socket on both UDS
  error returns in `ExampleUDSInterface::executeRequest()` and on the `setsockopt` failure in
  `ISOTPOverCANSenderReceiver::connect()` — upstream FWE v1.3.2 omits all three, and `main`
  (v1.3.5) still does.
  Verified on staging 2026-09-28: socket connect and disconnect counts now balance exactly (44/44,
  against 150/6 before) with the `can_isotp` refcount at 0 after 40 exercises of the
  previously-leaking path, and an injected fault still produces a DTC row.
  **`cms-fwe-agent:v0.4.0` never contained this or any recent patch** — it was retagged from
  `v0.2.8` rather than rebuilt, so the default `SIM_IMAGE_MODE=published` path had been shipping a
  leaking agent. Both images are republished at `v0.4.1`.
  Two controls also ship, and they bound the damage regardless of which image is deployed:
  `cms-{stage}-fwe-host-refresh` replaces the FWE host daily at 08:00 UTC and restarts the agents
  it was running, and `cms-{stage}-fwe-host-memory-low` alarms on the new `CMS/FweHost` metrics a
  host sampler publishes. See `docs/DEPLOYMENT.md` § *FWE host refresh, host metrics, and the
  ISO-TP socket leak*. Issue: `issues/2026-08-04-can-rcvlist-orphaned-filter-leak/`.

- **CloudWatch alarms on `cms-{stage}-simulation-alarms` could not deliver.** The topic was
  encrypted with `alias/aws/sns`, whose key policy cannot be granted to CloudWatch, so every alarm
  action failed with *"CloudWatch Alarms does not have authorization to access the SNS topic
  encryption key"* — including the three pre-existing FWE alarms, since they shipped. The topic now
  uses a customer-managed key. **The topic still has no subscriptions**, so alarms reach no human
  until an operator subscribes; the command is in the runbook section above.

- **Public-mirror `lint.yml` frontend typecheck ratchet no longer fails at yarn bootstrap.**
  The frontend's `.yarnrc.yml` had been declaring `yarnPath: .yarn/releases/yarn-4.6.0.cjs`
  while `.publish-exclude` strips `.yarn/` from every public release, so the mirror shipped
  a config pointing at a file the same publish commit had removed. Latent since the
  exclusion was added; became visible at v0.4.0 when `lint.yml` gained a
  `corepack enable` + `yarn install --immutable` step and the mirror ratchet job failed
  with `ENOENT` on `yarn-4.6.0.cjs`. `.yarnrc.yml` now omits `yarnPath` entirely —
  `package.json`'s `"packageManager": "yarn@4.6.0"` already pins the exact version, and
  Corepack downloads Yarn 4.6.0 from `repo.yarnpkg.com` on demand, no on-disk binary
  required. Internal deploy is unaffected (same Corepack + `packageManager` path resolves
  to the still-tracked on-disk binary, which is simply no longer referenced). Verified
  behaviourally against a real publish archive: with `.yarn/` stripped, `corepack enable`
  + `yarn install --immutable` succeeds in the staged frontend dir. Mutation test:
  re-adding `yarnPath` reproduces the exact CI error. Aligns with steering doctrine on
  managing package-manager versions via Corepack rather than on-disk binaries. Commit
  `4dcc1308`. Issue: `issues/2026-09-28-mirror-yarn-lint-red/`.

- **Public-mirror publish CI (`.gitlab-ci.yml` `publish_to_github` job) — HTTPS token URL
  form and fail-fast credential probe.** The three `github.com` push URLs in the CI job
  placed `${GITHUB_TOKEN}` in the *username* position with no password
  (`https://${GITHUB_TOKEN}@github.com/…`), which GitHub's HTTPS endpoint rejects; git
  then fell through to prompting for a password on a runner with no TTY and hung for
  ~4 minutes before dying with `No such device or address`. URLs now use GitHub's
  canonical fine-grained-PAT form, `https://x-access-token:${GITHUB_TOKEN}@github.com/…`,
  which carries the token in the *password* position. The existing `rules` guard
  asserted only presence (`$GITHUB_TOKEN == null`) and let a dead token pass, wasting
  the ~4 min of staging + scan before failing at push. A fail-fast `git ls-remote`
  probe now runs in `before_script`, before the staging work, with
  `GIT_TERMINAL_PROMPT=0` so a rejected credential exits in seconds with a legible
  error rather than a no-TTY prompt hang. The `rules` guard is unchanged. Publish
  content itself is unaffected.

## v0.4.0 — 2026-09-28

### Known Limitations

- **The FWE ISO-TP socket leak and the undeliverable simulation alarms were both fixed in
  v0.4.1** — see that section above. They were open limitations of v0.4.0 and are listed there
  rather than duplicated here.

### Breaking

- **2026-09-04 — CMS is now single-environment; the prod stacks are torn down.**
  Spec: `.kiro/specs/2026-09-04-cms-prod-teardown/` (env-collapse child of the
  `2026-09-02-env-collapse` portfolio initiative). Following the 2026-09-02
  domain cutover, the CMS URL now points at the was-staging CloudFront
  distribution in `us-west-2`. The `cms-prod-*` CFN stacks in `us-east-1`, the
  former prod CloudFront distribution, 41 retained DynamoDB tables, and 6 S3
  buckets were removed. The internal SSO edge gate that had fronted staging
  was removed as part of the same cutover. Operators tracking `main` should
  now expect one deploy target (staging) rather than a staging/prod pair.

- **2026-09-05 — The Virtual Fleet Operator (VFO) Tier 2 agent is retired.**
  Spec: `.kiro/specs/2026-09-05-cms-vfo-teardown/`. The `cms-{stage}-bedrock-agents`
  stack (five Bedrock Agents + aliases + `VfoToolsLambda` + retained KB bucket in
  `us-west-2`), plus a Tier 2 residue in `us-east-2` (9 Lambdas, 3 EventBridge
  rules, a Step Function, an EventBridge Pipe, and two artifact tables) are all
  destroyed. The `DEPLOY_BEDROCK_AGENTS=true` gate is retired. The fleet-view
  surface that VFO's `Fleet Command Center` used to serve is now rendered
  deterministically by `services/fleet_intelligence/` (see "Added" below). The
  web-UI ChatAgent's Assistant surface continues to route via CVX AgentCore —
  the VFO retirement is Tier 2 only.

- **2026-09-25 — `DEPLOY_FLEETWISE` env-var guard removed; FleetWise is now unconditional.**
  Spec: `.kiro/specs/2026-09-25-cms-fleetwise-consolidation/` (Option B, revised
  after a Group 1 audit). The `if os.environ.get('DEPLOY_FLEETWISE') == 'true':`
  guard in `app.py` is gone; `FweTelemetryStack` instantiates on every deploy.
  Two sibling Makefile targets (`start-flink-stack-apps` starting 9 apps and
  `start-flink-campaign-sync-processor` starting the 10th) are replaced with a
  single `start-flink-apps` target. `phase-streaming` collapses from four steps
  to three. The `cms-{stage}-fleetwise` CFN stack name and contents are
  unchanged — no destructive CFN operation.

- **2026-08-29 — Vehicle onboard/offboard classification is now vehicle-owned.**
  Spec: `.kiro/specs/2026-08-29-cms-vehicle-classification/`. Every vehicle now
  carries a `dataSource` attribute (`vehicle-telemetry` for onboard FWE-path,
  `cloud-telemetry` for OEM cloud connectors), written by the create endpoint
  the vehicle went through rather than derived at read time. Supersedes the
  cert-follows-model design decision that *"every CMS-native vehicle is a
  `vehicle-telemetry` vehicle by construction"* — the OEM1 admin-add-vehicle
  handler now writes `dataSource` on the rows it creates, so the classification
  survives regardless of ingress path. Pre-cutover rows with `dataSource == null`
  (356 of 357 vehicles live at spec authoring) require reclassification.

- **2026-08-28 — `POST /api/v1/vehicles` now requires `modelManifestName` and rejects `createCertificate`.**
  Spec: `.kiro/specs/2026-08-28-cms-cert-follows-model/`.
  The `POST /api/v1/vehicles` request body now requires a new field `modelManifestName` (string, required, max 128 chars)
  identifying the model manifest under which to provision the vehicle's IoT certificate. The field is resolved against
  the `cms-{stage}-model-manifest` DynamoDB table; requests referencing non-existent or non-ACTIVE manifests return
  HTTP 400 with an actionable error message. Clients must seed at least one ACTIVE model manifest with a non-empty
  `decoderManifestRef` before creating vehicles — see `docs/tech.md` § 5 "Operator prerequisite for vehicle creation" for setup steps.
  
  The `createCertificate` field (previously accepted but ignored) is now explicitly retired. Requests sending
  `createCertificate` in any form (true, false, or any value) return HTTP 400 with message "The `createCertificate` field is retired.
  Vehicles now auto-provision certificates based on the model manifest."

### Documentation

- **2026-08-28 — Positioned CMS as the documented successor path for AWS IoT FleetWise, per AWS's own availability-change notice.**
  Spec: `.kiro/specs/2026-08-28-cms-fleetwise-successor-docs/`.
  README and the CMS Implementation Guide now open with a short "Migrating from AWS IoT FleetWise" block that **quotes AWS's availability-change page verbatim** —
  *"The Guidance for Connected Mobility on AWS provides guidance on how to develop
  and deploy modular services for connected mobility solutions that can be used to
  achieve equivalent capabilities as AWS IoT FleetWise."* — and links to the
  [availability-change notice](https://docs.aws.amazon.com/iot-fleetwise/latest/developerguide/iotfleetwise-availability-change.html).
  Both surfaces also disambiguate **"FleetWise Edge" / "FWE"** (the open-source
  agent at [`github.com/aws/aws-iot-fleetwise-edge`](https://github.com/aws/aws-iot-fleetwise-edge),
  built from source in `deployment/ecr/cms-fwe-agent/Dockerfile`) from the AWS IoT
  FleetWise managed service — a customer arriving from AWS's notice could
  otherwise reasonably conclude CMS depends on the service they can no longer sign
  up for. It does not: no stack imports `aws_cdk.aws_iotfleetwise`, no template
  creates `AWS::IoTFleetWise::*`, and nothing calls `boto3.client("iotfleetwise")`.
  New: [`docs/migrating-from-fleetwise.md`](./docs/migrating-from-fleetwise.md)
  carries the concept map, with both gaps disclosed plainly — **data destinations**
  (FleetWise offers S3 / Timestream / MQTT; CMS pipes IoT Core → MSK → Flink →
  DynamoDB — architecturally different, not missing) and **vision-system data**
  (camera/lidar — not covered by CMS at all).

### Changed

- **2026-09-28 — The iOS driver companion is included in the public release.** For the first
  time, the Meridian Motors Companion source under `clients/ios/` is part of the mirrored
  archive; prior releases (v0.1.x through v0.3.x) shipped the platform without a mobile client.
  The tree was excluded 2026-08-03 pending a tenant-slug rename it depended on; the rename
  landed 2026-08-21, the exclusion outlived its own release condition by five weeks, and this
  release closes it. `clients/ios/art-sources/` (AI-generated Meridian renders) remains
  withheld — that entry is independent, and its own open question (AI-disclosure for generated
  imagery) is unresolved. Per-finding disposition and the executable-guard follow-ons in
  `issues/2026-08-03-ios-tenant-canary-regression/summary.md` and
  `issues/2026-09-28-ios-client-publish-exclusion-stale/report.md`.

- **2026-09-28 — iOS sign-in errors are plain English.** A failed sign-in shows an alert with a
  message mapped from the Cognito error instead of the raw Cognito 400 text. A wrong password and
  an unknown account get the same message, so the screen does not reveal whether an account
  exists. The brand appears once (the logo wordmark), and the controls use the brand color.

- **2026-09-25 — Simulator images republished at `v0.4.0`.**
  `SIM_IMAGE_VERSION` is now `v0.4.0` (`deployment/stacks/_sim_image_config.py`).
  `cms-sim-service:v0.4.0` is built from `6d67193c` (`SIM_IMAGE_SOURCE_COMMIT`), so it carries
  the vehicle-side SOVD handlers and the healthy-trip fix; the previous `v0.3.2` image predates them, so SOVD commands against a
  `v0.3.2` simulator have no vehicle-side responder. `cms-fwe-agent:v0.4.0` has the same
  content as `v0.3.2` (AWS IoT FleetWise Edge v1.3.2). Deployments in the default
  published image mode pull both at the new tag. `deployment/scripts/stage_ecr_resources.sh`
  now stages the `_shared/` overlay the simulator Dockerfile requires.

- **2026-09-20 — Trip-intent parameters take effect on warm-onboard restarts.**
  Spec: `.kiro/specs/2026-09-20-trip-intent-param-contract/`. Starting a trip
  for an onboard (`vehicle-telemetry`) vehicle whose FWE agent was already
  running previously returned `200 {"success": true}` and silently discarded
  the caller's `city`, `route_length`, `safety_scenarios`, and
  `maintenance_scenarios` — the container carried the argv values from its
  first start, so warm restarts ignored the form. The reuse path now applies
  caller-supplied trip parameters on both the CMS `TripSimulatorModal` and the
  CS `SimulateVehicleView` (which post to the same simulation Lambda).

- **2026-09-20 — Transform-manifest contract guards on the Meridian cloud-telemetry path.**
  Spec: `.kiro/specs/2026-09-20-transform-manifest-contract-guards/`. Four
  previously-unowned couplings on the CS-mediated Meridian ingest path are now
  pinned by tests: simulator ↔ manifest `source_path` set (38 source paths,
  all identity mappings, zero gaps against the simulator's emitted dict); IoT
  rule → MSK topic routing (`cms_{stage}_cs_product_meridian_ev_rule` →
  `cs-product-meridian-ev`); manifest ↔ processor pattern
  (`OEMTelemetryProcessor` subscribes to `(cms-telemetry-oem|cs-product-.+)`
  and decodes gzip+base64 before the transform); git-tracked manifest ↔
  deployed S3 copy (byte-identical sha256, via `make sync-manifests` as the
  upload path).

- **2026-08-28 — Removed the inert `signalCatalogArn` field from `deployment/scripts/seed_model_manifests.py`.**
  The field wrote an `arn:aws:iotfleetwise:us-east-1:...:signal-catalog/cms-prod-vss`
  string into a DynamoDB item — metadata only, never invoked as an ARN. In a
  repository AWS now names as the FleetWise-successor path, seeding a FleetWise-
  service ARN as visible metadata implied a dependency a new customer cannot
  satisfy. `docs/tech.md` audit-table entry updated in the same change.

### Added

- **2026-09-01 — Remote vehicle diagnostics via SOVD on the MQTT commands transport.**
  Spec: `.kiro/specs/2026-09-01-cms-remote-diagnostics-sovd/`. Fleet operators can
  now trigger three on-demand operations against any enrolled vehicle: read
  stored DTCs (UDS `0x19 0x02 0xFF`), clear diagnostic information (UDS
  `0x14 0xFF 0xFF 0xFF`), and retrieve freeze-frame data — over the same MQTT
  commands transport CMS already uses. Requests carry a correlation ID and are
  published to `cms/commands/things/<VIN>/executions/<corrId>/request/protobuf`;
  responses land on `.../executions/{corrId}/sovd/response` and are correlated
  back to the caller row. Wire format follows the ASAM SOVD JSON shape
  (ISO 17978-3) for standards-readiness. Fleet-scoped authorization is applied
  at the API edge via `_lib/fleet_membership.py`; per-vehicle rate limits are
  enforced by a shared limiter; response payloads above 100 KB spill to S3.

- **2026-09-02 — Vehicle Diagnostics platform: 9-ECU UDS scan, catalog verdicts, safety-classified routines.**
  Spec: `.kiro/specs/2026-09-02-cms-diagnostics-platform/`. Builds on the SOVD
  transport above to make the vehicle-detail Diagnostics tab a full diagnostic
  surface: coordinated UDS reads across nine simulated ECUs (`ECU_BRAKE`,
  `ECU_ENGINE`, `ECU_POWERTRAIN`, `ECU_PCM`, `ECU_COMM`, `ECU_BATTERY_HV`,
  `ECU_BATTERY_12V`, `ECU_EVAP`, and `ECU_BODY` on extended addressing), DTC
  catalog verdicts, ECU identity + version-drift comparison, and an offered
  routines strip. Each routine carries a `safety_class` (`INERT`, `STATIONARY`,
  or `SERVICE_ONLY`); the fleet-operator surface offers only `INERT`, and
  `STATIONARY` / `SERVICE_ONLY` routines are gated to the dealer-technician
  workflow (see below). Sixty-one tasks, all `[x]`.

- **2026-09-10 — Typed SOVD routine result contracts (six pilot routines).**
  Spec: `.kiro/specs/2026-09-10-cms-sovd-routine-result-contracts/`. Six pilot
  routines emit typed result payloads with matching sim producers and CMS + DMS
  renderers: `lamp_self_check`, `o2_heater_check`, `evap_leak_test`,
  `abs_pump_cycle`, `pack_isolation_test`, `cell_balance_check`. A drift-guard
  script (`scripts/verify_renderer_parity.py`) keeps the CMS-side and DMS-side
  renderers byte-identical. **Partial**: 12 additional routines are enumerated
  in the catalog but do not yet have typed schemas or renderers — the session
  log renders the raw sidecar payload verbatim for those.

- **2026-09-10 — CMS ↔ DMS diagnostic sessions (v1.5).**
  Spec: `.kiro/specs/2026-09-10-cms-dms-sovd-diagnostic-sessions-v1.5/`.
  Individual routine runs on a vehicle correlate into a UI-level "session" via
  an optional `session_id` attribute on the existing `cms-{stage}-storage-commands`
  rows (no new table). CMS's fleet-operator persona can now dispatch a
  diagnostic session — DTCs, freeze frames, routine transcripts — to the paired
  Dealer Management System (DMS) accelerator's Service view, where a dealer
  technician picks it up and can run `STATIONARY` / `SERVICE_ONLY` routines the
  fleet-operator surface hides. The sidecar's response payload is now persisted
  on the command row (previously discarded) and rendered in the session log.

- **2026-09-25 — Diagnostics tab redesigned around the diagnostic session.**
  Spec: `.kiro/specs/2026-09-24-cms-diagnostics-tab-ia-redesign/`. Top to bottom, the tab
  shows a health strip (`DiagnosticsHealthStrip`, with the single **Run diagnostic scan**
  button and **Dispatch to service**), the self-test routines, the sessions table
  (`DiagnosticSessionsTable`), DTC history, and technician detail. A session's detail
  (`SessionDetailView`) opens in a modal. The poll lives on the panel, so a scan keeps
  running while the modal is closed. `RoutineOffering` owns the
  INERT / STATIONARY / SERVICE_ONLY gate. Fixes from the first browser UAT
  (`issues/2026-09-25-diagnostics-ia-uat-defects/`): commands-API rows are normalised once
  at fetch, so sessions group correctly and scans render per ECU. The health strip makes no
  claim while history is loading. Session status reads each routine's latest attempt.
  Review fixes: a scan whose results were offloaded or dropped shows as partial or
  unavailable, never as "No open faults", and only full scans count; self-test failures are
  shown; the STATIONARY prohibition appears once per group. **Dispatch to service** carries
  the vehicle's recorded ACTIVE fault codes, including codes the cloud raises from telemetry
  that no ECU scan returns (marked as not scanned). **View RO** opens the repair order on the
  DMS fleet repair-order page in a new tab: `make regenerate-runtime-config` writes
  `dmsUiOrigin` from the stage's `DMS_UI_CALLBACK_ORIGIN` (https only), and without it the
  repair-order id is shown as plain text.

- **2026-09-02 — Fleet Intelligence surfaces under `/fleet-intelligence/*`.**
  Spec: `.kiro/specs/2026-09-02-cms-fleet-intelligence-v1/`. The flat 15-item
  nav is regrouped around four sections with fleet as a filter. New routes:
  `/fleet-costs` (cost-per-mile with per-OEM dimension, over the existing
  `/api/v1/tco/*` route family), `/pm-compliance` (preventive-maintenance
  scheduling by mileage / engine-hours / calendar), `/fleet-rebalancing`,
  `/warranty` (read-only recalls + coverage), and — added by the follow-on
  `.kiro/specs/2026-09-14-cms-fleet-lifecycle-view/` — `/fleet-intelligence/lifecycle`
  for per-vehicle sell-timing analysis (deterministic linear-fit of maintenance
  cost vs. straight-line depreciation, returning crossover month, fit R², and
  provenance). `/fleet-intelligence/lifecycle` is now the root landing route
  after the VFO teardown swapped it in for the retired Fleet Command Center.

- **2026-09-10 — Fleet Intelligence consumes ADP curated products via cross-region Athena.**
  Spec: `.kiro/specs/2026-09-10-cms-fleet-intelligence-adp-consumer/`.
  `services/fleet_intelligence/adp_source.py` reads maintenance cost per vehicle
  per month from ADP `service_records` + `charging_sessions` + `energy_usage`
  via the cross-region Athena workgroup `cms-{stage}-analytics` in `us-east-1`.
  Replaces the empty local DDB stubs Fleet Intelligence v1 shipped over.
  Requires Lake Formation grants on the ADP producer's side and a cross-account
  KMS decrypt scoped via `kms:ViaService=s3.us-east-1.amazonaws.com`. Fifty
  tasks; two `[!]` are operator/live-verification carry-forwards, not code.

- **2026-09-26 — Fleet Intelligence lifecycle view across all ADP vehicles.**
  `GET /api/v1/fleet-intelligence/lifecycle?scope=adp` returns a lifecycle rollup over every ADP
  vehicle (about 4.7M VINs in staging), by model and model year, for `platform-admin` only; other
  callers get 403. The rollup is precomputed hourly (EventBridge rule `FleetAdpRollupRefreshRule`)
  and never queries Athena in the request path; a missing artifact, or one older than 26 hours,
  returns 503 with the last `computedAt`. ADP carries no purchase price, so the rollup assumes
  60,000 USD depreciated straight-line over 120 months and returns that assumption with every
  result. `FI_LIFECYCLE_WINDOW_MONTHS` (default 36) sets the window for both scopes. The
  Lifecycle page has a "CMS fleets | All ADP vehicles" toggle for admins, and the fleet picker is
  locked while the ADP scope is shown. The Fleet Intelligence role gets `DESCRIBE` on
  `adp_{stage}_dimensions` and `SELECT` on its `vins` table only. See
  `services/fleet_intelligence/README.md` § ADP Scope.

- **2026-09-26 — The Meridian iOS app shows diagnostics Findings.** The Alerts tab renders the
  `health.diagnostics` Finding kind (active DTCs reported by the AVX Tier 2 diagnostics component)
  with its own icon and title, and any Finding kind the app does not know renders as a generic
  card instead of failing to decode.

- **2026-09-04 — Connected Services portal — Cognito-gated SPA on its own subdomain.**
  Specs: `.kiro/specs/2026-09-04-cms-connected-services-portal-v2/`,
  `.kiro/specs/2026-09-14-cs-portal-data-model-backend/`. New standalone
  frontend at `modules/connected_services_ui/`, deployed by a new
  `cms-{stage}-connected-services-ui` CFN stack behind its own CloudFront
  distribution. Six data-model surfaces read directly from CMS's deployed
  `data_processing_api.py` (`cms-{stage}-data-processing-api`) — no new data
  store — namely: **Signal Catalog** (302 signals in a VSS-style tree, grouped
  by 24 functional domains), **Vehicle Models** (8 model manifests),
  **ECUs** (9 distinct, de-duplicated from 65 raw entries),
  **Decoder Manifests** (2), **Data-Collection Campaigns** (list + drill-in
  detail, restructured by the 2026-09-20 spec below), and **Simulation** (see
  Telemetry Source Modes in the README).

- **2026-09-10 — Connected Services subscription plane: subscribers, products, availability.**
  Spec: `.kiro/specs/2026-09-10-cms-connected-services-subscriptions/`. New
  `services/connectors/subscriptions/` module ships a `Subscription` / `Product`
  / `VehicleAvailability` backend, an external `subscriber` Cognito group plus
  `custom:subscriptionIds` claim, and a subscriber-persona UI
  (`DataProductsView`, `SubscriberLookupView`, `AvailableVehiclesView`). Three
  seeded products: telemetry (high-frequency), diagnostics-only (sourced from
  the existing DTC / maintenance-alert pipeline), and charging-session (sourced
  from existing charging tables). **Partial**: `DataProductsView` renders from
  a browser-side fixture and falls back to fixture data when no endpoint is
  configured; the "Create data product" modal is a UI-shape stub (no submission
  target, no persistence, no validation beyond required-field disable) — so
  the data-product **definition** layer is browser-only in this release. The
  read paths, subscription CRUD, availability marking, and consumption round
  trip are real.

- **2026-09-10 — CMS-side subscription consumer.**
  Spec: `.kiro/specs/2026-09-10-cms-connected-services-consumer/`. A CMS-owned
  subscriber identity plus one read-through proxy Lambda plus a CMS Fleet
  Manager portal surface, all consuming a Connected Services telemetry feed via
  the same routes the producer spec creates. Mirrors the existing DMS-proxy
  pattern in `main_api/index.py`; demonstrates end-to-end that "the platform
  produces a feed, and the platform's own operational surface pulls it back"
  without inventing a second integration idiom.

- **2026-09-11 — CS-mediated Meridian ingestion (Pattern 2).**
  Spec: `.kiro/specs/2026-09-11-cms-cs-meridian-ingestion/`. Symmetric with the
  existing OEM1 cloud path but with CS as the intermediary: external OEMs
  (here, a simulated Meridian producer) publish INTO Connected Services; a
  scheduled puller Lambda (1-min cron) reads `cs-source-telemetry`, normalizes
  to canonical shape, and writes to `cms-storage-telemetry`. Complements
  Pattern 1 (third-party subscribers consuming CMS data via the subscription
  plane above). Ships the `deployment/stacks/meridian_ingestion_stack.py` +
  `services/connectors/subscriptions/` puller and `services/data_processing/manifests/meridian-ev-transform.json`.

- **2026-09-15 — Connected Services campaign ownership and per-vehicle assignment UI.**
  Specs: `.kiro/specs/2026-09-15-cms-cs-campaign-ownership/`,
  `.kiro/specs/2026-09-20-cs-campaigns-screen-restructure/`. Campaigns carry an
  `owner` attribute (`oem` vs internal CMS); only `owner == "oem"` campaigns
  are visible in the CS portal. The CS Data Collection Campaigns screen now
  lists one row per campaign definition with drill-in per-campaign detail
  showing definition (decoder manifest, collection scheme, category), signals
  resolved against the signal catalog (grouped by `signal_group`), coverage
  (per-campaign ECU roster, sourced from `signalsToFetch` for UDS campaigns),
  and per-vehicle Assign / Unassign actions. Assignment sends the VIN, never a
  `vehicleId`, and refuses when no VIN is on record. Simulation is now gated on
  a campaign being assigned to the target vehicle (previously a dead guard
  present in source but bypassed in the deployed artifact).

- **2026-09-19 — CS Trip Simulator parity on the Simulate Vehicle screen.**
  Spec: `.kiro/specs/2026-09-19-cs-trip-simulator-parity/`. The CS
  `SimulateVehicleView` now offers the same trip-intent controls as CMS's
  `TripSimulatorModal`: city (7 real cities), route length (5 presets, 10–60
  GPS points), and safety / maintenance scenario multiselects. The `mode` and
  `rule_name` remain server-derived from the vehicle's `dataSource` per the CS
  wrapper's authorization design (`connected-services` callers do not choose
  transport) — only trip-intent parameters are caller-supplied.

- **2026-09-01 — Campaign assignment is part of Create Vehicle; simulation is gated on it.**
  Spec: `.kiro/specs/2026-09-01-cms-campaign-follows-enrollment/`. The Create
  Vehicle API and UI wizard accept an optional campaign selection at
  enrollment; the Trip Simulator no longer completes successfully with zero
  telemetry when a vehicle has no campaign assigned (the FWE agent's CAN reads
  are discarded without a campaign, and this failure previously surfaced
  nowhere). Operator override
  `deployment/scripts/deploy_vehicle_campaign.py` remains as an out-of-band
  retro-assignment tool.

- **2026-08-04 — Vehicle presence separated from trip lifecycle; ECU sidecar is now resident.**
  Specs: `.kiro/specs/2026-08-04-cms-vehicle-trip-lifecycle-split/`,
  `.kiro/specs/2026-08-19-cms-vehicle-ecu-presence-resident/`,
  `.kiro/specs/2026-08-19-cms-connection-status-single-source/`. A parked
  FWE-path vehicle now stays commandable outside a trip. The `vehicle-ecu`
  sidecar rides on the `fwe-agent` task definition and stays subscribed to
  `cms/commands/…` across trip boundaries, refreshing `lastSeenAt` on a 60 s
  heartbeat. `connectionStatus` is now single-source-of-truth: the trip worker
  no longer competes with the presence sidecar for writes, and the fleet-active
  count and web `calculateVehicleStatus` consult the same staleness rule as the
  vehicle-live-state read path (~120 s demotion).

### Added
- **2026-08-10 — Demo identity model Group E: auto-sign-in on landing + persona switcher in account dropdown.**
  Spec: `.kiro/specs/2026-08-05-cms-demo-identity-model/` Group E (Interpretation A) + Fix Group E.
  Two staging-only UX features, both gated on `runtimeConfig.demoPasswords` (absent on prod):
  (1) **Auto-sign-in on landing**: on a fresh page load to the staging app, when `demoPasswords` is
  present and `showDemoButtons=true`, the app automatically signs in as the last-used persona
  (`localStorage['cms.lastPersona']`) or defaults to `FleetManager@example.com`. Shows a loading
  spinner rather than flashing the login form. Setting `sessionStorage['cms.suppressAutoSignIn']`
  (set on sign-out) skips auto-sign-in for the current tab session; closing and reopening the tab
  re-enables it.
  (2) **Persona switcher in the account dropdown** (Fix Group E, same day per UX feedback):
  Persona items (🚛 Fleet Manager, 🎧 Agent, 🔬 Product Engineer, 📋 Dispatcher) appear at the
  top of the existing account dropdown menu (`profileActions` in `App.tsx`). Clicking a persona
  calls `simpleAuth.login(email, password, false)` via the existing Path A credential path;
  writes `cms.lastPersona` (email only, never password) to localStorage. Current persona shown
  as disabled with "(current)". Failed switches preserve the current session. Component is
  entirely absent on prod (demoPasswords absent from `runtimeConfig.json`).
  Note: the initial Group E implementation used a separate absolute-positioned overlay (three
  vertical dots) — that was replaced with the dropdown integration per UX feedback the same day.
  Security properties: credentials read from `runtimeConfig.demoPasswords` at click/effect time
  only; never stored in state, props, localStorage, or sessionStorage. The same accepted risks from
  2026-08-07 apply (SSO-gated `runtimeConfig.json` is not a permanent credential boundary). New
  vitest tests: 10 E1 auto-sign-in cases + 15 Fix-Group-E dropdown integration cases
  (replacing 12 overlay tests) — 50+ auth-related tests total.

### Security
- **2026-09-26 — The commands API sends to the vehicle it authorized, and geofence routes are authorized.**
  Issue: `issues/2026-09-26-commands-api-body-vin-bypasses-fleet-check/`.
  `POST /api/commands/{vehicleId}` checked fleet membership on the path `vehicleId` but published
  to the FleetWise topic for the `vin` in the request body, so a caller authorized for one
  vehicle could send a command to a vehicle in another fleet. The topic VIN now comes from the
  authorized `vehicleId`; a body `vin` that differs is rejected with 400, for every role. The
  `/geofences` routes performed no caller authorization; they are now authorized per vehicle,
  and creating or deleting a geofence needs write rights.
- **2026-09-26 — Fleet Intelligence routes enforce the caller's fleet scope.**
  Issue: `issues/2026-09-25-fleet-intelligence-routes-trust-caller-fleet-id/`. Every
  `/api/v1/fleet-intelligence/*` route scoped its data by the `fleetId` the caller sent and
  never checked it, so any signed-in user could read any fleet, or every fleet by passing
  `fleetId=__all__` or omitting it. Each route now checks the requested scope against the
  caller's Cognito groups and `custom:fleetIds` (`services/fleet_intelligence/_auth.py`):
  `platform-admin` and `fleet-viewer` keep cross-fleet access; `fleet-operator`,
  `fleet-guest` and `dispatcher` see only the fleets in `custom:fleetIds`; any other caller
  gets 403. Completing a PM schedule checks the schedule's own fleet. A test enumerates the
  routes from `ui_stack.py`, so a new route cannot ship outside the check.
- **2026-09-25 — The `meridian.driver` demo persona is a driver of one vehicle, with no owner standing.**
  Its `custom:customerId` gave it owner standing over every vehicle under that customer, so
  it saw findings for a vehicle it does not drive. The claim is removed, and
  `assign_standing_claims.py` no longer maps it; a test fails if it is mapped again.
- **2026-08-31 — Simulation API is fleet-scoped across 12 routes; the `/faults` fail-open is closed.**
  Spec: `.kiro/specs/2026-08-31-cms-sim-api-fleet-scoping/`; superseded issue
  `issues/2026-08-11-simulation-api-no-group-authorization/`. Eleven of the 12
  simulation-API routes previously performed no group or fleet check
  whatsoever — any authenticated pool user could start/stop entire ECS
  simulation clusters. The 12th route (`/vehicle/{vehicleId}/faults`) carried
  a fail-open pattern (`_is_admin = "platform-admin" in _user_groups or not _user_groups`) —
  the same pattern the `main_api` P0 removed. Now: all 12 routes read caller
  identity, resolve VIN → fleet via the `vehicleId-index` GSI, and deny when
  the caller's `custom:fleetIds` do not intersect the target VIN's fleet;
  `/faults` fail-open is closed. Ports the `_lib/fleet_membership.py` helper
  into the sim Lambda via a new `_bundle_sim_lambda()` in `simulation_stack.py`.
  Route-coverage and fail-open-absence invariants are pinned by
  `test_route_coverage_invariant` and `test_no_fail_open_invariant`.

- **2026-09-27 — The iOS app reads only the signed-in user's own Findings and vehicle.** The
  Alerts tab reads Agent Findings from `GET /findings/me`, which derives the caller from the token,
  so the app no longer names an owner. A signed-in user with no vehicle of their own no longer
  falls back to the demo vehicle `VEH-0025`: vehicle reads and the telemetry socket are skipped,
  booking refuses, and the Acquire flow never uses the demo identity. Issues:
  `issues/2026-09-25-ios-findings-owner-id-is-email/`,
  `issues/2026-09-27-ios-alerts-tab-stuck-without-vehicle-context/`. Known limitation: the voice
  session and the Assistant tab still use the demo vehicle.

- **2026-08-10 — DTC endpoint family now enforces fleet ownership (IDOR).**
  Issue: `issues/2026-08-10-dtc-endpoint-idor/`. `GET /api/v1/vehicles/{id}/dtcs`,
  `PATCH .../dtcs/{dtcId}`, and `POST .../dtcs/{dtcId}/schedule-service`
  previously carried a role check (`_deny_viewer()`) but no scope check — they
  never asked whether the caller's fleet owned the vehicle whose ID was in the
  path. Distinct from the same-day `main_api` fail-open P0: fixing defaults
  did not reach a check that was never written. All three routes now resolve
  the vehicle, return 404 if the row is absent, 403 if it carries no
  `fleetId`, then call `_check_fleet_access`. `platform-admin` retains
  cross-fleet access. Fleet-scope tests added on the read path (no such test
  existed).

- **2026-08-23 — Fleet-aggregate GET routes now require `platform-admin` or `fleet-viewer`.**
  Issue: `issues/2026-08-23-fleet-endpoints-missing-route-authz/`.
  `GET /api/v1/decision-journal`, `GET /api/v1/fleet-actions`,
  `GET /api/v1/daily-briefing`, and `GET /api/v1/fleet-health` previously
  returned 200 with a bare `table.scan()` — any principal past the API-GW
  authorizer (scoped fleet-operator, fleet-guest, driver, consumer) received
  full cross-fleet aggregate data. A uniform `has_unscoped_access` gate is now
  applied at the top of each of the four routes; scoped principals receive 403.

- **2026-09-03 — Fleet-actions approve/reject now require `platform-admin`.**
  Issue: `issues/2026-09-03-fleet-actions-approve-reject-missing-authz/`.
  `POST /api/v1/fleet-actions/{id}/{approve|reject}` — the write half of the
  same family covered by the 2026-08-23 GET pass — went straight from path
  parsing to `table.scan` + `update_item` with no authorization. Its only
  in-tree caller was the Fleet Command Center panels deleted by
  `.kiro/specs/2026-09-02-cms-fleet-intelligence-v1/`, which changed the
  route's character from "unconsumed" to "unconsumed but internet-reachable
  and mutating." Now returns 403 for non-`platform-admin` callers.
  `has_unscoped_access` was rejected here because `fleet-viewer` is a
  global-read auditor role and granting it write would contradict the
  mutating-route invariant enforced elsewhere in the handler.

- **2026-09-01 — Cognito refresh, ID, and access tokens no longer logged to the browser console.**
  Issue: `issues/2026-09-01-cms-auth-token-logging-and-oauth-hardening/`.
  `SimpleAuthProvider.tsx` previously called `console.log('📥 Auth response:', response)`
  on every successful sign-in; `response.AuthenticationResult` carried
  `AccessToken`, `IdToken`, and the long-lived `RefreshToken`. The refresh
  token is the sharpest edge because the Cognito pool is shared with DMS;
  console output is reachable from browser extensions, screen shares,
  session-replay agents, XSS footholds, and ticket-pasted logs. The log call
  is removed. The same issue records that Hosted-UI `state` and PKCE were
  already fixed under commit `bdba787a` — verified rather than assumed.

- **2026-09-05 — Connected Services portal now enforces real Cognito authentication.**
  Spec: `.kiro/specs/2026-09-05-cms-connected-services-auth-integration/`. The
  v2 portal's earlier stub `getSession()` (reading a `window.__SESSION__`
  global that only the test harness sets) is replaced with real Cognito
  Hosted-UI redirect flow with **PKCE + `state`** hardening, JWT decode, and
  session persistence. Corporate SSO and username/password paths are both
  wired. A DAST Critical `69d7f6e6-01b4-4cb7-8c18-19947fc211d8`
  (`UnauthWebService`) was cleared on operator direction as part of this
  remediation.

- **Demo Cognito credential was plaintext in CloudFormation template; now rotated to Secrets Manager.**
  `deployment/stacks/ui_stack.py` was passing the demo credential (`FleetManager@example.com` password)
  to CloudFormation as plaintext in three locations: `DefaultUserResource` `TemporaryPassword`,
  `SetPermanentPasswordResource` `Password`, and `CfnOutput` `DefaultUserPassword`. The output was
  the most severe exposure — `cloudformation:DescribeStacks` is granted more broadly than
  `GetTemplate`, and the value was rendered on the stack's Outputs tab. Remediated 2026-08-05 by
  moving credential generation to Secrets Manager (`cms-{stage}-demo-user-password`) and applying
  it via a dedicated custom-resource Lambda. The plaintext was never baked into the deployed stacks
  — synthesis now fails with `ValueError` if a plaintext credential reaches the template. Both
  staging and prod were deployed and rotated on 2026-08-05; `UserLastModifiedDate` confirms the
  credential changed on both. Spec: `.kiro/specs/2026-08-04-cms-demo-credential-out-of-template/`.
- **Prod driver-self guard was inert for 18 days; now fixed and fail-closed.**
  `DRIVER_SELF_GUARD_ENABLED=true` was committed to `deployment/config/prod.env` on
  2026-07-16 and prod was deployed on 2026-07-29, yet the deployed Fleet API Lambda
  still reported `false` on 2026-08-03 — the value is read from the deploying shell's
  environment and defaulted to a silent `'false'`, so a deploy that bypassed the
  env-extracting Make target shipped the control off with no error and an
  `UPDATE_COMPLETE` stack. Remediated by a targeted `cms-prod-ui` deploy; prod now
  reports `true`. `deployment/stacks/ui_stack.py` now **fails synth** rather than
  defaulting to `false` on any stage outside `{"", dev, development, local, test}`,
  so this cannot silently recur (23 tests in
  `deployment/stacks/test_driver_self_guard.py`). Issue:
  `issues/2026-08-03-prod-driver-self-guard-inert/`.
- **2026-08-07 — Demo identity model: one-click login via `runtimeConfig.demoPasswords` (staging only); fail-open authz defaults closed.**
  Spec: `.kiro/specs/2026-08-05-cms-demo-identity-model/`. **Path A design** (chosen 2026-08-07 after user direction): one-click quick-login buttons on staging submit the demo password from `runtimeConfig.demoPasswords`, a map injected by `make regenerate-runtime-config` post-deploy. The file is behind CloudFront + SSO, so only users who pass that sign-on can fetch it; however, once fetched, the password authenticates to the public `cognito-idp:InitiateAuth` indefinitely until rotation. **Accepted risks**: (1) SSO-authenticated users can fetch the password from outside the gate. (2) Rotation via `rotate_demo_login.py` is the mitigation. (3) Threat surface is SSO-authenticated users only; post-departure abuse is time-bounded to rotation. (4) Staging bundle-to-prod cross-contamination is blocked by per-stage `runtimeConfig.json` generation and built-asset credential guards. **Components**: (1) All four demo persona passwords are CDK-generated into Secrets Manager (not hardcoded in templates); invalid plaintext in any asset is caught by a guard that runs at deploy time and fails closed. (2) Two fail-open authorization defaults closed: groupless tokens no longer default to `platform-admin`; fleetless tokens no longer get unscoped cross-fleet access. (3) Four demo personas de-privileged: `FleetManager@example.com` moves from `platform-admin` to `fleet-operator` on staging; other personas assigned minimum groups (`connect-agent`, `product-engineer`, `dispatcher`). All passes 87 tests (36+29+21+1 cycles). Deployed to staging 2026-08-07. The endpoint-based design (persona-session) was designed, security-reviewed twice, then reverted in favour of this simpler shape per user direction. See spec decisions.md § "Reverting the 2026-08-06 endpoint design; restoring Path A".

### Changed
- **Prod sync completed** (spec `.kiro/specs/2026-07-16-cms-prod-sync-and-demo-runbook/`).
  All eight prod stacks reconciled against `main`: `cms-prod-ui` (driver-self guard),
  `cms-prod-commands` (remote-commands `NameError` fix — `legacy_topic` hoisted out of a
  conditional so the response and DDB row agree on the reachable topic), and
  `cms-prod-simulation` (sim container images `v0.2.6` → `v0.2.8`) deployed;
  `storage`, `data-processing`, `ws-fanout` and `flink` were already in sync; `msk` had
  only a cosmetic Outputs-ordering difference.
- DTC-dedup backfill applied to prod: 8 duplicate groups collapsed, 12 rows removed
  (734 → 722), 0 errors, verified by a follow-up dry-run reporting 0 groups.
- Deleted the orphaned pre-rename UI frontend bucket left behind by the FrontendBucket
  region-suffix rename (19 objects) after confirming it was referenced by no
  CloudFormation stack and was not a CloudFront origin. Marked
  `docs/DEPLOYMENT.md` § "Renaming a UI FrontendBucket" as EXECUTED.

### Fixed
- **2026-09-25 — Healthy simulated trips no longer raise P0299, P0562 or P0001.** Random
  faults are off by default, and healthy telemetry values sit outside every rule's band. The
  published `cms-sim-service:v0.4.0` image is built from this source.
- **2026-09-25 — Temperature thresholds match the °F signals.** Issue:
  `issues/2026-09-25-coolant-overheat-threshold-unit-mismatch/`. The coolant overheat P0 rules
  compared °C thresholds against a °F signal, so normal readings raised P0 alerts. The event
  catalog thresholds, and the EV battery-cooling and motor-temperature thresholds in the Flink
  `MaintenanceProcessor`, are now in °F.
- **2026-09-25 — The Fleet Intelligence lifecycle landing no longer times out.** Issue:
  `issues/2026-09-25-fleet-lifecycle-athena-queue-delay-504/`. Athena's on-demand queue time is
  unbounded and API Gateway stops at 29 s, so `/fleet-intelligence/lifecycle` returned 504
  whenever the queue spiked. The lifecycle, cost and per-vehicle lifecycle routes now read
  cached portal-wide inputs from S3, narrowed to the requested fleet. An EventBridge rule
  refreshes the cache; a missing, stale (over 6 h) or malformed cache falls back to a live read
  that writes it through.
- **2026-09-25 — Status badges read the backend's actual casing.** Fleet, driver, simulation and
  trip views compared `status` against one casing while the backend stores another (fleets and
  drivers lowercase, trips uppercase), which showed warning icons on healthy fleets and
  "active" badges on completed trips. Comparisons are now case-insensitive.
- **2026-09-25 — UDS fault injection produces DTCs on AL2023 kernel 6.1.186.** The FWE sim host
  could not build `can-isotp` because that kernel's `can_skb_priv` has no `skbcnt`; the host
  build now patches it.
- **2026-09-26 — The Meridian iOS app no longer aborts right after sign-in on a 0 Hz audio device.**
  Issue: `issues/2026-09-25-ios-voice-audio-engine-crash-on-zero-hz-input/`. The audio graph was
  built before the audio session was configured; on devices that report a 0 Hz format at that
  moment, AVFAudio raised an exception no Swift `catch` can stop. The graph is now built only
  after the session is active, and an unusable input or output format becomes a Swift error, so
  the app continues text-only.
- **2026-09-26 — iOS Controls work for drivers again.** Issue:
  `issues/2026-09-26-ios-controls-403-driver-self-commands-api/`. The commands API refused every
  driver token, so the Meridian app's Controls sheet (lock, remote start, preconditioning,
  hazards, find my vehicle, charge door) showed a 403. A driver can now list those six commands,
  send them to the vehicle their active driver record is assigned to, and read the history of
  commands they issued. Every other command route still refuses driver tokens.
- **2026-09-25 — iOS Agent Findings load and read cleanly.** The Alerts tab requested findings
  under the sign-in email, which the findings routes refuse, so every user saw "Couldn't load
  agent findings." It now uses the `custom:customerId` and `sub` claims. Cards no longer repeat
  detail, evidence is readable, routine findings carry no actions, and the section's inset
  matches the Alerts tab. The sign-in screen's text is readable in light mode.
- Amazon Location HERE maps on prod: two-tier map auth (authenticated preferred, guest fallback aligned with `cms.allow_unauth_map_auth=true`, OSM ultimate fallback) plus map-config race fix for four map components that were missed in commit `2f5c435`. Also purges stale `authToken`-without-`idToken` sessions on init and removes the legacy `demo-token` synthetic-session code path. Spec: `.kiro/specs/2026-07-16-cms-demo-mode-maps-osm-fallback/`.

- **2026-09-28 — A Flink restart no longer brings back cleared DTCs.** Issue:
  `issues/2026-09-25-flink-maintenance-restart-replays-retained-topic/`. After a restart the
  maintenance processor re-read the retained telemetry topic, so cleared DTCs came back as ACTIVE
  and their alerts and actions fired again. It now starts from its committed Kafka offsets (latest
  if none), skips a report that is not newer than the code's last clear, updates an ACTIVE row only
  from a newer report, and takes `firstSeenAt`/`lastSeenAt` from the report's own time. One UDS
  poll that reports several codes writes one row per code, and a skipped report writes no alert or
  action. The row key is unchanged.

- **2026-09-27 — The iOS Alerts tab loads for a user with no vehicle.** Signed in without a
  vehicle of their own, the tab showed its loading skeleton forever. It now renders Agent Findings
  whatever happens to the vehicle lookup, and says "all clear" or "no events" only after a
  successful read for that vehicle. The Vehicle and Service tabs show a no-vehicle notice.

- **2026-09-26 — The Meridian iOS app no longer crashes on a real device when the voice session
  starts.** The voice player was connected with a 16-bit integer format, which real devices reject
  with an exception Swift cannot catch (the simulator accepts it). It now connects with the
  standard 32-bit float format and converts each audio chunk.

- **2026-09-26 — Fleet Intelligence pages load for fleet-scoped roles.** The fleet picker defaulted
  every role to "All fleets", which the fleet-scope check now refuses for `fleet-operator`,
  `fleet-guest` and `dispatcher`, so their first Fleet Intelligence page returned 403. The picker
  now defaults those roles to their first fleet and does not offer "All fleets".

## v0.2.7 — 2026-07-14

### Documentation

- **Implementation Guide refresh for v0.2.x architecture** — all 14 published
  chapters updated to match the current release (was last substantively
  updated at the v0.1.x / 6-stack era). Preserves existing v1.3.0 content
  (FleetWise, remote commands, geofencing, FWE v1.3.2) and adds the
  current-release deltas: 14-stack architecture (Bedrock agents, OEM cloud
  connector, WebSocket fan-out, commands, simulation stacks);
  phase-foundation/streaming/seeds/services deployment recipe; three-mode
  telemetry ingestion (MQTT Direct, FleetWise Edge, OEM Cloud); in-UI
  conversational fleet operations (Amazon Bedrock agents + AgentCore text
  runtime + automotive knowledge-base grounding); fleet bulk lifecycle and
  platform-admin/fleet-operator/fleet-viewer roles; driver self-vehicle-claim;
  expanded security chapter (Cognito groups, CDK context flags, WebSocket
  `$connect` JWT authorizer, encryption, bucket retention); split cost model
  (telemetry-processing vs. other components); expanded prerequisites (Java
  11, Yarn 4/Corepack), region posture, troubleshooting entries, and developer
  extension patterns. Diagrams are unchanged pending a follow-on figure
  refresh. README + `documentation/deployment-guide.md` also refreshed;
  the latter now redirects to `docs/DEPLOYMENT.md` as the canonical runbook.

### Added

- **7 new demo-clip scenarios** for the iOS voice-assistant persona demo:
  brake soft pedal, recall check, where nearby, temp gauge red, last
  serviced, DTC P0420 explain, engine rough — each with fleet/OEM/rental
  persona variants (42 total `.wav` clips).

### Fixed

- **CCPPanel double-init crash on route remount** — Amazon Connect Streams'
  `window.connect.core` singleton survives React remounts, but the
  component's per-instance init flag did not; re-navigating to a page
  hosting `CCPPanel` threw "Attempted to call initCCP when an iframe
  generated by initCCP already exists." Now checks the global SDK state
  before re-initializing.
- **Driver account panel false "no account provisioned"** — the lookup
  derived the expected Cognito email purely from a `firstName.lastName`
  convention; persona drivers with a different stored email (e.g. a
  seeder-set address that doesn't follow the naming convention) never
  matched despite a working Cognito account. Now prefers the driver
  row's stored `cognitoEmail`/`email` field.
- **DTC dedup with first/last-seen + occurrence count + Schedule Service action** — processor-sourced
  DTC rows now follow a dedup model: one ACTIVE row per `(vehicleId, code)` instead of accumulating
  duplicates per detection. New attributes on rows:
  - `firstSeenAt` / `lastSeenAt` — set on initial create, refreshed on each re-detection
  - `occurrenceCount` — incremented on each upsert; tracks detection frequency
  - `activeCode` — sparse GSI partition-key; enables O(1) dedup lookup; removed on CLEAR
  - New `active-code-index` GSI on dtc-history keyed `(vehicleId, activeCode)` with projection ALL
  
  Implementation uses Query + UpdateItem-or-PutItem in `MaintenanceProcessor.upsertActiveDtc` helper;
  legacy rows without a `source` attribute are preserved unchanged. See `modules/flink/README.md`
  § "DTC dedup" for the full model.

- **Backfill script for existing duplicates** — `deployment/scripts/backfill_dtc_dedup.py` collapses
  pre-existing ACTIVE duplicates (groups by `(vehicleId, code, source)`, keeps earliest
  `firstSeenAt` winner, sets `lastSeenAt` to latest, `occurrenceCount` to group size). Dry-run
  by default; `--apply` is the mutating step. Idempotent. See runbook at
  `docs/runbooks/dtc-dedup-backfill.md`.

- **DTC Schedule Service action** — new `POST /api/v1/vehicles/{vehicleId}/dtcs/{dtcId}/schedule-service`
  endpoint creates a service-history row with `relatedServiceId` but leaves the DTC ACTIVE
  (decoupled from clear). UI includes "Schedule Service" button on ACTIVE rows in VehicleDTCsTable.
  Allows operators to plan service while the fault is still live.

- **UI columns for dedup metadata** — VehicleDTCsTable now shows:
  - First seen — `firstSeenAt` timestamp
  - Last seen — `lastSeenAt` timestamp (updated on each re-detection)
  - Detections — `occurrenceCount` as a numeric badge (blue if > 1)

### Breaking changes

- **WebSocket API now requires authentication on `$connect`.** The CMS WebSocket
  API (`wss://.../live`) previously accepted anonymous upgrade requests on all
  routes. `$connect` now requires a Cognito JWT passed as `?token=<jwt>` on the
  upgrade URL, validated by a Lambda REQUEST authorizer against the User Pool
  JWKS endpoint. Anonymous clients receive **HTTP 401** on the upgrade. Demo
  deployments may opt in to anonymous WebSocket via
  `cdk synth --context cms.allow_unauth_websocket=true`. Operators with an
  anonymous-WebSocket dependency must either set that flag or update clients to
  pass the JWT. `$disconnect`/`$default` are unchanged (they run only on
  already-authorized connections per the AWS WebSocket-API design).

## v0.2.6 — 2026-06-15

### Fixed

- **Flink stack cold-region deploy race** — first-time deployments into
  a region never previously used (e.g. `ap-northeast-1`) failed with
  `InvalidRequest: Please check the role provided or validity of S3
  location ... unable to get the specified fileKey:
  jars/cms-telemetry-processor-1.0.0.zip` on the `SimulatorPreprocessor`
  Kinesis Analytics application. Root cause: the 9 Flink apps are
  serialized via an `add_dependency` chain (added in v0.2.3 to avoid KDA
  control-plane rate-limiting), but the first app in the chain
  (`SimulatorPreprocessor`) only had an *implicit* dependency on the JAR
  bucket — not on the `BucketDeployment` custom resource that *uploads*
  the JAR into it. In a warm region the upload Lambda finishes before
  KDA validates the `fileKey`; in a cold region the Lambda's cold-start
  plus cross-region asset handshake lost the race, and KDA's strict
  `CREATE_APPLICATION` validation failed, rolling back the whole stack.
  Fix: `flink_stack.py` now adds an explicit
  `simulator_preprocessor.node.add_dependency(FlinkJarDeployment)` so
  the JAR upload provably completes before the first KDA app is created.
  The other 8 apps inherit the dependency transitively via the existing
  serialize chain. Verified via `cdk synth` — `SimulatorPreprocessor`'s
  `DependsOn` now includes the BucketDeployment custom resource + its
  AwsCliLayer. Affects every first-time-region deployment of v0.2.x.

## v0.2.5 — 2026-06-15

### Documentation

- **README Cost section refresh**: the prior table dated October 2024
  pre-dated the Bedrock multi-agent stack, the OEM1 cloud-telemetry
  connector, the 9 additional Flink applications, and the ECS Fargate
  services for simulation / commands / WebSocket fanout. Customers
  evaluating the project against the old "$410/mo" headline would have
  significantly underestimated the v0.2.x deployment cost. This release
  preserves the v0.1.x baseline table (still accurate for the core
  infrastructure components it lists) but adds three new line items
  for the components introduced since: Bedrock invocation
  (usage-dependent, see Bedrock pricing page), ECS Fargate (4
  always-on tasks), and additional KDA Flink apps (~9 × 1 KPU 24/7
  ≈ $972). The headline copy is rewritten to make the baseline-vs-v0.2.x
  framing explicit and points customers at current AWS pricing pages
  for usage-dependent components.

- **README Service Limits — KDA quota fix**: prior text said
  "Kinesis Data Analytics: Default limit of 8 applications per region"
  with no callout that this Guidance now ships 10 Flink applications.
  Fresh customers running `make deploy-all` would hit a CFN error on
  the 9th Flink app and have to debug the limit before proceeding.
  Updated to explicitly direct customers to request a Service Quotas
  increase to ≥10 before deploy.

### Repository hygiene

- **`.publish-exclude`** — `docs/api-authorizer-audit.md` added.
  This was an internal audit document authored 2026-06-11 alongside
  the H1 3775026 auth-fix spec; it referenced the HackerOne report
  ID and `.kiro/specs/` paths verbatim. The H1 finding itself is
  CLOSED in v0.2.3 (fix shipped as `2e8c200`), so the audit doc is
  not a live security disclosure — but it is internal-eyes-only
  documentation that should not have shipped to the public mirror in
  v0.2.4. The customer-facing narrative is in CHANGELOG.md
  v0.2.3 § "Security (HackerOne 3775026 + 1 self-discovered)" and
  in `issues/2026-06-11-h1-3775026-cms-template-auth-gaps/summary.md`,
  both of which remain on the public mirror as the resolution-of-record.

## v0.2.4 — 2026-06-15

### Documentation

- **README.md — Option 2 cleanup for fresh customers**:
  - Added `make deploy-bedrock-agents` as an explicit step 5 (between
    `deploy-all` and `bootstrap-demo`). The Bedrock multi-agent stack
    powers the chat-style fleet operator surface; previously this was
    implicit operator knowledge and a fresh customer following the
    README would deploy CMS without working agents.
  - Removed stale `phase5` bullet from the `deploy-all` phase-group
    list — v0.2.3 commit `90fee7c` dropped `phase5` from `deploy-all`'s
    dependency list (the JAR-prune trap fix), so the bullet was
    misleading.
  - Refreshed the per-stack target list in Option 2 step 4: removed
    stale `(pulls in MSK transitively)` from `phase1` (v0.2.3 commit
    `886629f` reordered `phase-foundation` so `phase3` runs **before**
    `phase1`); corrected `phase5` description to "JAR rotation only —
    property maps now sourced from CDK"; added new targets
    `deploy-flink-fast` (v0.2.3 commit `03dd2c8`, ~5 min iteration)
    and `deploy-bedrock-agents`.
  - Replaced Option 4 (v0.1.x-era `cms-dev` prefix, hardcoded
    `us-east-1`, missing 6+ current stacks: no fleetwise, no commands,
    no bedrock-agents, no msk-topics-vpc-provisioner, etc.) with a
    brief pointer to `docs/DEPLOYMENT.md` for advanced per-stack
    control. Following the previous Option 4 produced a non-working
    partial deploy.

- **docs/DEPLOYMENT.md — new Post-deploy validation section**:
  Documents `deployment/scripts/validate_staging_publish_gate.sh`
  (the 7-check gate added in v0.2.3, previously only described in
  source comments). Covers the seven gates (CFN states, Flink RUNNING,
  Flink IAM auth correctness, fw-telemetry consumption, trip
  materialization, unauth-probe runtime auth, no critical errors),
  invocation, exit semantics, and the Check 5 "needs simulator
  traffic" caveat.

### Repository hygiene

- **`.gitignore`** — added `deployment/cdk.context.json.*` pattern to
  cover operator-side relocate-and-restore backups (e.g.,
  `cdk.context.json.us-west-2.saved`, `cdk.context.json.harness-mid-run`).
  Prevents accidental commit of region-specific CDK context during
  cross-region work — the same pattern the clean-deploy harness uses
  internally (`isolate_cdk_context` phase) and the operator pattern
  for cross-region deploys.

### Issue closeout (paperwork)

- `issues/2026-06-12-flink-domain-consumer-backlog-reset/summary.md`
  filed. Code fix shipped in v0.2.3 — the v0.2.3 tag commit itself
  (`391cd14`: domain processor Kafka sources `earliest()→latest()`).
  RESOLVED.

## v0.2.3 — 2026-06-12

### Security (HackerOne 3775026 + 1 self-discovered)

Resolves 6 authorization defects in the CMS reference template — see
`issues/2026-06-11-h1-3775026-cms-template-auth-gaps/summary.md` for the full
breakdown and `.kiro/specs/2026-06-11-cms-api-authorizer-template-fix/` for the
design + remediation track. Companion follow-up filed as
`issues/2026-06-11-cms-websocket-api-auth-gap/` (P1, NOT in v0.2.3).

### Breaking changes (security hardening)

- **Cognito self-signup now disabled by default.** Previously every CMS
  deployment opened User Pool self-signup with email-only verification,
  which any internet user could exploit to obtain a JWT for the
  fleet-management `/api/v1/*` routes. New default:
  `self_sign_up_enabled=False`. Demo deployments that need self-signup
  opt in via `cdk synth --context cms.allow_self_signup=true`.

- **Identity Pool guest credentials now disabled by default.** Previously
  every deployment issued AWS IAM credentials (Access Key + Session
  Token) to anonymous callers via `cognito-identity:GetId` +
  `GetCredentialsForIdentity`. The role was scoped to Location Services
  only — so blast radius was bounded — but issuance is unnecessary for
  a security-sensitive reference architecture. New default:
  `allow_unauthenticated_identities=False`. The unauthenticated_role
  + IdentityPoolRoleAttachment are conditionally created only when
  the flag is opted in. Demo deployments that need anonymous map UI
  opt in via `cdk synth --context cms.allow_unauth_map_auth=true`.

- **Simulation, commands, predictive-agent, and data-processing API
  Gateways now require Cognito JWT.** Previously all four stacks
  exposed `/api/*` routes with NO authorizer (CDK default
  AuthorizationType.NONE). Anonymous callers could spawn ECS Fargate
  tasks, enumerate other users' simulations, retrieve the full VSS
  actuator catalog, and invoke Bedrock-backed predictive analysis.
  Fixed: every method on those gateways now wires
  `apigateway.CognitoUserPoolsAuthorizer`. The User Pool ARN is
  imported from `ui_stack` via cross-stack reference; consumer stacks
  declare `add_dependency(ui_stack)` to enforce deploy ordering.

- **Migration**: customers redeploying v0.2.3 over an existing
  v0.2.x deployment will see existing self-signed-up users retain
  their JWTs (until expiry) but cannot create new ones. Anonymous map
  UI breaks unless `cms.allow_unauth_map_auth=true` is set.
  Anonymous /api/* probes start returning 401/403. To restore the
  prior demo-permissive behavior, set both context flags to true and
  re-deploy. To honor the secure default, audit existing self-signed-up
  users (`aws cognito-idp list-users --user-pool-id ...`) and delete
  any non-platform-admin / non-fleet-operator accounts.

### Security

- Resolved 6 authorization defects in the CMS reference template
  (HackerOne report 3775026 + 1 self-discovered finding). See
  `issues/2026-06-11-h1-3775026-cms-template-auth-gaps/summary.md`
  for the full root-cause + remediation breakdown.

### Fixed

- **OEM1 Way B Kafka path skipped `handle_unknown_vin` and discarded the VIN**
  (`issues/2026-06-11-oem1-kafka-path-skips-auto-register/`). Under
  `OEM1_EMIT_TARGET=kafka` (the only mode deployed in staging), the connector
  run-loop emitted via `_kafka_raw_payload` and never called `_handle_message`,
  so `auto_register.handle_unknown_vin` was never invoked **and** the Kafka
  payload carried no VIN. That forced `OEMTelemetryProcessor` to recover the VIN
  from a vehicles-table device→VIN scan that only the single vestigial row
  satisfied — 47 of 48 enrolled vehicles produced UUID-keyed orphan trips no
  fleet operator could join to a VIN. Fix: **VIN propagated through Way B Kafka
  payload** as a self-describing top-level `vin` field
  (`connector.py:_kafka_raw_payload`); Flink now prefers VIN in Kafka payload
  over resolver lookup (`OEMTelemetryProcessor.extractVehicleId`); and the Kafka
  run-loop now calls `handle_unknown_vin` (throttled ≤1 DDB write per VIN per
  hour, best-effort) to populate the device→VIN mapping for operator visibility.
  The `deviceToVehicleResolver` is retained as the defensive fallback for
  messages that arrive without a `vin` field. Unblocks the C3.3 close-out gate
  of the `2026-06-01-cms-oem1-transform-manifest-staging-e2e` initiative.

### Documentation

- **`modules/flink/README.md` freshened** (was 3 months stale). Now
  describes `OEMTelemetryProcessor` (runtime-driven manifest transform,
  schema v2.2.0+) as the cloud-feed entry point, lists the canonical-DTC
  handler in `MaintenanceProcessor` (Path ε), and documents the
  device-VIN resolver. File tree updated to reflect current source
  layout. Cross-link to `docs/OEM1_DTC_PIPELINE.md`.
- **`deployment/README.md` freshened** (was 6 weeks stale). Adds
  `OEMTelemetryProcessor` to the Phase 5 Flink processor list, adds an
  optional **OEM1 Connector** phase with `make deploy-connector`
  guidance, fixes the env-var examples (`DEPLOYMENT_STAGE=staging|prod`,
  `AWS_REGION=us-west-2`), adds `CMS_DEMO_DEFAULT_PASSWORD` to the
  required-vars list, and cross-links to the top-level README's
  **Build Prerequisites** section.
- **`docs/OEM1_DTC_PIPELINE.md` rewritten** as a full operator runbook
  covering the end-to-end Path-ε pipeline (gRPC → connector → manifest
  engine → MaintenanceProcessor → `dtc-history` + `vfo-action-queue`),
  the 4-state semantics (ACTIVE / ACTIVE_NO_DTC / CLEARED /
  DTC_CLEARED_INDICATOR_ACTIVE), severity vocabulary, and verification
  queries. Companion to the Phase ε spec close-out below.
- **`services/connectors/oem1/README.md`** updated with a Path-ε
  `string_label` TriggeredEvent decode subsection (Group 2 connector
  lift now reflected in user-facing docs).
- **`services/data_processing/manifests/README.md`** updated with the
  `stringLabelEndsWith` predicate, `cms.vha_diagnostic_event` event
  mapping, MaintenanceProcessor canonical-DTC subsection, and v2.2.0
  schema bump entry.

### Issue close-outs (paperwork-of-record)

`summary.md` files filed for four issues whose code fixes shipped in
prior releases (v0.2.0 / v0.2.1):

- `2026-06-04-oem1-vehicle-missing-enrichment-on-list` — admin-add-vehicle
  enrichment + `status` field + badge state from `vehicle.status`.
- `2026-06-09-oem1-dtc-pipeline-investigation` — Path-ε pipeline shipped
  end-to-end; live DTC row materialized in staging.
- `2026-06-09-cms-eventdriven-fanout-gap` — `MAX_RECORD_AGE_MS` filter
  override unblocked Trip/Safety/Maintenance fan-out; 118 trips +
  166 safety events + 1 DTC row materialized post-fix.
- `2026-06-10-oem1-connector-auto-register-clobbers-seeded-fields` —
  pre-seeded `oem1_device_uuid` population via `if_not_exists` shipped
  in v0.2.1; staging operator-backfilled 2026-06-11.

### Spec close-out

- **OEM1 DTC engine-light pipeline (Path ε)** — closeout commit `9605e28`.
  Group 5 live-traffic e2e validation PASS: real OEM1 `dtc-history` rows
  materializing with `source=oem1-uds-dtc`. Case 1 (ACTIVE / CRITICAL /
  TIRE_PRESSURE_MONITOR_SYSTEM_WARNING with B124D) + Case 3 (ACTIVE_NO_DTC
  / LOW / LOW_WASHER_FLUID with empty code) materialized; 4 PENDING
  `vfo-action-queue` rows with `source=dtc-critical`,
  `sourceTag=oem1-uds-dtc`. All 8 schema columns populated. 100%
  reduction of Path-ε DLQ traffic post-deploy (0/100 stratified samples
  vs ~8/hour baseline). Group 6 docs landed (see Documentation section
  above).

### Pending — to be merged before tagging v0.2.3

(none — all v0.2.3 work merged; Fix 1 cluster lands the
flink-stack-deploy-blockers gate as part of this release.)

### Flink CDK migration completion (publish-gate fix)

The `2026-06-08-cms-flink-cfn-config-keys-fix` spec (commit `fe42393`) migrated
property-map sourcing for the 9 KDA Flink apps from the out-of-band
`make configure-flink` loop into CDK's `create_flink_app_config` helper but
DROPPED the MSK auth/connection block that the historical loop set per-app.
Synth verification at the time passed (synth cannot detect missing MSK props);
the regression stayed latent for 3 days because staging was never cdk-deployed
post-`fe42393`. The first post-`fe42393` `cdk deploy` on 2026-06-11 stripped MSK
config from every running app → broad staging telemetry outage. See
`issues/2026-06-11-flink-stack-deploy-blockers/`.

This release ports the historical MSK property block from
`git show fe42393^:deployment/Makefile` into CDK so `cdk deploy` no longer
strips MSK on redeploy. **The IoT Rule SCRAM path is intentionally preserved
unchanged** — only the Flink-app side was migrated to IAM. Two distinct MSK
auth surfaces:

- **IoT Rule** → SCRAM (`BootstrapBrokerStringSaslScram`, port 9096) — wired
  in `telemetry_integration_stack.py`, untouched.
- **Flink app** → IAM (`BootstrapBrokerStringSaslIam`, port 9098) — now wired
  in `flink_stack.py`, restored from history.

The IAM permissions (`kafka-cluster:Connect/ReadData/WriteData/AlterGroup`)
were already attached to `flink_role`; only the wire-protocol config in the
PropertyMap needed restoring.

Also closes a same-class latent regression that was waiting in `app.py`: the
standalone `make deploy-flink` path (which sets `MSK_CLUSTER_ARN` env var so
`app.py` skips msk_stack creation) was falling through to `FlinkStack`'s
`else: msk_available=False` branch — silently producing Flink configs with no
MSK auth at all. Same failure mode an operator would hit pushing a JAR-only
update later (and the trap that caused 2026-06-11's outage). Now `app.py`
propagates `MSK_CLUSTER_ARN`/`MSK_VPC_ID`/`MSK_SECURITY_GROUP_ID`/
`MSK_SUBNET_IDS` to `FlinkStack`, routing through the
`elif msk_cluster_arn:` branch which sets `msk_available=True`.

### Fixed

- **Flink CDK MSK auth restored to AWS_MSK_IAM**
  (`issues/2026-06-11-flink-stack-deploy-blockers/`). `create_flink_app_config`'s
  `msk_available` branch now sets the 5 IAM auth keys (`bootstrap.servers`,
  `security.protocol=SASL_SSL`, `sasl.mechanism=AWS_MSK_IAM`, `sasl.jaas.config`,
  `sasl.client.callback.handler.class`) and drops the SCRAM residue
  (`sasl.username`, `secret.arn`, `msk.cluster.arn`). The shared `group.id`
  default is removed — every call site overrides per-app, matching the
  pre-`fe42393` `configure-flink` per-app `GROUP_ID` semantics (each Flink app
  needs its own consumer group so they don't compete for partitions on shared
  topics). `BOOTSTRAP_SERVERS` is read from env at synth time via
  `os.environ.get` with a soft warn-fallback (mirrors the `REDIS_ENDPOINT`
  pattern that the same issue introduced).
- **`deployment/Makefile` `phase4` + `deploy-flink` targets self-resolve
  `BOOTSTRAP_SERVERS`** via `aws kafka get-bootstrap-brokers --cluster-arn ...
  --query BootstrapBrokerStringSaslIam`. No operator-side env exports required.
- **`phase-foundation` ordering corrected**: `phase3` (MSK) → `phase1`
  (Storage / IoT / UI) → `data-processing` → `phase3b`
  (telemetry-integration). The H1 auth fix made `data_processing_stack` import
  `cms-{stage}-ui-user-pool-arn` from `ui_stack` via `Fn.import_value`; that
  export only exists once `phase1` has run with the post-auth-fix template.
  Old order (`data-processing` first) failed fast on every existing-deploy
  `make deploy-all` with `Resolution error: No export named
  cms-{stage}-ui-user-pool-arn found`. Fresh-account customer deploys are
  also fixed by this reorder.
- **Two pre-existing Flink CDK bugs that emerged during today's recovery**
  (`issues/2026-06-11-flink-stack-deploy-blockers/`): (a)
  `ParallelismConfigurationProperty.configuration_type` was `DEFAULT` while
  custom values were supplied — KDA's UPDATE contract requires `CUSTOM`,
  rolling back the whole stack on `cdk deploy`. Now `CUSTOM`. (b) `REDIS_ENDPOINT`
  rendered empty in the existing-MSK path because `app.py` set
  `msk_stack=None` whenever `MSK_CLUSTER_ARN` was exported. Now falls back to
  `os.environ.get("REDIS_ENDPOINT", "")` and the `deploy-flink` Makefile target
  auto-resolves it from the `cms-{stage}-msk` stack `RedisEndpoint` output.
- **`FWTelemetryProcessor` fail-fast guard** — `params.get("DECODER_TABLE",
  "cms-prod-decoder-manifest")` previously fell back to the **prod** decoder
  table when env was misconfigured. The decode map disagreed by signal_id,
  every FWE signal was mislabeled, and TripProcessor created 0 trips for
  ~11 days. Now `requireParam("TABLE_NAME", "DECODER_TABLE")` throws on
  missing/blank, surfacing the misconfiguration immediately at app startup.
  See `issues/2026-06-11-fw-telemetry-decoder-table-prod-default/`.
- **`FWTelemetryProcessor.loadSignalNames` paginated** — DDB query returned
  only the first 1 MB page; `paginatorFor(...).items()` now retrieves all rows
  (regression risk grew with the staging signal catalog past 600 entries).

### Added

- **`deployment/scripts/validate_staging_publish_gate.sh`** — 7-check
  read-only post-deploy validation gate: CFN stack states, Flink RUNNING,
  Flink IAM auth correctness, fw-telemetry consumption, trip materialization,
  unauth-probe runtime auth, critical-path log errors. Used by operators to
  determine v0.2.3 publish-readiness against staging before tagging.

### Fixed (post-Fix-1 cluster — discovered during publish-gate validation)

- **TripProcessor env-var key mismatch** (`TRIPS_TABLE_NAME` → `TABLE_NAME`,
  same bug class as 851addd's FW fix). Java reads `TABLE_NAME`; CDK was
  setting `TRIPS_TABLE_NAME`, silently falling through to the hardcoded
  `cms-dev-storage-trips` default → every `getActiveTripForVehicle` DDB
  query returned `Requested resource not found` on staging/prod. Latent
  since fe42393 migrated property-map sourcing into CDK with the wrong
  key. Surfaced 2026-06-12 by validate_staging_publish_gate.sh Check 7.
- **JAR-prune trap closed**:
  (a) `configure-flink` (a.k.a. `phase5`) was running `mvn clean package`
  directly, which deletes `target/` and regenerates the `.jar` but NOT
  the `.zip` (the canonical staging step `cp .jar .zip` lives in
  `modules/flink/build.sh`). Subsequent `make deploy-flink` saw a missing
  `.zip` → CDK's BucketDeployment with `prune=True` wiped the live JAR
  from S3 → KDA UpdateApplication failed with
  `InvalidRequest: fileKey ... not found`. **Fix**: `configure-flink` now
  invokes `bash build.sh` (atomic `mvn package` + `cp .jar .zip`).
  (b) `phase5` removed from `deploy-all` — redundant after fe42393's CDK
  migration (phase4's `cdk deploy` already pushes the JAR via
  BucketDeployment), and its `mvn clean` was the prune trigger.
  (c) New `deploy-flink` precondition: fail loud BEFORE invoking `cdk
  deploy` if `target/cms-telemetry-processor-1.0.0.zip` is missing.
- **`validate_staging_publish_gate.sh` false-positive cleanup**: Check 2
  (Flink apps RUNNING) excluded `campaign-sync-processor` (in fleetwise
  stack, not flink); Check 7 (critical errors) switched from coarse
  `?ERROR ?Exception` filter to structured `{$.messageType="ERROR"}`
  filter (was matching Flink's verbose config-dump strings); Check 6
  (auth probes) tolerates predictive-agent stack absence (optional via
  DEPLOY_PREDICTIVE_AGENT=true).

## v0.2.2 — 2026-06-11

### Changed

- **Dependency bumps** (Dependabot-flagged on the public mirror,
  routine non-security; all past the 7-day quarantine per
  `dependency-versions.md`):
  - `urllib3`: 2.6.3 → 2.7.0 (34 days old at bump time) — `services/simulation`
  - `idna`: 3.13 → 3.15 (29 days old at bump time) — `services/simulation`
  - `protobuf`: 5.28.3 → 5.29.6 (126 days old at bump time) — `services/connectors/oem1`

### Pipeline note

Same flow as v0.1.2: the internal-GitLab → public-GitHub publish is a
squash force-push, so Dependabot PRs filed against the public mirror
get wiped on the next release. Dependency updates land via this normal
release flow: bump in GitLab, run Tier 3 evals to verify no regression,
cut a patch tag, trigger the manual publish.

## v0.2.1 — 2026-06-11

### Fixed

- **Public-mirror publish flow: tracked files silently filtered.** The
  `scripts/publish-to-github.sh` script's `git init` + `git add .` step
  in the staging tree was applying the source repo's `.gitignore` rules
  on a fresh-init basis. Broad ignore patterns (`*credentials*`, etc.)
  were dropping ~16 user-facing files from the public mirror tarball:
  - `modules/cms_ui/source/frontend/src/api/credentials-provider.ts`
    (Cognito Identity Pool credentials helper — UI build fails without it)
  - `modules/cms_ui/source/frontend/scripts/pre-build-cleanup.js`
    (yarn `prebuild` hook — UI build fails without it)
  - `modules/cms_ui/source/frontend/src/components/recall-warranty/nhtsaRecallData.ts`
    (NHTSA recall data — auto-regenerated, but build-time required)
  - `services/data_processing/signal-catalog.json` (manifest engine
    reference data)
  - `services/commands/command_request.proto`
  - `modules/campaign_manager/{ARCHITECTURE.md,campaign_api.py,campaign_stack.py}`
  - `.config/eslint.config.js`, `.config/prettier.config.js`
  - `.publish-secrets-scan.yml`

  Fix: `git add -f .` in the publish flow. The source-of-truth for what
  ships is the staging tree (post `.publish-exclude` strip + scanner
  PASS), NOT the source repo's `.gitignore`. v0.2.0's public mirror
  was missing these files; v0.2.1 ships the complete tree.

### Added

- **README: Build Prerequisites** — explicit guidance for the two
  required pre-build artifacts (Flink JAR and UI build), the Yarn 4
  Corepack setup, and the `CMS_DEMO_DEFAULT_PASSWORD` environment
  variable. Closes the gap that prevented external users from
  successfully running `make deploy-all` on a fresh public-mirror
  clone.
- **README: Option 3 — Clean-deploy validation** — documented the
  clean-deploy harness (`make clean-deploy-test REGION=...`) as the
  recommended way to validate a fresh-account, fresh-region deployment
  end-to-end.
- **README: updated Prerequisites** — Java 11 + Maven + Docker now
  explicitly listed; Corepack-managed Yarn 4 setup commands added.
- **README: corrected phase list** — replaced the outdated v0.1.x
  phase numbering with the current grouped-phase model
  (`phase-foundation`, `phase-streaming`, `phase-seeds`, `phase5`,
  `phase-services`) plus all individual deploy targets
  (`deploy-fleetwise`, `deploy-simulation`, `deploy-commands`,
  `deploy-ws-fanout`, `deploy-tco`).

## v0.2.0 — 2026-06-11

### Added

- **OEM1 cloud-telemetry integration** — full pipeline for ingesting
  vendor-shape gRPC streaming feeds into the CMS canonical-event
  topology. New components:
  - **OEM1 connector** (Fargate, Python) — reads gRPC feed, decodes
    vendor protobuf event/telemetry types (Event, TriggeredEvent,
    StateTransition, GeofenceEvent, Metric, RawTelemetry,
    BatchedTelemetry), publishes to `cms-telemetry-oem` MSK topic.
  - **Transform-manifest engine** (`OEMTelemetryProcessor`) — schema-
    versioned (v2.2.0) manifest config drives signal extraction
    + event matching + vehicle-id resolution at runtime. New
    `stringLabelEndsWith` predicate for custom-label TriggeredEvents
    (used for vendor-specific diagnostic events).
  - **Custom Diagnostic Event pipeline** (Path ε) — vendor VHA-shape
    diagnostic events produce canonical `cms.vha_diagnostic_event`
    records with 4 sub-states (active-with-DTC, active-no-DTC,
    cleared-warning, dtc-cleared-indicator-active) materialized in
    `dtc-history`. Severity vocabulary URGENT/HIGH/MEDIUM/LOW with
    defensive default. Vendor-supplied DTC system + symptomKey +
    customerActionKey preserved in canonical row.
  - **Device→VIN resolver** — runtime scan of `vehicles` table
    populates a deviceUuid→vehicleId map at manifest load time,
    refreshed every 5 min on cache TTL. Unenrolled devices DLQ
    with descriptive error.
  - **OEM Fleet Bulk Management** — admin Lambdas for bulk
    enroll / unenroll / refresh-status / preflight, with
    fleet-operator IAM gating + UI affordances (FleetPicker,
    EnrollWizard, BulkUnenrollModal).

- **Trip + Safety canonical-event passthrough** — `TripProcessor` and
  `SafetyProcessor` now accept Path-β canonical events from
  `OEMTelemetryProcessor` alongside their FWE-shape inputs. Cross-OEM
  reporting (harsh-acceleration, harsh-braking, harsh-cornering,
  motion-state-change, ignition-state-change, gear-change,
  trip-report) works the same regardless of source.

- **Maintenance canonical-DTC handler** — `MaintenanceProcessor`
  dispatches on `cms_event_type == cms.vha_diagnostic_event` to
  write `dtc-history` rows with `source: oem1-uds-dtc` parity vs
  FWE's `fwe-uds-dtc`. CRITICAL-severity events fan out to
  `vfo-action-queue` for triage.

- **Data Source model refactor** — vehicles + fleets carry an explicit
  `dataSource` enum (`vehicle-telemetry` / `cloud-telemetry` /
  `vehicle-and-cloud`) replacing prior implicit per-OEM literals.
  Backend dual-read helper (`_lib/data_source.py`) handles the
  rename gracefully; backfill script in
  `deployment/scripts/backfill_data_source_enum.py`.

- **API field normalization** — Lambda boundary normalizes
  `snake_case` DDB attributes to `camelCase` for the vehicle-detail
  REST surface, dropping dual-shape tolerance in the UI.

- **Fleet Manager Cognito role widening** — admin Lambdas + UI
  affordances support both `platform-admin` (cross-fleet) and
  `fleet-operator` (per-fleet via `custom:fleetIds` +
  `vehicleId-index` GSI) groups.

- **OEM1 vehicle UI separation** — vehicles list distinguishes
  `Vehicle Telemetry` (FWE-source) from `Cloud Telemetry`
  (OEM1-source) via Source column; add-OEM1-vehicle UX flow.

- **Bucket retention aspect** — CDK Aspect at
  `deployment/aspects/bucket_retain_aspect.py` walks every L1
  `CfnBucket` in scope; if the bucket has an explicit name (proxy
  for "globally namespaced"), the aspect asserts
  `DeletionPolicy == Retain` and FAILS synth otherwise. Locks the
  invariant against future CDK-major default changes that could
  silently flip the L2 Bucket deletion-policy default away from
  RETAIN.

- **Cross-region namespace discipline** — multiple S3 buckets
  region-suffixed (storage, FrontendBucket, transform-manifests,
  predictive-agent, simple-flink, ui, vfo-knowledge-base) so
  `staging` deployments to alternate regions don't collide on
  partition-global names. IAM role names + ECS task-def names
  similarly suffixed where applicable.

- **Bedrock model bump to Claude Sonnet 4.6** — supervisor + workers
  + predictive-agent on `us.anthropic.claude-sonnet-4-6` for both
  staging and prod; portfolio-aligned across CMS / CVX.

- **MSK topic provisioner** — replaced the prior Fargate-in-VPC topic-
  creator with a Lambda using AWS MSK control-plane API
  (`aws kafka create-topic` via SDK). Smaller, faster, no VPC
  attachment required.

- **Clean-deploy harness** — `deployment/scripts/clean-deploy.sh`
  validates a fresh CDK deploy from an empty AWS account in any
  region, with cdk-context isolation (relocate-and-restore via
  `isolate_cdk_context` phase) so primary-region context doesn't
  leak into a second-region deploy.

- **staging: FWE-agent lifecycle Phase 2** — deploy-time drain script
  (`deployment/scripts/drain_stale_fwe_agents.sh`) prevents Bug 4
  (deploy-time zombie ENOMEM) by reaping any RUNNING `cms-{stage}-fwe-agent`
  task whose `taskDefinitionArn` revision is below the family's latest
  active revision. Wired as a post-deploy step in `make deploy-simulation`
  and as a standalone `make drain-stale-fwe-agents` target for ad-hoc
  operator use. New CloudWatch metrics published every 5 minutes under
  namespace `FWE/Cluster` (`AgentCount`, `OrphanAgentCount`,
  `StaleRevisionAgentCount`) via the new `cms-{stage}-fwe-agent-counter`
  Lambda. Three alarms (`cms-{stage}-fwe-orphan-agent`,
  `cms-{stage}-fwe-stale-revision-agent`,
  `cms-{stage}-fwe-agent-counter-errors`) wired to a new SNS topic
  `cms-{stage}-simulation-alarms` (operators subscribe out-of-band).
  Runbook + manual-drain commands documented in `docs/DEPLOYMENT.md`
  § Simulation lifecycle.

### Fixed

- **iOS voice — bidi WebSocket "not connected" wedge resolved.**
  `VoiceSessionViewModel.connect()` and `sendText()` now detect the
  stale active-state-with-nil-client wedge that previously surfaced as
  `Send: WebSocket not connected` and force a clean reset + reconnect
  instead of silently failing. `AssistantTabView.task` resets a stuck
  `.error`-state view model before reconnecting on tab open. Status:
  MITIGATED — defensive recovery closed the symptom; underlying state
  wedge cause not directly observed; instrumentation retained.

- **iOS voice — empty-KB tool result no longer tears down the session.**
  When `lookup_knowledge` returns `found==0`, the sentinel
  `"Knowledge base not configured."` answer, or an empty answer string,
  the iOS client now injects a deterministic fallback narration
  (`"I don't have detailed information on that. Anything else I can help
  with?"`), shows a transcript bubble synchronously, and re-arms the
  silence watchdog with a fresh window. Empty-KB DTC questions stay
  conversational instead of dropping the session. Status: RESOLVED.

- **iOS voice — diagnostic instrumentation across the voice flow.** Added
  ~125 prefixed `NSLog` sites with `🎤 VOICE:` / `🎤 ATV:` / `🎤 MTV:` /
  `🎤 BIDI:` / `🎤 CRED:` so future voice bugs can be diagnosed from a
  single simulator log capture. See `clients/ios/README.md` § Diagnostics.
  Logging discipline verified clean of JWT/credential bodies.

- **MaintenanceProcessor region resolution** — KDA runtime does NOT
  surface `aws.region` as an OS env var, so the prior fallback to
  `us-east-1` caused all DTC writes to silently land in the wrong
  account/region. Now reads `aws.region` from KDA app properties +
  threads through to the DDB client builder. Same fix in
  `OEMTelemetryProcessor` for the new device-resolver scan.

- **Connector auto-register UUID population** — pre-seeded vehicles'
  `oem1_device_uuid` was never set on first event; prior path only
  updated `last_seen_at` + `status`. Now also SETs `oem1_device_uuid`
  + `oem1_shard_uuid` via `if_not_exists` so the device→VIN resolver
  can map them. Idempotent.

- **Simulator GPS lat/lng = 0** — pass `ROUTE_CALCULATOR_NAME=-here`
  to the simulator ECS task (was missing from task-def env vars).
  Fixes simulated vehicles showing all-zero coordinates on staging.

- **CMS UI fuel level rounding** — round to 1 decimal place to avoid
  `0.49999...` UI artifacts.

- **IoT lifecycle Lambda syntax error** — duplicate `except` clause
  caused `Runtime.UserCodeSyntaxError` on every invocation. Fixed.

### Changed

- **staging: drivers/Cognito parity with prod** — drivers vehicle-aware
  seeding (real `cms-staging-storage-vehicles` IDs replace synthesized
  `VEH-NNNN`), VSA user pool ID wired through CDK
  context (`deployment/cdk.json`), simulator fail-closed when drivers
  table is empty (no more phantom `_ensure_driver_exists` rows), new
  `deployment/scripts/cleanup_phantom_drivers.py` for one-off cleanup of
  legacy phantoms, server-side `status` validation on the drivers
  create/update API (`active|on_leave|terminated`), and
  `Driver.status` TypeScript enum widened from `{active,inactive}` to
  `{active,on_leave,terminated}`. New simulator `assigned` driver-selection
  mode is now the default (picks the active driver bound to the simulated
  vehicle).

## v0.1.3 — 2026-05-27

### Changed

- **Replaced `.github/workflows/codeql.yml` with `lint.yml`**. The
  `aws-solutions-library-samples` org enforces CodeQL Default Setup at
  the org level, which conflicts with our Advanced CodeQL workflow at
  SARIF upload time. Replacing the CodeQL workflow with a minimal lint
  workflow (yamllint + shellcheck) lets Default Setup scan the
  repository's languages (Python, JavaScript/TypeScript, Java, Actions)
  without conflict. CodeQL coverage is unchanged — Default Setup still
  performs the security analysis.

## v0.1.2 — 2026-05-27

### Changed

- **Dependency bumps** (Dependabot-flagged, both routine non-security):
  - `pytest`: 8.3.3 → 9.0.3 (major version bump; verified clean against
    the Tier 3 eval suite — 4/5 passing baseline holds)
  - `requests`: 2.32.5 → 2.34.2 (minor bump to current latest stable;
    skips Dependabot's interim 2.33.0 suggestion)

### Pipeline note

The internal-GitLab → public-GitHub publish flow does not auto-merge
Dependabot PRs from the public mirror (squash force-push wipes them
on the next release). Dependency updates land via this normal release
flow: bump in GitLab, run Tier 3 to verify no regression, cut a patch
tag, trigger the manual publish.

## v0.1.1 — 2026-05-27

### Fixed

- **CodeQL static analysis workflow added** (`.github/workflows/codeql.yml`).
  v0.1.0 was missing this file and the org-level CodeQL default-setup failed
  on every push with "CodeQL detected code written in GitHub Actions but
  could not process any of it." The new workflow scans Python,
  JavaScript/TypeScript, Java, and Actions languages on push to main, every
  PR against main, and weekly. SHA-pinned actions throughout.

### Changed

- **`.publish-exclude` granularity**: replaced the broad `.github/workflows/`
  exclude with specific-file entries (`deploy.yml`, `evals.yml` — the
  internal CI design references). Public-facing workflow files (currently
  just `codeql.yml`) now ship to the public mirror.

## v0.1.0 — 2026-05-26

First public release. CDK-based reference accelerator for fleet management,
telematics, and connected vehicle applications on AWS.

### Added

- **Connected Mobility System (CMS) deployment** — 12 CDK stacks deployable to a
  single AWS account, two-region model (staging + prod):
  - data-processing, storage, iot, ui, msk, telemetry-integration, flink,
    fleetwise (FWE telemetry), simulation, commands, ws-fanout, tco
- **Quick UI deploy** — `make ui-quick-deploy` provides a ~30-second loop
  for UI-only changes (yarn build → S3 sync → CloudFront invalidate),
  bypassing the full CDK round-trip.
- **Tier 3 evaluation pipeline** — REST + WebSocket end-to-end integration
  tests with a 4/5 passing baseline against deployed staging.
- **Pre-sync secret scanner** — Python 3 CLI runs against build outputs and
  publish staging trees, blocks any critical findings (account IDs, internal
  hostnames, Cognito identifiers, customer names).
- **Sanitizing publish flow** — `scripts/publish-to-github.sh` strips
  internal-only paths via `.publish-exclude` and runs the secret scanner
  before push. GitLab CI manual-trigger job (`publish_to_github`) wraps
  the same flow for tag-triggered releases.
- **Customer-rebrand placeholder** — `Acme Motors` is the canonical generic
  customer name throughout mock data and UI strings.
- **AWS Solutions Library boilerplate** — Apache 2.0 LICENSE, NOTICE,
  CONTRIBUTING.md, CODE_OF_CONDUCT.md.

### Known Limitations

- **Tier 3 WebSocket eval (case 04)** is `KNOWN-FAILING`. The CMS WebSocket
  `$connect` Lambda expects `?fleetId=&token=` query params; the eval runner
  doesn't yet substitute these. Tracked for the next minor release.
- **Corporate SSO requires runtime configuration**. The corporate sign-in
  button in the UI only renders when `runtimeConfig.cognitoDomain` and
  `awsCredentials.userPoolWebClientId` are both supplied at deploy time.
  No hardcoded fallback values ship.
- **Eval-user stack is provisioned separately**. `make staging-deploy`
  does NOT include the eval-user stack; deploy it explicitly with
  `cdk deploy cms-staging-eval-user` after the main staging deploy, then
  promote the auto-generated password to permanent via
  `cognito-idp admin-set-user-password --permanent`.
- **CDK pollution caveat**. `deployment/cdk.context.json` (gitignored) can
  pick up per-developer values that conflict across stages. If a deploy
  fails with "No export named …" errors, clean the relevant entries from
  `cdk.context.json` and retry.
- **npm dependency vulnerabilities**. The CMS UI has known CRITICAL/HIGH
  npm audit findings in `vite`, `serve`, `ajv`. Patches are deferred to a
  follow-up tech-debt release.

### Repository Topology

This release is published from an internal GitLab source-of-truth via a
sanitizing publish flow. The public repository at
`aws-solutions-library-samples/guidance-for-connected-mobility-on-aws`
receives only sanitized, semver-tagged releases. Continuous mirroring
is intentionally NOT used; each release is a deliberate human-gated
publish.

### Acknowledgments

This project was developed in collaboration with the AWS Solutions Library
team. Thanks to all contributors and reviewers who helped shape the
deployment, observability, and security patterns documented here.
