# Command Center service

Backend for the Connected Services portal's Command Center screen: a refresher that computes ten
tiles every 5 minutes and a read-only route, `GET /api/v1/command-center`, that serves them.
Design, tile list, thresholds and scoping: [docs/architecture/command-center.md](../../docs/architecture/command-center.md).
Spec: `.kiro/specs/2026-12-11-command-center/spec.md`.

Tier 1 deterministic code: fixed rules over stored data, no model in any path.

## Layout

| Path | What it is |
|---|---|
| `refresh.py` | Refresher Lambda handler. Runs every provider, publishes one snapshot generation, emits EMF metrics |
| `api.py` | Route Lambda handler. One `GetItem` and chunked `BatchGetItem`, no Scan |
| `contract.py` | Tile ids, states, the figures shape, combine and staleness rules |
| `thresholds.py` | Loads and validates the thresholds document, computes states, renders tiles |
| `scoping.py` | Caller groups to scopes (`all` or fleet ids) |
| `snapshot.py` | Snapshot store in the dashboard metrics cache table (manifest written last) |
| `registry.py` | The ten providers, tile links and "Managed in" text |
| `providers/` | One module per live tile, plus `not_connected.py` for Service, Build and Order |
| `_shared/` | Byte-equal copies of readers from main_api and Fleet Intelligence (see below) |
| `command_center_thresholds.json` | Bundled copy of `deployment/config/command_center_thresholds.json` |
| `tools/copy_readers.py` | Writes or checks the `_shared/` copies |
| `tools/state_report.py` | Read-only report of recorded tile states from CloudWatch |
| `tests/` | Unit tests, plus the opt-in `live_check.py` |

<!-- verify: ls services/command_center services/command_center/providers services/command_center/tools -->

## Environment

Refresher: `VEHICLES_TABLE_NAME`, `CRITICAL_EVENTS_TABLE_NAME`, `VEHICLE_CAMPAIGN_STATUS_TABLE`,
`CAMPAIGNS_TABLE_NAME`, `DASHBOARD_METRICS_CACHE_TABLE`, `ADP_REGION`, `ATHENA_OUTPUT_LOC`,
`DEPLOYMENT_STAGE`, `OTA_CAMPAIGNS_TABLE`, `OTA_VEHICLE_STATUS_TABLE`, `OTA_STALL_MS`,
`OTA_DEFAULT_MAX_FAILURE_RATE`, `OTA_DEFAULT_MIN_TERMINAL`.

API: `DASHBOARD_METRICS_CACHE_TABLE`, `DEPLOYMENT_STAGE`.

<!-- verify: grep -n -A26 'self, "CommandCenterRefreshFunction"' deployment/stacks/ui_stack.py | grep -o '"[A-Z_]*":'; grep -n -A12 'self, "CommandCenterApiFunction"' deployment/stacks/ui_stack.py | grep -o '"[A-Z_]*":'   # expect 13 keys, then 2 -->

The stack sets all of them (`deployment/stacks/ui_stack.py`). Leaving `OTA_CAMPAIGNS_TABLE` unset
makes the OTA tile `not_connected`. The OTA stall window and fallback failure thresholds come from
the OTA status job's own settings (`ota_stack.STATUS_TUNING`).

The thresholds are not an environment variable; the Lambdas read the bundled JSON file.
`COMMAND_CENTER_THRESHOLDS_JSON` overrides it when set, for tests and local runs.

## Tests

From the repository root, with the repository's `.venv`:

```bash
.venv/bin/python -m pytest services/command_center/tests -q
cd deployment && .venv/bin/python -m pytest stacks/tests/test_ui_stack_command_center.py -q
```

The suite includes byte-equality checks for the `_shared/` copies and the bundled thresholds file,
a registry test (exactly the ten tile ids), and a no-sample-data test (an AST check that no provider
sets a constant headline).

## Copied readers

The asset root is `services/command_center`, so readers from other packages are copied into
`_shared/`: main_api's `connection_status.py`, and Fleet Intelligence's `lifecycle_cache.py`,
`recall_source.py`, `maker.py`, `_auth.py` and `adp_rollup.py`. The tile and the owning screen use
the same rule because they run the same file.
<!-- verify: grep -n -A8 '^SOURCES = ' services/command_center/tools/copy_readers.py -->

After editing any source file, refresh the copies:

```bash
python services/command_center/tools/copy_readers.py           # write the copies
python services/command_center/tools/copy_readers.py --check   # exit 1 if any copy differs
```

Synth runs `--check` and fails on a stale copy.

## Changing a threshold

Edit `deployment/config/command_center_thresholds.json`, copy it to
`services/command_center/command_center_thresholds.json`, run the tests, and deploy the UI stack.
Synth fails if the document is invalid or the two copies differ. Details in
[docs/architecture/command-center.md § Changing a threshold](../../docs/architecture/command-center.md#changing-a-threshold).

## State report

Prints, per tile, the number of runs, the share of runs in each state, the headline's min, median
and max, and the number of state changes, from the `TileStateCode` and `TileHeadline` metrics.
Read-only (`cloudwatch:GetMetricData`).

```bash
.venv/bin/python services/command_center/tools/state_report.py --stage staging --days 7
```

Options: `--stage` (required), `--days` (default 7), `--region` (default `us-west-2`).
<!-- verify: grep -n 'add_argument' services/command_center/tools/state_report.py -->

The report is the input to the threshold review. An interim review on 2.9 days of staging states
(2026-12-15) kept every threshold; only Safety had enough state changes to judge. A 7-day re-read is
due on or after 2026-12-19.
<!-- verify: grep -n '2026-12-15 16:50Z' .kiro/specs/2026-12-11-command-center/decisions.md -->

## Live check

Opt-in, read-only check against a deployed stage. It does nothing unless `LIVE_TESTS=1`.

```bash
LIVE_TESTS=1 .venv/bin/python services/command_center/tests/live_check.py --stage staging
```

`--stage` accepts only `staging`. It needs operator AWS credentials that can read the stage's
stacks, tables, FI caches, logs and metrics, the demo-user password secret, and run IAM policy
simulations. It signs in as two demo users and checks:

- ten tiles, each live tile fresh;
- each live tile's headline against the owning screen's route (Connectivity, Data collection,
  Quality, Safety, OTA) or the FI cache (Recall, Warranty). Safety leaves geofence episodes out of
  the headline and "Open now" and compares them with the "Geofence" line, as the tile counts them;
- a fleet-scoped user gets Quality `not_in_role`;
- latency: client p95 ≤ 600 ms and API Lambda p95 ≤ 250 ms over 50 calls;
- IAM: the API role can't read a non-Command Center key, the refresher role's OTA reads are limited
  to the provider's projection, and the refresher logs have no `AccessDenied`.

<!-- verify: grep -n 'LATENCY_CALLS = \|CLIENT_P95_MS = \|LAMBDA_P95_MS = ' services/command_center/tests/live_check.py; grep -n 'add_argument' services/command_center/tests/live_check.py -->

Each run appends one line to `.kiro/specs/2026-12-11-command-center/run/live_check_record.jsonl`
(no tokens, ARNs or account ids). With `LIVE_TESTS=1`, exit 0 means every check passed, 3 means no failure but at least
one skip, 1 means a failure. A skip is not a pass: Safety parity skips when there are no episodes in
the last 24 hours, and OTA parity skips when there are no OTA campaigns.

`CC_LIVE_OVERRIDE=<route>:<file.json>` replaces one route's response with a file, to prove a parity
check fails (mutation testing only). `<route>` is one of `connectivity`, `quality`, `episodes`,
`dc_campaigns`, `ota_campaigns`.
