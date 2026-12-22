"""Tests for parallel fleet reads in fi_action_queue.read_queue (T3.1, F1.1).

Properties under test:

1. route() calls dynamodb.Table() in the request thread (not a worker) — M1.
2. Each fleet's reads use distinct Table objects (never shared) — M3.
3. Findings and actions appear in fleet-list order with pool_size 1 and 8 — M2.
4. The pool for 12 fleets has exactly 8 workers (a literal, not the module constant) — M6, N1, N4.
5. First ReadFailed with pool_size 1 cancels the reads not yet started: at most 4 of 11
   later fleets are read (N2, and the reviewers' N5/N6).
6. read_queue with no factory uses pool_size 1 (safe-by-construction fallback).  [Accept (5)]
7. _resource_table_factory returns fresh objects on each call.

Mutant coverage (re-run in review cycles 2 and 3; see the spec's review-backend-cycle3.md):
  M1: factory called inside the worker    → test_table_calls_on_request_thread
  M3: route() passes None (shared Tables) → test_per_fleet_reads_use_distinct_tables
  M2: merge reversed(futures)             → test_items_in_fleet_list_order_pool_1_and_8
  M6: pool cap removed                    → test_pool_capped_at_parallel_pool_size

Run from modules/cms_ui/source/handlers/main_api/:

    python3 -m pytest test_fi_action_queue_parallel.py -q
"""
from __future__ import annotations

import concurrent.futures as _cf
import json
import os
import sys
import threading
import unittest
import unittest.mock
from datetime import datetime, timezone
from decimal import Decimal

SCRIPT_DIR = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, SCRIPT_DIR)

# Minimal env so fi_action_queue imports cleanly.
os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("REDIS_ENDPOINT", "")
for _k in ("SAFETY_EVENTS_TABLE_NAME", "VEHICLES_TABLE_NAME", "FLEETS_TABLE_NAME",
           "DASHBOARD_METRICS_CACHE_TABLE", "DRIVERS_TABLE_NAME",
           "SERVICE_HISTORY_TABLE_NAME", "FLEET_ENROLLMENT_TABLE_NAME",
           "TRIPS_TABLE_NAME"):
    os.environ.setdefault(_k, f"test-{_k.lower()}")
os.environ.setdefault("USER_POOL_ID", "us-east-1_EXAMPLE")

from unittest.mock import MagicMock  # noqa: E402

boto3_stub = MagicMock()
sys.modules.setdefault("boto3", boto3_stub)
sys.modules.setdefault("cache_client", MagicMock())
sys.modules.setdefault("event_catalog_helper", MagicMock())

import fi_action_queue as q  # noqa: E402

NOW = datetime(2026, 10, 3, 15, 0, 0, tzinfo=timezone.utc)

# Route test constants (match test_fi_action_queue.py)
_STAGE_ENV = {
    "DEPLOYMENT_STAGE": "unittest",
    "AVX_API_ENDPOINT": "https://avx.example.invalid/staging/",
    "FLEETS_TABLE_NAME": "test-fleets",
}
_TOKEN = "eyJraWQiOiJ0ZXN0In0.eyJzdWIiOiJ0ZXN0In0.c2ln"
_T_FINDINGS = "vsa-unittest-avx-findings"
_T_ACTIONS = "vsa-unittest-avx-actions"


# ── Fakes ─────────────────────────────────────────────────────────────────────

class FakeTable:
    """Minimal table fake: keyed query on a partition attribute."""

    def __init__(self, name: str, pk: str, items=()):
        self.name = name
        self.pk = pk
        self.items = list(items)

    def query(self, *, KeyConditionExpression, ExpressionAttributeNames,
              ExpressionAttributeValues, IndexName=None, ScanIndexForward=True,
              Limit=None, ExclusiveStartKey=None, FilterExpression=None, **_kw):
        attr = ExpressionAttributeNames.get("#pk", self.pk)
        val = ExpressionAttributeValues.get(":pk")
        rows = [i for i in self.items if i.get(attr) == val]
        return {"Items": rows}


class FakeFleets:
    """Fake fleet list: always returns the three test fleets."""

    def scan(self, **_):
        return {"Items": [{"fleetId": fid} for fid in _FLEET_IDS]}


# ── Tracking fakes for thread-safety tests ────────────────────────────────────

_instance_counter = 0
_counter_lock = threading.Lock()


def _next_id() -> int:
    global _instance_counter
    with _counter_lock:
        _instance_counter += 1
        return _instance_counter


class TrackingTable:
    """Records thread IDs for .query() and .scan() calls; returns results from items."""

    def __init__(self, name: str, items=()):
        self.instance_id = _next_id()
        self.name = name
        self._items = list(items)
        # Thread IDs that called .query()
        self.query_threads: list[int] = []
        self._lock = threading.Lock()

    def query(self, *, KeyConditionExpression, ExpressionAttributeNames,
              ExpressionAttributeValues, IndexName=None, ScanIndexForward=True,
              Limit=None, ExclusiveStartKey=None, FilterExpression=None, **_kw):
        with self._lock:
            self.query_threads.append(threading.get_ident())
        attr = (ExpressionAttributeNames or {}).get("#pk", "fleet_id")
        val = ExpressionAttributeValues.get(":pk")
        rows = [i for i in self._items if i.get(attr) == val]
        return {"Items": rows}

    def scan(self, **_kw):
        return {"Items": self._items}


class TrackingDynamo:
    """Returns a NEW TrackingTable on every .Table() call; records (thread_id, name, table)."""

    def __init__(self, items_by_name: dict):
        self._items_by_name = items_by_name
        self._table_calls: list[tuple[int, str, TrackingTable]] = []
        self._lock = threading.Lock()

    def Table(self, name: str) -> TrackingTable:  # noqa: N802
        items = self._items_by_name.get(name, [])
        table = TrackingTable(name, items)
        with self._lock:
            self._table_calls.append((threading.get_ident(), name, table))
        return table


# ── Fixtures ──────────────────────────────────────────────────────────────────

_FLEET_IDS = ["fleet-1", "fleet-2", "fleet-3"]


def _finding(fid: str, fleet: str) -> dict:
    return {
        "finding_id": fid, "fleet_id": fleet, "agent_id": "agent-fi-cost",
        "finding_kind": "fleet.cost.anomaly", "severity": "attention", "confidence": "high",
        "headline": f"{fid} headline", "detail": "detail",
        "computed_at": "2026-10-03T14:00:00Z", "expires_at": "2026-10-05T14:00:00Z",
        "agent_version": "1.0.0", "scope": {"fleet_id": fleet},
        "finding_key": "k", "inputs_hash": "h", "subject_key": "s",
        "tokens_used": Decimal("0"), "cost_usd": Decimal("0"), "audit_trail": [],
        "evidence": [], "recommended_action": {
            "action_kind": "acknowledge_only", "target_system": "none",
            "parameters": {}, "estimated_value_usd": Decimal("10"),
        },
    }


# 2 findings per fleet, no actions
_ALL_FINDINGS = [_finding(f"f{i}-{fl}", fl) for fl in _FLEET_IDS for i in range(2)]


def _build_tables():
    """Return (findings_table, actions_table, tables_dict, fleets_table)."""
    findings_t = FakeTable("vsa-test-avx-findings", q.FINDINGS_BY_FLEET_PK, _ALL_FINDINGS)
    actions_t = FakeTable("vsa-test-avx-actions", q.ACTIONS_BY_FLEET_PK)
    runs_t = FakeTable("vsa-test-avx-agent-runs", q.RUNS_PK)
    rules_t = FakeTable("vsa-test-avx-approval-rules", q.RULES_PK)
    tables = {
        "findings_table": findings_t,
        "actions_table": actions_t,
        "runs_table": runs_t,
        "rules_table": rules_t,
    }
    return findings_t, actions_t, tables, FakeFleets()


def _admin_caller():
    """An unscoped (platform-admin) caller — triggers _list_all_fleets."""
    return q.Caller(
        groups=frozenset({"platform-admin"}),
        fleet_ids=(),
        unscoped=True,
        read_only=False,
        sub="sub-admin",
    )


def _fast_clock():
    """A monotonic counter that never expires the budget."""
    t = [0.0]

    def clock():
        t[0] += 0.001
        return t[0]

    return clock


def _body(resp: dict) -> dict:
    return json.loads(resp["body"])


def _make_tracking_dynamo() -> TrackingDynamo:
    """TrackingDynamo pre-loaded with test findings for the route tests."""
    fleets_items = [{"fleetId": f} for f in _FLEET_IDS]
    return TrackingDynamo({
        _T_FINDINGS: _ALL_FINDINGS,
        _T_ACTIONS: [],
        "vsa-unittest-avx-agent-runs": [],
        "vsa-unittest-avx-approval-rules": [],
        "test-fleets": fleets_items,
    })


# ── Thread-safety tests (M1, M3) ──────────────────────────────────────────────

class TestRouteFactoryThreadSafety(unittest.TestCase):
    """route() must build Table objects in the request thread, one pair per fleet."""

    def _call_route(self) -> tuple[TrackingDynamo, dict]:
        tracking_dynamo = _make_tracking_dynamo()
        resp = q.route(
            method="GET",
            path=q.ACTIONS_PATH,
            query={},
            raw_body=None,
            headers={"Authorization": _TOKEN},
            caller=_admin_caller(),
            dynamodb=tracking_dynamo,
            environ=_STAGE_ENV,
            opener=MagicMock(),
            now=NOW,
            clock=_fast_clock(),
        )
        return tracking_dynamo, resp

    def test_table_calls_on_request_thread_not_worker(self):
        """Every dynamodb.Table() call happens on the request thread, never a worker.

        Catches M1: factory moved inside _read_one (worker thread).
        """
        request_thread = threading.get_ident()
        tracking_dynamo, resp = self._call_route()

        for tid, name, table in tracking_dynamo._table_calls:
            self.assertEqual(
                tid, request_thread,
                f"dynamodb.Table({name!r}) called from thread {tid} != {request_thread} "
                f"(request thread): M1 — factory must run in the request thread",
            )

        body = _body(resp)
        self.assertEqual(body["queueState"], "data",
                         f"unexpected queueState: {body.get('reason', '')}")

    def test_per_fleet_reads_use_distinct_table_objects(self):
        """Each fleet's parallel read uses its own Table pair — never shared.

        Catches M3: route() passes None → shared Tables; N3: shared actions Table.
        """
        tracking_dynamo, resp = self._call_route()

        # (a) Every Table that was queried must have been queried by at most one thread.
        # N3: the shared actions Table is queried by every worker thread concurrently.
        for _, name, table in tracking_dynamo._table_calls:
            if table.query_threads:
                self.assertLessEqual(
                    len(set(table.query_threads)), 1,
                    f"Table {name!r} (id={table.instance_id}) queried from "
                    f"{len(set(table.query_threads))} distinct threads: "
                    "each Table must belong to at most one worker (N3)",
                )

        # (b) Findings Tables: one distinct object per fleet (catches M3).
        queried_findings = [
            table
            for _, name, table in tracking_dynamo._table_calls
            if "findings" in name and table.query_threads
        ]
        self.assertEqual(
            len(queried_findings), len(_FLEET_IDS),
            f"expected {len(_FLEET_IDS)} distinct findings Tables (one per fleet), "
            f"got {len(queried_findings)}: M3 — each fleet must have its own Table object",
        )
        finding_ids = {t.instance_id for t in queried_findings}
        self.assertEqual(len(finding_ids), len(_FLEET_IDS),
                         "all per-fleet findings Tables must be distinct objects")

        # (c) Actions Tables: one distinct object per fleet (catches N3).
        queried_actions = [
            table
            for _, name, table in tracking_dynamo._table_calls
            if "actions" in name and table.query_threads
        ]
        self.assertEqual(
            len(queried_actions), len(_FLEET_IDS),
            f"expected {len(_FLEET_IDS)} distinct actions Tables (one per fleet), "
            f"got {len(queried_actions)}: N3 — each fleet must have its own actions Table object",
        )
        actions_ids = {t.instance_id for t in queried_actions}
        self.assertEqual(len(actions_ids), len(_FLEET_IDS),
                         "all per-fleet actions Tables must be distinct objects")

    def test_resource_table_factory_fresh_per_call(self):
        """_resource_table_factory() returns a new Table pair on each invocation."""
        tracking_dynamo = _make_tracking_dynamo()
        factory = q._resource_table_factory(tracking_dynamo, _T_FINDINGS, _T_ACTIONS)
        ft1, at1 = factory()
        ft2, at2 = factory()

        self.assertIsNot(ft1, ft2,
                         "_resource_table_factory must return a fresh findings Table each call")
        self.assertIsNot(at1, at2,
                         "_resource_table_factory must return a fresh actions Table each call")


# ── Order test (M2) ───────────────────────────────────────────────────────────

class TestResultOrder(unittest.TestCase):
    """Findings appear in fleet-list order; same at pool_size 1 and 8."""

    def _queue_body(self, pool_size: int) -> dict:
        ft, at, tables, fleets_t = _build_tables()

        def factory():
            return ft, at

        with unittest.mock.patch.object(q, "_PARALLEL_POOL_SIZE", pool_size):
            resp = q.read_queue(
                _admin_caller(), {}, tables, fleets_t,
                now=NOW, clock=_fast_clock(),
                make_fleet_tables=factory,
            )
        return _body(resp)

    def test_items_in_fleet_list_order_pool_1_and_8(self):
        """Full items list is identical (unsorted) at pool_size 1 and pool_size 8.

        Catches M2: reversed(futures) would merge fleet-3 first; the ordered list
        would differ from pool_size=1's sequential fleet-list order.
        """
        body1 = self._queue_body(1)
        body8 = self._queue_body(8)

        self.assertEqual(body1["queueState"], "data",
                         f"pool_size=1: unexpected state {body1.get('reason', '')}")
        self.assertEqual(body8["queueState"], "data",
                         f"pool_size=8: unexpected state {body8.get('reason', '')}")

        # Expected order: f0-fleet-1, f1-fleet-1, f0-fleet-2, ... (all same computedAt,
        # stable sort preserves insertion = fleet-list order).
        expected_ids = [f"f{i}-{fl}" for fl in _FLEET_IDS for i in range(2)]
        ids1 = [item["findingId"] for item in body1["items"]]
        ids8 = [item["findingId"] for item in body8["items"]]

        self.assertEqual(ids1, expected_ids,
                         "pool_size=1: items must be in fleet-list order (M2?)")
        self.assertEqual(ids8, expected_ids,
                         "pool_size=8: items must be in fleet-list order (M2?)")
        # Belt-and-suspenders: both must be identical
        self.assertEqual(ids1, ids8,
                         "pool_size=1 and pool_size=8 must produce identical ordered results (M2?)")


# ── Pool-cap test (M6) ────────────────────────────────────────────────────────

class TestPoolCap(unittest.TestCase):
    """ThreadPoolExecutor is created with at most _PARALLEL_POOL_SIZE workers."""

    def test_pool_capped_at_parallel_pool_size(self):
        """max_workers <= _PARALLEL_POOL_SIZE even with 12 fleets.

        Catches M6: max_workers=len(fleets) removes the cap.
        """
        N = 12
        fleet_ids = [f"fleet-{i}" for i in range(N)]
        all_findings = [_finding(f"f-{fl}", fl) for fl in fleet_ids]
        findings_t = FakeTable(_T_FINDINGS, q.FINDINGS_BY_FLEET_PK, all_findings)
        actions_t = FakeTable(_T_ACTIONS, q.ACTIONS_BY_FLEET_PK)

        class FakeFleetsN:
            def scan(self, **_):
                return {"Items": [{"fleetId": f} for f in fleet_ids]}

        _, _, tables_dict, _ = _build_tables()

        max_workers_seen: list[int] = []
        real_ctor = _cf.ThreadPoolExecutor

        def spy_executor(max_workers=None, **kw):
            max_workers_seen.append(max_workers)
            return real_ctor(max_workers=max_workers, **kw)

        with unittest.mock.patch.object(_cf, "ThreadPoolExecutor", spy_executor):
            resp = q.read_queue(
                _admin_caller(), {}, tables_dict, FakeFleetsN(),
                now=NOW, clock=_fast_clock(),
                make_fleet_tables=lambda: (findings_t, actions_t),
            )

        self.assertTrue(max_workers_seen, "ThreadPoolExecutor was never called")
        self.assertEqual(
            max_workers_seen, [8],
            f"pool max_workers={max_workers_seen!r} must be exactly [8] for 12 fleets: "
            "N1/N4/M6 — pool cap must equal _PARALLEL_POOL_SIZE=8",
        )
        body = _body(resp)
        self.assertEqual(body["queueState"], "data",
                         f"unexpected queueState: {body.get('reason', '')}")


# ── Cancel test (pool_size=1 + failure) ──────────────────────────────────────

class TestEarlyStop(unittest.TestCase):
    """_ReadFailed from any fleet causes shutdown(cancel_futures=True) to cancel pending reads."""

    def test_shutdown_with_cancel_futures_on_first_failure(self):
        """When fleet-1 raises _ReadFailed, shutdown is called with cancel_futures=True.

        cancel_futures=True cancels futures that are still PENDING in the work queue;
        with pool_size=1 those are fleet-2 and fleet-3 (if not yet started).  This test
        verifies the mechanism is in place without relying on wall-clock timing.
        """
        ft, at, tables, fleets_t = _build_tables()
        fleet_num = [0]
        shutdown_cancel_flags: list[bool] = []

        def factory():
            fleet_num[0] += 1
            fail_this_fleet = fleet_num[0] == 1

            class _F:
                name = "vsa-test-avx-findings"

                def query(self, **_kw):
                    if fail_this_fleet:
                        raise q._ReadFailed("queue_unreadable")
                    return {"Items": []}

            return _F(), at

        real_ctor = _cf.ThreadPoolExecutor

        class SpyExecutor:
            def __init__(self, max_workers=None, **kw):
                self._real = real_ctor(max_workers=max_workers, **kw)

            def submit(self, fn, *args, **kwargs):
                return self._real.submit(fn, *args, **kwargs)

            def shutdown(self, wait=True, cancel_futures=False):
                shutdown_cancel_flags.append(cancel_futures)
                return self._real.shutdown(wait=wait, cancel_futures=cancel_futures)

        with unittest.mock.patch.object(q, "_PARALLEL_POOL_SIZE", 1), \
             unittest.mock.patch.object(_cf, "ThreadPoolExecutor", SpyExecutor):
            resp = q.read_queue(
                _admin_caller(), {}, tables, fleets_t,
                now=NOW, clock=_fast_clock(),
                make_fleet_tables=factory,
            )

        body = _body(resp)
        self.assertEqual(body["queueState"], "unavailable",
                         "ReadFailed from fleet-1 must make answer unavailable")
        self.assertTrue(shutdown_cancel_flags, "executor.shutdown was never called")
        self.assertTrue(
            shutdown_cancel_flags[-1],
            "shutdown must be called with cancel_futures=True to cancel unstarted reads",
        )

    def test_later_fleets_not_queried_when_fleet_1_fails(self):
        """With pool_size=1 and fleet-1 failing, later fleets are not queried.

        Catches N2: N2 inserts ``concurrent.futures.wait(futures)`` before the
        merge loop, forcing all futures to complete before fleet-1's failure is
        raised in the main thread.  The original code never calls
        ``concurrent.futures.wait``; the mutant always does.

        Uses no SpyExecutor (avoids the GIL-contention issue where the pytest-asyncio
        event loop thread can steal the GIL between fleet-1 completing and
        shutdown(cancel_futures=True) running, causing fleet-2 and fleet-3 to run
        even in the unmodified code).
        """
        ft, at, tables, _fleets_t3 = _build_tables()
        fleet_ids = [f"fleet-{i:02d}" for i in range(1, 13)]

        class _Fleets12:
            def scan(self, **_):
                return {"Items": [{"fleetId": f} for f in fleet_ids]}

        fleets_t = _Fleets12()
        fleet_num = [0]
        later_query_count = [0]
        wait_call_count = [0]
        real_wait = _cf.wait

        def factory():
            fleet_num[0] += 1
            fail_this_fleet = fleet_num[0] == 1
            this_is_later = not fail_this_fleet  # capture in closure

            class _F:
                name = "vsa-test-avx-findings"

                def query(self, **_kw):
                    if fail_this_fleet:
                        raise q._ReadFailed("queue_unreadable")
                    if this_is_later:
                        later_query_count[0] += 1
                        # Slow later reads, so the request thread's shutdown(cancel_futures)
                        # lands while the first later fleet is still running.
                        import time as _time
                        _time.sleep(0.05)
                    return {"Items": []}

            return _F(), at

        def spy_wait(fs, *args, **kwargs):
            """Record that wait() was called (N2 uses it; original code does not)."""
            wait_call_count[0] += 1
            return real_wait(fs, *args, **kwargs)

        with unittest.mock.patch.object(q, "_PARALLEL_POOL_SIZE", 1), \
             unittest.mock.patch.object(_cf, "wait", spy_wait):
            resp = q.read_queue(
                _admin_caller(), {}, tables, fleets_t,
                now=NOW, clock=_fast_clock(),
                make_fleet_tables=factory,
            )

        body = _body(resp)
        self.assertEqual(body["queueState"], "unavailable",
                         "ReadFailed from fleet-1 must make the answer unavailable")
        # Primary check: N2 adds concurrent.futures.wait(futures) before the loop;
        # the original code never calls it.  This catches N2 without relying on timing.
        self.assertEqual(
            wait_call_count[0], 0,
            "N2 — concurrent.futures.wait was called before the merge loop, "
            "which ensures all futures complete before the first failure is raised; "
            "the original code must not call concurrent.futures.wait",
        )
        # Behavioural check (Accept (4)): the reads not yet started are cancelled. With one
        # worker, at most the fleet already running when the failure surfaces may still be
        # read; 4 of 11 leaves room for a slow request thread. N2 reads all 11.
        self.assertLessEqual(
            later_query_count[0], 4,
            f"{later_query_count[0]} of 11 later fleets were read after fleet 1 failed; "
            "unstarted reads must be cancelled",
        )


# ── Fallback sequential test (Accept (5)) — committed with code change ────────

class TestFallbackBehavior(unittest.TestCase):
    """read_queue with no factory uses pool_size=1 (safe-by-construction)."""

    def test_no_factory_fallback_uses_pool_size_1(self):
        """Fallback (make_fleet_tables=None) runs with max_workers=1.

        pool_size=1 makes the fallback sequential: the shared Table objects in
        `tables` are only ever accessed from one thread at a time, so no additional
        locking is needed.  This test fails until fi_action_queue.py passes
        _pool_size_override=1 on the fallback path.
        """
        ft, at, tables, fleets_t = _build_tables()

        max_workers_seen: list[int] = []
        real_ctor = _cf.ThreadPoolExecutor

        def spy_executor(max_workers=None, **kw):
            max_workers_seen.append(max_workers)
            return real_ctor(max_workers=max_workers, **kw)

        with unittest.mock.patch.object(_cf, "ThreadPoolExecutor", spy_executor):
            resp = q.read_queue(
                _admin_caller(), {}, tables, fleets_t,
                now=NOW, clock=_fast_clock(),
                make_fleet_tables=None,   # fallback path
            )

        self.assertTrue(max_workers_seen, "ThreadPoolExecutor was never called in fallback path")
        self.assertEqual(
            max_workers_seen[0], 1,
            f"fallback must use pool_size=1 to be safe with shared Tables "
            f"(got max_workers={max_workers_seen[0]})",
        )
        body = _body(resp)
        self.assertEqual(body["queueState"], "data",
                         f"unexpected fallback queueState: {body.get('reason', '')}")


# ── Original tests (kept) ─────────────────────────────────────────────────────

class TestParallelFleetReads(unittest.TestCase):
    """read_queue with make_fleet_tables runs per-fleet reads on a bounded thread pool."""

    def test_parallel_result_matches_sequential(self):
        """Parallel result contains all findings from all 3 fleets (no fleet dropped)."""
        # Expected: 2 findings per fleet × 3 fleets = 6 items
        expected_ids = sorted(f"f{i}-{fl}" for fl in _FLEET_IDS for i in range(2))

        ft, at, tables, fleets_t = _build_tables()
        call_count = [0]

        def factory():
            call_count[0] += 1
            return ft, at

        par = q.read_queue(
            _admin_caller(), {}, tables, fleets_t,
            now=NOW, clock=_fast_clock(),
            make_fleet_tables=factory,
        )
        par_body = _body(par)
        self.assertEqual(par_body["queueState"], "data",
                         f"unexpected state: {par_body.get('reason', '')}")
        par_ids = sorted(i["findingId"] for i in par_body["items"])

        self.assertEqual(par_ids, expected_ids,
                         "parallel result must include all findings from all fleets")
        self.assertEqual(par_body["fleetsChecked"], len(_FLEET_IDS))

    def test_factory_called_once_per_fleet(self):
        """make_fleet_tables is called exactly len(fleets) times (one pair per worker)."""
        ft, at, tables, fleets_t = _build_tables()
        call_count = [0]

        def factory():
            call_count[0] += 1
            return ft, at

        q.read_queue(
            _admin_caller(), {}, tables, fleets_t,
            now=NOW, clock=_fast_clock(),
            make_fleet_tables=factory,
        )

        self.assertEqual(
            call_count[0], len(_FLEET_IDS),
            f"factory must be called once per fleet: expected {len(_FLEET_IDS)}, "
            f"got {call_count[0]}",
        )

    def test_fleet_failure_gives_unavailable(self):
        """A _ReadFailed from any worker makes the whole answer unavailable."""
        ft, at, tables, fleets_t = _build_tables()
        fleet_num = [0]

        def factory():
            fleet_num[0] += 1
            if fleet_num[0] == 2:
                # Fleet-2's findings table raises _ReadFailed on query
                class _FailFindings:
                    name = "vsa-test-avx-findings"

                    def query(self, **_):
                        raise q._ReadFailed("queue_unreadable")

                return _FailFindings(), at
            return ft, at

        result = q.read_queue(
            _admin_caller(), {}, tables, fleets_t,
            now=NOW, clock=_fast_clock(),
            make_fleet_tables=factory,
        )

        body = _body(result)
        self.assertEqual(body["queueState"], "unavailable",
                         "a _ReadFailed in any worker must make the whole answer unavailable")
        self.assertEqual(body["reason"], "queue_unreadable",
                         "the failure reason must be propagated from the worker")


if __name__ == "__main__":
    unittest.main()
