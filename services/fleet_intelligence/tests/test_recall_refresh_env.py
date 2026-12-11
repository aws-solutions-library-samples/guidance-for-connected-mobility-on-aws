"""The recall refresh reads the FI Lambda's real env names and fails closed (Group 6
architect check). Before this, it read ``DEPLOYMENT_STAGE`` (unset on the FI Lambda)
with a ``"staging"`` default and ``ATHENA_RESULTS_S3_PATH`` (also unset): every
stubbed test passed while a prod deploy would have queried staging's databases."""
from __future__ import annotations

from unittest.mock import MagicMock

import pytest

import services.fleet_intelligence.recall_source as rs

_ENV = {
    "ADP_STAGE": "prod",
    "ATHENA_WORKGROUP": "cms-prod-analytics",
    "ATHENA_OUTPUT_LOC": "s3://cms-prod-athena-results-test/fleet-intelligence/",
}


def _athena_recording_sql():
    athena = MagicMock()
    sqls: list[str] = []

    def _start(**kw):
        sqls.append(kw.get("QueryString", ""))
        return {"QueryExecutionId": f"q{len(sqls)}"}

    athena.start_query_execution.side_effect = _start
    athena.get_query_execution.return_value = {"QueryExecution": {"Status": {"State": "SUCCEEDED"}}}
    athena.get_query_results.return_value = {"ResultSet": {"Rows": [], "ResultSetMetadata": {"ColumnInfo": []}}}
    return athena, sqls


@pytest.mark.parametrize("group", ["read_recall_group", "read_warranty_group"])
def test_queries_use_adp_stage_workgroup_and_output_location(monkeypatch, group):
    for k, v in _ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv("DEPLOYMENT_STAGE", raising=False)
    athena, sqls = _athena_recording_sql()
    getattr(rs, group)(athena)
    assert sqls, "no query ran"
    assert all("staging" not in s for s in sqls), "a query named another stage's database"
    assert any("adp_prod_fleet_recall" in s for s in sqls)
    for call in athena.start_query_execution.call_args_list:
        assert call.kwargs.get("WorkGroup") == "cms-prod-analytics"
    if group == "read_warranty_group":
        assert any("dms_prod." in s for s in sqls)


@pytest.mark.parametrize("missing", sorted(_ENV))
@pytest.mark.parametrize("group", ["read_recall_group", "read_warranty_group"])
def test_missing_env_fails_before_any_query(monkeypatch, missing, group):
    for k, v in _ENV.items():
        monkeypatch.setenv(k, v)
    monkeypatch.delenv(missing)
    athena, sqls = _athena_recording_sql()
    with pytest.raises((KeyError, ValueError, RuntimeError)):
        getattr(rs, group)(athena)
    assert sqls == [], f"a query ran with {missing} unset"
