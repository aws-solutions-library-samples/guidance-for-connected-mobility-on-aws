# CMS deployment guide

How to deploy the Guidance for Connected Mobility into your own AWS account, check that it works, add the optional
parts, and take it down again. The [README](../README.md#deployment-steps) has the same first deploy as numbered
steps; this guide adds the order, the optional stacks and where to find the detail for each.

Everything works for any stage name (`DEPLOYMENT_STAGE`, for example `dev` or `staging`) in any Region that has the
services the README lists. The examples use `staging` in `us-west-2`. Per-stack detail is in the
[deployment reference](deployment-reference.md); the [index](#reference-index) at the end lists its sections.

## Before you start

- **Tools and account limits:** the README's [Prerequisites](../README.md#prerequisites) (Node.js and Yarn, Python,
  Java 11 for the Flink build, the AWS CLI, the AWS CDK) and [Service limits](../README.md#service-limits).
- **Python environment:** `make install` in `deployment/` creates `deployment/.venv` with the pinned CDK version.
  It needs Python 3.10 or later and refuses an older `python3`; on Amazon Linux 2023 (`python3` is 3.9) install
  `python3.12` and run `make install PYTHON=python3.12` (after `rm -rf .venv` if a 3.9 venv is already there). The clean-deploy harness's end-to-end venv needs 3.12
  (`E2E_PYTHON=python3.12`).
  The deploy targets refuse to run if the venv holds a different `aws-cdk-lib`
  ([CDK version pin](deployment-reference.md#cdk-version-pin)).
- **CDK bootstrap**, once per account and Region: `make bootstrap AWS_REGION=us-west-2`.
- **Read-only preflight** (about 30 seconds): `bash deployment/scripts/preflight-staging.sh` checks the account
  (set `EXPECTED_ACCOUNT` to yours), the CDK bootstrap, VPC quota, Bedrock model access, a container builder,
  Node.js and Python versions, config files, a clean working tree and a `cdk synth` dry run
  ([Pre-flight Checks](deployment-reference.md#pre-flight-checks)). It is written for a stage named `staging`: it
  takes its Region from `STAGING_REGION` (default `us-west-2`), synthesizes with `DEPLOYMENT_STAGE=staging`, and its
  config check fails without `deployment/config/staging.env`, a file this repository doesn't ship. On another
  stage, or without that file, treat its output as a checklist rather than a pass/fail gate.
- **Web console address:** either the default `*.cloudfront.net` address or your own domain and ACM certificate;
  README [Deploy with the Makefile](../README.md#deploy-with-the-makefile) step 3 shows both.

## Deploy

From `deployment/`:

```bash
make install
make bootstrap AWS_REGION=us-west-2          # once per account and Region
make deploy AWS_REGION=us-west-2             # asks for profile and stage, then one phase at a time
make bootstrap-demo AWS_PROFILE=default AWS_REGION=us-west-2 DEPLOYMENT_STAGE=staging   # optional fuller demo
```

`make deploy` offers five phases in order and asks before each next one; run it again and start at a later phase to
continue. `make deploy-all DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2` runs the same five without stopping. You can
also run each phase, or a single part, on its own (`make help` lists every target):

| Phase | What it deploys |
|---|---|
| `phase-foundation` | The stage owner Region check, MSK and Redis (`phase3`), then storage, IoT and the web console (`phase1`), the per-car campaign status table, data processing, the Fleet Intelligence analytics stack, the IoT → MSK rule (`phase3b`), and the MSK configuration and Kafka topics |
| `phase-streaming` | The Flink apps (`phase4`, which builds the Flink JAR), then FleetWise integration, then starts the apps |
| `phase-seeds` | Signal and event catalogs, fleet enrollment, vehicle models and their decoder manifests (`seed-vehicle-models` writes them as DRAFT, `seed-decoder-rows` writes each model's decoder rows, `publish-model-manifests` builds and publishes each model's manifest, `activate-vehicle-models` makes them ACTIVE), campaign templates. There is no default or fallback model: a car must name an ACTIVE model ([vehicle-models.md](vehicle-models.md)) |
| `phase-services` | The fleet simulator, remote commands and the WebSocket fan-out service |
| `phase-finish` | The eval user (`staging` only), the web console's runtime configuration, demo personas (only where the seeding script ships; a copy from GitHub skips them), and the first-run fleet; then it checks that the web console serves the new runtime configuration |

The first-run fleet (`make seed-first-run-fleet`, `deployment/scripts/seed_first_run_fleet.py`) is a fleet named
`Getting Started Fleet` with three cars, `MRDN0000000100001` (Meridian Windrose, EV), `MRDN0000000100002` (Mistral,
gasoline) and `MRDN0000000100003` (Sirocco, diesel). Each is enrolled through the vehicle API (certificate, IoT thing
and a running `cms-fleet-gps-10s` campaign) with a fleet-enrollment row and one driver, and the fleet is added to
`FleetManager@example.com`'s `custom:fleetIds`. The user stays `fleet-operator`. Re-running it changes nothing;
`FIRST_RUN_FLEET=0` skips it. Both are demo resources: on a production deployment pass `FIRST_RUN_FLEET=0` and
disable `FleetManager@example.com` (`aws cognito-idp admin-disable-user`). The seed invokes the main API function
directly, so it needs the deploying operator's `lambda:InvokeFunction` on it.

`bootstrap-demo` seeds demo fleets and two years of history (60-90 minutes with real Amazon
Location Service routes, 5-10 minutes with `USE_LOCATION_SERVICES=false`); see
[Demo fleet seeding](deployment-reference.md#demo-fleet-seeding-generic-vs-customer-tenant).

Things worth knowing before a long deploy:

- **Every target synthesizes the whole CDK app**, so a narrow target still needs the Flink JAR and the UI build
  ([Deploy Commands](deployment-reference.md#deploy-commands-1)).
- **Deploy order matters for Flink and the simulator:** deploy `cms-<stage>-flink` before `cms-<stage>-simulation`.
  `deploy-all` does this for you.
- **A new index on an existing table needs two deploys.** CloudFormation finishes the storage update before the
  index has backfilled, and the index can't be read until its status is `ACTIVE`. `phase1` deploys storage and the
  web console's Lambdas together, so a reader of the new index fails until then. When upgrading a stage that already
  has data, deploy the index first, wait for it, then deploy the code that reads it. For example, the trips table's
  `vehicleId-tripTotals-index` feeds the dashboard figures refresher, and the dashboard answers 503 if the refresher
  fails for 90 minutes. To check the index:
  `aws dynamodb describe-table --table-name cms-<stage>-storage-trips --query "Table.GlobalSecondaryIndexes[?IndexName=='vehicleId-tripTotals-index'].IndexStatus"`.
  On a new stage the tables are empty and one deploy is enough.
- **UI-only changes** don't need CDK: `make ui-quick-deploy DEPLOYMENT_STAGE=staging` builds the web console, syncs
  it to S3 and invalidates CloudFront in about 30 seconds
  ([Iterating on the UI quickly](deployment-reference.md#iterating-on-the-ui-quickly-30s-loop)).
- **Security defaults** are on: Cognito self-signup off, and every API route requires authentication (a Cognito
  sign-in token, or IAM for the few internal service routes). Three CDK context flags opt in to demo-friendly
  behaviour ([Security context flags](deployment-reference.md#security-context-flags)). The stage names `staging`
  and `prod` turn on demo behaviour: the `make` deploy targets pass `cms.allow_unauth_map_auth=true` for them, so
  anonymous visitors get credentials limited to Amazon Location Service and the map renders before sign-in, and a
  `staging` stage also gets the `cms-staging-eval-user` stack, a Cognito user for the end-to-end evals whose
  permanent password is kept in Secrets Manager. Use another stage name, such as `dev`, to keep both off.
- **Geofence writes:** set `GEOFENCES_WRITE_POLICY=true` in `config/<stage>.env` before the first deploy so that only
  the commands API writes fences. Recommended for every stage except a throwaway dev stage: it is off by default, and
  off leaves fence writes limited by IAM alone. Nothing in a fresh deploy writes the table directly
  ([Geofences write policy](deployment-reference.md#geofences-write-policy--geofences_write_policy)).
- **One Region owns the stage's us-east-1 stacks** (the CloudFront WAF, OTA detection and Fleet Intelligence
  analytics). A second Region running the same stage is a consumer
  ([Stage owner Region](deployment-reference.md#stage-owner-region)).

## Other ways to deploy

### Clean-deploy validation (advanced, secondary Region)

To check the whole pipeline on a fresh Region (for example before a release or as a disaster-recovery
rehearsal), use the clean-deploy harness. It costs real money while it runs, so it is not a CI gate.

```bash
cd deployment
make clean-deploy-test REGION=ap-northeast-1
```

It runs preflight, bootstrap, all phases, demo seeding and end-to-end checks, then tears everything
down and audits what's left. With the default stage `staging`, the run is a consumer of the stage's us-east-1
stacks (owner `us-west-2` in `config/clean-deploy.env`; set `CMS_STAGE_OWNER_REGION` to the Region where you deployed
`staging`): it doesn't create or delete them, and its Fleet Intelligence caches go under a folder named for its
Region. If this account has no `staging` deployment, set `CMS_STAGE_OWNER_REGION` to the harness Region so the run
owns, creates and later leaves those stacks. See
[Stage owner Region](deployment-reference.md#stage-owner-region). Logs go to `~/.cms/clean-deploy/<run-id>/`. The
default Region is `ap-northeast-1`. A full run takes about 45-60 minutes. See
[Clean-deploy integration test](deployment-reference.md#clean-deploy-integration-test).

## Critical events

`deploy-all` deploys and starts the critical events engine (`cms-<stage>-flink-critical-event-engine`) but writes
no rules, so it raises nothing until you do the three steps below. Run them once the Flink apps are running and the
cars exist (after `bootstrap-demo`, or after you add your own cars). What each rule does:
[critical-events-engine.md](architecture/critical-events-engine.md).

From `deployment/`. Steps 1 and 2 write through the `cms-<stage>-critical-event-rules-seeder-<region>` role, which
only an IAM Identity Center (single sign-on) role in the same account can assume, so run them from an SSO session.
`seed_critical_events.py` defaults to `us-west-2`: always pass `--region`.

1. **Seed the rule rows.** They are written turned off. The first command is a dry run that prints the diff.

   ```bash
   .venv/bin/python scripts/seed_critical_events.py --stage staging --region us-west-2
   .venv/bin/python scripts/seed_critical_events.py --apply --stage staging --region us-west-2
   ```

2. **Turn on the rules you want**, each with its own `--enable` (repeatable). `--enable-all` turns on only the
   three first-stage rules (fast tire leak, engine overheating fast, tire overheating).

   ```bash
   .venv/bin/python scripts/seed_critical_events.py --apply --stage staging --region us-west-2 --enable-all
   .venv/bin/python scripts/seed_critical_events.py --apply --stage staging --region us-west-2 \
       --enable critical_event.crash_stopped --enable critical_event.tire_blowout
   ```

   `--disable <event_id>` turns one off. On a stage named `prod` or `prd`, `--apply` also needs
   `--confirm-prod <account-id>`. The engine loads a change within 5 minutes.

   The geofence rows (`critical_event.geofence_enter`, `geofence_exit`, `geofence_dwell`, `geofence_speed`,
   `geofence_missed_arrival` and `vehicle_moved`) are enabled the same way. A fence rule raises nothing until both
   its row is on and a fence carries the rule; fleet operators draw fences on the Fleet Map
   ([features.md § Geofences](features.md#geofences)). `vehicle_moved` needs no fence: once its row is on, it
   checks every car that reports its ignition. Upgrading from v0.5.x, where the separate
   `cms-<stage>-flink-geofence-processor` app checked fences: `make phase4` deletes that app, and no fence is checked
   again until you migrate the fences to the v0.6.0 schema; see [Upgrading to v0.6.0](upgrading-to-v0.6.0.md).

3. **Put the car campaigns on the cars.** Tire blowout, severe wheel vibration and engine stalled while moving need
   a `cms-critical-<event>` FleetWise Edge campaign on the car; crash and vehicle moved with the ignition off also
   run on the 15-second feed and are caught sooner with their campaigns. The Fleet API and the portals refuse that name,
   so this target is the only way to add them. It compiles the campaigns from this checkout's rule rows, checks them
   with the Python and Java validators (the Java one needs the Flink module's Maven dependencies, which `make phase4`
   downloads), then writes the templates and one row per car to `cms-<stage>-campaigns`. It doesn't need the SSO
   session.

   ```bash
   make critical-campaigns DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 AWS_PROFILE=<profile> ALL_FWE_CARS=1           # dry run
   make critical-campaigns DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 AWS_PROFILE=<profile> ALL_FWE_CARS=1 APPLY=1
   ```

   - **Cars:** `VINS="<VIN> <VIN>"` for named cars, or `ALL_FWE_CARS=1` for every car whose `dataSource` is
     `vehicle-telemetry` or `onboard-fwe` (refused above `MAX_CARS`, default 500). Not both. With `ALL_FWE_CARS=1` a
     car that can't take the campaigns (its model doesn't resolve, no compiled campaign matches its decoder manifest,
     or the campaigns would exceed the agent's sample memory) gets a `SKIP` line; a car named in `VINS` is refused
     for the same reasons.
   - **Dry run unless `APPLY=1`.** It prints `CREATE`, `UPDATE` or `UNCHANGED` per row and `STALE` for
     `cms-critical-*` rows this compile doesn't produce (left in place). A re-run writes only what changed.
   - **Prod:** on a stage whose name starts with `prod` or `prd`, add `CONFIRM_PROD=<account-id>`, the caller's
     account.
   - **Undo:** when it has something to write, `APPLY=1` prints a run record path
     (`.critical-campaigns/<stage>-<region>-<UTC>.json`) before the first write. `ROLLBACK=<run record>` lists what
     it would undo; with `APPLY=1` it deletes the rows that run created and restores the ones it updated. A rollback
     that can't undo a row (changed since the run) leaves it and ends with `N row(s) not rolled back`.
   - **Output:** a line starting `REFUSED:` means it wrote nothing; a line starting `[error]` after a partial write
     names the record to roll back. (`make` itself reports `Error 2` or `Error 1`.)

   Cars pick up the campaigns at their next check-in; the coverage panel in the CS portal (**Data Model › Critical
   Events**) shows the car column as `ACTIVE` once they have. A campaign for a rule that is still off uploads, but the
   engine ignores it. **Run step 3 again after you add cars.**

<!-- verify: grep -n "add_argument" deployment/scripts/attach_critical_campaigns.py deployment/scripts/seed_critical_events.py; grep -n "^MAX_CARS_DEFAULT\|^PROD_STAGE_PREFIXES\|^FWE_DATA_SOURCES" deployment/scripts/attach_critical_campaigns.py; grep -n "^_PROD_STAGES\|^_DEFAULT_REGION" deployment/scripts/seed_critical_events.py; grep -n -A40 "^critical-campaigns:" deployment/Makefile -->

## Optional stacks

`deploy-all` leaves these out. Each one is switched on by an environment variable or CDK context key, usually set
for you by its `make` target.

| Stack | What it adds | Switch | How to deploy |
|---|---|---|---|
| Connected Services portal (`cms-<stage>-connected-services-ui`) | The partner portal and its Command Center home screen | `DEPLOY_CONNECTED_SERVICES_UI=true` | `make deploy-connected-services` after the UI stack and the OTA stack; [setup](deployment-reference.md#connected-services-portal-connectedservicesuistack), [Command Center](deployment-reference.md#command-center-cs-portal) |
| OTA (`cms-<stage>-ota`, plus `cms-<stage>-ota-detection-global` in us-east-1) | Over-the-air update campaigns | always in the app; needs three SSM parameters | `make deploy-ota` (`make diff-ota` first); [OTA stacks](deployment-reference.md#ota-stacks-cms-stage-ota) |
| Subscription plane (`cms-<stage>-subscriptions`) | The Connected Services subscription API | `DEPLOY_SUBSCRIPTIONS=true` | `make deploy-subscriptions`; [Subscription plane](deployment-reference.md#subscription-plane-cms-stage-subscriptions) |
| Connected Services consumer (`cms-<stage>-connected-services-consumer`) | CMS's cached copy of a subscribed feed | `DEPLOY_CONNECTED_SERVICES_CONSUMER=true` | `make deploy-connected-services-consumer`; [consumer](deployment-reference.md#connected-services-consumer--cms-side-feed-cache-opt-in) |
| FWE sample lake (`cms-<stage>-fwe-lake`) | Every FleetWise Edge sample in Iceberg tables you query with Athena | `DEPLOY_FWE_LAKE=true`, plus `DEPLOY_FWE_LAKE_WRITER=true` for the writer app | `make deploy-fwe-lake` (`make diff-fwe-lake` first); [FWE sample lake](deployment-reference.md#fwe-sample-lake-optional) |
| Last Known State (`cms-<stage>-lks`) | Each car's latest values from FleetWise state templates | `DEPLOY_LKS=true` | [Last Known State](deployment-reference.md#last-known-state-lks-deployment) |
| OEM connector (`ConnectorStack`) | Telemetry from an OEM's cloud feed instead of an in-car agent | `CONNECTOR_NAME` | `make deploy-connector CONNECTOR_NAME=... CONNECTOR_TYPE=...`; [OEM1 deploy](deployment-reference.md#oem1-staging-deploy), [fleet lifecycle](deployment-reference.md#phase-3-oem1-fleet-lifecycle-management) |
| Owner visit history (`cms-<stage>-owner-visit-history`) | Completed repair orders from a paired dealer management system (DMS), for the owner app | `DEPLOY_OWNER_VISIT_HISTORY=true` and a DMS event bus | [Owner visit history](deployment-reference.md#owner-visit-history-cms-stage-owner-visit-history) |
| DMS service events (`cms-<stage>-dms-service-events`) | Repair-order status from a paired DMS | `DEPLOY_DMS_SERVICE_EVENTS=true` and a `dmsEventBusName` | Needs the DMS event bus; see the comments in `deployment/app.py` |
| Vehicle snapshot (`cms-<stage>-vehicle-snapshot`) | A once-daily snapshot of managed cars | `-c vehicle_snapshot=true` | [Vehicle snapshot](deployment-reference.md#vehicle-snapshot-cms-stage-vehicle-snapshot) |
| Daily device policy check (`cms-<stage>-device-policy-check`) | A daily read-only check of the vehicle device policies, with two alarms (failed or errored; not run) | owner Region only (no switch) | `make deploy-device-policy-check DEPLOYMENT_STAGE=<stage> [DEVICE_POLICY_ALARM_EMAIL=<addr>]`; redeploy it with any `iot_device_policy.py` change; [device policy check](deployment-reference.md#daily-device-policy-check-cms-stage-device-policy-check) |
| Managed-fleet history top-up (`cms-<stage>-managed-history-topup`) | Daily trip history for managed demo fleets | `-c managed_history_topup=true` | [History top-up](deployment-reference.md#managed-fleet-history-top-up-cms-stage-managed-history-topup) |

Features inside the core stacks that need extra setup: [Fleet Intelligence](deployment-reference.md#fleet-intelligence-prerequisites)
(reads cost and recall data from the paired Automotive Data Platform), [remote diagnostics (SOVD)](deployment-reference.md#sovd-remote-diagnostics-deployment),
the [live tier](deployment-reference.md#live-tier-cms-stage-live-tier-schedules) of demo cars that drive on a
schedule, the [WAFs](deployment-reference.md#cloudfront-waf-cms-stage-ui-waf), and
[account provisioning](deployment-reference.md#account-provisioning).

## Validate

After `deploy-all` and `bootstrap-demo` (or `seed-all-demo-data`), run the validator to confirm the deployment is
healthy before you share it or run a demo. [Quick checks](#quick-checks) below covers the same ground by hand, and
[Getting started with the web console](getting-started-console.md) checks it from the console.

```bash
AWS_PROFILE=default AWS_REGION=us-west-2 DEPLOYMENT_STAGE=staging \
  bash deployment/scripts/validate_staging_publish_gate.sh
```

The script is read-only and idempotent — it never mutates AWS state, and is safe to re-run.

It runs 7 checks against the live deploy:

| # | Check | What it validates |
|---|---|---|
| 1 | CFN stack states | Every `cms-{stage}-*` stack is in a `*_COMPLETE` state (no rollback / failure / in-progress) |
| 2 | Flink apps RUNNING | The 9 `cms-{stage}-flink-*` apps of the Flink stack are `RUNNING` (not `UPDATING` or `STOPPING`), and, when `cms-{stage}-ota` is deployed, its 2 apps `cms-{stage}-ota-sync` and `cms-{stage}-ota-status`. Not checked: the FleetWise stack's `cms-{stage}-flink-campaign-sync-processor` and the FWE sample lake writer (`cms-{stage}-fwe-lake-writer`) <!-- verify: grep -c 'kinesisanalytics.CfnApplication(' deployment/stacks/flink_stack.py; grep -c 'self._flink_app(' deployment/stacks/ota_stack.py; deployment/scripts/tests/test_flink_app_count_rollup.py pins both counts to the stacks and to validate_staging_publish_gate.sh --> |
| 3 | Flink MSK auth correctness | Each Flink app's PropertyMap has the IAM auth keys (`bootstrap.servers`, `sasl.mechanism=AWS_MSK_IAM`, `sasl.jaas.config`, `sasl.client.callback.handler.class`) and no SCRAM residue (closes the v0.2.3 Flink CDK migration regression class) |
| 4 | fw-telemetry consuming | CloudWatch `numRecordsInPerSecond > 0` over the last 10 min, proving FWE → preprocessed → trip path |
| 5 | Trip materialization | A fresh trip row appears in `cms-{stage}-storage-trips` with `startTime` in the last 30 min |
| 6 | Auth-fix runtime gate | Every CMS API route that requires a Cognito JWT returns 401 or 403 to a caller without one |
| 7 | No critical errors | CloudWatch Logs grep for structured `ERROR`-classified entries in the trip-path Flink apps + auth-fix Lambdas over the last 10 min |

**Exit codes**: `0` = all 7 PASS, environment is publish-ready; `N` = number of failed checks.

**Note on Check 5**: trip materialization requires simulator traffic to PASS. On a fresh deploy with no simulator running, expect Check 5 to FAIL — start a simulator ([Getting started with the web console](getting-started-console.md#3-start-the-fleet-simulator-and-watch-a-car-move), step 3) and re-run the validator.

**Note on Check 6**: it runs `deployment/scripts/test_unauth_probes.sh`; if that script isn't executable, the check warns instead of failing.

### Quick checks

Without the validator, these read-only commands check the main parts of a stage (`staging` in `us-west-2` here):

1. **CloudFormation stacks:** every stack whose name starts with `cms-staging` shows `CREATE_COMPLETE` or
   `UPDATE_COMPLETE` in the CloudFormation console.
2. **DynamoDB tables:** `cms-staging-storage-vehicles`, `-drivers`, `-trips`, `-safety-events` and
   `-maintenance-alerts` exist and are `ACTIVE`:
   ```bash
   for t in vehicles drivers trips safety-events maintenance-alerts; do
     aws dynamodb describe-table --table-name "cms-staging-storage-$t" --region us-west-2 \
       --query '[Table.TableName,Table.TableStatus]' --output text
   done
   ```
3. **ElastiCache for Redis:** the vehicle state cache is `available`:
   ```bash
   aws elasticache describe-replication-groups --region us-west-2 \
     --query "ReplicationGroups[?Description=='Vehicle state cache - multi-AZ with automatic failover'].[ReplicationGroupId,Status]" --output text
   ```
4. **Amazon Location Service:** the map and the place index exist:
   ```bash
   aws location list-maps --region us-west-2
   aws location list-place-indexes --region us-west-2
   ```
5. **Amazon MSK:** the cluster is `ACTIVE`:
   ```bash
   aws kafka list-clusters --region us-west-2 --cluster-name-filter cms-staging \
     --query 'ClusterInfoList[].[ClusterName,State]' --output text
   ```
6. **API Gateway:** a request without a sign-in token is refused with HTTP 401, which shows the API is up and
   requires sign-in:
   ```bash
   curl -s -o /dev/null -w '%{http_code}\n' "$(aws cloudformation describe-stacks --stack-name cms-staging-ui --region us-west-2 \
     --query 'Stacks[0].Outputs[?OutputKey==`APIEndpoint`].OutputValue' --output text)api/v1/vehicles"
   ```

## Cost and tear-down

- **Cost:** the README's [Sample Cost Table](../README.md#sample-cost-table) and
  [Cost Scaling Guidance](../README.md#cost-scaling-guidance). MSK, the Flink apps and NAT gateways cost money every
  hour the stage exists, with or without traffic; the FWE sample lake's writer app adds about $168 a month.<!-- verify: grep -n 'FWE sample lake' README.md (the +$ column) -->
- **Tear-down:** follow the README's [Cleanup](../README.md#cleanup). In short: delete the optional stacks first
  (`cdk destroy --all` can't see a stack whose switch is off). Then, from `deployment/` with the venv active,
  release the stage's us-east-1 stacks with
  `python3 scripts/stage_owner.py release --stage <stage> --region <region> --yes` and run
  `cdk destroy --all --force`. Last, delete the retained S3 buckets and log groups. Tear down
  consumer Regions before the owner Region.
- **Scripted Region tear-down:** `deployment/scripts/teardown_region.py` and `teardown_region_force.py`
  ([deployment reference § Clean-deploy tear-down](deployment-reference.md#clean-deploy-tear-down)) also remove what
  `cdk destroy` leaves: the stage's vehicle IoT things, certificates and `cms/<stage>/vehicle-cert/*` secrets, and
  retained `cms-<stage>-*` user pools and stack-made buckets. They keep the OTA audit-trail bucket
  `cms-<stage>-ota-audit-<region>-<account>`, the record of OTA releases, unless you pass `--delete-ota-audit-trail`.
  Export it before you delete it.

## Troubleshooting

- **A deploy fails:** go through the preflight's checks again, then read the failed stack's CloudFormation events
  ([Triaging Failures](deployment-reference.md#triaging-failures)).
- **No telemetry from the simulated cars:** the FleetWise Edge agent and simulator pairing
  ([Simulation lifecycle](deployment-reference.md#simulation-lifecycle)) and the agent's own log
  ([FWE Agent troubleshooting](deployment-reference.md#fwe-agent-troubleshooting)).
- **A target refuses before deploying anything:** the [CDK version pin](deployment-reference.md#cdk-version-pin)
  (your venv's CDK differs from `deployment/requirements.txt`), the
  [deploy main guard](deployment-reference.md#deploy-main-guard-staging) (maintainers' checkouts only), or the
  [Stage owner Region](deployment-reference.md#stage-owner-region) check.
- **Containers won't build on Apple Silicon, or you use finch or podman:**
  [Simulation deployment](deployment-reference.md#simulation-deployment).
- **Checking a fresh Region end to end:** the [clean-deploy integration test](deployment-reference.md#clean-deploy-integration-test)
  deploys, checks and tears down a whole stage (it costs money while it runs).

## Reference index

Sections of the [deployment reference](deployment-reference.md), grouped by topic. Code comments and older docs
that cite "DEPLOYMENT.md § <section>" for one of these mean the section of the same name there. A few cited
sections (archived prod procedures, maintainer publishing, forward-work notes) were maintainers' notes and are not
part of the public guide.

**Setup and guards**

- [Local pre-commit guard (run this once per clone)](deployment-reference.md#local-pre-commit-guard-run-this-once-per-clone)
- [Deploy main guard (staging)](deployment-reference.md#deploy-main-guard-staging)
- [CDK version pin](deployment-reference.md#cdk-version-pin)
- [Pre-flight Checks](deployment-reference.md#pre-flight-checks)
- [Deploy Commands](deployment-reference.md#deploy-commands-1)
- [Iterating on the UI quickly (~30s loop)](deployment-reference.md#iterating-on-the-ui-quickly-30s-loop)
- [Security context flags](deployment-reference.md#security-context-flags)
- [CMS UI sign-in button](deployment-reference.md#cms-ui-sign-in-button)
- [UI custom-domain alias — synth-time guard (staging + prod)](deployment-reference.md#ui-custom-domain-alias--synth-time-guard-staging--prod)
- [Stage owner Region](deployment-reference.md#stage-owner-region)
- [Storage stack bucket naming convention](deployment-reference.md#storage-stack-bucket-naming-convention)
- [UI stack bucket naming convention](deployment-reference.md#ui-stack-bucket-naming-convention)

**Identity and access**

- [Account provisioning](deployment-reference.md#account-provisioning)
- [CloudFront WAF (`cms-<stage>-ui-waf`)](deployment-reference.md#cloudfront-waf-cms-stage-ui-waf)
- [Cognito user-pool WAF (`cms-<stage>-pool-waf`)](deployment-reference.md#cognito-user-pool-waf-cms-stage-pool-waf)
- [Demo Identity Model (Demo Personas and Credentials)](deployment-reference.md#demo-identity-model-demo-personas-and-credentials)
- [Driver self-vehicle-claim guard (iOS) — `DRIVER_SELF_GUARD_ENABLED`](deployment-reference.md#driver-self-vehicle-claim-guard-ios--driver_self_guard_enabled)
- [Geofences write policy — `GEOFENCES_WRITE_POLICY`](deployment-reference.md#geofences-write-policy--geofences_write_policy)

**Cars, simulation and FleetWise Edge**

- [Simulation deployment](deployment-reference.md#simulation-deployment)
- [Simulation lifecycle](deployment-reference.md#simulation-lifecycle)
- [Simulation & DTC Injection](deployment-reference.md#simulation--dtc-injection)
- [Vehicle Certificates](deployment-reference.md#vehicle-certificates)
- [Daily device policy check (`cms-<stage>-device-policy-check`)](deployment-reference.md#daily-device-policy-check-cms-stage-device-policy-check)
- [FWE Agent feature switches (`deployment/config/fwe_agent.yaml`)](deployment-reference.md#fwe-agent-feature-switches-deploymentconfigfwe_agentyaml)
- [FWE Agent troubleshooting](deployment-reference.md#fwe-agent-troubleshooting)
- [FWE sample lake (optional)](deployment-reference.md#fwe-sample-lake-optional)
- [Last Known State (LKS) deployment](deployment-reference.md#last-known-state-lks-deployment)
- [Per-model decoder manifests (FWE parity 2c)](deployment-reference.md#per-model-decoder-manifests-fwe-parity-2c)
- [Decoder manifest API, PITR and operator role](deployment-reference.md#decoder-manifest-api-pitr-and-operator-role)
- [Signal and event catalog seed](deployment-reference.md#signal-and-event-catalog-seed)
- [Telemetry row retention (TTL)](deployment-reference.md#telemetry-row-retention-ttl)
- [Flink pipeline scaling & alarms](deployment-reference.md#flink-pipeline-scaling--alarms)
- [Agent coverage intervals (live test vehicles)](deployment-reference.md#agent-coverage-intervals-live-test-vehicles)
- [One-off backfill scripts](deployment-reference.md#one-off-backfill-scripts)

**OEM feeds**

- [Phase 3: OEM1 Fleet Lifecycle Management](deployment-reference.md#phase-3-oem1-fleet-lifecycle-management)
- [OEM1 Staging Deploy](deployment-reference.md#oem1-staging-deploy)
- [OEM Telemetry Processor — committed-offsets check before C1 deploy](deployment-reference.md#oem-telemetry-processor--committed-offsets-check-before-c1-deploy)

**Features and their stacks**

- [Fleet Intelligence prerequisites](deployment-reference.md#fleet-intelligence-prerequisites)
- [Command Center (CS portal)](deployment-reference.md#command-center-cs-portal)
- [Connected Services consumer — CMS-side feed cache (opt-in)](deployment-reference.md#connected-services-consumer--cms-side-feed-cache-opt-in)
- [SOVD (Remote Diagnostics) deployment](deployment-reference.md#sovd-remote-diagnostics-deployment)
- [v1.5 SOVD Diagnostic Sessions — staging smoke test](deployment-reference.md#v15-sovd-diagnostic-sessions--staging-smoke-test)
- [v1 routine-result-contracts — staging smoke test](deployment-reference.md#v1-routine-result-contracts--staging-smoke-test)
- [Safety alerts latest-event table](deployment-reference.md#safety-alerts-latest-event-table)
- [Maintenance alerts summary table](deployment-reference.md#maintenance-alerts-summary-table)
- [DMS alert publisher alarms and re-publishing to DMS](deployment-reference.md#dms-alert-publisher-alarms-and-re-publishing-to-dms)
- [Discover Phase: Retail Lead Capture + Shopping Guidance](deployment-reference.md#discover-phase-retail-lead-capture--shopping-guidance)

**Testing**

- [Clean-deploy integration test](deployment-reference.md#clean-deploy-integration-test)
- [Tier 3 Eval Pipeline](deployment-reference.md#tier-3-eval-pipeline)
- [Adding a New Eval Case](deployment-reference.md#adding-a-new-eval-case)
- [Triaging Failures](deployment-reference.md#triaging-failures)

Inside [Security context flags](deployment-reference.md#security-context-flags): the
[Connected Services portal](deployment-reference.md#connected-services-portal-connectedservicesuistack),
[OTA stacks](deployment-reference.md#ota-stacks-cms-stage-ota) and
[Subscription plane](deployment-reference.md#subscription-plane-cms-stage-subscriptions). Inside
[Deploy Commands](deployment-reference.md#deploy-commands-1): demo data seeding, the
[vehicle snapshot](deployment-reference.md#vehicle-snapshot-cms-stage-vehicle-snapshot),
[owner visit history](deployment-reference.md#owner-visit-history-cms-stage-owner-visit-history) and
[live tier](deployment-reference.md#live-tier-cms-stage-live-tier-schedules) stacks.
