# Live tier: the roster script

`deployment/scripts/live_tier_roster.py` chooses which simulated managed vehicles form the live tier, and
adds and removes them. Adding a vehicle opens its `live` coverage interval. The tier runs FleetWise
only, so a car must already have a FleetWise certificate; the roster mints certificates only in
`mqtt_direct` mode, which it doesn't use while `planner.FWE_LIVE_DRIVES_ENABLED` is True. Removing it closes the interval, writes a closing depot session on the last live day when an EV's
planned charge is below its target or that day's depot session starts after it, retires the certificate if the roster minted it, and deletes its roster
row. While FleetWise drives are on (they are), removal keeps every certificate (it prints
`FWE drives on; certificate kept`), because the FleetWise-only tier can't mint a replacement.

This page covers the roster script and the operator actions around it: stepping up or down, pausing the
tier, and what to do when the dispatcher misses a day. The tier's current size and cost are in
[features § CMS → ADP history](../features.md#cms--adp-history-stage-2); its planner, dispatcher and
schedules are in [deployment-reference.md § Live tier](../deployment-reference.md#live-tier-cms-stage-live-tier-schedules).

## Run it

Dry run (reads only, writes nothing):

```bash
python deployment/scripts/live_tier_roster.py --size 25
```

It prints each fleet's planned vehicles and modes. It exits 1 when a fleet would be short, so use it as the
size check before `--apply`.

Every run, dry or `--apply`, reads open do-not-drive recalls once (eligibility check A2c below): one Athena
query in `us-east-1` through the Fleet Intelligence workgroup (`cms-<stage>-analytics`) on ADP
`adp_<stage>_fleet_recall.recall_vehicle_status` joined with `recall_campaigns_received`, the source the
recall agent cites. The caller needs Athena on that workgroup and read access to both tables. The dry run's
guard admits exactly this query and the booked-share query.

Apply:

```bash
python deployment/scripts/live_tier_roster.py --size 25 --apply --account-id <account-id>
```

- `--account-id` is required with `--apply`. The script compares it with the caller's account and exits 2 if
  they differ.
- `--size` is 25. `SIZE_SPLIT` in the script still holds 50, 100 and 200, but `--size` above 25
  (`MAX_APPROVED_SIZE`) is refused with exit 2 before any AWS call (see Stepping up). The rental fleet
  is out of step 1 (`RENTAL_IN_STEP1 = False`), so at 25 it adds the delivery, field-service and city
  fleets only (`SIZE_SPLIT[25]` gives them 7, 6 and 5).
  Since 2026-11-02 all 18 roster vehicles are `mode fwe`, and no live-tier MQTT-direct workers run.
  The script puts a car in `fwe` mode while `planner.FWE_LIVE_DRIVES_ENABLED` is True (it is) and
  skips a car without a FleetWise certificate, a covering RUNNING campaign or a snapshot odometer
  (reasons below). How the day's drives share the 10 agent slots: [deployment-reference.md § Live tier](../deployment-reference.md#live-tier-cms-stage-live-tier-schedules).
  <!-- verify: aws dynamodb query --region us-west-2 --table-name cms-staging-storage-live-plan --key-condition-expression 'planDate = :r' --expression-attribute-values '{":r":{"S":"roster"}}' --output json | jq -r '.Items[].mode.S' | sort | uniq -c; grep -n '^FWE_LIVE_DRIVES_ENABLED\|^CLUSTER_FWE_SLOTS' services/simulation/live_tier/planner.py -->
- Each fleet prints `fleet: k/n (added, minted, removed, refused)`. `--apply` exits 1 only when something failed
  in this run. A short fleet is printed, not failed.

### Who may run `--apply`

After Fix B1, `LivePlanTable` carries a resource policy that denies writes to all principals except IAM
users (`iam::*/user/*`), SSO roles (`sso.amazonaws.com/*`), and the planner / dispatcher Lambda roles.
**An assumed role — including `role/Admin` or any role obtained via `sts:AssumeRole` — is denied.** If
`--apply` runs under a denied principal it will error mid-removal; a removal that stops after the interval
close leaves the vehicle's certificate in place and its roster row intact. Re-run under an IAM user or
SSO identity to complete it.

## Removing a vehicle

`--remove VEHICLE_ID` (repeatable) takes the vehicle out **on that run only**. The ranking is fixed, so the next
run without `--remove` adds the vehicle back if it still ranks inside its fleet's size, with its kept certificate and
a new interval. To keep a vehicle out:

- pass `--remove VEHICLE_ID` on every roster run, or
- lower `--size`.

The dry run applies `--remove` the same way, so you can preview the result. A permanent exclusion list is a
recorded follow-on, not built.

## Lines that need an operator

- `[!] <vid>: has a certificate the roster cannot prove it minted ...`. The vehicle has a certificate, and the
  roster has no record that the certificate is its own. This happens when a run stopped between the
  key-delivery writer issuing a certificate and the roster recording its id, or when another writer minted
  one after a failed attempt. The roster keeps that certificate, never tags it `cms:tier=live`, and never
  retires it; removal prints `certificate kept` for it. If you know the roster minted it, retiring it is a
  manual credentials teardown outside this script.
- `[!] <vid>: its live interval closed on <date> (a removal stopped part-way); finishing the removal`. An earlier
  removal stopped after closing the interval. This run finishes it: the closing session (if any) and the
  certificate retirement (only if the roster minted it, and not while FleetWise drives are on), then the row.
- `[!] <vid> refused: <reason>`. The vehicle couldn't join (for example no `locationId`, or the key-delivery
  writer refused it). Nothing of it is left behind, and the next ranked vehicle takes the slot.
- `[!] <vid> skipped: <reason>`. The vehicle failed the eligibility check and was not added (or was removed from
  the roster if it was already live). The next ranked vehicle takes the slot. Reasons:
  - `FWE vehicle; FWE drives are off, so ADP keeps generating its history` — only while
    `planner.FWE_LIVE_DRIVES_ENABLED` is False (it is True). The vehicle is skipped until the flag is turned on.
  - `no FWE certificate for <vid> (live tier is FWE-only)` — the car has no FleetWise certificate.
    <!-- verify: grep -n "no FWE certificate for" deployment/scripts/live_tier_roster.py -->
  - `no running campaign covers <vin> (vehicle, fleet, or all target required)` — no RUNNING campaign
    targets the car's VIN, its fleet or `all`. `deployment/scripts/live_vehicle_campaign.py` writes rows
    only for cars already live on the roster, so a car not yet added needs another covering campaign.
    The certificate check runs just before this one, so a car skipped here has a certificate. In a staging
    dry run of removing one delivery car on 2026-11-06, the five candidate cars that reached this check
    were skipped here and the other candidates had no certificate or an earlier skip reason (a P0 code, a
    recall or a grounding), so the removed car wasn't replaced and the fleet ran one short (`6/7 [!] short`).
    <!-- verify: grep -n "return f'active P0\|return f'open grounding\|return f'open do-not-drive\|no FWE certificate for {vid}\|no running campaign covers {vin}" deployment/scripts/live_tier_roster.py (the check order); the dry run's skip counts: .kiro/specs/2026-10-22-vehicle-data-consistency/g9/roster-dry-1106-delivery-skips.log.txt -->
  - `no snapshot odometer for <vid> (...)` — the car has no odometer in
    `cms-<stage>-storage-vehicle-snapshot`. The planner would then give its drives no start odometer, and
    the simulator would start from the vehicle record's `mileage`, or 50,000 mi if that is missing. Wait
    for the next 07:30 UTC snapshot run.
    <!-- verify: grep -n -A3 'A5: no FWE car without a snapshot odometer' deployment/scripts/live_tier_roster.py; grep -n "vehicle.get('mileage', 50000)" services/simulation/realtime_telemetry_simulator.py -->
  - `active P0 code(s) <codes>` — one or more P0 (stop-driving) DTC codes are ACTIVE in
    `cms-{stage}-storage-dtc-history`. The vehicle is ineligible until the codes are cleared.
  - `stored P0 fault(s) <codes> in faultState (not yet reported to dtc-history)` — the vehicle item in
    `cms-{stage}-storage-vehicles` holds a P0 code in `faultState.ecus.<ecu>.dtcs` (set by
    `PUT /api/simulation/vehicle/{id}/faults`). A FleetWise car only gets the dtc-history row ~1-2 min after
    its agent task starts, so between drives or while its agent is down the fault is visible only here.
    The vehicle is ineligible until the fault is removed (`PUT /faults` with an empty list). See
    `issues/2026-10-30-uds-dtc-path/`.
  - `open grounding <actionId>` — the vehicle has an open grounding row in
    `cms-{stage}-storage-vehicle-groundings` (`openFleetId` present, or no `returnedAt`: the dispatcher's
    rule). The vehicle is ineligible until returned to service.
  - `open do-not-drive recall <campaign>[, <campaign>]` — an unremedied recall whose campaign is
    do-not-drive is open on the vehicle's VIN. A campaign whose do-not-drive flag is NULL is listed as
    `<campaign> (do-not-drive flag unreadable)` and keeps the vehicle out too. The vehicle is ineligible
    until the remedy is recorded in ADP.
- `[!] do-not-drive recalls could not be read: <ErrorType>: <message>`. The recall query failed (Athena
  or Lake Formation access, the query FAILED, no result in 120 s, or an unexpected result shape). The
  earlier checks still run, so a vehicle that is FWE-off, has an ACTIVE P0 code or a stored P0 fault, or is
  grounded still gets its skip reason, and a live one is still removed. Every vehicle that passes those checks then
  fails as below: no vehicle is added and those live vehicles keep their slot, so a recalled live
  vehicle stays live. The dry run and `--apply` both exit 1. Fix the access and re-run.
- `[!] <vid>: eligibility check failed: <ErrorType>: <message>`. A DTC history or groundings read failed, the
  vehicles read failed (`RuntimeError: vehicles table unreadable for <vid>: ...`, the stored-fault check),
  the do-not-drive recall read failed (above), or the vehicle has no VIN (`no VIN, so its do-not-drive
  recalls cannot be checked`).
  **For a new or resumed provisioning vehicle**: the add is not attempted; the run exits 1. Fix the
  cause (the DynamoDB read, the recall read, or the vehicle's missing VIN) and re-run.
  **For a vehicle already live**: the vehicle keeps its slot this run
  (fail-safe). The check is retried on the next run. Note: if the `cms-{stage}-storage-vehicle-groundings`
  table does not exist in the stage, every add attempt fails closed with this error.
- `[!] <vid>: <error>`. The add or removal failed. The vehicle keeps its slot and the next run resumes it.

## Eligibility and already-live vehicles (A3)

The same eligibility rule that gates new additions is re-evaluated for every vehicle the ranking walk
reaches that is already live. A vehicle on the roster that has since developed an ACTIVE P0 DTC code
(or a stored P0 fault in `faultState`),
an open grounding, an open do-not-drive recall, fails one of the FleetWise checks above, or has `mode=fwe` while `FWE_LIVE_DRIVES_ENABLED` is False
is **not kept** on the
next roster run: it is skipped (printed as `[!] skipped:`), the removal loop closes its interval and
retires its certificate (only if the roster minted it, and never while FleetWise drives are on), and the next ranked vehicle takes the slot.
This means a safety event discovered after a vehicle was added causes automatic roster removal without
operator intervention. Note: if the FWE flag were turned off, every live `mode=fwe` vehicle (today all 18)
would be removed on the next `--apply`.

## Between roster runs: the dispatcher skips grounded vehicles

A grounding opened after the roster ran takes effect at the vehicle's next due drive, not at the next roster
run. Just before it claims a due drive, the dispatcher reads the vehicle's groundings (one consistent Query
per vehicle per run, the same open rule as A2b). A grounded vehicle's drive goes `SKIPPED` with
`markReason` `vehicle grounded: open grounding <actionId>`; it counts in the `CMS/LiveTier` `Grounded` metric,
not in `Failed`, and the dispatcher logs a `liveTierItemGrounded` line. Its day's depot session is then skipped
too (a planned drive did not run). If the groundings read fails, the drive is deferred (`Deferred`,
`liveTierGroundingReadError` in the log) and never started unchecked; the 30-minute miss rule ends it as
`MISSED` if the read keeps failing, which the PlannedNotStarted alarm reports. The planner still plans a
grounded vehicle's day, and a drive already running when the grounding opens finishes. Run the roster to take
a grounded vehicle out of the tier.

## Stepping up

Not an approved operation today. On 2026-10-22 the user kept the tier at step 1 and descoped steps 50, 100
and 200 (ADP spec `2026-10-04-cms-adp-convergence-stage2`, tasks 8.1–8.3). The script refuses
`--size 50|100|200` (`MAX_APPROVED_SIZE = 25`): a larger tier is a new decision for the user, made by
changing that constant, not a planned step. That spec's gate
(§ D11: 7 days at the current size, a gate report, the user's go) is where such a decision would start.
<!-- verify: grep -n '^MAX_APPROVED_SIZE = \|is not approved' deployment/scripts/live_tier_roster.py -->

## Stepping down

Run the roster at the smaller size, dry run first. Each fleet keeps its first ranked vehicles (each
step's vehicles are inside the next step's), and the rest are removed as in [Removing a vehicle](#removing-a-vehicle): the interval
closes at `--date` (so the vehicle's last live day is the day before; `--date` defaults to today's local
date, so pass the UTC date when the two differ), an EV whose planned charge is below its target, or whose last live day's
depot session starts on `--date` (after the evening peak, unpriced by ADP), gets a closing depot session
on the last live day, a certificate the roster minted is retired (not while FleetWise drives are on), and the roster row goes. When the last
live day's depot session started on `--date`, the closing session carries that night's charge (from the
session's start SoC); re-adding the vehicle on that same `--date` (a plain run after `--remove`, or
`--resume` on the pause date) then has ADP price that night twice (CMS issue
`2026-11-02-depot-charging-at-peak`, report fix 5; accepted by the user 2026-11-05, so no guard refuses it). From that
day the vehicle is no longer live, and the next 05:00 UTC top-up writes its history for those days (it
re-plans the 7 days before its run date and skips only days another coverage interval already holds;
deployment-reference.md § Managed-fleet history top-up).

At step 1 there is no smaller size: 25 is the script's lowest `--size`, and `--remove` passes the slot to
the next ranked vehicle. Taking the whole tier out is a pause ([Pausing the live tier](#pausing-the-live-tier)).

## Pausing the live tier

A pause longer than a day has to close the vehicles' `live` intervals. Turning the schedules off does
not: the intervals stay open, so coverage still says CMS for those days, and ADP reads days with no CMS
rows as no usage. Those vehicles then lose that usage from every count that reads `fleet_ops`.

`--pause` takes every vehicle out and adds none. Dry run first:

```bash
python deployment/scripts/live_tier_roster.py --pause --date <YYYY-MM-DD>
python deployment/scripts/live_tier_roster.py --pause --date <YYYY-MM-DD> --apply --account-id <account-id>
```

- The dry run lists every roster vehicle the pause would remove and writes nothing. It exits 1 if a
  `live` interval holds a day from `--date` and the pause would not close it: one on a vehicle with no
  roster row, or one that already ends after `--date` (a removal that stopped part-way on a later date;
  pause from that end date instead). Close any other one by hand before the pause. If one is left,
  `--apply` still removes every roster vehicle but exits 1, on this run and every re-run, until that
  interval is closed; `--resume` still works, since it checks roster rows, not intervals. Record those
  days as not paused.
- A pause whose `--date` is on or before a roster vehicle's `addedAt` is refused (exit 2) before
  anything is written: that vehicle has no live day before `--date`, and an interval can't end on its
  first day. Pause from a later date.
- `--apply` first marks the tier paused (`planDate=roster-meta`, `sk=#paused` in
  `cms-<stage>-storage-live-plan`), then removes every roster row, `provisioning` ones included, as in
  [Removing a vehicle](#removing-a-vehicle): the interval closes at `--date`, so the last live day is the
  day before; an EV whose planned charge is below its target, or whose last live day's depot session starts
  on `--date`, gets a closing depot session; a certificate
  the roster minted is retired (not while FleetWise drives are on); the row goes. `--date` defaults to today's local date, so pass the UTC
  date. Then it checks every demo-fleet vehicle again and prints each `live` interval still holding a day
  from `--date`. It exits 1 if a removal failed or any interval still holds a day from `--date`.
- From `--date` the planner plans none of these vehicles and the dispatcher skips their pending items
  (`no open live interval`); both read coverage, not the marker. A drive already running finishes. The
  05:00 UTC top-up then writes their history for the paused days.
- While the marker exists, every other run (dry or `--apply`) is refused with exit 2:
  `REFUSED: the live tier is paused from <date> ...`. So a pause that stopped part-way can't be refilled
  by an ordinary run. Finish it by running the same `--pause --apply` with the same `--date`; a
  different `--date` is refused. A run reads the marker once, at its start, so don't run the roster
  while a pause is running. If one did, and it added a vehicle on or after the pause date, no command
  can finish that pause: the refusal says so. Delete the marker by hand, then pause from a later date.

To end the pause, dry run then apply:

```bash
python deployment/scripts/live_tier_roster.py --resume --size 25 --date <YYYY-MM-DD>
python deployment/scripts/live_tier_roster.py --resume --size 25 --date <YYYY-MM-DD> --apply --account-id <account-id>
```

`--resume` is refused (exit 2) when the tier isn't paused, when roster rows remain (finish the pause
first), or when `--date` is before the pause date. Otherwise `--apply` clears the marker and runs the
ordinary add path: the ranked vehicles come back (each must still pass the eligibility check) with their
kept certificates and new `live` intervals from `--date`. The days between the pause date and the resume date
stay outside the tier. If an add fails, the marker is already gone, so an ordinary run finishes it.
<!-- verify: grep -n "def _run_pause\|_PAUSE_KEY = \|def _pause_refusal\|is unfinished\|is before the pause date\|would leave no live day" deployment/scripts/live_tier_roster.py -->

For a stop of a day or less, turning the schedules off and on again (deployment-reference.md § Live tier) is
enough. That day's usage reads low for the live vehicles.

## When the dispatcher misses a day

What fires (all to `cms-<stage>-simulation-alarms`):

| Alarm | Means |
|---|---|
| `cms-<stage>-lt-planned-not-started` | a drive was not started within 30 minutes of its planned start |
| `cms-<stage>-lt-failed` | the dispatcher's `Failed` count was nonzero: a start or a depot-session write failed (the item reads `FAILED`), a heal or item error (log keys `liveTierHealError`, `liveTierItemError`), or an agent stop was not confirmed. In the stop case the item stays `DONE`, the dispatcher log has `{"liveTierStopError": "<sk>", "error": "AgentStopFailed", "status": <http>}`, and every 5-minute tick retries the stop until ECS confirms it (503 = an ECS error: an outage clears by itself, an IAM `AccessDenied` does not; the cause is in the same log, `agent task lookup failed for ...` or `stop_task failed for ...`; a lasting 404 "Unknown vehicle" does not clear either). The alarm returns to OK when the item's plan date is no longer today or yesterday, whether or not the agent stopped. While it retries, the car's agent may still be running: list fwe-agent tasks for its VIN. CMS issue `issues/2026-11-07-orphan-live-tier-agents-hold-cap/` |
| `cms-<stage>-lt-dispatcher-errors`, `-lt-planner-errors` | the Lambda raised |
| `cms-<stage>-lt-dispatcher-heartbeat`, `-lt-planner-heartbeat` | no dispatcher run in 15 minutes, or no planner run in a day (created only while the schedules are on) |
| `cms-<stage>-lt-scheduler-target-error`, `-lt-scheduler-dropped-invocation` | EventBridge Scheduler could not invoke a target |

Three more, `-lt-plan-errors`, `-lt-bookings-read-errors` and `-lt-drift`, report problems inside a planner run.

<!-- verify: grep -n 'f"{prefix}-lt-' deployment/stacks/simulation_stack.py -->

What happens to the data: the dispatcher reads only today's and yesterday's plan, and a drive not started
within 30 minutes of its planned start is marked `MISSED` (reason `not started within 30 minutes of its
planned start`) and never retried. The vehicle's day's depot session is then skipped too. Its `live`
interval still covers the day, so ADP reads what CMS recorded, possibly nothing, as that day's usage.
<!-- verify: grep -n 'DRIVE_START_WINDOW_S: int\|def _today_yesterday\|any(not _drive_ran' services/simulation/live_tier/planner.py services/simulation/live_tier/dispatcher.py -->

What to do:

1. Fix the cause first: the alarm, then the function's log (`/aws/lambda/cms-<stage>-live-tier-dispatcher`
   or `-planner`). If the schedules were off, turn them on (deployment-reference.md § Live tier).
2. If the planner missed its 05:30 UTC run and the day is still going, plan the day by hand with the
   payload its schedule sends. Re-planning a day writes the same items and never overwrites one the
   dispatcher has moved. Drives whose start is more than 30 minutes past become `MISSED` on the next
   dispatcher run; later ones run. (Not yet exercised live.) The response is the run's counts; write it
   to a directory only you can read and write (`mktemp -d` makes one, mode 0700), not a fixed `/tmp`
   path another user of the host could read or replace.

   ```bash
   OUT=$(mktemp -d)
   aws lambda invoke --region us-west-2 --function-name cms-staging-live-tier-planner \
     --cli-binary-format raw-in-base64-out \
     --payload '{"source":"cms.live-tier.scheduler","action":"plan","scheduledTime":"<YYYY-MM-DD>T05:30:00Z"}' \
     "$OUT/planner-out.json"
   ```

3. A day that has passed can't be run again. Report it on its own row in the next gate or health report
   with the items' `MISSED` reasons, so it isn't read as completion.
4. If the tier will stay down for more than a day, it is a pause (above).

## Cost

`deployment/scripts/live_tier_cost_meter.py` prices a period of the tier read-only (task-hours, host-hours,
IoT messages, secrets, DynamoDB writes at list prices) and checks the run rate against the step's ceiling;
`--period-start` must be no more than 13 days ago.
<!-- verify: grep -n 'timedelta(days=13)\|^CEILING_USD' deployment/scripts/live_tier_cost_meter.py -->

```bash
PYTHONPATH=services:deployment/scripts python deployment/scripts/live_tier_cost_meter.py \
  --stage staging --period-start <YYYY-MM-DD> --period-end <YYYY-MM-DD> --step 25
```

It exits 3 when its Cost Explorer cross-check of Fargate fails: Cost Explorer shows $0 tagged Fargate while
the meter counts some (`cms:tier` not active as a cost-allocation tag), or Cost Explorer's is well above the
meter's. The FleetWise-only tier runs no Fargate (the meter shows $0), so that check passes trivially and an
inactive tag shows only as the printed `NOTE: tag-filtered total is $0.00` line (2026-11-03..11-08 run, exit 0).
The current run rate is in the README.
<!-- verify: grep -n -B2 'return 3' deployment/scripts/live_tier_cost_meter.py; .kiro/specs/2026-10-22-vehicle-data-consistency/g9/cost-meter-1103-1109.log.txt -->
