"""Recall campaign index (SDV OTA D-223a): built from recall_campaigns_received rows, written after the recall publish.

Mutations this file catches (prompt 223):
  M-IDX-1  write the index even when the recall publish failed  -> test_index_not_written_when_recall_publish_fails
  M-IDX-2  models parsed loosely (bare text accepted)           -> test_parse_rejects_non_array_text
"""
from __future__ import annotations

import datetime
import json
from unittest.mock import patch

import pytest

from services.fleet_intelligence import index, lifecycle_cache, recall_source
from services.fleet_intelligence.tests.test_recall_refresh_task import (
    _FLEET_A, _NOW, _OUT, _VID_A, _VIN_A, FakeS3, _make_recall, _make_warranty,
)

_INDEX_KEY = "fleet-intelligence/_cache/fi-recall-campaign-index-v1/index.json"
_BUCKET = "cms-staging-athena-results-111111111111-us-east-1"


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("ADP_STAGE", "staging")
    monkeypatch.setenv("ATHENA_WORKGROUP", "cms-staging-analytics")
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", _OUT)


def _row(cid="25V-001", rclass="safety", models="[Azimuth, Windrose]"):
    return {"campaign_id": cid, "recall_class": rclass, "models": models}


# ----------------------------------------------------------------- parsing

@pytest.mark.parametrize("raw,want", [
    ("[Azimuth, Windrose]", ["Azimuth", "Windrose"]),
    ('["Azimuth","Windrose"]', ["Azimuth", "Windrose"]),
    ("[Azimuth]", ["Azimuth"]),
    ("[]", []),
    (" [ Azimuth ] ", ["Azimuth"]),
    (["Azimuth"], ["Azimuth"]),
])
def test_parse_athena_array_shapes(raw, want):
    assert recall_source.parse_athena_string_array(raw) == want


@pytest.mark.parametrize("raw", [None, "Azimuth", "Azimuth, Windrose", "[Azimuth, ]", "[, Azimuth]",
                                 "[1, 2]", "[1]", '{"a": 1}', 7, '[""]'])
def test_parse_rejects_non_array_text(raw):
    with pytest.raises(ValueError):
        recall_source.parse_athena_string_array(raw)


# ----------------------------------------------------------------- builder

def test_build_index_shape_sorted_and_models_parsed():
    doc = recall_source.build_campaign_index(
        [_row("25V-002", "compliance", '["Azimuth"]'), _row("25V-001")], _NOW.isoformat())
    assert doc == {
        "schemaVersion": 1,
        "computed_at": _NOW.isoformat(),
        "campaigns": [
            {"campaign_id": "25V-001", "recall_class": "safety", "models": ["Azimuth", "Windrose"]},
            {"campaign_id": "25V-002", "recall_class": "compliance", "models": ["Azimuth"]},
        ],
    }


def test_build_index_collapses_identical_duplicates_and_refuses_conflicting_ones():
    doc = recall_source.build_campaign_index([_row(), _row(models='["Azimuth","Windrose"]')], _NOW.isoformat())
    assert len(doc["campaigns"]) == 1
    with pytest.raises(ValueError, match="twice"):
        recall_source.build_campaign_index([_row(), _row(models="[Azimuth]")], _NOW.isoformat())


@pytest.mark.parametrize("bad", [
    {"campaign_id": None, "recall_class": "safety", "models": "[Azimuth]"},
    {"campaign_id": "25V-001", "recall_class": None, "models": "[Azimuth]"},
    {"campaign_id": "25V-001", "recall_class": "safety", "models": None},
    {"campaign_id": "", "recall_class": "safety", "models": "[Azimuth]"},
])
def test_build_index_refuses_null_or_empty_fields(bad):
    with pytest.raises(ValueError):
        recall_source.build_campaign_index([bad], _NOW.isoformat())


@pytest.mark.parametrize("ts", ["", "not-a-date", "2026-09-25T18:00:00", None])
def test_build_index_refuses_naive_or_bad_computed_at(ts):
    with pytest.raises(ValueError):
        recall_source.build_campaign_index([_row()], ts)


def test_read_recall_group_hands_raw_rows_to_index_rows_and_keeps_slice_shape():
    """The slice's campaigns keep the G6-2 shape (no models); the raw rows go to index_rows."""
    campaign = {"campaign_id": "25V-001", "manufacturer": "Meridian", "recall_class": "safety",
                "component": "BMS", "summary": "s", "consequence": "c", "remedy": "r",
                "do_not_drive": "false", "park_outside": "false", "models": "[Azimuth]",
                "received_date": "2026-09-01", "catalog_version": "1"}
    answers = {"recall_fleet_summary": [], "recall_vehicle_status": [],
               "recall_campaigns_received": [campaign],
               "managed_vehicles": [{"vin": _VIN_A, "fleet_id": _FLEET_A, "snapshot_date": "2026-09-25"}]}

    def fake_run_query(sql, **_kw):
        for table, rows in answers.items():
            if f".{table}" in sql:
                return rows
        raise AssertionError(sql)

    got: list = []
    with patch("services.fleet_intelligence.adp_source.run_query", fake_run_query):
        cache = recall_source.read_recall_group(object(), stage="staging", index_rows=got)
    assert got == [campaign]
    assert "models" not in cache["campaigns"][0]
    assert set(cache) == {"computed_at", "managed_as_of", "cohort", "campaigns", "fleet_summary",
                          "vehicle_status"}


# ----------------------------------------------------------------- location

def test_index_location_is_beside_the_recall_views():
    assert lifecycle_cache.recall_campaign_index_location() == (_BUCKET, _INDEX_KEY)
    views_bucket, views_prefix = lifecycle_cache.recall_views_root()
    assert views_bucket == _BUCKET and views_prefix.startswith("fleet-intelligence/_cache/")


def test_index_location_unconfigured(monkeypatch):
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", "")
    assert lifecycle_cache.recall_campaign_index_location() is None


# ----------------------------------------------------------------- refresh integration

def _run(s3, *, read_recall, publish_side_effect=None, now=_NOW):
    real_publish = lifecycle_cache.publish

    def publish(*a, **kw):
        if publish_side_effect is not None and kw.get("kinds") == [lifecycle_cache.KIND_RECALL]:
            raise publish_side_effect
        return real_publish(*a, **kw)

    with (
        patch.object(lifecycle_cache, "_client", lambda _: s3),
        patch("services.fleet_intelligence.index.recall_source.read_recall_group", side_effect=read_recall),
        patch("services.fleet_intelligence.index.recall_source.read_warranty_group",
              return_value=_make_warranty(now)),
        patch("services.fleet_intelligence.index._scan_vehicles_dedup_map",
              return_value={_VIN_A: (_VID_A, _FLEET_A)}),
        patch("boto3.session.Session"),
        patch.object(lifecycle_cache, "publish", publish),
        patch.object(lifecycle_cache, "utcnow", lambda: now),
        patch.object(index, "_utcnow", lambda: now),
    ):
        return index._refresh_recall_cache(_start=0.0)


def _reader(rows, now=_NOW):
    def read(_athena, *, index_rows=None, **_kw):
        if index_rows is not None:
            index_rows.extend(rows)
        return _make_recall(now)
    return read


def _stored_index(s3):
    raw = s3.objects.get((_BUCKET, _INDEX_KEY))
    return json.loads(raw) if raw is not None else None


def test_index_written_after_successful_recall_publish():
    s3 = FakeS3()
    result = _run(s3, read_recall=_reader([_row()]))
    assert result["recall"]["status"] == "ok" and result["recall_index"]["status"] == "ok"
    assert _stored_index(s3) == {
        "schemaVersion": 1, "computed_at": _NOW.isoformat(),
        "campaigns": [{"campaign_id": "25V-001", "recall_class": "safety", "models": ["Azimuth", "Windrose"]}],
    }
    assert s3.recall_manifest() is not None


def test_index_not_written_when_recall_publish_fails():
    """M-IDX-1: the index follows a successful recall publish only."""
    s3 = FakeS3()
    result = _run(s3, read_recall=_reader([_row()]), publish_side_effect=RuntimeError("s3 down"))
    assert result["recall"]["status"] == "failed"
    assert result["recall_index"]["status"] == "skipped"
    assert _stored_index(s3) is None


def test_index_not_written_when_recall_read_fails():
    s3 = FakeS3()

    def boom(_athena, **_kw):
        raise RuntimeError("athena down")

    result = _run(s3, read_recall=boom)
    assert result["recall_index"]["status"] == "skipped"
    assert _stored_index(s3) is None


def test_malformed_models_leaves_recall_views_published_and_writes_no_index():
    s3 = FakeS3()
    result = _run(s3, read_recall=_reader([_row(models="Azimuth")]))
    assert result["recall"]["status"] == "ok"
    assert result["recall_index"]["status"] == "failed"
    assert _stored_index(s3) is None
    assert s3.recall_manifest() is not None


def test_older_refresh_does_not_replace_a_newer_index():
    s3 = FakeS3()
    later = _NOW + datetime.timedelta(minutes=1)
    s3.objects[(_BUCKET, _INDEX_KEY)] = json.dumps(
        {"schemaVersion": 1, "computed_at": later.isoformat(), "campaigns": []}).encode()
    result = _run(s3, read_recall=_reader([_row()], now=_NOW), now=later)
    assert result["recall_index"]["status"] == "superseded"
    assert _stored_index(s3)["campaigns"] == []


def test_future_dated_stored_index_does_not_block_a_refresh():
    s3 = FakeS3()
    future = _NOW + datetime.timedelta(hours=2)
    s3.objects[(_BUCKET, _INDEX_KEY)] = json.dumps(
        {"schemaVersion": 1, "computed_at": future.isoformat(), "campaigns": []}).encode()
    result = _run(s3, read_recall=_reader([_row()]))
    assert result["recall_index"]["status"] == "ok"
    assert _stored_index(s3)["campaigns"][0]["campaign_id"] == "25V-001"
