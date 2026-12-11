# CMS Deployment Guide

This guide covers deployment procedures for the Connected Mobility System (CMS).

> ## ⚠️ Read this before trusting any `prod` / `us-east-1` instruction in this document
>
> **CMS has been a single environment since 2026-09-04.** The `cms-prod-*`
> deployment in `us-east-1` was torn down per spec
> `.kiro/specs/2026-09-04-cms-prod-teardown/` (portfolio initiative
> `2026-09-02-env-collapse`, step 3g), along with `cms-prod` resources in
> `us-east-2`, `us-west-1` and `us-west-2`. The live environment is **`staging` in
> `us-west-2`**, which serves the staging domain configured via `UI_CUSTOM_DOMAIN`
> in `deployment/config/staging.env`, via a CloudFront distribution (id
> `E<distribution-id>`, resolved from the `cms-staging-ui` stack outputs).
>
> **Consequence for the rest of this guide:** every reference to a *prod
> environment*, a `cms-prod-*` stack, a `cms-prod-*` table/bucket/pool, or
> "`us-east-1` prod" is **historical**. Those resources do not exist. Individual
> sections carry their own ARCHIVED banners where the procedure is substantial, but
> this notice scopes the whole document — rather than annotating every one of the
> ~11 remaining inline mentions, which would leave the next reader trusting whichever
> one was missed.
>
> **What is still correct and is NOT about prod:** CloudFront ACM certificates must
> live in `us-east-1` (a CloudFront requirement, not an environment); ADP's staging
> Knowledge Base genuinely is in `us-east-1`; and the README cost table uses
> `us-east-1` as a pricing baseline. Do not "fix" those.
>
> To re-create a prod environment, the `DEPLOYMENT_STAGE=prod` parameter and its
> Makefile targets still exist and the archived procedures below are the reference —
> but nothing prod-targeted in this guide currently points at live infrastructure.
> <!-- verify: aws cloudformation list-stacks --query 'StackSummaries[?starts_with(StackName,`cms-prod-`) && StackStatus!=`DELETE_COMPLETE`].StackName' --region us-east-1 --output text -->

## Local pre-commit guard (run this once per clone)

```bash
make install-hooks     # from the repo root, not deployment/
make verify-hooks      # confirms all four moving parts
```

This points **this repository's** `core.hooksPath` at `.githooks/`, which scans the
files you have staged for publish-scanner findings before the commit lands. It is
repo-local; no other repository is affected.

**Read this before assuming you can skip it.** `core.hooksPath` is set globally to
Amazon's git-defender hooks directory, so anything in `.git/hooks/` never executes.
Taking over `core.hooksPath` therefore makes `.githooks/pre-commit` responsible for
invoking git-defender — which it does **first**, and it **fails closed** if the
git-defender binary is missing rather than skipping it. If you would rather not take
that on, `git config --unset core.hooksPath` restores the default and drops the
publish scan.

The scan is **staged-files-only** deliberately. The authoritative whole-tree gate is
`make verify-publish`, which takes ~87 seconds — too slow to run on every commit, and
a gate that slow gets disabled. The staged scan runs in ~1s and catches the failure
mode that actually bites: committing a new or modified file that **ships** and
contains a finding.

<!-- verify: grep -n 'install-hooks:' Makefile -->

It cannot catch a leak that only appears when a staged file interacts with an
unstaged one, and it does not re-scan files you did not touch. Those stay with:

| Gate | Scope | When |
|---|---|---|
| `.githooks/pre-commit` | staged files that ship | every commit, ~1s |
| `make verify-publish` | whole publishable tree | on demand, ~87s |
| CI `verify-publish-archive-clean` | whole publishable tree | every push |
| `scripts/publish-to-github.sh` | whole publishable tree | release |

If it blocks you, **fix the content**. Do not add a `scan_exclude` entry — a file
that is `scan_exclude`d but not `.publish-exclude`d ships *unexamined*, which is
strictly worse, and `~/.kiro/steering/public-mirror-publish.md` records four
exposures caused by exactly that. For a genuine false positive (a 12-digit run
inside a float, say) reword the content so the run does not appear.

## Environment Overview

The CMS uses a single-account, two-region deployment model:

| Environment | Region | Purpose |
|-------------|--------|---------|
| **Staging** | `us-west-2` | Validate changes end-to-end before prod |
| **Prod** | `us-west-2` | Customer-facing. **Same region and same infrastructure as staging** since the 2026-09-02 environment collapse — see below. |

> **CMS is a single environment as of 2026-09-04.** The former `cms-prod-*` deployment
> in `us-east-1` was torn down per spec
> `.kiro/specs/2026-09-04-cms-prod-teardown/` (portfolio initiative
> `2026-09-02-env-collapse`, step 3g). The staging domain configured via
> `UI_CUSTOM_DOMAIN` is served by a CloudFront distribution (id
> `E<distribution-id>`) off a `us-west-2` origin. The two rows above are
> retained because the `DEPLOYMENT_STAGE` parameter still exists in the Makefile, but
> **`DEPLOYMENT_STAGE=prod` no longer has a deployed target** — do not expect
> `make prod-deploy` to reach a live environment without first re-creating it.
> `cms-prod` resources were also removed from `us-east-2`, `us-west-1` and
> `us-west-2` during the same teardown.
> <!-- verify: aws cloudformation list-stacks --query 'StackSummaries[?starts_with(StackName,`cms-prod-`) && StackStatus!=`DELETE_COMPLETE`].StackName' --region us-east-1 -->

Note that many `us-east-1` references elsewhere in this document remain correct and
are **not** about the prod environment: CloudFront ACM certificates must live in
`us-east-1` (a CloudFront requirement), ADP's staging Knowledge Base is in
`us-east-1`, and the cost table uses `us-east-1` as a pricing baseline.

Both environments run in a single AWS account (set in deployment/config/staging.env and prod.env) with isolation enforced via region separation, stack name prefixes, and per-region IAM roles.

## Security context flags

The CMS template ships with two CDK context flags that gate optional
demo-permissive behavior. Both default to `false` per the AWS
Solutions Library reference-architecture security threat model.

| Flag | Default | What it controls |
|---|---|---|
| `cms.allow_self_signup` | `false` | Cognito User Pool `self_sign_up_enabled`. When `true`, anyone with an email can self-register and obtain a JWT for `/api/v1/*` fleet-management routes. **NOT recommended for production.** |
| `cms.allow_unauth_map_auth` | `false` | Identity Pool `allow_unauthenticated_identities`. When `true`, the `CognitoUnauthenticatedRole` is created with Location Services permissions, enabling anonymous map UI. The role is appropriately scoped to map tiles only — but the issuance itself is a defect for production deployments. **Opt in only for demos that need anonymous map preview.** |
| `cms.allow_unauth_websocket` | `false` | WebSocket API `$connect` authorization. When `false` (default), `$connect` requires a Cognito JWT (`?token=<jwt>` on the upgrade URL), validated by a Lambda REQUEST authorizer against the User Pool JWKS; anonymous upgrades get **HTTP 401**. When `true`, all WebSocket routes are anonymous (`NONE`). **Opt in only for demos that need anonymous WebSocket.** |

### Opting in

Demo deployments override at synth/deploy time:

```bash
cdk synth --context cms.allow_self_signup=true --context cms.allow_unauth_map_auth=true
```

Or persist in your local `cdk.context.json` (gitignored). Do NOT modify
`cdk.json` to flip the defaults — that file is checked-in and represents
the published reference behavior.

### Verifying enforcement

Post-deploy, run:

```bash
cd deployment
bash scripts/test_unauth_probes.sh   # all unauth probes → 401/403
python3 scripts/test_self_signup_blocked.py   # SignUp → NotAuthorizedException
python3 scripts/test_guest_creds_blocked.py   # GetId → error
bash scripts/test_websocket_probes.sh   # WS $connect → 401 unauth / 401 bad-token / 101 valid
```

> The WebSocket valid-token (101) check needs a Cognito id-token. Provide
> `CMS_TEST_JWT=<id-token>`, or `CMS_TEST_USER` + `CMS_TEST_PASSWORD` (the script
> acquires one via `USER_PASSWORD_AUTH`). Without a credential, probes 1–2 (the
> 401 negative checks) still run and the 101 check is skipped.

### Realtime UI (WebSocket telemetry)

The CMS UI consumes live fleet telemetry over the secured WebSocket API. The
endpoint is published to the frontend as `runtimeConfig.wsEndpoint` (from the
`WebSocketEndpoint` CFN output). The Fleet Vehicle Map (`FleetVehicleMapView`)
connects WS-primary with REST polling as fallback — if the WebSocket can't
connect, the map still loads via REST.

- **Per-fleet users** connect with `?token=<jwt>&fleetId=<fleet>`; the `$connect`
  Lambda authorizer verifies the JWT and the handler enforces fleet membership.
- **`platform-admin` users** connect **all-fleet** (no `fleetId`); the connection is
  stored under `'*'` and the `ws-fanout` consumer delivers every fleet's telemetry
  to it. Admin status is taken from the authorizer-verified `cognito:groups` — never
  client-asserted.
- Live telemetry requires the `ws-fanout` service running (`make deploy-ws-fanout`)
  and a producer publishing to `cms-fleet-<id>-telemetry` (e.g. the simulator).

### External UI Callback Registry

The CMS Cognito User Pool Client maintains a centralized registry of callback and logout URLs for external frontends (DMS, Connected Services, etc.). This registry lives in `deployment/stacks/ui_stack.py` as the `EXTERNAL_UI_CALLBACK_CONTEXT_KEYS` list, where each entry corresponds to a context-key name (e.g., `"dmsUiCallbackOrigin"`) that can be provided at deployment time. When a frontend's callback URL is set via context, it is automatically appended to the User Pool Client's callback/logout URLs in a loop, enforcing `https://` validation per the constant's docstring. To onboard a new frontend, add one string to the registry list — no copy-paste if-block necessary.

### Connected Services portal (`ConnectedServicesUiStack`)

The Connected Services portal is a standalone CloudFront + S3 site whose custom
domain is configured via `CS_UI_DOMAIN_NAME` in `config/<stage>.env` (an internal
Amazon-network URL on staging — the concrete value lives in `config/`, not repeated
here per `~/.kiro/steering/public-mirror-publish.md`). It reuses the CMS Cognito
user pool via the External UI Callback Registry above, and attaches the same
CloudFront WebACL as `cms-<stage>-ui`.

#### Prerequisites (in this order)

1. **CMS phase1 has run at least once for the stage** — supplies the WAF ARN in SSM
   (`/cms/<stage>/ui-waf/web-acl-arn`) and `WAF_WEB_ACL_ARN` in `config/<stage>.env`.
   The CS stack reuses the same `wafWebAclArn` context key that `ui_stack.py:1787-1790`
   consumes; there is deliberately no CS-specific WAF key.
2. **The callback origin is registered on the shared pool client.** Add the entry
   `"connectedServicesUiCallbackOrigin"` to `EXTERNAL_UI_CALLBACK_CONTEXT_KEYS` in
   `deployment/stacks/ui_stack.py`, and set the value in `deployment/Makefile`'s
   `GUARD_CTX_FLAGS` for the CMS UI deploy targets. The CS deploy does **not**
   register its own callback — the pool client is owned by `cms-<stage>-ui`.
3. **CS Cognito + domain values in `config/<stage>.env`**: `COGNITO_USER_POOL_ID`,
   `COGNITO_CLIENT_ID`, `COGNITO_REGION`, `COGNITO_DOMAIN`, and the CS custom-domain
   variables. The stack passes all of these plus `wafWebAclArn` as context to synth.

#### Deploy

```bash
cd deployment
make deploy-connected-services DEPLOYMENT_STAGE=staging
```

This target **rebuilds the frontend bundle first** (`npm run build`). That is not
optional convenience: the stack ships `Source.asset(".../connected_services_ui/dist")`
and `dist/` is gitignored, so without the build step the deploy publishes whatever
bundle happens to be on your disk, corresponding to no particular commit. That is not
hypothetical — see `issues/2026-09-13-cs-ui-deploy-ships-stale-dist-no-build-step/`.

**Verifying a CS UI deploy actually took.** HTTP 200 on the portal measures CloudFront,
not the application — on a SPA every route returns the same `index.html` whether or not
the app can initialise. Compare the bundle hash instead, and remember screen components
are **code-split**, so a feature string lives in its own chunk rather than `index-*.js`:

```bash
# Hostnames come from config/<stage>.env ($CONNECTED_SERVICES_UI_CUSTOM_DOMAIN,
# $UI_CUSTOM_DOMAIN) -- this file SHIPS to the public mirror, so do not hardcode
# internal portal hostnames here. The pre-commit scanner blocks it, and naming the
# forbidden domain even in a warning comment trips the same check.
# 1. served index.html must reference the SAME hash the local build produced
grep -oE '/assets/index-[A-Za-z0-9_-]+\.js' modules/connected_services_ui/dist/index.html
curl -s "https://$CONNECTED_SERVICES_UI_CUSTOM_DOMAIN/" | grep -oE '/assets/index-[A-Za-z0-9_-]+\.js'

# 2. then assert a string from YOUR change in the relevant chunk
ls modules/connected_services_ui/dist/assets/ | grep -i <ScreenName>
curl -s "https://$CONNECTED_SERVICES_UI_CUSTOM_DOMAIN/assets/<ScreenName>-<hash>.js" | grep -c '<your string>'
```

<!-- verify: grep -n 'deploy-connected-services:' deployment/Makefile -->

### Subscription plane (`cms-{stage}-subscriptions`)

Carries the subscription tables plus the `/simulate/vehicles` and `/simulate/start`
Lambdas. Opt-in at synth via `DEPLOY_SUBSCRIPTIONS=true`, which the target sets.

```bash
cd deployment
make diff-subscriptions   DEPLOYMENT_STAGE=staging   # dry-run first
make deploy-subscriptions DEPLOYMENT_STAGE=staging
```

Added 2026-09-20. Before that this stack had **no** Makefile target despite being
deployed, so every deploy was a bespoke `cdk deploy` incantation — the hand-waved path
that `~/.kiro/steering/deploy-validation.md` § *Deploy Discovery* exists to prevent.

Two flags in the recipe are load-bearing. Do not remove either:

- **`--exclusively`** — without it CDK also deploys dependency stacks, and those *do*
  read context keys this target does not thread. That is the mechanism behind the
  2026-08-11 outage and its 2026-09-15 staging repeat: a narrow deploy silently
  reaching `cms-{stage}-ui` without its Federate/WAF/custom-domain context and dropping
  the pool-level IdP. It does **not** break cross-stack references — CFN exports resolve
  from the already-deployed stack's live outputs.
- **`. scripts/load-federate-creds.sh`** — `cdk deploy X` still *synthesises the whole
  app*, so `ui_stack`'s `_require_client_idp_config` guard runs even though only the
  subscription plane is being deployed. Without the creds it fails closed and the target
  cannot run at all. The helper is a no-op when `FEDERATE_OIDC_SECRET_ID` is unset, so
  cognito-only stages are unaffected.

> Do **not** resolve that guard failure with `CLIENT_EXTRA_IDPS=cognito-only`. Staging
> genuinely has Federate; asserting otherwise is precisely how the IdP gets deleted.

`subscriptions_stack.py` itself reads **no** `try_get_context` keys. `app.py` passes it one
context-derived value: the API's only CORS origin, `connectedServicesUiCallbackOrigin` from `GUARD_CTX_FLAGS`, or
else `CONNECTED_SERVICES_UI_CALLBACK_ORIGIN` from `config/<stage>.env` (both deploy paths source it).
- The API answers only that origin: the preflight, the 4XX/5XX gateway responses and every route
  Lambda (`CORS_ALLOWED_ORIGIN`) name it.
- With no origin configured, the API sends no CORS headers and the portal can't read it (synth warns).
  An invalid one (`http://`, a path, a trailing slash) fails synth with `ValueError`. `config/prod.env` has none today.
- `GET /admin/consent/coverage` and `GET /admin/products/{productId}/coverage` are throttled at
  2 requests/s, burst 5, shared by every caller.
- A local portal build that calls the real API must be served at the portal's own origin (request
  interception on `<CONNECTED_SERVICES_UI_CALLBACK_ORIGIN>/**`), not at `localhost`.

<!-- verify: grep -n 'cors_allowed_origin=' deployment/app.py; grep -n 'throttling_rate_limit\|throttling_burst_limit' deployment/stacks/subscriptions_stack.py; grep -n CONNECTED_SERVICES_UI_CALLBACK_ORIGIN deployment/config/*.env -->

<!-- verify: grep -n 'deploy-subscriptions:\|diff-subscriptions:' deployment/Makefile -->

#### Data sharing tables: backups, first-time migration and seeds, live check

The stack also holds the data-sharing tables (spec `2026-11-09-cs-data-products`):
`cms-{stage}-storage-data-grants-{region}-{account}`, `-consent-`, `-delivery-stats-` and
`-subscriber-profiles-`, all `RETAIN` with point-in-time recovery. The routes, the
entitlement rule and the pull response are in `services/connectors/subscriptions/README.md`.

Before a deploy that changes the subscription Lambdas, take on-demand backups of the tables
that hold their state (delivery stats are daily counters with a 35-day TTL and are left out),
and keep the backup ARNs in the deploy record:

```bash
ACCOUNT=$(aws sts get-caller-identity --query Account --output text)
for t in subscriptions data-grants consent subscriber-profiles vehicle-availability; do
  aws dynamodb create-backup --region us-west-2 \
    --table-name "cms-staging-storage-$t-us-west-2-$ACCOUNT" \
    --backup-name "cms-staging-$t-pre-deploy-$(date -u +%Y%m%dT%H%M%SZ)" \
    --query BackupDetails.BackupArn --output text
done
```

On a stage where the tables are new, three scripts fill them after the first deploy. Each
takes `--stage` and `--region`, is a dry run until `--apply`, and writes only through the
service's own code. Run the dry run first and read its counts.

```bash
# from the repo root, with the deployment venv
python deployment/scripts/seed_data_sharing_subscribers.py --stage staging              # dry run
python deployment/scripts/seed_data_sharing_subscribers.py --stage staging --apply
python deployment/scripts/migrate_availability_to_grants.py --stage staging             # dry run
python deployment/scripts/migrate_availability_to_grants.py --stage staging --apply     # backs up the availability table first
python deployment/scripts/seed_data_sharing_demo.py --stage staging                     # dry run
python deployment/scripts/seed_data_sharing_demo.py --stage staging --apply
```

- `seed_data_sharing_subscribers.py`: subscriber profiles, the terms fields on existing
  subscription rows, and the partner archetypes with their subscriptions.
- `migrate_availability_to_grants.py`: one grant per (availability VIN, product). With
  `--apply` it first takes an on-demand backup of the availability table and writes a JSON
  export to `--backup-dir` (default `/tmp`); it never modifies the availability table.
  It exits 1 in either mode when it skips a VIN (one with no vehicle row); that is by design.
- `seed_data_sharing_demo.py`: owner registry, fleet authorizations, owner consent, fleet
  grants and DSR entries for the portal screens.

Then run the live check, which is skipped unless `LIVE_TESTS=1`. Its teardown removes what
it wrote and puts back what it took out; audit items stay (actor `livecheck:<run>`). During a
run it holds test subscriptions named `livecheck-<run>-*` (consumer `livecheck-<run>`, active,
up to three: two for `charging-sessions-v1` with three live-tier cars in scope and one for
`telemetry-hifi-v1`) and their stats rows, test consent rows under the subject
`owner#LIVECHECK-<run>`, an owner-registry entry (`vin#<VIN>` / `subject`) for the third car,
and, for each of the three cars, a `charging-sessions-v1` VIN grant row the run wrote (setup
removes each car's original row first; tests then write revoked or granted rows).

**If a run is interrupted before teardown, clean up by hand; a re-run doesn't repair it.** A
re-run skips cars that are in an active subscription's scope and refuses a car that already
has a registry entry. Find the run id from the subscriptions table (`consumer_id` `livecheck-<run>`);
the audit items show its grant, revoke, registry and consent writes. Delete every
`livecheck-<run>-*` subscription and its stats rows, the registry entry and the test subject's
consent rows. For each of the three cars, delete its `charging-sessions-v1` VIN grant row
whatever its state (any such row was written by the run), then run
`migrate_availability_to_grants.py --apply`, which re-creates the missing rows. A re-run that
stops at the registry check has already written its own two subscriptions; delete those too. Set `CS_LIVE_PLAN_DATE` to the live tier's plan
day when it lags the UTC date (evenings).

```bash
cd services/connectors/subscriptions
LIVE_TESTS=1 CS_LIVE_STAGE=staging AWS_DEFAULT_REGION=us-west-2 [CS_LIVE_PLAN_DATE=YYYY-MM-DD] \
  python -m pytest tests/test_data_sharing_live.py -v
```

<!-- verify: grep -n "add_argument" deployment/scripts/migrate_availability_to_grants.py deployment/scripts/seed_data_sharing_subscribers.py deployment/scripts/seed_data_sharing_demo.py -->
<!-- verify: grep -n "CS_LIVE_STAGE\|CS_LIVE_PLAN_DATE\|LIVE_TESTS" services/connectors/subscriptions/tests/test_data_sharing_live.py -->

The CS portal screens that read these tables (Data Products detail, Grants, Consent &
Privacy) ship with the Connected Services portal deploy above, not with this stack.

#### Simulation is Meridian-only

`GET /simulate/vehicles` returns only `producer == meridian` vehicles, and
`POST /simulate/start` independently refuses any other producer with
`reason: not_simulatable_producer:<producer>`. Both halves exist because the picker and
the start path do not share a code path; filtering only the list would leave the start
route accepting a hand-built body.

CS is Meridian's own portal and there is no oem1 or tesla simulation path — simulating a
`cloud-telemetry` vehicle publishes over MQTT basic-ingest to the CS product rule and
does **not** drive that vehicle's real ingest route. Restoring a wider picker requires
writing a real per-producer simulation path first, not deleting the filter. This
reverses spec decision T6.1; see
`.kiro/specs/2026-09-19-cs-trip-simulator-parity/decisions.md`.

<!-- verify: grep -n '_SIMULATABLE_PRODUCER' services/connectors/subscriptions/simulate_vehicle/handler.py -->

The stack reads `wafWebAclArn` context; when unset it synths cleanly and warns rather
than attaches. `stacks/tests/test_connected_services_waf.py` pins both the attach case
and the absent case. See `stacks/connected_services_ui_stack.py:241-243`.

#### Enabled state is IaC-declared, not implicit

`ConnectedServicesUiStack` defaults the CloudFront distribution's `Enabled` property to
**`false`** (`stacks/connected_services_ui_stack.py:273-274`). Only the exact string
`"true"` on `CONNECTED_SERVICES_UI_ENABLED` enables it; anything else fails closed.
`test_anything_other_than_true_fails_closed` (8-way parametrize) pins this.

This is deliberate. Talos filed a Critical against the pre-auth build (finding
`2026-09-04-connected-services-no-cloudfront-gate`) and the distribution was disabled
out-of-band as the mitigation. IaC-declared `Enabled=false` converts that mitigation
from drift-vs-template into declared state, so a routine `cdk deploy` after remediation
does not silently reopen the finding. A re-enable is a separate, explicitly authorized
step per § D7 of the auth-integration spec.

#### Smoke test post-deploy

```bash
aws cloudfront get-distribution-config --id <cs-distribution-id> \
  --query 'DistributionConfig.[Enabled,WebACLId]'
# expected: [true, "<cms-<stage>-ui-waf ARN>"]

aws cognito-idp describe-user-pool-client \
  --user-pool-id <pool-id> --client-id <client-id> \
  --query 'UserPoolClient.CallbackURLs'
# expected: contains "https://<cs-portal-domain>/auth/callback"

curl -sS -o /dev/null -w '%{http_code} %{redirect_url}\n' \
  "https://${CS_UI_DOMAIN_NAME}/"
# expected: HTTP 200 (SPA shell). The Federate redirect is client-side JS —
# HTTP 200 measures CloudFront, not the application; use the UAT checklist for
# application-layer observations.
```

The UAT checklist at
`.kiro/specs/2026-09-05-cms-connected-services-auth-integration/uat-checklist.md`
covers the application-layer observations no automated test can reach.

## Phase 3: OEM1 Fleet Lifecycle Management

Phase 3 introduces admin-driven fleet lifecycle operations (bulk enroll, bulk unenroll, status sync, quota management) on top of the Phase 1 connector and Phase 2 single-vehicle admin tooling. This section documents the operational runbook for deploying, configuring, and troubleshooting Phase 3 fleet lifecycle resources.

### Configuration

#### `cdk.json` context additions

After Phase 3 deployment, verify the following context keys are present in `deployment/cdk.json`:

```json
{
  "context": {
    "oem1ProductCatalog": ["SKU-X", "SKU-Y"],
    "oem1StatusSyncCadenceMinutes": 15,
    "oem1EnrollmentPollerCadenceMinutes": 1,
    "oem1BulkEnrollMaxVins": 500
  }
}
```

- **`oem1ProductCatalog`**: list of valid subscription SKUs for fleet enrollment (e.g., `["Apex", "Optimize"]`). Consumed by the UI fleet creation form (M2 in PRD). Update this list when new SKUs become available from OEM1 without requiring a code re-deploy.
- **`oem1StatusSyncCadenceMinutes`**: interval (minutes) at which the `admin_status_sync` Lambda polls OEM1 for vehicle status updates. Default: 15 min. Decrease to increase sync frequency (at higher OEM1 API quota cost); increase to reduce cost but tolerate staler status.
- **`oem1EnrollmentPollerCadenceMinutes`**: interval (minutes) for the `admin_enrollment_poller` to poll OEM1 for enrollment request status. Default: 1 min. Per spec § 4.2, the poller backs off exponentially when no change is detected, so the 1-min cadence is the fastest initial poll, not a constant rate.
- **`oem1BulkEnrollMaxVins`**: maximum VIN count per bulk-enroll request. Default: 500. Constrained by OEM1's `/enrollment/v2/enroll` API limit; do not exceed 500 without OEM1 verification.

**Tuning guidance**: The default 15-min sync cadence is suitable for large fleets (1000+ vehicles). For smaller fleets (<100 vehicles) where near-real-time status is critical, reduce `oem1StatusSyncCadenceMinutes` to 5. For cost-sensitive deployments, increase to 30–60 min (users initiate manual refresh via the UI's "Refresh now" button for urgent status checks).

#### Role grants (v1)

Phase 3 introduces six new admin routes:

| Route | Handler | Auth | Scope |
|-------|---------|------|-------|
| `POST /admin/oem1/bulk-enroll` | `admin_bulk_enroll` | Cognito `platform-admin` group | Enroll one to N vehicles across OEM1 |
| `POST /admin/oem1/bulk-unenroll` | `admin_bulk_unenroll` | Cognito `platform-admin` group | Unenroll one to N vehicles from OEM1 |
| `POST /admin/oem1/refresh-status` | `admin_refresh_vehicle_status` | Cognito `platform-admin` group | Refresh OEM1 enrollment/readiness status for one or more vehicles |
| `GET /admin/oem1/enroll-quota` | `admin_enroll_quota` | Cognito `platform-admin` group | Query remaining hourly enrollment quota |
| `POST /admin/oem1/preflight` | `admin_preflight` | Cognito `platform-admin` group | Check vehicle capability for OEM1 enrollment |
| `GET /admin/oem1/list-enrolled` | `admin_list_enrolled` (if T5.7 deployed) | Cognito `platform-admin` group | List vehicles currently enrolled in OEM1 |

**Authorization model**: `/admin/oem1/*` routes accept two Cognito groups: `platform-admin` (cross-fleet authority, same as v1 baseline) and `fleet-operator` (per-fleet authority via `custom:fleetIds` claim). Pre-enrollment routes (preflight, bulk-enroll, enroll-quota) require `target_fleet_id` in request body OR re-use the existing `fleet_id` field as the auth signal (admin_bulk_enroll collapses both per security-review cycle 2 to eliminate divergence bypass class); post-enrollment routes (bulk-unenroll, refresh-status, list-enrolled) derive fleet via the `vehicleId-index` GSI on the fleet-enrollment table. See `.kiro/specs/2026-06-09-cms-fleet-manager-cognito-role/spec.md` § 1 for the per-route gate matrix.

To add a user to the `platform-admin` group:

```bash
USER_POOL_ID=$(aws cloudformation describe-stacks \
  --stack-name cms-staging-ui \
  --region us-west-2 \
  --query 'Stacks[0].Outputs[?OutputKey==`UserPoolId`].OutputValue' --output text)

aws cognito-idp admin-add-user-to-group \
  --user-pool-id "$USER_POOL_ID" \
  --username <user-email> \
  --group-name platform-admin \
  --region us-west-2
```

### OEM1 API quota and rate limits

OEM1 enforces a **4 requests per hour** per-customer quota on the `/enrollment/v2/enroll` endpoint (as stated in the spec § 1.1 M3). This is a hard ceiling: requests beyond 4 per hour receive HTTP 429 with a `Retry-After` header.

**Operator awareness**: When bulk-enrolling large fleets (e.g., 2000 vehicles across two requests of 1000 each), the second request may receive a 429 if submitted within the same hour. The CMS passthrough returns HTTP 429 to the UI; the user must wait (typically 1 hour from the first request) before re-submitting. Plan enrollment operations to avoid hour-boundary surprises by initiating them at least 1 hour apart.

The quota counter is exposed via the `GET /admin/oem1/enroll-quota` endpoint. The UI's enroll wizard polls this endpoint every 30 seconds and disables the Submit button when `remaining == 0`.

**Quota reset timing**: OEM1 resets the quota at the top of each hour (UTC). The API response includes `next_quota_reset_at` (ISO-8601 timestamp).

### CloudWatch Logs and Audit Trail

Phase 3 emits structured CloudWatch logs in place of a dedicated audit log table (that is deferred to a future cross-cutting audit initiative). Every write-path Lambda emits an INFO-level log line via `aws_lambda_powertools` Logger with the following fields:

```
@timestamp: ISO-8601 time
actor: Cognito user ID (subject claim)
fleet_id: Fleet ID from request
action: ENROLL | UN_ENROLL | REFRESH | (etc.)
vin_count: Number of VINs in request
oem1_request_id: OEM1's request ID (if applicable)
pre_flight_failure_count: Number of pre-flight rejections (enroll only)
accepted_count: Number of VINs accepted by OEM1 (enroll/unenroll only)
client_request_id: Client-supplied idempotency UUID (if present)
idempotency_replay: Boolean, true if this was a cached-response replay
```

**Example CloudWatch Log Insights queries**:

```
# All enroll attempts (successful + failed)
fields @timestamp, actor, fleet_id, action, vin_count, oem1_request_id
| filter action = 'ENROLL'
| stats count() as total_enrolls by actor

# Failed preflight checks (vehicles not capable of OEM1)
fields @timestamp, fleet_id, vin_count, pre_flight_failure_count
| filter action = 'ENROLL' and pre_flight_failure_count > 0
| stats avg(pre_flight_failure_count) as avg_failures by fleet_id

# Unenroll hard-delete operations
fields @timestamp, actor, fleet_id, vin_count, action
| filter action = 'UN_ENROLL' and hard_delete = true

# Idempotency replay detection (duplicate client requests)
fields @timestamp, client_request_id, idempotency_replay
| filter idempotency_replay = true
| stats count() as replayed_requests
```

Run these queries against the log groups:
- `/aws/lambda/cms-{stage}-oem1-admin-bulk-enroll*`
- `/aws/lambda/cms-{stage}-oem1-admin-bulk-unenroll*`
- `/aws/lambda/cms-{stage}-oem1-admin-refresh-status*`
- `/aws/lambda/cms-{stage}-oem1-admin-status-sync*`

These logs serve as the operational audit trail for all OEM1 fleet lifecycle actions in v1.

### Pre-deploy prerequisite checks

Before deploying Phase 3 (connector stack with the 6 new Lambda functions), run the standard preflight checks:

```bash
bash deployment/scripts/preflight-staging.sh
```

Additionally, verify the new DynamoDB tables will be created with correct region-suffixed names:

```bash
cd deployment && source .venv/bin/activate
DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 \
  python3 -c "
import json
from stacks.connector_stack import CmsConnectorStack
from aws_cdk import Stack, App

app = App()
# Load context (including oem1* keys)
ctx = json.load(open('cdk.json'))['context']
stack = CmsConnectorStack(app, 'cms-staging-connector', env={...}, context=ctx)
print('✓ Stack synth OK — tables will be created')
"
```

Confirm the new enrollment-requests table will be created:

```bash
cd deployment && cdk synth CmsConnectorStack 2>&1 | grep -E 'oem1-enrollment-requests|GlobalSecondaryIndex'
# expected: table definition with 4 GSIs (submitted_by/submitted_at, customer_id/submitted_at, fleet_id/submitted_at, client_request_id HASH-only sparse)
```

### Smoke test post-deploy

After `cdk deploy CmsConnectorStack` completes successfully, verify the new Lambda functions are accessible and quota-tracking works:

```bash
# Invoke admin_enroll_quota Lambda with a test customer_id
aws lambda invoke \
  --function-name cms-staging-oem1-admin-enroll-quota \
  --region us-west-2 \
  --payload '{"stage":"staging"}' \
  /tmp/quota-resp.json && cat /tmp/quota-resp.json

# expected: HTTP 200 response with JSON body:
# {
#   "remaining": 4,
#   "submissions_in_last_hour": 0,
#   "next_quota_reset_at": "2026-06-07T20:00:00Z"
# }
```

If the response is HTTP 403 or 500, check:
1. Cognito User Pool ID is correctly set via `CMS_USER_POOL_ID` env var on the Lambda
2. The Lambda's IAM role has `dynamodb:Query` permission on the new `cms-{stage}-storage-oem1-enrollment-requests-{region}-{account}` table + the `(customer_id, submitted_at)` GSI

### UI stack deployment order

Phase 3 requires the UI stack to deploy **before** the connector stack re-deployment (with `CMS_USER_POOL_ID` environment variable set). If you are deploying Phase 3 for the first time:

1. **Deploy UI stack first** (if not already deployed):
   ```bash
   cd deployment && cdk deploy CmsUiStack --require-approval never
   ```

2. **Capture the Cognito User Pool ID**:
   ```bash
   USER_POOL_ID=$(aws cloudformation describe-stacks \
     --stack-name cms-staging-ui \
     --region us-west-2 \
     --query 'Stacks[0].Outputs[?OutputKey==`UserPoolId`].OutputValue' --output text)
   echo "User Pool ID: $USER_POOL_ID"
   ```

3. **Deploy the connector stack with `CMS_USER_POOL_ID` set**:
   ```bash
   cd deployment && \
     CMS_USER_POOL_ID="$USER_POOL_ID" \
     cdk deploy CmsConnectorStack --require-approval never
   ```

Failure to set `CMS_USER_POOL_ID` before deploying the connector stack will cause the new admin routes to fail with HTTP 500 `UnsetVariableException` at runtime.

---

## Last Known State (LKS) deployment

Last Known State (state templates; spec `2026-12-01-fwe-last-known-state`) is opt-in per stage. What it does for a
FleetWise consumer: `docs/migrating-from-fleetwise.md` § Last Known State. The full step-by-step plan with checks and
rollback, as run on staging on 2026-12-04, is `.kiro/specs/2026-12-01-fwe-last-known-state/deploy-plan.md`.

### What turns it on
| Setting | Where | Effect |
|---|---|---|
| `DEPLOY_LKS=true` | the shell environment at synth (`deployment/app.py`) | adds the `cms-{stage}-lks` stack to the app: the `cms-{stage}-state-templates` and `cms-{stage}-lks-vehicle-state` tables (RETAIN), the ingest Lambda, its IoT rule, DLQ and alarms. Without it the stack isn't synthesized; nothing is removed. |
| `LKS_SYNC_ENABLED=true` | `deployment/config/{stage}.env` | the fleetwise stack sets the Flink property `lks.sync.enabled` to `"true"`, so `CampaignSyncProcessor` sends templates to cars. Applies only when that file's `AWS_REGION` line (plain `AWS_REGION=<region>`, no shell expansion) names the region being deployed; otherwise the property is `"false"` and synth warns `cms:LksSyncNotApplied`. Absent means `"false"`; any value other than `true`/`false` fails synth. |
| `deployment/config/lks.json` | tracked file | settings (`republishTopicPrefix`, `valueRetentionDays`, `watchMaxSeconds`, limits) and the two built-in templates. |

<!-- verify: grep -n "DEPLOY_LKS" deployment/app.py; grep -n "def lks_sync_enabled_property" -A12 deployment/stacks/fwe_telemetry_stack.py; grep -n "^LKS_SYNC_ENABLED\|^AWS_REGION" deployment/config/staging.env -->

Staging stores `LKS_SYNC_ENABLED=true` (since 2026-12-04). Turning sync off means changing that line too: a
property flipped only on the running app is turned back on by the next fleetwise deploy.

### Order (each step is its own deploy; diff each stack with `--method=template --no-change-set` first)
1. `cms-{stage}-lks`: `DEPLOY_LKS=true cdk deploy cms-{stage}-lks --exclusively` with the same context flags and
   preamble as every narrow CMS deploy (source `config/{stage}.env`, `. scripts/load-federate-creds.sh`, the venv).
2. Seed the built-ins: `python3 deployment/scripts/seed_lks_builtin_templates.py --stage {stage} --region {region}`
   (dry run; prints what it would write), then the same with `--apply`.
3. `cms-{stage}-data-processing` (template and assignment routes), then `cms-{stage}-commands` (state-template commands).
4. `cms-{stage}-fleetwise` with the flag still off, then the Flink JAR that carries the LKS classes; then the flag on
   (`LKS_SYNC_ENABLED=true` in the stage file and a fleetwise deploy, or the property on the running app plus the line).
5. `cms-{stage}-ui` (main_api's `GET /api/v1/vehicles/{vehicleId}/last-known-state` and its read grant), then
   `make ui-quick-deploy DEPLOYMENT_STAGE={stage}` for the Last known state section.

<!-- verify: grep -n "add_argument" deployment/scripts/seed_lks_builtin_templates.py; grep -n "^ui-quick-deploy:" deployment/Makefile -->

### Checks after the flag is on
- Every running FWE car holds both built-ins (`TEMPLATE#vehicle-status` and `TEMPLATE#vehicle-location` rows
  `HEALTHY` in `cms-{stage}-lks-vehicle-state`) within about 2 minutes of the Flink app returning to `RUNNING` after
  the flag change (the update restarts the app; on staging on 2026-12-04 the restart took about 3.5 minutes).
- No ERROR lines in the `cms-{stage}-lks-ingest` log; the `cms-{stage}-lks-ingest-dlq` queue is empty.
- `LksUnexpectedData` (namespace `CMS/LastKnownState`) stays 0: a non-zero count means a car sent data outside an
  open Get once or Watch.
- The live check, `.kiro/specs/2026-12-01-fwe-last-known-state/live-check/live_check.py --vehicle <VIN>` (dry run;
  add `--execute --steps all` to act), starts an agent for one car, runs spec § F steps 1-9 and cleans up.

<!-- verify: grep -n "LksUnexpectedData" services/lks_ingest/handler.py | head -3; grep -n "lks-ingest-dlq" deployment/stacks/lks_stack.py -->

### Rollback
In reverse order: the ui stack built from the commit the stage ran before LKS (for staging, `8f26ef0f0`, the tree the
step 7 rollback was rehearsed on; later `main` commits carry 2a's undeployed UI and data-processing code), then `lks.sync.enabled=false` (the fast stop for anything a
car does), the previous Flink JAR, then the commands, data-processing and lks stacks. No step deletes data; both
tables are RETAIN. Commands: `deploy-plan.md` § each step's rollback.

---

## Per-model decoder manifests (FWE parity 2c)

Deployed on staging 2026-12-06 (spec `.kiro/specs/2026-12-01-fwe-per-model-manifests/`, step-by-step plan and
evidence in its `deploy-plan.md` and `live-check/`). What it adds and how to operate it:

- **Stack `cms-{stage}-campaign-status`** with table `cms-{stage}-vehicle-campaign-status` (per-car sync status, GSI
  `campaignId-index`, TTL `ttl`, PITR). `make deploy-all` deploys it in `phase-foundation`, before
  `data-processing` (which reads it) and `phase-streaming`'s fleetwise stack (whose campaign sync writes it). On its
  own: `make deploy-campaign-status DEPLOYMENT_STAGE=<stage>` (one `cdk deploy … --exclusively`; it loads the stage
  env file and Federate creds because the whole app synths). Before 2026-12-06 no phase deployed it (issue
  `issues/2026-12-06-campaign-status-stack-not-in-deploy-all/`).
- **Flink properties** `MODEL_MANIFEST_TABLE` and `VEHICLE_CAMPAIGN_STATUS_TABLE` on the campaign-sync app come from
  the fleetwise stack. A fleetwise stack deploy drops the app's `ObjectVersion` pin (the template names the JAR key
  without a version), so after one, re-pin the app to the intended JAR version with `aws kinesisanalyticsv2
  update-application … ObjectVersionUpdate`.
- **Publishing a model's manifest:** `python3 deployment/scripts/fwe_manifest_move_guard.py --model <MODEL> --stage
  <stage> --region <region> --target-local --out-dir <dir>` (read-only; must print `guard PASS`), then `python3
  deployment/scripts/generate_decoder_manifest.py --stage <stage> --region <region> --manifest <base> --publish-pointer
  --out <file> --out-dir <dir>`. Cars of that model name the new build at their next check-in (about 90 s).
- **Rollback of one model:** `generate_decoder_manifest.py … --manifest <base> --unpublish --out-dir <dir>` (cars return
  to the baseline `cms-fleet-v3`), or `--rollback <syncId>` for an earlier build.
- **Known issues (2026-12-06):** `deployment/scripts/fwe_sync_preflight.py` crashes on `s3:HeadObject` once a pointer
  has an `s3Key` (issue `issues/2026-12-06-readonly-guard-refuses-head-object/`); use `generate_decoder_manifest.py
  --check-sync-id <syncId>` per build instead. A `cms-{stage}-simulation` stack deploy from a tree with 2c needs
  `SIM_IMAGE_MODE_CMS_SIM_SERVICE=asset SIM_IMAGE_ALLOW_STALE=1 SIM_IMAGE_MODE_CMS_FWE_AGENT=published` (plus the
  agent-input diff in the plan's step 8c) until `cms-sim-service` is republished.

## Decoder manifest API, PITR and operator role

Not deployed yet. It lands and deploys with the catalog positional-IDs fix after FWE parity closes, following
`issues/2026-12-08-decoder-manifest-writes-no-authz/deploy-plan.md`. Nothing below is live on a stage until
`cms-{stage}-data-processing` and `cms-{stage}-flink` are deployed from a tree that has it. Issues:
`issues/2026-12-08-decoder-manifest-*`, `issues/2026-12-08-generator-obd-custom-trust-row-id/`,
`issues/2026-12-08-signal-catalog-load-failure-no-alarm/`.

- **Writes are `platform-admin` only.** On the data-processing API, `POST`, `PUT`, `DELETE` (and any other method
  except `GET`) on `/decoder-manifests` return 403 `{"error": "Forbidden"}` unless the token's `cognito:groups`
  includes `platform-admin` and the token has a `sub`. The check runs before any table access. `GET` stays open to
  any signed-in user. `fleet-operator` and `connected-services` users can't write decoder manifests. The UI still
  shows "Create decoder manifest" to every user, so a non-admin gets "Forbidden" at the wizard's last step.
  <!-- verify: grep -n "_DECODER_MANIFEST_WRITE_GROUPS = " services/data_processing/lambda/data_processing_api.py -->
- **DBC upload is refused.** A body with a non-null `dbc` gets 400 ("DBC upload is not supported by this API: parse
  the DBC file and send signalDecoders ...") and nothing is written. Send `signalDecoders` instead; the Create decoder
  manifest wizard parses the DBC file in the browser and does this.
- **The route refuses rows the generator can't build.** `type` is `CAN_SIGNAL_DECODER` (the default when absent),
  `OBD_SIGNAL` or `CUSTOM_DECODING_SIGNAL`. Missing or wrongly typed payload fields get one 400 that lists every bad
  decoder (`invalidSignalDecoders`) before any write. `generate_decoder_manifest.py` builds the JSON-map payloads the
  route stores as well as the seed scripts' base64-zstd payloads.
- **PITR is on for `cms-{stage}-decoder-manifest`** (an in-place update on the data-processing deploy). Check:
  `aws dynamodb describe-continuous-backups --table-name cms-{stage}-decoder-manifest --region <region>` shows
  `PointInTimeRecoveryStatus: ENABLED`. `cms-{stage}-model-manifest` still has no PITR.
- **Alarm `cms-{stage}-flink-event-driven-telemetry-processor-signal-catalog-load-failed`** (flink stack). It fires
  when the event-driven processor logs `Failed to load signal catalog` at least once in 5 minutes, which covers any
  failed load. If no catalog has loaded, the processor decodes no telemetry and live state goes stale. A failed
  reload keeps the last good catalog and decoding continues, but the alarm still fires, as it does on the processor's
  drop-sample warning, which quotes the same phrase. The action is the `cms-{stage}-flink-alarms` topic, which gets an
  email subscriber only when `FLINK_ALARM_EMAIL` is set at synth (`deployment/config/staging.env` sets it). When it fires, read
  the app's log for the error and check that `cms-{stage}-signal-catalog` exists and the app's role can scan it.
- **Operator role `cms-{stage}-decoder-manifest-operator-<region>`** (flink stack, output
  `DecoderManifestOperatorRoleArn`, 1-hour sessions). Read from the code, its one inline policy covers every AWS call
  that `generate_decoder_manifest.py` and `fwe_manifest_move_guard.py` make, in every mode, and nothing else: the
  decoder-manifest table, a scan of the signal catalog, the Flink jar bucket's `fwe-manifests/*` and
  `fwe-config/DecoderManifest.bin`, `DescribeStacks` on the flink stack, and the move guard's reads (telemetry,
  vehicles, live-plan and model-manifest tables, and fwe-agent tasks on the simulation cluster). The call-by-mode
  table is `issues/2026-12-08-decoder-manifest-table-pitr-operator-role/operator-role-calls.md`. No one has run the
  scripts under it yet, so the first use is the read-only commands in step 3. Using the role is optional; admin
  credentials still work.
  <!-- verify: grep -n "DecoderManifestOperatorRole\|max_session_duration\|inline_policies" deployment/stacks/flink_stack.py -->
  1. Get the ARN:
     ```bash
     aws cloudformation describe-stacks --stack-name cms-<stage>-flink --region <region> \
       --query "Stacks[0].Outputs[?OutputKey=='DecoderManifestOperatorRoleArn'].OutputValue" --output text
     ```
  2. Add a profile to `~/.aws/config`. `source_profile` is any profile in the same account allowed to call
     `sts:AssumeRole`:
     ```ini
     [profile cms-<stage>-manifest-operator]
     role_arn = <the ARN from step 1>
     source_profile = <your usual profile>
     region = <region>
     ```
  3. Run the scripts under it. The generator takes `--profile`. The move guard has no `--profile` flag and reads
     `AWS_PROFILE`. Run the read-only modes first:
     ```bash
     python3 deployment/scripts/generate_decoder_manifest.py --profile cms-<stage>-manifest-operator \
       --stage <stage> --region <region> --dry-run --out /tmp/DecoderManifest.dryrun.bin
     python3 deployment/scripts/generate_decoder_manifest.py --profile cms-<stage>-manifest-operator \
       --stage <stage> --region <region> --check deployment/fwe-config/DecoderManifest.bin
     AWS_PROFILE=cms-<stage>-manifest-operator python3 deployment/scripts/fwe_manifest_move_guard.py \
       --model <MODEL> --stage <stage> --region <region> --target-local --out-dir <dir>
     ```
     Use the pointer modes (`--publish-pointer`, `--rollback`, `--unpublish`) under the role only when a publish is
     planned anyway, as in § Per-model decoder manifests above.
  4. The role trusts the account root, so any principal in the account whose own policy allows `sts:AssumeRole` on it
     can assume it. Narrowing the trust to the operators' SSO role is a follow-on.

## Fleet Intelligence prerequisites

Fleet Intelligence provides cost-per-mile (CPM) and lifecycle analysis by reading curated cost data from the Automotive Data Platform (ADP) via cross-account Athena queries. This section documents the prerequisites and environment variable configuration required for the `/api/v1/fleet-intelligence/*` routes to function.

See `services/fleet_intelligence/README.md` for architecture and design details.

### ADP Side: Lake Formation Grants

Before deploying CMS Fleet Intelligence, ADP must grant the Fleet Intelligence Lambda's role read access to the ADP lake. The grants live in ADP's `adp-{stage}-foundation-governance` stack, which reads the CMS account ID and the role ARN from environment variables. Deploy CMS first, since the role must exist, then run this from the ADP repo:

```bash
cd ~/automotive-data-platform-on-aws/platform-foundation
ACCT=$(aws sts get-caller-identity --query Account --output text)
# list-stack-resources pages through all resources; describe-stack-resources
# stops at 100, and cms-staging-ui has more than that.
ROLE_NAME=$(aws cloudformation list-stack-resources --stack-name cms-staging-ui --region us-west-2 --output json \
  | python3 -c 'import json,sys; r=[x["PhysicalResourceId"] for x in json.load(sys.stdin)["StackResourceSummaries"] if x["ResourceType"]=="AWS::IAM::Role" and x["LogicalResourceId"].startswith("FleetIntelligenceRole")]; assert len(r)==1, r; print(r[0])')
test -n "$ROLE_NAME" && echo "role: $ROLE_NAME" || echo "ERROR: FleetIntelligenceRole not found; stop here" >&2
# Braces matter: in zsh, $ACCT:role would apply the :r modifier.
export ADP_CMS_ACCOUNT_ID=${ACCT} ADP_CMS_CONSUMER_ROLE_ARN=arn:aws:iam::${ACCT}:role/${ROLE_NAME}
export AWS_REGION=us-east-1 AWS_DEFAULT_REGION=us-east-1 CDK_DEFAULT_REGION=us-east-1 CDK_DEFAULT_ACCOUNT=${ACCT}
.venv/bin/cdk diff adp-staging-foundation-governance -c stage=staging --exclusively
.venv/bin/cdk deploy adp-staging-foundation-governance -c stage=staging --exclusively --require-approval never
```

**Parameters**:
- **`ADP_CMS_ACCOUNT_ID`**: the CMS AWS account ID (12 digits). Deploying without it removes the CMS `:root` grants and, unless a CVX or DMS account ID is set, the lake bucket's Lake Formation registration.
- **`ADP_CMS_CONSUMER_ROLE_ARN`**: the Fleet Intelligence Lambda's execution role, `cms-{stage}-ui-FleetIntelligenceRole<suffix>`. The suffix is generated by CDK, so read it from the stack as above. Deploying without it deletes the role's grants. The stack rejects an ARN with an empty role name.

The same stack also carries the CVX and DMS shares (`ADP_KB_CVX_ACCOUNT_ID`, `ADP_KB_DMS_ACCOUNT_ID`). Set them only if the deployed stack already has those grants. Read the `cdk diff` before deploying: it should add or change only what you intend, and delete nothing.

**Without these ADP-side grants**, every FI API call returns HTTP 500 `AthenaCursorError` when attempting to query the curated tables.

The grants cover the curated product databases in ADP's `_CMS_SHARE_DATABASES` (`platform-foundation/stacks/governance_stack.py`), which since AVX spec `2026-10-02-fi-cost-stage-b` include `fleet_cost` (the cost views) and `fleet_ops` (`daily_usage`, which the views read), plus one dimension table. <!-- verify: grep -n -A 25 "_CMS_SHARE_DATABASES = \[" platform-foundation/stacks/governance_stack.py  (ADP repo) --> The ADP-wide lifecycle rollup (`refresh-adp-rollup`) joins `adp_{stage}_dimensions.vins` for model and model year, so the role gets DESCRIBE on the `adp_{stage}_dimensions` database and SELECT + DESCRIBE on `vins` only. That database also holds `customers`, which contains PII, so the grant never uses a table wildcard there. The matching IAM statements in `ui_stack.py` name `table/adp_{stage}_dimensions/vins` and `dimensions/vins/*` for the same reason. <!-- verify: cd deployment && pytest stacks/tests/test_ui_stack_fleet_intelligence_adp_grants.py -k "dimensions or every_adp_table or customers" -->

A grant is verified only by a query that runs as the Fleet Intelligence role, so invoke the deployed Lambda. `{"fleetIntelligenceTask": "refresh-lifecycle-cache"}` reads the lifecycle products and, when the daily cost snapshot is due, `fleet_cost.vehicle_cost_monthly` and `vehicle_cost_baseline`, and `{"fleetIntelligenceTask": "refresh-adp-rollup"}` reads `service_records`, `charging_sessions`, `energy_usage` and `dimensions.vins`. `LIVE_TESTS=1` runs as the operator's own principal, which is usually a Lake Formation admin. Those tests prove the SQL, not the grants.

List the role's Lake Formation grants on the dimensions database and on `vins` (`list-permissions` requires a resource when a principal is given):

```bash
for RES in '{"Database":{"Name":"adp_staging_dimensions"}}' \
           '{"Table":{"DatabaseName":"adp_staging_dimensions","Name":"vins"}}'; do
  aws lakeformation list-permissions --region us-east-1 \
    --principal DataLakePrincipalIdentifier=$ADP_CMS_CONSUMER_ROLE_ARN --resource "$RES" \
    --query 'PrincipalResourcePermissions[].Permissions' --output text
done
```

Expected output: `DESCRIBE` for the database, then `DESCRIBE` and `SELECT` for `vins`, one permission per line, in either order.

### CMS Side: Fleet Intelligence Lambda Environment Variables

The CMS ui_stack threads the Fleet Intelligence Lambda's environment at synth time. The full set is `_EXPECTED_FI_ENV_KEYS` in `deployment/stacks/tests/test_ui_stack_fleet_intelligence_adp_grants.py`, which the synthesized template must match exactly. The table lists 11 of its keys <!-- verify: awk '/^### CMS Side: Fleet Intelligence Lambda Environment Variables/,/^These values are resolved/' docs/DEPLOYMENT.md | grep -c '^| `[A-Z_]*` |' -->. Stage D adds `AVX_FINDINGS_TABLE_NAME`, `AVX_API_ENDPOINT`, `AVX_INVESTIGATIONS_TABLE_NAME`, `DIGITAL_THREAD_TABLE_NAME` and `OTA_CAMPAIGNS_ISSUED_TABLE_NAME`, and the rebalancing section below names Stage E's seven. None is checked at cold start; [`services/fleet_intelligence/README.md` § Environment Variables](../services/fleet_intelligence/README.md#environment-variables) says what a missing key does:

| Variable | Value | Purpose |
|---|---|---|
| `ADP_STAGE` | `staging` or `prod` | Which ADP database to query (validated fail-closed) |
| `ADP_REGION` | `us-east-1` | AWS region where ADP Athena workgroups live (usually us-east-1) |
| `ATHENA_WORKGROUP` | `cms-staging-analytics` | Athena workgroup name for Fleet Intelligence queries |
| `ATHENA_OUTPUT_LOC` | `s3://cms-<stage>-athena-results-<account-id>-us-east-1/fleet-intelligence/` | S3 URI for Athena query results. **Do not copy this literally** — the bucket name is composed at synth time and includes the account id and region for global-namespace uniqueness. Read the deployed value rather than authoring one. |
| `ADP_DATA_PROVENANCE` | `simulated` (staging) or `measured` (prod) | Provenance label attached to every cost row; flip signal between demo data and live |
| `FI_WINDOW_MONTHS` | `12` | Default rolling-window size (months) for cost-per-mile routes when the handler does not override |
| `FI_LIFECYCLE_WINDOW_MONTHS` | `36` | Rolling-window size (months) for lifecycle analysis (`/lifecycle` route), for both the fleet block and the ADP population rollup. Independent from `FI_WINDOW_MONTHS`. <!-- verify: grep -n "FI_LIFECYCLE_WINDOW_MONTHS" deployment/stacks/ui_stack.py | head -1 --> |
| `VEHICLES_TABLE_NAME` | `cms-staging-storage-vehicles` | DynamoDB table name; used for vin → vehicleId/fleetId map |
| `PM_PLANS_TABLE_NAME` | `cms-staging-storage-pm-plans` | DynamoDB preventive maintenance plans table (Stage D replaced `PM_SCHEDULES_TABLE_NAME`) |
| `COST_ACTIONS_TABLE_NAME` | `cms-staging-storage-cost-actions` | DynamoDB table for recorded cost actions (`POST`/`GET /cost-actions`); the table is in `cms-{stage}-storage` |
| `GROUNDINGS_TABLE_NAME` | `cms-staging-storage-vehicle-groundings` | DynamoDB table the grounding routes write and the recall and move routes read for open groundings |

These values are resolved and injected at CDK synth time. Post-deploy, verify they are set on the deployed Lambda function.

The construct sets no explicit `function_name`, so the physical name is
CloudFormation-generated (`cms-<stage>-ui-FleetIntelligenceFunction<hash>-<suffix>`)
and differs per deployment. Discover it rather than hardcoding it:

```bash
# Region is parameterised: CMS staging runs in us-west-2, but read it from your
# environment rather than assuming, so the block works for prod and other regions.
CMS_REGION="${CMS_REGION:-us-west-2}"

FI_FN=$(aws lambda list-functions --region "$CMS_REGION" \
  --query "Functions[?contains(FunctionName,'FleetIntelligence')].FunctionName" \
  --output text)

aws lambda get-function-configuration \
  --function-name "$FI_FN" \
  --region "$CMS_REGION" \
  --query 'Environment.Variables' --output table
```

The output MUST contain every key in `_EXPECTED_FI_ENV_KEYS` (28 on 2026-11-03), not only the 11 above. <!-- verify: python3 -c "import ast;t=ast.parse(open('deployment/stacks/tests/test_ui_stack_fleet_intelligence_adp_grants.py').read());print(next(len(n.value.elts) for n in t.body if isinstance(n,ast.Assign) and getattr(n.targets[0],'id','')=='_EXPECTED_FI_ENV_KEYS'))" ; cd deployment && pytest stacks/tests/test_ui_stack_fleet_intelligence_adp_grants.py -k test_env_keys_are_exactly_the_ten_the_code_reads --> What a missing key does is in the FI README § Environment Variables: most fail the requests or refreshes that read them, and `FI_LIFECYCLE_WINDOW_MONTHS` defaults to 36.

### Fleet Intelligence cost (AVX spec `2026-10-02-fi-cost-stage-b`)

The Cost screen's and the cost-per-mile routes' figures come from ADP's `adp_{stage}_fleet_cost` views, read by the FI Lambda once a day into a snapshot (Lifecycle still reads `adp_cost_rows.sql`); `/api/v1/tco/*` is gone and answers 404. Design and route details: [`services/fleet_intelligence/README.md` § Cost views and cost actions](../services/fleet_intelligence/README.md#cost-views-and-cost-actions-avx-spec-2026-10-02-fi-cost-stage-b).

- **Order:** ADP's `fleet_cost` stack and its Lake Formation grants first (ADP `docs/DEPLOYMENT.md`), then `make phase1` here. `cms-{stage}-storage` creates `cms-{stage}-storage-cost-actions` with its three indexes <!-- verify: grep -n "created_at-index" deployment/stacks/storage_stack.py --> in one create (CloudFormation allows several GSIs only when a table is created), and `cms-{stage}-ui` adds the `/cost` and `/cost-actions` routes and the FI role's grants. AVX's cost executor needs `/cvx/{stage}/cms-api-endpoint` pointing at this API (AVX `docs/DEPLOYMENT.md`).
- **After a deploy:** `/cost` answers 503 `not_computed` until the next refresh (hourly at minute 50) <!-- verify: grep -n 'Schedule.cron(minute="50")' deployment/stacks/ui_stack.py --> has built the cost snapshot, or until you run the refresh once by hand. Check the FI log for `lifecycle cache refreshed` and the objects under `{ATHENA_OUTPUT_LOC}_cache/fi-cost-views-v1/`.
- **`cms-{stage}-storage-vehicle-costs`:** removed from the stack and deleted on staging on 2026-10-08 (an on-demand backup was kept). The stack then kept one output, `cms-{stage}-storage:ExportsOutputFnGetAttVehicleCostsTable358CF660Arn3A1E8DC9`, with the old table's ARN as a literal, because `cms-{stage}-flink` imported it (`flink_stack.py` grants every storage table to the Flink role) and CloudFormation won't delete an export another stack imports. After the 2026-10-13 `cms-staging-flink` deploy nothing imported it (`list-imports` below, 2026-10-26), so the output was removed from `storage_stack.py`; `deployment/stacks/tests/test_storage_stack_vehicle_costs_removed.py` now pins that it stays gone. It leaves staging with the next `cms-{stage}-storage` update from `main`. To check an export before removing it:

  ```bash
  aws cloudformation list-imports --region us-west-2 \
    --export-name cms-staging-storage:ExportsOutputFnGetAttVehicleCostsTable358CF660Arn3A1E8DC9
  # "is not imported by any stack" = safe to remove
  ```

  Before removing any other storage table, check its exports the same way: the Flink stack imports every one.

### Fleet Intelligence recall and warranty (AVX spec `2026-10-05-fi-recall-warranty-stage-c`)

The Recalls & Coverage page (`/warranty`), the vehicle page's recall and coverage panels, the overview's safety recalls and warranty tiles, and groundings. Design and routes: [`services/fleet_intelligence/README.md` § Recall and warranty views and groundings](../services/fleet_intelligence/README.md#recall-and-warranty-views-and-groundings-avx-spec-2026-10-05-fi-recall-warranty-stage-c).

- **Order:** ADP's fleet recall module and its views (ADP `docs/DEPLOYMENT.md` § "Optional: Fleet recall module"), with the governance stack's `fleet_recall` share to the CMS FI role; DMS's Stage C tables in the DMS lake, with the DMS lake stack's grants to the CMS FI role (`DMS_CMS_FI_ROLE_ARN`); then `make phase1` here. `cms-{stage}-storage` creates `cms-{stage}-storage-vehicle-groundings` <!-- verify: grep -n "vehicle-groundings" deployment/stacks/storage_stack.py -->, and `cms-{stage}-ui` adds the recall, warranty and grounding routes, the hourly `FleetRecallCacheRefreshRule`, its four alarms (recall and warranty refresh failing, recall and warranty cache stale; FI README § Recall and warranty views) <!-- verify: cd deployment && .venv/bin/python -m pytest stacks/tests/test_ui_stack_fi_refresh_alarms.py -q -k expected_refresh_alarms -->, and the FI role's Glue and S3 grants. AVX's grounding executor needs `/cvx/{stage}/cms-api-endpoint` pointing at this API (AVX `docs/DEPLOYMENT.md`).
- **After a deploy:** the recall routes answer unavailable until the first refresh has built the cache. Run it once by hand (the FI README has the command) and check the FI log and the objects under `{ATHENA_OUTPUT_LOC}_cache/fi-recall-views-v1/` and `_cache/fi-warranty-views-v1/`. The two cache-stale alarms count missing data as breaching, so they go to ALARM (and email the operator topic) until a refresh has succeeded in their 2.5-hour window, then OK. In a stage without the DMS Stage C tables, the warranty group can't succeed and `…-fi-warranty-cache-stale` stays in ALARM alongside `…-fi-warranty-refresh-failing`.
- **Retired** by this stage: `main_api/meridian_recalls.py` and its JSON, the NHTSA recall panel and data, the unrouted `RecallDashboard.tsx`, `services/recall-integration/` and `make refresh-recalls-ui`, and main_api's `/api/v1/warranty-claims`.
- **`cms-{stage}-storage-warranty-claims`:** exported (6 items, to `table-exports/cms-staging-storage-warranty-claims/2026-10-14/` in the telemetry backup bucket) and removed from the stack and staging on 2026-10-14. As for the vehicle-costs table above, the stack keeps one output, `cms-{stage}-storage:ExportsOutputFnGetAttWarrantyClaimsTableD12250A7Arn21E06E9B`, with the old ARN as a literal because `cms-{stage}-flink` imports it. After the next `cms-{stage}-flink` deploy from `main`, check `list-imports` for that export, then delete the output and its pin `deployment/stacks/tests/test_storage_stack_warranty_claims_removed.py`. <!-- verify: grep -n "ExportsOutputFnGetAttWarrantyClaimsTableD12250A7Arn21E06E9B" deployment/stacks/storage_stack.py -->
- **Synthesize `cms-{stage}-storage` with the repo-root `.venv`.** `deployment/.venv` holds an older `aws-cdk-lib` (2.257.0 against 2.272.0 on 2026-10-14), which synthesizes the stack's LogRetention function on `nodejs22.x` instead of `nodejs24.x`, so a diff or deploy with it downgrades that runtime. `make phase1` activates `deployment/.venv`: check `cdk diff` for a `LogRetention` runtime change before deploying, or align the two environments. <!-- verify: for v in .venv deployment/.venv; do $v/bin/python -c "import importlib.metadata as m; print('$v', m.version('aws-cdk-lib'))"; done -->

### Fleet Intelligence fleet health (AVX spec `2026-10-05-fi-fleet-health-stage-d`)

The Service page's Faults, Health findings and Recommendations tabs, PM plans, fault groundings and the maker screens. Design and routes: [`services/fleet_intelligence/README.md` § Fleet health, PM plans and fault groundings](../services/fleet_intelligence/README.md#fleet-health-pm-plans-and-fault-groundings-avx-spec-2026-10-05-fi-fleet-health-stage-d), [`services/fleet_intelligence/docs/fleet-health-api.md`](../services/fleet_intelligence/docs/fleet-health-api.md) and [`modules/connected_services_ui/docs/population-api.md`](../modules/connected_services_ui/docs/population-api.md).

- **Order:** ADP's `adp-{stage}-foundation-fleet-health` stack with its health and population views; ADP `docs/DEPLOYMENT.md` § "Optional: Fleet Health module". Then `make phase1` here. `cms-{stage}-storage` creates `cms-{stage}-storage-pm-plans`. `cms-{stage}-ui` adds `/faults`, `/faults/summary`, `/vehicles/{vin}/faults`, `/health-findings`, `/pm/plans` (GET, POST), `/pm/plans/{planId}` (PUT) and `/pm/plans/{planId}/complete` on CMSAPI, and 12 `/population/*` methods <!-- verify: sed -n '/fi_pop = fi_root.add_resource("population")/,/# Spec 2026-10-06-fi-rebalancing-stage-e G7E-D8/p' deployment/stacks/ui_stack.py | grep -c '_fi_method(' -->; the existing `/pm/compliance` now reads the health cache and `/groundings` accepts the fault form. The `product-engineer` Cognito group with `RETAIN` deletion policy, both hourly cache-refresh rules, and four CloudWatch alarms <!-- verify: grep -cE 'fi-health-refresh-failing|fi-health-views-stale|fi-population-refresh-failing|fi-population-views-stale' deployment/stacks/ui_stack.py --> are also created. `make deploy-connected-services` deploys the maker screens: `fault-patterns`, `quality-signals`, `digital-thread`, `software-campaigns` and `diagnosis-workbench` (`/software/workbench`).
- **Environment variables** this stage adds to the Fleet Intelligence Lambda: `PM_PLANS_TABLE_NAME`, `AVX_FINDINGS_TABLE_NAME`, `AVX_API_ENDPOINT`, `AVX_INVESTIGATIONS_TABLE_NAME`, `DIGITAL_THREAD_TABLE_NAME`, `OTA_CAMPAIGNS_ISSUED_TABLE_NAME`. These resolve at synth; `AVX_API_ENDPOINT` is threaded from `config/{stage}.env` and defaults to empty. When it is empty, the four `/population/*` `POST` routes answer 503 `"The engineering service is unavailable right now."`; the reads and every other route still work.
- **Cross-repo prerequisites:** ADP's `cms_ingest` reading the pm-plans stream (`PmPlansTableStreamArn` → ADP context key `cms_pm_plans_stream_arn`) and AVX's findings and investigations tables. Their deploy and live-check steps: ADP `docs/DEPLOYMENT.md` § "Optional: Fleet Health module" and AVX `docs/DEPLOYMENT.md` § "FI fleet health and quality agents (Stage D): deploy and live check".
- **After a deploy:** the health and population routes answer unavailable until their first refresh (health hourly at minute 47 <!-- verify: grep -n 'Schedule.cron(minute="47")' deployment/stacks/ui_stack.py -->, population at minute 52 <!-- verify: grep -n 'Schedule.cron(minute="52")' deployment/stacks/ui_stack.py -->). Run each once by hand; each returns `"status": "refreshed"`, or `"partial"` with the failed groups named:

  ```bash
  aws lambda invoke --region "$CMS_REGION" --function-name "$FI_FN" \
    --cli-binary-format raw-in-base64-out \
    --payload '{"fleetIntelligenceTask":"refresh-health-cache"}' \
    --cli-read-timeout 900 /tmp/out.json
  ```

  and the same with `refresh-population-cache`. The health refresh writes `{ATHENA_OUTPUT_LOC}_cache/fi-health-faults-v1/`, `_cache/fi-health-pm-v1/` and `_cache/fi-health-findings-v1/`; the population refresh writes `_cache/fault-patterns-v1.json`, `_cache/quality-signals-v1.json`, `_cache/health-rollup-v1.json`, `_cache/digital-thread-list-v1.json` and `_cache/software-campaigns-v1.json`.
- **Cache age:** both caches go stale at 26 hours <!-- verify: grep -n '^HEALTH_MAX_AGE_SECONDS\|^MAX_AGE_SECONDS' services/fleet_intelligence/health_source.py services/fleet_intelligence/maker.py -->; the routes then answer 200 with `"data": null`, `"unavailableReason": "stale"` and `lastComputedAt`, never an empty list. Alarms `cms-{stage}-ui-fi-health-refresh-failing` and `…-fi-population-refresh-failing` fire on 2 or more failed runs in 3 hours; `…-fi-health-views-stale` and `…-fi-population-views-stale` fire when no run completed every group in 3 hours, and count missing data as breaching, so they stay in ALARM until the first full refresh. All four go to `cms-{stage}-ui-security-operators` <!-- verify: grep -n -A1 'for fi_alarm in fi_health_alarms\|for fi_alarm in fi_population_alarms' deployment/stacks/ui_stack.py -->.
- **PM plans:** `GET` and `POST /pm/plans`, `PUT /pm/plans/{planId}` and `POST /pm/plans/{planId}/complete` read and write `cms-{stage}-storage-pm-plans` directly; writes need `platform-admin`, or `fleet-operator` of the fleet, and reads take the fleet read scope. `GET /pm/compliance` returns ADP's `pm_vehicle_status` through the health cache. Of the retired schedule routes, `GET /pm/schedules` returns the same rows as `/pm/compliance` and the two `POST`s answer 410 `Replaced by /api/v1/fleet-intelligence/pm/plans`.
- **`connected-services`, `subscriber` and `dispatcher` Cognito groups:** created by `cms-{stage}-ui` with `DeletionPolicy` and `UpdateReplacePolicy` `Retain` (`ui_stack.py`, `ConnectedServicesGroup`, `SubscriberGroup`, `DispatcherGroup`; `deployment/stacks/tests/test_ui_stack_required_groups.py` fails if any group the code or `config/*.env` names is missing from the stack). Before 2026-12 they were created by hand. **A deployment whose pool already has any of them** (staging does) must import them into `cms-{stage}-ui` before its next UI deploy, or the deploy fails with `GroupExistsException` and rolls back. Use a CloudFormation `IMPORT` change set whose template is the stack's live template plus only the missing group resources (same logical ids, `UserPoolId` `Ref` to the pool, `GroupName`, the group's current `Description`, both policies `Retain`), with `--resources-to-import` identifiers `UserPoolId` and `GroupName`; an import change set can't carry any other change. Then deploy as usual. Never delete and recreate the groups; that drops their members.
  <!-- verify: grep -n 'ConnectedServicesGroup\|SubscriberGroup\|DispatcherGroup' deployment/stacks/ui_stack.py -->
- **`product-engineer` Cognito group:** created by `cms-{stage}-ui` with `DeletionPolicy` and `UpdateReplacePolicy` `Retain` (`ui_stack.py`, `ProductEngineerGroup`). The `/population/*` reads admit `connected-services`, `product-engineer` and `platform-admin`; the four writes (`POST /population/patterns/{patternId}/investigations`, `/population/threads/{threadId}/issue`, `/population/investigations/{investigationId}/decision` and `/decline`) admit `product-engineer` only, and the FI Lambda forwards them to AVX with the caller's token. The stack's demo personas include `engineer@example.com` in this group. The Connected Services portal admits the same three groups as the reads.
- **Retired `pm-schedules`:** the table `cms-{stage}-storage-pm-schedules` was removed from the stack and deleted on staging on 2026-10-26; its 37 rows were migrated to `cms-{stage}-storage-pm-plans` on 2026-10-23. As for the warranty-claims table above, the stack keeps one output, `cms-{stage}-storage:ExportsOutputFnGetAttPmSchedulesTable5C187E32ArnA0C81774`, with the old ARN as a literal because `cms-{stage}-flink` imports it <!-- verify: grep -n "ExportsOutputFnGetAttPmSchedulesTable5C187E32ArnA0C81774" deployment/stacks/storage_stack.py -->. After the next `cms-{stage}-flink` deploy from `main`, check `list-imports` for that export, then delete the output and its pin `deployment/stacks/tests/test_storage_stack_pm_schedules_removed.py`. In any other stage, delete the table by hand only after a `cms-{stage}-storage` update from `main` has let go of it (it is `Retain`).

### Fleet Intelligence rebalancing (AVX spec `2026-10-06-fi-rebalancing-stage-e`)

The Rebalancing page (`/fleet-rebalancing`), its Action Queue (`/fleet-rebalancing/actions`), the vehicle page's location and moves panel, and the overview's utilization tile. Routes, checks and table shapes: [`services/fleet_intelligence/docs/fi-rebalancing-api.md`](../services/fleet_intelligence/docs/fi-rebalancing-api.md).

- **Order:** ADP's fleet rebalance stack `adp-{stage}-foundation-fleet-rebalance` first, with `-c cmsConsumerRoleArn=` set to this Lambda's role (the same ARN as `ADP_CMS_CONSUMER_ROLE_ARN` above), its views created and both `fleet_rebalance_tables_published=true` and `fleet_rebalance_snapshots_created=true` (the refresh reads `supply_demand_gaps_snapshot`); ADP `docs/DEPLOYMENT.md` § "Optional: Fleet rebalance module". Then `make phase1` here. `cms-{stage}-storage` creates `cms-{stage}-storage-fleet-locations` and `cms-{stage}-storage-vehicle-moves` <!-- verify: grep -n -E '\{construct_id\}-(fleet-locations|vehicle-moves)' deployment/stacks/storage_stack.py -->. `cms-{stage}-ui` adds the `/locations`, `/utilization`, `/demand`, `/gaps` and `/moves` routes on CMSAPI <!-- verify: grep -n 'fi_rebal_[a-z]* = fi_root.add_resource' deployment/stacks/ui_stack.py -->, the internal API `cms-{stage}-ui-fi-internal-api`, the daily `FleetRebalanceCacheRefreshRule`, its two alarms, and the FI role's `FleetIntelligenceRebalancePolicy` (the two tables, a `GetItem` on the fleets table, `UpdateItem` on the vehicles table, AVX's actions and approval-rules tables, the auto-approval bounds parameter, and Glue and S3 reads on `adp_{stage}_fleet_rebalance` and the `cms_ingest` and `fleet_ops_history` tables its views read).
- **Seed the locations once**, after the storage stack exists: `deployment/scripts/seed_fleet_locations.py` writes each fleet's locations from `deployment/config/fleet_locations_seed.json`, sets a `locationId` on each vehicle that has none, and writes one seed move record per location. Dry run by default; every write is conditional, so a re-run writes nothing.

  ```bash
  python3 deployment/scripts/seed_fleet_locations.py --stage staging
  python3 deployment/scripts/seed_fleet_locations.py --stage staging --apply \
    --account-id "$(aws sts get-caller-identity --query Account --output text)"
  ```

- **Which fleets:** the fleet record's `fleetType` in `cms-{stage}-storage-fleets`. `rental` gets forecasts, gaps and moves; `delivery`, `field` and `public` get trip-based utilization only. No env var or context key lists fleets.
- **Environment variables** this stage adds to the Fleet Intelligence Lambda: `FLEET_LOCATIONS_TABLE_NAME`, `VEHICLE_MOVES_TABLE_NAME`, `AVX_ACTIONS_TABLE_NAME`, `AVX_APPROVAL_RULES_TABLE_NAME`, `AVX_AUTO_APPROVER_ROLE_ARN`, `AVX_AUTO_APPROVAL_BOUNDS_PARAM` and `FLEETS_TABLE_NAME`, all derived from the stage and region at synth. `AVX_AUTO_APPROVER_ROLE_ARN` names `vsa-{stage}-avx-auto-approver-{region}` in this account, so the internal route admits nobody if AVX runs in another account or region.
- **Daily refresh:** `FleetRebalanceCacheRefreshRule` invokes the Lambda with `{"fleetIntelligenceTask": "refresh-rebalance-cache"}` at 06:40 UTC <!-- verify: grep -n 'Schedule.cron(minute="40", hour="6")' deployment/stacks/ui_stack.py -->, after AVX's 06:00 UTC rebalancing run <!-- verify: grep -n "component: 'rebalance'" infrastructure/lib/vsa-tier2-stack.ts  (AVX repo) -->, with no retry. It reads ADP's views through Athena and publishes one generation of views under `{ATHENA_OUTPUT_LOC}_cache/fi-rebalance-v1/`. The routes answer `"unavailable": true` once the newest generation is more than 26 hours old, never zeros <!-- verify: grep -n 'REBALANCE_MAX_AGE_SECONDS =' services/fleet_intelligence/rebalance_source.py -->. Alarms `cms-{stage}-ui-fi-rebalance-refresh-failing` and `cms-{stage}-ui-fi-rebalance-views-stale` go to the security operators topic <!-- verify: grep -n 'fi-rebalance-refresh-failing\|fi-rebalance-views-stale' deployment/stacks/ui_stack.py -->.
- **After a deploy:** the rebalancing routes answer unavailable until the first refresh. Run it once by hand, then check the FI log for the `rebalance refresh fleets:` line:

  ```bash
  # $CMS_REGION and $FI_FN as in § "CMS Side: Fleet Intelligence Lambda Environment Variables"
  aws lambda invoke --region "$CMS_REGION" --function-name "$FI_FN" \
    --cli-binary-format raw-in-base64-out \
    --payload '{"fleetIntelligenceTask":"refresh-rebalance-cache"}' \
    --cli-read-timeout 900 /tmp/out.json
  ```

  The views-stale alarm counts missing data as breaching, so it stays in ALARM until a refresh has succeeded inside its 30-hour window <!-- verify: grep -n 'RebalanceRefreshSucceeded", Duration.hours(30)' deployment/stacks/ui_stack.py -->.
- **Rule-approved moves:** the AVX auto-approver signs its calls to `POST /api/v1/fleet-intelligence/internal/moves` on the internal API. Seed AVX's `/cvx/{stage}/cms-fi-internal-api-endpoint` with this stack's `FiInternalApiEndpoint` output (AVX `docs/DEPLOYMENT.md` § "FI rebalancing agent (Stage E): deploy and live check"). The live check, `scripts/live-verify-fi-rebalancing.py`, is in the AVX repo.
- **Retired** by this stage: `GET /api/v1/rebalancing/locations` and the injector's location snapshots.
- **`cms-{stage}-storage-location-snapshots`:** exported (0 items, to `table-exports/cms-staging-storage-location-snapshots/2026-10-26/` in the telemetry backup bucket) and removed from the stack on 2026-10-26. As for the warranty-claims table above, the stack keeps one output, `cms-{stage}-storage:ExportsOutputFnGetAttLocationSnapshotsTable33720068ArnA5373206`, with the old ARN as a literal, because `cms-{stage}-flink` imports it <!-- verify: grep -n "ExportsOutputFnGetAttLocationSnapshotsTable33720068ArnA5373206" deployment/stacks/storage_stack.py -->. The table itself is deleted by hand only after a `cms-{stage}-storage` update from a `main` that carries the removal: until then the deployed template still reads the table's ARN, and deleting it first makes the next storage update roll back.

### Fleet Intelligence Action Queue (AVX)

The Action Queue screens, the auto-approval rules section and the overview's Action Queue and
Agent activity tiles call `/api/v1/fleet-intelligence/actions` and
`/api/v1/fleet-intelligence/approval-rules`. These are served by **main_api**
(`FleetAPIFunction`, module `fi_action_queue.py`), not by the Fleet Intelligence Lambda above.
Routes, roles and response fields: `modules/cms_ui/source/handlers/main_api/docs/fi-action-queue-api.md`.
The data contract is AVX's `docs/fi-action-queue-contract.md` (spec
`2026-10-02-fi-action-queue-stage-a`).

- **Agent run tracking**: the cost, recall-warranty and rebalancing agents run daily in AVX
  and record their completion in `vsa-{stage}-avx-agent-runs`. The Action Queue screens
  query this table to display when each agent last ran, or "has not run yet" if no run record exists.
- **Reads** go straight to AVX's DynamoDB tables in the same account and region
  (`vsa-{stage}-avx-findings`, `-avx-actions`, `-avx-agent-runs`, `-avx-approval-rules`),
  filtered to the caller's fleets. No new IAM: main_api's `AppAccess` statement already allows
  `table/*`, which covers these tables and their indexes. CMS derives the table names from the
  stage (`test_table_names_follow_the_stage` in `test_fi_action_queue.py`); the index and key names
  it relies on are pinned by `test_fi_action_queue_storage_pin.py`.
  <!-- verify: grep -n 'table/\*' deployment/stacks/ui_stack.py | head -1 -->
- **Writes** (approve, decline, rule changes) are forwarded to AVX's REST API with the caller's
  own token; AVX checks the fleet again and records the decision. The browser never calls AVX.
- **Configuration**: `AVX_API_ENDPOINT` in `deployment/config/{stage}.env` is AVX's REST API base
  URL (output `RestApiUrl` of stack `vsa-{stage}-api`). `make phase1` passes it as
  `-c avxApiEndpoint=...` through `GUARD_CTX_FLAGS`, and `ui_stack.py` sets it on main_api.
  <!-- verify: cd deployment && pytest stacks/test_avx_api_endpoint_env.py -q -->
- **When it is unset**, or is not a plain `https://` URL, the queues still read, and an approve,
  decline or rule change that passes CMS's own checks answers 503 `approvals_unavailable`.
  <!-- verify: grep -n 'approvals_unavailable' modules/cms_ui/source/handlers/main_api/fi_action_queue.py -->

Check the deployed value:

```bash
CMS_REGION="${CMS_REGION:-us-west-2}"
API_FN=$(aws lambda list-functions --region "$CMS_REGION" --output json \
  | python3 -c 'import json,sys; f=[x["FunctionName"] for x in json.load(sys.stdin)["Functions"] if "-ui-FleetAPIFunction" in x["FunctionName"]]; assert len(f)==1, f; print(f[0])')
aws lambda get-function-configuration --function-name "$API_FN" --region "$CMS_REGION" \
  --query 'Environment.Variables.AVX_API_ENDPOINT' --output text
```

Live check against real staging, read-and-write but self-cleaning (temporary users and
`LIVETEST-` rows, deleted at the end, then a residue scan). `local` runs CMS's module in-process
before a deploy; `deployed` goes through CMS's deployed API after one:

```bash
LIVE_TESTS=1 python3 deployment/scripts/live_verify_fi_action_queue.py --mode local
LIVE_TESTS=1 python3 deployment/scripts/live_verify_fi_action_queue.py --mode deployed
```

### Fleet Intelligence ground and book, simulated return to service (AVX spec `2026-11-02-fi-ground-book-return`)

Approving "Ground the vehicle" on a fleet-health item can also book its paired service (main_api, `bookService`; [`fi-action-queue-api.md`](../modules/cms_ui/source/handlers/main_api/docs/fi-action-queue-api.md)). A scheduled job then returns repaired cars to service as a simulated fleet operator. Design: [`services/fleet_intelligence/README.md` § Simulated return to service](../services/fleet_intelligence/README.md#simulated-return-to-service-avx-spec-2026-11-02-fi-ground-book-return).

- **Order:** `make phase1` ships main_api, the FI Lambda and the UI bundle together. The new UI sends `bookService` only for items carrying `pairedBooking`, which only the new main_api sends, so either half can go first. `cms-{stage}-ui` adds `SimOperatorReturnRule` (`cron(55 * * * ? *)`, input `{"fleetIntelligenceTask": "sim-operator-return"}`, no retry) <!-- verify: grep -n 'SimOperatorReturnRule\|minute="55"' deployment/stacks/ui_stack.py -->, the alarm `cms-{stage}-ui-sim-operator-errors` (`SimOperatorErrors` > 0 in an hour; ALARM and OK to `cms-{stage}-ui-security-operators`) <!-- verify: grep -n 'sim-operator-errors' deployment/stacks/ui_stack.py --> and the FI env var `SIM_OPERATOR_FLEET_IDS` (the four staging demo fleets). No new IAM: the job's fleets `GetItem` is the existing `FiFleetsGetItem` statement.
- **Off until switched on per fleet:** the job acts only on a fleet whose fleets-table row has `simOperatorReturnToService` set to the boolean `true`; anything else (absent, `"true"`, a number) is off. Nothing sets it at deploy. The setting script switches the four demo fleets (dry run by default under the read-only guard; `--apply` sets the attribute, `--off` removes it; each write requires the row to exist):

  ```bash
  python3 deployment/scripts/set_sim_operator_fleets.py --stage staging            # dry run: prints each fleet's value
  python3 deployment/scripts/set_sim_operator_fleets.py --stage staging --apply    # switch on
  python3 deployment/scripts/set_sim_operator_fleets.py --stage staging --off      # switch off
  ```
- **Before switching on, measure one run (read-only):** `measure_sim_operator_dry_run.py` runs the checkout's own job and return-to-service gate against the stage's live groundings, recall and health data, with every write refused and the setting read as on. It prints one JSON line: `wouldReturn` (cars the first run would return), `refused` by reason, `errors`, `elapsedS` and the Lambda's `lambdaTimeoutS`. It needs read access to the FI Lambda's configuration and the tables and caches it reads.

  ```bash
  python3 deployment/scripts/measure_sim_operator_dry_run.py --stage staging --region us-west-2
  ```
- **What a run does:** for each switched-on fleet, every vehicle whose open groundings are all FI groundings of that fleet (fault rows, and since 2026-11-07 FI recall rows) goes through `return_to_service_core`, the same gate the vehicle page's button uses (no open safety recall, each grounded code repaired in ADP's health view, data under a day old). A vehicle with any other grounding is left for a person. Returned rows carry `returnedByKind: "simulated_fleet_operator"`; the vehicle page shows "Simulated fleet operator". A run stops starting vehicles with under 30 s left; the next hour picks up the rest.
- **Metrics:** every run prints one EMF record (namespace `CMS/FleetIntelligence`, dimension `Stage`): `SimOperatorReturned`, `SimOperatorErrors`, `SimOperatorDeadlineCut`, and `SimOperatorRunCompleted` when it finishes. An exception escaping the run emits `SimOperatorErrors=1` first. A Lambda timeout writes no record, so `cms-{stage}-ui-sim-operator-stale` (no completed run in 3 hours, missing data breaching; ALARM and OK to `cms-{stage}-ui-security-operators`) catches it <!-- verify: grep -n 'sim-operator-stale' deployment/stacks/ui_stack.py -->.
- **AVX's simulated fleet operator (D10):** a separate AVX job approves the demo fleets' groundings, bookings and approved warranty claims. Its CMS side ships in `make phase1`: the IAM-only route `POST /api/v1/fleet-intelligence/internal/groundings` on `FiInternalApi` (its resource policy denies every principal except the three AVX internal roles: the auto-approver, the sim-operator and the Tier 2 scheduler; the FI Lambda re-checks `AVX_SIM_OPERATOR_ROLE_ARN`), and the "Simulated fleet operator" labels. Smoke: an unsigned POST to `<FiInternalApiEndpoint>api/v1/fleet-intelligence/internal/groundings` answers 403. Design: [`services/fleet_intelligence/README.md` § Internal groundings route](../services/fleet_intelligence/README.md#internal-groundings-route-the-avx-simulated-fleet-operator-avx-spec-2026-11-02-fi-ground-book-return-d10); the job itself, its switch and alarms: AVX `docs/DEPLOYMENT.md` § Simulated fleet operator.
- **Rebook rule (D7, off):** the rules screen offers "Rebook service after a dealer cancels (grounded cars only)" for `book_fleet_service`. A saved rule approves nothing until AVX turns rule rebooking on (`FI_AUTO_REBOOK_LIVE`, false).
- **AVX quality agent: SOVD diagnostic reads (AVX spec `2026-11-10-quality-agent-sovd-reads` D1–D5):** the investigation job reads fault codes and vehicle identity from a sample of the fleet's vehicles through an IAM-only API to understand a fault pattern. Two methods on `FiInternalApi`: `POST /api/v1/fleet-intelligence/internal/diagnostic-reads` (dispatch a phase of reads, request shape with `investigation_id`, `pattern_group_id`, `phase`, `attempt`, affected/control VINs and wanted counts) and `POST /api/v1/fleet-intelligence/internal/diagnostic-reads/results` (read results for at most 60 command ids, returns maker-read rows in full and `not_found` for any other id). Caller: the resource policy admits the three AVX internal roles; the handler answers 403 on these two routes to any but the Tier 2 scheduler role (`vsa-{stage}-tier2-scheduler-{region}`, env `AVX_TIER2_ROLE_ARN`). Allowlist enforced before any VIN lookup or publish: `phase` must be `dtcs` or `identity`, the only two commands the route sends (`read_dtcs`, `read_identity`); any other phase answers 400. Responses list the chosen cars with their command ids, count the offline and ineligible candidates, and report the day's use against the 60-car cap. Design, sampling logic (ranking, online-only pick, caps, idempotency) and row metadata: [`services/fleet_intelligence/README.md` § Internal diagnostic-reads routes](../services/fleet_intelligence/README.md#internal-diagnostic-reads-routes-the-avx-quality-agent-avx-spec-2026-11-10-quality-agent-sovd-reads-d1d5). Smoke: an unsigned POST to `<FiInternalApiEndpoint>api/v1/fleet-intelligence/internal/diagnostic-reads` answers 403. To prepare cars for investigation, see [`docs/runbooks/quality-agent-pattern-sample-online.md`](./runbooks/quality-agent-pattern-sample-online.md).

### Lifecycle and cost-per-mile views

`GET /api/v1/fleet-intelligence/lifecycle`, `/lifecycle/{vehicleId}`, `/cpm` and `/cpm/outliers` never query Athena. EventBridge rule `FleetLifecycleCacheRefreshRule` <!-- verify: grep -n "FleetLifecycleCacheRefreshRule" deployment/stacks/ui_stack.py | head -1 --> invokes the Fleet Intelligence Lambda hourly at minute 50 (`cron(50 * * * ? *)`) <!-- verify: grep -n 'Schedule.cron(minute="50")' deployment/stacks/ui_stack.py --> with `{"fleetIntelligenceTask": "refresh-lifecycle-cache"}`. It ran every 10 minutes until 2026-10-08; hourly is enough for cost data that changes monthly and tire data that changes daily, and minute 50 keeps it away from Athena's busy start of the hour and half past (issue `issues/2026-10-08-fi-lifecycle-refresh-athena-load/`). A registry change (a vehicle enrolled or moved between fleets) reaches these views at the next hourly run. The refresh reads the cost and tire-health rows from Athena and the vehicles' metadata from DynamoDB, and publishes one precomputed view per scope (all fleets, and each fleet) under `{ATHENA_OUTPUT_LOC}_cache/fi-views-v2/`. A request reads one view. See `services/fleet_intelligence/README.md` § "Precomputed views".

**When there is no usable view**, these routes answer **503** at once with `reason`: `not_computed` (no views yet, for example in the hour after a deploy that changed the view format; invoke the refresh by hand straight after such a deploy), `stale` (the last successful refresh is more than 6 hours old; `lastComputedAt` is its time), `read_failed` (an S3 error other than a missing object) or `unexpected_shape`. To publish views without waiting for the schedule, invoke the refresh by hand (`services/fleet_intelligence/README.md` § "Manual refresh"; it takes a few minutes at fleet scale). To see when the views were last published: `aws s3 cp s3://<bucket>/<prefix>_cache/fi-views-v2/w36/manifest.json - --region us-east-1`, with bucket and prefix from the Lambda's `ATHENA_OUTPUT_LOC`.

**A refresh that fails** (for example an Athena query still queued at the refresh's 840-second deadline) logs `lifecycle cache refresh failed: <ExceptionType>`, and each failing VIN chunk logs its own exception type, and leaves the previous views in place; they stay valid for 6 hours. A scope the refresh could not compute is counted in the `lifecycle cache refreshed: ... notComputed=N` line, and only requests for that scope fail.

**Alarms.** Each refresh run prints one CloudWatch embedded-metric record (namespace `CMS/FleetIntelligence`, dimension `Stage=<stage>`; succeeded, failed, scopes not computed, seconds). Three alarms in `cms-<stage>-ui` read it and send ALARM and OK to SNS topic `cms-<stage>-ui-security-operators` <!-- verify: grep -n "fi-lifecycle-refresh-failing\|fi-lifecycle-scopes-not-computed\|fi-lifecycle-views-stale" deployment/stacks/ui_stack.py -->:

| Alarm | Fires when | What it means |
|---|---|---|
| `…-fi-lifecycle-refresh-failing` | 2 or more failed runs in 3 hours (2 of about 3 hourly runs) | Search the FI Lambda log for `lifecycle cache refresh failed` and `adp_source: chunk` (which Athena query, by exception type). Pages keep serving the last views for 6 hours. |
| `…-fi-lifecycle-scopes-not-computed` | any scope or cost grouping not computed in 2 hours | Requests for that scope answer 500. Search the log for `not computed` (scope and exception type). |
| `…-fi-lifecycle-views-stale` | no successful run in 2 h 30 min, two hourly runs in a row (reads `FILL(m, 0)`, so missing data counts) | Failing, timing out or not running at all (check the EventBridge rule is enabled). Pages answer 503 6 hours after the last good run started. |

The topic is encrypted with a customer-managed key (`alias/cms-<stage>-ui-operator-alarms`) whose policy lets CloudWatch use it; the AWS-managed `alias/aws/sns` cannot be used by CloudWatch, and a topic policy holding only a TLS Deny would block it too. Subscribe once (`aws sns subscribe --topic-arn <arn> --protocol email --notification-endpoint <address>`, then confirm the email); the subscription survives redeploys. Test delivery with `aws cloudwatch set-alarm-state --alarm-name <alarm> --state-value ALARM --state-reason test`; the alarm returns to its real state at the next evaluation, and `aws cloudwatch describe-alarm-history --alarm-name <alarm> --history-item-type Action` should show "Successfully executed action". Query the metrics with the `Stage` dimension, or `get-metric-statistics` returns no datapoints. A brand-new stale alarm reads missing data as breaching, so right after its first deploy it can send one ALARM and then OK once the first refresh reports; invoke the refresh by hand straight after the deploy to shorten that.

**Old generations** are deleted by the refresh after a successful run: per window it keeps the manifest's generation, any newer one and the two before it (at most 50 removed per run, so a backlog drains over a few runs). The results prefix's 7-day expiry is the backstop. The log line reports `generationsPruned=N`.

**`/lifecycle/{vehicleId}`** takes the purchase price and provenance from its series shard, so it agrees with `/lifecycle` and its `computedAt` covers every input. A shard published before shards carried that metadata answers 503 `not_computed` until the next refresh.

### ADP population rollup (Lifecycle population block)

`GET /api/v1/fleet-intelligence/lifecycle` returns a `population` object next to the fleet block: totals and averages across all ADP vehicles (about 4.7M VINs in staging), the same for every caller. It is read from a rollup precomputed hourly by EventBridge rule `FleetAdpRollupRefreshRule`, never computed in the request, so it cannot hit API Gateway's 29-second timeout.

**Refresh Schedule:** EventBridge rule `FleetAdpRollupRefreshRule` <!-- verify: grep -n "FleetAdpRollupRefreshRule" deployment/stacks/ui_stack.py | head -1 --> triggers every hour (rate = 60 minutes) with zero retries. The Lambda has a 900-second timeout to complete 4 concurrent Athena queries and poll them at 4-second intervals. The artifact is written to `{ATHENA_OUTPUT_LOC}_cache/adp-lifecycle-rollup-v1.json` with a `computedAt` timestamp.

**Artifact freshness:** The Lambda reads the rollup once per `/lifecycle` request. If it can't be used, `population` is `null` and `populationUnavailable.reason` is `not_computed` (no object), `stale` (26 hours old or more; `lastComputedAt` is its time), `read_failed` (S3 read error other than a missing object; check the FI Lambda role's `s3:GetObject` on the `_cache/` prefix and the Lambda log line `population read failed`) or `unexpected_shape` (bad JSON, `computedAt` or field types). The fleet block still returns 200. To check the rollup directly: `aws s3api head-object --bucket <bucket> --key <prefix>_cache/adp-lifecycle-rollup-v1.json --region us-east-1`, with bucket and prefix from the Lambda's `ATHENA_OUTPUT_LOC`.

**Parameters:** The window is configured via `FI_LIFECYCLE_WINDOW_MONTHS` (shared with CMS-fleet lifecycle). The default is 36 months.

**Assumptions:** The rollup uses a 60,000 USD purchase price (ADP provides no vehicle price) and 120-month straight-line depreciation. These are returned in `population.assumptions`.

**Alarms.** Each rollup run prints one embedded-metric record (namespace `CMS/FleetIntelligence`, dimension `Stage=<stage>`; `AdpRollupRefreshSucceeded` and `AdpRollupRefreshFailed`, 1/0). Two alarms in `cms-<stage>-ui` read it and send ALARM and OK to the same `cms-<stage>-ui-security-operators` topic as the lifecycle alarms above <!-- verify: grep -n "fi-adp-rollup-refresh-failing\|fi-adp-rollup-views-stale" deployment/stacks/ui_stack.py -->:

| Alarm | Fires when | What it means |
|---|---|---|
| `…-fi-adp-rollup-refresh-failing` | 2 or more failed runs in 3 hours | Search the FI Lambda log for `adp_rollup refresh failed` (by exception type). `/lifecycle` keeps serving the last rollup until it is 26 hours old, then `population` is `null` with reason `stale`. |
| `…-fi-adp-rollup-views-stale` | no successful run in 3 hours (reads `FILL(m, 0)`, so a run that writes no record counts) | Failing, timing out or not running (check `FleetAdpRollupRefreshRule` is enabled). |

<!-- verify: grep -n "^ADP_ROLLUP_MAX_AGE_SECONDS" services/fleet_intelligence/adp_rollup.py -->

---

### Troubleshooting

**Every Lifecycle and cost-per-mile request answers 503 and the refresh logs `lifecycle cache refresh failed: AthenaCursorError`:**
- Check ADP-side Lake Formation grants (above) are present and correct.
- Verify `ATHENA_WORKGROUP` name matches the actual workgroup in the ADP account.
- Confirm the CMS Lambda execution role ARN matches `ADP_CMS_CONSUMER_ROLE_ARN` passed to ADP deployment.

**`KeyError`, or `... environment variable is not set`, in a request or refresh:**
- Verify every key in `_EXPECTED_FI_ENV_KEYS` is set on the Lambda function (see verification query above).
- Re-deploy with `make phase1 DEPLOYMENT_STAGE=<stage>` from `deployment/`. Don't run a bare `cdk deploy cms-<stage>-ui`: it drops the Federate, WAF and custom-domain context phase1 passes.

**Fleet-scoped queries return empty list but portal-wide queries work:**
- Verify the requested `fleet_id` exists in `cms-{stage}-storage-vehicles` table. A fleet that has no cost rows in the last refresh is not listed in the views' `manifest.json` and returns an empty result.
- Check that at least one vehicle in that fleet has a `vin` attribute (required for Athena join).

---

## OEM1 Staging Deploy

Deploy the OEM1 gRPC streaming connector to staging for end-to-end telemetry ingestion from real OEM1 vehicles.

### Prerequisites

Before starting the deploy, verify:
1. **SSM parameter `/cms/staging/connectors/oem1/flow`** is populated with the staging flow UUID provided by OEM1 operations.
2. **AWS Secrets Manager secret `cms-staging-connector-oem1-credentials`** (us-west-2) contains `client_id`, `client_secret`, `token_endpoint`, and `resource_id`.
3. **OEM1-side IAM grants** are in place on the customer's resources: `feed-reader` scope on the flow URI; access to Enrollment Status, vehicleData, and vehicleState API endpoints.
4. **≥ 5 real OEM1 vehicles** are actively producing telemetry on the staging flow.
5. **Sandbox vs. Production Feed endpoint** is confirmed with OEM1 (typically `api.` for sandbox, `feed.` for production). Set via `OEM1_FEED_HOST` environment variable on the connector ECS task.

### Deploy Commands

All commands run from the `deployment/` directory with `DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 AWS_PROFILE=default`:

```bash
cd ~/connected-mobility-guidance-on-aws/deployment

# 1. Seed vehicles from OEM1 enrollment APIs
make seed-vehicles-oem1 DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 AWS_PROFILE=default

# 2. Seed the transform manifest to S3
make seed-manifest-oem1 DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 AWS_PROFILE=default

# 3. Deploy the connector ECS service and run post-deploy smoke test
make deploy-connector-oem1 DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 AWS_PROFILE=default
```

### Expected Outcome

After successful deployment:
1. **Connector ECS service** (`cms-staging-oem1-connector`) enters `RUNNING` state with 1 task.
2. **CloudWatch dashboard** `cms-staging-oem1-connector` is populated with metrics:
   - Messages per minute by shard
   - Parse/transform error rates
   - Message age (modem timestamp vs. ingestion)
   - Token refresh count
   - GetFlow last-received age
3. **Canonical OEM1 messages** appear on MSK topic `cms-telemetry-preprocessed` with `oem_source=oem1` within 5 minutes of connector startup.
4. **Vehicles appear in DynamoDB** table `cms-staging-storage-vehicles` with `oem_source=oem1` and `last_seen_at` timestamps.

### Smoke Test

The post-deploy smoke test (embedded in `deploy_connector_oem1.sh`) performs:
- 60-second CloudWatch log tail on `cms-staging-oem1-connector` log group
- Exit code 1 if any line contains `ERROR` or `Traceback`
- Exit code 0 if clean

```bash
# Manual smoke test after deploy
aws logs tail /aws/ecs/cms-staging-oem1-connector --since 1m --follow \
  --log-stream-names $(aws ecs list-tasks --cluster cms-staging --service-name cms-staging-oem1-connector --region us-west-2 --query 'taskArns[0]' --output text | awk -F'/' '{print $NF}')
```

### Tear-Down

To remove the OEM1 connector stack from staging (destructive):

```bash
cd ~/connected-mobility-guidance-on-aws/deployment
cdk destroy ConnectorStack --force
```

To optionally clean up test vehicles from the DynamoDB table (CAUTION — will delete all OEM1 vehicles):

```bash
aws dynamodb scan \
  --table-name cms-staging-storage-vehicles \
  --filter-expression "oem_source = :s" \
  --expression-attribute-values '{":s":{"S":"oem1"}}' \
  --projection-expression "vehicleId" \
  --region us-west-2 \
  --query 'Items[].vehicleId.S' \
  --output text | \
xargs -I {} aws dynamodb delete-item \
  --table-name cms-staging-storage-vehicles \
  --key "{\"vehicleId\":{\"S\":\"{}\"}}" \
  --region us-west-2
```

### Troubleshooting

| Symptom | Likely Cause | Fix |
|---------|-------------|-----|
| Connector task crashes with `401 Unauthorized` | Token supplier failed to authenticate with OEM1 | Verify secret `cms-staging-connector-oem1-credentials` in Secrets Manager is correct and token endpoint is reachable |
| Connector task crashes with `UNAVAILABLE` on `GetFlow` | Connector cannot reach OEM1 feed service | Verify VPC routing and security groups allow egress to OEM1 endpoint; confirm `OEM1_FEED_HOST` env var is correct |
| Connector task crashes with `UnknownTopicOrPartitionException` | MSK topic `cms-telemetry-oem` does not exist | Run `make configure-msk-topics DEPLOYMENT_STAGE=staging` to create the topic (pre-existing staging infrastructure gap; see portfolio backlog "OEM Flink topic gap") |
| Zero messages on `cms-telemetry-preprocessed` after 5 minutes | No OEM1 vehicles producing data on the flow; or connector not consuming from flow | Verify ≥5 vehicles on OEM1 staging flow; verify flow UUID in SSM parameter matches OEM1 value |

## Simulation & DTC Injection

> **What a "Clear DTC" now means, and which injection route is sanctioned.**
> Changed by spec `2026-09-29-dtc-clear-and-injection-truth-model`, committed and
> unit-verified; staging exercise pending. Read this before clearing or injecting anything.
>
> **1. `faultState` on the vehicle's DDB item is the simulated vehicle's source of
> truth,** and `PresenceLoop.reconcile_fault_state()` re-asserts it onto the CAN bus on
> **every idle tick**. A clear that only asks the ECU is undone seconds later. This is
> why a clear must revoke `faultState`, and it now does.
>
> **2. A clear's meaning changed.** It is no longer "the ECU says it cleared". It is
> *the platform revoked the fault and recorded who attested that the repair is
> complete*. The attestation is written onto the `dtc-history` row (`clearedBy`,
> `clearedAttestation`) from the Cognito-derived caller identity at issue time — not
> from anything the vehicle echoes back.
>
> **3. `PUT /api/simulation/vehicle/{vehicleId}/faults` is the ONLY sanctioned
> injection route.** A row written straight into `cms-{stage}-storage-dtc-history`
> produces a DTC **the vehicle has never heard of**, which no vehicle-side clear can
> ever clear — that is the exact class of stuck row this spec was opened to fix.
> `deployment/scripts/force_event.py` now uses `/faults`; its direct-DDB path survives
> only behind `--backfill-direct-ddb` for backfills and migrations.
>
> **4. A clear is ECU-scoped, not code-scoped.** UDS service 0x14
> (ClearDiagnosticInformation) wipes the addressed ECU's **entire** DTC memory, and the
> UI sends an ECU with no DTC code. So clearing `ECU_ENGINE` revokes every code on
> `ECU_ENGINE`; codes on other ECUs are untouched.
>
> **5. OEM1 / cloud-telemetry vehicles get no clear affordance at all.** Their DTC
> status is owned by the OEM feed and applied by the Flink `MaintenanceProcessor`'s
> state machine, which carries fence logic assuming sole ownership of the
> ACTIVE→CLEARED transition. The UI omits the button rather than disabling it — a
> disabled button still implies the operation exists. The row states that status
> follows the OEM feed.
>
> **6. Expect this and do not treat it as a bug:** clearing a **table-only** ACTIVE row
> — one with no counterpart in the vehicle's `faultState` — reports `SUCCEEDED` while
> the row stays `ACTIVE` on the vehicle path. There was nothing on the vehicle to
> revoke. Those rows are the population
> `deployment/scripts/audit_dtc_active_rows.py` classifies and
> `clear_stale_dtc_rows.py` remediates.
>
> **7. A clear completes the code's open maintenance alerts** (spec
> `2026-11-12-dtc-clear-completes-alert`). After its row writes, "Mark cleared"
> (`PATCH /api/v1/vehicles/{id}/dtcs/{dtcId}`, also when it answers `idempotent`) and the
> remote clear (the response handler, per code it marks) set that vehicle's alerts in
> `cms-{stage}-storage-maintenance-alerts` with the same `dtcCode`, status `OPEN`,
> `SCHEDULED` or `IN_PROGRESS`, and `timestamp` at or before the clear, to `COMPLETED`
> (status + `updatedAt`, like the alert PATCH route). `DmsAlertPublisher` forwards that,
> so DMS stops attaching the code to owner bookings. A row-write failure leaves the
> alerts alone; an alert failure never fails the clear: the PATCH answers 200 with
> `alertsCompleted` and `alertCompletionErrors`, and both writers log
> `DTC_CLEAR_ALERT_COMPLETION_FAILED` (a second "Mark cleared" retries).
>
> **8. The ops scripts follow the same rule, and failures alarm** (spec
> `2026-11-12-alert-completion-followons`). On `--apply`, `clear_stale_dtc_rows.py`,
> `clear_false_coolant_dtcs.py` and `force_event.py --clear` complete a code's open alerts
> after their row writes, but only when no row of that code is still active on the vehicle
> (they clear a subset of a code's rows, so a code they leave active keeps its alert open;
> the output names it `alerts-kept`). Dry runs touch no alert, a write run without the alerts
> table is refused, and an alert error exits 1. `force_event.py` refuses `--clear --dry-run`.
> Each failed completion in main_api or the response handler also prints a CloudWatch EMF
> record (`CMS/DtcClear` / `AlertCompletionFailed`, dimension `Stage`); alarm
> `cms-{stage}-dtc-clear-alert-completion-failed` (in `cms-{stage}-commands`) notifies
> `cms-{stage}-simulation-alarms` on one in 5 minutes. A clear written by hand, or by
> Flink's own auto-resolve, still leaves the alert open: complete it with
> `PATCH /api/v1/maintenance-alerts/{alertId}`. (`_approve_dtc_action_followups` in main_api
> has had no caller since the VFO teardown and clears nothing.)
>
> **Known inconsistency:** the `/faults` 200 response still returns a `clearGuidance`
> string describing the old manual workflow (*"Do NOT clear the UI row while the fault
> is still injected — it will resurrect on the next FWE poll"*). That advice is
> obsolete: a clear now revokes `faultState`, so it does not resurrect. The text lives
> in the simulation Lambda and was deliberately left alone — changing it is a
> simulation-side edit this spec's § Non-goals excludes. Disregard the field.
>
> **Remediation tooling** (built, and run only with an explicit flag):
> - `audit_dtc_active_rows.py --stage staging` — read-only; classifies every ACTIVE row
>   as `REINJECT` / `CLEAR_STALE` / `ORPHAN` / `KEEP` and reconciles to the row count.
> - `clear_stale_dtc_rows.py --stage staging --region us-west-2 --older-than-days N
>   --max-rows M --verdict ORPHAN` (all required; `--verdict` repeatable, `ORPHAN` or
>   `CLEAR_STALE`) — **dry-run by default**; `--apply` required. Refuses rows on
>   cloud-classified vehicles (unless `--include-oem1`), on vehicles it can't classify, and
>   any row whose vehicle holds a live `faultState`. `UpdateItem` only, never `DeleteItem`.
>   On `--apply` it completes a code's open alerts when no row of the code stays active
>   (point 8).
> - `reinject_demo_dtcs.py` — re-injects a curated FWE-class set through `/faults`.

The simulation stack provides two surfaces for testing DTC collection on a parked vehicle:

### Trip Simulator campaign attachment (`2026-09-01-cms-campaign-follows-enrollment`)

Every vehicle-telemetry (onboard) vehicle must carry a `RUNNING` FleetWise campaign row in `cms-{stage}-campaigns` (with `targetArn=vehicle:{vin}`) before the Trip Simulator will run against it. Absent one, `POST /api/simulation/start` returns 400 with an actionable message pointing the operator at the recovery paths below.

**Attachment paths, in order of preference:**
1. **At create time (recommended)** — the Create Vehicle wizard exposes an optional "FleetWise campaign" dropdown. Selecting a template writes the per-vehicle campaign row inline in the 201 response from `POST /api/v1/vehicles`. Idempotent via `campaignId=f"{template}-{vin}"` + `attribute_not_exists`.
2. **Retroactively via operator override** — `python3 deployment/scripts/deploy_vehicle_campaign.py --vehicle-name <thingName> --template <templateRef>` writes the same campaign row on-demand for pre-existing vehicles or vehicles whose FWE `VEHICLE_NAME` disagrees with the cert's `thingName` (e.g. `MRDCW01H8PC00V7RD`). Preserved as-is post spec ship; the docstring documents this scope.

**Cloud-telemetry vehicles skip the gate entirely** — they don't use FleetWise campaigns, and `hasCampaign` in the vehicle-detail projection is always `false` by construction.

**Detection**: the vehicle-detail view surfaces `hasCampaign: false && classification: 'onboard'` as a warning banner reading *"This vehicle has no active FleetWise campaign. Telemetry will not be collected..."* — attach a campaign before running any simulation against that vehicle.

### Parked Vehicle Fault Injection (`/api/simulation/vehicle/{vehicleId}/faults`)

Inject and clear diagnostic trouble codes (DTCs) on a parked FleetWise Edge vehicle without running a trip simulator.

**Endpoint pair:**
- `PUT /api/simulation/vehicle/{vehicleId}/faults` — Set faults
- `GET /api/simulation/vehicle/{vehicleId}/faults` — Retrieve current state and injectable set

**Request body (PUT)**:
```json
{
  "maintenance_scenarios": [
    "maintenance.catalyst_efficiency_low",
    "maintenance.brake_system_fault"
  ]
}
```

**Response (PUT 200 OK)**:
```json
{
  "success": true,
  "ecus": {
    "2": {"req": "0x7E1", "resp": "0x7E9", "dtcs": ["P0420"]},
    "1": {"req": "0x7E0", "resp": "0x7E8", "dtcs": ["C0035"]}
  },
  "appliesWithinSeconds": 160,
  "clearGuidance": "..."
}
```

**Response when the sidecar hasn't heartbeated in the last 3 min (PUT 200 OK)**: the vehicle's FleetWise agent is
stopped, or the car is on a trip. `faultState` is still written, but nothing is promised:
`"appliesWithinSeconds": null, "pending": "no-recent-heartbeat", "pendingMessage": "..."`. Start the vehicle's agent
(vehicle-scoped `/simulation/agent/start`) or wait for the trip to end. Details: `docs/FWE_UDS_DTC.md`.

**What it does:**
1. Validates event IDs against the event catalog and resolves them to ECUs via SAE prefix derivation (P→ECU2, C→ECU1, U→ECU5, B→ECU9, with 8-entry exception table for non-default subsystems).
2. Writes a `faultState` attribute to the vehicle's DDB record with the ECU map.
3. On the next idle tick (~9–10 s), the presence loop reconciles the UDS responder: if the map changed, the old responder is terminated and a new one spawned; if empty, the responder is terminated and stays stopped.
4. FWE fires `DTC_QUERY` on the 9 ECUs in turn (standing `uds-dtc-polling-<vin>` campaign, 30 s); each silent ECU
   costs a 10 s ISO-TP timeout, so one ECU is revisited every ~110 s.
5. Within `appliesWithinSeconds` (160 s for the template), a `source=fwe-uds-dtc` row appears in
   `cms-{stage}-storage-dtc-history` with `status=ACTIVE`.

**Prerequisites:**
- Vehicle must have a **standing campaign** `uds-dtc-polling-<vin>` in `RUNNING` state (assign via Campaigns tab using template `uds-dtc-polling`)
- Vehicle must be FWE-class (not MQTT-Direct); returns 400 otherwise
- Vehicle's FWE agent task must be running

**Clearing Faults (two-step, order-dependent):**
1. **Bus clear**: `PUT /faults []` with empty list → responder terminates → ECU stops answering → `occurrenceCount` stops advancing (one poll cycle, ~2-3 min)
2. **Record clear**: Wait ~3 min, then click "Mark Cleared" in UI → sets `clearedDate` / `clearedBy`, removes `activeCode` from GSI

If you mark cleared while the ECU still reports, the next poll resurrects a new ACTIVE row. The correct order is enforced by the response's `clearGuidance` field.

**EC2 Instance Capacity:**
- Responder subprocess: ~31–36 MiB RSS (measured on local development)
- Sidecar memory limit: 256 MiB hard / 128 MiB soft
- Combined parent + responder: ~70–95 MiB estimated, well within limits

**SIM_IMAGE_MODE requirement:**
Resolved as of `cms-sim-service:v0.2.9` (published 2026-08-19 from commit `a918ce35`). Published mode — the default — now carries the sidecar-side presence-loop reconciler (`ensure_uds_responder`), so no override is needed:
```bash
make deploy-simulation DEPLOYMENT_STAGE=staging
```
Previously this required `SIM_IMAGE_MODE=asset` because published mode shipped `cms-sim-service:v0.2.6` / `v0.2.8`, both of which predated the reconciler. That same staleness is what broke the `vehicle-ecu` presence loop — see `issues/2026-08-19-cms-vehicle-ecu-presence-not-resident/`. A synth-time guard now fails closed instead of silently deploying a stale image; see § *Simulation deployment → Published-image provenance guard*.

**Fleet Authorization & Deployment Notes (2026-08-31):**

As of 2026-08-31, the simulation Lambda enforces fleet-scoped authorization on all 12 routes. When deploying the updated sim stack, verify three requirements:

1. **New IAM grant**: The sim Lambda role now requires `dynamodb:Query` permission on the `vehicleId-index` GSI of the fleet enrollment table. This is added automatically by the CDK stack (`FLEET_ENROLLMENT_TABLE_NAME` env var + IAM policy statement in `simulation_stack.py`). Verify post-deploy:
   ```bash
   aws lambda get-function-configuration --function-name cms-staging-simulation-SimulationApiFunction-<hash> \
     --region us-west-2 --query 'Environment.Variables.FLEET_ENROLLMENT_TABLE_NAME'
   # expected output: cms-staging-storage-fleet-enrollment (or similar, varies by region)
   ```

2. **Environment variable**: `FLEET_ENROLLMENT_TABLE_NAME` must be set on the Lambda. It is set by the CDK stack from the storage-stack export. If the deploy output does not include this env var, the authorization gates will fail at runtime with "table not found."

3. **SIM_IMAGE_ALLOW_STALE gotcha**: If **only** the Lambda handler code changed (not the ECS simulator image), the ECS image may be flagged as stale by the provisioner guard. To force a redeployment when the handler is the only change:
   ```bash
   make deploy-simulation DEPLOYMENT_STAGE=staging SIM_IMAGE_ALLOW_STALE=1
   ```
   This bypasses the staleness check and redeploys the Lambda's new authorization code. Without this flag, a `make deploy-simulation` that sees the existing image still in use may skip the image, leaving old handler code running.

4. **`regenerate-runtime-config` may fail at the end — usually harmlessly.** The target's
   final step refuses to run when `COGNITO_DOMAIN` is unset, because writing an empty
   `cognitoDomain` would silently remove the Federate login button
   (`issues/2026-09-14-regenerate-runtime-config-strips-cognito-domain/`). The Makefile
   treats it as a warning and still exits 0, so **the deploy itself succeeded.**

   Decide whether it mattered rather than assuming either way: it only matters if the
   simulation API endpoint actually changed. Compare the live config against the stack
   output — the live file, not the local one:

   ```bash
   aws cloudformation describe-stacks --stack-name cms-staging-simulation --region us-west-2 \
     --query "Stacks[0].Outputs[?contains(OutputKey,'ndpoint')].OutputValue | [0]" --output text
   curl -s "https://$UI_CUSTOM_DOMAIN/runtimeConfig.json" | python3 -m json.tool | grep simulationApiEndpoint
   ```

   If they match, nothing is owed. If they differ:
   `source deployment/config/staging.env && make regenerate-runtime-config DEPLOYMENT_STAGE=staging`.

   > **Known trap.** `modules/cms_ui/source/frontend/public/runtimeConfig.json` is a
   > *generated* artifact and is currently stale — as of 2026-09-20 it names a
   > **us-east-1** `simulationApiEndpoint` while staging runs in **us-west-2**. The
   > deployed config is correct; the local file is not. A UI deploy that ships that file
   > without regenerating it would push a wrong-region endpoint. Regenerate before any UI
   > deploy rather than trusting the checked-in copy.

**Post-deploy verification (authorization changes):**

A green deploy is not evidence the guard works. Exercise the refusal against the live
endpoint, and assert **which** refusal fires — a scoping check and a fail-closed guard
both return 403, so a bare status assertion cannot tell them apart:

```bash
# fleet-operator token WITH a non-empty custom:fleetIds, or "Caller has no fleet
# assignments" masks the guard under test and the check passes for the wrong reason.
API=$(aws cloudformation describe-stacks --stack-name cms-staging-simulation --region us-west-2 \
  --query "Stacks[0].Outputs[?contains(OutputKey,'ndpoint')].OutputValue | [0]" --output text)
curl -s -X POST -H "Authorization: Bearer $TOK" -H 'Content-Type: application/json' \
  -d '{}' "${API}api/simulation/start"
# expect 403 "vehicles must be a non-empty list of vehicleIds for this route."

# anti-vacuity: a resolvable vehicleId in ANOTHER fleet must produce a DIFFERENT 403
# ("Caller not authorized for fleet of vehicle(s): [...]"), proving the guard is
# specific rather than refusing everything.
```

<!-- verify: grep -n 'require_resolved_vehicle_ids' services/simulation/lambda/simulation_lambda.py -->

**FWE Smoke-Gate Validation:**
After injection, verify the agent remains responsive:
```bash
# Check agentConnected AND telemetry freshness, never just task count
aws ecs describe-container-instances \
  --cluster cms-staging-simulation \
  --region us-west-2 \
  --query 'containerInstances[?agentConnected==`true`].{
    agentConnected,
    ec2InstanceId,
    runningCount: runningTasksCount}'
```

**Detailed ops guide:** See `docs/FWE_UDS_DTC.md` § *Parked Vehicle — Injection and Clearing*.

---

## Vehicle Certificates

Spec `2026-10-03-cms-iot-key-delivery`. How a simulated vehicle's IoT certificate and private key
are stored, how they reach its FleetWise Edge agent, and how to migrate and rotate them.

> **Real vehicles should not work this way.** A real vehicle should generate its key on the device
> and get a certificate from a CSR (or AWS IoT fleet provisioning), so the private key never leaves
> the vehicle. The simulator is the only place this accelerator holds device keys server-side.

**Where keys live**

- One AWS Secrets Manager secret per vehicle, `cms/{stage}/vehicle-cert/{vehicleId}`, encrypted
  with the AWS-managed `aws/secretsmanager` key. The secret is JSON with `certificateId`,
  `certificatePem` and `privateKey`.
- The `cms-{stage}-storage-vehicle-certificates` row holds metadata only: `certificateId`,
  `certificateArn`, `certSecretArn` and `certSecretCertificateId` (the certificate the secret
  holds). It carries no PEM fields.
- **Writer:** `main_api` creates and updates the secret when a vehicle is created
  (`CreateSecret`, `PutSecretValue`, `DescribeSecret`, `TagResource` on
  `cms/{stage}/vehicle-cert/*`; no `GetSecretValue`).
- **Reader:** the `cms-{stage}-fwe-agent` task role, `cms-{stage}-simulation-worker-task-role-{region}`,
  has `GetSecretValue` on that prefix only. The AWS-managed `ReadOnlyAccess` policy does not
  include `secretsmanager:GetSecretValue`.

**How the key reaches the agent**

1. The simulation API launcher (`POST /api/simulation/start`, `POST /api/simulation/agent/start`)
   reads the row's metadata, never its key. If the row has no `certSecretArn`, or
   `certSecretCertificateId` differs from `certificateId`, it returns 409
   `certificate_store_out_of_sync` and starts nothing.
2. The task's `cert-init` container (non-essential, starts first) gets `CERT_SECRET_ARN` and
   `EXPECTED_CERTIFICATE_ID` as overrides. No key material is in the task's launch parameters.
   It reads the secret, refuses a secret holding a different certificate, and writes the
   certificate and key (mode 0600) to the task's `vehicle-cert` volume at
   `/run/cms-vehicle-cert`.
3. `fwe-agent` and `vehicle-ecu` mount that volume read-only and start only after `cert-init`
   exits 0 (`SUCCESS` dependency). If `cert-init` fails, the task stops with `TaskFailedToStart`
   and neither starts.

The volume is a task-scoped `local` Docker volume, not tmpfs: Docker unmounts and empties a tmpfs
volume when `cert-init` exits, before its dependents start. So the key sits on the container
instance's disk for the task's lifetime and is removed with the task.

**Migrate plaintext rows into secrets** (`migrate_vehicle_cert_secrets.py`)

Needed once per stage, and after anything that writes key material into the row (for example a
`revin_iot.py` re-mint). Run after both `main_api` and `make deploy-simulation` are deployed, and
not while `rotate_vehicle_certs.py` is running.

```bash
cd ~/connected-mobility-guidance-on-aws/deployment/scripts
PY=../.venv/bin/python
ACCT=$(aws sts get-caller-identity --query Account --output text)

# 1. Dry run: lists the rows copy would write (rows already in sync are skipped)
$PY migrate_vehicle_cert_secrets.py --stage staging --phase copy

# 2. Write each row's key into its secret (new AWSCURRENT version) and set
#    certSecretArn + certSecretCertificateId on the row
$PY migrate_vehicle_cert_secrets.py --stage staging --phase copy --account-id "$ACCT" --apply

# 3. Remove the plaintext fields, only where the secret holds the row's certificate
$PY migrate_vehicle_cert_secrets.py --stage staging --phase scrub --account-id "$ACCT" --apply

# 4. Must exit 0: 0 rows with plaintext, 0 missing certSecretArn, 0 out of sync
$PY migrate_vehicle_cert_secrets.py --stage staging --phase verify
```

Rows with `pending*` fields (a re-mint in progress) are skipped by `copy` and `scrub`; finish the
re-mint, then start again at step 1. Exit codes: `0` success (for `verify`, the first three
counts are zero); `1` `verify` found plaintext, a missing `certSecretArn` or an out-of-sync row;
`2` argument error or `--account-id` mismatch. All phases are idempotent.

**Remediating `certificate_store_out_of_sync`:** run steps 1–4 above for the stage. Nothing else
is needed; the next launch of that vehicle reads the new secret.

**Rotate certificates** (`rotate_vehicle_certs.py`)

```bash
# Read-only: each row's state (fresh / in-flight / in-flight-legacy / done), refusals, and any
# superseded or outside-table certificate
$PY rotate_vehicle_certs.py --stage staging --phase plan

# For each vehicle: record the certificate being rotated out (rotationOldCertificateArn), mint a
# new certificate, write a new secret version, attach it to the same thing (EXCLUSIVE_THING) with
# CMS-Vehicle-IoT-Policy-Scoped, update the row, require that the new certificate holds only the
# scoped policy, run TestAuthorization, restart the vehicle's agent if one is RUNNING, then mark
# the row rotationVerifiedAt
$PY rotate_vehicle_certs.py --stage staging --phase rotate --account-id "$ACCT" --apply

# Only after the restarted agents are seen connected: detach the old (and superseded)
# certificates from their thing and policies and set them INACTIVE (rows without
# rotationVerifiedAt are refused)
$PY rotate_vehicle_certs.py --stage staging --phase retire --account-id "$ACCT" --apply

# Delete the INACTIVE retired certificates
$PY rotate_vehicle_certs.py --stage staging --phase delete --account-id "$ACCT" --apply
```

- `rotate` refuses rows with plaintext, `pending*` or out-of-sync fields, and rows with a re-VIN
  in progress (`oldCertificateArn` belongs to `revin_iot.py`; rotation never writes it). A re-run
  resumes where a vehicle stopped. Vehicles with no running agent are not started; they pick up
  the new certificate at their next launch.
- `retire` and `delete` never touch the row's live certificate. `delete` refuses any certificate
  that is not INACTIVE and skips one already deleted.
- Exit codes: `0` success; `1` one or more vehicles failed (details on stderr); `2` argument error,
  `--account-id` mismatch, or (for `delete`) a refused certificate.
- After `delete`, `rotationOldCertificateArn` and `rotationVerifiedAt` stay on the row, so a later
  rotation reports every row as already rotated until they are cleared.

---

## Discover Phase: Retail Lead Capture + Shopping Guidance

The Discover phase introduces a voice-first entry into the Buy flow on MeridianMotorsCompanion, with catalog-grounded shopping guidance, lead capture, and a natural handoff to the configurator. This section documents deployment of the new backend infrastructure (the `vsa-acquire-leads` DDB table, KB source category, and env-var wiring).

### Architecture Overview

Discover is a standalone entry point to the Buy journey, implemented as a DiscoverFlow in the iOS app. It reads from the existing `vsa-acquire-catalog` DDB table and Bedrock KB (`vehicle_shopping_guide` source category), and writes lead records to the new `vsa-acquire-leads` table. The AgentCore text runtime (`vsa_supervisor_text_staging`) powers voice and narration via the `/assistant/chat` endpoint reused from the CMS web UI.

**New tables and resources:**
- `vsa-acquire-leads` DDB table: stores lead contact info + consent records + STAR envelope with discovered preferences
- `vehicle_shopping_guide` KB source category: 10 docs grounding Discover-phase catalog-query, catalog-compare, and offers-lookup tools
- Environment variables: `VSA_DISCOVER_KB_SOURCE_CATEGORY`, `VSA_DISCOVER_GUARDRAILS_ID`, `VSA_ACQUIRE_LEADS_TABLE`

**Shared resources (existing):**
- `vsa-acquire-catalog` DDB table (pre-seeded by Acquire phase)
- `vehicle_manufacturing` KB source category (12 docs, renamed from a former vehicle-type-specific category)
- AgentCore text runtime: `vsa_supervisor_text_staging` (existing infrastructure)

### Prerequisites

Before deploying Discover, verify:
1. The Acquire phase is deployed: `vsa-acquire-catalog` and `vsa-acquire-orders` tables exist in DynamoDB
2. The Meridian KB corpus is ingested into ADP staging KB (`YULHRAUMNU`, us-east-1):
   - `vehicle_manufacturing` source category (12 docs) — ingested by the closed `2026-07-31-zone2-meridian-kb-corpus` spec
   - `vehicle_shopping_guide` source category (10 docs) — ingested after this spec's Group 3 Task 3

### CDK Synth Diff

The `vsa-acquire-stack` remains unchanged from the Acquire phase (it created both `vsa-acquire-orders` and `vsa-acquire-leads`). Verify:

```bash
cd deployment && npx cdk synth vsa-staging-acquire 2>&1 | grep -c "AWS::DynamoDB::Table"
# expected: 3 (catalog, orders, leads)

npx cdk synth vsa-staging-acquire 2>&1 | grep "LogicalId.*AcquireLeads"
# expected: at least one match showing vsa-acquire-leads table definition
```

### Seed Procedure: `vehicle_shopping_guide` KB Source Category

After deploying the CDK stack, seed the new `vehicle_shopping_guide` source category into the Bedrock KB:

```bash
cd deployment

# 1. Verify the KB staging S3 lake location
aws s3 ls s3://adp-staging-foundation-lake-<account-id>-us-east-1/knowledge/vehicle_knowledge_base/sources/ \
  --region us-east-1 | grep -E vehicle-shopping-guide

# expected: if empty, the corpus has not been ingested yet (proceed to step 2)
# if "vehicle-shopping-guide/" is listed, ingestion is complete (skip to env-var wiring)

# 2. Upload the corpus and start an ingestion job. There is no wrapper script —
#    run the two AWS commands directly from the CVX repo, which owns the corpus.
#    Note the deliberate convention: S3 prefixes are HYPHENATED, source_category
#    values are UNDERSCORED. Retrieval filters on the sidecar value, not the prefix.
cd ../guidance-for-connected-vehicle-experience-on-aws

B=adp-staging-foundation-lake-$(aws sts get-caller-identity --query Account --output text)-us-east-1
P=knowledge/vehicle_knowledge_base/sources

# Use `cp --recursive`, never `sync --delete` — the same prefix holds other
# categories that must survive untouched.
aws s3 cp corpora/vehicle_shopping_guide/ "s3://$B/$P/vehicle-shopping-guide/" \
  --recursive --region us-east-1 \
  --exclude "*" --include "*.md" --include "*.md.metadata.json"

aws bedrock-agent start-ingestion-job \
  --knowledge-base-id YULHRAUMNU --data-source-id QZL8HLXQ1H \
  --region us-east-1 --description "vehicle_shopping_guide ingest"

# Poll until COMPLETE, then confirm numberOfDocumentsFailed == 0:
aws bedrock-agent get-ingestion-job \
  --knowledge-base-id YULHRAUMNU --data-source-id QZL8HLXQ1H \
  --ingestion-job-id <job-id> --region us-east-1 \
  --query 'ingestionJob.{status:status,stats:statistics}'
```

**The AOSS index lags ingestion COMPLETE by roughly 50–90 seconds.** Wait ≥90s
before smoke-testing, or a retrieve immediately after will return nothing and
produce a false failure.

**Note on corpus retirement**: The `vehicle_shopping_guide` corpus replaces the deprecated `bike_shopping_guide` corpus (10 two-wheeler docs, retired by this spec's Group 3). The `auto_manufacturing` corpus was renamed to `vehicle_manufacturing` in the same update. If you see references to those deprecated categories in your logs, verify your KB data source is pointing to the current staging lake bucket and re-run the ingestion script above.

### Environment Variable Wiring: `agentcore configure` + `agentcore deploy`

The AgentCore runtime uses three new environment variables for Discover grounding:

| Variable | Value | Purpose |
|----------|-------|---------|
| `VSA_DISCOVER_KB_SOURCE_CATEGORY` | `vehicle_shopping_guide` | Scope KB retrievals in Discover phase to shopping-guide docs only |
| `VSA_ACQUIRE_KB_SOURCE_CATEGORY` | `vehicle_manufacturing` | Scope KB retrievals in Order+Build phases (manufacturing_explain tool) |
| `VSA_DISCOVER_GUARDRAILS_ID` | `discover-offers-guardrails-v1` | Placeholder Bedrock Guardrails identifier for offers narration (policy authored in a follow-on spec) |
| `VSA_ACQUIRE_LEADS_TABLE` | `vsa-acquire-leads` | DDB table name for storing discovered leads |

Wire these when configuring and deploying the text runtime:

```bash
cd ~/guidance-for-connected-vehicle-experience-on-aws

# `agentcore configure` is a ONE-TIME local registration of the entrypoint; it
# does not take --env or --stage. Environment variables are supplied at deploy
# time, and the target runtime is selected with -a.
agentcore configure --entrypoint agents/supervisor/agentcore_app.py

# Deploy, threading the env vars. Repeat with -a vsa_supervisor_bidi_staging
# for the voice runtime.
agentcore deploy -a vsa_supervisor_text_staging --auto-update-on-conflict \
  --env VSA_DISCOVER_KB_SOURCE_CATEGORY=vehicle_shopping_guide \
  --env VSA_ACQUIRE_KB_SOURCE_CATEGORY=vehicle_manufacturing \
  --env VSA_DISCOVER_GUARDRAILS_ID=discover-offers-guardrails-v1 \
  --env VSA_ACQUIRE_LEADS_TABLE=vsa-staging-acquire-leads
```

Prefer the Makefile target below over hand-running these — it threads the full
env-var set to both runtimes and is the path Group 3 Task 3.4 updated.

**Makefile shorthand** (already wired in `Makefile`):
```bash
make deploy-staging  # wires all four env vars automatically
```

### Smoke Test: Discover Entry Point

Post-deploy, verify the Discover-phase tools are accessible via `/assistant/chat`:

```bash
# 1. Acquire a staging JWT for the fleet_driver persona
export JWT=$(aws cognito-idp initiate-auth \
  --auth-flow USER_PASSWORD_AUTH \
  --auth-parameters USERNAME=samantha.carter@example.com,PASSWORD=<demo-password> \
  --client-id <staging-ui-client-id> \
  --region us-west-2 \
  --query 'AuthenticationResult.IdToken' \
  --output text)

# 2. Query the catalog via the agent's catalog_query tool
curl -X POST https://<cvx-staging-api-endpoint>/assistant/chat \
  --header "Authorization: Bearer $JWT" \
  --header "Content-Type: application/json" \
  --data '{
    "message": "Help me pick a vehicle for daily commuting",
    "runtimeSessionId": "test-session-'$(uuidgen)'",
    "sessionId": "test-'$(uuidgen)'"
  }' \
  | jq '.assistantMessage | select(contains("commute") or contains("Compact") or contains("model"))'

# expected: agent narration mentioning vehicle categories or model suggestions,
# with inline catalog cards visible in a real iOS client
```

**Expected flow:**
1. User enters DiscoverFlow (Buy tab tap, anonymous or signed-in)
2. Agent narrates greeting from `AcquireConfig.discover.discoverGreeting` (configurable per tenant)
3. User voices a catalog query, agent calls `catalog_query()` tool
4. Tool returns top-3 matching models; agent narrates with inline cards
5. On convergence (CTA tap), agent calls `lead_capture()`, writes to `vsa-acquire-leads`, fires handoff to ConfiguratorFlow
6. ConfiguratorFlow opens with pre-selected category/model per the DiscoverHandoff STAR envelope

### Smoke Test: Offers & Disclosure

Verify the Discover-phase offers-lookup tool returns required disclosure text:

```bash
# 1. Query offers for a Meridian model
curl -X POST https://<cvx-staging-api-endpoint>/assistant/chat \
  --header "Authorization: Bearer $JWT" \
  --header "Content-Type: application/json" \
  --data '{
    "message": "Show me current offers on the Windrose",
    "runtimeSessionId": "test-session-'$(uuidgen)'",
    "sessionId": "test-'$(uuidgen)'"
  }' \
  | jq '.assistantMessage | select(contains("offer") or contains("$") or contains("deposit"))'

# expected: agent narration including required `disclosure_txt` verbatim
# (no paraphrase, no "or similar")
```

### Smoke Test: Lead Capture Idempotency

Verify lead-capture idempotency via DDB:

```bash
# 1. Capture a lead (POST /acquire/leads)
CONTACT_INFO='{"emailNormalized":"test@example.com","phoneE164":"+12025551234"}'
aws dynamodb query \
  --table-name vsa-acquire-leads \
  --index-name by-tenant-and-contact \
  --key-condition-expression "tenantId = :t AND begins_with(contactHash, :h)" \
  --expression-attribute-values '{
    ":t": {"S": "meridian"},
    ":h": {"S": "'$(echo -n "meridian.test@example.com.+12025551234" | sha256sum | cut -d' ' -f1)}'
  }' \
  --region us-west-2

# expected before capture: 0 items
# expected after capture: 1 item with leadId + envelope + createdAt

# 2. Tap "Let's build this" again (rapid duplicate)
# expected: same leadId returned (idempotent write via GSI lookup + ConditionExpression)
```

### Rollback

To revert Discover phase:

**Option A: Soft rollback** (leave infrastructure, flip env vars):
```bash
# There is NO corpus to roll back TO. The former two-wheeler shopping-guide
# corpus was deleted from the repo AND its S3 prefix was removed from the
# knowledge base (Group 3 Task 3.4, ingestion job TPFM87PFR3 deleted 34
# documents). Pointing this variable at the retired category would retrieve
# zero documents, which is worse than the current state.
#
# The only meaningful soft rollback is to re-deploy with the same category and
# let the Discover tools degrade to `{available: false}` if the KB is
# unreachable — the tools already handle that path.

agentcore deploy -a vsa_supervisor_text_staging --auto-update-on-conflict \
  --env VSA_DISCOVER_KB_SOURCE_CATEGORY=vehicle_shopping_guide
```

**Option B: Hard rollback** (remove infrastructure):
```bash
# Remove the vsa-acquire-leads table (destructive)
aws dynamodb delete-table \
  --table-name vsa-acquire-leads \
  --region us-west-2

# Verify it is gone
aws dynamodb list-tables --region us-west-2 | grep vsa-acquire-leads
# expected: no output
```

**Note**: Lead records (if any exist) are lost in Option B. Backup to S3 if needed before deletion.

---

## Iterating on the UI quickly (~30s loop)

For UI-only changes (label edits, component tweaks, mock-data adjustments),
use `make ui-quick-deploy` instead of the full CDK round-trip:

```bash
DEPLOYMENT_STAGE=staging make -C deployment ui-quick-deploy
```

This runs `yarn build` → `aws s3 sync` → `aws cloudfront create-invalidation`
in ~30 seconds. **Do not** use this for infrastructure changes (auth,
S3 bucket policies, CloudFront config) — those still require
`make staging-deploy`.

Pre-sync safety: the target greps `build/` for internal hostnames
(`<internal-corp-domains>` (configured in `.publish-secrets-scan.yml`))
and refuses to deploy if any are found. If the scan trips, the most
common cause is a polluted `.env.local` that crept into the build
environment — move dev-only env vars to `.env.development.local`
(Vite skips it for production builds).

Per-developer profile files (`public/runtimeConfig.<name>.json`, written by
`modules/cms_ui/source/frontend/switch-profile.sh`) never ship, whichever path deploys the
UI: `make build-ui` (and so `make phase1`) and `ui-quick-deploy` delete them from `build/`,
and the ui stack's `FrontendDeployment` excludes them from its asset
(`FRONTEND_ASSET_EXCLUDE` in `deployment/stacks/ui_stack.py`). The site serves only
`runtimeConfig.json`. Any other untracked file in `public/` still ships.
See `issues/2026-11-08-phase1-ships-per-developer-runtime-configs/`.

The target ends with `make verify-served-runtime-config`, which waits for the invalidation to
complete and fails the target when the served `runtimeConfig.json` lacks a key
`make regenerate-runtime-config` writes for the stage. `ui-quick-deploy` never rewrites that
file, so a failure there means an earlier deploy left it incomplete: run
`make regenerate-runtime-config`, then the check again.

### iOS demo app (MeridianMotorsCompanion): rebuild cadence

The iOS Simulator demo used by `docs/runbooks/ios-connect-demo.md` is
distributed as a prebuilt, unsigned `.app` bundle so presenters can
install and launch it without opening Xcode or configuring a signing
team. Two scripts under `clients/ios/scripts/`:

- `build_ios_simulator_app.sh` — developer runs this after any change
  to Swift source or `Staging.xcconfig`. Produces
  `clients/ios/build/MeridianMotorsCompanion-ios-sim-<version>-<date>-<sha>.app.zip`
  in ~30-90 s. No code signing required (Simulator builds are
  unsigned). Fully non-interactive.
- `install_ios_sim_demo_app.sh` — presenter runs this before each demo.
  Boots a simulator if none is booted, unpacks the newest `.app.zip`,
  installs via `xcrun simctl install`, launches via
  `xcrun simctl launch`. Under 5 s if the simulator is already booted.

Cadence: rebuild only when iOS source or `Staging.xcconfig` /
`Staging.local.xcconfig` changes. The zip is reusable across as many
demos as needed. Both scripts live under `clients/ios/scripts/` (which
is developer tooling, not part of the deployed guidance) and produce
artifacts under `clients/ios/build/` (gitignored). See
`docs/runbooks/ios-connect-demo.md` Step 2 for the presenter-facing
invocation.

**First-time setup on a fresh clone**: `build_ios_simulator_app.sh`
bakes xcconfig values into the produced `.app.zip` at build time. If
`Staging.local.xcconfig` is missing, the zip is built against the
tracked-file placeholders (`<REPLACE_WITH_USER_POOL_ID>` /
`YOUR_COGNITO_APP_CLIENT_ID`) and the installed app fails at Cognito
sign-in with `ResourceNotFoundException`. Bootstrap the local xcconfig
per `clients/ios/README.md § Configuration` before the first
`build_ios_simulator_app.sh` on a new checkout.

## Post-deploy validation

After running `deploy-all` + `bootstrap-demo` (or `seed-all-demo-data`), use the **publish-gate validator** to confirm the deploy is healthy before sharing the environment, cutting a release tag, or running customer demos. *(Retired 2026-09-06: `deploy-bedrock-agents` is now a no-op stub — the VFO Bedrock Agents stack was removed per spec `2026-09-05-cms-vfo-teardown`.)*

```bash
AWS_PROFILE=default AWS_REGION=us-west-2 DEPLOYMENT_STAGE=staging \
  bash deployment/scripts/validate_staging_publish_gate.sh
```

The script is read-only and idempotent — it never mutates AWS state, and is safe to re-run.

It runs 7 checks against the live deploy:

| # | Check | What it validates |
|---|---|---|
| 1 | CFN stack states | Every `cms-{stage}-*` stack is in a `*_COMPLETE` state (no rollback / failure / in-progress) |
| 2 | Flink apps RUNNING | All 11 `cms-{stage}-flink-*` Kinesis Analytics apps are `RUNNING` (not `UPDATING` or `STOPPING`). The FWE sample lake writer (`cms-{stage}-fwe-lake-writer`) isn't checked <!-- verify: grep -c 'kinesisanalytics.CfnApplication(' deployment/stacks/flink_stack.py deployment/stacks/fwe_telemetry_stack.py; deployment/scripts/tests/test_flink_app_count_rollup.py asserts this prose count matches the source --> |
| 3 | Flink MSK auth correctness | Each Flink app's PropertyMap has the IAM auth keys (`bootstrap.servers`, `sasl.mechanism=AWS_MSK_IAM`, `sasl.jaas.config`, `sasl.client.callback.handler.class`) and no SCRAM residue (closes the v0.2.3 Flink CDK migration regression class) |
| 4 | fw-telemetry consuming | CloudWatch `numRecordsInPerSecond > 0` over the last 10 min, proving FWE → preprocessed → trip path |
| 5 | Trip materialization | A fresh trip row appears in `cms-{stage}-storage-trips` with `startTime` in the last 30 min |
| 6 | Auth-fix runtime gate | Every CMS API route that requires Cognito JWT returns 401/403 to anonymous callers (closes HackerOne 3775026 § Pattern A) |
| 7 | No critical errors | CloudWatch Logs grep for structured `ERROR`-classified entries in the trip-path Flink apps + auth-fix Lambdas over the last 10 min |

**Exit codes**: `0` = all 7 PASS, environment is publish-ready; `N` = number of failed checks.

**Note on Check 5**: trip materialization requires simulator traffic to PASS. On a fresh deploy with no simulator running, expect Check 5 to FAIL — start a simulator (see [Running the Fleet Simulator](../README.md#running-the-fleet-simulator) in the README) and re-run the validator.

**Note on Check 6**: this check tolerates absence of optional stacks — if `predictive-agent` is not deployed (`DEPLOY_PREDICTIVE_AGENT=true` not set), its routes are skipped rather than counted as failures.

## FWE Agent feature switches (`deployment/config/fwe_agent.yaml`)

The FWE agent is built with a set of compile-time feature flags. CMS's deployment configuration contains a copy of these flags that must match the agent's build; the data-processing API validators refuse campaigns when a feature is set to `false`.

**Ten feature flags** under `features:` in `deployment/config/fwe_agent.yaml` <!-- verify: sed -n '/^features:/,/^[a-z]/p' deployment/config/fwe_agent.yaml | grep -c ': \(true\|false\)' -->:

| Flag | Purpose | Deployment default | Effect |
|---|---|---|---|
| `features.custom_function_examples` | Allows condition expressions to use `abs`, `ceil`, `floor`, `pow`, `log`, `min`, `max` custom functions and `multi_rising_edge_trigger` | `true` (on; built in) | Condition expressions can use these functions and trigger; when `false` they are refused with `FEATURE_CUSTOM_FUNCTION` |
| `features.named_signal_interface` | Decides whether trigger names reach the upload (`Vehicle.MultiRisingEdgeTrigger`). `multi_rising_edge_trigger` is gated by `custom_function_examples`. | `true` (on; built in) | When `false`, the function still triggers but names are dropped; `/campaigns/agent-features` says "MultiRisingEdgeTrigger values are not decoded" |
| `features.store_and_forward` | Allows campaigns to define `collectionScheme.dataPartitions` (offline data buffering and sync) | `true` (on since 2026-12-08, 2a Group 11; to turn it off, first delete every row with `collectionScheme.dataPartitions` including templates and suspended rows, then set `false`, sync, and redeploy the API before the processor, then the commands stack: a row left in place goes `INVALID` and cars delete its unsent stored data) | Store-and-forward campaigns are accepted; `dataPartitions` refusals use `FEATURE_STORE_AND_FORWARD` if `false` |
| `features.obd_pids` | OBD-II PID collection (mode 01): the `Vehicle.OBD.*` signals 1004-1091 | `true` (on since stage 4 step 6) | A campaign collecting an OBD signal is refused with `FEATURE_OBD_PIDS` when `false` |
| `features.include_active_dtcs` | `collectionScheme.diagnosticsMode: SEND_ACTIVE_DTCS` (OBD mode 03 codes to the lake table `active_dtc_snapshots`); needs `obd_pids` and the lake writer | `true` (on since stage 4 step 6) | Refused with `FEATURE_INCLUDE_ACTIVE_DTCS` when `false` |
| `features.uds_dtc_fetch` | `signalsToFetch` with the native `DTC_QUERY` function (the image is built with `--with-uds-dtc-example`) | `true` (built in) | Refused with `FEATURE_UDS_DTC_FETCH` when `false` |
| `features.condition_based_fetch` | Condition-based `signalsToFetch`; the agent's minimum fetch interval is `fetch.min_trigger_interval_ms` (5000) | `true` (on since stage 4 step 8.4) | Refused with `FEATURE_CONDITION_BASED_FETCH` when `false` |
| `features.upload_on_request` | The `request_stored_data_upload` command, which sets the car's request signal (1350) for an upload condition | `true` (on since stage 4 step 7) | The commands API refuses the command when `false` |
| `features.someip_collection` | Campaigns collecting the SOME/IP signals 1300-1330 | `true` (on since stage 4 step 8.4) | Refused with `FEATURE_SOMEIP_COLLECTION` when `false` |
| `features.someip_commands` | The seven `someip_set_*` commands (actuators 1331-1337); read only by the commands Lambda (`services/commands/fwe_agent.json`) | `true` (on since stage 4 step 9.6) | While `false`, the commands API answers 400 naming `someip_commands` and `GET /api/commands/catalog` hides them |

Settings in the same file: `fetch.min_trigger_interval_ms` (5000; the sync script warns below 5000, and both validators warn on any `ALWAYS` fetch),
`upload_on_request.default_hold_seconds` (600) and `max_hold_seconds` (3600; the commands Lambda's minimum is 60), and
`store_and_forward.*` (per-partition and per-car caps, forward rate, TTL cap; see the migration guide).
<!-- verify: grep -n "min_trigger_interval_ms\|default_hold_seconds\|max_hold_seconds" deployment/config/fwe_agent.yaml; grep -n "min_hold = 60" services/commands/commands_lambda.py; grep -n "minFetchTriggerIntervalMs = 5000" services/simulation/Dockerfile.fwe -->
Each flag must be an unquoted YAML boolean (`true` / `false`, not `"true"` / `"false"`).

**Keeping the lambda copy in sync**: After the agent build changes, regenerate the Lambda's JSON copy with:

```bash
python3 deployment/scripts/sync_fwe_agent_config.py
```

Then verify the generated file (optional; `--check` mode):

```bash
python3 deployment/scripts/sync_fwe_agent_config.py --check
```

The script never reads the agent's build. Without `--check` it writes both JSON copies, `services/data_processing/lambda/fwe_agent.json` and `services/commands/fwe_agent.json`, and exits 0 (2 if a value has the wrong type). `--check` exits 1 if either JSON copy differs from the YAML ("STALE: <key> differs"), 0 if up to date. `--help` lists only `--check`.

Campaigns that require an off feature are refused by the API on create, edit and assign with a code like `FEATURE_STORE_AND_FORWARD` ("collectionScheme.dataPartitions: this deployment's FWE agent isn't built with store and forward (feature store_and_forward)"). A status-only resume isn't feature-checked by the API; the processor's validator refuses the scheme at sync and doesn't send it.

## FWE Agent troubleshooting

### OBD ECU detection (stage 4)

The FWE agent detects the simulated OBD ECU (on CAN ID `0x18DAF110`, 29-bit) exactly once per agent start. If a UDS responder answers the 11-bit probe (`0x7E8`–`0x7EF`) within 1 second, FWE picks 11-bit and OBD stays dead until the agent restarts. See spec `2026-12-02-fwe-edge-interfaces` § Risks R1.

**What to look for**: the agent log names each OBD ECU it detected as `ECU with rx_id: <id>`. A healthy
agent lists `18daf110` only: no 11-bit ID (`7e8`-`7ef`) and no `18daf109` (ECU9's UDS address). Any other
result means a UDS answer won the detection race: restart the agent; detection runs again on start. The
stage 4 L1 live check asserts this.

### `New inspection matrix handed over`

FWE logs `New inspection matrix handed over` (`CollectionInspectionEngine.cpp`) each time it applies a new set of
collection schemes, for example after a campaign is assigned or edited. Applying it re-arms every condition from
its default value, so a `RISING_EDGE` condition that is already true at that moment doesn't fire until it has been
false once and turns true again (for example, the car parks and then drives). When a rising-edge fetch or collection
seems missed on the first drive after a campaign change, look for this line just before the drive.

### SOME/IP interface initialization (stage 4)

When SOME/IP collection is enabled (`features.someip_collection: true`), the agent initializes vsomeip 3.5.1 on startup. Two harmless error lines are expected and do not indicate a problem:

- `SOME/IP eventgroups require SD to be enabled!` (4 lines each time the agent stops while the simulator runs; logged by `routing_manager_impl.cpp:874`)
- Only with `CMS_SOMEIP_SIM=false`: `local_client_endpoint::max_allowed_reconnects_reached` (about every 16 seconds; logged by `local_uds_client_endpoint_impl.cpp:377`)

During each simulator restart gap, one additional line is expected:
- `[warning] local_client_endpoint::connect: Couldn't connect to: /tmp/vsomeip-0`

`CMS_SOMEIP_SIM=false` (a launcher setting) runs the agent without the simulated SOME/IP service, so there is no
routing host: the agent runs, collects no SOME/IP values and logs the reconnect error above about every 16 s.

### SOME/IP commands (stage 4)

Seven commands, `someip_set_int32`, `_int64`, `_boolean`, `_float`, `_double`, `_string` and
`someip_set_int32_long_running`, set FWE's example actuators `Vehicle.actuator1`-`5`, `9` and `20` (IDs 1331-1337)
<!-- verify: grep -c 'someip_set_' services/commands/someip_commands.py -->. They are sent as protobuf
`CommandRequest` only, with the value in the field of the actuator's type (FWE refuses a mismatch). While
`features.someip_commands` is `false` the commands API refuses them and the catalog hides them. The long-running
command defaults to a 30 s timeout and the others to 10 s; a request body may set `timeout` from 1000 to 60000 ms.
While a long-running command runs, its command row is `IN_PROGRESS` with `progressReason` (for example
`40 percent`), `progressAt` and `firstInProgressAt`; the final status replaces it. The web console's command panel
takes numbers only, so the string actuator is reachable through the API only.

SOME/IP signals (`Vehicle.ExampleSomeipInterface.*`, IDs 1300–1330) should reach the sample lake within 2 minutes of a campaign collecting them (verify with Athena query on `signal_samples`).

## FWE sample lake (optional)

The sample lake stores every FleetWise Edge sample with the time the car measured it, in Iceberg tables in AWS Glue,
queryable through Athena. It is **off by default** in the public guidance, because the writer app costs about $165 a
month whatever the traffic. Spec: `.kiro/specs/2026-12-01-fwe-every-sample-stored/`; deployed to staging
2026-12-05/06 and live-verified there (the spec's `live-check/step-*.md` and `f*-20261206.md` records).
<!-- verify: grep -n 'Writer, 1 KPU' .kiro/specs/2026-12-01-fwe-every-sample-stored/spec.md -->

Three switches: the first two are read by `deployment/app.py`, the third by `deployment/stacks/data_processing_stack.py`:

| Switch | Adds |
|---|---|
| `DEPLOY_FWE_LAKE=true` | Stack `cms-{stage}-fwe-lake`: KMS key, bucket `cms-{stage}-fwe-lake-{region}-{account}`, Glue database `cms_{stage}_fwe_lake` with tables `signal_samples`, `location_samples`, `sample_errors` and `active_dtc_snapshots`, Glue table optimizers, Athena workgroup `cms-{stage}-fwe-lake`, the daily retention job `cms-{stage}-fwe-lake-retention` and its alarms |
| `DEPLOY_FWE_LAKE_WRITER=true` (with the first) | The writer app `cms-{stage}-fwe-lake-writer` (Managed Flink, `FLINK-1_20`, parallelism 1) and its role |
| `FWE_LAKE_ENABLED=true` in `deployment/config/{stage}.env` | The campaign API (`cms-{stage}-data-processing-api`, env `FWE_LAKE_ENABLED`) accepts `signalOptions.<id>.maxSampleCount` above 1 (up to 3,000). Applies only when that file's `AWS_REGION` names the region being deployed. Absent or `false`: refused with `MULTI_SAMPLE_NEEDS_LAKE`; any other value fails synth. Turn it on only after the writer is live, and deploy the FleetWise stack (campaign sync with the new validator) before the data-processing stack. The stage file is not in the public mirror, so a public deployment creates it with `AWS_REGION` and this line. |

<!-- verify: grep -n "DEPLOY_FWE_LAKE" deployment/app.py; grep -n "def fwe_lake_workgroup_name\|def _job_name" -A1 deployment/stacks/fwe_lake_stack.py deployment/stacks/fwe_lake_retention.py; grep -n "def fwe_lake_enabled_value" -A14 deployment/stacks/data_processing_stack.py; grep -n "^FWE_LAKE_ENABLED\|^AWS_REGION" deployment/config/staging.env; grep -n cms_sample_buffer_cap deployment/config/fwe_collection_profiles.yaml -->

Staging stores `FWE_LAKE_ENABLED=true` since 2b's deploy step 5d (2026-12-06). The line is read on every data-processing deploy, so
turning acceptance off means changing it to `false` and redeploying `cms-{stage}-data-processing`. Campaigns with
buffers above 1 are created, edited, resumed and assigned through `/api/v1/campaigns*` only: main_api's
`/fleet-campaigns/assign`, `/fleet-campaigns/status` (to RUNNING) and the create-vehicle campaign row refuse them, and the
simulator won't use a buffered baseline template.

**Keep two switches on every lake deploy once they are on.** Each is read fresh on every deploy:

- `DEPLOY_FWE_LAKE_WRITER=true` once the writer exists. Without it the deploy deletes the writer.
- `FWE_LAKE_RETENTION_ENABLED=true` once retention is enabled (step 3). Without it the deploy disables the daily
  schedule and removes the missing-run alarm's notification.

`make deploy-fwe-lake` checks the live writer and schedule and refuses either change unless you set
`FWE_LAKE_REMOVE_WRITER=yes` or `FWE_LAKE_DISABLE_RETENTION=yes`. It also refuses when it can't read their state
(expired credentials, access denied).
<!-- verify: grep -n "FWE_LAKE_REMOVE_WRITER\|FWE_LAKE_DISABLE_RETENTION" deployment/Makefile; cd deployment && .venv/bin/python -m pytest stacks/tests/test_fwe_lake_make_recipe.py -q -->

The writer's synth needs `deployment/config/fwe_agent.yaml` with `store_and_forward.max_time_to_live_seconds` (the
"older than" plausibility bound is that cap plus `plausibility.max_age_slack_seconds`). Stage 2a (campaign
expressiveness) adds that file; until it is on your branch, synth with `DEPLOY_FWE_LAKE_WRITER=true` fails, and the
lake stack can be deployed without the writer.
<!-- verify: grep -n "max_time_to_live_seconds" deployment/stacks/fwe_lake_writer.py; ls deployment/config/fwe_agent.yaml -->

### Deploy order

Run each step on its own and check it before the next (spec § E). Each command block starts from the repository
root.

1. **Lake stack without the writer.** The retention schedule stays disabled until step 3.

   ```bash
   cd deployment
   export FWE_LAKE_ALARM_EMAIL=<ops address>
   make diff-fwe-lake   DEPLOYMENT_STAGE=staging
   make deploy-fwe-lake DEPLOYMENT_STAGE=staging
   ```

   `diff-fwe-lake` compares with the deployed template (`--method=template --no-change-set`), so it writes nothing to
   the account. Confirm the SNS subscription email. The stack outputs `LakeKeyArn` (ADP needs it) and `LakeBucketName`.

2. **Writer app.** Build the decoder module, then the writer JAR (the stack takes
   `modules/fwe-lake-writer/target/fwe-lake-writer-1.0.0.jar`; synth fails if it is missing):

   ```bash
   (cd modules/fwe-decode && mvn -q install)
   (cd modules/fwe-lake-writer && mvn -q package)
   cd deployment
   export FWE_LAKE_ALARM_EMAIL=<ops address>
   DEPLOY_FWE_LAKE_WRITER=true make deploy-fwe-lake DEPLOYMENT_STAGE=staging
   ```

   The target reads `BOOTSTRAP_SERVERS` from the MSK stack. CloudFormation creates the app; start it by hand, and always
   with a restore from the latest snapshot. Snapshot restore is what keeps the Iceberg commit and the Kafka offset in
   step, so never start this app with `SKIP_RESTORE_FROM_SNAPSHOT`:

   ```bash
   aws kinesisanalyticsv2 start-application --region us-west-2 \
     --application-name cms-staging-fwe-lake-writer \
     --run-configuration '{"ApplicationRestoreConfiguration":{"ApplicationRestoreType":"RESTORE_FROM_LATEST_SNAPSHOT"},"FlinkRunConfiguration":{"AllowNonRestoredState":false}}'
   ```

   The name deliberately lacks the `cms-{stage}-flink-` prefix, so `deploy-flink-fast`, `start-flink-apps` and the
   publish-gate validator leave it alone. On its first start the consumer group `fwe-sample-lake-writer` has no
   offsets, so it reads `fw-telemetry-raw` from the earliest record the topic still holds. Rows reach `signal_samples`
   at each checkpoint, every 5 minutes (`checkpoint_interval_ms`).
   <!-- verify: grep -n "checkpoint_interval_ms" deployment/config/fwe_lake.yaml; grep -n "RESTORE_FROM_LATEST_SNAPSHOT\|allow_non_restored_state" deployment/stacks/fwe_lake_writer.py -->

3. **Retention.** First prove the delete path on a scratch table. The check creates `selftest_retention` under
   `selftest/`, runs the job with `--tables selftest_retention --retention-days 2`, checks that only the old row went
   and that the job's snapshot is a clean `delete`, drops the table, and writes its record to
   `.kiro/specs/2026-12-01-fwe-every-sample-stored/live-check/`:

   ```bash
   LIVE_TESTS=1 CMS_LIVE_STAGE=staging AWS_DEFAULT_REGION=us-west-2 \
     python3 -m pytest services/fwe_lake/retention/tests/live_retention_check.py -v
   ```

   The job refuses `--retention-days` below 30 for the live tables, with or without `--tables`.
   Then start one run on the live tables by hand and wait for `SUCCEEDED`; the job takes its settings from its
   default arguments. Then enable the daily schedule (02:00 UTC):

   ```bash
   RUN_ID=$(aws glue start-job-run --region us-west-2 --job-name cms-staging-fwe-lake-retention --query JobRunId --output text)
   while :; do
     STATE=$(aws glue get-job-run --region us-west-2 --job-name cms-staging-fwe-lake-retention --run-id "$RUN_ID" \
       --query JobRun.JobRunState --output text)
     echo "$STATE"
     case "$STATE" in SUCCEEDED|FAILED|ERROR|TIMEOUT|STOPPED|EXPIRED) break;; esac
     sleep 60
   done
   if [ "$STATE" = SUCCEEDED ]; then
     cd deployment
     export FWE_LAKE_ALARM_EMAIL=<ops address>
     DEPLOY_FWE_LAKE_WRITER=true FWE_LAKE_RETENTION_ENABLED=true make deploy-fwe-lake DEPLOYMENT_STAGE=staging
   else
     echo "Retention run ended $STATE; schedule left disabled."
   fi
   ```

   Then deploy the ADP side (ADP `docs/DEPLOYMENT.md`, `enable_fwe_samples`), passing `LakeKeyArn` as
   `cms_fwe_lake_key_arn`.
   <!-- verify: grep -n "_DAILY_CRON =" deployment/stacks/fwe_lake_retention.py -->

4. **Live-path changes** (`EventDrivenTelemetryProcessor`, then `FWTelemetryProcessor`) and the two live-path settings
   below ship in the normal Flink build and deploy, not in the lake stack:

   ```bash
   (cd modules/flink && bash build.sh)
   cd deployment && make deploy-flink DEPLOYMENT_STAGE=staging
   ```

   `make deploy-flink` updates every app in `cms-{stage}-flink` together. The spec wants these two apps moved one
   at a time with a pinned `ObjectVersion`, after stage 1's deploys; there is no Makefile target for that yet.
   Moving both at once is safe for the data: an `EventDrivenTelemetryProcessor` without this change logs the new
   `vehicleTime` and `signalTimes` fields as unmatched and drops them. Rollback for either app is a restart on the
   previous JAR object version; the procedure is written down when Group 9 step 4 runs.

### Settings (`deployment/config/fwe_lake.yaml`)

| Setting | Value | Effect |
|---|---|---|
| `retention_days` | 730 | The retention job deletes whole `day(sample_time)` partitions older than this |
| `plausibility.max_age_slack_seconds` | 86400 | A sample older than the store-and-forward TTL cap plus this goes to `sample_errors` |
| `plausibility.max_ahead_seconds` | 300 | A sample more than this ahead of its received time goes to `sample_errors` |
| `location_signal_prefixes` | `Vehicle.CurrentLocation.`, `Vehicle.Fleet.Geofence.Center.` | Signals with these prefixes go to `location_samples`, which is granted separately; all others to `signal_samples` |
| `checkpoint_interval_ms` | 300000 | Writer checkpoint interval; Iceberg commits when a checkpoint completes |
| `min_pause_between_checkpoints_ms` | 60000 | Minimum gap between writer checkpoints |
| `late_upload_threshold_seconds` | 900 | `FWTelemetryProcessor` keeps uploads collected longer ago than this off the live path; the lake still stores them. Read by `flink_stack.py`, so it ships with `make deploy-flink` |
| `live_max_age_seconds` | 172800 | `EventDrivenTelemetryProcessor` skips a live Redis write when the sample time is older than this. Read by `flink_stack.py`, so it ships with `make deploy-flink` |

<!-- verify: grep -nE "^[a-z_]+:|^  [a-z_]+:|^  - " deployment/config/fwe_lake.yaml; grep -n "fwe_lake.yaml" deployment/stacks/flink_stack.py -->

### Reading the lake

- **Count each sample once yourself.** The writer drops an upload it has already stored within the last 2 hours. A
  store-and-forward resend after a lost acknowledgement can arrive later and is stored again. Readers that need exact
  counts deduplicate on `(vehicle_id, campaign_sync_id, collection_event_id, signal_id, sample_time)`; ADP's hourly
  rollup does.
- **Late uploads reach the lake only.** An upload collected more than `late_upload_threshold_seconds` before it
  arrived skips trips, safety events, maintenance and live state; the lake keeps it.
- **Current values move forward only in car time.** The live path writes a signal's current value only when its
  sample time is newer than the stored one and within `live_max_age_seconds`; the lake keeps every sample.
- **`sample_errors`** holds samples outside the plausibility window, with `error_reason`, under the same retention.
- **UDS DTC samples**: every `DTC_INFO` sample in an upload produces fault records, as before this change.
- **`active_dtc_snapshots`** holds OBD-II active DTCs (campaigns with `diagnosticsMode: SEND_ACTIVE_DTCS`): one row
  per upload that carries a DTC list (an empty list writes an empty row), with `snapshot_time` (when the agent read
  them), `received_time` and `active_dtc_codes` (a list of strings), partitioned by day of `snapshot_time` and kept
  under the same retention, by `snapshot_time`. When a car's codes clear and the next upload carries no DTC list, the
  writer infers one empty row (unit-tested). These codes don't reach DTC history or maintenance alerts.
  Live-verified on staging 2026-12-08: the empty row landed 14 s after a clear, from an upload that carried an empty
  list.
  <!-- verify: grep -n -A10 "DTC_COLS = " modules/fwe-lake-writer/src/main/java/com/cms/fwelakewriter/FweSampleLakeWriter.java; grep -n '"active_dtc_snapshots"' services/fwe_lake/retention/retention_job.py -->

### Rollback

- Writer: stop the app; the live path is untouched (own consumer group, read-only on the topic). To remove it, run
  `make deploy-fwe-lake` with `FWE_LAKE_REMOVE_WRITER=yes` and without `DEPLOY_FWE_LAKE_WRITER` (and keep
  `FWE_LAKE_RETENTION_ENABLED=true` if retention is on).
- Lake stack: `make destroy-fwe-lake DEPLOYMENT_STAGE=staging` (needs `FWE_LAKE_ALARM_EMAIL` for the synth). It
  leaves both KMS keys (the lake key and the alarm topic's key), the bucket, the Glue database and its tables in place
  (all RETAIN). Delete them by hand only when the data is no longer needed.
<!-- verify: grep -n "RemovalPolicy.RETAIN" deployment/stacks/fwe_lake_stack.py deployment/stacks/fwe_lake_tables.py deployment/stacks/fwe_lake_retention.py -->

## Flink pipeline scaling & alarms

The Flink domain-consumer tier (`cms-{stage}-flink-*` KDA apps) is horizontally scalable with a per-app parallelism dial + a CloudWatch alarm tier (shipped 2026-06-18, spec `2026-06-17-oem1-event-driven-pipeline-scale`):

- **Per-app parallelism dial** — `create_flink_app_config(..., parallelism=N)` in `deployment/stacks/flink_stack.py` (default `1`). The trip-processor runs `parallelism=3` to match the 3-partition `cms-telemetry-trips` source. Domain topics (`cms-telemetry-{processed,trips,safety,maintenance}`) are `vehicleId`-keyed at the sole producer (`EventDrivenTelemetryProcessor`), so `parallelism>1` preserves per-vehicle affinity (one vehicle → one partition → one subtask) **without** Flink `keyBy`/keyed-state. Raise another consumer's parallelism only when its `records_lag_max`/CPU warrants; keep `ParallelismConfiguration.ConfigurationType=CUSTOM` (a `DEFAULT` UPDATE with custom values is rejected by KDA).
- **Alarm tier** — standalone `aws_cloudwatch.Alarm` constructs (never inline `monitoring_configuration` — silent-drop trap) for {oem-telemetry, event-driven, trip, safety, maintenance, telemetry-data} on `records_lag_max`, `downtime`, `fullRestarts`, `numberOfFailedCheckpoints`, `containerCPUUtilization`, wired to the KMS-encrypted SNS topic `cms-{stage}-flink-alarms`.
- **⚠️ Subscriptions are NOT auto-created.** After deploy the alarm topic has zero subscribers → alarms fire but page nobody. An operator must subscribe an oncall endpoint per `docs/runbooks/oem1-pipeline-scale-cutover.md` § 6.
- **Scaling / cutover procedure** — `docs/runbooks/oem1-pipeline-scale-cutover.md`: JAR build from `main` → `cdk deploy cms-{stage}-flink` → consumer-group reset to `latest` → smoke (lag → 0 + fresh multi-point trip). Prod is a separately-gated step (§ 5).

## Telemetry row retention (TTL)

Every row the telemetry app (`cms-{stage}-flink-telemetry-enhanced-final`, `TelemetryDataProcessor`) writes to
`cms-{stage}-storage-telemetry` carries `ttl` (epoch seconds), the table's TTL attribute. Its value is the write
time plus 90 days, so DynamoDB deletes each row about 90 days after it arrives. Issue:
`issues/2026-12-09-telemetry-table-no-ttl/`.

- **Change the retention:** add `TELEMETRY_TTL_DAYS` (an integer from 1 to 3650) to that app's `consumer.config.0`
  properties in `deployment/stacks/flink_stack.py` and deploy the Flink stack. Any other value stops the job at
  start, so a typo can't ship rows that never expire.
<!-- verify: grep -n "DEFAULT_TTL_DAYS = \|TELEMETRY_TTL_DAYS" modules/flink/src/main/java/com/cms/telemetry/sink/DynamoDBTelemetrySink.java modules/flink/src/main/java/com/cms/telemetry/TelemetryDataProcessor.java -->
- **Write time, not the record's `timestamp`:** the payload supplies `timestamp`, so a car's clock could expire new
  data at once or keep it forever. A field named `ttl` in the record is dropped for the same reason.
- **History beyond 90 days** is in the ADP lake for admitted cars: ADP's stream consumer drops TTL deletions
  (`ttl_expiry_ignored`). A plain `DeleteItem` on this table propagates to the lake, so expire rows by TTL only;
  don't run `deployment/scripts/cleanup_old_telemetry.py`, which batch-deletes old rows.
- **Readers that change once old rows expire:** `vehicles_available` (Connected Services) offers a car only while it has
  a row; FI's last-message read shows none for a car silent longer than the retention; trip detail shows energy
  "Not reported" for older trips.
- **Rows written before the telemetry app runs this build have no `ttl`** (deploy:
  `issues/2026-12-09-telemetry-table-no-ttl/deploy-plan.md`) and stay until a backfill gives them one. That is a separate choice:
  `issues/2026-12-09-telemetry-table-no-ttl/backfill-plan.md`.

## Signal and event catalog seed

`make data-processing` and `make seed-signal-catalog` run `deployment/scripts/seed_signal_catalog.py --stage
$(DEPLOYMENT_STAGE) --region $(AWS_REGION) --profile $(AWS_PROFILE) --apply` after the deploy. The seed creates missing rows in
`cms-{stage}-signal-catalog` and `cms-{stage}-event-catalog`. It updates only the snapshot's own keys on existing
signal rows and never changes an existing event row, so the fields other tools write (`json_fields`, the safety
thresholds, `applicableModels`) survive a re-run. To preview a run, use the same command without `--apply` (dry run, read-only guard).
Details: `deployment/scripts/SIGNAL_CATALOG_SEED.md`.

## Publishing a new release to GitHub

For releasing a new sanitized version to the public mirror at
`aws-solutions-library-samples/guidance-for-connected-mobility-on-aws`,
see the dedicated runbook:

```
docs/PUBLISHING.md
```

Standard flow: tag with semver → push tag to GitLab → click "play"
on the `publish_to_github` manual CI job in GitLab. The job strips
internal-only paths and runs the secret scanner before force-pushing
to GitHub `main`.

## Flink prod deploy after config-keys fix

For the **first production deployment** after spec `2026-06-08-cms-flink-cfn-config-keys-fix` lands, follow the dedicated runbook: [Flink Prod Deploy After Config-Keys Fix](runbooks/flink-config-keys-prod-deploy.md).

This first deploy replaces runtime-override-populated state with CDK-source state in a single CloudFormation change-set. The runbook provides gated procedures for snapshotting current prod state, diffing against CDK source, and executing via change-set with operator review gates at each step. Subsequent prod Flink deployments after this spec are normal (`make deploy-prod` or equivalent).

## OEM Telemetry Processor — committed-offsets check before C1 deploy

For the **first deploy** of `OEMTelemetryProcessor` after spec `2026-09-12-cs-simulator-oem2-manifest-path`'s C1 change (KafkaSource starting-offset strategy moved from `OffsetsInitializer.latest()` to `OffsetsInitializer.committedOffsets(OffsetResetStrategy.EARLIEST)`), follow the dedicated runbook: [OEM Telemetry Processor — C1 Deploy](runbooks/oem-telemetry-processor-c1-deploy.md).

Skipping the pre-deploy committed-offsets check on a consumer group with no committed offsets replays the **entire Kafka retention** of `cms-telemetry-oem` into `cms-telemetry-preprocessed`, manufacturing duplicate trip/safety/maintenance/geofence events downstream. The check takes 30 seconds. Also covers the C2/C3 deploy-order dependency (C1 must stabilize before pattern subscription and topic-derived identity activate) and the R7 negative-control smoke test.

## Future CI/CD

CMS has no automated CI/CD pipeline today — all deploys are manual via the `make` targets documented below.

The `.github/workflows/{deploy,evals}.yml` files in source are **design references** for the desired pipeline shape (validate → staging-deploy → tier3-eval → prod-deploy with approval gates, SHA-pinned actions, OIDC). They do not execute anywhere:
- GitHub Actions is intentionally not used. CMS's repo topology is GitLab = internal source-of-truth + CI home; GitHub = sanitized, versioned-release-only mirror. See `.kiro/specs/2026-05-26-cms-production-foundation/decisions.md` → "Repository topology".
- GitLab CI hosts only a manually-triggered `sync_to_github` mirror job today (paused while the publish-mirror flow is built — see issue `2026-05-26-public-mirror-leaked-ci-workflows`).

Porting the design to GitLab CI (`.gitlab-ci.yml` jobs targeting our internal AWS account) is the work of a follow-up spec. Until that lands, run staging/prod deploys manually as documented below.

## Pre-flight Checks

Always run pre-flight checks before any staging deployment. The `deployment/scripts/preflight-staging.sh` script verifies 10 prerequisites in read-only mode (~30s):

```bash
bash deployment/scripts/preflight-staging.sh
```

The script checks:

1. **AWS account** — Confirms you're logged into your staging account (the staging account).
2. **CDK bootstrap** — Verifies `CDKToolkit` stack exists in us-west-2. If missing, run `make -C deployment bootstrap-staging`.
3. **VPC quota** — Ensures ≥3 VPC slots available (CMS uses ~1 VPC; headroom for future). If low, delete unused VPCs or request quota increase.
4. **Bedrock model availability** — Tests that the current `BEDROCK_AGENT_MODEL` (default: `us.anthropic.claude-sonnet-4-6`) is invocable in us-west-2. If error says "Legacy model", update `BEDROCK_AGENT_MODEL` in `deployment/Makefile` to the current Sonnet version.
5. **Container builder** — Confirms a container builder (docker, finch, or podman) is running. CDK uses it for ECS image-asset builds (sim-service, fwe-agent) and Lambda asset bundling. See [Daemonless container builder](#daemonless-container-builder-finch--podman) below for non-Docker options.
6. **Node.js + Python versions** — Verifies Node 18+ and Python 3.9+ available.
7. **Python venv** — Checks `.venv/` exists and is activated.
8. **CMS_DEMO_DEFAULT_PASSWORD** — Optional. The env var is no longer required by the CDK stack; demo credentials are now managed in Secrets Manager. Set this only if you are using the staging demo-login buttons, which read it from the frontend bundle.
9. **Git working tree** — Verifies no uncommitted changes (clean state required for reproducible CDK).
10. **CDK synth** — Runs a dry-run synth to catch structural errors early.

**Common fixes:**
- Bootstrap missing: `make -C deployment bootstrap-staging`
- VPC quota low: Increase via AWS Service Quotas console, or delete unused VPCs in us-west-2
- Bedrock model error "Legacy model… 30-day inactivity": The model needs to be re-enabled. Bump `BEDROCK_AGENT_MODEL` in `deployment/Makefile` to current Sonnet (check AWS Bedrock docs for the latest ID).
- Docker not running: Start Docker Desktop **or** use a daemonless drop-in (finch / podman) — see [Daemonless container builder](#daemonless-container-builder-finch--podman)
- Missing env var: `CMS_DEMO_DEFAULT_PASSWORD` is no longer required for deploy; set it only if using staging demo-login buttons. Use `aws secretsmanager get-secret-value --secret-id cms-<stage>-demo-user-password --query SecretString --output text` to retrieve the deployed credential.

### Bedrock model-ID validation guardrail

`deployment/scripts/validate-bedrock-model.sh` is a pre-deploy guardrail that catches hallucinated, typo'd, or LEGACY Bedrock model IDs **before** CloudFormation/CDK touches the agent infrastructure. It is wired as a recipe step in both `make staging-deploy` and `make prod-deploy`, and is invoked from Check 4 of `preflight-staging.sh` and `preflight-prod.sh`.

**What it checks** (against the live AWS Bedrock catalog in the target region):

1. Looks up the model ID in `bedrock list-inference-profiles`. If found and `status==ACTIVE`, exits 0 with `[OK]`.
2. Falls back to `bedrock list-foundation-models`. If found:
   - `modelLifecycle.status==ACTIVE` → exits 0 with `[OK]`.
   - `modelLifecycle.status==LEGACY` → exits 0 with `[WARN]` (does **not** block the deploy — operators are notified to upgrade).
3. If neither catalog matches → exits 1 with `[FAIL]` and the deploy is aborted.

**When it runs:**

- Automatically as the first recipe step of `make staging-deploy` (after `config/staging.env` is sourced).
- Automatically as the first recipe step of `make prod-deploy` (after the `[y/N]` confirmation gate, before `deploy-all`).
- As Check 4a of both `preflight-staging.sh` and `preflight-prod.sh` (before the `bedrock-runtime invoke-model` live probe).

**Standalone invocation** (override knobs via env vars):

```bash
# Validate the Makefile default region
# (deployment/Makefile:46 falls back to us-west-2 when the profile sets no region)
MODEL_ID=us.anthropic.claude-sonnet-4-6 REGION=us-west-2 PROFILE=default \
  deployment/scripts/validate-bedrock-model.sh

# Or via the dedicated Make target
make -C deployment validate-bedrock-model \
  BEDROCK_AGENT_MODEL=us.anthropic.claude-sonnet-4-6 \
  AWS_REGION=us-west-2 AWS_PROFILE=default
```

**Exit codes:**

| Code | Meaning |
|------|---------|
| 0    | OK (inference profile ACTIVE, foundation model ACTIVE) |
| 0    | WARN (foundation model LEGACY — does **not** block deploy) |
| 1    | FAIL (model ID not found in catalog, or inference profile not ACTIVE) |
| 2    | Usage error (missing `MODEL_ID`, AWS CLI missing) |

The WARN-on-LEGACY (rather than FAIL-on-LEGACY) policy is intentional: it surfaces the divergence to operators without blocking emergency redeploys of the existing model when an upgrade is not yet safe.

### `cdk diff` environment-variable hygiene (architect-side)

As of 2026-08-05, `CMS_DEMO_DEFAULT_PASSWORD` is no longer required for synth or deploy. The demo credential is now managed in Secrets Manager (`cms-<stage>-demo-user-password`).

If you need to retrieve the current demo password for any reason:

```bash
aws secretsmanager get-secret-value --secret-id cms-staging-demo-user-password \
  --region us-west-2 --query SecretString --output text
```

This is an IAM-gated, CloudTrail-audited operation — the preferred way to access the credential after deployment.

**Historical note (2026-06-03):** Before the rotation, unsetting `CMS_DEMO_DEFAULT_PASSWORD` caused spurious password-property changes in `cdk diff` output. This is no longer an issue.


### Staging edge auth gate — staging only

Staging sits behind an external SSO gate at the CloudFront edge.
Before any `cdk deploy cms-staging-ui` (or `make staging-deploy`),
confirm `deployment/cdk.context.json` has `stagingGateKeyGroupId` set:

```bash
python3 -c "import json; print(json.load(open('deployment/cdk.context.json'))['stagingGateKeyGroupId'])"
# expected: a CloudFront Key Group ID (e.g. abc12345-1234-5678-90ab-cdef12345678).
# If KeyError or "no such key": the gate is currently OFF. CDK will deploy
# the staging distribution WITHOUT the trusted-key-groups binding and
# print a [ui_stack] warning. See the internal staging-gate runbook to
# reinitialize.
```

If `stagingGateKeyGroupId` is missing, the deploy still succeeds but
staging is unprotected. Operator MUST follow the internal staging-gate
runbook end-to-end before the gate can be considered active. The
runbook is internal-only and is not shipped to the public mirror (it
is excluded via `.publish-exclude`).

### UI custom domain — and the cross-region guard

The CloudFront distribution behind `cms-{stage}-ui` can attach an
operator-owned custom domain (CNAME) when both keys are set in
`deployment/cdk.context.json`:

```jsonc
{
  "uiCustomDomain":          "staging.example.com",
  "uiCustomDomainCertArn":   "arn:aws:acm:us-east-1:<account>:certificate/<id>",
  "uiCustomDomainManageDns": false,             // optional; default true. set false for delegated zones.
  "uiCustomDomainRegion":    "us-west-2"        // RECOMMENDED. see "Cross-region guard" below.
}
```

The cert MUST live in `us-east-1` (CloudFront requirement) and must
already be ISSUED. Without the pair, the distribution behaves exactly
as before: CloudFront default cert, default `<dist-id>.cloudfront.net`
URL only.

**Cross-region guard (`uiCustomDomainRegion`)**: CloudFront aliases
(CNAMEs) are partition-global — the same alias cannot be attached to
two distributions in two regions. A manual deploy of `cms-staging-ui`
to a second region (e.g., harness-driven Tokyo clean-deploy) reading
the same `cdk.context.json` would inherit the primary region's
`uiCustomDomain` and trigger a CloudFront `409 CNAMEAlreadyExists`
against the home-region distribution. The 2026-06-15 Tokyo deploy
broke on exactly this; see
[`issues/2026-06-15-cms-xregion-ui-domain-guard/`](../issues/2026-06-15-cms-xregion-ui-domain-guard/).

When `uiCustomDomainRegion` is set AND it does NOT equal
`Stack.of(self).region`, the UI stack will SKIP attaching the domain,
the certificate, the Route53 A-record alias, and the
`CustomDomainURL` CFN output. The distribution falls back to the
default `*.cloudfront.net` URL in that region. A clear stderr
warning is emitted naming both the configured home region and the
active stack region:

```
  [ui_stack] uiCustomDomainRegion='us-west-2' != Stack.region='ap-northeast-1' for cms-staging-ui;
    SKIPPING custom domain attachment (domain='staging.example.com'). ...
```

Recommended values per stage:

| Stage   | `uiCustomDomainRegion` | Home distribution            |
| ------- | ---------------------- | ---------------------------- |
| staging | `us-west-2`            | (your home CloudFront)       |
| prod    | *(n/a — archived)*     | no prod environment exists since 2026-09-04 |

When `uiCustomDomainRegion` is UNSET, behavior is exactly as today
(region-agnostic attach when the pair is set). This preserved the historical
us-west-2 staging + us-east-1 prod deploys byte-for-byte and is the
backward-compatible default — but operators who may deploy the same
stage to a second region (clean-deploy harness, second-region
disaster-recovery probes, secondary-region bring-up) are STRONGLY
advised to add `uiCustomDomainRegion` to their persisted staging
context. Your organization-specific staging-gate runbook should set
this as part of the standard staging context-persistence path.

Verifying the guard fired in a synth:

```bash
DEPLOYMENT_STAGE=staging AWS_REGION=ap-northeast-1 \
CMS_DEMO_DEFAULT_PASSWORD=dummy \
cdk synth cms-staging-ui \
  -c uiCustomDomain=staging.example.com \
  -c uiCustomDomainCertArn=arn:aws:acm:us-east-1:<account>:certificate/<id> \
  -c uiCustomDomainRegion=us-west-2 \
  -c uiCustomDomainManageDns=false \
  -o /tmp/cdk-out 2>&1 | grep ui_stack
# expected: "[ui_stack] uiCustomDomainRegion='us-west-2' != Stack.region='ap-northeast-1' ... SKIPPING ..."

python3 -c "
import json
t = json.load(open('/tmp/cdk-out/cms-staging-ui.template.json'))
dist = next(v for v in t['Resources'].values() if v.get('Type')=='AWS::CloudFront::Distribution')
print('Aliases =', dist['Properties']['DistributionConfig'].get('Aliases', '<absent>'))
"
# expected: Aliases = <absent>
```

### Environment variables and `cdk` subprocesses

`make staging-deploy` and standalone `cdk deploy` invocations run the CDK CLI as a child process, which means env vars must be **exported** (or inlined on the command line) to be visible to CDK's Python entry point. Sourcing a plain `KEY=value` env file with `. config/staging.env` (no `export`) makes the values available to the current shell only — CDK reads `os.environ` in a fresh subprocess and sees nothing.

Symptoms when this is wrong:

- `ui_stack` raises `ValueError: CMS_DEMO_DEFAULT_PASSWORD must be set`
- Demo login buttons missing in the deployed bundle (the Vite gate in `build-ui` short-circuits)
- Wrong region/account used because `AWS_REGION` / `DEPLOYMENT_STAGE` defaulted

**Canonical inline-prefix pattern** (recommended for one-shot invocations):

```bash
DEPLOYMENT_STAGE=staging \
AWS_REGION=us-west-2 \
CMS_DEMO_DEFAULT_PASSWORD='your-staging-password' \
DEPLOY_SIMULATION=true \
cdk deploy cms-staging-<stack> --require-approval never --profile default
```

Each `KEY=value` prefix on the same line as the command is exported into the child process's environment automatically — no explicit `export` needed.

**Alternative: `set -a` env-file sourcing** (for repeated commands in the same shell):

```bash
set -a              # mark all subsequent assignments for export
. config/staging.env
set +a              # restore default behavior

cdk deploy ...      # now sees every var from staging.env
make staging-deploy # ditto
```

`set -a` (a.k.a. `set -o allexport`) makes every assignment until `set +a` exported automatically, so a plain `KEY=value` env file behaves as if every line was `export KEY=value`.

**What does NOT work:**

```bash
. config/staging.env       # vars in shell only, NOT in subprocess
cdk deploy ...             # cdk sees os.environ without staging.env values
```

If you cannot edit `config/staging.env` to add `export` keywords (e.g., it is shared with another tool), use one of the two patterns above.

### DMS Fleet Authorization Integration (R2b)

`GET`/`POST /api/v1/service-history` and `GET /api/v1/dealers` reach DMS server-side and
forward **the caller's own Cognito token**, so DMS authorizes the end user and CMS makes no
fleet-scope decision of its own (spec D2/D3 — a CMS-side scope decision is the shape of the
2026-08-05 fail-open P0). CMS keeps its existing checks only on its own cache table, which
DMS never sees. There are no `/dms/*` routes in CMS — spec `2026-08-31-dms-standalone-ui`
moved that UI to the standalone DMS console.

Three points on the current state, each with its source of truth:

1. **An unset `dmsApiEndpoint` leaves the integration INERT, not fail-closed** — CMS's
   `service-history` table stays the primary store and no provenance envelope is emitted.
   Only a non-https value fails closed (503). Nothing throws at startup. This is what makes
   the change deployable before the backfill runs, and the state most easily mistaken for
   "working".
   <!-- verify: grep -n "LEGACY path — DMS_API_ENDPOINT is unset" modules/cms_ui/source/handlers/main_api/index.py -->
2. **The backfill's `--apply` has NOT been run** in any environment; it is a manual operator
   step and dry-run is the default.
   <!-- verify: grep -n -- "--apply" ../guidance-for-dealer-management-system-on-aws/deployment/scripts/backfill_service_history.py -->
3. **Backfilled ROs are invisible to non-admin callers.** They are stored with
   `vehicle_vin = vehicleId` while DMS's fleet-scoped list resolves scope through a projection
   keyed on the real VIN. Open finding `F-G5a`, not designed behaviour. CMS tolerates it by
   including its own cache rows and labelling the response `dataSource: "mixed"`, so the label
   is also a backfill-completeness signal.
   <!-- verify: grep -n 'vehicle_vin.*vehicle_id' ../guidance-for-dealer-management-system-on-aws/deployment/scripts/backfill_service_history.py -->

**Links from CMS into the DMS console.** A dispatched diagnostic session's **View RO**, and
the dispatch confirmation, open DMS's read-only fleet repair-order page
(`<DMS origin>/fleet/repair-orders/<roId>`) in a new tab. CMS learns the DMS origin from
`runtimeConfig.dmsUiOrigin`, which `make regenerate-runtime-config` writes from
`DMS_UI_CALLBACK_ORIGIN`: the environment first, then `deployment/config/<stage>.env`, the
same key that adds DMS to the Cognito callback allowlist. The value must be a bare `https://`
origin; anything else fails the target before it uploads. When the key is absent, CMS shows
the repair-order id as plain text rather than a link.
<!-- verify: grep -n "dmsUiOrigin" deployment/Makefile modules/cms_ui/source/frontend/src/utils/dmsLinks.ts -->

#### Response envelope (spec 2026-09-10-service-history-read-path-correctness)

`GET /api/v1/service-history` emits a three-value `dataSource` enum, plus
`cacheOnlyCount` and per-row `provenance`:

- `dataSource: "live"` — DMS answered, no cache-only rows.
  **`asOf` is omitted from the envelope entirely** (not `null`).
  `cacheOnlyCount: 0`.
- `dataSource: "cache"` — DMS unreachable, response served from cache only.
  `asOf` = oldest cache row.  `cacheOnlyCount` = row count.
- `dataSource: "mixed"` — DMS answered AND at least one cache-only row exists
  in the response.  `asOf` = **oldest** cache-only row's timestamp (worst-case
  staleness).  `cacheOnlyCount` > 0.

Each `serviceRecords[]` entry carries `provenance: "dms" | "cache"`.  Callers
that need to distinguish per-row freshness (e.g., a UI badge on stale rows)
read this instead of comparing timestamps to `asOf`.

**Vehicle-scoped GETs route through the `vin-index` GSI at DMS.**  When a
`vehicleId` resolves to a VIN, CMS appends `?vehicle_vin=<vin>` to the DMS
URL; DMS's `list_fleet_repair_orders` queries the GSI once for that VIN
instead of scanning 100-of-43,200 rows.  A client-side VIN filter on the
CMS side no longer exists — DMS filters server-side and CMS trusts the
answer.  This closes the "a fresh booking is invisible on the next GET"
defect (issue
`2026-09-10-scoped-service-history-get-reads-one-fixed-page-of-43200-dms-repair-orders`).
<!-- verify: grep -n "_dms_query = '?vehicle_vin=" modules/cms_ui/source/handlers/main_api/index.py -->


## Storage stack bucket naming convention

Captured 2026-06-03 from spec `2026-06-03-cms-storage-bucket-region-suffix/`.

S3 bucket names are GLOBALLY unique. Any CDK-declared bucket whose
physical name does not include a region/account suffix WILL collide
on deploy if the same `cms-{stage}` is ever deployed in two regions
of the same account (this surfaced as a clean-deploy harness
`BucketAlreadyExists` failure on 2026-06-03 against
`ap-northeast-1` while the live staging deploy held the bucket in
`us-west-2`).

### Required pattern

Globally-named buckets in `deployment/stacks/*.py` MUST suffix the
physical name with `-{self.region}-{self.account}`:

```python
# Wrong — collides cross-region in the same account
self.invoice_bucket = s3.Bucket(
    self, "ServiceInvoiceBucket",
    bucket_name=f"{construct_id}-service-invoices",
    ...
)

# Right — region+account suffix prevents global-namespace collision
self.invoice_bucket = s3.Bucket(
    self, "ServiceInvoiceBucket",
    bucket_name=f"{construct_id}-service-invoices-{self.region}-{self.account}",
    ...
)
```

This matches the existing convention in
`deployment/stacks/data_processing_stack.py:215` for
`cms-{stage}-transform-manifests-{region}-{account}`.

### Current buckets and their pattern

| Bucket | Stack | Suffix? |
|---|---|---|
| `cms-{stage}-storage-service-invoices-{region}-{account}` | `storage_stack.py:118` | ✓ (post 2026-06-03) |
| `cms-{stage}-transform-manifests-{region}-{account}` | `data_processing_stack.py:215` | ✓ |
| `cms-{stage}-storage-datalakebucket*` (CDK auto-name) | `storage_stack.py` | ✓ — CDK auto-name includes stack hash |
| ~~`cms-{stage}-vfo-knowledge-base-{region}-{account}`~~ | ~~`bedrock_agents_stack.py`~~ | (Retired 2026-09-06 per spec `2026-09-05-cms-vfo-teardown` — bucket deleted, stack removed) |

### Renaming a globally-named bucket (post-deploy of new pattern)

CFN treats `BucketName` as an immutable property; changing it requires
a resource replacement. The migration plan tested on 2026-06-03:

1. **Confirm bucket is empty** (or sync data to the new bucket first):
   ```bash
   aws s3 ls --summarize --recursive s3://<old-bucket-name> --region <region>
   aws s3api list-object-versions --bucket <old-bucket-name> --region <region>
   ```
   If non-empty: HALT, plan a sync step before deploy.
2. **Confirm `RemovalPolicy.RETAIN`** is set on the bucket (so CFN
   replaces, doesn't delete during update).
3. **Run `cdk diff`** to confirm exactly the BucketName property
   change is queued:
   ```bash
   cd deployment && \
     DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 CDK_DEFAULT_ACCOUNT=<account> \
     cdk diff cms-staging-storage --no-cli-pager
   ```
4. **Deploy non-interactively**:
   ```bash
   cd deployment && \
     DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 CDK_DEFAULT_ACCOUNT=<account> \
     cdk deploy cms-staging-storage --require-approval never --no-cli-pager 2>&1 | \
     tee ~/.cms/storage-bucket-rename/<run-id>/deploy-staging.log
   aws cloudformation wait stack-update-complete --stack-name cms-staging-storage --region us-west-2
   ```
5. **Post-deploy smoke check** (per `~/.kiro/steering/deploy-validation.md`):
   ```bash
   NEW_BUCKET=cms-staging-storage-service-invoices-us-west-2-<account>
   aws s3api head-bucket --bucket "$NEW_BUCKET" --region us-west-2
   aws s3api get-bucket-encryption --bucket "$NEW_BUCKET" --region us-west-2
   aws s3api get-bucket-versioning --bucket "$NEW_BUCKET" --region us-west-2
   aws s3api get-public-access-block --bucket "$NEW_BUCKET" --region us-west-2
   aws s3api get-bucket-lifecycle-configuration --bucket "$NEW_BUCKET" --region us-west-2
   # Confirm CFN export reflects new value:
   aws cloudformation describe-stacks --stack-name cms-staging-storage --region us-west-2 \
     --query "Stacks[0].Outputs[?OutputKey=='ServiceInvoiceBucketName'].OutputValue" --output text
   # Confirm old bucket is reachable as orphan (RETAIN honored):
   aws s3api head-bucket --bucket cms-staging-storage-service-invoices --region us-west-2
   # CloudWatch error smoke (5–10 min):
   aws logs filter-log-events --log-group-name "/aws/lambda/cms-staging-<lambda-name>" \
     --filter-pattern '"NoSuchBucket"' --region us-west-2 \
     --start-time $(python3 -c "import time; print(int((time.time()-300)*1000))")
   ```
   Non-zero exit on any failed check.
6. **Cleanup of the orphaned old bucket** — ONLY after the new
   bucket is confirmed healthy AND the old bucket re-confirmed empty:
   ```bash
   aws s3api delete-bucket --bucket cms-staging-storage-service-invoices --region us-west-2
   aws s3api head-bucket --bucket cms-staging-storage-service-invoices --region us-west-2
   # expected: 404 / NoSuchBucket
   ```

### Rollback

If a hidden consumer surfaces post-deploy (e.g., `NoSuchBucket` errors
in CloudWatch), prefer **fix-forward**: identify the consumer, point
it at the new bucket name, redeploy. A `git revert` is NOT a clean
rollback because the orphaned old bucket exists and CFN cannot
re-adopt it without manual `cdk import`. See
`.kiro/specs/2026-06-03-cms-storage-bucket-region-suffix/spec.md`
"Rollback path" for the full decision matrix.

## UI stack bucket naming convention

Same architectural defect class as storage-stack. The
`FrontendBucket` declared at `deployment/stacks/ui_stack.py:494-505`
historically used a 3-tier name resolution (per-stack context pin →
legacy global pin → `{construct_id}-frontend-{account}-{timestamp}`
fallback). The fallback omitted region; pinned context keys were
region-agnostic; cross-region deploys collided on S3's global
namespace.

Resolved 2026-06-03 by spec
`.kiro/specs/2026-06-03-cms-ui-frontend-bucket-region-suffix/`
(commit `d2eef32`).

### Required pattern

```python
# After (ui_stack.py post-spec)
self.frontend_bucket = s3.Bucket(
    self, "FrontendBucket",
    bucket_name=f"{construct_id}-frontend-{self.account}-{self.region}",
    block_public_access=s3.BlockPublicAccess.BLOCK_ALL,
    public_read_access=False
)
```

The deterministic `(construct_id, account, region)` tuple guarantees
global uniqueness; the timestamp + pin-back operator workflow is
removed. RemovalPolicy is left as CDK's `s3.Bucket` default
(`RETAIN`) so a future rename produces an orphan-and-replace
migration consistent with storage-stack.

### Current bucket inventory (post-rename)

| Bucket physical name | Defined in | Suffixed `-{account}-{region}`? |
|---|---|---|
| `cms-staging-ui-frontend-123456789012-us-west-2` | `ui_stack.py:498` | ✓ (post 2026-06-03) |
| ~~`cms-prod-ui-frontend-123456789012-us-east-1`~~ | `ui_stack.py:498` | **N/A — bucket and stack deleted 2026-09-04.** The pending-replacement warning below is moot: `cms-prod-ui` no longer exists, and the live bucket it referred to was emptied and deleted during the teardown. |

> **⚠️ The remainder of this section is ARCHIVED.** It documents an operator
> procedure against `cms-prod-ui` in `us-east-1`, a stack torn down on 2026-09-04
> per `.kiro/specs/2026-09-04-cms-prod-teardown/`. **CMS is single-environment;
> there is no prod stack to rename a bucket in.** The procedure is retained because
> the *pattern* — orphan-and-replace on a globally-named bucket — still applies to
> `cms-staging-*` and to any future re-created environment. Read the commands as
> illustrative, not runnable: every `--stack-name cms-prod-ui --region us-east-1`
> in what follows targets something that no longer exists.
> <!-- verify: aws cloudformation describe-stacks --stack-name cms-prod-ui --region us-east-1 -->

### Renaming a UI FrontendBucket (EXECUTED for prod — 2026-08-03/04)

**Status: complete. Retained here as the reference procedure, not as pending work.**

The prod rename fired on 2026-06-19 under the staging-to-prod promotion runbook; the
live bucket is `cms-prod-ui-frontend-<account-id>-us-east-1` (deterministic,
region-suffixed per `cross-region-namespace.md`). The pre-rename bucket
`cms-prod-ui-frontend-<account-id>-1777830107` — whose `1777830107` suffix was the
`int(time.time())` from the old non-deterministic naming — was the orphan left behind,
and it was deleted on 2026-08-04 after confirming it was unreferenced by any prod
CloudFormation stack and was not a CloudFront origin. It held 19 objects / ~30 MB of a
superseded frontend build; a manifest was captured before deletion.

Same shape as the storage-stack runbook above, with FrontendBucket
choreography:

1. **Pre-deploy guards**:
   ```bash
   # Confirm staging UAT smoke (or prod-equivalent) is steady
   curl -sSf -o /dev/null -w '%{http_code}\n' https://staging.YOUR-CLOUDFRONT-DOMAIN.example.com
   # Confirm stack is in a stable state
   aws cloudformation describe-stacks --stack-name cms-prod-ui --region us-east-1 \
     --query 'Stacks[0].StackStatus' --output text
   ```

2. **`cdk diff cms-{stage}-ui`** — confirm the FrontendBucket
   replacement cascade (BucketName property change, BucketPolicy
   replacement, OAC name regen, Distribution origin update,
   FrontendDeployment custom-resource invocation). HALT if scope
   exceeds expectations beyond already-merged-but-pending resources.

3. **Deploy**:
   ```bash
   export RUN_ID=$(date -u +%Y%m%dT%H%M%SZ)
   mkdir -p ~/.cms/ui-bucket-rename/${RUN_ID}
   cd deployment && source .venv/bin/activate && \
     DEPLOYMENT_STAGE=prod AWS_REGION=us-east-1 \
     cdk deploy cms-prod-ui --require-approval never --exclusively --no-cli-pager \
     2>&1 | tee ~/.cms/ui-bucket-rename/${RUN_ID}/deploy-prod.log
   aws cloudformation wait stack-update-complete --stack-name cms-prod-ui --region us-east-1
   ```

   **Expected duration**: ~2-15 min (dominated by CloudFront origin
   update propagation; observed 2 min on staging on 2026-06-03).

4. **Post-deploy validation** (smoke test per
   `~/.kiro/steering/deploy-validation.md`):

   ```bash
   NEW_BUCKET="cms-prod-ui-frontend-123456789012-us-east-1"
   aws s3api head-bucket --bucket "$NEW_BUCKET" --region us-east-1
   aws s3api get-public-access-block --bucket "$NEW_BUCKET" --region us-east-1
   aws s3 ls s3://${NEW_BUCKET}/ --recursive --summarize --region us-east-1 | tail -3
   aws s3api head-object --bucket "$NEW_BUCKET" --key runtimeConfig.json --region us-east-1
   # 60s sleep then CloudFront URL poll x2 (replace with prod-equivalent URL)
   sleep 60
   # CloudWatch NoSuchBucket scan across cms-prod-ui-* Lambda log groups (last 5 min)
   ```

5. **Cleanup of orphaned old bucket**:
   ```bash
   OLD_BUCKET="cms-prod-ui-frontend-123456789012-1777830107"
   # Drain UI assets (versioning OFF on FrontendBucket, so no version-list step)
   aws s3 rm s3://${OLD_BUCKET}/ --recursive --region us-east-1
   aws s3api delete-bucket --bucket "$OLD_BUCKET" --region us-east-1
   sleep 5
   aws s3api head-bucket --bucket "$OLD_BUCKET" --region us-east-1  # expect 404
   ```

### Staging-deploy precedent (2026-06-03 evidence)

The staging deploy of this convention (run-id `20260603T194307Z`) was
near-trivial because operator action had already deleted the
`cms-staging-ui-frontend-123456789012-1780338216` bucket prior to the
deploy (CFN had drift: stack template referenced a name that S3 said
didn't exist). The CFN REPLACEMENT created the new bucket and ended
the drift in a single operation; the FrontendDeployment uploaded UI
assets (21 objects, ~30 MB); CloudFront origin auto-repointed; total
duration ~2 min. CloudFront URL pre/post-deploy: 403 (auth-gated;
steady state — actual broken-origin state pre-deploy was invisible to
UAT because the gate fronts the response).

### Rollback

Same posture as storage-stack: prefer fix-forward. UI assets are a
build artifact, not the source of truth, so even a `git revert` +
re-deploy will produce a fresh upload to whatever bucket the construct
declares — no data loss risk. The orphaned old bucket (if any) is
cleanup-pending, not blocking.

## Customer Rebrand Migration (Prod Only)

**Status (2026-08-03):** The CMS engineering-persona demo was rebranded from real customer/OEM names to fictional equivalents per spec `2026-08-03-customer-rebrand`. The **visible-label rebrand is complete** (all UI, documentation, seed scripts updated). The **production DynamoDB migration has been applied and verified** (225/283 vehicles, 2/8 fleets).

### Rebrand Mapping

The following **visible display strings** were renamed to fictional equivalents:

| Display label used | Where |
|--------------------|-------|
| **Meridian** | All UI labels, seed scripts, documentation (EV OEM persona) |
| **Windrose** | Fleet names, vehicle model labels, documentation |
| **Trailwind** | Fleet names, vehicle model labels, documentation |
| **Cascadia** | CVX agent config, display strings ("Cascadia Fleet Services") |
| **Halcyon** (display only) | UI dealership labels ("AutoNation Halcyon"), vehicle model ("Halcyon Stratus") |

### What Remains Unchanged (Intentional)

The following **machine identifiers and factual data** are NOT renamed — renaming them would break live systems or falsify public-domain data:

- **Tenant slugs:** `cascadia`, `ford` remain as Cognito/DDB keys (renaming requires live claim rewrites — out of scope)
- **Fleet/Vehicle IDs:** `be6-prod-cohort-001`, `be07-test-fleet-001`, `VEH-BE6-*`, `VEH-BE07-*` VIN prefixes (225 prod vehicles reference these)
- **Model manifests:** `BE6-V12-PROD`, `BE07-V13-DEV` ECU config names (loaded by live Flink processors)
- **Historical audit trail:** `.kiro/specs/**` and `issues/**` retain original names for version-control history

These are recorded as architectural decisions in spec `2026-08-03-customer-rebrand/spec.md` § Decision, not oversights.

### Production Migration Script

> **⚠️ ARCHIVED — this migration can no longer run as written.** It targets
> `cms-prod-storage-vehicles` and `cms-prod-storage-fleets` in `us-east-1`, both
> **deleted 2026-09-04** with the rest of the prod environment (spec
> `.kiro/specs/2026-09-04-cms-prod-teardown/`). CMS is single-environment; the
> equivalent live tables are `cms-staging-storage-*` in `us-west-2`. Retained
> because the rebrand mapping above and the `--dry-run`/`--apply` discipline are
> still the reference pattern — but **substitute the staging table names and region
> before running anything below.**
> <!-- verify: aws dynamodb list-tables --region us-east-1 --query 'TableNames[?starts_with(@,`cms-prod-storage-`)]' -->

The prod DynamoDB migration was applied via `deployment/scripts/rebrand_visible_brand_values.py`:

**Purpose:** Update vehicle and fleet name fields in prod DynamoDB tables (`cms-prod-storage-vehicles`, `cms-prod-storage-fleets`) from legacy display values to Meridian/Windrose/Trailwind equivalents.

**Usage (dry-run, safe to preview):**

```bash
# Preview changes to vehicles table
DEPLOYMENT_STAGE=prod AWS_REGION=us-east-1 \
  python3 deployment/scripts/rebrand_visible_brand_values.py \
  --table cms-prod-storage-vehicles --region us-east-1 --dry-run

# Preview changes to fleets table
DEPLOYMENT_STAGE=prod AWS_REGION=us-east-1 \
  python3 deployment/scripts/rebrand_visible_brand_values.py \
  --table cms-prod-storage-fleets --region us-east-1 --dry-run
```

**Usage (apply changes — REQUIRES EXPLICIT `--apply` flag):**

```bash
# Apply to vehicles table
DEPLOYMENT_STAGE=prod AWS_REGION=us-east-1 \
  python3 deployment/scripts/rebrand_visible_brand_values.py \
  --table cms-prod-storage-vehicles --region us-east-1 --apply

# Apply to fleets table
DEPLOYMENT_STAGE=prod AWS_REGION=us-east-1 \
  python3 deployment/scripts/rebrand_visible_brand_values.py \
  --table cms-prod-storage-fleets --region us-east-1 --apply
```

**Behavior:**
- **Dry-run (default):** prints a table showing which rows WOULD be updated, with before/after values. No DDB writes.
- **Apply mode:** issues `update_item` calls for each eligible row. Before/after records are written to `rebrand_migration_<table>_<timestamp>.json` for audit/reversal.
- **Idempotent:** rows already at target values are skipped. Safe to re-run.
- **Attribute allowlist:** only `make` and `name` (vehicles table) or `name` (fleets table) are modified. Partition/sort keys, `fleetId`, `vehicleId`, `ecuConfigId` are never touched.

**Applied 2026-08-03:**
- `cms-prod-storage-vehicles`: 225 rows rebranded (name: "Legacy EV #NNNN" → "Meridian Windrose #NNNN", make: "<prior-value>" → "Meridian")
- `cms-prod-storage-fleets`: 2 rows rebranded (name: "BE 6 Production Cohort" → "Windrose Production Cohort", "BE.07 Validation Fleet" → "Trailwind Validation Fleet")
- Before/after records: `deployment/scripts/rebrand-migration-records/` (publish-excluded)

**Pre-deploy checklist (if re-running the migration):**

```bash
# Verify script syntax
python3 -c "import ast; ast.parse(open('deployment/scripts/rebrand_visible_brand_values.py').read()); print('✓ syntax OK')"

# Always dry-run first
DEPLOYMENT_STAGE=prod AWS_REGION=us-east-1 \
  python3 deployment/scripts/rebrand_visible_brand_values.py \
  --table cms-prod-storage-vehicles --region us-east-1 --dry-run

# Confirm output looks reasonable before --apply
```

### Public-Mirror Implications

**The public-mirror audit prerequisite is NOW SATISFIED** for the visible-label half. The CMS UI may now be deployed to a publicly-reachable CloudFront URL without customer brand exposure in user-facing labels. See `docs/SECURITY-AUDIT-FINDINGS.md` § "Remaining customer-specific surface" for the updated disposition.

**Scanner guards:** The `.publish-secrets-scan.yml` forbidden-strings entries are reintroduction guards for legacy display names. The fictional names (Meridian, Cascadia, Halcyon, Windrose, Trailwind) are public-safe and must NOT be added to the forbidden list.

---

## Deploy Commands

### ⚠️ Narrow make targets still synth the WHOLE app — read before picking a target

**Choosing a narrow target to limit blast radius does the opposite.** `deployment/app.py`
instantiates *every* stack regardless of which target you invoke, so any target —
`data-processing`, `deploy-simulation`, `deploy-connected-services`, anything — evaluates
`ui_stack.py`'s guards **and can deploy `cms-<stage>-ui` as a dependency**.

**On 2026-09-15 `make data-processing DEPLOYMENT_STAGE=staging` deleted six Federate
auto-provisioning resources** from `cms-staging-ui` — the provisioning Lambda, its role, policy
and alarm, and *both* the `PostConfirmation` and `PostAuthentication` Cognito triggers — leaving
`UserPool.LambdaConfig` empty for ~25 minutes on the public production surface. Sign-in kept
working; auto-provisioning of new Federate users did not. Full write-up:
`issues/2026-09-15-narrow-deploy-target-deleted-federate-auto-provisioning/`.

**Sourcing `config/<stage>.env` is necessary but NOT sufficient.** Three separate inputs are
required, and only `phase1` supplies all three:

| Input | How `ui_stack.py` reads it | Supplied by |
|---|---|---|
| `CLIENT_EXTRA_IDPS` | environment variable | `set -a; . config/<stage>.env; set +a` |
| `FEDERATE_CLIENT_ID` / `FEDERATE_OIDC_SECRET_VERSION_ID` | environment variables | `. scripts/load-federate-creds.sh` (reads them from the `FEDERATE_OIDC_SECRET_ID` secret; it never exports the client secret, see "Federate client secret" below) |
| `CMS_ENABLE_INTERNAL_AUTO_PROVISIONING` | **dotted CDK context key**, not the env var | **`phase1` only** — it translates env→context at `Makefile:765` |

That third row is the trap. The value *is* correctly set at `config/staging.env:87`, and
`set -a` exports it — but `ui_stack.py` reads a **CDK context key**, so nothing consumes the
exported variable and the provisioning resources synth away.

**Therefore: prefer `phase1` over any narrow target that can touch the ui stack.** It is the
wider deploy, and it is the safe one. If you must run a narrow target, use the full form:

```bash
cd deployment && ( set -a; . config/staging.env; set +a
  . scripts/load-federate-creds.sh
  make <target> DEPLOYMENT_STAGE=staging )
```

…and understand this still does **not** protect the provisioning resources. Verify afterwards:

```bash
aws cognito-idp describe-user-pool --user-pool-id <pool-id> --region us-west-2 \
  --query 'UserPool.LambdaConfig'
```

A non-empty `LambdaConfig` with both triggers means they survived. Empty means they were
deleted — restore with `make phase1`, which may first require clearing the orphaned log group
per `issues/2026-09-13-phase1-blocked-orphaned-provisioning-log-group/summary.md`.

#### Better than either: `--exclusively`, gated on a dependency-stack `cdk diff`

Added 2026-09-16. The advice above — "prefer `phase1`" — trades a 7-resource deletion for a much
larger blast radius, which is the wrong trade when all you want is one Lambda and two IAM
statements. There is a third option that is both narrow and safe.

**Why the trap exists at all**: CDK deploys not only the stacks you name but every stack they
depend on. `data_processing_stack.py` imports the CMS user-pool ARN via
`Fn.import_value(f'cms-{stage}-ui-user-pool-arn')`, so `cdk deploy cms-staging-data-processing`
also deploys `cms-staging-ui` — synthesised with only *that* target's context flags.
`--exclusively` (`-e`) tells CDK to deploy the named stack and **ignore dependency stacks**. Safe
whenever the dependency's exports already exist in the deployed stack, which is the normal case for
an update.

**The pre-flight is what makes this a decision rather than a hope.** Before any narrow deploy, diff
the dependency stack, not the one you are deploying:

```bash
cd deployment
CTX="$(...)"   # the full phase1 flag set, or just run the diff twice and compare
( set -a; . config/staging.env; set +a
  . scripts/load-federate-creds.sh
  cdk diff cms-staging-ui $CTX --profile default ) | grep -E '^\[-\]'
```

Any `[-]` line is a resource your narrow deploy would **delete**. Zero `[-]` lines means the
dependency stack is unaffected and the deploy is safe to scope narrowly.

> **If that diff dies with `FileExistsError: ... deployment/stacks/.build/<name>`, do not delete the
> directory.** Two concurrent CDK invocations share that asset-staging path regardless of `--output`,
> so the likeliest cause is another session mid-synth, and deleting it corrupts their run. Check
> first: `ps aux | grep -E 'cdk|app\.py' | grep -v grep`. If a live process appears, wait. Filed as
> `issues/2026-09-16-concurrent-cdk-synth-collides-on-shared-build-dir/`.

Worked example, 2026-09-16, deploying only the campaign-ownership guard:

| Invocation | `cms-staging-ui` diff |
|---|---|
| `make data-processing` (with `staging.env` + Federate creds — the documented form above) | **7 removals** — both Cognito triggers, ProvisioningLambda, its role, policy, alarm, plus an orphaned log group |
| same, plus the full 13-flag `phase1` context set | 0 removals, but **3 unwanted modifications** — a `FrontendDeployment` replacement that would overwrite whatever `ui-quick-deploy` last shipped, an unrelated Lambda's code asset from a concurrent change, and a cosmetic MSK output reorder |
| `cdk deploy cms-staging-data-processing --exclusively $CTX` | **untouched** |

The third row is the one to copy:

```bash
cd deployment && ( set -a; . config/staging.env; set +a
  . scripts/load-federate-creds.sh
  cdk deploy cms-<stage>-<stack> --exclusively $CTX \
    --require-approval never --profile default )
```

Confirm the changeset is what you expect *before* running it — for that deploy it was 0 removals,
0 new resources, 4 modifications (two IAM statements, one env var, the code asset).

**Then verify the artifact, not the exit code.** A clean `cdk deploy` says CloudFormation
succeeded, not that your change is live. Check the deployed thing directly — Lambda
`LastModified` moved, the new env var is present, the new IAM statement appears in the role's
inline policy, an unauthenticated probe still returns 401 so the authorizer survived, and
CloudWatch is clean for ten minutes after. See
`~/.kiro/steering/deploy-validation.md` § "Committed, deployed, and live-verified are three
different claims".

**After a by-hand or `--exclusively` `cms-<stage>-ui` deploy, refresh and check the runtime
config.** The stack writes its own `runtimeConfig.json`, which lacks `vsaApiEndpoint`,
`dmsUiOrigin` and `dmsApiEndpoint`; only `make regenerate-runtime-config` writes them, and
`make phase1` runs it for you. Follow the deploy with
`make regenerate-runtime-config DEPLOYMENT_STAGE=<stage>` and then
`make verify-served-runtime-config DEPLOYMENT_STAGE=<stage> REQUIRE_UI_STACK=1`, which exits
non-zero when the served file lacks a key the generator writes for the stage
(`issues/2026-10-17-ui-deploy-skipped-runtime-config-refresh/`). It prints "Not applicable"
and exits 0 when `COGNITO_DOMAIN` is unset for the stage, or when `cms-<stage>-ui` doesn't
exist and `REQUIRE_UI_STACK=1` isn't given; with it, a missing ui stack (usually a region or
profile that differs from the deploy's) exits non-zero.

**Related known gap**: the guard meant to catch context-threading defects
(`deployment/stacks/tests/test_cdk_context_key_threading.py`) covers 3 of the 22 Makefile targets
that run `cdk deploy` and models no dependency-stack deploys, so it is green for every case in the
table above. Filed as `issues/2026-09-16-context-key-lint-covers-3-of-19-deploy-targets/` — the
issue slug says 19 because that was the count when it was filed; the denominator has since grown
to 22 and will keep growing, which is the point. Adding `--exclusively` to narrow targets would
make that guard's model true as a side effect.

<!-- verify: cd deployment && awk '/^[a-zA-Z0-9_.-]+:/ && $1 != ".PHONY:" {t=$1} /cdk deploy/{if(t!="")print t}' Makefile | sort -u | wc -l -->


### Federate client secret

The template never carries the Federate OIDC `client_secret`. `ui_stack.py` writes a
CloudFormation dynamic reference into `AmazonFederateIdP` `ProviderDetails.client_secret`:
`{{resolve:secretsmanager:<FEDERATE_OIDC_SECRET_ID>:SecretString:client_secret::<version-id>}}`
(`deployment/stacks/federate_oidc.py`, issue `issues/2026-12-08-federate-secret-in-ui-template/`).
`make phase1` and `scripts/load-federate-creds.sh` pass `FEDERATE_CLIENT_ID`,
`FEDERATE_OIDC_SECRET_ID` and the secret's AWSCURRENT `FEDERATE_OIDC_SECRET_VERSION_ID`; neither
exports the secret.

- **After rotating the secret**, run `make phase1`: the new version id changes the template, so
  CloudFormation pushes the new value to Cognito. CloudFormation does not re-read a reference whose
  text is unchanged, which is why the version is pinned. Rotation steps:
  `issues/2026-12-08-federate-secret-in-ui-template-secret-rotation/report.md`.
- **`FEDERATE_CLIENT_SECRET` is not an input.** Set without `FEDERATE_OIDC_SECRET_ID`, synth fails;
  set alongside it, it is ignored with a warning.
- **Check a deployed stack** (read-only, exit 0 = PASS):
  `.venv/bin/python scripts/check_federate_template_reference.py --stage staging --check-cognito`.
  `--synth-dir cdk.out` checks a local synth instead.
- **Don't `cdk diff` the UI stack while the deployed template still holds a literal**: diff
  prints the old value.

### Staging (us-west-2)

```bash
bash deployment/scripts/preflight-staging.sh  # ~30s, read-only
make -C deployment staging-deploy            # ~45 min, real AWS resources
```

**Expected outcome:**
- All 12 CMS staging stacks (`data-processing`, `storage`, `iot`, `ui`, `msk`, `telemetry-integration`, `flink`, `fleetwise`, `simulation`, `commands`, `ws-fanout`, `tco`) in `CREATE_COMPLETE` or `UPDATE_COMPLETE` state in us-west-2
- CloudWatch logs show no `ERROR` or `Traceback` in the last 2 minutes
- Estimated daily cost while running: ~$50–$150/day (MSK ~$15–$30, Flink ~$10–$20, 3x NAT Gateway ~$4, rest negligible)

**Deploy ordering and cautions** (per spec `2026-06-18-cms-fwe-decoder-manifest-bucket-resolution`):
- **FWE decoder manifest is stack-managed and versioned:** the manifest (`DecoderManifest.bin`) is committed at `deployment/fwe-config/DecoderManifest.bin` and deployed into the Flink jar bucket via CDK `BucketDeployment` on every `cms-<stage>-flink` deploy. Each build has a content-derived `sync_id` (`cms-fleet-v3@<hash>`); the data-processing API and the commands Lambda name the build that the `CURRENT_BUILD` item (`cms-<stage>-decoder-manifest`, pk `DECODER#cms-fleet-v3#1`) points at, and FWE refuses a command that names a build it doesn't run. To change the manifest (spec `2026-12-01-fwe-campaign-sync-correctness`):
  0. Before any change: `--check deployment/fwe-config/DecoderManifest.bin` must pass (DynamoDB builds the committed binary), and save the decoder rows step 1 will add or change (`aws dynamodb query` on pk `DECODER#cms-fleet-v3#1`) for the rollback.
  1. Seed the decoder rows the change needs. CAN rows come from the DBC through `seed_decoder_and_campaign.py`. For the fault/status signals 300-323 and `Vehicle.MultiRisingEdgeTrigger` (324), once per stage: `python3 deployment/scripts/seed_diag_fault_signals.py --stage <stage> --region <region>` (dry run), then again with `--apply`; it needs catalog IDs 300-323 present, also writes MRET's catalog row, writes only absent rows and refuses if an existing row differs.
  2. `python3 deployment/scripts/generate_decoder_manifest.py --stage <stage> --region <region> --snapshot-only --out deployment/fwe-config/DecoderManifest.bin` writes the build's name snapshot to DynamoDB and the binary, and leaves the pointer alone. `--check <file>` compares a build from DynamoDB with a binary and writes nothing.
  3. Commit the binary, then deploy `cms-<stage>-flink`, which copies it to S3.
  4. As soon as step 3's deploy finishes: `python3 deployment/scripts/generate_decoder_manifest.py --stage <stage> --region <region> --publish-pointer` moves the pointer; it refuses unless S3 holds this build. Between steps 3 and 4, and for a minute or two after (the commands Lambda caches the pointer for 60 s, and some cars haven't activated the new build yet), cars can refuse actuator commands as out of sync; a retry after the rollout succeeds.
  5. Check: each running car logs `FWE activated Decoder Manifest: cms-fleet-v3@<new hash>`, and `--check deployment/fwe-config/DecoderManifest.bin` passes. Rollback: restore the previous S3 object version and the previous `CURRENT_BUILD` item, revert the binary commit, and remove or restore the decoder rows step 1 wrote (from step 0's copy), then confirm `--check deployment/fwe-config/DecoderManifest.bin` passes. Without the last part, DynamoDB still builds the rolled-back manifest, and the next default-mode generator run (any target below) publishes it again.

  `make seed-fleetwise` seeds first, then builds: `seed_decoder_and_campaign.py`, then `seed_diag_fault_signals.py --apply` (the 300-323 rows and `Vehicle.MultiRisingEdgeTrigger`, 324), then `seed_edge_interface_signals.py --apply` (OBD PID rows, SOME/IP custom rows, the StoredDataUploadRequest CAN row, and the seven SOME/IP actuator rows 1331-1337; 98 rows on a fresh stage), then `generate-and-upload-decoder-manifest`, which runs the generator in its default mode (snapshot, direct S3 upload, pointer move), once. <!-- verify: make -n -C deployment seed-fleetwise DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 | grep -nE 'seed_decoder_and_campaign|seed_diag_fault_signals|seed_edge_interface_signals|generate_decoder_manifest' --> These targets run it: `seed-fleetwise`, `phase-seeds`, `deploy-all` and so `staging-deploy` (through `phase-seeds`), `seed-all-demo-data`, `bootstrap-demo` and `inject-everything` (`deployment/scripts/tests/test_makefile_seed_fleetwise_order.py`). They are for a new stage. A new stage gets the same build as staging (`cms-fleet-v3@2f4af75e458c`, with 345 IDs). <!-- verify: grep -nE 'edge_out\["write"\] ==|built.sync_id ==' deployment/scripts/tests/test_seed_fleetwise_rows_converge.py --> On a stage whose DynamoDB rows build the committed binary (`--check deployment/fwe-config/DecoderManifest.bin` passes), a run produces the same build and ID and changes nothing, so run that check before any of these targets; if it fails, finish or roll back the manifest change first. `seed_diag_fault_signals.py --apply` and `seed_edge_interface_signals.py --apply` each refuse (and the target stops) if an existing row differs from their plan.

  **Do NOT use out-of-band manual uploads** — they cause bucket drift (the 2026-06-18 staging outage).
- **Deploy ordering:** always deploy `cms-staging-flink` (carries the manifest and Java processor changes) **before** `cms-staging-simulation` (uses the same manifest). As of 2026-09-25 (`2026-09-25-cms-fleetwise-consolidation`), `cms-staging-fleetwise` deploys unconditionally and should be deployed before or with `cms-staging-simulation` to ensure the FWE decoder is available to agents before they launch.
- **ASG no-reset:** the `FweASG` in `cms-staging-simulation` no longer has an explicit `desired_capacity`, so `cdk deploy cms-staging-simulation` will NOT reset the ASG and bounce agents. Live desired count is managed by ECS managed scaling (min=1, max=3).
- **FWE sim + agent co-location:** simulator and agent tasks now co-locate on the same EC2 instance via ECS placement constraint (same vcan bus = same host). If placing the simulator fails (agent instance full), the Lambda logs a retry-able error and does NOT silently separate them to different instances.
- **UI domain alias warning:** do NOT `cdk deploy cms-staging-ui` without the domain context set in `cdk.context.json` (keys `uiCustomDomain`, `uiCustomDomainCertArn`). Omitting both keys drops the staging alias and CloudFront reverts to the default `*.cloudfront.net` URL, breaking the external staging gate. See § "UI custom domain — and the cross-region guard" below for the full context.

**Eval-user stack is provisioned automatically** as part of `make deploy-all` (and therefore `make staging-deploy`). The chain runs the dedicated `deploy-eval-user` Makefile target after `phase-services`; on non-staging stages it prints a skip line and is a no-op (the stack itself raises if `DEPLOYMENT_STAGE != 'staging'`, and the Make target is `ifeq`-gated so prod-deploy never invokes `cdk deploy` for it).

After staging-deploy completes you should see:

```
🔐 Deploying cms-staging-eval-user (Tier-3 eval pipeline user)
✅  cms-staging-eval-user
Promoting cms-eval-runner password to permanent...
✅ Eval-user password promoted to permanent
✅ Eval-user stack deployed and password promoted to permanent
```

Cognito does not allow setting permanent passwords at create time via CloudFormation, so the post-deploy `aws cognito-idp admin-set-user-password --permanent` call is owned by the `set-eval-user-password` target. It is idempotent (PUT semantics) — safe to re-run on every deploy. The auto-generated Secrets Manager value (`cms-staging-eval-runner-password`) is the source of truth.

To re-promote the password manually after a secret rotation or out-of-band reset, run:

```bash
cd deployment && make set-eval-user-password \
  DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 AWS_PROFILE=default
```

Tier 3 evals will authenticate cleanly. The eval runner does NOT need AWS credentials — it uses the public app client ID via `cognito-idp:initiate-auth`.

### Post-deploy WebSocket smoke test (staging)

The staging UI WebSocket API (`cms-staging-ui-ws`, route `/live`) is critical for the iOS companion app and live-state dashboards. Confirm it works after every staging deploy — the iOS UAT session 2026-05-28 surfaced an IAM gap (issue `2026-05-28-cms-staging-ws-502-iam-gap`) that returned HTTP 502 silently for 2 days because nobody backend-tested the WS Lambda.

```bash
WS_LOG_GROUP=/aws/lambda/cms-staging-ui-WSHandler1D31D9FC-m4XzbMJs3ZoV
START_MS=$(python3 -c "import time; print(int((time.time()-120)*1000))")

# After 60s of normal traffic, the WS Lambda should have zero ERROR/Traceback events.
sleep 60
aws logs filter-log-events \
  --log-group-name "$WS_LOG_GROUP" \
  --start-time "$START_MS" \
  --filter-pattern '?ERROR ?Traceback ?AccessDenied' \
  --region us-west-2 --limit 5 \
  --query 'events[].message' --output text
# expected: empty output. Anything else = the Lambda is failing — investigate before declaring deploy successful.
```

If the deploy modified `cms-staging-ui` resources, also confirm the existence of the DynamoDB grants on the WS handler role (CDK should always synth them; this is a guardrail against IAM drift):

```bash
aws iam get-role-policy --role-name $(aws iam list-roles \
  --query 'Roles[?starts_with(RoleName,`cms-staging-ui-WSHandlerServiceRole`)].RoleName | [0]' --output text) \
  --policy-name $(aws iam list-role-policies --role-name $(aws iam list-roles \
    --query 'Roles[?starts_with(RoleName,`cms-staging-ui-WSHandlerServiceRole`)].RoleName | [0]' --output text) \
    --query 'PolicyNames[0]' --output text) \
  --query 'PolicyDocument.Statement[?Action[?contains(@,`dynamodb:PutItem`)]]' --output table
# expected: one row with the dynamodb actions on the cms-staging-storage-ws-connections table.
```

### Demo credential rotation

As of 2026-08-05, demo Cognito credentials (`FleetManager@example.com`, `service-advisor@example.com`, etc.) are managed in AWS Secrets Manager, not CloudFormation. CMS is single-environment, so there is one secret:

- **Staging** (the only environment): `cms-staging-demo-user-password` (us-west-2)

> The former prod counterpart `cms-prod-demo-user-password` (us-east-1) no longer
> exists — the prod environment was torn down per spec
> `.kiro/specs/2026-09-04-cms-prod-teardown/`. The only `cms-prod` secrets that
> outlived the teardown are `cms-prod-demo-persona-passwords` and
> `cms-prod-federate-oidc`, both scheduled for deletion on 2026-10-05.
>
> <!-- verify: aws secretsmanager list-secrets --region us-east-1 --include-planned-deletion --query 'SecretList[?starts_with(Name,`cms-prod`)].[Name,DeletedDate]' --output text -->

**Retrieving the current credential:**

```bash
aws secretsmanager get-secret-value --secret-id cms-staging-demo-user-password \
  --region us-west-2 --query SecretString --output text
```

**Rotating to a new credential:**

```bash
# Generate a new random password (24 chars, satisfies Cognito pool policy)
NEW_PASSWORD=$(aws secretsmanager get-random-password \
  --password-length 24 --require-each-included-type \
  --query SecretString --output text)

# Update the secret (creates a new version)
aws secretsmanager put-secret-value \
  --secret-id cms-staging-demo-user-password \
  --secret-string "$NEW_PASSWORD" \
  --region us-west-2

# Trigger a stack update to apply the password
# The custom resource is keyed to the secret version ID, so a new version
# causes CloudFormation to send an Update event and re-set the password.
make -C deployment staging-deploy DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2
```

**Confirming the rotation:**

The rotation is complete when `UserLastModifiedDate` for `FleetManager@example.com` changes:

```bash
# Before rotation, note the initial timestamp
aws cognito-idp admin-get-user --user-pool-id "<user-pool-id>" \
  --username FleetManager@example.com --region us-west-2 \
  --query UserLastModifiedDate --output text

# After the stack update completes, this timestamp will be newer
aws cognito-idp admin-get-user --user-pool-id "<user-pool-id>" \
  --username FleetManager@example.com --region us-west-2 \
  --query UserLastModifiedDate --output text
# expected: timestamp later than the baseline
```

**Troubleshooting: "already scheduled for deletion"**

If a teardown + redeploy cycle is attempted while a secret is in the deletion blackout window (Secrets Manager deletes named secrets after 7–30 days):

```
InvalidRequestException: Secret … already scheduled for deletion
```

**Resolution:**
- Option 1: Wait out the deletion window (typically 7 days; check the console for the deletion date).
- Option 2: Force-delete the secret before redeploying (this is irreversible and is appropriate only for demo credentials):

```bash
aws secretsmanager delete-secret --secret-id cms-staging-demo-user-password \
  --force-delete-without-recovery --region us-west-2
```

Then redeploy:

```bash
make -C deployment staging-deploy DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2
```

### Driver and VSA Cognito seeding (staging)

After a fresh staging deploy (or whenever drivers/Cognito need to be re-seeded
to match the current vehicle fleet), follow this sequence. Established
2026-05-30 by spec
`.kiro/specs/2026-05-29-staging-drivers-simulator-cognito-parity/`.

**Prereqs:**

- VSA user pool `us-west-2_YOUR_POOL_ID` exists in account `123456789012`,
  us-west-2. The pool is provisioned externally to CMS (in CVX); CMS only
  consumes it via CDK context `vsaUserPoolId` (see `deployment/cdk.json`).
- The pool's three required custom attributes (`custom:driverId`,
  `custom:tenantId`, `custom:vehicleId`) all exist by name. `custom:driverId`
  and `custom:tenantId` are **immutable** — see "Operational rule: VSA pool
  immutability" below.
- `cms-staging-storage-vehicles` table is non-empty. The seed script
  scales `NUM_DRIVERS` to `vehicle_count + ceil(0.20 * vehicle_count)`
  (active + 20% bench).

**Commands (run in order):**

```bash
# 1. (Optional) Audit phantom drivers from any prior simulator runs.
#    Phantoms match the legacy `^DRV-\d{10}-[A-Z0-9]{4}$` pattern that the
#    pre-2026-05-29 simulator produced when the drivers table was empty.
DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 \
  python3 deployment/scripts/cleanup_phantom_drivers.py --dry-run

# 2. (If step 1 reported phantoms) delete them.
DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 \
  python3 deployment/scripts/cleanup_phantom_drivers.py --apply

# 3. Seed driver records into `cms-staging-storage-drivers`. Vehicle-aware
#    mode draws `assignedVehicleId` from the real vehicles table (no
#    `VEH-NNNN` synthetic IDs). Idempotent for a fixed RANDOM_SEED.
make -C deployment seed-drivers \
  DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2

# 4. Sync active drivers into the VSA pool. The Makefile target reads
#    `vsaUserPoolId` from `deployment/cdk.json` and exports it as
#    `VSA_USER_POOL_ID` for the seed script.
make -C deployment seed-driver-users \
  DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2

# 5. (Optional) Reconcile any pre-existing trips against the new
#    drivers table. Always dry-run first.
DRIVERS_TABLE=cms-staging-storage-drivers \
TRIPS_TABLE=cms-staging-storage-trips \
SAFETY_EVENTS_TABLE=cms-staging-storage-safety-events \
AWS_REGION=us-west-2 \
  python3 deployment/scripts/reconcile_trip_driver_ids.py --all --dry-run

# 6. (If step 5's diff is reasonable) apply the reconciliation.
DRIVERS_TABLE=cms-staging-storage-drivers \
TRIPS_TABLE=cms-staging-storage-trips \
SAFETY_EVENTS_TABLE=cms-staging-storage-safety-events \
AWS_REGION=us-west-2 \
  python3 deployment/scripts/reconcile_trip_driver_ids.py --all
```

**Verify each step:**

```bash
# After step 3 — driver count should equal NUM_DRIVERS target
aws dynamodb scan --table-name cms-staging-storage-drivers --select COUNT \
  --region us-west-2 --query 'Count'

# After step 3 — every active driver has assignedVehicleId pointing
# at a real staging vehicle
aws dynamodb scan --table-name cms-staging-storage-drivers \
  --projection-expression 'driverId,assignedVehicleId,#s' \
  --expression-attribute-names '{"#s":"status"}' \
  --region us-west-2 --output table

# After step 4 — Cognito user count ≥ active driver count
aws cognito-idp list-users --user-pool-id us-west-2_YOUR_POOL_ID \
  --region us-west-2 --query 'Users | length(@)'

# After step 4 — sample one user's custom attributes
aws cognito-idp admin-get-user --user-pool-id us-west-2_YOUR_POOL_ID \
  --username <email> --region us-west-2 \
  --query 'UserAttributes[?starts_with(Name,`custom:`)]'
```

**Operational rule: VSA pool immutability.** `custom:driverId` and
`custom:tenantId` are immutable on the staging pool (see decisions log in
`.kiro/specs/2026-05-29-staging-drivers-simulator-cognito-parity/decisions.md`,
"Decision A — Option 3 accepted"). The seed script populates these
attributes on user **creation** only; in-place updates of these fields are
not possible. If a driver's `driverId` mapping changes (rare — would
require both a `RANDOM_SEED` change and a vehicle-pool change), the
operator must **delete the affected pool user manually first**, then re-run
`make seed-driver-users`. `custom:vehicleId` is mutable and supports
in-place driver-swaps-vehicle.

**Troubleshooting:**

- **`Invalid length for parameter UserPoolId, value: 0`** from the
  seed-driver-users script or from the CMS UI account-status Lambda →
  `VSA_USER_POOL_ID` env var is empty. Confirm `deployment/cdk.json`
  context block contains `"vsaUserPoolId": "us-west-2_YOUR_POOL_ID"`. After
  edits to `cdk.json`, re-deploy `cms-staging-ui` to refresh the Lambda's
  environment.
- **Schema mismatch on the VSA pool** (custom-attribute missing or wrong
  mutability) → file an issue. The pool is owned externally to CMS.
  Mutability cannot be flipped in-place; resolution is either
  add-mutable-companion-attributes or delete-and-recreate the pool. Both
  are out of scope for the standard seed flow.
- **Empty vehicles table** → `seed-drivers` falls back to its synthetic
  `VEH-NNNN` pool (with a warning) and the Cognito sync becomes
  meaningless because `custom:vehicleId` won't match any real vehicle.
  Run `make seed-vehicles DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2`
  first.

### Demo fleet seeding (generic vs customer-tenant)

`make seed-all-demo-data` runs `seed-generic-fleets` as the very first
step in the chain. It writes a small obviously-synthetic fleet hierarchy
to `cms-{stage}-storage-fleets`, `cms-{stage}-storage-vehicles`, and
`cms-{stage}-storage-fleet-enrollment` so the UI renders fleet pages on
first load and `tests/e2e/test_clean_deploy.py::test_S6` (≥ 1 row in
each of those tables) sees the expected demo content after a clean
deploy.

The default seeder ships ~3 fleets and ~18 vehicles with non-branded
names (e.g., `Demo Logistics Co.`, `Reference Fleet Demo`,
`Sample Fleet Operations`) and synthetic make/model strings (e.g.,
`DemoMotors Voyager 1000`, `AcmeAuto Hauler 350`). Fleet IDs use the
distinct `FLT-DEMO-*` prefix, and each vehicle's `vehicleId` is its VIN,
taken from the seeder's own `gen` block (`MRDN` + (4,000,000 + seq) as 13
digits, `revin_map.py`), so the seed co-exists cleanly with any
customer-tenant fleet seed scripts on internal staging without
ConditionExpression collisions. The script
mirrors the shape of any internal customer-specific fleet seeder
(`seed_engineering_fleets.py` is the model: same DDB tables, same
`put_fleet` / `put_vehicle` / `put_enrollment` helpers, same idempotent
ConditionExpression pattern, customer-specific brand and IDs only).

Customers may replace `seed_generic_fleets.py` with their own
customer-tenant fleet seed; the generic version is the public-mirror
default. Two common adoption patterns:

1. **Replace in place** — edit `deployment/scripts/seed_generic_fleets.py`
   to ship customer fleets/vehicles. Re-running `make seed-generic-fleets`
   is idempotent (ConditionExpression on first writes; `--force` flag for
   explicit overwrite). Best for customers who don't need to keep the
   generic content.
2. **Add a sibling seeder** — author a new
   `deployment/scripts/seed_<customer>_fleets.py` mirroring the
   shape of `seed_generic_fleets.py`, add a Makefile target
   (`seed-<customer>-fleets`), and chain it into `seed-all-demo-data`
   alongside the generic seeder. Use your own fleet ID prefix and VIN
   range (the generic seeder uses `FLT-DEMO-*` and the `gen` VIN block);
   each vehicle's `vehicleId` is its VIN. Best for customers
   who want both demo and customer-tenant content side-by-side, or who
   need to keep customer content out of public-mirror'd source via
   `.publish-exclude`.

**Run manually (idempotent):**

```bash
DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 \
  python3 deployment/scripts/seed_generic_fleets.py --dry-run

DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 \
  python3 deployment/scripts/seed_generic_fleets.py
```

**Verify after seed:**

```bash
aws dynamodb scan --table-name cms-staging-storage-fleets \
  --region us-west-2 --select COUNT --query 'Count'   # → 3 (or more if other fleet seeders ran)
aws dynamodb scan --table-name cms-staging-storage-vehicles \
  --region us-west-2 --select COUNT --query 'Count'   # → ≥ 18
aws dynamodb scan --table-name cms-staging-storage-fleet-enrollment \
  --region us-west-2 --select COUNT --query 'Count'   # → ≥ 18
```

### Stage-1 demo fleets (CMS→ADP convergence)

Separate from the generic seeder above. ADP spec `2026-09-30-cms-adp-convergence-stage1`
(Group 6, run 2026-10-06) enrolled four demo fleets from the ADP manifest
`platform-foundation/source/data-products/cohort-vins-demo-fleets-stage1.txt` (ADP repo):
`demo-rental-carshare` 3,000 vehicles, `demo-lastmile-delivery` 800, `demo-field-service`
300, `demo-city-public` 150. 4,143 of them are new vehicle rows for VINs from ADP's
`dimensions.vins`; the other 107 are the CMS vehicles that existed before, moved out of
their old fleets (which are now empty). Live staging after the run: 12 fleets, 4,250
vehicles, 4,250 enrollments, 1,257 drivers (1,245 seeded for the delivery, field and city
fleets, plus 12 that already existed; rental has none). Vehicles are `connectionStatus=disconnected`,
so live screens show them as not connected unless a simulation runs for them.
<!-- verify: for t in fleets vehicles fleet-enrollment drivers; do aws dynamodb scan --table-name cms-staging-storage-$t --region us-west-2 --select COUNT --output json | jq -r --arg t $t '"\($t) \(.Count)"'; done -->

The scripts (both dry run unless `--apply`; both refuse another account):

```bash
# Enrollment, one phase per --apply: fleets, then adp-dense, then cms-existing.
python3 deployment/scripts/enroll_demo_fleets_stage1.py --stage staging --account-id <account>
python3 deployment/scripts/enroll_demo_fleets_stage1.py --stage staging --account-id <account> \
  --expected-manifest-sha256 <printed by the dry run> --apply --phase fleets
#   ... --apply --phase adp-dense --gates-met
#   ... --apply --phase cms-existing --gates-met
python3 deployment/scripts/enroll_demo_fleets_stage1.py --stage staging --account-id <account> --verify
#   → "0 new, 4250 already enrolled"; --rollback <phase> undoes a phase from its run records

# Drivers
DEPLOYMENT_STAGE=staging python3 deployment/scripts/seed_demo_fleet_drivers.py --apply --account-id <account>
```

### Managed-fleet history top-up (`cms-<stage>-managed-history-topup`)

A daily Lambda that tops up generated trip and safety-event history for the four demo fleets
above (`deployment/stacks/managed_history_topup_stack.py`, handler
`deployment/scripts/managed_history_topup_handler.py`, which runs
`backfill_managed_fleet_history.py --mode topup`). One EventBridge rule at 05:00 UTC starts one
invocation per fleet; each run re-plans the 7 days before its run date, so a missed day heals on
its own for 6 more days.
<!-- verify: grep -n -A5 '_DEMO_FLEETS = (' deployment/stacks/managed_history_topup_stack.py; grep -n 'cron(minute=\|^_CATCHUP_DAYS\|^_INVOCATIONS_WINDOW' deployment/stacks/managed_history_topup_stack.py -->

The 90-day backfill before it, this top-up and the live tier are demo stand-ins for a fleet's
real feeds: they fill CMS with the history a real fleet's systems would record. What a customer
copies is the flow to ADP and the coverage records (ADP spec `2026-10-04-cms-adp-convergence-stage2`;
see [README § CMS → ADP history](../README.md#cms--adp-history-stage-2)). The backfill's runbook is
[`runbooks/managed-fleet-history-backfill.md`](runbooks/managed-fleet-history-backfill.md).

It is not part of `make phase1` or any Makefile target. `app.py` builds it only with
`-c managed_history_topup=true`, and it needs these context keys:

| Context key | Value |
|---|---|
| `managed_history_topup` | `true` (otherwise the stack isn't synthesized) |
| `managed_history_topup_library_bucket` | the bucket holding the route library artefact |
| `managed_history_topup_library_key` | the key you uploaded the artefact under (staging uses `route-library/v1.0/<digest>/route_library.json.gz`; SSE-S3, since the role has no KMS grant) |
| `managed_history_topup_library_digest` | `digest` from `deployment/config/route_library/manifest.json` |
| `managed_history_topup_schedule_enabled` | `true` to turn the 05:00 rule on. **Default false: the rule is created DISABLED**, so a deploy that leaves this out switches the daily runs off. |

The rental fleet's runs also need ADP's Lake Formation grant for this stack's Lambda role (read on
the `booking_requests` table in `adp_<stage>_fleet_rebalance`), deployed from the ADP side.

**Deploy it on its own.** Synthesizing through `app.py` builds every stack, and the UI stack
refuses to synthesize without `make phase1`'s context (Federate credentials and the rest), so
synthesize only this stack with a small script, then deploy what you synthesized. From a clean
worktree of the commit you deploy (with `deployment/.venv` available). The script is written for
staging; change the stack id, `stage` and region for another stage:

```bash
cd deployment
cat > /tmp/synth_topup.py <<'EOF'
"""Synthesize only cms-<stage>-managed-history-topup, as app.py builds it (no AWS calls)."""
import json, sys
from pathlib import Path
import aws_cdk as cdk
sys.path.insert(0, str(Path.cwd()))
from stacks.managed_history_topup_stack import ManagedHistoryTopupStack

out, sched, account, bucket = sys.argv[1:5]
ctx = json.loads(Path("cdk.json").read_text())["context"]   # feature flags change the template
digest = json.loads(Path("config/route_library/manifest.json").read_text())["digest"]
ctx.update({
    "managed_history_topup": "true",
    "managed_history_topup_library_bucket": bucket,
    "managed_history_topup_library_key": f"route-library/v1.0/{digest}/route_library.json.gz",
    "managed_history_topup_library_digest": digest,
    "managed_history_topup_schedule_enabled": sched,
})
app = cdk.App(outdir=out, context=ctx)
ManagedHistoryTopupStack(app, "cms-staging-managed-history-topup", stage="staging",
    env=cdk.Environment(account=account, region="us-west-2"),
    description="Guidance for Connected Mobility (SO9618) - Managed Fleet History Top-up")
app.synth()
EOF
.venv/bin/python /tmp/synth_topup.py /tmp/topup-out true <account> <library-bucket>

# Read-only first: what this deploy changes.
cdk diff --app /tmp/topup-out cms-staging-managed-history-topup --exclusively --method=template
# Then deploy exactly what you inspected.
cdk deploy --app /tmp/topup-out cms-staging-managed-history-topup --exclusively --require-approval never
```

Deploy outside 04:00–06:15 UTC so the deploy can't overlap the 05:00 runs. **The diff always shows
the Lambda's `Code` as changed**: every synth reinstalls the pinned PyYAML and tzdata with pip, which
writes freshly timestamped `__pycache__/*.pyc` files, so two synths of the same commit give different
asset hashes. Compare by content instead: download the live zip
(`aws lambda get-function --query Code.Location`), unzip it and the new asset (`/tmp/topup-out/asset.*`),
and `diff -rq -x __pycache__ -x RECORD` them. Real changes come only from the files `_bundle_lambda()`
copies (the handler, `backfill_managed_fleet_history.py`, `trip_units.py`, `deployment/scripts/_lib/`,
`deployment/config/duty_cycle.yaml`, `deployment/stacks/_fleet_intelligence_naming.py` and two
`services/simulation/` modules) or a change to the pins.

**Alarms.** Both send ALARM and OK to the operator topic `cms-<stage>-simulation-alarms`
(created by the simulation stack; it needs a confirmed email subscriber), whatever the schedule's
state:

| Alarm | Fires when | What it means |
|---|---|---|
| `cms-<stage>-managed-history-topup-errors` | 1 or more Lambda errors in an hour | A run started and failed (refused fleet, failed vehicle, time stop, timeout). Its description says how to re-run a day. |
| `cms-<stage>-managed-history-topup-invocations` | Fewer than 4 runs started in the last 25 hours | A run never started: the rule is DISABLED (for example a deploy without `managed_history_topup_schedule_enabled=true`), EventBridge failed to invoke a target (the rule's `FailedInvocations` metric), or the function was throttled. It fires 2 to 3 hours after a missed 05:00 run (CloudWatch evaluates it once an hour, some minutes past the hour, on data up to the top of the hour) and stays in ALARM while the schedule is off. Hand invocations count too, so fix the rule before healing days by hand, or the hand runs turn it OK for up to 25 hours. |
<!-- verify: grep -n 'alarm_name=\|threshold=\|_INVOCATIONS_WINDOW = ' deployment/stacks/managed_history_topup_stack.py -->

The invocations alarm uses a 25-hour window, not 24: a window of exactly one day ends at 05:00
just as the next batch is due, so it could read zero for a minute every morning. Neither alarm
sees a run that returns normally having written nothing; check that from the run's
`managedHistoryTopup` report line in the function's logs.

**Smoke test after a deploy.**

```bash
STACK=cms-staging-managed-history-topup
RULE=$(aws cloudformation describe-stack-resources --stack-name $STACK --region us-west-2 \
  --query "StackResources[?ResourceType=='AWS::Events::Rule'].PhysicalResourceId" --output text)
aws events describe-rule --name "$RULE" --region us-west-2 --query State      # ENABLED if you passed true
aws events list-targets-by-rule --rule "$RULE" --region us-west-2 --query 'length(Targets)'  # 4
aws cloudwatch describe-alarms --alarm-name-prefix $STACK --region us-west-2 \
  --query 'MetricAlarms[].[AlarmName,StateValue]' --output text
```

A newly created invocations alarm goes from INSUFFICIENT_DATA to OK (one OK email) if 4 or more
runs started in the last 25 hours, or to ALARM (one ALARM email) if not, for example on a stage
where the schedule has never run. After the next 05:00 run, the function's log should hold one
`managedHistoryTopup` report line per fleet with nothing failed, stopped or refused.

### Vehicle snapshot (`cms-<stage>-vehicle-snapshot`)

A daily Lambda that writes one row per managed car to `cms-<stage>-storage-vehicle-snapshot`: the
car's odometer, battery age, health and charge, tires, open and completed service, and faults, each
derived from its history and carrying the date it is "as of" (spec
`.kiro/specs/2026-10-22-vehicle-data-consistency/` § D2-D3). Managed cars are the vehicle records that
carry `startingFacts` (§ Starting facts below) and whose VIN ADP lists as managed (`vin_cms_fleet`
tier `managed`); a record with `startingFacts` outside that set is left out and counted in
`ExcludedCars`. Stack `deployment/stacks/vehicle_snapshot_stack.py`;
handler `services/vehicle_snapshot/job.py`, derivations in `services/vehicle_snapshot/derive.py`.
<!-- verify: grep -n 'attribute_exists(startingFacts)' services/vehicle_snapshot/job.py -->

**What one run does.** An EventBridge rule at 07:30 UTC invokes it with `{}`: data through yesterday
(UTC). `{"dataThrough": "YYYY-MM-DD"}` re-runs an earlier date (it must be yesterday or earlier). It
reads ADP through Athena in us-east-1 (workgroup `cms-<stage>-analytics`): `fleet_ops.daily_usage`,
`energy_usage.energy_usage`, `tire_health.tire_health` (a 90-day window), `service_records`,
`fleet_health.pm_vehicle_status_daily` and `fleet_health.vehicle_fault_status_daily`; and, in
DynamoDB, the CMS `vehicles` and `service-history` tables, DMS `dms-<stage>-repair-orders`, and the
AVX findings and actions tables by fleet (open Fleet Intelligence items). Odometer is the starting
odometer plus the car's daily miles; battery values come from the car's newest ADP energy row, the row
AVX's battery check reads. **A failed read, or no managed cars, writes nothing**: the run raises and
every screen keeps the previous rows. The rows are then written in batches of 25, so a run that stops
while writing (a timeout, or a batch DynamoDB keeps refusing) leaves part of the day's rows new and
the rest old; re-run the day. The log line
`vehicleSnapshot report cars=… written=… failed=[…]` names what failed; EMF namespace
`CMS/VehicleSnapshot` carries `CarsWritten`, `FailedReads` and `ExcludedCars`.
<!-- verify: grep -n 'cron(minute="30", hour="7")\|ADP_READ_OBJECTS' deployment/stacks/vehicle_snapshot_stack.py; grep -n '"Namespace": "CMS/VehicleSnapshot"\|if not cars or failed\|_BATCH_WRITE_MAX_RETRIES = \|vcf.tier' services/vehicle_snapshot/job.py -->

**Who reads the rows.** `main_api`'s `GET /api/v1/vehicles/{id}` (vehicle page) and `GET /api/v1/vehicles`
(the Vehicles list's Avg. Mileage and Needs Service), the Fleet Intelligence Lambda (the CS portal's
vehicle record) and the live-tier planner (a live car's starting odometer, charge and tread for the
day's drives). On screen, a live or feed reading newer than a value's "as of" date wins; otherwise the
snapshot value is shown, or "No reading yet" when it is null. Only a car with no snapshot row falls
back to the vehicle record's own undated `odometer`, `fuelLevel` and `batterySoh`.
<!-- verify: grep -n 'VEHICLE_SNAPSHOT_TABLE_NAME' deployment/stacks/ui_stack.py; grep -n 'vehicle-snapshot' deployment/stacks/simulation_stack.py; precedence: modules/cms_ui/source/handlers/main_api/vehicle_values.py module docstring -->

It is not part of `make phase1` or any Makefile target. `app.py` builds it only with these context
keys:

| Context key | Value |
|---|---|
| `vehicle_snapshot` | `true` (otherwise the stack isn't synthesized) |
| `vehicle_snapshot_schedule_enabled` | `true` to turn the 07:30 rule on. **Default false: the rule is created DISABLED**, so a deploy that leaves this out switches the daily runs off. |

**Deploy order.** Deploy this stack first; then deploy ADP's
`adp-<stage>-foundation-cms-vehicle-snapshot-grants` with `-c cmsSnapshotRoleArn=<the stack's
SnapshotRoleArn output>` (ADP `docs/DEPLOYMENT.md` § "Optional: CMS vehicle snapshot grants"). Until
ADP's grants exist, every run fails its Athena reads and writes nothing.

**Deploy it on its own.** As for the top-up above, synthesize only this stack with a small script
(the UI stack refuses to synthesize without `make phase1`'s context), from a clean worktree of the
commit you deploy, with `deployment/.venv` available. Written for staging; change the stack id,
`stage` and region for another stage. This script reproduced the live staging template on
2026-11-08 except for the Lambda's code:

```bash
cd deployment
cat > /tmp/synth_snapshot.py <<'EOF'
"""Synthesize only cms-<stage>-vehicle-snapshot, as app.py builds it (no AWS calls)."""
import json, sys
from pathlib import Path
import aws_cdk as cdk
sys.path.insert(0, str(Path.cwd()))
from stacks.vehicle_snapshot_stack import VehicleSnapshotStack

out, sched, account = sys.argv[1:4]
ctx = json.loads(Path("cdk.json").read_text())["context"]   # feature flags change the template
ctx.update({"vehicle_snapshot": "true", "vehicle_snapshot_schedule_enabled": sched,
            "aws:cdk:enable-path-metadata": True, "aws:cdk:enable-asset-metadata": True})
app = cdk.App(outdir=out, context=ctx)
VehicleSnapshotStack(app, "cms-staging-vehicle-snapshot", stage="staging",
    env=cdk.Environment(account=account, region="us-west-2"),
    description="Guidance for Connected Mobility (SO9618) - Vehicle Snapshot")
app.synth()
EOF
.venv/bin/python /tmp/synth_snapshot.py /tmp/snapshot-out true <account>

# Read-only first: what this deploy changes.
cdk diff --app /tmp/snapshot-out cms-staging-vehicle-snapshot --exclusively --method=template
# Then deploy exactly what you inspected.
cdk deploy --app /tmp/snapshot-out cms-staging-vehicle-snapshot --exclusively --require-approval never
```

**The Lambda's code is four files**: `services/vehicle_snapshot/__init__.py`, `derive.py` and
`job.py`, plus a copy of `main_api`'s `fi_action_queue.py` (it lists the open Fleet Intelligence
items). A change to `fi_action_queue.py` therefore changes this stack's code too, and only a deploy of
this stack ships it: on 2026-11-08 the staging function still held the 2026-10-27 copy (its other
three files equal `main`). Compare by content: download the live zip
(`aws lambda get-function --query Code.Location`) and `diff -rq` it against the synthesized
`asset.*` directory.
<!-- verify: grep -n -A12 'def _bundle_lambda' deployment/stacks/vehicle_snapshot_stack.py -->

**Alarms.** Both send ALARM and OK to `cms-<stage>-simulation-alarms` (created by the simulation
stack; it needs a confirmed email subscriber):

| Alarm | Fires when | What it means |
|---|---|---|
| `cms-<stage>-vehicle-snapshot-errors` | 1 or more Lambda errors in an hour | A run failed: a failed read or no managed cars (nothing written), or a timeout (a write may have stopped part-way; re-run the day). Its description says how to re-run. |
| `cms-<stage>-vehicle-snapshot-invocations` | Fewer than 1 run started in the last 25 hours (missing data counts as breaching) | No run started: the rule is DISABLED (a deploy without `vehicle_snapshot_schedule_enabled=true`), EventBridge failed to invoke it, or the function was throttled. |
<!-- verify: grep -n 'alarm_name=\|threshold=\|_invocations_window = ' deployment/stacks/vehicle_snapshot_stack.py -->

**Re-run a day** (asynchronously, as the rule does; the function has no async retries):

```bash
aws lambda invoke --region us-west-2 --function-name cms-staging-vehicle-snapshot \
  --invocation-type Event --cli-binary-format raw-in-base64-out --payload '{}' /dev/null
```

**Smoke test after a deploy.**

```bash
STACK=cms-staging-vehicle-snapshot
RULE=$(aws cloudformation describe-stack-resources --stack-name $STACK --region us-west-2 \
  --query "StackResources[?ResourceType=='AWS::Events::Rule'].PhysicalResourceId" --output text)
aws events describe-rule --name "$RULE" --region us-west-2 --query State      # ENABLED if you passed true
aws cloudwatch describe-alarms --alarm-name-prefix $STACK --region us-west-2 \
  --query 'MetricAlarms[].[AlarmName,StateValue]' --output text
```

After the next 07:30 run, the function's log should hold one `vehicleSnapshot report` line with
`written` equal to `cars` and `failed=[]` (staging, 2026-11-08: `cars=4250 written=4250`).
<!-- verify: aws logs filter-log-events --region us-west-2 --log-group-name /aws/lambda/cms-staging-vehicle-snapshot --filter-pattern '"vehicleSnapshot report"' --start-time <epoch-ms> --query 'events[].message' --output text -->

The vehicle snapshot also incorporates the owner-visit-history writer's rows (spec `2026-11-13-owner-after-visit` § D):
a DMS repair order whose `ro_id` equals a CMS service-history row's `serviceId` (with `provenance == "dms_repair_order"`)
is counted once and appears as a `cms_service` entry with the writer's date and category. This ensures a completed
retail owner visit is rendered once in the owner app's service history.
<!-- verify: grep -n 'provenance.*dms_repair_order' services/vehicle_snapshot/derive.py -->

### Owner visit history (`cms-<stage>-owner-visit-history`)

An EventBridge rule on DMS's bus (`cms-<stage>-dms-ro-finished`, on `dms-<stage>-events`, same account only) sends every
`dms.ro.status_changed` with `to_status` Delivered, Invoiced or Closed to the Lambda `cms-<stage>-owner-visit-history`.
It writes one `cms-<stage>-storage-service-history` row per finished retail owner visit, idempotent through the ledger
table `cms-<stage>-owner-visit-ledger`. Code `services/owner_visit_history/` (its README has the rules and row shape);
stack `deployment/stacks/owner_visit_history_stack.py`, synthesized by `app.py` only with `DEPLOY_OWNER_VISIT_HISTORY=true`.
<!-- verify: grep -n "DEPLOY_OWNER_VISIT_HISTORY" deployment/app.py; grep -n 'FINISHED_STATUSES: list' deployment/stacks/owner_visit_history_stack.py -->

**Deploy it on its own** (staging, 2026-11-13), from a clean worktree of the commit, with `deployment/.venv`:

```bash
cd deployment
cat > /tmp/synth_owner_visit.py <<'PY'
import json, sys
from pathlib import Path
import aws_cdk as cdk
sys.path.insert(0, str(Path.cwd()))
from stacks.owner_visit_history_stack import OwnerVisitHistoryStack
out, account = sys.argv[1:3]
ctx = json.loads(Path("cdk.json").read_text())["context"]
ctx.update({"dmsEventBusName": "dms-staging-events", "aws:cdk:enable-asset-metadata": True})
app = cdk.App(outdir=out, context=ctx)
OwnerVisitHistoryStack(app, "cms-staging-owner-visit-history", stage="staging",
    env=cdk.Environment(account=account, region="us-west-2"),
    description="Guidance for Connected Mobility (SO9618) - Owner Visit History Writer")
app.synth()
PY
.venv/bin/python /tmp/synth_owner_visit.py /tmp/owner-visit-out <account>
source .venv/bin/activate
cdk diff --app /tmp/owner-visit-out cms-staging-owner-visit-history --exclusively
cdk deploy --app /tmp/owner-visit-out cms-staging-owner-visit-history --exclusively --require-approval never
```

**Smoke check:**

```bash
aws events describe-rule --region us-west-2 --event-bus-name dms-staging-events \
  --name cms-staging-dms-ro-finished --query '[State,EventPattern]' --output text
aws lambda get-function-configuration --region us-west-2 --function-name cms-staging-owner-visit-history \
  --query '[State,DeadLetterConfig.TargetArn]' --output text
aws cloudwatch describe-alarms --region us-west-2 --alarm-name-prefix cms-staging-owner-visit-history \
  --query 'MetricAlarms[].[AlarmName,StateValue]' --output text
```

**Alarms** (ALARM and OK to `cms-<stage>-simulation-alarms`):

| Alarm | Fires when | What to do |
|---|---|---|
| `cms-<stage>-owner-visit-history-errors` | The Lambda raised (Sum ≥ 1 in an hour) | Read the log line for the `ro_id`. Lambda retries twice; if those fail the event lands in the DLQ. |
| `cms-<stage>-owner-visit-history-dlq-depth` | `cms-<stage>-owner-visit-history-dlq` holds a message | The body is the raw DMS event. Fix the cause, then send the body back: `aws lambda invoke --function-name cms-<stage>-owner-visit-history --invocation-type Event --payload file://body.json --cli-binary-format raw-in-base64-out /dev/null`. The writer is idempotent on `ro_id`. |
| `cms-<stage>-owner-visit-history-dead-letter-errors` | Lambda couldn't write to its DLQ (the event is lost) | Check the queue and the role's `sqs:SendMessage`; the visit can be re-sent from the RO's last status event. |
<!-- verify: grep -n 'alarm_name=' deployment/stacks/owner_visit_history_stack.py -->

**Live check:** `LIVE_TESTS=1 .venv/bin/python deployment/scripts/live-verify-owner-visit-history.py --apply`
from the repo root (dry run without the flags; `--vin` defaults to `MRDCW01H8PC00V7RD` and refuses
`MRDN0000000000015`). It writes two test ROs (left Closed), checks one row and no row, and deletes the test rows and
ledger items. Passed on staging 2026-11-13 15:05-15:07Z.
<!-- verify: grep -n 'add_argument\|FORBIDDEN_VINS =' deployment/scripts/live-verify-owner-visit-history.py -->

**Rollback:** `cdk destroy --app /tmp/owner-visit-out cms-staging-owner-visit-history` (or delete the CloudFormation
stack). The ledger table is RETAIN and stays; delete it by hand if wanted. Rows already written stay in service history.

### Starting facts (`vehicle_starting_facts.py`)

Each managed car record in `cms-<stage>-storage-vehicles` carries a `startingFacts` map, written
once: `inServiceDate` (the record's `purchaseDate`, else ADP's `dimensions.vins` in-service date),
`startOdometerMi` (a small deterministic delivery figure, 5 to 40 mi, from the VIN), `batteryCapacityKwh`
(`battery_pack_kwh` from ADP's `vehicle_identity`), `batteryStartSohPct` (100), `tireFitDate` (the in-service date),
`make`, `model`, `modelYear`, `bodyType` and `powertrain` (from the Meridian lineup; the Azimuth is an
electric sedan). A missing input leaves its key out, never a 0. The same write sets the record's
top-level `make`, `model`, `vehicleType`, `fuelType`, `year` and `purchaseDate` to match.
<!-- verify: grep -n -A50 'def derive_starting_facts' deployment/scripts/vehicle_starting_facts.py; mirrors: grep -n -A12 '_mirrors = \[' deployment/scripts/vehicle_starting_facts.py -->

**Who writes it.** Every write that creates it is conditional on `attribute_not_exists(startingFacts)`. Four scripts
may write it, pinned by `deployment/stacks/tests/test_vehicle_producer_write_guard.py`:
`enroll_demo_fleets_stage1.py`, `seed_driver_users.py` and `seed_demo_population.py` (only when they
create a car; `seed_demo_population.py --force` no longer overwrites an existing one), and
`vehicle_starting_facts.py`.
<!-- verify: grep -n -A6 '_STARTING_FACTS_WRITERS' deployment/stacks/tests/test_vehicle_producer_write_guard.py -->

**Who reads it.** The vehicle snapshot (above) and ADP, through its CMS ingest (the `cms_ingest.vehicles`
replica's `starting_facts` column), for every managed car's generated history. The CMS trip backfill
and top-up don't read it.

**`vehicle_starting_facts.py`** fills `startingFacts` on records that lack it. A dry run is the
default: under the read-only guard it scans every record, runs one Athena SELECT and prints counts.
`--apply` first backs up every record (to `--backup-dir`, default `~/cms-backups`, and to
`s3://cms-<stage>-transform-manifests-<region>-<account>/vehicle-starting-facts-backups/<stage>/`),
then writes at most 25 records a second, waits out 04:00 to 06:15 UTC if it starts or reaches that
window, and re-reads every record at the end, exiting 1 if the counts don't match. Records that
already have `startingFacts` are skipped, so a re-run is safe. Other flags: `--stage`, `--workgroup`
(default `cms-<stage>-analytics`), `--athena-output`. Staging ran `--apply` in task 7.1.

```bash
cd deployment/scripts
../.venv/bin/python vehicle_starting_facts.py --stage staging            # dry run
../.venv/bin/python vehicle_starting_facts.py --stage staging --apply    # writes
```

To correct a fact on a car that already has one, call `correct_starting_facts()` in the same file:
dry run by default, a backup path required, `attribute_exists(startingFacts)`, and it sets only the
named keys inside `startingFacts`, not the top-level fields. The CLI's `--vehicle-id`, `--field` and
`--table` exit 2.
<!-- verify: grep -n 'add_argument' deployment/scripts/vehicle_starting_facts.py; grep -n -A12 'def correct_starting_facts' deployment/scripts/vehicle_starting_facts.py -->

**Retired.** `deployment/scripts/backfill_vehicle_models.py` and `deployment/scripts/reshape_demo_fleets.py`
rewrote make, model, type and powertrain on existing cars, which would undo the starting facts; both
print "is retired … No writes performed." and exit 2. (`seed_meridian_fleet.py` was retired earlier,
on 2026-10-21.)
<!-- verify: grep -n -A8 'RETIRED: spec 2026-10-22' deployment/scripts/backfill_vehicle_models.py deployment/scripts/reshape_demo_fleets.py -->

### Live tier (`cms-<stage>-live-tier` schedules)

A small set of demo vehicles drives live through the simulator on their fleets' duty days (ADP spec
`2026-10-04-cms-adp-convergence-stage2` § D10). Its current size and cost are in
[README § CMS → ADP history](../README.md#cms--adp-history-stage-2). The parts:

- **Roster:** `deployment/scripts/live_tier_roster.py`, run by hand, picks the vehicles and opens or
  closes each one's `live` coverage interval. Runbook: [`runbooks/live-tier-roster.md`](runbooks/live-tier-roster.md).
- **Planner** (Lambda `cms-<stage>-live-tier-planner`, 05:30 UTC) writes the day's drives and depot
  sessions to `cms-<stage>-storage-live-plan`; **dispatcher** (`cms-<stage>-live-tier-dispatcher`,
  every 5 minutes) starts them. Both schedules are in the simulation stack, schedule group
  `cms-<stage>-live-tier`, and alarm to `cms-<stage>-simulation-alarms`.
  <!-- verify: grep -n 'cron(30 5 \* \* ? \*)\|rate(5 minutes)\|_sched_group_name = \|function_name=f"{prefix}-live-tier' deployment/stacks/simulation_stack.py -->

The schedules' state comes from `LIVE_TIER_SCHEDULES_ENABLED` in `deployment/config/<stage>.env`, read
at synth, so `make deploy-simulation DEPLOYMENT_STAGE=staging` keeps whatever that line says. The file
is publish-excluded: without the line the schedules are created DISABLED. To turn them off, set the
line to `false` and run `make deploy-simulation DEPLOYMENT_STAGE=staging` again. Turning the schedules
off does not pause the tier: the vehicles' `live` intervals stay open, and ADP then reads days with no
rows as no usage. See the runbook's § Pausing the live tier.

**FleetWise only, staggered.** Since 2026-11-02 every roster car runs in `mode fwe` (spec
`.kiro/specs/2026-10-22-vehicle-data-consistency/` § D8): each drive runs on the car's own FleetWise
Edge agent, and no live-tier MQTT-direct worker runs. The roster puts a car in `fwe` mode while
`planner.FWE_LIVE_DRIVES_ENABLED` is True (it is) and only takes a car with a FleetWise certificate
that a RUNNING campaign covers. Manual simulation runs still offer MQTT Direct.

- **Agents run around drives, not all day.** The dispatcher starts a car's agent 5 minutes before a
  drive and stops it at the first 5-minute tick after the drive's end plus 5 minutes. Between drives
  the car reads "Live, off duty"; remote commands and live diagnostics work only during drives.
  A live drive runs inside the agent's own task (a trip intent to its sidecar), so it adds no task.
- **Slots.** The FleetWise hosts have 10 agent slots cluster-wide (`vcan0`–`vcan9`). The planner
  (05:30 UTC) staggers the day's drives so live-tier agents never exceed 10 − 1 kept free − the
  agents running at plan time that the live tier didn't start (counted from ECS; 1 if that read
  fails). With MRDN0000000000015's all-day agent running that is 8. A drive that doesn't fit moves
  later within the car's duty hours; it is never dropped. At start time the dispatcher also defers
  any agent start that would leave fewer than 1 slot free across the cluster (any agent counts).
- **Host refresh window.** Neither planner nor dispatcher runs FleetWise work in 07:45 to 08:30 UTC,
  around the 08:00 host refresh; since 2026-11-08 the refresh no longer relaunches live-tier agents
  (CMS issue `issues/2026-11-07-orphan-live-tier-agents-hold-cap/`).
- **Hosts.** t4g.medium in an Auto Scaling group of 1 to 3. Each agent reserves 448 MB, so a host
  takes 8; a 9th agent scales out a second host, and it starts about 5 minutes later.
- **The live-vehicle campaign.** One RUNNING campaign row per live car, `cms-live-vehicle-signals-<vin>`,
  30 signals every 15 seconds. `deployment/scripts/live_vehicle_campaign.py --stage <stage>` is a dry
  run; `--apply` writes the rows. It covers only cars already live (it reads the roster), so a car not
  yet on the roster needs a campaign that targets its VIN, fleet or `all` before the roster adds it.
- **Cost.** $66.07 per 30 days measured over 2026-11-03 to 11-08 (FWE hosts $12.90, IoT $0.23,
  DynamoDB $0.08, Fargate $0 for the 6 days), against the $200 ceiling.
<!-- verify: grep -n '^CLUSTER_FWE_SLOTS\|^LIVE_TIER_RESERVE_SLOTS\|^AGENT_LEAD_S\|^AGENT_TAIL_S\|^FWE_N_NON_LIVE_TIER_DEFAULT\|^FWE_REFRESH_WINDOW_UTC\|^FWE_LIVE_DRIVES_ENABLED' services/simulation/live_tier/planner.py; grep -n 'CLUSTER_FWE_SLOTS - LIVE_TIER_RESERVE_SLOTS' services/simulation/live_tier/dispatcher.py; grep -n 't4g.medium\|max_capacity=\|memory_reservation_mib=' deployment/stacks/simulation_stack.py (448 MB = the fwe-agent task's 256 + 128 + 64); grep -n '^CAMPAIGN_NAME\|campaignId' deployment/scripts/live_vehicle_campaign.py; grep -n '^LIVE_CAMPAIGN_PERIOD_MS\|^D8_LIVE_CAMPAIGN_SIGNALS' deployment/scripts/_lib/d8_signals.py (30 = len(D8_LIVE_CAMPAIGN_SIGNALS)); cost: .kiro/specs/2026-10-22-vehicle-data-consistency/g9/cost-meter-1103-1109.log.txt -->

### Prod (us-east-1) — ARCHIVED, no such environment

> `make prod-deploy` has no live target. See the notice at the top of this guide.
> Retained as the reference procedure for re-creating a prod environment.

Prod deploys are manual and require stricter approval:

```bash
make -C deployment prod-deploy  # Prompts for confirmation unless CI=true
```

On laptop: you'll be prompted to confirm. In CI, set `CI=true` to skip the prompt (this is forward-looking — when GitLab CI is wired up).

**Key differences from staging:**
- Deploys to `us-east-1` instead of us-west-2
- Uses a separate IAM role scoped to us-east-1 (provisioned when GitLab CI lands)
- Manual approval required (today: human running `make prod-deploy` is the gate; future: GitLab CI environment protection)
- Tier 3 eval suite runs as a smoke-test only (subset of cases, tighter latency budgets)

## Account provisioning

This section documents the account provisioning and lifecycle management strategy for CMS, covering identity model setup, user group assignment, and the transition to external self-service registration.

### Phase A: Federate auto-provisioning (shipped, staging + prod ready)

Phase A delivers zero-touch account provisioning for Amazon internal users via AmazonFederate federation.

#### Feature gate

The internal auto-provisioning trigger is **opt-in and disabled by default**. To enable:

**Set the context flag during deploy:**
```bash
cd deployment
make phase1 DEPLOYMENT_STAGE=staging -c cms.enable_internal_auto_provisioning=true
```

Or configure per-stage:

**Staging** (`deployment/config/staging.env`, publish-excluded):
```
CMS_ENABLE_INTERNAL_AUTO_PROVISIONING=true
INTERNAL_IDP_PROVIDER_NAME=AmazonFederate
INTERNAL_AUTO_ASSIGN_GROUP=platform-admin
```

**Prod** (`deployment/config/prod.env`, publish-excluded):
```
# Phase A: Federate users are auto-assigned platform-admin.
# Commented out by default; uncomment after fail-open fix is deployed
# and Phase A de-privilege runbook completes (see § "Phase A prod actions" below).
# CMS_ENABLE_INTERNAL_AUTO_PROVISIONING=true
INTERNAL_IDP_PROVIDER_NAME=AmazonFederate
INTERNAL_AUTO_ASSIGN_GROUP=platform-admin
```

#### How it works

When enabled, the provisioning Lambda is invoked on **two Cognito triggers**:

1. **`PostConfirmation_ConfirmSignUp`** — fires on the first federated sign-in. At this point, the user has no groups yet. The trigger invokes `AdminAddUserToGroup` to assign `INTERNAL_AUTO_ASSIGN_GROUP` (default: `platform-admin`) **before** the token is issued.

2. **`PostAuthentication_Authentication`** — fires on **every subsequent sign-in**, including password-based and federated. For existing Federate users (like the 9 Amazon-domain admins already in the pool), this trigger reasserts the group so it persists if an administrator has removed it.

**Why both triggers are necessary** (see `spec.md` § Decisions, 2026-08-10):

- Post-confirmation alone cannot reach existing federated users on their next sign-in; post-authentication can.
- Post-authentication alone cannot provision a brand-new federated user on their first sign-in (post-authentication does not fire until after the user record exists, which is too late for the first token).

Only users matched via `INTERNAL_IDP_PROVIDER_NAME` receive the group assignment. The `custom:provisionedVia` attribute is set to `"federate"` to record the provisioning source.

#### Group assignment policy

The current prod configuration assigns `platform-admin` to any Amazon employee who authenticates via AmazonFederate. This is the **reference template default** and is **appropriate for a demo/poc environment** where the internal user population and trust boundary are known. For production deployments:

- Customers deploying this template should override `INTERNAL_AUTO_ASSIGN_GROUP` to a narrower group (e.g., `fleet-viewer` or a customer-defined group).
- An organization-wide allowlist via `INTERNAL_ALLOWED_EMAIL_DOMAINS` is available in the template but is not used by Amazon (Federate itself gates the population).

#### Audit: custom:provisionedVia attribute

The `custom:provisionedVia` custom attribute records how a user was provisioned and is **immutable after first set**:

```
custom:provisionedVia values:
- "federate" — user provisioned via the internal Federate trigger (Phase A)
- "self-service" — user provisioned via external self-signup (Phase B)
- (unset) — user predates provisioning, or was admin-created manually
```

**Audit query example** — list all Federate-provisioned users:

```bash
aws cognito-idp list-users \
  --user-pool-id <user-pool-id> \
  --filter 'custom:provisionedVia = "federate"' \
  --region us-east-1 \
  --query 'Users[].[Username, Attributes[?Name==`email`].Value|[0]]' \
  --output table
```

#### Fail-closed synthesis guards

Two CDK synth-time guards prevent misconfiguration:

1. **`_require_internal_provisioning_config()`** — fails if `cms.enable_internal_auto_provisioning=true` but `INTERNAL_AUTO_ASSIGN_GROUP` is unset. A groupless trigger is a defect.

2. **`_require_provisioning_guards()`** — comprehensive Phase B precondition gate (see below), including the source-tree check that the fail-open authz fix is present.

Run `cdk synth` with the flag to verify the guards fire:

```bash
cd deployment && set -a && . config/staging.env && set +a && \
  npx cdk synth cms-staging-ui -c cms.enable_internal_auto_provisioning=true
```

If the synth succeeds, the config is valid.

### Phase B: External self-signup (not yet available — gate currently RED)

Phase B enables self-service registration for external users with email verification and pre-sign-up controls (denylist, WAF rate limiting).

**Status: Phase B implementation has not begun.** The blocker gate is currently RED with 4 outstanding preconditions:

| # | Blocker | Current Status | What it means |
|---|---------|----------------|---------------|
| #1 | Fail-open authz fix deployed to prod | RED | Deployed Lambda is stale (commit `d235fb31` is in the tree but not yet deployed to prod). Remediation: `make phase1 DEPLOYMENT_STAGE=prod` after fail-open fix is confirmed deployed. |
| #2 | Prod CloudFront WAF WebACL attached | RED | Prod CloudFront distribution has no WAF (Group 7's WAF stack not yet deployed). Remediation: deploy cms-<stage>-ui-waf stack. |
| #3 | `cms.allow_self_signup=true` in cdk.context.json | RED | Context flag is unset (defaults false). Remediation: set after all other blockers are GREEN and the operator deliberately enables external signup. |
| #4 | Brand/PII audit complete (`Demo external exposure`) | RED | Runtime audit for prod has not been performed. Remediation: complete the backlog row `Demo external exposure`, create `issues/2026-08-DD-cms-demo-external-exposure/summary.md`, and mark `Status: RESOLVED`. |

**How to check blocker status:**

```bash
cd deployment
python3 scripts/phase_b_blocker_gate.py --stage prod
```

Output format:

```
Overall gate: RED
| # | Check | Status | Notes |
|---|-------|--------|-------|
| #1 | Source-tree (committed) | GREEN | ...
| #1 | Deployed Lambda (runtime) | RED | ...
| #2 | Prod CloudFront WAF WebACL | RED | ...
| #3 | cdk.context.json cms.allow_self_signup | RED | ...
| #4 | Brand/PII audit (issues dir) | RED | ...

Blocker Details:
...

Gate Conclusion: Gate is RED. Phase B implementation cannot proceed until all blockers are GREEN.
```

**When the gate turns GREEN:**
1. All four blockers must be satisfied (source-tree check GREEN, deployed Lambda check GREEN, context flag GREEN, audit complete GREEN).
2. A fifth precondition (not yet automated) must also be satisfied: the Cognito `UserPoolClient` `write_attributes` must be restricted to a minimal allowlist (at most `email`) — see `spec.md` § Decisions "Phase B gains a fifth precondition" for details.

**Phase B design (not yet deployed):**
- Self-signup is restricted to the UI's signup form (`PreSignUp_SignUp` trigger path only).
- Pre-sign-up validation checks a managed denylist of disposable mail providers to prevent registration of temporary email accounts.
- Signup is rate-limited by the **user-pool** WAF (`cms-<stage>-pool-waf`), not the CloudFront one — see § "Cognito user-pool WAF". Registration never traverses CloudFront, so the distribution's `/signup*` rule cannot match it.
- Post-confirmation assigns new self-service users to the **`fleet-guest`** group, scoped to `EXTERNAL_SELF_SIGNUP_FLEET_IDS`. Not `fleet-viewer`: despite its name, `fleet-viewer` is an unscoped global-read role in `main_api` (`has_unscoped_access = is_admin or is_viewer`), so assigning it to self-registered users would grant read access to every fleet. See `decisions.md` 2026-08-10 "Phase B assigns `fleet-guest`, not `fleet-viewer`".
- SNS alerts notify operators of signup rate anomalies.

When Phase B ships, external users will be able to self-register with email verification. The opt-in gate is `cms.allow_self_signup=true`.

### WAF and rate limiting

There are **two** web ACLs, on two different surfaces. Both are needed and neither
substitutes for the other:

| Web ACL | Scope | Region | Protects |
|---|---|---|---|
| `cms-<stage>-ui-waf` | `CLOUDFRONT` | always us-east-1 | the SPA distribution (static assets) |
| `cms-<stage>-pool-waf` | `REGIONAL` | the pool's region | managed login, hosted UI, and user-pool API — i.e. sign-in and **signup** |

**Staging:** managed rule groups run in COUNT on both ACLs (metrics only, no blocking);
rate-based rules BLOCK.

**Prod:** the CloudFront ACL is deployed and attached, with all three managed groups in
BLOCK. The pool ACL blocks the IP-reputation and known-bad-inputs groups and keeps the
OWASP `CommonRuleSet` in COUNT — see § "Cognito user-pool WAF" for why that divergence is
deliberate.

To inspect either ACL's rules:

```bash
# CloudFront-scoped ACL (always us-east-1)
aws wafv2 describe-web-acl --name cms-<stage>-ui-waf --scope CLOUDFRONT \
  --region us-east-1 --id <acl-id> \
  --query 'WebACL.Rules[].[Name, Action, OverrideAction]'

# Pool-scoped ACL (the pool's region: us-west-2 staging, us-east-1 prod)
aws wafv2 list-web-acls --scope REGIONAL --region <pool-region> \
  --query "WebACLs[?Name=='cms-<stage>-pool-waf']"
```

Changing a rule's mode is a CloudFormation update: edit `stacks/waf_stack.py`
(CloudFront) or `stacks/cognito_pool_waf.py` (pool) and redeploy via the Make target.

### Prod edge-gate posture

Refer to § "Prod Edge-Gate Posture" for the current prod identity-model posture and compensating controls. Phase A and Phase B account provisioning work within Option B (prod stays publicly reachable, with compensating controls including WAF, MFA, and verified email signup).

### SNS operator subscription

The provisioning triggers alert an operator topic that is created **on every stage, whether
or not either trigger gate is enabled** — subscription is a manual step, and a topic that
only appears when Phase B is turned on is a topic nobody is subscribed to on the day Phase B
is turned on.

The topic is named after the UI stack, so it is `cms-<stage>-ui-security-operators`:

```bash
aws sns subscribe \
  --topic-arn arn:aws:sns:<region>:<account-id>:cms-<stage>-ui-security-operators \
  --protocol email \
  --notification-endpoint <operator-email> \
  --region <region>
```

Confirm the subscription from the email AWS sends. Note the region: the topic lives in the
UI stack's region (us-west-2 staging, us-east-1 prod), not necessarily us-east-1.

The three provisioning alarms below publish to it, all with `TreatMissingData=notBreaching` because no invocations
is the normal state on a quiet demo stage. (The Fleet Intelligence refresh alarms, for the lifecycle views, the ADP
rollup and the recall, health, population and rebalancing caches, publish to the same topic; see their sections.
<!-- verify: grep -n "SnsAction(security_operators_topic)" deployment/stacks/ui_stack.py -->)

| Alarm | Threshold | Why |
|---|---|---|
| `cms-<stage>-ui-provisioning-errors` | Errors > 0 in 5 min | Priority. Federated users are not getting their group, so new sign-ins land groupless — a lockout on every `main_api` route. One error is enough; there is no acceptable rate of failed authentication. |
| `cms-<stage>-ui-pre-signup-errors` | Errors > 0 in 5 min | Priority, and worse than it looks: that one trigger slot also serves first federated sign-in and admin account creation, so a failure blocks registration, employee federation and operator provisioning together. |
| `cms-<stage>-ui-pre-signup-denials` | Sum > 100 in 5 min | Informational. Denials are expected as a trickle; a spike suggests scripted signups or denylist enumeration. |

**Alarms exist only when their trigger Lambda does.** An alarm on an absent function would
sit in `INSUFFICIENT_DATA` forever while telling an operator that coverage exists. The
invariant that matters — *every Cognito trigger Lambda has an Errors alarm, and no alarm has
empty `AlarmActions`* — is enforced by `stacks/test_provisioning_alarms.py` against the
synthesised template, so adding a fourth trigger without monitoring fails the build.

The denials metric comes from a CloudWatch **metric filter** on the pre-sign-up log group
matching the bare token `presignup_denied`, not a JSON path. Metric filters read raw log
text and the Lambda Python runtime prefixes logger output, so a `{ $.outcome = "denied" }`
filter would rest on an unverified assumption about log formatting. The handler pins that
token and its shape with tests, because if the two sides drift the alarm goes quiet while
continuing to report OK.

## CloudFront WAF (`cms-<stage>-ui-waf`)

Closes Phase B blocker #2. Also worth deploying independently of Phase B: the prod
distribution is publicly reachable and currently has no WAF at all.

**Why this is a separate stack.** A `CLOUDFRONT`-scoped WAFv2 WebACL must live in
`us-east-1`, regardless of the stage's primary region. `WafStack` pins that itself, so it
is safe to instantiate from an app configured for any region.

**Why the ARN travels by context, not a CFN export.** CloudFormation has no cross-region
exports, and for staging the WebACL (us-east-1) and the UI stack (us-west-2) are in
different regions. The ARN is therefore passed as `-c wafWebAclArn=...`, the same idiom
already used for `UI_CUSTOM_DOMAIN_CERT_ARN` (also a us-east-1 resource consumed by this
distribution). The stack additionally publishes the ARN to SSM for discoverability.

### First deploy is two-phase

```bash
# 1. Deploy the WebACL (us-east-1, regardless of stage region)
cd deployment
make phase1 DEPLOYMENT_STAGE=<stage>        # or: cdk deploy cms-<stage>-ui-waf <ctx flags>

# 2. Read the ARN
aws ssm get-parameter \
  --name /cms/<stage>/ui-waf/web-acl-arn \
  --region us-east-1 --query Parameter.Value --output text

# 3. Put it in config/<stage>.env
#      WAF_WEB_ACL_ARN=arn:aws:wafv2:us-east-1:<account>:global/webacl/<name>/<id>

# 4. Re-deploy the UI stack so CloudFront picks up the attachment
make phase1 DEPLOYMENT_STAGE=<stage>
```

With `WAF_WEB_ACL_ARN` empty, phase1 prints a warning and **no WAF is attached**. That is
why the Phase B blocker gate queries the live distribution rather than trusting synth.

### Rule set and action modes

| Priority | Rule | staging | prod |
|---|---|---|---|
| 0 | `AWSManagedRulesAmazonIpReputationList` | COUNT | BLOCK |
| 1 | `AWSManagedRulesKnownBadInputsRuleSet` | COUNT | BLOCK |
| 2 | `AWSManagedRulesCommonRuleSet` (OWASP) | COUNT | BLOCK |
| 10 | Rate limit, 100 req / 5 min per IP, scoped to `/signup*` + `/confirm-signup*` | BLOCK | BLOCK |

**A stage running COUNT is not protected.** Staging starts in COUNT so false positives
surface in CloudWatch before prod blocks anything; the rate-based rule blocks on both
stages because rate-limiting a signup path has negligible false-positive cost. Metrics and
sampled requests are enabled on every rule including the COUNT ones — a COUNT rule with
metrics off teaches nothing, which defeats the purpose.

To graduate staging to BLOCK, review the CloudWatch metrics for each rule, then change the
stage's action mode in `stacks/waf_stack.py` and redeploy.

Bot Control (`AWSManagedRulesBotControlRuleSet`) is deliberately **not** included — it is a
paid managed rule group, deferred to v1.1 (backlog `WAF rows (Phase B)`).

## Cognito user-pool WAF (`cms-<stage>-pool-waf`)

The web ACL that actually sees registration and sign-in traffic.

**Why the CloudFront ACL is not enough.** Its rate-based rule is scoped to `/signup*` on
the UI distribution, and no signup request ever arrives there: the frontend has no signup
route, the auth model redirects to Cognito's own managed-login domain, and the distribution
has a single S3 origin with no API behaviour. So "prod has a WAF attached" was true while
the endpoint that claim was made about stayed unprotected. A WAF rule is only as real as
the association it hangs off. See `decisions.md` 2026-08-10 § "WAF is deployed and
attached, but the signup rate-limit rule is on the wrong surface".

Associating a web ACL with a user pool protects the classic hosted UI, managed login, and
the Amazon Cognito API service endpoints
(https://docs.aws.amazon.com/cognito/latest/developerguide/user-pool-waf.html).

**Why it is not a separate stack.** A `REGIONAL` web ACL and its association must live in
the **pool's** region (us-west-2 staging, us-east-1 prod), whereas `WafStack` is pinned to
us-east-1 for CloudFront. `ui_stack` already owns the pool and is already in that region,
so the ACL is a construct inside it (`stacks/cognito_pool_waf.py`): no cross-region context
plumbing, no ARN to copy into `config/<stage>.env`, no two-phase first deploy. Nothing
depends on the association, so it cannot recreate the Cognito trigger dependency cycle.

It deploys with the UI stack — there is no separate enable flag:

```bash
cd deployment && make phase1 DEPLOYMENT_STAGE=<stage>
```

Verify the association from the live service rather than from synth:

```bash
aws wafv2 get-web-acl-for-resource \
  --resource-arn arn:aws:cognito-idp:<pool-region>:<account>:userpool/<pool-id> \
  --region <pool-region> --query 'WebACL.Name'
```

An empty response means **no ACL is associated** and the pool is unprotected.

### Rule set and action modes

| Priority | Rule | staging | prod |
|---|---|---|---|
| 0 | `AWSManagedRulesAmazonIpReputationList` | COUNT | BLOCK |
| 1 | `AWSManagedRulesKnownBadInputsRuleSet` | COUNT | BLOCK |
| 2 | `AWSManagedRulesCommonRuleSet` (OWASP) | COUNT | **COUNT** |
| 10 | `SignupRateLimit` — 100 req / 5 min per IP, scoped to signup | BLOCK | BLOCK |
| 11 | `AuthRateLimit` — 2000 req / 5 min per IP, whole pool | BLOCK | BLOCK |

**`CommonRuleSet` stays in COUNT on prod, unlike the CloudFront ACL.** Cognito forwards the
request **body** for user-pool API calls (it does not for managed login), so the OWASP body
rules — `SizeRestrictions_BODY`, `CrossSiteScripting_BODY`, `GenericRFI_BODY` — would
inspect JSON carrying passwords and JWTs. A false positive there is not a blocked scanner,
it is a user who cannot sign in, and there is no traffic baseline for this surface yet. The
two low-false-positive groups go straight to BLOCK on the evidence that the same groups
have been blocking on the prod distribution since 2026-08-10 with prod still serving 200s,
so the same client IPs already clear them.

To graduate `CommonRuleSet` to BLOCK, review a week of its CloudWatch COUNT metrics, then
flip `block_on_prod=True` for that rule in `stacks/cognito_pool_waf.py` and redeploy. The
unit test `test_prod_common_ruleset_stays_in_count` fails when you do, by design — the
graduation should be a deliberate edit, not a drift.

**`SignupRateLimit` matches two routes**, because a registration can arrive either way:

* managed-login paths `/signup*` and `/confirm*` (the latter also covers `/confirmUser`
  and `/confirmforgotPassword`, the same abuse shape);
* user-pool API calls, matched on the `x-amz-target` and `x-amzn-cognito-operation-name`
  headers containing `signup` (case-folded), which covers `SignUp` and `ConfirmSignUp`
  issued by an SDK.

**`AuthRateLimit` is unscoped on purpose.** Credential stuffing lands on `/login` and
`InitiateAuth`, which a signup-scoped rule never sees. The 2000/5min limit (≈6.7 rps from
one address) sits well above interactive use because corporate NAT egress puts many
legitimate users behind a single IP; distributed stuffing is out of reach of any IP-based
limit and is covered by the reputation list instead.

### Two service constraints this ACL must respect

Both are asserted by tests in `stacks/test_cognito_pool_waf.py`, as absences, because
neither can be caught by exercising a working configuration:

* **No `AWSManagedRulesATPRuleSet`.** AWS refuses to associate a web ACL that uses Fraud
  Control ATP with a Cognito user pool. Adding it would synth cleanly and fail the
  association at deploy, leaving the pool unprotected.
* **No CAPTCHA action on any rule.** A CAPTCHA in a pool-associated web ACL causes an
  unrecoverable error in managed-login TOTP registration.

Capacity is 983 WCU (verified against the live service with
`aws wafv2 check-capacity --scope REGIONAL`), inside the 1500 default for a REGIONAL web
ACL. Adding a rule group is a capacity decision as well as a security one.

**One known CDK trap.** `wafv2.CfnWebACL.SingleHeaderProperty(name=...)` renders a
lowercase `name` key, and CloudFormation requires `Name`; cfn-lint rejects the typed form
(E3003 + E3002), so the construct passes a raw `{"Name": ...}` dict. Verified 2026-08-11 on
aws-cdk-lib 2.257.0. A template-shape test keyed on the header *value* would pass either
way, so the test asserts the *key*.

## Account provisioning — Phase A prod actions

This section documents the sequence to deprivilege the `FleetManager@example.com` demonstration account on prod after the fail-open authorization defaults have been remediated.

**Ordering rationale:** The de-privilege operation must execute AFTER the fail-open fix is confirmed deployed to prod (otherwise a `fleet-operator` with an empty `custom:fleetIds` still receives unscoped cross-fleet access via the fleetless-fallback defect, making the privilege reduction ineffective). The de-privilege must complete BEFORE internal auto-provisioning is enabled on prod, to establish the correct permissions for auto-provisioned platform-admin users before production traffic depends on them.

**Dry-run-only policy:** This runbook documents the operational sequence at authoring time. The `--apply` step is authorized solely by the platform owner and only after the fail-open fix has been verified as deployed to the prod environment.

### Prerequisites

- Prod fail-open fix deployed: verify by running `deployment/scripts/check_prod_fail_open_deployed.py` (see Step 1 below)
- Cognito `<user-pool-id>` (prod pool) contains `FleetManager@example.com` with current membership in `platform-admin` group
- The environment variable `$PROD_FLEETMANAGER_SUB_ID` is set to the account's sub ID (stored in `deployment/config/prod.env`, publish-excluded)

### Deprivilege Sequence

1. **Verify fail-open fix deployed to prod:**
   ```bash
   cd deployment
   python3 scripts/check_prod_fail_open_deployed.py
   ```
   This script confirms the prod `FleetAPIFunction` Lambda was last modified at or after the fix commit timestamp. If the check fails, the fix has not yet been deployed—halt and reschedule after the infrastructure update completes.

2. **Preview the de-privilege changes (dry-run):**
   ```bash
   cd deployment
   DEPLOYMENT_STAGE=prod AWS_REGION=us-east-1 \
     python3 scripts/deprivilege_demo_personas.py --stage prod --confirm-prod --diff
   ```
   This outputs a before/after summary WITHOUT mutating Cognito. Expected output shows `FleetManager@example.com` transitioning from `platform-admin` to `fleet-operator`.

3. **Verify the diff matches expectations:**
   - Persona changed: `FleetManager@example.com` only (not other demo personas)
   - Groups removed: `platform-admin`
   - Groups added: `fleet-operator`
   - No other changes to the pool membership

4. **Apply the de-privilege:**
   ```bash
   cd deployment
   DEPLOYMENT_STAGE=prod AWS_REGION=us-east-1 \
     python3 scripts/deprivilege_demo_personas.py --stage prod --confirm-prod --apply
   ```
   This mutates the prod Cognito pool. The script updates the group membership and records before/after state in a timestamped JSON audit file (location output to stdout).

5. **Verify post-action group membership:**
   ```bash
   aws cognito-idp admin-list-groups-for-user \
     --user-pool-id <user-pool-id> \
     --username FleetManager@example.com \
     --region us-east-1
   ```
   Expected output: the user is a member of exactly `fleet-operator` (and no longer `platform-admin`).

6. **Record the result:**
   Create a file at `issues/2026-08-DD-fleetmanager-deprivilege/summary.md` (where DD is the current day) with the following:
   - Date the de-privilege was executed
   - Confirmation that fail-open fix was verified deployed
   - Output from Step 5 (post-action group membership)
   - Mark status as RESOLVED

### Rollback

If the de-privilege needs to be reversed before phase B is deployed:

```bash
DEPLOYMENT_STAGE=prod AWS_REGION=us-east-1 \
  python3 scripts/deprivilege_demo_personas.py --stage prod --confirm-prod --diff --only fleet-manager --restore
```

This restores `FleetManager@example.com` to `platform-admin`. Rollback requires the same `--confirm-prod` safety gate.

### Post-Deployment Configuration

After successful de-privilege, no further action is required on staging or prod until Phase B account provisioning is ready to deploy. The `enable_internal_auto_provisioning` context flag on prod remains `false` until Phase B operators explicitly enable it as part of the broader account-provisioning enablement sequence (see `2026-08-07-cms-account-provisioning-model` spec for sequencing).

Refer to § "Prod Edge-Gate Posture" for the current prod identity-model posture and compensating controls.

### Tear Down

```bash
make -C deployment tear-down-staging  # Prompts: type 'destroy-staging' to confirm
```

Takes ~15 min. Fully idempotent — safe to re-run. Deletes all staging resources, releasing all cost.

**Reminder:** This is irreversible. Confirm before running.

## Clean-deploy integration test

**What it is**: an operator-triggered, end-to-end harness that
performs a first-time deployment into a fresh AWS region, runs setup-
layer + telemetry assertions against the deployed stacks, and then
tears the region back down. The harness is **not** a CI gate — it is
operator-run before promoting a CMS architecture change to a new
region or before publishing a new release tag.

**Initiative**: `.kiro/specs/2026-06-01-clean-deploy-integration-tests/`
(spec, tasks, decisions). The harness is **demo-app scope**, not a
production integration test.

### Prereqs

- AWS account with:
  - Credentials in the standard chain (env vars / shared credentials
    / IAM role) with permissions for CloudFormation, S3, IoT Core,
    MSK, Kinesis Analytics for Apache Flink, Cognito, ECS Fargate,
    Location Service, Bedrock, Bedrock Agents, Secrets Manager.
  - Service quotas at or above the floors documented in
    [`docs/tech.md` § Clean-Deploy Region Verification](./tech.md#clean-deploy-region-verification-ap-northeast-1)
    (MSK brokers ≥ 3, EIPs ≥ 5, Lambda concurrency ≥ 200, ECS vCPU
    ≥ 16, Cognito pools ≥ 1, Bedrock invocation TPM ≥ 1000).
- AWS CLI v2 installed and `aws sts get-caller-identity` returns the
  expected staging account.
- Node.js + AWS CDK installed (CDK bootstrap is performed by the
  harness on first run; idempotent on warm runs).
- Python 3.11+ with the project's `deployment/.venv` activated and
  `tests/e2e/.venv` provisioned (auto-created on first run).
- **`CMS_DEMO_DEFAULT_PASSWORD` is optional** (as of 2026-08-05). The env var
  is no longer required by the CDK stack — demo credentials are now managed in
  Secrets Manager. The `ui_stack.py` synth gate was removed and replaced by a
  stricter template-level guard that prevents plaintext credentials from reaching
  CloudFormation. If you are using the staging demo-login buttons (which read
  from the frontend bundle), set this env var. Otherwise it is not needed:
  ```bash
  # Optional: set only if using demo-login buttons
  export CMS_DEMO_DEFAULT_PASSWORD='<staging-password>'
  ```
  The deployed demo credential is retrieved via
  `aws secretsmanager get-secret-value --secret-id cms-staging-demo-user-password`.
- The target region is **clean** — no leftover `cms-staging-*`
  CloudFormation stacks, MSK clusters, Cognito user pools, Bedrock
  agents, agent aliases, or knowledge bases. The harness's
  `audit_region_orphans.py` enumerates these; the harness's
  `preflight_region_clean.py --strict` blocks deploys into a dirty
  region.
- **Default region**: `ap-northeast-1`. Override per-run with
  `make clean-deploy-test REGION=<code>`. Sourcing
  `deployment/config/clean-deploy.env` resolves the default.

### Deploy commands

```bash
# Default — first-time deploy into ap-northeast-1, run all tests,
# tear down, audit, emit report.json.
make -C deployment clean-deploy-test

# Override region (any AWS region with Bedrock + the dependency
# stack supported — see docs/tech.md § Service-availability matrix).
make -C deployment clean-deploy-test REGION=eu-west-2
```

The Makefile target sources `deployment/config/clean-deploy.env`,
forwards `REGION=<code>` to the orchestrator
(`deployment/scripts/run_clean_deploy_test.sh`), and runs the harness
to completion. **Trap-driven teardown ensures a failed phase still
runs `teardown_region_force.py` + `audit_region_orphans.py` on EXIT**,
so a botched run does not leave residual `cms-staging-*` resources
in the target region.

Run logs and artefacts land under `~/.cms/clean-deploy/<run-id>/`:

| Path | Contents |
|---|---|
| `<phase>.log` | Stdout+stderr of each orchestrator phase (one file per phase) |
| `report.json` | Per-phase verdict map (PASS / FAIL / SKIP), final aggregate verdict |
| `audit.json` | Region-orphan audit report (zero on a clean teardown) |
| `flink-logs.txt` | Last 10 min of CloudWatch logs from `cms-{stage}-flink-*` log groups (best-effort) |

### Expected outcome

A successful run emits `~/.cms/clean-deploy/<run-id>/report.json` with
PASS for every in-scope phase. Phase list, in order:

| Phase | Description | Failure mode |
|---|---|---|
| `preflight_per_region` | Service availability + quota check + Bedrock inference-profile resolution. Emits `BEDROCK_INFERENCE_PROFILE_ID` for downstream phases. | FAIL — surfaces the failing service / quota / profile lookup. |
| `preflight_env` | Validates required operator-supplied env vars (currently `CMS_DEMO_DEFAULT_PASSWORD`) before `cdk bootstrap` walks `app.py`. | FAIL — required env var unset; error names the var and how to set it. |
| `bootstrap_region` | `cdk bootstrap aws://<account>/<region>`. Idempotent. | FAIL — bootstrap CFN stack errored (rare; usually IAM). |
| `bootstrap_us_east_1` | No-op in v1 default mode (UI uses `*.cloudfront.net`, no us-east-1 cert needed). Recorded as SKIP. | SKIP — counts as PASS for aggregate verdict. |
| `preflight_strict` | `preflight_region_clean.py --strict` against the (now-bootstrapped) region. Surfaces residual `cms-staging-*` resources. | FAIL — residual stacks / agents / knowledge bases / pools blocking a fresh deploy. |
| `deploy_all` | `make deploy-all` (14 CMS stacks). | FAIL — any stack stuck in CREATE_FAILED. |
| ~~`deploy_bedrock_agents`~~ | (Retired 2026-09-06 per spec `2026-09-05-cms-vfo-teardown`. `make deploy-bedrock-agents` is now a no-op stub — the VFO Bedrock Agents stack was removed.) | — |
| `seed_demo_data` | `make seed-all-demo-data`. | FAIL — seed script crashed; usually a missing CFN output. |
| `tests_e2e` | `pytest tests/e2e/test_clean_deploy.py -m e2e` — 14 setup-layer assertions (S1–S14) + 1 telemetry assertion (`test_trip_materializes`). | FAIL — pytest non-zero exit; per-test detail in `tests_e2e.log`. |
| `teardown` (trap) | `teardown_region_force.py --region <code> --stage staging`. Always runs. | FAIL — teardown surfaced a stuck delete (rare). |
| `audit` (trap) | `audit_region_orphans.py --region <code> --stage staging --report-path ~/.cms/clean-deploy/<run-id>/audit.json`. Always runs. | FAIL — region not clean after teardown; check `audit.json` for the residual resource. |

<!-- verify (deploy_all row, 14 stacks): cd deployment && make -n deploy-all DEPLOYMENT_STAGE=staging | grep -oE 'cdk deploy (cms-staging-[a-z0-9-]+ ?)+' | sed 's/cdk deploy //' | tr ' ' '\n' | grep . | sort -u | wc -l -->

The aggregate verdict in `report.json` is **PASS only when every
non-SKIP phase is PASS**. Per-test S1–S14 detail is in
`tests_e2e.log`.

### Smoke test

The smoke test for this harness is the harness itself — `tests_e2e`
phase runs the 15 deployed-infra assertions:

| Assertion | What it checks | Backed by |
|---|---|---|
| S1 | Cognito user pool exists with `cms-{stage}-*` name | `cognito-idp.list_user_pools` |
| S2 | ≥ 1 driver user in pool with permanent password | `cognito-idp.list_users` |
| S3 | Driver auth round-trip: `USER_PASSWORD_AUTH` returns IdToken | `cognito-idp.initiate_auth` |
| S4 | UI runtime config endpoint returns 200 with required keys | `requests.get(${cf_url}/runtimeConfig.json)` |
| S5 | Eval-user authenticates via `ADMIN_USER_PASSWORD_AUTH` | `cognito-idp.admin_initiate_auth` + Secrets Manager |
| S6 | Demo data seeded: signal/event catalogs + fleets/vehicles/drivers row floors | `dynamodb.scan(Select=COUNT)` |
| S7 | Decoder manifest in S3 (`<flink-bucket>/fwe-config/DecoderManifest.bin`) | `s3.head_object` |
| S8 | FleetWise CAN campaign + safety templates exist | `dynamodb.scan(cms-{stage}-campaigns)` |
| S9 | `cms_{stage}_iot_*` topic rules present; no `cms-device-policy` (device certificates get `CMS-Vehicle-IoT-Policy-Scoped` at first enrollment) | `iot.list_policies` + `iot.list_topic_rules` |
| S10 | MSK cluster ACTIVE | `kafka.describe_cluster` |
| S11 | All `cms-{stage}-flink-*` Kinesis Analytics apps RUNNING | `kinesisanalyticsv2.describe_application` |
| ~~S12~~ | (Retired 2026-09-06 per spec `2026-09-05-cms-vfo-teardown` — Bedrock Agents stack removed; VFO agents no longer deployed by CMS) | — |
| ~~S13~~ | (Retired 2026-09-06 — VFO knowledge-base S3 bucket deleted) | — |
| S14 | Resolved Bedrock inference profile is callable (one-token Converse) | `bedrock-runtime.converse(maxTokens=1)` |
| `test_trip_materializes` | Simulated vehicle trip materializes in `cms-{stage}-storage-trips` DDB within 10 min | Simulation API + `dynamodb.query(vehicleId-index)` |

Per `decisions.md` 2026-06-02 Decision A, S13 is implemented as
**S13.a only** (S3-presence check). The S13.b end-to-end agent-runtime
probe is deferred to v1.1.

### Tear-down

The orchestrator's EXIT trap **always** runs the teardown phase, even
on a phase failure. The trap:

1. Fires `teardown_region_force.py --region <code> --stage staging`.
2. Fires `audit_region_orphans.py --region <code> --stage staging
   --report-path ~/.cms/clean-deploy/<run-id>/audit.json`.
3. Emits `report.json` with the per-phase verdict map.

**Operator-disk state isolation:** the harness automatically isolates from
your operator-persisted `deployment/cdk.context.json` by relocating it before
the deploy and restoring it on exit (via the trap, regardless of exit reason).
This prevents cross-region resource collisions caused by persisted domain names
or certificate ARNs from prior deploys. For full details, see
`docs/RUNBOOK_clean_region_deploy.md` § Operator-disk state isolation.

Manual teardown (in case the trap was somehow bypassed — e.g.,
`SIGKILL`):

```bash
cd ~/connected-mobility-guidance-on-aws
deployment/.venv/bin/python deployment/scripts/teardown_region_force.py \
  --region <code> --stage staging

deployment/.venv/bin/python deployment/scripts/audit_region_orphans.py \
  --region <code> --stage staging \
  --report-path /tmp/manual-audit.json
```

`teardown_region_force.py` is read-only by default (dry-run); pass
no flags for the destructive path. `audit_region_orphans.py` is
always read-only.

### Troubleshooting

**`preflight_per_region` FAIL — Bedrock inference profile not found**:
the pinned model (`us.anthropic.claude-sonnet-4-6`) does not have a
SYSTEM_DEFINED profile in the target region. Check
[`docs/tech.md` § Bedrock SYSTEM_DEFINED inference-profile resolution](./tech.md#1-bedrock-system_defined-inference-profile-resolution)
for the per-region resolution decision tree. Either pick a region
where the profile exists (any of: ap-northeast-1, us-east-1,
us-west-2, eu-west-1) or extend the spec's resolution decision tree
to add a fallback profile for the new region.

**`preflight_strict` FAIL after `bootstrap_region` PASS**: the region
has residual `cms-staging-*` resources from a prior failed run. Read
the strict-mode output for the resource list. Common culprits:
- A `cms-staging-*` CFN stack stuck in `DELETE_FAILED` (manually
  delete via `aws cloudformation delete-stack --stack-name
  <name> --retain-resources <stuck-resource>`).
- Bedrock agents or knowledge bases left over from a prior bedrock-
  agents deploy. The `--strict` mode now enumerates these (per
  Group 2.3); delete via the AWS console or `bedrock-agent` CLI.
- An MSK cluster stuck in `DELETING` state — wait it out (~10 min)
  or escalate.

**`deploy_all` FAIL on first stack**: usually a missing CDK bootstrap
prerequisite (rare after Group 3.1's reordering — the harness now
runs bootstrap before the strict gate). Check `deploy_all.log` for
the failing stack name and CFN error.

**`tests_e2e` FAIL on `test_S14`**: `BEDROCK_INFERENCE_PROFILE_ID` is
either unset or malformed. The orchestrator's
`preflight_per_region.py --emit-env` populates it; if the test fails,
re-run `preflight_per_region.py --region <code> --emit-env` directly
and inspect the output.

**`tests_e2e` FAIL on `test_trip_materializes`**: the simulated trip
did not materialize in `cms-{stage}-storage-trips` within 10 min.
Check `flink-logs.txt` for Flink job errors; check the simulation
API status endpoint for the simulation_id. If the simulation never
emitted ignition-off (R6 risk), the polling loop times out cleanly.

**`audit` reports orphans after `teardown` PASS**: a teardown step
returned PASS but the audit found residuals. Most common cause:
CloudFront distributions in `delete-pending` state — the audit allows
a 20-min grace window. Re-run `audit_region_orphans.py` after 20 min;
if orphans persist, manually delete via the AWS console.

**`deploy_all` FAIL — `InvalidRequestException: You can't create this secret because a secret with this name is already scheduled for deletion`**:
Secrets Manager does not delete a named secret immediately.  After a
`teardown_region.py` run (or any stack deletion that removes
`cms-{stage}-demo-user-password` or `cms-{stage}-eval-runner-password`),
there is a 7-to-30 day blackout window during which the same name cannot
be reused.  CDK assigns explicit `secretName` values to these secrets, so
a redeploy inside the window fails at the `AWS::SecretsManager::Secret`
resource.

Two resolutions:

1. **Wait out the window** — the secret is permanently deleted after the
   scheduled deletion date (visible in the Secrets Manager console or via
   `aws secretsmanager describe-secret --secret-id <name>`).  Redeploy
   after that date.

2. **Force-delete immediately before redeploying** — run the following for
   each affected secret, then redeploy:

   ```bash
   aws secretsmanager delete-secret \
     --secret-id cms-<stage>-demo-user-password \
     --force-delete-without-recovery \
     --region <region>

   aws secretsmanager delete-secret \
     --secret-id cms-<stage>-eval-runner-password \
     --force-delete-without-recovery \
     --region <region>
   ```

   Replace `<stage>` and `<region>` with the target values (e.g. `staging`
   and `us-west-2`).  `--force-delete-without-recovery` is irreversible —
   only use it for these two regenerable demo/eval secrets.
   **Do not apply it to `cms-{stage}-connector-oem1-credentials`** or any
   other secret: those hold real credentials that cannot be regenerated from
   CDK.

   `teardown_region.py` runs this automatically for the two demo/eval
   secrets as part of its Step 2d cleanup, so manual intervention is only
   needed when the stack was deleted outside the teardown script (e.g., via
   the CloudFormation console or `teardown_region_force.py`).

**Operator-triggered, NOT a CI gate.** This harness is run before
release-tag promotion or before validating a new region target. Per
PRD decision #2, it is not wired into the CI pipeline; that
guarantees fresh-region cost is operator-controlled.

## Tier 3 Eval Pipeline

CMS uses a single tier of integration tests (Tier 3) that validate deployed REST/WebSocket endpoints end-to-end.

### Architecture

- `evals/runner/tier3_e2e.py` — pytest-parameterized runner, auto-skips if `STAGE_ENDPOINT` unset
- `evals/runner/reporter.py` — ported from CVX, generates regression reports (Type A: passed→failed, Type B: latency regress, Type C: tool sequence diverge)
- `evals/cases/e2e/*.yaml` — ≥5 test cases (REST + WebSocket), validated against JSON schema
- `evals/baselines/tier3.json` — golden baseline captured after fresh staging deploy in Group 5
- `evals/conftest.py` — pytest fixtures for JWT auth, endpoint resolution

### Running Locally

1. **Set environment variables:**

```bash
export STAGE_ENDPOINT='https://<api-id>.execute-api.us-west-2.amazonaws.com/prod/'
export STAGE_ENDPOINT_WSS='wss://<ws-api-id>.execute-api.us-west-2.amazonaws.com/live'
export CMS_EVAL_USERNAME='cms-eval-runner@example.invalid'  # email-as-username pool
export CMS_EVAL_PASSWORD='<from AWS Secrets Manager — see step 2>'
export COGNITO_CLIENT_ID='xxxxxxxxxxxxxxxxxxxxxxxxxx'
export AWS_REGION='us-west-2'
```

Note: the eval runner uses Cognito's non-admin `initiate_auth` endpoint and only needs the public app client ID (not the user pool ID, not AWS credentials).

2. **Capture values from staging deploy:**

```bash
# After `make staging-deploy` + cdk deploy cms-staging-eval-user complete:
STACK_NAME=cms-staging-ui
aws cloudformation describe-stacks --stack-name $STACK_NAME --region us-west-2 \
  --query 'Stacks[0].Outputs[?OutputKey==`UserPoolId`].OutputValue' --output text

# STAGE_ENDPOINT (REST API):
aws cloudformation describe-stacks --stack-name $STACK_NAME --region us-west-2 \
  --query 'Stacks[0].Outputs[?OutputKey==`APIEndpoint`].OutputValue' --output text

# STAGE_ENDPOINT_WSS (WebSocket API):
aws cloudformation describe-stacks --stack-name $STACK_NAME --region us-west-2 \
  --query 'Stacks[0].Outputs[?OutputKey==`WebSocketEndpoint`].OutputValue' --output text

# Eval user password (auto-generated 24-char string, plain text — not JSON):
aws secretsmanager get-secret-value --secret-id cms-staging-eval-runner-password \
  --region us-west-2 --query SecretString --output text
```

3. **Run the eval suite:**

```bash
# Activate venv
source .venv/bin/activate

# Run all Tier 3 cases (expects all to pass)
.venv/bin/python -m evals.runner._run_tier --tier 3 --output /tmp/eval-tier3.json

# Generate report
.venv/bin/python -m evals.runner.reporter --tier 3 \
  --results /tmp/eval-tier3.json \
  --baseline evals/baselines/tier3.json
```

### Interpreting the Report

The reporter generates a Markdown summary table with three regression types:

- **Type A (failed)**: Case passed in baseline, failed in current run → blocker, investigate immediately
- **Type B (latency)**: Case p99 latency increased >20% vs baseline → potential performance degradation
- **Type C (diverge)**: Tool sequence or response structure changed → check if intentional

Example report:

```
## Regression Summary
| Type | Count | Severity |
|------|-------|----------|
| Failed (A) | 0 | CRITICAL |
| Latency (B) | 1 | WARNING |
| Diverge (C) | 0 | INFO |

Total: 1 warning (1 latency regression)
├─ rest-vehicles-list (p99: 1800ms → 2400ms, +33%)
│  └─ Still within budget (2500ms); monitor on next run
```

### Updating the Baseline

After a successful deploy, regenerate the baseline if all cases pass:

```bash
source .venv/bin/activate
.venv/bin/python -m evals.runner._run_tier --tier 3 --output /tmp/eval-tier3.json
cp /tmp/eval-tier3.json evals/baselines/tier3.json
git add evals/baselines/tier3.json
```

This captures the current results as the new golden baseline. Commit to git.

**When to update vs investigate:**
- Update if: all cases pass, latency increases are explained (e.g., higher fleet size in demo data)
- Investigate if: any Type A failures, or Type B latency >30% regression

## Triaging Failures

### `staging-deploy` fails

1. **Pre-flight** → Run `bash deployment/scripts/preflight-staging.sh` first. Fix any blockers.
2. **Stack failure event** → Check CloudFormation console:
   ```bash
   aws cloudformation describe-stack-events --stack-name cms-staging-<stack-name> \
     --region us-west-2 --query 'StackEvents[0:5]'
   ```
3. **Lambda/ECS logs** → Check CloudWatch for the failed service:
   ```bash
   aws logs tail /aws/lambda/cms-staging-<function> --region us-west-2 --follow
   ```
4. **Common failures:**
   - **`ui_stack` rollback with "No export named cms-prod-bedrock-agents-…"** → `deployment/cdk.context.json` (gitignored, per-developer state) is polluted with prod-specific overrides like `bedrockAgentsStackName`, `uiCustomDomain`, `uiCustomDomainCertArn` from a prior prod-targeted deploy. CDK reads these as defaults for any context not explicitly passed. Surgically remove the offending keys with a small Python snippet (`json.load → ctx.pop('bedrockAgentsStackName', None) → json.dump`) and re-run staging-deploy. The deploy is idempotent. **Note:** the clean-deploy integration test harness automatically isolates from this state — see `docs/RUNBOOK_clean_region_deploy.md` § Operator-disk state isolation and `~/.kiro/specs/2026-06-03-cms-clean-deploy-context-isolation/spec.md` for the full architecture.
   - **`cms-staging-<stack>` in `ROLLBACK_COMPLETE`** → CDK won't overwrite a stack in this terminal state. Delete it first: `aws cloudformation delete-stack --stack-name cms-staging-<stack> --region us-west-2 && aws cloudformation wait stack-delete-complete …`. Then re-run staging-deploy.
   - **`bedrock_agents` stack** → Bedrock model not invocable. Check `BEDROCK_AGENT_MODEL` in Makefile; may need to bump to current Sonnet.
   - **`msk` stack** → VPC quota exhausted. Request quota increase or delete unused VPCs.
   - **`ui_stack` ValueError on synth** → `CMS_DEMO_DEFAULT_PASSWORD` not set. Export the env var: `export CMS_DEMO_DEFAULT_PASSWORD='...'`.

### Tier 3 eval suite fails

1. **Check endpoint reachable:**
   ```bash
   curl -I $STAGE_ENDPOINT/api/v1/health
   ```
   Should return HTTP 200. If 404, stack not fully deployed yet; wait 2–3 min.

2. **Check JWT acquisition:**
   ```bash
   python3 -c "from evals.runner._auth import get_jwt; print(get_jwt('$STAGE_ENDPOINT', '$CMS_EVAL_USERNAME', '$CMS_EVAL_PASSWORD'))"
   ```
   Should print a JWT (eyJ... prefix). If auth fails, check Cognito user pool exists and eval user is provisioned.

3. **Single case vs all cases:**
   - If only 1–2 cases fail: likely endpoint-specific issue (missing data, misconfigured route)
   - If all cases fail: likely auth/connectivity issue (invalid endpoint, JWT broken, security group blocking)

4. **WebSocket cases only fail:**
   - Check `STAGE_ENDPOINT_WSS` format: `wss://` prefix, not `https://`
   - Test: `python3 -c "import websockets; websockets.sync.client.connect('$STAGE_ENDPOINT_WSS')" 2>&1 | head -5`

### Prod deploy differs from staging

1. **Verify AWS credentials** (the human running `make prod-deploy`):
   - You must be authenticated to your prod account with permissions to deploy to us-east-1
   - `aws sts get-caller-identity` should match the expected prod-deploy identity
   - `aws-vault` or equivalent is recommended to scope the prod credentials to the deploy session

2. **Regional differences:**
   - Some services may not be available in us-east-1 (Bedrock models, Connect)
   - Check CloudFormation stack events for service-specific errors

3. **Stack name prefix:**
   - Staging: `cms-staging-*`
   - Prod: `cms-prod-*`
   - If seeing wrong prefix, check `DEPLOYMENT_STAGE` env var is set correctly

## Demo Identity Model (Demo Personas and Credentials)

The CMS ships with four demo personas for staging (and one admin account for prod) that enable quick login and feature exploration without operator setup of individual Cognito accounts. All demo passwords are **generated server-side, never shared with the client, and rotated via a dedicated CLI tool** — not via password field in the UI or the environment.

### Demo Personas and Minimum Groups

Each persona is assigned the narrowest Cognito group that permits them to demonstrate their intended screens:

| Persona | Email | Cognito Groups (staging) | Cognito Groups (prod) | Demo Screens |
|---------|-------|---|---|---|
| **Fleet Manager** | `FleetManager@example.com` | `fleet-operator` | `platform-admin`, `fleet-manager` | Fleet creation, vehicle management, driver management, OEM1 enroll/unenroll |
| **Connect Agent** | `agent1@cms-fleet.io` | `connect-agent`, `agent` | `agent` | Amazon Connect CCP integration widget, agent workspace |
| **Product Engineer** | `engineer@example.com` | `product-engineer` | `product-engineer` | Connected Services portal maker screens: Fault Patterns, Quality Signals (with the health rollup), Digital Thread, Campaigns and Diagnosis Workbench; the only group that can start an investigation, accept or decline one, or issue a thread's recall or software campaign |
| **Fleet Dispatcher** | `kevin.dispatch@example.com` | `dispatcher` | `dispatcher` | Vehicle map, fleet dashboard, driver monitoring, service alerts (read-only) |

**Key authorization points**:
- **Backend authorization** in `main_api/index.py` recognizes exactly three groups: `platform-admin` (cross-fleet read+write, admin operations), `fleet-operator` (per-fleet read+write), `fleet-viewer` (read-only). The Fleet Intelligence Lambda (`services/fleet_intelligence/_auth.py`) also gives `fleet-guest` and `dispatcher` read of their own fleets, gives `connected-services`, `product-engineer` and `platform-admin` read of the `/population/*` routes, and lets only `product-engineer` write there; no maker group has standing on any fleet route. `connect-agent` grants no backend privilege.
- **`FleetManager@example.com` on staging** holds `fleet-operator` (narrowest group that permits fleet CRUD and OEM1 enroll/unenroll). Admin-only operations (cross-fleet read, user management, fleet create/delete, system config) go to a separately-named admin account not listed here.
- **`FleetManager@example.com` on prod** holds `platform-admin` + `fleet-manager` and requires explicit **user authorization** to change. See § "Prod edge-gate posture" below.

### AVX Standing Groups and `custom:customerId` (staging)

The pool also carries two groups and one attribute that CMS itself never reads. CVX's AVX findings Lambda consumes them to decide who may see and approve a vehicle's Findings. The contract is CVX `docs/identity-and-standing-contract.md`.

| Pool element | Value | CMS backend effect | Used by |
|---|---|---|---|
| Group `vehicle-owner` | admin-assigned | none (not in `_OPERATOR_GROUPS`) | CVX owner standing, paired with `custom:customerId` |
| Group `fleet-driver` | admin-assigned | none (not in `_OPERATOR_GROUPS`) | CVX driver standing, paired with `custom:vehicleId` |
| Attribute `custom:customerId` | `CUST-` + 8 hex, mutable | none | CVX owner standing; must equal the vehicle row's `sold_to` |

- **Not client-writable.** Every app client's `WriteAttributes` is `["email","name"]`, so a user cannot set `custom:customerId`, `custom:vehicleId` or `custom:fleetIds` on their own account. `AttributesRequireVerificationBeforeUpdate = ["email"]`. Guards: `deployment/stacks/test_standing_claims_pool.py`, `deployment/stacks/test_client_write_attributes.py`.
- **Provisioned by script, not by the UI.** `deployment/scripts/assign_standing_claims.py` is staging-only. It checks the registry (`sold_to` must match) before writing, and a second run is a no-op:
  ```bash
  cd deployment
  python3 scripts/assign_standing_claims.py --stage staging          # dry run
  python3 scripts/assign_standing_claims.py --stage staging --apply
  ```
  It currently provisions one principal: `meridian.driver@example.com` gets `custom:customerId = CUST-004000DD` and `vehicle-owner` (applied 2026-09-24). Its existing `custom:vehicleId` is checked, not written.
- **CVX trusts these claims only behind an attestation.** `/cvx/staging/avx-{customer-id,vehicle-id,fleet-ids}-claim-trusted` are all `true` on staging since 2026-09-24. Before changing any client's `WriteAttributes`, run CVX `scripts/check-standing-claim-pools.sh`; a custom claim on any client invalidates the attestation.

### Credential Retrieval for Operators

Demo credentials are stored in AWS Secrets Manager (per-stage, not per-environment-variable). To retrieve and manually sign in:

```bash
# Set the stage and region
DEPLOYMENT_STAGE=staging
REGION=us-west-2

# Retrieve FleetManager@example.com password
aws secretsmanager get-secret-value \
  --secret-id "cms-${DEPLOYMENT_STAGE}-demo-user-password" \
  --region "$REGION" \
  --query 'SecretString' \
  --output text

# Retrieve agent1, engineer, dispatcher passwords (JSON object keyed by email)
aws secretsmanager get-secret-value \
  --secret-id "cms-${DEPLOYMENT_STAGE}-demo-persona-passwords" \
  --region "$REGION" \
  --query 'SecretString' \
  --output text | jq -r '.["agent1@cms-fleet.io"]'
```

These commands return the plaintext password. Use them only in a secure context (never share in chat, logs, or screenshots); rotation is the remediation if a password is exposed.

### Credential Rotation

Rotate demo persona passwords without a CDK redeploy:

```bash
cd deployment

# Dry-run (see what would change)
python3 scripts/rotate_demo_login.py --stage staging

# Rotate all four personas (generate new passwords server-side)
python3 scripts/rotate_demo_login.py --stage staging --apply

# Rotate one persona with a custom password (via CMS_DEMO_NEW_PASSWORD env var)
export CMS_DEMO_NEW_PASSWORD='YourNewPassword@2026'
python3 scripts/rotate_demo_login.py --stage staging --user agent1@cms-fleet.io --apply
unset CMS_DEMO_NEW_PASSWORD

# Prod requires explicit confirmation (hard-refused otherwise)
python3 scripts/rotate_demo_login.py --stage prod --apply --confirm-prod
```

All personas are rotated by default (no `--user` flag); pass `--user <email>` to rotate one. Dry-run is the default; `--apply` is required for any mutation. Prod requires an additional `--confirm-prod` flag as a safety guard.



### One-Click Login on Staging (Path A)

On staging, the quick-login buttons on the login page perform one-click sign-in: click a persona, and the browser automatically submits the password obtained from `runtimeConfig.demoPasswords`. This eliminates the step of manually copying a password from `aws secretsmanager get-secret-value`.

**Design**:
- `runtimeConfig.demoPasswords` is a map keyed by email: `{ "FleetManager@example.com": "<password>", ... }` (staging only)
- The file itself is behind CloudFront + SSO trusted-key-group, so only SSO-authenticated Amazon employees can fetch it
- Once fetched, the password authenticates against `cognito-idp:InitiateAuth` (a public AWS endpoint) from anywhere, indefinitely, until rotation
- Therefore: **the CloudFront gate protects the file, not the identity**. Any cached copy (devtools, screenshot, proxy cache) can authenticate from outside the gate

**Accepted risks** (from spec decisions.md 2026-08-07):
1. "A shared demo password is fetchable from `runtimeConfig.json` by any SSO-authenticated Amazon employee. Once fetched, it authenticates against `cognito-idp:InitiateAuth` (a public AWS endpoint) from anywhere, indefinitely, until rotation."
2. "The mitigation is rotation via `deployment/scripts/rotate_demo_login.py`, which is a 1-command operator action."
3. "The threat surface is Amazon employees only (reaching `runtimeConfig.json` requires past-SSO). Post-departure abuse is time-bounded to next rotation."
4. "Staging bundle-to-prod cross-contamination cannot re-introduce the value into the prod distribution — `runtimeConfig.json` is generated per stage at deploy time, and the built-asset guard refuses plaintext credential in the bundle. `showDemoButtons` remains false on prod."

**Deploy workflow**:

```bash
# 1. Deploy the infrastructure (includes persona-password Secrets Manager adoption)
DEPLOYMENT_STAGE=staging make staging-deploy

# 2. Regenerate runtimeConfig.json with passwords injected
#    (At this step, demoPasswords is added on staging, absent on prod)
DEPLOYMENT_STAGE=staging make regenerate-runtime-config

# Between steps 1 and 2, runtimeConfig.json exists but has NO demoPasswords key.
# This is defined behavior (not a bug): the quick-login buttons fall back to
# email-prefill-only until regenerate-runtime-config runs. Users can still
# manually paste a password from aws secretsmanager get-secret-value until the
# regenerate step completes.
```

**Intermediate state (after `cdk deploy`, before `make regenerate-runtime-config`)**:
- `runtimeConfig.showDemoButtons` is `true` (staging only)
- `runtimeConfig.demoPasswords` is **absent** (not yet injected)
- Clicking a persona button prefills the email only; Cognito SDK is not invoked
- This is the defined degrade-safe path (same fallback prod uses)

**Rotation**: Use the existing `rotate_demo_login.py` tool (unchanged). After rotation, `make regenerate-runtime-config` picks up the new value from Secrets Manager. The memorable staging password (set 2026-08-05) will be rotated back to a generated value once Path B (edge-gate on the API) is deployed as hardening, per the spec's follow-on.

### Auto-Sign-In on Landing (Group E — staging only)

Added 2026-08-10. When `runtimeConfig.demoPasswords` is present (staging, after `make regenerate-runtime-config`) and `runtimeConfig.showDemoButtons === true`, the app automatically signs in on a fresh page load without requiring the user to click a button.

**Persona selection**:
- If `localStorage['cms.lastPersona']` is set to an email present in `demoPasswords`, that persona is used.
- Otherwise the default is `FleetManager@example.com`.
- If the stored persona email is not in `demoPasswords` (e.g., a persona was renamed), falls through to `FleetManager@example.com`.

**Sign-out opt-out**:
- Sign-out sets `sessionStorage['cms.suppressAutoSignIn'] = '1'`.
- Auto-sign-in is skipped while this flag is set (current tab only).
- Closing the tab and reopening clears the flag — auto-sign-in resumes.
- This is a UX affordance, not a security control.

**Prod**: `demoPasswords` is absent from prod's `runtimeConfig.json`, so auto-sign-in never triggers on prod.

**Loading state**: The app shows a "Signing in…" spinner rather than briefly flashing the login form while the Cognito request is in-flight.

### Persona Switcher (Fix Group E — account dropdown, staging only, authenticated)

Persona-switch items are integrated directly into the account dropdown (`profileActions` in
`App.tsx`). They appear at the top of the user menu (the account button in the top-nav
header) when `showDemoButtons=true` AND `demoPasswords` is a non-empty object AND the user
is authenticated. Conditions for rendering: all three must hold simultaneously.

**Why the dropdown, not a separate overlay**: The original Group E implementation placed the
switcher as an absolute-positioned overlay inside the header wrapper (a workaround because
Cloudscape's `TopNavigation.utilities` does not accept custom React children). This appeared
as three vertical dots to the user. In Fix Group E the persona items were moved into the
existing `profileActions` array — no separate component, no overlay, no extra icon.

**Behaviour**:
- Shows four persona items at the top of the account dropdown: 🚛 Fleet Manager, 🎧 Agent,
  🔬 Product Engineer, 📋 Dispatcher (followed by a divider, then Preferences/Support/Sign out).
- The currently-signed-in persona appears as a disabled item with "(current)" appended.
- Clicking a different persona calls `simpleAuth.login(email, password, false)` via Path A
  (same credential path as the login-page buttons). Reads the password from
  `runtimeConfig.demoPasswords[email]` at click time — never stored.
- Writes `cms.lastPersona = email` (email only — no password) to localStorage at click time.
- On a failed switch, the current session is preserved (no logout).
- Does NOT clear `sessionStorage['cms.suppressAutoSignIn']` — the switcher is an explicit
  swap, not a sign-out/sign-in cycle.

**Opt out of auto-sign-in**: use the account dropdown → Sign out. That sets
`suppressAutoSignIn` and shows the login form.

**Prod**: `demoPasswords` absent → `personaItems` array is empty → persona section is
entirely absent from the account dropdown — identical to pre-Group-E behaviour.

### Credential Guard Behavior

**Built-asset credential assertion** (`assert_no_credential_in_assets.py`):
- Runs automatically before every `cdk deploy` and `ui-quick-deploy`
- Reads the stage's persona secrets from Secrets Manager at runtime (never bakes a literal)
- Scans all built JS/HTML/CSS assets for any password value
- **Fails closed** (exits non-zero) if any credential is found; redact as `len=<N> sha256=<16-hex>...` (never echoes the value)
- Fails on unrecognized stage (`DEPLOYMENT_STAGE` not in `{staging, prod}`)
- Tolerates missing secrets on new environments (`ResourceNotFoundException` → silent skip; any other error → loud exit)

**Template plaintext-credential assertion** (`_assert_no_plaintext_credential_in_template()`):
- Runs during `cdk synth` — deployment will not produce a template if this assertion fails
- Walks every CloudFormation resource for any plaintext credential shape (inline `SecretString`, plain `Password` property, etc.)
- Fails closed if any plaintext is found (synth exits 1, stack not generated)
- Prevents silent regressions where a future CDK edit re-introduces the credential into the template

### Why Edge Gates Are NOT Credential Boundaries

**Staging has a CloudFront SSO gate** — `/` and `/assets/*` return 403 unauthenticated. This protects *assets*, not *identity*. The CMS's Cognito user pool ID, app client ID, and the `InitiateAuth` API endpoint are all published in `runtimeConfig.json` and accessible from an unauthenticated request (the 403 is HTTP-level only, not API-level). Any copy of a demo password (stored in browser dev tools, a screenshot, cached by a proxy) can authenticate to that endpoint from anywhere, indefinitely, regardless of the CloudFront gate. Therefore:

- The gate is not relied upon to protect credentials.
- Credentials must not be worth publishing, because they will be published.
- All credentials are server-generated, short-lived (rotated regularly), and kept in Secrets Manager (not the bundle, not `runtimeConfig.json`, never logged or returned verbatim in any response).

See spec `.kiro/specs/2026-08-05-cms-demo-identity-model/spec.md` § "The load-bearing insight" for the full reasoning.

### Prod Edge-Gate Posture

**Status** (resolved 2026-08-07): Prod stays publicly reachable. This posture question is folded into the in-flight initiative **`2026-08-07-cms-account-provisioning-model`**, which rewrites prod's identity model (SSO auto-provisioning for Amazon users, MFA + email-verification signup for external users). An edge-gate would answer a shallower question than the account-provisioning spec does, and would be immediately re-touched by that work.

For the compensating-controls picture on prod *today* (post 2026-08-07 close-out of the demo-identity-model spec):

- All persona passwords are CDK-generated into Secrets Manager. No shared demo password ships in any template, bundle, or asset. `_assert_no_plaintext_credential_in_template()` refuses plaintext credential in synth; `assert_no_credential_in_assets.py` refuses plaintext credential in built assets (wired to `phase1` and `ui-quick-deploy`).
- `showDemoButtons` is `false` on prod; no demo affordance is rendered.
- The fail-open authorization defaults at `main_api/index.py:{736,773,793,801}` are closed in-repo (commit `d235fb31`).
- `FleetManager@example.com` still holds `platform-admin` in prod at time of writing. The `deprivilege_demo_personas.py` script is deliberately staging-locked at argparse; unlocking and running against prod is scoped into `2026-08-07-cms-account-provisioning-model`.
- Prod pool has `MfaConfiguration: OFF`. This is a separate compensating-controls decision (`Prod MFA off` P2 on the portfolio backlog); MFA becomes structural under the account-provisioning spec.

If prod exposure needs to change before that spec lands (e.g. a customer engagement demands it), the `2026-08-05-cms-demo-identity-model` close-out was explicit that Option A (SSO-gate prod) remains available as a stopgap. It is not the recommended path.

## Simulation deployment

The simulation service (`cms-{stage}-simulation` stack) deploys two ARM64 container images for the simulator and FleetWise Edge agent. By default, `make deploy-simulation` pulls pre-built images from public ECR — **no local container builder required**.

### Default deployment (published images)

```bash
make -C deployment deploy-simulation DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2
```

This pulls:
- `public.ecr.aws/o0q5e8r2/cms-sim-service:<version>` (simulator service)
- `public.ecr.aws/o0q5e8r2/cms-fwe-agent:<version>` (FleetWise Edge agent)

Version is pinned by `SIM_IMAGE_VERSION` in `deployment/stacks/_sim_image_config.py` (v0.5.0 since the v0.5.0 release, both images; until they are published at that tag, deploy the simulation stack with `SIM_IMAGE_MODE=asset` <!-- verify: grep -n '^SIM_IMAGE_VERSION' deployment/stacks/_sim_image_config.py -->).

> **Source the stage env file — and know that it is NOT sufficient on its own.**
> `make deploy-simulation` does *not* source `config/<stage>.env`, but `stacks/ui_stack.py`
> reads `CLIENT_EXTRA_IDPS` from the environment, so a bare invocation trips the federated-IdP
> guard (`aspects/provisioning_guards.py`) even when the value is set in the config file. The
> full form is:
>
> ```bash
> cd deployment && ( set -a; . config/staging.env; set +a
>   . scripts/load-federate-creds.sh
>   make deploy-simulation DEPLOYMENT_STAGE=staging )
> ```
>
> `load-federate-creds.sh` is required too: past the `CLIENT_EXTRA_IDPS` check the guard next
> demands `FEDERATE_CLIENT_ID` alongside `FEDERATE_OIDC_SECRET_ID`. The config file carries only
> the secret id; that script reads the client id (and the secret's version id) from it.
>
> The guard is correct to fire — it exists because of the 2026-08-11 prod outage where a
> deploy silently removed federated sign-in. Do not "fix" it by editing `CLIENT_EXTRA_IDPS`;
> supply the value the config file already declares.
>
> ⚠️ **This note used to stop here, and that was the bug.** Even with both of the above, a
> narrow target still synths the whole app and can delete the Federate **auto-provisioning**
> resources, because `CMS_ENABLE_INTERNAL_AUTO_PROVISIONING` is read as a **CDK context key**
> that only `phase1` translates. That is not simulation-specific and it caused a ~25-minute
> production regression on 2026-09-15 via `make data-processing`. See
> § "Narrow make targets still synth the WHOLE app" under **Deploy Commands** before running
> any narrow target, and prefer `phase1`.
>
> `deploy-simulation` additionally needs `SIM_IMAGE_MODE=asset` whenever
> `services/simulation/` has moved ahead of the pinned published tag — see
> § "Published-image provenance guard" immediately below. Requires a running Docker daemon.

### Published-image provenance guard

`published` mode pulls a **pinned tag**. If simulation source moves ahead of that tag, the
container runs old code while the deploy reports success. That failure shipped on 2026-08-13
and silently disabled the `vehicle-ecu` presence loop for six days
(`issues/2026-08-19-cms-vehicle-ecu-presence-not-resident/`).

Two constants must therefore be bumped **together**, in the same commit as any publish:

| Constant | Meaning |
|---|---|
| `SIM_IMAGE_VERSION` | the tag published and pulled |
| `SIM_IMAGE_SOURCE_COMMIT` | the commit those images were built from |

Two gates enforce this:

- **At publish** — `make publish-public-ecr VERSION=vX.Y.Z` refuses to push unless `VERSION`
  equals `SIM_IMAGE_VERSION`, before any build, scan or registry login.
- **At synth** — published mode compares the images' build inputs against
  `SIM_IMAGE_SOURCE_COMMIT` and **fails closed** on drift, listing the drifted paths. The build
  inputs are derived from the `COPY`/`ADD` lines of `services/simulation/Dockerfile` and
  `Dockerfile.fwe` (`sim_image_source_paths`), so they include `services/_shared/` (the sim-service
  image's `_shared/` overlay), plus both Dockerfiles, `services/simulation/.dockerignore` and
  `deployment/scripts/stage_ecr_resources.sh`. A file neither Dockerfile copies, such as
  `services/simulation/lambda/` or `services/simulation/tests/`, does not trip the gate. Whole
  copied directories are watched, so an edit under `services/_shared/tests/` does trip it even
  though staging prunes `tests/` from the overlay. If you add a
  build-context overlay, add it to `SIM_IMAGE_BUILDS` in `deployment/stacks/_sim_image_config.py`
  too; `test_every_copied_path_is_watched_and_tracked` fails until you do.
  <!-- verify: cd deployment && python3 -c "from stacks._sim_image_config import sim_image_source_paths; print(*sim_image_source_paths(), sep='\n')" -->

When the synth gate fires you have three options, in order of preference:

```bash
# 1. Build from this checkout (dev inner loop)
SIM_IMAGE_MODE=asset make deploy-simulation DEPLOYMENT_STAGE=staging

# 2. Republish (bump BOTH constants first, then publish)
make publish-public-ecr VERSION=v0.3.0
#    Narrow to one image only when its build inputs are provably unchanged, and retag the
#    omitted one so every image exists at the new tag:
make publish-public-ecr VERSION=v0.3.0 PUBLISH_IMAGES=cms-sim-service

# 3. Accept knowingly (loud warning, no gate)
SIM_IMAGE_ALLOW_STALE=1 make deploy-simulation DEPLOYMENT_STAGE=staging
```

The gate **degrades to a warning** — never a failure — when git metadata is unavailable (a
release archive with no `.git`, a shallow clone, or an unknown commit). That is deliberate:
the zero-builder fresh-customer path is the reason published mode exists.

Verify locally with `python3 deployment/scripts/test_sim_image_resolution.py`. The test
`test_real_repo_is_in_sync_after_republish` is a tripwire — it fails as soon as the images'
build inputs (above) outrun the pinned image.

### Custom image registry (operator override)

To use images from your own ECR or custom registry:

```bash
PUBLIC_ECR_REGISTRY=<your-registry> PUBLIC_ECR_TAG=<your-tag> \
  make -C deployment deploy-simulation DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2
```

Example: `PUBLIC_ECR_REGISTRY=123456789012.dkr.ecr.us-west-2.amazonaws.com PUBLIC_ECR_TAG=v1.2.3` points to your private registry and tag.

### Local development (custom builds)

For active development of `services/simulation/Dockerfile` or `Dockerfile.fwe`, use local container builds:

```bash
# Requires a local container builder (docker, finch, or podman)
SIM_IMAGE_MODE=asset CDK_DOCKER=finch make -C deployment deploy-simulation \
  DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2
```

See [Daemonless container builder (finch / podman)](#daemonless-container-builder-finch--podman) below for setup options.

### Per-image local build override

To iterate on a single simulation image (e.g., the Python simulator) without rebuilding FleetWise Edge from source (which takes 10+ minutes), use per-image mode overrides:

```bash
# Use published FWE image, but build simulator from local source
SIM_IMAGE_MODE=asset SIM_IMAGE_MODE_CMS_FWE_AGENT=published \
  CDK_DOCKER=finch make -C deployment deploy-simulation DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2
```

Valid `SIM_IMAGE_MODE_<IMAGE>` overrides:
- `SIM_IMAGE_MODE_CMS_FWE_AGENT=published` — pull from public ECR (v0.2.8 by default)
- `SIM_IMAGE_MODE_CMS_FWE_AGENT=asset` — build from local `services/simulation/Dockerfile.fwe`
- `SIM_IMAGE_MODE_CMS_SIM_SERVICE=published` — pull from public ECR
- `SIM_IMAGE_MODE_CMS_SIM_SERVICE=asset` — build from local `services/simulation/Dockerfile`

### Capacity and instance recycling

The FWE ASG runs EC2 instances that host persistent agent tasks and per-trip simulator tasks. Instance type and recycling parameters are configured in `deployment/stacks/simulation_stack.py`:

```python
# Instance type and sizing
instance_type = "t4g.medium"  # was t4g.small; medium accommodates agent + sidecar + per-trip simulator
# desired_capacity is deliberately NOT set — see the WS3 comment in
# simulation_stack.py. Setting it makes `cdk deploy cms-<stage>-simulation`
# reset the ASG on every deploy, bouncing running FWE agents and silently
# killing telemetry. Live desired count is owned by ECS managed scaling.
min_capacity = 1              # max=3; ECS managed scaling owns desired
```

**MaxInstanceLifetime** is set to **7 days**. This recycles instances periodically to prevent kernel-level resource accumulation (slab bloat). On deploy, the ASG replaces instances older than 7 days in a rolling fashion. Monitor CloudWatch `GroupDesiredCapacity` and `GroupTerminatingInstances` to confirm the refresh completes cleanly. A stalled recycle can indicate insufficient cluster capacity to drain tasks.

### Publishing images to public ECR (maintainer only)

To publish new simulation images to the AWS Solutions public ECR registry (release-only, requires `ecr-public:*` permissions in us-east-1):

```bash
# Prerequisite: ensure the public ECR repos exist
# Create: public.ecr.aws/o0q5e8r2/cms-sim-service
#         public.ecr.aws/o0q5e8r2/cms-fwe-agent
# (manual one-time action per CMS public-mirror setup)

# Then publish (stages build contexts, scans for secrets, builds ARM64, logs in to ECR Public, pushes)
make -C deployment publish-public-ecr VERSION=v0.2.7
```

The publisher:
1. Stages `services/simulation/` into `deployment/ecr/cms-sim-service/` and `deployment/ecr/cms-fwe-agent/`
2. Scans layers for secrets/canaries (`.publish-secrets-scan.yml`)
3. Builds both images with `--platform linux/arm64`
4. Logs into ECR Public (us-east-1 only)
5. Tags and pushes `public.ecr.aws/o0q5e8r2/<name>:VERSION`
6. Prunes untagged images

**Manual prerequisites for first-time publish:**
- Create the two public ECR repositories (`cms-sim-service` and `cms-fwe-agent`) under `public.ecr.aws/o0q5e8r2/`
- Ensure the publishing role holds `ecr-public:*` permissions in us-east-1
- Version must follow semver format (e.g., `v0.2.7`)

### Daemonless container builder (finch / podman)

CMS deploys two ARM64 container images via CDK image assets at synth/deploy time
(`deployment/stacks/simulation_stack.py` — sim-service ~line 56, fwe-agent
~line 249, both `ecs.ContainerImage.from_asset(..., platform=ecr_assets.Platform.LINUX_ARM64)`).
CDK shells out to a local container builder named by the `CDK_DOCKER` env var
(default: `docker`). You do **not** need Docker Desktop — CDK officially supports
[Finch](https://runfinch.com) (AWS-supported, rootless, Apache-2.0, no licensing)
and Podman (community-tested) as drop-in replacements.

Reference: <https://docs.aws.amazon.com/cdk/v2/guide/build-containers.html>
(AWS CDK v2 Developer Guide → "Build and deploy container image assets in CDK apps").

**On macOS arm64 (Apple Silicon) with Finch:**

```bash
# One-time install
brew install --cask finch
finch vm init           # downloads the Finch VM image
finch vm start          # starts the rootless build VM

# Per-shell (or add to ~/.zshrc / ~/.bashrc)
export CDK_DOCKER=finch

# Now run any deploy that builds an image asset
make deploy-simulation DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2
# or
make deploy-all DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2
```

The `check-docker` Makefile prereq detects `CDK_DOCKER` and validates the
chosen executable (`finch info`); the `deploy-simulation` recipe inherits
`CDK_DOCKER` from your shell env, so CDK invokes `finch build` for the
ARM64 images. ARM64 cross-build is native on Apple Silicon (no QEMU emulation),
so build times match docker.

**With Podman:**

```bash
brew install podman
podman machine init
podman machine start
export CDK_DOCKER=podman
# Podman additionally requires DOCKER_HOST to point at its socket:
export DOCKER_HOST=$(podman machine inspect --format 'unix://{{.ConnectionInfo.PodmanSocket.Path}}')

make deploy-simulation DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2
```

**Verification — confirm the right builder is being used:**

```bash
make -C deployment check-docker
# ✅ Container builder 'finch' is ready (CDK_DOCKER override)
```

If `make check-docker` reports `docker not available, but 'finch' is ready`,
you have finch installed but `CDK_DOCKER` isn't set — re-run with
`CDK_DOCKER=finch make ...` or `export CDK_DOCKER=finch` in your shell rc.

**Notes & limitations:**

- CDK does not check which Docker replacement you use; any executable that
  satisfies the docker CLI surface (`info`, `build`, `push`, `tag`, `inspect`)
  works. Both finch and podman are docker-CLI-compatible.
- BuildKit-specific flags (e.g. `DOCKER_BUILDKIT=0` workaround documented
  below) are docker-only. Finch uses nerdctl+containerd; podman uses Buildah.
  Neither needs the BuildKit workaround for `public.ecr.aws/ubuntu/ubuntu`.
- For **prod** deploys via CI/CD, prefer remote-build alternatives (CodeBuild,
  GitHub Actions, etc.) rather than depending on a local builder at all —
  see the open initiative for a `from_ecr_repository` migration.



### Docker daemon / BuildKit auth issues (Apple Silicon)

> **If Docker Desktop is unstable or BuildKit auth fails, prefer the
> [daemonless drop-in](#daemonless-container-builder-finch--podman)
> (Finch / Podman) over the Docker Desktop recovery steps below.**

These bite during any deploy that builds a Docker image asset (`cms-staging-simulation`, `cms-staging-data-processing`, anything with a `DockerImageAsset`/`PythonFunction`).

**Symptom 1: Docker Desktop crashes on launch**

Tray error like:
```
opening tray: starting electron: sending file descriptors: broken pipe
```
in `~/Library/Containers/com.docker.docker/Data/log/host/com.docker.backend.log.*`.

**Recovery**: switch to Colima with the `vz` (Virtualization.framework) vmType. It's much faster on Apple Silicon than qemu emulation and avoids the Electron tray bug entirely.

```bash
brew install qemu     # only needed once; satisfies the colima dep chain
colima delete -f
colima start --vm-type vz --cpu 4 --memory 8 --disk 60
docker info >/dev/null   # sanity
```

The first start persists `vmType: vz` to `~/.colima/default/colima.yaml`, so subsequent `colima start` invocations pick the right vmType automatically.

**Symptom 2: `docker pull` of `public.ecr.aws/...` returns 403 inside `docker build` even after a successful `docker login public.ecr.aws`**

```
ERROR: failed to solve: public.ecr.aws/ubuntu/ubuntu:22.04: failed to do request: ... 403 Forbidden
```

Affects only BuildKit's metadata `HEAD` request path. A direct `docker pull public.ecr.aws/ubuntu/ubuntu:22.04` succeeds with the same auth.

**Workaround**: disable BuildKit for this deploy.

```bash
DOCKER_BUILDKIT=0 \
  DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 \
  CMS_DEMO_DEFAULT_PASSWORD='<demo-password>' \
  DEPLOY_SIMULATION=true \
  cdk deploy cms-staging-simulation --require-approval never
```

The legacy builder finds the locally-cached image and proceeds. Subsequent BuildKit-enabled builds work once the layer is cached locally.

**Long-term fix**: switch `services/simulation/Dockerfile.fwe`'s `FROM public.ecr.aws/ubuntu/ubuntu:22.04` to either an ECR-private mirror or `ubuntu:22.04` from Docker Hub. Both eliminate the auth dance. Tracked in the backlog.

## Cost & Tear Down

### Cost Reference

Running staging deployment 24/7 incurs:

| Component | Daily Cost |
|-----------|-----------|
| Amazon MSK | ~$15–$30 |
| Kinesis Data Analytics (Flink) | ~$10–$20 |
| NAT Gateway (3x) | ~$4 |
| DynamoDB (on-demand, idle) | <$1 |
| ElastiCache Redis | ~$1 |
| IoT Core, API Gateway, Lambda | ~$1–$2 |
| **Total (24/7)** | **~$50–$150/day** |

**Monthly estimate if left running:** ~$1500–$4500/month

**Recommendation:** Tear down staging when not actively developing. Deploy only when needed (pre-demo, regression testing, etc.).

### Tear Down Procedure

```bash
make -C deployment tear-down-staging
```

When prompted: type `destroy-staging` to confirm (forces the destructive action).

**What happens:**
- All 18 CMS stacks deleted from us-west-2
- DynamoDB tables dropped (data lost permanently)
- MSK cluster terminated
- All associated resources (security groups, VPCs, IAM roles, etc.) removed
- Cost drops to $0 immediately

**Idempotency:** Safe to re-run. If stacks already deleted, command exits cleanly.

## Adding a New Eval Case

Tier 3 cases are YAML files in `evals/cases/e2e/*.yaml`. To add a new case:

1. **Copy an existing case** (e.g., `rest-health-check.yaml`) and rename:
   ```bash
   cp evals/cases/e2e/rest-health-check.yaml evals/cases/e2e/rest-fleets-list.yaml
   ```

2. **Edit the new file** and update:
   - `id`: Unique case identifier (e.g., `rest-fleets-list-001`)
   - `description`: What the case tests
   - `input.path`: API endpoint path (must start with `/api/v1/` or `/ws/`)
   - `input.method`: HTTP method (GET, POST, etc.) for REST cases
   - `input.subscribe`: Subscribe payload for WebSocket cases
   - `expected.status_code`: Expected HTTP status for REST
   - `expected.events.min_count`: Expected min events for WebSocket
   - `latency_budget_ms`: Max acceptable latency (default 5000ms for REST, 12000ms for WebSocket)

3. **Validate the case:**
   ```bash
   python3 -c "
   import yaml
   from evals.runner.schema import EvalCase
   with open('evals/cases/e2e/rest-fleets-list.yaml') as f:
     case = EvalCase.model_validate(yaml.safe_load(f))
   print(f'✓ Case {case.id} valid')
   "
   ```

4. **Commit and test:**
   ```bash
   git add evals/cases/e2e/rest-fleets-list.yaml
   ```
   Next time you run Tier 3, the new case is auto-collected and tested.

## Forward Work (Spec 2 & 3)

This spec establishes the foundation. Planned carry-over items:

### Spec 2: CMS Observability + Broader Tests

- **Tier 1 evals**: Lambda handler unit tests (pytest)
- **Tier 2 evals**: Workflow integration tests (e.g., end-to-end vehicle telemetry pipeline)
- **Tier 3 WebSocket eval**: Case 04 (`vehicle-live-state-stream`) is currently `KNOWN-FAILING` — server returns HTTP 400 because the eval runner does not yet substitute query params (`?fleetId=&token=<jwt>`) into the WebSocket URL. Add `ws_query_params` to the EvalCase schema, wire substitution into `_run_websocket`, and audit the `$connect` Lambda's exact auth contract.
- **Structured logging**: Adopt JSON-structured logs (replace print statements)
- **CloudWatch dashboards**: Fleet overview, per-vehicle health, Flink processor metrics, MSK topic lag
- **Runbooks**: Incident response (high latency, data loss, Flink restart procedures)
- **Makefile targets**: Add `eval-tier3` and `eval-update-baseline` targets for easier eval invocation

### Spec 3: CMS Tech Debt

- **Dependency scans**: `npm audit` (CMS UI has 14 CRITICAL/HIGH vulns in vite, serve, ajv), `pip-audit` (Python)
- **Code quality**: eslint, TypeScript strict mode, pylint
- **Customer sanitization**: Acme Motors references in frontend code (currently placeholder `Acme Motors` in mock data, but needs frontend label cleanup)
- **IAM least privilege**: Current deploy roles use `PowerUserAccess`; tighten to minimum required
- **Two-reviewer approval**: Prod deployments require two GitHub approvers
- **Post-deploy automation**: Admin user password reset runbook (currently manual)

### Publish-Mirror Flow (Separate Spec)

When ready to publish CMS to public GitHub mirror:
- `.publish-exclude` must strip all files flagged in `docs/SECURITY-AUDIT-FINDINGS.md` "Public mirror strip targets" section
- Secrets scanner config (expanded patterns from audit) runs pre-publish
- Commit hashes + signatures verified

---

## One-off backfill scripts

This section documents idempotent backfill utilities for correcting specific data-state issues discovered post-deployment.

### Provision an IoT certificate for an existing vehicle

Spec `.kiro/specs/2026-10-09-provision-vehicle-certificate/`. An onboard vehicle that has no
certificate (the vehicle page's Simulation tab says "This vehicle has no IoT certificate") can get one
in two ways. Both run the same checks and writes (`main_api/vehicle_cert_provision.py`): the private key
goes to Secrets Manager (`cms/{stage}/vehicle-cert/{vehicleId}`) only, the certificate is bound to the
VIN-named thing `EXCLUSIVE_THING` with `CMS-Vehicle-IoT-Policy-Scoped`, and the certificate row holds
metadata only. A vehicle that already has a certificate is refused; rotation is
`rotate_vehicle_certs.py`. `backfill_veh_vo_001_cert.py` is retired (it skipped every vehicle with a
model manifest and defaulted to the retired `CMS-Fleet-Default` manifest).

**From the UI** (platform-admin on any vehicle; a fleet operator on vehicles in their own fleets):
Simulation tab, **Provision certificate**. A vehicle with no model manifest asks for one first.
The route is `POST /api/v1/vehicles/{vehicleId}/certificate`, body `{}` or
`{"modelManifestName": "<NAME>"}`; it answers 201 `{vehicleId, hasCertificate, certificateId,
modelManifestAssigned}`, or `{error, reason}`.

**From a shell** (operator credentials; also the entry point for scripts such as CMS→ADP stage 2's
live-tier roster, which call `provision_for_operator`):

```bash
# Dry run: read-only (the process-wide guard refuses any write); prints the plan.
python3 deployment/scripts/provision_vehicle_certificate.py --vehicle-id <VEHICLE_ID>

# Provision. --vin is an optional cross-check; --model-manifest-name only for a vehicle without one.
python3 deployment/scripts/provision_vehicle_certificate.py --vehicle-id <VEHICLE_ID> \
    [--vin <VIN>] [--model-manifest-name <NAME>] --apply --account-id <ACCOUNT_ID>
```

Flags: `--stage` (default `$DEPLOYMENT_STAGE` or `staging`), `--region` (default `$AWS_REGION` or
`us-west-2`), `--profile`, and `--allow-cloud-telemetry` (only for the Connected Services portal simulator's
cloud vehicle, `docs/cs-portal-simulator-path-b.md` § 3; the route never admits a cloud vehicle). Exit codes:
0 done or dry run passed, 1 refused (the printed JSON has the `reason`), 2 argument, account or VIN
mismatch, 3 unexpected error.

**Refusals before anything is written** (409 unless noted): `vehicle_not_found` (404),
`invalid_vehicle_id` / `invalid_body` / `invalid_model_manifest_name` (400), `not_onboard`, `invalid_vin`,
`already_has_certificate`, `model_manifest_required` / `unknown_model_manifest` /
`model_manifest_not_onboard` (400), `model_manifest_already_set`, `vehicle_id_on_other_thing`,
`thing_bound_to_other_vehicle`, `thing_not_bound_to_vehicle`, `thing_has_other_principals`,
`unrecorded_certificate_on_thing` (a certificate is on the vehicle's thing with no record; inspect it with
`rotate_vehicle_certs.py --phase plan`), `secret_scheduled_for_deletion`, `provisioning_in_progress`
(another attempt holds the claim; `retryAfterSeconds` says when to retry) and `vehicle_changed` (the
vehicle moved fleet, got a manifest or had its claim change mid-request; retry).

**After the claim.** Each attempt takes a claim on the vehicle row (`certProvisioning`), assigns the
model manifest in the same write when the vehicle has none (it stays, as on creation), and records each
certificate it mints there before storing the key. Refusals found under the claim
(`already_has_certificate`, `unrecorded_certificate_on_thing`, `credentials_not_owned`) release it.

**Failures and retries.**
- A failed mint returns 502 `certificate_issue_failed`. The attempt retires the certificate it minted and
  releases the claim, so a retry starts clean. If that cleanup also fails, the response is the same but the
  claim is kept (with the certificate on record), so for 15 minutes a retry gets `provisioning_in_progress`;
  after that the next attempt retires the recorded certificate first.
- 502 `cleanup_failed` means a previous attempt's recorded certificate couldn't be retired; try again in 15
  minutes.
- 502 `attempt_expired`: an attempt that has run for 13 minutes (a stalled shell or a sleeping laptop)
  stops before its next write, because after 15 minutes another attempt may take its claim over.
- 502 `certificate_provisioning_failed` (route only): an unexpected error; try again.
- The CLI exits 3 with `{"status": "error", "type": ...}` on an unexpected AWS error (for example a
  wrong `--stage`).

A Lambda that dies mid-attempt is handled like a kept claim. Each provisioned vehicle adds one secret
($0.40/month).

---

## Simulation lifecycle

The CMS simulator service uses **two distinct ECS task families** with different lifetimes. Understanding the pairing model is essential when debugging missing telemetry, mis-routed CAN traffic, or "phantom frame loss" symptoms.

### The pairing model

| Task family                | Lifetime       | Purpose                                                                 |
|----------------------------|----------------|-------------------------------------------------------------------------|
| `cms-{stage}-fwe-agent`    | **Persistent** | One per VIN. Runs three containers: (1) `cert-init`, which fetches the vehicle's certificate and key from Secrets Manager into a task volume and exits (see [Vehicle Certificates](#vehicle-certificates)), (2) the AWS IoT FleetWise Edge agent binary, and (3) `vehicle-ecu` sidecar that owns the command subscription, manages vehicle presence state, and emits current state to the vcan device (vcan0, vcan1, …) on an idle cadence. The sidecar also drives trips: it polls the vehicle row's DynamoDB `tripIntent` (written by `_start`), drives the trip and then idles where it ended. (2) and (3) start only after `cert-init` succeeds. Vehicle is commandable whenever this task is running. |
| `cms-{stage}-fwe-simulator`| **Until stopped** | Only for a multi-car fresh run or a `force_*` option (a single-car run has none; see step 3 below). Drives the trip on the paired agent's `CAN_BUS0`, then idles in a presence loop, writing the car's position and polling `tripIntent`, until the run is stopped. |

A simulator task without a running agent for the same VIN produces zero telemetry — no agent means no decoder means no MQTT publish.

### Lookup mechanism (`simulation_lambda.py`)

When `_start(config)` is called for `mode=fwe`:

1. **`_check_running_tasks(vin)`** scans the cluster for tasks where:
   - `taskDefinitionArn` contains the literal string `"fwe-agent"`, AND
   - `lastStatus` is `RUNNING`/`PENDING`/`PROVISIONING`, AND
   - `containerOverrides[*].environment.VEHICLE_NAME` starts with the requested VIN.

   Returns the agent's `taskArn`, or `None`. **Simulator tasks for the same VIN are intentionally ignored** — they may carry stale `CAN_BUS0` overrides from a previous run.

2. **If an agent was found**: `_resolve_agent_vcan(task_arn)` reads the agent's `CAN_BUS0` env var via `ecs.describe_tasks(...)`. On any failure mode (throttle, missing overrides, missing env var) it raises `ValueError` and `_start` returns HTTP 500 with a diagnostic. **There is no silent fallback to `vcan0`** — historically that fallback caused simulators to write to a vcan device no agent was listening on, producing zero-frame trips with no log signal.

3. **If no agent was found**: `_pick_can_bus()` picks the lowest free of `vcan0`..`vcan9` (before any campaign write), or the start is refused with 503 `no_free_can_bus` / `can_bus_lookup_failed` (issue `issues/2026-11-11-fwe-agent-cap-not-enforced/`); then `ecs.run_task(cms-{stage}-fwe-agent, env={CAN_BUS0: vcanN, …})` starts a new persistent agent.
   - **Single car, no force option (the vehicle page's Start Trip, the CS portal, the video kit):** no simulator task. `_start` writes the trip intent for the new agent, whose `vehicle-ecu` sidecar drives the trip and then idles where it ended, so one process writes the car's position (issue `issues/2026-11-11-trip-end-two-position-writers/`). The agent carries `startedBy=cms-start-agent` and stays on after the run's row reaches `completed`; release it with Stop agent or `/simulation/stop/<id>`. Stop on the run (`/simulation/stop/<id>`) also removes a trip the sidecar hasn't started yet; Stop agent doesn't, so stopping the agent during its 1-2 min start leaves the trip for the car's next agent start. Refused before any write: 400 for a `driver_selection` / `driver_id` the sidecar can't parse; 409 `previous_agent_stopping` or `trip_task_stopping` (retryable, ~30 s); 409 `trip_task_running` (a `fwe-simulator` task still names this car; the body gives its `simulation_id` and `task_id`); 503 `agent_state_unknown` (the ECS check failed).
   - **Multi-car run, or a `force_*` / `force_safety_event` option:** the old path. A `fwe-simulator` task starts with `CAN_BUS0=vcanN` to match, and its presence loop writes the car's position alongside the sidecar's until the run is stopped.

4. **The DDB row** for the simulation persists `taskArn` and `agentTaskArn` so `_stop(sim_id)` can release the agent. On a single-car fresh run both are the agent (status `intent_pending` → `running` → `completed`); on the old path `taskArn` is the simulator. Without this, agents leak — one orphan per unique VIN ever simulated, each holding a vcan slot.

### How to verify the right vcan is being used

When telemetry looks wrong, **never** read raw `/ecs/cms-{stage}/fwe-agent` CloudWatch logs without first identifying which task ARN they belong to — multiple agents can be running concurrently and their log streams interleave by task ID.

Confirmed-correct procedure:

```bash
# 1. List all FWE agent tasks (after Bug-1 fix lands, this should be one
#    per actively-simulated VIN — no orphans).
aws ecs list-tasks \
  --cluster cms-staging-simulation \
  --family cms-staging-fwe-agent \
  --desired-status RUNNING \
  --region us-west-2

# 2. Describe with overrides to read the per-task VEHICLE_NAME and CAN_BUS0.
aws ecs describe-tasks \
  --cluster cms-staging-simulation \
  --tasks <taskArn-from-step-1> \
  --include OVERRIDES \
  --region us-west-2 \
  --query 'tasks[].overrides.containerOverrides[].environment[?name==`VEHICLE_NAME` || name==`CAN_BUS0`]'

# 3. Cross-check what the API thinks is the right pairing.
curl -s "$STAGE_ENDPOINT/api/simulation/agent/status" | jq '.agents[] | {taskArn, vin, status}'

# 4. Read THIS agent's logs only (replace <task-id> with the value from step 1).
aws logs tail "/ecs/cms-staging/fwe-agent" \
  --log-stream-name-prefix "fwe/fwe-agent/<task-id>" \
  --region us-west-2 --since 5m
```

If step 2 and step 3 disagree on the vcan binding for a VIN, the lookup logic is broken — file an issue and capture both outputs.

### FWE smoke-gate validation (post-deploy and per-trip)

After deploying simulation infrastructure or starting a new FWE vehicle simulation, verify that the agent is healthy and connected before sending commands. The gate MUST check both agent connection status AND telemetry freshness, not just task count.

**Correct gate logic** (what a proper smoke test does):

```bash
VEHICLE_ID="MRDN0000000000014"
REGION="us-west-2"
CLUSTER="cms-staging-simulation"

# Check 1: agentConnected on the ECS CONTAINER INSTANCE.
#
# This is a field returned by describe-container-instances — NOT a container
# environment variable, and NOT available from describe-tasks. An earlier draft
# of this runbook queried
#   describe-tasks → overrides.containerOverrides[0].environment[?name=='agentConnected']
# which can never match anything: the query returns empty, the comparison against
# "true" fails, and the gate reports failure for a healthy fleet — or, if the
# comparison is inverted, passes unconditionally. A gate that cannot observe the
# thing it gates on is worse than no gate.
#
# agentConnected is the ONLY signal that was truthful during the 2026-08-04
# incident: task lastStatus stayed RUNNING and healthStatus stayed HEALTHY while
# the container was dead and the ECS agent had lost the control plane.
ALL_CONNECTED=$(aws ecs list-container-instances \
  --cluster "$CLUSTER" --status ACTIVE --region "$REGION" \
  --query 'containerInstanceArns' --output text \
  | tr '\t' '\n' | while read -r CI; do
      [ -z "$CI" ] && continue
      aws ecs describe-container-instances \
        --cluster "$CLUSTER" --container-instances "$CI" --region "$REGION" \
        --query 'containerInstances[0].agentConnected' --output text
    done | sort -u | tr '\n' ' ' | tr '[:upper:]' '[:lower:]')
# NOTE: `aws --output text` renders booleans as Python reprs (`True`/`False`),
# so this is lower-cased before comparison. Comparing against "true" without
# normalising silently fails on a healthy fleet.
# "true" alone means every ACTIVE instance is connected.

# Check 2: telemetry freshness — QUERY the key schema, do not scan.
# The table is cms-{stage}-storage-telemetry with vehicleId (HASH) +
# timestamp (RANGE), so the newest row is one query with Limit=1. A filtered
# scan is both slower and non-deterministic on a large table.
LATEST_TELEMETRY_TS=$(aws dynamodb query \
  --table-name "cms-staging-storage-telemetry" \
  --key-condition-expression "vehicleId = :vid" \
  --expression-attribute-values "{\":vid\":{\"S\":\"$VEHICLE_ID\"}}" \
  --no-scan-index-forward --limit 1 \
  --region "$REGION" \
  --query "Items[0].timestamp.N" --output text)

NOW_MS=$(( $(date +%s) * 1000 ))
if [ -z "$LATEST_TELEMETRY_TS" ] || [ "$LATEST_TELEMETRY_TS" = "None" ]; then
  echo "❌ Gate failed: no telemetry rows for $VEHICLE_ID at all"
  exit 1
fi
AGE_S=$(( (NOW_MS - ${LATEST_TELEMETRY_TS%.*}) / 1000 ))

if [[ "$ALL_CONNECTED" == "true " ]] && [[ $AGE_S -lt 60 ]]; then
  echo "✅ Gate passed: all instances agentConnected, telemetry age=${AGE_S}s"
  exit 0
else
  echo "❌ Gate failed: agentConnected=[$ALL_CONNECTED], telemetry age=${AGE_S}s (need all true, age<60s)"
  exit 1
fi
```

Poll this for at least 5 minutes rather than sampling once — the 2026-08-04 failure took
roughly 12 minutes to manifest after a deploy, and a single sample immediately post-deploy
would have passed.

**Incorrect gate logic** (what fails silently):

```bash
# WRONG: checking runningCount == desiredCount reports success even with dead containers
RUNNING=$(aws ecs list-tasks --cluster cms-staging-simulation --family cms-staging-fwe-agent --region us-west-2 --query 'length(taskArns)' --output text)
if [[ $RUNNING -eq 1 ]]; then
  echo "✅ Agent running"; exit 0  # WRONG: ECS may report RUNNING while container is dead
fi
```

The 2026-08-04 defect: a dead simulator container left the agent task in ECS `RUNNING` / `HEALTHY` state with `agentConnected=false`, so the count-based gate reported success while commands were timing out. Always gate on `agentConnected && freshness`, never on task count alone.

### Hot-fixing `simulation_lambda.py` between full deploys

The `cms-staging-simulation-api` Lambda function is asset-bundled directly from `services/simulation/lambda/simulation_lambda.py`. For Lambda-only changes (no infrastructure delta), use `aws lambda update-function-code` — ~30 second turnaround vs ~10 minutes for a full `make staging-deploy`:

```bash
# From repo root:
cd services/simulation/lambda
zip -j /tmp/simulation_lambda.zip simulation_lambda.py
aws lambda update-function-code \
  --function-name cms-staging-simulation-api \
  --zip-file fileb:///tmp/simulation_lambda.zip \
  --region us-west-2
```

⚠ **The hot-fix is overwritten by the next full `make staging-deploy`.** Always commit the change to `main` before running the hot-fix recipe — otherwise a teammate's full deploy will revert your Lambda update without warning.

For multi-file changes (anything beyond the single Lambda module), run `make staging-deploy` instead. The hot-fix recipe is for single-file Lambda iteration only.

### Deploy-time agent drain

When `cdk deploy cms-{stage}-simulation` bumps the `cms-{stage}-fwe-agent` task definition revision, ECS does **NOT** auto-replace previously-launched task instances. The agents are launched via one-shot `run_task` calls (not service-managed), so the old container persists `Up (unhealthy)` after the revision bump, holding every ISO-TP socket binding on its assigned vcan. The new task launches but `ExampleUDSInterface::openCANChannelPort()` fails with `Cannot allocate memory (ENOMEM)` because the kernel `can_isotp` socket pool is starved.

The `make deploy-simulation` target runs `bash deployment/scripts/drain_stale_fwe_agents.sh` automatically after `cdk deploy` returns, stopping every RUNNING `cms-{stage}-fwe-agent` task whose `taskDefinitionArn` revision is below the family's latest active revision.

**To run the drain manually** (e.g., to clean up an orphan discovered via the OrphanAgent alarm):

```bash
make -C deployment drain-stale-fwe-agents \
    DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2

# Preview only (no stop-task calls):
make -C deployment drain-stale-fwe-agents \
    DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 \
    DRAIN_FLAGS="--dry-run"
```

**What disruption to expect**: an in-flight trip whose paired agent is on a stale revision will lose the last few seconds of telemetry when the agent is stopped. The next `_start` call automatically launches a new agent on the latest revision and the simulator resumes against it. Demos with explicit fwe-agent-uptime SLAs should be paused before deploys; otherwise the disruption is bounded to ≤ telemetry batch interval.

**Idempotency**: running drain twice in a row on a fully-current cluster exits 0 with `all N tasks on latest rev=X (no drain needed)` and no side effects. Safe to invoke ad-hoc.

### FWE host refresh, host metrics, and the ISO-TP socket leak

A running fwe-agent leaks one bound ISO-TP socket per UDS request that no ECU answers, which is
the normal case for a DTC poll against a fault-free ECU. Each socket pins about 256 KB of
unreclaimable kernel memory, so the host reaches `ENOMEM` in roughly 2.5 days: DTC fetches then
fail with `Cannot allocate memory`, injected faults produce no DTC row, and **ECS keeps reporting
the host and its tasks healthy the whole time**. Background and measurements:
`issues/2026-08-04-can-rcvlist-orphaned-filter-leak/`. The fix in our own image is Patch 4 in
`services/simulation/Dockerfile.fwe`; the two controls below bound the damage regardless of which
image is deployed.

#### `cms-{stage}-fwe-host-refresh` (daily, 08:00 UTC)

Snapshots the running fwe-agent tasks, terminates every FWE instance through the Auto Scaling
group without decrementing desired capacity, waits for a replacement to register ACTIVE and
connected, then restarts each snapshotted agent through the same `_agent_start` the API uses.
Agents are started by hand today, so a bare host replacement would leave fault injection dead
until someone noticed.

It does **not** restart live-tier agents (task `startedBy` = `cms-live-tier`). The live-tier
dispatcher owns those: the planner keeps every FleetWise drive clear of 07:45-08:30 UTC, the
dispatcher starts no agent inside that window, and its heal pass restarts an agent whose window
is open once the window ends, so a live-tier agent still running at 08:00 UTC is one whose
window is over. The refresh's
summary line lists them under `liveTierNotRelaunched`. Before 2026-11-08 the refresh relaunched
them without a marker, which left agents no plan item owned (CMS issue
`issues/2026-11-07-orphan-live-tier-agents-hold-cap/`).

```bash
FN=$(aws cloudformation describe-stacks --stack-name cms-staging-simulation --region us-west-2 \
      --query 'Stacks[0].Outputs[?OutputKey==`FweHostRefreshFunctionName`].OutputValue' --output text)

# Preview: what would be replaced and which agents would be restarted. Changes nothing.
aws lambda invoke --function-name "$FN" --region us-west-2 \
    --payload '{"dryRun": true}' --cli-binary-format raw-in-base64-out /dev/stdout

# Force a refresh now, skipping the 12-hour host-age floor.
# --cli-read-timeout is REQUIRED: a real refresh runs ~200 s (it waits for the host
# replacement), and the CLI's 60-second default fires first and RETRIES the invoke.
# On 2026-09-29 that retry terminated the replacement host the first run had just
# waited for. The function now has reserved concurrency 1, so the retry is throttled
# with a 429 rather than doing damage — but you still want the real result, so set
# the timeout.
aws lambda invoke --function-name "$FN" --region us-west-2 \
    --cli-read-timeout 900 --cli-connect-timeout 60 \
    --payload '{"force": true}' --cli-binary-format raw-in-base64-out /dev/stdout
```

Because the function is capped at one concurrent execution, a second refresh started while one is
running fails fast instead of interleaving. Read the outcome from the function's own log rather
than the CLI if you are unsure whether your invoke landed:

```bash
aws logs tail "/aws/lambda/$FN" --region us-west-2 --since 15m --format short | grep fwe_host_refresh
```

It refuses to replace a host younger than 12 hours unless `force` is set, or unless the host is
already unusable (`agentConnected=false`, or an ASG instance that never registered with ECS).
Retries are disabled on both the function and its schedule: a retry would run after the host is
already gone, snapshot an empty cluster, and terminate the replacement.

**A refresh is disruptive in the same way the drain above is** — an in-flight trip loses the last
few seconds of telemetry. Pause demos that span 08:00 UTC, or check the next-run window first.

#### ⚠️ A launch-template change does not reach the running host until the next refresh

`FweASG` has no instance refresh and deliberately omits `desired_capacity`, so
`cdk deploy cms-{stage}-simulation` can change the launch template — the `can-isotp` build, the
metrics sampler, anything in user data — while the in-service instance keeps running the previous
version. **After any deploy that touches FWE user data, invoke the refresh with
`{"force": true}`** and confirm the new instance came up, or the change is silently not live.

#### Host metrics: `CMS/FweHost`

A systemd timer (`cms-fwe-host-metrics.timer`, every 5 minutes) publishes
`MemAvailablePercent`, `MemAvailable`, `SUnreclaim`, `CanIsotpLoaded`, `CanIsotpSockets` (the
`can_isotp` module refcount, which equals the bound ISO-TP sockets FWE holds open) and
`CanRcvlistEntries`, dimensioned `ClusterName=cms-{stage}-simulation`. The dimension is static on
purpose: an `InstanceId` dimension would change on every daily refresh and a static alarm would
stop matching its own metric.

Note that `ss -f can -a` and `/proc/net/protocols` both report **0 CAN sockets** on a host holding
thousands of them — AF_CAN has no `sock_diag` handler. `CanIsotpSockets` is the number to watch,
and it should stay flat under steady fetch traffic. Growth of hundreds per hour means the deployed
image does not carry Patch 4.

```bash
aws cloudwatch get-metric-statistics --region us-west-2 --namespace CMS/FweHost \
  --metric-name CanIsotpSockets --dimensions Name=ClusterName,Value=cms-staging-simulation \
  --start-time "$(date -u -v-6H +%Y-%m-%dT%H:%M:%SZ)" --end-time "$(date -u +%Y-%m-%dT%H:%M:%SZ)" \
  --period 3600 --statistics Maximum --output table
```

Sampler failures go to the journal: `journalctl -t cms-fwe-host-metrics -n 20`.

#### Alarms and the subscription that is still missing

`cms-{stage}-fwe-host-memory-low` fires when `MemAvailablePercent` stays under 25% for 15 minutes.
Missing data counts as **breaching**, so a sampler that stops reporting also alarms — that silence
is the same blind spot as a full host. Expect this alarm to read ALARM between a deploy that
changes the launch template and the first refresh afterwards, because the new sampler is not
running yet.

`cms-{stage}-fwe-host-refresh-failed` fires on any error from the refresh function. A refresh that
replaced the host and then failed to restart agents is the outcome the whole control exists to
prevent, so it must not be silent.

**The alarms topic had never delivered anything.** It was encrypted with `alias/aws/sns`, whose
policy cannot be edited and does not permit CloudWatch, so every alarm action failed with
*"CloudWatch Alarms does not have authorization to access the SNS topic encryption key"* — all
three pre-existing simulation alarms included. It now uses a customer-managed key granting
`cloudwatch.amazonaws.com` and `events.amazonaws.com` the key use they need.

Delivery is verifiable without waiting for a real breach:

```bash
aws cloudwatch set-alarm-state --region us-west-2 \
    --alarm-name cms-staging-fwe-host-memory-low \
    --state-value ALARM --state-reason "delivery check"
aws cloudwatch describe-alarm-history --region us-west-2 \
    --alarm-name cms-staging-fwe-host-memory-low --history-item-type Action \
    --max-records 1 --query 'AlarmHistoryItems[0].HistoryData' --output text
# "actionState":"Succeeded" — anything else and the key policy is wrong.
```

**The topic still has zero subscriptions, so nothing reaches a human.** That is an operator
action, deliberately out of band:

```bash
aws sns subscribe --region us-west-2 \
  --topic-arn "$(aws cloudformation describe-stacks --stack-name cms-staging-simulation \
      --region us-west-2 --query 'Stacks[0].Outputs[?OutputKey==`SimulationAlarmsTopicArn`].OutputValue' \
      --output text)" \
  --protocol email --notification-endpoint <operator@example.com>
```


**Edge cases**:

- `InvalidParameterException` on `stop-task` — treated as benign (the task transitioned to STOPPED on its own between list and stop, a benign race).
- `--timeout-seconds N` (default 60) governs the wait for stopped tasks to reach `lastStatus=STOPPED`. A timeout warns but does not fail the drain.
- 0 RUNNING tasks → exit 0 with `no fwe-agent tasks to drain`.

The script source-of-truth is `deployment/scripts/drain_stale_fwe_agents.sh` with shell-shim unit tests at `deployment/scripts/test_drain_stale_fwe_agents.sh` (5 cases, all green on macOS bash 3.2).

### Upgrading the FWE agent image without a stack deploy

Every agent start runs the **latest ACTIVE** `cms-{stage}-fwe-agent` revision. The simulation Lambda strips the
revision from `FWE_TASK_DEF` (`simulation_lambda._task_family`), and the API, the host refresh and the live-tier
dispatcher all start agents through it. So registering a revision is the rollout, for every agent started afterwards,
and deregistering it is the rollback. Moving `FWE_TASK_DEF` on a Lambda changes nothing.
<!-- verify: grep -n "def _task_family" -A8 services/simulation/lambda/simulation_lambda.py -->

1. Build the agent image and push it, by digest, to a registry the task execution role can pull from (the account's
   CDK container-assets repository works). Push without attestations, so the repository holds one image manifest, not
   an index: the check below compares the running task's `imageDigest` with that digest.
2. Pick a quiet window: no live-tier agent start for at least 10 minutes. The dispatcher works from the live plan's
   `agent` items for today and yesterday; on staging nothing starts between about 00:10Z and the 05:30Z planner run.
3. Register a revision identical to the latest one except the `fwe-agent` image. Dry run first:

   ```bash
   cd deployment
   .venv/bin/python scripts/fwe_agent_image_rollout.py --region us-west-2 register \
       --from cms-staging-fwe-agent:<latest revision> \
       --image <registry>/<repository>@sha256:<digest>          # dry run: prints the one-line diff
   .venv/bin/python scripts/fwe_agent_image_rollout.py --region us-west-2 register \
       --from cms-staging-fwe-agent:<latest revision> \
       --image <registry>/<repository>@sha256:<digest> --apply  # prints the new ARN and its rollback
   ```

   The script refuses unless `--from` is the latest ACTIVE revision, the image names a digest, and the only difference
   is the `fwe-agent` image; after registering it re-reads the revision and checks tags and the image value.
4. Start one agent on a test car straight away and check it: the task runs the new revision and digest, the agent
   connects, its campaigns activate, telemetry rows arrive, a UDS DTC read works, and `CMS/FweHost` ISO-TP sockets stay
   at their usual level for an hour.
5. On any failure, deregister the new revision before the next live-tier agent start (at the latest 07:45Z, before the
   08:00Z host refresh), then stop the agents running it; live-tier agents restart on the previous revision at the
   dispatcher's next tick:

   ```bash
   aws ecs deregister-task-definition --region us-west-2 --task-definition cms-staging-fwe-agent:<new revision>
   ```

Agents already running keep their revision until they restart, so `cms-{stage}-fwe-stale-revision-agent` alarms from
the registration until the 08:00Z refresh has restarted them. The next `make deploy-simulation` registers its own
revision from the published image tag, so publish the verified image to that tag before then. Spec
`.kiro/specs/2026-12-01-fwe-agent-v1-3-5/` has the full plan used for FWE v1.3.5.

A change to the agent's build flags follows the same steps. Two agent settings live in the image rather than in the
task-definition command, so such a change stays image-only: `ENABLE_NAMED_SIGNAL_INTERFACE=true` (read by
`configure-fwe.sh`) and `staticConfig.storeAndForward` in the image's `static-config.json`. Before registering, run the
spec's `run/config_check.py` to compare the agent config the task-definition command produces in the new image with
the current one. Spec `.kiro/specs/2026-12-02-fwe-agent-feature-flags/` has the plan used for the custom-function and
store-and-forward build, including its live check (custom functions firing, no IoT Jobs subscriptions).
<!-- verify: grep -n '^ENV ENABLE_NAMED\|^RUN jq' services/simulation/Dockerfile.fwe  # the two image-carried settings -->

### Alarm runbook: orphan or stale-revision FWE agents

The simulation stack publishes three CloudWatch metrics under namespace **`FWE/Cluster`** (dimension `Stage={stage}`) every 5 minutes via the `cms-{stage}-fwe-agent-counter` Lambda:

| Metric                      | Meaning                                                                                                                              | Steady-state value |
|-----------------------------|--------------------------------------------------------------------------------------------------------------------------------------|--------------------|
| `AgentCount`                | Total RUNNING `cms-{stage}-fwe-agent` tasks in the cluster.                                                                          | Equals number of active simulations (one agent per VIN). |
| `OrphanAgentCount`          | RUNNING fwe-agent tasks whose `taskArn` is not referenced by any active sim row in `cms-{stage}-simulations` DDB (status `running`), except agents launched by the simulation API's `/agent/start` route (the vehicle page's **Start agent**, the Simulation tab, the CS portal), which ECS records with `startedBy` = `cms-start-agent`. | **0** in steady state. |
| `StaleRevisionAgentCount`   | RUNNING fwe-agent tasks whose `taskDefinitionArn` revision is below the family's latest active revision.                            | **0** in steady state. |

The Lambda's CloudWatch Errors metric also has its own alarm (the lifecycle observability is itself observable).

The five alarms (all wired to SNS topic `cms-{stage}-simulation-alarms`; the other two are
`cms-{stage}-fwe-host-memory-low` and `cms-{stage}-fwe-host-refresh-failed`, documented in
§ *FWE host refresh, host metrics, and the ISO-TP socket leak* above):

| Alarm                                          | Threshold                                       | Sensitivity        |
|------------------------------------------------|-------------------------------------------------|--------------------|
| `cms-{stage}-fwe-orphan-agent`                 | `OrphanAgentCount > 0` for 2 of 2 datapoints    | ~10-minute window  |
| `cms-{stage}-fwe-stale-revision-agent`         | `StaleRevisionAgentCount > 0` for 1 of 1        | ~5-minute window   |
| `cms-{stage}-fwe-agent-counter-errors`         | Lambda `Errors > 0` for 2 of 2 datapoints       | ~10-minute window  |

Operators subscribe to the SNS topic out-of-band:

```bash
aws sns subscribe \
  --topic-arn arn:aws:sns:us-west-2:123456789012:cms-staging-simulation-alarms \
  --protocol email --notification-endpoint <ops-email>
```

> ⚠️ **"Wired to the topic" did not mean delivered until 2026-09-28.** The topic was encrypted
> with `alias/aws/sns`, whose key policy cannot be granted to CloudWatch, so every alarm action on
> these alarms failed with *"CloudWatch Alarms does not have authorization to access the SNS topic
> encryption key"*. The topic now uses a customer-managed key. Verify delivery with
> `set-alarm-state` per § *FWE host refresh, host metrics, and the ISO-TP socket leak* rather than
> assuming it — a wired alarm action is not a delivered one.

**First-response runbook**:

- **`OrphanAgentCount > 0` for >10 min** — first list the agents with their `startedBy` (`aws ecs describe-tasks --region us-west-2 --cluster cms-{stage}-simulation --tasks $(aws ecs list-tasks --region us-west-2 --cluster cms-{stage}-simulation --family cms-{stage}-fwe-agent --desired-status RUNNING --query taskArns --output text) --query 'tasks[].[taskArn,startedBy]' --output text`): a deliberate Start agent agent carries `cms-start-agent` and is never counted, so the orphan is one with no marker and no `running` sim row. (The daily 08:00 UTC host refresh keeps a Start agent agent's marker when it relaunches it, adds none to any other agent, and never relaunches a live-tier `cms-live-tier` agent. The exemption trusts `startedBy`, which any principal with `ecs:RunTask` on `cms-{stage}-fwe-agent` can set; CloudTrail `RunTask` events are the record of who started a task. See `issues/2026-10-23-orphan-alarm-fires-on-start-agent/`.) An orphan with no marker whose `VEHICLE_NAME` is a live-tier roster car and that no open agent item covers is a live-tier agent whose stop failed: before 2026-11-08 the stop route reported an ECS error as a successful stop and a later refresh relaunched the agent unmarked (`issues/2026-11-07-orphan-live-tier-agents-hold-cap/`). Stop it vehicle-scoped through `POST /simulation/agent/stop {vin, vehicleId}`, retrying on a 503 (the route answers 503 `retryable` when ECS fails; only a 200 means the agent is gone). That issue's `ops/stop_orphans.py` makes the call after checking the car is idle, for the task ids in its `ORPHANS` map (edit the map for a new orphan; it covers only cars whose vehicleId is the VIN). It exits 1 on any answer but 200; re-run it after a 503. A running orphan cuts the next plan's agent cap. Otherwise treat it as a Bug-1-class regression. Run `make -C deployment drain-stale-fwe-agents DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2 DRAIN_FLAGS=--dry-run` first to identify the orphan ARN, then run live without `--dry-run` to reap it. If the alarm does not clear within one full eval cycle (~10 min after drain), file a P2 issue with the orphan ARN, the offending VIN (`VEHICLE_NAME` env override), and the `agentTaskArn` value of any DDB sim rows that referenced that ARN. Likely root cause: `_stop` failed to call `ecs.stop_task(agentTaskArn)` — review `services/simulation/lambda/simulation_lambda.py` `_stop()` against `test_simulation_lambda.py`.
- **`StaleRevisionAgentCount > 0` for >5 min** — a deploy-time leak. The post-deploy drain hook either did not run or did not complete. Run `make -C deployment drain-stale-fwe-agents DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2` to clear it. If the alarm does not clear, check `aws ecs describe-tasks` for the offending ARN and inspect `lastStatus` — a task stuck in `DEPROVISIONING` may need manual `aws ecs stop-task` with `--reason "manual-clear"`.
- **`cms-{stage}-fwe-agent-counter-errors`** — the counter Lambda itself is failing. Check `aws logs tail /aws/lambda/cms-{stage}-fwe-agent-counter --since 30m` for `Traceback` or AWS CLI `ClientError` messages. Likely causes: IAM drift (verify the lambda role has `ecs:ListTasks`, `ecs:DescribeTasks`, `ecs:DescribeTaskDefinition`, `dynamodb:Scan` on the simulations table, and `cloudwatch:PutMetricData` on namespace `FWE/Cluster`), DDB scan throttling (rare; the counter handles `ProvisionedThroughputExceededException` gracefully), or container packaging regression (re-run `cdk synth cms-{stage}-simulation` to confirm asset bundling).

**Verifying alarm wiring after a deploy**:

```bash
aws cloudwatch describe-alarms \
  --region us-west-2 \
  --alarm-names cms-staging-fwe-orphan-agent cms-staging-fwe-stale-revision-agent cms-staging-fwe-agent-counter-errors \
  --query 'MetricAlarms[].{Name:AlarmName,State:StateValue,Threshold:Threshold}'

aws cloudwatch list-metrics \
  --region us-west-2 --namespace FWE/Cluster

aws lambda invoke \
  --region us-west-2 \
  --function-name cms-staging-fwe-agent-counter \
  /tmp/counter-resp.json && cat /tmp/counter-resp.json
```

The `aws lambda invoke` ad-hoc invocation forces an immediate metric publish (instead of waiting up to 5 minutes for the schedule).

---

**Last updated:** 2026-05-31

---

## UI custom-domain alias — synth-time guard (staging + prod)

The CMS UI custom-domain alias (`<your-cloudfront-domain>` for
staging, `<your-cloudfront-domain>` for prod), the Cognito
unauthenticated-identity path / SpaRewriteFunction, and (staging only) the
edge auth gate are **conditional on the `uiCustomDomain` /
`uiCustomDomainCertArn` CDK context**. A `cdk deploy cms-<stage>-ui` synthesized
**without** that context silently drops them (issue
`2026-06-18-cms-ui-domain-alias-context-conditional-deploy-risk`).

A synth-time guard (`deployment/aspects/domain_alias_guard.py ::
enforce_ui_domain_alias`, wired in `app.py` via `UI_CUSTOM_DOMAIN_BY_STAGE`) now
**aborts synth** if a home-region deploy (staging in `us-west-2`, prod in
`us-east-1`) would synthesize without its alias — so a context-less deploy fails
fast with a clear message instead of dropping the domain. Cross-region
clean-deploys (region != the stage's home region) are exempt (they intentionally
skip the alias per cross-region-namespace discipline).

**Operator note:** the canonical UI deploy supplies the context automatically —
`UI_DOMAIN_CTX_FLAGS` in the `Makefile` builds `-c uiCustomDomain=… -c
uiCustomDomainCertArn=…` from `config/<stage>.env` (both `staging.env` and
`prod.env` now carry the committed domain + cert). If you ever hit the guard's
`RuntimeError`, you deployed from an environment missing those values: source
the stage's `config/<stage>.env` (or pass the `-c` flags) before retrying. Do
**not** work around the guard by removing it — that reintroduces the silent-drop
footgun.

## Driver self-vehicle-claim guard (iOS) — `DRIVER_SELF_GUARD_ENABLED`

Spec: `.kiro/specs/2026-06-19-cms-ios-driver-self-vehicle-claim/`.

The MeridianMotorsCompanion iOS app lets a driver who has **no assigned vehicle** claim one
from their fleet, reusing the CMS Fleet API (`GET /api/v1/vehicles` +
`PUT /api/v1/drivers/{id}`) with their Cognito id-token. Because staging runs a
**single consolidated Cognito pool** (the iOS app and the Fleet UI share
`cms-<stage>-ui-users`), `main_api` distinguishes a driver from an operator by
**claims**, not pool id:

- A token is treated as **driver-self** when `DRIVER_SELF_GUARD_ENABLED` is true
  AND it carries `custom:driverId` AND it is **not** in an operator group
  (`platform-admin` / `fleet-operator` / `fleet-viewer`).
- Driver-self tokens are forced non-admin and constrained to a deny-by-default
  allowlist: `GET /api/v1/vehicles` (fleet-scoped to the driver's own fleet;
  **fails closed** with 403 if the fleet can't be resolved) and
  `PUT /api/v1/drivers/{ownDriverId}` with body keys ⊆ `{assignedVehicleId}`.
  Everything else returns 403.
- Operators (group present) and no-driverId service accounts are unaffected.

### Deploy requirement

`DRIVER_SELF_GUARD_ENABLED=true` MUST be set on every `cms-<stage>-ui` deploy.
It is persisted in **both `deployment/config/staging.env` and
`deployment/config/prod.env`** and passed through by the phase1 deploy target.

**As of 2026-08-04 an unset value no longer silently disables the guard on a
deployed stage — it fails synth.** `_require_driver_self_guard()` in
`deployment/stacks/ui_stack.py` raises unless the value is truthy or
`DEPLOYMENT_STAGE` is one of `{"", dev, development, local, test}`. Dev stages may
still deploy with it off.

That guard exists because the previous silent `false` default caused a real
18-day production exposure. `DRIVER_SELF_GUARD_ENABLED=true` was committed to
`config/prod.env` on 2026-07-16 (`bd75a5c`, "closes P0 security gap in v0.2.7
sync") and prod was deployed on 2026-07-29 — yet the deployed Lambda still read
`false` on 2026-08-03, because that deploy bypassed the env-extracting Make
target. The value is read from the *deploying shell's* environment, so a bare
`cdk deploy` shipped the control off with no error and an `UPDATE_COMPLETE`
stack. Full account: `issues/2026-08-03-prod-driver-self-guard-inert/`.
Remediated 2026-08-03; prod now reports `true`.

Practical consequence: deploy `cms-<stage>-ui` via the canonical Make target
(`make prod-deploy`, `make phase1 DEPLOYMENT_STAGE=<stage>`), which exports the
value from `config/<stage>.env`. For a bare `cdk deploy`, export it yourself:

```bash
export DRIVER_SELF_GUARD_ENABLED=true
```

In the consolidated pool a disabled guard would let driver tokens hit the
no-groups admin default on the CMS API. The iOS side reads
`VSA_CMS_REST_API_URL` (Staging.xcconfig); it is empty in Release until the prod
CMS API + pool trust are wired, which hides the claim affordance in prod.

### Post-deploy smoke (verifies the guard is actually ON)

Invoke the Fleet API lambda with synthetic API-GW events and assert:
- driver token (`custom:driverId`, no group) `GET /api/v1/users` → **403**
- driver token `GET /api/v1/vehicles` → **200** (fleet-scoped)
- driver token `PUT /api/v1/drivers/<other>` → **403**
- operator token (`platform-admin`) `GET /api/v1/users` → **200** (no lockout)
## Publishing to the Public GitHub Mirror

CMS releases to the public AWS Solutions Library mirror via the canonical publish toolkit. This section describes the sync, drift-check, and publish flow.

### Before You Publish

1. **Sync the toolkit** (if not already synced):
   ```bash
   ~/.kiro/publish-toolkit/sync.sh ~/connected-mobility-guidance-on-aws
   git add scripts/
   git commit -m "chore(publish): sync canonical toolkit"
   git push
   ```

2. **Verify the sync anchor is clean**:
   ```bash
   bash scripts/lib/verify-publish-toolkit-sync.sh .
   # Exit 0 means the vendored files match the anchor (no drift)
   ```

3. **Test a dry-run**:
   ```bash
   bash scripts/publish-to-github.sh --tag v0.2.8 --dry-run
   # Review the file count and scanner output
   ```

### The Publish Flow

1. **Drift check** (step 0) — verifies the publish toolkit hasn't been edited in this repo
2. **Tag validation** — confirms the tag exists and working tree is clean
3. **Staging** — clones at the tag into a temp dir
4. **Strip** — removes files via `.publish-exclude` (including `scripts/lib/.publish-toolkit-sync`)
5. **Scan** — runs the secret scanner + `.publish-secrets-scan.yml` forbidden patterns
6. **SIM_IMAGE_VERSION preflight** — validates `SIM_IMAGE_VERSION` matches the release tag (CMS-specific; see "CMS-Specific Preflight" section in `~/.kiro/publish-toolkit/README.md`)
7. **Publish** — triggers the GitLab `publish_to_github` manual job (view progress in Pipelines)

For full details, see `~/.kiro/publish-toolkit/README.md`, including the pre-publish checklist, drift-check CI gate, and troubleshooting guide.

### SIM_IMAGE_VERSION Version Pinning

Before publishing, verify that `deployment/stacks/_sim_image_config.py` has `SIM_IMAGE_VERSION` matching the release tag:

```python
SIM_IMAGE_VERSION = "v0.2.8"  # Must match the tag you're about to publish
```

If they diverge, update the constant and re-run `make publish-public-ecr VERSION=v0.2.8` to push the sim images to the public registry, then publish the mirror. For details, see the backlog row `Sim image version pin` (P2).

To override and publish anyway (e.g., for a docs-only release), use:
```bash
PUBLISH_SKIP_SIM_IMAGE_PREFLIGHT=1 bash scripts/publish-to-github.sh --tag v0.2.8 --dry-run
```
This outputs a 4-line WARN block naming the image tag that will actually be pulled.

---

## SOVD (Remote Diagnostics) deployment

Added by spec `2026-09-01-cms-remote-diagnostics-sovd`. Deploys on-demand DTC read + clear
commands over the existing MQTT transport, with ASAM SOVD-aligned JSON and an S3 fallback
path for large payloads.

### Prerequisites

1. **Commands stack deployed** at least once (any prior `make deploy-commands` run).
   Verify: `aws cloudformation describe-stacks --stack-name cms-<stage>-commands --query 'Stacks[0].StackStatus'` returns `CREATE_COMPLETE` or `UPDATE_COMPLETE`.

2. **Sidecar container built ≥ 2026-09-01** with SOVD support (Groups 3 of the spec). If
   using published ECR images (`SIM_IMAGE_MODE=published`), ensure the tag in
   `deployment/stacks/_sim_image_config.py` reflects the SOVD-capable build. If building
   locally (`SIM_IMAGE_MODE=asset`), the current working tree is sufficient.

3. **IAM**: the sidecar ECS task role gains `s3:PutObject` on the SOVD responses bucket via
   the Task 5.2 CDK change in `deployment/stacks/simulation_stack.py`. This is wired
   automatically by `make deploy-simulation`; no manual IAM action required.

4. **DTC history table**: `cms-<stage>-storage-dtc-history` DynamoDB table must exist
   (created by the storage stack in normal `make deploy-all` flow).

5. **DMS technicians** (optional; only where DMS is deployed): the commands API role reads
   `dms-<stage>-repair-orders` to admit `dms-technician` callers, and gets `kms:Decrypt` on that
   table's key only when synth finds the key by its alias `alias/dms-<stage>-storage`. The lookup
   runs at synth (so synthesizing the CMS app needs AWS credentials) and is cached in the
   gitignored `deployment/cdk.context.json`. If DMS was deployed after this stage was first
   synthesized, synth prints a `cms:commands:dmsKmsGrantOmitted` warning and every technician is
   refused "no repair order exists"; clear the cached entry and redeploy:
   ```bash
   cd deployment
   cdk context --reset "key-provider:account=<acct>:aliasName=alias/dms-<stage>-storage:region=<region>"
   make deploy-commands DEPLOYMENT_STAGE=<stage>
   ```
   Issue: `issues/2026-11-11-commands-role-dms-ro-kms-decrypt/`.

### Deploy commands (staging)

Run in the `deployment/` directory:

```bash
# 1. Deploy the updated commands Lambda + IoT rule + SOVD responses S3 bucket
make deploy-commands DEPLOYMENT_STAGE=staging

# 2. Deploy the updated simulation service (sidecar with SOVD subscribe + UDS handlers)
make deploy-simulation SIM_IMAGE_MODE=asset DEPLOYMENT_STAGE=staging
```

For prod, substitute `DEPLOYMENT_STAGE=prod` and read **§ Sequencing Constraint** below
before applying.

### Expected outcome

After both deploys complete:

- **2 CFN stacks** `cms-<stage>-commands` and `cms-<stage>-simulation` are
  `CREATE_COMPLETE` or `UPDATE_COMPLETE`.
  <!-- verify: aws cloudformation describe-stacks --stack-name cms-staging-commands --query 'Stacks[0].StackStatus' -->
  <!-- verify: aws cloudformation describe-stacks --stack-name cms-staging-simulation --query 'Stacks[0].StackStatus' -->

- **SOVD responses S3 bucket** `cms-<stage>-storage-sovd-responses-<region>-<account>`
  exists with a 30-day lifecycle policy (spec § D4: objects expire after 30 days; the bucket
  itself is `RemovalPolicy.RETAIN` so it survives stack deletion).
  <!-- verify: aws s3api list-buckets --query "Buckets[?contains(Name, 'sovd-responses')]" -->

- **IoT rule** `<prefix>_sovd_response_rule` exists, routing
  `cms/commands/things/+/executions/+/sovd/response` to the `command_response_handler`
  Lambda.
  <!-- verify: aws iot list-topic-rules --query "rules[?contains(ruleName, 'sovd_response_rule')]" -->

### Post-deploy smoke test

```bash
make smoke-sovd-staging
```

This target (delivered by Task 5.4) invokes an SOVD `read_dtcs` on a synthetic staging
vehicle, asserts the `commands` DDB row transitions to `SUCCEEDED` within 15 s, and exits
non-zero on any failure. Run after every deploy that touches the commands stack or
simulation sidecar.

### ⚠️ Sequencing Constraint — prod deploy

> "Deploying commands to prod also ships the pending fail-open fix `142763db` for 4
> fleet-aggregate endpoints. Read the CFN diff before applying."
> — spec `2026-09-01-cms-remote-diagnostics-sovd` § Sequencing Constraint

The `142763db` commit (2026-08-23) fixes a P0 fail-open on four fleet-aggregate Lambda
endpoints that is **not yet live in prod** (the commands Lambda and the FleetAPI function
share the same CDK app and the asset hash for `FleetAPIFunction` will change alongside the
`CommandsApi` asset hash when you deploy).

Before running `make deploy-commands DEPLOYMENT_STAGE=prod`, review the full CFN changeset:

```bash
cd deployment && cdk diff cms-prod-commands --profile <profile> --region <region>
```

The changeset will include SOVD additions **plus** the `142763db` fail-open fix. The four
affected endpoints are:

- `fleet-health`
- `daily-briefing`
- `fleet-actions`
- `decision-journal`

None of those endpoints are modified by this SOVD spec, but they will ship together.
Confirm the diff is understood before approving.

### Rollback

**Commands stack** — no `ROLLBACK=1` Makefile target exists (confirmed by `grep -n ROLLBACK deployment/Makefile`
returning no matches). Roll back via CFN directly:

```bash
# Option A: redeploy from a prior git tag
git checkout <prior-tag>
make deploy-commands DEPLOYMENT_STAGE=staging

# Option B: CFN stack rollback to the previous template
aws cloudformation rollback-stack \
  --stack-name cms-staging-commands \
  --profile <profile> --region <region>
```

**Simulation sidecar** — roll back to the previous image tag:

```bash
SIM_IMAGE_VERSION=<prev-tag> make deploy-simulation SIM_IMAGE_MODE=asset DEPLOYMENT_STAGE=staging
```

Replace `<prev-tag>` with the value from `deployment/stacks/_sim_image_config.py` before
the SOVD update (check `git log -- deployment/stacks/_sim_image_config.py`).



## Meridian CS-mediated telemetry deployment — REMOVED 2026-09-19

**This section documented infrastructure that no longer exists.** The
`cms-{stage}-meridian-ingestion` stack, its DynamoDB table, 3 Lambdas
(ingest/puller/generator), API Gateway, and EventBridge Scheduler were
removed per `docs/data-products-design.md` §6.3's explicit "No side-loading"
rule — this pipeline wrote telemetry directly into
`cms-{stage}-storage-telemetry`, bypassing `cms-telemetry-preprocessed`
entirely, which produces no trips, no safety events, no maintenance alerts,
and no geofence hits, silently. See
`issues/2026-09-19-remove-meridian-side-loading-pipeline/` for the removal
record.

**Deploying the correct Meridian pipeline** requires no separate runbook
entry here — it is Kafka-native (MQTT → IoT rule → real MSK topic
`cs-product-meridian-ev` → the generic `OEMTelemetryProcessor`) and needs no
dedicated CDK stack of its own. See `docs/data-products-design.md` and
`docs/cs-portal-simulator-path-b.md` for its full design and deploy/demo
runbook, including the documented demo target `MRDN0000000000013` and its
three-write provisioning recipe.

## Connected Services consumer — CMS-side feed cache (opt-in)

Spec `2026-09-10-cms-connected-services-consumer` T1.5 / T2.0b. This is the
**consumer** half of the Connected Services pair: the producer
(`cms-{stage}-subscriptions`) serves the subscription API; CMS subscribes to it
as one ordinary subscriber and caches the pulled feed here.

The stack is **one DynamoDB table and nothing else** — no Lambda, no container,
no asset. That is worth knowing before you run it: unlike most targets in this
runbook, it cannot pick up uncommitted source from your working tree, so it is
safe to run while other work is in flight.

### Prerequisites

- Feature flag `DEPLOY_CONNECTED_SERVICES_CONSUMER=true` (see `app.py`). Absent
  the flag the stack is not synthesized at all.
- Nothing else. The table has no dependency on the producer stack — CMS's proxy
  routes reach the producer over HTTPS at runtime, not via `Fn.import_value`,
  so the two stacks deploy in either order.

### Deploy

```bash
cd deployment && make deploy-connected-services-consumer DEPLOYMENT_STAGE=staging AWS_PROFILE=default
```

The target carries the same stage-config + Federate preamble as
`deploy-commands`, and for the same reason: `cdk deploy <one-stack>` synthesizes
the **whole** app, and `ui_stack`'s provisioning guards fail closed at synth
without `CLIENT_EXTRA_IDPS` + `FEDERATE_CLIENT_ID`/`SECRET` in the environment.

<!-- verify: grep -n 'deploy-connected-services-consumer:' deployment/Makefile -->

### Expected outcome

- Stack `cms-{stage}-connected-services-consumer` at `CREATE_COMPLETE`
  (~25 seconds — it is one table).
- Table `cms-{stage}-storage-cs-feed-cache-{region}-{account}`, `ACTIVE`,
  TTL `ENABLED` on the `ttl` attribute, PITR on, `DeletionPolicy: Retain`.
- Two stack outputs: `FeedCacheTableName`, `FeedCacheTableArn`.

Staging, verified 2026-09-12: `CREATE_COMPLETE` in 23.6s; table `ACTIVE` with
`TTL=ENABLED`.

### Smoke test

Built into the make target, which exits non-zero if the table is missing, not
`ACTIVE`, or has TTL disabled. TTL is asserted rather than assumed because spec
D3 relies on TTL expiry for cache invalidation — a table that deployed
successfully with TTL off would serve stale feed data indefinitely, which is a
silent failure rather than a visible one.

### Tear-down

```bash
cdk destroy cms-staging-connected-services-consumer --profile default
```

The table's `RETAIN` policy means it **survives** the destroy, deliberately —
it holds cached subscription feed data. Delete it explicitly with
`aws dynamodb delete-table` if you actually mean to dispose of it.

### Troubleshooting

| Symptom | Cause |
|---|---|
| Stack not found in `cdk list` | `DEPLOY_CONNECTED_SERVICES_CONSUMER=true` not set — `app.py` skips the import entirely |
| Synth fails in `ui_stack` provisioning guards | Missing stage-config/Federate preamble; use the make target rather than a bare `cdk deploy` |
| Table exists but the Vehicle Detail card shows nothing | Expected until spec T2.3 lands. The table has no reader or writer yet; deploying it alone is intentionally a no-op |

### What this does NOT include

The three CMS proxy routes that read and write this cache are spec T2.3, which
is blocked on the producer side. Deploying this table is a prerequisite, not a
feature — the flag existed from T1.5 with no make target and no runbook entry,
so the table T2.3 depends on had never been created and appeared in no task.


---

## v1.5 SOVD Diagnostic Sessions — staging smoke test

Added by spec `2026-09-10-cms-dms-sovd-diagnostic-sessions-v1.5` (T6.6). This
playbook also **absorbs T5.1's end-to-end dispatch walkthrough** — see § "Why this
is a playbook and not an integration test" below for that decision.

Exercises the full cross-platform flow: a CMS fleet operator runs a remote routine,
dispatches the vehicle to a dealer, and a DMS technician picks up the same
diagnostic session and adds to it.

**Scope: staging only.** v1.5 ships staging-MVP per its PRD. Do not run the write
steps (4, 5, 10) against prod. Prod readiness is tracked as backlog row
`DMS prod deploy readiness` (P2).

### Prerequisites

| # | Requirement | Check |
|---|---|---|
| 1 | CMS commands stack deployed with v1.5 code | `aws cloudformation describe-stacks --stack-name cms-staging-commands --query 'Stacks[0].LastUpdatedTime'` is after the v1.5 commands commit |
| 2 | CMS UI deployed with the Diagnostics tab + DispatchModal | Step 2 below renders the Routines list |
| 3 | DMS API + UI deployed with the Diagnostics tab + notes endpoint | Step 8 below renders a Diagnostics tab |
| 4 | **Fleet-membership projection is fresh** | see § "The 404 that is not a 404" — this is the most common cause of a failed step 4 |
| 5 | Two credentials: a `fleet-operator` CMS user, and a `dms-technician` whose `custom:dealerIds` includes the dealer chosen in step 5 | `aws cognito-idp admin-get-user` on each |

### Acquire the two JWTs

The API Gateway Cognito authorizer requires the **IdToken**, not the AccessToken
(the AccessToken carries `client_id` but no `aud` claim and yields 401).

```bash
export AWS_REGION=us-west-2

# Resolve the staging UI app client id (do not hardcode it — it changes on pool rebuild)
export CLIENT_ID=$(aws cloudformation describe-stacks \
  --stack-name cms-staging-ui \
  --query "Stacks[0].Outputs[?contains(OutputKey,'ClientId')].OutputValue | [0]" \
  --output text --region "$AWS_REGION")

# Fleet operator
export JWT_FLEETOP=$(aws cognito-idp initiate-auth \
  --auth-flow USER_PASSWORD_AUTH \
  --auth-parameters USERNAME=<fleet-operator-email>,PASSWORD=<password> \
  --client-id "$CLIENT_ID" --region "$AWS_REGION" \
  --query 'AuthenticationResult.IdToken' --output text)

# DMS technician
export JWT_TECH=$(aws cognito-idp initiate-auth \
  --auth-flow USER_PASSWORD_AUTH \
  --auth-parameters USERNAME=<technician-email>,PASSWORD=<password> \
  --client-id "$CLIENT_ID" --region "$AWS_REGION" \
  --query 'AuthenticationResult.IdToken' --output text)
```

Resolve the two table names once (used in the verification steps):

```bash
export COMMANDS_TABLE=$(aws lambda get-function-configuration \
  --function-name $(aws cloudformation describe-stack-resources \
      --stack-name cms-staging-commands \
      --query "StackResources[?ResourceType=='AWS::Lambda::Function'].PhysicalResourceId | [0]" \
      --output text --region "$AWS_REGION") \
  --query 'Environment.Variables.COMMANDS_TABLE' --output text --region "$AWS_REGION")

export RO_TABLE=dms-staging-repair-orders
```

### The 10 steps

| # | Action | Exact URL / command | Expected result |
|---|--------|---------------------|-----------------|
| 1 | Log in to CMS as the fleet operator | `<cms-staging-url>` (staging CloudFront distribution; operator to substitute the concrete URL from `cdk.context.json` / `uiCustomDomain`) | Fleet list renders. The account must be in group `fleet-operator` and carry `custom:fleetIds` covering the target vehicle, or step 4 fails closed. |
| 2 | Open a connected vehicle → **Diagnostics** tab, run an **INERT** routine | Vehicle detail → Diagnostics → Run on an INERT row | Routine transitions to `SUCCEEDED`. STATIONARY rows (inside **What a technician can run at the shop**, which starts collapsed; expand it) render **disabled**, under one line for the group, "Not available for remote fleet operation." (once per group since 2026-09-25, not under each routine) — that is correct, not a defect. |
| 3 | Verify the session log | same tab | The run appears with its routine id and verdict. Note the `sessionId` minted on tab mount — every later step correlates on it. Confirm in DDB: `aws dynamodb scan --table-name "$COMMANDS_TABLE" --filter-expression 'attribute_exists(sessionId)' --max-items 5 --region "$AWS_REGION"` |
| 4 | Click **Dispatch to service** | same tab, `POST /api/dispatch` | Modal opens with a dealer picker. A **404 here is usually a stale fleet projection, not a missing vehicle** — see the section below before debugging anything else. |
| 5 | Pick a dealer and confirm | dispatch modal | Success. The dealer chosen here MUST be one of the technician's `custom:dealerIds`, or step 10 is denied. |
| 6 | Verify the DMS repair order exists | `aws dynamodb scan --table-name "$RO_TABLE" --filter-expression 'attribute_exists(evidence)' --max-items 5 --region "$AWS_REGION"` | A new RO with `initiated_by = "cms_booking"`, `evidence.sessionId` equal to step 3's session, and `evidence.routinesRun[0].routineId` equal to the routine from step 2. |
| 7 | Log in to DMS as the technician | `<dms-ui-url>` (dealer-management CloudFront distribution; operator to substitute the concrete URL from `dmsUiCallbackOrigin` context, without the `https://` scheme) | Service module renders. |
| 8 | Open that RO's detail | Service → the RO from step 6 | **It opens on the Diagnostics tab, not Overview** (T5.2). If it opens on Overview, check that the RO carries BOTH `initiated_by = cms_booking` and `evidence.sessionId` — either alone is intentionally not enough. |
| 9 | Verify the CMS session is visible | Diagnostics tab | Context header shows VIN / dealer / DTC / dispatched-by. Session log shows the routine run in step 2 — proving the session crossed platforms. |
| 10 | Run a **STATIONARY** routine as the technician, then re-check both surfaces | DMS Diagnostics → Invoke | Succeeds for the technician (it is refused for a fleet operator by design — D7 physical-presence). Session log now shows **both** entries under one `sessionId`. Returning to the CMS Diagnostics tab shows the technician's run too. |

### The 404 that is not a 404

Dispatch depends on the fleet-membership projection from spec
`2026-09-02-cms-dms-service-convergence`. DMS's
`source/handlers/fleet_membership.py` denies authorization when the sync-health
marker is **absent or older than `FLEET_SYNC_MAX_AGE`** (default **3600 s**, bounded
to `[60, 86400]`; an out-of-range or unparseable value fails closed with
`fleet_sync_max_age_invalid` rather than silently reverting to the default).

A stale projection returns **HTTP 404 `{"message": "Not found"}`** — deliberately
identical to a genuine not-found so the endpoint cannot be used to enumerate VINs.
The two are distinguishable **only in the logs**, by the distinct denial reason:

```bash
aws logs filter-log-events \
  --log-group-name /aws/lambda/<dms-fleet-ro-function> \
  --filter-pattern 'fleet_projection_stale' \
  --start-time $(python3 -c "import time; print(int((time.time()-900)*1000))") \
  --region "$AWS_REGION"
```

If `fleet_projection_stale` appears, the dispatch flow is not broken — the sync is.
Re-run the projection sync and repeat step 4. Treat a step-4 404 as
"check the projection" before treating it as a code defect.

### Why this is a playbook and not an integration test

T5.1 offered an automated `tests/integration/test_dispatch_flow.py` **or** a manual
staging walkthrough. The manual path was chosen deliberately: the automated version
needs CI wiring, live JWT acquisition for two personas, and a cross-repo test runner
spanning the CMS and DMS repositories — infrastructure that a single end-to-end case
does not earn, and that would most likely land shelved and rotting. A captured,
copy-paste-runnable playbook that a human actually executes is worth more than an
automated test nobody runs. The per-leg behavior it would have asserted **is** covered
by unit tests: T5.2 pins the tab-selection predicate (3 cases, all mutation-verified),
and T6.1/T6.2 pin the persona render contracts on each side.

Decision recorded in the spec's `decisions.md` (2026-09-12).


## v1 routine-result-contracts — staging smoke test

Added by spec `2026-09-10-cms-sovd-routine-result-contracts` (T6.2). Verifies that
the six pilot routines return a schema-valid `result` plus a server-computed
`verdict`, that each renders through its own custom renderer rather than the raw
JSON drawer, and that both fields survive into the DynamoDB command row.

> **PARTIALLY UNBLOCKED 2026-09-13 — one gate cleared, one remains.**
>
> 1. ~~**T2.3 has not run.**~~ **DONE 2026-09-13.** The sidecar was rebuilt from this
>    checkout and deployed: task-def `cms-staging-fwe-agent` is at **rev 30**, with
>    `vehicle-ecu` on the private CDK asset digest `c4421f6b…` (`fwe-agent` deliberately
>    stays on public `v0.3.2`). The rebuild found and fixed a defect that would have made
>    this entire playbook fail at step A1 — `routine_sims.py` was missing from the
>    Dockerfile's COPY list, so every routine returned
>    `FAILED / "schema validation failed: No module named 'services'"`, naming the wrong
>    subsystem (commit `89ac5f0c`,
>    `issues/2026-09-13-routine-sims-omitted-from-sidecar-image/`). T2.3's criterion is
>    verified **against the deployed image**, pulled from ECR by rev 30's exact digest:
>    `verdict == 'out_of_spec'`, `result.lamps[2] == 'open_circuit'` on `MRDN0000000000001`.
> 2. **Deploys are paused portfolio-wide** by operator instruction until the active specs
>    finish. Unchanged.
>
> **Also expect 0 running fwe-agent tasks before you start.** There are no ECS services in
> `cms-staging-simulation`; tasks are launched on demand by `simulation_lambda.run_task`, so
> the post-drain state is 0 and that is normal. Step A1 starting a simulation is what
> launches a task on rev 30 — which is also the step that completes T2.3's own live
> verification, so running this playbook closes both.

### Why this is 12 verifications, and why they are not 12 invocations

The task text reads "6 routines × 2 personas = 12 verifications", which is the right
count but not the right composition. The six pilots do not share a safety class, and
safety class decides who may invoke:

| Routine | Safety class | Powertrain profiles | Fleet operator (CMS) | Technician (DMS) |
|---|---|---|---|---|
| `lamp_self_check` | INERT | all four | invoke | invoke |
| `pack_isolation_test` | INERT | EV, HYBRID | invoke | invoke |
| `cell_balance_check` | INERT | EV, HYBRID | invoke | invoke |
| `o2_heater_check` | STATIONARY | ICE_GASOLINE, HYBRID | **disabled** | invoke |
| `evap_leak_test` | STATIONARY | ICE_GASOLINE, HYBRID | **disabled** | invoke |
| `abs_pump_cycle` | STATIONARY | all four | **disabled** | invoke |

A fleet operator cannot invoke a STATIONARY routine — that is spec D7
physical-presence enforcement, enforced in the UI and refused server-side. So the 12
break down as **3 CMS invocations + 3 CMS disabled-state checks + 6 DMS invocations**.
The disabled-state checks are real verifications, not filler: a STATIONARY routine
that becomes invocable for a fleet operator is a safety regression.

Values in the table above are code-derived, not transcribed. Re-derive with:

```bash
cd services && python3 -c "
import sys; sys.path.insert(0,'.')
from _shared.routine_catalog import get_routines_for_profile
from _shared.routine_result_schemas import ROUTINE_RESULT_SCHEMAS as S
seen={}
for p in ('ICE_GASOLINE','ICE_DIESEL','EV','HYBRID'):
    for e in get_routines_for_profile(p):
        if e['routine_id'] in S:
            seen.setdefault(e['routine_id'],[e.get('safety_class'),[]])[1].append(p)
for r,(sc,ps) in sorted(seen.items()): print(f'{r:22s} {sc:11s} {\",\".join(ps)}')
"
```

### Pick a HYBRID vehicle, or two of the six will be absent

Routine listing is filtered by the vehicle's powertrain profile
(`services/commands/commands_lambda.py:1084`). **HYBRID is the only profile carrying
all six pilots** — `o2_heater_check` and `evap_leak_test` are gasoline-side, while
`pack_isolation_test` and `cell_balance_check` are HV-pack-side. On a pure EV or a
pure ICE vehicle two pilots are legitimately missing from the list, which reads like
a bug and is not one.

Resolve a HYBRID demo VIN rather than hardcoding one — the demo fleet is reseeded and
was rebranded mid-flight (`decisions.md` 2026-09-13):

```bash
export AWS_REGION=us-west-2
export VEHICLES_TABLE=cms-staging-storage-vehicles

aws dynamodb scan --table-name "$VEHICLES_TABLE" \
  --projection-expression 'vehicleId,fuelType,powertrainClass' \
  --max-items 40 --region "$AWS_REGION" \
  --query 'Items[?powertrainClass.S==`HYBRID`].[vehicleId.S,fuelType.S]' --output table
```

If `powertrainClass` is absent on the rows, the model-manifest backfill has not run
for that vehicle (backlog row `Onboard model backfill`); fall back to `fuelType` and
map it through `deployment/scripts/powertrain_profiles.py`.

### Prerequisites

| # | Requirement | Check |
|---|---|---|
| 1 | ~~**T2.3 complete**~~ — **DONE 2026-09-13**, sidecar image carries this spec's sim code | `aws ecs describe-task-definition --task-definition cms-staging-fwe-agent --query 'taskDefinition.revision'` returns **30**. Do NOT also expect a running task on it beforehand — tasks are on-demand (see the banner above); step A1 is what launches one |
| 2 | CMS commands stack deployed with this spec's `_shared/` overlay | `response.result` is non-empty on a fresh run (step A1) |
| 3 | CMS UI deployed with `routine-renderers/` wired into the panel | commit `151b0548` or later in the deployed bundle |
| 4 | DMS UI deployed with the mirrored `routine-renderers/` + panel wiring | DMS T4.2 landed |
| 5 | A **HYBRID** vehicle, connected | § above |
| 6 | Two credentials: a `fleet-operator` CMS user and a `dms-technician` whose `custom:dealerIds` covers the dealer | `aws cognito-idp admin-get-user` on each |

**JWTs and table names**: reuse the setup block from § "v1.5 SOVD Diagnostic Sessions
— staging smoke test" above (`$JWT_FLEETOP`, `$JWT_TECH`, `$COMMANDS_TABLE`). Do not
duplicate it; the app client id changes on pool rebuild and one copy is enough.

### Derive the expected verdicts before you start

The sim is deterministic per `(routine_id, vehicle_id)` (spec D7), so the exact
verdict each routine will produce for your chosen VIN is computable in advance.
Do this first and keep the output beside you — it turns every step below from
"does something appear" into "does the expected value appear":

```bash
cd services && VIN=<your-hybrid-vin> python3 -c "
import os, sys; sys.path.insert(0,'.')
from simulation.routine_sims import produce_result
from _shared.routine_result_schemas import ROUTINE_RESULT_SCHEMAS as S
vin=os.environ['VIN']
for rid, schema in S.items():
    res=produce_result(rid,vin)
    print(f'{rid:22s} -> {schema[\"verdict_from_result\"](res):12s} {res}')
"
```

Most vehicles return `in_spec` on most routines by design. The seeded storytelling
overrides (`decisions.md` 2026-09-13) are the ones that show colour:
`MRDN0000000000001` → `lamp_self_check` `out_of_spec` (L-brake `open_circuit`),
`MRDN0000000000002` → `o2_heater_check` `marginal`, `MRDN0000000000015` →
`cell_balance_check` `out_of_spec`. Those three VINs are the demo path; check their
powertrain against § above before assuming a given routine is listed for them.

### Leg A — CMS fleet operator (verifications A1–A6)

Log in to CMS as the fleet operator, open the HYBRID vehicle → **Diagnostics** tab.
The `sessionId` minted on tab mount correlates every row.

| # | Routine | Action | Expected |
|---|---|---|---|
| A1 | `lamp_self_check` | Run | `lamp-self-check-renderer` appears: 8 lamp cells in a 4×2 grid, each a StatusIndicator; ambient lux below. Verdict banner matches the derived value. A red cell must correspond to `open_circuit`/`short`, amber to `dim`/`flicker`. |
| A2 | `pack_isolation_test` | Run | `pack-isolation-renderer`: measured resistance vs threshold, plus the "higher is safer" note. Banner matches derived value. |
| A3 | `cell_balance_check` | Run | `cell-balance-check-renderer`: one bar per cell (count matches `cell_voltages` length), max delta in mV above. Banner matches derived value. |
| A4 | `o2_heater_check` | **Do not run — inspect the row** (expand **What a technician can run at the shop** first; it starts collapsed) | Row renders **disabled**, under the STATIONARY group's single line "Not available for remote fleet operation." (shown once for the group since 2026-09-25, not under each routine). An enabled row here is a **safety regression** — stop and file it. |
| A5 | `evap_leak_test` | **Do not run — inspect the row** | Same disabled state, under the same group line. |
| A6 | `abs_pump_cycle` | **Do not run — inspect the row** | Same disabled state, under the same group line. |

For A1–A3, confirm the raw JSON drawer is **not** what rendered. Seeing
`session-log-response-drawer-*` instead of the named renderer means either the
registry did not resolve (`rendererFor` fell back) or the response failed schema
validation — check `response.result` in DDB before assuming a UI bug.

### Leg B — DMS technician (verifications B1–B6)

Dispatch the vehicle to the technician's dealer (steps 4–5 of the v1.5 playbook),
then log in to DMS and open the resulting repair order. It opens on the Diagnostics
tab. Run each of the six:

| # | Routine | Expected |
|---|---|---|
| B1 | `lamp_self_check` | `lamp-self-check-renderer`, as A1 |
| B2 | `pack_isolation_test` | `pack-isolation-renderer`, as A2 |
| B3 | `cell_balance_check` | `cell-balance-check-renderer`, as A3 |
| B4 | `o2_heater_check` | **Succeeds here** (technician is physically present): `o2-heater-check-renderer`, two columns — response ms and manufacturer threshold |
| B5 | `evap_leak_test` | `evap-leak-test-renderer`: system pressure and leak rate. Pressure is **negative** (a vacuum-decay test) — that is correct, not a sign error |
| B6 | `abs_pump_cycle` | `abs-pump-cycle-renderer`: observed/expected as a fraction |

B4–B6 are the verifications that A4–A6 could not perform. Together they prove the
same routine is refused for one persona and available to the other — which is the
whole point of the safety class.

### DDB verification — both fields, verbatim

For each invocation, confirm the row carries `response.verdict` **and**
`response.result`. A row with `verdict` but no `result` means the sidecar produced a
verdict from a payload it then dropped:

```bash
aws dynamodb scan --table-name "$COMMANDS_TABLE" \
  --filter-expression 'attribute_exists(#r.verdict)' \
  --expression-attribute-names '{"#r":"response"}' \
  --max-items 12 --region "$AWS_REGION" \
  --query 'Items[].{routine:response.M.routine_id.S,verdict:response.M.verdict.S,hasResult:response.M.result.M!=`null`}' \
  --output table
```

Expected: one row per invocation (9 across both legs — A1–A3 and B1–B6), each with a
non-null `verdict` and `hasResult` true. A4–A6 produce no rows, by design.

The `.M` path segments above are DynamoDB's raw type descriptors. They resolve under
**any** `--output` mode — `--query` is JMESPath evaluated against the parsed API
response, and `--output` only renders the result of that query. What `--output text`
does change is readability: it drops the projection's keys, tab-separates the values,
and orders them alphabetically by key, so the row above arrives as
`lamp_self_check<TAB>True<TAB>out_of_spec` — `hasResult` between the two you asked for
by name. Keep `--output table` (as written) or `--output json` when reading this by eye;
`--output text` is fine for piping, provided you rely on that alphabetical order rather
than the order written in the projection.

Cross-check one row against the schema rather than eyeballing it:

```bash
cd services && python3 -c "
import sys, json; sys.path.insert(0,'.')
from _shared.routine_result_schemas import validate_result, ROUTINE_RESULT_SCHEMAS as S
rid, result = '<routine_id>', json.loads('''<the result map as JSON>''')
errs = validate_result(rid, result)
print('schema errors:', errs or 'none')
print('verdict recomputed:', S[rid]['verdict_from_result'](result))
"
```

The recomputed verdict must equal the stored one. A mismatch means the sidecar's
schema copy has drifted from the deployed `_shared/` overlay — that is a T2.3
packaging bug, not a UI bug.

### What this playbook deliberately does not cover

It exercises whichever verdict the sim produces for the chosen VIN — typically
`in_spec` on most routines. It does **not** walk all three verdict bands per
renderer. That coverage is unit-level and already exists: T6.1's
`routine-renderers-verdict.test.tsx` runs 6 renderers × 3 verdicts = 18 cases in both
repos, with every payload and expected verdict generated from
`ROUTINE_RESULT_SCHEMAS` by `services/_shared/export_verdict_fixtures.py`. Trying to
reproduce 18 verdict combinations on staging would need per-band seed overrides for
every routine, which buys nothing the unit suite does not already assert and adds
demo-data noise.

What staging adds over the unit suite is the part unit tests structurally cannot
reach: that the sidecar actually ships the schema module, that the response survives
the MQTT → handler → DynamoDB path with both fields intact, and that the deployed
bundle resolves the registry.



## Safety alerts latest-event table

A fleet operator's safety-alerts page (`GET /api/v1/safety-alerts`) reads
`cms-{stage}-storage-safety-events-latest` (one row per vehicle: its newest safety-event
time) so it can read just the vehicles that can reach the page. Without it the read
queries every vehicle the operator holds, about 6.6 ms each (~20 s for 3,000 vehicles).
Background: `issues/2026-10-01-safety-alerts-operator-scan/report.md` § "Fleet scale".

Pieces, all in `cms-{stage}-storage` except the read:
- the table (`SafetyEventsLatestTable`);
- `SafetyEventLatestUpdater`, a Lambda on the safety-events table's stream that raises a
  vehicle's `latestTs` on every insert or update (it never lowers it);
- alarm `cms-{stage}-storage-safety-events-latest-updater-lag` (updater more than 15 min
  behind its stream), sent to `cms-{stage}-simulation-alarms` (the CMS alarm topic whose
  encryption lets CloudWatch publish; the simulation stack creates it);
- a marker row (`vehicleId = #backfill`), written only by the backfill script. `main_api`
  uses the table only while the marker exists, and otherwise queries every vehicle.

### First deploy, or after the table was emptied

Run from `deployment/`, with credentials for the target account:

```bash
make phase1 DEPLOYMENT_STAGE=staging        # or a storage-only deploy; creates the table and updater
.venv/bin/python scripts/backfill_safety_events_latest.py --stage staging --account-id <acct>          # dry run
.venv/bin/python scripts/backfill_safety_events_latest.py --stage staging --account-id <acct> --apply  # writes, verifies, sets the marker
```

`--apply` refuses (exit 3) unless the table is ACTIVE and the updater's stream mapping is
Enabled, because the updater covers events written after the backfill's scan. Until the
marker exists, safety-alerts pages are correct but slow. Order relative to the `main_api`
deploy does not matter.

### Audit

The dry run doubles as a read-only audit. With the marker present it exits 4 if any
vehicle has an event newer than its `latestTs` (the updater fell behind or was off). An
event written in the second before the audit can trip it too, so re-run once before
acting on an exit 4:

```bash
.venv/bin/python scripts/backfill_safety_events_latest.py --stage staging --account-id <acct>; echo "exit $?"
```

The live test checks the same property and that the deployed read uses the table. Run
it from `modules/cms_ui/source/handlers/main_api/`, on its own (other tests there stub
boto3):

```bash
LIVE_TESTS=1 ../../../../../deployment/.venv/bin/python -m pytest test_safety_alerts_fleet_scale_live.py -v -s
```

### Turning it off, or before disabling the updater

Delete the marker row first. With the marker gone the read queries every vehicle, which
is always correct:

```bash
aws dynamodb delete-item --table-name cms-staging-storage-safety-events-latest \
  --key '{"vehicleId":{"S":"#backfill"}}' --region us-west-2
```

Only then disable or remove the updater's event-source mapping. If the updater was down
for more than 24 h (records expire from the stream), or the alarm fired, delete the
marker, fix the updater, and re-run the backfill with `--apply`.

## Maintenance alerts summary table

The maintenance-alert list (`GET /api/v1/maintenance-alerts`) and
`/api/v1/maintenance-alerts/stats` read `cms-{stage}-storage-maintenance-alerts-latest`:
one row per vehicle with its newest alert time (`latestTs`) and one counter per
(severity, status). With it, `total` and `/stats` are sums of the caller's counters, and a
fleet operator's list reads only the vehicles that can reach the page. Without it, every
request counts with one query per vehicle (and `/stats` scans the alerts table), which
passes API Gateway's 29 s at roughly 1,600-2,000 vehicles in scope.
Background: `issues/2026-10-05-maintenance-alerts-fleet-scale/report.md`.

Pieces, all in `cms-{stage}-storage` except the read:
- the summary table (`MaintenanceAlertsLatestTable`) and
  `cms-{stage}-storage-maintenance-alerts-counted` (`MaintenanceAlertsCountedTable`, one
  row per alert: which counter it is in, so a replayed stream record can't count it twice);
- `MaintenanceAlertsLatestUpdater`, a Lambda on the alerts table's stream (its second
  reader, after the DMS maintenance-alert publisher) that keeps both tables exact;
- alarm `cms-{stage}-storage-maintenance-alerts-latest-updater-lag` (more than 15 min
  behind its stream), sent to `cms-{stage}-simulation-alarms`;
- a marker row (`vehicleId = #backfill`), written only by the backfill script. `main_api`
  uses the table only while the marker exists.

### First deploy, or after the tables were emptied

Run from `deployment/`, with credentials for the target account:

```bash
make phase1 DEPLOYMENT_STAGE=staging        # creates the tables and the updater
.venv/bin/python scripts/backfill_maintenance_alerts_latest.py --stage staging --account-id <acct>          # dry run
.venv/bin/python scripts/backfill_maintenance_alerts_latest.py --stage staging --account-id <acct> --apply  # counts, verifies, sets the marker
```

`--apply` refuses (exit 3) unless both tables are ACTIVE and the updater's stream mapping
is Enabled. It counts through the updater's own conditional write, so the two can run at
the same time; it verifies against a fresh read of the alerts table and writes the marker
last (exit 1 and no marker if it can't verify). Until the marker exists the routes are
correct but slow.

### Audit

The dry run is a read-only audit: it exits 4 when the marker is set but a counter, a
per-alert row or a `latestTs` disagrees with the alerts table. An alert written in the
second before the audit can trip it; re-run once before acting on an exit 4:

```bash
.venv/bin/python scripts/backfill_maintenance_alerts_latest.py --stage staging --account-id <acct>; echo "exit $?"
```

### Turning it off, or before disabling the updater

Delete the marker row first; the routes then count with queries again, which is always
correct:

```bash
aws dynamodb delete-item --table-name cms-staging-storage-maintenance-alerts-latest \
  --key '{"vehicleId":{"S":"#backfill"}}' --region us-west-2
```

Only then disable or remove the updater's mapping. If the updater was down for more than
24 h, or the alarm fired, delete the marker, fix the updater, and re-run the backfill with
`--apply`.

## DMS alert publisher alarms and re-publishing to DMS

`DmsAlertPublisher` (in `cms-{stage}-storage`, created only when `dmsEventBusName` is set)
forwards each new maintenance alert and each alert status change from the alerts table's
stream to the DMS bus `dms-{stage}-events`, where DMS stores its copy in
`dms-{stage}-telematics-events`. A record it can't publish is retried 3 times and then
dropped. Lambda `Errors` stays at 0 for those, because a partial batch failure is a normal
return. Background: `issues/2026-12-09-dms-alert-publisher-decimal-typeerror/`.

Two alarms, both sent to `cms-{stage}-simulation-alarms`:
- `cms-{stage}-storage-dms-alert-publisher-not-published`: the handler's EMF metric
  `CMS/DmsAlertPublisher` `AlertsNotPublished` (dimension `Stage`) summed over 5 min is
  ≥ 1. Each invocation reports one value: its batch item failures plus the records it
  skipped for good (no VIN in the registry, no NewImage, a MODIFY without an OldImage). A
  record that keeps failing counts once per attempt, up to 4 times.
- `cms-{stage}-storage-dms-alert-publisher-errors`: the function's Lambda `Errors` summed
  over 5 min is ≥ 1. This covers whole-invocation failures (a timeout, an init error),
  which emit no EMF line. The mapping drops the whole batch of up to 10 alerts after
  3 retries.

When either alarm fires:
1. Read the publisher's log group. Search `Failed to process record` (its `reason=` gives
   the exception class), `PutEvents rejected`, `VIN not resolved`, `has no NewImage`,
   `has no OldImage` and `AlertsNotPublished`.
2. Fix and deploy the cause.
3. Re-publish what DMS is missing. From the repo root:

```bash
S=issues/2026-12-09-dms-alert-publisher-decimal-typeerror/backfill_dms_alerts.py
deployment/.venv/bin/python $S --stage staging --write-plan /tmp/dms-plan.json   # read-only diff + plan
deployment/.venv/bin/python $S --stage staging --apply --plan /tmp/dms-plan.json \
    --expected-code-sha256 <CodeSha256 of the fixed, content-verified live zip> \
    --expected-dms-ingest-sha256 <CodeSha256 of dms-staging-telematics-ingest with the per-alert key>
```

The diff covers open alerts (OPEN/SCHEDULED/IN_PROGRESS) raised in the last 7 days
(`--days N` changes that). It looks an alert up by its own DMS row key,
`(vin, "<last_updated>#<alert_id>")`, and then at the key DMS used before 2026-12-09,
`(vin, last_updated)`, where a row counts only if it carries the alert's id (DMS issue
`issues/2026-12-09-dms-alert-key-collision/` in the DMS repo). Alerts raised in the same
second are separate rows, so every missing open alert is planned. `--apply` therefore
refuses unless the live `dms-{stage}-telematics-ingest` has the CodeSha256 you pass (a
build with that fix, recorded in the DMS issue's `summary.md`). Classes it lists but never
re-publishes: `HELD_STATUS_DIFF`, and every `NOT_OPEN_*` class.

`--apply` invokes the publisher with a synthesized INSERT stream record for each planned
alert. The same code and role as a real INSERT handle it, so it cannot send a status
change. It refuses on a plan for another stage or window, a different live `CodeSha256` on
the publisher or the DMS ingest, or a plan that no longer matches a fresh diff. It then reads every sent alert back from
DMS. Keep the plan file out of the repo: its alert and vehicle ids can contain VINs.


## Agent coverage intervals (live test vehicles)

The script `deployment/scripts/agent_fault_coverage.py` opens and closes
coverage intervals for a vehicle running an all-day FleetWise agent
(ECS task cluster `cms-{stage}-simulation`, family `cms-{stage}-fwe-agent`,
started by the `/api/simulation/vehicle/{id}/agent/start` endpoint with
`startedBy == "cms-start-agent"`).

An `agent` interval means ADP includes CMS DTC rows raised during that period;
DTC rows raised before the interval starts do not flow to ADP. The `agent` source
covers only faults — driving and charging intervals remain independent of agent
coverage (spec § D9).

### Opening an interval (`--open --from DATE`)

Dry run (no writes):

```bash
python3 deployment/scripts/agent_fault_coverage.py \
  --stage staging \
  --vehicle-id MRDCW01H8PC00V7RD \
  --open --from 2026-11-06
```

Dry run (default) describes what would happen and tests that the car is eligible
(resolves to a vehicle, has a running agent, has no live-tier roster row, etc.).
Exit 0 if eligible and no conflict; exit 2 if ineligible or read fails.

Write after a successful dry run:

```bash
python3 deployment/scripts/agent_fault_coverage.py \
  --stage staging \
  --vehicle-id MRDCW01H8PC00V7RD \
  --open --from 2026-11-06 \
  --apply --account-id <your-account-id>
```

`--apply` requires `--account-id` equal to your AWS account (verified via STS).
The script opens the interval and reads it back to confirm. Exit 0 on success;
exit 2 if the account doesn't match, the car is ineligible, or the write fails.

### Refusals for `--open` (exit 2, nothing written)

- The vehicleId or VIN doesn't resolve to exactly one vehicle row in the vehicles table.
- The vehicle's `dataSource` does not classify as `vehicle` (fail-closed on `None`).
- No RUNNING `cms-{stage}-fwe-agent` task carries the vehicle's VIN with
  `startedBy == "cms-start-agent"`.
- The vehicle has a live-tier roster row (it uses the `live` source, not `agent`).
- The `--from` date is before today UTC.
- Any required read fails.

### Closing an interval (`--close --until DATE`)

Dry run:

```bash
python3 deployment/scripts/agent_fault_coverage.py \
  --stage staging \
  --vehicle-id MRDCW01H8PC00V7RD \
  --close --until 2026-11-07
```

Write:

```bash
python3 deployment/scripts/agent_fault_coverage.py \
  --stage staging \
  --vehicle-id MRDCW01H8PC00V7RD \
  --close --until 2026-11-07 \
  --apply --account-id <your-account-id>
```

The `--until` date is exclusive. An interval closed on a date takes effect from
the next UTC day; a close on or before today UTC is refused (exit 2), since it
would retroactively remove coverage from today or earlier after ADP has read it.

### Resource policy (live since 2026-11-06 14:23Z)

The `record-coverage` table's resource policy (stack `cms-staging-storage`) restricts
item writes to:

- `role/cms-staging-managed-history-TopupLambdaRole*` — the top-up Lambda that extends
  `backfill` intervals daily
- `user/*` — IAM users (an operator's own IAM user, for manual operations)
- `role/aws-reserved/sso.amazonaws.com/*` — SSO session roles

The `agent_fault_coverage.py` script runs as an IAM user and has write permission.
Assumed roles (e.g., `role/SomeAssumedRole`) are denied item writes and will fail
at the PUT step with `AccessDeniedException`.

To open or close an interval:

1. Use your IAM user credentials (no assumed role): `aws sts get-caller-identity`
   should show `"Arn": "arn:aws:iam::<account>:user/<your-username>"`.
2. The `--apply` command verifies your account; `--account-id <your-account>` ensures
   you don't cross-account by mistake.

If you are using an assumed role, apply the interval manually by DynamoDB
PutItem or contact an account operator who has user credentials.

### Close rule

A close writes `untilDate` to the open interval's row (making it past the interval's
`fromDate`). The next ADP daily run skips coverage for that VIN on days from `untilDate`
onward. Faults already read and stored in `fleet_ops.faults` are not affected;
they remain as `source 'cms'`.


### Coverage sources

ADP's daily jobs read CMS coverage intervals to determine which data sources provide
driving, charging, or fault information for each vehicle-day. Coverage intervals are
open-ended by source; a vehicle can have multiple simultaneous intervals from different
sources.

<!-- verify: grep -c "agent\|backfill\|live" deployment/scripts/_lib/record_coverage.py | grep -E "^(3|4|5)" -->

| Source | Covers | Usage |
|--------|--------|-------|
| `agent` | Faults only | A FleetWise agent running on a vehicle (spec § D9). ADP reads CMS `dtc_history` rows raised during the interval. Trips and charging remain covered by their own intervals (usually `backfill`). Opened with `agent_fault_coverage.py --open --from DATE`; closed with `--close --until DATE`. |
| `backfill` | Driving only | Managed-history top-up Lambda extends daily. ADP reads CMS trips within the interval from the top-up's writes. Used for non-FleetWise vehicles or test vehicles receiving synthetic trips. |
| `live` | Driving, charging, faults | Live-tier roster vehicle (spec § D4). ADP reads CMS trips and DTC rows raised during the interval; charging sessions are read from CMS. Flink planner/dispatcher manages roster membership; live intervals are opened by `live_tier_roster.py --apply` and are exclusive with `agent` intervals (I4). |

For a vehicle on a given day:
- If an `agent` interval covers the day, ADP reads CMS faults (DTCs) but trips from `backfill` (if present).
- If a `live` interval covers the day, ADP reads driving, charging, and faults from CMS; no top-up.
- If neither `agent` nor `live` covers the day but `backfill` does, ADP reads trips only (generated faults apply).
- If no interval covers the day, ADP generates trips (zero) and faults from rules.

