# FI Action Queue API (CMS `main_api`)

Served by `fi_action_queue.py`. AVX spec `2026-10-02-fi-action-queue-stage-a`,
Group 5. The data contract behind it is AVX `docs/fi-action-queue-contract.md`
(v2.5); § numbers below refer to it.

All routes sit on the CMS API (`apiEndpoint` in runtimeConfig) behind the Cognito
authorizer. The browser calls only these routes, never AVX directly (decision R4):
AVX's raw responses carry `decided_by.id`, `created_by` and audit `note`, which
§ 7 keeps server-side.

## Who may do what

| Caller | Read queue and rules | Approve, decline, change rules |
|---|---|---|
| `fleet-operator` | the fleets in `custom:fleetIds` | the same fleets; AVX checks again |
| `platform-admin` | every CMS fleet | approve and decline on any fleet (AVX checks again); rule writes only for fleets in `custom:fleetIds`, as at AVX |
| `fleet-viewer` | every CMS fleet | no (403 `read_only`) |
| `fleet-guest` | the fleets in `custom:fleetIds` | no (403 `read_only`) |
| anyone else | no (403 `not_a_fleet_user`) | no |

## `GET /api/v1/fleet-intelligence/actions`

Query (all optional):
- `fleetId`: one fleet. Omitted or `all` means every fleet the caller can see. A
  scoped caller naming a fleet they don't hold gets 403 `fleet_not_in_scope`.
- `feature`: comma list of `cost`, `recall`, `warranty`, `rebalancing`, `health`.
- `status`: comma list of queue statuses (below).
- `location`: a CMS location id; an item matches if any of its location ids equals it.
- `view`: which lists the answer carries (below). Omitted means `full`.

An unknown filter or `view` value is 400 `invalid_filter`.

| `view` | `items` | `activity` | For |
|---|---|---|---|
| `full` | every matching item, newest first | newest 100 events | the queue screens |
| `summary` | `[]` | `[]` | count-only tiles (Cost, Utilization, Recalls, Warranty) |
| `activity` | `[]` | newest N events (paged; see below) | the overview's Agent activity tile (limit 10) and the full `/fleet-intelligence/activity` screen (limit 50) |
<!-- verify: grep -n "view: \"activity\", limit:" modules/cms_ui/source/frontend/src/components/fleet-intelligence/overview/fiApiSources.ts; grep -nE "^const PAGE_SIZE =" modules/cms_ui/source/frontend/src/components/fleet-intelligence/activity/AgentActivityPage.tsx -->
| `top` | the 25 (`TOP_ITEMS`) highest-priority rows awaiting a decision, repeated recommendations grouped as `view=page` groups them | `[]` | the overview's Action Queue tile |

`summary`, `itemsTotal`, `activityTotal`, `queueState`, `asOf`, `agents` and `neverRan` cover every
matching item in every view except `top` (below), so a screen that only needs counts asks for `view=summary` and gets
complete counts in a small answer. `itemsTotal` is how many items the view's list is drawn from:
every matching item, or for `top` every item awaiting a decision (Σ over the known features of
`byFeature[f].awaitingDecision`; `summary.awaitingDecision` also counts feature `other`).

`top` is about decisions only: it doesn't read rows whose `recommended_action` isn't a map (a map
with no `action_kind` is still read, and counted as informational). So in `top` the fields above
describe decision rows only (except `agents`, which comes from the run records): a fleet whose rows are all informational answers `empty` or
`agent_never_ran` there, and with no agent run record its `asOf` is null (`full` would fall back to
those rows' `computedAt`). Its list holds items awaiting a decision (not informational, `queueStatus`
`pending`, a known feature), ordered by priority (severity `p0` critical, `attention` high, `soon`
medium, anything else low, case-insensitive; the overview's `severityToPriority`), then newest
`computedAt` first.

Since 2026-11-02 (spec `2026-11-02-fi-tile-groups`) `top` groups with the same rule `view=page` uses
(`_recall_dedup`, then `_compute_page_groups`: fleet-health by fault codes, location, severity and
action kind; recall bookings by campaign and dealer; move pairs by route), so the tile's counts match the screens'
group cards. Walking the order above, a group's first member (its lead) stands for the group and its
other members are skipped; the 25-row cut is applied after that. A group row is the lead's QueueItem
plus `group`; a single row has no `group` key. `itemsTotal` and `summary` still count items, not rows.

| `group` field | Meaning |
|---|---|
| `groupType` | `fleet_health`, `recall_booking` or `move_pair` (as in `view=page` `groups`) |
| `key` | the page group's `key`; for a recall group `campaignId` + NUL + `dealerId` (empty when null) |
| `count`, `memberIds`, `members` | the members (`members[]` is `{findingId, vin}`), in the page group's order |
| `vehicleCount` | recall: distinct VINs; fleet health: `count` (as the group card counts); move pairs: null |
| `fleetIds` | distinct members' fleets, sorted |
| `actionKind`, `dealerIds` | the lead's action kind; distinct members' `parameters.dealer_id` (null kept) |
| `faultCodes` | fleet health only: the page group's `faultCodes`; the tile shows them under the vehicle count when the lead's headline doesn't name them all |
| `disclosureTxt` | the page group's distinct texts, verbatim |
| `estimatedValueUsd` | sum of members' numeric values, else null |

The overview links a group row to its screen with `?group=<groupType>:<key>` (NUL written as `~`,
`action-queue/groupToken.ts`); the screen then shows only that group card.
<!-- verify: grep -n "_top_rows(listed, _compute_page_groups(deduped))" modules/cms_ui/source/handlers/main_api/fi_action_queue.py -->

### `view=page` — paged full view

Added 2026-10-27 (spec `2026-10-27-avx-findings-retention`, task C1; note N1 in `decisions.md`).

`view=page` adds three query parameters:

| Parameter | Values | Default |
|---|---|---|
| `limit` | 1–200 | 100 |
| `status` | `all`, `pending`, `executed`, `rejected` | `all` |
| `vin` | case-insensitive substring | (none) |
| `cursor` | opaque string from a previous page | (none) |

`status` buckets mirror the panel's Status select:

| `status` | Shows |
|---|---|
| `all` | everything |
| `pending` | pending non-informational items (awaiting a decision) |
| `executed` | approved / overridden / auto_approved / executed |
| `rejected` | rejected / refused / cancelled / expired, or items with `decision.decision == "declined"` |

`vin` filters to items whose `vin` contains the query (case-insensitive). Neither `status` nor `vin`
affects `summary`, which covers the whole matching set.

The server reads exactly as `view=full` (same row filter, 18 s budget, scope, size guard), then:

1. **Recall dedup**: newest attempt per (vin, campaign_id, item, slot).
2. **Status and VIN filters**: applied to the deduped set.
3. **Sort**: awaiting items first, then `computedAt` newest first; ties by `findingId` ascending.
   A missing `computedAt` sorts last in both `view=full` and `view=page`.
4. **Groups** (first page only, `null` on subsequent pages):
   - Fleet-health: pending `fleet-health`-feature items with a `recommendedAction`, keyed by
     `(faultCodes, locationId, severity, actionKind)` — mirroring `ActionQueuePanel.tsx fleetHealthGroups`.
     The `key` is those four joined with NUL: `<codes joined by "|">` NUL `<locationId>` NUL
     `<severity>` NUL `<actionKind>`, action kind always last (the panel reads the last segment to
     tell a grounding group from a booking group). Any `actionKind` groups (not just
     `book_fleet_service`). The codes are the item's sorted, de-duplicated fault codes:
     `parameters.fault_codes` for a grounding; for a booking, every `parameters.needs[].need_id` of
     the form `fault:<code>` (AVX's need lines carry only `need_id`, `labor_op`, `description`,
     `pay_type`); then the singular `fault_code`/`faultCode`; `[]` when none (a PM or Agent 2
     booking). Severity is in the key so a group's members share one severity and its title (the
     first member's headline) and directives are true of every member (issue
     `2026-11-07-fi-booking-groups-mix-severities`; before it every booking keyed on no codes and
     mixed stop-driving with attention items). `locationId` falls back through
     `locationId`/`location_id`/`dealer_id`. ≥ 2 members.
     <!-- verify: grep -n 'key = f"{codes_str}' modules/cms_ui/source/handlers/main_api/fi_action_queue.py -->
     Each group: `{groupType, key, faultCodes, count, memberIds, members, disclosureTxt}` where
     `faultCodes` is the codes list above, `members` is `[{findingId, vin, headline}]` (grounding
     members with a paired booking also carry `actionKind` and `pairedBooking`) and `disclosureTxt`
     is the list of distinct `disclosureTxt` values across members, verbatim.
   - Recall booking: pending `book_recall_service` items sharing `(campaign_id, dealer_id)` (note N1 delta:
     key is campaign + dealer, not campaign + item + slot as the old client-side grouping was),
     ≥ 2 members. Each group:
     `{groupType, campaignId, dealerId, vehicleCount, vins, memberIds, members, disclosureTxt}` —
     `vehicleCount` is distinct VINs; `members` is `[{findingId, vin, headline, item}]`;
     `disclosureTxt` is the list of distinct `disclosureTxt` values across members, verbatim.
     Dealer `null` forms its own group.
   - Move pairs: pending `rebalancing`-feature items sharing a `(fromLocationId, toLocationId)` move
     location or a gap `locationId` — mirroring `ActionQueuePanel.tsx movePairs`. ≥ 2 members.
     `findingKind` must be `fleet.rebalance.move` (for from/to pairs) or `fleet.rebalance.gap`
     (for gap pairs). Gap rows carry no `recommendedAction` (D10); they are paired before the
     informational/recommendedAction filter.
     Each group: `{groupType, key, count, memberIds, members, disclosureTxt}` where
     `members` is `[{findingId, vin, headline, computedAt, confidence, recommendedAction,
     informational, location}]` — `recommendedAction` is `null` for gap members (informational);
     `location` carries `{fromLocationId, toLocationId}` for move members or `{locationId}` for
     gap members.
5. **Grouped items** are excluded from `items`; `itemsTotal` counts non-grouped items only.
6. **Pagination**: one page of at most `limit` items; `nextCursor` is non-null when more remain.

Response adds `nextCursor` (string or null), `groups` (list on page 1, null on pages 2+),
and `view: "page"`. All other fields (`itemsTotal`, `summary`, `agents`, `neverRan`,
`queueState`, `checkedAt`, `asOf`) are present on every page.

The cursor is opaque (base64 JSON). A cursor from a different query (different fleet, feature,
status, VIN, or location) is 400 `invalid_cursor`. A malformed cursor — including one with
non-string `ct`/`fid` or a non-0/1 `aw` field — is also 400 `invalid_cursor`.
An out-of-range or non-integer `limit` is 400 `invalid_limit`. An unknown `status` bucket is
400 `invalid_filter`.

For unscoped callers (platform-admin with no `fleetId` filter), the cursor hash covers every
fleet visible at the time of page 1. A fleet added between pages changes the hash and makes
the cursor 400 `invalid_cursor`, so C2 should reset paging on `invalid_cursor`.

`view=full` is unchanged for older clients.

### `view=activity` — paged activity feed

Added 2026-10-29 (spec `2026-10-29-fi-agent-activity-paging`, task T2.1; spec D2).

`view=activity` adds three query parameters:

| Parameter | Values | Default |
|---|---|---|
| `limit` | 1–200 | 100 |
| `cursor` | opaque string from a previous page | (none) |
| `eventType` | optional csv of `recommended`, `decided`, `status` | (none, all types) |
<!-- verify: grep -nE "^(ACTIVITY_DEFAULT_LIMIT|ACTIVITY_MAX_LIMIT) =" modules/cms_ui/source/handlers/main_api/fi_action_queue.py -->

An out-of-range or non-integer `limit` is 400 `invalid_limit`. An unknown `eventType` value is 400
`invalid_filter`. A cursor from a different query (different fleet, feature, status, location, or
`eventType`) is 400 `invalid_cursor`. A malformed cursor is also 400 `invalid_cursor`.

The server reads every partition in `by_fleet` (same scope and time budget as `view=page`), applies
the same `findings_filter()`, then:

1. **Generate events**: one `recommended` event per Finding; one `decided` event per decided action; one
   `status` event per audit entry in a decision's `auditTrail`.
2. **Apply `eventType` filter**: if given, retain only events matching the types in the csv (e.g.,
   `eventType=decided,status` keeps only decided and status events).
3. **Sort** (newest first, stable):
   - `at`, newest first: a `recommended` event's `at` is the Finding's `computed_at`, a `decided`
     event's is the decision action's `created_at`, a `status` event's is its audit entry's `at`.
     The comparison is on the strings (inverted-bytes key, as in `view=page`), the same order the feed
     always had; ISO strings in mixed formats sort by string, not by instant.
   - `type` in order: `recommended`, `decided`, `status`.
   - `findingId` (ascending, to break type ties).
   - `actionId` (ascending; empty string for `recommended` events that have no action).
   - Audit entry's position in its action's `auditTrail` (−1 for non-status events; for status
     events, the array index, which is deterministic since AVX appends entries).
   Every event has a unique key under this order.
4. **Pagination**: one page of at most `limit` events; `nextCursor` is non-null when more remain.

Response adds `nextCursor` (string or null), and `view: "activity"`. All other fields (`activityTotal`,
`summary`, `agents`, `neverRan`, `queueState`, `asOf`) are present on every page. `items` is
always empty in this view; `itemsTotal` and `summary` count the matching items, as in every view.

The cursor is opaque (base64 JSON). For unscoped callers, the cursor hash covers every fleet visible
at page 1; a fleet added between pages makes the cursor 400 `invalid_cursor`.

Each page re-reads every partition (as `view=page` does), so a Finding or decision written between
pages can move events; a resumed `nextCursor` may include events seen on the previous page, or miss
events that were inserted between pages (the same accepted limitation as `view=page`).

Decider names (looking up `decided_by.id` in CMS's user pool) are fetched only for `decided` events
on the returned page (not for all decided events, and not for other event types). When a lookup fails
or is skipped past the 2 s deadline, the name is `null`.

Response (200):

```json
{
  "queueState": "data",
  "view": "activity",
  "asOf": "2026-10-03T14:51:49Z",
  "activity": [ ActivityEvent ],
  "activityTotal": 42,
  "itemsTotal": 0,
  "summary": {...},
  "agents": [ AgentRun ],
  "neverRan": ["agent-fi-recall-warranty"],
  "nextCursor": "eyJhdCI6IjIwMjYtMTAtMDNUMTQ6NTM6NTBaIiwi..."
}
```

Response (200 with empty):

```json
{
  "queueState": "data",
  "view": "full",
  "checkedAt": "2026-10-03T15:00:00Z",
  "asOf": "2026-10-03T14:51:49Z",
  "fleetsChecked": 1,
  "items": [ QueueItem ],
  "itemsTotal": 3,
  "summary": {
    "total": 3, "awaitingDecision": 1, "informational": 1,
    "byStatus": {"pending": 2, "approved": 1},
    "byFeature": {"cost": {"total": 2, "awaitingDecision": 1, "informational": 0,
      "awaiting": {"byPriority": {"high": {"count": 1, "valueUsd": 40}}, "operatorRequired": 0,
                   "positiveValueUsd": 40, "unvalued": 0, "agentIds": ["agent-fi-cost"]}}},
    "pendingEstimatedValueUsd": 40
  },
  "activity": [ ActivityEvent ],
  "activityTotal": 3,
  "agents": [ AgentRun ],
  "neverRan": ["agent-fi-recall-warranty"]
}
```

`reason` is present only when `queueState` is `unavailable`. `neverRan` lists the relevant
agents with no run record.

`summary.byFeature[feature].awaiting` breaks down that feature's items awaiting a decision (the
ones `awaitingDecision` counts), so the overview's tiles get their figures without the items:
`byPriority` (count and the sum of numeric `estimatedValueUsd`, negatives included, per priority as
`top` orders them; only priorities with items), `operatorRequired` (items with an
`operatorRequiredReason`), `positiveValueUsd` (the sum of values above 0), `unvalued` (items with no
numeric value) and `agentIds` (distinct, sorted, null last). Sums are rounded to cents.

`queueState` is the first thing a screen reads. An empty `items` list is "nothing
to do" only when `queueState` is `empty`:

| `queueState` | Meaning | Screen says |
|---|---|---|
| `data` | items below | the items |
| `empty` | every relevant agent has run, nothing matches | nothing to decide, as of `asOf` |
| `agent_never_ran` | nothing matches and at least one relevant agent has no run record | "<agent> has not run yet" |
| `no_fleets` | a scoped caller holds no fleets | no fleets are assigned to your account |
| `unavailable` | a read failed, or the queue couldn't be read and sent in full; `reason` is `queue_unreadable`, `queue_incomplete` or `runs_unreadable` | couldn't load; never zero |

With items and a non-empty `neverRan` (`data`), say which agents have not run beside the items.

`queue_incomplete` means CMS could not read and send the whole queue in one request, so it shows
none of it, never a cut list:

- the reads did not finish inside the request's 18 s read budget (`READ_BUDGET_SECONDS`, shared by
  every AVX read the request makes, checked before each DynamoDB page),
- a read reached the 200-page backstop (`MAX_PAGES`, per query),
- an unscoped read covers more than 200 CMS fleets, or
- the answer is larger than one Lambda response can carry (`MAX_RESPONSE_BYTES`, 5,500,000 bytes
  as Lambda escapes the body; Lambda's limit is 6,291,556).

On 2026-10-24 (issue `2026-10-24-fi-queue-incomplete-carshare`) the last case applied to requests
with no `feature` for `demo-rental-carshare` (11.65 MB) and for an unscoped "all fleets" read
(15.86 MB). Every screen's request that names features fitted that day (largest 4.45 MB); the
answers grow with each fleet's Findings, including expired FI items kept as history. The overview
and the Warranty page no longer send that request: they use `view` and `feature` (the issue's
`overview-followup/brief.md`, D4). A `full` answer with no `feature` is still withheld at that size.
<!-- verify: LIVE_TESTS=1 python3 -m pytest test_fi_action_queue_carshare_live.py -v -s -k TestDeployedRoute (prints each answer's Lambda payload per fleet; the 2026-10-24 figures come from the issue report's snapshot analysis) -->

The findings Query carries a `FilterExpression` (`findings_filter()`) that returns only rows the
route might show: it drops expired informational Findings and, when `feature` is given, rows of
other features. It never drops a row the route can't render, so such a row still makes every
view of its fleet `unavailable`. With `view=top` it also drops rows whose `recommended_action`
isn't a map. The route's own checks still decide; the filter only saves the
bytes DynamoDB returns (its 1 MB page limit applies before the filter). The filter relies on
DynamoDB treating `size()`, `begins_with()` and comparisons on a missing or other-typed attribute
as false, not as an error, and on it rejecting a placeholder no expression uses; both checked
against staging on 2026-10-24 (issue `2026-10-24-fi-queue-incomplete-carshare`). If DynamoDB
ever rejects the filter, the findings read fails and the queue answers `queue_unreadable`.

`asOf` is the newest finish time among the relevant agents' last runs, or null.
`checkedAt` is when CMS read the tables. Neither replaces an item's `computedAt`.

### QueueItem

```json
{
  "findingId": "AVX-FIND-...",
  "agentId": "agent-2-vehicle-health",
  "findingKind": "health.battery",
  "feature": "health",
  "severity": "attention",
  "confidence": "high",
  "headline": "...", "detail": "...",
  "computedAt": "2026-10-03T02:20:00Z", "expiresAt": "2026-10-11T02:20:00Z",
  "agentVersion": "0.1.0",
  "vin": "MRDN0000000000015",
  "fleetId": "FLEET-A",
  "location": {"locationId": "loc-airport-02"},
  "recommendedAction": {
    "actionKind": "book_recall_service", "targetSystem": "dms",
    "parameters": {"dealer_id": "..."},
    "estimatedValueUsd": 120.0, "estimatedValueBasis": "..."
  },
  "informational": false,
  "autoApprovable": false,
  "operatorRequiredReason": "Booking recall service needs a fleet operator.",
  "disclosureTxt": null,
  "evidence": [{"kind": "...", "source": "...", "value": {}, "computedAt": "...", "provenance": "live", "vin": null}],
  "evidenceTotal": 8,
  "queueStatus": "failed",
  "statusReason": "DMS did not accept the request (HTTP 400).",
  "errorStatus": 400,
  "decision": Decision
}
```

- `fleetId` is the fleet whose Findings partition holds the item (added 2026-10-30, spec
  `2026-10-30-fi-queue-tile-approve`): always one of the caller's fleets, also under "All
  fleets". It is the partition key, not `scope.fleet_id` and not the request's `fleetId`.
  Older answers lack it; readers must tolerate its absence.
- `vin` is set for a VIN-scoped item; `location` is `{locationId}` or
  `{fromLocationId, toLocationId}` or null.
- `informational: true` means no `recommendedAction`: show it with its evidence and
  "as of" time, with no approve or decline (spec R6). Agent 2's health items are
  informational in Stage A.
- An expired informational item is not returned (it no longer holds). An expired FI
  item is returned with status `expired`.
- `autoApprovable` says whether an auto-approval rule could ever decide the item;
  `operatorRequiredReason` says why a fleet operator must, from CMS's pinned copy of
  AVX's policy table. Both are false/null for informational items.
- `evidence` holds at most 10 entries; `evidenceTotal` is the full count.
- `decision` is null until someone decides.
- `pairedBooking` (`view=page` and `view=top` only; AVX spec `2026-11-02-fi-ground-book-return`): on each
  **pending** `ground_vehicle` item from `agent-fi-fleet-health`, the booking the same approval would make:
  `{"findingId": str|null, "dealerId": str|null, "willBook": bool, "reason": str|null}`. `willBook` is true when
  `reason` is null. Otherwise `reason` is the pairing rule's answer: `not_fleet_health`, `no_booking_item` (no
  undecided, unexpired booking Finding for this car covering every grounded code), `already_decided`, `no_dealer` or
  `disclosure_differs` (the booking's directive isn't the grounding's, so it stays its own decision); `findingId` is
  the booking it is about, or null for the first two. Absent on every other item and view. Server `fleet_health` group
  members (`view=page` `groups[].members[]`, `view=top` `group.members[]`) carry `actionKind` and `pairedBooking` when
  the member item has one, and only then. <!-- verify: grep -n '"willBook": reason is None' fi_action_queue.py -->

### Queue status (§ 3)

`pending`, `expired`, `rejected` (declined by a person), `blocked` (a guardrail
stopped it), `refused` (the target system said no), `failed`, `executed`,
`stalled`, `approved`, `overridden`, `auto_approved`, plus `cancelled` and
`unknown`, which no current writer produces.

`statusReason` is set for `blocked`, `refused`, `failed` and `stalled`; show it next
to the status. It is one of:
- for `refused`, the target's own words when AVX recorded them (AVX contract § 10b,
  v2.8): CMS's sentence (`Vehicle <vin> is grounded and can't be moved.`) or DMS's
  warranty reason code (`miles_term_expired`). Shown only for target `cms` on a 4xx
  other than 401, 403, 404, 405, 408, 415, 425 and 429, or `dms` on a 422, and only when the stored `target_reason` is
  exactly AVX's cleaned form (plain text, at most 200 characters, no controls, no `<`
  or `>`); otherwise the § 10a sentence below. It comes from another system: render it
  as text. This Lambda runs Python 3.9, older Unicode than AVX's 3.12, so a sentence
  with a newer character falls back to the § 10a sentence;
- a sentence from § 10a's fixed vocabulary;
- `AVX did not record a reason.` when the entry has none;
- `AVX recorded a reason this screen cannot show.` when the stored text is not in
  the vocabulary (it is never rendered);
- for `stalled`: `AVX recorded this approval, but the system it was sent to never
  reported back.`

`errorStatus` is the target's HTTP status, when there was one.

### Decision

```json
{
  "actionId": "AVX-ACT-...", "findingId": "...", "actionKind": "...", "targetSystem": "...",
  "status": "failed", "decision": "approved",
  "decidedByKind": "operator", "decidedByYou": true, "decidedByName": "Alice Arora",
  "createdAt": "...", "updatedAt": "...", "targetRef": null,
  "parameters": {},
  "auditTrail": [{"at": "...", "fromStatus": "...", "toStatus": "failed", "failureKind": "executor_terminal_error",
                  "failureReason": "...", "errorStatus": 400, "guardrail": null,
                  "targetReason": null}]
}
```

`targetReason` is the target's own refusal words (§ 10b): CMS's sentence or DMS's reason
code, with the same rule as `statusReason` above, or null. `failureReason` is still the § 10a sentence.

`decidedByKind` is `operator`, `user` or `rule`. `decidedByYou` says whether it was the caller.
AVX stores the decider as a Cognito `sub`; the sub itself never leaves CMS.

`decidedByName` is the decider's display name, which CMS looks up in its own user pool
(`cognito-idp:ListUsers` by `sub`) while it reads the queue. AVX's contract is unchanged.
Set only in `GET /api/v1/fleet-intelligence/actions` responses, on Decisions and `decided` events; `POST approve` and `POST decline` return it as `null`.
- **Only for items in the body.** Names are looked up for the decided items and `decided`
  activity events this response carries, after fleet scope, filters and view are applied, so
  a caller only ever sees names on items they can already see. `view=summary` and `view=top`
  make no lookups.
- **What the name is.** The user's `name` attribute, else `given_name` plus `family_name`.
  Email, username and `sub` are never returned. Rule decisions, a `sub` that isn't a UUID, or
  a user with neither attribute give `null`.
  <!-- verify: grep -n -A12 'def _display_name_from_attrs' modules/cms_ui/source/handlers/main_api/fi_action_queue.py -->
- **When a lookup fails** (throttling, timeout, no user), the name is `null` and the route
  still answers 200. Lookups stop at a 2 s deadline starting when the name phase begins (after
  items and activity are gathered). A lookup past 20 uncached deciders or past the 2 s deadline
  is skipped and the name is `null`; each lookup has 1 s connect and read timeouts and no retry.
  A name, or the finding that there is none, is cached per Lambda container for 300 s; a lookup
  that raised an exception is cached for 30 s, so screens show the generic wording during that window.
  <!-- verify: grep -nE '^(MAX_DECIDER_SUBS|_NAME_CACHE_TTL_S|_NAME_CACHE_EXCEPTION_TTL_S|COGNITO_DEADLINE_S) =' modules/cms_ui/source/handlers/main_api/fi_action_queue.py; grep -n -A4 '_COGNITO_CONFIG = ' modules/cms_ui/source/handlers/main_api/index.py -->

The cards say "Approved by you" for the caller's own decisions, "Approved by <name>" when
`decidedByName` is set, and "by an auto-approval rule" for rule decisions whatever the name
field holds. When there is no name they keep the generic wording ("by a fleet operator" or "by a user").
<!-- verify: grep -n -B2 -A8 'if (d.decidedByYou)' modules/cms_ui/source/frontend/src/components/fleet-intelligence/action-queue/labels.ts -->

**Screens that do not read `decidedByName`**: the overview Agent activity tile, the full Agent activity
screen (`/fleet-intelligence/activity`) and Rebalancing Agent Activity all build their rows with `activityAgent` in
`fiApiSources.ts`, which ignores `decidedByName`.
<!-- verify: grep -n -A5 'export function activityAgent' modules/cms_ui/source/frontend/src/components/fleet-intelligence/overview/fiApiSources.ts; grep -n 'activityAgent(' modules/cms_ui/source/frontend/src/components/rebalancing/FleetRebalancingDashboard.tsx modules/cms_ui/source/frontend/src/components/fleet-intelligence/activity/AgentActivityPage.tsx -->

### ActivityEvent

Newest first, per the sort order in `view=activity` above (which applies to both `view=activity`
and `view=full`). In `view=activity` with paging, each page has at most `limit` events;
`activityTotal` is the full count across all pages. In `view=full`, returned at most 100 events.
<!-- verify: grep -nE "^MAX_ACTIVITY =" modules/cms_ui/source/handlers/main_api/fi_action_queue.py -->

- `{"type": "recommended", "at", "findingId", "feature", "agentId", "agentVersion", "headline"}`
- `{"type": "decided", "at", "findingId", "actionId", "feature", "decision", "decidedByKind", "decidedByName"}` (`decidedByName` is looked up for the decided events the answer carries: the page in `view=activity`, the first 100 in `view=full`)
- `{"type": "status", "at", "findingId", "actionId", "feature", "fromStatus", "toStatus", "failureKind", "failureReason", "errorStatus", "guardrail", "targetReason"}`

### AgentRun

```json
{
  "agentId": "agent-2-vehicle-health", "label": "Vehicle health agent",
  "state": "ran", "lastRanAt": "2026-10-03T14:51:49Z", "stale": false,
  "components": [{"component": "battery", "cadence": "daily", "state": "never_ran",
                  "status": null, "startedAt": null, "finishedAt": null, "stale": false}]
}
```

- `state`: `ran`, `never_ran` or `unavailable`.
- `stale` is true when a scheduled component's last run is older than its window
  (27 h daily, 2 h for diagnostics). The auto-approval evaluator is event-driven and
  never stale.
- The three FI agents (`agent-fi-cost`, `agent-fi-recall-warranty`,
  `agent-fi-rebalancing`) have no components until their stage ships, so they read
  `never_ran`.

Which agents a response lists follows `feature`: `cost` → cost agent; `recall` and
`warranty` → recall and warranty agent; `rebalancing` → rebalancing agent;
`health` → vehicle health agent.

## `POST /api/v1/fleet-intelligence/actions/{findingId}/approve`

Body: `{}` to approve as recommended, or `{"parameters": {...}}` to override. `bookService` (a JSON boolean) may be
added; `true` is accepted only for a `ground_vehicle` Finding from `agent-fi-fleet-health`, and `false` is the same as
absent. Anything else is 400 `invalid_body`. CMS fills `action_kind` and `target_system` from the item's
recommendation.

**Ground and book (`"bookService": true`, AVX spec `2026-11-02-fi-ground-book-return`).** CMS approves the grounding
through AVX exactly as without the flag. Only when AVX answers it 2xx with status `in_progress`, `executed` or
`completed` does CMS find the paired booking (the same rule as `pairedBooking`, over the car's Findings by `vin`) and
approve it through AVX with the same operator token. The HTTP status and `decision`/`item` are always the
grounding's; nothing about the booking changes them. The answer adds:

```json
"booking": {"status": "booked" | "not_booked", "reason": str|null, "findingId": str|null,
            "decision": Decision|null, "item": QueueItem|null}
```

`booked` means AVX answered the booking 2xx with status `in_progress`, `executed` or `completed`; then `item` is the
booking's own queue item, decided. For `not_booked`, `reason` is a pairing reason (above) or one of:
`grounding_not_made` (the grounding answer wasn't one of those statuses, e.g. `pending_execution`, declined or failed;
no booking is looked up or sent), `booking_lookup_failed`, `booking_refused` (AVX 4xx, or CMS's own write check on the
booking's fleet refusing it; 409 maps to `already_decided`),
`booking_failed` (AVX 2xx with a failed, declined, dismissed or cancelled status) and `booking_unconfirmed` (AVX 5xx,
no answer, a bad answer, `pending_execution`, or an error after the lookup; AVX may have recorded the booking). When
AVX recorded a booking Action, `decision` is it. Without the flag the answer has no `booking`.
<!-- verify: grep -n 'GROUNDING_MADE_STATUSES = frozenset' fi_action_queue.py -->

## `POST /api/v1/fleet-intelligence/actions/{findingId}/decline`

Body: `{}` or `{"reason": "..."}` (at most 500 characters).

Both return 200 `{"decision": Decision, "item": QueueItem}`. `item.queueStatus` and
`item.statusReason` are already the new state, so a failed approve shows its reason
at once (spec D14).

A 200 does not by itself mean the approval went through: when a guardrail blocks it or
the target refuses or fails it, AVX still answers 200 with the stored Action, and
`item.queueStatus` is `blocked`, `refused` or `failed`. Read `item.queueStatus`, as the
screens do. The overview Action Queue tile's **Approve selected** (spec
`2026-10-30-fi-queue-tile-approve`) calls approve once per selected item with body `{}`,
4 at a time, and counts an answer as approved only when `item.queueStatus` is
`approved`, `overridden`, `auto_approved`, `executed` or `stalled`; any other status
shows as "<status>: <statusReason>" on that row. <!-- verify: grep -nE "export const (APPROVED_STATUSES|TILE_CONCURRENCY)" modules/cms_ui/source/frontend/src/components/fleet-intelligence/overview/tileApprove.ts -->

Errors, `{"error": code, ...}`:

| Status | `error` | Meaning |
|---|---|---|
| 400 | `not_a_queue_item` | the item is informational |
| 400 | `invalid_body`, `invalid_json`, `invalid_finding_id`, `parameters_too_large` | bad request |
| 401 | `no_token` | |
| 404 | `not_found` | an unscoped caller on a Finding that does not exist (a scoped caller gets 403) |
| 403 | `read_only`, `fleet_not_in_scope` | CMS's check (`read_only` includes a platform-admin who is also a fleet-viewer) |
| 403 / 4xx | AVX's code, or `avx_refused`; `avxStatus` is set | AVX's check or validation |
| 409 | `already_decided` (+ `actionId`) | someone decided first |
| 502 | `avx_error`, `avx_bad_response` | AVX failed |
| 503 | `approvals_unavailable`, `queue_unreadable` | not configured, or the item could not be read |
| 504 | `avx_unreachable` | no answer from AVX; the decision may have been recorded, so reload |

## `GET /api/v1/fleet-intelligence/approval-rules?fleetId=`

`fleetId` is required (400 `fleet_id_required`).

```json
{
  "fleetId": "FLEET-A", "checkedAt": "...", "rulesState": "empty",
  "rules": [{"fleetId": "FLEET-A", "ruleId": "...", "actionKind": "acknowledge_only",
             "enabled": false, "limit": null, "updatedAt": "..."}],
  "ruleableKinds": ["acknowledge_only"],
  "neverAutoApproved": [{"actionKind": "exempt_recall", "guardrail": "G1",
                         "reason": "A safety recall is never auto-exempted."}],
  "evaluator": AgentRun
}
```

`rulesState` is `data`, `empty` or `unavailable` (with `reason`).

## `PUT /api/v1/fleet-intelligence/approval-rules/{fleetId}/{ruleId}`

Body: `{"actionKind": "acknowledge_only"}` creates a rule, always switched off;
`{"enabled": true}` switches an existing rule on. The client picks `ruleId`
(letters, digits, `.`, `_`, `:`, `-`; up to 128). Returns `{"rule": Rule}`. AVX
answers 400 `rules_are_created_disabled` to a create with `enabled: true`, and 400
`guarded_kind` or `kind_not_auto_approvable` to a kind that cannot be ruled.

## `DELETE /api/v1/fleet-intelligence/approval-rules/{fleetId}/{ruleId}`

204 with no body.
