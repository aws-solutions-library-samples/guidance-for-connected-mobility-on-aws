# Connected Services Portal: OEM2 Manifest-Driven Simulation (Path B)

**Spec**: `.kiro/specs/2026-09-12-cs-simulator-oem2-manifest-path/`  
**Date verified**: 2026-09-13

---

## Portal-to-Topic Trigger Chain

The Connected Services portal (`cs.staging.example.com`) enables vehicle simulation via an HTTP interface that gates traffic by rule-name allowlist and fleet scope before any vehicle produces telemetry.

### 1. Portal sends rule_name in POST /start

The portal **sends** the product rule name in the request body, sourced from `runtimeConfig.simulationProductRuleName`:

```json
POST /api/simulation/start
{
  "vehicles": ["MRDN0000000000013"],
  "rule_name": "cms_staging_cs_product_meridian_ev_rule",
  "trips": 1,
  "city": "seattle",
  "route_length": 8
}
```

**Important distinction**: `vehicles` carries the **vehicleId** (`MRDN0000000000013`). After
the 2026-11 vehicleId = VIN migration vehicleId equals the VIN, so either value is accepted; before the
migration the vehicleId was a surrogate `VEH-` id and passing the VIN returned `{}` → 404.
Two different lookups key on it:

- `resolve_vins_to_fleets` (authorization) queries the fleet-enrollment table's `vehicleId-index`,
  so it resolves **vehicleId → fleet**. Before the 2026-11 vehicleId = VIN migration, passing a real VIN returned `{}` and the route
  answered 404; now the VIN is the vehicleId.
- `_start` (execution) then normalizes each bare vehicleId into
  `{"vehicleId": ..., "vin": <looked up from the vehicles table>}` and passes that on as
  `--vehicle-config`.

The demo vehicle's two identifiers (equal since the 2026-11 vehicleId = VIN migration; before that, vehicleId
was a surrogate `VEH-` id):
- **vehicleId**: `MRDN0000000000013` — what you send to `/start`
- **VIN**: `MRDN0000000000013` — stored on the vehicle row and used for the IoT Thing name

Measured 2026-09-13 (pre-migration): passing the surrogate vehicleId returned
`{'<surrogate-id>': 'flt-meridian-range-001'}`, while
`resolve_vins_to_fleets(['MRDN0000000000013'])` returned `{}`. Related open issue:
`issues/2026-09-05-vehicleid-diverges-from-vin`.

### 2. Lambda allowlists rule_name by EXACT match

The Lambda handler (`simulation_lambda.py`) validates the caller-supplied `rule_name` against an
allowlist of **suffixes**, stage-qualified at use time:

```python
_ALLOWED_RULE_SUFFIXES = (
    "iot_msk_rule",                 # CMS-native: cms_{STAGE}_iot_msk_rule
    "cs_product_meridian_ev_rule",  # CS product:  cms_{STAGE}_cs_product_meridian_ev_rule
)

def _resolve_rule_name(config: dict) -> str:
    default = f"cms_{STAGE}_iot_msk_rule"
    raw = config.get("rule_name", None)
    if not isinstance(raw, str) or not raw:
        return default
    allowed = {f"cms_{STAGE}_{suffix}" for suffix in _ALLOWED_RULE_SUFFIXES}
    if raw in allowed:
        return raw
    return default
```

<!-- verify: sed -n '/^def _resolve_rule_name/,/return default/p' services/simulation/lambda/simulation_lambda.py -->

- The check is **set membership on the full name** — `raw in allowed`. Not a prefix, suffix,
  substring or regex test. `cms_staging_iot_msk_rule_evil` and `evil_cms_staging_iot_msk_rule` both
  contain an allowlisted name in full and are both **rejected**; five regression cases pin this,
  and mutating the test to `startswith`/`in` fails four of them.
- Anything not on the allowlist — arbitrary strings, `""`, `None`, non-string types, whitespace-padded
  or case-shifted variants — **falls back to the CMS-native default**. That default is itself the R6
  regression guard.
- The fallback is **deliberate and silent**: a caller-chosen rule name is a caller-chosen data
  destination, so an unrecognised one must not be honoured. The operational consequence is worth
  knowing — a typo'd `rule_name` does not error, it routes the run to the CMS-native topic. A
  simulation that "worked" but produced nothing on the product topic is the symptom to look for.
- Adding a product means adding a suffix here. There is no denylist.

### 3. Connected-Services authorization scope

The `connected-services` principal is admitted on exactly three routes, each fleet-scoped:

| Route | Method | Admitted for `connected-services`? |
|---|---|---|
| `/api/simulation/start` | POST | yes — fleet-scoped |
| `/api/simulation/stop/{id}` | POST | yes — fleet-scoped |
| `/api/simulation/status/{id}` | GET | yes — fleet-scoped |
| `/api/simulation/agent/start` | POST | **no — 403** |
| `/api/simulation/agent/logs/{vin}` | GET | **no — 403** |
| `/api/simulation/agent/stop`, `/list`, `/drivers`, `/campaigns`, `/presets` | — | **no — 403** |

<!-- verify: grep -n 'allow_connected_services=True' services/simulation/lambda/simulation_lambda.py -->

The widening is **per-route and explicit**: a flag is passed at the three dispatch sites rather than
adding an unconditional branch inside `_authorize_per_vin`, precisely so it cannot leak to the
`/agent/*` routes. Those routes drive the **FleetWise Edge (FWE) agent** — the onboard telemetry
agent and its container tasks — which is a different capability from starting a cloud simulation,
and they retain their existing admin/operator gates.

**Why the scope is a fleet, not a VIN prefix.** A fleet is the scoping unit every other branch of
`_authorize_per_vin` already uses, so the widening reads as a narrower case of the existing rule
rather than a parallel mechanism. Matching on a `MRDN` VIN prefix was rejected: treating a naming
convention as a proxy for an attribute is the error that produced an earlier miscount of Meridian
vehicles in this spec's own history, and embedding it in a predicate that *decides access* would put
that error somewhere it does real harm.

The `connected-services` group carries **no** `custom:fleetIds` — unlike `fleet-operator`, which is
scoped by that claim. So the allowed fleets come from configuration:
`CS_ALLOWED_FLEET_IDS` (comma-separated), defaulting in code to the four managed demo fleets
`demo-city-public`, `demo-field-service`, `demo-lastmile-delivery` and `demo-rental-carshare`. A
value that is set but empty allows no fleet. Until 2026-10-07 this was a single fleet
(`CS_ALLOWED_FLEET_ID`, default `flt-meridian-range-001`); CMS→ADP stage 1 emptied that fleet on
2026-10-06, so it was replaced
(`issues/2026-10-07-cs-simulate-picker-defaults-to-unstartable-vehicle/`). The CS vehicle list's
readiness check reads the same list; tests pin the two defaults equal and check that both modules read the same environment variable.
<!-- verify: grep -n -A5 '^_DEFAULT_CS_ALLOWED_FLEET_IDS' services/simulation/lambda/simulation_lambda.py services/connectors/subscriptions/simulate_vehicle/handler.py -->

**The fleet is resolved from the enrollment table, not from the vehicle row.**
`resolve_vins_to_fleets` queries `cms-{stage}-storage-fleet-enrollment` via its `vehicleId-index`.
The vehicles table carries its own `fleetId` attribute, so a vehicle row alone *looks* correctly
fleeted while the predicate that gates access reads a different table and sees nothing — yielding
**404 `Unknown VIN(s)`**, before the fleet allowlist is even consulted. This is why provisioning the
demo vehicle takes three writes, not two (see § Demo target).

### 4. IoT Policy: the critical `$aws/rules/*` grant

Devices publishing to product-specific rules **must have explicit `iot:Publish` permission** on the rule-topic prefix. This is the **most likely deployment defect** because the resource scope differs from the standard telemetry publish resource:

**What the policy already granted** (5 publish resources before 2026-09-13) — the three
`*_iot_msk_rule` basic-ingest prefixes plus two plain topic trees:
```
"arn:aws:iot:*:*:topic/$aws/rules/cms_{dev,staging,prod}_iot_msk_rule/*"
"arn:aws:iot:*:*:topic/cms/*"
"arn:aws:iot:*:*:topic/fleet/*"
```
`topic/cms/*` does **not** cover the product path: under basic ingest the publish topic begins
`$aws/rules/`, so it never matches `cms/*`.

**Product-rule telemetry (Path B) — must be explicitly added.** Three resources, one per stage,
matching the `*_iot_msk_rule` pattern already in the document so prod needs no later change:
```
"arn:aws:iot:*:*:topic/$aws/rules/cms_dev_cs_product_meridian_ev_rule/*"
"arn:aws:iot:*:*:topic/$aws/rules/cms_staging_cs_product_meridian_ev_rule/*"
"arn:aws:iot:*:*:topic/$aws/rules/cms_prod_cs_product_meridian_ev_rule/*"
```
Note these are `topic/`, not `topicfilter/` — `topicfilter/` governs `iot:Subscribe`, and this is a
publish grant.

The policy document now has one source: `render_device_policy()` in
`modules/cms_ui/source/handlers/main_api/iot_device_policy.py`, published as
`CMS-Vehicle-IoT-Policy-Scoped`, with the simulator client IDs in `render_sim_policy()` /
`CMS-Vehicle-IoT-Policy-Sim`. The main API (at enrollment and from the vehicle page's "Provision certificate") and the
operator CLI `provision_vehicle_certificate.py` (through `main_api/vehicle_cert_provision.py`)
both use it, so there is no second copy to keep in step. The scoped document grants the
product-rule prefix for the running stage only, keyed on the certificate's own `vehicleId`:
`topic/$aws/rules/cms_<stage>_cs_product_meridian_ev_rule/${iot:Connection.Thing.Attributes[vehicleId]}`.
Before 2026-10-02 the document above was duplicated in both files and in the live
`CMS-Vehicle-IoT-Policy` (since deleted), and a live-only edit was reverted by the next writer.

<!-- verify: grep -c "from iot_device_policy import" modules/cms_ui/source/handlers/main_api/index.py modules/cms_ui/source/handlers/main_api/vehicle_cert_provision.py -->

**Verification**: test a publish to the product-rule prefix before the demo. On 2026-09-13 the
then-live policy (version 6) published to
`$aws/rules/cms_staging_cs_product_meridian_ev_rule/MRDN0000000000013` with `reason_code=Success` on
every message. Before version 6 the same publish was denied at the broker, and the denial is silent
from the portal's point of view: the API returns 200 and the ECS task starts, because publish
failure happens later, inside the simulator. Under the scoped policy, only the certificate whose
thing carries `vehicleId=MRDN0000000000013` can publish under that prefix.

### 5. Simulator freshness guard and SIM_IMAGE_ALLOW_STALE

`SIM_IMAGE_ALLOW_STALE` is an **environment variable**, not a CDK context flag:

```bash
cd deployment
SIM_IMAGE_ALLOW_STALE=1 make deploy-simulation DEPLOYMENT_STAGE=staging
```

**Why it is needed.** `assert_published_image_fresh` runs at synth from
`simulation_stack._resolve_sim_container_image` and fails closed when any build input of the two
images has drifted from the commit the pinned public-ECR image was built at
(`SIM_IMAGE_SOURCE_COMMIT`). Its purpose is to stop a deploy silently running a container built
from older source.

**Since 2026-11-10 a Lambda-only change no longer trips it.** The simulation **Lambda** does not
ship inside either container image — it is a separate asset,
`lambda_.Code.from_asset(_bundle_sim_lambda())`, so Lambda edits reach the deployed function
regardless of image staleness. Until 2026-11-10 the guard watched the whole `services/simulation`
tree, which is why a Lambda-only change tripped it and this flag was the correct escape. It now
watches only what the Dockerfiles copy (`sim_image_source_paths`, including `services/_shared/`),
so you need the flag only when simulator source the images carry has drifted
(`issues/2026-11-10-sim-image-provenance-misses-shared/`).

As of 2026-09-13 the guard was **already** tripping before any of this spec's edits — 21 drifted
paths against the pinned commit — so expect its warning and do not read it as caused by your
change. Tracked as `issues/2026-09-09-sim-container-image-predates-wave3`.

The guard prints its own three remedies. Prefer rebuilding (`SIM_IMAGE_MODE=asset`) or republishing
when you have actually changed **simulator** code, since those are what the container runs. The
`--rule-name` flag itself is consumed by the simulator, and the deployed image does honour an
arbitrary allowlisted value — verified live on 2026-09-13.

<!-- verify: grep -n 'def sim_image_source_paths\|SIM_IMAGE_BUILDS\|ENV_ALLOW_STALE' deployment/stacks/_sim_image_config.py -->

---

## Demo target: MRDN0000000000013

End-to-end verified 2026-09-13; evidence in
`.kiro/specs/2026-09-12-cs-simulator-oem2-manifest-path/group5-live-evidence-2026-09-13.md`.

| | |
|---|---|
| vehicleId | `MRDN0000000000013` |
| VIN | `MRDN0000000000013` |
| Make / model | Meridian Windrose (Standard) |
| Fleet | `flt-meridian-range-001` when verified; `demo-city-public` since 2026-10-06 (CMS→ADP stage 1; read from `cms-staging-storage-fleet-enrollment` 2026-10-07) |
| `dataSource` | `cloud-telemetry` |
| Model manifest | `MERIDIAN-WINDROSE` (decoder `meridian-windrose-v1`) |

### Provisioning takes THREE writes, in order

The third is the one most easily missed, and omitting it makes the whole path fail closed with a
**404**, not a 403 — see § 3.

**1. The vehicle row** (`cms-staging-storage-vehicles`, key `vehicleId`). Set
`dataSource: cloud-telemetry`, `fleetId`, `vin`, and `connectionStatus: disconnected` with **no**
`lastSeenAt` — a seed must never assert a connection that has not happened
(`issues/2026-07-31-fake-connected-status-regression`). Do **not** pre-set `modelManifestName` or
`certificateId`: the backfill script treats a present `modelManifestName` as "already done" and
exits 0, skipping cert minting entirely.

**2. The fleet-enrollment row** — `cms-staging-storage-fleet-enrollment`, whose keys are `PK`/`SK`,
**not** `fleetId`/`vehicleId`. The fleet must be one of `CS_ALLOWED_FLEET_IDS` (default: the four
managed demo fleets); `flt-meridian-range-001`, used when this was verified, is no longer accepted
and the CS start refuses (403) a vehicle enrolled there:

```
PK          FLEET#demo-city-public
SK          VEHICLE#MRDN0000000000013
vehicleId   MRDN0000000000013
fleetId     demo-city-public
enrolledAt  <iso8601>
```

This is the row `resolve_vins_to_fleets` actually reads. Without it, authorization returns
404 `Unknown VIN(s)`.

**3. The certificate**, via the operator CLI. The cert is **mandatory**:
`create_mqtt_connection` returns `None` when no certificate resolves (keyed on **vehicleId**), so a
bare vehicle row yields a vehicle that looks enrolled, reports success and publishes nothing.

```bash
# dry-run first — the script is dry-run by default; --apply writes
python3 deployment/scripts/provision_vehicle_certificate.py \
  --vehicle-id MRDN0000000000013 \
  --vin MRDN0000000000013 \
  --allow-cloud-telemetry
# then re-run with --apply --account-id <ACCOUNT_ID>
```

`--allow-cloud-telemetry` is needed because this demo vehicle is on the cloud path; the vehicle
page's "Provision certificate" button and its route refuse cloud vehicles. The vehicle's
`dataSource` is left as it is. Add `--model-manifest-name MERIDIAN-WINDROSE` only if the vehicle row
has no model manifest (there is no default). Stage comes from `DEPLOYMENT_STAGE` (default
`staging`) or `--stage`.

<!-- verify: grep -oE '"--[a-z-]+"' deployment/scripts/provision_vehicle_certificate.py | sort -u -->

The script this step used until 2026-10-09, `backfill_veh_vo_001_cert.py`, is retired. It
defaulted to the former default manifest, since retired ([upgrading to v0.6.0](upgrading-to-v0.6.0.md) names it), and overwrote `dataSource` to
`vehicle-telemetry`, which then had to be put back by hand (both hit on 2026-09-13).

### Verify provisioning worked

Check the **predicate**, not just the rows — they are different claims:

```bash
FLEET_ENROLLMENT_TABLE_NAME=cms-staging-storage-fleet-enrollment AWS_REGION=us-west-2 \
python3 -c "
import sys; sys.path.insert(0,'services/connectors/oem1')
from _lib.fleet_membership import resolve_vins_to_fleets
print(resolve_vins_to_fleets(['MRDN0000000000013']))"
# expect {'MRDN0000000000013': 'demo-city-public'} (was flt-meridian-range-001 before 2026-10-06);
# the fleet must be in CS_ALLOWED_FLEET_IDS
```

---

## Testing the D5 unmatched-topic control

The negative control for a product topic that matches the convention but has **no manifest** — it
must raise an ERROR log, the `UnmatchedTopicRecordsTotal` metric and the `...-unmatched-topic` alarm,
never silently drop.

Full recipe, tear-down, and the three assertions to make (not one) are in
[`docs/runbooks/oem-telemetry-processor-c1-deploy.md`](runbooks/oem-telemetry-processor-c1-deploy.md)
§ "Testing the D5 unmatched-topic control". Two things worth knowing before you start:

- Build it with a **dedicated** IoT cert and policy. The obvious approach edits the shared
  `CMS-Vehicle-IoT-Policy-Scoped`; it is not necessary and costs a version at the 5-version cap.
- It needs a **processor restart**, because new product topics are not discovered by the running
  job — `issues/2026-09-13-oem-processor-does-not-discover-new-product-topics/`. Run the
  committed-offsets check first; snapshots are disabled, so committed offsets are the only thing
  preventing a full-retention replay.

<!-- verify: test -f docs/runbooks/oem-telemetry-processor-c1-deploy.md && grep -c 'D5 unmatched-topic control' docs/runbooks/oem-telemetry-processor-c1-deploy.md -->

---

## Rollup verification commands

### Screen count (CS portal) — 26 as of 2026-09-13
<!-- verify: grep -cE '^    id: ' modules/connected_services_ui/src/screenRegistry.ts -->

Count entry `id:` lines, not `settleMarker:` — two `settleMarker` occurrences are the docstring and
the interface field, which is why a naive count returns 28. Three different figures (23, 26, 27)
appear across this spec's own history; re-derive rather than trust any of them.

### Portal live backend API clients — 2 (`subscriptionsClient.ts`, `simulationClient.ts`)
<!-- verify: ls modules/connected_services_ui/src/api/*Client.ts -->

### Runtime-config keys
<!-- verify: grep -oE '"[a-zA-Z]+":' deployment/stacks/connected_services_ui_stack.py | sort -u -->

### Meridian vehicle count
The vehicles table has only a `vin-index`, so there is no `make` index to query — count by scanning
and filtering on the `make` attribute:
<!-- verify: aws dynamodb scan --table-name cms-staging-storage-vehicles --filter-expression "make = :m" --expression-attribute-values '{":m":{"S":"Meridian"}}' --select COUNT --region us-west-2 -->

Filtering on the `MRDN` VIN prefix instead **undercounts** — that proxy produced a wrong figure
earlier in this spec's history, because several `make: Meridian` vehicles carry non-`MRDN` VINs.
---

## Payload Shape and Transform Coupling

The simulator publishes the same `generate_telemetry_data()` payload on both paths (269 keys). Offboard compresses it (`gzip` → `base64`) before publishing to IoT Core Basic Ingest; the Flink processor decompresses it before transformation. This section documents the three-name distinction that selects the transform manifest and guards the coupling between payload and manifest.

### The Three Names That Route Telemetry

When the processor receives a message, three pieces of metadata determine which transform to apply. The distinction matters because **manifest selection** (which transform to load) is not the same as **manifest reading** (which field gets tagged):

| Name | Lives in | Role |
|---|---|---|
| **Kafka topic** | Topic subscription | **Selects the manifest.** The topic name `cs-product-meridian-ev` is parsed by `deriveSourceKeyFromTopic()` (OEMTelemetryProcessor.java:1340), which strips the `cs-product-` prefix and yields `meridian-ev`. This key is then used to construct the S3 path `manifests/meridian-ev-transform.json` (:752). |
| **Payload `oem_source`** | JSON payload field | **Fallback only.** Used when topic derivation returns null — for example, the OEM1 path uses topic `cms-telemetry-oem` which yields null, so the processor falls back to reading `payload.oem_source` field (set to `"oem1"`). For the Meridian cloud path, the topic derivation succeeds so the `oem_source` field is ignored. |
| **Manifest `source_name`** | Manifest JSON | **Read after selection, not used for selection.** The `source_name` field (e.g., `"cs-meridian"`) is loaded from the already-selected manifest and becomes the `oem` tag on output records. It does not select anything — the topic and payload field control selection via `resolveSourceKey()`. |

**The `resolveSourceKey()` logic** (OEMTelemetryProcessor.java:1370-1373):
```
derived = deriveSourceKeyFromTopic(topic)
sourceKey = derived != null ? derived : payloadOemSource
```

Topic wins; payload `oem_source` is only a fallback for paths where topic derivation cannot work.

<!-- verify: grep -A 3 'resolveSourceKey.*payloadOem' modules/flink/src/main/java/com/cms/telemetry/OEMTelemetryProcessor.java | head -5 -->

### Four Guards Pin the Couplings

This spec (2026-09-20) adds 3 CI lint steps and 1 make target to catch divergence between the simulator, the manifest, and the routing logic. Each guard detects a different coupling failure mode:

| Guard | What it checks | Failure mode if missed | Runs where |
|---|---|---|---|
| **D1 — Field parity** | Every manifest `signal_mappings[].source_path` exists in the simulator's emitted key set. | A renamed or deleted simulator field silently becomes `0.0` because 12 of 46 mappings carry `default_value` and `validation.required_fields` is empty. Renaming `tire_pressure_fl` silently fills the maintenance table with zeros. | CI lint (`scripts/check_transform_manifest_parity.py` + `pytest`) |
| **D3 — Topic ↔ filename coupling** | Every `cs-product-*` topic provisioned in MSK or allowlisted in the simulator has a matching git-tracked `manifests/<id>-transform.json`. | A new product topic added to provisioning but no manifest file → runtime `UnmatchedTopicException` on every record, audible only at runtime. | CI lint (`scripts/check_transform_manifest_parity.py --only coupling` + `pytest`) |
| **D4 — Git ↔ S3 drift** | The manifest files in git match the deployed S3 copies byte-for-byte (sha256 digest). | Reviewer sees a manifest, approves it, but Flink loads a different version from S3. Silent divergence. | Opt-in: `make verify-manifests` (requires AWS credentials; not wired to CI per spec constraint) |
| **D5 — End-to-end fixture** | A Java test asserts all 7 properties of the transformed output (normalizeIngress, topic resolution, field presence, vehicle ID, timestamp, `source_name` value, range checks). The fixture is regenerated whenever the simulator's emitted key set changes. | The transform silently accepts a simulator-payload shape it was never meant to handle, discovered only if offboard simulation reaches production. | Local only: `cd modules/flink && mvn test -Dtest=OEMTelemetryProcessorMeridianFixtureTest`. Not wired to GitHub Actions — Maven+JDK setup is expensive relative to the coverage delta over the Python guards D1/D2/D3, which cover the same manifest surface statically and DO run in CI. |

<!-- verify: grep -c 'check_transform_manifest_parity\|verify-manifests' .github/workflows/lint.yml deployment/Makefile && test -f modules/flink/src/test/java/com/cms/telemetry/OEMTelemetryProcessorMeridianFixtureTest.java && echo "Java D5 test file present (local-only, per D5 row above)" -->

**All four guards pass on arrival.** Per the spec's Risks section, a guard that has only ever been green has not been shown to guard anything. Every guard was mutation-verified — defects were intentionally introduced (renamed fields, deleted manifests, corrupted files) and each guard observed failing with a clear error message, then restored. Mutation results are recorded in the spec's `decisions.md`.

### Why `source_name: "cs-meridian"` Must Not Be Changed

In `meridian-ev-transform.json`, the field reads `"source_name": "cs-meridian"`. This is deliberate (user decision, 2026-09-20) and should **never** be "tidied" to match the filename:

- **It does not select the manifest.** Manifest selection is via topic derivation (`cs-product-` → `meridian-ev` → `meridian-ev-transform.json`). The `source_name` field is only read **after** this selection succeeds, so its value has no effect on which manifest is loaded.
- **It is an override.** The code at OEMTelemetryProcessor.java:761 calls `.asText(oemSource)`, which means an absent `source_name` would default to `meridian-ev`. The explicit `cs-meridian` value is therefore overriding that default — not a coincidence or leftover.
- **It is pinned by a test.** Test T3.3 (mutation M11) in the Java fixture test asserts that changing `source_name` from `"cs-meridian"` to `"meridian-ev"` causes the output's `oem` field assertion to fail. That test must pass for any manifest edit to clear CI.

If a future consumer of the `oem` output field requires the tag to change, update `source_name`, regenerate the fixture via `python3 scripts/gen_meridian_telemetry_fixture.py`, and update the test's M11 expected value — all three steps are required.

### Verifying Payload-Manifest Coupling

Before testing an offboard simulation on MRDN0000000000013, verify that the simulator can reach the deployed manifest:

```bash
# Check that S3 has the manifest
aws s3 ls s3://cms-staging-transform-manifests-us-west-2-*/manifests/ --region us-west-2
# expect: meridian-ev-transform.json and oem1-transform.json

# Verify the manifest's structure
aws s3 cp s3://cms-staging-transform-manifests-us-west-2-*/manifests/meridian-ev-transform.json - | jq '.signal_mappings | length'
# expect: 46

# Cross-check git vs S3
sha256sum services/data_processing/manifests/meridian-ev-transform.json
aws s3 cp s3://cms-staging-transform-manifests-us-west-2-*/manifests/meridian-ev-transform.json - | sha256sum
# expect: identical digests

# Verify via the make target (if AWS credentials available)
cd deployment && make verify-manifests DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2
# expect: exit 0, both manifests in sync
```

---

## See also

- [`services/connectors/subscriptions/README.md`](../services/connectors/subscriptions/README.md) — subscription plane API and data model
- [`docs/connected-services-consumer.md`](./connected-services-consumer.md) — CMS as a Connected Services subscriber
- [`deployment/scripts/provision_vehicle_certificate.py`](../deployment/scripts/provision_vehicle_certificate.py) — device certificate provisioning (operator CLI)
- [`services/data_processing/manifests/README.md`](../services/data_processing/manifests/README.md) — manifest structure and deployment
- Spec: `.kiro/specs/2026-09-20-transform-manifest-contract-guards/` — full design, guards, and mutation verification
- Spec: `.kiro/specs/2026-09-12-cs-simulator-oem2-manifest-path/` — foundational design and test coverage

