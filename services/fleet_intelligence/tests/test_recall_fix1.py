"""Fix-round-1 tests for recall_source.py (G6 review Criticals and Warnings).

Tests are grouped by finding. Each test MUST fail before its fix and pass after.
"""
from __future__ import annotations

import datetime
from unittest.mock import patch

import pytest

import services.fleet_intelligence.recall_source as rs

_NOW = datetime.datetime(2026, 10, 5, 12, 0, 0, tzinfo=datetime.timezone.utc)
_COMPUTED_AT = "2026-10-05T10:00:00+00:00"
_FLEET_A = "flt-meridian-range-001"
_FLEET_B = "flt-meridian-range-002"
_VIN = "MRDNAZ2024000001"
_CAMPAIGN_A = "MRD-2026-002"


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    monkeypatch.setattr(rs, "_utcnow", lambda: _NOW, raising=False)


def _base_recall_cache(**extra) -> dict:
    return {
        "computed_at": _COMPUTED_AT,
        "campaigns": [{"campaign_id": _CAMPAIGN_A, "recall_class": "safety",
                        "do_not_drive": True, "safety_text": "Do not drive.",
                        "park_outside": False, "component": "BATTERY",
                        "remedy_available_from": None, "received_date": "2026-01-01"}],
        "fleet_summary": [{"campaign_id": _CAMPAIGN_A, "fleet_id": _FLEET_A,
                            "confirmed": 10, "population": 50, "remedied": 2}],
        "vehicle_status": [{"campaign_id": _CAMPAIGN_A, "vin": _VIN,
                             "match_basis": "POPULATION", "remedied": False}],
        "cohort": [{"vin": _VIN, "fleet_id": _FLEET_A}],
        **extra,
    }


# ---------------------------------------------------------------------------
# R1: Critical — load_recall_cache + blocking_recalls (vehicle_status absent)
# ---------------------------------------------------------------------------

class TestLoadRecallCacheValidation:
    def test_missing_vehicle_status_returns_none(self):
        """load_recall_cache must return None when vehicle_status is absent."""
        cache = {k: v for k, v in _base_recall_cache().items() if k != "vehicle_status"}
        result = rs.load_recall_cache(cache)
        assert result is None, (
            f"Cache missing vehicle_status must be rejected; got {result!r}"
        )

    def test_blocking_recalls_none_when_vehicle_status_absent(self):
        """blocking_recalls must return None (fail-closed) when vehicle_status absent."""
        cache = {k: v for k, v in _base_recall_cache().items() if k != "vehicle_status"}
        result = rs.blocking_recalls(_VIN, cache)
        assert result is None, (
            f"blocking_recalls must return None with no vehicle_status; got {result!r}"
        )

    def test_missing_campaigns_returns_none(self):
        """load_recall_cache must return None when campaigns is absent on a recall slice."""
        cache = {k: v for k, v in _base_recall_cache().items() if k != "campaigns"}
        result = rs.load_recall_cache(cache)
        assert result is None

    def test_vehicle_status_not_list_returns_none(self):
        """vehicle_status: null must be treated as malformed."""
        result = rs.load_recall_cache({**_base_recall_cache(), "vehicle_status": None})
        assert result is None


# ---------------------------------------------------------------------------
# R2: Warning — cohort snapshot must equal vehicle_status managed_as_of
# ---------------------------------------------------------------------------

class TestCohortSnapshotAlignment:
    def test_read_recall_group_raises_on_managed_as_of_mismatch(self, monkeypatch):
        """read_recall_group must raise when vehicle_status.managed_as_of ≠ cohort."""
        calls = []

        def _fake_run_query(sql, **kw):
            calls.append(sql)
            if "fleet_recall.recall_fleet_summary" in sql:
                return []
            if "fleet_recall.recall_vehicle_status" in sql:
                return [{"campaign_id": _CAMPAIGN_A, "vin": _VIN,
                          "fleet_id": _FLEET_A, "match_basis": "POPULATION",
                          "confirming_code": None, "confirming_seen_on": None,
                          "confirming_source": None, "remedied": "false",
                          "remedy_ref": None, "remedied_on": None,
                          "rule_version": "1", "managed_as_of": "2026-09-30"}]  # different date
            if "fleet_recall.recall_campaigns_received" in sql:
                return []
            if "fleet_recall.managed_vehicles" in sql:
                return [{"vin": _VIN, "fleet_id": _FLEET_A,
                          "snapshot_date": "2026-10-01"}]  # cohort date differs
            return []

        monkeypatch.setenv("ADP_STAGE", "staging")
        monkeypatch.setenv("ATHENA_WORKGROUP", "wg")
        monkeypatch.setenv("ATHENA_OUTPUT_LOC", "s3://bucket/path/")
        with patch("services.fleet_intelligence.adp_source.run_query", _fake_run_query):
            with pytest.raises(Exception, match=r"managed_as_of|snapshot"):
                rs.read_recall_group(None, stage="staging",
                                     workgroup="wg", results_s3_path="s3://b/p/")


# ---------------------------------------------------------------------------
# R3: Warning — fleet_summary isolation in _filter_cache
# ---------------------------------------------------------------------------

class TestFleetSummaryIsolation:
    def test_fleet_slice_contains_only_own_fleet_summary(self):
        """A fleet slice's fleet_summary must contain only rows for that fleet."""
        full_cache = {
            **_base_recall_cache(),
            "fleet_summary": [
                {"campaign_id": _CAMPAIGN_A, "fleet_id": _FLEET_A, "confirmed": 1},
                {"campaign_id": _CAMPAIGN_A, "fleet_id": _FLEET_B, "confirmed": 2},
            ],
            "cohort": [{"vin": _VIN, "fleet_id": _FLEET_A}],
        }
        slices = rs.slice_cache(full_cache)
        fleet_slice = next(s for _, scope, s in slices if scope == _FLEET_A)
        if "fleet_summary" in fleet_slice:
            foreign = [r for r in fleet_slice["fleet_summary"]
                       if r.get("fleet_id") != _FLEET_A]
            assert not foreign, (
                f"Fleet slice must not contain other fleets' summary rows; found {foreign}"
            )

    def test_vin_shard_has_no_fleet_summary(self):
        """VIN shards carry no fleet_summary rows: the key is an empty list.

        Architect change: this test first asserted the key was absent, which made
        load_recall_cache treat every real VIN shard as malformed (see
        test_recall_slices_roundtrip.py)."""
        slices = rs.slice_cache(_base_recall_cache())
        shards = [body for name, _scope, body in slices if name.startswith("vin-shard-")]
        assert shards
        for body in shards:
            assert body.get("fleet_summary") == [], body.get("fleet_summary")



# ---------------------------------------------------------------------------
# R4: Warning — all-scope completion_pct is null
# ---------------------------------------------------------------------------

class TestAllScopeCompletionPct:
    def test_all_scope_completion_pct_computed(self):
        """all-scope get_fleet_summary must compute completion_pct from summed fields."""
        cache = {
            **_base_recall_cache(),
            "fleet_summary": [
                {"campaign_id": _CAMPAIGN_A, "fleet_id": _FLEET_A,
                 "confirmed": 10, "population": 40, "remedied": 10},  # 10/(10+40+10)=16.67%
                {"campaign_id": _CAMPAIGN_A, "fleet_id": _FLEET_B,
                 "confirmed": 5, "population": 5, "remedied": 0},   # sum: 15/60=25%
            ],
        }
        result = rs.get_fleet_summary(None, cache)  # all-scope
        assert result["available"] is True
        camps = result["campaigns"]
        assert camps, "all-scope campaigns must not be empty"
        pct = camps[0]["completion_pct"]
        assert pct is not None, "completion_pct must be computed for all-scope"
        expected = round(100.0 * 10 / (10 + 5 + 40 + 5 + 10 + 0), 2)
        assert pct == expected, f"completion_pct {pct!r} != expected {expected!r}"


# ---------------------------------------------------------------------------
# R5: Warning — per-VIN recall entries missing catalog fields
# ---------------------------------------------------------------------------

class TestVehicleRecallCatalogFields:
    def test_vehicle_recalls_include_catalog_fields(self):
        """get_vehicle_recalls entries must include catalog fields (do_not_drive etc.)."""
        result = rs.get_vehicle_recalls(_VIN, _base_recall_cache())
        assert result["available"] is True
        camps = result["campaigns"]
        assert camps, "vehicle has a recall row"
        entry = camps[0]
        assert "do_not_drive" in entry, "do_not_drive must be in vehicle recall entry"
        assert "recall_class" in entry, "recall_class must be in vehicle recall entry"
        assert "safety_text" in entry, "safety_text must be in vehicle recall entry"
        assert entry["do_not_drive"] is True
        assert entry["recall_class"] == "safety"
        assert entry["safety_text"] == "Do not drive."


# ---------------------------------------------------------------------------
# R6: Warning — warranty candidates missing claimed/verdict filter
# ---------------------------------------------------------------------------

class TestWarrantyCandidatesFilter:
    def _warranty_cache(self, extra_candidates=()) -> dict:
        return {
            "computed_at": _COMPUTED_AT,
            "cohort": [{"vin": _VIN, "fleet_id": _FLEET_A}],
            "coverage": [],
            "claims": [],
            "candidates": [
                {"vin": _VIN, "verdict": "approved", "claimed": False},
                {"vin": _VIN, "verdict": "requires_review", "claimed": False},
                {"vin": _VIN, "verdict": "denied", "claimed": False},   # must exclude
                {"vin": _VIN, "verdict": "approved", "claimed": True},  # must exclude
                *extra_candidates,
            ],
        }

    def test_denied_candidate_excluded(self):
        """Denied candidates must not appear in get_warranty_claims results."""
        result = rs.get_warranty_claims(None, self._warranty_cache())
        assert result["available"] is True
        verdicts = [c.get("verdict") for c in result["candidates"]]
        assert "denied" not in verdicts, f"denied candidate leaked: {result['candidates']}"

    def test_claimed_candidate_excluded(self):
        """Claimed candidates must not appear in get_warranty_claims results."""
        result = rs.get_warranty_claims(None, self._warranty_cache())
        assert result["available"] is True
        claimed = [c for c in result["candidates"] if c.get("claimed")]
        assert not claimed, f"claimed candidate leaked: {claimed}"

    def test_approved_unclaimed_included(self):
        """Approved, not-claimed candidates must be included."""
        result = rs.get_warranty_claims(None, self._warranty_cache())
        assert result["available"] is True
        approved = [c for c in result["candidates"] if c.get("verdict") == "approved"]
        assert approved, "approved unclaimed candidate must be in results"
