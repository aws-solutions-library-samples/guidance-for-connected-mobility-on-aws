"""
Red-phase tests for the recall-source cache and routes — task 1.7.

Spec: .kiro/specs/2026-10-05-fi-recall-warranty-stage-c/spec.md § D15

These tests MUST FAIL until Group 6 (task 6.1) implements:
  - services/fleet_intelligence/recall_source.py   (cache + Athena reads)
  - and the recall routes are wired into services/fleet_intelligence/index.py

§ D15 contract pinned here:
  - Recall routes read S3 cache; cache older than 26 hours → "unavailable"
  - The vehicle route NEVER answers "no open recalls" unless the source was read
    (i.e. the cache was present and fresh).
  - Counts: CONFIRMED and POPULATION are two separate numbers, no summed column.
  - Safety text is returned byte for byte from the catalog, never truncated by any
    evidence cap or shortening logic.

All fixtures are explicit literals. No code-under-test called to construct them.
Athena and S3 clients are stubbed — no real AWS credentials are used.
"""
from __future__ import annotations

import datetime
import io
import json
from typing import Any
from unittest.mock import MagicMock, call, patch

import pytest


@pytest.fixture(autouse=True)
def _fi_lambda_env(monkeypatch):
    """The FI Lambda's Athena env (ui_stack.py names). The refresh reads them with
    no defaults, so every test sets them; test_recall_refresh_env.py covers absence."""
    monkeypatch.setenv("ADP_STAGE", "staging")
    monkeypatch.setenv("ATHENA_WORKGROUP", "cms-staging-analytics")
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", "s3://cms-staging-athena-results-test/fleet-intelligence/")


# ---------------------------------------------------------------------------
# Lazy-import helpers (tests fail at import time until the module is written)
# ---------------------------------------------------------------------------

def _import_recall_source():
    """Lazy import; each test reports a clear failure until recall_source.py exists."""
    try:
        from services.fleet_intelligence import recall_source as _mod
        return _mod
    except ImportError as exc:
        pytest.fail(
            "services/fleet_intelligence/recall_source.py does not exist yet — "
            f"implement it in task 6.1: {exc}"
        )


def _get(symbol: str):
    mod = _import_recall_source()
    if not hasattr(mod, symbol):
        pytest.fail(
            f"recall_source.py exists but does not define '{symbol}' — "
            "implement it in task 6.1"
        )
    return getattr(mod, symbol)


def _import_fi_handler():
    try:
        from services.fleet_intelligence import index as _mod
        return _mod
    except ImportError as exc:
        pytest.fail(f"services/fleet_intelligence/index.py failed to import: {exc}")


# ---------------------------------------------------------------------------
# Constants shared across tests
# ---------------------------------------------------------------------------

_STAGE = "staging"
_RECALL_CACHE_KEY = "recall"
_CACHE_MAX_AGE_HOURS = 26  # spec D15: > 26 hours → unavailable

_CAMPAIGN_ID_A = "MRD-2026-002"
_CAMPAIGN_ID_B = "MRD-2026-003"
_VIN_1 = "MRDNAZ2024000001"
_VIN_2 = "MRDNAZ2024000002"
_FLEET_ID = "flt-meridian-range-001"

# Full safety text — must pass through byte for byte.
# Deliberately includes: an em dash (U+2014), a trailing newline after the dash,
# a double space, and a curly right single quotation mark (U+2019). A mutant that
# normalises whitespace or strips non-ASCII characters fails the verbatim check.
_SAFETY_TEXT_FULL = (
    "Do not drive this vehicle until the remedy has been completed\u2014\n"
    "Park outside and away from structures.  "
    "The battery management unit may overheat and cause a thermal event "
    "under certain charging conditions\u2019."
)

_RECALL_SUMMARY_ROW = {
    "campaign_id": _CAMPAIGN_ID_A,
    "recall_class": "safety",
    "do_not_drive": True,
    "park_outside": True,
    "component": "HIGH VOLTAGE BATTERY",
    "summary": "Battery management unit may overheat.",
    "consequence": "Potential thermal event during charging.",
    "remedy": "Dealers will update the battery management software.",
    "safety_text": _SAFETY_TEXT_FULL,
    "confirmed": 47,
    "population": 312,
    "remedied": 5,
}

_RECALL_FLEET_ROWS = [
    {
        "campaign_id": _CAMPAIGN_ID_A,
        "fleet_id": _FLEET_ID,
        "confirmed": 47,
        "population": 312,
        "remedied": 5,
    },
    {
        "campaign_id": _CAMPAIGN_ID_B,
        "fleet_id": _FLEET_ID,
        "confirmed": 0,
        "population": 89,
        "remedied": 2,
    },
]

_RECALL_VEHICLE_ROWS = [
    {
        "campaign_id": _CAMPAIGN_ID_A,
        "vin": _VIN_1,
        "match_basis": "CONFIRMED",
        "confirming_code": "P0B77",
        "confirming_seen_on": "2026-07-15",
        "remedied": False,
    },
    {
        "campaign_id": _CAMPAIGN_ID_A,
        "vin": _VIN_2,
        "match_basis": "POPULATION",
        "confirming_code": None,
        "confirming_seen_on": None,
        "remedied": False,
    },
]

# A typical well-formed cache object (fresh).
_NOW = datetime.datetime(2026, 10, 5, 12, 0, 0, tzinfo=datetime.timezone.utc)

# G6-3: cohort lists every VIN that is managed, including the "unknown" VIN used
# by test_vehicle_route_can_return_empty_recalls_only_when_source_read.
_COHORT = [
    {"vin": _VIN_1, "fleet_id": _FLEET_ID, "vehicle_id": "MRDN0000000000001"},
    {"vin": _VIN_2, "fleet_id": _FLEET_ID, "vehicle_id": "MRDN0000000000002"},
    {"vin": "MRDNAZ2024999999", "fleet_id": _FLEET_ID, "vehicle_id": "VEH-MRDN-9999"},
]

_FRESH_CACHE = {
    "computed_at": "2026-10-05T10:00:00+00:00",   # 2 hours old — well within 26 h
    "fleet_summary": _RECALL_FLEET_ROWS,
    "vehicle_status": _RECALL_VEHICLE_ROWS,
    "campaigns": [_RECALL_SUMMARY_ROW],
    "cohort": _COHORT,
}

_STALE_CACHE = {
    "computed_at": "2026-10-04T09:00:00+00:00",   # 27 hours ago — just over the limit
    "fleet_summary": _RECALL_FLEET_ROWS,
    "vehicle_status": _RECALL_VEHICLE_ROWS,
    "campaigns": [_RECALL_SUMMARY_ROW],
    # No cohort — stale check fires first so malformed check is never reached.
}


# ---------------------------------------------------------------------------
# Helper: fake S3 client that returns a given cache payload
# ---------------------------------------------------------------------------

def _fake_s3_client(payload: dict | None):
    """Return a mock S3 client whose get_object returns payload (serialised),
    or raises NoSuchKey when payload is None."""
    client = MagicMock()
    if payload is None:
        from botocore.exceptions import ClientError
        client.get_object.side_effect = ClientError(
            {"Error": {"Code": "NoSuchKey", "Message": "Not Found"}},
            "GetObject",
        )
    else:
        body_bytes = json.dumps(payload).encode()
        client.get_object.return_value = {"Body": io.BytesIO(body_bytes)}
    return client


# ---------------------------------------------------------------------------
# 1 — Cache staleness: > 26 h → "unavailable" on the fleet summary route
# ---------------------------------------------------------------------------

class TestCacheStaleness:
    """spec D15: cache older than 26 hours → unavailable."""

    def test_fresh_cache_returns_data(self):
        """A cache 2 hours old is accepted and data is returned."""
        load_cache = _get("load_recall_cache")
        with patch("services.fleet_intelligence.recall_source._utcnow", return_value=_NOW):
            result = load_cache(cache=_FRESH_CACHE)
        assert result is not None
        assert result["available"] is True

    def test_stale_cache_returns_unavailable(self):
        """A cache 27 hours old is rejected — status 'unavailable'."""
        load_cache = _get("load_recall_cache")
        with patch("services.fleet_intelligence.recall_source._utcnow", return_value=_NOW):
            result = load_cache(cache=_STALE_CACHE)
        # Either the function returns None or a dict with available=False.
        if result is None:
            return  # acceptable: None means unavailable
        assert result.get("available") is not True, (
            "A 27-hour-old cache must NOT be served as available; "
            "spec D15 max age is 26 hours."
        )

    def test_absent_cache_returns_unavailable(self):
        """No cache object at all → unavailable."""
        load_cache = _get("load_recall_cache")
        result = load_cache(cache=None)
        if result is None:
            return
        assert result.get("available") is not True

    def test_cache_age_boundary_exactly_26_hours_is_still_fresh(self):
        """Exactly 26 hours old is within the limit."""
        load_cache = _get("load_recall_cache")
        edge_cache = {
            **_FRESH_CACHE,
            "computed_at": "2026-10-04T10:00:00+00:00",  # exactly 26 h before _NOW
        }
        with patch("services.fleet_intelligence.recall_source._utcnow", return_value=_NOW):
            result = load_cache(cache=edge_cache)
        # Exactly 26 h is still considered fresh.
        assert result is not None
        assert result.get("available") is True

    def test_cache_age_just_over_26_hours_is_unavailable(self):
        """26 hours and 1 minute → unavailable."""
        load_cache = _get("load_recall_cache")
        edge_cache = {
            **_FRESH_CACHE,
            "computed_at": "2026-10-04T09:59:00+00:00",  # 26 h 1 min before _NOW
        }
        with patch("services.fleet_intelligence.recall_source._utcnow", return_value=_NOW):
            result = load_cache(cache=edge_cache)
        if result is None:
            return
        assert result.get("available") is not True, (
            "26 h 1 min old cache must be unavailable."
        )


# ---------------------------------------------------------------------------
# 2 — "No open recalls" rule: only when source was actually read
# ---------------------------------------------------------------------------

class TestNoOpenRecallsRule:
    """spec D15: the vehicle route MUST NOT say 'no open recalls' unless the
    recall source was read successfully (i.e. fresh cache was present).

    This mirrors meridian_recalls.py's existing rule that carried over to the
    new recall_source design.
    """

    def test_vehicle_route_returns_unavailable_when_cache_absent(self):
        """When the cache is missing, the vehicle recall route reports unavailable,
        not 'no open recalls'.

        The old disjunction `available is not True or source_read is False`
        passes for {available: True, source_read: False, campaigns: []}, which a
        screen checking only `available` renders as "no open recalls". Use two
        separate assertions so either condition alone fails the test.
        """
        get_vehicle_recalls = _get("get_vehicle_recalls")
        with patch("services.fleet_intelligence.recall_source._utcnow", return_value=_NOW):
            result = get_vehicle_recalls(vin=_VIN_1, cache=None)
        assert result.get("available") is False, (
            "With no cache, get_vehicle_recalls must return available=False "
            "(not True, which would let a screen display 'no open recalls')."
        )
        assert "campaigns" not in result, (
            "With no cache, get_vehicle_recalls must omit the 'campaigns' key; "
            "an empty list would be misread as 'no open recalls'."
        )

    def test_vehicle_route_returns_unavailable_when_cache_stale(self):
        """Stale cache → vehicle route reports unavailable."""
        get_vehicle_recalls = _get("get_vehicle_recalls")
        with patch("services.fleet_intelligence.recall_source._utcnow", return_value=_NOW):
            result = get_vehicle_recalls(vin=_VIN_1, cache=_STALE_CACHE)
        if result is None:
            return
        assert result.get("available") is not True, (
            "With a stale cache, get_vehicle_recalls must not claim 'no open recalls'."
        )

    def test_vehicle_route_can_return_empty_recalls_only_when_source_read(self):
        """A vehicle with genuinely no matching campaigns returns an empty list,
        but ONLY when the cache is fresh (source was read)."""
        get_vehicle_recalls = _get("get_vehicle_recalls")
        # VIN not in any campaign row.
        unknown_vin = "MRDNAZ2024999999"
        with patch("services.fleet_intelligence.recall_source._utcnow", return_value=_NOW):
            result = get_vehicle_recalls(vin=unknown_vin, cache=_FRESH_CACHE)
        # When the source was read and the VIN truly has no campaigns, an empty
        # recalls list is allowed.
        assert result is not None
        assert result.get("available") is True, (
            "With a fresh cache, a VIN absent from all campaigns should still be "
            "'available' (source was read); the caller decides how to render it."
        )
        assert result.get("source_read") is not False


# ---------------------------------------------------------------------------
# 3 — CONFIRMED and POPULATION as two separate numbers; no summed field
# ---------------------------------------------------------------------------

class TestConfirmedPopulationNotSummed:
    """spec D15 and PRD Must Have 9: CONFIRMED and POPULATION are never
    collapsed into one 'affected' count."""

    def test_fleet_summary_has_confirmed_and_population_as_separate_fields(self):
        """The fleet summary for each campaign has distinct `confirmed` and
        `population` keys, and no numeric field carries their sum."""
        get_fleet_summary = _get("get_fleet_summary")
        with patch("services.fleet_intelligence.recall_source._utcnow", return_value=_NOW):
            result = get_fleet_summary(fleet_id=_FLEET_ID, cache=_FRESH_CACHE)
        assert result is not None
        assert result.get("available") is True
        campaigns = result.get("campaigns", [])
        assert len(campaigns) >= 1, "Expected at least one campaign in fleet summary."
        for campaign in campaigns:
            assert "confirmed" in campaign, (
                f"Campaign {campaign.get('campaign_id')} missing 'confirmed' field."
            )
            assert "population" in campaign, (
                f"Campaign {campaign.get('campaign_id')} missing 'population' field."
            )
            # No 'affected' or 'total' field that would sum the two.
            for forbidden in ("affected", "total_affected", "affected_count", "total_count"):
                assert forbidden not in campaign, (
                    f"Campaign has a summed '{forbidden}' field — spec D15 and PRD Must Have 9 "
                    "require CONFIRMED and POPULATION as two separate numbers."
                )
            # A 'vehicles_total = confirmed + population' field would pass the
            # name-based check above; assert that no numeric field carries the sum.
            confirmed = campaign.get("confirmed", 0)
            population = campaign.get("population", 0)
            if isinstance(confirmed, (int, float)) and isinstance(population, (int, float)):
                sum_val = confirmed + population
                for key, val in campaign.items():
                    if isinstance(val, (int, float)) and key not in (
                        "confirmed", "population", "remedied"
                    ):
                        assert val != sum_val, (
                            f"Field '{key}' has value {val!r} which equals "
                            f"confirmed ({confirmed}) + population ({population}) = {sum_val}. "
                            "Spec D15 and PRD MH9 require CONFIRMED and POPULATION to remain "
                            "separate — never combined into a single count."
                        )

    def test_confirmed_and_population_values_are_independent(self):
        """The values of `confirmed` and `population` differ as in the fixture
        (they are not the same number)."""
        get_fleet_summary = _get("get_fleet_summary")
        with patch("services.fleet_intelligence.recall_source._utcnow", return_value=_NOW):
            result = get_fleet_summary(fleet_id=_FLEET_ID, cache=_FRESH_CACHE)
        campaigns = result.get("campaigns", [])
        campaign_a = next(
            (c for c in campaigns if c.get("campaign_id") == _CAMPAIGN_ID_A), None
        )
        assert campaign_a is not None, "Expected campaign A in fleet summary."
        # Fixture: confirmed=47, population=312 — they must survive unchanged.
        assert campaign_a["confirmed"] == 47
        assert campaign_a["population"] == 312
        assert campaign_a["confirmed"] != campaign_a["population"], (
            "confirmed must not equal population; they represent different match bases."
        )

    def test_vehicle_status_has_match_basis_not_a_combined_status(self):
        """Per-vehicle recall status carries `match_basis` (CONFIRMED / POPULATION),
        never a merged field."""
        get_vehicle_recalls = _get("get_vehicle_recalls")
        with patch("services.fleet_intelligence.recall_source._utcnow", return_value=_NOW):
            result = get_vehicle_recalls(vin=_VIN_1, cache=_FRESH_CACHE)
        vehicle_campaigns = result.get("campaigns", [])
        assert len(vehicle_campaigns) >= 1
        for entry in vehicle_campaigns:
            assert "match_basis" in entry, (
                "Vehicle recall entry is missing 'match_basis' (CONFIRMED/POPULATION)."
            )
            assert entry["match_basis"] in ("CONFIRMED", "POPULATION"), (
                f"Unexpected match_basis value: {entry['match_basis']!r}"
            )


# ---------------------------------------------------------------------------
# 4 — Safety text returned byte for byte; never truncated
# ---------------------------------------------------------------------------

class TestSafetyTextVerbatim:
    """spec D15: safety text is returned byte for byte from the catalog,
    never truncated by any evidence cap.

    The fixture _SAFETY_TEXT_FULL intentionally contains non-ASCII characters
    (U+2014 em dash, U+2019 curly apostrophe), a trailing newline, and a double
    space. A whitespace-normalising mutant or an ASCII-truncating mutant fails
    the exact-equality comparison.
    """

    def test_campaign_safety_text_equals_catalog_text(self):
        """The safety_text on a campaign row equals the fixture's full text,
        including non-ASCII characters, the embedded newline, and the double space."""
        get_fleet_summary = _get("get_fleet_summary")
        with patch("services.fleet_intelligence.recall_source._utcnow", return_value=_NOW):
            result = get_fleet_summary(fleet_id=_FLEET_ID, cache=_FRESH_CACHE)
        campaigns = result.get("campaigns", [])
        campaign_a = next(
            (c for c in campaigns if c.get("campaign_id") == _CAMPAIGN_ID_A), None
        )
        assert campaign_a is not None
        # safety_text must be returned verbatim — byte for byte.
        got = campaign_a.get("safety_text") or campaign_a.get("disclosure_txt")
        assert got is not None, (
            "Campaign must include safety_text / disclosure_txt field."
        )
        assert got == _SAFETY_TEXT_FULL, (
            "Safety text was not returned byte for byte.\n"
            f"Expected ({len(_SAFETY_TEXT_FULL)} chars): {_SAFETY_TEXT_FULL!r}\n"
            f"Got      ({len(got)} chars): {got!r}"
        )

    def test_safety_text_is_not_truncated_by_a_short_cap(self):
        """Even if an evidence cap is applied elsewhere, the safety text must
        never be shortened.

        Tests that text longer than a typical 200-char evidence cap (364 chars
        here) is returned intact.
        """
        long_safety_text = "A" * 300 + " do not drive." + "B" * 50
        cache_with_long_text = {
            **_FRESH_CACHE,
            "campaigns": [
                {
                    **_RECALL_SUMMARY_ROW,
                    "safety_text": long_safety_text,
                }
            ],
        }
        get_fleet_summary = _get("get_fleet_summary")
        with patch("services.fleet_intelligence.recall_source._utcnow", return_value=_NOW):
            result = get_fleet_summary(fleet_id=_FLEET_ID, cache=cache_with_long_text)
        campaigns = result.get("campaigns", [])
        assert campaigns, "Expected at least one campaign."
        got = campaigns[0].get("safety_text") or campaigns[0].get("disclosure_txt")
        assert got == long_safety_text, (
            f"Long safety text ({len(long_safety_text)} chars) was truncated to "
            f"{len(got) if got else 'None'} chars."
        )

    def test_do_not_drive_text_preserved_verbatim(self):
        """The phrase 'do not drive' inside safety_text is never altered."""
        get_fleet_summary = _get("get_fleet_summary")
        with patch("services.fleet_intelligence.recall_source._utcnow", return_value=_NOW):
            result = get_fleet_summary(fleet_id=_FLEET_ID, cache=_FRESH_CACHE)
        campaigns = result.get("campaigns", [])
        safety_a = next(
            (c.get("safety_text") or c.get("disclosure_txt") for c in campaigns
             if c.get("campaign_id") == _CAMPAIGN_ID_A),
            None,
        )
        assert safety_a is not None
        assert "do not drive" in safety_a.lower(), (
            "'do not drive' instruction not present in returned safety text."
        )


# ---------------------------------------------------------------------------
# 5 — NextToken paging for Athena selection
# ---------------------------------------------------------------------------

class TestNextTokenPaging:
    """spec D15 / pattern shared with all ADP source reads:
    Athena GetQueryResults must follow NextToken to the end.

    Uses MagicMock (not Stubber) so the test does not pin incidental structure
    like the exact number of get_query_execution polls, query order, or absence
    of MaxResults.

    Assertions:
      (a) GetQueryResults was called at least twice (NextToken followed).
      (b) One call forwarded NextToken from page 1.
      (c) Both campaign rows from the paged query reach the output.

    The mock provides distinct QueryExecutionIds per query so that additional
    queries in a real D15 refresh (recall_vehicle_status, warranty_coverage, etc.)
    can run without raising StopIteration from an exhausted side_effect list.
    The fleet_summary query (first) is paged in two; every other query gets one
    empty page.  Check (c) is unconditional — removing the blanket except was
    the W-3 fix (an except Exception swallowing errors from later queries caused
    check (c) to be silently skipped for multi-query implementations).
    """

    def test_recall_cache_refresh_follows_next_token(self):
        """When Athena returns a NextToken on page 1, the refresh reads page 2."""
        refresh_recall_cache = _get("refresh_recall_cache")

        # Distinct IDs per query so a multi-query refresh can run its full set.
        _FLEET_SUMMARY_QID = "qid-fleet-summary"
        _query_counter = [0]

        def _start_query(**kwargs):
            _query_counter[0] += 1
            qid = (
                _FLEET_SUMMARY_QID
                if _query_counter[0] == 1
                else f"qid-other-{_query_counter[0]}"
            )
            return {"QueryExecutionId": qid, "ResponseMetadata": {}}

        athena = MagicMock()
        athena.start_query_execution.side_effect = _start_query
        athena.get_query_execution.return_value = {
            "QueryExecution": {
                "Status": {"State": "SUCCEEDED"},
            },
            "ResponseMetadata": {},
        }

        # Page 1 of the fleet_summary query — data row + NextToken.
        page1 = {
            "ResultSet": {
                "Rows": [
                    {"Data": [
                        {"VarCharValue": "campaign_id"},
                        {"VarCharValue": "fleet_id"},
                        {"VarCharValue": "confirmed"},
                        {"VarCharValue": "population"},
                        {"VarCharValue": "remedied"},
                    ]},
                    {"Data": [
                        {"VarCharValue": _CAMPAIGN_ID_A},
                        {"VarCharValue": _FLEET_ID},
                        {"VarCharValue": "47"},
                        {"VarCharValue": "312"},
                        {"VarCharValue": "5"},
                    ]},
                ],
                "ResultSetMetadata": {"ColumnInfo": []},
            },
            "NextToken": "token-page-2",
            "ResponseMetadata": {},
        }
        # Page 2 — no NextToken; paging must stop here.
        page2 = {
            "ResultSet": {
                "Rows": [
                    {"Data": [
                        {"VarCharValue": _CAMPAIGN_ID_B},
                        {"VarCharValue": _FLEET_ID},
                        {"VarCharValue": "0"},
                        {"VarCharValue": "89"},
                        {"VarCharValue": "2"},
                    ]},
                ],
                "ResultSetMetadata": {"ColumnInfo": []},
            },
            "ResponseMetadata": {},
        }
        # Empty page returned for every other query (vehicle_status, warranty, claims …).
        _empty_page = {
            "ResultSet": {
                "Rows": [],
                "ResultSetMetadata": {"ColumnInfo": []},
            },
            "ResponseMetadata": {},
        }

        # W-3 fix: drive get_query_results by QueryExecutionId so that additional
        # queries don't exhaust a flat side_effect list and trigger StopIteration
        # (which caused check (c) to be skipped under the old except Exception guard).
        _fleet_sum_calls = [0]

        def _get_query_results(**kwargs):
            qid = kwargs.get("QueryExecutionId", "")
            if qid == _FLEET_SUMMARY_QID:
                _fleet_sum_calls[0] += 1
                if _fleet_sum_calls[0] == 1:
                    return page1
                return page2
            return _empty_page

        athena.get_query_results.side_effect = _get_query_results

        result = refresh_recall_cache(athena_client=athena, fleet_id=_FLEET_ID)

        # (a) GetQueryResults must have been called at least twice.
        calls = athena.get_query_results.call_args_list
        assert len(calls) >= 2, (
            f"Expected ≥2 GetQueryResults calls (page 1 + page 2 via NextToken); "
            f"got {len(calls)}. NextToken paging is not implemented."
        )
        # (b) One call must have forwarded the NextToken from page 1.
        # The assertion intentionally ignores extra kwargs (e.g. MaxResults=1000).
        page2_calls = [
            c for c in calls
            if c.kwargs.get("NextToken") == "token-page-2"
        ]
        assert page2_calls, (
            "One GetQueryResults call must carry NextToken='token-page-2'. "
            f"Calls: {[c.kwargs for c in calls]}. "
            "Mutation guard: 'no_paging' (breaks on first page) → no call with NextToken."
        )
        # (c) Both campaign rows must reach the output — unconditional.
        # W-3 fix: removed `except Exception: result = None` and the guarded
        # `if result is not None` so that 'paging_drops_rows' (which returns only
        # page-2 rows) is caught even when the implementation runs multiple queries.
        fleet_summary = result.get("fleet_summary", [])
        campaign_ids_in_output = {r.get("campaign_id") for r in fleet_summary}
        assert _CAMPAIGN_ID_A in campaign_ids_in_output, (
            f"Page-1 campaign {_CAMPAIGN_ID_A!r} must be in the output fleet_summary. "
            f"Got: {campaign_ids_in_output!r}. "
            "Mutation guard: 'paging_drops_rows' (resets rows each page) → "
            "only page-2 rows survive → campaign A is lost."
        )
        assert _CAMPAIGN_ID_B in campaign_ids_in_output, (
            f"Page-2 campaign {_CAMPAIGN_ID_B!r} must be in the output fleet_summary. "
            f"Got: {campaign_ids_in_output!r}."
        )
