# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0
"""Live-tier Lambda handlers: planner_handler and dispatcher_handler.

These handlers are ONLY callable from the EventBridge Scheduler
(source='cms.live-tier.scheduler').  Any event that looks like an HTTP
proxy request (API Gateway v1/v2, Function URL) is refused before any
AWS call is made.
"""
from __future__ import annotations

import datetime
import json
import os
import re
import time

# ── Guard constants ───────────────────────────────────────────────────────────
SCHEDULER_SOURCE = "cms.live-tier.scheduler"

# Keys that appear in API Gateway proxy events and Function-URL events
# but never in a plain EventBridge Scheduler JSON payload.
_HTTP_EVENT_KEYS = frozenset({
    "httpMethod",
    "requestContext",
    "headers",
    "multiValueHeaders",
    "body",
    "path",
    "rawPath",
    "routeKey",
    "queryStringParameters",
})

_ISO_DATE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}$")
_UTC = datetime.timezone.utc


def _refuse_unless_scheduler(event: object, action: str) -> dict | None:
    """Return a refusal dict if *event* is not a valid scheduler event for *action*.

    Logs one line and returns ``{'refused': True, 'reason': ...}`` without
    making any AWS call.  Returns ``None`` when the event passes all checks.
    """
    def _refuse(reason: str) -> dict:
        print(f"live_tier_handlers: refused ({reason})")
        return {"refused": True, "reason": reason}

    if not isinstance(event, dict):
        return _refuse("event is not a dict")
    present = _HTTP_EVENT_KEYS & event.keys()
    if present:
        return _refuse(f"HTTP event keys present: {sorted(present)}")
    if event.get("source") != SCHEDULER_SOURCE:
        return _refuse(f"source mismatch: {event.get('source')!r}")
    if event.get("action") != action:
        return _refuse(f"action mismatch: expected {action!r}, got {event.get('action')!r}")
    return None



# ── planner_handler ───────────────────────────────────────────────────────────

def planner_handler(event: dict, context: object) -> dict:
    """Handle an EventBridge Scheduler 'plan' event.

    Resolves *plan_date* from ``event['scheduledTime']`` (first 10 chars, ISO
    date shape) or falls back to today UTC.  Reads table names and Athena
    config from environment variables.
    """
    guard = _refuse_unless_scheduler(event, "plan")
    if guard is not None:
        return guard

    scheduled_time = event.get("scheduledTime", "")
    candidate = str(scheduled_time)[:10] if scheduled_time else ""
    plan_date = candidate if _ISO_DATE_RE.fullmatch(candidate) else \
        datetime.datetime.now(_UTC).date().isoformat()

    import boto3  # noqa: PLC0415
    from live_tier.bookings_athena import AthenaBookingSource
    from live_tier.planner_run import run_planner

    ddb = boto3.resource("dynamodb")
    plan_table      = ddb.Table(os.environ["LIVE_PLAN_TABLE"])
    coverage_table  = ddb.Table(os.environ["RECORD_COVERAGE_TABLE"])
    vehicles_table  = ddb.Table(os.environ["VEHICLES_TABLE"])
    locations_table = ddb.Table(os.environ["FLEET_LOCATIONS_TABLE"])

    adp_region = os.environ["ADP_REGION"]
    athena = boto3.client("athena", region_name=adp_region)
    bookings_source = AthenaBookingSource(
        athena,
        database=os.environ["ADP_BOOKINGS_DATABASE"],
        workgroup=os.environ["ADP_ATHENA_WORKGROUP"],
    )

    ecs = boto3.client("ecs")

    return run_planner(
        plan_date,
        plan_table=plan_table,
        coverage_table=coverage_table,
        vehicles_table=vehicles_table,
        locations_table=locations_table,
        bookings_source=bookings_source,
        ecs_client=ecs,
    )



# ── depot session writer ──────────────────────────────────────────────────────

def _make_depot_writer(ddb_resource: object) -> object:
    """Return a write_depot_session callable for the dispatcher.

    The callable accepts a plan item dict, writes a charging session to
    DynamoDB, and returns ``{'ok': True, 'sessionId': ...}`` or
    ``{'ok': False, 'reason': ...}``.
    """
    from live_tier.charging_session_writer import session_from_plan_item, write_session

    table = ddb_resource.Table(os.environ["CHARGING_SESSIONS_TABLE"])

    def _write(item: dict) -> dict:
        try:
            session = session_from_plan_item(item)
            write_session(table, session)
            return {"ok": True, "sessionId": session["sessionId"]}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": str(exc)}

    return _write


# ── agent session writer ──────────────────────────────────────────────────────

def _make_agent_session_writer(sim_table: object) -> object:
    """Return a write_agent_session callable for the dispatcher.

    Called once per agent start (after ensure_agent returns ok) to write a
    simulations-table row that carries agentTaskArn.  The orphan-agent counter
    (agent_counter.py) uses agentTaskArn to correlate a running ECS task with
    its live-tier session.

    Returns ``{'ok': True, 'sessionId': ...}`` or ``{'ok': False, 'reason': ...}``.
    """
    def _write(item: dict) -> dict:
        try:
            vid       = item.get("vehicleId", "")
            vin       = item.get("vin", "")
            plan_date = item.get("planDate", "")
            sk        = item.get("sk", "")
            agent_arn = item.get("agentTaskArn", "")
            sim_id    = f"live-agent-{vin}-{plan_date}-{sk}"
            plan_item = f"{plan_date}#{sk}"
            sim_table.put_item(Item={
                "simulationId": sim_id,
                "status":       "running",
                "taskArn":      agent_arn,
                "agentTaskArn": agent_arn,
                "source":       "live-tier",
                "planItem":     plan_item,
                "config":       "{}",
                "startTime":    datetime.datetime.now(_UTC).strftime(
                                    "%Y-%m-%dT%H:%M:%S+00:00"),
                "ttl":          int(time.time()) + 172800,
            })
            return {"ok": True, "sessionId": sim_id}
        except Exception as exc:  # noqa: BLE001
            return {"ok": False, "reason": str(exc)}

    return _write


# ── dispatcher_handler ────────────────────────────────────────────────────────

def dispatcher_handler(event: dict, context: object) -> dict:
    """Handle an EventBridge Scheduler 'dispatch' event."""
    guard = _refuse_unless_scheduler(event, "dispatch")
    if guard is not None:
        return guard

    import simulation_lambda as sim  # noqa: PLC0415
    from live_tier.dispatcher import dispatch, make_count_fwe_tasks  # noqa: PLC0415

    import boto3 as _boto3  # noqa: PLC0415
    _ecs = _boto3.client("ecs")

    _starter = LiveTierStarter()
    return dispatch(
        datetime.datetime.now(_UTC),
        plan_table=sim.ddb.Table(os.environ["LIVE_PLAN_TABLE"]),
        coverage_table=sim.ddb.Table(os.environ["RECORD_COVERAGE_TABLE"]),
        # A drive for a grounded vehicle is not started (read-only Query grant).
        groundings_table=sim.ddb.Table(os.environ["GROUNDINGS_TABLE"]),
        starter=_starter,
        write_depot_session=_make_depot_writer(sim.ddb),
        write_agent_session=_make_agent_session_writer(sim.SIM_TABLE),
        count_fwe_tasks=make_count_fwe_tasks(sim.STAGE, _ecs),
        stop_agent=_starter.stop_agent,
        stage=sim.STAGE,
    )



# ── response parsers ──────────────────────────────────────────────────────────

def _parse_start_resp(resp: dict) -> dict:
    """Map a _start/_resp dict to a starter result."""
    status = resp.get("statusCode", 0)
    body = json.loads(resp.get("body", "{}"))
    if status == 200 and body.get("success"):
        return {
            "ok": True,
            "simulationId": body.get("simulation_id"),
            "taskArn": body.get("task_arn"),
        }
    retryable = status == 503 or bool(body.get("retryable"))
    return {"ok": False, "retryable": retryable, "reason": body.get("error", "unknown")}


def _parse_agent_resp(resp: dict) -> dict:
    """Map an _agent_start/_resp dict to a starter result."""
    status = resp.get("statusCode", 0)
    body = json.loads(resp.get("body", "{}"))
    if status == 200 and body.get("success"):
        return {"ok": True, "taskArn": body.get("task_arn")}
    retryable = status == 503 or bool(body.get("retryable"))
    return {"ok": False, "retryable": retryable, "reason": body.get("error", "unknown")}


# ── LiveTierStarter ───────────────────────────────────────────────────────────

class LiveTierStarter:
    """Starter implementation passed to the live-tier dispatcher."""

    def start_drive(self, item: dict) -> dict:
        """Start a live-tier drive simulation for *item*.

        Builds ``config`` (vehicles, mode, trips, route_length, safety_rate,
        cleanup) and ``live_tier`` (plan_item, extra_args) from the plan item
        and calls ``simulation_lambda._start``.
        """
        import simulation_lambda as sim  # noqa: PLC0415

        vehicle_id   = item["vehicleId"]
        vin          = item["vin"]
        plan_date    = item["planDate"]
        sk           = item["sk"]
        city_lat     = str(item["cityLat"])
        city_lng     = str(item["cityLng"])
        min_soc_pct  = str(item["minSocPct"])

        # ── Task 5.3: 8 intent config keys (read by _write_trip_intent) ───────
        # safetyRate / minSocPct / maxCoolantC / maxOilC — flat fields in plan item.
        # tripMiles ← plannedMiles (planner field name); startSocPct, startOdometerMi,
        # startTreadMm ← snapshot fields embedded by the planner's _add_snapshot_fields.
        _start_odo_obj = item.get("startOdometer") or {}
        _start_tread_obj = item.get("startTread") or {}
        _start_tread_mm: "dict | None" = {
            pos: (_start_tread_obj.get(pos) or {}).get("value")
            for pos in ("FL", "FR", "RL", "RR")
            if (_start_tread_obj.get(pos) or {}).get("value") is not None
        } or None

        config: dict = {
            "vehicles":         [{"vehicleId": vehicle_id, "vin": vin}],
            "mode":             item["mode"],
            "trips":            item["trips"],
            "route_length":     item["routeLength"],
            "safety_rate":      item["safetyRate"],   # snake_case for ECS env compat
            "cleanup":          True,
            # Intent keys: _write_trip_intent reads these (camelCase) from config.
            "safetyRate":       item["safetyRate"],
            "startSocPct":      item.get("startSocPct"),
            "startOdometerMi":  _start_odo_obj.get("value"),
            "tripMiles":        item.get("plannedMiles"),
            "startTreadMm":     _start_tread_mm,
            "minSocPct":        item.get("minSocPct"),
            "maxCoolantC":      item.get("maxCoolantC"),
            "maxOilC":          item.get("maxOilC"),
        }

        extra_args: list = [
            "--min-soc", min_soc_pct,
            "--random-maintenance-rate", "0",
            "--no-progressive-degradation",
            "--exit-after-trips",
            "--city-lat", city_lat,
            "--city-lng", city_lng,
        ]

        start_soc = item.get("startSocPct")
        if start_soc is not None:
            extra_args += ["--start-soc", str(start_soc)]

        # The planner's distance for this drive (6.6a F3): without it the
        # simulator picks a random destination and the trip's miles are unrelated
        # to the plan ADP's coverage counts on.
        planned_miles = item.get("plannedMiles")
        if planned_miles is not None:
            extra_args += ["--trip-miles", str(planned_miles)]

        charge_after = item.get("chargeAfter")
        if charge_after is not None:
            charge_entry = {
                **charge_after,
                "planItem":           plan_date + "#" + sk + "#charge",
                "vehicleId":          vehicle_id,
                "vin":                vin,
                "fleetId":            item["fleetId"],
                "latitude":           item["cityLat"],
                "longitude":          item["cityLng"],
                "batteryCapacityKwh": item["batteryCapacityKwh"],
                "afterTrip":          1,
            }
            extra_args += ["--charge-plan", json.dumps([charge_entry])]

        live_tier = {
            "plan_item":  plan_date + "#" + sk,
            "extra_args": extra_args,
        }

        resp = sim._start(config, live_tier=live_tier)
        return _parse_start_resp(resp)

    def ensure_agent(self, item: dict) -> dict:
        """Ensure a live-tier FWE agent is running for the vehicle in *item*.

        If an agent task is already running, records the DDB row and returns
        ok with ``alreadyRunning: True`` without starting a new task (the
        dispatcher then counts no new slot for it). Otherwise starts via
        _agent_start; that result never carries ``alreadyRunning``.

        B-W2: uses strict=True so an ECS lookup failure returns a retryable
        error instead of silently starting a duplicate agent task.
        """
        import simulation_lambda as sim  # noqa: PLC0415

        vin        = item["vin"]
        vehicle_id = item["vehicleId"]
        plan_date  = item["planDate"]
        sk         = item["sk"]
        plan_item  = plan_date + "#" + sk

        try:
            arn = sim._check_running_tasks(vin, strict=True)
        except Exception:
            return {"ok": False, "retryable": True, "reason": "agent lookup failed"}

        if arn:
            sim.SIM_TABLE.put_item(Item={
                "simulationId": "live-agent-" + vin + "-" + plan_date,
                "status":       "running",
                "taskArn":      arn,
                "agentTaskArn": arn,
                "source":       "live-tier",
                "planItem":     plan_item,
                "config":       "{}",
                "startTime":    datetime.datetime.now(datetime.timezone.utc).strftime(
                                    "%Y-%m-%dT%H:%M:%S+00:00"),
                "ttl":          int(time.time()) + 172800,
            })
            return {"ok": True, "taskArn": arn, "alreadyRunning": True}

        agent_config: dict = {"vin": vin, "vehicleId": vehicle_id}
        if "cityLat" in item:
            agent_config["cityLat"] = item["cityLat"]
        if "cityLng" in item:
            agent_config["cityLng"] = item["cityLng"]
        resp = sim._agent_start(
            agent_config,
            live_tier={"plan_item": plan_item, "extra_args": []},
        )
        return _parse_agent_resp(resp)

    def stop_agent(self, config: dict) -> dict:
        """Stop the FWE agent for the vehicle identified by *config*.

        *config* must carry both ``vin`` and ``vehicleId`` (vehicle-scoped stop).
        Never omit either field — the body-less form stops EVERY cluster agent
        and is admin-only; the dispatcher always uses this vehicle-scoped form.

        Stage 3 (task 5.3): called by the dispatcher when now ≥ agent item endAt.

        Raises ``AgentStopFailed`` unless ``_agent_stop`` answers 200 with
        ``success`` (the agent stopped, or none was running). The dispatcher marks
        the agent item STOPPED, a terminal state, only when this returns; a raise
        leaves the item DONE so the next tick stops it again. Before this check an
        ECS 503 on 2026-11-06 was answered as success and four agents ran on all
        night (issues/2026-11-07-orphan-live-tier-agents-hold-cap/).

        Mutations caught
        ----------------
        M_clusterStop:  pass {} → cluster-wide stop → test checks vehicleId present.
        M_stopOmitted:  omit stop_agent from dispatch() call → agent not stopped →
                        test_agent_window.test_stop_sends_both_ids fails.
        """
        import simulation_lambda as sim  # noqa: PLC0415
        resp = sim._agent_stop(config)
        status = resp.get("statusCode", 0) if isinstance(resp, dict) else 0
        try:
            body = json.loads((resp or {}).get("body") or "{}") if isinstance(resp, dict) else {}
        except (TypeError, ValueError):
            body = {}
        if not isinstance(body, dict):
            body = {}
        if status != 200 or body.get("success") is not True:
            raise AgentStopFailed(status, body.get("stopped"), body.get("failed"))
        return resp


class AgentStopFailed(RuntimeError):
    """`_agent_stop` did not confirm the vehicle's agent is gone; carries no response text."""

    def __init__(self, status, stopped=None, failed=None):
        super().__init__(f"agent stop answered {status} (stopped={stopped}, failed={failed})")
        self.status = status
