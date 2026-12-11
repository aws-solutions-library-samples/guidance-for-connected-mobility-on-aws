"""Tests for the FWE lake table-creator custom-resource Lambda handler.

Spec: 2026-12-01-fwe-every-sample-stored T2.3

Run:
  python3 -m pytest services/fwe_lake/table_creator/tests/test_handler.py -q

Uses botocore Stubber for all AWS interactions (no real AWS calls).
Uses botocore ParamValidator to verify the actual CreateTable request shape.

Mutation log — original T2.3 mutations:

  M1 (critical — OpenTableFormatInput nested inside TableInput):
     In handler._create_or_verify_table(), move the OpenTableFormatInput key
     inside the TableInput dict instead of passing it as a separate top-level
     kwarg to create_table(). Result: botocore raises ParamValidationError
     because TableInput has no OpenTableFormatInput field.
     → test_create_table_param_validator_rejects_opentableformat_inside_tableinput FAIL ✓ caught

  M2 (optimizer role — resource widened to "*"):
     In fwe_lake_tables._make_optimizer_role(), replace the scoped S3 resources
     with ["*"]. The construct test asserts the exact resource set.
     → test_optimizer_role_s3_resources_are_scoped FAIL ✓ caught

  M3 (wrong partition field name — "sample_day" instead of "sample_time_day"):
     In handler._make_signal_table(), change "sample_time_day" to "sample_day"
     in the PartitionSpec.Fields[0].Name.
     → test_signal_table_partition_field_name FAIL ✓ caught

Mutation log — F5.1 mutations (new):

  F5.1-M1 (bare CustomResource instead of Provider):
     In fwe_lake_tables.py, change service_token from provider.service_token back
     to handler_fn.function_arn (remove cr.Provider).
     → test_fwe_lake_tables.py::TestCustomResource::test_service_token_is_provider_not_handler
       FAIL ✓ caught (guard lives in construct tests; recorded here for completeness)

  F5.1-M2 (lowercase "strategy" key in add_property_override):
     In fwe_lake_tables.py, change ".IcebergConfiguration.Strategy" back to
     ".IcebergConfiguration.strategy" (lowercase).
     → test_fwe_lake_tables.py::TestTableOptimizers::test_compaction_strategy_key_is_pascalcase
       FAIL ✓ caught

  F5.1-M3 (compare on Iceberg types instead of Glue types):
     In handler._make_signal_table / _make_errors_table, change _expected_columns
     back to use c["Type"] directly (no _glue_type()) so it stores "timestamptz"
     and "long" instead of "timestamp" and "bigint".
     → TestIcebergToGlueTypeMapping::test_idempotent_update_with_glue_types_succeeds
       FAIL ✓ caught (AlreadyExistsException + "timestamp"/"bigint" from Glue → mismatch)
     → TestIcebergToGlueTypeMapping::test_expected_columns_use_glue_types FAIL ✓ caught
"""
from __future__ import annotations

import io
import json
import os
import sys
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock

import boto3
import botocore.exceptions
import botocore.loaders
import botocore.validate
import pytest
from botocore.stub import ANY, Stubber

# ── Path bootstrap ────────────────────────────────────────────────────────────
_HERE = Path(__file__).resolve().parent    # table_creator/tests/
_TABLE_CREATOR = _HERE.parent             # table_creator/

for _p in (str(_TABLE_CREATOR), str(_TABLE_CREATOR.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

from handler import (  # noqa: E402
    _ICEBERG_TO_GLUE_TYPE,
    _SAMPLE_COLUMNS,
    _ERROR_COLUMNS,
    _DTC_COLUMNS,
    _TABLE_PROPERTIES,
    _check_boto3_model,
    _create_or_verify_table,
    _fetch_iceberg_metadata,
    _glue_type,
    _make_errors_table,
    _make_signal_table,
    _make_dtc_table,
    _prefix_has_metadata,
    handler as lambda_handler,
)

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

_DATABASE = "cms_staging_fwe_lake"
_BUCKET = "cms-staging-fwe-lake-us-west-2-123456789012"
_CATALOG = "123456789012"

_BASE_EVENT = {
    "StackId": "arn:aws:cloudformation:us-west-2:123456789012:stack/test",
    "RequestId": "req-1234",
    "LogicalResourceId": "TableCreator",
    "PhysicalResourceId": "fwe-lake-tables",
}


def _make_event(request_type: str) -> dict[str, Any]:
    return {**_BASE_EVENT, "RequestType": request_type}


@pytest.fixture
def glue_client():
    """Real boto3 Glue client wrapped in a Stubber."""
    client = boto3.client("glue", region_name="us-west-2")
    return client


def _stub_already_exists(stubber: Stubber) -> None:
    """Stub create_table raising AlreadyExistsException."""
    stubber.add_client_error(
        "create_table",
        service_error_code="AlreadyExistsException",
        service_message="Table already exists",
    )


_PREFIX_BY_TABLE = {
    "signal_samples": "signal_samples",
    "location_samples": "location_samples",
    "sample_errors": "errors",
    "active_dtc_snapshots": "active_dtc_snapshots",
}


def _metadata_location_for(table_name: str) -> str:
    return f"s3://{_BUCKET}/{_PREFIX_BY_TABLE[table_name]}/metadata/00000-test.metadata.json"


def _v2_metadata_for_location(location: str) -> dict[str, Any]:
    """Iceberg format-v2 metadata, as Glue writes it, matching the table at ``location``."""
    prefix = location.split(f"s3://{_BUCKET}/", 1)[1].split("/", 1)[0]
    table_name = {v: k for k, v in _PREFIX_BY_TABLE.items()}[prefix]
    td = (_make_errors_table(_BUCKET) if table_name == "sample_errors"
          else _make_dtc_table(_BUCKET) if table_name == "active_dtc_snapshots"
          else _make_signal_table(table_name, _BUCKET))
    ice = td["open_table_format_input"]["IcebergInput"]["CreateIcebergTableInput"]
    return {
        "format-version": 2,
        "location": f"s3://{_BUCKET}/{prefix}",
        "default-spec-id": 0,
        "partition-specs": [{
            "spec-id": 0,
            "fields": [{"name": f["Name"], "transform": f["Transform"],
                        "source-id": f["SourceId"], "field-id": f["FieldId"]}
                       for f in ice["PartitionSpec"]["Fields"]],
        }],
        "default-sort-order-id": 1,
        "sort-orders": [
            {"order-id": 0, "fields": []},
            {"order-id": 1, "fields": [
                {"source-id": f["SourceId"], "transform": f["Transform"],
                 "direction": f["Direction"], "null-order": f["NullOrder"]}
                for f in ice["WriteOrder"]["Fields"]]},
        ],
    }


@pytest.fixture(autouse=True)
def _matching_iceberg_metadata(monkeypatch):
    """By default an existing table's metadata file matches its definition."""
    monkeypatch.setattr(
        "handler._fetch_iceberg_metadata",
        lambda s3c, loc: _v2_metadata_for_location(loc),
    )


def _stub_get_table(
    stubber: Stubber,
    table_name: str,
    columns: list[tuple[str, str]],
    metadata_location: str | None = "default",
) -> None:
    """Stub a get_table response with the given columns and an Iceberg metadata_location."""
    if metadata_location == "default":
        metadata_location = _metadata_location_for(table_name)
    table: dict[str, Any] = {
        "Name": table_name,
        "StorageDescriptor": {
            "Columns": [
                {"Name": n, "Type": t} for n, t in columns
            ]
        },
    }
    if metadata_location is not None:
        table["Parameters"] = {"metadata_location": metadata_location}
    stubber.add_response(
        "get_table",
        {
            "Table": table
        },
        expected_params={
            "CatalogId": _CATALOG,
            "DatabaseName": _DATABASE,
            "Name": table_name,
        },
    )


# ---------------------------------------------------------------------------
# 1. boto3 model check
# ---------------------------------------------------------------------------

class TestCheckBoto3Model:
    def test_installed_boto3_has_shape(self):
        """boto3 1.43.105 has CreateIcebergTableInput; must not raise."""
        _check_boto3_model()  # should pass silently

    def test_missing_shape_raises_runtime_error(self, monkeypatch):
        """If the boto3 model is missing the shape, RuntimeError is raised."""
        from unittest.mock import patch

        loader = botocore.loaders.Loader()
        real_model = loader.load_service_model("glue", "service-2")
        # Strip the shape to simulate an older boto3
        stripped = {**real_model}
        stripped["shapes"] = {
            k: v for k, v in real_model.get("shapes", {}).items()
            if k not in ("CreateIcebergTableInput", "OpenTableFormatInput")
        }
        with patch.object(
            botocore.loaders.Loader,
            "load_service_model",
            return_value=stripped,
        ):
            with pytest.raises(RuntimeError, match="missing the CreateIcebergTableInput"):
                _check_boto3_model()


# ---------------------------------------------------------------------------
# 2. Iceberg → Glue type mapping (F5.1 Fix 3)
# ---------------------------------------------------------------------------

class TestIcebergToGlueTypeMapping:
    """Tests for _ICEBERG_TO_GLUE_TYPE and _glue_type() (F5.1 Fix 3).

    Glue returns Hive types in StorageDescriptor.Columns for Iceberg tables.
    Without the mapping, an Update with an unchanged schema always fails:
    _expected_columns would have 'timestamptz'/'long' but Glue returns
    'timestamp'/'bigint' — the idempotent compare would always see a mismatch.

    Source: queried adp_staging_cms_ingest.trips (read-only, 2026-12-02).
    Observed: start_time → 'timestamp' (Iceberg timestamptz),
              duration_ms → 'bigint' (Iceberg long).
    """

    def test_timestamptz_maps_to_timestamp(self):
        """Mutation F5.1-M3: 'timestamptz' must map to 'timestamp'."""
        assert _glue_type("timestamptz") == "timestamp", (
            "Glue returns 'timestamp' for Iceberg timestamptz columns; "
            "mapping needed so idempotent Update succeeds on unchanged schema."
        )
        assert "timestamptz" in _ICEBERG_TO_GLUE_TYPE

    def test_long_maps_to_bigint(self):
        """Mutation F5.1-M3: 'long' must map to 'bigint'."""
        assert _glue_type("long") == "bigint", (
            "Glue returns 'bigint' for Iceberg long columns."
        )
        assert "long" in _ICEBERG_TO_GLUE_TYPE

    def test_string_unchanged(self):
        assert _glue_type("string") == "string"

    def test_int_unchanged(self):
        assert _glue_type("int") == "int"

    def test_double_unchanged(self):
        assert _glue_type("double") == "double"

    def test_expected_columns_use_glue_types(self):
        """Mutation F5.1-M3: _expected_columns must use Glue/Hive types, not Iceberg types.

        If _expected_columns stores 'timestamptz'/'long' (Iceberg), every Update
        triggers a 'schema mismatch' even when the schema is unchanged, because
        Glue returns 'timestamp'/'bigint' (Hive) in StorageDescriptor.Columns.
        """
        td = _make_signal_table("signal_samples", _BUCKET)
        type_map = dict(td["_expected_columns"])

        # timestamptz → timestamp (via _glue_type)
        for col_name in ("sample_time", "collection_event_time", "received_time"):
            assert type_map[col_name] == "timestamp", (
                f"{col_name} must be 'timestamp' in _expected_columns (Glue Hive type), "
                "not 'timestamptz' (Iceberg type). Mutation F5.1-M3: reverting to Iceberg "
                "types means every Update reports a spurious schema mismatch."
            )

        # long → bigint (via _glue_type)
        assert type_map["collection_event_id"] == "bigint", (
            "collection_event_id must be 'bigint' in _expected_columns (Glue Hive type), "
            "not 'long' (Iceberg type)."
        )

    def test_idempotent_update_with_glue_types_succeeds(self, glue_client):
        """Update with Glue-returned Hive types must NOT raise (unchanged schema).

        This is the regression test for F5.1 Fix 3.  Simulates what happens on
        a CloudFormation Update event: the table already exists and Glue returns
        StorageDescriptor.Columns with Hive types.

        Mutation F5.1-M3 (reverting _glue_type): _expected_columns has 'timestamptz'
        and 'long', but Glue returned 'timestamp'/'bigint' — mismatch → ValueError
        raised → this test FAILS ✓ caught.
        """
        td = _make_signal_table("signal_samples", _BUCKET)
        # Exactly what Glue returns for a table created with Iceberg types:
        actual_glue_cols = [
            ("vehicle_id",            "string"),
            ("vin",                   "string"),
            ("signal_id",             "int"),
            ("signal_name",           "string"),
            ("value_double",          "double"),
            ("value_string",          "string"),
            ("sample_time",           "timestamp"),    # Iceberg timestamptz → Hive timestamp
            ("collection_event_time", "timestamp"),    # Iceberg timestamptz → Hive timestamp
            ("received_time",         "timestamp"),    # Iceberg timestamptz → Hive timestamp
            ("collection_event_id",   "bigint"),       # Iceberg long → Hive bigint
            ("campaign_sync_id",      "string"),
            ("campaign_name",         "string"),
            ("decoder_sync_id",       "string"),
            ("writer_version",        "string"),
        ]
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "signal_samples", actual_glue_cols)
            # Must NOT raise — schema matches with Hive types on both sides
            _create_or_verify_table(glue_client, _CATALOG, _DATABASE, td, s3_client=MagicMock())


# ---------------------------------------------------------------------------
# 3. Table definition helpers
# ---------------------------------------------------------------------------

class TestTableDefinitions:
    def test_signal_table_has_14_columns(self):
        td = _make_signal_table("signal_samples", _BUCKET)
        fields = (
            td["open_table_format_input"]["IcebergInput"]
            ["CreateIcebergTableInput"]["Schema"]["Fields"]
        )
        assert len(fields) == 14

    def test_errors_table_has_15_columns(self):
        td = _make_errors_table(_BUCKET)
        fields = (
            td["open_table_format_input"]["IcebergInput"]
            ["CreateIcebergTableInput"]["Schema"]["Fields"]
        )
        assert len(fields) == 15

    def test_errors_table_has_error_reason_last(self):
        td = _make_errors_table(_BUCKET)
        fields = (
            td["open_table_format_input"]["IcebergInput"]
            ["CreateIcebergTableInput"]["Schema"]["Fields"]
        )
        assert fields[-1]["Name"] == "error_reason"
        assert fields[-1]["Type"] == "string"

    def test_signal_table_partition_field_name(self):
        """Mutation M3: wrong name 'sample_day' instead of 'sample_time_day' fails here."""
        for table_name in ("signal_samples", "location_samples"):
            td = _make_signal_table(table_name, _BUCKET)
            partition_fields = (
                td["open_table_format_input"]["IcebergInput"]
                ["CreateIcebergTableInput"]["PartitionSpec"]["Fields"]
            )
            assert len(partition_fields) == 1
            assert partition_fields[0]["Name"] == "sample_time_day", (
                f"Expected partition field name 'sample_time_day', "
                f"got {partition_fields[0]['Name']!r} — mutation M3 would put 'sample_day'"
            )
            assert partition_fields[0]["SourceId"] == 7  # sample_time
            assert partition_fields[0]["Transform"] == "day"

    def test_errors_table_partition_field_name(self):
        """sample_errors must partition by received_time_day (SourceId 9)."""
        td = _make_errors_table(_BUCKET)
        partition_fields = (
            td["open_table_format_input"]["IcebergInput"]
            ["CreateIcebergTableInput"]["PartitionSpec"]["Fields"]
        )
        assert len(partition_fields) == 1
        assert partition_fields[0]["Name"] == "received_time_day"
        assert partition_fields[0]["SourceId"] == 9  # received_time
        assert partition_fields[0]["Transform"] == "day"

    def test_location_table_prefix_is_location_samples(self):
        td = _make_signal_table("location_samples", _BUCKET)
        location = (
            td["open_table_format_input"]["IcebergInput"]
            ["CreateIcebergTableInput"]["Location"]
        )
        assert location == f"s3://{_BUCKET}/location_samples/", (
            f"location_samples must land at 's3://{_BUCKET}/location_samples/'"
        )

    def test_errors_table_prefix_is_errors(self):
        td = _make_errors_table(_BUCKET)
        location = (
            td["open_table_format_input"]["IcebergInput"]
            ["CreateIcebergTableInput"]["Location"]
        )
        assert location == f"s3://{_BUCKET}/errors/"

    def test_sort_order_is_vehicle_signal_time(self):
        """Sort order must be (vehicle_id=1, signal_name=4, sample_time=7)."""
        td = _make_signal_table("signal_samples", _BUCKET)
        fields = (
            td["open_table_format_input"]["IcebergInput"]
            ["CreateIcebergTableInput"]["WriteOrder"]["Fields"]
        )
        source_ids = [f["SourceId"] for f in fields]
        assert source_ids == [1, 4, 7], f"Expected [1,4,7], got {source_ids}"

    def test_iceberg_version_is_2(self):
        """Version '2' must be set in IcebergInput (not implied)."""
        for td in (
            _make_signal_table("signal_samples", _BUCKET),
            _make_errors_table(_BUCKET),
            _make_dtc_table(_BUCKET),
        ):
            version = td["open_table_format_input"]["IcebergInput"].get("Version")
            assert version == "2", f"Expected IcebergInput.Version='2', got {version!r}"

    def test_table_properties_present(self):
        """Required D3 table properties must be set on all four tables."""
        for td in (
            _make_signal_table("signal_samples", _BUCKET),
            _make_signal_table("location_samples", _BUCKET),
            _make_errors_table(_BUCKET),
            _make_dtc_table(_BUCKET),
        ):
            props = (
                td["open_table_format_input"]["IcebergInput"]
                ["CreateIcebergTableInput"]["Properties"]
            )
            assert props["write.parquet.compression-codec"] == "zstd"
            assert props["write.target-file-size-bytes"] == "134217728"
            assert props["write.metadata.delete-after-commit.enabled"] == "true"
            assert props["write.metadata.previous-versions-max"] == "100"

    def test_opentableformatinput_is_top_level_kwarg(self):
        """Mutation M1 guard: OpenTableFormatInput must be a top-level kwarg.

        If it were nested inside TableInput, botocore would raise
        ParamValidationError — this test verifies the dict key is at the
        top level of the create_table call kwargs, not inside 'TableInput'.
        """
        td = _make_signal_table("signal_samples", _BUCKET)
        # The table is named by CreateTable's top-level Name; a TableInput makes Glue take the
        # table from it instead (issues/2026-12-05-fwe-lake-table-creator-iceberg-table-type).
        assert "table_input" not in td, (
            "the table definition must not carry a TableInput (Glue refuses TableInput together "
            "with CreateIcebergTableInput)"
        )
        assert "open_table_format_input" in td, (
            "open_table_format_input must be a separate top-level key in the "
            "table definition dict (passed as a top-level kwarg to create_table)"
        )


# ---------------------------------------------------------------------------
# 4. ParamValidator: request shape validation
# ---------------------------------------------------------------------------

class TestParamValidator:
    """Use botocore's ParamValidator to verify the actual CreateTable request."""

    @pytest.fixture(scope="class")
    def operation_model(self):
        """Return the botocore model for Glue CreateTable."""
        session = botocore.session.get_session()
        service_model = session.get_service_model("glue")
        return service_model.operation_model("CreateTable")

    @pytest.fixture(scope="class")
    def validator(self):
        return botocore.validate.ParamValidator()

    def _build_request(self, table_def: dict[str, Any]) -> dict[str, Any]:
        return {
            "CatalogId": _CATALOG,
            "DatabaseName": _DATABASE,
            "Name": table_def["name"],
            "OpenTableFormatInput": table_def["open_table_format_input"],
        }

    def test_signal_samples_request_is_valid(self, operation_model, validator):
        td = _make_signal_table("signal_samples", _BUCKET)
        report = validator.validate(
            self._build_request(td), operation_model.input_shape
        )
        assert not report.has_errors(), (
            f"CreateTable request for signal_samples is invalid: {report}"
        )

    def test_location_samples_request_is_valid(self, operation_model, validator):
        td = _make_signal_table("location_samples", _BUCKET)
        report = validator.validate(
            self._build_request(td), operation_model.input_shape
        )
        assert not report.has_errors(), (
            f"CreateTable request for location_samples is invalid: {report}"
        )

    def test_sample_errors_request_is_valid(self, operation_model, validator):
        td = _make_errors_table(_BUCKET)
        report = validator.validate(
            self._build_request(td), operation_model.input_shape
        )
        assert not report.has_errors(), (
            f"CreateTable request for sample_errors is invalid: {report}"
        )

    def test_create_table_param_validator_rejects_opentableformat_inside_tableinput(
        self, operation_model, validator
    ):
        """Mutation M1: OpenTableFormatInput nested inside TableInput is invalid.

        This is the critical mutation test: if the handler passes
        OpenTableFormatInput as a field inside TableInput instead of as a
        top-level kwarg, botocore raises ParamValidationError.
        """
        td = _make_signal_table("signal_samples", _BUCKET)
        # Mutation M1: move OpenTableFormatInput inside TableInput
        mutated_request = {
            "CatalogId": _CATALOG,
            "DatabaseName": _DATABASE,
            "TableInput": {
                "Name": td["name"],
                "OpenTableFormatInput": td["open_table_format_input"],  # WRONG
            },
        }
        report = validator.validate(mutated_request, operation_model.input_shape)
        assert report.has_errors(), (
            "Mutation M1 NOT caught: OpenTableFormatInput inside TableInput "
            "should be invalid per botocore shape, but ParamValidator accepted it. "
            "This means the guard against the nesting mistake is broken."
        )


# ---------------------------------------------------------------------------
# 5. _create_or_verify_table with Stubber
# ---------------------------------------------------------------------------

class TestCreateOrVerifyTable:
    def _signal_def(self) -> dict[str, Any]:
        return _make_signal_table("signal_samples", _BUCKET)

    def test_create_success(self, glue_client):
        td = self._signal_def()
        with Stubber(glue_client) as stubber:
            # Stub a successful create_table call.  The Stubber validates the
            # service shape (not nested document types), so we omit expected_params
            # here and use the ParamValidator tests to verify the full request shape.
            stubber.add_response("create_table", {})
            _create_or_verify_table(glue_client, _CATALOG, _DATABASE, td)
        # No exception = success

    @pytest.mark.parametrize("table_name", ["signal_samples", "location_samples", "sample_errors",
                                            "active_dtc_snapshots"])
    def test_create_table_sends_top_level_name_and_no_table_input(self, table_name):
        """Glue refused every TableInput form sent with CreateIcebergTableInput on 2026-12-05
        ({Name}: "Iceberg table type has to be EXTERNAL_TABLE"; + TableType: "Location information
        cannot be null"; + StorageDescriptor.Location: "Table metadata information present at
        multiple parts of input request"). botocore accepts all of them, so pin the exact call:
        top-level Name, no TableInput (issues/2026-12-05-fwe-lake-table-creator-iceberg-table-type).
        Stage 4's active_dtc_snapshots table is created the same way (merge of 2b's fix)."""
        td = (_make_errors_table(_BUCKET) if table_name == "sample_errors"
              else _make_dtc_table(_BUCKET) if table_name == "active_dtc_snapshots"
              else _make_signal_table(table_name, _BUCKET))
        glue = MagicMock()
        _create_or_verify_table(glue, _CATALOG, _DATABASE, td)
        glue.create_table.assert_called_once()
        assert glue.create_table.call_args.args == ()
        kwargs = glue.create_table.call_args.kwargs
        assert set(kwargs) == {"CatalogId", "DatabaseName", "Name", "OpenTableFormatInput"}
        assert kwargs["Name"] == table_name
        ice_loc = td["open_table_format_input"]["IcebergInput"]["CreateIcebergTableInput"]["Location"]
        assert ice_loc == f"s3://{_BUCKET}/{_PREFIX_BY_TABLE[table_name]}/"
        assert kwargs["OpenTableFormatInput"] == td["open_table_format_input"]
        assert kwargs["OpenTableFormatInput"]["IcebergInput"]["MetadataOperation"] == "CREATE"

    def test_idempotent_same_schema_success(self, glue_client):
        """AlreadyExistsException + matching schema (Glue Hive types) → success."""
        td = self._signal_def()
        expected_cols = td["_expected_columns"]  # already Hive types
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "signal_samples", expected_cols)
            _create_or_verify_table(glue_client, _CATALOG, _DATABASE, td, s3_client=MagicMock())
        # No exception = success

    def test_idempotent_differing_schema_raises(self, glue_client):
        """AlreadyExistsException + different schema → ValueError with diff."""
        td = self._signal_def()
        # Simulate an existing table that has only 2 columns
        different_cols = [("vehicle_id", "string"), ("vin", "string")]
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "signal_samples", different_cols)
            with pytest.raises(ValueError, match="DIFFERENT schema"):
                _create_or_verify_table(glue_client, _CATALOG, _DATABASE, td)

    def test_idempotent_differing_schema_names_the_difference(self, glue_client):
        """The ValueError must describe what differs."""
        td = self._signal_def()
        different_cols = [
            ("vehicle_id", "string"),
            ("vin", "string"),
            ("extra_col", "bigint"),  # unexpected
        ]
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "signal_samples", different_cols)
            with pytest.raises(ValueError) as exc_info:
                _create_or_verify_table(glue_client, _CATALOG, _DATABASE, td)
        err_msg = str(exc_info.value)
        assert "extra_col" in err_msg or "unexpected" in err_msg or "missing" in err_msg


# ---------------------------------------------------------------------------
# 6. Full handler — Provider contract (F5.1 Fix 1)
# ---------------------------------------------------------------------------

class TestHandlerProviderContract:
    """Tests for the CDK custom_resources.Provider on_event_handler contract (F5.1 Fix 1).

    When backed by custom_resources.Provider:
    - On success: return {"PhysicalResourceId": ..., "Data": {...}}
    - On failure: raise an exception — Provider framework sends FAILED

    Without Provider (bare CustomResource + Lambda ARN), CloudFormation invokes
    the Lambda and waits for a response to its pre-signed URL — which never arrives
    because the Lambda just returns a dict to its invoker.  The deployment hangs
    for one hour before CloudFormation times it out.
    """

    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch):
        monkeypatch.setenv("DATABASE_NAME", _DATABASE)
        monkeypatch.setenv("BUCKET_NAME", _BUCKET)
        monkeypatch.setenv("CATALOG_ID", _CATALOG)

    @pytest.fixture(autouse=True)
    def _skip_prefix_check(self, monkeypatch):
        """Monkeypatch _prefix_has_metadata to return False (no metadata exists).

        The full-handler tests in this class exercise the Provider contract
        (PhysicalResourceId returned, exceptions raised on failure).  The
        separate TestPrefixMetadataGuard class tests the prefix-check behaviour.
        Without this patch the handler also needs s3:ListObjects stubs for every
        table, which duplicates the Provider contract focus.
        """
        monkeypatch.setattr("handler._prefix_has_metadata", lambda *a, **k: False)

    def test_delete_returns_physical_resource_id_not_status(self, monkeypatch):
        """Delete must return PhysicalResourceId, NOT a Status=SUCCESS dict.

        Status in the return value is the bare-CustomResource protocol.
        Provider protocol: return dict → SUCCESS; raise → FAILED.
        """
        monkeypatch.setattr("handler.boto3.client", lambda *a, **k: MagicMock())
        event = _make_event("Delete")
        resp = lambda_handler(event, None)
        assert "PhysicalResourceId" in resp, (
            "Handler must return {'PhysicalResourceId': ...} for Provider contract"
        )
        assert "Status" not in resp, (
            "Handler must NOT return 'Status' — that is the bare-CustomResource protocol. "
            "With Provider, returning Status is redundant and signals the wrong protocol."
        )

    def test_create_returns_physical_resource_id(self, monkeypatch):
        """Create must return PhysicalResourceId (and optional Data) on success."""
        glue = boto3.client("glue", region_name="us-west-2")
        with Stubber(glue) as stubber:
            for name in ("signal_samples", "location_samples", "sample_errors",
                         "active_dtc_snapshots"):
                # Preflight get_table → EntityNotFoundException (new table)
                stubber.add_client_error(
                    "get_table",
                    service_error_code="EntityNotFoundException",
                )
                # create_table → success; pin the exact call handler() really sends: top-level
                # Name, no TableInput, the builder's OpenTableFormatInput unchanged
                # (review-fix-tc-cycle1 Suggestion: mutant MF overwrote it inside handler();
                # review-fix-loc-cycle1 S2: exact values, not ANY). Stubber rejects extra keys.
                otf = (_make_errors_table(_BUCKET) if name == "sample_errors"
                       else _make_dtc_table(_BUCKET) if name == "active_dtc_snapshots"
                       else _make_signal_table(name, _BUCKET))["open_table_format_input"]
                assert (otf["IcebergInput"]["CreateIcebergTableInput"]["Location"]
                        == f"s3://{_BUCKET}/{_PREFIX_BY_TABLE[name]}/")
                stubber.add_response("create_table", {}, expected_params={
                    "CatalogId": ANY, "DatabaseName": ANY,
                    "Name": name,
                    "OpenTableFormatInput": otf,
                })
            monkeypatch.setattr("handler.boto3.client", lambda *a, **k: glue)
            event = _make_event("Create")
            resp = lambda_handler(event, None)
        assert "PhysicalResourceId" in resp, (
            "Create must return PhysicalResourceId for Provider contract"
        )
        assert "Status" not in resp

    def test_update_returns_physical_resource_id(self, monkeypatch):
        """Update (idempotent) must return PhysicalResourceId on success."""
        glue = boto3.client("glue", region_name="us-west-2")
        # Hive-typed columns that Glue returns for an existing Iceberg table
        td = _make_signal_table("signal_samples", _BUCKET)
        existing_cols_signal = td["_expected_columns"]
        td_err = _make_errors_table(_BUCKET)
        existing_cols_errors = td_err["_expected_columns"]
        td_dtc = _make_dtc_table(_BUCKET)
        existing_cols_dtc = td_dtc["_expected_columns"]
        with Stubber(glue) as stubber:
            for table_name, existing_cols in [
                ("signal_samples", existing_cols_signal),
                ("location_samples", existing_cols_signal),
                ("sample_errors", existing_cols_errors),
                ("active_dtc_snapshots", existing_cols_dtc),
            ]:
                # Preflight get_table → table exists (no EntityNotFoundException)
                stubber.add_response(
                    "get_table",
                    {
                        "Table": {
                            "Name": table_name,
                            "StorageDescriptor": {
                                "Columns": [{"Name": n, "Type": t} for n, t in existing_cols]
                            },
                        }
                    },
                )
                # create_table → AlreadyExistsException (from _create_or_verify_table)
                stubber.add_client_error(
                    "create_table",
                    service_error_code="AlreadyExistsException",
                )
                # get_table again → returns columns and metadata_location
                stubber.add_response(
                    "get_table",
                    {
                        "Table": {
                            "Name": table_name,
                            "StorageDescriptor": {
                                "Columns": [{"Name": n, "Type": t} for n, t in existing_cols]
                            },
                            "Parameters": {
                                "metadata_location": _metadata_location_for(table_name),
                            },
                        }
                    },
                )
            monkeypatch.setattr("handler.boto3.client", lambda *a, **k: glue)
            event = _make_event("Update")
            resp = lambda_handler(event, None)
        assert "PhysicalResourceId" in resp
        assert "Status" not in resp

    def test_schema_mismatch_raises_not_returns_failed(self, monkeypatch):
        """A schema mismatch must raise (Provider framework sends FAILED).

        Must NOT return {"Status": "FAILED", ...} — that is the bare-CustomResource
        protocol.  The Provider catches the exception and sends FAILED for us.
        """
        glue = boto3.client("glue", region_name="us-west-2")
        with Stubber(glue) as stubber:
            # Preflight get_table → table exists
            stubber.add_response(
                "get_table",
                {
                    "Table": {
                        "Name": "signal_samples",
                        "StorageDescriptor": {
                            "Columns": [{"Name": "vehicle_id", "Type": "string"}]
                        },
                    }
                },
            )
            # create_table → AlreadyExistsException
            _stub_already_exists(stubber)
            # get_table for schema compare → wrong schema
            _stub_get_table(
                stubber, "signal_samples", [("vehicle_id", "string")]  # wrong
            )
            monkeypatch.setattr("handler.boto3.client", lambda *a, **k: glue)
            with pytest.raises(ValueError):
                lambda_handler(_make_event("Create"), None)

    def test_delete_does_not_call_glue(self, monkeypatch):
        """Delete event must not call any Glue API (tables are retained, spec D5)."""
        called = []

        def fake_client(*args, **kwargs):
            called.append(args)
            return MagicMock()

        monkeypatch.setattr("handler.boto3.client", fake_client)
        event = _make_event("Delete")
        lambda_handler(event, None)
        assert not called, "Delete event must NOT create a Glue client"


# ---------------------------------------------------------------------------
# 7. Column content tests (D3 compliance)
# ---------------------------------------------------------------------------

class TestColumnContent:
    _SIGNAL_COLUMN_NAMES = [
        "vehicle_id", "vin", "signal_id", "signal_name",
        "value_double", "value_string", "sample_time",
        "collection_event_time", "received_time", "collection_event_id",
        "campaign_sync_id", "campaign_name", "decoder_sync_id", "writer_version",
    ]
    _EXPECTED_TYPES = {
        "signal_id": "int",
        "value_double": "double",
        "sample_time": "timestamptz",
        "collection_event_time": "timestamptz",
        "received_time": "timestamptz",
        "collection_event_id": "long",
    }

    def test_signal_columns_names_and_order(self):
        names = [c["Name"] for c in _SAMPLE_COLUMNS]
        assert names == self._SIGNAL_COLUMN_NAMES

    def test_timestamptz_columns(self):
        """Schema definition (_SAMPLE_COLUMNS) must use Iceberg type 'timestamptz'."""
        for col in _SAMPLE_COLUMNS:
            if col["Name"] in ("sample_time", "collection_event_time", "received_time"):
                assert col["Type"] == "timestamptz", (
                    f"{col['Name']} must be timestamptz in schema definition, "
                    f"got {col['Type']!r} (note: _expected_columns uses 'timestamp' "
                    "for comparison with Glue, but the schema sent to CreateTable uses "
                    "'timestamptz')"
                )

    def test_collection_event_id_is_long(self):
        """spec D3 says bigint; Iceberg represents bigint as 'long' in the schema."""
        col = next(c for c in _SAMPLE_COLUMNS if c["Name"] == "collection_event_id")
        assert col["Type"] == "long", (
            f"collection_event_id must be 'long' (Iceberg bigint) in schema, "
            f"got {col['Type']!r} (note: _expected_columns uses 'bigint' for Glue compare)"
        )

    def test_signal_id_is_int(self):
        col = next(c for c in _SAMPLE_COLUMNS if c["Name"] == "signal_id")
        assert col["Type"] == "int"

    def test_field_ids_are_unique_and_sequential(self):
        """Field IDs must be unique and start at 1."""
        for cols in (_SAMPLE_COLUMNS, _ERROR_COLUMNS):
            ids = [c["Id"] for c in cols]
            assert ids == list(range(1, len(ids) + 1)), (
                f"Field IDs must be 1..{len(ids)}, got {ids}"
            )

    def test_error_columns_contain_all_signal_columns(self):
        """sample_errors must have all signal_samples columns as a prefix."""
        signal_names = [c["Name"] for c in _SAMPLE_COLUMNS]
        error_names = [c["Name"] for c in _ERROR_COLUMNS]
        assert error_names[:14] == signal_names, (
            "First 14 error columns must be identical to signal_samples columns"
        )


# ---------------------------------------------------------------------------
# 8. CMP-NAMES-ONLY mutant guard (F6.1 Warning 3)
# ---------------------------------------------------------------------------

class TestTypeOnlyDifference:
    """Guard against the CMP-NAMES-ONLY mutant.

    CMP-NAMES-ONLY mutant:
        In handler._create_or_verify_table, change:
            if existing_cols != expected_cols:
        to:
            if {n for n, _ in existing_cols} != {n for n, _ in expected_cols}:
        Result: same column names with different types is treated as matching.
        A schema change to only types (e.g. string→int for signal_id) would
        silently pass the idempotency check and appear as a no-op.

    Test: same column names, but one column has a different type → must raise ValueError.
    If CMP-NAMES-ONLY is applied, this test FAILS ✓ caught.

    Mutation log entry:
        CMP-NAMES-ONLY tried and caught by test_type_only_difference_raises.
    """

    def test_type_only_difference_raises(self, glue_client):
        """Same column names, different type for one column → ValueError raised.

        CMP-NAMES-ONLY mutant: comparing only names would see the same 14 names
        and return success.  The correct (name, type) tuple comparison catches it.
        """
        td = _make_signal_table("signal_samples", _BUCKET)
        # Build a column list with the same names but a wrong type for signal_id
        # (expected: 'int'; mutant-safe test uses 'bigint' — clearly a type diff)
        same_names_wrong_type = []
        for name, typ in td["_expected_columns"]:
            if name == "signal_id":
                same_names_wrong_type.append((name, "bigint"))  # wrong: should be 'int'
            else:
                same_names_wrong_type.append((name, typ))

        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "signal_samples", same_names_wrong_type)
            with pytest.raises(ValueError, match="DIFFERENT schema"):
                _create_or_verify_table(glue_client, _CATALOG, _DATABASE, td)

    def test_type_only_difference_names_the_bad_column(self, glue_client):
        """The ValueError must describe which column has a type mismatch."""
        td = _make_signal_table("signal_samples", _BUCKET)
        same_names_wrong_type = []
        for name, typ in td["_expected_columns"]:
            if name == "sample_time":
                same_names_wrong_type.append((name, "string"))  # should be 'timestamp'
            else:
                same_names_wrong_type.append((name, typ))

        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "signal_samples", same_names_wrong_type)
            with pytest.raises(ValueError) as exc_info:
                _create_or_verify_table(glue_client, _CATALOG, _DATABASE, td)
        err = str(exc_info.value)
        # Must mention the offending column or its incorrect type
        assert "sample_time" in err or "string" in err or "timestamp" in err, (
            f"Error message should mention the type-mismatch column; got: {err!r}"
        )

    def test_message_does_not_say_drop_and_recreate(self, glue_client):
        """F6.1 Warning 3: error message must NOT say 'drop and recreate'.

        Telling operators to drop a table that holds samples destroys data.
        The message must direct them to re-register instead.
        """
        td = _make_signal_table("signal_samples", _BUCKET)
        different_cols = [("vehicle_id", "string"), ("vin", "bigint")]  # wrong
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "signal_samples", different_cols)
            with pytest.raises(ValueError) as exc_info:
                _create_or_verify_table(glue_client, _CATALOG, _DATABASE, td)
        err = str(exc_info.value).lower()
        assert "drop" not in err, (
            "Error message must NOT say 'drop' (dropping a table with samples "
            "destroys data). Direct the operator to re-register instead. "
            f"Got: {str(exc_info.value)!r}"
        )

    def test_message_does_not_say_recreate(self, glue_client):
        """The word 'recreate' implies dropping first; must not appear."""
        td = _make_signal_table("signal_samples", _BUCKET)
        different_cols = [("vehicle_id", "string"), ("vin", "bigint")]
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "signal_samples", different_cols)
            with pytest.raises(ValueError) as exc_info:
                _create_or_verify_table(glue_client, _CATALOG, _DATABASE, td)
        err = str(exc_info.value).lower()
        assert "recreate" not in err, (
            "Error message must NOT say 'recreate'; use 're-register' instead."
        )


# ---------------------------------------------------------------------------
# 9. Prefix metadata guard (F6.1 Warning 2)
# ---------------------------------------------------------------------------

class TestPrefixMetadataGuard:
    """Tests for the _prefix_has_metadata guard in the handler.

    F6.1 Warning 2: when a table is not in the Glue catalog but its S3 prefix
    already contains Iceberg metadata/ objects, the handler must refuse to create
    a fresh empty catalog entry — doing so would cause the orphan-file optimizer
    to delete every existing data file not known to the new catalog.

    The guard uses s3:ListBucket (already in the handler role) to check for
    metadata/ objects before calling create_table.
    """

    def test_prefix_has_metadata_returns_true_when_metadata_exists(self):
        """_prefix_has_metadata returns True when list_objects_v2 finds keys."""
        s3 = boto3.client("s3", region_name="us-west-2")
        with Stubber(s3) as stubber:
            stubber.add_response(
                "list_objects_v2",
                {
                    "Contents": [{"Key": "signal_samples/metadata/00000-snap.metadata.json"}],
                    "KeyCount": 1,
                },
                expected_params={
                    "Bucket": _BUCKET,
                    "Prefix": "signal_samples/metadata/",
                    "MaxKeys": 1,
                },
            )
            result = _prefix_has_metadata(s3, _BUCKET, "signal_samples")
        assert result is True

    def test_prefix_has_metadata_returns_false_when_no_metadata(self):
        """_prefix_has_metadata returns False when list_objects_v2 finds no keys."""
        s3 = boto3.client("s3", region_name="us-west-2")
        with Stubber(s3) as stubber:
            stubber.add_response(
                "list_objects_v2",
                {"KeyCount": 0},
                expected_params={
                    "Bucket": _BUCKET,
                    "Prefix": "signal_samples/metadata/",
                    "MaxKeys": 1,
                },
            )
            result = _prefix_has_metadata(s3, _BUCKET, "signal_samples")
        assert result is False

    def test_handler_raises_when_no_table_but_metadata_exists(self, monkeypatch):
        """Handler raises RuntimeError when table not in Glue but S3 has metadata.

        This guards the 'ghost table' scenario: cdk destroy deleted the Glue DB
        while the RETAIN bucket kept data.  Creating a fresh catalog entry here
        would cause orphan deletion of all retained data.

        Mutation: removing the _prefix_has_metadata check → this test fails ✓ caught.
        """
        import os
        monkeypatch.setenv("DATABASE_NAME", _DATABASE)
        monkeypatch.setenv("BUCKET_NAME", _BUCKET)
        monkeypatch.setenv("CATALOG_ID", _CATALOG)

        glue = boto3.client("glue", region_name="us-west-2")
        # Monkeypatch _prefix_has_metadata to return True (metadata exists)
        monkeypatch.setattr("handler._prefix_has_metadata", lambda *a, **k: True)
        with Stubber(glue) as stubber:
            # get_table → EntityNotFoundException (table not in Glue)
            stubber.add_client_error(
                "get_table",
                service_error_code="EntityNotFoundException",
            )
            monkeypatch.setattr("handler.boto3.client", lambda *a, **k: glue)
            with pytest.raises(RuntimeError, match="metadata objects"):
                lambda_handler(_make_event("Create"), None)

    def test_handler_proceeds_when_no_table_and_no_metadata(self, monkeypatch):
        """Handler creates the table when neither Glue entry nor S3 metadata exist.

        Normal first-deploy path.
        """
        import os
        monkeypatch.setenv("DATABASE_NAME", _DATABASE)
        monkeypatch.setenv("BUCKET_NAME", _BUCKET)
        monkeypatch.setenv("CATALOG_ID", _CATALOG)
        monkeypatch.setattr("handler._prefix_has_metadata", lambda *a, **k: False)

        glue = boto3.client("glue", region_name="us-west-2")
        with Stubber(glue) as stubber:
            for _ in range(4):
                # Preflight get_table → EntityNotFoundException
                stubber.add_client_error(
                    "get_table",
                    service_error_code="EntityNotFoundException",
                )
                # create_table → success
                stubber.add_response("create_table", {})
            monkeypatch.setattr("handler.boto3.client", lambda *a, **k: glue)
            resp = lambda_handler(_make_event("Create"), None)
        assert "PhysicalResourceId" in resp

    def test_location_prefix_in_table_def(self):
        """Each table def must have a _location_prefix key for the prefix guard.

        Mutation: removing _location_prefix from a table def would cause a KeyError
        in the handler's preflight loop, surfacing the missing guard.
        """
        for td in (
            _make_signal_table("signal_samples", _BUCKET),
            _make_signal_table("location_samples", _BUCKET),
            _make_errors_table(_BUCKET),
            _make_dtc_table(_BUCKET),
        ):
            assert "_location_prefix" in td, (
                f"Table def for {td.get('name')!r} must have '_location_prefix' "
                "for the F6.1 Warning 2 prefix guard"
            )


# ---------------------------------------------------------------------------
# 10. Partition spec, sort order, and location compare (F8.2 Warning 1)
# ---------------------------------------------------------------------------

# A minimal Iceberg metadata JSON for signal_samples in the correct state.
_SIGNAL_METADATA_OK = {
    "format-version": 2,
    "location": f"s3://{_BUCKET}/signal_samples/",
    "partition-spec": [
        {"name": "sample_time_day", "transform": "day", "source-id": 7, "field-id": 1000}
    ],
    "sort-orders": [
        {
            "order-id": 1,
            "fields": [
                {"source-id": 1, "transform": "identity", "direction": "asc", "null-order": "nulls-last"},
                {"source-id": 4, "transform": "identity", "direction": "asc", "null-order": "nulls-last"},
                {"source-id": 7, "transform": "identity", "direction": "asc", "null-order": "nulls-last"},
            ],
        }
    ],
}

_METADATA_LOCATION = f"s3://{_BUCKET}/signal_samples/metadata/v1.metadata.json"


class TestPartitionAndSortCompare:
    """F8.2 Warning 1 — both sides mapped, dict compare, partition/sort compare.

    Mutation log:
      RAW-ICEBERG-TYPES: Glue returns Iceberg types (long, timestamptz) for a table
        with no committed writer → both sides mapped through _glue_type → no error.
        (If only expected side is mapped, the test raises ValueError.)
      ORDER-ONLY: reversed-but-identical column pairs → dict compare → no error.
        (If compare uses list equality, the test raises ValueError.)
      compare-ignores-partition: skip _verify_iceberg_metadata → partition change
        does not raise → test_partition_change_raises FAILS ✓ caught.
    """

    def _stub_already_exists_then_get_table_with_metadata(
        self,
        stubber: Stubber,
        table_name: str,
        columns: list[tuple[str, str]],
        metadata_location: str,
    ) -> None:
        """Stub create_table (AlreadyExistsException) then get_table with Parameters."""
        stubber.add_client_error(
            "create_table",
            service_error_code="AlreadyExistsException",
            service_message="Table already exists",
        )
        stubber.add_response(
            "get_table",
            {
                "Table": {
                    "Name": table_name,
                    "StorageDescriptor": {
                        "Columns": [{"Name": n, "Type": t} for n, t in columns]
                    },
                    "Parameters": {"metadata_location": metadata_location},
                }
            },
            expected_params={
                "CatalogId": _CATALOG,
                "DatabaseName": _DATABASE,
                "Name": table_name,
            },
        )

    def test_raw_iceberg_types_does_not_raise(self, glue_client):
        """Probe RAW-ICEBERG-TYPES: Glue returns Iceberg types (long, timestamptz).

        A table created with CreateIcebergTableInput but no committed writer may
        return Iceberg-native types from get_table.  After mapping both sides
        through _glue_type, they compare equal → no error.

        Mutation: map only the expected side → 'long' vs 'bigint' → raises ValueError.
        """
        td = _make_signal_table("signal_samples", _BUCKET)
        # Build Iceberg-typed columns from the schema definition (before Hive mapping).
        iceberg_typed = [(c["Name"], c["Type"]) for c in _SAMPLE_COLUMNS]
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "signal_samples", iceberg_typed)
            _create_or_verify_table(glue_client, _CATALOG, _DATABASE, td, s3_client=MagicMock())
        # Must NOT raise

    def test_raw_iceberg_types_dtc_does_not_raise(self, glue_client):
        """Probe RAW-ICEBERG-TYPES on DTC table: list<string> and timestamptz from Glue.

        An active_dtc_snapshots table with no committed writer may have Glue return
        ``list<string>`` for active_dtc_codes and ``timestamptz`` for timestamp cols.
        After _glue_type maps both sides, they compare equal → no error.

        Mutation: remove list<X> mapping from _glue_type → 'list<string>' vs
        'array<string>' → raises ValueError.
        """
        td = _make_dtc_table(_BUCKET)
        # Build the raw Iceberg types as Glue would return for an uncommitted table.
        raw_typed = []
        for col in _DTC_COLUMNS:
            t = col["Type"]
            if isinstance(t, dict) and t.get("type") == "list":
                # Glue returns raw Iceberg list string for an uncommitted table
                raw_typed.append((col["Name"], f"list<{t['element']}>"))
            else:
                # timestamptz, string, etc. — left as-is (Iceberg native)
                raw_typed.append((col["Name"], t))
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "active_dtc_snapshots", raw_typed)
            _create_or_verify_table(glue_client, _CATALOG, _DATABASE, td, s3_client=MagicMock())
        # Must NOT raise

    def test_raw_iceberg_list_int_raises_and_names_active_dtc_codes(self, glue_client):
        """A real type difference on the list column (list<int>) must raise and name it.

        list<int> maps to array<int>, which differs from expected array<string>.
        Verifies _glue_type maps list<X> strings but does not suppress genuine
        type mismatches.

        Mutation: skip list<X> → array<X> mapping → list<string> passes, but
        list<int> would raise on 'active_dtc_codes'.
        """
        td = _make_dtc_table(_BUCKET)
        wrong_list_typed = []
        for col in _DTC_COLUMNS:
            t = col["Type"]
            if col["Name"] == "active_dtc_codes":
                wrong_list_typed.append((col["Name"], "list<int>"))
            elif isinstance(t, dict):
                wrong_list_typed.append((col["Name"], str(t)))
            else:
                wrong_list_typed.append((col["Name"], t))
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "active_dtc_snapshots", wrong_list_typed)
            with pytest.raises(ValueError) as exc_info:
                _create_or_verify_table(glue_client, _CATALOG, _DATABASE, td, s3_client=MagicMock())
        err = str(exc_info.value)
        assert "DIFFERENT schema" in err, f"Expected 'DIFFERENT schema' in error: {err!r}"
        assert "active_dtc_codes" in err, (
            f"Error must name mismatched column 'active_dtc_codes'; got: {err!r}"
        )

    def test_order_only_does_not_raise(self, glue_client):
        """Probe ORDER-ONLY: reversed-but-identical column pairs → no error.

        Glue may return columns in a different order than they were created.
        Dict comparison is order-insensitive; list comparison would raise
        ValueError with an empty 'Difference:' string.

        Mutation: revert to list compare (existing_cols != expected_cols) →
        raises ValueError → ORDER-ONLY test fails ✓ caught.
        """
        td = _make_signal_table("signal_samples", _BUCKET)
        reversed_cols = list(reversed(td["_expected_columns"]))  # Hive types, reversed
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "signal_samples", reversed_cols)
            _create_or_verify_table(glue_client, _CATALOG, _DATABASE, td, s3_client=MagicMock())
        # Must NOT raise

    def test_partition_change_raises(self, glue_client, monkeypatch):
        """A different partition field name in the Iceberg metadata must raise ValueError.

        Mutation compare-ignores-partition: skip _verify_iceberg_metadata → no
        partition check → test fails ✓ caught.
        """
        td = _make_signal_table("signal_samples", _BUCKET)
        wrong_metadata = {
            **_SIGNAL_METADATA_OK,
            "partition-spec": [
                # Wrong name: 'sample_day' instead of 'sample_time_day'
                {"name": "sample_day", "transform": "day", "source-id": 7, "field-id": 1000}
            ],
        }
        monkeypatch.setattr("handler._fetch_iceberg_metadata", lambda s3c, loc: wrong_metadata)

        s3_mock = MagicMock()
        with Stubber(glue_client) as stubber:
            self._stub_already_exists_then_get_table_with_metadata(
                stubber, "signal_samples", td["_expected_columns"], _METADATA_LOCATION
            )
            with pytest.raises(ValueError, match="partition"):
                _create_or_verify_table(
                    glue_client, _CATALOG, _DATABASE, td, s3_client=s3_mock
                )

    def test_matching_partition_and_sort_does_not_raise(self, glue_client, monkeypatch):
        """Matching metadata (location, partition, sort) → no error raised."""
        td = _make_signal_table("signal_samples", _BUCKET)
        monkeypatch.setattr("handler._fetch_iceberg_metadata", lambda s3c, loc: _SIGNAL_METADATA_OK)

        s3_mock = MagicMock()
        with Stubber(glue_client) as stubber:
            self._stub_already_exists_then_get_table_with_metadata(
                stubber, "signal_samples", td["_expected_columns"], _METADATA_LOCATION
            )
            # Must NOT raise
            _create_or_verify_table(
                glue_client, _CATALOG, _DATABASE, td, s3_client=s3_mock
            )


class TestExistingTableFailsClosed:
    """An existing table is accepted only after its metadata file is compared.

    Mutation SKIP-NO-METADATA: restore ``if s3_client is not None and metadata_location:``
    around the metadata compare → both tests below pass silently → caught.
    Mutation SORT-NOT-DEFAULT: ignore ``default-sort-order-id`` and take the first
    non-trivial order → ``test_v2_uses_default_sort_order_not_first`` fails (caught).
    """

    def test_existing_table_without_metadata_location_raises(self, glue_client):
        td = _make_signal_table("signal_samples", _BUCKET)
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "signal_samples", td["_expected_columns"],
                            metadata_location=None)
            with pytest.raises(RuntimeError, match="metadata_location"):
                _create_or_verify_table(glue_client, _CATALOG, _DATABASE, td,
                                        s3_client=MagicMock())

    def test_existing_table_without_s3_client_raises(self, glue_client):
        td = _make_signal_table("signal_samples", _BUCKET)
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "signal_samples", td["_expected_columns"])
            with pytest.raises(RuntimeError, match="S3 client"):
                _create_or_verify_table(glue_client, _CATALOG, _DATABASE, td)

    def test_v2_default_sort_order_is_compared(self, glue_client, monkeypatch):
        td = _make_signal_table("signal_samples", _BUCKET)
        meta = _v2_metadata_for_location(_metadata_location_for("signal_samples"))
        # Order 1 (the default) loses its last field: a real sort-order change.
        meta["sort-orders"][1]["fields"] = meta["sort-orders"][1]["fields"][:2]
        monkeypatch.setattr("handler._fetch_iceberg_metadata", lambda s3c, loc: meta)
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "signal_samples", td["_expected_columns"])
            with pytest.raises(ValueError, match="sort order"):
                _create_or_verify_table(glue_client, _CATALOG, _DATABASE, td,
                                        s3_client=MagicMock())

    def test_v2_uses_default_sort_order_not_first(self, glue_client, monkeypatch):
        """An older sort order (id 1) differs; the default (id 2) matches → no error."""
        td = _make_signal_table("signal_samples", _BUCKET)
        meta = _v2_metadata_for_location(_metadata_location_for("signal_samples"))
        current = meta["sort-orders"][1]
        meta["sort-orders"] = [
            {"order-id": 0, "fields": []},
            {"order-id": 1, "fields": current["fields"][:2]},
            {"order-id": 2, "fields": current["fields"]},
        ]
        meta["default-sort-order-id"] = 2
        monkeypatch.setattr("handler._fetch_iceberg_metadata", lambda s3c, loc: meta)
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "signal_samples", td["_expected_columns"])
            _create_or_verify_table(glue_client, _CATALOG, _DATABASE, td,
                                    s3_client=MagicMock())

    def test_errors_table_v2_metadata_matches(self, glue_client):
        td = _make_errors_table(_BUCKET)
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "sample_errors", td["_expected_columns"])
            _create_or_verify_table(glue_client, _CATALOG, _DATABASE, td,
                                    s3_client=MagicMock())

    def test_location_mismatch_raises(self, glue_client, monkeypatch):
        """A metadata file with a different location must raise ValueError.

        Mutation LOCATION-SKIP: remove the location check in _verify_iceberg_metadata
        → no location raise → this test FAILS ✓ caught.
        """
        td = _make_signal_table("signal_samples", _BUCKET)
        wrong_metadata = {
            **_SIGNAL_METADATA_OK,
            "location": "s3://wrong-bucket/signal_samples/",
        }
        monkeypatch.setattr("handler._fetch_iceberg_metadata",
                            lambda s3c, loc: wrong_metadata)
        s3_mock = MagicMock()
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "signal_samples", td["_expected_columns"],
                            metadata_location=_METADATA_LOCATION)
            with pytest.raises(ValueError, match="location"):
                _create_or_verify_table(
                    glue_client, _CATALOG, _DATABASE, td, s3_client=s3_mock
                )

    def test_v2_default_spec_id_1_matches_spec_0_does_not(self, glue_client, monkeypatch):
        """v2 metadata: default-spec-id=1, only spec 1 matches → no raise.

        Mutation SPEC-ID-IGNORED: always use partition-specs[0] (spec-id 0, wrong
        field names) instead of respecting default-spec-id → raises ValueError →
        this test FAILS ✓ caught.
        """
        td = _make_signal_table("signal_samples", _BUCKET)
        # Build the expected partition fields from the table definition.
        ice = td["open_table_format_input"]["IcebergInput"]["CreateIcebergTableInput"]
        correct_fields = [
            {"name": f["Name"], "transform": f["Transform"],
             "source-id": f["SourceId"], "field-id": f["FieldId"]}
            for f in ice["PartitionSpec"]["Fields"]
        ]
        meta = {
            **_SIGNAL_METADATA_OK,
            "default-spec-id": 1,
            "partition-specs": [
                # spec-id 0: wrong field name, does NOT match.
                {"spec-id": 0, "fields": [
                    {"name": "wrong_partition", "transform": "day",
                     "source-id": 7, "field-id": 1000}
                ]},
                # spec-id 1 (default): correct field names, matches.
                {"spec-id": 1, "fields": correct_fields},
            ],
        }
        monkeypatch.setattr("handler._fetch_iceberg_metadata", lambda s3c, loc: meta)
        s3_mock = MagicMock()
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "signal_samples", td["_expected_columns"],
                            metadata_location=_METADATA_LOCATION)
            # Must NOT raise: spec-id 1 (the default) matches.
            _create_or_verify_table(
                glue_client, _CATALOG, _DATABASE, td, s3_client=s3_mock
            )

    def test_v2_default_spec_id_1_does_not_match_raises(self, glue_client, monkeypatch):
        """v2 metadata: default-spec-id=1, spec 1 is wrong, spec 0 is correct → raises.

        This is the reverse of test_v2_default_spec_id_1_matches_spec_0_does_not.
        Mutation SPEC-ID-IGNORED: always use partition-specs[0] (spec-id 0, correct
        field names) instead of respecting default-spec-id → no raise → this test
        FAILS ✓ caught.
        """
        td = _make_signal_table("signal_samples", _BUCKET)
        ice = td["open_table_format_input"]["IcebergInput"]["CreateIcebergTableInput"]
        correct_fields = [
            {"name": f["Name"], "transform": f["Transform"],
             "source-id": f["SourceId"], "field-id": f["FieldId"]}
            for f in ice["PartitionSpec"]["Fields"]
        ]
        meta = {
            **_SIGNAL_METADATA_OK,
            "default-spec-id": 1,
            "partition-specs": [
                # spec-id 0: correct field names (but it is NOT the default).
                {"spec-id": 0, "fields": correct_fields},
                # spec-id 1 (default): wrong field name, does NOT match.
                {"spec-id": 1, "fields": [
                    {"name": "wrong_partition", "transform": "day",
                     "source-id": 7, "field-id": 1000}
                ]},
            ],
        }
        monkeypatch.setattr("handler._fetch_iceberg_metadata", lambda s3c, loc: meta)
        s3_mock = MagicMock()
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "signal_samples", td["_expected_columns"],
                            metadata_location=_METADATA_LOCATION)
            with pytest.raises(ValueError, match="partition"):
                _create_or_verify_table(
                    glue_client, _CATALOG, _DATABASE, td, s3_client=s3_mock
                )


class TestFetchIcebergMetadataStubber:
    """_fetch_iceberg_metadata parses a real get_object response (via botocore Stubber).

    Mutation FETCH-BAD-PARSE: change ``metadata_location[5:]`` to
    ``metadata_location[6:]`` (wrong scheme-strip) → bucket parsed incorrectly →
    Stubber rejects the wrong key → StubResponseError → this test FAILS ✓ caught.
    """

    def test_fetch_iceberg_metadata_parses_get_object_response(self):
        """Exercises _fetch_iceberg_metadata end-to-end against a Stubbed S3 client.

        Verifies that the s3://bucket/key URL is split correctly and the JSON body
        is returned as a parsed dict.
        """
        import boto3  # noqa: PLC0415
        s3_client = boto3.client("s3", region_name="us-west-2")
        bucket = "cms-staging-fwe-lake-us-west-2-123456789012"
        key = "signal_samples/metadata/00000-test.metadata.json"
        metadata_location = f"s3://{bucket}/{key}"
        payload = {"format-version": 2, "location": f"s3://{bucket}/signal_samples/"}
        body_bytes = json.dumps(payload).encode("utf-8")

        with Stubber(s3_client) as stubber:
            stubber.add_response(
                "get_object",
                {"Body": io.BytesIO(body_bytes),
                 "ContentLength": len(body_bytes),
                 "ContentType": "application/json"},
                expected_params={"Bucket": bucket, "Key": key},
            )
            result = _fetch_iceberg_metadata(s3_client, metadata_location)

        assert result == payload


# ---------------------------------------------------------------------------
# 11. active_dtc_snapshots table (G5F.1 — Critical C1)
# ---------------------------------------------------------------------------

class TestDtcColumns:
    """MUSTs 1–2: exact column list, Glue type for the list column."""

    _EXPECTED_COLUMN_NAMES = [
        "vehicle_id", "vin", "snapshot_time", "received_time",
        "active_dtc_codes", "campaign_sync_id", "campaign_name",
        "decoder_sync_id", "writer_version",
    ]

    def test_dtc_columns_exact_names_and_order(self):
        """Mutant: vin before vehicle_id → list equality fails here."""
        names = [c["Name"] for c in _DTC_COLUMNS]
        assert names == self._EXPECTED_COLUMN_NAMES, (
            f"_DTC_COLUMNS name order wrong: {names!r}"
        )

    def test_dtc_columns_count_is_9(self):
        assert len(_DTC_COLUMNS) == 9, f"Expected 9 DTC columns, got {len(_DTC_COLUMNS)}"

    def test_dtc_field_ids_are_1_to_9(self):
        ids = [c["Id"] for c in _DTC_COLUMNS]
        assert ids == list(range(1, 10)), f"Field IDs must be 1..9, got {ids}"

    def test_active_dtc_codes_iceberg_type_is_list_object(self):
        """active_dtc_codes must use an Iceberg list object, not the string 'list<string>'."""
        col = next(c for c in _DTC_COLUMNS if c["Name"] == "active_dtc_codes")
        assert isinstance(col["Type"], dict), (
            "active_dtc_codes Type must be a dict (Iceberg list object), "
            f"not a string; got {col['Type']!r}"
        )
        assert col["Type"].get("type") == "list", col["Type"]
        assert col["Type"].get("element") == "string", col["Type"]

    def test_active_dtc_codes_expected_column_is_array_string(self):
        """Mutant: array<string> → string — caught here via _expected_columns."""
        td = _make_dtc_table(_BUCKET)
        col_map = dict(td["_expected_columns"])
        assert col_map["active_dtc_codes"] == "array<string>", (
            f"active_dtc_codes must be 'array<string>' in _expected_columns "
            f"(Glue Hive type), got {col_map['active_dtc_codes']!r}. "
            "Mutation: changing to 'string' would miss list-type mismatches."
        )

    def test_expected_columns_exact_list_equality(self):
        """Exact (name, type) pair equality — catches order swap and type changes."""
        td = _make_dtc_table(_BUCKET)
        expected = [
            ("vehicle_id",       "string"),
            ("vin",              "string"),
            ("snapshot_time",    "timestamp"),    # timestamptz → Hive timestamp
            ("received_time",    "timestamp"),    # timestamptz → Hive timestamp
            ("active_dtc_codes", "array<string>"),
            ("campaign_sync_id", "string"),
            ("campaign_name",    "string"),
            ("decoder_sync_id",  "string"),
            ("writer_version",   "string"),
        ]
        assert td["_expected_columns"] == expected, (
            f"_expected_columns mismatch:\n  got:      {td['_expected_columns']}\n"
            f"  expected: {expected}"
        )

    def test_dtc_partition_on_snapshot_time(self):
        """Mutant: partition on received_time (SourceId 4) instead of snapshot_time (3)."""
        td = _make_dtc_table(_BUCKET)
        pf = (
            td["open_table_format_input"]["IcebergInput"]
            ["CreateIcebergTableInput"]["PartitionSpec"]["Fields"]
        )
        assert len(pf) == 1
        assert pf[0]["SourceId"] == 3, (
            f"Partition must use SourceId=3 (snapshot_time), got {pf[0]['SourceId']}"
        )
        assert pf[0]["Name"] == "snapshot_time_day"
        assert pf[0]["Transform"] == "day"

    def test_dtc_prefix_is_active_dtc_snapshots(self):
        td = _make_dtc_table(_BUCKET)
        location = (
            td["open_table_format_input"]["IcebergInput"]
            ["CreateIcebergTableInput"]["Location"]
        )
        assert location == f"s3://{_BUCKET}/active_dtc_snapshots/", (
            f"Expected location 's3://{_BUCKET}/active_dtc_snapshots/', got {location!r}"
        )
        assert td["_location_prefix"] == "active_dtc_snapshots"


class TestDtcHandlerIntegration:
    """MUSTs 2–4: handler creates 4 tables; verify works for DTC; param validator."""

    @pytest.fixture(autouse=True)
    def _env(self, monkeypatch):
        monkeypatch.setenv("DATABASE_NAME", _DATABASE)
        monkeypatch.setenv("BUCKET_NAME", _BUCKET)
        monkeypatch.setenv("CATALOG_ID", _CATALOG)
        monkeypatch.setattr("handler._prefix_has_metadata", lambda *a, **k: False)

    def test_handler_creates_exactly_4_tables(self, monkeypatch):
        """Mutant: table left out of table_defs — only 3 stubs consumed;
        assert_no_pending_responses catches the unconsumed 4th pair."""
        glue = boto3.client("glue", region_name="us-west-2")
        with Stubber(glue) as stubber:
            for _ in range(4):
                stubber.add_client_error("get_table", service_error_code="EntityNotFoundException")
                stubber.add_response("create_table", {})
            monkeypatch.setattr("handler.boto3.client", lambda *a, **k: glue)
            resp = lambda_handler(_make_event("Create"), None)
            # All 4 get_table + create_table pairs must be consumed.
            stubber.assert_no_pending_responses()
        assert "PhysicalResourceId" in resp

    def test_handler_create_includes_active_dtc_snapshots(self, monkeypatch):
        """Exact set of tables created is {signal_samples, location_samples,
        sample_errors, active_dtc_snapshots}.
        Mutant: DTC table left out → 'active_dtc_snapshots' missing from recorded set."""
        glue = boto3.client("glue", region_name="us-west-2")
        created_tables: list[str] = []

        with Stubber(glue) as stubber:
            for _ in range(4):
                stubber.add_client_error("get_table", service_error_code="EntityNotFoundException")
                stubber.add_response("create_table", {})

            # Wrap create_table to record names after the Stubber resolves it.
            _real_create = glue.create_table

            def _recording_create(**kw):
                created_tables.append(kw["Name"])   # top-level Name, no TableInput (2b's fix)
                return _real_create(**kw)

            glue.create_table = _recording_create
            monkeypatch.setattr("handler.boto3.client", lambda *a, **k: glue)
            lambda_handler(_make_event("Create"), None)
            stubber.assert_no_pending_responses()

        assert set(created_tables) == {
            "signal_samples", "location_samples",
            "sample_errors", "active_dtc_snapshots",
        }, f"Expected exactly 4 tables; create_table called for: {created_tables}"

    def test_dtc_param_validator(self):
        """MUST 4: DTC CreateTable request shape is valid per botocore ParamValidator."""
        import botocore.session as _bcs
        import botocore.validate as _bcv
        session = _bcs.get_session()
        service_model = session.get_service_model("glue")
        op_model = service_model.operation_model("CreateTable")
        validator = _bcv.ParamValidator()
        td = _make_dtc_table(_BUCKET)
        req = {
            "CatalogId": _CATALOG,
            "DatabaseName": _DATABASE,
            "Name": td["name"],                 # top-level Name, no TableInput (2b's fix)
            "OpenTableFormatInput": td["open_table_format_input"],
        }
        report = validator.validate(req, op_model.input_shape)
        assert not report.has_errors(), (
            f"DTC CreateTable request is invalid: {report}"
        )

    def test_dtc_verify_existing_matching_schema_passes(self, glue_client, monkeypatch):
        """Matching existing DTC table (array<string> for active_dtc_codes) → no error."""
        td = _make_dtc_table(_BUCKET)
        # Exactly what Glue returns for the DTC table.
        existing_cols = td["_expected_columns"]
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "active_dtc_snapshots", existing_cols)
            # Must NOT raise
            _create_or_verify_table(
                glue_client, _CATALOG, _DATABASE, td, s3_client=MagicMock()
            )

    def test_dtc_schema_mismatch_raises_and_names_column(self, glue_client, monkeypatch):
        """Mutant: verify skips list column → mismatch on active_dtc_codes not raised.

        A mismatch on active_dtc_codes (array<string> → string) must raise
        ValueError and name the column.
        """
        td = _make_dtc_table(_BUCKET)
        # Existing table has 'string' instead of 'array<string>' for active_dtc_codes
        wrong_cols = [
            (n, "string" if n == "active_dtc_codes" else t)
            for n, t in td["_expected_columns"]
        ]
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "active_dtc_snapshots", wrong_cols)
            with pytest.raises(ValueError) as exc_info:
                _create_or_verify_table(glue_client, _CATALOG, _DATABASE, td)
        err = str(exc_info.value)
        assert "DIFFERENT schema" in err, f"Expected 'DIFFERENT schema' in error: {err!r}"
        assert "active_dtc_codes" in err, (
            f"Error must name the mismatched column 'active_dtc_codes'; got: {err!r}"
        )

    def test_dtc_prefix_guard_refuses_metadata_without_catalog(self, monkeypatch):
        """Metadata at active_dtc_snapshots/ prefix without Glue entry → RuntimeError.

        The guard must reach the DTC table: the three 2b tables are present in Glue,
        _prefix_has_metadata returns True only for active_dtc_snapshots, and
        active_dtc_snapshots is absent from Glue → RuntimeError names the table.

        Mutation (mut-7): skip the guard for active_dtc_snapshots only → this test
        fails because the RuntimeError is never raised for the DTC table.
        """
        import os
        monkeypatch.setenv("DATABASE_NAME", _DATABASE)
        monkeypatch.setenv("BUCKET_NAME", _BUCKET)
        monkeypatch.setenv("CATALOG_ID", _CATALOG)

        # _prefix_has_metadata returns True only for active_dtc_snapshots.
        # The other three tables are already in Glue so their prefix is never checked.
        monkeypatch.setattr(
            "handler._prefix_has_metadata",
            lambda s3c, bucket, prefix, **kw: prefix == "active_dtc_snapshots",
        )

        glue = boto3.client("glue", region_name="us-west-2")
        td_signal = _make_signal_table("signal_samples", _BUCKET)
        td_location = _make_signal_table("location_samples", _BUCKET)
        td_errors = _make_errors_table(_BUCKET)
        with Stubber(glue) as stubber:
            # signal_samples: present in Glue (preflight passes)
            stubber.add_response(
                "get_table",
                {"Table": {"Name": "signal_samples",
                            "StorageDescriptor": {"Columns": [
                                {"Name": n, "Type": t}
                                for n, t in td_signal["_expected_columns"]]},
                            "Parameters": {"metadata_location": _metadata_location_for("signal_samples")}}},
            )
            stubber.add_client_error("create_table", service_error_code="AlreadyExistsException")
            stubber.add_response(
                "get_table",
                {"Table": {"Name": "signal_samples",
                            "StorageDescriptor": {"Columns": [
                                {"Name": n, "Type": t}
                                for n, t in td_signal["_expected_columns"]]},
                            "Parameters": {"metadata_location": _metadata_location_for("signal_samples")}}},
            )
            # location_samples: present in Glue
            stubber.add_response(
                "get_table",
                {"Table": {"Name": "location_samples",
                            "StorageDescriptor": {"Columns": [
                                {"Name": n, "Type": t}
                                for n, t in td_location["_expected_columns"]]},
                            "Parameters": {"metadata_location": _metadata_location_for("location_samples")}}},
            )
            stubber.add_client_error("create_table", service_error_code="AlreadyExistsException")
            stubber.add_response(
                "get_table",
                {"Table": {"Name": "location_samples",
                            "StorageDescriptor": {"Columns": [
                                {"Name": n, "Type": t}
                                for n, t in td_location["_expected_columns"]]},
                            "Parameters": {"metadata_location": _metadata_location_for("location_samples")}}},
            )
            # sample_errors: present in Glue
            stubber.add_response(
                "get_table",
                {"Table": {"Name": "sample_errors",
                            "StorageDescriptor": {"Columns": [
                                {"Name": n, "Type": t}
                                for n, t in td_errors["_expected_columns"]]},
                            "Parameters": {"metadata_location": _metadata_location_for("sample_errors")}}},
            )
            stubber.add_client_error("create_table", service_error_code="AlreadyExistsException")
            stubber.add_response(
                "get_table",
                {"Table": {"Name": "sample_errors",
                            "StorageDescriptor": {"Columns": [
                                {"Name": n, "Type": t}
                                for n, t in td_errors["_expected_columns"]]},
                            "Parameters": {"metadata_location": _metadata_location_for("sample_errors")}}},
            )
            # active_dtc_snapshots: NOT in Glue, but metadata exists at its prefix
            stubber.add_client_error("get_table", service_error_code="EntityNotFoundException")
            monkeypatch.setattr("handler.boto3.client", lambda *a, **k: glue)
            with pytest.raises(RuntimeError) as exc_info:
                lambda_handler(_make_event("Create"), None)
        err = str(exc_info.value)
        assert "active_dtc_snapshots" in err, (
            f"RuntimeError must name 'active_dtc_snapshots'; got: {err!r}"
        )

    def test_dtc_verify_no_metadata_location_raises(self, glue_client, monkeypatch):
        """DTC table without metadata_location is refused (not a real Iceberg table)."""
        td = _make_dtc_table(_BUCKET)
        with Stubber(glue_client) as stubber:
            _stub_already_exists(stubber)
            _stub_get_table(stubber, "active_dtc_snapshots",
                            td["_expected_columns"], metadata_location=None)
            with pytest.raises(RuntimeError, match="metadata_location"):
                _create_or_verify_table(
                    glue_client, _CATALOG, _DATABASE, td, s3_client=MagicMock()
                )
