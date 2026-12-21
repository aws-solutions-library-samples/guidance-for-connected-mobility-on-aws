# Vendored sources for recall/warranty column pin tests (G6-12)

These files are copied verbatim from their upstream repos at a pinned commit and
must not be edited manually.  To update, re-run the git-show commands below and
update the commit SHAs throughout.

## ADP view SQL files and schema.yaml

Repo: `guidance-for-automotive-data-platform-on-aws` (worktree `adp-wt-fi-rw-c`)
Commit: `83132d44` — fix(f5a): tighten W3 managed_as_of test to catch N19/N20 (F5.A)
Base path: `platform-foundation/source/data-products/recall_campaigns/`

| File in this directory            | Path in ADP repo                    |
|-----------------------------------|-------------------------------------|
| `recall_fleet_summary.sql`        | `views/recall_fleet_summary.sql`    |
| `recall_vehicle_status.sql`       | `views/recall_vehicle_status.sql`   |
| `recall_campaigns_received.sql`   | `views/recall_campaigns_received.sql` |
| `warranty_coverage.sql`           | `views/warranty_coverage.sql`       |
| `schema.yaml`                     | `schema.yaml`                       |

Re-vendor command (run from the ADP worktree root):
```
COMMIT=83132d44
BASE=platform-foundation/source/data-products/recall_campaigns
DEST=<path-to-this-directory>
for f in views/recall_fleet_summary.sql views/recall_vehicle_status.sql \
          views/recall_campaigns_received.sql views/warranty_coverage.sql \
          schema.yaml; do
  git show ${COMMIT}:${BASE}/${f} > ${DEST}/$(basename ${f})
done
```

## DMS warranty handler item keys

Repo: `guidance-for-dealer-management-system-on-aws`
Commit: `e94c615` — test+fix(fi-stage-c F3.B G2-3): …
Sources:
- `source/handlers/warranty_claims.py`  (fleet-claim route, `create_fleet_warranty_claim`)
- `source/handlers/warranty_candidates.py` (candidates row `dict`)
- `source/simulation/fi_stand_ins.py` (adds `paid_amount_usd`, `paid_at`, `simulated_by`)

| File in this directory  | Contents                                            |
|-------------------------|-----------------------------------------------------|
| `dms_item_keys.json`    | All DDB item keys per table; `_seq_no` added by the |
|                         | stream pump and is not a handler field.             |

Our SQL SELECT columns (in `recall_source.py`) must be a subset of these keys
plus `_seq_no`.
