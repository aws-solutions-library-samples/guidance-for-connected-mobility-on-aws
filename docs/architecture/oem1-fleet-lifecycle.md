# OEM1 fleet lifecycle

OEM1 vehicles send data through the carmaker's cloud feed, not through an onboard FleetWise Edge agent.
From the CMS web console you can enroll a batch of OEM1 vehicles into a fleet, unenroll them, and check
their status with OEM1. CMS keeps each vehicle's OEM1 status up to date in the background.

This page covers:

- [Enroll](#enroll-flow): check and enroll up to 500 VINs in one fleet.
- [Unenroll](#unenroll-flow): remove up to 500 VINs, keeping or deleting their records.
- [Refresh status](#refresh-status-flow): ask OEM1 for the latest status now.
- [Background sync](#status-sync-flow): the two scheduled jobs that move vehicles to a final state.
- [Device-VIN binding](#device-vin-binding-telemetry-join-key): how OEM1 telemetry is matched to a VIN.

To add one already-enrolled vehicle, see [Adding one OEM1 vehicle](oem1-add-vehicle.md). Deployment
settings are in [`docs/deployment-reference.md` § Phase 3](../deployment-reference.md#phase-3-oem1-fleet-lifecycle-management);
troubleshooting is in the [OEM1 fleet lifecycle runbook](../runbooks/oem1-fleet-lifecycle.md).

## Who can use it

Enroll, unenroll and refresh need a Cognito sign-in in `platform-admin` (any fleet) or `fleet-operator`
(only fleets in the user's `custom:fleetIds`). Everyone else gets 403. The background jobs run on a
schedule and have no API.

## Enroll flow

The enroll wizard walks through seven steps: source, pre-flight check, product (SKU), drivers, quota,
confirm, result. Every vehicle needs a driver.

On submit, the console calls `POST /admin/oem1/bulk-enroll`. The Lambda:

1. Returns the saved answer if the request carries a `clientRequestId` it has seen before, with header
   `X-Idempotency-Replay: true`. Nothing is sent to OEM1.
2. Checks the input: at most 500 vehicles, valid VIN, SKU and fleet formats, a driver for every vehicle.
3. Refuses Engineering-tenant fleets and fleets not set up for cloud telemetry (400).
4. Runs OEM1's capability check on every VIN, whatever the console showed. If any VIN fails, nothing is
   enrolled and the answer lists the failures.
5. Sends the enrollment to OEM1. On OEM1's 202, it saves an enrollment-request row and writes each
   vehicle with `oem1_enrollment_status` `IN_PROGRESS`.
6. Writes a structured log line (actor, fleet, VIN count, SKU, OEM1 request ID) as the audit record.

The vehicles stay `IN_PROGRESS` until the [enrollment poller](#status-sync-flow) moves them to a final
state. If OEM1's hourly quota is used up, the API returns OEM1's 429; CMS doesn't retry.

```mermaid
sequenceDiagram
    actor Admin
    participant FE as CMS console
    participant L as admin_bulk_enroll Lambda
    participant OEM1 as OEM1 API
    participant DDB as DynamoDB

    Admin->>FE: Pick fleet, SKU, VINs, drivers; submit
    FE->>L: POST /admin/oem1/bulk-enroll
    alt clientRequestId seen before
        L-->>FE: 200 saved answer + X-Idempotency-Replay: true
    else new request
        L->>OEM1: POST /enrollment/v2/liteCheck (10 VINs per call)
        alt any VIN not capable
            L-->>FE: 200 {accepted: [], pre_flight_failures: [...]}
        else all capable
            L->>OEM1: POST /enrollment/v2/enroll {product, vehicles}
            OEM1-->>L: 202 + request_id
            L->>DDB: enrollment-request row; vehicle + fleet-enrollment rows
            L-->>FE: 200 {request_id, accepted, enrollmentStatus: IN_PROGRESS}
        end
    end
```

## Unenroll flow

Select OEM1 vehicles in the vehicle list and choose Unenroll. The dialog has a **hard delete** checkbox,
off by default. For 10 or more vehicles you must type the fleet name to confirm.

The console calls `POST /admin/oem1/bulk-unenroll`. The Lambda:

1. Replays a saved answer for a repeated `clientRequestId`, as enroll does.
2. Checks that every VIN exists, is an OEM1 vehicle and has the same `oem1_active_sku` as the request. A
   mixed batch gets 400.
3. Sends the unenroll to OEM1. On 202, it saves an enrollment-request row (type `UN_ENROLL`, with the
   hard-delete flag) and marks each vehicle `UN_ENROLL_IN_PROGRESS`.
4. Writes a structured log line as the audit record.

When OEM1 reports the vehicle unenrolled, the poller finishes the job:

- **Soft delete** (default): the vehicle stays, with status `Inactive`, `oem1_enrollment_status`
  `UNENROLLED`, no active SKU, and `removed_from_fleet_at` set.
- **Hard delete**: the vehicle row is deleted. Its trips, events and maintenance alerts are kept.

Both remove the vehicle's fleet-enrollment row.

## Refresh-status flow

The refresh button in the OEM1 enrollment panel (vehicle page, Details tab) calls
`POST /admin/oem1/refresh-status`, which takes up to 500 VINs. The Lambda asks OEM1 for each VIN's enrollment status and readiness, and writes
both to the vehicle.

A VIN can be refreshed at most once a minute. If any VIN in the request was refreshed in the last 60
seconds, the whole request gets 429 with `rate_limited_vins` and `retry_after_seconds: 60`. If the
readiness call fails, the status is still written.

You don't need this button for routine updates: the background sync below covers them.

## Status-sync flow

Two scheduled Lambdas keep OEM1 status current. Both are EventBridge rules.

| Job | Runs | What it does |
|---|---|---|
| Enrollment poller (`admin_enrollment_poller`) | every minute (context `oem1EnrollmentPollerCadenceMinutes`, default 1) | Reads enrollment requests that aren't finished and are under 8 days old, asks OEM1 for their status (up to 100 request IDs per call), and applies the [status-code policy](#consumer-action-policy) to each vehicle. One run at a time. |
| Status sync (`admin_status_sync`) | every 15 minutes (context `oem1StatusSyncCadenceMinutes`, default 15) | Finds OEM1 vehicles not refreshed in the last hour, asks OEM1 for their status 1,000 at a time, and updates any that changed. This catches changes made outside CMS, such as an unenrollment in OEM1's own portal. |

Status sync sends an `OEM1StatusDrift` event only when a vehicle moves into or out of a final state
(`COMPLETED`, `FAILED`, `UNENROLLED`), not for repeats such as `IN_PROGRESS` to `IN_PROGRESS`.

Setting context `oem1PartnerIntakeDisabled=true` deploys both rules disabled and stops the OEM1
connector. The staging config sets it (`OEM1_PARTNER_INTAKE_DISABLED=true` in
`deployment/config/staging.env`); without it, both rules run.

## Consumer action policy

The enrollment poller turns each OEM1 status code into a CMS status. "Keep polling" means the request
stays open; after 8 days the poller stops reading it.

| Code | OEM1 meaning | What the poller does |
|---|---|---|
| 0 | Initial request received | Keep polling (`IN_PROGRESS`) |
| 1 | Request processing | Keep polling |
| 2 | Vehicle added to fleet | Keep polling |
| 3 | Successfully enrolled | Final `COMPLETED`; sets `subscription_service_activation_date`, clears `enrollment_pending` |
| 5 | Awaiting engine start | Keep polling |
| 6 | Unenroll in progress | Keep polling (`UN_ENROLL_IN_PROGRESS`) |
| 7 | Successfully unenrolled | Final `UNENROLLED`; soft or hard delete as requested |
| 1001 | Needs an engine start; not keyed on within 7 days | Keep polling |
| 1002 | Vehicle doesn't meet requirements | Final `FAILED` |
| 1003 | Enrollment limit per fleet reached | Keep polling (status sync and refresh record it as `FAILED`) |
| 8010 | Request ID is invalid | Final `FAILED` |
| 8020 | Enrollment timed out (7 days) | Final `FAILED`; sends an `OEM1EnrollmentTimeout` event |
| 8030 | VIN not in OEM1's system | Final `FAILED` on the first poll that returns it; no retry |
| 8040 | Capability check service unavailable | Final `FAILED` on the first poll; no retry |
| 9999 | Retry the request | Final `FAILED` on the first poll; CMS doesn't retry it |
| any other | Unrecognized | Keep polling (`UNKNOWN`) |

For 9999, 8030 and 8040, the only retry is a new enroll from the console. OEM1's hourly quota limit
(HTTP 429) is passed back to the caller of enroll, unenroll or refresh; CMS doesn't retry.

## Device-VIN binding (telemetry join key)

OEM1 telemetry arrives keyed by an asset or device UUID (`shard_key` = `aui:asset:<vehicle|device>/<UUID>`),
not by VIN. CMS matches it to a VIN in three ways:

- **VIN in the Kafka message (the main path).** The connector reads the real VIN from the feed's
  `asset_info` and adds it as a top-level `vin` field to every Kafka message it sends
  (`connector.py` `_kafka_raw_payload`). The Flink `OEMTelemetryProcessor` uses that VIN first, so trips
  and other results are keyed by VIN from the start. No table lookup is involved.
- **`oem1_device_uuid` on the vehicle row (for people, not the pipeline).** The connector calls
  `auto_register.handle_unknown_vin` at most once per VIN per hour, so the vehicles table records which
  device is paired with which VIN and when it was last seen. The console uses this to show "device paired
  with VIN X, last seen at Y". If it's stale or missing, trips still flow because the VIN is in the message.
- **Fallback lookup.** If a message has no usable `vin` (an older message still in flight during a deploy,
  or a future feed change), `OEMTelemetryProcessor` looks up the `shard_key` UUID against
  `oem1_device_uuid` through the `aui_asset_resolve` transform (`deviceToVehicleResolver`).

The Kafka path didn't always add the VIN or call `handle_unknown_vin`. Until a June 2026 fix, the fallback
lookup was the only path, and it resolved only one row, so 47 of 48 enrolled vehicles produced trips keyed
by UUID instead of VIN.

## Reference

### Routes and Lambdas

All routes use the Cognito user pool authorizer.

| Route | Lambda | Notes |
|---|---|---|
| `POST /admin/oem1/bulk-enroll` | `cms-<stage>-oem1-admin-bulk-enroll` | body `{fleet_id, sku, vehicles: [{vin, driver_id, name?}], clientRequestId?}`; max 500 (`oem1BulkEnrollMaxVins`) |
| `POST /admin/oem1/bulk-unenroll` | `cms-<stage>-oem1-admin-bulk-unenroll` | body `{fleet_id, sku, vins, hard_delete?, clientRequestId?}`; max 500 |
| `POST /admin/oem1/refresh-status` | `cms-<stage>-oem1-admin-refresh-status` | body `{vehicle_ids: [VIN, ...]}`; max 500; answers `{refreshed, errors, vehicles}` |
| `POST /admin/oem1/preflight` | `admin_preflight` | read-only capability and model check for the wizard's pre-flight step |
| `GET /admin/oem1/enroll-quota` | `admin_enroll_quota` | hourly quota for the wizard's quota step; reads DynamoDB only |
| (schedule) | `cms-<stage>-oem1-admin-poller` | reserved concurrency 1 |
| (schedule) | `cms-<stage>-oem1-admin-status-sync` | |

`clientRequestId` must be a UUID v4. Without one, no replay check is made.

### OEM1 calls

| Call | Used by |
|---|---|
| `POST /enrollment/v2/liteCheck` | enroll (capability check, 10 VINs per call) |
| `POST /enrollment/v2/enroll` `{product, vehicles: [{name, vin}]}` | enroll |
| `POST /enrollment/v2/unenroll` `{products: [sku], vins}` | unenroll |
| `POST /enrollment/v2/status/latest` | refresh (`{vins, page_size: 1000}`), status sync (`{vins, page_size: 1000}`), poller (by request ID) |
| `POST /selfserve/v1/vehicleState` | refresh (readiness) |
| `GET /selfserve/v1/vehicleData` | enroll (make, model, year; failures are ignored) |

OEM1's Vehicle Enrollment 2.0 Postman collection is the reference for request and response shapes. It
isn't in this repository.

### Data model

```mermaid
erDiagram
    FLEET ||--o{ VEHICLE : contains
    VEHICLE ||--o{ ENROLLMENT_REQUEST : "is in"

    FLEET {
        string fleetId PK
        string data_source "vehicle-telemetry (default) or cloud-telemetry"
        string transform_manifest_id "optional, for cloud-telemetry"
    }

    VEHICLE {
        string vehicleId PK "the VIN"
        string oem_source "oem1"
        string oem1_active_sku
        number oem1_request_id
        string oem1_enrollment_status "IN_PROGRESS, COMPLETED, FAILED, UN_ENROLL_IN_PROGRESS, UNENROLLED, UNKNOWN"
        number oem1_fcs_code
        string oem1_status_message
        string oem1_readiness_summary "e.g. CCS_OFF, TRANSPORT_MODE"
        string oem1_status_refreshed_at "ISO 8601"
        string subscription_service_activation_date
        string oem1_device_uuid
    }

    ENROLLMENT_REQUEST {
        number request_id PK "OEM1 request ID"
        string request_type "ENROLL or UN_ENROLL"
        string customer_id
        string fleet_id
        string sku
        string vins
        string submitted_by "caller's Cognito sub"
        string submitted_at "ISO 8601"
        string status_summary
        number accepted_count
        number pre_flight_failure_count
        string client_request_id "optional UUID v4"
        boolean hard_delete "unenroll only; default false"
        string terminal_at "set when every VIN is final"
        number expires_at "TTL, 90 days"
    }
```

- **Fleets.** `data_source` separates OEM1 fleets (`cloud-telemetry`; older rows say `cloud-oem1`) from
  onboard fleets (`vehicle-telemetry`, the default when missing). Every OEM1 vehicle must be in a
  `cloud-telemetry` fleet; enroll checks this.
- **Enrollment requests.** Table `cms-<stage>-storage-oem1-enrollment-requests-<region>-<account>`.
  Every enroll and unenroll adds a row, which expires after 90 days. Indexes: `SubmittedByIndex`,
  `CustomerIdIndex`, `FleetIdIndex`, `ClientRequestIdIndex`.
- **Status fields.** The `oem1_*` fields are written by several Lambdas, but only the poller and status
  sync set final states.

### Metrics and events

| Source | Name |
|---|---|
| Poller metrics, namespace `cms/oem1/enrollment_poller` | `requests_polled`, `terminal_completed`, `terminal_failed`, `duration_ms` |
| Status sync metrics, namespace `cms/oem1/status_sync` | `vehicles_refreshed`, `drift_detected`, `duration_ms`, `calls_per_15min` |
| Status sync event, default bus | `OEM1StatusDrift`, source `cms.oem1.status_sync.<stage>`, with VIN and old and new status |
| Poller event | `OEM1EnrollmentTimeout` (code 8020) |
