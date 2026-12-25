# Signal-Catalog Seed: what it writes and what it keeps

`deployment/scripts/seed_signal_catalog.py` seeds `cms-{stage}-signal-catalog` and
`cms-{stage}-event-catalog`. `make data-processing` and `make seed-signal-catalog` run it after every
data-processing deploy, so it must never undo what other tools have written to those tables.

Until 2026-12-09 it did: snapshot rows and event rows were whole-item `batch_writer().put_item` writes
(the OEM1 and contract rows were already create-only), so a run deleted
attributes other tools had added (`json_fields`, `condition_type`, `applicableModels`) and put back
values they had changed (the safety thresholds). See
`issues/2026-12-09-signal-catalog-seed-strips-live-fields/`.

## Running it

```bash
# Dry run (the default): reads both tables, prints what would change, writes nothing
deployment/.venv/bin/python deployment/scripts/seed_signal_catalog.py --stage staging --region us-west-2

# Apply
deployment/.venv/bin/python deployment/scripts/seed_signal_catalog.py --stage staging --region us-west-2 --apply
```

- `--stage` and `--region` are required. `DEPLOYMENT_STAGE` and `AWS_REGION` are ignored, so a stale
  shell variable can't pick the table. `--profile` defaults to `AWS_PROFILE`.
- A dry run installs `readonly_guard.install_process_guard()` before any AWS client exists, so a write
  call fails even if the code tried one.
- Exit codes: 0 ok, 2 refused (missing or malformed flags), 3 a read, write or read-back failed (each
  `FAILED` line names the row and says which).
- To preview what `make data-processing` would do, run the Makefile's command without `--apply`
  (`make -n data-processing DEPLOYMENT_STAGE=staging | grep seed_signal_catalog`).

## What each row source does

| Source | Table | Missing row | Existing row |
|---|---|---|---|
| `signal_catalog_seed.json` (snapshot) | signal catalog | created | UpdateItem `SET` of the snapshot keys whose live value differs; other attributes kept |
| `OEM1_SIGNALS`, `EVENT_CONTRACT_SIGNALS` | signal catalog | created | never changed |
| `EVENTS` | event catalog | created | never changed; the dry run prints each differing key as `differs ... (live kept)` |

- Nothing is ever removed: no `REMOVE`, no `DeleteItem`, no whole-item put on an existing row.
- Creates are conditional (`attribute_not_exists`). If the row appears between the scan and the put,
  the script reads it again and applies the table's existing-row rule.
- After `--apply`, every written row is read back. The seed's keys must equal the seed, and every
  other attribute must equal its value before the write.
- **Why event rows are create-only:** other tools refine them after the first seed.
  `align_event_catalog_signals.py` sets `json_fields` and simulator-matched thresholds (on staging,
  `safety.harsh_braking` is `< -3.9` on `deceleration`, while this seed says `> 0.3`).
  `tag_engine_only_rules.py`, `seed_event_model_links.py` and `dedup_dtc_catalog.py` also write them.
  To change an existing event row, use `align_event_catalog_signals.py` (dry run by default, writes
  the live item merged).
- **Why snapshot rows are kept in step:** the snapshot must match the deployed `DecoderManifest.bin`
  (signal IDs especially), so the snapshot is the source of truth for the keys it carries.

## Composite key

The signal catalog's primary key is `signal_group` (HASH) + `signal_name` (RANGE), verified
2026-06-16 and again 2026-12-09. A row is "the same row" only on an exact match of both. The same
`signal_name` under another `signal_group` is a different row: the seed creates it and leaves the
other alone. Compare snapshot and live on the composite key, never on `signal_name` alone.

## Not done

- No prod guard and no `--table` override: `--stage` is explicit on every run.
- `seed_event_model_links.py` still takes its stage and region from environment variables with
  defaults, and still puts whole rows. Don't run it against a live table without reading it first.
  (`seed_event_catalog.py` follows the rules above since 2026-12-10: `--stage`/`--region` required,
  dry run by default, `EVENTS` and `OEM1_EVENTS` create-only; tests in
  `deployment/scripts/tests/test_seed_event_catalog_live_safe.py`.)

## Cross-references

- `deployment/scripts/tests/test_seed_signal_catalog_live_safe.py`: the tests;
  `issues/2026-12-09-signal-catalog-seed-strips-live-fields/mutate.py` lists the mutants they catch.
- `deployment/scripts/seed_vsa_demo_events.py`: the same pattern for the VSA demo events
  (`issues/2026-12-09-demo-events-seed-drift/`).
- `deployment/scripts/align_event_catalog_signals.py`: the tool for event-catalog edits.
