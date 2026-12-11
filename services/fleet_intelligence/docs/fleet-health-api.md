# Fleet Health API — CMS FI Lambda, Stage D

**Spec**: `.kiro/specs/2026-10-05-fi-fleet-health-stage-d/` decisions D4, D6, D7, D9  
**Lambda**: `services/fleet_intelligence/index.py`  
**Auth module**: `services/fleet_intelligence/_auth.py`

This document covers the routes added or extended by Stage D on the fleet-operator surface of
`/api/v1/fleet-intelligence/`. Every route listed here enforces CMS fleet scope; population routes
for the vehicle maker are in `modules/connected_services_ui/docs/population-api.md`.

Existing routes (`/cpm`, `/lifecycle`, `/pm/compliance`) are unchanged unless noted.
`POST /pm/schedules` and `POST /pm/schedules/{id}/complete` now return 410 Gone, directing
callers to `POST /api/v1/fleet-intelligence/pm/plans` and its completion route. Stage C's
groundings routes (§ 4 below) are extended but not replaced.

---

## Authentication and fleet scope

All routes in this document require a Cognito JWT from the CMS user pool, validated at the API
Gateway authorizer. `_auth.claims_from_event` extracts `cognito:groups` and `custom:fleetIds`
from the token.

| Group | Scope |
|---|---|
| `platform-admin` | Cross-fleet read (all routes) |
| `fleet-viewer` | Cross-fleet read |
| `fleet-operator` | Scoped to own `custom:fleetIds`; required for all write routes |
| `fleet-guest` | Scoped to own `custom:fleetIds`; read only |
| `dispatcher` | Scoped to own `custom:fleetIds`; read only |
| `connected-services`, `product-engineer` | **403 on every fleet route**; these groups use population routes |
| Any other group | 403 |

A scoped caller (`fleet-operator`, `fleet-guest`, `dispatcher`) must supply `fleetId` on every
request; a portal-wide (no `fleetId`) request from a scoped caller is 403.

Error shape for authorization failures:

```json
{ "error": "Not authorized for the requested fleet scope" }
```

---

## 1. Fault view routes (spec D4)

The fault data is served from an hourly S3 cache written by the FI Lambda's scheduled
`refresh-health-cache` task. The cache holds one object per view, written from ADP views
`vehicle_fault_status` and `fault_fleet_summary` in `adp_{stage}_fleet_health`. A cache
object older than 26 hours is treated as unavailable; **the response is never an empty list in that
case** — it is always an explicit `unavailableReason`.

### 1.1 `GET /api/v1/fleet-intelligence/faults`

Paged list of vehicle-level fault status. Served from the `vehicle_fault_status` cache.

**Authorization**: fleet scope enforced by `_authorize_or_403`; `fleetId` required for scoped groups.

**Query parameters**

| Name | Type | Required | Description |
|---|---|---|---|
| `fleetId` | string | Required for scoped groups | Filters to one fleet. Absent, blank or `__all__` means portal-wide, which only cross-fleet groups may request. |
| `code` | string | No | Filter to one OBD/DTC code (exact match, e.g. `P0AA6`). |
| `severity` | string | No | Filter by band: `p0`, `attention`, `soon`, or `routine`. |
| `model` | string | No | Filter by vehicle model name (from `vehicle_identity`). |
| `modelYear` | string | No | Filter by model year (four-digit, e.g. `2024`). |
| `status` | string | No | `open` or `cleared`. Default: all. |
| `pageToken` | string | No | Opaque token from the previous response's `nextPageToken`. |
| `limit` | integer | No | Items per page; default 100 <!-- verify: grep -n 'DEFAULT_LIMIT = ' services/fleet_intelligence/health_source.py -->, max 500 <!-- verify: grep -n 'MAX_LIMIT = ' services/fleet_intelligence/health_source.py -->. |

**Response 200**

```json
{
  "data": [
    {
      "vin": "MRDAZ2024FHC00001",
      "vehicleId": "VEH-MFHC-0001",
      "code": "P0A0F",
      "fleetId": "flt-mrd-fhc-001",
      "firstSeen": "2026-10-01",
      "lastSeen": "2026-10-09",
      "occurrences": 3,
      "severityBand": "p0",
      "system": "hv_battery",
      "componentId": "bat-cell-module",
      "status": "open",
      "repairRef": null,
      "repairedOn": null,
      "catalogVersion": "2.0.0",
      "dataAsOf": "2026-10-10",
      "model": "Azimuth",
      "modelYear": 2024
    }
  ],
  "total": 1,
  "computedAt": "2026-10-10T11:00:00+00:00",
  "provenance": "generated",
  "fleetCovered": null,
  "managedVehicles": null
}
```

| Field | Description |
|---|---|
| `vin` | Vehicle VIN. |
| `vehicleId` | CMS vehicle identifier. |
| `code` | OBD/DTC fault code. |
| `fleetId` | Fleet containing this VIN. |
| `firstSeen` | Earliest `raised_at` across all occurrences of this (vin, code). |
| `lastSeen` | Most recent `raised_at`. |
| `occurrences` | Count of distinct fault events for this (vin, code). |
| `severityBand` | `p0`, `attention`, `soon`, or `routine` (from `fault_codes`). |
| `system` | Vehicle system from `fault_codes.system`. |
| `componentId` | FK to `engineering_components`; null when no tracked component. |
| `status` | `open` (any occurrence has no `cleared_at`) or `cleared`. |
| `repairRef` | `ro_id` or `service_id` of the closing repair record; non-null only for `p0` cleared faults. |
| `repairedOn` | Date of the repair referenced by `repairRef`. |
| `catalogVersion` | `fault_codes.catalog_version` in effect when the cache was last written. |
| `dataAsOf` | ADP's `data_as_of`: the date of the data the view was built from (not the cache refresh time; that is `computedAt`). |
| `model` | Vehicle model name from `vehicle_identity`. |
| `modelYear` | Model year as a four-digit integer. |
| `computedAt` | ISO 8601 timestamp of the cache object. |
| `dataAsOf` (top level) | Newest ADP `data_as_of` among the fleet's rows: how old ADP's data is. `null` when the scope has no rows. Old ADP data is shown with its date, not refused (return to service does refuse it, § 4.2). |
| `total` | Total count of rows in the scope before paging. |
| `fleetCovered` | Fleet coverage status: true (vehicles in ADP fleet history), false (not yet), or null (coverage unknown). |
| `managedVehicles` | Count of managed vehicles in the fleet, or null when unknown. |
| `nextPageToken` | Absent when there is no next page. |

**Response 200 — unavailable**

Returned when the cache object is absent, unreadable, or older than 26 hours. **Never** an empty
`data` list; always a non-null `unavailableReason`.

```json
{
  "data": null,
  "unavailableReason": "stale",
  "lastComputedAt": "2026-10-09T11:00:00+00:00",
  "provenance": "generated"
}
```

`unavailableReason` values: `not_computed`, `read_failed`, `stale`, `unexpected_shape`.

**Response 400** — malformed query parameter.  
**Response 403** — authorization failed (see § Authentication).

---

### 1.2 `GET /api/v1/fleet-intelligence/faults/summary`

Per-fleet, per-code, per-severity aggregate. Served from the `fault_fleet_summary` cache.
Grounded vehicle counts come from CMS's `cms-{stage}-storage-vehicle-groundings` table, not from
ADP (spec D4). The FI Lambda combines both in this response.

**Authorization**: fleet scope.

**Query parameters**

| Name | Type | Required | Description |
|---|---|---|---|
| `fleetId` | string | Required for scoped groups | See § 1.1. |
| `severity` | string | No | Filter by band. |

**Response 200**

```json
{
  "data": [
    {
      "fleetId": "flt-mrd-fhc-001",
      "code": "P0A0F",
      "severityBand": "p0",
      "vehiclesOpen": 1,
      "vehiclesCleared": 0,
      "firstSeenFleet": "2026-10-01",
      "lastSeenFleet": "2026-10-09",
      "dataAsOf": "2026-10-10",
      "vehiclesGrounded": 1
    }
  ],
  "groundedVehicles": 1,
  "openVehiclesByBand": {
    "p0": 1,
    "attention": 0,
    "soon": 0,
    "routine": 0
  },
  "computedAt": "2026-10-10T11:00:00+00:00",
  "provenance": "generated",
  "fleetCovered": null,
  "managedVehicles": null
}
```

`vehiclesGrounded` is the count of open groundings on this fleet whose reason is `fault` and whose
`faultCodes` array contains this `code`. Source: CMS groundings table, not ADP. `groundedVehicles`
is the count of distinct vehicles with any open grounding (recall or fault) on the requested fleet;
`null` on a cross-fleet read (no `fleetId`), which can't list every fleet's groundings.
Top-level `dataAsOf` is the newest ADP `data_as_of` among the scope's summary rows (`null` with none), as on § 1.1.
`openVehiclesByBand` counts distinct vehicles by their worst open fault band (a vehicle with codes
in both `p0` and `attention` is counted once under `p0`); null when this view lacks the data,
never 0.

Unavailable response shape is the same as § 1.1.

**Response 403** — authorization failed.

---

### 1.3 `GET /api/v1/fleet-intelligence/vehicles/{vin}/faults`

Per-vehicle fault history. Served from the `vehicle_fault_status` cache, filtered to one VIN.

**Authorization**: fleet scope checked against the vehicle's fleet (from the cached row's `fleetId`
or the CMS vehicles table). A scoped caller may only access VINs in their own fleets.

**Path parameters**

| Name | Description |
|---|---|
| `vin` | Validated 17-character VIN (pattern `^[A-HJ-NPR-Z0-9]{17}$`). |

**Query parameters**

| Name | Type | Required | Description |
|---|---|---|---|
| `fleetId` | string | Required for scoped groups | Fleet scope for authorization. Must match the vehicle's enrolled fleet. |

**Response 200**

```json
{
  "vin": "MRDAZ2024FHC00001",
  "fleetId": "flt-mrd-fhc-001",
  "data": [
    {
      "code": "P0A0F",
      "firstSeen": "2026-10-01",
      "lastSeen": "2026-10-09",
      "occurrences": 3,
      "severityBand": "p0",
      "system": "hv_battery",
      "componentId": "bat-cell-module",
      "status": "open",
      "repairRef": null,
      "repairedOn": null,
      "catalogVersion": "2.0.0",
      "dataAsOf": "2026-10-10"
    }
  ],
  "computedAt": "2026-10-10T11:00:00+00:00",
  "dataAsOf": "2026-10-10",
  "provenance": "generated"
}
```

**Response 404** — VIN not found in the fault cache for the authorized scope.  
**Response 400** — blank `fleetId` query parameter.  
**Response 403** — authorization failed (scoped caller accessing a VIN outside their fleet).  
Unavailable response shape is the same as § 1.1.

---

## 2. PM plan routes (spec D6)

PM plans replaced the per-vehicle `pm-schedules` table, which was deleted on staging on 2026-10-26. The new CMS table is
`cms-{stage}-storage-pm-plans` (PK `fleetId`, SK `planId`). Plans flow to ADP through the
`cms_ingest` pipeline; ADP's `pm_vehicle_status` view then
computes per-vehicle due status, which the `GET /pm/compliance` route reads from the health cache.

Write access is `fleet-operator` and `platform-admin` (contract § 1.2 — platform-admin is treated
as an operator on every fleet). Other cross-fleet groups and read-only groups are not authorized.
Each write takes the operator's `sub` from the verified token; a body `createdBy` or `completedBy`
field is ignored.

### 2.1 `GET /api/v1/fleet-intelligence/pm/compliance`

Per-vehicle PM compliance from ADP's `pm_vehicle_status` view (plans, service records, DMS repair
orders and operator completions), read through the hourly health cache (§ 5).

**Authorization**: fleet scope.

**Query parameters**

| Name | Type | Required | Description |
|---|---|---|---|
| `fleetId` | string | Required for scoped groups | Filters to one fleet. Absent, blank or `__all__` means portal-wide, which only cross-fleet groups may request. |
| `taskCode` | string | No | Filter to one PM task code (e.g. `TIRE_ROTATION`). |
| `status` | string | No | Filter: `overdue`, `due`, `current`, `no_history`. |

Valid `taskCode` values: `TIRE_ROTATION`, `BRAKE_INSPECTION`, `SCHEDULED_MAINTENANCE`,
`HV_BATTERY_CHECK`, `CABIN_FILTER`, `OIL_CHANGE`.

**Response 200**

```json
{
  "summary": {
    "byStatus": {
      "overdue": 1,
      "due": 1,
      "current": 1,
      "no_history": 1
    },
    "byTask": {
      "BRAKE_INSPECTION": {
        "overdue": 0,
        "due": 1,
        "current": 0,
        "no_history": 1
      },
      "TIRE_ROTATION": {
        "overdue": 1,
        "due": 0,
        "current": 1,
        "no_history": 0
      }
    }
  },
  "data": [
    {
      "vin": "MRDAZ2024FHC00001",
      "vehicleId": "VEH-MFHC-0001",
      "fleetId": "flt-mrd-fhc-001",
      "taskCode": "TIRE_ROTATION",
      "basis": "mileage",
      "intervalValue": 10000,
      "lastDoneDate": "2025-12-01",
      "lastDoneSource": "operator",
      "nextDueDate": null,
      "nextDueMiles": 5000,
      "status": "overdue",
      "dataAsOf": "2026-10-10"
    }
  ],
  "total": 1,
  "dataAsOf": "2026-10-10",
  "computedAt": "2026-10-10T11:00:00+00:00",
  "provenance": "generated",
  "fleetCovered": null,
  "managedVehicles": null
}
```

`no_history` items carry `lastDoneDate: null`, `nextDueDate: null`, `nextDueMiles: null`, and
must never be shown as overdue in the UI — spec D6 requires "No service history" with its reason.

`summary` is `null` when the fleet scope has no rows and its coverage is unknown or it is not yet
in the fleet history (`fleetCovered` is `null` or `false`); a covered fleet with no rows keeps
zero counts in `summary.byStatus`.

Unavailable response shape is the same as § 1.1.

---

### 2.2 `GET /api/v1/fleet-intelligence/pm/plans`

List PM plans for a fleet. Reads from the CMS `pm-plans` DynamoDB table directly (not the ADP
cache).

**Authorization**: fleet scope.

**Query parameters**

| Name | Type | Required | Description |
|---|---|---|---|
| `fleetId` | string | Required | Fleet whose plans to return. Required for all callers including `platform-admin`. |
| `vehicleId` | string | No | Filter to plans applying to a single vehicle (by explicit `vehicleId` or matching `appliesTo`). |

**Response 200**

```json
{
  "data": [
    {
      "planId": "plan-uuid-1234",
      "fleetId": "flt-meridian-range-001",
      "taskCode": "TIRE_ROTATION",
      "basis": "calendar",
      "intervalValue": 180,
      "appliesTo": {
        "powertrains": ["ev", "hybrid"],
        "models": null,
        "modelYearMin": null,
        "modelYearMax": null,
        "vehicleId": null
      },
      "completions": [],
      "createdBySub": "cognito-sub-abc123",
      "updatedAt": "2026-10-01T10:00:00+00:00"
    }
  ]
}
```

`appliesTo.vehicleId` is non-null for single-vehicle plans; the other fields in `appliesTo` are
null for those plans. For fleet-wide plans, `vehicleId` is null and at least one of `powertrains`,
`models`, `modelYearMin`, or `modelYearMax` scopes the plan.

---

### 2.3 `POST /api/v1/fleet-intelligence/pm/plans`

Create a new PM plan (fleet-wide or single-vehicle).

**Authorization**: `fleet-operator` and `platform-admin` (contract § 1.2 — platform-admin is
treated as an operator on every fleet). Other cross-fleet groups and read-only groups are not
authorized to write PM plans.

**Request body** (JSON)

```json
{
  "fleetId": "flt-meridian-range-001",
  "taskCode": "TIRE_ROTATION",
  "basis": "calendar",
  "intervalValue": 180,
  "appliesTo": {
    "powertrains": ["ev"],
    "models": null,
    "modelYearMin": null,
    "modelYearMax": null,
    "vehicleId": null
  }
}
```

| Field | Type | Required | Validation |
|---|---|---|---|
| `fleetId` | string | Yes | Must match caller's fleet scope. |
| `taskCode` | string | Yes | One of the six valid task codes (§ 2.1). |
| `basis` | string | Yes | `calendar` or `mileage`. |
| `intervalValue` | integer | Yes | Positive integer. For `calendar`: days; for `mileage`: miles. |
| `appliesTo` | object | Yes | Exactly one of `vehicleId` non-null, or at least one scope field (`powertrains`, `models`, `modelYearMin`, `modelYearMax`) non-null. |
| `appliesTo.vehicleId` | string | No | Non-null for a single-vehicle plan. When set, all other `appliesTo` fields must be null. |
| `appliesTo.powertrains` | array\<string\> | No | Subset of `["ev","hybrid","ice"]`. |
| `appliesTo.models` | array\<string\> | No | Model names from `vehicle_identity`. |
| `appliesTo.modelYearMin` | integer | No | Inclusive lower bound for model year. |
| `appliesTo.modelYearMax` | integer | No | Inclusive upper bound. |
| `startDate` | string | No | Optional date `YYYY-MM-DD` (UTC), at most 366 days ahead; defaults to today. A calendar plan with no completion yet shows it as the next due date; mileage plans don't use it. |

**Response 201** — `planId` and the full plan object (same shape as GET item).

**Response 400** — missing required fields, invalid `taskCode`, invalid `basis`, invalid
`appliesTo` combination (e.g. `vehicleId` set alongside scope fields).  
**Response 403** — caller is not a `fleet-operator` for the requested fleet.  
**Response 409** — a plan for this `(fleetId, taskCode)` combination already exists with identical
`appliesTo` scope. (Duplicate single-vehicle plan for the same vehicle and task is rejected.)

---

### 2.4 `PUT /api/v1/fleet-intelligence/pm/plans/{planId}`

Edit an existing plan. Only `intervalValue`, `appliesTo` and `startDate` may change; `taskCode` and `basis` are
immutable after creation.

**Authorization**: `fleet-operator` and `platform-admin` (contract § 1.2), scoped to the plan's
`fleetId` (looked up from DynamoDB). Other cross-fleet groups and read-only groups may not update.

**Path parameters**

| Name | Description |
|---|---|
| `planId` | UUID of the plan to edit. |

**Query parameters**

| Name | Type | Required | Description |
|---|---|---|---|
| `fleetId` | string | Yes | Fleet scope for authorization (must match the stored plan). |

**Request body** (JSON) — only the fields to change; omitted fields keep their current value.

```json
{
  "intervalValue": 365,
  "appliesTo": {
    "powertrains": ["ev", "hybrid"],
    "models": null,
    "modelYearMin": null,
    "modelYearMax": null,
    "vehicleId": null
  },
  "startDate": "2026-01-01"
}
```

**Response 200** — the updated plan object.  
**Response 400** — invalid field values or mutating an immutable field.  
**Response 403** — not authorized for the plan's fleet.  
**Response 404** — plan not found.

---

### 2.5 `POST /api/v1/fleet-intelligence/pm/plans/{planId}/complete`

Record an operator completion against a plan. Appends to the plan's `completions[]` array and
records the operator's Cognito `sub` from the token (not from the body).

**Authorization**: `fleet-operator` and `platform-admin` (contract § 1.2), scoped to the plan's
`fleetId`. Other cross-fleet groups and read-only groups may not record completions. The
operator's `sub` is taken from `claims["sub"]`; a `completedBySub` body field is silently ignored.

**Path parameters**

| Name | Description |
|---|---|
| `planId` | UUID of the plan to mark complete. |

**Request body** (JSON)

```json
{
  "fleetId": "flt-meridian-range-001",
  "vehicleId": "MRDN0000000000001",
  "completedDate": "2026-10-05"
}
```

| Field | Type | Required | Validation |
|---|---|---|---|
| `fleetId` | string | Yes | Fleet scope for authorization. |
| `vehicleId` | string | Yes | The vehicle the task was completed on. Must be in the plan's scope. |
| `completedDate` | string | Yes | ISO-8601 date (`YYYY-MM-DD`). |

**Response 200**

```json
{
  "planId": "plan-uuid-1234",
  "completion": {
    "vehicleId": "MRDN0000000000001",
    "completedDate": "2026-10-05",
    "completedBySub": "cognito-sub-abc123",
    "source": "operator"
  }
}
```

**Response 400** — missing required fields, malformed date, `vehicleId` not in the plan's scope.  
**Response 403** — not authorized for the plan's fleet.  
**Response 404** — plan not found.

---

## 3. Health findings rollup route (spec D7)

Agent 2's (nightly health agent's) findings are stored in the AVX findings table indexed by
`by_fleet`. The FI Lambda reads this index at the hourly cache refresh and writes a per-fleet
summary; this route serves that summary.

### 3.1 `GET /api/v1/fleet-intelligence/health-findings`

Fleet-level rollup of Agent 2 health findings (`agent-2-vehicle-health`). Count by kind and
severity, with individual finding summaries.

**Authorization**: fleet scope.

**Query parameters**

| Name | Type | Required | Description |
|---|---|---|---|
| `fleetId` | string | Required for scoped groups | Filters to one fleet. Absent, blank or `__all__` means portal-wide, which only cross-fleet groups may request. |
| `severity` | string | No | Filter: `p0`, `attention`, `soon`, `routine`. |
| `kind` | string | No | Filter by finding kind (`brakes`, `tires`, `battery`, `diagnostics`). |
| `pageToken` | string | No | Pagination token. |
| `limit` | integer | No | Items per page; default 100, max 500. |

**Response 200**

```json
{
  "fleetId": "flt-mrd-fhc-001",
  "summary": {
    "p0": 0,
    "attention": 1,
    "soon": 0,
    "routine": 0,
    "informational": 0
  },
  "byKind": {
    "tire_wear": 1
  },
  "data": [
    {
      "findingId": "FIND-FHC-001",
      "vin": "MRDAZ2024FHC00001",
      "vehicleId": "VEH-MFHC-0001",
      "fleetId": "flt-mrd-fhc-001",
      "kind": "tire_wear",
      "severity": "attention",
      "agentId": "tier2-platform-health",
      "computedAt": "2026-10-10T11:00:00+00:00",
      "expiresAt": "2026-10-17T11:00:00+00:00",
      "headline": "Left front tire approaching rotation threshold",
      "evidence": [
        {
          "metric": "tread_depth_mm",
          "value": 4.2,
          "threshold": 4.0
        }
      ]
    }
  ],
  "total": 1,
  "computedAt": "2026-10-10T11:00:00+00:00",
  "provenance": "generated",
  "fleetCovered": null,
  "managedVehicles": null
}
```

Unavailable response (cache absent, stale, or unreadable): same shape as § 1.1 with
`data: null`.

**Response 403** — authorization failed.

---

## 4. Groundings — fault form extension (spec D9)

### 4.0 Canonical repair rule

**Source**: `decisions.md` "Group 1 review cycle 2 — the canonical repair rule" (2026-10-05).
Every document and test uses this rule exactly. It supersedes all per-document phrasings of
"cleared through the service record".

**Decision — the one rule every document and test uses:**
- For a (vin, code), its **anchor** is the latest sighting across all its events:
  `max(last_seen_at)`, where each event's `last_seen_at` is its last occurrence (equal to
  `raised_at` for a single occurrence). `fleet_ops.faults` gains `last_seen_at` so stage 2's CMS
  side can carry `dtc-history`'s `lastSeenAt`.
- A **qualifying repair** is a DMS repair order for the VIN with status exactly `Ready`,
  `Delivered` or `Invoiced` and a line whose labor op maps to the code (configuration).
  `service_records` is not a repair source.
- `repair_ref`/`repaired_on` = the earliest qualifying repair dated **on or after the anchor**
  (same day counts). No lookback limit. If none, both are null.
- So a sighting after a repair moves the anchor past it and clears `repair_ref`; a vehicle that
  keeps reporting the code after a repair stays unrepaired.
- Return to service (D9) needs a non-null `repair_ref` for every code on the
  vehicle's fault groundings, read from a fresh cache.

---

Stage C created two groundings routes; Stage D adds the **fault form** of `ground_vehicle` and
extends the **return-to-service** refusal rule. Stage C's recall form is unchanged.

### 4.1 `POST /api/v1/fleet-intelligence/groundings` (Stage C route, fault-form addition)

The route takes Stage C's recall form `{vin, campaignId, findingId, actionId}` or Stage D's fault
form `{vin, faultCodes, findingId, actionId}` (sent by AVX's CMS executor for a `ground_vehicle`
Action with server-set `fault_codes`). A body with both `campaignId` and `faultCodes` is 400; a
body with neither is read as the recall form and refused for the missing `campaignId`.

**Authorization**: `fleet-operator` or `platform-admin`, scoped to the vehicle's fleet (fleet
looked up from the CMS vehicles registry; `vin` maps to `vehicleId` in the registry).
The approver's `sub` is stored from the token.

**Request body** (JSON) — fault form (Stage D). Stage C's recall form is unchanged; see [`../README.md` § Recall and warranty views and groundings](../README.md#recall-and-warranty-views-and-groundings-avx-spec-2026-10-05-fi-recall-warranty-stage-c).

```json
{
  "vin": "1HG123456AB001",
  "faultCodes": ["P0AA6"],
  "findingId": "FINDING-0001",
  "actionId": "ACTION-0001"
}
```

| Field | Type | Required | Description |
|---|---|---|---|
| `vin` | string | Yes | Vehicle VIN. Fleet looked up from the CMS registry. |
| `faultCodes` | array\<string\> | Yes (fault form) | 1–10 unique fault codes (`/^[A-Z0-9_]{2,32}$/`). <!-- verify: grep -n '^MAX_FAULT_CODES' services/fleet_intelligence/groundings.py --> Exactly one of `faultCodes` or `campaignId` must be present. |
| `findingId` | string | Yes | AVX Finding id. |
| `actionId` | string | Yes | AVX Action id; the table's sort key. CMS stores it and does not look the Action up. |

The route writes a grounding record to `cms-{stage}-storage-vehicle-groundings` with:
- `vehicleId`, `actionId`, `vin`, `fleetId`, `openFleetId`
- `reason`: `fault` (for the fault form)
- `faultCodes`: array of validated fault codes
- `findingId`: the Finding id from the request
- `groundedAt`: ISO 8601 timestamp
- `approverSub`: operator's `sub` from the token
- Idempotent on `(vehicleId, actionId)`: a second request with the same ids returns 200 if the row matches; 409 if the existing row has a different body.

**Response 201** — grounding record created (first write for this actionId).

```json
{
  "vehicleId": "MRDN0000000000001",
  "actionId": "ACTION-0001",
  "reason": "fault",
  "faultCodes": ["P0AA6"],
  "groundedAt": "2026-10-05T09:30:00+00:00",
  "approverSub": "cognito-sub-abc123"
}
```

**Response 200** — grounding record already existed for this `(vehicleId, actionId)` pair (idempotent replay).

**Response 400** — body is not a JSON object; `vin`, `findingId`, or `actionId` missing or blank;
both `faultCodes` and `campaignId` present; `faultCodes` is not 1–10 unique valid codes.  
**Response 403** — caller not authorized for the vehicle's fleet, or `vin` not found in the
vehicles registry.  
**Response 409** — the vehicle is already grounded for an overlapping fault code (an open grounding
with `reason: fault` and an overlapping code exists). Body: `{"reason":"already_grounded",...}`.

---

### 4.2 `POST /api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service` (Stage C route, fault extension)

Stage C's route refuses while a `do_not_drive` recall or a CONFIRMED safety recall is open.
Stage D adds a second refusal class: **fault groundings**.

For every code on the vehicle's open fault groundings, the
route reads the health cache's `vehicle_fault_status` and applies the **canonical repair rule**
(§ 4.0): a non-null `repair_ref` must exist dated on or after the code's **anchor**
(`max(last_seen_at)` across all occurrences). The health cache is the same hourly S3 object as
§ 1. A stale (>26 h), unreadable, or absent cache fails closed.

**Authorization**: `platform-admin`, or `fleet-operator` of the vehicle's fleet (from the CMS vehicles registry).

**Path parameters**

| Name | Description |
|---|---|
| `vehicleId` | CMS vehicle identifier. |

**Request body**: none is read; send `{}`.

**Response 200** — grounding cleared; the vehicle is no longer grounded.

```json
{
  "returnedAt": "2026-10-05T11:00:00+00:00"
}
```

**Response 409 — refusal shapes**

All refusals return 409 with a `reason` string and a human-readable `message`.

| `reason` | Condition | Response body |
|---|---|---|
| `not_grounded` | The vehicle has no open grounding (Stage C rule, unchanged). | `{"reason":"not_grounded","message":"No open grounding found for this vehicle.","campaign_ids":[]}` |
| `recall_status_unavailable` | Recall status can't be determined (Stage C rule, unchanged). | `{"reason":"recall_status_unavailable","message":"Recall status could not be determined; return to service refused.","campaign_ids":[]}` |
| `open_safety_recall` | A recall that blocks return to service is open (Stage C rule, unchanged). | `{"reason":"open_safety_recall","message":"Vehicle has open safety recall(s) that prevent return to service.","campaign_ids":["MRD-2026-004"]}` |
| `fault_not_repaired` | A code on an open fault grounding has no `repair_ref`/`repaired_on` on or after its latest sighting. | `{"reason":"fault_not_repaired","message":"No repair is recorded for P0A0F yet.","fault_codes":["P0A0F"],"campaign_ids":[]}` |
| `health_cache_unavailable` | The health view is stale (>26 h), unreadable or absent, its `dataAsOf` is more than a day old, or a fault grounding row is malformed; fails closed. | `{"reason":"health_cache_unavailable","message":"Vehicle health data is currently unavailable. Try again shortly.","fault_codes":["P0A0F"],"campaign_ids":[]}` |

The checks run in that order (`groundings.return_to_service`). `fault_not_repaired` lists every
unrepaired code in `fault_codes` and in the message. Only the two fault reasons carry
`fault_codes`; Stage C's reasons carry `campaign_ids` only.

A self-clear or a remote clear of a fault code does **not** produce a qualifying repair
(§ 4.0) and does not satisfy the `repair_ref` requirement. Only a qualifying repair (a DMS repair
order with a mapped labor op) dated on or after the code's anchor lifts the fault grounding.

**Response 400** — `vehicleId` path parameter invalid (empty or non-printable).  
**Response 403** — caller not authorized, or `vehicleId` not found in the vehicles registry.

### 4.3 `POST /api/v1/fleet-intelligence/groundings/{vehicleId}/return-to-service-override`

An operator returns a vehicle to service **without a repair record**, with a written reason. For a
fault that has disappeared from the health data (for example after a fault-data regeneration), §
4.2 can never pass: a code with no row in the view counts as unrepaired. Source: AVX spec
`2026-11-02-fi-ground-book-return` D8.

**Authorization**: as § 4.2 (`platform-admin`, or `fleet-operator` of the vehicle's registry
fleet). The returner recorded is the `sub` of the API Gateway-verified token, never a body field.

**Request body**: exactly `{"reason": "<text>"}`. Any other key is 400. `reason` is trimmed and must
be 10-500 characters with no control characters except a newline. Body and path are checked before
any registry read.

**Response 200**

```json
{"returnedAt": "2026-11-04T23:40:00+00:00", "returnedActionIds": ["AVX-ACT-…"], "stillGrounded": false, "faultCodes": ["P0A0D"]}
```

Only the vehicle's open **FI fault groundings** are closed: `reason` `fault`, valid `faultCodes`,
`findingId`, `actionId` and `approverSub` present, and the row's `fleetId` equal to the registry
fleet. A recall (campaign) grounding is never touched; the update's condition also requires
`reason = "fault"`. `stillGrounded` is true when another open grounding remains. Each closed row gets
`returnedAt`, `returnedBySub` (the token's `sub`), `returnedByKind: "operator_override"`,
`overrideReason` and `returnEvidence` (`kind`, `healthComputedAt`, `dataAsOf`, `faultSourceNewest`,
`faultCodes`, `codeRows`: each grounded code's view row or null).

**D9b follow-on — cancel unused bookings.** After the rows are closed, the Lambda calls DMS D9a
`POST .../cancel-fault-bookings` with the operator's own ID token. The result is written as
`overrideBookings: {status, cancelled, kept, checkedAt, cancelledBySub}` on each closed row.
`status` is `skipped` in the 200 only when this request closed no row (a concurrent request did; no DMS call, nothing stored), otherwise `done` (all entries notified), `partial` (retry needed), or `failed` (DMS unreachable,
refused, or bad answer); `failed` entries also carry `error`. **The car is always returned; a DMS failure never un-returns it.** If the initial
call returns `partial` or `failed`, the retry route (§ 4.5) re-runs it without re-closing the rows.

The Lambda logs one line per override:
`fi_rts_override: returned vehicleId=… fleetId=… actionIds=… codes=… returnerSub=… reasonChars=N bookingsStatus=… bookingsCancelled=N bookingsKept=N`.

**Response 200** extended by D9b:

```json
{
  "returnedAt": "2026-11-04T23:40:00+00:00",
  "returnedActionIds": ["AVX-ACT-…"],
  "stillGrounded": false,
  "faultCodes": ["P0A0D"],
  "bookings": {"status": "done", "cancelled": [{"ro_id": …}], "kept": []}
}
```

**Response 409** — checked in this order; nothing is written.

| `reason` | Condition |
|---|---|
| `not_grounded` | No open grounding. |
| `no_fault_grounding` | No open row is an FI fault grounding (the override never ends a recall grounding). |
| `recall_status_unavailable` | Recall status can't be determined (as § 4.2). |
| `open_safety_recall` | A recall that blocks return to service is open (as § 4.2); `campaign_ids` names it. |
| `health_cache_unavailable` | The VIN's health-view shard isn't fresh (>26 h, unreadable, malformed), has no rows, its newest `dataAsOf` is more than a day from today, or any of this VIN's rows has a `dataAsOf` that is missing, doesn't parse as `YYYY-MM-DD`, or is more than a day from today. |
| `fault_feed_not_live` | The faults view's `faultSourceNewest` (max `lastSeen` over all fault rows, stamped by the :47 health refresh) is missing, unparseable, or more than 2 days before the view's newest `dataAsOf`. The override fails closed when the fault feed may be stalled — the absence of a stop-driving row is only meaningful on a live feed. The 409 message names the `faultSourceNewest` date, or states that the date is unavailable. |
| `current_stop_driving_fault` | The view has a row for this VIN (any code) whose `severityBand` is `p0` or unknown and whose `status` isn't `cleared`. `fault_codes` names the codes. No reason overrides a live P0. |

**Response 400** — bad path id, a body other than `{"reason": …}`, or a reason out of bounds.  
**Response 403** — no `sub`, caller not authorized, or `vehicleId` not in the registry.

### 4.4 Grounding history on `GET /api/v1/fleet-intelligence/vehicles/{vin}/recalls`

The response's `grounding` object carries `history` beside `grounded` and `open`: the vehicle's
returned groundings, newest return first, at most 20, each `{action_id, reason (fault | recall),
fault_codes, campaign_id, grounded_at, returned_at, returned_by_kind, override_reason, bookings}`.
`returned_by_kind` is `operator`, `operator_override`, `simulated_fleet_operator`, or null for rows
returned before kinds were recorded; `override_reason` appears only on override rows. `bookings`
appears on override rows that have had `overrideBookings` written: `{status, cancelled: int (count),
kept: [{status, kept_because}]}` — no subs or RO ids. No sub or personal name is returned anywhere
in history. The vehicle page shows it as "Grounding history" on the Service & recalls tab.

### 4.5 `POST /api/v1/fleet-intelligence/groundings/{vehicleId}/override-bookings`

Retry route for D9b: re-runs booking cancellation for returned override groundings whose
`overrideBookings` is absent, `partial`, or `failed`. Source: AVX spec
`2026-11-02-fi-ground-book-return` D9b.

**Authorization**: as § 4.3.

**Request body**: exactly `{}`. Any key is 400.

**Response 200**

```json
{"bookings": {"status": "done", "cancelled": [], "kept": []}, "actionIds": ["AVX-ACT-…"]}
```

**Response 409**

| `reason` | Condition |
|---|---|
| `grounded` | Any open grounding row — use § 4.3 instead. |
| `nothing_to_cancel` | No returned override rows with `overrideBookings` absent, `partial`, or `failed`. |
| `fault_feed_not_live` | As § 4.3: fault feed stalled. |
| `health_cache_unavailable` | As § 4.3: health data unavailable. |
| `current_stop_driving_fault` | As § 4.3: live P0 keeps the booking. |

**Response 400** — bad path id or body not `{}`.  
**Response 403** — caller not authorized or vehicle not in registry.

---

## 5. Cache refresh schedule

The FI Lambda's `refresh-health-cache` task runs hourly at minute 47, from an EventBridge rule
(`FleetHealthCacheRefreshRule`) <!-- verify: grep -n 'minute="47"' deployment/stacks/ui_stack.py -->.
Minute 47 keeps its Athena reads off :00-:14 and :28-:34, where the other FI refreshes run.
Each run publishes three view groups, each under its own S3 root and manifest:

| Cache object | S3 path | View source | Staleness threshold |
|---|---|---|---|
| Faults | `_cache/fi-health-faults-v1/` | ADP `vehicle_fault_status` + `fault_fleet_summary` | 26 h <!-- verify: grep -n 'HEALTH_MAX_AGE_SECONDS = ' services/fleet_intelligence/health_source.py --> |
| PM compliance | `_cache/fi-health-pm-v1/` | ADP `pm_vehicle_status` | 26 h |
| Health findings | `_cache/fi-health-findings-v1/` | AVX findings table `by_fleet` index | 26 h |

<!-- verify: grep -n 'HEALTH_GROUPS = ' services/fleet_intelligence/lifecycle_cache.py -->

A group's failure (a failed Athena query, a DynamoDB read error, an S3 write error) does not stop
the other two from publishing. Views older than 26 hours are treated
as unavailable (never an empty list); routes respond with `unavailableReason` instead.

Source: ADP Athena queries against `adp_{stage}_fleet_health` in the FI Lambda's own `cms-{stage}-analytics`
workgroup (`ATHENA_WORKGROUP`). Health findings rollup is a DynamoDB read of the AVX `vsa-{stage}-avx-findings` table's
`by_fleet` index, not an Athena query. Estimated cost for the Athena portion: ~$9–11/month
(spec D4, Stage B's estimate methodology).

---

## 6. Error shapes

All error responses use:

```json
{ "error": "<message>" }
```

The FI Lambda never echoes a stack trace or exception message in an error response.

---

## 7. Routes not in this document

- `/cpm`, `/cpm/outliers` — cost-per-mile; unchanged from Stage B.
- `/lifecycle`, `/lifecycle/{vehicleId}` — lifecycle analysis; unchanged from Stage B.
- `/pm/schedules` (retired: `GET` returns the same rows as `/pm/compliance`; the two `POST`s answer 410) — replaced by `/pm/plans`; the `cms-{stage}-storage-pm-schedules` table was deleted on staging on 2026-10-26.
- Groundings recall form — Stage C, unchanged; documented in
  `docs/fi-recall-warranty-contract.md` § 3.
- Action queue approve/decline — Stage A; all FI Finding kinds share those routes.
- Population routes — `modules/connected_services_ui/docs/population-api.md`.
