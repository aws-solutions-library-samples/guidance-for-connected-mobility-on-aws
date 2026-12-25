# Runbook: bring a fault pattern's sample cars online for the quality agent

`deployment/scripts/pattern_sample_online.py` brings a small, ranked sample of a fault pattern's
affected cars and matched control cars online in the simulation, so the AVX quality agent's
investigation can ask them for their fault codes and software versions (AVX spec
`2026-11-10-quality-agent-sovd-reads` D10). It picks cars with the same rank rule AVX uses, so the
cars it brings online are the cars the investigation asks first.

What the cars answer comes from the simulation: an affected car's ECU memory is loaded from its
own open codes in ADP's fault record, a control car gets none, freeze frames are empty for the
pattern codes, and software versions are the simulator's.

## Prerequisites

- Staging credentials for the CMS account (the script reads ADP in `--adp-region`, default
  `us-east-1`, and CMS in `--region`, default `us-west-2`).
- A pattern group ID (16 lowercase hex digits) from `adp-<stage>-fault-patterns`.
- An Athena workgroup and S3 output location that can read ADP's `vehicle_identity`,
  `fleet_recall`, `fleet_health` and `engineering` databases. On staging:
  `--athena-workgroup cvx-staging-analytics` and
  `--athena-output s3://cvx-staging-athena-results-<account-id>-us-east-1/pattern-sample-online/`.
- Run from the repo root with the repo `.venv` (`.venv/bin/python`).
- Your own principal runs the Athena reads, so it needs Lake Formation `SELECT` on the ADP tables
  the queries name (`git grep -n 'FROM adp_' -- deployment/scripts/pattern_sample_plan.py`). On
  staging, `adp_staging_fleet_health.vehicle_fault_status_daily` took a temporary grant; revoke it
  when you're done.

## 1. Dry run (the default)

```bash
.venv/bin/python deployment/scripts/pattern_sample_online.py \
  --stage staging --pattern-id <16-hex> --affected 5 --controls 3 \
  --athena-workgroup <workgroup> --athena-output s3://<bucket>/<prefix>/
```

The dry run installs a guard that allows only reads and the script's own Athena queries, then
prints the plan:

- each car to bring online: VIN, role (`affected` or `control`), whether a certificate is minted,
  the codes loaded per ECU (affected cars only), and the agent start;
- skipped cars with a reason: `not_demo_fleet`, `not_onboard`, `no_model_manifest`,
  `no_location`, `missing_row`, `has_fault_state` (its row already holds a `faultState`, which the
  script never overwrites), `in_polling_campaign`; affected cars also `p0_code` (a stop-driving
  code is never loaded) and `non_encodable_code`; control cars also `control_has_open_code`;
  <!-- verify: git grep -n -E 'return "[a-z0-9_]+"$|"reason": "[a-z_]+"' -- deployment/scripts/pattern_sample_plan.py -->
- running agents, agents needed and the cap, and the manifest path.

Cars already online need nothing and don't count toward `--affected`/`--controls`; the dry run
doesn't list them.

The script refuses (exit 1, nothing written) when:

- `--affected` is over 10 or `--controls` over 5; <!-- verify: git grep -n -E 'want_(affected|controls) > ' -- deployment/scripts/pattern_sample_plan.py -->
- running agents plus agents needed would exceed 10; <!-- verify: git grep -n 'running_agents + agents_needed > ' -- deployment/scripts/pattern_sample_plan.py -->
- the pattern isn't in `adp-<stage>-fault-patterns` (`unknown_pattern`) or lists no affected cars
  (`no_affected_vins`).

Argument errors exit 2: a malformed `--pattern-id`, `--athena-workgroup` or `--athena-output`
missing for a dry run or `--apply`, `--apply` or `--cleanup` without `--account-id`, `--cleanup`
without `--manifest`, or credentials for a different account than `--account-id`.

## 2. Apply

Add `--apply --account-id <account-id>` to the dry-run command. The caller's STS account must
equal `--account-id`.

The script prints the manifest path before it writes anything, then for each car in order:

1. mints a certificate if the car has none;
2. affected cars only: writes `faultState` on the car's row in `cms-<stage>-storage-vehicles`,
   only if the row has no `faultState` yet;
3. starts the car's FWE agent: the script invokes `cms-<stage>-simulation-api` directly with
   `POST /api/simulation/agent/start`.

The manifest is `~/pattern-sample-<pattern>-<UTC yyyymmddTHHMMZ>.json` unless `--manifest` names
another path. It is created new (never overwritten) with mode 0600 and never under `/tmp`. Each
write is logged as `intent` before it and `done` after it, so cleanup can undo exactly what
happened, even after a crash. If apply fails partway, the script cleans up and prints the result.

The script writes no DTC history, campaign, fleet or roster row, and sends no command to a car.

## 3. Run the investigation

With the cars online, start the investigation from the CS portal's Diagnosis workbench (or AVX's
`POST /investigations`). The quality agent asks the online cars through CMS's
`POST /api/v1/fleet-intelligence/internal/diagnostic-reads` (see
[`services/fleet_intelligence/README.md`](../../services/fleet_intelligence/README.md)), and the
workbench lists them in "Cars asked".

## 4. Clean up

```bash
.venv/bin/python deployment/scripts/pattern_sample_online.py \
  --stage staging --pattern-id <16-hex> \
  --cleanup --manifest ~/pattern-sample-<pattern>-<yyyymmddTHHMMZ>.json \
  --account-id <account-id>
```

`--pattern-id` is required here too. Cleanup needs no Athena arguments. It undoes the manifest's
entries in reverse: stops each agent it started, removes only a `faultState` it wrote, and retires
only certificates this manifest minted whose certificate row still matches. It never retires a
car's certificate when stopping that car's agent failed. Re-running it is safe.

Keep the manifest until cleanup has finished.

## Troubleshooting

| Symptom | What to do |
|---|---|
| `REFUSED: credentials are for account …` | Use credentials for the account you pass in `--account-id` (`aws sts get-caller-identity`). |
| `{"status": "unknown_pattern", …}` | Check the ID against `adp-<stage>-fault-patterns`. |
| Refused with the agent count over the cap | Clean up an earlier run, or wait for other agents to stop. |
| A car you expected is skipped | Read its reason in the dry run. |
| A car is skipped with `has_fault_state` | Its row holds a `faultState` another tool wrote. Clear those faults the way they were set, then run the dry run again. |
| Apply stops with `ConditionalCheckFailedException` on a `faultState` write | Another tool wrote a `faultState` on that car after the plan was made. Apply has cleaned up its own writes; run the dry run again. |
| Cleanup can't find the manifest | Take the path the apply step printed before it started. |
