# Vehicle models and decoder manifests

Every onboard car in CMS names a vehicle model, and every vehicle model names one FWE decoder manifest. The model
decides which signals the car's FWE agent can decode, which ECUs the simulator reports, and which manifest the car is
sent. There is no default model and no fallback manifest.

## The models

A fresh deployment seeds seven Meridian models. <!-- verify: python3 -c "import yaml;print(len(yaml.safe_load(open('deployment/config/fwe_model_manifests.yaml'))['models']))" -->

| Model (`modelManifestName`) | Type | Powertrain | Decoder manifest (`decoderManifestRef`) | DID profile | ECUs |
|---|---|---|---|---|---|
| `MERIDIAN-WINDROSE` | SUV | EV | `meridian-windrose-v1` | `meridian-ev-v1` | 8 |
| `MERIDIAN-TRAILWIND` | SUV | EV | `meridian-trailwind-v1` | `meridian-ev-v1` | 8 |
| `MERIDIAN-CRESTWIND` | Sedan | EV | `meridian-crestwind-v1` | `meridian-ev-v1` | 8 |
| `MERIDIAN-ZEPHYR` | Van | EV | `meridian-zephyr-v1` | `meridian-ev-v1` | 8 |
| `MERIDIAN-AZIMUTH` | Pickup | EV | `meridian-azimuth-v1` | `meridian-hybrid-v1` | 9 |
| `MERIDIAN-MISTRAL` | Sedan | ICE_GASOLINE | `meridian-mistral-v1` | `meridian-ice-gasoline-v1` | 8 |
| `MERIDIAN-SIROCCO` | Pickup | ICE_DIESEL | `meridian-sirocco-v1` | `meridian-ice-diesel-v1` | 8 |

EV models carry TCU, BMS, VCU, BCM, ADAS, IVI, GW and CCU. ICE models swap CCU for ECM. Azimuth is all-electric but
still carries the older hybrid ECU set and DID profile (all nine). <!-- verify: grep -nE "'(modelManifestName|vehicleType|powertrain|decoderManifestRef|didProfileRef|ecus)'" deployment/scripts/seed_model_manifests.py -->

Two files define the models, and they must agree:

- `deployment/config/fwe_model_manifests.yaml`: each model's `powertrain`, `decoderManifestRef`, and optional
  `keepSignals`/`dropSignals`. The top-level `alwaysKeep` ranges go into every manifest (fault and status signals
  300-324, DTC signals 901-909, edge-interface signals 1300-1350, body commands 1500-1531).
- `deployment/scripts/seed_model_manifests.py`: the model rows written to `cms-<stage>-model-manifest` (display name,
  ECUs with baseline software versions, `didProfileRef`). DID profiles are defined in
  `deployment/scripts/powertrain_profiles.py`.

The former default model `CMS-FLEET-MODEL` and its `cms-fleet-v3` manifest are retired. A deployment upgrading from
v0.5.x moves its cars off them with [Upgrading to v0.6.0](upgrading-to-v0.6.0.md).

## What goes in a model's manifest

A model's signals are its powertrain profile's signal groups (`powertrain_profiles.get_profile(<powertrain>)`), plus
`alwaysKeep`, plus its `keepSignals`, minus its `dropSignals` (`deployment/scripts/fwe_model_manifest_content.py`).
EV profiles leave out the `powertrain` and `emissions` groups; ICE profiles leave out `ev_charging` and
`ev_specific`. That is why each EV model keeps signal 282 (drive mode) and each ICE model keeps signal 45 (12 V
battery voltage).

The rows come from the checked-in DBC (`services/simulation/can/cms-fleet.dbc` through `_SIGNAL_FQN` in
`deployment/scripts/seed_decoder_and_campaign.py`), the fault and status signal seeder
(`seed_diag_fault_signals.py`) and the edge-interface seeder (`seed_edge_interface_signals.py`). Every model draws
from the one DBC.

Each model's rows live in its own `DECODER#<ref>#1` partition of `cms-<stage>-decoder-manifest`. A build has a
content-derived sync ID, `<ref>@<12 hex>`, and is stored in the Flink jar bucket at `fwe-manifests/<ref>/<12 hex>.bin`.
The partition's `CURRENT_BUILD` item names the published build (`deployment/scripts/generate_decoder_manifest.py`).

## How a car gets its model

The model is the `modelManifestName` attribute on the car's vehicle row. It is set when the car is created:

- **CMS UI and API:** the Create vehicle form, or `POST /api/v1/vehicles` with `modelManifestName`. The API refuses
  a missing name (`modelManifestName is required`), an unknown name, and a model with no ACTIVE version
  (`modules/cms_ui/source/handlers/main_api/index.py`). `GET /api/v1/model-manifests` lists the models; the
  data-processing API serves that route (`services/data_processing/lambda/data_processing_api.py`).
- **Certificate provisioning** refuses a car whose model has no ACTIVE version (409 `model_manifest_not_active`), and
  an onboard car whose model has no `decoderManifestRef` (409 `model_manifest_not_onboard`). When the car has no
  model yet and the request names one, the same refusals are 400 (`unknown_model_manifest`,
  `model_manifest_not_onboard`) (`modules/cms_ui/source/handlers/main_api/vehicle_cert_provision.py`).
- **Demo seeds** that write vehicle rows directly check the model first with `require_active_model`
  (`deployment/scripts/_lib/model_check.py`).
- **Partner (OEM1) cars** delivered through the cloud connector have no model. They never get a decoder manifest or
  campaign sync.

At each check-in, the campaign-sync Flink app resolves the car: vehicle row → the model's highest ACTIVE version →
its `decoderManifestRef` → the `CURRENT_BUILD` pointer → the S3 object
(`modules/flink/src/main/java/com/cms/telemetry/PerCarManifestResolver.java`). The vehicle and model lookups are
cached for 10 minutes, the pointer for 30 seconds.

If any step fails, the car is skipped: it gets nothing new and keeps the manifest it holds. The processor logs
`DecoderManifestFetchFailed vehicle=<vin> reason=<reason>`, with one of these reasons: `no model`,
`unknown model <name>`, `model has no decoderManifestRef`, `<ref> not published`, `pointer has no s3Key`, or
`object missing: <key>`. The alarm `cms-<stage>-flink-campaign-sync-decoder-manifest-fetch-failed` notifies the
`cms-<stage>-flink-alarms` topic (subscribe an address with `FLINK_ALARM_EMAIL`). The commands service refuses
actuator commands to such a car with 409 `MANIFEST_UNRESOLVED`.

## Model status

A model row is `DRAFT`, `ACTIVE` or `RETIRED`. Only ACTIVE models can have cars. Seeds create rows as DRAFT and
activate them only after their manifest is published, and a seed never lowers a status. The model API
(`/model-manifests` on the data-processing API; writes are platform-admin only) enforces the same rules
(`services/data_processing/lambda/data_processing_api.py`):

- Create needs `powertrain` (`EV`, `HYBRID`, `ICE_GASOLINE` or `ICE_DIESEL`) and a `decoderManifestRef` of up to 128
  characters with no `@`. Status defaults to DRAFT.
- DRAFT → ACTIVE needs the manifest's published pointer. A later version must keep the same `decoderManifestRef`
  (409 `MODEL_REF_CHANGE`).
- An ACTIVE model can't change its `decoderManifestRef`, leave ACTIVE, or be deleted through the API
  (409 `MODEL_ACTIVE`). Move its cars with `retire_model.py` instead (below).

## Add a model

1. Add any signals the new model's bus carries that the catalog lacks (see [Grow a model's signals](#grow-a-models-signals)).
2. Add the model to `deployment/config/fwe_model_manifests.yaml` (`powertrain`, `decoderManifestRef`, optional
   `keepSignals`/`dropSignals`) and to `MODEL_MANIFESTS` in `deployment/scripts/seed_model_manifests.py` (ECUs,
   `didProfileRef`). Instead of the seed, you can `POST /model-manifests` a DRAFT row with `powertrain`,
   `decoderManifestRef` and `didProfileRef`. The yaml entry is needed either way: `seed-decoder-rows` and
   `publish-model-manifests` take their model list from it. A model without `didProfileRef` fails the simulator's
   `read_data` with `MISSING_DID_PROFILE`.
3. From `deployment/`, with `DEPLOYMENT_STAGE`, `AWS_REGION` and `AWS_PROFILE` set:

   ```bash
   make seed-vehicle-models        # new rows as DRAFT; existing rows keep their status
   make seed-decoder-rows          # every model's SIGNAL_DECODER# rows
   make publish-model-manifests    # build and publish every model's manifest
   make activate-vehicle-models    # DRAFT -> ACTIVE for the seeded models once published
   ```

   A DRAFT model has no cars, so its first publish moves no car and the publish guard passes. If an existing model's
   manifest would also move, the guard stops the target; see "FWE decoder manifests are per model and versioned" in
   [deployment-reference.md](deployment-reference.md).

   If you created the model with `POST /model-manifests` and did not add it to `MODEL_MANIFESTS`, skip `make seed-vehicle-models`, and note that
   `make activate-vehicle-models` doesn't activate it: `seed_model_manifests.py --activate` only promotes rows in
   its own `MODEL_MANIFESTS`. After `make publish-model-manifests`, activate the model with
   `PUT /model-manifests` and a body of `{"modelManifestName": "<MODEL>", "status": "ACTIVE"}` (platform-admin
   only). The API refuses the change until the model's manifest has a published pointer.
4. Create cars that name the new model.

A model on a different bus needs its own DBC. The seeders don't support that yet.

## Grow a model's signals

1. Add the signal to the DBC (message and cycle time), to `_SIGNAL_FQN` in `seed_decoder_and_campaign.py`, and to the
   signal catalog with a `signal_group`.
2. From `deployment/`, with `DEPLOYMENT_STAGE`, `AWS_REGION` and `AWS_PROFILE` set, run `make seed-signal-catalog`
   and `make seed-decoder-rows`.
3. Publish. A new signal changes the build of every ACTIVE model that gains it, so those models' published pointers
   move, and the publish guard in `make publish-model-manifests` stops the target
   (`BLOCKED: publishing would move N pointer(s)`, exit 1). Publish on purpose with the guard bypassed; the per-car
   move guard in `generate_decoder_manifest.py --publish-pointer` still checks every car:

   ```bash
   SKIP_PUBLISH_GUARD=1 make publish-model-manifests
   ```

4. Check each moved model against the sync ID the publish printed (`CURRENT_BUILD → <syncId>`). The check is
   read-only and exits 0 on a match:

   ```bash
   .venv/bin/python scripts/generate_decoder_manifest.py --stage <stage> --region <region> \
     --manifest <ref> --check-sync-id <syncId>
   ```

   Cars of that model take the new build at their next check-in.

Every model whose powertrain profile includes the signal's group, or that lists the signal in `keepSignals`, gains it.
`seed_meridian_decoder_manifests.py` refuses a signal that no model would keep (its group is in no profile and no
model's `keepSignals`) and a row with no catalog ID. The simulator sends the signal once the DBC has it.

## Retire a model

`deployment/scripts/retire_model.py` moves a model's cars to other models and retires it. Every phase is a dry run
unless you add `--apply`, writes a before-image first, and can be undone with `--undo <before-image> --apply`. Pass
`--stage` and `--region` every time: without them the script uses `DEPLOYMENT_STAGE` and `AWS_DEFAULT_REGION`, and
falls back to `staging` and `us-west-2`. Run it from `deployment/` with the venv.

```bash
cd deployment

# Read-only report of everything still naming the model; exit 0 when nothing does
.venv/bin/python scripts/retire_model.py --stage <stage> --region <region> \
  --model <MODEL> --check --out-dir <dir>

# Move the cars: <map.json> maps each VIN to {"modelManifestName": ...}
.venv/bin/python scripts/retire_model.py --stage <stage> --region <region> \
  --model <MODEL> --phase P1 --map <map.json> --out-dir <dir> --apply
```

The phases are P1 cars, P2 campaign rows, P3 event catalog rows, P4 model status → RETIRED, P5 decoder-manifest
records → RETIRED, and P6 the pointer delete. Run them in order. [Upgrading to v0.6.0](upgrading-to-v0.6.0.md) is the
worked example: it retires `CMS-FLEET-MODEL`.
