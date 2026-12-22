"""The recall/warranty refresh's metrics record, which the recall alarms read.

Issue: issues/2026-10-16-recall-cache-no-staleness-alarm/ (review cycle 1, W2: nothing
tested the record the new stale alarms depend on).

The stale alarms (``…-fi-recall-cache-stale``, ``…-fi-warranty-cache-stale``) alarm when
``RecallRefreshSucceeded`` / ``WarrantyRefreshSucceeded`` sum below 1 for 2.5 hours, and the
failing alarms count ``…Failed``. Pinned, through ``handler()`` with the schedule's exact
payload:

1. One run prints exactly ONE embedded-metric record, the JSON alone on its line, with the
   namespace, the ``Stage`` dimension (= ``ADP_STAGE``), the four metric names and epoch-ms
   timestamp the alarms in deployment/stacks/ui_stack.py read. Written out here, never read
   from ``index``.
2. Each group's success is 1 only when that group's cache was published: a publish failure
   or a read failure gives 0 (and failed 1) for that group alone; the other group's value
   follows its own outcome.
3. A run where both groups fail still prints its record (0/1 twice) before it raises.
4. ``RecallIndexFailed`` (SDV OTA D-223a, review p223 cycle 1): 1 when the recall campaign
   index build or put failed, 0 when it was written or superseded, and absent from the
   record (name and value) when the index was skipped because the recall group failed.
"""
from __future__ import annotations

import datetime
import json
from unittest.mock import patch

import pytest

from services.fleet_intelligence import index, lifecycle_cache
from services.fleet_intelligence.tests.test_recall_refresh_task import (
    _NOW, _OUT, FakeS3, _make_recall, _make_warranty, _VIN_A, _VID_A, _FLEET_A,
)

_SCHEDULE_PAYLOAD = {"fleetIntelligenceTask": "refresh-recall-cache"}   # ui_stack.py rule input
_NAMESPACE = "CMS/FleetIntelligence"
_R_OK, _R_FAIL = "RecallRefreshSucceeded", "RecallRefreshFailed"
_W_OK, _W_FAIL = "WarrantyRefreshSucceeded", "WarrantyRefreshFailed"
_IDX_FAIL = "RecallIndexFailed"


@pytest.fixture(autouse=True)
def _fi_lambda_env(monkeypatch):
    monkeypatch.setenv("ADP_STAGE", "staging")
    monkeypatch.setenv("ATHENA_WORKGROUP", "cms-staging-analytics")
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", _OUT)


def _run(*, recall_read=None, warranty_read=None, fail_publish=None, index_publish=None):
    """handler() on the schedule payload, Athena reads and S3 faked.

    ``recall_read`` / ``warranty_read``: an exception to raise from that group's read.
    ``fail_publish``: the cache kind whose publish raises.
    ``index_publish``: replacement for ``lifecycle_cache.publish_recall_campaign_index``.
    """
    s3 = FakeS3()
    real_publish = lifecycle_cache.publish

    def publish(generation, views, **kw):
        if fail_publish and kw.get("kinds") == [fail_publish]:
            raise RuntimeError("s3 put failed")
        return real_publish(generation, views, **kw)

    def reader(exc, value):
        def _read(*_a, **_k):
            if exc is not None:
                raise exc
            return value
        return _read

    with (
        patch.object(lifecycle_cache, "_client", lambda _: s3),
        patch.object(lifecycle_cache, "publish", publish),
        patch.object(lifecycle_cache, "publish_recall_campaign_index",
                     index_publish or lifecycle_cache.publish_recall_campaign_index),
        patch("services.fleet_intelligence.index.recall_source.read_recall_group",
              reader(recall_read, _make_recall(_NOW))),
        patch("services.fleet_intelligence.index.recall_source.read_warranty_group",
              reader(warranty_read, _make_warranty(_NOW))),
        patch("services.fleet_intelligence.index._scan_vehicles_dedup_map",
              return_value={_VIN_A: (_VID_A, _FLEET_A)}),
        patch("boto3.session.Session"),
        patch.object(lifecycle_cache, "utcnow", lambda: _NOW),
        patch.object(index, "_utcnow", lambda: _NOW),
    ):
        try:
            return index.handler(dict(_SCHEDULE_PAYLOAD), None), s3
        except Exception as exc:  # noqa: BLE001 - the both-fail case raises after its record
            return exc, s3


def _record(captured: str, *, index: bool = True) -> dict:
    """The run's one EMF record. ``index``: whether ``RecallIndexFailed`` must be in it."""
    lines = [ln for ln in captured.splitlines() if "CloudWatchMetrics" in ln]
    assert len(lines) == 1, f"expected exactly one EMF record, got {len(lines)}: {lines}"
    record = json.loads(lines[0])   # the JSON must be the whole line
    meta = record["_aws"]
    now_ms = int(datetime.datetime.now(datetime.timezone.utc).timestamp() * 1000)
    assert isinstance(meta["Timestamp"], int) and abs(meta["Timestamp"] - now_ms) < 60_000
    names = (_R_OK, _R_FAIL, _W_OK, _W_FAIL) + ((_IDX_FAIL,) if index else ())
    assert meta["CloudWatchMetrics"] == [{
        "Namespace": _NAMESPACE,
        "Dimensions": [["Stage"]],
        "Metrics": [{"Name": n, "Unit": "Count"} for n in names],
    }]
    assert set(record) == {"_aws", "Stage", *names}
    return record


def _values(record: dict) -> tuple[int, int, int, int]:
    return record[_R_OK], record[_R_FAIL], record[_W_OK], record[_W_FAIL]


def test_both_caches_published_records_two_successes(capsys) -> None:
    out, s3 = _run()
    assert out["status"] == "refreshed"
    assert s3.recall_manifest() is not None and s3.warranty_manifest() is not None
    record = _record(capsys.readouterr().out)
    assert record["Stage"] == "staging"
    assert _values(record) == (1, 0, 1, 0)


def test_stage_dimension_is_adp_stage(monkeypatch, capsys) -> None:
    monkeypatch.setenv("ADP_STAGE", "prod")
    _run()
    assert _record(capsys.readouterr().out)["Stage"] == "prod"


def test_a_recall_publish_failure_records_no_recall_success(capsys) -> None:
    out, s3 = _run(fail_publish=lifecycle_cache.KIND_RECALL)
    assert out["status"] == "partial" and out["recall"] == {"status": "failed"}
    assert s3.recall_manifest() is None and s3.warranty_manifest() is not None
    assert _values(_record(capsys.readouterr().out, index=False)) == (0, 1, 1, 0)


def test_a_warranty_publish_failure_records_no_warranty_success(capsys) -> None:
    out, s3 = _run(fail_publish=lifecycle_cache.KIND_WARRANTY)
    assert out["status"] == "partial" and out["warranty"] == {"status": "failed"}
    assert s3.recall_manifest() is not None and s3.warranty_manifest() is None
    assert _values(_record(capsys.readouterr().out)) == (1, 0, 0, 1)


def test_a_warranty_read_failure_leaves_the_recall_success(capsys) -> None:
    out, _ = _run(warranty_read=TimeoutError("athena"))
    assert out["status"] == "partial"
    assert _values(_record(capsys.readouterr().out)) == (1, 0, 0, 1)


def test_a_recall_read_failure_leaves_the_warranty_success(capsys) -> None:
    out, _ = _run(recall_read=TimeoutError("athena"))
    assert out["status"] == "partial"
    assert _values(_record(capsys.readouterr().out, index=False)) == (0, 1, 1, 0)


def test_both_failing_still_records_before_raising(capsys) -> None:
    out, s3 = _run(recall_read=TimeoutError("a"), warranty_read=TimeoutError("b"))
    assert isinstance(out, RuntimeError) and "recall cache refresh failed" in str(out)
    assert s3.recall_manifest() is None and s3.warranty_manifest() is None
    assert _values(_record(capsys.readouterr().out, index=False)) == (0, 1, 0, 1)


# --------------------------------------------------------------------------- #
# 4. RecallIndexFailed
# --------------------------------------------------------------------------- #
def test_a_written_index_records_zero_index_failures(capsys) -> None:
    out, _ = _run()
    assert out["recall_index"] == {"status": "ok"}
    assert _record(capsys.readouterr().out)[_IDX_FAIL] == 0


def test_an_index_put_failure_records_one_index_failure(capsys) -> None:
    def put_fails(_index, **_kw):
        raise RuntimeError("s3 put failed")

    out, s3 = _run(index_publish=put_fails)
    assert out["recall"] == {"status": "ok"} and out["recall_index"] == {"status": "failed"}
    assert s3.recall_manifest() is not None
    record = _record(capsys.readouterr().out)
    assert record[_IDX_FAIL] == 1
    assert _values(record) == (1, 0, 1, 0)   # the recall views still count as published


def test_an_index_build_failure_records_one_index_failure(capsys) -> None:
    with patch("services.fleet_intelligence.index.recall_source.build_campaign_index",
               side_effect=ValueError("malformed models")):
        out, _ = _run()
    assert out["recall_index"] == {"status": "failed"}
    assert _record(capsys.readouterr().out)[_IDX_FAIL] == 1


def test_a_superseded_index_records_zero_index_failures(capsys) -> None:
    out, _ = _run(index_publish=lambda _index, **_kw: False)
    assert out["recall_index"] == {"status": "superseded"}
    assert _record(capsys.readouterr().out)[_IDX_FAIL] == 0


def test_a_skipped_index_records_no_index_metric(capsys) -> None:
    out, _ = _run(fail_publish=lifecycle_cache.KIND_RECALL)
    assert out["recall_index"] == {"status": "skipped"}
    record = _record(capsys.readouterr().out, index=False)
    assert _IDX_FAIL not in record
