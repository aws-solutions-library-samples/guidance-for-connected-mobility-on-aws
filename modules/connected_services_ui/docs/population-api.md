# Population API — CMS FI Lambda, Stage D (Maker Surface)

**Spec**: `.kiro/specs/2026-10-05-fi-fleet-health-stage-d/` decisions D1, D5, D10, D12, D13, D16  
**Lambda**: `services/fleet_intelligence/index.py`  
**Auth module**: `services/fleet_intelligence/_auth.py`

This document covers the vehicle-maker (population) routes added by Stage D, all under
`/api/v1/fleet-intelligence/population/`. These routes serve the Connected Services (CS) portal.
Fleet routes for CMS fleet operators are in `services/fleet_intelligence/docs/fleet-health-api.md`.

---

## Authentication and maker scope

All routes in this document require a Cognito JWT from the CMS user pool. The CS portal signs in
on the CMS pool and admits `connected-services` and `product-engineer` groups.

| Group | Population routes |
|---|---|
| `product-engineer` | Read all routes; start investigations; make decisions (approve / decline) |
| `connected-services` | Read all routes |
| `platform-admin` | Read all routes; cannot start investigations or approve |
| Fleet groups (`fleet-operator`, `fleet-viewer`, etc.) | **403 on every population route** |

`_auth.claims_from_event` extracts `cognito:groups`; population routes check membership in
`{"connected-services", "product-engineer", "platform-admin"}` before dispatching. A fleet group
in a maker route is 403, not a widened read.

Write routes (start investigation, approve / decline) additionally require `product-engineer`.
`platform-admin` without `product-engineer` may read but not write.

AVX re-checks group membership when the CMS FI Lambda forwards tokens to it; the CMS check
is not the only gate.

Error shape for authorization failures:

```json
{ "error": "Not authorized for the requested population scope" }
```

---

## Maker field allowlist (spec D1)

Every maker response is built field by field from an explicit allowlist. A fleet row with fields
removed is **never** the source. Every route lists its own allowlist below.

**Allowed in all maker routes**: VIN, model, model year, assembly plant, build month, tracked
component names and ids, supplier id and name, supplier lot id, software versions, fault codes and
dates, finding kind, severity and evidence values, fleet type used as a usage cohort (`rental`,
`delivery`, `field_service`, `city`).

**Never in any maker route**: `fleet_id`, fleet name, driver id or name, owner id or name, customer
id, latitude, longitude, trip id, cost amounts (other than corpus-derived option costs), dealer id,
rooftop id. These keys must not appear in any response object or nested string value. The live probe
in Group 5 (spec D20) scans for each forbidden key by name and by value embedded in strings.

---

## Reader seams and S3 cache keys

Most population routes read from pre-computed S3 cache objects written hourly by the FI
Lambda's scheduled refresh task. Tests that seed only the DynamoDB table stub
(`_table()`) miss these routes entirely — the route never touches DynamoDB, reads an empty
S3 object, and returns the documented unavailable body, which passes both forbidden-key and
forbidden-value scans trivially (C9).

**Test seam contract**: seed each route through the source named below; patch
`adp_rollup.utcnow` to return the same instant used for the artifact's `computedAt` so the
26-hour freshness check (`adp_rollup._load_artifact`, `adp_rollup.py:816`) accepts the
seeded object.

| Route | Cache key (relative to `ATHENA_OUTPUT_LOC`) | Reader seam |
|---|---|---|
| `GET /population/patterns` | `_cache/fault-patterns-v1.json` | `adp_rollup.load_artifact` via `lifecycle_cache._client` (S3) |
| `GET /population/patterns/{patternId}` | `_cache/fault-patterns-v1.json` | same — route filters by `patternId` client-side |
| `GET /population/signals` | `_cache/quality-signals-v1.json` | same |
| `GET /population/health-rollup` | `_cache/health-rollup-v1.json` | same |
| `GET /population/threads` | `_cache/digital-thread-list-v1.json` | same — Iceberg list cache via `adp_rollup.load_artifact` |
| `GET /population/threads/{threadId}` | n/a (no cache) | `maker._thread_table()` (DynamoDB `adp-{stage}-digital-thread` in `ADP_REGION`, default us-east-1): `query(thread_id = :id, ScanIndexForward=False, Limit=1)` for the latest version, `get_item(Key={"thread_id": id, "version": n})` for `?version=n`, then `query(thread_id = :id, ScanIndexForward=True)` with a `ProjectionExpression` of the 9 attributes the steps read (every page, up to 5; a longer history is answered 503) for the `decision` and `history` fields. The FI role's read grant is ADP's `CmsFiThreadReadPolicy` (group8-notes G8-D9) |
| `GET /population/investigations/{investigationId}` | n/a (no cache) | `maker.read_investigation`: GetItem on AVX `vsa-{stage}-avx-investigations` (id must be AVX's UUID shape), then, when completed, `find_population_finding()` reads the `quality.investigation` Finding through `vsa-{stage}-avx-findings` index `by_finding_key` (FI role; group8-notes G8-D2) |
| `GET /population/campaigns/software` | `_cache/software-campaigns-v1.json` | `maker.load_cache` via `lifecycle_cache._client` (S3). The refresh builds it from Athena `adp_{stage}_ota_campaigns.ota_campaigns` (generated) and a DynamoDB Scan of `adp-{stage}-ota-campaigns-issued` (issued; ADP keeps that table only in DynamoDB) |

S3 object shape: `{"computedAt": "<ISO8601 UTC>", "data": [<rows>]}`.

Unavailable responses (cache absent, stale, or AVX unreachable):
`{ "data": null, "unavailableReason": "...", "lastComputedAt": "..." }`.

---

## 1. Fault pattern routes (spec D5)

Patterns are computed daily at 01:00 UTC by the ADP patterns job and stored in
`adp_{stage}_engineering.fault_patterns`. The CMS FI Lambda reads them through the
`cvx-{stage}-analytics` Athena workgroup and caches the results hourly.

### 1.1 `GET /api/v1/fleet-intelligence/population/patterns`

Paged list of fault patterns above the detection threshold.

**Authorization**: maker read (§ Authentication).

**Query parameters**

| Name | Type | Required | Description |
|---|---|---|---|
| `codeFamily` | string | No | OBD code family prefix (e.g. `P0AA`). |
| `model` | string | No | Filter by vehicle model (from `fault_patterns.cohort_value` when `cohort_dimension = 'model'`). |
| `modelYear` | string | No | Four-digit model year. |
| `plant` | string | No | Assembly plant code (e.g. `CGA`, `RNO`). |
| `supplierId` | string | No | FK to `engineering_suppliers.supplier_id`. |
| `trend` | string | No | `rising`, `stable`, or `falling`. |
| `pageToken` | string | No | Opaque continuation token. |
| `limit` | integer | No | Items per page; default 50, max 200. |

**Response 200**

```json
{
  "data": [
    {
      "patternId": "pat-abc123",
      "codeFamily": "P0AA",
      "topCause": {
        "cohortDimension": "supplier_lot",
        "cohortValue": "L-2024-07-CGA",
        "candidateRank": 1,
        "rateRatio": 6.1,
        "pValue": 0.00042
      },
      "vehiclesAffected": 87,
      "vehiclesInService": 1420,
      "rate": 0.0613,
      "firstDetectedMonth": "2026-08-01",
      "trend": "rising",
      "method": "poisson_bonferroni",
      "computedAt": "2026-10-05T01:00:00+00:00",
      "parametersVersion": "1.0.0",
      "candidateCount": 2
    }
  ],
  "facets": {"models": ["Azimuth"], "modelYears": [2024], "plants": ["CGA"], "supplierIds": ["SUP-B"]},
  "nextPageToken": "<opaque>",
  "computedAt": "2026-10-05T05:00:00+00:00"
}
```

`facets` is the union over every cached pattern, before filters (models, model years and plants of
the affected-VIN samples; supplier ids of `supplier_lot` causes), for the filter controls. Contract
JSON key: `patterns_ok`.

**Field allowlist for each pattern item**

| Field | Included | Notes |
|---|---|---|
| `patternId` | ✓ | |
| `codeFamily` | ✓ | |
| `topCause.cohortDimension` | ✓ | |
| `topCause.cohortValue` | ✓ | Supplier lot or plant or build month — no fleet id |
| `topCause.candidateRank` | ✓ | |
| `topCause.rateRatio` | ✓ | Computed statistic |
| `topCause.pValue` | ✓ | |
| `vehiclesAffected` | ✓ | Count only |
| `vehiclesInService` | ✓ | Exposure denominator |
| `rate` | ✓ | |
| `firstDetectedMonth` | ✓ | |
| `trend` | ✓ | |
| `method` | ✓ | Literal `"poisson_bonferroni"` |
| `computedAt` | ✓ | |
| `parametersVersion` | ✓ | |
| `candidateCount` | ✓ | Number of ranked causes in the group |
| Fleet id, fleet name | ✗ | Never |
| Driver / owner / customer id | ✗ | Never |
| Latitude / longitude | ✗ | Never |
| Trip id | ✗ | Never |
| Cost fields | ✗ | Never |
| Dealer / rooftop id | ✗ | Never |

**Response 403** — authorization failed.

---

### 1.2 `GET /api/v1/fleet-intelligence/population/patterns/{patternId}`

Pattern detail including all candidate causes and the affected-VIN list. The affected-VIN list
is capped at 50 items (from `fault_patterns.affected_vins_sample`).

**Authorization**: maker read.

**Path parameters**

| Name | Description |
|---|---|
| `patternId` | `fault_patterns.pattern_id`. |

**Response 200**

```json
{
  "patternId": "pat-abc123",
  "codeFamily": "P0AA",
  "candidates": [
    {
      "cohortDimension": "supplier_lot",
      "cohortValue": "L-2024-07-CGA",
      "candidateRank": 1,
      "patternGroupId": "pat-abc123",
      "vehiclesAffected": 87,
      "vehiclesInService": 1420,
      "rate": 0.0613,
      "rateRest": 0.0101,
      "rateRatio": 6.1,
      "pValue": 0.00042,
      "trend": "rising"
    },
    {
      "cohortDimension": "assembly_plant",
      "cohortValue": "CGA",
      "candidateRank": 2,
      "patternGroupId": "pat-abc123",
      "vehiclesAffected": 180,
      "vehiclesInService": 3200,
      "rate": 0.0563,
      "rateRest": 0.0165,
      "rateRatio": 3.4,
      "pValue": 0.0031,
      "trend": "rising"
    }
  ],
  "affectedVinsSample": [
    {
      "vin": "MRDNAZ2024000001",
      "model": "Azimuth",
      "modelYear": 2024,
      "assemblyPlant": "CGA",
      "buildMonth": "2024-07",
      "componentLot": "L-2024-07-CGA"
    }
  ],
  "firstDetectedMonth": "2026-08-01",
  "method": "poisson_bonferroni",
  "computedAt": "2026-10-05T01:00:00+00:00",
  "parametersVersion": "1.0.0",
  "investigation": {"investigationId": "3f1c2b9a-…", "status": "queued", "requestedAt": "2026-10-05T09:00:00+00:00"},
  "investigationLookup": "ok"
}
```

`investigation` is the pattern's live investigation from AVX's `lock#<patternId>` row (queued or
running within AVX's staleness limits, or completed within 7 days), else `null`.
`investigationLookup` is `"unavailable"` when that read failed (the page still offers Investigate).
Contract JSON keys: `pattern_detail_ok`, `pattern_detail_with_investigation`,
`pattern_detail_unavailable`.

**Field allowlist for `affectedVinsSample` items**

| Field | Included | Notes |
|---|---|---|
| `vin` | ✓ | |
| `model` | ✓ | |
| `modelYear` | ✓ | |
| `assemblyPlant` | ✓ | |
| `buildMonth` | ✓ | |
| `componentLot` | ✓ | Supplier lot from `vehicle_build_components` |
| `fleetId` | ✗ | Never |
| `fleetName` | ✗ | Never |
| `driverId` | ✗ | Never |
| `ownerId` | ✗ | Never |
| `customerId` | ✗ | Never |
| Latitude / longitude | ✗ | Never |
| Trip id | ✗ | Never |
| Dealer / rooftop | ✗ | Never |

See `investigation` / `investigationLookup` above. An unavailable patterns cache answers 200
`{"data": null, "unavailableReason": …, "lastComputedAt": …}` as the list does.

**Response 404** — pattern not found.  
**Response 403** — authorization failed.

---

### 1.3 `GET /api/v1/fleet-intelligence/population/signals`

Quality signals — early-warning patterns that have not yet crossed the full detection threshold
(`fault_patterns`), as defined by `adp_{stage}_engineering.quality_signals`.

**Authorization**: maker read.

**Query parameters**

| Name | Type | Required | Description |
|---|---|---|---|
| `codeFamily` | string | No | Filter by code family. |
| `cohortDimension` | string | No | `model`, `model_year`, `assembly_plant`, `build_month`, `supplier_lot`, `software_version`, or `fleet_type`. |

**Response 200**

```json
{
  "data": [
    {
      "codeFamily": "C0561",
      "cohortDimension": "build_month",
      "cohortValue": "2026-02",
      "rate30d": 0.043,
      "rate90d": 0.018,
      "riseRatio": 2.39,
      "events30d": 14,
      "vehiclesAffected30d": 11,
      "firstSignalDate": "2026-09-20",
      "parametersVersion": "1.0.0"
    }
  ],
  "computedAt": "2026-10-05T05:00:00+00:00"
}
```

**Field allowlist**

Same allowlist as § 1.1: cohort values may be plant codes, build months, supplier lots, model names,
model years, software versions, or fleet types — never a fleet id, driver, owner, customer,
position, trip, cost, dealer, or rooftop.

**Response 403** — authorization failed.

---

### 1.4 `GET /api/v1/fleet-intelligence/population/health-rollup`

Population rollup of Agent 2 findings (`agent-2-vehicle-health`) for managed VINs, by kind,
severity and cohort value. Computed in the FI Lambda's hourly cache refresh from the AVX findings
table joined to the identity cache. **Counts only: no owner, no fleet.**

**Authorization**: maker read.

**Query parameters**

| Name | Type | Required | Description |
|---|---|---|---|
| `cohortDimension` | string | No | Axis for grouping counts. Default: `model`. |

**Response 200**

```json
{
  "cohortDimension": "model",
  "data": [
    {
      "cohortValue": "Azimuth",
      "kindCounts": {
        "brakes": { "attention": 12, "soon": 45, "routine": 180 },
        "tires":  { "soon": 23, "routine": 41 },
        "battery": { "p0": 2, "attention": 8, "soon": 19 },
        "diagnostics": { "soon": 3 }
      }
    }
  ],
  "totalManagedVins": 4149,
  "computedAt": "2026-10-05T05:00:00+00:00"
}
```

**Field allowlist**

| Field | Included | Notes |
|---|---|---|
| `cohortValue` | ✓ | Model name, model year, plant, fleet type, etc. |
| `kindCounts` | ✓ | Count by kind and severity — no VINs, no fleet ids |
| `totalManagedVins` | ✓ | Aggregate count |
| Fleet id / name | ✗ | Never |
| VIN | ✗ | Not in this route |
| Driver / owner / customer id | ✗ | Never |
| Latitude / longitude | ✗ | Never |
| Trip id / cost / dealer / rooftop | ✗ | Never |

Unavailable response (cache absent or stale): `{ "data": null, "unavailableReason": "...",
"lastComputedAt": "...", "cohortDimension": "<requested>" }`.

---

## 2. Investigation routes (spec D10)

Investigations are owned by AVX (`lambdas/api-avx-investigations`). CMS's FI Lambda forwards
requests and responses; the token is forwarded so AVX can verify the `product-engineer` group
independently.

### 2.1 `POST /api/v1/fleet-intelligence/population/patterns/{patternId}/investigations`

Start an investigation on a pattern. Only `product-engineer` may call this.

**Authorization**: `product-engineer` required. `connected-services` and `platform-admin` get 403.

**Path parameters**

| Name | Description |
|---|---|
| `patternId` | `fault_patterns.pattern_id`. |

**Request body**: empty `{}` or absent. `requested_by` is taken from the verified token's `sub`;
a body field is ignored.

**Response 202 — queued**

```json
{
  "investigationId": "inv-uuid-5678",
  "patternId": "pat-abc123",
  "status": "queued",
  "requestedAt": "2026-10-05T09:00:00+00:00"
}
```

A repeat call for a pattern that already has a live investigation (status `queued`, `running`, or
`completed`) returns the existing record without creating a new one (one live investigation per
pattern, spec D10).

**Response 403** — caller is not `product-engineer`.  
**Response 404** — pattern not found.  
**Response 429** — daily investigation cap reached (20 per day).

---

### 2.2 `GET /api/v1/fleet-intelligence/population/investigations/{investigationId}`

Get investigation status and, when complete, the AVX Finding reference.

**Authorization**: maker read.

**Path parameters**

| Name | Description |
|---|---|
| `investigationId` | Investigation id from § 2.1. |

**Response 200**

```json
{
  "investigationId": "3f1c2b9a-7d4e-4c1a-9b2f-5e6d7c8a9b0c",
  "patternId": "pat-test-001",
  "status": "completed",
  "requestedAt": "2026-10-05T00:30:00+00:00",
  "startedAt": null,
  "completedAt": null,
  "findingId": "FIND-test-0001",
  "failureReason": null,
  "result": {
    "findingId": "FIND-test-0001",
    "headline": "Investigation of P0AA: traces to lot L",
    "severity": "soon",
    "rootCause": { "candidateId": "cand-1", "failureModeId": "fm-1" },
    "options": [{ "remedyOptionId": "opt-1", "remedyType": "hardware_recall" }]
  },
  "resultLookup": "ok"
}
```

| Field | Included | Notes |
|---|---|---|
| `investigationId` | ✓ | |
| `patternId` | ✓ | |
| `status` | ✓ | `queued`, `running`, `completed`, or `failed` |
| `requestedAt` | ✓ | ISO8601 timestamp |
| `startedAt` | ✓ | Non-null when investigation began execution |
| `completedAt` | ✓ | AVX does not record this today; always null (maker.py:828). |
| `findingId` | ✓ | Non-null when `status = 'completed'` |
| `failureReason` | ✓ | Fixed sentence only when `status = 'failed'`: `"The investigation could not finish. Start it again."` |
| `result` | ✓ | AVX Finding detail (headline, severity, rootCause, options) when `status = 'completed'` |
| `resultLookup` | ✓ | null (status not `"completed"`); `"ok"` (finding found); `"not_found"` (finding absent or id mismatch); `"unavailable"` (exception reading finding) — maker.py:829–844. |
| `requestedBy` | ✗ | Never returned (spec D10) |
| Fleet id / driver / owner / customer | ✗ | Never |

**Response 404** — investigation not found.  
**Response 403** — authorization failed.

---

## 3. Digital thread routes (spec D12)

The digital thread table is `adp-{stage}-digital-thread` (DynamoDB, us-east-1). The CMS FI role
holds a cross-region read-only DynamoDB grant so that thread records are available immediately
after the ADP writer creates them. The Iceberg lake copy (`adp_{stage}_engineering.digital_thread`)
backs the list cache.

### 3.1 `GET /api/v1/fleet-intelligence/population/threads`

Paged list of thread records, newest first. Read from the Iceberg list cache.

**Authorization**: maker read.

**Query parameters**

| Name | Type | Required | Description |
|---|---|---|---|
| `status` | string | No | Filter: `decided`, `issued`, `closed`. |
| `codeFamily` | string | No | Filter by code family. |
| `pageToken` | string | No | Opaque continuation token. |
| `limit` | integer | No | Items per page; default 25, max 100. |

**Response 200**

```json
{
  "data": [
    {
      "threadId": "thr-uuid-9012",
      "version": 2,
      "status": "issued",
      "codeFamily": "P0AA",
      "causeDimension": "supplier_lot",
      "causeValue": "L-2024-07-CGA",
      "detectionMethod": "poisson_bonferroni",
      "rateRatio": 6.1,
      "pValue": 0.00042,
      "optionId": "opt-hw-recall-01",
      "optionRemedyType": "hardware_recall",
      "decisionOutcome": "approved",
      "decidedAt": "2026-10-05T10:00:00+00:00",
      "affectedVinsCount": 87,
      "campaignType": "hardware_recall",
      "campaignStatus": "issued",
      "recallCampaignId": "MRD-RC-2026-001"
    }
  ],
  "nextPageToken": "<opaque>",
  "computedAt": "2026-10-05T05:00:00+00:00"
}
```

**Field allowlist for thread list items**

| Field | Included | Notes |
|---|---|---|
| `threadId` | ✓ | |
| `version` | ✓ | |
| `status` | ✓ | |
| `codeFamily` | ✓ | |
| `causeDimension` | ✓ | |
| `causeValue` | ✓ | Plant, build month, or supplier lot — no fleet id |
| `detectionMethod` | ✓ | Literal `"poisson_bonferroni"` |
| `rateRatio` | ✓ | |
| `pValue` | ✓ | |
| `optionId` | ✓ | |
| `optionRemedyType` | ✓ | |
| `decisionOutcome` | ✓ | `approved` or `overridden` |
| `decidedAt` | ✓ | |
| `affectedVinsCount` | ✓ | Count only |
| `affectedVinsSha256` | ✓ | Integrity hash |
| `affectedVinsS3Key` | ✓ | S3 key for the full list (accessible to `product-engineer`) |
| `campaignType` | ✓ | `software_update`, `hardware_recall`, or null |
| `campaignStatus` | ✓ | As ADP's thread writer writes it: `draft` (decided, draft made), `issued` (an issued recall) or `approved` (an issued software campaign; the OTA row is marked `approved` too); null when no campaign or any other value |
| `softwareCampaignId` | ✓ | Non-null for software campaigns |
| `recallCampaignId` | ✓ | Non-null for hardware recall campaigns |
| `decidedByKind` | ✓ | Always `engineer` |
| `decidedBySub` | ✗ | Never — internal identity |
| Fleet id / fleet name | ✗ | Never |
| Driver / owner / customer id | ✗ | Never |
| Latitude / longitude | ✗ | Never |
| Trip id | ✗ | Never |
| Dealer / rooftop id | ✗ | Never |
| `notes` | ✓ | Decision notes (up to 1,000 chars; no PII) |

---

### 3.2 `GET /api/v1/fleet-intelligence/population/threads/{threadId}`

Single thread record. Read directly from the `adp-{stage}-digital-thread` DynamoDB table
(cross-region, so the record is available immediately after writing; no cache lag). A read error
returns `"Couldn't load the record"` — never an empty thread.

**Authorization**: maker read.

**Path parameters**

| Name | Description |
|---|---|
| `threadId` | Thread id from the list route or from a `quality.investigation` Finding. |

**Query parameters**

| Name | Type | Required | Description |
|---|---|---|---|
| `version` | integer | No | Specific version to retrieve. Default: latest (highest `version`). |

**Response 200** — full record with all fields from § 3.1, plus investigation evidence.

```json
{
  "threadId": "thr-uuid-9012",
  "version": 2,
  "status": "issued",
  "codeFamily": "P0AA",
  "causeDimension": "supplier_lot",
  "causeValue": "L-2024-07-CGA",
  "detectionMethod": "poisson_bonferroni",
  "rateRatio": 6.1,
  "pValue": 0.00042,
  "investigationFindingId": "fi-quality-0001",
  "rootCauseCandidateId": "cand-lot-cga-01",
  "failureModeId": "fm-hv-coolant-depletion",
  "evidenceRefs": ["quality.pattern", "quality.root_cause"],
  "diagnosisSource": "model",
  "agentVersion": "agent-fi-quality@1.0.0",
  "optionId": "opt-hw-recall-01",
  "optionRemedyType": "hardware_recall",
  "partsCostedPerVehicleUsd": 480.00,
  "laborHoursPerVehicle": 2.5,
  "leadTimeWeeks": 8,
  "overTheAir": false,
  "decidedByKind": "engineer",
  "decidedAt": "2026-10-06T09:30:00+00:00",
  "decisionOutcome": "approved",
  "notes": "Batch matches coolant pump supplier lot L-2024-07-CGA. Recommend hardware recall.",
  "affectedVinsCount": 87,
  "affectedVinsSha256": "a3f9...",
  "affectedVinsS3Key": "digital-thread/staging/thr-uuid-9012/v2/affected-vins.json",
  "softwareCampaignId": null,
  "recallCampaignId": "MRD-RC-2026-001",
  "campaignType": "hardware_recall",
  "campaignStatus": "issued",
  "decision": { "version": 1, "decidedAt": "2026-10-05T10:00:00+00:00", "decidedByKind": "engineer" },
  "history": [
    { "version": 1, "status": "decided", "campaignType": "hardware_recall", "campaignStatus": "draft",
      "decidedAt": "2026-10-05T10:00:00+00:00", "decidedByKind": "engineer" },
    { "version": 2, "status": "issued", "campaignType": "hardware_recall", "campaignStatus": "issued",
      "decidedAt": "2026-10-06T09:30:00+00:00", "decidedByKind": "engineer" }
  ]
}
```

In this issued version the top-level `decidedAt` / `decidedByKind` are the issue's (ADP writes the issue time
there); `decision` carries the decision's own.

**Field allowlist for the full thread record**

All fields from the list (§ 3.1), plus:

| Field | Included | Notes |
|---|---|---|
| `investigationFindingId` | ✓ | FK to AVX Finding |
| `rootCauseCandidateId` | ✓ | |
| `failureModeId` | ✓ | |
| `evidenceRefs` | ✓ | Array of evidence key strings |
| `diagnosisSource` | ✓ | `model` or `rules` |
| `agentVersion` | ✓ | |
| `partsCostedPerVehicleUsd` | ✓ | From corpus — not model output |
| `laborHoursPerVehicle` | ✓ | Same |
| `leadTimeWeeks` | ✓ | Same |
| `overTheAir` | ✓ | Same |
| `decidedByKind` | ✓ | Always `engineer` |
| `decision` | ✓ | `{version, decidedAt, decidedByKind}` of the version that recorded the decision: the version itself when `status` is `decided`; for an `issued` version, the earlier `decided` version naming the same `softwareCampaignId` / `recallCampaignId` (ADP `_deciding_version`). An issued version's own `decidedAt` / `decidedByKind` are the issue (approval) time and the issuer's role. Null when none is found |
| `history` | ✓ | One step per version up to the one returned, oldest first, at most 20 (the latest): `{version, status, campaignType, campaignStatus, decidedAt, decidedByKind}`, each value through the list allowlist above. o1's approved campaign: `[{1, decided, software_update, draft, …}, {2, issued, software_update, approved, …}]` |
| `decidedBySub` | ✗ | Never (not in `decision` or `history` either) |
| Fleet id / name | ✗ | Never |
| Driver / owner / customer id | ✗ | Never |
| Latitude / longitude | ✗ | Never |

**Response 404** — thread not found or specific version not found.  
**Response 503** — a DynamoDB read failed (cross-region; the version or its history), or the history spans more
than 5 query pages. Returns:
`{ "error": "Couldn't load the record" }`.

---

## 4. Campaigns routes (spec D13, D18)

CS's Campaigns screen lists software campaigns from ADP: generated history (Athena
`ota_campaigns.ota_campaigns`, status `generated`) plus issued ones (DynamoDB
`adp-{stage}-ota-campaigns-issued`, status `draft` or `approved`). Recall campaigns are not listed here; they appear as
links in digital thread records (§ 3) and are served through Stage C's recall catalog for fleet
booking.

### 4.1 `GET /api/v1/fleet-intelligence/population/campaigns/software`

Paged list of software campaigns (generated + issued), newest first.

**Authorization**: maker read.

**Query parameters**

| Name | Type | Required | Description |
|---|---|---|---|
| `status` | string | No | Filter: `generated` (ADP-generated history), `draft`, or `approved` (issued). |
| `model` | string | No | Filter by targeted model. |
| `modelYear` | string | No | Filter by targeted model year. |
| `pageToken` | string | No | Pagination token. |
| `limit` | integer | No | Items per page; default 50, max 200. |

**Response 200**

```json
{
  "data": [
    {
      "campaignId": "MRD-SW-2026-001",
      "status": "approved",
      "releaseVersion": "4.2.1",
      "targetModels": ["Azimuth"],
      "targetModelYearMin": 2023,
      "targetModelYearMax": 2025,
      "targetPlants": null,
      "targetComponentLots": ["L-2024-07-CGA"],
      "targetBuildFrom": null,
      "targetBuildTo": null,
      "targetSoftwareVersions": null,
      "overTheAir": true,
      "leadTimeWeeks": 2,
      "affectedVinsCount": 87,
      "threadId": "thr-uuid-9012",
      "issuedAt": "2026-10-05T11:00:00+00:00",
      "createdAt": "2026-10-05T10:00:00+00:00"
    }
  ],
  "nextPageToken": "<opaque>",
  "computedAt": "2026-10-05T05:00:00+00:00"
}
```

**Field allowlist for campaign items**

| Field | Included | Notes |
|---|---|---|
| `campaignId` | ✓ | |
| `status` | ✓ | `generated`, `draft`, or `approved` |
| `releaseVersion` | ✓ | |
| `targetModels` | ✓ | Array of model names |
| `targetModelYearMin` | ✓ | |
| `targetModelYearMax` | ✓ | ADP writes 0 and 9999 for "every model year"; CS shows "all model years" |
| `targetPlants` | ✓ | Array of plant codes, or null |
| `targetComponentLots` | ✓ | Array of lot ids, or null |
| `targetBuildFrom` | ✓ | First build date (ISO `YYYY-MM-DD`) of a build-window cause, or null |
| `targetBuildTo` | ✓ | Last build date (ISO `YYYY-MM-DD`) of a build-window cause, or null |
| `targetSoftwareVersions` | ✓ | Array of software versions (a `software_version` cause), or null |
| `overTheAir` | ✓ | |
| `leadTimeWeeks` | ✓ | |
| `affectedVinsCount` | ✓ | Count only |
| `threadId` | ✓ | Non-null for issued campaigns (links to digital thread) |
| `issuedAt` | ✓ | Non-null when `status = 'approved'` |
| `createdAt` | ✓ | |
| Fleet id / fleet name | ✗ | Never |
| Driver / owner / customer id | ✗ | Never |
| `decidedBySub` | ✗ | Never |
| Latitude / longitude | ✗ | Never |
| Trip id | ✗ | Never |
| Dealer / rooftop id | ✗ | Never |
| VIN list | ✗ | Count only in this route |

**Response 403** — authorization failed.

---

## 5. Decision routes (spec D11, D16)

Decision on an investigation Finding (`quality.investigation`). Only `product-engineer` may decide.

### 5.1 `POST /api/v1/fleet-intelligence/population/investigations/{id}/decision`

Approve the investigation and issue a decision to the thread writer (ADP). Optional: override
the recommended option.

**Authorization**: `product-engineer` required.

**Path parameters**

| Name | Description |
|---|---|
| `id` | Investigation id (validated against `INVESTIGATION_ID_RE`; maker.py:1080). The Finding is looked up from it; a Finding id returns 400 "Invalid investigationId". |

**Request body**

```json
{
  "optionId": "opt-hw-recall-01",
  "notes": "Lot L is confirmed. Recommend hardware recall."
}
```

| Field | Required | Notes |
|---|---|---|
| `optionId` | No | Overrides the Finding's recommended option. If omitted, uses the recommendation. |
| `notes` | No | Decision notes (up to 1,000 chars; no forbidden values). |

**Response 200**

```json
{
  "actionId": "act-001",
  "actionKind": "record_engineering_decision",
  "status": "approved",
  "decision": "approved",
  "failureReason": null
}
```

(From `population-contract.json` / `decision_ok`: fields `actionId`, `actionKind`, `status`, `decision`, `failureReason`.)

**A 200 can also mean refused**: AVX answers 200 with `status: "refused"` or `"failed"` and a sentence in `failureReason`; CMS does not map this to a 4xx (`_avx_refusal`, maker.py:1007).  
**Response 403** — caller is not `product-engineer`.  
**Response 404** — investigation result not found.  
**Response 409** — AVX returned `already_decided` (passthrough via `_avx_refusal`).  
**Response 503** — Finding read failed; CMS returns "Couldn't load the investigation" (maker.py:1093).

### 5.2 `POST /api/v1/fleet-intelligence/population/investigations/{id}/decline`

Decline the investigation recommendation.

**Authorization**: `product-engineer` required.

**Path parameters**

| Name | Description |
|---|---|
| `id` | Investigation id (validated against `INVESTIGATION_ID_RE`; maker.py:1117). The Finding is looked up from it; a Finding id returns 400 "Invalid investigationId". |

**Request body**

```json
{
  "reason": "Insufficient evidence. Need field data."
}
```

| Field | Required | Notes |
|---|---|---|
| `reason` | No | Decline reason (up to 500 chars). |

**Response 200** — same shape as § 5.1 (status: `"declined"`). A 200 can also mean refused (see § 5.1).  
**Response 403** — caller is not `product-engineer`.  
**Response 404** — investigation result not found.  
**Response 409** — AVX returned `already_decided` (passthrough via `_avx_refusal`).  
**Response 503** — Finding read failed; CMS returns "Couldn't load the investigation" (maker.py:1128).

---

## 6. Issue action route (spec D13)

After a thread record is created, the system emits a follow-up Finding (`quality.issue`) with
a `recommended_action` of `issue_recall` or `issue_software_campaign`. A second product engineer
approval issues the draft campaign.

### 6.1 `POST /api/v1/fleet-intelligence/population/threads/{id}/issue`

Issue the draft campaign from a thread record.

**Authorization**: `product-engineer` required.

**Path parameters**

| Name | Description |
|---|---|
| `id` | Thread id (validated against `THREAD_ID_RE`; maker.py:1142). The Finding is looked up by `f"{thread_id}/issue"` (maker.py:1146). |

**Request body**: none. Any body fields return 400 "This request takes no body fields" (maker.py:1143–1144).

**Response 200**

```json
{
  "actionId": "act-003",
  "actionKind": "issue_recall",
  "status": "approved",
  "decision": "approved",
  "failureReason": null
}
```

(From `population-contract.json` / `issue_ok`: five-field action summary — `actionId`, `actionKind`, `status`, `decision`, `failureReason`.)

**A 200 can also mean refused**: AVX answers 200 with `status: "refused"` or `"failed"` and a sentence in `failureReason` (`_avx_refusal`, maker.py:1007).  
**Response 403** — caller is not `product-engineer`.  
**Response 409** — draft not ready: `"The draft isn't ready to issue yet."` (maker.py:1152, :1156).  
**Response 409** — two-person rule (AVX `_second_engineer_refusal`; AVX issue
`2026-11-10-campaign-issue-two-person-rule`): `{"error": "second_engineer_required", "avxStatus": 409}`
when the caller recorded the thread's decision, or `{"error": "decider_not_recorded", "avxStatus": 409}`
when the decision doesn't record its engineer. Nothing is written, so a second product engineer can
still issue. The CS portal shows words for both codes (`qualityFormat.ts` `issueRefusalText`); the
contract entries are `post_409_issue_second_engineer_required` and `post_409_issue_decider_not_recorded`.  
**Response 503** — draft Finding read failed; CMS returns "Couldn't load the draft" (maker.py:1150).

---

## 7. Routes not in this document

- Fleet routes (faults, PM plans, health findings, groundings) — `services/fleet_intelligence/docs/fleet-health-api.md`.
- Cost-per-mile routes — `services/fleet_intelligence/index.py` (Stage B).
- Lifecycle routes — `services/fleet_intelligence/index.py` (Stage B).
- Recall and warranty routes — `docs/fi-recall-warranty-contract.md` (Stage C).
- Action queue mechanics, guardrails G1–G5, run records, staleness alarms — `docs/fi-action-queue-contract.md` (Stage A / v2.7).
- AVX investigations Lambda (`api-avx-investigations`) — forwarded to by § 2 of this document; its own schema is in `docs/api/avx-findings-actions.openapi.yaml`.
- Command Center (`GET /api/v1/command-center`, its own Lambda) and the critical-event episodes list (`GET /api/v1/critical-events/episodes`, main_api) — `docs/architecture/command-center.md`. The Command Center's Connectivity tile links to § 9.1 with `?connection=silent_24h`.

---

## 8. Summary: forbidden keys in maker responses

The live probe in Group 5 (spec D20) scans every maker response for the following forbidden keys
(by name) and for their values embedded in strings. Every maker route in this document is tested
by this probe before Group 5 closes. The vehicle record routes (§ 9) came later and were checked by
their own live check, which scans each record with `maker.py`'s forbidden-token and fleet-id patterns
(`.kiro/specs/2026-10-22-vehicle-data-consistency/g8/live_check_record.py`).

**Forbidden**: `fleet_id`, `fleetId`, `fleetName`, `driver_id`, `driverId`, `driverName`,
`owner_id`, `ownerId`, `ownerName`, `customer_id`, `customerId`, `lat`, `lng`, `latitude`,
`longitude`, `trip_id`, `tripId`, `dealer_id`, `dealerId`, `rooftop_id`, `rooftopId`,
`cost_usd`, `totalCost`, `dailyCost`, `decidedBySub`, `requested_by`, `requestedBy`.

`fleet_type` (usage cohort — `rental`, `delivery`, `field_service`, `city`) is **allowed** as a
cohort dimension value (spec D1, U3). It is not a fleet identifier.

---

## 9. CS vehicle record routes (CMS spec 2026-10-22-vehicle-data-consistency, task 8.1)

The portal's Vehicles list and its record page `/vehicles/:vin` read these two routes. Both are in
the FI Lambda (`services/fleet_intelligence/vehicle_record.py`, dispatched from `maker.py`) and use
the maker read check above. Every value is built field by field; the record's key sets are pinned by
set-equality tests in `services/fleet_intelligence/tests/test_vehicle_record.py`.
<!-- verify: grep -n 'vehicles/{vin}\|"vehicles"' services/fleet_intelligence/maker.py; grep -n 'def handle_record\|def handle_list' services/fleet_intelligence/vehicle_record.py -->

### 9.1 `GET /api/v1/fleet-intelligence/population/vehicles`

The vehicle registry (CMS `vehicles` table, every car, not only managed ones), one row per VIN, sorted
by VIN. Rows without a fleet are left out.

**Query parameters**

| Name | Type | Required | Description |
|---|---|---|---|
| `vin` | string | No | VIN prefix, 1 to 17 characters from `A-H J-N P R-Z 0-9` (case-sensitive). |
| `model` | string | No | Exact model name. |
| `limit` | integer | No | 1 to 200; default 50. |
| `pageToken` | string | No | From the previous page's `nextPageToken`. |
| `connection` | string | No | One of `connected`, `offline`, `silent_24h`, `never`. Applied before paging, so `total` and `nextPageToken` count only matching rows. |

**Response 200**

```json
{
  "data": [
    {"vin": "MRDAZ01S0SC02GPD4", "make": "Meridian", "model": "Azimuth", "modelYear": 2025,
     "fleetType": "field", "connectionType": "onboard", "connection": "connected"}
  ],
  "total": 1,
  "nextPageToken": null
}
```

`fleetType` is one of `rental`, `delivery`, `field`, `field_service`, `public`, `city`, else null.
`connectionType` is `onboard` (`dataSource` `vehicle-telemetry`), `cloud` (`cloud-telemetry` or
`cloud-oem1`), else null.

`connection` uses the shared connection-status rules (`connection_status.py`, a byte-equal copy of
main_api's): `never` when the car has no parseable last-seen stamp; `connected` when its status is
connected and fresh; `silent_24h` when not connected and last seen more than 24 hours and at most
30 days ago; `offline` for every other car that isn't connected. These are the Command Center
Connectivity tile's rules ([command-center.md](../../../docs/architecture/command-center.md)), so its
silent headline equals this list's `total` with `connection=silent_24h`.
<!-- verify: grep -n '_SILENT_AFTER_S = \|_ACTIVE_WITHIN_S = \|def connection_value' services/fleet_intelligence/vehicle_record.py; grep -n 'SILENT_AFTER_S = \|ACTIVE_WITHIN_S = ' services/command_center/providers/connectivity.py -->

**Response 400** — invalid `vin`, `model`, `limit`, `pageToken` or `connection` (`"Invalid connection"`). **Response 503** — the registry
read failed (`"Vehicle list unavailable"`).
<!-- verify: grep -n '_VIN_LIST_RE = \|_VALID_FLEET_TYPES = \|def _connection_type\|default=50, maximum=200' services/fleet_intelligence/vehicle_record.py -->

### 9.2 `GET /api/v1/fleet-intelligence/population/vehicles/{vin}`

One car's maker view: identity, the daily snapshot's values, fault codes, findings, recalls, data
collection and the source line. Each part reports its own failure; a failed part never reads as
empty.

| Key | Contents |
|---|---|
| `vin` | The VIN |
| `identity` | `make`, `model`, `modelYear`, `bodyType`, `powertrain`, `inServiceDate`, `batteryCapacityKwh` (from the record's `startingFacts`, make/model/year falling back to the record), `fleetType`, `connectionType` |
| `values` | `odometer`, `batteryCharge`, `batteryHealth`, `batteryAge`, each `{value, asOf, basis}`, plus `tires` (`asOf`, `basis`, `positions.<pos>.{treadDepthMm, pressurePsi, wearCategory, needsReplacement, asOf}`) and `faults` (`open`, `history`, `asOf`, `basis`), from `cms-<stage>-storage-vehicle-snapshot`. No live reading is applied here. With no snapshot row, `odometer`, `batteryCharge` and `batteryHealth` come from the record's undated `odometer`, `fuelLevel` and `batterySoh` (`basis: "record"`), `batteryAge` is `{value: null, asOf: null, basis: null}`, and `tires` and `faults` are null; a failed snapshot read gives null values |
| `snapshot` | `runDate`, `dataThrough`, `computedAt` of the snapshot row, or null |
| `snapshotStatus` | the snapshot read's status (`error` when it failed) |
| `faultCodes` | `status` `ok` or `unavailable`, `data` (per code: `code`, `firstSeen`, `lastSeen`, `occurrences`, `severityBand`, `system`, `componentId`, `status`, `repairedOn`) and `dataAsOf`, from FI's fleet-health faults cache; unavailable when that cache isn't fresh |
| `findings` | `status` and `data` (`kind`, `severity`, `headline`, `computedAt`, `expiresAt`), from FI's findings cache |
| `recalls` | `status` `ok`, `unavailable` or `not_in_cohort`, `computedAt` and `data` (per campaign: `campaignId`, `recallClass`, `doNotDrive`, `parkOutside`, `safetyText`, `component`, `remedyAvailableFrom`, `receivedDate`, `matchBasis`, `confirmingCode`, `confirmingSeenOn`, `remedied`, `remediedOn`); `data` is null, never `[]`, when the recall source wasn't read |
| `dataCollection` | `covered` and `campaigns` (RUNNING campaigns covering the car: `campaignId`, `campaignName`, `target` `vehicle`/`fleet`/`all`, `signalCount`, `createdAt`). A non-onboard car gives `covered: null, campaigns: []`; a failed read gives both null |
| `sourceLine` | `kind` `onboard_live`, `onboard_last`, `feed`, `none` or `unknown` (the roster or the newest telemetry row couldn't be read), `device` `fleetwise`/`simulator`/null, `lastReceivedAt`. The same 15-minute rule as the CMS vehicle page ([vehicle-detail.md § Source Line Derivation](../../../docs/architecture/vehicle-detail.md#source-line-derivation)) |
<!-- verify: grep -n -A20 '^def build_record' services/fleet_intelligence/vehicle_record.py; grep -n '"status": \|"kind": ' services/fleet_intelligence/vehicle_record.py -->

**Never in the record**: driver, trips, routes, location, fleet id or name, costs (§ Maker field
allowlist). As a second line of defence, any string value naming the car's own fleet id (4 or more
characters, as a whole token) is replaced with null, and a tire position named for it is dropped;
`fleetType` and `connectionType` are exempt.
<!-- verify: grep -n -A8 'def _scrub_fleet_id' services/fleet_intelligence/vehicle_record.py -->

**Response 400** — `"Invalid vin"` (letters and digits, 1 to 32). **Response 404** — `"No vehicle
record for this VIN"`. **Response 503** — `"Vehicle registry unavailable"`.
<!-- verify: grep -n '^_POST_VIN_RE = ' services/fleet_intelligence/index.py; grep -n 'maker._err(' services/fleet_intelligence/vehicle_record.py -->
