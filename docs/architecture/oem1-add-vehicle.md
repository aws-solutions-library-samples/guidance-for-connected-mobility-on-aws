# Adding one OEM1 vehicle

OEM1 vehicles send data through the carmaker's cloud feed, not through an onboard FleetWise Edge agent.
A platform admin can add one already-enrolled OEM1 vehicle to a CMS fleet from the web console. CMS asks
OEM1 for the vehicle's enrollment status and writes the vehicle into the chosen fleet.

There are two ways to bring OEM1 vehicles into CMS:

- **One vehicle, from the console** (this page).
- **Many vehicles, from the command line:** `make seed-vehicles-oem1` in `deployment/` runs
  `services/connectors/oem1/seed_vehicles.py`, which reads every vehicle OEM1 has enrolled and writes
  them all. To enroll or unenroll vehicles with OEM1 in bulk, see
  [OEM1 fleet lifecycle](oem1-fleet-lifecycle.md).

## Using it

1. Open the **Create vehicle** page and pick a fleet. The fleet decides the form: a fleet set up for cloud
   telemetry shows the OEM1 form (VIN and fleet); other fleets show the onboard-device form.
2. Enter the 17-character VIN and submit.
3. A notification gives the result:

| OEM1 status | What CMS does | Notification |
|---|---|---|
| `COMPLETED` | Writes the vehicle, with `enrolled_at` | "OEM1 vehicle enrolled" |
| `PENDING` or `FAILED` | Writes the vehicle with `enrollment_pending: true` and no `enrolled_at` | "Saved as pending — will reconcile on next OEM1 sync" |
| VIN not found | Writes nothing | the reason, which points to the bulk command |

Adding the same VIN again is safe. The second request returns `writeStatus: "already_enrolled"`.

A pending vehicle clears itself: when its first telemetry arrives, the connector sets
`enrollment_pending` to false and its status to `Connected`.

## How it works

```
Create vehicle page (fleet picked → OEM1 form)
  → POST /admin/oem1/add-vehicle, signed in with Cognito
  → Lambda cms-<stage>-oem1-admin-add-vehicle
      checks the caller, the VIN, the fleet
      asks OEM1 for the VIN's enrollment status (up to 5 pages of 100)
      asks OEM1 for make, model and year
      writes the vehicles table and the fleet-enrollment table
  → 200 with the enrollment status
```

OEM1 has no "status for one VIN" call. The Lambda reads OEM1's enrollment list page by page and looks
for the VIN. It stops after 5 pages (500 vehicles), or earlier when a page comes back short. That cap
keeps one console request from paging through a whole fleet. A VIN not in the first 500 answers
`UNKNOWN`, and the reason tells the user to use the bulk command.

## Who can use it

The server checks everything; the console only shows the result.

- **Platform admins only.** The route needs a Cognito ID token whose `cognito:groups` includes
  `platform-admin`. Anyone else gets 403, and the console says "OEM1 add-vehicle requires platform admin".
- **Cloud-telemetry fleets only.** A fleet whose `data_source` isn't `cloud-telemetry` (or the older
  `cloud-oem1`) gets 400, "Fleet is not configured for cloud-fed telemetry".
- **Not in the Engineering tenant.** The Lambda reads the fleet IDs in SSM parameter
  `/cms/<stage>/engineering-fleet-ids` and refuses those fleets with 400, "OEM1 vehicles are not available
  in the Engineering tenant". If the parameter is missing or can't be read, no fleet is refused.
- **Valid input.** The VIN must be 17 letters and digits without I, O or Q. The fleet ID must be
  1–64 letters, digits, `-` or `_`.

Troubleshooting: [OEM1 add-vehicle runbook](../runbooks/oem1-add-vehicle.md).

## Reference

### Request and response

`POST /admin/oem1/add-vehicle` with body `{"vin": "<VIN>", "fleetId": "<fleet>"}`.

| Response | When |
|---|---|
| 200 `{vehicleId, enrollmentStatus, writeStatus}` | status found; `writeStatus` is `inserted` (COMPLETED), `pending` (PENDING or FAILED) or `already_enrolled` |
| 200 `{vehicleId, enrollmentStatus: "UNKNOWN", reason}` | VIN not in the first 500 enrollments |
| 400 | missing or badly formed `vin` or `fleetId`; fleet not cloud-telemetry; Engineering fleet |
| 403 | caller not in `platform-admin` |
| 502 | OEM1 answered with an error |
| 504 | OEM1 timed out |
| 500 | anything else |

### OEM1 calls

- Enrollment status: `POST /enrollment/v2/status/latest` with
  `{"statuses": ["COMPLETED","PENDING","FAILED"], "page_size": 100, "page_number": N, "order_by": "DESC"}`.
- Make, model and year: `GET /selfserve/v1/vehicleData?vehicleId=<VIN>&categories=modelInfo`. If this
  fails, the vehicle is written without them; if it returns nothing, any make, model or year in the
  enrollment record is used.

### What gets written

Vehicles table `cms-<stage>-storage-vehicles`, keyed by the VIN. Field names are snake_case, the same
shape `seed_vehicles.py` writes.

| Field | Value |
|---|---|
| `vehicleId` | the VIN |
| `oem_source`, `producer` | `"oem1"` |
| `dataSource` | `"cloud-telemetry"` |
| `status` | `"Active"` (the connector changes it to `Connected` when telemetry arrives) |
| `oem1_enrollment_status` | `"IN_PROGRESS"` |
| `oem1_active_sku`, `oem1_request_id` | from the enrollment record, when present |
| `last_seen_at` | now (ISO 8601) |
| `enrolled_at` | now, for COMPLETED only |
| `enrollment_pending` | `true`, for PENDING and FAILED only |
| `make`, `model` (string), `year` (number) | when known |
| `oem1_shard_uuid` | null |

The write is a conditional put (`attribute_not_exists(vehicleId)`). If the VIN is already there, an update
refreshes `last_seen_at` and fills in only fields that are missing, so a `Connected` status or an existing
make and model are kept.

Fleet-enrollment table `cms-<stage>-storage-fleet-enrollment`: one row, `PK` `FLEET#<fleetId>`, `SK`
`VEHICLE#<VIN>`, with `fleetId`, `vehicleId` and `enrolledAt`. It is also a conditional put, so a repeat
is a no-op.
