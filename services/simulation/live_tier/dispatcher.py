# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Live-tier dispatcher: iterate today's and yesterday's plan items and act.

Entry point::

    dispatch(now, *, plan_table, coverage_table, groundings_table, starter,
             write_depot_session, stage, emit=print) -> summary dict

The dispatcher is stateless: it reads current table state on every invocation,
applies state transitions, and emits one CloudWatch EMF JSON line per run.

A drive for a vehicle with an open grounding is not started (backlog row "Live tier
honours groundings"): the item goes SKIPPED with the grounding's actionId as its reason,
counts in ``grounded`` (EMF ``Grounded``), and is not a failure. A grounding read that
fails defers the drive (counted ``deferred``); the 30-minute miss rule ends it if the read
keeps failing, which the PlannedNotStarted alarm reports.
"""
from __future__ import annotations

import datetime
import json
import uuid
from typing import Any, Callable

from boto3.dynamodb.conditions import Attr

from .coverage_reader import open_live_interval
from .groundings_reader import open_grounding_ids
from .plan_store import claim, finish, mark_from_pending, query_items
from .planner import (
    _in_refresh_window,
    DRIVE_START_WINDOW_S,
    TRIPS_PER_DRIVE_ITEM,
    safety_rate_ceiling,
    CLUSTER_FWE_SLOTS,
    LIVE_TIER_RESERVE_SLOTS,
    LIVE_TIER_STARTED_BY,
    AGENT_TAIL_S,
)

_UTC = datetime.timezone.utc
#: Terminal statuses; items with these statuses are skipped by the dispatcher.
#: STOPPED is added here so a successfully-stopped agent item is not re-stopped
#: on the next tick (C2: stop path makes item terminal).
_TERMINAL = frozenset({"DONE", "FAILED", "MISSED", "SKIPPED", "STOPPED"})


# ── cluster-wide FWE count (task 5.3) ────────────────────────────────────────

def make_count_fwe_tasks(stage: str, ecs_client: Any) -> Any:
    """Return a callable that counts RUNNING fwe-agent tasks cluster-wide.

    The real ECS cluster is ``cms-{stage}-simulation`` (simulation_stack.py:365).
    Pages ``list_tasks`` to completion so non-live-tier tasks (e.g. Marcus's
    all-day demo agent) are included.

    Mutations caught (W10)
    ----------------------
    M_wrongCluster: wrong cluster name → Stubber rejects → error propagates.
    M_noPage:       nextToken ignored → page 2 missed → count under-reported.
    M_liveOnly:     non-live-tier tasks skipped → same effect as M_noPage.
    """
    cluster = f"cms-{stage}-simulation"
    family = f"cms-{stage}-fwe-agent"

    def _count() -> int:
        arns: list = []
        kwargs: dict = {
            "cluster": cluster,
            "family": family,
            "desiredStatus": "RUNNING",
        }
        while True:
            resp = ecs_client.list_tasks(**kwargs)
            arns.extend(resp.get("taskArns", []))
            token = resp.get("nextToken")
            if not token:
                break
            kwargs["nextToken"] = token
        return len(arns)

    return _count


# ── agent-stop terminal transition (C2) ─────────────────────────────────────

def _finish_agent_stop(plan_table: Any, item: dict, *, now_iso: str) -> None:
    """Transition a DONE agent item to STOPPED after a successful stop call.

    Idempotent: ConditionalCheckFailedException means another invocation
    already marked it stopped — safe to ignore.  Any other exception is
    allowed to propagate so the caller can log it.

    Mutations caught
    ----------------
    M_stopEveryTick:  drop this call → item stays DONE → heal pass tries to
                      stop it again on every subsequent tick → test fails.
    """
    try:
        plan_table.update_item(
            Key={"planDate": item["planDate"], "sk": item["sk"]},
            UpdateExpression="SET #s = :stopped, stoppedAt = :t",
            ConditionExpression=Attr("status").eq("DONE"),
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":stopped": "STOPPED", ":t": now_iso},
        )
    except plan_table.meta.client.exceptions.ConditionalCheckFailedException:
        pass  # already stopped by a concurrent invocation


# ── internal helpers ──────────────────────────────────────────────────────────

def _parse_iso(value: str) -> datetime.datetime:
    """Parse an ISO-8601 string to a UTC-aware datetime."""
    ts = datetime.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if ts.tzinfo is None:
        ts = ts.replace(tzinfo=_UTC)
    return ts.astimezone(_UTC)


def _today_yesterday(now_utc: datetime.datetime) -> tuple[str, str]:
    today = now_utc.date()
    return today.isoformat(), (today - datetime.timedelta(days=1)).isoformat()


def _update_started_fields(
    plan_table: Any,
    item: dict,
    *,
    attempt_id: str,
    simulation_id: str | None,
    task_arn: str | None,
) -> bool:
    """Conditionally persist simulationId/taskArn on a STARTED drive item.

    Mirrors the pattern in plan_store.finish().  Condition:
    ``status = STARTED`` AND ``attemptId = :a``.

    Returns ``True`` on success, ``False`` on conditional failure.
    This helper exists in dispatcher.py rather than plan_store.py because
    it keeps a drive in STARTED state (not a terminal transition).
    """
    set_parts: list[str] = []
    # No ":a" here: the condition is built with Attr(), and DynamoDB rejects an
    # ExpressionAttributeValues entry that no expression uses (a stub does not).
    values: dict = {}
    names: dict = {}

    if simulation_id is not None:
        names["#sid"] = "simulationId"
        values[":sid"] = simulation_id
        set_parts.append("#sid = :sid")
    if task_arn is not None:
        names["#arn"] = "taskArn"
        values[":arn"] = task_arn
        set_parts.append("#arn = :arn")

    if not set_parts:
        return True

    try:
        plan_table.update_item(
            Key={"planDate": item["planDate"], "sk": item["sk"]},
            UpdateExpression="SET " + ", ".join(set_parts),
            ConditionExpression=(
                Attr("status").eq("STARTED") & Attr("attemptId").eq(attempt_id)
            ),
            ExpressionAttributeNames=names,
            ExpressionAttributeValues=values,
        )
        return True
    except plan_table.meta.client.exceptions.ConditionalCheckFailedException:
        return False


def _release(plan_table: Any, item: dict, *, attempt_id: str) -> bool:
    """STARTED -> PENDING after a retryable start failure (e.g. 503 'scaling up').

    Conditional on this attempt's id, so only the claimer releases. The item is
    retried on a later run until its own 30-minute miss rule (drives) or its
    window (agents) ends it.
    """
    try:
        plan_table.update_item(
            Key={"planDate": item["planDate"], "sk": item["sk"]},
            UpdateExpression="SET #s = :p REMOVE attemptId, startedAt",
            ConditionExpression=Attr("status").eq("STARTED") & Attr("attemptId").eq(attempt_id),
            ExpressionAttributeNames={"#s": "status"},
            ExpressionAttributeValues={":p": "PENDING"},
        )
        return True
    except plan_table.meta.client.exceptions.ConditionalCheckFailedException:
        return False


# ── main entry point ──────────────────────────────────────────────────────────

def dispatch(
    now: datetime.datetime,
    *,
    plan_table: Any,
    coverage_table: Any,
    groundings_table: Any,
    starter: Any,
    write_depot_session: Callable[[dict], dict],
    stage: str,
    count_fwe_tasks: Callable[[], int],
    write_agent_session: Callable[[dict], dict] | None = None,
    stop_agent: Callable[[dict], Any] | None = None,
    emit: Callable = print,
) -> dict:
    """Process today's and yesterday's plan items and advance their state.

    Items are fetched for today and yesterday (UTC), sorted by (startAt, sk),
    and processed in that order.  One CloudWatch EMF JSON line is emitted per
    invocation via ``emit`` (default: print).

    ``groundings_table`` is the vehicle-groundings table; a due drive is checked
    against it just before it is claimed.

    Returns:
        dict with keys: started, failed, missed, plannedNotStarted, deferred,
        refused, grounded
    """
    now_utc = now.astimezone(_UTC)
    now_iso = now_utc.strftime("%Y-%m-%dT%H:%M:%SZ")
    today, yesterday = _today_yesterday(now_utc)

    # B3: ceiling computed lazily at the first drive validation so a duty-cycle
    # load failure does not also stop agent items (which are unaffected by it).
    # Uses a one-element list as a mutable closure cell; populated on first need.
    _safety_ceiling_cache: list[float] = []

    def _get_safety_ceiling() -> float:
        if not _safety_ceiling_cache:
            _safety_ceiling_cache.append(safety_rate_ceiling())
        return _safety_ceiling_cache[0]

    # Fetch and sort items
    raw_items: list[dict] = []
    for day in (today, yesterday):
        raw_items.extend(query_items(plan_table, day))
    raw_items.sort(key=lambda x: (x.get("startAt", ""), x.get("sk", "")))

    # ── Index agent items by (vehicleId, planDate) for drive-agent gating (C3) ──
    # A drive with mode='fwe' must defer until its covering agent item is DONE.
    # Key: (vehicleId, planDate) → list of agent items for that vehicle/day.
    _agent_items_by_vid: dict[tuple, list[dict]] = {}
    for _it in raw_items:
        if _it.get("kind") == "agent":
            _k = (_it.get("vehicleId", ""), _it.get("planDate", ""))
            _agent_items_by_vid.setdefault(_k, []).append(_it)

    # ── Counter for agent tasks started in this tick (W5) ─────────────────────
    # Counts the slot of every start this tick attempted (taken before the start
    # call, so a start that fails or raises after RunTask still holds it); an
    # ensure_agent that found the vehicle's agent already running
    # (``alreadyRunning: True``) gives it back, because that task is already in the
    # snapshot below.
    # Use a single-element list as a mutable cell so the closure can both
    # read and write without needing 'nonlocal' (Python 3 closure limitation).
    _tick_starts: list[int] = [0]

    # ── Cluster-wide FWE tasks in use: one ListTasks read per tick ─────────────
    # Issue 2026-11-03-dispatcher-agent-cap-double-count: ECS lists a task as soon
    # as RunTask returns, so re-reading count_fwe_tasks() for every agent item and
    # adding _tick_starts counted each of this tick's starts twice. Read the count
    # once, at the first agent check (after the stop pre-pass, so agents stopped this
    # tick have left it), and add this tick's starts to that snapshot. This holds
    # whether or not ListTasks already shows the new tasks. A failed read is not
    # kept: in the main loop that item fails and the next one reads again, so no
    # agent ever starts on a count that was not read. The snapshot can't see a
    # fwe-agent task another caller (/agent/start, the CS portal) starts during
    # this tick; the next tick's read does, and the reserve slot covers the gap.
    _fwe_snapshot: list[int] = []

    def _fwe_in_use() -> int:
        if not _fwe_snapshot:
            _fwe_snapshot.append(count_fwe_tasks())
        return _fwe_snapshot[0] + _tick_starts[0]

    # Per-(vehicleId, planDate) live-interval cache — one query per vehicle per day
    _liv_cache: dict[tuple, object] = {}

    def _has_live_interval(vehicle_id: str, plan_date: str) -> bool:
        key = (vehicle_id, plan_date)
        if key not in _liv_cache:
            _liv_cache[key] = open_live_interval(coverage_table, vehicle_id, plan_date)
        return _liv_cache[key] is not None

    # Per-vehicle open-grounding cache: one read per vehicle per run. A failed read is
    # cached too, so every due drive of that vehicle is deferred, not started unchecked.
    _grounding_cache: dict[str, Any] = {}

    def _open_groundings(vehicle_id: str) -> list[str]:
        if vehicle_id not in _grounding_cache:
            try:
                _grounding_cache[vehicle_id] = open_grounding_ids(groundings_table, vehicle_id)
            except Exception as exc:  # noqa: BLE001 — re-raised below for each item
                _grounding_cache[vehicle_id] = exc
        cached = _grounding_cache[vehicle_id]
        if isinstance(cached, Exception):
            raise cached
        return cached

    started = failed = missed = planned_not_started = deferred = refused = grounded = 0

    def _process_item(item: dict) -> dict:
        out = {"started": 0, "failed": 0, "missed": 0, "plannedNotStarted": 0, "deferred": 0,
               "refused": 0, "grounded": 0}
        status = item.get("status", "PENDING")
        kind = item.get("kind", "")
        vehicle_id = item.get("vehicleId", "")
        plan_date = item.get("planDate", "")

        # ── pre-checks for PENDING items (before any start attempt) ───────────
        if status == "PENDING":
            if not _has_live_interval(vehicle_id, plan_date):
                mark_from_pending(
                    plan_table, item,
                    to_status="SKIPPED",
                    now_iso=now_iso,
                    reason="no open live interval",
                )
                return out

            if kind == "fault":
                mark_from_pending(
                    plan_table, item,
                    to_status="SKIPPED",
                    now_iso=now_iso,
                    reason="faults off (G6-D7)",
                )
                return out

        # Skip pre-existing terminal items
        if status in _TERMINAL:
            return out

        start_at = _parse_iso(item.get("startAt", "1970-01-01T00:00:00Z"))
        end_at = _parse_iso(item.get("endAt", "1970-01-01T00:00:00Z"))

        # ── kind = 'agent' (FWE host) ─────────────────────────────────────────
        if kind == "agent":
            if status == "PENDING":
                if start_at <= now_utc < end_at and not _in_refresh_window(now_utc):
                    # Task 5.3: check cluster-wide FWE slot availability.
                    # Defer if starting would leave fewer than LIVE_TIER_RESERVE_SLOTS free.
                    # _fwe_in_use() = this tick's one ListTasks snapshot + the tasks
                    # started since, each agent counted once.
                    if _fwe_in_use() + 1 > CLUSTER_FWE_SLOTS - LIVE_TIER_RESERVE_SLOTS:
                        out["deferred"] += 1
                        return out
                    attempt_id = str(uuid.uuid4())
                    if claim(plan_table, item, attempt_id=attempt_id, now_iso=now_iso):
                        # W5, counted fail-closed: the slot is taken before the start
                        # call, so a start that raises or fails after RunTask (or a
                        # finish() that raises) still holds it for the rest of the tick.
                        # Given back only for an agent that was already running, which
                        # is in the snapshot already.
                        _tick_starts[0] += 1
                        result = starter.ensure_agent(item)
                        if result.get("ok") and result.get("alreadyRunning") is True:
                            _tick_starts[0] -= 1
                        if result.get("ok"):
                            finish(
                                plan_table, item,
                                attempt_id=attempt_id,
                                status="DONE",
                                now_iso=now_iso,
                                fields={"taskArn": result.get("taskArn")},
                            )
                            # Task 5.3: write the simulations row with agentTaskArn.
                            if write_agent_session is not None:
                                write_agent_session({
                                    "vehicleId": item.get("vehicleId"),
                                    "vin": item.get("vin"),
                                    "planDate": item.get("planDate"),
                                    "sk": item.get("sk"),
                                    "agentTaskArn": result.get("taskArn"),
                                })
                            out["started"] += 1
                        elif result.get("retryable"):
                            _release(plan_table, item, attempt_id=attempt_id)
                            out["deferred"] += 1
                        else:
                            finish(
                                plan_table, item,
                                attempt_id=attempt_id,
                                status="FAILED",
                                now_iso=now_iso,
                                fields={"failureReason": result.get("reason")},
                            )
                            out["failed"] += 1

        # ── kind = 'drive' ────────────────────────────────────────────────────
        elif kind == "drive":
            if status == "PENDING":
                if now_utc < start_at:
                    return out  # not yet time

                miss_threshold = start_at + datetime.timedelta(seconds=DRIVE_START_WINDOW_S)
                if now_utc >= miss_threshold:
                    mark_from_pending(
                        plan_table, item,
                        to_status="MISSED",
                        now_iso=now_iso,
                        reason="not started within 30 minutes of its planned start",
                    )
                    out["missed"] += 1
                    out["plannedNotStarted"] += 1
                    return out

                mode = item.get("mode", "")
                if mode == "fwe" and _in_refresh_window(now_utc):
                    out["deferred"] += 1
                    return out

                # ── C3: FWE drive defers until its agent item is DONE ──────────
                # The agent item for this drive's window must be DONE (agent
                # confirmed running) before the drive can start.  A PENDING or
                # STARTED agent means the cap check or an ECS race is still in
                # progress; deferring here prevents the drive from taking the
                # reserve slot the agent check was protecting.
                # Only applies to fwe drives (mqtt_direct has no agent item).
                if mode == "fwe":
                    _vid_pd = (vehicle_id, plan_date)
                    _my_agents = _agent_items_by_vid.get(_vid_pd, [])
                    if _my_agents:
                        _drive_has_done_agent = any(
                            _a.get("status") == "DONE"
                            and _parse_iso(_a.get("startAt", "1970-01-01T00:00:00Z")) <= start_at
                            and _parse_iso(_a.get("endAt", "1970-01-01T00:00:00Z")) >= end_at
                            for _a in _my_agents
                        )
                        if not _drive_has_done_agent:
                            out["deferred"] += 1
                            return out
                # ── end C3 ────────────────────────────────────────────────────

                # ── B3: re-validate plan envelope before claiming ──────────
                # The planner guarantees trips==TRIPS_PER_DRIVE_ITEM and
                # safetyRate ∈ [0, ceiling]. Re-check here: a stale or
                # corrupted plan row must not start. A refused item counts
                # in both 'refused' and 'plannedNotStarted' so the existing
                # PlannedNotStarted alarm pages.
                import math as _math  # stdlib, always available
                _trips_val = item.get("trips")
                _safety_val = item.get("safetyRate")
                _refuse_field: str | None = None
                _refuse_value: Any = None

                if _trips_val != TRIPS_PER_DRIVE_ITEM or isinstance(_trips_val, bool):
                    _refuse_field, _refuse_value = "trips", _trips_val
                elif (
                    isinstance(_safety_val, bool)  # bool subclasses int; reject it
                    or not isinstance(_safety_val, (int, float))
                    or not _math.isfinite(float(_safety_val))
                    or float(_safety_val) < 0.0
                    or float(_safety_val) > _get_safety_ceiling()
                ):
                    _refuse_field, _refuse_value = "safetyRate", _safety_val

                if _refuse_field is not None:
                    reason = f"out of envelope: {_refuse_field}={_refuse_value!r}"
                    mark_from_pending(
                        plan_table, item,
                        to_status="SKIPPED",
                        now_iso=now_iso,
                        reason=reason,
                    )
                    emit(json.dumps({
                        "liveTierItemRefused": item.get("sk"),
                        "planDate": item.get("planDate"),
                        "field": _refuse_field,
                        "value": _refuse_value,
                    }, default=str))
                    out["refused"] += 1
                    out["plannedNotStarted"] += 1
                    return out
                # ── end B3 re-validation ───────────────────────────────────

                # ── open grounding: never start a grounded vehicle's drive ──
                # Checked last before the claim, so a grounding opened at any time
                # before the drive is due keeps it off the road.
                try:
                    _grounding_ids = _open_groundings(vehicle_id)
                except Exception as exc:  # noqa: BLE001
                    emit(json.dumps({
                        "liveTierGroundingReadError": item.get("sk"),
                        "planDate": item.get("planDate"),
                        "error": type(exc).__name__,
                    }))
                    out["deferred"] += 1
                    return out
                if _grounding_ids:
                    if mark_from_pending(
                        plan_table, item,
                        to_status="SKIPPED",
                        now_iso=now_iso,
                        reason="vehicle grounded: open grounding " + " ".join(_grounding_ids),
                    ):
                        emit(json.dumps({
                            "liveTierItemGrounded": item.get("sk"),
                            "planDate": item.get("planDate"),
                            "actionIds": _grounding_ids,
                        }))
                        out["grounded"] += 1
                    return out
                # ── end grounding check ────────────────────────────────────

                attempt_id = str(uuid.uuid4())
                if claim(plan_table, item, attempt_id=attempt_id, now_iso=now_iso):
                    try:
                        result = starter.start_drive(item)
                    except Exception as exc:
                        # start_drive raised after the claim: finish the item FAILED
                        # immediately so a later run sees a terminal item and does
                        # not count it a second time.  Emit the item-error line so
                        # CloudWatch visibility is preserved (matches outer handler).
                        emit(json.dumps({
                            "liveTierItemError": item.get("sk"),
                            "planDate": item.get("planDate"),
                            "error": type(exc).__name__,
                        }))
                        finish(
                            plan_table, item,
                            attempt_id=attempt_id,
                            status="FAILED",
                            now_iso=now_iso,
                            fields={"failureReason": type(exc).__name__},
                        )
                        out["failed"] += 1
                        return out
                    if result.get("ok"):
                        _update_started_fields(
                            plan_table, item,
                            attempt_id=attempt_id,
                            simulation_id=result.get("simulationId"),
                            task_arn=result.get("taskArn"),
                        )
                        out["started"] += 1
                    elif result.get("retryable"):
                        _release(plan_table, item, attempt_id=attempt_id)
                        out["deferred"] += 1
                    else:
                        finish(
                            plan_table, item,
                            attempt_id=attempt_id,
                            status="FAILED",
                            now_iso=now_iso,
                            fields={"failureReason": result.get("reason")},
                        )
                        out["failed"] += 1

            elif status == "STARTED":
                attempt_id = item.get("attemptId", "")
                started_at_str = item.get("startedAt")

                # No simulationId 10 min after startedAt → FAILED
                if not item.get("simulationId") and started_at_str:
                    started_at = _parse_iso(started_at_str)
                    if now_utc >= started_at + datetime.timedelta(minutes=10):
                        finish(
                            plan_table, item,
                            attempt_id=attempt_id,
                            status="FAILED",
                            now_iso=now_iso,
                            fields={"failureReason": "claimed but no start recorded"},
                        )
                        out["failed"] += 1
                        return out

                # Past endAt + 15 min → DONE.
                # W-N3: when a drive started late, its real end is
                # startedAt + planned_duration; advance the DONE threshold so
                # the drive item stays STARTED (and the stop hold stays active)
                # until the drive actually finishes.
                _done_after = end_at + datetime.timedelta(minutes=15)
                if started_at_str:
                    _sa = _parse_iso(started_at_str)
                    if _sa > start_at:
                        _done_after = _sa + (end_at - start_at) + datetime.timedelta(minutes=15)
                if now_utc >= _done_after:
                    finish(
                        plan_table, item,
                        attempt_id=attempt_id,
                        status="DONE",
                        now_iso=now_iso,
                    )

        # ── kind = 'depot_session' ────────────────────────────────────────────
        elif kind == "depot_session":
            if status == "PENDING" and now_utc >= end_at:
                # Gate: write the session only when every planned drive for this
                # vehicle on this planDate ran.  A drive counts as run when it is
                # DONE or STARTED with a simulationId (task confirmed running).
                # Any FAILED, MISSED, SKIPPED, or still-PENDING drive means the
                # planned energy was not consumed; skip rather than fabricate data.
                vehicle_drives = [
                    it for it in raw_items
                    if it.get("vehicleId") == vehicle_id
                    and it.get("planDate") == plan_date
                    and it.get("kind") == "drive"
                ]

                def _drive_ran(it: dict) -> bool:
                    st = it.get("status", "PENDING")
                    return st == "DONE" or (st == "STARTED" and bool(it.get("simulationId")))

                if vehicle_drives and any(not _drive_ran(it) for it in vehicle_drives):
                    mark_from_pending(
                        plan_table, item,
                        to_status="SKIPPED",
                        now_iso=now_iso,
                        reason="a planned drive did not run",
                    )
                    return out

                attempt_id = str(uuid.uuid4())
                if claim(plan_table, item, attempt_id=attempt_id, now_iso=now_iso):
                    result = write_depot_session(item)
                    if result.get("ok"):
                        finish(
                            plan_table, item,
                            attempt_id=attempt_id,
                            status="DONE",
                            now_iso=now_iso,
                            fields={"sessionId": result.get("sessionId")},
                        )
                        out["started"] += 1
                    else:
                        finish(
                            plan_table, item,
                            attempt_id=attempt_id,
                            status="FAILED",
                            now_iso=now_iso,
                            fields={"failureReason": result.get("reason")},
                        )
                        out["failed"] += 1
        return out

    # ── Pre-pass: stop past-window agents BEFORE the main loop ──────────────
    # Decisions.md D8 ordering: within one tick, a car's old agent must be stopped
    # before any new agent is started for that same car.  Running the stop pass here
    # (before the main loop) ensures count_fwe_tasks() in the main loop sees the
    # correct (lower) count — the old agent is no longer running in ECS when the new
    # PENDING agent's cap check fires.
    #
    # The heal pass (below) retains only the ensure pass; the stop pass moves here.
    # Items stopped here become STOPPED in DDB (terminal), so the main loop and the
    # ensure pass both skip them via the _TERMINAL guard.
    heal_cutoff_iso = (now_utc - datetime.timedelta(minutes=4)).strftime("%Y-%m-%dT%H:%M:%SZ")

    # W-N2: index DONE agent items by vehicleId so the stop pass can detect
    # when a later window of the same car is active (its startAt ≤ now_utc).
    _done_agents_by_vid: dict[str, list[dict]] = {}
    for _it in raw_items:
        if _it.get("kind") == "agent" and _it.get("status") == "DONE":
            _vid_key = _it.get("vehicleId", "")
            _done_agents_by_vid.setdefault(_vid_key, []).append(_it)

    # W-N3: index STARTED drive items by vehicleId so the stop pass can detect
    # when a drive that started late is still running past agentStopAt.
    _started_drives_by_vid: dict[str, list[dict]] = {}
    for _it in raw_items:
        if _it.get("kind") == "drive" and _it.get("status") == "STARTED":
            _vid_key = _it.get("vehicleId", "")
            _started_drives_by_vid.setdefault(_vid_key, []).append(_it)

    for item in raw_items:
        if (
            item.get("planDate") in (today, yesterday)
            and item.get("kind") == "agent"
            and item.get("status") == "DONE"
            and stop_agent is not None
        ):
            e = _parse_iso(item.get("endAt", "1970-01-01T00:00:00Z"))
            if now_utc >= e:
                vin_val        = item.get("vin")
                vehicle_id_val = item.get("vehicleId")
                if not vin_val or not vehicle_id_val:
                    emit(json.dumps({"liveTierStopError": item.get("sk"),
                                     "error": "empty vin or vehicleId — stop refused"}))
                    continue
                # W-N3: don't stop while a STARTED drive is still running.
                # A drive started late ends at startedAt + planned_duration +
                # AGENT_TAIL_S; skip the stop until that estimated end passes.
                _drive_still_running = False
                for _d in _started_drives_by_vid.get(vehicle_id_val, []):
                    _d_started_str = _d.get("startedAt")
                    if not _d_started_str:
                        continue
                    _d_started  = _parse_iso(_d_started_str)
                    _d_duration = (
                        _parse_iso(_d.get("endAt",   "1970-01-01T00:00:00Z"))
                        - _parse_iso(_d.get("startAt", "1970-01-01T00:00:00Z"))
                    )
                    if _d_started + _d_duration + datetime.timedelta(seconds=AGENT_TAIL_S) > now_utc:
                        _drive_still_running = True
                        break
                if _drive_still_running:
                    continue
                # W-N2: if a later agent window for this vehicle is now DONE and
                # active (startAt ≤ now_utc), the ECS agent is serving that later
                # window.  Mark this earlier item STOPPED without a stop call so
                # we don't kill the running window's agent via a vehicle-scoped stop.
                _item_start = _parse_iso(item.get("startAt", "1970-01-01T00:00:00Z"))
                _later_active = any(
                    _a is not item
                    and _parse_iso(_a.get("startAt", "1970-01-01T00:00:00Z")) > _item_start
                    and _parse_iso(_a.get("startAt", "1970-01-01T00:00:00Z")) <= now_utc
                    for _a in _done_agents_by_vid.get(vehicle_id_val, [])
                )
                if _later_active:
                    _finish_agent_stop(plan_table, item, now_iso=now_iso)
                    continue
                try:
                    # stop_agent raises unless the agent is confirmed gone (the
                    # handler's LiveTierStarter.stop_agent checks _agent_stop's 200);
                    # a raise leaves the item DONE, so the next tick stops it again.
                    stop_agent({"vin": vin_val, "vehicleId": vehicle_id_val})
                    _finish_agent_stop(plan_table, item, now_iso=now_iso)
                except Exception as exc:
                    emit(json.dumps({"liveTierStopError": item.get("sk"),
                                     "error": type(exc).__name__,
                                     "status": getattr(exc, "status", None)}))
                    failed += 1

    for item in raw_items:
        try:
            out = _process_item(item)
        except Exception as exc:  # one bad item must not stop the others
            emit(json.dumps({"liveTierItemError": item.get("sk"), "planDate": item.get("planDate"),
                             "error": type(exc).__name__}))
            failed += 1
            continue
        started += out["started"]
        failed += out["failed"]
        missed += out["missed"]
        planned_not_started += out["plannedNotStarted"]
        deferred += out["deferred"]
        refused += out["refused"]
        grounded += out["grounded"]

    # ── heal pass: re-ensure in-window agents ──────────────────────────────────
    #
    # The stop pass moved to before the main loop (see Pre-pass above) so
    # count_fwe_tasks() in the main loop sees the correct count.  Here only the
    # ensure pass remains (within-window DONE agent items are re-ensured under a
    # conditional lease to prevent two concurrent dispatcher invocations from
    # double-starting).

    # ── Ensure pass (in-window, within today) ─────────────────────────────
    for item in raw_items:
        if (
            item.get("planDate") == today
            and item.get("kind") == "agent"
            and item.get("status") == "DONE"
        ):
            s = _parse_iso(item.get("startAt", "1970-01-01T00:00:00Z"))
            e = _parse_iso(item.get("endAt", "1970-01-01T00:00:00Z"))
            if s <= now_utc < e and not _in_refresh_window(now_utc):
                # Within window: re-ensure the agent is running.
                # W-N1: apply the same 1-slot reserve as new starts so a heal
                # restart cannot take a reserved slot the planner never counted.
                # Same snapshot as the main loop: each agent counted once.
                if _fwe_in_use() + 1 > CLUSTER_FWE_SLOTS - LIVE_TIER_RESERVE_SLOTS:
                    deferred += 1
                    continue
                # Attempt the conditional lease; skip if another invocation
                # already healed within the last 4 minutes.
                try:
                    plan_table.update_item(
                        Key={"planDate": item["planDate"], "sk": item["sk"]},
                        UpdateExpression="SET healAt = :now",
                        ConditionExpression=(
                            Attr("healAt").not_exists() | Attr("healAt").lt(heal_cutoff_iso)
                        ),
                        ExpressionAttributeValues={":now": now_iso},
                    )
                except plan_table.meta.client.exceptions.ConditionalCheckFailedException:
                    continue  # another invocation healed recently; skip
                except Exception as exc:
                    # Non-CCF error (e.g. ThrottlingException): log, count,
                    # continue so the remaining agents are still healed and the
                    # EMF line is always printed.
                    emit(json.dumps({"liveTierHealError": item.get("sk"),
                                     "error": type(exc).__name__}))
                    failed += 1
                    continue
                try:
                    # S-R3-b, counted fail-closed: a heal restart holds the same ECS
                    # slot as a new start, taken before the call so a restart that
                    # raises after RunTask still holds it; given back only for a
                    # healthy agent (already running, in the snapshot already).
                    _tick_starts[0] += 1
                    result = starter.ensure_agent(item)
                    if not result.get("ok"):
                        emit(json.dumps({"liveTierHealError": item.get("sk"),
                                         "error": "ensure_agent_failed"}))
                        failed += 1
                    elif result.get("alreadyRunning") is True:
                        _tick_starts[0] -= 1
                except Exception as exc:
                    emit(json.dumps({"liveTierHealError": item.get("sk"),
                                     "error": type(exc).__name__}))
                    failed += 1

    # ── CloudWatch EMF emission ───────────────────────────────────────────────
    ts_ms = int(now_utc.timestamp() * 1000)
    emf = {
        "_aws": {
            "Timestamp": ts_ms,
            "CloudWatchMetrics": [
                {
                    "Namespace": "CMS/LiveTier",
                    "Dimensions": [["Stage"]],
                    "Metrics": [
                        {"Name": "Runs", "Unit": "Count"},
                        {"Name": "Started", "Unit": "Count"},
                        {"Name": "Failed", "Unit": "Count"},
                        {"Name": "Missed", "Unit": "Count"},
                        {"Name": "PlannedNotStarted", "Unit": "Count"},
                        {"Name": "Deferred", "Unit": "Count"},
                        {"Name": "Refused", "Unit": "Count"},
                        {"Name": "Grounded", "Unit": "Count"},
                    ],
                }
            ],
        },
        "Stage": stage,
        "Runs": 1,
        "Started": started,
        "Failed": failed,
        "Missed": missed,
        "PlannedNotStarted": planned_not_started,
        "Deferred": deferred,
        "Refused": refused,
        "Grounded": grounded,
        "Timestamp": ts_ms,
    }
    emit(json.dumps(emf))

    return {
        "started": started,
        "failed": failed,
        "missed": missed,
        "plannedNotStarted": planned_not_started,
        "deferred": deferred,
        "refused": refused,
        "grounded": grounded,
    }
