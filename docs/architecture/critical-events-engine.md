# Critical Events Engine

## Purpose and Scope

The critical events engine detects patterns in vehicle telemetry over time, triggering time-critical safety alerts when rules match. This is stage 1; it handles three events that require rate measurement or multi-signal correlation: tire fast leak, engine overheating fast, and tire overheating. Stage 2 will add crash detection and sequence rules; stage 3 will add geofence and time-of-day rules.

Drivers today see only fault codes—one reading per alert. The engine measures rates (tire pressure drop over 60 seconds, coolant temperature rise), correlations (a tire hot while losing pressure), and applies valid ranges and freshness bounds, so a driver hears "pull over now" only when the data supports it.

Stage 2 (outline): crash detection (a crash signal followed by zero motion), multi-step sequences (crash → stopped → held/silent), and car-side rule forms for FWE vehicles.

Stage 3 (outline): geofence rules (approach, dwell), time-of-day gates, and cloud-to-car rule updates.

## Data Flow Diagram

```mermaid
flowchart LR
    car["car"]
    iot["IoT Core"]
    msk["MSK"]
    prep["cms-telemetry-preprocessed"]
    engine["CriticalEventEngine<br/>KeyedProcessFunction"]
    rules["cms-{stage}-critical-event-rules<br/>catalog scan"]
    state["Per-car state<br/>window accumulators<br/>episodes cache<br/>coverage stats"]
    ddb["cms-{stage}-critical-events<br/>episodes table"]
    avx_watcher["AVX watcher<br/>10 s poll"]
    avx_stream["AVX stream consumer<br/>NEW_IMAGE"]
    finding["P0 Finding<br/>broker → push"]
    api["CMS main_api<br/>GET /api/v1/.../critical-events<br/>GET /api/v1/.../coverage"]
    portal["CS portal<br/>Data Model › Critical events"]

    car -->|MQTT X.509| iot
    iot -->|Kafka| msk
    msk -->|Sim/FW/OEM preprocessors| prep
    prep -->|keyBy vehicleId| engine
    rules -->|scan every 5 min| engine
    engine -->|process| state
    engine -->|TransactWriteItems<br/>episode + OPEN marker| ddb
    ddb -->|stream| avx_stream
    ddb -->|10 s poll| avx_watcher
    avx_stream -->|per-car<br/>P0 Finding| finding
    ddb -->|query| api
    api -->|GET /critical-event-rules<br/>GET /coverage| portal
```

## Reading Inputs by Signal ID

Rules key on signal ID (`signal(<id>)`), never on a path or field name (spec D2), so they survive the VSS rename,
which changes paths and keeps IDs and `json_field`s. The engine reads an ID's value from a preprocessed record
through the catalog only (`SignalCatalog.fieldsFor`): the row's `json_field`, then its `alternate_json_fields` in
order, then the `json_field` of every alias row (`alias_of_signal_id` = that ID). The first field present with a
finite number wins. It never reads `vss_path` or the FW record's path-keyed `signals` map. Car time of a reading is
`signalTimes[field]`, else the record's car time.

## Event Rule Row Schema

Rows in `cms-{stage}-critical-event-rules` (PK `event_id`) define events. The validator (§ Validator Error Codes) refuses rows with errors and counts them (`EventRulesRefused`).

| Field | Type | Purpose | Notes |
|-------|------|---------|-------|
| `event_id` | string | Primary key | Format: `critical_event.<name>`; `EVT_` prefix reserved for alert codes only |
| `kind` | string | Fixed | Always `"event"` for stage 1 |
| `rule_version` | integer | Version | Bumped on every change; a changed version resets that rule's per-car window state on the car's next record. An open episode stays open (no second notify) and closes by the current version's clear rule or by `max_open_ms` |
| `alert_code` | string | Alert code (spec D7) | Format: `EVT_<NAME>`; e.g., `EVT_TIRE_FAST_LEAK` |
| `severity_hint` | string | Severity | `"P0"` for critical events |
| `rule_type` | string | Condition type | Stage 1: `"condition"` only; stage 2 adds `"sequence"`; stage 3 defers `"dwell"`, `"time_of_day"` |
| `enabled` | boolean | Runtime gate | Disabled rules are skipped; not an error |
| `requires_engine` | boolean (optional, default false) | Fuel gate, as `EventCatalogEvaluator` does today | Skipped on a car whose registry `fuelType`, trimmed and lower-cased, is `electric`, `ev` or `bev`; a car whose fuel type is unknown runs it. Replaces the spec's `fuel_types` list (decisions.md, Group 1 fixes) |
| `forms` | array (optional) | Alternative rule definitions (spec D12) | Each form has `name`, `condition` or `any_of[]`, `clear`, `inputs[]`; exclusive with the top-level `condition`, `any_of[]`, `clear` and `inputs[]`. Forms are tried in order; first runnable form is selected per car (§ Forms). |
| `condition` | string (stage 1) | FWE condition language | E.g., `"last_window_avg(signal(257), 60000) >= 230"`; if `forms[]` is absent, used at rule load. |
| `any_of` | array (stage 1) | Labelled conditions | Each: `{label: "FL", condition: "..."}`; any matching term opens one episode and records the matched label as evidence. |
| `clear` | object | Clear rule and timers | `condition` (FWE language), `hold_ms` (car-time duration before clear), `max_open_ms` (episode max lifetime) |
| `inputs` | array | Signal requirements | Each: `signal_id`, `unit`, `max_interval_ms`, `valid_min`, `valid_max`. Every signal in `condition`/`any_of[]`/`clear` must have an input row. |

### Validator Error Codes

Checked in this order; the first failure wins (`EventRuleValidator`).

| Code | Meaning |
|------|---------|
| `EVENT_RULE_CATALOG_EMPTY` | The signal catalog scan returned no rows: every rule is refused (fail closed; `ConditionParser` skips its ID check on an empty ID set) |
| `EVENT_RULE_FIELD_MISSING` | A required field is missing or has the wrong type |
| `EVENT_RULE_KIND_INVALID` | `kind` is not `"event"` |
| `EVENT_RULE_TYPE_UNSUPPORTED` | `rule_type` is not `"condition"` (stage 1) |
| `EVENT_RULE_FORMS_INVALID` | `forms[]` together with a top-level `condition`/`any_of`/`clear`/`inputs`, an empty `forms[]`, a blank or repeated form `name`, or both `condition` and `any_of` in one form. Inside a `forms[]` row, any later failure also returns this code, with the specific code as `detailCode` |
| `CONDITION_*` | `ConditionParser`'s own codes, e.g. `CONDITION_SIGNAL_UNKNOWN` for an ID not in the catalog |
| `EVENT_RULE_NODE_UNSUPPORTED` | A tree node the engine doesn't evaluate (`MULTI_RISING_EDGE_TRIGGER`, a name literal) |
| `EVENT_RULE_INPUT_UNDECLARED` | A signal used in a term or the clear has no `inputs[]` row |
| `EVENT_RULE_UNIT_MISSING` | The catalog unit of an input normalises to "no unit" (`''`, absent, `bool`, `enum`, ...) |
| `EVENT_RULE_UNIT_MISMATCH` | The rule unit, normalised, differs from the catalog unit, normalised (a missing rule unit is a mismatch) |

## Unit Notation

Thresholds are written in CMS units; the engine normalizes both sides before comparing so units don't drift at catalog changes. The table below lists CMS units and their VSS 6.1 equivalents; a rule in `PSI` on a `kPa` input is refused (source: VSS 6.1 alignment spec, `~/cms-wt-vss-61/.kiro/specs/2026-12-07-vss-6-1-signal-alignment/spec.md:108-117`; comparison is exact text after mapping, so `PSI` ≠ `psi`).

| CMS unit | Compares as (VSS 6.1 notation) |
|----------|------|
| `%` | `percent` |
| `°C` | `Celsius` |
| `deg`, `deg/s` | `degrees`, `degrees/s` |
| `m/s²` | `m/s^2` |
| `seconds`, `hrs` | `s`, `h` |
| `L/h` | `l/h` |
| `bool`, `enum`, `count`, `level`, empty, absent | no unit (VSS empty) |
| anything else | itself (`mph`, `°F`, `PSI`, `lux`, `mi`, `min`, `g` do not match VSS's `km/h`, `Celsius`, `kPa`, `percent`, `m`, `s`) |

**Valid ranges are inclusive on both bounds** (`valid_min <= v <= valid_max`; NaN and infinities are invalid). The spec writes the pressure range as `(0, 80]` PSI; rows store `valid_min` 1, `valid_max` 80, so a 0 PSI dropout is ignored. Temperatures and coolant use `[-40, 300]` °F. Readings outside the range are ignored for windows and counted (`CriticalEventInvalidReadings`).

## Tables

| Table | Keys | Properties |
|---|---|---|
| `cms-{stage}-critical-event-rules` | PK `event_id` | PITR, RETAIN; resource policy: writes only by `cms-{stage}-critical-event-rules-seeder` (S1) |
| `cms-{stage}-critical-events` | PK `vehicleId`, SK `episodeKey` | PITR, deletion protection, RETAIN, SSE as the other storage tables, stream `NEW_IMAGE` (AVX push path); resource policy: writes only by the engine role (S2). No `storage-` in the name, so the shared Flink role's `cms-*-storage-*` wildcard can't match it |

SSM parameters `/cms/<stage>/critical-events/table-name` and `/cms/<stage>/critical-events/stream-arn` carry the
episodes table name and stream ARN; AVX resolves them at deploy time only (CloudFormation dynamic reference), never at
run time (spec D6).

## Item Schemas

### Episode Record

An episode (DynamoDB item, SK `episodeKey = EP#<event_id>#<openedAtCarMs>`) carries the full evidence of a match.

| Field | Type | Purpose | Notes |
|-------|------|---------|-------|
| `vehicleId` | string | PK | Also in marker |
| `episodeKey` | string | SK | Format: `EP#<event_id>#<openedAtCarMs>` |
| `alertCode` | string | Alert code (spec D7) | The rule's `alert_code`, written camelCase like every episode field (`EVT_TIRE_FAST_LEAK`). AVX reads this name; pinned by `DynamoEpisodeStoreTest.open_episodeItem_attributeNamesAvxReads_pinned` |
| `detectedAt` | long | Evidence field (artifact contract) | Computed at: processing time when the rule matched (ms) |
| `openedAtCarMs` | long | Car time | When the matching reading's car time occurred |
| `expiresAtMs` | long | Processing time | `detectedAt + max_open_ms` |
| `completingArrivalMs`, `completingKafkaTimestampMs` | long | Processing time and Kafka record time | Of the completing reading |
| `form` | string | Form that opened the episode | `default` for a row without `forms[]` (spec D12) |
| `matchedLabel` | string | Matched term label | From `any_of[].label` (spec D12); wheel name ("FL", "FR", "RL", "RR") for per-wheel events |
| `evidence` | array | Readings in the matched windows | Each: `signalId`, `field`, `carTimeMs`, `value`, `window` (`last` or `prev`), `windowStartMs`. No location field. At most 100 readings and 64 KB (S6) |
| `windows` | array | Computed deltas | One per windowed signal of the matched term: `signalId`, `periodMs`, `prevStartMs`, `prevAvg`, `lastStartMs`, `lastAvg`, `delta` (= last - prev). Never truncated |
| `confidence` | string | Fixed | `"rule"`: deterministic match, not probabilistic |
| `engineVersion` | string | Artifact contract (agent_version) | `critical-event-engine/1` |
| `ruleVersion` | int | Rule version | From the rule row; allows replay reproducibility |
| `inputsHash` | string | Artifact contract (inputs_hash) | SHA-256 over evidence readings (sorted by signal, car time); same hash on replay = same episode (idempotency) |
| `evidenceTruncated` | boolean | Overflow flag | True if evidence exceeded 100 readings or 64 KB |
| `evidenceCount` | int | Evidence size | Readings available before truncation |
| `notified` | boolean | Notification status | False on open (history match); promoted to true on first fresh, in-order completing reading |
| `notifiedAt` | long | Promotion timestamp | Processing time when `notified` was set to true (artifact contract: staleness clock) |
| `status` | string | Episode state | `OPEN`, `CLEARED`, `EXPIRED` (open > max_open_ms), `CLOSED_BY_OPERATOR` |
| `closedAtCarMs`, `closedAtMs` | long | Close times | Null while open |

### Marker Item

One per `(vehicleId, event_id)`, sort key `OPEN#<event_id>` (spec D5). All three item types share the table's keys:
partition key `vehicleId`, sort key `episodeKey` (`EP#...` for an episode, `OPEN#...` for a marker, `COV#...` for
coverage), so the marker names its open episode in a separate attribute.

| Field | Type | Purpose |
|-------|------|---------|
| `vehicleId` | string | Partition key |
| `episodeKey` | string | Sort key, `OPEN#<event_id>` |
| `openEpisodeKey` | string | The `EP#<event_id>#<openedAtCarMs>` key of the episode this marker holds open |
| `status` | string | `OPEN`, `CLEARED`, `EXPIRED`, `CLOSED_BY_OPERATOR` |
| `notified` | boolean | Promotion is conditioned on `notified = false` |
| `expiresAtMs` | long | Processing time; an OPEN marker past it may be taken over (closed EXPIRED first) |
| `form` | string | Form of the open episode, read back at rehydration (D12) |
| `openedAtCarMs` | long | Car time the episode opened |
| `ruleVersion` | int | Rule version that opened it |

Open is one `TransactWriteItems` (episode + marker) conditioned on
`attribute_not_exists(pk) OR status <> OPEN OR expiresAtMs < :now`.

### Coverage Item

One per `(vehicleId, event_id)`, sort key `COV#<event_id>` (spec D9, D12). Written when the verdict changes, with hysteresis (two consecutive windows on the new side) and at most one write per car and event per 5 min.

| Field | Type | Purpose |
|-------|------|---------|
| `vehicleId` | string | PK |
| `episodeKey` | string | Sort key | `COV#<event_id>` |
| `ruleVersion` | int | Rule version at write | Allows per-rule coverage tracking |
| `formInUse` | string | Selected form | Null when no form is runnable; the form name (e.g., `"per_wheel"`, `"car_wide"`). |
| `forms` | map | Form states | `formName` → `{state, reason, lastSeenAtCarMs, medianIntervalMs}` per form |
| `state` | enum | Form coverage verdict | `RUNNABLE`; `TOO_SLOW` (median interval > `max_interval_ms`); `NOT_RECEIVED` (an input has fewer than 3 readings or wasn't seen within 3 × `max_interval_ms` of the car's newest reading). `SIGNAL_MISSING` (24 h) is derived at read time by the API from `lastSeenAtCarMs` |
| `reason` | string | Observed reason | E.g., `"per-wheel tire temperatures not received"` or `"sent too slowly (FL 45 s)"` (never a manifest claim); null when `RUNNABLE` |
| `lastSeenAtCarMs` | map | Per-signal last seen | `signalId` → car time (ms) of the last reading; absent when never seen |
| `medianIntervalMs` | map | Per-signal median interval | `signalId` → median of the last 20 intervals (ms); absent with fewer than 2 readings |

## Alert Codes and Spoken Instructions

Each event has an `alert_code` in the `EVT_` namespace (not a SAE fault code). AVX maps the code to a template; the template's first sentence is spoken verbatim (spec D7, Tier classification section).

| Event | Alert code | Template | Roadside-first |
|-------|-----------|----------|---|
| Fast tire leak | `EVT_TIRE_FAST_LEAK` | `pullover_safe_location` | Yes |
| Engine overheating fast | `EVT_ENGINE_OVERHEAT_FAST` | `pullover_stop_engine` | Yes |
| Tire overheating | `EVT_TIRE_OVERHEAT` | `pullover_safe_location` | Yes |

Spoken template (enforced by exact-string test, not prompt instruction):
- Fast leak: *"this is critical — pull over at the next safe location, turn on your hazards, and shut off the vehicle."*
- Engine overheat fast: *"this is critical — pull over safely right now, turn on your hazard lights, and shut off the engine."*
- Tire overheat: *"this is critical — pull over at the next safe location, turn on your hazards, and shut off the vehicle."*

Each is prefixed *"{first_name}, "* as today.

## Freshness

A match notifies only when the reading's lag is fresh. With `lagMs = processingTimeMs - carTimeMs`, a match notifies only when `-FUTURE_TOLERANCE_MS <= lagMs <= FRESHNESS_CUTOFF_MS`. Approved by the user (spec Q3); named constants in `CriticalEventEngine`, tested at literal bounds:
- `FRESHNESS_CUTOFF_MS = 60_000` (60 seconds)
- `FUTURE_TOLERANCE_MS = 5_000` (5 seconds)

Readings outside the bounds are logged as not notified (counted as `CriticalEventStaleMatches`). History matches still create episodes but with `notified: false` (spec D5).

## Car Time, Ordering and Rate Limit

- **Car time** of a record: `vehicleTime`, else `timestamp` (simulator records carry car time in `timestamp`; FW
  records carry the cloud receive time there). A reading's own car time is `signalTimes[field]` when the record has
  it. No Flink watermarks: one car's lag or clock never holds back other cars.
- **In order**: a match notifies only when its record's car time is not older than the car's newest record car time.
  An out-of-order match opens the episode with `notified: false`.
- **Rate limit (S5)**: a record whose car time is less than 1 000 ms after the car's newest record car time is dropped
  and counted (`CriticalEventRateLimited`). Store-and-forward records with older car times pass.
- **Fuel gate**: see `requires_engine` above (user kept it over an allowlist on 2026-12-09: an allowlist would skip hybrids).
- **State**: one set of window state per `(vehicleId, event_id)`, so a `rule_version` change resets only that rule.
  Keyed state has a 7-day TTL (processing time). The engine emits nothing downstream; DynamoDB holds the truth.

## Window Semantics

Per `(car, rule, signal, period)` tumbling windows on car time, aligned to `floor(carTime / period) * period`. The
last/prev promotion is FWE v1.3.5's `updateWindow` (`docs/tech.md` § Critical events engine (e), W1-W4). The engine
differs from FWE on purpose (W4a): it uses each reading's car time instead of the car's receive clock, aligns windows
to the epoch instead of the first sample, puts a reading in the window containing its car time (FWE counts a
boundary-crossing sample in the window it closes), keeps the first reading (FWE drops it), and closes a window only on
a later reading of the same signal (FWE also closes on its evaluation timer).

| Reading at car time `t` | Effect |
|---|---|
| First reading | Collecting window starts at `floor(t/P)*P` |
| `t` in the next window | prev ← last (with its availability); last ← collecting (available if it has a reading) |
| `t` two or more windows later | last ← undefined; prev ← collecting (available if it has a reading) |
| `t` before the collecting window's start | Ignored for windows (late) |

A closed window counts only with at least 2 readings (S5); otherwise `last_window_*` / `prev_last_window_*` are
undefined. Undefined propagates through every operator and never matches (FWE F4). So a drop is never measured
across a car that was off for a whole window.

A term is evaluated only when the record closed a window of one of its signals or changed the latest value of one of
them. If it is TRUE, that record is the completing reading; its car time (for freshness) is the largest car time
among the record's readings of the term's signals.

## Forms: Selection and Switching

A rule may define alternative forms (spec D12; tire overheating has `per_wheel` then `car_wide`). A row without
`forms[]` has one form named `default`.

- **Runnable (per form, on every record)**: each input has at least 3 readings, was seen within
  `3 × max_interval_ms` of the car's newest record, and has a median interval (last 20 readings) `<= max_interval_ms`.
- **Selection**: the first runnable form in preference order. From "no form" the first runnable form is selected at
  once; a switch between forms (or to none) takes effect only after the new choice has held at 2 consecutive closes
  of a 60 s car-time window.
- **Window state** is kept for every form's inputs, selected or not, so a switch needs no warm-up.
- **Episodes**: one marker per `(vehicleId, event_id)`, so a switch never opens a second episode. Only the selected
  form opens an episode; a fresh, in-order match under any runnable form promotes an open, not-notified one. The
  clear is the episode's form's while that form is runnable, else the selected form's; with no form runnable only
  `max_open_ms` closes it. Rehydration reads `form` from the marker.

## Security Controls

**S1. Rule writes** (`cms-{stage}-critical-event-rules`): DynamoDB resource-based policy denies `PutItem`, `UpdateItem`, `DeleteItem`, `BatchWriteItem`, `TransactWriteItems`, `PartiQL*` writes to all principals except `cms-{stage}-critical-event-rules-seeder` (assumed by deploy operator; `--stage prod` requires `--confirm-prod <account-id>`).

**S2. Episode writes** (`cms-{stage}-critical-events`): Resource-based policy denies write actions to all except the engine's role. Reads: identity policies grant exactly `Query`/`GetItem` per reader (engine, main_api, AVX roles); stream read to AVX consumer only. Forged episodes are impossible.

**S3. Parity of spoken instructions:** AVX keeps `agents/supervisor/p0_first_sentences.json` (byte-tested against `RESPONSE_TEMPLATES`) and CMS an identical copy at `modules/connected_services_ui/src/data/p0FirstSentences.json` carrying the AVX commit; a cross-repo check (`scripts/check-p0-sentence-copies.sh`) runs in each review, in T6.1 before deploy, and in AVX's release checklist.

**S4. Engine role:** No managed policies. MSK: `kafka-cluster:Connect`, `DescribeTopic`, `ReadData` on `cms-telemetry-preprocessed` topic ARN and `DescribeGroup`, `AlterGroup` on the engine's consumer group ARN only. DynamoDB: exact actions (spec D1). No `SecretsManagerReadWrite`; no wildcard grants.

**S5. Inputs the engine can't authenticate:** Car identity is IoT Core's (X.509 certs); a forged or faulty car can send false fresh readings. Engine bounds what a forger can do: car time ≤ 5 s ahead (D4), windows need ≥2 readings, readings faster than 1/s are dropped, one notification per episode and per `max_open_ms`.

**S6. Evidence size:** At most 100 readings and 64 KB per episode; beyond that it is truncated with `evidenceTruncated: true` and `evidenceCount`. Marker and notification never depend on evidence.

**S7. Fleet scoping:** Per-vehicle route uses `_deny_vehicle_out_of_scope`; coverage route uses the None vs set shape (not truthiness test).

**S8. Replay fixtures from staging (T5.1):** every exported drive will get a random UUIDv4 in place of its VIN and vehicle ID, no mapping kept, a test will refuse any 17-character VIN or `MRDN`, and T5.1 adds the exported-fixture directory to `.publish-exclude`. The simulator-generated fixtures under `modules/flink/src/test/resources/critical-events/replay/` carry no VIN, location or account ID.

**S9. Live checks don't reach people:** T6.3 runs only on cars on a named live-check list; refuses any car with a demo persona or owner account.

## Java Interfaces

**RuleSource** (`modules/flink/src/main/java/com/cms/telemetry/criticalevents/RuleSource.java`):

| Method | Signature | Purpose |
|--------|-----------|---------|
| `open()` | `void open() throws Exception` | Loads the first snapshot; must not throw on bad rows (they are refused and counted) |
| `current(long nowMs)` | `Snapshot current(long nowMs)` | Returns current snapshot; reloads if refresh interval passed; never null |

A `Snapshot` carries `List<EventRule> rules` (validated), `SignalCatalog catalog`, `int refusedCount`, and `long loadedAtMs`.

**EpisodeStore** (`modules/flink/src/main/java/com/cms/telemetry/criticalevents/EpisodeStore.java`):

| Method | Signature | Purpose |
|--------|-----------|---------|
| `open(Episode, long)` | `OpenResult open(Episode episode, long nowMs) throws EpisodeStoreException` | Writes episode and marker transactionally; returns OPENED or ALREADY_OPEN with existing marker |
| `promote(String, String, String, long)` | `boolean promote(String vehicleId, String eventId, String episodeKey, long notifiedAtMs)` | Sets `notified=true` conditioned on `notified=false`; true only if this call did it |
| `close(String, String, String, Status, long, long)` | `boolean close(String vehicleId, String eventId, String episodeKey, Episode.Status status, long closedAtCarMs, long closedAtMs)` | Closes episode and marker with given status; true only if this call closed it |
| `openMarkers(String)` | `List<Marker> openMarkers(String vehicleId)` | OPEN markers of one car (rehydration on restart without snapshot) |
| `putCoverage(CoverageItem)` | `void putCoverage(CoverageItem item)` | Writes `COV#<eventId>` item with per-form coverage (spec D12) |

## Worked Examples

Canonical signal IDs are chosen by T2.6 (after the VSS rename); the examples use the test catalog's IDs
(`modules/flink/src/test/java/com/cms/telemetry/criticalevents/TestCatalog.java`: pressures 196/199/202/205, per-wheel
temperatures 197/200/203/206, car-wide maximum 211, coolant 257). Readings every 15 s; windows of 60 s; car time in
seconds from the start of the drive. Every threshold is a starting value, tuned by T5.1.

### Fast tire leak (`EVT_TIRE_FAST_LEAK`)

Term FL: `prev_last_window_avg(signal(196), 60000) - last_window_avg(signal(196), 60000) >= 3` (one term per wheel).

| Car time | FL PSI | Window effect |
|---|---|---|
| 0, 15, 30, 45 | 32 | collecting [0, 60) |
| 60 | 25 | closes [0, 60): last = 32 (4 readings), prev undefined; term undefined |
| 75, 90, 105 | 25 | collecting [60, 120) |
| 120 | 24 | closes [60, 120): prev = 32, last = 25; 32 - 25 = 7 >= 3: **match** (label FL) |

The reading at 120 s completes the match. If `now - 120 s` is between -5 s and 60 s and the record is in order, the
episode `EP#critical_event.tire_fast_leak#120000` opens with `notified: true` and the marker
`OPEN#critical_event.tire_fast_leak`; otherwise it opens with `notified: false` and the next fresh in-order match
promotes it. Clear: every wheel `>= 28` PSI for 120 s of car time; expiry 24 h after `detectedAt`.

### Engine overheating fast (`EVT_ENGINE_OVERHEAT_FAST`)

`last_window_avg(signal(257), 60000) - prev_last_window_avg(signal(257), 60000) >= 10 AND
last_window_avg(signal(257), 60000) >= 230`, with `requires_engine: true` (skipped on `electric`, `ev`, `bev`; hybrids and unknown fuel types run).

| Window | Coolant readings °F | avg |
|---|---|---|
| [0, 60) | 222, 225, 228, 231 | 226.5 |
| [60, 120) | 236, 240, 244, 248 | 242 |

The reading at 120 s closes [60, 120): rise 242 - 226.5 = 15.5 >= 10 and 242 >= 230: **match**, no label. A cold
start (70 → 195 °F) rises fast but stays under the 230 °F floor. Clear: coolant below 220 °F for 5 min; expiry 12 h.
P0217 still fires on its own at 257 °F.

### Tire overheating (`EVT_TIRE_OVERHEAT`), form `per_wheel`

Term FL: FL temperature rises `>= 10` °F per window, its last window `>= 160` °F, and FL pressure drops `>= 1` PSI
between the same two windows.

| Window | FL temp °F (197) | FL PSI (196) |
|---|---|---|
| [0, 60) | 150 (avg) | 32 (avg) |
| [60, 120) | 165 (avg) | 30.5 (avg) |

At the reading that closes [60, 120): 165 - 150 = 15 >= 10, 165 >= 160, 32 - 30.5 = 1.5 >= 1: **match**, label FL,
evidence label "overheating". Clear: all four wheel temperatures below 140 °F for 5 min; expiry 12 h.

### Tire overheating, form `car_wide`

Same terms with the car-wide maximum 211 in place of each wheel's temperature, on a car that doesn't send per-wheel
temperatures (or sends them too slowly). With 211 rising 150 → 165 and FL pressure 32 → 30.5 the FL term matches;
the hot tire may not be FL, so the evidence labels FL "pressure fell". Coverage shows `formInUse: car_wide` and, for
`per_wheel`, the observed reason, for example "per-wheel tire temperatures not received". Clear: 211 below 140 °F for
5 min.
