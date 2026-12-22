# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Tests for live_tier/bookings_athena.py — task 6.2 (Athena booking source).

Mutation log (recorded in /tmp/2026-10-04-cms-adp-convergence-stage2-g6-a4mut/):
  M1  stop after first GetQueryResults page  → test_paging_follows_next_token_over_three_pages
  M2  treat a pending row as settled          → test_any_pending_row_makes_day_unsettled
  M3  skip validation, issue query anyway     → test_invalid_location_id_refused_before_any_query
"""
from __future__ import annotations

import os
import sys

import pytest

# ── path setup ────────────────────────────────────────────────────────────────
_HERE = os.path.dirname(os.path.abspath(__file__))
_LIVE_TIER = os.path.dirname(_HERE)         # …/live_tier
_SIM = os.path.dirname(_LIVE_TIER)          # …/simulation
_SERVICES = os.path.dirname(_SIM)           # …/services

if _SERVICES not in sys.path:
    sys.path.insert(0, _SERVICES)

from simulation.live_tier.bookings_athena import AthenaBookingSource  # noqa: E402


# ── Recording fake Athena client ──────────────────────────────────────────────

class FakeAthenaClient:
    """Recording fake: captures start_query_execution kwargs, returns pre-programmed pages."""

    def __init__(
        self,
        all_pages: list[list[list[dict]]] | None = None,
        states: list[str] | None = None,
    ) -> None:
        """
        all_pages: per-execution list of pages; each page is a list of row dicts.
        states:    per-execution terminal state ('SUCCEEDED' or 'FAILED').
        """
        self.start_calls: list[dict] = []
        self.results_calls: list[tuple] = []
        self._all_pages = all_pages or []
        self._states = states or []
        self._runtime: dict[str, dict] = {}

    def start_query_execution(self, **kwargs) -> dict:
        idx = len(self.start_calls)
        self.start_calls.append(kwargs)
        exec_id = f"fake-exec-{idx:04d}"
        state = self._states[idx] if idx < len(self._states) else "SUCCEEDED"
        pages = self._all_pages[idx] if idx < len(self._all_pages) else [[]]
        self._runtime[exec_id] = {"state": state, "pages": pages, "page_idx": 0}
        return {"QueryExecutionId": exec_id}

    def get_query_execution(self, QueryExecutionId: str) -> dict:
        state = self._runtime.get(QueryExecutionId, {}).get("state", "SUCCEEDED")
        return {"QueryExecution": {"Status": {"State": state}}}

    def get_query_results(self, QueryExecutionId: str, **kwargs) -> dict:
        self.results_calls.append((QueryExecutionId, kwargs))
        rt = self._runtime.get(QueryExecutionId)
        if not rt:
            return {"ResultSet": {"Rows": [], "ResultSetMetadata": {"ColumnInfo": []}}}

        idx = rt["page_idx"]
        pages = rt["pages"]
        if idx >= len(pages):
            return {"ResultSet": {"Rows": [], "ResultSetMetadata": {"ColumnInfo": []}}}

        page_rows = pages[idx]
        rt["page_idx"] = idx + 1

        # Infer columns from first non-empty page across all pages.
        columns: list[str] = []
        for p in pages:
            if p:
                columns = list(p[0].keys())
                break

        col_info = [{"Label": c} for c in columns]
        athena_rows: list[dict] = []

        # Athena includes a header row on the first page.
        if idx == 0 and columns:
            athena_rows.append({"Data": [{"VarCharValue": c} for c in columns]})

        for row in page_rows:
            athena_rows.append(
                {"Data": [{"VarCharValue": str(row.get(c, ""))} for c in columns]}
            )

        result: dict = {
            "ResultSet": {
                "Rows": athena_rows,
                "ResultSetMetadata": {"ColumnInfo": col_info},
            }
        }
        if rt["page_idx"] < len(pages):
            result["NextToken"] = f"tok-{rt['page_idx']}"
        return result


# ── Shared helpers ────────────────────────────────────────────────────────────

def _row(vin, start_at, outcome="fulfilled", loc="loc-001"):
    return {
        "vin": vin,
        "start_at": start_at,
        "end_at": start_at.replace("T10:", "T12:"),
        "outcome": outcome,
        "location_id": loc,
    }


def _source(fake, workgroup="test-wg"):
    return AthenaBookingSource(
        fake,
        database="adp_staging_fleet_rebalance",
        workgroup=workgroup,
        poll=lambda _: None,  # no real sleep in tests
    )


# ── Tests ─────────────────────────────────────────────────────────────────────

def test_every_query_uses_execution_parameters_and_pinned_workgroup():
    """Mutation caught: remove ExecutionParameters → start_calls[0] has no key.
    Mutation caught: remove WorkGroup → assertion fails."""
    fake = FakeAthenaClient()
    source = _source(fake, workgroup="my-wg")
    source.prefetch("demo-rental-carshare", "2026-10-06")

    assert len(fake.start_calls) == 1, "exactly one StartQueryExecution"
    call = fake.start_calls[0]
    # ExecutionParameters must be present and include the quoted values.
    assert "ExecutionParameters" in call
    params = call["ExecutionParameters"]
    # Fleet, lookback start, plan date (start upper bound), plan date (end lower bound).
    assert params == ["'demo-rental-carshare'", "'2026-09-06'", "'2026-10-06'", "'2026-10-06'"]
    assert "fleet_id = ?" in call["QueryString"]
    assert "date(end_at) >= date(?)" in call["QueryString"]
    # WorkGroup must be pinned; no ResultConfiguration.
    assert call.get("WorkGroup") == "my-wg", call   # an absent pin fails here, not on KeyError
    assert "ResultConfiguration" not in call


def test_paging_follows_next_token_over_three_pages():
    """Mutation caught: break after first GetQueryResults page → only 2 rows collected."""
    rows = [
        _row("VIN-A", "2026-10-06T08:00:00"),
        _row("VIN-A", "2026-10-06T14:00:00"),
        _row("VIN-B", "2026-10-06T09:00:00"),
        _row("VIN-B", "2026-10-06T15:00:00"),
        _row("VIN-C", "2026-10-06T10:00:00"),
        _row("VIN-C", "2026-10-06T16:00:00"),
    ]
    # Split into 3 pages of 2 rows each.
    pages = [rows[0:2], rows[2:4], rows[4:6]]
    fake = FakeAthenaClient(all_pages=[pages])
    source = _source(fake)
    source.prefetch("demo-rental-carshare", "2026-10-06")

    # GetQueryResults was called exactly once per page.
    assert len(fake.results_calls) == 3, "expected one call per page"

    # All rows are accessible via bookings_for.
    for vin in ("VIN-A", "VIN-B", "VIN-C"):
        result = source.bookings_for(vin, "2026-10-06")
        assert result is not None, f"{vin} should be settled"
        assert len(result) == 2, f"{vin} should have 2 bookings"
    assert source.bookings_for("VIN-Z", "2026-10-06") == []


def test_invalid_fleet_id_refused_before_any_query():
    """Mutation caught: remove validation → start_calls would be non-empty."""
    fake = FakeAthenaClient()
    source = _source(fake)

    with pytest.raises(ValueError, match="unexpected shape"):
        source.prefetch("x' OR 1=1", "2026-10-06")

    assert fake.start_calls == [], "no query must have been issued"


def test_invalid_plan_date_refused_before_any_query():
    """Security review c1 (SEC-P1d): an injection-shaped plan date never reaches Athena."""
    fake = FakeAthenaClient()
    source = _source(fake)

    with pytest.raises(ValueError, match="unexpected shape"):
        source.prefetch("demo-rental-carshare", "2026-10-06' OR '1'='1")

    assert fake.start_calls == [], "no query must have been issued"


def test_any_pending_row_makes_day_unsettled():
    """Mutation caught: treat 'pending' as settled → returns list instead of None."""
    rows = [
        _row("VIN-A", "2026-10-06T10:00:00", outcome="fulfilled"),
        _row("VIN-B", "2026-10-06T11:00:00", outcome="pending"),
    ]
    fake = FakeAthenaClient(all_pages=[[rows]])
    source = _source(fake)
    source.prefetch("demo-rental-carshare", "2026-10-06")

    # Even VIN-A whose own row is fulfilled gets None because VIN-B is pending.
    assert source.bookings_for("VIN-A", "2026-10-06") is None
    assert source.bookings_for("VIN-B", "2026-10-06") is None


def test_no_rows_for_plan_date_returns_none():
    """No rows at all → no request → unsettled → None."""
    fake = FakeAthenaClient()  # returns empty pages by default
    source = _source(fake)
    source.prefetch("demo-rental-carshare", "2026-10-06")

    assert source.bookings_for("VIN-A", "2026-10-06") is None


def test_query_failure_returns_none():
    """A FAILED Athena query means bookings_for returns None for all vins."""
    fake = FakeAthenaClient(states=["FAILED"])
    source = _source(fake)
    source.prefetch("demo-rental-carshare", "2026-10-06")

    assert source.bookings_for("VIN-A", "2026-10-06") is None


def test_settled_day_returns_only_matching_vin():
    """Rows for a different VIN do not appear in the requesting VIN's list."""
    rows = [
        _row("VIN-A", "2026-10-06T09:00:00"),
        _row("VIN-B", "2026-10-06T11:00:00"),
    ]
    fake = FakeAthenaClient(all_pages=[[rows]])
    source = _source(fake)
    source.prefetch("demo-rental-carshare", "2026-10-06")

    a = source.bookings_for("VIN-A", "2026-10-06")
    assert a is not None
    assert len(a) == 1
    assert a[0]["start_at"] == "2026-10-06T09:00:00"

    b = source.bookings_for("VIN-B", "2026-10-06")
    assert b is not None and len(b) == 1


def test_overnight_booking_that_started_yesterday_counts_for_today():
    """A booking from 20:00 the day before to 10:00 today is returned for today."""
    fake = FakeAthenaClient(all_pages=[[[
        {"vin": "MRDV1", "start_at": "2026-10-05 20:00:00.000", "end_at": "2026-10-06 10:00:00.000",
         "outcome": "fulfilled", "location_id": "loc-001"},
        {"vin": "MRDV2", "start_at": "2026-10-06 12:00:00.000", "end_at": "2026-10-06 14:00:00.000",
         "outcome": "fulfilled", "location_id": "loc-001"},
    ]]])
    source = _source(fake)
    source.prefetch("demo-rental-carshare", "2026-10-06")
    got = source.bookings_for("MRDV1", "2026-10-06")
    assert got is not None and [b["start_at"][:10] for b in got] == ["2026-10-05"]
