# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Read-only vehicle identity scanner (spec § D6).

Usage::
    vehicle_identity_scan.py --stage STAGE --invariant
    vehicle_identity_scan.py --stage STAGE --expect-gone <ids-file>
    vehicle_identity_scan.py --stage STAGE --counts <output-file> --ids <ids-file>

ids-file accepts two shapes:
    {old_vehicleId: vin, ...}                              — simple dict (--ids / --expect-gone)
    [{"old": vehicleId, "new": vin, ...}]                  — list of objects (T1.2 cohort format)
    {"cohorts": {"N": [{"old": vehicleId, "new": vin, ...}]}}  — cohorts.json; requires --cohort N|all
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sys
from typing import Any, Iterator

import readonly_guard

# ---------------------------------------------------------------------------
# Public constants
# ---------------------------------------------------------------------------

# Each entry is (table_name_suffix, attr_path).
# An empty table_name_suffix matches any table.
# "simulations" means tolerate the attr only in tables whose name ends with "simulations".
OPAQUE_HISTORY_ATTRS: frozenset[tuple[str, str]] = frozenset({
    ("", "tripId"),
    ("", "eventId"),
    ("", "alertId"),
    ("", "planId"),
    ("", "certSecretArn"),
    ("simulations", "config"),        # config attr in cms-<stage>-simulations
    ("", "campaignId"),
    # Fix 12: four surfaces outside D2 decided opaque by user (2026-10-29)
    ("iot-iot-topics", "topic_name"),          # MQTT topic registry; new-VIN rows appear after migration, old stay as history
    ("iot-iot-subscriptions", "topic_filter"), # per-client subscribe events; old rows stay listed as past subscriptions
    ("simulations", "planItem"),               # provenance label with 48 h TTL; all expire within two days of migration
    ("telematics-events", "alert_id"),         # copy of CMS alertId; moving it would break match with the CMS alert it names
    # Two more cms-<stage>-simulations run-record attrs decided opaque by the user (2026-11-04, PO prompt 253):
    # VEH-CS-DEMO-0067's live-tier FleetWise runs since 11-03 name its old id there.
    ("simulations", "vehicleIdForTrips"),      # drive run's trip-count key, read only by that run's /status; 24 h TTL
    ("simulations", "simulationId"),           # table key of live-agent runs (live-agent-<vin>-<planDate>-<sk>); 48 h TTL
    # The Connected Services feed cache (user, 2026-11-04, PO prompt 266): main_api's CS proxy caches CMS's own
    # subscription feed as one JSON string per subscription, with a 60 s TTL the reader enforces, and rewrites it
    # from the live feed on the next read. Its table is named cms-<stage>-storage-cs-feed-cache-<region>-<account>;
    # _is_opaque_path matches the suffix on the name without -<region>-<account>.
    ("storage-cs-feed-cache", "payload"),
})

# A trailing -<region>-<12-digit account> on a table name (global-namespace naming).
# _is_opaque_path strips this tail when matching entries in _REGION_ACCOUNT_OPAQUE_ATTRS only;
# other table-qualified entries are checked against the real table name without stripping.
_REGION_ACCOUNT_SUFFIX = re.compile(r"-[a-z]{2}(?:-gov)?-[a-z]+-\d+-\d{12}$")

# Entries in OPAQUE_HISTORY_ATTRS where the region-account strip applies.
# Today only the CS feed cache table carries a -<region>-<account> suffix.
# All other table-qualified entries match against the real table name only.
_REGION_ACCOUNT_OPAQUE_ATTRS: frozenset[tuple[str, str]] = frozenset({
    ("storage-cs-feed-cache", "payload"),
})

_PARALLEL_SEGMENTS = 32
_TABLE_PREFIXES = ("cms-", "vsa-", "dms-")


# ---------------------------------------------------------------------------
# Pure helpers (publicly exported for tests)
# ---------------------------------------------------------------------------

def walk_item(item: dict) -> list[tuple[str, str]]:
    """Recursively walk a DDB low-level typed item.

    Returns [(attr_path, string_value)] for every string leaf.
    Map traversal uses dot notation; list elements append '[]'.
    String Sets (SS) and Number Sets (NS, as strings) are also yielded.
    """
    results: list[tuple[str, str]] = []

    def _walk(typed_value: dict, prefix: str) -> None:
        if "S" in typed_value:
            results.append((prefix, typed_value["S"]))
        elif "SS" in typed_value:
            for v in typed_value["SS"]:
                results.append((prefix, v))
        elif "NS" in typed_value:
            for v in typed_value["NS"]:
                results.append((prefix, str(v)))
        elif "M" in typed_value:
            for k, v in typed_value["M"].items():
                _walk(v, f"{prefix}.{k}" if prefix else k)
        elif "L" in typed_value:
            for v in typed_value["L"]:
                _walk(v, f"{prefix}[]" if prefix else "[]")
        # N, BOOL, NULL, BS — ignored; scanner targets strings only.

    for attr, typed_value in item.items():
        _walk(typed_value, attr)

    return results


def is_whole_token(text: str, token: str) -> bool:
    """True iff *token* appears in *text* bounded by non-[A-Z0-9] or a string boundary.

    Matches the valuegrep.py TOK regex logic.
    """
    if not token:
        return False
    escaped = re.escape(token)
    pattern = r"(?:(?<=[^A-Z0-9])|^)" + escaped + r"(?=[^A-Z0-9]|$)"
    return bool(re.search(pattern, text))


def is_embedded(text: str, token: str) -> bool:
    """True iff *token* is a whole-token hit inside *text* AND *text* != *token*."""
    return is_whole_token(text, token) and text != token


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------

_VIN_RE = re.compile(r'^[A-HJ-NPR-Z0-9]{17}$')


def _load_ids(path: str, cohort: str | None = None) -> dict[str, str]:
    """Load an ids map; validate that all values are VINs.

    Supported shapes:
      {old_id: vin, ...}                                        — simple dict
      [{"old": old_id, "new": vin, ...}]                        — list of objects
      {"cohorts": {"N": [{"old": old_id, "new": vin, ...}]}}    — cohorts.json; requires *cohort* arg

    Each cohort value is a list of objects with at least "old" and "new" keys.

    Raises ValueError on invalid input (caller should exit 2).
    """
    with open(path) as f:
        data = json.load(f)

    if isinstance(data, dict):
        # Cohorts.json format: has a "cohorts" key whose value is a dict of lists.
        if "cohorts" in data and isinstance(data.get("cohorts"), dict):
            if cohort is None:
                raise ValueError(
                    f"{path!r} is cohorts.json format; "
                    "use --cohort N or --cohort all"
                )
            cohorts_map: dict = data["cohorts"]
            try:
                if cohort == "all":
                    result: dict[str, str] = {}
                    for c in cohorts_map.values():
                        result.update({entry["old"]: entry["new"] for entry in c})
                else:
                    if cohort not in cohorts_map:
                        raise ValueError(
                            f"cohort {cohort!r} not found in {path!r}; "
                            f"available: {sorted(cohorts_map)}"
                        )
                    result = {entry["old"]: entry["new"] for entry in cohorts_map[cohort]}
            except (KeyError, TypeError) as exc:
                raise ValueError(
                    f"malformed cohort entry in {path!r}: {exc}"
                ) from exc
        else:
            # Plain dict: {old_id: vin, ...}.  --cohort is not meaningful here.
            if cohort is not None:
                raise ValueError(
                    f"--cohort requires a cohorts.json file "
                    f"(expected a 'cohorts' key); got a plain dict in {path!r}"
                )
            result = dict(data)
    elif isinstance(data, list):
        if cohort is not None:
            raise ValueError(
                f"--cohort requires a cohorts.json file; got a list in {path!r}"
            )
        try:
            result = {entry["old"]: entry["new"] for entry in data}
        except (KeyError, TypeError) as exc:
            raise ValueError(
                f"malformed ids list entry in {path!r}: {exc}"
            ) from exc
    else:
        raise ValueError(
            f"Unsupported ids file format: {type(data).__name__}"
        )

    # Validate the resolved map.
    if not result:
        raise ValueError(f"ids map in {path!r} must be non-empty")
    for k, v in result.items():
        if not isinstance(k, str) or not k:
            raise ValueError(
                f"ids map key must be a non-empty string, got {k!r}"
            )
        if not _VIN_RE.fullmatch(str(v)):
            raise ValueError(
                f"ids map value for {k!r} must match VIN format "
                f"[A-HJ-NPR-Z0-9]{{17}}, got {v!r}"
            )
    return result


def _is_opaque_path(table: str, path: str) -> bool:
    """True if *path* in *table* falls within an OPAQUE_HISTORY_ATTRS entry.

    Each entry is (table_suffix, attr_path).  An empty suffix matches any
    table; a non-empty suffix must be a suffix of *table*.  For entries in
    _REGION_ACCOUNT_OPAQUE_ATTRS, *table* with a trailing -<region>-<account>
    removed (see _REGION_ACCOUNT_SUFFIX) is also tried; all other
    table-qualified entries are matched against the real table name only.
    """
    base = _REGION_ACCOUNT_SUFFIX.sub("", table)
    for table_frag, attr in OPAQUE_HISTORY_ATTRS:
        if table_frag:
            strip_ok = (table_frag, attr) in _REGION_ACCOUNT_OPAQUE_ATTRS
            if not (table.endswith(table_frag) or (strip_ok and base.endswith(table_frag))):
                continue
        if path == attr or path.startswith(attr + ".") or path.startswith(attr + "["):
            return True
    return False


def _build_token_pattern(tokens: set[str]) -> re.Pattern:
    """Return a compiled regex matching any token in *tokens* as a whole token.

    Uses the same boundary logic as :func:`is_whole_token`.
    Alternatives are sorted longest-first to prevent prefix shadowing.
    """
    alts = "|".join(re.escape(t) for t in sorted(tokens, key=len, reverse=True))
    return re.compile(
        r"(?:(?<=[^A-Z0-9])|^)(?:" + alts + r")(?=[^A-Z0-9]|$)"
    )


# Orphan-detection uses stricter [A-Za-z0-9] boundaries (prototype valuegrep.py),
# so that a 17-char uppercase run flanked by lowercase (e.g. inside base64 / PEM)
# is NOT reported as an orphan vehicle id.
_ORPHAN_BOUNDARY_START = r"(?:(?<=[^A-Za-z0-9])|^)"
_ORPHAN_BOUNDARY_END = r"(?=[^A-Za-z0-9]|$)"
_ORPHAN_VIN_PAT = re.compile(
    _ORPHAN_BOUNDARY_START + r"([A-HJ-NPR-Z0-9]{17})" + _ORPHAN_BOUNDARY_END
)
_ORPHAN_VEH_PAT = re.compile(
    _ORPHAN_BOUNDARY_START + r"(VEH-[A-Z0-9]+(?:-[A-Z0-9]+)*)" + _ORPHAN_BOUNDARY_END
)


def _truncate_token(token: str) -> str:
    """Return a privacy-safe shortened form of a vehicle identity token.

    VINs (17-char alphanumeric):  ``…`` + last 6 chars.
    All other tokens:             first 7 chars + ``…`` + last 2 chars.
    """
    if _VIN_RE.fullmatch(token):
        return f"…{token[-6:]}"
    return f"{token[:7]}…{token[-2:]}"


def _add_hit(
    bucket: dict[str, dict[str, Any]],
    table: str,
    path: str,
    matched_id: str,
    value: str,
) -> None:
    """Accumulate a hit into *bucket*[table][path] with count + capped examples."""
    entry = bucket.setdefault(table, {}).setdefault(
        path, {"count": 0, "examples": []}
    )
    entry["count"] += 1
    if len(entry["examples"]) < 3:
        entry["examples"].append(
            {"token": _truncate_token(matched_id), "vlen": len(value)}
        )


def _print_hit_summary(label: str, bucket: dict[str, dict[str, Any]]) -> None:
    """Print a human-readable summary of *bucket* (hits or embedded) to stdout."""
    if not bucket:
        print(f"{label}: none")
        return
    for table, paths in sorted(bucket.items()):
        for path, entry in sorted(paths.items()):
            count = entry["count"]
            examples = ", ".join(
                ex["token"] for ex in entry.get("examples", [])
            )
            print(f"  {label}  {table}  {path}  count={count}  examples=[{examples}]")


def _load_vehicle_sets(client: Any, stage: str) -> tuple[frozenset[str], frozenset[str]]:
    """Return (vehicleId_set, vin_set) from the vehicles table."""
    veh_table = f"cms-{stage}-storage-vehicles"
    vehicle_ids: set[str] = set()
    vins: set[str] = set()
    for item in _scan_table(client, veh_table):
        vid = item.get("vehicleId", {}).get("S")
        vin = item.get("vin", {}).get("S")
        if vid:
            vehicle_ids.add(vid)
        if vin:
            vins.add(vin)
    return frozenset(vehicle_ids), frozenset(vins)


def _list_stage_tables(client: Any, stage: str) -> list[str]:
    """Return every DynamoDB table matching a known stage prefix (paginated)."""
    prefixes = tuple(f"{p}{stage}-" for p in _TABLE_PREFIXES)
    tables: list[str] = []
    kwargs: dict = {}
    while True:
        response = client.list_tables(**kwargs)
        tables.extend(t for t in response.get("TableNames", []) if t.startswith(prefixes))
        last = response.get("LastEvaluatedTableName")
        if not last:
            break
        kwargs = {"ExclusiveStartTableName": last}
    return tables


def _scan_table(client: Any, table_name: str) -> Iterator[dict]:
    """Yield every DDB item from a table via 32 parallel segments.

    telemetry and trips tables receive a ProjectionExpression covering only
    the id-bearing attributes (vehicleId, vin) to limit data transfer.
    NOTE: ProjectionExpression limits what --expect-gone can see in those tables;
    regressions that write old ids into other attributes would not be detected.
    """
    from concurrent.futures import ThreadPoolExecutor, as_completed

    _PROJECTED = ("-storage-telemetry", "-storage-trips")
    proj_kw: dict = {}
    if any(table_name.endswith(s) for s in _PROJECTED):
        proj_kw = {
            "ProjectionExpression": "#vid, #vin",
            "ExpressionAttributeNames": {"#vid": "vehicleId", "#vin": "vin"},
        }

    def _scan_segment(seg: int) -> list[dict]:
        items: list[dict] = []
        kwargs: dict = {
            "TableName": table_name,
            "Segment": seg,
            "TotalSegments": _PARALLEL_SEGMENTS,
            **proj_kw,
        }
        while True:
            response = client.scan(**kwargs)
            items.extend(response.get("Items", []))
            last_key = response.get("LastEvaluatedKey")
            if not last_key:
                break
            kwargs["ExclusiveStartKey"] = last_key
        return items

    with ThreadPoolExecutor(max_workers=_PARALLEL_SEGMENTS) as pool:
        futures = [pool.submit(_scan_segment, i) for i in range(_PARALLEL_SEGMENTS)]
        for future in as_completed(futures):
            yield from future.result()


# ---------------------------------------------------------------------------
# Mode implementations
# ---------------------------------------------------------------------------

def _run_invariant(client: Any, stage: str) -> int:
    """--invariant: exit 1 if any vehicles row has vehicleId != vin."""
    veh_table = f"cms-{stage}-storage-vehicles"
    divergent_count = 0
    examples: list[str] = []
    for item in _scan_table(client, veh_table):
        vid = item.get("vehicleId", {}).get("S")
        vin = item.get("vin", {}).get("S")
        if vid is not None and vid != vin:
            divergent_count += 1
            if len(examples) < 3:
                examples.append(_truncate_token(vid))

    if divergent_count:
        print(f"invariant: {divergent_count} divergent row(s)  examples=[{', '.join(examples)}]")
        return 1
    print("invariant: ok (all vehicleId == vin)")
    return 0


def _run_expect_gone(
    client: Any,
    stage: str,
    ids_path: str,
    report_path: str | None = None,
    *,
    cohort: str | None = None,
) -> int:
    """--expect-gone: scan all tables; exit 1 if any old id appears (non-embedded,
    non-opaque); report embedded matches as information only.

    When *report_path* is given, write a JSON object:
        {"hits": {table: {path: {count, examples}}},
         "embedded": {table: {path: {count, examples}}},
         "orphans": {table: {path: {count, examples}}}}

    Hits are grouped by (table, path) in both the JSON report and stdout.
    """
    old_ids = set(_load_ids(ids_path, cohort=cohort).keys())
    tables = _list_stage_tables(client, stage)

    hits: dict[str, dict[str, Any]] = {}     # whole-token, non-opaque → failure
    embedded: dict[str, dict[str, Any]] = {} # embedded subset → labelled in report
    orphans: dict[str, dict[str, Any]] = {}  # unrecognised VINs/VEH- ids → info only

    old_pattern = _build_token_pattern(old_ids)

    # Load known vehicle identities for orphan detection (info only; no exit-code effect)
    known_vehicle_ids, known_vins = _load_vehicle_sets(client, stage)

    for table in tables:
        for item in _scan_table(client, table):
            for path, value in walk_item(item):
                if _is_opaque_path(table, path):
                    continue
                for m in old_pattern.finditer(value):
                    matched_id = m.group(0)
                    # All whole-token matches outside opaque attributes are violations.
                    _add_hit(hits, table, path, matched_id, value)
                    if value != matched_id:
                        _add_hit(embedded, table, path, matched_id, value)
                # Orphan detection (spec § D6 information only)
                for m in _ORPHAN_VIN_PAT.finditer(value):
                    token = m.group(1)
                    if token not in known_vins and token not in known_vehicle_ids:
                        _add_hit(orphans, table, path, token, value)
                for m in _ORPHAN_VEH_PAT.finditer(value):
                    token = m.group(1)
                    if token not in known_vehicle_ids:
                        _add_hit(orphans, table, path, token, value)

    if report_path is not None:
        with open(report_path, "w") as f:
            json.dump(
                {"hits": hits, "embedded": embedded, "orphans": orphans},
                f, sort_keys=True,
            )

    _print_hit_summary("hit", hits)
    if embedded:
        _print_hit_summary("embedded", embedded)

    return 1 if hits else 0


def _run_counts(
    client: Any,
    stage: str,
    ids_path: str,
    output_path: str,
    *,
    cohort: str | None = None,
) -> int:
    """--counts: write per-table per-car row counts to a JSON file.

    Output shape: {"<table>": {"<old_id>": {"old": n, "new": m}}}

    A row is counted once per car:
      - "old" if the car's old id appears anywhere (excluding opaque attrs and vin);
      - "new" if the VIN appears but the old id does NOT (i.e. old takes priority).
    This prevents double-counting rows that carry both identities (e.g. DMS rows
    with vehicle_id=old and vehicle_vin=VIN).

    Refuses (exit 2) when:
      - cms-<stage>-storage-vehicles is not among the discovered tables (wrong stage?)
      - output_path and ids_path resolve to the same file (would overwrite input)
    """
    # Guard: output path must differ from ids path
    if os.path.realpath(output_path) == os.path.realpath(ids_path):
        print(
            "error: --counts output path and --ids path must not be the same file",
            file=sys.stderr,
        )
        return 2

    id_map = _load_ids(ids_path, cohort=cohort)  # {old_id: vin}
    new_to_old = {v: k for k, v in id_map.items()}  # {vin: old_id}
    tables = sorted(_list_stage_tables(client, stage))

    # Guard: vehicles table must be discovered (wrong stage/region → empty scan)
    veh_table = f"cms-{stage}-storage-vehicles"
    if veh_table not in tables:
        print(
            f"error: vehicles table {veh_table!r} not found among listed tables; "
            "wrong stage or region?",
            file=sys.stderr,
        )
        return 2

    old_pattern = _build_token_pattern(set(id_map.keys()))
    vin_pattern = _build_token_pattern(set(id_map.values()))

    counts: dict[str, dict[str, dict[str, int]]] = {}

    for table in tables:
        for item in _scan_table(client, table):
            old_hits: set[str] = set()
            new_hits: set[str] = set()

            for path, value in walk_item(item):
                if _is_opaque_path(table, path):
                    continue
                if path == "vin":
                    continue

                for m in old_pattern.finditer(value):
                    matched = m.group(0)
                    if matched in id_map:
                        old_hits.add(matched)

                for m in vin_pattern.finditer(value):
                    matched = m.group(0)
                    if matched in new_to_old:
                        new_hits.add(new_to_old[matched])

            for old_id in old_hits:
                entry = counts.setdefault(table, {}).setdefault(old_id, {"old": 0, "new": 0})
                entry["old"] += 1
            # Count as new only if the car's old id was NOT found in this row.
            for old_id in new_hits - old_hits:
                entry = counts.setdefault(table, {}).setdefault(old_id, {"old": 0, "new": 0})
                entry["new"] += 1

    with open(output_path, "w") as f:
        json.dump(counts, f, sort_keys=True)

    # Stdout summary
    for table in sorted(counts):
        total_old = sum(v.get("old", 0) for v in counts[table].values())
        total_new = sum(v.get("new", 0) for v in counts[table].values())
        print(f"counts  {table}  old={total_old}  new={total_new}")

    return 0


# ---------------------------------------------------------------------------
# Client factory
# ---------------------------------------------------------------------------

def _make_client(region: str, stage: str | None = None) -> Any:
    """Build a read-only DynamoDB low-level client.

    Installs the process-level readonly guard before constructing the client
    so that any write operation on any boto3 client in this process raises
    ReadOnlyViolation.

    Uses a 32-connection pool (matching _PARALLEL_SEGMENTS) and adaptive
    retries to avoid connection-pool exhaustion under parallel segment scans.
    """
    import boto3
    from botocore.config import Config
    readonly_guard.install_process_guard()
    session = boto3.Session(region_name=region)
    config = Config(
        max_pool_connections=32,
        retries={"mode": "adaptive", "max_attempts": 10},
    )
    return session.client("dynamodb", config=config)


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------

def main(argv: list[str], *, _client_factory=_make_client) -> int:
    parser = argparse.ArgumentParser(
        prog="vehicle_identity_scan",
        description="Read-only vehicle identity scanner (spec § D6).",
    )
    parser.add_argument("--stage", required=True, help="Stage prefix (e.g. staging)")
    parser.add_argument("--ids", metavar="FILE",
                        help="JSON ids map; required with --counts")
    parser.add_argument("--cohort", metavar="N",
                        help="Cohort name or 'all'; required when ids file is cohorts.json")
    parser.add_argument("--region", default="us-west-2",
                        help="AWS region (default: us-west-2)")
    parser.add_argument("--report", metavar="FILE",
                        help="Write scan findings as JSON to FILE (--expect-gone only)")

    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument("--invariant", action="store_true",
                            help="Exit 1 if any vehicles row has vehicleId != vin")
    mode_group.add_argument("--expect-gone", metavar="FILE", dest="expect_gone",
                            help="Exit 1 if any old id appears outside opaque-history attrs")
    mode_group.add_argument("--counts", metavar="FILE",
                            help="Write per-car per-table row counts JSON to FILE")

    args = parser.parse_args(argv)

    region = args.region
    client = _client_factory(region=region, stage=args.stage)

    if args.report and not args.expect_gone:
        print("error: --report requires --expect-gone", file=sys.stderr)
        return 2

    try:
        if args.invariant:
            return _run_invariant(client, args.stage)

        if args.expect_gone:
            return _run_expect_gone(
                client, args.stage, args.expect_gone, args.report,
                cohort=args.cohort,
            )

        if args.counts:
            if not args.ids:
                parser.error("--counts requires --ids")
            return _run_counts(
                client, args.stage, args.ids, args.counts,
                cohort=args.cohort,
            )

    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2

    parser.error("specify one of --invariant, --expect-gone, --counts")
    return 1  # unreachable


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
