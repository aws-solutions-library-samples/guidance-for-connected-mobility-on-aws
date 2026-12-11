"""
Tests for recall_source.py pure-read functions — additional coverage (G6-3).

Covers: not_in_cohort, missing_cohort, all-scope aggregation, verdict verbatim,
paid_amount_usd only for Paid, recovered_ytd = sum of months, 26 h boundary.

All fixtures are explicit literals; no AWS calls.
"""
from __future__ import annotations

import datetime
from unittest.mock import patch

import pytest

from services.fleet_intelligence import recall_source as rs

# ---------------------------------------------------------------------------
# Shared constants
# ---------------------------------------------------------------------------

_NOW = datetime.datetime(2026, 10, 5, 12, 0, 0, tzinfo=datetime.timezone.utc)
_FLEET_A = "flt-meridian-range-001"
_FLEET_B = "flt-meridian-range-002"
_VIN_1 = "MRDNAZ2024000001"
_VIN_2 = "MRDNAZ2024000002"
_VIN_OUTSIDER = "MRDNAZ2024999888"   # not in cohort
_CAMPAIGN_A = "MRD-2026-002"
_CAMPAIGN_B = "MRD-2026-003"

# Fresh base cache — 2 h old, has cohort.
_BASE_CACHE = {
    "computed_at": "2026-10-05T10:00:00+00:00",
    "campaigns": [
        # Trailing newline on safety_text: .strip() mutation removes it and fails
        # test_safety_text_trailing_whitespace_preserved.
        {"campaign_id": _CAMPAIGN_A, "recall_class": "safety",
         "do_not_drive": False, "park_outside": False, "safety_text": "Safety text verbatim.\n"},
        {"campaign_id": _CAMPAIGN_B, "recall_class": "voluntary",
         "do_not_drive": False, "park_outside": False, "safety_text": "Voluntary text."},
    ],
    "fleet_summary": [
        {"campaign_id": _CAMPAIGN_A, "fleet_id": _FLEET_A,
         "confirmed": 10, "population": 50, "remedied": 2},
        {"campaign_id": _CAMPAIGN_A, "fleet_id": _FLEET_B,
         "confirmed": 5,  "population": 20, "remedied": 1},
        {"campaign_id": _CAMPAIGN_B, "fleet_id": _FLEET_A,
         "confirmed": 0,  "population": 30, "remedied": 0},
    ],
    "vehicle_status": [
        {"campaign_id": _CAMPAIGN_A, "vin": _VIN_1,
         "match_basis": "CONFIRMED", "remedied": False},
    ],
    "coverage": [
        {"vin": _VIN_1, "expires_within_30d": True},
        {"vin": _VIN_2, "expires_within_30d": False},
    ],
    "claims": [
        {"vin": _VIN_1, "claim_id": "CLM-001", "status": "Paid",
         "verdict": "Accepted",  "verdict_reason": "Parts replaced per bulletin.",
         "claimed_amount_usd": 800.0, "paid_amount_usd": 750.0,
         "paid_at": "2026-10-01"},
        {"vin": _VIN_2, "claim_id": "CLM-002", "status": "Denied",
         "verdict": "Denied",    "verdict_reason": "Out of warranty.",
         "claimed_amount_usd": 200.0, "paid_amount_usd": None,
         "paid_at": None},
        {"vin": _VIN_1, "claim_id": "CLM-003", "status": "Paid",
         "verdict": "Accepted",  "verdict_reason": "Covered under recall.",
         "claimed_amount_usd": 300.0, "paid_amount_usd": 300.0,
         "paid_at": "2026-09-15"},
    ],
    "candidates": [
        {"vin": _VIN_2, "candidate_id": "CAND-001", "verdict": "approved",
         "verdict_reason": "Matches recall criteria."},
    ],
    "cohort": [
        {"vin": _VIN_1, "fleet_id": _FLEET_A, "vehicle_id": "VEH-0001"},
        {"vin": _VIN_2, "fleet_id": _FLEET_A, "vehicle_id": "VEH-0002"},
    ],
}


def _patched(**kwargs):
    """Return a cache with top-level keys replaced by kwargs."""
    return {**_BASE_CACHE, **kwargs}


# ---------------------------------------------------------------------------
# G6-3 cohort gate
# ---------------------------------------------------------------------------

class TestCohortGate:

    def test_not_in_cohort_returns_unavailable_no_campaigns(self):
        """VIN outside the cohort → available=False, reason=not_in_cohort, no campaigns."""
        with patch.object(rs, "_utcnow", return_value=_NOW):
            result = rs.get_vehicle_recalls(vin=_VIN_OUTSIDER, cache=_BASE_CACHE)
        assert result.get("available") is False
        assert result.get("reason") == "not_in_cohort"
        assert "campaigns" not in result

    def test_missing_cohort_key_makes_cache_unavailable(self):
        """A slice with no cohort key is malformed — load_recall_cache returns None."""
        no_cohort = {k: v for k, v in _BASE_CACHE.items() if k != "cohort"}
        with patch.object(rs, "_utcnow", return_value=_NOW):
            result = rs.load_recall_cache(no_cohort)
        assert result is None, (
            "A slice missing 'cohort' must be treated as malformed (unavailable)."
        )

    def test_non_list_cohort_makes_cache_unavailable(self):
        """cohort=None (not a list) → malformed."""
        with patch.object(rs, "_utcnow", return_value=_NOW):
            result = rs.load_recall_cache(_patched(cohort=None))
        assert result is None

    def test_blocking_recalls_none_for_vin_not_in_cohort(self):
        """blocking_recalls returns None (not []) when VIN is outside the cohort."""
        with patch.object(rs, "_utcnow", return_value=_NOW):
            result = rs.blocking_recalls(vin=_VIN_OUTSIDER, cache=_BASE_CACHE)
        assert result is None, (
            "blocking_recalls must return None for a VIN not in the cohort "
            "so the caller fails closed."
        )


# ---------------------------------------------------------------------------
# All-scope aggregation — never sums confirmed + population
# ---------------------------------------------------------------------------

class TestAllScopeAggregation:

    def test_all_scope_sums_confirmed_and_population_independently(self):
        """fleet_id=None aggregates confirmed across fleets, population across fleets."""
        with patch.object(rs, "_utcnow", return_value=_NOW):
            result = rs.get_fleet_summary(fleet_id=None, cache=_BASE_CACHE)
        assert result.get("available") is True
        cmap = {c["campaign_id"]: c for c in result.get("campaigns", [])}
        a = cmap[_CAMPAIGN_A]
        assert a["confirmed"] == 15      # 10 + 5
        assert a["population"] == 70     # 50 + 20
        assert a["remedied"] == 3        # 2 + 1

    def test_all_scope_never_exposes_sum_as_a_field(self):
        """No numeric field on a campaign row carries confirmed + population."""
        with patch.object(rs, "_utcnow", return_value=_NOW):
            result = rs.get_fleet_summary(fleet_id=None, cache=_BASE_CACHE)
        for c in result.get("campaigns", []):
            conf = c.get("confirmed", 0)
            pop  = c.get("population", 0)
            if isinstance(conf, (int, float)) and isinstance(pop, (int, float)):
                forbidden = conf + pop
                for key, val in c.items():
                    if isinstance(val, (int, float)) and key not in (
                        "confirmed", "population", "remedied"
                    ):
                        assert val != forbidden, (
                            f"Field '{key}'={val} equals confirmed+population={forbidden}."
                        )


# ---------------------------------------------------------------------------
# Verdict word and reason verbatim
# ---------------------------------------------------------------------------

class TestVerdictVerbatim:

    def test_verdict_and_verdict_reason_returned_verbatim(self):
        """verdict and verdict_reason are passed through without normalisation."""
        with patch.object(rs, "_utcnow", return_value=_NOW):
            result = rs.get_warranty_claims(fleet_id=_FLEET_A, cache=_BASE_CACHE)
        assert result.get("available") is True
        claims_by_id = {c["claim_id"]: c for c in result.get("claims", [])}
        assert claims_by_id["CLM-001"]["verdict"] == "Accepted"
        assert claims_by_id["CLM-001"]["verdict_reason"] == "Parts replaced per bulletin."
        assert claims_by_id["CLM-002"]["verdict"] == "Denied"
        assert claims_by_id["CLM-002"]["verdict_reason"] == "Out of warranty."


# ---------------------------------------------------------------------------
# paid_amount_usd only for Paid
# ---------------------------------------------------------------------------

    def test_safety_text_trailing_whitespace_preserved(self):
        """safety_text is returned byte-for-byte, including trailing newline.

        Mutation guard: applying .strip() to the returned safety_text removes the
        trailing newline and this test fails.
        """
        with patch.object(rs, "_utcnow", return_value=_NOW):
            result = rs.get_fleet_summary(fleet_id=_FLEET_A, cache=_BASE_CACHE)
        campaigns = result.get("campaigns", [])
        a = next((c for c in campaigns if c.get("campaign_id") == _CAMPAIGN_A), None)
        assert a is not None
        got = a.get("safety_text")
        assert got == "Safety text verbatim.\n", (
            f"Expected 'Safety text verbatim.\\n' (with trailing newline); got {got!r}."
        )

    def test_paid_amount_null_for_non_paid_claims(self):
        """A claim with status != 'Paid' must have paid_amount_usd=None."""
        with patch.object(rs, "_utcnow", return_value=_NOW):
            result = rs.get_warranty_claims(fleet_id=_FLEET_A, cache=_BASE_CACHE)
        denied = next(c for c in result["claims"] if c["claim_id"] == "CLM-002")
        assert denied["paid_amount_usd"] is None, (
            "paid_amount_usd must be None for a Denied claim."
        )

    def test_paid_amount_preserved_for_paid_claims(self):
        """A claim with status='Paid' keeps its paid_amount_usd."""
        with patch.object(rs, "_utcnow", return_value=_NOW):
            result = rs.get_warranty_claims(fleet_id=_FLEET_A, cache=_BASE_CACHE)
        paid = next(c for c in result["claims"] if c["claim_id"] == "CLM-001")
        assert paid["paid_amount_usd"] == 750.0


# ---------------------------------------------------------------------------
# YTD by month sums to recovered_ytd_usd
# ---------------------------------------------------------------------------

class TestYtdByMonth:

    def test_recovered_ytd_equals_sum_of_monthly_rows(self):
        """recovered_ytd_usd must equal sum(e['usd'] for e in recovered_by_month)."""
        today = datetime.date(2026, 10, 5)
        with patch.object(rs, "_utcnow", return_value=_NOW):
            result = rs.get_warranty_summary(
                fleet_id=_FLEET_A, cache=_BASE_CACHE, today=today
            )
        ytd = result.get("recovered_ytd_usd", -1)
        by_month = result.get("recovered_by_month", [])
        assert by_month, "recovered_by_month must not be empty."
        total = sum(e["usd"] for e in by_month)
        assert abs(ytd - total) < 0.01, (
            f"recovered_ytd_usd={ytd} != sum of monthly rows={total}."
        )

    def test_monthly_rows_span_january_to_today(self):
        """Rows cover every month from January through today's month."""
        today = datetime.date(2026, 10, 5)
        with patch.object(rs, "_utcnow", return_value=_NOW):
            result = rs.get_warranty_summary(
                fleet_id=_FLEET_A, cache=_BASE_CACHE, today=today
            )
        months = [e["month"] for e in result.get("recovered_by_month", [])]
        assert months[0] == "2026-01"
        assert months[-1] == "2026-10"
        assert len(months) == 10


# ---------------------------------------------------------------------------
# 26 h boundary
# ---------------------------------------------------------------------------

class TestCacheAgeBoundary:

    def test_exactly_26_hours_is_fresh(self):
        """computed_at exactly 26 h before _NOW is within the limit."""
        exactly_26h = {
            **_BASE_CACHE,
            "computed_at": "2026-10-04T10:00:00+00:00",  # 26 h before _NOW
        }
        with patch.object(rs, "_utcnow", return_value=_NOW):
            result = rs.load_recall_cache(exactly_26h)
        assert result is not None
        assert result.get("available") is True

    def test_one_second_over_26_hours_is_stale(self):
        """1 s past 26 h → stale → None."""
        over_26h = {
            **_BASE_CACHE,
            "computed_at": "2026-10-04T09:59:59+00:00",  # 26 h 1 s before _NOW
        }
        with patch.object(rs, "_utcnow", return_value=_NOW):
            result = rs.load_recall_cache(over_26h)
        assert result is None, (
            "A cache 26 h 1 s old must be treated as stale (unavailable)."
        )
