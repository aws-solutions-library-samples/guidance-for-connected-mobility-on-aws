# Connected Services Portal: data model surfaces

The Connected Services (CS) portal is the carmaker's view of the vehicle data model: the signal catalog, vehicle
models, ECUs, decoder manifests, data-collection campaigns and trip simulation. CS stores none of this itself. Every
screen reads CMS's deployed `cms-{stage}-data-processing-api`, and any write goes back through that API and its
access checks.

This page describes what each screen shows, where its data comes from, and the rules that keep CMS, CS and DMS on
the same model. Measured numbers and edge cases are in [Reference](#reference) at the end.

## CS reads CMS; it doesn't copy it

An early plan built CS its own tables, handlers and seeded JSON catalogs. It was dropped: the CMS backend already
existed, was live and was behind Cognito, and a second copy of signals, models and manifests would drift. So CS
has no data-model Lambda handlers, tables, seeded catalogs or reshaping layer. If another carmaker source is added
later, it should use the same API and return the same shapes.

## One data model for CMS, CS and DMS

The three portals share one vehicle data model and must not reshape it in transit.

| What | Where it lives | Read by | Written by |
|---|---|---|---|
| Vehicle models | data-processing API `/model-manifests` | CMS, CS, DMS | Admins, through CMS |
| Signal catalog | data-processing API `/signals` | CMS, CS, DMS | Admins, through CMS |
| Decoder manifests | data-processing API `/decoder-manifests` | CMS, CS, DMS | Admins, through CMS |
| Which model a car is | `modelManifestName` on the `cms-{stage}-storage-vehicles` item | CMS, CS, DMS | Producers and admins, through CMS |

CS uses the API's response bodies as they are. A CS-only version (for example, flattening the nested ECU list)
would fork the model, and it would quietly disagree with DMS when DMS built the same screen.

The API host in this page is written `https://<data-processing-api-id>.execute-api.<region>.amazonaws.com/prod`.

## Data model surfaces in the CS portal

### 1. Signal catalog

`GET /signals`. The Signal Catalog screen lists signals by ID and by functional group (`signal_group`).

- Main fields: `signal_id`, `signal_name`, `signal_group`, `data_type`, `unit`, `min_value`, `max_value`. Some
  fields, such as `can_id` and `cycle_ms`, are on only some signals. The screen shows a missing value differently
  from zero.
- Some signal IDs have more than one record: one canonical record plus aliases that carry `alias_of_signal_id`.
  Use the record without `alias_of_signal_id`.
- `signal_id` arrives as a JSON number. Convert both sides before you join on it.
- Signals don't name an ECU. ECUs come from the vehicle model (§ 3), not from the catalog.

### 2. Vehicle models

`GET /model-manifests`. The Vehicle Models screen lists models by model line and production phase.

- Main fields: `modelManifestName` (for example `MERIDIAN-TRAILWIND`), `displayName`, `modelLine`, `platform`,
  `productionPhase`, `status`, `decoderManifestRef`, `ecus[]`.
- `decoderManifestRef` names the model's decoder manifest (§ 4). Each active Meridian model has its own.
- Don't use the stored `vehicleCount`; it isn't kept up to date. Count cars in the vehicles table instead.
- There is no default or fallback model: every car names one of these models. The former default model and its
  manifests were retired in v0.6.0; see [Upgrading to v0.6.0](upgrading-to-v0.6.0.md).

### 3. ECUs

The ECUs screen shows each model's `ecus[]` list.

- Main fields: `ecu` (for example TCU, BMS, VCU, BCM), `displayName`, `signalCount`, `baselineVersion`.
- `signalCount` is a stored number. Nothing else in the API lets you work it out.
- Don't try to join signals to ECUs. No signal names an ECU, and no ECU lists its signals.

### 4. Decoder manifests

`GET /decoder-manifests`. The Decoder Manifests screen is linked from Vehicle Models through `decoderManifestRef`.

Main fields: `decoderManifestName`, `decoderManifestVersion`, `modelName`, `status`.

### 5. Data-collection campaigns

`GET /campaigns`, `POST /campaigns/assign`, `DELETE /campaigns/assign`, `PUT /campaigns`. The Data-Collection
Campaigns screen lets the carmaker see its FleetWise data-collection campaigns and assign them to cars.

These are not OTA software campaigns. The OTA screens (`SoftwareCampaignsView`, `RolloutMonitorView`) are separate.

**How campaigns are stored.** The `cms-{stage}-campaigns` table keeps campaign definitions and assignments in the
same row shape. `targetArn` tells them apart:

| `targetArn` | What the row is | Usual `status` |
|---|---|---|
| `template` | A campaign definition | `ACTIVE` |
| `vehicle:<VIN>` | The campaign assigned to one car | `RUNNING` or `SUSPENDED` |
| `fleet:<id>` or `all` | A fleet-wide or global assignment | `RUNNING` or `SUSPENDED` |

What follows from that:

- The table has many rows per campaign, and the count grows with every assignment.
- Group rows by `campaignName`, not `campaignId`. An assignment's `campaignId` is `{campaignName}-{vin}`.
- Some campaigns have assignments but no definition row. The screen still shows them.
- `RUNNING` means "assigned", not "sending data". Nothing checks an assignment against actual telemetry.
- To pause or resume an assignment, change its `status` with `PUT /campaigns`. `DELETE /campaigns/assign`
  deletes the row.

**Signals in a campaign.** `signalsToCollect` is a list of numeric signal IDs, not names. Resolve them with
`GET /signals` on `signal_id`, and count distinct IDs: the same ID can appear more than once.

**ECUs in a campaign.** For a UDS fault-code campaign (`signalsToFetch`), each entry names the ECU it polls, so the
screen can say "ECUs polled". For a telemetry campaign, no data says which ECU sends which signal. The most the
screen can show is the ECU list of the car's model, as context. Don't guess ECUs from `signal_group`: the groups
are functional areas such as `doors` or `tpms`, not control units.

**Who owns a campaign.** Each row has an `owner`:

| `owner` | Meaning | Shown in CS? |
|---|---|---|
| `oem` | Written by a CS or platform-admin caller | Yes |
| `fleet:<fleetId>` | Written by that fleet's operator | No |
| `platform` | Baseline campaign the simulation Lambda creates itself | No |

CS filters on `owner` itself, and the filter is a product choice, not an access control. It applies to whole
campaigns, not rows: a campaign with a definition shows if the definition is `oem`; one without a definition shows
if any of its assignments is `oem`.

**Assigning a campaign.** Send `POST /campaigns/assign` with `{"campaignName": "...", "vehicles": ["<VIN>", ...]}`.
The field is `vehicles`, and it takes VINs. The response separates `assigned` (new rows), `alreadyAssigned` (the
car already had it, which is success) and `rejected` (the VIN didn't match exactly one car). A repeat assignment
returns an empty `assigned`, so don't treat that as failure. Details are in
[Reference § Campaign assignment](#campaign-assignment).

**Access.** Writes need the `platform-admin`, `fleet-operator` or `connected-services` Cognito group. A
`connected-services` caller must use a CS portal token.

### 6. Simulation

A CS operator picks a car on the Simulate screen and starts a trip, optionally choosing the city, route length and
safety or maintenance events.

**How the car sends data.** CS never lets the caller choose. The server reads the car's `dataSource`:

- `vehicle-telemetry`: the car connects through the FleetWise Edge agent, which sends data over MQTT to Flink.
- `cloud-telemetry`: the car's data takes the MQTT Direct path: a product rule sends it to MSK `cs-product-*`, and
  then to `OEMTelemetryProcessor`. This path needs no collection campaign.

**Three ways in, one backend.** The simulation Lambda and its ECS tasks serve all three:

| Who | Start route | Notes |
|---|---|---|
| CMS console (`TripSimulatorModal`) | `POST /api/simulation/start` | Full fleet-simulation request |
| CS portal (`SimulateVehicleView`) | `POST /simulate/start` (subscriptions API) | One car, one trip, optional parameters; needs the `connected-services` group |
| Operators debugging by hand | `POST /api/simulation/start` | Full fleet-simulation request |

**The Simulate screen.**

- **Car picker.** Lists the cars that can be simulated now, plus onboard cars whose only problem is a missing
  telemetry campaign. Ready cars come first, and the first one is selected. A car that needs a campaign shows
  "needs a telemetry campaign" and an **Assign a baseline campaign** button; Start stays off until the assignment
  works. Cars with no certificate or outside the allowed fleets aren't listed. A count line says how many cars are
  listed and why.
- **Campaign coverage.** Under the picker, a line names the campaigns that will collect from the selected car.
  **View signals collected** opens the signal breakdown per campaign.
- **City.** One of seven: Atlanta, Chicago, Miami, Munich, NYC, SF, Seattle (default).
- **Route length.** Defaults to 20.
- **Safety and maintenance events.** Chosen from the event catalog (`GET /api/v1/event-catalog`). If the catalog
  can't be loaded, the lists are turned off with the reason.

**The request.** The screen sends:

```json
{
  "vehicle_id": "MRDN0000001000021",
  "city": "atlanta",
  "trips": 1,
  "route_length": 20,
  "safety_scenarios": ["safety.harsh_braking"],
  "maintenance_scenarios": ["maintenance.low_oil_pressure"]
}
```

Only `vehicle_id` is required. A request with only `vehicle_id` gets the defaults: Seattle, 3 trips, route length
20, no events. The screen always sends `trips: 1`, and leaves out an empty event list. Event lists hold event-catalog
`event_id` values; see [`services/simulation/README.md` § Trip-intent parameter propagation](../services/simulation/README.md#trip-intent-parameter-propagation).

**Safety rules.** The CS wrapper (`services/connectors/subscriptions/simulate_vehicle/handler.py`) checks the
caller's group first. It works out the transport (`mode`) and the routing rule (`rule_name`) from the car's
`dataSource` and never reads them from the request. It never writes the car's `producer`, `sold_to` or `oem_source`.
It passes the caller's token on, so the simulation Lambda runs its own access check too.

**How trip parameters reach the simulator.** The simulation Lambda writes a `tripIntent` map onto the car's item in
`cms-{stage}-storage-vehicles`, and the waiting simulator container reads it. `scripts/check_trip_intent_contract.py`
checks that the keys written match the keys read; it runs in the `trip-intent-contract` job in
`.github/workflows/lint.yml`.

More detail: [Reference § Simulation details](#simulation-details) and
[`docs/cs-portal-simulator-path-b.md`](cs-portal-simulator-path-b.md).

## Who may subscribe to a vehicle

A caller may see and subscribe to a car only if the car's `sold_to` matches one of the customer IDs in the caller's
`custom:customerIds` Cognito claim. `sold_to` is a DMS customer ID (a person, not a company). DMS owns it, and it
never changes in CMS.

- The availability table has a `SoldToIndex` index (`sold_to`, then `vin`). `_fetch_availability_vins()` in
  `services/connectors/subscriptions/vehicles_available/handler.py` queries it once per customer ID and combines
  the results.
- A car with no `sold_to` isn't in the index, so no scoped query finds it.

Nothing a consumer can write is on this path:

| Question | Field | Set by | Writable in CMS or CS? |
|---|---|---|---|
| Who may subscribe | `sold_to` on the car | DMS (the sale) | No. Nothing in this repo writes it |
| Which customers the caller is | `custom:customerIds` claim | Provisioning | No. It comes from the token |
| Can it be subscribed yet | Availability table | Producer | No. Producer only |
| Am I taking it | Subscription `vehicle_scope` | Consumer | Own scope only |

`fleetId` is deliberately not used. An operator can change a car's fleet in CMS, so reading it would let an operator
grant itself another customer's cars.

## Vehicle attributes: producer and sold_to

- **`producer`**: `meridian`, `oem1` or `cms-native`. Who built the car, not how its data arrives. Set when the car is
  created and never writable by a consumer. CS shows only `producer == meridian`.
- **`sold_to`**: the DMS customer ID, for example `CUST-0040014E`. Set at creation by
  `deployment/scripts/seed_vehicle_sold_to.py`, which stands in for a DMS sync.

`dataSource` (`vehicle-telemetry` or `cloud-telemetry`) is how the data arrives, which CMS decides. CS filters on
`producer`, never on `dataSource`.

## Wiring the API endpoint

CS finds the data-processing API through `CONNECTED_SERVICES_UI_DATA_PROCESSING_API_ENDPOINT`, passed along in this
order:

1. `deployment/config/staging.env` sets the value.
2. `deployment/Makefile` passes it to CDK as `connectedServicesUiDataProcessingApiEndpoint`.
3. `deployment/stacks/connected_services_ui_stack.py` writes it into runtime config as `dataProcessingApiEndpoint`.
4. `modules/connected_services_ui/src/api/dataModelClient.ts` reads it.

`cd deployment && python3 -m pytest stacks/tests/test_cdk_context_key_threading.py -v` checks that CDK context keys
are passed through like this.

## Related documentation

- [`docs/connected-services-consumer.md`](connected-services-consumer.md): how CMS consumes the telemetry CS produces.
- [`docs/cs-data-product-onboarding.md`](cs-data-product-onboarding.md): onboarding a new telemetry product to CS.
- [`docs/cs-portal-simulator-path-b.md`](cs-portal-simulator-path-b.md): the CS simulation path end to end.

## Reference

### Signal catalog details

Measured on staging 2026-12-15 (read-only):

- The `cms-{stage}-signal-catalog` table holds 611 records. `GET /signals` returns the 594 with `status: active`
  (it queries the `status-index` index); the other 17 have no `status` and can't be reached through the API.
- The 594 records cover 519 distinct signal IDs in 28 `signal_group` values. 75 are alias records. Every ID has
  exactly one record without `alias_of_signal_id`. Keying a map by `signal_id` and keeping the last record can pick
  an alias, because aliases can come later in the API's order.
- 65 records have `can_id`; 204 have `cycle_ms`.
- No catalog record has an ECU field.

### Vehicle model details

Measured on staging 2026-12-15: 7 active model manifests, each pointing at its own active decoder manifest (7 in
all); <!-- verify: python3 -c "import yaml;m=yaml.safe_load(open('deployment/config/fwe_model_manifests.yaml'))['models'];print(len(m),len({v['decoderManifestRef'] for v in m.values()}))" -->
 the former default model is the one retired model row. All 65 ECU entries across the model rows carry `signalCount`
and `baselineVersion`. `ECM` appears only on `MERIDIAN-AZIMUTH`, `MERIDIAN-MISTRAL` and `MERIDIAN-SIROCCO`, so a
union of ECUs across models is not any one car's list. Stored `vehicleCount` was 0 on every active model.

### Campaign details

- A UDS fault-code campaign's `signalsToFetch` entries look like `{signalId, functionName: "DTC_QUERY",
  executionFrequencyMs, maxExecutionCount, params}`. `params[0]` is the ECU number (starting at 1), and `signalId`
  resolves to `ECU1_DTC_INFO` … `ECU9_DTC_INFO`.
- A template's stored status is `ACTIVE` and an assignment's is `RUNNING` or `SUSPENDED`, so one column holds two
  sets of values. The CS screens have no raw status column for that reason.
- The simulation Lambda writes `owner: platform` rows itself (`_ensure_telemetry_campaign`, and the UDS equivalent).
- `GET /campaigns` returns every row to `platform-admin` and `fleet-viewer` callers, and to `connected-services`
  callers signed in with a CS portal token. A `fleet-operator` sees definitions (except templates another fleet
  owns), `all` assignments, and assignments that target its own fleets or cars.

#### Campaign assignment

- The server writes `campaignId = "{campaignName}-{vin}"` and `targetArn = "vehicle:{vin}"`, and the simulation
  Lambda looks the row up by VIN. Each entry in `vehicles` is checked against the vehicles table's `vin-index`;
  anything that doesn't match exactly one car is rejected and nothing is written for it. Vehicle IDs and VINs are
  now equal, but read `vin` from the car record rather than deriving it.
- The write only succeeds if the row doesn't exist yet (`attribute_not_exists(campaignId)`). That is why a repeat
  assignment lands in `alreadyAssigned`. A server older than this change doesn't return `alreadyAssigned` or
  `rejected`; treat a missing list as empty.
- The response also has `skipped` (for example `MANIFEST_UNRESOLVED`, when the car's model doesn't resolve to a
  decoder manifest), `coverageByModel` and `carManifests`.
- A fleet-operator can assign only to VINs in its own fleet; one out-of-fleet VIN refuses the whole request.
  Fleet-wide assignment uses `POST /api/v1/fleet-campaigns/assign` instead.
- The CS check `canAssignCampaignToVehicle` (in `DataCollectionCampaignsView.tsx`) needs the car to have a
  `modelManifestName`. It allows a campaign pinned with `restrictToDecoderManifest` or with no `decoderManifestId`,
  and blocks one that still carries an old `decoderManifestId`, which the API would refuse.

### Simulation details

- **Picker.** The allowed fleets come from `CS_ALLOWED_FLEET_IDS`. The default is the four demo fleets
  `demo-city-public`, `demo-field-service`, `demo-lastmile-delivery` and `demo-rental-carshare`. A value that is set
  but empty allows no fleet. The simulation Lambda enforces the same list when a trip starts. The picker filter is
  `vehiclePickerState` in `SimulateVehicleView.tsx`; the API still returns every car with its readiness, and the
  start route refuses a car that isn't ready.
- **Campaign coverage.** The server works this out in `_annotate_vehicle_readiness` and returns
  `telemetry_campaigns`, `telemetry_signal_total` and `telemetry_campaign_applicable` (the vehicle list has no
  `fleetId`, so the browser can't check `fleet:<id>` coverage itself). Every matching campaign is listed, because a
  FleetWise car runs all of them at once, ordered most specific scope first, then largest. `telemetry_signal_total`
  is the number of distinct signal IDs across them, not a sum of `signalCount`. The line has four states: a list of
  campaigns; an empty list (nothing will collect); no field (the check failed, so no claim is made, shown as
  "Campaign coverage unknown"); and `telemetry_campaign_applicable: false` ("not required", for `cloud-telemetry`
  cars). A campaign assigned to a `cloud-telemetry` car collects nothing and is shown as such. The wording is in
  `telemetryCampaignSummary.ts`.
- **Signal breakdown.** `TelemetryCampaignDetailModal` reuses `CampaignSignalsPanel` and loads
  `fetchDataProcessingCampaigns()` and `fetchSignals()` when opened. If the data-processing API isn't configured, it
  says so as information, not as an error.
- **Events.** Values are the catalog's `event_id`s; labels show the fault code where an event creates one. The
  message "No events in catalog" is only for a catalog that is really empty. The event catalog is on CMS's API
  (`GET /api/v1/event-catalog`, response `{events: [...], count: N}`), using the same Cognito user pool.
- **Limits.** The wrapper rejects `trips` and `route_length` below 1 or above 100, and event lists longer than
  100 items. The simulation Lambda then clamps `route_length` to 5–60. The wrapper sets `safety_rate` to 0.9 when
  safety events are chosen (0.15 when the list is empty), and `progressive_degradation` when maintenance events
  are chosen, matching the CMS console.
- **Transport.** `vehicle-telemetry` maps to `mode: fwe` and the `iot_msk_rule` routing rule; `cloud-telemetry`
  maps to `mode: mqtt_direct` and `cs_product_meridian_ev_rule`. Tests in
  `services/connectors/subscriptions/simulate_vehicle/tests/test_handler.py` pin that a request can't override
  `mode` or `rule_name` (`test_mode_and_rule_name_cannot_be_overridden_by_the_request_body`) and that the wrapper
  never writes the car's identity fields (`TestSourceStructuralNoIdentityWrites`, `TestIdentityWriteGuard`).
- **Two copies of the trip form.** CS keeps its own copy of `TripSimulatorModal.tsx`, though the Simulate screen now
  shows its controls inline. The `trip-simulator-modal-sync` job in `.github/workflows/lint.yml` runs
  `scripts/check_trip_simulator_modal_sync.py` to keep the city and route-length options of the two copies, and the
  server's city list, in step.

### Screens built together

The four data-model screens (Signal Catalog, Vehicle Models, ECUs, Decoder Manifests) depend on each other's
links, so they were built and checked together against the live staging API. Built apart, each screen would
render, but the links between them could stop resolving without any error.
