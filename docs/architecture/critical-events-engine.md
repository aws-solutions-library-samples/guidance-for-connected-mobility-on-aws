# Critical Events Engine

The critical events engine watches each car's signals over time and raises an urgent alert when the
data shows a real problem, such as a tire losing pressure fast or an engine heating up fast. A fault
code is one reading crossing one line. The engine looks at rates (how fast pressure drops over a
minute), combinations (a tire getting hot while it loses pressure), valid ranges and how fresh the
data is, so a driver hears "pull over now" only when the data supports it.

It runs as an Amazon Managed Service for Apache Flink application. Rules live in a DynamoDB table,
so you can add or tune an event without changing code. Every rule is shipped turned off; you turn
each one on after it has been tested (see [Turning rules on](#turning-rules-on)). A few events need
readings faster than the 15-second telemetry feed; for those, a FleetWise Edge campaign on the car
uploads fast samples when a car-side condition holds, and the engine checks them (see
[Rules that run in the car](#rules-that-run-in-the-car)).

Code: `modules/flink/src/main/java/com/cms/telemetry/criticalevents/`. Rules:
`deployment/scripts/seed_critical_events.py`. Car campaigns: `deployment/scripts/compile_critical_campaigns.py`
and `deployment/scripts/attach_critical_campaigns.py` (`make critical-campaigns`). Infrastructure:
`deployment/stacks/storage_stack.py` (tables) and `deployment/stacks/flink_stack.py` (application).

## What it catches

**Urgent events (P0).** The driver's assistant speaks a fixed instruction.

| Event | Fires when (starting values) | Cars |
|---|---|---|
| Fast tire leak | a tire's pressure drops by 14 kPa (about 2 PSI) or more from one minute to the next | all |
| Engine overheating fast | coolant rises 4 °C or more in a minute and is at or above 110 °C (230 °F) | cars with an engine |
| Tire overheating | a tire heats up fast and is hot while it loses pressure | all |
| Oil pressure lost | oil pressure below 50 kPa (about 7 PSI) with the engine above 500 RPM, for 5 seconds | engine, hybrid |
| Charging system failed | 12 V battery falling below 12.0 V while driving | all |
| EV battery heating fast | battery temperature rises 3 °C or more in a minute and is at or above 55 °C | EV, hybrid |
| Drive overheating | motor or transmission temperature rises fast and is at or above 110 °C | motor: EV, hybrid; transmission: engine, hybrid |
| Crash | the car's crash signal is set and the car is stopped (below 3.2 km/h), or the crash signal is set and the car then sends nothing for 30 seconds | all |
| Tire blowout | a tire's pressure drops 70 kPa or more from one 2-second window to the next while wheel vibration reaches 1.5 g | FleetWise Edge cars with the car campaign |
| Severe wheel vibration | wheel vibration at least 1.0 g and speed above 30 km/h for a 10-second window | FleetWise Edge cars with the car campaign |
| Engine stalled while moving | ignition on, engine below 100 RPM and speed above 25 km/h for a 3-second window | engine (not hybrid), FleetWise Edge cars with the car campaign |

**Roadside notices.** Softer: no urgent instruction, just a message and an offer of help.

| Event | Fires when | Told to |
|---|---|---|
| Stranded | stopped with hazards on for 3 minutes, away from known places (depot, home, dealer) | driver |
| Running dry | fuel or battery charge at 3% or less while moving | driver |
| 12 V battery low while parked | ignition off and 12 V below 11.8 V for 30 minutes | owner |

**Geofence events.** Rules tied to a drawn area (a "fence"): entering, leaving, staying longer than
a set time, speeding inside it, not arriving by a deadline (one car's fence only), and the car moving
while switched off (no fence needed). Each fence rule can be limited to certain days and hours. See
[Geofence rules](#geofence-rules).

The urgent-event and roadside thresholds are starting values, tuned on replayed and live drives; geofence
parameters are set per fence. The rule rows in
`seed_critical_events.py` are the source of truth.

## How it works

```mermaid
flowchart LR
    car["Car<br/>(FleetWise Edge)"]
    iot["AWS IoT Core"]
    msk["Amazon MSK"]
    engine["Critical events engine<br/>(Flink)"]
    rules["Rules table"]
    ddb["Episodes table"]
    avx["Agentic vehicle experience<br/>(driver's assistant)"]
    portal["CS portal<br/>Critical events"]

    car --> iot --> msk
    msk -->|cms-telemetry-preprocessed| engine
    rules -->|re-read every 5 min| engine
    engine -->|open / close episodes| ddb
    ddb -->|change stream| avx
    ddb -->|read| portal
```

1. Cars send telemetry through AWS IoT Core to Amazon MSK. The preprocessors put every source
   (FleetWise Edge, MQTT Direct, a carmaker's cloud feed) into one topic,
   `cms-telemetry-preprocessed`, which the engine reads one car at a time.
2. The engine re-reads the rules every 5 minutes. A rule names signals by their catalog ID, so it
   keeps working when signal names change.
3. When a rule matches, the engine opens an **episode** for that car and event, with the readings
   that caused it as evidence. One event has at most one open episode per car, so the driver is told
   once, not every few seconds.
4. The episode closes when the rule's "all clear" condition holds long enough, or after a maximum
   time (for example 24 hours for a fast leak).
5. The driver's assistant, in the companion Guidance for Agentic Vehicle Experience on AWS (AVX),
   reads new episodes from the table's change stream and speaks the instruction. CMS only records the
   event; it doesn't talk to the driver.
6. For a rule with a car campaign, the car's upload reaches the engine through the same topic. The
   engine re-checks the uploaded samples against the cloud rule and, if they match, opens the same
   episode a cloud match would. The car only decides when to upload; the engine decides whether to
   alert.

The engine alerts only on fresh data. A match from readings more than 60 seconds old (for example
data a car stored while offline and uploaded later) still opens an episode, but marked as not
notified, so nobody is told about something that happened an hour ago as if it were happening now.

Some events have more than one way to measure them. Tire overheating uses each wheel's own
temperature when the car sends it, and falls back to the car-wide maximum tire temperature
otherwise. The engine picks, per car, the first method the car's data supports, and records which
one it uses and why the others don't work (for example "per-wheel tire temperatures not received").

## What the driver hears

Each urgent event maps to a fixed instruction. The first sentence is spoken word for word, prefixed
with the driver's first name. A test checks the exact text; it is not left to the assistant's
judgment.

| Event | Instruction |
|---|---|
| Fast tire leak, tire overheating, charging system failed, tire blowout, severe wheel vibration, engine stalled while moving | "this is critical — pull over at the next safe location, turn on your hazards, and shut off the vehicle." |
| Engine overheating fast, oil pressure lost, drive overheating | "this is critical — pull over safely right now, turn on your hazard lights, and shut off the engine." |
| EV battery heating fast | "this is an emergency — stop the vehicle, turn it off, get out, move at least fifty feet away, and call nine-one-one now." |
| Crash | "are you okay? Stay in the vehicle if it's safe and call nine-one-one right now." |

CMS keeps a byte copy of AVX's sentences in
`modules/connected_services_ui/src/data/p0FirstSentences.json`, and `scripts/check-p0-sentence-copies.sh`
checks that the copies match. Run it before a deploy.

Related alerts are grouped so the driver isn't told the same thing twice: a fast leak and an
overheating on the same tire, or an engine overheating event and fault code P0217. AVX speaks one
instruction per group per 10 minutes and always uses the stricter one. See
[Reference § Alert groups](#alert-groups).

In the iOS app, the card for a pull-over instruction leads with roadside help; the crash card leads
with calling 911.

## Where results show up

| Route | Returns | Who can call it |
|---|---|---|
| `GET /api/v1/vehicles/{vehicleId}/critical-events` | one car's open episodes, then the last 30 days, with evidence and coverage | callers whose fleet scope includes the car |
| `GET /api/v1/critical-events/coverage` | which rules can run on which cars, in the cloud and on the car, and why not | fleet-scoped |
| `GET /api/v1/critical-events/episodes?window=24h&status=open\|all` | the fleet-wide episode list behind the Command Center Safety tile | fleet-scoped; see [command-center.md](command-center.md#episodes-route) |
| `GET /api/v1/geofence-events?window=24h\|7d&status=open\|all` | geofence episodes | fleet-scoped |
| `GET /api/v1/critical-event-rules` | the rules, with signal names filled in | `platform-admin`, `fleet-viewer` |

All are served by main_api (`modules/cms_ui/source/handlers/main_api/critical_events_routes.py`).
In the CS portal, **Data Model › Critical Events** (`/data-model/critical-events`) shows the rules,
the episodes and the coverage.

## Turning rules on

Rules are seeded turned off. Turn one on only after its replay test and a live check pass.

```bash
cd deployment/scripts
python3 seed_critical_events.py --stage staging                     # dry run: prints the diff
python3 seed_critical_events.py --apply --stage staging             # write the rows (still off)
python3 seed_critical_events.py --apply --stage staging --enable-all   # turn on the three tire/engine P0 rules
python3 seed_critical_events.py --apply --stage staging \
    --enable critical_event.oil_pressure_lost                       # turn on one other rule
python3 seed_critical_events.py --apply --stage staging \
    --disable critical_event.stranded                               # turn one off
```

`--enable-all` turns on only the first three events (fast tire leak, engine overheating fast, tire
overheating). Every other rule, including the geofence rules, needs its own `--enable`. On a prod
stage, `--apply` also needs `--confirm-prod <account-id>`. `--export PATH` writes the rows as JSON
without calling AWS. A plain `--apply` never turns a rule off: it skips a stored row whose
`rule_version` is not lower than the seed's, and refuses to write an enabled row disabled unless you
name it with `--disable`.

`--apply` writes through the `cms-<stage>-critical-event-rules-seeder-<region>` role, which only an
IAM Identity Center (single sign-on) role in the same account can assume, so run it from an SSO
session. The script defaults to `--region us-west-2`; pass `--region` for any other Region. The engine
loads a change within one 5-minute refresh.

After turning on a rule with a car campaign (crash, tire blowout, severe wheel vibration, engine
stalled while moving, vehicle moved with the ignition off), put the campaigns on the cars with
`make critical-campaigns` (see [Rules that run in the car](#rules-that-run-in-the-car)).

## Rules that run in the car

Tire blowout, severe wheel vibration and engine stalled while moving need samples every half second
or so, which the 15-second feed doesn't carry. Crash and vehicle moved with the ignition off
(`vehicle_moved`) use the car campaign as a faster path; both also run on the feed. A parked
FleetWise Edge car reports slowly, so without the campaign a tow can run for minutes before the
cloud sees it.

<!-- verify: python3 -c "import sys;sys.path.insert(0,'deployment/scripts');import seed_critical_events as s;print(sorted(r['event_id'] for r in s.ROWS if 'car_form' in r))" -->

- **Car forms.** A rule row may carry `car_form`: a condition in FleetWise Edge's language that
  starts an upload, plus collection settings (`postTriggerCollectionDuration`, `minimumIntervalMs`,
  `priority`, `sample_interval_ms`). The car condition may be looser than the cloud rule.
- **Trigger interval.** FleetWise Edge starts every condition's `minimumIntervalMs` when it loads the
  car's campaigns (agent start, any campaign change) and fires nothing inside it, so the interval is
  also a hold at the start of every drive. A P0 car campaign uses 1000 ms (the compiler refuses more
  than 2000) and `vehicle_moved` 1000 ms (at most 5000); a NOTICE row uses its history, at least 1000 ms.
  A campaign still triggers at most once a second, and never while its upload is collecting. A
  campaign change while an upload is collecting drops that upload on the car.
  <!-- verify: grep -n "^P0_MAX_TRIGGER_INTERVAL_MS =\|^MOVED_MAX_TRIGGER_INTERVAL_MS =\|^MIN_TRIGGER_INTERVAL_MS =" deployment/scripts/compile_critical_campaigns.py -->
- **Compiling.** `compile_critical_campaigns.py` turns each row with `car_form` into one campaign per
  vehicle model whose decoder manifest decodes every input, named `cms-critical-<event>` and pinned to
  that manifest. It sizes each input's sample buffer to cover the cloud rule's windows, runs the Python
  and Java campaign validators and refuses on any error. It reads only checked-in files and never
  calls AWS.
- **Attaching.** `make critical-campaigns` compiles from your checkout's rule rows, then writes the
  templates and one per-car row per campaign to `cms-<stage>-campaigns`. The campaign sync processor
  sends them to the car at its next check-in. The Fleet API and the portals refuse `cms-critical-*`
  names, so this step is the only way these campaigns reach a car. See
  [DEPLOYMENT.md § Critical events](../DEPLOYMENT.md#critical-events) for the command.
- **Routing.** The telemetry processor keeps `cms-critical-*` uploads out of the telemetry table, and
  the FleetWise Edge processor adds a `samples` list (every sample of each input, with its time) to
  these uploads only.
- **Re-check.** The engine replays the uploaded samples into scratch windows, never the car's live
  windows, and evaluates only that rule. A match opens or notifies the episode exactly as a cloud
  match does, with `trigger: car`. An upload whose newest valid sample is more than 60 seconds old is
  refused before the re-check (`CarTriggerStale`). An upload the cloud rule doesn't confirm is
  counted (`CarTriggerNotConfirmed`), recorded on the car's one `CARTRIG#<event_id>` item and never
  notified. An upload for a rule that is turned off is counted (`CarTriggerUnknownCampaign`) and
  ignored, so attaching the campaigns before turning a rule on raises nothing.
- **Coverage.** The coverage route adds a car column per car and event: `ACTIVE` (campaign synced),
  `COULD_RUN` (the model decodes every input; no campaign yet, or not synced), `NOT_DECODED` (inputs
  named), `NOT_CAR_EXPRESSIBLE` (a rule type the car can't run, such as `absence`), `NOT_APPLICABLE`
  or `AGENT_TOO_OLD` (a window-only car condition needs a newer FleetWise Edge agent). The CS portal
  shows it beside the cloud column.

## Safety guards

- **Only the seeder can change rules.** A resource policy on the rules table refuses writes from
  everyone except the seeder role, which only a signed-in operator can assume.
- **Only the engine can write episodes.** A resource policy on the episodes table refuses writes
  from everyone except the engine's role, so nobody can forge an episode. Readers get read-only
  access.
- **The engine has only what it needs.** No managed policies and no wildcards: it reads one Kafka
  topic as one consumer group and gets exact table actions.
- **Bad input has limited effect.** A faulty or forged car could send false readings. The engine
  limits what it can do: car time at most 5 seconds in the future, at least 2 readings per window,
  at most one record per second, and one notification per episode.
- **Rules can't invent alerts.** A rule's alert code must be in the shipped list
  (`modules/flink/src/main/resources/critical-events/evt_codes.json`, a byte copy of AVX's).
- **A car can start a check but can't raise an alert.** A car upload only makes the engine re-check
  the cloud rule on the uploaded samples. Each input's sample count is bounded, and stale uploads are
  refused. Only `make critical-campaigns` writes `cms-critical-*` campaigns: the Fleet API and the
  portals refuse the name.
- **No locations in evidence.** Stranded episodes record only whether the car was near a known place,
  the kind of place and a distance rounded to 100 m. A test checks that no coordinates are stored.
- **Test data carries no real cars.** Drives exported from staging for replay tests get a random ID
  in place of the VIN, and a test refuses any VIN-shaped string. They are kept out of the public
  copy of this repository. Live checks run only on cars on a named list and refuse any car with a
  demo persona or owner account.

Details: [Reference § Security controls](#security-controls).

## Not built yet

- Editing rules from the portal. Rules change only through the operator scripts (`seed_critical_events.py`, and the v0.6.0 converter `vss_convert_critical_rules.py`).
- Multi-step rules (`sequence`). The engine refuses rule types other than `condition`, `hold` and
  `absence`.

Known limits of the rules as shipped:

- **An engine stall can't clear on a FleetWise Edge car.** Its all-clear reads engine RPM, which the
  default feed doesn't carry, so the episode closes only at its 12-hour expiry, and a second stall on
  that car inside the 12 hours isn't alerted.
- **A crash can notify twice.** A crash that stops the car and then goes silent can open one
  `crash_stopped` and one `crash_silent` episode. Both share the `crash` alert group, so AVX speaks the
  second as status. After the first notified crash episode expires, neither row alerts again until
  the crash signal clears.

## Reference

### Reading signals by ID

Rules name signals as `signal(<id>)`, never by path or field name, so they survive a signal rename,
which changes paths but keeps IDs. The engine reads an ID's value through the signal catalog only
(`SignalCatalog.fieldsFor`): the row's `json_field`, then its `alternate_json_fields` in order, then
the `json_field` of every alias row (`alias_of_signal_id` = that ID). The first field present with a
finite number wins. It never reads `vss_path` or the FleetWise record's path-keyed `signals` map.

### Rule rows

Rows in `cms-<stage>-critical-event-rules` (partition key `event_id`). A row that fails validation
is refused and counted (`EventRulesRefused`); the others still load.

| Field | Purpose |
|---|---|
| `event_id` | `critical_event.<name>` |
| `kind` | always `event` |
| `rule_version` | integer, raised on every change. A new version resets that rule's per-car window state. An open episode stays open (no second notification) and closes by the new version's clear rule or by `max_open_ms` |
| `alert_code` | `EVT_<NAME>`, for example `EVT_TIRE_FAST_LEAK`. Must be in `evt_codes.json` |
| `severity_hint` | `P0` for urgent events |
| `rule_type` | `condition`, `hold` or `absence` |
| `enabled` | turned-off rules are skipped; not an error |
| `condition` | the rule in FleetWise Edge's condition language, for example `last_window_avg(signal(257), 60000) >= 110` |
| `any_of` | labelled conditions, `{label: "FL", condition: "..."}`. Any matching term opens one episode and records its label |
| `clear` | `condition`, `hold_ms` (how long, in car time, it must hold before the episode clears) and `max_open_ms` (longest life of an episode) |
| `inputs` | per signal: `signal_id`, `unit`, `max_interval_ms`, `valid_min`, `valid_max`. Every signal used in a term or the clear needs one |
| `forms` | optional alternative ways to measure (see [Forms](#forms)). Each has `name`, `condition` or `any_of`, `clear`, `inputs`, and `hold_ms` for a `hold` rule. Can't be combined with top-level `condition`, `any_of`, `clear` or `inputs` |
| `hold_ms` | `hold` rules only, required, above 0. At row level for a row without `forms`, else per form. Refused on a `condition` row |
| `requires_engine` | optional. Skips cars whose registry `fuelType` (trimmed, lower case) is `electric`, `ev` or `bev`; an unknown fuel type runs it. Loads as `powertrains: [ICE, HYBRID]` |
| `powertrains` | optional list of `ICE`, `HYBRID`, `EV`; absent means all. Can't be combined with `requires_engine` |
| `alert_group` | optional group key; `{label}` is replaced with the matched label (`tire:{label}` → `tire:FL`). A row using `{label}` needs labelled terms in every form |
| `outside_known_places` | optional, default false. When true, a match inside a known place opens no episode and is counted (`CriticalEventKnownPlaceSuppressed`) |
| `absence_ms` | `absence` rules only, required, 1 000 to 600 000. See [`absence` rules](#absence-rules) |
| `once_per_onset_of` | optional signal ID of a `bool` latch input in every form (the crash rows use 1407). Once a notified episode of the row's `alert_group` has expired, no row of the group opens again until the latch goes 0 and back to 1 (`CriticalEventOnsetSuppressed`). Refused with an `alert_group` that uses `{label}` |
| `car_form` | optional object: the car-side condition and collection settings that `compile_critical_campaigns.py` turns into a campaign (see [Rules that run in the car](#rules-that-run-in-the-car)). The engine re-checks uploads only for enabled rows that carry it |

Geofence rows (`family: geofence`) use a different shape: `fence_rule` (`enter`, `exit`, `dwell`,
`speed`, `arrival`), `param_bounds`, `severity`, `addressee`, `delivery` and `texts`. See
[Geofence rules](#geofence-rules).

The seeded rows (`ROWS`) are on VSS 6.1 signal IDs and units. They are generated from the earlier
rows (`PRE_VSS_ROWS`, imperial units) by `deployment/scripts/vss_convert_critical_rules.py`, never
edited by hand, and a test pins them.

### Validator error codes

Checked in this order; the first failure wins (`EventRuleValidator`).

| Code | Meaning |
|---|---|
| `EVENT_RULE_CATALOG_EMPTY` | the signal catalog read returned no rows, so every rule is refused |
| `EVENT_RULE_FIELD_MISSING` | a required field is missing or has the wrong type |
| `EVENT_RULE_KIND_INVALID` | `kind` is not `event` |
| `EVENT_RULE_TYPE_UNSUPPORTED` | `rule_type` is not `condition`, `hold` or `absence` |
| `EVENT_RULE_FIELD_INVALID` | a field has a bad value: `hold_ms` on a `condition` row, both `requires_engine` and `powertrains`, a non-object `car_form`, `absence_ms` missing or out of bounds on an `absence` row or present on another row, a bad `once_per_onset_of` |
| `EVENT_RULE_POWERTRAIN_UNKNOWN` | a `powertrains` value is not `ICE`, `HYBRID` or `EV` |
| `EVENT_RULE_ALERT_CODE_UNKNOWN` | `alert_code` is not in `evt_codes.json` |
| `EVENT_RULE_FORMS_INVALID` | `forms` with a top-level `condition`/`any_of`/`clear`/`inputs`, empty `forms`, a blank or repeated form `name`, both `condition` and `any_of` in one form, or an `absence` row with `forms` or `any_of`. Inside a form, any later failure also returns this code, with the specific code as `detailCode` |
| `CONDITION_*` | the condition parser's own codes, for example `CONDITION_SIGNAL_UNKNOWN` for an ID not in the catalog |
| `EVENT_RULE_NODE_UNSUPPORTED` | a condition the engine doesn't evaluate (`MULTI_RISING_EDGE_TRIGGER`, a name literal) |
| `EVENT_RULE_INPUT_UNDECLARED` | a signal used in a term or the clear has no `inputs` row |
| `EVENT_RULE_UNIT_MISSING` | the catalog unit of an input means "no unit" (empty, absent, `bool`, `enum`, ...) |
| `EVENT_RULE_UNIT_MISMATCH` | the rule's unit differs from the catalog's after both are mapped (a missing rule unit is a mismatch) |

### Units

Rule and catalog units are both mapped before comparing, then compared as exact text, so `PSI` and
`psi` differ.

| Unit | Compares as |
|---|---|
| `%` | `percent` |
| `°C` | `Celsius` |
| `deg`, `deg/s` | `degrees`, `degrees/s` |
| `m/s²` | `m/s^2` |
| `seconds`, `hrs` | `s`, `h` |
| `L/h` | `l/h` |
| `bool`, `enum`, `count`, `level`, empty, absent | no unit |
| anything else | itself (`mph` doesn't match `km/h`, `°F` doesn't match `Celsius`, `PSI` doesn't match `kPa`) |

Valid ranges include both ends (`valid_min <= v <= valid_max`; NaN and infinities are invalid).
Readings outside the range are ignored for windows and counted (`CriticalEventInvalidReadings`).
Tire pressures use 6.89 to 551.58 kPa (1 to 80 PSI), so a 0 dropout reading is ignored.

### Tables

| Table | Keys | Properties |
|---|---|---|
| `cms-<stage>-critical-event-rules` | partition key `event_id` | point-in-time recovery, deletion protection, retained on stack delete; writes only by `cms-<stage>-critical-event-rules-seeder-<region>` |
| `cms-<stage>-critical-events` | partition key `vehicleId`, sort key `episodeKey` | point-in-time recovery, deletion protection, retained on stack delete, AWS-managed encryption, stream `NEW_IMAGE`; writes only by `cms-<stage>-critical-event-engine-<region>` |

The episodes table name leaves out `storage-` on purpose, so the shared Flink role's
`cms-*-storage-*` write grant can't match it.

SSM parameters `/cms/<stage>/critical-events/table-name` and `/cms/<stage>/critical-events/stream-arn`
carry the episodes table name and stream ARN. AVX reads them at deploy time only.

The engine also reads `cms-<stage>-signal-catalog`, the vehicles table (fuel type, fleet type),
`cms-<stage>-model-manifest` (powertrain), `cms-<stage>-storage-geofences` and
`cms-<stage>-storage-fleet-locations` (known places and fences).

### Episode item

Sort key `EP#<event_id>#<openedAtCarMs>`; geofence episodes use `EP#<event_id>@<geofenceId>#<openedAtCarMs>`.

| Field | Notes |
|---|---|
| `vehicleId`, `episodeKey` | keys |
| `alertCode` | the rule's `alert_code`. AVX reads this name |
| `detectedAt` | processing time of the match (ms) |
| `openedAtCarMs` | car time of the matching reading |
| `expiresAtMs` | `detectedAt + max_open_ms` |
| `completingArrivalMs`, `completingKafkaTimestampMs` | processing and Kafka time of the completing reading |
| `form` | form that opened it; `default` for a row without `forms` |
| `matchedLabel` | the matched term's label, such as the wheel (`FL`, `FR`, `RL`, `RR`) |
| `evidence` | readings in the matched windows: `signalId`, `field`, `carTimeMs`, `value`, `window` (`last` or `prev`), `windowStartMs`. No location. At most 100 readings and 64 KB |
| `windows` | per windowed signal: `signalId`, `periodMs`, `prevStartMs`, `prevAvg`, `lastStartMs`, `lastAvg`, `delta` (last − prev). Never cut |
| `evidenceTruncated`, `evidenceCount` | set when evidence was cut; the count before cutting |
| `confidence` | always `rule` (a fixed rule matched, not a guess) |
| `engineVersion` | `critical-event-engine/1` |
| `ruleVersion` | the rule's version, for reproducing a match |
| `inputsHash` | SHA-256 over the evidence readings; a replay that gives the same hash is the same episode |
| `notified`, `notifiedAt` | false when opened from old or out-of-order data; set true (with the time) by the first fresh, in-order match |
| `status` | `OPEN`, `CLEARED`, `EXPIRED` (open past `max_open_ms`) or `CLOSED_BY_OPERATOR` |
| `closedAtCarMs`, `closedAtMs` | empty while open |
| `trigger` | `cloud`, or `car` when a car upload's re-check opened it |
| `campaignSyncId`, `carTriggerSampleCount` | car-triggered episodes only: the `cms-critical-*` campaign and how many uploaded samples the re-check applied |
| `alertGroup` | the resolved group key; absent when the row has no `alert_group` |
| `knownPlace` | stranded only: `{inside, nearestKind: depot/home/dealer/null, nearestDistanceM}` (rounded to 100 m). Never coordinates |

Geofence episodes also carry `eventId`, `geofenceId`, `fenceName` and `family`.

### Marker item

One per car and event, sort key `OPEN#<event_id>`. It holds `openEpisodeKey` (the episode it keeps
open), `status`, `notified`, `expiresAtMs`, `form`, `openedAtCarMs` and `ruleVersion`. The engine
reads markers back after a restart.

Opening is one transaction: the episode is written only if that key doesn't exist, and the marker
only if there is none or it is not `OPEN`. An `OPEN` marker past `expiresAtMs` is closed `EXPIRED`
first and then replaced. Notifying is conditioned on `notified = false`, so it happens once.

### Coverage item

One per car and event, sort key `COV#<event_id>`. Written when the verdict changes and has held for
two windows, at most once per car and event per 5 minutes.

| Field | Notes |
|---|---|
| `ruleVersion` | rule version at write |
| `formInUse` | the selected form, or empty when none can run |
| `forms` | per form: `state`, `reason`, `lastSeenAtCarMs` (per signal), `medianIntervalMs` (per signal, last 20 intervals) |

`state` is `RUNNABLE`, `TOO_SLOW` (median interval above `max_interval_ms`), `NOT_RECEIVED` (fewer
than 3 readings, or not seen within 3 × `max_interval_ms` of the car's newest reading) or
`NOT_APPLICABLE` (the rule doesn't apply, with a reason such as `powertrain EV`). The API reports
`SIGNAL_MISSING` when an input was last seen more than 24 hours ago. `reason` is what was observed,
for example "per-wheel tire temperatures not received", never what a manifest claims. The car column
(see [Rules that run in the car](#rules-that-run-in-the-car)) is not stored: the route works it out
from the car's model, its campaign status rows and its agent version.

### Car trigger item

One per car and car-form event, sort key `CARTRIG#<event_id>`, for uploads the cloud rule didn't
confirm. It holds the latest such upload (`triggerCarMs`, `campaignSyncId`, `sampleCount`, `reason`),
`count` (added on every write), `firstSeenAtMs` and `notified: false`. It is written at most once per
car and event per `max(1000 ms, the rule's history)` (in processing time; `carTriggerMinIntervalMs`); uploads in between
are counted (`CarTriggerHistoryThrottled`) and added to the next write's `count`.

### Freshness, car time and rate limit

- **Fresh**: with `lagMs = processing time − car time`, a match notifies only when
  `-5 000 <= lagMs <= 60 000` (`FUTURE_TOLERANCE_MS`, `FRESHNESS_CUTOFF_MS` in
  `CriticalEventEngine`). Other matches open the episode with `notified: false` and are counted
  (`CriticalEventStaleMatches`).
- **Car time** of a record is `vehicleTime`, else `timestamp`. A reading's own car time is
  `signalTimes[field]` when present. No Flink watermarks, so one car's lag never holds back another.
- **In order**: a match notifies only when its record is not older than the car's newest record.
- **Rate limit**: a record less than 1 000 ms after the car's newest record is dropped and counted
  (`CriticalEventRateLimited`). Older, stored-and-forwarded records pass.
- **State** is kept per car and rule, with a 7-day expiry. The engine sends nothing downstream; the
  table is the record.

### Windows

Windows are per car, rule, signal and period, back to back on car time, starting at
`floor(carTime / period) * period`.

| Reading at car time `t` | Effect |
|---|---|
| first reading | the collecting window starts at `floor(t/P)*P` |
| `t` in the next window | prev ← last; last ← collecting |
| `t` two or more windows later | last ← undefined; prev ← collecting |
| `t` before the collecting window | ignored for windows (late) |

A closed window counts only with at least 2 readings; otherwise `last_window_*` and
`prev_last_window_*` are undefined, and undefined never matches. So a drop is never measured across
a car that was off for a whole window.

The last/prev handling follows FleetWise Edge v1.3.5's `updateWindow`, with deliberate differences:
it uses each reading's car time, not the receive clock; aligns windows to the epoch, not the first
reading; puts a reading in the window containing its car time; keeps the first reading; and closes
a window only on a later reading of the same signal, not on a timer.

A term is evaluated only when a record closed one of its windows or changed one of its latest
values. If it is true, that record is the completing reading, and its car time for freshness is the
latest car time among its readings of the term's signals.

### Forms

A row without `forms` has one form named `default`. Tire overheating has `per_wheel`, then
`car_wide`.

- **Runnable**, checked on every record: each input has at least 3 readings, was seen within
  3 × `max_interval_ms` of the car's newest record, and has a median interval (last 20 readings) no
  more than `max_interval_ms`.
- **Selection**: the first runnable form in order. From none, it is selected at once; a switch
  between forms (or to none) waits until the new choice has held for 2 consecutive 60-second
  windows (`CriticalEventFormSwitches`).
- Window state is kept for every form, so a switch needs no warm-up.
- Only the selected form opens an episode. A fresh, in-order match under any runnable form can mark
  an open, not-yet-notified episode as notified. The clear rule is the episode's form's while it can
  run, else the selected form's; with none runnable only `max_open_ms` closes it.

### `hold` rules

A `hold` rule matches when its condition (or one labelled term) has been true on every evaluation
for at least `hold_ms` of car time, with at least 2 true evaluations and no gap between evaluations
longer than the largest `max_interval_ms` of its inputs. A false or unknown evaluation resets the
hold; a gap restarts it at the reading after the gap. The completing reading follows the same
freshness rule. A rule version change resets holds.

### `absence` rules

An `absence` rule has one top-level `condition`, `absence_ms` and no forms. It matches when the car's
last reading had the condition true and then no record carrying an input of any loaded rule arrived
for `absence_ms`. Records without such a reading (door events, state messages) don't count as the car
talking, because a crashed car's telematics may keep sending them. Each input-carrying reading re-arms
or cancels a processing-time timer, so only the latest one can fire. The match notifies only if
`now − (last true reading's car time + absence_ms)` is within the 60-second freshness cutoff;
otherwise it is stale. FleetWise Edge uploads buffered samples late, so on an FWE car a silence has to
last somewhat longer than `absence_ms` before the engine sees it. A car can't run an `absence` rule
(coverage `NOT_CAR_EXPRESSIBLE`).

### Powertrain gate

The engine looks up a car's powertrain from its model's row in `cms-<stage>-model-manifest`
(`ICE_GASOLINE`, `ICE_DIESEL` → `ICE`; `HYBRID`; `EV`). Only for a car with no model row, it uses the
registry `fuelType` (`electric`/`ev`/`bev` → `EV`, `hybrid` → `HYBRID`, other non-empty → `ICE`).
Unknown on both: the rule runs. A car that doesn't qualify isn't evaluated, and its coverage reads
`NOT_APPLICABLE` with a reason such as `powertrain EV`.

### Alert groups

Episodes carry `alertGroup` when the row has `alert_group`: `tire:<wheel>` (fast leak, tire
overheat, blowout), `engine_temp` (engine overheating fast), `engine_oil` (oil pressure lost),
`battery_thermal` (EV battery heating fast), `crash` (both crash rows). Fault-code groups live in AVX
(`agents/supervisor/alert_groups.py`): P0217 → `engine_temp`, P0A80 → `battery_thermal`, C2206 →
`tire` (no wheel, so it matches every `tire:<wheel>`).

AVX speaks one instruction per group per 10 minutes while the earlier member is open; later members
are mentioned as status, not pushed. Only a member whose instruction was actually spoken starts the
10 minutes. A stricter instruction is always spoken, in this order: `exit_vehicle`, `stay_call_911`,
`brake_emergency`, `pullover_stop_engine`, `pullover_safe_location`. CMS records every member.

### Event rows

| Row (`critical_event.*`) | Alert code | Instruction template | Type | Inputs (VSS 6.1 IDs) | Starting rule | Group |
|---|---|---|---|---|---|---|
| `tire_fast_leak` | `EVT_TIRE_FAST_LEAK` | `pullover_safe_location` | condition | pressures 196, 199, 202, 205 | a wheel drops ≥ 14 kPa between 60 s windows. Clear: all ≥ 193.05 kPa (28 PSI) for 2 min; expiry 24 h | `tire:{label}` |
| `engine_overheat_fast` | `EVT_ENGINE_OVERHEAT_FAST` | `pullover_stop_engine` | condition | coolant 257 | rise ≥ 4 °C per window and ≥ 110 °C. Clear: < 104.44 °C (220 °F) for 5 min; expiry 12 h | `engine_temp` |
| `tire_overheat` | `EVT_TIRE_OVERHEAT` | `pullover_safe_location` | condition | forms `per_wheel` (197, 200, 203, 206 + pressures), `car_wide` (211 + pressures) | see examples | `tire:{label}` |
| `oil_pressure_lost` | `EVT_OIL_PRESSURE_LOST` | `pullover_stop_engine` | hold 5 s | oil 55, RPM 56 | oil < 49.99 kPa and RPM > 500 | `engine_oil` |
| `charging_system_failed` | `EVT_CHARGING_FAILED` | `pullover_safe_location` | condition | 12 V 45, ignition 60, speed 66 | ignition on, speed > 8.05 km/h, 12 V 60 s average < 12.0 and below the previous 60 s | — |
| `ev_battery_heating_fast` | `EVT_BATTERY_HEATING_FAST` | `exit_vehicle` | condition | forms `max` 279, `average` 278 | rise ≥ 3 °C per window and ≥ 55 °C | `battery_thermal` |
| `drive_overheat_motor` | `EVT_DRIVE_OVERHEAT` | `pullover_stop_engine` | condition | motor 255 | rise ≥ 4 °C and ≥ 110 °C | — |
| `drive_overheat_transmission` | `EVT_DRIVE_OVERHEAT` | `pullover_stop_engine` | condition | transmission 64 | rise ≥ 4 °C and ≥ 110 °C | — |
| `stranded` | `EVT_STRANDED` | roadside notice | hold 3 min | speed 66, hazards 139 | speed < 1.61 km/h and hazards on, outside known places | — |
| `running_dry_fuel` | `EVT_RUNNING_DRY` | roadside notice | condition | fuel 59, speed 66 | ≤ 3 % and speed > 8.05 km/h | — |
| `running_dry_soc` | `EVT_RUNNING_DRY` | roadside notice | condition | charge 276, speed 66 | ≤ 3 % and speed > 8.05 km/h | — |
| `dead_12v_parked` | `EVT_12V_LOW_PARKED` | roadside notice (owner) | hold 30 min | 12 V 45, ignition 60 | ignition off and 12 V < 11.8 V | — |
| `crash_stopped` | `EVT_CRASH_STOPPED` | `stay_call_911` | condition, car form | crash 1407, speed 66 | crash signal 1 and speed < 3.2 km/h. Clear: crash signal 0 for 1 min; expiry 12 h | `crash` |
| `crash_silent` | `EVT_CRASH_STOPPED` | `stay_call_911` | absence 30 s | crash 1407 | crash signal 1, then no reading for 30 s. Clear and expiry as `crash_stopped` | `crash` |
| `tire_blowout` | `EVT_TIRE_BLOWOUT` | `pullover_safe_location` | condition, car form | pressures 196, 199, 202, 205, vibration 1401 | a wheel drops ≥ 70 kPa between 2 s windows and vibration max ≥ 1.5 g. Car: any pressure max < 100 kPa over 3 s, pressures sampled every 500 ms. Clear: all ≥ 193.05 kPa for 2 min; expiry 24 h | `tire:{label}` |
| `wheel_vibration_severe` | `EVT_WHEEL_VIBRATION` | `pullover_safe_location` | condition, car form | vibration 1401, speed 66 | 10 s window minimums: vibration ≥ 1.0 g and speed > 30 km/h. Clear: vibration < 0.5 g for 1 min; expiry 12 h | — |
| `engine_stalled_moving` | `EVT_ENGINE_STALLED` | `pullover_safe_location` | condition, car form | RPM 56, speed 66, ignition 60 | 3 s window: RPM max < 100, speed min > 25 km/h, ignition on. Clear: RPM ≥ 500 for 1 min; expiry 12 h | — |

<!-- verify: python3 -c "import sys;sys.path.insert(0,'deployment/scripts');import seed_critical_events as s;[print(r['event_id'],r['rule_type'],r.get('alert_group'),'car_form' in r) for r in s.ROWS if s.ROW_STAGES.get(r['event_id'])=='2b']" -->

The car form of `crash_stopped`, `wheel_vibration_severe` and `engine_stalled_moving` is the same
condition as the cloud rule.

Powertrains: engine overheating fast `requires_engine`; oil pressure, transmission and fuel rows
`ICE`, `HYBRID`; battery, motor and charge rows `EV`, `HYBRID`; engine stalled while moving `ICE`
only (a hybrid's engine stops while moving by design). Drive overheating and running dry
ship as two rows each because the two halves need different powertrains; each pair shares an alert
code. The earlier rows' starting values were set in imperial units (for example 3 PSI for a fast
leak, 10 °F for engine overheating) and have since been tuned and converted.

### Roadside notices

`EVT_STRANDED`, `EVT_RUNNING_DRY` and `EVT_12V_LOW_PARKED` are a separate kind in AVX: no urgent
instruction, the `service` consent class, the normal rate limits and a softer card in the iOS app.
`dead_12v_parked` addresses the owner; the other two address the driver. The texts were approved on
2026-12-12 and live in AVX `agents/supervisor/roadside_notices.py`. A new or changed text carries
`Q-I-PLACEHOLDER: <intent>` until approved, and AVX's `test_no_q_i_placeholder_in_shipped_texts`
fails on it.

### Geofence rules

Fences live in `cms-<stage>-storage-geofences`. The engine reloads the fence list every minute
(`FenceSource.REFRESH_INTERVAL_MS`) and re-reads the geofence rule rows on each reload, so rows seeded
after the job starts take effect within one reload. The first load runs when the job starts; later
reloads run on a background thread (`fence-source-reload`, one load at a time), so a slow scan of a
large fence table doesn't hold up the records the engine is processing, which keep using the last good
list. After 10 minutes with no reload attempt, the next one runs inline. A failed or empty read loads
nothing rather than a partial fence list. More than 10 000 active fences (`FenceSource.MAX_ROWS`)
refuses the whole load the same way: the last good list stays in use and `FenceSourceStale` counts.
Fences are evaluated only from a good load less than 10 minutes old (`FenceSource.STALE_LIMIT_MS`)
that was parsed with the rule bounds of all five rule types; otherwise fence coverage is
`NOT_RECEIVED` and `FenceSourceStale` counts. A car is checked against at most 50 fences
(`FenceSource.MAX_FENCES_PER_CAR`: its own, its fleet's and every-car fences, oldest first); the rest
count `GeofenceExcessFences` and their coverage reason is `more than 50 fences`. Each fence rule may carry active hours (days and a
start and end time, which may cross midnight).
<!-- verify: grep -n "REFRESH_INTERVAL_MS =\|STALE_LIMIT_MS =\|MAX_ROWS =\|MAX_FENCES_PER_CAR =\|OVER_CAP_REASON =\|RELOAD_THREAD_NAME =\|size() > MAX_ROWS\|return parsedWithAllRuleTypes" modules/flink/src/main/java/com/cms/telemetry/criticalevents/geofence/FenceSource.java; grep -n "staleCount() + fenceSource.overCapCount()\|\"GeofenceExcessFences\"" modules/flink/src/main/java/com/cms/telemetry/criticalevents/CriticalEventEngine.java -->

| Row (`critical_event.*`) | Alert code | Severity | Told to | Parameter bounds |
|---|---|---|---|---|
| `geofence_enter` | `EVT_GEOFENCE_ENTER` | info | fleet | — |
| `geofence_exit` | `EVT_GEOFENCE_EXIT` | info | fleet | — |
| `geofence_dwell` | `EVT_GEOFENCE_DWELL` | info | fleet | `minutes` 5 to 1440 |
| `geofence_speed` | `EVT_GEOFENCE_SPEEDING` | high | driver | `limit_kph` 5 to 130 |
| `geofence_missed_arrival` | `EVT_GEOFENCE_MISSED_ARRIVAL` | info | fleet | `window_minutes` 1 to 720 |
| `vehicle_moved` | `EVT_VEHICLE_MOVED` | high | owner or fleet, from the vehicle row's `attributes.fleetType` | — |

**Missed arrival.** An `arrival` rule is allowed only on a fence scoped to one car (the commands API
refuses it on a fleet fence) and needs the fence's time zone. Its window is the rule's days, `start`
and `end` (at most 12 hours). The engine keeps one processing-time timer per car, at the earliest
upcoming window end across that car's arrival fences, and re-registers it on each record, so a car
that stops sending still gets its deadline for up to 7 days (`CriticalEventEngine.STATE_TTL_MS`). At the
deadline, if the car was inside the fence at some point in the window, nothing happens; otherwise the
engine opens `geofence_missed_arrival@<geofenceId>`. Nothing opens in two cases:

- The engine didn't track the car against the fence from before the window's start: after a cold
  start, or when the fence or its rule was created or edited during the window. That window raises
  nothing; the next one is judged.
- The car's last location is more than 7 days old. Its timer is dropped until the car reports again.

The episode notifies only when the timer fires within 60 seconds of the deadline; a timer that fires
late (for example, the job was down at the deadline) opens it with `notified: false`. Evidence carries
`deadlineMs`, `windowStartMs`, `distanceToFenceM` (rounded to 100 m), `lastLocationAgeMs` and
`locationStale` (true when the car's last location is more than 30 minutes old, or it has none), and no
coordinates. The episode closes when the car enters the fence, or at the next window's start
(`modules/flink/src/main/java/com/cms/telemetry/criticalevents/geofence/ArrivalEvaluator.java`).
<!-- verify: grep -n "NOTIFY_WITHIN_MS =\|LOCATION_STALE_MS =" modules/flink/src/main/java/com/cms/telemetry/criticalevents/geofence/ArrivalEvaluator.java; grep -n "STATE_TTL_MS = \|now - (long) loc\[2\] > STATE_TTL_MS\|getTrackedSinceCarMs() <= start\|getFenceVersion() != f.version) continue" modules/flink/src/main/java/com/cms/telemetry/criticalevents/CriticalEventEngine.java; grep -n "arrival rules are allowed on vehicle-scoped fences only" services/commands/geofence_validation.py -->

**Vehicle moved with the ignition off.** `vehicle_moved` needs no fence. In the cloud it opens when
the ignition is off for a 60-second hold of at least 2 readings while the car moves (speed above 5 mph,
or more than 200 m from where it was parked; with no ignition-on reading seen since a cold start there is no
parked position, so only speed can open it). The row also carries a `car_form`, so
`make critical-campaigns` puts a `cms-critical-vehicle_moved` campaign on FleetWise Edge cars: the car
uploads its ignition and speed samples for 62 seconds after it starts moving with the ignition off
(`signal(60) == 0 AND signal(66) > 8.05`, at most one upload per 62-second collection, with a 1-second
trigger interval because FWE starts the interval each time it loads the car's campaigns), and the engine re-checks
the cloud rule on that upload as for any [car rule](#rules-that-run-in-the-car). An episode opened
this way carries `trigger: car`.
<!-- verify: python3 -c "import sys;sys.path.insert(0,'deployment/scripts');import seed_critical_events as s;print([r['car_form'] for r in s.ROWS if r['event_id']=='critical_event.vehicle_moved'])"; grep -n "HOLD_MS =\|ANCHOR_DISTANCE_M =\|SPEED_THRESHOLD_MPH =" modules/flink/src/main/java/com/cms/telemetry/criticalevents/geofence/VehicleMovedEvaluator.java -->

**Simulator.** `services/simulation/realtime_telemetry_simulator.py --scenario <name>` plays scripted
fence drives around one circle (`--fence-lat`, `--fence-lon`, `--fence-radius-m`; the depot position
and 500 m by default): `fence_route` (through the fence; `--fence-gps-jump` adds a one-reading jump),
`fence_dwell` (`--fence-dwell-min`), `fence_speeding` (`--fence-speed-limit-mph`), `towed` (parked,
ignition off, then 5 minutes moving at 8-15 mph) and `missed_arrival` (parked 2 km outside,
`--fence-deadline-min`). In FleetWise Edge (CAN) mode, `towed` holds the car's CAN bus and repeats each
reading at its frame's DBC cycle time, so the `cms-critical-vehicle_moved` upload carries samples at the
bus rate rather than one per 15-second tick.
<!-- verify: grep -n "^GEOFENCE_SCENARIO_NAMES\|^CE_HOLD_SCENARIO_NAMES\|add_argument('--fence" services/simulation/realtime_telemetry_simulator.py -->

### Security controls

- **Rule writes**: the rules table's resource policy denies `PutItem`, `UpdateItem`, `DeleteItem`,
  `BatchWriteItem` and the PartiQL write actions to every principal except
  `cms-<stage>-critical-event-rules-seeder-<region>`. Only single sign-on roles in the same account
  can assume the seeder role. `seed_critical_events.py --apply` on a prod stage needs
  `--confirm-prod <account-id>`.
- **Episode writes**: the episodes table's resource policy denies the same actions to everyone
  except `cms-<stage>-critical-event-engine-<region>`. Readers (main_api, AVX) get read actions
  only; the stream goes to AVX's consumer.
- **Engine role**: no managed policies. MSK: `kafka-cluster:Connect`; `DescribeTopic` and `ReadData`
  on `cms-telemetry-preprocessed`; `DescribeGroup` and `AlterGroup` on its own consumer group
  (`critical-event-engine-group`). DynamoDB: `PutItem`, `UpdateItem`, `GetItem`, `Query` and
  `ConditionCheckItem` on the episodes table; `Scan` on the rules and signal catalog tables;
  `GetItem` on vehicles and model manifests; `Query` and `Scan` on geofences; `Query` on fleet
  locations.
- **Spoken text**: AVX keeps `agents/supervisor/p0_first_sentences.json`, byte-tested against its
  templates. CMS keeps a copy with the AVX commit it came from
  (`modules/connected_services_ui/src/data/p0FirstSentences.avx-commit`).
  `scripts/check-p0-sentence-copies.sh [AVX_REPO] [AVX_REF]` checks that copy, `evt_codes.json`, and
  the code-to-template map in `critical_events_routes.py` against AVX.
- **Untrusted car input**: a car's identity comes from its AWS IoT Core X.509 certificate, but a
  faulty or forged car can still send false fresh readings. See the limits under
  [Safety guards](#safety-guards).
- **Car campaigns**: `campaign_names.py` makes the campaign API refuse any `cms-critical-*` name (any
  case) on create, validate, estimate, update, delete, assign and unassign; main_api's fleet campaign
  assign and vehicle create with a `campaignTemplateRef` refuse it too.
  `attach_critical_campaigns.py` is the only writer: it refuses compiled rows that weren't checked by
  the Java validator, writes only `cms-critical-*` rows, never touches a row carrying `sourceFleetId` or
  `decoderManifestId`, and needs `--confirm-prod <account-id>` on a prod stage. A car upload's samples
  per input are bounded (`CarTriggerSamplesDropped` counts the excess), and the engine re-checks only
  rules that are enabled and carry `car_form`.
- **Evidence size**: at most 100 readings and 64 KB per episode. Markers and notification never
  depend on evidence.
- **Fleet scoping**: the per-vehicle route checks the car's fleet with main_api's
  `_deny_vehicle_out_of_scope`. The fleet-wide routes tell "no scope" (`None`) from "an empty set
  of cars" by identity, never by truthiness, so an empty scope returns nothing without a read.
- **Replay fixtures**: drives exported from staging live under
  `modules/flink/src/test/resources/critical-events/replay-staging/` with random IDs, are listed in
  `.publish-exclude`, and `CriticalEventReplayTest` refuses any VIN-shaped string. The
  simulator-generated fixtures under `critical-events/replay/` carry no VIN, location or account ID.

### Monitoring

Four alarms on the Flink alarms topic: failed checkpoints, `CriticalEventWriteFailures`,
`EventRulesRefused` and `CriticalEventRulesLoaded` (below 1). Other counters:
`CriticalEventInvalidReadings`, `CriticalEventInvalidRecords`, `CriticalEventStaleMatches`,
`CriticalEventRateLimited`, `CriticalEventFormSwitches`, `CriticalEventKnownPlaceSuppressed`,
`CriticalEventKnownPlaceUnchecked`, `CriticalEventOnsetSuppressed` and `FenceSourceStale`. Fences
have their own counters, none alarmed: `GeofenceRulesRefused`, `GeofenceColdStartUnknown`,
`GeofenceExcessFences`, `GeofenceAddresseeUnresolved`, `GeofenceFleetUnknown`,
`GeofenceEvaluationFailed` and `GeofenceFutureReadingsSkipped`. Car
uploads have their own counters, none alarmed: `CarTriggerNotConfirmed`, `CarTriggerUnknownCampaign`
(an upload for a rule that is off or missing), `CarTriggerSamplesDropped`, `CarTriggerRefused`,
`CarTriggerStale`, `CarTriggerHistoryThrottled` and `CarTriggerHistoryWriteFailures`.

### Java interfaces

**RuleSource** (`RuleSource.java`):

| Method | Purpose |
|---|---|
| `void open() throws Exception` | loads the first snapshot; bad rows are refused and counted, not thrown |
| `Snapshot current(long nowMs)` | the current snapshot, reloaded when the refresh interval has passed; never null |

A `Snapshot` carries `List<EventRule> rules` (validated), `SignalCatalog catalog`, `int refusedCount`
and `long loadedAtMs`.

**EpisodeStore** (`EpisodeStore.java`; every method may throw `EpisodeStoreException`):

| Method | Purpose |
|---|---|
| `OpenResult open(Episode episode, long nowMs)` | writes episode and marker in one transaction; returns the outcome and, if already open, the existing marker |
| `boolean promote(String vehicleId, String eventId, String episodeKey, long notifiedAtMs)` | sets `notified = true` if it was false; true only if this call did it |
| `boolean close(String vehicleId, String eventId, String episodeKey, Episode.Status status, long closedAtCarMs, long closedAtMs)` | closes episode and marker; true only if this call did it |
| `List<Marker> openMarkers(String vehicleId)` | a car's open markers, read back after a restart without a snapshot |
| `void putCoverage(CoverageItem item)` | writes the `COV#<eventId>` item |

### Worked examples

Signal IDs and units are those of the seeded rows. Readings every 15 seconds, 60-second windows,
car time in seconds from the start of the drive.

**Fast tire leak.** Term FL: `prev_last_window_avg(signal(196), 60000) - last_window_avg(signal(196), 60000) >= 14`
(one term per wheel).

| Car time | FL kPa | Effect |
|---|---|---|
| 0, 15, 30, 45 | 220 | collecting [0, 60) |
| 60 | 172 | closes [0, 60): last = 220, prev undefined, so the term is undefined |
| 75, 90, 105 | 172 | collecting [60, 120) |
| 120 | 165 | closes [60, 120): prev = 220, last = 172; 220 − 172 = 48 ≥ 14: **match**, label FL |

The reading at 120 s completes the match. If it is fresh (between 5 s ahead and 60 s behind now)
and in order, episode `EP#critical_event.tire_fast_leak#120000` opens with `notified: true`, with
marker `OPEN#critical_event.tire_fast_leak`. Otherwise it opens with `notified: false`, and the next
fresh, in-order match marks it notified.

**Engine overheating fast.** `last_window_avg(signal(257), 60000) - prev_last_window_avg(signal(257), 60000) >= 4 AND last_window_avg(signal(257), 60000) >= 110`.

| Window | Coolant °C | Average |
|---|---|---|
| [0, 60) | 106, 107.5, 109, 110.5 | 108.25 |
| [60, 120) | 113, 115, 117, 119 | 116 |

The reading at 120 s closes [60, 120): rise 7.75 ≥ 4 and 116 ≥ 110: **match**, no label. A cold
start (20 → 90 °C) rises fast but stays under 110 °C. Fault code P0217 still fires on its own above
125 °C (257 °F).

**Tire overheating, `per_wheel`.** Term FL: FL temperature (197) rises ≥ 5.5 °C per window, its last
window is ≥ 71.11 °C (160 °F), and FL pressure (196) drops ≥ 6 kPa between the same two windows.

| Window | FL temperature | FL pressure |
|---|---|---|
| [0, 60) | 65.5 °C average | 220 kPa average |
| [60, 120) | 74 °C average | 212 kPa average |

8.5 ≥ 5.5, 74 ≥ 71.11 and 8 ≥ 6: **match**, label FL, evidence label "overheating". Clear: all four
wheel temperatures below 60 °C (140 °F) for 5 minutes; expiry 12 hours.

**Tire overheating, `car_wide`.** Same terms with the car-wide maximum tire temperature (211, in °F:
rise ≥ 10 °F, at least 160 °F) in place of each wheel's, for a car that doesn't send per-wheel
temperatures or sends them too slowly. With 211 rising from 150 to 165 °F and FL pressure from 220 to
212 kPa, the FL term matches. The hot tire may not be FL, so the evidence labels FL "pressure fell".
Coverage shows `formInUse: car_wide` and, for `per_wheel`, the reason, for example "per-wheel tire
temperatures not received". Clear: 211 below 140 °F for 5 minutes.

**Hold (oil pressure lost).** Inputs 55 (kPa, `max_interval_ms` 32 000) and 56 (rpm, 32 000).
Readings at 0 s (oil 310, RPM 2000: false), 15 s (oil 41, RPM 1800: true, the hold starts) and 30 s
(oil 34, RPM 1500: true; held 15 s ≥ 5 s with 2 true evaluations). The episode opens at 30 s, with
the 30 s reading as the completing reading. Had the 30 s reading been missing and the next arrived
at 50 s, the 35 s gap (more than 32 s) would reset the hold, which would restart at 50 s.
