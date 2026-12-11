# Runbook: create, edit and complete preventive-maintenance plans

This runbook replaces the retired `pm-schedules` runbook. PM plans track preventive maintenance due and complete per vehicle. The old `pm-schedules` table and API routes were retired on staging 2026-10-26; the old POST routes now answer `410 Gone`.

Spec: `2026-10-05-fi-fleet-health-stage-d` § D6. Applies to the PM surfaces in the CMS UI (`components/pm/`) and the `/api/v1/fleet-intelligence/pm/plans/*` routes.

## Prerequisites

- The `cms-{stage}-ui` stack is deployed after the spec landed, so the `fleet-intelligence` subtree and its Lambda exist.
  <!-- verify: aws apigateway get-resources --rest-api-id <id> --region <region> --query "items[?pathPart=='fleet-intelligence']" -->
- The `cms-{stage}-storage-pm-plans` table exists (created by `cms-{stage}-storage`).
  <!-- verify: aws dynamodb describe-table --table-name cms-<stage>-storage-pm-plans --region <region> --query 'Table.TableStatus' -->
- You are signed in to the CMS UI with a group that grants write access to the fleet. A read-only group can view plans and compliance but not create, edit or complete them.

## Create a plan (UI)

1. Navigate to **Compliance → PM Compliance** (`/pm-compliance`).
2. Select a fleet in the top-nav fleet picker. The plans list won't appear on "All fleets".
3. Choose **New plan**.
4. In the **New plan** form, fill in order:
   - **Task**: Tire rotation, Brake inspection, Scheduled maintenance, HV battery check, Cabin filter, or Oil change. <!-- verify: grep -n -A2 '^TASK_CODES = (' services/fleet_intelligence/pm_plans.py -->
   - **Basis**: **Calendar** (days) or **Mileage** (miles).
   - **Interval**: the number of days (calendar) or miles (mileage).
   - **Applies to**: powertrains (`ev`, `hybrid`, `ice`), models, model year range, or a single vehicle.
   - **Start date** (optional, `YYYY-MM-DD` UTC, at most 366 days ahead): defaults to today. A calendar plan with no completion yet shows this date as its next due date; mileage plans don't use it.
5. Choose **Create plan**. On success: "Plan saved. Each vehicle's status changes once the service data next refreshes."
6. The plan appears in the plans list with columns: Task, Basis, Interval, Applies to, Starts, Recorded completions. Due status appears in the **Service status** table, not the plans list; statuses are Overdue, Due, Current, No service history.

## Edit a plan

1. Find the plan in the list and choose **Edit**.
2. You can change the **interval** (days or miles), **Applies to** scope (powertrains, models, model year range, or single vehicle), and **start date**. Task and basis cannot change.
3. Choose **Save**. On success: "Plan saved. Each vehicle's status changes once the service data next refreshes." A status change reaches vehicles only after ADP ingests the plan and the next hourly health refresh runs.

## Record a completion (UI)

Completions are recorded from the **Service status** table, not from the plans list.

1. Navigate to **Compliance → PM Compliance** (`/pm-compliance`) and select a fleet.
2. In the **Service status** table, find the vehicle-and-task row. Choose **Mark done**.
3. Pick **Date done (UTC)** (no later than today; the calendar blocks future dates).
4. Choose **Record**. On success the table stays in place and shows "Recorded [task] on [vin] for [date]. The status changes once the service data next refreshes." The status reaches the vehicle only after the next hourly health refresh. <!-- verify: grep -n '^MAX_COMPLETIONS' services/fleet_intelligence/pm_plans.py --> Each plan holds up to 500 completions; later completions do not overwrite earlier ones.

## Read compliance

**Compliance → PM Compliance** (`/pm-compliance`) shows, for the fleet in the top-nav picker (every fleet you can see on "All fleets"), a **Compliance summary** with one count per status (Overdue, Due, Current, No service history) and a **Service status** table with one row per vehicle and task. The status comes from ADP's `pm_vehicle_status` view, read into the FI health cache every hour at minute 47 <!-- verify: grep -n 'Schedule.cron(minute="47")' deployment/stacks/ui_stack.py -->. `GET /pm/compliance` returns `summary.byStatus` and `summary.byTask` counts and the rows (`status`, `lastDoneDate`, `lastDoneSource`, `nextDueDate` or `nextDueMiles`). A task with no service record, closed repair order or recorded completion reads **No service history**, never overdue. A plan change or a completion reaches the status only after ADP ingests it and the next health refresh runs.

## CLI equivalents

```bash
API=https://<api-id>.execute-api.<region>.amazonaws.com/prod
TOKEN=<cognito-id-token>

# List a fleet's plans (fleetId required; add &vehicleId=<vehicle-id> for one vehicle's plans plus the fleet-wide ones)
curl -s -H "Authorization: Bearer $TOKEN" \
  "$API/api/v1/fleet-intelligence/pm/plans?fleetId=<fleet-id>"

# Per-vehicle status (optional: taskCode, status=overdue|due|current|no_history, limit 1-500, pageToken)
curl -s -H "Authorization: Bearer $TOKEN" \
  "$API/api/v1/fleet-intelligence/pm/compliance?fleetId=<fleet-id>&status=overdue"

# Create a calendar-based plan (oil change every 365 days)
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{
    "fleetId": "<fleet-id>",
    "taskCode": "OIL_CHANGE",
    "basis": "calendar",
    "intervalValue": 365,
    "appliesTo": {"models": ["Roadster"]},
    "startDate": "2026-01-01"
  }' \
  "$API/api/v1/fleet-intelligence/pm/plans"

# Edit the plan (interval to 180 days; fleetId is a query parameter; only intervalValue, appliesTo and startDate can change)
curl -s -X PUT -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"intervalValue": 180}' \
  "$API/api/v1/fleet-intelligence/pm/plans/<plan-id>?fleetId=<fleet-id>"

# Record a completion
curl -s -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  -d '{"fleetId":"<fleet-id>","vehicleId":"<vehicle-id>","completedDate":"2026-09-03"}' \
  "$API/api/v1/fleet-intelligence/pm/plans/<plan-id>/complete"
```

## Task codes

| Code | Purpose |
|---|---|
| `OIL_CHANGE` | Regular oil and filter change |
| `TIRE_ROTATION` | Tire rotation to balance wear |
| `BRAKE_INSPECTION` | Brake system inspection and service |
| `SCHEDULED_MAINTENANCE` | General maintenance per OEM schedule |
| `CABIN_FILTER` | Cabin air filter replacement |
| `HV_BATTERY_CHECK` | High-voltage battery inspection (electric/hybrid only) |

## Troubleshooting

| Symptom | Cause |
|---|---|
| `400 vehicleId is required` | Completion body is missing `vehicleId`. Both `vehicleId` and `completedDate` are required. |
| `400 completedDate must be YYYY-MM-DD and not in the future` | A future date, a full datetime, or a non-date string was sent. Send an ISO-8601 date only (`YYYY-MM-DD`), no later than today. |
| `403 Not authorized for the requested fleet scope` on create, edit or Mark done | You need `platform-admin`, or `fleet-operator` with this fleet in `custom:fleetIds`. |
| `409 Plan changed or has too many completions; reload and try again` | The plan has reached the 500-completion limit, or was modified concurrently. Reload before retrying. |
| `410 Gone` on the old `/pm/schedules` routes | The schedules model is retired. Use `/pm/plans` instead. |
| Plans panel says "Choose a fleet…" | "All fleets" is selected; plans need one fleet in the picker. |
| Vehicles read No service history right after a plan is created | Nothing has credited the task yet (service record, closed repair order or recorded completion), and a change reaches the status only after the next hourly health refresh. |
| `400 fleetId is required` | `PUT` needs `?fleetId=`; `POST …/complete` needs `fleetId` in the body. |

