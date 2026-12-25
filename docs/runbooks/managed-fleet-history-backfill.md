# Managed-fleet history: the 90-day backfill

`deployment/scripts/backfill_managed_fleet_history.py` writes generated trips and safety events for the four
demo fleets' vehicles into CMS (`cms-<stage>-storage-trips`, `cms-<stage>-storage-safety-events`) for the 90
days before its run date, so fleet-scale screens and ADP have recent history. Spec: ADP
`.kiro/specs/2026-10-04-cms-adp-convergence-stage2/` § D7 and D8.

It is a **demo stand-in for a fleet's real feeds**: a real fleet's own systems would have recorded this
history. What a customer copies is the flow to ADP and the coverage records
([features § CMS → ADP history](../features.md#cms--adp-history-stage-2)).

In staging it ran once, in four chunks, between 2026-10-12 and 2026-10-18. The same script, with
`--mode topup`, is the daily top-up Lambda that keeps that history current:
[deployment-reference.md § Managed-fleet history top-up](../deployment-reference.md#managed-fleet-history-top-up-cms-stage-managed-history-topup).

## What a run writes

- One fleet per run (`--fleet`). For each vehicle in service on the run date, a `backfill` coverage record
  in `cms-<stage>-storage-record-coverage` **first**, then that range's trips and safety events, then a
  count-back. If anything fails, the vehicle's coverage is undone, so ADP never sees a covered day without
  its rows.
- Trips follow the fleet type's duty cycle (`deployment/config/duty_cycle.yaml`, shared with ADP's
  generators) on routes sampled from the route library. Delivery, field-service and city trips carry the
  vehicle's assigned driver; rental trips carry none and fall inside the vehicle's ADP bookings.
- Skipped: vehicles not yet in service on the run date, and days another coverage interval already holds
  (a `live` one, or another writer's).
- Trip and event ids are hashes of the vehicle, start time, ordinal and writer version, so a re-run of the
  same chunk writes 0 new rows, and re-running a run that was cut off part-way finishes it.

No fleet, vehicle, certificate, IoT, charging, fault or service rows are written.

## Before the first run

- **The route library.** Built once by `deployment/scripts/build_route_library.py`; its digest is
  `digest` in `deployment/config/route_library/manifest.json`. Download the artefact from where it was
  uploaded (staging: `route-library/v1.0/<digest>/route_library.json.gz` in the library bucket). The
  script stops on a file whose digest differs.
- **CMS read paths.** The backfill multiplies `trips` and `safety-events`. The screens' routes that scanned
  those tables were made fleet-scoped first (spec § D12); a deployment without those fixes slows past
  API Gateway's 29-second limit.
- **Rental only.** The fleet's bookings must exist in ADP (`adp_<stage>_fleet_rebalance.booking_requests`,
  FI stage E), and the caller needs Athena on workgroup `cms-<stage>-analytics` and read access to that
  table. If the bookings can't be read, the run refuses and writes nothing. A day whose bookings are
  missing or still pending is not written (the report counts it as unsettled), so a run against an empty
  bookings table exits 0 having written no rental trips: check the totals.

## Run it

From the repository root, with `deployment/.venv` active. Dry run first (reads only; prints the plan as
JSON). The library goes in a directory only you can write (`mktemp -d` makes one, mode 0700), not a
fixed `/tmp` path another user of the host could replace:

```bash
WORK=$(mktemp -d)
aws s3 cp s3://<library-bucket>/route-library/v1.0/<digest>/route_library.json.gz "$WORK/route_library.json.gz"
DIGEST=$(python3 -c 'import json; print(json.load(open("deployment/config/route_library/manifest.json"))["digest"])')

python deployment/scripts/backfill_managed_fleet_history.py --fleet demo-city-public \
  --route-library "$WORK/route_library.json.gz" --route-library-digest "$DIGEST"

python deployment/scripts/backfill_managed_fleet_history.py --fleet demo-city-public \
  --route-library "$WORK/route_library.json.gz" --route-library-digest "$DIGEST" \
  --apply --account-id <account-id>
```

| Flag | Meaning |
|---|---|
| `--fleet` | the fleet slug; required (one fleet per run) |
| `--mode` | `backfill` (default) or `topup` |
| `--run-date` | the run date `B`, a UTC date (default today); the window is `[B − window, B)` |
| `--window-days` | default 90 |
| `--route-library`, `--route-library-digest` | the local library file and its expected digest (both required) |
| `--apply` | write; without it, a dry run |
| `--account-id` | required with `--apply`; must equal the caller's account |
| `--stage` | `staging` only |
| `--region` | default `us-west-2` |

<!-- verify: grep -n "p.add_argument('--" deployment/scripts/backfill_managed_fleet_history.py -->

Exit codes: 0 done (or a dry run); 1 a vehicle failed (the others are written; re-run to finish), which
includes a vehicle the top-up refuses because it has an open backfill interval (a re-run fails it again
until that interval is closed); 2 refused before writing anything (no `--fleet`, wrong stage or account,
unreadable bookings for rental). Two errors stop the run with exit 1 instead: a route library whose
digest doesn't match (`ValueError`, before anything is written), and a sampled route that doesn't belong
to the vehicle's own location and metro (`RouteMismatch`, which leaves the later vehicles unwritten).
<!-- verify: grep -n 'def main' -A2 deployment/scripts/backfill_managed_fleet_history.py; grep -n 'raise Refused(\|except RouteMismatch' deployment/scripts/backfill_managed_fleet_history.py; grep -n 'raise ValueError' deployment/scripts/_lib/route_library.py -->

## Chunks and the latency gate

Run one fleet at a time, smallest first: `demo-city-public` (150 vehicles), `demo-field-service` (300),
`demo-lastmile-delivery` (800), then `demo-rental-carshare` (3,000).
<!-- verify: cut -f2 platform-foundation/source/data-products/cohort-vins-demo-fleets-stage1.txt | sort | uniq -c  (ADP repo) -->

After each chunk, before the next:

1. The trips written equal the dry run's plan, and a re-run of the same command writes 0.
2. **Latency gate.** Time every screen route that reads `trips` or `safety-events` (the register in ADP
   spec `research.md` § 7: the dashboard, the trip list fleet-wide and by driver, the trip count, safety
   alerts and scoped safety events) as each fleet's operator. **Stop if any route's p95 passes 3 seconds.**
   <!-- verify: grep -n 'Stop if any route passes' .kiro/specs/2026-10-04-cms-adp-convergence-stage2/spec.md  (ADP repo, § D7: 3 s); p95: grep -n '| Row | Route, caller | n | p50 ms | p95 ms |' .kiro/specs/2026-10-04-cms-adp-convergence-stage2/decisions.md (how the gate was measured) -->
3. In ADP, after the next 15-minute MERGE, `adp_<stage>_fleet_ops.trips` returns the chunk's trips with
   `provenance = 'cms'`, and `fleet_ops.daily_usage` reads `cms` on covered days and `generated` outside.
4. The ingest transformer's dead-letter queue is empty, and the MERGE job's runs stay under 6 minutes (its
   timeout is 10). If they don't, stop.
   <!-- verify: grep -n 'MERGE runs at most 6 minutes' .kiro/specs/2026-10-04-cms-adp-convergence-stage2/spec.md; grep -n 'timeout=10' platform-foundation/stacks/optional/cms_ingest_stack.py  (both ADP repo) -->

The delivery and rental chunks each write hundreds of thousands of trips.
Keep the machine awake for the run (`caffeinate -i` on macOS); a run cut off by sleep or a restart is
finished by running the same command again.
