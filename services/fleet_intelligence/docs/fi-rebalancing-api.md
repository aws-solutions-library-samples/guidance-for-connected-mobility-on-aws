# Fleet Rebalancing API — CMS FI Lambda, Stage E

**Spec**: `.kiro/specs/2026-10-06-fi-rebalancing-stage-e/` decisions D2, D11, D13, D14  
**Lambda**: `services/fleet_intelligence/index.py`  
**Auth module**: `services/fleet_intelligence/_auth.py`

This document covers the routes added by Stage E on the fleet-operator surface of
`/api/v1/fleet-intelligence/`. All routes enforce CMS fleet scope; see the auth table below.
The existing routes (`/cpm`, `/lifecycle`, `/pm/schedules`, `/pm/compliance`, Stage C groundings,
Stage D fault health) are unchanged unless noted.

---

## Authentication and fleet scope

All routes in this document except § 7 require a Cognito JWT from the CMS user pool, validated
at the API Gateway authorizer. § 7 is IAM-signed, on its own API. `_auth.claims_from_event` extracts `cognito:groups` and `custom:fleetIds`.

| Group | Scope |
|---|---|
| `platform-admin` | Cross-fleet read on all GET routes; may record a move on any fleet (`POST /moves`). Can't call `/internal/moves` (§ 7) |
| `fleet-viewer` | Cross-fleet read (GET routes only) |
| `fleet-operator` | Scoped to own `custom:fleetIds`; may record a move on those fleets (`POST /moves`). Can't call `/internal/moves` (§ 7) |
| `fleet-guest`, `dispatcher` | Scoped to own `custom:fleetIds`; GET routes only |
| `connected-services`, `product-engineer` | **403 on every fleet route** |
| Any other group | 403 |

**Fleet scope rule (every route)**: `platform-admin` and `fleet-viewer` see all fleets. All other
groups see only the fleets in their `custom:fleetIds` claim. A request naming a fleet outside the
caller's scope returns 403, the same answer whether that fleet exists, is rental or is missing,
so the answer can't be used to enumerate fleets (`index.py` `_authorize_or_403`;
`test_rebalance_fleet_type.py` `TestTenantIsolation`).

**Fleet kinds**: the Lambda reads each fleet's `fleetType` from `cms-{stage}-storage-fleets`
with one `GetItem` per request, after the fleet-scope check. Any read failure (DynamoDB error,
timeout, refused connection, or unset `FLEETS_TABLE_NAME`) returns `{"unavailable": true, "reason":
"read_failed"}` for the route that needed it. Three kinds result from a readable record:

| Kind | `fleetType` values | `/utilization` | `/demand`, `/gaps` |
|---|---|---|---|
| **rental** | `rental` (trimmed, any case) | Loads rental utilization view; `basis: "on_rent"` | Loads demand / gaps views |
| **depot** | `delivery`, `field`, `public` (trimmed, any case) | Loads depot utilization view; `basis: "trips"` | Returns depot response |
| **neither** | any other value, absent record, no `fleetType` | Returns depot response | Returns depot response |

Every `/utilization` 200 answer carries `fleetKind` (`"rental"`, `"depot"`, or `"neither"`) when
the kind is known. An unreadable fleet record (the `"read_failed"` case above) gives no `fleetKind`.

The two depot messages, exact text as the Lambda emits them:
- `/demand` and `/gaps` (depot and neither kinds): `"Demand forecasts and moves apply to rental and car-share fleets."`
- `/utilization` (neither kind): `"Fleet utilization applies to rental, car-share and depot fleets."`

The demo enrolls `demo-rental-carshare` (rental), `demo-lastmile-delivery` (delivery),
`demo-field-service` (field), and `demo-city-public` (public).
<!-- verify: aws dynamodb scan --table-name cms-staging-storage-fleets --projection-expression "fleetId, fleetType" --region us-west-2 -->
(Issue `2026-10-21-fi-rebalance-fleets-by-type` replaced a fixed fleet-id list in an env var.)

---

## 1. `GET /api/v1/fleet-intelligence/locations`

Returns the locations assigned to a fleet, from `cms-{stage}-storage-fleet-locations` directly
(not from the ADP cache).

**Query parameters:**

| Parameter | Required | Description |
|---|---|---|
| `fleetId` | Yes | CMS fleet id |

**Response (200):**

```json
{
  "fleetId": "demo-rental-carshare",
  "rebalancing": true,
  "locations": [
    {
      "locationId": "ORD-AIRPORT",
      "name": "Chicago Airport",
      "metro": "Chicago",
      "district": "district-central",
      "locationType": "airport",
      "latitude": 41.9742,
      "longitude": -87.9073,
      "parkingSpaces": 182,
      "chargerPortsL2": 45,
      "chargerPortsDcFast": 12,
      "operatingHours": "00-24",
      "timeZone": "America/Chicago",
      "assignedVehicles": 140,
      "createdAt": "2026-10-07T00:00:00Z"
    }
  ],
  "cachedAt": null
}
```

`rebalancing` is true only for a fleet whose CMS fleet record is typed `rental` (see "Rental
fleets only" above); false for every other fleet, including a fleet with no record. If the fleet
record can't be read, `rebalancing` is `null` and the locations are still returned: the vehicle
page shows every fleet's assigned location from this route, and `null` is neither answer. The
vehicle page's Details tab shows a car's move history only when this is `true` (issue
`2026-10-21-vehicle-page-location-block`).

`assignedVehicles` is a live count from `cms-{stage}-storage-vehicles` GSI scan. `cachedAt` is
null for this route (live read).

**Errors:**

| Status | Condition |
|---|---|
| 400 | Missing `fleetId` |
| 403 | Fleet outside caller's scope (same answer for any fleet, so no enumeration) |
| 500 | The locations Query or the vehicles Scan failed (`Internal error: <exception type>`) |

A fleet with no locations returns 200 with an empty `locations` list.

---

## 2. `GET /api/v1/fleet-intelligence/utilization`

Returns utilization per vehicle, location, metro, or district. Data sourced from the daily ADP
FI cache (task `refresh-rebalance-cache`, runs after the 06:00 agent; Stage C
`refresh-recall-cache` precedent).

**Query parameters:**

| Parameter | Required | Description |
|---|---|---|
| `fleetId` | Yes | CMS fleet id |
| `dimension` | No | `vehicle`, `location` (default), `metro`, or `district` |
| `days` | No | `7` (default) or `30` |
| `locationId` | No | Filter to one location |

**Response (200):**

```json
{
  "fleetId": "demo-rental-carshare",
  "dimension": "location",
  "days": 7,
  "dataAsOf": "2026-10-06",
  "cacheAgeHours": 1.2,
  "basis": "on_rent",
  "fleetKind": "rental",
  "rows": [
    {
      "locationId": "ORD-AIRPORT",
      "locationName": "Chicago Airport",
      "metro": "Chicago",
      "district": "district-central",
      "onRentHours": 840.0,
      "availableHours": 980.0,
      "utilizationPct": 85.7
    }
  ]
}
```

**`basis` field**: `"on_rent"` for rental fleets (field names refer to vehicle-on-rent time) or
`"trips"` for depot fleets (field names refer to trip time inside the depot's duty window).
The field names are the same for both bases: `onRentHours` means on-rent hours for a rental fleet
and trip hours (within duty window) for a depot fleet; `vehiclesOnRentLastDay` means vehicles
with a completed on-rent booking on the last day for rental, and vehicles with a completed trip
on the last day for depot.

**`fleetKind` field**: `"rental"`, `"depot"`, or `"neither"` on every 200 answer where the fleet
kind is known. Absent when the fleet record can't be read.

**Unavailable state**: if `cacheAgeHours > 26`, the response body has `"unavailable": true` and
all data fields are null. The cache is never shown as 0%.

**Basis/kind mismatch** (e.g., a rental fleet served a depot view after a fleet-type change):
the route returns `unavailable` with `"reason": "unexpected_shape"`, `lastComputedAt` from the
view's `computed_at`, and `fleetKind` still present.

**Depot fleets**: a depot-typed fleet (`delivery`, `field`, `public`) loads its depot utilization
view. A fleet of neither kind returns
`depot_message: "Fleet utilization applies to rental, car-share and depot fleets."` with all data
fields null, `fleetKind: "neither"`. An unreadable fleet record returns `unavailable: true` with no `fleetKind`.

**Errors:**

| Status | Condition |
|---|---|
| 400 | Missing `fleetId`, or invalid `dimension` or `days` |
| 403 | Fleet outside caller's scope (same answer for any fleet, so no enumeration) |
| 500 | An unexpected error (`Internal error: <exception type>`) |

A fleet of neither kind answers 200 with the depot body; a depot-typed fleet loads its depot utilization view. An unreadable fleet record, or a cache view that is missing or stale, answers 200 with `unavailable: true` and a
`reason`. A view with missing required keys answers 200 `unavailable` with `"reason": "unexpected_shape"` and `fleetKind`. A depot-typed fleet whose view is missing or stale also answers `unavailable`.

---

## 3. `GET /api/v1/fleet-intelligence/demand`

Returns the demand forecast per rental location, 7 or 30 days ahead.

**Query parameters:**

| Parameter | Required | Description |
|---|---|---|
| `fleetId` | Yes | CMS fleet id |
| `days` | No | `7` (default) or `30` |
| `locationId` | No | Filter to one location |

**Response (200):**

```json
{
  "fleetId": "demo-rental-carshare",
  "days": 7,
  "dataAsOf": "2026-10-06",
  "method": "8-week same-weekday mean × 4-week trend, or reservation pickup if higher",
  "rows": [
    {
      "locationId": "ORD-AIRPORT",
      "locationName": "Chicago Airport",
      "forecastDate": "2026-10-07",
      "forecastHours": 112.5,
      "reservationsOnBooks": 48,
      "mape28d": 0.12
    }
  ]
}
```

**Unavailable**: same 26-hour cache rule as `/utilization`.

**Depot and neither-kind fleets**: `depot_message: "Demand forecasts and moves apply to rental and car-share fleets."`, rows empty. Depot fleets get no demand view; `/demand` never loads a view for them.

**Errors:**

| Status | Condition |
|---|---|
| 400 | Missing `fleetId`, or invalid `days` |
| 403 | Fleet outside caller's scope (same answer for any fleet, so no enumeration) |
| 500 | An unexpected error (`Internal error: <exception type>`) |

A missing, depot-typed or untyped fleet answers 200 with the depot body. An unreadable fleet
record, or a cache view that is missing or stale, answers 200 with `unavailable: true` and a
`reason`.

---

## 4. `GET /api/v1/fleet-intelligence/gaps`

Returns the supply-demand gap status per rental location, for the 7-day and 30-day horizons.

**Query parameters:**

| Parameter | Required | Description |
|---|---|---|
| `fleetId` | Yes | CMS fleet id |
| `horizon` | No | `7` (default) or `30` |

**Response (200):**

```json
{
  "fleetId": "demo-rental-carshare",
  "horizon": 7,
  "dataAsOf": "2026-10-06",
  "summary": {
    "deficitLocations": 3,
    "surplusLocations": 9,
    "balancedLocations": 48
  },
  "rows": [
    {
      "locationId": "ORD-AIRPORT",
      "locationName": "Chicago Airport",
      "metro": "Chicago",
      "status": "deficit",
      "forecastUtilizationPct": 96.2,
      "supplyVehicles": 138,
      "vehiclesShort": 4,
      "vehiclesSpare": 0
    }
  ]
}
```

Status legend (the screen's existing "Target: 80–90% · Below 70% = surplus · Above 90% = deficit", spec D5): `deficit` > 90%, `surplus` < 70%,
`balanced` otherwise.

**Unavailable / depot**: same rules as `/utilization` unavailability; same depot response as `/demand` for depot and neither-kind fleets (`"Demand forecasts and moves apply to rental and car-share fleets."`). No gaps view is built for depot fleets.

**Errors:**

| Status | Condition |
|---|---|
| 400 | Missing `fleetId`, or invalid `horizon` |
| 403 | Fleet outside caller's scope (same answer for any fleet, so no enumeration) |
| 500 | An unexpected error (`Internal error: <exception type>`) |

A missing, depot-typed or untyped fleet answers 200 with the depot body. An unreadable fleet
record, or a cache view that is missing or stale, answers 200 with `unavailable: true` and a
`reason`.

---

## 5. `GET /api/v1/fleet-intelligence/moves`

Returns move history and outcomes (the Rebalance history tab). Sources from the daily FI cache
plus live reads of recent move records from `cms-{stage}-storage-vehicle-moves`.

**Query parameters:**

| Parameter | Required | Description |
|---|---|---|
| `fleetId` | Yes | CMS fleet id |
| `status` | No | `all` (default), `pending_review`, or `reviewed` |
| `locationId` | No | Filter to moves from or to one location |
| `limit` | No | Max rows (default 50, max 200) |
| `nextToken` | No | Pagination token |

**Response (200):**

```json
{
  "fleetId": "demo-rental-carshare",
  "rows": [
    {
      "moveId": "<Action id>",
      "fromLocationId": "ORD-AIRPORT",
      "fromLocationName": "Chicago Airport",
      "toLocationId": "ORD-DOWNTOWN",
      "toLocationName": "Chicago Downtown",
      "vins": ["MRD-ABC123", "MRD-DEF456"],
      "vehiclesRecommended": 4,
      "vehiclesApproved": 2,
      "effectiveDate": "2026-10-08",
      "transferCostUsd": 84.00,
      "predictedOnRentHoursGain": 28.0,
      "predictedTurnawaysAvoided": 2,
      "reviewAvailableOn": "2026-10-15",
      "outcome": {
        "actualOnRentHoursGain": 31.2,
        "actualTurnaways": 1,
        "ratioHours": 1.11,
        "method": "8-week same-weekday mean × 4-week trend, or reservation pickup if higher"
      },
      "decidedByKind": "operator",
      "createdAt": "2026-10-07T09:14:00Z"
    }
  ],
  "nextToken": null
}
```

A move younger than 7 days has `outcome: null` and `reviewAvailableOn: "<date>"`.

**Errors:**

| Status | Condition |
|---|---|
| 400 | Missing `fleetId`, or invalid `status`, `limit` or `nextToken` |
| 403 | Fleet outside caller's scope (same answer for any fleet, so no enumeration) |
| 500 | A DynamoDB failure or another unexpected error (`Internal error: <exception type>`) |

---

## 6. `POST /api/v1/fleet-intelligence/moves`

Execute an approved move (operator path). Forwards the operator's Cognito JWT to CMS.

**Auth**: write standing on the fleet (`_auth.authorize_fleet_write`): `platform-admin` on any fleet, or
`fleet-operator` with the fleet in `custom:fleetIds`. A `fleet-viewer` without `fleet-operator` is
read-only even with `platform-admin`. 403 for anyone else (`tests/test_moves.py`
`test_cross_fleet_is_403`, `test_reader_only_is_403`; the admin allowance is
`test_admin_cross_fleet_is_allowed`). A token with no user id (`sub` missing, empty, whitespace or not a
string) is 403 before any table is read, and the stored approver is always the token's `sub`, never a body
field (`tests/test_moves_security_identity.py` `TestOperatorSubGate`, `TestApproverSubFromToken`).

**Request body:**

```json
{
  "actionId": "<AVX Action id>",
  "fleetId": "demo-rental-carshare",
  "fromLocationId": "ORD-AIRPORT",
  "toLocationId": "ORD-DOWNTOWN",
  "vehicle_vins": ["MRD-ABC123", "MRD-DEF456"]
}
```

**Server-set fields** (the FI Lambda fills from the Finding/Action at approve time, never from
the body): `fleet_id`, `from_location_id`, `to_location_id`, `forecast_week`,
`transfer_cost_usd`, `predicted_on_rent_hours_gain`, `predicted_turnaways_avoided`.

**`vehicle_vins` subset rule**: body list must be a non-empty subset of the recommendation's
list; see AVX contract § 4. A smaller list sets `decision: overridden`.

**Checks (in order), each has a removal test (spec D11, D16):**

1. Caller has write standing on `fleetId` (as above); all VINs are in that fleet by the registry.
2. No VIN has an open grounding in `cms-{stage}-storage-vehicle-groundings` → 409.
3. Every VIN is still assigned to `fromLocationId` → 409.
4. Destination assigned + move count ≤ `parkingSpaces` → 409.

Atomic transaction: conditional Put of the move record (`attribute_not_exists(moveId)`) +
conditional Update of each vehicle's `locationId` (`locationId = fromLocationId`),
issued as a single `transact_write_items` with `ClientRequestToken = actionId`.
Race condition: a vehicle moved between check 3 and the transaction cancels the
whole transaction → no move record created → 409. A retry under the same `actionId` with a changed
body (DynamoDB `IdempotentParameterMismatchException`) → 409 with the fixed message
`Move idempotency conflict: same token, different parameters.`

**Post-write fleet check.** The vehicle Update can't also require `fleetId` (IAM's
`dynamodb:Attributes` would then let the FI role write `fleetId`; AVX stage E decision G7E-D12), so
after a committed transaction the route re-reads each moved vehicle (`ConsistentRead`). A vehicle whose
`fleetId` is no longer the move's fleet, or whose re-read fails, logs one line
`MoveFleetMismatch move=<moveId> vehicle=<vehicleId>` (no fleet id, VIN, location or exception text) and
counts toward one embedded-metric record, `MoveFleetMismatch` (namespace `CMS/FleetIntelligence`,
dimension `Stage`). The response is unchanged: the move has already committed. There is no alarm on this
metric yet.

**Response (200):**

```json
{
  "moveId": "<Action id>",
  "effectiveDate": "2026-10-08",
  "vehiclesRecommended": 3,
  "vehiclesApproved": 2,
  "decision": "overridden"
}
```

The body holds exactly these five fields (plus `"replayed": true` on a replay); the stored record's
approver, VINs, finding id and cost figures never leave CMS (`tests/test_moves.py`
`TestReplayResponseShape`, `TestPostWriteFleetGuard`).

**Errors:**

| Status | Body | Maps to (AVX) |
|---|---|---|
| 400 | `vehicle_vins` missing or not a subset | 400 returned to caller |
| 403 | No write standing on the fleet | 403 |
| 403 | Token has no user id (`sub`) | 403 |
| 403 | Fleet outside caller's scope (same answer for any fleet, so no enumeration) | 403 |
| 409 | Grounding, location mismatch, or parking cap | `refused` (queue contract § 10a row 12) |
| 409 | Retry with the same `actionId` and a changed body (fixed message) | `refused` |
| 5xx after retries | — | `failed` |

---

## 7. `POST /api/v1/fleet-intelligence/internal/moves` (U6 — Group 8 only)

The rule path: a move an AVX approval rule approved, sent by AVX's auto-approver Lambda signed
with AWS SigV4. Decided in task 8.1; the design record is AVX
`.kiro/specs/2026-10-06-fi-rebalancing-stage-e/group8-notes.md` G8-D1..D5.

**Where it lives**: its own REST API, `cms-{stage}-ui-fi-internal-api` (stack output
`FiInternalApiEndpoint`), not CMSAPI. This route is one of its four `POST` methods, all with
`AWS_IAM` authorization; each method is throttled to 5 requests/s (burst 10). Its resource policy is a
single Deny (`DenyEveryoneButTheAvxInternalCallers`): `execute-api:Invoke` for every principal
whose `aws:PrincipalArn` isn't one of the three AVX internal roles (the auto-approver
`arn:aws:iam::<account>:role/vsa-<stage>-avx-auto-approver-<region>`, the simulated fleet operator
and the Tier 2 scheduler). There is no Allow; each AVX role's own policy grants
`execute-api:Invoke` on its routes, and the FI Lambda accepts only the auto-approver on this one. CMSAPI carries no resource policy,
so its Cognito routes are unchanged.

**Who can call it**: only that role. The FI Lambda checks again before reading anything: the
event must carry `requestContext.identity.userArn` of the form
`arn:aws:sts::<account>:assumed-role/vsa-<stage>-avx-auto-approver-<region>/<session>` and no
Cognito claims. Anything else, including a `platform-admin` token, is **403**. An unset or
malformed `AVX_AUTO_APPROVER_ROLE_ARN` admits nobody. The route is dispatched before the
Cognito fleet gate, because a signed call has no groups.

**Request body:**

```json
{
  "actionId": "AVX-ACT-<uuid>",
  "vehicle_vins": ["1HGBH41JXMN109186", "2T1BURHE0JC043821"]
}
```

`vehicle_vins` is optional. If present it must equal the Action's list exactly: a rule never
drops vehicles.

**Re-checks, in order** (each reads AVX's tables with a consistent read; the first failure
answers):

| # | Check | Refusal |
|---|---|---|
| 1 | The Action exists in `vsa-{stage}-avx-actions` and its kind is `move_vehicles` | 404 / 400 |
| 2 | `decision` is `auto_approved` and `decided_by.kind` is `rule` | 409 |
| 2a | The Action's parameters are complete: fleet, both location ids, a non-empty list of unique well-formed VINs, `forecast_week`, `transfer_cost_usd` and both predicted gains | 409 |
| 3 | The Action's stored `fleet_id` equals `parameters.fleet_id` | 409 |
| 4 | `decided_by.id` is `<fleet>/<rule_id>` for that fleet | 409 |
| 4a | A move already committed for this Action answers its replay (200, `replayed: true`) without reading the rule or the bounds again, so AVX's retry after a lost response learns the move happened even if the rule has since changed | 200 |
| 5 | The bounds parameter `/vsa/{stage}/avx/fi-rebalancing/auto-approval-bounds` reads and parses (exactly `max_limit_usd` and `max_vehicles_per_auto_move`); otherwise refused | 409 |
| 6 | The rule exists in `vsa-{stage}-avx-approval-rules`, `enabled` is `true`, its kind is `move_vehicles`, its `limit` is a number from 0 to `max_limit_usd`, and `transfer_cost_usd` is at or under it | 409 |
| 7 | The vehicle count is at most `max_vehicles_per_auto_move` | 409 |
| 8 | A body `vehicle_vins`, if sent, equals the Action's list | 400 |
| 9 | Every VIN resolves in the vehicle registry and is in the fleet | 400 |

Then the same commit as `POST /moves` (§ 6): replay check, grounding refusal (a grounded
vehicle is never moved, on either path), origin, capacity, and one transaction.

**Move record**: `decidedByKind: rule`, `ruleId`, `decision: auto_approved`, and no
`approverSub`.

**Response (200)** (a replay adds `"replayed": true`):

```json
{
  "moveId": "AVX-ACT-<uuid>",
  "effectiveDate": "2026-10-21",
  "vehiclesRecommended": 2,
  "vehiclesApproved": 2,
  "decision": "auto_approved"
}
```

**How AVX reads the answer** (`agents/executors/cms.py`, the same loop as the operator path):

| Status | AVX records |
|---|---|
| 2xx | `executed` |
| 409, first attempt | `refused` (queue contract § 10a row 12) |
| 409 after an attempt whose outcome was lost (timeout or 5xx) | `failed`, "outcome unknown"; verify the move in CMS |
| 5xx, 408, 425 or 429, retried until the budget runs out | `failed` |
| 400 and any other 4xx not listed here | `refused` |
| 401, 403, 404, 405, 415, or a redirect | `failed` (terminal: the request never reached a decision) |

**Other responses**: 503 when the route's tables aren't configured; 400 for a missing body or an
`actionId` that isn't `AVX-ACT-<uuid>`.

---

## 8. DynamoDB table shapes (spec D2)

### `cms-{stage}-storage-fleet-locations`

| Attribute | Type | Notes |
|---|---|---|
| `fleetId` | S | Partition key |
| `locationId` | S | Sort key |
| `name` | S | e.g. `"Chicago Airport"` — metro + type, no company name |
| `metro` | S | Matches DMS rooftop metros |
| `district` | S | `district-west`, `district-central`, or `district-east` |
| `locationType` | S | `airport`, `downtown`, `carshare_hub`, or `depot` |
| `latitude` | N | |
| `longitude` | N | |
| `parkingSpaces` | N | 1.3 × initial vehicle assignment |
| `chargerPortsL2` | N | 1 per 4 vehicles |
| `chargerPortsDcFast` | N | Airports only |
| `operatingHours` | S | e.g. `"00-24"` or `"06-23"` |
| `timeZone` | S | IANA tz name |
| `createdAt` | S | ISO-8601 |
| `updatedAt` | S | ISO-8601 |

Stream: `NEW_AND_OLD_IMAGES`. PITR on. Retention: RETAIN.

### `cms-{stage}-storage-vehicle-moves`

| Attribute | Type | Notes |
|---|---|---|
| `fleetId` | S | Partition key |
| `moveId` | S | Sort key (AVX Action id) |
| `fromLocationId` | S | |
| `toLocationId` | S | |
| `vins` | L | Array of strings |
| `vehiclesRecommended` | N | Count in the Finding's `vehicle_vins` |
| `vehiclesApproved` | N | Count after operator drop |
| `effectiveDate` | S | Next UTC day (ISO date) |
| `predictedOnRentHoursGain` | N | Scaled |
| `predictedTurnawaysAvoided` | N | Scaled |
| `transferCostUsd` | N | Scaled |
| `actionId` | S | |
| `findingId` | S | |
| `decidedByKind` | S | `operator`, `rule`, or `seed` |
| `approverSub` | S | Verified token `sub`; absent for rule and seed records |
| `decision` | S | Operator records: `approved`, or `overridden` when the operator dropped vehicles (§ 6). Rule records: `auto_approved` |
| `ruleId` | S | The approving rule's id; rule records only |
| `createdAt` | S | ISO-8601 |

GSI: none. Decided 2026-10-06 as option (c) (AVX spec `decisions.md`, "GSI key for vehicle-moves:
option (c)"): one item per move; per-vehicle history is a `Query` on `fleetId` with
`FilterExpression contains(vins, :vin)`, paginated, and the vehicle row's `locationId` /
`locationAssignedAt` give the current assignment. Per-VIN history for the agent comes from ADP
`cms_ingest.vehicle_moves`.
Before a vehicle's first move record, its location is its seed record's destination; ADP's
generator reads it that way (task 3.1).
Stream: `NEW_AND_OLD_IMAGES`. PITR on. Retention: RETAIN.

---

## 9. FI cache task (`refresh-rebalance-cache`)

Runs daily at 06:40 UTC (`FleetRebalanceCacheRefreshRule` in `deployment/stacks/ui_stack.py`
<!-- verify: grep -n 'Schedule.cron(minute="40", hour="6")' deployment/stacks/ui_stack.py -->), after the
06:00 agent (Stage C `refresh-recall-cache` precedent). Reads up to five ADP views via Athena and
publishes one generation of views under `{ATHENA_OUTPUT_LOC}_cache/fi-rebalance-v1/`
(`lifecycle_cache.py`).

- **Which fleets**: every fleet that has vehicles in `cms-{stage}-storage-vehicles`, partitioned
  into **rental** and **depot** kinds by one `GetItem` on `cms-{stage}-storage-fleets` per fleet
  (`partition_fleet_kinds`). Fleets of neither kind are excluded from the build. A fleet record
  that can't be read fails the refresh before any Athena read. Each run logs
  `rebalance refresh fleets: <n> rental, <m> depot of <k> with vehicles: <ids>`. Only vehicle
  rows with both `vin` and `vehicleId` count.
- **Rental reads (four)**: `vehicle_utilization_daily`, `fleet_bookings_forecast`,
  `supply_demand_gaps_snapshot`, `move_outcomes`. Failure on any individual dataset gives `partial`
  status; that dataset's views show `unavailable` while the others keep serving. When **all four
  rental reads fail** (and there is at least one rental fleet), the refresh raises before publishing
  anything — it never publishes a generation that drops every rental view (G9-D9). The raise
  discards the day's depot read too; depot fleets keep their previous views for up to 26 h. With no
  rental fleet, these four reads are skipped entirely.
- **Depot read (fifth)**: `depot_utilization_daily`. Runs only when at least one depot fleet has
  vehicles. Fails independently of the four rental reads: a depot read failure leaves the depot
  fleet's views as `unavailable` with `partial` status, while successfully built rental views are
  still published (per-dataset rule, G9-D9). With no depot fleet having vehicles, this read is
  skipped.
- **No rental or depot fleet**: the run makes no Athena query, returns
  `{"status": "no_rebalance_fleets", "computedAt": ..., "fleets": []}`, logs a warning and
  emits `RebalanceRefreshSucceeded` 1.
- **Views built**: one utilization view per rental fleet (`basis: "on_rent"`), one demand view, one
  gaps view, one outcomes view; plus one utilization view per depot fleet (`basis: "trips"`). Depot
  fleets get no demand, gaps or outcomes views. The result's `fleets` lists both rental and depot
  fleet ids built.
- **Stale threshold**: 26 hours. Routes return `"unavailable": true` if the cache is older.
- **Never zero**: a stale cache shows "Unavailable", not zeros or empty tables.

The threshold is `REBALANCE_MAX_AGE_SECONDS` in `rebalance_source.py`.

---

## 10. FI overview integration (spec D14)

The Utilization KPI and tile on the FI overview read from this lambda (fleet-scoped):

| Field | Source |
|---|---|
| `utilization_pct` | 7-day fleet-level from `/utilization?dimension=location&days=7` |
| `target_pct` | 85 (fixed) |
| `locations_too_many` | `surplus` count from `/gaps` |
| `locations_too_few` | `deficit` count from `/gaps` |
| `demand_gap_vehicles_7d` | Sum of `vehiclesShort` across deficit locations |
| `daily_utilization_pct` | 1-day location-level trend from `/utilization?dimension=location&days=1` (optional; omitted if cache stale) |
| `awaiting_decision` | From the Stage A queue ("All my fleets" sums rental-fleet entries only; a depot fleet's entry shows "Not applicable for this fleet type") |

Which fleets: these routes need a `fleetId`, so on "All my fleets" the overview calls them once
per rental or depot fleet, by id, choosing them by the `fleetType` the top-nav fleet picker
loaded from `GET /api/v1/fleets` (the frontend's fleet-type set equals the backend's rental +
depot sets). It names the fleet next to its figure (one named line per fleet when there are
several; no combined figure). It sends no request for a fleet the list types as anything else
(neither kind), and shows "Fleet utilization applies to rental, car-share and depot fleets." for
it; a depot fleet's utilization entry shows its trip-based figure, while its gaps counts and
awaiting-decision indicator read "Not applicable for this fleet type" (not "Unavailable" and not
0).

---

## 11. Retired routes (spec D14, U2)

| Route | Retired by | Notes |
|---|---|---|
| `GET /api/v1/rebalancing/locations` | Stage E Group 7 (task 7.4) | Read `location-snapshots`; replaced by `/fleet-intelligence/locations` |

The `cms-{stage}-storage-location-snapshots` table and the injector's
`generate_location_snapshots` are also retired in the same group (0 rows confirmed in
data-fitness item 1 / spec context).

---

## 12. Cross-references

- Spec `2026-10-06-fi-rebalancing-stage-e/spec.md` D2, D11, D13, D14.
- AVX contract: `docs/fi-rebalancing-contract.md` — move Finding schema, evidence keys, § 10a
  failure reasons, `move_vehicles` policy row.
- ADP interface: `platform-foundation/source/data-products/fleet_bookings/interface.md` — views,
  forecast output, `surplus_below` parameter.
- Stage C groundings route: `services/fleet_intelligence/docs/fleet-health-api.md` § 4.
- `deployment/config/avx-policy-defaults.json` — U6 deployment bounds.
