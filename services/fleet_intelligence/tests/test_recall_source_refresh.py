"""Tests for recall_source.py — refresh, slicing, and part-A fixes (G6.1 part C).

Covers:
  - Column pins: our SQL constants vs. vendored source SQL/schema (G6-12).
    Vendored files live in tests/data/recall_sources/ (ADP commit 83132d44,
    DMS commit e94c615).  Hermetic: reads only local files, no shell commands.
  - NULL refusal: never-null columns raise ValueError.
  - Bool strictness: 'false' is NOT remedied.
  - safety_text join: summary + "\\n\\n" + consequence + "\\n\\n" + remedy.
  - Slices partition the cohort: every VIN appears in exactly one vin-shard.
  - Part-A fixes: naive TS rejected; future TS rejected; missing catalog blocks;
    money rounded to cents.
  - Group isolation: read_recall_group failure doesn't call warranty queries;
    read_warranty_group failure doesn't call recall queries.
  - slice_cache works on a warranty-only dict (no recall keys).

All tests are unit-level; no AWS calls are made.
"""
from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

import services.fleet_intelligence.recall_source as rs

@pytest.fixture(autouse=True)
def _fi_lambda_env(monkeypatch):
    """The FI Lambda's Athena env (ui_stack.py names). The refresh reads them with
    no defaults, so every test sets them; test_recall_refresh_env.py covers absence."""
    monkeypatch.setenv("ADP_STAGE", "staging")
    monkeypatch.setenv("ATHENA_WORKGROUP", "cms-staging-analytics")
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", "s3://cms-staging-athena-results-test/fleet-intelligence/")


# ---------------------------------------------------------------------------
# Helpers — vendored data path
# ---------------------------------------------------------------------------

_DATA_DIR = Path(__file__).parent / "data" / "recall_sources"


def _read_sql(name: str) -> str:
    """Read a vendored SQL file from the data directory."""
    return (_DATA_DIR / name).read_text()


def _read_schema_yaml() -> str:
    return (_DATA_DIR / "schema.yaml").read_text()


def _read_dms_keys() -> dict:
    return json.loads((_DATA_DIR / "dms_item_keys.json").read_text())


def _cols_from_sql_const(sql: str) -> frozenset[str]:
    """Column names from our SQL constant — the OUTERMOST SELECT clause (before FROM)."""
    parts = re.split(r"\bSELECT\b", sql, flags=re.IGNORECASE)
    if len(parts) < 2:
        return frozenset()
    outer = re.split(r"\bFROM\b", parts[-1], maxsplit=1, flags=re.IGNORECASE)[0]
    cols: list[str] = []
    for part in outer.split(","):
        word = part.strip().split()[-1].strip(") \n").rstrip(")")
        if re.match(r"^\w+$", word):
            cols.append(word)
    return frozenset(cols)


def _cols_from_view_sql(sql: str) -> frozenset[str]:
    """Column names from the outermost CREATE OR REPLACE VIEW SELECT block."""
    blocks = re.findall(r"(?i)SELECT\s+(.*?)(?=\s+FROM\s+\w|\Z)", sql, re.DOTALL)
    if not blocks:
        return frozenset()
    outer = blocks[-1]
    aliases = re.findall(r"\bAS\s+(\w+)", outer, re.IGNORECASE)
    bare = [
        p.strip().split(".")[-1].rstrip(",").strip()
        for p in outer.split(",")
        if re.match(r"^\s*\w+[\.\w]*\s*,?$", p)
    ]
    cols = set(aliases) | {c for c in bare if re.match(r"^\w+$", c)}
    return frozenset(cols)



# ---------------------------------------------------------------------------
# Column pin tests
# ---------------------------------------------------------------------------

class TestColumnPins:
    """Our SQL SELECT columns must match the source's own column list (G6-12).

    All comparisons read vendored files from tests/data/recall_sources/;
    hermetic: no shell commands, no worktree paths.
    """

    def test_fleet_summary_cols_match_view(self):
        """_SQL_FLEET_SUMMARY selects exactly the columns recall_fleet_summary exposes."""
        our = _cols_from_sql_const(rs._SQL_FLEET_SUMMARY)
        src = _cols_from_view_sql(_read_sql("recall_fleet_summary.sql"))
        assert our, "No columns parsed from _SQL_FLEET_SUMMARY"
        assert our.issubset(src), (
            f"Columns in _SQL_FLEET_SUMMARY not in source view: {our - src}. "
            "Mutation guard: a selected column the view lacks would fail this test."
        )

    def test_vehicle_status_cols_match_view(self):
        """_SQL_VEHICLE_STATUS selects columns recall_vehicle_status exposes."""
        our = _cols_from_sql_const(rs._SQL_VEHICLE_STATUS)
        src = _cols_from_view_sql(_read_sql("recall_vehicle_status.sql"))
        assert our.issubset(src), (
            f"Columns in _SQL_VEHICLE_STATUS not in source view: {our - src}."
        )

    def test_campaigns_received_cols_match_schema(self):
        """_SQL_CAMPAIGNS_RECEIVED selects only columns in recall_campaigns schema."""
        our = _cols_from_sql_const(rs._SQL_CAMPAIGNS_RECEIVED)
        src = frozenset(re.findall(r"^\s+- name:\s+(\w+)", _read_schema_yaml(), re.MULTILINE))
        assert our, "No columns parsed from _SQL_CAMPAIGNS_RECEIVED"
        extra = our - src
        assert not extra, (
            f"Columns in _SQL_CAMPAIGNS_RECEIVED absent from schema: {extra}. "
            "Mutation: drop a column from the vendored schema.yaml → this test fails."
        )

    def test_warranty_coverage_cols_match_view(self):
        """_SQL_WARRANTY_COVERAGE selects columns warranty_coverage exposes."""
        our = _cols_from_sql_const(rs._SQL_WARRANTY_COVERAGE)
        src = _cols_from_view_sql(_read_sql("warranty_coverage.sql"))
        assert our.issubset(src), (
            f"Columns in _SQL_WARRANTY_COVERAGE not in source view: {our - src}."
        )

    def test_claims_cols_subset_of_dms_item_keys(self):
        """_SQL_WARRANTY_CLAIMS selects only columns written by the DMS claims handler."""
        our = _cols_from_sql_const(rs._SQL_WARRANTY_CLAIMS)
        allowed = frozenset(_read_dms_keys()["warranty_claims"]) | {"_seq_no"}
        extra = our - allowed
        assert not extra, (
            f"Columns in _SQL_WARRANTY_CLAIMS not in dms_item_keys.json + _seq_no: {extra}. "
            "Mutation: add a bogus column to _SQL_WARRANTY_CLAIMS → this test fails."
        )

    def test_candidates_cols_subset_of_dms_item_keys(self):
        """_SQL_WARRANTY_CANDIDATES selects only columns written by the DMS candidates handler."""
        our = _cols_from_sql_const(rs._SQL_WARRANTY_CANDIDATES)
        allowed = frozenset(_read_dms_keys()["warranty_candidates"]) | {"_seq_no"}
        extra = our - allowed
        assert not extra, (
            f"Columns in _SQL_WARRANTY_CANDIDATES not in dms_item_keys.json + _seq_no: {extra}. "
            "Mutation: add a bogus column to _SQL_WARRANTY_CANDIDATES → this test fails."
        )

    def test_sql_claims_targets_warranty_claims(self):
        """_SQL_WARRANTY_CLAIMS must reference dms_{stage}.warranty_claims."""
        assert "warranty_claims" in rs._SQL_WARRANTY_CLAIMS, (
            "_SQL_WARRANTY_CLAIMS does not reference warranty_claims table."
        )
        our = _cols_from_sql_const(rs._SQL_WARRANTY_CLAIMS)
        required = {"claim_id", "ro_id", "status", "verdict_status", "verdict_reason"}
        missing = required - our
        assert not missing, f"Required columns missing from _SQL_WARRANTY_CLAIMS: {missing}"

    def test_sql_candidates_targets_warranty_candidates(self):
        """_SQL_WARRANTY_CANDIDATES must reference dms_{stage}.warranty_candidates."""
        assert "warranty_candidates" in rs._SQL_WARRANTY_CANDIDATES, (
            "_SQL_WARRANTY_CANDIDATES does not reference warranty_candidates table."
        )
        our = _cols_from_sql_const(rs._SQL_WARRANTY_CANDIDATES)
        required = {"ro_id", "verdict_status", "verdict_reason"}
        missing = required - our
        assert not missing, (
            f"Required columns missing from _SQL_WARRANTY_CANDIDATES: {missing}"
        )



# ---------------------------------------------------------------------------
# NULL refusal tests
# ---------------------------------------------------------------------------

class TestNullRefusal:
    """A NULL in a never-null column must raise ValueError, not default to 0 or ''."""

    def test_fleet_summary_null_confirmed_raises(self):
        """confirmed is never-null; NULL must raise, not default to 0."""
        row = {"fleet_id": "flt-1", "campaign_id": "MRD-2026-001",
               "confirmed": None, "population": "10", "remedied": "0"}
        with pytest.raises(ValueError, match="NULL"):
            rs._parse_fleet_summary(row)

    def test_vehicle_status_null_vin_raises(self):
        """vin is never-null in recall_vehicle_status."""
        row = {
            "campaign_id": "MRD-2026-001", "vin": None, "fleet_id": "flt-1",
            "match_basis": "POPULATION", "remedied": "false",
            "rule_version": "1.0.0", "managed_as_of": "2026-10-01",
        }
        with pytest.raises(ValueError, match="NULL"):
            rs._parse_vehicle_status(row)

    def test_campaign_null_summary_raises(self):
        """summary is never-null; NULL in it must raise, not silently skip."""
        row = {
            "campaign_id": "MRD-2026-001", "manufacturer": "Meridian",
            "recall_class": "safety", "component": "Battery",
            "summary": None,           # never-null column
            "consequence": "Fire.", "remedy": "Replace.",
            "do_not_drive": "true", "park_outside": "false",
            "received_date": "2026-01-01", "catalog_version": "1.0.0",
        }
        with pytest.raises(ValueError, match="NULL"):
            rs._parse_campaign(row)

    def test_managed_null_fleet_id_raises(self):
        """fleet_id is never-null in managed_vehicles."""
        row = {"vin": "VIN001", "fleet_id": None, "snapshot_date": "2026-10-01"}
        with pytest.raises(ValueError, match="NULL"):
            rs._parse_managed(row)

    def test_claim_null_status_raises(self):
        """status is never-null in warranty_claims."""
        row = {
            "claim_id": "CLM-001", "ro_id": "RO-001", "vehicle_vin": "VIN001",
            "status": None,   # never-null
            "verdict_status": "approved", "verdict_reason": "OK",
        }
        with pytest.raises(ValueError, match="NULL"):
            rs._parse_claim(row)


# ---------------------------------------------------------------------------
# Bool strictness tests
# ---------------------------------------------------------------------------

class TestBoolStrictness:
    """Athena boolean columns accept only 'true' / 'false', not truthy values."""

    def test_false_string_is_false(self):
        """'false' parses to Python False, not truthy."""
        row = {
            "campaign_id": "MRD-2026-001", "vin": "VIN001", "fleet_id": "flt-1",
            "match_basis": "POPULATION", "remedied": "false",
            "rule_version": "1.0.0", "managed_as_of": "2026-10-01",
        }
        parsed = rs._parse_vehicle_status(row)
        assert parsed["remedied"] is False, (
            "'false' must parse to Python False, not be treated as truthy. "
            "Mutation guard: 'false_as_remedied' (treats non-None as True) → "
            "remedied=True, and blocking_recalls would skip this row."
        )

    def test_arbitrary_string_raises(self):
        """Only 'true' and 'false' are valid; any other value raises ValueError."""
        with pytest.raises(ValueError):
            rs._strict_bool("yes")

    def test_blocking_recalls_false_string_does_not_clear(self):
        """A vehicle_status row with remedied='false' (truthy string) must still block.

        'false' is non-empty — truthy in Python — so `if row.get('remedied')` would
        wrongly skip it. `if row.get('remedied') is True` correctly keeps it.

        Mutation guard: 'false_as_remedied' (truthy check) → row skipped → result=[]
        """
        cache = {
            "computed_at": "2026-10-05T10:00:00+00:00",
            "campaigns": [
                {"campaign_id": "MRD-2026-001", "recall_class": "safety",
                 "do_not_drive": True, "safety_text": "stop."},
            ],
            "vehicle_status": [
                # "false" string — truthy, but is not `True`
                {"vin": "VIN001", "campaign_id": "MRD-2026-001",
                 "match_basis": "CONFIRMED", "remedied": "false"},
            ],
            "fleet_summary": [],
            "cohort": [{"vin": "VIN001", "fleet_id": "flt-1"}],
        }
        import datetime
        _now = datetime.datetime(2026, 10, 5, 12, 0, tzinfo=datetime.timezone.utc)
        with patch("services.fleet_intelligence.recall_source._utcnow", return_value=_now):
            result = rs.blocking_recalls("VIN001", cache)
        # G6-21 (review cycle 3): a non-bool ``remedied`` makes the slice malformed,
        # so the gate answers None and return to service is refused
        # (recall_status_unavailable). Either way the string never clears the row.
        assert result is None, (
            "remedied='false' (truthy string) must not clear the row; since G6-21 "
            "the slice is malformed and blocking_recalls answers None (refuse)."
        )



# ---------------------------------------------------------------------------
# safety_text join test
# ---------------------------------------------------------------------------

class TestSafetyTextJoin:
    """safety_text = summary + '\\n\\n' + consequence + '\\n\\n' + remedy (G6-2 §1.5)."""

    def _row(self, summary: str, consequence: str, remedy: str) -> dict:
        return {
            "campaign_id": "MRD-2026-001", "manufacturer": "Meridian",
            "recall_class": "safety", "component": "Battery",
            "summary": summary, "consequence": consequence, "remedy": remedy,
            "do_not_drive": "false", "park_outside": "false",
            "received_date": "2026-01-01", "catalog_version": "1.0.0",
        }

    def test_safety_text_is_joined_verbatim(self):
        """safety_text must be exactly summary + '\\n\\n' + consequence + '\\n\\n' + remedy."""
        s, c, r = "Do not drive.", "Risk of fire.", "Replace BMS."
        parsed = rs._parse_campaign(self._row(s, c, r))
        expected = f"{s}\n\n{c}\n\n{r}"
        assert parsed["safety_text"] == expected, (
            f"Got: {parsed['safety_text']!r}\nExpected: {expected!r}"
        )

    def test_safety_text_trailing_whitespace_preserved(self):
        """Trailing newlines / spaces in source columns must not be stripped."""
        s, c, r = "Summary.\n", "Consequence.", "Remedy.  "
        parsed = rs._parse_campaign(self._row(s, c, r))
        assert parsed["safety_text"] == f"{s}\n\n{c}\n\n{r}", (
            "strip() on source columns would alter the joined safety_text — "
            "text must be verbatim."
        )

    def test_summary_preserved_on_campaign(self):
        """summary, consequence, and remedy fields are stored verbatim too."""
        s, c, r = "Do not drive.", "Risk of fire.", "Replace BMS."
        parsed = rs._parse_campaign(self._row(s, c, r))
        assert parsed["summary"] == s
        assert parsed["consequence"] == c
        assert parsed["remedy"] == r


# ---------------------------------------------------------------------------
# Slice partitioning tests
# ---------------------------------------------------------------------------

class TestSlicesPartitionCohort:
    """slice_cache must partition all cohort VINs across exactly 16 vin-shard slices."""

    _COHORT = [
        {"vin": f"MRDNAZ{i:012d}", "fleet_id": ("flt-a" if i % 2 == 0 else "flt-b")}
        for i in range(1, 33)   # 32 VINs across two fleets
    ]

    _CACHE = {
        "computed_at": "2026-10-05T10:00:00+00:00",
        "managed_as_of": "2026-10-05",
        "campaigns": [],
        "fleet_summary": [],
        "vehicle_status": [
            {"vin": f"MRDNAZ{i:012d}", "campaign_id": "MRD-2026-001",
             "match_basis": "POPULATION", "remedied": False}
            for i in range(1, 10)
        ],
        "coverage": [],
        "claims": [],
        "candidates": [],
        "cohort": _COHORT,
    }

    def test_all_vins_appear_in_exactly_one_shard(self):
        """Every cohort VIN appears in exactly one vin-shard slice."""
        slices = rs.slice_cache(self._CACHE)
        shard_slices = [(n, sc, b) for n, sc, b in slices if n.startswith("vin-shard-")]
        assert len(shard_slices) == 16, f"Expected 16 vin-shard slices, got {len(shard_slices)}"
        seen: dict[str, int] = {}
        for name, _sc, body in shard_slices:
            for row in body.get("cohort", []):
                vin = row["vin"]
                seen[vin] = seen.get(vin, 0) + 1
        cohort_vins = {r["vin"] for r in self._COHORT}
        missing = cohort_vins - seen.keys()
        assert not missing, (
            f"VINs not in any shard: {missing}. "
            "Mutation guard: a fleet slice given another fleet's VINs → "
            "cross-fleet contamination."
        )
        duplicates = {v: c for v, c in seen.items() if c > 1}
        assert not duplicates, f"VINs in more than one shard: {duplicates}"

    def test_fleet_slice_contains_only_its_vins(self):
        """A fleet slice must not contain VINs from another fleet."""
        slices = rs.slice_cache(self._CACHE)
        from services.fleet_intelligence import lifecycle_cache as lc
        fleet_a_name = lc.scope_name("flt-a")
        fleet_b_name = lc.scope_name("flt-b")
        a_slice = next((b for n, _, b in slices if n == fleet_a_name), None)
        b_slice = next((b for n, _, b in slices if n == fleet_b_name), None)
        assert a_slice is not None, f"No slice for flt-a (name={fleet_a_name!r})"
        assert b_slice is not None, f"No slice for flt-b (name={fleet_b_name!r})"
        a_vins = {r["vin"] for r in a_slice.get("cohort", [])}
        b_vins = {r["vin"] for r in b_slice.get("cohort", [])}
        assert not (a_vins & b_vins), (
            f"VINs appear in both fleet slices: {a_vins & b_vins}. "
            "Mutation guard: 'fleet_slice_cross_contamination' → flt-b rows in flt-a slice."
        )
        # vehicle_status rows must also be scoped to the fleet's VINs
        a_vs_vins = {r["vin"] for r in a_slice.get("vehicle_status", [])}
        assert a_vs_vins.issubset(a_vins), (
            f"vehicle_status rows in flt-a slice include foreign VINs: {a_vs_vins - a_vins}"
        )

    def test_all_slice_has_full_cohort(self):
        """The 'all' slice must contain the complete cohort."""
        slices = rs.slice_cache(self._CACHE)
        all_slice = next((b for n, _, b in slices if n == "all"), None)
        assert all_slice is not None, "No 'all' slice in slice_cache output"
        all_vins = {r["vin"] for r in all_slice.get("cohort", [])}
        cohort_vins = {r["vin"] for r in self._COHORT}
        assert all_vins == cohort_vins



# ---------------------------------------------------------------------------
# Part-A fix tests (A1, A2, A3)
# ---------------------------------------------------------------------------

import datetime as _dt

_UTC = _dt.timezone.utc
_NOW = _dt.datetime(2026, 10, 5, 12, 0, 0, tzinfo=_UTC)


class TestPartAFixes:
    """Regression tests for the four part-A fixes."""

    # -- A1: naive and future TS rejection --

    def test_naive_computed_at_rejected(self):
        """A naive computed_at (no tzinfo) must be rejected, not silently made UTC."""
        cache = {"computed_at": "2026-10-05T10:00:00", "cohort": []}  # no +00:00
        with patch("services.fleet_intelligence.recall_source._utcnow", return_value=_NOW):
            assert rs.load_recall_cache(cache) is None, (
                "Naive computed_at must be rejected. "
                "Mutation guard: 'accept_naive' → cache is accepted."
            )

    def test_future_more_than_5min_rejected(self):
        """A computed_at more than 5 minutes in the future must be rejected."""
        future = _NOW + _dt.timedelta(seconds=301)
        cache = {"computed_at": future.isoformat(), "cohort": []}
        with patch("services.fleet_intelligence.recall_source._utcnow", return_value=_NOW):
            assert rs.load_recall_cache(cache) is None, (
                "computed_at > 5 min future must be rejected."
            )

    def test_future_within_5min_accepted(self):
        """computed_at up to 5 minutes in the future is accepted (clock skew tolerance)."""
        near_future = _NOW + _dt.timedelta(seconds=299)
        # G6-21: kind check requires recall lists; near-future test just probes timestamp.
        cache = {"computed_at": near_future.isoformat(), "cohort": [],
                 "campaigns": [], "vehicle_status": [], "fleet_summary": []}
        with patch("services.fleet_intelligence.recall_source._utcnow", return_value=_NOW):
            assert rs.load_recall_cache(cache) is not None

    # -- A2: blocking_recalls remedied and missing catalog --

    def test_missing_catalog_campaign_blocks(self):
        """A vehicle_status row whose campaign_id is absent from campaigns must block."""
        cache = {
            "computed_at": _NOW.isoformat(),
            "campaigns": [],                    # empty catalog
            "vehicle_status": [
                {"vin": "VIN001", "campaign_id": "MRD-UNKNOWN-001",
                 "match_basis": "CONFIRMED", "remedied": False},
            ],
            "fleet_summary": [],
            "cohort": [{"vin": "VIN001", "fleet_id": "flt-1"}],
        }
        with patch("services.fleet_intelligence.recall_source._utcnow", return_value=_NOW):
            result = rs.blocking_recalls("VIN001", cache)
        assert result == ["MRD-UNKNOWN-001"], (
            "A row whose campaign is missing from the catalog must block (fail-closed). "
            "Mutation guard: 'missing_catalog_no_block' (old default={}) → result=[]."
        )

    # -- A3: money rounded to cents --

    def test_warranty_summary_usd_rounded_to_cents(self):
        """recovered_ytd_usd and each month's usd are rounded to 2 decimal places."""
        cache = {
            "computed_at": _NOW.isoformat(),
            "claims": [
                {"vin": "VIN001", "status": "Paid",
                 "paid_amount_usd": 100.123,   # must round to 100.12
                 "paid_at": "2026-10-01"},
                {"vin": "VIN001", "status": "Paid",
                 "paid_amount_usd": 200.126,   # must round to 200.13
                 "paid_at": "2026-10-02"},
            ],
            "coverage": [],
            "candidates": [],
            "cohort": [{"vin": "VIN001", "fleet_id": "flt-1"}],
        }
        with patch("services.fleet_intelligence.recall_source._utcnow", return_value=_NOW):
            result = rs.get_warranty_summary(None, cache, today=_NOW.date())
        # Each month usd should be rounded
        oct_usd = next(
            m["usd"] for m in result["recovered_by_month"] if m["month"] == "2026-10"
        )
        assert oct_usd == round(100.123 + 200.126, 2), (
            f"Month usd {oct_usd!r} not rounded to cents. "
            "Mutation guard: 'no_rounding' → oct_usd carries floating-point noise."
        )
        total = result["recovered_ytd_usd"]
        assert total == round(100.123 + 200.126, 2), (
            f"recovered_ytd_usd {total!r} not rounded to 2 decimal places."
        )



# ---------------------------------------------------------------------------
# Group isolation tests (G6-11)
# ---------------------------------------------------------------------------

class TestGroupIsolation:
    """read_recall_group and read_warranty_group must be independent.

    A failure in the recall group must not invoke warranty queries, and vice versa.
    """

    def _make_client(self, fail_on: str) -> Any:
        """Return a mock athena client whose run_query raises on the first
        SQL containing *fail_on* and returns [] otherwise."""
        from unittest.mock import MagicMock

        def _run(sql, **_kw):
            if fail_on in sql:
                raise RuntimeError(f"Simulated Athena failure on: {fail_on!r}")
            return []

        mock = MagicMock()
        mock.side_effect = None
        return mock, _run

    def test_recall_group_failure_does_not_call_warranty_queries(self):
        """A failure in read_recall_group must raise before reaching warranty queries.

        Mutation guard: if read_recall_group calls e.g. _SQL_WARRANTY_CLAIMS before
        raising, the assertion below catches it.
        """
        called_sqls: list[str] = []

        def _run(sql, **_kw):
            called_sqls.append(sql)
            if "recall_fleet_summary" in sql:
                raise RuntimeError("fleet_summary unavailable")
            return []

        client = MagicMock()
        with patch(
            "services.fleet_intelligence.adp_source.run_query",
            side_effect=_run,
        ):
            with pytest.raises(RuntimeError, match="fleet_summary unavailable"):
                rs.read_recall_group(
                    client, stage="staging",
                    workgroup="wg", results_s3_path="s3://x",
                )

        warranty_sqls = [s for s in called_sqls if "warranty_claims" in s or "warranty_candidates" in s]
        assert not warranty_sqls, (
            f"read_recall_group called warranty queries before raising: {warranty_sqls}. "
            "Mutation guard: recall group must not fan out into warranty queries."
        )

    def test_warranty_group_failure_does_not_call_recall_queries(self):
        """A failure in read_warranty_group must raise before reaching recall queries.

        Mutation guard: if read_warranty_group calls e.g. recall_fleet_summary,
        the assertion below catches it.
        """
        called_sqls: list[str] = []

        def _run(sql, **_kw):
            called_sqls.append(sql)
            if "warranty_coverage" in sql:
                raise RuntimeError("warranty_coverage unavailable")
            return []

        client = MagicMock()
        with patch(
            "services.fleet_intelligence.adp_source.run_query",
            side_effect=_run,
        ):
            with pytest.raises(RuntimeError, match="warranty_coverage unavailable"):
                rs.read_warranty_group(
                    client, stage="staging",
                    workgroup="wg", results_s3_path="s3://x",
                )

        recall_sqls = [
            s for s in called_sqls
            if "recall_fleet_summary" in s or "recall_vehicle_status" in s
        ]
        assert not recall_sqls, (
            f"read_warranty_group called recall queries before raising: {recall_sqls}. "
            "Mutation guard: warranty group must not fan out into recall queries."
        )


# ---------------------------------------------------------------------------
# slice_cache on a warranty-only dict (G6-11)
# ---------------------------------------------------------------------------

class TestSliceCacheWarrantyOnly:
    """slice_cache must produce valid slices from a warranty-only dict.

    A warranty-only dict has cohort, coverage, claims, candidates but NOT
    fleet_summary, vehicle_status, or campaigns.  slice_cache must not
    raise a KeyError and each shard must not carry recall keys.
    """

    _COHORT = [
        {"vin": f"MRDNAZ{i:012d}", "fleet_id": "flt-w"}
        for i in range(1, 5)
    ]

    _WARRANTY_CACHE = {
        "computed_at": "2026-10-05T10:00:00+00:00",
        "managed_as_of": "2026-10-05",
        "cohort": _COHORT,
        "coverage": [
            {"vin": "MRDNAZ000000000001", "fleet_id": "flt-w", "coverage_group": "powertrain"}
        ],
        "claims": [],
        "candidates": [],
    }

    def test_slice_cache_on_warranty_only_dict_does_not_raise(self):
        """slice_cache must not raise KeyError on a dict without recall keys."""
        slices = rs.slice_cache(self._WARRANTY_CACHE)
        assert len(slices) >= 18  # "all" + 1 fleet + 16 shards

    def test_warranty_only_slice_lacks_recall_keys(self):
        """Shard slices from a warranty-only dict must not contain recall keys."""
        slices = rs.slice_cache(self._WARRANTY_CACHE)
        for name, _sc, body in slices:
            assert "fleet_summary" not in body, (
                f"Slice {name!r} carries 'fleet_summary' from a warranty-only dict."
            )
            assert "vehicle_status" not in body, (
                f"Slice {name!r} carries 'vehicle_status' from a warranty-only dict."
            )
            assert "campaigns" not in body, (
                f"Slice {name!r} carries 'campaigns' from a warranty-only dict."
            )

    def test_warranty_only_all_vins_appear_in_shards(self):
        """Every cohort VIN appears in exactly one shard even for a warranty-only dict."""
        slices = rs.slice_cache(self._WARRANTY_CACHE)
        shard_slices = [(n, b) for n, _, b in slices if n.startswith("vin-shard-")]
        seen: dict[str, int] = {}
        for _name, body in shard_slices:
            for row in body.get("cohort", []):
                vin = row["vin"]
                seen[vin] = seen.get(vin, 0) + 1
        cohort_vins = {r["vin"] for r in self._COHORT}
        missing = cohort_vins - seen.keys()
        assert not missing, f"VINs not in any shard: {missing}"
        duplicates = {v: c for v, c in seen.items() if c > 1}
        assert not duplicates, f"VINs in more than one shard: {duplicates}"
