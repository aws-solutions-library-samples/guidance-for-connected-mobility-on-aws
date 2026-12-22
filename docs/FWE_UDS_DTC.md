# FWE UDS-DTC — Two Paths to `cms-<stage>-storage-dtc-history`

> **Audience:** engineers debugging DTC rows, adding new DTC codes, or
> porting this setup to a fresh environment. Read the **Quick
> reference** table first, then jump to the path you care about.

## TL;DR

The CMS platform has **two independent paths** that write rows
to `cms-<stage>-storage-dtc-history`. Both coexist; both are expected
to fire for realistic maintenance scenarios. Rows are distinguished
by the `source` attribute:

| `source` value                   | Path                                          | When it fires                                                                           | Latency                                 |
| -------------------------------- | --------------------------------------------- | --------------------------------------------------------------------------------------- | --------------------------------------- |
| `fwe-uds-dtc`                    | **Authentic** — FWE → UDS 0x19 → protobuf     | FWE agent fires DTC_QUERY every 30s while a UDS campaign is active for the vehicle      | ~30s after sim starts, then every 30s   |
| `flink-maintenance-processor`    | **Threshold-based** — signal rule match       | Simulator emits a signal value that crosses a threshold in the event catalog            | ~1-10s after threshold breach           |
| `sovd`                           | **Observed** — SOVD scan of the ECU           | Operator runs a `read_dtcs` command; the ONLY producer that records which ECU a fault is on | Immediate, on demand                    |
| `force_event.py`                 | **Legacy manual** — backfills only            | `force_event.py` now injects via `PUT /faults` (see below). This `source` value appears only on rows written before 2026-09-30, or via `--backfill-direct-ddb` | Immediate                               |
| _(missing)_                      | **Legacy** — historical seed data             | From `historical_data_injector.py` (deprecated) or older Flink writes pre-dating the    | One-time, at env seed                   |
|                                  |                                               | `source` attribute                                                                      |                                         |

Downstream consumers (CMS vehicle health, operator UI, maintenance
alerts dashboard) read **all** rows regardless of `source`. The tag
exists for debugging/provenance only — "where did this specific row
come from?" — and for audit when a DTC appears in the UI.

A separate, lake-only path: campaigns with `collectionScheme.diagnosticsMode: SEND_ACTIVE_DTCS` collect OBD-II mode 03
codes into the sample lake table `active_dtc_snapshots`, never into `dtc-history` (see `docs/deployment-reference.md` § FWE
sample lake and `docs/migrating-from-fleetwise.md` § Concept map (the Include active DTCs row) and § Campaign creation refusals). On CMS's simulated cars the OBD ECU
reports the car's active P-codes from the same fault state the UDS responder serves; body, chassis and network codes
stay UDS-only. `signalsToFetch` entries can also run `DTC_QUERY` on a condition (`conditionBased`) instead of a
period, once `condition_based_fetch` is on (on staging since 2026-12-09). Active DTCs were live-verified on staging
2026-12-08 and condition-based DTC queries 2026-12-09.

**Path 1 unified output (as of 2026-06-16):** Both `maintenance-alerts` and `dtc-history` rows are produced from the FWE-UDS path with `source="fwe-uds-dtc"`. The `maintenance-alerts` row carries `alertType=eventId` (e.g., `maintenance.brake_system_fault`), `eventId`, and the `dtcCode` field for reference. This provides a unified event namespace across both paths (Path 1 FWE-UDS and Path 2 threshold-based).

---

## Path 1 — Authentic UDS-DTC (`source=fwe-uds-dtc`)

This path exercises the full AWS IoT FleetWise Edge (FWE) UDS-DTC
pipeline, end-to-end: real ISO 14229-1 0x19 PDUs on a virtual CAN
bus, answered by a Python responder, shipped via MQTT/Kafka/Flink
to DynamoDB.

### Flow diagram

```text
┌────────────────────────────────────────────────────────────────────┐
│ Trip Simulator UI (React)                                          │
│   maintenance.brake_system_fault   +   Source=FWE Agent            │
│                            │                                       │
│                            ▼  POST to /simulation/start            │
│ ┌───────────────────────────────────────────────────────────────┐  │
│ │ cms-<stage>-simulation-api Lambda                              │ │
│ │  _start() → _build_uds_dtc_map() reads event catalog dtc_codes │ │
│ │         → _ensure_uds_campaign() writes:                       │ │
│ │           cms-<stage>-campaigns: "uds-dtc-<vin[:12]>-<sim_id>" │ │
│ │           with signalsToFetch=[{901, DTC_QUERY, [1,2,-1]}]     │ │
│ │         → single car: trip intent uds_dtc_map={"ECU1":[..]}    │ │
│ │           (the agent's sidecar serves it for the trip)         │ │
│ │         → multi-car / force option: ECS RunTask fwe-simulator  │ │
│ │           env: UDS_DTC_MAP={"ECU1":["C1234"]}                  │ │
│ └───────────────────────────────────────────────────────────────┘  │
│                            │                                       │
│                            ▼                                       │
│ ┌───────────────────────────────────────────────────────────────┐  │
│ │ ECS cluster cms-<stage>-simulation  (ASG with can-isotp.ko)   │ │
│ │                                                                │ │
│ │  ┌──────────────────────┐      ┌────────────────────────────┐  │
│ │  │ cms-<stage>-fwe-     │      │ cms-<stage>-fwe-agent task │ │
│ │  │ simulator task       │      │ (persistent, 1 task/fleet) │ │
│ │  │                      │      │                            │ │
│ │  │ realtime_telemetry_  │      │ /usr/bin/aws-iot-          │ │
│ │  │ simulator.py         │      │ fleetwise-edge --with-     │ │
│ │  │ atexit-spawns:       │      │ uds-dtc-example            │ │
│ │  │ uds_dtc_responder.py │      │                            │ │
│ │  │                      │      │  exampleUDSInterface: 9    │ │
│ │  │ python-isotp server  │      │  ECUs, CAN IDs 0x7E0-0x7E7 │ │
│ │  │ on vcan0/vcan1       │      │  + 0x18DA09F1 for ECU9     │ │
│ │  │                      │      │                            │ │
│ │  │ Listens 0x7E0 (ECU1) │◄─────│  DTC_QUERY fires every 30s │ │
│ │  │ answers 0x7E8        │─────►│  on CAN ID 0x7E0:          │ │
│ │  │  59 02 FF 52 34 00 09│      │  "19 02 08" (readDTCByMask,│ │
│ │  │                      │      │  confirmed|pending|current)│ │
│ │  └──────────────────────┘      └────────────┬───────────────┘  │
│ └─────────────────────────────────────────────┼──────────────────┘
│                                               │ MQTT publish to   │
│                                               ▼ cms/fleetwise/    │
│                                                 vehicles/<vin>/   │
│                                                 signals           │
│ ┌───────────────────────────────────────────────────────────────┐  │
│ │ AWS IoT Core                                                   │ │
│ │  Topic rule fw_prod_iot_msk_rule:                              │ │
│ │    SELECT encode(*, 'base64') AS data,                         │ │
│ │           topic(4)           AS vehicleId,                     │ │
│ │           timestamp()        AS ts                             │ │
│ │    FROM 'cms/fleetwise/vehicles/+/signals'                     │ │
│ │  Kafka action → fw-telemetry-raw                               │ │
│ └──────────────────────────────┬────────────────────────────────┘  │
│                                │                                   │
│ ┌──────────────────────────────▼────────────────────────────────┐  │
│ │ MSK cluster: topic fw-telemetry-raw                            │ │
│ │  Payload = base64-encoded protobuf VehicleData:                │ │
│ │   campaign_sync_id = "uds-dtc-<vin[:12]>-<sim_id>"             │ │
│ │   decoder_sync_id  = "<model ref>@<12 hex>"                    │ │
│ │   captured_signals = [{signal_id:901, string_value:"<JSON>"}]  │ │
│ └──────────────────────────────┬────────────────────────────────┘  │
│                                │                                   │
│ ┌──────────────────────────────▼────────────────────────────────┐  │
│ │ Kinesis Data Analytics for Apache Flink                        │ │
│ │  cms-<stage>-flink-fw-telemetry-processor                      │ │
│ │   ↓ FWTelemetryProcessor.java                                  │ │
│ │   1. decode protobuf (base64→bytes→VehicleData)                │ │
│ │   2. lookup signalNames[901] → "Vehicle.ECU1.DTC_INFO"         │ │
│ │      (from cms-<stage>-decoder-manifest DDB)                   │ │
│ │   3. case STRING_VALUE + name.endsWith(".DTC_INFO"):           │ │
│ │      → handleUdsDtcInfo(raw JSON)                              │ │
│ │   4. parse DetectedDTCs → for each dtc:                        │ │
│ │      → decodeDtcFromHex("523400") → "C1234"                    │ │
│ │      → severity from DTC_SEVERITY_CACHE (event catalog)        │ │
│ │   5. dedup by (vehicleId, code), then storeUdsDtc()            │ │
│ └──────────────────────────────┬────────────────────────────────┘  │
│                                │                                   │
│ ┌──────────────────────────────▼────────────────────────────────┐  │
│ │ DDB cms-<stage>-storage-dtc-history                            │ │
│ │   { vehicleId: VEH-0025, timestamp: ...,                       │ │
│ │     code: "C1234", severity: "CRITICAL",                       │ │
│ │     source: "fwe-uds-dtc",                                     │ │
│ │     triggerEventId: "uds-dtc-1HGBH41JXMN0-5d298e0b", ... }     │ │
│ └───────────────────────────────────────────────────────────────┘  │
└────────────────────────────────────────────────────────────────────┘
```

### Components owned by Path 1

| Component                                                                                 | Owns                                                                                    |
| ----------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------- |
| `services/simulation/Dockerfile.fwe`                                                      | FWE agent binary (v1.3.5) built with `--with-uds-dtc-example` (plus remote commands, LKS, custom functions, store and forward, SOME/IP) + 7 patches (3 `sed`, 4 `git apply`; `fwe_patches/README.md`), each with a counting build check <!-- verify: grep -n '^| [1-7] |' services/simulation/fwe_patches/README.md; grep -n '^RUN git apply' services/simulation/Dockerfile.fwe --> |
| `services/simulation/uds_dtc_responder.py`                                                | Python UDS responder (python-can + python-isotp). 9-ECU support.                        |
| `services/simulation/realtime_telemetry_simulator.py`                                     | Spawns the responder as a subprocess at module-load time                                |
| `services/simulation/lambda/simulation_lambda.py`                                         | Builds `UDS_DTC_MAP`, creates ephemeral campaign, launches tasks                        |
| `deployment/stacks/simulation_stack.py`                                                   | JQ transform injects `exampleUDSInterface` into FWE static config; ASG builds can-isotp |
| `deployment/scripts/generate_decoder_manifest.py`                                         | Builds one model's decoder manifest from its `DECODER#<ref>#1` rows (CAN rows + 9 UDS signals + DDB custom-decoding rows) and publishes it; `make publish-model-manifests` runs it for every model. See `docs/deployment-reference.md` ("FWE decoder manifests are per model and versioned"). |
| `deployment/stacks/flink_stack.py`                                                        | Its decoder-manifest operator role (`DecoderManifestOperatorRoleArn` output) reads and writes `fwe-manifests/*` in the jar bucket, where the generator uploads each build content-addressed. No manifest binary is committed or deployed by the stack. |
| `deployment/scripts/signal_catalog_seed.json`                                             | 9 `diagnostics` group entries for the signal catalog                                    |
| `modules/flink/.../CampaignSyncProcessor.java`                                            | Reads `signalsToFetch` from DDB, emits `FetchInformation` protobuf to FWE               |
| `modules/flink/.../FWTelemetryProcessor.java`                                             | STRING signal handling, DTC hex→J2012 decode, emits uds_dtc synthetic records           |
| `modules/flink/.../MaintenanceProcessor.java`                                             | Consumes uds_dtc events, reverse-looks up event_id, writes `maintenance-alerts` + `dtc-history` rows with source="fwe-uds-dtc" |

### UPSERT model (v0.2.7+)

As of v0.2.7, processor-sourced DTC rows (all source tags) follow a dedup pattern: **one ACTIVE row per
`(vehicleId, code)`**. On each detection, the processor queries the `active-code-index` sparse GSI
keyed `(vehicleId, activeCode)` to find an existing ACTIVE row:
- **Found**: UpdateItem on the existing row, incrementing `lastSeenAt = now`, `occurrenceCount++`
- **Not found**: PutItem a fresh row with `firstSeenAt = lastSeenAt = now`, `occurrenceCount = 1`

Sparse GSI semantics: items without `activeCode` (CLEARED rows, legacy rows) are not indexed.
Clear operations REMOVE the `activeCode` attribute so the row drops out of the GSI.

See `modules/flink/README.md` § "DTC dedup" for the full model and backfill runbook
(`docs/runbooks/dtc-dedup-backfill.md`).

### Five places that all must agree

Any mismatch between these causes silent data loss on Path 1:

1. **Signal IDs 901-909.** Hardcoded in `generate_decoder_manifest.py`
   (`UDS_SIGNAL_IDS`), `signal_catalog_seed.json` (`signal_id`
   column), `simulation_lambda.py` (`_ECU_SIGNAL_ID`). Must match.
2. **Fully-qualified names `Vehicle.ECU1.DTC_INFO`..`Vehicle.ECU9.DTC_INFO`.**
   - Referenced in every model's decoder manifest build (`fwe-manifests/<ref>/<hash>.bin`), where
     `generate_decoder_manifest.py` adds them from `UDS_ECU_FQNS`
     (`CustomDecodingSignal.custom_decoding_id` AND
     `CustomDecodingSignal.name`).
   - Mirrored in `cms-<stage>-decoder-manifest` DDB (so the Flink app
     can resolve signal_id → FQN).
   - Baked into the FWE binary's `mSignalNames` compile-time constant
     (patch 2 in `Dockerfile.fwe`, a `sed` edit with a counting build check).
3. **ECU CAN IDs.** Request/response pairs 0x7E0/0x7E8 through
     0x7E7/0x7EF for ECU1-8, extended 0x18DA09F1/0x18DAF109 for ECU9.
     Declared in `simulation_stack.py` JQ block (FWE-side) and
     `simulation_lambda.py`'s `_ECU_BY_NUMBER` (responder-side).
4. **DTC code hex encoding** (ISO 14229-1 Annex D).
   `uds_dtc_responder.py::encode_dtc` and
   `FWTelemetryProcessor::decodeDtcFromHex` are inverses. Changes to
   one must mirror the other.
5. **`source="fwe-uds-dtc"`** tag on DDB rows. Any future Path in the
   same codebase must pick a different tag to stay disambiguable.

## Parked Vehicle — Injection and Clearing

As of 2026-08-05, a parked vehicle (one running an FWE agent with no active trip) can be injected with DTCs on demand and can clear them, independent of any Trip Simulator run. This is the level-triggered fault injection path, implemented via `/api/simulation/vehicle/{vehicleId}/faults`.

### Setting Faults on a Parked Vehicle

**Endpoint**: `PUT /api/simulation/vehicle/{vehicleId}/faults`

**Request body**:
```json
{
  "maintenance_scenarios": [
    "maintenance.catalyst_efficiency_low",
    "maintenance.brake_system_fault"
  ]
}
```

**Response (200 OK)**:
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

**Response when the vehicle's sidecar hasn't heartbeated recently (200 OK)**: `faultState` is still written, but
the `vehicle-ecu` sidecar puts it on the bus only at its next idle tick, so no time is promised. That is the case
when the agent is stopped, and also during a trip or charge stop (the sidecar neither heartbeats nor reconciles
`faultState` until the trip ends):
```json
{
  "success": true,
  "ecus": {"1": {"req": "0x7E0", "resp": "0x7E8", "dtcs": ["C0460"]}},
  "appliesWithinSeconds": null,
  "pending": "no-recent-heartbeat",
  "pendingMessage": "Saved. No heartbeat from this vehicle's sidecar in the last 3 min (its FleetWise agent is stopped, or the car is on a trip). The fault goes on the bus at the sidecar's next idle tick, after the trip ends or an agent starts, and then reports within ~160 s.",
  "clearGuidance": "..."
}
```
"Recent" means the vehicle row has `connectionStatus = connected` and its freshest stamp (`lastSeenAt`,
`lastConnectedAt`, `lastConnected`) is at most 180 s old: the same window and rule as main_api's `connection_status`
(pinned by tests), but read from the DynamoDB row only. main_api also merges the Redis meta hash, which Flink
refreshes on every FleetWise check-in, so mid-trip the vehicle page can say connected while this route says pending.
Caveat: in the first ~3 min of a trip the heartbeat is still fresh, so the route still promises ~160 s, although the
sidecar won't read `faultState` until the trip ends. The Simulation tab's DTC table shows the
pending message instead of "The bus will report within ~Ns". Background: CMS issue
`issues/2026-10-30-uds-dtc-path/` (four demo seeds waited on a car whose agent a host reboot had stopped).

**What happens**:
1. Lambda validates event IDs against the event catalog (`dtc_code` column) and resolves them to ECU assignments via the DTC prefix derivation (see § *DTC derivation from prefix* below).
2. For each event, an ISO-TP request is built (e.g., `P0420` → ECU2, req `0x7E1`, resp `0x7E9`).
3. The `faultState` attribute is written to the vehicle's DDB record:
   ```json
   {
     "ecus": {"2": {"req": "0x7E1", "resp": "0x7E9", "dtcs": ["P0420"]}},
     "eventIds": ["maintenance.catalyst_efficiency_low"],
     "setAt": "2026-08-05T14:31:07.221Z",
     "setBy": "operator-email@example.com",
     "requestId": "uuid4[:8]"
   }
   ```
4. On the next idle tick (~9–10 s later), the presence loop reads `faultState` and reconciles the UDS responder: if the map differs from the current responder's state, the old responder is terminated and a new one is spawned with the updated map. If no responder is running, one is spawned immediately.
5. FWE's standing `uds-dtc-polling-<vin>` campaign fires `DTC_QUERY` on the ECUs every ~30 s.
6. End-to-end latency: ~70-160 s. FWE polls the 9 ECUs in turn and each silent ECU costs a 10 s ISO-TP timeout, so
   one ECU is revisited every ~103-110 s (measured 2026-10-29); the row lands after the idle tick, that wait,
   FWE batching (30 s) and Flink.
7. A `source=fwe-uds-dtc` row with `status=ACTIVE` appears in `cms-<stage>-storage-dtc-history`.

**Preconditions**:
- The vehicle must have a **standing campaign** `uds-dtc-polling-<vin>` in `RUNNING` status. Assign it from the Vehicles → Campaigns tab using the template `uds-dtc-polling`. Without it, `PUT /faults` returns `409` with a message naming the Campaigns tab.
- The vehicle must be FWE-class (not MQTT-Direct / cloud-telemetry). MQTT-Direct vehicles get `400` because they have no CAN bus.

**`appliesWithinSeconds` derivation** (2026-08-05; poll cycle added 2026-10-30):
Derived from the vehicle's standing campaign, not hardcoded: idle tick (10 s) + poll cycle + `collectionScheme.periodMs`
+ pipeline allowance (10 s), where poll cycle = `signalsToFetch[0].executionFrequencyMs` + one ISO-TP timeout (10 s)
per other entry in `signalsToFetch` (one entry per ECU). For the template `uds-dtc-polling` (9 entries at 30 000 ms,
period 30 000 ms): 10 + (30 + 8 × 10) + 30 + 10 = 160 s. A campaign whose cadence fields can't be read gets the
same 160 s as the fallback.

### Clearing Faults — Two-Step Sequence (Order Matters)

Clearing a fault has two independent halves, and **the order is load-bearing**:

1. **Bus-side clear** (this spec owns) — `PUT /api/simulation/vehicle/{vehicleId}/faults` with an empty list or reduced list to stop the ECU answering:
   ```bash
   PUT /api/simulation/vehicle/MRDN0000000000014/faults
   {"maintenance_scenarios": []}  # empty = clear all
   ```
   Response: `{"success": true, "cleared": true}`
   
   The `faultState` attribute is **removed** from the vehicle record. On the next idle tick, the reconciler terminates the responder. FWE stops receiving `0x59 02` responses, so it stops reporting the code. The `dtc-history` row's `occurrenceCount` stops advancing.

2. **Record-side clear** (operator-owned) — Wait `appliesWithinSeconds` (~160 s for the template) for the ECU to stop reporting, then use the UI "Mark Cleared" button:
   ```
   PATCH /api/v1/vehicles/{vehicleId}/dtcs/{dtcId}
   Body: {"status": "CLEARED"}
   ```
   This sets `clearedDate` and `clearedBy`, and removes `activeCode` (which demotes the row from the `active-code-index` GSI so it's not picked up by dedup queries). It also sets the vehicle's open maintenance alerts of that code (`OPEN`/`SCHEDULED`/`IN_PROGRESS`, raised at or before the clear) to `COMPLETED`, and the response carries `alertsCompleted` (see `docs/deployment-reference.md` § Simulation & DTC Injection, point 7). A code that resurrects later raises a new alert, which stays open.

**Why the order matters** — the resurrection failure mode:
If you `PATCH` the row to `CLEARED` **while the ECU is still reporting the code**, the next FWE poll (within 30 s) will produce a new `DTC_QUERY` → `0x59 02` response → a brand-new ACTIVE row with the same code. The dedup logic queries `active-code-index` (which the cleared row left), finds no match, and inserts a fresh row. The row appears to "resurrect" within one poll interval.

**Correct**: bus-clear first (responder gone, ECU stops reporting) → wait one poll cycle (`appliesWithinSeconds`, ~160 s) → then mark cleared.

**Wrong**: mark cleared first (removes `activeCode` from the index) → FWE still gets the response → new ACTIVE row appears within 30 s.

`appliesWithinSeconds` in the PUT response is there to guide this sequence: "wait this long, then clear the UI row."

### Getting Current Fault State

**Endpoint**: `GET /api/simulation/vehicle/{vehicleId}/faults`

**Response (200 OK)**:
```json
{
  "faultState": {
    "ecus": {"2": {"req": "0x7E1", "resp": "0x7E9", "dtcs": ["P0420"]}},
    "eventIds": ["maintenance.catalyst_efficiency_low"],
    "setAt": "2026-08-05T14:31:07.221Z",
    "setBy": "operator-email@example.com"
  },
  "agentRunning": true,
  "campaignRunning": true,
  "injectable": [
    {"eventId": "maintenance.catalyst_efficiency_low", "dtcCode": "P0420", "ecu": 2, "description": "Catalyst efficiency low"},
    {"eventId": "maintenance.brake_system_fault", "dtcCode": "C0035", "ecu": 1, "description": "Brake system fault"},
    ... (35 total, excluding 2 non-encodable synthetic codes B0001_FIRE and U3000_CRASH)
  ]
}
```

The `injectable` set is the authoritative list of DTCs the operator can currently set — it excludes codes that fail ISO-TP encoding and derives the ECU from the SAE prefix (see below).

### DTC Derivation from Prefix

As of 2026-08-05, the ECU for a DTC is **derived from its SAE prefix**, eliminating the need to maintain an exhaustive ECU-per-code mapping:

| Prefix | Default ECU | Meaning |
|--------|------------|---------|
| `C` | ECU1 | Chassis |
| `P` | ECU2 | Powertrain |
| `U` | ECU5 | Network / comms |
| `B` | ECU9 | Body |

**Exceptions** (8 codes with non-prefix-matching subsystems):

| Code | ECU | Reason |
|------|-----|--------|
| `P0700` | ECU3 | Transmission (not engine) |
| `P0606` | ECU4 | Module faults |
| `P0607` | ECU4 | Module faults |
| `P0A80` | ECU6 | Battery / HV system |
| `P0562` | ECU7 | 12V battery |
| `P0620` | ECU7 | Generator (paired with P0562) |
| `P0442` | ECU8 | Evaporative system |
| `P205B` | ECU8 | Aftertreatment (paired with P0442) |

**Encodability gate**: Only codes that pass `uds_dtc_responder.encode_dtc()` are injectable. Two codes in the event catalog are **not injectable** because they fail encoding (they are synthetic 10-character codes, not the standard 5-character format):
- `B0001_FIRE` (synthetic airbag fire code)
- `U3000_CRASH` (synthetic crash code)

A `PUT /faults` naming either code returns `400` with the message *"synthetic code, not UDS-encodable"*. These codes remain reachable through the threshold path (Path 2), which needs no CAN encoding.

### Fault State Survives Agent Restart

If the `fwe-agent` task is restarted while a fault is set, the new agent's presence loop reads `faultState` from DDB on its first idle tick and reconciles the responder to the persisted state — without any operator action. The fault is automatically re-established on the bus.

### Ephemeral campaign pattern (Trip Simulator)

Each sim start creates a new row in `cms-<stage>-campaigns`:

- `campaignId = "uds-dtc-<vin[:12]>-<sim_id>"`
- `targetArn = "vehicle:<vin>"`
- `status = "RUNNING"`
- `simulationId = <sim_id>` (tag for future cleanup)
- `signalsToFetch = [{signalId: 90N, functionName: "DTC_QUERY", params: [ecu_num, 2, -1], executionFrequencyMs: 30000}]`

This deliberately does NOT modify any user-managed telemetry campaign.
`CampaignSyncProcessor` picks it up on its next tick and publishes the
collection scheme to the FWE agent. On sim stop, the campaign row is
currently not cleaned up — left behind for debugging.

### Reusable template (`uds-dtc-polling`)

Operators who want UDS-DTC polling on a vehicle *outside* of a Trip
Simulator run can use the reusable template seeded by
`deployment/scripts/seed_uds_dtc_template.py`. This creates a row with
`campaignId="uds-dtc-polling"`, `targetArn="template"` in the
`cms-<stage>-campaigns` table. The template carries the same 9
`signalsToFetch` entries as the ephemeral pattern above, but for all 9
ECUs (not just the ones the simulator expects to fault).

**From the UI:**

1. Navigate to **Vehicles → &lt;vehicle&gt; → Campaigns** tab
2. Click **Assign Campaign**
3. The **Campaign template** dropdown now includes `uds-dtc-polling`
4. Select it → Assign → a new row `uds-dtc-polling-<vin>` is written to
   `cms-<stage>-campaigns` with `targetArn="vehicle:<vin>"`,
   `status="RUNNING"`, and the full `signalsToFetch` copied from the
   template.
5. `CampaignSyncProcessor` delivers it to the vehicle's FWE agent on
   its next sync tick. FWE starts firing `DTC_QUERY` on all 9 ECUs
   every 30s.

**Prerequisite:** the vehicle must have a running FWE agent with the
`exampleUDSInterface` static config and a UDS responder reachable on
its vcan bus. In the demo environment this means the vehicle's
`fwe-agent` ECS task must be running: its `vehicle-ecu` sidecar spawns
`uds_dtc_responder.py` (for the vehicle's `faultState`, and for a trip's
codes while that trip drives; a multi-car or force-option run's
`fwe-simulator` task spawns its own). Assigning the template
to a vehicle with no FWE agent is a no-op — the campaign sits in
`RUNNING` state but no CAN traffic is ever generated.

**To seed into a fresh environment:**

```bash
DEPLOYMENT_STAGE=prod AWS_REGION=us-east-1 AWS_PROFILE=default \
    python3 deployment/scripts/seed_uds_dtc_template.py
```

Idempotent — re-running overwrites the existing template with the
current config, so it's safe to bake into a CI seeding pipeline.

**Template vs ephemeral — when each fires:**

| Scenario                                 | Ephemeral (sim)                           | Template (`uds-dtc-polling`)                  |
| ---------------------------------------- | ----------------------------------------- | --------------------------------------------- |
| Running a Trip Simulator scenario        | Created automatically on sim start        | Not used                                      |
| Enabling UDS-DTC on a long-lived vehicle | Not used                                  | Assigned manually (or via seed)               |
| Fleet-wide UDS-DTC policy                | N/A                                       | Assigned to all vehicles via fleet assignment |
| Signals fetched                          | Only ECUs relevant to the chosen scenario | All 9 ECUs                                    |
| Cleanup                                  | Left behind after sim stops (followup)    | Stays until operator unassigns                |

Both paths produce identical `source=fwe-uds-dtc` rows in
`cms-<stage>-storage-dtc-history`; consumers don't distinguish.

---

## Path 2 — Threshold-based (`source=flink-maintenance-processor`)

This is the original DTC-creation path. It fires when a normal signal
value (speed, coolant_temp, oil_pressure, etc.) crosses a threshold
defined in the event catalog.

### Flow diagram

```text
Simulator emits signal (e.g., coolant_temp=221°F)
  ↓ protobuf → MQTT → IoT rule → Kafka fw-telemetry-raw
  ↓
FWTelemetryProcessor decodes, re-emits on cms-telemetry-preprocessed
  ↓
MaintenanceProcessor consumes cms-telemetry-preprocessed
  ↓ queries event catalog for matching rule (signal+threshold+duration)
  ↓ on match, builds MaintenanceAlert
  ↓
  1. Writes maintenance-alerts row    (primary business output)
  2. Writes dtc-history row           (derived, for vehicle health)
     → source="flink-maintenance-processor"
     → triggerEventId=<maintenance event_id>
```

### Key differences vs Path 1

| Aspect               | Path 1 (UDS)                          | Path 2 (threshold)                     |
| -------------------- | ------------------------------------- | -------------------------------------- |
| Trigger              | FWE DTC_QUERY timer (30s)             | Signal crosses threshold               |
| DTC code source      | Configured in `UDS_DTC_MAP` → responder → FWE | Event catalog `dtc_code` column |
| Authentic?           | Yes — real 0x19 PDUs on CAN           | No — skips CAN, derives from signals   |
| Requires FWE agent?  | Yes                                   | No — any data source works             |
| Latency              | 0-30s (next tick)                     | 1-10s (Flink checkpoint cadence)       |
| severity source      | Event catalog `severity_hint`         | Event catalog `severity_hint`          |

Both paths end up querying `cms-<stage>-event-catalog` for severity,
so a DTC code's severity level is consistent regardless of which path
wrote the row.

---

## Troubleshooting

### "DTC didn't appear in the UI after I started a sim"

1. **Check the CloudWatch alarm fired** — if the manifest was missing, the alarm `cms-<stage>-flink-campaign-sync-decoder-manifest-fetch-failed` (metric `CMS/FWE / DecoderManifestFetchFailed`) would be in ALARM state. Check:
   ```bash
   aws cloudwatch describe-alarms \
     --alarm-names "cms-<stage>-flink-campaign-sync-decoder-manifest-fetch-failed" \
     --region us-west-2 --query 'MetricAlarms[].{Name:AlarmName,State:StateValue}'
   ```
   If ALARM: the campaign-sync processor could not resolve a car's decoder manifest, so that car gets no new
   campaigns (there is no fallback manifest). Find the car and the reason in the processor's log:
   ```bash
   aws logs filter-log-events \
     --log-group-name /aws/kinesis-analytics/cms-<stage>-flink-campaign-sync-processor \
     --filter-pattern '"DecoderManifestFetchFailed"' --region us-west-2
   ```
   Each line reads `DecoderManifestFetchFailed vehicle=<vin> reason=<reason>`
   (`modules/flink/src/main/java/com/cms/telemetry/PerCarManifestResolver.java`):
   - `no model`, `unknown model <name>` or `model has no decoderManifestRef`: fix the car's `modelManifestName` or
     the model (it needs an ACTIVE version with a `decoderManifestRef`).
   - `<ref> not published`, `pointer has no s3Key`, `object missing: <key>` (also shown for a build that won't
     parse) or `object at <key> is <syncId>, pointer says <syncId>`: publish the model's manifest from
     `deployment/` with `make publish-model-manifests`, then check it with
     `.venv/bin/python scripts/generate_decoder_manifest.py --stage <stage> --region <region> --manifest <ref> --check-sync-id <syncId>`
     (`<syncId>` is the `syncId` on the model's `DECODER#<ref>#1` / `CURRENT_BUILD` item).
   - `read failed: <exception class>` (for example `read failed: ResourceNotFoundException`): a DynamoDB or S3 read
     failed; the next check-in retries it.

   After a fix, a car can keep skipping for up to 10 minutes while the resolver's vehicle and model caches expire.

   See [vehicle-models.md](vehicle-models.md) for the per-model flow.

2. **Check the ephemeral campaign was created.** DDB query:
   ```
   aws dynamodb get-item --table-name cms-<stage>-campaigns \
     --key '{"campaignId":{"S":"uds-dtc-<vin[:12]>-<sim_id>"}}'
   ```
   If missing, Lambda's `_build_uds_dtc_map` got zero DTCs for the
   scenario. Check the event catalog has `dtc_code` set for the
   maintenance event, and check the Lambda's IAM allows
   `dynamodb:Query` on `cms-<stage>-event-catalog`.

2. **Check FWE is firing DTC_QUERY.**
   ```
   aws logs filter-log-events --log-group-name /ecs/cms-<stage>/fwe-agent \
     --start-time <recent> \
     --filter-pattern '"DTC_QUERY" OR "Retrieved DTCs"'
   ```
   Expect to see `executeRequest` with the right ECU target address
   (0x01 for ECU1, etc.) every 30s. If you see `Timeout reading PDU from socket`
   repeatedly instead, the FWE-UDS responder is not running — inject a fault using
   `PUT /api/simulation/vehicle/{vehicleId}/faults` to spawn it.

3. **Check the responder is listening.** SSM to the fwe-simulator task
   container:
   ```
   ps ax | grep uds_dtc_responder
   candump -tz vcan0 | head -20   # should show 19 02 08 ... 59 02 FF ...
   ```

4. **Check the protobuf is reaching Kafka.** Enable a temporary debug
   IoT rule routing to S3 (`SELECT encode(*, 'base64') AS data FROM
   'cms/fleetwise/vehicles/+/signals'` → S3 action) to capture the
   raw payload. Decode the base64 bytes with the FWE protobuf schema
   to confirm `signal_id=901` with `string_value` populated.

5. **Check FWTelemetryProcessor is parsing STRING signals.**
   ```
   aws logs filter-log-events \
     --log-group-name /aws/kinesis-analytics/cms-<stage>-flink-fw-telemetry-processor \
     --filter-pattern '"UDS-DTC emitted" OR "handleUdsDtcInfo failed"'
   ```
   If no logs fire, the issue is likely in the signal name lookup. **Note:** The
   `cms-<stage>-decoder-manifest` DDB table does NOT contain rows for signals 901–909
   (the 9 UDS-DTC_INFO entries). Instead, `generate_decoder_manifest.py` adds those
   signals to every model's decoder manifest build (`fwe-manifests/<ref>/<hash>.bin` in
   the Flink jar bucket, named by the model's `CURRENT_BUILD` pointer), which is
   consumed by FWE and CampaignSyncProcessor. When the DDB table has no matching row
   for signal 901–909, FWTelemetryProcessor falls back to the ID-range check
   (`sigId >= 901 && sigId <= 909`) to identify and parse them. **Do NOT regenerate
   the DDB table to add the 9 ECU rows** — they are not supposed to be there, and the
   absence is correct. If the signal still doesn't parse, check:
   - The car's model has a published build that matches its rows: from `deployment/`,
     `.venv/bin/python scripts/generate_decoder_manifest.py --stage <stage> --region <region> --manifest <ref> --check-sync-id <syncId>`
     (`<syncId>` is the `syncId` on the model's `DECODER#<ref>#1` / `CURRENT_BUILD` item)
     exits 0 (read-only).
   - The build contains the CustomDecodingSignal entries for the 9 ECU rows: download the object the pointer's
     `s3Key` names and inspect it with `strings /tmp/manifest.bin | grep -i "DTC_INFO"`.
   - If it doesn't, or the model was never published, run `make publish-model-manifests`
     from `deployment/` (see [vehicle-models.md](vehicle-models.md)).

6. **Check the row was dedup-caught.** Detection dedup is now authoritative via the `active-code-index` GSI Query — there is no in-memory set to clear. A Flink app restart clears `DTC_SEVERITY_CACHE` and `TRIP_CACHE` (which are unrelated to dedup), but does NOT affect dedup behavior. If a duplicate row appears, it indicates a separate issue (e.g., multiple vehicles with the same vehicleId in the staging simulator); review the table directly.

### "I assigned `uds-dtc-polling` but no DTCs appear"

Common causes, in order of likelihood:

1. **The vehicle has no FWE agent running.** Assigning a campaign
   writes a DDB row, but FWE must be running on the vehicle to
   receive it. Check ECS: `aws ecs list-tasks --cluster
   cms-<stage>-simulation --region <region>` should show a
   `fwe-agent` task. If not, start one via `POST /simulation/agent/start` or
   start a Trip Simulator run — the assigned template will activate
   as soon as the agent connects.

2. **No UDS responder listening on vcan.** With a standing `uds-dtc-polling`
   campaign assigned but no responder running, FWE will fire `DTC_QUERY`
   requests but get ISO-TP timeouts. Visible in FWE logs as
   `ISOTPOverCANSenderReceiver: receivePDU timeout`. Solution: inject a fault
   using `PUT /api/simulation/vehicle/{vehicleId}/faults` with
   `maintenance_scenarios=[<event_id>]` (no trip run needed). This spawns the
   responder and begins answering queries. After clearing the fault, the
   responder is torn down but the campaign remains assigned and ready for
   future injections.

3. **CampaignSyncProcessor hasn't synced yet.** Runs every 60s.
   Check `aws logs tail /aws/kinesis-analytics/cms-<stage>-flink-
   campaign-sync-processor --since 2m` for "Campaign sync sent" lines
   mentioning `uds-dtc-polling-<vin>`.

4. **Using a non-UDS template.** Only `uds-dtc-polling` (or any
   template with `signalsToFetch` populated) drives DTC polling.
   Assigning `cms-fleet-gps-10s` or the safety templates won't
   generate DTCs — those are signal-collection templates only.
   See `deployment/scripts/seed_uds_dtc_template.py` to create more
   UDS-DTC templates if needed.

### "DTC appeared but shows `code: 523400` instead of `C1234`"

The `decodeDtcFromHex()` function in `FWTelemetryProcessor` failed. If
you're seeing the raw hex, the Flink app is likely running an older
JAR that predates this helper. Rebuild the Flink JAR and redeploy:

```
cd modules/flink && ./build.sh
make phase4   # redeploys cms-<stage>-flink with the fresh JAR
```

To confirm the currently-running JAR:

```
aws kinesisanalyticsv2 describe-application \
  --application-name cms-<stage>-flink-fw-telemetry-processor \
  --query 'ApplicationDetail.ApplicationConfigurationDescription.ApplicationCodeConfigurationDescription.CodeContentDescription.S3ApplicationCodeLocationDescription'
```

### Force a fresh emission (cache and DTC lifecycle)

**DTC dedup state:** Dedup is now GSI-based (`active-code-index` with one ACTIVE row per vehicleId|code|source). App restart does NOT affect dedup — the authoritative state lives in DynamoDB, not in-memory. Operators cannot "clear" dedup by restarting; dedup state persists until rows are explicitly CLEARED (cleared_date set, activeCode removed from GSI).

**In-memory caches cleared on restart:** A Flink app restart clears `DTC_SEVERITY_CACHE` and `TRIP_CACHE`, which are independent of dedup and may affect fresh-detection behavior (severity lookups and trip-boundary logic re-evaluate). To fully reset detection and cache state:

```
aws kinesisanalyticsv2 stop-application \
  --application-name cms-<stage>-flink-fw-telemetry-processor --force
# wait for READY status
aws kinesisanalyticsv2 start-application \
  --application-name cms-<stage>-flink-fw-telemetry-processor \
  --run-configuration '{"ApplicationRestoreConfiguration":{"ApplicationRestoreType":"RESTORE_FROM_LATEST_SNAPSHOT"}}'
```

### Where's the row that a manual DTC-emit tool wrote?

**Corrected 2026-09-30** by spec `2026-09-29-dtc-clear-and-injection-truth-model`
(task 5.1). This section previously said `force_event.py --emit-dtc` writes directly to
`cms-<stage>-storage-dtc-history`. It no longer does, and telling an operator to do that
is now the documented anti-pattern:

`force_event.py` injects through `PUT /api/simulation/vehicle/{vehicleId}/faults`, the
only sanctioned route. A row written straight to the table produces a DTC **the vehicle
has never heard of** — so no vehicle-side clear can ever clear it, and it becomes a
permanently stuck ACTIVE row. That is the class of row the spec was opened to fix, and
179 of them existed in staging when it started.

The direct-DDB path survives behind `--backfill-direct-ddb` for backfills and
migrations only. Rows carrying `source="force_event.py"` predate 2026-09-30 or came
through that flag.

See `docs/deployment-reference.md` § "Simulation & DTC Injection" for what a clear now means and
which routes are sanctioned.

---

## Adding a new ECU to Path 1

The pipeline supports 9 ECUs as delivered. To add ECU10+:

1. **Extend patch 2 (the `mSignalNames` `sed`)** in `services/simulation/Dockerfile.fwe`, and its count check (and the clause table in `services/simulation/tests/test_fwe_dockerfile.py`).
2. **Extend `exampleUDSInterface` JQ block** in `deployment/stacks/simulation_stack.py`. Pick unused CAN IDs (ideally use extended addressing 0x18DA0AF1/0x18DAF10A for ECU10).
3. **Extend `UDS_ECU_FQNS` and `UDS_SIGNAL_IDS`** in `deployment/scripts/generate_decoder_manifest.py`. 
4. **Rebuild and publish every model's manifest** with the per-model procedure in `docs/deployment-reference.md` ("FWE decoder manifests are per model and versioned"): from `deployment/`, `SKIP_PUBLISH_GUARD=1 make publish-model-manifests` (every ACTIVE model's build changes, so the publish guard would stop a plain run; the per-car move guard still runs), then `.venv/bin/python scripts/generate_decoder_manifest.py --stage <stage> --region <region> --manifest <ref> --check-sync-id <syncId>`
     (`<syncId>` is the `syncId` on the model's `DECODER#<ref>#1` / `CURRENT_BUILD` item) for each model. No manifest binary is committed and no stack deploy uploads one; the builds go to `fwe-manifests/<ref>/<hash>.bin` in the Flink jar bucket. See [vehicle-models.md](vehicle-models.md).
5. **Add catalog row** in `deployment/scripts/signal_catalog_seed.json` with `signal_group="diagnostics"`, `signal_name="ECU10_DTC_INFO"`, etc. Seed it with `deployment/.venv/bin/python deployment/scripts/seed_signal_catalog.py --stage <stage> --region <region>` (a dry run: your new row shows as `create`), then the same with `--apply`. The seed creates missing rows and leaves existing event rows alone (`deployment/scripts/SIGNAL_CATALOG_SEED.md`).
6. **Extend `_ECU_BY_NUMBER`, `_ECU_BY_CODE`, `_ECU_SIGNAL_ID`** in `services/simulation/lambda/simulation_lambda.py`. Add all DTCs that should route to this ECU in `_ECU_BY_CODE`.
7. **Redeploy everything:** `cdk deploy cms-<stage>-simulation` (picks up Dockerfile + stack changes; triggers FWE binary rebuild) and `cdk deploy cms-<stage>-flink`. Neither deploy uploads a manifest; step 4 publishes them.

---

## Adding a new DTC code to Path 1

To add a new DTC code (e.g., `P0500`):

1. **Add row to event catalog** with `event_id="maintenance.<slug>"`, `dtc_code="P0500"`, `severity_hint="P1"` (maps to HIGH), `json_fields` for matching, etc. The threshold path will also pick this up automatically.
2. **Route it to an ECU** in `_ECU_BY_CODE` in `simulation_lambda.py` (e.g., `"P0500": 2` for ECU2/ENGINE).
3. **Redeploy Lambda:** `cdk deploy cms-<stage>-simulation` is sufficient.

No manifest regeneration or FWE rebuild needed — the DTC code is configured at sim-start time via `UDS_DTC_MAP`, and the responder produces it from the map on demand.

---

## See also

- `docs/SEVERITY_VOCABULARY.md` — canonical severity scale used by
  DTC rows and every downstream consumer.
- `docs/RUNBOOK_clean_region_deploy.md` — from-scratch deployment of
  the full CMS stack to a new AWS region.
