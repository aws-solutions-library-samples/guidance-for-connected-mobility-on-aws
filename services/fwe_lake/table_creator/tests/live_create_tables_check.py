# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Live check: the table creator's real CreateTable calls against real Glue and S3.

Issue ``issues/2026-12-05-fwe-lake-table-creator-iceberg-table-type``: every unit test stubs Glue,
and Glue (not botocore) refused the first staging deploy's CreateTable. This runs the handler
itself, unchanged, against a scratch Glue database:

1. Refuses unless LIVE_TESTS=1, and refuses if the scratch database already exists, if the bucket
   holds any object or has versioning on, or later (after Create) if the tables Glue lists in the
   scratch database differ from this script's four (so cleanup covers every table the handler creates).
2. Creates the scratch database.
3. Runs ``handler`` with RequestType Create (creates signal_samples, location_samples,
   sample_errors and, since FWE parity stage 4, active_dtc_snapshots through Glue's Iceberg
   CreateTable; Glue writes the metadata JSON to S3). active_dtc_snapshots carries the Iceberg
   list column active_dtc_codes, which no read-only check can prove Glue accepts (stage 4 plan D-2).
4. Runs ``handler`` with RequestType Update (every table now exists: the AlreadyExists path reads
   the real get_table answer and the real metadata JSON and must find no difference).
5. Asserts, per table: TableType EXTERNAL_TABLE, Parameters.table_type ICEBERG, metadata_location
   under s3://<bucket>/<prefix>/metadata/, and _prefix_has_metadata() sees it (the F6.1 ghost-table
   guard depends on that exact prefix; review-fix-tc-cycle1 W1); and the metadata JSON carries spec
   D3's four table properties (review-fix-name-cycle1 S1). For active_dtc_snapshots it also prints
   the type Glue reports for active_dtc_codes and asserts it maps through ``_glue_type`` to the
   handler's own type, and that the metadata field is an optional Iceberg list of optional strings
   (``required`` and ``element-required`` as the handler sends them). Prints the
   metadata object count per prefix after Create and after Update (informational, S4).
6. Deletes the four Glue tables but keeps their S3 metadata, runs Create again, and asserts the
   handler refuses with the "already contains Iceberg metadata" RuntimeError (the guard fires).
7. Always cleans up: deletes every table Glue lists in the scratch database, the database, and every
   object under the four prefixes it wrote; then confirms the database is gone and the whole bucket
   is empty.

Usage (D-2: a fresh, empty, unversioned scratch bucket created for the run and deleted after it;
the script refuses any other). PYTHONPATH puts the Lambda's bundled boto3 first, so the
handler runs with the SDK the Lambda runs:

    LIVE_TESTS=1 AWS_DEFAULT_REGION=us-west-2 \\
      PYTHONPATH=deployment/stacks/.build/fwe_lake_table_creator python3 \\
      services/fwe_lake/table_creator/tests/live_create_tables_check.py \\
      --bucket <bucket> --database cms_staging_fwe_lake_selftest

Exit 0 = both handler runs succeeded and cleanup is complete.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

import boto3

_PREFIXES = ("signal_samples/", "location_samples/", "errors/", "active_dtc_snapshots/")
_TABLES = ("signal_samples", "location_samples", "sample_errors", "active_dtc_snapshots")
_PREFIX_OF = {"signal_samples": "signal_samples", "location_samples": "location_samples",
              "sample_errors": "errors", "active_dtc_snapshots": "active_dtc_snapshots"}
# FWE parity stage 4 (T11.4, plan D-2): the list-typed column whose Glue acceptance only a real
# CreateTable can prove.
_LIST_TABLE, _LIST_COLUMN = "active_dtc_snapshots", "active_dtc_codes"


def _glue_tables(glue, catalog: str, database: str) -> list[str]:
    """Every table name in the scratch database, as Glue lists it (paginated)."""
    names: list[str] = []
    for page in glue.get_paginator("get_tables").paginate(CatalogId=catalog, DatabaseName=database):
        names += [t["Name"] for t in page.get("TableList", [])]
    return names


def _list_column_findings(h, glue_table: dict, metadata: dict) -> tuple[list[str], str]:
    """Check the list column as Glue and the Iceberg metadata report it.

    Returns (problems, glue_reported_type). Glue's StorageDescriptor type must map through the
    handler's ``_glue_type`` to the same Hive type as the handler's own column definition (that
    is what the Update path's idempotent compare relies on), and the metadata JSON's field must be
    an optional Iceberg list of optional strings, as the handler sends it (review-d2-livecheck-cycle1
    S2: a required field or element would pass the name/type compare and fail at the writer's first
    null). ``element-id`` is not compared: Glue may reassign it.
    """
    bad: list[str] = []
    expected = next(c for c in h._DTC_COLUMNS if c["Name"] == _LIST_COLUMN)
    cols = {c["Name"]: c.get("Type") for c in glue_table.get("StorageDescriptor", {}).get("Columns", [])}
    reported = cols.get(_LIST_COLUMN)
    if reported is None:
        bad.append(f"{_LIST_TABLE}: Glue reports no {_LIST_COLUMN} column (columns {sorted(cols)})")
    elif h._glue_type(reported) != h._glue_type(expected["Type"]):
        bad.append(f"{_LIST_TABLE}: Glue type {reported!r} maps to {h._glue_type(reported)!r}, "
                   f"handler expects {h._glue_type(expected['Type'])!r}")
    schemas = metadata.get("schemas") or [metadata.get("schema", {})]
    current = next((s for s in schemas if s.get("schema-id") == metadata.get("current-schema-id")), schemas[-1])
    field = next((f for f in current.get("fields", []) if f.get("name") == _LIST_COLUMN), None)
    ftype = (field or {}).get("type")
    if not isinstance(ftype, dict) or ftype.get("type") != "list" or ftype.get("element") != "string":
        bad.append(f"{_LIST_TABLE}: metadata field {_LIST_COLUMN} type {ftype!r} is not list<string>")
    else:
        if field.get("required") is not expected["Required"]:
            bad.append(f"{_LIST_TABLE}: metadata field {_LIST_COLUMN} required={field.get('required')!r}, "
                       f"handler sends {expected['Required']!r}")
        if ftype.get("element-required") is not expected["Type"]["element-required"]:
            bad.append(f"{_LIST_TABLE}: metadata element-required={ftype.get('element-required')!r}, "
                       f"handler sends {expected['Type']['element-required']!r}")
    return bad, str(reported)


def _objects(s3, bucket: str, prefix: str) -> list[str]:
    keys: list[str] = []
    for page in s3.get_paginator("list_objects_v2").paginate(Bucket=bucket, Prefix=prefix):
        keys += [o["Key"] for o in page.get("Contents", [])]
    return keys


def main() -> int:
    if os.environ.get("LIVE_TESTS") != "1":
        print("SKIP: set LIVE_TESTS=1 to run (writes to Glue and S3)")
        return 2
    ap = argparse.ArgumentParser()
    ap.add_argument("--bucket", required=True)
    ap.add_argument("--database", required=True)
    a = ap.parse_args()
    if "selftest" not in a.database:
        print("STOP: the scratch database name must contain 'selftest'")
        return 1

    glue, s3 = boto3.client("glue"), boto3.client("s3")
    catalog = boto3.client("sts").get_caller_identity()["Account"]
    bucket_region = s3.get_bucket_location(Bucket=a.bucket).get("LocationConstraint") or "us-east-1"
    if glue.meta.region_name != bucket_region:
        print(f"STOP: Glue client region {glue.meta.region_name} != bucket region {bucket_region}")
        return 1
    print(f"boto3 {boto3.__version__} from {boto3.__file__}")
    try:
        glue.get_database(CatalogId=catalog, Name=a.database)
        print(f"STOP: database {a.database} already exists (a previous run left it?)")
        return 1
    except glue.exceptions.EntityNotFoundException:
        pass
    for p in _PREFIXES:
        if _objects(s3, a.bucket, p):
            print(f"STOP: s3://{a.bucket}/{p} is not empty")
            return 1
    # Plan D-2 runs against a fresh scratch bucket: the whole bucket must be empty and unversioned
    # (noncurrent versions would survive delete_objects unseen; review-d2-livecheck-cycle1 S3).
    if s3.list_objects_v2(Bucket=a.bucket, MaxKeys=1).get("KeyCount", 0):
        print(f"STOP: s3://{a.bucket} is not empty (use a fresh scratch bucket)")
        return 1
    if s3.get_bucket_versioning(Bucket=a.bucket).get("Status") in ("Enabled", "Suspended"):
        print(f"STOP: s3://{a.bucket} has versioning on (use a fresh unversioned scratch bucket)")
        return 1

    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    import handler as h  # noqa: E402  (the real table creator)

    os.environ.update({"DATABASE_NAME": a.database, "BUCKET_NAME": a.bucket, "CATALOG_ID": catalog})
    event = {"StackId": "live-check", "RequestId": "live-check", "LogicalResourceId": "TableCreator",
             "ResourceType": "Custom::FweLakeTables", "ResourceProperties": {}}
    ok, cleanup_errors = False, []
    # Outside the try: if another run created the database in the meantime, this raises and the
    # cleanup below never touches a database this run did not create (review-d2-livecheck-cycle1 S4).
    glue.create_database(CatalogId=catalog, DatabaseInput={"Name": a.database,
                         "Description": "scratch: live_create_tables_check.py (deleted at the end)"})
    print(f"created database {a.database}")
    try:
        print("Create:", json.dumps(h.handler({**event, "RequestType": "Create"}, None)))
        # The handler's tables as Glue lists them must be exactly this script's (cleanup covers
        # them; review-d2-livecheck-cycle1 W1 (b)).
        in_glue = set(_glue_tables(glue, catalog, a.database))
        if in_glue != set(_TABLES):
            raise RuntimeError(f"the handler created {sorted(in_glue)}, this script expects {sorted(_TABLES)}")
        meta_after_create = {p: len(_objects(s3, a.bucket, f"{p}metadata/")) for p in _PREFIXES}
        print("Update:", json.dumps(h.handler({**event, "RequestType": "Update",
                                               "PhysicalResourceId": "fwe-lake-tables"}, None)))
        meta_after_update = {p: len(_objects(s3, a.bucket, f"{p}metadata/")) for p in _PREFIXES}
        # Informational (review-fix-name-cycle1 S4): does Update's CreateTable on an existing table
        # leave extra metadata files behind?
        print(f"  metadata objects after Create {meta_after_create}, after Update {meta_after_update}")
        bad = []
        list_checked = False
        for t in _TABLES:
            tb = glue.get_table(CatalogId=catalog, DatabaseName=a.database, Name=t)["Table"]
            params, prefix = tb.get("Parameters", {}), _PREFIX_OF[t]
            loc = params.get("metadata_location") or ""
            print(f"  {t}: TableType={tb.get('TableType')} table_type={params.get('table_type')} "
                  f"metadata_location={loc}")
            if tb.get("TableType") != "EXTERNAL_TABLE":
                bad.append(f"{t}: TableType {tb.get('TableType')}")
            if str(params.get("table_type", "")).upper() != "ICEBERG":
                bad.append(f"{t}: table_type {params.get('table_type')}")
            if not loc.startswith(f"s3://{a.bucket}/{prefix}/metadata/"):
                bad.append(f"{t}: metadata_location {loc!r} not under {prefix}/metadata/")
            if not h._prefix_has_metadata(s3, a.bucket, prefix):
                bad.append(f"{t}: _prefix_has_metadata({prefix!r}) is False")
            # Spec D3's table properties must reach the Iceberg metadata, not be dropped silently
            # (review-fix-name-cycle1 S1; populate-otf.html notes Data Catalog limits on properties).
            if loc.startswith("s3://"):
                props = h._fetch_iceberg_metadata(s3, loc).get("properties", {})
                missing = {k: v for k, v in h._TABLE_PROPERTIES.items() if props.get(k) != v}
                print(f"  {t}: D3 properties in metadata: "
                      f"{'all 4' if not missing else 'MISSING/DIFFERENT ' + json.dumps(missing)}")
                if missing:
                    bad.append(f"{t}: metadata properties differ from D3: "
                               f"{ {k: props.get(k) for k in missing} }")
                if t == _LIST_TABLE:
                    meta = h._fetch_iceberg_metadata(s3, loc)
                    list_bad, reported = _list_column_findings(h, tb, meta)
                    fields = (meta.get("schemas") or [meta.get("schema", {})])[-1].get("fields", [])
                    print(f"  {t}: Glue reports {_LIST_COLUMN} as {reported!r}; metadata field "
                          f"{json.dumps([f for f in fields if f.get('name') == _LIST_COLUMN])}")
                    bad += list_bad
                    list_checked = True
            elif t == _LIST_TABLE:
                bad.append(f"{t}: no metadata_location, so the list column can't be checked")
        if not list_checked:  # review-d2-livecheck-cycle1 S1
            bad.append(f"the {_LIST_TABLE}.{_LIST_COLUMN} check never ran")
        # Ghost-table guard (F6.1 W2): tables gone from Glue, metadata kept in S3 -> Create refuses.
        for t in _TABLES:
            glue.delete_table(CatalogId=catalog, DatabaseName=a.database, Name=t)
        try:
            h.handler({**event, "RequestType": "Create"}, None)
            bad.append("guard: Create over existing metadata did not refuse")
        except RuntimeError as e:
            if "already" not in str(e) or "Iceberg metadata" not in str(e):
                bad.append(f"guard: unexpected RuntimeError: {e}")
            else:
                print("guard: Create over existing metadata refused (as designed)")
        if bad:
            print("ASSERTIONS FAILED:", bad)
        ok = not bad
    finally:
        try:
            leftover = set(_glue_tables(glue, catalog, a.database))
        except Exception as e:
            leftover = set()
            cleanup_errors.append(f"get_tables: {e}")
        for t in sorted(set(_TABLES) | leftover):
            try:
                glue.delete_table(CatalogId=catalog, DatabaseName=a.database, Name=t)
            except glue.exceptions.EntityNotFoundException:
                pass
            except Exception as e:  # keep cleaning up; report at the end
                cleanup_errors.append(f"delete_table {t}: {e}")
        try:
            glue.delete_database(CatalogId=catalog, Name=a.database)
        except Exception as e:
            cleanup_errors.append(f"delete_database: {e}")
        for p in _PREFIXES:
            try:
                keys = _objects(s3, a.bucket, p)
                for i in range(0, len(keys), 1000):
                    r = s3.delete_objects(Bucket=a.bucket,
                                          Delete={"Objects": [{"Key": k} for k in keys[i:i + 1000]]})
                    cleanup_errors += [f"delete {e['Key']}: {e['Code']}" for e in r.get("Errors", [])]
                if _objects(s3, a.bucket, p):
                    cleanup_errors.append(f"s3://{a.bucket}/{p} still has objects")
            except Exception as e:
                cleanup_errors.append(f"cleanup s3://{a.bucket}/{p}: {e}")
        # The bucket was empty at the start, so anything left now is this run's (an unlisted
        # prefix included; review-d2-livecheck-cycle1 S3).
        try:
            rest = _objects(s3, a.bucket, "")
            if rest:
                cleanup_errors.append(f"s3://{a.bucket} still holds {len(rest)} objects, e.g. {rest[:3]}")
        except Exception as e:
            cleanup_errors.append(f"list s3://{a.bucket}: {e}")
        try:
            glue.get_database(CatalogId=catalog, Name=a.database)
            cleanup_errors.append(f"database {a.database} still exists")
        except glue.exceptions.EntityNotFoundException:
            pass
        print("cleanup:", "complete" if not cleanup_errors else cleanup_errors)
    if ok and not cleanup_errors:
        print("PASS live_create_tables_check")
        return 0
    print("FAIL live_create_tables_check")
    return 1


if __name__ == "__main__":
    sys.exit(main())
