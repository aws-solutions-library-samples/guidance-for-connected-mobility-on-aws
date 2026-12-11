#!/usr/bin/env python3
# SPDX-License-Identifier: Apache-2.0
"""Seed critical-event-rules rows into cms-{stage}-critical-event-rules.

PROVISIONAL: row content depends on T2.6 canonical signal IDs (VSS rename).
Run with current IDs for build/test purposes only. Rows are seeded disabled;
they turn enabled only after T5.1 replay validation passes and the user gives
the go-ahead.

Usage (dry-run — prints diff, writes nothing):
    python3 seed_critical_events.py --stage staging

Usage (apply, staging):
    python3 seed_critical_events.py --apply --stage staging

Usage (apply, prod — also requires account confirmation):
    python3 seed_critical_events.py --apply --stage prod \\
        --confirm-prod 123456789012

Usage (export rows as JSON, no AWS calls):
    python3 seed_critical_events.py --export /path/to/seed-rows.json

Usage (enable specific events — requires T5.1 replay passed and user go-ahead):
    python3 seed_critical_events.py --apply --stage staging \\
        --enable critical_event.tire_fast_leak [--enable critical_event.engine_overheat_fast ...]

Usage (enable all stage-1 events at once — requires T5.1 passed and user's go):
    python3 seed_critical_events.py --apply --stage staging --enable-all
"""
import argparse
import json
import sys
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Attr
from botocore.exceptions import ClientError

# ---------------------------------------------------------------------------
# Unit notation table (mirrors Java UnitNotation, spec D2).
# Both the rule unit and the catalog unit go through unit_normalise before
# comparing, so "%" == "percent" and "°C" == "Celsius" while "psi" ≠ "PSI".
# ---------------------------------------------------------------------------
_UNIT_NO_UNIT = frozenset(["bool", "enum", "count", "level"])
_UNIT_TABLE: dict = {
    "%":       "percent",
    "°C":      "Celsius",
    "deg":     "degrees",
    "deg/s":   "degrees/s",
    "m/s²":    "m/s^2",
    "seconds": "s",
    "hrs":     "h",
    "L/h":     "l/h",
}


def unit_normalise(unit):
    """Return normalised unit token or None for 'no unit', mirroring Java UnitNotation."""
    if unit is None:
        return None
    t = unit.strip()
    if not t or t in _UNIT_NO_UNIT:
        return None
    mapped = _UNIT_TABLE.get(t)
    return mapped if mapped is not None else t

# ---------------------------------------------------------------------------
# Module flag: printed in every run header as a reminder that the signal IDs
# and units here are provisional until T2.6 (VSS rename) completes.
#
# Updated 2026-12-09 (prompt 125): rows now use today's staging signal IDs and
# matching imperial units (PSI / °F) per the catalog snapshot taken before the
# VSS 6.1 migration.  Pressures: 196/199/202/205 → 67/69/72/74.  Coolant:
# 257 → 50.  Per-wheel tire temperatures 197/200/203/206 and car-wide 211 are
# unchanged.  Thresholds converted from VSS kPa/Celsius to PSI/°F.
# The VSS 6.1 migration (T2.6) will re-key the retired IDs and convert units.
# tire_overheat's per_wheel form pairs 197-206 with 196/199/202/205 (already PSI today), the
# fields an MQTT car sends with per-wheel temperatures; car_wide pairs 211 with 67-74, the FWE
# fields (review g5 cycle 2 W1).  211's valid range stays -40..300 °F (it is not converted).
# ---------------------------------------------------------------------------
PROVISIONAL_PENDING_T2_6 = True

_DEFAULT_REGION = "us-west-2"
_RULES_TABLE_FMT = "cms-{stage}-critical-event-rules"
_CATALOG_TABLE_FMT = "cms-{stage}-signal-catalog"
_SEEDER_ROLE_FMT = (
    "arn:aws:iam::{account}:role/"
    "cms-{stage}-critical-event-rules-seeder-{region}"
)

# ---------------------------------------------------------------------------
# Stage 1 rule rows (spec D10).  enabled=False throughout; signal IDs are
# PROVISIONAL (see PROVISIONAL_PENDING_T2_6).
# ---------------------------------------------------------------------------
ROWS = [
    {
        "event_id": "critical_event.tire_fast_leak",
        "kind": "event",
        "rule_version": 1,
        "alert_code": "EVT_TIRE_FAST_LEAK",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "any_of": [
            {"label": "FL", "condition": "prev_last_window_avg(signal(67), 60000) - last_window_avg(signal(67), 60000) >= 2.03"},
            {"label": "FR", "condition": "prev_last_window_avg(signal(69), 60000) - last_window_avg(signal(69), 60000) >= 2.03"},
            {"label": "RL", "condition": "prev_last_window_avg(signal(72), 60000) - last_window_avg(signal(72), 60000) >= 2.03"},
            {"label": "RR", "condition": "prev_last_window_avg(signal(74), 60000) - last_window_avg(signal(74), 60000) >= 2.03"},
        ],
        "clear": {
            "condition": "signal(67) >= 28 AND signal(69) >= 28 AND signal(72) >= 28 AND signal(74) >= 28",
            "hold_ms": 120000,
            "max_open_ms": 86400000,
        },
        "inputs": [
            {"signal_id": 67, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
            {"signal_id": 69, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
            {"signal_id": 72, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
            {"signal_id": 74, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
        ],
    },
    {
        "event_id": "critical_event.engine_overheat_fast",
        "kind": "event",
        "rule_version": 1,
        "alert_code": "EVT_ENGINE_OVERHEAT_FAST",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "condition": (
            "last_window_avg(signal(50), 60000) - prev_last_window_avg(signal(50), 60000) >= 7.2"
            " AND last_window_avg(signal(50), 60000) >= 230"
        ),
        "clear": {
            "condition": "signal(50) < 220",
            "hold_ms": 300000,
            "max_open_ms": 43200000,
        },
        "inputs": [
            {"signal_id": 50, "unit": "°F", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 302},
        ],
        "requires_engine": True,
    },
    {
        "event_id": "critical_event.tire_overheat",
        "kind": "event",
        "rule_version": 1,
        "alert_code": "EVT_TIRE_OVERHEAT",
        "severity_hint": "P0",
        "rule_type": "condition",
        "enabled": False,
        "forms": [
            {
                "name": "per_wheel",
                "any_of": [
                    {"label": "FL", "condition": "last_window_avg(signal(197), 60000) - prev_last_window_avg(signal(197), 60000) >= 9.9 AND last_window_avg(signal(197), 60000) >= 160 AND prev_last_window_avg(signal(196), 60000) - last_window_avg(signal(196), 60000) >= 0.87"},
                    {"label": "FR", "condition": "last_window_avg(signal(200), 60000) - prev_last_window_avg(signal(200), 60000) >= 9.9 AND last_window_avg(signal(200), 60000) >= 160 AND prev_last_window_avg(signal(199), 60000) - last_window_avg(signal(199), 60000) >= 0.87"},
                    {"label": "RL", "condition": "last_window_avg(signal(203), 60000) - prev_last_window_avg(signal(203), 60000) >= 9.9 AND last_window_avg(signal(203), 60000) >= 160 AND prev_last_window_avg(signal(202), 60000) - last_window_avg(signal(202), 60000) >= 0.87"},
                    {"label": "RR", "condition": "last_window_avg(signal(206), 60000) - prev_last_window_avg(signal(206), 60000) >= 9.9 AND last_window_avg(signal(206), 60000) >= 160 AND prev_last_window_avg(signal(205), 60000) - last_window_avg(signal(205), 60000) >= 0.87"},
                ],
                "clear": {
                    "condition": "signal(197) < 140 AND signal(200) < 140 AND signal(203) < 140 AND signal(206) < 140",
                    "hold_ms": 300000,
                    "max_open_ms": 43200000,
                },
                "inputs": [
                    {"signal_id": 197, "unit": "°F", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 302},
                    {"signal_id": 200, "unit": "°F", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 302},
                    {"signal_id": 203, "unit": "°F", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 302},
                    {"signal_id": 206, "unit": "°F", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 302},
                    {"signal_id": 196, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
                    {"signal_id": 199, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
                    {"signal_id": 202, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
                    {"signal_id": 205, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
                ],
            },
            {
                "name": "car_wide",
                "any_of": [
                    {"label": "FL", "condition": "last_window_avg(signal(211), 60000) - prev_last_window_avg(signal(211), 60000) >= 10 AND last_window_avg(signal(211), 60000) >= 160 AND prev_last_window_avg(signal(67), 60000) - last_window_avg(signal(67), 60000) >= 0.87"},
                    {"label": "FR", "condition": "last_window_avg(signal(211), 60000) - prev_last_window_avg(signal(211), 60000) >= 10 AND last_window_avg(signal(211), 60000) >= 160 AND prev_last_window_avg(signal(69), 60000) - last_window_avg(signal(69), 60000) >= 0.87"},
                    {"label": "RL", "condition": "last_window_avg(signal(211), 60000) - prev_last_window_avg(signal(211), 60000) >= 10 AND last_window_avg(signal(211), 60000) >= 160 AND prev_last_window_avg(signal(72), 60000) - last_window_avg(signal(72), 60000) >= 0.87"},
                    {"label": "RR", "condition": "last_window_avg(signal(211), 60000) - prev_last_window_avg(signal(211), 60000) >= 10 AND last_window_avg(signal(211), 60000) >= 160 AND prev_last_window_avg(signal(74), 60000) - last_window_avg(signal(74), 60000) >= 0.87"},
                ],
                "clear": {
                    "condition": "signal(211) < 140",
                    "hold_ms": 300000,
                    "max_open_ms": 43200000,
                },
                "inputs": [
                    {"signal_id": 211, "unit": "°F", "max_interval_ms": 32000, "valid_min": -40, "valid_max": 300},
                    {"signal_id": 67, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
                    {"signal_id": 69, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
                    {"signal_id": 72, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
                    {"signal_id": 74, "unit": "PSI", "max_interval_ms": 32000, "valid_min": 1, "valid_max": 80},
                ],
            },
        ],
    },
]


def build_seeder_role_arn(account_id: str, stage: str, region: str) -> str:
    return _SEEDER_ROLE_FMT.format(account=account_id, stage=stage, region=region)


def export_rows(path: str, rows=None) -> None:
    """Write rows as sorted-key JSON (indent 2, UTF-8) to path."""
    if rows is None:
        rows = ROWS
    with open(path, "w", encoding="utf-8") as fh:
        json.dump(rows, fh, sort_keys=True, indent=2, ensure_ascii=False)
        fh.write("\n")


def _all_inputs(row: dict) -> list:
    """Return all unique input dicts across a row's forms[] or top-level inputs."""
    if "forms" in row:
        seen: dict = {}
        for form in row["forms"]:
            for inp in form.get("inputs", []):
                seen[inp["signal_id"]] = inp
        return list(seen.values())
    return list(row.get("inputs", []))


def _scan_table(table) -> list:
    """Scan all items from a DynamoDB resource Table (follows LastEvaluatedKey)."""
    items: list = []
    kwargs: dict = {}
    while True:
        resp = table.scan(**kwargs)
        items.extend(resp.get("Items", []))
        last = resp.get("LastEvaluatedKey")
        if not last:
            break
        kwargs["ExclusiveStartKey"] = last
    return items


def _to_native(v):
    """Convert Decimal (from DynamoDB resource API) to int or float."""
    if isinstance(v, Decimal):
        return int(v) if v == int(v) else float(v)
    if isinstance(v, dict):
        return {k: _to_native(vv) for k, vv in v.items()}
    if isinstance(v, list):
        return [_to_native(i) for i in v]
    return v


def load_catalog_units(catalog_table) -> dict:
    """Return {signal_id (int): unit (str)} from the signal catalog Table."""
    result: dict = {}
    for item in _scan_table(catalog_table):
        sid = item.get("signal_id")
        unit = item.get("unit")
        if sid is not None and unit is not None:
            result[int(_to_native(sid))] = str(unit)
    return result


def check_units(rows: list, catalog_units: dict) -> list:
    """Return error strings for inputs whose unit doesn't match the catalog.
    Uses unit_normalise (Java UnitNotation rules) so % == percent, psi ≠ PSI.
    """
    errors: list = []
    for row in rows:
        event_id = row["event_id"]
        for inp in _all_inputs(row):
            sid = int(inp["signal_id"])
            rule_unit = inp.get("unit")
            cat_unit = catalog_units.get(sid)
            if cat_unit is None:
                errors.append(f"{event_id}: signal {sid} not in catalog")
            elif unit_normalise(cat_unit) is None:
                # Java EventRuleValidator: EVENT_RULE_UNIT_MISSING (bool/enum/count/level or blank)
                errors.append(f"{event_id}: signal {sid} has no measurable unit in catalog ({cat_unit!r})")
            elif unit_normalise(rule_unit) is None or unit_normalise(cat_unit) != unit_normalise(rule_unit):
                errors.append(
                    f"{event_id}: signal {sid} unit mismatch "
                    f"(catalog={cat_unit!r}, row={rule_unit!r})"
                )
    return errors


def _diff_label(row: dict, existing) -> str:
    """'new', 'unchanged', or 'changed:<fields>'."""
    if existing is None:
        return "new"
    native = _to_native(dict(existing))
    changed = [k for k, v in row.items() if native.get(k) != v]
    extra = [f"-{k}" for k in native if k not in row]
    all_changed = changed + extra
    return f"changed:{','.join(all_changed)}" if all_changed else "unchanged"


def _only_enabled_differs(seed_row: dict, existing) -> bool:
    """Return True when the stored item and the seed row are identical apart from
    'enabled' (and 'rule_version').  Used to decide whether to bump rule_version
    so that an enable-only write clears the conditional put.
    """
    native = _to_native(dict(existing))
    skip = {"enabled", "rule_version"}
    for k, v in seed_row.items():
        if k in skip:
            continue
        if native.get(k) != v:
            return False
    for k in native:
        if k in skip:
            continue
        if k not in seed_row:
            return False
    return True


def run(
    stage=None,
    region=_DEFAULT_REGION,
    apply=False,
    confirm_prod=None,
    base_session=None,
    rows=None,
    enable_ids=None,
    enable_all=False,
) -> int:
    """Run the seeder. Returns 0 on success, non-zero on error."""
    if rows is None:
        rows = ROWS
    if enable_ids is None:
        enable_ids = frozenset()

    print(
        f"=== seed_critical_events  PROVISIONAL_PENDING_T2_6={PROVISIONAL_PENDING_T2_6} ==="
    )
    print(f"    stage={stage}  region={region}  apply={apply}")
    print()

    # ── arg validation (before any AWS calls) ──
    if apply and not stage:
        print("ERROR: --apply requires --stage", file=sys.stderr)
        return 1
    if not stage:
        stage = "staging"
    if apply and stage == "prod" and not confirm_prod:
        print("ERROR: --stage prod requires --confirm-prod <account-id>", file=sys.stderr)
        return 1

    rules_table_name = _RULES_TABLE_FMT.format(stage=stage)
    catalog_table_name = _CATALOG_TABLE_FMT.format(stage=stage)

    # ── enable validation (before any AWS calls) ──
    known_ids = frozenset(r["event_id"] for r in rows)
    unknown = frozenset(enable_ids) - known_ids
    if unknown:
        for uid in sorted(unknown):
            print(f"ERROR: unknown event_id: {uid!r}", file=sys.stderr)
        return 1

    if base_session is None:
        base_session = boto3.Session(region_name=region)

    if apply:
        sts = base_session.client("sts", region_name=region)
        try:
            account_id = sts.get_caller_identity()["Account"]
        except Exception as exc:
            print(f"ERROR: get_caller_identity: {exc}", file=sys.stderr)
            return 1
        if stage == "prod" and account_id != confirm_prod:
            print(
                f"ERROR: --confirm-prod {confirm_prod!r} != caller account {account_id!r}",
                file=sys.stderr,
            )
            return 1
        role_arn = build_seeder_role_arn(account_id, stage, region)
        try:
            creds = sts.assume_role(
                RoleArn=role_arn, RoleSessionName="seed-critical-events"
            )["Credentials"]
        except Exception as exc:
            print(f"ERROR: assume_role {role_arn}: {exc}", file=sys.stderr)
            return 1
        ddb_session = boto3.Session(
            aws_access_key_id=creds["AccessKeyId"],
            aws_secret_access_key=creds["SecretAccessKey"],
            aws_session_token=creds["SessionToken"],
            region_name=region,
        )
    else:
        ddb_session = base_session

    ddb = ddb_session.resource("dynamodb", region_name=region)
    rules_table = ddb.Table(rules_table_name)

    # ── scan existing rows ──
    try:
        existing_items = _scan_table(rules_table)
    except Exception as exc:
        print(f"ERROR: scan {rules_table_name}: {exc}", file=sys.stderr)
        return 1
    existing_by_id = {item["event_id"]: item for item in existing_items}

    # ── apply enable flags and version bumps ──
    target_ids = known_ids if enable_all else frozenset(enable_ids)
    rows_by_id = {r["event_id"]: r for r in rows}
    write_rows = []
    for row in rows:
        r = dict(row)
        if row["event_id"] in target_ids:
            r["enabled"] = True
            existing_item = existing_by_id.get(row["event_id"])
            if existing_item is not None:
                stored_enabled = bool(_to_native(existing_item.get("enabled", False)))
                only_en = _only_enabled_differs(row, existing_item)
                if not stored_enabled and only_en:
                    # Enable-only write: bump version so conditional put clears
                    stored_ver = int(_to_native(existing_item.get("rule_version", 0)))
                    r["rule_version"] = stored_ver + 1
                elif stored_enabled and only_en:
                    # Row already enabled and otherwise identical: treat as unchanged
                    r["rule_version"] = int(_to_native(existing_item.get("rule_version", 0)))
        write_rows.append(r)

    for wr in write_rows:
        label = _diff_label(wr, existing_by_id.get(wr["event_id"]))
        # S10: for a changed row, refuse unless rule_version is strictly higher
        if label.startswith("changed:"):
            existing_item = existing_by_id.get(wr["event_id"])
            if existing_item is not None:
                stored_ver = int(_to_native(existing_item.get("rule_version", 0)))
                new_ver = int(wr.get("rule_version", 0))
                if new_ver <= stored_ver:
                    label = f"{label} [SKIP: rule_version={new_ver} not higher than stored={stored_ver}]"
        # Enable annotation for dry-run output
        orig_enabled = rows_by_id[wr["event_id"]].get("enabled", False)
        is_skip = "[SKIP:" in label
        enable_note = ""
        if wr.get("enabled") and not orig_enabled and not is_skip and label != "unchanged":
            enable_note = f"  enabled false->true  rule_version={wr['rule_version']}"
        elif not wr.get("enabled") and not is_skip:
            _ex = existing_by_id.get(wr["event_id"])
            if _ex is not None and bool(_to_native(_ex.get("enabled", False))):
                enable_note = "  WARN: enabled true->false"
        print(f"  [{label}] {wr['event_id']}{enable_note}")

    if not apply:
        print()
        print("Dry-run complete. Use --apply --stage STAGE to write.")
        return 0

    # ── unit check before any write ──
    catalog_table = ddb.Table(catalog_table_name)
    try:
        catalog_units = load_catalog_units(catalog_table)
    except Exception as exc:
        print(f"ERROR: scan {catalog_table_name}: {exc}", file=sys.stderr)
        return 1
    errors = check_units(write_rows, catalog_units)
    if errors:
        print("ERROR: unit check failed — no rows written:", file=sys.stderr)
        for e in errors:
            print(f"  {e}", file=sys.stderr)
        return 1

    # ── write rows ──
    written, skipped = 0, 0
    for row in write_rows:
        cond = Attr("event_id").not_exists() | Attr("rule_version").lt(row["rule_version"])
        try:
            rules_table.put_item(Item=row, ConditionExpression=cond)
            print(f"  wrote {row['event_id']}")
            written += 1
        except ClientError as exc:
            if exc.response["Error"]["Code"] == "ConditionalCheckFailedException":
                print(f"  skipped {row['event_id']} (stored version is newer)")
                skipped += 1
            else:
                print(f"ERROR: put_item {row['event_id']}: {exc}", file=sys.stderr)
                return 1
    print(f"\nDone: {written} written, {skipped} skipped.")
    return 0


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--stage", default=None)
    p.add_argument("--region", default=_DEFAULT_REGION)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--confirm-prod", metavar="ACCOUNT_ID", dest="confirm_prod")
    p.add_argument("--export", metavar="PATH")
    p.add_argument(
        "--enable", action="append", metavar="EVENT_ID", dest="enable_ids", default=None,
        help="enable a specific event (repeatable)",
    )
    p.add_argument(
        "--enable-all", action="store_true", dest="enable_all",
        help="enable all stage-1 events",
    )
    args = p.parse_args(argv)

    if args.export:
        if args.enable_ids or args.enable_all:
            print(
                "ERROR: --export cannot be combined with --enable or --enable-all",
                file=sys.stderr,
            )
            return 1
        export_rows(args.export)
        print(f"Exported {len(ROWS)} rows to {args.export}")
        return 0

    return run(
        stage=args.stage,
        region=args.region,
        apply=args.apply,
        confirm_prod=args.confirm_prod,
        enable_ids=frozenset(args.enable_ids) if args.enable_ids else frozenset(),
        enable_all=args.enable_all,
    )


if __name__ == "__main__":
    sys.exit(main())
