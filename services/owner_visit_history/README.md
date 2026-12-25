# Owner Visit History Writer

Deterministic event-driven writer that renders completed DMS repair orders into CMS service-history rows for owner visibility.

## What triggers it

EventBridge rule `cms-staging-dms-ro-finished` on the DMS event bus, matching:
- Source: `dms.service-lane`
- Detail-type: `dms.ro.status_changed`
- `detail.to_status` ∈ `Delivered`, `Invoiced`, `Closed`

The rule targets a Lambda with async retries (2) and a dead-letter queue.

## Which repair orders it writes

Retail owner repair orders (no fleet bookings, no fleet cars):
- `customer_type == "retail"`, `initiated_by != "cms_booking"`, `ro_partition == "RO"`
- Vehicle: `attributes.fleetType == "oem-owner"` (VIN → vehicleId via `vin-index`)
- Status: Delivered, Invoiced, or Closed when the event's `from_status` ∈ `Ready, Delivered, Invoiced`
- No cancellations: rejects `cancelled_at` or `from_status` ∈ `Draft, InProgress, AwaitingParts`

Non-owner cars, fleet bookings, cancelled repairs, and administrative closes (Closed from Draft) write nothing.

## Row shape

The service-history row carries exactly these keys (from `visit.py:history_row`):

| Field | Source | Example |
|-------|--------|---------|
| `vehicleId` | CMS vehicle record | `00000001-2222-3333-4444-5555555555566` |
| `serviceDate` | Event's `changed_at`, normalized to RFC 3339 | `2026-11-13T15:06:13.595319+00:00` |
| `vin` | DMS RO | `MRDCW01H8PC00V7RD` |
| `serviceId` | RO id (for dedup) | `RO-OWN-LVE8F72AA4D0E2` |
| `status` | Fixed | `COMPLETED` |
| `category` | `SCHEDULED` if any done line's `labor_op` is in `MAINTENANCE_OPS`, else `REPAIR` | `REPAIR` |
| `serviceType` | Fixed | `DEALER_VISIT` |
| `description` | Single line if one done line, else `"{first} and N more item(s)"` or `"Dealer visit"` | `Left front wheel-speed sensor replacement` |
| `provider` | Dealer name from DMS rooftop or fallback | `Meridian of Portland` |
| `providerType` | Fixed | `Dealer` |
| `dealerId` | DMS rooftop id | `DEALER-12345` |
| `warrantyApplied` | Boolean (any done line with warranty or recall) | `false` |
| `source` | Fixed | `dms-repair-order` |
| `createdVia` | Fixed | `owner-visit-history` |
| `provenance` | Fixed (for snapshot dedup) | `dms_repair_order` |
| `serviceDetails` | Dict: `lines`, `recommended`, `roStatus` | See below |
| `writtenAt` | Timestamp when the row was written | ISO-8601 |

**`serviceDetails.lines`** (done work):

```json
[
  {"lineNo": 1, "work": "Left front wheel-speed sensor replacement", "paidBy": "Customer pay"},
  {"lineNo": 2, "work": "Tire replacement", "paidBy": "Paid by the dealer"}
]
```

**`serviceDetails.recommended`** (work suggested but not done):

```json
[
  {"lineNo": 3, "work": "Brake pad replacement"}
]
```

Work is rendered from DMS `labor_op` using the module's `WORK_WORDS` table (copied from AVX's `REPAIR_WORDS`), fault-code fallback `"Work for fault code {code}"`, and unknown fallback `"Other work"`. The `paidBy` label is from `PAID_BY` dict or `"Ask your dealer"` for unknown types.

**`serviceDetails.roStatus`** is the RO's final status (e.g., `Delivered`, `Closed`).

## Idempotency: the ledger table

`cms-staging-owner-visit-ledger` (DynamoDB, AWS-managed key, PITR on, RETAIN on deletion):

When the Lambda runs, it conditionally puts a ledger entry `{ro_id, vehicleId, serviceDate, state="claimed", claimedAt}`. On a re-invocation of the same event (or a later Closed event on the same RO):
- If `state == "written"` → no-op, log `already_written`, return
- If `state == "claimed"` → resume with the stored key, skip the dealer lookup
- If missing → proceed and write the ledger entry, then the history row, then update the ledger to `state="written"`

If a collision occurs during the history-row put (another RO has the same `serviceId`), it reads back the row to check if it's a retry on a different RO — different `serviceId` raises an error; same `serviceId` resumes normally.

## Failure handling

**Function-level DLQ** (`cms-staging-owner-visit-history-dlq`): raw event bodies, used by both:
- Lambda async retries (2 attempts) on handler error
- EventBridge rule target on delivery failure

Both write the raw event; re-drive by sending the event body to the Lambda via AWS Console, AWS CLI, or a script that invokes the function directly.

**Alarms** (ALARM and OK to `cms-<stage>-simulation-alarms`): `cms-<stage>-owner-visit-history-errors` (the Lambda
raised), `cms-<stage>-owner-visit-history-dlq-depth` (a message is in the DLQ),
`cms-<stage>-owner-visit-history-dead-letter-errors` (Lambda couldn't write to the DLQ; the event is lost). Runbook:
`docs/deployment-reference.md` § "Owner visit history".
<!-- verify: grep -n 'alarm_name=' deployment/stacks/owner_visit_history_stack.py -->

Check the DLQ with:

```bash
aws sqs receive-message --queue-url $(aws sqs get-queue-url --queue-name cms-staging-owner-visit-history-dlq --output text --query QueueUrl --region us-west-2) --region us-west-2
```

## Logs

Logs are JSON at INFO; each line's `event` field is one of: `bad_event` (event failed validation), `ro_missing`,
`missing_vehicle_vin`, `missing_dealer_id`, `ineligible` (with `reason`: `not_retail`, `fleet_booking`,
`not_ro_partition`, `cancelled`, `not_finished`, `closed_unfinished`, `status_moved`), `vin_lookup_bad` (not exactly one
vehicleId), `not_owner`, `ledger_lost` (claim exists but its read came back empty; raises to retry), `already_written`, `written`. A row-key collision with another RO raises (retried, then DLQ).
The VIN is logged as its first 4 characters only.
<!-- verify: grep -n 'event="' services/owner_visit_history/handler.py -->

`MAINTENANCE_OPS` (`visit.py`) is a copy of the six operations DMS's `source/reference/labor_operations.json` marks
`"maintenance": true` (`BRAKE-INSPECTION`, `CABIN-FILTER-REPLACE`, `HV-BATTERY-CHECK`, `OIL-CHANGE`,
`SCHEDULED-MAINTENANCE`, `TIRE-ROTATION`). A `SCHEDULED` row is what moves the owner's "service due" (AVX
`get_vehicle_status` counts from the last `SCHEDULED` visit). `WORK_WORDS` has no labels for these ops yet, so such a
line renders "Other work" (issue `2026-12-08-maintenance-ops-empty`).
<!-- verify: grep -c '"maintenance": true' ../guidance-for-dealer-management-system-on-aws/source/reference/labor_operations.json (prints 6) -->

## Tests

Tests in `services/owner_visit_history/tests/`:
- `test_visit.py` — pure module tests: eligibility rules, rendering (27 labor ops pinned, fault-code and fallback paths, all `PAID_BY` labels, line splits, category REPAIR vs. SCHEDULED)
- `test_maintenance_ops_dms_pin.py` — `MAINTENANCE_OPS` equals DMS's catalog; reads the sibling DMS repo (`DMS_REPO_PATH`, else `../guidance-for-dealer-management-system-on-aws`) and skips without it
- `test_handler.py` — handler with an in-memory fake of the five DynamoDB tables: happy path, re-invocation, crash-resume, collision, ineligibility paths, table errors, bad events, VIN masking

Run locally:

```bash
cd ~/cms-wt-owner-after-visit
.venv/bin/python -m pytest -q services/owner_visit_history/tests/
```

All tests pass without network access or AWS credentials.

## Live verification

Script: `deployment/scripts/live-verify-owner-visit-history.py`

Dry run by default (prints every write):

```bash
cd ~/cms-wt-owner-after-visit
LIVE_TESTS=1 python deployment/scripts/live-verify-owner-visit-history.py
```

With `--apply`, actually writes to staging:

```bash
LIVE_TESTS=1 python deployment/scripts/live-verify-owner-visit-history.py --apply
```

The script uses one test car (`MRDCW01H8PC00V7RD`, pre-verified for no other use), creates two retail ROs at dealer-portland (one with done + recommended lines, one draft→closed cancel), moves them through DMS's own state transitions to trigger the writer, reads back the row through AVX's service-history Lambda, verifies the rendered lines, and cleans up (deletes test history rows and ledger entries; the ROs stay Closed, never deleted).

Expected output: exactly one history row with two done lines and one recommended line, `category` `REPAIR`, read through the real AVX handler, visible in the snapshot counts, and still one row after Closed.

`--maintenance` makes done line 2 `TIRE-ROTATION` (a DMS maintenance op) and expects `category` `SCHEDULED` and that line's work as "Other work":

```bash
LIVE_TESTS=1 python deployment/scripts/live-verify-owner-visit-history.py --apply --maintenance
```

## In-account trust: event publisher

**Security review finding W1 (staging assumption):** The event's `from_status` is the only thing separating a finished close from an administrative one. Any in-account principal with `events:PutEvents` on `dms-staging-events` can publish a forged `dms.ro.status_changed` event and trigger a row write.

Mitigation outside this writer: a DMS bus-policy DENY on `dms.ro.status_changed` for every principal except DMS's RO publisher (tracked for future DMS work). For staging, this is accepted as an in-account trust assumption — the event bus already carries the same trust for other consumers.
