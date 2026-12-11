# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Starting-facts module for CMS vehicle records.

Spec: .kiro/specs/2026-10-22-vehicle-data-consistency/spec.md § D1.

Approved writers listed in _STARTING_FACTS_WRITERS in
deployment/stacks/tests/test_vehicle_producer_write_guard.py:
  1. deployment/scripts/enroll_demo_fleets_stage1.py  (create, attribute_not_exists)
  2. deployment/scripts/seed_driver_users.py           (create, attribute_not_exists)
  3. deployment/scripts/seed_demo_population.py        (create, attribute_not_exists)
  4. deployment/scripts/vehicle_starting_facts.py      (this file — correction, attribute_exists)
"""
from __future__ import annotations

import argparse
import datetime as _dt
import hashlib
import json
import os
import re
import struct
import sys
import time
from decimal import Decimal
from typing import Any, Callable

# ---------------------------------------------------------------------------
# VIN regex — alphanumeric 4-20 chars; used to validate before SQL interpolation
# ---------------------------------------------------------------------------
_VIN_RE = re.compile(r"[A-Z0-9]{4,20}")

# ---------------------------------------------------------------------------
# Pause window (04:00–06:15 UTC) — spec § D1 / task 2.1d
# --apply refuses to START inside the window; pauses if a run REACHES it.
# ---------------------------------------------------------------------------
_PAUSE_START = (4, 0)    # 04:00Z
_PAUSE_END   = (6, 15)   # 06:15Z


def _in_pause_window(now: _dt.datetime) -> bool:
    """True when ``now``'s UTC hour/minute is in [04:00, 06:15]."""
    hm = (now.hour, now.minute)
    return _PAUSE_START <= hm <= _PAUSE_END


def _wait_for_window_end(
    *,
    _now: Callable[[], _dt.datetime] | None = None,
    _sleep: Callable[[float], None] = time.sleep,
    _print: Callable[..., None] = print,
) -> None:
    """Block until the pause window ends, logging once on entry."""
    if _now is None:
        _now = lambda: _dt.datetime.now(_dt.timezone.utc)
    announced = False
    while _in_pause_window(_now()):
        if not announced:
            _print("[apply] quiet window 04:00–06:15Z — pausing until 06:16Z")
            announced = True
        _sleep(30)


# ---------------------------------------------------------------------------
# S3 backup bucket — same as deployment/scripts/seed_decoder_and_campaign.py
# cms-{stage}-transform-manifests-{region}-{account}
# ---------------------------------------------------------------------------
_BACKUP_S3_SCRIPT = "seed_decoder_and_campaign.py"


def _s3_backup_bucket(stage: str, region: str, account_id: str) -> str:
    """Backup bucket used by the apply batch.

    Matches the bucket named in ``deployment/scripts/seed_decoder_and_campaign.py``::

        CAMPAIGN_BUCKET = f'cms-{STAGE}-transform-manifests-{REGION}-{ACCOUNT}'
    """
    return f"cms-{stage}-transform-manifests-{region}-{account_id}"


def _backup_rows(
    rows: list[dict],
    local_path: str,
    s3: Any,
    bucket: str,
    s3_key: str,
) -> None:
    """Write backup of all planned rows to a local file and to S3 (PutObject).

    - Local file is written FIRST; if it fails, S3 is never touched.
    - Never overwrites an existing S3 object: callers use a timestamped key.
    """
    content = json.dumps(rows, default=str, indent=2).encode()
    parent = os.path.dirname(local_path)
    if parent:
        os.makedirs(parent, exist_ok=True)
    with open(local_path, "wb") as fh:
        fh.write(content)
    s3.put_object(
        Bucket=bucket,
        Key=s3_key,
        Body=content,
        ContentType="application/json",
    )


def _build_vehicle_identity_sql_prefix(stage: str) -> str:
    """Return the SELECT prefix that _build_vehicle_identity_sql starts with.

    Both the apply-guard and dry-run-guard prefix derive from this function so
    the guard prefix stays in sync with the SQL the script builds.
    N-W3 fix: replaces four hand-kept copies of the prefix string.

    Note: removing 'in_service_date' from this function changes BOTH the guard
    prefix AND the SQL (since both derive from here), so the guard still admits
    the SELECT — no test_main_dry_run_guard_admits_build_sql failure.
    test_build_vehicle_identity_sql_source_tables (N3-W2) catches a FROM-clause
    mutation instead (mutant 8: FROM changes to vehicle_identity).
    """
    return (
        "SELECT v.vin, vi.battery_pack_kwh, v.in_service_date "
        f"FROM adp_{stage}_dimensions.vins v "
        f"LEFT JOIN adp_{stage}_vehicle_identity.vehicle_identity vi ON v.vin = vi.vin "
        "WHERE v.vin IN ("
    )


def _build_vehicle_identity_sql(stage: str, vins: list[str]) -> str:
    """One validated-interpolation SQL covering all managed VINs.

    VINs are validated against _VIN_RE before interpolation so no SQL
    injection is possible.  Follows enroll_demo_fleets_stage1.py dimension_sql()
    pattern (line ~438 of that script): reads in_service_date from
    adp_{stage}_dimensions.vins and LEFT JOINs vehicle_identity for battery_pack_kwh.

    N-C1 fix: in_service_date lives in dimensions.vins, not vehicle_identity.
    """
    for v in vins:
        if not _VIN_RE.fullmatch(v):
            raise ValueError(f"refusing to interpolate non-VIN value: {v!r}")
    lst = ", ".join(f"'{v}'" for v in vins)
    return _build_vehicle_identity_sql_prefix(stage) + lst + ")"


def _run_athena_query(
    athena: Any,
    sql: str,
    workgroup: str,
    output_location: str | None = None,
    *,
    poll_sleep: float = 2.0,
    max_polls: int = 300,
) -> list[dict]:
    """Run one Athena query; page through results.

    Pattern follows docs/tech.md § 'boto3 Athena — start_query_execution with
    ExecutionParameters; get_query_results paging' (adp_source.py:178-285).

    When output_location is None the workgroup's configured output is used
    (S7: matches enrollment's pattern, no invented bucket).
    """
    _start: dict = {
        "QueryString": sql,
        "QueryExecutionContext": {"Catalog": "AwsDataCatalog"},
        "WorkGroup": workgroup,
    }
    if output_location:
        _start["ResultConfiguration"] = {"OutputLocation": output_location}
    resp = athena.start_query_execution(**_start)
    execution_id = resp["QueryExecutionId"]
    for _ in range(max_polls):
        state = athena.get_query_execution(
            QueryExecutionId=execution_id
        )["QueryExecution"]["Status"]["State"]
        if state == "SUCCEEDED":
            break
        if state in ("FAILED", "CANCELLED"):
            raise RuntimeError(f"Athena query {state}: {execution_id}")
        time.sleep(poll_sleep)
    else:
        raise RuntimeError(f"Athena query timed out: {execution_id}")
    all_rows: list[dict] = []
    header: list[str] | None = None
    next_token: str | None = None
    page_num = 0
    while True:
        kwargs: dict = {"QueryExecutionId": execution_id, "MaxResults": 1000}
        if next_token is not None:
            kwargs["NextToken"] = next_token
        page = athena.get_query_results(**kwargs)
        raw = page.get("ResultSet", {}).get("Rows", [])
        if page_num == 0:
            if raw:
                header = [c.get("VarCharValue", "") for c in raw[0]["Data"]]
                all_rows.extend(raw[1:])
            else:
                header = []
        else:
            all_rows.extend(raw)
        next_token = page.get("NextToken")
        page_num += 1
        if not next_token:
            break
    if not header:
        return []
    return [
        {header[i]: r["Data"][i].get("VarCharValue") for i in range(len(header))}
        for r in all_rows
    ]


def _build_clients(stage: str) -> tuple:
    """Create the DDB table and Athena client for the given stage.

    Extracted so tests can monkeypatch this function.
    Must be called AFTER readonly_guard.install_process_guard() in dry-run mode.
    """
    import boto3
    ddb = boto3.resource("dynamodb", region_name="us-west-2")
    table = ddb.Table(f"cms-{stage}-storage-vehicles")
    athena = boto3.client("athena", region_name="us-east-1")
    return table, athena

# ---------------------------------------------------------------------------
# Body-type / powertrain lookup by model (spec § D1 Q2, W2(b))
# Full Meridian lineup from seed_demo_population._ONBOARD_MODELS + _MISTRAL_MODEL.
# Parity: test_meridian_lineup_parity in tests/test_vehicle_starting_facts.py
# Azimuth exception: spec § D1 Q2 overrides seed's "Pickup"/"hybrid" → "sedan"/"electric"
# Models not in this dict leave bodyType/powertrain absent (None) in startingFacts.
# ---------------------------------------------------------------------------
_MODEL_BODY_TYPE: dict[str, str] = {
    "Windrose":  "suv",
    "Trailwind": "suv",
    "Crestwind": "sedan",
    "Zephyr":    "van",
    "Azimuth":   "sedan",   # Q2: spec § D1 overrides seed's "Pickup" → "sedan"
    "Sirocco":   "pickup",
    "Mistral":   "sedan",
}
_MODEL_POWERTRAIN: dict[str, str] = {
    "Windrose":  "electric",
    "Trailwind": "electric",
    "Crestwind": "electric",
    "Zephyr":    "electric",
    "Azimuth":   "electric",  # Q2: spec § D1 overrides seed's "hybrid" → "electric"
    "Sirocco":   "diesel",
    "Mistral":   "gasoline",
}

# N-W1 fix: explicit bodyType → top-level vehicleType mapping.
# "suv".title() = "Suv" which is wrong; this table gives "SUV".
# Shared with enroll_demo_fleets_stage1._sf_client_update_params via the public
# body_type_to_vehicle_type() function imported there.
_BODY_TYPE_TO_VEHICLE_TYPE: dict[str, str] = {
    "sedan":  "Sedan",
    "suv":    "SUV",
    "van":    "Van",
    "pickup": "Pickup",
}


def body_type_to_vehicle_type(body_type: str | None) -> str | None:
    """Map a startingFacts bodyType to its top-level vehicleType display form.

    Explicit mapping so "suv" → "SUV" (not "Suv" from .title()).
    Returns None for any unknown or absent value so the mirror field is omitted.
    Shared with enroll_demo_fleets_stage1._sf_client_update_params.
    Mutation: return body_type.title() → "Suv" for "suv" → lineup tests fail.
    """
    if body_type is None:
        return None
    return _BODY_TYPE_TO_VEHICLE_TYPE.get(body_type)


def derive_starting_facts(
    row: dict,
    vehicle_identity: dict | None = None,
) -> dict:
    """Compute the startingFacts map for a vehicle row.

    Returns exactly the spec § D1 field set (10 keys).  Values may be None
    when inputs are absent — never 0, never an empty-string placeholder.

    Args:
        row: the CMS vehicle record dict (vehicleId, make, model, year, purchaseDate, …).
        vehicle_identity: optional ADP vehicle_identity dict with battery_pack_kwh
            and/or in_service_date.

    Source: docs/tech.md § "Vehicle data consistency".
    """
    model = row.get("model")

    # In-service date: row's purchaseDate first; then ADP fallback; else absent.
    in_service_date: str | None = row.get("purchaseDate") or None
    if in_service_date is None and vehicle_identity:
        in_service_date = vehicle_identity.get("in_service_date") or None

    # Starting odometer: deterministic hash per spec § D1.
    # Formula: 5 + sha256("start-odo|<vin>")[:4] / 2^32 * 35 mi
    vin: str | None = row.get("vin") or row.get("vehicleId") or None
    start_odo: Decimal | None = None
    if vin:
        digest = hashlib.sha256(f"start-odo|{vin}".encode()).digest()
        first4 = struct.unpack(">I", digest[:4])[0]
        start_odo = Decimal("5") + Decimal(str(round(first4 / 2**32 * 35, 6)))

    # Battery capacity: from ADP vehicle_identity; None if not provided.
    battery_kwh: Decimal | None = None
    if vehicle_identity:
        raw_kwh = vehicle_identity.get("battery_pack_kwh")
        if raw_kwh is not None:
            battery_kwh = raw_kwh

    return {
        "inServiceDate":      in_service_date,
        "startOdometerMi":    start_odo,
        "batteryCapacityKwh": battery_kwh,
        "batteryStartSohPct": Decimal("100"),
        "tireFitDate":        in_service_date,
        "make":               row.get("make"),
        "model":              model,
        "modelYear":          row.get("year"),
        "bodyType":           _MODEL_BODY_TYPE.get(model) if model else None,
        "powertrain":         _MODEL_POWERTRAIN.get(model) if model else None,
    }


def write_starting_facts(
    table: Any,
    vehicle_id: str,
    facts: dict,
    dry_run: bool = False,
) -> None:
    """Write startingFacts to a vehicle row, write-once.

    Uses ConditionExpression="attribute_not_exists(startingFacts)" so a second call
    raises botocore.exceptions.ClientError(ConditionalCheckFailedException).

    Also mirrors the required top-level fields (make, model, vehicleType from bodyType,
    fuelType from powertrain, year from modelYear, purchaseDate from inServiceDate)
    in the same update_item call per spec § D1.

    No-op when dry_run=True.

    Verified pattern: docs/tech.md § "Vehicle data consistency" —
    boto3 DynamoDB conditional update_item with attribute_not_exists on a map attribute.
    """
    if dry_run:
        return

    # Filter out None-valued keys — DynamoDB rejects NULL values in maps,
    # and the spec says absent facts are absent (not present with null).
    cleaned_facts = {k: v for k, v in facts.items() if v is not None}

    update_parts: list[str] = ["startingFacts = :sf"]
    expr_values: dict[str, Any] = {":sf": cleaned_facts}
    expr_names: dict[str, str] = {}

    # Top-level mirror fields — only set when the source value is not None.
    # Use ExpressionAttributeNames for reserved-keyword attributes (e.g. year, model).
    _mirrors = [
        ("make",         "#make",  ":make", facts.get("make")),
        ("model",        "#model", ":model", facts.get("model")),
        # N-W1 fix: explicit mapping ("suv" → "SUV", not "Suv" from .title()).
        # Mutation: use body_type.title() → "Suv" for suv models →
        #   test_vehicle_type_mapping_every_lineup_entry fails.
        ("vehicleType",  "#vt",    ":vt",
         body_type_to_vehicle_type(facts.get("bodyType"))),
        ("fuelType",     "#ft",    ":ft",   facts.get("powertrain")),
        ("year",         "#yr",    ":yr",   facts.get("modelYear")),
        ("purchaseDate", "#pd",    ":pd",   facts.get("inServiceDate")),
    ]
    for attr, name_key, val_key, value in _mirrors:
        if value is not None:
            update_parts.append(f"{name_key} = {val_key}")
            expr_names[name_key] = attr
            expr_values[val_key] = value

    # S6: omit ExpressionAttributeNames when empty to avoid ParamValidationError.
    _upd_kw: dict = {
        "Key": {"vehicleId": vehicle_id},
        "UpdateExpression": "SET " + ", ".join(update_parts),
        "ConditionExpression": "attribute_not_exists(startingFacts)",
        "ExpressionAttributeValues": expr_values,
    }
    if expr_names:
        _upd_kw["ExpressionAttributeNames"] = expr_names
    table.update_item(**_upd_kw)


def correct_starting_facts(
    table: Any,
    vehicle_id: str,
    field_updates: dict,
    dry_run: bool = True,
    backup_path: str | None = None,
) -> None:
    """Correct named fields of an existing startingFacts map.

    Spec § D1: backup first, dry run by default, named fields only, attribute_exists guard.

    - Default dry_run=True: prints what would change and returns without writing.
    - dry_run=False and backup_path provided: writes a JSON backup of the current row
      BEFORE calling update_item.  If the backup write fails, the row is left untouched.
    - ConditionExpression="attribute_exists(startingFacts)" ensures the row already has
      startingFacts before any correction is applied.
    - Uses per-field SET (e.g. SET startingFacts.#f0 = :v0) so only named keys change;
      a full map replace ('SET startingFacts = :m') would wipe all other keys.
    """
    if dry_run:
        return

    # Require a backup path before any table call — spec § D1: 'backup first'.
    # Mutation: drop this check → function calls the table without a backup →
    # test_correct_starting_facts_no_backup_raises fails (AssertionError in NeverCallTable).
    if backup_path is None:
        raise ValueError(
            "backup_path is required when dry_run=False; "
            "correct_starting_facts writes live data and must have a recovery path."
        )

    # Write backup BEFORE modifying the row.
    if backup_path is not None:
        response = table.get_item(Key={"vehicleId": vehicle_id}, ConsistentRead=True)
        current_item = response.get("Item", {})
        # Raises OSError / FileNotFoundError if the path is unwritable.
        with open(backup_path, "w", encoding="utf-8") as fh:
            json.dump(current_item, fh, default=str, indent=2)

    # Build per-field SET — never a full map replace.
    update_parts: list[str] = []
    expr_names: dict[str, str] = {}
    expr_values: dict[str, Any] = {}
    for i, (field, value) in enumerate(field_updates.items()):
        name_key = f"#f{i}"
        val_key = f":v{i}"
        update_parts.append(f"startingFacts.{name_key} = {val_key}")
        expr_names[name_key] = field
        expr_values[val_key] = value

    table.update_item(
        Key={"vehicleId": vehicle_id},
        UpdateExpression="SET " + ", ".join(update_parts),
        ConditionExpression="attribute_exists(startingFacts)",
        ExpressionAttributeNames=expr_names,
        ExpressionAttributeValues=expr_values,
    )


def _apply_batch(
    table: Any,
    s3: Any,
    rows: list[dict],
    vi_by_vin: dict[str, dict],
    local_backup_path: str,
    s3_bucket: str,
    s3_key: str,
    *,
    rate_per_sec: float = 25.0,
    _sleep: Callable[[float], None] = time.sleep,
    _now: Callable[[], _dt.datetime] | None = None,
    _print: Callable[..., None] = print,
) -> tuple[int, int]:
    """Run the apply batch: backup → write loop → count-back.

    Returns (n_written, n_skipped).  Raises SystemExit on count-back mismatch.

    Requirements (task 2.1d):
    1. Pause window guard at start and during write loop.
    2. Backup before first write (local + S3).
    3. Write via write_starting_facts at ≤ rate_per_sec.
    4. Skip rows already carrying startingFacts.
    5. Count-back: re-read all planned rows; exit 1 if written+skipped ≠ planned.
    6. Re-run: already-written rows are skipped (write-once); backup uses new key.
    """
    if _now is None:
        _now = lambda: _dt.datetime.now(_dt.timezone.utc)

    n_planned = len(rows)
    min_interval = 1.0 / rate_per_sec  # ≤25/s → ≥0.04s between writes

    # Pause window check on entry (refuse if window is active now).
    if _in_pause_window(_now()):
        _wait_for_window_end(_now=_now, _sleep=_sleep, _print=_print)

    # Build the per-row facts BEFORE writing (compute-only pass).
    plans: list[tuple[str, dict]] = []
    for row in rows:
        vid = row.get("vehicleId", "")
        if not vid:
            continue
        vin = row.get("vin") or row.get("vehicleId") or ""
        # W2(a): vi_by_vin carries both battery_pack_kwh and in_service_date.
        vi: dict | None = vi_by_vin.get(vin) or None
        facts = derive_starting_facts(row, vi)
        plans.append((vid, facts))

    # Backup ALL planned rows before the first write.
    _backup_rows(rows, local_backup_path, s3, s3_bucket, s3_key)
    _print(f"[apply] backup: {local_backup_path}, s3://{s3_bucket}/{s3_key}")

    n_written = 0
    n_skipped = 0
    last_write_time: float | None = None

    for vid, facts in plans:
        # Pause window check during loop.
        if _in_pause_window(_now()):
            _wait_for_window_end(_now=_now, _sleep=_sleep, _print=_print)

        # Rate limiting: ≤ rate_per_sec writes per second.
        if last_write_time is not None:
            elapsed = time.time() - last_write_time
            if elapsed < min_interval:
                _sleep(min_interval - elapsed)

        try:
            write_starting_facts(table, vid, facts, dry_run=False)
            n_written += 1
        except Exception as exc:
            # ConditionalCheckFailedException → row already has startingFacts.
            if "ConditionalCheckFailedException" in type(exc).__name__:
                n_skipped += 1
            else:
                raise
        last_write_time = time.time()

    _print(f"[apply] wrote {n_written}, skipped {n_skipped} / {n_planned} planned")

    # Count-back: re-read every planned row consistently.
    n_confirmed = 0
    for row in rows:
        vid = row.get("vehicleId", "")
        if not vid:
            continue
        resp = table.get_item(Key={"vehicleId": vid}, ConsistentRead=True)
        if "startingFacts" in resp.get("Item", {}):
            n_confirmed += 1

    if n_written + n_skipped != n_planned:
        _print(
            f"[apply] COUNT-BACK MISMATCH: "
            f"written={n_written} skipped={n_skipped} planned={n_planned}",
            file=sys.stderr,
        )
        sys.exit(1)

    # W3: exit non-zero when confirmed rows ≠ planned rows.
    # Catches writes acknowledged without error but not persisted to the table.
    # Mutation: ``if n_confirmed != n_planned:`` → ``if False:``
    # → test_apply_count_back_confirmed_mismatch_raises fails (DID NOT RAISE).
    if n_confirmed != n_planned:
        _print(
            f"[apply] COUNT-BACK MISMATCH: "
            f"confirmed={n_confirmed} planned={n_planned} (writes not persisted)",
            file=sys.stderr,
        )
        sys.exit(1)

    _print(f"[apply] count-back: {n_confirmed} rows carry startingFacts (of {n_planned})")
    return n_written, n_skipped


def main(argv: list[str] | None = None) -> None:
    """CLI entry point — dry run by default; requires --apply to write.

    Spec § D1: 'dry run by default; --apply required to write.'
    Task 2.1b: staging dry run over ALL managed rows in cms-{stage}-storage-vehicles.
    --apply: runs the apply batch — backup, rate-limited write loop, count-back verify.

    The process guard is installed BEFORE any client is created so no mutating
    AWS call can escape the dry run.
    """
    parser = argparse.ArgumentParser(
        description="Correct vehicle startingFacts (dry run by default)."
    )
    # Batch dry-run args (task 2.1b)
    parser.add_argument("--stage", default="staging", help="Stage (e.g. staging)")
    parser.add_argument("--workgroup", default=None,
                        help="Athena workgroup (default: cms-{stage}-analytics)")
    parser.add_argument("--athena-output", dest="athena_output", default=None,
                        help="Athena results S3 prefix")
    # Legacy single-vehicle correction args (kept for backward compat with existing tests)
    parser.add_argument("--table", default="", help="(legacy) DynamoDB table name")
    parser.add_argument("--vehicle-id", dest="vehicle_id", default="",
                        help="(legacy) Single vehicle ID to correct")
    parser.add_argument("--field", action="append", default=[],
                        help="(legacy) field=value pairs")
    parser.add_argument("--apply", action="store_true", default=False,
                        help="Actually write (default: dry run only)")
    parser.add_argument("--backup-dir", dest="backup_dir",
                        default=os.path.expanduser("~/cms-backups"),
                        help="Local directory for the pre-write row backup")
    args = parser.parse_args(argv)

    # N-S1: --vehicle-id, --field, and --table are refused at the CLI level.
    # The apply guard admits attribute_not_exists only; corrections use attribute_exists.
    # Call correct_starting_facts() directly for named-field corrections (spec § D1).
    # Mutation: remove this check → flags silently ignored →
    #   individual flag tests never see SystemExit(2) → fail.
    if args.vehicle_id or args.field or args.table:
        print(
            "error: --vehicle-id, --field, and --table are not wired to the CLI guard; "
            "call correct_starting_facts() directly (spec § D1).",
            file=sys.stderr,
        )
        sys.exit(2)

    stage = args.stage
    workgroup = args.workgroup or f"cms-{stage}-analytics"
    # S7: use the workgroup's configured output location; no invented bucket.
    # Enrollment passes no ResultConfiguration; the workgroup handles it.
    output_location = args.athena_output or None

    if args.apply:
        # Install the apply guard BEFORE any client is built so no write outside
        # the allowlist can escape — including during client construction.
        # Decision 5 (2026-10-23 ~00:05Z): guard on before _build_clients.
        # Mutation: move this block below _build_clients() →
        #   test_main_apply_installs_guard_before_clients fails.
        _vehicles_table = f"cms-{stage}-storage-vehicles"
        # N-W3 fix: prefix derived from _build_vehicle_identity_sql_prefix (no hand copy).
        _athena_sql_prefix = _build_vehicle_identity_sql_prefix(stage)
        _backup_key_prefix = f"vehicle-starting-facts-backups/{stage}/"
        _backup_bucket_prefix = f"cms-{stage}-transform-manifests-"
        import readonly_guard as _rg
        _rg.install_apply_guard(
            vehicles_table=_vehicles_table,
            update_condition="attribute_not_exists(startingFacts)",
            athena_sql_prefix=_athena_sql_prefix,
            backup_bucket_prefix=_backup_bucket_prefix,
            backup_key_prefix=_backup_key_prefix,
        )

        table, athena = _build_clients(stage)
        rows: list[dict] = []
        scan_kwargs: dict = {"ConsistentRead": True}
        while True:
            resp = table.scan(**scan_kwargs)
            rows.extend(resp.get("Items", []))
            lek = resp.get("LastEvaluatedKey")
            if not lek:
                break
            scan_kwargs = {"ConsistentRead": True, "ExclusiveStartKey": lek}

        valid_vins: list[str] = [
            (r.get("vin") or r.get("vehicleId") or "")
            for r in rows
            if (r.get("vin") or r.get("vehicleId") or "") and
            _VIN_RE.fullmatch(r.get("vin") or r.get("vehicleId") or "")
        ]
        vi_by_vin: dict[str, dict] = {}
        if valid_vins:
            sql = _build_vehicle_identity_sql(stage, valid_vins)
            for vi_row in _run_athena_query(athena, sql, workgroup, output_location):
                _v = vi_row.get("vin") or ""
                _kwh = vi_row.get("battery_pack_kwh") or ""
                _isd = vi_row.get("in_service_date") or ""
                if _v:
                    _entry: dict = {}
                    if _kwh:
                        _entry["battery_pack_kwh"] = Decimal(_kwh)
                    if _isd:
                        _entry["in_service_date"] = _isd
                    if _entry:
                        # N3-S3: refuse duplicate rows, matching enrollment's fetch_dimensions.
                        if _v in vi_by_vin:
                            raise ValueError(
                                f"more than one ADP dimension row for VIN {_v!r}; "
                                "refusing (enrollment raises on the same condition)"
                            )
                        vi_by_vin[_v] = _entry

        # Get account ID for S3 bucket naming (same as seed_decoder_and_campaign.py).
        import boto3 as _boto3
        account_id = _boto3.client("sts", region_name="us-west-2").get_caller_identity()["Account"]
        region = "us-west-2"
        bucket = _s3_backup_bucket(stage, region, account_id)
        stamp = int(time.time())
        s3_key = f"vehicle-starting-facts-backups/{stage}/apply-{stamp}.json"
        local_path = os.path.join(
            args.backup_dir, f"vehicle-starting-facts-{stage}-apply-{stamp}.json"
        )

        # Guard is already installed (install_apply_guard above).

        s3_client = _boto3.client("s3", region_name=region)
        _apply_batch(
            table, s3_client, rows, vi_by_vin,
            local_path, bucket, s3_key,
        )
        return

    print("[dry-run] no writes will be made (pass --apply to write)")

    # Install the dry-run guard BEFORE any client creation.
    # It admits reads + exactly the one SELECT; all other writes are refused.
    # Mutation: move this below _build_clients() → guard not yet active when
    # clients are created → test_main_dry_run_installs_guard_before_clients fails.
    # N-W3 fix: prefix derived from _build_vehicle_identity_sql_prefix (no hand copy).
    _athena_sql_prefix_dr = _build_vehicle_identity_sql_prefix(stage)
    import readonly_guard as _rg
    _rg.install_dry_run_guard(athena_sql_prefix=_athena_sql_prefix_dr)

    # Build clients — must come AFTER guard installation.
    table, athena = _build_clients(stage)

    # Scan ALL rows in the vehicles table (these are the "managed rows").
    # Source: spec § D1 "4,250 managed rows and the persona/CS demo rows";
    # research/build-facts.md "scan of all 4,250 managed rows".
    rows: list[dict] = []
    scan_kwargs: dict = {"ConsistentRead": True}
    while True:
        resp = table.scan(**scan_kwargs)
        rows.extend(resp.get("Items", []))
        lek = resp.get("LastEvaluatedKey")
        if not lek:
            break
        scan_kwargs = {"ConsistentRead": True, "ExclusiveStartKey": lek}

    # Per-field counts.
    n_total = len(rows)
    n_already_facts = sum(1 for r in rows if "startingFacts" in r)
    # N-W2: all lineup rows where vehicleType or fuelType would change.
    # Uses body_type_to_vehicle_type for the display form ("suv" → "SUV", etc.).
    # Only rows whose model is in the lineup are counted; off-lineup rows are
    # counted in n_non_lineup below.
    # Mutation: hardcode 0 or skip body_type_to_vehicle_type → exact-count test fails.
    n_vt_ft_change = sum(
        1 for r in rows
        if (_m := r.get("model")) in _MODEL_BODY_TYPE
        and (
            r.get("vehicleType") != body_type_to_vehicle_type(_MODEL_BODY_TYPE[_m])
            or r.get("fuelType") != _MODEL_POWERTRAIN.get(_m)
        )
    )
    # N-W2: rows whose model is not in the Meridian lineup.
    # startingFacts will omit bodyType/powertrain for these.
    n_non_lineup = sum(
        1 for r in rows if r.get("model") not in _MODEL_BODY_TYPE
    )
    # N3-W1: n_adp_date and n_no_date computed after vi_by_vin_dr is built (below).
    # Seeded fields: odometer OR mileage (writers.md: seed scripts write both;
    # simulator reads 'mileage'; build-facts.md scan found 104 via mileage).
    n_odometer = sum(1 for r in rows if "odometer" in r or "mileage" in r)
    n_fuel_level = sum(1 for r in rows if "fuelLevel" in r)
    n_battery_soh = sum(1 for r in rows if "batterySoh" in r)
    n_battery_kwh = sum(1 for r in rows if "batteryCapacityKwh" in r)

    # Read battery sizes from ADP vehicle_identity via one Athena query.
    # Source script: enroll_demo_fleets_stage1.py (dimension_sql / run_athena pattern).
    valid_vins: list[str] = []
    for r in rows:
        v = r.get("vin") or r.get("vehicleId") or ""
        if v and _VIN_RE.fullmatch(v):
            valid_vins.append(v)

    vi_by_vin_dr: dict[str, dict] = {}
    if valid_vins:
        sql = _build_vehicle_identity_sql(stage, valid_vins)
        vi_rows = _run_athena_query(athena, sql, workgroup, output_location)
        for vi_row in vi_rows:
            _v = vi_row.get("vin") or ""
            _kwh = vi_row.get("battery_pack_kwh") or ""
            _isd = vi_row.get("in_service_date") or ""
            if _v:
                _entry: dict = {}
                if _kwh:
                    _entry["battery_pack_kwh"] = Decimal(_kwh)
                if _isd:
                    _entry["in_service_date"] = _isd
                if _entry:
                    # N3-S3: refuse duplicate rows, matching enrollment's fetch_dimensions.
                    if _v in vi_by_vin_dr:
                        raise ValueError(
                            f"more than one ADP dimension row for VIN {_v!r}; "
                            "refusing (enrollment raises on the same condition)"
                        )
                    vi_by_vin_dr[_v] = _entry

    # N3-W1 fix: split by whether ADP actually has an in_service_date for this VIN.
    # "rows taking ADP in-service date" = no purchaseDate AND ADP has in_service_date.
    # "rows with no in-service date"    = no purchaseDate AND ADP has no in_service_date.
    # Spec :325: "≤103 rows, counted by the dry run." (the first count; rerun after fix.)
    _isd_vins = {v for v, d in vi_by_vin_dr.items() if "in_service_date" in d}
    n_adp_date = sum(
        1 for r in rows
        if not (r.get("purchaseDate") or None)
        and (r.get("vin") or r.get("vehicleId") or "") in _isd_vins
    )
    n_no_date = sum(
        1 for r in rows
        if not (r.get("purchaseDate") or None)
        and (r.get("vin") or r.get("vehicleId") or "") not in _isd_vins
    )

    print(f"  stage                                     : {stage}")
    print(f"  rows scanned                              : {n_total}")
    print(f"  rows already carrying startingFacts       : {n_already_facts}")
    print(f"  lineup vehicleType/fuelType would change  : {n_vt_ft_change}")
    print(f"  rows with model not in lineup             : {n_non_lineup}")
    print(f"  rows taking ADP in-service date           : {n_adp_date}")
    print(f"  rows with no in-service date              : {n_no_date}")
    print(f"  rows with seeded odometer/mileage         : {n_odometer}")
    print(f"  rows with seeded fuelLevel                : {n_fuel_level}")
    print(f"  rows with seeded batterySoh               : {n_battery_soh}")
    print(f"  rows with seeded batteryCapacityKwh       : {n_battery_kwh}")
    print(f"  VINs found in ADP vehicle_identity        : {len(vi_by_vin_dr)}")


if __name__ == "__main__":
    import sys as _sys
    _sys.exit(main())
