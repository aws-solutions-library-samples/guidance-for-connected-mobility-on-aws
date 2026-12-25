# Fleet Simulation Service

The fleet simulator makes realistic vehicle data for the Connected Mobility Solution, so you can run the
whole platform without real cars. You can run it in your AWS account (the cloud simulator) or on your own
machine (the local simulator).

Simulated cars send their data the same way real cars do: through the FleetWise Edge agent. A simpler
path, MQTT Direct, sends JSON straight to AWS IoT Core for devices that can't run the agent.

## Contents

1. [How simulated cars connect](#how-simulated-cars-connect)
   - [FleetWise Edge (FWE)](#fleetwise-edge-fwe)
   - [MQTT Direct](#mqtt-direct)
2. [Running the simulator](#running-the-simulator)
3. [Starting a trip](#starting-a-trip)
4. [Scenarios](#scenarios)
5. [Realistic CAN bus switch](#realistic-can-bus-switch)
6. [Faults and trouble codes](#faults-and-trouble-codes)
7. [Campaigns](#campaigns)
8. [Connection status](#connection-status)
9. [Remote commands](#remote-commands)
10. [Who can use the API](#who-can-use-the-api)
11. [API routes](#api-routes)
12. [Environment variables](#environment-variables)
13. [Key files](#key-files)
14. [Reference](#reference)

## How simulated cars connect

### FleetWise Edge (FWE)

This is the default. The simulator writes CAN frames onto a virtual CAN bus, as a car's ECUs would. Each
simulated car runs the [FleetWise Edge agent](https://github.com/aws/aws-iot-fleetwise-edge) (v1.3.5). The
agent reads the bus, decodes the signals with the car's decoder manifest, keeps the ones its campaigns ask
for, and uploads them as protobuf.

```
Simulator → CAN frames → vcanN → FWE Agent → protobuf → IoT Core → MSK fw-telemetry-raw
  → FWTelemetryProcessor (decode + map) → MSK cms-telemetry-preprocessed → Flink → DynamoDB
```

- It is the same data path a real car uses.
- Campaigns decide what is collected, so you change collection without changing code.
- The CAN database (`can/cms-fleet.dbc`) defines 286 signals in 58 CAN messages. GPS travels as CAN signals
  too (message `GPS_Position`, ID 456). The full signal table is in
  [Reference § CAN signals](#can-signals).
  <!-- verify: grep -c '^BO_ ' services/simulation/can/cms-fleet.dbc; grep -c '^ SG_ ' services/simulation/can/cms-fleet.dbc -->

CMS builds the agent from source (`Dockerfile.fwe`, published as the `cms-fwe-agent` image) with a few CMS
patches. The agent uses no AWS IoT service besides IoT Core MQTT: no IoT Jobs, Device Shadow or Greengrass.
Build flags, patches and image settings are in [Reference § The agent image](#the-agent-image).

### MQTT Direct

The alternative for devices that can't run the agent. The simulator publishes JSON telemetry straight to
AWS IoT Core over MQTT, using the vehicle's X.509 certificate.

```
Simulator → MQTT (JSON) → IoT Core → IoT Rule → MSK cms-telemetry → Flink → DynamoDB
```

- No CAN bus or FWE agent is needed.
- Each message carries every telemetry field as JSON.
- It is good for quick tests and development.

## Running the simulator

### Cloud Simulator (ECS)

The cloud simulator runs on Amazon ECS. You control it from the fleet console, which calls an API Gateway
API backed by a Lambda function. This is the production setup.

```
UI → API Gateway → simulation_lambda.py → ECS RunTask
                                        ↓
                              ┌─────────────────────┐
                              │  MQTT Direct mode:   │
                              │  Fargate sim-worker  │
                              │  (JSON → IoT Core)   │
                              └─────────────────────┘
                              ┌─────────────────────────────────────┐
                              │  FWE mode (per vehicle):            │
                              │  EC2 fwe-agent task (persistent)    │
                              │    ├─ fwe-agent container           │
                              │    │  └─ reads vcanN, uploads       │
                              │    │     protobuf                   │
                              │    └─ vehicle-ecu sidecar           │
                              │       └─ owns commands, presence    │
                              │          state, idles on vcanN      │
                              │  EC2 fwe-simulator task (multi-car  │
                              │    or force-option runs only)       │
                              │       writes CAN frames on vcanN    │
                              └─────────────────────────────────────┘
```

The parts:

- `lambda/simulation_lambda.py`: the API. It starts, stops, lists and reports on simulations and manages
  the ECS tasks.
- `cms-<stage>-sim-worker` task definition: Fargate, for MQTT Direct.
- `cms-<stage>-fwe-agent` task definition: EC2 with host networking. It runs the FWE agent and the
  `vehicle-ecu` sidecar. The agent task stays running for the car.
- `cms-<stage>-fwe-simulator` task definition: EC2 with host networking and `NET_ADMIN`. It writes CAN
  frames, and starts only for a multi-car FWE run or a run with a `force_*` option. For a single-car run,
  the trip is written to DynamoDB as a trip intent and the car's own `vehicle-ecu` sidecar drives it, so
  only one process writes the car's position. See
  [`docs/deployment-reference.md` § The pairing model](../../docs/deployment-reference.md#the-pairing-model).

**One virtual CAN bus per car, 10 in the cluster.** Each car's agent gets its own bus (`vcan0`, `vcan1`,
and so on). The sidecar drives single-car trips on it, and a multi-car or force-option run's simulator
task writes to the same bus. Every FWE host creates only `vcan0` to `vcan9`, and bus numbers are shared
across hosts, so a second host adds memory, not buses. A start that would need an 11th bus is refused with
503 `no_free_can_bus`. How buses are counted and which start paths are refused is in
[Reference § CAN bus allocation](#can-bus-allocation).

Deploy:

```bash
cd deployment
make deploy-simulation DEPLOYMENT_STAGE=<stage>
```

By default this uses the published container images and needs no local container builder. Set
`SIM_IMAGE_MODE=asset` to build the images from `services/simulation` instead.

`make deploy-all` includes this step. To use images you built and pushed to your own registry:

```bash
PUBLIC_ECR_REGISTRY=<your-registry> PUBLIC_ECR_TAG=<your-tag> \
  make -C deployment deploy-simulation DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2
```

To build the images locally while you change `Dockerfile` or `Dockerfile.fwe` (needs a container builder:
docker, finch or podman):

```bash
SIM_IMAGE_MODE=asset CDK_DOCKER=finch make -C deployment deploy-simulation \
  DEPLOYMENT_STAGE=staging AWS_REGION=us-west-2
```

From the console, start a run from the **Simulation** page (page title *Fleet Simulation*; several vehicles) or the **Trip Simulator** on a
vehicle's **Simulation** tab (one vehicle). The simulation page shows `[SIM]` and `[FWE]` logs together; a
vehicle's page has separate simulator and FWE log panes. A first walk through it is in
[Getting started with the web console](../../docs/getting-started-console.md#3-start-the-fleet-simulator-and-watch-a-car-move).

An FWE run needs a running telemetry campaign on the vehicle, its fleet or all vehicles; without one the start is
refused with 409 `no_telemetry_campaign`. Pick a campaign in the Create Vehicle wizard ("FleetWise campaign"); for
an existing vehicle, use `deployment/scripts/deploy_vehicle_campaign.py`. Cars fed by a carmaker cloud feed don't
use campaigns.

### Local Simulator (Docker + Python)

The local simulator runs on your machine. A Flask API server (`simulation_api.py`, on port 5001) runs the
simulations itself.

```
UI → localhost:5001 → simulation_api.py → Python threads (MQTT Direct)
                                        → Docker containers (FWE mode)
```

Start it:

```bash
cd services/simulation
./manage_simulation.sh start
```

`manage_simulation.sh` also takes `stop` and `status`.

The console uses the cloud simulator when its runtime config names a simulation API endpoint, and the
local one otherwise. When both are available you can switch between them in Settings; the choice is saved
in the browser.

## Starting a trip

You start a trip with `POST /api/simulation/start`, from the console's Trip Simulator or the API. A trip can
carry options: a city, a route length, safety and maintenance events to play, a [scenario](#scenarios), and
the [realistic-bus](#realistic-can-bus-switch) choice.

### Trip-intent parameter propagation

If the car's agent is already running (a "warm" car), the Lambda doesn't start a new task. It writes the
trip's options to a `tripIntent` map on the car's item in the `cms-{stage}-storage-vehicles` table
(`_write_trip_intent()` in `lambda/simulation_lambda.py`). The car's sidecar picks it up before the next
trip (`PresenceLoop` in `realtime_telemetry_simulator.py`).

- **City and route length** apply to that trip only and are put back afterwards, so a trip can't change a
  long-running car's settings.
- **Safety and maintenance events** (`safetyScenarios`, `maintenanceScenarios`) also apply to that trip
  only. They carry event-catalog IDs such as `safety.harsh_braking`, not scenario names.
- Empty values mean "not set" and leave the car's defaults alone.

A guard, `scripts/check_trip_intent_contract.py`, checks that every key the Lambda writes has a reader in
the simulator. It runs in CI (the `trip-intent-contract` job in `.github/workflows/lint.yml`) and you can
run it locally:

```bash
python3 scripts/check_trip_intent_contract.py
# Exit 0 when the keys match; non-zero when they don't.
```

The guard prints how many keys are written and read. It checks that keys line up, not that the reader uses
them; `tests/test_trip_intent_overrides.py` checks the values take effect. The full rules are in
[Reference § Trip-intent details](#trip-intent-details).

### Making selected events fire

When you pick safety or maintenance events for a trip (`safety_scenarios`, `maintenance_scenarios`), each
one fires only if its trigger signal name is the same in five places: the event catalog's `json_fields`,
the `EventCatalogDriver` that injects it, the `can_encoder.py` key, the FWE decoder manifest field, and the
processor rule's `jsonFields`. Each event's fields, operator and threshold are defined in
[`deployment/scripts/seed_event_catalog.py`](../../deployment/scripts/seed_event_catalog.py). Check all five
before you rename a signal or change an event's trigger.

What you'll see:

- **Event IDs have a prefix** (`safety.harsh_acceleration`). Bare names are reported as "Unknown event IDs".
- **Cooldown**: `COOLDOWN_MS = 300_000`, so one event per type per vehicle every 5 minutes.
- Some base signals (for example `phoneConnected`) are sent now and then and can fire events you didn't
  pick. The simulator image drives selected events on purpose and holds back the occasional ones; check
  that selection still works after a simulator image deploy.

## Scenarios

A scenario is a named, scripted drive that the `vehicle-ecu` sidecar plays during an FWE simulation. Not
every scenario plays an event: `cruise` is a smooth drive with none. Only the sidecar runs scenarios; the
live tier and MQTT Direct don't. (Scenarios are not the trip's `safetyScenarios` / `maintenanceScenarios`
fields, which carry event IDs.)

During a scenario the sidecar sends each CAN message at the cycle time the DBC gives it, as FWE's `cansim`
tool does. Ordinary drives send one set of frames every 15 seconds instead.

| Name | Title | What it plays |
|------|-------|---------------|
| `cruise` | Ordinary drive | Smooth speed changes along the route; no events. Minimum trip 75 s. |
| `hard_braking` | Hard braking | Traffic ahead slows suddenly; the driver brakes hard from 35–45 mph at about 5.6 m/s² for under 2 s; the gap closes to about 8 m; AEB stays off. Minimum trip 240 s. |
| `collision_avoidance` | Automatic emergency braking | The car ahead stops suddenly from 45–50 mph; FCW fires, then AEB brakes at about 7 m/s² down to about 15 mph; both release as the gap reopens. Minimum trip 240 s. |

<!-- verify: ls services/_shared/sim_scenarios/library/*.json | sed 's|.*/||;s|\.json||' -->

To run one, add these fields to `POST /api/simulation/start`:

| Field | Type | Description |
|-------|------|-------------|
| `scenario` | string | Scenario name. Absent or `""` uses the ordinary 15 s route-based drive. |
| `scenario_seed` | integer | Random seed for the motion model and event player, from 0 to 2 147 483 647. Leave it out and one is derived from the run's `simulationId` and saved in `scenario.seed`; send that value to replay a drive. |

A scenario run needs `mode: "fwe"` and exactly one vehicle. The refusal codes, the run-row fields and how
the sidecar writes the bus are in [Reference § Scenario details](#scenario-details).

To preview a scenario offline (from `services/simulation`):

```bash
python -m scenarios.preview <name> \
    --route-length 40 \
    --powertrain ICE \
    --seed 1 \
    --csv out.csv
```

This writes a CSV timeline at 100 ms steps with every VSS signal. `--route-length 40` (the default) means
a trip of about 585 s. Names: `cruise`, `hard_braking`, `collision_avoidance`.

## Realistic CAN bus switch

The realistic-bus switch plays the `cruise` scenario's bus (DBC cycle times, the motion model, steady
values) under an **ordinary** drive, one that names no scenario. It is **off by default**: with no
settings, every drive sends one set of frames every 15 s, as before. A platform admin turns it on for one
car or the whole fleet, with optional UTC time windows and a required expiry date. Operator runbook:
[`docs/deployment-reference.md` § Realistic CAN bus switch: runbook](../../docs/deployment-reference.md#realistic-can-bus-switch-runbook).

**Where you set it.** There are three ways, all platform-admin only:

- the **Realistic CAN Bus** panel at the top of the Fleet Simulation page (`/fleets/simulation`);
- `GET` / `PUT /api/simulation/realistic-bus`;
- the operator script `scripts/sim_realistic_bus.py`, as a fallback. It uses your own AWS credentials,
  reads by default and writes only with `--apply`.

The settings live in one record in the DynamoDB table `cms-{stage}-simulation-settings`, with an audit
item for every change.

**Per drive.** `POST /api/simulation/start` takes `realistic_bus`: `"auto"` (the default), `"on"` or
`"off"`. With `auto`, the drive uses the realistic bus when the car's own setting, or else the fleet-wide
setting, is on, not expired and inside a time window. `on` (platform admin only) forces it, and `off`
turns it off. Live-tier drives and scenario runs never use it.

**What changes on the drive.** Random safety values are turned off for the trip, so braking,
acceleration, AEB and following distance come only from the motion model. Expect almost no safety events
from motion on these drives; for a demo that needs safety events, use a scenario run or send
`realistic_bus: "off"`. At most 3 cars (5 at the most, if you raise the limit) use the realistic bus at
once.

The settings document, its limits, how a drive decides, the refusal codes, the run-row field and the
measured cost are in [Reference § Realistic-bus details](#realistic-bus-details).

## Faults and trouble codes

You can give a simulated car a fault, and it shows up as a diagnostic trouble code (DTC) the way a real
car's would.

**Inject a fault** with `PUT /api/simulation/vehicle/{vehicleId}/faults`, sending
`maintenance_scenarios`: a list of event-catalog IDs that carry a `dtc_code` (for example
`maintenance.transmission_failure`, code P0700). The call replaces the car's whole fault list. Read it
back with `GET` on the same route.

**Clear faults** by sending `maintenance_scenarios: []`. Wait for the car to stop reporting the code, then
mark it cleared in the console (the Mark Cleared button). If you clear the console row while the fault is
still injected, it comes back on the next poll.

The car must be an FWE car, and its `uds-dtc-polling-<vin>` campaign must be running (otherwise 409). If
the car's sidecar hasn't checked in recently, the fault is still saved and the answer is 200 with
`pending: "no-recent-heartbeat"`.

The car answers two kinds of request:

- **UDS** (ECU1 to ECU9). FWE polls every 30 s and uploads the codes as `Vehicle.ECU{n}.DTC_INFO` signals.
  Flink turns each code into a `maintenance-alerts` row and a `dtc-history` row.
- **OBD-II** (one engine ECU). It answers standard J1979 requests for live data (mode 01) and stored codes
  (mode 03), so campaigns can collect `Vehicle.OBD.*` signals. Mode 03 returns the same codes UDS does.

Faults surface only in FWE mode. Maintenance events without a `dtc_code` surface in both modes, through
signal thresholds. The full path, the OBD details and a known risk are in
[Reference § Faults and OBD-II details](#faults-and-obd-ii-details). See also
[`docs/FWE_UDS_DTC.md`](../../docs/FWE_UDS_DTC.md) and
[`docs/fault-event-dtc-routing.md`](../../docs/fault-event-dtc-routing.md).

## Campaigns

Campaigns control what the FWE agent collects. They are stored in DynamoDB (`cms-{stage}-campaigns`).

**Time-based**: collect signals at a fixed interval.

```json
{
  "campaignName": "cms-fleet-telemetry-30s",
  "collectionScheme": { "type": "TIME_BASED", "periodMs": 30000 },
  "signalsToCollect": [1, 2, 3, ...]
}
```

**Condition-based**: collect when a signal crosses a threshold.

```json
{
  "campaignName": "cms-safety-harsh-braking",
  "collectionScheme": {
    "type": "CONDITION_BASED",
    "conditionExpression": "signal(40) > 0.3",
    "minimumIntervalMs": 1000
  }
}
```

Campaign rows name no decoder manifest: each car decodes with its own model's manifest. To limit a
campaign to one model's cars, set `restrictToDecoderManifest` (for example `meridian-azimuth-v1`).

The campaign sync processor (`CampaignSyncProcessor`, a Flink application) listens for agent check-ins
and sends each car its decoder manifest and collection schemes as they happen.

## Connection status

The Flink pipeline keeps each vehicle's connection status in Redis:

- **FWE**: `CampaignSyncProcessor` marks the car `connected` on each agent check-in, and `disconnected`
  after 2 minutes with no check-in (set with `FWE_DISCONNECT_TIMEOUT_MS`).
- **MQTT Direct**: `EventDrivenTelemetryProcessor` marks the car `connected` on each telemetry message.

The API also checks freshness: if `lastSeenAt` is more than 2 minutes old, the car shows as disconnected
whatever Redis says.

## Remote commands

Remote commands work on FleetWise Edge cars, using FWE v1.3.5's built-in command support. The agent
subscribes to:

```
cms/commands/things/{VIN}/executions/+/request/protobuf
```

The Commands Lambda builds a protobuf `CommandRequest` with the actuator signal ID and value and publishes
it to that topic. On a simulated car the `vehicle-ecu` sidecar also listens for commands, applies them to
the car's state and sends the response. Command types and routes are in [`services/commands/README.md`](../commands/README.md).

## Who can use the API

Every route checks the caller's Cognito groups and fleets before it runs:

- **`platform-admin`**: full access, no fleet checks.
- **`fleet-operator`**: can start, stop and change things, for vehicles in the fleets listed in its
  `custom:fleetIds` attribute.
- **`fleet-viewer`**: read-only, same fleet limits.
- **Driver tokens** (from the mobile app, carrying `custom:driverId`): refused on every route.
- A token with no groups is refused (403). It is never treated as an admin.

Routes that list things (`/list`, `/campaigns`, `/drivers`) filter the results to the caller's fleets
instead of refusing. The realistic-bus routes are platform-admin only. The per-route table, the full
check, how to set up a new caller and the tests that guard this are in
[Reference § Authorization details](#authorization-details).

## API routes

All routes are under the simulation API's base URL, with the prefix `/api/simulation`.

| Method | Path | What it does |
|--------|------|--------------|
| POST | `/api/simulation/start` | Start a simulation (MQTT Direct or FWE). An FWE start on a car with no agent running starts one, and can be refused with 503 `no_free_can_bus` (all 10 buses taken) or `can_bus_lookup_failed` (the bus read failed); both are retryable and nothing is written. |
| POST | `/api/simulation/stop/{simulationId}` | Stop a simulation. |
| GET | `/api/simulation/status/{simulationId}` | Simulation status and logs. |
| GET | `/api/simulation/list` | List simulations. |
| GET | `/api/simulation/health` | Health check. |
| GET | `/api/simulation/drivers` | List drivers. |
| GET | `/api/simulation/presets` | Simulation presets. |
| GET | `/api/simulation/campaigns` | List active campaigns. |
| GET | `/api/simulation/discover-iot-endpoint` | The IoT endpoint URL. |
| POST | `/api/simulation/agent/start` | Start a car's FWE agent only. Details below. |
| POST | `/api/simulation/agent/stop` | Stop FWE agents. Details below. |
| GET | `/api/simulation/agent/status` | Running agent tasks. |
| GET | `/api/simulation/agent/logs/{vin}` | A car's FWE agent logs. |
| PUT, GET | `/api/simulation/vehicle/{vehicleId}/faults` | Set or read a car's faults ([Faults](#faults-and-trouble-codes)). |
| GET | `/api/simulation/realistic-bus` | Realistic-bus state. Platform admin only. Details below. |
| PUT | `/api/simulation/realistic-bus` | Replace the realistic-bus settings. Platform admin only. Details below. |

<!-- verify: grep -n 'add_resource(\|add_method(' deployment/stacks/simulation_stack.py -->

**`/agent/start`.** Body `{vin, vehicleId}`, with optional `cityLat` / `cityLng`. Without a usable pair the
agent idles at the location the vehicle row names (`fleetId` + `locationId` in
`cms-{stage}-storage-fleet-locations`). Refusals: 409 `vehicle_location_unknown` (no location);
`vehicle_location_unreadable` (the read failed: 503 and retryable if the failure is temporary, otherwise
500); 503 `no_free_can_bus` or `can_bus_lookup_failed` (both retryable). A refused start leaves a running
agent alone.

**`/agent/stop`.** Body `{vin, vehicleId}` stops that car's agent. With no `vehicleId` it stops every task
in the cluster (admin only). 200 means stopped, or nothing was running. 503 with `retryable: true` and
`stopped` / `failed` counts means the ECS task lookup (one car) or a StopTask call failed. For the whole
cluster, a ListTasks or DescribeTasks error answers 500, and a car whose task didn't stop isn't marked
disconnected. 404 means an unknown vehicle or no VIN.

**`GET /realistic-bus`** returns `settings`, `version`, `updatedAt`, `updatedBy`, `now`, `resolved` (the
fleet-wide setting and each car, with `untilMs` and `nextChange`), `nextChange`, `running` (`count`,
`cap`, `hardMax`, `runs`) and `recentChanges` (the last 20 audit entries, newest first).

**`PUT /realistic-bus`** takes `{expectedVersion, settings | null, note?, clientHint?}`; `settings: null`
turns everything off. It returns the new state. Errors: 400 with the validator's code (or `body_invalid`,
`expected_version_invalid`); 409 `settings_version_conflict` with the current `version`, and nothing is
written.

<!-- verify: grep -n 'Limit=20' services/simulation/lambda/simulation_lambda.py; grep -n 'realistic_bus_res.add_method' deployment/stacks/simulation_stack.py -->

## Environment variables

| Variable | Where | What it does |
|----------|-------|--------------|
| `DEPLOYMENT_STAGE` | `make deploy-simulation` | The stage to deploy (default `dev`). |
| `SIM_IMAGE_MODE` | `make deploy-simulation` | `published` (default) uses the published images; `asset` builds them locally from `services/simulation`. |
| `FLEET_ENROLLMENT_TABLE_NAME` | simulation Lambda | The fleet-enrollment table used for fleet checks (for example `cms-staging-storage-fleet-enrollment`). Set by the CDK stack. |
| `FWE_DISCONNECT_TIMEOUT_MS` | Flink `CampaignSyncProcessor` | How long without a check-in before a car is marked disconnected (default 120000, 2 minutes). |
| `CAN_BUS0` | FWE agent task | The car's virtual CAN bus (`vcan0` to `vcan9`). Set by the Lambda. |
| `UDS_DTC_MAP` | FWE simulator task | The trouble codes a fresh simulator task serves for the run. Set by the Lambda. |
| `ENABLE_NAMED_SIGNAL_INTERFACE`, `ENABLE_SOMEIP_INTERFACE` | agent image | Both `true`; built into the image ([The agent image](#the-agent-image)). |
| `CMS_SOMEIP_SIM` | agent image launcher | `false` skips the SOME/IP simulator (default `true`). |
| `CMS_FWE_BIN`, `CMS_SOMEIP_SIM_CMD` | agent image launcher | Override the agent binary and the SOME/IP simulator command. |

## Key files

```
services/simulation/
├── lambda/
│   └── simulation_lambda.py          # Cloud simulator API (Lambda)
├── can/
│   └── cms-fleet.dbc                 # CAN database: 286 signals, 58 messages
├── realtime_telemetry_simulator.py   # Telemetry generation engine
├── can_encoder.py                    # Telemetry → CAN frame encoder (299 signal mappings)
├── can_bus_writer.py                 # CAN bus interface (creates vcanN if missing)
├── simulation_api.py                 # Local simulator API (Flask)
├── manage_simulation.sh              # Local service management
├── Dockerfile                        # Simulator container image
├── Dockerfile.fwe                    # FWE agent image
├── docker-compose.yml                # Local FWE + simulator stack
└── tests/
    └── test_trip_intent_overrides.py # Per-trip option tests (city, routeLength)

Contract guards (scripts/):
├── check_trip_intent_contract.py     # Checks the tripIntent writer/reader keys match
├── tests/test_check_trip_intent_contract.py  # Guard tests
└── check_trip_simulator_modal_sync.py  # Checks the CMS and CS trip modals list the same events

Realistic-bus switch:
├── services/_shared/sim_realistic_bus.py   # Schema, validator, resolver, audit transaction (stdlib only)
├── scripts/sim_realistic_bus.py            # Operator fallback writer (reads by default, --apply writes)
└── modules/cms_ui/source/frontend/src/components/simulation/RealisticBusPanel.tsx  # Fleet Simulation panel
```

## Reference

Detail for operators and developers. The sections above link here.

### CAN bus allocation

`FWE_CAN_BUS_COUNT = 10` in `lambda/simulation_lambda.py`. `lambda/test_can_bus_cap.py` pins it to the
stack's interface loops and to the live tier's `CLUSTER_FWE_SLOTS`. The Lambda gives a new agent the
lowest free bus by reading `CAN_BUS0` on every task in the cluster that still holds a bus.

- A bus counts as taken while any task holds it in `CAN_BUS0`: running, starting, or told to stop but not
  yet stopped.
- A start that would need an 11th bus is refused with 503 `no_free_can_bus` (`retryable: true`,
  `busesInUse`, `busCount`) before anything is stopped, started or written. A failed ECS read is refused
  the same way with `can_bus_lookup_failed`.
- Start paths that get the refusal:
  - `/api/simulation/agent/start`;
  - an FWE `/api/simulation/start` on a car with no agent running (a car whose agent is running gets a
    trip intent and is never refused);
  - the live-tier dispatcher. Its main pass puts the item back to PENDING, as for any retryable answer.
    Its heal pass logs `liveTierHealError` `ensure_agent_failed`, counts it failed and retries next tick.
    It keeps its own reserve of 1 bus, so it rarely reaches the refusal;
  - the 08:00 UTC host refresh (the run fails and the `cms-{stage}-fwe-host-refresh-failed` alarm fires);
  - `deployment/scripts/rotate_vehicle_certs.py`, which prints the refusal text.
- Replacing a car's running agent reuses its own bus only when no other bus is free and no other task is
  on it.
- ListTasks lags a RunTask that just returned by a few seconds, so each process also remembers the buses
  it handed out in the last 2 minutes.
- Known gap: two starts in different processes inside that lag (a hand start and a dispatcher tick, or two
  API calls on different warm Lambda containers) can still get the same bus. With 9 running, that makes 11
  agents, two of them on one bus.

### The agent image

`Dockerfile.fwe` builds FWE v1.3.5 with `--with-remote-commands-support --with-lks-support
--with-uds-dtc-example --with-custom-function-examples --with-store-and-forward-support
--with-someip-support --with-micropython-support`, plus eight CMS patches (listed in `fwe_patches/README.md`):

1. to 3. fix deployment-specific issues: command-response topics, nine ECUs for UDS, 29-bit CAN.
4. closes ISO-TP sockets on error paths (a candidate for upstream).
5. removes the IoT Jobs receivers, so uploads are store-and-forward only.
6. fixes window-only conditions (a candidate for upstream).
7. removes Device Shadow over SOME/IP, leaving SOME/IP data sources and commands as a service option set
   by configuration.
8. lets FWE install its library with MicroPython (CMake only). This image builds the executable, which it
   leaves unchanged; it keeps the builder stage the same as the SDV guidance's agent image, whose library needs it.

Store-and-forward uploads stored data only when an upload condition on the car is true, and the agent
never subscribes to an IoT Jobs topic. Nothing in Greengrass, ROS 2 / vision system data or CPython is built.

`--with-micropython-support` builds MicroPython v1.23.0 (pinned by commit, `MICROPYTHON_COMMIT`) and FWE's script
engine, which runs campaign Python scripts
([`docs/migrating-from-fleetwise.md` § Python custom functions](../../docs/migrating-from-fleetwise.md#python-custom-functions)).
The build fails if the CMake cache or the binary shows MicroPython missing. The published `cms-fwe-agent` images
up to `v0.6.1` were built before this flag and have no MicroPython; `v0.6.2` and later have it. The task definition sets six variables that
`configure-fwe.sh` turns into the agent config's `credentialsProvider`, `scriptEngine` and `micropython` sections:
`CREDS_ENDPOINT_URL` (the account's IoT credentials endpoint), `CREDS_ROLE_ALIAS`
(`cms-<stage>-campaign-scripts-reader`), `SCRIPT_ENGINE_BUCKET_NAME`, `SCRIPT_ENGINE_BUCKET_REGION`,
`SCRIPT_ENGINE_BUCKET_OWNER` and `ENABLE_MICROPYTHON=true`. They are set whatever
`features.python_custom_functions` says; that switch gates the cloud side. An agent built without MicroPython
ignores them.
<!-- verify: grep -n "with-micropython-support\|MICROPYTHON_COMMIT=\|FWE_FEATURE_MICROPYTHON" services/simulation/Dockerfile.fwe; grep -n '"CREDS_ENDPOINT_URL"\|"CREDS_ROLE_ALIAS"\|"SCRIPT_ENGINE_BUCKET_\|"ENABLE_MICROPYTHON"' deployment/stacks/simulation_stack.py -->

Four settings come from the image, not the task definition:

- `ENABLE_NAMED_SIGNAL_INTERFACE=true`: adds the `NAMED_SIGNAL` interface, which
  `MULTI_RISING_EDGE_TRIGGER` reports trigger names through.
- `staticConfig.storeAndForward`: `forwardMaxTokens` 10 and `forwardTokenRefillsPerSecond` 10, so stored
  records are forwarded at 10 per second at most. FWE's default (100) equals IoT Core's 100 publishes per
  second per connection, which live uploads and check-ins share.
- `minFetchTriggerIntervalMs` set to 5000: a condition-based fetch triggers at most once every 5 s
  (FWE's default is 1000 ms).
- `ENABLE_SOMEIP_INTERFACE=true`.

`/usr/bin/aws-iot-fleetwise-edge` is CMS's launcher (`fwe_someip/cms-fwe-launcher.sh`). It starts the
SOME/IP simulator `fwe_someip/cms_someip_sim.py` (FWE's example interface; vsomeip runs local-only in the
container's `/tmp`), then runs the agent from `/usr/libexec/aws-iot-fleetwise/`. `CMS_SOMEIP_SIM=false`
skips the simulator.

The published images with SOME/IP are `cms-fwe-agent:v0.5.2` (published 2026-12-08) and the v0.5.0 release
publish. `v0.5.1` and the pre-release `v0.5.0` builds don't have it.

<!-- verify: grep -n 'build-fwe-native.sh' -A1 services/simulation/Dockerfile.fwe; grep -n '^ENV ' services/simulation/Dockerfile.fwe -->
<!-- verify: grep -c '^RUN sed -i\|^RUN git apply' services/simulation/Dockerfile.fwe  # patch count per fwe_patches/README.md (line 104 is a build-tool sed) -->
<!-- verify: grep -n '^ENV ENABLE_NAMED\|forwardTokenRefillsPerSecond\|minFetchTriggerIntervalMs\|ENABLE_SOMEIP_INTERFACE' services/simulation/Dockerfile.fwe  # the four settings -->

### CAN signals

`can/cms-fleet.dbc` defines the vehicle's signals:

| Category | Messages | Count | Signals |
|----------|----------|-------|---------|
| Engine and powertrain | ECM_Engine_1/2/3, TCM_Transmission, POWERTRAIN, POWERTRAIN_1/2 | 7 | 28 |
| ADAS and safety | ADAS_Safety_1/2, ADAS, ADAS_1/2, SAFETY, SAFETY_1 | 7 | 43 |
| Body and cabin | BCM_Body_1, DOORS, WINDOWS, WINDOWS_1, MIRRORS, WIPERS, LIGHT_Systems, LIGHTING, HVAC_Climate, CABIN_CLIMATE, CABIN_CLIMATE_1/2, SECURITY, VEHICLE_CONTROL, VEHICLE_CONTROL_1 | 15 | 89 |
| Tires | TPMS_Pressure, TPMS_Tread, TPMS, TPMS_1 | 4 | 17 |
| Maintenance | MAINT_Indicators, MAINTENANCE, MAINTENANCE_1 | 3 | 14 |
| EV, battery and charging | BMS_Battery, BMS_EV, EV_CHARGING, EV_CHARGING_1-4, EV_SPECIFIC, EV_SPECIFIC_1 | 9 | 31 |
| Connectivity | CONNECTIVITY, CONNECTIVITY_1 | 2 | 8 |
| Core telemetry, instruments and environment | CORE_TELEMETRY, CORE_TELEMETRY_1/2, ICM_Instrument, ENVIRONMENT, ENVIRONMENT_1 | 6 | 15 |
| Fleet and geofence | GEOFENCE, GEOFENCE_1 | 2 | 14 |
| GPS | GPS_Position (456) | 1 | 2 |
| Diagnostics | DIAG_FAULT_STATUS (457) | 1 | 24 |
| System | CMS_UPLOAD_REQUEST (458) | 1 | 1 |
| **Total** | | **58** | **286** |

<!-- verify: awk '/^BO_ /{m=$3} /^ SG_ /{n[m]++} END{for(k in n) print k, n[k]}' services/simulation/can/cms-fleet.dbc -->

`can_encoder.py` maps 299 telemetry keys to DBC signal names. Values are clamped to each signal's bit
width (`strict=False` encoding).
<!-- verify: cd services/simulation && python3 -c "import can_encoder as c; print(len(c.CANEncoder().key_to_signal))" -->

### Trip-intent details

**City and route length**:

- `city` and `routeLength` are applied to the car's settings before `run_trips()` and put back after,
  for each trip.
- Empty values (`city: ""`, `routeLength: 0`) mean "not set" and leave the car's default alone.
- An unknown city logs a warning and falls back to the car's default. Route lengths are clamped to
  `[5, 60]`.

**Event lists**:

- `safetyScenarios` and `maintenanceScenarios` carry event-catalog `event_id` values, in the dotted,
  prefixed form (`safety.harsh_braking`, `maintenance.low_oil_pressure`, `diagnostics.dtc.P0128`). They
  are not the bare `SCENARIOS` names the simulator's `--scenario` command-line flag takes; the two sets
  don't overlap, and the reader keys on `event_id`.
- They are applied with `EventCatalogDriver.set_active_events()` and `compute_degradation_targets()`,
  saved before each trip and put back after, like city and route length. The driver is built on the
  first intent with a non-empty list and kept for the life of the container, because building it scans
  the whole table.
- An empty list (`[]`) means "not set": it applies nothing and does **not** clear the last trip's events.
  Clearing between trips happens when the trip's settings are put back.
- A malformed value (not a list, or a bare string) is refused and logged. It leaves `catalog_scenarios`
  empty but keeps the same intent's city and route length.

**Keys and the guard**:

- Writer: `_write_trip_intent()` in `lambda/simulation_lambda.py`.
- Reader: `PresenceLoop.run()` in `realtime_telemetry_simulator.py`. It reads `city`, `routeLength`,
  `safetyScenarios`, `maintenanceScenarios`, plus `simulationId`, `tripsCount`, `scenario`,
  `scenarioSeed`, and `realisticBus` (which the writer adds only when the realistic bus is on for the
  drive), among others.
- The guard reads both files' syntax trees and fails if a written key has no reader, apart from a short
  list of keys that are write-only by design. Its own tests, with mutations, are in
  `scripts/tests/test_check_trip_intent_contract.py`.
- The guard's `_DEFERRED_READERS` list is empty and must stay empty. A new entry there claims a key is
  written with no reader on purpose and for now; it needs a recorded decision and an owning task.
- The guard proves the keys line up, not that they take effect: a reader that reads a key and throws it
  away passes. `tests/test_trip_intent_overrides.py` checks the values, and live checks against a warm car
  cover the rest.

<!-- verify: python3 scripts/check_trip_intent_contract.py -- the counts are printed by the
     guard itself; re-run it rather than trusting a number written here. -->

### Scenario details

**Refusal codes** (all 400 unless noted):

| Code | Meaning |
|------|---------|
| `unknown_scenario` | The name isn't in the library. |
| `scenario_library_unavailable` | The library failed to load; runs without a scenario are unaffected. |
| `scenario_needs_fwe_mode` | Needs `mode=fwe`. |
| `scenario_one_vehicle_only` | Needs exactly one vehicle. |
| `scenario_not_for_live_tier` | A scenario and the live tier can't be combined. |
| `scenario_with_force_option` | `force_*` options can't be combined with a scenario. |
| `scenario_with_safety_rate` | `safety_rate` / `safetyRate` must be absent or 0 (the scenario drives the safety signals itself). |
| `route_too_short_for_scenario` | The route is shorter than the scenario's minimum. |
| `scenario_seed_invalid` | The seed isn't an integer from 0 to 2 147 483 647. |
| `agent_restart_needed_for_scenario` | 409. The running agent's task definition is older than the deployed one, or can't be checked; stop the agent and start a fresh run. |

**Run-row fields** (on the DynamoDB `simulations` row, written by `_ScenarioRunRow`):

- `scenario.name`: the library name.
- `scenario.schemaVersion`: the schema version (1).
- `scenario.seed`: the seed used.
- `scenario.status`: `running`, then `completed` or `aborted`.
- `scenario.reason`: why it aborted; null unless `aborted`.
- `scenarioEvents[]`: one entry per event fired or skipped:
  `{name, trip, index, startMs, endMs, entrySpeedMph, [skipped: true]}`.

**How the sidecar writes the bus.** A `CyclicCanBus` (`can_cyclic.py`) runs one scheduler thread per
car's bus. Each tick, the session sets the cyclic base to that tick's non-event frames, sent at the DBC
cycle times. Only the frames the tick produced are written. Event frames (`EVENT_MESSAGES`) go back to the
sidecar, which sends them directly while an event is active. If the cyclic sender dies, all the tick's
frames are sent directly instead. `safety_rate` / `safetyRate` stay at 0 for the whole run. Runs with no
`scenario` use the ordinary 15 s route-based drive, unless the realistic-bus switch turns the bus on.

### Realistic-bus details

**Settings record**: key `settingId = realistic-bus`, `sk = CURRENT`, plus one `AUDIT#<version>` item per
change. The panel, the API and the script share one transaction and one validator
(`services/_shared/sim_realistic_bus.py`).

**Settings document** (schema version 1):

```json
{
  "schemaVersion": 1,
  "fleetWide": {"enabled": true, "expiresAt": "2026-12-14T00:00:00Z",
                "windows": [{"start": "02:00", "end": "04:00", "days": ["mon", "tue"]}]},
  "cars": {"MRDN0000000000003": {"enabled": true, "expiresAt": "2026-12-08T12:00:00Z"},
           "MRDN0000000000004": {"enabled": false}},
  "maxConcurrentCars": 3,
  "note": "nightly soak"
}
```

| Rule | Limit |
|------|-------|
| `enabled: true` needs `expiresAt` (`YYYY-MM-DDTHH:MM:SSZ`), checked when written, for each new or changed scope | at most 14 days after the write |
| Windows per scope (UTC `HH:MM`; an `end` before `start` crosses midnight and belongs to the start day; `start == end` is refused; no windows means all day; `days` optional, `mon` to `sun`) | at most 8 |
| Car entries (keys are VINs) | at most 25 |
| `maxConcurrentCars` | 1 to 5 (hard maximum), default 3 |
| `note` (no control, format or surrogate characters except tab and newline) | at most 200 characters |
| Stored settings string (canonical JSON) | at most 8 KB (8,192 bytes) |

<!-- verify: grep -nE '^(DEFAULT_MAX_CONCURRENT_CARS|HARD_MAX_CONCURRENT_CARS|MAX_EXPIRY_DAYS|MAX_SETTINGS_BYTES|NOTE_MAX_CHARS|MAX_WINDOWS|MAX_CARS) = ' services/_shared/sim_realistic_bus.py -->

A refused document returns the rule's code (`expires_too_far`, `too_many_windows`, `settings_too_large`,
and so on). The full list is `CODES` in the shared module, copied in the panel's `realisticBusRules.ts`
and kept in step by `scripts/tests/test_realistic_bus_rules_sync.py`.

**How a drive decides** (once, at `POST /api/simulation/start`; the first match wins):

1. A live-tier drive is always off, before any settings are read.
2. A run that names a `scenario` is a scenario run; `realistic_bus` must be absent or `auto`.
3. `realistic_bus: "off"` is off.
4. A drive that can't carry the bus (table below) is off; with `"on"` it is refused.
5. `realistic_bus: "on"` (platform admin only) is on for every trip of the run, subject to the cap.
6. `auto` (the default) is on when the car's own entry, or else `fleetWide`, is enabled, not expired and
   inside a window now. The fleet-wide setting never covers a live-tier roster car.
7. Anything else (no record, disabled, expired, outside windows, unreadable, invalid) is off.

| Refusal | Status | When |
|---------|--------|------|
| `realistic_bus_invalid` | 400 | The value isn't `auto`, `on` or `off`. |
| `realistic_bus_with_scenario` | 400 | `on` or `off` sent with `scenario`. |
| `realistic_bus_on_needs_admin` | 403 | `on` from anyone but `platform-admin` (fleet operators and `connected-services` included). |
| `realistic_bus_not_fwe` | 400 | `on` and `mode` isn't `fwe`. |
| `realistic_bus_trip_task_path` | 400 | `on` with more than one vehicle. |
| `realistic_bus_force_option` | 400 | `on` with `force_safety_event` or a `force_*` flag. |
| `realistic_bus_safety_scenarios` | 400 | `on` with a non-empty `safety_scenarios`. |
| `realistic_bus_route_too_short` | 400 | `on` with `route_length` below 6. |
| `realistic_bus_unavailable` | 503, retryable | `on` and the shared module failed to load. |
| `realistic_bus_agent_too_old` / `realistic_bus_agent_check_failed` | 409, retryable | `on` and the warm agent's task definition is older than the deployed one, or can't be checked. |
| `realistic_bus_cap_reached` | 409, retryable | `on` and the cap is full (or the cap check failed). |

<!-- verify: grep -n '_rl < 6' services/simulation/lambda/simulation_lambda.py -->

With `auto`, the same conditions don't refuse. The drive uses the ordinary 15 s bus and the row records
why (`skipped` with `not_fwe`, `trip_task_path`, `force_option`, `safety_scenarios`, `route_too_short`,
`agent_too_old`, `agent_check_failed` or `cap_reached`), but only when the settings would otherwise have
turned the drive on.

**The cap** counts rows in the simulations table whose run `status` is `intent_pending` or `running` and
that are either a scenario run or carry `realisticBus.status` `on` or `running`. A row stops counting
after (trips × 29 min) + charge-stop time + 10 min from its start. Scenario runs count toward the cap but
are never refused by it.

<!-- verify: grep -n 'MAX_TRIP_SECONDS = \|bound_s = ' services/_shared/sim_realistic_bus.py services/simulation/lambda/simulation_lambda.py -->

**Run-row field** `realisticBus` (on the `simulations` row; returned by `/api/simulation/status/{simulationId}`
and `/api/simulation/list` when present; `requestedBy` only to platform-admin callers):

| Key | Meaning |
|-----|---------|
| `status` | `on` (written by the Lambda), then `running` (first realistic trip), then `completed` (every trip played realistic). `partial`: a later trip started after `untilMs` and used the ordinary bus. `aborted` (`reason: overruns`): the overrun abort fired, and later trips use the ordinary bus. `skipped`: nothing played realistic; `reason` says why (`request_off`, an eligibility reason, `window_ended` when the first trip started after `untilMs`, `bad_intent` when the sidecar got a malformed intent). |
| `source` | `car`, `fleet` or `request`. |
| `untilMs` | The end of the window or the expiry, whichever is earlier (epoch ms; 0 means no end, used by `on`). |
| `settingsVersion` | The settings version the decision read. |
| `askedSafetyRate` | The `safety_rate` the request asked for (the realistic trip runs at 0). |
| `tripsPlayed` | Realistic trips that reached ignition-off. |
| `requestedBy` | The admin's name, only when `source` is `request`. |

A drive the switch doesn't touch has no `realisticBus` field. Its row, trip intent and launch arguments
are byte-for-byte what they were before the switch was added (pinned by the "off" golden files that
`lambda/test_realistic_bus_start.py` checks).

**On the sidecar.** The Lambda adds `realisticBus: {"untilMs": N}` to the trip intent only when the
decision is on. At each trip boundary the sidecar plays a realistic trip when the run has no scenario,
hasn't aborted, and `now < untilMs` (or `untilMs` is 0). A realistic trip:

- sets `safety_rate` to 0 for the trip, including its first tick, so the tick's random safety values stay
  off the bus (a "quiet bus");
- plays the `cruise` scenario with the overrun abort on: more than 5% overruns in a 60 s window stops the
  cyclic sender, and the rest of the trip sends frames directly each tick;
- plays to its end even if `untilMs` passes mid-trip, so a run can overshoot a window by up to one trip
  (at most 29 min).

<!-- verify: grep -n 'overrun_abort_pct=5.0' services/simulation/realtime_telemetry_simulator.py; grep -n '>= 60.0' services/simulation/scenarios/session.py; grep -n '^_MAX_TRIP_SECONDS' services/simulation/realtime_telemetry_simulator.py -->

A malformed `realisticBus` intent key falls back to the ordinary bus (row `skipped`, `bad_intent`). The
setting is put back after each run, so it never carries into the car's next drive. Parked cars are
unaffected: the idle sender doesn't change.

**Measured cost** (staging, 2026-12-11; two cars, 3 drives off and 3 on each, one realistic car at a time):

- Host CPU: +0.14 points per realistic car on the per-host 60 s sampler (`CMS/FweHost` `CpuBusyPercent`),
  and +0.8 to +1.0 points on `AWS/EC2` CPU.
- 0 overruns in 72,042 frames per drive; no CAN errors; ISO-TP sockets flat.
- Uploads per minute on the fleet's GPS campaign were unchanged. Lake `signal_samples` rows per driving
  hour fell 1–6%.
- Trip counts and Fleet Intelligence miles couldn't be compared: the measured cars wrote no CMS trip rows
  in either arm (a separate, pre-existing defect).

### Faults and OBD-II details

**Events without a trouble code** (for example `filter_replacement`, `low_battery`, `oil_life_low`,
`tire_tread_low`, `washer_fluid_low`) surface in both MQTT Direct and FWE modes through catalog
thresholds. The simulator puts `dtc_codes_active` or a matching signal value into the telemetry, and the
`MaintenanceProcessor` checks it against the catalog's thresholds and writes `maintenance-alerts` rows.

**Events with a trouble code** (for example `maintenance.brake_system_fault` → C1234,
`maintenance.transmission_failure` → P0700, `maintenance.engine_misfire_severe` → P0300) surface through
the UDS-DTC path, in FWE mode only:

1. **Selection.** When you pick a fault event in the Trip Simulator, `simulation_lambda` looks up its
   `dtc_code` in the event catalog. It passes the codes to the car as `UDS_DTC_MAP` (a fresh simulator
   task's environment variable) or as the trip intent's `uds_dtc_map` key (a warm car), and the car serves
   them on the bus for that trip.
2. **UDS polling.** The FWE agent sends UDS service 0x19 requests every 30 s to the simulated UDS
   responder (`uds_dtc_responder.py`).
3. **Upload.** FWE packs the reported codes into `Vehicle.ECU{n}.DTC_INFO` string signals (for example
   `Vehicle.ECU1.DTC_INFO` holds a JSON envelope with the codes).
4. **Flink.** `FWTelemetryProcessor` parses the envelope and emits one `record_kind="uds_dtc"` record per
   code. `MaintenanceProcessor`:
   - looks the code up to find the original `event_id` (for example C1234 → `maintenance.brake_system_fault`);
   - finds the `tripId`;
   - writes one `maintenance-alerts` row per code per trip;
   - writes both `maintenance-alerts` and `dtc-history` rows with `source="fwe-uds-dtc"`.
5. **Result.** The event appears in the `maintenance-alerts` table (with `alertType=event_id`, `tripId`,
   severity) and the `dtc-history` table (with `tripId`, the code and its status).

In MQTT Direct mode (`mode: "mqtt_direct"`, the default when `mode` is absent), a fault event with no
matching signal in `can_encoder.py` doesn't surface; seed it through the catalog thresholds or send it by
hand.

**The simulated OBD-II ECU**:

- **Responder** (`obd_responder.py`): a thread that takes functional requests on `0x18DB33F1` (FWE sends
  every OBD request there) and physical requests on `0x18DA10F1`, and answers on `0x18DAF110`, over 29-bit
  ISO-TP. It answers the PIDs for the car's powertrain (9 on hybrid cars, 8 on combustion, 4 on electric)
  and mode 03 with the car's active P codes.
- **PID table** (`obd_pids.py`): encodes mode 01 and mode 03 per J1979, mapping the source CAN signals to
  OBD parameters and units.
- **Signals**: every decoder manifest carries the default OBD block of 238 mode 01 signals
  (`deployment/config/obd/obd_default_block.json`). The simulated ECU answers 9 of them: coolant
  temperature, engine speed, speed, intake temperature, throttle position, fuel level, control module
  voltage, ambient air temperature and hybrid battery remaining. It also reports active trouble codes in
  J2012 form (for example `P0128`).
- **Codes**: mode 03 reads the codes the UDS responder holds (the car's saved faults plus the trip's
  codes) on every request, so injected and cleared faults show at once.

<!-- verify: grep -n "PidSpec(0x" services/simulation/obd_pids.py; grep -n "18DB33F1\|18DAF110" services/simulation/obd_responder.py -->

**Live checks** for the OBD ECU:

- The OBD ECU is detected on CAN ID `0x18DAF110` only (no 11-bit or extra ECU).
- OBD rows arrive within 2 minutes of a campaign start.
- Signal values track their source CAN messages, converted to OBD units, within one OBD step.
- ISO-TP sockets (`CMS/FweHost`) rise by 2 per agent and stay flat.

**Risk**: if a UDS responder answers on `0x7E8`–`0x7EF` within 1 s of FWE's 11-bit probe, FWE picks 11-bit
and OBD stays dead until the agent restarts. The fix is to restart the agent. The live checks confirm only
one OBD ECU (`0x18DAF110`) is detected.

### Authorization details

`lambda/simulation_lambda.py` checks every route before its handler runs, with one of these gates:

| Route | Method | Gate | Notes |
|-------|--------|------|-------|
| `/start` | POST | Per-VIN fleet scope | Caller must own every vehicle in `config.vehicles`. |
| `/stop/{simulationId}` | POST | Per-VIN fleet scope | Caller must own every vehicle in the simulation's config. |
| `/status/{simulationId}` | GET | Per-VIN fleet scope (read) | Viewers allowed. |
| `/list` | GET | Listing filter | All simulations for admins; the caller's fleets for operators and viewers. |
| `/agent/start` | POST | Per-VIN fleet scope | Caller must own the vehicle's fleet. |
| `/agent/stop` | POST | With `vehicleId`: per-VIN fleet scope, write (viewers refused; `connected-services` callers on an allowed fleet admitted). Without it: admin only | Stops one car's agent, or every task in the cluster. |
| `/agent/status` | GET | Authenticated | Any caller with a group (driver and groupless tokens get 403). Admins, operators and viewers see running agents across every fleet; `connected-services` (CS portal token) sees only its fleets. |
| `/agent/logs/{vin}` | GET | Per-VIN fleet scope (read) | Viewers allowed. |
| `/campaigns` | GET | Listing filter | All for admins; the caller's fleets otherwise. |
| `/drivers` | GET | Listing filter | All for admins; the caller's fleets otherwise. |
| `/presets` | GET | Authenticated | Any signed-in caller. |
| `/discover-iot-endpoint` | GET | Authenticated | Any signed-in caller. |
| `/vehicle/{vehicleId}/faults` | PUT, GET | Per-VIN fleet scope | Viewers refused on writes. |
| `/realistic-bus` | GET, PUT | Admin only (`_authorize_admin_only`, before any read) | Everyone else gets 403 (`reason` `requires_platform_admin`, or `driver_self_denied` for driver tokens) and nothing is read. |

<!-- verify: grep -n 'path.endswith\|in path and' services/simulation/lambda/simulation_lambda.py | head -20 -->

**Identity.** `_extract_caller(event)` reads the Cognito JWT claims:

```python
claims = {
    'cognito:groups': 'platform-admin,fleet-operator',  # comma-separated role list
    'custom:fleetIds': 'fleet-A,fleet-B',               # comma-separated fleet IDs (operator/viewer only)
    'custom:driverId': 'driver-123',                     # present for driver tokens (mobile app)
    'email': 'operator@example.com'
}
```

- `platform-admin` in `cognito:groups`: admin, full access, no fleet filtering.
- `fleet-operator`: limited to `custom:fleetIds`; can write.
- `fleet-viewer` (without `fleet-operator`): limited to `custom:fleetIds`; read-only.
- `fleet-guest`: limited, read-only (a placeholder for now).
- `custom:driverId` present (any group): a driver token; refused on every route.
- Empty `cognito:groups`: treated as unauthenticated (403), never promoted to admin. This matches the
  main API (`modules/cms_ui/source/handlers/main_api/index.py`).

**Per-VIN fleet check.** Routes for specific vehicles look up each VIN's fleet in the
`FLEET_ENROLLMENT_TABLE_NAME` table through its `vehicleId-index` GSI, using
`resolve_vins_to_fleets(vehicle_ids)` from `_lib/fleet_membership.py`. It returns `{vehicleId: fleetId}`
for the vehicles it finds.

```
IF caller is platform-admin:
    ADMIT (no fleet check needed)
IF caller is driver-self:
    DENY with 403
IF caller has no custom:fleetIds:
    DENY with 403
IF (for write routes) caller is fleet-viewer:
    DENY with 403 (viewers are read-only)
FOR each VIN in the request:
    IF VIN cannot be resolved to a fleet (404):
        DENY with 404 "Unknown VIN"
    IF resolved fleet NOT in caller's custom:fleetIds:
        DENY with 403 "Caller not authorized for fleet of VIN(s): [...]"
ADMIT request
```

Listing routes (`/list`, `/campaigns`, `/drivers`) run the same check but filter the results instead of
returning 403. Admins get everything.

**Setting up a new caller**:

1. Create a user in the CMS Cognito user pool (`cms-{stage}-ui-users`) with:
   - `email` or `preferred_username`;
   - `custom:fleetIds` set to the comma-separated fleet IDs the caller owns (for example `fleet-A,fleet-B`);
   - a group: `platform-admin` (full access), `fleet-operator` (start, stop and write within its fleets)
     or `fleet-viewer` (read-only within its fleets).
2. No IAM change is needed per caller. The simulation Lambda's role in
   `deployment/stacks/simulation_stack.py` already has `dynamodb:Query` on the `vehicleId-index` GSI of the
   fleet-enrollment table, and the grant covers the table, not users.
3. Check the deployment:

   ```bash
   # The FLEET_ENROLLMENT_TABLE_NAME env var is set
   aws lambda get-function-configuration \
     --function-name cms-<stage>-simulation-SimulationApiFunction-<hash> \
     --region <region> --query 'Environment.Variables' | grep FLEET_ENROLLMENT_TABLE_NAME

   # The IAM grant shows Query on vehicleId-index
   aws iam get-role-policy \
     --role-name cms-<stage>-simulation-SimulationApiServiceRole<hash> \
     --policy-name SimulationApiServiceRoleDefaultPolicy<hash> \
     --query 'RolePolicy.PolicyDocument' | jq '.Statement[] | select(.Action[] == "dynamodb:Query")'
   ```

**Shared library.** The Lambda bundles a copy of `services/connectors/oem1/_lib/fleet_membership.py`,
made by `_bundle_sim_lambda()` in `deployment/stacks/simulation_stack.py` at synth time, so the
connector's `_lib/` stays the one source. The Lambda uses:

- `resolve_vins_to_fleets(vehicle_ids, ddb_client=None, table_name=None) -> dict[str, str]`: queries the
  `vehicleId-index` GSI to map vehicles to fleets.
- `classify_driver_self(claims, driver_self_enabled=True) -> tuple[bool, str]`: spots driver tokens by
  their `custom:driverId` claim.

**Tests that guard this** (`lambda/test_simulation_lambda.py`):

- `TestAuthzSourceInvariants.test_no_fail_open_invariant` scans the Lambda source, ignoring comments:
  `is_admin = 'platform-admin' in user_groups` must appear, and `or not user_groups` (the old fail-open
  that made an empty token an admin) must not.
- `TestAuthzSourceInvariants.test_route_coverage_invariant` checks that every route branch in the handler
  calls an `_authorize_*` gate within 10 lines.
- Per-route driver-token tests (names containing `driver_self`) check that driver tokens get 403.

Run them before you change any authorization code:

```bash
cd services/simulation/lambda && python3 -m pytest test_simulation_lambda.py -k "TestAuthzSourceInvariants or driver_self" -v
```

**Why `_OPERATOR_GROUPS` has two members.** The simulation Lambda sets
`_OPERATOR_GROUPS = {'platform-admin', 'fleet-operator'}`; both need `custom:fleetIds` unless admin.
`fleet-viewer` stays separate and read-only. The main API includes `fleet-viewer` in its
`_OPERATOR_GROUPS`. The simulation routes either start and stop compute or list things, so none gains
from a mixed viewer-operator token, and the smaller set is stricter.

## License

Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
SPDX-License-Identifier: Apache-2.0
