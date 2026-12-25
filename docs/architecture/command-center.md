# Command Center

The Command Center is the Connected Services (CS) portal's start page (`/`). It tells a carmaker's
operations team, at a glance, which areas need attention: safety, software updates (OTA),
connectivity, data collection, quality, recalls and warranty. Each area is a tile with a state, one
headline number, up to three supporting figures and a link to the screen that owns the data.

Every number comes from a deployed table or cache. The page has no sample data and no activity feed.
When a source can't be read, the tile says so; it never shows a made-up zero.

Code: `services/command_center/` (see its [README](../../services/command_center/README.md)).
Infrastructure: `deployment/stacks/ui_stack.py`. Deploying:
[deployment-reference.md § Command Center](../deployment-reference.md#command-center-cs-portal).

## What the tiles show

| Tile | Built | Headline | Opens |
|---|---|---|---|
| Safety | Yes | Critical events opened in the last 24 hours | Critical events list, last 24 hours |
| OTA | Yes | Active OTA campaigns | Rollout monitor (one campaign, if only one is at issue) |
| Connectivity | Yes | Cars silent for over 24 hours | Vehicles list, filtered to silent cars |
| Data collection | Yes | Cars behind on an active campaign | Data collection campaigns, filtered to behind |
| Quality | Yes | Rising fault signals | Quality signals, filtered by the tile's own rule |
| Recall | Yes | Open recall campaigns | No link. The route sends "Managed in Fleet Intelligence" in `managed_in`; the CS portal does not show it (p431) |
| Warranty | Yes | USD recovered this year | No link. The route sends "Managed in Fleet Intelligence" in `managed_in`; the CS portal does not show it (p431) |
| Service | No | — | — |
| Build | No | — | — |
| Order | No | — | — |

Service, Build and Order always read "not connected". Each names what it would need: a count from
the dealer management system (DMS) of repair orders opened from platform recommendations (Service),
the factory build record (Build) and the order book (Order).

Supporting figures:

| Tile | Supporting figures |
|---|---|
| Safety | Open now · Alerted (sent to the driver's assistant) · Geofence (open, high) |
| OTA | Halted waves · Stalled cars · Cars completed (%) |
| Connectivity | Connected now · Active cars · Never connected |
| Data collection | Active campaigns · Cars healthy |
| Quality | Signals above attention · Top code family · Vehicles affected |
| Recall | Unremedied cars · Do-not-drive campaigns · Park-outside campaigns |
| Warranty | Claim candidates · Coverage expiring in 30 days · Paid claims this year |

<!-- verify: grep -n '_sup("' services/command_center/thresholds.py -->

"Alerted" means CMS sent the alert to the driver's assistant. Delivery to the phone is not confirmed
here. Geofence episodes are counted on their own line, and only `high` ones (speeding in a fence, or
the car moving with the ignition off) can push Safety to "action needed".

### Tile states

Tiles are sorted by state, most urgent first:

1. **Action needed** (`action`)
2. **Attention** (`attention`)
3. **Unavailable** (`unavailable`): the source could not be read. The headline is empty and the
   tile says when it last had good data.
4. **OK** (`ok`)
5. **Not connected** (`not_connected`): the integration isn't there on this deployment.
6. **Not in your role** (`not_in_role`): the caller may not see this figure.

A tile is also marked **stale** (greyed, "as of <time>", never OK) when its data is older than twice
its refresh interval, or the source's own maximum age if that is shorter: 10 minutes for the
5-minute tiles and 2 hours for Quality, Recall and Warranty.

## How it works

```
Every 5 minutes (EventBridge)
  → refresher Lambda
      reads published tables and caches, one reader per tile
      writes a snapshot to the dashboard metrics cache table
CS portal Command Center page
  → GET /api/v1/command-center   (Cognito sign-in)
  → API Lambda
      reads the latest snapshot, applies the thresholds, returns ten tiles
```

<!-- verify: grep -n -A2 'self, "CommandCenterRefreshRule"' deployment/stacks/ui_stack.py; grep -n 'add_resource("command-center")' deployment/stacks/ui_stack.py -->

The refresher stores raw figures (counts and groups), not states. The API works out each tile's
state when the page asks, so changing a threshold is a config change and a deploy, with nothing to
recompute. The page calls the route once when it opens and every 5 minutes while it is visible.

If the snapshot is older than 30 minutes, missing or unreadable, the route still answers (HTTP 200)
with all ten tiles `unavailable`, so the page always shows ten tiles. If one source fails, only its
tile is affected, and the last good figures are kept.

Tiles never show a VIN, vehicle ID, fleet ID, driver or dealer, and neither do the logs or metrics.
Links carry filters only; the screen they open applies its own access rules.

## Who sees what

| Caller's groups | Sees | Quality tile |
|---|---|---|
| `connected-services`, `product-engineer` or `platform-admin`, signed in to the CS portal | Whole population | Yes |
| `fleet-viewer` | Whole population | "Not in your role" |
| `fleet-operator`, `fleet-guest`, `dispatcher` | Only their own fleets | "Not in your role" |
| Anything else | Nothing (HTTP 403) | — |

<!-- verify: grep -n -A20 'def caller_scopes' services/command_center/scoping.py; grep -n '^MAKER_READ_GROUPS' services/command_center/_shared/_auth.py -->

The first row's whole-population view applies only to the CS portal's own sign-in tokens. The same
groups signed in through another app fall through to the fleet rules below it, and are refused
unless they also hold a fleet group.

For a caller with several fleets, the figures are added up across fleets before the state is
worked out; percentages are never averaged. A fleet caller with no fleets sees every tile as "not in
your role".

The CS portal also admits OTA-only groups (`sw-release-manager`, `ota-campaign-operator` and the
configurable OTA admin group). They land on the OTA screens, and the Command Center route returns
403 for them unless they also hold one of the first-row groups.

## Thresholds

The thresholds are in `deployment/config/command_center_thresholds.json`. As deployed:

| Tile | Attention | Action needed |
|---|---|---|
| Safety | ≥ 1 opened in 24 h, all now closed | ≥ 1 still open (or ≥ 1 open `high` geofence episode) |
| OTA | a wave with stalled cars above 2% of its admitted cars, or a failure rate at ≥ 50% of the campaign's halt threshold | ≥ 1 wave halted (a halted campaign counts as one halted wave) |
| Connectivity | silent cars ≥ 5% of active cars | ≥ 15% |
| Data collection | cars behind ≥ 5% of assigned cars | ≥ 20%, or a campaign with ≥ 10 assigned cars and none healthy |
| Quality | a signal rising ≥ 2.0× across ≥ 10 vehicles in 30 days | ≥ 3.0× across ≥ 25 vehicles |
| Recall | a campaign below 80% completion 60 days after its remedy was available | a do-not-drive or park-outside campaign below 100% completion 30 days after its remedy was available |
| Warranty | ≥ 1 claim candidate not filed | ≥ 1 candidate whose coverage expires within 30 days |

<!-- verify: python3 -c "import json; d=json.load(open('deployment/config/command_center_thresholds.json')); [print(k, v['attention'], v['action']) for k, v in d['tiles'].items()]" -->

Definitions:

- An **active** car was seen in the last 30 days.
- A **silent** car is not connected and was last seen more than 24 hours and at most 30 days ago. A
  car never seen counts as "never connected", not silent.
- A car whose campaign status is `PENDING` counts as **behind** only after 1 hour.

<!-- verify: grep -n '"silent_after_s"\|"active_within_s"\|"pending_grace_s"' deployment/config/command_center_thresholds.json -->

These values were approved as first drafted. An interim review on 2.9 days of recorded staging
states (2026-12-15) kept every threshold; only Safety changed state often enough to judge. A
review on a full week of states is due on or after 2026-12-19.

### Changing a threshold

1. Edit `deployment/config/command_center_thresholds.json`.
2. Copy it byte for byte to `services/command_center/command_center_thresholds.json`. The Lambdas
   read this bundled copy; Lambda's 4 KB environment limit rules out passing it as an environment
   variable.
3. Run the service tests: `python -m pytest services/command_center/tests -q`.
4. Deploy the UI stack (see [deployment-reference.md § Command Center](../deployment-reference.md#command-center-cs-portal)).

Synth checks the document with the Lambdas' own loader and fails if the two copies differ. A bad
document also stops the Lambdas from starting, so a bad edit never serves made-up states.

## What the links open

Two routes were added so the Connectivity and Safety links open a list whose total matches the
headline.

- **Vehicles list, by connection.** `GET /api/v1/fleet-intelligence/population/vehicles` returns a
  `connection` value per car (`connected`, `offline`, `silent_24h`, `never`) and accepts
  `?connection=<value>`. It uses the same connection rules as the tile, so the tile's silent count
  equals the filtered list's total. The CS Vehicles list has a "Connection status" column and filter.
  Contract: [population-api.md § 9.1](../../modules/connected_services_ui/docs/population-api.md#91-get-apiv1fleet-intelligencepopulationvehicles).
- **Critical event episodes.** `GET /api/v1/critical-events/episodes?window=24h&status=open|all`
  lists episodes for the Critical events page, which shows them below the rules list with an
  Open / All switch. `all` lists every episode opened in the last 24 hours; `open` lists every
  episode still open, at any age. Details in [Reference](#episodes-route).

The Data collection page accepts `?health=behind` and the Quality signals page accepts `?minRise=`
and `?minAffected=`.

## Monitoring

Four alarms notify the `cms-<stage>-ui-security-operators` SNS topic, both when they fire and when
they clear:

| Alarm | Fires when |
|---|---|
| `cms-<stage>-ui-command-center-snapshot-stale` | no refresher run completed in 30 minutes |
| `cms-<stage>-ui-command-center-provider-failing` | a tile's source failed in 3 consecutive 5-minute periods |
| `cms-<stage>-ui-command-center-refresh-slow` | a refresh took over 60 seconds |
| `cms-<stage>-ui-command-center-api-latency` | the API Lambda's p95 duration was over 600 ms in 15 minutes |

<!-- verify: grep -n -A10 'cloudwatch.Alarm(self, "CommandCenter' deployment/stacks/ui_stack.py | grep 'alarm_name\|threshold=\|evaluation_periods' -->

The latency alarm watches Lambda duration, not API Gateway latency, because method-level API Gateway
metrics are off on the shared stage. End-to-end latency is measured by the live check
(`services/command_center/tests/live_check.py`) and, when it is on, the API access log.

## Status

As of 2026-12-14, the tiles, route, refresher, alarms, both list routes and the OTA tile are on
`main` and deployed to staging.

The live check compares each tile with an independent read of its source. On staging it passed for
Connectivity, Data collection, Quality, Recall, Warranty and Safety. Safety's check is skipped when
there are no episodes in the last 24 hours; a skip is not a pass. The OTA check passed on
2026-12-14 at 21:58 UTC with two running campaigns (headline 2, "Halted waves" 0, matching a direct
read of the campaigns table, and no access errors in the refresher's logs). It can't be compared
with the OTA API's campaign list on staging, because the live check's user gets 403 from that API.
Client latency failed in the first two runs (p95 about 1.4 s) and passed in the third (p95 396 ms,
with the API access log on); the slow calls did not come back.

Not built yet:

- The Service tile's DMS feed, and the Build and Order tiles.
- A daily summary written by a scheduled agent above the tiles.
- CS portal Recall and Warranty lists, so those tiles get a link.
- Delivery confirmation for the Safety "Alerted" figure.
- Fleet-wide episode counting at production scale (an index or a daily counter written by the
  critical events engine).
- "Grounded cars" on the Recall tile.

## Reference

### Tile sources

| Tile | Source |
|---|---|
| Safety | `cms-<stage>-critical-events` (`EP#` items) |
| OTA | `cms-<stage>-ota-campaigns`, `cms-<stage>-storage-ota-vehicle-status` |
| Connectivity | vehicles table |
| Data collection | `cms-<stage>-vehicle-campaign-status` and the campaigns table |
| Quality | Fleet Intelligence (FI) signals cache in S3 |
| Recall | FI lifecycle recall cache in S3 |
| Warranty | FI lifecycle warranty cache in S3 |

<!-- verify: grep -n -A30 '^PROVIDERS' services/command_center/registry.py -->

Links, from `services/command_center/registry.py`: Safety
`/data-model/critical-events?window=24h&status=all`; OTA `/software/rollout` (plus
`?campaign=<id>` when one campaign is at issue); Connectivity `/vehicles?connection=silent_24h`;
Data collection `/data-model/data-collection-campaigns?health=behind`; Quality
`/diagnostics/quality-signals?minRise=<attention>&minAffected=<attention>`, filled from the
thresholds document.

The refresher always gets `OTA_CAMPAIGNS_TABLE`. With it unset, the OTA tile reads `not_connected`;
with it set on a stage that has no OTA stack, the read fails and the tile reads `unavailable`.
<!-- verify: grep -n '"OTA_CAMPAIGNS_TABLE": \|"OTA_VEHICLE_STATUS_TABLE": ' deployment/stacks/ui_stack.py; grep -n -A3 'def configured' services/command_center/providers/ota.py -->

### Snapshot

The refresher writes one item per scope (`all` and one per fleet) under
`command_center#<generationId>#<scope>`, then the manifest `command_center_manifest` last. The API
reads the manifest, then batch-reads the caller's scope items and combines them. A fleet the
refresher did not publish adds nothing; a published fleet whose item is missing makes the tile
`unavailable`. Snapshot items expire through the table's `ttl` attribute after 6 hours, so neither
role needs delete rights. The manifest has no expiry.
<!-- verify: grep -n '^MANIFEST_KEY\|^ITEM_PREFIX\|^MAX_AGE_S\|^TTL_S' services/command_center/snapshot.py -->

The refresher also works out each tile's state for the `TileStateCode` metric, so the metric's
history records the thresholds deployed at the time of each run.

### Lambdas

Both Lambdas ship from `services/command_center` (without `tests/`, `tools/` or Markdown files).
The refresher (`refresh.handler`) has a 240 s timeout and 1024 MB; the API Lambda (`api.handler`)
has 10 s and 512 MB. Neither has a fixed function or role name.
<!-- verify: grep -n -A12 'self, "CommandCenterRefreshFunction"\|self, "CommandCenterApiFunction"' deployment/stacks/ui_stack.py | grep -n 'timeout\|memory_size' -->

`COMMAND_CENTER_THRESHOLDS_JSON`, when set, overrides the bundled thresholds file. It is for tests
and local runs; the stack doesn't set it.
<!-- verify: grep -n '^ENV_VAR\|^BUNDLED_FILE' services/command_center/thresholds.py -->

### Tile contract

Response: `{generation_id, snapshot_at, tiles: [...]}`. Each tile carries `id`, `label`, `state`,
`stale`, `headline` (`value`, `unit`, `text`), `supporting` (at most 3), `computed_at`,
`snapshot_at`, `expected_refresh_s`, `source` (`kind` is `ddb`, `s3_cache` or `none`), `rule`
(including `hover`, filled from the thresholds document), `link` and `integration_point`. An
unavailable tile has `headline.value: null` and "unavailable since <last good time>"; `0` appears
only after a successful read.
<!-- verify: grep -n '^MAX_SUPPORTING\|^SOURCE_KINDS\|^STATES' services/command_center/contract.py -->

### Episodes route

`GET /api/v1/critical-events/episodes` (main_api, `critical_events_routes.get_critical_event_episodes`):

- `window` must be `24h` and `status` must be `open` or `all`; anything else is a 400.
- Items: `vehicleId`, `eventId`, `status`, `openedAt`, `closedAt`, `notified`. Geofence episodes add
  `geofenceId`, `fenceName` and `family`.
- Body: `{episodes, count, truncated, window}`. The table read stops at 10 pages; if pages are
  left, `truncated` is `true` and the Critical events page says the list is incomplete.
- Scope: `connected-services` and `product-engineer` on a CS portal token read every car, on this
  route only. Other callers keep main_api's fleet scope, and a caller with an empty scope gets an
  empty list without a table read.

<!-- verify: grep -n "_COVERAGE_SCAN_MAX_PAGES = \|_EPISODE_WINDOWS = \|_EPISODE_STATUSES = " modules/cms_ui/source/handlers/main_api/critical_events_routes.py; grep -n "_CEE_POPULATION_GROUPS = " modules/cms_ui/source/handlers/main_api/index.py -->

### Metrics

The refresher emits metrics in namespace `CMS/CommandCenter`: per run `ProviderSucceeded`,
`ProviderFailed`, `SnapshotAgeSeconds` and `RefreshSeconds` (dimension `Stage`), and per tile
`TileStateCode`, `TileHeadline` and `ProviderFailedTile` (dimensions `Stage`, `Tile`).
`TileStateCode` is 0 `ok`, 1 `attention`, 2 `action`, 3 `unavailable`, 4 `not_connected`.
<!-- verify: grep -n '"Name": "' services/command_center/refresh.py; grep -n '^STATE_CODE' services/command_center/contract.py -->

### Permissions

- **Refresher role**: `dynamodb:Scan` on the vehicles, critical-events, vehicle-campaign-status and
  campaigns tables; `GetItem`, `PutItem` and `BatchGetItem` on the dashboard metrics cache table,
  limited to `command_center*` keys; three OTA reads (`Query` on the two OTA indexes,
  `BatchGetItem` on the OTA campaigns table), each limited to the attributes the tile uses; and
  `s3:GetObject` on the FI signals cache object and the recall and warranty cache prefixes. It can't
  write to any source.
- **API role**: `GetItem` and `BatchGetItem` on the cache table, limited to `command_center*` keys.
  No writes.

<!-- verify: grep -n -A6 'cc_refresh_role.add_to_policy\|cc_api_role.add_to_policy' deployment/stacks/ui_stack.py | grep 'actions=\|sid=' -->
