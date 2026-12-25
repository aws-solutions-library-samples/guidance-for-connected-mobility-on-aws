"""Custom-resource Lambda: create Glue Iceberg tables for the FWE sample lake.

Spec: 2026-12-01-fwe-every-sample-stored T2.3

CDK custom_resources.Provider contract (F5.1 Fix 1):
  The Lambda is the on_event_handler for a CDK custom_resources.Provider, NOT a
  bare CustomResource.  The Provider's framework Lambda wraps this handler:
    - Invokes this function with the CloudFormation event
    - Forwards the return dict as the SUCCESS response to CloudFormation
    - Catches exceptions and sends FAILED to CloudFormation

  On success: return {"PhysicalResourceId": ..., "Data": {...}}
  On failure: raise an exception — Provider framework sends FAILED

  NEVER return {"Status": "FAILED", ...} — that is the bare-CustomResource protocol.
  With a bare CustomResource the Lambda returns to its invoker, not to CloudFormation's
  pre-signed URL, and the deployment hangs for an hour before timing out.

CloudFormation RequestType semantics:
  Create / Update — idempotent: an existing table with the same schema (column
                    names and types) is treated as success; a differing schema
                    fails the deployment with the difference described.
  Delete          — no-op; tables and data are retained per spec D5.

Environment variables (set by the FweLakeTables CDK construct):
  DATABASE_NAME  — Glue database name, e.g. "cms_staging_fwe_lake"
  BUCKET_NAME    — lake S3 bucket name (no s3:// prefix)
  CATALOG_ID     — AWS account ID

boto3 version:
  The Lambda asset bundles boto3==1.43.105 (same pin as the iot_lifecycle_lambda
  precedent in modules/cms_ui/source/handlers/iot_lifecycle_events/requirements.txt).
  The runtime's boto3 predates CreateIcebergTableInput; using the runtime's SDK
  would silently accept the request but fail server-side.

Schema source: spec D3.  Column IDs are 1-based, stable — Iceberg uses them as
the durable identity of each field across schema evolutions.

Iceberg → Glue type mapping (F5.1 Fix 3):
  Glue returns Hive types in StorageDescriptor.Columns for Iceberg tables.
  Source: queried adp_staging_cms_ingest.trips (read-only, 2026-12-02):
    timestamptz → timestamp  (observed for start_time, end_time, etc.)
    long        → bigint     (observed for duration_ms)
  _ICEBERG_TO_GLUE_TYPE encodes this mapping; _expected_columns uses Glue types
  so that the idempotent compare succeeds for an unchanged schema on Update.
"""
from __future__ import annotations

import json
import logging
import os
from typing import Any

import boto3
import botocore.loaders

logger = logging.getLogger(__name__)
logger.setLevel(logging.INFO)


# ---------------------------------------------------------------------------
# Iceberg → Glue (Hive) type mapping (F5.1 Fix 3)
# ---------------------------------------------------------------------------

# Glue reports column types from StorageDescriptor.Columns using Hive types,
# not Iceberg types.  Without this mapping the idempotent compare would always
# see a "mismatch" for timestamptz/long columns even when the schema is unchanged.
#
# Source: `aws glue get-table --region us-east-1 \
#          --database-name adp_staging_cms_ingest --name trips` (read-only, 2026-12-02).
# Observed: start_time → timestamp (not timestamptz), duration_ms → bigint (not long).
# All other types in our schema (string, int, double) are identical in both systems.
_ICEBERG_TO_GLUE_TYPE: dict[str, str] = {
    "timestamptz": "timestamp",
    "long":        "bigint",
}


def _glue_type(iceberg_type: str | dict) -> str:
    """Return the Hive/Glue StorageDescriptor type for a given Iceberg type.

    Handles both string types (timestamptz → timestamp, long → bigint),
    raw Iceberg list strings (list<X> → array<X>), and dict types
    (Iceberg list → Glue array<element>).

    Glue may return raw Iceberg list strings (e.g. ``list<string>``) for a
    table that was created with CreateIcebergTableInput but has never had a
    writer commit data to it.  Map those to the equivalent Hive array type so
    the idempotent schema compare does not raise a false positive.

    Used when building _expected_columns so that the idempotent schema compare
    matches what Glue returns from get_table().
    """
    if isinstance(iceberg_type, dict):
        # Iceberg list type: {"type": "list", "element": "string", ...}
        if iceberg_type.get("type") == "list":
            return f"array<{iceberg_type['element']}>"
        return str(iceberg_type)  # fallback for unrecognised complex types
    # Raw Iceberg list string returned by Glue for an uncommitted table:
    # list<element_type> → array<element_type>
    if isinstance(iceberg_type, str) and iceberg_type.startswith("list<") and iceberg_type.endswith(">"):
        return f"array<{iceberg_type[5:-1]}>"
    return _ICEBERG_TO_GLUE_TYPE.get(iceberg_type, iceberg_type)


# ---------------------------------------------------------------------------
# Iceberg table schema (spec D3)
# 14 columns shared by signal_samples and location_samples.
# ---------------------------------------------------------------------------

_SAMPLE_COLUMNS: list[dict[str, Any]] = [
    {"Id": 1,  "Name": "vehicle_id",           "Type": "string",      "Required": False},
    {"Id": 2,  "Name": "vin",                   "Type": "string",      "Required": False},
    {"Id": 3,  "Name": "signal_id",             "Type": "int",         "Required": False},
    {"Id": 4,  "Name": "signal_name",           "Type": "string",      "Required": False},
    {"Id": 5,  "Name": "value_double",          "Type": "double",      "Required": False},
    {"Id": 6,  "Name": "value_string",          "Type": "string",      "Required": False},
    {"Id": 7,  "Name": "sample_time",           "Type": "timestamptz", "Required": False},
    {"Id": 8,  "Name": "collection_event_time", "Type": "timestamptz", "Required": False},
    {"Id": 9,  "Name": "received_time",         "Type": "timestamptz", "Required": False},
    {"Id": 10, "Name": "collection_event_id",   "Type": "long",        "Required": False},
    {"Id": 11, "Name": "campaign_sync_id",      "Type": "string",      "Required": False},
    {"Id": 12, "Name": "campaign_name",         "Type": "string",      "Required": False},
    {"Id": 13, "Name": "decoder_sync_id",       "Type": "string",      "Required": False},
    {"Id": 14, "Name": "writer_version",        "Type": "string",      "Required": False},
]

# sample_errors: same 14 columns plus error_reason
_ERROR_COLUMNS: list[dict[str, Any]] = _SAMPLE_COLUMNS + [
    {"Id": 15, "Name": "error_reason", "Type": "string", "Required": False},
]

# active_dtc_snapshots: 9 columns (spec D4).
# active_dtc_codes uses an Iceberg list type (Glue: array<string>).
_DTC_COLUMNS: list[dict[str, Any]] = [
    {"Id": 1, "Name": "vehicle_id",       "Type": "string",      "Required": False},
    {"Id": 2, "Name": "vin",              "Type": "string",      "Required": False},
    {"Id": 3, "Name": "snapshot_time",    "Type": "timestamptz", "Required": False},
    {"Id": 4, "Name": "received_time",    "Type": "timestamptz", "Required": False},
    # Iceberg list type; Glue reports this column as array<string>.
    {"Id": 5, "Name": "active_dtc_codes",
     "Type": {"type": "list", "element-id": 101, "element": "string", "element-required": False},
     "Required": False},
    {"Id": 6, "Name": "campaign_sync_id", "Type": "string",      "Required": False},
    {"Id": 7, "Name": "campaign_name",    "Type": "string",      "Required": False},
    {"Id": 8, "Name": "decoder_sync_id",  "Type": "string",      "Required": False},
    {"Id": 9, "Name": "writer_version",   "Type": "string",      "Required": False},
]

# Sort order: (vehicle_id, signal_name, sample_time) = IDs 1, 4, 7
_SORT_FIELDS = [
    {"SourceId": 1, "Transform": "identity", "Direction": "asc", "NullOrder": "nulls-last"},
    {"SourceId": 4, "Transform": "identity", "Direction": "asc", "NullOrder": "nulls-last"},
    {"SourceId": 7, "Transform": "identity", "Direction": "asc", "NullOrder": "nulls-last"},
]

# Sort order for active_dtc_snapshots: (vehicle_id, snapshot_time) = IDs 1, 3
_DTC_SORT_FIELDS = [
    {"SourceId": 1, "Transform": "identity", "Direction": "asc", "NullOrder": "nulls-last"},
    {"SourceId": 3, "Transform": "identity", "Direction": "asc", "NullOrder": "nulls-last"},
]

# Iceberg table properties (spec D3)
_TABLE_PROPERTIES = {
    "write.parquet.compression-codec": "zstd",
    "write.target-file-size-bytes": "134217728",
    "write.metadata.delete-after-commit.enabled": "true",
    "write.metadata.previous-versions-max": "100",
}


def _make_signal_table(name: str, bucket_name: str) -> dict[str, Any]:
    """Build the CreateTable kwargs for signal_samples or location_samples.

    Partition: day(sample_time) → field name "sample_time_day" (SourceId 7).

    _expected_columns uses Glue/Hive types (via _glue_type) so the idempotent
    compare matches what get_table() returns from an existing Iceberg table.
    """
    prefix = name  # "signal_samples" or "location_samples"
    return {
        "name": name,
        # No TableInput: the table is named by CreateTable's top-level Name, and Glue builds it from
        # CreateIcebergTableInput alone. With a TableInput, Glue takes the table from TableInput
        # instead and refused each form tried on 2026-12-05: {Name} ("Iceberg table type has to be
        # EXTERNAL_TABLE"), + TableType ("Location information cannot be null while creating an
        # iceberg table"), + StorageDescriptor.Location ("Table metadata information present at
        # multiple parts of input request"). botocore accepts all of them; only the service refuses
        # (issues/2026-12-05-fwe-lake-table-creator-iceberg-table-type).
        # F6.1 Warning 2: prefix used by _create_or_verify_table to guard against
        # creating a fresh table over existing metadata.
        "_location_prefix": prefix,
        "open_table_format_input": {
            "IcebergInput": {
                "MetadataOperation": "CREATE",
                "Version": "2",
                "CreateIcebergTableInput": {
                    "Location": f"s3://{bucket_name}/{prefix}/",
                    "Schema": {
                        "SchemaId": 0,
                        "Type": "struct",
                        "Fields": _SAMPLE_COLUMNS,
                    },
                    "PartitionSpec": {
                        "Fields": [
                            {
                                "SourceId": 7,
                                "FieldId": 1000,
                                "Transform": "day",
                                "Name": "sample_time_day",
                            }
                        ]
                    },
                    "WriteOrder": {
                        "OrderId": 1,
                        "Fields": _SORT_FIELDS,
                    },
                    "Properties": _TABLE_PROPERTIES,
                },
            }
        },
        # Schema fingerprint used for idempotency comparison.
        # Uses _glue_type() so types match what Glue returns in StorageDescriptor.Columns
        # (Hive types: "timestamp" for timestamptz, "bigint" for long).
        "_expected_columns": [(c["Name"], _glue_type(c["Type"])) for c in _SAMPLE_COLUMNS],
    }


def _make_errors_table(bucket_name: str) -> dict[str, Any]:
    """Build the CreateTable kwargs for sample_errors.

    Partition: day(received_time) → field name "received_time_day" (SourceId 9).
    """
    return {
        "name": "sample_errors",
        # No TableInput: see _make_signal_table.
        # F6.1 Warning 2: prefix used by prefix guard check.
        "_location_prefix": "errors",
        "open_table_format_input": {
            "IcebergInput": {
                "MetadataOperation": "CREATE",
                "Version": "2",
                "CreateIcebergTableInput": {
                    "Location": f"s3://{bucket_name}/errors/",
                    "Schema": {
                        "SchemaId": 0,
                        "Type": "struct",
                        "Fields": _ERROR_COLUMNS,
                    },
                    "PartitionSpec": {
                        "Fields": [
                            {
                                "SourceId": 9,
                                "FieldId": 1000,
                                "Transform": "day",
                                "Name": "received_time_day",
                            }
                        ]
                    },
                    "WriteOrder": {
                        "OrderId": 1,
                        "Fields": _SORT_FIELDS,
                    },
                    "Properties": _TABLE_PROPERTIES,
                },
            }
        },
        # Uses _glue_type() — same rationale as _make_signal_table.
        "_expected_columns": [(c["Name"], _glue_type(c["Type"])) for c in _ERROR_COLUMNS],
    }


def _make_dtc_table(bucket_name: str) -> dict[str, Any]:
    """Build the CreateTable kwargs for active_dtc_snapshots.

    9 columns (spec D4).  active_dtc_codes is an Iceberg list<string>;
    Glue reports it as array<string>.
    Partition: day(snapshot_time) → field name "snapshot_time_day" (SourceId 3).
    """
    prefix = "active_dtc_snapshots"
    return {
        "name": "active_dtc_snapshots",
        # No TableInput: see _make_signal_table (2b's staging step 1 retries, 2026-12-05).
        "_location_prefix": prefix,
        "open_table_format_input": {
            "IcebergInput": {
                "MetadataOperation": "CREATE",
                "Version": "2",
                "CreateIcebergTableInput": {
                    "Location": f"s3://{bucket_name}/{prefix}/",
                    "Schema": {
                        "SchemaId": 0,
                        "Type": "struct",
                        "Fields": _DTC_COLUMNS,
                    },
                    "PartitionSpec": {
                        "Fields": [
                            {
                                "SourceId": 3,  # snapshot_time
                                "FieldId": 1000,
                                "Transform": "day",
                                "Name": "snapshot_time_day",
                            }
                        ]
                    },
                    "WriteOrder": {
                        "OrderId": 1,
                        "Fields": _DTC_SORT_FIELDS,
                    },
                    "Properties": _TABLE_PROPERTIES,
                },
            }
        },
        # _glue_type maps: timestamptz→timestamp, list<string>→array<string>
        "_expected_columns": [(c["Name"], _glue_type(c["Type"])) for c in _DTC_COLUMNS],
    }


def _check_boto3_model() -> None:
    """Verify boto3's Glue service model contains CreateIcebergTableInput.

    Fails with a clear message so a Lambda with a too-old boto3 is caught at
    deploy time, not silently at the first CreateTable call.
    """
    loader = botocore.loaders.Loader()
    service_model = loader.load_service_model("glue", "service-2")
    shapes = service_model.get("shapes", {})
    if "CreateIcebergTableInput" not in shapes:
        raise RuntimeError(
            "boto3 Glue model is missing the CreateIcebergTableInput shape. "
            "The bundled boto3 version does not support "
            "OpenTableFormatInput.IcebergInput.CreateIcebergTableInput. "
            "Update boto3 in services/fwe_lake/table_creator/requirements.txt."
        )
    if "OpenTableFormatInput" not in shapes:
        raise RuntimeError(
            "boto3 Glue model is missing the OpenTableFormatInput shape. "
            "Update boto3 in services/fwe_lake/table_creator/requirements.txt."
        )
    logger.info(
        "boto3 Glue model has OpenTableFormatInput.IcebergInput.CreateIcebergTableInput ✓"
    )


def _prefix_has_metadata(
    s3_client: Any, bucket_name: str, prefix: str
) -> bool:
    """Return True if the S3 prefix already contains Iceberg metadata/ objects.

    Used to detect a "ghost" table: a previous deploy created the table and
    wrote metadata, but the Glue database was later deleted (e.g. cdk destroy
    without RETAIN).  In that state CreateTable would succeed, producing a fresh
    empty catalog entry at the same prefix — the orphan-file optimizer then
    deletes every existing data file not referenced by the new metadata, losing
    all retained data.

    The handler role has s3:ListBucket on the lake bucket (via HandlerRole).

    F6.1 Warning 2: refuse to create a fresh table over a prefix that already
    holds metadata/ objects.  The operator must re-register the existing table
    instead (see error message below).
    """
    # List at most 1 key with the prefix to avoid scanning the whole bucket.
    resp = s3_client.list_objects_v2(
        Bucket=bucket_name,
        Prefix=f"{prefix}/metadata/",
        MaxKeys=1,
    )
    return bool(resp.get("Contents"))


def _get_existing_table_data(
    glue_client: Any, catalog_id: str, database_name: str, table_name: str
) -> tuple[list[tuple[str, str]], str | None] | None:
    """Return (columns, metadata_location) for the existing table, or None if not found.

    ``columns`` is a list of (name, type) pairs using the types Glue reports
    (Hive types: "timestamp" for Iceberg timestamptz, "bigint" for long).
    ``metadata_location`` is the value of ``Table.Parameters.metadata_location``
    if present, otherwise None — used for partition / sort-order compare.
    """
    try:
        resp = glue_client.get_table(
            CatalogId=catalog_id,
            DatabaseName=database_name,
            Name=table_name,
        )
    except glue_client.exceptions.EntityNotFoundException:
        return None
    table = resp["Table"]
    cols = table.get("StorageDescriptor", {}).get("Columns", [])
    metadata_location: str | None = table.get("Parameters", {}).get("metadata_location")
    return [(c["Name"], c["Type"]) for c in cols], metadata_location


def _fetch_iceberg_metadata(s3_client: Any, metadata_location: str) -> dict[str, Any]:
    """Fetch and parse an Iceberg metadata JSON file from S3.

    ``metadata_location`` must be an ``s3://bucket/key`` URL.
    Exposed at module level so tests can monkeypatch it.
    """
    # Strip leading "s3://"
    without_scheme = metadata_location[5:]
    bucket, key = without_scheme.split("/", 1)
    response = s3_client.get_object(Bucket=bucket, Key=key)
    return json.loads(response["Body"].read().decode("utf-8"))


def _verify_iceberg_metadata(
    s3_client: Any,
    metadata_location: str,
    table_def: dict[str, Any],
    database_name: str,
    table_name: str,
) -> None:
    """Compare partition spec, sort order, and location from the Iceberg metadata JSON.

    Fetches the metadata JSON at ``metadata_location`` and verifies three properties
    against ``table_def``:
      1. ``location`` — the table's S3 root (trailing slash normalised).
      2. Partition field names — from ``partition-spec[*].name`` or
         ``partition-specs[default-spec-id].fields[*].name``.
      3. Sort order source IDs — from the ``sort-orders`` entry identified by
         ``default-sort-order-id``; only source IDs are compared (transform,
         direction, and null-order are not checked).

    Raises ValueError with a description if any differ.
    """
    metadata = _fetch_iceberg_metadata(s3_client, metadata_location)

    iceberg_input = (
        table_def["open_table_format_input"]["IcebergInput"]["CreateIcebergTableInput"]
    )

    # 1. Location check
    expected_location = iceberg_input["Location"].rstrip("/")
    actual_location = metadata.get("location", "").rstrip("/")
    if actual_location != expected_location:
        raise ValueError(
            f"Table {database_name}.{table_name} location changed: "
            f"existing={actual_location!r}, expected={expected_location!r}."
        )

    # 2. Partition field name check
    expected_partition_names = [
        f["Name"] for f in iceberg_input["PartitionSpec"]["Fields"]
    ]
    # Iceberg v2: "partition-specs" list with "default-spec-id"
    # Iceberg v1: "partition-spec" direct list
    specs_v2 = metadata.get("partition-specs")
    if specs_v2:
        default_id = metadata.get("default-spec-id", 0)
        spec_obj = next(
            (s for s in specs_v2 if s.get("spec-id") == default_id), specs_v2[0]
        )
        partition_fields = spec_obj.get("fields", [])
    else:
        partition_fields = metadata.get("partition-spec", [])
    actual_partition_names = [f["name"] for f in partition_fields]

    if actual_partition_names != expected_partition_names:
        raise ValueError(
            f"Table {database_name}.{table_name} partition spec changed: "
            f"existing field names={actual_partition_names!r}, "
            f"expected={expected_partition_names!r}. "
            "A partition change requires migrating data to the new partition layout; "
            "deploy cannot proceed automatically."
        )

    # 3. Sort order source-id check
    expected_sort_source_ids = [f["SourceId"] for f in iceberg_input["WriteOrder"]["Fields"]]
    sort_orders = metadata.get("sort-orders", [])
    # Find the first meaningful sort order (order-id > 0 is the non-trivial one)
    actual_sort_fields: list[dict] = []
    default_order_id = metadata.get("default-sort-order-id")
    for order in sort_orders:
        # Format v2 names the table's sort order; fall back to the first non-trivial one.
        if default_order_id is not None:
            if order.get("order-id") == default_order_id:
                actual_sort_fields = order.get("fields", [])
                break
        elif order.get("order-id", 0) > 0:
            actual_sort_fields = order.get("fields", [])
            break
    actual_sort_source_ids = [f.get("source-id") for f in actual_sort_fields]

    if actual_sort_source_ids != expected_sort_source_ids:
        raise ValueError(
            f"Table {database_name}.{table_name} sort order changed: "
            f"existing source-ids={actual_sort_source_ids!r}, "
            f"expected={expected_sort_source_ids!r}."
        )


def _create_or_verify_table(
    glue_client: Any,
    catalog_id: str,
    database_name: str,
    table_def: dict[str, Any],
    s3_client: Any | None = None,
) -> None:
    """Create a table or verify the existing one has the expected schema.

    F6.1 Warning 2: when the table is not found in Glue AND the S3 prefix
    already holds Iceberg metadata/ objects (from a previous deployment that
    was later torn down without RETAIN), refuse to create a fresh empty table.
    Creating a fresh catalog entry over existing data would cause the orphan-file
    optimizer to delete every data file the new catalog doesn't reference.  The
    operator must re-register the existing metadata instead.

    F8.2 Warning 1: map BOTH sides through _glue_type() before comparing so that
    Iceberg types (long, timestamptz) returned by Glue for a newly-created table
    with no committed writer are not spuriously flagged as a mismatch.  Compare
    by column name (dict) so a column-order difference is logged but not raised.

    Fail-closed: an Iceberg table in Glue always carries metadata_location, so
    both metadata_location and s3_client are required; a missing metadata_location
    or s3_client raises RuntimeError rather than skipping the metadata compare.

    Raises ValueError if the existing schema or partition spec differs from expected.
    Raises RuntimeError for unexpected catalog inconsistency.
    """
    name = table_def["name"]
    expected_cols = table_def["_expected_columns"]
    table_location_prefix = table_def["_location_prefix"]

    try:
        glue_client.create_table(
            CatalogId=catalog_id,
            DatabaseName=database_name,
            Name=name,  # top-level Name, no TableInput (see _make_signal_table)
            OpenTableFormatInput=table_def["open_table_format_input"],
        )
        logger.info("Created Glue Iceberg table %s.%s", database_name, name)
    except glue_client.exceptions.AlreadyExistsException:
        logger.info(
            "Table %s.%s already exists; verifying schema matches", database_name, name
        )
        existing_data = _get_existing_table_data(
            glue_client, catalog_id, database_name, name
        )
        if existing_data is None:
            raise RuntimeError(
                f"Table {database_name}.{name} raised AlreadyExistsException but "
                "get_table returned EntityNotFoundException; catalog is inconsistent."
            )
        existing_cols, metadata_location = existing_data

        # Map BOTH sides through _glue_type so Iceberg-native types (long,
        # timestamptz) returned by Glue for a table with no committed writer
        # compare equal to the Hive-mapped _expected_columns.
        # Compare as a dict so column-order differences are not raised (probe
        # ORDER-ONLY: reversed-but-identical columns must not raise).
        existing_dict = {n: _glue_type(t) for n, t in existing_cols}
        expected_dict = dict(expected_cols)  # already Hive types via _glue_type

        if existing_dict != expected_dict:
            # Identify type or presence differences by column name.
            all_names = sorted(set(existing_dict) | set(expected_dict))
            diffs = [
                f"{n!r}: existing={existing_dict.get(n)!r}, expected={expected_dict.get(n)!r}"
                for n in all_names
                if existing_dict.get(n) != expected_dict.get(n)
            ]
            raise ValueError(
                f"Table {database_name}.{name} already exists with a DIFFERENT schema. "
                "To apply a schema change, re-register the table from its existing "
                "Iceberg metadata (call Glue CreateTable with table_type=ICEBERG and "
                f"metadata_location pointing to the metadata.json in the "
                f"s3://<bucket>/{table_location_prefix}/metadata/ prefix) or use the "
                "Iceberg schema-evolution API to evolve the live table in place. "
                f"Difference: {'; '.join(diffs)}"
            )

        # Log order differences for operator visibility without raising.
        existing_order = list(existing_dict.keys())
        expected_order = [n for n, _ in expected_cols]
        if existing_order != expected_order:
            logger.info(
                "Table %s.%s columns are in a different order (order-only difference, "
                "schema is unchanged): existing=%s",
                database_name, name, existing_order,
            )

        # Compare partition spec, sort order, and location from Iceberg metadata JSON.
        # Fail closed: an Iceberg table in Glue always carries metadata_location, so a
        # table without it is not the table this stack created, and skipping the check
        # would pass a table whose partition layout the retention job can't use.
        if not metadata_location:
            raise RuntimeError(
                f"Table {database_name}.{name} exists but has no "
                "Parameters.metadata_location, so it is not an Iceberg table. "
                "Remove or rename it before deploying."
            )
        if s3_client is None:
            raise RuntimeError(
                f"Table {database_name}.{name} exists; an S3 client is required to "
                "compare its partition spec, sort order and location."
            )
        _verify_iceberg_metadata(
            s3_client, metadata_location, table_def, database_name, name
        )

        logger.info(
            "Table %s.%s schema matches expected ✓", database_name, name
        )


def handler(event: dict[str, Any], context: Any) -> dict[str, Any]:
    """CDK custom_resources.Provider on_event_handler entry point.

    Returns {"PhysicalResourceId": ..., "Data": {...}} on success.
    Raises an exception on failure — the Provider framework catches it and
    sends FAILED to CloudFormation.

    Do NOT return {"Status": "FAILED", ...} — that is the bare-CustomResource
    protocol.  This Lambda is invoked by the Provider's framework Lambda, not
    by CloudFormation directly.
    """
    logger.info("Event: %s", json.dumps(event))
    request_type = event["RequestType"]
    physical_id = event.get("PhysicalResourceId", "fwe-lake-tables")

    if request_type == "Delete":
        # Tables and data are retained per spec D5.
        logger.info("Delete event: tables retained, data stays (spec D5).")
        return {"PhysicalResourceId": physical_id}

    # Create and Update both run the idempotent table-creation logic.
    database_name = os.environ["DATABASE_NAME"]
    bucket_name = os.environ["BUCKET_NAME"]
    catalog_id = os.environ["CATALOG_ID"]

    _check_boto3_model()

    glue_client = boto3.client("glue")
    s3_client = boto3.client("s3")

    table_defs = [
        _make_signal_table("signal_samples", bucket_name),
        _make_signal_table("location_samples", bucket_name),
        _make_errors_table(bucket_name),
        _make_dtc_table(bucket_name),
    ]

    for table_def in table_defs:
        name = table_def["name"]
        prefix = table_def["_location_prefix"]

        # F6.1 Warning 2: before attempting CreateTable, check whether the prefix
        # already holds Iceberg metadata/ objects.  If it does but no Glue table
        # exists, the database was likely deleted while the RETAIN bucket kept data.
        # Creating a fresh empty catalog entry here causes the orphan-file optimizer
        # to delete every existing data file not known to the new metadata.
        #
        # _prefix_has_metadata is a module-level function so tests can monkeypatch it.
        try:
            glue_client.get_table(
                CatalogId=catalog_id,
                DatabaseName=database_name,
                Name=name,
            )
            # Table exists in Glue — _create_or_verify_table handles schema check.
        except glue_client.exceptions.EntityNotFoundException:
            # Table not in Glue.  Check whether metadata files already exist in S3.
            if _prefix_has_metadata(s3_client, bucket_name, prefix):
                raise RuntimeError(
                    f"Table {database_name}.{name} does not exist in the Glue catalog "
                    f"but its S3 prefix s3://{bucket_name}/{prefix}/metadata/ already "
                    "contains Iceberg metadata objects.  Creating a fresh catalog entry "
                    "here would cause the orphan-file optimizer to delete existing data "
                    "files.  To recover, call Glue CreateTable with table_type=ICEBERG "
                    "and metadata_location pointing to the metadata.json in "
                    f"s3://{bucket_name}/{prefix}/metadata/, or use Iceberg's "
                    "register_table on the same path."
                )

        _create_or_verify_table(
            glue_client, catalog_id, database_name, table_def,
            s3_client=s3_client,
        )

    logger.info("All 4 tables are present with the expected schema.")
    return {"PhysicalResourceId": "fwe-lake-tables", "Data": {}}
