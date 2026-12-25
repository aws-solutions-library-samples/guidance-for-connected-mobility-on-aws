"""index._refresh_rebalance_cache end-to-end test.

Pins be3-status-true (succeeded=True at :2184 makes a partial run emit S=1/F=0)
and be3-pub-no-root (dropping root= from _pub writes views under fi-views-v2/w0/).

boto3.session.Session, index._scan_vehicles_dedup_map, adp_source.run_query and
lifecycle_cache._client/utcnow are patched; index._pub is left real.
"""
from __future__ import annotations

import datetime
import json
import os
import sys
from unittest.mock import patch

import pytest

_REPO_ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", "..", ".."))
if _REPO_ROOT not in sys.path:
    sys.path.insert(0, _REPO_ROOT)

from services.fleet_intelligence import (  # noqa: E402
    adp_source, index, lifecycle_cache, rebalance_refresh, rebalance_source,
)
from services.fleet_intelligence.tests._views import FakeS3  # noqa: E402

_S = rebalance_refresh.METRIC_REBALANCE_REFRESH_SUCCEEDED
_F = rebalance_refresh.METRIC_REBALANCE_REFRESH_FAILED
_NOW = datetime.datetime(2026, 10, 14, 6, 40, tzinfo=datetime.timezone.utc)

_UTIL_ROW = {
    "vin": "1HGCM82633A004352", "location_id": "loc-a", "last_day": "2026-10-10",
    "on_rent_h_1": "2.0", "avail_h_1": "8.0",
    "on_rent_h_7": "12.0", "avail_h_7": "56.0",
    "on_rent_h_30": "50.0", "avail_h_30": "240.0",
    "on_rent_last": "2.0", "avail_last": "8.0",
}
_DEMAND_ROW = {
    "location_id": "loc-a", "forecast_date": "2026-10-17", "run_date": "2026-10-10",
    "data_as_of": "2026-10-09", "forecast_hours": "14.5", "pickup_hours": "3.2",
    "method": "8-week same-weekday mean", "mape_28d": "0.12",
}
_GAP_ROW = {
    "location_id": "loc-a", "horizon_days": "7",
    "forecast_hours": "100.0", "supply_vehicles": "5.0", "supply_hours": "170.0",
    "forecast_utilization_pct": "0.588", "status": "balanced",
    "vehicles_short": "0", "vehicles_spare": "2",
    "data_as_of": "2026-10-09", "materialised_on": "2026-10-10",
    "snapshot_date": "2026-10-09",
}
_OUTCOME_ROW = {
    "move_id": "AVX-ACT-abc123", "fleet_id": "flt-a",
    "from_location_id": "loc-a", "to_location_id": "loc-b",
    "effective_date": "2026-10-05", "review_available_on": "2026-10-12",
    "predicted_on_rent_hours_gain": "10.0", "predicted_turnaways_avoided": "2.0",
    "actual_on_rent_hours_gain": "9.5", "actual_turnaways_at_destination": "1.0",
    "source_actual_turnaways": "0.5", "ratio_hours": "0.95", "method": "8-week mean",
}


def _ok_run_query(sql, **_kw):
    """Return rows for each dataset table."""
    if "vehicle_utilization_daily" in sql:
        return [dict(_UTIL_ROW)]
    if "fleet_bookings_forecast" in sql:
        return [dict(_DEMAND_ROW)]
    if "supply_demand_gaps_snapshot" in sql:
        return [dict(_GAP_ROW)]
    if "move_outcomes" in sql:
        return [dict(_OUTCOME_ROW)]
    return []


class _FakeDdb:
    """DynamoDB fake returning one location per fleet for fleet_locations query.

    GetItem answers the fleets table: flt-a and flt-b are typed rental (issue
    2026-10-21-fi-rebalance-fleets-by-type: the refresh builds views for the rental-typed
    fleets that have vehicles).
    """
    def get_item(self, **kwargs):
        assert kwargs["TableName"] == "cms-test-fleets", kwargs
        fid = kwargs["Key"]["fleetId"]["S"]
        if fid in ("flt-a", "flt-b"):
            return {"Item": {"fleetId": {"S": fid}, "fleetType": {"S": "rental"}}}
        return {}

    def query(self, **kwargs):
        fleet_id = kwargs["ExpressionAttributeValues"][":fid"]["S"]
        return {
            "Items": [{
                "fleetId": {"S": fleet_id}, "locationId": {"S": "loc-a"},
                "locationName": {"S": f"Loc {fleet_id}"},
                "metro": {"S": "Metro X"}, "district": {"S": "dist-1"},
                "locationType": {"S": "airport"},
            }]
        }


class _FakeSession:
    def client(self, _svc, **_kw):
        return _FakeDdb()


def _emf(out: str) -> list[dict]:
    return [json.loads(ln) for ln in out.splitlines() if "CloudWatchMetrics" in ln]


def _one_emf(out: str) -> dict:
    """The run's single EMF record; no record (or two) is this test's own failure."""
    recs = _emf(out)
    assert len(recs) == 1, f"expected exactly one rebalance EMF record, got {len(recs)}: {recs}"
    return recs[0]


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("ADP_STAGE", "stg-be3")
    monkeypatch.setenv("FLEETS_TABLE_NAME", "cms-test-fleets")
    monkeypatch.setenv("ATHENA_WORKGROUP", "fi-wg")
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", "s3://b/fi/")
    monkeypatch.setenv("ADP_REGION", "us-east-1")
    monkeypatch.setenv("VEHICLES_TABLE_NAME", "cms-test-vehicles")
    monkeypatch.setenv("FLEET_LOCATIONS_TABLE_NAME", "cms-test-locs")


_DEDUP_MAP = {"1HGCM82633A004352": ("vid-001", "flt-a"), "1HGCM82633A004353": ("vid-002", "flt-b")}


class TestRefreshRebalanceCacheIndex:
    def test_all_ok_refreshed_emf_and_views_loadable(self, env, capsys):
        """All datasets ok: status refreshed, EMF Stage=stg-be3/S=1/F=0, views loadable.

        Pins be3-status-true: if succeeded=True were hardcoded at :2184,
        this test still passes (both are 1). The combination of all four tests
        makes the hardcode detectable: test 2 asserts S=0 on a partial run,
        which the mutant breaks.
        Pins be3-pub-no-root: if root= were dropped from _pub, views land under
        fi-views-v2/w0/ and rebalance_source.load raises ViewUnavailable here.
        """
        s3 = FakeS3()
        with patch("boto3.session.Session", return_value=_FakeSession()), \
             patch.object(index, "_scan_vehicles_dedup_map", return_value=_DEDUP_MAP), \
             patch.object(adp_source, "_require_stage", return_value="stg-be3"), \
             patch.object(adp_source, "run_query", side_effect=_ok_run_query), \
             patch.object(lifecycle_cache, "_client", lambda _c: s3), \
             patch.object(lifecycle_cache, "utcnow", lambda: _NOW), \
             patch.object(index, "_utcnow", lambda: _NOW):
            result = index._refresh_rebalance_cache()
        assert result["status"] == "refreshed", result
        rec = _one_emf(capsys.readouterr().out)
        assert rec["Stage"] == "stg-be3"
        assert rec[_S] == 1
        assert rec[_F] == 0

        with patch.object(lifecycle_cache, "_client", lambda _c: s3), \
             patch.object(lifecycle_cache, "utcnow", lambda: _NOW):
            for fleet_id in ("flt-a", "flt-b"):
                for dataset in ("utilization", "demand", "gaps", "outcomes"):
                    try:
                        view = rebalance_source.load(dataset, fleet_id)
                    except Exception as exc:  # noqa: BLE001
                        raise AssertionError(
                            f"fleet={fleet_id!r} dataset={dataset!r}: the view index._pub "
                            f"published can't be loaded: {type(exc).__name__}: {exc}"
                        ) from exc
                    assert view["scope"]["fleetId"] == fleet_id, (
                        f"fleet={fleet_id!r} dataset={dataset!r}: "
                        f"fleetId={view['scope'].get('fleetId')!r}"
                    )

    def test_one_dataset_raises_partial_emf(self, env, capsys):
        """One dataset query raises → status partial, EMF S=0/F=1.

        Pins be3-status-true at the partial branch: if succeeded=True were
        hardcoded at :2184, this test fails because rec[_S] would be 1, not 0.
        """
        def _failing_run_query(sql, **_kw):
            if "supply_demand_gaps_snapshot" in sql:
                raise RuntimeError("Athena timeout")
            return _ok_run_query(sql, **_kw)

        s3 = FakeS3()
        with patch("boto3.session.Session", return_value=_FakeSession()), \
             patch.object(index, "_scan_vehicles_dedup_map", return_value=_DEDUP_MAP), \
             patch.object(adp_source, "_require_stage", return_value="stg-be3"), \
             patch.object(adp_source, "run_query", side_effect=_failing_run_query), \
             patch.object(lifecycle_cache, "_client", lambda _c: s3), \
             patch.object(lifecycle_cache, "utcnow", lambda: _NOW), \
             patch.object(index, "_utcnow", lambda: _NOW):
            result = index._refresh_rebalance_cache()

        assert result["status"] == "partial"
        rec = _one_emf(capsys.readouterr().out)
        assert rec[_S] == 0
        assert rec[_F] == 1

    def test_every_dataset_fails_runtime_error_emits_failure(self, env, capsys):
        """Every dataset's query raises → the real refresh raises RuntimeError, and
        index re-raises it after emitting S=0/F=1 (c3-runtime-noemit survived without this)."""
        def _all_fail(sql, **_kw):
            raise RuntimeError("Athena timeout")

        s3 = FakeS3()
        with patch("boto3.session.Session", return_value=_FakeSession()), \
             patch.object(index, "_scan_vehicles_dedup_map", return_value=_DEDUP_MAP), \
             patch.object(adp_source, "_require_stage", return_value="stg-be3"), \
             patch.object(adp_source, "run_query", side_effect=_all_fail), \
             patch.object(lifecycle_cache, "_client", lambda _c: s3), \
             patch.object(lifecycle_cache, "utcnow", lambda: _NOW), \
             patch.object(index, "_utcnow", lambda: _NOW):
            with pytest.raises(Exception) as ei:
                index._refresh_rebalance_cache()

        assert type(ei.value) is RuntimeError, type(ei.value)
        assert str(ei.value).startswith("rebalance cache refresh failed: "), str(ei.value)
        rec = _one_emf(capsys.readouterr().out)
        assert rec["Stage"] == "stg-be3"
        assert rec[_S] == 0
        assert rec[_F] == 1

    def test_refresh_raises_non_runtime_error_wraps_and_emits(self, env, capsys):
        """Non-RuntimeError from refresh_rebalance_cache → RuntimeError raised, S=0/F=1."""
        s3 = FakeS3()
        with patch("boto3.session.Session", return_value=_FakeSession()), \
             patch.object(index, "_scan_vehicles_dedup_map", return_value=_DEDUP_MAP), \
             patch.object(adp_source, "_require_stage", return_value="stg-be3"), \
             patch.object(adp_source, "run_query", side_effect=_ok_run_query), \
             patch.object(lifecycle_cache, "_client", lambda _c: s3), \
             patch.object(lifecycle_cache, "utcnow", lambda: _NOW), \
             patch.object(index, "_utcnow", lambda: _NOW), \
             patch.object(rebalance_refresh, "refresh_rebalance_cache",
                          side_effect=MemoryError("oom")):
            with pytest.raises(Exception) as ei:
                index._refresh_rebalance_cache()

        assert type(ei.value) is RuntimeError, type(ei.value)
        assert str(ei.value) == "rebalance cache refresh failed: MemoryError"

        rec = _one_emf(capsys.readouterr().out)
        assert rec[_S] == 0
        assert rec[_F] == 1

    def test_vehicles_map_raises_wraps_and_emits(self, env, capsys):
        """_scan_vehicles_dedup_map raises → RuntimeError raised, S=0/F=1."""
        s3 = FakeS3()
        with patch("boto3.session.Session", return_value=_FakeSession()), \
             patch.object(index, "_scan_vehicles_dedup_map",
                          side_effect=ConnectionError("DDB unreachable")), \
             patch.object(adp_source, "_require_stage", return_value="stg-be3"), \
             patch.object(adp_source, "run_query", side_effect=_ok_run_query), \
             patch.object(lifecycle_cache, "_client", lambda _c: s3), \
             patch.object(lifecycle_cache, "utcnow", lambda: _NOW), \
             patch.object(index, "_utcnow", lambda: _NOW):
            with pytest.raises(Exception) as ei:
                index._refresh_rebalance_cache()

        assert type(ei.value) is RuntimeError, type(ei.value)
        assert str(ei.value) == "rebalance cache refresh failed: ConnectionError"

        rec = _one_emf(capsys.readouterr().out)
        assert rec[_S] == 0
        assert rec[_F] == 1
