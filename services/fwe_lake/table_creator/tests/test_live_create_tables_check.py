# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Offline tests for live_create_tables_check.py's own assertions (FWE parity stage 4, plan D-2).

The live check is the only proof that Glue accepts the list-typed column, so its assertions must
fail on a wrong answer, not only pass on a right one.

Mutants (each fails a test here on its own assertion):
  M1 drop "active_dtc_snapshots" from _TABLES  -> test_script_tables_equal_what_the_handler_creates
  M2 _list_column_findings returns ([], ...) always -> test_wrong_glue_type_is_reported,
     test_missing_column_is_reported, test_metadata_field_not_list_is_reported
  M3 compare raw types instead of through _glue_type -> test_glue_list_string_form_is_accepted
  M4 a fifth table in handler.handler's table_defs -> test_script_tables_equal_what_the_handler_creates
  M5 _LIST_TABLE typo -> test_list_table_is_one_of_the_checked_tables
  M6 drop the element-required compare -> test_required_field_or_element_is_reported

    python3 -m pytest services/fwe_lake/table_creator/tests/test_live_create_tables_check.py -q
"""
from __future__ import annotations

import sys
from pathlib import Path

_HERE = Path(__file__).resolve().parent
for _p in (str(_HERE), str(_HERE.parent)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import handler as h  # noqa: E402
import live_create_tables_check as lc  # noqa: E402


def _glue_table(col_type: str | None) -> dict:
    cols = [{"Name": "vehicle_id", "Type": "string"}]
    if col_type is not None:
        cols.append({"Name": "active_dtc_codes", "Type": col_type})
    return {"StorageDescriptor": {"Columns": cols}}


def _metadata(field_type) -> dict:
    return {"current-schema-id": 0,
            "schemas": [{"schema-id": 0, "fields": [{"id": 5, "name": "active_dtc_codes", "required": False,
                                                     "type": field_type}]}]}


_LIST = {"type": "list", "element-id": 101, "element": "string", "element-required": False}


def _tables_the_handler_creates(monkeypatch) -> dict[str, str]:
    """Run the real handler's Create against a stubbed Glue (no network) and record each
    create_table's Name -> CreateIcebergTableInput Location (review-d2-livecheck-cycle1 W1 (a))."""
    import boto3
    from botocore.stub import Stubber

    glue = boto3.client("glue", region_name="us-west-2", aws_access_key_id="x", aws_secret_access_key="x")
    created: dict[str, str] = {}
    stubber = Stubber(glue)
    for _ in range(12):  # more than the handler will ever use; the rest stay pending
        stubber.add_client_error("get_table", service_error_code="EntityNotFoundException")
        stubber.add_response("create_table", {})
    real_create = glue.create_table

    def _recording_create(**kw):
        created[kw["Name"]] = kw["OpenTableFormatInput"]["IcebergInput"]["CreateIcebergTableInput"]["Location"]
        return real_create(**kw)

    glue.create_table = _recording_create
    monkeypatch.setenv("DATABASE_NAME", "db_selftest")
    monkeypatch.setenv("BUCKET_NAME", "b")
    monkeypatch.setenv("CATALOG_ID", "123456789012")
    monkeypatch.setattr(h.boto3, "client", lambda *a, **k: glue)
    monkeypatch.setattr(h, "_prefix_has_metadata", lambda *a, **k: False)
    with stubber:
        h.handler({"StackId": "s", "RequestId": "r", "LogicalResourceId": "TableCreator",
                   "ResourceType": "Custom::FweLakeTables", "ResourceProperties": {},
                   "RequestType": "Create"}, None)
    return created


def test_script_tables_equal_what_the_handler_creates(monkeypatch):
    created = _tables_the_handler_creates(monkeypatch)
    assert set(created) == set(lc._TABLES)
    assert set(created.values()) == {f"s3://b/{p}" for p in lc._PREFIXES}
    assert {t: f"s3://b/{lc._PREFIX_OF[t]}/" for t in lc._TABLES} == created


def test_list_table_is_one_of_the_checked_tables():
    assert lc._LIST_TABLE in lc._TABLES
    assert any(c["Name"] == lc._LIST_COLUMN for c in h._DTC_COLUMNS)


def test_glue_array_form_is_accepted():
    bad, reported = lc._list_column_findings(h, _glue_table("array<string>"), _metadata(_LIST))
    assert bad == [] and reported == "array<string>"


def test_glue_list_string_form_is_accepted():
    bad, _ = lc._list_column_findings(h, _glue_table("list<string>"), _metadata(_LIST))
    assert bad == []


def test_wrong_glue_type_is_reported():
    bad, _ = lc._list_column_findings(h, _glue_table("string"), _metadata(_LIST))
    assert len(bad) == 1 and "maps to 'string'" in bad[0]


def test_missing_column_is_reported():
    bad, reported = lc._list_column_findings(h, _glue_table(None), _metadata(_LIST))
    assert len(bad) == 1 and "no active_dtc_codes column" in bad[0] and reported == "None"


def test_metadata_field_not_list_is_reported():
    bad, _ = lc._list_column_findings(h, _glue_table("array<string>"), _metadata("string"))
    assert len(bad) == 1 and "is not list<string>" in bad[0]
    bad, _ = lc._list_column_findings(h, _glue_table("array<string>"), _metadata({**_LIST, "element": "int"}))
    assert len(bad) == 1


def test_required_field_or_element_is_reported():
    bad, _ = lc._list_column_findings(h, _glue_table("array<string>"),
                                      _metadata({**_LIST, "element-required": True}))
    assert len(bad) == 1 and "element-required=True" in bad[0]
    meta = _metadata(_LIST)
    meta["schemas"][0]["fields"][0]["required"] = True
    bad, _ = lc._list_column_findings(h, _glue_table("array<string>"), meta)
    assert len(bad) == 1 and "required=True" in bad[0]
