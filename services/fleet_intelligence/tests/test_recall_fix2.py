"""Round-2 B1 fixes: G6-21 kind-aware slice + row shapes, G6-21 snapshot both kinds.

Failing before fixes; passing after.  Tests run under:
  .venv/bin/python -m pytest services/fleet_intelligence/tests -q -p no:cacheprovider
"""
from __future__ import annotations

import datetime
from unittest.mock import patch

import pytest

import services.fleet_intelligence.recall_source as rs

_NOW = datetime.datetime(2026, 10, 5, 12, 0, 0, tzinfo=datetime.timezone.utc)
_COMPUTED_AT = "2026-10-05T10:00:00+00:00"
_VIN = "MRDNAZ2024000001"
_FLEET_A = "flt-meridian-range-001"
_CAMPAIGN_A = "MRD-2026-002"


@pytest.fixture(autouse=True)
def _clock(monkeypatch):
    monkeypatch.setattr(rs, "_utcnow", lambda: _NOW, raising=False)


def _recall_base() -> dict:
    return {
        "computed_at": _COMPUTED_AT,
        "campaigns": [{"campaign_id": _CAMPAIGN_A, "do_not_drive": False, "park_outside": False}],
        "fleet_summary": [],
        "vehicle_status": [{"campaign_id": _CAMPAIGN_A, "vin": _VIN, "remedied": False}],
        "cohort": [{"vin": _VIN, "fleet_id": _FLEET_A}],
    }


def _warranty_base() -> dict:
    return {
        "computed_at": _COMPUTED_AT,
        "coverage": [],
        "claims": [],
        "candidates": [],
        "cohort": [{"vin": _VIN, "fleet_id": _FLEET_A}],
    }


# ---------------------------------------------------------------------------
# G6-21 kind-aware check (Critical)
# ---------------------------------------------------------------------------

class TestKindAwareSlice:
    def test_cohort_only_recall_is_unavailable(self):
        """A cache with cohort only (no recall lists) must be rejected for kind='recall'."""
        bare = {"computed_at": _COMPUTED_AT, "cohort": [{"vin": _VIN, "fleet_id": _FLEET_A}]}
        assert rs.load_recall_cache(bare, kind="recall") is None, (
            "Cohort-only recall cache: no campaigns/vehicle_status/fleet_summary → None."
        )

    def test_cohort_only_warranty_is_unavailable(self):
        """A cache with cohort only (no warranty lists) must be rejected for kind='warranty'."""
        bare = {"computed_at": _COMPUTED_AT, "cohort": [{"vin": _VIN, "fleet_id": _FLEET_A}]}
        assert rs.load_recall_cache(bare, kind="warranty") is None, (
            "Cohort-only warranty cache: no coverage/claims/candidates → None."
        )

    def test_recall_with_all_lists_is_available(self):
        assert rs.load_recall_cache(_recall_base(), kind="recall") is not None

    def test_warranty_with_all_lists_is_available(self):
        assert rs.load_recall_cache(_warranty_base(), kind="warranty") is not None

    def test_recall_kind_ignores_absent_warranty_lists(self):
        """kind='recall' must not require coverage/claims/candidates."""
        cache = dict(_recall_base())  # no warranty lists
        assert rs.load_recall_cache(cache, kind="recall") is not None

    def test_bad_row_type_in_vehicle_status_returns_none(self):
        """vehicle_status element that is a string → None (not AttributeError/500)."""
        cache = {**_recall_base(), "vehicle_status": ["not-a-dict"]}
        assert rs.load_recall_cache(cache, kind="recall") is None

    def test_cohort_row_without_vin_returns_none(self):
        """Cohort row missing vin → None (not KeyError in blocking_recalls)."""
        cache = {**_recall_base(), "cohort": [{"fleet_id": _FLEET_A}]}
        assert rs.load_recall_cache(cache, kind="recall") is None

    def test_fleet_summary_row_with_null_confirmed_returns_none(self):
        """fleet_summary row with confirmed=null → None (not TypeError in aggregation)."""
        cache = {**_recall_base(),
                 "fleet_summary": [{"campaign_id": _CAMPAIGN_A, "confirmed": None,
                                    "population": 5, "remedied": 0}]}
        assert rs.load_recall_cache(cache, kind="recall") is None

    def test_campaign_without_campaign_id_returns_none(self):
        """campaigns row missing campaign_id → None (not KeyError)."""
        cache = {**_recall_base(), "campaigns": [{"recall_class": "safety"}]}
        assert rs.load_recall_cache(cache, kind="recall") is None

    def test_warranty_coverage_row_without_vin_returns_none(self):
        """warranty coverage row missing vin → None."""
        cache = {**_warranty_base(), "coverage": [{"coverage_group": "basic"}]}
        assert rs.load_recall_cache(cache, kind="warranty") is None


# ---------------------------------------------------------------------------
# N2 positive control: recall snapshot (matching dates → no raise)
# ---------------------------------------------------------------------------

class TestRecallSnapshotPositiveControl:
    def test_matching_managed_as_of_does_not_raise(self, monkeypatch):
        """read_recall_group with vehicle_status.managed_as_of == cohort → returns normally.

        Mutant N2 (`if mismatched or vehicle_status: raise`) refuses every refresh
        with non-empty status rows.  This test catches it.
        """
        DATE = "2026-10-05"

        def _fake(sql, **kw):
            if "recall_fleet_summary" in sql:
                return []
            if "recall_vehicle_status" in sql:
                return [{"campaign_id": _CAMPAIGN_A, "vin": _VIN,
                          "fleet_id": _FLEET_A, "match_basis": "POPULATION",
                          "confirming_code": None, "confirming_seen_on": None,
                          "confirming_source": None, "remedied": "false",
                          "remedy_ref": None, "remedied_on": None,
                          "rule_version": "1", "managed_as_of": DATE}]
            if "recall_campaigns_received" in sql:
                return []
            if "managed_vehicles" in sql:
                return [{"vin": _VIN, "fleet_id": _FLEET_A, "snapshot_date": DATE}]
            return []

        monkeypatch.setenv("ADP_STAGE", "staging")
        monkeypatch.setenv("ATHENA_WORKGROUP", "wg")
        monkeypatch.setenv("ATHENA_OUTPUT_LOC", "s3://b/p/")
        with patch("services.fleet_intelligence.adp_source.run_query", _fake):
            result = rs.read_recall_group(None, stage="staging",
                                          workgroup="wg", results_s3_path="s3://b/p/")
        assert isinstance(result.get("cohort"), list) and len(result["cohort"]) == 1, (
            "Matching managed_as_of must NOT raise — read_recall_group must return with cohort. "
            "Mutant N2: `if mismatched or vehicle_status: raise` blocks every refresh."
        )


# ---------------------------------------------------------------------------
# Warranty snapshot (New Warning)
# ---------------------------------------------------------------------------

class TestWarrantySnapshot:
    def _make_fake(self, *, cov_date: str, cohort_date: str):
        def _fake(sql, **kw):
            if "warranty_coverage" in sql:
                return [{"vin": _VIN, "fleet_id": _FLEET_A,
                          "coverage_group": "basic", "in_service_date": "2024-01-01",
                          "managed_as_of": cov_date, "not_in_service": "false",
                          "miles_to_date": None, "ends_on": None, "miles_limit": None,
                          "miles_left": None, "daily_avg_miles_30d": None,
                          "expires_within_30d": "false"}]
            if "WITH mv AS" in sql:      # claims / candidates sub-selects
                return []
            if "managed_vehicles" in sql:   # _read_cohort
                return [{"vin": _VIN, "fleet_id": _FLEET_A, "snapshot_date": cohort_date}]
            return []
        return _fake

    def _env(self, monkeypatch):
        monkeypatch.setenv("ADP_STAGE", "staging")
        monkeypatch.setenv("ATHENA_WORKGROUP", "wg")
        monkeypatch.setenv("ATHENA_OUTPUT_LOC", "s3://b/p/")

    def test_mismatched_warranty_managed_as_of_raises(self, monkeypatch):
        """read_warranty_group raises when coverage.managed_as_of ≠ cohort.managed_as_of."""
        self._env(monkeypatch)
        fake = self._make_fake(cov_date="2026-09-30", cohort_date="2026-10-05")
        with patch("services.fleet_intelligence.adp_source.run_query", fake):
            with pytest.raises(Exception, match=r"managed_as_of|snapshot"):
                rs.read_warranty_group(None, stage="staging",
                                       workgroup="wg", results_s3_path="s3://b/p/")

    def test_matching_warranty_managed_as_of_returns(self, monkeypatch):
        """read_warranty_group with equal dates returns normally (positive control)."""
        self._env(monkeypatch)
        fake = self._make_fake(cov_date="2026-10-05", cohort_date="2026-10-05")
        with patch("services.fleet_intelligence.adp_source.run_query", fake):
            result = rs.read_warranty_group(None, stage="staging",
                                            workgroup="wg", results_s3_path="s3://b/p/")
        assert isinstance(result.get("cohort"), list)
