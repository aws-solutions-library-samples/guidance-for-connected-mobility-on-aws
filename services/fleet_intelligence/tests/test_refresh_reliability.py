"""The scheduled refresh's Athena reads: concurrent chunks, and a poll budget only the deadline ends.

Issue 2026-10-06-fi-lifecycle-cache-fleet-scale. At 4,250 vehicles a refresh is
14 Athena queries. With each query capped at 60 polls (240 s) and a read's
chunks run one after another, 4 of 12 live refreshes between 12:00 and 14:00Z on
2026-10-06 failed with AthenaTimeoutError (after 248, 251, 495 and 605 s) while
the 840 s refresh deadline still had room. The refresh now runs a read's chunks
concurrently and gives each query a poll budget that only the deadline ends. The
request paths are unchanged (they don't read Athena at all).
"""
from __future__ import annotations

import threading
from typing import Any
from unittest.mock import patch

import pytest

from services.fleet_intelligence import adp_source, index
from services.fleet_intelligence.tests.test_adp_source_chunking import (  # noqa: F401 — _env is autouse
    _env, _FakeAthena, _FakeDdb, _vins,
)

_FLEETS = [(v, "demo-rental-carshare" if i < 3000 else "demo-lastmile-delivery")
           for i, v in enumerate(_vins(4250))]


class _QueuedAthena(_FakeAthena):
    """Each query reports QUEUED for ``queued_polls`` polls, then SUCCEEDED.

    Records how many queries were in flight at once, so a test can tell
    concurrent chunks from sequential ones.
    """

    def __init__(self, queued_polls: int = 0, fail_query: int | None = None) -> None:
        super().__init__(fail_query=fail_query)
        self.queued_polls = queued_polls
        self.polls: dict[str, int] = {}
        self.in_flight: set[str] = set()
        self.peak = 0
        self.lock = threading.Lock()

    def start_query_execution(self, **kw: Any) -> dict:
        with self.lock:
            out = super().start_query_execution(**kw)
            self.in_flight.add(out["QueryExecutionId"])
            self.peak = max(self.peak, len(self.in_flight))
        return out

    def get_query_execution(self, QueryExecutionId: str) -> dict:
        with self.lock:
            n = self.polls.get(QueryExecutionId, 0) + 1
            self.polls[QueryExecutionId] = n
        if n <= self.queued_polls:
            return {"QueryExecution": {"Status": {"State": "QUEUED"}}}
        with self.lock:
            self.in_flight.discard(QueryExecutionId)
        return super().get_query_execution(QueryExecutionId)


class _Sleep:
    """time.sleep stand-in: yields to other threads without waiting."""

    def __call__(self, _seconds: float) -> None:
        threading.Event().wait(0.001)


@pytest.fixture
def no_sleep(monkeypatch):
    monkeypatch.setattr(adp_source.time, "sleep", _Sleep())


def _cost(athena, **kw):
    return adp_source.fetch_cost_rows(None, 12, athena_client=athena, ddb_client=_FakeDdb(_FLEETS),
                                      poll_interval=0, **kw)


def _tire(athena, **kw):
    return adp_source.fetch_tire_health(None, athena_client=athena, ddb_client=_FakeDdb(_FLEETS),
                                        poll_interval=0, **kw)


def test_chunks_run_concurrently_when_asked(no_sleep):
    sequential, concurrent = _QueuedAthena(queued_polls=3), _QueuedAthena(queued_polls=3)
    _cost(sequential)
    _cost(concurrent, chunk_workers=5)
    assert sequential.peak == 1
    assert concurrent.peak == 5, "the five cost chunks must be in flight together"
    t_seq, t_con = _QueuedAthena(queued_polls=3), _QueuedAthena(queued_polls=3)
    _tire(t_seq)
    _tire(t_con, chunk_workers=5)
    assert t_seq.peak == 1 and t_con.peak == 2


def test_concurrent_chunks_return_the_same_rows_in_the_same_order(no_sleep):
    assert _cost(_QueuedAthena(queued_polls=2), chunk_workers=5) == _cost(_QueuedAthena())
    assert _tire(_QueuedAthena(queued_polls=2), chunk_workers=5) == _tire(_QueuedAthena())


def test_concurrent_reads_bind_every_vin_once_within_the_limit(no_sleep):
    athena = _QueuedAthena()
    _cost(athena, chunk_workers=5)
    cost_vins = [v for q in athena.of("cost") for v in q["vins"]]
    assert sorted(cost_vins) == sorted(v for v, _ in _FLEETS)
    assert all(len(q["params"]) <= adp_source._MAX_BIND_COUNT for q in athena.queries)
    assert len(athena.of("cost")) == 5 and len(athena.of("makes")) == 2


@pytest.mark.parametrize("read, failing", [(_cost, 2), (_tire, 1)])
def test_a_failed_concurrent_chunk_fails_the_read(no_sleep, read, failing):
    with pytest.raises(adp_source.AthenaCursorError):
        read(_QueuedAthena(queued_polls=1, fail_query=failing), chunk_workers=5)


def test_a_failed_chunk_is_raised_after_every_chunk_ends(no_sleep):
    """No query is left running behind a failed read."""
    athena = _QueuedAthena(queued_polls=2, fail_query=0)
    with pytest.raises(adp_source.AthenaCursorError):
        _cost(athena, chunk_workers=5)
    assert athena.in_flight == set()


@pytest.mark.parametrize("read", [_cost, _tire])
def test_the_default_budget_times_out_and_a_larger_one_waits(no_sleep, read):
    """A query queued past 60 polls fails by default; the refresh's budget waits it out."""
    with pytest.raises(adp_source.AthenaTimeoutError):
        read(_QueuedAthena(queued_polls=adp_source._DEFAULT_MAX_POLLS))
    rows = read(_QueuedAthena(queued_polls=adp_source._DEFAULT_MAX_POLLS + 20),
                max_polls=index._REFRESH_MAX_POLLS, chunk_workers=5)
    assert rows


def test_the_makes_lookup_gets_the_same_budget(no_sleep):
    athena = _QueuedAthena(queued_polls=adp_source._DEFAULT_MAX_POLLS + 5)
    rows = _cost(athena, max_polls=index._REFRESH_MAX_POLLS)
    assert {r["make"] for r in rows} == {"Meridian"}


def test_the_deadline_still_ends_a_query_with_the_larger_budget(monkeypatch):
    clock = [0.0]
    monkeypatch.setattr(adp_source.time, "sleep", lambda s: clock.__setitem__(0, clock[0] + s))
    with pytest.raises(adp_source.AthenaTimeoutError):
        adp_source.fetch_cost_rows(
            None, 12, athena_client=_QueuedAthena(queued_polls=10_000), ddb_client=_FakeDdb(_FLEETS[:10]),
            poll_interval=4.0, max_polls=index._REFRESH_MAX_POLLS, deadline=100.0, clock=lambda: clock[0],
        )
    assert clock[0] <= 100.0


def test_the_poll_budget_outlasts_the_deadline_the_handler_computes():
    """Review cycle 3a W1: the two must stay coupled, not restate the same literals.

    Both derive from `_REFRESH_BUDGET_SECONDS`, so raising the Lambda timeout
    cannot leave the per-query cap as the binding constraint again. Read from the
    module, never restated here.
    """
    budget = index._refresh_deadline(0.0)
    assert index._REFRESH_MAX_POLLS * index._REFRESH_POLL_INTERVAL >= budget
    assert index._REFRESH_CHUNK_WORKERS >= 5, "a 4,250-vehicle cost read is five chunks"
    assert index._REFRESH_QUERY_SLOTS >= 5, "no read may wait on another read's chunk"


def test_both_refreshes_use_the_same_deadline_derivation(monkeypatch):
    """The lifecycle and rollup branches both pass `_refresh_deadline(start)`."""
    seen: list[float] = []
    monkeypatch.setenv("FI_WINDOW_MONTHS", "12")
    monkeypatch.setenv("FI_LIFECYCLE_WINDOW_MONTHS", "36")
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", "s3://example-results/fi/")
    monkeypatch.setattr(index, "_monotonic", lambda: 100.0)
    monkeypatch.setattr(index, "_read_portal_rows",
                        lambda **kw: (seen.append(kw["deadline"]) or ({"lifecycle": [], "tire": []}, None)))
    monkeypatch.setattr(index.adp_rollup, "refresh_adp_rollup",
                        lambda **kw: seen.append(kw["deadline"]) or {"computedAt": "x"})

    from services.fleet_intelligence.tests._views import FakeS3, put_snapshot, _snapshot_from_rows
    from services.fleet_intelligence import cost_views as _cost_views
    import datetime

    _now = datetime.datetime(2026, 9, 29, 14, 0, tzinfo=datetime.timezone.utc)
    s3 = FakeS3()
    snap = _snapshot_from_rows([], _now, 12)
    put_snapshot(s3, snap, 12)

    with patch.object(index, "_lifecycle_views", lambda *a, **k: []), \
            patch.object(index, "_series_views", lambda *a, **k: []), \
            patch.object(index.lifecycle_cache, "_client", lambda _c: s3), \
            patch.object(index.lifecycle_cache, "utcnow", lambda: _now), \
            patch.object(_cost_views, "_utcnow", lambda: _now), \
            patch.object(index.lifecycle_cache, "publish", lambda *a, **k: "g"):
        index.handler({"fleetIntelligenceTask": "refresh-lifecycle-cache"}, None)
        index.handler({"fleetIntelligenceTask": "refresh-adp-rollup"}, None)
    assert seen == [index._refresh_deadline(100.0)] * 2


def test_the_refresh_bounds_how_many_queries_it_has_in_athena(no_sleep):
    """`query_slots` caps the whole refresh, not one read."""
    import threading as _t

    athena = _QueuedAthena(queued_polls=4)
    slots = _t.BoundedSemaphore(index._REFRESH_QUERY_SLOTS)
    pool = [
        _t.Thread(target=_cost, args=(athena,),
                  kwargs={"chunk_workers": 5, "query_slots": slots}),
        _t.Thread(target=_tire, args=(athena,),
                  kwargs={"chunk_workers": 5, "query_slots": slots}),
    ]
    for t in pool:
        t.start()
    for t in pool:
        t.join()
    assert athena.peak <= index._REFRESH_QUERY_SLOTS
    assert athena.peak > 1, "the cap must not serialise the reads"


def test_every_failing_chunk_is_logged_with_its_type_only(no_sleep, caplog):
    athena = _QueuedAthena(queued_polls=1, fail_query=1)
    with caplog.at_level("ERROR"), pytest.raises(adp_source.AthenaCursorError):
        _cost(athena, chunk_workers=5)
    failures = [r.getMessage() for r in caplog.records if "chunk" in r.getMessage()]
    assert failures and all("AthenaCursorError" in m for m in failures)
    assert not any("boom" in m for m in failures), "an Athena message can echo literals"


def test_the_refresh_passes_the_budget_and_workers_to_every_read(monkeypatch):
    """G6-D2: _read_portal_rows now reads lifecycle+tire only (2 reads).
    The snapshot refresh calls fetch_vehicle_cost_monthly/outliers separately."""
    monkeypatch.setenv("FI_WINDOW_MONTHS", "12")
    monkeypatch.setenv("FI_LIFECYCLE_WINDOW_MONTHS", "36")
    monkeypatch.setenv("ATHENA_OUTPUT_LOC", "s3://example-results/fi/")
    calls: list[tuple[str, dict]] = []

    def _cost_rows(*_a, **kw):
        calls.append(("cost", kw))
        return []

    def _tire_rows(*_a, **kw):
        calls.append(("tire", kw))
        return []

    from services.fleet_intelligence.tests._views import FakeS3, put_snapshot, _snapshot_from_rows
    from services.fleet_intelligence import cost_views as _cost_views
    import datetime

    _now = datetime.datetime(2026, 9, 29, 14, 0, tzinfo=datetime.timezone.utc)
    s3 = FakeS3()
    snap = _snapshot_from_rows([], _now, 12)
    put_snapshot(s3, snap, 12)

    with (
        patch.object(adp_source, "fetch_cost_rows", _cost_rows),
        patch.object(adp_source, "fetch_tire_health", _tire_rows),
        patch("boto3.session.Session", lambda: type("S", (), {"client": lambda *a, **k: object()})()),
        patch.object(index.lifecycle_cache, "_client", lambda _c: s3),
        patch.object(index.lifecycle_cache, "utcnow", lambda: _now),
        patch.object(_cost_views, "_utcnow", lambda: _now),
        patch.object(index.lifecycle_cache, "publish", lambda *a, **k: "g"),
    ):
        index._rebuild_views(deadline=840.0, clock=lambda: 0.0)
    # G6-D2: lifecycle reads lifecycle(w36) + tire only.
    assert sorted(kind for kind, _ in calls) == ["cost", "tire"]
    slots = {id(kw["query_slots"]) for _kind, kw in calls}
    assert len(slots) == 1, "the slot cap must be shared across the refresh's reads"
    for _kind, kw in calls:
        assert kw["max_polls"] == index._REFRESH_MAX_POLLS
        assert kw["chunk_workers"] == index._REFRESH_CHUNK_WORKERS
        assert kw["deadline"] == 840.0
