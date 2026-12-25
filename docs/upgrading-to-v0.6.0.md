# Upgrading to v0.6.0: VSS 6.1 signal names and per-model decoder manifests

v0.6.0 makes two data changes that an existing deployment must migrate in one sequence:

- **VSS 6.1 alignment.** Signal paths in the signal catalog and the decoder rows move to COVESA VSS 6.1 names.
  Duplicate catalog rows merge: each retired signal ID maps to a canonical ID. Some signals change unit (for
  example tire pressure PSI to kPa, coolant temperature °F to °C, speed mph to km/h). Every vehicle model's decoder
  manifest gains a default OBD-II block.
- **`CMS-FLEET-MODEL` is retired.** Cars move from the default model and its `cms-fleet-v3` manifest to one of the
  seven Meridian models, each with its own published decoder manifest. There is no fallback manifest any more: a car
  whose model doesn't resolve stops syncing campaigns and raises an alarm.

The authoritative lists are the shipped files, not this page:

| What | File |
|---|---|
| Old path → new path | `deployment/config/vss/renames-6.1.json` (by ID: `renames-by-id-6.1.json`) |
| Retired signal ID → canonical ID | `deployment/config/vss/retired-ids-6.1.json` (`retired`) |
| Signals that change unit, with factor and offset | `deployment/config/vss/conversions-6.1.json` |
| Signals whose values change to VSS enumerations | `deployment/config/vss/value-maps-6.1.json` |
| The Meridian models and their decoder manifests | `deployment/config/fwe_model_manifests.yaml` |

<!-- verify: python3 -c "import json;d=json.load(open('deployment/config/vss/retired-ids-6.1.json'));print(len(d['retired']))"; python3 -c "import json;print(len(json.load(open('deployment/config/vss/conversions-6.1.json'))))"; python3 -c "import yaml;print(len(yaml.safe_load(open('deployment/config/fwe_model_manifests.yaml'))['models']))" -->

## Who needs this page

- **Fresh deploys of v0.6.0: skip this page.** `make deploy-all` seeds the VSS 6.1 catalog, converted decoder rows,
  the seven Meridian models and their manifests from the start. Its `publish-model-manifests` step runs a publish
  guard between its two passes; on a fresh deployment no model has a pointer yet, so the guard passes.
- **Deployments on v0.5.x or earlier, with cars on `CMS-FLEET-MODEL`:** follow every step below, in order. Each
  car changes decoder manifest once: at step 4's publish for a car already on a Meridian model, at step 5's P1 for a
  car on `CMS-FLEET-MODEL`.

## What you change in your own code

Only what names a path, a retired signal ID or a converted signal:

- Campaigns, scenarios, dashboards and lake queries that name an old path: use the new path. Name-only inputs
  (decoder-manifest `POST` bodies, simulator scenario keys, the CS portal's signal-detail URL) accept the old path as
  an alias during the transition and log a warning.
- Anything reading a retired signal ID: read its canonical ID.
- Anything comparing a converted signal against a number: restate the number in the new unit.
- Your own JSON or MQTT producers: send VSS 6.1 units from step 4 (before the aligner's `--apply`).
- VSS 6.1 has no `Left`/`Right` door names. `Row1.Left` becomes `Row1.DriverSide` and so on, which assumes
  left-hand drive.
- Signal IDs and `json_field`s don't change, except the retired IDs and their emitted field.

## Before you start

- Check out the `v0.6.0` tag. Run every command from `deployment/` with `deployment/.venv` set up
  (`make install`; Python 3.10 or later, so `make install PYTHON=python3.12` where `python3` is older), and with `DEPLOYMENT_STAGE`,
  `AWS_REGION` and `AWS_PROFILE` exported. Some scripts default to another stage or region when these are unset
  (`seed_model_manifests.py` defaults to `prod` and `us-east-1`).
- Install the pinned `cdk` CLI: `npm install -g aws-cdk@2.1126.0` (the version in `cdk-cli-version.txt`).
  Every CDK deploy, diff and synth target refuses another CLI version or a `deployment/.venv` off the pins in
  `requirements.txt` and `constraints.txt` (`.venv/bin/python scripts/check_cdk_pin.py` checks both).
- Set `CMS_STAGE_OWNER_REGION=<the stage's primary Region>` in `config/<stage>.env` (if you deploy the stage from
  more than one Region, read § Stage owner Region first). Your v0.5.x stage's us-east-1
  stacks (`cms-<stage>-ui-waf`, `cms-<stage>-ui-analytics`) have no owner lock yet, and `make stage-owner-check`
  (run first by `make deploy-all`, `make deploy-ota` and `make deploy-fleet-intelligence-analytics`) refuses to claim
  an unlocked stack for a Region that isn't named. Keep the line after the upgrade: `make deploy-all` locks
  `ui-analytics`, but only `make deploy-stage-owner-stacks` locks `ui-waf`
  ([`deployment-reference.md`](deployment-reference.md) § Stage owner Region).
- Create the upgrade role below before step 1, run every CMS step with it, and remove it after step 7.
- Plan steps 3 and 4 as one session. The critical-event engine's P0 rules are blind from step 3 until step 4's rule
  conversion; keep that under 120 minutes. The other P0 rules can be blind for up to about 10 minutes inside step 4.
- Write down, as you go, every rollback value a step prints (object versions, before-image paths and SHA-256s,
  backup ARNs, sync IDs). The rollback column below needs them.

### The upgrade role

The steps' direct calls write only to the stage's own tables, buckets and Flink apps, so the table below scopes
them to `cms-<stage>-*`. The deploys are different: the role assumes the CDK bootstrap roles, and with the default
bootstrap those can deploy or delete any stack in the account and Region. While the role exists it is therefore
**equivalent to account admin in that Region**: it can change other stages, grant itself more access, and rewrite
the seeder's trust policy and the rules and fence tables' resource policies. So:

- **Assign it only to people already trusted with account admin.** To narrow the deploys themselves, bootstrap with
  `--cloudformation-execution-policies` scoped to the stage's resources (outside this upgrade).

- **Make it an IAM Identity Center permission set if you run the critical-event engine or migrate v0.5.x geofences.**
  Step 4.8, 5.2.3 action 6, step 6's new rules and rollback row
  4(2) write the rules through the `cms-<stage>-critical-event-rules-seeder-<region>` role, which trusts only roles
  under `role/aws-reserved/sso.amazonaws.com/` in the account. Don't widen the seeder's trust policy to get around
  this; it is the only data-plane gate on who can change those rules (a deploy can still change it, as above).
  Without either, an IAM role works too: trust only the named operators, require MFA
  (`aws:MultiFactorAuthPresent`, for IAM-user callers; for callers from other roles, trust only those named roles),
  and keep its maximum session short.
- **Create it before step 1** (step 1 already writes the manifest snapshots and the table policy) and check it
  against the table below. A permission you find missing during step 3 or 4 lengthens the P0 gap between them.
- **Drop the `cdk-*` `AssumeRole` statement after step 6.** Step 7 and the daily checks deploy nothing; add it back
  only for a code rollback. That ends the admin-equivalent window a week early.
- **Remove it after step 7** (remove the permission set's account assignment and delete the permission set, or
  delete the role). Keep it until then: every rollback row uses it.

Each action is `<prefix>:<Action>`, with the prefix in the first column. Each resource is the end of its ARN; the
full ARN is `arn:aws:<prefix>:<region>:<account>:<resource>`, where `<account>` is the stage's account, except:

- Flink: the ARN uses `kinesisanalytics` (`arn:aws:kinesisanalytics:<region>:<account>:application/<name>`), the
  same prefix as the actions.
- S3: `arn:aws:s3:::<bucket>` and `arn:aws:s3:::<bucket>/<key>` (no Region or account).
- IAM roles: `arn:aws:iam::<account>:role/<name>`. CloudFront: `arn:aws:cloudfront::<account>:distribution/<id>`.
- Secrets Manager: `arn:aws:secretsmanager:<region>:<account>:secret:<name>-??????` (a secret's ARN ends in six
  random characters).
- The `ecs:cluster` condition takes the full cluster ARN, `arn:aws:ecs:<region>:<account>:cluster/cms-<stage>-simulation`.

| Service (prefix) | Actions | Resources | Used by |
|---|---|---|---|
| DynamoDB (`dynamodb`) | `GetItem`, `PutItem`, `UpdateItem`, `DeleteItem`, `Query`, `Scan` | `table/cms-<stage>-decoder-manifest`, `table/cms-<stage>-signal-catalog`, `table/cms-<stage>-event-catalog`, `table/cms-<stage>-model-manifest`, `table/cms-<stage>-campaigns`, `table/cms-<stage>-storage-vehicles`, `table/cms-<stage>-storage-geofences` | steps 1, 3, 4.7, 4.9, 5.1, 5.2.4 (the catalog seed), the fence migration, 6 (`make critical-campaigns`), 7, rollbacks |
| DynamoDB | `GetItem`, `Query`, `Scan` | `table/cms-<stage>-storage-telemetry`, `table/cms-<stage>-storage-live-plan`, `table/cms-<stage>-vehicle-campaign-status`, `table/cms-<stage>-critical-event-rules`, `table/cms-<stage>-critical-events` | the move guard (4.9, 5.1), `retire_model.py --check`, 4.8's and step 6's dry runs (their `--apply` writes through the seeder role), the coolant check after step 4 (a row in `cms-<stage>-critical-events`) |
| DynamoDB | `CreateBackup`, and `DescribeBackup` on `table/<table>/backup/*` | `table/cms-<stage>-decoder-manifest`, `table/cms-<stage>-storage-geofences` | 3, the fence migration's backup |
| DynamoDB | `DescribeTable`, `PutResourcePolicy`, `DeleteResourcePolicy` | `table/cms-<stage>-decoder-manifest` | blocking and unblocking API writes (1, 5.2.4) |
| DynamoDB | `GetResourcePolicy` | `table/cms-<stage>-decoder-manifest`, `table/cms-<stage>-storage-geofences` | the same, and checking the fence write policy is on |
| Managed Service for Apache Flink (`kinesisanalytics`) | `DescribeApplication`, `DescribeApplicationVersion`, `ListApplicationVersions`, `ListApplicationSnapshots`, `UpdateApplication`, `StartApplication`, `StopApplication` | `application/cms-<stage>-flink-*`; `DescribeApplication` also on `application/cms-<stage>-fwe-lake-writer` | 4.2, 4.4, 4.6, 5.2.1, 5.2.3, 5.2.5's re-pin, 6 |
| Managed Service for Apache Flink | `ListApplications` | `*` (no resource scope) | the own-key targets, `phase4`, `deploy-flink-fast` |
| S3 (`s3`) | `GetObject`, `GetObjectVersion`, `PutObject` | the Flink JAR bucket by its exact name (the `cms-<stage>-flink` stack's `FlinkJarBucketOutput`; a `cms-<stage>-flink-flinkjarbucket*` pattern also matches the stage's bucket in another Region), with the condition `aws:ResourceAccount` = `<account>`; keys `jars/*`, `fw-processor/*`, `trip-processor/*`, `oem-processor/*`, `fwe-manifests/*` | 1, 4.4, 4.9, 5.2.1, 5.2.3, 6 |
| S3 | `ListBucketVersions` | the Flink JAR bucket (exact name, same condition) | matching a JAR version to an app's `CodeMD5` |
| S3 | `PutObject` | `cms-<stage>-ui-frontend-<account>-<region>/runtimeConfig.json`; `cms-<stage>-transform-manifests-<region>-<account>/manifests/oem1-transform.json` (OEM1 only) | the deploys' runtime-config refresh; `make seed-manifest-oem1` |
| CloudFormation (`cloudformation`) | `DescribeStacks`, `ListStackResources` | `stack/cms-<stage>-*/*` and `stack/vsa-<stage>-api/*` (grant the second even without AVX: the runtime-config check reads it and treats only "does not exist" as absent) | most targets, and every `cdk` synth |
| CloudFormation | `ListExports`, `ListImports` | `*` (no resource scope) | 5.2.3's import check, the CS portal deploy |
| STS (`sts`) | `AssumeRole` | role `cdk-<qualifier>-*-<account>-<region>` (default qualifier `hnb659fds`) | every `cdk deploy` and `cdk diff`, inside or outside a `make` target |
| STS | `AssumeRole` | role `cms-<stage>-critical-event-rules-seeder-<region>` | 4.8, 5.2.3 action 6, 6 (new rules), rollback row 4(2) |
| Secrets Manager (`secretsmanager`) | `GetSecretValue`, `DescribeSecret` | secrets `cms-<stage>-demo-user-password`, `cms-<stage>-demo-persona-passwords` | `make phase1`'s built-asset credential guard (`GetSecretValue`; it refuses the deploy on any error but "not found"); every `cdk` synth (`DescribeSecret`; without it a `cdk diff` shows UI changes that aren't real) |
| Secrets Manager | `GetSecretValue` | `*`, with the condition `StringEquals` `secretsmanager:SecretId` = `cms-<stage>-connected-services-subscriber-<region>-<account>` (the name, not an ARN: on a stage without Connected Services the secret doesn't exist, and the guard must get "not found" rather than a denial. Keep `StringEquals` even if a policy checker warns that the key is an ARN: `ArnEquals` never matches a name) | `make phase1`'s built-asset credential guard |
| Secrets Manager | `GetSecretValue` | the secret `FEDERATE_OIDC_SECRET_ID` names in `config/<stage>.env`, only if it is set | the deploys that load the Federate client (`phase1`, `phase4`, `deploy-commands`, `deploy-simulation`, `deploy-fwe-lake`, LKS); they print no secret value |
| AWS IoT (`iot`) | `GetPolicy`, `GetPolicyVersion`, `ListPolicyVersions`, `CreatePolicy`, `CreatePolicyVersion`, `DeletePolicyVersion`, `SetDefaultPolicyVersion` | `policy/CMS-Vehicle-IoT-Policy-Scoped`, `policy/CMS-Vehicle-IoT-Policy-Sim` | the device-policy sweep and narrowing (5.2.3, 5.2.7) and its rollback |
| AWS IoT | `DescribeCertificate`, `AttachPrincipalPolicy` | `cert/*` | the same |
| AWS IoT | `ListAttachedPolicies` | `*` (no resource type) | the same |
| DynamoDB | `Scan` | `table/cms-<stage>-storage-vehicle-certificates` | the same (finds the certificates whose key CMS stores). A Scan returns whole rows, so this grant can also read the plaintext `privateKey` and `certificatePem` of any row whose plaintext hasn't been scrubbed yet (see the re-sync in 5.2.3). The script ignores those fields. |
| Secrets Manager | `DescribeSecret` | secrets `cms/<stage>/vehicle-cert/*` (the ones the certificates table's `certSecretArn` names; the value is never read) | the same |
| ECS (`ecs`) | `ListTasks` | `*`, with the condition `ecs:cluster` = the simulation cluster | 4.5, 4.6, the move guard (4.9, 5.1), `deploy-simulation` |
| ECS | `DescribeTasks`, `StopTask` | `task/cms-<stage>-simulation/*` | the same |
| ECS | `DescribeTaskDefinition` | `*` (no resource scope) | 4.6, `deploy-simulation` |
| CloudWatch Logs (`logs`) | `FilterLogEvents` | `log-group:/aws/kinesis-analytics/cms-<stage>-flink-campaign-sync-processor:*` | `retire_model.py --check` |
| CloudWatch Logs | `FilterLogEvents` | `log-group:/aws/lambda/cms-<stage>-iot-IoTLifecycleProcessor*:*` | the device-policy checks (5.2.3, 5.2.7) |
| CloudWatch (`cloudwatch`) | `DescribeAlarms` | `alarm:cms-<stage>-*` | rollback row 4(2): the rules-refused alarm |
| CloudWatch | `GetMetricData`, `GetMetricStatistics` | `*` (no resource scope) | rollback row 4(2): the engine's `CriticalEventRulesLoaded` metric (`aws cloudwatch get-metric-data` or `get-metric-statistics`) |
| Lambda (`lambda`) | `GetFunctionConfiguration` | `function:cms-<stage>-data-processing-api`, `function:cms-<stage>-ota-api` | 1, 5.2.4, the CS portal deploy |
| Cognito user pools (`cognito-idp`) | `DescribeUserPool`, `DescribeUserPoolClient` | `userpool/<id>` of the stage's pool (`cms-<stage>-ui-users`) | the runtime-config refresh, the CS portal deploy, every `cdk` synth |
| CloudFront (`cloudfront`) | `CreateInvalidation`, `ListInvalidations` | the `cms-<stage>-ui` distribution | the runtime-config refresh |
| Amazon Location Service (`geo`) | `ListMaps` | `*` (no resource scope) | the runtime-config refresh |
| Amazon MSK (`kafka`) | `GetBootstrapBrokers` | `cluster/cms-<stage>-msk-cluster/*` | 4.2, `phase4`, every `cdk` synth |
| EventBridge Scheduler (`scheduler`) | `GetSchedule` | `schedule/default/cms-<stage>-fwe-lake-retention-daily` | 4.2 |
| Route 53 (`route53`) | `ListHostedZonesByName` | `*` (no resource scope) | every `cdk` synth, only where the UI's custom domain has `UI_CUSTOM_DOMAIN_MANAGE_DNS=true` |

Two more things the table allows, which the steps need:

- `UpdateApplication` on `cms-<stage>-flink-*` with `PutObject` on `jars/*` can run any JAR as any of the stage's
  Flink apps, the critical-event engine included (step 6's `deploy-flink-fast` needs both).
- `PutResourcePolicy` on `cms-<stage>-decoder-manifest` could add a grant that outlives the role. After 5.2.4's
  `--unblock-api-writes`, and again when you remove the role,
  `aws dynamodb get-resource-policy --resource-arn arn:aws:dynamodb:<region>:<account-id>:table/cms-<stage>-decoder-manifest`
  must report no policy (`PolicyNotFoundException`). Step 1's `--block-api-writes` replaces any policy the table
  had (CMS sets none) and `--unblock-api-writes` deletes the result; if yours had one, it is `policy_before` in the
  audit file step 1 wrote. Pass `--audit <durable-path>.json` at step 1 so the file survives, and put that policy
  back after this check.

The wildcards assume no other stage's name starts with `<stage>-` (with stage `prod`, `cms-prod-*` also matches a
`prod-eu` stage). Where one does, name the resources exactly.

A transaction (`vss_rename.py`) is authorized as its `PutItem`, `UpdateItem` and `DeleteItem` parts; there is no
separate IAM action for it.

<!-- stacks/*.py hits inside inline Lambda code don't count. -->
<!-- verify: cd deployment && grep -hoE '\.(create_backup|describe_backup|(put|get|delete)_resource_policy|describe_table|filter_log_events|list_application_versions|list_application_snapshots|describe_task_definition|list_tasks|describe_tasks|stop_task|describe_user_pool(_client)?|get_function_configuration|get_secret_value|describe_secret|get_bootstrap_brokers|list_hosted_zones_by_name|get_paginator\("[a-z_]+")\(?' scripts/*.py stacks/*.py ../services/connectors/oem1/seed_manifest.py | sort -u; grep -hoE 'aws [a-z0-9-]+ [a-z0-9-]+' Makefile scripts/*.sh | sort -u -->

Not in the role, on purpose:

- **CloudFormation writes.** `cdk deploy` runs through the bootstrap's deploy role and its CloudFormation execution
  role, so the upgrade role needs only the `cdk-*` `AssumeRole` above. That is the admin-equivalent grant described
  at the top of this section.
- **Restoring a table from its backup** (`dynamodb:RestoreTableFromBackup`, plus writes on the new table). Add these
  only if a rollback needs a restore.
- **`iot:Publish`.** `make phase4`'s validation publishes a test message to `topic/telemetry`. Without the permission
  that check prints a failure and the deploy goes on.
- **AVX's parameter** (4.3 and rollback row 4(5)): `ssm:PutParameter` on `/cvx/<stage>/vss-units-switch-ms` is in
  the AVX account, from a role there. The ADP adapter's `VSS_UNITS_SWITCH_MS` is set in ADP.

### What is banned during the upgrade

| From | Until | Don't run |
|---|---|---|
| Step 1 | Step 5's `make data-processing` completes | Decoder-manifest `POST` or `DELETE` (a table policy blocks the API's writes until just before that deploy, so the new API isn't refused when it comes up; don't use the API until the deploy completes) |
| Step 3 | Step 4's aligner `--apply` | `make seed-event-catalog`, `make staging-deploy`, `make deploy-all`. They refuse at the seed step, by design, but `deploy-all` and `staging-deploy` deploy the foundation and streaming stacks (main_api, the UI, Flink) before they get there, so the refusal is no safety net |
| Step 3 | — | Any catalog, decoder-row or snapshot write from a tree older than v0.6.0 |
| Step 4.5 | Step 5.2.6's `make deploy-simulation` | Starting a simulation (the old simulator sends old units) |
| Step 4 (first own-key move) | Step 6 | `make deploy-flink-fast`, `make configure-flink`, any `UpdateApplication` on the `cms-<stage>-flink-*` apps other than those the steps below run (4.4, 5.2.1, 5.2.3's re-pin, 5.2.5, 6), any `cms-<stage>-flink` or fleetwise stack deploy other than step 5's two |

`deploy-flink-fast` and `configure-flink` refuse on their own while any Flink app runs from its own JAR key.

## The steps

`<stage>`, `<region>` and `<profile>` are yours. Every `make` command below also takes
`DEPLOYMENT_STAGE=<stage> AWS_REGION=<region> AWS_PROFILE=<profile>`; it is left out for length.

### Step 1: read-only checks, rollback targets, then block decoder-manifest API writes

```bash
.venv/bin/python scripts/vss_rename.py --check --stage <stage> --region <region>
.venv/bin/python scripts/retire_model.py --check --model CMS-FLEET-MODEL --stage <stage> --region <region> --out-dir <dir>
.venv/bin/python scripts/align_event_catalog_signals.py --table cms-<stage>-event-catalog --region <region> --check-units old
```

Stop here if any of the three exits other than as described below. Then record each Meridian manifest's rollback
target, and block the API's decoder-manifest writes:

```bash
.venv/bin/python scripts/pre_upgrade_manifest_snapshots.py --stage <stage> --region <region> --out <dir>/pre-upgrade-manifests.json --dry-run
.venv/bin/python scripts/pre_upgrade_manifest_snapshots.py --stage <stage> --region <region> --out <dir>/pre-upgrade-manifests.json
```

```bash
.venv/bin/python scripts/vss_rename.py --block-api-writes --stage <stage> --region <region>         # dry run
.venv/bin/python scripts/vss_rename.py --block-api-writes --stage <stage> --region <region> --yes --audit <durable-path>.json
```

- `vss_rename.py --check` must PASS (catalog pre-rename, every decoder base in scope). It gates step 2.
- The aligner's `--check-units old` must exit 0 (every event-catalog threshold still in old units). It runs again at
  4.1; running it here shows, before anything changes, that the aligner can reach your table. Read-only runs need
  nothing extra on a `prod` (or `prd`) stage; every aligner `--apply` there (4.7, or the rollback's `--undo`) also
  needs `--confirm-prod <account-id>`, the 12-digit account of the credentials. On a v0.5.x table it also accepts
  `maintenance.tire_pressure` at 28 (the value v0.5.x seeded) and prints `n/a` for `maintenance.flat_tire` when the
  table has no such row (only `seed_vsa_demo_events.py` seeds it).
- `pre_upgrade_manifest_snapshots.py` must run here, before step 3 renames the decoder rows. For each Meridian
  manifest it records the sync ID to roll back to: the current pointer's, or, where a model has no pointer yet (the
  usual v0.5.x case), a snapshot it builds of today's decoder rows (`generate_decoder_manifest.py --snapshot-only`:
  a DynamoDB snapshot and a content-addressed S3 object, no pointer, so no car sees it). It refuses a manifest
  already in VSS units and never overwrites `--out`. Keep the file: step 4.9's rollback lines come from it (the
  sha256 it prints lets you check later that the file is unchanged: `shasum -a 256 <file>`). A model with no pointer
  and no decoder rows (every Meridian model on a v0.5.x deployment: its `deploy-all` seeds no Meridian rows, and its
  cars decode `cms-fleet-v3` by fallback) gets no snapshot: the file records `"rollback_sync_id": null` and the
  script prints `no rollback target` for it. Step 4.9 says what that means for the rollback.
- `retire_model.py --check` exits non-zero here, by design: its lists are what step 5 migrates. Keep its JSON as the
  migration's input. List 6 names VINs whose recent check-in fell back to the default manifest; each must be fixed
  (moved by step 5's map) or accepted by VIN with `--accepted-vins <file>` before step 5's deploys.

### Step 2: early reader units

- **AVX** (if you run the Agentic Vehicle Experience accelerator): deploy its release that accepts both paths.
- The FWE telemetry processor and the lake writer don't move here: the tag's JAR converts units as soon as it runs,
  so both move at step 4 (4.2, 4.4). The risk of this order: an unplanned restart of the old processor between step
  3 and step 4 loses renamed signals' `json_field`s in its output (not in the lake) until step 4 moves it.

### Step 3: rename the catalog and the decoder rows

```bash
.venv/bin/python scripts/vss_rename.py --apply --stage <stage> --region <region>         # dry run: lists every change
.venv/bin/python scripts/vss_rename.py --apply --stage <stage> --region <region> --yes --transcript <durable-path>.json
.venv/bin/python scripts/vss_rename.py --check --stage <stage> --region <region>
```

- `--apply --yes` takes an on-demand backup of `cms-<stage>-decoder-manifest` first (named
  `vss-6.1-rename-<time>`; its ARN is the transcript's `backup_arn`) and refuses to write until it is
  `AVAILABLE`. It writes a before-image transcript and prints its SHA-256: keep both. Without `--transcript` the file
  goes to `/tmp`, which doesn't survive a reboot.
- It brings each catalog row's VSS attributes to the release's seed (`vss_path`, `signal_id`, `alias_of_signal_id`,
  `data_type`, `unit`, `min_value`, `max_value`, `emit_json_field`, `alternate_json_fields`), each write conditional
  on the value it scanned; other attributes, such as an operator's description, stay. So the catalog's units change
  here, before step 4. It merges retired rows into their canonical IDs, and replaces each in-scope decoder
  partition's items with the new paths and IDs. A `CONVERT` row gets the converted factor and offset in the same
  write. Every partition ends fully converted, or nothing is written to it.
- **Legacy base partitions.** Step 3 converts `cms-fleet-v3` and `cms-fleet-v4` (and any other legacy base in scope)
  in place. That changes no car: a car decodes with the manifest snapshot it already has, the snapshot keeps the
  scaling it was published with, and no legacy base is published from step 1 to step 5's data-processing deploy
  (step 4.9 publishes only the seven Meridian manifests). From step 4 the processor converts those cars' samples,
  because their snapshot carries no `vssUnits = "6.1"` marker. At step 5 the cars move to per-model manifests
  published from converted partitions with the marker, so the car converts and the processor doesn't. A manifest
  published later from a converted legacy base is marked too; a partly converted one is refused. A car you keep on a
  legacy base past step 5 gets converted, marked bytes at that base's next publish.
- Don't restart the FWE telemetry processor in this step.
- The critical-event engine starts refusing its P0 rules within one 5-minute refresh. The clock for the 120-minute
  limit starts here.

### Step 4: units switch, then the one manifest publish

Run 4.1-4.9 back to back with no other deploy in between.

1. Event-catalog thresholds are still old:
   `.venv/bin/python scripts/align_event_catalog_signals.py --table cms-<stage>-event-catalog --region <region> --check-units old`
   (exit 0).
2. Deploy the lake writer and LKS, if you run them:
   `make deploy-fwe-lake DEPLOY_FWE_LAKE_WRITER=true FWE_LAKE_ALARM_EMAIL=<email>` (pass your current
   `FWE_LAKE_RETENTION_ENABLED` value; `true` turns retention on) and
   `DEPLOY_LKS=true cdk deploy cms-<stage>-lks --exclusively` (with the context flags in `docs/deployment-reference.md`
   § LKS).
3. Record the switch time: `date +%s000`. Write it as `VSS_UNITS_SWITCH_MS=<ms>` in `config/<stage>.env` and keep
   it in your deploy source. If you run AVX, set its `/cvx/<stage>/vss-units-switch-ms` parameter to the same value
   (AVX `docs/DEPLOYMENT.md`) before its next deploy.
4. Move three Flink apps to their own JAR objects, in this order (each prints its rollback line). `UPLOAD=1` uploads
   the local build `modules/flink/target/cms-telemetry-processor-1.0.0.zip`, so build it from the tag checkout first
   (`cd ../modules/flink && ./build.sh`). Where the app names no `ObjectVersion`, each target finds its rollback
   version by matching the app's `CodeMD5`; for a version uploaded in parts (CDK's upload of the release JAR) it
   downloads the version to hash it.
   ```bash
   make fw-processor-own-key FLINK_APP=trip-processor UPLOAD=1
   make seed-manifest-oem1                                            # only if you run OEM1
   make fw-processor-own-key FLINK_APP=oem-telemetry-processor UPLOAD=1   # OEM1 option (b), see below
   make fw-processor-own-key UPLOAD=1                                  # the FWE telemetry processor
   ```
   **OEM1.** The own-key target refuses an app with snapshots disabled
   (`describe-application` → `ApplicationSnapshotConfigurationDescription.SnapshotsEnabled`). If yours has them
   disabled, or you don't run OEM1 (the OEM app is deployed anyway, and 4.6 checks it), use option (a): skip the two
   OEM lines here, and stop the app
   (`aws kinesisanalyticsv2 stop-application --application-name cms-<stage>-flink-oem-telemetry-processor`) just
   before 4.6, whose preflight requires it stopped. It starts again at step 5 (5.2.1). OEM1 data waits in
   `cms-telemetry-oem` while it is stopped (a delay, not a loss, inside the topic's retention).
5. Stop every running simulation (each task in the `cms-<stage>-simulation` cluster:
   `aws ecs stop-task --profile <profile> --region <region> --cluster cms-<stage>-simulation --task <arn>`) and start none until 5.2.6. The tag's
   simulation stack can't deploy yet: it imports the CS portal's app client
   (`cms-<stage>-ui-cs-portal-client-id`), which the tag's UI stack creates at 5.2.3, so the simulator moves to VSS
   units at 5.2.6. Move your own producers to VSS units here.
6. Preflight, with the keys the own-key targets printed:
   `make vss-units-preflight EXPECT_FW_KEY=<key> EXPECT_TRIP_KEY=<key> EXPECT_OEM_KEY=<key>`
   (leave out `EXPECT_OEM_KEY` under OEM1 option (a); the OEM app must then be stopped). Exit 0 required.
7. Convert the event-catalog thresholds:
   `.venv/bin/python scripts/align_event_catalog_signals.py --table cms-<stage>-event-catalog --region <region>`
   (dry run), then the same with `--apply` (on `prod`, add `--confirm-prod <account-id>`), then `--check-units vss`
   (exit 0). `--apply` prints its backup's path and sha256: keep both, the rollback's `--undo` needs them. On a
   v0.5.x table the tire-pressure warning (`maintenance.tire_pressure`) goes from 28 PSI to 172.36 kPa (25 PSI):
   v0.6.0 also lowers that threshold.
8. Convert the critical-event rules, if the engine runs (from the SSO session):
   ```bash
   .venv/bin/python scripts/vss_convert_critical_rules.py --stage <stage> --region <region> --check-against-catalog scripts/signal_catalog_seed.json
   .venv/bin/python scripts/vss_convert_critical_rules.py --stage <stage> --region <region> --apply --switch-ms <VSS_UNITS_SWITCH_MS>
   ```
   `--apply` refuses unless the switch time matches `config/<stage>.env` and 4.7 has run. It writes a backup of the
   rows first and prints its path: keep it. One 5-minute refresh later the engine loads the converted rules. On a
   `prod` stage `--apply` also needs `--confirm-prod <account-id>`. The tag's `scripts/seed_critical_events.py`
   carries the same converted rows, so its `--enable` and `--disable` work on them from here on. If the first
   command reports `0 row(s) to convert` (no critical-event rules seeded), skip the `--apply`.

   Then the converting readers in other accelerators: AVX's release that reads VSS units, deployed after its
   `/cvx/<stage>/vss-units-switch-ms` parameter is set (4.3). If you run the ADP accelerator's predictive-maintenance
   CMS adapter, set its `VSS_UNITS_SWITCH_MS` to the same value: unset, it reads kPa and km/h as PSI and mph. ADP's
   CMS replica needs no deploy here.
9. Publish: the model and row seeds from the tag, then the seven Meridian manifests.
   ```bash
   .venv/bin/python scripts/vss_rename.py --check --stage <stage> --region <region>     # PASS again
   make seed-vehicle-models
   make seed-decoder-rows
   SKIP_PUBLISH_GUARD=1 make publish-model-manifests
   make activate-vehicle-models
   ```
   `SKIP_PUBLISH_GUARD=1` is right here: the publish guard passes a model with no pointer yet or an unchanged one and
   stops where a pointer would move, and on this upgrade the pointers that exist are meant to move. The move guard still checks every car before its model's pointer moves. A STOP stops
   the loop: that model's pointer and every later model's stay where they were; fix the cause and re-run.
   `activate-vehicle-models` moves any model the seed created as DRAFT to ACTIVE (a no-op where they are already
   ACTIVE); step 5's P1 refuses a target that isn't ACTIVE.
   The rollback for each model is the line step 1's `pre_upgrade_manifest_snapshots.py` printed:
   `.venv/bin/python scripts/generate_decoder_manifest.py --profile <profile> --stage <stage> --region <region> --manifest <ref> --rollback <rollback_sync_id>`,
   with `rollback_sync_id` from `pre-upgrade-manifests.json`. It works for a first publish too (no pointer before
   4.9, the usual v0.5.x case): the target is the old-unit snapshot step 1 built, and the move guard checks every car
   as for any move. Without that file there is no old-unit target for a first publish: then don't roll back steps 4
   or 3 (old thresholds and rules against VSS-unit data leave those cars' P0 rules silent with no alarm); stop with
   the data in VSS units and fix forward. The same holds for a model the file records with
   `"rollback_sync_id": null` (every Meridian model on v0.5.x): it has no pointer rollback, so on a v0.5.x stage
   where any car names a Meridian model, rolling back past 4.9 isn't available; fix forward. Check before rolling
   back step 4, and after row 5 has undone P1 (P1 moves cars onto these models):
   `aws sts get-caller-identity --profile <profile>` (must name the stage's account), then
   `aws dynamodb scan --profile <profile> --region <region> --table-name cms-<stage>-storage-vehicles --filter-expression "begins_with(modelManifestName, :m)" --expression-attribute-values '{":m":{"S":"MERIDIAN-"}}' --select COUNT`
   must report `"Count": 0`.
   This is the one manifest change for cars already on a Meridian model: they move at their next check-in, and every
   new snapshot carries `vssUnits = "6.1"`.

Inside step 4, from the first source that moves to km/h until 4.7, the non-P0 speed rules (`safety.speeding` and
the harsh-driving and following-distance conditions) can over-fire on km/h against mph thresholds.

Checks after step 4: one P0 coolant evaluation fires on converted values (a car's coolant above 125 °C) at least 5
minutes after 4.7 (a new episode for that car in `cms-<stage>-critical-events`: query its `vehicleId`); `vss_rename.py --check` passes.

### Step 5: retire `CMS-FLEET-MODEL`, then deploy the services

1. Move the cars and retire the model. Each phase is a dry run first, then the same command with `--apply`; each
   writes a before-image to `--out-dir` before any write.
   ```bash
   .venv/bin/python scripts/retire_model.py --model CMS-FLEET-MODEL --stage <stage> --region <region> --out-dir <dir> --phase P1 --map <map.json>
   .venv/bin/python scripts/retire_model.py --model CMS-FLEET-MODEL --stage <stage> --region <region> --out-dir <dir> --phase P2
   .venv/bin/python scripts/retire_model.py --model CMS-FLEET-MODEL --stage <stage> --region <region> --out-dir <dir> --phase P3
   .venv/bin/python scripts/retire_model.py --model CMS-FLEET-MODEL --stage <stage> --region <region> --out-dir <dir> --phase P4
   .venv/bin/python scripts/retire_model.py --model CMS-FLEET-MODEL --stage <stage> --region <region> --out-dir <dir> --phase P5 --also-retire cms-fleet-v4
   ```
   - The map is a JSON object `{"<vin>": {"modelManifestName": "MERIDIAN-<NAME>", "model": "<display>", "name": "<name>"}}`
     (`model` and `name` optional). P1 refuses an unmapped car, a target model that isn't ACTIVE with a published
     manifest, and a car whose `fuelType` doesn't match the model's `powertrain`. It runs the move guard per car.
   - P2 removes `decoderManifestId` from campaign rows; P3 removes `applicableModels` from event rows; P4 marks the
     model RETIRED (refuses while a car names it); P5 marks the `cms-fleet-v3` (and `cms-fleet-v4`) metadata records
     RETIRED. Leave out `--also-retire cms-fleet-v4` if you have no such record.
   - Then `retire_model.py --check` must exit 0, and again before each deploy below.
2. Deploy, one at a time, checking each before the next:
   1. The campaign-sync Flink app alone: build the Flink JAR, `aws s3api put-object` it to
      `jars/cms-telemetry-processor-1.0.0.zip` in the Flink JAR bucket, then one
      `aws kinesisanalyticsv2 update-application` on `cms-<stage>-flink-campaign-sync-processor` with that
      `ObjectVersion`. Record its version, object version and property map before and after. If the
      `update-application` is refused with "Failed to take snapshot … experiencing downtime", the app is in a
      restart loop (on a stage where no FWE car has checked in, its `fw-checkin` topic doesn't exist yet):
      `stop-application --force`, wait for `READY`, run the `update-application`, then `start-application` with
      `SKIP_RESTORE_FROM_SNAPSHOT` as below.
      Under OEM1 option (a), start the OEM app on that same release JAR now. First record its `ApplicationVersionId`,
      code location and `CodeMD5` (`describe-application`) for rollback, and find the `jars/` version whose bytes
      match that `CodeMD5`: list the key's versions (`aws s3api list-object-versions`), download each and hash it.
      The app has no `ObjectVersion` of its own, and after the `put-object` above the key's newest version is the
      release JAR. If no version matches, stop: the app would have no rollback. Leave it stopped and resolve this
      before going on. Then `make seed-manifest-oem1` (if you run
      OEM1), then
      `aws kinesisanalyticsv2 update-application --application-name cms-<stage>-flink-oem-telemetry-processor --current-application-version-id <id> --application-configuration-update '{"ApplicationCodeConfigurationUpdate":{"CodeContentUpdate":{"S3ContentLocationUpdate":{"FileKeyUpdate":"jars/cms-telemetry-processor-1.0.0.zip","ObjectVersionUpdate":"<version>"}}}}'`,
      then `aws kinesisanalyticsv2 start-application --application-name cms-<stage>-flink-oem-telemetry-processor --run-configuration '{"ApplicationRestoreConfiguration":{"ApplicationRestoreType":"SKIP_RESTORE_FROM_SNAPSHOT"}}'`.
      `<version>` is the `VersionId` from the `put-object` above; `<id>` is the app's current `ApplicationVersionId`.
      A plain `start-application` would run the old JAR.
   2. `make deploy-commands`
   3. **First, give simulator certificates the sim device policy.** v0.6.0 splits the vehicle device policy:
      `CMS-Vehicle-IoT-Policy-Scoped` connects as `client/<thing>` only, and the simulator client IDs
      (`<thing>-sim`, `<thing>-sim-*`) move to a new `CMS-Vehicle-IoT-Policy-Sim`, which CMS attaches to the
      certificates whose key it stores (every certificate CMS mints). The first certificate v0.6.0 code mints (main_api
      from this `phase1`, or a v0.6.0 operator script at any time) republishes the scoped policy without the simulator
      IDs, and a simulator whose certificate lacks the sim policy then can't connect. The sweep creates the sim policy
      and attaches it to every such certificate; v0.5.x's scoped policy already grants the same IDs, so it changes
      nothing that runs. Run it even if you don't use the simulator: sub-step 7 refuses to narrow the scoped policy
      until every stored-key certificate holds the sim policy. A dry run, the writes, then the check:
      ```bash
      .venv/bin/python scripts/sim_device_policy.py --stage <stage> --region <region> --sweep
      .venv/bin/python scripts/sim_device_policy.py --stage <stage> --region <region> --sweep --apply --account-id <account-id>
      .venv/bin/python scripts/sim_device_policy.py --stage <stage> --region <region> --check --sim-client-log-days 14
      ```
      The check must report (b) PASS **before `make phase4` and `make phase1`** (the first v0.6.0 mint after them
      narrows the scoped policy). (a) is reported only, before the narrowing. (c) names (as `...<last4>`) each car
      that connected as a simulator in the last 14 days and has no certificate holding the sim policy. Once (b)
      passes, such a car has no usable stored key: its row is out of sync with its secret (often after a re-VIN,
      when (c) names the old VIN for up to 14 days), has no secret, has a deleted secret, has no ACTIVE certificate,
      or is gone. No new simulator can run for it, with or without the sim policy (the launch is refused, or for an
      inactive certificate the connection is), and simulations are stopped since step 4.5, so the narrowing breaks
      nothing for it. A (c) FAIL is therefore a list, not a blocker.

      To run a named car's simulator again later: if its row is out of sync or has no secret and still carries its
      certificate in plaintext (a re-VIN leaves it so), re-sync it, then run the sweep again, then scrub the
      plaintext from the row. The re-sync and the scrub act on every such row in the table. They run outside the
      upgrade role, with a role that has only these permissions:
      - Secrets Manager `CreateSecret`, `PutSecretValue`, `DescribeSecret` and `TagResource` on
        `cms/<stage>/vehicle-cert/*` (the copy), and `GetSecretValue` there too (the scrub reads each secret's
        certificate ID before it removes the row's copy);
      - DynamoDB `Scan` and `UpdateItem` on `table/cms-<stage>-storage-vehicle-certificates`.

      `migrate_vehicle_cert_secrets.py` takes no `--profile`, so the commands name the profile in `AWS_PROFILE`:
      `<resync-profile>` for that role, `<profile>` for the upgrade role (the sweep). Each is a dry run first, then
      the writes:
      ```bash
      AWS_PROFILE=<resync-profile> .venv/bin/python scripts/migrate_vehicle_cert_secrets.py --stage <stage> --region <region> --phase copy
      AWS_PROFILE=<resync-profile> .venv/bin/python scripts/migrate_vehicle_cert_secrets.py --stage <stage> --region <region> --phase copy --apply --account-id <account-id>
      AWS_PROFILE=<profile> .venv/bin/python scripts/sim_device_policy.py --stage <stage> --region <region> --sweep
      AWS_PROFILE=<profile> .venv/bin/python scripts/sim_device_policy.py --stage <stage> --region <region> --sweep --apply --account-id <account-id>
      AWS_PROFILE=<resync-profile> .venv/bin/python scripts/migrate_vehicle_cert_secrets.py --stage <stage> --region <region> --phase scrub
      AWS_PROFILE=<resync-profile> .venv/bin/python scripts/migrate_vehicle_cert_secrets.py --stage <stage> --region <region> --phase scrub --apply --account-id <account-id>
      ```
      The scrub prints `SKIP` for a row whose secret it can't read (a missing `GetSecretValue` too) or whose
      secret names another certificate ID; that row keeps its plaintext.

      Record the scoped policy's default version for sub-step 7's rollback:
      `aws iot get-policy --profile <profile> --region <region> --policy-name CMS-Vehicle-IoT-Policy-Scoped --query defaultVersionId`.
      If it fails with `ResourceNotFoundException`, the stage has no scoped policy yet and there is nothing to roll
      back. If v0.6.0 code has already minted a certificate, the default is already the narrowed document: record
      instead the newest version whose document allows `client/<thing>-sim*`
      (`aws iot list-policy-versions` and `aws iot get-policy-version` on the same policy).

      Then `make phase1` (the `cms-<stage>-iot`, `cms-<stage>-storage` and `cms-<stage>-ui` stacks, with `cms-<stage>-msk`
      as a dependency; main_api must carry `VSS_UNITS_SWITCH_MS`, read from `config/<stage>.env`). The UI stack and its
      CS portal client are v0.6.0 from here.
      **Run `make phase4` before this `make phase1`,** after a `cdk diff` with `phase4`'s environment that shows no
      change to the FWE processor, trip or OEM apps (it does show the `cms-<stage>-flink-geofence-processor` app
      deleted: v0.6.0 evaluates fences in the critical-event engine, see the geofences below). v0.6.0 removes the
      unused `DatalakeBucket` from `cms-<stage>-storage`, and the v0.5.x `cms-<stage>-flink` still imports its export,
      so a storage update that runs first fails with "Export … cannot be deleted as it is in use by cms-<stage>-flink".
      After `phase4`, `aws cloudformation list-imports --export-name cms-<stage>-storage:ExportsOutputRefDatalakeBucketCC682AD4DF67CEEB`
      must answer "is not imported by any stack"; then run `make phase1`. The bucket has `DeletionPolicy: Retain`, so
      it stays in the account outside the stack (`cms-<stage>-storage-datalakebucket…`); nothing in CMS wrote to it, so
      empty and delete it by hand if you like, but only after `phase4` (deleting it earlier frees the global name while
      the Flink role still grants writes on it).
      That `phase4` also drops `S3_DATALAKE_BUCKET` from `cms-<stage>-flink-telemetry-enhanced-final`, so its `cdk diff`
      shows `TelemetryEnhancedProcessor` Modify (environment only) and the app restarts from its latest snapshot. The
      template names the JAR key without an `ObjectVersion`, so the restart would load the release JAR from 2.1. Before
      `phase4`, record the app's `ObjectVersion` (or, if it has none, the `jars/` version matching its `CodeMD5`, as in
      2.1; if no version matches, stop); right after, put it back with 2.1's `update-application` command
      (`FileKeyUpdate` and `ObjectVersionUpdate`) on `cms-<stage>-flink-telemetry-enhanced-final`, a second restart, so
      it stays on the pre-upgrade JAR until step 6. Between the two restarts (a few minutes) it runs the release JAR.
      **Geofences from v0.5.x.** v0.6.0's critical-event engine evaluates only schema-2 fences, and `phase4`
      deleted the v0.5.x geofence processor, so from `phase4` until this migration finishes no fence is checked: run
      it straight after this `phase1`, which added the geofences table's `fleetId-index`. Keep the write policy off
      while it runs (`GEOFENCES_WRITE_POLICY` unset or `false` in `config/<stage>.env`; v0.5.x has no such line):
      with it on, only the commands API role can write fences, so the migration's writes are refused. Do these six
      actions in a row:
      1. A dry run. It lists every row it would change and every fence the engine would refuse:
         `.venv/bin/python scripts/migrate_geofences_v2.py --stage <stage> --region <region>`
      2. A backup, the only copy of the old rows (expiry included). Wait until it is `AVAILABLE`:
         ```bash
         aws dynamodb create-backup --profile <profile> --region <region> --table-name cms-<stage>-storage-geofences --backup-name geofences-pre-v060
         aws dynamodb describe-backup --profile <profile> --region <region> --backup-arn <BackupArn from create-backup> --query BackupDescription.BackupDetails.BackupStatus
         ```
      3. The real run, which writes a report of every row it changed:
         `.venv/bin/python scripts/migrate_geofences_v2.py --stage <stage> --region <region> --apply --account-id <account-id> --report <dir>/geofences-migration.json`
      4. A second dry run (the command in 1). It must find 0 to change.
      5. **Turn the write policy on** (required): set `GEOFENCES_WRITE_POLICY=true` in `config/<stage>.env`, keep it in
         your deploy source, and run `make phase1` again. Then
         `aws dynamodb get-resource-policy --profile <profile> --region <region> --resource-arn arn:aws:dynamodb:<region>:<account-id>:table/cms-<stage>-storage-geofences`
         must show the `OnlyCommandsWritesGeofences` statement. Don't go on to 5.2.4 without it: with the policy
         off, IAM alone decides who can write the fences table, so any role with broad DynamoDB write access can
         change fences without the API's checks.
      6. **Turn fence checking on** (required if you used v0.5.x fence alerts). v0.6.0's fence rules are seeded off,
         like every critical event, so a migrated fence raises nothing until its rule is on. From the SSO session
         (step 4.8):
         `.venv/bin/python scripts/seed_critical_events.py --apply --stage <stage> --region <region> --enable critical_event.geofence_exit`
         (on `prod` add `--confirm-prod <account-id>`); enable `geofence_enter`, `geofence_dwell` or
         `geofence_speed` the same way if your fences use them. Run it without `--apply` first to see the rows it writes.
         Within 5 minutes the engine has the rule; after that, a car leaving a migrated fence opens an episode
         (`GET /api/v1/geofence-events`).

      Each old fence becomes a circle with one exit rule and no longer expires; inactive fences are migrated too.
      A fence the dry run marks `would be refused by the engine` (its name, or a radius outside 0.05-100 km) is
      migrated but the engine skips it: edit or delete it afterwards, through the API. A row with no `vehicleId` is
      skipped. There is no undo script; the report lists every row changed, and the backup holds each row as it was.
      A restore from the backup creates a new table: copy rows back from it rather than deleting the live table, and
      turn the write policy off for the copy (`GEOFENCES_WRITE_POLICY=false`, `make phase1`), then back on with action
      5's check. The commands API is already v0.6.0 (5.2.2), so no old API writes old-schema fences after this.
   4. `.venv/bin/python scripts/vss_rename.py --unblock-api-writes --stage <stage> --region <region> --yes`, then
      `make data-processing`. It deploys only `cms-<stage>-data-processing` (`--exclusively`) and imports the UI
      stack's user-pool ARN and CS portal client ID, so it runs after 5.2.3's `phase1`; it refuses when the UI stack
      isn't there. The unblock removes step 1's table policy, so from here until `make data-processing` completes the
      decoder-manifest `POST`/`DELETE` ban (§ "What is banned during the upgrade") is the only guard: don't use them.
      Then `make deploy-connected-services` (the CS portal, if you run it: both of its backends, the UI and
      data-processing stacks, are v0.6.0 now; it needs `npm ci` in `modules/connected_services_ui` first, and
      `COGNITO_USER_POOL_ID`, `COGNITO_DOMAIN` and `CONNECTED_SERVICES_UI_CALLBACK_ORIGIN` in `config/<stage>.env`).
   5. `make deploy-fleetwise` (`phase4` already ran in sub-step 3). The fleetwise deploy can re-point the
      campaign-sync app at the key's newest object: if its `ObjectVersion` (`describe-application`) is no longer
      5.2.1's, re-pin it with one
      `update-application`.
   6. `make deploy-simulation` (the published simulator images; if the tag's images aren't published at its version
      yet, `SIM_IMAGE_MODE=asset`, which builds them locally and needs Docker). Simulations can start again from here.
   7. **Narrow the scoped device policy.** Every unit that mints certificates is v0.6.0 now (the simulation image
      since sub-step 6), so none republishes the old document. A dry run, the write, then the check:
      ```bash
      .venv/bin/python scripts/sim_device_policy.py --stage <stage> --region <region> --publish-scoped
      .venv/bin/python scripts/sim_device_policy.py --stage <stage> --region <region> --publish-scoped --apply --account-id <account-id>
      .venv/bin/python scripts/sim_device_policy.py --stage <stage> --region <region> --check --expect-narrow --sim-client-log-days 14
      ```
      `--publish-scoped` refuses, writing nothing, unless every stored-key certificate holds the sim policy; re-run
      the sweep, then retry. The check must report (a) and (b) PASS; read (c) as in sub-step 3 (a simulator
      started since sub-step 6 loaded a stored key, so its certificate is one (b) covers). If a simulator
      can't connect afterwards, run the sweep again (`--sweep --apply`), which attaches the sim policy to its
      certificate. Prefer that to the undo below.

      After the narrowing, a certificate whose key CMS doesn't store can connect only as its own car **if it holds
      only `CMS-Vehicle-IoT-Policy-Scoped`**. v0.4.x minted certificates onto `CMS-Vehicle-IoT-Policy`, which allows
      `iot:Connect` on `client/*`. A certificate still on that policy can connect with any client ID, and `--check`
      doesn't look at it. To list them, with a profile that has `iot:ListTargetsForPolicy` on
      `policy/CMS-Vehicle-IoT-Policy` (grant it on that policy ARN, not `*`; the upgrade role doesn't have it):
      `aws iot list-targets-for-policy --profile <iot-read-profile> --region <region> --policy-name CMS-Vehicle-IoT-Policy`.

      Undo the narrowing only as a last resort. Make the version you recorded in sub-step 3 the default again:
      `aws iot set-default-policy-version --profile <profile> --region <region> --policy-name CMS-Vehicle-IoT-Policy-Scoped --policy-version-id <recorded id>`.
      On a stage upgraded from v0.5.x, that version is v0.5.x's document. It has these effects until v0.6.0 code next
      mints a certificate, which publishes the narrowed document again:
      - Every certificate on the scoped policy can connect as `<thing>-sim` and `<thing>-sim-*` again, including
        one whose key CMS doesn't store.
      - The v0.6.0 OTA grant `iot:AssumeRoleWithCertificate` is gone. Cars can't get credentials from the OTA role
        alias, so they can't fetch OTA artifacts.
      - The Deny on a car publishing to its own `.../ota/offer` topic is gone.
3. If you run ADP's CMS replica: rows projected before P1 keep the old model name.

### Step 6: Flink apps back on the shared JAR

```bash
make fw-processor-shared-key UPLOAD=1
make fw-processor-shared-key FLINK_APP=trip-processor UPLOAD=1
make fw-processor-shared-key FLINK_APP=oem-telemetry-processor UPLOAD=1   # option (b) only
```

- Run all three from the same tag checkout without rebuilding in between. Each run uploads the local build as a new
  `jars/` version, so the three apps run the same bytes at three version IDs. Each prints its rollback line.
- This is the planned processor restart: emitted names switch to the new paths.
- Then the other `cms-<stage>-flink-*` apps (maintenance, safety, event-driven, and the rest), which still run the
  pre-upgrade JAR (step 5's `phase4` changes only `telemetry-enhanced-final`'s environment, and sub-step 3 re-pins
  it): `make deploy-flink-fast`, once no app is on its own key (it refuses otherwise). It puts every app on the newest `jars/` build, but it force-stops the apps (except
  the critical-event engine) and starts them with `SKIP_RESTORE_FROM_SNAPSHOT`, so each reprocesses or skips the
  records since its last checkpoint.

Then, if you run the critical-event engine, add v0.6.0's new rules and their car campaigns. The engine and the
rule rows are in place from here: step 4.8 converted your rows, and every app now runs the v0.6.0 JAR, which
routes and re-checks `cms-critical-*` uploads. The cars are on Meridian models (step 5's P1).

1. From the SSO session (step 4.8), write the rows the tag adds (crash, tire blowout, severe wheel vibration,
   engine stalled while moving, and any stage 2a or fence row you don't have yet). They are written off. `--apply` skips a stored row
   whose `rule_version` is not lower than the seed's and rewrites (still off) one that is lower. If a stored row
   that is on has a lower version, the whole `--apply` refuses and writes nothing: name it with `--enable <id>` to
   keep it on. (`--disable <id>` turns it off but writes only the rows you name; run a plain `--apply` after it.) Dry run first:
   ```bash
   .venv/bin/python scripts/seed_critical_events.py --stage <stage> --region <region>
   .venv/bin/python scripts/seed_critical_events.py --apply --stage <stage> --region <region>
   ```
2. Turn on the rules you want, one `--enable <event_id>` each, for example
   `--apply --stage <stage> --region <region> --enable critical_event.crash_stopped`. On `prod` add
   `--confirm-prod <account-id>` to every `--apply`.
3. Put the car campaigns on the cars (no SSO needed):
   ```bash
   make critical-campaigns DEPLOYMENT_STAGE=<stage> AWS_REGION=<region> AWS_PROFILE=<profile> ALL_FWE_CARS=1           # dry run
   make critical-campaigns DEPLOYMENT_STAGE=<stage> AWS_REGION=<region> AWS_PROFILE=<profile> ALL_FWE_CARS=1 APPLY=1
   ```
   Or `VINS="<VIN> <VIN>"` for named cars. On `prod` add `CONFIRM_PROD=<account-id>`. When it writes, `APPLY=1` prints a run
   record path: keep it with your other rollback values; `ROLLBACK=<run record>` (with `APPLY=1`) undoes the run. Run this
   again whenever you add cars. Details: [`DEPLOYMENT.md` § Critical events](DEPLOYMENT.md#critical-events).

v0.6.0 no longer seeds the seven `cms-safety-*` campaign templates (harsh braking, harsh acceleration, harsh
cornering, speeding, lane departure, ESC and AEB activation). As seeded, they ran on no car. An upgrade doesn't delete the
ones you have; you can delete them from `cms-<stage>-campaigns` once no per-car row and no model manifest names
them.

### Step 7: after 7 days, remove the `cms-fleet-v3` pointer

Run `retire_model.py --check` every day from step 5 until this step. A non-empty list is re-migrated with its phase
the same day. Then:

```bash
.venv/bin/python scripts/retire_model.py --model CMS-FLEET-MODEL --stage <stage> --region <region> --out-dir <dir> --phase P6
.venv/bin/python scripts/retire_model.py --model CMS-FLEET-MODEL --stage <stage> --region <region> --out-dir <dir> --phase P6 --apply
```

P6 refuses while an ACTIVE model names the base. After P6, undo P6 before any code rollback.

Then remove the upgrade role (see [The upgrade role](#the-upgrade-role)). A rollback after that needs it again:
recreate it from the table. The daily `vss_rename.py --check` below only reads; run it with a read-only role.

Run `vss_rename.py --check` daily until the old-path aliases are removed in a later release.

## What v0.6.0 does not migrate

- **Campaign rows naming retired signal IDs.** Cars still collect them: the campaign-sync validator maps each retired
  ID to its canonical ID at sync. The rows still show the retired IDs in the UI and the API until you edit them.
  A later release that removes that mapping will need the rows converted first.
- **Stored history.** v0.6.0 doesn't rewrite stored names, IDs or units: lake rows, LKS items, telemetry-table
  items and trip and safety-event speeds written before step 4 keep their old names and units. Readers of stored history accept
  the old names; queries that span step 4 see two units for a converted signal.

## Rollback, by step

Roll back in reverse order. Stop with the data in VSS units if a check below fails. A model's first 4.9 publish
rolls back only to the target step 1 recorded; without `pre-upgrade-manifests.json`, or for a model it records with
no target while a car names that model, don't roll back steps 4 or 3 (step 4.9). Rolling back step 4 opens its own P0 windows: the critical-event P0s are
refused (alarmed) from 4(2) until row 3's undo, and the other P0 rules can't fire between 4(3) and the last VSS-unit
source going back in 4(4). Keep both short, as in step 3's 120 minutes.

| Step | Rollback |
|---|---|
| 1 | `vss_rename.py --unblock-api-writes --stage <stage> --region <region> --yes` |
| 2 | Redeploy the previous AVX release. |
| 3 | `vss_rename.py --undo <transcript> --stage <stage> --region <region>` (dry run), then add `--yes --expect-sha256 <sha256 printed at --apply>`. Catalog paths go back only where they still hold what `--apply` wrote; decoder items go back from the transcript. The backup from `--apply` is the fallback. **If step 4.9 published, roll back each model's pointer first** (row 4(1)), then undo step 3. |
| 4 | Reverse order of 4.9 → 4.1 (for a first publish, only with step 1's `pre-upgrade-manifests.json`, and only for models it records a `rollback_sync_id` for, see 4.9): (1) each model's pointer: `generate_decoder_manifest.py --profile <profile> --stage <stage> --region <region> --manifest <ref> --rollback <rollback_sync_id>` (the line step 1 printed), then wait for the cars to check in on the old builds; (2) critical-event rules, once a 4.8 backup exists and before any processor goes back: restore the rows from the **earliest** 4.8 backup through the seeder role, each put conditional on the converted `rule_version`, then wait at least one 5-minute refresh until the engine has dropped them (its rules-refused alarm in ALARM, rules loaded down by the restored rows); without that evidence stop with the data in VSS units; (3) event-catalog thresholds: `align_event_catalog_signals.py --table cms-<stage>-event-catalog --region <region> --undo <backup> --expect-sha256 <sha256>` with the path and sha256 4.7's `--apply` printed (dry run), then the same with `--apply` (and `--confirm-prod <account-id>` on `prod`), then `--check-units old` (exit 0); it writes back only the attributes the align changed and skips a row whose changed attribute was edited since (exit 1: restore that row by hand); (4) each own-key app back with the `make fw-processor-shared-key ... OBJECT_VERSION=<version>` line its 4.4 run printed, the previous OEM1 manifest re-uploaded (option (b)), and your own JSON/MQTT producers back to old units; under OEM1 option (a), start the stopped OEM app again on its old code (`start-application` with `SKIP_RESTORE_FROM_SNAPSHOT`, as in 5.2.1); (5) remove `VSS_UNITS_SWITCH_MS` from `config/<stage>.env` and your deploy source (set AVX's parameter back to `none`, and unset the ADP predictive-maintenance adapter's `VSS_UNITS_SWITCH_MS` if you set it at 4.8), else a later deploy or the adapter reads old-unit values as VSS. |
| 5 | Data: `retire_model.py --undo <before-image> --stage <stage> --region <region> --apply`, one before-image per phase, P5 back to P1. Code: redeploy the previous artifact of each unit (the previous simulator sends old units while the data is in VSS units: start no simulation until row 4(4)); the campaign-sync app with `update-application` back to the recorded `ObjectVersion` and property map; under OEM1 option (a), the OEM app: `stop-application`, wait until it is `READY`, then `update-application` (with `--current-application-version-id` from a fresh `describe-application`) with `ObjectVersionUpdate` set to the `jars/` version 5.2.1 matched to its `CodeMD5`, and leave it stopped (row 4(4) starts it), and the previous OEM1 manifest re-uploaded (if you run OEM1). Old code with migrated data is safe until P6. Before data-processing rolls back, `vss_rename.py --block-api-writes --yes` again if step 3 stays. Roll data-processing back with `cdk deploy cms-<stage>-data-processing --exclusively` from the previous checkout (with phase1's context, as in `docs/deployment-reference.md` § "Better than either"), not v0.5.x's `make data-processing`: that target has no `--exclusively` and would redeploy `cms-<stage>-ui` with `GUARD_CTX_FLAGS` only. A code rollback of `cms-<stage>-storage` to v0.5.x also removes the fence write policy (v0.5.x has none); on the next roll forward, the fence migration's action 5 and its check apply again. Device policy: after a code rollback to v0.5.x, make 5.2.3's recorded scoped-policy version the default again (`aws iot set-default-policy-version`, as in 5.2.7); v0.5.x code would restore the wide document only at its first mint. The sim policy can stay attached: it grants a subset of the wide document, and v0.5.x detaches every attached policy before it deletes a certificate. |
| 6 | None needed. To put an app back on its own key, run the `make fw-processor-own-key ... OBJECT_VERSION=<path-ver>` line its step-6 run printed. |
| 7 | `retire_model.py --undo <P6 before-image> --stage <stage> --region <region> --apply`, before any code rollback. |
