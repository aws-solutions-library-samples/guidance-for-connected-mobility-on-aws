# Utility scripts

Repository checks and operator helpers. Most of the deployment tooling lives in `deployment/scripts/` and is run
through `deployment/Makefile` (`cd deployment && make help`). Each script below states its usage in its own
docstring or header comment.

## Repository checks (run in CI)

These run in this repository's CI (`.github/workflows/lint.yml`).

| Script | What it checks |
|---|---|
| `check_transform_manifest_parity.py` | Each transform manifest maps only fields its producer actually emits. |
| `check_trip_intent_contract.py` | Every `tripIntent` key a writer sets has a reader. |
| `check_trip_simulator_modal_sync.py` | The Connected Services portal's `TripSimulatorModal.tsx` keeps the shared logic of the CMS original. |
| `verify_cs_log_viewer_parity.py` | The portal's FleetWise Edge log viewer is a byte copy of the CMS one. |
<!-- verify: grep -n 'python3 scripts/' .github/workflows/lint.yml -->

## Other checks and generators

| Script | Purpose |
|---|---|
| `check_replay_fixtures.py` | Validate every critical-events replay fixture. |
| `check-p0-sentence-copies.sh` | Check that CMS's copies of the Agentic Vehicle Experience P0 sentences and event codes match the pinned AVX commit (needs an AVX checkout). |
| `verify_manifest_sync.py` | Check that the transform manifests in git match the ones deployed to S3 (needs AWS credentials). |
| `export_event_catalog_rows.py` | Export event-catalog seed rows as DynamoDB JSON for the Flink tests. |
| `gen_critical_event_replay_fixtures.py` | Generate the replay fixtures for the Flink critical-events tests. |
| `gen_meridian_telemetry_fixture.py` | Generate the golden fixtures for the Meridian EV end-to-end Java test. |

Tests for these are in `scripts/tests/`.

## Operator helpers

| Script | Purpose |
|---|---|
| `provision-cms-subscriber.py` | Provision CMS's own subscriber account on the producer's Connected Services API. |
| `sim_realistic_bus.py` | Read or set the simulator's realistic-bus switch (reads by default; writes only with `--apply`). |
| `publish-to-github.sh` | Publish a tagged release to the public mirror (maintainers only). |

`scripts/lib/` holds the publish-safety tooling (`secret-scan.py`, `verify-publish-safety.sh`); run it with
`make verify-publish` from the repository root.
